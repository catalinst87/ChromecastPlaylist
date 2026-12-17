# ruff: noqa: F401, F811
"""Desktop main window: shell, devices, banners, F10, takeover, reconnect, profiling (M6.3-M9.6)."""

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, QRect, QSettings, Qt
from PySide6.QtGui import QGuiApplication, QMouseEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QMessageBox,
    QPushButton,
    QStyleOptionViewItem,
    QWidget,
)

from chromecastplaylist.core import profile_probe
from chromecastplaylist.core.cast_adapter import ConnectionEvent, ConnectionState, DiscoveryKind
from chromecastplaylist.core.commands import (
    AddManualDevice,
    Command,
    Play,
    PlayItem,
    Reload,
    RemoveItems,
    RemoveManualDevice,
    SelectDevice,
    SetProfileOverride,
)
from chromecastplaylist.core.device_profile import CLIPS
from chromecastplaylist.core.errors import USER_TEXT, CastConnectError, user_text
from chromecastplaylist.core.events import (
    DevicesChanged,
    DeviceState,
    DeviceSummary,
    ErrorOccurred,
    PlayerState,
    Snapshot,
    StateChanged,
)
from chromecastplaylist.core.settings import Theme, UiStyle
from chromecastplaylist.ui import derived, icons
from chromecastplaylist.ui import main_window as main_window_mod
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.derived import DeviceStatus, UiMemory
from chromecastplaylist.ui.devices import DevicePill, status_text
from chromecastplaylist.ui.main_window import MainWindow, NowPlayingLayout, tip_with_key
from chromecastplaylist.ui.notices import RECONNECTING, Target, error_actions, error_hint
from chromecastplaylist.ui.playlist import row_rects
from chromecastplaylist.ui.sidebar import View
from chromecastplaylist.ui.theme import apply_theme, current_style, set_current_style
from helpers.service import NAME, Rig, media, rig
from helpers.service import Core as ServiceCore
from helpers.ui import (  # type: ignore[import-not-found]
    Clock,
    Core,
    _playing,
    _resume_buttons,
    _row_play_on,
    _shown,
    announce,
    bridge,
    click_action,
    clock,
    core,
    device,
    fast,
    make_window,
    menu_texts,
    sent,
    show,
    slow,
    ui_settings,
    window,
)

pytestmark = pytest.mark.gui


# ----------------------------------------------------------------------
# M6.3: main window shell, now-playing layout toggle, device pill/popup/Devices view, banner
# actions. Real CoreService with FakeDiscovery/FakeCastAdapter; no device.

HOST = "192.0.2.10"  # documentation address


def menu_action(win: MainWindow, text: str) -> Any:
    return next(a for a in win.device_menu.actions() if a.text().startswith(text))


# ---- M6.3.1 shell ----------------------------------------------------------------------------


def test_sidebar_switches_views(window: MainWindow) -> None:
    assert window.stack.currentIndex() == View.PLAYLIST
    for view in View:
        window.sidebar.buttons[view].click()
        assert window.stack.currentIndex() == view and window.sidebar.current() is view
    assert window.stack.currentWidget() is window.stack.widget(View.SETTINGS)
    window.sidebar.select(View.DEVICES)
    assert window.stack.currentWidget() is window.devices_view


def test_settings_install_row_shows_the_data_dir_copy_of_the_extension(
    window: MainWindow,
) -> None:
    """FT2.9: Settings > Web stream > Install shows data_dir()/extension, copied from the
    shipped extension when the tab is shown (XDG_DATA_HOME is a temp dir in tests)."""
    from chromecastplaylist.core import paths
    from chromecastplaylist.ui.settings_view import WEB_STREAM_TAB

    target = paths.data_dir() / "extension"
    window.sidebar.select(View.SETTINGS)
    window.settings_view.tabs.setCurrentIndex(WEB_STREAM_TAB)
    assert window.settings_view.extension_path.text() == str(target)
    assert (target / "manifest.json").is_file() and (target / "help.html").is_file()
    assert window.settings_view.extension_copy.isEnabled()


def test_regions_carry_the_spec_object_names(window: MainWindow) -> None:
    assert window.sidebar.objectName() == "Sidebar"
    assert window.content.objectName() == "Content"
    assert window.player_bar.objectName() == "PlayerBar"
    assert window.panel.objectName() == "NowPlayingPanel"
    assert window.windowTitle() == "ChromecastPlaylist"
    assert window.width() == 1100 and not window.narrow


def test_narrow_window_turns_the_sidebar_into_a_rail(qtbot: Any, window: MainWindow) -> None:
    window.resize(800, 600)
    qtbot.waitUntil(lambda: window.narrow)
    assert window.sidebar.width() == 64
    button = window.sidebar.buttons[View.QUEUE]
    assert button.text() == "" and button.toolTip() == "Queue"
    assert button.accessibleName().startswith("Queue")
    assert not window.sidebar.brand.isVisible()
    assert window.add_button.text() == "" and window.add_button.accessibleName() == "Add"
    window.resize(1100, 700)
    qtbot.waitUntil(lambda: not window.narrow)
    assert window.sidebar.width() == 208 and button.text() == "Queue"


def test_overlay_opens_and_closes(qtbot: Any, window: MainWindow) -> None:
    from chromecastplaylist.ui.main_window import OVERLAY_EMPTY_HEIGHT

    assert window.effective_layout is NowPlayingLayout.OVERLAY
    assert window.expand_button.isVisible() and not window.panel.isVisible()
    window.expand_button.click()
    assert window.overlay_open()
    assert window.panel.parent() is window.content and window.panel.height() == OVERLAY_EMPTY_HEIGHT
    window.collapse_button.click()
    assert not window.overlay_open()
    window.toggle_overlay()
    qtbot.keyClick(window, Qt.Key.Key_Escape)
    assert not window.overlay_open()


@pytest.mark.parametrize(
    ("choice", "orientation", "minimum"),
    [
        (NowPlayingLayout.BESIDE, Qt.Orientation.Horizontal, (256, 0)),
        (NowPlayingLayout.BELOW, Qt.Orientation.Vertical, (0, 176)),
    ],
)
def test_layout_toggle_puts_the_panel_in_the_splitter(
    qtbot: Any,
    window: MainWindow,
    ui_settings: QSettings,
    choice: NowPlayingLayout,
    orientation: Qt.Orientation,
    minimum: tuple[int, int],
) -> None:
    window.layout_actions[choice].trigger()
    assert window.layout_choice is choice and window.effective_layout is choice
    assert window.splitter.indexOf(window.panel) == 1
    assert window.splitter.orientation() == orientation
    assert (window.panel.minimumWidth(), window.panel.minimumHeight()) == minimum
    assert window.panel.isVisible() and not window.expand_button.isVisible()
    default = 288 if choice is NowPlayingLayout.BESIDE else 196
    qtbot.waitUntil(lambda: window.splitter.sizes()[1] == default)
    assert ui_settings.value("nowPlaying/layout") == choice.value
    window.layout_actions[NowPlayingLayout.OVERLAY].trigger()
    assert window.splitter.indexOf(window.panel) == -1 and not window.panel.isVisible()
    assert window.expand_button.isVisible()


def test_beside_falls_back_to_overlay_when_narrow(qtbot: Any, window: MainWindow) -> None:
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.resize(800, 600)
    qtbot.waitUntil(lambda: window.narrow)
    assert window.layout_choice is NowPlayingLayout.BESIDE
    assert window.effective_layout is NowPlayingLayout.OVERLAY
    assert window.layout_actions[NowPlayingLayout.BESIDE].isChecked()
    window.resize(1100, 700)
    qtbot.waitUntil(lambda: window.effective_layout is NowPlayingLayout.BESIDE)
    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    window.resize(800, 600)
    qtbot.waitUntil(lambda: window.narrow)
    assert window.effective_layout is NowPlayingLayout.BELOW  # Below works at any width


def test_choice_and_splitter_sizes_are_remembered(
    qtbot: Any, window: MainWindow, make_window: Callable[[], MainWindow], ui_settings: QSettings
) -> None:
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    qtbot.waitUntil(lambda: window.splitter.sizes()[1] == 288)
    window.splitter.moveSplitter(window.splitter.width() - 420, 1)
    moved = window.splitter.sizes()
    assert moved[1] != 288
    assert [int(v) for v in ui_settings.value("nowPlaying/sizes/beside")] == moved
    window.close()
    again = make_window()
    assert again.layout_choice is NowPlayingLayout.BESIDE
    assert again.layout_actions[NowPlayingLayout.BESIDE].isChecked()
    qtbot.waitUntil(lambda: again.splitter.sizes()[1] == moved[1])


@pytest.mark.parametrize(
    ("layout", "sizes"), [("sideways", None), (NowPlayingLayout.BESIDE.value, ["a", "b"])]
)
def test_broken_stored_layout_values_fall_back(
    qtbot: Any,
    make_window: Callable[[], MainWindow],
    ui_settings: QSettings,
    layout: str,
    sizes: Any,
) -> None:
    ui_settings.setValue("nowPlaying/layout", layout)
    if sizes is not None:
        ui_settings.setValue("nowPlaying/sizes/beside", sizes)
    win = make_window()
    if layout == "sideways":
        assert win.layout_choice is NowPlayingLayout.OVERLAY
    else:
        qtbot.waitUntil(lambda: win.splitter.sizes()[1] == 288)


@pytest.mark.parametrize("theme", [Theme.DARK, Theme.LIGHT])
def test_icons_follow_the_theme(qtbot: Any, window: MainWindow, theme: Theme) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    scheme = apply_theme(app, theme)
    try:
        assert icons.current_scheme() == scheme
        qtbot.waitUntil(
            lambda: window.search_button.icon().cacheKey() == icons.icon("search").cacheKey()
        )
    finally:
        app.setStyleSheet("")
        app.setPalette(app.style().standardPalette())


@pytest.mark.parametrize("theme", [Theme.DARK, Theme.LIGHT])
def test_same_scheme_ui_style_switch_refreshes_surfaces_on_style_change(
    qtbot: Any,
    window: MainWindow,
    theme: Theme,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    prev_sheet, prev_palette, prev_style = app.styleSheet(), app.palette(), current_style()
    try:
        apply_theme(app, theme, UiStyle.DEFAULT)
        window.toggle_overlay()
        window.toast.show_message("Switched")
        qtbot.wait(20)

        calls: dict[str, list[UiStyle]] = {
            "backdrop": [],
            "panel_shadow": [],
            "toast": [],
            "contact": [],
            "sidebar": [],
            "playlist": [],
            "queue": [],
            "style_event": [],
        }

        def wrap(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
            def wrapped(*args: Any, **kwargs: Any) -> Any:
                calls[name].append(current_style())
                return fn(*args, **kwargs)

            return wrapped

        monkeypatch.setattr(window.backdrop, "refresh", wrap("backdrop", window.backdrop.refresh))
        monkeypatch.setattr(
            window.panel_shadow, "refresh", wrap("panel_shadow", window.panel_shadow.refresh)
        )
        monkeypatch.setattr(
            window.toast, "refresh_shadow", wrap("toast", window.toast.refresh_shadow)
        )
        monkeypatch.setattr(
            main_window_mod,
            "refresh_contact_shadows",
            wrap("contact", main_window_mod.refresh_contact_shadows),
        )
        monkeypatch.setattr(window.sidebar, "update", wrap("sidebar", window.sidebar.update))
        monkeypatch.setattr(
            window.playlist_view.list.viewport(),
            "update",
            wrap("playlist", window.playlist_view.list.viewport().update),
        )
        monkeypatch.setattr(
            window.queue_view.list.viewport(),
            "update",
            wrap("queue", window.queue_view.list.viewport().update),
        )
        orig_change = window.changeEvent

        def spy_change(event: QEvent) -> None:
            if event.type() is QEvent.Type.StyleChange:
                calls["style_event"].append(current_style())
            orig_change(event)

        monkeypatch.setattr(window, "changeEvent", spy_change)

        # Same-scheme switch Default -> Glass: palette is identical; StyleChange refreshes surfaces.
        apply_theme(app, theme, UiStyle.GLASS)
        qtbot.wait(20)
        assert current_style() is UiStyle.GLASS
        assert 1 <= len(calls["style_event"]) <= 4  # bounded: no StyleChange recursion
        for key in ("backdrop", "panel_shadow", "toast", "contact", "sidebar", "playlist", "queue"):
            assert UiStyle.GLASS in calls[key], key

        for bucket in calls.values():
            bucket.clear()

        # Switch back Glass -> Default within the same colour scheme.
        apply_theme(app, theme, UiStyle.DEFAULT)
        qtbot.wait(20)
        assert current_style() is UiStyle.DEFAULT
        assert 1 <= len(calls["style_event"]) <= 4
        for key in ("backdrop", "panel_shadow", "toast", "contact", "sidebar", "playlist", "queue"):
            assert UiStyle.DEFAULT in calls[key], key
    finally:
        set_current_style(prev_style)
        app.setPalette(prev_palette)
        app.setStyleSheet(prev_sheet)


# ---- M6.3.2 device pill, popup, Devices view -------------------------------------------------


def test_devices_appear_and_disappear_in_the_picker(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    window.open_device_menu()
    assert window.device_menu.isVisible()
    assert "Searching..." in menu_texts(window)
    tv, bedroom = device(), device("Bedroom", "")
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    assert menu_texts(window)[0] == "Living Room TV\tChromecast Ultra"  # live while open
    assert tv.uuid in window.devices_view.cards
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, bedroom)
    assert "Bedroom" in menu_texts(window)
    assert set(window.devices_view.cards) == {tv.uuid, bedroom.uuid}
    announce(qtbot, core, bridge, DiscoveryKind.REMOVED, tv)
    assert not any(t.startswith("Living Room TV") for t in menu_texts(window))
    assert set(window.devices_view.cards) == {bedroom.uuid}
    window.device_menu.close()


def test_pill_shows_searching_then_the_count(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, clock: Clock
) -> None:
    assert window.pill.name.text() == "Choose a device"
    assert window.pill.status.text() == "Searching..." and window.searching_line.isVisible()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, device())
    assert window.pill.status.text() == "Searching..."  # still within 10 s of the start
    clock.now += 11
    window._discovery_timer.timeout.emit()
    assert window.pill.status.text() == "1 found" and not window.searching_line.isVisible()
    assert window.pill.accessibleName() == "Device: Choose a device, 1 found"
    window.open_device_menu()  # opening the popup searches again for 10 s
    assert window.pill.status.text() == "Searching..."
    window.device_menu.close()


def test_searching_line_stops_on_connect_and_stays_off_after_disconnect(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    """M11.26.1: the indeterminate line under the pill stops once connected (within the 10 s
    window too), stays off when discovery drops the connected device, and after a disconnect."""
    tv = device()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    window.open_device_menu()  # restarts the 10 s search window
    window.device_menu.close()
    assert window.searching_line.isVisible()
    bridge.dispatch(SelectDevice(tv.uuid))
    qtbot.waitUntil(lambda: bridge.snapshot.devices.selected == tv.uuid)
    qtbot.waitUntil(lambda: bridge.snapshot.state is PlayerState.IDLE)
    assert not window.searching_line.isVisible()
    assert window.pill.status.text() != "Searching..."
    announce(qtbot, core, bridge, DiscoveryKind.REMOVED, tv)  # mDNS drops it, still connected
    assert not window.searching_line.isVisible()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    bridge.dispatch(SelectDevice(None))
    qtbot.waitUntil(lambda: bridge.snapshot.devices.selected is None)
    assert not window.searching_line.isVisible()
    assert window.pill.status.text() == "1 found"
    window.open_device_menu()  # opening the popup searches again
    assert window.searching_line.isVisible()
    window.device_menu.close()


def test_searching_line_stops_on_connect_failure(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    """M11.26.1: FakeCastAdapter refuses the connect; the search window ends at the error."""
    tv = device()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    assert window.searching_line.isVisible()
    core.service._adapter.connect_error = CastConnectError("unreachable")  # type: ignore[attr-defined]
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000):
        bridge.dispatch(SelectDevice(tv.uuid))
    assert bridge.snapshot.devices.selected is None
    assert not window.searching_line.isVisible()
    assert window.pill.status.text() == "1 found"


def test_searching_line_stops_when_an_attempt_reports_connecting(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    """M11.26.1: the real adapter reports CONNECTING, then the attempt fails (DISCONNECTED)."""
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, device())
    assert window.searching_line.isVisible()
    for state in (PlayerState.CONNECTING, PlayerState.DISCONNECTED):
        with qtbot.waitSignal(bridge.stateChanged, timeout=5000):
            core.emit(StateChanged(state))
        assert not window.searching_line.isVisible()


def test_searching_line_unrelated_error_keeps_the_search_window(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    """M11.26.1 tester: only a connect attempt or a network error ends the 10 s window."""
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, device())
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000):
        core.emit(ErrorOccurred("media_not_found", "x"))
    assert window.searching_line.isVisible()
    assert window.pill.status.text() == "Searching..."


def test_searching_line_still_runs_while_nothing_is_found(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, clock: Clock
) -> None:
    """M11.26.1 tester: real discovery before any choice keeps the line, also after 10 s, and
    a failed connect followed by the device vanishing searches again."""
    clock.now += 60
    window._discovery_timer.timeout.emit()
    assert window.searching_line.isVisible() and window.pill.status.text() == "Searching..."
    tv = device()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    assert not window.searching_line.isVisible()  # window long over: "1 found"
    core.service._adapter.connect_error = CastConnectError("unreachable")  # type: ignore[attr-defined]
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000):
        bridge.dispatch(SelectDevice(tv.uuid))
    assert not window.searching_line.isVisible()
    announce(qtbot, core, bridge, DiscoveryKind.REMOVED, tv)
    assert window.searching_line.isVisible() and window.pill.status.text() == "Searching..."


def test_searching_line_off_across_snapshot_replace_mid_connect(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, device())
    assert window.searching_line.isVisible()
    with qtbot.waitSignal(bridge.stateChanged, timeout=5000):
        core.emit(StateChanged(PlayerState.CONNECTING))
    bridge.snapshotReplaced.emit(bridge.snapshot)
    assert not window.searching_line.isVisible()


def test_searching_line_stays_off_through_a_reconnect(qtbot: Any, slow: ServiceCore) -> None:
    """M11.26.1 tester: socket loss while playing (M8.7) never brings the line back."""
    win = _playing(qtbot, slow)
    assert not win.searching_line.isVisible()
    seen: list[bool] = []
    win.bridge.stateChanged.connect(lambda _v: seen.append(win.searching_line.isVisible()))
    win.bridge.devicesChanged.connect(lambda _v: seen.append(win.searching_line.isVisible()))
    win.open_device_menu()  # the popup while connected: no search either
    assert not win.searching_line.isVisible()
    assert "Searching..." not in menu_texts(win)
    win.device_menu.close()
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    assert not win.searching_line.isVisible()
    slow.on_loop(slow.adapter.simulate_reconnect)
    qtbot.waitUntil(lambda: win.banner.isHidden(), timeout=5000)
    assert not win.searching_line.isVisible()
    assert seen and not any(seen)


def test_choosing_a_device_from_the_popup(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    window: MainWindow,
    sent: list[Command],
) -> None:
    tv = device()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    window.pill.clicked.emit()
    menu_action(window, "Living Room TV").trigger()
    assert sent == [SelectDevice(tv.uuid)]
    qtbot.waitUntil(lambda: window.pill.status.text() == "Chromecast Ultra - Connected")
    assert window.pill.name.text() == "Living Room TV"
    assert not window.sidebar.devices_dot.isVisibleTo(window)
    action = menu_action(window, "Living Room TV")
    assert action.isChecked()
    action.trigger()  # the selected one again: nothing sent
    menu_action(window, "Disconnect").trigger()
    assert sent == [SelectDevice(tv.uuid), SelectDevice(None)]
    qtbot.waitUntil(lambda: window.pill.name.text() == "Choose a device")
    assert window.sidebar.devices_dot.isVisibleTo(window)
    window.device_menu.close()


def test_popup_links_go_to_the_devices_view(window: MainWindow) -> None:
    window.open_device_menu()
    assert "Disconnect" not in menu_texts(window)
    menu_action(window, "Manage devices").trigger()
    assert window.sidebar.current() is View.DEVICES
    window.sidebar.select(View.PLAYLIST)
    menu_action(window, "Enter IP address...").trigger()
    assert window.sidebar.current() is View.DEVICES
    assert window.focusWidget() is window.devices_view.ip_field
    window.device_menu.close()


def test_use_this_device_and_profile_override(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    tv = device()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    card = window.devices_view.cards[tv.uuid]
    card.findChild(QPushButton, "use").click()
    assert sent == [SelectDevice(tv.uuid)]
    qtbot.waitUntil(
        lambda: (
            bridge.snapshot.state is PlayerState.IDLE
            and window.devices_view.cards[tv.uuid].findChild(QLabel, "use").text() == "In use"
        )
    )
    box = window.devices_view.cards[tv.uuid].findChild(QComboBox)
    assert box.itemText(0) == "Auto" and box.itemData(0) is None
    profile = bridge.snapshot.devices.profiles[1]
    box.activated.emit(box.findData(profile.id))
    assert sent[-1] == SetProfileOverride(tv.uuid, profile.id)
    qtbot.waitUntil(lambda: bridge.snapshot.devices.available[0].profile_override == profile.id)
    box = window.devices_view.cards[tv.uuid].findChild(QComboBox)
    assert box.currentData() == profile.id  # re-rendered from the snapshot
    box.activated.emit(0)
    assert sent[-1] == SetProfileOverride(tv.uuid, None)


@pytest.mark.parametrize("text", ["", "living-room.local", "192.0.2", "0.0.0.0", "fe80::1%eth0"])  # noqa: S104
def test_invalid_ip_is_rejected_locally(window: MainWindow, sent: list[Command], text: str) -> None:
    view = window.devices_view
    window.sidebar.select(View.DEVICES)
    view.ip_field.setText(text)
    view.add_button.click()
    assert sent == []
    assert view.ip_field.property("invalid") == "true"
    assert view.ip_error.isVisible() and view.ip_error.text() == user_text("manual_host_invalid")
    view.ip_field.textEdited.emit("1")
    assert view.ip_field.property("invalid") == "false" and not view.ip_error.isVisible()


def test_manual_address_add_shows_offline_then_remove(
    qtbot: Any, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    view = window.devices_view
    window.sidebar.select(View.DEVICES)
    view.ip_field.setText(f"  {HOST} ")
    qtbot.keyClick(view.ip_field, Qt.Key.Key_Return)
    assert sent == [AddManualDevice(HOST)] and view.ip_field.text() == ""
    qtbot.waitUntil(lambda: HOST in view.manual_rows)
    state = view.manual_rows[HOST].findChild(QLabel, "state")
    assert state.text() == "Not answering"
    view.manual_rows[HOST].findChild(QPushButton).click()
    assert sent[-1] == RemoveManualDevice(HOST)
    qtbot.waitUntil(lambda: HOST not in view.manual_rows)


def test_manual_host_invalid_from_the_core_shows_under_the_field(
    qtbot: Any, core: Core, window: MainWindow
) -> None:
    window.sidebar.select(View.DEVICES)
    core.emit(ErrorOccurred("manual_host_invalid"))
    qtbot.waitUntil(lambda: window.devices_view.ip_error.isVisible())
    assert not window.banner.isVisible()
    window.sidebar.select(View.PLAYLIST)  # elsewhere it is a banner
    core.emit(ErrorOccurred("manual_host_invalid"))
    qtbot.waitUntil(lambda: window.banner.code == "manual_host_invalid")


def _snapshot(state: PlayerState, *, selected: bool = True) -> Snapshot:
    summary = DeviceSummary("d1", "Kitchen", "Nest Hub", "cast")
    return Snapshot(state=state, devices=DeviceState((summary,), "d1" if selected else None))


@pytest.mark.parametrize(
    ("state", "selected", "name", "text", "dot"),
    [
        (PlayerState.IDLE, True, "Kitchen", "Nest Hub - Connected", "dot"),
        (PlayerState.CONNECTING, True, "Kitchen", "Connecting...", "dot"),
        (PlayerState.DISCONNECTED, True, "Kitchen", "Not reachable", "dot"),
        (PlayerState.IDLE, False, "Choose a device", "1 found", "dot-hollow"),
    ],
)
def test_pill_status_texts(
    qtbot: Any,
    state: PlayerState,
    selected: bool,
    name: str,
    text: str,
    dot: str,
) -> None:
    pill = DevicePill()
    qtbot.addWidget(pill)
    pill.show_snapshot(_snapshot(state, selected=selected), searching=False)
    assert (pill.name.text(), pill.status.text()) == (name, text)
    assert pill.dot.property("ccIconName") == dot
    assert pill.accessibleName() == f"Device: {name}, {text}"


def test_reconnecting_status_text() -> None:
    assert status_text(DeviceStatus.RECONNECTING, Snapshot()) == "Reconnecting..."


def test_pill_opens_with_keyboard_and_click(qtbot: Any, window: MainWindow) -> None:
    with qtbot.waitSignal(window.pill.clicked, timeout=1000):
        qtbot.keyClick(window.pill, Qt.Key.Key_Space)
    with qtbot.waitSignal(window.pill.clicked, timeout=1000):
        qtbot.mouseClick(window.pill, Qt.MouseButton.LeftButton)
    window.device_menu.close()


# ---- M6.3.3 banner actions -------------------------------------------------------------------


def labels(window: MainWindow) -> list[str]:
    return [b.text() for b in window.banner.action_buttons]


MEDIA_CODES = [
    "media_not_found",
    "media_unreadable",
    "probe_failed",
    "probe_timeout",
    "no_media_streams",
    "transcode_bad_input",
]


@pytest.mark.parametrize("code", MEDIA_CODES)
def test_remove_item_action(
    qtbot: Any, core: Core, window: MainWindow, sent: list[Command], code: str
) -> None:
    show(qtbot, core, window, code, "item-7")
    assert labels(window) == ["Remove item"]
    click_action(window, "Remove item")
    assert sent == [RemoveItems(("item-7",))]


def test_remove_item_needs_an_item(qtbot: Any, core: Core, window: MainWindow) -> None:
    show(qtbot, core, window, "media_not_found")
    assert labels(window) == []


@pytest.mark.parametrize(
    "code",
    [
        "ffmpeg_missing",
        "ffmpeg_unavailable",
        "ffmpeg_unusable",
        "ffmpeg_too_old",
        "no_free_port",
        "port_range_invalid",
        "interface_override_invalid",
        "local_address_invalid",
    ],
)
def test_open_settings_action(
    qtbot: Any, core: Core, window: MainWindow, sent: list[Command], code: str
) -> None:
    show(qtbot, core, window, code)
    assert labels(window) == ["Open Settings"]
    click_action(window, "Open Settings")
    assert window.sidebar.current() is View.SETTINGS and sent == []


@pytest.mark.parametrize(
    "code",
    [
        "transcode_failed",
        "transcode_encoder_missing",
        "transcode_filter_missing",
        "transcode_disk_full",
        "transcode_plan_unsupported",
    ],
)
def test_transcode_retry_and_settings(
    qtbot: Any, core: Core, window: MainWindow, sent: list[Command], code: str
) -> None:
    show(qtbot, core, window, code)
    assert labels(window) == ["Retry", "Settings"]
    click_action(window, "Retry")
    assert sent == [Reload()]
    click_action(window, "Settings")
    assert window.sidebar.current() is View.SETTINGS


@pytest.mark.parametrize("code", ["cast_command_failed", "cast_error", "cast_playback_failed"])
def test_cast_retry_reloads(
    qtbot: Any, core: Core, window: MainWindow, sent: list[Command], code: str
) -> None:
    show(qtbot, core, window, code)
    assert labels(window) == ["Retry"]
    click_action(window, "Retry")
    assert sent == [Reload()]


NETWORK_CODES = [
    "cast_connect_failed",
    "cast_timeout",
    "cast_not_connected",
    "device_not_found",
    "no_route_to_device",
    "network_error",
]


@pytest.mark.parametrize("code", NETWORK_CODES)
def test_network_retry_selects_the_device_again(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, code: str
) -> None:
    tv = device()
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, tv)
    bridge.dispatch(SelectDevice(tv.uuid))
    qtbot.waitUntil(lambda: bridge.snapshot.devices.selected == tv.uuid)
    got: list[Command] = []
    real = bridge.dispatch
    bridge.dispatch = lambda c: (got.append(c), real(c))[1]  # type: ignore[method-assign]
    show(qtbot, core, window, code)
    assert labels(window) == ["Retry", "Choose device"]
    click_action(window, "Retry")
    assert got == [SelectDevice(tv.uuid)]
    click_action(window, "Choose device")
    assert window.device_menu.isVisible()
    window.device_menu.close()


def test_network_error_without_a_device_offers_choose_only(
    qtbot: Any, core: Core, window: MainWindow
) -> None:
    show(qtbot, core, window, "network_error")
    assert labels(window) == ["Choose device"]
    click_action(window, "Choose device")
    assert window.device_menu.isVisible()
    window.device_menu.close()


def test_takeover_banner_take_control_back(
    qtbot: Any, core: Core, window: MainWindow, sent: list[Command]
) -> None:
    show(qtbot, core, window, "cast_taken_over")
    banner = window.banner
    assert banner.property("banner") == "warn" and banner.icon.property("ccIconName") == "cast"
    assert banner.message.text() == user_text("cast_taken_over")
    assert labels(window) == ["Take control back"] and not banner.details_button.isVisible()
    click_action(window, "Take control back")
    assert sent == [Play()]
    core.emit(StateChanged(PlayerState.BUFFERING))  # does not end the takeover
    core.emit(StateChanged(PlayerState.PLAYING))
    qtbot.waitUntil(lambda: not banner.isVisible())


def test_device_lost_banner_actions(
    qtbot: Any, core: Core, window: MainWindow, sent: list[Command]
) -> None:
    show(qtbot, core, window, "cast_device_lost")
    banner = window.banner
    assert banner.property("banner") == "danger"
    assert banner.icon.property("ccIconName") == "wifi-off"
    assert labels(window) == ["Play again", "Choose device"]
    click_action(window, "Play again")
    assert sent == [Play()]
    click_action(window, "Choose device")
    assert window.device_menu.isVisible()
    window.device_menu.close()
    core.emit(StateChanged(PlayerState.LOADING))
    qtbot.waitUntil(lambda: not banner.isVisible())


def test_other_errors_are_not_cleared_by_state_changes(
    qtbot: Any, core: Core, window: MainWindow
) -> None:
    show(qtbot, core, window, "transcode_failed")
    core.emit(StateChanged(PlayerState.PLAYING))
    core.emit(DevicesChanged(DeviceState()))
    qtbot.wait(100)
    assert window.banner.code == "transcode_failed" and window.banner.isVisible()


def test_details_copy_puts_the_code_on_the_clipboard(
    qtbot: Any, core: Core, window: MainWindow
) -> None:
    show(qtbot, core, window, "store_error")
    banner = window.banner
    assert not banner.copy_button.isVisible()
    banner.details_button.click()
    assert banner.copy_button.isVisible()
    banner.copy_button.click()
    assert QGuiApplication.clipboard().text() == "Error code: store_error"


def test_a_newer_error_replaces_the_actions(qtbot: Any, core: Core, window: MainWindow) -> None:
    show(qtbot, core, window, "transcode_failed")
    show(qtbot, core, window, "media_not_found", "i1")
    assert labels(window) == ["Remove item"]
    assert window.banner.icon.property("ccIconName") == "triangle-alert"


@pytest.mark.parametrize("code", [*USER_TEXT, "made_up_code"])
def test_every_code_has_known_actions(code: str) -> None:
    for action in error_actions(code, "i1", "d1"):
        assert action.label and isinstance(action.intent, Command | Target)
    if code.startswith(("playlist_", "folder_", "store_", "subtitle_")) or code in (
        "import_empty",
        "made_up_code",
        "nothing_loaded",
    ):
        assert error_actions(code, "i1", "d1") == ()


# ----------------------------------------------------------------------
# M6.3 tester break tests: churn while popup open, hostile IP input, garbage QSettings,
# banner sequencing, narrow fallback, main-thread only.


def test_churn_with_popup_open_and_selected_removed(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    window.open_device_menu()
    devs = [device(f"Dev{i}") for i in range(12)]
    for d in devs:
        announce(qtbot, core, bridge, DiscoveryKind.ADDED, d)
    window.sidebar.select(View.DEVICES)
    assert len(window.devices_view.cards) == 12
    bridge.dispatch(SelectDevice(devs[0].uuid))
    qtbot.waitUntil(lambda: bridge.snapshot.devices.selected == devs[0].uuid, timeout=5000)
    for d in devs:
        announce(qtbot, core, bridge, DiscoveryKind.REMOVED, d)
        qtbot.wait(5)
    assert not window.devices_view.cards
    assert window.pill.accessibleName()
    assert not any(t.startswith("Dev") for t in menu_texts(window))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "fe80::1%eth0",
        "::ffff:192.0.2.1",
        "[::1]:8009",
        "a b",
        "999.1.1.1",
        "x" * 300,
        "192.0.2.1\x00",
    ],
)
def test_hostile_ip_never_crashes(
    qtbot: Any, window: MainWindow, sent: list[Command], text: str
) -> None:
    window.sidebar.select(View.DEVICES)
    window.devices_view.ip_field.setText(text)
    window.devices_view.add_manual()
    qtbot.wait(50)
    adds = [c for c in sent if isinstance(c, AddManualDevice)]
    if not text.strip():
        assert not adds
    for c in adds:  # anything dispatched must be trimmed and NUL-free
        assert c.host == c.host.strip() and "\x00" not in c.host


def test_garbage_settings_do_not_crash(
    qtbot: Any, make_window: Callable[[], MainWindow], ui_settings: QSettings
) -> None:
    ui_settings.setValue("nowPlaying/layout", NowPlayingLayout.BELOW.value)
    ui_settings.setValue("nowPlaying/sizes/below", ["-5", "-9", "3"])
    win = make_window()
    qtbot.wait(100)
    assert all(s >= 0 for s in win.splitter.sizes())
    ui_settings.setValue("nowPlaying/layout", NowPlayingLayout.BESIDE.value)
    ui_settings.setValue("nowPlaying/sizes/beside", "oops")
    make_window()


def test_rapid_mode_switch_and_resize(qtbot: Any, window: MainWindow) -> None:
    for i in range(30):
        window.set_now_playing_layout(list(NowPlayingLayout)[i % 3])
        window.resize(900 if i % 2 else 1200, 700)
        qtbot.wait(2)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.resize(800, 600)
    qtbot.wait(50)
    assert all(s >= 0 for s in window.splitter.sizes())


def test_error_replaces_takeover_and_dismiss(qtbot: Any, core: Core, window: MainWindow) -> None:
    core.emit(ErrorOccurred("item_unplayable", "x"))
    qtbot.waitUntil(lambda: window.banner.isVisible())
    buttons = [b.text() for b in window.banner.findChildren(QPushButton) if b.isVisible()]
    assert buttons


def test_no_qt_calls_off_thread(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    seen: set[int] = set()
    orig = window.devices_view.show_snapshot

    def spy(*a: Any, **k: Any) -> Any:
        seen.add(threading.get_ident())
        return orig(*a, **k)

    window.devices_view.show_snapshot = spy  # type: ignore[method-assign]
    announce(qtbot, core, bridge, DiscoveryKind.ADDED, device("T"))
    qtbot.wait(50)
    assert seen <= {threading.main_thread().ident}


# ----------------------------------------------------------------------
# M6.14: F10 opens the overflow menu from any focus; a second F10 or Esc closes it.


def _key(qtbot: Any, key: Qt.Key) -> None:
    """Send a key to whatever has the keyboard now (the open menu, or the focus widget)."""
    target = QApplication.activePopupWidget() or QApplication.focusWidget()
    assert isinstance(target, QWidget)
    qtbot.keyClick(target, key)


def _focus_targets(window: MainWindow) -> list[QWidget]:
    window.sidebar.select(View.PLAYLIST)
    return [
        window.content,
        window.playlist_view,
        window.add_button,
        window.sidebar.buttons[View.QUEUE],
        window.pill,
    ]


@pytest.mark.parametrize("closer", [Qt.Key.Key_F10, Qt.Key.Key_Escape])
def test_f10_opens_and_f10_or_esc_closes(qtbot: Any, window: MainWindow, closer: Qt.Key) -> None:
    menu = window.overflow_menu
    for target in _focus_targets(window):
        target.setFocus(Qt.FocusReason.OtherFocusReason)
        qtbot.waitUntil(lambda t=target: QApplication.focusWidget() is t, timeout=2000)
        _key(qtbot, Qt.Key.Key_F10)
        qtbot.waitUntil(menu.isVisible, timeout=2000)
        assert QApplication.activePopupWidget() is menu
        # Opens under the overflow button.
        below = window.overflow_button.mapToGlobal(window.overflow_button.rect().bottomLeft())
        assert abs(menu.pos().y() - below.y()) <= 2
        _key(qtbot, closer)
        qtbot.waitUntil(lambda: not menu.isVisible(), timeout=2000)


def test_f10_from_a_submenu_closes_the_whole_menu(qtbot: Any, window: MainWindow) -> None:
    menu = window.overflow_menu
    _key(qtbot, Qt.Key.Key_F10)
    qtbot.waitUntil(menu.isVisible, timeout=2000)
    file_menu = menu.actions()[0].menu()
    _key(qtbot, Qt.Key.Key_Right)  # no active item yet: Down first, then Right opens File
    _key(qtbot, Qt.Key.Key_Down)
    _key(qtbot, Qt.Key.Key_Right)
    qtbot.waitUntil(lambda: file_menu.isVisible(), timeout=2000)
    _key(qtbot, Qt.Key.Key_F10)
    qtbot.waitUntil(lambda: not menu.isVisible() and not file_menu.isVisible(), timeout=2000)


def test_overflow_tooltip_names_f10(window: MainWindow) -> None:
    assert tip_with_key(window.overflow_button) == "More (F10)"


def test_f10_in_another_window_does_nothing(qtbot: Any, window: MainWindow) -> None:
    other = QWidget()
    qtbot.addWidget(other)
    other.show()
    other.activateWindow()
    qtbot.waitUntil(lambda: QApplication.activeWindow() is other, timeout=2000)
    qtbot.keyClick(other, Qt.Key.Key_F10)
    qtbot.wait(50)
    assert not window.overflow_menu.isVisible()


def _wait_menu(qtbot: Any, window: MainWindow) -> None:
    qtbot.waitUntil(window.overflow_menu.isVisible, timeout=2000)


def test_f10_opens_from_text_field(qtbot: Any, window: MainWindow) -> None:
    window.sidebar.select(View.SETTINGS)
    field = window.settings_view.subtitle_languages
    field.setFocus(Qt.FocusReason.OtherFocusReason)
    qtbot.waitUntil(lambda: QApplication.focusWidget() is field, timeout=2000)
    _key(qtbot, Qt.Key.Key_F10)
    _wait_menu(qtbot, window)
    assert field.text() == ""  # F10 typed nothing
    _key(qtbot, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not window.overflow_menu.isVisible(), timeout=2000)


def test_f10_with_another_popup_open_opens_nothing(qtbot: Any, window: MainWindow) -> None:
    window.add_menu.popup(window.add_button.mapToGlobal(window.add_button.rect().bottomLeft()))
    qtbot.waitUntil(window.add_menu.isVisible, timeout=2000)
    _key(qtbot, Qt.Key.Key_F10)
    qtbot.wait(100)
    assert not window.overflow_menu.isVisible()
    window.add_menu.close()
    qtbot.waitUntil(lambda: not window.add_menu.isVisible(), timeout=2000)
    window.pill.setFocus(Qt.FocusReason.OtherFocusReason)
    _key(qtbot, Qt.Key.Key_F10)
    _wait_menu(qtbot, window)


def test_f10_with_modal_dialog_opens_nothing(qtbot: Any, window: MainWindow) -> None:
    from PySide6.QtWidgets import QDialog

    dialog = QDialog(window)
    dialog.setModal(True)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(lambda: QApplication.activeWindow() is dialog, timeout=2000)
    qtbot.keyClick(dialog, Qt.Key.Key_F10)
    qtbot.wait(100)
    assert not window.overflow_menu.isVisible()
    dialog.close()


def test_f10_rapid_presses_end_consistent(qtbot: Any, window: MainWindow) -> None:
    for n in (1, 2, 3, 4, 5):
        _key(qtbot, Qt.Key.Key_F10)
        qtbot.wait(30)
        assert window.overflow_menu.isVisible() == (n % 2 == 1)
    window.overflow_menu.close()


def test_esc_closing_menu_does_not_fire_window_escape(qtbot: Any, window: MainWindow) -> None:
    window.banner.isVisible()  # probe only
    called: list[int] = []
    window._escape = lambda: called.append(1)  # type: ignore[method-assign]
    _key(qtbot, Qt.Key.Key_F10)
    _wait_menu(qtbot, window)
    _key(qtbot, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not window.overflow_menu.isVisible(), timeout=2000)
    assert called == []


def test_f10_after_clicking_overflow_button_closes(qtbot: Any, window: MainWindow) -> None:
    window.overflow_menu.popup(
        window.overflow_button.mapToGlobal(window.overflow_button.rect().bottomLeft())
    )
    _wait_menu(qtbot, window)
    _key(qtbot, Qt.Key.Key_F10)
    qtbot.waitUntil(lambda: not window.overflow_menu.isVisible(), timeout=2000)


def test_f10_in_fullscreen(qtbot: Any, window: MainWindow) -> None:
    window.showFullScreen()
    qtbot.waitUntil(lambda: QApplication.activeWindow() is window, timeout=2000)
    _key(qtbot, Qt.Key.Key_F10)
    _wait_menu(qtbot, window)
    _key(qtbot, Qt.Key.Key_F10)
    qtbot.waitUntil(lambda: not window.overflow_menu.isVisible(), timeout=2000)
    window.showNormal()


def test_f10_with_adhoc_popup_open_opens_nothing_then_esc_f10_opens(
    qtbot: Any, window: MainWindow
) -> None:
    from PySide6.QtWidgets import QMenu

    ctx = QMenu(window.playlist_view)
    ctx.addAction("x")
    ctx.popup(window.playlist_view.mapToGlobal(window.playlist_view.rect().center()))
    qtbot.waitUntil(ctx.isVisible, timeout=2000)
    _key(qtbot, Qt.Key.Key_F10)
    qtbot.wait(100)
    assert not window.overflow_menu.isVisible()
    _key(qtbot, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not ctx.isVisible(), timeout=2000)
    window.pill.setFocus(Qt.FocusReason.OtherFocusReason)
    _key(qtbot, Qt.Key.Key_F10)
    _wait_menu(qtbot, window)


# ----------------------------------------------------------------------
# M6.9.3 UI part: the banner says "The item is skipped." only when the core skipped a media
# error's item (spec 9.1).

SKIPPED = "The item is skipped."


@pytest.mark.parametrize(
    ("code", "skipped", "hint"),
    [
        ("media_not_found", True, SKIPPED),
        ("probe_timeout", True, SKIPPED),
        ("transcode_bad_input", True, SKIPPED),
        ("media_not_found", False, None),
        ("network_error", True, error_hint("network_error")),  # not a media code: own hint
    ],
)
def test_skipped_hint_through_the_bridge(
    qtbot: Any, core: Core, window: MainWindow, code: str, skipped: bool, hint: str | None
) -> None:
    core.emit(ErrorOccurred(code, "item-1", skipped=skipped))
    qtbot.waitUntil(lambda: window.banner.code == code and window.banner.isVisible())
    assert window.banner.hint.isVisibleTo(window.banner) == (hint is not None)
    assert window.banner.hint.text() == (hint or "")
    if code != "network_error":  # Remove item stays offered with or without the skip
        assert [b.text() for b in window.banner.action_buttons] == ["Remove item"]


def test_a_later_error_without_skip_clears_the_hint(
    qtbot: Any, core: Core, window: MainWindow
) -> None:
    core.emit(ErrorOccurred("media_not_found", "a", skipped=True))
    qtbot.waitUntil(lambda: window.banner.hint.text() == SKIPPED)
    core.emit(ErrorOccurred("media_unreadable", "b"))
    qtbot.waitUntil(lambda: window.banner.code == "media_unreadable")
    assert not window.banner.hint.isVisibleTo(window.banner)


# ----------------------------------------------------------------------
# M8.3.1: takeover, reconnecting and device lost in the desktop window, driven by scripted faults.
#
# A real ``CoreService`` with ``FakeCastAdapter`` (the M4.4 fault scripts) feeds a real
# ``MainWindow`` through the ``CoreBridge``; the banner, status line and player controls must follow
# desktop spec 5.0 / 5.7 / 5.10 / 6.


def _labels(win: MainWindow) -> list[str]:
    return [a.label for a in win.banner.banner_actions]


def test_takeover_banner_take_back_and_controls(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    slow.on_loop(slow.adapter.simulate_takeover)
    qtbot.waitUntil(lambda: _shown(win, "cast_taken_over"), timeout=5000)
    banner = win.banner
    assert banner.property("banner") == "warn"
    assert banner.message.full_text == user_text("cast_taken_over")
    assert _labels(win) == ["Take control back"]
    assert banner.details_button.isHidden() and not banner.dismiss_button.isHidden()
    bar = win.player_bar
    qtbot.waitUntil(lambda: bar.play_button.accessibleName() == "Take control back", timeout=5000)
    assert bar.play_button.isEnabled()
    assert not bar.next_button.isEnabled() and not bar.stop_button.isEnabled()

    loads = len(slow.adapter.loads)
    qtbot.mouseClick(banner.action_buttons[0], Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(slow.adapter.loads) == loads + 1, timeout=5000)
    qtbot.waitUntil(lambda: banner.isHidden(), timeout=5000)
    qtbot.waitUntil(lambda: bar.play_button.accessibleName() != "Take control back", timeout=5000)


def test_reconnecting_banner_follows_the_connection(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    banner = win.banner
    assert banner.property("banner") == "warn"
    assert banner.message.full_text == "Lost connection to Living Room. Reconnecting..."
    assert _labels(win) == ["Disconnect"]
    assert banner.dismiss_button.isHidden() and banner.details_button.isHidden()
    bar = win.player_bar
    assert bar.status.text() == "Reconnecting..."
    assert not bar.play_button.isEnabled() and not bar.stop_button.isEnabled()
    assert not bar.next_button.isEnabled()

    win._escape()  # no Dismiss on this banner (spec 5.10)
    assert _shown(win, RECONNECTING)

    slow.on_loop(slow.adapter.simulate_reconnect)
    qtbot.waitUntil(lambda: banner.isHidden(), timeout=5000)
    qtbot.waitUntil(lambda: bar.stop_button.isEnabled(), timeout=5000)
    assert banner.code is None


def test_reconnecting_banner_disconnect(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    qtbot.mouseClick(win.banner.action_buttons[0], Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: win.bridge.snapshot.devices.selected is None, timeout=5000)
    qtbot.waitUntil(lambda: win.banner.isHidden(), timeout=5000)


def test_reconnecting_banner_replaces_an_error_and_a_failed_attempt_keeps_it(
    qtbot: Any, slow: ServiceCore
) -> None:
    win = _playing(qtbot, slow)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    first = list(win.banner.action_buttons)
    slow.on_loop(lambda: slow.adapter.emit(ConnectionEvent(ConnectionState.FAILED)))
    qtbot.wait(100)
    assert _shown(win, RECONNECTING)
    assert win.banner.action_buttons == first  # not rebuilt for the same device
    win.bridge.errorOccurred.emit("cast_timeout", None, False)
    assert _shown(win, RECONNECTING)  # the reconnecting banner goes first (web 5.11 order)


def test_device_lost_banner_then_reconnecting_then_back(qtbot: Any, fast: ServiceCore) -> None:
    win = _playing(qtbot, fast)
    fast.adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(fast.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, "cast_device_lost"), timeout=5000)
    banner = win.banner
    assert banner.property("banner") == "danger"
    assert banner.message.full_text == user_text("cast_device_lost")
    assert _labels(win) == ["Play again", "Choose device"]
    bar = win.player_bar
    assert bar.play_button.isEnabled()  # transport except Play (spec 6)
    assert not bar.next_button.isEnabled() and not bar.stop_button.isEnabled()
    qtbot.wait(300)  # retries go on: the lost banner stays on top of "reconnecting"
    assert _shown(win, "cast_device_lost")

    qtbot.mouseClick(banner.dismiss_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)

    fast.adapter.connect_error = None  # the device comes back
    qtbot.waitUntil(lambda: win.bridge.snapshot.state is PlayerState.IDLE, timeout=10000)
    qtbot.waitUntil(lambda: banner.isHidden(), timeout=5000)


def test_device_lost_banner_stays_after_the_device_returns_until_play(
    qtbot: Any, fast: ServiceCore
) -> None:
    win = _playing(qtbot, fast)
    fast.adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(fast.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, "cast_device_lost"), timeout=5000)
    fast.adapter.connect_error = None
    qtbot.waitUntil(lambda: win.bridge.snapshot.state is PlayerState.IDLE, timeout=10000)
    qtbot.wait(100)
    assert _shown(win, "cast_device_lost")
    loads = len(fast.adapter.loads)
    qtbot.mouseClick(win.banner.action_buttons[0], Qt.MouseButton.LeftButton)  # Play again
    qtbot.waitUntil(lambda: len(fast.adapter.loads) == loads + 1, timeout=5000)
    qtbot.waitUntil(lambda: win.banner.isHidden(), timeout=5000)


def test_real_escape_key_does_not_close_the_reconnecting_banner(
    qtbot: Any, slow: ServiceCore
) -> None:
    win = _playing(qtbot, slow)
    win.show()
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    qtbot.keyClick(win, Qt.Key.Key_Escape)
    qtbot.wait(100)
    assert _shown(win, RECONNECTING)


# ----------------------------------------------------------------------
# M8.7: M8.3 review follow-ups in the desktop window (designer D1-D3, handoff 370).
#
# D1: while device lost (retries going on) the status line says "Device lost" and the pill says
# "Not reachable" with the danger dot (user decision 2026-11-23). D2: while reconnecting the row
# play buttons and the Continue card's Resume are off. D3: the fallback device name is translated.

LOST = UiMemory(released="cast_device_lost")
TAKEN = UiMemory(released="cast_taken_over")


@pytest.mark.parametrize(
    ("status", "memory", "lost", "shown", "held"),
    [
        (DeviceStatus.RECONNECTING, UiMemory(), False, DeviceStatus.RECONNECTING, True),
        (DeviceStatus.RECONNECTING, LOST, True, DeviceStatus.UNREACHABLE, False),
        (DeviceStatus.CONNECTING, LOST, True, DeviceStatus.UNREACHABLE, False),
        (DeviceStatus.RECONNECTING, TAKEN, False, DeviceStatus.RECONNECTING, False),
        (DeviceStatus.CONNECTED, LOST, False, DeviceStatus.CONNECTED, False),  # device is back
        (DeviceStatus.UNREACHABLE, LOST, False, DeviceStatus.UNREACHABLE, False),
        (DeviceStatus.NONE, LOST, False, DeviceStatus.NONE, False),
        (DeviceStatus.CONNECTED, UiMemory(), False, DeviceStatus.CONNECTED, False),
    ],
)
def test_lost_and_held_rules(
    monkeypatch: pytest.MonkeyPatch,
    status: DeviceStatus,
    memory: UiMemory,
    lost: bool,
    shown: DeviceStatus,
    held: bool,
) -> None:
    monkeypatch.setattr(derived, "device_status", lambda _s: status)
    s: Any = None
    assert derived.lost_offline(s, memory) is lost
    assert derived.shown_status(s, memory) is shown
    assert derived.play_held(s, memory) is held


def test_device_lost_status_line_and_pill(qtbot: Any, fast: ServiceCore) -> None:
    win = _playing(qtbot, fast)
    fast.adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(fast.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, "cast_device_lost"), timeout=5000)
    bar, pill = win.player_bar, win.pill
    qtbot.waitUntil(lambda: bar.status.text() == "Device lost", timeout=5000)
    assert pill.status.text() == "Not reachable"
    assert pill.accessibleName() == "Device: Living Room, Not reachable"
    assert bar.play_button.isEnabled()  # spec 6: transport except Play
    assert _row_play_on(win) == [True, True]  # released: rows follow Play
    assert all(b.isEnabled() for b in _resume_buttons(win))

    qtbot.mouseClick(win.banner.dismiss_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    assert bar.status.text() == "Device lost"  # the state is still device lost
    assert pill.status.text() == "Not reachable"

    fast.adapter.connect_error = None  # the device comes back
    qtbot.waitUntil(lambda: win.bridge.snapshot.state is PlayerState.IDLE, timeout=10000)
    qtbot.waitUntil(lambda: pill.status.text().endswith("Connected"), timeout=5000)
    assert bar.status.text() != "Device lost"


def test_reconnecting_holds_row_play_and_resume(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    assert _row_play_on(win) == [True, True]
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    qtbot.waitUntil(lambda: _row_play_on(win) == [False, False], timeout=5000)
    assert not any(b.isEnabled() for b in _resume_buttons(win))
    assert win.pill.status.text() == "Reconnecting..."  # not lost: unchanged
    assert win.player_bar.status.text() == "Reconnecting..."

    slow.on_loop(slow.adapter.simulate_reconnect)
    qtbot.waitUntil(lambda: _row_play_on(win) == [True, True], timeout=5000)
    assert all(b.isEnabled() for b in _resume_buttons(win))


def test_held_row_play_button_swallows_the_click(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    view = win.playlist_view
    delegate = view.list.row_delegate
    clicks: list[int] = []
    delegate.playClicked.connect(clicks.append)
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 700, 56)
    point = QPointF(row_rects(option.rect).play.center())

    def release() -> bool:
        event = QMouseEvent(
            QMouseEvent.Type.MouseButtonRelease,
            point,
            point,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        return delegate.editorEvent(event, view.model, option, view.model.index(0))

    view.set_play_held(True)
    assert release() and clicks == []  # consumed, nothing sent
    view.set_play_held(False)
    assert release() and clicks == [0]


def test_reconnecting_banner_fallback_name_is_translated(
    qtbot: Any,
    slow: ServiceCore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _playing(qtbot, slow)
    seen: list[str] = []
    real = QCoreApplication.translate

    def spy(context: str, text: str, *args: Any) -> str:
        seen.append(text)
        return real(context, text, *args)

    monkeypatch.setattr(QCoreApplication, "translate", spy)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    seen.clear()
    win._render_reconnecting()
    assert "Chromecast" in seen  # wrapped in _tr (the fallback, evaluated eagerly by next())


# ----------------------------------------------------------------------
# M8.7 tester: Disconnect while reconnecting releases the held row play buttons and Resume.


def test_disconnect_while_reconnecting_releases_hold(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _row_play_on(win) == [False, False], timeout=5000)
    slow.send(SelectDevice(None))
    qtbot.waitUntil(lambda: _row_play_on(win) == [True, True], timeout=5000)
    assert all(b.isEnabled() for b in _resume_buttons(win))
    assert win.pill.status.text() != "Not reachable"


# ----------------------------------------------------------------------
# M8.8: M8.7 review follow-ups in the desktop window (designer D2, D3; handoff 373).
#
# D2: while device lost (retries going on) the selected device's card in the Devices view says
# "{model} - Not reachable", like the pill. D3: while reconnecting (play held) a row double-click
# or Enter sends nothing; the selection is unchanged.


def _card_meta(win: MainWindow) -> str:
    card = win.devices_view.cards[win.bridge.snapshot.devices.selected or ""]
    return [label.text() for label in card.findChildren(QLabel) if label.text()][1]


def test_device_lost_devices_card_follows_pill(qtbot: Any, fast: ServiceCore) -> None:
    win = _playing(qtbot, fast)
    assert _card_meta(win).endswith(" - Connected")
    fast.adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(fast.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, "cast_device_lost"), timeout=5000)
    qtbot.waitUntil(lambda: win.pill.status.text() == "Not reachable", timeout=5000)
    qtbot.waitUntil(lambda: _card_meta(win).endswith(" - Not reachable"), timeout=5000)
    assert not _card_meta(win).endswith("Not reachable - Not reachable")  # "{model} - ..."

    fast.adapter.connect_error = None  # the device comes back
    qtbot.waitUntil(lambda: win.bridge.snapshot.state is PlayerState.IDLE, timeout=10000)
    qtbot.waitUntil(lambda: _card_meta(win).endswith(" - Connected"), timeout=5000)


def test_reconnecting_not_lost_card_says_reconnecting(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    qtbot.waitUntil(lambda: _card_meta(win).endswith(" - Reconnecting..."), timeout=5000)


def test_reconnecting_row_open_sends_nothing(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    views = [v for v in (win.playlist_view, win.queue_view) if v.model.entries]
    assert win.queue_view in views
    sent: list[Any] = []
    for view in views:
        view.commandRequested.connect(sent.append)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    qtbot.waitUntil(lambda: not win.queue_view.list.row_delegate.play_enabled, timeout=5000)
    loads = len(slow.adapter.loads)
    for view in views:
        index = view.model.index(0)
        view.list.setCurrentIndex(index)
        before = view.list.selectionModel().selectedRows()
        qtbot.keyClick(view.list, Qt.Key.Key_Return)
        view.list.doubleClicked.emit(index)
        assert view.list.selectionModel().selectedRows() == before
    qtbot.wait(100)
    assert [c for c in sent if isinstance(c, PlayItem)] == []
    assert len(slow.adapter.loads) == loads

    slow.on_loop(slow.adapter.simulate_reconnect)
    qtbot.waitUntil(lambda: win.queue_view.list.row_delegate.play_enabled, timeout=5000)
    qtbot.keyClick(win.queue_view.list, Qt.Key.Key_Return)  # released: Enter plays again
    assert [type(c) for c in sent] == [PlayItem]


def _menu_play(view: Any) -> Any:
    view.list.selectionModel().select(
        view.model.index(0), view.list.selectionModel().SelectionFlag.ClearAndSelect
    )
    return next(a for a in view.row_menu().actions() if a.text() == "Play")


def test_reconnecting_holds_row_menu_play(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    views = [v for v in (win.playlist_view, win.queue_view) if v.model.entries]
    assert win.queue_view in views
    assert all(_menu_play(v).isEnabled() for v in views)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    qtbot.waitUntil(lambda: not win.queue_view.list.row_delegate.play_enabled, timeout=5000)
    assert not any(_menu_play(v).isEnabled() for v in views)

    slow.on_loop(slow.adapter.simulate_reconnect)
    qtbot.waitUntil(lambda: win.queue_view.list.row_delegate.play_enabled, timeout=5000)
    assert all(_menu_play(v).isEnabled() for v in views)


# ----------------------------------------------------------------------
# M8.8 tester additions: Disconnect releases the row hold; device lost keeps row open enabled.


def test_disconnect_releases_row_hold(qtbot: Any, slow: ServiceCore) -> None:
    win = _playing(qtbot, slow)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: _shown(win, RECONNECTING), timeout=5000)
    qtbot.waitUntil(lambda: not win.queue_view.list.row_delegate.play_enabled, timeout=5000)
    qtbot.mouseClick(win.banner.action_buttons[0], Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: win.bridge.snapshot.devices.selected is None, timeout=5000)
    qtbot.waitUntil(lambda: win.queue_view.list.row_delegate.play_enabled, timeout=5000)
    for view in (win.playlist_view, win.queue_view):
        assert view.model.entries == [] or view.list.row_delegate.play_enabled


def test_device_lost_row_open_not_held(qtbot: Any, fast: ServiceCore) -> None:
    win = _playing(qtbot, fast)
    fast.adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(fast.adapter.simulate_socket_loss)
    qtbot.waitUntil(lambda: win.pill.status.text() == "Not reachable", timeout=5000)
    assert win.queue_view.list.row_delegate.play_enabled
    assert win.playlist_view.list.row_delegate.play_enabled


# ----------------------------------------------------------------------
# M9.6.1: Tools > Profile this device... in the desktop app (fake adapters, offscreen).


@pytest.fixture
def win(qtbot: Any, rig: Rig) -> Iterator[Any]:
    from chromecastplaylist.ui.bridge import CoreBridge
    from chromecastplaylist.ui.main_window import MainWindow

    bridge = CoreBridge(rig.service)
    window = MainWindow(bridge)
    qtbot.addWidget(window)
    window.destroyed.connect(bridge.close)
    yield window


def answer_with(monkeypatch: pytest.MonkeyPatch, label: str, asked: list[str]) -> None:
    def exec_(box: QMessageBox) -> int:
        asked.append(box.text())
        next(b for b in box.buttons() if b.text() == label).click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", exec_)


def select(qtbot: Any, win: Any, rig: Rig) -> None:
    win.bridge.dispatch(SelectDevice(rig.info.uuid))
    qtbot.waitUntil(lambda: win.bridge.snapshot.devices.selected == rig.info.uuid, timeout=10000)


def test_menu_runs_the_probe_saves_and_copies_the_summary(
    qtbot: Any,
    win: Any,
    rig: Rig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = next(a.menu() for a in win.overflow_menu.actions() if a.text() == "Tools")
    assert win.profile_action in tools.actions()
    assert win.profile_action.text() == "Profile this device..."
    select(qtbot, win, rig)
    target = tmp_path / "mine.json"
    confirms: list[str] = []
    win.dialogs.confirm = lambda text, accept: confirms.append(text) or True
    win.dialogs.save_device_profile = lambda name: target
    asked: list[str] = []
    answer_with(monkeypatch, "Yes", asked)
    win.profile_action.trigger()
    assert not win.profile_action.isEnabled()
    qtbot.waitUntil(lambda: win.profile_action.isEnabled(), timeout=20000)
    assert str(len(CLIPS)) in confirms[0] and "no names or addresses" in confirms[0]
    assert len(asked) == len(CLIPS)
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert all(r["confirmed"] is True for r in doc["results"])
    assert NAME not in target.read_text(encoding="utf-8")
    clip = QApplication.clipboard().text()
    assert clip.startswith("chromecastplaylist ") and "yes=" in clip
    assert win.toast.label.text() == "Device profile saved. Its summary line is on the clipboard."
    # the core was disconnected for the probe and is connected again afterwards
    assert rig.adapters[0].calls.count(("disconnect",)) >= 1
    qtbot.waitUntil(lambda: win.bridge.snapshot.devices.selected == rig.info.uuid, timeout=10000)


def test_not_sure_is_recorded_as_unconfirmed(
    qtbot: Any,
    win: Any,
    rig: Rig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    select(qtbot, win, rig)
    target = tmp_path / "p.json"
    win.dialogs.confirm = lambda text, accept: True
    win.dialogs.save_device_profile = lambda name: target
    answer_with(monkeypatch, "Not sure", [])
    win.profile_action.trigger()
    qtbot.waitUntil(lambda: win.profile_action.isEnabled(), timeout=20000)
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert all(r["confirmed"] is None for r in doc["results"])


def test_without_a_device_a_toast_and_nothing_runs(win: Any, rig: Rig) -> None:
    called: list[str] = []
    win.dialogs.confirm = lambda text, accept: called.append(text) or True
    win.profile_action.trigger()
    assert called == [] and win.toast.label.text() == "Choose a device first, then profile it."
    assert len(rig.adapters) == 1


def test_cancel_at_confirm_or_save_does_nothing(qtbot: Any, win: Any, rig: Rig) -> None:
    select(qtbot, win, rig)
    win.dialogs.confirm = lambda text, accept: False
    win.profile_action.trigger()
    win.dialogs.confirm = lambda text, accept: True
    win.dialogs.save_device_profile = lambda name: None
    win.profile_action.trigger()
    assert win.profile_action.isEnabled() and len(rig.adapters) == 1


def test_failure_shows_the_error_text(
    qtbot: Any,
    win: Any,
    rig: Rig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_clips(ffmpeg: str, directory: Path, clips: Any = CLIPS) -> dict[str, Path | None]:
        return {c.id: None for c in CLIPS}  # this ffmpeg cannot make the reference clip

    monkeypatch.setattr(profile_probe, "generate_clips", no_clips)
    select(qtbot, win, rig)
    win.dialogs.confirm = lambda text, accept: True
    win.dialogs.save_device_profile = lambda name: tmp_path / "x.json"
    win.profile_action.trigger()
    qtbot.waitUntil(lambda: win.profile_action.isEnabled(), timeout=20000)
    assert "first test clip did not play" in win.toast.label.text()
    assert not (tmp_path / "x.json").exists()


# ---- M11.34: overlap fix, Beside expansion, accordion pill tab, Ctrl+I / focus, Overlay ------


@pytest.mark.parametrize("width", [1000, 1100, 1400])
def test_beside_never_overlaps_view_pane_across_views(
    qtbot: Any, window: MainWindow, width: int
) -> None:
    from chromecastplaylist.ui.main_window import SPLITTER_HANDLE, VIEW_PANE_MIN_W

    window.resize(width, 700)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    qtbot.waitUntil(lambda: window.splitter.indexOf(window.panel) == 1)
    qtbot.wait(30)
    assert window.splitter.handleWidth() == SPLITTER_HANDLE
    assert window.view_pane.minimumWidth() <= VIEW_PANE_MIN_W

    for page in View:
        window.sidebar.select(page)
        QApplication.processEvents()
        vp_rect = window.view_pane.geometry()
        pn_rect = window.panel.geometry()
        assert not vp_rect.intersects(pn_rect), (width, page, vp_rect, pn_rect)
        assert vp_rect.right() < pn_rect.left(), (width, page, vp_rect, pn_rect)
        expected_hbar = (
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if page is View.SETTINGS
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        assert window.view_pane.horizontalScrollBarPolicy() is expected_hbar


def test_beside_window_expansion_clamping_and_restoration(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import QRect

    # 1080p screen: 1100 -> 1396 (+296), collapse restores 1100, re-expand widens again.
    monkeypatch.setattr(window, "_available_screen_rect", lambda: QRect(0, 0, 1920, 1080))
    window.resize(1100, 700)
    window.move(100, 50)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    assert window.width() == 1396
    assert window._beside_added_w == 296
    window.collapse_docked_panel()
    assert window.width() == 1100
    assert window._beside_added_w == 0
    window.expand_docked_panel()
    assert window.width() == 1396
    assert window._beside_added_w == 296
    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    assert window.width() == 1100
    assert window._beside_added_w == 0

    # Small screen (1280 x 800): clamps to 1280 (+180), shifts x left when near right edge.
    monkeypatch.setattr(window, "_available_screen_rect", lambda: QRect(0, 0, 1280, 800))
    window.resize(1100, 700)
    window.move(150, 50)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    assert window.width() == 1280
    assert window._beside_added_w == 180
    assert window.x() == 0
    window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
    assert window.width() == 1100
    assert window._beside_added_w == 0

    # Maximized window is never resized by Beside expansion.
    monkeypatch.setattr(window, "_available_screen_rect", lambda: QRect(0, 0, 1920, 1080))
    monkeypatch.setattr(window, "isMaximized", lambda: True)
    window.resize(1100, 700)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    assert window.width() == 1100
    assert window._beside_added_w == 0


@pytest.mark.parametrize(
    ("choice", "side", "tab_size", "holder_dim"),
    [
        (NowPlayingLayout.BESIDE, "right", (24, 48), (28, None)),
        (NowPlayingLayout.BELOW, "bottom", (48, 24), (None, 28)),
    ],
)
def test_accordion_collapse_persistence_and_handle_lock(
    qtbot: Any,
    window: MainWindow,
    make_window: Callable[[], MainWindow],
    ui_settings: QSettings,
    choice: NowPlayingLayout,
    side: str,
    tab_size: tuple[int, int],
    holder_dim: tuple[int | None, int | None],
) -> None:
    window.set_now_playing_layout(choice)
    qtbot.waitUntil(lambda: window.splitter.indexOf(window.panel) == 1)
    default_sz = 288 if choice is NowPlayingLayout.BESIDE else 196
    qtbot.waitUntil(lambda: window.splitter.sizes()[1] == default_sz)
    ui_settings.setValue(f"nowPlaying/sizes/{choice.value}", [500, default_sz + 20])

    # Collapse via #PanelCollapseButton
    window.collapse_button.click()
    assert window.is_docked_collapsed(choice)
    assert not window.panel.isVisible()
    assert window.panel.parentWidget() is window.content
    assert window.splitter.indexOf(window.accordion_tab_holder) == 1
    assert window.accordion_tab.isVisible()
    assert window.accordion_tab.property("side") == side
    assert window.accordion_tab.size().toTuple() == tab_size
    if holder_dim[0] is not None:
        assert window.accordion_tab_holder.width() == holder_dim[0]
    if holder_dim[1] is not None:
        assert window.accordion_tab_holder.height() == holder_dim[1]
    assert not window.splitter.handle(1).isEnabled()
    assert ui_settings.value(f"nowPlaying/collapsed/{choice.value}", type=bool) is True
    # Sizes key was NOT overwritten by collapsed pill dimensions.
    assert [int(v) for v in ui_settings.value(f"nowPlaying/sizes/{choice.value}")] == [
        500,
        default_sz + 20,
    ]
    assert not window.view_pane.geometry().intersects(window.accordion_tab_holder.geometry())

    # Reload window: collapsed state persists.
    window.close()
    again = make_window()
    assert again.effective_layout is choice
    assert again.is_docked_collapsed(choice)
    assert again.accordion_tab.isVisible()
    assert not again.panel.isVisible()

    # Expand via #AccordionTab restores panel, handle, and focus.
    again.accordion_tab.click()
    assert not again.is_docked_collapsed(choice)
    assert again.panel.isVisible()
    assert again.splitter.indexOf(again.panel) == 1
    assert again.splitter.handle(1).isEnabled()
    assert ui_settings.value(f"nowPlaying/collapsed/{choice.value}", type=bool) is False


def test_ctrl_i_and_esc_and_focus_across_layouts(qtbot: Any, window: MainWindow) -> None:
    window.activateWindow()
    # Overlay: Ctrl+I opens & closes; Esc closes and returns focus to expand_button.
    assert window.effective_layout is NowPlayingLayout.OVERLAY
    assert tip_with_key(window.expand_button) == "File info (Ctrl+I)"
    assert tip_with_key(window.collapse_button) == "Close file info (Esc)"
    qtbot.keyClick(window, Qt.Key.Key_I, Qt.KeyboardModifier.ControlModifier)
    assert window.overlay_open()
    assert window.collapse_button.hasFocus()
    qtbot.keyClick(window, Qt.Key.Key_Escape)
    assert not window.overlay_open()
    assert window.expand_button.hasFocus()

    # Beside & Below: Ctrl+I toggles accordion; Esc NEVER collapses docked panel.
    for choice in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW):
        window.set_now_playing_layout(choice)
        assert tip_with_key(window.collapse_button) == "Hide file info (Ctrl+I)"
        assert tip_with_key(window.accordion_tab) == "Show file info (Ctrl+I)"
        qtbot.keyClick(window, Qt.Key.Key_Escape)
        assert not window.is_docked_collapsed(choice) and window.panel.isVisible()
        qtbot.keyClick(window, Qt.Key.Key_I, Qt.KeyboardModifier.ControlModifier)
        assert window.is_docked_collapsed(choice) and window.accordion_tab.hasFocus()
        qtbot.keyClick(window, Qt.Key.Key_I, Qt.KeyboardModifier.ControlModifier)
        assert not window.is_docked_collapsed(choice) and window.collapse_button.hasFocus()


def test_media_changed_updates_inspector_and_overlay_height(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    from chromecastplaylist.core.events import (
        AudioSummary,
        MediaChanged,
        MediaSummary,
        PlanInfo,
        PlayerState,
        QueueEntry,
        QueueState,
        VideoSummary,
    )
    from chromecastplaylist.core.models import HdrFormat, PlayMode, PlayPlan
    from chromecastplaylist.ui.main_window import OVERLAY_EMPTY_HEIGHT, OVERLAY_HEIGHT
    from helpers.ui import push  # type: ignore[import-not-found]

    window.toggle_overlay()
    assert window.panel.height() == OVERLAY_EMPTY_HEIGHT
    assert window.now_playing.is_empty

    plan = PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE,
        container="mp4",
        video_index=0,
        audio_index=1,
        video_codec="h264",
        audio_codec="aac",
        tone_map=True,
    )
    media = MediaSummary(
        container="matroska",
        size=int(4.82 * 1024**3),
        duration=7680.0,
        bit_rate=5_100_000,
        chapter_count=16,
        video=VideoSummary(
            codec="hevc",
            width=3840,
            height=2160,
            profile="Main 10",
            level=153,
            fps=23.976,
            bit_depth=10,
            hdr=HdrFormat.HDR10,
            bit_rate=14_200_000,
        ),
        audio=AudioSummary(
            codec="eac3", channels=6, sample_rate=48000, bit_rate=640_000, language="en"
        ),
    )
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            state=PlayerState.PLAYING,
            queue=QueueState(entries=(QueueEntry("i1", "Tears of Steel"),), current_item_id="i1"),
            plan=PlanInfo.of(plan),
            media=media,
        ),
    )
    assert not window.now_playing.is_empty
    assert window.panel.height() == OVERLAY_HEIGHT
    assert window.now_playing.video_codec_value.full_text == "HEVC (Main 10 · L5.1)"
    assert window.now_playing.video_range_value.property("role") == "inspector-value-accent"

    # MediaChanged(None) while stopped returns Overlay to empty state & compact 148 px height.
    push(qtbot, core, bridge, Snapshot(state=PlayerState.IDLE, plan=PlanInfo.of(plan), media=None))
    assert window.now_playing.is_empty
    assert window.panel.height() == OVERLAY_EMPTY_HEIGHT

    # Live MediaChanged event alone updates the inspector.
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            state=PlayerState.PLAYING,
            queue=QueueState(entries=(QueueEntry("i1", "Tears of Steel"),), current_item_id="i1"),
            plan=PlanInfo.of(plan),
        ),
    )
    with qtbot.waitSignal(bridge.mediaChanged, timeout=3000):
        core.emit(MediaChanged(media))
    assert window.now_playing.file_chapters_value.full_text == "16 chapters"


def test_accordion_tab_contact_shadow_glass_only_and_reduce_effects(
    qtbot: Any, window: MainWindow
) -> None:
    from chromecastplaylist.core.settings import UiStyle

    app = QApplication.instance()
    assert isinstance(app, QApplication)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.collapse_docked_panel()
    effect = window.accordion_tab.graphicsEffect()
    assert effect is not None
    try:
        apply_theme(app, Theme.DARK, UiStyle.DEFAULT)
        window._refresh_theme_surfaces()
        assert not effect.isEnabled()

        apply_theme(app, Theme.DARK, UiStyle.GLASS)
        window._refresh_theme_surfaces()
        assert effect.isEnabled()

        window.set_reduce_effects(True, save=False)
        assert not effect.isEnabled()
        window.set_reduce_effects(False, save=False)
        assert effect.isEnabled()
    finally:
        apply_theme(app, Theme.DARK, UiStyle.DEFAULT)
        window._refresh_theme_surfaces()


def test_beside_overlap_stress_banners_continue_card_and_short_window(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    from chromecastplaylist.core.events import (
        PlaylistInfo,
        PlaylistsState,
        PowerState,
        QueueEntry,
        QueueState,
    )
    from chromecastplaylist.core.models import PlayMode
    from helpers.ui import push  # type: ignore[import-not-found]

    long_entries = (
        QueueEntry(
            "i1",
            "Ultra Long Title " + "X" * 120,
            duration=7200.0,
            mode=PlayMode.VIDEO_TRANSCODE,
            resume_position=600.0,
        ),
    )
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            state=PlayerState.IDLE,
            queue=QueueState(entries=long_entries),
            playlists=PlaylistsState(
                (
                    PlaylistInfo(
                        "p1",
                        "Extremely Long Playlist Name That Must Never Push Beside Panel",
                        entries=long_entries,
                        remembered_item_id="i1",
                        stopped_at=600.0,
                    ),
                ),
                "p1",
            ),
            power=PowerState(can_shutdown=True, shutdown_after_current=True),
        ),
    )
    window.banner.show_error("transcode_failed", "i1", None)
    QApplication.processEvents()
    assert not window.playlist_view.continue_card.isHidden()
    assert not window.power_banner.isHidden() and not window.banner.isHidden()

    for width, height in ((1000, 700), (1100, 700), (1400, 700), (1000, 560)):
        window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
        window.resize(width, height)
        window.set_now_playing_layout(NowPlayingLayout.BESIDE)
        qtbot.waitUntil(lambda: window.splitter.indexOf(window.panel) == 1)
        QApplication.processEvents()
        assert window.height() == height
        for page in View:
            window.sidebar.select(page)
            QApplication.processEvents()
            assert not window.view_pane.geometry().intersects(window.panel.geometry())
            assert window.view_pane.geometry().right() < window.panel.geometry().left()


def test_beside_fullscreen_skip_and_narrow_drag_restoration(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import QRect

    monkeypatch.setattr(window, "_available_screen_rect", lambda: QRect(0, 0, 1920, 1080))
    window.resize(1100, 700)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    assert window.width() == 1396 and window._beside_added_w == 296

    # Dragging < 1000 px falls back to Overlay and restores safely (>= 800, added_w == 0).
    window.resize(950, 700)
    QApplication.processEvents()
    assert window.effective_layout is NowPlayingLayout.OVERLAY
    assert window._beside_added_w == 0
    assert window.width() >= 800

    # Fullscreen window is never resized by Beside expansion.
    window.resize(1100, 700)
    window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
    monkeypatch.setattr(window, "isFullScreen", lambda: True)
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    assert window.width() == 1100 and window._beside_added_w == 0


def test_inspector_badge_keys_and_adjust_open_dialogs(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    from chromecastplaylist.core.events import (
        AudioSummary,
        MediaSummary,
        PlanInfo,
        QueueEntry,
        QueueState,
        Track,
        TrackKind,
        TrackState,
        VideoSummary,
    )
    from chromecastplaylist.core.models import PlayMode, PlayPlan
    from helpers.ui import push  # type: ignore[import-not-found]

    plan = PlayPlan(PlayMode.VIDEO_TRANSCODE, "mp4", 0, 1, "h264", "aac")
    media = MediaSummary(
        "matroska",
        1024**3,
        duration=3600.0,
        video=VideoSummary("hevc", 1920, 1080),
        audio=AudioSummary("aac", 2, language="en"),
    )
    tracks = TrackState(
        available=(Track("x:0", TrackKind.SUBTITLE, language="en", codec="subrip", external=True),),
        subtitle_id="x:0",
        subtitle_delay_ms=400,
    )
    push(
        qtbot,
        core,
        bridge,
        Snapshot(
            state=PlayerState.PLAYING,
            queue=QueueState(entries=(QueueEntry("i1", "Demo"),), current_item_id="i1"),
            plan=PlanInfo.of(plan),
            tracks=tracks,
            media=media,
        ),
    )
    window.activateWindow()
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    qtbot.waitUntil(lambda: window.splitter.indexOf(window.panel) == 1)

    for key in (Qt.Key.Key_Space, Qt.Key.Key_Return):
        window.now_playing.badge.setFocus()
        qtbot.keyClick(window.now_playing.badge, key)
        assert window.plan_dialog is not None and window.plan_dialog.isVisible()
        window.plan_dialog.close()
        QApplication.processEvents()

    window.now_playing.adjust_button.click()
    assert window.subtitle_dialog is not None and window.subtitle_dialog.isVisible()
    window.subtitle_dialog.close()


def _playing_inspector_snapshot(*, sub_active: bool = True) -> Snapshot:
    from chromecastplaylist.core.events import (
        AudioSummary,
        MediaSummary,
        PlanInfo,
        PlaylistInfo,
        PlaylistsState,
        Progress,
        QueueEntry,
        QueueState,
        Track,
        TrackKind,
        TrackState,
        VideoSummary,
    )
    from chromecastplaylist.core.models import HdrFormat, PlayMode, PlayPlan

    plan = PlayPlan(PlayMode.VIDEO_TRANSCODE, "mp4", 0, 1, "h264", "aac", tone_map=True)
    media_info = MediaSummary(
        "matroska",
        5_000_000_000,
        duration=7680.0,
        bit_rate=5_100_000,
        chapter_count=16,
        video=VideoSummary(
            "hevc", 3840, 2160, "Main 10", 153, 23.976, 10, False, HdrFormat.HDR10, 14_200_000
        ),
        audio=AudioSummary("eac3", 6, "5.1", 48000, 640_000, language="en"),
    )
    tracks = TrackState(
        available=(Track("x:0", TrackKind.SUBTITLE, language="en", codec="subrip", external=True),),
        subtitle_id="x:0" if sub_active else None,
        subtitle_delay_ms=400 if sub_active else 0,
    )
    entries = (QueueEntry("i1", "Tears of Steel"),)
    return Snapshot(
        state=PlayerState.PLAYING,
        progress=Progress(120.0, 7680.0),
        devices=DeviceState((DeviceSummary("d1", "Living Room TV", "Chromecast Ultra"),), "d1"),
        queue=QueueState(entries=entries, current_item_id="i1"),
        playlists=PlaylistsState((PlaylistInfo("p1", "Movie Night", entries=entries),), "p1"),
        plan=PlanInfo.of(plan),
        tracks=tracks,
        media=media_info,
    )


@pytest.mark.parametrize("theme", [Theme.DARK, Theme.LIGHT])
def test_glass_overlay_to_beside_paints_metadata_sections(
    qtbot: Any, core: Core, bridge: CoreBridge, ui_settings: QSettings, theme: Theme
) -> None:
    from helpers.ui import push  # type: ignore[import-not-found]

    app = QApplication.instance()
    assert isinstance(app, QApplication)
    push(qtbot, core, bridge, _playing_inspector_snapshot())
    try:
        apply_theme(app, theme, UiStyle.GLASS)
        win = MainWindow(bridge, ui_settings=ui_settings)
        qtbot.addWidget(win)
        win._available_screen_rect = lambda: QRect(0, 0, 1920, 1080)
        win.show()
        for _ in range(5):
            QApplication.processEvents()

        win.set_now_playing_layout(NowPlayingLayout.BESIDE)
        qtbot.waitUntil(lambda: win.splitter.indexOf(win.panel) == 1)
        for _ in range(5):
            QApplication.processEvents()

        np = win.now_playing
        sections = (np.video_section, np.audio_section, np.subtitles_section, np.file_section)

        def assert_sections_painted() -> None:
            for sec in sections:
                assert sec.updatesEnabled()
                assert all(child.updatesEnabled() for child in sec.findChildren(QWidget))
                img = sec.grab().toImage()
                colors = {
                    img.pixel(x, y)
                    for x in range(0, img.width(), 4)
                    for y in range(0, img.height(), 4)
                }
                assert len(colors) > 1

        for mode in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW, NowPlayingLayout.BESIDE):
            win.set_now_playing_layout(mode)
            for _ in range(5):
                QApplication.processEvents()
            assert_sections_painted()

        # Narrow fallback (< 1000 px -> Overlay) then wide back to Beside must also paint cleanly.
        win.resize(800, 600)
        for _ in range(5):
            QApplication.processEvents()
        assert win.effective_layout is NowPlayingLayout.OVERLAY
        win.resize(1100, 700)
        qtbot.waitUntil(lambda: win.splitter.indexOf(win.panel) == 1)
        for _ in range(5):
            QApplication.processEvents()
        assert_sections_painted()
    finally:
        apply_theme(app, Theme.DARK, UiStyle.DEFAULT)


def test_docked_tab_order_expanded_and_collapsed(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    from helpers.ui import push  # type: ignore[import-not-found]

    push(qtbot, core, bridge, _playing_inspector_snapshot())
    window.activateWindow()

    def walk_key(
        start: QWidget, key: Qt.Key, mods: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier
    ) -> list[QWidget]:
        start.setFocus()
        QApplication.processEvents()
        order: list[QWidget] = []
        cur = QApplication.focusWidget()
        for _ in range(40):
            if cur is None or cur in order:
                break
            order.append(cur)
            qtbot.keyClick(cur, key, mods)
            QApplication.processEvents()
            cur = QApplication.focusWidget()
        return order

    def assert_mid_order(expected_mid: list[QWidget]) -> None:
        fwd = walk_key(window.sidebar.buttons[View.PLAYLIST], Qt.Key.Key_Tab)
        view_idx = fwd.index(window.playlist_view.list)
        end_idx = view_idx + 1 + len(expected_mid)
        assert fwd[view_idx + 1 : end_idx] == expected_mid
        after = fwd[end_idx]
        assert window.player_bar.isAncestorOf(after)
        assert fwd.index(window.pill) < view_idx

        bwd = walk_key(after, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
        rev_expected = [after, *reversed(expected_mid), window.playlist_view.list]
        assert bwd[: len(rev_expected)] == rev_expected

    np = window.now_playing
    for layout in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW):
        push(qtbot, core, bridge, _playing_inspector_snapshot(sub_active=True))
        window.set_now_playing_layout(layout)
        qtbot.waitUntil(lambda: window.splitter.indexOf(window.panel) == 1)
        QApplication.processEvents()
        assert_mid_order([np.collapse_button, np.badge, np.why_button, np.adjust_button])

        # With subtitles off, Adjust... is hidden and Tab/Shift+Tab skips cleanly to PlayerBar.
        push(qtbot, core, bridge, _playing_inspector_snapshot(sub_active=False))
        QApplication.processEvents()
        assert_mid_order([np.collapse_button, np.badge, np.why_button])

        push(qtbot, core, bridge, _playing_inspector_snapshot(sub_active=True))
        window.collapse_docked_panel()
        QApplication.processEvents()
        assert_mid_order([window.accordion_tab])

        window.accordion_tab.click()
        qtbot.waitUntil(lambda: window.splitter.indexOf(window.panel) == 1)
        QApplication.processEvents()
        assert_mid_order([np.collapse_button, np.badge, np.why_button, np.adjust_button])


@pytest.mark.parametrize("key", [Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_panel_collapse_and_accordion_tab_activate_on_return_and_enter(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    window: MainWindow,
    sent: list[Any],
    key: Qt.Key,
) -> None:
    from chromecastplaylist.ui.main_window import ShortcutGuard
    from helpers.ui import push  # type: ignore[import-not-found]

    push(qtbot, core, bridge, _playing_inspector_snapshot())
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    guard = ShortcutGuard(window)
    app.installEventFilter(guard)
    window.activateWindow()
    try:
        sent.clear()
        # Overlay: Space/Return/Enter on #PanelCollapseButton closes overlay -> expand_button.
        window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
        window.toggle_overlay()
        assert window.overlay_open() and window.collapse_button.hasFocus()
        qtbot.keyClick(window.collapse_button, key)
        assert not window.overlay_open() and window.expand_button.hasFocus()

        # Beside & Below: Space/Return/Enter toggles collapse/expand and moves focus.
        for layout in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW):
            window.set_now_playing_layout(layout)
            window.collapse_button.setFocus()
            qtbot.keyClick(window.collapse_button, key)
            assert window.is_docked_collapsed(layout) and window.accordion_tab.hasFocus()

            qtbot.keyClick(window.accordion_tab, key)
            assert not window.is_docked_collapsed(layout) and window.collapse_button.hasFocus()
        assert not sent
    finally:
        app.removeEventFilter(guard)
