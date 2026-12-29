"""Tests for the dibs plugin system: discovery, CLI add/remove, and composed plugins."""
import importlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dibs import DibsTest as _Base  # noqa: E402

USER_DEV_A = '''
PLUGIN = {
    "name": "fake-phones",
    "type": "devices",
    "description": "Fake USB phones",
    "kinds": ["phone"],
}
FORGET = set()

def look(start=False):
    import json
    from pathlib import Path
    p = Path(__file__).parent / "phones.json"
    data = json.loads(p.read_text()) if p.exists() else {}
    if data.get("crash"):
        raise RuntimeError("phones crashed")
    return data.get("found", []), data.get("failed", {})

def name(d):
    return d.get("what", "phone")

def listen():
    return [], []
'''

USER_DEV_B = '''
PLUGIN = {
    "name": "fake-sims",
    "type": "devices",
    "description": "Fake simulators",
    "kinds": ["sim"],
}
FORGET = {"sim"}

def look(start=False):
    import json
    from pathlib import Path
    p = Path(__file__).parent / "sims.json"
    data = json.loads(p.read_text()) if p.exists() else {}
    if data.get("crash"):
        raise RuntimeError("sims crashed")
    return data.get("found", []), data.get("failed", {})

def name(d):
    return "sim " + d.get("what", "sim")

def listen():
    return [], []
'''

USER_POOL_MEM = '''
PLUGIN = {
    "name": "fake-mem",
    "type": "pool",
    "description": "Fake memory pool",
    "pool": "box",
    "pool_description": "test box resources",
    "unit": "GB",
    "reserve": {"mem": 4},
    "keep": [],
}

def free(claim):
    return {"mem": 20.0, "total": {"mem": 32.0}}

def used(claim):
    seen = dict(claim.get("seen") or {})
    seen["mem_calls"] = seen.get("mem_calls", 0) + 1
    return {"used": {"mem": 1.5}, "seen": seen}
'''

USER_POOL_DISK = '''
PLUGIN = {
    "name": "fake-disk",
    "type": "pool",
    "description": "Fake storage pool",
    "pool": "box",
    "pool_description": "test box resources",
    "unit": "GB",
    "reserve": {"disk": 8},
    "keep": [],
}

def free(claim):
    return {"disk": 50.0, "total": {"disk": 500.0}}

def used(claim):
    seen = dict(claim.get("seen") or {})
    seen["disk_calls"] = seen.get("disk_calls", 0) + 1
    return {"used": {}, "seen": seen}
'''


class PluginTest(unittest.TestCase):
    env, dibs, ticket, tickets, wait_for, spawn = (
        _Base.env, _Base.dibs, _Base.ticket, _Base.tickets, _Base.wait_for, _Base.spawn)

    def setUp(self):
        _Base.setUp(self)
        self.plugins_dir = self.dir / "plugins"
        self.plugins_dir.mkdir()
        (self.plugins_dir / "fake_phones.py").write_text(USER_DEV_A)
        (self.plugins_dir / "fake_sims.py").write_text(USER_DEV_B)
        (self.plugins_dir / "fake_mem.py").write_text(USER_POOL_MEM)
        (self.plugins_dir / "fake_disk.py").write_text(USER_POOL_DISK)

    def test_all_official_plugins_import_and_list(self):
        r = self.dibs("plugin", "list", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {x["name"]: x for x in json.loads(r.stdout)}
        for name in ("android-devices", "android-emulators", "ios-devices",
                     "ios-simulators", "mac-memory", "mac-storage"):
            self.assertIn(name, rows)
            self.assertEqual(rows[name]["source"], "official")
            self.assertFalse(rows[name]["enabled"])
        self.assertEqual(rows["fake-mem"]["source"], "user")
        # Plain text list also succeeds.
        plain = self.dibs("plugin", "list")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("mac-memory", plain.stdout)
        self.assertIn("[user]", plain.stdout)

    def test_official_plugins_import_directly_cross_platform(self):
        repo_root = str(Path(__file__).resolve().parent.parent)
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        for mod_name in ("dibs_plugins.android_devices", "dibs_plugins.android_emulators",
                         "dibs_plugins.ios_devices", "dibs_plugins.ios_simulators",
                         "dibs_plugins.mac_memory", "dibs_plugins.mac_storage"):
            mod = importlib.import_module(mod_name)
            self.assertIsInstance(mod.PLUGIN, dict)
            self.assertIn(mod.PLUGIN["type"], ("devices", "pool"))

    def test_cli_add_and_remove_composed_pool_plugins(self):
        # Start from no resources.json at all.
        (self.dir / "resources.json").unlink()
        r = self.dibs("plugin", "add", "fake-mem", "fake-disk", "--reserve", "mem=6")
        self.assertEqual(r.returncode, 0, r.stderr)
        reg = json.loads((self.dir / "resources.json").read_text())
        self.assertEqual(reg["box"]["plugins"], ["fake-mem", "fake-disk"])
        self.assertEqual(reg["box"]["reserve"], {"mem": 6, "disk": 8})
        self.assertEqual(reg["box"]["unit"], "GB")

        # Idempotent re-add.
        r = self.dibs("plugin", "add", "fake-mem")
        self.assertEqual(r.returncode, 0)
        self.assertIn("already enabled", r.stdout)

        # Composed free/total + claim + run + xbar work end to end.
        row, = json.loads(self.dibs("status", "box", "--json").stdout)
        self.assertEqual(row["free"], {"mem": 20.0, "disk": 50.0})
        self.assertEqual(row["total"], {"mem": 32.0, "disk": 500.0})
        self.assertEqual(row["left"], {"mem": 14.0, "disk": 42.0})

        run = self.dibs("run", "box:mem=4,disk=5", "--", sys.executable, "-c", "pass", owner="a")
        self.assertEqual(run.returncode, 0, run.stderr)
        # No keep -> finished run drops claim cleanly (no build cleaning).
        row, = json.loads(self.dibs("status", "box", "--json").stdout)
        self.assertEqual(row["claims"], [])

        xbar = self.dibs("status", "--xbar").stdout
        self.assertIn("Memory", xbar)
        self.assertIn("Storage", xbar)

        # Remove one plugin -> its reserve key goes away, the other remains.
        r = self.dibs("plugin", "remove", "fake-disk")
        self.assertEqual(r.returncode, 0, r.stderr)
        reg = json.loads((self.dir / "resources.json").read_text())
        self.assertEqual(reg["box"]["plugins"], ["fake-mem"])
        self.assertEqual(reg["box"]["reserve"], {"mem": 6})

        # Remove the last plugin -> pool entry is removed cleanly.
        r = self.dibs("plugin", "remove", "fake-mem")
        self.assertEqual(r.returncode, 0, r.stderr)
        reg = json.loads((self.dir / "resources.json").read_text())
        self.assertNotIn("box", reg)

    def test_cli_add_refuses_conflicts_and_unknowns(self):
        self.assertNotEqual(self.dibs("plugin", "add", "no-such-plugin").returncode, 0)
        self.assertNotEqual(
            self.dibs("plugin", "add", "fake-mem", "--pool", "gpu").returncode, 0)
        self.assertNotEqual(
            self.dibs("plugin", "add", "fake-mem", "--reserve", "disk=5").returncode, 0)
        # Legacy custom helper pool is not silently clobbered.
        reg = json.loads((self.dir / "resources.json").read_text())
        reg["box"] = {"helper": "/tmp/custom.py", "reserve": {"mem": 4}}
        (self.dir / "resources.json").write_text(json.dumps(reg))
        r = self.dibs("plugin", "add", "fake-mem")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("custom helper", r.stderr)

    def test_multiple_device_plugins_compose_and_isolate_failures(self):
        self.assertEqual(self.dibs("plugin", "add", "fake-phones", "fake-sims").returncode, 0)
        # Add an ignore entry to verify generic device ignoring works and survives CLI edits.
        reg = json.loads((self.dir / "resources.json").read_text())
        reg["devices"]["ignore"] = ["SKIP-ME"]
        (self.dir / "resources.json").write_text(json.dumps(reg))

        (self.plugins_dir / "phones.json").write_text(json.dumps({
            "found": [
                {"kind": "phone", "id": "P1", "what": "Pixel 8", "there": True},
                {"kind": "phone", "id": "SKIP-ME", "what": "Broken Phone", "there": True},
            ]
        }))
        (self.plugins_dir / "sims.json").write_text(json.dumps({
            "found": [{"kind": "sim", "id": "S1", "what": "iPhone 17", "there": True}]
        }))

        rows = {r["resource"]: r for r in json.loads(self.dibs("status", "--json").stdout)}
        self.assertIn("pixel-8", rows)
        self.assertIn("sim-iphone-17", rows)
        self.assertNotIn("broken-phone", rows)

        # If fake-phones crashes, fake-sims still works AND known phone stays protected.
        (self.plugins_dir / "phones.json").write_text(json.dumps({"crash": True}))
        self.assertEqual(self.dibs("claim", "sim-iphone-17", owner="a").returncode, 0)
        p_status = self.dibs("status", "pixel-8").stdout
        self.assertIn("can't tell if it is connected", p_status)

        # Disappearing simulator is forgotten (FORGET={"sim"}), while ignore stays after remove.
        (self.plugins_dir / "sims.json").write_text(json.dumps({"found": []}))
        self.dibs("release", "sim-iphone-17", owner="a")
        rows = {r["resource"]: r for r in json.loads(self.dibs("status", "--json").stdout)}
        self.assertNotIn("sim-iphone-17", rows)

        self.assertEqual(self.dibs("plugin", "remove", "fake-sims").returncode, 0)
        reg = json.loads((self.dir / "resources.json").read_text())
        self.assertEqual(reg["devices"], {"plugins": ["fake-phones"], "ignore": ["SKIP-ME"]})

    @unittest.skipUnless(sys.platform == "darwin", "macOS-only official pool plugins")
    def test_official_mac_memory_and_storage_end_to_end(self):
        r = self.dibs("plugin", "add", "mac-memory", "mac-storage",
                      "--reserve", "mem=0,disk=0")
        self.assertEqual(r.returncode, 0, r.stderr)
        row, = json.loads(self.dibs("status", "mac", "--json").stdout)
        self.assertGreater(row["total"]["mem"], 0)
        self.assertGreater(row["total"]["disk"], 0)
        self.assertGreaterEqual(row["free"]["mem"], 0)
        self.assertGreaterEqual(row["free"]["disk"], 0)
        run = self.dibs("run", "mac:mem=0.1,disk=0.1", "--",
                        sys.executable, "-c", "pass", owner="a")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(self.dibs("status", "mac", "--json").stdout)[0]["claims"], [])


if __name__ == "__main__":
    unittest.main()
