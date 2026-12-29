"""Official dibs plugin: local Android Virtual Devices (AVDs / emulators)."""
import os
import sys
from pathlib import Path

PLUGIN = {
    "name": "android-emulators",
    "type": "devices",
    "description": "Local Android Virtual Devices (AVDs)",
    "kinds": ["emulator"],
}

FORGET = {"emulator"}  # deleted AVDs disappear cleanly


def _avds_dir():
    return Path(os.environ.get("ANDROID_AVD_HOME", Path.home() / ".android/avd"))


def _running_dir():
    if sys.platform == "darwin":
        return Path.home() / "Library/Caches/TemporaryItems/avd/running"
    if os.environ.get("XDG_RUNTIME_DIR"):
        return Path(os.environ["XDG_RUNTIME_DIR"]) / "avd/running"
    return Path(os.environ.get("TMPDIR", "/tmp")) / "avd/running"


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def look(start=False):
    """Return (devices, failed) for local Android AVDs."""
    avds = _avds_dir()
    if not avds.exists():
        return [], {}
    running = {}
    rdir = _running_dir()
    if rdir.exists():
        for p in rdir.glob("pid_*.ini"):
            try:
                if not _pid_alive(int(p.stem[4:])):
                    continue
                ini = dict(line.split("=", 1) for line in p.read_text().splitlines() if "=" in line)
                running[ini["avd.id"]] = f"running as emulator-{ini['port.serial']}"
            except (OSError, ValueError, KeyError):
                continue
    found = []
    for p in sorted(avds.glob("*.ini")):
        found.append({
            "kind": "emulator",
            "id": p.stem,
            "there": True,
            "label": p.stem,
            "what": f"{p.stem}, {running.get(p.stem, 'off')}",
        })
    return found, {}


def name(d):
    return "emu " + d["label"]


def listen():
    return [], [str(_avds_dir())]
