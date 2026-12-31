"""Black-box tests for the dibs CLI. Stdlib only: python3 -m unittest discover tests"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DIBS = str(Path(__file__).resolve().parent.parent / "dibs.py")


def clean_up(tmp):
    """On Windows, what a killed dibs had started can still write its last file here."""
    try:
        return tmp.cleanup()
    except OSError:
        pass
    for left in range(40, -1, -1):
        try:
            return shutil.rmtree(tmp.name)
        except FileNotFoundError:
            return
        except OSError:
            if not left:
                raise
            time.sleep(0.25)


class DibsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(clean_up, self.tmp)  # after any background dibs is stopped
        self.dir = Path(self.tmp.name)
        (self.dir / "resources.json").write_text(json.dumps(
            {"gpu": "RTX 4090", "phone": "test phone", "c2": "dev lock", "slider": "slider rig"}))

    def env(self, owner, **extra):
        base = {k: v for k, v in os.environ.items() if k != "SWIFTBAR_PLUGIN_PATH"}
        return dict(base, DIBS_DIR=str(self.dir), DIBS_OWNER=owner,
                    PYTHONIOENCODING="utf-8", **extra)

    def dibs(self, *args, owner="a", **extra):
        return subprocess.run([sys.executable, DIBS, *args], env=self.env(owner, **extra),
                              capture_output=True, encoding="utf-8", timeout=60)

    def ticket(self, owner, *resources, age=0):
        """Hand-write a waiter's ticket, `age` seconds old (stale past 15)."""
        q = self.dir / "queue"
        q.mkdir(exist_ok=True)
        tid = os.urandom(4).hex()
        path = q / f"{tid}.json"
        path.write_text(json.dumps({
            "id": tid, "owner": owner, "resources": sorted(resources), "note": None,
            "host": "test", "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "t": time.time(), "poll": 5}))
        if age:
            past = time.time() - age
            os.utime(path, (past, past))
        return path

    def tickets(self):
        return sorted((self.dir / "queue").glob("*.json"))

    def wait_for(self, cond, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.1)
        return False

    def spawn(self, *args, owner):
        """dibs in the background, killed at test end if still running.
        Read results with wait() and the ledger, never communicate()."""
        p = subprocess.Popen([sys.executable, DIBS, *args], env=self.env(owner),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8")

        def stop():
            if p.poll() is None:
                p.kill()
            p.communicate()
        self.addCleanup(stop)
        return p

    def waiter(self, *resources, owner):
        """A background `dibs claim --wait` that re-checks every second."""
        return self.spawn("claim", *resources, "--wait", "--poll", "1", owner=owner)

    def holders(self):
        rows = json.loads(self.dibs("status", "--json").stdout)
        return {r["resource"]: r["owner"] for r in rows if r.get("owner")}

    def test_claim_busy_release(self):
        self.assertEqual(self.dibs("claim", "gpu", "--note", "train").returncode, 0)
        busy = self.dibs("claim", "gpu", owner="b")
        self.assertEqual(busy.returncode, 2)
        self.assertIn("held by a", busy.stderr)
        self.assertIn('"train"', busy.stderr)
        self.assertEqual(self.dibs("release", "gpu", owner="b").returncode, 3)
        self.assertEqual(self.dibs("release", "gpu").returncode, 0)
        self.assertEqual(self.holders(), {})

    def test_force_breaks_lock(self):
        self.dibs("claim", "gpu")
        out = self.dibs("release", "gpu", "--force", owner="b")
        self.assertEqual(out.returncode, 0)
        self.assertIn("broke gpu", out.stdout)

    def test_reclaim_is_idempotent(self):
        self.dibs("claim", "gpu")
        self.assertEqual(self.dibs("claim", "gpu").returncode, 0)
        self.assertEqual(self.holders(), {"gpu": "a"})

    def test_race_has_one_winner(self):
        with ThreadPoolExecutor(10) as ex:
            results = list(ex.map(lambda i: self.dibs("claim", "gpu", owner=f"r{i}"), range(10)))
        self.assertEqual(sum(r.returncode == 0 for r in results), 1)
        self.assertEqual(sum(r.returncode == 2 for r in results), 9)

    def test_group_all_or_nothing(self):
        self.dibs("claim", "c2", owner="other")
        out = self.dibs("claim", "phone", "c2", "slider")
        self.assertEqual(out.returncode, 2)
        self.assertEqual(self.holders(), {"c2": "other"})  # rollback: no partial set

    def test_group_tag_release(self):
        out = self.dibs("claim", "phone", "c2", "--as", "bench")
        self.assertEqual(out.returncode, 0)
        self.assertIn("group bench: c2, phone", out.stdout)
        self.assertEqual(self.dibs("release", "bench", owner="b").returncode, 3)
        self.assertEqual(self.holders(), {"phone": "a", "c2": "a"})
        self.assertEqual(self.dibs("release", "bench").returncode, 0)
        self.assertEqual(self.holders(), {})

    def test_group_tag_cannot_reuse_a_resource_name(self):
        out = self.dibs("claim", "phone", "c2", "--as", "gpu")
        self.assertEqual(out.returncode, 1)
        self.assertIn("group name 'gpu' is a resource name", out.stderr)
        self.assertEqual(self.holders(), {})

    def test_group_name_cannot_end_in_a_newline(self):
        # Python's `$` also matches just before a trailing "\n", so a name
        # ending in a newline must be rejected by \Z, not silently accepted.
        out = self.dibs("claim", "phone", "c2", "--as", "bench\n")
        self.assertEqual(out.returncode, 1)
        self.assertIn("bad group name", out.stderr)
        self.assertEqual(self.holders(), {})

    def test_auto_group_tag(self):
        out = self.dibs("claim", "phone", "c2").stdout
        tag = next(l.split()[1].rstrip(":") for l in out.splitlines() if l.startswith("group "))
        self.assertTrue(tag.startswith("g-"))
        self.assertEqual(self.dibs("release", tag).returncode, 0)
        self.assertEqual(self.holders(), {})

    def test_only_defined_names(self):
        out = self.dibs("claim", "gpi")
        self.assertEqual(out.returncode, 1)
        self.assertIn("not defined", out.stderr)
        self.assertIn("RTX 4090", self.dibs("status").stdout)

    def test_registry_required(self):
        (self.dir / "resources.json").unlink()
        out = self.dibs("claim", "gpu")
        self.assertEqual(out.returncode, 1)
        self.assertIn("no resources defined", out.stderr)

    def test_run_releases_on_failure(self):
        out = self.dibs("run", "gpu", "--", sys.executable, "-c", "raise SystemExit(7)")
        self.assertEqual(out.returncode, 7)
        self.assertEqual(self.holders(), {})

    def test_run_releases_only_the_lock_it_still_holds(self):
        # The child force-releases gpu as owner x, then re-claims it as owner
        # y: `run`'s original claim (owner a) is no longer the current
        # holder, so its finally-block must leave the new claim alone.
        child = (
            "import os, sys, subprocess\n"
            f"DIBS = {DIBS!r}\n"
            "subprocess.run([sys.executable, DIBS, 'release', 'gpu', '--force'],\n"
            "               env=dict(os.environ, DIBS_OWNER='x'), check=True)\n"
            "subprocess.run([sys.executable, DIBS, 'claim', 'gpu'],\n"
            "               env=dict(os.environ, DIBS_OWNER='y'), check=True)\n"
        )
        out = self.dibs("run", "gpu", "--", sys.executable, "-c", child)
        self.assertEqual(out.returncode, 0)
        self.assertIn("left gpu alone: now held by y", out.stderr)
        self.assertNotIn("released gpu", out.stderr)
        self.assertEqual(self.holders(), {"gpu": "y"})

    @unittest.skipIf(os.name == "nt", "needs a POSIX shell and reparenting")
    def test_run_releases_with_the_owner_it_claimed_with_even_if_reparented(self):
        # No $DIBS_OWNER: `run` falls back to default_owner(), which embeds
        # the parent pid. Background the shell that starts `run` and let it
        # exit while the child command keeps running, so `run`'s parent pid
        # changes mid-run (reparented). The `finally` block must release
        # with the owner it claimed with, not a freshly recomputed one.
        env = self.env("unused")
        del env["DIBS_OWNER"]
        cmd = (f'"{sys.executable}" "{DIBS}" run gpu -- "{sys.executable}" -c '
               '"import time; time.sleep(2)" >/dev/null 2>&1 & sleep 1')
        subprocess.run(["sh", "-c", cmd], env=env, timeout=30)
        self.assertTrue(self.wait_for(lambda: self.holders() != {}, timeout=5))
        self.assertTrue(self.wait_for(lambda: self.holders() == {}, timeout=15))

    def test_wait_timeout(self):
        self.dibs("claim", "gpu")
        out = self.dibs("wait", "gpu", "--timeout", "1", "--poll", "1")
        self.assertEqual(out.returncode, 4)
        self.assertEqual(self.tickets(), [])

    def test_claim_cannot_cut_in_front_of_a_waiter(self):
        self.ticket("b", "gpu")
        out = self.dibs("claim", "gpu")
        self.assertEqual(out.returncode, 2)
        self.assertIn("gpu: free, but next in line is b", out.stderr)
        self.assertEqual(self.holders(), {})

    def test_wait_keeps_polling_when_the_queue_dir_cannot_be_joined(self):
        (self.dir / "queue").write_text("")  # a file where a dir belongs
        self.dibs("claim", "gpu", owner="other")
        out = self.dibs("claim", "gpu", "--wait", "--timeout", "2", "--poll", "1")
        self.assertEqual(out.returncode, 4)
        self.assertIn("not queued", out.stderr)
        self.assertEqual(self.dibs("status").returncode, 0)

    def test_waiter_that_could_go_reserves_its_devices(self):
        self.ticket("g", "phone", "c2")
        out = self.dibs("claim", "c2")
        self.assertEqual(out.returncode, 2)
        self.assertIn("next in line is g", out.stderr)

    def test_blocked_waiter_reserves_nothing(self):
        self.dibs("claim", "c2", owner="x")
        self.ticket("g", "phone", "c2")  # g still needs c2, so phone stays usable
        self.assertEqual(self.dibs("claim", "phone").returncode, 0)

    def test_own_ticket_does_not_block_its_owner(self):
        self.ticket("a", "gpu")
        self.assertEqual(self.dibs("claim", "gpu").returncode, 0)

    def test_stale_ticket_is_ignored_and_removed(self):
        stale = self.ticket("b", "gpu", age=60)
        self.assertEqual(self.dibs("claim", "gpu").returncode, 0)
        self.assertFalse(stale.exists())

    def test_junk_in_the_queue_dir_is_ignored(self):
        q = self.dir / "queue"
        q.mkdir()
        (q / "junk.json").write_text("not json")
        (q / "partial.json").write_text(json.dumps({"id": "x", "owner": "b"}))
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        def bad(name, **overrides):
            rec = {"id": "z", "owner": "b", "resources": ["gpu"], "note": None,
                   "host": "test", "since": now, "t": time.time(), "poll": 5}
            rec.update(overrides)
            (q / f"{name}.json").write_text(json.dumps(rec))

        bad("dict-resources", resources=[{"name": "gpu"}])
        bad("nested-list-resources", resources=[["gpu"]])
        bad("int-resources", resources=[1])
        bad("null-resources", resources=[None])
        bad("null-id", id=None)
        (self.dir / "slider.lock.json").write_text(json.dumps([1, 2]))

        junk_paths = sorted(q.glob("*.json"))
        old = time.time() - 60
        for p in junk_paths:
            os.utime(p, (old, old))  # back-dated past STALE: must still be left alone

        self.assertEqual(self.dibs("claim", "gpu").returncode, 0)
        self.assertEqual(self.dibs("status").returncode, 0)
        self.assertEqual(self.dibs("status", "--json").returncode, 0)
        self.assertEqual(self.dibs("status", "--xbar").returncode, 0)
        self.assertEqual(self.holders(), {"gpu": "a"})
        self.assertEqual(sorted(q.glob("*.json")), junk_paths)  # none deleted

    def test_waiters_get_their_turn_oldest_first(self):
        self.dibs("claim", "gpu")
        b = self.waiter("gpu", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        c = self.waiter("gpu", owner="c")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 2))
        self.dibs("release", "gpu")
        self.assertEqual(b.wait(timeout=15), 0)
        self.assertEqual(self.holders(), {"gpu": "b"})
        self.assertIsNone(c.poll())
        self.dibs("release", "gpu", owner="b")
        self.assertEqual(c.wait(timeout=15), 0)
        self.assertEqual(self.holders(), {"gpu": "c"})
        self.assertEqual(self.tickets(), [])

    def test_timeout_leaves_the_line_and_says_who_was_ahead(self):
        self.dibs("claim", "gpu")
        self.waiter("gpu", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        out = self.dibs("claim", "gpu", "--wait", "--timeout", "2", "--poll", "1", owner="c")
        self.assertEqual(out.returncode, 4)
        self.assertIn("queued for gpu — gpu: held by a", out.stderr)
        self.assertIn("; 1 ahead", out.stderr)
        self.assertEqual(len(self.tickets()), 1)  # only b's is left

    @unittest.skipIf(os.name == "nt", "terminate() is TerminateProcess on Windows")
    def test_terminated_waiter_leaves_the_line(self):
        self.dibs("claim", "gpu")
        b = self.waiter("gpu", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        b.terminate()
        b.wait(timeout=10)
        self.assertEqual(self.tickets(), [])

    def test_waiter_whose_ticket_was_dropped_keeps_its_place(self):
        self.dibs("claim", "gpu")
        self.waiter("gpu", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        path = self.tickets()[0]
        before = json.loads(path.read_text())
        path.unlink()  # what a reader does to a ticket it thinks is stale
        self.assertTrue(self.wait_for(path.exists))
        self.assertEqual(json.loads(path.read_text())["t"], before["t"])

    def test_waiter_holding_part_of_its_set_gets_the_rest(self):
        self.dibs("claim", "c2")
        self.dibs("claim", "phone", owner="x")
        w = self.waiter("phone", "c2", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        self.dibs("release", "phone", owner="x")
        self.assertEqual(w.wait(timeout=15), 0)
        self.assertEqual(self.holders(), {"phone": "a", "c2": "a"})

    @unittest.skipIf(os.name == "nt", "terminate() is TerminateProcess on Windows")
    def test_killed_run_keeps_the_lock_its_command_may_still_use(self):
        self.dibs("claim", "gpu", owner="x")
        p = self.spawn("run", "--wait", "--poll", "1", "gpu", "--",
                       sys.executable, "-c", "import time; time.sleep(3)", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        self.dibs("release", "gpu", owner="x")
        self.assertTrue(self.wait_for(lambda: self.holders() == {"gpu": "a"}))
        p.terminate()
        p.wait(timeout=10)
        self.assertEqual(self.holders(), {"gpu": "a"})  # as in 0.3: not released

    def test_status_shows_who_is_waiting(self):
        self.dibs("claim", "gpu")
        self.ticket("b", "gpu", "phone")
        text = self.dibs("status").stdout
        self.assertRegex(text, r"gpu: held by a[^\n]*\n  queue: b \(\d+s, \+phone\)\n")
        self.assertRegex(text, r"phone: free[^\n]*\n  queue: b \(\d+s, \+gpu\)\n")
        rows = {r["resource"]: r for r in json.loads(self.dibs("status", "--json").stdout)}
        self.assertEqual([w["owner"] for w in rows["gpu"]["waiting"]], ["b"])
        self.assertEqual(rows["phone"]["waiting"][0]["resources"], ["gpu", "phone"])
        self.assertNotIn("waiting", rows["c2"])

    def test_status_of_unknown_name_with_json_prints_empty_list(self):
        self.assertEqual(json.loads(self.dibs("status", "nope", "--json").stdout), [])

    def test_status_of_a_group_tag_lists_its_members(self):
        self.dibs("claim", "phone", "c2", "--as", "bench")
        text = self.dibs("status", "bench").stdout
        self.assertIn("c2: held by a", text)
        self.assertIn("phone: held by a", text)
        self.assertNotIn("gpu", text)

    def test_xbar_output_cannot_be_broken_or_injected_via_ledger_text(self):
        evil_note = "a | b\n--Force release phone… | bash=/usr/bin/say hi"
        self.dibs("claim", "gpu", "--note", evil_note)
        out = self.dibs("status", "--xbar",
                        SWIFTBAR_PLUGIN_PATH="/x/dibs.5s.sh").stdout
        lines = out.splitlines()
        dash_lines = [l for l in lines if l.startswith("--") and l != "---"]
        self.assertEqual(len(dash_lines), 1)
        self.assertIn("Force release gpu", dash_lines[0])
        gpu_row = next(l for l in lines if l.startswith("gpu —"))
        self.assertEqual(gpu_row.count("|"), 1)

    def test_xbar_menu_folds_every_unicode_line_break_not_just_crlf(self):
        # SwiftBar splits plugin output on any Unicode line break
        # (vertical tab, form feed, NEL, LINE/PARAGRAPH SEPARATOR, ...),
        # not just CR/LF, so xbar_safe must fold all of them or a note
        # can still forge a fake extra menu line.
        evil_note = "a\x85--Force release phone… | bash=/x"
        self.dibs("claim", "gpu", "--note", evil_note)
        out = self.dibs("status", "--xbar",
                        SWIFTBAR_PLUGIN_PATH="/x/dibs.5s.sh").stdout
        self.assertFalse(any(l.startswith("--Force release phone")
                             for l in out.splitlines()))

    def test_xbar_survives_a_lock_file_with_non_string_resource_and_group(self):
        (self.dir / "weird.lock.json").write_text(json.dumps(
            {"resource": 7, "owner": "z", "since": "2026-01-01T00:00:00Z", "group": 5}))
        out = self.dibs("status", "--xbar", SWIFTBAR_PLUGIN_PATH="/x/dibs.5s.sh")
        self.assertEqual(out.returncode, 0)

    def test_menu_bar_offers_force_release_only_under_swiftbar(self):
        self.assertTrue(self.dibs("status", "--xbar").stdout.startswith("dibs ✓\n"))
        self.dibs("claim", "phone", "c2", "--as", "bench")
        self.ticket("b", "gpu")
        plain = self.dibs("status", "--xbar").stdout
        self.assertTrue(plain.startswith("dibs ✋2 ⏳1\n"))
        self.assertIn("\n⏳ b · ", plain)
        self.assertNotIn("Force release", plain)
        bar = self.dibs("status", "--xbar",
                        SWIFTBAR_PLUGIN_PATH="/x/My Plugins/dibs.5s.sh").stdout
        self.assertIn('--Force release phone… | bash="/x/My Plugins/dibs.5s.sh" '
                      "param1=force param2=phone terminal=false refresh=true", bar)
        self.assertIn("--Force release group bench (c2, phone)… | ", bar)


if __name__ == "__main__":
    unittest.main()
