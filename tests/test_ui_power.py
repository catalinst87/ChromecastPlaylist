# ruff: noqa: F401, F811
"""Desktop computer shutdown controls and menu icons (M11.21.4; desktop spec 5.3, 5.14, 5.15)."""

import dataclasses
from typing import Any

import pytest
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from chromecastplaylist.core.commands import (
    CancelPendingShutdown,
    Command,
    PlayItem,
    PowerOffNow,
    SetShutdownAfterCurrent,
)
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.events import (
    DeviceState,
    DeviceSummary,
    ErrorOccurred,
    PlayerState,
    PowerChanged,
    PowerState,
    Snapshot,
    TrackState,
)
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.core.settings import Theme
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.icons import StyledMenu, checkable_icon, set_action_icon
from chromecastplaylist.ui.main_window import MainWindow, NowPlayingLayout
from chromecastplaylist.ui.power import (
    ConfirmShutdownDialog,
    make_menu_heading,
    make_menu_unavailable_hint,
)
from chromecastplaylist.ui.theme import color
from chromecastplaylist.ui.theme.qss import build_qss
from chromecastplaylist.ui.theme.tokens import MIN_WINDOW, SCHEMES
from chromecastplaylist.ui.tray import Tray
from helpers.ui import (
    TRACKS,
    Core,
    bridge,
    clock,
    core,
    info,
    make_window,
    playlist_snap,
    push,
    select_rows,
    sent,
    snap,
    theme_switch,
    ui_settings,
    window,
)


def _set_power(qtbot: Any, core: Core, bridge: CoreBridge, state: PowerState) -> None:
    with qtbot.waitSignal(bridge.powerChanged, timeout=5000, check_params_cb=lambda p: p == state):
        core.emit(PowerChanged(state))


def _opaque_colors(icon_obj: QIcon, mode: QIcon.Mode, state: QIcon.State) -> set[str]:
    image = icon_obj.pixmap(QSize(24, 24), mode, state).toImage()
    return {
        image.pixelColor(x, y).name()
        for x in range(image.width())
        for y in range(image.height())
        if image.pixelColor(x, y).alpha() == 255
    }


def _find_action(menu: QMenu, text_prefix: str) -> QAction:
    return next(
        a
        for a in menu.actions()
        if not a.isSeparator()
        and not isinstance(a, QWidgetAction)
        and a.text().startswith(text_prefix)
    )


# ---- CoreBridge.powerChanged ------------------------------------------------------------------


def test_bridge_emits_power_changed_and_updates_snapshot(
    qtbot: Any, core: Core, bridge: CoreBridge
) -> None:
    target = PowerState(can_shutdown=True, shutdown_after_current=True, countdown_remaining_s=12)
    with qtbot.waitSignal(bridge.powerChanged, timeout=5000) as blocker:
        core.emit(PowerChanged(target))
    assert blocker.args == [target]
    assert bridge.snapshot.power == target


# ---- Option A: zero idle chrome ---------------------------------------------------------------


def test_desktop_has_no_header_or_player_bar_power_button(window: MainWindow) -> None:
    for button in (
        *window.content.findChildren(QToolButton),
        *window.content.findChildren(QPushButton),
    ):
        assert button.property("ccIconName") != "power"
    for button in (
        *window.player_bar.findChildren(QToolButton),
        *window.player_bar.findChildren(QPushButton),
    ):
        assert button.property("ccIconName") != "power"


# ---- PowerBanner: slot, armed, countdown, focus, Esc safety, announcements, 800x560 -----------


def test_power_banner_slot_is_above_error_banner(window: MainWindow) -> None:
    layout = window.content.layout()
    assert isinstance(layout, QVBoxLayout)
    assert layout.indexOf(window.power_banner) == 1
    assert layout.indexOf(window.banner) == 2
    assert not window.power_banner.isVisible()


def test_power_banner_armed_state_and_turn_off(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, shutdown_after_current=True))
    banner = window.power_banner
    assert banner.isVisible()
    assert banner.property("banner") == "warn"
    assert banner.icon.property("ccIconName") == "power"
    assert banner.icon.property("ccIconRole") == "warn"
    assert banner.message.text() == "This computer will shut down after the current file finishes."
    assert banner.action_button.text() == "Turn off"
    assert banner.action_button.accessibleName() == "Cancel shutdown after current file"
    assert not banner.progress.isVisible()
    # No passive dismiss button (only the single action button)
    assert banner.findChildren(QPushButton) == [banner.action_button]

    banner.action_button.click()
    assert sent[-1] == SetShutdownAfterCurrent(False)

    sent.clear()
    banner.action_button.setFocus()
    qtbot.waitUntil(banner.action_button.hasFocus)
    qtbot.keyClick(banner.action_button, Qt.Key.Key_Return)
    assert sent == [SetShutdownAfterCurrent(False)]


def test_power_banner_countdown_focus_progress_and_announcements(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    banner = window.power_banner
    announced: list[str] = []
    banner.announced.connect(announced.append)

    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=30))
    assert banner.isVisible()
    assert banner.property("banner") == "danger"
    assert banner.icon.property("ccIconName") == "power"
    assert banner.icon.property("ccIconRole") == "danger"
    assert banner.message.text() == "Shutting down computer in 30 s. The current file finished."
    assert banner.progress.isVisible()
    assert banner.progress.minimum() == 0 and banner.progress.maximum() == 30
    assert banner.progress.value() == 30
    assert banner.action_button.text() == "Cancel shutdown"
    assert banner.action_button.property("variant") == "accent"
    assert banner.action_button.hasFocus()
    assert announced == ["Shutting down computer in 30 seconds. Press Cancel shutdown to stop."]

    # Move focus away; subsequent ticks must not steal focus or spam announcements.
    window.add_button.setFocus()
    for sec in range(29, 0, -1):
        _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=sec))
        assert banner.message.text() == (
            f"Shutting down computer in {sec} s. The current file finished."
        )
        assert banner.progress.value() == sec
    assert not banner.action_button.hasFocus()
    assert announced == [
        "Shutting down computer in 30 seconds. Press Cancel shutdown to stop.",
        "Shutting down computer in 20 seconds.",
        "Shutting down computer in 10 seconds.",
        "Shutting down computer in 5 seconds.",
    ]

    banner.action_button.click()
    assert sent[-1] == CancelPendingShutdown()
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=None))
    assert not banner.isVisible()
    assert announced[-1] == "Shutdown cancelled."


def test_power_banner_survives_escape_and_error_banner(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, shutdown_after_current=True))
    core.emit(ErrorOccurred("cast_playback_failed"))
    qtbot.waitUntil(lambda: window.banner.isVisible())
    assert window.power_banner.isVisible()
    assert window.power_banner.y() < window.banner.y()

    # Esc dismisses ErrorBanner, never PowerBanner (armed)
    window._escape()
    assert not window.banner.isVisible()
    assert window.power_banner.isVisible()

    # Esc again still does not hide PowerBanner (countdown)
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=24))
    window._escape()
    assert window.power_banner.isVisible()


@pytest.mark.parametrize("layout_choice", [NowPlayingLayout.OVERLAY, NowPlayingLayout.BELOW])
def test_power_banner_fits_minimum_window_without_pushing_player_bar_offscreen(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, layout_choice: NowPlayingLayout
) -> None:
    window.set_now_playing_layout(layout_choice)
    window.resize(*MIN_WINDOW)
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=24))
    core.emit(ErrorOccurred("cast_playback_failed"))
    qtbot.waitUntil(lambda: window.banner.isVisible() and window.power_banner.isVisible())
    QApplication.processEvents()
    assert window.minimumSize() == QSize(*MIN_WINDOW)
    bar_bottom = window.player_bar.mapTo(window, window.player_bar.rect().bottomLeft()).y()
    assert bar_bottom <= window.height()


# ---- ConfirmShutdownDialog --------------------------------------------------------------------


def test_confirm_shutdown_dialog_cancel_default_and_esc_safety(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True))
    window.shutdown_now_action.trigger()
    dialog = window.shutdown_dialog
    assert isinstance(dialog, ConfirmShutdownDialog)
    qtbot.waitExposed(dialog)

    assert dialog.isModal()
    assert dialog.width() == 430
    assert dialog.icon.property("ccIconName") == "power"
    assert dialog.icon.property("ccIconRole") == "danger"
    assert dialog.icon.property("ccIconSize") == 22
    assert dialog.title_label.text() == "Shut down computer?"
    assert dialog.body_label.text() == (
        "Playback will stop and this computer will turn off right away. "
        "Any unsaved work in other apps may be lost."
    )
    assert dialog.cancel_button.text() == "Cancel"
    assert dialog.confirm_button.text() == "Shut down now"
    assert dialog.confirm_button.property("variant") == "danger"
    assert dialog.cancel_button.isDefault()
    assert not dialog.confirm_button.isDefault()
    assert dialog.focusWidget() is dialog.cancel_button
    qtbot.waitUntil(dialog.cancel_button.hasFocus)
    assert not dialog.confirm_button.hasFocus()

    # Calling open_shutdown_confirm again while open reuses the existing modal
    window.open_shutdown_confirm()
    assert window.shutdown_dialog is dialog

    # Esc cancels safely without sending PowerOffNow
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: window.shutdown_dialog is None)
    assert PowerOffNow() not in sent


def test_confirm_shutdown_dialog_confirm_dispatches_power_off_now(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True))
    window.shutdown_now_action.trigger()
    dialog = window.shutdown_dialog
    assert dialog is not None
    qtbot.waitExposed(dialog)
    dialog.confirm_button.click()
    qtbot.waitUntil(lambda: window.shutdown_dialog is None)
    assert sent[-1] == PowerOffNow()


# ---- File submenu & System Tray Computer section ----------------------------------------------


def test_file_submenu_computer_section_available_and_unavailable(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    # Section heading is a non-interactive QWidgetAction holding QLabel[role="caption"]
    assert isinstance(window.power_heading_action, QWidgetAction)
    assert not window.power_heading_action.isEnabled()
    heading_widget = window.power_heading_action.defaultWidget()
    assert isinstance(heading_widget, QLabel)
    assert heading_widget.text() == "Computer"
    assert heading_widget.property("role") == "caption"
    assert heading_widget.property("menuHeading") is True

    # Unavailable hint uses core errors.user_text("power_unavailable")
    assert isinstance(window.power_unavailable_action, QWidgetAction)
    assert not window.power_unavailable_action.isEnabled()
    hint_widget = window.power_unavailable_action.defaultWidget()
    assert hint_widget is not None
    hint_labels = hint_widget.findChildren(QLabel)
    assert any(lbl.text() == user_text("power_unavailable") for lbl in hint_labels)
    assert any(
        w.property("ccIconName") == "info"
        and w.property("ccIconRole") == "warn"
        and w.property("ccIconSize") == 16
        for w in hint_widget.findChildren(QWidget)
    )

    # Available while idle: arming is allowed even when nothing is playing
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, shutdown_after_current=False))
    assert not window.power_unavailable_action.isVisible()
    assert window.shutdown_after_action.isEnabled()
    assert window.shutdown_now_action.isEnabled()
    assert not window.shutdown_after_action.isChecked()
    window.shutdown_after_action.trigger()
    assert sent[-1] == SetShutdownAfterCurrent(True)

    # Unavailable: hint shown, both actions visible and disabled
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=False, shutdown_after_current=False))
    assert window.power_unavailable_action.isVisible()
    assert window.shutdown_after_action.isVisible()
    assert window.shutdown_now_action.isVisible()
    assert not window.shutdown_after_action.isEnabled()
    assert not window.shutdown_now_action.isEnabled()
    window.open_shutdown_confirm()
    assert window.shutdown_dialog is None


def test_file_submenu_unavailable_hint_widget_hides_cleanly_across_toggles(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    """Qt 6 QWidgetAction.setVisible(False) must also hide its defaultWidget (D1 regression)."""
    hint_widget = window.power_unavailable_action.defaultWidget()
    assert hint_widget is not None

    heights: dict[bool, list[int]] = {False: [], True: []}
    for can_shutdown in (False, True, False, True):
        _set_power(qtbot, core, bridge, PowerState(can_shutdown=can_shutdown))
        window.file_menu.show()
        QApplication.processEvents()
        expected_visible = not can_shutdown
        assert window.power_unavailable_action.isVisible() is expected_visible
        assert hint_widget.isVisible() is expected_visible
        if expected_visible:
            after_rect = window.file_menu.actionGeometry(window.shutdown_after_action)
            assert hint_widget.geometry().bottom() < after_rect.top()
        heights[can_shutdown].append(window.file_menu.height())
        window.file_menu.hide()
        QApplication.processEvents()

    assert heights[False][0] == heights[False][1]
    assert heights[True][0] == heights[True][1]
    assert heights[False][0] > heights[True][0]

    # Live toggling while the File submenu is already open also stays in sync.
    window.file_menu.show()
    QApplication.processEvents()
    assert not hint_widget.isVisible()
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=False))
    QApplication.processEvents()
    assert window.power_unavailable_action.isVisible() is True
    assert hint_widget.isVisible() is True
    assert (
        hint_widget.geometry().bottom()
        < window.file_menu.actionGeometry(window.shutdown_after_action).top()
    )
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True))
    QApplication.processEvents()
    assert window.power_unavailable_action.isVisible() is False
    assert hint_widget.isVisible() is False
    window.file_menu.hide()
    QApplication.processEvents()

    # Section heading QWidgetAction uses the same visibility safeguard.
    heading_widget = window.power_heading_action.defaultWidget()
    assert heading_widget is not None
    window.file_menu.show()
    QApplication.processEvents()
    assert heading_widget.isVisible() is True
    window.power_heading_action.setVisible(False)
    QApplication.processEvents()
    assert heading_widget.isVisible() is False
    window.power_heading_action.setVisible(True)
    QApplication.processEvents()
    assert heading_widget.isVisible() is True
    window.file_menu.hide()
    QApplication.processEvents()


def test_widget_action_helpers_never_spawn_top_level_window_before_add_action(qtbot: Any) -> None:
    """Changing visibility/enabled on an unparented QWidgetAction must not open a stray window."""
    menu = QMenu()
    qtbot.addWidget(menu)
    hint = make_menu_unavailable_hint(menu)
    heading = make_menu_heading(menu, "Computer")
    hint_widget = hint.defaultWidget()
    heading_widget = heading.defaultWidget()
    assert hint_widget is not None and heading_widget is not None

    for action in (hint, heading):
        action.setEnabled(False)
        action.setVisible(True)
        action.setVisible(False)
        action.setVisible(True)
    QApplication.processEvents()

    assert not hint_widget.isVisible()
    assert not heading_widget.isVisible()
    visible_top = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
    assert hint_widget not in visible_top
    assert heading_widget not in visible_top

    menu.addAction(heading)
    menu.addAction(hint)
    menu.show()
    QApplication.processEvents()
    assert heading_widget.isVisible() is True
    assert hint_widget.isVisible() is True
    menu.hide()
    QApplication.processEvents()


def test_file_submenu_has_no_ghost_hint_pixels_after_toggle_and_theme_switch(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, theme_switch: Any
) -> None:
    """Painted pixels of File submenu after False -> True match a fresh available menu."""
    theme_switch(Theme.LIGHT)
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True))
    window.file_menu.show()
    QApplication.processEvents()
    baseline_rect = window.file_menu.actionGeometry(window.shutdown_after_action)
    baseline_img = window.file_menu.grab().toImage()
    baseline_crop = baseline_img.copy(baseline_rect)
    window.file_menu.hide()
    QApplication.processEvents()

    # Closed/reopened False -> True transition
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=False))
    window.file_menu.show()
    QApplication.processEvents()
    window.file_menu.hide()
    QApplication.processEvents()

    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True))
    window.file_menu.show()
    QApplication.processEvents()
    reopened_img = window.file_menu.grab().toImage()
    assert reopened_img == baseline_img
    assert (
        reopened_img.copy(window.file_menu.actionGeometry(window.shutdown_after_action))
        == baseline_crop
    )

    # Live False -> True toggle while menu stays open
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=False))
    QApplication.processEvents()
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True))
    QApplication.processEvents()
    live_img = window.file_menu.grab().toImage()
    assert live_img == baseline_img
    assert (
        live_img.copy(window.file_menu.actionGeometry(window.shutdown_after_action))
        == baseline_crop
    )

    # Theme switches while hidden must never re-show the hint widget
    hint_widget = window.power_unavailable_action.defaultWidget()
    assert hint_widget is not None
    theme_switch(Theme.DARK)
    QApplication.processEvents()
    assert not window.power_unavailable_action.isVisible()
    assert not hint_widget.isVisible()
    theme_switch(Theme.LIGHT)
    QApplication.processEvents()
    assert not window.power_unavailable_action.isVisible()
    assert not hint_widget.isVisible()
    assert window.file_menu.grab().toImage() == baseline_img
    window.file_menu.hide()
    QApplication.processEvents()


def test_tray_computer_items_sync_and_dispatch(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    make_window: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    win: MainWindow = make_window()
    tray = win.tray
    assert tray is not None
    got: list[Command] = []
    monkeypatch.setattr(win.bridge, "dispatch", lambda c: got.append(c) or True)

    # Unavailable state
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=False))
    assert tray.power_unavailable_action.isVisible()
    assert not tray.power_unavailable_action.isEnabled()
    assert tray.power_unavailable_action.text() == user_text("power_unavailable")
    assert not tray.shutdown_after_action.isEnabled()
    assert not tray.shutdown_now_action.isEnabled()

    # Available state
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, shutdown_after_current=False))
    assert not tray.power_unavailable_action.isVisible()
    assert tray.shutdown_after_action.isEnabled()
    assert tray.shutdown_now_action.isEnabled()
    tray.shutdown_after_action.trigger()
    assert got[-1] == SetShutdownAfterCurrent(True)

    # Immediate shutdown opens confirmation dialog from tray
    tray.shutdown_now_action.trigger()
    assert win.shutdown_dialog is not None
    win.shutdown_dialog.reject()
    qtbot.waitUntil(lambda: win.shutdown_dialog is None)


# ---- Complete Desktop Menu Icons (section 4.2) ------------------------------------------------


def test_all_desktop_menu_icons_match_spec(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    # 1. Overflow top-level
    overflow_expected = {
        "File": "folder",
        "Subtitles": "captions",
        "Audio": "languages",
        "View": "eye",
        "Tools": "wrench",
    }
    for label, icon_name in overflow_expected.items():
        act = _find_action(window.overflow_menu, label)
        assert act.property("ccIconName") == icon_name
        assert not act.icon().isNull()

    # 2. Overflow > File
    file_expected = {
        "Add files...": ("file-plus", "text", False),
        "Add folder...": ("folder-plus", "text", False),
        "Open M3U...": ("folder-open", "text", False),
        "Save playlist as M3U...": ("save", "text", False),
        "New playlist": ("list-plus", "text", False),
        "Shut down after current file": ("timer", "text", True),
        "Shut down computer now...": ("power", "danger", False),
        "Quit": ("log-out", "text", False),
    }
    for label, (icon_name, role, checkable) in file_expected.items():
        act = _find_action(window.file_menu, label)
        assert act.property("ccIconName") == icon_name
        assert act.property("ccIconRole") == role
        assert bool(act.property("ccIconCheckable")) is checkable
        assert not act.icon().isNull()

    # 3. Header + Add menu
    for label, icon_name in (
        ("Add files...", "file-plus"),
        ("Add folder...", "folder-plus"),
        ("M3U playlist...", "list-music"),
    ):
        act = _find_action(window.add_menu, label)
        assert act.property("ccIconName") == icon_name

    # 4 & 5. Subtitles and Audio menus (empty and populated)
    window.track_menus.fill(TrackState(), enabled=True, force=True)
    assert (
        _find_action(window.track_menus.subtitles, "Off").property("ccIconName") == "captions-off"
    )
    assert (
        _find_action(window.track_menus.subtitles, "Delay and style...").property("ccIconName")
        == "sliders-horizontal"
    )
    assert (
        _find_action(window.track_menus.subtitles, "Load subtitle file...").property("ccIconName")
        == "file-plus"
    )
    assert (
        _find_action(window.track_menus.audio, "No audio tracks").property("ccIconName")
        == "volume-x"
    )

    window.track_menus.fill(TRACKS, enabled=True, force=True)
    sub_tracks = [
        a for a in window.track_menus.subtitles.actions() if a.isCheckable() and a.text() != "Off"
    ]
    assert sub_tracks and all(a.property("ccIconName") == "captions" for a in sub_tracks)
    audio_tracks = [a for a in window.track_menus.audio.actions() if a.isCheckable()]
    assert audio_tracks and all(a.property("ccIconName") == "audio-lines" for a in audio_tracks)

    # 6. Overflow > View > Now playing
    view_menu = _find_action(window.overflow_menu, "View").menu()
    assert view_menu is not None
    now_playing_act = _find_action(view_menu, "Now playing")
    assert now_playing_act.property("ccIconName") == "film"
    now_playing_menu = now_playing_act.menu()
    assert now_playing_menu is not None
    for label, icon_name in (
        ("Overlay", "layers"),
        ("Beside the list", "panel-right"),
        ("Below the list", "panel-bottom"),
    ):
        act = _find_action(now_playing_menu, label)
        assert act.property("ccIconName") == icon_name
        assert bool(act.property("ccIconCheckable")) is True

    # 7. Overflow > Tools
    tools_menu = _find_action(window.overflow_menu, "Tools").menu()
    assert tools_menu is not None
    for label, icon_name, checkable in (
        ("Web interface", "globe", True),
        ("Web interface...", "qr-code", False),
        ("Save diagnostics...", "download", False),
        ("Profile this device...", "cast", False),
    ):
        act = next(a for a in tools_menu.actions() if not a.isSeparator() and a.text() == label)
        assert act.property("ccIconName") == icon_name
        assert bool(act.property("ccIconCheckable")) is checkable

    # 8. Device pill popup
    cast_dev = DeviceSummary("d1", "TV", "Chromecast", "cast")
    audio_dev = DeviceSummary("d2", "Speaker", "Nest Audio", "audio")
    dev_snap = Snapshot(devices=DeviceState((cast_dev, audio_dev), "d1"))
    window.device_menu.fill(dev_snap, searching=True)
    assert _find_action(window.device_menu, "TV").property("ccIconName") == "monitor"
    assert _find_action(window.device_menu, "Speaker").property("ccIconName") == "speaker"
    assert _find_action(window.device_menu, "Searching...").property("ccIconName") == "loader"
    assert _find_action(window.device_menu, "Disconnect").property("ccIconName") == "wifi-off"
    assert _find_action(window.device_menu, "Enter IP address...").property("ccIconName") == "plus"
    assert _find_action(window.device_menu, "Manage devices").property("ccIconName") == "settings"

    # 9, 10, 11, 12. Playlist Sort / Remove / Tab / Row menus & Queue Row menu
    pl = window.playlist_view
    for label, icon_name, checkable in (
        ("By title", "arrow-down-a-z", True),
        ("By file path", "folder", True),
        ("By duration", "timer", True),
        ("Remove duplicates", "list-checks", False),
    ):
        act = _find_action(pl.sort_menu, label)
        assert act.property("ccIconName") == icon_name
        assert bool(act.property("ccIconCheckable")) is checkable

    for label, icon_name, role in (
        ("Remove selected", "trash-2", "text"),
        ("Remove watched", "check", "text"),
        ("Clear playlist", "trash-2", "danger"),
    ):
        act = _find_action(pl.remove_menu, label)
        assert act.property("ccIconName") == icon_name
        assert act.property("ccIconRole") == role

    push(
        qtbot,
        core,
        bridge,
        playlist_snap(
            info("p1", 3),
            active="p1",
            current="i0",
            state=PlayerState.PLAYING,
            mode=PlayMode.DIRECT,
        ),
    )
    tab_menu = pl.fill_switcher_menu()  # M11.27: the switcher menu replaced the tab menu
    for label, icon_name, role in (
        ("New playlist", "plus", "text"),
        ("Rename", "pencil", "text"),
        ("Delete", "trash-2", "danger"),
        ("Save as M3U...", "save", "text"),
    ):
        act = _find_action(tab_menu, label)
        assert act.property("ccIconName") == icon_name
        assert act.property("ccIconRole") == role

    select_rows(pl, 0)
    pl_row_menu = pl.row_menu()
    for label, icon_name in (
        ("Play", "play"),
        ("Play next", "list-plus"),
        ("Move up", "arrow-up"),
        ("Move down", "arrow-down"),
        ("Remove", "trash-2"),
        ("Why transcoding?", "cpu"),
        ("Copy title", "copy"),
    ):
        act = next(a for a in pl_row_menu.actions() if not a.isSeparator() and a.text() == label)
        assert act.property("ccIconName") == icon_name

    q_view = window.queue_view
    q_view.list.selectionModel().select(
        q_view.model.index(0), q_view.list.selectionModel().SelectionFlag.ClearAndSelect
    )
    q_row_menu = q_view.row_menu()
    for label, icon_name in (
        ("Play", "play"),
        ("Move up", "arrow-up"),
        ("Move down", "arrow-down"),
        ("Remove", "trash-2"),
    ):
        act = next(a for a in q_row_menu.actions() if not a.isSeparator() and a.text() == label)
        assert act.property("ccIconName") == icon_name

    # 13. System Tray menu icons (including eye/eye-off and play/pause dynamic swaps)
    tray = Tray(
        window,
        toggle_window=lambda: None,
        play_pause=lambda: None,
        next_item=lambda: None,
        previous_item=lambda: None,
        quit_app=lambda: None,
    )
    tray.show_state(
        dataclasses.replace(snap(), power=PowerState(can_shutdown=True)),
        window_shown=True,
        playing=True,
        can_play=True,
        transport=True,
    )
    assert tray.show_action.property("ccIconName") == "eye-off"
    assert tray.play_action.property("ccIconName") == "pause"
    assert tray.next_action.property("ccIconName") == "skip-forward"
    assert tray.previous_action.property("ccIconName") == "skip-back"
    assert tray.web_action.property("ccIconName") == "globe"
    assert bool(tray.web_action.property("ccIconCheckable")) is True
    assert tray.shutdown_after_action.property("ccIconName") == "timer"
    assert bool(tray.shutdown_after_action.property("ccIconCheckable")) is True
    assert tray.shutdown_now_action.property("ccIconName") == "power"
    assert tray.shutdown_now_action.property("ccIconRole") == "danger"
    assert tray.quit_action.property("ccIconName") == "log-out"

    tray.show_state(
        dataclasses.replace(snap(), power=PowerState(can_shutdown=True)),
        window_shown=False,
        playing=False,
        can_play=True,
        transport=True,
    )
    assert tray.show_action.property("ccIconName") == "eye"
    assert tray.play_action.property("ccIconName") == "play"
    tray.deleteLater()


# ---- Two-state checkable icon, StyledMenu danger text, QSS & theme refresh --------------------


@pytest.mark.parametrize("setting", ["dark", "light"])
def test_checkable_icon_tints_off_on_and_disabled(
    qapp: QApplication, theme_switch: Any, setting: str
) -> None:
    scheme = theme_switch(Theme(setting))
    ic = checkable_icon("timer", size=24)
    assert _opaque_colors(ic, QIcon.Mode.Normal, QIcon.State.Off) == {SCHEMES[scheme]["text"]}
    assert _opaque_colors(ic, QIcon.Mode.Normal, QIcon.State.On) == {SCHEMES[scheme]["accent-text"]}
    assert _opaque_colors(ic, QIcon.Mode.Disabled, QIcon.State.Off) == {
        SCHEMES[scheme]["text-disabled"]
    }
    assert _opaque_colors(ic, QIcon.Mode.Disabled, QIcon.State.On) == {
        SCHEMES[scheme]["text-disabled"]
    }


@pytest.mark.parametrize("setting", ["dark", "light"])
def test_styled_menu_paints_danger_label_when_enabled(
    qtbot: Any, qapp: QApplication, theme_switch: Any, setting: str
) -> None:
    scheme = theme_switch(Theme(setting))
    menu = StyledMenu()
    qtbot.addWidget(menu)
    normal = menu.addAction("Normal item")
    set_action_icon(normal, "timer")
    danger = menu.addAction("Shut down computer now...")
    set_action_icon(danger, "power", "danger")
    menu.show()
    QApplication.processEvents()

    img = menu.grab().toImage()
    rect = menu.actionGeometry(danger)
    expected = color(scheme, "danger")
    # Sample pixels in the label area (right of the icon column)
    matches = 0
    for x in range(rect.left() + 40, rect.right()):
        for y in range(rect.top(), rect.bottom()):
            px = img.pixelColor(x, y)
            if (
                abs(px.red() - expected.red()) <= 35
                and abs(px.green() - expected.green()) <= 35
                and abs(px.blue() - expected.blue()) <= 35
            ):
                matches += 1
    assert matches > 20


def test_menu_action_icons_refresh_on_theme_switch(
    qtbot: Any, window: MainWindow, theme_switch: Any
) -> None:
    theme_switch(Theme.DARK)
    QApplication.processEvents()
    before_file = window.shutdown_after_action.icon().cacheKey()
    before_danger = window.shutdown_now_action.icon().cacheKey()

    theme_switch(Theme.LIGHT)
    qtbot.waitUntil(
        lambda: (
            window.shutdown_after_action.icon().cacheKey() != before_file
            and window.shutdown_now_action.icon().cacheKey() != before_danger
        )
    )


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_base_qss_has_menu_icon_checked_and_power_countdown_rules(scheme: str) -> None:
    qss = build_qss(scheme)  # type: ignore[arg-type]
    assert "padding: 7px 20px 7px 14px;" in qss
    assert "QMenu::icon { left: 10px; }" in qss
    assert "QMenu::icon:checked {" in qss
    assert "QProgressBar#PowerCountdownBar {" in qss
    assert "QProgressBar#PowerCountdownBar::chunk {" in qss


# ---- Edge cases: simultaneous errors, remote cancel vs expiry, hidden tray, scale, themes -----


def test_countdown_simultaneous_errors_escape_spam_and_enter_cancels(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=15))
    assert window.power_banner.isVisible()
    assert window.power_banner.action_button.hasFocus()

    for code in ("power_permission_denied", "cast_device_lost"):
        core.emit(ErrorOccurred(code))
        qtbot.waitUntil(lambda: window.banner.isVisible())
        assert window.power_banner.isVisible()
        assert window.power_banner.y() < window.banner.y()
        for _ in range(3):
            window._escape()
        assert not window.banner.isVisible()
        assert window.power_banner.isVisible()

    # Focused [Cancel shutdown] must activate on Enter/Return, not only Space.
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        sent.clear()
        window.power_banner.action_button.setFocus()
        qtbot.waitUntil(window.power_banner.action_button.hasFocus)
        qtbot.keyClick(window.power_banner.action_button, key)
        assert sent == [CancelPendingShutdown()]


def test_power_banner_auto_default_does_not_steal_enter_from_playlist(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    window: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    push(qtbot, core, bridge, playlist_snap(info("p1", 3), active="p1"))
    got: list[Command] = []
    monkeypatch.setattr(window.bridge, "dispatch", lambda c: got.append(c) or True)
    pl = window.playlist_view
    pl.list.setCurrentIndex(pl.model.index(1))
    select_rows(pl, 1)

    for state in (
        PowerState(can_shutdown=True, shutdown_after_current=True),
        PowerState(can_shutdown=True, countdown_remaining_s=15),
    ):
        _set_power(qtbot, core, bridge, state)
        assert window.power_banner.isVisible()
        pl.list.setFocus()
        qtbot.waitUntil(pl.list.hasFocus)
        assert not window.power_banner.action_button.hasFocus()
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            got.clear()
            qtbot.keyClick(pl.list, key)
            assert got == [PlayItem("i1")]
            assert CancelPendingShutdown() not in got
            assert SetShutdownAfterCurrent(False) not in got


def test_countdown_remote_cancel_announces_once_and_expiry_does_not(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    announced: list[str] = []
    window.power_banner.announced.connect(announced.append)

    # Remote cancel (10 -> None without clicking desktop Cancel): announces once.
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=10))
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=None))
    assert announced.count("Shutdown cancelled.") == 1

    # Natural expiry (30 -> ... -> 0 -> None): never spuriously announces cancellation.
    announced.clear()
    for sec in range(30, -1, -1):
        _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=sec))
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, countdown_remaining_s=None))
    assert "Shutdown cancelled." not in announced
    assert announced == [
        "Shutting down computer in 30 seconds. Press Cancel shutdown to stop.",
        "Shutting down computer in 20 seconds.",
        "Shutting down computer in 10 seconds.",
        "Shutting down computer in 5 seconds.",
    ]


def test_confirm_shutdown_dialog_enter_cancels_and_tray_works_when_hidden(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    make_window: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    win: MainWindow = make_window()
    tray = win.tray
    assert tray is not None
    got: list[Command] = []
    monkeypatch.setattr(win.bridge, "dispatch", lambda c: got.append(c) or True)
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True))

    # Immediate Return / keypad Enter on open dialog triggers Cancel, never PowerOffNow.
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        win.shutdown_now_action.trigger()
        dlg = win.shutdown_dialog
        assert dlg is not None
        qtbot.waitExposed(dlg)
        qtbot.keyClick(dlg, key)
        qtbot.waitUntil(lambda: win.shutdown_dialog is None)
        assert PowerOffNow() not in got

    # Triggering from System Tray while MainWindow is hidden still opens modal & dispatches.
    win.hide()
    QApplication.processEvents()
    assert not win.isVisible()
    tray.shutdown_now_action.trigger()
    dlg = win.shutdown_dialog
    assert isinstance(dlg, ConfirmShutdownDialog)
    qtbot.waitExposed(dlg)
    assert dlg.isVisible() and dlg.isModal()
    dlg.confirm_button.click()
    qtbot.waitUntil(lambda: win.shutdown_dialog is None)
    assert got[-1] == PowerOffNow()


@pytest.mark.parametrize(
    ("layout_choice", "size"),
    [
        (NowPlayingLayout.OVERLAY, MIN_WINDOW),
        (NowPlayingLayout.BESIDE, MIN_WINDOW),
        (NowPlayingLayout.BESIDE, (1020, 560)),
        (NowPlayingLayout.BELOW, MIN_WINDOW),
    ],
)
def test_power_banner_armed_and_countdown_fit_all_layouts_without_clipping(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    window: MainWindow,
    layout_choice: NowPlayingLayout,
    size: tuple[int, int],
) -> None:
    window.set_now_playing_layout(layout_choice)
    window.resize(*size)
    for power in (
        PowerState(can_shutdown=True, shutdown_after_current=True),
        PowerState(can_shutdown=True, countdown_remaining_s=24),
    ):
        _set_power(qtbot, core, bridge, power)
        core.emit(ErrorOccurred("power_permission_denied"))
        qtbot.waitUntil(lambda: window.banner.isVisible() and window.power_banner.isVisible())
        QApplication.processEvents()
        assert window.minimumSize() == QSize(*MIN_WINDOW)
        bar_bottom = window.player_bar.mapTo(window, window.player_bar.rect().bottomLeft()).y()
        assert bar_bottom <= window.height()


def test_theme_switch_recolours_open_power_widgets_menus_and_tray_without_overlap(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    make_window: Any,
    theme_switch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def color_matches(pm: Any, active_scheme: Any, role: str) -> bool:
        img = pm.toImage()
        best, best_a = None, 0
        for x in range(img.width()):
            for y in range(img.height()):
                px = img.pixelColor(x, y)
                if px.alpha() > best_a:
                    best_a = px.alpha()
                    best = px
        if best is None:
            return False
        exp = color(active_scheme, role)
        return (
            abs(best.red() - exp.red()) <= 2
            and abs(best.green() - exp.green()) <= 2
            and abs(best.blue() - exp.blue()) <= 2
        )

    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    theme_switch(Theme.DARK)
    win: MainWindow = make_window()
    tray = win.tray
    assert tray is not None
    _set_power(qtbot, core, bridge, PowerState(can_shutdown=True, shutdown_after_current=True))
    win.open_shutdown_confirm()
    dlg = win.shutdown_dialog
    assert dlg is not None
    qtbot.waitExposed(dlg)
    win.file_menu.show()
    QApplication.processEvents()

    for setting, scheme in ((Theme.LIGHT, "light"), (Theme.DARK, "dark")):
        theme_switch(setting)
        QApplication.processEvents()
        assert color_matches(win.power_banner.icon.pixmap(), scheme, "warn")
        assert color_matches(dlg.icon.pixmap(), scheme, "danger")
        assert color_matches(
            win.shutdown_after_action.icon().pixmap(
                QSize(24, 24), QIcon.Mode.Normal, QIcon.State.On
            ),
            scheme,
            "accent-text",
        )
        assert color_matches(win.shutdown_now_action.icon().pixmap(QSize(24, 24)), scheme, "danger")
        assert color_matches(
            tray.shutdown_after_action.icon().pixmap(
                QSize(24, 24), QIcon.Mode.Normal, QIcon.State.On
            ),
            scheme,
            "accent-text",
        )
        assert color_matches(
            tray.shutdown_now_action.icon().pixmap(QSize(24, 24)), scheme, "danger"
        )

        # StyledMenu danger text recolours cleanly and checked QMenu::icon:checked has zero overlap
        img = win.file_menu.grab().toImage()
        r_now = win.file_menu.actionGeometry(win.shutdown_now_action)
        exp_danger = color(scheme, "danger")
        danger_px = sum(
            1
            for x in range(r_now.left() + 40, r_now.right())
            for y in range(r_now.top(), r_now.bottom())
            if abs(img.pixelColor(x, y).red() - exp_danger.red()) <= 35
            and abs(img.pixelColor(x, y).green() - exp_danger.green()) <= 35
            and abs(img.pixelColor(x, y).blue() - exp_danger.blue()) <= 35
        )
        assert danger_px > 20

        r_chk = win.file_menu.actionGeometry(win.shutdown_after_action)
        exp_accent = color(scheme, "accent-text")
        accent_xs = [
            x
            for x in range(r_chk.left(), r_chk.right())
            for y in range(r_chk.top(), r_chk.bottom())
            if abs(img.pixelColor(x, y).red() - exp_accent.red()) <= 35
            and abs(img.pixelColor(x, y).green() - exp_accent.green()) <= 35
            and abs(img.pixelColor(x, y).blue() - exp_accent.blue()) <= 35
        ]
        assert accent_xs and max(accent_xs) < r_chk.left() + 36

    win.file_menu.hide()
    dlg.reject()
    qtbot.waitUntil(lambda: win.shutdown_dialog is None)


def test_every_desktop_menu_action_carries_a_lucide_icon(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    window.track_menus.fill(TRACKS, enabled=True, force=True)
    window.device_menu.fill(
        Snapshot(
            devices=DeviceState(
                (
                    DeviceSummary("d1", "TV", "Chromecast", "cast"),
                    DeviceSummary("d2", "Group", "Audio Group", "group"),
                ),
                "d1",
            )
        ),
        searching=True,
    )
    push(
        qtbot,
        core,
        bridge,
        playlist_snap(
            info("p1", 3),
            active="p1",
            current="i0",
            state=PlayerState.PLAYING,
            mode=PlayMode.DIRECT,
        ),
    )
    select_rows(window.playlist_view, 0)
    window.queue_view.list.selectionModel().select(
        window.queue_view.model.index(0),
        window.queue_view.list.selectionModel().SelectionFlag.ClearAndSelect,
    )

    view_menu = _find_action(window.overflow_menu, "View").menu()
    assert view_menu is not None
    now_playing_menu = _find_action(view_menu, "Now playing").menu()
    assert now_playing_menu is not None
    tools_menu = _find_action(window.overflow_menu, "Tools").menu()
    assert tools_menu is not None

    menus = [
        window.overflow_menu,
        window.file_menu,
        window.add_menu,
        window.track_menus.subtitles,
        window.track_menus.audio,
        view_menu,
        now_playing_menu,
        tools_menu,
        window.device_menu,
        window.playlist_view.sort_menu,
        window.playlist_view.remove_menu,
        window.playlist_view.fill_switcher_menu(),
        window.playlist_view.row_menu(),
        window.queue_view.row_menu(),
    ]
    for menu in menus:
        for act in menu.actions():
            if act.isSeparator() or isinstance(act, QWidgetAction):
                continue
            assert act.property("ccIconName"), f"missing ccIconName on {act.text()!r}"
            assert not act.icon().isNull(), f"null QIcon on {act.text()!r}"
