"""High-level CardputerZero board control: backlight, key LEDs, power rails, port modes.

    from czero import board
    board.set_brightness(60)
    board.set_key_led("fn", "blink")
    board.set_grove_5v(True)

Settings that should survive a reboot are saved to /var/lib/czero/hw.json and re-applied
at boot by `czero-ctl init` (czero-early.service).
"""
import json
import os
import re
import subprocess
import tempfile

from . import m5ioe1 as ioe
from .m5ioe1 import M5IOE1

STATE_DIR = "/var/lib/czero"
STATE_FILE = os.path.join(STATE_DIR, "hw.json")

DEFAULTS = {
    "brightness": 75,          # percent
    "grove_mode": "uart",      # "uart" (GPIO14/15) or "i2c" (I2C1 on the Grove port)
    "grove_5v": False,         # Grove 5 V output
    "ext_5v": False,           # EXT header 5 V output + level shifters
    "hat_mode": "gpio",        # EXT HAT_P0/P1: "gpio" (GPIO26/23) or "usb" (hub port 4)
    "mic_standard": None,      # None = leave hardware default, or "ctia" / "omtp"
    "console": "lcd",          # text console on "lcd", "hdmi", or "mirror" (LCD copied to HDMI)
}

# M5IOE1 firmware animates the key LEDs itself; these registers pick the pattern.
LED_MODE_REG = {"shift": 0xBD, "fn": 0xBE, "sym": 0xBF}
LED_MODES = {"off": 0, "blink": 1, "fast": 2, "on": 3}

GPIO_GROVE_SELECT = 4     # Pi GPIO4: low = Grove UART, high = Grove I2C
GPIO_POWER_SWITCH = 6     # low when the slide switch is off
GPIO_HP_DETECT = 17       # high when headphones are plugged in

MIN_BRIGHTNESS = 1


# persistence ---------------------------------------------------------------
def load_state():
    state = dict(DEFAULTS)
    try:
        with open(STATE_FILE) as f:
            state.update(json.load(f))
    except (OSError, ValueError):
        pass
    return state


def save_state(**changes):
    state = load_state()
    state.update(changes)
    os.makedirs(STATE_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".hw.")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.chmod(tmp, 0o664)
    os.replace(tmp, STATE_FILE)
    return state


# pi gpio via the Raspberry Pi `pinctrl` tool ---------------------------------
def pi_gpio_get(pin):
    out = subprocess.run(["pinctrl", "get", str(pin)], capture_output=True, text=True).stdout
    m = re.search(r"\|\s*(hi|lo)", out)
    if not m:
        raise RuntimeError(f"cannot read GPIO{pin}: {out.strip()}")
    return 1 if m.group(1) == "hi" else 0


def pi_gpio_set(pin, level):
    subprocess.run(["pinctrl", "set", str(pin), "op", "dh" if level else "dl"], check=True)


def power_switch_on():
    return pi_gpio_get(GPIO_POWER_SWITCH) == 1


def headphones_present():
    return pi_gpio_get(GPIO_HP_DETECT) == 1


# backlight -----------------------------------------------------------------
def get_brightness():
    with M5IOE1() as io:
        return round(io.get_pwm(ioe.PWM_BACKLIGHT) * 100)


def set_brightness(percent, persist=True):
    percent = max(0, min(100, int(round(percent))))
    with M5IOE1() as io:
        io.set_pwm(ioe.PWM_BACKLIGHT, percent / 100)
    if persist and percent >= MIN_BRIGHTNESS:
        save_state(brightness=percent)
    return percent


def adjust_brightness(delta):
    cur = load_state()["brightness"]
    return set_brightness(max(MIN_BRIGHTNESS, min(100, cur + delta)))


# key LEDs ------------------------------------------------------------------
def set_key_led(name, mode):
    """name: shift | fn | sym, mode: off | blink | fast | on"""
    with M5IOE1() as io:
        io.dev.write_reg(LED_MODE_REG[name], LED_MODES[mode])


# rails and muxes -----------------------------------------------------------
def set_grove_5v(on, persist=True):
    with M5IOE1() as io:
        io.set_output(ioe.GROVE_5V, 1 if on else 0)
    if persist:
        save_state(grove_5v=bool(on))


def set_ext_5v(on, persist=True):
    with M5IOE1() as io:
        if on:
            io.set_output(ioe.HAT_5V, 1)
        else:
            io.set_output(ioe.HAT_5V, 0)
    if persist:
        save_state(ext_5v=bool(on))


def set_hat_mode(mode, persist=True):
    if mode not in ("gpio", "usb"):
        raise ValueError("hat_mode is 'gpio' or 'usb'")
    with M5IOE1() as io:
        io.set_output(ioe.HAT_SW, 1 if mode == "usb" else 0)
    if persist:
        save_state(hat_mode=mode)


def set_grove_mode(mode, persist=True):
    if mode not in ("uart", "i2c"):
        raise ValueError("grove_mode is 'uart' or 'i2c'")
    pi_gpio_set(GPIO_GROVE_SELECT, 1 if mode == "i2c" else 0)
    if persist:
        save_state(grove_mode=mode)


def set_mic_standard(std, persist=True):
    if std not in ("ctia", "omtp"):
        raise ValueError("mic standard is 'ctia' or 'omtp'")
    with M5IOE1() as io:
        io.set_output(ioe.MIC_SW, 1 if std == "omtp" else 0)
    if persist:
        save_state(mic_standard=std)


# boot ----------------------------------------------------------------------
def init(log=print):
    """Bring the board up exactly once per boot (czero-early.service)."""
    state = load_state()
    with M5IOE1() as io:
        rev = io.revision()
        if rev == ioe.EXPECTED_REV:
            io.dev.write_reg(ioe.READY, 1)
        else:
            log(f"warning: M5IOE1 revision byte 0x{rev:02x} (expected 0x5a), continuing")
        io.set_push_pull_all()
        # LCD and keyboard/USB-hub resets released first (they also have pull-ups)
        io.set_output(ioe.LCD_RST, 1)
        io.set_output(ioe.KB_HUB_RST, 1)
        # backlight: pin low as GPIO (as M5's launcher does), then 20 kHz PWM on channel 4.
        # Already running (the initramfs lit it for the boot banner, czero.splash): only the
        # brightness, so the screen doesn't flicker.
        if not (io.get_pwm(ioe.PWM_BACKLIGHT) > 0 and io.pwm_frequency() == 20000):
            io.set_output(ioe.BL_PWM, 0)
            io.set_pwm_frequency(20000)
        io.set_pwm(ioe.PWM_BACKLIGHT, max(MIN_BRIGHTNESS, state["brightness"]) / 100)
        log(f"M5IOE1 rev 0x{rev:02x} hw 0x{io.hw_version():02x}, backlight {state['brightness']}%")
        try:
            # mux / rail pins M5 runs without pulls; key LEDs off
            for pin in (ioe.HAT_SW, ioe.GROVE_5V, ioe.HAT_5V):
                io.set_pull(pin, None)
            for reg in LED_MODE_REG.values():
                io.dev.write_reg(reg, 0)
        except OSError as e:
            log(f"warning: M5IOE1 pulls/LEDs: {e}")

    steps = [
        ("hat mode", lambda: set_hat_mode(state["hat_mode"], persist=False)),
        ("grove 5V", lambda: set_grove_5v(state["grove_5v"], persist=False)),
        ("ext 5V", lambda: set_ext_5v(state["ext_5v"], persist=False)),
        ("grove mode", lambda: set_grove_mode(state["grove_mode"], persist=False)),
        ("keyboard", lambda: rebind_keyboard(log)),
    ]
    if state.get("mic_standard"):
        steps.append(("mic", lambda: set_mic_standard(state["mic_standard"], persist=False)))
    for name, step in steps:
        try:
            step()
        except Exception as e:   # one failing port must not stop the rest of bring-up
            log(f"warning: {name}: {e}")


def rebind_keyboard(log=print):
    """If the TCA8418 probed while held in reset, bind it now that reset is released."""
    dev = "/sys/bus/i2c/devices/1-0034"
    drv = "/sys/bus/i2c/drivers/tca8418_keypad"
    # No driver dir yet means the module hasn't loaded: it binds by itself when it does.
    if os.path.exists(dev) and os.path.isdir(drv) and not os.path.exists(dev + "/driver"):
        try:
            with open("/sys/bus/i2c/drivers/tca8418_keypad/bind", "w") as f:
                f.write("1-0034")
            log("keyboard driver re-bound")
        except OSError as e:
            log(f"keyboard bind failed: {e}")


def shutdown_outputs():
    """Mirror M5's driver shutdown hook: PWMs off, EXT 5 V off."""
    with M5IOE1() as io:
        for ch in range(4):
            io.set_pwm(ch, 0)
        io.set_input(ioe.HAT_5V)


def info():
    with M5IOE1() as io:
        d = {
            "ioe_revision": f"0x{io.revision():02x}",
            "ioe_hw_version": f"0x{io.hw_version():02x}",
            "ioe_fw_version": f"0x{io.fw_version():02x}",
            "ioe_uid": f"0x{io.uid():04x}",
        }
        try:
            d["hw_detect_mv"] = round(io.adc_mv(1))
        except Exception as e:  # ADC is informational only
            d["hw_detect_mv"] = f"error: {e}"
    try:
        with open("/proc/device-tree/model") as f:
            d["model"] = f.read().strip("\x00\n")
    except OSError:
        pass
    return d
