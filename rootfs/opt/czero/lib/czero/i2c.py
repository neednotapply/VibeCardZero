"""Dependency-free Linux I2C access (i2c-dev ioctls), standard library only.

    from czero.i2c import I2CDevice
    with I2CDevice(0x55) as dev:          # bus 1 by default
        soc = dev.read_u16le(0x2C)

Uses I2C_RDWR so register reads are a proper write + repeated-start read, and so
it works on addresses that have no kernel driver bound. Do not use it on addresses
a kernel driver owns (0x10 audio codec, 0x32 RTC, 0x34 keyboard).
"""
import ctypes
import fcntl
import os
import time

I2C_RDWR = 0x0707
I2C_M_RD = 0x0001


class _Msg(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("len", ctypes.c_uint16),
        ("buf", ctypes.POINTER(ctypes.c_uint8)),
    ]


class _RdwrData(ctypes.Structure):
    _fields_ = [("msgs", ctypes.POINTER(_Msg)), ("nmsgs", ctypes.c_uint32)]


class I2CError(OSError):
    pass


class I2CDevice:
    """One device on one I2C bus. Register helpers use 8-bit register addresses."""

    def __init__(self, addr, bus=1, retries=3):
        self.addr = addr
        self.bus = bus
        self.retries = retries
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR | os.O_CLOEXEC)

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _transfer(self, *msgs):
        arr = (_Msg * len(msgs))(*msgs)
        data = _RdwrData(arr, len(msgs))
        err = None
        for attempt in range(self.retries + 1):
            try:
                fcntl.ioctl(self._fd, I2C_RDWR, data)
                return
            except OSError as e:
                err = e
                time.sleep(0.002 * (attempt + 1))
        raise I2CError(err.errno, f"i2c-{self.bus} 0x{self.addr:02x}: {err.strerror}")

    # raw transfers -------------------------------------------------------
    def write(self, data):
        data = bytes(data)
        buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
        self._transfer(_Msg(self.addr, 0, len(data), buf))

    def read(self, n):
        buf = (ctypes.c_uint8 * n)()
        self._transfer(_Msg(self.addr, I2C_M_RD, n, buf))
        return bytes(buf)

    # register helpers ----------------------------------------------------
    def read_reg(self, reg, n=1):
        w = (ctypes.c_uint8 * 1)(reg)
        r = (ctypes.c_uint8 * n)()
        self._transfer(_Msg(self.addr, 0, 1, w), _Msg(self.addr, I2C_M_RD, n, r))
        return bytes(r)

    def write_reg(self, reg, data):
        if isinstance(data, int):
            data = bytes([data & 0xFF])
        self.write(bytes([reg]) + bytes(data))

    def read_u8(self, reg):
        return self.read_reg(reg, 1)[0]

    def read_u16le(self, reg):
        return int.from_bytes(self.read_reg(reg, 2), "little")

    def read_s16le(self, reg):
        return int.from_bytes(self.read_reg(reg, 2), "little", signed=True)

    def update_bits(self, reg, mask, value):
        old = self.read_u8(reg)
        new = (old & ~mask) | (value & mask)
        if new != old:
            self.write_reg(reg, new)
        return new


def probe(addr, bus=1):
    """True if a device ACKs a 1-byte read at addr."""
    try:
        with I2CDevice(addr, bus, retries=0) as d:
            d.read(1)
        return True
    except OSError:
        return False
