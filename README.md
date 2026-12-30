<div align="center">

# ✋ call-dibs

**Call dibs on shared stuff.**

A tiny lock ledger so humans and AI agents stop fighting over the same phone, GPU, or test bench.

[![CI](https://github.com/NeoMarcoPolo/call-dibs/actions/workflows/ci.yml/badge.svg)](https://github.com/NeoMarcoPolo/call-dibs/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/call-dibs)](https://pypi.org/project/call-dibs/)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

</div>

```console
$ dibs claim phone-a --note "regression run"
claimed phone-a as alice

$ dibs claim phone-a                      # …from another session
BUSY phone-a: held by alice since 2026-09-02T21:14:03Z (3m ago) — "regression run"

$ dibs release phone-a
released phone-a (was alice)
```

## Why

You have one test phone, one GPU, one hardware bench — and several
terminals (or several coding agents) that can all reach it. `dibs` is the
smallest thing that makes them take turns.

- **One file, no dependencies.** A single Python script, stdlib only. No
  daemon, no server, no database.
- **Cross-platform.** macOS, Linux, Windows.
- **Legible.** The ledger is one human-readable JSON file per resource, and
  every "busy" says *who*, *since when*, and *why*.
- **Agent-friendly.** Stable exit codes, `--json`, a blocking `--wait`, and a
  `run` wrapper that always releases — even when the command fails.

## Install

```sh
pipx install call-dibs        # or: pip install call-dibs · uv tool install call-dibs
```

Works the same on macOS, Linux, and Windows. Prefer no package manager? It's
one file — [`dibs.py`](dibs.py) — drop it on your `PATH`.

## Set up

Tell `dibs` what you share. Write `~/.dibs/resources.json` once, by hand:

```json
{
  "phone-a": "Android test phone on the bench",
  "gpu-0": "the shared training GPU",
  "printer": "label printer, room 2"
}
```

Only these names can be claimed, so a typo can't silently create a new lock.
Claim, release, and status never edit this file; only `dibs plugin add/remove`
does when you opt into plugins.

## Use

| command | what it does |
|---|---|
| `dibs claim <r...> [--note ...] [--wait [--timeout N]]` | claim one or more resources. Exit `2` + holder info if busy; `--wait` waits in line |
| `dibs release <r...> [--force]` | release |
| `dibs status [r\|group] [--json]` | who has what (a group tag shows its members) |
| `dibs wait <r...> [--timeout N]` | block until free, without claiming |
| `dibs run <r> -- <cmd...>` | claim → run → always release |
| `dibs watch` | live terminal view |
| `dibs plugin list\|add\|remove` | list, enable, or disable official or user plugins |

Exit codes: `0` ok · `2` busy · `3` not yours · `4` wait timeout · `1` error.

### Who's asking

Every claim records an owner, and only that owner can release it. Name
yourself once per session with `DIBS_OWNER`:

```sh
export DIBS_OWNER=alice                    # people
DIBS_OWNER=agent:task-123 dibs claim …     # agents: inline, so every call agrees
```

If it's unset, `dibs` falls back to `user@host:pid` — fine for one-off use,
wrong for agents whose shell changes every command. `--force` releases
someone else's lock when they're gone.

### Groups

Claim several resources in one call and they form a group. The claim is
all-or-nothing — if any resource is busy, nothing is taken — and the group
gets a tag so you can drop the whole set at once:

```console
$ dibs claim phone-a gpu-0 --note "regression run"
claimed gpu-0 as alice
claimed phone-a as alice
group g-3fa2c1: gpu-0, phone-a (discard with: dibs release g-3fa2c1)

$ dibs release g-3fa2c1
```

Name the group yourself with `--as NAME`.

### Waiting in line

`claim --wait` takes a place in line. When something frees up, the
longest waiter that can use it goes first, and a claim without `--wait`
can't jump ahead of it — it gets `BUSY … free, but next in line is …`.
A waiter still blocked on something else doesn't hold up devices it isn't
using yet, so a big multi-resource claim can still lose its turn to
smaller ones.

On macOS a waiting claim hears a release at once. Elsewhere it looks every
`--poll` seconds (5).

Your place lasts only while the wait is running: time out, Ctrl-C, or get
killed and you're out of line (a retry starts at the back). `dibs status`
shows the line under each resource; `--json` rows gain a `waiting` list.

### Plugins

Basic `dibs` is just the lock ledger — no plugins are enabled until you add
them. Official stdlib-only plugins ship with `call-dibs` and can be toggled
from the CLI:

```sh
dibs plugin list
dibs plugin add android-devices ios-devices ios-simulators android-emulators
dibs plugin add mac-memory mac-storage                    # composed "mac" pool
dibs plugin add mac-memory --pool box --reserve mem=8     # custom pool/reserve
dibs plugin remove ios-simulators
```

| plugin | type | what it adds |
|---|---|---|
| `android-devices` | devices | Connected USB Android phones (via `adb`) |
| `android-emulators` | devices | Local Android Virtual Devices (AVDs) |
| `ios-devices` | devices | Connected USB iPhones (macOS `usbmuxd`) |
| `ios-simulators` | devices | Xcode iOS Simulators (macOS `CoreSimulator`) |
| `mac-memory` | pool | macOS free memory (minus swap) and job/simulator memory footprint |
| `mac-storage` | pool | macOS free disk space accounting (no build cleaning) |
| `win-cpu` | pool | Windows processor threads: as many jobs as fill it, all one step below normal priority |

Pool plugins compose under one pool entry (`"plugins": ["mac-memory", "mac-storage"]`),
and device plugins compose under `"devices"` (with optional `"ignore": ["<serial>"]`
to skip a personal device). Drop your own `.py` plugins into `~/.dibs/plugins/`
(with a `PLUGIN = {"name": ..., "type": "devices"|"pool", ...}` dict) and they
appear in `dibs plugin list` alongside the official ones.

### Devices that come and go

Instead of writing down every phone, enable device plugins (`dibs plugin add
android-devices ios-devices`) or point at a custom helper file:

```json
{ "devices": { "plugins": ["android-devices", "ios-devices"] } }
```

(Legacy single-helper syntax `{ "devices": { "devices": "~/.dibs/my_devices.py" } }`
continues to work too.)

A device is added by itself the first time it is seen, under a name made from
what it calls itself (`Pixel 3` becomes `pixel-3`), and can be claimed right
away. When it is unplugged it disappears from `dibs status`, unless someone
holds it or waits for it:

- `claim --wait` keeps its place and gets the device when it is back.
- Whoever holds it keeps it. A restart looks the same as unplugging.
- A name that was never seen is an error, so a typo doesn't wait forever.

`dibs` remembers names in `~/.dibs/devices.json`; change one there.

The helper is a Python file that `dibs` loads:

| in the file | what it is |
|---|---|
| `look(start)` | `(devices, failed)`. A device is `{"kind": "phone", "id": "<serial>", "there": True}`, plus `what` (shown in `status`) and, if it can't be used, `"there": False` and `why`. `failed` is `{kind: reason}` for kinds it can't see right now. `start` is true when a claim asks for a device: only then start a service it needs |
| `name(device)` | what to call a device seen for the first time |
| `listen()` | `(connections, folders)`: open sockets that say something, and folders that change, when a device comes or goes. Put `None` for a connection that can't be made yet |
| `FORGET` | kinds that never come back once they are gone, like a deleted simulator |

If the helper fails, no device is granted, and claims in line keep their place.
Every claim asks it, so keep it quick and give whatever it calls a time limit.

### Pools: claim an amount

Some things aren't held by one person but used up a bit at a time: a machine's
memory and disk, a GPU's memory. Define those as a pool:

```json
{
  "mac": {
    "description": "this Mac's memory and disk",
    "helper": "~/.dibs/mac-room.py",
    "unit": "GB",
    "reserve": {"mem": 6, "disk": 10},
    "keep": ["disk"]
  }
}
```

```sh
dibs run --wait mac:mem=14,disk=4 -- ./gradlew assembleDebug
dibs claim --wait phone-a mac:mem=4,disk=2   # together with a device
dibs past mac                                # what finished jobs really used
dibs release mac                             # done with the output: delete it
```

The only number you set is `reserve`, what must always stay free. How much a job
needs is up to whoever starts it: give your best estimate of the most it will
use. When it ends, `dibs` says what it really used, and `dibs past mac [words]`
lists the last ones, so the next estimate is better.

What is left is what is free right now, minus `reserve`, minus what earlier
claims asked for but don't use yet. Checking and claiming happen under one
lock, so claims made at the same moment can't add up to more than is there.

One rule for the line: if everything a job asks for is there, it starts, the
oldest first. If not, it keeps waiting.

`dibs run` also asks the helper what earlier runs of the same command left on
disk. The job writes over that, so it only claims the rest of the estimate, and
at least a quarter of it if that output isn't on a claim of its owner's.
`dibs claim` has no command to look at and claims it all.

While `dibs run` runs, it measures the job. When the job ends, it gives back
everything except what its output really takes of the kinds in `keep`, until you
release the claim. If the job or the machine dies, its share comes back by
itself. A claim that nothing runs on lapses after 15 minutes, and output
nobody used for `forget_after_hours` (24) is cleaned when someone waits for
that room.

Claim a device in the same command as an amount, or from inside the job, or run the
job inside `dibs run <device>`, and what the device takes (a simulator's memory, say)
is part of that amount. So estimate for both together.

The helper is a program you write; it knows the machine, `dibs` doesn't. It
gets the claim as JSON on stdin and answers in JSON:

| call | answer |
|---|---|
| `free` | `{"mem": 19.3, "disk": 27.0}`: free right now (optional `"total": {"mem": 48, "disk": 460}` for capacity gauges in the UI) |
| `env` | environment variables for the job |
| `have` | optional: `{"have": {"disk": 11.3}, "had": ["/…/build"]}`, the old output the command in `argv` (run in `cwd`) will write over. Leave it out and every job claims its whole estimate. `had` comes back in later calls: count it in `used`, never delete it in `clean` |
| `used` | `{"used": {"mem": 9.1, "disk": 3.2}, "outputs": ["/…/build"]}`; count the claim's `devices` (`[{"name", "kind", "id"}]`) in `used`, also when `doing` isn't `"run"` and there is no job, and leave out `other_devices`, which belong to another claim; add `roots` for the folders it works in; `seen`, if you add it, comes back next time. In the last call `final` is true, `ended` says when the job ended and `shared` lists other claims' output |
| `stop` | `{}` after stopping helpers the job left behind |
| `clean` | `{"deleted": ["/…"], "left": [["/…", "why"]]}`; `shared` lists output other claims still use. Put what is in use right now in `later`, like `left`: the claim stays so it can be released again |

If the helper fails, nothing is granted. A pool claim needs `DIBS_OWNER` or
`--owner`, since it outlives the command that made it.

## For AI agents

`skills/dibs/` is a drop-in skill for Claude Code (and reads fine as an
`AGENTS.md` snippet for anything else). It teaches the protocol: claim before
touching hardware, one call per set, wait in line instead of retrying, release
as soon as you stop driving it (even to wait on a human), never force-break
someone else's lock.

```sh
cp -r skills/dibs ~/.claude/skills/
```

## Menu bar (macOS)

See the ledger at a glance: `dibs ✋2 ⏳1` in the top bar (plus stacked
**Memory** and **Storage** bar indicators when a pool is configured),
`dibs ✓` when everything is free, and dedicated **Memory** and **Storage**
bars above the device list in the dropdown — with free space, reserve,
active claims, kept build outputs, and who is waiting on each tucked below
and inside submenus. Under SwiftBar each claimed device and active pool
claim has **Force release…**, and kept build outputs have **Clean output…**
/ **Clean all kept outputs…**, all behind confirm dialogs. Install
[SwiftBar](https://swiftbar.app), then add the plugin:

```sh
open "swiftbar://addplugin?src=https://raw.githubusercontent.com/NeoMarcoPolo/call-dibs/main/contrib/dibs.5s.sh"
```

Start the UI when you want it with `open -a SwiftBar`; quit it from the
dropdown's **Quit** item. (SwiftBar only runs when launched — set it as a
login item if you'd rather have it always there.)

On Windows 10, `pythonw contrib/dibs_taskbar.pyw` puts the same in a few words
left of the clock; click them for everything that is claimed.

## How it works

One JSON file per resource under `~/.dibs/` (override with `DIBS_DIR`). A
claim is an atomic `O_CREAT|O_EXCL` create, so racing claimers get exactly
one winner. Locks are advisory and are held until released — there is no
expiry. A waiting claim keeps a small ticket in `~/.dibs/queue/` and
refreshes it every poll; a ticket is dropped after 15 s without a refresh
(longer with a slower `--poll`), so a waiter that died never blocks the
line. The ledger is per-machine by default; point `DIBS_DIR` at a shared
directory to span machines.

## Contributing

`python3 -m unittest discover tests`. Keep it small.

Releases: bump `version` in `pyproject.toml` and `dibs.py`, then push a
`v*` tag — CI publishes to PyPI via trusted publishing (maintainer approval
required).

## License

[MIT](LICENSE)
