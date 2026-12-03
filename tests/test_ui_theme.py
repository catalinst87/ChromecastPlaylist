"""Desktop theme tokens, QSS and palette (M6.1.2)."""

import re

import pytest

from chromecastplaylist.core.settings import UiStyle
from chromecastplaylist.ui.theme.qss import build_qss
from chromecastplaylist.ui.theme.tokens import (
    DARK,
    LIGHT,
    MENU_ICON_LEFT,
    MENU_ITEM_PAD_LEFT,
    MENU_ITEM_PAD_RIGHT,
    MENU_ITEM_PAD_V,
    MENU_ITEM_RADIUS,
    MENU_PAD,
    RADIUS,
    SCHEMES,
    contrast,
    glass_css,
)

# (foreground, background, minimum) pairs the spec (section 7.1) promises in both schemes.
TEXT_PAIRS = [
    (fg, bg, 4.5)
    for fg in ("text", "text-secondary")
    for bg in ("bg", "surface-sunk", "surface", "surface-raised", "surface-hover", "accent-tint")
] + [
    ("accent-text", "surface", 4.5),
    ("accent-text", "accent-tint", 4.5),
    ("accent-text", "accent-tint-strong", 4.5),
    ("accent-contrast", "accent", 4.5),
    ("danger", "surface", 4.5),
    ("warn", "surface", 4.5),
    ("ok", "surface", 4.5),
    ("text-secondary", "accent-tint-strong", 4.5),
]
UI_PAIRS = [
    ("border-strong", "bg", 3.0),
    ("border-strong", "surface", 3.0),
    ("accent-border", "surface", 3.0),
    ("slider-fill", "surface-player", 3.0),
    ("slider-fill", "surface-player-end", 3.0),
    ("thumb-border", "surface-player", 3.0),
    ("focus", "surface", 3.0),
    ("focus", "accent-tint", 3.0),
    ("warn", "surface-raised", 3.0),  # Default menuHintBox border on flat menu fill (M11.25)
]


def test_both_schemes_define_the_same_roles_as_hex() -> None:
    assert DARK.keys() == LIGHT.keys()
    for scheme in SCHEMES.values():
        for value in scheme.values():
            assert re.fullmatch(r"#[0-9a-f]{6}", value)


@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize(("fg", "bg", "minimum"), TEXT_PAIRS + UI_PAIRS)
def test_contrast(scheme: str, fg: str, bg: str, minimum: float) -> None:
    c = SCHEMES[scheme]  # type: ignore[index]
    assert contrast(c[fg], c[bg]) >= minimum


def test_contrast_reference_values() -> None:
    assert contrast("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast("#777777", "#777777") == pytest.approx(1.0)


@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize("style", [UiStyle.DEFAULT, UiStyle.GLASS])
def test_qss_is_fully_substituted(scheme: str, style: UiStyle) -> None:
    text = build_qss(scheme, style=style)  # type: ignore[arg-type]
    assert "$" not in text
    assert SCHEMES[scheme]["accent"] in text  # type: ignore[index]
    assert text.count("{") == text.count("}")


@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize("style", [UiStyle.DEFAULT, UiStyle.GLASS])
def test_qss_focus_rules_use_fine_1px_borders(scheme: str, style: UiStyle) -> None:
    """QSS :focus borders use a 1 px fine line except spec-designated 2 px $focus rings."""
    text = build_qss(scheme, style=style)  # type: ignore[arg-type]
    two_px_allowed = ("QPushButton#AboutGithubLink:focus", "QToolButton#AccordionTab:focus")
    for match in re.finditer(r"[^\n]*:focus[^{]*\{[^}]*\}", text):
        block = match.group()
        if "border:" in block:
            if any(sel in block for sel in two_px_allowed):
                assert f"border: 2px solid {SCHEMES[scheme]['focus']};" in block, block  # type: ignore[index]
            else:
                assert "border: 1px solid" in block, block
                assert "2px" not in block, block


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_default_and_glass_qss_surface_isolation(scheme: str) -> None:
    """Default emits flat pre-M11.23 surfaces with shared structural fixes and zero glass leaks;
    Glass keeps M11.23 frosted surfaces, highlights, and radii unchanged."""
    c = SCHEMES[scheme]  # type: ignore[index]
    default_qss = build_qss(scheme, style=UiStyle.DEFAULT)  # type: ignore[arg-type]
    glass_qss = build_qss(scheme, style=UiStyle.GLASS)  # type: ignore[arg-type]

    # Default never leaks Glass translucent fills or specular top-edge highlights.
    assert "border-top-color" not in default_qss
    assert "rgba(" not in default_qss

    # PlayerBar & NowPlayingPanel use r_xl (18 px) in Default vs r_player (22 px) in Glass.
    for selector in (r"QFrame#PlayerBar \{[^}]*\}", r"QFrame#NowPlayingPanel \{[^}]*\}"):
        default_block = re.search(selector, default_qss)
        glass_block = re.search(selector, glass_qss)
        assert default_block is not None and glass_block is not None
        assert f"border-radius: {RADIUS['xl']}px;" in default_block.group()
        assert f"border-radius: {RADIUS['player']}px;" not in default_block.group()
        assert f"border-radius: {RADIUS['player']}px;" in glass_block.group()

    # Default surface rules (pre-M11.23 flat geometry + flat menuHintBox).
    assert f'QFrame[banner="warn"] {{ border-left: 4px solid {c["warn"]}; }}' in default_qss
    assert f'QFrame[banner="danger"] {{ border-left: 4px solid {c["danger"]}; }}' in default_qss
    assert f"QDialog#ConfirmShutdownDialog {{ background: {c['surface']}; }}" in default_qss
    assert "padding: 6px 14px;" in default_qss
    assert "margin-right: 4px;" in default_qss
    assert "margin-top: 20px;" in default_qss
    assert f"border-radius: {RADIUS['md']}px;" in default_qss
    hint_block = re.search(
        r'QFrame\[menuHintBox="true"\],\s*QFrame\[menuHintBox="true"\]:disabled \{[^}]*\}',
        default_qss,
    )
    assert hint_block is not None
    assert f"background: {c['surface']};" in hint_block.group()
    assert f"border: 1px solid {c['warn']};" in hint_block.group()
    assert f"border-radius: {MENU_ITEM_RADIUS}px;" in hint_block.group()
    assert (
        'QLabel[role="caption"][menuHint="true"]:disabled '
        f"{{ color: {c['text']}; background: transparent; }}" in default_qss
    )

    # Shared M11.23 structural fixes present in BOTH Default and Glass.
    for qss in (default_qss, glass_qss):
        assert f"padding: {MENU_PAD}px;" in qss
        assert (
            f"padding: {MENU_ITEM_PAD_V}px {MENU_ITEM_PAD_RIGHT}px "
            f"{MENU_ITEM_PAD_V}px {MENU_ITEM_PAD_LEFT}px;" in qss
        )
        assert f"QMenu::icon {{ left: {MENU_ICON_LEFT}px; }}" in qss
        assert "QMenu::icon:checked { background: transparent; border: none; }" in qss
        assert "QMenu::item:disabled:selected { background: transparent; }" in qss
        assert 'QLabel[role="dialog-title"]' in qss
        assert 'QToolButton[actionButton="true"]' in qss
        assert 'QMessageBox QPushButton[destructive="true"]' in qss

    # Glass keeps M11.23 frosted surfaces, 22 px player radius, 3 px banner stripe, amber hint pill.
    assert "border-top-color" in glass_qss
    assert "rgba(" in glass_qss
    assert f"border-radius: {RADIUS['player']}px;" in glass_qss
    assert f'QFrame[banner="warn"] {{ border-left: 3px solid {c["warn"]}; }}' in glass_qss
    assert "padding: 6px 15px;" in glass_qss
    assert "margin-right: 8px;" in glass_qss
    assert "padding: 28px 16px 12px 16px;" in glass_qss
    glass_hint = re.search(
        r'QFrame\[menuHintBox="true"\],\s*QFrame\[menuHintBox="true"\]:disabled \{[^}]*\}',
        glass_qss,
    )
    assert glass_hint is not None
    assert f"background: {glass_css(scheme, 'menu-hint-bg')};" in glass_hint.group()  # type: ignore[arg-type]
    assert f"border: 1px solid {glass_css(scheme, 'menu-hint-border')};" in glass_hint.group()  # type: ignore[arg-type]

    # M11.34 PanelDivider, PanelCollapseButton, and AccordionTab isolation (spec 7.5.2).
    assert f"QFrame#PanelDivider {{ background: {c['border-subtle']};" in default_qss
    assert f"QFrame#PanelDivider {{ background: {glass_css(scheme, 'rim-main')};" in glass_qss  # type: ignore[arg-type]
    for qss in (default_qss, glass_qss):
        assert "QToolButton#PanelCollapseButton {" in qss
        assert 'QToolButton#AccordionTab[side="right"] { border-radius: 16px; }' in qss
        assert 'QToolButton#AccordionTab[side="bottom"] { border-radius: 12px; }' in qss
    default_tab = re.search(r"QToolButton#AccordionTab \{[^}]*\}", default_qss)
    glass_tab = re.search(r"QToolButton#AccordionTab \{[^}]*\}", glass_qss)
    assert default_tab is not None and glass_tab is not None
    assert f"background: {c['surface-player']};" in default_tab.group()
    assert f"border: 1px solid {c['border-strong']};" in default_tab.group()
    assert f"background: {glass_css(scheme, 'now-playing')};" in glass_tab.group()  # type: ignore[arg-type]
    assert f"border-top-color: {glass_css(scheme, 'highlight-top')};" in glass_tab.group()  # type: ignore[arg-type]


@pytest.mark.gui
@pytest.mark.parametrize("setting", ["dark", "light"])
@pytest.mark.parametrize("style", [UiStyle.DEFAULT, UiStyle.GLASS])
def test_apply_theme_sets_palette_and_parses(qapp, setting: str, style: UiStyle) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtCore import qInstallMessageHandler
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QPushButton, QSlider, QToolButton

    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.theme import apply_theme, current_style

    warnings: list[str] = []
    previous = qInstallMessageHandler(lambda _t, _c, msg: warnings.append(msg))
    try:
        scheme = apply_theme(qapp, Theme(setting), style)
        widgets = [QPushButton("Add"), QToolButton(), QSlider()]
        widgets[0].setProperty("variant", "primary")
        widgets[1].setProperty("round", "52")
        for widget in widgets:
            widget.ensurePolished()
    finally:
        qInstallMessageHandler(previous)
    assert scheme == setting
    assert current_style() is style
    window = qapp.palette().color(QPalette.ColorRole.Window).name()
    assert window == SCHEMES[scheme]["bg"]
    assert not [w for w in warnings if "stylesheet" in w.lower()]


def test_resolve_scheme_follows_the_system_only_for_system() -> None:
    from PySide6.QtCore import Qt

    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.theme import resolve_scheme

    assert resolve_scheme(Theme.LIGHT, Qt.ColorScheme.Dark) == "light"
    assert resolve_scheme(Theme.DARK, Qt.ColorScheme.Light) == "dark"
    assert resolve_scheme(Theme.SYSTEM, Qt.ColorScheme.Light) == "light"
    assert resolve_scheme(Theme.SYSTEM, Qt.ColorScheme.Dark) == "dark"
    assert resolve_scheme(Theme.SYSTEM, Qt.ColorScheme.Unknown) == "dark"


@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize("style", [UiStyle.DEFAULT, UiStyle.GLASS])
def test_slider_handle_uses_thumb_colour_not_size(scheme: str, style: UiStyle) -> None:
    """D1 (handle 207): the size placeholder once overwrote the ``thumb`` colour role."""
    text = build_qss(scheme, style=style)  # type: ignore[arg-type]
    assert not re.search(r"background:\s*\d+\s*;", text)
    handle = re.search(r"QSlider::handle:horizontal \{[^}]*\}", text)
    assert handle and f"background: {SCHEMES[scheme]['thumb']};" in handle.group()  # type: ignore[index]


@pytest.mark.gui
@pytest.mark.parametrize("setting", ["dark", "light"])
def test_disabled_icon_is_drawn_in_text_disabled(qapp, setting: str) -> None:  # type: ignore[no-untyped-def]
    """D2 (handoff 207): disabled icons use the ``text-disabled`` token, not Qt's own dimming."""
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.icons import icon
    from chromecastplaylist.ui.theme import apply_theme

    scheme = apply_theme(qapp, Theme(setting))

    def opaque(mode: QIcon.Mode) -> set[str]:
        image = icon("square").pixmap(QSize(24, 24), mode).toImage()
        pixels = (
            image.pixelColor(x, y) for x in range(image.width()) for y in range(image.height())
        )
        return {c.name() for c in pixels if c.alpha() == 255}

    assert opaque(QIcon.Mode.Disabled) == {SCHEMES[scheme]["text-disabled"]}
    assert opaque(QIcon.Mode.Normal) == {SCHEMES[scheme]["text"]}


@pytest.mark.gui
@pytest.mark.parametrize("setting", ["light", "dark"])
@pytest.mark.parametrize("style", [UiStyle.DEFAULT, UiStyle.GLASS])
def test_qss_cascade_webstate_msgbox_action_and_menu_hint_both_themes(
    qapp, setting: str, style: UiStyle
) -> None:  # type: ignore[no-untyped-def]
    """Verify QSS cascade and zero token leaks on real rendered widgets in Default and Glass."""
    from PySide6.QtWidgets import (
        QApplication,
        QFrame,
        QLabel,
        QMessageBox,
        QPushButton,
        QToolButton,
        QWidget,
    )

    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.icons import StyledMenu
    from chromecastplaylist.ui.power import make_menu_unavailable_hint
    from chromecastplaylist.ui.theme import apply_theme, current_style, set_current_style

    prev_sheet, prev_palette, prev_style = qapp.styleSheet(), qapp.palette(), current_style()
    try:
        scheme = apply_theme(qapp, Theme(setting), style)
        c = SCHEMES[scheme]

        host = QWidget()
        host.resize(320, 200)
        sink = QPushButton("sink", host)
        sink.move(8, 8)
        host.show()
        sink.setFocus()

        # 1. QToolButton[webstate="on"|"failed"] wins over $round_rules in both themes.
        for state, exp_bg, exp_border in (
            ("on", c["accent-tint"], c["accent-border"]),
            ("failed", c["surface"], c["warn"]),
        ):
            btn = QToolButton(host)
            btn.setProperty("round", "40")
            btn.setProperty("webstate", state)
            btn.setGeometry(100, 90, 42, 42)
            btn.show()
            QApplication.processEvents()
            img = btn.grab().toImage()
            assert img.pixelColor(21, 21).name() == exp_bg
            assert img.pixelColor(21, 0).name() == exp_border
            btn.hide()

        # 2. QToolButton[actionButton="true"] is flat in Default and vertical gradient in Glass.
        action_btn = QToolButton(host)
        action_btn.setText("Why?")
        action_btn.setProperty("actionButton", True)
        action_btn.setGeometry(160, 90, 84, 32)
        action_btn.show()
        QApplication.processEvents()
        aimg = action_btn.grab().toImage()
        top_bg, bot_bg = aimg.pixelColor(42, 3).name(), aimg.pixelColor(42, 28).name()
        if style is UiStyle.DEFAULT:
            assert top_bg == bot_bg == c["surface-raised"]
            assert aimg.pixelColor(42, 0).name() == c["border-subtle"]
        else:
            assert top_bg != bot_bg
        host.close()

        # 3. QMessageBox QPushButton[destructive="true"] has danger border; flat vs gradient fill.
        box = QMessageBox()
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        ok = box.addButton("Delete", QMessageBox.ButtonRole.AcceptRole)
        ok.setProperty("destructive", "true")
        ok.style().unpolish(ok)
        ok.style().polish(ok)
        box.show()
        cancel.setFocus()
        QApplication.processEvents()
        dimg = ok.grab().toImage()
        assert dimg.pixelColor(ok.width() // 2, 0).name() == c["danger"]
        assert dimg.pixelColor(ok.width() // 2, ok.height() - 1).name() == c["danger"]
        dtop = dimg.pixelColor(ok.width() // 2, 3).name()
        dbot = dimg.pixelColor(ok.width() // 2, ok.height() - 4).name()
        if style is UiStyle.DEFAULT:
            assert dtop == dbot == c["surface-raised"]
        else:
            assert dtop != dbot
        box.close()

        # 4. File submenu power_unavailable QFrame[menuHintBox="true"] (disabled QWidgetAction).
        menu = StyledMenu()
        hint_act = make_menu_unavailable_hint(menu)
        assert not hint_act.isEnabled()
        menu.addAction(hint_act)
        menu.show()
        QApplication.processEvents()
        outer = hint_act.defaultWidget()
        assert outer is not None
        hint_frame = outer.findChild(QFrame)
        assert hint_frame is not None and hint_frame.property("menuHintBox") is True
        hint_label = hint_frame.findChild(QLabel)
        assert hint_label is not None
        himg = hint_frame.grab().toImage()
        if style is UiStyle.DEFAULT:
            assert (
                himg.pixelColor(hint_frame.width() - 6, hint_frame.height() // 2).name()
                == (c["surface"])
            )
            assert himg.pixelColor(hint_frame.width() // 2, 0).name() == c["warn"]
            assert (
                himg.pixelColor(hint_frame.width() // 2, hint_frame.height() - 1).name()
                == (c["warn"])
            )
        else:
            assert (
                himg.pixelColor(hint_frame.width() - 6, hint_frame.height() // 2).name()
                != (c["surface"])
            )
        # Icon paints vivid warn pixels (not grey text-disabled) in a disabled QWidgetAction.
        from PySide6.QtGui import QColor

        icon_widget = next(
            w for w in hint_frame.findChildren(QWidget) if w.property("ccIconRole") == "warn"
        )
        iimg = icon_widget.grab().toImage()
        warn_rgb = QColor(c["warn"])
        assert any(
            abs(px.red() - warn_rgb.red()) <= 16
            and abs(px.green() - warn_rgb.green()) <= 16
            and abs(px.blue() - warn_rgb.blue()) <= 16
            for x in range(iimg.width())
            for y in range(iimg.height())
            if (px := iimg.pixelColor(x, y)).alpha() == 255
        )
        menu.close()
    finally:
        set_current_style(prev_style)
        qapp.setPalette(prev_palette)
        qapp.setStyleSheet(prev_sheet)
