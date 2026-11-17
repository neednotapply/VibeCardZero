# VibeCardZero: notes for coding agents

VibeCardZero builds **czero-os**, a custom OS image for the M5Stack CardputerZero (Raspberry Pi CM0,
BCM2837/RP3A0, 512 MB RAM). README.md has the user-facing docs; this file holds the project rules
and the context behind them.

## Goals and rules

- **Long-term goal: a "VibeOS".** A coding agent drives the OS, and apps are written and rewritten
  in place with no compile step. Keep the weak hardware in mind: 512 MB of RAM and four Cortex-A53 cores.
- **Full CardputerZero hardware support is the point of the project.** Never drop or stub out a
  peripheral to make something simpler.
- **Boot to the command line.** There is no M5 launcher. Settings live in TUI apps.
- **Keep the kernel stock and upgradable.** Use mainline drivers plus device-tree overlays, and do
  the rest through DKMS or userspace Python. Never pin the kernel or copy `.ko` files into
  `/lib/modules/<ver>/extra`. That is what M5's image does, and it is why its `apt upgrade` breaks.
- **Apps use only Python 3 stdlib and curses**, with one file per app. App metadata is module
  constants: `TITLE`, `DESCRIPTION`, `ROOT`, `HIDDEN`. The shared kit lives in
  `rootfs/opt/czero/lib/czero/` (tui, board, m5ioe1, battery, imu, audio, console).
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

**Dev loop on a running device:** `tools/push-to-device.sh` (from Git Bash) copies `rootfs/` to the
Cardputer over SSH and reloads systemd, udev, sysctl, keyd and czerod. You don't need to rebuild the image.
- The SSH host alias is `cardputer` (`cardputer.local`, user `neednotapply`, key `~/.ssh/cardputer_ed25519`).
- The owner chose passwordless sudo on the device: `/etc/sudoers.d/010_czero-nopasswd`.
- Overlays, panel firmware and DKMS sources still need `refresh-image.sh`, or a manual install plus a reboot.

Gotchas:
- Files must stay LF. `.gitattributes` enforces this, and the build refuses CRLF.
- Windows Python's SSL store is broken. Run network tools such as `tools/fetch-bmi270-config.py` in WSL.
- Debian's keyd binary is `keyd.rvaiya`, with a symlink at `/usr/local/bin/keyd`. It has no `check` command.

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
| IR rx / tx | GPIO13 / GPIO12 | stock `gpio-ir` / `gpio-ir-tx` overlays |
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

The first image (`czero-os-20261116-0920`) has booted on the owner's device.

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

Open questions:
- No IMU answers on any I2C bus. It is either not fitted on this unit or powered off.
- BQ27220 AveragePower reads about 10x lower than V×I.
- keyd also grabs `gpio_ir_recv`, which shares input id 0001:0001 with the keyboard.

Still unverified:
- headphone output and the headset mic;
- the power switch;
- USB OTG;
- HDMI console mapping.

Known gaps:
- The SR9900A USB Ethernet chip has no Linux driver.
- The Logitech Unifying receiver needs the side USB switch in Host mode. That issue is parked.

The ADB device on the owner's LAN is a TV, not the Cardputer.
