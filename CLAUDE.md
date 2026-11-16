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

The first image has been built and passes `verify-image.sh`, but it **has not been booted on hardware yet**.
All of the following is unverified on the device:
- display orientation;
- backlight and M5IOE1 behaviour;
- whether the keyboard probes;
- keyd layers and the key LEDs;
- the power switch;
- ES8389 audio and headphone-jack naming;
- the battery profile;
- the IMU;
- USB OTG;
- HDMI console mapping;
- the first-boot wizard.

Known gaps:
- The SR9900A USB Ethernet chip has no Linux driver.
- The Logitech Unifying receiver needs the side USB switch in Host mode. That issue is parked.

The ADB device on the owner's LAN is a TV, not the Cardputer.
