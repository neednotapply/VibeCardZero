"""Every app keeps its own log, so bugs can be fixed on the device without copying anything.

    ~/.local/share/czero/logs/<app>.log    (root apps run with sudo log there too, as the user;
                                            root services without a user: /var/log/czero/)

Nothing to do in an app: tui.run() (and `vibe`, which runs apps through `python3 -m czero.apps`)
starts the log. It records:
  - each run: start (kit and Python versions, arguments) and end (normal, Ctrl+C or crash);
  - crashes, including errors before the app's screen appears (syntax and import errors), with
    the traceback, the last screen the user saw and the steps that led there;
  - errors the app survives: ui.guard() catches, menu values that fail, and warning dialogs
    (ui.message(..., warn=True)) shown while handling an exception, again with traceback;
  - anything written to stderr by the app or the commands it runs;
  - the app's own `logging` calls:  import logging; log = logging.getLogger(__name__)
                                    log.info("sent %s", code)
A log over 200 KB is moved to <app>.log.1 when the app next starts. App previews (CZERO_KEYS,
czero-preview) aren't logged: their output already shows everything.
"""
import atexit
import collections
import logging
import os
import pwd
import sys
import time
import traceback

from . import __version__

MAX_BYTES = 200 * 1024          # at start, a bigger log becomes <app>.log.1
RUN_MAX_BYTES = 2 * 1024 * 1024  # while running, a log this big is emptied (runaway output)
SYSTEM_DIR = "/var/log/czero"

_state = {"name": None, "path": None, "fd": None, "stderr": None, "t0": 0.0, "ended": False,
          "checked": 0.0}
_trail = collections.deque(maxlen=25)      # recent screens and choices, written with errors
_seen = {}                                 # error signature -> times seen (repeats aren't rewritten)
_screen = None                             # callable returning the current screen as text lines
_log = logging.getLogger("czero")


def _owner():
    """(home, uid, gid) of the person the app runs for: the sudo user when run as root."""
    if os.geteuid() == 0:
        user = os.environ.get("SUDO_USER")
        if not user or user == "root":
            return None, None, None
        try:
            pw = pwd.getpwnam(user)
            return pw.pw_dir, pw.pw_uid, pw.pw_gid
        except KeyError:
            return None, None, None
    return os.path.expanduser("~"), None, None


def log_dir():
    home, _, _ = _owner()
    return os.path.join(home, ".local/share/czero/logs") if home else SYSTEM_DIR


def path(name):
    """Where app `name` logs."""
    return os.path.join(log_dir(), f"{name}.log")


def short(p):
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p.startswith(home + "/") else p


def logs():
    """[(name, path, mtime, size)] of every app log, newest first."""
    found = []
    try:
        for fn in os.listdir(log_dir()):
            if fn.endswith(".log"):
                p = os.path.join(log_dir(), fn)
                st = os.stat(p)
                found.append((fn[:-4], p, st.st_mtime, st.st_size))
    except OSError:
        pass
    return sorted(found, key=lambda x: -x[2])


def tail(p, lines=300):
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 64 * 1024))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def last_crash(name):
    """The error that ended the app's last run ("ValueError: ..."), or None if it didn't crash."""
    text = tail(path(name), 400)
    begin = text.rfind(f" {name} started")
    if begin < 0:
        return None
    for line in text[begin:].splitlines():       # "---- 11-17 20:01:02 ir CRASHED: E: msg after 3 s"
        if line.startswith("---- ") and " CRASHED: " in line:
            return line.split(" CRASHED: ", 1)[1].rsplit(" after ", 1)[0]
    return None


# setup -----------------------------------------------------------------------------------
def start(name=None, args=None):
    """Start this process's log (once; later calls do nothing). Returns the log path or None."""
    if _state["name"] or os.environ.get("CZERO_KEYS") is not None:
        return _state["path"]
    if not name:
        if sys.argv[0] in ("", "-", "-c"):     # python3 -c / stdin: not an app
            return None
        name = os.path.splitext(os.path.basename(sys.argv[0]))[0]
    p = path(name)
    try:
        _makedirs(os.path.dirname(p))
        if os.path.exists(p) and os.path.getsize(p) > MAX_BYTES:
            os.replace(p, p + ".1")
        mode = 0o644 if p.startswith(SYSTEM_DIR + "/") else 0o600   # system logs: users may read
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    except OSError:
        return None            # no log is better than an app that won't start
    _chown(p)
    _state.update(name=name, path=p, fd=fd, t0=time.monotonic())
    before = tail(p, 400)
    last = before.rfind(f" {name} started")
    if last >= 0 and "\n---- " not in before[last:]:
        _write("---- (the run above has no end: it was killed, ran out of memory or lost power, "
               "or it is still running elsewhere)\n")
    handler = logging.StreamHandler(os.fdopen(os.dup(fd), "a", encoding="utf-8", errors="replace"))
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s",
                                           "%m-%d %H:%M:%S"))
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level == logging.WARNING:      # the default: let the app's info() through
        root.setLevel(logging.INFO)
    _write(f"\n---- {time.strftime('%Y-%m-%d %H:%M:%S')} {name} started (pid {os.getpid()}, "
           f"kit {__version__}, Python {sys.version.split()[0]}"
           + (f", args {list(args)}" if args else "") + ")\n")
    # stderr (Python's and that of every command the app runs) goes to the log too: on the
    # LCD it would only scribble over the screen. ui.shell gives commands the terminal back.
    try:
        sys.stderr.flush()
        _state["stderr"] = os.dup(2)
        os.dup2(fd, 2)
    except OSError:
        _state["stderr"] = None
    sys.excepthook = _excepthook
    atexit.register(_at_exit)
    return p


def _makedirs(d):
    _, uid, gid = _owner()
    missing = []
    while d and not os.path.isdir(d):
        missing.append(d)
        d = os.path.dirname(d)
    for d in reversed(missing):
        os.mkdir(d, 0o700 if d.endswith("/logs") else 0o755)
        if uid is not None:
            os.chown(d, uid, gid)


def _chown(p):
    _, uid, gid = _owner()
    if uid is not None:
        try:
            os.chown(p, uid, gid)
        except OSError:
            pass


def _write(text):
    if _state["fd"] is None:
        return
    try:
        os.write(_state["fd"], text.encode("utf-8", "replace"))
    except OSError:
        pass


def _stamp():
    return time.strftime("%m-%d %H:%M:%S")


# what tui reports --------------------------------------------------------------------------
def step(text):
    """Remember a screen or choice ("menu Infrared", "select Learn"), for context in errors."""
    _trail.append(f"{time.strftime('%H:%M:%S')} {text}")


def check_size():
    """Called often (tui does, on every key wait); looks every 10 s. A log that grew past
    RUN_MAX_BYTES during this run (an app or command spamming stderr) is emptied, with a note."""
    fd = _state["fd"]
    if fd is None or time.monotonic() - _state["checked"] < 10:
        return
    _state["checked"] = time.monotonic()
    try:
        if os.fstat(fd).st_size > RUN_MAX_BYTES:
            os.ftruncate(fd, 0)
            _write(f"{_stamp()} WARNING log emptied: it passed {RUN_MAX_BYTES // 1024 // 1024} MB "
                   f"during this run of {_state['name']} (something writes a lot to stderr)\n")
    except OSError:
        pass


def set_screen(fn):
    """fn() -> the current screen as a list of strings (tui registers it)."""
    global _screen
    _screen = fn


def info(text):
    if _state["fd"] is not None:
        _write(f"{_stamp()} INFO {text}\n")


def error(exc, where="", ui_context=True, level="ERROR"):
    """Log an exception the app survived, with traceback, recent steps and the screen.
    The same error from the same place is written in full once; repeats are only counted."""
    if _state["fd"] is None or exc is None or _logged(exc):
        return
    _mark(exc)
    tb = traceback.extract_tb(exc.__traceback__)
    # same place, same kind of error = same bug, even if the message varies (times, values)
    sig = (type(exc).__name__, tb[-1].filename if tb else str(exc)[:200], tb[-1].lineno if tb else 0)
    _seen[sig] = _seen.get(sig, 0) + 1
    if _seen[sig] > 1:
        if _seen[sig] in (2, 10, 100, 1000):
            _write(f"{_stamp()} {level} again (x{_seen[sig]}): {type(exc).__name__}: {exc}\n")
        return
    _write(f"{_stamp()} {level}{' in ' + where if where else ''}: {type(exc).__name__}: {exc}\n"
           + _indent("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
           + (_context() if ui_context else ""))


def warning(title, text):
    """A warning dialog was shown. Inside an except block, that exception is logged in full."""
    exc = sys.exc_info()[1]
    if exc is not None and not _logged(exc):
        error(exc, where=f"dialog {title!r}", level="WARNING")
    elif exc is None:
        flat = " ".join(str(text).split())
        _write(f"{_stamp()} WARNING dialog {title!r}: {flat[:300]}\n" + _context())


def _context():
    out = ""
    if _trail:
        out += "  steps before it:\n" + "".join(f"    {s}\n" for s in _trail)
    lines = []
    if _screen:
        try:
            lines = _screen()
        except Exception:
            lines = []
    while lines and not lines[-1].strip():
        lines.pop()
    if lines:
        out += "  screen:\n" + "".join(f"    |{line}\n" for line in lines)
    return out


def _indent(text):
    return "".join(f"  {line}\n" for line in text.rstrip("\n").split("\n"))


def _logged(exc):
    return getattr(exc, "_czero_logged", False)


def _mark(exc):
    try:
        exc._czero_logged = True
    except Exception:
        pass


# endings ----------------------------------------------------------------------------------
def _elapsed():
    s = int(time.monotonic() - _state["t0"])
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def ended(note="ended"):
    """Write the end-of-run line (once)."""
    if _state["fd"] is None or _state["ended"]:
        return
    _state["ended"] = True
    _write(f"---- {_stamp()} {_state['name']} {note} after {_elapsed()}\n")


def crashed(exc):
    """The app is dying of exc: log it in full and end the run."""
    if _state["fd"] is None:
        return
    if not _logged(exc):
        _mark(exc)
        _write(f"{_stamp()} CRASH: {type(exc).__name__}: {exc}\n"
               + _indent("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
               + _context())
    ended(f"CRASHED: {type(exc).__name__}: {str(exc)[:200]}")


def _excepthook(etype, exc, tb):
    if issubclass(etype, KeyboardInterrupt):
        ended("stopped by Ctrl+C")
        return
    crashed(exc)
    # tell whoever is at the terminal (the log has the details)
    msg = f"{_state['name']} crashed: {etype.__name__}: {exc}\n  details: {short(_state['path'])}\n"
    fd = _state["stderr"] if _state["stderr"] is not None else 2
    try:
        os.write(fd, msg.encode("utf-8", "replace"))
    except OSError:
        pass


def _at_exit():
    ended()


class terminal_stderr:
    """with log.terminal_stderr(): ... gives stderr back to the terminal (for a command that
    runs on it, like nano or a shell), then sends it to the log again."""

    def __enter__(self):
        if _state["stderr"] is not None:
            sys.stderr.flush()
            os.dup2(_state["stderr"], 2)
        return self

    def __exit__(self, *exc):
        if _state["stderr"] is not None:
            sys.stderr.flush()
            os.dup2(_state["fd"], 2)
        return False
