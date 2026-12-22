"""Live status snapshot maintained by vibed in /run/vibe/status.json.

Reading this is cheap (no I2C traffic), so status bars and apps should use it:

    from vibe import status
    s = status.read()          # {'battery': {...}, 'layers': [...], 'updated': ...}
    n = status.network()       # {'iface': 'wlan0', 'kind': 'wifi', 'internet': True}, None offline

network() reads a few small files in /proc and /sys (no subprocess), so apps may call it too.
"""
import json
import os
import tempfile
import time

RUN_DIR = "/run/vibe"
PATH = os.path.join(RUN_DIR, "status.json")
PROC_ROUTE = "/proc/net/route"
PROC_ROUTE6 = "/proc/net/ipv6_route"
SYS_NET = "/sys/class/net"
VPN_PREFIXES = ("tailscale", "tun", "wg")


def read():
    try:
        with open(PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _default_routes():
    """Interfaces with a default route, best (lowest metric) first. IPv4, else IPv6."""
    found = []
    try:
        with open(PROC_ROUTE) as f:       # the main table only
            for line in list(f)[1:]:
                c = line.split()
                try:
                    # "*": a blackhole / unreachable default (a VPN kill switch), no interface
                    if c[1] == "00000000" and c[7] == "00000000" and c[0] != "*":
                        found.append((int(c[6]), c[0]))
                except (IndexError, ValueError):
                    pass
    except OSError:
        pass
    if not found:
        try:
            # every table, Tailscale's own (52) included: tunnels here would be an exit node
            # left behind by a dropped link, not a connection, so they are skipped
            with open(PROC_ROUTE6) as f:
                for line in f:
                    c = line.split()
                    try:
                        if (c[0] == "0" * 32 and c[1] == "00" and int(c[8], 16) & 1
                                and c[9] not in ("lo", "*") and not _is_vpn(c[9])):
                            found.append((int(c[5], 16), c[9]))
                    except (IndexError, ValueError):
                        pass
        except OSError:
            pass
    return [i for _, i in sorted(found, key=lambda t: t[0])]


def _is_vpn(iface):
    if iface.startswith(VPN_PREFIXES):
        return True
    if iface.startswith(("ppp", "wwan")) or os.path.exists(os.path.join(SYS_NET, iface, "device")):
        return False    # hardware; a modem in raw-IP mode is ARPHRD_NONE too
    try:
        with open(os.path.join(SYS_NET, iface, "type")) as f:
            return f.read().strip() == "65534"      # ARPHRD_NONE: tailscale, wireguard, tun
    except (OSError, ValueError):
        return False


def _kind(iface):
    base = os.path.join(SYS_NET, iface)
    if os.path.exists(os.path.join(base, "wireless")) or os.path.exists(os.path.join(base, "phy80211")):
        return "wifi"
    if iface.startswith("bnep"):
        return "bt"
    if iface.startswith(("ppp", "wwan")):
        return "cell"
    try:
        driver = os.path.basename(os.path.realpath(os.path.join(base, "device", "driver")))
    except OSError:
        driver = ""
    if iface.startswith("usb") or driver in ("rndis_host", "ipheth"):
        return "usb"
    return "eth"


def network(snapshot=None):
    """The connection in use, from the default route: {'iface', 'kind', 'internet'}, or None offline.

    kind is wifi, eth, usb, bt, cell or vpn (only when tunnels are the sole default routes).
    internet is True/False from NetworkManager's check (published by vibed), None if unknown.
    NetworkManager says "none" from a disconnect until its first check on the next network, so
    with a route in place "none" counts as unknown; no internet shows as limited or portal."""
    try:
        routes = _default_routes()
        if not routes:
            return None
        real = [i for i in routes if not _is_vpn(i)]
        iface = (real or routes)[0]
        kind = _kind(iface) if real else "vpn"
        if snapshot is None:
            snapshot = read()
        conn = (snapshot or {}).get("connectivity")
        internet = True if conn == "full" else False if conn in ("portal", "limited") else None
        return {"iface": iface, "kind": kind, "internet": internet}
    except Exception:
        return None


def write(data):
    os.makedirs(RUN_DIR, exist_ok=True)
    data = dict(data, updated=time.time())
    fd, tmp = tempfile.mkstemp(dir=RUN_DIR, prefix=".status.")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, PATH)
