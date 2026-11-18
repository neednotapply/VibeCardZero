#!/usr/bin/python3
"""CardputerZero settings: display, sound, network, ports, battery, sensors, time, system."""
TITLE = "Settings"
DESCRIPTION = "Display, sound, Wi-Fi, ports, battery, time, updates"
ROOT = True

import glob  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

sys.path.insert(0, "/opt/czero/lib")

from czero import audio, board, console, log, theme, tui  # noqa: E402
from czero.tui import Action, Choice, Info, Slider, Submenu, Toggle, sh  # noqa: E402

CONSOLE_SETUP = "/etc/default/console-setup"
FONTS = [("6x12", "small 53x14"), ("8x14", "medium 40x12"), ("8x16", "large 40x10")]


def state(key, default=None):
    return board.load_state().get(key, default)


def user_home():
    """Home of the user who ran settings (it runs under sudo)."""
    import pwd
    try:
        return pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir
    except (KeyError, OSError):
        return os.path.expanduser("~")


# display ------------------------------------------------------------------------
def get_font():
    try:
        m = re.search(r'^FONTSIZE="?([^"\n]*)', open(CONSOLE_SETUP).read(), re.M)
        return m.group(1) if m else "8x16"
    except OSError:
        return "8x16"


def set_font(size):
    text = open(CONSOLE_SETUP).read()
    text = re.sub(r'^FONTFACE=.*$', 'FONTFACE="Terminus"', text, flags=re.M)
    text = re.sub(r'^FONTSIZE=.*$', f'FONTSIZE="{size}"', text, flags=re.M)
    open(CONSOLE_SETUP, "w").write(text)
    sh(["setupcon", "--force"])


def theme_page(ui):
    """Colours of every czero screen (see czero.theme). Changes show at once; the launcher
    picks them up when you return to it."""
    current = theme.load()

    def save(spec):
        board.save_state(theme=spec)
        ui.apply_theme(spec)
        ui.invalidate()     # the other rows (preset name, colours, readability) changed too

    def colour(label, role):
        options = [(c, n) for n, c in theme.ROLE_SWATCHES[role].items()]
        if current[role] not in dict(options):     # a preset's own colour: keep it listed
            options.insert(0, (current[role], theme.swatch_name(current[role])))
        return Choice(label, options, lambda: theme.load()[role],
                      lambda c: save(theme.customised(theme.load(), role, c)))

    def readability():
        ratio, word = theme.readability(theme.load())
        return f"{word} ({ratio:.1f}:1)"

    return [
        Choice("Preset", list(theme.PRESETS), lambda: theme.name(theme.load()),
               lambda name: save({"preset": name})),
        colour("Background", "bg"),
        colour("Text", "text"),
        colour("Bars", "bar"),
        colour("Highlight", "highlight"),
        colour("Values", "accent"),
        Info("Readability", readability),
    ]


def display_page(ui):
    return [
        Submenu("Theme", theme_page, detail=lambda: theme.name(theme.load())),
        Slider("Brightness", board.get_brightness, board.set_brightness, 1, 100, 5),
        Choice("Screen off after", [(0, "never"), (1, "1 min"), (2, "2 min"), (5, "5 min"),
                                    (10, "10 min"), (30, "30 min")],
               lambda: state("screen_timeout", 5), lambda v: board.save_state(screen_timeout=v)),
        Choice("Console font", FONTS, get_font, set_font),
        Choice("Show screen on", [("lcd", "built-in LCD"), ("hdmi", "HDMI"), ("mirror", "both (mirror)")],
               console.mode, lambda v: set_screen(ui, v)),
        Info("HDMI monitor", console.hdmi_status),
    ]


def set_screen(ui, target):
    """LCD, HDMI, or both: the LCD stays 53x14 and HDMI shows it scaled up (czero.console)."""
    console.set_target(target)
    if target != "lcd" and not console.hdmi_connected():
        ui.message("HDMI", "No HDMI monitor is connected, so the screen stays here. It moves "
                           "over when you plug one in.")


# sound --------------------------------------------------------------------------
def sound_page(ui):
    if not audio.available():
        return [Info("Sound card", lambda: "not found (see dmesg | grep -i es8389)")]
    return [
        Slider("Volume", audio.get_volume, audio.set_volume, 0, 100, 5),
        Toggle("Speaker", lambda: state("speaker", True), audio.set_speaker),
        Slider("Mic gain", lambda: state("mic_gain", 8), audio.set_mic_gain, 0, 14, 1, unit=""),
        Choice("Headset mic wiring", [("ctia", "CTIA (most phones)"), ("omtp", "OMTP")],
               lambda: state("mic_standard") or "ctia", board.set_mic_standard),
        Info("Headphones", lambda: "plugged in" if board.headphones_present() else "not plugged"),
        Action("Play test tone", lambda: ui.shell(
            "speaker-test -t sine -f 440 -l 1 -p 1 >/dev/null 2>&1; echo done", "test tone", pause=False)),
        Action("Record 5 s and play back", lambda: ui.shell(
            "arecord -q -f S16_LE -r 48000 -c 2 -d 5 /tmp/czero-mic.wav && aplay -q /tmp/czero-mic.wav",
            "speak now (5 seconds)")),
    ]


# network ------------------------------------------------------------------------
def nm_fields(line):
    return [p.replace("\\:", ":").replace("\\\\", "\\") for p in re.split(r"(?<!\\):", line)]


def wifi_on():
    return sh(["nmcli", "radio", "wifi"]) == "enabled"


def wifi_ssid():
    for line in sh(["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"]).splitlines():
        f = nm_fields(line)
        if f[0] == "yes":
            return f[1]
    return "not connected"


def wifi_country():
    # raspi-config stores the country on the kernel command line; reading it directly is
    # instant, while starting raspi-config (a big shell script) takes about a second here.
    try:
        m = re.search(r"cfg80211\.ieee80211_regdom=(\S+)", open("/boot/firmware/cmdline.txt").read())
        if m:
            return m.group(1)
    except OSError:
        pass
    return sh(["raspi-config", "nonint", "get_wifi_country"]) or "not set"


def set_wifi_country(ui):
    codes = sorted(set(re.findall(r"^([A-Z]{2})\t", open("/usr/share/zoneinfo/iso3166.tab").read(), re.M)))
    names = dict(re.findall(r"^([A-Z]{2})\t(.+)$", open("/usr/share/zoneinfo/iso3166.tab").read(), re.M))
    i = ui.choose("Wi-Fi country", [f"{c}  {names.get(c, '')}" for c in codes])
    if i is not None:
        ui.busy("Wi-Fi country")
        sh(["raspi-config", "nonint", "do_wifi_country", codes[i]], check=True)


def wifi_connect(ui):
    if wifi_country() == "not set":
        ui.message("Wi-Fi", "Set the Wi-Fi country first (it is required before the radio turns on).")
        return set_wifi_country(ui)
    sh(["nmcli", "radio", "wifi", "on"])
    ui.busy("Wi-Fi", "Scanning...")
    nets = {}
    for line in sh(["nmcli", "-t", "-f", "SIGNAL,SECURITY,SSID", "dev", "wifi", "list", "--rescan", "yes"],
                   timeout=40).splitlines():
        f = nm_fields(line)
        if len(f) >= 3 and f[2]:
            sig, sec, ssid = int(f[0] or 0), f[1], f[2]
            if ssid not in nets or nets[ssid][0] < sig:
                nets[ssid] = (sig, sec)
    if not nets:
        return ui.message("Wi-Fi", "No networks found.")
    order = sorted(nets, key=lambda s: -nets[s][0])
    i = ui.choose("Pick a network", [f"{nets[s][0]:3d}% {'*' if nets[s][1] else ' '} {s}" for s in order])
    if i is None:
        return
    ssid = order[i]
    cmd = ["nmcli", "dev", "wifi", "connect", ssid]
    if nets[ssid][1] and nets[ssid][1] != "--":
        psk = ui.input("Wi-Fi password", f"Password for {ssid}:", password=True)
        if psk is None:
            return
        cmd += ["password", psk]
    ui.busy("Wi-Fi", f"Connecting to {ssid}...")
    out = sh(cmd, timeout=60)
    ui.message("Wi-Fi", out or "done")


def wifi_forget(ui):
    names = [nm_fields(l)[0] for l in sh(["nmcli", "-t", "-f", "NAME,TYPE", "connection"]).splitlines()
             if nm_fields(l)[1:2] == ["802-11-wireless"]]
    if not names:
        return ui.message("Wi-Fi", "No saved networks.")
    i = ui.choose("Forget which network?", names)
    if i is not None and ui.confirm("Forget", f"Forget {names[i]}?"):
        sh(["nmcli", "connection", "delete", "id", names[i]])


def bt_powered():
    return "Powered: yes" in sh(["bluetoothctl", "show"], timeout=5)


def set_bt(on):
    sh(["rfkill", "unblock" if on else "block", "bluetooth"])
    sh(["bluetoothctl", "power", "on" if on else "off"], timeout=10)


def ssh_on():
    return sh(["systemctl", "is-enabled", "ssh"]) == "enabled"


def set_ssh(on):
    sh(["systemctl", "enable" if on else "disable", "--now", "ssh"], check=True)


def set_hostname(ui):
    name = ui.input("Hostname", "Network name for this Cardputer (letters, digits, -):", sh("hostname"))
    if name and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", name):
        sh(["raspi-config", "nonint", "do_hostname", name], check=True)
        ui.message("Hostname", f"Hostname set to {name}. Takes full effect after a reboot.")
    elif name:
        ui.message("Hostname", "Use letters, digits and '-' only.", warn=True)


def network_page(ui):
    return [
        Toggle("Wi-Fi", wifi_on, lambda v: sh(["nmcli", "radio", "wifi", "on" if v else "off"])),
        Info("Network", wifi_ssid),
        Info("IP address", lambda: sh(["hostname", "-I"]).split(" ")[0] or "none"),
        Action("Connect to Wi-Fi...", lambda: wifi_connect(ui)),
        Action("Forget a network...", lambda: wifi_forget(ui)),
        Action("Wi-Fi country", lambda: set_wifi_country(ui), detail=wifi_country),
        Toggle("Bluetooth", bt_powered, set_bt),
        Action("Pair Bluetooth device (bluetoothctl)", lambda: ui.shell(["bluetoothctl"], pause=False)),
        Toggle("SSH server", ssh_on, set_ssh),
        Action("Hostname", lambda: set_hostname(ui), detail=lambda: sh("hostname")),
        Action("Full network editor (nmtui)", lambda: ui.shell(["nmtui"], pause=False)),
    ]


# ports & usb ----------------------------------------------------------------------
def usb_mode():
    for v in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        if open(v).read().strip() == "05e3":
            return "host (hub on)"
    return "device / gadget"


def ports_page(ui):
    return [
        Choice("Grove port", [("uart", "UART  GPIO14/15"), ("i2c", "I2C1  GPIO2/3")],
               lambda: state("grove_mode", "uart"), board.set_grove_mode),
        Toggle("Grove 5V out", lambda: state("grove_5v", False), board.set_grove_5v),
        Toggle("EXT header 5V out", lambda: state("ext_5v", False), board.set_ext_5v),
        Choice("EXT HAT P0/P1", [("gpio", "GPIO26/23"), ("usb", "USB (hub port 4)")],
               lambda: state("hat_mode", "gpio"), board.set_hat_mode),
        Info("USB switch", usb_mode),
        Action("List USB devices", lambda: ui.pager("USB", sh("lsusb") or "none")),
        Action("I2C bus scan", lambda: ui.pager("I2C1", sh("i2cdetect -y -r 1") or "i2cdetect missing")),
    ]


# battery & sensors ----------------------------------------------------------------
def battery_items(ui):
    from czero.battery import Battery
    snap = {}    # one gauge read per menu refresh, shared by all the rows below

    def field(key, fmt="{}"):
        def get():
            if not snap:
                with Battery() as b:
                    snap.update(b.read())
            v = snap[key]
            return "--" if v is None else fmt.format(v)
        return get
    return [
        Info("Charge", field("percent", "{}%")),
        Info("Status", field("status")),
        Info("Voltage", field("voltage_mv", "{} mV")),
        Info("Current", field("current_ma", "{} mA")),
        Info("Time to empty", field("time_to_empty_min", "{} min")),
        Info("Time to full", field("time_to_full_min", "{} min")),
        Info("Temperature", field("temperature_c", "{} C")),
        Info("Capacity", field("full_mah", "{} mAh")),
        Info("Cycles", field("cycles")),
        Action("Re-apply gauge profile", lambda: ui.guard(lambda: _reconfigure(ui))),
    ]


def _reconfigure(ui):
    from czero.battery import Battery
    ui.busy("Battery", "Configuring the fuel gauge...")
    with Battery() as b:
        b.configure(force=True, log=lambda m: None)
    ui.message("Battery", "Gauge profile applied.")


def imu_view(ui):
    from czero.imu import IMU
    with IMU() as imu:
        if not imu.present():
            return ui.message("Motion sensor", "No IMU found (the Lite model has none).")
        ui.busy("Motion sensor", "Starting sensor...")
        imu.start()
        while True:
            d = imu.read()
            ui.frame("Motion sensor", "Esc: back")
            ax, ay, az = d["accel_ms2"]
            gx, gy, gz = d["gyro_rads"]
            ui.put(2, 1, f"accel m/s2  {ax:7.2f} {ay:7.2f} {az:7.2f}")
            ui.put(3, 1, f"gyro rad/s  {gx:7.2f} {gy:7.2f} {gz:7.2f}")
            m = d["mag_ut"]
            ui.put(4, 1, "mag  uT     " + ("n/a" if not m else f"{m[0]:7.1f} {m[1]:7.1f} {m[2]:7.1f}"))
            ui.put(5, 1, f"temperature {d['temperature_c']} C")
            ui.scr.refresh()
            if ui.key(200) == tui.BACK:
                return


def hardware_page(ui):
    return [
        Submenu("Battery", battery_items),
        Action("Motion sensor (IMU)", lambda: ui.guard(lambda: imu_view(ui))),
        Action("Camera: list", lambda: ui.pager("Camera", sh("rpicam-hello --list-cameras 2>&1"))),
        Action("Camera: take photo", lambda: ui.shell(
            f"f={user_home()}/photo-$(date +%Y%m%d-%H%M%S).jpg; rpicam-still -n -t 500 -o $f "
            f"&& chown {os.environ.get('SUDO_UID', '0')}:{os.environ.get('SUDO_GID', '0')} $f && ls -la $f",
            "photo")),
        Action("IR: receive (Ctrl+C stops)", lambda: ui.shell(
            "ir-ctl -d /dev/ir-rx -r", "IR receive")),
        Action("Key LED test", lambda: _led_test(ui)),
        Action("Board info", lambda: ui.pager("Board", "\n".join(f"{k}: {v}" for k, v in board.info().items()))),
    ]


def _led_test(ui):
    for name in ("shift", "fn", "sym"):
        board.set_key_led(name, "on")
        time.sleep(0.4)
        board.set_key_led(name, "off")


# date & time ------------------------------------------------------------------------
def tz_get():
    # /etc/localtime links into zoneinfo; timedatectl would take ~0.3 s to ask timedated
    target = os.path.realpath("/etc/localtime")
    if "/zoneinfo/" in target:
        return target.split("/zoneinfo/", 1)[1]
    return sh(["timedatectl", "show", "-p", "Timezone", "--value"])


def tz_pick(ui):
    zones = sh(["timedatectl", "list-timezones"]).splitlines()
    regions = sorted({z.split("/")[0] for z in zones})
    r = ui.choose("Region", regions)
    if r is None:
        return
    cities = [z for z in zones if z.split("/")[0] == regions[r]]
    c = ui.choose(regions[r], [z.split("/", 1)[-1] for z in cities])
    if c is not None:
        sh(["timedatectl", "set-timezone", cities[c]], check=True)


def rtc_read():
    # sysfs is instant; "hwclock -r" waits for the next second boundary (up to 1 s)
    try:
        d = open("/sys/class/rtc/rtc0/date").read().strip()
        t = open("/sys/class/rtc/rtc0/time").read().strip()
        return f"{d} {t} UTC"
    except OSError:
        return "unreadable"


def time_page(ui):
    # Reads go straight to systemd's state files: "timedatectl show" has to start
    # timedated over D-Bus, about 0.35 s per call on this CPU.
    return [
        Info("Now", lambda: time.strftime("%Y-%m-%d %H:%M:%S")),
        Action("Time zone", lambda: tz_pick(ui), detail=tz_get),
        Toggle("Network time (NTP)",
               lambda: sh(["systemctl", "is-active", "systemd-timesyncd"]) == "active",
               lambda v: sh(["timedatectl", "set-ntp", "true" if v else "false"])),
        Info("Synchronised", lambda: "yes" if os.path.exists("/run/systemd/timesync/synchronized") else "no"),
        Info("RTC", rtc_read),
        Action("Save system time to RTC", lambda: ui.message("RTC", sh("hwclock -w --utc 2>&1") or "saved")),
    ]


# system ----------------------------------------------------------------------------
AUTOLOGIN_OFF = "/var/lib/czero/autologin.off"     # read by /usr/local/sbin/vibe-getty


def set_autologin(on):
    """tty1 logs in by itself and opens the launcher (on), or asks for the password first."""
    if on:
        try:
            os.remove(AUTOLOGIN_OFF)
        except FileNotFoundError:
            pass
    else:
        os.makedirs(os.path.dirname(AUTOLOGIN_OFF), exist_ok=True)
        open(AUTOLOGIN_OFF, "w").write("tty1 asks for a password (Settings > System)\n")


def logs_page(ui):
    """Each app's log (czero.log): newest first, opened at the end. Claude reads the same files."""
    items = []
    for name, path, mtime, size in log.logs():
        items.append(Action(name, lambda p=path, n=name: ui.pager(f"{n} log", log.tail(p) or "(empty)",
                                                                  end=True),
                            detail=f"{ago(mtime)}  {max(1, size // 1024)} KB"))
    if not items:
        return [Info("No app logs yet", lambda: "")]
    items.append(Action("Clear all logs", lambda: clear_logs(ui)))
    items.append(Info("Folder", lambda: re.sub(r"^/home/[^/]+", "~", log.log_dir())))
    return items


def clear_logs(ui):
    if not ui.confirm("App logs", "Empty every app's log?"):
        return
    for _, path, _, _ in log.logs():
        for p in (path, path + ".1"):
            if os.path.isfile(p) and not os.path.islink(p):
                open(p, "w").close()


def ago(t):
    s = max(0, time.time() - t)
    for unit, n in (("d", 86400), ("h", 3600), ("min", 60)):
        if s >= n:
            return f"{int(s // n)} {unit} ago"
    return "just now"


def system_page(ui):
    return [
        Toggle("Log in automatically (next boot)", lambda: not os.path.exists(AUTOLOGIN_OFF),
               set_autologin),
        Submenu("App logs", logs_page, detail=lambda: str(len(log.logs()))),
        Action("Update software (apt)", lambda: ui.shell(
            "apt-get update && apt-get -y full-upgrade && apt-get -y autoremove", "system update")),
        Info("Disk free", lambda: sh("df -h / | awk 'NR==2{print $4\" of \"$2}'")),
        Info("Memory free", lambda: sh("free -m | awk '/Mem:/{print $7\" of \"$2\" MB\"}'")),
        Info("Kernel", lambda: os.uname().release),
        Info("Audio driver", lambda: sh("dkms status czero-audio 2>/dev/null | tail -1 | cut -c1-40") or "?"),
        Action("Keyboard layers (keyd)", lambda: ui.shell(["nano", "/etc/keyd/czero.conf"], pause=False)
               or sh(["systemctl", "restart", "keyd"])),   # "keyd reload" crashes keyd 2.5.0
        Action("Reboot", lambda: ui.confirm("Reboot", "Reboot now?") and sh(["systemctl", "reboot"])),
        Action("Power off", lambda: ui.confirm("Power off", "Power off now?") and sh(["systemctl", "poweroff"])),
    ]


def share_apps(ui):
    """Export and import app packs (czero.share). Settings runs as root, so the page runs as
    the user who opened Settings: it must see their apps, and the packs it writes are theirs."""
    cmd = [sys.executable, "-m", "czero.share"]
    user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and user and user != "root":
        cmd = ["sudo", "-u", user, "-H", "--preserve-env=TERM,LANG", "--"] + cmd
    ui.shell(cmd, pause=False)


def main(ui):
    ui.menu("Settings", [
        Submenu("Display", display_page),
        Submenu("Sound", sound_page),
        Submenu("Network", network_page),
        Submenu("Ports & USB", ports_page),
        Submenu("Hardware", hardware_page),
        Submenu("Date & time", time_page),
        Submenu("System", system_page),
        Action("Share apps", lambda: share_apps(ui), detail=">"),
    ], hints="Enter:open  1-8:jump  Esc:quit")


if __name__ == "__main__":
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable] + sys.argv)
    tui.run(main)
