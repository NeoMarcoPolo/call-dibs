"""Devices that come and go: black-box tests for the live list and for waiting claims that
listen. Stdlib only: python3 -m unittest discover tests"""
import json
import select
import shutil
import socket
import tempfile
import time
import unittest
from pathlib import Path

import test_dibs

needs_ears = unittest.skipUnless(hasattr(select, "kqueue"), "nothing to listen with here")

# Stands in for the program that knows the machine. It reads what is connected from now.json.
HELPER = '''
import json, os, socket
from pathlib import Path
HERE = Path(__file__).parent
FORGET = {"simulator"}

def look(start=False):
    first = HERE / "first.json"  # what only the first one to look sees
    now = json.loads((first if first.exists() else HERE / "now.json").read_text())
    first.unlink(missing_ok=True)
    if start:
        (HERE / "started").touch()
    if now.get("crash"):
        raise RuntimeError("helper broke")
    return now["found"], now.get("failed", {})

def name(found):
    if (HERE / "nameless").exists():
        raise OSError("it does not answer")
    with open(HERE / "named", "a") as f:
        f.write(found["id"] + "\\n")
    return found["what"]

def listen():
    if (HERE / "broken.ear").exists():
        s = socket.socket()
        s.close()
        return ([s] if (HERE / "broken.ear").read_text() else None), []
    if not (HERE / "ear.port").exists():
        return [], [str(HERE / "bell")]
    try:
        port = int((HERE / "ear.port").read_text())
        return [socket.create_connection(("127.0.0.1", port), 2)], []
    except OSError:
        return [None], []
'''


def phone(serial, what, **more):
    return dict({"kind": "phone", "id": serial, "what": what, "there": True}, **more)


def sim(udid, what):
    return {"kind": "simulator", "id": udid, "what": what, "there": True}


class DevicesTest(unittest.TestCase):
    env, dibs, ticket, tickets = (test_dibs.DibsTest.env, test_dibs.DibsTest.dibs,
                                  test_dibs.DibsTest.ticket, test_dibs.DibsTest.tickets)
    wait_for, spawn = test_dibs.DibsTest.wait_for, test_dibs.DibsTest.spawn

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(test_dibs.clean_up, self.tmp)
        self.dir = Path(self.tmp.name) / "ledger"
        self.mac = Path(self.tmp.name) / "mac"
        self.dir.mkdir()
        (self.mac / "bell").mkdir(parents=True)
        (self.mac / "helper.py").write_text(HELPER)
        (self.dir / "resources.json").write_text(json.dumps(
            {"c2": "dev lock", "devices": {"devices": str(self.mac / "helper.py")}}))
        self.now(phone("AAA", "Pixel 3"))

    def now(self, *found, **more):
        """What is connected from now on, without a word to anyone."""
        tmp = self.mac / "now.tmp"
        tmp.write_text(json.dumps(dict(found=found, **more)))
        tmp.replace(self.mac / "now.json")

    def ring(self):
        (self.mac / "bell" / str(time.time())).touch()

    def rows(self, *args):
        return {r["resource"]: r for r in json.loads(self.dibs("status", *args, "--json").stdout)}

    def waiter(self, *args, owner="b", poll="60"):
        """A waiting claim that only looks again by itself after a minute."""
        p = self.spawn("claim", "--wait", "--poll", poll, *args, owner=owner)
        self.assertTrue(self.wait_for(self.tickets), "never joined the line")
        time.sleep(0.5)
        return p

    # --- the list

    def test_new_phone_is_added_by_itself_and_can_be_claimed(self):
        self.now(phone("AAA", "Pixel 3"), phone("BBB", "Luke's Galaxy S21+"))
        self.assertIn("pixel-3", self.rows())
        self.assertEqual(self.dibs("claim", "lukes-galaxy-s21").returncode, 0)
        self.assertIn("held by a", self.dibs("status", "lukes-galaxy-s21").stdout)

    def test_phone_keeps_its_name(self):
        self.rows()
        self.now(phone("AAA", "Renamed by someone"), phone("BBB", "Pixel 3"))
        self.assertEqual(set(self.rows()), {"c2", "pixel-3", "pixel-3-2"})
        self.rows()
        self.assertEqual((self.mac / "named").read_text().split(), ["AAA", "BBB"])  # asked once

    def test_name_can_be_changed_in_the_file(self):
        self.rows()
        f = self.dir / "devices.json"
        f.write_text(f.read_text().replace('"pixel-3"', '"pixel3"'))
        self.assertEqual(self.dibs("claim", "pixel3").returncode, 0)
        self.assertNotIn("pixel-3", self.rows())

    def test_broken_names_file_is_an_error_and_stays_as_it_is(self):
        self.rows()
        f = self.dir / "devices.json"
        f.write_text('{"pixel3": oops')
        r = self.dibs("claim", "pixel-3")
        self.assertEqual((r.returncode, "devices.json is not valid JSON" in r.stderr), (1, True))
        self.assertEqual(f.read_text(), '{"pixel3": oops')

    def test_new_name_never_takes_a_hand_written_one(self):
        self.now(phone("AAA", "c2"))
        self.assertIn("c2-2", self.rows())

    def test_unplugged_phone_disappears_from_the_list(self):
        self.rows()
        self.now()
        self.assertEqual(set(self.rows()), {"c2"})
        self.assertIn("not connected since", self.dibs("status", "pixel-3").stdout)

    def test_unplugged_phone_stays_listed_while_held_or_waited_for(self):
        self.now(phone("AAA", "Pixel 3"), phone("BBB", "Galaxy"))
        self.dibs("claim", "pixel-3")
        self.now()
        self.ticket("b", "galaxy")
        out = self.dibs("status").stdout
        self.assertRegex(out, r"pixel-3: held by a .*not connected since")
        self.assertRegex(out, r"galaxy: not connected since .*\n  queue: b")

    def test_phone_that_is_not_ready_says_why(self):
        self.rows()
        self.now(phone("AAA", "Pixel 3", there=False, why="allow USB debugging on it"))
        r = self.dibs("claim", "pixel-3")
        self.assertEqual((r.returncode, "allow USB debugging on it" in r.stderr), (2, True))
        self.assertIn("allow USB debugging on it", self.dibs("status").stdout)

    def test_new_phone_that_is_not_ready_is_shown_but_named_later(self):
        self.now(phone("CCC", "", there=False, why="allow USB debugging on it"))
        self.assertIn("ccc: allow USB debugging on it", self.dibs("status").stdout)
        self.assertEqual(self.dibs("claim", "--wait", "ccc").returncode, 1)  # not its name yet
        self.now(phone("CCC", "Galaxy"))
        self.assertEqual(set(self.rows()), {"c2", "galaxy"})

    def test_deleted_simulator_is_forgotten(self):
        self.now(sim("U1", "sim iPhone 17"))
        self.assertIn("sim-iphone-17", self.rows())
        self.now()
        r = self.dibs("claim", "sim-iphone-17")
        self.assertEqual((r.returncode, "known: c2" in r.stderr), (1, True))
        self.now(sim("U2", "sim iPhone 17"))
        self.assertIn("sim-iphone-17", self.rows())
        self.now(sim("U3", "sim iPhone 17"))  # deleted and made again
        self.assertEqual(set(self.rows()), {"c2", "sim-iphone-17"})

    def test_typo_is_an_error_even_with_wait(self):
        r = self.dibs("claim", "--wait", "pixle-3")
        self.assertEqual((r.returncode, "pixel-3" in r.stderr), (1, True))

    def test_the_list_itself_cannot_be_claimed(self):
        self.assertEqual(self.dibs("claim", "devices").returncode, 1)
        self.assertNotIn("devices", self.rows())

    def test_group_cannot_be_named_like_a_device(self):
        self.assertEqual(self.dibs("claim", "c2", "--as", "pixel-3").returncode, 1)

    def test_nothing_is_marked_gone_when_nobody_can_tell(self):
        self.rows()
        self.now(failed={"phone": "adb does not answer"})
        self.assertIn("adb does not answer", self.dibs("claim", "pixel-3").stderr)
        self.assertNotIn("gone", (self.dir / "devices.json").read_text())
        self.now(crash=True)
        r = self.dibs("claim", "pixel-3")
        self.assertEqual((r.returncode, "helper broke" in r.stderr), (2, True))
        self.assertEqual(self.dibs("claim", "c2").returncode, 0)  # the rest goes on

    def test_strange_answer_from_the_helper_stops_nothing_else(self):
        self.rows()
        for found, failed in (([{"id": "AAA"}], {}), ([phone(["AAA"], "x")], {}), ([], None),
                              ([phone("AAA", "", there="no")], {})):
            with self.subTest(found=found, failed=failed):
                self.now(*found, failed=failed)
                self.assertEqual(self.dibs("claim", "c2").returncode, 0)
                self.assertIn("c2: held by a", self.dibs("status").stdout)
                self.assertEqual(self.dibs("claim", "pixel-3").returncode, 2)
                self.assertNotIn("gone", (self.dir / "devices.json").read_text())

    def test_phone_that_is_reported_twice_is_one_phone(self):
        self.now(phone("AAA", "Pixel 3"), phone("AAA", "Pixel 3"))
        self.assertEqual(set(self.rows()), {"c2", "pixel-3"})

    def test_phone_that_does_not_say_what_it_is_still_gets_a_name(self):
        (self.mac / "nameless").touch()
        self.assertEqual(set(self.rows()), {"c2", "phone"})
        (self.mac / "nameless").unlink()
        self.now(phone("AAA", "Pixel 3"), phone("BBB", 7))
        self.assertEqual(set(self.rows()), {"c2", "phone", "7"})

    def test_outdated_look_changes_nothing(self):
        self.now(sim("U1", "sim iPhone 17"), phone("AAA", "Pixel 3"))
        self.rows()
        (self.mac / "first.json").write_text(json.dumps({"found": []}))
        self.assertEqual(set(self.rows()), {"c2", "pixel-3", "sim-iphone-17"})
        self.assertEqual((self.mac / "named").read_text().split(), ["U1", "AAA"])
        self.assertNotIn("gone", (self.dir / "devices.json").read_text())

    def test_only_a_claim_for_a_device_may_start_things(self):
        self.dibs("status")
        self.dibs("claim", "c2")
        self.assertFalse((self.mac / "started").exists())
        self.dibs("claim", "pixel-3")
        self.assertTrue((self.mac / "started").exists())

    def test_menu_bar_shows_a_missing_phone_only_when_it_matters(self):
        self.rows()
        self.now()
        self.assertNotIn("pixel-3", self.dibs("status", "--xbar").stdout)
        self.ticket("b", "pixel-3")
        self.assertIn("pixel-3 — not connected since", self.dibs("status", "--xbar").stdout)

    # --- the line

    def test_unplugged_phone_cannot_be_claimed(self):
        self.rows()
        self.now()
        r = self.dibs("claim", "pixel-3", "c2")
        self.assertEqual((r.returncode, "not connected since" in r.stderr), (2, True))
        self.assertNotIn("owner", self.rows()["c2"])

    def test_holder_keeps_a_phone_that_drops(self):
        self.dibs("claim", "pixel-3")
        self.now()
        self.assertIn("held by a", self.dibs("claim", "pixel-3", owner="b").stderr)
        self.now(phone("AAA", "Pixel 3"))
        self.assertIn("held by a", self.dibs("claim", "pixel-3", owner="b").stderr)
        self.assertEqual(self.dibs("release", "pixel-3").returncode, 0)

    def test_waiter_for_a_missing_phone_holds_nobody_up(self):
        self.rows()
        self.now()
        self.ticket("b", "c2", "pixel-3")
        self.assertEqual(self.dibs("claim", "c2").returncode, 0)

    def test_waiter_gets_the_phone_when_it_is_back(self):
        self.rows()
        self.now()
        p = self.waiter("pixel-3", poll="1")
        self.now(phone("AAA", "Pixel 3"))
        self.assertEqual(p.wait(10), 0)
        self.assertEqual(self.rows()["pixel-3"]["owner"], "b")

    def test_waiting_for_a_deleted_simulator_ends(self):
        self.now(sim("U1", "sim iPhone 17"))
        self.dibs("claim", "sim-iphone-17")
        p = self.waiter("sim-iphone-17", poll="1")
        self.now()
        self.assertEqual(p.wait(10), 1)
        self.assertFalse(self.tickets())

    def test_wait_command_also_waits_for_the_phone(self):
        self.rows()
        self.now()
        r = self.dibs("wait", "pixel-3", "--timeout", "1", "--poll", "1")
        self.assertEqual((r.returncode, "not connected since" in r.stderr), (4, True))
        self.now(phone("AAA", "Pixel 3"))
        self.assertEqual(self.dibs("wait", "pixel-3", "--timeout", "1").returncode, 0)

    # --- listening

    @needs_ears
    def test_waiter_hears_a_release(self):
        self.dibs("claim", "c2")
        p = self.waiter("c2")
        self.dibs("release", "c2")
        self.assertEqual(p.wait(10), 0)

    @needs_ears
    def test_waiter_hears_a_phone_come_back(self):
        self.rows()
        self.now()
        p = self.waiter("pixel-3")
        self.now(phone("AAA", "Pixel 3"))
        self.assertIsNone(p.poll())
        self.ring()
        self.assertEqual(p.wait(10), 0)

    @needs_ears
    def test_waiter_hears_it_over_a_connection_and_survives_losing_it(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        server.settimeout(10)
        (self.mac / "ear.port").write_text(str(server.getsockname()[1]))
        self.rows()
        self.now()
        p = self.waiter("pixel-3", poll="2")
        first, _ = server.accept()
        first.close()                      # the other side stops ...
        second, _ = server.accept()        # ... and the claim connects again
        self.addCleanup(second.close)
        self.assertIsNone(p.poll())
        self.now(phone("AAA", "Pixel 3"))
        second.sendall(b"x" * 200_000)     # more than one read
        self.assertEqual(p.wait(10), 0)

    @needs_ears
    def test_waiter_connects_once_the_other_side_is_there(self):
        spot = socket.create_server(("127.0.0.1", 0))
        port = spot.getsockname()[1]
        spot.close()
        (self.mac / "ear.port").write_text(str(port))  # nobody answers there yet
        self.rows()
        self.now()
        p = self.waiter("pixel-3", poll="1")
        server = socket.create_server(("127.0.0.1", port))
        self.addCleanup(server.close)
        server.settimeout(10)
        server.accept()[0].close()
        self.assertIsNone(p.poll())

    @needs_ears
    def test_listening_costs_next_to_nothing(self):
        import resource
        self.dibs("claim", "c2")
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        p = self.waiter("c2", poll="1")
        time.sleep(4)
        p.terminate()
        p.wait(10)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        self.assertLess(after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime, 1)

    def test_waiter_goes_on_when_listening_breaks(self):
        self.rows()
        self.now()
        (self.mac / "broken.ear").write_text("a closed connection")
        p = self.waiter("pixel-3", poll="1")
        self.now(phone("AAA", "Pixel 3"))
        self.assertEqual(p.wait(10), 0)
        (self.mac / "broken.ear").write_text("")  # not even a list
        q = self.waiter("pixel-3", poll="1", owner="c")
        self.dibs("release", "pixel-3", owner="b")
        self.assertEqual(q.wait(10), 0)

    def test_works_without_any_way_to_listen(self):
        shutil.rmtree(self.mac / "bell")
        self.dibs("claim", "c2")
        p = self.waiter("c2", poll="1")
        self.dibs("release", "c2")
        self.assertEqual(p.wait(10), 0)


if __name__ == "__main__":
    unittest.main()
