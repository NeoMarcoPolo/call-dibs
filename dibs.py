#!/usr/bin/env python3
"""dibs — call dibs on shared stuff.

A tiny advisory lock ledger for physical resources shared by humans and AI
agents: test phones, GPUs, staging environments, the label printer. One JSON
file per resource. No daemon, no dependencies — Python 3.9+ stdlib only.
macOS / Linux / Windows.

    dibs claim gpu-0 --note "training run"
    dibs status
    dibs release gpu-0

A lock is held until it is released. If a holder vanished, break the lock
with `dibs release <r> --force` (loud on purpose).

Ledger dir:  $DIBS_DIR   (default ~/.dibs)
Owner id:    $DIBS_OWNER (default user@host:pid<ppid> — set a stable one!)
Resources:   $DIBS_DIR/resources.json — you write it by hand or enable
             official plugins with `dibs plugin add <name>`:
             {"gpu-0": "the shared GPU", "phone-a": "test phone"}
             Only defined names can be claimed. Claim/release/status never
             edit this file; only `dibs plugin add/remove` does.

Claiming several resources in one call takes them all-or-nothing and forms
a group (auto-named, or `--as NAME`); release the group to drop them all:

    dibs claim phone-a gpu-0      ->  group g-3fa2c1: gpu-0, phone-a
    dibs release g-3fa2c1

`claim --wait` waits in line: waiters get their turn oldest first, and a
claim without --wait can't jump ahead of one. A waiter still blocked on
something else doesn't hold up devices it isn't using yet. Its place lasts
only while the wait runs.

A pool is a resource you claim an amount of, such as this machine's memory
and disk. Its entry in resources.json names a helper program that measures
it (see README, "Pools"):

    dibs run --wait mac:mem=14,disk=4 -- ./gradlew assembleDebug
    dibs claim --wait phone-a mac:mem=4,disk=2
    dibs past mac                 # what finished jobs really used, for your next estimate
    dibs release mac              # delete the job's output, give back its disk

Exit codes:  0 ok · 2 busy · 3 not held by you · 4 wait timeout · 1 error
"""
import argparse
import base64
import errno
import getpass
import json
import math
import os
import re
import signal
import socket
import struct
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

__version__ = "0.5.1"

LEDGER = Path(os.environ.get("DIBS_DIR", Path.home() / ".dibs"))
QUEUE = LEDGER / "queue"  # one ticket per waiting claim
STALE = 15  # seconds without a heartbeat before a waiter counts as gone
BUSY_WAIT = 10  # seconds to wait out another process holding a lock file (Windows)
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
POOLS = LEDGER / "pools"  # one folder per pool, one file per claim
DEVICES = LEDGER / "devices.json"  # connected devices seen so far: name -> id, and since when gone
PLUGINS = LEDGER / "plugins"  # optional user drop-in plugins
BUNDLED_PLUGINS = Path(__file__).resolve().parent / "dibs_plugins"
LAPSE = 15 * 60  # seconds a pool claim may sit there before anything runs on it
REBUILD = 0.25  # a job that writes over its old output still needs this share of its size


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def age_str(ts):
    try:
        since = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return "?"
    secs = int((datetime.now(timezone.utc) - since).total_seconds())
    if secs < 90:
        return f"{secs}s"
    if secs < 5400:
        return f"{secs // 60}m"
    if secs < 129600:
        return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"
    return f"{secs // 86400}d"


def default_owner():
    o = os.environ.get("DIBS_OWNER")
    if o:
        return o
    return f"{getpass.getuser()}@{socket.gethostname().split('.')[0]}:pid{os.getppid()}"


def lock_path(resource):
    if not NAME_RE.match(resource):
        raise SystemExit(f"dibs: bad resource name {resource!r} "
                         "(letters/digits/._- only)")
    return LEDGER / f"{resource}.lock.json"


def wait_out_busy(op):
    """Return op(), waiting out another process that holds a lock file for an
    instant (Windows).

    Windows refuses to delete a file while another process has it open
    without FILE_SHARE_DELETE, and Python's open() never passes that flag;
    it also refuses to open a file while another process is deleting it.
    So a release that lands while anything reads the lock (a `claim --wait`
    polling it, `status`, a script reading the JSON) fails, and so does a
    read that lands while someone else releases. Both hold the file for well
    under a millisecond: wait them out. A file still busy after BUSY_WAIT
    seconds raises, and so does anything else."""
    deadline = time.monotonic() + BUSY_WAIT
    delay = 0.01
    while True:
        try:
            return op()
        except PermissionError as e:
            # unlink reports the sharing violation itself (WinError 32);
            # open() goes through the C runtime, which turns it into a bare
            # EACCES with no winerror.
            if (os.name != "nt" or getattr(e, "winerror", None) not in (32, None)
                    or time.monotonic() > deadline):
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.5)


def read_lock(path):
    try:
        return json.loads(wait_out_busy(path.read_text))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def unlink_lock(path):
    """Delete a lock file; a lock that is already gone is fine."""
    try:
        wait_out_busy(path.unlink)
    except FileNotFoundError:
        pass


def registry():
    """Hand-written {"name": "description"} map, or None if absent."""
    try:
        reg = json.loads((LEDGER / "resources.json").read_text())
        if isinstance(reg, dict):
            return reg
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as e:
        raise SystemExit(f"dibs: {LEDGER / 'resources.json'} is not valid JSON: {e}")
    raise SystemExit(f"dibs: {LEDGER / 'resources.json'} must be a JSON object "
                     '{"name": "description"}')


NO_REGISTRY = (f"dibs: no resources defined yet. Create {LEDGER / 'resources.json'} "
               'by hand, e.g. {"gpu-0": "the shared GPU", "phone-a": "test phone"}')


def check_names(names, live):
    """Every claim target must be in the registry or a device seen before."""
    reg = registry()
    if not reg:
        raise SystemExit(NO_REGISTRY)
    known = {n for n, entry in reg.items() if not is_device_list(entry)}
    known |= {n for n, d in live.items() if not d.get("unnamed")}
    for name in names:
        if name not in known:
            raise SystemExit(f"dibs: {name!r} is not defined in resources.json "
                             f"(known: {', '.join(sorted(known))})")


def split_names(names):
    """Claim targets as (devices, wants): wants maps each pool to the job,
    the amounts it needs and the checkout it is for."""
    devices, wants, reg = [], {}, registry() or {}
    live = live_devices(start=any(n.partition(":")[0] not in reg for n in names))
    for name in names:
        pool, colon, ask = name.partition(":")
        check_names([pool], live)
        cfg = pool_config(pool)
        if cfg is None:
            if colon:
                raise SystemExit(f"dibs: {pool!r} is one thing, not a pool; claim it as {pool}")
            devices.append(name)
            continue
        if pool in wants:
            raise SystemExit(f"dibs: ask for {pool} once per call, with the total amount")
        wants[pool] = {"job": ask, "want": parse_ask(pool, cfg, ask), "root": checkout()}
    return sorted(set(devices)), wants


def parse_ask(pool, cfg, ask):
    """'mem=4,disk=2' -> {"mem": 4, "disk": 2}"""
    want = {}
    for part in ask.split(",") if "=" in ask else []:
        kind, _, number = part.partition("=")
        if (kind not in cfg["reserve"] or kind in want
                or not re.match(r"^\d{1,9}(\.\d+)?\Z", number)):
            want = None
            break
        want[kind] = float(number)
    if not want:
        raise SystemExit(f"dibs: how much of {pool} will it use at most? Give your best estimate, "
                         f"like {pool}:{','.join(f'{k}=N' for k in cfg['reserve'])}. "
                         f"What earlier jobs used: dibs past {pool}")
    return want


def checkout():
    """The git checkout we are in, or just the current folder."""
    here = Path.cwd()
    return str(next((d for d in (here, *here.parents) if (d / ".git").exists()), here))


def holder_line(resource, rec):
    note = f' — "{rec["note"]}"' if rec.get("note") else ""
    grp = f" [group {rec['group']}]" if rec.get("group") else ""
    gone = f" · {rec['missing']}" if rec.get("missing") else ""
    return (f"{resource}: held by {rec['owner']} "
            f"since {rec['since']} ({age_str(rec['since'])} ago){note}{grp}{gone}")


def queue_line(resource, waiting):
    def one(w):
        also = " ".join(f"+{r}" for r in w["resources"] if r != resource)
        return f"{w['owner']} ({age_str(w['since'])}{', ' + also if also else ''})"
    return "  queue: " + ", ".join(one(w) for w in waiting)


def ledger_rows(asked=()):
    """All resources: registry entries, connected devices and any live locks,
    each with the line waiting for it (the "waiting" key only when someone
    waits). A device that is gone is left out unless someone holds it, waits
    for it or `asked` for it."""
    reg, live = registry() or {}, live_devices()
    rows = {name: {"resource": name, "description": desc}
            for name, desc in sorted(reg.items())
            if isinstance(desc, str) or pool_config(name, reg)}  # lists are groups
    for name in rows:
        if not isinstance(reg[name], str):
            rows[name] = pool_row(name)
    for name, d in live.items():
        rows[name] = {"resource": name, "description": d.get("what", "")}
        if not d["there"]:
            rows[name]["missing"] = d["why"]
    rows = dict(sorted(rows.items()))
    for rec in current_locks():
        name = rec["resource"]
        desc = reg.get(name, "")
        if name not in rows:
            rec.setdefault("description", desc if isinstance(desc, str) else "")
        rows[name] = {**rows.get(name, {}), **rec}
    for t in live_tickets():
        for r in t["resources"]:
            rows.setdefault(r, {"resource": r, "description": ""}).setdefault(
                "waiting", []).append(
                {k: t[k] for k in ("owner", "since", "note", "resources", "host", "wants")
                 if k in t})
    return [r for name, r in rows.items() if r.get("owner") or r.get("waiting")
            or name in asked or "gone" not in live.get(name, {})]


def try_claim_one(resource, owner, note, group=None):
    """Returns 'claimed' | 'yours' | the blocking record."""
    path = lock_path(resource)
    rec = {"resource": resource, "owner": owner,
           "host": socket.gethostname().split(".")[0],
           "since": now_iso(), "note": note or None, "group": group}
    while True:
        LEDGER.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w") as f:
                json.dump(rec, f, indent=2)
            return "claimed"
        except FileExistsError:
            cur = read_lock(path)
            if cur is None:
                continue  # holder released between our create and read; retry
            if cur.get("owner") == owner:
                if note and note != cur.get("note"):
                    rewrite_lock(path, dict(cur, note=note))
                return "yours"
            return cur


def rewrite_lock(path, rec):
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(rec, indent=2))
    os.replace(tmp, path)


def current_locks():
    """Every live lock record, sorted by resource."""
    LEDGER.mkdir(parents=True, exist_ok=True)
    locks = []
    for p in sorted(LEDGER.glob("*.lock.json")):
        rec = read_lock(p)
        if isinstance(rec, dict):
            rec.setdefault("resource", p.name[:-len(".lock.json")])
            locks.append(rec)
    return locks


def read_ticket(path):
    """A waiter's ticket, or None if the file isn't one."""
    try:
        t = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if (isinstance(t, dict) and {"id", "owner", "resources", "since", "t"} <= t.keys()
            and isinstance(t["id"], str) and isinstance(t["owner"], str)
            and isinstance(t["resources"], list)
            and all(isinstance(r, str) for r in t["resources"])
            and isinstance(t["t"], (int, float))):
        return t
    return None


def live_tickets():
    """Waiting claims, oldest first. A ticket whose waiter stopped
    heartbeating is removed, as dibs wrote it and knows it's abandoned.
    Anything else in the queue dir — unreadable, or not a ticket dibs
    wrote — is skipped and left on disk, however old; the queue dir may
    also not exist as a directory at all, in which case there's simply
    nothing waiting."""
    out = []
    try:
        paths = list(QUEUE.glob("*.json"))
    except OSError:
        paths = []
    for p in paths:
        try:
            age = time.time() - p.stat().st_mtime
        except OSError:
            continue
        t = read_ticket(p)
        if t is None:
            continue  # not a ticket dibs wrote; never ours to delete
        poll = t.get("poll")
        limit = max(STALE, 3 * poll if isinstance(poll, (int, float)) else 0)
        if age <= limit:
            out.append(t)
        else:
            try:
                p.unlink()
            except OSError:
                pass
    return sorted(out, key=lambda t: (t["t"], str(t["id"])))


def next_in_line(resources, owner, me=None, room=None):
    """The waiter ahead of this claim who is next for one of `resources`,
    or None. Oldest first, a waiter whose devices are all free (and not
    promised to someone older) is next for them; a waiter still blocked
    elsewhere reserves nothing. Without a ticket (`me`) a claim stands at
    the back of the line. Tickets never block their own owner.

    `room` is what is there right now: a waiter ahead that fits in the pools
    has its amounts set aside, and one that doesn't fit, or whose device is
    not connected, just waits."""
    room = room or Room()
    taken = {rec["resource"]: rec.get("owner") for rec in current_locks()}
    for t in live_tickets():
        if t["id"] == me:
            break
        wants = t.get("wants") if isinstance(t.get("wants"), dict) else {}
        devices = [r for r in t["resources"] if r not in wants]
        if any(taken.get(r, t["owner"]) != t["owner"] or room.missing_device(r)
               for r in devices):
            continue
        if not room.set_aside(wants, t, mine=t["owner"] == owner):
            continue
        if t["owner"] != owner and set(resources) & set(devices):
            return t
        taken.update((r, t["owner"]) for r in devices)
    return None


def busy_reason(resources, owner, me=None, room=None):
    """Why this claim can't go ahead right now, or None if it can try."""
    room = room or Room()
    check_names(resources, room.devices())  # one may be deleted while we wait
    for r in resources:
        rec = read_lock(lock_path(r))
        if rec and rec.get("owner") != owner:
            return holder_line(r, rec)
    for r in resources:
        if room.missing_device(r):
            return f"{r}: {room.missing_device(r)}"
    t = next_in_line(resources, owner, me, room)
    if t is None:
        return None
    r = next(r for r in resources if r in t["resources"])
    note = f' — "{t["note"]}"' if t.get("note") else ""
    return (f"{r}: free, but next in line is {t['owner']} "
            f"(waiting {age_str(t['since'])}){note}")


def take_all(resources, owner, note, group, claims=None):
    """Take every resource or none. Returns None, or why not. `claims` are the pool
    claims these devices belong to from now on, see devices_of, and so do the devices
    of the `dibs run` around this command."""
    got = []
    for r in resources:
        res = try_claim_one(r, owner, note, group)
        if res == "claimed":
            got.append(r)
        elif res != "yours":
            for g in got:  # roll back this call's partial set
                unlink_lock(lock_path(g))
            return holder_line(r, res)
    for r in [*resources, *run_devices()] if claims else ():
        rec = read_lock(lock_path(r))
        if rec and rec.get("owner") == owner:
            rewrite_lock(lock_path(r), {**rec, "with": claims})
    return None


# --- plugins ------------------------------------------------------------------

def _is_plugin_path(ref):
    return (os.sep in ref or "/" in ref or "\\" in ref
            or ref.startswith(("~", ".")) or ref.endswith(".py"))


def resolve_plugin(ref):
    """Turn a plugin name or path into a filesystem path, or raise FileNotFoundError."""
    if _is_plugin_path(ref):
        return os.path.expanduser(ref)
    stems = (ref, ref.replace("-", "_"))
    for folder in (PLUGINS, BUNDLED_PLUGINS):
        if not folder.is_dir():
            continue
        for stem in stems:
            candidate = folder / f"{stem}.py"
            if candidate.is_file():
                return str(candidate)
    raise FileNotFoundError(f"unknown plugin {ref!r} (see: dibs plugin list)")


def load_plugin(path, loaded={}):
    """Load a Python plugin file once per process."""
    key = os.path.abspath(path)
    if key not in loaded:
        import hashlib
        import importlib.util
        mod_name = "dibs_plugin_" + hashlib.sha1(key.encode()).hexdigest()[:12]
        spec = importlib.util.spec_from_file_location(mod_name, key)
        if spec is None or spec.loader is None:
            raise OSError(f"cannot load plugin {path!r}")
        module = importlib.util.module_from_spec(spec)
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
        loaded[key] = module
    return loaded[key]


def discover_plugins():
    """All official (bundled) and user (~/.dibs/plugins) plugins with PLUGIN metadata."""
    found = {}
    for source, folder in (("official", BUNDLED_PLUGINS), ("user", PLUGINS)):
        if not folder.is_dir():
            continue
        for p in sorted(folder.glob("*.py")):
            if p.name.startswith("_"):
                continue
            try:
                mod = load_plugin(str(p))
                meta = getattr(mod, "PLUGIN", None)
            except Exception:
                continue
            if (isinstance(meta, dict) and isinstance(meta.get("name"), str)
                    and meta.get("type") in ("devices", "pool")):
                found[meta["name"]] = {**meta, "source": source, "path": str(p)}
    return dict(sorted(found.items()))


def write_registry(reg):
    LEDGER.mkdir(parents=True, exist_ok=True)
    path = LEDGER / "resources.json"
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(reg, indent=2) + "\n")
    wait_out_busy(lambda: os.replace(tmp, path))


# --- devices that come and go -------------------------------------------------

def is_device_list(entry):
    return isinstance(entry, dict) and (
        "devices" in entry
        or (("plugins" in entry or "plugin" in entry) and "reserve" not in entry)
    )


def device_refs(reg=None):
    """Return (plugin_refs, ignored_ids) across every device-list entry in resources.json."""
    refs, ignore = [], set()
    for e in (registry() or {} if reg is None else reg).values():
        if not is_device_list(e):
            continue
        for key in ("devices", "plugin", "plugins"):
            val = e.get(key)
            if isinstance(val, str):
                refs.append(val)
            elif isinstance(val, list):
                refs.extend(x for x in val if isinstance(x, str))
        if isinstance(e.get("ignore"), list):
            ignore.update(str(x) for x in e["ignore"])
    return refs, ignore


def device_helpers():
    """Return ([(ref, module), ...], [(ref, error), ...]) for configured device plugins."""
    refs, _ = device_refs()
    loaded, errors = [], []
    for ref in refs:
        try:
            loaded.append((ref, load_plugin(resolve_plugin(ref))))
        except Exception as e:
            errors.append((ref, e))
    return loaded, errors


def live_devices(start=False):
    """{name: {"kind", "id", "what", "there", "why"?, "gone"?}}: every device
    seen so far and whether it can be used right now. A new one gets its name
    here and keeps it. `start` lets plugins start what they need to look."""
    if not device_refs()[0]:
        return {}
    live, news = match_devices(start)
    if news is not None:  # look again under the lock: someone may have seen something newer
        with ledger_lock(DEVICES.with_suffix(".lock")):
            live, news = match_devices(start, naming=True)
            if news is not None:
                tmp = DEVICES.with_name(f"{DEVICES.name}.tmp-{os.getpid()}")
                tmp.write_text(json.dumps(news, indent=2))
                os.replace(tmp, DEVICES)
    return live


def match_devices(start, naming=False):
    """What is connected, matched with the devices seen before. Returns the
    live devices, and what to remember from now on if that changed."""
    try:
        known = json.loads(DEVICES.read_text())
    except FileNotFoundError:
        known = {}
    except ValueError as e:  # edited by hand; writing over it would lose the names
        raise SystemExit(f"dibs: {DEVICES} is not valid JSON: {e}")
    before = json.dumps(known)
    _, ignore = device_refs()
    helpers, load_errors = device_helpers()
    found, failed, forget, owners = [], {}, set(), {}
    covered_kinds = set()
    unknown_err = load_errors[0][1] if load_errors else None
    for _ref, helper in helpers:
        meta = getattr(helper, "PLUGIN", None)
        declared = list(meta.get("kinds", ())) if isinstance(meta, dict) else []
        try:
            p_found, p_failed = helper.look(start)
            for d in p_found:
                if d.get("id") in ignore:
                    continue
                found.append(d)
                owners[(d["kind"], d["id"])] = helper
                covered_kinds.add(d["kind"])
            for k, why in p_failed.items():
                failed[k] = why
                covered_kinds.add(k)
            forget |= set(getattr(helper, "FORGET", ()))
            covered_kinds.update(declared)
        except Exception as e:  # whatever is wrong with it, claims in line keep their place
            if declared:
                for k in declared:
                    failed[k] = e
                    covered_kinds.add(k)
            else:
                unknown_err = unknown_err or e
    if unknown_err is not None:
        # A plugin whose kinds aren't known failed: protect all uncovered known devices.
        for d in known.values():
            if d["kind"] not in covered_kinds:
                failed.setdefault(d["kind"], unknown_err)

    def ask_name(d):
        helper = owners.get((d["kind"], d["id"]))
        return helper.name(d) if helper and hasattr(helper, "name") else d["kind"]

    try:
        live = match(known, found, failed, forget, ask_name if naming else None)
    except Exception as e:
        known = json.loads(before)
        live = match(known, [], {d["kind"]: e for d in known.values()})
    return live, None if json.dumps(known) == before else known


def match(known, found, failed, forget=(), ask_name=None):
    """Update `known` with what was found, and return the live devices."""
    live, reg = {}, registry() or {}
    names = {(d["kind"], d["id"]): name for name, d in known.items()}
    found = {(d["kind"], d["id"]): dict(d, there=d["there"] is True) for d in found}
    for name, d in list(known.items()):
        if (d["kind"], d["id"]) in found:
            continue
        if d["kind"] in failed:
            why = f"can't tell if it is connected ({failed[d['kind']]})"
        elif d["kind"] in forget:
            del known[name]
            continue
        else:
            since = d.setdefault("gone", now_iso())
            why = f"not connected since {since} ({age_str(since)} ago)"
        live[name] = {**d, "there": False, "why": why}
    for key, d in found.items():
        name, taken = names.get(key), {*known, *live, *reg}
        if not d["there"]:
            d["why"] = d.get("why") or "not ready"
        if name is None and not d["there"]:  # it can't tell us what it is yet
            live[free_name(d["id"], taken)] = dict(d, unnamed=True)
            continue
        if name is None:
            what = d["kind"]
            if ask_name:
                try:
                    what = str(ask_name(d) or what)
                except Exception:
                    pass
            name = free_name(what, taken)
            known[name] = {"kind": d["kind"], "id": d["id"], "what": what}
        known[name].pop("gone", None)
        live[name] = {**known[name], **d}
    return live


def free_name(what, taken):
    """'Pixel 3' -> 'pixel-3', or 'pixel-3-2' if that is taken."""
    base = re.sub(r"[^a-z0-9._]+", "-", re.sub("['\u2019]", "", what.lower())).strip("-._")
    base = name = base or "device"
    n = 1
    while name in taken:
        n += 1
        name = f"{base}-{n}"
    return name


class Ears:
    """Wakes a waiting claim the moment a claim is given back or a device comes
    or goes. It may miss things (this system can't tell us, or the other side
    stopped), so whoever waits still looks again every few seconds."""

    def __init__(self, devices, every):
        import select
        self.select, self.every = select, every
        self.kq, self.folders, self.lines, self.retry = None, {}, {}, None
        if not hasattr(select, "kqueue"):
            return
        try:
            self.kq = select.kqueue()
            LEDGER.mkdir(parents=True, exist_ok=True)
            self.watch(LEDGER)
            if devices:
                self.connect()
        except Exception:
            self.close()

    def watch(self, folder):
        if str(folder) in self.folders:
            return
        try:
            fd = os.open(folder, getattr(os, "O_EVTONLY", os.O_RDONLY))
        except OSError:
            return
        self.folders[str(folder)] = fd
        s = self.select
        self.kq.control([s.kevent(fd, s.KQ_FILTER_VNODE, s.KQ_EV_ADD | s.KQ_EV_CLEAR,
                                  s.KQ_NOTE_WRITE)], 0)

    def connect(self):
        """Listen for devices, or listen again after the other side stopped."""
        self.hang_up()
        lines, folders = [], []
        helpers, load_errors = device_helpers()
        if load_errors:
            lines.append(None)
        for _ref, helper in helpers:
            try:
                p_lines, p_folders = helper.listen() if hasattr(helper, "listen") else ([], [])
                lines.extend(p_lines)
                folders.extend(p_folders)
            except Exception:
                lines.append(None)
        for folder in folders:
            self.watch(folder)
        for line in filter(None, lines):
            line.setblocking(False)
            self.lines[line.fileno()] = line
            self.kq.control([self.select.kevent(line, self.select.KQ_FILTER_READ)], 0)
        self.retry = time.monotonic() + self.every if None in lines else None

    def wait(self):
        """Until something happened, or `every` seconds."""
        try:
            if self.retry and time.monotonic() >= self.retry:
                self.connect()
            events = self.kq.control(None, 16, self.every) if self.kq else None
        except Exception:
            self.close()
            events = None
        if events is None:
            time.sleep(self.every)
            return
        for e in events:
            if e.ident in self.lines and not read_some(self.lines[e.ident]):
                self.lines.pop(e.ident).close()
                self.retry = time.monotonic() + self.every
        if events:
            time.sleep(0.1)  # what belongs together arrives together

    def hang_up(self):
        for line in self.lines.values():
            line.close()
        self.lines = {}

    def close(self):
        self.hang_up()
        for fd in self.folders.values():
            os.close(fd)
        if self.kq:
            self.kq.close()
        self.kq, self.folders, self.retry = None, {}, None


def read_some(line):
    """What it says doesn't matter, only that it spoke. False once it hung up."""
    try:
        return bool(line.recv(1 << 20))
    except BlockingIOError:
        return True
    except OSError:
        return False


# --- pools: resources you claim an amount of ---------------------------------

def pool_refs(entry):
    """Plugin/helper references configured on a pool entry."""
    if isinstance(entry.get("plugins"), list):
        return [x for x in entry["plugins"] if isinstance(x, str)]
    if isinstance(entry.get("plugin"), str):
        return [entry["plugin"]]
    if isinstance(entry.get("helper"), str):
        return [entry["helper"]]
    return []


def pool_config(name, reg=None):
    """The pool's settings, or None if `name` isn't a pool."""
    entry = (registry() or {} if reg is None else reg).get(name)
    if not isinstance(entry, dict) or is_device_list(entry):
        return None
    cfg = {"pool": name, "description": "", "unit": "", "keep": [],
           "forget_after_hours": 24, "measure_every": 5, "helper_timeout": 5, **entry}
    refs = pool_refs(cfg)
    reserve = cfg.get("reserve")
    if not (NAME_RE.match(name) and refs and reserve
            and isinstance(reserve, dict) and all(is_amount(v) for v in reserve.values())):
        raise SystemExit(f'dibs: pool {name!r} in resources.json needs "plugins"/"helper" '
                         'and "reserve", such as {"mem": 6}')
    cfg["helpers"] = refs
    cfg["use_plugins"] = "plugins" in entry or "plugin" in entry
    return cfg


def is_amount(v):
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and v >= 0)


def pool_names():
    return [n for n, v in (registry() or {}).items()
            if isinstance(v, dict) and not is_device_list(v)]


class HelperError(Exception):
    pass


def _run_helper_subprocess(helper_path, pool_name, verb, claim, timeout):
    import subprocess
    argv = ([sys.executable] if helper_path.endswith(".py") else []) + [helper_path, verb]
    try:
        r = subprocess.run(argv, input=json.dumps(dict(claim or {}, pool=pool_name)),
                           capture_output=True, encoding="utf-8", timeout=timeout)
        out = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise HelperError(f"{verb}: {e}")
    if not isinstance(out, dict):
        last = (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1]
        raise HelperError(f"{verb}: {last}")
    return out


def _call_pool_ref(ref, cfg, verb, claim, timeout):
    """Invoke one pool plugin (in-process for bare plugin names, subprocess for paths)."""
    try:
        path = resolve_plugin(ref)
    except OSError as e:
        raise HelperError(f"{verb}: {e}")
    if cfg.get("use_plugins") and not _is_plugin_path(ref):
        try:
            mod = load_plugin(path)
        except Exception as e:
            raise HelperError(f"{ref} {verb}: {e}")
        fn = getattr(mod, verb, None)
        if fn is None:
            if verb == "free":
                raise HelperError(f"{ref}: plugin has no free()")
            return {}
        try:
            out = fn(dict(claim or {}, pool=cfg["pool"]))
        except Exception as e:
            raise HelperError(f"{ref} {verb}: {e}")
        if not isinstance(out, dict):
            raise HelperError(f"{ref} {verb}: expected dict")
        return out
    return _run_helper_subprocess(path, cfg["pool"], verb, claim, timeout)


def _merge_list(dst, items):
    if isinstance(items, list):
        for item in items:
            if item not in dst:
                dst.append(item)


def ask_helper(cfg, verb, claim=None, timeout=None):
    """Run the pool's helper or composed plugins and return the merged JSON object."""
    refs = cfg["helpers"]
    limit = timeout or cfg["helper_timeout"]
    if len(refs) == 1 and not cfg.get("use_plugins"):
        return _call_pool_ref(refs[0], cfg, verb, claim, limit)
    if verb == "free":
        merged, total = {}, {}
        for ref in refs:
            ans = _call_pool_ref(ref, cfg, verb, claim, limit)
            for k, v in ans.items():
                if k == "total" and isinstance(v, dict):
                    total.update(v)
                else:
                    merged[k] = v
        if total:
            merged["total"] = total
        return merged
    if verb == "used":
        used, outputs, roots, seen_map = {}, [], [], {}
        had_outputs = had_roots = had_seen = False
        old_seen = (claim or {}).get("seen") if isinstance((claim or {}).get("seen"), dict) else {}
        for ref in refs:
            sub_claim = dict(claim or {})
            if len(refs) > 1 and ref in old_seen:
                sub_claim["seen"] = old_seen[ref]
            ans = _call_pool_ref(ref, cfg, verb, sub_claim, limit)
            if isinstance(ans.get("used"), dict):
                used.update(ans["used"])
            if isinstance(ans.get("outputs"), list):
                had_outputs = True
                _merge_list(outputs, ans["outputs"])
            if isinstance(ans.get("roots"), list):
                had_roots = True
                _merge_list(roots, ans["roots"])
            if "seen" in ans:
                had_seen = True
                seen_map[ref] = ans["seen"]
        out = {"used": used}
        if had_outputs:
            out["outputs"] = outputs
        if had_roots:
            out["roots"] = roots
        if had_seen:
            out["seen"] = seen_map[refs[0]] if len(refs) == 1 else seen_map
        return out
    if verb == "have":
        have, had = {}, []
        for ref in refs:
            ans = _call_pool_ref(ref, cfg, verb, claim, limit)
            if isinstance(ans.get("have"), dict):
                have.update(ans["have"])
            _merge_list(had, ans.get("had"))
        return {"have": have, "had": had}
    if verb == "clean":
        deleted, left, later = [], [], []
        for ref in refs:
            ans = _call_pool_ref(ref, cfg, verb, claim, limit)
            _merge_list(deleted, ans.get("deleted"))
            _merge_list(left, ans.get("left"))
            _merge_list(later, ans.get("later"))
        return {"deleted": deleted, "left": left, "later": later}
    merged = {}
    for ref in refs:
        merged.update(_call_pool_ref(ref, cfg, verb, claim, limit))
    return merged


class ledger_lock:
    """Pool claims are checked and written one at a time, under this lock.
    The system drops it if we die."""

    def __init__(self, path=POOLS / ".lock"):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        lock_fd(self.fd)

    def __exit__(self, *exc):
        unlock_fd(self.fd)
        os.close(self.fd)


def lock_fd(fd):
    if fcntl:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            return msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as e:
            if e.errno not in (errno.EACCES, errno.EDEADLK):
                raise  # not just someone else holding it
            time.sleep(0.05)


def unlock_fd(fd):
    if fcntl:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def claim_path(pool, c, ext="json"):
    return POOLS / pool / f"{c['id']}.{ext}"


def start_doing(pool, c, what):
    """Mark the claim busy. The proof is a system lock on its .run file, which
    a job's command inherits: it is gone exactly when the job is, whatever
    killed it."""
    c["doing"] = what
    write_claim(pool, c)
    fd = os.open(claim_path(pool, c, "run"), os.O_CREAT | os.O_RDWR, 0o600)
    lock_fd(fd)
    return fd


def stop_doing(fd):
    """Let go of the claim's .run file. Always before the claim is dropped: Windows
    doesn't delete a file that is open, not even for the program that has it open."""
    unlock_fd(fd)
    os.close(fd)


def is_doing(pool, c):
    if not c.get("doing"):
        return False
    try:
        fd = os.open(claim_path(pool, c, "run"), os.O_RDWR)
    except OSError:
        return False
    try:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)  # two lookers don't clash
        else:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            unlock_fd(fd)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def pool_claims(pool):
    """Every claim on the pool, oldest first. Files that aren't claims are skipped."""
    out = []
    for p in (POOLS / pool).glob("*.json"):
        try:
            c = json.loads(wait_out_busy(p.read_text))
        except (OSError, ValueError):
            continue
        if (isinstance(c, dict) and c.get("id") == p.stem and isinstance(c.get("owner"), str)
                and isinstance(c.get("t"), (int, float))
                and all(isinstance(c.get(k), dict) and all(is_amount(v) for v in c[k].values())
                        for k in ("want", "hold", "used", "peak"))):
            out.append(c)
    return sorted(out, key=lambda c: (c["t"], c["id"]))


def write_claim(pool, c):
    path = claim_path(pool, c)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(c, indent=2))
    wait_out_busy(lambda: os.replace(tmp, path))


def drop_claim(pool, c):
    unlink_lock(claim_path(pool, c))
    unlink_lock(claim_path(pool, c, "run"))


def holds_output(c):
    return bool(c.get("unsure") or any(os.path.lexists(p) for p in c["outputs"]))


def lapsed(c):
    """Claimed, or claimed again, but nothing ran on it in time."""
    if c.get("doing"):
        return False
    return time.time() - c["t"] > LAPSE or c["t"] < (c.get("last_used") or 0)


def tidy_pool(cfg):
    """Drop what no longer counts, such as the memory of a job that died.
    Call with the ledger lock held; returns the claims."""
    pool = cfg["pool"]
    for c in pool_claims(pool):
        if c.get("doing") and not is_doing(pool, c):
            wind_down(cfg, c, None, alive=False)
            settle(pool, c)
        elif lapsed(c) and not holds_output(c):
            drop_claim(pool, c)
        elif lapsed(c) and kept(c, cfg["keep"]) != c["hold"]:
            c["hold"] = kept(c, cfg["keep"])
            write_claim(pool, c)
        elif look_at_devices(cfg, c):
            write_claim(pool, c)
    for p in (POOLS / pool).glob("*.run"):  # of a run whose claim was broken, and that was killed after
        if not p.with_suffix(".json").exists() and not is_doing(pool, {"id": p.stem, "doing": "run"}):
            unlink_lock(p)
    return pool_claims(pool)


def only(amounts, kinds):
    return {k: v for k, v in amounts.items() if k in kinds}


def kept(c, keep):
    """What a claim holds when its job is over: what the output takes, or all that
    was asked for if nobody could measure it."""
    return only(c["hold"] if c.get("unsure") else c["used"], keep)


def counted_claims(pool, keep):
    """The claims as they count right now, for looking only: what tidy_pool
    would drop is already left out."""
    out = []
    for c in pool_claims(pool):
        if c.get("doing") and not is_doing(pool, c):
            c.update(doing="gone", hold=only(c["hold"], keep))
        elif lapsed(c):
            c["hold"] = kept(c, keep)
            if not holds_output(c):
                continue
        out.append(c)
    return out


def last_write(pool, c):
    try:
        return claim_path(pool, c).stat().st_mtime
    except OSError:
        return time.time()


def wind_down(cfg, c, code, alive=True):
    """The job is over: stop its helpers and work out what its output still
    takes. Slow, so a run does this before it takes the ledger lock."""
    if c["doing"] == "run":
        # A dead job's last sign of life is its last write to the claim.
        c["ended"] = time.time() if alive else last_write(cfg["pool"], c) + cfg["measure_every"]
        c["unsure"] = not measure(cfg, c, final=True, alive=alive)  # output we don't know of?
        try:
            ask_helper(cfg, "stop", c, timeout=30)
        except HelperError as e:
            print(f"dibs: {cfg['pool']} helper: {e}", file=sys.stderr)
        log = {k: c.get(k) for k in ("job", "want", "peak", "owner", "root", "note")}
        log.update(exit=code, seconds=round(time.time() - c.get("started", time.time())),
                   ended=now_iso())
        try:
            with open(POOLS / f"{cfg['pool']}.log.jsonl", "a") as f:
                f.write(json.dumps(log) + "\n")
        except OSError:
            pass  # say, the disk is full: giving back matters more
        c["hold"] = kept(c, cfg["keep"])
        c["used"] = only(c["used"], cfg["keep"])
        c["last_used"] = time.time()


def settle(pool, c):
    """Give back everything but that. True if a claim is left for the output."""
    c["doing"] = None
    if not c["outputs"] and not c.get("unsure"):
        drop_claim(pool, c)
        return False
    write_claim(pool, c)
    return True


def measure(cfg, c, final=False, alive=True):
    """Ask what the job really uses. No answer keeps the last numbers, which
    makes the job look bigger than it is, never smaller. The last look may
    take longer: it is the one that has to find all the output."""
    ask = dict(c, final=final, devices=devices_of(cfg["pool"], c),
               other_devices=devices_of(cfg["pool"], c, others=True))
    if final:
        ask["shared"] = other_outputs(pool_claims(cfg["pool"]), c)
    if not alive:
        ask["pid"] = None  # by now that number may be someone else's
    try:
        got = ask_helper(cfg, "used", ask, timeout=60 if final else None)
    except HelperError:
        return False
    used, outputs = got.get("used"), got.get("outputs")
    if isinstance(used, dict) and all(is_amount(v) for v in used.values()):
        c["used"] = used
        c["peak"] = {k: max(v, c["peak"].get(k, 0)) for k, v in used.items()}
    if isinstance(outputs, list):
        c["outputs"] = outputs
    if isinstance(got.get("roots"), list):
        c["roots"] = got["roots"]  # where it really works, wherever it was started
    if "seen" in got:
        c["seen"] = got["seen"]  # the helper's own notes, handed back next time
    return True


def devices_of(pool, c, others=False):
    """The devices claimed together with this claim, from inside its job, or by a
    `dibs run <device>` around it. What they take is part of what it asked for: a simulator's
    memory, say. One claimed apart is not, as nobody can tell whether an amount was meant to
    cover it. With `others`: the devices that belong to other claims in that way."""
    names = [rec["resource"] for rec in current_locks()
             if rec.get("with") and (f"{pool}:{c['id']}" in rec["with"]) != others]
    try:
        known = json.loads(DEVICES.read_text()) if names else {}
    except (OSError, ValueError):
        known = {}
    return [{**known.get(name, {}), "name": name} for name in names]


def only_has_devices(cfg, c):
    return bool(not c.get("doing") and set(c["hold"]) - set(cfg["keep"])
                and devices_of(cfg["pool"], c))


def look_at_devices(cfg, c):
    """A job writes down what it uses. For a claim with a device but no job, whoever comes
    by does that, now and then. True if there is something to write."""
    if not only_has_devices(cfg, c):
        if not c.pop("looked", None):
            return False
        c["used"] = only(c["used"], cfg["keep"])  # it had one until just now
        return True
    if time.time() - c.get("looked", 0) < cfg["measure_every"]:
        return False
    c["looked"] = time.time()
    return measure(cfg, c)


def run_devices():
    """The devices of every `dibs run <device>` around this command, if still on that claim."""
    around = os.environ.get("DIBS_RUN_DEVICES", "").split()
    return [r["resource"] for r in current_locks() if f"{r['resource']}@{r.get('since')}" in around]


def outer_run():
    """The pool and claim of the `dibs run` this command was started by, or two Nones."""
    pool, _, claim_id = os.environ.get("DIBS_RUN", "").partition(":")
    for c in pool_claims(pool) if pool in pool_names() else ():
        if c["id"] == claim_id and c.get("doing") == "run" and is_doing(pool, c):
            return pool, c
    return None, None


def other_outputs(claims, c):
    return sorted({p for other in claims if other["id"] != c["id"] for p in other["outputs"]})


def find_old_output(wants, argv):
    """What earlier runs of this command left on disk is written over, so the claim only
    needs room for the rest. The helper finds it; if it can't, the job needs its full size."""
    for pool, w in wants.items():
        cfg, have, had = pool_config(pool), None, None
        if only(w["want"], cfg["keep"]):
            try:
                got = ask_helper(cfg, "have", {**w, "argv": argv, "cwd": os.getcwd()}, timeout=60)
                have, had = got.get("have"), got.get("had")
            except HelperError:
                pass  # this is optional for a helper
        known = (isinstance(have, dict) and all(is_amount(v) for v in have.values())
                 and isinstance(had, list) and had
                 and all(isinstance(p, str) for p in had) and all_there(had))
        w["have"], w["had"] = (only(have, cfg["keep"]), had) if known else ({}, [])


def all_there(paths):
    return all(os.path.exists(p) for p in paths)


def already(w, c):
    """The output the job writes over, as measured now, or else as its claim `c` last knew."""
    known = c and any(os.path.lexists(p) for p in c["outputs"])
    return w.get("have") or (c["used"] if known else {})


def in_all(w, c=None):
    """What the job may take in all, with the output that is there already. If the owner made
    that (claim `c`), it was told how much it is, so then the estimate counts as given."""
    there, more = already(w, c), 0 if c and c["outputs"] else REBUILD
    return {k: max(v, there[k] + v * more) if there.get(k) else v
            for k, v in w["want"].items()}


class Room:
    """What is left in each pool and which devices are connected, seen once,
    for one look at the line."""

    def __init__(self, measure_jobs=False):
        self.measure_jobs = measure_jobs
        self.live = None
        self.pools = {}
        self.short = {}  # pool -> kinds the claim itself is short of

    def devices(self):
        if self.live is None:
            self.live = live_devices()
        return self.live

    def missing_device(self, name):
        """Why this device can't be used right now, or None."""
        d = self.devices().get(name)
        return None if d is None or d["there"] else d["why"]

    def look(self, pool):
        """{"left", "claims"}, or {"error"} when nobody can tell."""
        if pool not in self.pools:
            cfg = pool_config(pool)
            claims = counted_claims(pool, cfg["keep"] if cfg else [])
            try:
                if cfg is None:
                    raise HelperError("not in resources.json any more")
                # What a job used a moment ago may be free by now and still be
                # its own. So before granting anything, look at the jobs before
                # and after, and count the lower number.
                for c in claims:
                    look_at_devices(cfg, c)
                jobs = [c for c in claims if self.measure_jobs
                        and (c.get("doing") == "run" or only_has_devices(cfg, c))]
                before = [dict(c["used"]) if measure(cfg, c) else {} for c in jobs]
                free = ask_helper(cfg, "free")
                for c, was in zip(jobs, before):
                    now = c["used"] if measure(cfg, c) else {}
                    c["used"] = {k: min(v, was.get(k, 0)) for k, v in now.items()}
                if not all(is_amount(free.get(k)) for k in cfg["reserve"]):
                    raise HelperError(f"free: no number for {', '.join(cfg['reserve'])}")
                left = {k: free[k] - r - sum(unused(c, k) for c in claims)
                        for k, r in cfg["reserve"].items()}
                raw_total = free.get("total")
                total = ({k: raw_total[k] for k in cfg["reserve"] if is_amount(raw_total.get(k))}
                         if isinstance(raw_total, dict) else {})
                self.pools[pool] = {"left": left, "free": {k: free[k] for k in cfg["reserve"]},
                                    "total": total, "claims": claims}
            except HelperError as e:
                self.pools[pool] = {"error": str(e), "claims": claims}
        return self.pools[pool]

    def extra(self, pool, w, owner):
        """What this claim needs on top of what is there or its owner already holds for it."""
        c, keep = reusable(self.look(pool)["claims"], owner, w), pool_config(pool)["keep"]
        extra = {k: v - (max(c["hold"].get(k, 0), c["used"].get(k, 0)) if c and k not in keep
                         else already(w, c).get(k, 0) + (unused(c, k) if c else 0))
                 for k, v in in_all(w, c).items()}
        return {k: v for k, v in extra.items() if v > 0}

    def missing(self, pool, extra):
        left = self.look(pool)["left"]
        return [k for k, v in extra.items() if v > left.get(k, 0) + 1e-9]

    def could_fit(self, pool, extra):
        """Would it fit if every claim gave everything back?"""
        p = self.look(pool)
        return all(v <= p["left"].get(k, 0) + sum(max(c["hold"].get(k, 0), c["used"].get(k, 0))
                                                  for c in p["claims"]) + 1e-9
                   for k, v in extra.items())

    def set_aside(self, wants, t, mine):
        """A waiter ahead of us: True if it could go right now."""
        extras = {}
        for pool, w in wants.items():
            if "error" in self.look(pool):
                return False
            extras[pool] = self.extra(pool, w, t["owner"])
        if any(self.missing(pool, e) for pool, e in extras.items()):
            return False
        if not mine:
            for pool, e in extras.items():
                for k, v in e.items():
                    self.look(pool)["left"][k] -= v
        return True

    def why_not(self, wants, owner):
        """Why these amounts can't be had right now, or None."""
        why = []
        for pool, w in wants.items():
            p, unit = self.look(pool), pool_config(pool)["unit"]
            if "error" in p:
                return f"{pool}: can't tell what is free ({p['error']})"
            for c in p["claims"]:
                if c.get("doing") == "clean" and shares_checkout(c, [w["root"]]):
                    return f"{pool}: old build output in {w['root']} is being deleted"
            extra = self.extra(pool, w, owner)
            missing = self.missing(pool, extra)
            if missing and self.could_fit(pool, extra):
                self.short[pool] = missing
            for k in missing:
                left, there = max(p["left"].get(k, 0), 0), (w.get("have") or {}).get(k)
                why.append(f"{pool}: {amount(extra[k] - left, unit)} {k} short "
                           f"(needs {amount(extra[k])}, {amount(left)} left"
                           + (f"; {amount(there)} is there already)" if there else ")"))
        return "; ".join(why) or None


def shares_checkout(c, roots):
    def inside(path, folder):
        return path == folder or path.startswith(folder + os.sep)
    mine = {c.get("root"), *c["outputs"]} - {None}
    return any(inside(p, root) or inside(root, p) for p in mine for root in roots if root)


def unused(c, kind):
    """What the claim may still take: asked for, but not in use yet."""
    return max(0, c["hold"].get(kind, 0) - c["used"].get(kind, 0))


def reusable(claims, owner, w):
    """The owner's idle claim this job goes on with, if any: one whose output it writes over,
    all of it, or else one for the same amounts in the same checkout. If it writes over some
    output, that must not be a claim with other output."""
    had = set(w.get("had") or [])
    idle = [(c, {p for p in c["outputs"] if os.path.lexists(p)}) for c in claims
            if c["owner"] == owner and not c.get("doing")]
    return next((c for c, there in idle if there and there <= had),
                next((c for c, there in idle if c["want"] == w["want"] and not (had and there)
                      and (c.get("root") == w["root"] or not c.get("last_used"))), None))


def take_pools(a, room, wants, devices, owner, group):
    """Write the pool claims and take the devices, or neither. Call with the
    ledger lock held. For `run`, the claim is marked running right away, so a
    second run by the same owner can't slip onto it."""
    undo, a.run_fd, done = [], None, False
    try:
        for pool, w in wants.items():
            c = reusable(room.look(pool)["claims"], owner, w)
            before = c and json.loads(json.dumps(c))
            c = c or {"id": os.urandom(4).hex(), "owner": owner, "since": now_iso(),
                      "used": {}, "outputs": [], "last_used": None, "group": None, "note": None}
            undo.append((pool, before, c))
            c.pop("ended", None)
            c.pop("looked", None)
            c.update(roots=[], job=w["job"], root=w["root"], want=w["want"], hold=in_all(w, before),
                     used=only(already(w, before), pool_config(pool)["keep"]),
                     have=w.get("have") or {},
                     had=w.get("had") or [], peak={},
                     t=time.time(), note=a.note or c["note"], group=group or c["group"],
                     host=socket.gethostname().split(".")[0], doing=None)
            if getattr(a, "running", False):
                c.update(started=time.time(), pid=os.getpid())
                a.run_fd, a.run_claim = start_doing(pool, c, "run"), c
            else:
                write_claim(pool, c)
        why = take_all(devices, owner, a.note, group, [f"{pool}:{c['id']}" for pool, _, c in undo])
        done = why is None
        return why
    finally:
        if not done:  # a device was taken, or something broke halfway
            if a.run_fd is not None:
                stop_doing(a.run_fd)
                a.run_fd = None
            for pool, before, c in undo:
                write_claim(pool, before) if before else drop_claim(pool, c)


def clean_forgotten(room):
    """Someone waits for room that a claim nobody used for a long time still
    takes: clean up the oldest one. True if that gave anything back."""
    for pool, kinds in room.short.items():
        cfg = pool_config(pool)
        old = time.time() - cfg["forget_after_hours"] * 3600
        for c in room.look(pool)["claims"]:
            if set(kinds) & set(cfg["keep"]) and is_forgotten(c, old):
                print(f"{pool}: nobody used the output of {c['owner']} for "
                      f"{cfg['forget_after_hours']}h; cleaning it", file=sys.stderr, flush=True)
                if give_back(pool, c["id"], if_older_than=old) == 0:
                    return True
    return False


def is_forgotten(c, since):
    return bool(not c.get("doing") and c.get("last_used") and max(c["last_used"], c["t"]) < since)


def give_back(pool, cid, force=False, if_older_than=None):
    """Delete the claim's output, then the claim. The slow part runs without
    the ledger lock, so the line keeps moving."""
    cfg = pool_config(pool)
    with ledger_lock():
        claims = tidy_pool(cfg)
        c = next((c for c in claims if c["id"] == cid), None)
        if c is None:
            return 0
        if is_doing(pool, c):
            if not force or c["doing"] == "clean":
                state = "running" if c["doing"] == "run" else "being cleaned"
                print(f"{pool}: {c['job']} is still {state} ({c['id']})", file=sys.stderr)
                return 3
            # Its command may still write there: delete nothing. Its .run file is open in that
            # command, so on Windows it goes when the run ends.
            unlink_lock(claim_path(pool, c)) if os.name == "nt" else drop_claim(pool, c)
            print(f"broke {pool}:{c['job']} (was {c['owner']}); its output is still there")
            return 0
        if if_older_than and not is_forgotten(c, if_older_than):
            return 3
        if c.get("unsure") and not measure(cfg, c, final=True, alive=False):
            print(f"dibs: can't tell what {pool}:{c['job']} left on disk, still yours",
                  file=sys.stderr)
            return 1
        c["unsure"] = False
        if not c["outputs"]:
            drop_claim(pool, c)
            print(f"released {pool}:{c['job']} (was {c['owner']})")
            return 0
        busy = [o for o in claims if o["id"] != cid and o.get("doing")]
        for o in busy:
            if o["doing"] == "run":
                measure(cfg, o)  # where is it working right now?
        near = next((o for o in busy
                     if shares_checkout(c, [o["root"], *o.get("roots", [])])), None)
        if near:  # it may be writing to the same folders, or deleting them
            what = "running" if near["doing"] == "run" else "cleaning"
            print(f"{pool}: {near['owner']} is {what} in the same checkout; "
                  f"release {c['job']} when that is done", file=sys.stderr)
            return 3
        fd = start_doing(pool, c, "clean")
        shared = other_outputs(claims, c)
    try:
        got = ask_helper(cfg, "clean", dict(c, shared=shared), timeout=900)
    except HelperError as e:
        got = None
        print(f"dibs: could not clean {pool}:{c['job']}, still yours: {e}", file=sys.stderr)
    later = (got or {}).get("later") or []  # in use right now, so still on the books
    with ledger_lock():
        stop_doing(fd)
        if got is None or later:
            c.update(doing=None, t=time.time())
            c["outputs"] = [p for p, _ in later] or c["outputs"]
            write_claim(pool, c)
        else:
            drop_claim(pool, c)
    if got is None:
        return 1
    if not later:
        print(f"released {pool}:{c['job']} (was {c['owner']})")
    deleted = got.get("deleted") or []
    for path in deleted[:3]:
        print(f"  deleted {path}")
    if len(deleted) > 3:
        print(f"  … and {len(deleted) - 3} more")
    for path, why in got.get("left") or []:
        print(f"  left {path}: {why}")
    for path, why in later:
        print(f"{pool}: not deleted yet, release it again later: {path} ({why})", file=sys.stderr)
    return 3 if later else 0


def release_pool(target, owner, force):
    """`mac` is everything of yours; `mac:android` or `mac:<id>` narrows it.
    Someone else's claim needs its id and --force."""
    pool, _, which = target.partition(":")
    claims = pool_claims(pool)
    mine = [c for c in claims if c["owner"] == owner and which in ("", c["id"], c["job"])]
    theirs = [c for c in claims if c["owner"] != owner and which == c["id"]]
    if theirs and not force:
        print(f"NOT YOURS {pool}: {claim_line(theirs[0], pool_config(pool)['unit'])}\n"
              f"(you are {owner}; use --force to break it)", file=sys.stderr)
        return 3
    if not mine + theirs:
        print(f"{target}: nothing of yours")
        return 0
    return max((give_back(pool, c["id"], force) for c in mine + theirs), key=(0, 3, 1).index)


def run_in_pool(a, argv):
    """`dibs run` on a pool: measure the job while it runs; when it ends give
    back its memory and keep what its output takes until `dibs release`."""
    import subprocess
    pool = a.resource.partition(":")[0]
    cfg = pool_config(pool)  # kept, so editing resources.json can't disturb a running job
    want = split_names([a.resource])[1][pool]["want"]
    outer, c = outer_run()
    if outer == pool and all(v <= c["hold"].get(k, 0) for k, v in want.items()):
        return subprocess.call(argv)  # inside a run that already claimed enough
    a.running, a.pool_argv = True, argv
    rc = cmd_claim(a)
    if rc != 0:
        return rc
    c, child, rc = a.run_claim, None, 1
    starting, stopped = False, []

    def on_stop(signum, frame):
        if starting:  # raising inside Popen would lose the command it just started
            stopped.append(signum)
        elif signum == signal.SIGINT:
            raise KeyboardInterrupt
        else:
            _exit_on_term(signum, frame)

    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig and signal.getsignal(sig) in (signal.SIG_DFL, signal.default_int_handler):
            signal.signal(sig, on_stop)
    try:
        env = ask_helper(cfg, "env", c)
        inherit = {"pass_fds": (a.run_fd,)} if fcntl else {}
        env = {**os.environ, **{k: str(v) for k, v in env.items()},
               "DIBS_RUN": f"{pool}:{c['id']}"}
        starting = True
        child = subprocess.Popen(argv, env=env, **inherit)
        starting = False
        if stopped:
            on_stop(stopped[0], None)
        every, pause = cfg["measure_every"], 1
        while True:
            try:
                rc = child.wait(timeout=min(pause, every))
                break
            except subprocess.TimeoutExpired:
                pause = every  # the first look comes early, to catch short jobs
                measure(cfg, c)
                try:
                    with ledger_lock():
                        if claim_path(pool, c).exists():  # else someone broke it
                            write_claim(pool, c)
                except OSError as e:  # busy, or the disk is full: the job must not end over that
                    print(f"dibs: {pool}: could not write down what it uses: {e}", file=sys.stderr)
    except (HelperError, OSError) as e:
        print(f"dibs run: {e}", file=sys.stderr)
        rc = 127 if isinstance(e, FileNotFoundError) else 1
    except KeyboardInterrupt:
        rc = 130
    finally:
        if child and child.poll() is None:  # we were told to stop, so the job stops too
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        wind_down(cfg, c, rc)
        # From here on, only free memory tells what the command left running in
        # the background: an adb server must not keep the claim alive for days.
        try:
            with ledger_lock():
                stop_doing(a.run_fd)
                kept = claim_path(pool, c).exists() and settle(pool, c)
                if not kept:  # someone broke the claim while it ran
                    unlink_lock(claim_path(pool, c, "run"))
        except OSError as e:  # the next look at the pool does it; what counts here is how the job ended
            print(f"dibs: could not give back {pool}:{c['job']} yet: {e}", file=sys.stderr)
        else:
            peak = amounts(c["peak"], cfg["unit"])
            print(f"gave back {pool}:{c['job']}" + (f"; used at most {peak}" if peak else "") + (
                f"; its output stays. When you no longer need it: dibs release {pool}"
                if kept else ""), file=sys.stderr)
    return rc


def amount(v, unit=""):
    return f"{round(v, 1):g}" + (f" {unit}" if unit else "")


def amounts(m, unit):
    return ", ".join(f"{amount(v, unit)} {k}" for k, v in m.items())


def pool_row(pool):
    """Never an "owner" here: a pool is not held by one."""
    cfg, room = pool_config(pool), Room().look(pool)
    row = {"resource": pool, "description": cfg["description"], "unit": cfg["unit"],
           "left": room.get("left"), "free": room.get("free"),
           "reserve": dict(cfg["reserve"]), "keep": list(cfg["keep"]),
           "claims": room["claims"]}
    if room.get("total"):
        row["total"] = room["total"]
    if "error" in room:
        row["error"] = room["error"]
    return row


def left_str(row):
    if row["left"] is None:
        return f"can't tell what is free ({row['error']})"
    return amounts({k: max(v, 0) for k, v in row["left"].items()}, row["unit"]) + " left"


def claim_line(c, unit):
    state = {"run": ", running", "clean": ", being cleaned", "gone": ", died"}.get(
        c.get("doing"), ", output kept" if c["outputs"] else "")
    note = f' — "{c["note"]}"' if c.get("note") else ""
    have = c.get("have") or {}
    held = ", ".join(f"{amount(v, unit)} {k}" + (f" ({amount(have[k])} was there)" if have.get(k)
                                                 else "") for k, v in c["hold"].items())
    return f"{c['owner']}: {held or amount(0, unit)} ({age_str(c['since'])}{state}){note}"


def pool_text(row):
    return "\n".join([f"{row['resource']}: {left_str(row)}" + (" to claim" if row["left"] else "")]
                     + [f"  {claim_line(c, row['unit'])}" for c in row["claims"]])


# --- the line ----------------------------------------------------------------

def write_ticket(t):
    """Atomically (re)write a waiter's ticket."""
    QUEUE.mkdir(parents=True, exist_ok=True)
    path = QUEUE / f"{t['id']}.json"
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(t, indent=2))
    os.replace(tmp, path)
    return path


def join_line(resources, owner, note, poll, wants=None):
    t = {"id": os.urandom(4).hex(), "owner": owner, "resources": resources,
         "note": note or None, "host": socket.gethostname().split(".")[0],
         "since": now_iso(), "t": time.time(), "poll": poll}
    if wants:
        t["wants"] = wants
    write_ticket(t)
    return t


def heartbeat(t):
    """Keep our place. If a reader dropped the ticket as stale (say the
    laptop slept), put it back with its original place."""
    try:
        os.utime(QUEUE / f"{t['id']}.json")
    except FileNotFoundError:
        try:
            write_ticket(t)
        except OSError:
            pass  # queue dir unwritable right now; the next beat retries
    except OSError:
        pass  # e.g. Windows while a reader has it open; the next beat will do


def keep_place(t):
    """Heartbeat from the side: measuring or cleaning a pool can take longer
    than a silent waiter is given. Returns a function that ends it."""
    import threading
    done = threading.Event()

    def beat():
        while not done.wait(STALE / 5):
            heartbeat(t)
    side = threading.Thread(target=beat, daemon=True)
    # Mask termination signals on the heartbeat thread so Linux always delivers
    # them to the main thread (interrupting Ears.wait() immediately).
    block = (hasattr(signal, "pthread_sigmask")
             and {s for s in (getattr(signal, "SIGTERM", None),
                              getattr(signal, "SIGINT", None),
                              getattr(signal, "SIGHUP", None)) if s})
    prev = signal.pthread_sigmask(signal.SIG_BLOCK, block) if block else None
    try:
        side.start()
    finally:
        if prev is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, prev)

    def end():
        done.set()
        side.join()  # or it could put the ticket back after we left
    return end


def leave_line(t):
    try:
        (QUEUE / f"{t['id']}.json").unlink()
    except OSError:
        pass


def ahead_of(t):
    """Live waiters older than `t` that want any of the same devices."""
    return sum(1 for o in live_tickets()
               if (o["t"], str(o["id"])) < (t["t"], t["id"])
               and set(o["resources"]) & set(t["resources"]))


def _exit_on_term(signum, frame):
    raise SystemExit(128 + signum)  # so `finally` drops the ticket


def cmd_claim(a):
    """All-or-nothing: on any BUSY, locks newly taken by this call are rolled
    back (sorted claim order keeps overlapping sets deadlock-free). Claiming
    several resources at once forms a group — a tag stamped on each lock —
    so the whole set can later be discarded with `dibs release <group>`.

    With --wait a blocked claim joins the line (see next_in_line) and keeps
    its place only while this process runs."""
    devices, wants = split_names(a.resources)
    resources = sorted(devices + list(wants))
    names = sorted(devices + [f"{p}:{w['job']}" for p, w in wants.items()])
    if wants and not (a.owner or os.environ.get("DIBS_OWNER")):
        raise SystemExit("dibs: a pool claim outlives this command, so it needs an owner id "
                         "you can use again: set DIBS_OWNER or pass --owner")
    owner = a.owner or default_owner()
    group = getattr(a, "as_group", None)
    if group is None and len(resources) > 1:
        group = "g-" + os.urandom(3).hex()
    if group and not NAME_RE.match(group):
        raise SystemExit(f"dibs: bad group name {group!r}")
    if group and (group in (registry() or {}) or group in live_devices()):
        raise SystemExit(f"dibs: group name {group!r} is a resource name; pick another")
    deadline = time.time() + a.timeout if a.timeout else None
    ticket = beat = None
    tried_to_join = False  # only attempt join_line() once; never re-retry per poll
    term_installed = False
    term_prev_handler = signal.SIG_DFL
    ears = Ears(devices, a.poll) if a.wait else None  # before the first look, so nothing slips by
    argv = getattr(a, "pool_argv", None)  # only `run` has one
    if argv:
        find_old_output(wants, argv)
    just_looked = True
    try:
        while True:
            look_again = False
            if wants:
                with ledger_lock():
                    for pool in wants:
                        tidy_pool(pool_config(pool))
                    # Waiting is cheap: only a claim that seems to fit makes us
                    # measure the running jobs, and then it has to fit again.
                    for room in (Room(), Room(measure_jobs=True)):
                        why = (busy_reason(devices, owner, ticket and ticket["id"], room)
                               or room.why_not(wants, owner))
                        if why:
                            break
                    # Someone may have deleted the old output since we looked.
                    had = [p for w in wants.values() for p in w.get("had") or []]
                    look_again = bool(not why and had
                                      and not (just_looked and all_there(had)))
                    if not look_again:
                        why = why or take_pools(a, room, wants, devices, owner, group)
            else:
                pool, c = outer_run()
                around = [f"{pool}:{c['id']}"] if c and c["owner"] == owner else None
                why = (busy_reason(devices, owner, ticket and ticket["id"])
                       or take_all(devices, owner, a.note, group, around))
            just_looked = look_again
            if look_again:
                find_old_output(wants, argv)
                continue
            if why is None:
                # A pool job's own output stays clean, so it can be piped.
                out = sys.stderr if getattr(a, "running", False) else sys.stdout
                for r in names:
                    print(f"claimed {r} as {owner}", file=out, flush=True)
                if group:
                    print(f"group {group}: {', '.join(names)} "
                          f"(discard with: dibs release {group})")
                return 0
            if not a.wait:
                print("BUSY " + why, file=sys.stderr)
                return 2
            if deadline and time.time() > deadline:
                print("timeout waiting; " + why, file=sys.stderr)
                return 4
            if ticket is None and not tried_to_join:
                tried_to_join = True
                term_prev_handler = signal.getsignal(signal.SIGTERM)
                if term_prev_handler == signal.SIG_DFL:
                    signal.signal(signal.SIGTERM, _exit_on_term)
                    term_installed = True
                try:
                    ticket = join_line(resources, owner, a.note, a.poll, wants)
                    if wants:
                        beat = keep_place(ticket)
                    print(f"queued for {', '.join(names)} — {why}; "
                          f"{ahead_of(ticket)} ahead", file=sys.stderr, flush=True)
                except OSError as e:
                    print(f"not queued ({e}); waiting without a place in line",
                          file=sys.stderr, flush=True)
            elif ticket is not None:
                heartbeat(ticket)
            if wants and clean_forgotten(room):
                continue
            ears.wait()
    finally:
        if ears:
            ears.close()
        if beat:
            beat()
        if ticket:
            leave_line(ticket)
        if term_installed:
            signal.signal(signal.SIGTERM, term_prev_handler)  # `run` keeps 0.3 behaviour


def resolve_targets(names):
    """Each name is a resource with a live lock, or a group tag: expands to
    every locked resource carrying that tag. Unknown names pass through."""
    locks = current_locks()
    out = []
    for name in names:
        members = [r["resource"] for r in locks if r.get("group") == name]
        members += [f"{pool}:{c['id']}" for pool in pool_names()
                    for c in pool_claims(pool) if c.get("group") == name]
        if members and not any(r["resource"] == name for r in locks):
            out.extend(members)
        else:
            out.append(name)
    return sorted(set(out))


def cmd_release(a):
    owner = a.owner or default_owner()
    rc = 0
    for resource in resolve_targets(a.resources):
        if pool_config(resource.partition(":")[0]):
            rc = max(rc, release_pool(resource, owner, a.force), key=(0, 3, 1).index)
            continue
        path = lock_path(resource)
        rec = read_lock(path)
        if rec is None:
            print(f"{resource}: not held")
            continue
        if rec.get("owner") != owner and not a.force:
            print(f"NOT YOURS {holder_line(resource, rec)}\n"
                  f"(you are {owner}; use --force to break it)", file=sys.stderr)
            rc = rc or 3
            continue
        try:
            unlink_lock(path)
        except OSError as e:
            # 1 outranks 3: a caller that shrugs off NOT YOURS must still
            # see that a lock it owns is still on the ledger.
            print(f"dibs: could not release {resource}, still held by "
                  f"{rec.get('owner')}: {e}", file=sys.stderr)
            rc = 1
            continue
        verb = "broke" if rec.get("owner") != owner else "released"
        print(f"{verb} {resource} (was {rec.get('owner')})")
    return rc


COLOR_OK = "#34b357"
COLOR_WARN = "#e08e24"
COLOR_BAD = "#e05d44"
KIND_LABEL = {"mem": "Memory", "disk": "Storage"}


def short_unit(unit):
    return unit[0] if unit in ("GB", "MB", "TB") else unit


def short_amount(v, unit):
    v = max(v, 0)
    n = f"{round(v):g}" if v >= 10 else f"{round(v, 1):g}"
    return f"{n}{short_unit(unit)}"


def waiter_need(w_pool, kind):
    want = (w_pool.get("want") or {}).get(kind, 0)
    if not want:
        return 0
    have = (w_pool.get("have") or {}).get(kind, 0)
    return max(want - have, want * REBUILD) if have else want


def kind_waiters(row, kind):
    """Waiters on `row` whose needed amount of `kind` exceeds what is left."""
    left = max((row.get("left") or {}).get(kind, 0), 0)
    pool = row["resource"]
    out = []
    for w in row.get("waiting") or ():
        need = waiter_need((w.get("wants") or {}).get(pool) or {}, kind)
        if need > left + 1e-9:
            out.append((w, need))
    return out


def kind_color(row, kind):
    if row["left"] is None or row["left"][kind] <= 0:
        return COLOR_BAD
    rsv = (row.get("reserve") or {}).get(kind, 0)
    if kind_waiters(row, kind) or (rsv > 0 and row["left"][kind] < rsv):
        return COLOR_WARN
    return COLOR_OK


def kind_frac(row, kind):
    """Used/committed share of `kind` in [0, 1]; 1.0 only when left <= 0."""
    left = row["left"][kind]
    if left <= 0:
        return 1.0
    total = (row.get("total") or {}).get(kind)
    if total and total > 0:
        frac = max(0.0, min(1.0, (total - left) / total))
    else:
        free = (row.get("free") or {}).get(kind, left)
        cap = free + sum(c["used"].get(kind, 0) for c in row["claims"])
        frac = 1.0 if cap <= 0 else max(0.0, min(1.0, (cap - left) / cap))
    return min(frac, 0.96)


def kind_reserve_pos(row, kind):
    total = (row.get("total") or {}).get(kind)
    rsv = (row.get("reserve") or {}).get(kind, 0)
    if total and total > 0 and rsv > 0:
        pos = (total - rsv) / total
        if 0.08 <= pos <= 0.94:
            return pos
    return None


def gauge_bar(row, kind, width=10):
    frac = kind_frac(row, kind)
    if row["left"][kind] <= 0:
        return "█" * width
    filled = min(round(frac * width), width - 1)
    return "█" * filled + "░" * (width - filled)


def _png_chunk(tag, data):
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def _blend_px(buf, idx, r, g, b, a):
    if a <= 0:
        return
    sa = min(255, int(a)) / 255.0
    da = buf[idx + 3] / 255.0
    oa = sa + da * (1.0 - sa)
    if oa > 0:
        inv = da * (1.0 - sa)
        buf[idx] = int((r * sa + buf[idx] * inv) / oa)
        buf[idx + 1] = int((g * sa + buf[idx + 1] * inv) / oa)
        buf[idx + 2] = int((b * sa + buf[idx + 2] * inv) / oa)
        buf[idx + 3] = int(oa * 255)


def _pill_cov(x, y, x0, y0, x1, y1, r):
    r = min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0)
    cx = max(x0 + r, min(x + 0.5, x1 - r))
    cy = max(y0 + r, min(y + 0.5, y1 - r))
    dx, dy = (x + 0.5) - cx, (y + 0.5) - cy
    return max(0.0, min(1.0, 0.5 - (math.hypot(dx, dy) - r)))


def bar_png_b64(bars, w_pt, h_pt):
    """Tiny @2x Retina RGBA PNG of one or more rounded pill bars (stdlib only)."""
    w, h, n = w_pt * 2, h_pt * 2, len(bars)
    buf = bytearray(w * h * 4)
    if n <= 1:
        pad_y, gap, bh = 2, 0, h - 4
    elif n == 2:
        pad_y, gap = 2, 6
        bh = (h - 2 * pad_y - gap) // 2
    else:
        pad_y, gap = 2, 4
        bh = max(4, (h - 2 * pad_y - gap * (n - 1)) // n)
    r = bh / 2.0
    for i, (frac, hex_col, rsv_pos) in enumerate(bars):
        y0, y1, x0, x1 = pad_y + i * (bh + gap), pad_y + i * (bh + gap) + bh, 1, w - 1
        c = hex_col.lstrip("#")
        fr, fg, fb = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
        fill_x = x0 + (x1 - x0) * max(0.0, min(1.0, frac))
        if 0 < frac < 1:
            fill_x = max(x0 + bh, min(fill_x, x1 - 4))
        for y in range(max(0, y0 - 1), min(h, y1 + 1)):
            for x in range(w):
                cov = _pill_cov(x, y, x0, y0, x1, y1, r)
                if cov <= 0:
                    continue
                idx = (y * w + x) * 4
                inner = _pill_cov(x, y, x0 + 1.2, y0 + 1.2, x1 - 1.2, y1 - 1.2, max(0.0, r - 1.2))
                _blend_px(buf, idx, 130, 130, 138, 60 * cov)
                if cov > inner:
                    _blend_px(buf, idx, 135, 135, 145, 145 * (cov - inner))
                if frac > 0:
                    fcov = _pill_cov(x, y, x0, y0, fill_x, y1, r) * cov
                    if fcov > 0:
                        _blend_px(buf, idx, fr, fg, fb, 255 * fcov)
                if rsv_pos and w >= 120:
                    rx = x0 + (x1 - x0) * rsv_pos
                    if abs((x + 0.5) - rx) < 1.0 and inner > 0.4:
                        _blend_px(buf, idx, 255, 255, 255, 140 * inner)
    raw = b"".join(b"\x00" + bytes(buf[y * w * 4:(y + 1) * w * 4]) for y in range(h))
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
           + _png_chunk(b"pHYs", struct.pack(">IIB", 5669, 5669, 1))
           + _png_chunk(b"IDAT", zlib.compress(raw, 9))
           + _png_chunk(b"IEND", b""))
    return base64.b64encode(png).decode("ascii")


def kind_claims(row, kind):
    """Split a pool's claims touching `kind` into (active, kept_outputs)."""
    keep = set(row.get("keep") or ())
    active, kept_out = [], []
    for c in row["claims"]:
        if kind not in c["hold"] and not c["used"].get(kind):
            continue
        if not c.get("doing") and c.get("outputs") and kind in keep:
            kept_out.append(c)
        else:
            active.append(c)
    order = {"run": 0, "clean": 1, None: 2, "gone": 3}
    active.sort(key=lambda c: (order.get(c.get("doing"), 4), -c["hold"].get(kind, 0), c["t"]))
    kept_out.sort(key=lambda c: (-c["hold"].get(kind, 0), c["t"]))
    return active, kept_out


def kind_caption(row, kind, active, kept_out, include_left=True):
    unit = row["unit"]
    free = (row.get("free") or {}).get(kind)
    total = (row.get("total") or {}).get(kind)
    rsv = (row.get("reserve") or {}).get(kind, 0)
    left = row["left"][kind]
    parts = []
    if include_left:
        parts.append(f"{amount(max(left, 0), unit)} left")
    if free is not None:
        if total and total > 0:
            parts.append(f"{amount(free)} / {amount(total, unit)} free")
        else:
            parts.append(f"{amount(free, unit)} free")
    if rsv > 0:
        rsv_s = f"{amount(rsv, unit)} reserve"
        if left < -0.05:
            rsv_s += f" ({amount(-left)} under)"
        parts.append(rsv_s)
    if active:
        held = sum(c["hold"].get(kind, 0) for c in active)
        parts.append(f"{len(active)} active ({amount(held, unit)})")
    if kept_out:
        held = sum(c["hold"].get(kind, 0) for c in kept_out)
        parts.append(f"{len(kept_out)} kept ({amount(held, unit)})")
    if not active and not kept_out:
        parts.append("idle")
    return " · ".join(parts)


def kind_claim_text(c, kind, unit, is_kept, tag_kept=False):
    hold, used = c["hold"].get(kind, 0), c["used"].get(kind, 0)
    if not is_kept and used > 0 and (c.get("doing") == "run" or abs(used - hold) > 0.05):
        size = f"{amount(used)} / {amount(hold, unit)}"
    else:
        size = amount(hold, unit)
    state = {"run": " · running", "clean": " · cleaning", "gone": " · died"}.get(
        c.get("doing"), " · kept" if is_kept and tag_kept else "")
    note = f" — {c['note']}" if c.get("note") else ""
    return f"{c['owner']} · {size} · {age_str(c['since'])}{state}{note}"


def waiter_resources_text(t, pool_units):
    wants = t.get("wants") if isinstance(t.get("wants"), dict) else {}
    parts = []
    for r in t["resources"]:
        w = wants.get(r)
        if isinstance(w, dict) and isinstance(w.get("want"), dict) and w["want"]:
            unit = pool_units.get(r, "")
            ask = ", ".join(f"{short_amount(v, unit)} {xbar_safe(k)}"
                            for k, v in w["want"].items())
            parts.append(f"{xbar_safe(r)} ({ask})")
        else:
            parts.append(xbar_safe(r))
    return ", ".join(parts)


def xbar_action(plugin, prefix, label, action, target):
    """A SwiftBar submenu item that asks the plugin to run `action` on `target`."""
    return (f'{prefix}{label} | bash="{plugin}" param1={action} param2={target} '
            "terminal=false refresh=true")


def xbar_force(plugin, name, label):
    """A SwiftBar submenu item that asks the plugin to force-release `name`."""
    return xbar_action(plugin, "--", label, "force", name)


def xbar_safe(s):
    """A ledger-derived string (owner, note, resource/group name), made
    safe to interpolate into an xbar/SwiftBar menu line: those lines are
    '|'-delimited key=value pairs, so an unescaped '|' could inject a fake
    param, and any line break could inject a fake extra menu line/item.
    SwiftBar splits on every Unicode line break (\\v, \\f, \\x85, \\u2028,
    \\u2029, ...), not just \\r/\\n, so fold all of them via splitlines()."""
    return " ".join(str(s).splitlines()).replace("|", "¦")


def xbar_title(rows, waiting, plugin=None):
    held = [r for r in rows if r.get("owner")]
    pools = [r for r in rows if "claims" in r]
    counts = ([f"✋{len(held)}"] if held else []) + ([f"⏳{len(waiting)}"] if waiting else [])
    if not pools:
        return "dibs " + (" ".join(counts) or "✓")
    bars, tip_parts, text_bars, err_pools, severity = [], [], [], [], 0
    for p in pools:
        if p["left"] is None:
            err_pools.append(xbar_safe(p["resource"]))
            tip_parts.append(f"{xbar_safe(p['resource'])}: error")
            severity = 2
            continue
        items = []
        for k in p["left"]:
            col = kind_color(p, k)
            severity = max(severity, 2 if col == COLOR_BAD else 1 if col == COLOR_WARN else 0)
            bars.append((kind_frac(p, k), col, None))
            lbl = xbar_safe(KIND_LABEL.get(k, k))
            tip_parts.append(f"{lbl}: {amount(max(p['left'][k], 0), p['unit'])} left")
            items.append(f"{xbar_safe(k)} {gauge_bar(p, k, 5)}")
        text_bars.append(f"{xbar_safe(p['resource'])}: {', '.join(items)}"
                         if len(pools) > 1 else " · ".join(items))
    if plugin:
        warn = f" {' '.join(f'{n} ⚠' for n in err_pools)}" if err_pools else ""
        title = ("dibs " + " ".join(counts)).rstrip() + warn
        params = []
        if bars:
            params.append(f"image={bar_png_b64(bars, 28, 15)}")
        if err_pools:
            params.append(f"color={COLOR_BAD}")
        if tip_parts:
            tip = xbar_safe(" · ".join(tip_parts)).replace('"', "'")
            params.append(f'tooltip="{tip}"')
        return f"{title} | {' '.join(params)}" if params else title
    head = " ".join(counts) or ("✓" if severity < 2 else "")
    parts = [head, *text_bars, *(f"{n} ⚠" for n in err_pools)]
    title = "dibs " + " · ".join(p for p in parts if p)
    color = {2: COLOR_BAD, 1: COLOR_WARN}.get(severity)
    return f"{title} | color={color}" if color else title


def xbar_pool_lines(r, plugin):
    """Render a pool's kinds (e.g. Memory & Storage) as bar-first visual blocks."""
    pool, name, unit = r["resource"], xbar_safe(r["resource"]), r["unit"]
    can_act = bool(plugin and isinstance(pool, str) and NAME_RE.match(pool))
    sym = " symbolize=false" if plugin else ""
    lines = [f"{name} | color=gray size=11"]
    if r["left"] is None:
        lines.append(f"{name} — {xbar_safe(left_str(r))} | color={COLOR_BAD}{sym}")
        for c in r["claims"]:
            lines.append(f"--{xbar_safe(claim_line(c, unit))} | length=72{sym}")
        return lines
    kinds = list(r["left"])
    labels = {k: xbar_safe(KIND_LABEL.get(k, k)) for k in kinds}
    lw = max((len(s) for s in labels.values()), default=0)
    for k in kinds:
        color = kind_color(r, k)
        if plugin:
            img = bar_png_b64([(kind_frac(r, k), color, kind_reserve_pos(r, k))], 88, 10)
            tip = xbar_safe(f"{amount(max(r['left'][k], 0), unit)} left").replace('"', "'")
            lines.append(f"{labels[k]} | color={color} image={img} tooltip=\"{tip}\"")
        else:
            lines.append(f"{labels[k]:<{lw}}  {gauge_bar(r, k)} | font=Menlo size=12 color={color}")
        active, kept_out = kind_claims(r, k)
        waiters = kind_waiters(r, k)
        sub = []
        if active:
            held_sum = sum(c["hold"].get(k, 0) for c in active)
            used_sum = sum(c["used"].get(k, 0) for c in active)
            detail = (f"{amount(used_sum)} / {amount(held_sum, unit)}"
                      if used_sum > 0 else amount(held_sum, unit))
            sub.append(f"--Active ({len(active)} · {detail}) | color=gray size=11")
            for c in active:
                sub.append(f"--{xbar_safe(kind_claim_text(c, k, unit, False))}"
                           f" | length=72{sym}")
                if (can_act and c.get("doing") != "clean"
                        and isinstance(c.get("id"), str) and NAME_RE.match(c["id"])):
                    sub.append(xbar_action(plugin, "----", "Force release…",
                                           "force-pool", f"{pool}:{c['id']}"))
        if kept_out:
            if sub:
                sub.append("-----")
            reclaim = sum(c["hold"].get(k, 0) for c in kept_out)
            sub.append(f"--Kept outputs ({len(kept_out)} · {amount(reclaim, unit)} reclaimable)"
                       " | color=gray size=11")
            for c in kept_out:
                sub.append(f"--{xbar_safe(kind_claim_text(c, k, unit, True))}"
                           f" | length=72{sym}")
                if (can_act and isinstance(c.get("id"), str) and NAME_RE.match(c["id"])):
                    sz = c["hold"].get(k, 0)
                    lbl = f"Clean output ({amount(sz, unit)})…" if sz > 0 else "Clean output…"
                    sub.append(xbar_action(plugin, "----", lbl,
                                           "clean-claim", f"{pool}:{c['id']}"))
            if can_act and len(kept_out) >= 2:
                sub.append("-----")
                sub.append(xbar_action(plugin, "--",
                                       f"Clean all kept outputs ({amount(reclaim, unit)})…",
                                       "clean-kept", pool))
        if waiters:
            if sub:
                sub.append("-----")
            sub.append(f"--Waiting on {labels[k].lower()} ({len(waiters)}) | color=gray size=11")
            for w, need in waiters:
                sub.append(f"--⏳ {xbar_safe(w['owner'])} · needs {amount(need, unit)}"
                           f" · {age_str(w['since'])} | length=72{sym}")
        lines.extend(sub)
        lines.append(f"  {xbar_safe(kind_caption(r, k, active, kept_out))}"
                     " | size=11 color=gray trim=false")
    return lines


def watch_pool_lines(r):
    """Render a pool's kinds (Memory & Storage) for `dibs watch`."""
    unit = r["unit"]
    if r["left"] is None:
        return [f"  🔴 {r['resource']}: {left_str(r)}"]
    kinds = list(r["left"])
    labels = {k: KIND_LABEL.get(k, k) for k in kinds}
    lw = max((len(s) for s in labels.values()), default=0)
    dots = {COLOR_OK: "🟢", COLOR_WARN: "🟡", COLOR_BAD: "🔴"}
    lines = [f"  📦 {r['resource']}"]
    for k in kinds:
        dot = dots[kind_color(r, k)]
        active, kept_out = kind_claims(r, k)
        cap = kind_caption(r, k, active, kept_out)
        lines.append(f"    {dot} {labels[k]:<{lw}}  {gauge_bar(r, k)}  — {cap}")
        for c in active:
            lines.append(f"       {kind_claim_text(c, k, unit, False)}")
        for c in kept_out:
            lines.append(f"       {kind_claim_text(c, k, unit, True, tag_kept=True)}")
    return lines


def cmd_status(a):
    names = {n.partition(":")[0] for n in resolve_targets([a.resource])} if a.resource else ()
    rows = ledger_rows(names)
    if a.resource:
        rows = [r for r in rows if r["resource"] in names]
        if not rows:
            if a.json:
                print(json.dumps(rows, indent=2))
            else:
                print(f"{a.resource}: free")
            return 0
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    if a.xbar:
        held = [r for r in rows if r.get("owner")]
        pools = [r for r in rows if "claims" in r]
        devices = [r for r in rows if "claims" not in r]
        waiting = live_tickets()
        plugin = os.environ.get("SWIFTBAR_PLUGIN_PATH")  # SwiftBar sets it; xbar doesn't
        print(xbar_title(rows, waiting, plugin))
        print("---")
        if not rows:
            print("no resources.json yet | color=gray")
        for i, r in enumerate(pools):
            if i:
                print("---")
            for line in xbar_pool_lines(r, plugin):
                print(line)
        if pools and devices:
            print("---")
            free_devs = sum(1 for r in devices if not r.get("owner") and not r.get("missing"))
            held_devs = sum(1 for r in devices if r.get("owner"))
            summary = (f" · {held_devs} held, {free_devs} free"
                       if held_devs else f" · {free_devs} free")
            print(f"Devices{summary} | color=gray size=11")
        for r in devices:
            name = xbar_safe(r["resource"])
            if not r.get("owner"):
                print(f"{name} — {xbar_safe(r['missing'])} | color=gray" if r.get("missing")
                      else f"{name} — free | color={COLOR_OK}")
                continue
            note = f" · {xbar_safe(r['note'])}" if r.get("note") else ""
            grp = f" · {xbar_safe(r['group'])}" if r.get("group") else ""
            grp += f" · {xbar_safe(r['missing'])}" if r.get("missing") else ""
            print(f"{name} — {xbar_safe(r['owner'])}{note}{grp} | color={COLOR_BAD}")
            if (plugin and isinstance(r["resource"], str)
                    and NAME_RE.match(r["resource"])):
                print(xbar_force(plugin, r["resource"], f"Force release {name}…"))
                if (r.get("group") and isinstance(r["group"], str)
                        and NAME_RE.match(r["group"])):
                    members = ", ".join(xbar_safe(h["resource"]) for h in held
                                        if h.get("group") == r["group"])
                    print(xbar_force(plugin, r["group"],
                                     f"Force release group {xbar_safe(r['group'])} ({members})…"))
        if waiting:
            pool_units = {r["resource"]: r["unit"] for r in pools}
            sym = " symbolize=false" if plugin else ""
            print("---")
            print(f"Waiting ({len(waiting)}) | color=gray size=11" if pools
                  else "Waiting | color=gray")
            for t in waiting:
                resources = waiter_resources_text(t, pool_units)
                tail = f" | length=72{sym}" if pools else ""
                print(f"⏳ {xbar_safe(t['owner'])} · {age_str(t['since'])} — {resources}{tail}")
        return 0
    if not rows:
        print(NO_REGISTRY, file=sys.stderr)
        return 1
    for r in rows:
        if "claims" in r:
            print(pool_text(r))
        elif r.get("owner"):
            print(holder_line(r["resource"], r))
        else:
            desc = f"  ({r['description']})" if r.get("description") else ""
            print(f"{r['resource']}: {r.get('missing') or 'free'}{desc}")
        if r.get("waiting"):
            print(queue_line(r["resource"], r["waiting"]))
    return 0


def cmd_past(a):
    """What finished jobs really used: the best base for the next estimate."""
    cfg = pool_config(a.pool)
    if cfg is None:
        raise SystemExit(f"dibs: {a.pool!r} is not a pool")
    try:
        lines = (POOLS / f"{a.pool}.log.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    found = []
    for line in lines:
        try:
            j = json.loads(line)
            text = (f"{amounts(j['peak'], cfg['unit'])} (claimed {j['job']}), "
                    f"{j['seconds']}s, {j['owner']} in {j['root']}")
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        text += f": {json.dumps(j['note'], ensure_ascii=False)}" if j.get("note") else ""
        text += f", failed ({j['exit']})" if j.get("exit") else ""
        if j["peak"] and all(w.lower() in text.lower() for w in a.words):
            found.append(text)
    print("\n".join(found[-10:]) or f"{a.pool}: no finished job like that yet")
    return 0


def cmd_wait(a):
    for name in a.resources:
        if pool_config(name.partition(":")[0]):
            raise SystemExit(f"dibs: wait is for single things; use: dibs claim --wait {name}")
    deadline = time.time() + a.timeout if a.timeout else None
    ears = Ears(True, a.poll)
    while True:
        resources = resolve_targets(a.resources)
        held = next(((r, rec) for r in resources
                     if (rec := read_lock(lock_path(r)))), None)
        room = Room()
        gone = next((f"{r}: {why}" for r in resources if (why := room.missing_device(r))), None)
        if held is None and gone is None:
            print(", ".join(a.resources) + ": free")
            return 0
        if deadline and time.time() > deadline:
            print("timeout: " + (holder_line(*held) if held else gone), file=sys.stderr)
            return 4
        ears.wait()


def cmd_run(a):
    import subprocess
    if "--" in a.argv:
        i = a.argv.index("--")
        if a.argv[:i]:
            print("dibs run: put dibs flags BEFORE <resource> "
                  f"(these were ignored: {' '.join(a.argv[:i])})", file=sys.stderr)
            return 1
        argv = a.argv[i + 1:]
    else:
        argv = a.argv
    if argv and argv[0].startswith("-"):
        print("dibs run: put dibs flags BEFORE <resource>; the command goes "
              "after -- (dibs run --note x <resource> -- cmd ...)", file=sys.stderr)
        return 1
    if not argv:
        print("dibs run: no command given (dibs run <resource> -- cmd ...)",
              file=sys.stderr)
        return 1
    a.resources = [a.resource]
    if pool_config(a.resource.partition(":")[0]):
        return run_in_pool(a, argv)
    # Fix the owner now so the `finally` below compares against the same
    # value we claimed with. Recomputing default_owner() there would embed
    # whatever our *current* parent pid is, which can differ from claim
    # time if our parent has already exited (e.g. a backgrounded shell) —
    # the lock would then look like someone else's and never be released.
    a.owner = a.owner or default_owner()
    rc = cmd_claim(a)
    if rc != 0:
        return rc
    rc = 1
    try:
        since = (read_lock(lock_path(a.resource)) or {}).get("since")
        around = os.environ.get("DIBS_RUN_DEVICES", "")
        rc = subprocess.call(argv, env={
            **os.environ, "DIBS_RUN_DEVICES": f"{around} {a.resource}@{since}".strip()})
    finally:
        # The command may have run long enough for someone to force-release
        # and re-claim this resource; only drop the lock if it's still ours.
        # A non-dict record (corrupt/hand-edited) is treated as not ours.
        rec = read_lock(lock_path(a.resource))
        if isinstance(rec, dict) and rec.get("owner") == a.owner:
            try:
                unlink_lock(lock_path(a.resource))
                print(f"released {a.resource}", file=sys.stderr)
            except OSError as e:
                print(f"dibs run: could not release {a.resource}: {e}\n"
                      f"(release it with: dibs release {a.resource} --owner {a.owner})",
                      file=sys.stderr)
                rc = rc or 1  # a lock left behind is not a clean exit
        elif isinstance(rec, dict):
            print(f"left {a.resource} alone: now held by {rec.get('owner')}",
                  file=sys.stderr)
    return rc


def cmd_watch(a):
    ears = Ears(True, a.poll)
    try:
        while True:
            rows = ledger_rows()
            sys.stdout.write("\x1b[2J\x1b[H")
            print(f"dibs ledger · {LEDGER}  (ctrl-c to quit)\n")
            if not rows:
                print("  " + NO_REGISTRY)
            for r in rows:
                if "claims" in r:
                    for line in watch_pool_lines(r):
                        print(line)
                elif r.get("owner"):
                    print("  🔴 " + holder_line(r["resource"], r))
                elif r.get("missing"):
                    print(f"  ⚪ {r['resource']}: {r['missing']}")
                else:
                    print(f"  🟢 {r['resource']}: free")
                if r.get("waiting"):
                    print("  " + queue_line(r["resource"], r["waiting"]))
            sys.stdout.flush()
            ears.wait()
    except KeyboardInterrupt:
        return 0


def _parse_reserve_override(spec):
    out = {}
    for part in spec.split(","):
        kind, eq, num = part.partition("=")
        if not eq or not kind or not re.match(r"^\d{1,9}(\.\d+)?\Z", num) or kind in out:
            raise SystemExit(f"dibs: bad --reserve {spec!r} (expected e.g. mem=8 or mem=8,disk=12)")
        v = float(num)
        out[kind] = int(v) if v.is_integer() else v
    return out


def _enabled_plugins(reg):
    where = {}
    for key, entry in (reg or {}).items():
        if is_device_list(entry):
            for ref in device_refs({key: entry})[0]:
                where.setdefault(ref, []).append(key)
        elif isinstance(entry, dict):
            for ref in pool_refs(entry):
                where.setdefault(ref, []).append(key)
    return where


def _load_plugin_meta(ref, catalog):
    if ref in catalog:
        return ref, catalog[ref]
    if _is_plugin_path(ref):
        path = os.path.expanduser(ref)
        if not os.path.isfile(path):
            raise SystemExit(f"dibs: plugin file not found: {ref}")
        try:
            mod = load_plugin(path)
            meta = getattr(mod, "PLUGIN", None)
        except Exception as e:
            raise SystemExit(f"dibs: could not load plugin {ref!r}: {e}")
        if not (isinstance(meta, dict) and meta.get("type") in ("devices", "pool")):
            raise SystemExit(f"dibs: {ref!r} does not define a valid PLUGIN dict")
        return ref, {**meta, "source": "path", "path": path}
    raise SystemExit(f"dibs: unknown plugin {ref!r} (available: {', '.join(catalog) or 'none'})")


def cmd_plugin(a):
    catalog = discover_plugins()
    if a.plugin_cmd == "list":
        where = _enabled_plugins(registry() or {})
        rows = []
        for name, meta in catalog.items():
            locs = where.get(name, [])
            rows.append({
                "name": name,
                "type": meta["type"],
                "source": meta["source"],
                "description": meta.get("description", ""),
                "enabled": bool(locs),
                "where": locs,
            })
        if a.json:
            print(json.dumps(rows, indent=2))
            return 0
        if not rows:
            print("no plugins found")
            return 0
        nw = max(len(r["name"]) for r in rows)
        sw = max(len(
            ("enabled" if r["where"] == ["devices"]
             else f"enabled ({', '.join(r['where'])})" if r["where"] else "-")
        ) for r in rows)
        for r in rows:
            st = ("enabled" if r["where"] == ["devices"]
                  else f"enabled ({', '.join(r['where'])})" if r["where"] else "-")
            tag = " [user]" if r["source"] == "user" else ""
            print(f"{r['name']:<{nw}}  {r['type']:<7}  {st:<{sw}}  {r['description']}{tag}")
        return 0

    if a.plugin_cmd == "add":
        targets = [_load_plugin_meta(ref, catalog) for ref in a.names]
        overrides = _parse_reserve_override(a.reserve) if a.reserve else {}
        if overrides:
            known_kinds = {k for _, m in targets if m["type"] == "pool"
                           for k in (m.get("reserve") or ())}
            extra = sorted(set(overrides) - known_kinds)
            if extra:
                raise SystemExit(f"dibs: --reserve kind(s) {', '.join(extra)} not provided by "
                                 f"{', '.join(a.names)}")
        if a.pool and not NAME_RE.match(a.pool):
            raise SystemExit(f"dibs: bad pool name {a.pool!r}")
        with ledger_lock(LEDGER / "resources.lock"):
            reg = registry() or {}
            changed = False
            for ref, meta in targets:
                if meta["type"] == "devices":
                    key = next((k for k, v in reg.items() if is_device_list(v)), "devices")
                    entry = reg.get(key)
                    if entry is None:
                        reg[key] = {"plugins": [ref]}
                        changed = True
                        print(f"enabled {ref} (devices)")
                        continue
                    cur = list(device_refs({key: entry})[0])
                    if ref in cur:
                        print(f"{ref}: already enabled")
                        continue
                    updated = {k: v for k, v in entry.items()
                               if k not in ("devices", "plugin", "plugins")}
                    updated["plugins"] = cur + [ref]
                    reg[key] = updated
                    changed = True
                    print(f"enabled {ref} (devices)")
                else:
                    pool = a.pool or meta.get("pool") or ref
                    if not NAME_RE.match(pool):
                        raise SystemExit(f"dibs: bad pool name {pool!r}")
                    existing = reg.get(pool)
                    if existing is None:
                        rsv = {k: overrides.get(k, v)
                               for k, v in (meta.get("reserve") or {}).items()}
                        entry = {
                            "description": meta.get("pool_description")
                            or meta.get("description", ""),
                            "plugins": [ref],
                            "unit": meta.get("unit", ""),
                            "reserve": rsv,
                        }
                        if meta.get("keep"):
                            entry["keep"] = list(meta["keep"])
                        reg[pool] = entry
                        changed = True
                        print(f"enabled {ref} in pool {pool}")
                        continue
                    if not isinstance(existing, dict) or is_device_list(existing):
                        raise SystemExit(f"dibs: {pool!r} is already defined as a non-pool "
                                         "resource; pick another with --pool")
                    if ("helper" in existing and "plugins" not in existing
                            and "plugin" not in existing):
                        raise SystemExit(f"dibs: pool {pool!r} uses custom helper "
                                         f"{existing['helper']!r}; remove it or pass --pool NAME")
                    cur = pool_refs(existing)
                    already_in = ref in cur
                    if not already_in:
                        existing.pop("plugin", None)
                        existing["plugins"] = cur + [ref]
                    rsv = dict(existing.get("reserve") or {})
                    rsv_changed = False
                    for k, v in (meta.get("reserve") or {}).items():
                        new_v = overrides[k] if k in overrides else rsv.get(k, v)
                        if rsv.get(k) != new_v:
                            rsv[k] = new_v
                            rsv_changed = True
                    existing["reserve"] = rsv
                    if not existing.get("unit") and meta.get("unit"):
                        existing["unit"] = meta["unit"]
                    if not existing.get("description"):
                        existing["description"] = (meta.get("pool_description")
                                                   or meta.get("description", ""))
                    if meta.get("keep"):
                        keep = list(existing.get("keep") or ())
                        for k in meta["keep"]:
                            if k not in keep:
                                keep.append(k)
                        existing["keep"] = keep
                    if already_in and not rsv_changed:
                        print(f"{ref}: already enabled in pool {pool}")
                    else:
                        changed = True
                        verb = "updated" if already_in else "enabled"
                        print(f"{verb} {ref} in pool {pool}")
            if changed:
                write_registry(reg)
        return 0

    if a.plugin_cmd == "remove":
        with ledger_lock(LEDGER / "resources.lock"):
            reg = registry()
            if not reg:
                for ref in a.names:
                    print(f"{ref}: not enabled")
                return 0
            changed = False
            for ref in a.names:
                removed_from = []
                for key in list(reg):
                    entry = reg[key]
                    if is_device_list(entry):
                        if a.pool:
                            continue
                        cur = device_refs({key: entry})[0]
                        if ref not in cur:
                            continue
                        rest = [x for x in cur if x != ref]
                        if rest:
                            updated = {k: v for k, v in entry.items()
                                       if k not in ("devices", "plugin", "plugins")}
                            updated["plugins"] = rest
                            reg[key] = updated
                        else:
                            del reg[key]
                        removed_from.append(key)
                    elif isinstance(entry, dict) and (not a.pool or key == a.pool):
                        cur = pool_refs(entry)
                        if ref not in cur:
                            continue
                        rest = [x for x in cur if x != ref]
                        if not rest:
                            del reg[key]
                        else:
                            entry.pop("plugin", None)
                            entry.pop("helper", None)
                            entry["plugins"] = rest
                            drop_meta = catalog.get(ref) or {}
                            keep_kinds = {k for r in rest
                                          for k in ((catalog.get(r) or {}).get("reserve") or ())}
                            for k in (drop_meta.get("reserve") or ()):
                                if k not in keep_kinds and isinstance(entry.get("reserve"), dict):
                                    entry["reserve"].pop(k, None)
                            if isinstance(entry.get("keep"), list):
                                keep_keep = {k for r in rest
                                             for k in ((catalog.get(r) or {}).get("keep") or ())}
                                entry["keep"] = [k for k in entry["keep"]
                                                 if k not in (drop_meta.get("keep") or ())
                                                 or k in keep_keep]
                                if not entry["keep"]:
                                    entry.pop("keep", None)
                        removed_from.append(key)
                if removed_from:
                    changed = True
                    print(f"disabled {ref} ({', '.join(removed_from)})")
                else:
                    print(f"{ref}: not enabled")
            if changed:
                write_registry(reg)
        return 0
    return 1


def main():
    p = argparse.ArgumentParser(
        prog="dibs", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"dibs {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def add_claim_args(sp, multi):
        if multi:
            sp.add_argument("resources", nargs="+", metavar="resource",
                            help="resource or group names")
        else:
            sp.add_argument("resource", help="resource or group name")
        sp.add_argument("--note", help="why you have it")
        sp.add_argument("--as", dest="as_group", metavar="GROUP",
                        help="name the group (default: auto g-xxxxxx when "
                             "claiming several resources)")
        sp.add_argument("--owner", help="override owner id (or set $DIBS_OWNER)")
        sp.add_argument("--wait", action="store_true", help="wait in line until claimable")
        sp.add_argument("--timeout", type=int,
                        help="give up after N seconds (with --wait)")
        sp.add_argument("--poll", type=int, default=5, help="poll interval seconds")

    sp = sub.add_parser(
        "claim", help="claim resources/groups, all-or-nothing (exit 2 if busy)")
    add_claim_args(sp, multi=True)
    sp.set_defaults(fn=cmd_claim)

    sp = sub.add_parser("release", help="release resources/groups you hold")
    sp.add_argument("resources", nargs="+", metavar="resource")
    sp.add_argument("--owner")
    sp.add_argument("--force", action="store_true",
                    help="break someone else's lock")
    sp.set_defaults(fn=cmd_release)

    sp = sub.add_parser("status", help="show the ledger (all, or one resource)")
    sp.add_argument("resource", nargs="?", help="a resource or group tag")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--xbar", action="store_true",
                    help="xbar/SwiftBar plugin output")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("past", help="what a pool's last finished jobs really used")
    sp.add_argument("pool")
    sp.add_argument("words", nargs="*", help="only jobs with these words in their line")
    sp.set_defaults(fn=cmd_past)

    sp = sub.add_parser("wait", help="block until resources are free (no claim)")
    sp.add_argument("resources", nargs="+", metavar="resource")
    sp.add_argument("--timeout", type=int)
    sp.add_argument("--poll", type=int, default=5)
    sp.set_defaults(fn=cmd_wait)

    sp = sub.add_parser(
        "run", help="claim, run a command, auto-release: dibs run gpu -- make train")
    add_claim_args(sp, multi=False)
    sp.add_argument("argv", nargs=argparse.REMAINDER)
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("watch", help="live terminal view of the ledger")
    sp.add_argument("--poll", type=int, default=2)
    sp.set_defaults(fn=cmd_watch)

    sp = sub.add_parser("plugin", help="list, enable, or disable dibs plugins")
    psub = sp.add_subparsers(dest="plugin_cmd", required=True)
    pl = psub.add_parser("list", help="list available official and user plugins")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(fn=cmd_plugin)
    pa = psub.add_parser("add", help="enable one or more plugins in resources.json")
    pa.add_argument("names", nargs="+", metavar="plugin", help="plugin name or .py path")
    pa.add_argument("--pool", help="target pool name for pool plugins (default: plugin's pool)")
    pa.add_argument("--reserve", help="override reserve amounts, e.g. mem=8,disk=12")
    pa.set_defaults(fn=cmd_plugin)
    pr = psub.add_parser("remove", help="disable one or more plugins in resources.json")
    pr.add_argument("names", nargs="+", metavar="plugin", help="plugin name or .py path")
    pr.add_argument("--pool", help="only remove from this pool")
    pr.set_defaults(fn=cmd_plugin)

    # Split `run` at the first -- ourselves: argparse drops it, and then a
    # command with a -- of its own gets cut in the wrong place.
    args, command = sys.argv[1:], []
    if args[:1] == ["run"] and "--" in args:
        i = args.index("--")
        args, command = args[:i], args[i:]
    a = p.parse_args(args)
    if command:
        a.argv += command
    sys.exit(a.fn(a))


if __name__ == "__main__":
    main()
