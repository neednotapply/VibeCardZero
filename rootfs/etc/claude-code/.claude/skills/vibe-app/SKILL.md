---
name: vibe-app
description: Create, change, fix or explain a vibe app, a single-file Python curses app for this CardputerZero's 53x14 screen. Use for any request to make or edit an app, tool, game, utility or dashboard on this device, or when an app misbehaves.
---

# Building vibe apps

An app is **one Python file** in `~/.local/share/vibe/apps/`. The file name is the app name
(`stopwatch.py` is `vibe stopwatch`). There is no build step and no registration: save the
file and it is in the launcher. Use only the stdlib and the `vibe` package (`/opt/vibe/lib`).
Apps from before 2026-11-29 import `czero`, the kit's old name: that still works, but write
`vibe` in anything new or edited.
Files starting with `_` are not listed, so use them for helper modules the app imports.

## Workflow

1. If the request is vague, ask one short question; otherwise pick sensible defaults.
2. Write the file from the template below. Keep it small and readable: the next person to edit
   it might be you.
3. `python3 -m py_compile ~/.local/share/vibe/apps/<name>.py`
4. Preview the screens and drive the app with keys:
   `vibe-preview <name> <keys...>`
   Check every screen: nothing cut off at 53 columns, no `?`/`Error` values, Esc/q gets back
   out. Fix and repeat. `wait` (1 s) or `wait:5` lets time pass, so live values update.
   A menu refreshes only once it has been quiet for 1 s and its refresh is due (2 s or
   more apart), so use `wait:3` to see a menu's values refresh.
5. Tell the user in one or two lines what it does and how to open it (`vibe` menu or
   `vibe <name>`), plus any keys to know.

**Fixing a bug:** start with the app's log, `~/.local/share/vibe/logs/<name>.log` (newest run
at the end). Then fix, compile, preview as above.

## Logs: `~/.local/share/vibe/logs/<name>.log`

Every app has one with no code needed: `tui.run` and `vibe` start it. It records each run's
start and end, crashes (even syntax and import errors), errors caught by `ui.guard` or shown with
`ui.message(..., warn=True)` inside an `except` block (with the traceback), menu values that
failed (shown as `?`), the screen at the time, the user's last steps, and stderr of commands the
app runs. Previews (`vibe-preview`) aren't logged; they print everything already.

Add your own lines with the standard `logging` module. Do this for anything that is useful when
a bug report comes in, and in every `except` that handles an error quietly:
```python
import logging
log = logging.getLogger(__name__)
log.info("sent %s to %s", code, device)          # notable events (INFO and up are kept)
try:
    ...
except OSError:
    log.exception("couldn't read %s", path)      # message + traceback, then carry on
```
Never log passwords, tokens or what the user types into password fields.

## Template

```python
#!/usr/bin/python3
"""Stopwatch: start, stop and lap times."""      # first docstring line = menu description
TITLE = "Stopwatch"     # menu label. These constants must be plain literals (read without importing)
# ROOT = True           # only if it really needs root
# HIDDEN = True         # keep out of the menu

import logging
import time
from vibe import tui
from vibe.tui import Action, Info

log = logging.getLogger(__name__)      # lands in ~/.local/share/vibe/logs/stopwatch.log


def main(ui):
    state = {"start": None}

    def toggle():
        state["start"] = None if state["start"] else time.monotonic()
        log.info("started" if state["start"] else "stopped")

    ui.menu("Stopwatch", lambda: [
        Info("Elapsed", lambda: f"{time.monotonic() - state['start']:.1f} s" if state["start"] else "stopped"),
        Action("Start / stop", toggle),
    ], refresh_ms=500)


if __name__ == "__main__":
    tui.run(main)
```

## UI kit: `from vibe import tui`

`tui.run(main)` calls `main(ui)` inside curses, or headless under `vibe-preview`.
`tui.sh(cmd, check=False, timeout=None)` runs a command and returns its stripped stdout.

**Menus:** `ui.menu(title, items, hints="Enter:select  Esc:back", refresh_ms=2000, back=True)`
returns when the user presses Esc/q (`back=False` ignores them, so only an item or Ctrl+C
leaves). `items` is a list, or a callable returning one, which is re-evaluated
after every Enter and on idle refresh. Item values are cached between refreshes, so slow
getters are fine. A left/right step re-reads only that row; call `ui.invalidate()` in its
setter if it changes other rows too. Items aren't numbered, and digits do nothing in a menu.
A list longer than the screen shows ▲/▼ at its edges and its position (5/12) on the bottom
bar; `ui.choose` and `ui.pager` do the same. Drawing your own list? Call
`ui.scroll_marks(top, rows, total)` after its rows, and pass `more="5/12"` to `ui.frame`.

| Item | Use |
|---|---|
| `Action(label, fn, detail="")` | Enter runs `fn()`. `detail` is a str or callable shown on the right. |
| `Submenu(label, build, title=None)` | `build(ui)` returns items for a nested menu. |
| `Info(label, get)` | Read-only value: `get()` returns a str/number. |
| `Toggle(label, get, set, on="on", off="off")` | Enter flips it; z/c set it off/on. |
| `Choice(label, options, get, set)` | `options` are values or `(value, text)` pairs. z/c cycles; Enter opens a picker. |
| `Slider(label, get, set, lo=0, hi=100, step=5, unit="%")` | z/c step; Enter lets you type a number. |

**Dialogs:**
- `ui.message(title, text, warn=False)`
- `ui.confirm(title, text, default=False)` returns a bool.
- `ui.input(title, prompt, initial="", password=False, allow_empty=False)` returns a str, or None
  if cancelled.
- `ui.choose(title, options, current=0)` returns an index or None. Use `/` to filter long lists.
- `ui.pager(title, text, end=False)` scrolls long text (`end=True` opens at the bottom).
- `ui.busy(title, text)` shows "please wait" before slow work.
- `ui.shell(cmd, title="", pause=True)` leaves curses, runs a command on the real terminal (for
  full-screen tools like nano or htop), then returns its exit code.
- `ui.guard(fn)` runs `fn` and shows any exception instead of crashing.
- `ui.repaint()` repaints the whole screen, edges included. Call it after anything drew
  straight on the LCD framebuffer (`/dev/fb-lcd`: a game, video or picture), instead of
  `ui.scr.clear()`. curses only redraws character cells, and the 6x12 text grid leaves a 2-pixel
  strip at the right and bottom edges that would keep the last picture.

**Custom screens** (games, live views, drawings) use a loop:
```python
while True:
    ui.frame("Title", "Esc: back")        # clears; draws the top bar (title, network, battery, clock) and bottom bar
    h, w = ui.size                         # 14, 53; usable rows are 1..h-2
    ui.put(2, 1, "text", ui.VAL)           # attrs: ui.VAL ui.SEL ui.WARN ui.GOOD ui.BAR, curses.A_BOLD
    ui.scr.refresh()
    k = ui.key(100)                        # wait up to 100 ms; None on timeout = your tick
    if k == tui.BACK:
        return
```
- **Colours follow the user's theme** (Settings > Display > Theme). Use the `ui.*` attrs above,
  never your own `curses.init_pair` or colour numbers: plain `ui.put` text gets the theme's
  text colour, `ui.SEL` is the highlight, `ui.VAL` the accent, `ui.WARN`/`ui.GOOD` red/green-ish.
  On the LCD a theme reprograms the console palette while the app runs, so `curses.COLOR_RED`
  and friends show theme colours, not red. Theme colours are in `ui.theme` ("#rrggbb").
- `ui.key()` returns `tui.UP DOWN LEFT RIGHT ENTER BACK TAB PGUP PGDN HOME END`, `"resize"`, a
  character, or None.
- In nav mode the letters f/x/z/c/j/k/h/l/q/Space are turned into those names. To read raw
  letters (typing, game controls), call `ui.key(timeout, edit=True)`. Then only arrows,
  Enter, Esc, Tab and Backspace are translated.
- For real press and release (games, held keys), read evdev from the device whose
  `/sys/class/input/eventN/device/name` is `keyd virtual keyboard`: every keyboard's keys
  (built-in, USB, Bluetooth) arrive there, after the Sym/Fn layers. Never open `tca8418`,
  `/dev/input/vibe-keyboard` or a specific keyboard's device: keyd grabs them, so they deliver
  nothing. Both Shifts arrive as Left Shift.

## Hardware: `from vibe import board, audio, battery, status`

- **`board`:**
  - `get_brightness()` and `set_brightness(1-100)`
  - `headphones_present()`, `power_switch_on()`
  - `set_key_led("shift"|"fn"|"sym", "off"|"on"|"blink"|"fast")`. vibed also drives these from
    the keyboard layers.
  - `set_grove_5v(bool)`, `set_ext_5v(bool)`, `set_grove_mode("uart"|"i2c")`
  - `load_state()` and `save_state(key=value)` for persistent settings in
    `/var/lib/vibe/hw.json`
  - `info()`
- **`audio`:** `available()`, `get_volume()`, `set_volume(0-100)`, `adjust_volume(d)`,
  `toggle_mute()`, `set_speaker(bool)`, `set_mic_gain(0-14)`.
  - Play: `aplay file.wav`. Make tones with the stdlib `wave` module at 48000 Hz, 16-bit, stereo.
  - Record: `arecord -q -f S16_LE -r 48000 -c 2 -d 5 out.wav`. The mic is mono, copied to both channels.
- **Battery:** for display use `status.read().get("battery")`, a dict that vibed refreshes every
  30 s: `percent`, `status`, `voltage_mv`, `current_ma`, `time_to_empty_min`...
  `battery.read()` reads the gauge directly, which is slower.
- **Network:** `status.network()` gives the connection in use (from the default route), cheap and
  with no subprocess: `{"iface": "wlan0", "kind": "wifi", "internet": True}`, or `None` when
  offline. `kind` is `wifi`, `eth`, `usb`, `bt`, `cell` or `vpn`. `internet` is False when joined
  but there is no internet (or a sign-in page), None when unknown.
- **IMU:** `from vibe.imu import IMU`; `with IMU() as imu: if imu.present(): imu.start(); imu.read()`.
  It returns `accel_ms2`, `gyro_rads` and `mag_ut`. **It is absent on the Lite model.** Always
  check `present()` and show a message if it's missing.
- **I2C:** `from vibe.i2c import I2CDevice`; `I2CDevice(addr).read_reg(reg, n)` and
  `.write_reg(reg, data)`. The Grove port is I2C bus 1 when grove_mode is "i2c".
- **IR:** use `/dev/ir-rx` and `/dev/ir-tx`, never `/dev/lircN` (the numbers follow probe
  order). `ir-ctl -d /dev/ir-rx -r` receives; `ir-ctl -d /dev/ir-tx -S nec:0x...` sends.
  **GPIO:** `pinctrl get|set N`.
- **Shell:** `vibe-ctl --help` lists the same features.

## Rules of thumb

- **Fit the screen.** 53x14, with rows 1-12 usable under the bars. Truncate long text and use
  `ui.pager` for anything longer.
- **Be fast.** Import heavy modules inside the function that needs them. Never call a slow
  command in a tight loop: cache values, or let `ui.menu` cache them. Show `ui.busy()` before
  anything over about half a second.
- **Be robust.** Wrap hardware and command calls so a missing device shows a message rather than
  a traceback; `ui.guard` and the menu items already do this. Every screen must exit with Esc or q.
  Holding Esc (Home) ends the app with SIGTERM, which `vibe.apps` turns into `SystemExit`:
  `finally` blocks run and curses gives the screen back, so save state there or as you go.
  One app at a time: when the app ends, the launcher ends everything it started, even with
  `start_new_session=True`. Stop your own helpers (a player, a download) in `finally`.
  An error you catch and hide (`except: pass`, `return []`) never reaches the log: add
  `log.exception(...)` there.
- **Don't `print()` while curses is running.** Use `ui.message` or `ui.put`.
- **Keep state** in a JSON file under `~/.local/share/vibe/` (create the directory) or in
  `board.save_state` for hardware settings.
- **Apps get shared.** `vibe export` packs the app file plus the `_helper.py` modules it
  imports, nothing else, and the pack also runs on Cardputers without VibeCardZero. So keep
  everything the app needs in those files, create data files on first run, and use
  `os.path.expanduser("~")` rather than a fixed home path.
- **Background work:** use a `threading.Thread(daemon=True)` that writes into a dict, and draw
  from the dict in the UI loop. Never draw from the thread.
- **Look at real examples** in `/opt/vibe/apps/settings.py` (menus, hardware) and the
  docstrings in `/opt/vibe/lib/vibe/tui.py`.
