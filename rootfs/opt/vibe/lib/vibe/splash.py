"""Boot banner: a picture over the boot text, from early boot until the launcher is up.

Two stages, both on tty8, a spare console: while it is in front, the kernel and systemd
messages written to tty1 (the console) go unseen. They are still in the journal and dmesg.

  1. The initramfs, about 4 s into boot (/etc/initramfs-tools/scripts/local-bottom/
     vibe-splash). The real system loads the LCD driver only about 17 s in, so the initramfs
     carries it (hooks/vibe-splash). Right after the root filesystem is mounted, it sets up
     the M5IOE1, loads the driver, writes the banner (raw RGB565, from --lcd-raw) to the LCD,
     switches the panel on, then the backlight, and brings tty8 to the front.
  2. vibe-splash.service (python3 -m vibe.splash) once systemd starts units, about 11 s in.
     It puts tty8 in graphics mode, so the kernel's framebuffer console draws nothing at all,
     and keeps the banner on screen until the launcher is up.

The picture is /usr/share/vibe/splash.png (320x170, made by tools/make-splash.py; an 8-bit
RGB or RGBA PNG of up to 480x270 works). Your own goes in /etc/vibe/splash.png, and your own emblem in
/etc/vibe/splash-emblem.png (an empty file there means no emblem): those win, and updates of
VibeCardZero leave them alone. The picture is drawn on the framebuffer tty1 is shown on: the LCD, or HDMI in
Settings > Display's HDMI mode, where it is scaled up by a whole number and centred on black,
as the mirror does. It is drawn again whenever that changes or something draws over it: the
firmware's boot framebuffer gives way to vc4, the LCD appears, udev moves the console. A
framebuffer is switched on (unblanked) once drawn: the console would do that, but in graphics
mode it doesn't, and the LCD stayed dark until the launcher (2026-11-22).

In front of the picture, a round emblem (/usr/share/vibe/splash-emblem.png, 166x166 RGBA) spins like a loading icon: it speeds up, whips round once, blurred, with speed lines around it,
settles upright, rests, and again (SPIN_MS, HOLD_MS). Python can't turn that many pixels in time, so
a small C program draws the rows the emblem covers (vibe-spin, /opt/vibe/src/vibe-spin.c,
built by hooks/vibe-splash) and this module draws only the rows above and below. The initramfs
starts one (--early) once the banner is up. The service takes over from it with the same
epoch, so the motion doesn't jump, and ends it once its own runs on the same framebuffer. At a
handover both are ended before the console is let go, so neither draws on the launcher.
Without the program the emblem stays still, upright; without the emblem, only the picture.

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

    python3 -m vibe.splash [--timeout S]       show it now, as root (the service does this)
    python3 -m vibe.splash --lcd-raw FILE      the LCD frame for the initramfs (its hook), and
                                               vibe-spin's data file, splash.spin, next to it

Changing the picture or the emblem (--emblem): tools/make-splash.py --out FILE on the PC, copy it
to /etc/vibe on the device, then `sudo update-initramfs -u` there. Without --out it changes the
ones VibeCardZero ships, which tools/push-to-device.sh or an image build install.
"""
import contextlib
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


def _own(name):
    """Your own picture if there is one, else the one VibeCardZero ships."""
    own = os.path.join("/etc/vibe", name)
    return own if os.path.exists(own) else os.path.join("/usr/share/vibe", name)


PICTURE = _own("splash.png")
LCD = dict(width=320, height=170, bpp=16, stride=640,           # the LCD's framebuffer
           channels=((11, 5), (5, 6), (0, 5)), origin=0)       # RGB565
TIMEOUT = 120
POLL = 0.2
MAX_PIXELS = 480 * 270          # Python unpacks it: a photo-sized one would hold up the boot

EMBLEM = _own("splash-emblem.png")
SPIN_BIN = "/usr/local/libexec/vibe-spin"               # built by hooks/vibe-splash
SPIN_DATA = "/run/vibe-spin.dat"                        # what the service's renderer reads
SPIN_PID = "/run/vibe-spin.pid"                         # the early renderer: "pid epoch_ms"
SPIN_MS, HOLD_MS = 1150, 1050                           # one turn, and the rest before it
QUICK, DEATHS = 2, 3            # this many renderers dead within QUICK s: stay still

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
def load_png(path=PICTURE, alpha=False):
    """(width, height, rows) of an 8-bit RGB or RGBA PNG, not interlaced; rows are RGB bytes,
    or RGBA ones with `alpha`."""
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
    if not 0 < width * height <= MAX_PIXELS:
        raise ValueError(f"{path}: {width}x{height} can't be used, make it 320x170")
    bpp = 3 if ctype == 2 else 4
    stride = width * bpp
    raw = zlib.decompressobj().decompress(b"".join(idat), height * (stride + 1))
    rows, prev = [], bytearray(stride)
    for y in range(height):
        at = y * (stride + 1)
        line = bytearray(raw[at + 1:at + 1 + stride])
        if raw[at]:
            _unfilter(raw[at], line, prev, bpp)
        prev = line
        if bpp == 4 and not alpha:
            line = bytearray(line)
            del line[3::4]              # alpha is ignored
        elif bpp == 3 and alpha:
            line = b"".join([line[i:i + 3] + b"\xff" for i in range(0, stride, 3)])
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


def load_picture(path=PICTURE):
    """load_png's picture. If your own can't be used, the one VibeCardZero ships."""
    shipped = os.path.join("/usr/share/vibe", os.path.basename(path))
    try:
        return load_png(path)
    except (OSError, ValueError, IndexError, struct.error, zlib.error) as e:
        if path == shipped or not path.startswith("/etc/vibe/"):
            raise
        print(f"using the standard picture: {e}", file=sys.stderr, flush=True)
        return load_png(shipped)


def load_emblem(picture, path=EMBLEM):
    """The emblem as load_png's RGBA, or None if there is none (or it can't be used)."""
    try:
        emblem = load_png(path, alpha=True)
        if not (2 <= emblem[0] <= picture[0] and 2 <= emblem[1] <= picture[1]):
            raise ValueError(f"{path}: doesn't fit on the picture")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, IndexError, struct.error, zlib.error) as e:
        print(f"no emblem: {e}", file=sys.stderr, flush=True)
        return None
    return emblem


def compose(picture, emblem):
    """The picture with the emblem upright in its middle, rounded as vibe-spin does it."""
    width, height, rows = picture
    ew, eh, erows = emblem
    x0, y0 = (width - ew) // 2, (height - eh) // 2
    out = list(rows)
    for y in range(eh):
        line, over = bytearray(rows[y0 + y]), erows[y]
        for x in range(ew):
            a = over[4 * x + 3]
            if not a:
                continue
            for c in range(3):
                at = 3 * (x0 + x) + c
                line[at] = min(255, (over[4 * x + c] * a + 127) // 255
                               + (line[at] * (255 - a) + 127) // 255)
        out[y0 + y] = bytes(line)
    return width, height, out


def spin_data(path, picture, emblem):
    """Write vibe-spin's data file (see its source)."""
    head = struct.pack("<8s6I", b"VIBESPN1", picture[0], picture[1], emblem[0], emblem[1],
                       SPIN_MS, HOLD_MS)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(head + b"".join(picture[2]) + b"".join(emblem[2]))
    os.replace(tmp, path)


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
    """The bytes of the whole framebuffer `fb` (a vibe.mirror.Framebuffer) showing the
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


def band(picture, emblem_height, fb):
    """(top, bottom): the rows of framebuffer `fb` that vibe-spin draws, placed as render()
    places the picture."""
    width, height, _ = picture
    scale = max(1, min(fb.width // width, fb.height // height))
    oh = min(fb.height, height * scale)
    y0, sy = (fb.height - oh) // 2, (height * scale - oh) // 2
    top = (height - emblem_height) // 2
    a = max(0, top * scale - sy)
    b = max(a, min(oh, (top + emblem_height) * scale - sy))
    return y0 + a, y0 + b


# the early renderer -----------------------------------------------------------------------
def _early():
    """(pid, epoch in ms) from the early renderer's pidfile, or None."""
    try:
        with open(SPIN_PID) as f:
            pid, epoch = f.read().split()
        return int(pid), int(epoch)
    except (OSError, ValueError):
        return None


def _early_args():
    """(pid, command line) of the early renderer if it still runs, else (None, [])."""
    record = _early()
    if not record or record[0] <= 1:
        return None, []
    try:                            # the pid may be someone else's by now: check who it is
        with open(f"/proc/{record[0]}/comm") as f:
            comm = f.read().strip()
        with open(f"/proc/{record[0]}/cmdline", "rb") as f:
            args = f.read().split(b"\0")
    except OSError:
        return None, []
    if comm != "vibe-spin" or b"--early" not in args:
        return None, []
    return record[0], args


def _early_on(rdev):
    """True if the early renderer draws on the framebuffer with device number `rdev`."""
    pid, args = _early_args()
    try:
        return pid is not None and os.stat(args[args.index(b"--fb") + 1]).st_rdev == rdev
    except (OSError, ValueError, IndexError):
        return False


def end_early():
    """End the initramfs's renderer, if it runs. It is gone (or a zombie) on return, so it
    can't draw over what comes next. Never raises."""
    pid, _ = _early_args()
    if pid is None:
        return
    try:
        os.kill(pid, signal.SIGKILL)
        for _ in range(50):
            with open(f"/proc/{pid}/stat") as f:
                if f.read().rpartition(")")[2].split()[0] in "ZX":
                    return
            time.sleep(0.002)
    except (OSError, IndexError):
        pass


@contextlib.contextmanager
def _held():
    """Put off the console switch (and stop) signals, so a handover can't come between
    checking that the screen is still ours and drawing on it or starting a renderer."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    try:                                # inside: a stop caught on the way in must unblock too
        signal.pthread_sigmask(signal.SIG_BLOCK,
                               {signal.SIGUSR1, signal.SIGUSR2, signal.SIGTERM})
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


# the service ------------------------------------------------------------------------------
class _Screen:
    """The banner on whichever framebuffer tty1 is shown on, kept there. With an emblem,
    vibe-spin draws the band of rows it covers and this the rest."""

    def __init__(self, picture, tty, emblem=None, seconds=TIMEOUT):
        self.picture, self.tty, self.emblem = picture, tty, emblem
        self.fb = self.frame = None
        self.key = None
        self.away = False               # handed over: nothing may be drawn
        self.pid = None                 # this service's renderer
        self.started, self.deaths = 0, 0
        self.band = None                # (top, bottom) rows left to the renderer
        self.seconds = int(seconds) + 10
        self.spins = False
        early = _early()
        self.epoch = early[1] if early else int(time.monotonic() * 1000)
        if emblem and os.access(SPIN_BIN, os.X_OK):
            try:
                spin_data(SPIN_DATA, picture, emblem)
                self.spins = True
            except OSError as e:
                print(f"the emblem stays still: {e}", file=sys.stderr, flush=True)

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
        fresh = False
        if key != self.key:
            self._leave()
            self.close()
            try:
                self.fb = Framebuffer.open(f"fb{num}")
            except OSError:
                return
            self.deaths = 0
            self.band = band(self.picture, self.emblem[1], self.fb) if self.spins else None
            self._render()
            self.key, fresh = key, bool(self.band)
        if self.band:
            self._draw(fresh)           # the picture first, then what spins on it
            self._spin()
        if not self.band:               # no renderer (any more): the whole screen is ours
            self._draw()
            with _held():
                if not self.away and self.key and _early_on(self.key[1]):
                    end_early()         # it would draw over the still picture
                    self._draw()

    def _render(self):
        """The frame for this framebuffer: the plain picture if the renderer adds the emblem,
        else with the emblem upright on it."""
        started = time.monotonic()
        picture = self.picture
        if self.emblem and not self.band:
            picture = compose(picture, self.emblem)
        self.frame = render(picture, self.fb)
        print(f"banner on {os.path.basename(self.fb.path)}, {self.fb.width}x{self.fb.height} "
              f"({time.monotonic() - started:.2f} s to render)", flush=True)

    def _parts(self):
        """(from, to) rows of the screen that this process draws."""
        if not self.band:
            return [(0, self.fb.height)]
        return [(0, self.band[0]), (self.band[1], self.fb.height)]

    def _draw(self, anyway=False):
        with _held():
            if self.away or not self.key or (not anyway and self._intact()):
                return
            fb = self.fb
            try:
                for top, bottom in self._parts():
                    if bottom > top:
                        fb.write(self.frame[top * fb.stride:bottom * fb.stride],
                                 fb.origin + top * fb.stride)
                fcntl.ioctl(fb.fd, FBIOBLANK, FB_BLANK_UNBLANK)         # the panel on
            except OSError:
                self.key = None

    def _spin(self):
        """Keep a renderer running on this framebuffer, or give the emblem up as still."""
        with _held():
            if self.away or not self.key:
                return
            if self.pid:
                try:
                    done = os.waitpid(self.pid, os.WNOHANG)[0]
                except ChildProcessError:
                    done = self.pid
                if not done:
                    # ours is under way: the early one on the same screen has done its job
                    if time.monotonic() - self.started >= POLL and _early_on(self.key[1]):
                        end_early()
                    return
                self.pid = None
                if time.monotonic() - self.started < QUICK:
                    self.deaths += 1
            if self.deaths < DEATHS:
                try:
                    self.pid = os.posix_spawn(SPIN_BIN, [
                        SPIN_BIN, "--fb", self.fb.path, "--data", SPIN_DATA,
                        "--epoch", str(self.epoch), "--seconds", str(self.seconds),
                    ], os.environ, setsigmask=[])
                    self.started = time.monotonic()
                    return
                except OSError as e:
                    print(f"can't run {SPIN_BIN}: {e}", file=sys.stderr, flush=True)
        print("the emblem stays still", flush=True)
        self.band = None
        self._render()

    def _kill(self):
        """SIGKILL and reap the renderer. Waits 0.2 s at most: a handover must not hang."""
        pid, self.pid = self.pid, None
        if not pid:
            return
        try:
            os.kill(pid, signal.SIGKILL)
            for _ in range(100):
                if os.waitpid(pid, os.WNOHANG)[0]:
                    return
                time.sleep(0.002)
        except OSError:
            pass

    def _leave(self):
        """Moving to another framebuffer: end the renderer and blank what it drew on the old
        one (the console may have been cleared already, and it drew after that)."""
        with _held():
            if self.away or not self.pid:
                return
            self._kill()
            top, bottom = self.band or (0, 0)
            try:
                self.fb.write(bytes((bottom - top) * self.fb.stride),
                              self.fb.origin + top * self.fb.stride)
            except (OSError, AttributeError):
                pass

    def stop(self):
        """Handing over, or ending: no renderer may draw from here on. Safe to call from a
        signal handler; never raises."""
        self.away = True
        try:
            self._kill()
            end_early()
        except Exception as e:                  # the console must be let go whatever happens
            print(f"couldn't end the renderer: {e}", file=sys.stderr, flush=True)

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
        """Every 8th line of the screen still holds the banner (outside the renderer's)."""
        fb, frame = self.fb, self.frame
        try:
            rows = range(0, fb.height, 8)
            if self.band:               # with the rows that border the band, however thin
                top, bottom = self.band
                rows = [y for y in (*rows, top - 1, bottom)
                        if 0 <= y < fb.height and not top <= y < bottom]
            for y in rows:
                at = y * fb.stride
                if os.pread(fb.fd, fb.stride, fb.origin + at) != frame[at:at + fb.stride]:
                    return False
        except OSError:
            return False
        return True

    def close(self):
        self._kill()                    # before the framebuffer is closed or changed
        if self.fb:
            self.fb.close()
        self.fb = None


def show(timeout=TIMEOUT, picture=PICTURE, emblem=EMBLEM):
    """Cover the screen until handed over (see the module's docstring). Run as root.

    The kernel refuses to switch away from a console in graphics mode unless a process
    manages it (VT_PROCESS, as X servers do): it then asks that process with a signal and
    switches once it agrees. So tty8 is managed here and agrees to every switch: the
    handover, Home, vibe-getty. Should this process die, the kernel gives up on asking,
    puts tty8 back in text mode and switches anyway."""
    pic = load_picture(picture)
    keep_tty1 = os.open("/dev/tty1", os.O_RDWR | os.O_NOCTTY)
    fd = os.open(f"/dev/tty{VT}", os.O_RDWR | os.O_NOCTTY)
    screen = _Screen(pic, VT, load_emblem(pic, emblem), timeout)

    def leave(*_):                  # may leave, once nothing of ours can draw any more
        try:
            screen.stop()
        finally:
            _ioctl(fd, VT_RELDISP, 1)

    def back(*_):                   # in front again
        screen.away = False
        _ioctl(fd, VT_RELDISP, VT_ACKACQ)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGUSR1, leave)
    signal.signal(signal.SIGUSR2, back)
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
        with _held():
            screen.stop()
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


def lcd_raw(path, picture=PICTURE, emblem=EMBLEM):
    """Write the LCD's whole frame (raw RGB565) for the initramfs stage to `path`, the emblem
    upright on it, and vibe-spin's data file next to it."""
    import types
    pic = load_picture(picture)
    over = load_emblem(pic, emblem)
    if over:
        spin_data(os.path.join(os.path.dirname(path), "splash.spin"), pic, over)
        pic = compose(pic, over)
    frame = render(pic, types.SimpleNamespace(**LCD))
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(frame)
    os.replace(tmp, path)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="python3 -m vibe.splash", description=__doc__.split("\n")[0])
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
        sys.exit(f"vibe.splash: {e}")
    finally:
        if not a.lcd_raw:
            end_early()                     # however the service ends


if __name__ == "__main__":
    main()
