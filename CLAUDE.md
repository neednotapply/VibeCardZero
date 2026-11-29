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
  - **A boot banner hides the boot text** (the owner asked for it on 2026-11-22, with their
    tartan picture, `art/splash-source.webp`, and then asked for it much earlier). It lives on
    tty8: while tty8 is in front, the kernel and systemd messages on tty1 stay unseen.
    - Stage 1, the initramfs, about 4 s into boot (`scripts/local-bottom/czero-splash`). The
      real system only loads the LCD driver about 17 s in, so the initramfs carries it, its
      firmware and the banner as raw RGB565 (`hooks/czero-splash`). Right after the root
      filesystem is mounted, it brings tty8 to the front and sets up the M5IOE1 as
      `board.init` does. Then it loads the driver, draws, unblanks, and turns the backlight on
      at the saved brightness. `board.init` later leaves a running backlight alone, so there is
      no flicker. `dmesg | grep czero-splash` shows each step.
    - Stage 2, `czero-splash.service` (`czero.splash`), once systemd starts units, about 11 s
      in. Systemd's generators take 4 s, most of it cloud-init's. The service puts tty8 in
      graphics mode, so fbcon draws nothing, and redraws `/usr/share/czero/splash.png` on tty1's
      framebuffer whenever that changes or gets drawn over.
    - A framebuffer must be unblanked once drawn. fbcon would normally switch the panel on, but
      not in graphics mode. The first version left the LCD dark until the launcher, which made
      the banner only flash.
    - The initramfs has to be rebuilt when the picture or these pieces change.
      `tools/push-to-device.sh` does it when their checksum changes; the build and
      `refresh-image.sh` always do.
    - Loading the LCD driver early makes it DRM card0 and vc4 card1. Find cards by connector or
      driver, never by number.
    - The kernel won't switch away from a console in graphics mode unless a process manages it
      (`VT_PROCESS`). So the banner manages tty8 and agrees to every switch. The first try used
      plain graphics mode, and the device stayed stuck on the banner.
    - Handover: `tui` draws its first screen on tty1 behind the banner, then switches to it
      (`splash.handover()` in `UI.key`), so the launcher appears with no text in between.
      vibe-getty switches for a login prompt, vibe.sh when the launcher ends early, and Home
      always does. All of them go by tty8 being in front, so they work if only stage 1 ran.
      The banner gives up after 120 s, and stops for emergency mode and shutdown.
    - It holds tty1 open. getty@tty1 deallocates its console on start when it can, and a
      console reallocated behind tty8 would take tty8's font instead of Terminus 6x12.
  - The launcher's main screen ignores Esc, q and Backspace (`ui.menu(back=False)`). Only Ctrl+C
    or its Shell item leave it. `ui.shell` sits out SIGINT while a command runs, so Ctrl+C in an
    app (or in Claude) never takes the launcher down with it.
  - The keys carry hold legends, and the owner asked for them to be honoured (2026-11-20).
    Both use keyd `timeout(..., 700, ...)`, so a tap of Esc or Tab is sent on release.
    - **Hold Esc = Home.** keyd runs `czero-ctl home` (`czero.home`, which logs to the
      journal as `czero-home`). It acts only on the foreground job of tty1, not on jobs
      suspended with Ctrl+Z.
    - Home from the launcher ends the open app: SIGTERM, deepest processes first, and
      SIGKILL after 1.5 s. `czero.apps` turns SIGTERM into SystemExit, so curses cleans up
      and the log gets its end line. The launcher reads `/run/czero/home` and doesn't report
      the app as crashed.
    - Home from the shell ends its command, then interrupts the prompt. The shell's
      `__vibe_home` (profile.d) then opens the launcher.
    - Home stops only the app's processes that are still on a terminal. Detached ones
      (setsid, like YouTube Music's mpv) are left to the app's own `finally`, then to the
      launcher's cleanup. That way YouTube Music can quit mpv and save its queue first.
    - **Hold Tab = Lock.** keyd toggles a `[locked]` layer that maps every key keyd knows to
      `noop`, on every keyboard (the list is `/etc/keyd/czero-locked`, from `keyd list-keys`).
      czerod sees `+locked` / `-locked` in `keyd listen`, then turns the backlight off (HDMI
      to sleep) and back on.
    - A new `keyd listen` connection replays the active layers, so czerod stays in sync
      after a restart. keyd's key name is `leftcontrol`, not `leftctrl`.
    - **keyd takes every keyboard** (`[ids] *`, the IR receiver excluded first), since 2026-11-28:
      the owner wants Hold Esc and Hold Tab usable from any keyboard. External keyboards'
      volume and brightness keys run the same `czero-ctl` commands as Fn. All keyboards share one
      keyd state: one Lock, shared key LEDs, and their left Shift is a one-shot too. Right Shift
      has a layer of its own (`rshift`): on keyd's default `shift` layer, Left Shift pressed while
      it was held was the double tap, and caps lock stuck on. Apps that
      need real press/release must read the evdev device named `keyd virtual keyboard`, never
      `tca8418` or a particular keyboard: every keyboard's keys arrive there. keyd sends both
      Shifts out as Left Shift. Check with `tools/external-keyboard-test.py`, a simulated USB
      keyboard and media-key device (the screen goes dark for 2 s of it).
    - keyd only takes what it counts as keyboards: the digits and Q-Y, or a Brightness Up key.
      A keyboard's media keys often come from a separate device ("Consumer Control") that it
      leaves alone. czerod reads every input device, so it handles the volume and brightness
      keys of those (not while locked). It never sees them twice: keyd grabs the devices it
      takes and swallows the keys it binds. Power and sleep keys on such a device still reach
      logind, locked or not.
    - With every keyboard behind keyd, a hung keyd takes them all; SSH is the way in then.
  - Menus don't number their items, and digits do nothing in them (the owner, 2026-11-22: lists
    had grown past 9). A list longer than the screen shows ▲/▼ at its edges (`ui.scroll_marks`;
    Terminus draws them as its ↑/↓ glyphs) and its position on the bottom bar (`frame(more=)`).
  - **One app at a time** (the owner, 2026-11-20: "this machine is rather weak").
    - The launcher is a child subreaper (`prctl`), so whatever an app detaches is
      re-parented to it.
    - After every app, `home.end_leftovers()` ends everything still below the launcher.
      Root leftovers are ended through `sudo -n kill`.
    - `ui.shell` runs commands as the terminal's foreground job in their own process group.
      A stop (Ctrl+Z, or ncurses' SIGTSTP handler) is answered with SIGCONT.
    - The launcher's menu has a no-op SIGTSTP handler.
    - Before this, Ctrl+Z in Claude froze the app and the launcher together. A second
      launcher was then running in front, and the suspended Claude held about 190 MB of swap.
    - YouTube Music (device-only app) lost its "Keep playing after exit" setting and now
      always quits mpv on exit. The old file is backed up as `ytmusic.py.orig-20261120`.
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
- The SSH host alias is `cardputer` (user `neednotapply`, key `~/.ssh/cardputer_ed25519`). It goes
  over Tailscale, so it reaches the device at home or away (set up 2026-11-23, when the owner was
  away with it and SD-card copies were the only other way in).
  - The alias uses the MagicDNS name `vibecard`, with `HostKeyAlias vibecard.local`. Git Bash can't
    resolve `.local` names, and the host key is filed under that old name.
  - On the device it runs with `--accept-dns=false`, so it leaves the Wi-Fi Roamer's and the
    hotspot portal's DNS alone. tailscaled uses about 26 MB of RAM.
  - The owner's unit got it by hand, from Tailscale's install script. New images have it from
    the same apt source, with tailscaled off until **Settings → Network → Tailscale** signs in.
    `refresh-image.sh` never runs apt, so it doesn't add Tailscale to an older image, and
    `verify-image.sh` fails on such an image until there's a full build.
  - On the PC it is Tailscale for Windows. A first try inside WSL never finished signing in: its
    replies from the control server came back empty.
  - scp works over it too.
  - The owner renamed the device from `cardputer` to `vibecard` on 2026-11-17.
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
- The key LEDs can't be dimmed (tested 2026-11-19, firmware 0x01). The firmware drives them as
  plain GPIO through its mode registers 0xBD-0xBF: off, on, blink or fast blink.
  - It ignores writes to PWM1-3, the LED pins' channels, even with the pin set as an output.
  - 0xBC reads 7 and is read-only.
  - Dimming in software would mean hundreds of I2C writes a second on the keyboard's bus.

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
- Black LCD at boot, with the device otherwise fine (2026-11-19, no monitor attached).
  - The firmware can leave its boot framebuffer (simplefb, 720x480) as fb0, so the LCD is fb1.
  - vc4 removes fb0 when it loads, about 16 s into boot, and fbcon then drops every console
    to its dummy driver. A framebuffer that registers later doesn't take them back.
  - If the udev console move runs after that, the `con2fbmap` tool can't help: it only opens
    /dev/fb0. `czero.console` now does the ioctls on the target framebuffer and binds fbcon
    again (`/sys/class/vtconsole/*/bind`).
  - A rebind resets the console font, so it also restarts console-setup. udev re-applies on
    framebuffer removal too.
- Menus re-ran every status command on each keypress; values are now cached.
  - Moving the selection went from 0.4–0.75 s to 2 ms.
  - Settings pages read state files instead of running `timedatectl`, `hwclock` or `raspi-config`.
- `keyd reload` segfaults keyd 2.5.0. Always use `systemctl restart keyd`.
- Key LEDs now blink while a layer is locked by a double tap, as on M5's OS. czerod counts the
  stacked `+layer` / `-layer` lines from `keyd listen`. Check with `tools/key-layer-test.py`, a
  simulated keyboard that needs no one at the device.
- keyd used to grab the IR receiver as well, because `gpio_ir_recv` reports the same input id,
  0001:0001, as the keyboard. `[ids]` now excludes it by its keyd 2.5 fingerprint,
  `-0001:0001:57446152`. keyd tries the listed ids before `*`, so the exclusion wins.
  If the fingerprint changes, keyd just grabs the receiver again; the keyboard can't be lost.

Networking (2026-11-18):
- The owner wants the device online wherever possible: it's what the VibeOS needs.
- `czero.wifi` covers saved networks, imports, preferences and the `Roamer` that czerod
  runs. NetworkManager never leaves a working connection for a better one, so the Roamer
  does that.
- New networks are written as keyfiles (0600) and loaded with `nmcli connection load`, so
  passwords never go on a command line. The keyfile writer was checked against NM 1.52's
  own parser (`nmcli --offline`).
- Networks come over once, with `tools/wifi-export.py` on the PC. The owner asked for a
  one-time import, not a page on the device that a phone opens.
  - Windows: wlanapi (`WlanGetProfile` with the plaintext-key flag, no admin needed), in
    memory. `netsh wlan export` lost one of the owner's 26 profiles to a file-name clash.
  - Android (`--phone`): Android grants its ADB shell user READ_WIFI_CREDENTIAL, so no root.
    The tool builds `tools/android/WifiDump.java` with javac and d8, runs it once with
    `app_process` and deletes it. It calls `IWifiManager.getPrivilegedConfiguredNetworks`
    by reflection, filling the arguments in by type, since those change between versions.
  - Android 12+ keeps one entry per security type, plus WPA3 / OWE "auto-upgrade" twins;
    `wifi.from_android` merges them into one network per name.
  - Done on 2026-11-18: phone first (105 added), then the PC (14 more). There are 121
    networks now; `saved()` takes about 0.36 s, nearly all of it nmcli.
- The owner's phone is a Pixel 6a (Android 17), on ADB over Wi-Fi.
- Xfinity: the owner's phone signs in to the open `xfinitywifi` page, and Xfinity
  remembers a device by its MAC. So the fallback profile pins
  `cloned-mac-address=permanent`, and `czero.portal` fills in the page.
  - The password goes only over verified HTTPS to xfinity.com / comcast.net / comcast.com.
  - A CAPTCHA is never answered.
  - A rejected password stops sign-ins until the ID or password is changed, so the
    account isn't locked.
  - The real portal's pages are unknown: the engine is generic (sign-in link, two-step
    ID then password, auto-submit pass-along forms) and logs each step to czerod's
    journal, so the first real hotspot visit may need a fix from that log.
  - The secure `XFINITY` SSID (802.1X) is skipped: reports say it's 5 GHz only, and the
    CM0 radio is 2.4 GHz only (checked with `iw list`: channels 1-11, 12-14 off for the
    US).

Open questions:
- BQ27220 AveragePower reads about 10x lower than V×I.

Still unverified:
- moving between saved networks, and the xfinitywifi sign-in. The owner hasn't entered
  an Xfinity ID yet.
- the headset mic (Line 2);
- the power switch;
- USB OTG;
- HDMI plugged in at boot.

Known gaps:
- The SR9900A USB Ethernet chip has no Linux driver.
- The Logitech Unifying receiver needs the side USB switch in Host mode. That issue is parked.

The ADB device on the owner's LAN is a TV, not the Cardputer.
