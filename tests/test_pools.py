"""Tests for pools: resources with amounts. Stdlib only, like test_dibs.py."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dibs import DIBS, DibsTest as _Base  # noqa: E402

# A stand-in for the machine: numbers come from state.json, each call leaves a file in calls.
HELPER = '''import json, os, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
verb = sys.argv[1]
claim = json.load(sys.stdin)
state = json.loads((here / "state.json").read_text())
# One file a call: on Windows, two calls that add to one file cut each other's lines.
call = here / "calls" / f"{time.time_ns():020}-{os.getpid()}"
call.parent.mkdir(exist_ok=True)
call.write_text(json.dumps([verb, claim.get("id"), claim.get("shared"),
                            claim.get("final"), claim.get("pid"), claim.get("ended"),
                            [d["name"] for d in claim.get("other_devices", [])]]))
call.rename(call.with_suffix(".json"))
used = dict(state.get("used", {}))
if claim.get("devices"):  # each takes this much memory
    used["mem"] = used.get("mem", 0) + state.get("device_mem", 0) * len(claim["devices"])
if state.get("hang") == verb:
    time.sleep(8)
if state.get("broken") == verb:
    sys.exit("boom")
if verb == "clean":
    state["free"]["disk"] += state.get("cleaned", 0)
    (here / "state.json").write_text(json.dumps(state))
OUT = str(here / "build")
if state.get("vanish") == verb and (here / "build").exists():
    (here / "build").rmdir()
if verb == "clean" and state.get("later"):
    print(json.dumps({"deleted": [], "left": [], "later": [[OUT, "in use by java"]]}))
    sys.exit()
free_ans = dict(state["free"])
if "total" in state:
    free_ans["total"] = state["total"]
print(json.dumps({"free": free_ans, "env": {"JOB_ENV": claim.get("id")},
                  "used": {"used": used, "outputs": state.get("outputs", [])},
                  "have": {"have": state.get("have", {}), "had": state.get("had", [])},
                  "stop": {}, "clean": {"deleted": [OUT], "left": []}}[verb]))
'''
SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]
OK = [sys.executable, "-c", "pass"]
JOBS = {"big": "mem=14,disk=5", "small": "mem=5", "out": "mem=1,disk=20"}  # GB


class PoolTest(unittest.TestCase):
    env, dibs, ticket, tickets, wait_for, spawn, waiter, holders = (
        _Base.env, _Base.dibs, _Base.ticket, _Base.tickets, _Base.wait_for,
        _Base.spawn, _Base.waiter, _Base.holders)

    def setUp(self):
        _Base.setUp(self)
        (self.dir / "helper.py").write_text(HELPER)
        self.out = str(self.dir.resolve() / "build")
        os.mkdir(self.out)
        self.pool(reserve={"mem": 6, "disk": 10})
        self.state(free={"mem": 27, "disk": 40})

    def pool(self, **over):
        cfg = {"description": "this machine", "helper": str(self.dir / "helper.py"),
               "unit": "GB", "reserve": {"mem": 0, "disk": 0}, "keep": ["disk"],
               "forget_after_hours": 24, "measure_every": 0.3, "helper_timeout": 20}
        (self.dir / "resources.json").write_text(json.dumps(
            {"gpu": "RTX 4090", "phone": "test phone", "mac": {**cfg, **over}}))

    def state(self, **kw):
        path = self.dir / "state.json"
        old = json.loads(path.read_text()) if path.exists() else {}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**old, **kw}))
        os.replace(tmp, path)

    def calls(self, verb):
        rows = [json.loads(p.read_text()) for p in sorted((self.dir / "calls").glob("*.json"))]
        return [r for r in rows if r[0] == verb]

    def claims(self):
        out = []
        for p in sorted((self.dir / "pools" / "mac").glob("*.json")):
            try:
                out.append(json.loads(p.read_text()))
            except FileNotFoundError:
                pass  # its job ended while we looked
        return out

    def edit(self, **kw):
        """Rewrite the only claim, e.g. to make it look old."""
        path, = (self.dir / "pools" / "mac").glob("*.json")
        path.write_text(json.dumps({**json.loads(path.read_text()), **kw}))

    def left(self):
        row, = json.loads(self.dibs("status", "mac", "--json").stdout)
        self.assertNotIn("error", row)
        return row["left"]

    def run_job(self, job, *cmd, owner, args=()):
        p = self.spawn("run", "--wait", "--poll", "1", *args, f"mac:{JOBS.get(job, job)}", "--",
                       *(cmd or SLEEP), owner=owner)
        self.addCleanup(lambda: p.poll() is None and (p.terminate(), p.wait(timeout=15)))
        return p

    def running(self, *owners):
        return self.wait_for(lambda: {c["owner"] for c in self.claims() if c.get("doing")}
                             == set(owners))

    # --- amounts

    def test_claims_never_add_up_to_more_than_is_left(self):
        with ThreadPoolExecutor(50) as ex:  # 27 free - 6 kept back = 21, so 4 of 5 GB
            rcs = list(ex.map(lambda i: self.dibs("claim", "mac:mem=5", owner=f"o{i}").returncode,
                              range(50)))
        self.assertEqual(sorted(rcs), [0] * 4 + [2] * 46)
        self.assertEqual(self.left()["mem"], 1)

    def test_only_the_unused_part_counts(self):
        self.run_job("big", owner="a")
        self.assertTrue(self.running("a"))
        self.state(used={"mem": 10, "disk": 0}, free={"mem": 17, "disk": 40})
        self.assertTrue(self.wait_for(lambda: any(c.get("used", {}).get("mem") == 10
                                                  for c in self.claims())))
        self.assertEqual(self.left()["mem"], 17 - 6 - 4)

    def test_a_job_that_uses_more_than_it_asked_for_never_adds_room(self):
        self.state(used={"mem": 20}, free={"mem": 7, "disk": 40})
        self.dibs("claim", "mac:mem=1", owner="a")
        self.edit(used={"mem": 20})
        self.assertEqual(self.left()["mem"], 1)

    def test_amounts_can_be_given_by_hand(self):
        r = self.dibs("claim", "mac:mem=2.5,disk=3", owner="a")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.left(), {"mem": 18.5, "disk": 27})

    def test_busy_says_what_is_short(self):
        self.state(free={"mem": 15, "disk": 40})
        r = self.dibs("claim", "mac:mem=14,disk=5", owner="a")
        self.assertEqual(r.returncode, 2)
        self.assertIn("5 GB mem short (needs 14, 9 left)", r.stderr)

    def test_a_running_job_keeps_its_share_when_it_shrinks(self):
        self.pool(measure_every=60, reserve={"mem": 6, "disk": 10})
        self.state(used={"mem": 10})
        self.run_job("big", owner="a")
        self.assertTrue(self.wait_for(lambda: any(c["used"].get("mem") for c in self.claims())))
        self.state(used={"mem": 0})  # gave its 10 back, and may take them again
        self.assertEqual(self.dibs("claim", "mac:mem=8", owner="b").returncode, 2)
        self.assertEqual(self.dibs("claim", "mac:mem=7", owner="b").returncode, 0)

    # --- output that is already there

    def test_rebuild_claims_what_is_missing_but_at_least_a_quarter(self):
        for there, still in ((12, 8), (18, 5), (30, 5)):  # "out" takes 20 GB in all
            with self.subTest(there=there):
                self.state(have={"disk": there}, had=[self.out], used={"disk": there},
                           free={"mem": 27, "disk": 10 + still - 1})
                r = self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a")
                self.assertEqual(r.returncode, 2)
                self.assertIn(f"1 GB disk short (needs {still}, {still - 1} left; "
                              f"{there} is there already)", r.stderr)
                self.state(free={"mem": 27, "disk": 10 + still})
                p = self.run_job("out", owner="a")
                self.assertTrue(self.running("a"))
                self.assertEqual(self.left()["disk"], 0)
                p.terminate()
                p.wait(timeout=15)

    def test_run_on_a_claim_that_is_there_never_waits_for_a_quarter_more(self):
        self.state(have={"disk": 18}, had=[self.out], free={"mem": 27, "disk": 30})
        self.assertEqual(self.dibs("claim", "mac:mem=1,disk=20", owner="a").returncode, 0)
        self.run_job("out", owner="a")
        self.assertTrue(self.running("a"))
        self.assertEqual(self.left()["disk"], 30 - 10 - 5)  # and gives the rest back
        self.assertIn("a: 1 GB mem, 23 GB disk (18 was there) (",
                      self.dibs("status", "mac").stdout)

    def test_finished_job_holds_only_what_its_output_takes(self):
        self.state(used={"mem": 1, "disk": 18}, outputs=[self.out], free={"mem": 27, "disk": 50})
        self.assertEqual(self.dibs("run", "mac:mem=1,disk=30", "--", *OK, owner="a").returncode, 0)
        self.assertEqual([c["hold"] for c in self.claims()], [{"disk": 18}])
        self.state(free={"mem": 27, "disk": 32})
        self.assertEqual(self.left(), {"mem": 21, "disk": 22})
        self.edit(hold={"disk": 30})  # as versions before this one left it
        self.assertEqual(self.left()["disk"], 22)
        self.assertEqual(self.dibs("claim", "mac:disk=22", owner="b").returncode, 0)
        self.assertEqual({c["owner"]: c["hold"]["disk"] for c in self.claims()},
                         {"a": 18, "b": 22})

    def test_finished_job_nobody_could_measure_holds_all_it_asked_for(self):
        self.state(used={"disk": 1}, outputs=[self.out], free={"mem": 27, "disk": 50})
        p = self.run_job("disk=20", owner="a")
        self.assertTrue(self.running("a"))
        self.state(broken="used")
        p.terminate()
        p.wait(timeout=15)
        self.assertEqual([c["hold"] for c in self.claims()], [{"disk": 20}])

    def test_rebuild_on_its_own_claim_needs_only_what_it_adds(self):
        self.state(used={"disk": 18}, outputs=[self.out], free={"mem": 27, "disk": 50})
        self.assertEqual(self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a").returncode, 0)
        self.state(have={"disk": 18}, had=[self.out])
        for estimate, free in (("mem=1,disk=20", 2), ("mem=2,disk=19", 1),
                               ("mem=1,disk=18", 0), ("mem=1,disk=17", 0)):
            with self.subTest(estimate=estimate):
                self.state(free={"mem": 27, "disk": 10 + free})
                r = self.dibs("run", f"mac:{estimate}", "--", *OK, owner="a")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual([c["hold"] for c in self.claims()], [{"disk": 18}])
        r = self.dibs("run", "mac:disk=20", "--", *OK, owner="a")
        self.assertIn("(needs 2, 0 left; 18 is there already)", r.stderr)
        self.state(free={"mem": 27, "disk": 12})
        self.assertEqual(self.dibs("run", "mac:disk=19", "--", *OK, owner="b").returncode, 2)
        self.run_job("disk=20", owner="a")
        self.assertTrue(self.running("a"))
        self.assertEqual(self.left()["disk"], 0)

    def test_a_job_with_other_output_gets_no_room_from_a_finished_one(self):
        other = str(self.dir.resolve() / "other")
        os.mkdir(other)
        self.state(used={"disk": 18}, outputs=[self.out, other], free={"mem": 27, "disk": 50})
        self.assertEqual(self.dibs("run", "mac:disk=20", "--", *OK, owner="a").returncode, 0)
        for have, had, more in ((1, [self.out], 19),  # writes over one of the two folders
                                (18, [self.out, "/"], 5)):  # and into one of someone else's
            with self.subTest(more=more):
                self.state(have={"disk": have}, had=had,
                           free={"mem": 27, "disk": 10 + more - 1})
                r = self.dibs("run", "mac:disk=20", "--", *OK, owner="a")
                self.assertIn(f"(needs {more}, {more - 1} left", r.stderr)

    def test_rebuild_after_the_output_was_deleted_needs_its_room_again(self):
        for claim_first, more in ((False, 20), (True, 18)):  # it has 2 of the 20 left
            with self.subTest(claim_first=claim_first):
                os.makedirs(self.out, exist_ok=True)
                self.state(used={"disk": 18}, outputs=[self.out], free={"mem": 27, "disk": 50})
                r = self.dibs("run", "mac:disk=20", "--", *OK, owner="a")
                self.assertEqual(r.returncode, 0)
                if claim_first:
                    self.assertEqual(self.dibs("claim", "mac:disk=20", owner="a").returncode, 0)
                os.rmdir(self.out)
                self.state(used={"disk": 0}, outputs=[], free={"mem": 27, "disk": 29})
                r = self.dibs("run", "mac:disk=20", "--", *OK, owner="a")
                self.assertIn(f"(needs {more}, {more - 1} left)", r.stderr)
                self.state(free={"mem": 27, "disk": 30})
                r = self.dibs("run", "mac:disk=20", "--", *OK, owner="a")
                self.assertEqual((r.returncode, self.claims()), (0, []))

    def test_the_same_amounts_find_the_claim_however_they_are_written(self):
        self.assertEqual(self.dibs("claim", "mac:mem=4,disk=20", owner="a").returncode, 0)
        r = self.dibs("run", "mac:disk=20.0,mem=4", "--", *OK, owner="a")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.claims(), [])

    def test_rebuild_that_cleans_first_keeps_its_room(self):
        self.pool(reserve={"mem": 6, "disk": 10}, measure_every=0.3)
        self.state(have={"disk": 12}, had=[self.out], used={"disk": 12},
                   free={"mem": 27, "disk": 18})
        self.run_job("out", owner="a")
        self.assertTrue(self.running("a"))
        self.state(used={"disk": 0}, free={"mem": 27, "disk": 30})  # it deleted the old 12
        self.assertTrue(self.wait_for(lambda: self.claims()[0]["used"].get("disk") == 0))
        self.assertEqual(self.left()["disk"], 0)

    def test_output_deleted_while_waiting_no_longer_counts(self):
        self.state(have={"disk": 18}, had=[self.out], free={"mem": 27, "disk": 12})
        self.run_job("out", owner="a")
        self.assertTrue(self.wait_for(self.tickets))
        self.state(have={}, had=[], free={"mem": 27, "disk": 20})  # 10 left, but it needs 20 now
        self.assertTrue(self.wait_for(lambda: len(self.calls("have")) > 1))
        time.sleep(1.5)
        self.assertEqual(self.claims(), [])
        self.state(free={"mem": 27, "disk": 30})
        self.assertTrue(self.running("a"))

    def test_output_deleted_right_before_the_claim_no_longer_counts(self):
        self.state(have={"disk": 18}, had=[self.out], free={"mem": 27, "disk": 18},
                   vanish="free")  # after dibs looked for it, before it claims
        r = self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a")
        self.assertEqual(r.returncode, 2)
        self.assertIn("(needs 20, 8 left)", r.stderr)

    def test_output_counts_only_with_its_folders(self):
        for had in ([], [str(self.dir / "nowhere")], [5], None):
            with self.subTest(had=had):
                self.state(have={"disk": 18}, had=had, free={"mem": 27, "disk": 18})
                r = self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a")
                self.assertIn("(needs 20, 8 left)", r.stderr)

    def test_waiter_ahead_counts_what_it_has(self):
        (self.dir / "queue").mkdir(exist_ok=True)  # avoid a kqueue wake on LEDGER when p joins
        self.state(have={"disk": 18}, had=[self.out], free={"mem": 27, "disk": 14})
        p = self.spawn("run", "--wait", "--poll", "30", f"mac:{JOBS['out']}", "--", *SLEEP,
                       owner="a")
        self.assertTrue(self.wait_for(self.tickets))
        self.assertIn("queued for", p.stderr.readline())  # past ledger_lock and into wait
        self.addCleanup(lambda: p.poll() is None and (p.terminate(), p.wait(timeout=15)))
        if hasattr(signal, "SIGSTOP"):  # or it hears the next line and starts
            p.send_signal(signal.SIGSTOP)
            self.addCleanup(p.send_signal, signal.SIGCONT)
        self.state(free={"mem": 27, "disk": 17})  # 7 left: a can go with its 5, so 2 for others
        self.assertEqual(self.dibs("claim", "mac:disk=3", owner="b").returncode, 2)
        self.assertEqual(self.dibs("claim", "mac:disk=2", owner="b").returncode, 0)

    def test_full_size_without_a_command_or_an_answer(self):
        self.state(have={"disk": 18}, had=[self.out], free={"mem": 27, "disk": 29})
        r = self.dibs("claim", "mac:mem=1,disk=20", owner="a")
        self.assertIn("(needs 20, 19 left)", r.stderr)
        self.assertEqual(self.dibs("run", "mac:mem=5", "--", *OK, owner="a").returncode, 0)
        self.assertEqual(self.calls("have"), [])  # nothing to look for: no command, or no disk
        self.state(broken="have")
        r = self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a")
        self.assertIn("(needs 20, 19 left)", r.stderr)
        self.assertEqual(len(self.calls("have")), 1)

    # --- the line

    def test_freeing_space_by_hand_moves_the_line(self):
        self.dibs("claim", "mac:mem=5", owner="x")
        self.state(free={"mem": 15, "disk": 40})
        w = self.waiter("mac:mem=14,disk=5", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        self.state(free={"mem": 30, "disk": 40})
        self.assertEqual(w.wait(timeout=10), 0)

    def test_device_and_pool_are_both_or_neither(self):
        self.state(free={"mem": 7, "disk": 40})
        self.waiter("gpu", "mac:mem=14,disk=5", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        self.assertEqual((self.holders(), self.claims()), ({}, []))
        self.assertEqual(self.dibs("claim", "gpu", owner="b").returncode, 0)

    def test_pool_is_not_claimed_when_the_device_is_taken(self):
        self.dibs("claim", "gpu", owner="b")
        self.assertEqual(self.dibs("claim", "gpu", "mac:mem=14,disk=5", owner="a").returncode, 2)
        self.assertEqual(self.claims(), [])

    # 27 GB free - 6 kept back - 1 the claim may still take
    def test_what_its_device_takes_is_part_of_the_claim(self):
        self.state(device_mem=4)
        self.dibs("claim", "gpu", "mac:mem=5", owner="a")
        self.assertEqual(self.left()["mem"], 20)
        self.assertEqual(self.dibs("claim", "mac:mem=20", owner="b").returncode, 0)

    def test_device_claimed_inside_a_job_is_part_of_its_claim(self):
        self.state(device_mem=4)
        self.inside("claim", "gpu")
        self.assertTrue(self.wait_for(lambda: self.left()["mem"] == 20))

    def around(self, *devices, owner="a", **env):
        """`dibs run` on these devices, one in the other, and in the last one a 5 GB job."""
        cmd = ("run", "mac:mem=5", "--", sys.executable, "-c", "import time; time.sleep(8)")
        for d in reversed(devices):
            cmd = ("run", d, "--", sys.executable, "-c", "import os, subprocess, sys; subprocess"
                   f".run([sys.executable, {DIBS!r}, *{list(cmd)!r}], "
                   f"env={{**os.environ, **{env!r}}})")
        p = self.spawn(*cmd, owner=owner)
        self.addCleanup(lambda: p.poll() is None and (p.terminate(), p.wait(timeout=15)))

    def test_job_inside_a_run_on_a_device_includes_the_device(self):
        """The usual shape of a script: hold the simulator, and in it ask for its memory."""
        self.state(device_mem=1)
        self.around("gpu", "phone")
        self.assertTrue(self.wait_for(lambda: self.left()["mem"] == 20 - 5 + 3))
        self.assertEqual(self.holders(), {"gpu": "a", "phone": "a"})

    def test_someone_elses_job_inside_a_run_on_a_device_does_not_include_it(self):
        self.state(device_mem=4)
        self.around("gpu", DIBS_OWNER="b")
        self.assertTrue(self.wait_for(lambda: self.claims()))
        time.sleep(1.5)
        self.assertEqual((self.holders(), self.left()["mem"]), ({"gpu": "a"}, 16))

    def test_leftover_of_an_ended_run_does_not_include_a_device_claimed_later(self):
        self.state(device_mem=4)
        old = self.dibs("run", "gpu", "--", sys.executable, "-c", "import os; print(os.environ["
                        "'DIBS_RUN_DEVICES'])", owner="a").stdout.strip().splitlines()[-1]
        self.assertIn("gpu", old)
        time.sleep(1.1)
        self.dibs("claim", "gpu", owner="a")
        self.dibs("claim", "mac:mem=5", owner="a", DIBS_RUN_DEVICES=old)
        self.assertEqual(self.left()["mem"], 16)

    def test_device_claimed_apart_is_no_part_of_a_claim(self):
        self.state(device_mem=4)
        self.dibs("claim", "gpu", owner="a")
        self.dibs("claim", "mac:mem=5", owner="a")
        self.assertEqual(self.left()["mem"], 16)
        self.dibs("claim", "gpu", "mac:mem=5", owner="a")  # now together
        self.assertEqual((len(self.claims()), self.left()["mem"]), (1, 20))

    def test_run_goes_on_with_a_claim_whose_device_is_running(self):
        self.dibs("claim", "gpu", "mac:mem=14", owner="a")
        self.state(device_mem=10, free={"mem": 11, "disk": 40})
        r = self.dibs("run", "mac:mem=14", "--", *OK, owner="a")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_released_device_no_longer_counts(self):
        self.state(device_mem=4, used={"disk": 2}, outputs=[self.out])
        self.dibs("claim", "gpu", "mac:mem=5", owner="a")
        self.edit(outputs=[self.out], used={"disk": 2})
        self.dibs("claim", "mac:mem=5", owner="a")
        self.assertEqual((len(self.claims()), self.left()["mem"]), (1, 20))
        self.dibs("release", "gpu", owner="a")
        self.assertEqual(self.left()["mem"], 16)

    def inside(self, *args, **env):
        """A job of a's that calls dibs with these arguments and then goes on."""
        self.run_job("mem=5", sys.executable, "-c", "import os, subprocess, sys, time; subprocess"
                     f".run([sys.executable, {DIBS!r}, *{args!r}], env={{**os.environ, **{env!r}}});"
                     "time.sleep(30)", owner="a")
        self.assertTrue(self.wait_for(lambda: "gpu" in self.holders()))

    def test_device_counts_for_one_claim_only(self):
        """The job started it, so it is in the job's family, but it was claimed with another."""
        self.inside("claim", "gpu", "mac:mem=3")
        job, = (c["id"] for c in self.claims() if c.get("doing") == "run")
        self.assertTrue(self.wait_for(lambda: self.calls("used")[-1][1] == job
                                      and self.calls("used")[-1][6] == ["gpu"]))

    def test_device_someone_else_claims_inside_a_job_is_no_part_of_it(self):
        self.state(device_mem=4)
        self.inside("claim", "gpu", DIBS_OWNER="b")
        time.sleep(1)
        self.assertEqual((self.holders(), self.left()["mem"]), ({"gpu": "b"}, 16))

    def test_waiters_share_one_look_at_a_device(self):
        self.pool(reserve={"mem": 6, "disk": 10}, measure_every=60)
        self.state(device_mem=4)
        self.dibs("claim", "gpu", "mac:mem=5", owner="a")
        for owner in "bcd":
            r = self.dibs("claim", "mac:mem=21", owner=owner)
            self.assertIn("needs 21, 20 left", r.stderr)
        self.assertEqual(len(self.calls("used")), 1)

    def test_waiter_that_fits_is_next_for_its_device(self):
        self.dibs("claim", "gpu", owner="x")
        self.spawn("claim", "gpu", "mac:mem=14,disk=5", "--wait", "--poll", "60", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        self.dibs("release", "gpu", owner="x")
        r = self.dibs("claim", "gpu", owner="b")
        self.assertEqual(r.returncode, 2)
        self.assertIn("next in line is a", r.stderr)

    def test_job_starts_if_all_it_asks_for_is_there_else_it_waits(self):
        self.dibs("claim", "mac:mem=14,disk=5", owner="x")  # leaves 7 mem, 25 disk
        a = self.waiter("mac:mem=14,disk=5", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        b = self.waiter("gpu", "mac:mem=5", owner="b")
        self.assertEqual(b.wait(timeout=10), 0)
        self.assertEqual(self.dibs("claim", "mac:mem=2,disk=20", owner="c").returncode, 0)
        self.assertIsNone(a.poll())
        self.dibs("release", "mac", owner="c")
        self.dibs("release", "mac", owner="x")
        self.assertEqual(a.wait(timeout=10), 0)

    def test_oldest_goes_first_if_both_fit(self):
        self.dibs("claim", "mac:mem=14", owner="x")
        self.spawn("claim", "mac:mem=14", "--wait", "--poll", "60", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        self.dibs("release", "mac", owner="x")  # 21 left, and a hasn't noticed yet
        self.assertEqual(self.dibs("claim", "mac:mem=8", owner="b").returncode, 2)
        self.assertEqual(self.dibs("claim", "mac:mem=7", owner="b").returncode, 0)

    def test_place_in_line_survives_a_slow_ledger(self):
        self.dibs("claim", "mac:mem=14,disk=5", owner="x")
        self.waiter("mac:mem=14,disk=5", owner="a")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        ticket, = self.tickets()
        hold = subprocess.Popen([sys.executable, "-c", f"""
import importlib.util, time
s = importlib.util.spec_from_file_location("d", {DIBS!r}); d = importlib.util.module_from_spec(s)
s.loader.exec_module(d)
with d.ledger_lock(): time.sleep(11)"""], env=self.env("z"))
        time.sleep(9)
        self.assertLess(time.time() - ticket.stat().st_mtime, 7)
        hold.wait()

    def test_holder_can_rebuild_behind_a_job_that_waits_for_disk(self):
        self.state(outputs=[self.out], used={"mem": 0, "disk": 20},
                   free={"mem": 27, "disk": 32})
        self.assertEqual(self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a").returncode, 0)
        self.state(free={"mem": 27, "disk": 12})
        self.waiter("mac:mem=20,disk=20", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        self.assertEqual(self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a").returncode, 0)

    # --- running

    def test_run_gives_back_memory_and_keeps_disk(self):
        self.state(outputs=[self.out], used={"mem": 3, "disk": 2})
        for code in (0, 7):
            r = self.dibs("run", "mac:mem=14,disk=5", "--", sys.executable, "-c",
                          f"import sys; sys.exit({code})", owner="a")
            self.assertEqual(r.returncode, code)
            c, = self.claims()
            self.assertEqual((c["hold"], c["doing"], c["outputs"]),
                             ({"disk": 2}, None, [self.out]))
            self.assertIn("dibs release mac", r.stderr)
        self.assertEqual(len(self.calls("stop")), 2)

    def test_run_that_leaves_nothing_leaves_no_claim(self):
        self.assertEqual(self.dibs("run", "mac:mem=14,disk=5", "--", *OK, owner="a").returncode, 0)
        self.assertEqual(self.claims(), [])

    def test_run_passes_the_helpers_environment(self):
        r = self.dibs("run", "mac:mem=5", "--", sys.executable, "-c",
                      "import os; print(os.environ['JOB_ENV'])", owner="a")
        self.assertEqual(len(r.stdout.strip()), 8)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_terminated_run_stops_its_command_and_gives_back(self):
        p = self.run_job("big", owner="a")
        self.assertTrue(self.running("a"))
        p.terminate()
        p.wait(timeout=10)
        self.assertEqual(self.claims(), [])
        self.assertEqual(len(self.calls("stop")), 1)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_killed_run_counts_until_its_command_ends(self):
        pidfile = self.dir / "pid"
        p = self.run_job("big", sys.executable, "-c",
                         f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid()));"
                         "time.sleep(30)", owner="a")
        self.assertTrue(self.wait_for(lambda: pidfile.exists() and pidfile.read_text()))
        p.kill()
        p.wait(timeout=10)
        self.assertEqual(self.dibs("claim", "mac:mem=14,disk=5", owner="b").returncode, 2)
        os.kill(int(pidfile.read_text()), signal.SIGKILL)
        self.assertTrue(self.wait_for(lambda: "died" in self.dibs("status", "mac").stdout))
        self.assertEqual(self.left()["mem"], 21)
        self.assertTrue(self.wait_for(
            lambda: self.dibs("claim", "mac:mem=14,disk=5", owner="b").returncode == 0))
        self.assertEqual({c["owner"] for c in self.claims()}, {"b"})
        self.assertEqual(len(self.calls("stop")), 1)
        final = [r for r in self.calls("used") if r[3]]
        self.assertEqual(len(final), 1)
        self.assertIsNone(final[0][4])  # its number may be another process by now
        self.assertLess(final[0][5], time.time() + 1)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_stop_while_starting_leaves_no_command_behind(self):
        for sig, rc in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            # The signal lands when the command has started but dibs doesn't know it yet.
            driver = f"""
import importlib.util, os, signal, subprocess, sys
signal.signal(signal.SIGINT, signal.default_int_handler)
s = importlib.util.spec_from_file_location("d", {DIBS!r}); d = importlib.util.module_from_spec(s)
s.loader.exec_module(d)
real = subprocess.Popen
def popen(argv, *a, **kw):
    if argv[0] == "sleep":  # or a survivor would keep our output open
        kw.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p = real(argv, *a, **kw)
    if argv[0] == "sleep":
        print(p.pid, flush=True)
        os.kill(os.getpid(), {int(sig)})
    return p
subprocess.Popen = popen
sys.argv = ["dibs", "run", "mac:mem=5", "--", "sleep", "40"]
d.main()"""
            r = subprocess.run([sys.executable, "-c", driver], env=self.env("a"), timeout=60,
                               capture_output=True, encoding="utf-8")
            pid = int(r.stdout)
            alive = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True,
                                   encoding="utf-8").stdout.startswith("sleep")
            if alive:
                os.kill(pid, signal.SIGKILL)
            self.assertEqual((alive, r.returncode, self.claims()), (False, rc, []), r.stderr)

    def test_claim_then_run_uses_the_same_claim(self):
        self.assertEqual(self.dibs("claim", "gpu", "mac:mem=14,disk=5", owner="a").returncode, 0)
        r = self.dibs("run", "mac:mem=14,disk=5", "--", *OK, owner="a")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.holders(), {"gpu": "a"})

    def test_two_runs_at_once_are_two_claims(self):
        self.pool()
        self.run_job("small", owner="a")
        self.assertTrue(self.running("a"))
        self.dibs("run", "mac:mem=5", "--", *OK, owner="a")
        self.assertEqual(len(self.claims()), 1)

    def test_nested_run_does_not_claim_twice(self):
        r = self.dibs("run", "mac:mem=14,disk=5", "--", sys.executable, DIBS, "run",
                      "mac:mem=14,disk=5", "--", *OK, owner="a")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_nested_run_that_needs_more_must_claim(self):
        r = self.dibs("run", "mac:mem=10", "--", sys.executable, DIBS, "run",
                      "mac:mem=14,disk=5", "--", *OK, owner="a")
        self.assertEqual(r.returncode, 2)
        self.assertIn("3 GB mem short (needs 14, 11 left)", r.stderr)

    def test_broken_settings_do_not_stop_a_running_job(self):
        r = self.dibs("run", "mac:mem=5", "--", sys.executable, "-c", "import time; time.sleep(1);"
                      f"open({str(self.dir / 'resources.json')!r}, 'w').write('oops');"
                      "time.sleep(2.5); print('done')", owner="a")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "done"), r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.claims(), [])

    def test_unused_claim_lapses(self):
        self.dibs("claim", "mac:mem=14,disk=5", owner="a")
        self.edit(t=time.time() - 16 * 60)
        self.assertEqual(self.dibs("claim", "mac:mem=14,disk=5", owner="b").returncode, 0)
        self.assertEqual({c["owner"] for c in self.claims()}, {"b"})

    def test_command_may_have_its_own_double_dash(self):
        show = [sys.executable, "-c", "import sys; print(sys.argv[1:])", "x", "--", "-y"]
        for name in ("mac:mem=5", "gpu"):
            r = self.dibs("run", "--note", "n", name, "--", *show, owner="a")
            self.assertIn("['x', '--', '-y']", r.stdout, r.stderr)

    def test_renewed_claim_that_nothing_runs_on_gives_its_memory_back(self):
        self.kept()
        self.assertEqual(self.dibs("claim", "mac:mem=1,disk=20", owner="a").returncode, 0)
        self.assertEqual(self.claims()[0]["hold"], {"mem": 1, "disk": 20})
        old = time.time() - 16 * 60
        self.edit(t=old, last_used=old - 60)
        self.assertEqual(self.left()["mem"], 21)
        self.dibs("claim", "gpu", "mac:mem=5", owner="b")
        self.assertEqual([c["hold"] for c in self.claims() if c["owner"] == "a"], [{"disk": 20}])

    def test_renewed_claim_stays_when_its_old_output_is_removed(self):
        self.kept()
        self.assertEqual(self.dibs("claim", "mac:mem=1,disk=20", owner="a").returncode, 0)
        os.rmdir(self.out)
        self.dibs("claim", "mac:mem=1", owner="b")
        self.assertEqual({c["owner"] for c in self.claims()}, {"a", "b"})

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_ctrl_c_stops_the_command_and_gives_back(self):
        # A test run started with & ignores Ctrl-C, and so would what it starts.
        self.addCleanup(signal.signal, signal.SIGINT,
                        signal.signal(signal.SIGINT, signal.default_int_handler))
        p = self.run_job("big", owner="a")
        self.assertTrue(self.running("a"))
        time.sleep(0.5)
        p.send_signal(signal.SIGINT)
        self.assertEqual(p.wait(timeout=10), 130)
        self.assertEqual(self.claims(), [])
        self.assertNotIn("Traceback", p.stderr.read())

    # --- giving back

    def kept(self, owner="a", **state):
        self.state(outputs=[self.out], used={"mem": 1, "disk": 20}, **state)
        r = self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner=owner)
        self.assertEqual(r.returncode, 0)

    def test_release_cleans(self):
        self.kept()
        r = self.dibs("release", "mac", owner="a")
        self.assertEqual((r.returncode, self.claims()), (0, []))
        self.assertEqual(len(self.calls("clean")), 1)

    def test_release_tells_the_helper_what_others_share(self):
        self.kept("a")
        self.kept("b")
        self.dibs("release", "mac", owner="a")
        self.assertEqual(self.calls("clean")[0][2], [self.out])
        self.dibs("release", "mac", owner="b")
        self.assertEqual(self.calls("clean")[1][2], [])

    def test_release_only_touches_your_own(self):
        self.kept("a")
        r = self.dibs("release", "mac", owner="b")
        self.assertIn("nothing of yours", r.stdout)
        r = self.dibs("release", f"mac:{self.claims()[0]['id']}", owner="b")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(len(self.claims()), 1)
        self.assertEqual(self.calls("clean"), [])

    def test_release_refuses_while_running(self):
        self.run_job("big", owner="a")
        self.assertTrue(self.running("a"))
        r = self.dibs("release", "mac", owner="a")
        self.assertEqual(r.returncode, 3)
        self.assertIn("still running", r.stderr)
        self.assertEqual(len(self.claims()), 1)

    def test_release_keeps_the_claim_when_cleaning_fails(self):
        self.kept()
        self.state(broken="clean")
        self.assertEqual(self.dibs("release", "mac", owner="a").returncode, 1)
        self.assertEqual(len(self.claims()), 1)
        self.state(broken=None)
        self.assertEqual(self.dibs("release", "mac", owner="a").returncode, 0)

    def test_output_nobody_could_look_for_is_not_lost(self):
        self.state(broken="used", outputs=[self.out])
        self.assertEqual(self.dibs("run", "mac:mem=1,disk=20", "--", *OK, owner="a").returncode, 0)
        self.assertEqual(self.claims()[0]["hold"], {"disk": 20})
        self.assertEqual(self.dibs("release", "mac", owner="a").returncode, 1)
        self.assertEqual(len(self.claims()), 1)
        self.state(broken=None)
        self.assertEqual(self.dibs("release", "mac", owner="a").returncode, 0)
        self.assertEqual((self.claims(), len(self.calls("clean"))), ([], 1))

    def test_two_cleanups_in_one_checkout_take_turns(self):
        self.kept("a")
        self.kept("b")
        self.state(hang="clean")
        self.spawn("release", "mac", owner="a")
        self.assertTrue(self.wait_for(lambda: self.calls("clean")))
        r = self.dibs("release", "mac", owner="b")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(len(self.calls("clean")), 1)
        self.assertEqual({c["owner"] for c in self.claims()}, {"a", "b"})

    def test_output_in_use_can_be_released_later(self):
        self.kept()
        self.state(later=True)
        r = self.dibs("release", "mac", owner="a")
        self.assertEqual(r.returncode, 3)
        self.assertIn("in use by java", r.stderr)
        self.assertEqual(self.claims()[0]["outputs"], [self.out])
        self.state(later=False)
        self.assertEqual(self.dibs("release", "mac", owner="a").returncode, 0)

    def test_output_deleted_by_hand_frees_the_claim(self):
        self.kept()
        os.rmdir(self.out)
        self.assertEqual(self.left()["disk"], 30)
        self.dibs("claim", "mac:mem=5", owner="b")
        self.assertEqual({c["owner"] for c in self.claims()}, {"b"})

    def test_release_waits_for_a_job_in_the_same_checkout(self):
        self.kept("a")
        self.run_job("small", owner="b")
        self.assertTrue(self.wait_for(lambda: any(c["doing"] for c in self.claims())))
        r = self.dibs("release", "mac", owner="a")
        self.assertEqual(r.returncode, 3)
        self.assertIn("b is running in the same checkout", r.stderr)
        self.assertEqual(self.calls("clean"), [])

    def test_no_job_starts_in_a_checkout_that_is_being_cleaned(self):
        self.kept("a")
        self.state(hang="clean")
        cleaner = self.spawn("release", "mac", owner="a")
        self.assertTrue(self.wait_for(lambda: self.calls("clean")))
        r = self.dibs("claim", "mac:mem=5", owner="b")
        self.assertEqual(r.returncode, 2)
        self.assertIn("being deleted", r.stderr)
        r = self.dibs("release", f"mac:{self.claims()[0]['id']}", "--force", owner="b")
        self.assertEqual(r.returncode, 3)
        self.assertIsNone(cleaner.poll())

    def test_old_claim_taken_up_again_is_not_forgotten(self):
        self.kept(free={"mem": 27, "disk": 32})
        self.state(free={"mem": 27, "disk": 12})
        self.edit(last_used=time.time() - 25 * 3600, t=time.time() - 25 * 3600)
        self.assertEqual(self.dibs("claim", "mac:mem=1,disk=20", owner="a").returncode, 0)
        self.waiter("mac:mem=1,disk=20", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        time.sleep(2)
        self.assertEqual(self.calls("clean"), [])

    def test_group_release_covers_both(self):
        self.dibs("claim", "gpu", "mac:mem=14,disk=5", "--as", "trip", owner="a")
        self.assertEqual(self.dibs("release", "trip", owner="a").returncode, 0)
        self.assertEqual((self.holders(), self.claims()), ({}, []))

    def test_forgotten_output_is_cleaned_only_when_someone_waits_for_disk(self):
        self.kept(free={"mem": 27, "disk": 32}, cleaned=20)
        self.state(free={"mem": 27, "disk": 12})
        self.edit(last_used=time.time() - 23 * 3600, t=time.time() - 23 * 3600)
        w = self.waiter("mac:mem=1,disk=20", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        time.sleep(1.5)
        self.assertEqual(self.calls("clean"), [])  # not a day old yet
        self.edit(last_used=time.time() - 25 * 3600, t=time.time() - 25 * 3600)
        self.assertEqual(w.wait(timeout=15), 0)
        self.assertEqual({c["owner"] for c in self.claims()}, {"b"})

    # --- refusing

    def test_needs_a_stable_owner(self):
        env = self.env("x")
        del env["DIBS_OWNER"]
        r = subprocess.run([sys.executable, DIBS, "claim", "mac:mem=14,disk=5"], env=env,
                           capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("DIBS_OWNER", r.stderr)

    def test_unknown_job(self):
        for bad in ("mac", "mac:huge", "mac:mem=", "mac:mem=-1", "mac:mem=nan", "mac:gpu=1",
                    "mac:mem=1,mem=2", "mac:mem=" + "9" * 400,
                    "gpu:big", "nope:big"):
            r = self.dibs("claim", bad, owner="a")
            self.assertEqual(r.returncode, 1, bad)
            self.assertNotIn("Traceback", r.stderr)

    def test_broken_or_hanging_helper_never_grants(self):
        self.pool(helper_timeout=2)
        for bad in ({"broken": "free"}, {"hang": "free"}):
            self.state(**{"broken": None, "hang": None, **bad})
            r = self.dibs("claim", "mac:mem=5", owner="a")
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("can't tell what is free", r.stderr)
        self.pool(helper=str(self.dir / "gone.py"), helper_timeout=2)
        self.assertEqual(self.dibs("claim", "mac:mem=5", owner="a").returncode, 2)
        self.assertEqual(self.dibs("claim", "gpu", owner="a").returncode, 0)  # devices still work

    # --- showing

    def test_status_row_has_no_owner(self):
        self.dibs("claim", "mac:mem=14,disk=5", "--note", "why", owner="a")
        self.waiter("mac:mem=14,disk=5", owner="b")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))
        rows = json.loads(self.dibs("status", "--json").stdout)
        row, = [r for r in rows if r["resource"] == "mac"]
        self.assertNotIn("owner", row)
        self.assertEqual(row["free"], {"mem": 27, "disk": 40})
        self.assertEqual(row["reserve"], {"mem": 6, "disk": 10})
        self.assertEqual(row["keep"], ["disk"])
        self.assertEqual([c["owner"] for c in row["claims"]], ["a"])
        self.assertEqual([w["owner"] for w in row["waiting"]], ["b"])
        self.assertEqual([r["resource"] for r in rows], ["gpu", "mac", "phone"])
        text = self.dibs("status").stdout
        self.assertIn("mac: 7 GB mem, 25 GB disk left to claim", text)
        self.assertRegex(text, r'  a: 14 GB mem, 5 GB disk \(\d+s\) — "why"')
        self.assertRegex(text, r"  queue: b \(\d+s")
        xbar = self.dibs("status", "--xbar").stdout
        self.assertRegex(xbar, r"^dibs ⏳1 · mem [█░]{5} · disk [█░]{5} \| color=#e08e24\n")
        self.assertRegex(xbar, r"Memory\s+[█░]{10} \| font=Menlo size=12 color=#e08e24")
        self.assertRegex(xbar, r"Storage\s+[█░]{10} \| font=Menlo size=12 color=#34b357")
        self.assertIn("7 GB left · 27 GB free · 6 GB reserve", xbar)
        self.assertIn("25 GB left · 40 GB free · 10 GB reserve", xbar)
        self.assertIn("--Waiting on memory (1)", xbar)
        self.assertNotIn("--Waiting on storage", xbar)
        self.assertIn("mac (14G mem, 5G disk)", xbar)

    def test_xbar_memory_and_storage_ui_and_actions(self):
        self.state(total={"mem": 48, "disk": 460})
        out2 = str(self.dir.resolve() / "build2")
        os.mkdir(out2)
        # Two kept build outputs (different sizes), then disk drops below reserve.
        self.state(outputs=[self.out], used={"mem": 1, "disk": 0.5})
        self.assertEqual(self.dibs("run", "mac:mem=1,disk=2", "--", *OK, owner="small").returncode, 0)
        self.state(outputs=[out2], used={"mem": 1, "disk": 2.5})
        self.assertEqual(self.dibs("run", "mac:mem=1,disk=3", "--", *OK, owner="big").returncode, 0)
        self.state(free={"mem": 24, "disk": 3}, used={"mem": 0, "disk": 0})
        self.assertEqual(self.dibs("claim", "mac:mem=4", "--note", "sim", owner="runner").returncode, 0)
        # Waiter needs 2 GB mem (fits) and 4 GB disk (blocked).
        self.waiter("mac:mem=2,disk=4", owner="waiter")
        self.assertTrue(self.wait_for(lambda: len(self.tickets()) == 1))

        plain = self.dibs("status", "--xbar").stdout
        self.assertRegex(plain, r"^dibs ⏳1 · mem [█░]{5} · disk █████ \| color=#e05d44\n")
        self.assertIn("14 GB left · 24 / 48 GB free · 6 GB reserve · 1 active (4 GB)", plain)
        self.assertIn("0 GB left · 3 / 460 GB free · 10 GB reserve (7 under) · 2 kept (3 GB)", plain)
        self.assertIn("Storage  ██████████ | font=Menlo size=12 color=#e05d44", plain)
        self.assertLess(plain.index("--big · 2.5 GB"), plain.index("--small · 0.5 GB"))
        self.assertIn("--Waiting on storage (1)", plain)
        self.assertNotIn("--Waiting on memory", plain)
        self.assertNotIn("Clean output", plain)
        self.assertNotIn("Force release", plain)

        bar = self.dibs("status", "--xbar",
                        SWIFTBAR_PLUGIN_PATH="/x/My Plugins/dibs.5s.sh").stdout
        top = bar.splitlines()[0]
        self.assertRegex(top, r'^dibs ⏳1 \| image=iVBOR[A-Za-z0-9+/=]+ tooltip="Memory: 14 GB left · Storage: 0 GB left"$')
        self.assertRegex(bar, r'\nMemory \| color=#34b357 image=iVBOR[A-Za-z0-9+/=]+ tooltip="14 GB left"\n')
        self.assertRegex(bar, r'\nStorage \| color=#e05d44 image=iVBOR[A-Za-z0-9+/=]+ tooltip="0 GB left"\n')
        self.assertIn('----Force release… | bash="/x/My Plugins/dibs.5s.sh" param1=force-pool param2=mac:', bar)
        self.assertIn('----Clean output (2.5 GB)… | bash="/x/My Plugins/dibs.5s.sh" param1=clean-claim param2=mac:', bar)
        self.assertIn('--Clean all kept outputs (3 GB)… | bash="/x/My Plugins/dibs.5s.sh" param1=clean-kept param2=mac ', bar)

    def test_xbar_pool_sanitizes_ledger_text(self):
        evil = "a | b\x85--Fake | bash=/usr/bin/say hi"
        self.assertEqual(self.dibs("claim", "mac:mem=2", "--note", evil, owner="bad|owner").returncode, 0)
        out = self.dibs("status", "--xbar",
                        SWIFTBAR_PLUGIN_PATH="/x/dibs.5s.sh").stdout
        lines = out.splitlines()
        self.assertFalse(any(l.startswith("--Fake") for l in lines), out)
        claim_row = next(l for l in lines if "bad¦owner" in l)
        self.assertEqual(claim_row.count("|"), 1, claim_row)
        self.assertIn("a ¦ b", claim_row)

    def test_xbar_pool_error_drops_checkmark(self):
        self.state(broken="free")
        out = self.dibs("status", "--xbar").stdout
        self.assertTrue(out.startswith("dibs mac ⚠ | color=#e05d44\n"), out)
        self.assertNotIn("✓", out.splitlines()[0])
        self.assertIn("mac — can't tell what is free", out)

    def test_every_finished_job_is_logged_with_its_peak(self):
        self.state(used={"mem": 9, "disk": 0})
        self.dibs("run", "mac:mem=14,disk=5", "--", sys.executable, "-c",
                  "import time; time.sleep(1)", owner="a")
        row = json.loads((self.dir / "pools" / "mac.log.jsonl").read_text())
        self.assertEqual((row["job"], row["peak"]["mem"], row["exit"]), (JOBS["big"], 9, 0))

    def test_past_shows_what_jobs_really_used(self):
        self.assertIn("no finished job", self.dibs("past", "mac").stdout)
        for used, note, cmd in ((9, "app build", "import time; time.sleep(1)"),
                                (3, "unit tests", "import time, sys; time.sleep(1); sys.exit(5)")):
            self.state(used={"mem": used, "disk": 2})
            r = self.dibs("run", "--note", note, "mac:mem=4,disk=3", "--",
                          sys.executable, "-c", cmd, owner="a")
            self.assertIn(f"gave back mac:mem=4,disk=3; used at most {used} GB mem, 2 GB disk",
                          r.stderr)
        first, second = self.dibs("past", "mac").stdout.splitlines()
        self.assertRegex(first, r'^9 GB mem, 2 GB disk \(claimed mem=4,disk=3\), \d+s, a in '
                                r'.+: "app build"$')
        self.assertRegex(second, r'^3 GB mem, 2 GB disk .+: "unit tests", failed \(5\)$')
        self.assertEqual(self.dibs("past", "mac", "UNIT").stdout.splitlines(), [second])
        self.assertEqual(self.dibs("past", "gpu").returncode, 1)

    def test_a_name_is_no_estimate(self):
        for ask in ("mac:android", "mac"):
            r = self.dibs("claim", ask, owner="a")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("Give your best estimate, like mac:mem=N,disk=N", r.stderr)
            self.assertIn("dibs past mac", r.stderr)


if __name__ == "__main__":
    unittest.main()
