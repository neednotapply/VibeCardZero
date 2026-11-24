"""Find czero apps: single Python files, no build step.

    from czero import apps
    apps.discover()            # {name: meta} for every app, user apps override system ones
    apps.find("settings")      # meta dict or None
    apps.command(meta)         # argv that runs it (adds sudo for ROOT apps)

    python3 -m czero.apps APP.py [args]    run an app with its log started first (czero.log), so
                                           even a syntax or import error is recorded. vibe uses it.

Metadata comes from module-level constants, read with ast (the file is never imported):
    TITLE = "My app"       menu label (default: file name)
    DESCRIPTION = "..."    one line (default: first line of the module docstring)
    ROOT = True            run with sudo
    HIDDEN = True          keep out of the launcher menu
"""
import ast
import os
import sys

SYSTEM_DIR = "/opt/czero/apps"
USER_DIR = os.path.expanduser("~/.local/share/czero/apps")
APP_DIRS = [SYSTEM_DIR, USER_DIR]
SYSTEM_LIB = "/opt/czero/lib"
# The folder holding the czero package in use: SYSTEM_LIB on czero-os, or
# ~/.local/share/czero/lib where an app pack installed the kit on another OS (see czero.share)
LIB_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


_meta_cache = {}    # path -> ((st_mtime_ns, st_size), meta): files are re-parsed only when they change


def read_meta(path):
    """Metadata of one app file, cached per path while its mtime and size stay the same."""
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        _meta_cache.pop(path, None)
        return _read_meta(path)
    hit = _meta_cache.get(path)
    if hit and hit[0] == sig:
        return dict(hit[1])
    meta = _read_meta(path)
    _meta_cache[path] = (sig, meta)
    return dict(meta)


def _read_meta(path):
    meta = {"name": os.path.splitext(os.path.basename(path))[0], "path": path}
    meta.update(TITLE=meta["name"].replace("_", " ").capitalize(), DESCRIPTION="", ROOT=False, HIDDEN=False)
    try:
        tree = ast.parse(open(path, encoding="utf-8").read(), path)
    except (OSError, SyntaxError, ValueError) as e:
        meta["DESCRIPTION"] = f"(broken: {e.__class__.__name__})"
        return meta
    doc = ast.get_docstring(tree)
    if doc:
        meta["DESCRIPTION"] = doc.strip().splitlines()[0]
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            key = node.targets[0].id
            if key in ("TITLE", "DESCRIPTION", "ROOT", "HIDDEN"):
                try:
                    meta[key] = ast.literal_eval(node.value)
                except ValueError:
                    pass
    return meta


def discover():
    found, seen = {}, set()
    for d in APP_DIRS:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for fn in names:
            if fn.endswith(".py") and not fn.startswith("_"):
                m = read_meta(os.path.join(d, fn))
                seen.add(m["path"])
                found[m["name"]] = m
    for path in [p for p in _meta_cache if p not in seen]:    # forget apps that are gone
        del _meta_cache[path]
    return found


def find(name_or_path):
    """An app by name (`settings`) or by path to a .py file."""
    if name_or_path.endswith(".py") and os.path.exists(name_or_path):
        return read_meta(os.path.abspath(name_or_path))
    return discover().get(name_or_path)


def command(meta, preserve_env=("TERM", "LANG")):
    cmd = [sys.executable, "-m", "czero.apps", meta["path"]]
    if LIB_DIR != SYSTEM_LIB:   # kit from an app pack: point the app (and root's Python) at it
        cmd = ["env", f"PYTHONPATH={LIB_DIR}"] + cmd
    if meta["ROOT"] and os.geteuid() != 0:
        cmd = ["sudo", "--preserve-env=" + ",".join(preserve_env)] + cmd
    return cmd


def _stop_on_sigterm(signum, frame):
    """SIGTERM (Home, i.e. holding Esc, or shutdown) ends the app the way an exception would:
    its finally blocks run, curses gives the screen back and the log gets its end line."""
    import signal
    from . import log
    signal.signal(signal.SIGTERM, signal.SIG_IGN)      # once: don't cut the cleanup short
    log.ended("stopped by SIGTERM (Home, or the system shutting down)")
    raise SystemExit(128 + signum)


def run_file(path, args=()):
    """Run an app file as __main__, as `python3 APP.py` would, but with its log started first."""
    import runpy
    import signal
    from . import log
    path = os.path.abspath(path)
    name = os.path.splitext(os.path.basename(path))[0]
    log.start(name, args)
    if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
        signal.signal(signal.SIGTERM, _stop_on_sigterm)
    sys.argv = [path] + list(args)
    sys.path[0] = os.path.dirname(path)      # so the app can import its _helper modules
    try:
        runpy.run_path(path, run_name="__main__")
    except SystemExit as e:
        if e.code not in (None, 0):
            log.ended(f"exited with {e.code!r}")
        raise


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python3 -m czero.apps APP.py [args]")
    run_file(sys.argv[1], sys.argv[2:])
