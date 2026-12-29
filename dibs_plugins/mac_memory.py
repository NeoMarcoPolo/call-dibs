"""Official dibs plugin: macOS memory pool (free RAM minus swap + job footprint)."""
import ctypes
import json
import os
import re
import subprocess
import sys

PLUGIN = {
    "name": "mac-memory",
    "type": "pool",
    "description": "macOS free memory and process/simulator memory tracking",
    "pool": "mac",
    "pool_description": "this Mac's memory and storage",
    "unit": "GB",
    "reserve": {"mem": 6},
    "keep": [],
}

GB = 1024 ** 3
_LIBC = None


def _libc():
    global _LIBC
    if sys.platform != "darwin":
        raise OSError("mac-memory only runs on macOS")
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    return _LIBC


def _sysctl(name, kind):
    libc = _libc()
    value, size = kind(), ctypes.c_size_t(ctypes.sizeof(kind))
    if libc.sysctlbyname(name.encode(), ctypes.byref(value), ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), name)
    return value


def free(_claim=None):
    """Available memory in GB (macOS memorystatus_level minus swap in use) and total RAM."""
    level = _sysctl("kern.memorystatus_level", ctypes.c_int).value
    total = _sysctl("hw.memsize", ctypes.c_uint64).value
    swap_used = _sysctl("vm.swapusage", ctypes.c_uint64 * 4)[2]
    return {
        "mem": round(max(total * level / 100 - swap_used, 0) / GB, 2),
        "total": {"mem": round(total / GB, 1)},
    }


def _processes():
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,command="],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    rows = (line.split(None, 2) for line in out.splitlines())
    return {int(r[0]): (int(r[1]), r[2]) for r in rows if len(r) == 3}


def _footprint(pid):
    """Bytes the process costs, compressed memory included (Activity Monitor's number)."""
    buf = ctypes.create_string_buffer(512)
    if _libc().proc_pid_rusage(pid, 0, buf):
        return 0
    return ctypes.c_uint64.from_buffer(buf, 16 + 7 * 8).value


def _family(roots, procs):
    children = {}
    for pid, (parent, _) in procs.items():
        children.setdefault(parent, []).append(pid)
    out, todo = set(), [p for p in roots if p in procs]
    while todo:
        pid = todo.pop()
        if pid not in out:
            out.add(pid)
            todo += children.get(pid, [])
    return out


def _device_pids(devices, procs):
    """Processes belonging to simulators/emulators attached to a claim."""
    ids = {(d.get("kind"), d.get("id")) for d in devices}
    if not ids:
        return set()
    roots = set()
    for pid, (_, cmd) in procs.items():
        exe, _, rest = cmd.partition(" ")
        if exe == "launchd_sim":
            sim = re.search(r"/CoreSimulator/Devices/([0-9A-F-]{36})/", rest)
            if sim and ("simulator", sim[1]) in ids:
                roots.add(pid)
        elif os.path.basename(exe).startswith("qemu-system"):
            avd = re.search(r"(?:^|\s)(?:-avd\s+|@)(\S+)", rest)
            if avd and ("emulator", avd[1]) in ids:
                roots.add(pid)
    return _family(roots, procs)


def used(claim):
    """Live physical memory footprint of the job process tree and its claimed devices."""
    procs = _processes()
    devices = _device_pids(claim.get("devices") or [], procs)
    if claim.get("doing", "run") != "run":
        return {"used": {"mem": round(sum(map(_footprint, devices)) / GB, 2)}}
    pids = _family({claim.get("pid")}, procs)
    pids -= _device_pids(claim.get("other_devices") or [], procs)
    return {"used": {"mem": round(sum(map(_footprint, pids | devices)) / GB, 2)}}


if __name__ == "__main__":
    verbs = {"free": free, "used": used}
    verb = sys.argv[1]
    claim = json.load(sys.stdin)
    print(json.dumps(verbs[verb](claim) if verb in verbs else {}))
