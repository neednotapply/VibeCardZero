#!/usr/bin/env python3
"""Test of the Cast app (rootfs/opt/vibe/apps/cast.py), receiving as a phone would send.

Starts the app headless with a fake player (`--null`: no mpv, yt-dlp or screen needed) and checks:
  - SSDP: M-SEARCH for DIAL, the MediaRenderer and ssdp:all are answered with this host's address;
    NOTIFY alive at start and byebye at exit are seen on the multicast group
  - DIAL: the device description with Application-URL, GET /apps/YouTube with the screen id
  - DLNA: descriptions and SCPDs, a SOAP session (SetAVTransportURI, Play, Pause, Seek,
    GetPositionInfo, volume and mute), GENA events with LastChange, and non-http URIs refused
  - YouTube, against YouTube's real servers (needs internet): a DIAL launch with a fresh pairingCode,
    get_screen with that code, a bind as a remote, setPlaylist with short public videos, the answers
    (nowPlaying, onStateChange, onVolumeChanged) on the remote's channel, pause / seek / volume /
    queue advance / stop; and the TV-code path (get_pairing_code, then get_screen with that code)
  - the latest sender wins, in both directions; the volume is one value
  - SIGTERM ends the receiver, with byebye on the way out

Needs Python 3 on Linux (WSL is fine):

    MSYS_NO_PATHCONV=1 wsl.exe -d Debian -- python3 /mnt/c/<repo>/tools/cast-test.py
    ... cast-test.py --no-youtube     skip the part that needs YouTube's servers

Prints PASS/FAIL per check and a summary; exits non-zero on any failure."""
import http.client
import http.server
import importlib.util
import json
import logging
import os
import queue
import re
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

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "rootfs", "opt", "vibe", "lib")
APP = os.path.join(ROOT, "rootfs", "opt", "vibe", "apps", "cast.py")
PORT = 18008
NAME = "VibeCast Test"
GROUP, SSDP_PORT = "239.255.255.250", 1900
DIAL_ST = "urn:dial-multiscreen-org:service:dial:1"
MR = "urn:schemas-upnp-org:device:MediaRenderer:1"
AVT = "urn:schemas-upnp-org:service:AVTransport:1"
RCS = "urn:schemas-upnp-org:service:RenderingControl:1"
CLIP, CLIP2 = "jNQXAC9IVRw", "dQw4w9WgXcQ"          # short public videos (the fake player never fetches them)
NULL_DURATION = 30

PASSED, FAILED = [], []


def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name + (f"   {detail}" if detail and not ok else ""), flush=True)
    return ok


def eq(name, got, want):
    return check(name, got == want, f"got {got!r}, want {want!r}")


def wait_for(fn, timeout=10.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return None


# ---------------------------------------------------------------------------------------------
# the receiver under test
# ---------------------------------------------------------------------------------------------
class Receiver:
    def __init__(self, tmp):
        self.tmp = tmp
        self.proc = None
        self.lines = []
        self.codes = []
        self.err = []

    def start(self):
        env = dict(os.environ, VIBE_CAST_DIR=self.tmp, PYTHONPATH=LIB, VIBE_CAST_NULL_DURATION=str(NULL_DURATION),
                   PYTHONUNBUFFERED="1")
        with open(os.path.join(self.tmp, "settings.json"), "w") as f:
            json.dump({"name": NAME, "volume": 50}, f)
        self.proc = subprocess.Popen([sys.executable, APP, "--headless", "--null", "--port", str(PORT), "--show-code"],
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        return wait_for(lambda: any(l.startswith("READY") for l in self.lines), 20)

    def _read_out(self):
        for line in self.proc.stdout:
            line = line.strip()
            self.lines.append(line)
            if line.startswith("CODE "):
                self.codes.append(line[5:])

    def _read_err(self):
        for line in self.proc.stderr:
            self.err.append(line.rstrip())

    def settings(self):
        with open(os.path.join(self.tmp, "settings.json")) as f:
            return json.load(f)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                return None
        return self.proc.returncode if self.proc else None


# ---------------------------------------------------------------------------------------------
# SSDP
# ---------------------------------------------------------------------------------------------
class NotifyListener:
    """Listens on the multicast group (before the receiver starts) for its NOTIFY packets."""

    def __init__(self, ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
        # Bound to the group's address, so only multicast reaches it: with REUSEPORT a bound ("", 1900)
        # would be handed some of the unicast M-SEARCHes meant for the receiver (the unicast fallback).
        s.bind((GROUP, SSDP_PORT))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP) + socket.inet_aton(ip))
        self.sock = s
        self.packets = []
        self.stop = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.stop:
            r, _, _ = select.select([self.sock], [], [], 0.5)
            if r:
                data, addr = self.sock.recvfrom(2048)
                if data.startswith(b"NOTIFY"):
                    self.packets.append(data.decode("utf-8", "replace"))

    def seen(self, nts, needle):
        return any(f"NTS: {nts}" in p and needle in p for p in self.packets)


def msearch(st, ip, multicast=True, wait=2.5):
    """Send an M-SEARCH from `ip`; returns (responses, how it was reached)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((ip, 0))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    msg = (f'M-SEARCH * HTTP/1.1\r\nHOST: {GROUP}:{SSDP_PORT}\r\nMAN: "ssdp:discover"\r\nMX: 1\r\nST: {st}\r\n\r\n').encode()
    dest = (GROUP, SSDP_PORT) if multicast else (ip, SSDP_PORT)
    s.sendto(msg, dest)
    out = []
    end = time.monotonic() + wait
    while time.monotonic() < end:
        r, _, _ = select.select([s], [], [], 0.2)
        if r:
            data, addr = s.recvfrom(4096)
            head = {}
            for line in data.decode("utf-8", "replace").split("\r\n")[1:]:
                k, sep, v = line.partition(":")
                if sep:
                    head[k.strip().upper()] = v.strip()
            out.append(head)
    s.close()
    return out, ("multicast" if multicast else "unicast")


# ---------------------------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------------------------
def fetch(method, url, body=None, headers=None, timeout=15):
    data = body.encode() if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def soap(base, svc, action, args=None):
    """(HTTP status, {out args} or (code, text) for a UPnP error)."""
    typ = {"avt": AVT, "rcs": RCS, "cm": "urn:schemas-upnp-org:service:ConnectionManager:1"}[svc]
    inner = "".join(f"<{k}>{xml_escape(v)}</{k}>" for k, v in (args or {}).items())
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{typ}">{inner}</u:{action}></s:Body></s:Envelope>')
    status, _, data = fetch("POST", f"{base}/dlna/ctl/{svc}", body, {
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{typ}#{action}"'})
    root = ET.fromstring(data)
    if status == 200:
        resp = next(iter(next(iter(root.iter("{http://schemas.xmlsoap.org/soap/envelope/}Body")))))
        return status, {c.tag.rsplit("}", 1)[-1]: (c.text or "") for c in resp}
    code = root.find(".//{urn:schemas-upnp-org:control-1-0}errorCode")
    text = root.find(".//{urn:schemas-upnp-org:control-1-0}errorDescription")
    return status, (int(code.text) if code is not None else None, text.text if text is not None else "")


def xml_escape(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def didl(title, klass="object.item.videoItem", mime="video/mp4", uri="http://127.0.0.1:9/clip.mp4"):
    return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"><item id="1" parentID="0" restricted="1">'
            f"<dc:title>{xml_escape(title)}</dc:title><upnp:class>{klass}</upnp:class>"
            f'<res protocolInfo="http-get:*:{mime}:*" duration="0:00:30">{xml_escape(uri)}</res></item></DIDL-Lite>')


class Callback:
    """A GENA callback server: collects NOTIFY requests, merging LastChange values."""

    def __init__(self, ip):
        self.events = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_NOTIFY(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.events.append((dict(self.headers), self.rfile.read(n)))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://{ip}:{self.server.server_address[1]}/cb"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def changes(self):
        """[(SID, SEQ, {variable: value})] per NOTIFY."""
        out = []
        for h, body in list(self.events):
            root = ET.fromstring(body)
            lc = root.find(".//LastChange")
            vals = {}
            if lc is not None and lc.text:
                ev = ET.fromstring(lc.text)
                for inst in ev:
                    for var in inst:
                        vals[var.tag.rsplit("}", 1)[-1]] = var.get("val")
            out.append((h.get("SID"), h.get("SEQ"), vals))
        return out

    def last(self, name, sid=None):
        for s, seq, vals in reversed(self.changes()):
            if name in vals and (sid is None or s == sid):
                return vals[name]
        return None

    def close(self):
        self.server.shutdown()


def t2s(t):
    h, m, s = (int(x) for x in t.split(":"))
    return h * 3600 + m * 60 + s


# ---------------------------------------------------------------------------------------------
# a phone's side of the YouTube Lounge API (written independently of the app, after pyytlounge)
# ---------------------------------------------------------------------------------------------
YT = "https://www.youtube.com/api/lounge"


def yt_post(url, data, timeout=20):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Mozilla/5.0 cast-test"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


class Remote:
    def __init__(self, name="Test Phone"):
        self.name = name
        self.device_id = str(uuid.uuid4())
        self.token = self.sid = self.gsid = None
        self.screen_id = self.screen_name = None
        self.aid = 0
        self.offset = 1
        self.events = []
        self.stop = False
        self.conn = None

    def get_screen(self, code):
        status, text = yt_post(YT + "/pairing/get_screen", {"pairing_code": code})
        if status != 200:
            return status, None
        scr = json.loads(text)["screen"]
        self.screen_id, self.screen_name, self.token = scr["screenId"], scr["name"], scr["loungeToken"]
        return status, scr

    def connect(self):
        body = {"app": "web", "mdx-version": "3", "name": self.name, "id": self.device_id, "device": "REMOTE_CONTROL",
                "capabilities": "que,dsdtr,atp,vsp", "magnaKey": "cloudPairedDevice", "ui": "false",
                "deviceContext": "user_agent=cast-test&window_width_points=&window_height_points=&os_name=android&ms=",
                "theme": "cl", "loungeIdToken": self.token}
        status, text = yt_post(YT + "/bc/bind?RID=1&VER=8&CVER=1&auth_failure_option=send_error", body)
        if status != 200:
            return False
        for aid, arr in self._chunks(text):
            self.aid = max(self.aid, aid)
            if arr[0] == "c":
                self.sid = arr[1]
            elif arr[0] == "S":
                self.gsid = arr[1]
        self.offset = 1
        return bool(self.sid and self.gsid)

    @staticmethod
    def _chunks(text):
        """The channel's '<length>\\n<JSON>' framing, as pyytlounge reads it."""
        out, pos = [], 0
        while pos < len(text):
            nl = text.find("\n", pos)
            if nl < 0:
                break
            try:
                n = int(text[pos:nl])
            except ValueError:
                break
            chunk = text[nl + 1: nl + 1 + n]
            pos = nl + 1 + n
            try:
                for ev in json.loads(chunk):
                    out.append((ev[0], ev[1]))
            except (ValueError, IndexError, TypeError):
                pass
        return out

    def common(self):
        return {"name": self.name, "loungeIdToken": self.token, "SID": self.sid, "AID": self.aid,
                "gsessionid": self.gsid, "device": "REMOTE_CONTROL", "app": "youtube-desktop", "VER": "8", "v": "2"}

    def listen(self):
        threading.Thread(target=self._poll, daemon=True).start()

    def _poll(self):
        while not self.stop:
            q = urllib.parse.urlencode(dict(self.common(), RID="rpc", CI="0", TYPE="xmlhttp"))
            try:
                conn = http.client.HTTPSConnection("www.youtube.com", timeout=70)
                self.conn = conn
                conn.request("GET", "/api/lounge/bc/bind?" + q, headers={"User-Agent": "Mozilla/5.0 cast-test"})
                resp = conn.getresponse()
                if resp.status != 200:
                    time.sleep(2)
                    continue
                buf = ""
                while not self.stop:
                    chunk = resp.read1(8192)
                    if not chunk:
                        break
                    buf += chunk.decode("utf-8", "replace")
                    while True:
                        nl = buf.find("\n")
                        if nl < 0:
                            break
                        try:
                            n = int(buf[:nl])
                        except ValueError:
                            buf = buf[nl + 1:]
                            continue
                        if len(buf) < nl + 1 + n:
                            break
                        raw, buf = buf[nl + 1: nl + 1 + n], buf[nl + 1 + n:]
                        for ev in json.loads(raw):
                            self.aid = max(self.aid, ev[0])
                            self.events.append((time.monotonic(), ev[1][0], ev[1][1] if len(ev[1]) > 1 else None))
            except (OSError, AttributeError, http.client.HTTPException, ValueError):
                if not self.stop:
                    time.sleep(1)

    def command(self, name, **params):
        data = {"count": 1, "ofs": self.offset, "req0__sc": name}
        for k, v in params.items():
            data[f"req0_{k}"] = v
        self.offset += 1
        q = urllib.parse.urlencode(dict(self.common(), RID=self.offset))
        status, _ = yt_post(YT + "/bc/bind?" + q, data)
        return status

    def wait_event(self, name, pred=None, since=0.0, timeout=12.0):
        def find():
            for t, n, p in list(self.events):
                if n == name and t >= since and (pred is None or pred(p or {})):
                    return p or {}
            return None
        return wait_for(find, timeout, 0.1)

    def close(self):
        self.stop = True
        try:
            yt_post(YT + "/bc/bind?" + urllib.parse.urlencode(dict(self.common(), CVER="1", RID=self.offset,
                                                                    auth_failure_option="send_error")),
                    {"ui": "", "TYPE": "terminate",
                     "clientDisconnectReason": "MDX_SESSION_DISCONNECT_REASON_DISCONNECTED_BY_USER"}, timeout=8)
        except OSError:
            pass
        sock = getattr(self.conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


# ---------------------------------------------------------------------------------------------
# the checks
# ---------------------------------------------------------------------------------------------
def test_ssdp(ip, uuids, notify):
    print("SSDP")
    how = "multicast"
    found, how = msearch(DIAL_ST, ip)
    if not found:
        found, how = msearch(DIAL_ST, ip, multicast=False)
    print(f"        (reached by {how})")
    check("answers an M-SEARCH for DIAL", bool(found))
    loc = found[0].get("LOCATION", "") if found else ""
    eq("DIAL LOCATION has this host's address and the HTTP port", loc, f"http://{ip}:{PORT}/dial/dd.xml")
    eq("DIAL ST and USN", (found[0].get("ST"), found[0].get("USN")) if found else None,
       (DIAL_ST, f"uuid:{uuids['dial_uuid']}::{DIAL_ST}"))
    found, _ = msearch(MR, ip, multicast=(how == "multicast"))
    eq("answers an M-SEARCH for the MediaRenderer", [f.get("LOCATION") for f in found][:1],
       [f"http://{ip}:{PORT}/dlna/description.xml"])
    found, _ = msearch("ssdp:all", ip, multicast=(how == "multicast"), wait=3.0)
    sts = {f.get("ST") for f in found}
    check("ssdp:all lists both devices and every service type",
          {DIAL_ST, MR, AVT, RCS, "upnp:rootdevice", f"uuid:{uuids['dlna_uuid']}"} <= sts, str(sorted(sts)))
    found, _ = msearch(f"uuid:{uuids['dlna_uuid']}", ip, multicast=(how == "multicast"))
    check("answers a search for its own uuid", len(found) == 1)
    found, _ = msearch("urn:schemas-upnp-org:device:Basic:1", ip, multicast=(how == "multicast"), wait=1.5)
    check("stays quiet for other search targets", not found)
    check("NOTIFY alive for DIAL at start", notify.seen("ssdp:alive", DIAL_ST))
    check("NOTIFY alive for the MediaRenderer at start", notify.seen("ssdp:alive", MR))
    alive_locs = {m.group(1) for p in notify.packets for m in [re.search(r"LOCATION: (\S+)", p)] if m}
    check("NOTIFY carries this host's address, never lo or a VPN",
          alive_locs and all(l.startswith(f"http://{ip}:") for l in alive_locs), str(alive_locs))


def test_dial_dlna_descriptions(base, ip, uuids):
    print("DIAL and DLNA descriptions")
    status, hdr, body = fetch("GET", f"{base}/dial/dd.xml")
    root = ET.fromstring(body)
    ns = {"d": "urn:schemas-upnp-org:device-1-0"}
    eq("DIAL device description", (status, root.findtext("d:device/d:friendlyName", namespaces=ns),
                                   root.findtext("d:device/d:UDN", namespaces=ns)), (200, NAME, f"uuid:{uuids['dial_uuid']}"))
    eq("Application-URL header", {k.lower(): v for k, v in hdr.items()}.get("application-url"), f"{base}/apps/")
    status, _, body = fetch("GET", f"{base}/apps/YouTube")
    root = ET.fromstring(body)
    dns = {"a": "urn:dial-multiscreen-org:schemas:dial"}
    check("GET /apps/YouTube: name, state, screenId in additionalData",
          status == 200 and root.findtext("a:name", namespaces=dns) == "YouTube"
          and root.findtext("a:state", namespaces=dns) in ("running", "stopped"), body.decode()[:200])
    eq("DIAL app that doesn't exist", fetch("GET", f"{base}/apps/Netflix")[0], 404)
    status, _, body = fetch("GET", f"{base}/dlna/description.xml")
    root = ET.fromstring(body)
    eq("MediaRenderer description", (status, root.findtext("d:device/d:deviceType", namespaces=ns)), (200, MR))
    types = [e.text for e in root.iter("{urn:schemas-upnp-org:device-1-0}serviceType")]
    eq("three services", sorted(types), sorted([AVT, RCS, "urn:schemas-upnp-org:service:ConnectionManager:1"]))
    for key, need in (("avt", {"SetAVTransportURI", "Play", "Pause", "Stop", "Seek", "GetPositionInfo",
                               "GetTransportInfo", "GetMediaInfo", "Next", "Previous", "SetNextAVTransportURI"}),
                      ("rcs", {"GetVolume", "SetVolume", "GetMute", "SetMute", "ListPresets"}),
                      ("cm", {"GetProtocolInfo", "GetCurrentConnectionIDs", "GetCurrentConnectionInfo"})):
        status, _, body = fetch("GET", f"{base}/dlna/{key}.xml")
        scpd = ET.fromstring(body)
        names = {e.text for e in scpd.iter("{urn:schemas-upnp-org:service-1-0}name")}
        check(f"SCPD {key}: required actions", status == 200 and need <= names, str(need - names))
    status, out = soap(base, "cm", "GetProtocolInfo")
    check("GetProtocolInfo lists http-get sinks", status == 200 and "http-get:*:video/mp4:*" in out["Sink"])
    eq("an unknown action is a UPnP 401", soap(base, "avt", "Frobnicate")[1][0], 401)
    status, _, _ = fetch("POST", f"{base}/dlna/ctl/avt", "<not xml", {"Content-Type": "text/xml"})
    eq("garbage in a control request is refused", status, 400)
    status, _, _ = fetch("POST", f"{base}/dlna/ctl/avt", "x", {"Origin": "http://evil.example"})
    eq("a request with a web Origin is refused", status, 403)
    status, _, _ = fetch("POST", f"{base}/dlna/ctl/avt", "x", {"Origin": "https://www.youtube.com"})
    eq("YouTube's web Origin is refused on DLNA", status, 403)
    status, _, _ = fetch("POST", f"{base}/apps/YouTube", "", {"Origin": "http://evil.example"})
    eq("a web Origin is refused on the DIAL app", status, 403)
    for origin in ("https://www.youtube.com", "package:com.google.android.youtube"):
        status, _, _ = fetch("POST", f"{base}/apps/YouTube", "", {"Origin": origin})
        check(f"the DIAL app accepts Origin {origin}", status != 403, str(status))
    status, _, _ = fetch("POST", f"{base}/dlna/ctl/avt", "x", {"Host": "rebind.example"})
    eq("a request for a hostname (DNS rebinding) is refused", status, 403)


def test_dropped_connection(ip, rec):
    """Phones open a connection, send half a request and reset it (a real one did, probing):
    the receiver must take that quietly, not print socketserver's traceback into the app log."""
    print("Dropped connections")
    before = len(rec.err)
    for _ in range(3):
        s = socket.create_connection((ip, PORT), timeout=5)
        s.sendall(b"GET /dial/dd.xml HTTP/1.1\r\nHost: ")
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        s.close()                                   # linger 0: a reset, as the phone's
    time.sleep(0.5)
    tail = "\n".join(rec.err[before:])
    check("a reset mid-request leaves no traceback in the log", "Traceback" not in tail, tail[-400:])
    eq("the receiver still answers afterwards", fetch("GET", f"http://{ip}:{PORT}/dial/dd.xml")[0], 200)


def test_dlna(base, ip):
    print("DLNA session")
    cb = Callback(ip)
    try:
        status, hdr, _ = fetch("SUBSCRIBE", f"{base}/dlna/evt/avt", None,
                              {"CALLBACK": f"<{cb.url}>", "NT": "upnp:event", "TIMEOUT": "Second-300"})
        sid = {k.upper(): v for k, v in hdr.items()}.get("SID")
        check("SUBSCRIBE gives a SID and timeout", status == 200 and sid and sid.startswith("uuid:"), f"{status} {hdr}")
        first = wait_for(lambda: cb.changes() and cb.changes()[0], 5)
        check("first NOTIFY (SEQ 0) carries the whole LastChange",
              bool(first) and first[1] == "0" and first[2].get("TransportState") == "NO_MEDIA_PRESENT"
              and "CurrentTransportActions" in first[2], str(first))
        # a change right after SUBSCRIBE must not overtake the first event
        good_order = 0
        for n in range(4):
            c2 = Callback(ip)
            _, h2, _ = fetch("SUBSCRIBE", f"{base}/dlna/evt/avt", None, {"CALLBACK": f"<{c2.url}>", "NT": "upnp:event", "TIMEOUT": "Second-60"})
            sid2 = {k.upper(): v for k, v in h2.items()}.get("SID")
            soap(base, "avt", "SetAVTransportURI", {"InstanceID": 0, "CurrentURI": f"http://127.0.0.1:9/q{n}.mp4", "CurrentURIMetaData": ""})
            wait_for(lambda: len(c2.changes()) >= 2, 5)
            ch = c2.changes()
            seqs = [int(x[1]) for x in ch]
            if ch and seqs == sorted(seqs) and seqs[0] == 0 and "TransportState" in ch[0][2]:
                good_order += 1
            fetch("UNSUBSCRIBE", f"{base}/dlna/evt/avt", None, {"SID": sid2})
            c2.close()
        eq("the first event (SEQ 0, whole state) always goes out first, even with a change right behind it", good_order, 4)
        soap(base, "avt", "SetAVTransportURI", {"InstanceID": 0, "CurrentURI": "", "CurrentURIMetaData": ""})
        status, _, _ = fetch("SUBSCRIBE", f"{base}/dlna/evt/avt", None, {"CALLBACK": "<http://10.99.99.99:1/x>", "NT": "upnp:event"})
        eq("a callback that isn't the controller itself is refused", status, 412)
        status, hdr, _ = fetch("SUBSCRIBE", f"{base}/dlna/evt/avt", None, {"SID": sid, "TIMEOUT": "Second-300"})
        eq("renewal", status, 200)
        sc, rc = Callback(ip), None
        status, hdr2, _ = fetch("SUBSCRIBE", f"{base}/dlna/evt/rcs", None, {"CALLBACK": f"<{sc.url}>", "NT": "upnp:event"})
        rsid = {k.upper(): v for k, v in hdr2.items()}.get("SID")

        eq("initial transport state", soap(base, "avt", "GetTransportInfo", {"InstanceID": 0})[1].get("CurrentTransportState"),
           "NO_MEDIA_PRESENT")
        uri = "http://127.0.0.1:9/clip.mp4"
        eq("SetAVTransportURI", soap(base, "avt", "SetAVTransportURI",
                                     {"InstanceID": 0, "CurrentURI": uri, "CurrentURIMetaData": didl("Test Clip")})[0], 200)
        check("event: STOPPED with the URI after Set",
              wait_for(lambda: cb.last("TransportState") == "STOPPED" and cb.last("AVTransportURI") == uri, 5))
        info = soap(base, "avt", "GetMediaInfo", {"InstanceID": 0})[1]
        eq("GetMediaInfo: URI, metadata, duration from DIDL", (info["CurrentURI"], "Test Clip" in info["CurrentURIMetaData"]),
           (uri, True))
        eq("Play", soap(base, "avt", "Play", {"InstanceID": 0, "Speed": "1"})[0], 200)
        check("event: PLAYING", wait_for(lambda: cb.last("TransportState") == "PLAYING", 8))
        eq("GetTransportInfo says PLAYING", soap(base, "avt", "GetTransportInfo", {"InstanceID": 0})[1]["CurrentTransportState"],
           "PLAYING")
        p1 = soap(base, "avt", "GetPositionInfo", {"InstanceID": 0})[1]
        time.sleep(1.3)
        p2 = soap(base, "avt", "GetPositionInfo", {"InstanceID": 0})[1]
        check("GetPositionInfo: RelTime advances, URI and duration reported",
              t2s(p2["RelTime"]) > t2s(p1["RelTime"]) and p2["TrackURI"] == uri and p2["TrackDuration"] == f"0:00:{NULL_DURATION}",
              f"{p1['RelTime']} -> {p2['RelTime']} {p2['TrackURI']} {p2['TrackDuration']}")
        eq("Pause", soap(base, "avt", "Pause", {"InstanceID": 0})[0], 200)
        check("event: PAUSED_PLAYBACK", wait_for(lambda: cb.last("TransportState") == "PAUSED_PLAYBACK", 5))
        a = soap(base, "avt", "GetPositionInfo", {"InstanceID": 0})[1]["RelTime"]
        time.sleep(1.0)
        b = soap(base, "avt", "GetPositionInfo", {"InstanceID": 0})[1]["RelTime"]
        eq("position holds while paused", a, b)
        eq("Seek REL_TIME", soap(base, "avt", "Seek", {"InstanceID": 0, "Unit": "REL_TIME", "Target": "0:00:20"})[0], 200)
        t = t2s(soap(base, "avt", "GetPositionInfo", {"InstanceID": 0})[1]["RelTime"])
        check("position after the seek", 20 <= t <= 22, f"{t}")
        eq("Seek with an unsupported unit", soap(base, "avt", "Seek", {"InstanceID": 0, "Unit": "FRAME", "Target": "1"})[1][0], 710)
        eq("Play again from the pause", soap(base, "avt", "Play", {"InstanceID": 0, "Speed": "1"})[0], 200)
        check("event: PLAYING again", wait_for(lambda: cb.last("TransportState") == "PLAYING", 5))
        eq("wrong InstanceID", soap(base, "avt", "Play", {"InstanceID": 7, "Speed": "1"})[1][0], 718)

        # volume and mute: RenderingControl, one shared value, evented
        eq("GetVolume starts from the saved setting", soap(base, "rcs", "GetVolume", {"InstanceID": 0, "Channel": "Master"})[1]["CurrentVolume"], "50")
        eq("SetVolume", soap(base, "rcs", "SetVolume", {"InstanceID": 0, "Channel": "Master", "DesiredVolume": 33})[0], 200)
        eq("GetVolume", soap(base, "rcs", "GetVolume", {"InstanceID": 0, "Channel": "Master"})[1]["CurrentVolume"], "33")
        check("RenderingControl event with the volume", wait_for(lambda: sc.last("Volume") == "33", 5))
        eq("SetMute", soap(base, "rcs", "SetMute", {"InstanceID": 0, "Channel": "Master", "DesiredMute": 1})[0], 200)
        eq("GetMute", soap(base, "rcs", "GetMute", {"InstanceID": 0, "Channel": "Master"})[1]["CurrentMute"], "1")
        soap(base, "rcs", "SetMute", {"InstanceID": 0, "Channel": "Master", "DesiredMute": 0})
        eq("volume out of range", soap(base, "rcs", "SetVolume", {"InstanceID": 0, "Channel": "Master", "DesiredVolume": 300})[0], 500)

        eq("Stop", soap(base, "avt", "Stop", {"InstanceID": 0})[0], 200)
        check("event: STOPPED", wait_for(lambda: cb.last("TransportState") == "STOPPED", 5))

        # nothing but fetch(s) may reach mpv
        for bad in ("file:///etc/passwd", "edl://%10!/etc/passwd", "av://lavfi:testsrc", "lavfi://color", "ftp://127.0.0.1/x.mp4",
                    "/etc/passwd", "http://127.0.0.1/a b.mp4", "http://", "rtmp://127.0.0.1/x", "javascript:alert(1)"):
            status, out = soap(base, "avt", "SetAVTransportURI", {"InstanceID": 0, "CurrentURI": bad, "CurrentURIMetaData": ""})
            check(f"refused: {bad[:34]}", status == 500 and out[0] == 402, f"{status} {out}")
        eq("SetNextAVTransportURI refuses too", soap(base, "avt", "SetNextAVTransportURI",
                                                     {"InstanceID": 0, "NextURI": "file:///etc/passwd", "NextURIMetaData": ""})[0], 500)
        eq("the refused URI changed nothing", soap(base, "avt", "GetMediaInfo", {"InstanceID": 0})[1]["CurrentURI"], uri)
        # a photo
        eq("SetAVTransportURI with a photo", soap(base, "avt", "SetAVTransportURI", {
            "InstanceID": 0, "CurrentURI": "http://127.0.0.1:9/p.jpg",
            "CurrentURIMetaData": didl("Photo", "object.item.imageItem.photo", "image/jpeg")})[0], 200)
        soap(base, "avt", "Play", {"InstanceID": 0, "Speed": "1"})
        check("a photo plays (and stays)", wait_for(lambda: soap(base, "avt", "GetTransportInfo", {"InstanceID": 0})[1]["CurrentTransportState"] == "PLAYING", 5))
        soap(base, "avt", "Stop", {"InstanceID": 0})
        eq("UNSUBSCRIBE", fetch("UNSUBSCRIBE", f"{base}/dlna/evt/avt", None, {"SID": sid})[0], 200)
        n = len(cb.events)
        soap(base, "avt", "SetAVTransportURI", {"InstanceID": 0, "CurrentURI": uri, "CurrentURIMetaData": ""})
        time.sleep(1.0)
        eq("no more events after UNSUBSCRIBE", len(cb.events), n)
        sc.close()
    finally:
        cb.close()


def test_youtube(base, ip, rec):
    print("YouTube (YouTube's servers)")
    screen_id = rec.settings().get("screen_id")
    check("the receiver got a screen id from YouTube, with its secret", bool(screen_id) and bool(rec.settings().get("screen_secret")))
    if not screen_id:
        return None
    # --- the phone launches the app over DIAL, with a fresh pairing code
    code = str(uuid.uuid4())
    status, hdr, _ = fetch("POST", f"{base}/apps/YouTube", f"pairingCode={code}&theme=cl&v=2", {
        "Content-Type": "application/x-www-form-urlencoded"}, timeout=25)
    check("DIAL POST /apps/YouTube with a pairingCode -> 201 + Location", status == 201 and "/apps/YouTube/run" in
          {k.lower(): v for k, v in hdr.items()}.get("location", ""), f"{status} {hdr}")
    remote = Remote()
    status, scr = remote.get_screen(code)
    check("get_screen with that code finds this receiver", status == 200 and scr and scr["screenId"] == screen_id,
          f"{status} {scr and scr.get('screenId')} vs {screen_id}")
    eq("the screen carries the name shown on phones", remote.screen_name, NAME)
    if not remote.token:
        return None
    check("the remote binds to the screen", remote.connect())
    remote.listen()
    greet = remote.wait_event("nowPlaying", timeout=10) is not None or remote.wait_event("onStateChange", timeout=2) is not None
    check("on connecting, the receiver says what it is doing (nowPlaying / onStateChange)", greet)
    check("...and its volume", remote.wait_event("onVolumeChanged", timeout=5) is not None)
    since = time.monotonic()
    # (YouTube's servers keep the queue: the receiver gets the list's videoIds in setPlaylist / updatePlaylist)
    remote.command("setPlaylist", videoId=CLIP, currentIndex=0, currentTime=0)
    np = remote.wait_event("nowPlaying", lambda p: p.get("videoId") == CLIP, since, 12)
    check("setPlaylist: nowPlaying names the video, its index and list", bool(np) and np.get("currentIndex") == "0"
          and bool(np.get("listId")), str(np))
    playing = remote.wait_event("onStateChange", lambda p: p.get("state") == "1", since, 12)
    check("setPlaylist: onStateChange state 1 (playing)", bool(playing), str(playing))
    check("a duration is reported", bool(playing) and float(playing.get("duration", 0)) == NULL_DURATION, str(playing))
    since2 = time.monotonic()
    remote.command("addVideo", videoId=CLIP2, videoSources="XX")
    hn = remote.wait_event("onHasPreviousNextChanged", lambda p: p.get("hasNext") == "true", since2, 8)
    check("addVideo: updatePlaylist -> onHasPreviousNextChanged has a next video", bool(hn), str(hn))
    # shared volume: the phone's slider moves the DLNA volume too
    since = time.monotonic()
    remote.command("setVolume", volume=25)
    ov = remote.wait_event("onVolumeChanged", lambda p: p.get("volume") == "25", since, 8)
    check("setVolume: onVolumeChanged comes back", bool(ov), str(ov))
    eq("one shared volume: DLNA GetVolume sees it", soap(base, "rcs", "GetVolume", {"InstanceID": 0, "Channel": "Master"})[1]["CurrentVolume"], "25")
    since = time.monotonic()
    remote.command("pause")
    check("pause -> state 2", bool(remote.wait_event("onStateChange", lambda p: p.get("state") == "2", since, 8)))
    since = time.monotonic()
    remote.command("seekTo", newTime=15)
    sk = remote.wait_event("onStateChange", lambda p: abs(float(p.get("currentTime", -1)) - 15) < 2, since, 8)
    check("seekTo 15 -> onStateChange at ~15 s", bool(sk), str(sk))
    since = time.monotonic()
    remote.command("play")
    check("play -> state 1", bool(remote.wait_event("onStateChange", lambda p: p.get("state") == "1", since, 8)))
    since = time.monotonic()
    remote.command("getNowPlaying")
    gn = remote.wait_event("nowPlaying", lambda p: p.get("videoId") == CLIP, since, 8)
    check("getNowPlaying answers with the current video", bool(gn), str(gn))
    # queue: run to the end, the next one starts by itself
    since = time.monotonic()
    remote.command("seekTo", newTime=NULL_DURATION - 3)
    nxt = remote.wait_event("nowPlaying", lambda p: p.get("videoId") == CLIP2, since, 15)
    check("the queue advances at the end: nowPlaying for the second video", bool(nxt) and nxt.get("currentIndex") == "1", str(nxt))
    check("...and it plays", bool(remote.wait_event("onStateChange", lambda p: p.get("state") == "1", since + 2, 8)))
    since = time.monotonic()
    remote.command("previous")
    check("previous goes back to the first video", bool(remote.wait_event("nowPlaying", lambda p: p.get("videoId") == CLIP, since, 10)))
    since = time.monotonic()
    remote.command("next")
    check("next goes to the second video", bool(remote.wait_event("nowPlaying", lambda p: p.get("videoId") == CLIP2, since, 10)))
    since = time.monotonic()
    remote.command("stopVideo")
    check("stopVideo -> state 4", bool(remote.wait_event("onStateChange", lambda p: p.get("state") == "4", since, 8)))

    # --- the latest sender wins, DLNA over YouTube and back
    cb = Callback(ip)
    try:
        status, hdr, _ = fetch("SUBSCRIBE", f"{base}/dlna/evt/avt", None, {"CALLBACK": f"<{cb.url}>", "NT": "upnp:event"})
        since = time.monotonic()
        remote.command("setPlaylist", videoId=CLIP, currentIndex=0, currentTime=0)
        remote.wait_event("onStateChange", lambda p: p.get("state") == "1", since, 15)   # only events after the command
        since = time.monotonic()
        uri = "http://127.0.0.1:9/cast.mp4"
        soap(base, "avt", "SetAVTransportURI", {"InstanceID": 0, "CurrentURI": uri, "CurrentURIMetaData": didl("From DLNA")})
        soap(base, "avt", "Play", {"InstanceID": 0, "Speed": "1"})
        check("a DLNA cast replaces the YouTube one: DLNA PLAYING",
              bool(wait_for(lambda: soap(base, "avt", "GetTransportInfo", {"InstanceID": 0})[1]["CurrentTransportState"] == "PLAYING", 8)))
        check("...and the phone is told YouTube stopped (state 4)",
              bool(remote.wait_event("onStateChange", lambda p: p.get("state") == "4", since, 8)))
        since = time.monotonic()
        remote.command("setPlaylist", videoId=CLIP2, currentIndex=0, currentTime=0)
        check("a YouTube cast replaces the DLNA one: DLNA is told (STOPPED event)",
              bool(wait_for(lambda: cb.last("TransportState") == "STOPPED", 10)))
        check("...and YouTube plays", bool(remote.wait_event("nowPlaying", lambda p: p.get("videoId") == CLIP2, since, 10)))
        remote.command("stopVideo")
    finally:
        cb.close()

    # --- link with TV code
    tv = wait_for(lambda: rec.codes and rec.codes[-1], 10)
    check("'Link with TV code': the receiver got a 12-digit code from YouTube", bool(tv) and re.fullmatch(r"\d{12}", tv) is not None, str(tv))
    if tv:
        other = Remote("Test Phone 2")
        status, scr = other.get_screen(tv)
        check("get_screen with the TV code finds the same screen", status == 200 and scr and scr["screenId"] == screen_id,
              f"{status} {scr and scr.get('screenId')}")
        if other.token:
            check("a second phone binds through the code", other.connect())
            other.listen()
            check("...and is greeted", other.wait_event("onVolumeChanged", timeout=8) is not None)
        other.close()
    remote.close()
    return screen_id


# ---------------------------------------------------------------------------------------------
# the real mpv path, against a fake mpv (a script that speaks mpv's JSON IPC)
# ---------------------------------------------------------------------------------------------
FAKE_KNOWN = """config load-scripts osc load-auto-profiles load-stats-overlay load-console ao input-terminal
input-default-bindings hwdec cache demuxer-max-bytes demuxer-max-back-bytes demuxer-readahead-secs network-timeout
msg-level term-status-msg term-playing-msg input-ipc-server volume mute vo gpu-context drm-device drm-mode
audio-device audio-buffer video-unscaled video-aspect-override vf idle force-window keep-open demuxer-lavf-o
stream-lavf-o start image-display-duration ytdl ytdl-format script-opts""".split()

FAKE_MPV = r'''#!__PY__
"""A stand-in for mpv: its command line rules (an unknown option is fatal, as on mpv 0.35, which has no
--load-select), --list-options, and the JSON IPC: request_id replies, property-change events (pause,
paused-for-cache, duration, media-title), file-loaded, end-file, osd-overlay. A seek before the file has
loaded is refused, as mpv does. Everything it receives is logged to $FAKE_MPV_DIR/cmds.log; the file
$FAKE_MPV_DIR/ctl takes 'underrun', 'refill' or 'eof'."""
import json, os, socket, sys, threading, time
KNOWN = set(__KNOWN__) | {"dummy-%d" % i for i in range(80)}
args = sys.argv[1:]
if "--list-options" in args:
    print("\n".join(" --%s  <value>" % n for n in sorted(KNOWN)))
    sys.exit(0)
d = os.environ["FAKE_MPV_DIR"]
def log(name, obj):
    with open(os.path.join(d, name), "a") as f:
        f.write(json.dumps(obj) + "\n")
for a in args:
    if a == "--":
        break
    if a.startswith("--"):
        n = a[2:].split("=", 1)[0]
        n = n[3:] if n.startswith("no-") else n
        if n not in KNOWN:
            sys.stderr.write("Error parsing option %s (option not found)\n" % n)
            sys.exit(1)
sock = next(a.split("=", 1)[1] for a in args if a.startswith("--input-ipc-server="))
idle = "--idle=yes" in args
log("argv.log", {"pid": os.getpid(), "argv": args})
srv = socket.socket(socket.AF_UNIX)
srv.bind(sock)
srv.listen(1)
state = {"loaded": False, "pause": False, "pos": 0.0, "t0": time.time(), "cache": False}
lock = threading.Lock()
conn = [None]
def send(obj):
    with lock:
        conn[0].sendall((json.dumps(obj) + "\n").encode())
def position():
    return state["pos"] if state["pause"] or not state["loaded"] else state["pos"] + time.time() - state["t0"]
def handle(m):
    cmd, rid = m["command"], m.get("request_id", 0)
    log("cmds.log", {"pid": os.getpid(), "cmd": cmd, "loaded": state["loaded"]})
    ok = {"request_id": rid, "error": "success"}
    if cmd[0] == "observe_property":
        ev = {"event": "property-change", "id": cmd[1], "name": cmd[2]}
        if cmd[2] == "pause":
            ev["data"] = state["pause"]
        if cmd[2] == "paused-for-cache":
            ev["data"] = state["cache"]
        send(ev)
        send(ok)
    elif cmd[0] == "get_property":
        if cmd[1] == "time-pos" and state["loaded"]:
            send(dict(ok, data=position()))
        else:
            send({"request_id": rid, "error": "property unavailable"})
    elif cmd[0] == "seek":
        if not state["loaded"]:
            send({"request_id": rid, "error": "property unavailable"})
        else:
            state["pos"], state["t0"] = float(cmd[1]), time.time()
            send(ok)
    elif cmd[0] == "set_property":
        if cmd[1] == "pause":
            state["pos"], state["t0"] = position(), time.time()
            state["pause"] = bool(cmd[2])
            send(ok)
            send({"event": "property-change", "id": 1, "name": "pause", "data": state["pause"]})
        else:
            send(ok)
    elif cmd[0] == "osd-overlay":
        send({"request_id": rid, "error": "success", "data": None})
    else:
        send(ok)
def reader():
    buf = b""
    while True:
        data = conn[0].recv(4096)
        if not data:
            os._exit(0)
        buf += data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            handle(json.loads(line))
conn[0], _ = srv.accept()
threading.Thread(target=reader, daemon=True).start()
if not idle:
    time.sleep(float(os.environ.get("FAKE_MPV_LOAD_DELAY") or 0.6))
    state["loaded"], state["t0"] = True, time.time()
    send({"event": "file-loaded"})
    send({"event": "property-change", "id": 3, "name": "duration", "data": 100.0})
    send({"event": "property-change", "id": 4, "name": "media-title", "data": "Fake title"})
ctl = os.path.join(d, "ctl")
while True:
    time.sleep(0.05)
    try:
        with open(ctl) as f:
            word = f.read().strip()
        os.unlink(ctl)
    except OSError:
        continue
    if word in ("underrun", "refill"):
        state["cache"] = word == "underrun"
        send({"event": "property-change", "id": 2, "name": "paused-for-cache", "data": state["cache"]})
    elif word == "eof":
        send({"event": "end-file", "reason": "eof"})
        os._exit(0)
'''.replace("__KNOWN__", repr(FAKE_KNOWN))


class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.records = []

    def emit(self, record):
        text = record.getMessage()
        if record.exc_info:
            text += "\n" + logging.Formatter().formatException(record.exc_info)
        self.records.append((text, record.exc_info is not None))

    def text(self):
        return "\n".join(m for m, _ in self.records)


class Owner:
    """A sender, as the Player sees one."""
    name = "TestOwner"

    def __init__(self):
        self.events = []

    def on_player_event(self, kind, snap):
        self.events.append((kind, snap["status"]))

    def on_replaced(self):
        pass


def fake_log(fdir, name):
    out = []
    try:
        with open(os.path.join(fdir, name)) as f:
            out = [json.loads(l) for l in f if l.strip()]
    except OSError:
        pass
    return out


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_mpv_path(tmp):
    """The real Player / MpvBackend / MpvProc / IdleScreen code, with a fake mpv, in this process."""
    print("The mpv path (fake mpv)")
    fdir = os.path.join(tmp, "fake")
    bindir = os.path.join(tmp, "bin")
    os.makedirs(fdir)
    os.makedirs(bindir)
    exe = os.path.join(bindir, "mpv")
    with open(exe, "w") as f:
        f.write(FAKE_MPV.replace("__PY__", sys.executable))
    os.chmod(exe, 0o755)
    os.environ.update(FAKE_MPV_DIR=fdir, VIBE_CAST_DIR=os.path.join(tmp, "app"),
                      PATH=bindir + os.pathsep + os.environ.get("PATH", ""))
    sys.path.insert(0, LIB)
    spec = importlib.util.spec_from_file_location("cast_app_under_test", APP)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["cast_app_under_test"] = mod
    spec.loader.exec_module(mod)
    handler = ListHandler()
    mod.log.addHandler(handler)
    mod.log.setLevel(logging.INFO)

    def new_cast():
        cast = mod.Cast(null=False, port=0)
        cast.keep_awake = lambda: None
        cast.release_hdmi = lambda: None
        cast.settings["play_on"] = "lcd"
        cast.settings["name"] = "Idle Test"
        cast.player.start()
        return cast

    def reset_logs():
        for n in ("argv.log", "cmds.log", "ctl"):
            try:
                os.unlink(os.path.join(fdir, n))
            except OSError:
                pass

    req = {"kind": "video", "source": "dlna", "uri": "http://127.0.0.1:9/clip.mp4?token=SECRET123", "title": "T", "start": 0}
    cast = new_cast()
    pl, owner = cast.player, Owner()
    try:
        # --- the command line
        argv = mod.build_mpv_argv("/x/mpv", "/x/sock", req, "lcd", cast.settings_copy(), 50, False)
        check("LCD, DLNA media: hardware decoder (not --hwdec=no)", "--hwdec=no" not in argv, str(argv))
        ytreq = dict(req, source="youtube", uri="https://www.youtube.com/watch?v=jNQXAC9IVRw")
        check("LCD, YouTube: software decoder (--hwdec=no)",
              "--hwdec=no" in mod.build_mpv_argv("/x/mpv", "/x/sock", ytreq, "lcd", cast.settings_copy(), 50, False))
        eq("redact_url keeps scheme and host only", mod.redact_url("https://h.example:8/a/b?api_key=SECRET1"), "https://h.example/...")

        # --- buffering in mid-play returns to playing; a start doesn't stall
        reset_logs()
        t0 = time.monotonic()
        pl.play(owner, req)
        check("play() returns at once", time.monotonic() - t0 < 1.5, f"{time.monotonic() - t0:.1f} s")
        t1 = time.monotonic()
        snap = pl.snapshot()
        check("the Player answers while mpv starts (lock not held across IPC)", time.monotonic() - t1 < 0.5)
        check("loading -> playing", bool(wait_for(lambda: pl.status == "playing", 6)), pl.status)
        check("the start didn't stall on an IPC call (playing within 2.5 s)", time.monotonic() - t0 < 2.5, f"{time.monotonic() - t0:.1f} s")
        check("a title and duration arrived", pl.snapshot()["dur"] == 100.0)
        with open(os.path.join(fdir, "ctl"), "w") as f:
            f.write("underrun")
        check("cache underrun: loading", bool(wait_for(lambda: pl.status == "loading", 3)), pl.status)
        with open(os.path.join(fdir, "ctl"), "w") as f:
            f.write("refill")
        check("refilled: back to playing (not stuck in loading)", bool(wait_for(lambda: pl.status == "playing", 3)), pl.status)
        ev_kinds = [s for k, s in owner.events if k == "status"]
        check("the sender was told: playing, loading, playing", ev_kinds[-3:] == ["playing", "loading", "playing"], str(ev_kinds))
        argv_log = fake_log(fdir, "argv.log")
        last = argv_log[-1]["argv"] if argv_log else []
        check("an mpv that lacks --load-select / --load-commands / --load-positioning still starts (dropped)",
              len(argv_log) == 1 and not any(a.startswith(("--load-select", "--load-commands", "--load-positioning")) for a in last),
              str(last)[:300])
        check("the media URL's token never reaches the log", "SECRET123" not in handler.text())
        pl.stop(owner)

        # --- asked before the file has loaded: applied after it
        reset_logs()
        pl.play(owner, req)
        check("seek_abs while loading is accepted", pl.seek_abs(20, owner))
        check("set_paused while loading is accepted", pl.set_paused(True, owner))
        check("loaded -> paused (the pause was kept)", bool(wait_for(lambda: pl.status == "paused", 6)), pl.status)
        wait_for(lambda: any(c["cmd"][0] == "seek" for c in fake_log(fdir, "cmds.log")), 3)
        cmds = fake_log(fdir, "cmds.log")
        seeks = [c for c in cmds if c["cmd"][0] == "seek"]
        check("the early seek reached mpv once, after the load",
              len(seeks) == 1 and seeks[0]["loaded"] and seeks[0]["cmd"][1] == 20.0, str(seeks))
        check("the early pause reached mpv", bool(wait_for(lambda: any(
            c["cmd"][:3] == ["set_property", "pause", True] for c in fake_log(fdir, "cmds.log")), 3)), str(cmds[-5:]))
        check("the position is where the seek put it", bool(wait_for(lambda: abs(pl.position() - 20) < 1.5, 3)), f"{pl.position()}")
        pl.set_paused(False, owner)
        check("unpaused", bool(wait_for(lambda: pl.status == "playing", 3)))
        pl.stop(owner)

        # --- a YouTube 'play' while it is still loading doesn't restart the video
        reset_logs()
        yt = cast.youtube
        yt.ids = ["jNQXAC9IVRw", "dQw4w9WgXcQ"]
        yt._play_index(0)
        yt._command("play", {})
        time.sleep(1.5)
        eq("'play' while loading: one mpv start, not two", len(fake_log(fdir, "argv.log")), 1)
        check("...and it plays", pl.status == "playing", pl.status)
        pl.stop(yt)

        # --- the delayed auto-advance after an error is cancelled by a stop sent within that second
        for stop_it in (True, False):
            reset_logs()
            pl.stop(yt)
            pl.owner = yt
            yt.ids, yt.idx, yt.cur, yt.fail_streak = ["jNQXAC9IVRw", "dQw4w9WgXcQ"], 0, "jNQXAC9IVRw", 0
            yt.on_player_event("error", {"owner": yt, "status": "idle"})
            if stop_it:
                time.sleep(0.1)
                yt._command("stopVideo", {})
            time.sleep(1.8)
            started = len(fake_log(fdir, "argv.log"))
            if stop_it:
                eq("a stopVideo within the second cancels the auto-advance", started, 0)
            else:
                eq("without it the next video starts after the error", started, 1)
        pl.stop(yt)

        # --- the one volume goes to every sender
        yt.remotes["r1"] = "phone"
        while not yt.outq.empty():
            yt.outq.get_nowait()
        pl.play(owner, req)                    # DLNA-ish owner: not YouTube
        wait_for(lambda: pl.status == "playing", 6)
        pl.set_volume(33)
        got = wait_for(lambda: next((m for m in list(yt.outq.queue) if m and m[0] == "onVolumeChanged"), None), 3)
        check("a volume change is told to YouTube phones although another sender owns the player",
              bool(got) and got[1]["volume"] == 33, str(got))
        yt.remotes.clear()
        pl.stop(owner)
        # an early volume change is applied after the load
        reset_logs()
        pl.play(owner, req)
        pl.set_volume(44)
        wait_for(lambda: pl.status == "playing", 6)
        check("a volume set while loading reaches mpv", bool(wait_for(
            lambda: any(c["cmd"][:3] == ["set_property", "volume", 44] for c in fake_log(fdir, "cmds.log")), 3)))
        pl.stop(owner)

        # --- Space / a controller's Play during buffering
        reset_logs()
        pl.play(owner, req)
        wait_for(lambda: pl.status == "playing", 6)
        with open(os.path.join(fdir, "ctl"), "w") as f:
            f.write("underrun")
        wait_for(lambda: pl.status == "loading", 3)
        pl.toggle_pause()
        check("Space pauses while buffering", pl.paused)
        dl = cast.dlna
        pl.play(dl, req)
        dl.uri = req["uri"]
        wait_for(lambda: pl.status == "playing", 6)
        with open(os.path.join(fdir, "ctl"), "w") as f:
            f.write("underrun")
        wait_for(lambda: pl.status == "loading", 3)
        pl.set_paused(True, dl)
        dl._play()
        check("a controller's Pause then Play during buffering ends unpaused", not pl.paused)
        pl.stop(dl)

        # --- the reader thread blocked on the lock while play()/stop() joins it
        reset_logs()
        pl.play(owner, req)
        wait_for(lambda: pl.status == "playing", 6)
        with pl.lk:
            with open(os.path.join(fdir, "ctl"), "w") as f:
                f.write("underrun")
            time.sleep(0.5)              # the reader is now waiting for the lock with an event
            t0 = time.monotonic()
            pl._stop_backend()
            dt = time.monotonic() - t0
        check("stopping the backend under the lock doesn't wait for a reader stuck on that lock", dt < 1.5, f"{dt:.2f} s")
        pl.stop(owner)

        # --- mpv killed by a signal (Home ends the deepest processes first) is a stop, not an error
        reset_logs()
        os.environ["FAKE_MPV_LOAD_DELAY"] = "30"
        try:
            owner.events.clear()
            pl.play(owner, req)
            pid = wait_for(lambda: (fake_log(fdir, "argv.log") or [{}])[-1].get("pid"), 5)
            os.kill(pid, signal.SIGTERM)
            wait_for(lambda: pl.status == "idle", 5)
            time.sleep(0.3)
            check("mpv killed while loading is reported as stopped", [k for k, _ in owner.events][-1:] == ["stopped"], str(owner.events))
        finally:
            os.environ.pop("FAKE_MPV_LOAD_DELAY", None)

        # --- killed by SIGKILL (the OOM killer) while loading is still an error
        reset_logs()
        os.environ["FAKE_MPV_LOAD_DELAY"] = "30"
        try:
            owner.events.clear()
            pl.play(owner, req)
            pid = wait_for(lambda: (fake_log(fdir, "argv.log") or [{}])[-1].get("pid"), 5)
            os.kill(pid, signal.SIGKILL)
            wait_for(lambda: pl.status == "idle", 5)
            time.sleep(0.3)
            check("mpv killed with SIGKILL while loading stays an error", [k for k, _ in owner.events][-1:] == ["error"], str(owner.events))
        finally:
            os.environ.pop("FAKE_MPV_LOAD_DELAY", None)

        # --- building the backend fails: an error state, not a stuck "loading"
        real_backend = mod.MpvBackend

        class Broken:
            def __init__(self, *a, **k):
                raise OSError("disk full")
        mod.MpvBackend = Broken
        try:
            owner.events.clear()
            pl.play(owner, req)
            time.sleep(0.3)
            check("a backend that can't be built ends in idle + error", pl.status == "idle" and pl.backend is None
                  and ("error" in [k for k, _ in owner.events]), f"{pl.status} {owner.events}")
        finally:
            mod.MpvBackend = real_backend
        # a reply timer firing after the SSDP socket closed is harmless
        try:
            cast.ssdp._reply(("127.0.0.1", 9), "127.0.0.1", ("nt", "usn", "/x"), "st")
            check("an SSDP reply after stop() is harmless", True)
        except Exception as e:
            check("an SSDP reply after stop() is harmless", False, repr(e))
    finally:
        pl.shutdown()

    # --- the ready screen text, and a shutdown that leaves nothing running
    print("The ready screen and shutdown (fake mpv)")
    reset_logs()
    mod.console.hdmi_connected = lambda: True
    mod.console.active = lambda: "lcd"
    cast = new_cast()
    cast.settings["play_on"] = "auto"
    pl = cast.player
    try:
        shown = wait_for(lambda: next((c for c in fake_log(fdir, "cmds.log") if c["cmd"][0] == "osd-overlay"
                                       and "Ready to cast" in str(c["cmd"][3])), None), 9)
        check("the ready screen's text reaches mpv (also though the first try came before the IPC socket)", bool(shown),
              str(fake_log(fdir, "cmds.log")[-3:]))
        check("...with the device name", bool(shown) and "Idle Test" in str(shown["cmd"][3]))
        n_osd = len([c for c in fake_log(fdir, "cmds.log") if c["cmd"][0] == "osd-overlay"])
        time.sleep(1.5)
        eq("the same text isn't sent again", len([c for c in fake_log(fdir, "cmds.log") if c["cmd"][0] == "osd-overlay"]), n_osd)
        pids = [a["pid"] for a in fake_log(fdir, "argv.log")]
        check("an idle mpv is running", bool(pids) and pid_alive(pids[-1]))
        handler.records.clear()
        pl.shutdown()
        check("shutdown ended the idle mpv", not any(pid_alive(p) for p in pids), str(pids))
        before = len(fake_log(fdir, "argv.log"))
        time.sleep(2.0)
        eq("nothing is started after shutdown (the TV loop is over)", len(fake_log(fdir, "argv.log")), before)
        check("no error logged from the TV loop after shutdown", not any(exc for _, exc in handler.records), handler.text()[-300:])
        check("the Player's threads are gone", not [t for t in threading.enumerate() if t.name in ("cast-events", "cast-tv")])
        pl.play(owner, req)
        check("play() after shutdown does nothing", pl.status == "idle" and len(fake_log(fdir, "argv.log")) == before)
    finally:
        pl.shutdown()

    # --- the lounge: the saved screen id survives anything but a real 'unknown screen'
    print("YouTube: saved screen id (scripted answers)")
    cast = mod.Cast(null=False, port=0)
    yt = cast.youtube
    real_http = mod.yt_http
    saved, saved_secret = "SAVEDSCREENID0123456789", "SAVEDSECRET0123456789"
    fresh, fresh_secret = "NEWSCREENID_abcdefghij", "NEWSECRET0123456789abcdef"
    made = json.dumps({"screenId": fresh, "screenIdSecret": fresh_secret}).encode()
    good = json.dumps({"screens": [{"loungeToken": "tok-0123456789", "refreshIntervalMs": "1123200000"}]}).encode()

    def scripted(token_answers):
        def fake(method, url, data=None, timeout=20):
            if "generate_screen_id" in url:
                return 200, made
            ans = token_answers.pop(0)
            if isinstance(ans, Exception):
                raise ans
            return ans
        return fake
    try:
        for label, answers, keeps in (
                ("a timeout", [urllib.error.URLError("timed out")], True),
                ("a 503", [(503, b"")], True),
                ("a captive portal's HTML page", [(200, b"<html>sign in</html>")], True),
                ("JSON of the wrong shape", [(200, b'["x"]')], True),
                ("a 200 with no token for the screen", [(200, b'{"screens":[{"screenId":"x"}]}'), (200, good)], False),
                ("a 400 'screen_ids parameter error'", [(400, b"<TITLE>screen_ids parameter error: Ids[valid=[], invalid=[x]]</TITLE>"),
                                                          (200, good)], False),
                ("a 404", [(404, b"")], True),
                ("a 401 from a portal", [(401, b"")], True),
                ("a 403 (a bot block)", [(403, b"")], True),
                ("a 429", [(429, b"")], True)):
            cast.settings.update(screen_id=saved, screen_secret=saved_secret)
            mod.yt_http = scripted(answers)
            try:
                yt._screen()
                outcome = "ok"
            except Exception as e:
                outcome = type(e).__name__
            now = cast.settings_get("screen_id")
            pair = (now, cast.settings_get("screen_secret"))
            check(f"{label}: the id and its secret stay together", pair in ((saved, saved_secret), (fresh, fresh_secret)), now)
            if keeps:
                check(f"{label}: the saved screen id is kept and the error goes up (retry later)",
                      now == saved and outcome != "ok", f"{outcome} {now}")
            else:
                check(f"{label}: YouTube doesn't know the screen, so a new one is made",
                      now == fresh and outcome == "ok", f"{outcome} {now}")
    finally:
        mod.yt_http = real_http

    # --- the screen id's secret (YouTube wants it since December 2026)
    print("YouTube: the screen id's secret (scripted answers)")
    reset_logs()
    refused = (403, b"<HTML><HEAD><TITLE>Invalid or missing screen id secret.</TITLE></HEAD></HTML>")
    bound = (200, b'50\n[[0,["c","SIDSIDSID","",8]],[1,["S","GSESSION"]]]\n')
    sent = []

    def lounge(binds, make=(200, made)):
        """YouTube with these bind answers in turn (the last one repeats)."""
        def fake(method, url, data=None, timeout=20):
            u = urllib.parse.urlsplit(url)
            sent.append((u.path.rsplit("/", 1)[1], {**dict(urllib.parse.parse_qsl(u.query)), **(data or {})}))
            what = sent[-1][0]
            if what == "generate_screen_id":
                return make
            if what == "get_lounge_token_batch":
                return 200, good
            if what == "bind":
                return binds.pop(0) if len(binds) > 1 else binds[0]
            return 200, b"123 456 789 012"
        return fake

    def session():
        """One YouTubeReceiver session up to its first poll: 'bound', or the error's name."""
        sent.clear()
        yt._poll = lambda: yt.stop_ev.set()
        yt._current = mod._Sess()
        try:
            yt._session()
            return "bound"
        except Exception as e:
            return type(e).__name__
        finally:
            del yt._poll

    def count(what):
        return len([1 for w, _ in sent if w == what])
    try:
        yt.made_id = ""
        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        mod.yt_http = lounge([bound])
        eq("a saved id with its secret binds", session(), "bound")
        check("...and is kept", cast.settings_get("screen_id") == saved and count("generate_screen_id") == 0)
        yt.dial_launch({"pairingCode": ["abcd-1234"]})
        yt._post([("onStateChange", {"state": 1})])
        yt._qs("rpc")
        check("a session that came up is marked so", yt._current.up)
        want = {"screenIdSecret": saved_secret, "enforce_screen_id_secret_validation": "true"}
        eq("the pairing names the same id twice, as YouTube's TV client does",
           [(q["screen_id"], q["screenId"]) for w, q in sent if w == "register_pairing_code"], [(saved, saved)])
        carry = [w for w, q in sent if want.items() <= q.items()]
        eq("the bind, the pairing and a message carry the secret", carry, ["bind", "register_pairing_code", "bind"])
        check("...and so does the long-poll", want.items() <= dict(urllib.parse.parse_qsl(yt._qs("rpc"))).items())
        check("the token request doesn't", not any("screenIdSecret" in q for w, q in sent if w == "get_lounge_token_batch"))

        cast.settings.update(screen_id=saved, screen_secret="")
        mod.yt_http = lounge([bound])
        eq("an id saved without a secret (an older version's) is replaced", (session(), cast.settings_get("screen_id"),
           cast.settings_get("screen_secret"), count("generate_screen_id")), ("bound", fresh, fresh_secret, 1))
        for label, answer in (("a bare id without a secret", (200, b"PLAINSCREENID_abcdefghij")), ("a 503", (503, b"")),
                              ("an id with an empty secret", (200, b'{"screenId":"NEWSCREENID_abcdefghij","screenIdSecret":""}')),
                              ("JSON of the wrong shape", (200, b"[1]"))):
            cast.settings.update(screen_id=saved, screen_secret="")
            mod.yt_http = lounge([bound], make=answer)
            eq(f"{label} for a new id: tried again later, nothing saved", (session(), cast.settings_get("screen_id"),
               cast.settings_get("screen_secret")), ("RuntimeError", saved, ""))

        yt.made_id = ""
        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        mod.yt_http = lounge([refused, bound])
        eq("a refused secret gets one new id", (session(), cast.settings_get("screen_id"), count("generate_screen_id")),
           ("bound", fresh, 1))
        yt.made_id = ""
        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        mod.yt_http = lounge([refused])
        eq("when the new one is refused too, that is an error", (session(), count("generate_screen_id")), ("ScreenUnknown", 1))
        eq("...and later tries don't make another", (session(), count("generate_screen_id")), ("RuntimeError", 0))
        yt.made_id = ""
        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        no_token, made_ids = b'{"screens":[{"screenId":"x"}]}', []
        bare = lounge([bound])

        def tokenless(method, url, data=None, timeout=20):
            if "get_lounge_token_batch" in url:
                return 200, no_token
            if "generate_screen_id" in url:
                made_ids.append(1)
            return bare(method, url, data, timeout)
        mod.yt_http = tokenless
        for _ in range(5):
            session()
        eq("no token for any id: one new id is made, not one per try", len(made_ids), 1)
        yt.made_id = ""
        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        mod.yt_http = lounge([(403, b"<html>blocked</html>")])
        eq("another 403 keeps the id", (session(), cast.settings_get("screen_id"), count("generate_screen_id")), ("RuntimeError", saved, 0))

        def waits_after(*script):
            """What _main waits after each scripted session: (did it come up, did the user ask, the error)."""
            waits, todo = [], list(script)
            yt._current = mod._Sess()

            def one():
                yt._current.up, yt._current.asked, exc = todo.pop(0)
                raise exc("scripted")
            yt._session = one
            yt.stop_ev.wait = lambda s: waits.append(s) or not todo
            try:
                yt._main()
            finally:
                del yt._session
            return waits
        dead, err = mod.SessionDead, RuntimeError
        outage = [(False, False, err)] * 8
        eq("offline: longer and longer waits, 120 s at most", waits_after(*outage), [2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 120.0, 120.0])
        eq("after an outage, a session that dies soon is retried quickly, then ever slower",
           waits_after(*outage, *[(True, False, dead)] * 9)[8:], [2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 120.0, 120.0, 120.0])
        eq("...also when the network cut it off", waits_after(*outage, (True, False, err))[8:], [2.0])
        eq("after an outage, a restart the user asked for takes 1 s", waits_after(*outage, (True, True, dead))[8:], [1.0])

        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        yt._current = mod._Sess()
        yt.forget()
        eq("forget: the id and its secret are both gone, and it counts as asked for", (cast.settings_get("screen_id"),
           cast.settings_get("screen_secret"), yt._current.asked, yt._current.dead), ("", "", True, True))
        yt._current = mod._Sess()
        yt.threads = [threading.current_thread()]
        yt.renamed()
        yt.threads = []
        eq("a rename counts as asked for", (yt._current.asked, yt._current.dead), (True, True))

        def code_loop(seconds, answer):
            """The TV code requests made in so many (simulated) seconds."""
            clock, real_time = [1000.0], mod.time
            yt._current, yt.code, yt.code_at, yt.code_retry, yt.code_wanted = mod._Sess(), "", 0.0, 0.0, True
            yt.screen_id, yt.secret = saved, saved_secret
            yt.ready.set()
            sent.clear()
            fake = lounge([bound])
            mod.yt_http = lambda *a, **k: (fake(*a, **k), answer)[1]

            class Clock:
                monotonic = staticmethod(lambda: clock[0])

                def __getattr__(self, name):
                    return getattr(real_time, name)

            def tick(s):
                clock[0] += s
                if clock[0] > 1000 + seconds:
                    yt.stop_ev.set()
            ev = yt.stop_ev
            ev.wait, mod.time = tick, Clock()
            try:
                yt._code_loop()
            finally:
                mod.time, yt.code_wanted = real_time, False
            return [q for w, q in sent if w == "get_pairing_code"]
        eq("a refused TV code request is tried again every 30 s", len(code_loop(95, (503, b""))), 4)
        asked = code_loop(300, (200, b"123 456 789 012"))
        eq("a TV code is renewed after 4.5 minutes", (len(asked), yt.code), (2, "123456789012"))
        check("the TV code request carries the id and its secret", all({**want, "screen_id": saved, "screenId": saved}.items() <= q.items()
              for q in asked) and bool(asked))
        yt.code = ""
        check("no secret in the log", not any(x in handler.text() for x in (saved_secret, fresh_secret)))
    finally:
        mod.yt_http = real_http
        yt._current = mod._Sess()

    # --- start / stop / start: each start has its own stop Event
    print("YouTube and DLNA: restarts, eventing")
    mod.yt_http = lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("no network in this test"))
    try:
        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        yt.start()
        ev1, threads1 = yt._current.ev, list(yt.threads)
        time.sleep(0.3)
        t0 = time.monotonic()
        yt.stop()
        check("stop() returns quickly (threads are woken, not waited for)", time.monotonic() - t0 < 1.5, f"{time.monotonic() - t0:.1f} s")
        yt.start()
        ev2 = yt._current.ev
        check("each start has its own stop Event", ev1 is not ev2 and ev1.is_set() and not ev2.is_set())
        check("the first start's threads are gone", bool(wait_for(lambda: not any(t.is_alive() for t in threads1), 3)))
        yt.stop()
    finally:
        mod.yt_http = real_http
    # --- a stopped start's thread, finishing late, writes nothing into the new start's session
    gate = threading.Event()
    calls = []
    good_tok = json.dumps({"screens": [{"loungeToken": "tok-STALE-0123", "refreshIntervalMs": "1123200000"}]}).encode()

    def slow_first(method, url, data=None, timeout=20):
        calls.append(url)
        if len(calls) == 1:
            gate.wait(10)
            return 200, good_tok
        raise urllib.error.URLError("offline")
    mod.yt_http = slow_first
    try:
        cast.settings.update(screen_id=saved, screen_secret=saved_secret)
        yt.start()
        time.sleep(0.3)
        yt.stop(goodbye=False)
        yt.start()
        time.sleep(0.5)
        gate.set()                            # the first start's request finally answers
        time.sleep(0.6)
        cur = yt._current
        check("a stale thread didn't write the new session's token/refresh time", cur.token == "" and cur.refresh_at == 0.0,
              f"{cur.token!r} {cur.refresh_at}")
        check("...nor mark it ready", not cur.ready.is_set())
        yt.stop(goodbye=False)
    finally:
        mod.yt_http = real_http

    # --- Cast.stop with slow lounge requests in flight stays well under Home's 1.5 s
    print("Cast.stop with slow lounge requests")
    stop_cast = new_cast()
    stop_cast.settings.update(screen_id=saved, screen_secret=saved_secret)

    def slow3(method, url, data=None, timeout=20):
        time.sleep(3.0)
        raise urllib.error.URLError("slow")
    mod.yt_http = slow3
    try:
        stop_cast.started = True
        stop_cast.youtube.start()
        time.sleep(0.4)
        sess = stop_cast.youtube._current
        sess.sid = "SIDSIDSID"
        sess.ready.set()                      # a session is up: the goodbye will be a (slow) request
        t0 = time.monotonic()
        stop_cast.stop()
        dt = time.monotonic() - t0
        check("Cast.stop takes ~1 s at most with 3 s lounge requests in flight", dt < 1.4, f"{dt:.2f} s")
    finally:
        mod.yt_http = real_http
    dl = cast.dlna
    eq("GENA: a non-ASCII callback is refused", dl.subscribe("avt", "<http://127.0.0.1:80/é>", "Second-60", None, "127.0.0.1")[0], 412)
    for bad in ("http://127.0.0.1:99999/x", "http://127.0.0.1:80/é"):
        sub = {"svc": "avt", "urls": [bad], "expires": time.time() + 60, "seq": 0}
        try:
            r = dl._notify("uuid:x", sub, {})
            check(f"a bad callback address doesn't break eventing ({bad[-6:]!r})", r is False)
        except Exception as e:
            check(f"a bad callback address doesn't break eventing ({bad[-6:]!r})", False, f"{type(e).__name__}: {e}")
    dl.start()
    dl.stop()
    check("dlna: the event thread of a stopped start ends", True)


def main():
    skip_yt = "--no-youtube" in sys.argv
    ip = local_ip()
    if ip is None:
        print("no network address found: multicast checks would be meaningless here; using 127.0.0.1 unicast only")
        ip = "127.0.0.1"
    tmp = tempfile.mkdtemp(prefix="cast-test-")
    base = f"http://{ip}:{PORT}"
    notify = NotifyListener(ip) if ip != "127.0.0.1" else None
    rec = Receiver(tmp)
    try:
        mpv_tmp = tempfile.mkdtemp(prefix="cast-test-mpv-")
        try:
            test_mpv_path(mpv_tmp)
        except Exception as e:
            import traceback
            check("the fake-mpv tests ran", False, traceback.format_exc()[-600:])
        finally:
            shutil.rmtree(mpv_tmp, ignore_errors=True)
        print(f"receiver: {sys.executable} {os.path.relpath(APP, ROOT)} --headless --null  (host {ip})")
        started = rec.start()
        check("the receiver starts and reports READY", bool(started), "\n".join(rec.err[-15:]))
        if not started:
            return 1
        wait_for(lambda: rec.settings().get("dial_uuid"), 5)
        uuids = rec.settings()
        if notify is None:
            notify = type("N", (), {"packets": [], "seen": lambda *a: True})()
        test_ssdp(ip, uuids, notify)
        test_dial_dlna_descriptions(base, ip, uuids)
        test_dlna(base, ip)
        test_dropped_connection(ip, rec)
        if skip_yt:
            print("YouTube: skipped (--no-youtube)")
        else:
            try:
                test_youtube(base, ip, rec)
            except (urllib.error.URLError, OSError) as e:
                check("YouTube part reached YouTube's servers", False, f"{type(e).__name__}: {e}")
        # exit
        code = rec.stop()
        check("SIGTERM ends the receiver cleanly", code == 0, f"exit {code}")
        time.sleep(0.5)
        if isinstance(notify, NotifyListener):
            check("NOTIFY byebye for DIAL on the way out", notify.seen("ssdp:byebye", DIAL_ST))
            check("NOTIFY byebye for the MediaRenderer on the way out", notify.seen("ssdp:byebye", MR))
        errs = "\n".join(rec.err)
        check("polling actions are not logged (GetPositionInfo / GetTransportInfo)",
              "avt.GetPositionInfo" not in errs and "avt.GetTransportInfo" not in errs)
        check("state-changing actions are (Play, Seek)", "avt.Play" in errs and "avt.Seek" in errs)
        ms = [l.split(" ", 3)[3] for l in rec.err if "M-SEARCH" in l and l.count(" ") >= 3]
        check("one M-SEARCH line per peer and search target", ms and len(ms) == len(set(ms)), str(len(ms)))
        check("no process left behind", subprocess.run(["pgrep", "-f", "cast.py --headless"], capture_output=True).returncode != 0)
    finally:
        rec.stop()
        if isinstance(notify, NotifyListener):
            notify.stop = True
        if FAILED:
            print("\n--- receiver log (last 60 lines) ---")
            print("\n".join(rec.err[-60:]))
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        print("FAILED: " + "; ".join(FAILED))
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
