# VibeCardZero

**czero-os** is a minimal, command-line-first OS for the **M5Stack CardputerZero** (Raspberry Pi CM0):
stock Raspberry Pi OS Lite (Trixie, 64-bit) plus only what this hardware needs. It boots to
**vibe**, a small text launcher on the 320×170 LCD, with a plain shell one Ctrl+C away. Apps
and settings are small Python files, so they can be read, edited, or written by a coding agent
without a build step.

## Why not M5's image

M5's image copies about eight custom kernel modules into one fixed kernel version, then pins
the kernel so updates don't break the display, keyboard and audio. That pin is what makes
`apt upgrade` report held or broken packages. czero-os keeps the kernel stock:

| Hardware | How czero-os drives it | Survives kernel updates |
|---|---|---|
| LCD (ST7789V3, SPI) | mainline `panel-mipi-dbi` + `/lib/firmware/czero-lcd.bin` | yes, in-kernel |
| Keyboard (TCA8418) | mainline `tca8418_keypad`; Sym/Fn layers in **keyd** (`/etc/keyd/czero.conf`) | yes, in-kernel |
| RTC (RX8130) | mainline `rtc-ds1307` | yes, in-kernel |
| Camera (IMX219), IR rx/tx, USB OTG | stock Pi overlays | yes, in-kernel |
| Audio (ES8389 + AW8737A amp + jack) | mainline codec and amp drivers, built by **DKMS** | yes, rebuilt automatically |
| I/O expander M5IOE1 (backlight, key LEDs, 5 V rails, muxes) | Python over I2C (`czero.m5ioe1`) | no kernel code |
| Fuel gauge (BQ27220) | Python over I2C (`czero.battery`), M5's cell profile | no kernel code |
| IMU (BMI270 + BMM150) | Python over I2C (`czero.imu`), Bosch config blob | no kernel code |
| Power switch, key LEDs, headphone jack, screen timeout | `czerod` daemon | no kernel code |

## Using it

| Command | What it does |
|---|---|
| `vibe` | Opens the app launcher, which also opens on the screen at boot. It lists every `.py` file in `/opt/czero/apps` and `~/.local/share/czero/apps`. |
| `vibe settings` | Settings for display (colour theme, brightness, font, HDMI: use it instead of the LCD or mirror the LCD onto it), sound, Wi-Fi/Bluetooth/SSH, ports and USB, battery, sensors, camera, IR, time and updates. |
| `vibe export …` / `vibe import …` | Share apps as one-file packs (see below). |
| `czero-ctl …` | Hardware control from the shell, e.g. `czero-ctl brightness 40`, `czero-ctl volume +5`, `czero-ctl battery`, `czero-ctl imu --watch`, `czero-ctl grove-5v on`. |

**At boot** the Cardputer logs in on its screen by itself and opens the launcher.
- **Ctrl+C** (or **Shell** in the menu) leaves the launcher for the command line. Type `vibe` to
  get it back. Esc, q and Backspace do nothing on the launcher's main screen.
- `exit` logs out, and the screen logs straight back in to the launcher.
- To get a password prompt instead, turn off **Settings → System → Log in automatically**. The
  launcher still opens after you log in.

**Keyboard:**
- **Sym + key** types the blue legends. **Fn + key** types the orange ones (F1–F12, arrows on F/Z/X/C, Home/End/PgUp/PgDn, media, brightness, volume).
- **Tap** Sym, Fn or Shift to apply it to the next key only. **Hold** it to keep it active. **Tap twice** to lock it.
- The key LEDs show which layer is active.
- In the TUIs, **f/x** (or j/k) move up/down and **z/c** (or h/l) move left/right, so you rarely need Fn.

**Claude (AI assistant):** open **Claude** from the `vibe` menu or run `vibe claude`.
- The first run offers to install Claude Code from claude.ai and asks you to log in. Logging in
  over SSH is easiest: run `ssh -t <host> vibe claude`, then open the printed URL on your computer.
- It starts in your apps folder.
- Every session already knows how czero apps work. The system-wide guide, the `czero-app`
  skill and the default settings live in `/etc/claude-code/`.
- Ask for an app in plain words, for example "make a stopwatch with laps".
- Claude tests apps with `czero-preview`, which runs an app without the screen and prints each
  screen as text.
- **Every app keeps its own log** in `~/.local/share/czero/logs/<app>.log`, with nothing to set
  up. It holds crashes and errors with the traceback, the screen you saw and your last few
  steps. When an app misbehaves, tell Claude ("rtttl crashed when I saved a tune"): it reads
  the log, so you never copy an error off the small screen. If an app crashes, the launcher says
  so. **Settings → System → App logs** shows the logs on the device.

**Writing an app:** create `~/.local/share/czero/apps/hello.py`:

```python
"""Says hello."""
TITLE = "Hello"
from czero import tui, board
tui.run(lambda ui: ui.menu("Hello", [
    tui.Slider("Brightness", board.get_brightness, board.set_brightness, 1, 100, 5),
    tui.Action("Wave", lambda: ui.message("Hi", "Hello from the Cardputer!")),
]))
```

**Sharing apps:** an app pack is one `.pyz` file holding one or more apps.
- Make one under **Settings → Share apps**, or with `vibe export <app>…` or
  `vibe export --all`. Packs are saved in `~/vibe-packs`.
- Install one from **Settings → Share apps → Import**, or with `vibe import <file or URL>`. You can install
  all its apps or pick some. The import page looks in `~/vibe-packs`, your home folder,
  `~/Downloads` and USB drives mounted under `/media` or `/mnt`.
- **On a Cardputer without czero-os**, such as M5's own image, run `python3 <pack>.pyz`. It
  installs the apps, the `czero` kit (in `~/.local/share/czero/lib`) and the `vibe` launcher
  (in `~/.local/bin`). There is no Settings app there, so the launcher's own menu has
  **Share apps**. Apps that only use the screen and keyboard are the safe bet there,
  because M5's OS sets up the hardware differently.
- A pack holds each app's file and the `_helper.py` modules it imports. Data an app keeps
  elsewhere stays behind. Apps run as you, so only install packs from people you trust.

## Building the image

You need a Debian/Ubuntu host. WSL with Debian works.

1. Install the build tools:

   ```bash
   sudo apt install qemu-user-static binfmt-support parted dosfstools e2fsprogs fdisk xz-utils device-tree-compiler python3 curl rsync
   ```

2. Build the image:

   ```bash
   sudo build/build-image.sh
   ```

   The script:
   - downloads the official Pi OS Lite image (cached, checksum-verified);
   - upgrades it and installs keyd, DKMS and friends;
   - compiles the overlays and the audio driver;
   - writes `out/czero-os-<date>.img.xz`.

   Optional: copy `build/config.env.example` to `build/config.env` to preset the hostname, Wi-Fi country or time zone.

3. Flash the image with Raspberry Pi Imager → *Use custom*. On first boot a setup wizard on the LCD asks for a username, password, Wi-Fi and time zone.

## Layout

```
hw/overlays/      device-tree overlays (czero.dts core, czero-audio.dts)
hw/display/       LCD init sequence (text) -> panel-mipi-dbi firmware
hw/dkms/          ES8389 codec + speaker amp, mainline sources built by DKMS
hw/firmware/      Bosch BMI270 config blob (BSD-3-Clause)
hw/boot/          config.txt additions
rootfs/           files copied into the image as-is
  opt/czero/lib/czero/   Python package: board, m5ioe1, battery, imu, audio, console, tui,
                         theme, apps, launcher (vibe), share (app packs)
  opt/czero/apps/        settings.py, firstboot.py, claude.py (+ your apps)
  usr/local/bin/         vibe (launcher), czero-ctl, czero-preview
  usr/local/sbin/        czerod (hardware daemon), vibe-getty (tty1 autologin)
  etc/profile.d/vibe.sh  opens the launcher after logging in on tty1
  etc/claude-code/       what Claude knows on the device: CLAUDE.md, czero-app skill, settings
build/            image build scripts
tools/            mkpanelfw.py, fetch-bmi270-config.py
```

## Credits

Hardware details come from M5Stack's GPL BSP
([m5stack-linux-dtoverlays](https://github.com/m5stack/m5stack-linux-dtoverlays)) and
the CardputerZero schematic. The keyboard legends come from M5's keymap and product photos.
