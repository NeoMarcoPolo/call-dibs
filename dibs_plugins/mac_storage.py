"""Official dibs plugin: macOS storage pool (free & total disk space)."""
import json
import os
import sys

PLUGIN = {
    "name": "mac-storage",
    "type": "pool",
    "description": "macOS free disk space accounting",
    "pool": "mac",
    "pool_description": "this Mac's memory and storage",
    "unit": "GB",
    "reserve": {"disk": 10},
    "keep": [],
}

GB = 1024 ** 3
DATA_VOLUME = "/System/Volumes/Data"


def free(_claim=None):
    """Available and total disk space on the macOS Data volume, in GB."""
    if not hasattr(os, "statvfs"):
        raise OSError("mac-storage requires POSIX statvfs (macOS)")
    volume = DATA_VOLUME if os.path.exists(DATA_VOLUME) else "/"
    st = os.statvfs(volume)
    return {
        "disk": round(st.f_bavail * st.f_frsize / GB, 2),
        "total": {"disk": round(st.f_blocks * st.f_frsize / GB, 1)},
    }


if __name__ == "__main__":
    verbs = {"free": free}
    verb = sys.argv[1]
    claim = json.load(sys.stdin)
    print(json.dumps(verbs[verb](claim) if verb in verbs else {}))
