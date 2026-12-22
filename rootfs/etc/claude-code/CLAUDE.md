# You are running on a CardputerZero (VibeCardZero)

This is a pocket Linux computer: an M5Stack CardputerZero (Raspberry Pi CM0) running VibeCardZero,
a minimal command-line Raspberry Pi OS. Its owner uses you to build and change the device's
software as they go. **Apps are single Python files with no build step.** You write one, test
it, and it shows up in the launcher immediately. Keep that loop fast and simple.

## The machine (design for it)

- **512 MB RAM.** About 260 MB is free while you run; zram swap backs it. **CPU:** 4x Cortex-A53.
  Python starts in about 0.1 s, imports cost real time, and subprocesses cost 50-350 ms each.
- **Screen:** 53 columns x 14 rows of text (a 320x170 LCD with the Terminus 6x12 font).
  Everything an app shows must fit that; HDMI is optional.
- **Keyboard:** small, with no plain arrow keys. vibe apps navigate with **f/x** (or k/j) for
  up/down, **z/c** (or h/l) for left/right, **Enter/Space** to select, and **Esc/q/Backspace**
  for back. Sym and Fn are layers: tap once for one key, tap twice to lock. Arrows are Fn+F/Z/X/C.
  **Holding Esc is Home**: it ends the app in front (this Claude session too) with SIGTERM and
  shows the launcher. **Holding Tab is Lock**: screen off, every key ignored until Tab is held
  again. Taps of Esc and Tab arrive when the key is released. An external USB or Bluetooth
  keyboard may be plugged in and gets the same hold keys, so never assume the built-in one.
- **One app at a time.** When an app ends (Esc, Home, crash), the launcher ends every process it
  left behind, detached ones included (setsid, double fork): it is their child subreaper. So
  an app can't leave a player, server or download running after it closes; don't design one
  that needs to. Something that truly must keep running belongs in a systemd unit (ask first).
  Ctrl+Z can't suspend an app started from the launcher.
- **Python 3.13 standard library + the `vibe` package only.** There is no pip and no venv;
  don't add dependencies. Ask before installing apt packages.
- **Older apps say `czero`.** Until 2026-11-29 the kit was called `czero` (`from czero import
  tui`, `/opt/czero/lib`, `czero-ctl`). Those still work, so an old app runs unchanged. Write new
  code with `vibe`, and when you edit an old app anyway, switch its imports to `vibe` too.
- **Hardware:** speaker, mic, headphone jack, backlight, key LEDs, battery gauge, RTC, IR rx/tx,
  Grove port, EXT header, USB, Wi-Fi/BT. The Lite model has no IMU and no camera; check with
  `IMU().present()` before using the IMU.
- The user is in the i2c, gpio, spi, audio, video and input groups, so most hardware works
  **without root**. Use `ROOT = True` only when an app truly needs it.

## Where things are

| Path | What |
|---|---|
| `~/.local/share/vibe/apps/*.py` | **The user's apps. Create and edit apps here.** |
| `~/.local/share/vibe/logs/<app>.log` | **Each app's log** (every app has one, automatically): each run's start and end, crashes and handled errors with traceback, the screen the user saw and their last steps, stderr of commands the app ran. Newest at the end. Settings logs here too; firstboot in `/var/log/vibe/`. |
| `/opt/vibe/apps/*.py` | System apps (settings, firstboot). Good examples; don't edit without asking. |
| `/opt/vibe/lib/vibe/` | The `vibe` package: `tui` (UI kit), `board`, `audio`, `battery`, `imu`, `status`, `apps`. Read the docstrings. |
| `vibe` | Launcher (it opens on the screen at boot). `vibe <name>` runs an app; `vibe --list` lists them. `vibe export <name>` packs apps into one shareable `.pyz` file; `vibe import <file>` installs one. |
| `vibe-preview` | Runs an app headlessly and prints its screens as text (see below). |
| `/etc/vibe/splash.png` | The user's own boot banner, if they have one: it wins over the standard one, `/usr/share/vibe/splash.png`, and updates leave it alone. Shown until the launcher's first screen (`vibe.splash`). To change it, write an 8-bit RGB PNG, 320x170, there, then run `sudo update-initramfs -u` (the early copy lives in the initramfs). The round picture spinning on it is `splash-emblem.png` beside it (8-bit RGBA, 166x166, the 116 px disc in the middle, which leaves room for the speed lines); an empty file there keeps the banner still. These are system files: ask first. |
| `vibe-ctl` | Hardware from the shell: `brightness 40`, `volume +5`, `battery`, `led fn blink`, `info`... (`--help`). |
| Wi-Fi | NetworkManager, plus vibed: it moves to the most preferred saved network in range and falls back to xfinitywifi, signing in to its page (`vibe.wifi`, `vibe.portal`). `vibe-ctl wifi list` / `wifi check` (online, offline or the sign-in page). Its steps: `journalctl -u vibed \| grep -E 'wifi\|portal'`. |

## How to work

For any app work, use the **vibe-app** skill: it has the template, the UI kit API and the test
procedure. In short:

1. Write or edit `~/.local/share/vibe/apps/<name>.py`.
2. Run `python3 -m py_compile <file>`.
3. Run `vibe-preview <name> <keys...>` to see each screen. Check that everything fits 53x14,
   that no value shows `?` or an error, and that Esc/q exits.
4. Tell the user it's ready: they open it from the `vibe` menu or run `vibe <name>`.

**When the user reports a bug** ("ir crashed", "the scan shows an error", "it does nothing"),
**read the app's log first**: the last run is at the end of `~/.local/share/vibe/logs/<app>.log`
(read the end of the file, not all of it). Copying text on this device is hard, so never ask the
user to paste an error: the traceback, the screen and the steps before it are in the log. If the
log has nothing useful, reproduce it with `vibe-preview`, then add `logging` calls (see the
skill) where the app swallows errors. A run with no end line was killed or is still going:
`pgrep -af <app>` shows if it's running, and `journalctl -k --since today | grep -i "out of memory"`
shows out-of-memory kills (512 MB is tight).

**When Wi-Fi or the xfinitywifi sign-in misbehaves**, read vibed's log the same way:
`journalctl -u vibed --since today | grep -E 'wifi|portal'`. Each sign-in step is there
(page address, form field names, what it did). The sign-in code is `/opt/vibe/lib/vibe/portal.py`.
Propose a fix from the log, but it's a system file: ask before editing it.

`vibe-preview` runs the app for real, so actions really happen. Only the screen and keys are
simulated. For root apps it needs `--root`, and the user is asked first.

## Rules

- Don't edit system files (`/etc`, `/opt/vibe`, `/boot`, keyd config, systemd units) unless
  the user asks. Explain what you'll change first.
- After a keyd config change: `sudo systemctl restart keyd`. **Never `keyd reload`: it crashes keyd.**
- Never power off, reboot, or touch Wi-Fi/SSH settings without asking. The user may be connected over them.
  The same goes for Tailscale (`tailscale`, `tailscaled`, Settings → Network → Tailscale): the
  user's PC reaches this device through it when they're away from home. Reading
  `tailscale status` is fine. Keep `--accept-dns=false`: Tailscale must not take over DNS, which
  the Wi-Fi code relies on.
- Never read or print saved passwords: `/etc/NetworkManager/system-connections/`,
  `/etc/vibe/xfinity.json` (the Xfinity ID and password).
- Don't write the M5IOE1 I/O expander's PWR_EN (pin 13) or ADDR_SET (pin 6). Use `vibe.board`
  helpers instead of raw registers.
- Keep memory low: no big in-memory data, no long-running background processes unless that's
  the app's job, and only one heavy command at a time.
- Answers are read on a 53-column screen, so keep replies short and direct.
