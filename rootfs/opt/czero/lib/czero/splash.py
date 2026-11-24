"""Boot banner: a picture over the boot text, from early boot until the launcher is up.

Two stages, both on tty8, a spare console: while it is in front, the kernel and systemd
messages written to tty1 (the console) go unseen. They are still in the journal and dmesg.

  1. The initramfs, about 4 s into boot (/etc/initramfs-tools/scripts/local-bottom/
     czero-splash). The real system loads the LCD driver only about 17 s in, so the initramfs
     carries it (hooks/czero-splash). Right after the root filesystem is mounted, it sets up
     the M5IOE1, loads the driver, writes the banner (raw RGB565, from --lcd-raw) to the LCD,
     switches the panel on, then the backlight, and brings tty8 to the front.
  2. czero-splash.service (python3 -m czero.splash) once systemd starts units, about 11 s in.
     It puts tty8 in graphics mode, so the kernel's framebuffer console draws nothing at all,
     and keeps the banner on screen until the launcher is up.

The picture is /usr/share/czero/splash.png (320x170, made by tools/make-splash.py; any 8-bit
RGB or RGBA PNG works). It is drawn on the framebuffer tty1 is shown on: the LCD, or HDMI in
Settings > Display's HDMI mode, where it is scaled up by a whole number and centred on black,
as the mirror does. It is drawn again whenever that changes or something draws over it: the
firmware's boot framebuffer gives way to vc4, the LCD appears, udev moves the console. A
framebuffer is switched on (unblanked) once drawn: the console would do that, but in graphics
mode it doesn't, and the LCD stayed dark until the launcher (2026-11-22).

Handing over, with no text shown in between:
  * the first tui app on a console (the launcher, or the first-boot wizard) draws its first
    screen on tty1 while tty8 is still in front, then calls handover(): tty1 comes to the
    front with that screen already on it;
  * vibe-getty brings tty1 to the front itself when it shows a login prompt instead
    (Settings > System > Log in automatically is off), and so does the shell when the launcher
    exits before drawing anything (/etc/profile.d/vibe.sh);
  * holding Esc (Home) switches to tty1 at any time.
All of them go by tty8 being in front, so they work too if only the initramfs stage ran.
The banner gives up on its own, switching to tty1, after TIMEOUT seconds or when the service
is stopped (emergency mode, shutdown), so a boot that goes wrong still shows its text.

It holds tty1 open meanwhile: getty@tty1 deallocates its console on start when it can, and a
console reallocated while another is in front takes that one's font, not Terminus 6x12.

    python3 -m czero.splash [--timeout S]       show it now, as root (the service does this)
    python3 -m czero.splash --lcd-raw FILE      the LCD frame for the initramfs (its hook)

Changing the picture: tools/make-splash.py on the PC, then tools/push-to-device.sh (which also
rebuilds the initramfs) or `sudo update-initramfs -u` on the device.
"""
import fcntl
import glob
import os
import signal
import socket
import struct
import sys
import time
import zlib

VT = 8
PICTURE = "/usr/share/czero/splash.png"
LCD = dict(width=320, height=170, bpp=16, stride=640,           # the LCD's framebuffer
           channels=((11, 5), (5, 6), (0, 5)), origin=0)       # RGB565
TIMEOUT = 120
POLL = 0.2

KDSETMODE, KD_TEXT, KD_GRAPHICS = 0x4B3A, 0, 1
VT_SETMODE, VT_RELDISP, VT_ACKACQ = 0x5602, 0x5605, 2
VT_ACTIVATE, VT_DISALLOCATE = 0x5606, 0x5608
VT_AUTO, VT_PROCESS = 0, 1
FBIOGET_CON2FBMAP, FBIOPUT_CON2FBMAP = 0x460F, 0x4610
FBIOBLANK, FB_BLANK_UNBLANK = 0x4611, 0


# for apps ---------------------------------------------------------------------------------
def covering():
    """True while the banner (tty8) is in front, waiting to hand over."""
    return active_vt() == VT


def handover(fd=0):
    """Bring the console `fd` is on to the front, if the banner still covers the screen.
    Draw the first screen before calling it. True if it switched."""
    if not covering():
        return False
    try:
        name = os.ttyname(fd)
    except OSError:
        return False
    num = name[len("/dev/tty"):] if name.startswith("/dev/tty") else ""
    if not num.isdigit() or int(num) in (0, VT):
        return False                    # not a console (SSH)
    try:
        fcntl.ioctl(fd, VT_ACTIVATE, int(num))
    except OSError:
        return False
    return True


def active_vt():
    try:
        with open("/sys/class/tty/tty0/active") as f:
            return int(f.read().strip()[3:])
    except (OSError, ValueError):
        return None


# the picture ------------------------------------------------------------------------------
def load_png(path=PICTURE):
    """(width, height, rows) of an 8-bit RGB or RGBA PNG, not interlaced; rows are RGB bytes."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path}: not a PNG")
    pos, idat, head = 8, [], None
    while pos + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if not head:
        raise ValueError(f"{path}: no IHDR")
    width, height, depth, ctype, _, _, interlace = head
    if depth != 8 or ctype not in (2, 6) or interlace:
        raise ValueError(f"{path}: needs an 8-bit RGB or RGBA PNG, not interlaced")
    bpp = 3 if ctype == 2 else 4
    raw = zlib.decompress(b"".join(idat))
    stride = width * bpp
    rows, prev = [], bytearray(stride)
    for y in range(height):
        at = y * (stride + 1)
        line = bytearray(raw[at + 1:at + 1 + stride])
        if raw[at]:
            _unfilter(raw[at], line, prev, bpp)
        prev = line
        if bpp == 4:
            line = bytearray(line)
            del line[3::4]              # alpha is ignored
        rows.append(bytes(line))
    return width, height, rows


def _unfilter(kind, line, prev, bpp):
    """Undo one PNG row filter in place (tools/make-splash.py writes none, so this is rare)."""
    n = len(line)
    if kind == 1:                       # Sub
        for i in range(bpp, n):
            line[i] = (line[i] + line[i - bpp]) & 0xFF
    elif kind == 2:                     # Up
        for i in range(n):
            line[i] = (line[i] + prev[i]) & 0xFF
    elif kind == 3:                     # Average
        for i in range(n):
            left = line[i - bpp] if i >= bpp else 0
            line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
    elif kind == 4:                     # Paeth
        for i in range(n):
            a = line[i - bpp] if i >= bpp else 0
            b, c = prev[i], (prev[i - bpp] if i >= bpp else 0)
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
    else:
        raise ValueError(f"unknown PNG row filter {kind}")


class _Pixels(dict):
    """RGB bytes -> the framebuffer's bytes for that colour, `scale` pixels wide."""

    def __init__(self, fb, scale):
        super().__init__()
        self.channels, self.nbytes, self.scale = fb.channels, fb.bpp // 8, scale

    def __missing__(self, rgb):
        value = 0
        for c, (offset, length) in zip(rgb, self.channels):
            if length:
                value |= (c >> (8 - length)) << offset
        px = self[rgb] = value.to_bytes(self.nbytes, "little") * self.scale
        return px


def render(picture, fb):
    """The bytes of the whole framebuffer `fb` (a czero.mirror.Framebuffer) showing the
    picture: scaled up by the largest whole number that fits (its middle part, if the screen
    is smaller than it), centred on black."""
    width, height, rows = picture
    nb = fb.bpp // 8
    scale = max(1, min(fb.width // width, fb.height // height))
    ow, oh = min(fb.width, width * scale), min(fb.height, height * scale)
    x0, y0 = (fb.width - ow) // 2, (fb.height - oh) // 2
    sx, sy = (width * scale - ow) // 2, (height * scale - oh) // 2
    pixels = _Pixels(fb, scale)
    frame = bytearray(fb.stride * fb.height)
    src, line = None, b""
    for y in range(oh):
        if (sy + y) // scale != src:
            src = (sy + y) // scale
            row = rows[src]
            line = b"".join([pixels[row[i:i + 3]] for i in range(0, width * 3, 3)])
            line = line[sx * nb:(sx + ow) * nb]
        at = (y0 + y) * fb.stride + x0 * nb
        frame[at:at + len(line)] = line
    return bytes(frame)


# the service ------------------------------------------------------------------------------
class _Screen:
    """The banner on whichever framebuffer tty1 is shown on, kept there."""

    def __init__(self, picture, tty):
        self.picture, self.tty = picture, tty
        self.fb = self.frame = None
        self.key = None

    def keep(self):
        """Draw the banner if it isn't on tty1's framebuffer (moved, new, drawn over)."""
        from .mirror import Framebuffer, query
        num = self._follow_tty1()
        if num is None:
            return
        try:
            key = (num, os.stat(f"/dev/fb{num}").st_rdev, query(f"fb{num}"))
        except (OSError, ValueError):
            return
        if key != self.key:
            self.close()
            try:
                self.fb = Framebuffer.open(f"fb{num}")
            except OSError:
                return
            started = time.monotonic()
            self.frame, self.key = render(self.picture, self.fb), key
            print(f"banner on fb{num}, {self.fb.width}x{self.fb.height} "
                  f"({time.monotonic() - started:.2f} s to render)", flush=True)
        if not self._intact():
            try:
                self.fb.write(self.frame, self.fb.origin)
                fcntl.ioctl(self.fb.fd, FBIOBLANK, FB_BLANK_UNBLANK)     # the panel on
            except OSError:
                self.key = None

    def _follow_tty1(self):
        """The framebuffer number tty1 is on; moves tty8 there too, so leaving graphics mode
        later happens on the framebuffer that was put in it. None if there is none."""
        names = sorted(glob.glob("/dev/fb[0-9]*"))
        if not names:
            return None
        try:
            fd = os.open(names[0], os.O_RDWR)
        except OSError:
            return None
        try:
            num = struct.unpack("II", fcntl.ioctl(fd, FBIOGET_CON2FBMAP,
                                                  struct.pack("II", 1, 0)))[1]
            here = struct.unpack("II", fcntl.ioctl(fd, FBIOGET_CON2FBMAP,
                                                   struct.pack("II", self.tty, 0)))[1]
            if here != num:
                fcntl.ioctl(fd, FBIOPUT_CON2FBMAP, struct.pack("II", self.tty, num))
        except OSError:
            return None
        finally:
            os.close(fd)
        return num if os.path.exists(f"/dev/fb{num}") else None

    def _intact(self):
        """Every 8th line of the screen still holds the banner."""
        fb, frame = self.fb, self.frame
        try:
            for y in range(0, fb.height, 8):
                at = y * fb.stride
                if os.pread(fb.fd, fb.stride, fb.origin + at) != frame[at:at + fb.stride]:
                    return False
        except OSError:
            return False
        return True

    def close(self):
        if self.fb:
            self.fb.close()
        self.fb = None


def show(timeout=TIMEOUT, picture=PICTURE):
    """Cover the screen until handed over (see the module's docstring). Run as root.

    The kernel refuses to switch away from a console in graphics mode unless a process
    manages it (VT_PROCESS, as X servers do): it then asks that process with a signal and
    switches once it agrees. So tty8 is managed here and agrees to every switch: the
    handover, Home, vibe-getty. Should this process die, the kernel gives up on asking,
    puts tty8 back in text mode and switches anyway."""
    pic = load_png(picture)
    keep_tty1 = os.open("/dev/tty1", os.O_RDWR | os.O_NOCTTY)
    fd = os.open(f"/dev/tty{VT}", os.O_RDWR | os.O_NOCTTY)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGUSR1, lambda *_: _ioctl(fd, VT_RELDISP, 1))           # may leave
    signal.signal(signal.SIGUSR2, lambda *_: _ioctl(fd, VT_RELDISP, VT_ACKACQ))   # in front
    screen = _Screen(pic, VT)
    started = time.monotonic()
    why = "handed over"
    try:
        screen.keep()                   # drawn first, so it is there the moment tty8 is in front
        fcntl.ioctl(fd, VT_SETMODE, struct.pack("bbhhh", VT_PROCESS, 0,
                                                signal.SIGUSR1, signal.SIGUSR2, 0))
        fcntl.ioctl(fd, KDSETMODE, KD_GRAPHICS)
        fcntl.ioctl(fd, VT_ACTIVATE, VT)     # already in front if the initramfs stage ran
        if not _wait_for(lambda: active_vt() == VT, 5):
            raise OSError("tty8 didn't come to the front")
        _notify("READY=1")
        while active_vt() == VT:
            if time.monotonic() - started > timeout:
                why = "timed out"
                break
            screen.keep()
            time.sleep(POLL)
    except SystemExit:
        why = "stopped"
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)     # finish cleaning up first
        if active_vt() == VT:           # still in front: back to tty1 (SIGUSR1 agrees)
            _ioctl(fd, VT_ACTIVATE, 1)
            _wait_for(lambda: active_vt() != VT, 2)
        _ioctl(fd, VT_SETMODE, struct.pack("bbhhh", VT_AUTO, 0, 0, 0, 0))
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)     # fd is about to be closed
        signal.signal(signal.SIGUSR2, signal.SIG_IGN)
        _ioctl(fd, KDSETMODE, KD_TEXT)
        if active_vt() == VT:           # it didn't: in text mode, the kernel just switches
            _ioctl(fd, VT_ACTIVATE, 1)
            _wait_for(lambda: active_vt() != VT, 2)
        os.close(fd)
        os.close(keep_tty1)
        screen.close()
        _disallocate(VT)
    shown = f"tty{active_vt()}" if active_vt() else "?"
    print(f"{why} after {time.monotonic() - started:.1f} s, {shown} in front", flush=True)


def _stop(signum, frame):
    raise SystemExit(0)


def _wait_for(test, seconds):
    deadline = time.monotonic() + seconds
    while not test():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def _ioctl(fd, request, arg):
    try:
        fcntl.ioctl(fd, request, arg)
    except OSError:
        pass


def _disallocate(vt):
    """Free the console's memory (only possible once nothing has it open or in front)."""
    try:
        fd = os.open("/dev/tty0", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return
    _ioctl(fd, VT_DISALLOCATE, vt)
    os.close(fd)


def _notify(state):
    """Tell systemd (Type=notify) the banner is up."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(state.encode())
    except OSError:
        pass


def lcd_raw(path, picture=PICTURE):
    """Write the LCD's whole frame (raw RGB565) for the initramfs stage to `path`."""
    import types
    frame = render(load_png(picture), types.SimpleNamespace(**LCD))
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(frame)
    os.replace(tmp, path)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="python3 -m czero.splash", description=__doc__.split("\n")[0])
    p.add_argument("--timeout", type=float, default=TIMEOUT, help="seconds before giving up")
    p.add_argument("--picture", default=PICTURE)
    p.add_argument("--lcd-raw", metavar="FILE", help="write the LCD frame for the initramfs")
    a = p.parse_args(argv)
    try:
        if a.lcd_raw:
            lcd_raw(a.lcd_raw, a.picture)
        else:
            show(a.timeout, a.picture)
    except (OSError, ValueError) as e:
        sys.exit(f"czero.splash: {e}")


if __name__ == "__main__":
    main()
