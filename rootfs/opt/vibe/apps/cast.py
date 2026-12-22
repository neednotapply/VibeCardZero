#!/usr/bin/python3
"""Cast: show what you cast from a phone on the TV (YouTube cast button, DLNA/UPnP apps)."""
TITLE = "Cast"

# Makes the Cardputer a cast target for the two casting systems that need no Google keys:
#
#   YouTube   the smart-TV way. SSDP + DIAL put this device in the cast menu of the phone's YouTube
#             app (same Wi-Fi), and the YouTube Lounge API (the "bind" long-poll channel) carries the
#             commands. "Link with TV code" does the same through YouTube's servers when discovery
#             is blocked (hotel / hotspot client isolation). Pairing is permanent: the screen id is
#             saved, so a linked phone keeps finding this device.
#   DLNA      a UPnP MediaRenderer (AVTransport:1, RenderingControl:1, ConnectionManager:1, GENA
#             events) for every other app that casts to "smart TVs": Web Video Caster, BubbleUPnP...
#
# A real Google Cast receiver is NOT possible: senders check the receiver's device certificate,
# which chains to Google's Cast root. Nothing here pretends to be one, and no credentials taken
# from other receivers are used or fetched.
#
# One file, standard library plus curses, as every app. The receiver (Cast, Player, YouTubeReceiver,
# DlnaRenderer, Ssdp, the HTTP server) knows nothing about the UI: `python3 cast.py --headless`
# runs it without curses, and `--null` swaps mpv for a fake player that only keeps time, which is
# how tools/cast-test.py drives it. The playback itself is one mpv at a time over its JSON IPC.
#
# Protocol sources followed (pinned commits; CLAUDE.md has the background):
#   patrickkfkan/yt-cast-receiver @ 83d61fa (src/lib/app: YouTubeApp, Session, BindParams,
#       RPCConnection, Message, PairingCodeRequestService)    primary reference for the Lounge API,
#       and its pull request 12 @ 0a06781 for the screen id secret (December 2026)
#   aykevl/plaincast @ 7784939 (apps/youtube, server/)         second opinion; DIAL and SSDP
#   FabioGNR/pyytlounge @ 3cb9dc3 (wrapper.py, dial.py)        the remote's side, for tools/cast-test.py
#   hzeller/gmrender-resurrect @ 8a99c64 (src/upnp_*.c)        SCPD actions, LastChange format
# Where they disagree, the choice is marked below with "CONFLICT".
#
# Sections: settings, helpers, network, mpv, player, YouTube, DLNA, SSDP, HTTP, hub, yt-dlp, UI.
import collections
import curses
import fcntl
import hashlib
import http.client
import json
import logging
import os
import queue
import random
import re
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape as _xml_escape

from vibe import __version__ as KIT_VERSION
from vibe import console, tui

log = logging.getLogger("vibe.cast")

PRODUCT = "VibeCardZero"
HTTP_PORT = 8008
SSDP_GROUP, SSDP_PORT = "239.255.255.250", 1900
DIAL_ST = "urn:dial-multiscreen-org:service:dial:1"
MR_TYPE = "urn:schemas-upnp-org:device:MediaRenderer:1"
AVT_TYPE = "urn:schemas-upnp-org:service:AVTransport:1"
RCS_TYPE = "urn:schemas-upnp-org:service:RenderingControl:1"
CM_TYPE = "urn:schemas-upnp-org:service:ConnectionManager:1"
BT_FLAG = "/run/vibe/bt-audio.conf"          # exists while a Bluetooth headset is ALSA "default"
HDMI_AUDIO = "alsa/hdmi:CARD=vc4hdmi,DEV=0"
YTDLP_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"
YTDLP_SUMS_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"


# ---------------------------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------------------------
DEFAULTS = {
    "name": "",                # shown on phones; empty = the hostname
    "play_on": "auto",         # auto (HDMI whenever a monitor is connected, else the LCD) | hdmi | lcd
    "sound": "picture",        # picture (HDMI sound with HDMI picture) | device (this device's speaker / headset)
    "hdmi_mode": "1280x720",   # 1280x720 | preferred (the monitor's own choice)
    "renderer": "gpu",         # gpu | cpu (mpv --vo=drm)
    "max_quality": 720,        # tallest video asked of YouTube: 1080 | 720 | 480 | 360
    "youtube": True,
    "dlna": True,
    "volume": 70,              # 0-100, one value for every sender
    "screen_id": "",           # the YouTube "screen" this device is; phones linked to it keep finding it
    "screen_secret": "",       # what YouTube gave out with screen_id, to show the id is ours; never logged
    "device_id": "",           # this device's id towards YouTube
    "dial_uuid": "",           # the DIAL device
    "dlna_uuid": "",           # the MediaRenderer device
}
CHOICES = {
    "play_on": ("auto", "hdmi", "lcd"),
    "sound": ("picture", "device"),
    "hdmi_mode": ("1280x720", "preferred"),
    "renderer": ("gpu", "cpu"),
    "max_quality": (1080, 720, 480, 360),
}


def appdir():
    """~/.local/share/vibe/cast (VIBE_CAST_DIR overrides it, for the test)."""
    d = os.environ.get("VIBE_CAST_DIR") or os.path.expanduser("~/.local/share/vibe/cast")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def load_settings(path=None):
    s = dict(DEFAULTS)
    try:
        with open(path or os.path.join(appdir(), "settings.json")) as f:
            saved = json.load(f)
        for k, v in saved.items():
            if k not in DEFAULTS:
                continue
            if k in CHOICES:
                ok = v in CHOICES[k]
            elif k == "volume":
                ok = type(v) is int and 0 <= v <= 100
            else:
                ok = type(v) is type(DEFAULTS[k])
            if ok:
                s[k] = v
    except (OSError, ValueError, AttributeError):
        pass
    changed = False
    for k in ("device_id", "dial_uuid", "dlna_uuid"):
        if not s[k]:
            s[k] = str(uuid.uuid4())
            changed = True
    if changed:
        save_settings(s, path)
    return s


def save_settings(s, path=None):
    path = path or os.path.join(appdir(), "settings.json")
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, path)


def device_name(s):
    return (s.get("name") or "").strip() or socket.gethostname().split(".")[0] or "VibeCardZero"


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------
def short(secret):
    """First 4 characters of something secret (tokens, session ids, pairing codes), for the log."""
    return (str(secret)[:4] + "...") if secret else "-"


def xesc(text):
    return _xml_escape(str(text), {'"': "&quot;"})


def fmt_time(sec):
    sec = max(0, int(sec or 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def parse_time(text):
    """'0:01:30', '0:01:30.500' or 'NOT_IMPLEMENTED'-ish junk -> seconds, or None."""
    m = re.fullmatch(r"\s*([+-]?)(\d+):(\d{1,2}):(\d{1,2})(?:\.(\d+))?(?:/\S+)?\s*", text or "")
    if not m:
        return None
    sec = int(m.group(2)) * 3600 + int(m.group(3)) * 60 + int(m.group(4))
    if m.group(5):
        sec += float("0." + m.group(5))
    return -sec if m.group(1) == "-" else sec


def fmt_clock(sec):
    sec = max(0, int(sec or 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def media_url_ok(url):
    """Only http and https are ever handed to mpv: nothing on the LAN gets to make it read a
    local file (file://, edl://, av://, lavfi://...) or open another protocol."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return False
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return False
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return p.scheme.lower() in ("http", "https") and bool(p.hostname)


VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{6,20}")


def fmt_code(code):
    """'123456789012' -> '123 456 789 012'."""
    digits = re.sub(r"\D", "", code or "")
    return " ".join(digits[i:i + 3] for i in range(0, len(digits), 3))


def find_tool(name):
    return shutil.which(name)


def find_ytdlp():
    """The copy this app keeps up to date, then ~/.local/bin/yt-dlp (never overwritten), then PATH."""
    for p in (os.path.join(appdir(), "yt-dlp"), os.path.expanduser("~/.local/bin/yt-dlp")):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("yt-dlp")


def ytdl_format(max_height, fps_cap=30):
    """H.264 only (the hardware decodes it; the software decoder copes with it), at most 30 fps."""
    h, f = int(max_height), int(fps_cap)
    return (f"bv*[vcodec^=avc1][height<={h}][fps<=?{f}]+ba[ext=m4a]/"
            f"b[vcodec^=avc1][height<={h}][fps<=?{f}]/b[height<={h}]/b")


def parse_didl(didl):
    """Title, UPnP class, MIME type and duration out of DIDL-Lite metadata (all optional)."""
    out = {"title": "", "class": "", "mime": "", "duration": None}
    if not didl or len(didl) > 200000:
        return out
    try:
        root = ET.fromstring(didl)
    except ET.ParseError:
        return out
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "title" and not out["title"]:
            out["title"] = (el.text or "").strip()
        elif tag == "class" and not out["class"]:
            out["class"] = (el.text or "").strip()
        elif tag == "res" and not out["mime"]:
            parts = (el.get("protocolInfo") or "").split(":")
            if len(parts) >= 3:
                out["mime"] = parts[2].lower()
            out["duration"] = parse_time(el.get("duration") or "")
    return out


def media_kind(info, url):
    klass, mime = info.get("class", ""), info.get("mime", "")
    if klass.startswith("object.item.imageItem") or mime.startswith("image/"):
        return "image"
    if klass.startswith("object.item.audioItem") or mime.startswith("audio/"):
        return "audio"
    if klass.startswith("object.item.videoItem") or mime.startswith("video/"):
        return "video"
    ext = os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower()
    if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
        return "image"
    if ext in (".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wav"):
        return "audio"
    return "video"


# ---------------------------------------------------------------------------------------------
# network: the interfaces to advertise on
# ---------------------------------------------------------------------------------------------
SIOCGIFFLAGS, SIOCGIFADDR = 0x8913, 0x8915
IFF_UP, IFF_LOOPBACK, IFF_MULTICAST = 0x1, 0x8, 0x1000
SKIP_PREFIXES = ("lo", "tailscale", "tun", "wg", "docker", "veth", "br-", "virbr")
IP_PKTINFO = getattr(socket, "IP_PKTINFO", 8)


def interfaces(multicast=False):
    """[(name, ipv4)] of the usable interfaces: up, with an address, not lo or a VPN/virtual one.
    The Wi-Fi Roamer moves between networks, so this is asked again every time it matters."""
    out = []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _, name in socket.if_nameindex():
            if name.startswith(SKIP_PREFIXES):
                continue
            req = struct.pack("256s", name.encode()[:15])
            try:
                flags = struct.unpack("H", fcntl.ioctl(s, SIOCGIFFLAGS, req)[16:18])[0]
                addr = socket.inet_ntoa(fcntl.ioctl(s, SIOCGIFADDR, req)[20:24])
            except OSError:
                continue
            if not flags & IFF_UP or flags & IFF_LOOPBACK or addr.startswith("169.254."):
                continue
            if multicast and not flags & IFF_MULTICAST:
                continue
            out.append((name, addr))
    finally:
        s.close()
    return out


def is_ip_literal(host):
    try:
        socket.inet_aton(host)
        return host.count(".") == 3
    except OSError:
        return host.startswith("[") or ":" in host


# ---------------------------------------------------------------------------------------------
# mpv: one process, JSON IPC
# ---------------------------------------------------------------------------------------------
MPV_BASE = [
    "--no-config", "--load-scripts=no", "--osc=no", "--load-auto-profiles=no",
    "--load-stats-overlay=no", "--load-console=no", "--load-select=no", "--load-commands=no",
    "--load-positioning=no", "--ao=alsa", "--input-terminal=no", "--input-default-bindings=no",
    "--hwdec=v4l2m2m-copy", "--cache=yes", "--demuxer-max-bytes=24MiB",
    "--demuxer-max-back-bytes=4MiB", "--demuxer-readahead-secs=20", "--network-timeout=30",
    "--msg-level=all=warn", "--term-status-msg=", "--term-playing-msg=",
]
LCD_VF = ("--vf=lavfi=[scale=w=320:h=170:force_original_aspect_ratio=decrease:flags=area,"
          "crop=min(iw\\,320):min(ih\\,170):exact=1],format=rgb565")


_MPV_OPTS = {}
_MPV_DROPPED = set()


def mpv_options(mpv):
    """The option names this mpv knows (mpv --list-options), cached; None if it can't be asked.
    mpv 0.35 (Bookworm, where app packs may run) exits on an option it doesn't have, such as the
    --load-select / --load-commands / --load-positioning of newer ones."""
    if mpv not in _MPV_OPTS:
        names = None
        try:
            out = subprocess.run([mpv, "--no-config", "--list-options"], stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=15).stdout
            found = set(re.findall(r"^\s*--([A-Za-z0-9-]+)", out, re.M))
            names = found if len(found) > 50 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        _MPV_OPTS[mpv] = names
    return _MPV_OPTS[mpv]


def filter_mpv_argv(mpv, argv):
    """argv without the options this mpv doesn't know (everything after '--' is the file)."""
    known = mpv_options(mpv)
    if not known:
        return argv
    out, files = [], False
    for a in argv:
        if files or not a.startswith("--") or a == "--":
            files = files or a == "--"
            out.append(a)
            continue
        name = a[2:].split("=", 1)[0]
        if name in known or (name.startswith("no-") and name[3:] in known):
            out.append(a)
        else:
            if (mpv, name) not in _MPV_DROPPED:      # once per mpv binary, not on every start
                _MPV_DROPPED.add((mpv, name))
                log.info("this mpv has no --%s: left out", name)
    return out


def redact_url(url):
    """scheme://host/... only: media URLs often carry tokens in the path or the query."""
    try:
        p = urllib.parse.urlsplit(str(url))
        return f"{p.scheme}://{p.hostname}/..." if p.scheme and p.hostname else "<media>"
    except ValueError:
        return "<media>"


def _kv(key, value):
    """An mpv key=value list entry whose value has commas: the %len% form."""
    return f"{key}=%{len(value)}%{value}"


def drm_card(connector_prefix):
    """/dev/dri/cardN whose connector is called e.g. 'HDMI-A-1' / 'SPI-1', or None. Card numbers
    follow probe order (the LCD is card0 or card1 depending on when its driver loaded)."""
    import glob
    for status in sorted(glob.glob("/sys/class/drm/card*-*/status")):
        base = os.path.basename(os.path.dirname(status))
        card, _, conn = base.partition("-")
        if conn.startswith(connector_prefix) and card.startswith("card"):
            return "/dev/dri/" + card
    return None


def build_mpv_argv(mpv, sock, req, target, settings, volume, muted, ytdlp=None, idle=False):
    """The mpv command line. target: 'hdmi' | 'lcd'. req: what to play (see Player.play)."""
    argv = [mpv] + MPV_BASE + [f"--input-ipc-server={sock}", f"--volume={int(volume)}",
                               "--mute=" + ("yes" if muted else "no")]
    if target == "hdmi":
        card = drm_card("HDMI-A")
        if settings["renderer"] == "gpu":
            argv += ["--vo=gpu,drm", "--gpu-context=drm"]
        else:
            argv += ["--vo=drm"]
        if card:
            argv.append(f"--drm-device={card}")
        if settings["hdmi_mode"] != "preferred":
            argv.append(f"--drm-mode={settings['hdmi_mode']}")
        if settings["sound"] == "picture":
            argv.append(f"--audio-device={HDMI_AUDIO}")
    else:
        card = drm_card("SPI")
        # YouTube is asked for <= 240 p here, which software decodes without v4l2m2m's slow setup;
        # a DLNA sender may hand over a 1080p clip, which wants the hardware decoder (copy-back
        # frames still go through the lavfi scale).
        argv += ["--vo=drm"] + (["--hwdec=no"] if req.get("source") == "youtube" else []) +                 ["--video-unscaled=downscale-big", "--video-aspect-override=0", LCD_VF]
        if card:
            argv.append(f"--drm-device={card}")
    if os.path.exists(BT_FLAG) and not (target == "hdmi" and settings["sound"] == "picture"):
        argv.append("--audio-buffer=1.0")
    if idle:
        argv += ["--idle=yes", "--force-window=yes", "--keep-open=yes", "--ao=null"]
        return filter_mpv_argv(mpv, argv)
    # Only http(s) gets here (media_url_ok), and mpv may not follow a playlist or an HLS segment
    # list to anything else either.
    wl = "http,https,tcp,tls,crypto,data"
    argv += ["--demuxer-lavf-o=" + _kv("protocol_whitelist", wl),
             "--stream-lavf-o=" + _kv("protocol_whitelist", wl)]
    if req.get("start"):
        argv.append(f"--start={float(req['start']):.1f}")
    if req["kind"] == "image":
        argv += ["--image-display-duration=inf", "--ao=null"]
    if req["source"] == "youtube":
        height = min(settings["max_quality"], 240 if target == "lcd" else 1080)
        argv += ["--ytdl=yes", f"--ytdl-format={ytdl_format(height)}"]
        if ytdlp:
            argv.append(f"--script-opts=ytdl_hook-ytdl_path={ytdlp}")
    else:
        argv.append("--ytdl=no")
    argv += ["--", req["uri"]]
    return filter_mpv_argv(mpv, argv)


class MpvProc:
    """A running mpv and its IPC socket. Events come back through emit(name, **kw)."""

    def __init__(self, argv, sock, emit, logfile, watch=("pause", "paused-for-cache", "duration",
                                                        "media-title")):
        self.argv, self.sock, self.emit, self.logfile = argv, sock, emit, logfile
        self.watch = watch
        self.proc = None
        self.conn = None
        self.lock = threading.Lock()
        self.rid = 0
        self.waiting = {}
        self.stopping = False
        self.loaded = False
        self.end_reason = None
        self.thread = None
        self.cache = {}

    def start(self):
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=self.logfile,
                                     stderr=self.logfile)
        last = self.argv[-1]
        log.info("mpv started (pid %s): %s %s", self.proc.pid, self.argv[0],
                 redact_url(last) if "://" in last else "")
        self.thread = threading.Thread(target=self._run, name="cast-mpv", daemon=True)
        self.thread.start()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _run(self):
        deadline = time.monotonic() + 20
        conn = None
        while self.alive() and time.monotonic() < deadline and not self.stopping:
            try:
                conn = socket.socket(socket.AF_UNIX)
                conn.connect(self.sock)
                break
            except OSError:
                conn.close()
                conn = None
                time.sleep(0.1)
        if conn is not None:
            self.conn = conn
            for i, prop in enumerate(self.watch):
                self._send(["observe_property", i + 1, prop])
            buf = b""
            try:
                while True:
                    data = conn.recv(8192)
                    if not data:
                        break
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        self._line(line)
            except OSError:
                pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        code = self.proc.returncode if self.proc is not None else -1
        for ev in self.waiting.values():
            ev[0].set()
        if self.stopping:
            reason = "stopped"
        elif self.end_reason == "eof":
            reason = "eof"
        elif code in (4, -signal.SIGTERM, -signal.SIGINT, -signal.SIGHUP):
            reason = "stopped"           # asked to quit (Home ends the deepest processes first), not a
                                         # failure; a SIGKILL / SIGSEGV / SIGABRT stays an error
        elif self.end_reason == "error" or not self.loaded:
            reason = "error"
        else:
            reason = "stopped"
        log.info("mpv ended: exit %s, %s", code, reason)
        self.emit("ended", reason=reason, code=code)

    def _line(self, line):
        try:
            msg = json.loads(line)
        except ValueError:
            return
        rid = msg.get("request_id")
        slot = self.waiting.get(rid) if rid is not None else None     # the requester may have given up
        if slot is not None:
            slot[1] = msg
            slot[0].set()
            return
        ev = msg.get("event")
        if ev == "file-loaded":
            self.loaded = True
            self.emit("loaded")
        elif ev == "end-file":
            if msg.get("reason") in ("eof", "error", "quit", "stop"):
                self.end_reason = msg["reason"]
        elif ev == "property-change":
            name, val = msg.get("name"), msg.get("data")
            self.cache[name] = val
            if name == "pause":
                self.emit("paused", value=bool(val))
            elif name == "paused-for-cache":
                self.emit("buffering", value=bool(val))
            elif name == "duration" and val:
                self.emit("duration", value=float(val))
            elif name == "media-title" and val:
                self.emit("title", value=str(val))

    def _send(self, command):
        data = (json.dumps({"command": command}) + "\n").encode()
        try:
            self.conn.sendall(data)
        except (OSError, AttributeError):
            pass

    def command(self, args, timeout=2.0):
        """Run an mpv command; the reply's data, or None."""
        if self.conn is None:
            return None
        with self.lock:
            self.rid += 1
            rid = self.rid
        slot = [threading.Event(), None]
        self.waiting[rid] = slot
        try:
            self.conn.sendall((json.dumps({"command": args, "request_id": rid}) + "\n").encode())
        except OSError:
            self.waiting.pop(rid, None)
            return None
        slot[0].wait(timeout)
        self.waiting.pop(rid, None)
        reply = slot[1]
        if reply and reply.get("error") == "success":
            data = reply.get("data")
            return True if data is None else data
        return None

    def get(self, prop):
        return self.command(["get_property", prop])

    def set(self, prop, value):
        return self.command(["set_property", prop, value]) is not None

    def stop(self):
        self.stopping = True
        if self.alive():
            try:
                self.proc.terminate()
            except OSError:
                pass

    def kill_wait(self, timeout=2.5):
        """Stop it for good: SIGTERM, then SIGKILL, and wait. Never leaves one behind."""
        self.stop()
        if self.proc is not None:
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=3)


class MpvBackend:
    """Plays one request in its own mpv."""
    target = "lcd"

    def __init__(self, player, req, target, emit):
        self.player, self.req, self.target, self.emit = player, req, target, emit
        self.dir = tempfile.mkdtemp(prefix="vibe-cast-")
        self._closed = False
        try:
            sock = os.path.join(self.dir, "ipc")
            argv = build_mpv_argv(player.mpv, sock, req, target, player.settings(), player.volume,
                                  player.muted, player.ytdlp())
            self.mpv = MpvProc(argv, sock, self._event, player.mpv_log())
        except BaseException:
            self._cleanup()
            raise

    def _event(self, name, **kw):
        if name == "ended":
            self._cleanup()
        self.emit(name, **kw)

    def start(self):
        self.mpv.start()

    def _cleanup(self):
        if not self._closed:
            self._closed = True
            shutil.rmtree(self.dir, ignore_errors=True)

    def pause(self, flag):
        self.mpv.set("pause", bool(flag))

    def seek(self, t):
        self.mpv.command(["seek", max(0.0, float(t)), "absolute"])

    def set_volume(self, v, muted):
        self.mpv.set("volume", int(v))
        self.mpv.set("mute", bool(muted))

    def position(self):
        v = self.mpv.get("time-pos")
        return float(v) if isinstance(v, (int, float)) else None

    def duration(self):
        v = self.mpv.cache.get("duration")
        return float(v) if isinstance(v, (int, float)) else None

    def stop(self):
        self.mpv.kill_wait()
        self._cleanup()


class NullBackend:
    """A stand-in for mpv that only keeps time (--null): the protocol can be tested without mpv,
    yt-dlp or a screen. Duration comes from VIBE_CAST_NULL_DURATION (seconds, default 60)."""

    def __init__(self, player, req, target, emit):
        self.player, self.req, self.target, self.emit = player, req, target, emit
        self.dur = float(os.environ.get("VIBE_CAST_NULL_DURATION") or 60) if req["kind"] != "image" else None
        self.base = float(req.get("start") or 0)
        self.t0 = None
        self.paused = False
        self.lock = threading.Lock()
        self.stopping = False
        self.vol = (player.volume, player.muted)
        self.thread = threading.Thread(target=self._run, name="cast-null", daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        time.sleep(0.3)
        if self.stopping:
            return
        with self.lock:
            self.t0 = time.monotonic()
        title = self.req.get("title") or self.req.get("video_id") or ""
        if self.dur:
            self.emit("duration", value=self.dur)
        if title and self.req["source"] == "youtube":
            self.emit("title", value=f"[null] {title}")
        self.emit("loaded")
        while not self.stopping:
            time.sleep(0.05)
            if self.dur and self.position() >= self.dur:
                self.emit("ended", reason="eof", code=0)
                return
        self.emit("ended", reason="stopped", code=0)

    def position(self):
        with self.lock:
            if self.t0 is None:
                return self.base
            if self.paused:
                return self.base
            return self.base + time.monotonic() - self.t0

    def pause(self, flag):
        with self.lock:
            if self.t0 is None:
                self.paused = bool(flag)
                return
            if flag and not self.paused:
                self.base += time.monotonic() - self.t0
            elif not flag and self.paused:
                self.t0 = time.monotonic()
            self.paused = bool(flag)
        self.emit("paused", value=bool(flag))

    def seek(self, t):
        with self.lock:
            self.base = max(0.0, min(float(t), self.dur or float(t)))
            self.t0 = time.monotonic() if self.t0 is not None else None

    def set_volume(self, v, muted):
        self.vol = (v, muted)

    def duration(self):
        return self.dur

    def stop(self):
        self.stopping = True
        self.thread.join(timeout=2)


def ass_escape(text):
    return str(text).replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


class IdleScreen:
    """The 'ready' screen kept on the TV between videos: an idle mpv showing text (OSD overlay)."""

    def __init__(self, player, null=False):
        self.player, self.null = player, null
        self.mpv = None
        self.dir = None
        self.lines = None
        self.fails = 0

    def start(self):
        self.dir = tempfile.mkdtemp(prefix="vibe-cast-")
        sock = os.path.join(self.dir, "ipc")
        if self.null:
            return
        argv = build_mpv_argv(self.player.mpv, sock, {}, "hdmi", self.player.settings(),
                              self.player.volume, self.player.muted, idle=True)
        self.mpv = MpvProc(argv, sock, lambda *a, **k: None, self.player.mpv_log(), watch=())
        self.mpv.start()

    def show(self, lines):
        """Put the text on the screen. It only counts as shown once mpv took it (the IPC socket
        isn't connected for the first moments, and the first call comes before that)."""
        mpv = self.mpv                   # _stop_idle may clear it at any moment
        if lines == self.lines:
            return
        if mpv is None:
            self.lines = lines
            return
        name, ready, extra = lines
        text = (r"{\an5\fnDejaVu Sans\b1\fs58}" + ass_escape(name) + r"\N{\b0\fs38}" + ass_escape(ready))
        for line in extra:
            text += r"\N{\fs34}" + ass_escape(line)
        if mpv.command(["osd-overlay", 1, "ass-events", text, 1280, 720]) is not None:
            self.lines = lines
            self.fails = 0
        elif mpv.conn is not None:
            self.fails += 1
            if self.fails == 5:
                log.warning("the ready screen's text was refused by mpv")

    def stop(self):
        if self.mpv is not None:
            self.mpv.kill_wait()
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
        self.mpv, self.dir = None, None


# ---------------------------------------------------------------------------------------------
# player: one thing at a time, the latest sender wins
# ---------------------------------------------------------------------------------------------
class Player:
    """What is playing, who asked for it, and one shared volume.

    Owners (the YouTube receiver, the DLNA renderer) are told about changes through
    owner.on_player_event(kind, snapshot) on a dispatcher thread, kinds: status, seek, track,
    volume, ended, error, stopped. A newer sender taking over gets the old one's on_replaced()."""

    def __init__(self, cast, null=False):
        self.cast = cast
        self.null = null
        self.lk = threading.RLock()
        self.mpv = find_tool("mpv") or "mpv"
        self.owner = None
        self.backend = None
        self.gen = 0
        self.status = "idle"            # idle | loading | playing | paused
        self.req = None
        self.title = ""
        self.dur = 0.0
        self.pos = 0.0
        self.error = ""
        self.paused = False
        self.buffering = False
        self.loaded = False             # mpv has the file open (file-loaded); IPC commands can work
        self.pending_seek = None        # a seek asked for before that, applied once it has loaded
        self._vol_pending = False
        self._seek_n = 0                # counts seek_abs calls (_after_load skips a seek a newer one overtook)
        self._tv_ev = threading.Event()  # wakes the TV loop at shutdown
        self.volume = cast.settings_get("volume")
        self.muted = False
        self.last_end = time.monotonic()
        self.target = None
        self.retargeted = False
        self.lcd_dirty = False          # the LCD was drawn on by mpv: the TUI must repaint it
        self.idle = None
        self.idle_ok = True
        self.used_hdmi = False
        self.events = queue.Queue()
        self.stopping = False
        self._pos_cache = (0.0, 0.0)
        self._log_fh = None
        self._awake_checked = 0.0
        self._hdmi_gone = 0
        self.threads = [threading.Thread(target=self._dispatch, name="cast-events", daemon=True),
                        threading.Thread(target=self._tv_loop, name="cast-tv", daemon=True)]

    # settings the backends read -------------------------------------------------------------
    def settings(self):
        return self.cast.settings_copy()

    def ytdlp(self):
        return find_ytdlp()

    def mpv_log(self):
        if self.stopping:
            return open(os.devnull, "ab")
        if self._log_fh is None:
            path = os.path.join(appdir(), "mpv.log")
            try:
                if os.path.getsize(path) > 200 * 1024:
                    os.replace(path, path + ".1")
            except OSError:
                pass
            self._log_fh = open(path, "ab", buffering=0)
            self._log_fh.write(f"\n=== {time.strftime('%F %T')} ===\n".encode())
        return self._log_fh

    def start(self):
        for t in self.threads:
            t.start()

    # targets ---------------------------------------------------------------------------------
    def play_target(self):
        """'hdmi' or 'lcd' for the next thing played."""
        if self.cast.settings_get("play_on") == "lcd":
            return "lcd"
        return "hdmi" if console.hdmi_connected() else "lcd"

    def tv_mode(self):
        """Playing on the TV while the console (the TUI) is on the LCD: then a ready screen is
        kept on HDMI between videos. With the console itself on HDMI the TUI is on the TV."""
        return self.play_target() == "hdmi" and console.active() == "lcd"

    # control ---------------------------------------------------------------------------------
    def play(self, owner, req, _retarget=False):
        """req: kind (video|audio|image), source (youtube|dlna), uri, title, start, video_id."""
        replaced = None
        if not self.null:
            mpv_options(find_tool("mpv") or "mpv")      # the first probe can take a while: not under the lock
        with self.lk:
            if self.stopping:
                return
            if self.owner is not None and self.owner is not owner:
                replaced = self.owner
            self._stop_backend()
            self._stop_idle()
            self.owner = owner
            self.gen += 1
            gen = self.gen
            self.req = req
            self.title = req.get("title") or ""
            self.dur = 0.0
            self.pos = float(req.get("start") or 0)
            self.error = ""
            self.paused = self.buffering = False
            self.loaded, self.pending_seek, self._vol_pending = False, None, False
            self.status = "loading"
            self.retargeted = _retarget
            self.target = self.play_target()
            self.used_hdmi = self.used_hdmi or self.target == "hdmi"
            self.mpv = find_tool("mpv") or "mpv"
            cls = NullBackend if self.null else MpvBackend
            try:
                self.backend = cls(self, req, self.target, lambda name, **kw: self._backend_event(gen, name, kw))
                log.info("play %s %s on %s (%s) from %.0f s", req["source"], req["kind"], self.target,
                         "null" if self.null else "mpv", float(req.get("start") or 0))
                self.backend.start()
            except Exception as e:      # building it (log file, temp dir) or starting it
                log.warning("could not start the player: %s", e)
                b, self.backend = self.backend, None
                self.gen += 1
                if b is not None:
                    try:
                        b.stop()
                    except Exception:
                        pass
                self.status, self.error = "idle", "the player could not start"
                self.last_end = time.monotonic()
                self._emit("error")
        if replaced is not None:
            self.events.put(("replaced", replaced, None))
        self._emit("status")

    def _stop_backend(self):
        b, self.backend = self.backend, None
        self.gen += 1                    # whatever it still says is old news
        if b is not None:
            if b.target == "lcd" and not self.null:
                self.lcd_dirty = True
            b.stop()

    def stop(self, owner=None):
        with self.lk:
            if owner is not None and owner is not self.owner:
                return
            had = self.status != "idle"
            self._stop_backend()
            self.status = "idle"
            self.pos = 0.0
            self.paused = self.buffering = False
            self.loaded, self.pending_seek = False, None
            self.last_end = time.monotonic()
        if had:
            self._emit("stopped")

    def clear_owner(self, owner):
        with self.lk:
            if self.owner is owner:
                self.owner = None

    # Backend calls (mpv IPC) are made outside Player.lk and never from mpv's reader thread: the
    # reader is the only thread that reads replies, so a command made on it can only time out.
    def set_paused(self, flag, owner=None):
        with self.lk:
            b = self.backend
            if b is None or (owner is not None and owner is not self.owner):
                return False
            self.paused = bool(flag)
            if self.status in ("playing", "paused"):
                self.status = "paused" if self.paused else "playing"
        b.pause(bool(flag))       # before the file has loaded this may be dropped: _after_load repeats it
        self._emit("status")
        return True

    def toggle_pause(self):
        return self.set_paused(not self.paused)       # also while buffering ("loading")

    def seek_abs(self, t, owner=None):
        with self.lk:
            b = self.backend
            if b is None or (owner is not None and owner is not self.owner):
                return False
            t = max(0.0, float(t))
            if self.dur:
                t = min(t, max(0.0, self.dur - 1))
            self._seek_n += 1
            defer = not self.loaded
            if defer:
                self.pending_seek = t       # mpv rejects a seek before the file is open
            self.pos = t
            self._pos_cache = (0.0, 0.0)
        if not defer:
            b.seek(t)
        self._emit("seek")
        return True

    def seek_rel(self, delta):
        return self.seek_abs(self.position() + delta)

    def set_volume(self, level=None, muted=None):
        with self.lk:
            if level is not None:
                self.volume = max(0, min(100, int(level)))
            if muted is not None:
                self.muted = bool(muted)
            b, vol, mute = self.backend, self.volume, self.muted
            if not self.loaded:
                self._vol_pending = True
        if b is not None:
            b.set_volume(vol, mute)
        self.cast.volume_changed(vol, mute)
        self._emit("volume")

    def _after_load(self, gen, b, seek, seek_n, with_vol):
        """What was asked for while the file was still opening (its own thread: see above). Each
        step asks again, under the lock, whether it is still wanted: a command made in the moments
        after the load must not be undone."""
        try:
            if with_vol:
                with self.lk:
                    ok, vol = gen == self.gen, (self.volume, self.muted)
                if ok:
                    b.set_volume(*vol)
            if seek is not None:
                with self.lk:
                    ok = gen == self.gen and self._seek_n == seek_n
                if ok:
                    b.seek(seek)
            with self.lk:
                ok = gen == self.gen and self.paused
            if ok:
                b.pause(True)
        except Exception:
            log.exception("applying what was asked while loading")

    def position(self):
        with self.lk:
            b = self.backend
            if b is None or not (self.status in ("playing", "paused") or (self.loaded and self.status == "loading")):
                return self.pos
            t, v = self._pos_cache
            if time.monotonic() - t < 0.2:
                return v
        v = b.position()
        with self.lk:
            if v is not None:
                self.pos = v
            self._pos_cache = (time.monotonic(), self.pos)
            return self.pos

    def snapshot(self):
        pos = self.position()
        with self.lk:
            dur = self.dur or (self.backend.duration() if self.backend else 0) or 0.0
            return {"owner": self.owner, "status": self.status, "pos": pos, "dur": dur,
                    "title": self.title, "req": self.req, "volume": self.volume,
                    "muted": self.muted, "error": self.error, "target": self.target}

    def active(self):
        return self.status != "idle"

    # events from the backend ------------------------------------------------------------------
    def _backend_event(self, gen, name, kw):
        if gen != self.gen:      # old news
            return
        # play() / stop() hold the lock while they join this very (reader) thread, and bump gen first:
        # so wait for the lock in short turns and give up the moment the event is old news
        while not self.lk.acquire(timeout=0.05):
            if gen != self.gen:
                return
        try:
            kind = self._backend_event_locked(gen, name, kw)
        finally:
            self.lk.release()
        if kind:
            self._emit(kind)

    def _backend_event_locked(self, gen, name, kw):
        if True:
            if gen != self.gen:
                return None
            kind = None
            if name == "loaded":
                self.loaded = True
                if self.status == "loading":
                    self.status = "paused" if self.paused else "playing"
                    kind = "status"
                seek, self.pending_seek = self.pending_seek, None
                vol = (self.volume, self.muted) if self._vol_pending else None
                self._vol_pending = False
                if self.backend is not None and (seek is not None or vol is not None or self.paused):
                    threading.Thread(target=self._after_load, daemon=True, name="cast-after-load",
                                     args=(gen, self.backend, seek, self._seek_n, vol is not None)).start()
            elif name == "paused":
                if not self.loaded:      # mpv's first report, before our pause (if any) reached it
                    return None
                self.paused = kw["value"]
                if self.status in ("playing", "paused"):
                    self.status = "paused" if self.paused else "playing"
                    kind = "status"
            elif name == "buffering":
                self.buffering = kw["value"]
                if self.loaded:      # before that, "loading" is the file opening, not an underrun
                    if self.status == "playing" and self.buffering:
                        self.status = "loading"
                        kind = "status"
                    elif self.status == "loading" and not self.buffering:
                        self.status = "paused" if self.paused else "playing"
                        kind = "status"
            elif name == "duration":
                self.dur = kw["value"]
                kind = "track"
            elif name == "title":
                if not (self.req or {}).get("title"):
                    self.title = kw["value"]
                    kind = "track"
            elif name == "ended":
                if (kw["reason"] in ("error", "stopped") and self.target == "hdmi" and not self.retargeted
                        and not console.hdmi_connected() and self.owner is not None):
                    threading.Thread(target=self._retarget, args=(gen,), daemon=True).start()
                    return None
                if self.target == "lcd" and not self.null:
                    self.lcd_dirty = True
                self.backend = None
                self.gen += 1
                self.status = "idle"
                self.last_end = time.monotonic()
                self.paused = self.buffering = False
                self.loaded, self.pending_seek = False, None
                if kw["reason"] == "eof":
                    self.pos = self.dur
                    kind = "ended"
                elif kw["reason"] == "error":
                    self.error = "the player could not play it"
                    kind = "error"
                else:
                    kind = "stopped"
        return kind

    def _retarget(self, gen):
        """The monitor went away while playing on it: carry on on the LCD from where it was."""
        with self.lk:
            if gen != self.gen or self.owner is None or self.req is None:
                return
            owner, req = self.owner, dict(self.req)
            req["start"] = self.pos
        log.info("HDMI went away: continuing on the LCD at %.0f s", req["start"])
        self.play(owner, req, _retarget=True)

    def _emit(self, kind):
        with self.lk:
            owner = self.owner
        self.events.put((kind, owner, None))

    def _dispatch(self):
        while not self.stopping:
            try:
                kind, owner, _ = self.events.get(timeout=0.5)
            except queue.Empty:
                continue
            if kind == "quit":                    # shutdown()'s wake-up
                return
            try:
                if kind == "replaced":
                    owner.on_replaced()
                elif kind == "volume":
                    # the one volume belongs to every sender: a phone's setVolume wants its
                    # onVolumeChanged and DLNA subscribers their LastChange, whoever owns the player
                    snap = self.snapshot()
                    for r in (self.cast.youtube, self.cast.dlna):
                        try:
                            r.on_player_event("volume", snap)
                        except Exception:
                            log.exception("telling %s the volume", r.name)
                    self.cast.player_changed(kind)
                else:
                    if owner is not None:
                        owner.on_player_event(kind, self.snapshot())
                    self.cast.player_changed(kind)
            except Exception:
                log.exception("handling player event %s", kind)

    # the TV: ready screen, monitor unplugged, backlight ------------------------------------------
    def _stop_idle(self):
        idle, self.idle = self.idle, None
        if idle is not None:
            idle.stop()

    def _tv_loop(self):
        while not self.stopping:
            if self._tv_ev.wait(0.5):
                return
            try:
                self._tv_tick()
            except Exception:
                log.exception("tv loop")

    def _tv_tick(self):
        now = time.monotonic()
        if not self.null:
            mpv_options(self.mpv)         # the first probe can be slow: never under the lock
        with self.lk:
            if self.stopping:
                return
            want = (self.idle_ok and self.status == "idle" and now - self.last_end > 1.5
                    and self.tv_mode() and not self.cast.paused)
            if want and self.idle is None:
                self.idle = IdleScreen(self, self.null)
                self.used_hdmi = True
                self.idle.start()
                log.info("ready screen on the TV")
            elif not want and self.idle is not None:
                self._stop_idle()
                if self.status == "idle" and not self.tv_mode():
                    self.cast.release_hdmi()
            idle = self.idle
            # unplugged mid-play: mpv usually dies by itself; this catches the one that doesn't
            if self.backend is not None and self.target == "hdmi" and not self.retargeted and not self.null:
                self._hdmi_gone = 0 if console.hdmi_connected() else self._hdmi_gone + 1
                if self._hdmi_gone >= 4 and self.owner is not None:
                    self._hdmi_gone = 0
                    threading.Thread(target=self._retarget, args=(self.gen,), daemon=True).start()
            # vibed turns the backlight off when idle; while something plays on the LCD it stays on,
            # unless the user locked the screen
            if self.status in ("loading", "playing") and self.target == "lcd" and not self.null \
                    and now - self._awake_checked > 10:
                self._awake_checked = now
                self.cast.keep_awake()
        if idle is not None:      # an IPC call: not under the lock
            idle.show(self.cast.idle_lines())

    def shutdown(self):
        with self.lk:
            self.stopping = True       # play() and the TV loop do nothing from here on
            self._stop_backend()
            self._stop_idle()
            self.status = "idle"
        self._tv_ev.set()                          # wake the TV loop and the dispatcher at once
        self.events.put(("quit", None, None))
        for t in self.threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=1)
        if self._log_fh:
            try:
                self._log_fh.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------------------------
# YouTube: the Lounge API (the cast target of the phone's YouTube app)
# ---------------------------------------------------------------------------------------------
# What a phone does: it finds this device by DIAL, GETs /apps/YouTube and POSTs a pairingCode to
# it (or the user types a TV code). The receiver registers that code with YouTube
# (register_pairing_code); the phone asks YouTube for the screen behind the code (get_screen),
# gets this receiver's screen id and lounge token, and binds to the same "bc/bind" channel as a
# REMOTE_CONTROL. Commands then arrive on this receiver's long-poll, and its state goes back as
# POSTs to the same channel.
# Since mid-December 2026 a screen id comes with a secret, and YouTube answers 403 "Invalid or
# missing screen id secret" to a bind, register_pairing_code or get_pairing_code without it. Phones
# never get to see it. An id from before has none and can't get one, so it is replaced.
UA = "Mozilla/5.0 (Linux; VibeCardZero) Cast/1"
YT_BASE = "https://www.youtube.com"
YT_API = YT_BASE + "/api/lounge"
YT_BIND = YT_API + "/bc/bind"
# CONFLICT: the device info. yt-cast-receiver sends brand Generic / model SmartTV, a TVHTML5 client
# and "unsupported" for dialAdditionalDataSupportLevel; pyytlounge's recorded LG sample says "full".
# This follows yt-cast-receiver (proven against current phones), although /apps/YouTube does carry
# additionalData/screenId as plaincast-era clients and pyytlounge expect.
DEVICE_INFO = {"brand": "Generic", "model": "SmartTV", "year": 0, "os": "Linux", "osVersion": "",
               "chipset": "", "clientName": "TVHTML5", "dialAdditionalDataSupportLevel": "unsupported",
               "mdxDialServerType": "MDX_DIAL_SERVER_TYPE_UNKNOWN"}
YT_STATE = {"idle": -1, "playing": 1, "paused": 2, "loading": 3, "stopped": 4}


def yt_http(method, url, data=None, timeout=20):
    """(status, body bytes). `data` is a form body."""
    body = None
    headers = {"User-Agent": UA}
    if data is not None:
        body = urllib.parse.urlencode({k: _form(v) for k, v in data.items()}).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        except OSError:
            return e.code, b""


def _form(v):
    if v is True:
        return "true"
    if v is False:
        return "false"
    return v


def parse_chunks(buf):
    """The bind channel's framing: '<length>\\n<JSON array of [aid, [name, args...]]>', repeated.
    Returns ([[aid, [name, ...]], ...], rest). The length isn't needed: a JSON value that doesn't
    parse yet is simply an unfinished chunk, kept for the next read."""
    events = []
    dec = json.JSONDecoder()
    while True:
        text = buf.lstrip()
        if not text:
            return events, ""
        m = re.match(r"(\d+)\n", text)
        body = text[m.end():] if m else text
        if not body.lstrip():
            return events, text
        try:
            value, end = dec.raw_decode(body.lstrip())
        except ValueError:
            return events, text if len(text) < (1 << 20) else ""
        rest = body.lstrip()[end:]
        if isinstance(value, list):
            events.extend(e for e in value if isinstance(e, list) and len(e) == 2
                          and isinstance(e[1], list) and e[1])
        buf = rest


class ScreenUnknown(RuntimeError):
    """YouTube really answered that it doesn't know this screen id."""


class _Sess:
    """The state of one YouTubeReceiver.start(): what its threads share with each other and with
    nobody else."""

    def __init__(self):
        self.ev = threading.Event()         # set by stop()
        self.ready = threading.Event()      # the bind session is up
        self.sid = self.gsid = ""
        self.aid, self.rid, self.ofs = 3, 0, 0
        self.token = ""
        self.refresh_at = 0.0
        self.conn = None
        self.dead = False
        self.asked = False                  # ...because the user renamed the device or unlinked the phones
        self.up = False                     # this bind session got as far as ready


def _sess_attr(name):
    return property(lambda self: getattr(self._cur(), name),
                    lambda self, v: setattr(self._cur(), name, v))


class SessionDead(Exception):
    """The bind session is no good any more (unknown SID, gone, token expired): start a new one."""


class YouTubeReceiver:
    """The cast screen. Owns the Lounge session and the queue the phones set."""
    name = "YouTube"

    def __init__(self, cast):
        self.cast = cast
        self.lock = threading.RLock()
        # The session state (stop Event, ready, sid, gsid, rid, aid, ofs, token, conn...) lives in a
        # _Sess made by each start(). That start's threads reach it through these attributes
        # (thread-local, see _cur), so a thread that outlives stop() - stuck in a 20 s request -
        # only ever touches its own, dead session and never the next start's.
        self._tl = threading.local()
        self._current = _Sess()
        self.status = "off"
        self.detail = ""
        self.remotes = {}
        self.screen_id = self.secret = ""
        self.made_id = ""               # the screen id made since the app started, if any
        self.outq = queue.Queue()
        self.cmdq = queue.Queue()
        self.ids, self.idx, self.cur = [], -1, ""
        self.list_id = self.ctt = self.params = ""
        self.cpn = ""
        self.announced = None
        self.fail_streak = 0
        self._adv = None                # token of the pending error auto-advance; any command cancels it
        self.code, self.code_at, self.code_wanted = "", 0.0, False
        self.code_retry = 0.0           # after a failed TV code request, no new one before this time
        self.threads = []
        self.last_tick = 0.0

    def _cur(self):
        return getattr(self._tl, "sess", None) or self._current

    stop_ev = property(lambda self: self._cur().ev)
    ready = property(lambda self: self._cur().ready)
    sid = _sess_attr("sid")
    gsid = _sess_attr("gsid")
    aid = _sess_attr("aid")
    rid = _sess_attr("rid")
    ofs = _sess_attr("ofs")
    token = _sess_attr("token")
    refresh_at = _sess_attr("refresh_at")
    conn = _sess_attr("conn")
    dead = _sess_attr("dead")
    asked = _sess_attr("asked")
    up = _sess_attr("up")

    def _run_as(self, sess, fn):
        self._tl.sess = sess
        fn()

    def _live(self):
        """Raised in a thread of a stopped start: it must not write any shared state."""
        if self.stop_ev.is_set():
            raise SessionDead("stopped")

    @staticmethod
    def _drain(q):
        try:
            while True:
                q.get_nowait()
        except queue.Empty:
            pass

    # lifecycle -------------------------------------------------------------------------------
    def start(self):
        if self.threads:
            return
        sess = self._current = _Sess()
        self._drain(self.outq)           # nothing queued by an older session runs in this one
        self._drain(self.cmdq)
        self.status = "starting"
        self.threads = [threading.Thread(target=self._run_as, args=(sess, t),
                                         name="cast-yt-" + t.__name__.strip("_"), daemon=True)
                        for t in (self._main, self._sender, self._worker, self._code_loop)]
        for t in self.threads:
            t.start()

    def goodbye_start(self):
        """Tell the phones the screen is gone, from its own thread (a network call, ~1 s at most).
        Returns the thread to join, or None if there is no session to say goodbye in."""
        sess = self._current
        if not (self.threads and sess.ready.is_set() and sess.sid):
            return None

        def bye():
            self._tl.sess = sess
            try:
                self._post([("loungeScreenDisconnected", {})], timeout=1)
            except Exception:
                pass
        t = threading.Thread(target=bye, name="cast-yt-bye", daemon=True)
        t.start()
        return t

    def stop(self, goodbye=True):
        """Local cleanup, quickly (the threads are daemons and their stop Event disarms them), and
        the goodbye in parallel, bounded to ~1 s from the start. Cast.stop starts the goodbye itself,
        before anything else, and passes goodbye=False."""
        if not self.threads:
            return
        t0 = time.monotonic()
        bye = self.goodbye_start() if goodbye else None
        sess = self._current
        sess.ev.set()
        sess.dead = True
        sock = getattr(sess.conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.outq.put(None)               # wake the sender and the worker at once
        self.cmdq.put(None)
        sess.ready.set()                  # ... and the sender if it waits for the session
        self.cast.player.clear_owner(self)
        end = time.monotonic() + 0.3      # one deadline for all of them
        late = 0
        for t in self.threads:
            t.join(timeout=max(0.0, end - time.monotonic()))
            late += t.is_alive()
        if late:
            log.info("youtube: %d thread(s) still finishing a request; their stop Event disarms them", late)
        self.threads = []
        self.status = "off"
        self.remotes.clear()
        self._drain(self.outq)
        self._drain(self.cmdq)
        if bye is not None:
            bye.join(max(0.0, t0 + 1.0 - time.monotonic()))
        log.info("youtube: stopped")

    def running(self):
        return bool(self.threads)

    def status_line(self):
        if not self.running():
            return "off"
        n = len(self.remotes)
        if self.status == "ready":
            return "ready" + (f", {n} phone{'s' if n != 1 else ''}" if n else "")
        return self.status + (f" ({self.detail})" if self.detail else "")

    def _set(self, status, detail=""):
        if self.stop_ev.is_set():
            return
        if (status, detail) != (self.status, self.detail):
            log.info("youtube: %s %s", status, detail)
        self.status, self.detail = status, detail

    def _kill(self):
        self.dead = True
        self.ready.clear()
        conn = self.conn
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)     # wakes the poll thread (close() would wait for its read)
            except OSError:
                pass

    # the session ------------------------------------------------------------------------------
    def _main(self):
        backoff = 2.0
        early = 0                       # sessions in a row that came up and soon died
        while not self.stop_ev.is_set():
            t0 = time.monotonic()
            ended = False
            try:
                self._session()
            except SessionDead as e:
                log.info("youtube: session ended: %s", e)
                self._set("reconnecting")
                ended = True
            except Exception as e:
                log.warning("youtube: %s: %s", type(e).__name__, e)
                self._set("offline", str(e)[:30])
            if self.stop_ev.is_set():
                break
            self.ready.clear()
            lived = time.monotonic() - t0
            if ended and (self.asked or lived > 10):
                backoff, early = 1.0, 0
            elif lived > 60:
                backoff, early = 2.0, 0
            elif self.up:               # an outage before it doesn't count, dying at once every time does
                early += 1
                backoff = min(2.0 ** min(early, 7), 120.0)
            if self.stop_ev.wait(backoff):
                break
            backoff = min(backoff * 2, 120.0)

    def _session(self):
        self._set("connecting")
        self.dead = self.asked = self.up = False
        self.sid = self.gsid = ""
        self._screen()
        try:
            self._init_bind()
        except ScreenUnknown as e:
            # Replaced once: if YouTube refuses an id it has just made, another one won't help, and
            # each new one unlinks every phone.
            if self.screen_id == self.made_id:
                raise RuntimeError(f"new screen id refused too ({e})")
            log.warning("youtube: saved screen id refused (%s): getting a new one", e)
            self._screen(renew=True)
            self._init_bind()
        self._live()
        self.up = True
        self.ready.set()
        self.code, self.code_retry = "", 0.0
        self._set("ready")
        log.info("youtube: bound as screen %s (session %s)", short(self.screen_id), short(self.sid))
        while not self.stop_ev.is_set():
            if self.dead:
                raise SessionDead("restart requested")
            if time.time() > self.refresh_at:
                raise SessionDead("lounge token refresh")
            self._poll()

    def _screen(self, renew=False):
        s = self.cast.settings_get
        sid, secret = s("screen_id"), s("screen_secret")
        if sid and not secret:
            log.info("youtube: the saved screen id has no secret, so YouTube refuses it: getting a new one")
        if renew or not (sid and secret):
            sid, secret = self._new_screen_id()
        try:
            self._get_token(sid)
        except ScreenUnknown as e:
            # Only when YouTube answered that it doesn't know this screen: a timeout, a 5xx or a
            # captive portal's page must not throw the id away (that would unlink every phone).
            # Those errors go up, and the session's backoff tries again.
            if sid == self.made_id:     # made just now, or refused before: see _session
                raise RuntimeError(f"new screen id refused too ({e})")
            log.warning("youtube: saved screen id refused (%s): getting a new one", e)
            sid, secret = self._new_screen_id()
            self._get_token(sid)
        self._live()
        self.screen_id, self.secret = sid, secret

    def _new_screen_id(self):
        """(screen id, its secret), new from YouTube and saved. The old one stays until then."""
        status, body = yt_http("GET", YT_API + "/pairing/generate_screen_id?enable_screen_id_secret_generation=true")
        try:
            d = json.loads(body)
        except ValueError:              # without the flag it answers a bare id, which is no use any more
            d = None
        sid, secret = (str(d.get(k) or "") for k in ("screenId", "screenIdSecret")) if isinstance(d, dict) else ("", "")
        if status != 200 or not re.fullmatch(r"[\w-]{10,200}", sid) or not re.fullmatch(r"[\w+/=.~-]{8,1000}", secret):
            raise RuntimeError(f"generate_screen_id: HTTP {status}, no id with a secret")
        self._live()
        self.cast.settings_set(screen_id=sid, screen_secret=secret)
        self.made_id = sid
        self.remotes.clear()
        log.info("youtube: new screen id %s", short(sid))
        return sid, secret

    def _proof(self):
        """The parameters that show YouTube this screen id is ours. Binds and pairing need them."""
        return {"screenIdSecret": self.secret, "enforce_screen_id_secret_validation": "true"}

    def _get_token(self, screen_id):
        status, body = yt_http("POST", YT_API + "/pairing/get_lounge_token_batch", {"screen_ids": screen_id})
        self._live()
        # What YouTube answers (checked live from WSL, 2026-12-07): ANY well-formed screen id, even a
        # made-up one, gets a 200 with a fresh loungeToken, so "unknown" can't be told from a good id
        # there; a malformed or empty id gets 400 "screen_ids parameter error". Only those two are
        # taken as "YouTube doesn't know this screen". Any other 4xx (a portal's 401/403, a bot
        # block, 429...) says nothing about the screen and is retried with the saved id kept.
        if status == 400 and b"screen_ids parameter error" in body:
            raise ScreenUnknown("get_lounge_token_batch: the id was refused as malformed")
        if status != 200:
            raise RuntimeError(f"get_lounge_token_batch: HTTP {status}")
        try:
            data = json.loads(body)
        except ValueError:                  # not JSON at all: a sign-in page, an error page
            raise RuntimeError("get_lounge_token_batch: not a JSON answer")
        screens = data.get("screens") if isinstance(data, dict) else None
        if not isinstance(screens, list):
            raise RuntimeError("get_lounge_token_batch: unexpected answer")
        scr = screens[0] if screens and isinstance(screens[0], dict) else {}
        token = scr.get("loungeToken")
        if not token:
            raise ScreenUnknown("get_lounge_token_batch: no token for this screen")
        self.token = token
        now = time.time()
        due = now + float(scr.get("refreshIntervalMs") or 1123200000) / 1000
        if scr.get("expiration"):
            due = min(due, float(scr["expiration"]) / 1000 - 3600)
        self.refresh_at = max(due, now + 300)
        log.info("youtube: lounge token %s, renewed in %.1f days", short(token), (self.refresh_at - now) / 86400)

    def _qs(self, kind):
        """The query string of a bind request: 'init' (new session), 'send' or 'rpc' (the poll)."""
        s = self.cast.settings_get
        q = {"device": "LOUNGE_SCREEN", "id": s("device_id"), "obfuscatedGaiaId": "",
             "name": device_name(self.cast.settings_copy()), "app": "ytcr", "theme": "cl",
             "capabilities": "dsp,mic,dpa,ntb", "cst": "m", "mdxVersion": 2,
             "loungeIdToken": self.token, "VER": 8, "v": 2, "zx": secrets.token_hex(6), "t": 1,
             **self._proof()}
        if kind == "init":
            q.update(deviceInfo=json.dumps(DEVICE_INFO, separators=(",", ":")), RID=self.rid, CVER=1)
            self.rid += 1
        elif kind == "send":
            q.update(deviceInfo=json.dumps(DEVICE_INFO, separators=(",", ":")), SID=self.sid,
                     RID=self.rid, AID=self.aid, gsessionid=self.gsid)
            self.rid += 1
        else:
            q.update(RID="rpc", SID=self.sid, CI=0, AID=self.aid, gsessionid=self.gsid, TYPE="xmlhttp")
        return urllib.parse.urlencode(q)

    def _init_bind(self):
        self.rid = random.randint(41000, 49999)
        self.aid, self.ofs = 3, 0
        self._live()
        status, body = yt_http("POST", YT_BIND + "?" + self._qs("init"), {"count": 0})
        self._live()
        if status == 403 and b"screen id secret" in body:
            raise ScreenUnknown("bind: its secret was refused")
        if status != 200:               # 401 and 403 too: the token is new, so trying again at once won't help
            raise RuntimeError(f"bind: HTTP {status}")
        events, _ = parse_chunks(body.decode("utf-8", "replace"))
        for aid, arr in events:
            self._event(aid, arr, init=True)
        if not self.sid or not self.gsid:
            raise RuntimeError("bind: no session in the answer")

    def _event(self, aid, arr, init=False):
        if self.stop_ev.is_set():         # an old session's thread, finishing late
            return
        name, args = arr[0], arr[1:]
        if isinstance(aid, int):
            self.aid = max(self.aid, aid)
        if name == "c" and args:
            self.sid = str(args[0])
        elif name == "S" and args:
            self.gsid = str(args[0])
        elif name == "noop":
            pass
        else:
            payload = args[0] if len(args) == 1 else (args or None)
            self.cmdq.put((name, payload if isinstance(payload, dict) else {}))

    def _poll(self):
        """One long-poll: read events until the server ends it (every minute or so)."""
        t0 = time.monotonic()
        conn = http.client.HTTPSConnection("www.youtube.com", timeout=75)
        self.conn = conn
        try:
            conn.request("GET", "/api/lounge/bc/bind?" + self._qs("rpc"), headers={"User-Agent": UA})
            resp = conn.getresponse()
            if resp.status in (400, 401, 403, 404, 410):
                raise SessionDead(f"bind answered {resp.status} {resp.reason}")
            if resp.status != 200:
                raise RuntimeError(f"poll: HTTP {resp.status}")
            buf = ""
            dec = __import__("codecs").getincrementaldecoder("utf-8")("replace")
            while not self.stop_ev.is_set():
                try:
                    chunk = resp.read1(8192)
                except (AttributeError, ValueError):     # the server ended the stream and http.client closed it
                    chunk = b""
                if not chunk:
                    break
                buf += dec.decode(chunk)
                events, buf = parse_chunks(buf)
                for aid, arr in events:
                    self._event(aid, arr)
        except (socket.timeout, TimeoutError):
            pass
        except (OSError, http.client.HTTPException) as e:
            if self.stop_ev.is_set() or self.dead:
                return
            raise RuntimeError(f"poll: {e}")
        finally:
            try:
                conn.close()
            except OSError:
                pass
            if self.conn is conn:
                self.conn = None
        if time.monotonic() - t0 < 1.0:
            self.stop_ev.wait(1.0)          # an instant end, again and again: don't spin

    # sending ----------------------------------------------------------------------------------
    def tell(self, *msgs):
        """Queue messages (name, payload dict) for the phones. Nobody connected: nothing to say."""
        if not self.remotes:
            return
        for m in msgs:
            self.outq.put(m)

    def _post(self, batch, timeout=20):
        with self.lock:
            q = self._qs("send")
            ofs = self.ofs
            self.ofs += len(batch)
        data = {"count": len(batch), "ofs": ofs}
        for i, (name, payload) in enumerate(batch):
            data[f"req{i}__sc"] = name
            for k, v in payload.items():
                data[f"req{i}_{k}"] = v
        status, _ = yt_http("POST", YT_BIND + "?" + q, data, timeout=timeout)
        if status == 200:
            return True
        log.info("youtube: send %s -> HTTP %s", "+".join(n for n, _ in batch), status)
        if status in (400, 401, 403, 410):
            self._kill()
        return False

    def _sender(self):
        while not self.stop_ev.is_set():
            try:
                batch = [self.outq.get(timeout=1)]
            except queue.Empty:
                continue
            if batch[0] is None:             # stop()'s wake-up
                continue
            while len(batch) < 8:
                try:
                    m = self.outq.get_nowait()
                except queue.Empty:
                    break
                if m is not None:
                    batch.append(m)
            for attempt in range(3):
                if not self.ready.wait(30) or self.stop_ev.is_set():
                    break
                try:
                    if self._post(batch):
                        break
                except Exception as e:
                    log.info("youtube: send failed: %s", e)
                if self.stop_ev.wait(1 + attempt):
                    break

    # what the phones are told ------------------------------------------------------------------
    def _owned(self, snap):
        return snap["owner"] is self and bool(self.cur)

    def _state_code(self, snap):
        if snap["owner"] is self and snap["status"] != "idle":
            return YT_STATE[snap["status"]]
        return YT_STATE["stopped"] if self.cur else YT_STATE["idle"]

    def _times(self, snap):
        pos = round(snap["pos"], 3) if self._owned(snap) else 0
        dur = round(snap["dur"], 3) if self._owned(snap) else 0
        return pos, dur

    def msg_state(self, snap):
        pos, dur = self._times(snap)
        st = self._state_code(snap)
        return ("onStateChange", {"state": st, "currentTime": pos, "duration": dur,
                                  "loadedTime": dur if st in (1, 2, 3) else 0,
                                  "seekableStartTime": 0, "seekableEndTime": dur, "cpn": self.cpn})

    def msg_now_playing(self, snap):
        if not self.cur:
            return ("nowPlaying", {})
        pos, dur = self._times(snap)
        st = self._state_code(snap)
        p = {"currentTime": pos, "duration": dur, "cpn": self.cpn, "loadedTime": dur if st in (1, 2, 3) else 0,
             "videoId": self.cur, "state": st, "seekableStartTime": 0, "seekableEndTime": dur}
        if self.list_id:
            p["listId"] = self.list_id
        if self.idx >= 0:
            p["currentIndex"] = self.idx
        if self.ctt:
            p["ctt"] = self.ctt
        if self.params:
            p["params"] = self.params
        return ("nowPlaying", p)

    def msg_prev_next(self):
        return ("onHasPreviousNextChanged", {"hasPrevious": self.idx > 0,
                                             "hasNext": 0 <= self.idx < len(self.ids) - 1})

    def msg_volume(self):
        return ("onVolumeChanged", {"volume": self.cast.player.volume, "muted": self.cast.player.muted})

    def greet(self):
        snap = self.cast.player.snapshot()
        self.tell(self.msg_prev_next(), ("onAutoplayModeChanged", {"autoplayMode": "UNSUPPORTED"}),
                  self.msg_now_playing(snap), self.msg_state(snap), self.msg_volume())

    def on_player_event(self, kind, snap):
        if kind == "volume":                 # the one volume: whoever owns the player
            self.tell(self.msg_volume())
            return
        if snap["owner"] is not self:
            return
        if kind in ("status", "track", "seek"):
            key = (self.cur, self.idx, self.cpn)
            if snap["status"] == "playing":
                self.fail_streak = 0
            if key != self.announced:
                self.announced = key
                self.tell(self.msg_now_playing(snap), self.msg_prev_next(), self.msg_state(snap))
            else:
                self.tell(self.msg_state(snap))
        elif kind == "ended":
            self._advance()
        elif kind == "error":
            log.info("youtube: could not play %s", self.cur)
            self.fail_streak += 1
            if self.fail_streak < 3 and self.idx + 1 < len(self.ids):
                # not at once: when the app is being shut down (Home ends mpv first) a new mpv
                # must not start; and a failing video doesn't hammer the server
                with self.lock:
                    tok = self._adv = object()
                tm = threading.Timer(1.0, self._advance_after_error, args=(self.stop_ev, tok))
                tm.daemon = True
                tm.start()
            else:
                self.tell(self.msg_state(snap))
        elif kind == "stopped":
            self.tell(self.msg_state(snap))

    def on_replaced(self):
        """Another sender (DLNA) took the screen: the phones are told it stopped."""
        log.info("youtube: replaced by another sender")
        self.announced = None
        snap = self.cast.player.snapshot()
        self.tell(self.msg_state(snap), self.msg_now_playing(snap))

    # the queue --------------------------------------------------------------------------------
    def _play_index(self, i, start=0.0):
        with self.lock:
            self._adv = None
            if not 0 <= i < len(self.ids):
                return
            self.idx, self.cur = i, self.ids[i]
            self.cpn = secrets.token_urlsafe(12)[:16]
            self.announced = None
            vid = self.cur
        self.cast.player.play(self, {"kind": "video", "source": "youtube", "video_id": vid, "title": "",
                                     "uri": f"https://www.youtube.com/watch?v={vid}", "start": start})

    def _advance_after_error(self, ev, tok):
        pl = self.cast.player
        with self.lock:
            if self._adv is not tok:      # a stop, a new video or a disconnect came in meanwhile
                return
            self._adv = None
        if ev.is_set() or pl.stopping or pl.owner is not self or pl.status != "idle":
            return
        self._advance()

    def _advance(self):
        with self.lock:
            nxt = self.idx + 1
            ok = nxt < len(self.ids)
        if ok:
            self._play_index(nxt)
        else:
            log.info("youtube: end of the queue")
            snap = self.cast.player.snapshot()
            self.tell(self.msg_state(snap), self.msg_prev_next())

    # commands from the phones ------------------------------------------------------------------
    def _worker(self):
        while not self.stop_ev.is_set():
            try:
                item = self.cmdq.get(timeout=1.0)
            except queue.Empty:
                self._tick()
                continue
            if item is None:                 # stop()'s wake-up
                continue
            name, p = item
            try:
                self._command(name, p)
            except Exception:
                log.exception("youtube: handling %s", name)

    def _tick(self):
        """Every 15 s while playing: the position, so a phone's progress bar can't drift."""
        now = time.monotonic()
        if self.remotes and now - self.last_tick > 15:
            self.last_tick = now
            snap = self.cast.player.snapshot()
            if snap["owner"] is self and snap["status"] == "playing":
                self.tell(self.msg_state(snap))

    def _remote_up(self, rid, name):
        if rid in self.remotes:
            return
        self.remotes[rid] = name or "phone"
        log.info("youtube: phone connected: %s", name)
        self.greet()

    def _remote_down(self, rid, explicit):
        name = self.remotes.pop(rid, None)
        if name is None:
            return
        log.info("youtube: phone disconnected%s: %s", "" if explicit else " (implicit)", name)
        pl = self.cast.player
        if not self.remotes:
            with self.lock:
                self._adv = None
        if explicit and not self.remotes and pl.owner is self and pl.active():
            pl.stop(self)

    def _command(self, name, p):
        pl = self.cast.player
        log.info("youtube: command %s", name)
        if not name.startswith("get") and name != "loungeStatus":
            with self.lock:
                self._adv = None
        if name == "loungeStatus":
            self._lounge_status(p)
        elif name == "remoteConnected":
            if p.get("id"):
                self._remote_up(p["id"], p.get("name") or p.get("clientName"))
        elif name == "remoteDisconnected":
            if p.get("id"):
                self._remote_down(p["id"], True)
        elif name in ("setPlaylist", "setVideo"):
            self._set_playlist(p)
        elif name == "updatePlaylist":
            self._update_playlist(p)
        elif name == "getNowPlaying":
            snap = pl.snapshot()
            self.tell(self.msg_now_playing(snap), self.msg_state(snap))
        elif name == "play":
            if pl.owner is self and pl.status != "idle":    # also while it is still loading: just unpause
                pl.set_paused(False, self)
            elif self.cur:
                self._play_index(self.idx, 0.0)
        elif name == "pause":
            pl.set_paused(True, self)
        elif name == "seekTo":
            t = _num(p.get("newTime"))
            if t is not None:
                pl.seek_abs(t, self)
        elif name == "stopVideo":
            pl.stop(self)
        elif name == "next":
            if self.idx + 1 < len(self.ids):
                self._play_index(self.idx + 1)
            else:
                pl.stop(self)
        elif name == "previous":
            self._play_index(self.idx - 1 if self.idx > 0 else self.idx)
        elif name == "setVolume":
            self._set_volume(p)
        elif name == "getVolume":
            self.tell(self.msg_volume())
        elif name == "getSubtitlesTrack":
            self.tell(("onSubtitlesTrackChanged", {"videoId": self.cur}))
        elif name == "setAutoplayMode":
            self.tell(("onAutoplayModeChanged", {"autoplayMode": "UNSUPPORTED"}))
        else:
            log.info("youtube: ignored %s", name)

    def _lounge_status(self, p):
        try:
            devices = json.loads(p.get("devices") or "[]")
        except ValueError:
            devices = []
        try:
            event = json.loads(p.get("connectionEventDetails") or "{}")
        except ValueError:
            event = {}
        here = {d["id"]: d.get("name") or d.get("clientName") for d in devices
                if isinstance(d, dict) and d.get("type") == "REMOTE_CONTROL" and d.get("id")}
        for rid in [r for r in self.remotes if r not in here]:
            self._remote_down(rid, event.get("deviceId") == rid and event.get("ui") == "true")
        for rid, name in here.items():
            self._remote_up(rid, name)

    def _set_playlist(self, p):
        ids = [i for i in (p.get("videoIds") or "").split(",") if VIDEO_ID.fullmatch(i)][:500]
        vid = p.get("videoId") or ""
        if not VIDEO_ID.fullmatch(vid):
            vid = ""
        if vid and vid not in ids:
            ids = [vid] if not ids else ids
        ci = p.get("currentIndex")
        if ci and ci.isdigit() and int(ci) < len(ids) and (not vid or ids[int(ci)] == vid):
            idx = int(ci)
        elif vid in ids:
            idx = ids.index(vid)
        else:
            idx = 0
        if not ids:
            self.cast.player.stop(self)
            self.ids, self.idx, self.cur = [], -1, ""
            return
        with self.lock:
            self.ids, self.list_id = ids, p.get("listId") or ""
            self.ctt, self.params = p.get("ctt") or "", p.get("params") or ""
        log.info("youtube: playlist of %d, starting at %d (fields: %s)", len(ids), idx, ",".join(sorted(p)))
        self._play_index(idx, _num(p.get("currentTime")) or 0.0)
        self.tell(self.msg_prev_next())

    def _update_playlist(self, p):
        ids = [i for i in (p.get("videoIds") or "").split(",") if VIDEO_ID.fullmatch(i)][:500]
        log.info("youtube: playlist update to %d videos (fields: %s)", len(ids), ",".join(sorted(p)))
        with self.lock:
            self.ids = ids
            if self.cur in ids:
                self.idx = ids.index(self.cur)
            else:
                self.idx = -1
            if p.get("listId"):
                self.list_id = p["listId"]
        snap = self.cast.player.snapshot()
        self.tell(self.msg_now_playing(snap), self.msg_prev_next())
        if self.idx < 0 and self.cast.player.owner is self:
            self.cast.player.stop(self)

    def _set_volume(self, p):
        level = _num(p.get("volume"))
        delta = _num(p.get("delta"))
        pl = self.cast.player
        if level is None and delta is not None:
            level = pl.volume + delta
        muted = str(p.get("muted", "")).lower()
        self.cast.set_volume(None if level is None else int(level),
                             True if muted == "true" else False if muted == "false" else None)

    # pairing ------------------------------------------------------------------------------------
    def dial_launch(self, params):
        """A DIAL launch (POST /apps/YouTube): register its pairing code with YouTube."""
        code = (params.get("pairingCode") or [""])[0]
        if not code:
            log.info("youtube: DIAL launch without a pairing code")
            return True
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", code):
            log.info("youtube: DIAL launch with a bad pairing code")
            return False
        if not self.ready.wait(8):
            log.info("youtube: DIAL launch, but the session isn't up")
            return False
        status, _ = yt_http("POST", YT_API + "/pairing/register_pairing_code", {
            "access_type": "permanent", "app": "ytcr", "pairing_code": code, "screen_id": self.screen_id,
            "screen_name": device_name(self.cast.settings_copy()),
            "device_id": self.cast.settings_get("device_id"),
            "screenId": self.screen_id, **self._proof()}, timeout=10)
        log.info("youtube: registered pairing code %s -> HTTP %s", short(code), status)
        return status == 200

    def dial_stop(self):
        if self.cast.player.owner is self:
            self.cast.player.stop(self)

    def set_code_wanted(self, on):
        self.code_wanted = bool(on)
        if not on:
            self.code = ""

    def _code_loop(self):
        """'Link with TV code': a code to type into the phone's YouTube app (Settings > Watch on TV),
        for networks where discovery doesn't work. It's good for 5 minutes, so it's renewed."""
        while not self.stop_ev.is_set():
            self.stop_ev.wait(1.0)
            if self.stop_ev.is_set():
                break
            if not (self.code_wanted and self.ready.is_set()):
                continue
            if (self.code and time.monotonic() - self.code_at < 270) or time.monotonic() < self.code_retry:
                continue
            try:
                status, body = yt_http("POST", YT_API + "/pairing/get_pairing_code?ctx=pair", {
                    "access_type": "permanent", "app": "ytcr", "lounge_token": self.token,
                    "screen_id": self.screen_id, "screen_name": device_name(self.cast.settings_copy()),
                    "device_id": self.cast.settings_get("device_id"),
                    "screenId": self.screen_id, **self._proof()}, timeout=10)
                if self.stop_ev.is_set():
                    return
                digits = re.sub(r"\D", "", body.decode("utf-8", "replace"))
                if status == 200 and len(digits) == 12:
                    self.code, self.code_at = digits, time.monotonic()
                    log.info("youtube: TV code %s", short(digits))
                else:
                    log.info("youtube: TV code request: HTTP %s", status)
                    self.code_retry = time.monotonic() + 30
            except Exception as e:
                log.info("youtube: TV code request failed: %s", e)
                self.code_retry = time.monotonic() + 30

    # other -------------------------------------------------------------------------------------
    def forget(self):
        """Forget every linked phone: a new screen id, so none of them finds this device again."""
        if self.cast.player.owner is self:
            self.cast.player.stop(self)
        self.tell(("loungeScreenDisconnected", {}))
        time.sleep(0.3)
        self.cast.settings_set(screen_id="", screen_secret="")
        self.remotes.clear()
        self.ids, self.idx, self.cur = [], -1, ""
        self.code = ""
        self.asked = True
        self._kill()

    def renamed(self):
        if self.running():
            self.asked = True
            self._kill()


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------------------------
# DLNA / UPnP MediaRenderer
# ---------------------------------------------------------------------------------------------
class UpnpError(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


# service tables: variables (name, type, evented, allowed values or (lo, hi, step)), actions
# (name -> [(argument, direction, related variable)]). The AVTransport:1 argument lists follow
# gmrender-resurrect's; they are what controllers expect to find in the SCPD.
_I = ("InstanceID", "in", "A_ARG_TYPE_InstanceID")
AVT_VARS = [
    ("TransportState", "string", False, ["STOPPED", "PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK", "NO_MEDIA_PRESENT"]),
    ("TransportStatus", "string", False, ["OK", "ERROR_OCCURRED"]),
    ("PlaybackStorageMedium", "string", False, None), ("RecordStorageMedium", "string", False, None),
    ("PossiblePlaybackStorageMedia", "string", False, None), ("PossibleRecordStorageMedia", "string", False, None),
    ("CurrentPlayMode", "string", False, ["NORMAL"]), ("TransportPlaySpeed", "string", False, ["1"]),
    ("RecordMediumWriteStatus", "string", False, None), ("CurrentRecordQualityMode", "string", False, None),
    ("PossibleRecordQualityModes", "string", False, None),
    ("NumberOfTracks", "ui4", False, (0, 4294967295, 1)), ("CurrentTrack", "ui4", False, (0, 4294967295, 1)),
    ("CurrentTrackDuration", "string", False, None), ("CurrentMediaDuration", "string", False, None),
    ("CurrentTrackMetaData", "string", False, None), ("CurrentTrackURI", "string", False, None),
    ("AVTransportURI", "string", False, None), ("AVTransportURIMetaData", "string", False, None),
    ("NextAVTransportURI", "string", False, None), ("NextAVTransportURIMetaData", "string", False, None),
    ("RelativeTimePosition", "string", False, None), ("AbsoluteTimePosition", "string", False, None),
    ("RelativeCounterPosition", "i4", False, None), ("AbsoluteCounterPosition", "ui4", False, None),
    ("CurrentTransportActions", "string", False, None), ("LastChange", "string", True, None),
    ("A_ARG_TYPE_SeekMode", "string", False, ["REL_TIME", "ABS_TIME", "TRACK_NR"]),
    ("A_ARG_TYPE_SeekTarget", "string", False, None), ("A_ARG_TYPE_InstanceID", "ui4", False, None),
]
AVT_ACTIONS = {
    "SetAVTransportURI": [_I, ("CurrentURI", "in", "AVTransportURI"), ("CurrentURIMetaData", "in", "AVTransportURIMetaData")],
    "SetNextAVTransportURI": [_I, ("NextURI", "in", "NextAVTransportURI"), ("NextURIMetaData", "in", "NextAVTransportURIMetaData")],
    "GetMediaInfo": [_I, ("NrTracks", "out", "NumberOfTracks"), ("MediaDuration", "out", "CurrentMediaDuration"),
                     ("CurrentURI", "out", "AVTransportURI"), ("CurrentURIMetaData", "out", "AVTransportURIMetaData"),
                     ("NextURI", "out", "NextAVTransportURI"), ("NextURIMetaData", "out", "NextAVTransportURIMetaData"),
                     ("PlayMedium", "out", "PlaybackStorageMedium"), ("RecordMedium", "out", "RecordStorageMedium"),
                     ("WriteStatus", "out", "RecordMediumWriteStatus")],
    "GetTransportInfo": [_I, ("CurrentTransportState", "out", "TransportState"),
                         ("CurrentTransportStatus", "out", "TransportStatus"), ("CurrentSpeed", "out", "TransportPlaySpeed")],
    "GetPositionInfo": [_I, ("Track", "out", "CurrentTrack"), ("TrackDuration", "out", "CurrentTrackDuration"),
                        ("TrackMetaData", "out", "CurrentTrackMetaData"), ("TrackURI", "out", "CurrentTrackURI"),
                        ("RelTime", "out", "RelativeTimePosition"), ("AbsTime", "out", "AbsoluteTimePosition"),
                        ("RelCount", "out", "RelativeCounterPosition"), ("AbsCount", "out", "AbsoluteCounterPosition")],
    "GetDeviceCapabilities": [_I, ("PlayMedia", "out", "PossiblePlaybackStorageMedia"),
                              ("RecMedia", "out", "PossibleRecordStorageMedia"),
                              ("RecQualityModes", "out", "PossibleRecordQualityModes")],
    "GetTransportSettings": [_I, ("PlayMode", "out", "CurrentPlayMode"), ("RecQualityMode", "out", "CurrentRecordQualityMode")],
    "GetCurrentTransportActions": [_I, ("Actions", "out", "CurrentTransportActions")],
    "Stop": [_I], "Pause": [_I], "Next": [_I], "Previous": [_I],
    "Play": [_I, ("Speed", "in", "TransportPlaySpeed")],
    "Seek": [_I, ("Unit", "in", "A_ARG_TYPE_SeekMode"), ("Target", "in", "A_ARG_TYPE_SeekTarget")],
}
RCS_VARS = [
    ("LastChange", "string", True, None), ("PresetNameList", "string", False, None),
    ("Mute", "boolean", False, None), ("Volume", "ui2", False, (0, 100, 1)),
    ("A_ARG_TYPE_Channel", "string", False, ["Master"]), ("A_ARG_TYPE_InstanceID", "ui4", False, None),
    ("A_ARG_TYPE_PresetName", "string", False, ["FactoryDefaults"]),
]
_C = ("Channel", "in", "A_ARG_TYPE_Channel")
RCS_ACTIONS = {
    "ListPresets": [_I, ("CurrentPresetNameList", "out", "PresetNameList")],
    "SelectPreset": [_I, ("PresetName", "in", "A_ARG_TYPE_PresetName")],
    "GetMute": [_I, _C, ("CurrentMute", "out", "Mute")],
    "SetMute": [_I, _C, ("DesiredMute", "in", "Mute")],
    "GetVolume": [_I, _C, ("CurrentVolume", "out", "Volume")],
    "SetVolume": [_I, _C, ("DesiredVolume", "in", "Volume")],
}
CM_VARS = [
    ("SourceProtocolInfo", "string", True, None), ("SinkProtocolInfo", "string", True, None),
    ("CurrentConnectionIDs", "string", True, None),
    ("A_ARG_TYPE_ConnectionStatus", "string", False, ["OK", "ContentFormatMismatch", "InsufficientBandwidth",
                                                      "UnreliableChannel", "Unknown"]),
    ("A_ARG_TYPE_ConnectionManager", "string", False, None),
    ("A_ARG_TYPE_Direction", "string", False, ["Input", "Output"]),
    ("A_ARG_TYPE_ProtocolInfo", "string", False, None),
    ("A_ARG_TYPE_ConnectionID", "i4", False, None), ("A_ARG_TYPE_AVTransportID", "i4", False, None),
    ("A_ARG_TYPE_RcsID", "i4", False, None),
]
CM_ACTIONS = {
    "GetProtocolInfo": [("Source", "out", "SourceProtocolInfo"), ("Sink", "out", "SinkProtocolInfo")],
    "GetCurrentConnectionIDs": [("ConnectionIDs", "out", "CurrentConnectionIDs")],
    "GetCurrentConnectionInfo": [("ConnectionID", "in", "A_ARG_TYPE_ConnectionID"),
                                 ("RcsID", "out", "A_ARG_TYPE_RcsID"), ("AVTransportID", "out", "A_ARG_TYPE_AVTransportID"),
                                 ("ProtocolInfo", "out", "A_ARG_TYPE_ProtocolInfo"),
                                 ("PeerConnectionManager", "out", "A_ARG_TYPE_ConnectionManager"),
                                 ("PeerConnectionID", "out", "A_ARG_TYPE_ConnectionID"),
                                 ("Direction", "out", "A_ARG_TYPE_Direction"), ("Status", "out", "A_ARG_TYPE_ConnectionStatus")],
}
SINK_TYPES = ["video/mp4", "video/x-matroska", "video/webm", "video/mpeg", "video/quicktime", "video/x-msvideo",
              "video/x-flv", "video/3gpp", "video/mp2t", "application/vnd.apple.mpegurl", "application/x-mpegURL",
              "audio/mpeg", "audio/mp4", "audio/aac", "audio/flac", "audio/x-flac", "audio/ogg", "audio/x-wav",
              "audio/wav", "audio/L16", "image/jpeg", "image/png", "image/gif", "image/webp"]
SINK_INFO = ",".join(f"http-get:*:{t}:*" for t in SINK_TYPES)
SERVICES = {   # key -> (type, id, scpd path, control path, event path, vars, actions)
    "avt": (AVT_TYPE, "urn:upnp-org:serviceId:AVTransport", "/dlna/avt.xml", "/dlna/ctl/avt", "/dlna/evt/avt",
            AVT_VARS, AVT_ACTIONS),
    "rcs": (RCS_TYPE, "urn:upnp-org:serviceId:RenderingControl", "/dlna/rcs.xml", "/dlna/ctl/rcs", "/dlna/evt/rcs",
            RCS_VARS, RCS_ACTIONS),
    "cm": (CM_TYPE, "urn:upnp-org:serviceId:ConnectionManager", "/dlna/cm.xml", "/dlna/ctl/cm", "/dlna/evt/cm",
           CM_VARS, CM_ACTIONS),
}


def scpd_xml(key):
    _, _, _, _, _, variables, actions = SERVICES[key]
    out = ['<?xml version="1.0"?>\n<scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major>'
           '<minor>0</minor></specVersion><actionList>']
    for name, args in actions.items():
        out.append(f"<action><name>{name}</name>")
        if args:
            out.append("<argumentList>")
            for arg, direction, var in args:
                out.append(f"<argument><name>{arg}</name><direction>{direction}</direction>"
                           f"<relatedStateVariable>{var}</relatedStateVariable></argument>")
            out.append("</argumentList>")
        out.append("</action>")
    out.append("</actionList><serviceStateTable>")
    for name, typ, evented, allowed in variables:
        out.append(f'<stateVariable sendEvents="{"yes" if evented else "no"}"><name>{name}</name>'
                   f"<dataType>{typ}</dataType>")
        if isinstance(allowed, list):
            out.append("<allowedValueList>" + "".join(f"<allowedValue>{v}</allowedValue>" for v in allowed)
                       + "</allowedValueList>")
        elif isinstance(allowed, tuple):
            out.append(f"<allowedValueRange><minimum>{allowed[0]}</minimum><maximum>{allowed[1]}</maximum>"
                       f"<step>{allowed[2]}</step></allowedValueRange>")
        out.append("</stateVariable>")
    out.append("</serviceStateTable></scpd>")
    return "".join(out)


def soap_envelope(inner):
    return ('<?xml version="1.0"?>\n<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>' + inner + "</s:Body></s:Envelope>")


def soap_fault(code, text):
    return soap_envelope("<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring><detail>"
                         '<UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
                         f"<errorCode>{code}</errorCode><errorDescription>{xesc(text)}</errorDescription>"
                         "</UPnPError></detail></s:Fault>")


STATE_ACTIONS = frozenset(("SetAVTransportURI", "SetNextAVTransportURI", "Play", "Pause", "Stop", "Seek",
                           "Next", "Previous", "SetVolume", "SetMute", "SelectPreset"))


class DlnaRenderer:
    """The MediaRenderer. State is what the last controller set; playing goes through Player."""
    name = "DLNA"

    def __init__(self, cast):
        self.cast = cast
        self.lock = threading.RLock()
        self.uri = self.meta = self.next_uri = self.next_meta = ""
        self.title, self.kind, self.hint_dur = "", "video", None
        self.state = "NO_MEDIA_PRESENT"
        self.status = "OK"
        self.pending_seek = None
        self.subs = {}                      # sid -> {"svc", "urls", "expires", "seq"}
        self.sent = {"avt": {}, "rcs": {}}
        self.cond = threading.Condition()
        self.dirty = set()
        self.initial = []                   # (sid, not before) of subscribers owed their first event
        self.subs_lock = threading.Lock()   # subs is changed by HTTP handlers and the event thread
        self._ev = threading.Event()        # one per start(): an old event thread can't outlive its stop
        self.thread = None
        self.controllers = {}               # ip -> last seen, for the UI

    def start(self):
        if self.thread:
            return
        ev = self._ev = threading.Event()
        self.thread = threading.Thread(target=self._events, args=(ev,), name="cast-dlna-events", daemon=True)
        self.thread.start()

    def stop(self):
        if self.cast.player.owner is self:
            self.cast.player.stop(self)
        self._ev.set()
        with self.cond:
            self.cond.notify_all()
        self.thread = None
        with self.subs_lock:
            self.subs.clear()

    def running(self):
        return self.thread is not None

    def status_line(self):
        if not self.running():
            return "off"
        pl = self.cast.player
        if pl.owner is self and pl.active():
            return self.state.lower().replace("_playback", "")
        return "ready" + (f", {len(self.controllers)} seen" if self.controllers else "")

    # description ---------------------------------------------------------------------------------
    def description(self):
        s = self.cast.settings_copy()
        svc = "".join(
            f"<service><serviceType>{t}</serviceType><serviceId>{i}</serviceId><SCPDURL>{sc}</SCPDURL>"
            f"<controlURL>{ct}</controlURL><eventSubURL>{ev}</eventSubURL></service>"
            for t, i, sc, ct, ev, _, _ in SERVICES.values())
        return ('<?xml version="1.0"?>\n<root xmlns="urn:schemas-upnp-org:device-1-0" '
                'xmlns:dlna="urn:schemas-dlna-org:device-1-0"><specVersion><major>1</major><minor>0</minor>'
                "</specVersion><device><dlna:X_DLNADOC>DMR-1.50</dlna:X_DLNADOC>"
                f"<deviceType>{MR_TYPE}</deviceType><friendlyName>{xesc(device_name(s))}</friendlyName>"
                f"<manufacturer>{PRODUCT}</manufacturer><modelName>Cast</modelName><modelNumber>{KIT_VERSION}</modelNumber>"
                f"<UDN>uuid:{s['dlna_uuid']}</UDN><serviceList>{svc}</serviceList></device></root>")

    # SOAP ----------------------------------------------------------------------------------------
    def soap(self, key, body, client_ip):
        """(HTTP status, XML) for a control request."""
        self.controllers[client_ip] = time.time()
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return 400, soap_fault(401, "Invalid Action")
        sbody = next((e for e in root if e.tag.rsplit("}", 1)[-1] == "Body"), None)
        if sbody is None or not len(sbody):
            return 400, soap_fault(401, "Invalid Action")
        act = sbody[0]
        action = act.tag.rsplit("}", 1)[-1]
        args = {c.tag.rsplit("}", 1)[-1]: (c.text or "") for c in act}
        svc_type = SERVICES[key][0]
        try:
            if action not in SERVICES[key][6]:
                raise UpnpError(401, "Invalid Action")
            # Controllers poll GetPositionInfo / GetTransportInfo every second: only what changes
            # something is logged (errors below always are)
            if action in STATE_ACTIONS:
                log.info("dlna: %s.%s", key, action)
            out = getattr(self, "_" + key)(action, args)
        except UpnpError as e:
            log.info("dlna: %s refused: %s %s", action, e.code, e.text)
            return 500, soap_fault(e.code, e.text)
        except Exception:
            log.exception("dlna: %s failed", action)
            return 500, soap_fault(501, "Action Failed")
        inner = "".join(f"<{k}>{xesc(v)}</{k}>" for k, v in (out or {}).items())
        return 200, soap_envelope(f'<u:{action}Response xmlns:u="{svc_type}">{inner}</u:{action}Response>')

    @staticmethod
    def _need_instance(a):
        if a.get("InstanceID", "0").strip() not in ("0", ""):
            raise UpnpError(718, "Invalid InstanceID")

    # AVTransport ---------------------------------------------------------------------------------
    def _owned(self):
        pl = self.cast.player
        return pl.owner is self and pl.active()

    def _actions(self):
        if not self.uri:
            return "Play"
        if self.state in ("PLAYING", "TRANSITIONING"):
            return "Pause,Stop,Seek,Next" if self.next_uri else "Pause,Stop,Seek"
        if self.state == "PAUSED_PLAYBACK":
            return "Play,Stop,Seek"
        return "Play,Seek,Next" if self.next_uri else "Play,Seek"

    def _avt(self, action, a):
        self._need_instance(a)
        pl = self.cast.player
        if action == "SetAVTransportURI":
            return self._set_uri(a.get("CurrentURI", "").strip(), a.get("CurrentURIMetaData", ""))
        if action == "SetNextAVTransportURI":
            uri = a.get("NextURI", "").strip()
            if uri and not media_url_ok(uri):
                raise UpnpError(402, "Invalid Args: only http and https addresses are accepted")
            self.next_uri, self.next_meta = uri, a.get("NextURIMetaData", "")
            self._changed("avt")
            return {}
        if action == "Play":
            self._play()
            return {}
        if action == "Pause":
            if self._owned() and pl.status in ("playing", "loading", "paused"):
                pl.set_paused(True, self)
                return {}
            raise UpnpError(701, "Transition not available")
        if action == "Stop":
            if pl.owner is self:
                pl.stop(self)
            self.pending_seek = None
            return {}
        if action == "Seek":
            unit = a.get("Unit", "")
            if unit not in ("REL_TIME", "ABS_TIME"):
                raise UpnpError(710, "Seek mode not supported")
            t = parse_time(a.get("Target", ""))
            if t is None or t < 0:
                raise UpnpError(711, "Illegal seek target")
            if self._owned():
                pl.seek_abs(t, self)
            elif self.uri:
                self.pending_seek = t
            else:
                raise UpnpError(701, "Transition not available")
            return {}
        if action == "Next":
            if not self.next_uri:
                raise UpnpError(701, "Transition not available")
            self._promote_next()
            return {}
        if action == "Previous":
            raise UpnpError(701, "Transition not available")
        snap = pl.snapshot()
        mine = snap["owner"] is self and snap["status"] != "idle"
        if action == "GetTransportInfo":
            return {"CurrentTransportState": self.state, "CurrentTransportStatus": self.status,
                    "CurrentSpeed": "1"}
        if action == "GetPositionInfo":
            dur = snap["dur"] if mine and snap["dur"] else (self.hint_dur or 0)
            t = fmt_time(snap["pos"]) if mine else "0:00:00"
            return {"Track": "1" if self.uri else "0", "TrackDuration": fmt_time(dur), "TrackMetaData": self.meta,
                    "TrackURI": self.uri, "RelTime": t, "AbsTime": t, "RelCount": "2147483647",
                    "AbsCount": "2147483647"}
        if action == "GetMediaInfo":
            dur = snap["dur"] if mine and snap["dur"] else (self.hint_dur or 0)
            return {"NrTracks": "1" if self.uri else "0", "MediaDuration": fmt_time(dur), "CurrentURI": self.uri,
                    "CurrentURIMetaData": self.meta, "NextURI": self.next_uri, "NextURIMetaData": self.next_meta,
                    "PlayMedium": "NETWORK", "RecordMedium": "NOT_IMPLEMENTED", "WriteStatus": "NOT_IMPLEMENTED"}
        if action == "GetDeviceCapabilities":
            return {"PlayMedia": "NETWORK", "RecMedia": "NOT_IMPLEMENTED", "RecQualityModes": "NOT_IMPLEMENTED"}
        if action == "GetTransportSettings":
            return {"PlayMode": "NORMAL", "RecQualityMode": "NOT_IMPLEMENTED"}
        if action == "GetCurrentTransportActions":
            return {"Actions": self._actions()}
        raise UpnpError(401, "Invalid Action")

    def _set_uri(self, uri, meta):
        if uri and not media_url_ok(uri):
            # nothing but http(s) ever reaches mpv: no file://, edl://, av://, lavfi://...
            log.info("dlna: refused a non-http address (%s...)", uri[:12].split(":")[0])
            raise UpnpError(402, "Invalid Args: only http and https addresses are accepted")
        pl = self.cast.player
        if pl.owner is self:
            pl.stop(self)
        with self.lock:
            self.uri, self.meta = uri, meta
            self.next_uri = self.next_meta = ""
            info = parse_didl(meta)
            self.kind = media_kind(info, uri) if uri else "video"
            self.title = info["title"] or (os.path.basename(urllib.parse.urlsplit(uri).path) if uri else "")
            self.hint_dur = info["duration"]
            self.pending_seek = None
            self.status = "OK"
            self.state = "STOPPED" if uri else "NO_MEDIA_PRESENT"
        log.info("dlna: media set (%s, %s)", self.kind, self.title[:40])
        self._changed("avt")
        return {}

    def _play(self):
        pl = self.cast.player
        if not self.uri:
            raise UpnpError(701, "Transition not available")
        if pl.owner is self and pl.status != "idle":
            if pl.paused:                 # also a Pause then Play while it is still buffering
                pl.set_paused(False, self)
            return
        self._start(self.pending_seek or 0.0)
        self.pending_seek = None

    def _start(self, start):
        with self.lock:
            self.status = "OK"
            self.state = "TRANSITIONING"
            req = {"kind": self.kind, "source": "dlna", "uri": self.uri, "title": self.title, "start": start}
        self._changed("avt")
        self.cast.player.play(self, req)

    def _promote_next(self):
        with self.lock:
            self.uri, self.meta = self.next_uri, self.next_meta
            self.next_uri = self.next_meta = ""
            info = parse_didl(self.meta)
            self.kind = media_kind(info, self.uri)
            self.title = info["title"] or os.path.basename(urllib.parse.urlsplit(self.uri).path)
            self.hint_dur = info["duration"]
        self._start(0.0)

    # RenderingControl ------------------------------------------------------------------------------
    def _rcs(self, action, a):
        self._need_instance(a)
        pl = self.cast.player
        if action in ("GetMute", "SetMute", "GetVolume", "SetVolume") and a.get("Channel", "Master") != "Master":
            raise UpnpError(402, "Invalid Args: only the Master channel")
        if action == "ListPresets":
            return {"CurrentPresetNameList": "FactoryDefaults"}
        if action == "SelectPreset":
            return {}
        if action == "GetMute":
            return {"CurrentMute": "1" if pl.muted else "0"}
        if action == "GetVolume":
            return {"CurrentVolume": str(pl.volume)}
        if action == "SetMute":
            self.cast.set_volume(None, a.get("DesiredMute", "").strip().lower() in ("1", "true", "yes"))
            return {}
        if action == "SetVolume":
            try:
                v = int(a.get("DesiredVolume", ""))
            except ValueError:
                raise UpnpError(402, "Invalid Args")
            if not 0 <= v <= 100:
                raise UpnpError(601, "Argument value out of range")
            self.cast.set_volume(v, None)
            return {}
        raise UpnpError(401, "Invalid Action")

    # ConnectionManager -----------------------------------------------------------------------------
    def _cm(self, action, a):
        if action == "GetProtocolInfo":
            return {"Source": "", "Sink": SINK_INFO}
        if action == "GetCurrentConnectionIDs":
            return {"ConnectionIDs": "0"}
        if a.get("ConnectionID", "0").strip() != "0":
            raise UpnpError(706, "Invalid connection reference")
        return {"RcsID": "0", "AVTransportID": "0", "ProtocolInfo": "", "PeerConnectionManager": "",
                "PeerConnectionID": "-1", "Direction": "Input", "Status": "OK"}

    # what the player says ---------------------------------------------------------------------------
    def on_player_event(self, kind, snap):
        if kind == "volume":
            self._changed("rcs")
            return
        if snap["owner"] is not self:
            return
        promote = False
        with self.lock:
            st = snap["status"]
            if kind == "ended":
                if self.next_uri:
                    promote = True
                else:
                    self.state = "STOPPED"
            elif kind == "error":
                self.state, self.status = "STOPPED", "ERROR_OCCURRED"
            elif kind == "stopped":
                self.state = "STOPPED" if self.uri else "NO_MEDIA_PRESENT"
            elif st == "loading":
                self.state = "TRANSITIONING"
            elif st == "playing":
                self.state = "PLAYING"
            elif st == "paused":
                self.state = "PAUSED_PLAYBACK"
        if promote:
            self._promote_next()
        self._changed("avt")

    def on_replaced(self):
        log.info("dlna: replaced by another sender")
        with self.lock:
            self.state = "STOPPED" if self.uri else "NO_MEDIA_PRESENT"
        self._changed("avt")

    # GENA eventing ----------------------------------------------------------------------------------
    def _vars(self, svc):
        pl = self.cast.player
        if svc == "rcs":
            return {"Volume": str(pl.volume), "Mute": "1" if pl.muted else "0"}
        snap = pl.snapshot()
        mine = snap["owner"] is self and snap["status"] != "idle"
        dur = fmt_time(snap["dur"] if mine and snap["dur"] else (self.hint_dur or 0))
        return {"TransportState": self.state, "TransportStatus": self.status,
                "PlaybackStorageMedium": "NETWORK", "RecordStorageMedium": "NOT_IMPLEMENTED",
                "PossiblePlaybackStorageMedia": "NETWORK", "PossibleRecordStorageMedia": "NOT_IMPLEMENTED",
                "CurrentPlayMode": "NORMAL", "TransportPlaySpeed": "1", "RecordMediumWriteStatus": "NOT_IMPLEMENTED",
                "CurrentRecordQualityMode": "NOT_IMPLEMENTED", "PossibleRecordQualityModes": "NOT_IMPLEMENTED",
                "NumberOfTracks": "1" if self.uri else "0", "CurrentTrack": "1" if self.uri else "0",
                "CurrentTrackDuration": dur, "CurrentMediaDuration": dur, "CurrentTrackMetaData": self.meta,
                "CurrentTrackURI": self.uri, "AVTransportURI": self.uri, "AVTransportURIMetaData": self.meta,
                "NextAVTransportURI": self.next_uri, "NextAVTransportURIMetaData": self.next_meta,
                "CurrentTransportActions": self._actions()}

    @staticmethod
    def _last_change(svc, changed):
        if svc == "rcs":
            ns = "urn:schemas-upnp-org:metadata-1-0/RCS/"
            inner = "".join(f'<{k} channel="Master" val="{xesc(v)}"/>' for k, v in changed.items())
        else:
            ns = "urn:schemas-upnp-org:metadata-1-0/AVT/"
            inner = "".join(f'<{k} val="{xesc(v)}"/>' for k, v in changed.items())
        return f'<Event xmlns="{ns}"><InstanceID val="0">{inner}</InstanceID></Event>'

    @staticmethod
    def _propertyset(last_change):
        return ('<?xml version="1.0"?>\n<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0"><e:property>'
                f"<LastChange>{xesc(last_change)}</LastChange></e:property></e:propertyset>")

    def _changed(self, svc):
        with self.cond:
            self.dirty.add(svc)
            self.cond.notify_all()

    def subscribe(self, svc, callback, timeout, sid, client_ip):
        """(status, headers) for SUBSCRIBE. Callbacks must point back at the controller itself."""
        secs = 1800
        m = re.fullmatch(r"\s*Second-(\d+)\s*", timeout or "")
        if m:
            secs = max(30, min(int(m.group(1)), 3600))
        if sid:
            with self.subs_lock:
                sub = self.subs.get(sid)
                if sub is None or sub["svc"] != svc:
                    return 412, {}
                sub["expires"] = time.time() + secs
            return 200, {"SID": sid, "TIMEOUT": f"Second-{secs}"}
        urls = re.findall(r"<([^>]+)>", callback or "")
        ok = []
        for u in urls:
            if not u.startswith("http://") or not u.isascii():   # http.client can't send anything else
                continue
            try:
                p = urllib.parse.urlsplit(u)
                p.port
            except ValueError:
                continue
            if p.hostname == client_ip:
                ok.append(u)
        if not ok:
            return 412, {}
        sid = "uuid:" + str(uuid.uuid4())
        with self.subs_lock:
            if len(self.subs) >= 24:
                oldest = min(self.subs, key=lambda k: self.subs[k]["expires"])
                del self.subs[oldest]
            self.subs[sid] = {"svc": svc, "urls": ok, "expires": time.time() + secs, "seq": 0, "init": True}
        log.info("dlna: %s subscribed to %s", client_ip, svc)
        with self.cond:     # the event thread sends it (the subscription is "init" = pending until then: change events skip it, and the first event is built from the state as it is then)
            self.initial.append((sid, time.monotonic() + 0.2))     # (after the SUBSCRIBE answer)
            self.cond.notify_all()
        return 200, {"SID": sid, "TIMEOUT": f"Second-{secs}"}

    def unsubscribe(self, sid):
        with self.subs_lock:
            return 200 if self.subs.pop(sid, None) else 412

    def _notify(self, sid, sub, variables):
        if sub["svc"] == "cm":
            props = {"SourceProtocolInfo": "", "SinkProtocolInfo": SINK_INFO, "CurrentConnectionIDs": "0"}
            body = ('<?xml version="1.0"?>\n<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'
                    + "".join(f"<e:property><{k}>{xesc(v)}</{k}></e:property>" for k, v in props.items())
                    + "</e:propertyset>").encode()
        else:
            body = self._propertyset(self._last_change(sub["svc"], variables)).encode()
        with self.subs_lock:
            seq, sub["seq"] = sub["seq"], sub["seq"] + 1
        for url in sub["urls"]:
            try:
                p = urllib.parse.urlsplit(url)
                conn = http.client.HTTPConnection(p.hostname, p.port or 80, timeout=4)
                conn.request("NOTIFY", (p.path or "/") + (f"?{p.query}" if p.query else ""), body, {
                    "HOST": f"{p.hostname}:{p.port or 80}", "CONTENT-TYPE": 'text/xml; charset="utf-8"',
                    "NT": "upnp:event", "NTS": "upnp:propchange", "SID": sid, "SEQ": str(seq)})
                conn.getresponse().read()
                conn.close()
                sub["fails"] = 0
                return True
            except (OSError, ValueError, http.client.HTTPException):    # ValueError: a bad address
                continue
        sub["fails"] = sub.get("fails", 0) + 1
        if sub["fails"] >= 3:
            with self.subs_lock:
                self.subs.pop(sid, None)
            log.info("dlna: dropped an unreachable subscriber")
        return False

    def _events(self, ev):
        while not ev.is_set():
            try:
                self._events_once(ev)
            except Exception:
                log.exception("dlna: eventing")
                ev.wait(1.0)

    def _events_once(self, ev):
        with self.cond:
            self.cond.wait_for(lambda: self.dirty or self.initial or ev.is_set(), 5.0)
            if ev.is_set():
                return
            inits, self.initial = self.initial, []
        for sid, not_before in inits:        # first events first: SEQ 0 is always the first one sent
            time.sleep(max(0.0, not_before - time.monotonic()))
            with self.subs_lock:
                sub = self.subs.get(sid)
            if sub:
                try:
                    self._notify(sid, sub, self._vars(sub["svc"]) if sub["svc"] in self.sent else {})
                finally:
                    sub["init"] = False      # change events may go to it from now on
        now = time.time()
        with self.subs_lock:
            for sid in [k for k, s in self.subs.items() if s["expires"] < now]:
                self.subs.pop(sid, None)
        if not self.dirty:
            return
        time.sleep(0.15)                 # a burst of changes goes out as one event
        with self.cond:
            svcs, self.dirty = set(self.dirty), set()
        for svc in svcs:
            if svc not in self.sent:
                continue
            cur = self._vars(svc)
            changed = {k: v for k, v in cur.items() if self.sent[svc].get(k) != v}
            self.sent[svc] = cur
            if not changed:
                continue
            with self.subs_lock:
                targets = [(sid, sub) for sid, sub in self.subs.items()
                           if sub["svc"] == svc and not sub.get("init")]
            for sid, sub in targets:
                try:
                    self._notify(sid, sub, changed)
                except Exception:
                    log.exception("dlna: notifying a subscriber")


# ---------------------------------------------------------------------------------------------
# SSDP: being found
# ---------------------------------------------------------------------------------------------
def http_date():
    return time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())


class Ssdp:
    """Answers M-SEARCH and announces itself, on every usable interface (not lo, not VPNs). The
    LOCATION always carries the address of the interface the request arrived on: this device has
    several (wlan0, usb0...) and the Wi-Fi Roamer changes networks, so it is looked up each time."""

    def __init__(self, cast):
        self.cast = cast
        self.sock = None
        self.stop_ev = threading.Event()
        self.joined = {}                    # ipv4 -> interface name
        self.advertised = []
        self.threads = []
        self.boot_id = int(time.time())
        self.seen = {}                      # (peer, search target) -> when it was last logged

    def ads(self):
        """[(NT/ST, USN, path)] for what is switched on."""
        s = self.cast.settings_copy()
        out = []
        if s["youtube"]:
            u = s["dial_uuid"]
            out += [("upnp:rootdevice", f"uuid:{u}::upnp:rootdevice", "/dial/dd.xml"),
                    (f"uuid:{u}", f"uuid:{u}", "/dial/dd.xml"),
                    (DIAL_ST, f"uuid:{u}::{DIAL_ST}", "/dial/dd.xml")]
        if s["dlna"]:
            u = s["dlna_uuid"]
            p = "/dlna/description.xml"
            out += [("upnp:rootdevice", f"uuid:{u}::upnp:rootdevice", p), (f"uuid:{u}", f"uuid:{u}", p),
                    (MR_TYPE, f"uuid:{u}::{MR_TYPE}", p), (AVT_TYPE, f"uuid:{u}::{AVT_TYPE}", p),
                    (RCS_TYPE, f"uuid:{u}::{RCS_TYPE}", p), (CM_TYPE, f"uuid:{u}::{CM_TYPE}", p)]
        return out

    def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass
        s.bind(("", SSDP_PORT))
        s.setsockopt(socket.IPPROTO_IP, IP_PKTINFO, 1)
        self.sock = s
        self.stop_ev.clear()
        self._join()
        self.advertised = self.ads()
        self.threads = [threading.Thread(target=self._recv, name="cast-ssdp", daemon=True),
                        threading.Thread(target=self._announcer, name="cast-ssdp-notify", daemon=True)]
        for t in self.threads:
            t.start()

    def _join(self):
        """Join the multicast group on every usable interface; leave the ones that went away."""
        now = dict((ip, name) for name, ip in interfaces(multicast=True))
        for ip, name in now.items():
            if ip not in self.joined:
                mreq = socket.inet_aton(SSDP_GROUP) + socket.inet_aton(ip)
                try:
                    self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                    self.joined[ip] = name
                    log.info("ssdp: listening on %s (%s)", name, ip)
                except OSError as e:
                    if e.errno != 98:           # EADDRINUSE: already a member
                        log.info("ssdp: cannot join on %s: %s", name, e)
        for ip in [i for i in self.joined if i not in now]:
            try:
                self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP,
                                     socket.inet_aton(SSDP_GROUP) + socket.inet_aton(ip))
            except OSError:
                pass
            log.info("ssdp: %s is gone", self.joined.pop(ip))
        return now

    def _recv(self):
        while not self.stop_ev.is_set():
            try:
                ready, _, _ = select.select([self.sock], [], [], 1.0)
                if not ready:
                    continue
                data, anc, _, addr = self.sock.recvmsg(2048, 256)
            except (OSError, ValueError):
                if self.stop_ev.is_set():
                    return
                time.sleep(0.2)
                continue
            try:
                self._packet(data, anc, addr)
            except Exception:
                log.exception("ssdp packet")

    def _packet(self, data, anc, addr):
        text = data.decode("utf-8", "replace")
        if not text.startswith("M-SEARCH"):
            return
        head = {}
        for line in text.split("\r\n")[1:]:
            k, _, v = line.partition(":")
            if _:
                head[k.strip().lower()] = v.strip()
        if head.get("man", "").strip('"').lower() != "ssdp:discover":
            return
        st = head.get("st", "")
        ifindex, local = 0, ""
        for level, typ, cdata in anc:
            if level == socket.IPPROTO_IP and typ == IP_PKTINFO and len(cdata) >= 12:
                ifindex, spec, _dst = struct.unpack("I4s4s", cdata[:12])
                local = socket.inet_ntoa(spec)
        try:
            ifname = socket.if_indextoname(ifindex) if ifindex else ""
        except OSError:
            ifname = ""
        if ifname.startswith(SKIP_PREFIXES) and ifname != "lo":
            return                                   # a VPN or a virtual interface
        if not local or local == "0.0.0.0":
            try:
                probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                probe.connect((addr[0], addr[1] or 9))
                local = probe.getsockname()[0]
                probe.close()
            except OSError:
                return
        hits = [ad for ad in self.ads() if st == "ssdp:all" or st == ad[0]]
        if not hits:
            return
        try:
            mx = max(1, min(int(head.get("mx", "1")), 5))
        except ValueError:
            mx = 1
        now = time.monotonic()
        if now - self.seen.get((addr[0], st), -99) > 60:      # controllers search again and again
            if len(self.seen) > 200:
                self.seen.clear()
            self.seen[(addr[0], st)] = now
            log.info("ssdp: M-SEARCH %s from %s on %s", st[:60], addr[0], ifname or "?")
        for ad in hits:
            delay = random.uniform(0, min(mx, 3) * 0.25)
            threading.Timer(delay, self._reply, args=(addr, local, ad, st)).start()

    def _reply(self, addr, local, ad, st):
        nt, usn, path = ad
        msg = ("HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\nDATE: " + http_date() + "\r\nEXT:\r\n"
               f"LOCATION: http://{local}:{self.cast.http_port}{path}\r\n"
               f"SERVER: Linux UPnP/1.1 {PRODUCT}/{KIT_VERSION}\r\nST: {nt}\r\nUSN: {usn}\r\n"
               f"BOOTID.UPNP.ORG: {self.boot_id}\r\nCONFIGID.UPNP.ORG: 1\r\n\r\n")
        sock = self.sock                 # a timer can fire after stop()
        if sock is None:
            return
        try:
            sock.sendto(msg.encode(), addr)
        except OSError:
            pass

    def _announce(self, nts, ads, ifaces):
        for _, ip in ifaces:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                s.bind((ip, 0))
            except OSError:
                continue
            for nt, usn, path in ads:
                msg = (f"NOTIFY * HTTP/1.1\r\nHOST: {SSDP_GROUP}:{SSDP_PORT}\r\nNT: {nt}\r\nNTS: {nts}\r\nUSN: {usn}\r\n")
                if nts == "ssdp:alive":
                    msg += (f"CACHE-CONTROL: max-age=1800\r\nLOCATION: http://{ip}:{self.cast.http_port}{path}\r\n"
                            f"SERVER: Linux UPnP/1.1 {PRODUCT}/{KIT_VERSION}\r\nBOOTID.UPNP.ORG: {self.boot_id}\r\n"
                            "CONFIGID.UPNP.ORG: 1\r\n")
                msg += "\r\n"
                try:
                    s.sendto(msg.encode(), (SSDP_GROUP, SSDP_PORT))
                except OSError:
                    pass
            s.close()

    def _announcer(self):
        """alive at the start (twice, as UDP is lossy), then every 15 minutes, and whenever a
        network appears."""
        ifaces = [(n, ip) for ip, n in self.joined.items()]
        self._announce("ssdp:alive", self.advertised, ifaces)
        if self.stop_ev.wait(1.0):
            return
        self._announce("ssdp:alive", self.advertised, ifaces)
        last = time.monotonic()
        known = set(self.joined)
        while not self.stop_ev.wait(5.0):
            self._join()
            now = set(self.joined)
            new = now - known
            known = now
            if new:
                self._announce("ssdp:alive", self.advertised, [(self.joined[ip], ip) for ip in new])
            if time.monotonic() - last > 900:
                last = time.monotonic()
                self._announce("ssdp:alive", self.advertised, [(n, ip) for ip, n in self.joined.items()])

    def refresh(self):
        """What is switched on changed (YouTube / DLNA toggled): byebye for what went, alive for the rest."""
        if self.sock is None:
            return
        new = self.ads()
        gone = [a for a in self.advertised if a not in new]
        ifaces = [(n, ip) for ip, n in self.joined.items()]
        self._announce("ssdp:byebye", gone, ifaces)
        self.advertised = new
        self._announce("ssdp:alive", new, ifaces)

    def stop(self):
        if self.sock is None:
            return
        self.stop_ev.set()
        self._announce("ssdp:byebye", self.advertised, [(n, ip) for ip, n in self.joined.items()])
        try:
            self.sock.close()
        except OSError:
            pass
        self.sock = None
        self.joined.clear()


# ---------------------------------------------------------------------------------------------
# HTTP: DIAL and DLNA on one port
# ---------------------------------------------------------------------------------------------
DIAL_NS = "urn:dial-multiscreen-org:schemas:dial"
SCPD_PATHS = {v[2]: k for k, v in SERVICES.items()}
CTL_PATHS = {v[3]: k for k, v in SERVICES.items()}
EVT_PATHS = {v[4]: k for k, v in SERVICES.items()}


class CastHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"{PRODUCT}/{KIT_VERSION} UPnP/1.1"
    cast = None
    timeout = 30

    def log_message(self, fmt, *args):
        pass

    def _reply(self, status, body=b"", ctype="text/xml; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("EXT", "")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_body(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = b""
            while True:
                size = int((self.rfile.readline(64) or b"0").split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline(64)
                    return out
                out += self.rfile.read(size)
                self.rfile.readline(4)
                if len(out) > (1 << 20):
                    raise ValueError("body too large")
        n = int(self.headers.get("Content-Length") or 0)
        if n > (1 << 20):
            raise ValueError("body too large")
        return self.rfile.read(n) if n else b""

    def _local(self):
        return self.connection.getsockname()[0]

    def _safe(self):
        """Requests that change something: only from a program that addressed us by IP (not a web
        page, which carries an Origin, or a rebound hostname)."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        origin = self.headers.get("Origin")
        if origin and not origin.startswith("package:") and not self._youtube_origin(origin):
            self._reply(403)
            return False
        if not is_ip_literal(host):
            self._reply(403)
            return False
        return True

    def _youtube_origin(self, origin):
        """YouTube's own web origins, which the DIAL registry allows for the YouTube app (some
        YouTube clients send them, as native ones send package:...). Only on /apps/YouTube."""
        if not urllib.parse.urlsplit(self.path).path.startswith("/apps/YouTube"):
            return False
        u = urllib.parse.urlsplit(origin)
        return u.scheme == "https" and u.hostname in ("www.youtube.com", "m.youtube.com", "youtube.com",
                                                       "music.youtube.com", "tv.youtube.com")

    def _route(self):
        try:
            getattr(self, "_do_" + self.command)(urllib.parse.urlsplit(self.path).path)
        except (ConnectionError, TimeoutError, socket.timeout):
            raise
        except ValueError as e:
            self._reply(400, str(e), "text/plain")
        except Exception:
            log.exception("http %s %s", self.command, self.path)
            try:
                self._reply(500, "", "text/plain")
            except OSError:
                pass

    do_GET = do_HEAD = do_POST = do_DELETE = do_SUBSCRIBE = do_UNSUBSCRIBE = _route

    def _do_HEAD(self, path):
        self._do_GET(path)

    def _app_xml(self):
        yt = self.cast.youtube
        state = "running" if yt.ready.is_set() else "stopped"
        link = '<link rel="run" href="run"/>' if state == "running" else ""
        extra = f"<additionalData><screenId>{xesc(yt.screen_id)}</screenId></additionalData>" if yt.screen_id else ""
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<service xmlns="{DIAL_NS}" dialVer="1.7"><name>YouTube</name><options allowStop="true"/>'
                f"<state>{state}</state>{link}{extra}</service>")

    def _do_GET(self, path):
        c = self.cast
        s = c.settings_copy()
        if path == "/dial/dd.xml" and s["youtube"]:
            body = ('<?xml version="1.0"?>\n<root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major>'
                    "<minor>0</minor></specVersion><device>"
                    # CONFLICT: plaincast says urn:schemas-upnp-org:device:dial:1; the DIAL spec's own
                    # type is used here
                    "<deviceType>urn:dial-multiscreen-org:device:dial:1</deviceType>"
                    f"<friendlyName>{xesc(device_name(s))}</friendlyName><manufacturer>{PRODUCT}</manufacturer>"
                    f"<modelName>Cast</modelName><UDN>uuid:{s['dial_uuid']}</UDN></device></root>")
            self._reply(200, body, headers={"Application-URL": f"http://{self._local()}:{c.http_port}/apps/"})
        elif path == "/apps/YouTube" and s["youtube"]:
            self._reply(200, self._app_xml())
        elif path == "/dlna/description.xml" and s["dlna"]:
            self._reply(200, c.dlna.description())
        elif path in SCPD_PATHS and s["dlna"]:
            self._reply(200, scpd_xml(SCPD_PATHS[path]))
        elif path == "/":
            self._reply(200, f"{device_name(s)}: {PRODUCT} Cast\n", "text/plain; charset=utf-8")
        else:
            self._reply(404, "", "text/plain")

    def _do_POST(self, path):
        c = self.cast
        body = self._read_body()
        if not self._safe():
            return
        if path == "/apps/YouTube" and c.settings_get("youtube"):
            params = urllib.parse.parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
            ok = c.youtube.dial_launch(params)
            if ok:
                self._reply(201, "", headers={"Location": f"http://{self._local()}:{c.http_port}/apps/YouTube/run"})
            else:
                self._reply(500, "")
        elif path in CTL_PATHS and c.settings_get("dlna"):
            status, xml = c.dlna.soap(CTL_PATHS[path], body, self.client_address[0])
            self._reply(status, xml, 'text/xml; charset="utf-8"', {"SERVER": self.server_version})
        else:
            self._reply(404, "", "text/plain")

    def _do_DELETE(self, path):
        if not self._safe():
            return
        if path == "/apps/YouTube/run" and self.cast.settings_get("youtube"):
            self.cast.youtube.dial_stop()
            self._reply(200, "")
        else:
            self._reply(404, "", "text/plain")

    def _do_SUBSCRIBE(self, path):
        if not self._safe():
            return
        key = EVT_PATHS.get(path)
        if key is None or not self.cast.settings_get("dlna"):
            self._reply(404, "", "text/plain")
            return
        h = self.headers
        status, headers = self.cast.dlna.subscribe(key, h.get("CALLBACK"), h.get("TIMEOUT"), h.get("SID"),
                                                   self.client_address[0])
        self._reply(status, "", "text/plain", headers)

    def _do_UNSUBSCRIBE(self, path):
        if not self._safe():
            return
        if path in EVT_PATHS and self.cast.settings_get("dlna"):
            self._reply(self.cast.dlna.unsubscribe(self.headers.get("SID") or ""), "", "text/plain")
        else:
            self._reply(404, "", "text/plain")


class CastHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def handle_error(self, request, client_address):
        """Phones probe and hang up mid-request all the time: that is no error. socketserver's own
        handler prints a traceback on stderr, which the app log then shows like a crash."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout)):
            return
        log.exception("http: request from %s failed", client_address[0])


# ---------------------------------------------------------------------------------------------
# yt-dlp: the copy this app keeps up to date
# ---------------------------------------------------------------------------------------------
def ytdlp_version(path):
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
        return r.stdout.strip() or "?"
    except (OSError, subprocess.SubprocessError):
        return "?"


def ytdlp_update(dest_dir=None):
    """Download yt-dlp's official release zipapp, check it against that release's SHA2-256SUMS and
    keep it in the app's folder (never touching ~/.local/bin/yt-dlp). Returns its version."""
    dest = os.path.join(dest_dir or appdir(), "yt-dlp")

    def fetch(url, limit):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read(limit + 1)
        if len(data) > limit:
            raise RuntimeError("download too large")
        return data

    sums = fetch(YTDLP_SUMS_URL, 1 << 20).decode("utf-8", "replace")
    want = None
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == "yt-dlp":
            want = parts[0].lower()
    if not want or not re.fullmatch(r"[0-9a-f]{64}", want):
        raise RuntimeError("SHA2-256SUMS has no entry for yt-dlp")
    data = fetch(YTDLP_URL, 64 << 20)
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise RuntimeError("checksum mismatch: the download is not the release it should be")
    tmp = dest + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    version = ytdlp_version(tmp)
    if version == "?":
        os.unlink(tmp)
        raise RuntimeError("the downloaded yt-dlp does not run")
    os.replace(tmp, dest)
    log.info("yt-dlp updated to %s", version)
    return version


# ---------------------------------------------------------------------------------------------
# the hub: settings, and the pieces together
# ---------------------------------------------------------------------------------------------
class Cast:
    def __init__(self, null=False, port=HTTP_PORT):
        self.null = null
        self.want_port = port
        self.lk = threading.RLock()
        self.settings = load_settings()
        self.paused = False            # the ready screen is held back (an install runs on the console)
        self.http = None
        self.http_port = 0
        self.player = Player(self, null)
        self.youtube = YouTubeReceiver(self)
        self.dlna = DlnaRenderer(self)
        self.ssdp = Ssdp(self)
        self.started = False
        self.warned_awake = False
        self.warned_hdmi = False
        self.had_hdmi = False

    # settings ------------------------------------------------------------------------------------
    def settings_get(self, key):
        with self.lk:
            return self.settings[key]

    def settings_copy(self):
        with self.lk:
            return dict(self.settings)

    def settings_set(self, **changes):
        with self.lk:
            self.settings.update(changes)
            save_settings(self.settings)

    def set_setting(self, key, value):
        """A setting changed from the UI: save it and make it take effect."""
        if key in CHOICES and value not in CHOICES[key]:
            raise ValueError(f"{key}: {value!r}")
        old = self.settings_get(key)
        self.settings_set(**{key: value})
        if value == old:
            return
        log.info("setting %s = %s", key, value if key not in ("screen_id", "screen_secret") else short(value))
        if key == "name":
            self.youtube.renamed()
            self.ssdp.refresh()
        elif key == "youtube":
            self.youtube.start() if value else self.youtube.stop()
            self.ssdp.refresh()
        elif key == "dlna":
            self.dlna.start() if value else self.dlna.stop()
            self.ssdp.refresh()
        elif key == "volume":
            self.player.set_volume(value)

    def set_volume(self, level=None, muted=None):
        """The one volume, from any sender (and the keyboard)."""
        self.player.set_volume(level, muted)

    def volume_changed(self, level, muted):
        if level != self.settings_get("volume"):
            self.settings_set(volume=level)

    # lifecycle -----------------------------------------------------------------------------------
    def start(self):
        if self.started:
            return
        self.started = True
        server = None
        for port in range(self.want_port, self.want_port + 20) if self.want_port else [0]:
            try:
                handler = type("Handler", (CastHandler,), {"cast": self})
                server = CastHttpServer(("", port), handler)
                break
            except OSError:
                continue
        if server is None:
            raise RuntimeError("no free port for the cast server")
        self.http = server
        self.http_port = server.server_address[1]
        threading.Thread(target=server.serve_forever, name="cast-http", daemon=True).start()
        log.info("http on port %s", self.http_port)
        self.player.start()
        try:
            self.ssdp.start()
        except OSError as e:
            log.warning("ssdp unavailable: %s (phones can't discover this device; TV codes still work)", e)
        if self.settings_get("dlna"):
            self.dlna.start()
        if self.settings_get("youtube"):
            self.youtube.start()

    def stop(self, clean=False):
        """Everything off. Home gives the app 1.5 s before SIGKILL, so this takes about 1 s at most:
        the goodbye to YouTube's phones (a network call) is started first and runs beside the local
        cleanup, and is waited for only until ~1 s after the start. clean: a normal exit (Esc/q)
        has no SIGKILL deadline, so the goodbye may take up to ~1.5 s there."""
        if not self.started:
            return
        self.started = False
        t0 = time.monotonic()
        bye = None
        try:
            bye = self.youtube.goodbye_start()
        except Exception:
            log.exception("stopping")
        for step in (self.player.shutdown, self.release_hdmi, self.ssdp.stop, self._stop_http,
                     self.dlna.stop, lambda: self.youtube.stop(goodbye=False)):
            try:
                step()
            except Exception:
                log.exception("stopping")
        if bye is not None:
            bye.join(max(0.0, t0 + (1.5 if clean else 1.0) - time.monotonic()))
        log.info("stopped")

    def _stop_http(self):
        if self.http:
            threading.Thread(target=self.http.shutdown, daemon=True).start()
            self.http.server_close()

    # what the player asks ------------------------------------------------------------------------
    def player_changed(self, kind):
        pass

    def idle_lines(self):
        s = self.settings_copy()
        extra = []
        if self.youtube.running() and self.youtube.code_wanted:
            extra.append("TV code  " + (fmt_code(self.youtube.code) or "..."))
        return (device_name(s), "Ready to cast", extra)

    def keep_awake(self):
        try:
            from vibe import board, status
            if (status.read() or {}).get("screen_locked") or not console.lcd_in_use():
                return
            if board.get_brightness() <= 0:
                board.set_brightness(board.load_state()["brightness"], persist=False)
                log.info("backlight back on while playing")
        except Exception as e:
            if not self.warned_awake:
                self.warned_awake = True
                log.info("keep-awake: %s", e)

    def release_hdmi(self):
        """mpv left the monitor showing its last frame: let the console clear and sleep it again.
        That needs root (the console lock, systemctl, sysfs), and the app runs as the user. The
        launcher kills whatever an app leaves behind (it is a subreaper), so it can't be a child of
        ours: `sudo -n systemd-run` returns at once and the work runs in its own transient unit."""
        try:
            if self.player.used_hdmi and not self.null and console.active() == "lcd":
                self.player.used_hdmi = False
                threading.Thread(target=self._apply_console, name="cast-hdmi", daemon=True).start()
        except Exception as e:
            log.info("releasing HDMI: %s", e)

    def _apply_console(self):
        try:
            r = subprocess.run(["sudo", "-n", "systemd-run", "--no-block", "--quiet", "--collect",
                                "/usr/local/bin/vibe-ctl", "console", "apply"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=10)
            if r.returncode != 0 and not self.warned_hdmi:
                self.warned_hdmi = True
                log.info("releasing HDMI: sudo -n systemd-run -> %s %s", r.returncode, (r.stderr or "").strip()[:120])
        except (OSError, subprocess.SubprocessError) as e:
            if not self.warned_hdmi:
                self.warned_hdmi = True
                log.info("releasing HDMI: %s", e)

    def addresses(self):
        return [ip for _, ip in interfaces()]


# ---------------------------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------------------------
class App:
    def __init__(self, ui, cast):
        self.ui, self.cast = ui, cast
        self.ytdlp_ver = ""
        self.note = ""
        self.note_until = 0.0

    # first use ------------------------------------------------------------------------------------
    def missing(self):
        return [n for n, found in (("mpv", find_tool("mpv")), ("yt-dlp", find_ytdlp())) if not found]

    def install(self):
        ui = self.ui
        need = self.missing()
        if not need:
            return
        what = " and ".join(need)
        if not ui.confirm("Cast", f"Cast needs {what} to play. Install with apt now?", default=True):
            return
        self.cast.paused = True
        try:
            ui.shell(["sudo", "apt-get", "install", "-y", "--no-install-recommends"] + need,
                     title="Installing " + what)
        finally:
            self.cast.paused = False
        self.cast.player.mpv = find_tool("mpv") or "mpv"
        self.ytdlp_ver = ""

    def ytdlp_label(self):
        if not self.ytdlp_ver:
            p = find_ytdlp()
            self.ytdlp_ver = ytdlp_version(p) if p else "missing"
        return self.ytdlp_ver

    # settings menu --------------------------------------------------------------------------------
    def settings_menu(self):
        cast, ui = self.cast, self.ui
        g, st = cast.settings_get, cast.set_setting

        def choice(label, key, options):
            return tui.Choice(label, options, lambda: g(key), lambda v: st(key, v))

        def items():
            out = [
                tui.Action("Name on phones", self.rename, detail=lambda: device_name(cast.settings_copy())),
                choice("Play on", "play_on", [("auto", "auto (HDMI if connected)"), ("hdmi", "HDMI"), ("lcd", "LCD")]),
                choice("Sound", "sound", [("picture", "with the picture"), ("device", "on this device")]),
                choice("HDMI resolution", "hdmi_mode", [("1280x720", "1280x720"), ("preferred", "monitor's own")]),
                choice("HDMI renderer", "renderer", [("gpu", "GPU"), ("cpu", "CPU")]),
                choice("Max quality", "max_quality", [(1080, "1080p"), (720, "720p"), (480, "480p"), (360, "360p")]),
                tui.Toggle("YouTube", lambda: g("youtube"), lambda v: st("youtube", v)),
                tui.Toggle("DLNA", lambda: g("dlna"), lambda v: st("dlna", v)),
                tui.Slider("Volume", lambda: cast.player.volume, lambda v: cast.set_volume(v), step=5),
                tui.Toggle("Link with TV code", lambda: cast.youtube.code_wanted, cast.youtube.set_code_wanted,
                           on="shown", off="hidden"),
                tui.Action("Update yt-dlp", self.update_ytdlp, detail=self.ytdlp_label),
                tui.Action("Forget linked phones", self.forget),
            ]
            if self.missing():
                out.append(tui.Action("Install mpv / yt-dlp", self.install, detail=", ".join(self.missing())))
            return out

        ui.menu("Cast settings", items, hints="z/c:change  Enter:open  Esc:back", refresh_ms=1000)

    def rename(self):
        v = self.ui.input("Name on phones", "Empty = the hostname", self.cast.settings_get("name"), allow_empty=True)
        if v is not None:
            self.cast.set_setting("name", v.strip()[:40])

    def forget(self):
        if self.ui.confirm("Forget phones", "Phones linked to this device will have to link again. Continue?"):
            self.cast.youtube.forget()
            self.ui.message("Cast", "Done. This device now has a new YouTube identity.")

    def update_ytdlp(self):
        ui = self.ui
        ui.busy("yt-dlp", "Downloading the latest release...")
        try:
            version = ytdlp_update()
        except Exception as e:
            log.exception("yt-dlp update")
            ui.message("yt-dlp", f"Update failed: {e}", warn=True)
            return
        self.ytdlp_ver = version
        ui.message("yt-dlp", f"Updated to {version}.")

    # status screen --------------------------------------------------------------------------------
    def bar(self, frac, width):
        n = int(max(0.0, min(1.0, frac)) * width)
        return "[" + "#" * n + "-" * (width - n) + "]"

    def draw(self):
        ui, cast = self.ui, self.cast
        h, w = ui.size
        s = cast.settings_copy()
        pl = cast.player
        snap = pl.snapshot()
        ui.frame(TITLE, "Spc:pause <>:seek ^v:vol s:stop t:code Ent:menu")
        addrs = cast.addresses()
        ui.put(1, 1, f"{device_name(s)}  " + (f"{addrs[0]}:{cast.http_port}" if addrs else "no network"), ui.VAL)
        yt, dl = cast.youtube, cast.dlna
        ui.put(2, 1, "YouTube  " + yt.status_line(), ui.GOOD if yt.status == "ready" and yt.running() else 0)
        ui.put(3, 1, "DLNA     " + dl.status_line(), ui.GOOD if dl.running() else 0)
        target = pl.target if pl.active() else pl.play_target()
        where = "TV (HDMI " + (s["hdmi_mode"] if s["hdmi_mode"] != "preferred" else "auto") + ")" if target == "hdmi" \
            else "this screen (LCD)"
        ui.put(4, 1, f"Plays on {where}, sound: " + ("TV" if target == "hdmi" and s["sound"] == "picture" else "here"))
        if yt.running() and yt.code_wanted:
            ui.put(5, 1, "TV code   " + (fmt_code(yt.code) or "getting one..."), ui.VAL | curses.A_BOLD)
        mis = self.missing()
        if mis:
            ui.put(6, 1, "Missing: " + ", ".join(mis) + " (Enter > Install)", ui.WARN)
        if snap["status"] == "idle":
            ui.put(8, 1, snap["error"] or "Nothing playing. Cast from your phone.", ui.WARN if snap["error"] else 0)
        else:
            owner = snap["owner"]
            src = owner.name if owner is not None else "?"
            title = snap["title"] or (snap["req"] or {}).get("video_id") or "..."
            ui.put(8, 1, title[: w - 2], ui.VAL)
            ui.put(9, 1, f"{src}: {snap['status']}")
            pos, dur = snap["pos"], snap["dur"]
            if dur:
                ui.put(10, 1, self.bar(pos / dur, w - 17) + f" {fmt_clock(pos)}/{fmt_clock(dur)}")
            else:
                ui.put(10, 1, fmt_clock(pos))
        ui.put(11, 1, "Volume " + self.bar(snap["volume"] / 100, 20) + f" {snap['volume']}%" + ("  muted" if snap["muted"] else ""))
        if self.note and time.monotonic() < self.note_until:
            ui.put(12, 1, self.note, ui.WARN)
        ui.scr.refresh()

    def flash(self, text):
        self.note, self.note_until = text, time.monotonic() + 4

    def run(self):
        ui, cast = self.ui, self.cast
        self.install()
        cast.start()
        clean = False         # left with Esc/q (not by SIGTERM from Home): no SIGKILL deadline
        try:
            while True:
                if cast.player.lcd_dirty:
                    cast.player.lcd_dirty = False
                    ui.repaint()
                self.draw()
                k = ui.key(250, edit=True)
                pl = cast.player
                if k is None or k == "resize":
                    continue
                if k == " ":
                    pl.toggle_pause()
                elif k == tui.LEFT:
                    pl.seek_rel(-10)
                elif k == tui.RIGHT:
                    pl.seek_rel(10)
                elif k == tui.UP:
                    cast.set_volume(min(100, pl.volume + 5))
                elif k == tui.DOWN:
                    cast.set_volume(max(0, pl.volume - 5))
                elif k == "s":
                    pl.stop()
                elif k == "t":
                    cast.youtube.set_code_wanted(not cast.youtube.code_wanted)
                    if not cast.youtube.running():
                        self.flash("YouTube is switched off")
                elif k == tui.ENTER:
                    self.settings_menu()
                elif k in (tui.BACK, "q"):
                    if pl.active() and not ui.confirm("Cast", "Stop casting and leave?"):
                        continue
                    clean = True
                    return
        finally:
            cast.stop(clean=clean)
            ui.repaint()


def main(ui):
    App(ui, Cast()).run()


# ---------------------------------------------------------------------------------------------
# headless: the receiver with no curses (the test, or an SSH session)
# ---------------------------------------------------------------------------------------------
def headless(argv):
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    port = HTTP_PORT
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    cast = Cast(null="--null" in argv, port=port)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *a: stop.set())
    cast.start()
    if "--show-code" in argv:
        cast.youtube.set_code_wanted(True)
    print(f"READY http={cast.http_port}", flush=True)
    shown = ""
    try:
        while not stop.wait(0.5):
            if cast.youtube.code and cast.youtube.code != shown:
                shown = cast.youtube.code
                print(f"CODE {shown}", flush=True)
    finally:
        cast.stop()


if __name__ == "__main__":
    if "--headless" in sys.argv:
        headless(sys.argv)
    else:
        tui.run(main)
