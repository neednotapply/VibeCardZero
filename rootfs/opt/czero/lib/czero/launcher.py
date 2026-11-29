"""vibe: the app launcher. /usr/local/bin/vibe runs main().

  vibe                     pick an app from a menu (it opens on the screen at boot)
  vibe <app> [args]        run an app directly, e.g. `vibe settings`
  vibe --list              list apps
  vibe export <app>...     pack apps into one file to share (--all: every app of yours)
  vibe import <file|url>   install apps from a pack (--list, --all or app names; --force)

An app is a single Python file in /opt/czero/apps (system) or ~/.local/share/czero/apps
(yours; same name overrides the system one). No build step: drop a file in, it shows up.
Optional constants at the top of the file, read without importing it:
    TITLE = "My app"            menu label (default: file name)
    DESCRIPTION = "..."         one-line description
    ROOT = True                 run with sudo
    HIDDEN = True               keep out of the menu
Use `from czero import tui` for the UI kit and `czero.board`, `czero.audio`, ... for hardware.
See an app's screens without the LCD: czero-preview <app> [keys...]

In the menu, Enter runs an app. Ctrl+C or "Shell" leaves the launcher for the command
line (type vibe, or hold Esc, to come back). Holding Esc anywhere closes the app in front and
comes back here (czero.home). Esc, q and Backspace do nothing on this screen, so a stray key
can't drop you out of it. Settings > Share apps exports and imports app packs (see czero.share);
where there is no Settings app (a pack installed on M5's OS), the menu has Share apps itself.
Apps run through `python3 -m czero.apps`, which starts their log (czero.log); if one crashes,
the launcher says so and where its log is.

One app at a time (czero.home): the launcher adopts whatever an app detaches, and when the app
ends it ends everything the app left running. Ctrl+Z doesn't park an app or the launcher.
"""
import os
import sys
import time

from .apps import command, discover


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if args and args[0] in ("export", "import"):
        from . import share
        return share.cli(args)
    apps = discover()
    if args and args[0] == "--list":
        for m in apps.values():
            print(f"{m['name']:16} {m['TITLE']:20} {m['DESCRIPTION']}")
        return 0
    if args:
        meta = apps.get(args[0])
        if not meta:
            sys.exit(f"vibe: no app named {args[0]!r} (try vibe --list)")
        cmd = command(meta)
        os.execvp(cmd[0], cmd + args[1:])
    return menu()


def run_app(ui, meta):
    """Run an app from the menu. If it crashes, say so: otherwise the menu just comes back and
    the error is lost. Every app keeps a log (czero.log), which Claude can read to fix it."""
    from . import home, log
    home.reap()
    started = time.time()
    code = ui.shell(command(meta), pause=False)
    left = home.end_leftovers()     # one app at a time: nothing it started keeps running
    if left:
        log.info(f"{meta['name']} left processes running; ended them ({left})")
    if code in (0, 130, -2):        # fine, or stopped with Ctrl+C
        return
    if home.stopped_by_home(started):
        log.info(f"{meta['name']} closed by Home (held Esc), exit {code}")
        return
    why = log.last_crash(meta["name"])
    ui.message(f"{meta['TITLE']} stopped",
               (f"It crashed: {why[:160]}" if why else f"It stopped with an error (exit {code}).")
               + f"\n\nDetails are in its log: {log.short(log.path(meta['name']))}"
               + f"\n\nTo fix it, open Claude and ask it to fix {meta['name']}: it reads the log.",
               warn=True)


def _no_suspend(signum, frame):
    """Ctrl+Z at the launcher: nothing to suspend to (a handler, not SIG_IGN, so apps start
    with the default)."""


def menu():
    import signal
    from . import home, tui
    home.become_subreaper()
    signal.signal(signal.SIGTSTP, _no_suspend)

    def share_page(ui):
        from . import share
        return share.page(ui)

    def build(ui):
        items = []
        apps = discover()
        for m in sorted(apps.values(), key=lambda m: m["TITLE"].lower()):    # alphabetical
            if not m["HIDDEN"]:
                items.append(tui.Action(m["TITLE"], lambda m=m: run_app(ui, m)))
        if "settings" not in apps:   # Share apps lives in Settings; without it (a pack on M5's OS), here
            items.append(tui.Submenu("Share apps", share_page))
        items.append(tui.Action("Shell (exit launcher)", lambda: sys.exit(0)))
        return items

    try:
        tui.run(lambda ui: ui.menu("VibeCardZero", lambda: build(ui), back=False,
                                   hints="Enter:run  Ctrl+C:shell"))
    except KeyboardInterrupt:    # Ctrl+C is how you leave the launcher: no traceback
        pass
    return 0
