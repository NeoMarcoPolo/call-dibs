#!/bin/bash
# call-dibs — SwiftBar/xbar menu bar plugin.
# Top bar shows held/waiting counts plus stacked Memory & Storage bars when a pool exists,
# or "dibs ✓" when all free.
# Under SwiftBar, Memory & Storage show pill bars with Clean output / Force release actions,
# and each claimed device has a "Force release…" item, all behind confirm dialogs.
# Start the UI with:  open -a SwiftBar      Quit it from the dropdown.
# ".5s" in the filename = refresh every 5 s.
#
# <xbar.title>call-dibs</xbar.title>
# <xbar.version>v0.4.1</xbar.version>
# <xbar.desc>Who has claimed which shared device, memory, or storage (dibs ledger)</xbar.desc>
# <xbar.dependencies>python3,dibs</xbar.dependencies>
#
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>true</swiftbar.hideSwiftBar>

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

alert_err() {
  [ -n "$1" ] || return 0
  osascript - "$1" >/dev/null 2>&1 <<'OSA'
on run argv
  display dialog item 1 of argv with title "dibs" buttons {"OK"} default button "OK" with icon caution
end run
OSA
}

if [ "$1" = force ] && [ -n "$2" ]; then
  # Menu action: break the lock on $2 (a device or a group tag) after a confirm.
  # It releases as the holder the dialog showed, so a lock that changed hands
  # while the dialog was open is left alone.
  holder=$(dibs status "$2" --json | python3 -c 'import json, sys
print(next((r["owner"] for r in json.load(sys.stdin) if r.get("owner")), ""))')
  [ -n "$holder" ] || exit 0
  osascript - "$2" "$(dibs status "$2")" >/dev/null 2>&1 <<'OSA' || exit 0
on run argv
  display dialog "Force-release " & item 1 of argv & "?" & return & return & item 2 of argv with title "dibs" buttons {"Cancel", "Force release"} default button "Cancel" cancel button "Cancel" with icon caution
end run
OSA
  dibs release "$2" --owner="$holder" >/dev/null 2>&1
  exit 0
fi

if [ "$1" = clean-claim ] && [ -n "$2" ]; then
  pool="${2%%:*}"
  cid="${2#*:}"
  info=$(dibs status "$pool" --json | python3 -c 'import json, sys
rows = json.load(sys.stdin)
unit = rows[0].get("unit", "") if rows else ""
c = next((x for r in rows for x in r.get("claims", []) if x.get("id") == sys.argv[1]), None)
if not c or c.get("doing"):
    sys.exit(0)
sz = ", ".join(f"{round(v, 1):g} {unit} {k}".strip() for k, v in c.get("hold", {}).items()) or "0"
owner, outs, note = c["owner"], len(c.get("outputs", [])), c.get("note")
detail = f"{owner} · {sz} · {outs} output folder(s)"
if note:
    detail += f"\n\"{note}\""
print(owner)
print(detail)' "$cid")
  owner=$(printf '%s\n' "$info" | sed -n '1p')
  detail=$(printf '%s\n' "$info" | sed -n '2,$p')
  [ -n "$owner" ] || exit 0
  osascript - "$detail" >/dev/null 2>&1 <<'OSA' || exit 0
on run argv
  display dialog "Clean kept build output?" & return & return & item 1 of argv with title "dibs" buttons {"Cancel", "Clean output"} default button "Cancel" cancel button "Cancel"
end run
OSA
  err=$(dibs release "$2" --owner="$owner" 2>&1 >/dev/null) || alert_err "$err"
  exit 0
fi

if [ "$1" = clean-kept ] && [ -n "$2" ]; then
  summary=$(dibs status "$2" --json | python3 -c 'import json, sys
rows = json.load(sys.stdin)
if not rows:
    sys.exit(0)
unit = rows[0].get("unit", "")
keep = set(rows[0].get("keep") or ())
kept = [c for c in rows[0].get("claims", []) if not c.get("doing") and c.get("outputs")]
if not kept:
    sys.exit(0)
total = sum(v for c in kept for k, v in c.get("hold", {}).items() if not keep or k in keep)
print(f"Clean {len(kept)} kept build output(s) ({round(total, 1):g} {unit}) on {sys.argv[1]}?")
for c in kept:
    sz = sum(v for k, v in c.get("hold", {}).items() if not keep or k in keep)
    owner = c["owner"]
    note = " — " + c["note"][:50] if c.get("note") else ""
    print(f"• {owner}: {round(sz, 1):g} {unit}{note}")' "$2")
  [ -n "$summary" ] || exit 0
  osascript - "$summary" >/dev/null 2>&1 <<'OSA' || exit 0
on run argv
  display dialog item 1 of argv with title "dibs" buttons {"Cancel", "Clean all"} default button "Cancel" cancel button "Cancel"
end run
OSA
  err=$(dibs status "$2" --json | python3 -c 'import json, subprocess, sys
rows = json.load(sys.stdin)
errs = []
for r in rows:
    pool = r["resource"]
    for c in r.get("claims", []):
        if not c.get("doing") and c.get("outputs"):
            cid = c["id"]
            p = subprocess.run(["dibs", "release", f"{pool}:{cid}", "--owner", c["owner"]],
                               capture_output=True, text=True)
            if p.returncode != 0 and p.stderr.strip():
                errs.append(p.stderr.strip())
if errs:
    print("\n".join(errs))' )
  [ -n "$err" ] && alert_err "$err"
  exit 0
fi

if [ "$1" = force-pool ] && [ -n "$2" ]; then
  pool="${2%%:*}"
  cid="${2#*:}"
  detail=$(dibs status "$pool" --json | python3 -c 'import json, sys
rows = json.load(sys.stdin)
unit = rows[0].get("unit", "") if rows else ""
c = next((x for r in rows for x in r.get("claims", []) if x.get("id") == sys.argv[1]), None)
if not c or c.get("doing") == "clean":
    sys.exit(0)
sz = ", ".join(f"{round(v, 1):g} {unit} {k}".strip() for k, v in c.get("hold", {}).items()) or "0"
owner, doing, note = c["owner"], c.get("doing"), c.get("note")
state = f" ({doing})" if doing else ""
out = f"{owner}: {sz}{state}"
if note:
    out += f"\n\"{note}\""
if doing == "run":
    out += "\n\nThis job is still running; force-releasing drops the claim and leaves its output on disk."
print(out)' "$cid")
  [ -n "$detail" ] || exit 0
  osascript - "$2" "$detail" >/dev/null 2>&1 <<'OSA' || exit 0
on run argv
  display dialog "Force-release " & item 1 of argv & "?" & return & return & item 2 of argv with title "dibs" buttons {"Cancel", "Force release"} default button "Cancel" cancel button "Cancel" with icon caution
end run
OSA
  err=$(dibs release "$2" --force 2>&1 >/dev/null) || alert_err "$err"
  exit 0
fi

dibs status --xbar || echo "dibs ⚠ | color=#e05d44"
echo "---"
echo "Quit | bash=/usr/bin/pkill param1=-x param2=SwiftBar terminal=false"
