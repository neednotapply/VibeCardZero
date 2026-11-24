"""Home (what holding Esc does) and one app at a time.

The device is small, so the launcher runs one app at a time and nothing an app started outlives
it (the owner's call, 2026-11-20):

  * The launcher is a child subreaper (become_subreaper): whatever an app detaches (setsid, a
    double fork, YouTube Music's player) is re-parented to the launcher, not to init.
  * When the app ends, however it ends, the launcher ends everything still below it
    (end_leftovers). So leaving YouTube Music stops the music.
  * Apps run as the terminal's foreground job, in their own process group (czero.tui's
    ui.shell). Ctrl+Z can't park an app in the background: a stopped app is continued.

Home: keyd runs `czero-ctl home` as root (/etc/keyd/czero.conf). The launcher lives on tty1;
Home ends whatever runs in front of it there and brings its main screen back:

    launcher in front, an app open    the app is stopped; the launcher then ends what it left
    launcher in front, no app         already home: nothing happens
    shell in front (launcher left     a command running in it is stopped, and the shell opens
      with Ctrl+C)                    the launcher at its next prompt (/etc/profile.d/vibe.sh)
    another console in front          switch to tty1

Home stops the app's own processes, those still on a terminal: SIGTERM, deepest first, then
SIGKILL for whatever is still there GRACE seconds later. Apps started by the launcher turn
SIGTERM into SystemExit (czero.apps), so their finally blocks run: curses gives the screen back,
the log gets its end line, and an app can shut down what it detached itself (YouTube Music
quits its player, saving the queue). The launcher's end_leftovers then ends anything left.
"""
import fcntl
import os
import signal
import subprocess
import time

TTY = "tty1"
RUN_DIR = "/run/czero"
APP_MARK = os.path.join(RUN_DIR, "home")              # touched before Home stops an app
SHELL_REQUEST = os.path.join(RUN_DIR, "home-shell")   # "<shell pid> <time>": open the launcher
GRACE = 1.5
PR_SET_CHILD_SUBREAPER = 36


# one app at a time (the launcher) -------------------------------------------------------
def become_subreaper():
    """Adopt every orphaned descendant, so nothing an app starts can slip away. True if set."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def end_leftovers(root=None):
    """End every process still running below `root` (default: this process), then reap them.
    Returns what was ended, or None if nothing was left."""
    root = root or os.getpid()
    procs = processes()
    left = descendants(procs, root)
    result = stop(procs, left) if left else None
    reap()
    return result


def reap():
    """Collect adopted children that have exited (a subreaper must, or they stay zombies)."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if not pid:
            return


# Home -----------------------------------------------------------------------------------
def go_home(tty=TTY):
    """Do what holding Esc does. Returns what happened, for the journal."""
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(os.path.join(RUN_DIR, "home.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "already going home"
        try:
            active = open("/sys/class/tty/tty0/active").read().strip()
        except OSError:
            active = tty
        if active != tty:
            subprocess.run(["chvt", tty[3:]], check=False)
            return f"switched to {tty}"
        return _home_on(tty)


def stopped_by_home(since):
    """True if Home stopped an app after `since` (time.time()). The launcher asks, so an app
    closed this way isn't reported as a crash."""
    try:
        return os.stat(APP_MARK).st_mtime >= since - 1
    except OSError:
        return False


def _home_on(tty):
    """Home on `tty` (shown or not: tests use a spare console)."""
    procs = processes()
    nr = _tty_nr(tty)
    here = {pid: p for pid, p in procs.items() if p["tty"] == nr}
    if not here:
        return f"nothing runs on {tty}"
    front = next(iter(here.values()))["tpgid"]          # the terminal's foreground job

    for pid, p in here.items():
        if not _is_launcher(p) or p["state"] == "T":
            continue
        tree = descendants(procs, pid, attached=True)
        if p["pgid"] != front and not any(procs[c]["pgid"] == front for c in tree):
            continue                                    # a launcher, but not the one in front
        if not tree:
            return "already home"
        open(APP_MARK, "w").close()
        return f"stopped the app ({stop(procs, tree)})"

    shells = sorted(pid for pid, p in here.items() if _is_login_shell(p))
    if not shells:
        return f"no launcher or login shell in front on {tty}"
    shell = shells[0]                                   # the outermost one
    with open(SHELL_REQUEST, "w") as f:                 # read by the shell's PROMPT_COMMAND
        f.write(f"{shell} {int(time.time())}\n")
    os.chmod(SHELL_REQUEST, 0o644)
    if front == procs[shell]["pgid"]:
        os.kill(shell, signal.SIGINT)                   # a fresh prompt runs PROMPT_COMMAND
        return "asked the shell to open the launcher"
    tree = set()
    for pid, p in procs.items():
        if p["pgid"] == front and p["tty"] == nr and p["state"] != "Z":
            tree.add(pid)
            tree |= descendants(procs, pid, attached=True)
    return f"stopped the shell's command ({stop(procs, tree)}); the launcher opens next"


# processes -------------------------------------------------------------------------------
def processes():
    """{pid: {state, ppid, pgid, sid, tty, tpgid, argv}} for every process."""
    found = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as f:
                stat = f.read()
            with open(f"/proc/{name}/cmdline", "rb") as f:
                argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        rest = stat[stat.rfind(")") + 2:].split()      # fields after "(comm)"
        found[int(name)] = dict(state=rest[0], ppid=int(rest[1]), pgid=int(rest[2]),
                                sid=int(rest[3]), tty=int(rest[4]), tpgid=int(rest[5]), argv=argv)
    return found


def descendants(procs, root, attached=False):
    """Every live process below `root` (zombies left out: they are only waiting to be reaped).
    attached=True leaves out what detached from the terminal (setsid), and what it started."""
    kids = {}
    for pid, p in procs.items():
        kids.setdefault(p["ppid"], []).append(pid)
    out, todo = set(), list(kids.get(root, []))
    while todo:
        pid = todo.pop()
        if pid in out:
            continue
        if attached and procs[pid]["tty"] == 0:
            continue
        if procs[pid]["state"] != "Z":
            out.add(pid)
        todo.extend(kids.get(pid, []))
    return out


def stop(procs, pids):
    """SIGTERM the deepest processes first, so each parent sees its children end before it is
    told to stop; SIGKILL any that are still there GRACE seconds later."""
    remaining, killed = set(pids), 0
    while remaining:
        parents = {procs[pid]["ppid"] for pid in remaining}
        leaves = [pid for pid in remaining if pid not in parents] or list(remaining)
        for pid in leaves:
            _signal(pid, signal.SIGTERM)
        deadline = time.monotonic() + GRACE
        while time.monotonic() < deadline and any(_alive(pid) for pid in leaves):
            time.sleep(0.05)
            reap()                      # our own children (the launcher's) stop being zombies
        for pid in leaves:
            if _alive(pid) and _signal(pid, signal.SIGKILL):
                killed += 1
        remaining -= set(leaves)
        remaining = {pid for pid in remaining if _alive(pid)}
    n = len(pids)
    return f"{n} process{'es' if n != 1 else ''}" + (f", {killed} killed" if killed else "")


def _signal(pid, sig):
    """Send sig. A root process left by a root app can't be signalled by the launcher's user,
    so ask sudo (passwordless on czero-os; elsewhere it just fails)."""
    try:
        os.kill(pid, sig)
        return True
    except PermissionError:
        r = subprocess.run(["sudo", "-n", "kill", f"-{sig.name[3:]}", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        return r.returncode == 0
    except OSError:
        return False


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
    except OSError:
        return False
    return stat[stat.rfind(")") + 2:].split()[0] != "Z"


def _tty_nr(tty):
    dev = os.stat(f"/dev/{tty}").st_rdev
    major, minor = os.major(dev), os.minor(dev)
    return (minor & 0xFF) | (major << 8) | ((minor & ~0xFF) << 12)


def _is_launcher(p):
    a = p["argv"]
    return len(a) == 2 and os.path.basename(a[1]) == "vibe" and "python" in os.path.basename(a[0])


def _is_login_shell(p):
    return bool(p["argv"]) and p["argv"][0] in ("-bash", "-sh", "-dash")
