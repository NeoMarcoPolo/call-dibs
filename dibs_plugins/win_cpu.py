"""Official dibs plugin: a Windows PC's processor. Jobs share its threads out among themselves and run behind everything you
use yourself.

    dibs plugin add win-cpu
    dibs run --wait cpu:threads=4 -- python build.py     # 4: the most threads it keeps busy

- As many jobs run at once as fill the processor. The next one waits until there is room.
- A job, and all it starts, runs one step below normal: your browser goes first, the job gets all the rest.
- What counts is what the jobs take, not what the PC does. Other programs at 100% make a job slower, but never keep it
  from starting.
- If `dibs run` is killed, the job goes with it, so nothing runs on without a place.
"""
import ctypes
import json
import os
import sys
import time
from pathlib import Path

PLUGIN = {
    "name": "win-cpu",
    "type": "pool",
    "description": "Windows processor threads; jobs run behind the programs you use",
    "pool": "cpu",
    "pool_description": "this PC's processor",
    "unit": "",
    "reserve": {"threads": 0},
    "keep": [],
}

BELOW_NORMAL, KILL_ON_CLOSE = 0x4000, 0x2000
_run = {}  # this very run: its Windows job, and when it was last looked at


class _Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("times", ctypes.c_int64 * 2), ("flags", ctypes.c_uint32), ("sets", ctypes.c_size_t * 2), ("active", ctypes.c_uint32),
                ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32), ("scheduling", ctypes.c_uint32),
                ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


class _Spent(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
    _fields_ = [("user", ctypes.c_int64), ("kernel", ctypes.c_int64), ("period", ctypes.c_int64 * 2), ("counts", ctypes.c_uint32 * 4)]


def _kernel():
    if sys.platform != "win32":
        raise OSError("win-cpu only runs on Windows")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword = ctypes.c_void_p, ctypes.c_uint32
    for name, back, *takes in (("GetCurrentProcess", handle), ("CreateJobObjectW", handle, handle, ctypes.c_wchar_p),
                               ("SetPriorityClass", ctypes.c_int, handle, dword), ("AssignProcessToJobObject", ctypes.c_int, handle, handle),
                               ("CloseHandle", ctypes.c_int, handle),
                               ("SetInformationJobObject", ctypes.c_int, handle, ctypes.c_int, handle, dword),
                               ("QueryInformationJobObject", ctypes.c_int, handle, ctypes.c_int, handle, dword, handle)):
        f = getattr(k, name)
        f.restype, f.argtypes = back, takes
    return k


def _must(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return ok


def _limit(k, job, flags):
    info = _Limits(flags=flags)
    _must(k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)))


def _spent(k, job):
    """Seconds of processor time of the whole job so far, with the programs that have ended."""
    got = _Spent()
    _must(k.QueryInformationJobObject(job, 1, ctypes.byref(got), ctypes.sizeof(got), None))
    return (got.user + got.kernel) / 1e7


def env(_claim=None):
    """Just before the job starts: put `dibs run` itself one step down and into a Windows job. What it starts inherits both.
    A program that asks for another priority still gets it."""
    k = _kernel()
    me = k.GetCurrentProcess()
    _must(k.SetPriorityClass(me, BELOW_NORMAL))
    job = _must(k.CreateJobObjectW(None, None))
    try:
        _limit(k, job, KILL_ON_CLOSE)  # the last one to have it open is us
        _must(k.AssignProcessToJobObject(job, me))
    except OSError:  # then `dibs run` says why, and starts nothing
        k.CloseHandle(job)
        raise
    _run.update(job=job, at=time.monotonic(), spent=_spent(k, job), threads=None)
    return {}


def used(claim):
    """The threads the job kept busy since the last look. Only the run itself can tell; it writes that into its claim."""
    if "job" not in _run or claim.get("pid") != os.getpid():
        return {"used": {"threads": claim.get("used", {}).get("threads", 0)}}
    now, spent = time.monotonic(), _spent(_kernel(), _run["job"])
    if now - _run["at"] >= 1 or _run["threads"] is None:
        _run.update(threads=round((spent - _run["spent"]) / max(now - _run["at"], 0.1), 2), at=now, spent=spent)
    return {"used": {"threads": _run["threads"]}}


def stop(_claim=None):
    """The job ended by itself: what it left running on purpose may stay."""
    if "job" in _run:
        _limit(_kernel(), _run["job"], 0)
    return {}


def free(claim):
    """The processor's threads without those the running jobs keep busy."""
    if sys.platform != "win32":
        raise OSError("win-cpu only runs on Windows")
    pool = Path(os.environ.get("DIBS_DIR", Path.home() / ".dibs")) / "pools" / claim["pool"]
    whole, busy = os.cpu_count(), 0
    for p in pool.glob("*.json"):
        try:
            c = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if c.get("doing") == "run":
            busy += c.get("used", {}).get("threads", 0)
    return {"threads": round(max(whole - busy, 0), 2), "total": {"threads": whole}}


if __name__ == "__main__":
    verbs = {"free": free, "used": used}  # env and stop only work inside `dibs run`
    verb = sys.argv[1]
    claim = json.load(sys.stdin)
    print(json.dumps(verbs[verb](claim) if verb in verbs else {}))
