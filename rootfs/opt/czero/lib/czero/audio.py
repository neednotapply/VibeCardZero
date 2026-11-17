"""CardputerZero audio controls on top of ALSA (card "CardputerZero", ES8389 codec).

    from czero import audio
    audio.set_volume(40)        # percent, 0 = silent
    audio.adjust_volume(+5)
    audio.toggle_mute()
    audio.route_mic(headset=True)

Volume is the codec's digital DAC gain: 0.5 dB steps, raw 191 = 0 dB. 1-100 % maps to
-50 dB..0 dB. The headphone jack and speaker are both fed from the same DAC; the speaker
amp switches itself off when headphones are plugged in (hardware) and when idle (DAPM).
"""
import re
import subprocess

from . import board

CARD = "CardputerZero"
DAC_0DB = 191
DAC_RANGE = 100          # raw steps between 1 % and 100 % (= 50 dB)
DEFAULT_VOLUME = 60


def _amixer(*args, quiet=True):
    cmd = ["amixer", "-c", CARD] + (["-q"] if quiet else []) + list(args)
    return subprocess.run(cmd, check=True, capture_output=not quiet, text=True).stdout


def available():
    try:
        with open("/proc/asound/cards") as f:
            return CARD in f.read()
    except OSError:
        return False


def cset(name, value):
    _amixer("cset", f"name={name}", str(value))


def cget(name):
    out = subprocess.run(["amixer", "-c", CARD, "cget", f"name={name}"],
                         capture_output=True, text=True, check=True).stdout
    m = re.search(r": values=([^\n]+)", out)
    return m.group(1).split(",") if m else []


def _pct_to_raw(pct):
    pct = max(0, min(100, int(round(pct))))
    return 0 if pct == 0 else DAC_0DB - DAC_RANGE + pct


def _raw_to_pct(raw):
    return 0 if raw <= DAC_0DB - DAC_RANGE else min(100, raw - (DAC_0DB - DAC_RANGE))


def get_volume():
    vals = cget("DACL Playback Volume")
    return _raw_to_pct(int(vals[0])) if vals else 0


def set_volume(pct, persist=True):
    raw = _pct_to_raw(pct)
    cset("DACL Playback Volume", raw)
    cset("DACR Playback Volume", raw)
    pct = _raw_to_pct(raw)
    if persist:
        board.save_state(volume=pct, muted=(pct == 0))
    return pct


def adjust_volume(delta):
    st = board.load_state()
    base = st.get("volume", DEFAULT_VOLUME) if st.get("muted") else get_volume()
    return set_volume(max(0, min(100, base + delta)))


def toggle_mute():
    st = board.load_state()
    if st.get("muted"):
        pct = set_volume(st.get("volume", DEFAULT_VOLUME) or DEFAULT_VOLUME, persist=False)
        board.save_state(muted=False)
        return pct
    keep = get_volume()
    set_volume(0, persist=False)
    board.save_state(volume=keep or DEFAULT_VOLUME, muted=True)
    return 0


def set_speaker(enabled, persist=True):
    cset("Speaker Switch", "on" if enabled else "off")
    if persist:
        board.save_state(speaker=bool(enabled))


def route_mic(headset):
    """Onboard mic is Line 1, the headset (jack) mic is Line 2. Both are mono and arrive on
    the left ADC (measured on hardware: Line 1P picks up the speaker, DMIC and the right
    channel stay silent), so the right ADC copies the left one: recordings get the mic in
    both channels."""
    cset("PGAL Select", "Line 2P" if headset else "Line 1P")
    cset("PGAR Select", "Line 2N" if headset else "Line 1N")
    cset("INPUTR MUX", "ADC1 channel to ADC2 channel")


def set_mic_gain(step):
    """Analog mic gain 0-14 (3 dB steps). M5 ships 8 (+24 dB)."""
    step = max(0, min(14, int(step)))
    cset("ADCL PGA Volume", step)
    cset("ADCR PGA Volume", step)
    board.save_state(mic_gain=step)
    return step


def init(log=print):
    """Apply saved mixer settings and route the mic for the current jack state."""
    if not available():
        log("audio card not present")
        return False
    st = board.load_state()
    set_mic_gain(st.get("mic_gain", 8))
    if st.get("muted"):
        set_volume(0, persist=False)
    else:
        set_volume(st.get("volume", DEFAULT_VOLUME), persist=False)
    set_speaker(st.get("speaker", True), persist=False)
    try:
        route_mic(board.headphones_present())
    except Exception as e:
        log(f"mic routing skipped: {e}")
    return True
