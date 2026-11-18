# VibeCardZero: notes for coding agents

VibeCardZero builds **czero-os**, a custom OS image for the M5Stack CardputerZero (Raspberry Pi CM0,
BCM2837/RP3A0, 512 MB RAM). README.md has the user-facing docs; this file holds the project rules
and the context behind them.

## Goals and rules

- **Long-term goal: a "VibeOS".** A coding agent drives the OS, and apps are written and rewritten
  in place with no compile step. Keep the weak hardware in mind: 512 MB of RAM and four Cortex-A53 cores.
- **Full CardputerZero hardware support is the point of the project.** Never drop or stub out a
  peripheral to make something simpler.
- **Boot to the vibe launcher, a text TUI, with a shell one Ctrl+C away.** There is no M5
  launcher and no graphical UI. Settings live in TUI apps.
  - tty1 logs in by itself: `getty@tty1.service.d/vibe-autologin.conf` runs
    `/usr/local/sbin/vibe-getty`. Settings > System turns that off via
    `/var/lib/czero/autologin.off`.
  - `/etc/profile.d/vibe.sh` opens `vibe` at the first prompt on tty1, once `~/.profile` has run.
  - The launcher's main screen ignores Esc, q and Backspace (`ui.menu(back=False)`). Only Ctrl+C
    or its Shell item leave it. `ui.shell` sits out SIGINT while a command runs, so Ctrl+C in an
    app (or in Claude) never takes the launcher down with it.
- **Keep the kernel stock and upgradable.** Use mainline drivers plus device-tree overlays, and do
  the rest through DKMS or userspace Python. Never pin the kernel or copy `.ko` files into
  `/lib/modules/<ver>/extra`. That is what M5's image does, and it is why its `apt upgrade` breaks.
- **Apps use only Python 3 stdlib and curses**, with one file per app. App metadata is module
  constants: `TITLE`, `DESCRIPTION`, `ROOT`, `HIDDEN`. The shared kit lives in
  `rootfs/opt/czero/lib/czero/` (tui, board, m5ioe1, battery, imu, audio, console, mirror, theme,
  apps, launcher, share, log).
- **Every app keeps its own log** (`czero/log.py`): `~/.local/share/czero/logs/<app>.log`. The
  owner asked for this on 2026-11-17: bugs get fixed on the device by asking Claude, and copying
  text off the small screen is hard.
  - `tui.run` starts the log. `vibe` runs apps through `python3 -m czero.apps APP.py`, so syntax
    and import errors are logged too.
  - It records runs, crashes, `ui.guard` errors, warning dialogs shown inside an `except` (with
    the traceback), failed menu values, the screen and recent steps, and stderr.
  - Existing apps get all this with no edits. Keep it working when you change `tui`, `apps` or
    the launcher. Never log typed text: it may be a password.
- **The `vibe` command is the launcher.** `/usr/local/bin/vibe` only wraps `czero/launcher.py`.
  It was called `czero` until 2026-11-17. The OS, the kit, the paths and `czero-ctl` /
  `czero-preview` keep the czero name.
- **App packs (`czero/share.py`) must keep working on a stock M5 image.** A pack is a `.pyz`
  zipapp holding the apps, `pack.json` and a copy of the kit. Run as `python3 pack.pyz` on a
  device without `/opt/czero/lib`, it installs the kit to `~/.local/share/czero/lib` (plus a
  `czero.pth` in the user site-packages) and a `~/.local/bin/vibe` wrapper.
  - So the kit must run on older Python too: M5's image may have 3.11, so no 3.12+ syntax.
  - **Bump `czero.__version__` whenever the kit changes.** A pack only replaces an older kit.
  - The owner wants Share apps in Settings, not on the launcher's main screen (2026-11-17).
    Settings runs as root, so its Share apps item runs `python3 -m czero.share` as
    `$SUDO_USER`. The launcher shows Share apps only when there is no Settings app, as on M5's OS.
- The owner delegates technical choices when the goal is clear: decide, then explain the decision.

## Building (Windows host, WSL Debian 13)

Run the build scripts from Git Bash, not PowerShell, which mangles `$(...)` in `wsl.exe` one-liners:

```bash
MSYS_NO_PATHCONV=1 wsl.exe -d Debian -u root -- bash /mnt/c/<path-to-repo>/build/build-image.sh
```

| Script | What it does |
|---|---|
| `build/build-image.sh` | Full build. Downloads Pi OS Lite, upgrades it in a qemu chroot, installs packages, runs DKMS, compiles overlays, and writes `out/czero-os-<date>.img.xz` plus `.sha256`. The work dir is `/root/czero-build` inside WSL. |
| `build/refresh-image.sh [img]` | Fast path. Re-copies only the czero files into the newest image. Use it after changes to `rootfs/`, `hw/overlays`, `hw/display` or `hw/dkms`. |
| `build/verify-image.sh [img.xz]` | Offline checks that run without booting. Must print `ALL CHECKS PASSED`. Add a check whenever you add a piece. |
| `tools/tui-smoke-test.py` | Drives a TUI app in a 53x14 pty with scripted keys. |

**Claude on the device (the VibeOS layer):**
- Claude Code installs per user into `~/.local/bin/claude`. `/opt/czero/apps/claude.py` installs
  it on first use and opens it in `~/.local/share/czero/apps`.
- `rootfs/etc/claude-code/` holds what every on-device session knows:
  - `CLAUDE.md`: the device, its limits and the rules.
  - `.claude/skills/czero-app/SKILL.md`: the app template, the tui and hardware API, the test loop.
  - `managed-settings.json`: allow-list, autoupdater off.
- **Keep these in sync** when you change `czero.tui`, `czero.board` or `czero.audio` APIs.
- `czero-preview <app> <keys>` (headless `tui`, triggered by `CZERO_KEYS`) is how an agent sees
  app screens. ROOT apps need `--root`, which managed settings make an "ask".
- Measured on the device (2.1.326):
  - About 155 MB RSS at startup and about 5 s to first draw. A logged-in interactive session
    sits near 195 MB.
  - A second `claude -p` alongside it works through zram, about 130 MB swapped, and answers a
    simple prompt in about 31 s.
  - Docs say 4 GB minimum, so watch for OOM. For background probes, set `oom_score_adj` to 1000
    so the user's session isn't the one killed.
  - Login and credentials are in `~/.claude/.credentials.json` (the owner logged in with
    their Claude account).
- First real test (2026-11-16): on-device Claude built a working IR remote app (`ir.py`,
  about 770 lines) from a plain request. It lives only on the device, in the user's apps folder.

**Dev loop on a running device:** `tools/push-to-device.sh` (from Git Bash) copies `rootfs/` to the
Cardputer over SSH and reloads systemd, udev, sysctl, keyd and czerod. You don't need to rebuild the image.
- The SSH host alias is `cardputer` (`vibecard.local`, user `neednotapply`, key `~/.ssh/cardputer_ed25519`).
  The owner renamed the device from `cardputer` to `vibecard` on 2026-11-17.
- The owner chose passwordless sudo on the device: `/etc/sudoers.d/010_czero-nopasswd`.
- Overlays, panel firmware and DKMS sources still need `refresh-image.sh`, or a manual install plus a reboot.

Gotchas:
- Files must stay LF. `.gitattributes` enforces this, and the build refuses CRLF.
- Windows Python's SSL store is broken. Run network tools such as `tools/fetch-bmi270-config.py` in WSL.
- Debian's keyd binary is `keyd.rvaiya`, with a symlink at `/usr/local/bin/keyd`. It has no `check` command.
- Themes (`czero.theme`) are RGB. On the LCD console, `tui` loads them into the 16-colour palette
  (`ESC ] P`, with bright slots copied so bold text keeps its colour) and resets it (`ESC ] R`)
  on exit and before `ui.shell` commands. Over SSH, the nearest xterm-256 colours are used.
  The 8 stock console colours couldn't do muted themes, and bold black showed as dark grey,
  which made bar and selection labels hard to read (1.4 to 2.6:1).

## Hardware map

| Part | Bus/pin | Driven by |
|---|---|---|
| ST7789V3 LCD 320x170 | SPI0 CS0, DC GPIO25, row offset 35, MADCTL 0xA0 | `panel-mipi-dbi` + `/lib/firmware/czero-lcd.bin` (from `hw/display/czero-lcd.txt`) |
| TCA8418 keyboard | I2C1 0x34, IRQ GPIO27 | `tca8418_keypad`. Sym=F23 and Fn=F24, made into layers by keyd (`rootfs/etc/keyd/czero.conf`) |
| RX8130 RTC | I2C1 0x32 | `rtc-ds1307` |
| ES8389 codec + AW8737A amp | I2C1 0x10, I2S; amp enable GPIO24, headphone detect GPIO17 | `everest,es8389` (mclk from BCLK) + `simple-audio-amplifier` via DKMS (`hw/dkms/czero-audio`) |
| M5IOE1 I/O expander (PY32) | I2C1 0x4F | `czero.m5ioe1` (userspace) |
| BQ27220 fuel gauge | I2C1 0x55 | `czero.battery`. M5's 1750 mAh profile is RAM-only, and czerod re-applies it |
| BMI270 IMU + BMM150 mag | I2C1 0x68, mag on the aux bus | `czero.imu` with Bosch's 8 KB config blob |
| Power slide switch | GPIO6, low = off | czerod via `gpiomon`. Not gpio-keys, which would share input id 0001:0001 with the keyboard |
| Grove mux | GPIO4, low = UART (GPIO14/15), high = I2C | `czero.board` |
| IR rx / tx | GPIO13 / GPIO12 | stock `gpio-ir` / `gpio-ir-tx` overlays. Use `/dev/ir-rx` and `/dev/ir-tx` (udev names); the lirc numbers follow probe order |
| Camera | CSI | stock `imx219` overlay |

M5IOE1 rules:
- Pin n is schematic PYG(n+1).
- The backlight is PWM channel 3 at 20 kHz.
- Write READY (0xB0) only when REV (0x02) reads 0x5A.
- Never drive PWR_EN (pin 13) or ADDR_SET (pin 6).

Upstream references:
- M5's BSP: github.com/m5stack/m5stack-linux-dtoverlays
- M5's image build: github.com/CardputerZero/pi-gen, branch `cardputerzero_v1.0`
- Grafting the BSP onto stock images: github.com/n0xa/M5CZ-Kali-Graft
- Schematic: C154 CardputerZERO SCH v0.6.1

## Status (2026-11-16)

The first image (`czero-os-20261116-0920`) has booted on the owner's device. It is the **Lite** model,
which has no IMU and no camera. Keep the IMU and camera code for the full model, but this unit can't test it.

Working on hardware:
- LCD and backlight;
- keyboard;
- M5IOE1 (rev 0x5a, hw 0x06);
- first-boot wizard;
- Wi-Fi and SSH;
- battery gauge;
- RTC;
- speaker and onboard mic. The mic records the speaker's 1 kHz test tone at about -51 dBFS with
  PGA 8.
  - The onboard mic is Line 1P on the left ADC. DMIC and Line 2 (the headset) are silent with
    nothing plugged in.
  - `route_mic` copies the left ADC to the right one, so recordings have the mic on both channels.
- headphone output (checked by ear by the owner).
- HDMI (2026-11-17, a 1360x768 monitor, 16-bit `vc4drmfb`). Settings > Display > Show screen on
  offers three modes (`czero.console`), all checked by the owner:
  - built-in LCD: HDMI is cleared and goes into DPMS standby;
  - HDMI: the LCD is cleared and its backlight stays off;
  - both (mirror): `czero-mirror.service` copies the LCD onto HDMI at 4x, centred. A full
    redraw takes about 45 ms, and it averages about 1% of one core.

  Always clear the screen the console leaves: an unmapped framebuffer keeps its last frame,
  which the owner saw as a "ghost" of the UI. vc4 creates its framebuffer only when a monitor is
  first connected and keeps it after unplugging, so the DRM connector's `status` decides whether
  HDMI is in use.

  Hot-plug, as the owner wants it: an unplug never changes the saved mode. With no monitor the
  console is on the LCD, so the device is never blind, and a replug restores the saved mode.
  vc4 only notices a cable change at its ~10 s connector poll, which felt broken. So czerod
  watches the hot-plug pin (GPIO28 HDMI_HPD_N, read through /dev/gpiomem) and writes `detect` to
  the connector's status when the pin changes. The udev HOTPLUG rule then re-applies the mode,
  about 1 s after the cable moves.

Fixed after the first boot:
- `/etc/asound.conf` needs `defaults.pcm.!card`. Without the `!`, ALSA rejects the file and every audio tool fails.
- Boot and kernel messages printed over the TUI; it now repaints fully on each new screen.
- Menus re-ran every status command on each keypress; values are now cached.
  - Moving the selection went from 0.4–0.75 s to 2 ms.
  - Settings pages read state files instead of running `timedatectl`, `hwclock` or `raspi-config`.
- `keyd reload` segfaults keyd 2.5.0. Always use `systemctl restart keyd`.
- Key LEDs now blink while a layer is locked by a double tap, as on M5's OS. czerod counts the
  stacked `+layer` / `-layer` lines from `keyd listen`. Check with `tools/key-layer-test.py`, a
  simulated keyboard that needs no one at the device.
- keyd used to grab the IR receiver as well, because `gpio_ir_recv` reports the same input id,
  0001:0001, as the keyboard. `[ids]` now excludes it by its keyd 2.5 fingerprint,
  `-0001:0001:57446152`. That line must come before `0001:0001`, because the first matching line
  wins. If the fingerprint changes, keyd just grabs the receiver again; the keyboard can't be lost.

Open questions:
- BQ27220 AveragePower reads about 10x lower than V×I.

Still unverified:
- the headset mic (Line 2);
- the power switch;
- USB OTG;
- HDMI plugged in at boot (vc4 may then take fb0, before czero-early moves the console).

Known gaps:
- The SR9900A USB Ethernet chip has no Linux driver.
- The Logitech Unifying receiver needs the side USB switch in Host mode. That issue is parked.

The ADB device on the owner's LAN is a TV, not the Cardputer.
