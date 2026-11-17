"""Check the Sym / Fn / Shift layers and their key LEDs without touching the device.

Creates a virtual keyboard with the TCA8418's id (0001:0001), so keyd grabs it like the real
one. It then taps, double-taps (lock) and holds each layer key, logging what `keyd listen`
reports and what the M5IOE1 LED registers show after each step. It only presses
Sym/Fn/Shift, Left Ctrl and Left arrow, so nothing is typed into the active console.

    cat tools/key-layer-test.py | ssh cardputer 'sudo python3 - sym fn shift'

Expected LEDs: tap = on, next key = off, double tap = blink, tap again = off.
Note: Ctrl doesn't end a one-shot (modifiers don't), so steps use Left arrow for that."""
import fcntl, os, struct, subprocess, sys, threading, time

EV_SYN, EV_KEY = 0, 1
KEY = {"sym": 193, "fn": 194, "shift": 42, "ctrl": 29, "left": 105}
UI_SET_EVBIT, UI_SET_KEYBIT, UI_DEV_CREATE, UI_DEV_DESTROY = 0x40045564, 0x40045565, 0x5501, 0x5502

fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
for code in range(1, 249):   # look like a full keyboard, or keyd ignores the device
    fcntl.ioctl(fd, UI_SET_KEYBIT, code)
os.write(fd, b"czero-keytest".ljust(80, b"\0") + struct.pack("<HHHHI", 0x19, 1, 1, 1, 0) + bytes(64 * 4 * 4))
fcntl.ioctl(fd, UI_DEV_CREATE)

T0 = time.monotonic()
log = []
listen = subprocess.Popen(["keyd", "listen"], stdout=subprocess.PIPE, text=True)
threading.Thread(target=lambda: [log.append((time.monotonic() - T0, l.strip())) for l in listen.stdout],
                 daemon=True).start()


def ev(code, value):
    os.write(fd, struct.pack("<qqHHi", 0, 0, EV_KEY, code, value) + struct.pack("<qqHHi", 0, 0, EV_SYN, 0, 0))


def tap(k, hold=0.05):
    ev(KEY[k], 1); time.sleep(hold); ev(KEY[k], 0)


sys.path.insert(0, "/opt/czero/lib")
from czero.m5ioe1 import M5IOE1
NAMES = {0: "off", 1: "blink", 2: "fast", 3: "on"}


def leds():
    with M5IOE1() as io:
        return " ".join(f"{n}={NAMES.get(io.dev.read_u8(r), '?')}" for n, r in (("shift", 0xBD), ("fn", 0xBE), ("sym", 0xBF)))


def step(label, fn, wait=0.6):
    log.append((time.monotonic() - T0, f"## {label}"))
    fn()
    time.sleep(wait)
    log.append((time.monotonic() - T0, f"   LEDs: {leds()}"))


time.sleep(1.5)   # let keyd find and grab the new device
for layer in sys.argv[1:] or ["sym"]:
    step(f"{layer}: single tap", lambda: tap(layer))
    step(f"{layer}: left (should end the one-shot)", lambda: tap("left"))
    step(f"{layer}: double tap", lambda: (tap(layer), time.sleep(0.12), tap(layer)))
    step(f"{layer}: left while locked", lambda: tap("left"))
    step(f"{layer}: left while locked", lambda: tap("left"))
    step(f"{layer}: tap again (unlock)", lambda: tap(layer))
    step(f"{layer}: left", lambda: tap("left"))
    step(f"{layer}: hold 0.8 s with a left inside", lambda: (ev(KEY[layer], 1), time.sleep(0.4), tap("left"), time.sleep(0.4), ev(KEY[layer], 0)))
    step(f"{layer}: left", lambda: tap("left"), wait=1.0)

fcntl.ioctl(fd, UI_DEV_DESTROY)
listen.kill()
for t, line in log:
    print(f"{t:6.2f}  {line}")
