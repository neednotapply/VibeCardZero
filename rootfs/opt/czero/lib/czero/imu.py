"""BMI270 accelerometer/gyroscope (I2C1 0x68) + BMM150 magnetometer on its aux bus.

    from czero.imu import IMU
    with IMU() as imu:
        imu.start()
        print(imu.read())   # accel m/s^2, gyro rad/s, mag uT, temperature C

Not fitted on the CardputerZero Lite. Register sequences follow Bosch's datasheets and
M5Stack's driver (imu-1.0); the feature-engine config blob is Bosch's BMI270_SensorAPI
config (BSD-3-Clause) installed at /usr/lib/firmware/bmi270-config.bin.
"""
import struct
import time

from .i2c import I2CDevice

ADDR = 0x68
CONFIG_BLOB = "/usr/lib/firmware/bmi270-config.bin"

CHIP_ID, STATUS, AUX_DATA, ACC_DATA, GYR_DATA = 0x00, 0x03, 0x04, 0x0C, 0x12
INTERNAL_STATUS, TEMPERATURE = 0x21, 0x22
ACC_CONF, ACC_RANGE, GYR_CONF, GYR_RANGE, AUX_CONF = 0x40, 0x41, 0x42, 0x43, 0x44
AUX_DEV_ID, AUX_IF_CONF, AUX_RD_ADDR, AUX_WR_ADDR, AUX_WR_DATA = 0x4B, 0x4C, 0x4D, 0x4E, 0x4F
INIT_CTRL, INIT_ADDR_0, INIT_ADDR_1, INIT_DATA = 0x59, 0x5B, 0x5C, 0x5E
IF_CONF, PWR_CONF, PWR_CTRL, CMD = 0x6B, 0x7C, 0x7D, 0x7E

ACC_SCALE = {0: 0.000598, 1: 0.001197, 2: 0.002394, 3: 0.004788}            # m/s^2 per LSB
GYR_SCALE = {0: 0.001065, 1: 0.000532, 2: 0.000266, 3: 0.000133, 4: 0.000066}  # rad/s per LSB

BMM150_AUX_ADDR = 0x10


def _s8(v):
    return v - 256 if v > 127 else v


def _s16(v):
    v &= 0xFFFF
    return v - 0x10000 if v > 0x7FFF else v


def _cdiv(a, b):
    """C integer division (truncates toward zero)."""
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


class IMU:
    def __init__(self, bus=1, acc_range=1, gyr_range=0):
        self.dev = I2CDevice(ADDR, bus, retries=3)
        self.acc_range = acc_range   # 0:+-2g 1:+-4g 2:+-8g 3:+-16g
        self.gyr_range = gyr_range   # 0:+-2000 1:1000 2:500 3:250 4:125 deg/s
        self.trim = None

    def close(self):
        self.dev.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def present(self):
        try:
            return self.dev.read_u8(CHIP_ID) == 0x24
        except OSError:
            return False

    def is_initialized(self):
        return (self.dev.read_u8(INTERNAL_STATUS) & 0x0F) == 0x01

    # bring-up --------------------------------------------------------------
    def start(self, magnetometer=True):
        """Initialise if needed (uploading the 8 KiB config takes ~0.3 s), enable sensors."""
        if self.dev.read_u8(CHIP_ID) != 0x24:
            raise IOError("BMI270 not found (CardputerZero Lite has no IMU)")
        if not self.is_initialized():
            self._load_config()
        self.dev.write_reg(PWR_CTRL, 0x0E | (0x01 if magnetometer else 0))
        self.dev.write_reg(ACC_CONF, 0xA8)            # 100 Hz, normal filter, perf mode
        self.dev.write_reg(ACC_RANGE, self.acc_range)
        self.dev.write_reg(GYR_CONF, 0xA9)            # 200 Hz
        self.dev.write_reg(GYR_RANGE, self.gyr_range)
        self.dev.write_reg(PWR_CONF, 0x02)            # adv. power save off, FIFO self-wake on
        time.sleep(0.05)
        if magnetometer:
            try:
                self._start_bmm150()
            except IOError:
                self.trim = None

    def _load_config(self):
        with open(CONFIG_BLOB, "rb") as f:
            blob = f.read()
        self.dev.write_reg(CMD, 0xB6)                 # soft reset
        time.sleep(0.003)
        self.dev.write_reg(PWR_CONF, 0x00)
        time.sleep(0.001)
        self.dev.write_reg(INIT_CTRL, 0x00)
        chunk = 256
        for off in range(0, len(blob), chunk):
            word = off // 2
            self.dev.write_reg(INIT_ADDR_0, word & 0x0F)
            self.dev.write_reg(INIT_ADDR_1, (word >> 4) & 0xFF)
            self.dev.write(bytes([INIT_DATA]) + blob[off:off + chunk])
        self.dev.write_reg(INIT_CTRL, 0x01)
        time.sleep(0.15)
        if not self.is_initialized():
            raise IOError(f"BMI270 init failed, INTERNAL_STATUS=0x{self.dev.read_u8(INTERNAL_STATUS):02x}")

    # aux bus (BMM150) ------------------------------------------------------
    def _aux_wait(self):
        for _ in range(100):
            if not self.dev.read_u8(STATUS) & 0x04:
                return
            time.sleep(0.001)
        raise IOError("BMI270 aux interface busy")

    def _aux_write(self, reg, val):
        self.dev.write_reg(AUX_WR_DATA, val)
        self.dev.write_reg(AUX_WR_ADDR, reg)
        self._aux_wait()

    def _aux_read(self, reg, n):
        out = b""
        while n > 0:
            self.dev.write_reg(AUX_RD_ADDR, reg)
            self._aux_wait()
            take = min(8, n)
            out += self.dev.read_reg(AUX_DATA, take)
            reg += take
            n -= take
        return out

    def _start_bmm150(self):
        self.dev.update_bits(IF_CONF, 0x20, 0x20)     # enable aux interface
        self.dev.write_reg(AUX_DEV_ID, BMM150_AUX_ADDR << 1)
        self.dev.write_reg(AUX_IF_CONF, 0x8F)         # manual mode, 8-byte bursts
        self.dev.write_reg(AUX_CONF, 0x08)            # 100 Hz polling
        self._aux_wait()
        self._aux_write(0x4B, 0x01)                   # BMM150 power on
        time.sleep(0.004)
        if self._aux_read(0x40, 1)[0] != 0x32:
            raise IOError("BMM150 not found on BMI270 aux bus")
        self._aux_write(0x4C, 0x00)                   # normal mode, 10 Hz
        self._aux_write(0x51, 0x04)                   # REPXY (regular preset)
        self._aux_write(0x52, 0x0E)                   # REPZ
        t = self._aux_read(0x5D, 21)
        self.trim = {
            "x1": _s8(t[0]), "y1": _s8(t[1]),
            "z4": _s16(t[5] | t[6] << 8),
            "x2": _s8(t[7]), "y2": _s8(t[8]),
            "z2": _s16(t[11] | t[12] << 8),
            "z1": t[13] | t[14] << 8,
            "xyz1": t[15] | t[16] << 8,
            "z3": _s16(t[17] | t[18] << 8),
            "xy2": _s8(t[19]), "xy1": t[20],
        }
        # auto mode: BMI270 0x04..0x0B now mirror BMM150 0x42..0x49
        self.dev.write_reg(AUX_RD_ADDR, 0x42)
        self.dev.write_reg(AUX_IF_CONF, 0x0F)
        time.sleep(0.01)

    def _compensate_xy(self, raw, rhall, x1, x2):
        tr = self.trim
        if raw == -4096:
            return None
        r = rhall or tr["xyz1"]
        if not r or not tr["xyz1"]:
            return None
        t = _s16((_cdiv(tr["xyz1"] << 14, r) & 0xFFFF) - 0x4000)
        inner = ((tr["xy2"] * ((t * t) >> 7)) + (t * (tr["xy1"] << 7))) >> 9
        val = ((raw * (((inner + 0x100000) * (x2 + 160)) >> 12)) >> 13)
        return _s16(val) + (x1 << 3)

    def _compensate_z(self, raw, rhall):
        tr = self.trim
        if raw == -16384 or not tr["z2"] or not tr["z1"] or not rhall or not tr["xyz1"]:
            return None
        num = ((raw - tr["z4"]) << 15) - ((tr["z3"] * (rhall - tr["xyz1"])) >> 2)
        den = tr["z2"] + _s16((tr["z1"] * (rhall << 1) + (1 << 15)) >> 16)
        return _cdiv(num, den) if den else None

    # reading -----------------------------------------------------------------
    def read(self):
        raw = self.dev.read_reg(AUX_DATA, 20)          # aux(8) + accel(6) + gyro(6)
        ax, ay, az, gx, gy, gz = struct.unpack_from("<6h", raw, 8)
        acc = ACC_SCALE[self.acc_range]
        gyr = GYR_SCALE[self.gyr_range]
        t_raw = self.dev.read_s16le(TEMPERATURE)
        out = {
            "accel_ms2": (ax * acc, ay * acc, az * acc),
            "gyro_rads": (gx * gyr, gy * gyr, gz * gyr),
            "temperature_c": None if t_raw == -32768 else round(23 + t_raw / 512, 2),
            "mag_ut": None,
        }
        if self.trim:
            mx, my, mz, rh = struct.unpack_from("<hhhH", raw, 0)
            mx, my, mz, rh = mx >> 3, my >> 3, mz >> 1, rh >> 2
            x = self._compensate_xy(mx, rh, self.trim["x1"], self.trim["x2"])
            y = self._compensate_xy(my, rh, self.trim["y1"], self.trim["y2"])
            z = self._compensate_z(mz, rh)
            if None not in (x, y, z):
                out["mag_ut"] = (x / 16, y / 16, z / 16)
        return out
