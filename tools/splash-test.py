#!/usr/bin/env python3
"""Test the boot animation's renderer (vibe-spin) against vibe.splash, on Linux or WSL.

    python3 tools/splash-test.py              build it into a temp dir and check its frames
    python3 tools/splash-test.py --gif OUT    also write one cycle from it as a GIF (Pillow)

Needs cc. It draws to files (--raw), so no framebuffer is needed: the live loop, --early's
checks and the handover can only be tried on the device. With aarch64-linux-gnu-gcc and
qemu-aarch64-static installed, an arm64 build is tried too.
"""
import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "rootfs", "opt", "vibe", "lib"))
from vibe import splash  # noqa: E402

SOURCE = os.path.join(ROOT, "rootfs", "opt", "vibe", "src", "vibe-spin.c")
PICTURE = os.path.join(ROOT, "rootfs", "usr", "share", "vibe", "splash.png")
EMBLEM = os.path.join(ROOT, "rootfs", "usr", "share", "vibe", "splash-emblem.png")
CYCLE = splash.SPIN_MS + splash.HOLD_MS
MID = splash.HOLD_MS + splash.SPIN_MS / 2 + 40      # fastest, a bit past half a turn
RGB565 = ((11, 5), (5, 6), (0, 5))
XRGB = ((16, 8), (8, 8), (0, 8))
failed = []


def check(name, ok, detail=""):
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}{'  (' + detail + ')' if detail else ''}")
    if not ok:
        failed.append(name)


class Screen:
    def __init__(self, width, height, bpp, stride=None):
        self.width, self.height, self.bpp = width, height, bpp
        self.stride = stride or width * bpp // 8
        self.channels = RGB565 if bpp == 16 else XRGB
        self.spec = f"{width}x{height}x{bpp}x{self.stride}"
        self.fb = types.SimpleNamespace(width=width, height=height, bpp=bpp,
                                        stride=self.stride, channels=self.channels)

    def rgb(self, raw, x, y):
        """The pixel at x, y as each channel's steps."""
        at = y * self.stride + x * self.bpp // 8
        v = int.from_bytes(raw[at:at + self.bpp // 8], "little")
        return tuple((v >> o) & ((1 << n) - 1) for o, n in self.channels)


class Renderer:
    def __init__(self, binary, data, tmp, wrap=()):
        self.cmd, self.data = [*wrap, binary], data
        self.out = os.path.join(tmp, "frame.raw")

    def run(self, screen, at, data=None, repeat=1):
        return subprocess.run(
            [*self.cmd, "--raw", screen.spec, "--data", data or self.data, "--at", str(at),
             "--out", self.out, "--repeat", str(repeat)], capture_output=True, text=True,
            timeout=120)

    def frame(self, screen, at):
        """The whole screen at `at` ms: the band only, the rest zero."""
        r = self.run(screen, at)
        if r.returncode:
            raise RuntimeError(f"vibe-spin failed: {r.stdout}{r.stderr}")
        with open(self.out, "rb") as f:
            return f.read()


def frames_checks(spin, screen, picture, emblem):
    print(f"{screen.spec}:")
    top, bottom = splash.band(picture, emblem[1], screen.fb)
    s = screen.stride
    plain = splash.render(picture, screen.fb)
    upright = splash.render(splash.compose(picture, emblem), screen.fb)
    rest = spin.frame(screen, 100)
    mid = spin.frame(screen, MID)
    check("band only", not any(rest[:top * s]) and not any(rest[bottom * s:])
          and not any(mid[:top * s]) and not any(mid[bottom * s:]), f"rows {top}-{bottom}")

    width, height = picture[0], picture[1]
    scale = max(1, min(screen.width // width, screen.height // height))
    x0 = (screen.width - width * scale) // 2
    y0 = (screen.height - height * scale) // 2
    ex, ey = (width - emblem[0]) // 2, (height - emblem[1]) // 2

    # every frame of a hold (30 fps), its last instant, and two later cycles'
    hold = [k * 1000 / 30 for k in range(int(splash.HOLD_MS * 30 / 1000) + 1)
            if k * 1000 / 30 < splash.HOLD_MS]
    hold += [splash.HOLD_MS - 1, CYCLE, 3 * CYCLE + 200]
    differ = [at for at in hold
              if spin.frame(screen, at)[top * s:bottom * s] != upright[top * s:bottom * s]]
    check(f"all {len(hold)} hold frames are Python's composed picture, byte for byte",
          not differ, f"differ at {differ[:5]} ms" if differ else "")

    left, right = x0 + ex * scale, x0 + (ex + emblem[0]) * scale
    for name, frame in (("mid-spin", mid), ("start of spin", spin.frame(screen, splash.HOLD_MS + 90)),
                        ("end of spin", spin.frame(screen, CYCLE - 90))):
        ok = all(frame[y * s:y * s + left * screen.bpp // 8]
                 == plain[y * s:y * s + left * screen.bpp // 8]
                 and frame[y * s + right * screen.bpp // 8:(y + 1) * s]
                 == plain[y * s + right * screen.bpp // 8:(y + 1) * s]
                 for y in range(top, bottom))
        check(f"{name}: nothing outside the emblem's square", ok)
    check("a mid-spin frame differs", mid[top * s:bottom * s] != upright[top * s:bottom * s])

    # warm white in the ring of pixels outside the emblem (radius 62 to 81)
    mx, my = (emblem[0] - 1) / 2, (emblem[1] - 1) / 2
    bright = [255 >> (8 - n) for _, n in screen.channels]

    def streak_pixels(frame):
        count = 0
        for py in range(emblem[1]):
            for px in range(emblem[0]):
                if 62 <= ((px - mx) ** 2 + (py - my) ** 2) ** 0.5 <= 81:
                    x, y = x0 + (ex + px) * scale, y0 + (ey + py) * scale
                    got, was = screen.rgb(frame, x, y), screen.rgb(plain, x, y)
                    if (all(g >= 0.85 * b for g, b in zip(got, bright))
                            and sum(got) - sum(was) > sum(bright) // 6):
                        count += 1
        return count

    n = streak_pixels(mid)
    check("mid-spin has bright streaks outside the ring", n > 50, f"{n} pixels")
    n = streak_pixels(rest)
    check("a resting frame has none", n == 0, f"{n} pixels")

    r = spin.run(screen, MID, repeat=50)
    print(f"  mid-spin frame on this machine: {r.stdout.strip()}")


def refusals(spin, tmp):
    print("data files:")
    with open(spin.data, "rb") as f:
        good = f.read()

    def head(**change):
        v = dict(zip(("bw", "bh", "ew", "eh", "spin", "hold"), struct.unpack_from("<6I", good, 8)))
        v.update(change)
        return good[:8] + struct.pack("<6I", *v.values()) + good[32:]

    bad = {"empty": b"", "cut in the header": good[:20], "bad magic": b"X" + good[1:],
           "a byte short": good[:-1], "a byte long": good + b"\0", "zero width": head(bw=0),
           "huge": head(bw=0x10000, bh=0x10000), "emblem larger than the picture": head(eh=4000),
           "no spin time": head(spin=0), "sizes that don't match": head(bw=319)}
    path = os.path.join(tmp, "bad.dat")
    screen = Screen(320, 170, 16)
    for name, body in bad.items():
        with open(path, "wb") as f:
            f.write(body)
        r = spin.run(screen, 0, data=path)
        check(f"refused: {name}", r.returncode == 1, r.stderr.strip().split(": ")[-1])
    r = spin.run(Screen(320, 170, 16, stride=100), 0)
    check("refused: a stride too short for the width", r.returncode == 1)


def build(tmp, name, cc="cc", flags=()):
    out = os.path.join(tmp, name)
    r = subprocess.run([cc, *flags, "-o", out, SOURCE, "-lm"], capture_output=True, text=True)
    if r.returncode or r.stderr.strip():
        print(r.stderr)
    return out if not r.returncode else None, r.stderr.strip()


def gif_frames(spin, picture):
    """One cycle at 30 fps: whole 320x170 frames as RGB bytes."""
    screen = Screen(320, 170, 16)
    plain = splash.render(picture, screen.fb)
    out = []
    for k in range(round(CYCLE * 30 / 1000)):
        frame = spin.frame(screen, k * 1000 / 30)
        rgb = bytearray()
        for y in range(screen.height):
            row = frame[y * screen.stride:(y + 1) * screen.stride]
            if not any(row):                        # outside the band
                row = plain[y * screen.stride:(y + 1) * screen.stride]
            for (v,) in struct.iter_unpack("<H", row):
                r, g, b = v >> 11, (v >> 5) & 63, v & 31
                rgb += bytes((r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2))
        out.append(bytes(rgb))
    return out


def write_gif(frames, path, size=(320, 170)):
    from PIL import Image
    big = [Image.frombytes("RGB", size, f).resize((size[0] * 3, size[1] * 3), Image.NEAREST)
           .quantize(128, dither=0) for f in frames]
    # GIF times are in hundredths: 30, 30, 40 ms averages 30 fps
    big[0].save(path, save_all=True, append_images=big[1:], loop=0,
                duration=[(30, 30, 40)[i % 3] for i in range(len(big))])


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--gif", metavar="OUT")
    a = p.parse_args()
    picture = splash.load_png(PICTURE)
    emblem = splash.load_emblem(picture, EMBLEM)
    check("the emblem loads, 166x166", emblem is not None and emblem[:2] == (166, 166))
    with tempfile.TemporaryDirectory() as tmp:
        data = os.path.join(tmp, "splash.spin")
        splash.lcd_raw(os.path.join(tmp, "splash.rgb565"), PICTURE, EMBLEM)
        with open(os.path.join(tmp, "splash.rgb565"), "rb") as f:
            check("the initramfs frame shows the emblem upright", f.read() == splash.render(
                splash.compose(picture, emblem), Screen(320, 170, 16).fb))
        print("build:")
        binary, noise = build(tmp, "vibe-spin", flags=("-O2", "-Wall", "-Wextra"))
        check("cc -O2 -Wall -Wextra, no warnings", binary is not None and not noise)
        if not binary:
            sys.exit(1)
        spin = Renderer(binary, data, tmp)
        for screen in (Screen(320, 170, 16), Screen(1280, 720, 32), Screen(720, 480, 16, 1472)):
            frames_checks(spin, screen, picture, emblem)
        refusals(spin, tmp)

        print("sanitizers:")
        # AddressSanitizer can't start on the Pi's kernel (39-bit addresses): there, only the
        # undefined-behaviour half runs, and WSL checks the rest
        for kinds in ("address,undefined", "undefined"):
            checked, _ = build(tmp, "vibe-spin-san", flags=(
                "-O1", "-g", f"-fsanitize={kinds}", "-fno-sanitize-recover=all"))
            if not checked:
                check(f"build with sanitizers ({kinds})", False)
                break
            san = Renderer(checked, data, tmp)
            runs = [san.run(sc, at) for sc in (Screen(320, 170, 16), Screen(1280, 720, 32),
                                               Screen(200, 100, 24))
                    for at in (0, splash.HOLD_MS + 40, MID, CYCLE - 20)]
            errors = [r.stderr for r in runs if r.returncode or r.stderr.strip()]
            if kinds != "undefined" and errors and "sanitizer_allocator" in errors[0]:
                print("  skipped: address (it can't start on this kernel)")
                continue
            check(f"{kinds}: clean", not errors, errors[0][:600] if errors else "")
            break

        print("arm64:")
        cross, qemu = shutil.which("aarch64-linux-gnu-gcc"), shutil.which("qemu-aarch64-static")
        if cross and qemu:
            arm, _ = build(tmp, "vibe-spin-arm64", cc=cross, flags=("-O2", "-static"))
            ok = arm is not None
            if ok:
                other = Renderer(arm, data, tmp, wrap=(qemu,))
                sc = Screen(320, 170, 16)
                ok = other.frame(sc, 100) == spin.frame(sc, 100)
            check("builds and draws the same resting frame", ok)
        else:
            print("  skipped: needs aarch64-linux-gnu-gcc and qemu-aarch64-static")

        if a.gif:
            write_gif(gif_frames(spin, picture), a.gif)
            print(f"wrote {a.gif}")
    print("FAILED: " + ", ".join(failed) if failed else "ALL CHECKS PASSED")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
