"""Where the Linux text console is shown: the LCD, HDMI, or the LCD mirrored onto HDMI.

    lcd      the built-in LCD. HDMI, if a monitor is plugged in, is cleared and put to sleep.
    hdmi     the HDMI monitor, at its own resolution. The LCD is cleared and its backlight
             turned off (vibed leaves it off). With no monitor connected, the LCD is used.
    mirror   the LCD as usual (53x14), and vibe-mirror.service copies it onto HDMI, scaled
             up by the largest whole number that fits (6x on a 1080p monitor), centred on black.

The screen being left is always cleared, so no frozen "ghost" of the UI stays on it.

Both the SPI LCD (panel-mipi-dbi) and HDMI (vc4) register framebuffers, numbered in probe
order, so they are told apart by device: the LCD is the one whose parent is the SPI device.
vc4 only creates its framebuffer once a monitor has been connected, and keeps it after the
monitor is unplugged, so "connected" is read from the DRM connector instead. udev re-applies
the choice when a framebuffer appears or a monitor is plugged in or out (90-vibe.rules).

Sometimes the firmware leaves a boot framebuffer (simplefb) as fb0. It holds the consoles
until vc4 loads and removes it. fbcon then lets go of the consoles altogether: the LCD stayed
black while the device ran (2026-11-19). So _map talks to the target framebuffer itself (the
con2fbmap tool only opens /dev/fb0) and binds fbcon again when it was let go.

Unplugging never changes the saved choice: with no monitor the console is on the LCD (never a
blind device), and plugging back in restores the choice (mirror, HDMI...). vc4 only notices a
cable change at its ~10 s connector poll, which felt broken, so vibed watches the HDMI
hot-plug pin (watch_hotplug) and has the kernel re-check at once: about a second end to end.
"""
import fcntl
import glob
import mmap
import os
import struct
import subprocess
import time

from . import board

TTYS = range(1, 7)
MODES = ("lcd", "hdmi", "mirror")
FBIOGET_CON2FBMAP, FBIOPUT_CON2FBMAP = 0x460F, 0x4610   # struct fb_con2fbmap {u32 console, fb}
RUN_DIR = "/run/vibe"
ACTIVE = os.path.join(RUN_DIR, "console")      # what apply() last set up: lcd / hdmi / mirror
MIRROR_UNIT = "vibe-mirror.service"


def framebuffers():
    """{'lcd': 'fb0', 'hdmi': 'fb1'} for whatever exists right now."""
    found = {}
    for path in sorted(glob.glob("/sys/class/graphics/fb[0-9]*")):
        name = os.path.basename(path)
        try:
            dev = os.path.realpath(os.path.join(path, "device"))
        except OSError:
            continue
        driver = _sysfs(name, "name")
        if driver == "simple" or driver.startswith("simpledrm"):
            continue            # the firmware's boot framebuffer, gone once vc4 loads
        if "/spi" in dev:
            found.setdefault("lcd", name)
        else:
            found.setdefault("hdmi", name)
    return found


def hdmi_connected():
    for path in glob.glob("/sys/class/drm/card*-HDMI-A-*/status"):
        try:
            if open(path).read().strip() == "connected":
                return True
        except OSError:
            pass
    return False


def hdmi_status():
    """'1920x1080', 'connected' or 'not connected', for settings screens."""
    if not hdmi_connected():
        return "not connected"
    fb = framebuffers().get("hdmi")
    size = _sysfs(fb, "virtual_size") if fb else ""
    return size.replace(",", "x") if size else "connected"


def mode():
    m = board.load_state().get("console", "lcd")
    return m if m in MODES else "lcd"


def active():
    """What the console is set up for right now (apply() records it): lcd, hdmi or mirror."""
    try:
        return open(ACTIVE).read().strip() or "lcd"
    except OSError:
        return "lcd"


def lcd_in_use():
    """False while the console is on HDMI only: then the LCD backlight stays off."""
    return active() != "hdmi"


def apply(target=None):
    """Set the console up for `target` (default: the saved choice). Returns the fb used."""
    target = target if target in MODES else mode()
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(os.path.join(RUN_DIR, "console.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)    # udev can fire twice at once on hotplug
        return _apply(target)


def _apply(target):
    fbs = framebuffers()
    lcd, hdmi = fbs.get("lcd"), fbs.get("hdmi")
    monitor = bool(hdmi) and hdmi_connected()
    if not lcd and not monitor:
        return None
    if not lcd:
        want = "hdmi"           # no LCD driver: HDMI is all there is
    elif not monitor:
        want = "lcd"            # no monitor: the LCD, whatever was chosen
    else:
        want = target
    before = active()

    if want != "mirror":
        _systemctl("stop", MIRROR_UNIT)          # waits, so it can't draw after the clear below

    if want == "hdmi":
        _blank(hdmi, False)
        _map(hdmi)
        if lcd:
            from . import splash
            splash.end_early()          # the boot animation would draw on after the clear
            _clear(lcd)
            _backlight(False)
        fb = hdmi
    else:
        _map(lcd)
        if before == "hdmi":
            _backlight(True)
        if want == "mirror":
            _blank(hdmi, False)
            _systemctl("start", "--no-block", MIRROR_UNIT)   # it clears HDMI, then draws
        elif hdmi:              # unused (even unplugged: no ghost when it comes back)
            _clear(hdmi)
            _blank(hdmi, True)
        fb = lcd

    try:
        with open(ACTIVE, "w") as f:
            f.write(want + "\n")
    except OSError:
        pass
    return fb


def hdmi_sleep(off):
    """Put the HDMI monitor to sleep (off=True) or wake it, if the console uses it right now
    (screen lock). The LCD has its own switch: its backlight."""
    fb = framebuffers().get("hdmi")
    if fb and active() in ("hdmi", "mirror") and hdmi_connected():
        _blank(fb, off)


def set_target(target):
    if target not in MODES:
        raise ValueError("console target is 'lcd', 'hdmi' or 'mirror'")
    board.save_state(console=target)
    return apply(target)


# hot-plug ---------------------------------------------------------------------------------
GPIO_NODE = "/proc/device-tree/soc/gpio@7e200000"     # the SoC's own GPIO block (/dev/gpiomem)


def hpd_pin():
    """(pin, active_low) of HDMI's hot-plug detect line from the device tree, if it is on the
    SoC's GPIO block (GPIO28, HDMI_HPD_N on the CardputerZero), else None."""
    try:
        with open(GPIO_NODE + "/phandle", "rb") as f:
            gpio_phandle = struct.unpack(">I", f.read(4))[0]
    except (OSError, struct.error):
        return None
    for node in glob.glob("/proc/device-tree/soc/hdmi@*"):
        try:
            with open(node + "/hpd-gpios", "rb") as f:
                phandle, pin, flags = struct.unpack(">III", f.read(12))
        except (OSError, struct.error):
            continue
        if phandle == gpio_phandle and pin < 54:
            return pin, bool(flags & 1)
    return None


def watch_hotplug(on_change=None, period=0.1, settle=0.4):
    """Watch the HDMI hot-plug pin; when it changes (and stays changed for `settle` seconds),
    make the kernel re-check the connector now. The re-check sends the uevent that has udev
    re-apply the console choice. Runs forever; returns at once if the pin can't be read
    (the kernel's own ~10 s polling still works then). Reading GPLEV has no side effects."""
    found = hpd_pin()
    if not found:
        return
    pin, active_low = found
    try:
        with open("/dev/gpiomem", "rb", buffering=0) as f:
            mem = mmap.mmap(f.fileno(), 4096, prot=mmap.PROT_READ)
    except OSError:
        return
    reg = 0x34 + 4 * (pin // 32)          # GPLEV0 / GPLEV1

    def plugged():
        level = (struct.unpack_from("<I", mem, reg)[0] >> (pin % 32)) & 1
        return level == (0 if active_low else 1)

    last, since = plugged(), None
    while True:
        time.sleep(period)
        now = plugged()
        if now == last:
            since = None
            continue
        since = since or time.monotonic()
        if time.monotonic() - since < settle:
            continue
        last, since = now, None
        if on_change:
            on_change(now)
        for status in glob.glob("/sys/class/drm/card*-HDMI-A-*/status"):
            try:
                with open(status, "w") as f:
                    f.write("detect")
            except OSError:
                pass


# helpers ---------------------------------------------------------------------------------
def _sysfs(fb, attr):
    try:
        return open(f"/sys/class/graphics/{fb}/{attr}").read().strip()
    except OSError:
        return ""


def _con2fb(fd, tty, num=None):
    """The framebuffer number `tty` is drawn on (num=None), or move it to framebuffer `num`.
    fd is any open framebuffer."""
    try:
        if num is None:
            req = struct.pack("II", tty, 0)
            return struct.unpack("II", fcntl.ioctl(fd, FBIOGET_CON2FBMAP, req))[1]
        fcntl.ioctl(fd, FBIOPUT_CON2FBMAP, struct.pack("II", tty, num))
    except OSError:
        pass
    return None


def _fbcon_bind_path():
    """sysfs bind switch of the framebuffer console driver (fbcon), or None."""
    for path in glob.glob("/sys/class/vtconsole/vtcon*"):
        try:
            if "frame buffer" in open(path + "/name").read():
                return path + "/bind"
        except OSError:
            pass
    return None


def _map(fb):
    """Draw every console on `fb`."""
    num = int(fb[2:])
    bind = _fbcon_bind_path()
    try:
        bound = not bind or open(bind).read().strip() == "1"
        fd = os.open(f"/dev/{fb}", os.O_RDWR)
    except OSError:
        return
    try:
        if bound and _con2fb(fd, 1) == num:
            return
        from . import splash
        if not splash.covering():       # (the boot banner is on it, or draws all of it next)
            _clear(fb)      # no leftovers in the margins fbcon doesn't draw
        for tty in TTYS:
            _con2fb(fd, tty, num)
    finally:
        os.close(fd)
    if not bound:
        # fbcon let go of the consoles (their framebuffer went away) and a framebuffer that
        # registers later doesn't take them back. Binding does; it also resets their font.
        try:
            with open(bind, "w") as f:
                f.write("1")
        except OSError:
            return
        _systemctl("restart", "--no-block", "console-setup.service")


def _clear(fb):
    """Paint a framebuffer black."""
    try:
        stride = int(_sysfs(fb, "stride"))
        height = int(_sysfs(fb, "virtual_size").split(",")[1])
        with open(f"/dev/{fb}", "r+b", buffering=0) as f:
            f.write(bytes(stride * height))
    except (OSError, ValueError, IndexError):
        pass


def _blank(fb, off):
    """Monitor to sleep (off=True) or awake. Only for HDMI: the LCD has its own backlight."""
    try:
        with open(f"/sys/class/graphics/{fb}/blank", "w") as f:
            f.write("4" if off else "0")
    except OSError:
        pass


def _backlight(on):
    try:
        board.set_brightness(board.load_state()["brightness"] if on else 0, persist=False)
    except OSError:
        pass


def _systemctl(*args):
    subprocess.run(["systemctl", *args], check=False, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
