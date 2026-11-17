"""czero — CardputerZero hardware + UI toolkit (standard library only).

Modules
    board     backlight, key LEDs, 5 V rails, Grove/EXT port modes, persisted settings
    m5ioe1    raw access to the M5IOE1 I/O expander (I2C 0x4F)
    battery   BQ27220 fuel gauge (I2C 0x55)
    imu       BMI270 accel/gyro + BMM150 magnetometer (I2C 0x68)
    audio     volume, mute, speaker, mic routing (ALSA card "CardputerZero")
    console   which framebuffer (LCD or HDMI) the text console uses
    status    cached live status written by czerod (/run/czero/status.json)
    i2c       dependency-free I2C helper
    tui       curses UI kit sized for the 320x170 screen
    theme     colour themes (RGB palettes) used by tui; Settings > Display > Theme

Hardware cheat sheet (kernel side)
    display   /dev/fb-lcd (panel-mipi-dbi, 320x170 RGB565), console on tty1
    keyboard  /dev/input/czero-keyboard (TCA8418); layers by keyd: /etc/keyd/czero.conf
    rtc       /dev/rtc0 (RX8130)
    audio     ALSA card "CardputerZero"
    camera    rpicam-hello / rpicam-still (IMX219)
    ir        /dev/ir-rx (gpio-ir, GPIO13) and /dev/ir-tx (gpio-ir-tx, GPIO12) via ir-ctl
    ext spi   /dev/spidev0.1 (CS1 = GPIO7)
"""
__all__ = ["board", "m5ioe1", "battery", "imu", "audio", "console", "status", "i2c", "theme", "tui"]
