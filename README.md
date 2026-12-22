# VibeCardZero

**VibeCardZero** is a minimal, command-line-first OS for the **M5Stack CardputerZero**
(Raspberry Pi CM0, 512 MB RAM). It is stock Raspberry Pi OS Lite (Trixie, 64-bit) plus only what
this hardware needs. It boots to **vibe**, a small text launcher on the 320×170 LCD, with a plain
shell one Ctrl+C away.

Apps and settings are small Python files with no build step, so a coding agent can read, write
and fix them on the device itself. Claude Code runs on the Cardputer and already knows how vibe
apps work: ask it for an app in plain words, and it shows up in the launcher.

- [Status](#status)
- [Getting started](#getting-started)
- [Using it](#using-it)
- [Writing and sharing apps](#writing-and-sharing-apps)
- [Hardware support](#hardware-support)
- [Development](#development)
- [Repository layout](#repository-layout)
- [Credits](#credits)

## Status

VibeCardZero runs day to day on a CardputerZero **Lite**, which has no IMU and no camera. The
IMU and camera code is there for the full model, but it hasn't been tested on one.

- **Working:** LCD and backlight, keyboard and key LEDs, the M5IOE1 I/O expander, battery
  gauge, RTC, speaker, onboard mic, headphone output, HDMI (instead of the LCD or mirroring it,
  with hot-plug), Wi-Fi, SSH and the first-boot wizard.
- **Not tested on hardware yet:** the one-line install (tested on Pi OS Lite under emulation,
  and the image build runs the same script), moving between saved Wi-Fi networks, the xfinitywifi
  sign-in, signing in to Tailscale from Settings, real external keyboards (so far only a
  simulated one), the headset mic, the power switch, USB OTG, HDMI plugged in at boot, the IMU,
  the camera, [Android Auto](#android-auto) with a real phone (so far only a simulated one),
  and [Cast](#cast) with a real phone or TV (so far only a simulated phone).
- **Known gaps:** the SR9900A USB Ethernet chip has no Linux driver. A Logitech Unifying receiver
  needs the side USB switch in Host mode. The fuel gauge's average power reads about 10× lower
  than voltage × current, for reasons not yet known.

## Getting started

### Install on Raspberry Pi OS Lite (one line)

1. **Flash Raspberry Pi OS Lite (64-bit)** to an SD card with Raspberry Pi Imager. In Imager's
   settings, set a username and password, your Wi-Fi, and turn on SSH.
2. **Boot the Cardputer** with the card. Stock Pi OS has no driver for its screen or keyboard
   yet, so the rest happens over SSH. Give it a minute or two to join your Wi-Fi.
3. **SSH in** from your PC (`ssh <user>@<hostname>.local`, with the names you set in Imager) and
   run:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/neednotapply/VibeCardZero/main/install.sh | sudo bash
   ```

   It upgrades Pi OS, installs what VibeCardZero needs, compiles the audio driver on the device
   and reboots into the launcher. That takes a while on this small CPU. The install runs in the
   background, so it carries on if SSH drops: log back in and run
   `tail -f /var/log/vibe-install.log` to watch it.

It keeps your user, Wi-Fi, SSH and hostname, so the first-boot wizard is skipped. Also:

- Run the same line again later to update to the newest version.
- `curl … | sudo bash -s -- --no-reboot` skips the reboot at the end, and `--help` lists the
  options. `sudo bash install.sh` in a checkout of this repository installs that checkout.
- It refuses anything but 64-bit Raspberry Pi OS based on Trixie, on a BCM2837 board (the
  CardputerZero's CM0, also a Zero 2 W or Pi 3). It also refuses M5's image, which pins its
  kernel: flash stock Pi OS Lite instead.
- It backs up `config.txt` and `cmdline.txt` in `/boot/firmware` as `*.pre-vibe` before it
  changes them.

### Reach it from your PC

Add a `cardputer` entry to `~/.ssh/config` pointing at the device. The PC-side tools below use
that name by default, and the scripts take another SSH host as an argument.

## Using it

### Boot and the launcher

- The Cardputer logs in on its screen by itself and opens the **vibe** launcher. It lists every
  app in `/opt/vibe/apps` and `~/.local/share/vibe/apps`.
- A banner (a picture) covers the boot messages from about 4 s into boot until the launcher's
  first screen is ready, about 26 s in. The initramfs brings the LCD up early for it. A round
  picture in front spins like a loading icon, so you can see the boot is still going. Holding Esc
  shows the console underneath at any time, which helps if boot seems stuck.
- **Ctrl+C** (or **Shell** in the menu) leaves the launcher for the command line. Type `vibe` to
  get it back. Esc, q and Backspace do nothing on the launcher's main screen.
- `exit` logs out, and the screen logs straight back in to the launcher.
- For a password prompt instead, turn off **Settings → System → Log in automatically**. The
  launcher still opens after you log in.
- **One app at a time:** the device is small, so nothing an app starts outlives it. When you
  leave an app (Esc, Home or a crash), the launcher ends whatever the app left running, so music
  stops when you leave a music app. Ctrl+Z doesn't park an app in the background either.

### Keyboard

- **Sym + key** types the blue legends. **Fn + key** types the orange ones (F1–F12, arrows on
  F/Z/X/C, Home/End/PgUp/PgDn, media, brightness, volume).
- **Tap** Sym, Fn or Shift to apply it to the next key only. **Hold** it to keep it active.
  **Tap twice** to lock it. The key LEDs show which layer is active, and blink while one is locked.
- **Hold Esc** (about 0.7 s) is **Home**: it closes the app in front and goes back to the
  launcher, also from the shell.
- **Hold Tab** is **Lock**: the screen goes off and every key of every keyboard does nothing, so
  nothing types in a pocket. Hold Tab again to unlock. A plain tap of Esc or Tab works as usual;
  it is sent when you let go of the key.
- **External USB or Bluetooth keyboards** are handled the same way. Hold Esc and Hold Tab work
  on them, Lock locks every keyboard, their volume and brightness keys do what Fn does on the
  built-in one, and their left Shift is a one-shot too.
- In the TUIs, **f/x** (or k/j) move up/down and **z/c** (or h/l) move left/right, so you rarely
  need Fn.
- Lists aren't numbered. When one is longer than the screen, an arrow at its top or bottom edge
  says there is more that way, and the bottom bar shows where you are (5/14).

### Settings

Open **Settings** from the launcher, or run `vibe settings`.

| Page | What's there |
|---|---|
| Display | Colour theme, brightness, screen timeout, console font, and where the screen shows: the LCD, HDMI, or both (the LCD mirrored onto HDMI) |
| Sound | Volume, speaker, mic gain, headset mic wiring, test tone, record and play back |
| Network | Wi-Fi, saved networks and their preferences, Xfinity WiFi, Wi-Fi country, Bluetooth, SSH, Tailscale, hostname |
| Ports & USB | Grove port mode and 5 V, EXT header 5 V, HAT pins, USB devices, I2C scan |
| Hardware | Battery, motion sensor, camera, IR receiver, key LED test, board info |
| Date & time | Time zone, network time, the RTC |
| System | Log in automatically, app logs, software updates, disk and memory, keyboard layers, reboot, power off |
| Share apps | Export and import app packs ([below](#sharing-apps)) |

### Wi-Fi

Wi-Fi tries hard to stay online, because Claude on the device needs the network.

- **Bring your networks over once** with `tools/wifi-export.py` on the PC. It sends them over
  SSH, and `--list` shows what it would send, without the passwords.
  - `python tools/wifi-export.py` copies this Windows PC's networks, read from Windows' own Wi-Fi
    service.
  - `python tools/wifi-export.py --phone` copies an Android phone's saved networks over ADB
    (Wireless debugging). The phone needs no root and no app. The tool needs a JDK and the
    Android SDK (build-tools and one platform) to build its small phone helper.
  - Send the phone first: when both know a network, the first one sent wins.
- **Each saved network has a preference** (high, normal, low), set in **Settings → Network →
  Saved networks**. The vibed daemon moves to a more preferred network when one comes into
  range, which NetworkManager doesn't do by itself. It steps off open networks stuck behind a
  sign-in page. A network you pick by hand is left alone. This hasn't been tested on the road yet.
- **xfinitywifi is the last resort** (**Settings → Network → Xfinity WiFi**). With your Xfinity
  ID saved, the Cardputer joins Xfinity's open hotspots when no saved network is in range, and
  fills in the sign-in page itself. It sends the password only over HTTPS to Xfinity's own
  servers, and keeps its MAC address fixed so Xfinity remembers it. It hasn't met a real
  Xfinity sign-in page yet: each step goes to vibed's journal
  (`journalctl -u vibed | grep -E 'wifi|portal'`), so the first visit may need a fix.
- **Reach it from anywhere with Tailscale** (**Settings → Network → Tailscale**). Sign in there
  with the same Tailscale account as your PC: the page shows a link to open on your phone. Then
  `ssh` and `scp` to the Cardputer by its hostname work wherever it is. Tailscale is off until you
  sign in. It leaves the Cardputer's DNS alone and uses about 26 MB of memory while on.

### Claude on the device

Open **Claude** from the launcher, or run `vibe claude`.

- The first run offers to install Claude Code and asks you to log in. Logging in over SSH is
  easiest: run `ssh -t <host> vibe claude`, then open the printed URL on your computer.
- It starts in your apps folder, `~/.local/share/vibe/apps`.
- Every session already knows the device and how vibe apps work. The guide, the `vibe-app`
  skill and the default settings live in `/etc/claude-code/`.
- Ask for an app in plain words, for example "make a stopwatch with laps".
- Claude checks its apps with `vibe-preview`, which runs an app without the screen and prints
  each screen as text.
- When an app misbehaves, tell Claude ("rtttl crashed when I saved a tune"). It reads the app's
  log (see [App logs](#app-logs)), so you never copy an error off the small screen.
- Claude Code is heavy for 512 MB: a session uses about 195 MB.

### Android Auto

Open **Android Auto** from the launcher, or run `vibe androidauto`. The Cardputer becomes an
Android Auto head unit (car screen) for an Android phone, driven from the keyboard. It hasn't
met a real phone yet, so the first sessions may need fixes; its log (see
[App logs](#app-logs)) records each step.

- Set the side USB switch to **Host** and plug the phone into the USB-A port. The app switches the
  phone to Android Auto and shows its car screen. The first time, unlock the phone and accept
  Android Auto's prompts on it.
- It needs two downloads first. Its screen says which are missing, and Enter opens the menu that
  gets them. One is **ffmpeg**, the video decoder, from apt. The other is the **head-unit
  certificate**: the phone only talks to a head unit that presents a certificate issued for
  Android Auto. The app uses the one every open-source head unit uses,
  from the aasdk project at a fixed version, checked by its hash. It isn't part of this
  repository.
- The picture goes where the console is: the LCD, or HDMI in HDMI mode. In mirror mode the HDMI
  copy can't keep up with video, so use HDMI mode for a big screen. On the LCD the phone's
  800×480 picture is shrunk to 320×170. Raising **UI size (DPI)** makes the phone draw bigger
  text.
- Sound plays on the speaker, the headphones or a Bluetooth headset, and the phone's voice
  assistant hears the Cardputer's mic.
- The phone may charge from the Cardputer's battery while it's plugged in.

| Key | Does |
|---|---|
| arrows, f/x/z/c, k/j/h/l | move |
| Enter, Space | select |
| Esc, q, Backspace | back |
| Tab or `.` / `,` | rotary knob right / left |
| a | Android Auto home |
| m, n, p, v | media, navigation, phone, voice assistant |
| `[` `]` `/` | previous track, next track, play/pause |
| Ctrl+C or hold Esc | leave Android Auto |

Its **Settings** (Enter on its first screen) hold UI size (DPI), night mode (automatic
from 19:00 to 07:00, always day, or always night), driving restrictions (off by default: the
Cardputer can't tell whether it's moving), whether sound plays on the Cardputer or the phone,
the microphone, and the video decoder. The decoder is software by default; the hardware decoder
hasn't been tried on this board yet.

### Cast

Open **Cast** from the launcher, or run `vibe cast`, and the Cardputer becomes something a phone
can cast to. Plug it into a TV over HDMI and what you cast plays on the TV; with no TV it plays on
the Cardputer's own screen. It hasn't met a real phone yet, so the first casts may need fixes; its
log (see [App logs](#app-logs)) records each step.

- **YouTube:** on a phone on the same Wi-Fi, tap the cast button in the YouTube app and pick the
  Cardputer (it shows its hostname, or the name set in Cast's settings). Where the phone can't
  find it (hotel and hotspot Wi-Fi often hide devices from each other), press **t** for a TV code
  and enter it in the YouTube app under Settings > Watch on TV > Enter TV code. A phone linked
  either way keeps finding it.
  **Not working at the moment (December 2026):** YouTube's servers now refuse to link this kind of
  receiver, by the cast button or by TV code. DLNA apps aren't affected.
- **Other apps:** apps that cast to DLNA smart TVs, such as Web Video Caster and BubbleUPnP, see
  the Cardputer as a TV and can send it videos, music and photos.
- **It isn't a Chromecast.** The Cast button in most other apps, Google Photos, Chrome tabs and
  screen mirroring only work with devices that hold a key from Google, which only licensed
  devices have.
- **Plex's own app doesn't list it.** Since its 2025 redesign, Plex's cast button only offers
  Chromecasts and TVs that run Plex's own TV app. A Plex library still plays through DLNA:
  turn on the server's DLNA (Plex Settings > your server > DLNA > Enable the DLNA server), then
  in a DLNA app such as BubbleUPnP pick the server as the library and the Cardputer as the
  player. Plex sends the original files: H.264 plays in hardware (1080p included), HEVC
  doesn't decode fast enough.
- It plays with **mpv** and gets YouTube streams with **yt-dlp**. The first run offers to install
  any that are missing. When YouTube changes and videos stop starting, **Update yt-dlp** in its
  settings gets the newest release.
- Sound plays on the TV with the picture, or on the Cardputer (speaker, headphones or a Bluetooth
  headset), as its settings say.
- Between videos, the TV shows a "Ready to cast" screen with the name and any TV code.

| Key | Does |
|---|---|
| Space | pause / resume |
| ← / → | back / forward 10 s |
| ↑ / ↓ | volume |
| s | stop |
| t | show or hide the TV code |
| Enter | settings |
| Esc, q, Backspace | leave (asks first while something plays) |

Its **settings** hold the name phones see, where it plays (automatic: the TV whenever one is
connected), where the sound goes, the HDMI resolution (1280×720 by default) and renderer, the
highest YouTube quality (720p by default), YouTube and DLNA on or off, the volume, **Update
yt-dlp**, and **Forget linked phones**, which gives it a new YouTube identity.

### Command line

| Command | What it does |
|---|---|
| `vibe` | Opens the launcher. |
| `vibe <app>` | Runs an app directly, e.g. `vibe settings`. `vibe --list` lists them. |
| `vibe export …` / `vibe import …` | Shares apps as one-file packs ([below](#sharing-apps)). |
| `vibe-ctl …` | Hardware control from the shell, e.g. `vibe-ctl brightness 40`, `vibe-ctl volume +5`, `vibe-ctl battery`, `vibe-ctl grove-5v on`, `vibe-ctl console mirror`, `vibe-ctl wifi list`. `vibe-ctl --help` lists every command. |
| `vibe-preview [--root] <app> <keys…>` | Runs an app without the screen and prints each screen as text. `--root` is for apps that run as root, like Settings. |

## Writing and sharing apps

### Writing an app

An app is one Python file (standard library and curses only) in `~/.local/share/vibe/apps`.
There is no build step: save the file and it shows up in the launcher. For example,
`~/.local/share/vibe/apps/hello.py`:

```python
"""Says hello."""
TITLE = "Hello"
from vibe import tui, board
tui.run(lambda ui: ui.menu("Hello", [
    tui.Slider("Brightness", board.get_brightness, board.set_brightness, 1, 100, 5),
    tui.Action("Wave", lambda: ui.message("Hi", "Hello from the Cardputer!")),
]))
```

Optional constants at the top of the file set the launcher entry: `TITLE`, `DESCRIPTION`, `ROOT`
(runs it with sudo) and `HIDDEN` (keeps it out of the menu). An app in your folder with the same
name as a system app replaces it.
The `vibe` kit in `/opt/vibe/lib/vibe/` has the UI kit (`tui`) and the hardware helpers
(`board`, `audio`, `battery`, `imu` and more). `pydoc3 vibe` lists them, and
`/etc/claude-code/.claude/skills/vibe-app/SKILL.md` documents the API.

### App logs

Every app keeps its own log in `~/.local/share/vibe/logs/<app>.log`, with nothing to set up. It
holds crashes and errors with the traceback, the screen you saw and your last few steps. If an
app crashes, the launcher says so. **Settings → System → App logs** shows the logs on the device.

### Sharing apps

An app pack is one `.pyz` file holding one or more apps.

- Make one under **Settings → Share apps**, or with `vibe export <app>…` or `vibe export --all`.
  Packs are saved in `~/vibe-packs`.
- Install one from **Settings → Share apps → Import**, or with `vibe import <file or URL>`. You
  can install all its apps or pick some. The import page looks in `~/vibe-packs`, your home
  folder, `~/Downloads` and USB drives mounted under `/media` or `/mnt`.
- **On a Cardputer without VibeCardZero**, such as M5's own image, run `python3 <pack>.pyz`. It
  installs the apps, the `vibe` kit (in `~/.local/share/vibe/lib`) and the `vibe` launcher (in
  `~/.local/bin`). There is no Settings app there, so the launcher's own menu has **Share apps**.
  Apps that only use the screen and keyboard are the safe bet there, because M5's OS sets up the
  hardware differently.
- A pack holds each app's file and the `_helper.py` modules it imports. Data an app keeps
  elsewhere stays behind. Apps run as you, so only install packs from people you trust.

## Hardware support

M5's image copies about eight custom kernel modules into one fixed kernel version, then pins the
kernel so updates don't break the display, keyboard and audio. That pin is what makes `apt
upgrade` report held or broken packages. VibeCardZero keeps the kernel stock: mainline drivers
and device-tree overlays, DKMS for the rest, and userspace Python where no driver is needed.

| Hardware | How VibeCardZero drives it | Survives kernel updates |
|---|---|---|
| LCD (ST7789V3, SPI) | mainline `panel-mipi-dbi` + `/lib/firmware/vibe-lcd.bin` | yes, in-kernel |
| Keyboard (TCA8418) | mainline `tca8418_keypad`; Sym/Fn layers in **keyd** (`/etc/keyd/vibe.conf`) | yes, in-kernel |
| RTC (RX8130) | mainline `rtc-ds1307` | yes, in-kernel |
| HDMI | stock `vc4` driver | yes, in-kernel |
| Camera (IMX219), IR rx/tx, USB OTG | stock Pi overlays | yes, in-kernel |
| Audio (ES8389 + AW8737A amp + jack) | mainline codec and amp drivers, built by **DKMS** | yes, rebuilt automatically |
| Wi-Fi and Bluetooth (CYW43439) | stock `brcmfmac`, plus a small **DKMS** module that works around a firmware bug that made WPA3 joins slow | yes, rebuilt automatically |
| I/O expander M5IOE1 (backlight, key LEDs, 5 V rails, muxes) | Python over I2C (`vibe.m5ioe1`) | no kernel code |
| Fuel gauge (BQ27220) | Python over I2C (`vibe.battery`), M5's cell profile | no kernel code |
| IMU (BMI270 + BMM150) | Python over I2C (`vibe.imu`), Bosch config blob | no kernel code |
| Power switch, key LEDs, headphone jack, screen timeout, HDMI hot-plug, Wi-Fi roaming | `vibed` daemon | no kernel code |

## Development

- **Setup steps live in `install.sh`.** People run it on a live Pi, and the image build runs it
  in its chroot with `--image`, so the two can't drift apart. A new package, file or system
  setting goes there, not in `build-image.sh`.
- **Push to a running device** instead of rebuilding: `tools/push-to-device.sh [ssh-host]` (from
  Git Bash or any Linux shell) copies `rootfs/` over SSH, then reloads systemd, udev, sysctl,
  keyd and vibed, and rebuilds the initramfs when the boot banner changed. The default host is
  `cardputer` from `~/.ssh/config`. It needs passwordless sudo on the device. Overlays, panel
  firmware and the DKMS drivers' sources aren't pushed: copy the checkout to the device and run
  `sudo bash install.sh` there, which installs them and reboots.
- **Tests:**
  - `python3 tools/tui-smoke-test.py .` drives the UI kit in a 53×14 pseudo-terminal (Linux or
    WSL) and fails on any traceback.
  - `cat tools/key-layer-test.py | ssh cardputer 'sudo python3 - sym fn shift'` checks the
    Sym/Fn/Shift layers and the key LEDs with a simulated keyboard.
  - `cat tools/external-keyboard-test.py | ssh cardputer 'sudo python3 -'` checks Home, Lock and
    the media keys from a simulated USB keyboard. The screen goes dark for 2 s of it.
  - `python3 tools/androidauto-test.py` (Linux or WSL, needs `openssl`) runs the Android Auto app's
    protocol engine against a simulated phone. `--real-cert` also downloads the head-unit
    certificate and checks that it loads and completes a TLS handshake.
  - `python3 tools/cast-test.py` (Linux or WSL, online) runs the Cast app's receiver without
    the screen and acts as the phone: SSDP discovery, DIAL, a DLNA session, and a YouTube cast
    through YouTube's real servers. `--no-youtube` skips the part that needs the internet.
  - `python3 tools/splash-test.py` (Linux or WSL, needs `cc`) builds the boot animation's
    renderer and checks its frames. `--gif OUT` (needs Pillow) writes one cycle of it.
- **Boot banner:** `python tools/make-splash.py <picture>` (needs Pillow) crops and resizes any
  picture into `rootfs/usr/share/vibe/splash.png`, and `--emblem <picture>` makes the round one
  that spins on it (`splash-emblem.png`). Then push, or rebuild the image. For a still banner on
  a device: `sudo rm /usr/share/vibe/splash-emblem.png && sudo update-initramfs -u`.
- **Rules for code changes** are in `CLAUDE.md` at the root of the repository. The main ones:
  keep the kernel stock, never drop a peripheral, apps use only the Python standard library, the
  kit must still run on Python 3.11, and `vibe.__version__` goes up whenever the kit changes.
  Files stay LF.

### Building an image

Installing VibeCardZero doesn't need an image: the one-line install ends with the same system.
An image is for a card that's ready at first boot, with no install to wait for, or for a
release. Its first boot opens a setup wizard on the LCD for the user account, hostname, Wi-Fi
country, time zone, Wi-Fi and SSH.

On a Debian or Ubuntu host (WSL with Debian works):

```bash
sudo apt install qemu-user-static binfmt-support parted dosfstools e2fsprogs fdisk xz-utils \
                 device-tree-compiler python3 curl rsync initramfs-tools-core zstd
sudo build/build-image.sh     # writes out/vibecardzero-<date>.img.xz and a .sha256
sudo build/verify-image.sh    # offline checks, no boot needed; must end with ALL CHECKS PASSED
```

- `build-image.sh` downloads Pi OS Lite (cached and checksum-verified) and runs
  `install.sh --image` on it in a qemu chroot. Its work directory is `/root/vibe-build`.
  `build/config.env` (copied from `config.env.example`) presets the hostname, Wi-Fi country and
  time zone.
- `verify-image.sh` also takes a mounted root filesystem instead of an image, to check a live
  install.
- After changes to only `rootfs/`, `hw/overlays`, `hw/display` or `hw/dkms`,
  `build/refresh-image.sh` copies them into the newest image in `out/`, which is much faster. It
  never runs apt, so new packages need a full build.
- On Windows, run the scripts in WSL from Git Bash, not PowerShell, which mangles `$(...)` in
  `wsl.exe` command lines:
  `MSYS_NO_PATHCONV=1 wsl.exe -d Debian -u root -- bash /mnt/c/<path-to-repo>/build/build-image.sh`

## Repository layout

```
install.sh              turn stock Pi OS Lite into VibeCardZero: the one-line install, and the
                        image build's steps
art/                    the boot banner's source pictures
build/
  build-image.sh        full image build (runs install.sh --image in a chroot)
  refresh-image.sh      re-copy the vibe files into the newest image
  verify-image.sh       offline checks on a built image
  fetch-base.sh         download and verify the Pi OS Lite base image
  inspect-base.sh       print the parts of the base image the build depends on
  config.env.example    build options (hostname, Wi-Fi country, time zone)
hw/
  overlays/             device-tree overlays: vibe.dts (core), vibe-audio.dts
  display/              LCD init sequence, compiled to panel-mipi-dbi firmware
  dkms/vibe-audio/      ES8389 codec and speaker amp, mainline sources built by DKMS
  dkms/vibe-wifi/       fix for slow WPA3 joins, built by DKMS
  firmware/             Bosch BMI270 config blob (BSD-3-Clause)
  boot/                 config.txt additions
rootfs/                 files copied into the image as they are
  opt/vibe/lib/vibe/    the vibe kit: tui, theme, board, m5ioe1, i2c, battery, imu, audio,
                        console, mirror, splash, status, wifi, portal, apps, launcher, home,
                        log, share
  opt/vibe/apps/        settings.py, firstboot.py, claude.py, androidauto.py, cast.py
  opt/vibe/src/         vibe-spin.c: the boot animation's renderer, compiled on the device
  usr/local/bin/        vibe (launcher), vibe-ctl, vibe-preview
  usr/local/sbin/       vibed (hardware daemon), vibe-getty (tty1 autologin)
  etc/claude-code/      what Claude knows on the device: CLAUDE.md, vibe-app skill, settings
  etc/keyd/             keyboard layers, Home and Lock
  etc/initramfs-tools/  the early boot banner and animation
  etc/systemd/, etc/udev/, etc/profile.d/, ...   units, device rules, the tty1 launcher hook
  usr/share/vibe/       the boot banner picture and emblem
  usr/lib/systemd/system-shutdown/   vibe.shutdown: outputs off at power-off
tools/
  push-to-device.sh     copy rootfs/ onto a running device over SSH
  wifi-export.py        one-time Wi-Fi import from a Windows PC or an Android phone
  android/WifiDump.java   its phone-side helper
  make-splash.py        make the boot banner and its emblem from pictures
  mkpanelfw.py          compile the LCD init sequence into firmware
  fetch-bmi270-config.py  extract Bosch's BMI270 config blob
  tui-smoke-test.py, key-layer-test.py, external-keyboard-test.py,
  androidauto-test.py, cast-test.py, splash-test.py   tests
```

## Credits

Hardware details come from M5Stack's GPL BSP
([m5stack-linux-dtoverlays](https://github.com/m5stack/m5stack-linux-dtoverlays)), M5's image
build ([CardputerZero/pi-gen](https://github.com/CardputerZero/pi-gen)) and the CardputerZero
schematic. The keyboard legends come from M5's keymap and product photos. The BMI270 config blob
is Bosch's, under the BSD-3-Clause license in `hw/firmware/bmi270-config.LICENSE`.
