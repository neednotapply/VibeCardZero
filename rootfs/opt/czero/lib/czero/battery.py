"""BQ27220 fuel gauge (I2C1 0x55): charge %, voltage, current, temperature, time left.

    from czero.battery import Battery
    with Battery() as b:
        print(b.read())     # {'percent': 87, 'status': 'discharging', ...}

The Pi kernel does not build a bq27xxx driver, so this talks to the gauge directly.
The gauge keeps its configuration in RAM: after the battery has been fully disconnected
it reverts to TI defaults. `configure()` re-applies the cell profile M5Stack uses
(1750 mAh, NTC on) and is run by czerod at boot when needed.
Profile values from M5Stack's bq27xxx_battery.c (m5stack-linux-dtoverlays, GPL-2.0).
"""
import time

from .i2c import I2CDevice

ADDR = 0x55
DESIGN_CAPACITY_MAH = 1750

# standard commands (16-bit little endian)
CONTROL, TEMPERATURE, VOLTAGE, BATTERY_STATUS, CURRENT = 0x00, 0x06, 0x08, 0x0A, 0x0C
REMAINING, FULL_CHARGE, AVG_CURRENT, TIME_TO_EMPTY, TIME_TO_FULL = 0x10, 0x12, 0x14, 0x16, 0x18
AVG_POWER, CYCLE_COUNT, STATE_OF_CHARGE, STATE_OF_HEALTH = 0x24, 0x2A, 0x2C, 0x2E
OPERATION_STATUS, DESIGN_CAPACITY = 0x3A, 0x3C
MAC_ADDR, MAC_DATA, MAC_SUM, MAC_LEN = 0x3E, 0x40, 0x60, 0x61

STATUS_FLAGS = {
    0: "DSG", 1: "SYSDWN", 2: "TDA", 3: "BATTPRES", 4: "AUTH_GD", 5: "OCVGD", 6: "TCA",
    8: "CHGINH", 9: "FC", 10: "OTD", 11: "OTC", 12: "SLEEP", 13: "OCVFAIL", 14: "OCVCOMP", 15: "FD",
}

# (data-memory address, size in bytes, value)
PROFILE = [
    (0x929F, 2, 1750),     # Design Capacity (mAh)
    (0x926B, 2, 175),      # Near Full
    (0x92A3, 2, 3700),     # Design Voltage (mV)
    (0x92B4, 2, 3000),     # Fixed EDV0 (mV)
    (0x929B, 2, 0x093B),   # Gauging Configuration
    (0x92A7, 2, 3526),     # EMF
    (0x92A9, 2, 36),       # C0
    (0x92AB, 2, 1224),     # R0
    (0x92AD, 2, 2624),     # T0
    (0x92AF, 2, 2420),     # R1
    *[(0x92BD + 2 * i, 2, mv) for i, mv in enumerate(
        [4120, 3951, 3841, 3741, 3653, 3594, 3554, 3516, 3466, 3391, 3010])],  # V at 0..100% DOD
    (0x9272, 2, 3700),     # Smoothing start voltage
    (0x9274, 2, 100),      # Smoothing delta voltage
    (0x9276, 2, 8000),     # Smoothing max current
    (0x9251, 2, 700),      # Battery Low
    (0x9217, 2, 10),       # Sleep Current
    (0x92B1, 1, 11),       # TC
    (0x92B2, 1, 0),        # C1
    (0x91DE, 1, 5),        # Deadband
    (0x9271, 1, 0x09),     # Smoothing Config
    (0x927B, 1, 2),        # EOC smoothing current
    (0x927C, 1, 60),       # EOC smoothing time
    (0x9221, 1, 0),        # Hibernate current
]
OPERATION_CONFIG_A = 0x9206
OPCFG_A_TEMPS = 0x8000     # use external NTC
OPCFG_A_BI_PU_EN = 0x0020  # battery-insert pull-up
OPCFG_A_BIE = 0x0080       # battery-insert detection enabled
FCC_ADDR, FCC_SEED = 0x929D, 1300


class Battery:
    def __init__(self, bus=1):
        self.dev = I2CDevice(ADDR, bus, retries=3)

    def close(self):
        self.dev.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _word(self, reg, signed=False):
        return self.dev.read_s16le(reg) if signed else self.dev.read_u16le(reg)

    def read(self):
        flags = self._word(BATTERY_STATUS)
        current = self._word(CURRENT, signed=True)
        if flags & (1 << 9):
            status = "full"
        elif current > 5:
            status = "charging"
        elif current < -5:
            status = "discharging"
        else:
            status = "idle"
        tte, ttf = self._word(TIME_TO_EMPTY), self._word(TIME_TO_FULL)
        return {
            "percent": self._word(STATE_OF_CHARGE),
            "status": status,
            "voltage_mv": self._word(VOLTAGE),
            "current_ma": current,
            "power_mw": self._word(AVG_POWER, signed=True),
            "temperature_c": round(self._word(TEMPERATURE) / 10 - 273.15, 1),
            "remaining_mah": self._word(REMAINING),
            "full_mah": self._word(FULL_CHARGE),
            "design_mah": self._word(DESIGN_CAPACITY),
            "time_to_empty_min": None if tte == 0xFFFF else tte,
            "time_to_full_min": None if ttf == 0xFFFF else ttf,
            "cycles": self._word(CYCLE_COUNT),
            "health_percent": self._word(STATE_OF_HEALTH) & 0xFF,
            "flags": [name for bit, name in STATUS_FLAGS.items() if flags & (1 << bit)],
            "critical": bool(flags & ((1 << 15) | (1 << 1))),
            "low": bool(flags & (1 << 2)),
        }

    # configuration ---------------------------------------------------------
    def needs_configure(self):
        return self._word(DESIGN_CAPACITY) != DESIGN_CAPACITY_MAH

    def _control(self, sub, wait=0.05):
        self.dev.write(bytes([CONTROL, sub & 0xFF, sub >> 8]))
        time.sleep(wait)

    def _security(self):
        return (self._word(OPERATION_STATUS) >> 1) & 3   # 1 full access, 2 unsealed, 3 sealed

    def _cfg_update_active(self):
        return bool(self._word(OPERATION_STATUS) & (1 << 10))

    def _dm_read(self, addr):
        self.dev.write(bytes([MAC_ADDR, addr & 0xFF, addr >> 8]))
        time.sleep(0.01)
        length = self.dev.read_reg(MAC_LEN, 1)[0]
        n = max(0, min(32, length - 4))
        return bytearray(self.dev.read_reg(MAC_DATA, n)), length

    def _dm_write(self, addr, size, value):
        block, length = self._dm_read(addr)
        if len(block) < size:
            raise IOError(f"data memory block at 0x{addr:04x} too short ({len(block)})")
        block[:size] = value.to_bytes(size, "big")
        csum = ~(((addr & 0xFF) + (addr >> 8) + sum(block)) & 0xFF) & 0xFF
        self.dev.write(bytes([MAC_DATA]) + bytes(block))
        time.sleep(0.01)
        self.dev.write(bytes([MAC_SUM, csum, length]))
        time.sleep(0.02)
        check, _ = self._dm_read(addr)
        if check[:size] != block[:size]:
            raise IOError(f"verify failed at 0x{addr:04x}")

    def _dm_get(self, addr, size):
        block, _ = self._dm_read(addr)
        return int.from_bytes(block[:size], "big")

    def configure(self, force=False, log=print):
        """Apply the CardputerZero cell profile. Safe to repeat; RAM-only on the gauge."""
        if not force and not self.needs_configure():
            log("battery gauge already configured")
            return False
        log("configuring battery gauge (unseal -> config update -> seal)")
        if self._security() == 3:
            self._control(0x0414)
            self._control(0x3672)
            if self._security() == 3:
                self._control(0x8000)
                self._control(0x8000)
        self._control(0xFFFF)
        self._control(0xFFFF)
        if self._security() != 1:
            raise IOError("could not get full access to the gauge")

        self._control(0x0090, wait=0.5)   # ENTER_CFG_UPDATE
        for _ in range(40):
            if self._cfg_update_active():
                break
            time.sleep(0.1)
        else:
            raise IOError("gauge did not enter CONFIG UPDATE mode")

        bat_insert = False
        try:
            fcc = self._dm_get(FCC_ADDR, 2)
            if fcc < 250 or fcc > 2000 or fcc == 3000:
                self._dm_write(FCC_ADDR, 2, FCC_SEED)
            for addr, size, value in PROFILE:
                self._dm_write(addr, size, value)
            opa = self._dm_get(OPERATION_CONFIG_A, 2) | OPCFG_A_TEMPS | OPCFG_A_BI_PU_EN
            self._dm_write(OPERATION_CONFIG_A, 2, opa)
            bat_insert = not (opa & OPCFG_A_BIE)
        finally:
            self._control(0x0091, wait=0.2)   # EXIT_CFG_UPDATE_REINIT
            for _ in range(40):
                if not self._cfg_update_active():
                    break
                time.sleep(0.1)
        if bat_insert:
            self._control(0x000D, wait=0.3)   # BAT_INSERT
        self._control(0x0030, wait=0.02)      # SEAL
        log(f"battery gauge configured, design capacity now {self._word(DESIGN_CAPACITY)} mAh")
        return True


def read():
    """One-shot convenience: dict of battery values, or None if the gauge is absent."""
    try:
        with Battery() as b:
            return b.read()
    except OSError:
        return None
