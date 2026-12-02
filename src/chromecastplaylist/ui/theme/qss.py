"""Base style sheet built from the tokens (spec: docs/design/desktop-ui.md, sections 7 and 11.1).

No Qt import. Widgets opt into styles through object names and dynamic properties (the
vocabulary is listed in the spec, section 11.1); everything else gets the base look. Custom
painted parts (row delegate, seek bar buffered range, glow) read ``Theme.color`` instead.
"""

from collections.abc import Mapping
from importlib.resources import files
from string import Template

from chromecastplaylist.core.settings import UiStyle
from chromecastplaylist.ui.theme.tokens import (
    COMBO_ITEM_RADIUS,
    COMBO_POPUP_PAD,
    COMBO_POPUP_RADIUS,
    CONTROL,
    MENU_ICON_LEFT,
    MENU_ITEM_PAD_LEFT,
    MENU_ITEM_PAD_RIGHT,
    MENU_ITEM_PAD_V,
    MENU_ITEM_RADIUS,
    MENU_PAD,
    RADIUS,
    TYPE,
    Scheme,
    colors,
    glass_tokens,
    rgba_css,
)

_ROUND_SIZES = (36, 40, 44, 52)
IMAGE_KEYS = ("combo_arrow", "combo_arrow_disabled", "check_mark", "switch_off", "switch_on")

_BASE = Template((files(__package__) / "base.qss").read_text(encoding="utf-8"))
_STYLE_TEMPLATES: Mapping[UiStyle, Template] = {
    UiStyle.DEFAULT: Template((files(__package__) / "default.qss").read_text(encoding="utf-8")),
    UiStyle.GLASS: Template((files(__package__) / "glass.qss").read_text(encoding="utf-8")),
}


def _round_rules(style: UiStyle) -> str:
    rules = []
    for size in _ROUND_SIZES:
        if style is UiStyle.GLASS:
            surface = (
                "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                "stop:0 $glass_btn_top, stop:1 $glass_btn_bottom); "
                "border: 1px solid $glass_btn_rim; border-top-color: $glass_btn_top_edge;"
            )
        else:
            surface = "background: $surface_raised; border: 1px solid $border_subtle;"
        rules.append(
            f'QToolButton[round="{size}"] {{ min-width: {size}px; max-width: {size}px; '
            f"min-height: {size}px; max-height: {size}px; border-radius: {size // 2}px; "
            f"{surface} }}"
        )
    return "\n".join(rules)


def build_qss(
    scheme: Scheme,
    images: Mapping[str, str] | None = None,
    *,
    style: UiStyle = UiStyle.DEFAULT,
) -> str:
    """The application style sheet for ``scheme`` and ``style`` (raises ``KeyError`` on a
    missing token).

    ``images``: ``url(...)`` values for the image placeholders (``theme.qss_images``); a missing
    one draws no image."""
    palette: Mapping[str, str] = colors(scheme)
    values: dict[str, object] = {role.replace("-", "_"): value for role, value in palette.items()}
    if style is UiStyle.GLASS:
        for role, (hex_colour, alpha) in glass_tokens(scheme).items():
            values[f"glass_{role.replace('-', '_')}"] = rgba_css(hex_colour, alpha)
    for name, (px, _weight) in TYPE.items():
        values[f"{name.replace('-', '_')}_px"] = px
    for name, px in RADIUS.items():
        values[f"r_{name}"] = px
    groove, thumb = CONTROL["groove"], CONTROL["thumb"]
    values |= {
        "nav_h": CONTROL["nav-item"],
        "swatch": CONTROL["swatch"],
        "groove": groove,
        "groove_r": groove // 2,
        "thumb_px": thumb,  # not "thumb": that is the handle colour role
        "thumb_r": thumb // 2,
        "thumb_active": CONTROL["thumb-active"],
        "thumb_margin": (thumb - groove) // 2,
        "switch_w": CONTROL["switch-w"],
        "switch_h": CONTROL["switch-h"],
        "switch_r": CONTROL["switch-h"] // 2,
        "menu_pad": MENU_PAD,
        "menu_item_pad_v": MENU_ITEM_PAD_V,
        "menu_item_pad_left": MENU_ITEM_PAD_LEFT,
        "menu_item_pad_right": MENU_ITEM_PAD_RIGHT,
        "menu_item_r": MENU_ITEM_RADIUS,
        "menu_icon_left": MENU_ICON_LEFT,
        "combo_popup_r": COMBO_POPUP_RADIUS,
        "combo_popup_pad": COMBO_POPUP_PAD,
        "combo_item_r": COMBO_ITEM_RADIUS,
    }
    values |= dict.fromkeys(IMAGE_KEYS, "none") | dict(images or {})
    # Style and round rules hold $placeholders too, so they are composed first, then filled.
    style_text = _STYLE_TEMPLATES[style].safe_substitute(round_rules=_round_rules(style))
    text = _BASE.safe_substitute(style_rules=style_text)
    return Template(text).substitute(values)
