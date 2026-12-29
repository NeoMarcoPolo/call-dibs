"""Official dibs plugin: connected USB Android phones (via adb)."""
import os
import re
import shutil
import socket
import subprocess
from pathlib import Path

PLUGIN = {
    "name": "android-devices",
    "type": "devices",
    "description": "Connected USB Android phones (via adb)",
    "kinds": ["android"],
}

HOME = Path.home()
ADB = ("127.0.0.1", int(os.environ.get("ANDROID_ADB_SERVER_PORT", 5037)))
FORGET = set()
WHY = {
    "unauthorized": 'waiting for "Allow USB debugging" on its screen',
    "offline": "connected, but not answering",
    "authorizing": "just connected, not ready yet",
    "connecting": "just connected, not ready yet",
}


def look(start=False):
    """Return (devices, failed) for USB-connected Android phones."""
    try:
        return [dict(d, kind="android") for d in _androids(start)], {}
    except (OSError, ValueError) as e:
        return [], {"android": str(e) or type(e).__name__}


def name(d):
    """Human-friendly initial name for a newly seen Android phone."""
    try:
        given = _adb(f"host:transport:{d['id']}", "shell:settings get global device_name")
    except (OSError, ValueError):
        given = ""
    return given if given not in ("", "null") else d.get("model", "Android phone")


def listen():
    """Return (sockets, folders) that wake waiting claims when phones come or go."""
    try:
        return [_adb_line("host:track-devices")], []
    except (OSError, ValueError):
        return [None], []


def _androids(start):
    try:
        text = _adb("host:devices-l")
    except ConnectionRefusedError:
        if not start:
            raise ValueError("adb is not running; start it with: adb start-server")
        _start_adb()
        text = _adb("host:devices-l")
    for line in text.splitlines():
        m = re.match(r"(\S+)\s+(\S+)(.*)", line)
        # Skip emulators (handled by android-emulators) and Wi-Fi duplicates.
        if not m or m[1].startswith("emulator-") or ":" in m[1] or "._adb" in m[1]:
            continue
        model = re.search(r"\bmodel:(\S+)", m[3])
        d = {
            "id": m[1],
            "there": m[2] == "device",
            "model": model[1].replace("_", " ") if model else "Android phone",
        }
        if not d["there"]:
            d["why"] = WHY.get(m[2], f"adb says {m[2]}")
        yield d


def _start_adb():
    exe = shutil.which("adb") or str(HOME / "Library/Android/sdk/platform-tools/adb")
    kw = {"start_new_session": True} if os.name != "nt" else {}
    subprocess.run(
        [exe, "start-server"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        **kw,
    )


def _adb_line(*calls):
    s = socket.create_connection(ADB, 3)
    try:
        for call in calls:
            data = call.encode()
            s.sendall(b"%04x" % len(data) + data)
            if _take(s, 4) != b"OKAY":
                msg = _take(s, int(_take(s, 4), 16)).decode(errors="replace")
                raise ValueError("adb: " + msg)
        return s
    except BaseException:
        s.close()
        raise


def _adb(*calls):
    with _adb_line(*calls) as s:
        if calls[-1].startswith("host:"):
            return _take(s, int(_take(s, 4), 16)).decode(errors="replace")
        out = b""
        while True:
            part = s.recv(4096)
            if not part:
                break
            out += part
        return out.decode(errors="replace").strip()


def _take(s, n):
    data = b""
    while len(data) < n:
        part = s.recv(n - len(data))
        if not part:
            raise ValueError("adb server closed the connection")
        data += part
    return data
