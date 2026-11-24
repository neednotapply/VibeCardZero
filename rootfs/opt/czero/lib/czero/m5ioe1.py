"""M5IOE1: the CardputerZero's I/O expander (a Puya PY32 MCU on I2C1 at 0x4F).

It owns the backlight PWM, the three key LEDs, the 5 V output switches, the EXT/HAT
and headset-mic mux switches, the keyboard + USB-hub reset, the LCD reset and a small
ADC. Register map from M5Stack's GPL driver (m5stack-linux-dtoverlays, m5ioe1.c).

Pin numbers below follow M5's Linux driver: pin n == schematic net PYG(n+1).

Every read-modify-write holds an flock on the I2C bus device, so the daemon, keyd
commands, the TUI and agent-written apps can all use this module at the same time.
"""
import contextlib
import fcntl
import time

from .i2c import I2CDevice

ADDR = 0x4F
BUS = 1

# registers ---------------------------------------------------------------
UID_L, UID_H, REV = 0x00, 0x01, 0x02
GPIO_M_L, GPIO_M_H = 0x03, 0x04          # direction, 1 = output
GPIO_O_L, GPIO_O_H = 0x05, 0x06          # output level
GPIO_I_L, GPIO_I_H = 0x07, 0x08          # input level
GPIO_PU_L, GPIO_PU_H = 0x09, 0x0A        # pull-up enable
GPIO_PD_L, GPIO_PD_H = 0x0B, 0x0C        # pull-down enable
GPIO_DRV_L, GPIO_DRV_H = 0x13, 0x14      # 1 = open drain
ADC_CTRL, ADC_D_L, ADC_D_H = 0x15, 0x16, 0x17
TEMP_CTRL, TEMP_D_L, TEMP_D_H = 0x18, 0x19, 0x1A
PWM1_L = 0x1B                            # PWMn_L = 0x1B + 2*(n-1), PWMn_H = +1
I2C_CFG = 0x23
PWM_FREQ_L, PWM_FREQ_H = 0x25, 0x26      # one frequency shared by all 4 channels
REF_VOLT_L, REF_VOLT_H = 0x27, 0x28      # ADC reference, mV
READY = 0xB0
OFF_TIME = 0xB2
HW_VERSION = 0xB8
FW_VERSION = 0xBA

EXPECTED_REV = 0x5A
PWM_EN = 0x80
PWM_POL = 0x40
ADC_START = 0x40
ADC_BUSY = 0x80

# pins ----------------------------------------------------------------------
HAT_SW = 0       # EXT HAT_P0/P1: 0 = GPIO26/GPIO23, 1 = USB hub port 4
HW_DET = 1       # ADC1: board revision divider (~2.0 V = V0.6)
KB_HUB_RST = 2   # active low reset for keyboard controller AND USB hub
GROVE_5V = 3     # Grove 5 V output enable
PWR_DET = 4      # ADC3: power switch voltage through 20k/20k divider
MIC_SW = 5       # headset mic wiring standard select (CTIA / OMTP)
ADDR_SET = 6     # address strap, never drive
LED_SHIFT = 7    # active low
LED_FN = 8       # active low
BL_PWM = 9       # backlight, driven by PWM channel 4
LED_SYM = 10     # active low
LCD_RST = 11     # active low
HAT_5V = 12      # EXT header 5 V output + EXT 3V3 (level shifters)
PWR_EN = 13      # soft-power latch: never drive from Linux
NUM_PINS = 14

# PWM channel index (0-3 = PWM1-PWM4) -> pin. The CardputerZero firmware keeps PWM1-3 for its
# key LED modes (czero.board.set_key_led): it ignores writes to their registers, even with the
# pin set as an output, so the key LEDs can't be dimmed. Only the backlight takes PWM.
PWM_CHANNEL_PIN = {0: LED_FN, 1: LED_SHIFT, 2: LED_SYM, 3: BL_PWM}
PWM_BACKLIGHT = 3

# ADC channel number (1-4) -> pin
ADC_CHANNEL_PIN = {1: HW_DET, 2: GROVE_5V, 3: PWR_DET, 4: ADDR_SET}

_FORBIDDEN_OUTPUTS = {ADDR_SET, PWR_EN}


def _bank(pin):
    if not 0 <= pin < NUM_PINS:
        raise ValueError(f"M5IOE1 pin {pin} out of range")
    return (0 if pin < 8 else 1), 1 << (pin % 8)


class M5IOE1:
    def __init__(self, bus=BUS, addr=ADDR):
        self.dev = I2CDevice(addr, bus, retries=5)

    def close(self):
        self.dev.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextlib.contextmanager
    def locked(self):
        # flock on our own /dev/i2c-1 descriptor: works for every user that can open the
        # bus, needs no lock file, and is available from the first moment of boot.
        fcntl.flock(self.dev._fd, fcntl.LOCK_EX)
        try:
            yield self
        finally:
            fcntl.flock(self.dev._fd, fcntl.LOCK_UN)

    # identity ------------------------------------------------------------
    def revision(self):
        return self.dev.read_u8(REV)

    def uid(self):
        return self.dev.read_u8(UID_L) | (self.dev.read_u8(UID_H) << 8)

    def hw_version(self):
        return self.dev.read_u8(HW_VERSION)

    def fw_version(self):
        return self.dev.read_u8(FW_VERSION)

    def mark_ready(self):
        """What M5's driver does at probe once REV reads 0x5A."""
        if self.revision() != EXPECTED_REV:
            raise RuntimeError("M5IOE1 not responding with the expected revision byte")
        self.dev.write_reg(READY, 1)

    # gpio --------------------------------------------------------------
    def _update(self, base_reg, pin, value):
        bank, bit = _bank(pin)
        with self.locked():
            self.dev.update_bits(base_reg + bank, bit, bit if value else 0)

    def set_output(self, pin, level):
        """Drive a pin: sets the level first, then switches it to output."""
        if pin in _FORBIDDEN_OUTPUTS:
            raise PermissionError(f"pin {pin} must not be driven")
        bank, bit = _bank(pin)
        with self.locked():
            self.dev.update_bits(GPIO_O_L + bank, bit, bit if level else 0)
            self.dev.update_bits(GPIO_M_L + bank, bit, bit)

    def set_input(self, pin):
        self._update(GPIO_M_L, pin, 0)

    def is_output(self, pin):
        bank, bit = _bank(pin)
        return bool(self.dev.read_u8(GPIO_M_L + bank) & bit)

    def get(self, pin):
        """Current pin level (input register)."""
        bank, bit = _bank(pin)
        return int(bool(self.dev.read_u8(GPIO_I_L + bank) & bit))

    def get_output(self, pin):
        """Level the pin is being driven to (output register)."""
        bank, bit = _bank(pin)
        return int(bool(self.dev.read_u8(GPIO_O_L + bank) & bit))

    def set_pull(self, pin, pull=None):
        """pull: None, 'up' or 'down'."""
        bank, bit = _bank(pin)
        with self.locked():
            self.dev.update_bits(GPIO_PU_L + bank, bit, bit if pull == "up" else 0)
            self.dev.update_bits(GPIO_PD_L + bank, bit, bit if pull == "down" else 0)

    def set_push_pull_all(self):
        with self.locked():
            self.dev.write_reg(GPIO_DRV_L, 0)
            self.dev.write_reg(GPIO_DRV_H, 0)

    # pwm ---------------------------------------------------------------
    def pwm_frequency(self):
        return self.dev.read_u8(PWM_FREQ_L) | (self.dev.read_u8(PWM_FREQ_H) << 8)

    def set_pwm_frequency(self, hz):
        hz = max(1, min(int(hz), 0xFFFF))
        with self.locked():
            self.dev.write_reg(PWM_FREQ_L, hz & 0xFF)
            self.dev.write_reg(PWM_FREQ_H, hz >> 8)

    def set_pwm(self, channel, duty, invert=False):
        """duty 0.0-1.0 on PWM channel 0-3. duty <= 0 disables the channel."""
        if channel not in PWM_CHANNEL_PIN:
            raise ValueError("PWM channel must be 0-3")
        lo, hi = PWM1_L + 2 * channel, PWM1_L + 2 * channel + 1
        with self.locked():
            if duty <= 0:
                self.dev.write_reg(hi, 0)
                self.dev.write_reg(lo, 0)
                return
            raw = max(0, min(4095, round(duty * 4095)))
            self.dev.write_reg(lo, raw & 0xFF)
            self.dev.write_reg(hi, ((raw >> 8) & 0x0F) | PWM_EN | (PWM_POL if invert else 0))

    def get_pwm(self, channel):
        """Returns duty 0.0-1.0 (0 when disabled)."""
        lo, hi = PWM1_L + 2 * channel, PWM1_L + 2 * channel + 1
        h = self.dev.read_u8(hi)
        if not h & PWM_EN:
            return 0.0
        return (((h & 0x0F) << 8) | self.dev.read_u8(lo)) / 4095

    # adc ---------------------------------------------------------------
    def vref_mv(self):
        return self.dev.read_u8(REF_VOLT_L) | (self.dev.read_u8(REF_VOLT_H) << 8)

    def adc_raw(self, channel, timeout=0.1):
        """12-bit reading of ADC channel 1-4."""
        if channel not in ADC_CHANNEL_PIN:
            raise ValueError("ADC channel must be 1-4")
        with self.locked():
            self.dev.write_reg(ADC_CTRL, channel | ADC_START)
            deadline = time.monotonic() + timeout
            while self.dev.read_u8(ADC_CTRL) & ADC_BUSY:
                if time.monotonic() > deadline:
                    raise TimeoutError("M5IOE1 ADC conversion timed out")
                time.sleep(0.0005)
            return self.dev.read_u8(ADC_D_L) | ((self.dev.read_u8(ADC_D_H) & 0x0F) << 8)

    def adc_mv(self, channel):
        vref = self.vref_mv() or 3300
        return self.adc_raw(channel) * vref / 4095

    def temperature_raw(self, timeout=0.1):
        """Internal temperature sensor, raw 12-bit (scale not documented by M5)."""
        with self.locked():
            self.dev.write_reg(TEMP_CTRL, ADC_START)
            deadline = time.monotonic() + timeout
            while self.dev.read_u8(TEMP_CTRL) & ADC_BUSY:
                if time.monotonic() > deadline:
                    raise TimeoutError("M5IOE1 temperature conversion timed out")
                time.sleep(0.0005)
            return self.dev.read_u8(TEMP_D_L) | ((self.dev.read_u8(TEMP_D_H) & 0x0F) << 8)

    # debugging ---------------------------------------------------------
    def dump(self):
        regs = {}
        for name, reg in [("REV", REV), ("GPIO_M", GPIO_M_L), ("GPIO_O", GPIO_O_L),
                          ("GPIO_I", GPIO_I_L), ("GPIO_PU", GPIO_PU_L), ("GPIO_PD", GPIO_PD_L)]:
            if name == "REV":
                regs[name] = f"0x{self.dev.read_u8(reg):02x}"
            else:
                v = self.dev.read_u8(reg) | (self.dev.read_u8(reg + 1) << 8)
                regs[name] = f"{v:014b}"
        regs["PWM_FREQ"] = self.pwm_frequency()
        regs["PWM"] = [round(self.get_pwm(c), 3) for c in range(4)]
        return regs
