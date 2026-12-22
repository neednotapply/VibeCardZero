"""App packs: share apps between devices as one file.

A pack is a Python zip application (.pyz) holding one or more apps, a manifest (pack.json) and
a copy of the vibe kit. Make one with `vibe export <app>...` (or --all), or under Settings >
Share apps; packs are saved in ~/vibe-packs. Install one with `vibe import FILE|URL` or on the
same page. (Where there is no VibeCardZero Settings app, the launcher's menu has Share apps.)

A pack also works on a Cardputer that doesn't run VibeCardZero (M5's own image, say), or on any
Linux with Python 3. Copy it over and run it:

    python3 apps.pyz              choose which apps to install
    python3 apps.pyz --list       show what's inside
    python3 apps.pyz --all        install all of them (--force replaces apps that differ)
    python3 apps.pyz ir clock     install some of them

There it also installs the kit (~/.local/share/vibe/lib) and the launcher (~/.local/bin/vibe),
so the apps run the same way. Hardware can be set up differently on another OS, so apps that
only use the screen and keyboard are the safe bet there.

Packs made before the kit was renamed (it was called czero) still import: their apps `import czero`,
which the czero/ package next to the kit answers. New packs carry that package too, so those old
apps also run on a device without VibeCardZero.

A pack holds app files only: each app plus the _helper.py modules it imports from the apps
folder. Data an app keeps elsewhere stays behind. Apps are programs that run as you, so only
install packs from people you trust.

    from vibe import share
    share.exportable()                      # {name: meta} of your apps
    share.export(["ir"], folder=None)       # -> path of the new pack
    pack = share.read(path)                 # manifest + "path"; ValueError if not a pack
    share.prepare(pack)                     # kit + launcher on a non-VibeCardZero device -> notes
    share.install(pack, "ir", force=False)  # -> installed / updated / unchanged / differs
"""
import ast
import glob
import json
import os
import re
import shutil
import site
import sys
import tempfile
import time
import zipfile

from . import __version__, apps

FORMAT = 1
PACK_DIR = os.path.expanduser("~/vibe-packs")
SYSTEM_KIT = os.path.join(apps.SYSTEM_LIB, "vibe")
PORTABLE_LIB = os.path.expanduser("~/.local/share/vibe/lib")
LAUNCHER_PATH = os.path.expanduser("~/.local/bin/vibe")
# where the import page looks for packs: yours, home, downloads, USB drives
SEARCH = [PACK_DIR, "~", "~/Downloads", "/media/*", "/media/*/*", "/mnt", "/mnt/*", "/run/media/*/*"]
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")
HELPER_RE = re.compile(r"_[A-Za-z0-9_]{1,47}")
KIT_FILE_RE = re.compile(r"vibe/[A-Za-z0-9_]+\.py")
# The compatibility package for apps written when the kit was called czero (see czero/__init__.py)
# In the zip it is NOT stored as czero/__init__.py: a kit from before the rename takes every
# czero/*.py in a pack for its own kit files and would overwrite its real package with the shim.
SHIM_FILE = "czero/__init__.py"
SHIM_IN_PACK = "compat/czero/__init__.py"
OLD_SYSTEM = "/opt/czero"      # an older VibeCardZero device still has a real directory here
OLD_PORTABLE = os.path.expanduser("~/.local/share/czero")     # where an earlier pack put the kit
RESERVED = {"export", "import"}     # vibe subcommands, so no app can be called that
MAX_DOWNLOAD = 5 << 20

PACK_MAIN = """import sys
from vibe import share
sys.exit(share.pack_main(sys.argv[0], sys.argv[1:]))
"""

LAUNCHER = '''#!/usr/bin/env python3
"""vibe: app launcher, installed from an app pack (its kit is in ~/.local/share/vibe/lib)."""
import os
import sys

sys.path.insert(0, os.path.expanduser("~/.local/share/vibe/lib"))
from vibe.launcher import main  # noqa: E402

sys.exit(main())
'''

STATE_TEXT = {"new": "new", "same": "installed", "differs": "yours differs", "system": "system name"}
RESULT_TEXT = {"installed": "installed", "updated": "replaced (yours kept as .bak)",
               "unchanged": "already installed", "differs": "kept yours"}


def short(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _write(path, data, mode=0o644):
    """Write a file atomically (no half-written app if something fails)."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".vibe-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# export ------------------------------------------------------------------------------
def _my_app_files():
    try:
        return [fn for fn in sorted(os.listdir(apps.USER_DIR))
                if fn.endswith(".py") and NAME_RE.fullmatch(fn[:-3]) and fn[:-3] not in RESERVED]
    except OSError:
        return []


def exportable():
    """Your apps (the ones in ~/.local/share/vibe/apps), by name."""
    return {fn[:-3]: apps.read_meta(os.path.join(apps.USER_DIR, fn)) for fn in _my_app_files()}


def _helpers(path, seen=None):
    """Names of the _helper files in the apps folder that this file imports, or names in a string
    of its own ("_frotz_run.py", to run it as a program), and theirs."""
    seen = set() if seen is None else seen
    try:
        tree = ast.parse(open(path, encoding="utf-8").read(), path)
    except (OSError, SyntaxError, ValueError):
        return seen
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            mods = [node.module.split(".")[0]]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith(".py"):
            mods = [node.value[:-3]]
        else:
            continue
        for mod in mods:
            f = os.path.join(apps.USER_DIR, mod + ".py")
            if HELPER_RE.fullmatch(mod) and mod not in seen and os.path.isfile(f):
                seen.add(mod)
                _helpers(f, seen)
    return seen


def export(names, folder=None):
    """Pack these apps of yours into one file in folder (default ~/vibe-packs). Returns its path."""
    mine = exportable()
    names = list(dict.fromkeys(names))
    if not names:
        raise ValueError("no apps to export")
    unknown = [n for n in names if n not in mine]
    if unknown:
        raise ValueError(f"not one of your apps: {', '.join(unknown)}")
    files, entries = {}, []
    for n in names:
        m = mine[n]
        helpers = sorted(_helpers(m["path"]))
        entries.append({"name": n, "title": str(m["TITLE"]), "description": str(m["DESCRIPTION"]),
                        "root": bool(m["ROOT"]), "helpers": helpers})
        files[n] = m["path"]
        for h in helpers:
            files[h] = os.path.join(apps.USER_DIR, h + ".py")
    manifest = {"format": FORMAT, "kit": __version__, "exported": time.strftime("%Y-%m-%d %H:%M"),
                "apps": entries}
    folder = os.path.expanduser(folder or PACK_DIR)
    os.makedirs(folder, exist_ok=True)
    stem = names[0] if len(names) == 1 else time.strftime("apps-%Y%m%d-%H%M")
    path, i = os.path.join(folder, stem + ".pyz"), 2
    while os.path.exists(path):
        path, i = os.path.join(folder, f"{stem}-{i}.pyz"), i + 1
    kit = os.path.dirname(os.path.realpath(__file__))
    tmp = path + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(b"#!/usr/bin/env python3\n")     # so ./pack.pyz runs as well
            with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("__main__.py", PACK_MAIN)
                z.writestr("pack.json", json.dumps(manifest, indent=1))
                for n, src in files.items():
                    z.write(src, f"apps/{n}.py")
                for fn in sorted(os.listdir(kit)):
                    if KIT_FILE_RE.fullmatch("vibe/" + fn):
                        z.write(os.path.join(kit, fn), "vibe/" + fn)
                shim = os.path.join(os.path.dirname(kit), SHIM_FILE)
                if os.path.isfile(shim):
                    z.write(shim, SHIM_IN_PACK)
        os.chmod(tmp, 0o755)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


# import ------------------------------------------------------------------------------
def read(path):
    """Open a pack: its manifest with "path" added. Raises ValueError if it isn't a usable pack."""
    try:
        with zipfile.ZipFile(path) as z:
            man = json.loads(z.read("pack.json"))
            inside = set(z.namelist())
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as e:
        raise ValueError(f"{short(path)} isn't an app pack ({e.__class__.__name__})") from e
    if not isinstance(man, dict) or not isinstance(man.get("apps"), list):
        raise ValueError(f"{short(path)} isn't an app pack (no app list)")
    if not isinstance(man.get("format"), int) or man["format"] > FORMAT:
        raise ValueError("this pack is from a newer vibe: update this device first")
    for a in man["apps"]:
        name = a.get("name") if isinstance(a, dict) else None
        helpers = a.get("helpers", []) if isinstance(a, dict) else None
        ok = (isinstance(name, str) and NAME_RE.fullmatch(name) and name not in RESERVED
              and isinstance(helpers, list)
              and all(isinstance(h, str) and HELPER_RE.fullmatch(h) for h in helpers)
              and all(f"apps/{f}.py" in inside for f in [name] + helpers))
        if not ok:
            raise ValueError(f"damaged pack (entry {name!r})")
        a["title"] = str(a.get("title") or name)
        a["description"] = str(a.get("description") or "")
        a["root"] = bool(a.get("root"))
    man["path"] = os.path.abspath(path)
    return man


def state(pack, entry):
    """'new', 'same' (installed and identical), 'differs' (you have a different app of that
    name) or 'system' (the name of a system app, which an import must not hide)."""
    name = entry["name"]
    if os.path.exists(os.path.join(apps.SYSTEM_DIR, name + ".py")):
        return "system"
    with zipfile.ZipFile(pack["path"]) as z:
        same = all(_read(os.path.join(apps.USER_DIR, f + ".py")) == z.read(f"apps/{f}.py")
                   for f in [name] + entry["helpers"])
    if same:
        return "same"
    return "differs" if os.path.exists(os.path.join(apps.USER_DIR, name + ".py")) else "new"


def install(pack, name, force=False):
    """Install one app (and its helpers) from a pack into your apps folder. Returns 'installed',
    'updated' (replaced yours, kept as <file>.bak), 'unchanged', or 'differs': you have a
    different app of that name, so nothing changed (force=True replaces it)."""
    entry = next((a for a in pack["apps"] if a["name"] == name), None)
    if entry is None:
        raise ValueError(f"no app {name!r} in this pack")
    st = state(pack, entry)
    if st == "system":
        raise ValueError(f"{name} is the name of a system app")
    if st == "same":
        return "unchanged"
    if st == "differs" and not force:
        return "differs"
    os.makedirs(apps.USER_DIR, exist_ok=True)
    with zipfile.ZipFile(pack["path"]) as z:
        for f in [name] + entry["helpers"]:
            data = z.read(f"apps/{f}.py")
            dest = os.path.join(apps.USER_DIR, f + ".py")
            old = _read(dest)
            if old == data:
                continue
            if old is not None:
                _write(dest + ".bak", old)
            _write(dest, data, 0o755)
    return "updated" if st == "differs" else "installed"


def _kit_version(init_path):
    m = re.search(r'^__version__\s*=\s*["\']([0-9.]+)["\']', (_read(init_path) or b"").decode(errors="replace"), re.M)
    return m.group(1) if m else None


def _vkey(version):
    return tuple(int(x) for x in re.findall(r"\d+", version or ""))


def _merge_dirs(src, dst):
    """Move what is in src into dst without overwriting anything there. What can't move (the name
    is taken) stays in src, which is removed only when it ends up empty."""
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(src):
        a, b = os.path.join(src, name), os.path.join(dst, name)
        if os.path.isdir(a) and not os.path.islink(a) and os.path.isdir(b) and not os.path.islink(b):
            _merge_dirs(a, b)
        elif not os.path.lexists(b):
            os.rename(a, b)
    try:
        os.rmdir(src)
    except OSError:
        pass


def _migrate_portable():
    """A device that got its kit from a pack made before the rename keeps it in
    ~/.local/share/czero. Move the apps and logs to ~/.local/share/vibe, drop the old kit (and the
    czero.pth that points at it, which would be found ahead of the new one), and leave
    ~/.local/share/czero as a link to the new folder. Returns notes."""
    old, new = OLD_PORTABLE, os.path.dirname(PORTABLE_LIB)
    if not os.path.isdir(old) or os.path.islink(old):
        return []
    notes = [f"moved {short(old)} to {short(new)}"]
    shutil.rmtree(os.path.join(old, "lib"), ignore_errors=True)
    _merge_dirs(old, new)
    if os.path.isdir(old):      # a name was in use in both: keep the old copy, away from the link
        keep = f"{old}-leftovers-{time.strftime('%Y%m%d-%H%M%S')}"
        os.rename(old, keep)
        notes.append(f"some old files stayed in {short(keep)}")
    try:
        os.symlink(os.path.basename(new), old)
    except OSError:
        pass
    try:
        os.remove(os.path.join(site.getusersitepackages(), "czero.pth"))
    except (OSError, AttributeError):
        pass
    return notes


def prepare(pack):
    """On a device without VibeCardZero, set up what the apps need: the pack's vibe kit (unless a
    newer one is already there), the czero package for old apps and the vibe launcher. First moves
    an earlier pack install from its old czero folders. Returns notes on what it did."""
    if os.path.isdir(SYSTEM_KIT):
        return []
    if not os.path.islink(OLD_SYSTEM) and os.path.isdir(os.path.join(OLD_SYSTEM, "lib", "czero")):
        raise ValueError("this is a VibeCardZero from before the rename: update it first with "
                         "curl -fsSL https://raw.githubusercontent.com/neednotapply/VibeCardZero/"
                         "main/install.sh | sudo bash, then run the pack again")
    notes = _migrate_portable()
    dest = os.path.join(PORTABLE_LIB, "vibe")
    have = _kit_version(os.path.join(dest, "__init__.py"))
    if have is None or _vkey(have) < _vkey(pack.get("kit")):
        with zipfile.ZipFile(pack["path"]) as z:
            kit = [n for n in z.namelist() if KIT_FILE_RE.fullmatch(n)]
            if "vibe/__init__.py" not in kit:
                raise ValueError("this pack has no vibe kit (it was made before the rename: "
                                 "run it with python3 on its own to install it)")
            os.makedirs(dest, exist_ok=True)
            for n in kit:
                _write(os.path.join(dest, n.split("/", 1)[1]), z.read(n))
            shim = z.read(SHIM_IN_PACK) if SHIM_IN_PACK in z.namelist() else None
        notes.append(f"vibe kit {pack.get('kit', '?')} in {short(dest)}")
    else:
        shim = None
    # Always repaired, even with no newer kit: an older pack run since then may have put its own
    # kit, czero.pth or link back.
    if shim is None:
        shim = _read(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                  SHIM_FILE))
    if shim is not None and _read(os.path.join(PORTABLE_LIB, SHIM_FILE)) != shim:
        os.makedirs(os.path.join(PORTABLE_LIB, "czero"), exist_ok=True)
        _write(os.path.join(PORTABLE_LIB, SHIM_FILE), shim)
    try:
        os.remove(os.path.join(site.getusersitepackages(), "czero.pth"))
    except (OSError, AttributeError):
        pass
    if os.path.islink(OLD_PORTABLE) and os.readlink(OLD_PORTABLE) != os.path.basename(os.path.dirname(PORTABLE_LIB)):
        os.remove(OLD_PORTABLE)
    if not os.path.lexists(OLD_PORTABLE):
        try:
            os.symlink(os.path.basename(os.path.dirname(PORTABLE_LIB)), OLD_PORTABLE)
        except OSError:
            pass
    try:    # lets apps started directly (python3 app.py) import vibe too
        sp = site.getusersitepackages()
        line = (PORTABLE_LIB + "\n").encode()
        if _read(os.path.join(sp, "vibe.pth")) != line:
            os.makedirs(sp, exist_ok=True)
            _write(os.path.join(sp, "vibe.pth"), line)
    except (OSError, AttributeError):
        pass
    if _read(LAUNCHER_PATH) != LAUNCHER.encode():
        os.makedirs(os.path.dirname(LAUNCHER_PATH), exist_ok=True)
        _write(LAUNCHER_PATH, LAUNCHER.encode(), 0o755)
        notes.append(f"vibe launcher in {short(LAUNCHER_PATH)}")
    return notes


def find_packs():
    """.pyz files in the usual places: ~/vibe-packs, home, ~/Downloads, drives under /media, /mnt."""
    seen, found = set(), []
    for pattern in SEARCH:
        for d in sorted(glob.glob(os.path.expanduser(pattern))):
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for fn in names:
                p = os.path.join(d, fn)
                if fn.endswith(".pyz") and os.path.realpath(p) not in seen and os.path.isfile(p):
                    seen.add(os.path.realpath(p))
                    found.append(p)
    return found


def fetch(url):
    """Download a pack (http or https) into a temporary file and return its path."""
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "vibe-import"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("that's over 5 MB: too big for an app pack")
    fd, tmp = tempfile.mkstemp(prefix="vibe-pack-", suffix=".pyz")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return tmp


# command line: `vibe export`, `vibe import`, `python3 pack.pyz` ---------------------------
USAGE_EXPORT = """usage: vibe export <app>... [--to FOLDER]
       vibe export --all [--to FOLDER]
Packs apps of yours into one .pyz file to share (default folder ~/vibe-packs)."""

USAGE_IMPORT = """usage: vibe import <file.pyz | URL> [--list | --all | <app>...] [--force]
Installs apps from an app pack. With no choice given, it asks which.
--force replaces apps of yours that differ (yours are kept as .bak)."""


def cli(args):
    """`vibe export ...` and `vibe import ...`. Returns the exit code."""
    try:
        return _cli_export(args[1:]) if args[0] == "export" else _cli_import(args[1:])
    except (ValueError, OSError) as e:
        print(f"vibe {args[0]}: {e}", file=sys.stderr)
        return 1


def _cli_export(args):
    folder, names, everything = None, [], False
    it = iter(args)
    for a in it:
        if a == "--all":
            everything = True
        elif a in ("--to", "-o"):
            folder = next(it, None)
        elif a.startswith("-"):
            print(USAGE_EXPORT)
            return 2
        else:
            names.append(a)
    if everything:
        names = sorted(exportable())
    if not names:
        print(USAGE_EXPORT)
        print("\nYour apps: " + (", ".join(sorted(exportable())) or "none yet"))
        return 2
    path = export(names, folder)
    print(f"Packed {len(names)} app{'s' if len(names) != 1 else ''} into {short(path)}")
    print("Install it elsewhere with: vibe import <file>\nOn a device without vibe: python3 <file>")
    return 0


def _flags(args):
    words, opts = [], set()
    for a in args:
        if a in ("--list", "--all", "--force"):
            opts.add(a)
        elif a.startswith("-"):
            return None, None
        else:
            words.append(a)
    return words, opts


def _cli_import(args):
    words, opts = _flags(args)
    if not words:
        print(USAGE_IMPORT)
        packs = find_packs()
        if packs and words is not None:
            print("\nPacks found:\n" + "\n".join("  " + short(p) for p in packs))
        return 2
    source, names = words[0], words[1:]
    downloaded = re.match(r"https?://", source) is not None
    path = fetch(source) if downloaded else os.path.expanduser(source)
    try:
        return _install_flow(read(path), names, opts)
    finally:
        if downloaded:
            os.remove(path)


def pack_main(path, argv):
    """What a pack does when run: python3 pack.pyz [--list | --all | app...] [--force]."""
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0
    words, opts = _flags(argv)
    if words is None:
        print("usage: python3 pack.pyz [--list | --all | <app>...] [--force]")
        return 2
    try:
        return _install_flow(read(path), words, opts)
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _ask(prompt):
    try:
        return input(prompt).strip().lower()
    except EOFError:
        return "q"


def _install_flow(pack, names, opts):
    entries = pack["apps"]
    print(f"App pack: {len(entries)} app{'s' if len(entries) != 1 else ''}, "
          f"exported {pack.get('exported', '?')}")
    for i, a in enumerate(entries, 1):
        tags = [STATE_TEXT[state(pack, a)]] + (["root"] if a["root"] else [])
        print(f" {i:2} {a['name']:<14.14} {a['title']:<16.16} {', '.join(tags)}")
    if "--list" in opts:
        return 0
    if "--all" in opts:
        chosen = [a["name"] for a in entries]
    elif names:
        unknown = [n for n in names if n not in {a["name"] for a in entries}]
        if unknown:
            raise ValueError(f"not in this pack: {', '.join(unknown)}")
        chosen = list(dict.fromkeys(names))
    elif sys.stdin.isatty():
        chosen = None
        while chosen is None:
            ans = _ask("Install which? Enter=all, 1 3=some, q=quit: ")
            if ans in ("q", "quit", "n", "no"):
                return 0
            if not ans:
                chosen = [a["name"] for a in entries]
                continue
            picks = ans.replace(",", " ").split()
            if all(p.isdigit() and 1 <= int(p) <= len(entries) for p in picks):
                chosen = [entries[int(p) - 1]["name"] for p in dict.fromkeys(picks)]
            else:
                print("Type numbers from the list, Enter for all, or q.")
    else:
        print("Say which to install: --all, or app names.")
        return 2
    for note in prepare(pack):
        print(f"Set up: {note}")
    code, added = 0, False
    for n in chosen:
        try:
            r = install(pack, n, force="--force" in opts)
            if r == "differs" and sys.stdin.isatty() and _ask(
                    f"Your {n} differs from the pack's. Replace it? [y/N] ").startswith("y"):
                r = install(pack, n, force=True)
        except ValueError as e:
            r, code = f"skipped: {e}", 1
        added = added or r in ("installed", "updated")
        hint = " (--force replaces it)" if r == "differs" and not sys.stdin.isatty() else ""
        print(f"  {n}: {RESULT_TEXT.get(r, r)}{hint}")
    if added:
        if os.path.isdir(SYSTEM_KIT):
            print("Open them from the vibe menu, or run: vibe <name>")
        else:
            print("Run vibe to open them. If the shell can't find vibe yet, log in again "
                  "or run ~/.local/bin/vibe")
    return code


# the Share apps page -------------------------------------------------------------------------
def run():
    """The Share apps page on its own screen: `python3 -m vibe.share`. Settings opens it this
    way, as the user rather than root, so it sees their apps and the files it writes are theirs."""
    from . import tui
    try:
        tui.run(lambda ui: ui.menu("Share apps", lambda: page(ui)))
    except KeyboardInterrupt:
        pass


def page(ui):
    """Items for the Share apps page (in Settings, or the launcher where Settings is missing)."""
    from .tui import Action, Info
    return [
        Action("Export all my apps", lambda: _ui_export(ui, sorted(exportable())),
               detail=lambda: (lambda n: f"{n} app{'s' if n != 1 else ''}")(len(_my_app_files()))),
        Action("Export one app", lambda: _ui_export_one(ui)),
        Action("Import a pack", lambda: _ui_import(ui), detail=lambda: f"{len(find_packs())} found"),
        Action("Import from a path or URL", lambda: _ui_import_typed(ui)),
        Info("Packs are saved in", lambda: short(PACK_DIR)),
    ]


def _ui_export(ui, names):
    if not names:
        ui.message("Export", "You have no apps of your own yet. Apps you (or Claude) make "
                             "live in ~/.local/share/vibe/apps.")
        return
    ui.busy("Export", f"Packing {len(names)} app{'s' if len(names) != 1 else ''}...")
    path = export(names)
    ui.message("Exported", f"{len(names)} app{'s' if len(names) != 1 else ''} saved as\n"
                           f"{short(path)}\n\nCopy that file to another device. With vibe: "
                           f"Settings > Share apps, or vibe import FILE. Without vibe: python3 FILE")


def _ui_export_one(ui):
    mine = exportable()
    if not mine:
        return _ui_export(ui, [])
    names = sorted(mine, key=lambda n: str(mine[n]["TITLE"]).lower())
    i = ui.choose("Export which app?", [f"{mine[n]['TITLE']} ({n})" for n in names])
    if i is not None:
        _ui_export(ui, [names[i]])


def _ui_import(ui):
    packs = find_packs()
    if not packs:
        ui.message("Import", f"No packs (.pyz files) found. Put them in {short(PACK_DIR)}, your "
                             "home folder or on a USB drive mounted under /media or /mnt, or use "
                             "Import from a path or URL.")
        return
    i = ui.choose("Import which pack?", [short(p) for p in packs])
    if i is not None:
        _ui_pack(ui, packs[i])


def _ui_import_typed(ui):
    src = (ui.input("Import", "Path or URL of an app pack (.pyz):") or "").strip()
    if not src:
        return
    if re.match(r"https?://", src):
        ui.busy("Import", "Downloading...")
        path = fetch(src)
        try:
            _ui_pack(ui, path, src.rstrip("/").rsplit("/", 1)[-1])
        finally:
            os.remove(path)
    else:
        _ui_pack(ui, os.path.expanduser(src))


def _ui_pack(ui, path, label=None):
    from .tui import Action, Info
    pack = read(path)

    def run(names):
        lines = [f"Set up: {note}" for note in prepare(pack)]
        for n in names:
            try:
                r = install(pack, n)
                if r == "differs" and ui.confirm(
                        "Replace?", f"Your app '{n}' differs from the one in this pack. Replace "
                                    f"it? Yours is kept as {n}.py.bak."):
                    r = install(pack, n, force=True)
            except ValueError as e:
                r = f"skipped, {e}"
            lines.append(f"{n}: {RESULT_TEXT.get(r, r)}")
        ui.message("Import", "\n".join(lines) + "\n\nNew apps show up in the launcher menu.")

    def build():
        entries = pack["apps"]
        items = [Action(f"Install all ({len(entries)})", lambda: run([a["name"] for a in entries]))]
        for a in entries:
            items.append(Action(a["title"][:28], lambda a=a: run([a["name"]]),
                                detail=lambda a=a: STATE_TEXT[state(pack, a)] + (", root" if a["root"] else "")))
        items.append(Info("Exported", lambda: pack.get("exported", "?")))
        items.append(Info("Apps run as you: trust the sender", lambda: ""))
        return items

    ui.menu((label or os.path.basename(path))[:30], build, hints="Enter:install  Esc:back")


if __name__ == "__main__":
    run()
