#!/usr/bin/env python3
"""Make the boot banner (czero.splash) from any picture: crop it to fill the LCD, then resize.

    python tools/make-splash.py art/splash-source.webp
    python tools/make-splash.py photo.jpg --out rootfs/usr/share/czero/splash.png

Runs on the PC and needs Pillow. The picture is cropped to the screen's shape around its
centre (nothing is squashed), resized to 320x170 and written as a plain 8-bit RGB PNG with no
row filters. That is what the device decodes fastest, with only the standard library, while
it boots. Then push it (tools/push-to-device.sh, which also rebuilds the initramfs that shows
it early in boot) or rebuild the image.
"""
import argparse
import os
import struct
import sys
import zlib

WIDTH, HEIGHT = 320, 170          # the LCD
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "..", "rootfs", "usr", "share", "czero", "splash.png")


def crop_to_fill(img, width, height):
    """The largest centred part of img with the screen's shape."""
    w, h = img.size
    if w * height > h * width:            # wider than the screen: trim the sides
        cw = round(h * width / height)
        left = (w - cw) // 2
        return img.crop((left, 0, left + cw, h))
    ch = round(w * height / width)        # taller: trim top and bottom
    top = (h - ch) // 2
    return img.crop((0, top, w, top + ch))


def png(width, height, rgb):
    """A PNG file (bytes): 8-bit RGB, every row with filter 0 (none)."""
    def chunk(kind, body):
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))
    stride = width * 3
    raw = b"".join(b"\0" + rgb[y * stride:(y + 1) * stride] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("picture")
    p.add_argument("--out", default=DEFAULT_OUT)
    a = p.parse_args()
    try:
        from PIL import Image
    except ImportError:
        sys.exit("make-splash: needs Pillow (pip install pillow)")
    img = Image.open(a.picture).convert("RGB")
    img = crop_to_fill(img, WIDTH, HEIGHT).resize((WIDTH, HEIGHT), Image.LANCZOS)
    data = png(WIDTH, HEIGHT, img.tobytes())
    out = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, out)
    print(f"{out}: {WIDTH}x{HEIGHT}, {len(data)} bytes")


if __name__ == "__main__":
    main()
