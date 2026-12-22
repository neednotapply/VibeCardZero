"""vibe.tui — a small curses toolkit for the CardputerZero console (~53x14 chars).

Write an app in one file, no build step:

    from vibe import tui

    def main(ui):
        ui.menu("Hello", [
            tui.Action("Say hi", lambda: ui.message("Hi", "Hello from the Cardputer!")),
            tui.Slider("Level", get=lambda: state["v"], set=lambda v: state.update(v=v)),
            tui.Toggle("Enabled", get=lambda: state["on"], set=lambda v: state.update(on=v)),
        ])

    state = {"v": 5, "on": True}
    tui.run(main)

Keys (the built-in keyboard has no plain arrow keys, so letters work too):
    up      f  k  (Fn+F)        left   z  h  (Fn+Z)       select  Enter / Space
    down    x  j  (Fn+X)        right  c  l  (Fn+C)       back    Esc / q / Backspace
    page    Fn+L / Fn+M         filter lists with /

A list longer than the screen shows ▲ / ▼ beside its first / last row when there is more
above / below, and its position (5/12) at the right of the bottom bar.
"""
import curses
import fcntl
import json
import locale
import os
import re
import select
import signal
import subprocess
import sys
import time

from . import log, theme

os.environ.setdefault("ESCDELAY", "25")

UP, DOWN, LEFT, RIGHT = "up", "down", "left", "right"
ENTER, BACK, TAB, PGUP, PGDN, HOME, END, BKSP = (
    "enter", "back", "tab", "pgup", "pgdn", "home", "end", "backspace")

_NAV = {
    curses.KEY_UP: UP, ord("f"): UP, ord("k"): UP,
    curses.KEY_DOWN: DOWN, ord("x"): DOWN, ord("j"): DOWN,
    curses.KEY_LEFT: LEFT, ord("z"): LEFT, ord("h"): LEFT,
    curses.KEY_RIGHT: RIGHT, ord("c"): RIGHT, ord("l"): RIGHT,
    10: ENTER, 13: ENTER, curses.KEY_ENTER: ENTER, ord(" "): ENTER,
    27: BACK, ord("q"): BACK, curses.KEY_BACKSPACE: BACK, 127: BACK, 8: BACK,
    9: TAB, curses.KEY_PPAGE: PGUP, curses.KEY_NPAGE: PGDN,
    curses.KEY_HOME: HOME, curses.KEY_END: END,
}
_EDIT = {
    curses.KEY_LEFT: LEFT, curses.KEY_RIGHT: RIGHT, curses.KEY_UP: UP, curses.KEY_DOWN: DOWN,
    10: ENTER, 13: ENTER, curses.KEY_ENTER: ENTER, 27: BACK, 9: TAB,
    curses.KEY_BACKSPACE: BKSP, 127: BKSP, 8: BKSP, curses.KEY_DC: "delete",
    curses.KEY_HOME: HOME, curses.KEY_END: END,
}


# ---------------------------------------------------------------------------
# menu items
class Item:
    label = ""

    def value(self):
        return ""

    def activate(self, ui):
        pass

    def step(self, ui, direction):
        pass


def _bad_value(e):
    """A menu value failed (it shows as "?"): note it in the app's log."""
    log.error(e, where="a menu value", ui_context=False, level="WARNING")


def _detail(detail):
    try:
        return (detail() if callable(detail) else detail) or ""
    except Exception as e:
        _bad_value(e)
        return "?"


class Action(Item):
    def __init__(self, label, fn, detail=""):
        self.label, self.fn, self.detail = label, fn, detail

    def value(self):
        return _detail(self.detail)

    def activate(self, ui):
        ui.guard(self.fn)


class Submenu(Item):
    """build(ui) -> list of items, re-evaluated each time the submenu opens."""

    def __init__(self, label, build, title=None, detail=""):
        self.label, self.build, self.title, self.detail = label, build, title or label, detail

    def value(self):
        return _detail(self.detail) or ">"

    def activate(self, ui):
        ui.menu(self.title, lambda: self.build(ui))


class Info(Item):
    def __init__(self, label, get):
        self.label, self.get = label, get

    def value(self):
        try:
            return str(self.get())
        except Exception as e:
            _bad_value(e)
            return f"? {e}"[:24]


class Toggle(Item):
    def __init__(self, label, get, set, on="on", off="off"):
        self.label, self.get, self.set, self.on, self.off = label, get, set, on, off

    def value(self):
        try:
            return self.on if self.get() else self.off
        except Exception as e:
            _bad_value(e)
            return "?"

    def activate(self, ui):
        ui.guard(lambda: self.set(not self.get()))

    def step(self, ui, direction):
        ui.guard(lambda: self.set(direction > 0))


class Choice(Item):
    """options: list of values or (value, text) pairs."""

    def __init__(self, label, options, get, set):
        self.label, self.get, self.set = label, get, set
        self.options = [o if isinstance(o, tuple) else (o, str(o)) for o in options]

    def _index(self):
        try:
            cur = self.get()
        except Exception:
            return 0
        for i, (v, _) in enumerate(self.options):
            if v == cur:
                return i
        return 0

    def value(self):
        try:
            cur = self.get()
        except Exception as e:
            _bad_value(e)
            return "?"
        return dict(self.options).get(cur, str(cur))

    def activate(self, ui):
        picked = ui.choose(self.label, [t for _, t in self.options], self._index())
        if picked is not None:
            ui.guard(lambda: self.set(self.options[picked][0]))

    def step(self, ui, direction):
        i = (self._index() + direction) % len(self.options)
        ui.guard(lambda: self.set(self.options[i][0]))


class Slider(Item):
    def __init__(self, label, get, set, lo=0, hi=100, step=5, unit="%"):
        self.label, self.get, self.set = label, get, set
        self.lo, self.hi, self.stepsize, self.unit = lo, hi, step, unit

    def value(self):
        try:
            v = self.get()
        except Exception as e:
            _bad_value(e)
            return "?"
        width = 10
        filled = round((v - self.lo) / max(1, self.hi - self.lo) * width)
        return "[" + "#" * filled + "-" * (width - filled) + f"] {v}{self.unit}"

    def step(self, ui, direction):
        ui.guard(lambda: self.set(max(self.lo, min(self.hi, self.get() + direction * self.stepsize))))

    def activate(self, ui):
        cur = ui.guard(self.get)
        txt = ui.input(self.label, f"{self.lo}-{self.hi}", "" if cur is None else str(cur))
        if txt and txt.strip().lstrip("-").isdigit():
            ui.guard(lambda: self.set(max(self.lo, min(self.hi, int(txt)))))


# ---------------------------------------------------------------------------
class UI:
    def __init__(self, scr, headless=False):
        self.scr = scr
        self.headless = headless
        utf8 = (locale.getpreferredencoding(False) or "").lower().replace("-", "") == "utf8"
        self._more_up, self._more_down = ("▲", "▼") if utf8 or headless else ("^", "v")
        self._garbled = True     # repaint everything on the first frame
        self._invalid = False    # set by invalidate(): the open menu re-reads every value
        self._handover = not headless    # at the first key wait: from the boot banner (vibe.splash)
        log.set_screen(self.screen_text)   # errors in the app's log show what was on screen
        scr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if headless:   # no terminal: tag cells with the pair numbers below so previews can show them
            self.color = True
            self.BAR, self.SEL, self.VAL = 1 << 8, 2 << 8, 3 << 8
            self.WARN, self.GOOD, self.TEXT = (4 << 8) | curses.A_BOLD, 5 << 8, 0
            self.theme = theme.load()
            return
        self.color = curses.has_colors()
        self._mode = "mono"
        if self.color:
            curses.start_color()
            if os.environ.get("TERM", "").startswith("linux") and sys.stdout.isatty():
                self._mode = "console"     # reprogram the console palette: exact colours
            elif curses.COLORS >= 256:
                self._mode = "256"
            else:
                self._mode = "basic"
                try:
                    curses.use_default_colors()
                except curses.error:
                    pass
        self.apply_theme()

    def apply_theme(self, spec=None):
        """Colour the UI with a theme (a vibe.theme spec or preset name; default: the device's
        theme). It shows at the next refresh, including what is already on screen."""
        global _palette_set
        self.theme = theme.resolve(spec) if spec is not None else theme.load()
        self._garbled = True
        if self.headless:
            return
        if self._mode == "mono":
            self.BAR = self.SEL = curses.A_REVERSE
            self.VAL = self.GOOD = self.TEXT = curses.A_NORMAL
            self.WARN = curses.A_BOLD
            return
        t = self.theme
        if self._mode == "console":
            slots, idx = theme.console_slots(t)
            _write_tty(theme.console_palette(slots))
            _palette_set = True
        else:
            table = theme.XTERM256 if self._mode == "256" else theme.BASIC8
            idx = {role: theme.nearest(c, table) for role, c in t.items()}
            if self._mode == "basic":
                idx["bg"] = -1     # keep the terminal's own background
        for n, fg, bg in ((1, "bar_text", "bar"), (2, "highlight_text", "highlight"),
                          (3, "accent", "bg"), (4, "warn", "bg"), (5, "good", "bg"), (6, "text", "bg")):
            f, b = idx[fg], idx[bg]
            if f == b:     # the nearest colours collided: fall back to black or white letters
                f = 0 if theme.luminance(t[bg]) > 0.2 else 7
            curses.init_pair(n, f, b)
        self.BAR = curses.color_pair(1)
        self.SEL = curses.color_pair(2)
        self.VAL = curses.color_pair(3)
        self.WARN = curses.color_pair(4) | curses.A_BOLD
        self.GOOD = curses.color_pair(5)
        self.TEXT = curses.color_pair(6)
        self.scr.bkgd(" ", self.TEXT)     # blank cells take the theme background

    def invalidate(self):
        """Make the open menu re-read all its values, e.g. after a left/right step that changed
        other rows too (Enter already does this)."""
        self._invalid = True

    def repaint(self):
        """Repaint the whole screen at the next frame, its edges included. Call this after
        drawing straight on the framebuffer (a fullscreen game, video or picture): curses only
        redraws character cells, so the strips at the screen's right and bottom edges, which the
        text grid doesn't reach, would keep the last picture. Apps that draw their own screens
        (without menus or dialogs) get it at once; the next refresh redraws every cell."""
        self._repaint_edges()
        self.scr.clear()

    def _repaint_edges(self):
        if not self.headless and self._mode == "console":
            _repaint_console()

    # basic drawing ---------------------------------------------------------
    @property
    def size(self):
        return self.scr.getmaxyx()

    def put(self, y, x, text, attr=0):
        """Draw text clipped to the screen. Text without a colour gets the theme's text colour."""
        h, w = self.size
        if not attr & curses.A_COLOR:
            attr |= self.TEXT
        if 0 <= y < h and x < w:
            try:
                self.scr.addnstr(y, max(0, x), text, max(0, w - max(0, x)), attr)
            except curses.error:
                pass   # writing the bottom-right cell raises; harmless

    def bar(self, y, left, right=""):
        h, w = self.size
        self.put(y, 0, " " * w, self.BAR)
        self.put(y, 0, left[: max(0, w - len(right) - 1)], self.BAR | curses.A_BOLD)
        if right:
            self.put(y, w - len(right), right, self.BAR)

    def _net_label(self, snap):
        """'wifi', 'eth', ... ('wifi?' when there is no internet), or 'offline'. Cached for 1 s."""
        now = time.monotonic()
        cached = getattr(self, "_net_cache", None)
        if cached and now - cached[0] < 1.0:
            return cached[1]
        from . import status
        net = status.network(snap)
        if net is None:
            label = "offline"
        else:
            label = net["kind"] + ("?" if net["internet"] is False else "")
        self._net_cache = (now, label)
        return label

    def status_text(self):
        parts = []
        snap = {}
        try:
            from . import status
            snap = status.read() or {}
        except Exception:
            pass
        try:
            parts.append(self._net_label(snap))
        except Exception:
            pass
        try:
            bat = snap.get("battery") or {}
            if bat:
                mark = "+" if bat.get("status") in ("charging", "full") else ""
                parts.append(f"{bat.get('percent', '?')}%{mark}")
        except Exception:
            pass
        parts.append(time.strftime("%H:%M"))
        return " ".join(parts) + " "

    def frame(self, title, hints, full=False, more=""):
        """Start a new screen. full=True also repaints every cell on the next refresh, which
        wipes text that something else (kernel or boot messages, a child command) wrote to the
        tty behind curses' back. Widgets do that on their first draw; plain redraws stay cheap."""
        self.scr.erase()
        if full or self._garbled:
            if self._garbled:
                self._repaint_edges()
            self.scr.redrawwin()
            self._garbled = False
        h, _ = self.size
        self.bar(0, " " + title, self.status_text())
        self.bar(h - 1, " " + hints, more + " " if more else "")

    def scroll_marks(self, top, rows, total, sel_row=None):
        """For a list that doesn't fit: ▲ beside the first row when there is more above, ▼ beside
        the last when there is more below (call after drawing the rows). sel_row: the screen row
        drawn highlighted, so its mark keeps the highlight."""
        if total <= rows:
            return
        h, w = self.size
        for y, show, mark in ((1, top > 0, self._more_up),
                              (rows, top + rows < total, self._more_down)):
            attr = self.SEL if y == sel_row else self.VAL
            self.put(y, w - 1, mark if show else " ", attr | curses.A_BOLD)

    def key(self, timeout_ms=None, edit=False):
        if self._handover:   # the first screen is drawn: take over from the boot banner
            self._handover = False
            from . import splash
            if splash.covering():
                self.scr.refresh()      # onto tty1 while the banner is still in front
                splash.handover()
        log.check_size()     # cheap; keeps a runaway log in bounds
        self.scr.timeout(-1 if timeout_ms is None else timeout_ms)
        try:
            ch = self.scr.get_wch()
        except curses.error:
            return None
        if isinstance(ch, str):
            code = ord(ch) if len(ch) == 1 else -1
        else:
            code = ch
        if code == curses.KEY_RESIZE:
            return "resize"
        table = _EDIT if edit else _NAV
        if code in table:
            return table[code]
        if code == curses.KEY_PPAGE:
            return PGUP
        if code == curses.KEY_NPAGE:
            return PGDN
        return ch if isinstance(ch, str) else None

    def guard(self, fn):
        """Run fn, showing any error instead of crashing the app (and logging it, see vibe.log)."""
        try:
            return fn()
        except Exception as e:
            log.error(e, where="ui.guard")
            self.message("Error", f"{type(e).__name__}: {e}\n\n(Saved in the app's log.)", warn=True)
            return None

    def screen_text(self):
        """What is on the screen now, as a list of strings (for logs)."""
        if self.headless:
            return ["".join(row).rstrip() for row in self.scr.text]
        h, w = self.scr.getmaxyx()
        enc = locale.getpreferredencoding(False) or "utf-8"
        out = []
        for y in range(h):
            try:
                out.append(self.scr.instr(y, 0, w).decode(enc, "replace").rstrip())
            except curses.error:
                out.append("")
        return out

    # widgets -----------------------------------------------------------------
    def menu(self, title, items, hints="Enter:select  Esc:back", refresh_ms=2000, back=True):
        """items: list of Item, or a callable returning one. Esc/q/Backspace return, unless
        back=False: then only an item (or Ctrl+C) can leave, as on the launcher's main screen.

        Item values (which may run commands or read hardware) are cached: moving the
        selection only redraws. The item list and values are refreshed after Enter, and
        periodically once the keyboard has been quiet for a second (never in response to a
        key). A refresh keeps the old values, marking them due: they are re-read as rows are
        drawn, but within a moment of a key (SETTLE) or while a key is already waiting, a frame
        draws the old value (or "" if there is none yet), so scrolling never waits on a slow
        value; they are fetched once keys settle. The idle refresh backs off on pages with
        slow values so they never eat the keyboard."""
        QUIET = 1.0     # seconds without a key before the idle refresh may run
        SETTLE = 0.25   # seconds after a key before due values are fetched (so scrolling never
        #                 waits on a slow one); the item just stepped with Left/Right goes first
        sel, top, stepped = 0, 0, None
        current = []
        cache = {}      # row index -> [label, value, due]; counts only while the label matches
        stale, full, idle_refresh = True, True, False
        next_refresh, cost, last_key = 0.0, 0.0, -1e9
        log.step(f"menu {title}")
        while True:
            if self._invalid:
                stale, full, self._invalid = True, True, False
            if stale or idle_refresh:
                t0 = time.monotonic()
                try:
                    current = items() if callable(items) else items
                except Exception as e:
                    log.error(e, where=f"building menu {title!r}")
                    self.message("Error", f"{type(e).__name__}: {e}\n\n(Saved in the app's log.)",
                                 warn=True)
                    return
                if not current:
                    current = [Info("(nothing here)", lambda: "")]
                for ent in cache.values():
                    ent[2] = True      # keep the old value to draw, but fetch a fresh one
                stale = idle_refresh = False
                cost = time.monotonic() - t0
                refreshed = True
            else:
                refreshed = False
            sel = max(0, min(sel, len(current) - 1))
            h, w = self.size
            rows = h - 2
            if sel < top:
                top = sel
            elif sel >= top + rows:
                top = sel - rows + 1
            more = f"{sel + 1}/{len(current)}" if len(current) > rows else ""
            self.frame(title, hints, full=full, more=more)
            full = False
            waiting = False     # a key is waiting: asked before each fetch (a select is cheap)
            settling = not self.headless and time.monotonic() - last_key < SETTLE
            skipped = fetched = False
            for i, item in enumerate(current[top: top + rows]):
                idx = top + i
                y = 1 + i
                label = item.label
                ent = cache.get(idx)
                if ent is not None and ent[0] != label:
                    ent = None
                if ent is None or ent[2]:
                    waiting = waiting or (not self.headless and self._input_waiting())
                    if waiting or (settling and idx != stepped):
                        skipped = True
                        val = ent[1] if ent else ""
                    else:
                        t0 = time.monotonic()
                        try:
                            val = item.value() or ""
                        except Exception as e:
                            _bad_value(e)
                            val = "?"
                        cost += time.monotonic() - t0
                        cache[idx] = [label, val, False]
                        fetched = True
                else:
                    val = ent[1]
                room = max(0, w - len(label) - 3)
                val = val[-room:] if len(val) > room else val
                if idx == sel:
                    self.put(y, 0, " " * w, self.SEL)
                    self.put(y, 1, label, self.SEL | curses.A_BOLD)
                    self.put(y, w - len(val) - 1, val, self.SEL)
                else:
                    self.put(y, 1, label)
                    self.put(y, w - len(val) - 1, val, self.VAL)
            self.scroll_marks(top, rows, len(current), sel_row=1 + sel - top)
            self.scr.refresh()
            now = time.monotonic()
            if refreshed:   # wait at least 4x what the values cost to fetch
                next_refresh = now + max(refresh_ms / 1000, 4 * cost)
            elif fetched:   # values fetched late (after skips) count towards the back-off too
                next_refresh = max(next_refresh, now + max(refresh_ms / 1000, 4 * cost))

            stepped = None
            wake = max(next_refresh, last_key + QUIET)
            # values left for later: come back once keys have settled
            timeout = (max(50, int((last_key + SETTLE - now) * 1000)) if skipped
                       else max(50, int((wake - now) * 1000)))
            k = self.key(timeout)
            if k is None:
                if time.monotonic() >= wake:
                    idle_refresh = full = True   # quiet and due: refresh, wipe stray console text
                continue
            if k == "resize":
                full = True
                continue
            last_key = time.monotonic()
            item = current[sel]
            if k in (LEFT, RIGHT):
                stepped = sel               # shown at once, not after SETTLE
                if sel in cache:
                    cache[sel][2] = True    # only the stepped item changed: re-read it
            elif k == ENTER:
                stale = True                # an action may change anything
            if k == UP:
                sel = (sel - 1) % len(current)
            elif k == DOWN or k == TAB:
                sel = (sel + 1) % len(current)
            elif k == PGUP:
                sel = max(0, sel - rows)
            elif k == PGDN:
                sel = min(len(current) - 1, sel + rows)
            elif k == HOME:
                sel = 0
            elif k == END:
                sel = len(current) - 1
            elif k == LEFT:
                item.step(self, -1)
            elif k == RIGHT:
                item.step(self, +1)
            elif k == ENTER:
                log.step(f"select {item.label}")
                item.activate(self)
                last_key = time.monotonic() - SETTLE    # show what the action changed at once
            elif k == BACK:
                if back:
                    return

    def _input_waiting(self):
        """True if a key is already waiting on the terminal (menus then put off slow work)."""
        try:
            return bool(select.select([0], [], [], 0)[0])
        except (OSError, ValueError):
            return False

    def wrap(self, text, width):
        out = []
        for para in str(text).split("\n"):
            line = ""
            for word in para.split(" "):
                while len(word) > width:
                    if line:
                        out.append(line)
                        line = ""
                    out.append(word[:width])
                    word = word[width:]
                if len(line) + len(word) + (1 if line else 0) > width:
                    out.append(line)
                    line = word
                else:
                    line = f"{line} {word}" if line else word
            out.append(line)
        return out

    def pager(self, title, text, hints="up/down:scroll  Esc:back", end=False):
        """Scrollable text. end=True opens at the bottom (for logs: newest last)."""
        log.step(f"pager {title}")
        top, full = (1 << 30 if end else 0), True
        while True:
            h, w = self.size
            lines = self.wrap(text, w - 2) if isinstance(text, str) else list(text)
            rows = h - 2
            top = max(0, min(top, max(0, len(lines) - rows)))
            more = (f"{top + 1}-{min(top + rows, len(lines))}/{len(lines)}"
                    if len(lines) > rows else "")
            self.frame(title, hints, full=full, more=more)
            full = False
            for i, line in enumerate(lines[top: top + rows]):
                self.put(1 + i, 1, line)
            self.scroll_marks(top, rows, len(lines))
            self.scr.refresh()
            k = self.key()
            if k == UP:
                top -= 1
            elif k == DOWN:
                top += 1
            elif k == PGUP:
                top -= rows
            elif k in (PGDN, ENTER):
                if k == ENTER and top + rows >= len(lines):
                    return
                top += rows
            elif k == BACK:
                return

    def message(self, title, text, warn=False):
        if warn:      # an error shown to the user: log it (with the exception, if handling one)
            log.warning(title, text)
        log.step(f"message {title}")
        h, w = self.size
        lines = self.wrap(text, w - 2)
        if len(lines) > h - 3:
            return self.pager(title, text)
        self.frame(title, "Enter/Esc: OK", full=True)
        for i, line in enumerate(lines):
            self.put(1 + i, 1, line, self.WARN if warn else 0)
        self.scr.refresh()
        while self.key() not in (ENTER, BACK):
            pass

    def confirm(self, title, text, default=False):
        log.step(f"confirm {title}")
        choice, full = (0 if default else 1), True
        while True:
            h, w = self.size
            self.frame(title, "z/c:choose  Enter:ok  Esc:cancel", full=full)
            full = False
            for i, line in enumerate(self.wrap(text, w - 2)[: h - 4]):
                self.put(1 + i, 1, line)
            for i, label in enumerate((" Yes ", " No ")):
                self.put(h - 2, 2 + i * 8, label, self.SEL if i == choice else self.VAL)
            self.scr.refresh()
            k = self.key()
            if k in (LEFT, RIGHT, UP, DOWN, TAB):
                choice = 1 - choice
            elif k == ENTER:
                return choice == 0
            elif k == BACK:
                return False
            elif k in ("y", "Y"):
                return True
            elif k in ("n", "N"):
                return False

    def input(self, title, prompt, initial="", password=False, allow_empty=False):
        """Single-line text entry. Returns the string, or None if cancelled."""
        log.step(f"input {title}")      # never what is typed: it may be a password
        buf = list(initial)
        pos, full = len(buf), True
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                h, w = self.size
                self.frame(title, "Enter:ok  Esc:cancel  Sym:symbols", full=full)
                full = False
                for i, line in enumerate(self.wrap(prompt, w - 2)[: h - 5]):
                    self.put(1 + i, 1, line)
                shown = "*" * len(buf) if password else "".join(buf)
                field = w - 4
                start = max(0, pos - field + 1)
                self.put(h - 3, 1, "> " + " " * field, self.VAL)
                self.put(h - 3, 3, shown[start: start + field], self.VAL | curses.A_BOLD)
                self.scr.move(h - 3, 3 + pos - start)
                self.scr.refresh()
                k = self.key(edit=True)
                if k == ENTER:
                    text = "".join(buf)
                    if text or allow_empty:
                        return text
                elif k == BACK:
                    return None
                elif k == BKSP and pos > 0:
                    del buf[pos - 1]
                    pos -= 1
                elif k == "delete" and pos < len(buf):
                    del buf[pos]
                elif k == LEFT:
                    pos = max(0, pos - 1)
                elif k == RIGHT:
                    pos = min(len(buf), pos + 1)
                elif k == HOME:
                    pos = 0
                elif k == END:
                    pos = len(buf)
                elif isinstance(k, str) and len(k) == 1 and k.isprintable():
                    buf.insert(pos, k)
                    pos += 1
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def choose(self, title, options, current=0, hints="Enter:pick  /:filter  Esc:back"):
        """Pick from a list of strings (with / to filter). Returns the index or None."""
        log.step(f"choose {title}")
        flt = ""
        sel, top, full = current, 0, True
        while True:
            view = [i for i, o in enumerate(options) if flt.lower() in o.lower()]
            h, w = self.size
            rows = h - 2
            sel = max(0, min(sel, len(view) - 1)) if view else 0
            if sel < top:
                top = sel
            elif sel >= top + rows:
                top = sel - rows + 1
            more = f"{sel + 1}/{len(view)}" if len(view) > rows else ""
            self.frame(f"{title}  /{flt}" if flt else title, hints, full=full, more=more)
            full = False
            for i, idx in enumerate(view[top: top + rows]):
                attr = self.SEL if top + i == sel else 0
                self.put(1 + i, 0, " " * w if attr else "", attr)
                self.put(1 + i, 1, options[idx][: w - 3], attr)
            self.scroll_marks(top, rows, len(view), sel_row=1 + sel - top)
            self.scr.refresh()
            k = self.key()
            if k == UP:
                sel = max(0, sel - 1)
            elif k == DOWN:
                sel = min(len(view) - 1, sel + 1)
            elif k == PGUP:
                sel = max(0, sel - rows)
            elif k == PGDN:
                sel = min(len(view) - 1, sel + rows)
            elif k == ENTER and view:
                return view[sel]
            elif k == BACK:
                if flt:
                    flt = ""
                else:
                    return None
            elif k == "/":
                got = self.input(title, "Filter (part of the name):", flt, allow_empty=True)
                if got is not None:
                    flt, sel, top = got, 0, 0

    def busy(self, title, text="Working..."):
        self.frame(title, "please wait", full=True)
        self.put(2, 1, text)
        self.scr.refresh()

    def shell(self, cmd, title="", pause=True):
        """Leave curses, run a command on the real terminal, then come back. The command starts
        on a clear screen, and the app's screen comes back blank until its next frame (menus
        and dialogs redraw themselves)."""
        if self.headless:   # preview: run it for real, show its output in the transcript
            r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True)
            out = (r.stdout + r.stderr).strip()
            print(f"[shell] {cmd!r} -> exit {r.returncode}" + (f"\n{out[-800:]}" if out else ""), flush=True)
            return r.returncode
        curses.def_prog_mode()
        curses.endwin()
        # Blank the screen before any palette change, so the LCD never shows our text in the
        # wrong colours (stock slot 1 is red, slot 2 green)
        _clear_terminal()
        _reset_palette()       # the command gets the normal console colours
        if title:
            print(f"\n== {title} ==", flush=True)
        # Ctrl+C reaches both the command and us. Only the command should stop, so sit it out
        # like a shell does: with a handler, not SIG_IGN, so the command starts with the default.
        try:
            old = signal.signal(signal.SIGINT, _sit_out)
        except ValueError:     # not the main thread
            old = None
        log.step(f"run {cmd if isinstance(cmd, str) else ' '.join(map(str, cmd))}"[:200])
        try:
            with log.terminal_stderr():    # the command's errors belong on the screen it uses
                try:
                    code = _run_job(cmd, isinstance(cmd, str))
                except OSError as e:
                    print(e)
                    code = 1
                if pause:
                    input(f"\n[exit {code}] press Enter to return ")
        finally:
            if old is not None:
                signal.signal(signal.SIGINT, old)
        log.info(f"ran {cmd!r}: exit {code}"[:300])
        curses.reset_prog_mode()
        # ncurses resumes on the first update and resets the palette (terminfo oc) as it does,
        # so: resume onto a blank screen, then load our palette. The next frame draws the rest.
        self.scr.erase()
        self.scr.refresh()
        self.apply_theme()     # the command may also have changed the theme
        self._garbled = True   # the command drew on the tty: repaint it all
        return code


def run(main):
    """Run main(ui) inside curses, or headless when VIBE_KEYS is set (see vibe-preview).
    The app's log (vibe.log) starts here, if `vibe` hasn't started it already."""
    if os.environ.get("VIBE_KEYS") is not None:
        return _run_headless(main)
    log.start()
    locale.setlocale(locale.LC_ALL, "")

    def inside(scr):
        ui = UI(scr)
        try:
            return main(ui)
        except Exception as e:     # log it while its screen is still up; it then ends the app
            log.crashed(e)
            raise

    try:
        return curses.wrapper(inside)
    finally:
        _clear_terminal()      # clear first: a palette reset over the last frame would flash it
        _reset_palette()


_palette_set = False     # the console palette holds a theme and must be reset on the way out


def _sit_out(signum, frame):
    """SIGINT handler while ui.shell runs a command: the command handles Ctrl+C, not us."""


def _run_job(cmd, shell):
    """Run cmd as the terminal's foreground job, in its own process group, and return its exit
    code (negative: the signal that ended it). Ctrl+C and Ctrl+Z then reach the command and not
    us. One app at a time: a command that stops (Ctrl+Z) is continued at once, since there is
    nothing to switch to and a parked app would only hold memory (vibe.home)."""
    import threading
    try:
        fd = sys.stdin.fileno()
        in_front = (os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp()
                    and threading.current_thread() is threading.main_thread())  # signal.signal
    except (OSError, ValueError):
        in_front = False
    if not in_front:
        return subprocess.call(cmd, shell=shell)
    p = subprocess.Popen(cmd, shell=shell, process_group=0)
    # Ignore SIGTTOU only now, after the fork: the command must start with the default.
    old = signal.signal(signal.SIGTTOU, signal.SIG_IGN)   # handing the terminal back and forth
    try:
        _give_terminal(fd, p.pid)
        while True:
            try:
                _, status = os.waitpid(p.pid, os.WUNTRACED)
            except ChildProcessError:          # already collected
                p.returncode = p.returncode if p.returncode is not None else 0
                break
            if os.WIFSTOPPED(status):          # Ctrl+Z (or a read before it had the terminal)
                _give_terminal(fd, p.pid)
                os.killpg(p.pid, signal.SIGCONT)
                continue
            p.returncode = os.waitstatus_to_exitcode(status)
            break
    except BaseException:                      # as subprocess.call does: don't leave it running
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        raise
    finally:
        _give_terminal(fd, os.getpgrp())
        signal.signal(signal.SIGTTOU, old)
    return p.returncode


def _give_terminal(fd, pgid):
    try:
        os.tcsetpgrp(fd, pgid)
    except OSError:
        pass


def _write_tty(text):
    try:
        os.write(sys.stdout.fileno(), text.encode())
    except OSError:
        pass


def _reset_palette():
    global _palette_set
    if _palette_set:
        _write_tty(theme.CONSOLE_RESET)
        _palette_set = False


KDSETMODE, KD_TEXT, KD_GRAPHICS = 0x4B3A, 0, 1


def _repaint_console():
    """Have the Linux console repaint itself completely, edges included. Its text grid doesn't
    cover the whole screen (53x14 cells of the 6x12 font are 318x168 of the LCD's 320x170
    pixels), and curses only redraws cells, so a fullscreen app that drew straight on the
    framebuffer (pinball, an emulator) left a thin frame of its last picture at the right and
    bottom. Leaving graphics mode makes the kernel redraw the console and clear those strips in
    the background colour, as it does when a graphical session ends. It also puts the console
    back in text mode if an app left it in graphics mode. Nothing happens on other terminals,
    or where this isn't the controlling terminal (the ioctls are refused)."""
    try:
        fd = sys.stdout.fileno()
        fcntl.ioctl(fd, KDSETMODE, KD_GRAPHICS)
    except (OSError, ValueError):
        return
    try:
        fcntl.ioctl(fd, KDSETMODE, KD_TEXT)
    except OSError:
        pass


def _clear_terminal():
    """Leave a clean screen. The Linux console has no alternate screen, so without this the
    last frame stays up under the shell prompt. A traceback, if any, prints after this."""
    if not sys.stdout.isatty():
        return
    try:
        seq = curses.tigetstr("clear") or b"\033[H\033[2J"
    except curses.error:    # terminfo never loaded (curses failed to start)
        seq = b"\033[H\033[2J"
    sys.stdout.buffer.write(seq)
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# headless mode: lets a person or a coding agent see an app's screens as text, no LCD needed.
#   VIBE_KEYS="x x enter wait esc"  VIBE_SIZE=53x14  python3 app.py
# The app runs for real (its actions really happen); only the screen and keyboard are fake.

NAMED_KEYS = {
    "enter": "\n", "esc": "\x1b", "space": " ", "tab": "\t",
    "up": curses.KEY_UP, "down": curses.KEY_DOWN, "left": curses.KEY_LEFT, "right": curses.KEY_RIGHT,
    "bksp": curses.KEY_BACKSPACE, "del": curses.KEY_DC, "pgup": curses.KEY_PPAGE,
    "pgdn": curses.KEY_NPAGE, "home": curses.KEY_HOME, "end": curses.KEY_END,
}
WAIT = "wait"    # no key for a while (wait = 1 s, wait:3 = 3 s): time passes; wait:3 refreshes menus


class _KeysUsedUp(BaseException):
    """Ends a preview. Not an Exception, so ui.guard() doesn't show it as an app error."""


def parse_keys(spec):
    """'x x enter text:hi wait:2' -> keys. Named keys as above, wait[:seconds] pauses,
    text:... types literally, anything else types its characters ("xx" = two presses of x)."""
    keys = []
    for tok in spec.split():
        if tok.startswith("text:"):
            keys += [(c, tok) for c in tok[5:]]
        elif tok.lower() in NAMED_KEYS:
            keys.append((NAMED_KEYS[tok.lower()], tok))
        elif re.fullmatch(r"wait(:\d+(\.\d+)?)?", tok.lower()):
            keys.append(((WAIT, float(tok.split(":")[1]) if ":" in tok else 1.0), tok))
        else:
            keys += [(c, c) for c in tok]
    return keys


class _HeadlessScreen:
    """Stands in for the curses screen: draws into a text grid and prints it whenever the
    app waits for a key, then feeds it the next scripted key."""
    MARKS = {2: ">", 4: "!"}     # gutter: selected row, warning text

    def __init__(self, keys, rows, cols):
        self.rows, self.cols, self.keys = rows, cols, list(keys)
        self.label, self.shown, self.count = "start", None, 0
        self.erase()

    def keypad(self, flag):
        pass

    def getmaxyx(self):
        return self.rows, self.cols

    def erase(self):
        self.text = [[" "] * self.cols for _ in range(self.rows)]
        self.pairs = [[0] * self.cols for _ in range(self.rows)]

    clear = erase

    def redrawwin(self):
        pass

    def refresh(self):
        pass

    def timeout(self, ms):
        pass

    def move(self, y, x):
        pass

    def addnstr(self, y, x, text, n, attr=0):
        if not 0 <= y < self.rows:
            return
        for i, ch in enumerate(str(text)[:n]):
            if 0 <= x + i < self.cols:
                self.text[y][x + i] = ch
                self.pairs[y][x + i] = (attr & 0xFF00) >> 8

    def addstr(self, y, x, text, attr=0):
        self.addnstr(y, x, text, len(str(text)), attr)

    def snapshot(self, note=""):
        rows = [next((m for p, m in self.MARKS.items() if p in self.pairs[y]), " ")
                + "|" + "".join(r) + "|" for y, r in enumerate(self.text)]
        if rows == self.shown:
            print(f"--- no change after {self.label!r}{note} ---", flush=True)
            return
        self.shown, self.count = rows, self.count + 1
        edge = " +" + "-" * self.cols + "+"
        print("\n".join([f"--- screen {self.count} after {self.label!r}{note} ---", edge, *rows, edge]),
              flush=True)

    def get_wch(self):
        self.snapshot()
        if not self.keys:
            raise _KeysUsedUp
        key, self.label = self.keys.pop(0)
        if isinstance(key, tuple):       # (WAIT, seconds)
            time.sleep(key[1])
            raise curses.error("no input (wait)")
        return key


def _run_headless(main):
    cols, rows = (int(v) for v in os.environ.get("VIBE_SIZE", "53x14").lower().split("x"))
    scr = _HeadlessScreen(parse_keys(os.environ["VIBE_KEYS"]), rows, cols)
    try:
        result = main(UI(scr, headless=True))
    except _KeysUsedUp:
        print("--- all keys used; the app was still waiting for input (stopped) ---", flush=True)
        return None
    scr.snapshot(" (app returned)")
    if scr.keys:
        print(f"--- app returned with {len(scr.keys)} key(s) unused ---", flush=True)
    return result


def sh(cmd, check=False, timeout=None):
    """Run a command, return stdout (stripped). Raises on failure if check=True."""
    r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True,
                       timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"exit {r.returncode}")
    return r.stdout.strip()
