#!/usr/bin/python3
"""Android Auto: the phone's car screen on this device, driven from the keyboard (USB-A, Host mode)."""
TITLE = "Android Auto"

# Makes the Cardputer an Android Auto head unit. Flip the side USB switch to Host and plug the phone
# into the USB-A port: the app switches the phone to Android's accessory mode (AOA) over usbfs,
# speaks the Android Auto protocol with it (TLS inside the USB stream, protobuf messages) and
# shows the phone's H.264 video on the console's screen through ffmpeg. Audio goes out through
# aplay (so a Bluetooth headset works) and the microphone comes in through arecord.
#
# One file, standard library plus curses, as every app. The protocol engine (Session) works on any
# Transport, so tools/androidauto-test.py drives it over a socket pair against a fake phone.
#
# Protocol sources followed (pinned commits; CLAUDE.md has the background):
#   opencardev/aasdk @ 9bf6adf (protobuf/ and src/), opencardev/openauto @ 4cc739b,
#   f-io/LIVI @ e16f259 (what current phones accept), uglyoldbob/android-auto @ 06c68d5.
# Where they disagree, the choice is marked below with "CONFLICT".
#
# Sections: settings, certificate, ffmpeg, usbfs, AOA, protobuf, framing and TLS, session,
# video, audio, microphone, keys, UI.
import array
import collections
import ctypes
import errno
import fcntl
import glob
import hashlib
import json
import os
import queue
import select
import shutil
import signal
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.request

from vibe import __version__ as KIT_VERSION
from vibe import console, log, mirror, tui

HEAD_UNIT = "VibeCardZero"


# ---------------------------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------------------------
DEFAULTS = {
    "dpi": 160,               # 120 | 160 | 200 | 240 | 280 | 320 (240 at 800x424 may be under the
    #                           phone's minimum layout size, so 160 is the default on the LCD too)
    "decoder": "software",    # software | hardware (h264_v4l2m2m: never run on this board yet)
    "night": "auto",          # auto | day | night
    "restrict": False,        # report "fully restricted" driving (the device has no speed source)
    "audio": "cardputer",     # cardputer | phone (the phone plays its own audio)
    "mic": True,              # declare the microphone to the phone's voice assistant
}
DPI_CHOICES = (120, 160, 200, 240, 280, 320)
NIGHT_FROM, NIGHT_TO = 19, 7      # local hours: night from 19:00 to 07:00


def appdir():
    """~/.local/share/vibe/androidauto (VIBE_AA_DIR overrides it, for the test)."""
    d = os.environ.get("VIBE_AA_DIR") or os.path.expanduser("~/.local/share/vibe/androidauto")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def load_settings(path=None):
    s = dict(DEFAULTS)
    try:
        with open(path or os.path.join(appdir(), "settings.json")) as f:
            saved = json.load(f)
        for k, v in saved.items():
            if k == "dpi":
                ok = v in DPI_CHOICES
            elif k == "decoder":
                ok = v in ("software", "hardware")
            elif k == "night":
                ok = v in ("auto", "day", "night")
            elif k == "audio":
                ok = v in ("cardputer", "phone")
            else:
                ok = k in DEFAULTS and type(v) is type(DEFAULTS[k])
            if ok:
                s[k] = v
    except (OSError, ValueError, AttributeError):
        pass
    return s


def save_settings(s, path=None):
    path = path or os.path.join(appdir(), "settings.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, path)


def effective_dpi(settings, kind=None):
    """The UI size the phone is told to draw at (it renders 800x480, shrunk to the screen: a
    higher DPI makes its UI larger). `kind` (lcd/hdmi) is no longer used: 160 either way."""
    d = settings.get("dpi", 160)
    return int(d) if d in DPI_CHOICES else 160


def is_night(settings, now=None):
    mode = settings.get("night", "auto")
    if mode == "night":
        return True
    if mode == "day":
        return False
    hour = time.localtime(now).tm_hour if now is not None else time.localtime().tm_hour
    return hour >= NIGHT_FROM or hour < NIGHT_TO


def driving_status(settings):
    """Sensor DRIVING_STATUS bits: 0 unrestricted, 31 = every restriction (no video, keyboard,
    voice, config, long messages)."""
    return 31 if settings.get("restrict") else 0


VIDEO_W, VIDEO_H = 800, 480       # codec_resolution 1, the only size this app declares


def margins(tw, th):
    """(width_margin, height_margin): the phone draws its UI centred in (800-wm) x (480-hm) with
    black around it, so the UI area has the target screen's aspect and no screen is wasted."""
    def even(n):
        return int(round(n / 2.0)) * 2
    if tw * VIDEO_H > th * VIDEO_W:       # wider than 800:480
        return 0, even(VIDEO_H - round(VIDEO_W * th / tw))
    return even(VIDEO_W - round(VIDEO_H * tw / th)), 0


# ---------------------------------------------------------------------------------------------
# certificate: the head unit's TLS client certificate, from the aasdk project
# ---------------------------------------------------------------------------------------------
CERT_COMMIT = "9bf6adf933665dee26532201719fac14a047ccf1"
CERT_URL = ("https://raw.githubusercontent.com/opencardev/aasdk/" + CERT_COMMIT +
            "/cert/headunit.%s")
# sha256 of the PEM files as raw.githubusercontent.com serves them (LF line ends; checked on
# 2026-12-07: subject JVC Kenwood, issuer Google Automotive Link, key matches the certificate).
# The same files with CRLF line ends hash to e30edc8b...890aa (crt) and 1f972938...e7022 (key): a
# copy that went through Windows. download_cert() turns CRLF into LF before checking.
CERT_SHA256 = {
    "crt": "85b5043a09b1ba9464f745e6917bdbaa2bc582fe48cb727a7787c1a832a773e4",
    "key": "9e837a172a1eef5b05cda9df9d086753639648a17f76c2c939bcbd094aa972f2",
}


class AAError(Exception):
    """Something to tell the user in plain words."""


class CertError(AAError):
    pass


def cert_paths(directory=None):
    d = directory or appdir()
    return os.path.join(d, "headunit.crt"), os.path.join(d, "headunit.key")


def cert_ready(directory=None):
    crt, key = cert_paths(directory)
    return os.path.isfile(crt) and os.path.isfile(key)


def _fetch(url):
    with urllib.request.urlopen(url, timeout=20) as r:
        return r.read(1 << 16)


def download_cert(directory=None, fetch=None):
    """Download the certificate and key (pinned commit), check their sha256, write them 0600
    and atomically. Nothing is written unless both are good."""
    fetch = fetch or _fetch
    got = {}
    for ext in ("crt", "key"):
        url = CERT_URL % ext
        try:
            data = fetch(url)
        except Exception as e:
            raise CertError(f"Could not download {os.path.basename(url)}: {e}") from e
        data = data.replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest() != CERT_SHA256[ext]:
            raise CertError(f"headunit.{ext} does not match the expected checksum; not used.")
        got[ext] = data
    for ext, path in zip(("crt", "key"), cert_paths(directory)):
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(got[ext])
        os.replace(tmp, path)
    log.info("head-unit certificate downloaded and checked")


def make_ssl_context(crt, key, seclevel0=False):
    """TLS 1.2 client context presenting the head-unit certificate; the phone's certificate is
    not verified (none of aasdk, openauto, LIVI do). The head-unit certificate's notBefore field
    is malformed for OpenSSL's verifier, so it is only ever presented, never verified.
    Default security level first; SECLEVEL=0 only when asked (after a weak-cert failure)."""
    ctxs = [False, True] if not seclevel0 else [True]
    last = None
    for low in ctxs:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2        # LIVI forces 1.2
        try:
            if low:
                ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
            ctx.load_cert_chain(crt, key)
            if low:
                log.info("TLS security level lowered to 0 for the head-unit certificate")
            return ctx
        except (ssl.SSLError, OSError) as e:
            last = e
            log.info(f"TLS context at {'level 0' if low else 'default level'}: {e}")
    raise AAError(f"Could not load the head-unit certificate: {last}")


def weak_tls_error(e):
    text = str(e).lower()
    return any(w in text for w in ("too weak", "too small", "ee key too", "ca md", "md too weak",
                                   "dh key too", "no cipher", "no shared cipher"))


# ---------------------------------------------------------------------------------------------
# ffmpeg (video decoder, written straight to the framebuffer)
# ---------------------------------------------------------------------------------------------
def find_ffmpeg():
    return shutil.which("ffmpeg")


def probe_decoder(ffmpeg):
    """'h264_v4l2m2m' (the VideoCore hardware decoder) when ffmpeg has it and the kernel
    exposes bcm2835-codec-decode, else None (software h264)."""
    if not ffmpeg:
        return None
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-decoders"], capture_output=True,
                             text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if "h264_v4l2m2m" not in out:
        return None
    for p in glob.glob("/sys/class/video4linux/video*/name"):
        try:
            if open(p).read().strip() == "bcm2835-codec-decode":
                return "h264_v4l2m2m"
        except OSError:
            pass
    return None


def pixel_format(bpp, channels):
    """ffmpeg pix_fmt for a framebuffer: the same table as libavdevice/fbdev_common.c."""
    red, green, blue = (c[0] for c in channels)
    table = {(32, 0, 8, 16): "rgba", (32, 16, 8, 0): "bgra", (32, 8, 16, 24): "argb",
             (32, 3, 2, 8): "abgr", (24, 0, 8, 16): "rgb24", (24, 16, 8, 0): "bgr24",
             (16, 11, 5, 0): "rgb565le"}
    fmt = table.get((bpp, red, green, blue))
    if not fmt:
        raise AAError(f"Unsupported screen format ({bpp} bpp).")
    return fmt


def ffmpeg_args(ffmpeg, decoder, tw, th, fb, pixfmt, wm, hm):
    """Command that decodes H.264 Annex B from stdin and writes it centred on /dev/<fb>.
    Crops away the margins, scales to fit keeping the aspect. xoffset/yoffset are options of
    the fbdev muxer (libavdevice/fbdev_enc.c)."""
    uw, uh = VIDEO_W - wm, VIDEO_H - hm
    scale = min(tw / uw, th / uh)
    ow = min(tw, max(2, int(uw * scale) // 2 * 2))
    oh = min(th, max(2, int(uh * scale) // 2 * 2))
    xoff, yoff = (tw - ow) // 2, (th - oh) // 2
    flags = "area" if ow * oh < uw * uh else "bilinear"      # area when shrinking (LCD), else bilinear
    vf = f"crop={uw}:{uh}:{wm // 2}:{hm // 2},scale={ow}:{oh}:flags={flags}"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer",
           "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0", "-f", "h264"]
    cmd += ["-c:v", decoder] if decoder else ["-threads", "3"]
    cmd += ["-i", "pipe:0", "-an", "-vf", vf, "-pix_fmt", pixfmt, "-fps_mode", "passthrough",
            "-f", "fbdev", "-xoffset", str(xoff), "-yoffset", str(yoff), f"/dev/{fb}"]
    return cmd


# ---------------------------------------------------------------------------------------------
# usbfs through ctypes
# ---------------------------------------------------------------------------------------------
class PhoneGone(Exception):
    """The transport is gone: unplugged, reset or closed."""


class WriteTimeout(PhoneGone):
    """A USB write timed out: the device is still there but not taking data (a phone waiting for
    the user to unlock it, for instance)."""


class UsbPermission(AAError):
    pass


_IOC_NONE, _IOC_WRITE, _IOC_READ = 0, 1, 2


def _ioc(direction, nr, size):
    return (direction << 30) | (size << 16) | (ord("U") << 8) | nr


class _CtrlTransfer(ctypes.Structure):          # struct usbdevfs_ctrltransfer
    _fields_ = [("bRequestType", ctypes.c_uint8), ("bRequest", ctypes.c_uint8),
                ("wValue", ctypes.c_uint16), ("wIndex", ctypes.c_uint16),
                ("wLength", ctypes.c_uint16), ("timeout", ctypes.c_uint32),
                ("data", ctypes.c_void_p)]


class _BulkTransfer(ctypes.Structure):          # struct usbdevfs_bulktransfer
    _fields_ = [("ep", ctypes.c_uint32), ("len", ctypes.c_uint32),
                ("timeout", ctypes.c_uint32), ("data", ctypes.c_void_p)]


class _Urb(ctypes.Structure):                   # struct usbdevfs_urb (56 bytes on 64-bit)
    _fields_ = [("type", ctypes.c_uint8), ("endpoint", ctypes.c_uint8), ("status", ctypes.c_int),
                ("flags", ctypes.c_uint), ("buffer", ctypes.c_void_p),
                ("buffer_length", ctypes.c_int), ("actual_length", ctypes.c_int),
                ("start_frame", ctypes.c_int), ("stream_id", ctypes.c_int),     # union with number_of_packets
                ("error_count", ctypes.c_int), ("signr", ctypes.c_uint),
                ("usercontext", ctypes.c_void_p)]


USBDEVFS_URB_TYPE_BULK = 3
USBDEVFS_CONTROL = _ioc(_IOC_READ | _IOC_WRITE, 0, ctypes.sizeof(_CtrlTransfer))
USBDEVFS_BULK = _ioc(_IOC_READ | _IOC_WRITE, 2, ctypes.sizeof(_BulkTransfer))
USBDEVFS_CLAIMINTERFACE = _ioc(_IOC_READ, 15, ctypes.sizeof(ctypes.c_uint))
USBDEVFS_RELEASEINTERFACE = _ioc(_IOC_READ, 16, ctypes.sizeof(ctypes.c_uint))
USBDEVFS_SUBMITURB = _ioc(_IOC_READ, 10, ctypes.sizeof(_Urb))
USBDEVFS_DISCARDURB = _ioc(_IOC_NONE, 11, 0)
USBDEVFS_REAPURB = _ioc(_IOC_WRITE, 12, ctypes.sizeof(ctypes.c_void_p))
USBDEVFS_REAPURBNDELAY = _ioc(_IOC_WRITE, 13, ctypes.sizeof(ctypes.c_void_p))
USBDEVFS_RESET = _ioc(_IOC_NONE, 20, 0)
USBDEVFS_CLEAR_HALT = _ioc(_IOC_READ, 21, ctypes.sizeof(ctypes.c_uint))

_libc = None


def _ioctl(fd, request, arg=None, raw=None):
    """libc ioctl (not fcntl.ioctl: ctypes drops the GIL, so a blocking transfer on one thread
    leaves the others running). Returns the result, raises OSError."""
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
        _libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
        _libc.ioctl.restype = ctypes.c_int
    ret = _libc.ioctl(fd, request, raw if arg is None else ctypes.addressof(arg))
    if ret < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    return ret


def _rd(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _hex(v):
    try:
        return int(v, 16)
    except (TypeError, ValueError):
        return None


def usb_devices(root="/sys/bus/usb/devices"):
    """Every USB device the kernel knows: dicts with vid, pid, bus, dev, dclass, ifaces
    (interface classes), product and the usbfs node."""
    found = []
    for d in sorted(glob.glob(os.path.join(root, "*"))):
        name = os.path.basename(d)
        if ":" in name:
            continue
        vid, pid = _hex(_rd(os.path.join(d, "idVendor"))), _hex(_rd(os.path.join(d, "idProduct")))
        if vid is None or pid is None:
            continue
        try:
            bus, dev = int(_rd(os.path.join(d, "busnum"))), int(_rd(os.path.join(d, "devnum")))
        except (TypeError, ValueError):
            continue
        ifaces = [_hex(_rd(p)) for p in
                  sorted(glob.glob(os.path.join(d, name + ":*", "bInterfaceClass")))]
        found.append({"sys": name, "vid": vid, "pid": pid, "bus": bus, "dev": dev,
                      "dclass": _hex(_rd(os.path.join(d, "bDeviceClass"))),
                      "ifaces": [i for i in ifaces if i is not None],
                      "product": _rd(os.path.join(d, "product")) or f"{vid:04x}:{pid:04x}",
                      "node": "/dev/bus/usb/%03d/%03d" % (bus, dev)})
    return found


def dev_key(d):
    return (d["bus"], d["dev"], d["vid"], d["pid"])


def is_accessory(d):
    return d["vid"] == 0x18D1 and 0x2D00 <= d["pid"] <= 0x2D05


def is_candidate(d):
    """Could be a phone to switch: not a hub, not only HID (keyboards, mice), not already an
    accessory."""
    if is_accessory(d) or d["dclass"] == 0x09:
        return False
    if d["ifaces"] and all(c == 0x03 for c in d["ifaces"]):
        return False
    return True


def usb_host_mode():
    """The side switch is on Host when the hub (Genesys 05e3) is present (as Settings shows it)."""
    return any(d["vid"] == 0x05E3 for d in usb_devices())


def parse_config_descriptor(raw):
    """(interface, ep_in, ep_out) of the first interface (alternate setting 0) with a bulk IN
    and a bulk OUT endpoint. `raw` is what reading a usbfs node returns: the device descriptor,
    then the configuration descriptors."""
    pos = min(18, len(raw))
    cur, eps = None, {}
    while pos + 2 <= len(raw):
        length, kind = raw[pos], raw[pos + 1]
        if length < 2:
            break
        if kind == 4 and length >= 9:           # interface descriptor
            if cur is not None and "in" in eps and "out" in eps:
                return cur, eps["in"], eps["out"]
            cur, eps = (raw[pos + 2] if raw[pos + 3] == 0 else None), {}
        elif kind == 5 and length >= 7 and cur is not None:     # endpoint descriptor
            addr, attrs = raw[pos + 2], raw[pos + 3]
            if attrs & 3 == 2:                  # bulk
                eps["in" if addr & 0x80 else "out"] = addr
        pos += length
    if cur is not None and "in" in eps and "out" in eps:
        return cur, eps["in"], eps["out"]
    return None


class UsbDevice:
    """One opened usbfs node."""

    def __init__(self, node):
        self.node = node
        deadline = time.monotonic() + 2.0       # udev applies the rule a moment after the node appears
        while True:
            try:
                self.fd = os.open(node, os.O_RDWR)
                break
            except PermissionError:
                if time.monotonic() > deadline:
                    raise UsbPermission("No permission for USB devices: the udev rule from "
                                        "VibeCardZero is missing (update the device).") from None
                time.sleep(0.1)
            except OSError as e:
                raise PhoneGone(f"cannot open {node}: {e}") from e
        self.claimed = None

    def descriptors(self):
        os.lseek(self.fd, 0, os.SEEK_SET)
        return os.read(self.fd, 4096)

    def control(self, rtype, request, value=0, index=0, data=b"", length=0, timeout=1000):
        inbound = bool(rtype & 0x80)
        n = length if inbound else len(data)
        buf = ctypes.create_string_buffer(max(n, 1))
        if not inbound and n:
            ctypes.memmove(buf, data, n)
        t = _CtrlTransfer(rtype, request, value, index, n, timeout, ctypes.addressof(buf))
        ret = _ioctl(self.fd, USBDEVFS_CONTROL, t)
        return buf.raw[:ret] if inbound else ret

    def submit_urb(self, urb):
        _ioctl(self.fd, USBDEVFS_SUBMITURB, urb)

    def discard_urb(self, urb):
        _ioctl(self.fd, USBDEVFS_DISCARDURB, raw=ctypes.addressof(urb))

    def reap_urb(self, block=False):
        """The address of a completed URB (OSError EAGAIN: none yet, when not blocking)."""
        ptr = ctypes.c_void_p()
        _ioctl(self.fd, USBDEVFS_REAPURB if block else USBDEVFS_REAPURBNDELAY, ptr)
        return ptr.value

    def bulk_write(self, ep, data, timeout_ms):
        buf = ctypes.create_string_buffer(data, len(data))
        t = _BulkTransfer(ep, len(data), timeout_ms, ctypes.addressof(buf))
        return _ioctl(self.fd, USBDEVFS_BULK, t)

    def claim(self, iface):
        for attempt in range(5):               # BUSY right after a switch: release and retry
            try:
                _ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, ctypes.c_uint(iface))
                self.claimed = iface
                return
            except OSError as e:
                if e.errno != errno.EBUSY or attempt == 4:
                    raise
                time.sleep(0.1)

    def clear_halt(self, ep):
        try:
            _ioctl(self.fd, USBDEVFS_CLEAR_HALT, ctypes.c_uint(ep))
        except OSError:
            pass

    def reset(self):
        try:
            _ioctl(self.fd, USBDEVFS_RESET)
        except OSError:
            pass

    def close(self, reset=False):
        if self.fd is None:
            return
        if self.claimed is not None:
            try:
                _ioctl(self.fd, USBDEVFS_RELEASEINTERFACE, ctypes.c_uint(self.claimed))
            except OSError:
                pass
            self.claimed = None
        if reset:                               # the phone leaves accessory mode cleanly
            self.reset()
        try:
            os.close(self.fd)
        finally:
            self.fd = None


# AOA (Android Open Accessory): vendor requests, wValue 0 (aasdk src/USB/*)
AOA_GET_PROTOCOL, AOA_SEND_STRING, AOA_START = 51, 52, 53
AOA_STRINGS = ("Android", "Android Auto", "Android Auto", "2.0.1", "", "VIBE-0001")
# manufacturer, model, description, version, uri, serial. The phone does not gate on them.


def aoa_switch(info):
    """Ask the phone to restart as an accessory. False if it doesn't speak AOA."""
    dev = UsbDevice(info["node"])
    try:
        try:
            ver = dev.control(0xC0, AOA_GET_PROTOCOL, 0, 0, length=2, timeout=1000)
        except OSError:
            return False
        if not ver or int.from_bytes(ver[:2], "little") < 1:
            return False
        for i, s in enumerate(AOA_STRINGS):
            dev.control(0x40, AOA_SEND_STRING, 0, i, s.encode() + b"\0", timeout=1000)
        try:
            dev.control(0x40, AOA_START, 0, 0, timeout=1000)
        except OSError as e:
            if e.errno not in (errno.ENODEV, errno.EPROTO, errno.EIO, errno.ESHUTDOWN):
                raise          # the phone may drop off the bus as it restarts: that is success
        return True
    finally:
        dev.close()


def wait_accessory(timeout=10.0, step=0.2):
    """The accessory device that appears after the switch, once its node is writable."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for d in usb_devices():
            if is_accessory(d) and os.access(d["node"], os.W_OK):
                return d
        time.sleep(step)
    for d in usb_devices():                     # last look: permission problem or genuinely absent?
        if is_accessory(d):
            return d
    return None


class Transport:
    """What a Session talks over. read() returns bytes, or None when nothing arrived in time;
    both raise PhoneGone when the other side is gone. write() may raise WriteTimeout (a PhoneGone)
    when the other side is there but not taking data."""

    def read(self, n, timeout):
        raise NotImplementedError

    def write(self, data, timeout=None):
        raise NotImplementedError

    def close(self):
        pass


class UsbTransport(Transport):
    """Bulk IN through one asynchronous 16 KiB URB that is always in flight (as libusb does): a
    synchronous read that times out loses the bytes it had received (devio.c do_proc_bulk), which
    would break the TLS stream; a URB just keeps waiting while we poll with a timeout.
    Writes are synchronous."""
    CHUNK = 16384
    GONE = (errno.ENODEV, errno.ESHUTDOWN, errno.EPROTO, errno.EIO, errno.EILSEQ, errno.ENOENT,
            errno.EOVERFLOW, errno.EBADF, errno.ECONNRESET)

    def __init__(self, info):
        self.dev = UsbDevice(info["node"])
        self.inflight = False
        try:
            found = parse_config_descriptor(self.dev.descriptors())
            if not found:
                raise AAError("The phone has no accessory interface.")
            self.iface, self.ep_in, self.ep_out = found
            self.dev.claim(self.iface)
        except BaseException:
            self.dev.close()
            raise
        self.buf = ctypes.create_string_buffer(self.CHUNK)
        self.urb = _Urb()
        self.urb.type, self.urb.endpoint = USBDEVFS_URB_TYPE_BULK, self.ep_in
        self.urb.buffer, self.urb.buffer_length = ctypes.addressof(self.buf), self.CHUNK
        self.poller = select.poll()
        self.poller.register(self.dev.fd, select.POLLOUT)    # usbfs: POLLOUT = a URB completed
        self.name = info["product"]

    def _submit(self):
        self.urb.status = self.urb.actual_length = 0
        try:
            self.dev.submit_urb(self.urb)
        except OSError as e:
            raise PhoneGone(f"USB submit: {e.strerror}") from e
        self.inflight = True

    def read(self, n, timeout):
        if not self.inflight:
            self._submit()
        events = self.poller.poll(max(1, int(timeout * 1000)))
        if not events:
            return None                         # the URB stays in flight: nothing is lost
        if not events[0][1] & select.POLLOUT:
            raise PhoneGone("USB device went away")
        try:
            ptr = self.dev.reap_urb()
        except OSError as e:
            if e.errno == errno.EAGAIN:
                return None
            raise PhoneGone(f"USB reap: {e.strerror}") from e
        if ptr != ctypes.addressof(self.urb):
            raise PhoneGone("USB reaped an unknown URB")
        self.inflight = False
        status = self.urb.status
        if status < 0:
            if -status == errno.EPIPE:
                self.dev.clear_halt(self.ep_in)
                return None                     # resubmitted on the next call
            raise PhoneGone(f"USB read: {os.strerror(-status)}")
        data = ctypes.string_at(self.buf, self.urb.actual_length)
        self._submit()                          # next one in flight before the data is used
        return data

    def write(self, data, timeout=None):
        ms = 10000 if timeout is None else max(1, int(timeout * 1000))    # send timeout 10 s
        for i in range(0, len(data), self.CHUNK):
            part = data[i:i + self.CHUNK]
            try:
                sent = self.dev.bulk_write(self.ep_out, part, ms)
            except OSError as e:
                if e.errno == errno.ETIMEDOUT:
                    raise WriteTimeout("USB write timed out") from e
                raise PhoneGone(f"USB write: {e.strerror}") from e
            if sent != len(part):
                raise PhoneGone("USB write came up short")

    def _drain(self):
        """Discard the URB in flight and wait for the kernel to hand it back."""
        if not self.inflight:
            return
        try:
            self.dev.discard_urb(self.urb)
        except OSError:
            pass
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            if not self.poller.poll(100):
                continue
            try:
                self.dev.reap_urb()
                break
            except OSError as e:
                if e.errno != errno.EAGAIN:
                    break
        self.inflight = False

    def close(self):
        try:
            self._drain()
        finally:
            self.dev.close(reset=True)


# ---------------------------------------------------------------------------------------------
# protobuf (proto2 wire format, just what Android Auto uses)
# ---------------------------------------------------------------------------------------------
class ProtoError(ValueError):
    pass


def _varint(n):
    if n < 0:
        n += 1 << 64                            # negative int32/int64: ten bytes
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def f_varint(tag, n):
    return _varint(tag << 3) + _varint(int(n))


def f_bool(tag, b):
    return f_varint(tag, 1 if b else 0)


def f_bytes(tag, b):
    return _varint(tag << 3 | 2) + _varint(len(b)) + bytes(b)


def f_str(tag, s):
    return f_bytes(tag, s.encode())


def f_msg(tag, *parts):
    return f_bytes(tag, b"".join(parts))


def f_packed(tag, ints):
    return f_bytes(tag, b"".join(_varint(i) for i in ints))


def _read_varint(buf, pos):
    shift = result = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise ProtoError("bad varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def parse(buf):
    """{tag: [values]}: unsigned ints for varints and fixed fields, bytes for length-delimited."""
    buf = bytes(buf)
    out, pos = {}, 0
    while pos < len(buf):
        key, pos = _read_varint(buf, pos)
        tag, wire = key >> 3, key & 7
        if tag == 0:
            raise ProtoError("field 0")
        if wire == 0:
            val, pos = _read_varint(buf, pos)
        elif wire == 2:
            n, pos = _read_varint(buf, pos)
            if pos + n > len(buf):
                raise ProtoError("truncated field")
            val, pos = buf[pos:pos + n], pos + n
        elif wire in (1, 5):
            n = 8 if wire == 1 else 4
            if pos + n > len(buf):
                raise ProtoError("truncated fixed field")
            val, pos = int.from_bytes(buf[pos:pos + n], "little"), pos + n
        else:
            raise ProtoError(f"unsupported wire type {wire}")
        out.setdefault(tag, []).append(val)
    return out


def get(msg, tag, default=None):
    v = msg.get(tag)
    return v[0] if v else default


def s32(v):
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v >= 1 << 31 else v


def s64(v):
    v &= (1 << 64) - 1
    return v - (1 << 64) if v >= 1 << 63 else v


def unpack_varints(b):
    out, pos = [], 0
    while pos < len(b):
        v, pos = _read_varint(b, pos)
        out.append(v)
    return out


# ---------------------------------------------------------------------------------------------
# framing, TLS
# ---------------------------------------------------------------------------------------------
CH_CONTROL, CH_SENSOR, CH_VIDEO, CH_MEDIA, CH_SPEECH, CH_SYSTEM, CH_INPUT, CH_MIC = 0, 1, 3, 4, 5, 6, 8, 9
# CONFLICT: the rust crate numbers channels 0..7 in order; aasdk and LIVI use these ids. Followed
# aasdk/LIVI (ChannelId enum).

FLAG_FIRST, FLAG_LAST, FLAG_BULK, FLAG_CONTROL, FLAG_ENC = 0x01, 0x02, 0x03, 0x04, 0x08
MAX_FRAME = 0x4000

VERSION_TIMEOUT = 30.0         # seconds to wait for the version answer (first-time setup can pause it)
TLS_TIMEOUT = 60.0
FIRST_WRITE_PATIENCE = 60.0
AUD = b"\x00\x00\x00\x01\x09\xf0"      # H.264 access unit delimiter, written after each frame
VERSION = (1, 6)        # CONFLICT: aasdk sends 1.6, rust 1.1, LIVI 6.1. Followed aasdk newdev.
# Frame rate enum. CONFLICT: opencardev aasdk/LIVI protos have 60 = 1, 30 = 2; f1xpl/aasdk, rust
# and gartnera have 30 = 1, 60 = 2. Followed the opencardev protos pinned for the certificate.
VIDEO_FPS_30 = 2

# control channel message ids (ControlMessageType.proto)
M_VERSION_REQ, M_VERSION_RESP, M_SSL, M_AUTH, M_SDR_REQ, M_SDR = 1, 2, 3, 4, 5, 6
M_OPEN_REQ, M_OPEN_RESP, M_CLOSE = 7, 8, 9
M_PING_REQ, M_PING_RESP, M_NAV_REQ, M_NAV_NOTIFY = 11, 12, 13, 14
M_BYE_REQ, M_BYE_RESP, M_VOICE, M_AUDIO_FOCUS_REQ, M_AUDIO_FOCUS = 15, 16, 17, 18, 19
# media / service message ids
AV_DATA, AV_CODEC_CONFIG = 0x0000, 0x0001
AV_SETUP, AV_START, AV_STOP, AV_CONFIG, AV_ACK = 0x8000, 0x8001, 0x8002, 0x8003, 0x8004
AV_MIC_REQ, AV_MIC_RESP, AV_FOCUS_REQ, AV_FOCUS = 0x8005, 0x8006, 0x8007, 0x8008
IN_REPORT, IN_BINDING_REQ, IN_BINDING_RESP = 0x8001, 0x8002, 0x8003
SENSOR_START, SENSOR_START_RESP, SENSOR_BATCH = 0x8001, 0x8002, 0x8003

SENSOR_NIGHT, SENSOR_DRIVING = 10, 13

# audio formats, in one place: what is declared in service discovery is what is played
MEDIA_FMT = (48000, 16, 2)
SPEECH_FMT = (16000, 16, 1)         # guidance and system sounds
MIC_FMT = (16000, 16, 1)
PLAY_FMT = MEDIA_FMT                # aplay's format: everything is converted to it


def now_us():
    return time.monotonic_ns() // 1000


class FrameParser:
    """Bytes in, frames (channel, flags, payload) out. A FIRST fragment has an 8-byte header (the
    total size follows the length); every other frame 4 bytes."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data
        frames = []
        while len(self.buf) >= 4:
            chan, flags = self.buf[0], self.buf[1]
            size = (self.buf[2] << 8) | self.buf[3]
            hdr = 8 if flags & 3 == FLAG_FIRST else 4
            if len(self.buf) < hdr + size:
                break
            frames.append((chan, flags, bytes(self.buf[hdr:hdr + size])))
            del self.buf[:hdr + size]
        return frames


class Tls:
    """The SSLObject and its two memory BIOs. Not thread-safe: the Session holds a lock."""

    def __init__(self, ctx):
        self.inc, self.out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.obj = ctx.wrap_bio(self.inc, self.out, server_side=False)

    def handshake(self, data=b""):
        """(bytes to send, done)"""
        if data:
            self.inc.write(data)
        try:
            self.obj.do_handshake()
            done = True
        except ssl.SSLWantReadError:
            done = False
        return self.out.read(), done

    def encrypt(self, plain):
        self.obj.write(plain)
        return self.out.read()

    def decrypt(self, data):
        self.inc.write(data)
        chunks = []
        while True:
            try:
                c = self.obj.read(65536)
            except (ssl.SSLWantReadError, ssl.SSLZeroReturnError):
                break
            if not c:
                break
            chunks.append(c)
        return b"".join(chunks)


# ---------------------------------------------------------------------------------------------
# keys: what the keyboard sends to the phone (Android KeyEvent codes)
# ---------------------------------------------------------------------------------------------
K_HOME, K_BACK, K_UP, K_DOWN, K_LEFT, K_RIGHT, K_CENTER = 3, 4, 19, 20, 21, 22, 23
K_SEARCH, K_PLAY_PAUSE, K_NEXT, K_PREVIOUS = 84, 85, 87, 88
K_ROTARY, K_MEDIA, K_NAVIGATION, K_TEL = 65536, 65537, 65538, 65540     # Android Auto's own

KEYMAP = {
    tui.UP: ("key", K_UP), tui.DOWN: ("key", K_DOWN), tui.LEFT: ("key", K_LEFT),
    tui.RIGHT: ("key", K_RIGHT), tui.ENTER: ("key", K_CENTER), tui.BACK: ("key", K_BACK),
    tui.TAB: ("rotary", 1), ",": ("rotary", -1), ".": ("rotary", 1),
    "a": ("key", K_HOME), "m": ("key", K_MEDIA), "n": ("key", K_NAVIGATION),
    "p": ("key", K_TEL), "v": ("key", K_SEARCH),
    "[": ("key", K_PREVIOUS), "]": ("key", K_NEXT), "/": ("key", K_PLAY_PAUSE),
}
SUPPORTED_KEYS = sorted({c for k, c in KEYMAP.values() if k == "key"} | {K_ROTARY})

KEY_HELP = """\
Arrows / f x z c / k j h l   move
Enter or Space               select
Esc, q or Backspace          back
Tab or .  /  ,               rotary right / left
a   Android Auto home
m   media      n   navigation
p   phone      v   voice assistant
[   previous   ]   next track
/   play / pause

Ctrl+C or holding Esc leaves Android Auto."""


# ---------------------------------------------------------------------------------------------
# session: the protocol engine, over any Transport
# ---------------------------------------------------------------------------------------------
class VideoError(Exception):
    pass


class _EndSession(Exception):
    pass


class Session:
    """One Android Auto connection. Runs a reader thread (handshake, then every message) and a
    ping thread. Sinks are injected: video (start/write/stop), audio (play/stop), mic
    (start/stop), so a test can stand in for ffmpeg, aplay and arecord.

    Ends (ended is set) when the phone goes, says goodbye, stops answering, the decoder dies,
    or close() is called; `reason` and `code` say why."""

    def __init__(self, transport, ctx, settings, target_kind, target_size, video, audio=None,
                 mic=None, version_timeout=VERSION_TIMEOUT, first_write_patience=FIRST_WRITE_PATIENCE,
                 leftover=False):
        self.transport, self.ctx, self.settings = transport, ctx, settings
        self.kind, (self.tw, self.th) = target_kind, target_size
        self.video, self.audio, self.mic = video, audio, mic
        self.version_timeout = version_timeout
        self.first_write_patience = first_write_patience
        self.leftover = leftover        # the phone was already in accessory mode: if it doesn't
        #                                 take the version request, the app resets it and re-switches
        self.version_sent = False
        self.waiting_unlock = False     # the first write is timing out: the phone wants the user
        self.wm, self.hm = margins(self.tw, self.th)
        self.dpi = effective_dpi(settings, target_kind)
        self.use_audio = settings.get("audio", "cardputer") == "cardputer"
        self.use_mic = bool(settings.get("mic", True))
        self.ended = threading.Event()
        self.reason, self.code = "", ""
        self.state = "version"          # version -> tls -> run
        self.parser, self.partial = FrameParser(), {}
        # SSLObject is not thread-safe: tls_lock is held only while encrypting or decrypting.
        # wlock orders whole messages onto the wire (encrypt + USB write), so a stalled USB write
        # never blocks the reader's decryption.
        self.tls_lock = threading.Lock()
        self.wlock = threading.Lock()
        self._fin = threading.Lock()
        self.tls = None
        self.t0 = self.last_rx = time.monotonic()
        self.ping_interval, self.ping_timeout = 1.5, 8.0        # the phone's numbers, if it sends any
        self.av = {}                    # channel -> {"session": id, "on": bool}
        self.opened = set()
        self.sensors = set()
        self.night = False
        self.mic_open = False
        self.video_on = False
        self.tls_weak = False
        self.unknown = set()
        self.threads = []

    # lifecycle -------------------------------------------------------------------------------
    def start(self):
        self.tls = Tls(self.ctx)
        r = threading.Thread(target=self._run, name="aa-reader", daemon=True)
        p = threading.Thread(target=self._ping_loop, name="aa-ping", daemon=True)
        self.threads = [r, p]
        r.start()
        p.start()

    def finish(self, reason, code="end"):
        with self._fin:
            if self.ended.is_set():
                return
            self.reason, self.code = reason, code
            self.ended.set()
        log.info(f"android auto session ended ({code}): {reason}")

    def close(self):
        """Polite ending, bounded to about half a second, then everything stopped."""
        if self.state == "run" and not self.ended.is_set():
            try:
                self._send(CH_CONTROL, M_BYE_REQ, f_varint(1, 1), timeout=0.5)    # reason 1: user selection
                self.ended.wait(0.5)                                    # its ByeByeResponse ends us
            except Exception:
                pass
        self.finish("stopped", "user")
        if self.threads:
            self.threads[0].join(0.5)
        for name, sink, fn in (("video", self.video, "stop"), ("audio", self.audio, "stop"),
                               ("mic", self.mic, "stop")):
            if sink is not None:
                try:
                    getattr(sink, fn)()
                except Exception as e:
                    log.error(e, ui_context=False, where=f"stopping {name}")
        for t in self.threads:
            t.join(1.5)

    def wait(self, timeout):
        return self.ended.wait(timeout)

    # sending ---------------------------------------------------------------------------------
    def _send(self, chan, mid, body=b"", enc=True, control=False, timeout=None):
        """One message as one or more frames. Each chunk of at most 0x4000 bytes is its own TLS
        record. Total-size field on a first fragment: plaintext size including the message id
        (aasdk; every receiver ignores it, LIVI puts the ciphertext size there)."""
        plain = struct.pack(">H", mid) + body
        base = (FLAG_ENC if enc else 0) | (FLAG_CONTROL if control else 0)
        if len(plain) <= MAX_FRAME:               # split only when over 0x4000 (aasdk splits at >=)
            pieces = [(base | FLAG_BULK, plain)]
        else:
            parts = [plain[i:i + MAX_FRAME] for i in range(0, len(plain), MAX_FRAME)]
            pieces = [(base | (FLAG_FIRST if i == 0 else FLAG_LAST if i == len(parts) - 1 else 0), p)
                      for i, p in enumerate(parts)]
        if not self.wlock.acquire(timeout=-1 if timeout is None else timeout):
            raise WriteTimeout("another write is stuck")
        try:
            out = []
            for flags, piece in pieces:
                if enc:
                    with self.tls_lock:
                        data = self.tls.encrypt(piece)
                else:
                    data = piece
                hdr = bytes((chan, flags)) + struct.pack(">H", len(data))
                if flags & 3 == FLAG_FIRST:
                    hdr += struct.pack(">I", len(plain))
                out.append(hdr + data)
            self.transport.write(b"".join(out), timeout)
        finally:
            self.wlock.release()

    def _try_send(self, *args, **kw):
        """For threads other than the reader: a dead phone ends the session instead of raising."""
        try:
            self._send(*args, **kw)
            return True
        except PhoneGone as e:
            self.finish(f"phone disconnected ({e})", "gone")
        except Exception as e:
            log.error(e, ui_context=False, where="sending")
            self.finish(f"error while sending: {e}", "error")
        return False

    # reading ---------------------------------------------------------------------------------
    def _run(self):
        try:
            self._first_write()
            self.t0 = time.monotonic()      # the version answer's clock starts once the request is out
            self.version_sent = True
            log.info(f"android auto: version request {VERSION[0]}.{VERSION[1]} sent")
            while not self.ended.is_set():
                data = self.transport.read(16384, 0.2)
                if data:
                    for frame in self.parser.feed(data):
                        self._on_frame(*frame)
                self._check_timeouts()
        except PhoneGone as e:
            if self.leftover and not self.version_sent:
                self.finish("the accessory did not take the version request", "noversion")
            else:
                self.finish(f"phone disconnected ({e})", "gone")
        except _EndSession:
            pass
        except Exception as e:
            log.error(e, ui_context=False, where="android auto session")
            self.finish(f"internal error: {type(e).__name__}: {e}", "error")

    def _first_write(self):
        """The version request. A phone that is waiting to be unlocked (or for its first-time
        'new car' prompts) may not take it for a while: retry on a timeout while the device is
        still there, up to first_write_patience seconds."""
        deadline = time.monotonic() + self.first_write_patience
        while True:
            try:
                self._send(CH_CONTROL, M_VERSION_REQ, struct.pack(">HH", *VERSION), enc=False, timeout=2.0)
                self.waiting_unlock = False
                return
            except WriteTimeout:
                if self.ended.is_set():
                    raise _EndSession()
                if time.monotonic() >= deadline:
                    raise
                self.waiting_unlock = True      # the screen says "Unlock your phone"
                self.ended.wait(0.05)

    def _check_timeouts(self):
        now = time.monotonic()
        problem = self.video.problem() if self.video is not None and self.video_on else None
        if problem:
            self.finish(problem, "video")
        elif self.state == "version" and now - self.t0 > self.version_timeout:
            self.finish("the phone did not answer", "noversion")
        elif self.state == "tls" and now - self.t0 > TLS_TIMEOUT:
            self.finish("the phone did not finish the handshake", "handshake")
        elif self.state == "run" and self.video_on and now - self.last_rx > self.ping_timeout:
            # the silence rule starts with the video: before that the phone may be waiting for
            # the user, and only USB errors or the limits above end the session
            self.finish("phone stopped answering", "timeout")

    def _on_frame(self, chan, flags, payload):
        self.last_rx = time.monotonic()
        if flags & FLAG_ENC:
            if self.state != "run" and self.tls is None:
                return
            with self.tls_lock:     # decrypt every encrypted frame in arrival order, then reassemble
                payload = self.tls.decrypt(payload)
        kind = flags & 3
        if kind == FLAG_BULK:
            msg = payload
        elif kind == FLAG_FIRST:
            self.partial[chan] = bytearray(payload)
            return
        else:
            buf = self.partial.get(chan)
            if buf is None:
                return              # a fragment whose start we never saw
            buf += payload
            if kind != FLAG_LAST:
                return
            msg = bytes(self.partial.pop(chan))
        if len(msg) < 2:
            return
        mid = struct.unpack(">H", msg[:2])[0]
        try:
            self._dispatch(chan, mid, msg[2:], bool(flags & FLAG_ENC))
        except (PhoneGone, _EndSession):
            raise
        except VideoError as e:
            self.finish(str(e), "video")
            raise _EndSession()
        except Exception as e:      # one bad message must not end the session
            log.error(e, ui_context=False, where=f"message {mid:#06x} on channel {chan}")

    def _dispatch(self, chan, mid, body, enc):
        if chan == CH_CONTROL:
            return self._control(mid, body, enc)
        if mid == M_OPEN_REQ:
            return self._channel_open(chan, body)
        if mid == M_CLOSE:
            return self._channel_close(chan)
        handler = {CH_SENSOR: self._sensor, CH_INPUT: self._input, CH_MIC: self._mic_channel,
                   CH_VIDEO: self._av_sink, CH_MEDIA: self._av_sink, CH_SPEECH: self._av_sink,
                   CH_SYSTEM: self._av_sink}.get(chan)
        if handler is None:
            self._unknown(chan, mid)
        elif handler == self._av_sink:
            handler(chan, mid, body)
        else:
            handler(mid, body)

    def _unknown(self, chan, mid):
        if (chan, mid) not in self.unknown:
            self.unknown.add((chan, mid))
            log.info(f"android auto: ignoring message {mid:#06x} on channel {chan}")

    # control channel -------------------------------------------------------------------------
    def _control(self, mid, body, enc):
        if mid == M_VERSION_RESP:
            self._version(body)
        elif mid == M_SSL:
            self._ssl(body)
        elif mid == M_SDR_REQ:
            self._send(CH_CONTROL, M_SDR, self.build_sdr())
            log.info("android auto: service discovery answered")
        elif mid == M_PING_REQ:
            stamp = get(parse(body), 1, 0)
            self._send(CH_CONTROL, M_PING_RESP, f_varint(1, stamp), enc=enc)     # echo; plain or encrypted
        elif mid == M_PING_RESP:
            pass
        elif mid == M_NAV_REQ:
            self._send(CH_CONTROL, M_NAV_NOTIFY, f_varint(1, 2))          # projected, as openauto
        elif mid == M_AUDIO_FOCUS_REQ:
            req = s32(get(parse(body), 1, 1))
            state = {1: 1, 2: 2, 3: 2}.get(req, 3)                         # LIVI's mapping
            self._send(CH_CONTROL, M_AUDIO_FOCUS, f_varint(1, state) + f_bool(2, False))
        elif mid == M_BYE_REQ:
            self._send(CH_CONTROL, M_BYE_RESP, b"")
            self.finish("the phone closed Android Auto", "bye")
            raise _EndSession()
        elif mid == M_BYE_RESP:
            self.finish("the phone said goodbye", "bye")
            raise _EndSession()
        elif mid == M_VOICE:
            log.info("android auto: voice session " + ("start" if get(parse(body), 1) == 1 else "end"))
        else:
            self._unknown(CH_CONTROL, mid)

    def _version(self, body):
        if self.state != "version":
            return
        if len(body) < 6:
            return self.finish("bad version answer", "version")
        major, minor, status = struct.unpack(">HHH", body[:6])
        log.info(f"android auto: phone speaks {major}.{minor}, status {status:#x}")
        if status != 0:
            self.finish("the phone does not support this Android Auto version", "version")
            raise _EndSession()
        # Newer phones add VersionResponseOptions{ConnectionConfiguration{PingConfiguration}}:
        # tags from aasdk's PingConfiguration.proto (timeout 1, interval 2). Parse leniently.
        if len(body) > 6:
            try:
                ping = parse(get(parse(get(parse(body[6:]), 1, b"")), 1, b""))
                interval, timeout = get(ping, 2), get(ping, 1)
                if interval:
                    self.ping_interval = min(max(interval / 1000.0, 0.1), 10.0)
                if timeout:
                    self.ping_timeout = min(max(timeout / 1000.0, 2.0), 60.0)
            except (ProtoError, TypeError):
                pass
        self.state = "tls"
        self.t0 = time.monotonic()
        self._tls_step(b"")

    def _tls_step(self, data):
        try:
            with self.tls_lock:
                out, done = self.tls.handshake(data)
        except ssl.SSLError as e:
            self.tls_weak = weak_tls_error(e)
            self.finish(f"TLS handshake failed: {e}", "tls")
            raise _EndSession()
        if out:
            self._send(CH_CONTROL, M_SSL, out, enc=False)
        if done:
            self._send(CH_CONTROL, M_AUTH, f_varint(1, 0), enc=False)        # AuthResponse OK: 08 00
            self.state = "run"
            self.last_rx = time.monotonic()
            log.info("android auto: TLS up, authenticated")

    def _ssl(self, body):
        if self.state == "tls":
            self._tls_step(body)

    def _ping_loop(self):
        while not self.ended.wait(self.ping_interval):
            if self.state != "run":
                continue
            if not self._try_send(CH_CONTROL, M_PING_REQ, f_varint(1, now_us())):
                return

    # channels --------------------------------------------------------------------------------
    def _channel_open(self, chan, body):
        self._send(chan, M_OPEN_RESP, f_varint(1, 0), control=True)
        self.opened.add(chan)
        log.info(f"android auto: channel {chan} open")

    def _channel_close(self, chan):
        self.opened.discard(chan)
        if chan == CH_MIC:
            self._mic_stop()
        elif chan == CH_VIDEO and self.video_on:
            self.video_on = False
        elif chan in (CH_MEDIA, CH_SPEECH, CH_SYSTEM):
            self.av.pop(chan, None)
        elif chan == CH_SENSOR:
            self.sensors.clear()

    # video, audio sinks ----------------------------------------------------------------------
    def _focus(self):
        self._send(CH_VIDEO, AV_FOCUS, f_varint(1, 1) + f_bool(2, False))      # projected, solicited

    def _ack(self, chan):
        st = self.av.get(chan, {})
        self._try_send(chan, AV_ACK, f_varint(1, st.get("session", 0)) + f_varint(2, 1))

    def _av_sink(self, chan, mid, body):
        st = self.av.setdefault(chan, {"session": 0, "on": False})
        if mid == AV_SETUP:
            # CONFIG: ready, max_unacked 1 (openauto), configuration 0
            self._send(chan, AV_CONFIG, f_varint(1, 2) + f_varint(2, 1) + f_varint(3, 0))
            if chan == CH_VIDEO:
                self._focus()
        elif mid == AV_START:
            st["session"], st["on"] = s32(get(parse(body), 1, 0)), True
            if chan == CH_VIDEO:
                try:
                    self.video.start()
                except OSError as e:
                    raise VideoError(f"cannot start the video decoder: {e}") from e
                self.video_on = True
                log.info("android auto: video started")
        elif mid == AV_STOP:
            st["on"] = False
        elif mid == AV_CODEC_CONFIG:
            if chan == CH_VIDEO and self.video_on:
                self.video.submit(body, config=True, done=lambda: self._ack(chan))
            else:
                self._ack(chan)     # always ack every DATA and CODEC_CONFIG
        elif mid == AV_DATA:
            pcm = body[8:]          # 8-byte timestamp (us), then the media
            if chan == CH_VIDEO and self.video_on:
                # ffmpeg's raw H.264 parser only emits a frame once the next one starts: an
                # access unit delimiter after each frame makes it show at once. The video ack
                # (the flow control) goes out when the writer thread has written it to the decoder.
                self.video.submit(pcm + AUD, done=lambda: self._ack(chan))
            else:
                if chan != CH_VIDEO and self.audio is not None and self.use_audio:
                    self.audio.play({CH_MEDIA: "media", CH_SPEECH: "speech", CH_SYSTEM: "system"}[chan], pcm)
                self._ack(chan)
        elif mid == AV_FOCUS_REQ and chan == CH_VIDEO:
            self._focus()           # always projected
        else:
            self._unknown(chan, mid)

    # input -----------------------------------------------------------------------------------
    def _input(self, mid, body):
        if mid == IN_BINDING_REQ:
            self._send(CH_INPUT, IN_BINDING_RESP, f_varint(1, 0))
        else:
            self._unknown(CH_INPUT, mid)

    def send_key(self, code):
        """Press then release a key."""
        if CH_INPUT not in self.opened or self.ended.is_set():
            return False
        stamp = now_us()
        for down in (True, False):
            key = f_varint(1, code) + f_bool(2, down) + f_varint(3, 0)
            if not self._try_send(CH_INPUT, IN_REPORT, f_varint(1, stamp) + f_msg(4, f_msg(1, key))):
                return False
        return True

    def send_rotary(self, delta):
        if CH_INPUT not in self.opened or self.ended.is_set():
            return False
        rel = f_varint(1, K_ROTARY) + f_varint(2, delta)
        return self._try_send(CH_INPUT, IN_REPORT, f_varint(1, now_us()) + f_msg(6, f_msg(1, rel)))

    # sensors ---------------------------------------------------------------------------------
    def _sensor(self, mid, body):
        if mid != SENSOR_START:
            return self._unknown(CH_SENSOR, mid)
        kind = s32(get(parse(body), 1, 0))
        self._send(CH_SENSOR, SENSOR_START_RESP, f_varint(1, 0))
        self.sensors.add(kind)
        self._sensor_batch(kind)

    def _sensor_batch(self, kind):
        if kind == SENSOR_DRIVING:
            data = f_msg(13, f_varint(1, driving_status(self.settings)))
        elif kind == SENSOR_NIGHT:
            data = f_msg(10, f_bool(1, self.night))
        else:
            return
        self._send(CH_SENSOR, SENSOR_BATCH, data)

    def set_night(self, night):
        if night != self.night:
            self.night = night
            if SENSOR_NIGHT in self.sensors:
                self._try_send(CH_SENSOR, SENSOR_BATCH, f_msg(10, f_bool(1, night)))

    # microphone ------------------------------------------------------------------------------
    def _mic_channel(self, mid, body):
        if mid == AV_SETUP:
            self._send(CH_MIC, AV_CONFIG, f_varint(1, 2) + f_varint(2, 1) + f_varint(3, 0))
        elif mid == AV_MIC_REQ:
            if get(parse(body), 1, 0):
                self._send(CH_MIC, AV_MIC_RESP, f_varint(1, 0) + f_varint(2, 1))
                # CONFLICT: aasdk does not send START on the mic channel, LIVI (2026) does.
                self._send(CH_MIC, AV_START, f_varint(1, 1) + f_varint(2, 0))
                if self.mic is not None and not self.mic_open:
                    self.mic_open = True
                    self.mic.start(self._mic_data)
                    log.info("android auto: microphone open")
            else:
                self._mic_stop()
                self._send(CH_MIC, AV_MIC_RESP, f_varint(1, 0) + f_varint(2, 1))
        elif mid not in (AV_ACK, AV_STOP):
            self._unknown(CH_MIC, mid)

    def _mic_stop(self):
        if self.mic_open and self.mic is not None:
            self.mic_open = False
            self.mic.stop()

    def _mic_data(self, pcm):
        if self.mic_open and not self.ended.is_set():
            self._try_send(CH_MIC, AV_DATA, struct.pack(">Q", now_us()) + pcm)

    # service discovery -----------------------------------------------------------------------
    def build_sdr(self):
        def audio_sink(chan, stream, fmt):
            cfg = f_varint(1, fmt[0]) + f_varint(2, fmt[1]) + f_varint(3, fmt[2])
            sink = f_varint(1, 1) + f_varint(2, stream) + f_msg(3, cfg)   # PCM; 1 guidance 2 system 3 media
            return f_varint(1, chan) + f_msg(3, sink)

        services = []
        services.append(f_varint(1, CH_SENSOR) + f_msg(2, f_msg(1, f_varint(1, SENSOR_DRIVING)),
                                                       f_msg(1, f_varint(1, SENSOR_NIGHT))))
        video = (f_varint(1, 1) + f_varint(2, VIDEO_FPS_30) + f_varint(3, self.wm) +
                 f_varint(4, self.hm) + f_varint(5, self.dpi) + f_varint(10, 3))
        services.append(f_varint(1, CH_VIDEO) +
                        f_msg(3, f_varint(1, 3), f_msg(4, video), f_bool(5, True)))
        if self.use_audio:
            services.append(audio_sink(CH_MEDIA, 3, MEDIA_FMT))
            services.append(audio_sink(CH_SPEECH, 1, SPEECH_FMT))
            services.append(audio_sink(CH_SYSTEM, 2, SPEECH_FMT))
        # input: keys and the rotary only, no touchscreen (openauto omits it too)
        services.append(f_varint(1, CH_INPUT) + f_msg(4, f_packed(1, SUPPORTED_KEYS)))
        if self.use_mic:
            cfg = f_varint(1, MIC_FMT[0]) + f_varint(2, MIC_FMT[1]) + f_varint(3, MIC_FMT[2])
            services.append(f_varint(1, CH_MIC) + f_msg(5, f_varint(1, 1), f_msg(2, cfg), f_bool(3, True)))
        info = [HEAD_UNIT, "CardputerZero", "2026", "vibe-001", HEAD_UNIT, "CardputerZero", "1", KIT_VERSION]
        # PingConfiguration tags, from aasdk's PingConfiguration.proto: timeout 1, interval 2,
        # high latency threshold 3, tracked ping count 4 (the notes' table has them differently).
        ping = (f_varint(1, int(self.ping_timeout * 1000)) + f_varint(2, int(self.ping_interval * 1000)) +
                f_varint(3, 200) + f_varint(4, 5))
        out = [f_msg(1, s) for s in services]
        out += [f_str(2, info[0]), f_str(3, info[1]), f_str(4, info[2]), f_str(5, info[3]),
                f_varint(6, 0),                                    # driver position: left-hand drive
                f_str(7, info[4]), f_str(8, info[5]), f_str(9, info[6]), f_str(10, info[7]),
                f_str(14, HEAD_UNIT),
                f_msg(16, f_msg(1, ping)),
                f_msg(17, *[f_str(i + 1, v) for i, v in enumerate(info)])]
        return b"".join(out)


# ---------------------------------------------------------------------------------------------
# video: H.264 into ffmpeg, which draws on the framebuffer
# ---------------------------------------------------------------------------------------------
def _terminate(proc, wait=0.3):
    """Stop a child (and its whole process group, as it was started in its own session):
    SIGTERM, then SIGKILL. Kill first, close pipes after: a thread blocked writing to the child
    holds the pipe's lock, so closing first would block on it."""
    if proc is None or proc.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            try:
                proc.send_signal(sig)
            except OSError:
                pass
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            pass


def _write_all(f, data):
    """Write everything to an unbuffered pipe (a buffered one keeps data it could not flush and
    complains again when it is garbage collected)."""
    mv = memoryview(data)
    while len(mv):
        mv = mv[f.write(mv):]


def _close_pipes(proc):
    for f in (proc.stdin, proc.stdout, proc.stderr):
        if f is not None:
            try:
                f.close()
            except (OSError, ValueError):
                pass


def nal_types(data):
    """NAL unit types of the Annex B units in `data` (start code 00 00 01, as in 00 00 00 01)."""
    i = data.find(b"\x00\x00\x01")
    while i != -1 and i + 3 < len(data):
        yield data[i + 3] & 0x1F
        i = data.find(b"\x00\x00\x01", i + 3)


class VideoSink:
    """H.264 Annex B into ffmpeg's stdin through a writer thread, so the USB reader never waits
    on a child. The writer calls each frame's `done` (the video ack, the flow control) once the
    frame is written. A decoder that stops taking data for STALL_S ends the session (problem())."""
    FALLBACK_S = 8.0            # a hardware decoder failing within this long -> software
    STALL_S = 2.0               # a write not done after this long, or a full queue: stalled
    QUEUE = 16
    GOP_MAX = 2 << 20           # keep at most this much since the last IDR, for the fallback

    def __init__(self, ffmpeg=None, decoder=None, target=None, margin=(0, 0), cmd=None,
                 hw_cmd=None, on_start=None, on_fallback=None):
        """target: {'fb','w','h','bpp','channels'}. cmd replaces the software ffmpeg command (the
        test; also $VIBE_AA_VIDEO_CMD, run through sh -c) and hw_cmd the hardware one."""
        self.ffmpeg, self.decoder, self.target, self.margin = ffmpeg, decoder, target, margin
        self.cmd = cmd or (["sh", "-c", os.environ["VIBE_AA_VIDEO_CMD"]]
                           if os.environ.get("VIBE_AA_VIDEO_CMD") else None)
        self.hw_cmd = hw_cmd
        self.on_start, self.on_fallback = on_start, on_fallback
        self.proc, self.t_start, self.config, self.stopped = None, 0.0, b"", False
        self.tail = collections.deque(maxlen=20)
        self.drain = self.writer = None
        self.q = queue.Queue(self.QUEUE)
        self.error = None
        self.busy_since = None
        self.gop = None

    def _command(self):
        if self.decoder and self.hw_cmd:
            return self.hw_cmd
        if self.cmd:
            return self.cmd
        t = self.target
        return ffmpeg_args(self.ffmpeg, self.decoder, t["w"], t["h"], t["fb"],
                           pixel_format(t["bpp"], t["channels"]), *self.margin)

    def start(self):
        if self.stopped or self.proc is not None:
            return
        if self.on_start:
            self.on_start()             # tty1 to graphics mode first, then clear the screen
        if self.target and not self.cmd:
            try:
                fb = mirror.Framebuffer.open(self.target["fb"])
                try:
                    fb.clear()
                finally:
                    fb.close()
            except OSError as e:
                log.info(f"could not clear the screen: {e}")
        self._spawn()
        self.writer = threading.Thread(target=self._writer, name="aa-video", daemon=True)
        self.writer.start()

    def _spawn(self):
        cmd = self._command()
        log.info("video decoder: " + " ".join(cmd)[:300])
        self.tail.clear()
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
        self.t_start = time.monotonic()
        self.drain = threading.Thread(target=self._drain, args=(self.proc,), name="aa-ffmpeg-err",
                                      daemon=True)
        self.drain.start()
        if self.stopped:                # stop() raced with a restart
            _terminate(self.proc)

    def _drain(self, proc):
        try:
            for line in proc.stderr:
                self.tail.append(line.decode("utf-8", "replace").rstrip())
        except (OSError, ValueError):
            pass

    def submit(self, data, config=False, done=None):
        """Queue a frame (or the SPS/PPS, config=True). Never blocks."""
        if self.error:
            raise VideoError(str(self.error))
        try:
            self.q.put_nowait((data, config, done))
        except queue.Full:
            raise VideoError("video decoder stalled") from None

    def problem(self):
        """Why the video stopped working, or None."""
        if self.error:
            return str(self.error)
        busy = self.busy_since
        if busy is not None and time.monotonic() - busy > self.STALL_S:
            return "video decoder stalled"
        return None

    def _writer(self):
        while not self.stopped:
            try:
                data, config, done = self.q.get(timeout=0.25)
            except queue.Empty:
                continue
            self.busy_since = time.monotonic()
            try:
                self._write(data, config)
            except VideoError as e:
                self.error = e
                return
            except Exception as e:
                log.error(e, ui_context=False, where="video writer")
                self.error = VideoError(f"video decoder failed: {e}")
                return
            finally:
                self.busy_since = None
            if done is not None:
                done()

    def _note_gop(self, data):
        if any(t == 5 for t in nal_types(data)):
            self.gop = bytearray(data)          # an IDR: a new group of pictures starts here
        elif self.gop is not None:
            self.gop += data
            if len(self.gop) > self.GOP_MAX:
                self.gop = None

    def _write(self, data, config):
        if config:
            self.config = data
        else:
            self._note_gop(data)
        proc = self.proc
        try:
            _write_all(proc.stdin, data)
            return
        except (BrokenPipeError, OSError, ValueError, AttributeError):
            pass
        if self.stopped:
            raise VideoError("video decoder stopped")
        self._died()            # replays config + the GOP (which already holds this frame)

    def _died(self):
        proc = self.proc
        try:
            proc.wait(1.0)
        except subprocess.TimeoutExpired:
            _terminate(proc)
        if self.drain:
            self.drain.join(0.5)
        tail = " | ".join(self.tail)
        log.info(f"video decoder exited with {proc.returncode}: {tail}")
        if self.decoder and time.monotonic() - self.t_start < self.FALLBACK_S:
            log.info("hardware decoder failed: using software decoding from now on")
            self.decoder = None
            self._spawn()
            try:
                if self.config:
                    _write_all(self.proc.stdin, self.config)
                if self.gop:
                    _write_all(self.proc.stdin, bytes(self.gop))
            except (BrokenPipeError, OSError, ValueError):
                raise VideoError("video decoder stopped") from None
            if self.on_fallback:
                self.on_fallback()      # the App remembers: later sessions use software
            return
        raise VideoError("video decoder stopped" + (f": {self.tail[-1]}" if self.tail else ""))

    def stop(self):
        self.stopped = True
        proc = self.proc
        _terminate(proc)                # kill first: a blocked write then fails and lets go
        if proc is not None:
            _close_pipes(proc)
        for t in (self.writer, self.drain):
            if t is not None:
                t.join(0.5)
        self.proc = None


# ---------------------------------------------------------------------------------------------
# audio: PCM into aplay on ALSA "default" (which follows a connected Bluetooth headset)
# ---------------------------------------------------------------------------------------------
def upsample_speech(pcm):
    """16 kHz mono s16le -> 48 kHz stereo: every sample six times, by extended-slice assignment
    (C speed, no per-sample loop in Python)."""
    n = len(pcm) // 2
    src = array.array("h")
    src.frombytes(pcm[:n * 2])
    if sys.byteorder == "big":
        src.byteswap()
    out = array.array("h", bytes(n * 12))
    for k in range(6):
        out[k::6] = src
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


class AudioOut:
    DUCK_S = 0.3

    def __init__(self, cmd=None, idle_stop=3.0):
        self.cmd = cmd or ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(PLAY_FMT[0]),
                           "-c", str(PLAY_FMT[2])]
        self.idle_stop = idle_stop
        self.q = queue.Queue(maxsize=64)        # bounded: a stalled aplay can't block the USB reader
        self.last = {"speech": -1e9, "system": -1e9}
        self.proc, self.thread = None, None
        self.stopping = self.closed = False
        self.lock = threading.Lock()
        self.proc_lock = threading.Lock()

    def play(self, kind, pcm):
        """Priority: speech over system sounds over media; the lower ones are dropped (a short
        silence) while a higher one has had data in the last 300 ms."""
        if self.closed:
            return                              # after stop(): never restart the writer or aplay
        now = time.monotonic()
        if kind in self.last:
            self.last[kind] = now
        if kind == "media" and now - max(self.last.values()) < self.DUCK_S:
            return
        if kind == "system" and now - self.last["speech"] < self.DUCK_S:
            return
        if kind != "media":
            pcm = upsample_speech(pcm)
        with self.lock:
            if self.closed:
                return
            if self.thread is None:
                self.thread = threading.Thread(target=self._writer, name="aa-audio", daemon=True)
                self.thread.start()
        try:
            self.q.put_nowait(pcm)
        except queue.Full:
            pass

    def _writer(self):
        idle = time.monotonic()
        try:
            while not self.stopping:
                try:
                    data = self.q.get(timeout=0.25)
                except queue.Empty:
                    if self.proc is not None and time.monotonic() - idle > self.idle_stop:
                        self._close_proc()          # nothing for ~3 s: let go of the sound card
                    continue
                idle = time.monotonic()
                with self.proc_lock:
                    if self.proc is None and not self.stopping:
                        self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE,
                                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                     start_new_session=True, bufsize=0)
                    proc = self.proc
                if proc is None:
                    break
                try:
                    _write_all(proc.stdin, data)
                except (BrokenPipeError, OSError, ValueError):
                    self._close_proc()
        except Exception as e:
            log.error(e, ui_context=False, where="audio writer")
        finally:
            self._close_proc()

    def _close_proc(self):
        with self.proc_lock:
            proc, self.proc = self.proc, None
        if proc is not None:
            _terminate(proc)
            _close_pipes(proc)

    def stop(self):
        self.closed = self.stopping = True
        with self.lock:
            t, self.thread = self.thread, None
        with self.proc_lock:
            proc = self.proc
        _terminate(proc)                # kill first, so a blocked write lets go
        if t is not None:
            t.join(1.0)
        self._close_proc()
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break


# ---------------------------------------------------------------------------------------------
# microphone: PCM from arecord to the phone
# ---------------------------------------------------------------------------------------------
class MicSource:
    def __init__(self, cmd=None, chunk=2048):
        self.cmd = cmd or ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(MIC_FMT[0]),
                           "-c", str(MIC_FMT[2])]
        self.chunk = chunk
        self.proc, self.thread = None, None

    def start(self, callback):
        if self.proc is not None:
            return
        self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        self.thread = threading.Thread(target=self._pump, args=(self.proc, callback),
                                       name="aa-mic", daemon=True)
        self.thread.start()

    def _pump(self, proc, callback):
        try:
            while True:
                data = proc.stdout.read(self.chunk)
                if not data:
                    break
                callback(data)
        except (OSError, ValueError):
            pass
        except Exception as e:
            log.error(e, ui_context=False, where="microphone")

    def stop(self):
        proc, self.proc = self.proc, None
        _terminate(proc)                # kill first, then close the pipe the pump thread reads
        t, self.thread = self.thread, None
        if t is not None:
            t.join(1.0)
        if proc is not None:
            _close_pipes(proc)


# ---------------------------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------------------------
KDSETMODE, KD_TEXT, KD_GRAPHICS = 0x4B3A, 0, 1


def target_info():
    """Where the picture goes: the LCD's framebuffer (also in mirror mode: vibe-mirror copies it
    to HDMI by itself) or, in HDMI mode, HDMI's."""
    kind = "hdmi" if console.active() == "hdmi" else "lcd"
    name = console.framebuffers().get(kind)
    if not name:
        raise AAError(f"No {kind.upper()} screen found.")
    w, h, bpp, stride, channels, origin = mirror.query(name)
    pixel_format(bpp, channels)             # raises if the screen's format isn't one ffmpeg can write
    return {"kind": kind, "fb": name, "w": w, "h": h, "bpp": bpp, "channels": channels}


class App:
    COOLDOWN_S = 6.0

    def __init__(self, ui):
        self.ui = ui
        self.settings = load_settings()
        self.ffmpeg = find_ffmpeg()
        self.hw_probe = None            # None: not probed yet; "": no hardware decoder
        self.hw_failed = False          # the hardware decoder died early this run: software from now on
        self.devs = []
        self.rejected, self.first_seen = set(), {}
        self.state_text = ""
        self.last_reason = ""
        self.hold, self.cooldown_until = False, 0.0
        self.seclevel0 = False
        self.gfx = False

    def set(self, key, value):
        self.settings[key] = value
        save_settings(self.settings)
        log.step(f"setting {key}={value}")

    # waiting screen --------------------------------------------------------------------------
    def poll(self):
        self.devs = usb_devices()
        now = time.monotonic()
        keys = {dev_key(d) for d in self.devs}
        for k in list(self.first_seen):
            if k not in keys:
                del self.first_seen[k]
        for d in self.devs:
            self.first_seen.setdefault(dev_key(d), now)
        present = any(is_accessory(d) or (is_candidate(d) and dev_key(d) not in self.rejected)
                      for d in self.devs)
        if not present and now > self.cooldown_until:
            self.hold = False           # the phone has been unplugged: allow a fresh start

    def candidate(self):
        for d in self.devs:
            if is_accessory(d):
                return d, True
        now = time.monotonic()
        for d in self.devs:
            if is_candidate(d) and dev_key(d) not in self.rejected and now - self.first_seen.get(dev_key(d), now) >= 1.0:
                return d, False         # aasdk waits 1 s after a device appears
        return None, False

    def decoder_choice(self):
        """'h264_v4l2m2m' when the setting asks for hardware and it exists and hasn't failed."""
        if self.settings.get("decoder") != "hardware" or self.hw_failed or not self.ffmpeg:
            return None
        if self.hw_probe is None:
            self.hw_probe = probe_decoder(self.ffmpeg) or ""
        return self.hw_probe or None

    def missing(self):
        if not self.ffmpeg:
            return "ffmpeg is missing: Enter, Install ffmpeg"
        if not cert_ready():
            return "head-unit certificate not downloaded: Enter, Download certificate"
        return ""

    def draw(self):
        ui = self.ui
        ui.frame(TITLE, "Enter:settings ?:keys r:retry Esc:quit")
        w = ui.size[1] - 2
        host = any(d["vid"] == 0x05E3 for d in self.devs)
        phones = [d for d in self.devs if is_accessory(d) or (is_candidate(d) and dev_key(d) not in self.rejected)]
        if phones:
            phone = "found " + phones[0]["product"]
        elif host:
            phone = "waiting for a phone"
        else:
            phone = "waiting for a phone"
        if self.state_text:
            phone = self.state_text
        try:
            t = target_info()
            screen = f"{t['kind'].upper()} {t['w']}x{t['h']}, UI size {effective_dpi(self.settings, t['kind'])}"
        except (AAError, OSError) as e:
            screen = str(e)
        if not self.ffmpeg:
            video, vattr = "ffmpeg missing", ui.WARN
        else:
            if self.settings.get("decoder") == "hardware":
                hw = self.decoder_choice()
                video = "hardware decoder" if hw else "software (hardware not usable)"
            else:
                video = "software decoder"
            vattr = ui.GOOD
        cert, cattr = ("ready", ui.GOOD) if cert_ready() else ("not downloaded", ui.WARN)
        rows = [("USB", "host" if host else "flip the side USB switch to Host", ui.GOOD if host else ui.WARN),
                ("Phone", phone, 0), ("Video", video, vattr), ("Cert", cert, cattr), ("Screen", screen, 0)]
        y = 1
        for label, value, attr in rows:
            ui.put(y, 1, f"{label:<7}", ui.VAL)
            ui.put(y, 8, value[:w - 7], attr)
            y += 1
        if phones and not self.missing() and not self.hold:
            for line in ui.wrap("Unlock your phone and accept Android Auto's prompts.", w):
                ui.put(y + 1, 1, line)
                y += 1
        elif self.missing():
            for line in ui.wrap(self.missing(), w):
                ui.put(y + 1, 1, line, ui.WARN)
                y += 1
        elif self.hold and phones:
            ui.put(y + 1, 1, "Press r to connect again.")
            y += 1
        if self.last_reason:
            y += 2
            for line in ui.wrap("Last: " + self.last_reason, w)[:max(1, ui.size[0] - y - 1)]:
                ui.put(y, 1, line)
                y += 1
        ui.scr.refresh()

    def run(self):
        ui = self.ui
        log.step("android auto waiting screen")
        log.info(f"ffmpeg: {self.ffmpeg or 'not installed'}; video decoder setting {self.settings['decoder']}")
        while True:
            self.poll()
            self.draw()
            k = ui.key(timeout_ms=500)      # the first call hands over from the boot banner
            if k == tui.ENTER:
                self.menu()
            elif k == "?":
                ui.pager("Keys", KEY_HELP)
            elif k == "r":
                self.hold, self.cooldown_until = False, 0.0
                self.rejected.clear()
            elif k == tui.BACK:
                return
            dev, pre = self.candidate()
            if dev and not self.missing() and not self.hold and time.monotonic() > self.cooldown_until:
                ui.guard(lambda: self.connect(dev, pre))

    # menu ------------------------------------------------------------------------------------
    def menu(self):
        ui = self.ui
        S = self.settings

        def items():
            out = [
                tui.Choice("UI size (DPI)", [(d, str(d)) for d in DPI_CHOICES],
                           lambda: S["dpi"], lambda v: self.set("dpi", v)),
                tui.Choice("Night mode", [("auto", f"Auto ({NIGHT_FROM}:00-0{NIGHT_TO}:00)"),
                                          ("day", "Day"), ("night", "Night")],
                           lambda: S["night"], lambda v: self.set("night", v)),
                tui.Toggle("Driving restrictions", lambda: S["restrict"], lambda v: self.set("restrict", v)),
                tui.Choice("Audio", [("cardputer", "Cardputer"), ("phone", "Phone")],
                           lambda: S["audio"], lambda v: self.set("audio", v)),
                tui.Toggle("Microphone", lambda: S["mic"], lambda v: self.set("mic", v)),
                tui.Choice("Video decoder", [("software", "Software"), ("hardware", "Hardware")],
                           lambda: S["decoder"], lambda v: self.set("decoder", v)),
                tui.Action("Download certificate", self.get_cert),
            ]
            if not self.ffmpeg:
                out.append(tui.Action("Install ffmpeg", self.install_ffmpeg))
            out.append(tui.Action("Keys", lambda: ui.pager("Keys", KEY_HELP)))
            return out

        ui.menu("Android Auto settings", items, hints="Enter:change  z/c:step  Esc:back")

    def get_cert(self):
        ui = self.ui
        if cert_ready() and not ui.confirm("Certificate", "A certificate is already in place. Download it again?"):
            return
        if not ui.confirm("Certificate", "Android Auto needs a head-unit certificate from the "
                          "open-source aasdk project (a few KB). Download it now?", default=True):
            return
        ui.busy("Certificate", "Downloading...")
        try:
            download_cert()
        except CertError as e:
            ui.message("Certificate", str(e), warn=True)
        except Exception as e:
            log.error(e, ui_context=False, where="certificate download")
            ui.message("Certificate", f"No download: {e}\n\nIs the device online?", warn=True)
        else:
            ui.message("Certificate", "Certificate downloaded and checked.")

    def install_ffmpeg(self):
        ui = self.ui
        if not ui.confirm("ffmpeg", "Android Auto needs ffmpeg to show the phone's video. "
                          "Install it with apt now?", default=True):
            return
        ui.shell(["sudo", "apt-get", "install", "-y", "--no-install-recommends", "ffmpeg"],
                 title="Installing ffmpeg")
        self.ffmpeg = find_ffmpeg()
        self.hw_probe = None

    # connecting and projecting ---------------------------------------------------------------
    def status(self, text):
        self.state_text = text
        log.info("android auto: " + text)
        self.draw()

    def connect(self, dev, pre):
        ui = self.ui
        self.cooldown_until = time.monotonic() + self.COOLDOWN_S    # whatever happens, no tight retry loop
        try:
            target = target_info()
        except (AAError, OSError) as e:
            self.last_reason, self.cooldown_until = str(e), time.monotonic() + self.COOLDOWN_S
            return
        key = dev_key(dev)
        try:
            if not pre:
                self.status(f"switching {dev['product']}")
                if not aoa_switch(dev):
                    self.rejected.add(key)
                    self.state_text = ""
                    log.info(f"{dev['product']} does not speak accessory mode: skipped")
                    return
                self.status("waiting for accessory mode")
                acc = wait_accessory(10.0)
                if not acc:
                    self.state_text = ""
                    self.rejected.add(key)
                    self.last_reason = "the phone did not switch to accessory mode"
                    return
            else:
                acc = dev
            self.status("connecting")
            transport = UsbTransport(acc)
        except UsbPermission as e:
            self.state_text = ""
            self.last_reason, self.cooldown_until = str(e), time.monotonic() + 30
            ui.message(TITLE, str(e), warn=True)
            return
        except PhoneGone as e:
            self.state_text, self.last_reason = "", f"phone disconnected ({e})"
            self.cooldown_until = time.monotonic() + self.COOLDOWN_S
            return
        self.state_text = ""
        try:
            self.project(transport, target, pre)
        finally:
            transport.close()               # USBDEVFS_RESET: the phone leaves accessory mode cleanly

    def graphics(self, on):
        if self.gfx == on:
            return
        try:
            fcntl.ioctl(sys.stdout.fileno(), KDSETMODE, KD_GRAPHICS if on else KD_TEXT)
        except (OSError, ValueError):
            pass                            # not on a VT (SSH): carry on
        self.gfx = on

    def project(self, transport, target, pre):
        ui = self.ui
        crt, key = cert_paths()
        ctx = make_ssl_context(crt, key, self.seclevel0)
        wm, hm = margins(target["w"], target["h"])
        video = None
        sess = None
        t0 = time.monotonic()
        log.step("android auto session")
        try:
            video = VideoSink(self.ffmpeg, self.decoder_choice(), target, (wm, hm),
                              on_start=lambda: self.graphics(True),
                              on_fallback=lambda: setattr(self, "hw_failed", True))
            audio = AudioOut() if self.settings["audio"] == "cardputer" else None
            mic = MicSource() if self.settings["mic"] else None
            sess = Session(transport, ctx, self.settings, target["kind"], (target["w"], target["h"]),
                           video, audio, mic, version_timeout=2.0 if pre else VERSION_TIMEOUT,
                           first_write_patience=2.0 if pre else FIRST_WRITE_PATIENCE, leftover=pre)
            sess.set_night(is_night(self.settings))
            sess.start()
            self.projection_loop(sess)
        finally:
            if sess is not None:
                sess.close()
            elif video is not None:
                video.stop()
            self.graphics(False)
            ui.repaint()
        dur = time.monotonic() - t0
        self.last_reason = sess.reason if sess else ""
        log.info(f"android auto: session lasted {dur:.0f} s: {self.last_reason} ({sess.code if sess else ''})")
        if sess is not None:
            self.after_session(sess.code, pre, dur, sess.tls_weak)

    def after_session(self, code, pre, dur, weak):
        """What to do next. A weak-TLS failure retries at once at security level 0. A leftover
        accessory that did not take the version request is reset (transport.close) and switched
        again through AOA, with no hold. Short sessions and a ByeBye from the phone wait for r or
        a replug, so nothing loops."""
        self.cooldown_until = time.monotonic() + self.COOLDOWN_S
        if code == "tls" and weak and not self.seclevel0:
            self.seclevel0 = True
            self.cooldown_until = 0.0
            log.info("will retry with TLS security level 0")
        elif code == "noversion" and pre:
            self.hold = False
            self.cooldown_until = time.monotonic() + 1.0
            self.rejected.clear()
            log.info("leftover accessory did not answer: reset, then switched again")
        elif code == "bye" or dur < 20:
            self.hold = True

    def projection_loop(self, sess):
        ui = self.ui
        last_night = time.monotonic()
        while not sess.ended.is_set():
            if not self.gfx:
                ui.frame(TITLE, "Ctrl+C: stop")
                ui.put(2, 1, "Unlock your phone..." if sess.waiting_unlock else "Connecting...")
                ui.put(4, 1, "Unlock the phone and accept Android Auto's prompts.", 0)
                ui.put(6, 1, f"step: {sess.state}")
                ui.scr.refresh()
            k = ui.key(timeout_ms=100)
            if k in KEYMAP:
                kind, code = KEYMAP[k]
                if kind == "key":
                    sess.send_key(code)
                else:
                    sess.send_rotary(code)
            if time.monotonic() - last_night > 60:
                last_night = time.monotonic()
                sess.set_night(is_night(self.settings))


def main(ui):
    App(ui).run()


if __name__ == "__main__":
    tui.run(main)
