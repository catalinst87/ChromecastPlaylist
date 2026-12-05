"""Theme of the desktop UI: tokens -> QPalette + QSS.

Spec: the desktop UI design (tokens and theming).

``apply_theme(app, setting, style)`` is the one entry point the app calls at start and whenever
the ``theme`` / ``ui_style`` settings or the system colour scheme change. Custom-painted widgets
read colours with ``color(scheme, role)`` and the active visual theme with ``current_style()``.
Qt calls stay on the main thread like every other UI call.
"""

import logging
import os
from collections.abc import Mapping
from importlib.resources import files

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

from chromecastplaylist.core.paths import cache_dir, ensure_dir
from chromecastplaylist.core.settings import Theme, UiStyle
from chromecastplaylist.ui.theme.glass import (
    FloatingShadowOverlay,
    GlassBackdrop,
    MeshBackdropCache,
    apply_glass_menu,
    current_style,
    glass_color,
    install_combo_dropdown_style,
    install_contact_shadow,
    paint_frosted_surface,
    paint_mesh,
    paint_sidebar_surface,
    refresh_contact_shadows,
    set_current_style,
)
from chromecastplaylist.ui.theme.qss import build_qss
from chromecastplaylist.ui.theme.tokens import CONTROL, Scheme, colors

__all__ = [
    "FloatingShadowOverlay",
    "GlassBackdrop",
    "MeshBackdropCache",
    "Scheme",
    "apply_glass_menu",
    "apply_theme",
    "build_palette",
    "build_qss",
    "color",
    "current_style",
    "glass_color",
    "install_combo_dropdown_style",
    "install_contact_shadow",
    "paint_frosted_surface",
    "paint_mesh",
    "paint_sidebar_surface",
    "qss_images",
    "refresh_contact_shadows",
    "resolve_scheme",
    "set_current_style",
]

log = logging.getLogger(__name__)

# QSS placeholder -> (icon, colour role): images the style sheet draws (M6.13.1, M6.13.4).
_QSS_IMAGES: Mapping[str, tuple[str, str]] = {
    "combo_arrow": ("chevron-down", "text-secondary"),
    "combo_arrow_disabled": ("chevron-down", "text-disabled"),
    "check_mark": ("check", "accent-contrast"),
}


def resolve_scheme(setting: Theme, system: Qt.ColorScheme) -> Scheme:
    """The scheme to show: the setting, or the system's when it is ``system``.

    An unknown system scheme gives dark (the design is dark-first)."""
    if setting is Theme.LIGHT:
        return "light"
    if setting is Theme.DARK:
        return "dark"
    return "light" if system == Qt.ColorScheme.Light else "dark"


def color(scheme: Scheme, role: str, alpha: float = 1.0) -> QColor:
    """The colour of a token role; ``alpha`` 0..1 for glow, scrim and buffered range."""
    result = QColor(colors(scheme)[role])
    result.setAlphaF(alpha)
    return result


def build_palette(scheme: Scheme) -> QPalette:
    """A palette matching the QSS, so unstyled and native-drawn parts follow the theme too."""
    c = colors(scheme)
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: c["bg"],
        QPalette.ColorRole.WindowText: c["text"],
        QPalette.ColorRole.Base: c["surface"],
        QPalette.ColorRole.AlternateBase: c["surface-sunk"],
        QPalette.ColorRole.Text: c["text"],
        QPalette.ColorRole.PlaceholderText: c["text-secondary"],
        QPalette.ColorRole.Button: c["surface-raised"],
        QPalette.ColorRole.ButtonText: c["text"],
        QPalette.ColorRole.BrightText: c["danger"],
        QPalette.ColorRole.Highlight: c["accent-tint"],
        QPalette.ColorRole.HighlightedText: c["text"],
        QPalette.ColorRole.Link: c["accent-text"],
        QPalette.ColorRole.LinkVisited: c["accent-text"],
        QPalette.ColorRole.ToolTipBase: c["surface-raised"],
        QPalette.ColorRole.ToolTipText: c["text"],
        QPalette.ColorRole.Light: c["surface-hover"],
        QPalette.ColorRole.Midlight: c["surface-raised"],
        QPalette.ColorRole.Mid: c["border-subtle"],
        QPalette.ColorRole.Dark: c["surface-sunk"],
        QPalette.ColorRole.Shadow: c["bg"],
        QPalette.ColorRole.Accent: c["accent"],
    }
    for role, value in roles.items():
        palette.setColor(role, QColor(value))
    disabled = QPalette.ColorGroup.Disabled
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(disabled, role, QColor(c["text-disabled"]))
    return palette


def _switch_thumb(cx: int, hex_colour: str) -> bytes:
    """The toggle switch thumb (spec 5.11.2): a circle in a track-sized SVG."""
    w, h, r = CONTROL["switch-w"], CONTROL["switch-h"], CONTROL["switch-thumb"] // 2
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
        f'<circle cx="{cx}" cy="{h // 2}" r="{r}" fill="{hex_colour}"/></svg>'
    ).encode()


def qss_images(scheme: Scheme) -> dict[str, str]:
    """``url(...)`` values of the recoloured SVGs the style sheet uses, for :func:`build_qss`.

    QSS ``image:`` takes a file only (no ``data:`` URL), so each icon is written once per colour
    to the cache directory. A file that cannot be written leaves that image out ("none")."""
    palette = colors(scheme)
    sources: dict[str, tuple[str, bytes]] = {}  # key -> (cache file stem, SVG)
    for key, (name, role) in _QSS_IMAGES.items():
        hex_colour = palette[role]
        svg = (files(__package__) / "icons" / f"{name}.svg").read_bytes()
        sources[key] = (
            f"{name}-{hex_colour[1:]}",
            svg.replace(b"currentColor", hex_colour.encode()),
        )
    half = CONTROL["switch-h"] // 2
    for key, cx, role in (
        ("switch_off", half, "text-secondary"),
        ("switch_on", CONTROL["switch-w"] - half, "accent-contrast"),
    ):
        hex_colour = palette[role]
        sources[key] = (f"{key}-{cx}-{hex_colour[1:]}", _switch_thumb(cx, hex_colour))
    result: dict[str, str] = {}
    for key, (stem, svg) in sources.items():
        try:
            path = ensure_dir(cache_dir() / "theme") / f"{stem}.svg"
            if not path.is_file():
                partial = path.with_suffix(f".{os.getpid()}.part")  # no half-written file is read
                partial.write_bytes(svg)
                partial.replace(path)
        except OSError as exc:
            log.warning("theme image %s not written: %s", stem, type(exc).__name__)
            continue
        result[key] = f'url("{path.as_posix()}")'
    return result


def apply_theme(app: QApplication, setting: Theme, style: UiStyle = UiStyle.DEFAULT) -> Scheme:
    """Style ``app`` for ``setting`` and ``style`` (Fusion, palette, QSS); returns the scheme."""
    hints = QGuiApplication.styleHints()
    scheme = resolve_scheme(setting, hints.colorScheme())
    set_current_style(style)
    app.setStyle("Fusion")  # QSS renders the same on every platform only on Fusion
    app.setPalette(build_palette(scheme))
    app.setStyleSheet(build_qss(scheme, qss_images(scheme), style=style))
    return scheme
