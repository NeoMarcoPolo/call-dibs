"""call-dibs in the Windows 10 taskbar: the counterpart of dibs.5s.sh on the Mac.

    pythonw contrib/dibs_taskbar.pyw          start it (a second start does nothing)
    python  contrib/dibs_taskbar.pyw --text   print what it would show, and end

A few words left of the clock: who has the GPU, what for and since when, and who waits; how busy the processor is and with
what; and, if the taskbar is high enough, what else is in use. Click them for everything that is claimed, the line, and
"Force release", which asks first.

Standard library only. It reads the ledger's files itself, so looking costs no `dibs` process, and Windows wakes it when a
claim comes or goes. It is a window of its own over the taskbar, not inside it: put inside, a program that is slow to answer
makes the whole taskbar hang. While something fills the screen (a game, a film) it is gone.
"""
import ctypes
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import winreg
from ctypes import wintypes as w
from datetime import datetime, timezone
from pathlib import Path

LEDGER = Path(os.environ.get("DIBS_DIR", Path.home() / ".dibs"))
QUEUE = LEDGER / "queue"
STALE = 15  # as in dibs.py: a waiter without a heartbeat for this long is gone
TICK, SETTLE = 5, 1  # seconds between looks at the processor; from a change in the ledger to reading it
KINDS = {"android": "phone", "ego": "browser"}  # what a resource is, by the start of its name
PROGRAMS = {"MsMpEng": "Defender", "chrome-headless-shell": "headless Chrome", "Memory Compression": "memory compression"}
NAME, TITLE = "DibsTaskbar", "dibs"


# --- the ledger ---------------------------------------------------------------

def read(path):
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # just released, or half written: the next look has it
        return None
    return got if isinstance(got, dict) else None


def look():
    """(what is claimed, who waits, what there is)"""
    known, held, line = read(LEDGER / "resources.json") or {}, [], []
    for p in sorted(LEDGER.glob("*.lock.json")):
        rec = read(p)
        if rec and rec.get("owner"):
            held.append({**rec, "resource": p.name[:-len(".lock.json")]})
    for p in QUEUE.glob("*.json"):
        try:
            quiet = time.time() - p.stat().st_mtime
        except OSError:
            continue
        t = read(p)
        if t and isinstance(t.get("resources"), list) and quiet <= max(STALE, 3 * (t.get("poll") or 0)):
            line.append(t)
    return held, sorted(line, key=lambda t: t.get("t") or 0), known


def age(since):
    try:
        then = datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return "?"
    m = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
    return "just now" if m < 1 else f"{m} min" if m < 90 else f"{m // 60} h" if m < 2880 else f"{m // 1440} days"


def short(text, most):
    text = " ".join(str(text).split())
    return text if len(text) <= most else text[:most - 1].rstrip() + "…"


def why(rec):
    return rec.get("note") or rec.get("owner") or "?"


def kind(resource):
    return KINDS.get(resource.partition("-")[0])


def called(resource, known):
    """phone R5CR10BYVEY, browser youseetales, and anything else by its name."""
    if not kind(resource):
        return "the GPU" if resource == "gpu" else resource
    said = known.get(resource)
    return f"{kind(resource)} {said.split(': ', 1)[1] if isinstance(said, str) and ': ' in said else resource.split('-', 1)[1]}"


def count(held):
    """7 phones, 3 browsers, bench: what is claimed besides the GPU."""
    many, rest = {}, []
    for r in held:
        if kind(r["resource"]):
            many[kind(r["resource"])] = many.get(kind(r["resource"]), 0) + 1
        elif r["resource"] != "gpu":
            rest.append(r["resource"])
    return ", ".join([f"{n} {what}{'s' if n > 1 else ''}" for what, n in many.items()] + rest)


def words(held, line, known, cpu, top):
    """The lines in the taskbar, each [(text, "dim" | "plain" | "loud")]."""
    out = []
    if "gpu" in known:
        gpu = next((r for r in held if r["resource"] == "gpu"), None)
        ahead = [t for t in line if "gpu" in t["resources"]]
        out.append([("GPU  ", "dim"), (short(why(gpu), 46) if gpu else "free", "plain")]
                   + ([(f"  {age(gpu.get('since'))}", "dim")] if gpu else [])
                   + ([(f"  next: {short(why(ahead[0]), 24)}" + (f" +{len(ahead) - 1}" if len(ahead) > 1 else ""), "loud")] if ahead else []))
    out.append([("CPU  ", "dim"), (f"{cpu:.0f}%", "loud" if cpu >= 90 else "plain"), ("  " + ", ".join(f"{n} {p:.0f}%" for n, p in top), "dim")])
    others = [t for t in line if "gpu" not in t["resources"]]
    out.append([("In use  ", "dim"), (short(count(held), 50) or "nothing else", "plain")]
               + ([(f"  {len(others)} waiting", "loud")] if others else []))
    return out


def menu(held, line, known, cpu, top):
    """[(text, None or [(text, lock or None)])]; "-" is a line across."""
    out = [("".join(t for t, _ in one), None) for one in words(held, line, known, cpu, top)] + [("-", None)]
    for r in sorted(held, key=lambda r: (r["resource"] != "gpu", kind(r["resource"]) or "", r["resource"])):
        out.append((f"{short(why(r), 48)} — {short(called(r['resource'], known), 34)}, {age(r.get('since'))}",
                    [(short(f"held by {r['owner']}", 90), None), (r["resource"], None), ("-", None), ("Force release…", r)]))
    if not held:
        out.append(("nobody has anything", None))
    if line:
        out += [("-", None), ("Waiting, first in line on top", None)]
        out += [(f"{short(why(t), 48)} — {short(', '.join(called(str(r), known) for r in t['resources']), 50)}, {age(t.get('since'))}", None)
                for t in line]
    return out


def force(rec, known, hwnd):
    """Break one lock after a question. If it was given back or claimed again while the question was open, it is left alone."""
    ask = (f"Take {called(rec['resource'], known)} away?\n\n{why(rec)}\nheld by {rec['owner']}, {age(rec.get('since'))}\n\n"
           "Whoever holds it is not told, and may still be using it.")
    if u.MessageBoxW(hwnd, ask, TITLE, 0x4 | 0x30 | 0x100 | 0x10000) != 6:  # yes/no, warning, "no" is the default, in front
        return

    def go():  # dibs can take a while to start on a full PC, and meanwhile we must be able to make room for a game
        said = release(rec)
        if said:
            u.MessageBoxW(None, said, TITLE, 0x10 | 0x10000)
    threading.Thread(target=go, daemon=True).start()


def release(rec):
    """What went wrong, or None."""
    now = read(LEDGER / f"{rec['resource']}.lock.json") or {}
    if any(now.get(x) != rec.get(x) for x in ("owner", "since", "note")):  # also when the same owner claimed it again
        return f"{rec['resource']} changed hands while you were asked. Nothing was released."
    dibs = shutil.which("dibs") or str(Path.home() / ".local/bin/dibs.exe")
    try:
        r = subprocess.run([dibs, "release", rec["resource"], f"--owner={rec['owner']}"], capture_output=True, text=True,
                           timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"{rec['resource']} was not released: {e}"
    return None if r.returncode == 0 else (r.stderr or r.stdout).strip() or f"dibs ended with {r.returncode}"


# --- Windows ------------------------------------------------------------------

u, g, s, k, nt = (ctypes.WinDLL(n, use_last_error=True) for n in ("user32", "gdi32", "shell32", "kernel32", "ntdll"))
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
HOOK = ctypes.WINFUNCTYPE(None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG, w.DWORD, w.DWORD)


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", w.UINT), ("proc", WNDPROC), ("cls", ctypes.c_int), ("wnd", ctypes.c_int), ("inst", w.HINSTANCE), ("icon", w.HICON),
                ("cursor", w.HANDLE), ("back", w.HBRUSH), ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]


class APPBAR(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("hwnd", w.HWND), ("message", w.UINT), ("edge", w.UINT), ("rect", w.RECT), ("param", w.LPARAM)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("w", w.LONG), ("h", w.LONG), ("planes", w.WORD), ("bits", w.WORD), ("compression", w.DWORD),
                ("image", w.DWORD), ("x", w.LONG), ("y", w.LONG), ("used", w.DWORD), ("important", w.DWORD), ("colors", w.DWORD * 3)]


class MONITOR(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("all", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


P, INT = ctypes.POINTER, ctypes.c_int
for lib, name, back, *takes in (
        (u, "DefWindowProcW", LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        (u, "RegisterClassW", w.ATOM, P(WNDCLASS)),
        (u, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, INT, INT, INT, INT, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID),
        (u, "FindWindowW", w.HWND, w.LPCWSTR, w.LPCWSTR),
        (u, "FindWindowExW", w.HWND, w.HWND, w.HWND, w.LPCWSTR, w.LPCWSTR),
        (u, "IsWindowVisible", w.BOOL, w.HWND),
        (u, "GetWindowRect", w.BOOL, w.HWND, P(w.RECT)),
        (u, "GetClassNameW", INT, w.HWND, w.LPWSTR, INT),
        (u, "GetForegroundWindow", w.HWND),
        (u, "MonitorFromWindow", w.HMONITOR, w.HWND, w.DWORD),
        (u, "GetMonitorInfoW", w.BOOL, w.HMONITOR, P(MONITOR)),
        (u, "SetWindowPos", w.BOOL, w.HWND, w.HWND, INT, INT, INT, INT, w.UINT),
        (u, "UpdateLayeredWindow", w.BOOL, w.HWND, w.HDC, P(w.POINT), P(w.SIZE), w.HDC, P(w.POINT), w.COLORREF, P(w.DWORD), w.DWORD),
        (u, "SetWinEventHook", w.HANDLE, w.DWORD, w.DWORD, w.HMODULE, HOOK, w.DWORD, w.DWORD, w.DWORD),
        (u, "LoadCursorW", w.HANDLE, w.HINSTANCE, ctypes.c_void_p),
        (u, "DestroyWindow", w.BOOL, w.HWND),
        (u, "SetForegroundWindow", w.BOOL, w.HWND),
        (u, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        (u, "PeekMessageW", w.BOOL, P(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT),
        (u, "DispatchMessageW", LRESULT, P(w.MSG)),
        (u, "MsgWaitForMultipleObjects", w.DWORD, w.DWORD, P(w.HANDLE), w.BOOL, w.DWORD, w.DWORD),
        (u, "MessageBoxW", INT, w.HWND, w.LPCWSTR, w.LPCWSTR, w.UINT),
        (u, "CreatePopupMenu", w.HMENU),
        (u, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR),
        (u, "TrackPopupMenu", INT, w.HMENU, w.UINT, INT, INT, INT, w.HWND, w.LPVOID),
        (u, "DestroyMenu", w.BOOL, w.HMENU),
        (u, "GetDC", w.HDC, w.HWND), (u, "ReleaseDC", INT, w.HWND, w.HDC),
        (g, "CreateCompatibleDC", w.HDC, w.HDC), (g, "DeleteDC", w.BOOL, w.HDC), (g, "GetDeviceCaps", INT, w.HDC, INT),
        (g, "CreateDIBSection", w.HBITMAP, w.HDC, P(BITMAPINFO), w.UINT, P(ctypes.c_void_p), w.HANDLE, w.DWORD),
        (g, "CreateFontW", w.HFONT, INT, INT, INT, INT, INT, *[w.DWORD] * 8, w.LPCWSTR),
        (g, "GetTextExtentPoint32W", w.BOOL, w.HDC, w.LPCWSTR, INT, P(w.SIZE)),
        (g, "TextOutW", w.BOOL, w.HDC, INT, INT, w.LPCWSTR, INT),
        (g, "SelectObject", w.HGDIOBJ, w.HDC, w.HGDIOBJ), (g, "DeleteObject", w.BOOL, w.HGDIOBJ),
        (g, "SetTextColor", w.COLORREF, w.HDC, w.COLORREF), (g, "SetBkMode", INT, w.HDC, INT), (g, "GdiFlush", w.BOOL),
        (s, "SHAppBarMessage", ctypes.c_size_t, w.DWORD, P(APPBAR)),
        (k, "GetModuleHandleW", w.HMODULE, w.LPCWSTR),
        (k, "GetSystemTimes", w.BOOL, *[P(ctypes.c_ulonglong)] * 3),
        (k, "FindFirstChangeNotificationW", w.HANDLE, w.LPCWSTR, w.BOOL, w.DWORD),
        (k, "FindNextChangeNotification", w.BOOL, w.HANDLE),
        (k, "FindCloseChangeNotification", w.BOOL, w.HANDLE),
        (nt, "NtQuerySystemInformation", w.LONG, INT, ctypes.c_void_p, w.ULONG, P(w.ULONG))):
    f = getattr(lib, name)
    f.restype, f.argtypes = back, takes

DESTROY, CLOSE, QUIT, SETTINGS, LEFT, RIGHT, BAR = 0x2, 0x10, 0x12, 0x1A, 0x202, 0x205, 0x8001
TOPMOST = w.HWND(-1)


class Processor:
    """How busy it is and which programs keep it so, since the last look. One question to Windows, a few milliseconds."""

    def __init__(self):
        self.room, self.was = 1 << 20, None
        self.look()

    def programs(self):
        """{(number, when it was born): (name, time on the processor)}"""
        while True:
            buf, need = ctypes.create_string_buffer(self.room), w.ULONG()
            bad = nt.NtQuerySystemInformation(5, buf, self.room, ctypes.byref(need))
            if not bad:
                break
            if bad & 0xFFFFFFFF != 0xC0000004:  # anything but "that is too small"
                return {}
            self.room = need.value + (1 << 18)
        base, at, out, raw = ctypes.addressof(buf), 0, {}, buf.raw
        while True:
            step, = struct.unpack_from("<I", raw, at)
            born, user, kernel, size = struct.unpack_from("<qqqH", raw, at + 32)
            name, = struct.unpack_from("<Q", raw, at + 64)
            pid, = struct.unpack_from("<Q", raw, at + 80)
            if pid:  # 0 is the time nobody wanted
                text = raw[name - base:name - base + size].decode("utf-16-le", "replace") if name else "System"
                out[pid, born] = text.removesuffix(".exe"), user + kernel
            if not step:
                return out
            at += step

    def look(self):
        """(percent, [(program, percent)]), the three busiest that take 3% or more"""
        idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
        k.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))  # (the kernel's time has the idle time in it)
        now, was = (idle.value, kernel.value + user.value, self.programs()), self.was
        self.was = now
        if was is None or now[1] <= was[1]:
            return 0.0, []
        whole, by = now[1] - was[1], {}
        for one, (name, spent) in now[2].items():
            by[name] = by.get(name, 0) + spent - was[2].get(one, (name, 0))[1]
        top = sorted(((PROGRAMS.get(n, short(n, 20)), 100 * v / whole) for n, v in by.items()), key=lambda x: -x[1])[:3]
        return max(0.0, 100 * (1 - (now[0] - was[0]) / whole)), [(n, p) for n, p in top if p >= 3]


def light():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "SystemUsesLightTheme")[0] == 1
    except OSError:
        return False


def draw(lines, high, scale, dark_text, put=None):
    """The words as a picture that lets the taskbar through; `put(dc, width, height)` gets it. As many lines as fit."""
    colors = ({"plain": (0, 0, 0), "dim": (90, 90, 90), "loud": (178, 74, 0)} if dark_text else
              {"plain": (255, 255, 255), "dim": (172, 172, 172), "loud": (255, 176, 84)})
    step = round(17 * scale)
    lines = lines[:max(1, high // step)]
    screen = u.GetDC(None)
    dc, bits = g.CreateCompatibleDC(screen), ctypes.c_void_p()
    font = g.CreateFontW(-round(12 * scale), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, "Segoe UI")  # 4: grey edges, so that they can be see-through
    old, bmp = g.SelectObject(dc, font), None

    def wide(text):
        size = w.SIZE()
        g.GetTextExtentPoint32W(dc, text, len(text), ctypes.byref(size))
        return size.cx

    try:
        placed = []  # (x, x behind it, line, text, look)
        for i, one in enumerate(lines):
            x = 0
            for text, how in one:
                placed.append((x, x + wide(text), i, text, how))
                x += wide(text)
        width, height = max(p[1] for p in placed) + 2, high
        bmp = g.CreateDIBSection(screen, BITMAPINFO(40, width, -height, 1, 32), 0, ctypes.byref(bits), None, 0)
        if not bmp:
            raise ctypes.WinError(ctypes.get_last_error())
        g.SelectObject(dc, bmp)
        g.SetBkMode(dc, 1)
        g.SetTextColor(dc, 0xFFFFFF)
        y0 = (height - step * len(lines)) // 2
        for x, _, i, text, _ in placed:
            g.TextOutW(dc, x, y0 + step * i, text, len(text))
        g.GdiFlush()
        # White on black says how much of each point is letter. That becomes how solid it is, and its color. Where there is no
        # letter it stays a trace (1 of 255), or a click would go through to the taskbar.
        px = (ctypes.c_ubyte * (width * height * 4)).from_address(bits.value)
        cover = bytes(px)[1::4]
        px[3::4] = cover.translate(bytes([1, *range(1, 256)]))
        for ch in range(3):  # blue, green, red
            table = {how: bytes(c[2 - ch] * v // 255 for v in range(256)) for how, c in colors.items()}
            plane = bytearray(width * height)
            for x, x1, i, _, how in placed:
                for y in range(max(0, y0 + step * i), min(height, y0 + step * (i + 1))):
                    plane[y * width + x:y * width + x1] = cover[y * width + x:y * width + x1].translate(table[how])
            px[ch::4] = plane
        seen = bytes(px)
        if put:
            put(dc, width, height)
        return width, height, seen
    finally:
        g.SelectObject(dc, old)
        g.DeleteDC(dc)  # first, or the picture is still in use and stays
        for thing in (bmp, font):
            if thing:
                g.DeleteObject(thing)
        u.ReleaseDC(None, screen)


class Strip:
    def __init__(self):
        self.processor = Processor()
        self.held, self.line, self.known = look()
        time.sleep(0.5)
        self.cpu, self.top = self.processor.look()
        self.shown, self.watch, self.full, self.out = None, {}, False, False
        screen = u.GetDC(None)
        self.scale = g.GetDeviceCaps(screen, 88) / 96
        u.ReleaseDC(None, screen)
        self.proc, self.hook = WNDPROC(self.on), HOOK(lambda *_: self.place())  # kept: Windows calls them as long as we run
        here = k.GetModuleHandleW(None)
        u.RegisterClassW(ctypes.byref(WNDCLASS(proc=self.proc, inst=here, name=NAME, cursor=u.LoadCursorW(None, 32649))))
        self.reborn = u.RegisterWindowMessageW("TaskbarCreated")
        # layered, on top, not in Alt-Tab, never takes the keyboard
        self.hwnd = u.CreateWindowExW(0x80000 | 0x8 | 0x80 | 0x8000000, NAME, TITLE, 0x80000000, 0, 0, 0, 0, None, None, here, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        self.appbar(0)
        u.SetWinEventHook(3, 3, None, self.hook, 0, 0, 2)  # another window came to the front: maybe the taskbar, over us

    def appbar(self, what):
        """0: have the taskbar say when something fills the screen (no room is taken for us). 1: no more."""
        s.SHAppBarMessage(what, ctypes.byref(APPBAR(size=ctypes.sizeof(APPBAR), hwnd=self.hwnd, message=BAR)))

    def on(self, hwnd, message, a, b):
        if message in (LEFT, RIGHT):
            self.open()
        elif message == BAR:
            if a == 2:
                self.full = bool(b)
                self.place()
        elif message in (self.reborn, SETTINGS):
            if message == self.reborn:  # a new taskbar: what the old one last said about a full screen no longer counts
                self.full = False
                self.appbar(0)
            self.shown = None
            self.show()
        elif message == CLOSE:
            u.DestroyWindow(hwnd)
        elif message == DESTROY:
            self.appbar(1)
            u.PostQuitMessage(0)
        else:
            return u.DefWindowProcW(hwnd, message, a, b)
        return 0

    def spot(self):
        """(right edge, top, height) of the room left of the clock, or None: no taskbar, it is hidden or stands upright, or
        something fills the screen."""
        bar, r, c = u.FindWindowW("Shell_TrayWnd", None), w.RECT(), w.RECT()
        if self.full or not bar or not u.IsWindowVisible(bar) or not u.GetWindowRect(bar, ctypes.byref(r)):
            return None
        m = MONITOR(ctypes.sizeof(MONITOR))
        u.GetMonitorInfoW(u.MonitorFromWindow(bar, 1), ctypes.byref(m))
        if r.right - r.left < r.bottom - r.top or min(r.bottom, m.all.bottom) - max(r.top, m.all.top) < (r.bottom - r.top) // 2:
            return None
        front, f, name = u.GetForegroundWindow(), w.RECT(), ctypes.create_unicode_buffer(64)
        if front and u.GetWindowRect(front, ctypes.byref(f)):
            u.GetClassNameW(front, name, 64)
            if (f.left <= m.all.left and f.top <= m.all.top and f.right >= m.all.right and f.bottom >= m.all.bottom
                    and name.value not in ("Progman", "WorkerW")):  # the desktop fills it too
                return None
        clock = u.FindWindowExW(bar, None, "TrayNotifyWnd", None)
        edge = c.left if clock and u.GetWindowRect(clock, ctypes.byref(c)) else r.right
        return edge - round(10 * self.scale), r.top, r.bottom - r.top

    def place(self):
        """Back on top of the taskbar where it is now, or gone."""
        spot = self.spot()
        if spot is None:
            if self.out:
                u.SetWindowPos(self.hwnd, None, 0, 0, 0, 0, 0x80 | 0x1 | 0x2 | 0x4 | 0x10)
                self.out = False
        elif not self.shown or self.shown[1] != spot:
            self.show()
        else:
            u.SetWindowPos(self.hwnd, TOPMOST, 0, 0, 0, 0, 0x40 | 0x1 | 0x2 | 0x10)
            self.out = True

    def show(self):
        """Draw it, unless it would look the same."""
        spot, lines = self.spot(), words(self.held, self.line, self.known, self.cpu, self.top)
        if spot and self.shown != (lines, spot):
            def put(dc, width, height):
                at, size, zero, blend = w.POINT(spot[0] - width, spot[1]), w.SIZE(width, height), w.POINT(0, 0), w.DWORD(0x01FF0000)
                if not u.UpdateLayeredWindow(self.hwnd, None, ctypes.byref(at), ctypes.byref(size), dc, ctypes.byref(zero), 0, ctypes.byref(blend), 2):
                    raise ctypes.WinError(ctypes.get_last_error())
            try:
                draw(lines, spot[2], self.scale, light(), put)
                self.shown = lines, spot
            except OSError:  # the screen is just changing (locked, another monitor): the next look draws it
                self.shown = None
                return
        self.place()

    def open(self):
        self.held, self.line, self.known = look()
        items, top = [], u.CreatePopupMenu()

        def add(to, text, rec=None, sub=None):
            if text == "-":
                u.AppendMenuW(to, 0x800, 0, None)
                return
            text = text.replace("&", "&&")
            if sub:
                u.AppendMenuW(to, 0x10, sub, text)
            elif rec:
                items.append(rec)
                u.AppendMenuW(to, 0, len(items), text)
            else:
                u.AppendMenuW(to, 0x2, 0, text)  # to read only, not grey

        for text, inside in menu(self.held, self.line, self.known, self.cpu, self.top):
            sub = u.CreatePopupMenu() if inside else None
            for t, rec in inside or ():
                add(sub, t, rec)
            add(top, text, sub=sub)
        add(top, "-")
        add(top, "Quit", "quit")
        at = w.POINT()
        u.GetCursorPos(ctypes.byref(at))
        u.SetForegroundWindow(self.hwnd)  # or the menu would stay when you click beside it
        got = u.TrackPopupMenu(top, 0x100 | 0x20, at.x, at.y, 0, self.hwnd, None)  # gives back the number; opens upwards
        u.DestroyMenu(top)
        if got and items[got - 1] == "quit":
            u.PostMessageW(self.hwnd, CLOSE, 0, 0)
        elif got:
            force(items[got - 1], self.known, self.hwnd)

    def listen(self):
        """Have Windows say when a file comes or goes in the ledger or its line. True if a folder is newly watched."""
        new = False
        for folder in (LEDGER, QUEUE):
            if folder not in self.watch and folder.is_dir():
                h = k.FindFirstChangeNotificationW(str(folder), False, 0x1 | 0x2)
                if h and h != ctypes.c_void_p(-1).value:
                    self.watch[folder], new = h, True
        return new

    def run(self):
        message, tick, read_at = w.MSG(), time.monotonic() + TICK, None
        self.listen()
        while True:
            now = time.monotonic()
            if now >= tick:
                tick = now + TICK
                self.cpu, self.top = self.processor.look()
                if self.listen() or self.line:
                    read_at = read_at or now  # a waiter that was killed leaves without a word
            if read_at is not None and now >= read_at:
                read_at, (self.held, self.line, self.known) = None, look()
            self.show()
            hs = list(self.watch.values())
            until = tick if read_at is None else min(tick, read_at)
            got = u.MsgWaitForMultipleObjects(len(hs), (w.HANDLE * len(hs))(*hs), False, max(0, int(1000 * (until - time.monotonic()))) + 1, 0x4FF)
            if got < len(hs):
                if not k.FindNextChangeNotification(hs[got]):  # the folder is gone: watch the new one, once there is one
                    k.FindCloseChangeNotification(hs[got])
                    self.watch = {folder: h for folder, h in self.watch.items() if h != hs[got]}
                read_at = read_at or time.monotonic() + SETTLE
            elif got == 0xFFFFFFFF:  # the wait itself failed: start over with new watches, or this would go round and round
                for h in hs:
                    k.FindCloseChangeNotification(h)
                self.watch = {}
            while u.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                if message.message == QUIT:
                    return
                u.DispatchMessageW(ctypes.byref(message))


def main():
    if "--text" in sys.argv[1:]:
        sys.stdout.reconfigure(encoding="utf-8")
        p = Processor()
        time.sleep(1)
        for text, inside in menu(*look(), *p.look()):
            print("" if text == "-" else text)
            for t, _ in inside or ():
                print("" if t == "-" else f"    {t}")
        return
    u.SetProcessDPIAware()
    if not u.FindWindowW(NAME, None):
        Strip().run()


if __name__ == "__main__":
    main()
