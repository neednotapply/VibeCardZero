#!/usr/bin/env python3
"""Offline test of the Android Auto app (rootfs/opt/vibe/apps/androidauto.py) against a fake phone.

No hardware, no phone, no ffmpeg: the app's Session talks over a socket pair to a fake phone that
plays the TLS server and the phone's side of the protocol, and the video, audio and microphone
sinks are the app's own classes pointed at `cat` instead of ffmpeg, aplay and arecord. Needs
Python 3 and the openssl command on Linux (WSL is fine):

    MSYS_NO_PATHCONV=1 wsl.exe -d Debian -- python3 /mnt/c/<repo>/tools/androidauto-test.py
    ... androidauto-test.py --real-cert    also: download the head-unit certificate (network),
                                           check its hashes with the app's code, load it in
                                           OpenSSL and complete a TLS handshake with it

Prints PASS/FAIL per check and a summary; exits non-zero on any failure."""
import ctypes
import importlib.util
import os
import queue
import select
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "rootfs", "opt", "vibe", "lib")
APP = os.path.join(ROOT, "rootfs", "opt", "vibe", "apps", "androidauto.py")
sys.path.insert(0, LIB)
os.environ["VIBE_AA_DIR"] = tempfile.mkdtemp(prefix="aa-test-settings-")

spec = importlib.util.spec_from_file_location("androidauto", APP)
aa = importlib.util.module_from_spec(spec)
sys.modules["androidauto"] = aa
spec.loader.exec_module(aa)

PASSED, FAILED = [], []


def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name + (f"   {detail}" if detail and not ok else ""), flush=True)
    return ok


def eq(name, got, want):
    return check(name, got == want, f"got {got!r}, want {want!r}")


# ---------------------------------------------------------------------------------------------
# a phone, written independently of the app's framing code
# ---------------------------------------------------------------------------------------------
class SocketTransport(aa.Transport):
    """The app's side of the socket pair."""

    def __init__(self, sock):
        self.sock = sock

    def read(self, n, timeout):
        try:
            r, _, _ = select.select([self.sock], [], [], timeout)
            if not r:
                return None
            data = self.sock.recv(n)
        except OSError as e:
            raise aa.PhoneGone(str(e))
        if not data:
            raise aa.PhoneGone("closed")
        return data

    def write(self, data, timeout=None):
        try:
            self.sock.sendall(data)
        except OSError as e:
            raise aa.PhoneGone(str(e))

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class FakePhone:
    def __init__(self, sock, cert, key, client_ca=None):
        self.sock = sock
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, key)
        if client_ca:           # like the phone: ask for the head unit's certificate and insist on it
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(client_ca)
        self.tlslock = threading.Lock()     # an SSLObject may be used by one thread at a time
        self.inc, self.out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = ctx.wrap_bio(self.inc, self.out, server_side=True)
        self.messages, self.cv = [], threading.Condition()
        self.buf = bytearray()
        self.partial = {}
        self.handshake_done = False
        self.dead = False
        self.thread = threading.Thread(target=self._read, name="fake-phone", daemon=True)
        self.thread.start()

    # reading: bytes -> frames -> messages (chan, msgid, body, flags of the last frame)
    def _read(self):
        try:
            while not self.dead:
                r, _, _ = select.select([self.sock], [], [], 0.1)
                if not r:
                    continue
                data = self.sock.recv(65536)
                if not data:
                    break
                self.buf += data
                self._frames()
        except (OSError, ValueError):
            pass
        finally:
            with self.cv:
                self.dead = True
                self.cv.notify_all()

    def _frames(self):
        b = self.buf
        while len(b) >= 4:
            chan, flags, size = b[0], b[1], b[2] * 256 + b[3]
            hdr = 8 if flags & 3 == 1 else 4
            if len(b) < hdr + size:
                return
            payload = bytes(b[hdr:hdr + size])
            del b[:hdr + size]
            if flags & 8:
                with self.tlslock:
                    self.inc.write(payload)
                    plain = b""
                    while True:
                        try:
                            c = self.tls.read(65536)
                        except ssl.SSLWantReadError:
                            break
                        plain += c
                payload = plain
            if flags & 3 == 3:
                msg = payload
            elif flags & 3 == 1:
                self.partial[chan] = payload
                continue
            else:
                self.partial[chan] += payload
                if flags & 3 != 2:
                    continue
                msg = self.partial.pop(chan)
            mid = struct.unpack(">H", msg[:2])[0]
            body = msg[2:]
            if chan == 0 and mid == 3 and not self.handshake_done:
                self._handshake(body)
                continue
            with self.cv:
                self.messages.append({"chan": chan, "mid": mid, "body": body, "flags": flags,
                                      "t": time.monotonic()})
                self.cv.notify_all()

    def _handshake(self, data):
        with self.tlslock:
            self.inc.write(data)
            try:
                self.tls.do_handshake()
                self.handshake_done = True
            except ssl.SSLWantReadError:
                pass
            out = self.out.read()
        if out:
            self.send(0, 3, out, enc=False)
        with self.cv:
            if self.handshake_done:
                self.messages.append({"chan": -1, "mid": -1, "body": b"", "flags": 0, "t": time.monotonic()})
            self.cv.notify_all()

    # sending
    def _fragments(self, chan, mid, body, enc=True, control=False, split=0x4000):
        plain = struct.pack(">H", mid) + body
        base = (8 if enc else 0) | (4 if control else 0)
        parts = [plain[i:i + split] for i in range(0, len(plain), split)] or [b""]
        out = []
        for i, p in enumerate(parts):
            fl = 3 if len(parts) == 1 else (1 if i == 0 else (2 if i == len(parts) - 1 else 0))
            out.append((chan, base | fl, p, len(plain), enc))
        return out

    def _emit(self, frag):
        chan, flags, piece, total, enc = frag
        data = self.encrypt(piece) if enc else piece
        hdr = bytes((chan, flags)) + struct.pack(">H", len(data))
        if flags & 3 == 1:
            hdr += struct.pack(">I", total)
        self.sock.sendall(hdr + data)

    def send(self, chan, mid, body=b"", enc=True, control=False, split=0x4000):
        for frag in self._fragments(chan, mid, body, enc, control, split):
            self._emit(frag)

    def send_interleaved(self, *messages, split=1000):
        """Messages (chan, mid, body), fragmented and sent round-robin: fragments of different
        channels alternate on the wire."""
        lists = [self._fragments(c, m, b, split=split) for c, m, b in messages]
        while any(lists):
            for lst in lists:
                if lst:
                    self._emit(lst.pop(0))

    def encrypt(self, p):
        with self.tlslock:
            self.tls.write(p)
            return self.out.read()

    # waiting for what the app sends
    def wait(self, chan, mid, timeout=5.0, n=1, pred=None):
        """The next n unconsumed messages with this channel and id (in order)."""
        deadline = time.monotonic() + timeout
        found = []
        with self.cv:
            while True:
                for m in self.messages:
                    if m["chan"] == chan and m["mid"] == mid and not m.get("used") and (pred is None or pred(m)):
                        m["used"] = True
                        found.append(m)
                        if len(found) == n:
                            return found if n > 1 else found[0]
                left = deadline - time.monotonic()
                if left <= 0 or self.dead:
                    for m in found:
                        m["used"] = False
                    return None if n == 1 else found
                self.cv.wait(min(left, 0.2))

    def close(self):
        self.dead = True
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(2)


# ---------------------------------------------------------------------------------------------
def openssl_cert(directory, name):
    crt, key = os.path.join(directory, name + ".crt"), os.path.join(directory, name + ".key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                    "-out", crt, "-subj", f"/CN={name}", "-days", "2"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return crt, key


def pb_decode_sdr(body):
    sdr = aa.parse(body)
    services = {}
    for raw in sdr.get(1, []):
        s = aa.parse(raw)
        services[aa.get(s, 1)] = s
    return sdr, services


def wait_for(fn, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.02)
    return fn()


def make_session(tmp, phone_sock, app_sock, cert, key, settings=None, transport=None, **kw):
    s = dict(aa.DEFAULTS)
    s.update(settings or {})
    video = aa.VideoSink(cmd=["sh", "-c", f"cat > {tmp}/video.bin"])
    audio = aa.AudioOut(cmd=["sh", "-c", f"cat >> {tmp}/audio.raw"], idle_stop=1.0)
    mic = aa.MicSource(cmd=["cat", f"{tmp}/mic.raw"], chunk=2048)
    ctx = aa.make_ssl_context(cert, key)
    return aa.Session(transport or SocketTransport(app_sock), ctx, s, "lcd", (320, 170), video, audio, mic, **kw), video, audio, mic


def handshake(phone, sess, opts=True, wait_s=5, delay=0):
    """Version exchange, TLS, auth. Returns True when the app sent AUTH_COMPLETE."""
    m = phone.wait(0, 1, wait_s)
    if not check("version request sent", m is not None and m["body"] == struct.pack(">HH", 1, 6) and not m["flags"] & 8,
                 repr(m)):
        return False
    options = b""
    if opts:    # VersionResponseOptions{ConnectionConfiguration{PingConfiguration}} as current phones send
        ping = aa.f_varint(1, 8000) + aa.f_varint(2, 200) + aa.f_varint(3, 200) + aa.f_varint(4, 5)
        options = aa.f_msg(1, aa.f_msg(1, ping))
    time.sleep(delay)
    phone.send(0, 2, struct.pack(">HHH", 1, 6, 0) + options, enc=False)
    ok = check("TLS handshake completes (phone side)", phone.wait(-1, -1, 10) is not None)
    auth = phone.wait(0, 4, 5)
    check("auth complete is plain and says OK", auth is not None and auth["body"] == b"\x08\x00" and not auth["flags"] & 8,
          repr(auth))
    return ok and auth is not None


# ---------------------------------------------------------------------------------------------
def unit_tests():
    print("unit tests")
    # protobuf
    eq("varint 300", aa._varint(300), b"\xac\x02")
    eq("field 1 = 150 (the spec's example)", aa.f_varint(1, 150), b"\x08\x96\x01")
    eq("nested message", aa.f_msg(3, aa.f_varint(1, 150)), b"\x1a\x03\x08\x96\x01")
    eq("string", aa.f_str(2, "testing"), b"\x12\x07testing")
    eq("negative int64 is ten bytes", aa._varint(-1), b"\xff" * 9 + b"\x01")
    m = aa.parse(aa.f_varint(1, -2) + aa.f_varint(2, 2 ** 40))
    eq("negative int32 round trip", aa.s32(aa.get(m, 1)), -2)
    eq("negative int64 round trip", aa.s64(aa.get(m, 1)), -2)
    eq("big varint", aa.get(m, 2), 2 ** 40)
    m = aa.parse(aa.f_varint(5, 1) + aa.f_varint(5, 2) + aa.f_varint(5, 3) + aa.f_msg(6, aa.f_str(1, "a"), aa.f_str(1, "b")))
    eq("repeated varints", m[5], [1, 2, 3])
    eq("nested repeated strings", aa.parse(aa.get(m, 6))[1], [b"a", b"b"])
    eq("packed varints", aa.unpack_varints(aa.get(aa.parse(aa.f_packed(1, [3, 4, 65536])), 1)), [3, 4, 65536])
    eq("fixed32 and fixed64 parse", aa.parse(b"\x0d\x01\x00\x00\x00\x11\x02\x00\x00\x00\x00\x00\x00\x00"), {1: [1], 2: [2]})
    for name, bad in (("truncated field", b"\x0a\x05ab"), ("truncated varint", b"\x08\x80"), ("group wire type", b"\x0b")):
        try:
            aa.parse(bad)
            check("protobuf rejects " + name, False)
        except aa.ProtoError:
            check("protobuf rejects " + name, True)
    # margins and settings
    eq("margins 320x170", aa.margins(320, 170), (0, 56))
    eq("margins 1360x768", aa.margins(1360, 768), (0, 28))
    eq("margins 800x480", aa.margins(800, 480), (0, 0))
    eq("margins 480x800", aa.margins(480, 800), (512, 0))
    eq("dpi default 160 on LCD and HDMI", (aa.effective_dpi(aa.DEFAULTS, "lcd"), aa.effective_dpi(aa.DEFAULTS, "hdmi")), (160, 160))
    eq("old 'auto' dpi value falls back to 160", aa.effective_dpi({"dpi": "auto"}, "lcd"), 160)
    eq("dpi 120", aa.effective_dpi({"dpi": 120}, "lcd"), 120)
    noon, midnight = time.mktime((2026, 12, 7, 12, 0, 0, 0, 0, -1)), time.mktime((2026, 12, 7, 23, 0, 0, 0, 0, -1))
    eq("auto night: noon / 23:00", (aa.is_night({"night": "auto"}, noon), aa.is_night({"night": "auto"}, midnight)), (False, True))
    eq("auto night: 06:59 / 07:00 / 19:00",
       tuple(aa.is_night({"night": "auto"}, time.mktime((2026, 12, 7, h, mi, 0, 0, 0, -1))) for h, mi in ((6, 59), (7, 0), (19, 0))),
       (True, False, True))
    eq("driving status", (aa.driving_status({"restrict": False}), aa.driving_status({"restrict": True})), (0, 31))
    s = dict(aa.DEFAULTS, dpi=200, night="night", mic=False)
    aa.save_settings(s)
    eq("settings round trip", aa.load_settings(), s)
    with open(os.path.join(os.environ["VIBE_AA_DIR"], "settings.json"), "w") as f:
        f.write('{"dpi": 999, "audio": "x", "mic": "yes", "night": "day"}')
    eq("bad settings values fall back", aa.load_settings(), dict(aa.DEFAULTS, night="day"))
    eq("decoder setting defaults to software", aa.DEFAULTS["decoder"], "software")
    # audio upsampling
    pcm = struct.pack("<6h", 1, -2, 300, -32768, 32767, 0)
    want = b"".join(struct.pack("<h", v) * 6 for v in (1, -2, 300, -32768, 32767, 0))
    eq("speech upsample 16k mono -> 48k stereo is exact", aa.upsample_speech(pcm), want)
    eq("odd trailing byte ignored", aa.upsample_speech(pcm + b"\x01"), want)
    # ffmpeg command
    cmd = aa.ffmpeg_args("ffmpeg", "h264_v4l2m2m", 320, 170, "fb1", "rgb565le", 0, 56)
    check("ffmpeg crop/scale/offset", "crop=800:424:0:28,scale=320:168:flags=area" in cmd and
          cmd[cmd.index("-yoffset") + 1] == "1" and cmd[cmd.index("-xoffset") + 1] == "0" and cmd[-1] == "/dev/fb1", cmd)
    check("upscaling (HDMI) uses bilinear",
          "flags=bilinear" in aa.ffmpeg_args("ffmpeg", None, 1920, 1080, "fb0", "bgra", 0, 0)[aa.ffmpeg_args("ffmpeg", None, 1920, 1080, "fb0", "bgra", 0, 0).index("-vf") + 1])
    check("ffmpeg hardware vs software decoder args",
          "-c:v" in cmd and "-threads" in aa.ffmpeg_args("ffmpeg", None, 320, 170, "fb1", "rgb565le", 0, 56), "")
    eq("pixel formats", (aa.pixel_format(16, ((11, 5), (5, 6), (0, 5))), aa.pixel_format(32, ((16, 8), (8, 8), (0, 8)))),
       ("rgb565le", "bgra"))
    # URB layout (asserted for 64-bit; the kernel struct is 56 bytes there)
    if struct.calcsize("P") == 8:
        U = aa._Urb
        eq("usbdevfs_urb size and offsets", (ctypes.sizeof(U), U.type.offset, U.endpoint.offset, U.status.offset, U.flags.offset,
                                             U.buffer.offset, U.buffer_length.offset, U.actual_length.offset, U.start_frame.offset,
                                             U.stream_id.offset, U.error_count.offset, U.signr.offset, U.usercontext.offset),
           (56, 0, 1, 4, 8, 16, 24, 28, 32, 36, 40, 44, 48))
        eq("urb ioctl numbers", (aa.USBDEVFS_SUBMITURB, aa.USBDEVFS_DISCARDURB, aa.USBDEVFS_REAPURB, aa.USBDEVFS_REAPURBNDELAY),
           (0x8038550A, 0x550B, 0x4008550C, 0x4008550D))
    # H.264 helpers
    eq("nal types (4- and 3-byte start codes)", list(aa.nal_types(b"\x00\x00\x00\x01\x67ab\x00\x00\x01\x68cd\x00\x00\x00\x01\x65xx")), [7, 8, 5])
    eq("AUD bytes", aa.AUD, b"\x00\x00\x00\x01\x09\xf0")
    # USB descriptors
    dev = bytes(18)
    cfg = bytes([9, 2, 32, 0, 1, 1, 0, 0x80, 50])
    ifc = bytes([9, 4, 0, 0, 2, 0xFF, 0xFF, 0, 0])
    ep_in, ep_out = bytes([7, 5, 0x81, 2, 0, 2, 0]), bytes([7, 5, 0x01, 2, 0, 2, 0])
    eq("config descriptor walk", aa.parse_config_descriptor(dev + cfg + ifc + ep_out + ep_in), (0, 0x81, 0x01))
    adb = bytes([9, 4, 1, 0, 2, 0xFF, 0x42, 1, 0])
    hid = bytes([9, 4, 0, 0, 1, 3, 0, 0, 0]) + bytes([7, 5, 0x81, 3, 8, 0, 10])
    eq("accessory interface is the first with bulk in+out",
       aa.parse_config_descriptor(dev + cfg + hid + ifc.replace(b"\x00\x00\x02", b"\x01\x00\x02", 1) + ep_in + ep_out + adb + ep_in + ep_out),
       (1, 0x81, 0x01))
    eq("no bulk pair -> None", aa.parse_config_descriptor(dev + cfg + hid), None)
    check("usbfs request numbers",
          aa.USBDEVFS_CONTROL == 0xC0185500 and aa.USBDEVFS_BULK == 0xC0185502 and aa.USBDEVFS_CLAIMINTERFACE == 0x8004550F
          and aa.USBDEVFS_RELEASEINTERFACE == 0x80045510 and aa.USBDEVFS_RESET == 0x5514 and aa.USBDEVFS_CLEAR_HALT == 0x80045515
          if struct.calcsize("P") == 8 else True,
          hex(aa.USBDEVFS_CONTROL))
    # usb_devices on a fake sysfs
    root = tempfile.mkdtemp(prefix="aa-test-sysfs-")
    try:
        def mk(name, vid, pid, bus, dev, dclass, ifaces):
            d = os.path.join(root, name)
            os.makedirs(d)
            for f, v in (("idVendor", vid), ("idProduct", pid), ("busnum", bus), ("devnum", dev),
                         ("bDeviceClass", dclass), ("product", "Pixel")):
                open(os.path.join(d, f), "w").write(v + "\n")
            for i, c in enumerate(ifaces):
                os.makedirs(os.path.join(d, f"{name}:1.{i}"))
                open(os.path.join(d, f"{name}:1.{i}", "bInterfaceClass"), "w").write(c + "\n")
        mk("1-1", "05e3", "0610", "1", "2", "09", ["09"])
        mk("1-1.2", "18d1", "4ee1", "1", "5", "00", ["06", "ff"])
        mk("1-1.3", "046d", "c52b", "1", "6", "00", ["03", "03"])
        mk("1-1.4", "18d1", "2d01", "1", "7", "00", ["ff", "ff"])
        devs = aa.usb_devices(root)
        eq("usb_devices reads sysfs", [(d["vid"], d["pid"], d["node"]) for d in devs],
           [(0x05E3, 0x610, "/dev/bus/usb/001/002"), (0x18D1, 0x4EE1, "/dev/bus/usb/001/005"),
            (0x046D, 0xC52B, "/dev/bus/usb/001/006"), (0x18D1, 0x2D01, "/dev/bus/usb/001/007")])
        eq("candidates: only the phone", [d["sys"] for d in devs if aa.is_candidate(d)], ["1-1.2"])
        eq("accessories", [d["sys"] for d in devs if aa.is_accessory(d)], ["1-1.4"])
    finally:
        shutil.rmtree(root, ignore_errors=True)
    # frame parser: split at every byte boundary
    fp = aa.FrameParser()
    stream = bytes([3, 0x0B, 0, 3]) + b"abc" + bytes([3, 0x09, 0, 2, 0, 0, 0, 5]) + b"xy" + bytes([3, 0x0A, 0, 3]) + b"zzz"
    got = []
    for i in range(len(stream)):
        got += fp.feed(stream[i:i + 1])
    eq("frame parser (1-byte feeds, 8-byte first header)", got, [(3, 0x0B, b"abc"), (3, 0x09, b"xy"), (3, 0x0A, b"zzz")])
    # certificate hashes
    def bad_fetch(url):
        return b"not the certificate"
    tmp = tempfile.mkdtemp(prefix="aa-test-cert-")
    try:
        try:
            aa.download_cert(tmp, fetch=bad_fetch)
            check("hash mismatch is refused", False)
        except aa.CertError:
            check("hash mismatch is refused", not os.listdir(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
def session_test():
    print("session against a fake phone")
    tmp = tempfile.mkdtemp(prefix="aa-test-")
    before = {t.ident for t in threading.enumerate()}
    try:
        srv_crt, srv_key = openssl_cert(tmp, "phone")
        hu_crt, hu_key = openssl_cert(tmp, "headunit")
        a, b = socket.socketpair()
        phone = FakePhone(b, srv_crt, srv_key, client_ca=hu_crt)
        mic_pcm = bytes((i * 7) % 256 for i in range(6000))
        open(f"{tmp}/mic.raw", "wb").write(mic_pcm)
        sess, video, audio, mic = make_session(tmp, b, a, hu_crt, hu_key)
        sess.start()
        if not handshake(phone, sess):
            return phone, sess, tmp, before
        with phone.tlslock:
            peer = phone.tls.getpeercert(binary_form=True)
        eq("the head unit presented its client certificate (the phone required it)", peer,
           ssl.PEM_cert_to_DER_cert(open(hu_crt).read()))
        # service discovery
        phone.send(0, 5, aa.f_str(1, "Pixel"))
        m = phone.wait(0, 6)
        if not check("service discovery response (encrypted)", m is not None and m["flags"] & 8, repr(m)):
            return phone, sess, tmp, before
        sdr, services = pb_decode_sdr(m["body"])
        eq("declared channels", sorted(services), [1, 3, 4, 5, 6, 8, 9])
        vc = aa.parse(aa.get(aa.parse(aa.get(services[3], 3)), 4))
        eq("video: 800x480, 30 fps (enum 2), margins 0/56, 160 dpi, H.264",
           (aa.get(vc, 1), aa.get(vc, 2), aa.get(vc, 3), aa.get(vc, 4), aa.get(vc, 5), aa.get(vc, 10)), (1, 2, 0, 56, 160, 3))
        eq("video sink codec type is H.264", aa.get(aa.parse(aa.get(services[3], 3)), 1), 3)
        def fmt(ch):
            sink = aa.parse(aa.get(services[ch], 3))
            c = aa.parse(aa.get(sink, 3))
            return aa.get(sink, 2), aa.get(c, 1), aa.get(c, 2), aa.get(c, 3)
        eq("media audio 48000/16/2 (type media)", fmt(4), (3, 48000, 16, 2))
        eq("speech audio 16000/16/1 (type guidance)", fmt(5), (1, 16000, 16, 1))
        eq("system audio 16000/16/1 (type system)", fmt(6), (2, 16000, 16, 1))
        keys = aa.unpack_varints(aa.get(aa.parse(aa.get(services[8], 4)), 1))
        eq("input keycodes", keys, aa.SUPPORTED_KEYS)
        check("input: rotary and navigation keys declared, no touchscreen",
              {65536, 65537, 65538, 65540, 84, 3, 4, 19, 23} <= set(keys) and 2 not in aa.parse(aa.get(services[8], 4)))
        eq("sensors", sorted(aa.get(aa.parse(r), 1) for r in aa.parse(aa.get(services[1], 2))[1]), [10, 13])
        mc = aa.parse(aa.get(services[9], 5))
        eq("mic: PCM 16000/16/1", (aa.get(mc, 1), aa.get(aa.parse(aa.get(mc, 2)), 1)), (1, 16000))
        text = {t: aa.get(sdr, t, b"").decode() for t in (2, 3, 4, 5, 7, 8, 9, 10, 14)}
        eq("identity", (text[2], text[3], text[7], text[8], text[10], text[14]),
           ("VibeCardZero", "CardputerZero", "VibeCardZero", "CardputerZero", aa.KIT_VERSION, "VibeCardZero"))
        info = aa.parse(aa.get(sdr, 17))
        eq("headunit_info mirrors the deprecated strings", (aa.get(info, 1), aa.get(info, 6), aa.get(info, 8)),
           (b"VibeCardZero", b"CardputerZero", aa.KIT_VERSION.encode()))
        eq("driver position left", aa.get(sdr, 6), 0)
        ping = aa.parse(aa.get(aa.parse(aa.get(sdr, 16)), 1))
        eq("ping configuration echoes the phone's numbers", (aa.get(ping, 1), aa.get(ping, 2)), (8000, 200))

        # channel opens
        for ch in (1, 3, 4, 5, 6, 8, 9):
            phone.send(ch, 7, aa.f_varint(1, 0) + aa.f_varint(2, ch), control=True)
            r = phone.wait(ch, 8)
            if not (r and r["body"] == b"\x08\x00" and r["flags"] & 0x0F == 0x0F):
                check(f"channel {ch} open response (status 0, control+encrypted)", False, repr(r))
                break
        else:
            check("channel open responses (status 0, control+encrypted)", True)

        # video
        phone.send(3, 0x8000, aa.f_varint(1, 3))
        cfg = phone.wait(3, 0x8003)
        c = aa.parse(cfg["body"]) if cfg else {}
        eq("video CONFIG ready, max_unacked 1, config 0", (aa.get(c, 1), aa.get(c, 2), c.get(3)), (2, 1, [0]))
        foc = phone.wait(3, 0x8008)
        f = aa.parse(foc["body"]) if foc else {}
        eq("video focus notification after config: projected, solicited", (aa.get(f, 1), aa.get(f, 2, 0)), (1, 0))
        phone.send(3, 0x8001, aa.f_varint(1, 7) + aa.f_varint(2, 0))
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f\xe9\x00\x00\x00\x01\x68\xce\x38\x80"
        phone.send(3, 0x0001, sps)
        small = b"\x00\x00\x00\x01\x65" + bytes(range(200))
        phone.send(3, 0x0000, struct.pack(">Q", 1000) + small)
        big = b"\x00\x00\x00\x01\x41" + bytes((i * 31 + 7) % 256 for i in range(40000))
        phone.send(3, 0x0000, struct.pack(">Q", 2000) + big)
        acks = phone.wait(3, 0x8004, n=3)
        check("video: three acks (config, small, big)", len(acks) == 3 if isinstance(acks, list) else False, repr(acks)[:80])
        if isinstance(acks, list) and acks:
            a0 = aa.parse(acks[0]["body"])
            eq("ack carries the START session id and ack=1", (aa.get(a0, 1), aa.get(a0, 2)), (7, 1))
        want = sps + small + aa.AUD + big + aa.AUD
        ok = wait_for(lambda: os.path.exists(f"{tmp}/video.bin") and os.path.getsize(f"{tmp}/video.bin") >= len(want))
        got = open(f"{tmp}/video.bin", "rb").read() if os.path.exists(f"{tmp}/video.bin") else b""
        check("video bytes reach the decoder command exactly (incl. the multi-frame message)", ok and got == want,
              f"{len(got)} bytes, want {len(want)}")
        # fragments of two channels interleaved on the wire: a 20 KB video frame and a padded ping
        frame2 = b"\x00\x00\x00\x01\x41" + bytes((i * 17 + 3) % 256 for i in range(20000))
        phone.send_interleaved((3, 0, struct.pack(">Q", 3000) + frame2),
                               (0, 11, aa.f_varint(1, 777) + aa.f_bytes(3, bytes(5000))))
        r = phone.wait(0, 12)
        check("interleaved ping is reassembled and answered", r is not None and aa.get(aa.parse(r["body"]), 1) == 777, repr(r)[:60])
        want += frame2 + aa.AUD
        ok = wait_for(lambda: os.path.getsize(f"{tmp}/video.bin") >= len(want))
        got = open(f"{tmp}/video.bin", "rb").read()
        check("interleaved video frame reaches the decoder exactly", ok and got == want, f"{len(got)} bytes, want {len(want)}")
        phone.send(3, 0x8007, aa.f_varint(2, 1) + aa.f_varint(3, 1))
        foc = phone.wait(3, 0x8008)
        check("video focus request is answered", foc is not None)
        # the big message really was fragmented on the app side? (phone->app fragmentation is what we sent)

        # audio
        media = bytes((i * 3) % 256 for i in range(4096))
        speech = struct.pack("<50h", *range(-25, 25))
        for ch in (4, 5, 6):
            phone.send(ch, 0x8000, aa.f_varint(1, 1))
            if not phone.wait(ch, 0x8003):
                check(f"audio channel {ch} CONFIG", False)
            phone.send(ch, 0x8001, aa.f_varint(1, 10 + ch) + aa.f_varint(2, 0))
        phone.send(4, 0, struct.pack(">Q", 1) + media)
        wait_for(lambda: os.path.exists(f"{tmp}/audio.raw") and os.path.getsize(f"{tmp}/audio.raw") >= len(media))
        phone.send(5, 0, struct.pack(">Q", 2) + speech)
        up = b"".join(struct.pack("<h", v) * 6 for v in range(-25, 25))
        ok = wait_for(lambda: os.path.getsize(f"{tmp}/audio.raw") >= len(media) + len(up))
        got = open(f"{tmp}/audio.raw", "rb").read()
        check("media passes through; speech is upsampled exactly, in order", ok and got == media + up,
              f"{len(got)} bytes, want {len(media) + len(up)}")
        phone.send(4, 0, struct.pack(">Q", 3) + media)          # within 300 ms of speech: ducked (dropped)
        phone.send(6, 0, struct.pack(">Q", 4) + speech)         # system sound under speech: dropped too
        acks = phone.wait(4, 0x8004, n=2) , phone.wait(5, 0x8004), phone.wait(6, 0x8004)
        check("every audio data frame is acked, dropped or not", len(acks[0]) == 2 and acks[1] and acks[2], repr(acks)[:80])
        time.sleep(0.3)
        check("media is ducked and system sound yields while speech plays", os.path.getsize(f"{tmp}/audio.raw") == len(media) + len(up))
        time.sleep(0.4)
        phone.send(6, 0, struct.pack(">Q", 5) + speech)         # speech is quiet now: system plays
        ok = wait_for(lambda: os.path.getsize(f"{tmp}/audio.raw") >= len(media) + 2 * len(up))
        check("system sound plays once speech is quiet", ok)

        # pings
        phone.send(0, 11, aa.f_varint(1, 123456789))
        r = phone.wait(0, 12)
        check("phone ping is answered with its timestamp", r is not None and aa.get(aa.parse(r["body"]), 1) == 123456789, repr(r))
        phone.send(0, 11, aa.f_varint(1, 42), enc=False)
        r = phone.wait(0, 12)
        check("plain ping gets a plain answer", r is not None and not r["flags"] & 8 and aa.get(aa.parse(r["body"]), 1) == 42, repr(r))
        r = phone.wait(0, 11, timeout=3, n=2)
        check("head unit pings every interval, encrypted (interval from the version options)",
              isinstance(r, list) and len(r) == 2 and all(x["flags"] & 8 for x in r) and 0.05 < r[1]["t"] - r[0]["t"] < 1.0, repr(r)[:100])
        # audio and navigation focus
        for req, want_state in ((1, 1), (2, 2), (3, 2), (4, 3)):
            phone.send(0, 18, aa.f_varint(1, req))
            r = phone.wait(0, 19)
            eq(f"audio focus request {req} -> state {want_state}", aa.get(aa.parse(r["body"]), 1) if r else None, want_state)
        phone.send(0, 13, aa.f_varint(1, 1))
        r = phone.wait(0, 14)
        eq("navigation focus -> projected (2)", aa.get(aa.parse(r["body"]), 1) if r else None, 2)

        # input
        phone.send(8, 0x8002, aa.f_packed(1, [19, 4]))
        r = phone.wait(8, 0x8003)
        eq("key binding response status 0", aa.get(aa.parse(r["body"]), 1) if r else None, 0)
        sess.send_key(23)
        reps = phone.wait(8, 0x8001, n=2)
        decoded = []
        for rep in reps if isinstance(reps, list) else []:
            m = aa.parse(rep["body"])
            ke = aa.parse(aa.get(m, 4, b""))
            k = aa.parse(aa.get(ke, 1, b""))
            decoded.append((aa.get(k, 1), aa.get(k, 2), aa.get(m, 1, 0) > 0))
        eq("key press then release of DPAD_CENTER", decoded, [(23, 1, True), (23, 0, True)])
        sess.send_rotary(-1)
        r = phone.wait(8, 0x8001)
        rel = aa.parse(aa.get(aa.parse(aa.get(aa.parse(r["body"]), 6, b"")), 1, b"")) if r else {}
        eq("rotary left = relative event on 65536, delta -1", (aa.get(rel, 1), aa.s32(aa.get(rel, 2, 0))), (65536, -1))

        # sensors
        phone.send(1, 0x8001, aa.f_varint(1, 13))
        r = phone.wait(1, 0x8002)
        eq("driving status sensor started", aa.get(aa.parse(r["body"]), 1) if r else None, 0)
        r = phone.wait(1, 0x8003)
        eq("driving status UNRESTRICTED sent", aa.get(aa.parse(aa.get(aa.parse(r["body"]), 13, b"")), 1) if r else None, 0)
        sess.night = False
        phone.send(1, 0x8001, aa.f_varint(1, 10))
        phone.wait(1, 0x8002)
        r = phone.wait(1, 0x8003)
        eq("night mode (day) sent", aa.get(aa.parse(aa.get(aa.parse(r["body"]), 10, b"")), 1) if r else None, 0)
        sess.set_night(True)
        r = phone.wait(1, 0x8003)
        eq("night mode change is pushed", aa.get(aa.parse(aa.get(aa.parse(r["body"]), 10, b"")), 1) if r else None, 1)

        # microphone
        phone.send(9, 0x8000, aa.f_varint(1, 1))
        r = phone.wait(9, 0x8003)
        eq("mic CONFIG ready", aa.get(aa.parse(r["body"]), 1) if r else None, 2)
        phone.send(9, 0x8005, aa.f_bool(1, True))
        r = phone.wait(9, 0x8006)
        rr = aa.parse(r["body"]) if r else {}
        eq("mic response status 0, session 1", (aa.get(rr, 1), aa.get(rr, 2)), (0, 1))
        r = phone.wait(9, 0x8001)
        st = aa.parse(r["body"]) if r else {}
        eq("mic START session 1, config 0", (aa.get(st, 1), aa.get(st, 2)), (1, 0))
        frames = []
        end = time.monotonic() + 5
        while sum(len(x) for x in frames) < len(mic_pcm) and time.monotonic() < end:
            r = phone.wait(9, 0, timeout=1)
            if r:
                frames.append(r["body"][8:])
        eq("mic PCM arrives on the AV input channel in order", b"".join(frames), mic_pcm)
        check("mic frames are about 2048 bytes", frames and len(frames[0]) == 2048, str([len(x) for x in frames]))
        phone.send(9, 0x8005, aa.f_bool(1, False))
        check("mic closes", phone.wait(9, 0x8006) is not None)

        # a message over 0x4000 from the app side: fragmented, one TLS record per fragment
        sess.mic_open = True
        blob = bytes((i * 13) % 256 for i in range(40000))
        sess._send(9, 0, struct.pack(">Q", 99) + blob)
        r = phone.wait(9, 0)
        check("app-side message over 0x4000 is fragmented and reassembled", r is not None and r["body"][8:] == blob,
              repr(r)[:60])
        sess.mic_open = False

        # the phone ends it
        phone.send(0, 15, aa.f_varint(1, 1))
        r = phone.wait(0, 16)
        check("ByeBye is answered", r is not None)
        check("session ends cleanly after the phone's shutdown", sess.wait(3) and sess.code == "bye", f"{sess.code}: {sess.reason}")
        return phone, sess, tmp, before
    except Exception:
        import traceback
        traceback.print_exc()
        check("session test ran without an exception", False)
        return None, None, tmp, before


def cleanup_check(phone, sess, tmp, before):
    print("cleanup")
    if sess is not None:
        sess.close()
        check("no app threads left", wait_for(lambda: not [t for t in threading.enumerate() if t.name.startswith("aa-")], 4),
              str([t.name for t in threading.enumerate()]))
        check("decoder process is gone", sess.video.proc is None)
        check("audio process is gone", sess.audio.proc is None and sess.audio.thread is None)
        check("mic process is gone", sess.mic.proc is None)
    if phone is not None:
        phone.close()
    check("no other threads left", wait_for(lambda: {t.ident for t in threading.enumerate()} <= before | {threading.main_thread().ident}, 3),
          str([t.name for t in threading.enumerate()]))
    shutil.rmtree(tmp, ignore_errors=True)


def phone_gone_test():
    print("phone unplugged mid-session")
    tmp = tempfile.mkdtemp(prefix="aa-test-")
    try:
        srv_crt, srv_key = openssl_cert(tmp, "phone")
        hu_crt, hu_key = openssl_cert(tmp, "headunit")
        a, b = socket.socketpair()
        phone = FakePhone(b, srv_crt, srv_key, client_ca=hu_crt)
        sess, *_ = make_session(tmp, b, a, hu_crt, hu_key)
        sess.start()
        ok = handshake(phone, sess, opts=False)
        phone.close()                       # the cable is pulled
        check("session ends when the transport goes", ok and sess.wait(5) and sess.code == "gone", f"{sess.code}: {sess.reason}")
        t0 = time.monotonic()
        sess.close()
        check("close after a dead phone is quick", time.monotonic() - t0 < 2.5, f"{time.monotonic() - t0:.1f}s")
        check("no app threads left", wait_for(lambda: not [t for t in threading.enumerate() if t.name.startswith("aa-")], 3))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("phone that never answers")
    tmp = tempfile.mkdtemp(prefix="aa-test-")
    try:
        hu_crt, hu_key = openssl_cert(tmp, "headunit")
        a, b = socket.socketpair()
        s = dict(aa.DEFAULTS)
        sess = aa.Session(SocketTransport(a), aa.make_ssl_context(hu_crt, hu_key), s, "lcd", (320, 170),
                          aa.VideoSink(cmd=["cat"]), None, None, version_timeout=0.6)
        sess.start()
        check("no version answer ends the session (code noversion)", sess.wait(3) and sess.code == "noversion", f"{sess.code}")
        sess.close()
        b.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("settings change what is declared")
    tmp = tempfile.mkdtemp(prefix="aa-test-")
    try:
        hu_crt, hu_key = openssl_cert(tmp, "headunit")
        ctx = aa.make_ssl_context(hu_crt, hu_key)
        sess = aa.Session(None, ctx, dict(aa.DEFAULTS, audio="phone", mic=False, dpi=320), "hdmi", (1360, 768), None)
        sdr, services = pb_decode_sdr(sess.build_sdr())
        eq("audio=phone and mic off: only sensors, video, input", sorted(services), [1, 3, 8])
        vc = aa.parse(aa.get(aa.parse(aa.get(services[3], 3)), 4))
        eq("HDMI margins and chosen DPI", (aa.get(vc, 3), aa.get(vc, 4), aa.get(vc, 5)), (0, 28, 320))
        sess = aa.Session(None, ctx, dict(aa.DEFAULTS, restrict=True), "hdmi", (1360, 768), None)
        eq("auto DPI on HDMI", aa.get(aa.parse(aa.get(aa.parse(aa.get(pb_decode_sdr(sess.build_sdr())[1][3], 3)), 4)), 5), 160)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class SlowFirstWrite(SocketTransport):
    """The phone doesn't take the first write for a while (waiting for the user to unlock it)."""

    def __init__(self, sock, delay):
        super().__init__(sock)
        self.delay, self.first = delay, True

    def write(self, data, timeout=None):
        if self.first:
            self.first = False
            time.sleep(self.delay)
        super().write(data, timeout)


class FlakyWrites(SocketTransport):
    def __init__(self, sock, failures, exc):
        super().__init__(sock)
        self.failures, self.exc = failures, exc

    def write(self, data, timeout=None):
        if self.failures > 0:
            self.failures -= 1
            time.sleep(0.3)
            raise self.exc("simulated")
        super().write(data, timeout)


def slow_start_tests():
    print("a phone that is slow to start")
    tmp = tempfile.mkdtemp(prefix="aa-test-")
    try:
        srv_crt, srv_key = openssl_cert(tmp, "phone")
        hu_crt, hu_key = openssl_cert(tmp, "headunit")
        a, b = socket.socketpair()
        phone = FakePhone(b, srv_crt, srv_key, client_ca=hu_crt)
        sess, *_ = make_session(tmp, b, a, hu_crt, hu_key, transport=SlowFirstWrite(a, 6.0), version_timeout=3.0)
        sess.start()
        ok = handshake(phone, sess, opts=False, wait_s=12, delay=0.4)
        check("first write held 6 s, answer 0.4 s later: still connects (version clock starts after the write)",
              ok and sess.state == "run" and not sess.ended.is_set(), f"{sess.state} {sess.code}")
        sess.close()
        phone.close()

        a, b = socket.socketpair()
        phone = FakePhone(b, srv_crt, srv_key, client_ca=hu_crt)
        t = FlakyWrites(a, 3, aa.WriteTimeout)
        sess, *_ = make_session(tmp, b, a, hu_crt, hu_key, transport=t)
        sess.start()
        saw = wait_for(lambda: sess.waiting_unlock, 2)
        ok = handshake(phone, sess, opts=False)
        check("write timeouts are retried while the device is there (and the screen says unlock)", saw and ok, f"{saw} {ok}")
        sess.close()
        phone.close()

        a, b = socket.socketpair()
        sess, *_ = make_session(tmp, b, a, hu_crt, hu_key, transport=FlakyWrites(a, 10 ** 6, aa.PhoneGone), leftover=True)
        sess.start()
        check("leftover accessory that won't take the request: code noversion (not gone)",
              sess.wait(5) and sess.code == "noversion", f"{sess.code}: {sess.reason}")
        sess.close()
        a, b = socket.socketpair()
        sess, *_ = make_session(tmp, b, a, hu_crt, hu_key, transport=FlakyWrites(a, 10 ** 6, aa.WriteTimeout),
                                leftover=True, first_write_patience=0.5)
        sess.start()
        check("leftover accessory whose write times out: code noversion", sess.wait(5) and sess.code == "noversion",
              f"{sess.code}: {sess.reason}")
        sess.close()
        a, b = socket.socketpair()
        sess, *_ = make_session(tmp, b, a, hu_crt, hu_key, transport=FlakyWrites(a, 10 ** 6, aa.PhoneGone))
        sess.start()
        check("a phone that goes during the first write is 'gone'", sess.wait(5) and sess.code == "gone", sess.code)
        sess.close()

        # silence before the video starts is not fatal; after it, it is
        a, b = socket.socketpair()
        phone = FakePhone(b, srv_crt, srv_key, client_ca=hu_crt)
        sess, *_ = make_session(tmp, b, a, hu_crt, hu_key)
        sess.start()
        handshake(phone, sess, opts=True)
        sess.ping_timeout = 2.0
        time.sleep(3.0)
        check("silence before video starts does not end the session", not sess.ended.is_set(), f"{sess.code}: {sess.reason}")
        phone.send(3, 0x8000, aa.f_varint(1, 3))
        phone.send(3, 0x8001, aa.f_varint(1, 1) + aa.f_varint(2, 0))
        wait_for(lambda: sess.video_on)
        check("after video starts, 2 s of silence ends it (timeout)", sess.wait(5) and sess.code == "timeout", f"{sess.code}: {sess.reason}")
        sess.close()
        phone.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def stalled_decoder_test():
    print("a decoder that never reads")
    tmp = tempfile.mkdtemp(prefix="aa-test-")
    try:
        srv_crt, srv_key = openssl_cert(tmp, "phone")
        hu_crt, hu_key = openssl_cert(tmp, "headunit")
        a, b = socket.socketpair()
        phone = FakePhone(b, srv_crt, srv_key, client_ca=hu_crt)
        s = dict(aa.DEFAULTS)
        video = aa.VideoSink(cmd=["sleep", "60"])
        sess = aa.Session(SocketTransport(a), aa.make_ssl_context(hu_crt, hu_key), s, "lcd", (320, 170), video, None, None)
        sess.start()
        handshake(phone, sess, opts=False)
        phone.send(3, 0x8000, aa.f_varint(1, 3))
        phone.send(3, 0x8001, aa.f_varint(1, 1) + aa.f_varint(2, 0))
        wait_for(lambda: sess.video_on)
        pid = video.proc.pid
        t0 = time.monotonic()
        for i in range(4):
            phone.send(3, 0, struct.pack(">Q", i) + bytes(40000))
        check("the session ends on its own within about 4 s (video decoder stalled)",
              sess.wait(5) and sess.code == "video" and "stalled" in sess.reason and time.monotonic() - t0 < 4.5,
              f"{sess.code}: {sess.reason} after {time.monotonic() - t0:.1f}s")
        t1 = time.monotonic()
        sess.close()
        took = time.monotonic() - t1
        check("cleanup takes under 1 s", took < 1.0, f"{took:.2f}s")
        check("no app threads left", wait_for(lambda: not [t for t in threading.enumerate() if t.name.startswith("aa-")], 2),
              str([t.name for t in threading.enumerate()]))
        try:
            os.kill(pid, 0)
            gone = False
        except ProcessLookupError:
            gone = True
        check("the decoder process is gone", gone)
        phone.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def video_sink_tests():
    print("video sink: fallback and ack timing")
    tmp = tempfile.mkdtemp(prefix="aa-test-")
    try:
        out = os.path.join(tmp, "sw.bin")
        fell, acked = [], []
        sink = aa.VideoSink(decoder="h264_v4l2m2m", hw_cmd=["sh", "-c", "exit 1"], cmd=["sh", "-c", f"cat > {out}"],
                            on_fallback=lambda: fell.append(1))
        sink.start()
        cfg = b"\x00\x00\x00\x01\x67SPS\x00\x00\x00\x01\x68PPS"
        idr = b"\x00\x00\x00\x01\x65IDR" + aa.AUD
        p1 = b"\x00\x00\x00\x01\x41P1" + aa.AUD
        p2 = b"\x00\x00\x00\x01\x41P2" + aa.AUD
        sink.submit(cfg, config=True, done=lambda: acked.append("cfg"))
        time.sleep(0.5)                 # the hardware decoder has died by now
        sink.submit(idr, done=lambda: acked.append("idr"))
        sink.submit(p1, done=lambda: acked.append("p1"))
        wait_for(lambda: len(acked) >= 3)
        time.sleep(0.2)
        sink.submit(p2, done=lambda: acked.append("p2"))
        wait_for(lambda: len(acked) >= 4 and os.path.exists(out) and os.path.getsize(out) >= len(cfg + idr + p1 + p2))
        got = open(out, "rb").read() if os.path.exists(out) else b""
        check("hardware decoder dying early falls back to software", fell == [1] and sink.decoder is None, f"{fell} {sink.decoder}")
        check("fallback replays SPS/PPS and the GOP since the last IDR, then carries on", got == cfg + idr + p1 + p2, repr(got)[:80])
        check("acks come after the writes, in order", acked == ["cfg", "idr", "p1", "p2"], repr(acked))
        sink.stop()
        sink.start()
        check("start does nothing once stopped", sink.proc is None)
        # a GOP past the cap is dropped, not replayed
        s2 = aa.VideoSink(cmd=["cat"])
        s2._note_gop(b"\x00\x00\x00\x01\x65" + bytes(10))
        s2._note_gop(bytes(aa.VideoSink.GOP_MAX))
        check("GOP cap", s2.gop is None)
        # audio after stop
        au = aa.AudioOut(cmd=["cat"])
        au.stop()
        au.play("media", bytes(100))
        check("audio.play after stop() restarts nothing", au.thread is None and au.proc is None)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def app_decision_tests():
    print("app reconnect decisions")
    app = aa.App(None)
    now = time.monotonic()
    app.rejected.add((1, 2, 3, 4))
    app.after_session("noversion", True, 1.0, False)
    check("leftover accessory not answering: no hold, quick re-switch", not app.hold and app.cooldown_until - now < 2.0 and not app.rejected,
          f"{app.hold} {app.cooldown_until - now:.1f}")
    app.after_session("gone", False, 5.0, False)
    check("a short failed session holds until replug or r", app.hold)
    app.hold = False
    app.after_session("end", False, 300.0, False)
    check("a long session that ended does not hold", not app.hold)
    app.after_session("bye", False, 300.0, False)
    check("the phone's ByeBye holds", app.hold)
    app.hold = False
    app.after_session("tls", False, 1.0, True)
    check("weak TLS: retry at once at security level 0", app.seclevel0 and not app.hold and app.cooldown_until <= time.monotonic())
    app.settings["decoder"] = "software"
    check("software decoder by default", app.decoder_choice() is None)
    app.hw_failed = True
    app.settings["decoder"] = "hardware"
    check("a failed hardware decoder stays off for the run", app.decoder_choice() is None)


def real_cert_test():
    print("real certificate (network)")
    tmp = tempfile.mkdtemp(prefix="aa-test-real-")
    try:
        try:
            aa.download_cert(tmp)
        except Exception as e:
            check("download and sha256 check of the pinned certificate and key", False, str(e))
            return
        crt, key = aa.cert_paths(tmp)
        check("download and sha256 check of the pinned certificate and key", os.path.getsize(crt) > 500 and os.path.getsize(key) > 500)
        check("written 0600", oct(os.stat(crt).st_mode & 0o777) == "0o600" and oct(os.stat(key).st_mode & 0o777) == "0o600")
        try:
            ctx = aa.make_ssl_context(crt, key)
            check(f"loads under {ssl.OPENSSL_VERSION}", True)
        except aa.AAError as e:
            check(f"loads under {ssl.OPENSSL_VERSION}", False, str(e))
            return
        srv_crt, srv_key = openssl_cert(tmp, "phone")
        a, b = socket.socketpair()
        phone = FakePhone(b, srv_crt, srv_key)
        s = dict(aa.DEFAULTS)
        sess = aa.Session(SocketTransport(a), ctx, s, "lcd", (320, 170), aa.VideoSink(cmd=["cat"]), None, None)
        sess.start()
        try:
            handshake(phone, sess, opts=False)
            check("TLS 1.2 handshake with the real client certificate", sess.state == "run" and sess.tls.obj.version() == "TLSv1.2",
                  f"{sess.state} {sess.tls.obj.version()}")
        finally:
            sess.close()
            phone.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    real = "--real-cert" in sys.argv
    unit_tests()
    r = session_test()
    cleanup_check(*r)
    phone_gone_test()
    slow_start_tests()
    stalled_decoder_test()
    video_sink_tests()
    app_decision_tests()
    if real:
        real_cert_test()
    shutil.rmtree(os.environ["VIBE_AA_DIR"], ignore_errors=True)
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        print("FAILED: " + "; ".join(FAILED))
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
