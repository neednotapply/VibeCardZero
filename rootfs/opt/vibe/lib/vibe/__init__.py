"""vibe — CardputerZero hardware + UI toolkit (standard library only).

The kit was called `czero` until 2026-11-29. The sibling package czero/ keeps that name working
for apps written before the rename (it is the same modules, not a copy).

Modules
    board     backlight, key LEDs, 5 V rails, Grove/EXT port modes, persisted settings
    m5ioe1    raw access to the M5IOE1 I/O expander (I2C 0x4F)
    battery   BQ27220 fuel gauge (I2C 0x55)
    imu       BMI270 accel/gyro + BMM150 magnetometer (I2C 0x68)
    audio     volume, mute, speaker, mic routing (ALSA card "CardputerZero")
    console   where the text console is shown: LCD, HDMI, or the LCD mirrored onto HDMI
    mirror    copies the LCD onto HDMI, scaled up (vibe-mirror.service, in mirror mode)
    status    cached live status written by vibed (/run/vibe/status.json)
    i2c       dependency-free I2C helper
    tui       curses UI kit sized for the 320x170 screen
    theme     colour themes (RGB palettes) used by tui; Settings > Display > Theme
    apps      find apps and the command that runs them (python3 -m vibe.apps APP.py)
    log       every app's own log: ~/.local/share/vibe/logs/<app>.log
    launcher  the vibe launcher
    home      one app at a time, and Home (holding Esc): close the app, back to the launcher
    splash    the boot banner over the boot text, until the launcher's first screen, and the
              emblem spinning on it (vibe-spin, /opt/vibe/src/vibe-spin.c)
    share     app packs: export apps to one file, import them on another device
    wifi      saved networks, a one-time import from a PC or phone, preferences, xfinitywifi
    portal    sign-in pages (captive portals): detecting them, signing in to xfinitywifi

Hardware cheat sheet (kernel side)
    display   /dev/fb-lcd (panel-mipi-dbi, 320x170 RGB565), console on tty1
    keyboard  /dev/input/vibe-keyboard (TCA8418); layers by keyd: /etc/keyd/vibe.conf
              hold Esc = Home (vibe.home), hold Tab = lock (screen off, keys ignored)
    rtc       /dev/rtc0 (RX8130)
    audio     ALSA card "CardputerZero"
    camera    rpicam-hello / rpicam-still (IMX219)
    ir        /dev/ir-rx (gpio-ir, GPIO13) and /dev/ir-tx (gpio-ir-tx, GPIO12) via ir-ctl
    ext spi   /dev/spidev0.1 (CS1 = GPIO7)
"""
__all__ = ["board", "m5ioe1", "battery", "imu", "audio", "console", "status", "i2c", "theme", "tui"]

# Kit version, YYYY.MM.DD. App packs carry the kit to devices without VibeCardZero and only replace
# an older copy there, so bump this whenever the kit changes.
__version__ = "2026.12.22.1"
