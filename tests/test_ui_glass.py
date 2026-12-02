# ruff: noqa: F401, F811
"""M11.23 glass foundation, cached mesh backdrop, shadows, sidebar, player bar & combo helper."""

import itertools
import math
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QMargins, QPoint, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QAction, QColor, QIcon, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from chromecastplaylist.core.commands import PlayItem, SetVolume
from chromecastplaylist.core.events import (
    DeviceState,
    DeviceSummary,
    PlayerState,
    PlaylistInfo,
    PlaylistsState,
    PowerState,
    Progress,
    QueueEntry,
    QueueState,
    Snapshot,
    VolumeState,
)
from chromecastplaylist.core.packaging import FfmpegGuidance
from chromecastplaylist.core.settings import Settings, Theme, UiStyle
from chromecastplaylist.core.subtitle_style import SubtitleStyle
from chromecastplaylist.ui.ffmpeg_dialog import FfmpegDialog
from chromecastplaylist.ui.icons import StyledMenu, checkable_icon, icon, set_action_icon
from chromecastplaylist.ui.main_window import MainWindow, NowPlayingLayout
from chromecastplaylist.ui.notices import ErrorBanner, Toast
from chromecastplaylist.ui.playlist import (
    Density,
    PlaylistModel,
    RowDelegate,
    paint_play_chip,
    row_rects,
    set_reduce_effects,
)
from chromecastplaylist.ui.power import (
    ConfirmShutdownDialog,
    make_menu_heading,
    make_menu_unavailable_hint,
)
from chromecastplaylist.ui.queue import QueueView
from chromecastplaylist.ui.sidebar import Sidebar, View
from chromecastplaylist.ui.theme import (
    FloatingShadowOverlay,
    GlassBackdrop,
    MeshBackdropCache,
    apply_theme,
    build_qss,
    color,
    current_style,
    glass_color,
    install_combo_dropdown_style,
    install_contact_shadow,
    paint_frosted_surface,
    paint_mesh,
    paint_sidebar_surface,
)
from chromecastplaylist.ui.theme import glass as glass_mod
from chromecastplaylist.ui.theme.tokens import (
    COMBO_ITEM_RADIUS,
    COMBO_POPUP_PAD,
    COMBO_POPUP_RADIUS,
    CONTROL,
    GLASS,
    GLASS_DARK,
    GLASS_LIGHT,
    MENU_ICON_LEFT,
    MENU_ITEM_PAD_LEFT,
    MENU_ITEM_PAD_RIGHT,
    MENU_ITEM_PAD_V,
    MENU_ITEM_RADIUS,
    MENU_PAD,
    MESH_LAYERS,
    RADIUS,
    SCHEMES,
    SHADOW_CONTROL_BLUR,
    SHADOW_CONTROL_PRIMARY_BLUR,
    Scheme,
    contrast,
    glass_css,
)
from chromecastplaylist.ui.tracks import PlanDialog, StylePreview, SubtitleDialog
from chromecastplaylist.ui.tray import Tray
from chromecastplaylist.ui.web_dialog import WebDialog
from helpers.ui import (
    Core,
    bridge,
    clock,
    core,
    make_window,
    push,
    sent,
    snap,
    ui_settings,
    window,
)

# ---- pure token & QSS checks (no GUI required) ---------------------------------------------


def test_glass_tokens_match_schemes_and_valid_ranges() -> None:
    assert GLASS["light"].keys() == GLASS["dark"].keys()
    for scheme in ("light", "dark"):
        for hex_colour, alpha in GLASS[scheme].values():
            assert len(hex_colour) == 7 and hex_colour.startswith("#")
            assert hex_colour == hex_colour.lower()
            assert 0.0 <= alpha <= 1.0
        assert len(MESH_LAYERS[scheme]) == 4


def test_approved_frosted_opacities_and_menu_constants() -> None:
    assert GLASS["light"]["sidebar-top"] == ("#ffffff", 0.63)
    assert GLASS["light"]["sidebar-bottom"] == ("#ffffff", 0.46)
    assert GLASS["dark"]["sidebar-top"] == ("#39546c", 0.61)
    assert GLASS["dark"]["sidebar-bottom"] == ("#223d51", 0.59)
    assert GLASS["light"]["player-top"] == ("#ffffff", 0.82)
    assert GLASS["light"]["player-bottom"] == ("#ffffff", 0.74)
    assert GLASS["dark"]["player-top"] == ("#577b9a", 0.68)
    assert GLASS["dark"]["player-bottom"] == ("#223c55", 0.76)
    assert GLASS["light"]["now-playing"] == ("#ffffff", 0.96)
    assert GLASS["dark"]["now-playing"] == ("#2a4159", 0.96)
    assert (MENU_PAD, MENU_ITEM_RADIUS, MENU_ITEM_PAD_LEFT, MENU_ITEM_PAD_RIGHT) == (6, 10, 14, 20)
    assert MENU_ICON_LEFT == 10
    assert (COMBO_POPUP_RADIUS, COMBO_POPUP_PAD, COMBO_ITEM_RADIUS) == (12, 4, 8)
    assert RADIUS["player"] == 22 and RADIUS["sidebar"] == 24


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_qss_contains_m1123_glass_menu_combo_and_hint_rules(scheme: Scheme) -> None:
    qss = build_qss(scheme, style=UiStyle.GLASS)
    assert "$" not in qss
    assert qss.count("{") == qss.count("}")
    assert f"padding: {MENU_PAD}px;" in qss
    assert (
        f"padding: {MENU_ITEM_PAD_V}px {MENU_ITEM_PAD_RIGHT}px "
        f"{MENU_ITEM_PAD_V}px {MENU_ITEM_PAD_LEFT}px;" in qss
    )
    assert f"border-radius: {MENU_ITEM_RADIUS}px;" in qss
    assert f"QMenu::icon {{ left: {MENU_ICON_LEFT}px; }}" in qss
    assert "QMenu::icon:checked { background: transparent; border: none; }" in qss
    assert "QMenu::item:disabled:selected { background: transparent; }" in qss
    assert 'QFrame[menuHintBox="true"]:disabled' in qss
    assert "QComboBox QAbstractItemView::item {" in qss
    assert f"border-radius: {COMBO_POPUP_RADIUS}px;" in qss
    assert f"padding: {COMBO_POPUP_PAD}px;" in qss
    assert f"border-radius: {COMBO_ITEM_RADIUS}px;" in qss
    assert "min-height: 20px;" in qss
    assert "QFrame#PlayerBar {" in qss
    assert f"border-radius: {RADIUS['player']}px;" in qss
    for role in (
        "text",
        "text-secondary",
        "text-muted",
        "text-disabled",
        "accent",
        "accent-tint",
        "accent-border",
        "accent-contrast",
        "focus",
        "ok",
        "warn",
        "danger",
    ):
        assert role in SCHEMES[scheme]


# ---- cached mesh, shadows & surface painting (Qt GUI) --------------------------------------


@pytest.mark.gui
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_mesh_backdrop_cache_rebuilds_only_on_size_theme_or_dpr_change(
    qapp: QApplication, scheme: Scheme
) -> None:
    cache = MeshBackdropCache()
    size = QSize(640, 400)
    first = cache.pixmap(size, scheme, 1.0)
    assert cache.rebuilds == 1 and not first.isNull()

    # Repeated requests (hover/scroll repaints) hit the cache with zero rebuilds.
    again = cache.pixmap(size, scheme, 1.0)
    assert cache.rebuilds == 1 and again.cacheKey() == first.cacheKey()

    # Verify the 4 radial layers tint different corners rather than filling flat bg.
    img = first.toImage()
    top_left = img.pixelColor(4, 4)
    top_right = img.pixelColor(635, 48)
    bottom_left = img.pixelColor(32, 340)
    bottom_right = img.pixelColor(576, 395)
    assert len({c.name() for c in (top_left, top_right, bottom_left, bottom_right)}) >= 3

    # Size change rebuilds.
    resized = cache.pixmap(QSize(800, 500), scheme, 1.0)
    assert cache.rebuilds == 2 and resized.size() == QSize(800, 500)

    # Theme change rebuilds.
    other: Scheme = "dark" if scheme == "light" else "light"
    flipped = cache.pixmap(QSize(800, 500), other, 1.0)
    assert cache.rebuilds == 3 and flipped.toImage().pixelColor(
        4, 4
    ) != resized.toImage().pixelColor(4, 4)

    # DPR change rebuilds at scaled pixel dimensions.
    hidpi = cache.pixmap(QSize(800, 500), other, 2.0)
    assert cache.rebuilds == 4
    assert hidpi.devicePixelRatio() == pytest.approx(2.0)
    assert hidpi.size() == QSize(1600, 1000)


@pytest.mark.gui
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_sidebar_paints_frosted_fill_and_24px_rounded_bottom_right_corner(
    qapp: QApplication, scheme: Scheme
) -> None:
    for width in (CONTROL["sidebar"], CONTROL["rail"]):
        img = QImage(width, 200, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        paint_sidebar_surface(
            painter, QRectF(0.0, 0.0, float(width), 200.0), scheme, style=UiStyle.GLASS
        )
        painter.end()

        # Interior near top-left and bottom-left is filled with translucent glass.
        top_fill = img.pixelColor(4, 4)
        bottom_fill = img.pixelColor(4, 195)
        assert 80 <= top_fill.alpha() <= 200
        assert 80 <= bottom_fill.alpha() <= 200
        # Outside the 24 px lower-right rounded arc must remain completely transparent.
        assert img.pixelColor(width - 1, 199).alpha() == 0
        assert img.pixelColor(width - 3, 197).alpha() == 0
        # Right edge above the corner and bottom edge left of the corner are painted.
        assert img.pixelColor(width - 1, 50).alpha() > 0
        assert img.pixelColor(10, 199).alpha() > 0


@pytest.mark.gui
def test_paint_frosted_surface_draws_fill_rim_and_top_highlight(qapp: QApplication) -> None:
    img = QImage(160, 80, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    paint_frosted_surface(
        painter,
        QRectF(0.0, 0.0, 160.0, 80.0),
        16.0,
        glass_color("light", "overlay-top"),
        glass_color("light", "overlay-bottom"),
        glass_color("light", "overlay-rim"),
        glass_color("light", "overlay-top-edge"),
    )
    painter.end()
    # Rounded outer corner stays transparent, interior is filled, top edge carries white highlight.
    assert img.pixelColor(0, 0).alpha() == 0
    assert img.pixelColor(80, 40).alpha() > 200
    assert img.pixelColor(80, 0).name() == "#ffffff"


@pytest.mark.gui
@pytest.mark.parametrize("setting", [Theme.LIGHT, Theme.DARK])
def test_combo_dropdown_helper_installs_delegate_and_translucent_popup(
    qtbot: Any, qapp: QApplication, setting: Theme
) -> None:
    apply_theme(qapp, setting, UiStyle.GLASS)
    combo = QComboBox()
    combo.addItems(["System", "Light", "Dark"])
    install_combo_dropdown_style(combo)
    qtbot.addWidget(combo)
    combo.show()
    qtbot.waitExposed(combo)

    assert type(combo.itemDelegate()) is QStyledItemDelegate
    view = combo.view()
    assert view is not None
    popup = view.window()
    assert popup is not None and popup is not combo.window()
    assert popup.objectName() == "GlassComboPopup"
    assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert bool(popup.windowFlags() & Qt.WindowType.FramelessWindowHint)

    # Re-installing the helper is idempotent and keeps a single relayout filter.
    first_filter = popup.property("_ccComboRelayoutFilter")
    install_combo_dropdown_style(combo)
    assert popup.property("_ccComboRelayoutFilter") is first_filter

    other = Theme.DARK if setting is Theme.LIGHT else Theme.LIGHT
    for active in (setting, other):
        apply_theme(qapp, active, UiStyle.GLASS)
        QApplication.processEvents()
        combo.showPopup()
        QApplication.processEvents()
        assert view.isVisible()
        rects = [view.visualRect(combo.model().index(i, 0)) for i in range(combo.count())]
        for first, second in itertools.pairwise(rects):
            assert first.bottom() < second.top(), (active, [(r.y(), r.height()) for r in rects])
        img = popup.grab().toImage()
        w, h = img.width(), img.height()
        for pt in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            assert img.pixelColor(*pt).alpha() == 0, (active, pt)
        assert img.pixelColor(w // 2, 0).alpha() >= 200
        mid_alpha = img.pixelColor(w - 3, h // 2).alpha()
        assert 200 <= mid_alpha < 255
        combo.hidePopup()

    combo.setCurrentIndex(2)
    assert combo.currentText() == "Dark"


# ---- MainWindow shell, sidebar, player bar & shadows ---------------------------------------


@pytest.mark.gui
def test_main_window_backdrop_transparency_and_mesh_cache_efficiency(
    qtbot: Any, qapp: QApplication, window: MainWindow
) -> None:
    apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
    assert isinstance(window.centralWidget(), GlassBackdrop)
    assert window.backdrop is window.centralWidget()
    for widget in (
        window.content,
        window.stack,
        window.view_pane,
        window.view_pane.viewport(),
        window.panel_body,
        window.panel_body.viewport(),
        window.sidebar,
        window.player_bar,
        window.panel,
    ):
        assert not widget.autoFillBackground()

    window.grab()
    before = window.backdrop.mesh_cache.rebuilds
    assert before >= 1

    # Repainting without size/theme/DPR change reuses the cached mesh.
    window.backdrop.update()
    QApplication.processEvents()
    window.grab()
    assert window.backdrop.mesh_cache.rebuilds == before

    # Switching theme rebuilds the cached mesh cleanly.
    apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
    QApplication.processEvents()
    window.grab()
    assert window.backdrop.mesh_cache.rebuilds > before


@pytest.mark.gui
def test_sidebar_icon_roles_and_compact_rail_geometry(window: MainWindow, qtbot: Any) -> None:
    assert window.sidebar.width() == CONTROL["sidebar"]
    assert window.sidebar.buttons[View.PLAYLIST].property("ccIconRole") == "accent-text"
    assert window.sidebar.buttons[View.QUEUE].property("ccIconRole") == "text-secondary"
    # Sidebar stops cleanly above the player bar with the layout gap preserved.
    sidebar_bottom = window.sidebar.mapTo(window.backdrop, QPoint(0, window.sidebar.height())).y()
    bar_top = window.player_bar.mapTo(window.backdrop, QPoint(0, 0)).y()
    assert sidebar_bottom < bar_top

    window.resize(850, 600)
    qtbot.waitUntil(lambda: window.narrow)
    assert window.sidebar.width() == CONTROL["rail"]
    sidebar_bottom_narrow = window.sidebar.mapTo(
        window.backdrop, QPoint(0, window.sidebar.height())
    ).y()
    bar_top_narrow = window.player_bar.mapTo(window.backdrop, QPoint(0, 0)).y()
    assert sidebar_bottom_narrow < bar_top_narrow


@pytest.mark.gui
def test_player_bar_contact_shadows_and_reduce_effects(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
    bar = window.player_bar
    assert bar.height() == CONTROL["player-bar"]

    play_effect = bar.play_button.graphicsEffect()
    prev_effect = bar.previous_button.graphicsEffect()
    expand_effect = bar.expand_button.graphicsEffect()
    assert isinstance(play_effect, QGraphicsDropShadowEffect)
    assert isinstance(prev_effect, QGraphicsDropShadowEffect)
    assert isinstance(expand_effect, QGraphicsDropShadowEffect)
    assert play_effect.blurRadius() == SHADOW_CONTROL_PRIMARY_BLUR
    assert prev_effect.blurRadius() == SHADOW_CONTROL_BLUR
    assert play_effect.offset().y() == 1.0
    assert play_effect.color().alpha() == 36

    # Expand is always enabled -> contact shadow on; play is disabled with no device -> shadow off.
    assert expand_effect.isEnabled()
    assert not bar.play_button.isEnabled() and not play_effect.isEnabled()

    # Connect a device with an item so play becomes enabled -> shadow turns on automatically.
    state = Snapshot(
        devices=DeviceState((DeviceSummary("d1", "TV", "Chromecast"),), "d1"),
        queue=QueueState((QueueEntry("i1", "Movie", 120.0),), "i1"),
        state=PlayerState.PAUSED,
        progress=Progress(10.0, 120.0),
        volume=VolumeState(0.5, False),
    )
    push(qtbot, core, bridge, state)
    qtbot.waitUntil(bar.play_button.isEnabled)
    assert play_effect.isEnabled() and prev_effect.isEnabled()

    # Theme switch to dark updates contact shadow alpha to 62.
    apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
    QApplication.processEvents()
    assert play_effect.color().alpha() == 62

    # Reduce effects turns off all contact shadows and floating overlay shadow, then restores them.
    window.toggle_overlay()
    assert window.overlay_open()
    assert isinstance(window.panel_shadow, FloatingShadowOverlay)
    assert window.panel_shadow.isVisible()
    assert window.panel_shadow.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert window.panel_shadow.focusPolicy() == Qt.FocusPolicy.NoFocus

    window.set_reduce_effects(True, save=False)
    assert not play_effect.isEnabled()
    assert not expand_effect.isEnabled()
    assert not window.panel_shadow.isVisible()

    window.set_reduce_effects(False, save=False)
    assert play_effect.isEnabled()
    assert expand_effect.isEnabled()
    assert window.panel_shadow.isVisible()

    # Switching layout to BESIDE hides the overlay shadow cleanly.
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    assert not window.panel_shadow.isVisible()


@pytest.mark.gui
def test_player_popups_have_translucent_frameless_glass_chrome(
    qtbot: Any, qapp: QApplication, window: MainWindow
) -> None:
    apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
    bar = window.player_bar
    for popup in (bar.volume_popup, bar.seek.preview):
        assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert bool(popup.windowFlags() & Qt.WindowType.FramelessWindowHint)
        assert bool(popup.windowFlags() & Qt.WindowType.NoDropShadowWindowHint)
    assert bar.volume_popup.objectName() == "VolumePopup"
    assert bar.seek.preview.objectName() == "SeekPreview"

    # Both top-level translucent popups paint QSS glass fills, top highlight, and transparent
    # corners across live Light <-> Dark switches (including SeekPreview with a thumbnail frame).
    thumb = QPixmap(CONTROL["preview-w"], CONTROL["preview-h"])
    thumb.fill(QColor("#224466"))
    for setting, expected_top in ((Theme.LIGHT, "#ffffff"), (Theme.DARK, "#8da9be")):
        apply_theme(qapp, setting, UiStyle.GLASS)
        QApplication.processEvents()
        bar.set_narrow(True)
        bar.volume_popup.show()
        QApplication.processEvents()
        vimg = bar.volume_popup.grab().toImage()
        vw, vh = vimg.width(), vimg.height()
        for pt in ((0, 0), (vw - 1, 0), (0, vh - 1), (vw - 1, vh - 1)):
            assert vimg.pixelColor(*pt).alpha() == 0, (setting, pt)
        assert vimg.pixelColor(vw // 2, 0).name() == expected_top
        assert 200 <= vimg.pixelColor(4, vh // 2).alpha() < 255
        bar.volume_popup.hide()

        bar.seek.preview.show_at(bar.seek, 20, 90.0, thumb)
        QApplication.processEvents()
        simg = bar.seek.preview.grab().toImage()
        sw, sh = simg.width(), simg.height()
        for pt in ((0, 0), (sw - 1, 0), (0, sh - 1), (sw - 1, sh - 1)):
            assert simg.pixelColor(*pt).alpha() == 0, (setting, pt)
        assert simg.pixelColor(sw // 2, 0).name() == expected_top
        assert 200 <= simg.pixelColor(2, sh // 2).alpha() < 255
        bar.seek.preview.hide()
    bar.set_narrow(False)


# ---- Slice 2: delegates, toolbars, viewports, Settings tabs & combo dropdowns --------------


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_row_delegate_glass_fill_border_and_play_chip(
    qtbot: Any, qapp: QApplication, setting: Theme, scheme: Scheme
) -> None:
    apply_theme(qapp, setting, UiStyle.GLASS)
    model = PlaylistModel()
    model.set_rows(
        "p1",
        (
            QueueEntry("i0", "Alpha", 120.0),
            QueueEntry("i1", "Beta", 240.0),
        ),
    )
    model.set_play("i1", PlayerState.PLAYING, None)
    delegate = RowDelegate()
    row_rect = QRect(0, 0, 520, CONTROL["row"] + 4)
    rects = row_rects(row_rect)

    def render_row(row: int) -> QImage:
        img = QImage(row_rect.size(), QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        opt = QStyleOptionViewItem()
        opt.rect = row_rect
        opt.font = qapp.font()
        painter = QPainter(img)
        delegate.paint(painter, opt, model.index(row, 0))
        painter.end()
        return img

    try:
        set_reduce_effects(False)
        normal = render_row(0)
        current = render_row(1)

        # Normal row fill and border use translucent M11.23 glass row tokens.
        expected_fill = glass_color(scheme, "row")
        expected_border = glass_color(scheme, "row-border")
        fill_px = normal.pixelColor(rects.title.right() - 20, rects.body.center().y())
        assert abs(fill_px.alpha() - expected_fill.alpha()) <= 2
        assert abs(fill_px.red() - expected_fill.red()) <= 2
        assert abs(fill_px.green() - expected_fill.green()) <= 2
        assert abs(fill_px.blue() - expected_fill.blue()) <= 2

        border_px = normal.pixelColor(rects.body.center().x(), rects.body.top())
        assert 20 <= border_px.alpha() <= 245
        assert border_px != fill_px
        if scheme == "light":
            assert border_px.red() >= 250 and border_px.alpha() > fill_px.alpha()
        else:
            assert border_px.red() > fill_px.red() + 20
            assert border_px.blue() > fill_px.blue() + 20
        assert expected_border.alpha() == (211 if scheme == "light" else 43)

        # Circular play chip paints vertical gradient inside r.play; current uses cyan gradient.
        chip_top_px = normal.pixelColor(rects.play.center().x(), rects.play.top() + 3)
        chip_bot_px = normal.pixelColor(rects.play.center().x(), rects.play.bottom() - 3)
        assert chip_top_px != chip_bot_px
        cur_top_px = current.pixelColor(rects.play.center().x(), rects.play.top() + 3)
        cur_bot_px = current.pixelColor(rects.play.center().x(), rects.play.bottom() - 3)
        assert cur_top_px != cur_bot_px
        assert cur_top_px != chip_top_px

        # Faint shadow contours below the chip disappear when reduce_effects is enabled.
        chip_img_on = QImage(40, 40, QImage.Format.Format_ARGB32)
        chip_img_on.fill(Qt.GlobalColor.transparent)
        p = QPainter(chip_img_on)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_play_chip(p, QRectF(6.5, 6.5, 27.0, 27.0), scheme, current=False, reduced=False)
        p.end()

        chip_img_off = QImage(40, 40, QImage.Format.Format_ARGB32)
        chip_img_off.fill(Qt.GlobalColor.transparent)
        p = QPainter(chip_img_off)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_play_chip(p, QRectF(6.5, 6.5, 27.0, 27.0), scheme, current=False, reduced=True)
        p.end()

        # 2 px below the circle: shadow contour present when not reduced, absent when reduced.
        assert chip_img_on.pixelColor(20, 35).alpha() > 0
        assert chip_img_off.pixelColor(20, 35).alpha() == 0

        # Disabled chip has no shadow contours regardless of reduce_effects.
        chip_disabled = QImage(40, 40, QImage.Format.Format_ARGB32)
        chip_disabled.fill(Qt.GlobalColor.transparent)
        p = QPainter(chip_disabled)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_play_chip(
            p, QRectF(6.5, 6.5, 27.0, 27.0), scheme, current=True, enabled=False, reduced=False
        )
        p.end()
        assert chip_disabled.pixelColor(20, 35).alpha() == 0

        # Reduce effects changes the rendered normal row (faint chip contours omitted).
        set_reduce_effects(True)
        normal_reduced = render_row(0)
        assert normal_reduced != normal

        # Hit target on r.play still emits playClicked.
        clicks: list[int] = []
        delegate.playClicked.connect(clicks.append)
        opt = QStyleOptionViewItem()
        opt.rect = row_rect
        event = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            QPointF(rects.play.center()),
            QPointF(rects.play.center()),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        assert delegate.editorEvent(event, model, opt, model.index(0, 0))
        assert clicks == [0]
    finally:
        set_reduce_effects(False)


@pytest.mark.gui
def test_playlist_toolbar_contact_shadows_and_transparent_viewports(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
    pv = window.playlist_view
    qv = window.queue_view
    lv = window.library_view
    dv = window.devices_view
    sv = window.settings_view

    # Square playlist toolbar buttons carry contact shadows (off when empty, on with rows).
    toolbar_buttons = (
        pv.shuffle_button,
        pv.repeat_button,
        pv.sort_button,
        pv.select_button,
        pv.remove_button,
    )
    for btn in toolbar_buttons:
        effect = btn.graphicsEffect()
        assert isinstance(effect, QGraphicsDropShadowEffect)
        assert effect.blurRadius() == SHADOW_CONTROL_BLUR
        assert effect.offset().y() == 1.0
        assert effect.color().alpha() == 36
        assert not btn.isEnabled() and not effect.isEnabled()

    assert pv.selection_bar.property("card") == "true"
    assert not pv.selection_bar.autoFillBackground()

    entry = QueueEntry("i1", "Movie", 180.0, resume_position=45.0)
    info = PlaylistInfo("p1", "Movies", (entry,), remembered_item_id="i1", stopped_at=45.0)
    state = Snapshot(
        playlists=PlaylistsState((info,), "p1"),
        queue=QueueState((entry,), None),
        devices=DeviceState((DeviceSummary("d1", "Living Room", "Chromecast"),), None),
    )
    push(qtbot, core, bridge, state)
    qtbot.waitUntil(pv.shuffle_button.isEnabled)

    for btn in toolbar_buttons:
        effect = btn.graphicsEffect()
        assert isinstance(effect, QGraphicsDropShadowEffect)
        assert effect.isEnabled()

    # Theme switch updates shadow alpha to dark (62), and reduce_effects disables them.
    apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
    QApplication.processEvents()
    for btn in toolbar_buttons:
        effect = btn.graphicsEffect()
        assert isinstance(effect, QGraphicsDropShadowEffect)
        assert effect.color().alpha() == 62

    window.set_reduce_effects(True, save=False)
    for btn in toolbar_buttons:
        effect = btn.graphicsEffect()
        assert isinstance(effect, QGraphicsDropShadowEffect)
        assert not effect.isEnabled()
    window.set_reduce_effects(False, save=False)
    for btn in toolbar_buttons:
        effect = btn.graphicsEffect()
        assert isinstance(effect, QGraphicsDropShadowEffect)
        assert effect.isEnabled()

    # Transparent scroll areas, viewports, and stacked containers let the mesh show through.
    transparent_widgets = [
        pv.list,
        pv.list.viewport(),
        pv.empty,
        pv.empty.viewport(),
        pv.empty.widget(),
        pv.body,
        qv.list,
        qv.list.viewport(),
        qv.empty,
        qv.empty.viewport(),
        qv.empty.widget(),
        qv.body,
        lv.scroll_area,
        lv.scroll_area.viewport(),
        lv.card_box,
        lv.empty,
        lv.empty.viewport(),
        lv.empty.widget(),
        lv.body,
        dv.scroll_area,
        dv.scroll_area.viewport(),
        dv.scroll_area.widget(),
        sv.tabs,
        *sv.tabs.findChildren(QStackedWidget),
    ]
    for area in sv.pages:
        transparent_widgets.extend([area, area.viewport(), area.widget()])
    for widget in transparent_widgets:
        assert widget is not None
        assert not widget.autoFillBackground(), widget

    # Cards keep glass card="true" and Continue keeps solid teal accent Resume.
    assert pv.continue_card.property("card") == "true"
    assert lv.continue_card.property("card") == "true"
    assert pv.continue_card.resume_button.property("variant") == "accent"
    assert lv.cards["p1"].property("card") == "true"
    assert dv.cards["d1"].property("card") == "true"


@pytest.mark.gui
def test_settings_tab_icons_theme_refresh_and_800x560_fit(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    apply_theme(qapp, Theme.LIGHT)
    window.sidebar.select(View.SETTINGS)
    sv = window.settings_view
    tabs = sv.tabs

    assert tabs.count() == 4
    assert tabs.iconSize() == QSize(16, 16)
    for idx in range(4):
        assert not tabs.tabIcon(idx).isNull()

    # Active tab icon uses normal text ink; inactive uses secondary ink.
    light_active = tabs.tabIcon(0).pixmap(16, 16).toImage()
    tabs.setCurrentIndex(1)
    QApplication.processEvents()
    light_inactive = tabs.tabIcon(0).pixmap(16, 16).toImage()
    assert light_active != light_inactive

    # About tab icon also refreshes between inactive/active and light/dark.
    about_light_inactive = tabs.tabIcon(3).pixmap(16, 16).toImage()
    tabs.setCurrentIndex(3)
    QApplication.processEvents()
    about_light_active = tabs.tabIcon(3).pixmap(16, 16).toImage()
    assert about_light_active != about_light_inactive

    # Switching to dark theme refreshes tab icons cleanly.
    apply_theme(qapp, Theme.DARK)
    QApplication.processEvents()
    dark_inactive = tabs.tabIcon(0).pixmap(16, 16).toImage()
    assert dark_inactive != light_inactive
    about_dark_active = tabs.tabIcon(3).pixmap(16, 16).toImage()
    assert about_dark_active != about_light_active

    # At minimum window size 800 x 560, all 4 tabs and all 4 tab pages fit without horizontal clip.
    sv.web_access = lambda: ("http://192.0.2.10:8765/", "482195")
    push(
        qtbot,
        core,
        bridge,
        Snapshot(settings=Settings(web_interface_enabled=True, theme=Theme.DARK)),
    )
    for style in (UiStyle.DEFAULT, UiStyle.GLASS):
        for setting in (Theme.LIGHT, Theme.DARK):
            apply_theme(qapp, setting, style)
            window.resize(800, 560)
            qtbot.wait(30)
            bar = tabs.tabBar()
            for idx, area in enumerate(sv.pages):
                tabs.setCurrentIndex(idx)
                qtbot.wait(20)
                assert bar.rect().contains(bar.tabRect(idx)), (
                    style,
                    setting,
                    idx,
                    bar.rect(),
                    bar.tabRect(idx),
                )
                page = area.widget()
                assert page is not None
                assert page.width() <= area.viewport().width(), (
                    style,
                    setting,
                    idx,
                    page.width(),
                    area.viewport().width(),
                )
    assert sv.about_hero.property("aboutCard") == "true"
    assert sv.about_signal.property("aboutCard") == "true"
    for widget in (sv.about_hero, sv.about_signal, sv.about_artwork, sv.signal_diagram):
        assert not widget.autoFillBackground()


@pytest.mark.gui
def test_settings_and_devices_combos_install_styled_item_delegate(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
    state = Snapshot(
        devices=DeviceState(
            (
                DeviceSummary("d1", "Living Room", "Chromecast Ultra"),
                DeviceSummary("d2", "Bedroom TV", "Chromecast with Google TV"),
            ),
            "d1",
        )
    )
    push(qtbot, core, bridge, state)
    qtbot.waitUntil(lambda: len(window.devices_view.cards) == 2)

    settings_combos = window.settings_view.findChildren(QComboBox)
    assert len(settings_combos) == 6
    device_combos = window.devices_view.findChildren(QComboBox)
    assert len(device_combos) == 2

    for combo in (*settings_combos, *device_combos):
        assert type(combo.itemDelegate()) is QStyledItemDelegate
        view = combo.view()
        assert view is not None
        popup = view.window()
        assert popup is not None and popup is not combo.window()
        assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert bool(popup.windowFlags() & Qt.WindowType.FramelessWindowHint)


# ---- Slice 3: menus, StyledMenu, shutdown hint pill, tray, dialogs & notices ---------------


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_styled_menu_shared_padding_danger_alignment_and_checked_glyph(
    qtbot: Any, qapp: QApplication, setting: Theme, scheme: Scheme
) -> None:
    apply_theme(qapp, setting, UiStyle.GLASS)
    assert StyledMenu._ITEM_LEFT_PAD == MENU_ITEM_PAD_LEFT == 14
    assert StyledMenu._ITEM_RIGHT_PAD == MENU_ITEM_PAD_RIGHT == 20

    menu = StyledMenu()
    qtbot.addWidget(menu)
    assert menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert bool(menu.windowFlags() & Qt.WindowType.FramelessWindowHint)
    assert bool(menu.windowFlags() & Qt.WindowType.NoDropShadowWindowHint)
    assert bool(menu.windowFlags() & Qt.WindowType.Popup)

    normal = menu.addAction("MMMM")
    set_action_icon(normal, "trash-2")
    danger = menu.addAction("MMMM")
    set_action_icon(danger, "trash-2", "danger")
    checked = menu.addAction("Checked")
    checked.setCheckable(True)
    checked.setChecked(True)
    set_action_icon(checked, "monitor", checkable=True)

    menu.show()
    QApplication.processEvents()
    img = menu.grab().toImage()

    # Rounded 16 px corners clip cleanly with zero dark square corner pixels.
    assert img.pixelColor(0, 0).alpha() == 0
    assert img.pixelColor(menu.width() - 1, 0).alpha() == 0
    assert img.pixelColor(0, menu.height() - 1).alpha() == 0
    assert img.pixelColor(menu.width() - 1, menu.height() - 1).alpha() == 0

    # Danger item label aligns horizontally with the adjacent normal item label.
    def label_ink_span(act: QAction) -> tuple[int, int]:
        rect = menu.actionGeometry(act)
        mid_y = rect.center().y()
        bg = img.pixelColor(rect.right() - 4, mid_y)
        xs = [
            x
            for x in range(rect.left() + 30, rect.right())
            if abs(img.pixelColor(x, mid_y).red() - bg.red()) > 20
            or abs(img.pixelColor(x, mid_y).green() - bg.green()) > 20
            or abs(img.pixelColor(x, mid_y).blue() - bg.blue()) > 20
        ]
        assert xs
        return min(xs), max(xs)

    assert label_ink_span(normal) == label_ink_span(danger)

    # Checked menu actions draw a single accent check glyph in State.On and semantic icon in Off.
    chk = checkable_icon("monitor", size=16)
    assert (
        chk.pixmap(16, 16, QIcon.Mode.Normal, QIcon.State.On).toImage()
        == icon("check", "accent-text", 16).pixmap(16, 16).toImage()
    )
    assert (
        chk.pixmap(16, 16, QIcon.Mode.Normal, QIcon.State.Off).toImage()
        == icon("monitor", "text", 16).pixmap(16, 16).toImage()
    )

    # Keyboard navigation works on glass menus.
    qtbot.keyClick(menu, Qt.Key.Key_Down)
    assert menu.activeAction() is normal
    qtbot.keyClick(menu, Qt.Key.Key_Down)
    assert menu.activeAction() is danger
    qtbot.keyClick(menu, Qt.Key.Key_Escape)
    assert not menu.isVisible()


@pytest.mark.gui
def test_all_app_owned_menus_and_tray_use_glass_chrome(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
    entry = QueueEntry("i1", "Movie", 120.0)
    info = PlaylistInfo("p1", "Movies", (entry,))
    push(
        qtbot,
        core,
        bridge,
        Snapshot(playlists=PlaylistsState((info,), "p1"), queue=QueueState((entry,), "i1")),
    )
    view_menu = next(a.menu() for a in window.overflow_menu.actions() if a.text() == "View")
    assert view_menu is not None
    now_playing_menu = view_menu.actions()[0].menu()
    assert now_playing_menu is not None
    tools_menu = next(a.menu() for a in window.overflow_menu.actions() if a.text() == "Tools")
    assert tools_menu is not None

    tray = Tray(
        window,
        toggle_window=lambda: None,
        play_pause=lambda: None,
        next_item=lambda: None,
        previous_item=lambda: None,
        quit_app=lambda: None,
    )
    assert isinstance(tray.menu, StyledMenu)
    assert isinstance(tray.power_unavailable_action, QAction)
    assert not isinstance(tray.power_unavailable_action, QWidgetAction)
    assert not tray.power_unavailable_action.isEnabled()

    menus = [
        window.overflow_menu,
        window.file_menu,
        window.add_menu,
        view_menu,
        now_playing_menu,
        tools_menu,
        window.track_menus.subtitles,
        window.track_menus.audio,
        window.device_menu,
        window.playlist_view.sort_menu,
        window.playlist_view.remove_menu,
        window.playlist_view.fill_switcher_menu(),
        window.playlist_view.row_menu(),
        window.queue_view.row_menu(),
        tray.menu,
    ]
    for menu in menus:
        assert menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground), menu
        assert bool(menu.windowFlags() & Qt.WindowType.FramelessWindowHint), menu
        assert bool(menu.windowFlags() & Qt.WindowType.NoDropShadowWindowHint), menu
        assert bool(menu.windowFlags() & Qt.WindowType.Popup), menu
    tray.deleteLater()


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_menu_unavailable_hint_alignment_box_and_vivid_warn_icon(
    qtbot: Any, qapp: QApplication, setting: Theme, scheme: Scheme
) -> None:
    apply_theme(qapp, setting)
    menu = StyledMenu()
    qtbot.addWidget(menu)
    action = make_menu_unavailable_hint(menu)
    menu.addAction(action)
    assert not action.isEnabled()

    outer = action.defaultWidget()
    assert outer is not None
    assert not outer.autoFillBackground()
    outer_layout = outer.layout()
    assert isinstance(outer_layout, QVBoxLayout)
    assert outer_layout.contentsMargins() == QMargins(0, 3, 0, 5)

    boxes = [f for f in outer.findChildren(QFrame) if f.property("menuHintBox") is True]
    assert len(boxes) == 1
    box = boxes[0]
    row = box.layout()
    assert isinstance(row, QHBoxLayout)
    assert row.contentsMargins() == QMargins(MENU_ICON_LEFT, 7, 12, 7)
    assert row.spacing() == 8
    assert row.count() == 2
    assert row.itemAt(0).alignment() == Qt.AlignmentFlag.AlignVCenter
    assert row.itemAt(1).alignment() == Qt.AlignmentFlag.AlignVCenter

    icon_widget = row.itemAt(0).widget()
    text_label = row.itemAt(1).widget()
    assert icon_widget is not None and not isinstance(icon_widget, QLabel)
    assert isinstance(text_label, QLabel)
    assert text_label.wordWrap()
    assert text_label.property("menuHint") is True

    # Even while action.isEnabled() is False, the painted icon stays vivid amber warn (not grey).
    menu.show()
    QApplication.processEvents()
    icon_img = icon_widget.grab().toImage()
    expected = color(scheme, "warn")
    vivid_matches = sum(
        1
        for x in range(icon_img.width())
        for y in range(icon_img.height())
        if icon_img.pixelColor(x, y).saturation() > 100
        and abs(icon_img.pixelColor(x, y).red() - expected.red()) <= 35
        and abs(icon_img.pixelColor(x, y).green() - expected.green()) <= 35
        and abs(icon_img.pixelColor(x, y).blue() - expected.blue()) <= 35
    )
    assert vivid_matches >= 15
    menu.hide()


@pytest.mark.gui
@pytest.mark.parametrize("setting", [Theme.LIGHT, Theme.DARK])
def test_subtitle_dialog_glass_layout_dark_preview_combos_and_short_scroll(
    qtbot: Any, qapp: QApplication, setting: Theme
) -> None:
    apply_theme(qapp, setting)
    dialog = SubtitleDialog(pick_colour=lambda _c, _p: None, pick_background=lambda _c, _p: None)
    qtbot.addWidget(dialog)
    dialog.show_style(SubtitleStyle(position_percent=80))
    dialog.show()
    qtbot.waitExposed(dialog)

    # Fixed title sits above the scroll area; scroll area and content are transparent.
    assert dialog.title_label.property("role") == "dialog-title"
    assert dialog.title_label.parentWidget() is dialog
    assert not dialog.scroll_area.isAncestorOf(dialog.title_label)
    assert dialog.title_label.y() < dialog.scroll_area.y()
    assert not dialog.scroll_area.autoFillBackground()
    assert not dialog.scroll_area.viewport().autoFillBackground()
    assert not dialog._content.autoFillBackground()
    assert dialog.scroll_area.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff

    # Full height when screen permits -> no vertical scroll needed.
    assert dialog.scroll_area.verticalScrollBar().maximum() == 0

    # Every QComboBox uses QStyledItemDelegate and translucent frameless popup.
    combos = dialog.findChildren(QComboBox)
    assert len(combos) == 4
    for combo in combos:
        assert type(combo.itemDelegate()) is QStyledItemDelegate
        view = combo.view()
        assert view is not None
        popup = view.window()
        assert popup is not None and popup is not combo.window()
        assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert bool(popup.windowFlags() & Qt.WindowType.FramelessWindowHint)

    # Preview remains 320 x 180 and dark in both light and dark themes.
    assert dialog.preview.size() == QSize(StylePreview.WIDTH, StylePreview.HEIGHT)
    preview_img = dialog.preview.grab().toImage()
    assert preview_img.pixelColor(8, 8).lightness() < 90
    assert preview_img.pixelColor(StylePreview.WIDTH - 8, 8).lightness() < 90

    # On short height, title stays fixed while the form scrolls vertically to the last control.
    title_y_before = dialog.title_label.y()
    dialog.resize(dialog.width(), 380)
    qtbot.wait(20)
    vbar = dialog.scroll_area.verticalScrollBar()
    assert vbar.maximum() > 0
    vbar.setValue(vbar.maximum())
    QApplication.processEvents()
    assert dialog.title_label.y() == title_y_before
    vp = dialog.scroll_area.viewport()
    assert dialog._content.width() <= vp.width()
    last_center = dialog.height_slider.mapTo(vp, dialog.height_slider.rect().center())
    assert vp.rect().contains(last_center)
    dialog.close()


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_glass_dialogs_and_notices_styling(
    qtbot: Any, qapp: QApplication, setting: Theme, scheme: Scheme
) -> None:
    apply_theme(qapp, setting, UiStyle.GLASS)

    # WebDialog: margins, transparent access widget, QR dark on white with quiet zone.
    web = WebDialog()
    qtbot.addWidget(web)
    web.show_access("http://192.0.2.10:8765/", "482195")
    assert web.layout() is not None
    assert web.layout().contentsMargins() == QMargins(18, 15, 18, 16)
    assert not web.access.autoFillBackground()
    qr_img = web.qr.pixmap().toImage()
    assert qr_img.pixelColor(0, 0).name() == "#ffffff"
    assert "#000000" in {
        qr_img.pixelColor(x, y).name()
        for x in range(0, qr_img.width(), 2)
        for y in range(0, qr_img.height(), 2)
    }

    # FfmpegDialog, PlanDialog, ConfirmShutdownDialog margins and transparency.
    ffmpeg = FfmpegDialog(
        "ffmpeg_missing",
        check=lambda _p: None,
        guidance=FfmpegGuidance("Install ffmpeg.", ("sudo apt install ffmpeg",), True),
    )
    qtbot.addWidget(ffmpeg)
    assert ffmpeg.layout() is not None
    assert ffmpeg.layout().contentsMargins() == QMargins(18, 15, 18, 16)

    plan = PlanDialog()
    qtbot.addWidget(plan)
    assert plan.layout() is not None
    assert plan.layout().contentsMargins() == QMargins(18, 15, 18, 16)
    assert not plan.details.autoFillBackground()
    assert plan.details_button.property("actionButton") is True

    confirm = ConfirmShutdownDialog()
    qtbot.addWidget(confirm)
    assert confirm.layout() is not None
    assert confirm.layout().contentsMargins() == QMargins(22, 22, 22, 20)

    # ErrorBanner (reconnecting warn + error danger) and Toast glass overlay & shadow.
    host = QWidget()
    host.resize(650, 260)
    qtbot.addWidget(host)
    banner = ErrorBanner(host)
    banner.setFixedWidth(600)
    toast = Toast(host)
    host.show()
    qtbot.waitExposed(host)

    assert not banner.autoFillBackground()
    banner.show_reconnecting("Living Room TV")
    banner.adjustSize()
    QApplication.processEvents()
    warn_img = banner.grab().toImage()
    assert warn_img.pixelColor(1, banner.height() // 2).name() == color(scheme, "warn").name()

    banner.show_error("media_not_found")
    banner.adjustSize()
    QApplication.processEvents()
    danger_img = banner.grab().toImage()
    assert danger_img.pixelColor(1, banner.height() // 2).name() == color(scheme, "danger").name()

    assert not toast.autoFillBackground()
    assert isinstance(toast.shadow, FloatingShadowOverlay)
    try:
        glass_mod.set_reduce_effects(False)
        toast.show_message("Diagnostics saved.")
        QApplication.processEvents()
        assert toast.isVisible() and toast.shadow.isVisible()
        glass_mod.set_reduce_effects(True)
        toast.refresh_shadow()
        assert not toast.shadow.isVisible()
        toast.hide()
        QApplication.processEvents()
        assert not toast.isVisible()
    finally:
        glass_mod.set_reduce_effects(False)
    host.close()


# ---- Independent verification: popups, menus, responsive, scroll perf & WCAG contrast ------


@pytest.mark.gui
@pytest.mark.parametrize("setting", [Theme.LIGHT, Theme.DARK])
def test_combo_dropdown_renders_glass_surface_and_non_overlapping_rows(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow, setting: Theme
) -> None:
    """Every styled QComboBox popup paints a translucent rounded glass panel with non-overlapping
    rows, preserves FontRole in SubtitleDialog.font_combo, and handles Down/Enter/Esc."""
    apply_theme(qapp, setting, UiStyle.GLASS)
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            devices=DeviceState((DeviceSummary("d1", "Living Room", "Chromecast Ultra"),), "d1")
        ),
    )
    qtbot.waitUntil(lambda: len(window.devices_view.cards) == 1)
    dialog = SubtitleDialog(pick_colour=lambda _c, _p: None, pick_background=lambda _c, _p: None)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)

    combos = [
        *window.settings_view.findChildren(QComboBox),
        *window.devices_view.findChildren(QComboBox),
        *dialog.findChildren(QComboBox),
    ]
    assert len(combos) == 11
    for combo in combos:
        combo.showPopup()
        QApplication.processEvents()
        view = combo.view()
        assert view is not None
        popup = view.window()
        assert popup is not None
        rects = [view.visualRect(combo.model().index(r, 0)) for r in range(min(combo.count(), 4))]
        for first, second in itertools.pairwise(rects):
            assert first.bottom() < second.top(), (
                combo.accessibleName(),
                [(r.y(), r.height()) for r in rects],
            )
        img = popup.grab().toImage()
        w, h = img.width(), img.height()
        assert img.pixelColor(0, 0).alpha() == 0
        assert img.pixelColor(w // 2, 0).alpha() >= 200, (combo.accessibleName(), setting)
        assert img.pixelColor(w - 3, h // 2).alpha() >= 200, (combo.accessibleName(), setting)
        combo.hidePopup()

    # FontRole previews render distinct glyphs inside the popup and Down/Enter/Esc works.
    fc = dialog.font_combo
    assert fc.itemData(2, Qt.ItemDataRole.FontRole) != fc.itemData(3, Qt.ItemDataRole.FontRole)
    fc.showPopup()
    QApplication.processEvents()
    view = fc.view()
    assert view is not None and view.isVisible()
    fpopup = view.window()
    assert fpopup is not None
    with_role = fpopup.grab().toImage()
    saved_font = fc.itemData(7, Qt.ItemDataRole.FontRole)
    fc.setItemData(7, None, Qt.ItemDataRole.FontRole)
    view.viewport().update()
    QApplication.processEvents()
    without_role = fpopup.grab().toImage()
    fc.setItemData(7, saved_font, Qt.ItemDataRole.FontRole)
    assert any(
        with_role.pixelColor(x, y) != without_role.pixelColor(x, y)
        for x in range(with_role.width())
        for y in range(with_role.height())
    )
    before = fc.currentIndex()
    qtbot.keyClick(view, Qt.Key.Key_Down)
    qtbot.keyClick(view, Qt.Key.Key_Return)
    QApplication.processEvents()
    assert fc.currentIndex() == before + 1
    fc.showPopup()
    QApplication.processEvents()
    qtbot.keyClick(view, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert not view.isVisible()
    dialog.close()


@pytest.mark.gui
def test_combo_dropdown_dynamic_items_scroll_and_live_theme_switch(
    qtbot: Any, qapp: QApplication
) -> None:
    """Items added after install_combo_dropdown_style, dynamic clear/repopulate, empty combo,
    live Light <-> Dark switches while open, and long scrollable combos stay cleanly laid out."""
    apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)

    # Empty combo does not crash on showPopup/hidePopup.
    empty = QComboBox()
    install_combo_dropdown_style(empty)
    qtbot.addWidget(empty)
    empty.show()
    qtbot.waitExposed(empty)
    empty.showPopup()
    QApplication.processEvents()
    empty.hidePopup()

    # Items added AFTER install_combo_dropdown_style + live theme switch while open + repopulate.
    combo = QComboBox()
    install_combo_dropdown_style(combo)
    combo.addItems(["Alpha", "Beta", "Gamma", "Delta"])
    qtbot.addWidget(combo)
    combo.show()
    qtbot.waitExposed(combo)

    combo.showPopup()
    QApplication.processEvents()
    view = combo.view()
    assert view is not None
    popup = view.window()
    assert popup is not None
    for setting, expected_top in ((Theme.LIGHT, "#ffffff"), (Theme.DARK, "#8da9be")):
        apply_theme(qapp, setting, UiStyle.GLASS)
        QApplication.processEvents()
        rects = [view.visualRect(combo.model().index(i, 0)) for i in range(combo.count())]
        for first, second in itertools.pairwise(rects):
            assert first.bottom() < second.top(), (setting, [(r.y(), r.height()) for r in rects])
        img = popup.grab().toImage()
        w, h = img.width(), img.height()
        for pt in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            assert img.pixelColor(*pt).alpha() == 0, (setting, pt)
        assert img.pixelColor(w // 2, 0).name() == expected_top
        assert 200 <= img.pixelColor(w - 3, h // 2).alpha() < 255
    combo.hidePopup()

    combo.clear()
    combo.addItems([f"Dynamic {i}" for i in range(6)])
    combo.showPopup()
    QApplication.processEvents()
    rects = [view.visualRect(combo.model().index(i, 0)) for i in range(combo.count())]
    for first, second in itertools.pairwise(rects):
        assert first.bottom() < second.top(), [(r.y(), r.height()) for r in rects]
    assert view.viewport().rect().contains(rects[-1])
    combo.hidePopup()

    # Scrollable combo with many items: non-overlapping rows and scrolling reaches the last item.
    long_combo = QComboBox()
    install_combo_dropdown_style(long_combo)
    long_combo.addItems([f"Item {i:02d}" for i in range(40)])
    qtbot.addWidget(long_combo)
    long_combo.show()
    qtbot.waitExposed(long_combo)
    long_combo.showPopup()
    QApplication.processEvents()
    lview = long_combo.view()
    assert lview is not None
    lrects = [lview.visualRect(long_combo.model().index(i, 0)) for i in range(8)]
    for first, second in itertools.pairwise(lrects):
        assert first.bottom() < second.top(), [(r.y(), r.height()) for r in lrects]
    vbar = lview.verticalScrollBar()
    assert vbar.maximum() > 0
    vbar.setValue(vbar.maximum())
    QApplication.processEvents()
    last_rect = lview.visualRect(long_combo.model().index(39, 0))
    assert lview.viewport().rect().contains(last_rect)
    long_combo.hidePopup()


@pytest.mark.gui
@pytest.mark.parametrize("setting", [Theme.LIGHT, Theme.DARK])
def test_player_popups_paint_frosted_glass_surface_and_transparent_corners(
    qtbot: Any, qapp: QApplication, window: MainWindow, setting: Theme
) -> None:
    """VolumePopup and SeekPreview render rounded glass backgrounds (not fully transparent)."""
    apply_theme(qapp, setting)
    bar = window.player_bar

    vp = bar.volume_popup
    vp.show()
    QApplication.processEvents()
    vimg = vp.grab().toImage()
    assert vimg.pixelColor(0, 0).alpha() == 0
    assert vimg.pixelColor(vp.width() // 2, 0).alpha() >= 200, setting
    assert vimg.pixelColor(vp.width() // 2, vp.height() // 2).alpha() >= 200, setting
    vp.hide()

    sp = bar.seek.preview
    sp.time.setText("01:00")
    sp.frame.hide()
    sp.adjustSize()
    sp.show()
    QApplication.processEvents()
    simg = sp.grab().toImage()
    assert simg.pixelColor(0, 0).alpha() == 0
    assert simg.pixelColor(sp.width() // 2, 0).alpha() >= 200, setting
    assert simg.pixelColor(4, sp.height() // 2).alpha() >= 200, setting
    sp.hide()


@pytest.mark.gui
def test_narrow_volume_popup_interaction_and_seek_preview_modes(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    """Narrow-mode VolumePopup mounts the slider without clipping, emits SetVolume, and switches
    themes cleanly while open; SeekPreview renders both time-only and enabled thumbnail modes."""
    apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            devices=DeviceState((DeviceSummary("d1", "TV", "Chromecast"),), "d1"),
            queue=QueueState((QueueEntry("i1", "Movie", 120.0),), "i1"),
            state=PlayerState.PLAYING,
            progress=Progress(10.0, 120.0),
            volume=VolumeState(0.5, False),
        ),
    )
    bar = window.player_bar
    qtbot.waitUntil(bar.volume.isEnabled)
    cmds: list[Any] = []
    bar.commandRequested.connect(cmds.append)

    try:
        bar.set_narrow(True)
        QApplication.processEvents()
        qtbot.mouseClick(bar.volume_button, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        vp = bar.volume_popup
        assert vp.isVisible()
        assert bar.volume.parentWidget() is vp
        assert vp.rect().contains(bar.volume.geometry())

        # Live Light <-> Dark switch while VolumePopup is open preserves chrome & corners.
        for setting, expected_top, expected_rim in (
            (Theme.LIGHT, "#ffffff", "#b4c9dd"),
            (Theme.DARK, "#8da9be", "#4d6580"),
        ):
            apply_theme(qapp, setting, UiStyle.GLASS)
            QApplication.processEvents()
            vimg = vp.grab().toImage()
            vw, vh = vimg.width(), vimg.height()
            for pt in ((0, 0), (vw - 1, 0), (0, vh - 1), (vw - 1, vh - 1)):
                assert vimg.pixelColor(*pt).alpha() == 0, (setting, pt)
            assert vimg.pixelColor(vw // 2, 0).name() == expected_top
            assert vimg.pixelColor(vw // 2, vh - 1).name() == expected_rim
            assert 200 <= vimg.pixelColor(4, vh // 2).alpha() < 255

        bar.volume.setValue(80)
        bar.volume.sliderReleased.emit()
        QApplication.processEvents()
        assert SetVolume(0.8) in cmds
        vp.hide()
    finally:
        bar.set_narrow(False)
        QApplication.processEvents()
    assert bar.volume.parentWidget() is not bar.volume_popup

    # SeekPreview in time-only (short + long) and thumbnail modes with seek enabled.
    bar.seek.setEnabled(True)
    sp = bar.seek.preview
    thumb = QPixmap(CONTROL["preview-w"], CONTROL["preview-h"])
    thumb.fill(QColor("#224466"))
    try:
        for sec, frame in ((5.0, None), (45296.0, None), (90.0, thumb)):
            sp.show_at(bar.seek, 40, sec, frame)
            QApplication.processEvents()
            assert sp.rect().contains(sp.time.geometry())
            if frame is not None:
                assert sp.rect().contains(sp.frame.geometry())
                assert sp.frame.geometry().bottom() < sp.time.geometry().top()
            for setting, expected_top, expected_rim in (
                (Theme.LIGHT, "#ffffff", "#b4c9dd"),
                (Theme.DARK, "#8da9be", "#4d6580"),
            ):
                apply_theme(qapp, setting, UiStyle.GLASS)
                QApplication.processEvents()
                simg = sp.grab().toImage()
                sw, sh = simg.width(), simg.height()
                for pt in ((0, 0), (sw - 1, 0), (0, sh - 1), (sw - 1, sh - 1)):
                    assert simg.pixelColor(*pt).alpha() == 0, (setting, pt)
                assert simg.pixelColor(sw // 2, 0).name() == expected_top
                assert simg.pixelColor(sw // 2, sh - 1).name() == expected_rim
                assert 200 <= simg.pixelColor(2, sh // 2).alpha() < 255
                if frame is not None:
                    assert simg.pixelColor(sw // 2, 20).name() == "#224466"
    finally:
        sp.hide()


@pytest.mark.gui
def test_menu_unavailable_hint_live_toggle_while_open_and_keyboard_skip(
    qtbot: Any, qapp: QApplication
) -> None:
    """Toggling power_unavailable while the menu is open leaves no ghost widget, theme switch
    keeps _MenuHintIcon vivid warn amber & vertically centered, and Up/Down skips disabled rows."""
    apply_theme(qapp, Theme.LIGHT)
    menu = StyledMenu()
    qtbot.addWidget(menu)
    first = menu.addAction("Add files...")
    first.setShortcut("Ctrl+O")
    set_action_icon(first, "file-plus")
    menu.addSeparator()
    heading = make_menu_heading(menu, "Computer")
    menu.addAction(heading)
    hint = make_menu_unavailable_hint(menu)
    hint.setVisible(False)
    menu.addAction(hint)
    after = menu.addAction("Shut down after current file")
    after.setCheckable(True)
    set_action_icon(after, "timer", checkable=True)
    now = menu.addAction("Shut down computer now...")
    set_action_icon(now, "power", "danger")
    quit_act = menu.addAction("Quit")
    quit_act.setShortcut("Ctrl+Q")
    set_action_icon(quit_act, "log-out")

    menu.show()
    QApplication.processEvents()

    hint.setVisible(True)
    after.setEnabled(False)
    now.setEnabled(False)
    QApplication.processEvents()
    outer = hint.defaultWidget()
    assert outer is not None and outer.isVisible()
    box = next(f for f in outer.findChildren(QFrame) if f.property("menuHintBox") is True)
    icon_w = box.layout().itemAt(0).widget()
    assert icon_w is not None

    for setting, scheme in ((Theme.LIGHT, "light"), (Theme.DARK, "dark")):
        apply_theme(qapp, setting)
        QApplication.processEvents()
        assert abs(icon_w.geometry().center().y() - box.rect().center().y()) <= 1
        img = icon_w.grab().toImage()
        expected = color(scheme, "warn")
        vivid = sum(
            1
            for x in range(img.width())
            for y in range(img.height())
            if img.pixelColor(x, y).saturation() > 100
            and abs(img.pixelColor(x, y).red() - expected.red()) <= 35
            and abs(img.pixelColor(x, y).green() - expected.green()) <= 35
            and abs(img.pixelColor(x, y).blue() - expected.blue()) <= 35
        )
        assert vivid >= 15

    # Keyboard Up/Down skips heading, hint, and disabled shutdown actions.
    qtbot.keyClick(menu, Qt.Key.Key_Down)
    assert menu.activeAction() is first
    qtbot.keyClick(menu, Qt.Key.Key_Down)
    assert menu.activeAction() is quit_act
    qtbot.keyClick(menu, Qt.Key.Key_Up)
    assert menu.activeAction() is first

    # Hiding the hint while the menu is open must hide defaultWidget() too (no ghost pixels).
    hint.setVisible(False)
    QApplication.processEvents()
    assert not outer.isVisible()
    menu.hide()


@pytest.mark.gui
@pytest.mark.parametrize("setting", [Theme.LIGHT, Theme.DARK])
def test_all_menus_render_transparent_rounded_corners_and_glass_fill(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow, setting: Theme
) -> None:
    apply_theme(qapp, setting)
    entry = QueueEntry("i1", "Movie", 120.0)
    info = PlaylistInfo("p1", "Movies", (entry,))
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            devices=DeviceState((DeviceSummary("d1", "TV", "Chromecast"),), "d1"),
            playlists=PlaylistsState((info,), "p1"),
            queue=QueueState((entry,), "i1"),
            power=PowerState(can_shutdown=False),
        ),
    )
    menus = (
        window.overflow_menu,
        window.file_menu,
        window.add_menu,
        window.track_menus.subtitles,
        window.track_menus.audio,
        window.device_menu,
        window.playlist_view.sort_menu,
        window.playlist_view.remove_menu,
        window.playlist_view.fill_switcher_menu(),
        window.playlist_view.row_menu(),
        window.queue_view.row_menu(),
    )
    for menu in menus:
        menu.show()
        QApplication.processEvents()
        img = menu.grab().toImage()
        w, h = img.width(), img.height()
        for pt in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            assert img.pixelColor(*pt).alpha() == 0, (menu, setting, pt)
        assert img.pixelColor(w - 3, h // 2).alpha() >= 200, (menu, setting)
        menu.hide()


@pytest.mark.gui
def test_responsive_layouts_now_playing_zorder_qr_and_long_playlist_scroll(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    entries = tuple(
        QueueEntry(f"i{k}", f"Episode {k:03d}.mkv", 2400.0, resume_position=60.0 if k == 0 else 0.0)
        for k in range(200)
    )
    info = PlaylistInfo("p1", "Season 1", entries, remembered_item_id="i0", stopped_at=60.0)
    window.settings_view.web_access = lambda: ("http://192.0.2.10:8765/", "482195")
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            devices=DeviceState((DeviceSummary("d1", "TV", "Chromecast"),), "d1"),
            playlists=PlaylistsState((info,), "p1"),
            queue=QueueState(entries[:10], "i0"),
            state=PlayerState.PLAYING,
            progress=Progress(60.0, 2400.0),
            volume=VolumeState(0.5, False),
            settings=Settings(web_interface_enabled=True, theme=Theme.DARK),
        ),
    )

    # Responsive breakpoints: 800x560, 1100x700, 1200x900, 1400x800 in Light & Dark.
    for setting in (Theme.LIGHT, Theme.DARK):
        apply_theme(qapp, setting, UiStyle.GLASS)
        for w, h in ((800, 560), (1100, 700), (1200, 900), (1400, 800)):
            window.resize(w, h)
            qtbot.wait(15)
            expected_sb = CONTROL["rail"] if w < 1000 else CONTROL["sidebar"]
            assert window.sidebar.width() == expected_sb
            assert window.player_bar.height() == CONTROL["player-bar"]
            sb_bot = window.sidebar.mapTo(window.backdrop, QPoint(0, window.sidebar.height())).y()
            pb_top = window.player_bar.mapTo(window.backdrop, QPoint(0, 0)).y()
            assert sb_bot < pb_top

    # Settings > Network QR stays dark-on-white with quiet zone in Dark mode.
    apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
    window.sidebar.select(View.SETTINGS)
    window.settings_view.tabs.setCurrentIndex(2)
    window.settings_view.refresh_web()
    QApplication.processEvents()
    qr_img = window.settings_view.access.qr.pixmap().toImage()
    wq, hq = qr_img.width(), qr_img.height()
    assert wq > 0 and hq > 0
    for pt in ((0, 0), (wq - 1, 0), (0, hq - 1), (wq - 1, hq - 1)):
        assert qr_img.pixelColor(*pt).name() == "#ffffff"
    assert "#000000" in {
        qr_img.pixelColor(x, y).name() for x in range(0, wq, 2) for y in range(0, hq, 2)
    }

    # NowPlayingPanel Overlay/Beside/Below z-order and narrow fallback leave no leaked shadow.
    window.resize(1100, 700)
    window.sidebar.select(View.PLAYLIST)
    qtbot.wait(15)
    window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
    window.toggle_overlay()
    QApplication.processEvents()
    children = window.content.children()
    assert children.index(window.splitter) < children.index(window.panel_shadow)
    assert children.index(window.panel_shadow) < children.index(window.panel)

    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    QApplication.processEvents()
    assert not window.panel_shadow.isVisible()
    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    QApplication.processEvents()
    assert not window.panel_shadow.isVisible()
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.resize(850, 600)
    qtbot.waitUntil(lambda: window.effective_layout is NowPlayingLayout.OVERLAY)
    window.toggle_overlay()
    assert window.panel_shadow.isVisible()
    window.resize(1100, 700)
    qtbot.waitUntil(lambda: window.effective_layout is NowPlayingLayout.BESIDE)
    assert not window.panel_shadow.isVisible()

    # Long-playlist scroll reuses the cached mesh (zero rebuilds) and reduce_effects keeps mesh.
    window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
    QApplication.processEvents()
    window.grab()
    before = window.backdrop.mesh_cache.rebuilds
    vbar = window.playlist_view.list.verticalScrollBar()
    assert vbar.maximum() > 0
    for step in range(0, vbar.maximum() + 1, max(1, vbar.maximum() // 10)):
        vbar.setValue(step)
        QApplication.processEvents()
        window.playlist_view.list.viewport().grab()
    assert window.backdrop.mesh_cache.rebuilds == before

    try:
        window.set_reduce_effects(True, save=False)
        QApplication.processEvents()
        mesh_img = window.backdrop.grab().toImage()
        assert mesh_img.pixelColor(4, 4) != mesh_img.pixelColor(window.backdrop.width() - 4, 48)
    finally:
        window.set_reduce_effects(False, save=False)


@pytest.mark.gui
def test_wcag_contrast_over_mesh_regions(qapp: QApplication) -> None:
    """Primary text and accent-text meet WCAG AA (>= 4.5:1) over their actual mesh regions in
    both themes, and menuHintBox meets AA for text and >= 3:1 for its warn icon."""

    def composite(fg: QColor, bg: QColor) -> str:
        a = fg.alpha() / 255.0
        r = round(fg.red() * a + bg.red() * (1 - a))
        g = round(fg.green() * a + bg.green() * (1 - a))
        b = round(fg.blue() * a + bg.blue() * (1 - a))
        return f"#{r:02x}{g:02x}{b:02x}"

    def lum(c: QColor) -> float:
        ch = [v / 255.0 for v in (c.red(), c.green(), c.blue())]
        lin = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in ch]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    w, h = 1100, 700
    regions: tuple[tuple[str, tuple[int, int, int, int]], ...] = (
        ("sidebar-top", (0, 0, 208, 100)),
        ("sidebar-bottom", (0, 100, 208, 560)),
        ("card", (232, 80, 1076, 580)),
        ("row", (232, 120, 1076, 580)),
        ("player-top", (16, 592, 1084, 610)),
        ("player-bottom", (16, 610, 1084, 684)),
        ("now-playing", (232, 120, 1076, 580)),
        ("settings-group", (232, 150, 1076, 580)),
        ("settings-tab", (232, 80, 700, 150)),
        ("overlay-top", (0, 0, w, h)),
        ("overlay-bottom", (0, 0, w, h)),
    )
    for scheme in ("light", "dark"):
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        p = QPainter(img)
        paint_mesh(p, QRectF(0, 0, w, h), scheme)
        p.end()
        for role, (x0, y0, x1, y1) in regions:
            px = [img.pixelColor(x, y) for x in range(x0, x1, 8) for y in range(y0, y1, 8)]
            extremes = (max(px, key=lum), min(px, key=lum))
            sc = glass_color(scheme, role)
            assert (
                min(contrast(SCHEMES[scheme]["text"], composite(sc, bg)) for bg in extremes) >= 4.5
            )
            assert (
                min(contrast(SCHEMES[scheme]["accent-text"], composite(sc, bg)) for bg in extremes)
                >= 4.5
            )
        all_px = [img.pixelColor(x, y) for x in range(0, w, 12) for y in range(0, h, 12)]
        ov_hi = QColor(composite(glass_color(scheme, "overlay-top"), max(all_px, key=lum)))
        ov_lo = QColor(composite(glass_color(scheme, "overlay-bottom"), min(all_px, key=lum)))
        hint = glass_color(scheme, "menu-hint-bg")
        assert (
            min(contrast(SCHEMES[scheme]["text"], composite(hint, bg)) for bg in (ov_hi, ov_lo))
            >= 4.5
        )
        assert (
            min(contrast(SCHEMES[scheme]["warn"], composite(hint, bg)) for bg in (ov_hi, ov_lo))
            >= 3.0
        )


def test_row_hover_glass_tokens_and_rgba_values() -> None:
    assert GLASS_LIGHT["row-hover"] == ("#cbe0f3", 0.90)
    assert GLASS_LIGHT["row-hover-border"] == ("#4d79a3", 0.70)
    assert GLASS_DARK["row-hover"] == ("#2c4775", 0.92)
    assert GLASS_DARK["row-hover-border"] == ("#b8dcfb", 0.72)
    assert glass_css("light", "row-hover") == "rgba(203, 224, 243, 230)"
    assert glass_css("light", "row-hover-border") == "rgba(77, 121, 163, 178)"
    assert glass_css("dark", "row-hover") == "rgba(44, 71, 117, 235)"
    assert glass_css("dark", "row-hover-border") == "rgba(184, 220, 251, 184)"


@pytest.mark.gui
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_row_hover_wcag_contrast_over_mesh_extremes(qapp: QApplication, scheme: Scheme) -> None:
    """Text and secondary text meet WCAG AA (>= 4.5:1) and status/focus cues meet >= 3:1 over
    ``row-hover`` composited across the full 4-layer mesh including all 4 radial peaks."""

    def composite(fg: QColor, bg: QColor) -> str:
        a = fg.alpha() / 255.0
        r = round(fg.red() * a + bg.red() * (1 - a))
        g = round(fg.green() * a + bg.green() * (1 - a))
        b = round(fg.blue() * a + bg.blue() * (1 - a))
        return f"#{r:02x}{g:02x}{b:02x}"

    def lum(c: QColor) -> float:
        ch = [v / 255.0 for v in (c.red(), c.green(), c.blue())]
        lin = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in ch]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    w, h = 1100, 700
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    painter = QPainter(img)
    paint_mesh(painter, QRectF(0, 0, w, h), scheme)
    painter.end()

    samples = [img.pixelColor(x, y) for x in range(0, w, 8) for y in range(0, h, 8)]
    for cx, cy, _hex, _alpha in MESH_LAYERS[scheme]:
        px = min(w - 1, max(0, round(cx * (w - 1))))
        py = min(h - 1, max(0, round(cy * (h - 1))))
        samples.append(img.pixelColor(px, py))
    extremes = (max(samples, key=lum), min(samples, key=lum))

    hover_fill = glass_color(scheme, "row-hover")
    backgrounds = [composite(hover_fill, bg) for bg in extremes]
    for role in ("text", "text-secondary"):
        assert min(contrast(SCHEMES[scheme][role], bg) for bg in backgrounds) >= 4.5, (scheme, role)
    for role in ("ok", "danger", "focus"):
        assert min(contrast(SCHEMES[scheme][role], bg) for bg in backgrounds) >= 3.0, (scheme, role)


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_row_delegate_hover_states_and_queue_view_sharing(
    qtbot: Any, qapp: QApplication, setting: Theme, scheme: Scheme
) -> None:
    apply_theme(qapp, setting, UiStyle.GLASS)
    model = PlaylistModel()
    model.set_rows(
        "p1",
        (
            QueueEntry("i0", "Alpha", 120.0),
            QueueEntry("i1", "Beta", 240.0),
        ),
    )
    model.set_play("i1", PlayerState.PLAYING, None)
    delegate = RowDelegate()
    row_rect = QRect(0, 0, 520, CONTROL["row"] + 4)
    rects = row_rects(row_rect)
    fill_pt = (rects.title.right() - 20, rects.body.center().y())
    border_pt = (rects.body.center().x(), rects.body.top())
    focus_pt = (rects.body.center().x(), rects.body.top() + 1)

    def render(
        target_delegate: RowDelegate,
        target_model: PlaylistModel,
        row: int,
        flags: QStyle.StateFlag = QStyle.StateFlag.State_None,
    ) -> QImage:
        img = QImage(row_rect.size(), QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        opt = QStyleOptionViewItem()
        opt.rect = row_rect
        opt.font = qapp.font()
        opt.state = flags
        painter = QPainter(img)
        target_delegate.paint(painter, opt, target_model.index(row, 0))
        painter.end()
        return img

    def assert_rgba_close(actual: QColor, expected: QColor) -> None:
        assert abs(actual.red() - expected.red()) <= 2
        assert abs(actual.green() - expected.green()) <= 2
        assert abs(actual.blue() - expected.blue()) <= 2
        assert abs(actual.alpha() - expected.alpha()) <= 2

    try:
        set_reduce_effects(False)
        resting = render(delegate, model, 0)
        hovered = render(delegate, model, 0, QStyle.StateFlag.State_MouseOver)
        selected = render(delegate, model, 0, QStyle.StateFlag.State_Selected)
        hovered_selected = render(
            delegate,
            model,
            0,
            QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver,
        )
        current = render(delegate, model, 1)
        hovered_current = render(delegate, model, 1, QStyle.StateFlag.State_MouseOver)
        hovered_focused = render(
            delegate,
            model,
            0,
            QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus,
        )

        # Resting vs hovered: hover paints row-hover fill and a distinct row-hover-border rim.
        hover_fill = hovered.pixelColor(*fill_pt)
        rest_fill = resting.pixelColor(*fill_pt)
        assert_rgba_close(hover_fill, glass_color(scheme, "row-hover"))
        assert hover_fill != rest_fill

        hover_border = hovered.pixelColor(*border_pt)
        rest_border = resting.pixelColor(*border_pt)
        assert hover_border != hover_fill
        assert hover_border != rest_border
        if scheme == "light":
            assert hover_border.red() < hover_fill.red() - 40
            assert hover_border.red() < rest_border.red() - 60
        else:
            assert hover_border.red() > hover_fill.red() + 40
            assert hover_border.blue() > hover_fill.blue() + 40
            assert hover_border.alpha() > rest_border.alpha() + 50

        # Hovered + selected and hovered + current keep their teal styling unchanged.
        assert hovered_selected == selected
        assert_rgba_close(hovered_selected.pixelColor(*fill_pt), color(scheme, "accent-tint"))
        assert hovered_selected.pixelColor(*fill_pt) != hover_fill

        assert hovered_current == current
        assert hovered_current.pixelColor(*fill_pt) != hover_fill

        # Hovered + focused keeps row-hover fill and paints the 1 px accent-border focus line.
        assert_rgba_close(hovered_focused.pixelColor(*fill_pt), glass_color(scheme, "row-hover"))
        assert_rgba_close(hovered_focused.pixelColor(*border_pt), color(scheme, "accent-border"))
        assert_rgba_close(hovered_focused.pixelColor(*focus_pt), glass_color(scheme, "row-hover"))

        # Reduce effects keeps row-hover fill and row-hover-border active.
        set_reduce_effects(True)
        hovered_reduced = render(delegate, model, 0, QStyle.StateFlag.State_MouseOver)
        assert hovered_reduced.pixelColor(*fill_pt) == hover_fill
        assert hovered_reduced.pixelColor(*border_pt) == hover_border

        # QueueView.list shares RowDelegate and inherits the identical hover paint.
        set_reduce_effects(False)
        qv = QueueView()
        qtbot.addWidget(qv)
        assert isinstance(qv.list.itemDelegate(), RowDelegate)
        assert qv.list.itemDelegate() is qv.list.row_delegate
        qv.model.set_rows("p1", (QueueEntry("q0", "Queued item", 90.0),))
        q_hovered = render(qv.list.row_delegate, qv.model, 0, QStyle.StateFlag.State_MouseOver)
        assert_rgba_close(q_hovered.pixelColor(*fill_pt), glass_color(scheme, "row-hover"))
        assert q_hovered.pixelColor(*border_pt) == hover_border
    finally:
        set_reduce_effects(False)


@pytest.mark.gui
def test_row_hover_live_pointer_playlist_queue_themes_and_zero_rebuilds(
    qtbot: Any, qapp: QApplication, core: Core, bridge: Any, window: MainWindow
) -> None:
    """Real pointer hover over live PlaylistView and QueueView over GlassBackdrop updates fill and
    border cleanly without QSS corner bleed or mesh rebuilds, survives Reduce effects and live
    Light <-> Dark switches, clears on leave, and keeps row play clicks working."""

    def composite(fg: QColor, bg: QColor) -> QColor:
        a = fg.alpha() / 255.0
        return QColor(
            round(fg.red() * a + bg.red() * (1 - a)),
            round(fg.green() * a + bg.green() * (1 - a)),
            round(fg.blue() * a + bg.blue() * (1 - a)),
        )

    def assert_rgb_close(actual: QColor, expected: QColor, tol: int = 3) -> None:
        assert abs(actual.red() - expected.red()) <= tol, (actual.getRgb(), expected.getRgb())
        assert abs(actual.green() - expected.green()) <= tol, (actual.getRgb(), expected.getRgb())
        assert abs(actual.blue() - expected.blue()) <= tol, (actual.getRgb(), expected.getRgb())

    entries = (
        QueueEntry("i0", "Resting Episode.mkv", 1800.0),
        QueueEntry("i1", "Hovered Episode.mkv", 2400.0),
        QueueEntry("i2", "Selected Episode.mkv", 2100.0),
        QueueEntry("i3", "Current Playing.mkv", 3600.0, resume_position=900.0),
        QueueEntry("i4", "Watched Episode.mkv", 1200.0, watched=True),
        QueueEntry("i5", "Missing Episode.mkv", 1500.0, missing=True),
    )
    info = PlaylistInfo("p1", "Season 1", entries)
    apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
    window.resize(1100, 700)
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            devices=DeviceState((DeviceSummary("d1", "Living Room", "Chromecast"),), "d1"),
            playlists=PlaylistsState((info,), "p1"),
            queue=QueueState(entries, "i3"),
            state=PlayerState.PLAYING,
            progress=Progress(900.0, 3600.0),
            volume=VolumeState(0.5, False),
            settings=Settings(theme=Theme.LIGHT, ui_style=UiStyle.GLASS),
        ),
    )
    qtbot.waitUntil(lambda: window.playlist_view.model.rowCount() == len(entries))

    def row_points(target_list: Any, row: int) -> tuple[QPoint, QPoint, QPoint, QPoint]:
        vp = target_list.viewport()
        vr = target_list.visualRect(target_list.model().index(row, 0))
        rr = row_rects(vr)
        fill_win = vp.mapTo(window, QPoint(rr.title.right() - 20, rr.body.center().y()))
        border_win = vp.mapTo(window, QPoint(rr.body.center().x(), rr.body.top()))
        corner_win = vp.mapTo(window, QPoint(vr.left() + 1, vr.top() + 1))
        return vr.center(), fill_win, border_win, corner_win

    def mesh_pixel(pt_win: QPoint, scheme: Scheme) -> QColor:
        pt_bd = window.backdrop.mapFrom(window, pt_win)
        pm = window.backdrop.mesh_cache.pixmap(window.backdrop.size(), scheme)
        return pm.toImage().pixelColor(pt_bd)

    try:
        for view_enum, view, target_list in (
            (View.PLAYLIST, window.playlist_view, window.playlist_view.list),
            (View.QUEUE, window.queue_view, window.queue_view.list),
        ):
            apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
            window.sidebar.select(view_enum)
            QTest.mouseMove(window.sidebar, QPoint(20, 20))
            QApplication.processEvents()

            vp = target_list.viewport()
            c1, fill1, border1, corner1 = row_points(target_list, 1)
            c4, fill4, border4, _ = row_points(target_list, 4)

            rest_img = window.grab().toImage()
            rest_fill1 = rest_img.pixelColor(fill1)
            rest_border1 = rest_img.pixelColor(border1)
            rest_corner1 = rest_img.pixelColor(corner1)

            # Hover row 1: fill + border update to composited row-hover / row-hover-border,
            # outer corner has zero opaque QSS bleed, and mesh cache does 0 rebuilds.
            rebuilds_before = window.backdrop.mesh_cache.rebuilds
            QTest.mouseMove(vp, c1)
            QApplication.processEvents()
            hov_img = window.grab().toImage()
            assert window.backdrop.mesh_cache.rebuilds == rebuilds_before

            bg1_light = mesh_pixel(fill1, "light")
            exp_fill_light = composite(glass_color("light", "row-hover"), bg1_light)
            assert_rgb_close(hov_img.pixelColor(fill1), exp_fill_light)
            assert hov_img.pixelColor(fill1) != rest_fill1
            assert hov_img.pixelColor(border1) != rest_border1
            assert hov_img.pixelColor(border1).red() < rest_border1.red() - 60
            assert hov_img.pixelColor(corner1) == rest_corner1

            # Reduce effects toggled ON/OFF while hovered keeps hover fill and border active.
            window.set_reduce_effects(True, save=False)
            QApplication.processEvents()
            red_img = window.grab().toImage()
            assert red_img.pixelColor(fill1) == hov_img.pixelColor(fill1)
            assert red_img.pixelColor(border1) == hov_img.pixelColor(border1)
            window.set_reduce_effects(False, save=False)
            QApplication.processEvents()

            # Live LIGHT -> DARK -> LIGHT switch while hovered updates immediately.
            apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
            QApplication.processEvents()
            dark_hov = window.grab().toImage()
            bg1_dark = mesh_pixel(fill1, "dark")
            exp_fill_dark = composite(glass_color("dark", "row-hover"), bg1_dark)
            assert_rgb_close(dark_hov.pixelColor(fill1), exp_fill_dark)
            assert dark_hov.pixelColor(border1).blue() > dark_hov.pixelColor(fill1).blue() + 40

            apply_theme(qapp, Theme.LIGHT, UiStyle.GLASS)
            QApplication.processEvents()
            back_light = window.grab().toImage()
            assert_rgb_close(back_light.pixelColor(fill1), exp_fill_light)

            # Moving pointer to another row clears row 1 and highlights row 4 with 0 rebuilds.
            rebuilds_move = window.backdrop.mesh_cache.rebuilds
            QTest.mouseMove(vp, c4)
            QApplication.processEvents()
            move_img = window.grab().toImage()
            assert window.backdrop.mesh_cache.rebuilds == rebuilds_move
            assert move_img.pixelColor(fill1) == rest_fill1
            assert move_img.pixelColor(border1) == rest_border1
            assert_rgb_close(
                move_img.pixelColor(fill4),
                composite(glass_color("light", "row-hover"), mesh_pixel(fill4, "light")),
            )
            assert move_img.pixelColor(border4).red() < move_img.pixelColor(fill4).red() - 40

            # Moving into empty viewport space below rows clears hover cleanly.
            last_vr = target_list.visualRect(target_list.model().index(len(entries) - 1, 0))
            empty_pt = QPoint(last_vr.center().x(), min(vp.height() - 5, last_vr.bottom() + 24))
            assert not target_list.indexAt(empty_pt).isValid()
            QTest.mouseMove(vp, empty_pt)
            QApplication.processEvents()
            cleared_img = window.grab().toImage()
            assert cleared_img.pixelColor(fill4) == rest_img.pixelColor(fill4)
            assert cleared_img.pixelColor(border4) == rest_img.pixelColor(border4)

            # Moving out to sidebar also clears hover cleanly.
            QTest.mouseMove(vp, c1)
            QApplication.processEvents()
            QTest.mouseMove(window.sidebar, QPoint(20, 20))
            QApplication.processEvents()
            left_img = window.grab().toImage()
            assert left_img.pixelColor(fill1) == rest_fill1
            assert left_img.pixelColor(border1) == rest_border1

            # Clicking the play chip on a hovered row still emits PlayItem.
            cmds: list[Any] = []
            view.commandRequested.connect(cmds.append)
            try:
                vr1 = target_list.visualRect(target_list.model().index(1, 0))
                play_center = row_rects(vr1).play.center()
                QTest.mouseMove(vp, play_center)
                QApplication.processEvents()
                QTest.mouseClick(
                    vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, play_center
                )
                QApplication.processEvents()
                assert PlayItem("i1") in cmds
            finally:
                view.commandRequested.disconnect(cmds.append)

        # QueueView in shuffled mode (grip hidden, drag off) still hovers cleanly.
        shuffled_info = PlaylistInfo("p1", "Season 1", entries, shuffle=True)
        push(
            qtbot,
            core,
            bridge,
            Snapshot(
                devices=DeviceState((DeviceSummary("d1", "Living Room", "Chromecast"),), "d1"),
                playlists=PlaylistsState((shuffled_info,), "p1"),
                queue=QueueState(entries, "i3"),
                state=PlayerState.PLAYING,
                progress=Progress(900.0, 3600.0),
                volume=VolumeState(0.5, False),
                settings=Settings(theme=Theme.DARK, ui_style=UiStyle.GLASS),
            ),
        )
        apply_theme(qapp, Theme.DARK, UiStyle.GLASS)
        window.sidebar.select(View.QUEUE)
        window.queue_view.list.clearSelection()
        window.queue_view.list.clearFocus()
        QTest.mouseMove(window.sidebar, QPoint(20, 20))
        QApplication.processEvents()
        assert not window.queue_view.list.row_delegate.show_grip
        c1, fill1, border1, _ = row_points(window.queue_view.list, 1)
        q_rest = window.grab().toImage()
        QTest.mouseMove(window.queue_view.list.viewport(), c1)
        QApplication.processEvents()
        q_hov = window.grab().toImage()
        assert q_hov.pixelColor(fill1) != q_rest.pixelColor(fill1)
        assert q_hov.pixelColor(border1) != q_rest.pixelColor(border1)
    finally:
        QTest.mouseMove(window.sidebar, QPoint(20, 20))
        window.set_reduce_effects(False, save=False)
        apply_theme(qapp, Theme.LIGHT, UiStyle.DEFAULT)


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_row_hover_state_combinations_select_mode_and_densities(
    qtbot: Any,
    qapp: QApplication,
    core: Core,
    bridge: Any,
    window: MainWindow,
    setting: Theme,
    scheme: Scheme,
) -> None:
    """Verify Select mode, current Playing/Paused/Loading states, watched/missing/error rows,
    all 3 densities, and narrow 800x560 layout under live pointer hover."""
    apply_theme(qapp, setting, UiStyle.GLASS)
    entries = (
        QueueEntry("i0", "Normal Row.mkv", 1800.0),
        QueueEntry("i1", "Selected Row.mkv", 2100.0),
        QueueEntry("i2", "Current Row.mkv", 3600.0, resume_position=900.0),
        QueueEntry("i3", "Watched Row.mkv", 1200.0, watched=True),
        QueueEntry("i4", "Missing Row.mkv", 1500.0, missing=True),
        QueueEntry("i5", "Error Row.mkv", 1400.0),
    )
    info = PlaylistInfo("p1", "Season 1", entries)

    def push_state(player_state: PlayerState) -> None:
        push(
            qtbot,
            core,
            bridge,
            Snapshot(
                devices=DeviceState((DeviceSummary("d1", "TV", "Chromecast"),), "d1"),
                playlists=PlaylistsState((info,), "p1"),
                queue=QueueState(entries, "i2"),
                state=player_state,
                progress=Progress(900.0, 3600.0),
                volume=VolumeState(0.5, False),
                settings=Settings(theme=setting, ui_style=UiStyle.GLASS),
            ),
        )
        qtbot.waitUntil(lambda: window.playlist_view.model.rowCount() == len(entries))

    def sample_row(target_list: Any, row: int) -> tuple[QPoint, QPoint, QPoint]:
        vp = target_list.viewport()
        vr = target_list.visualRect(target_list.model().index(row, 0))
        rr = row_rects(vr)
        return (
            vr.center(),
            vp.mapTo(window, QPoint(rr.title.right() - 20, rr.body.center().y())),
            vp.mapTo(window, QPoint(rr.body.center().x(), rr.body.top())),
        )

    try:
        window.resize(1100, 700)
        window.sidebar.select(View.PLAYLIST)
        push_state(PlayerState.PLAYING)
        window.playlist_view.show_error("PLAY_FAILED", "i5")

        plist = window.playlist_view.list
        vp = plist.viewport()
        plist.selectionModel().select(
            plist.model().index(1, 0),
            plist.selectionModel().SelectionFlag.ClearAndSelect,
        )

        # Select mode: unselected row hovers with row-hover; selected row keeps accent-tint.
        window.playlist_view.select_button.click()
        assert plist.row_delegate.select_mode
        QTest.mouseMove(window.sidebar, QPoint(20, 20))
        QApplication.processEvents()
        c0, f0, b0 = sample_row(plist, 0)
        c1, f1, b1 = sample_row(plist, 1)
        rest_sel = window.grab().toImage()

        QTest.mouseMove(vp, c0)
        QApplication.processEvents()
        hov0 = window.grab().toImage()
        assert hov0.pixelColor(f0) != rest_sel.pixelColor(f0)
        assert hov0.pixelColor(b0) != rest_sel.pixelColor(b0)

        QTest.mouseMove(vp, c1)
        QApplication.processEvents()
        hov1 = window.grab().toImage()
        assert hov1.pixelColor(f1) == rest_sel.pixelColor(f1)
        assert hov1.pixelColor(b1) == rest_sel.pixelColor(b1)
        window.playlist_view.select_button.click()
        assert not plist.row_delegate.select_mode

        # Current row keeps its teal gradient/border on hover across PLAYING, PAUSED, LOADING.
        for pstate in (PlayerState.PLAYING, PlayerState.PAUSED, PlayerState.LOADING):
            push_state(pstate)
            for reduced in (False, True):
                window.set_reduce_effects(reduced, save=False)
                QTest.mouseMove(window.sidebar, QPoint(20, 20))
                QApplication.processEvents()
                c2, f2, b2 = sample_row(plist, 2)
                cur_rest = window.grab().toImage()
                QTest.mouseMove(vp, c2)
                QApplication.processEvents()
                cur_hov = window.grab().toImage()
                assert cur_hov.pixelColor(f2) == cur_rest.pixelColor(f2), (scheme, pstate, reduced)
                assert cur_hov.pixelColor(b2) == cur_rest.pixelColor(b2), (scheme, pstate, reduced)
        window.set_reduce_effects(False, save=False)

        # Watched (3), missing (4), and error (5) rows hover distinctly while keeping status icons.
        for row_idx in (3, 4, 5):
            QTest.mouseMove(window.sidebar, QPoint(20, 20))
            QApplication.processEvents()
            cr, fr, br = sample_row(plist, row_idx)
            r_rest = window.grab().toImage()
            QTest.mouseMove(vp, cr)
            QApplication.processEvents()
            r_hov = window.grab().toImage()
            assert r_hov.pixelColor(fr) != r_rest.pixelColor(fr), (scheme, row_idx)
            assert r_hov.pixelColor(br) != r_rest.pixelColor(br), (scheme, row_idx)
            # Mark rect still contains non-fill icon pixels.
            vr = plist.visualRect(plist.model().index(row_idx, 0))
            mark = row_rects(vr).mark
            mark_win = QRect(vp.mapTo(window, mark.topLeft()), mark.size())
            fill_col = r_hov.pixelColor(fr)
            assert any(
                r_hov.pixelColor(x, y) != fill_col
                for x in range(mark_win.left(), mark_win.right())
                for y in range(mark_win.top(), mark_win.bottom())
            ), (scheme, row_idx)

        # Compact / Standard / Comfortable densities and narrow 800x560 layout on Playlist & Queue.
        for width, height in ((1100, 700), (800, 560)):
            window.resize(width, height)
            for density in (Density.COMPACT, Density.STANDARD, Density.COMFORTABLE):
                window.set_density(density, save=False)
                for view_enum, target_list in (
                    (View.PLAYLIST, window.playlist_view.list),
                    (View.QUEUE, window.queue_view.list),
                ):
                    window.sidebar.select(view_enum)
                    QTest.mouseMove(window.sidebar, QPoint(20, 20))
                    QApplication.processEvents()
                    c0, f0, b0 = sample_row(target_list, 0)
                    d_rest = window.grab().toImage()
                    QTest.mouseMove(target_list.viewport(), c0)
                    QApplication.processEvents()
                    d_hov = window.grab().toImage()
                    assert d_hov.pixelColor(f0) != d_rest.pixelColor(f0), (
                        scheme,
                        width,
                        density,
                        view_enum,
                    )
                    assert d_hov.pixelColor(b0) != d_rest.pixelColor(b0), (
                        scheme,
                        width,
                        density,
                        view_enum,
                    )
    finally:
        if window.playlist_view.list.row_delegate.select_mode:
            window.playlist_view.select_button.click()
        window.set_density(Density.STANDARD, save=False)
        window.set_reduce_effects(False, save=False)
        QTest.mouseMove(window.sidebar, QPoint(20, 20))
        apply_theme(qapp, Theme.LIGHT)


@pytest.mark.gui
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_row_hover_contrast_and_separation_across_window_sizes(
    qapp: QApplication, scheme: Scheme
) -> None:
    """Across 800x560, 1100x700, and 1200x900 (including all 4 radial mesh peaks), row-hover
    keeps WCAG AA text contrast and clear perceptual separation (CIE76 dE) from resting and
    selected rows."""

    def composite(fg: QColor, bg: QColor) -> QColor:
        a = fg.alpha() / 255.0
        return QColor(
            round(fg.red() * a + bg.red() * (1 - a)),
            round(fg.green() * a + bg.green() * (1 - a)),
            round(fg.blue() * a + bg.blue() * (1 - a)),
        )

    def rgb_to_lab(c: QColor) -> tuple[float, float, float]:
        def lin(v: int) -> float:
            s = v / 255.0
            return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

        rl, gl, bl = lin(c.red()), lin(c.green()), lin(c.blue())
        x = (rl * 0.4124564 + gl * 0.3575761 + bl * 0.1804375) / 0.95047
        y = rl * 0.2126729 + gl * 0.7151522 + bl * 0.0721750
        z = (rl * 0.0193339 + gl * 0.1191920 + bl * 0.9503041) / 1.08883

        def f(t: float) -> float:
            return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

        fx, fy, fz = f(x), f(y), f(z)
        return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))

    def delta_e(c1: QColor, c2: QColor) -> float:
        l1, a1, b1 = rgb_to_lab(c1)
        l2, a2, b2 = rgb_to_lab(c2)
        return math.sqrt((l1 - l2) ** 2 + (a1 - a2) ** 2 + (b1 - b2) ** 2)

    rh = glass_color(scheme, "row-hover")
    rhb = glass_color(scheme, "row-hover-border")
    rr = glass_color(scheme, "row")
    rrb = glass_color(scheme, "row-border")
    sel = color(scheme, "accent-tint")

    for w, h in ((800, 560), (1100, 700), (1200, 900)):
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        painter = QPainter(img)
        paint_mesh(painter, QRectF(0, 0, w, h), scheme)
        painter.end()

        pts = [(x, y) for x in range(0, w, 16) for y in range(0, h, 16)]
        for cx, cy, _hex, _alpha in MESH_LAYERS[scheme]:
            pts.append(
                (min(w - 1, max(0, round(cx * (w - 1)))), min(h - 1, max(0, round(cy * (h - 1)))))
            )

        for x, y in pts:
            bg = img.pixelColor(x, y)
            ch = composite(rh, bg)
            cr = composite(rr, bg)
            chb = composite(rhb, ch)
            crb = composite(rrb, cr)
            csel = composite(sel, bg)
            hex_ch = ch.name()
            assert contrast(SCHEMES[scheme]["text"], hex_ch) >= 4.5, (scheme, w, h, x, y)
            assert contrast(SCHEMES[scheme]["text-secondary"], hex_ch) >= 4.5, (scheme, w, h, x, y)
            assert contrast(SCHEMES[scheme]["ok"], hex_ch) >= 3.0, (scheme, w, h, x, y)
            assert contrast(SCHEMES[scheme]["danger"], hex_ch) >= 3.0, (scheme, w, h, x, y)
            assert contrast(SCHEMES[scheme]["focus"], hex_ch) >= 3.0, (scheme, w, h, x, y)
            assert delta_e(ch, cr) >= 8.0, (scheme, w, h, x, y)
            assert delta_e(chb, crb) >= 25.0, (scheme, w, h, x, y)
            assert delta_e(ch, csel) >= 10.0, (scheme, w, h, x, y)


# ---- M11.25 Default visual theme & live Default <-> Glass switching ------------------------


@pytest.mark.gui
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_default_sidebar_keeps_24px_rounded_lower_right_corner_with_flat_tokens(
    qapp: QApplication, scheme: Scheme
) -> None:
    """In Default mode, paint_sidebar_surface keeps the exact 24 px rounded lower-right corner
    and continuous 1 px right-to-bottom stroke using solid surface-sunk + border-subtle."""
    expected_fill = QColor(SCHEMES[scheme]["surface-sunk"])
    expected_rim = QColor(SCHEMES[scheme]["border-subtle"])
    for width in (CONTROL["sidebar"], CONTROL["rail"]):
        img = QImage(width, 200, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        paint_sidebar_surface(
            painter, QRectF(0.0, 0.0, float(width), 200.0), scheme, style=UiStyle.DEFAULT
        )
        painter.end()

        # Interior is opaque solid surface-sunk (top == bottom, no frosted gradient).
        top_fill = img.pixelColor(4, 4)
        bottom_fill = img.pixelColor(4, 195)
        assert top_fill.alpha() == 255
        assert bottom_fill.alpha() == 255
        assert top_fill.name() == expected_fill.name()
        assert bottom_fill.name() == expected_fill.name()

        # Outside the 24 px lower-right rounded arc stays completely transparent.
        assert img.pixelColor(width - 1, 199).alpha() == 0
        assert img.pixelColor(width - 3, 197).alpha() == 0

        # Continuous right edge and bottom edge carry 1 px border-subtle.
        assert img.pixelColor(width - 1, 50).name() == expected_rim.name()
        assert img.pixelColor(10, 199).name() == expected_rim.name()


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_default_row_delegate_flat_surfaces_hover_and_flat_play_circle(
    qtbot: Any, qapp: QApplication, setting: Theme, scheme: Scheme
) -> None:
    """In Default mode, RowDelegate paints flat surface/surface-hover rows with border-subtle
    and flat play circles (no gradient, rim, specular arc, or chip shadow contours)."""
    apply_theme(qapp, setting, UiStyle.DEFAULT)
    assert current_style() is UiStyle.DEFAULT
    model = PlaylistModel()
    model.set_rows(
        "p1",
        (
            QueueEntry("i0", "Alpha", 120.0),
            QueueEntry("i1", "Beta", 240.0),
        ),
    )
    model.set_play("i1", PlayerState.PLAYING, None)
    delegate = RowDelegate()
    row_rect = QRect(0, 0, 520, CONTROL["row"] + 4)
    rects = row_rects(row_rect)
    fill_pt = (rects.title.right() - 20, rects.body.center().y())
    border_pt = (rects.body.center().x(), rects.body.top())

    def render_row(row: int, flags: QStyle.StateFlag = QStyle.StateFlag.State_None) -> QImage:
        img = QImage(row_rect.size(), QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        opt = QStyleOptionViewItem()
        opt.rect = row_rect
        opt.font = qapp.font()
        opt.state = flags
        painter = QPainter(img)
        delegate.paint(painter, opt, model.index(row, 0))
        painter.end()
        return img

    try:
        set_reduce_effects(False)
        resting = render_row(0)
        hovered = render_row(0, QStyle.StateFlag.State_MouseOver)
        selected = render_row(0, QStyle.StateFlag.State_Selected)
        current = render_row(1)

        # Resting row: opaque surface + 1 px border-subtle.
        rest_fill = resting.pixelColor(*fill_pt)
        assert rest_fill.alpha() == 255
        assert rest_fill.name() == SCHEMES[scheme]["surface"]
        assert resting.pixelColor(*border_pt).name() == SCHEMES[scheme]["border-subtle"]

        # Hovered row: opaque surface-hover + 1 px border-subtle.
        hov_fill = hovered.pixelColor(*fill_pt)
        assert hov_fill.alpha() == 255
        assert hov_fill.name() == SCHEMES[scheme]["surface-hover"]
        assert hovered.pixelColor(*border_pt).name() == SCHEMES[scheme]["border-subtle"]

        # Selected and current rows keep their teal fills and borders.
        assert selected.pixelColor(*fill_pt).name() == SCHEMES[scheme]["accent-tint"]
        assert selected.pixelColor(*border_pt).name() == SCHEMES[scheme]["accent-border"]
        assert current.pixelColor(*border_pt).name() == SCHEMES[scheme]["accent-border"]

        # Flat play circle: uniform top/bottom fill in surface-raised (normal) / accent (current),
        # with no gradient or specular top arc.
        top_px = resting.pixelColor(rects.play.center().x(), rects.play.top() + 3)
        bot_px = resting.pixelColor(rects.play.center().x(), rects.play.bottom() - 3)
        assert top_px == bot_px
        assert top_px.name() == SCHEMES[scheme]["surface-raised"]

        cur_top = current.pixelColor(rects.play.center().x(), rects.play.top() + 3)
        cur_bot = current.pixelColor(rects.play.center().x(), rects.play.bottom() - 3)
        assert cur_top == cur_bot
        assert cur_top.name() == SCHEMES[scheme]["accent"]

        # Switching to Glass in the same scheme updates RowDelegate painting immediately.
        apply_theme(qapp, setting, UiStyle.GLASS)
        glass_resting = render_row(0)
        assert glass_resting.pixelColor(*fill_pt).alpha() < 255
        assert glass_resting.pixelColor(
            rects.play.center().x(), rects.play.top() + 3
        ) != glass_resting.pixelColor(rects.play.center().x(), rects.play.bottom() - 3)
    finally:
        set_reduce_effects(False)
        apply_theme(qapp, setting, UiStyle.DEFAULT)


@pytest.mark.gui
@pytest.mark.parametrize(("setting", "scheme"), [(Theme.LIGHT, "light"), (Theme.DARK, "dark")])
def test_default_mode_flat_backdrop_no_shadows_and_same_scheme_live_switch(
    qtbot: Any,
    qapp: QApplication,
    core: Core,
    bridge: Any,
    window: MainWindow,
    setting: Theme,
    scheme: Scheme,
) -> None:
    """In Default mode, GlassBackdrop paints solid bg (no mesh/shadows), FloatingShadowOverlay
    stays hidden, contact shadows are disabled, shared popup clipping stays active, and live
    same-scheme Default <-> Glass switching updates every surface without restart."""
    entries = (
        QueueEntry("i0", "Episode 01.mkv", 1800.0),
        QueueEntry("i1", "Episode 02.mkv", 2400.0),
    )
    info = PlaylistInfo("p1", "Season 1", entries)
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            devices=DeviceState((DeviceSummary("d1", "TV", "Chromecast"),), "d1"),
            playlists=PlaylistsState((info,), "p1"),
            queue=QueueState(entries, "i1"),
            state=PlayerState.PAUSED,
            progress=Progress(10.0, 2400.0),
            volume=VolumeState(0.5, False),
            settings=Settings(theme=setting, ui_style=UiStyle.DEFAULT),
        ),
    )
    qtbot.waitUntil(window.player_bar.play_button.isEnabled)
    qtbot.waitUntil(window.playlist_view.shuffle_button.isEnabled)

    try:
        window.set_reduce_effects(False, save=False)
        apply_theme(qapp, setting, UiStyle.DEFAULT)
        QApplication.processEvents()

        # Open overlay panel and toast so both FloatingShadowOverlay instances are exercised.
        window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
        if not window.overlay_open():
            window.toggle_overlay()
        window.toast.show_message("Theme switched.")
        QApplication.processEvents()

        # 1. Default mode: backdrop paints uniform solid bg with zero mesh cache rebuilds.
        window.backdrop.mesh_cache.invalidate()
        rebuilds_before = window.backdrop.mesh_cache.rebuilds
        bd_img = window.backdrop.grab().toImage()
        assert window.backdrop.mesh_cache.rebuilds == rebuilds_before
        expected_bg = SCHEMES[scheme]["bg"]
        sb_corner_gap = window.sidebar.mapTo(
            window.backdrop, QPoint(window.sidebar.width() - 2, window.sidebar.height() - 2)
        )
        for pt in (
            (sb_corner_gap.x(), sb_corner_gap.y()),
            (bd_img.width() - 4, 4),
            (4, bd_img.height() - 4),
            (bd_img.width() - 4, bd_img.height() - 4),
        ):
            assert bd_img.pixelColor(*pt).name() == expected_bg, (scheme, pt)

        # 2. Default mode: FloatingShadowOverlay hidden and all contact shadows disabled.
        assert not window.panel_shadow.isVisible()
        assert not window.toast.shadow.isVisible()
        contact_buttons = (
            window.player_bar.play_button,
            window.player_bar.previous_button,
            window.player_bar.expand_button,
            window.playlist_view.shuffle_button,
            window.playlist_view.repeat_button,
        )
        for btn in contact_buttons:
            effect = btn.graphicsEffect()
            assert isinstance(effect, QGraphicsDropShadowEffect)
            assert btn.isEnabled()
            assert not effect.isEnabled()

        # 3. Default mode: sidebar paints opaque surface-sunk with transparent outer lower-right.
        sb_default = window.sidebar.grab().toImage()
        assert sb_default.pixelColor(4, 4).name() == SCHEMES[scheme]["surface-sunk"]
        assert (
            sb_default.pixelColor(4, window.sidebar.height() - 5).name()
            == SCHEMES[scheme]["surface-sunk"]
        )

        # 4. Default mode: shared rounded translucent menu/popup clipping still works.
        menu = StyledMenu()
        qtbot.addWidget(menu)
        menu.addAction("Open")
        menu.show()
        QApplication.processEvents()
        mimg = menu.grab().toImage()
        assert mimg.pixelColor(0, 0).alpha() == 0
        assert (
            mimg.pixelColor(menu.width() - 3, menu.height() // 2).name()
            == SCHEMES[scheme]["surface-raised"]
        )
        menu.hide()

        # Capture Default playlist row before live switch.
        window.toggle_overlay()  # close overlay so playlist rows are unobstructed
        QApplication.processEvents()
        plist = window.playlist_view.list
        vr0 = plist.visualRect(plist.model().index(0, 0))
        rr0 = row_rects(vr0)
        row_pt = plist.viewport().mapTo(
            window, QPoint(rr0.title.right() - 20, rr0.body.center().y())
        )
        default_row_px = window.grab().toImage().pixelColor(row_pt)
        assert default_row_px.name() == SCHEMES[scheme]["surface"]

        # 5. Live same-scheme switch Default -> Glass: mesh, shadows, sidebar, and rows update!
        window.toggle_overlay()
        window.toast.show_message("Glass active.")
        apply_theme(qapp, setting, UiStyle.GLASS)
        QApplication.processEvents()

        glass_bd = window.backdrop.grab().toImage()
        assert window.backdrop.mesh_cache.rebuilds > rebuilds_before
        assert glass_bd.pixelColor(bd_img.width() - 4, 4) != glass_bd.pixelColor(
            4, bd_img.height() - 4
        )
        assert window.panel_shadow.isVisible()
        assert window.toast.shadow.isVisible()
        for btn in contact_buttons:
            effect = btn.graphicsEffect()
            assert isinstance(effect, QGraphicsDropShadowEffect)
            assert effect.isEnabled()

        window.toggle_overlay()
        QApplication.processEvents()
        glass_row_px = window.grab().toImage().pixelColor(row_pt)
        assert glass_row_px != default_row_px

        # 6. Live same-scheme switch Glass -> Default: shadows turn off and flat look returns!
        window.toggle_overlay()
        window.toast.show_message("Default restored.")
        apply_theme(qapp, setting, UiStyle.DEFAULT)
        QApplication.processEvents()

        assert not window.panel_shadow.isVisible()
        assert not window.toast.shadow.isVisible()
        for btn in contact_buttons:
            effect = btn.graphicsEffect()
            assert isinstance(effect, QGraphicsDropShadowEffect)
            assert not effect.isEnabled()

        restored_bd = window.backdrop.grab().toImage()
        assert restored_bd.pixelColor(bd_img.width() - 4, 4).name() == expected_bg
        assert restored_bd.pixelColor(4, bd_img.height() - 4).name() == expected_bg

        window.toggle_overlay()
        QApplication.processEvents()
        restored_row_px = window.grab().toImage().pixelColor(row_pt)
        assert restored_row_px.name() == SCHEMES[scheme]["surface"]
    finally:
        if window.overlay_open():
            window.toggle_overlay()
        window.toast.hide()
        window.set_reduce_effects(False, save=False)
        apply_theme(qapp, Theme.LIGHT, UiStyle.DEFAULT)
