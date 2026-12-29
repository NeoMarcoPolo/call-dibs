"""Official dibs plugin: Xcode iOS Simulators (macOS CoreSimulator)."""
import plistlib
import re
from pathlib import Path

PLUGIN = {
    "name": "ios-simulators",
    "type": "devices",
    "description": "Xcode iOS Simulators (macOS CoreSimulator)",
    "kinds": ["simulator"],
}

SIMS = Path.home() / "Library/Developer/CoreSimulator/Devices"
FORGET = {"simulator"}  # deleted simulators disappear cleanly


def look(start=False):
    """Return (devices, failed) for local Xcode CoreSimulator devices."""
    if not SIMS.exists():
        return [], {}
    found = []
    for folder in sorted(SIMS.iterdir()):
        if not re.match(r"[0-9A-F]{8}-[0-9A-F-]{27}$", folder.name):
            continue
        try:
            with open(folder / "device.plist", "rb") as f:
                d = plistlib.load(f)
            system = d["runtime"].rsplit(".", 1)[-1].replace("-", " ", 1).replace("-", ".")
            state = "running" if d["state"] == 3 else "off"
            if not d.get("isDeleted"):
                found.append({
                    "kind": "simulator",
                    "id": folder.name,
                    "there": True,
                    "label": d["name"],
                    "what": f"{d['name']}, {system}, {state}",
                })
        except Exception:
            found.append({
                "kind": "simulator",
                "id": folder.name,
                "there": False,
                "why": "its settings can't be read right now",
            })
    return found, {}


def name(d):
    return "sim " + d["label"]


def listen():
    return [], [str(SIMS)] if SIMS.exists() else []
