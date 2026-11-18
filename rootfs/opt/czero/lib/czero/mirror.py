"""Mirror the LCD onto HDMI: czero-mirror.service, started by czero.console in mirror mode.

The console stays on the LCD at 53x14. This copies the LCD's framebuffer onto the HDMI one,
scaled up by the largest whole number that fits (nearest neighbour, so text stays sharp:
6x on a 1080p monitor, 4x on 720p) and centred on black. It looks 20 times a second and
redraws only the rows that changed, so an idle screen costs almost nothing. Pixel formats
come from the kernel (RGB565 on the LCD; HDMI may be 16 or 32 bits per pixel).

    python3 -m czero.mirror        run until stopped (what the service does)
"""
import fcntl
import os
import struct
import sys
import time

FPS = 20
RECHECK_S = 2                   # how often to look for HDMI being unplugged or changed
FBIOGET_VSCREENINFO = 0x4600


class Framebuffer:
    """One framebuffer: geometry and colour layout, plus raw reads and writes."""

    def __init__(self, path, width, height, bpp, stride, channels, origin=0):
        self.path, self.width, self.height, self.bpp = path, width, height, bpp
        self.stride, self.origin = stride, origin      # bytes per line; offset of pixel 0,0
        self.channels = channels                       # (offset, length) of red, green, blue
        self.fd = os.open(path, os.O_RDWR)

    @classmethod
    def open(cls, name):
        """The framebuffer /dev/<name>, e.g. 'fb1'."""
        return cls(f"/dev/{name}", *query(name))

    def geometry(self):
        return (self.width, self.height, self.bpp, self.stride, self.channels, self.origin)

    def read(self):
        return os.pread(self.fd, self.stride * self.height, self.origin)

    def write(self, data, offset):
        os.pwrite(self.fd, data, offset)

    def clear(self):
        self.write(bytes(self.stride * self.height), self.origin)

    def close(self):
        os.close(self.fd)


def query(name):
    """(width, height, bpp, stride, channels, origin) of /dev/<name>, from the kernel."""
    fd = os.open(f"/dev/{name}", os.O_RDONLY)
    try:
        v = struct.unpack_from("20I", fcntl.ioctl(fd, FBIOGET_VSCREENINFO, bytes(160)))
    finally:
        os.close(fd)
    with open(f"/sys/class/graphics/{name}/stride") as f:
        stride = int(f.read())
    # xres yres xres_virtual yres_virtual xoffset yoffset bpp grayscale red green blue ...
    width, height, xoff, yoff, bpp = v[0], v[1], v[4], v[5], v[6]
    channels = ((v[8], v[9]), (v[11], v[12]), (v[14], v[15]))
    return width, height, bpp, stride, channels, yoff * stride + xoff * bpp // 8


class _Colours(dict):
    """Source pixel value -> the bytes of one scaled-up destination pixel, built on first use
    (a text console only uses a handful of colours)."""

    def __init__(self, convert):
        super().__init__()
        self.convert = convert

    def __missing__(self, value):
        if len(self) > 4096:
            self.clear()
        px = self[value] = self.convert(value)
        return px


def converter(src, dst, scale):
    """A function: source pixel value -> destination bytes, repeated `scale` times."""
    nbytes = dst.bpp // 8

    def convert(value):
        out = 0
        for (soff, slen), (doff, dlen) in zip(src.channels, dst.channels):
            if not slen or not dlen:
                continue
            c = (value >> soff) & ((1 << slen) - 1)
            c8 = c * 255 // ((1 << slen) - 1)
            out |= (c8 >> (8 - dlen)) << doff
        return out.to_bytes(nbytes, "little") * scale
    return convert


class Mirror:
    """Copies src onto dst, scaled up and centred. step() redraws what changed."""

    def __init__(self, src, dst):
        if src.bpp not in (16, 32) or dst.bpp not in (16, 24, 32):
            raise ValueError(f"unsupported pixel depth {src.bpp} -> {dst.bpp} bits")
        self.src, self.dst = src, dst
        self.scale = max(1, min(dst.width // src.width, dst.height // src.height))
        x0 = (dst.width - src.width * self.scale) // 2
        y0 = (dst.height - src.height * self.scale) // 2
        self.base = dst.origin + y0 * dst.stride + x0 * dst.bpp // 8
        self.code = "H" if src.bpp == 16 else "I"
        self.rowlen = src.width * src.bpp // 8
        self.colours = _Colours(converter(src, dst, self.scale))
        self.rows = [None] * src.height
        self.frame = None
        dst.clear()

    def step(self):
        """Look at the source once; redraw changed rows. Returns how many were redrawn."""
        frame = self.src.read()
        if frame == self.frame:
            return 0
        self.frame = frame
        src, dst, scale, get = self.src, self.dst, self.scale, self.colours.__getitem__
        drawn = 0
        for y in range(src.height):
            row = frame[y * src.stride:y * src.stride + self.rowlen]
            if row == self.rows[y]:
                continue
            self.rows[y] = row
            out = b"".join(map(get, memoryview(row).cast(self.code)))
            offset = self.base + y * scale * dst.stride
            for k in range(scale):
                dst.write(out, offset + k * dst.stride)
            drawn += 1
        return drawn


def run():
    from .console import framebuffers, hdmi_connected
    while True:
        fbs = framebuffers()
        if not ("lcd" in fbs and "hdmi" in fbs and hdmi_connected()):
            time.sleep(RECHECK_S)
            continue
        src = dst = None
        try:
            src = Framebuffer.open(fbs["lcd"])
            dst = Framebuffer.open(fbs["hdmi"])
            m = Mirror(src, dst)
            print(f"mirroring {fbs['lcd']} {src.width}x{src.height} onto {fbs['hdmi']} "
                  f"{dst.width}x{dst.height}, {m.scale}x", flush=True)
            checked = time.monotonic()
            while True:
                m.step()
                time.sleep(1 / FPS)
                if time.monotonic() - checked > RECHECK_S:
                    checked = time.monotonic()
                    if (framebuffers() != fbs or not hdmi_connected()
                            or query(fbs["hdmi"]) != dst.geometry()):
                        break
        except (OSError, ValueError) as e:
            print(f"mirror: {e}", file=sys.stderr, flush=True)
            time.sleep(RECHECK_S)
        finally:
            for fb in (src, dst):
                if fb:
                    fb.close()


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        pass
