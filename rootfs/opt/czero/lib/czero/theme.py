"""czero.theme: colour themes for every czero screen (Settings > Display > Theme).

A theme is a handful of "#rrggbb" colours, one per role:
    bg        screen background            text       normal text
    bar       top and bottom bars          highlight  the selected row
    accent    values on the right, markers warn/good  errors and OK states
    bar_text, highlight_text: letters on the bars and on the highlight. Optional: when left out,
              whichever reads best is picked (the bg or text colour, else near-black/near-white).

How it reaches the screen (czero.tui does this):
- LCD console (TERM=linux): the console's palette is reprogrammed while a czero screen is up and
  reset when it exits, so the exact colours show.
- Terminals with 256 colours (SSH): the nearest of the xterm 256 colours.
- Anything else: the nearest of the 8 basic colours, on the terminal's own background.

The choice is device-wide, saved as "theme" in /var/lib/czero/hw.json (czero.board's state
file): {"preset": "Nord"} for a preset, or a dict of role colours for a custom theme.
Swatch names (SWATCHES) work anywhere a colour does.
"""
import json
import re

STATE_FILE = "/var/lib/czero/hw.json"
ROLES = ("bg", "text", "bar", "highlight", "accent", "warn", "good")

# Presets. Most are muted, because the LCD is bright. The well-known names use those schemes'
# published colours.
PRESETS = {
    # the Linux console's own colours: how czero looked before themes
    "Classic":      dict(bg="#000000", text="#aaaaaa", bar="#00aaaa", highlight="#aa5500",
                         accent="#00aaaa", warn="#ff5555", good="#55ff55"),
    "Nord":         dict(bg="#2e3440", text="#d8dee9", bar="#88c0d0", highlight="#4c566a",
                         accent="#88c0d0", warn="#bf616a", good="#a3be8c"),
    "Gruvbox":      dict(bg="#282828", text="#ebdbb2", bar="#d79921", highlight="#504945",
                         accent="#83a598", warn="#fb4934", good="#b8bb26"),
    "Solarized":    dict(bg="#002b36", text="#93a1a1", bar="#2aa198", highlight="#586e75",
                         accent="#b58900", warn="#dc322f", good="#859900", highlight_text="#fdf6e3"),
    "Tokyo Night":  dict(bg="#1a1b26", text="#c0caf5", bar="#7aa2f7", highlight="#414868",
                         accent="#bb9af7", warn="#f7768e", good="#9ece6a"),
    "Rose Pine":    dict(bg="#191724", text="#e0def4", bar="#ebbcba", highlight="#403d52",
                         accent="#c4a7e7", warn="#eb6f92", good="#9ccfd8"),
    "Everforest":   dict(bg="#2d353b", text="#d3c6aa", bar="#a7c080", highlight="#475258",
                         accent="#83c092", warn="#e67e80", good="#a7c080"),
    "Catppuccin":   dict(bg="#1e1e2e", text="#cdd6f4", bar="#cba6f7", highlight="#45475a",
                         accent="#89b4fa", warn="#f38ba8", good="#a6e3a1"),
    "Dracula":      dict(bg="#282a36", text="#f8f8f2", bar="#bd93f9", highlight="#44475a",
                         accent="#8be9fd", warn="#ff5555", good="#50fa7b"),
    "Ocean":        dict(bg="#0f1b26", text="#c5d4e3", bar="#5b9bd0", highlight="#24435c",
                         accent="#7cc0ec", warn="#ff8080", good="#84d6a0"),
    "Amber":        dict(bg="#120b00", text="#e0a040", bar="#c08020", highlight="#4a3210",
                         accent="#ffc870", warn="#ff7040", good="#e8d070", highlight_text="#ffc870"),
    "Green screen": dict(bg="#061006", text="#66cc77", bar="#3d8a4a", highlight="#1c4424",
                         accent="#a8f0b4", warn="#e8b04c", good="#66cc77", highlight_text="#a8f0b4"),
    "Mono":         dict(bg="#121212", text="#bdbdbd", bar="#8c8c8c", highlight="#3a3a3a",
                         accent="#e6e6e6", warn="#e08a8a", good="#9ccc9c"),
    # low glare for the dark: dim, but still clear
    "Night":        dict(bg="#000000", text="#8a8a8a", bar="#303030", highlight="#2c2c2c",
                         accent="#a89068", warn="#b86a6a", good="#6f9f6f",
                         bar_text="#a8a8a8", highlight_text="#a8a8a8"),
}

# Named colours for custom themes, grouped so each role's list starts with sensible picks.
DARK = {"black": "#000000", "ink": "#121212", "night": "#1a1b26", "mocha": "#1e1e2e",
        "aubergine": "#191724", "charcoal": "#282828", "slate": "#2e3440", "deep sea": "#002b36",
        "pine": "#2d353b", "navy": "#0f1b26"}
MID = {"graphite": "#3a3a3a", "steel": "#4c566a", "bark": "#504945", "dusk": "#414868",
       "heather": "#45475a", "sea grey": "#586e75", "moss grey": "#475258", "smoke": "#403d52"}
LIGHT = {"silver": "#aaaaaa", "ash": "#bdbdbd", "snow": "#d8dee9", "cream": "#ebdbb2",
         "linen": "#d3c6aa", "lilac": "#e0def4", "periwinkle": "#c0caf5", "mist": "#93a1a1",
         "white": "#eeeeee"}
ACCENT = {"cyan": "#00aaaa", "brown": "#aa5500", "frost": "#88c0d0", "sky": "#7aa2f7",
          "cornflower": "#5b9bd0", "teal": "#2aa198", "aqua": "#83a598", "sage": "#a3be8c",
          "moss": "#a7c080", "lime": "#b8bb26", "mint": "#a6e3a1", "phosphor": "#66cc77",
          "gold": "#d79921", "sand": "#ebcb8b", "amber": "#e0a040", "peach": "#d08770",
          "rose": "#ebbcba", "coral": "#f7768e", "red": "#bf616a", "pink": "#f38ba8",
          "mauve": "#cba6f7", "violet": "#bb9af7", "plum": "#b48ead"}
SWATCHES = {**DARK, **MID, **LIGHT, **ACCENT}
ROLE_SWATCHES = {   # what Settings offers for each role, in order
    "bg": {**DARK, **MID},
    "text": {**LIGHT, **ACCENT},
    "bar": {**ACCENT, **LIGHT, **MID},
    "highlight": {**MID, **ACCENT, **LIGHT},
    "accent": {**ACCENT, **LIGHT},
}

_HEX = re.compile(r"#[0-9a-f]{6}$")


# colour maths --------------------------------------------------------------------
def rgb(colour):
    return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))


def luminance(colour):
    """WCAG relative luminance, 0 (black) to 1 (white)."""
    def lin(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb(colour))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    """WCAG contrast ratio between two colours: 1 (same) to 21 (black on white).
    4.5 reads comfortably; under 3 is hard to read."""
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _colour(value):
    if not isinstance(value, str):
        return None
    value = SWATCHES.get(value.strip().lower(), value.strip().lower())
    return value if _HEX.match(value) else None


def _ink(t, under):
    """Letters for a coloured background: the theme's bg or text colour, whichever reads
    better, or near-black/near-white if neither reaches 4.5:1."""
    picks = [t["bg"], t["text"]]
    best = max(picks, key=lambda c: contrast(c, t[under]))
    if contrast(best, t[under]) < 4.5:
        best = max(picks + ["#111111", "#eeeeee"], key=lambda c: contrast(c, t[under]))
    return best


# themes ------------------------------------------------------------------------
def resolve(spec):
    """A full theme (every role plus bar_text and highlight_text) from a saved spec: a preset
    name, {"preset": name}, or a dict of colours. Missing or bad values come from Classic."""
    if isinstance(spec, str):
        spec = {"preset": spec}
    if not isinstance(spec, dict):
        spec = {}
    if spec.get("preset") in PRESETS:
        spec = PRESETS[spec["preset"]]
    base = PRESETS["Classic"]
    t = {role: _colour(spec.get(role)) or base[role] for role in ROLES}
    for role, under in (("bar_text", "bar"), ("highlight_text", "highlight")):
        t[role] = _colour(spec.get(role)) or _ink(t, under)
    return t


def saved_spec():
    try:
        with open(STATE_FILE) as f:
            return json.load(f).get("theme")
    except (OSError, ValueError, AttributeError):
        return None


def load():
    """The device's theme, resolved."""
    return resolve(saved_spec())


def name(t):
    """The preset a resolved theme matches, or "Custom"."""
    return next((n for n, p in PRESETS.items() if resolve(p) == t), "Custom")


def customised(t, role, colour):
    """A custom spec: theme t with one role changed. The letters on bars and highlight are
    picked again so they stay readable."""
    spec = {r: t[r] for r in ROLES}
    spec[role] = colour
    return spec


def swatch_name(colour):
    return next((n for n, c in SWATCHES.items() if c == colour), colour)


def readability(t):
    """(worst contrast, "good"/"fair"/"poor") over text, bar letters, highlight letters, values."""
    worst = min(contrast(t["text"], t["bg"]), contrast(t["bar_text"], t["bar"]),
                contrast(t["highlight_text"], t["highlight"]), contrast(t["accent"], t["bg"]))
    return worst, "good" if worst >= 4.5 else "fair" if worst >= 3 else "poor"


# getting it on screen -------------------------------------------------------------------
CONSOLE_RESET = "\033]R"     # Linux console: back to the default palette


def console_slots(t):
    """Fit a theme into the console's 8 colour slots: ({slot: colour}, {role: slot})."""
    slots = {0: t["bg"], 1: t["bar"], 2: t["highlight"], 3: t["accent"], 4: t["warn"],
             5: t["good"], 7: t["text"]}
    idx = {"bg": 0, "bar": 1, "highlight": 2, "accent": 3, "warn": 4, "good": 5, "text": 7}
    for role, under in (("bar_text", "bar"), ("highlight_text", "highlight")):
        c = t[role]
        n = next((n for n, v in slots.items() if v == c and n != idx[under]), None)
        if n is None and 6 not in slots:
            n = 6
            slots[6] = c
        if n is None:   # slot 6 is taken: the best-reading of bg, slot 6 and text
            n = max((0, 6, 7), key=lambda s: contrast(slots[s], t[under]))
        idx[role] = n
    slots.setdefault(6, t["text"])
    return slots, idx


def console_palette(slots):
    """Escape codes that load the slots into the Linux console palette. The bright copies
    (slot + 8) are the same colour, because the console shows bold text in the bright slot."""
    return "".join(f"\033]P{n:x}{c[1:]}\033]P{n + 8:x}{c[1:]}" for n, c in sorted(slots.items()))


_LEVELS = (0, 95, 135, 175, 215, 255)
XTERM256 = ([(16 + i, (_LEVELS[i // 36], _LEVELS[i // 6 % 6], _LEVELS[i % 6])) for i in range(216)]
            + [(232 + i, (8 + 10 * i,) * 3) for i in range(24)])
BASIC8 = [(0, (0, 0, 0)), (1, (205, 0, 0)), (2, (0, 205, 0)), (3, (205, 205, 0)),
          (4, (0, 0, 238)), (5, (205, 0, 205)), (6, (0, 205, 205)), (7, (229, 229, 229))]


def nearest(colour, table):
    """Index of the closest colour in a table of (index, (r, g, b))."""
    r, g, b = rgb(colour)
    return min(table, key=lambda e: 2 * (e[1][0] - r) ** 2 + 4 * (e[1][1] - g) ** 2
               + 3 * (e[1][2] - b) ** 2)[0]
