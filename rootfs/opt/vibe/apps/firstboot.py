#!/usr/bin/python3
"""First-boot setup: user account, hostname, Wi-Fi country, time zone, Wi-Fi, SSH."""
TITLE = "First-boot setup"
ROOT = True
HIDDEN = True

import os  # noqa: E402
import pwd  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

sys.path.insert(0, "/opt/vibe/lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from vibe import tui  # noqa: E402
from vibe.tui import sh  # noqa: E402
import settings  # noqa: E402

DONE = "/var/lib/vibe/firstboot.done"

WELCOME = """Welcome to VibeCardZero.

Keys: f/x or j/k move up/down, Enter selects, Esc goes back.
Sym + key types the blue symbols, Fn + key the orange ones (arrows are Fn+F/Z/X/C).
Tap Sym/Fn/Shift for one key, hold for many, tap twice to lock.

Press Enter to set up this Cardputer."""


FIRST_UID = 1000
NOLOGIN = ("/usr/sbin/nologin", "/bin/false", "/sbin/nologin")
GROUPS = "adm,dialout,cdrom,audio,users,sudo,video,games,plugdev,input,gpio,spi,i2c,netdev,render,lpadmin"


def user_configured():
    try:
        return pwd.getpwuid(FIRST_UID).pw_shell not in NOLOGIN
    except KeyError:
        return False


def name_allowed(name):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        return False
    try:   # an existing account is only OK if it is the first user itself
        return pwd.getpwnam(name).pw_uid == FIRST_UID
    except KeyError:
        return True


def apply_user(name, hashed):
    """Rename the image's first user (uid 1000) to `name` with this password hash.
    Returns True only if the account really ended up usable."""
    try:
        pwd.getpwuid(FIRST_UID)
        subprocess.run(["/usr/lib/userconf-pi/userconf", name, hashed], capture_output=True)
    except KeyError:   # no placeholder user in the image: create one
        subprocess.run(["useradd", "-m", "-u", str(FIRST_UID), "-s", "/bin/bash", "-G", GROUPS, name],
                       capture_output=True)
        subprocess.run(["usermod", "-p", hashed, name], capture_output=True)
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        return False
    return pw.pw_uid == FIRST_UID and pw.pw_shell not in NOLOGIN


def preset_user():
    """Honour /boot/firmware/userconf.txt ("name:password-hash"), like Pi OS does."""
    for path in ("/boot/firmware/userconf.txt", "/boot/firmware/userconf"):
        try:
            line = open(path).readline().strip()
        except OSError:
            continue
        os.remove(path)
        name, _, hashed = line.partition(":")
        if name_allowed(name) and hashed and apply_user(name, hashed):
            return name
    return None


def create_user(ui):
    while True:
        name = ui.input("Your account", "Username (lowercase letters, digits, - or _):", "")
        if name is None:
            continue
        if not name_allowed(name):
            ui.message("Your account", "That username isn't allowed or is taken. Start with a letter; "
                                       "use a-z 0-9 - _.", warn=True)
            continue
        pw1 = ui.input("Your account", f"Password for {name}:", password=True)
        if not pw1:
            continue
        pw2 = ui.input("Your account", "Type the password again:", password=True)
        if pw1 != pw2:
            ui.message("Your account", "The passwords didn't match. Try again.", warn=True)
            continue
        ui.busy("Your account", "Creating account...")
        r = subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=pw1,
                           capture_output=True, text=True)
        hashed = r.stdout.strip()
        if r.returncode == 0 and hashed and apply_user(name, hashed):
            return name
        ui.message("Your account", "Creating the account failed. Please try again.", warn=True)


def main(ui):
    ui.message("VibeCardZero", WELCOME)
    user = None if user_configured() else preset_user()
    if user is None and not user_configured():
        user = create_user(ui)
    if user is None:
        user = pwd.getpwuid(1000).pw_name

    ui.guard(lambda: settings.set_hostname(ui))
    if ui.guard(settings.wifi_country) in ("not set", None):
        ui.message("Wi-Fi country", "Pick the country you're in. Wi-Fi stays off until this is set.")
        ui.guard(lambda: settings.set_wifi_country(ui))
    tz = ui.guard(settings.tz_get) or "unknown"
    if ui.confirm("Time zone", f"Time zone is {tz}. Change it?", default=True):
        ui.guard(lambda: settings.tz_pick(ui))
    if ui.confirm("Wi-Fi", "Connect to a Wi-Fi network now?", default=True):
        ui.guard(lambda: settings.wifi_connect(ui))
    if ui.confirm("SSH", "Turn on the SSH server, so you can log in from another computer?",
                  default=True):
        ui.guard(lambda: settings.set_ssh(True))

    os.makedirs(os.path.dirname(DONE), exist_ok=True)
    open(DONE, "w").write(f"configured for {user}\n")
    ui.message("All set", f"The vibe launcher opens now, and at every boot. Ctrl+C (or Shell "
                          f"in its menu) leaves it for the command line; type vibe to get it "
                          f"back.\n\nOver SSH, log in as '{user}'.")


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("firstboot must run as root")
    # Never leave the device without a login: retry the wizard if anything unexpected breaks.
    for attempt in range(3):
        try:
            tui.run(main)
            break
        except KeyboardInterrupt:
            continue
        except Exception as e:
            print(f"setup error: {e}; restarting setup", flush=True)
    if not user_configured():
        sys.exit(1)   # DONE not written: the wizard runs again on next boot
