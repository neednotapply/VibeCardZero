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

sys.path.insert(0, "/opt/vibe/lib")

from vibe import audio, board, console, log, portal, theme, tui, wifi  # noqa: E402
from vibe.tui import Action, Choice, Info, Slider, Submenu, Toggle, sh  # noqa: E402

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
    """Colours of every vibe screen (see vibe.theme). Changes show at once; the launcher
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
    """LCD, HDMI, or both: the LCD stays 53x14 and HDMI shows it scaled up (vibe.console)."""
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
            "arecord -q -f S16_LE -r 48000 -c 2 -d 5 /tmp/vibe-mic.wav && aplay -q /tmp/vibe-mic.wav",
            "speak now (5 seconds)")),
    ]


# network ------------------------------------------------------------------------
nm_fields = wifi.fields


def wifi_on():
    return sh(["nmcli", "radio", "wifi"]) == "enabled"


def wifi_ssid():
    for line in sh(["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"]).splitlines():
        f = nm_fields(line)
        if f[0] == "yes":
            return f[1]
    return "not connected"


INTERNET = {"full": "yes", "portal": "sign-in page", "limited": "no (network only)",
            "none": "no", "unknown": "not checked"}


def internet():
    return INTERNET.get(wifi.connectivity(), wifi.connectivity())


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
    known = {n["ssid"]: n for n in wifi.saved(max_age=0)}
    i = ui.choose("Pick a network", [f"{nets[s][0]:3d}% {'+' if s.encode() in known else '*' if nets[s][1] else ' '} {s}"
                                     for s in order])
    if i is None:
        return
    ssid = order[i]
    saved_net = known.get(ssid.encode())
    if saved_net:          # use the saved password (and settings) instead of asking again
        ui.busy("Wi-Fi", f"Connecting to {ssid}...")
        ok, out = wifi.connect(saved_net["uuid"])
        if ok:
            wifi.mark_manual(saved_net["uuid"])
        return ui.message("Wi-Fi", "Connected." if ok else f"Couldn't connect: {out}", warn=not ok)
    cmd = ["nmcli", "dev", "wifi", "connect", ssid]
    if nets[ssid][1] and nets[ssid][1] != "--":
        psk = ui.input("Wi-Fi password", f"Password for {ssid}:", password=True)
        if psk is None:
            return
        cmd += ["password", psk]
    ui.busy("Wi-Fi", f"Connecting to {ssid}...")
    out = sh(cmd, timeout=60)
    cur = wifi.active()
    if cur and cur["ssid"] == ssid.encode():
        wifi.mark_manual(cur["uuid"])       # picked by hand: vibed won't move off it
    ui.message("Wi-Fi", out or "done")


def saved_networks_page(ui):
    nets = sorted(wifi.saved(), key=lambda n: (-n["priority"], n["name"].lower()))
    if not nets:
        return [Info("No saved networks yet", lambda: "")]

    def detail(n):
        return lambda: (("on, " if n["active"] else "") + wifi.preference_name(n["priority"])
                        + ("" if n["auto"] else ", by hand"))
    return [Submenu(n["name"], lambda ui, uid=n["uuid"]: network_item_page(ui, uid), detail=detail(n))
            for n in nets]


def network_item_page(ui, uid):
    if not wifi.find(uid):
        return [Info("Forgotten", lambda: "")]

    def get(key):
        return lambda: (wifi.find(uid) or {}).get(key)
    items = [Info("Network name", lambda: wifi.ssid_text(get("ssid")() or b"")),
             Info("Security", lambda: wifi.security_name(get("security")())),
             Info("Connected", lambda: "yes" if get("active")() else "no")]
    if uid == wifi.XFINITY_UUID:
        items.append(Info("Preference", lambda: "last resort (see Xfinity WiFi)"))
    else:
        items.append(Choice("Preference", wifi.PREFERENCES,
                            lambda: wifi.nearest_preference(get("priority")() or 0),
                            lambda p: wifi.set_preference(uid, p)))
    items += [Toggle("Join by itself", get("auto"), lambda v: wifi.set_auto(uid, v)),
              Action("Connect now", lambda: connect_saved(ui, uid)),
              Action("Forget", lambda: forget_network(ui, uid))]
    return items


def connect_saved(ui, uid):
    n = wifi.find(uid)
    ui.busy("Wi-Fi", f"Connecting to {n['name']}...")
    ok, msg = wifi.connect(uid)
    if ok:
        wifi.mark_manual(uid)
    ui.message("Wi-Fi", "Connected." if ok else f"Couldn't connect: {msg}", warn=not ok)


def forget_network(ui, uid):
    n = wifi.find(uid)
    if n and ui.confirm("Forget", f"Forget {n['name']}? Its password is deleted from the Cardputer."):
        wifi.forget(uid)


XFINITY_HELP = """When no saved network is in range, the Cardputer joins xfinitywifi, Xfinity's open hotspot network, and fills in its sign-in page with your Xfinity ID, the way the Xfinity app does on a phone.

Xfinity remembers a device by its hardware address once it has signed in, so later joins usually go straight through. The Cardputer always uses its own fixed address on xfinitywifi for that reason.

Your password is only sent over HTTPS to Xfinity's or Comcast's own servers, so a fake "xfinitywifi" hotspot can't collect it. A wrong password stops the sign-ins until you change it here, so the account doesn't get locked.

The secure "XFINITY" network isn't used: hotspots broadcast it on 5 GHz, which this radio doesn't have.

Each sign-in step is in vibed's log: journalctl -u vibed | grep portal"""


def set_xfinity(ui, on):
    if on and not wifi.account().get("password"):
        if not (set_xfinity_user(ui) and set_xfinity_password(ui)):
            return
    ui.busy("Xfinity WiFi")
    wifi.set_xfinity(on)


def set_xfinity_user(ui):
    user = ui.input("Xfinity ID", "Your Xfinity ID (email, phone number or username):",
                    wifi.account().get("user", ""))
    if user:
        wifi.save_account(user=user.strip())
    return bool(user)


def set_xfinity_password(ui):
    pw = ui.input("Xfinity password", "Password for your Xfinity ID:", password=True)
    if pw:
        wifi.save_account(password=pw)
    return bool(pw)


def xfinity_sign_in_now(ui):
    if not (wifi.account().get("user") and wifi.account().get("password")):
        return ui.message("Xfinity WiFi", "Add your Xfinity ID and password first.")
    ui.busy("Xfinity WiFi", "Checking for a sign-in page...")
    state = portal.check()
    if state == "online":
        return ui.message("Xfinity WiFi", "Already online: nothing to sign in to.")
    if state == "offline":
        return ui.message("Xfinity WiFi", "No network answers. Join xfinitywifi first.")
    ui.busy("Xfinity WiFi", "Signing in...")
    r = portal.sign_in_xfinity(state, log=log.info)
    ui.message("Xfinity WiFi", "Signed in." if r.ok else f"Couldn't sign in: {r.message}.",
               warn=not r.ok)


def xfinity_page(ui):
    acct = wifi.account
    return [
        Toggle("Use as last resort", wifi.xfinity_enabled, lambda v: set_xfinity(ui, v)),
        Action("Xfinity ID", lambda: set_xfinity_user(ui), detail=lambda: acct().get("user") or "not set"),
        Action("Password", lambda: set_xfinity_password(ui),
               detail=lambda: "saved" if acct().get("password") else "not set"),
        Info("Last sign-in", portal.status_text),
        Action("Sign in now", lambda: xfinity_sign_in_now(ui)),
        Action("How it works", lambda: ui.pager("Xfinity WiFi", XFINITY_HELP)),
    ]


def bt_powered():
    return "Powered: yes" in sh(["bluetoothctl", "show"], timeout=5)


def set_bt(on):
    sh(["rfkill", "unblock" if on else "block", "bluetooth"])
    sh(["bluetoothctl", "power", "on" if on else "off"], timeout=10)


def bluetooth_app(ui):
    """Scan, pair and manage devices in the Bluetooth app, run as the user (settings runs
    under sudo). Falls back to bluetoothctl if the app isn't installed."""
    user = os.environ.get("SUDO_USER")
    if (os.geteuid() == 0 and user and user != "root"
            and os.path.exists(os.path.join(user_home(), ".local/share/vibe/apps/bluetooth.py"))):
        ui.shell(["sudo", "-u", user, "-H", "--preserve-env=TERM,LANG", "--", "vibe", "bluetooth"],
                 pause=False)
    else:
        ui.shell(["bluetoothctl"], pause=False)


def ssh_on():
    return sh(["systemctl", "is-enabled", "ssh"]) == "enabled"


def set_ssh(on):
    sh(["systemctl", "enable" if on else "disable", "--now", "ssh"], check=True)


TAILSCALE_HELP = """Tailscale is a private network between your own devices. Signed in with the same account as your PC, "ssh cardputer" and copying files work from anywhere, whatever Wi-Fi the Cardputer is on.

It leaves the Cardputer's DNS alone, so saved networks and the Xfinity sign-in work as before.

While on, it uses about 25 MB of memory. Turn it off if you never use it.

Sign in shows a link: open it on your phone and sign in with the same account as your PC."""

TAILSCALE_BIN = "/usr/bin/tailscale"
TAILSCALE_SOCK = "/run/tailscale/tailscaled.sock"
TAILSCALE_URL = re.compile(r"https://login\.tailscale\.com/a/\S+")    # not .../admin/machines
_ts_cache = [0.0, None]


def tailscale_status(fresh=False):
    """One `tailscale status --json` call, kept for 2 s so one menu refresh costs one call.
    Returns {} when the daemon isn't running or its answer can't be read."""
    import json
    if not fresh and time.time() - _ts_cache[0] < 2 and _ts_cache[1] is not None:
        return _ts_cache[1]
    data = {}
    if os.path.exists(TAILSCALE_SOCK):
        try:
            data = json.loads(sh([TAILSCALE_BIN, "status", "--json"], timeout=5) or "{}")
            data = data if isinstance(data, dict) else {}
        except Exception:
            data = {}
    _ts_cache[:] = [time.time(), data]
    return data


def tailscale_state():
    return tailscale_status().get("BackendState", "")


def tailscale_has_login(st):
    return bool(st.get("Self")) and st.get("BackendState") != "NeedsLogin"


def tailscale_text():
    st = tailscale_status()
    if not st:
        return "off"
    state = st.get("BackendState", "")
    if state == "Running":
        name = ((st.get("Self") or {}).get("DNSName") or "").split(".")[0]
        return f"on, as {name}" if name else "on"
    return {"NeedsLogin": "signed out", "NeedsMachineAuth": "waiting for approval",
            "Stopped": "paused", "Starting": "connecting"}.get(state, "starting")


def tailscale_address():
    st = tailscale_status()
    if st.get("BackendState") != "Running":
        return "none"
    ips = (st.get("Self") or {}).get("TailscaleIPs") or []
    return ips[0] if ips else "none"


def tailscale_enabled():
    return sh(["systemctl", "is-enabled", "tailscaled"]) == "enabled"


def tailscale_power(on):
    sh(["systemctl", "enable" if on else "disable", "--now", "tailscaled"], check=True)
    _ts_cache[0] = 0.0


def set_tailscale(ui, on):
    if not on and tailscale_enabled() and not ui.confirm(
            "Tailscale", "Turn Tailscale off? SSH over Tailscale will drop."):
        return
    tailscale_power(on)


def tailscale_retry_command(lines):
    """`tailscale up` refuses to change settings unless every non-default flag is repeated, and
    prints the full command on a later line. Returns that command as a list, DNS left alone,
    or None when there is no such error (or it only offers --reset, which is never used)."""
    import shlex
    if "non-default flags" not in " ".join(" ".join(lines).split()):
        return None
    start = next((i for i, ln in enumerate(lines) if "non-default" in ln or "mentioning" in ln), 0)
    for ln in lines[start:]:
        if ln.strip().startswith("tailscale up"):
            try:
                cmd = shlex.split(ln)
            except ValueError:
                return None
            if cmd[:2] != ["tailscale", "up"] or "--reset" in cmd:
                return None
            cmd = [a for a in cmd[2:] if not a.startswith("--accept-dns")]
            return [TAILSCALE_BIN, "up", "--accept-dns=false"] + cmd
    return None


def tailscale_run_up(cmd, wait=25):
    """Run `tailscale up`, watching its stderr for the sign-in link. Stops at the link, at
    Running, or after `wait` seconds, then ends the process: the backend keeps the login
    pending without it. Returns (url, stderr lines, exit code or None if we ended it)."""
    import queue
    import subprocess
    import threading
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors="replace")
    lines_q = queue.Queue()

    def pump():
        for line in proc.stdout:    # stderr is merged in: up prints the link there
            lines_q.put(line)
        lines_q.put(None)

    threading.Thread(target=pump, daemon=True).start()
    lines, url, end, last = [], None, time.time() + wait, time.time()
    while time.time() < end:
        try:
            line = lines_q.get(timeout=1)
        except queue.Empty:
            line = ""
        if line is None:    # stderr closed: the process is ending
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                pass
            break
        if line.strip():
            lines.append(line.rstrip())
            m = TAILSCALE_URL.search(line)
            if m:
                url = m.group(0)
                break
        if time.time() - last >= 3:
            last = time.time()
            if tailscale_status(fresh=True).get("BackendState") == "Running":
                break
    code = proc.poll()
    if code is None:
        proc.terminate()
        try:
            proc.wait(3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    else:
        try:    # it ended by itself: take what it still wrote
            while True:
                line = lines_q.get(timeout=0.5)
                if line is None:
                    break
                if line.strip():
                    lines.append(line.rstrip())
        except queue.Empty:
            pass
    return url, lines, code


def tailscale_sign_in(ui):
    import curses
    ui.busy("Tailscale", "Starting...")
    st = tailscale_status(fresh=True)
    if st.get("BackendState") == "Running":
        return ui.message("Tailscale", "Already connected.")
    if st.get("BackendState") == "NeedsMachineAuth":
        return ui.message("Tailscale", "An admin has to approve this Cardputer under Machines in "
                          "Tailscale's admin console.")
    had_login = tailscale_has_login(st)
    tailscale_power(True)
    for _ in range(10):    # the daemon needs a moment before it answers
        if tailscale_status(fresh=True):
            break
        time.sleep(1)
    ui.busy("Tailscale", "Connecting..." if had_login else "Asking for a sign-in link...")
    url, lines, code = tailscale_run_up([TAILSCALE_BIN, "up", "--accept-dns=false"])
    if code not in (None, 0) and not url:
        retry = tailscale_retry_command(lines)
        if retry:
            url, lines, code = tailscale_run_up(retry)
    st = tailscale_status(fresh=True)
    state = st.get("BackendState")
    if state == "Running":
        return ui.message("Tailscale", "Connected.")
    if state == "NeedsMachineAuth":
        return ui.message("Tailscale", "Signed in. An admin has to approve this Cardputer under "
                          "Machines in Tailscale's admin console.")
    url = url or st.get("AuthURL")
    if url:
        if not ui.headless:
            curses.flushinp()    # a key pressed during the wait must not dismiss the link
        return ui.message("Tailscale", f"On your phone, open this link and sign in with the same "
                          f"account as your PC:\n{url}")
    if code not in (None, 0):
        err = " ".join(" ".join(lines).split()).replace("Error: ", "")[:200]
        return ui.message("Tailscale", f"Couldn't start: {err or 'exit ' + str(code)}", warn=True)
    if had_login or tailscale_has_login(st):
        return ui.message("Tailscale", "Still connecting. Status changes once it's up.")
    ui.message("Tailscale", "No sign-in link came back. Try again in a moment.", warn=True)


def tailscale_sign_out(ui):
    if not ui.confirm("Tailscale", "Sign out? SSH over Tailscale drops until you sign in again."):
        return
    ui.busy("Tailscale", "Signing out...")
    sh([TAILSCALE_BIN, "logout"], check=True, timeout=20)
    _ts_cache[0] = 0.0
    if ui.confirm("Tailscale", "Signed out. Turn Tailscale off too, to free its memory?"):
        tailscale_power(False)


def tailscale_page(ui):
    if not os.path.exists(TAILSCALE_BIN):
        return [Info("Tailscale", lambda: "not installed"),
                Action("How it works", lambda: ui.pager("Tailscale", TAILSCALE_HELP))]
    st = tailscale_status()     # the 2 s cache: sign in and out read fresh, then this follows
    items = [
        Info("Status", tailscale_text),
        Info("Address", tailscale_address),
        Toggle("On", tailscale_enabled, lambda v: set_tailscale(ui, v)),
    ]
    if st.get("BackendState") != "Running":
        items.append(Action("Connect" if tailscale_has_login(st) else "Sign in",
                            lambda: tailscale_sign_in(ui)))
    if tailscale_has_login(st):
        items.append(Action("Sign out", lambda: tailscale_sign_out(ui)))
    items.append(Action("How it works", lambda: ui.pager("Tailscale", TAILSCALE_HELP)))
    return items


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
        Info("Internet", internet),
        Info("IP address", lambda: sh(["hostname", "-I"]).split(" ")[0] or "none"),
        Action("Connect to Wi-Fi...", lambda: wifi_connect(ui)),
        Submenu("Saved networks", saved_networks_page, detail=lambda: str(len(wifi.saved()))),
        Submenu("Xfinity WiFi", xfinity_page,
                detail=lambda: "last resort" if wifi.xfinity_enabled() else "off"),
        Action("Wi-Fi country", lambda: set_wifi_country(ui), detail=wifi_country),
        Toggle("Bluetooth", bt_powered, set_bt),
        Action("Bluetooth devices", lambda: bluetooth_app(ui)),
        Toggle("SSH server", ssh_on, set_ssh),
        Submenu("Tailscale", tailscale_page,
                detail=lambda: tailscale_text() if os.path.exists(TAILSCALE_BIN) else "not installed"),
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
    from vibe.battery import Battery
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
    from vibe.battery import Battery
    ui.busy("Battery", "Configuring the fuel gauge...")
    with Battery() as b:
        b.configure(force=True, log=lambda m: None)
    ui.message("Battery", "Gauge profile applied.")


def imu_view(ui):
    from vibe.imu import IMU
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
AUTOLOGIN_OFF = "/var/lib/vibe/autologin.off"     # read by /usr/local/sbin/vibe-getty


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
    """Each app's log (vibe.log): newest first, opened at the end. Claude reads the same files."""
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
        Info("Audio driver", lambda: sh("dkms status vibe-audio 2>/dev/null | tail -1 | cut -c1-40") or "?"),
        Action("Keyboard layers (keyd)", lambda: ui.shell(["nano", "/etc/keyd/vibe.conf"], pause=False)
               or sh(["systemctl", "restart", "keyd"])),   # "keyd reload" crashes keyd 2.5.0
        Action("Reboot", lambda: ui.confirm("Reboot", "Reboot now?") and sh(["systemctl", "reboot"])),
        Action("Power off", lambda: ui.confirm("Power off", "Power off now?") and sh(["systemctl", "poweroff"])),
    ]


def share_apps(ui):
    """Export and import app packs (vibe.share). Settings runs as root, so the page runs as
    the user who opened Settings: it must see their apps, and the packs it writes are theirs."""
    cmd = [sys.executable, "-m", "vibe.share"]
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
    ], hints="Enter:open  Esc:quit")


if __name__ == "__main__":
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable] + sys.argv)
    tui.run(main)
