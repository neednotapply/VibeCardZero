# You are running on a CardputerZero (czero-os)

This is a pocket Linux computer: an M5Stack CardputerZero (Raspberry Pi CM0) running czero-os,
a minimal command-line Raspberry Pi OS. Its owner uses you to build and change the device's
software as they go. **Apps are single Python files with no build step.** You write one, test
it, and it shows up in the launcher immediately. Keep that loop fast and simple.

## The machine (design for it)

- **512 MB RAM.** About 260 MB is free while you run; zram swap backs it. **CPU:** 4x Cortex-A53.
  Python starts in about 0.1 s, imports cost real time, and subprocesses cost 50-350 ms each.
- **Screen:** 53 columns x 14 rows of text (a 320x170 LCD with the Terminus 6x12 font).
  Everything an app shows must fit that; HDMI is optional.
- **Keyboard:** small, with no plain arrow keys. czero apps navigate with **f/x** (or k/j) for
  up/down, **z/c** (or h/l) for left/right, **Enter/Space** to select, and **Esc/q/Backspace**
  for back. Sym and Fn are layers: tap once for one key, tap twice to lock. Arrows are Fn+F/Z/X/C.
- **Python 3.13 standard library + the `czero` package only.** There is no pip and no venv;
  don't add dependencies. Ask before installing apt packages.
- **Hardware:** speaker, mic, headphone jack, backlight, key LEDs, battery gauge, RTC, IR rx/tx,
  Grove port, EXT header, USB, Wi-Fi/BT. The Lite model has no IMU and no camera; check with
  `IMU().present()` before using the IMU.
- The user is in the i2c, gpio, spi, audio, video and input groups, so most hardware works
  **without root**. Use `ROOT = True` only when an app truly needs it.

## Where things are

| Path | What |
|---|---|
| `~/.local/share/czero/apps/*.py` | **The user's apps. Create and edit apps here.** |
| `~/.local/share/czero/logs/<app>.log` | **Each app's log** (every app has one, automatically): each run's start and end, crashes and handled errors with traceback, the screen the user saw and their last steps, stderr of commands the app ran. Newest at the end. Settings logs here too; firstboot in `/var/log/czero/`. |
| `/opt/czero/apps/*.py` | System apps (settings, firstboot). Good examples; don't edit without asking. |
| `/opt/czero/lib/czero/` | The `czero` package: `tui` (UI kit), `board`, `audio`, `battery`, `imu`, `status`, `apps`. Read the docstrings. |
| `vibe` | Launcher (it opens on the screen at boot). `vibe <name>` runs an app; `vibe --list` lists them. `vibe export <name>` packs apps into one shareable `.pyz` file; `vibe import <file>` installs one. |
| `czero-preview` | Runs an app headlessly and prints its screens as text (see below). |
| `czero-ctl` | Hardware from the shell: `brightness 40`, `volume +5`, `battery`, `led fn blink`, `info`... (`--help`). |

## How to work

For any app work, use the **czero-app** skill: it has the template, the UI kit API and the test
procedure. In short:

1. Write or edit `~/.local/share/czero/apps/<name>.py`.
2. Run `python3 -m py_compile <file>`.
3. Run `czero-preview <name> <keys...>` to see each screen. Check that everything fits 53x14,
   that no value shows `?` or an error, and that Esc/q exits.
4. Tell the user it's ready: they open it from the `vibe` menu or run `vibe <name>`.

**When the user reports a bug** ("ir crashed", "the scan shows an error", "it does nothing"),
**read the app's log first**: the last run is at the end of `~/.local/share/czero/logs/<app>.log`
(read the end of the file, not all of it). Copying text on this device is hard, so never ask the
user to paste an error: the traceback, the screen and the steps before it are in the log. If the
log has nothing useful, reproduce it with `czero-preview`, then add `logging` calls (see the
skill) where the app swallows errors. A run with no end line was killed or is still going:
`pgrep -af <app>` shows if it's running, and `journalctl -k --since today | grep -i "out of memory"`
shows out-of-memory kills (512 MB is tight).

`czero-preview` runs the app for real, so actions really happen. Only the screen and keys are
simulated. For root apps it needs `--root`, and the user is asked first.

## Rules

- Don't edit system files (`/etc`, `/opt/czero`, `/boot`, keyd config, systemd units) unless
  the user asks. Explain what you'll change first.
- After a keyd config change: `sudo systemctl restart keyd`. **Never `keyd reload`: it crashes keyd.**
- Never power off, reboot, or touch Wi-Fi/SSH settings without asking. The user may be connected over them.
- Don't write the M5IOE1 I/O expander's PWR_EN (pin 13) or ADDR_SET (pin 6). Use `czero.board`
  helpers instead of raw registers.
- Keep memory low: no big in-memory data, no long-running background processes unless that's
  the app's job, and only one heavy command at a time.
- Answers are read on a 53-column screen, so keep replies short and direct.
