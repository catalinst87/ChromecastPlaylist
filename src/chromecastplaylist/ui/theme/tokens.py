"""Design tokens of the desktop UI (spec: docs/design/desktop-ui.md, section 7).

Pure data, no Qt import, so tests and other tools can read it cheaply. Colours are roles (the
keys) with one ``#rrggbb`` value per scheme; translucent uses (scrim, glow, buffered range) take a
role plus an alpha from :data:`ALPHA`, never a hex with alpha (QSS reads ``#AARRGGBB``, CSS
``#RRGGBBAA``; keeping alpha separate avoids mixing them up). Sizes are logical pixels.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal

Scheme = Literal["light", "dark"]

DARK: Final[Mapping[str, str]] = MappingProxyType(
    {
        "bg": "#07111c",
        "surface-sunk": "#0e1923",
        "surface": "#162735",
        "surface-raised": "#1c3042",
        "surface-hover": "#1f3447",
        "surface-pressed": "#162a3b",
        "surface-player": "#111f2c",
        "surface-player-end": "#0d1925",
        "border-subtle": "#213648",
        "border-strong": "#5b7791",
        "track": "#435b72",
        "text": "#eaf3fc",
        "text-secondary": "#a6bbcf",
        "text-muted": "#7d93a9",
        "text-disabled": "#5d7186",
        "accent": "#2dfaea",
        "accent-text": "#2dfaea",
        "accent-contrast": "#04222a",
        "accent-tint": "#10484f",
        "accent-tint-strong": "#124c53",
        "accent-border": "#2fc1c1",
        "slider-fill": "#2dfaea",
        "thumb": "#ffffff",
        "thumb-border": "#ffffff",
        "ok": "#5ee6a8",
        "warn": "#ffc266",
        "danger": "#ff7a85",
        "focus": "#ffffff",
        "scrim": "#000000",
        "selection": "#10484f",
    }
)

LIGHT: Final[Mapping[str, str]] = MappingProxyType(
    {
        "bg": "#f1f6fa",
        "surface-sunk": "#e6edf3",
        "surface": "#ffffff",
        "surface-raised": "#eaf1f6",
        "surface-hover": "#e0e9f0",
        "surface-pressed": "#d6e1ea",
        "surface-player": "#ffffff",
        "surface-player-end": "#f4f8fb",
        "border-subtle": "#d3dee7",
        "border-strong": "#6b8399",
        "track": "#b5c5d3",
        "text": "#0b1a26",
        "text-secondary": "#4a6075",
        "text-muted": "#62788c",
        "text-disabled": "#93a5b5",
        "accent": "#1fd6c8",
        "accent-text": "#006b66",
        "accent-contrast": "#04222a",
        "accent-tint": "#d3f5f1",
        "accent-tint-strong": "#bff0ea",
        "accent-border": "#0b9a94",
        "slider-fill": "#0a8f89",
        "thumb": "#ffffff",
        "thumb-border": "#0a8f89",
        "ok": "#17744f",
        "warn": "#8a5a00",
        "danger": "#c4283a",
        "focus": "#0b1a26",
        "scrim": "#0b1a26",
        "selection": "#d3f5f1",
    }
)

SCHEMES: Final[Mapping[Scheme, Mapping[str, str]]] = MappingProxyType(
    {"dark": DARK, "light": LIGHT}
)

# Alpha (0..1) per translucent use; the colour is the named role.
ALPHA: Final[Mapping[str, float]] = MappingProxyType(
    {
        "scrim-dark": 0.55,  # role scrim, dark scheme
        "scrim-light": 0.35,  # role scrim, light scheme
        "buffered": 0.35,  # role slider-fill: buffered range on the seek bar
        "glow-dark": 0.35,  # role accent: glow behind big play and current row
        "glow-light": 0.25,
        "wave-dark": 0.35,  # sidebar wave
        "wave-light": 0.18,
    }
)

SPACING: Final[Mapping[str, int]] = MappingProxyType(
    {"s1": 4, "s2": 8, "s3": 12, "s4": 16, "s5": 20, "s6": 24, "s8": 32}
)

RADIUS: Final[Mapping[str, int]] = MappingProxyType(
    {
        "sm": 6,
        "md": 12,
        "lg": 16,
        "xl": 18,
        "player": 22,
        "sidebar": 24,
    }  # "full" = half the control height, set per widget
)

# Shared menu and combo-box popup geometry (M11.23, shared by qss.py and StyledMenu).
MENU_PAD: Final = 6
MENU_ITEM_PAD_V: Final = 7
MENU_ITEM_PAD_LEFT: Final = 14
MENU_ITEM_PAD_RIGHT: Final = 20
MENU_ITEM_RADIUS: Final = 10
MENU_ICON_LEFT: Final = 10

COMBO_POPUP_RADIUS: Final = 12
COMBO_POPUP_PAD: Final = 4
COMBO_ITEM_RADIUS: Final = 8

# M11.23 static colour mesh backdrop: 4 radial layers in normalized coordinates.
MESH_RADIUS: Final = 0.56
MESH_STRETCH_X: Final = 1.22
MESH_LAYERS: Final[Mapping[Scheme, tuple[tuple[float, float, str, float], ...]]] = MappingProxyType(
    {
        "light": (
            (0.00, 0.00, "#1fd6c8", 0.5195),
            (1.00, 0.12, "#6ea0ff", 0.5461),
            (0.90, 1.00, "#baa0ff", 0.5328),
            (0.05, 0.85, "#ffbed2", 0.4396),
        ),
        "dark": (
            (0.00, 0.00, "#2dfaea", 0.3330),
            (1.00, 0.12, "#4c6ef5", 0.3863),
            (0.90, 1.00, "#8c52ff", 0.3463),
            (0.05, 0.85, "#1478a0", 0.2930),
        ),
    }
)

# M11.23 glass surface, edge, control and shadow tokens: role -> (#rrggbb, opacity 0..1).
GLASS_LIGHT: Final[Mapping[str, tuple[str, float]]] = MappingProxyType(
    {
        "rim-main": ("#6388a7", 0.20),
        "highlight-top": ("#ffffff", 0.94),
        "edge-fine": ("#ffffff", 0.78),
        "sidebar-top": ("#ffffff", 0.63),
        "sidebar-bottom": ("#ffffff", 0.46),
        "card": ("#ffffff", 0.65),
        "row": ("#ffffff", 0.73),
        "row-border": ("#ffffff", 211 / 255),
        "row-hover": ("#cbe0f3", 0.90),
        "row-hover-border": ("#4d79a3", 0.70),
        "player-top": ("#ffffff", 0.82),
        "player-bottom": ("#ffffff", 0.74),
        "now-playing": ("#ffffff", 0.96),
        "settings-group": ("#ffffff", 0.69),
        "settings-group-rim": ("#6388a7", 0.23),
        "settings-group-top": ("#ffffff", 0.90),
        "settings-tab": ("#ffffff", 0.52),
        "overlay-top": ("#faffff", 0.94),
        "overlay-bottom": ("#e0ecf8", 0.96),
        "overlay-rim": ("#b4c9dd", 1.0),
        "overlay-top-edge": ("#ffffff", 1.0),
        "menu-separator": ("#6388a7", 0.20),
        "menu-hint-bg": ("#f5a623", 36 / 255),
        "menu-hint-border": ("#8a5a00", 71 / 255),
        "btn-top": ("#fbfdff", 1.0),
        "btn-bottom": ("#e5eff7", 1.0),
        "btn-rim": ("#b9ccdc", 1.0),
        "btn-top-edge": ("#ffffff", 1.0),
        "icon-btn-top": ("#ffffff", 0.98),
        "icon-btn-bottom": ("#d1e3f1", 0.90),
        "icon-btn-hover": ("#ffffff", 0.92),
        "icon-btn-pressed": ("#ffffff", 0.65),
        "play-top": ("#7effef", 1.0),
        "play-bottom": ("#16bfb3", 1.0),
        "play-rim": ("#56d6c8", 1.0),
        "play-top-edge": ("#b6fff6", 1.0),
        "chip-top": ("#fbfdff", 1.0),
        "chip-bottom": ("#e6eff7", 1.0),
        "chip-rim": ("#b7cedf", 1.0),
        "chip-current-top": ("#91fff0", 1.0),
        "chip-current-bottom": ("#17c4b9", 1.0),
        "chip-arc": ("#ddf9ff", 185 / 255),
        "shadow-float": ("#203d5d", 1.0),
        "shadow-control": ("#000916", 36 / 255),
        "scrim-modal": ("#040b17", 90 / 255),
    }
)

GLASS_DARK: Final[Mapping[str, tuple[str, float]]] = MappingProxyType(
    {
        "rim-main": ("#9ebad9", 0.24),
        "highlight-top": ("#dcf0ff", 0.38),
        "edge-fine": ("#c7e4fd", 0.23),
        "sidebar-top": ("#39546c", 0.61),
        "sidebar-bottom": ("#223d51", 0.59),
        "card": ("#344e65", 0.72),
        "row": ("#2b4157", 173 / 255),
        "row-border": ("#afd3f4", 43 / 255),
        "row-hover": ("#2c4775", 0.92),
        "row-hover-border": ("#b8dcfb", 0.72),
        "player-top": ("#577b9a", 0.68),
        "player-bottom": ("#223c55", 0.76),
        "now-playing": ("#2a4159", 0.96),
        "settings-group": ("#344e65", 0.65),
        "settings-group-rim": ("#9ebad9", 0.24),
        "settings-group-top": ("#cae2fa", 0.23),
        "settings-tab": ("#2b4157", 0.56),
        "overlay-top": ("#38516a", 0.93),
        "overlay-bottom": ("#213448", 0.95),
        "overlay-rim": ("#4d6580", 1.0),
        "overlay-top-edge": ("#8da9be", 1.0),
        "menu-separator": ("#9ebad9", 0.22),
        "menu-hint-bg": ("#ffc266", 31 / 255),
        "menu-hint-border": ("#ffc266", 77 / 255),
        "btn-top": ("#3b536c", 1.0),
        "btn-bottom": ("#293f55", 1.0),
        "btn-rim": ("#3a556d", 1.0),
        "btn-top-edge": ("#67839c", 1.0),
        "icon-btn-top": ("#a1c3e4", 0.46),
        "icon-btn-bottom": ("#6088b1", 0.36),
        "icon-btn-hover": ("#ffffff", 0.15),
        "icon-btn-pressed": ("#e2f1ff", 0.13),
        "play-top": ("#7effef", 1.0),
        "play-bottom": ("#16bfb3", 1.0),
        "play-rim": ("#56d6c8", 1.0),
        "play-top-edge": ("#b6fff6", 1.0),
        "chip-top": ("#3f5871", 1.0),
        "chip-bottom": ("#30455a", 1.0),
        "chip-rim": ("#7294ae", 1.0),
        "chip-current-top": ("#91fff0", 1.0),
        "chip-current-bottom": ("#17c4b9", 1.0),
        "chip-arc": ("#ddf9ff", 100 / 255),
        "shadow-float": ("#010914", 1.0),
        "shadow-control": ("#000916", 62 / 255),
        "scrim-modal": ("#040b17", 90 / 255),
    }
)

GLASS: Final[Mapping[Scheme, Mapping[str, tuple[str, float]]]] = MappingProxyType(
    {"dark": GLASS_DARK, "light": GLASS_LIGHT}
)

# Floating shadow layers: (offset_y, spread_px, opacity_coefficient).
SHADOW_FLOAT_LAYERS: Final[tuple[tuple[int, int, float], ...]] = (
    (2, 5, 0.13),
    (8, 20, 0.238),
)
SHADOW_CONTROL_OFFSET_Y: Final = 1
SHADOW_CONTROL_BLUR: Final = 4
SHADOW_CONTROL_PRIMARY_BLUR: Final = 7

# name -> (pixel size, weight). Weights are CSS/QFont numeric weights.
TYPE: Final[Mapping[str, tuple[int, int]]] = MappingProxyType(
    {
        "caption": (12, 400),
        "badge": (12, 500),
        "secondary": (13, 400),
        "body": (15, 400),
        "body-strong": (15, 500),
        "card-title": (17, 500),
        "brand": (20, 600),
        "page-title": (28, 600),
        "switcher-title": (22, 600),  # playlist switcher button (spec 5.4, M11.27)
        "pin": (24, 600),  # web interface PIN (spec 5.11)
        "mono": (13, 400),
    }
)

ICON: Final[Mapping[str, int]] = MappingProxyType({"sm": 16, "md": 20, "lg": 24, "xl": 28})

CONTROL: Final[Mapping[str, int]] = MappingProxyType(
    {
        "button-sm": 36,
        "button-md": 40,
        "button-lg": 44,
        "play-big": 52,
        "row": 40,
        "row-compact": 32,
        "row-comfortable": 48,
        "nav-item": 40,
        "groove": 6,
        "thumb": 16,
        "thumb-active": 18,
        "header": 56,
        "player-bar": 92,
        "sidebar": 208,
        "rail": 64,
        "focus-ring": 2,
        "swatch": 28,  # colour swatch button (spec 5.8.1)
        "preview-w": 160,  # seek hover preview frame (seek-preview-m8.2.md); equals the sprite cell
        "preview-h": 90,
        "switch-w": 36,  # toggle switch track (spec 5.11.2); radius = switch-h / 2
        "switch-h": 20,
        "switch-thumb": 14,
        "web-card": 330,  # Settings > Network web access card, fixed width (spec 5.11.2)
        "web-qr": 160,  # QR in that card (the dialog keeps 180, web_dialog.QR_PX)
        "web-label": 104,  # label column inside the Web interface section only
        "web-roots": 208,  # Library folders list width in that section
    }
)

# Milliseconds; all become 0 when animations are reduced (spec 7.2).
MOTION: Final[Mapping[str, int]] = MappingProxyType({"fast": 80, "base": 160, "slow": 240})

COPIED_MS: Final = 2000  # a Copy button shows "Copied" this long (M11.20); not motion
CALLOUT_MAX_WIDTH: Final = 800  # info callout under a Settings field (M11.20)

MIN_WINDOW: Final = (800, 560)
DESIGN_WINDOW: Final = (1100, 700)
NARROW_BREAKPOINT: Final = 1000  # below it the sidebar becomes the icon rail


def colors(scheme: Scheme) -> Mapping[str, str]:
    return SCHEMES[scheme]


def glass_tokens(scheme: Scheme) -> Mapping[str, tuple[str, float]]:
    return GLASS[scheme]


def rgba_css(hex_colour: str, alpha: float) -> str:
    """Format a ``#rrggbb`` colour and 0..1 opacity for QSS (``#rrggbb`` when opaque)."""
    if alpha >= 1.0:
        return hex_colour
    value = hex_colour.lstrip("#")
    r, g, b = (int(value[i : i + 2], 16) for i in (0, 2, 4))
    return f"rgba({r}, {g}, {b}, {round(alpha * 255)})"


def glass_css(scheme: Scheme, role: str) -> str:
    """QSS colour string for an M11.23 glass token role."""
    hex_colour, alpha = GLASS[scheme][role]
    return rgba_css(hex_colour, alpha)


def _luminance(hex_colour: str) -> float:
    value = hex_colour.lstrip("#")
    channels = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(a: str, b: str) -> float:
    """WCAG 2 contrast ratio of two ``#rrggbb`` colours (1.0 to 21.0)."""
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)
