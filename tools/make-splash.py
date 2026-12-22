#!/usr/bin/env python3
"""Make the boot banner (vibe.splash) from any picture: crop it to fill the LCD, then resize.

    python tools/make-splash.py art/splash-source.webp
    python tools/make-splash.py photo.jpg --out rootfs/usr/share/vibe/splash.png
    python tools/make-splash.py --emblem art/emblem-source.png

Runs on the PC and needs Pillow. The picture is cropped to the screen's shape around its
centre (nothing is squashed), resized to 320x170 and written as a plain 8-bit RGB PNG with no
row filters. That is what the device decodes fastest, with only the standard library, while
it boots. Then push it (tools/push-to-device.sh, which also rebuilds the initramfs that shows
it early in boot) or rebuild the image.

--emblem makes the round picture that spins in front of the banner (splash-emblem.png): the
middle of the picture cut to a circle, with a black ring and a soft shadow. The file is an
8-bit RGBA PNG (straight alpha, no row filters), transparent around the emblem out to 166x166,
which leaves room for the speed lines vibe-spin draws around it.
"""
import argparse
import math
import os
import struct
import sys
import zlib

WIDTH, HEIGHT = 320, 170          # the LCD
HERE = os.path.dirname(os.path.abspath(__file__))
SHARE = os.path.join(HERE, "..", "rootfs", "usr", "share", "vibe")
DEFAULT_OUT = os.path.join(SHARE, "splash.png")
EMBLEM_OUT = os.path.join(SHARE, "splash-emblem.png")
DIAMETER, RING, SHADOW, SQUARE = 116, 4, 8, 166      # the emblem, in LCD pixels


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


def emblem(img, Image, ImageDraw):
    """The round emblem, SQUARE x SQUARE, RGBA. Drawn 8 times larger and scaled down, so its
    edges are smooth."""
    k, size = 8, DIAMETER + 2 * SHADOW
    big = size * k
    c, r = big / 2, DIAMETER * k / 2
    disc = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    ImageDraw.Draw(disc).ellipse((c - r, c - r, c + r - 1, c + r - 1), fill=(0, 0, 0, 255))
    r -= RING * k
    face = img.resize((round(2 * r),) * 2, Image.LANCZOS)
    mask = Image.new("L", face.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, face.width - 1, face.height - 1), fill=255)
    disc.paste(face, (round(c - r),) * 2, mask)
    disc = disc.resize((size, size), Image.LANCZOS)
    mid = (size - 1) / 2
    alpha = bytearray()
    for y in range(size):
        for x in range(size):
            out = math.hypot(x - mid, y - mid) - DIAMETER / 2 + 2    # how far past the rim
            a = min(1.0, max(0.0, 1 - out / SHADOW)) ** 1.6 * 0.75
            alpha.append(int(a * 255))
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    shadow.putalpha(Image.frombytes("L", (size, size), bytes(alpha)))
    square = Image.new("RGBA", (SQUARE, SQUARE), (0, 0, 0, 0))
    square.paste(Image.alpha_composite(shadow, disc), ((SQUARE - size) // 2,) * 2)
    return square


def png(width, height, pixels, channels=3):
    """A PNG file (bytes): 8-bit RGB (or RGBA), every row with filter 0 (none)."""
    def chunk(kind, body):
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))
    stride = width * channels
    raw = b"".join(b"\0" + pixels[y * stride:(y + 1) * stride] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8,
                                         2 if channels == 3 else 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("picture", nargs="?", help="the background picture")
    what.add_argument("--emblem", metavar="PICTURE", help="make the spinning emblem instead")
    p.add_argument("--out")
    a = p.parse_args()
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        sys.exit("make-splash: needs Pillow (pip install pillow)")
    img = Image.open(a.emblem or a.picture).convert("RGB")
    if a.emblem:
        img = emblem(crop_to_fill(img, 1, 1), Image, ImageDraw)
        width, height, data = SQUARE, SQUARE, png(SQUARE, SQUARE, img.tobytes(), 4)
    else:
        img = crop_to_fill(img, WIDTH, HEIGHT).resize((WIDTH, HEIGHT), Image.LANCZOS)
        width, height, data = WIDTH, HEIGHT, png(WIDTH, HEIGHT, img.tobytes())
    out = os.path.abspath(a.out or (EMBLEM_OUT if a.emblem else DEFAULT_OUT))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, out)
    print(f"{out}: {width}x{height}, {len(data)} bytes")


if __name__ == "__main__":
    main()
