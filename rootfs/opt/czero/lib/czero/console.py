"""Put the Linux text console on the LCD or on HDMI.

Both the SPI LCD (panel-mipi-dbi) and the HDMI output (vc4) register framebuffers, and
their numbering depends on probe order, so the mapping is done by device instead of
by number: the LCD is the framebuffer whose parent is the SPI device.
"""
import glob
import os
import subprocess

from . import board

TTYS = range(1, 7)


def framebuffers():
    """{'lcd': 'fb1', 'hdmi': 'fb0'} for whatever exists right now."""
    found = {}
    for path in sorted(glob.glob("/sys/class/graphics/fb[0-9]*")):
        name = os.path.basename(path)
        try:
            dev = os.path.realpath(os.path.join(path, "device"))
        except OSError:
            continue
        if "/spi" in dev:
            found.setdefault("lcd", name)
        else:
            found.setdefault("hdmi", name)
    return found


def apply(target=None):
    """Map tty1-6 to the chosen framebuffer. Returns the fb used, or None."""
    target = target or board.load_state().get("console", "lcd")
    fbs = framebuffers()
    fb = fbs.get(target) or fbs.get("lcd") or fbs.get("hdmi")
    if not fb:
        return None
    num = fb[2:]
    for tty in TTYS:
        subprocess.run(["con2fbmap", str(tty), num], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return fb


def set_target(target):
    if target not in ("lcd", "hdmi"):
        raise ValueError("console target is 'lcd' or 'hdmi'")
    board.save_state(console=target)
    return apply(target)
