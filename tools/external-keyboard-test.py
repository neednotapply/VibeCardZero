"""Check that the shortcuts work from external keyboards, without anyone at the device.

Creates a virtual USB keyboard with an id that isn't the built-in one's (1209:c0de), so keyd
treats it like a plugged-in keyboard. It also creates a virtual media-key device (1209:c0df,
only Mute, Volume Down/Up and Play/Pause), like a keyboard's separate "Consumer Control"
device, which keyd doesn't take. It then checks that:
  * keyd takes the keyboard (its own device node can't be grabbed any more)
  * keyd leaves the media-key device alone (its node can be grabbed)
  * the keyboard's keys come out of "keyd virtual keyboard", the device games read
  * its volume and brightness keys change the volume and the backlight, as Fn+D and Fn+I do
    (brightness is skipped when the backlight is off, as with the console on HDMI only)
  * a Shift held on one side and tapped on the other doesn't leave a shift layer active
  * the media-key device's volume keys work, through czerod
  * hold Tab locks: `keyd listen` shows +locked, and then no key of it comes out at all
    (Right Shift, F13, Esc, Volume Up, a mouse button), holding Esc doesn't go Home, and the
    media-key device's volume keys do nothing
  * hold Tab again unlocks, and hold Esc runs Home (czero-home in the journal)

Volume and brightness are put back exactly (the raw mixer values, the live backlight and the
saved settings file, byte for byte), after each phase and at the end, even if the test is cut
off. A backlight that was off for the idle timeout is left on: the test's keys woke it.

It refuses to run (exit status 2) on a locked device: hold Tab to unlock it first.

Run it with the launcher in front and no app open: Home then does nothing ("already home").
The screen goes dark for about two seconds while it is locked. Keys it sends reach the
console only as F13 and Esc taps, which the launcher's main screen ignores. (F13 is the key it
looks for on keyd's side: keyd sends every Shift out as Left Shift, so Right Shift won't do.)

    cat tools/external-keyboard-test.py | ssh cardputer 'sudo python3 -'
"""
import errno, fcntl, os, select, signal, struct, subprocess, sys, threading, time

sys.path.insert(0, "/opt/czero/lib")
from czero import audio, board  # noqa: E402

EV_SYN, EV_KEY = 0, 1
UI_SET_EVBIT, UI_SET_KEYBIT, UI_DEV_CREATE, UI_DEV_DESTROY = 0x40045564, 0x40045565, 0x5501, 0x5502
EVIOCGRAB = 0x40044590
EVENT = struct.Struct("<qqHHi")
NAME = "czero-extkbd-test"
MEDIA_NAME = "czero-media-test"
KEY = {"esc": 1, "tab": 15, "leftshift": 42, "rightshift": 54, "mute": 113, "volumedown": 114,
       "volumeup": 115, "playpause": 164, "f13": 183, "brightnessdown": 224, "brightnessup": 225,
       "leftmouse": 272}
CODES = {v: k for k, v in KEY.items()}


def make_device(name, product, codes):
    f = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    fcntl.ioctl(f, UI_SET_EVBIT, EV_KEY)
    for code in codes:
        fcntl.ioctl(f, UI_SET_KEYBIT, code)
    os.write(f, name.encode().ljust(80, b"\0") + struct.pack("<HHHHI", 0x03, 0x1209, product, 1, 0)
             + bytes(64 * 4 * 4))
    fcntl.ioctl(f, UI_DEV_CREATE)
    return f


def destroy(f):
    try:
        fcntl.ioctl(f, UI_DEV_DESTROY)
    except OSError:
        pass


def on_signal(signum, frame):   # ssh dropping: leave through the finally blocks
    raise SystemExit(128 + signum)


signal.signal(signal.SIGHUP, on_signal)
signal.signal(signal.SIGTERM, on_signal)

# a full keyboard, or keyd ignores it
fd = make_device(NAME, 0xc0de, list(range(1, 249)) + [KEY["leftmouse"]])
mfd = None
results = []
try:
    # only media keys, like a "Consumer Control" device: keyd must not count it as a keyboard
    mfd = make_device(MEDIA_NAME, 0xc0df, [KEY[k] for k in ("mute", "volumedown", "volumeup", "playpause")])
    T_MEDIA = time.monotonic()   # czerod rescans every 5 s: give it time to open the device

    layers = []
    listen = subprocess.Popen(["keyd", "listen"], stdout=subprocess.PIPE, text=True)
    threading.Thread(target=lambda: [layers.append(l.strip()) for l in listen.stdout], daemon=True).start()

    def lock_state():
        """The last +locked / -locked line seen: '+locked', '-locked' or None."""
        for line in reversed(list(layers)):
            if line in ("+locked", "-locked"):
                return line
        return None

    time.sleep(0.5)   # keyd listen replays the layers that are active
    if lock_state() == "+locked":
        print("The device is locked. Hold Tab to unlock it first.")
        sys.exit(2)

    def ev(code, value, f=None):
        os.write(f or fd, EVENT.pack(0, 0, EV_KEY, code, value) + EVENT.pack(0, 0, EV_SYN, 0, 0))

    def tap(k, hold=0.05, f=None):
        ev(KEY[k], 1, f); time.sleep(hold); ev(KEY[k], 0, f)

    def hold(k, secs=0.9):
        ev(KEY[k], 1); time.sleep(secs); ev(KEY[k], 0)

    def event_node(name):
        for ev_ in sorted(os.listdir("/sys/class/input")):
            try:
                if open(f"/sys/class/input/{ev_}/device/name").read().strip() == name:
                    return f"/dev/input/{ev_}"
            except OSError:
                pass
        return None

    def grab_works(node):
        """True if the node can be grabbed (nobody else holds it), False on EBUSY, None if unknown."""
        try:
            g = os.open(node, os.O_RDONLY)
        except (OSError, TypeError):
            return None
        try:
            fcntl.ioctl(g, EVIOCGRAB, 1)
            fcntl.ioctl(g, EVIOCGRAB, 0)
            return True
        except OSError as e:
            return False if e.errno == errno.EBUSY else None
        finally:
            os.close(g)

    def check(label, ok, detail=""):
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'}  {label}{'  (' + detail + ')' if detail else ''}", flush=True)

    def skip(label, why):
        print(f"SKIP  {label}  ({why})", flush=True)

    # volume and brightness, as they were -----------------------------------------------
    try:
        with open(board.STATE_FILE, "rb") as f_:
            state_bytes = f_.read()
        state_stat = os.stat(board.STATE_FILE)
    except OSError:
        state_bytes = state_stat = None
    snap = {"raw": None, "bri_live": None}
    try:
        snap["raw"] = (audio.cget("DACL Playback Volume"), audio.cget("DACR Playback Volume"))
    except Exception as e:
        print(f"note: raw volume not readable ({e}); it won't be put back exactly")
    try:
        snap["bri_live"] = board.get_brightness()
    except Exception as e:
        print(f"note: backlight not readable ({e}); it won't be put back exactly")

    def restore():
        """Put volume and brightness back exactly, whatever the state is now."""
        steps = []
        if snap["raw"]:
            for name, vals in zip(("DACL Playback Volume", "DACR Playback Volume"), snap["raw"]):
                if vals:
                    steps.append(lambda n=name, v=vals[0]: audio.cset(n, v))
        if snap["bri_live"]:    # 0: dark for the idle timeout (now woken) or on HDMI only
            steps.append(lambda: board.set_brightness(snap["bri_live"], persist=False))
        steps.append(put_back_state_file)
        for step in steps:
            try:
                step()
            except Exception as e:
                print(f"note: could not restore ({e})")

    def put_back_state_file():
        """The saved settings exactly as they were: keys the test added go away too."""
        path = board.STATE_FILE
        if state_bytes is None:
            if os.path.exists(path):
                os.remove(path)
            return
        tmp = path + ".test-tmp"
        with open(tmp, "wb") as f_:
            f_.write(state_bytes)
        os.chown(tmp, state_stat.st_uid, state_stat.st_gid)
        os.chmod(tmp, state_stat.st_mode & 0o7777)
        os.replace(tmp, path)       # czerod reads it often: never let it see half a file

    def volume_key():
        return "volumedown" if audio.get_volume() >= 95 else "volumeup"

    time.sleep(1.5)   # let keyd find and grab the new device
    outs = [os.open(p, os.O_RDONLY | os.O_NONBLOCK)
            for p in (event_node("keyd virtual keyboard"), event_node("keyd virtual pointer")) if p]

    def out_keys(fn, wait=0.4):
        """Run fn, return the names of the keys pressed on keyd's virtual devices meanwhile."""
        for o in outs:                                    # drop what came before
            try:
                while os.read(o, EVENT.size * 64):
                    pass
            except BlockingIOError:
                pass
        fn()
        end, seen = time.monotonic() + wait, []
        while time.monotonic() < end:
            ready, _, _ = select.select(outs, [], [], 0.05)
            for o in ready:
                data = os.read(o, EVENT.size * 64)
                for i in range(0, len(data) - EVENT.size + 1, EVENT.size):
                    _, _, etype, code, value = EVENT.unpack_from(data, i)
                    if etype == EV_KEY and value == 1:
                        seen.append(CODES.get(code, str(code)))
        return seen

    def journal_home(since):
        out = subprocess.run(["journalctl", "-t", "czero-home", "--since", since, "-o", "cat", "--no-pager"],
                             capture_output=True, text=True).stdout
        return out.strip()

    try:
        node = event_node(NAME)
        check("keyd takes the external keyboard", grab_works(node) is False, node or "no device node")
        mnode = event_node(MEDIA_NAME)
        check("keyd leaves the media-key device alone", grab_works(mnode) is True, mnode or "no device node")
        check("keyd's virtual keyboard and pointer found", len(outs) == 2)

        seen = out_keys(lambda: tap("f13"))
        check("its keys reach keyd virtual keyboard", "f13" in seen, " ".join(seen))

        key = volume_key()
        v0 = audio.get_volume()
        seen = out_keys(lambda: tap(key), wait=1.5)
        v1 = audio.get_volume()
        check(f"{key} changes the volume", key not in seen and v1 != v0, f"{v0} -> {v1}, put back")
        restore()

        b0 = snap["bri_live"] if snap["bri_live"] is not None else board.get_brightness()
        if b0 == 0:
            skip("brightness key changes the backlight", "the backlight is off")
        else:
            key = "brightnessdown" if b0 >= 91 else "brightnessup"
            seen = out_keys(lambda: tap(key), wait=1.5)
            b1 = board.get_brightness()
            check(f"{key} changes the backlight", key not in seen and b1 != b0, f"{b0} -> {b1}, put back")
            restore()

        n = len(layers)
        ev(KEY["rightshift"], 1); time.sleep(0.1)
        tap("leftshift"); time.sleep(0.1)
        ev(KEY["rightshift"], 0); time.sleep(0.1)
        tap("f13"); tap("f13"); time.sleep(0.4)
        since_step = layers[n:]
        check("Shift doesn't stick", since_step.count("+shift") == since_step.count("-shift"),
              " ".join(since_step) or "no layer lines")

        time.sleep(max(0, T_MEDIA + 6 - time.monotonic()))   # czerod's rescan has opened it by now
        key = volume_key()
        v0 = audio.get_volume()
        tap(key, f=mfd)
        end, v1 = time.monotonic() + 1.5, v0
        while time.monotonic() < end and v1 == v0:
            time.sleep(0.1)
            v1 = audio.get_volume()
        check(f"media-key device: {key} changes the volume (czerod)", v1 != v0, f"{v0} -> {v1}, put back")
        restore()

        n = len(layers)
        hold("tab")
        time.sleep(0.5)
        check("hold Tab locks", "+locked" in layers[n:], " ".join(layers[n:]))

        v0 = audio.get_volume()
        since = time.strftime("%Y-%m-%d %H:%M:%S")
        seen = out_keys(lambda: (tap("rightshift"), tap("f13"), tap("esc"), tap("volumeup"),
                                 tap("leftmouse"), tap("mute"), hold("esc")), wait=1.5)
        v1 = audio.get_volume()
        check("locked: no key comes out", not seen, " ".join(seen) or "nothing")
        check("locked: volume keys do nothing", v1 == v0, f"{v0} -> {v1}")
        check("locked: hold Esc doesn't go Home", not journal_home(since))
        restore()

        key = volume_key()
        v0 = audio.get_volume()
        tap(key, f=mfd)
        time.sleep(1.5)
        v1 = audio.get_volume()
        check(f"locked: media-key device {key} does nothing", v1 == v0, f"{v0} -> {v1}")
        restore()

        n = len(layers)
        hold("tab")
        time.sleep(0.5)
        check("hold Tab again unlocks", "-locked" in layers[n:], " ".join(layers[n:]))

        seen = out_keys(lambda: tap("f13"))
        check("unlocked: keys come out again", "f13" in seen, " ".join(seen))

        since = time.strftime("%Y-%m-%d %H:%M:%S")
        hold("esc")
        time.sleep(2)
        msg = journal_home(since)
        check("hold Esc runs Home", bool(msg), msg or "no czero-home line")
    finally:
        for code in KEY.values():       # let go of anything a signal left pressed (Tab too)
            ev(code, 0)
        for k in ("mute", "volumedown", "volumeup", "playpause"):
            ev(KEY[k], 0, mfd)
        time.sleep(0.8)                 # past keyd's 700 ms hold, so the lock state is final
        if lock_state() == "+locked":   # never leave the device locked
            hold("tab")
            time.sleep(0.5)
        restore()
        listen.kill()
finally:
    destroy(fd)
    if mfd is not None:
        destroy(mfd)

print(f"{results.count(True)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
