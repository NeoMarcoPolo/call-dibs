"""Official dibs plugin: connected USB iPhones (macOS usbmuxd)."""
import json
import os
import plistlib
import socket
import struct
import subprocess

PLUGIN = {
    "name": "ios-devices",
    "type": "devices",
    "description": "Connected USB iPhones (macOS usbmuxd)",
    "kinds": ["iphone"],
}

USB = "/var/run/usbmuxd"
FORGET = set()


def look(start=False):
    """Return (devices, failed) for USB-connected iPhones."""
    if not os.path.exists(USB) or not hasattr(socket, "AF_UNIX"):
        return [], {}
    try:
        return [dict(d, kind="iphone") for d in _iphones()], {}
    except (OSError, ValueError) as e:
        return [], {"iphone": str(e) or type(e).__name__}


def name(d):
    return _iphone_model(d["id"])


def listen():
    if not os.path.exists(USB) or not hasattr(socket, "AF_UNIX"):
        return [], []
    try:
        return [_usb_line({"MessageType": "Listen"})], []
    except (OSError, ValueError):
        return [None], []


def _iphones():
    with _usb_line({"MessageType": "ListDevices"}) as s:
        size = struct.unpack("<I", _take(s, 4))[0]
        answer = plistlib.loads(_take(s, size - 4)[12:])
    for d in answer.get("DeviceList", []):
        p = d.get("Properties", {})
        if p.get("ConnectionType") == "USB" and p.get("SerialNumber"):
            yield {"id": p["SerialNumber"], "there": True}


def _usb_line(message):
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(3)
        s.connect(USB)
        body = plistlib.dumps(dict(message, ClientVersionString="dibs", ProgName="dibs"))
        s.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, 1) + body)
        return s
    except BaseException:
        s.close()
        raise


def _take(s, n):
    data = b""
    while len(data) < n:
        part = s.recv(n - len(data))
        if not part:
            raise ValueError("usbmuxd closed the connection")
        data += part
    return data


def _iphone_model(udid):
    try:
        out = subprocess.run(
            ["xcrun", "devicectl", "list", "devices", "--timeout", "5", "--quiet",
             "--json-output", "/dev/stdout"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        ).stdout
        for d in json.loads(out[out.index("{"):])["result"]["devices"]:
            if d["hardwareProperties"].get("udid") == udid:
                return d["hardwareProperties"]["marketingName"]
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        pass
    return "iPhone"
