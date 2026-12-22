"""Wi-Fi: saved networks, bringing them over from other devices, and which one to use.

NetworkManager does the connecting. This adds what a phone does on top of it:

    saved()             saved networks, each with a preference (high / normal / low)
    import_networks()   add the networks of a Windows PC or an Android phone, a one-time
                        import that tools/wifi-export.py sends over SSH
    Roamer              run by vibed: moves to a more preferred saved network when one is in
                        range (NetworkManager never leaves a working connection by itself),
                        and steps off open networks stuck behind a sign-in page
    xfinitywifi         Xfinity's open hotspot network as the last resort, signed in to by
                        vibe.portal with your Xfinity ID

Changing anything needs root (Settings and vibed run as root). Passwords never go on a
command line: new networks are written as NetworkManager keyfiles (0600) and loaded.
"""
import json
import os
import re
import subprocess
import time
import uuid as uuidlib

CONN_DIR = "/etc/NetworkManager/system-connections"

# NetworkManager's autoconnect-priority: the highest one in range wins
HIGH, NORMAL, LOW, FALLBACK = 10, 0, -10, -100
PREFERENCES = [(HIGH, "high"), (NORMAL, "normal"), (LOW, "low")]

XFINITY_SSID = b"xfinitywifi"
# The seed string keeps the project's old name on purpose: this is the ID of the NetworkManager
# profile devices already have saved. Renaming the seed would give a new ID and orphan that profile.
XFINITY_UUID = str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, "czero-os:xfinitywifi"))
ACCOUNT = "/etc/vibe/xfinity.json"        # {"user": Xfinity ID, "password": ...}, root only
MANUAL = "/run/vibe/wifi-manual"          # uuid the user picked by hand: Roamer leaves it be
# Networks whose sign-in is handled by Settings > Network > Xfinity WiFi, not by importing
XFINITY_NAMES = {b"xfinitywifi", b"XFINITY", b"Xfinity Mobile", b"CableWiFi"}

SECURITY_NAMES = {"open": "open", "psk": "WPA2", "wpa-psk": "WPA2", "sae": "WPA3", "wep": "WEP",
                  "none": "WEP", "owe": "enhanced open", "wpa-eap": "enterprise",
                  "enterprise": "enterprise"}


# nmcli -----------------------------------------------------------------------------
def _nm(*args, timeout=30, env=None):
    r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout, env=env)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip().replace("Error: ", "") or f"nmcli exit {r.returncode}")
    return r.stdout.strip()


def fields(line):
    """Split a line of `nmcli -t` output (':' between fields, '\\:' inside them)."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def ssid_text(ssid):
    return ssid.decode("utf-8", "replace") if isinstance(ssid, bytes) else str(ssid)


def security_name(sec):
    return SECURITY_NAMES.get(sec, sec)


def preference_name(priority):
    if priority <= FALLBACK:
        return "last resort"
    return min(PREFERENCES, key=lambda p: abs(p[0] - priority))[1]


def nearest_preference(priority):
    return min(PREFERENCES, key=lambda p: abs(p[0] - priority))[0]


# saved networks ----------------------------------------------------------------------
_cache = {"at": 0.0, "nets": None}


def _forget_cache():
    _cache["nets"] = None


def saved(max_age=1.0):
    """Saved Wi-Fi networks, as dicts: name, uuid, ssid (bytes), priority, auto (joins by
    itself), active, security, hidden, file. Cached for max_age seconds (menus ask often)."""
    if _cache["nets"] is not None and time.monotonic() - _cache["at"] < max_age:
        return _cache["nets"]
    out = _nm("-t", "-f", "NAME,UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY,ACTIVE,FILENAME",
              "connection", "show")
    nets = []
    for line in out.splitlines():
        f = fields(line)
        if len(f) < 7 or f[2] not in ("802-11-wireless", "wifi"):
            continue
        name, uid, _, auto, prio, active, path = f[:7]
        net = {"name": name, "uuid": uid, "ssid": name.encode(), "priority": int(prio or 0),
               "auto": auto == "yes", "active": active == "yes", "security": "?",
               "hidden": False, "file": path}
        try:        # the keyfile has the real network name, which may differ from the profile's
            kf = read_keyfile(path)
            w = kf.get("wifi") or kf.get("802-11-wireless") or {}
            if "ssid" in w:
                net["ssid"] = _ssid_from_keyfile(w["ssid"])
            net["hidden"] = w.get("hidden") == "true"
            s = kf.get("wifi-security") or kf.get("802-11-wireless-security")
            net["security"] = s.get("key-mgmt", "?") if s else "open"
        except OSError:
            pass
        nets.append(net)
    unread = {n["uuid"]: n for n in nets if n["security"] == "?"}
    if unread:      # not root (vibe-ctl wifi list as a user): keyfiles are 0600, ask NM instead
        out = _nm("-t", "-f", "connection.uuid,802-11-wireless.hidden,802-11-wireless-security.key-mgmt",
                  "connection", "show", *unread)
        for block in out.split("\n\n"):
            f = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
            net = unread.get(f.get("connection.uuid"))
            if net:
                net["hidden"] = f.get("802-11-wireless.hidden") == "yes"
                net["security"] = f.get("802-11-wireless-security.key-mgmt") or "open"
    _cache.update(at=time.monotonic(), nets=nets)
    return nets


def find(uid):
    return next((n for n in saved() if n["uuid"] == uid), None)


def active():
    """The saved network in use (or being joined), or None."""
    return next((n for n in saved() if n["active"]), None)


def device_state():
    """The Wi-Fi device's state: connected, connecting, disconnected, unavailable (radio
    off), unmanaged, or missing."""
    for line in _nm("-t", "-f", "TYPE,STATE", "device").splitlines():
        f = fields(line)
        if f[0] == "wifi":
            return f[1].split(" ")[0]
    return "missing"


def connectivity():
    """NetworkManager's view of the internet: full, portal (a sign-in page), limited, none."""
    try:
        # nmcli translates the word; the C locale keeps it the same in every language
        return _nm("networking", "connectivity", timeout=10, env=dict(os.environ, LC_ALL="C"))
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return "unknown"


def scan(rescan="auto"):
    """Networks in range: {ssid bytes: (signal %, security)}, the strongest access point of each.
    rescan="auto" scans again only if the last scan is old."""
    seen = {}
    for line in _nm("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                    "--rescan", rescan, timeout=45).splitlines():
        f = fields(line)
        if len(f) < 3 or not f[0]:
            continue            # hidden networks show without a name
        ssid, sig = f[0].encode(), int(f[1] or 0)
        if ssid not in seen or seen[ssid][0] < sig:
            seen[ssid] = (sig, f[2])
    return seen


def connect(uid, timeout=45):
    """Join a saved network now. Returns (ok, message)."""
    _forget_cache()
    try:
        _nm("--wait", str(timeout), "connection", "up", "uuid", uid, timeout=timeout + 15)
        return True, "connected"
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return False, str(e) or "timed out"


def mark_manual(uid):
    """The user chose this network by hand: Roamer won't move away while it's connected."""
    os.makedirs(os.path.dirname(MANUAL), exist_ok=True)
    with open(MANUAL, "w") as f:
        f.write(uid)


def set_preference(uid, priority):
    _nm("connection", "modify", "uuid", uid, "connection.autoconnect-priority", str(int(priority)))
    _forget_cache()


def set_auto(uid, on):
    _nm("connection", "modify", "uuid", uid, "connection.autoconnect", "yes" if on else "no")
    _forget_cache()


def forget(uid):
    _nm("connection", "delete", "uuid", uid)
    _forget_cache()


# keyfiles ------------------------------------------------------------------------------
_UNESCAPE = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


def _unescape(v):
    out, i = [], 0
    while i < len(v):
        if v[i] == "\\" and i + 1 < len(v):
            out.append(_UNESCAPE.get(v[i + 1], v[i + 1]))   # \; and friends: the character
            i += 2
        else:
            out.append(v[i])
            i += 1
    return "".join(out)


def _escape(s):
    """GKeyFile string escaping, as NetworkManager's keyfile reader undoes it. Blanks at either
    end would be trimmed, so they are escaped too."""
    s = s.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")
    body = s.strip(" ")
    if not body:
        return "\\s" * len(s)
    lead = len(s) - len(s.lstrip(" "))
    trail = len(s) - len(s.rstrip(" "))
    return "\\s" * lead + body + "\\s" * trail


def read_keyfile(path):
    """{section: {key: raw value}} of a NetworkManager keyfile."""
    data, sec = {}, None
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                sec = data.setdefault(line[1:-1], {})
            elif sec is not None and "=" in line:
                k, v = line.split("=", 1)
                sec[k.strip()] = v.strip()
    return data


def _ssid_from_keyfile(v):
    if re.fullmatch(r"(\d{1,3};)+\d{0,3}", v):        # a byte list: 72;111;109;101;
        return bytes(int(x) for x in v.split(";") if x)
    # text: NetworkManager escapes ';' as '\;' and then the keyfile escapes that '\' again
    return _unescape(v).replace("\\;", ";").encode("utf-8", "surrogateescape")


def _ssid_value(ssid):
    """An SSID as a keyfile value: readable text when that's unambiguous, else a byte list."""
    try:
        text = ssid.decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    if (text and text.isprintable() and text == text.strip() and not re.search(r"[;\\]", text)
            and not re.fullmatch(r"[\d;]+", text)):
        return text
    return ";".join(str(b) for b in ssid) + ";"


def _is_wep_key(key):
    return len(key) in (5, 13) or (len(key) in (10, 26) and re.fullmatch(r"[0-9A-Fa-f]+", key))


def keyfile(net, uid, priority=NORMAL):
    """NetworkManager keyfile text for a network dict (see import_networks)."""
    sec = net["security"]
    lines = ["[connection]", f"id={_escape(net['name'])}", f"uuid={uid}", "type=wifi"]
    if not net.get("auto", True):
        lines.append("autoconnect=false")
    if priority:
        lines.append(f"autoconnect-priority={int(priority)}")
    lines += ["", "[wifi]"]
    if net.get("mac"):
        lines.append(f"cloned-mac-address={net['mac']}")
    if net.get("hidden"):
        lines.append("hidden=true")
    lines += ["mode=infrastructure", f"ssid={_ssid_value(net['ssid'])}"]
    if sec in ("psk", "sae"):
        lines += ["", "[wifi-security]", "key-mgmt=" + ("wpa-psk" if sec == "psk" else "sae"),
                  f"psk={_escape(net['secret'])}"]
    elif sec == "wep":
        key = net["secret"]
        lines += ["", "[wifi-security]", "key-mgmt=none",
                  f"wep-key-type={1 if _is_wep_key(key) else 2}", f"wep-key0={_escape(key)}"]
    elif sec == "owe":
        lines += ["", "[wifi-security]", "key-mgmt=owe"]
    lines += ["", "[ipv4]", "method=auto", "", "[ipv6]", "addr-gen-mode=default", "method=auto",
              "", "[proxy]", ""]
    return "\n".join(lines)


def _write_keyfile(conn_dir, name, uid, text):
    os.makedirs(conn_dir, mode=0o700, exist_ok=True)
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")[:40] or "wifi"
    path = os.path.join(conn_dir, f"{base}-{uid[:8]}.nmconnection")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # NM ignores looser modes
    with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(text)
    return path


# importing ------------------------------------------------------------------------------
# A network to import is a dict: ssid (bytes), security (open / psk / sae / wep / owe /
# enterprise), secret (password or key), hidden, auto (join by itself), and optionally name.

def problem(net):
    """Why a network can't be saved, or None."""
    sec, key, ssid = net.get("security"), net.get("secret") or "", net.get("ssid") or b""
    if not ssid or len(ssid) > 32:
        return "no usable network name"
    if net.get("locked"):
        return "Windows only gave out an encrypted password"
    if sec == "enterprise":
        return "signs in with a username (WPA-Enterprise)"
    if sec == "adhoc":
        return "a device-to-device (ad hoc) network"
    if sec in ("psk", "sae"):
        if not key:
            return "no password"
        if not (re.fullmatch(r"[ -~]{8,63}", key) or re.fullmatch(r"[0-9A-Fa-f]{64}", key)):
            return "the password isn't 8-63 plain characters"
    elif sec == "wep":
        if not key or len(key) > 64:
            return "no usable WEP key"
    elif sec not in ("open", "owe"):
        return f"unknown security ({sec})"
    return None


def from_windows(xml):
    """One network from a Windows Wi-Fi profile (the XML of netsh / wlanapi)."""
    import xml.etree.ElementTree as ET
    if isinstance(xml, bytes):
        xml = xml.decode("utf-8", "replace")
    root = ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", xml))

    def node(path):
        n = root
        for part in path.split("/"):
            n = next((c for c in n if c.tag.rsplit("}", 1)[-1] == part), None)
            if n is None:
                return None
        return n

    def text(path):
        n = node(path)
        return (n.text or "").strip() if n is not None else ""

    hexname = text("SSIDConfig/SSID/hex")
    try:
        ssid = bytes.fromhex(hexname) if hexname else text("SSIDConfig/SSID/name").encode()
    except ValueError:
        ssid = text("SSIDConfig/SSID/name").encode()
    auth = text("MSM/security/authEncryption/authentication").lower()
    enc = text("MSM/security/authEncryption/encryption").lower()
    onex = text("MSM/security/authEncryption/useOneX").lower() == "true"
    transition = text("MSM/security/authEncryption/transitionMode").lower() == "true"
    if text("connectionType").upper() == "IBSS":
        sec = "adhoc"
    elif onex or auth in ("wpa", "wpa2", "wpa3", "wpa3ent", "wpa3ent192"):
        sec = "enterprise"
    elif auth in ("wpapsk", "wpa2psk"):
        sec = "psk"
    elif auth == "wpa3sae":
        sec = "psk" if transition else "sae"    # WPA2 also works on a mixed WPA2/WPA3 network
    elif auth == "owe":
        sec = "owe"
    elif auth in ("open", "shared"):
        sec = "wep" if enc == "wep" else "open"
    else:
        sec = auth or "unknown"
    locked = text("MSM/security/sharedKey/protected").lower() == "true"
    secret = None if locked else (text("MSM/security/sharedKey/keyMaterial") or None)
    return {"ssid": ssid, "name": text("name") or ssid_text(ssid), "security": sec,
            "secret": secret, "locked": locked and sec in ("psk", "sae", "wep"),
            "hidden": text("SSIDConfig/nonBroadcast").lower() == "true",
            "auto": text("connectionMode").lower() != "manual"}


# Android's security types (WifiConfiguration.SECURITY_TYPE_*), and its older key management
# bits (WifiConfiguration.KeyMgmt) for phones without them
_ANDROID_TYPES = {0: "open", 1: "wep", 2: "psk", 3: "enterprise", 4: "sae", 5: "enterprise",
                  6: "owe", 7: "wapi", 8: "wapi", 9: "enterprise", 10: "enterprise",
                  11: "enterprise", 12: "enterprise", 13: "dpp"}
_ANDROID_KM = {0: "open", 1: "psk", 2: "enterprise", 3: "enterprise", 4: "psk", 5: "enterprise",
               6: "psk", 7: "enterprise", 8: "sae", 9: "owe", 10: "enterprise", 11: "psk",
               12: "enterprise", 13: "wapi", 14: "wapi", 15: "enterprise", 16: "enterprise",
               17: "dpp"}
_ANDROID_PICK = ["psk", "sae", "wep", "open", "owe", "enterprise"]   # WPA2 works on WPA2/3 too


def _android_rank(kind):
    return _ANDROID_PICK.index(kind) if kind in _ANDROID_PICK else len(_ANDROID_PICK)


def _android_text(v):
    """A WifiConfiguration string: "quoted text", or bare hex (a non-UTF-8 SSID, a raw PSK)."""
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return v[1:-1], True
    return v, False


def from_android(dump):
    """Networks from an Android phone's saved list, as tools/android/WifiDump.java prints it.
    Android 12+ keeps one entry per security type, and adds a WPA3 or Enhanced Open twin
    to a WPA2 or open network by itself ("auto-upgrade"): each name becomes one network."""
    best = {}
    for c in dump.get("networks", []):
        text, quoted = _android_text(c.get("ssid") or "")
        try:
            ssid = text.encode() if quoted else bytes.fromhex(text)
        except ValueError:
            continue
        types = c.get("types") or []
        own = [t[0] for t in types if not t[1]]
        if types:
            kinds = [_ANDROID_TYPES.get(t, f"type {t}") for t in own or [t[0] for t in types]]
        else:
            kinds = [_ANDROID_KM.get(k, f"type {k}") for k in c.get("km") or [0]]
            if kinds == ["open"] and c.get("wep"):
                kinds = ["wep"]
        if c.get("eap") or c.get("passpoint"):
            kinds = ["enterprise"]
        sec = min(kinds, key=_android_rank)
        raw = c.get("wep") if sec == "wep" else c.get("psk") if sec in ("psk", "sae") else None
        net = {"ssid": ssid, "name": ssid_text(ssid), "security": sec,
               "secret": _android_text(raw)[0] if raw else None,
               "hidden": bool(c.get("hidden")), "auto": c.get("autojoin") is not False}
        score = (bool(types) and not own, _android_rank(sec))   # the phone's own entry first
        if ssid not in best or score < best[ssid][0]:
            best[ssid] = (score, net)
    return [net for _, net in best.values()]


BUNDLE = "vibe-wifi"
OLD_BUNDLE = "czero-wifi"      # bundles saved before the rename still import


def to_bundle(nets, source=""):
    """Networks as a bundle (JSON text), the format tools/wifi-export.py sends."""
    return json.dumps({BUNDLE: 1, "source": source, "networks": [
        {"ssid_hex": n["ssid"].hex(), "name": ssid_text(n["ssid"]), "security": n["security"],
         "secret": n.get("secret"), "hidden": bool(n.get("hidden")), "auto": n.get("auto", True),
         "locked": bool(n.get("locked"))} for n in nets]}, indent=1)


def parse(text):
    """Networks in any import format: a bundle (tools/wifi-export.py --save), an Android
    phone's list (tools/android/WifiDump.java), or Windows profile XML (one or more)."""
    s = text.lstrip("\ufeff \t\r\n")
    if s.startswith("{"):
        data = json.loads(s)
        if "sdk" in data and "networks" in data:
            return from_android(data)
        if BUNDLE not in data and OLD_BUNDLE not in data:
            raise ValueError("not a Wi-Fi bundle")
        return [{"ssid": bytes.fromhex(n["ssid_hex"]), "security": n["security"],
                 "secret": n.get("secret"), "hidden": n.get("hidden", False),
                 "auto": n.get("auto", True), "locked": n.get("locked", False)}
                for n in data["networks"]]
    if "<WLANProfile" in s:
        return [from_windows(m.group(0)) for m in
                re.finditer(r"<WLANProfile\b.*?</WLANProfile>", s, re.S)]
    raise ValueError("not a Wi-Fi bundle, phone list or Windows profile")


def import_networks(nets, conn_dir=CONN_DIR, existing=None, load=True):
    """Save networks that aren't saved yet: an import never changes a saved network, so the
    first device to send a network wins. Open networks get the low preference: they often have
    a sign-in page. Returns {"added": [names], "known": [names], "skipped": [(name, why)]}."""
    if existing is None:
        existing = saved(max_age=0)
    have = {n["ssid"]: n for n in existing}
    names = {n["name"] for n in existing}
    report = {"added": [], "known": [], "skipped": []}
    files = []
    for net in nets:
        label = ssid_text(net.get("ssid") or b"") or "(no name)"
        why = problem(net)
        if not why and net["ssid"] in XFINITY_NAMES:
            why = "set up under Settings > Network > Xfinity WiFi"
        if why:
            report["skipped"].append((label, why))
            continue
        old = have.get(net["ssid"])
        if old:
            report["known"].append(old["name"])
            continue
        name, n = label, 2
        while name in names:
            name, n = f"{label} ({n})", n + 1
        uid = str(uuidlib.uuid4())
        auto, prio = net.get("auto", True), net.get("priority")
        if prio is None:
            # Open networks often have a sign-in page: low. One with a password that the other
            # device joins only by hand (a phone's hotspot, say) is still worth joining here
            # when nothing else is around: low, but automatic. Open ones it avoided stay manual.
            prio = LOW if net["security"] == "open" or not auto else NORMAL
            auto = auto or net["security"] != "open"
        files.append(_write_keyfile(conn_dir, name, uid,
                                    keyfile(dict(net, name=name, auto=auto), uid, prio)))
        have[net["ssid"]] = {"uuid": uid, "name": name}
        names.add(name)
        report["added"].append(name)
    if files and load:
        _nm("connection", "load", *files)
    _forget_cache()
    return report


def report_text(report):
    """A short summary of import_networks' report, for a small screen."""
    parts = []
    if report["added"]:
        parts.append(f"Added {len(report['added'])}: " + ", ".join(report["added"]))
    if report["known"]:
        parts.append(f"Already saved: {len(report['known'])}")
    if report["skipped"]:
        parts.append("Skipped " + "; ".join(f"{n} ({why})" for n, why in report["skipped"]))
    return ". ".join(parts) + "." if parts else "No networks found."


# Xfinity WiFi ----------------------------------------------------------------------------
def xfinity_enabled():
    return find(XFINITY_UUID) is not None


def set_xfinity(on, conn_dir=CONN_DIR):
    """Keep xfinitywifi as the network of last resort: joined only when no saved network is in
    range, always with this device's own hardware address, which is what Xfinity remembers
    a device by after it has signed in once."""
    if on and not xfinity_enabled():
        for n in saved(max_age=0):       # a plain profile would join first and never sign in
            if n["ssid"] == XFINITY_SSID:
                forget(n["uuid"])
        net = {"name": "xfinitywifi", "ssid": XFINITY_SSID, "security": "open",
               "mac": "permanent"}
        path = _write_keyfile(conn_dir, "xfinitywifi", XFINITY_UUID,
                              keyfile(net, XFINITY_UUID, FALLBACK))
        _nm("connection", "load", path)
    elif not on and xfinity_enabled():
        forget(XFINITY_UUID)
    _forget_cache()


def account():
    """The Xfinity ID and password used to sign in on xfinitywifi ({} if not set)."""
    try:
        with open(ACCOUNT) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_account(**changes):
    data = dict(account(), **changes)
    os.makedirs(os.path.dirname(ACCOUNT), exist_ok=True)
    tmp = ACCOUNT + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, ACCOUNT)


# moving between networks -------------------------------------------------------------------
class Roamer:
    """Keeps the device on the most preferred saved network in range. vibed calls step()
    again after the seconds it returns, or sooner when NetworkManager reports a change.

    NetworkManager picks the most preferred network only when it connects. Once connected
    it stays, even on the xfinitywifi fallback with home in range. So, while not connected
    or on a network another saved one beats, this looks around and moves. An open network
    that keeps showing a sign-in page (that sign_in can't get past) counts as below the
    fallback for a while, so the device doesn't sit on a hotel portal next to xfinitywifi."""
    LOOK_IDLE = 30           # s between looks while not connected
    LOOK_BEATEN = 120        # s between looks while a more preferred network may come in range
    LOOK_BEST = 600          # s between checks on the best network there is
    MIN_SIGNAL = 30          # % a network needs before a working connection is left for it
    RETRY = 600              # s before a network that failed to connect is tried again (doubles)
    PORTAL_GRACE = 180       # s an open network may show a sign-in page before it is stepped off
    PORTAL_PENALTY = 1800    # s it then ranks below the fallback

    def __init__(self, log=print, sign_in=None):
        self.log = log
        self.sign_in = sign_in       # sign_in(net, page_url) -> True if it got past the page
        self.failed = {}             # uuid -> (retry after, attempts)
        self.portal_since = {}       # uuid -> when its sign-in page was first seen
        self.penalty = {}            # uuid -> until when it ranks below the fallback
        self.next_check = {}         # uuid -> when to check its internet again

    def rank(self, net, now):
        return FALLBACK - 1 if self.penalty.get(net["uuid"], 0) > now else net["priority"]

    def step(self):
        now = time.monotonic()
        state = device_state()
        if state in ("unavailable", "unmanaged", "missing"):
            return 60                # radio off, or no Wi-Fi
        if state in ("connecting", "deactivating"):
            return 10                # NetworkManager is busy: let it finish
        nets = saved(max_age=0)
        cur = next((n for n in nets if n["active"]), None) if state == "connected" else None
        if cur:
            self._check_internet(cur, now)
        manual = _read(MANUAL)
        if manual and cur and manual == cur["uuid"]:
            return self.LOOK_BEATEN  # the user's own pick: leave it
        if manual:
            _remove(MANUAL)
        cur_rank = self.rank(cur, now) if cur else None
        better = [n for n in nets if n["auto"] and not n["hidden"]
                  and (cur is None or self.rank(n, now) > cur_rank)
                  and self.failed.get(n["uuid"], (0, 0))[0] <= now]
        if not better:
            return self.LOOK_BEST if cur else self.LOOK_IDLE
        seen = scan()
        floor = self.MIN_SIGNAL if cur else 1
        cands = [(self.rank(n, now), seen[n["ssid"]][0], n) for n in better
                 if n["ssid"] in seen and seen[n["ssid"]][0] >= floor]
        if not cands:
            return self.LOOK_BEATEN if cur else self.LOOK_IDLE
        _, signal, pick = max(cands, key=lambda c: (c[0], c[1]))
        if cur:
            self.log(f"[wifi] {pick['name']} is in range ({signal}%), and preferred over "
                     f"{cur['name']}: moving")
        else:
            self.log(f"[wifi] joining {pick['name']} ({signal}%)")
        ok, msg = connect(pick["uuid"])
        if ok:
            self.failed.pop(pick["uuid"], None)
        else:
            _, tries = self.failed.get(pick["uuid"], (0, 0))
            wait = min(self.RETRY * 2 ** tries, 4 * 3600)
            self.failed[pick["uuid"]] = (now + wait, tries + 1)
            self.log(f"[wifi] couldn't join {pick['name']}: {msg} (next try in {wait // 60} min)")
        return self.LOOK_BEATEN

    def _check_internet(self, cur, now):
        """Open networks only: is a sign-in page in the way, and can sign_in get past it?"""
        uid = cur["uuid"]
        if cur["security"] != "open" or now < self.next_check.get(uid, 0):
            return
        from . import portal
        state = portal.check()
        if state in ("online", "offline"):     # offline: can't tell; leave it be
            self.portal_since.pop(uid, None)
            self.next_check[uid] = now + (600 if state == "online" else 60)
            return
        self.next_check[uid] = now + 60
        if self.sign_in and self.sign_in(cur, state):
            self.portal_since.pop(uid, None)
            self.next_check[uid] = now + 20     # make sure it took
            return
        since = self.portal_since.setdefault(uid, now)
        if now - since >= self.PORTAL_GRACE and self.penalty.get(uid, 0) <= now:
            self.penalty[uid] = now + self.PORTAL_PENALTY
            self.log(f"[wifi] {cur['name']} keeps showing a sign-in page: trying other "
                     f"networks for {self.PORTAL_PENALTY // 60} min")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass
