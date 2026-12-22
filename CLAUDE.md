# VibeCardZero: notes for coding agents

This repository builds **VibeCardZero**, a custom OS for the M5Stack CardputerZero (Raspberry Pi
CM0, BCM2837/RP3A0, 512 MB RAM), as an image or as a one-line install on Raspberry Pi OS Lite.
README.md has the user-facing docs; this file holds the project rules and the context behind them.

## Goals and rules

- **This repo is public, so nothing personal goes in it:** no names, emails, hostnames, addresses,
  networks, accounts, devices or pictures. Such notes go in `CLAUDE.local.md`, which git ignores.
  Personal apps go in the apps repo, VibeCardZero-Apps.
- **Apps outside the OS live in a separate repo, VibeCardZero-Apps** (the Android Auto head unit and
  the Cast receiver among them). The OS ships only `settings.py`, `firstboot.py` and `claude.py` in
  `/opt/vibe/apps`.
- **The OS keeps the udev rule that lets users reach USB devices** (`90-vibe.rules`: every non-hub
  USB device is plugdev 0664), for apps such as Android Auto. `push-to-device.sh` re-triggers USB so
  a device that is already plugged in gets it.

- **Long-term goal: a "VibeOS".** A coding agent drives the OS, and apps are written and rewritten
  in place with no compile step. Keep the weak hardware in mind: 512 MB of RAM and four Cortex-A53 cores.
- **Full CardputerZero hardware support is the point of the project.** Never drop or stub out a
  peripheral to make something simpler.
- **Boot to the vibe launcher, a text TUI, with a shell one Ctrl+C away.** There is no M5
  launcher and no graphical UI. Settings live in TUI apps.
  - tty1 logs in by itself: `getty@tty1.service.d/vibe-autologin.conf` runs
    `/usr/local/sbin/vibe-getty`. Settings > System turns that off via
    `/var/lib/vibe/autologin.off`.
  - `/etc/profile.d/vibe.sh` opens `vibe` at the first prompt on tty1, once `~/.profile` has run.
  - **A boot banner hides the boot text** (decided 2026-11-22; later moved much earlier in the
    boot). The OS ships neutral artwork, drawn from simple shapes (sources
    `art/splash-source.png` and `art/emblem-source.png`). It lives on
    tty8: while tty8 is in front, the kernel and systemd messages on tty1 stay unseen.
    - Stage 1, the initramfs, about 4 s into boot (`scripts/local-bottom/vibe-splash`). The
      real system only loads the LCD driver about 17 s in, so the initramfs carries it, its
      firmware and the banner as raw RGB565 (`hooks/vibe-splash`). Right after the root
      filesystem is mounted, it brings tty8 to the front and sets up the M5IOE1 as
      `board.init` does. Then it loads the driver, draws, unblanks, and turns the backlight on
      at the saved brightness. `board.init` later leaves a running backlight alone, so there is
      no flicker. `dmesg | grep vibe-splash` shows each step.
    - Stage 2, `vibe-splash.service` (`vibe.splash`), once systemd starts units, about 11 s
      in. The service puts tty8 in
      graphics mode, so fbcon draws nothing, and redraws `/usr/share/vibe/splash.png` on tty1's
      framebuffer whenever that changes or gets drawn over.
    - A framebuffer must be unblanked once drawn. fbcon would normally switch the panel on, but
      not in graphics mode. The first version left the LCD dark until the launcher, which made
      the banner only flash.
    - **The emblem spins on it** (decided 2026-12-22): a round emblem
      (`art/emblem-source.png`, made by `tools/make-splash.py --emblem`), one turn like
      a loading icon, motion-blurred, with speed lines, then a rest upright (the "lines" look,
      more blur and a longer rest were chosen over the first tries).
      `rootfs/opt/vibe/src/vibe-spin.c` draws the rows the emblem's 166 px square covers, because
      Python is too slow for it;
      `vibe.splash` draws the rest. The blur is running sums in polar coordinates, so its length
      costs nothing. The streaks are a table at the top of the C file, so another style is a few
      numbers.
      - The initramfs hook compiles it to `/usr/local/libexec/vibe-spin` on every
        `update-initramfs`, which every install and update path runs.
      - Stage 1 starts it with `--early`. It stops by itself once tty8 isn't in front or the
        picture has been drawn over for 1 s. The service takes over with the same epoch, so
        nothing jumps. `vibe.console` doesn't clear the screen it moves the consoles to while
        the banner covers it: that left the LCD black for 0.3 s, 15 s into boot.
        The script waits (0.5 s at most) until it has opened everything and filled in its
        pidfile: init moves `/dev`, `/sys` and `/run` away right after. It must never create a
        file itself: one appearing while run-init empties the old root makes run-init fail, and
        nothing boots (found in review, reproduced in a rehearsal).
      - At a handover both are killed before `VT_RELDISP`, so the emblem never lands on the
        launcher. `vibe.console` ends the early one before it clears the LCD.
      - `tools/splash-test.py` checks its frames; `--gif` shows one cycle.
    - The initramfs has to be rebuilt when the picture or these pieces change.
      `tools/push-to-device.sh` does it when their checksum changes; the build and
      `refresh-image.sh` always do.
    - A user's own pictures go in `/etc/vibe/splash.png` and `/etc/vibe/splash-emblem.png`. They
      win over the ones in `/usr/share/vibe/` and survive updates; run `sudo update-initramfs -u`
      after changing them. An empty `/etc/vibe/splash-emblem.png` means no emblem.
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
  - **Boot time** (made faster 2026-12-22): the launcher is up about 26 s
    after the kernel starts, down from 45 s. What made the difference, measured on the device:
    - Logins no longer wait for the network (8 s of NetworkManager).
      `systemd-user-sessions.service` replaces Debian's unit whole, because a drop-in can't take
      an `After=` away. Don't put NetworkManager or network.target in the `After=` of anything
      tty1's login waits for; `vibe-firstboot.service` counts, even when its condition skips it.
    - `vibe-ssh-close.service` makes up for that at shutdown: it ends SSH sessions while the
      network is still up, or the other end can hang.
    - cloud-init (7 s before sysinit.target) turns itself off once its first boot went without
      errors: `vibe-cloud-init-off.service` writes `/etc/cloud/cloud-init.disabled`. Imager's
      settings need that first boot, so an image must never ship with the file.
      `cloud-final.service` is replaced whole too: Debian's waits for multi-user.target, so for
      the wizard, and Imager's "enable SSH" runs in it.
    - getty@tty1 is `Type=simple`: Debian's `idle` waited its full 5 s every time.
    - Fixed swap sizes (`/etc/rpi/swap.conf.d/50-vibe.conf`), the same as the automatic ones:
      working them out took 2 s in a generator, when nothing else can run, and more later.
    - The wizard was `After=cloud-init.target`, which is itself after multi-user.target: a cycle,
      which systemd broke by dropping the wizard's job. Look for "ordering cycle" in the journal
      after changing any unit's order.
    - systemd's status lines are switched off by signal (SIGRTMIN+21) while the wizard or the
      launcher is up, but systemd 257 prints failures regardless (`manager_should_show_status`
      ignores the override). A unit that fails while booting offline lands on the screen.
    - What is left: the kernel and initramfs 7 s, generators 2 s, the check of `/boot/firmware`
      2.4 s (kept, it protects the boot partition), and from login to the launcher's first screen
      about 8 s, while NetworkManager and Bluetooth start on the same four cores.
    - Wi-Fi took 28 to 106 s to connect, because of the WPA3 bug under Networking.
  - The launcher's main screen ignores Esc, q and Backspace (`ui.menu(back=False)`). Only Ctrl+C
    or its Shell item leave it. `ui.shell` sits out SIGINT while a command runs, so Ctrl+C in an
    app (or in Claude) never takes the launcher down with it.
  - The keys carry hold legends, which are honoured (decided 2026-11-20).
    Both use keyd `timeout(..., 700, ...)`, so a tap of Esc or Tab is sent on release.
    - **Hold Esc = Home.** keyd runs `vibe-ctl home` (`vibe.home`, which logs to the
      journal as `vibe-home`). It acts only on the foreground job of tty1, not on jobs
      suspended with Ctrl+Z.
    - Home from the launcher ends the open app: SIGTERM, deepest processes first, and
      SIGKILL after 1.5 s. `vibe.apps` turns SIGTERM into SystemExit, so curses cleans up
      and the log gets its end line. The launcher reads `/run/vibe/home` and doesn't report
      the app as crashed.
    - Home from the shell ends its command, then interrupts the prompt. The shell's
      `__vibe_home` (profile.d) then opens the launcher.
    - Home stops only the app's processes that are still on a terminal. Detached ones
      (setsid, like a music app's mpv) are left to the app's own `finally`, then to the
      launcher's cleanup. That way that app can quit mpv and save its queue first.
    - **Hold Tab = Lock.** keyd toggles a `[locked]` layer that maps every key keyd knows to
      `noop`, on every keyboard (the list is `/etc/keyd/vibe-locked`, from `keyd list-keys`).
      vibed sees `+locked` / `-locked` in `keyd listen`, then turns the backlight off (HDMI
      to sleep) and back on.
    - A new `keyd listen` connection replays the active layers, so vibed stays in sync
      after a restart. keyd's key name is `leftcontrol`, not `leftctrl`.
    - **keyd takes every keyboard** (`[ids] *`, the IR receiver excluded first), since 2026-11-28:
      so Hold Esc and Hold Tab are usable from any keyboard. External keyboards'
      volume and brightness keys run the same `vibe-ctl` commands as Fn. All keyboards share one
      keyd state: one Lock, shared key LEDs, and the left Shift of each is a one-shot too. Right
      Shift has a layer of its own (`rshift`): on keyd's default `shift` layer, Left Shift pressed
      while it was held was the double tap, and caps lock stuck on. Apps that
      need real press/release must read the evdev device named `keyd virtual keyboard`, never
      `tca8418` or a particular keyboard: every keyboard's keys arrive there. keyd sends both
      Shifts out as Left Shift. Check with `tools/external-keyboard-test.py`, a simulated USB
      keyboard and media-key device (the screen goes dark for 2 s of it).
    - keyd only takes what it counts as keyboards: the digits and Q-Y, or a Brightness Up key.
      A keyboard's media keys often come from a separate device ("Consumer Control") that it
      leaves alone. vibed reads every input device, so it handles the volume and brightness
      keys of those (not while locked). It never sees them twice: keyd grabs the devices it
      takes and swallows the keys it binds. Power and sleep keys on such a device still reach
      logind, locked or not.
    - With every keyboard behind keyd, a hung keyd takes them all; SSH is the way in then.
  - Menus don't number their items, and digits do nothing in them (decided 2026-11-22: lists
    had grown past 9). A list longer than the screen shows ▲/▼ at its edges (`ui.scroll_marks`;
    Terminus draws them as its ↑/↓ glyphs) and its position on the bottom bar (`frame(more=)`).
  - **The top bar shows the network in use**, before the battery (decided 2026-12-06: whether
    the device is connected, and through which interface, at a glance).
    - `wifi`, `eth`, `usb`, `bt`, `cell` or `vpn`: the interface of the default route, from /proc
      and /sys with no subprocess (`status.network()`). `offline` when there is no route.
    - `?` after it (`wifi?`) when NetworkManager's check finds no internet or a sign-in page.
      vibed publishes `connectivity` from the `nmcli monitor` it already runs for the Roamer.
    - NM says `none` from a disconnect until its first check on the next network, so `none` with
      a route counts as unknown: otherwise every join or roam flashed `wifi?`.
  - **One app at a time** (decided 2026-11-20: this machine is rather weak).
    - The launcher is a child subreaper (`prctl`), so whatever an app detaches is
      re-parented to it.
    - After every app, `home.end_leftovers()` ends everything still below the launcher.
      Root leftovers are ended through `sudo -n kill`.
    - `ui.shell` runs commands as the terminal's foreground job in their own process group.
      A stop (Ctrl+Z, or ncurses' SIGTSTP handler) is answered with SIGCONT.
    - The launcher's menu has a no-op SIGTSTP handler.
    - Before this, Ctrl+Z in Claude froze the app and the launcher together. A second
      launcher was then running in front, and the suspended Claude held about 190 MB of swap.
    - A music app's "Keep playing after exit" setting was removed for this: it now always quits
      mpv on exit.
- **Keep the kernel stock and upgradable.** Use mainline drivers plus device-tree overlays, and do
  the rest through DKMS or userspace Python. Never pin the kernel or copy `.ko` files into
  `/lib/modules/<ver>/extra`. That is what M5's image does, and it is why its `apt upgrade` breaks.
- **Apps use only Python 3 stdlib and curses**, with one file per app. App metadata is module
  constants: `TITLE`, `DESCRIPTION`, `ROOT`, `HIDDEN`. The shared kit lives in
  `rootfs/opt/vibe/lib/vibe/` (tui, board, m5ioe1, battery, imu, audio, console, mirror, theme,
  apps, launcher, share, log).
- **Every app keeps its own log** (`vibe/log.py`): `~/.local/share/vibe/logs/<app>.log`. Decided
  2026-11-17: bugs get fixed on the device by asking Claude, and copying text off the small screen
  is hard.
  - `tui.run` starts the log. `vibe` runs apps through `python3 -m vibe.apps APP.py`, so syntax
    and import errors are logged too.
  - It records runs, crashes, `ui.guard` errors, warning dialogs shown inside an `except` (with
    the traceback), failed menu values, the screen and recent steps, and stderr.
  - Existing apps get all this with no edits. Keep it working when you change `tui`, `apps` or
    the launcher. Never log typed text: it may be a password.
- **Everything is named vibe / VibeCardZero.** Decided 2026-11-29: the OS is
  VibeCardZero, and the kit (`vibe`), paths (`/opt/vibe`, `~/.local/share/vibe`,
  `/var/lib/vibe`), commands (`vibe`, `vibe-ctl`, `vibe-preview`, `vibed`), units, overlays and
  images all say vibe. Never bring a czero name back for something new.
  - Until then everything was czero / czero-os; only the launcher had been renamed, from
    `czero` to `vibe`, on 2026-11-17. `/usr/local/bin/vibe` only wraps `vibe/launcher.py`.
  - **Old names keep working,** because devices and apps from before exist (some apps live only on
    a device):
    - `rootfs/opt/vibe/lib/czero/` is a shim: `import czero` and `czero.tui` give the very same
      module objects as `vibe` and `vibe.tui`.
    - `/opt/czero`, `czero-ctl` and `czero-preview` are links to the new ones, and udev still
      makes `/dev/input/czero-keyboard`.
    - App packs and Wi-Fi bundles made with the old names are still accepted.
  - **`vibe-migrate`** (`/usr/local/sbin`) moves an old system across: old units off and gone,
    old copies of renamed configs removed, `/var/lib/czero`, `/etc/czero`, `/var/log/czero` and
    each user's `~/.local/share/czero` moved, with links left at the old paths, and each user's
    Claude Code project folder renamed with it. The old `/opt/czero` is moved to
    `/var/backups/czero-opt-*`, and apps that only existed there go to `/opt/vibe/apps`.
    It also gives Android Auto and Cast, which were system apps until 2026-12-22, to each user as
    apps of their own, copied as that user because the folder is theirs.
    `install.sh` and `push-to-device.sh` run it.
  - It leaves the boot path alone (old overlays, `czero-lcd.bin`, the czero-audio DKMS module),
    since the old config.txt still uses them. `install.sh` switches the config.txt block and
    removes them after. So the first update of an old device must be a run of `install.sh`;
    `push-to-device.sh` says so.
  - Some old strings must never change: the xfinitywifi profile's UUID comes from
    `"czero-os:xfinitywifi"` (a new one would orphan the saved profile).
- **App packs (`vibe/share.py`) must keep working on a stock M5 image.** A pack is a `.pyz`
  zipapp holding the apps, `pack.json` and a copy of the kit. Run as `python3 pack.pyz` on a
  device without `/opt/vibe/lib`, it installs the kit to `~/.local/share/vibe/lib` (plus a
  `vibe.pth` in the user site-packages) and a `~/.local/bin/vibe` wrapper.
  - So the kit must run on older Python too: M5's image may have 3.11, so no 3.12+ syntax.
  - **Bump `vibe.__version__` whenever the kit changes.** A pack only replaces an older kit.
  - New packs also carry the czero shim, as `compat/czero/__init__.py`: under `czero/` an old kit
    importing the pack would take it for its own kit and overwrite itself. The shim's
    `__version__` stays at 2026.11.29.2 or above, so old packs never write the old kit over it.
  - Share apps is in Settings, not on the launcher's main screen (decided 2026-11-17).
    Settings runs as root, so its Share apps item runs `python3 -m vibe.share` as
    `$SUDO_USER`. The launcher shows Share apps only when there is no Settings app, as on M5's OS.
- Technical choices are delegated when the goal is clear: decide, then explain the decision.

## Building (Windows host, WSL Debian 13)

Run the build scripts from Git Bash, not PowerShell, which mangles `$(...)` in `wsl.exe` one-liners:

```bash
MSYS_NO_PATHCONV=1 wsl.exe -d Debian -u root -- bash /mnt/c/<path-to-repo>/build/build-image.sh
```

| Script | What it does |
|---|---|
| `install.sh` | Every step that turns stock Pi OS Lite into VibeCardZero: packages, Tailscale, rootfs, overlays, firmware, DKMS, initramfs, config.txt/cmdline.txt, units. People run it on a live Pi (the README's one-liner); `build-image.sh` runs it in its chroot with `--image`. |
| `build/build-image.sh` | Full build. Downloads Pi OS Lite, mounts it, runs `install.sh --image` in a qemu chroot, and writes `out/vibecardzero-<date>.img.xz` plus `.sha256`. The work dir is `/root/vibe-build` inside WSL. |
| `build/refresh-image.sh [img]` | Fast path. Re-copies only the vibe files into the newest image. Use it after changes to `rootfs/`, `hw/overlays`, `hw/display` or `hw/dkms`. |
| `build/verify-image.sh [img.xz \| dir]` | Offline checks that run without booting. Must print `ALL CHECKS PASSED`. Add a check whenever you add a piece. A directory is an already-mounted root, such as a live install tested in a chroot. |
| `tools/tui-smoke-test.py` | Drives a TUI app in a 53x14 pty with scripted keys. |

**One-line install (`install.sh`, 2026-11-29):** anyone with a freshly flashed Pi OS Lite and
working Wi-Fi should end up with the same system as a full image.
- New setup steps go in `install.sh`, never in `build-image.sh`, so a live install and the image
  can't drift apart. `refresh-image.sh` and `push-to-device.sh` still keep their own copies of
  the file modes; keep those in step.
- A live install keeps the user, hostname, Wi-Fi and SSH from Imager, and writes
  `firstboot.done` so the wizard doesn't repeat them. It never purges kernels (one is running),
  and leaves tailscaled on if it already was.
- It detaches into a transient `vibe-install` unit (log in `/var/log/vibe-install.log`):
  the full upgrade can restart NetworkManager, and a `curl | bash` killed mid-dpkg would leave a
  broken system.
- The piped one-liner downloads `main` from GitHub, so it only sees what has been pushed.
- Re-running it is the update path. It replaces the config.txt block between its two markers
  (`hw/boot/config-vibe.txt`), so block changes reach updated devices too, and rebuilds the
  DKMS driver from the new sources.

**Claude on the device (the VibeOS layer):**
- Claude Code installs per user into `~/.local/bin/claude`. `/opt/vibe/apps/claude.py` installs
  it on first use and opens it in `~/.local/share/vibe/apps`.
- `rootfs/etc/claude-code/` holds what every on-device session knows:
  - `CLAUDE.md`: the device, its limits and the rules.
  - `.claude/skills/vibe-app/SKILL.md`: the app template, the tui and hardware API, the test loop.
  - `managed-settings.json`: allow-list, autoupdater off.
- **Keep these in sync** when you change `vibe.tui`, `vibe.board` or `vibe.audio` APIs.
- `vibe-preview <app> <keys>` (headless `tui`, triggered by `VIBE_KEYS`) is how an agent sees
  app screens. ROOT apps need `--root`, which managed settings make an "ask".
- Measured on the device (2.1.326):
  - About 155 MB RSS at startup and about 5 s to first draw. A logged-in interactive session
    sits near 195 MB.
  - A second `claude -p` alongside it works through zram, about 130 MB swapped, and answers a
    simple prompt in about 31 s.
  - Docs say 4 GB minimum, so watch for OOM. For background probes, set `oom_score_adj` to 1000
    so the user's session isn't the one killed.
  - Login and credentials are in `~/.claude/.credentials.json`.
- First real test (2026-11-16): on-device Claude built a working IR remote app (about 770 lines)
  from a plain request.

**Dev loop on a running device:** `tools/push-to-device.sh` (from Git Bash) copies `rootfs/` to the
Cardputer over SSH and reloads systemd, udev, sysctl, keyd and vibed. You don't need to rebuild the image.
- `cardputer`, the script's default host, is an SSH alias you set up in `~/.ssh/config`.
- Tailscale lets the alias reach a device away from its network (added 2026-11-23; without it,
  SD-card copies are the only other way in).
  - Git Bash can't resolve `.local` names. A MagicDNS name works, with `HostKeyAlias` if the host
    key is already filed under another name.
  - On the device it runs with `--accept-dns=false`, so it leaves the Wi-Fi Roamer's and the
    hotspot portal's DNS alone. tailscaled uses about 26 MB of RAM.
  - New images have it from Tailscale's apt source, with tailscaled off until
    **Settings → Network → Tailscale** signs in. `refresh-image.sh` never runs apt, so it doesn't
    add Tailscale to an older image, and `verify-image.sh` fails on such an image until there's a
    full build.
  - On a Windows PC use Tailscale for Windows. A first try inside WSL never finished signing in:
    its replies from the control server came back empty.
  - scp works over it too.
- Overlays, panel firmware and DKMS sources aren't pushed. On a device, copy the checkout over
  and run `sudo bash install.sh` there (it reboots); for an image, `refresh-image.sh`.

Gotchas:
- Files must stay LF. `.gitattributes` enforces this, and the build refuses CRLF.
- `verify-image.sh` needs `lsinitramfs` (initramfs-tools-core) in WSL. The initramfs starts with
  an uncompressed cpio of already-compressed modules (the LCD driver) ahead of the zstd one,
  and plain `zstd -dc` can't read that, so the banner check always failed without it.
- Windows Python's SSL store is broken. Run network tools such as `tools/fetch-bmi270-config.py` in WSL.
- Debian's keyd binary is `keyd.rvaiya`, with a symlink at `/usr/local/bin/keyd`. It has no `check` command.
- Themes (`vibe.theme`) are RGB. On the LCD console, `tui` loads them into the 16-colour palette
  (`ESC ] P`, with bright slots copied so bold text keeps its colour) and resets it (`ESC ] R`)
  on exit and before `ui.shell` commands. Over SSH, the nearest xterm-256 colours are used.
  The 8 stock console colours couldn't do muted themes, and bold black showed as dark grey,
  which made bar and selection labels hard to read (1.4 to 2.6:1).

## Hardware map

| Part | Bus/pin | Driven by |
|---|---|---|
| ST7789V3 LCD 320x170 | SPI0 CS0, DC GPIO25, row offset 35, MADCTL 0xA0 | `panel-mipi-dbi` + `/lib/firmware/vibe-lcd.bin` (from `hw/display/vibe-lcd.txt`) |
| TCA8418 keyboard | I2C1 0x34, IRQ GPIO27 | `tca8418_keypad`. Sym=F23 and Fn=F24, made into layers by keyd (`rootfs/etc/keyd/vibe.conf`) |
| RX8130 RTC | I2C1 0x32 | `rtc-ds1307` |
| ES8389 codec + AW8737A amp | I2C1 0x10, I2S; amp enable GPIO24, headphone detect GPIO17 | `everest,es8389` (mclk from BCLK) + `simple-audio-amplifier` via DKMS (`hw/dkms/vibe-audio`) |
| M5IOE1 I/O expander (PY32) | I2C1 0x4F | `vibe.m5ioe1` (userspace) |
| BQ27220 fuel gauge | I2C1 0x55 | `vibe.battery`. M5's 1750 mAh profile is RAM-only, and vibed re-applies it |
| BMI270 IMU + BMM150 mag | I2C1 0x68, mag on the aux bus | `vibe.imu` with Bosch's 8 KB config blob |
| Power slide switch | GPIO6, low = off | vibed via `gpiomon`. Not gpio-keys, which would share input id 0001:0001 with the keyboard |
| Grove mux | GPIO4, low = UART (GPIO14/15), high = I2C | `vibe.board` |
| IR rx / tx | GPIO13 / GPIO12 | stock `gpio-ir` / `gpio-ir-tx` overlays. Use `/dev/ir-rx` and `/dev/ir-tx` (udev names); the lirc numbers follow probe order |
| Camera | CSI | stock `imx219` overlay |
| Wi-Fi + Bluetooth (CYW43439) | SDIO, UART | stock `brcmfmac` + `vibe-wifi-fix` via DKMS (`hw/dkms/vibe-wifi`) |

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

The first image (`czero-os-20261116-0920`) has booted on hardware. It was a **Lite** model, which
has no IMU and no camera. Keep the IMU and camera code for the full model; a Lite unit can't test
it.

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
- headphone output (checked by ear).
- Bluetooth headsets, set up by hand on a device (2026-12-03) under czero names and
  brought into the repo on 2026-12-06:
  - BlueALSA (`bluez-alsa-utils`, `libasound2-plugin-bluez`) as A2DP source and HFP/HSP gateway,
    with a real-time IO thread (`bluealsa.service.d/vibe.conf`).
  - `vibe-bt-audio.service` follows `bluealsa-cli monitor` and writes `/run/vibe/bt-audio.conf`,
    which `/etc/asound.conf` loads, so ALSA "default" is the headset while one is connected.
  - Wi-Fi power save is off (`50-vibe.conf`): on the shared radio it starved the headset's audio.
  - Settings > Network > Bluetooth devices opens a `bluetooth.py` app in the user's apps folder
    (not in this repo), or bluetoothctl where there is none.
- HDMI (2026-11-17, tested at 1360x768, 16-bit `vc4drmfb`). Settings > Display > Show screen on
  offers three modes (`vibe.console`), all checked by eye:
  - built-in LCD: HDMI is cleared and goes into DPMS standby;
  - HDMI: the LCD is cleared and its backlight stays off;
  - both (mirror): `vibe-mirror.service` copies the LCD onto HDMI at 4x, centred. A full
    redraw takes about 45 ms, and it averages about 1% of one core.

  Always clear the screen the console leaves: an unmapped framebuffer keeps its last frame,
  which showed as a "ghost" of the UI. vc4 creates its framebuffer only when a monitor is
  first connected and keeps it after unplugging, so the DRM connector's `status` decides whether
  HDMI is in use.

  Hot-plug, as intended: an unplug never changes the saved mode. With no monitor the
  console is on the LCD, so the device is never blind, and a replug restores the saved mode.
  vc4 only notices a cable change at its ~10 s connector poll, which felt broken. So vibed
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
    /dev/fb0. `vibe.console` now does the ioctls on the target framebuffer and binds fbcon
    again (`/sys/class/vtconsole/*/bind`).
  - A rebind resets the console font, so it also restarts console-setup. udev re-applies on
    framebuffer removal too.
- Menus re-ran every status command on each keypress; values are now cached.
  - Moving the selection went from 0.4–0.75 s to 2 ms.
  - Settings pages read state files instead of running `timedatectl`, `hwclock` or `raspi-config`.
- `keyd reload` segfaults keyd 2.5.0. Always use `systemctl restart keyd`.
- Key LEDs now blink while a layer is locked by a double tap, as on M5's OS. vibed counts the
  stacked `+layer` / `-layer` lines from `keyd listen`. Check with `tools/key-layer-test.py`, a
  simulated keyboard that needs no one at the device.
- keyd used to grab the IR receiver as well, because `gpio_ir_recv` reports the same input id,
  0001:0001, as the keyboard. `[ids]` now excludes it by its keyd 2.5 fingerprint,
  `-0001:0001:57446152`. keyd tries the listed ids before `*`, so the exclusion wins.
  If the fingerprint changes, keyd just grabs the receiver again; the keyboard can't be lost.

Networking (2026-11-18):
- The device should be online wherever possible: it's what the VibeOS needs.
- **WPA3 joins took up to four tries of 18 s each** (fixed 2026-12-22):
  - The CYW43439 firmware (7.95.75) often puts garbage in the packet id of its "sent" event for
    the first SAE frame. brcmfmac then ignores the event and waits 4100 jiffies, 16 s, with
    wpa_supplicant stuck in the call; the access point gives up meanwhile. The kernel log says
    "TX Auth frame operation is timedout: status=8". Seen with kprobes on the driver.
  - It only began in September 2026: wpasupplicant 2.10-24+rpt3 made NetworkManager use WPA3 on
    mixed WPA2/WPA3 networks. No setting avoids it while keeping WPA3: Pi OS turns the firmware's
    own WPA3 off (`feature_disable=0x282000` in `/usr/lib/modprobe.d/rpi-brcmfmac.conf`), and
    wpa_supplicant 2.10 has no support for it. Linux 7.4's driver still has the same check.
  - `hw/dkms/vibe-wifi` puts the id right with two kprobes on the stock driver: joins take 0.9 s
    instead of 19 s, still with WPA3. A soft dependency in `/etc/modprobe.d/vibe-wifi.conf` loads
    it. In `/sys/module/vibe_wifi_fix/parameters`, `fixed` counts its corrections. When that stays
    at 0 over many WPA3 joins with `attached` at Y, the firmware or driver has been fixed and the
    module can go.
  - DKMS builds it only for rpi-v8 kernels up to 7.5 (`dkms.conf`): a failed DKMS build stops a
    kernel upgrade halfway, and a skipped one doesn't. Compare the driver's `cyw/core.c` before
    raising that.
- `vibe.wifi` covers saved networks, imports, preferences and the `Roamer` that vibed
  runs. NetworkManager never leaves a working connection for a better one, so the Roamer
  does that.
- New networks are written as keyfiles (0600) and loaded with `nmcli connection load`, so
  passwords never go on a command line. The keyfile writer was checked against NM 1.52's
  own parser (`nmcli --offline`).
- Networks come over once, with `tools/wifi-export.py` on the PC. Decided: a one-time import, not a
  page on the device that a phone opens.
  - Windows: wlanapi (`WlanGetProfile` with the plaintext-key flag, no admin needed), in
    memory. `netsh wlan export` lost a profile to a file-name clash.
  - Android (`--phone`): Android grants its ADB shell user READ_WIFI_CREDENTIAL, so no root.
    The tool builds `tools/android/WifiDump.java` with javac and d8, runs it once with
    `app_process` and deletes it. It calls `IWifiManager.getPrivilegedConfiguredNetworks`
    by reflection, filling the arguments in by type, since those change between versions.
  - Android 12+ keeps one entry per security type, plus WPA3 / OWE "auto-upgrade" twins;
    `wifi.from_android` merges them into one network per name.
  - With 100 or more saved networks, `saved()` takes about 0.36 s, nearly all of it nmcli.
- Xfinity: the open `xfinitywifi` network signs in through a web page, and Xfinity
  remembers a device by its MAC. So the fallback profile pins
  `cloned-mac-address=permanent`, and `vibe.portal` fills in the page.
  - The password goes only over verified HTTPS to xfinity.com / comcast.net / comcast.com.
  - A CAPTCHA is never answered.
  - A rejected password stops sign-ins until the ID or password is changed, so the
    account isn't locked.
  - The real portal's pages are unknown: the engine is generic (sign-in link, two-step
    ID then password, auto-submit pass-along forms) and logs each step to vibed's
    journal, so the first real hotspot visit may need a fix from that log.
  - The secure `XFINITY` SSID (802.1X) is skipped: reports say it's 5 GHz only, and the
    CM0 radio is 2.4 GHz only (checked with `iw list`: channels 1-11, 12-14 off with the
    US regulatory domain).

Open questions:
- BQ27220 AveragePower reads about 10x lower than V×I.

Still unverified:
- moving between saved networks, and the xfinitywifi sign-in (never tried with a real account);
- the headset mic (Line 2);
- the power switch;
- USB OTG;
- HDMI plugged in at boot.

Known gaps:
- The SR9900A USB Ethernet chip has no Linux driver.
- A Logitech Unifying receiver needs the side USB switch in Host mode. That issue is parked.
