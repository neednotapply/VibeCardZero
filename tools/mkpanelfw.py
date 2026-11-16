#!/usr/bin/env python3
"""Compile a panel init text file into the Linux panel-mipi-dbi firmware format.

Format (drivers/gpu/drm/tiny/panel-mipi-dbi.c):
    15-byte magic "MIPI DBI" + zero padding, 1-byte version (1),
    then repeated: command, num_params, params...
    A delay is encoded as NOP (0x00) with one parameter = milliseconds.

Usage: mkpanelfw.py input.txt output.bin
"""
import sys

MAGIC = b"MIPI DBI" + bytes(7)


def compile_text(text: str) -> bytes:
    out = bytearray(MAGIC + bytes([1]))
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        word, *args = line.split()
        if word == "command":
            if not args:
                raise SystemExit(f"line {lineno}: command needs an opcode")
            vals = [int(a, 0) for a in args]
            if any(v < 0 or v > 0xFF for v in vals):
                raise SystemExit(f"line {lineno}: byte out of range")
            out += bytes([vals[0], len(vals) - 1, *vals[1:]])
        elif word == "delay":
            ms = int(args[0], 0)
            while ms > 0:  # one NOP can only carry 255 ms
                step = min(ms, 255)
                out += bytes([0x00, 1, step])
                ms -= step
        else:
            raise SystemExit(f"line {lineno}: unknown keyword {word!r}")
    return bytes(out)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    with open(sys.argv[1], encoding="utf-8") as f:
        data = compile_text(f.read())
    with open(sys.argv[2], "wb") as f:
        f.write(data)
    print(f"{sys.argv[2]}: {len(data)} bytes")
