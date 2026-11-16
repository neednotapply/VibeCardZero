#!/usr/bin/env python3
"""Drive czero.tui in a 53x14 pseudo-terminal with scripted keys; fail on any traceback.

Usage: tui-smoke-test.py <repo_root>
"""
import os
import pty
import select
import struct
import sys
import time
import fcntl
import termios

ROOT = sys.argv[1] if len(sys.argv) > 1 else "."

APP = r'''
import sys
sys.path.insert(0, sys.argv[1])
from czero import tui
st = {"v": 50, "on": False, "c": "a", "log": []}
def main(ui):
    ui.menu("Smoke", [
        tui.Slider("Level", lambda: st["v"], lambda v: st.update(v=v)),
        tui.Toggle("Flag", lambda: st["on"], lambda v: st.update(on=v)),
        tui.Choice("Pick", ["a", "b", "c"], lambda: st["c"], lambda v: st.update(c=v)),
        tui.Info("Info", lambda: "x" * 80),
        tui.Action("Ask", lambda: st["log"].append(ui.input("In", "type:", "", password=False))),
        tui.Action("Choose", lambda: st["log"].append(ui.choose("Ch", [f"item {i}" for i in range(40)]))),
        tui.Action("Confirm", lambda: st["log"].append(ui.confirm("Q", "sure?"))),
        tui.Action("Boom", lambda: ui.guard(lambda: 1 / 0)),
        tui.Submenu("Sub", lambda ui: [tui.Info("deep", lambda: "ok")]),
    ])
tui.run(main)
print("RESULT", st)
'''

KEYS = [
    "c", "c", "z",            # slider +5 +5 -5 -> 55
    "x", "\r",                # toggle on
    "x", "c",                 # choice -> b
    "x", "x", "\r", "hi!", "\r",           # input "hi!"
    "x", "\r", "x", "x", "\r",              # choose -> item 2
    "x", "\r", "\r",                        # confirm (default No) -> False
    "x", "\r", "\r",                        # guard shows error, dismiss
    "x", "\r", "\x1b",                      # submenu in/out
    "\x1b",                                 # quit
]


def main():
    pid, fd = pty.fork()
    if pid == 0:
        os.environ.update(TERM="linux", LINES="14", COLUMNS="53")
        os.execvp(sys.executable, [sys.executable, "-c", APP, os.path.join(ROOT, "rootfs/opt/czero/lib")])
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 14, 53, 0, 0))
    out = b""

    def drain(t=0.25):
        nonlocal out
        end = time.time() + t
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if r:
                try:
                    out += os.read(fd, 65536)
                except OSError:
                    return

    drain(1.0)
    for k in KEYS:
        os.write(fd, k.encode())
        drain(0.15)
    drain(1.0)
    _, status = os.waitpid(pid, 0)
    text = out.decode("utf-8", "replace")
    tail = text[text.rfind("RESULT"):] if "RESULT" in text else text[-600:]
    print(tail.strip()[:400])
    if "Traceback" in text or "RESULT" not in text:
        print("SMOKE TEST FAILED")
        sys.exit(1)
    print("smoke test ok, exit status", status)


if __name__ == "__main__":
    main()
