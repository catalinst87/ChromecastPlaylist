# ruff: noqa: F401, F811
"""Desktop Settings view: tabs, fields, Continue card, shortcuts, QSS images (M6.7, M6.13-M6.17)."""

import dataclasses
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QPoint, QRect, QRectF, QSettings, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QHelpEvent, QImage
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QSlider,
    QSpinBox,
    QSystemTrayIcon,
    QToolTip,
    QWidget,
)

from chromecastplaylist import __version__
from chromecastplaylist.core.commands import (
    Command,
    Next,
    Pause,
    PlayItem,
    Previous,
    Seek,
    SetMuted,
    SetVolume,
    Stop,
    UpdateSettings,
)
from chromecastplaylist.core.encoders import VideoQuality
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.events import (
    PlayerState,
    PlaylistInfo,
    PlaylistsState,
    QueueEntry,
    QueueState,
    SettingsChanged,
    Snapshot,
)
from chromecastplaylist.core.extension_listener import ExtensionState
from chromecastplaylist.core.settings import OnQuit, Settings, Theme, UiStyle
from chromecastplaylist.ui import playlist as pl
from chromecastplaylist.ui.about import AboutHeroCard
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.continue_card import ContinueCard, candidate, detail_text
from chromecastplaylist.ui.main_window import (
    DENSITY_KEY,
    REDUCE_EFFECTS_KEY,
    MainWindow,
    NowPlayingLayout,
    Target,
    focus_keeps_key,
    tip_with_key,
)
from chromecastplaylist.ui.notices import error_actions, error_hint, settings_field
from chromecastplaylist.ui.playlist import Density, PlaylistView, motion_allowed, row_rects
from chromecastplaylist.ui.settings_view import (
    ABOUT_TAB,
    APPEARANCE_TAB,
    GITHUB_URL,
    NETWORK_TAB,
    PLAYBACK_TAB,
    WEB_STREAM_TAB,
    SettingsView,
    parse_languages,
)
from chromecastplaylist.ui.sidebar import View
from chromecastplaylist.ui.theme import (
    apply_theme,
    build_qss,
    current_style,
    qss_images,
    set_current_style,
    tokens,
)
from chromecastplaylist.ui.theme.tokens import CONTROL, colors
from chromecastplaylist.ui.tray import APP_NAME, Tray, tooltip
from helpers.ui import (  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]
    CTRL,
    Core,
    Dialogs,
    bridge,
    changed,
    click_action,
    clock,
    core,
    dialogs,
    info,
    lists,  # type: ignore[import-not-found]
    make_window,
    open_settings,  # type: ignore[import-not-found]
    playlist_snap,
    push,
    sent,
    settings_page,
    show,
    snap,
    ui_settings,
    view,
    window,
)

pytestmark = pytest.mark.gui


# ----------------------------------------------------------------------
# M6.7: Settings view bound to the settings service, the Continue card, playback shortcuts and
# the tray icon. Real CoreService with FakeDiscovery/FakeCastAdapter (in-memory settings).

EP1 = QueueEntry("e1", "Episode 1", 734.0)
EP2 = QueueEntry("e2", "Episode 2", 734.0)
FILM = QueueEntry("f1", "Film", None)


SERIES = PlaylistInfo("p1", "Series", (EP1, EP2), remembered_item_id="e2", stopped_at=261.0)
FILMS = PlaylistInfo("p2", "Films", (FILM,), remembered_item_id="f1", stopped_at=0.0)
PLAIN = PlaylistInfo("p3", "Plain", (EP1,))


# ---- candidate rule (pure) ---------------------------------------------------------------------


def test_candidate_is_the_active_playlists_item() -> None:
    c = candidate(lists(SERIES, FILMS, active="p2"))
    assert c is not None and c.entry.item_id == "f1" and c.stopped_at == 0.0  # 0 still counts
    c = candidate(lists(SERIES, FILMS, active="p1"))
    assert c is not None and c.entry == EP2 and c.playlist.name == "Series"


def test_candidate_else_the_first_playlist_in_list_order() -> None:
    c = candidate(lists(PLAIN, FILMS, SERIES, active="p3"))
    assert c is not None and c.playlist.playlist_id == "p2"


def test_no_candidate() -> None:
    assert candidate(Snapshot()) is None
    assert candidate(lists(PLAIN)) is None
    dangling = dataclasses.replace(SERIES, remembered_item_id="gone")
    assert candidate(lists(dangling)) is None


@pytest.mark.parametrize(
    ("state", "hidden"),
    [
        (PlayerState.PLAYING, True),
        (PlayerState.PAUSED, True),
        (PlayerState.LOADING, True),
        (PlayerState.BUFFERING, True),
        (PlayerState.IDLE, False),
        (PlayerState.FINISHED, False),
    ],
)
def test_candidate_hidden_while_it_is_on(state: PlayerState, hidden: bool) -> None:
    s = lists(SERIES, state=state)
    s = dataclasses.replace(s, queue=QueueState(SERIES.entries, "e2"))
    assert (candidate(s) is None) is hidden
    other_on = dataclasses.replace(s, queue=QueueState(SERIES.entries, "e1"))
    assert candidate(other_on) is not None  # another item plays: still offered


def test_detail_text() -> None:
    c = candidate(lists(SERIES))
    assert c is not None
    assert detail_text(c, True) == "Stopped at 4:21 of 12:14 - Series"
    assert detail_text(c, False) == "Starts from the beginning (resume is off in Settings)"
    f = candidate(lists(FILMS))
    assert f is not None and detail_text(f, True) == "Stopped at 0:00 - Films"


# ---- card widget -------------------------------------------------------------------------------


def test_card_resume_sends_play_item_with_resume(qtbot: Any) -> None:
    card = ContinueCard()
    qtbot.addWidget(card)
    card.show_candidate(candidate(lists(SERIES)), True)
    assert not card.isHidden() and card.height() == 72
    assert card.title.text() == "Episode 2"
    assert card.progress.value() == round(261 / 734 * 1000)
    with qtbot.waitSignal(card.commandRequested) as got:
        qtbot.mouseClick(card.resume_button, Qt.MouseButton.LeftButton)
    assert got.args == [PlayItem("e2", resume=True)]
    card.show_candidate(None, True)
    assert card.isHidden()


def test_card_missing_file_cannot_resume(qtbot: Any) -> None:
    gone = dataclasses.replace(SERIES, entries=(EP1, dataclasses.replace(EP2, missing=True)))
    card = ContinueCard()
    qtbot.addWidget(card)
    card.show_candidate(candidate(lists(gone)), True)
    assert not card.resume_button.isEnabled()
    assert card.detail.full_text == "The file was not found."


# ---- in the window -----------------------------------------------------------------------------


def test_window_continue_cards(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    library, playlist = window.library_view.continue_card, window.playlist_view.continue_card
    assert library.isHidden() and playlist.isHidden()  # nothing to continue
    push(qtbot, core, bridge, lists(SERIES, FILMS))
    assert not library.isHidden() and not playlist.isHidden()
    assert playlist.title.text() == "Episode 2"
    qtbot.mouseClick(playlist.resume_button, Qt.MouseButton.LeftButton)
    window.sidebar.select(View.LIBRARY)
    qtbot.mouseClick(library.resume_button, Qt.MouseButton.LeftButton)
    assert sent == [PlayItem("e2", resume=True)] * 2
    # another item of the selected (non-empty) playlist plays: only Library offers it
    s = lists(SERIES, FILMS, state=PlayerState.PLAYING)
    push(qtbot, core, bridge, dataclasses.replace(s, queue=QueueState(SERIES.entries, "e1")))
    assert playlist.isHidden() and not library.isHidden()
    # resume off: the card says so
    with qtbot.waitSignal(bridge.settingsChanged, timeout=5000):
        core.emit(SettingsChanged(Settings(resume_on_play=False)))
    assert "resume is off" in library.detail.full_text


# ---- Settings view -----------------------------------------------------------------------------


def test_parse_languages() -> None:
    assert parse_languages(" en, fr ,,de; it ") == ("en", "fr", "de", "it")
    assert parse_languages("") == ()


def test_settings_change_round_trip(
    qtbot: Any, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    view = settings_page(qtbot, window)
    assert view.resume.isChecked()  # defaults rendered
    changed(qtbot, bridge, lambda: view.resume.click())
    assert bridge.snapshot.settings.resume_on_play is False and not view.resume.isChecked()
    changed(qtbot, bridge, lambda: view.theme.activated.emit(view.theme.findData(Theme.DARK)))
    assert bridge.snapshot.settings.theme is Theme.DARK
    changed(qtbot, bridge, lambda: view.on_quit.activated.emit(1))
    assert bridge.snapshot.settings.on_quit is OnQuit.LEAVE_PLAYING
    changed(qtbot, bridge, lambda: view.quality.activated.emit(2))
    assert bridge.snapshot.settings.video_quality is VideoQuality.QUALITY
    view.subtitle_languages.setText("en, fr")
    changed(qtbot, bridge, view.subtitle_languages.editingFinished.emit)
    assert bridge.snapshot.settings.subtitle_languages == ("en", "fr")
    changed(qtbot, bridge, lambda: view.port_last.setValue(8200))
    first = bridge.snapshot.settings.server_port_first
    assert sent[-1] == UpdateSettings(server_port_first=first, server_port_last=8200)
    assert sent == [
        UpdateSettings(resume_on_play=False),
        UpdateSettings(theme=Theme.DARK),
        UpdateSettings(on_quit=OnQuit.LEAVE_PLAYING),
        UpdateSettings(video_quality=VideoQuality.QUALITY),
        UpdateSettings(subtitle_languages=("en", "fr")),
        UpdateSettings(server_port_first=first, server_port_last=8200),
    ]
    assert all(type(c.theme) is Theme for c in sent if isinstance(c, UpdateSettings) and c.theme)
    view.subtitle_languages.editingFinished.emit()  # no edit: nothing sent
    assert len(sent) == 6


def test_settings_follow_the_core(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    view = window.settings_view
    with qtbot.waitSignal(bridge.settingsChanged, timeout=5000):
        core.emit(SettingsChanged(Settings(audio_languages=("de",), web_port=9000)))
    assert view.audio_languages.text() == "de" and view.web_port.value() == 9000


def test_rejected_value_shows_under_the_field_and_reverts(
    qtbot: Any, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    view = settings_page(qtbot, window)
    view.audio_languages.setText("en, 12!")
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000):
        view.audio_languages.editingFinished.emit()
    error = view.errors["audio_languages"]
    assert error.isVisible() and error.text() == user_text("language_invalid")
    assert view.audio_languages.text() == "" and view.audio_languages.property("invalid") == "true"
    assert window.banner.isHidden()
    # ports: first above last
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000):
        view.port_first.setValue(9999)
    assert view.errors["server_ports"].isVisible()
    assert view.port_first.value() == bridge.snapshot.settings.server_port_first
    # a good change clears the messages
    view.audio_languages.setText("en")
    changed(qtbot, bridge, view.audio_languages.editingFinished.emit)
    assert not view.errors["audio_languages"].isVisible()
    assert view.audio_languages.property("invalid") == "false"


def test_settings_error_elsewhere_is_a_banner(
    qtbot: Any, bridge: CoreBridge, window: MainWindow
) -> None:
    view = window.settings_view
    view.web_bind.setText("not an address")
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000):
        view.web_bind.editingFinished.emit()  # sent, but the view is not the one shown
    assert window.banner.isVisible() and window.banner.code == "web_bind_invalid"


def test_dialog_fields(
    qtbot: Any, bridge: CoreBridge, window: MainWindow, sent: list[Command], tmp_path: Path
) -> None:
    view = settings_page(qtbot, window)
    pins: list[str | None] = [None, "123456"]
    view.dialogs.pin = lambda: pins.pop(0)  # type: ignore[method-assign]
    view.pin_button.click()  # cancelled
    assert sent == []
    view.pin_button.click()
    qtbot.waitUntil(lambda: bool(sent))
    assert sent == [UpdateSettings(web_pin="123456")]
    assert "123456" not in repr(sent[0])
    root = str(tmp_path)
    view.dialogs.folder = lambda _title: root  # type: ignore[method-assign]
    changed(qtbot, bridge, view.add_root.click)
    assert bridge.snapshot.settings.web_roots == (root,) and view.roots.count() == 1
    view.roots.setCurrentRow(0)
    changed(qtbot, bridge, view.remove_root.click)
    assert bridge.snapshot.settings.web_roots == () and not view.remove_root.isEnabled()
    changed(qtbot, bridge, view.temp_browse.click)
    assert bridge.snapshot.settings.temp_dir == root
    changed(qtbot, bridge, view.temp_default.click)
    assert bridge.snapshot.settings.temp_dir == ""
    view.dialogs.program = lambda: "/usr/bin/ffmpeg"  # type: ignore[method-assign]
    changed(qtbot, bridge, view.ffmpeg_browse.click)
    assert bridge.snapshot.settings.ffmpeg_path == "/usr/bin/ffmpeg"
    changed(qtbot, bridge, view.ffmpeg_default.click)
    assert bridge.snapshot.settings.ffmpeg_path == ""


def test_style_button_opens_the_dialog(qtbot: Any, window: MainWindow) -> None:
    view = settings_page(qtbot, window)
    view.style_button.click()
    assert window.subtitle_dialog is not None and window.subtitle_dialog.isVisible()
    window.subtitle_dialog.close()


def test_label_column_is_200(qtbot: Any, window: MainWindow) -> None:
    view = settings_page(qtbot, window)
    labels = [w for w in view.findChildren(QWidget) if w.minimumWidth() == 200]
    assert len(labels) >= 15


# ---- shortcuts ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("keys", "command"),
    [
        ((Qt.Key.Key_Space,), Pause()),
        ((Qt.Key.Key_N,), Next()),
        ((Qt.Key.Key_P,), Previous()),
        ((Qt.Key.Key_X,), Stop()),
        ((Qt.Key.Key_M,), SetMuted(True)),
        ((Qt.Key.Key_Right,), Seek(271.0)),
        ((Qt.Key.Key_Left,), Seek(251.0)),
        ((Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier), Seek(321.0)),
        ((Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier), Seek(201.0)),
        ((Qt.Key.Key_Up,), SetVolume(0.55)),
        ((Qt.Key.Key_Down,), SetVolume(0.45)),
    ],
)
def test_playback_keys(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    window: MainWindow,
    sent: list[Command],
    keys: tuple[Any, ...],
    command: Command,
) -> None:
    push(qtbot, core, bridge, snap())
    qtbot.keyClick(window, *keys)
    assert sent == [command]


def test_keys_do_nothing_without_a_device(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    push(qtbot, core, bridge, snap(selected=None))
    for key in (Qt.Key.Key_Space, Qt.Key.Key_N, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_M):
        qtbot.keyClick(window, key)
    assert sent == []


def test_seek_left_stops_at_zero(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    push(qtbot, core, bridge, snap(position=4.0))
    qtbot.keyClick(window, Qt.Key.Key_Left)
    push(qtbot, core, bridge, snap(level=0.98))
    qtbot.keyClick(window, Qt.Key.Key_Up)
    assert sent == [Seek(0.0), SetVolume(1.0)]


def test_text_field_keeps_single_keys(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    push(qtbot, core, bridge, snap())
    edit = settings_page(qtbot, window).web_bind
    edit.clear()
    qtbot.keyClicks(edit, "nmpx s")
    qtbot.keyClick(edit, Qt.Key.Key_Left)
    assert edit.text() == "nmpx s" and edit.cursorPosition() == 5
    assert sent == []


def test_list_keeps_arrows_but_not_space(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    push(qtbot, core, bridge, snap())
    view = window.playlist_view.list
    qtbot.keyClick(view, Qt.Key.Key_Down)
    qtbot.keyClick(view, Qt.Key.Key_Up)
    assert sent == []
    qtbot.keyClick(view, Qt.Key.Key_Space)
    assert sent == [Pause()]


@pytest.mark.parametrize(
    ("widget", "key", "kept"),
    [
        (QLineEdit, Qt.Key.Key_N, True),
        (QSpinBox, Qt.Key.Key_Up, True),
        (QComboBox, Qt.Key.Key_Space, True),
        (QListView, Qt.Key.Key_Down, True),
        (QListView, Qt.Key.Key_Space, False),
        (QListView, Qt.Key.Key_N, False),
        (QSlider, Qt.Key.Key_Right, True),
        (QSlider, Qt.Key.Key_Space, False),
        (QPushButton, Qt.Key.Key_Space, True),
        (QCheckBox, Qt.Key.Key_Space, True),
        (QPushButton, Qt.Key.Key_Right, False),
        (QWidget, Qt.Key.Key_Space, False),
        (QLineEdit, Qt.Key.Key_F11, False),  # not a single-key shortcut
    ],
)
def test_focus_keeps_key(qtbot: Any, widget: type[QWidget], key: Qt.Key, kept: bool) -> None:
    w = widget()
    qtbot.addWidget(w)
    assert focus_keeps_key(w, key, Qt.KeyboardModifier.NoModifier) is kept
    assert focus_keeps_key(w, key, Qt.KeyboardModifier.ControlModifier) is False


# ---- tray ----------------------------------------------------------------------------------------


def test_tooltip() -> None:
    assert tooltip(Snapshot()) == APP_NAME
    assert tooltip(snap()) == "Tears of Steel - Living Room TV"
    assert tooltip(snap(with_plan=None)) == APP_NAME
    assert tooltip(snap(selected=None)) == APP_NAME


def test_no_tray_means_a_normal_minimize(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    if QSystemTrayIcon.isSystemTrayAvailable():
        pytest.skip("this desktop has a tray")
    assert window.tray is None
    window.showMinimized()
    qtbot.wait(50)
    assert window.isVisible()


@pytest.fixture
def tray_window(qtbot: Any, monkeypatch: pytest.MonkeyPatch, make_window: Any) -> MainWindow:
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    win: MainWindow = make_window()
    assert win.tray is not None
    return win


def test_tray_menu_and_window_toggle(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    tray_window: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = tray_window
    tray = window.tray
    assert tray is not None
    got: list[Command] = []
    monkeypatch.setattr(window.bridge, "dispatch", lambda c: got.append(c) or True)
    window.ui_settings.setValue("web/noticeShown", True)  # M7.16.4: the notice was accepted
    push(qtbot, core, bridge, snap())
    texts = [a.text() for a in tray.menu.actions() if not a.isSeparator() and a.isVisible()]
    assert texts == [
        "Hide window",
        "Pause",
        "Next",
        "Previous",
        "Web interface",
        user_text("power_unavailable"),
        "Shut down after current file",
        "Shut down computer now...",
        "Quit",
    ]
    assert tray.toolTip() == "Tears of Steel - Living Room TV"
    tray.play_action.trigger()
    tray.next_action.trigger()
    tray.previous_action.trigger()
    tray.web_action.trigger()
    assert got == [Pause(), Next(), Previous(), UpdateSettings(web_interface_enabled=True)]
    tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)  # left click: hide
    assert not window.isVisible() and tray.show_action.text() == "Show window"
    tray.show_action.trigger()
    qtbot.waitUntil(window.isVisible)
    assert tray.show_action.text() == "Hide window"


def test_minimize_hides_to_the_tray(qtbot: Any, tray_window: MainWindow) -> None:
    window = tray_window
    assert window.tray is not None
    if not window.tray.isVisible():
        pytest.skip("the tray icon cannot show on this platform")
    window.showMinimized()
    qtbot.waitUntil(lambda: not window.isVisible())
    window.toggle_window()  # restore from the tray
    qtbot.waitUntil(lambda: window.isVisible() and not window.isMinimized())


def test_candidate_tester_hostile_and_fallthrough() -> None:
    nullpos = dataclasses.replace(SERIES, stopped_at=None)  # id set, position missing
    c = candidate(lists(nullpos))
    assert c is not None and c.stopped_at == 0.0
    assert detail_text(c, True) == "Stopped at 0:00 of 12:14 - Series"
    dangling = dataclasses.replace(SERIES, remembered_item_id="gone")
    c = candidate(lists(dangling, FILMS, active="p1"))  # active one dangles: next one is offered
    assert c is not None and c.playlist.playlist_id == "p2"


def test_tester_close_quits_with_and_without_tray(
    qtbot: Any,
    window: MainWindow,
    tray_window: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QCoreApplication

    calls: list[int] = []
    monkeypatch.setattr(QCoreApplication, "quit", staticmethod(lambda: calls.append(1)))
    for win in (window, tray_window):
        win.close()
    assert calls == [1, 1]


def test_tester_tray_quit_works_while_hidden(
    qtbot: Any, make_window: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import QCoreApplication

    calls: list[int] = []
    monkeypatch.setattr(QCoreApplication, "quit", staticmethod(lambda: calls.append(1)))
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    win: MainWindow = make_window()  # built after the patch: the tray binds quit at build time
    assert win.tray is not None
    win.hide()
    win.tray.quit_action.trigger()
    assert calls == [1]


# ---- regression: Continue card and long names never raise the window minimum (designer D1, D2) --


@pytest.mark.parametrize("page", [View.LIBRARY, View.PLAYLIST])
def test_below_continue_card_keeps_minimum_height_and_panel(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, page: View
) -> None:
    from chromecastplaylist.ui.main_window import PANEL_MIN, NowPlayingLayout
    from chromecastplaylist.ui.theme import tokens

    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    window.resize(*tokens.MIN_WINDOW)
    qtbot.waitUntil(lambda: window.height() == tokens.MIN_WINDOW[1], timeout=3000)
    push(qtbot, core, bridge, lists(SERIES, FILMS))
    window.sidebar.select(page)
    card = (
        window.library_view.continue_card
        if page is View.LIBRARY
        else window.playlist_view.continue_card
    )
    assert not card.isHidden()
    qtbot.waitUntil(lambda: window.minimumSizeHint().height() <= tokens.MIN_WINDOW[1], timeout=3000)
    qtbot.waitUntil(lambda: window.splitter.sizes()[1] >= PANEL_MIN["below"], timeout=3000)
    panel = window.now_playing
    assert (
        panel.height() >= panel.minimumSizeHint().height()
        or window.panel_body.verticalScrollBar().maximum() == 0
    )
    top = panel.mapTo(window, panel.rect().topLeft()).y()
    assert top >= 0 and top + panel.height() <= window.height()


def test_beside_long_playlist_name_keeps_minimum_width(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    from chromecastplaylist.ui.main_window import NowPlayingLayout

    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    long = PlaylistInfo("p1", "The Expanse season one complete box set extended", (EP1, EP2))
    assert len(long.name) >= 40
    push(qtbot, core, bridge, lists(long))
    for page in (View.PLAYLIST, View.LIBRARY):
        window.sidebar.select(page)
        qtbot.wait(50)
        assert window.minimumSizeHint().width() <= 1100, page


# ----------------------------------------------------------------------
# M6.13: combo arrow and check tick (QSS images), elided Continue detail, tray tile icon,
# Density and Reduce effects (UI-only settings) and shortcut keys in tooltips. Offscreen grabs.


# Was autouse in the M6.13 file; its tests now request it with usefixtures.
@pytest.fixture
def _restore(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A private cache directory for the theme images; theme and Reduce effects put back."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    app = qapp
    sheet, palette, style = app.styleSheet(), app.palette(), current_style()
    yield
    pl.set_reduce_effects(False)
    set_current_style(style)
    app.setStyleSheet(sheet)
    app.setPalette(palette)


def _dist(c: QColor, hex_colour: str) -> int:
    t = QColor(hex_colour)
    return abs(c.red() - t.red()) + abs(c.green() - t.green()) + abs(c.blue() - t.blue())


def _ink(image: QImage, ink: str, fill: str, box: tuple[int, int, int, int]) -> int:
    """Pixels in ``box`` (x0, y0, x1, y1) closer to ``ink`` than to the ``fill`` around them."""
    x0, y0, x1, y1 = box
    pixels = (image.pixelColor(x, y) for x in range(x0, x1) for y in range(y0, y1))
    return sum(p.alpha() == 255 and _dist(p, ink) < _dist(p, fill) for p in pixels)


def _accent_box(image: QImage, accent: str) -> tuple[int, int, int, int]:
    """The bounding box of the accent-filled check indicator."""
    hits = [
        (x, y)
        for x in range(image.width())
        for y in range(image.height())
        if _dist(image.pixelColor(x, y), accent) < 30
    ]
    assert hits, "no accent fill: the box is not drawn checked"
    xs, ys = [x for x, _ in hits], [y for _, y in hits]
    return min(xs) + 2, min(ys) + 2, max(xs) - 1, max(ys) - 1  # inside the 1 px border


# ---- M6.13.1 / M6.13.4: QSS images ----------------------------------------------------------


@pytest.mark.usefixtures("_restore")
@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_qss_images_are_recoloured_files(scheme: str, tmp_path: Path) -> None:
    images = qss_images(scheme)  # type: ignore[arg-type]
    assert set(images) == {
        "combo_arrow",
        "combo_arrow_disabled",
        "check_mark",
        "switch_off",
        "switch_on",
    }
    c = colors(scheme)  # type: ignore[arg-type]
    for key, role in (
        ("combo_arrow", "text-secondary"),
        ("combo_arrow_disabled", "text-disabled"),
        ("check_mark", "accent-contrast"),
        ("switch_off", "text-secondary"),  # the switch thumbs (M11.22, spec 5.11.2)
        ("switch_on", "accent-contrast"),
    ):
        path = Path(images[key].removeprefix('url("').removesuffix('")'))
        assert path.is_relative_to(tmp_path / "cache")
        text = path.read_text()
        assert c[role] in text and "currentColor" not in text
    qss = build_qss(scheme, images)  # type: ignore[arg-type]
    assert f"QComboBox::down-arrow {{ image: {images['combo_arrow']};" in qss
    assert f"QCheckBox::indicator:checked {{ image: {images['check_mark']}; }}" in qss
    for key in ("switch_off", "switch_on"):
        assert f"image: {images[key]}; }}" in qss
    assert 'cx="10"' in Path(images["switch_off"][5:-2]).read_text()  # thumb left when off
    assert 'cx="26"' in Path(images["switch_on"][5:-2]).read_text()  # right when on
    assert qss_images(scheme) == images  # type: ignore[arg-type]  # written once, reused


@pytest.mark.usefixtures("_restore")
def test_qss_without_images_draws_none() -> None:
    qss = build_qss("dark")
    assert "QComboBox::down-arrow { image: none;" in qss
    assert "url(" not in qss


@pytest.mark.usefixtures("_restore")
def test_unwritable_cache_leaves_the_images_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("XDG_CACHE_HOME", str(blocker))  # a file: no directory can be made in it
    assert qss_images("dark") == {}


@pytest.mark.usefixtures("_restore")
@pytest.mark.parametrize("theme", [Theme.DARK, Theme.LIGHT])
def test_combo_box_shows_its_arrow(qtbot: Any, theme: Theme) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    scheme = apply_theme(app, theme)
    c = colors(scheme)
    box = QComboBox()
    box.addItems(["Alpha"])
    qtbot.addWidget(box)
    box.resize(200, 36)
    box.show()
    qtbot.waitExposed(box)
    area = (178, 8, 194, 28)  # the 24 px drop-down area, clear of the rounded border
    assert _ink(box.grab().toImage(), c["text-secondary"], c["surface"], area) >= 8
    box.setEnabled(False)
    assert _ink(box.grab().toImage(), c["text-disabled"], c["surface"], area) >= 8
    box.setEnabled(True)
    app.setStyleSheet(build_qss(scheme))  # no images: no arrow (what D6 reported)
    assert _ink(box.grab().toImage(), c["text-secondary"], c["surface"], area) == 0


@pytest.mark.usefixtures("_restore")
@pytest.mark.parametrize("theme", [Theme.DARK, Theme.LIGHT])
def test_checked_box_shows_a_tick(qtbot: Any, theme: Theme) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    scheme = apply_theme(app, theme)
    c = colors(scheme)
    box = QCheckBox("Resume")
    box.setChecked(True)
    qtbot.addWidget(box)
    box.show()
    qtbot.waitExposed(box)
    checked = box.grab().toImage()
    inside = _accent_box(checked, c["accent"])
    assert inside[2] - inside[0] >= 12  # the 18 px indicator
    assert _ink(checked, c["accent-contrast"], c["accent"], inside) >= 10  # the tick
    app.setStyleSheet(build_qss(scheme))  # no images: a plain filled square (what D10 reported)
    plain = box.grab().toImage()
    assert _ink(plain, c["accent-contrast"], c["accent"], _accent_box(plain, c["accent"])) == 0


# ---- M6.13.2: Continue card detail elided -----------------------------------------------------


@pytest.mark.usefixtures("_restore")
def test_continue_detail_is_elided(qtbot: Any) -> None:
    long_name = "The Expanse season one, two and three, all episodes in order " * 2
    series = PlaylistInfo(
        "p1",
        long_name,
        (QueueEntry("e1", "Episode 1", 734.0),),
        remembered_item_id="e1",
        stopped_at=261.0,
    )
    card = ContinueCard()
    qtbot.addWidget(card)
    card.show_candidate(candidate(lists(series)), True)
    card.resize(520, card.height())
    card.show()
    qtbot.waitExposed(card)
    shown = card.detail.text()
    assert shown.endswith("…") and len(shown) < len(card.detail.full_text)
    assert card.detail.full_text.endswith(long_name)
    assert card.detail.toolTip() == card.detail.full_text
    metrics = card.detail.fontMetrics()
    assert metrics.horizontalAdvance(shown) <= card.detail.width()


# ---- M6.13.3: tray icon (since M9.7 the mono app glyph; see tests/test_app_icon.py) ---------


@pytest.mark.usefixtures("_restore")
def test_tray_icon_follows_a_theme_change(qtbot: Any) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    apply_theme(app, Theme.DARK)
    tray = Tray(
        app,
        toggle_window=lambda: None,
        play_pause=lambda: None,
        next_item=lambda: None,
        previous_item=lambda: None,
        quit_app=lambda: None,
    )
    dark = tray.icon().pixmap(32, 32).toImage()
    apply_theme(app, Theme.LIGHT)
    tray.refresh_icon()
    assert tray.icon().pixmap(32, 32).toImage() != dark
    tray.deleteLater()


@pytest.mark.usefixtures("_restore")
def test_window_recolours_the_tray_on_theme_change(qtbot: Any, window: MainWindow) -> None:
    if window.tray is None:  # offscreen has no tray: give the window one to recolour
        window.tray = Tray(
            window,
            toggle_window=lambda: None,
            play_pause=lambda: None,
            next_item=lambda: None,
            previous_item=lambda: None,
            quit_app=lambda: None,
        )
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    apply_theme(app, Theme.DARK)
    before = window.tray.icon().cacheKey()
    apply_theme(app, Theme.LIGHT)
    qtbot.waitUntil(lambda: window.tray is not None and window.tray.icon().cacheKey() != before)


# ---- M6.13.5: Density ------------------------------------------------------------------------


@pytest.mark.usefixtures("_restore")
@pytest.mark.parametrize(
    ("density", "height"),
    [(Density.COMPACT, 32), (Density.STANDARD, 40), (Density.COMFORTABLE, 48)],
)
def test_density_sets_the_row_height(
    qtbot: Any, view: PlaylistView, density: Density, height: int
) -> None:
    view.show_state(playlist_snap(info(n=5)))
    view.list.set_density(density)
    rects = [view.list.visualRect(view.model.index(i)) for i in range(5)]
    assert {r.height() for r in rects} == {height + pl.ROW_GAP}
    assert rects[1].top() == rects[0].bottom() + 1  # laid out again, no overlap or gap
    parts = row_rects(rects[0])
    assert parts.body.height() == height
    assert parts.play.top() >= parts.body.top() and parts.play.bottom() <= parts.body.bottom()


@pytest.mark.usefixtures("_restore")
def test_density_from_settings_view_is_saved_and_restored(
    qtbot: Any,
    window: MainWindow,
    ui_settings: QSettings,
    make_window: Any,
) -> None:
    combo = window.settings_view.density
    assert combo.currentData() == Density.STANDARD
    with qtbot.waitSignal(window.settings_view.densityChosen) as got:
        combo.setCurrentIndex(combo.findData(Density.COMFORTABLE))
        combo.activated.emit(combo.currentIndex())
    assert got.args == [Density.COMFORTABLE]
    assert window.playlist_view.list.row_delegate.row_height == CONTROL["row-comfortable"]
    assert window.queue_view.list.row_delegate.row_height == CONTROL["row-comfortable"]
    assert ui_settings.value(DENSITY_KEY) == "comfortable"
    again = make_window()
    assert again.density is Density.COMFORTABLE
    assert again.settings_view.density.currentData() == Density.COMFORTABLE
    assert again.playlist_view.list.row_delegate.row_height == CONTROL["row-comfortable"]


@pytest.mark.usefixtures("_restore")
def test_unknown_stored_density_is_standard(
    qtbot: Any, ui_settings: QSettings, make_window: Any
) -> None:
    ui_settings.setValue(DENSITY_KEY, "huge")
    win = make_window()
    assert win.density is Density.STANDARD
    assert win.playlist_view.list.row_delegate.row_height == CONTROL["row"]


# ---- M6.13.5: Reduce effects -------------------------------------------------------------------


@pytest.mark.usefixtures("_restore")
def test_reduce_effects_stops_motion_and_is_saved(
    qtbot: Any, window: MainWindow, ui_settings: QSettings, make_window: Any
) -> None:
    box = window.settings_view.reduce_effects
    assert not box.isChecked()
    with qtbot.waitSignal(window.settings_view.reduceEffectsToggled):
        box.click()
    assert window.reduce_effects is True
    assert motion_allowed() is False
    assert ui_settings.value(REDUCE_EFFECTS_KEY, type=bool) is True
    again = make_window()
    assert again.reduce_effects is True and again.settings_view.reduce_effects.isChecked()
    with qtbot.waitSignal(again.settings_view.reduceEffectsToggled):
        again.settings_view.reduce_effects.click()
    assert motion_allowed() is QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateCombo)
    assert ui_settings.value(REDUCE_EFFECTS_KEY, type=bool) is False


@pytest.mark.usefixtures("_restore")
def test_reduce_effects_keeps_the_loader_still(qtbot: Any, view: PlaylistView) -> None:
    pl.set_reduce_effects(True)
    view.show_state(playlist_snap(info(), current="i0", state=PlayerState.LOADING))
    assert not view.list._spin.isActive()
    assert view.list.row_delegate.spin_angle == 0


@pytest.mark.usefixtures("_restore")
def test_reduce_effects_stops_a_running_spinner(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = window.playlist_view.list
    monkeypatch.setattr(QApplication, "isEffectEnabled", staticmethod(lambda _e: True))
    rows._spin.start()  # as if the current row were loading
    window.set_reduce_effects(True)
    assert not rows._spin.isActive() and rows.row_delegate.spin_angle == 0


@pytest.mark.usefixtures("_restore")
def test_reduce_effects_removes_the_current_row_glow(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(playlist_snap(info(), current="i0", state=PlayerState.PAUSED))
    rect = view.list.visualRect(view.model.index(0))
    glow = view.list.viewport().grab(rect).toImage()
    pl.set_reduce_effects(True)
    view.list.viewport().update()
    flat = view.list.viewport().grab(rect).toImage()
    assert glow != flat
    pl.set_reduce_effects(False)
    assert view.list.viewport().grab(rect).toImage() == glow


# ---- M6.13.5: shortcut keys in tooltips ----------------------------------------------------------


@pytest.mark.usefixtures("_restore")
def test_tip_with_key(window: MainWindow) -> None:
    bar = window.player_bar
    bar.next_button.setEnabled(True)
    bar.next_button.setToolTip("Next")
    assert tip_with_key(bar.next_button) == "Next (N)"
    bar.next_button.setEnabled(False)
    assert tip_with_key(bar.next_button) is None  # its own "Choose a device first" stands
    assert tip_with_key(window.sidebar.buttons[View.SETTINGS]) == "Settings (Ctrl+,)"
    assert tip_with_key(window.sidebar.buttons[View.QUEUE]).endswith("(Ctrl+2)")  # type: ignore[union-attr]
    assert tip_with_key(window.add_button) is None  # no shortcut of its own


@pytest.mark.usefixtures("_restore")
@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("play_button", "Space"),
        ("previous_button", "P"),
        ("next_button", "N"),
        ("stop_button", "X"),
        ("volume_button", "M"),
        ("subtitles_button", "S"),
        ("audio_button", "A"),
    ],
)
def test_player_bar_controls_name_their_key(window: MainWindow, name: str, key: str) -> None:
    button = getattr(window.player_bar, name)
    button.setEnabled(True)
    tip = tip_with_key(button)
    assert tip is not None and tip.endswith(f"({key})")


@pytest.mark.usefixtures("_restore")
def test_tooltip_event_shows_the_key(qtbot: Any, window: MainWindow) -> None:
    button = window.sidebar.buttons[View.LIBRARY]
    event = QHelpEvent(QHelpEvent.Type.ToolTip, QPoint(5, 5), button.mapToGlobal(QPoint(5, 5)))
    QApplication.sendEvent(button, event)
    qtbot.waitUntil(lambda: QToolTip.text() == "Library (Ctrl+3)", timeout=2000)
    QToolTip.hideText()


# ---- tester additions ----------------------------------------------------------------------


@pytest.mark.usefixtures("_restore")
def test_cache_path_with_spaces_and_unicode_still_draws_the_arrow(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "ca che ü 漢"))
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    scheme = apply_theme(app, Theme.DARK)
    c = colors(scheme)
    box = QComboBox()
    box.addItems(["Alpha"])
    qtbot.addWidget(box)
    box.resize(200, 36)
    box.show()
    qtbot.waitExposed(box)
    assert _ink(box.grab().toImage(), c["text-secondary"], c["surface"], (178, 8, 194, 28)) >= 8


@pytest.mark.usefixtures("_restore")
def test_read_only_cache_dir_leaves_images_out_and_theme_still_applies(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as a user that ignores permissions")
        monkeypatch.setenv("XDG_CACHE_HOME", str(ro))
        assert qss_images("light") == {}
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        apply_theme(app, Theme.LIGHT)
        assert "url(" not in app.styleSheet()
    finally:
        ro.chmod(0o700)


@pytest.mark.usefixtures("_restore")
def test_tooltip_key_is_not_doubled_and_not_stored(window: MainWindow) -> None:
    button = window.player_bar.next_button
    button.setEnabled(True)
    button.setToolTip("Next")
    assert tip_with_key(button) == "Next (N)"
    assert tip_with_key(button) == "Next (N)"  # asking twice does not stack keys
    assert button.toolTip() == "Next"  # the stored tooltip is untouched


# ----------------------------------------------------------------------
# M6.15 tester: the "Connect to the last device at start-up" checkbox (Settings > Playback).
__all__ = ["bridge", "clock", "core", "make_window", "sent", "ui_settings", "window"]


def test_connect_last_checkbox_round_trip(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    view = settings_page(qtbot, window)
    box = view.connect_last
    assert box.isChecked() and box.text() == "Connect to the last device at start-up"
    assert box.isVisible() and box.isEnabled()
    changed(qtbot, bridge, box.click)
    assert sent == [UpdateSettings(connect_last_device=False)]
    assert bridge.snapshot.settings.connect_last_device is False and not box.isChecked()
    with qtbot.waitSignal(bridge.settingsChanged, timeout=5000):
        core.emit(SettingsChanged(Settings(connect_last_device=True)))
    assert box.isChecked() and len(sent) == 1  # rendering a change sends nothing back


# ----------------------------------------------------------------------
# M6.17: Settings in tabs (spec 5.13.1-5.13.4): tab contents, keyboard, field errors and banner
# actions open the right tab, the view's minimum height stays small.

ALT = Qt.KeyboardModifier.AltModifier


def sections(view: SettingsView, tab: int) -> list[str]:
    page = view.pages[tab].widget()
    return [g.title() for g in page.findChildren(QGroupBox)]


def on_screen(view: SettingsView, tab: int, widget: QWidget) -> bool:
    viewport = view.pages[tab].viewport()
    box = QRect(widget.mapTo(viewport, QPoint(0, 0)), widget.size())
    return viewport.rect().contains(box)


# ---- M6.17.1 tabs ------------------------------------------------------------------------------


def test_five_tabs_in_order_with_their_sections(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    assert view.tabs.objectName() == "SettingsTabs" and view.tabs.documentMode()
    assert [view.tabs.tabText(i) for i in range(view.tabs.count())] == [
        "&Playback",
        "&Appearance",
        "&Network",
        "&Web stream",
        "A&bout",
    ]
    assert view.tabs.currentIndex() == PLAYBACK_TAB
    assert sections(view, PLAYBACK_TAB) == ["Playback", "Subtitles and audio"]
    assert sections(view, APPEARANCE_TAB) == ["Appearance", "Advanced"]
    assert sections(view, NETWORK_TAB) == ["Network", "Web interface"]
    assert sections(view, WEB_STREAM_TAB) == ["Browser extension", "Playback"]
    assert sections(view, ABOUT_TAB) == []
    assert view.pages[ABOUT_TAB].widget().isAncestorOf(view.about_hero)
    assert view.pages[ABOUT_TAB].widget().isAncestorOf(view.about_signal)
    for key, field in view.fields.items():  # the key -> tab map matches the layout
        assert view.pages[view.tab_of[key]].widget().isAncestorOf(field), key
    assert view.tab_of["connect_last_device"] == PLAYBACK_TAB
    assert view.tab_of["ffmpeg_path"] == view.tab_of["temp_cap_gib"] == APPEARANCE_TAB
    assert view.tab_of["server_ports"] == view.tab_of["web_roots"] == NETWORK_TAB
    assert view.tab_of["extension_status"] == WEB_STREAM_TAB


def test_connect_last_tooltip(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    tip = "Uses the device you used last, as soon as it is found on the network"
    assert view.connect_last.toolTip() == tip


def test_tab_memory_and_cycle_wraps(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    view.cycle_tab(-1)
    assert view.tabs.currentIndex() == ABOUT_TAB
    view.cycle_tab(1)
    assert view.tabs.currentIndex() == PLAYBACK_TAB


def test_view_minimum_stays_small_and_window_keeps_its_size(qtbot: Any, window: MainWindow) -> None:
    size = window.size()
    view = open_settings(qtbot, window)
    for tab in range(view.tabs.count()):
        view.tabs.setCurrentIndex(tab)
        qtbot.wait(20)
        assert window.size() == size
    assert window.minimumSize().width() == tokens.MIN_WINDOW[0]
    assert window.minimumSize().height() == tokens.MIN_WINDOW[1]
    # the pages shrink: Settings never sets the view pane minimum (the Library view did, 114)
    others = [window.stack.widget(i) for i in range(window.stack.count())]
    others.remove(view)
    assert view.minimumSizeHint().height() <= max(w.minimumSizeHint().height() for w in others)
    assert window.stack.minimumSizeHint().height() == max(
        w.minimumSizeHint().height() for w in others
    )
    tallest = max(p.widget().minimumSizeHint().height() for p in view.pages)
    assert window.view_pane.minimumHeight() < tallest


def test_last_tab_kept_when_settings_is_reopened(qtbot: Any, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    window.sidebar.select(View.LIBRARY)
    open_settings(qtbot, window)
    assert view.tabs.currentIndex() == NETWORK_TAB


# ---- keyboard (5.13.2) -------------------------------------------------------------------------


def test_ctrl_tab_cycles_settings_tabs_only_in_settings(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    playlist_steps: list[int] = []
    monkeypatch.setattr(window.playlist_view, "cycle_tab", playlist_steps.append)
    view = open_settings(qtbot, window)
    view.resume.setFocus()
    qtbot.keyClick(view.resume, Qt.Key.Key_Tab, CTRL)
    assert view.tabs.currentIndex() == APPEARANCE_TAB
    qtbot.keyClick(QApplication.focusWidget() or window, Qt.Key.Key_Backtab, CTRL)
    qtbot.keyClick(QApplication.focusWidget() or window, Qt.Key.Key_Backtab, CTRL)
    assert view.tabs.currentIndex() == ABOUT_TAB  # wrapped
    assert playlist_steps == []
    window.sidebar.select(View.PLAYLIST)
    qtbot.keyClick(window, Qt.Key.Key_Tab, CTRL)
    assert playlist_steps == [1] and view.tabs.currentIndex() == ABOUT_TAB


def test_ctrl_page_keys_cycle_from_a_field(qtbot: Any, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    view.subtitle_languages.setFocus()
    qtbot.keyClick(view.subtitle_languages, Qt.Key.Key_PageDown, CTRL)
    assert view.tabs.currentIndex() == APPEARANCE_TAB
    view.temp_cap.setFocus()  # a spin box eats a plain PageDown; the shortcut comes first
    qtbot.keyClick(view.temp_cap, Qt.Key.Key_PageUp, CTRL)
    assert view.tabs.currentIndex() == PLAYBACK_TAB


def test_ctrl_tab_keeps_focus_on_the_tab_row(qtbot: Any, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    bar = view.tabs.tabBar()
    bar.setFocus()
    qtbot.keyClick(bar, Qt.Key.Key_Tab, CTRL)
    assert view.tabs.currentIndex() == APPEARANCE_TAB and bar.hasFocus()
    qtbot.keyClick(bar, Qt.Key.Key_Right)  # arrows on the tab row (Qt default)
    assert view.tabs.currentIndex() == NETWORK_TAB
    qtbot.keyClick(bar, Qt.Key.Key_Right)
    assert view.tabs.currentIndex() == WEB_STREAM_TAB
    qtbot.keyClick(bar, Qt.Key.Key_Right)
    assert view.tabs.currentIndex() == ABOUT_TAB
    qtbot.keyClick(bar, Qt.Key.Key_Home)
    assert view.tabs.currentIndex() == PLAYBACK_TAB
    qtbot.keyClick(bar, Qt.Key.Key_End)
    assert view.tabs.currentIndex() == ABOUT_TAB and bar.hasFocus()


def test_alt_mnemonics_focus_the_tab_only_in_settings(qtbot: Any, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    view.resume.setFocus()
    qtbot.keyClick(view.resume, Qt.Key.Key_N, ALT)
    assert view.tabs.currentIndex() == NETWORK_TAB and view.tabs.tabBar().hasFocus()
    qtbot.keyClick(view.tabs.tabBar(), Qt.Key.Key_B, ALT)
    assert view.tabs.currentIndex() == ABOUT_TAB and view.tabs.tabBar().hasFocus()
    qtbot.keyClick(view.tabs.tabBar(), Qt.Key.Key_A, ALT)
    assert view.tabs.currentIndex() == APPEARANCE_TAB
    qtbot.keyClick(view.tabs.tabBar(), Qt.Key.Key_W, ALT)
    assert view.tabs.currentIndex() == WEB_STREAM_TAB
    window.sidebar.select(View.LIBRARY)
    qtbot.keyClick(window, Qt.Key.Key_P, ALT)
    assert view.tabs.currentIndex() == WEB_STREAM_TAB  # hidden view: no mnemonic


# ---- M6.17.2 field error switches tab ----------------------------------------------------------


def test_field_error_on_a_hidden_tab_switches_and_keeps_focus(
    qtbot: Any, window: MainWindow
) -> None:
    window.resize(*tokens.MIN_WINDOW)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    view.roots.setFocus()
    view._send("web_roots", ("/nowhere",))  # sent from Network, user moved to Playback
    view.tabs.setCurrentIndex(PLAYBACK_TAB)
    bar = view.tabs.tabBar()
    bar.setFocus()
    assert view.show_field_error("web_root_invalid")
    assert view.tabs.currentIndex() == NETWORK_TAB and bar.hasFocus()
    error = view.errors["web_roots"]
    assert error.isVisible() and error.text() == user_text("web_root_invalid")
    assert on_screen(view, NETWORK_TAB, error)


def test_field_error_on_the_shown_tab_only_scrolls(qtbot: Any, window: MainWindow) -> None:
    window.resize(*tokens.MIN_WINDOW)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(APPEARANCE_TAB)
    view.temp_cap.setFocus()
    view._send("temp_cap_gib", 3.0)
    assert view.show_field_error("temp_cap_too_small")
    assert view.tabs.currentIndex() == APPEARANCE_TAB and view.temp_cap.hasFocus()
    assert on_screen(view, APPEARANCE_TAB, view.errors["temp_cap_gib"])


def test_real_rejection_opens_the_network_tab(
    qtbot: Any, window: MainWindow, sent: list[Command]
) -> None:
    view = open_settings(qtbot, window)
    with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
        view.port_first.setValue(65000)  # above the last port: rejected
    assert view.tabs.currentIndex() == NETWORK_TAB
    assert view.errors["server_ports"].isVisible() and window.banner.isHidden()


# ---- banner actions (5.13.3) -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "label", "tab", "key"),
    [
        ("ffmpeg_missing", "Open Settings", APPEARANCE_TAB, "ffmpeg_path"),
        ("ffmpeg_too_old", "Open Settings", APPEARANCE_TAB, "ffmpeg_path"),
        ("transcode_disk_full", "Settings", APPEARANCE_TAB, "temp_cap_gib"),
        ("transcode_failed", "Settings", PLAYBACK_TAB, "hardware_accel"),
        ("transcode_encoder_missing", "Settings", PLAYBACK_TAB, "hardware_accel"),
        ("no_free_port", "Open Settings", NETWORK_TAB, "server_ports"),
        ("local_address_invalid", "Open Settings", NETWORK_TAB, "server_ports"),
    ],
)
def test_banner_settings_action_opens_the_tab(
    qtbot: Any, core: Core, window: MainWindow, code: str, label: str, tab: int, key: str
) -> None:
    window.resize(*tokens.MIN_WINDOW)
    assert settings_field(code) == key
    view = window.settings_view
    view.tabs.setCurrentIndex((tab + 1) % 3)
    show(qtbot, core, window, code)
    click_action(window, label)
    assert window.sidebar.current() is View.SETTINGS and view.tabs.currentIndex() == tab
    assert on_screen(view, tab, view.fields[key])


def test_settings_field_unmapped_codes() -> None:
    assert settings_field("media_not_found") is None and settings_field("") is None


def test_disk_full_hint_names_the_tab() -> None:
    hint = error_hint("transcode_disk_full")
    assert hint == "Free some space or lower the limit in Settings > Appearance > Advanced."


# ----------------------------------------------------------------------
# M6.17 tester: break attempts on the Settings tabs.


def test_target_settings_without_banner_keeps_last_tab(qtbot: Any, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    window.sidebar.select(View.LIBRARY)
    window.carry_out(Target.SETTINGS)
    assert window.sidebar.current() is View.SETTINGS
    assert view.tabs.currentIndex() == NETWORK_TAB


def test_target_settings_with_unrelated_banner(qtbot: Any, core: Core, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    window.sidebar.select(View.LIBRARY)
    show(qtbot, core, window, "media_not_found")
    window.carry_out(Target.SETTINGS)
    assert view.tabs.currentIndex() == NETWORK_TAB


def test_arrows_on_settings_tab_bar_do_not_send_commands(
    qtbot: Any, window: MainWindow, sent: list[Any]
) -> None:
    view = open_settings(qtbot, window)
    bar = view.tabs.tabBar()
    bar.setFocus()
    for key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
        qtbot.keyClick(bar, key)
    assert sent == []


def test_short_window_first_show_does_not_grow(qtbot: Any, window: MainWindow) -> None:
    window.resize(*tokens.MIN_WINDOW)
    qtbot.wait(20)
    size = window.size()
    view = open_settings(qtbot, window)
    for tab in (3, 2, 1, 0, 3):
        view.tabs.setCurrentIndex(tab)
        qtbot.wait(20)
        assert window.size() == size
    assert window.minimumSizeHint().height() <= tokens.MIN_WINDOW[1]


# ---- M11.22: Settings > Network > Web interface layout (spec 5.11.2) -----------------------

ACCESS = ("http://192.0.2.5:8765/", "482913")


def _web_on(qtbot: Any, window: MainWindow, bridge: CoreBridge) -> SettingsView:
    """The window with the interface on (this core has no listener: no notice, no address) and
    the card fed a made-up address; Settings > Network shown."""
    view = open_settings(qtbot, window)
    view.web_access = lambda: ACCESS
    view.tabs.setCurrentIndex(NETWORK_TAB)
    window.ui_settings.setValue("web/noticeShown", True)
    changed(qtbot, bridge, lambda: view.web_enabled.click())
    qtbot.waitUntil(view.web_card.isVisible)
    return view


def _x(widget: QWidget, page: QWidget) -> int:
    return widget.mapTo(page, widget.rect().topLeft()).x()


def _y(widget: QWidget, page: QWidget) -> int:
    return widget.mapTo(page, widget.rect().topLeft()).y()


def test_web_switch_is_the_check_box_drawn_as_a_switch(qtbot: Any, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    box = view.web_enabled
    assert isinstance(box, QCheckBox) and box.property("switch") == "true"
    assert box.accessibleName() == "Web interface" and box.text() == "Web interface"
    qss = build_qss("dark", {"switch_off": 'url("off.svg")', "switch_on": 'url("on.svg")'})
    assert 'QCheckBox[switch="true"]::indicator { width: 36px; height: 20px;' in qss
    assert 'image: url("on.svg"); }' in qss and "QFrame#WebAccessCard {" in qss


@pytest.mark.parametrize(("width", "wide"), [(800, False), (1100, True), (1400, True)])
def test_web_section_columns_wrap_and_nothing_is_clipped(
    qtbot: Any, window: MainWindow, bridge: CoreBridge, width: int, wide: bool
) -> None:
    window.resize(width, 600 if width == 800 else 900)
    view = _web_on(qtbot, window, bridge)
    qtbot.wait(30)
    page = view.pages[NETWORK_TAB].widget()
    card, fields = view.web_card, view.web_row.first
    assert page.width() <= view.pages[NETWORK_TAB].viewport().width()  # no horizontal clip
    assert card.width() == CONTROL["web-card"]
    assert view.access.qr.width() == CONTROL["web-qr"]
    assert _x(card, page) + card.width() <= page.width()
    row = view.web_row
    if wide:  # side by side, top-aligned, the card centred in the right half
        assert _y(card, page) == _y(fields, page)
        half = (row.width() - row.box.spacing()) / 2
        centre = _x(card, page) - _x(row, page) + card.width() / 2
        assert abs(centre - (half + row.box.spacing() + half / 2)) <= 1
    else:  # stacked: under the fields, on the switch's left edge
        assert _y(card, page) >= _y(fields, page) + fields.height() + 16 - 1
        assert _x(card, page) == _x(view.web_enabled, page)
    for label in fields.findChildren(QLabel):
        if label.buddy() is not None:
            assert label.width() == CONTROL["web-label"]
    assert view.roots.width() == CONTROL["web-roots"]


def test_web_card_hidden_when_off_and_fields_do_not_move(
    qtbot: Any, window: MainWindow, bridge: CoreBridge
) -> None:
    window.resize(1100, 700)
    view = _web_on(qtbot, window, bridge)
    page = view.pages[NETWORK_TAB].widget()
    port_at = (_x(view.web_port, page), _y(view.web_port, page))
    changed(qtbot, bridge, lambda: view.web_enabled.click())
    qtbot.waitUntil(lambda: view.web_card.isHidden())
    qtbot.wait(20)
    assert (_x(view.web_port, page), _y(view.web_port, page)) == port_at
    assert view.pin_button.isVisible()  # Change PIN... stays while off


def test_web_card_lookup_runs_only_while_it_is_on_screen(
    qtbot: Any, window: MainWindow, bridge: CoreBridge
) -> None:
    view = _web_on(qtbot, window, bridge)
    calls: list[int] = []

    def lookup() -> tuple[str | None, str]:
        calls.append(1)
        return ACCESS

    view.web_access = lookup
    view.tabs.setCurrentIndex(PLAYBACK_TAB)
    window.sidebar.select(View.LIBRARY)
    calls.clear()
    view.refresh_web()
    window._render_web()
    assert calls == []
    window.sidebar.select(View.SETTINGS)
    assert calls == []  # still on the Playback tab
    view.tabs.setCurrentIndex(NETWORK_TAB)
    assert calls and view.access.url_label.text() == ACCESS[0]


def test_web_section_tab_order(qtbot: Any, window: MainWindow, bridge: CoreBridge) -> None:
    window.resize(1100, 700)
    view = _web_on(qtbot, window, bridge)
    view.show_settings(dataclasses.replace(view.settings, web_roots=("/media/a",)), force=True)
    chain = [
        view.web_enabled,
        view.web_port,
        view.web_bind,
        view.pin_button,
        view.roots,
        view.add_root,
        view.remove_root,
        view.access.copy_url,
        view.access.copy_pin,
        view.access.new_pin,
    ]
    chain[0].setFocus()
    qtbot.waitUntil(chain[0].hasFocus)
    for widget in chain[1:]:
        qtbot.keyClick(view.focusWidget(), Qt.Key.Key_Tab)
        focused = view.focusWidget()
        assert focused is widget or widget.isAncestorOf(focused), widget


def test_web_roots_long_path_elides_with_the_full_path_in_the_tooltip(
    qtbot: Any, window: MainWindow
) -> None:
    window.resize(1100, 700)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    long = "/home/me/" + "Very long folder name/" * 4 + "Films"
    view.show_settings(dataclasses.replace(view.settings, web_roots=(long,)), force=True)
    qtbot.wait(30)
    assert view.roots.width() == CONTROL["web-roots"]
    assert not view.roots.horizontalScrollBar().isVisible()  # spec 5.11.2: long paths elide
    assert view.roots.item(0).toolTip() == long  # the row tooltip keeps the full path


def test_web_roots_rows_are_as_wide_as_the_list(qtbot: Any, window: MainWindow) -> None:
    """D2 regression: a long row is cut to the viewport and elided, not merely clipped behind a
    hidden scroll bar; the short row is not."""
    window.resize(1100, 700)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    long = "/home/me/" + "Very long folder name/" * 4 + "Films"
    view.show_settings(dataclasses.replace(view.settings, web_roots=(long, "/m")), force=True)
    qtbot.wait(30)
    roots = view.roots
    for row in range(2):
        assert roots.visualItemRect(roots.item(row)).width() == roots.viewport().width()
    assert roots.horizontalScrollBar().maximum() == 0
    assert roots.textElideMode() == Qt.TextElideMode.ElideMiddle  # keeps the last folder


def test_web_roots_many_long_rows_elide_scroll_and_keep_keys(
    qtbot: Any, window: MainWindow
) -> None:
    """D2 break-it: with a vertical scroll bar the rows narrow to the viewport and still elide;
    unicode and space-free paths too; arrow keys and Home move without sideways scrolling."""
    window.resize(800, 600)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    paths = tuple("/home/me/" + "Very long folder name/" * 4 + f"Films {i}" for i in range(8))
    paths += ("/home/me/" + "x" * 300, "/home/me/Фильмы/日本語のとても長いフォルダ名/" * 3 + "🎬")
    view.show_settings(dataclasses.replace(view.settings, web_roots=paths), force=True)
    roots = view.roots
    qtbot.waitUntil(roots.verticalScrollBar().isVisible)  # the list lays out lazily
    assert roots.horizontalScrollBar().maximum() == 0
    for row, path in enumerate(paths):
        assert roots.visualItemRect(roots.item(row)).width() == roots.viewport().width()
        assert roots.item(row).toolTip() == path
    roots.setFocus()
    roots.setCurrentRow(0)
    for _ in paths[1:]:
        qtbot.keyClick(roots, Qt.Key.Key_Down)
    assert roots.currentRow() == len(paths) - 1
    assert roots.verticalScrollBar().value() == roots.verticalScrollBar().maximum()
    qtbot.keyClick(roots, Qt.Key.Key_Home)
    assert roots.currentRow() == 0 and roots.verticalScrollBar().value() == 0
    assert roots.horizontalScrollBar().value() == 0


# ---- M11.25: Settings > Appearance: Theme (Default/Glass) and Color scheme (spec 5.13, 7.5) --


def test_appearance_theme_and_color_scheme_controls_and_order(
    qtbot: Any, window: MainWindow
) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(APPEARANCE_TAB)
    qtbot.wait(20)
    assert view.fields["ui_style"] is view.ui_style
    assert view.fields["theme"] is view.theme
    assert view.tab_of["ui_style"] == APPEARANCE_TAB
    assert view.tab_of["theme"] == APPEARANCE_TAB

    style_items = [
        (view.ui_style.itemText(i), view.ui_style.itemData(i)) for i in range(view.ui_style.count())
    ]
    assert style_items == [("Default", UiStyle.DEFAULT), ("Glass", UiStyle.GLASS)]
    assert view.ui_style.currentData() == UiStyle.DEFAULT
    assert view.ui_style.accessibleName() == "Theme"

    scheme_items = [
        (view.theme.itemText(i), view.theme.itemData(i)) for i in range(view.theme.count())
    ]
    assert scheme_items == [
        ("System", Theme.SYSTEM),
        ("Light", Theme.LIGHT),
        ("Dark", Theme.DARK),
    ]
    assert view.theme.accessibleName() == "Color scheme"

    page = view.pages[APPEARANCE_TAB].widget()
    appearance_group = next(g for g in page.findChildren(QGroupBox) if g.title() == "Appearance")
    grid = appearance_group.layout()
    assert isinstance(grid, QGridLayout)
    labels_by_buddy = {
        label.buddy(): label.text()
        for label in appearance_group.findChildren(QLabel)
        if label.buddy() is not None
    }
    assert labels_by_buddy[view.ui_style] == "Theme"
    assert labels_by_buddy[view.theme] == "Color scheme"
    assert labels_by_buddy[view.density] == "Density"

    # Row order inside Appearance: Theme -> Color scheme -> Density -> Reduce effects
    rows = [
        grid.itemAtPosition(2 * i, 1).widget()  # type: ignore[union-attr]
        for i in range(4)
    ]
    assert rows == [view.ui_style, view.theme, view.density, view.reduce_effects]
    ys = [_y(w, page) for w in (view.ui_style, view.theme, view.density, view.reduce_effects)]
    assert ys == sorted(ys) and len(set(ys)) == 4


def test_ui_style_emits_update_settings_and_syncs_back(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    view = settings_page(qtbot, window)
    view.tabs.setCurrentIndex(APPEARANCE_TAB)
    assert view.ui_style.currentData() == UiStyle.DEFAULT

    # Selecting Glass emits UpdateSettings(ui_style=UiStyle.GLASS) with the UiStyle enum type.
    glass_idx = view.ui_style.findData(UiStyle.GLASS)
    changed(qtbot, bridge, lambda: view.ui_style.activated.emit(glass_idx))
    assert sent == [UpdateSettings(ui_style=UiStyle.GLASS)]
    assert isinstance(sent[0], UpdateSettings) and type(sent[0].ui_style) is UiStyle
    assert bridge.snapshot.settings.ui_style is UiStyle.GLASS
    assert view.ui_style.currentData() == UiStyle.GLASS

    # Re-selecting the active value sends nothing.
    view.ui_style.activated.emit(view.ui_style.findData(UiStyle.GLASS))
    assert len(sent) == 1

    # Core-driven SettingsChanged syncs view.ui_style back to Default without emitting a command.
    with qtbot.waitSignal(bridge.settingsChanged, timeout=5000):
        core.emit(SettingsChanged(Settings(ui_style=UiStyle.DEFAULT)))
    assert view.ui_style.currentData() == UiStyle.DEFAULT
    assert len(sent) == 1


# ---- M11.28: Settings > About tab (spec 5.13.5) -----------------------------------------------


def test_about_tab_copy_native_widgets_and_github_link_dispatch(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(ABOUT_TAB)
    qtbot.wait(20)

    assert isinstance(view.about_title, QLabel)
    assert isinstance(view.about_description, QLabel)
    assert isinstance(view.about_meta, QLabel)
    assert isinstance(view.about_github_button, QPushButton)

    assert view.about_title.text() == "ChromecastPlaylist"
    assert (
        view.about_description.text()
        == "Cast local videos to a Chromecast with playlists, subtitles, and resume."
    )
    assert view.about_meta.text() == f"Version {__version__} · MIT licence"
    assert view.about_github_button.text() == "View on GitHub ↗"
    assert view.about_github_button.toolTip() == GITHUB_URL
    assert view.about_github_button.focusPolicy() == Qt.FocusPolicy.StrongFocus
    assert view.about_signal.heading.text() == "Signal path"

    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        staticmethod(lambda url: opened.append(url.toString()) or True),
    )
    qtbot.mouseClick(view.about_github_button, Qt.MouseButton.LeftButton)
    view.about_github_button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(view.about_github_button.hasFocus)
    qtbot.keyClick(view.about_github_button, Qt.Key.Key_Space)
    assert opened == [GITHUB_URL, GITHUB_URL]


def test_about_field_error_still_routes_back_to_owning_tab(qtbot: Any, window: MainWindow) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(NETWORK_TAB)
    view._send("web_port", 70000)
    view.tabs.setCurrentIndex(ABOUT_TAB)
    assert view.tabs.currentIndex() == ABOUT_TAB
    assert view.show_field_error("web_port_invalid")
    assert view.tabs.currentIndex() == NETWORK_TAB
    assert view.errors["web_port"].isVisible()


def test_about_signal_diagram_accessibility_and_reflow_geometry(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    diag = view.signal_diagram

    assert diag.accessibleName() == "Signal path"
    desc = diag.accessibleDescription().lower()
    assert "local videos" in desc and "tv with chromecast" in desc
    assert "phone remote" in desc and "browser remote" in desc and "computer" in desc

    # Wide horizontal layout: 3 top nodes left-to-right, 2 remotes below pointing into Computer.
    wide = diag.compute_layout(760)
    assert wide.mode == "horizontal"
    assert set(wide.nodes) == {"local", "computer", "tv", "phone", "browser"}
    assert wide.nodes["local"].rect.right() < wide.nodes["computer"].rect.left()
    assert wide.nodes["computer"].rect.right() < wide.nodes["tv"].rect.left()
    assert wide.nodes["phone"].rect.top() > wide.nodes["computer"].rect.bottom()
    assert wide.nodes["browser"].rect.top() > wide.nodes["computer"].rect.bottom()
    assert wide.nodes["phone"].rect.right() < wide.nodes["browser"].rect.left()
    cast_arrows = [a for a in wide.arrows if a.kind == "cast"]
    remote_arrows = [a for a in wide.arrows if a.kind == "remote"]
    assert [(a.source, a.target) for a in cast_arrows] == [
        ("local", "computer"),
        ("computer", "tv"),
    ]
    assert [(a.source, a.target) for a in remote_arrows] == [
        ("phone", "computer"),
        ("browser", "computer"),
    ]
    for arrow in cast_arrows:
        assert arrow.points[-1].x() > arrow.points[0].x()
    for arrow in remote_arrows:
        assert arrow.points[-1].y() < arrow.points[0].y()  # points up into Computer

    # Narrow vertical reflow: casting spine points down, remotes route to Computer with no overlap.
    narrow = diag.compute_layout(360)
    assert narrow.mode == "vertical"
    assert narrow.nodes["local"].rect.bottom() < narrow.nodes["computer"].rect.top()
    assert narrow.nodes["computer"].rect.bottom() < narrow.nodes["tv"].rect.top()
    assert narrow.nodes["phone"].rect.top() > narrow.nodes["tv"].rect.bottom()
    for a_key, a_node in narrow.nodes.items():
        for b_key, b_node in narrow.nodes.items():
            if a_key < b_key:
                assert not a_node.rect.intersects(b_node.rect), (a_key, b_key)
    for arrow in [a for a in narrow.arrows if a.kind == "cast"]:
        assert arrow.points[-1].y() > arrow.points[0].y()
    assert {a.target for a in narrow.arrows if a.kind == "remote"} == {"computer"}


def test_about_responsive_layout_1100_800_and_narrow_stacking(
    qtbot: Any, window: MainWindow
) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(ABOUT_TAB)

    # 1100 x 700 reference: hero side-by-side, diagram horizontal, fits without vertical scroll.
    window.resize(*tokens.DESIGN_WINDOW)
    qtbot.wait(30)
    assert not view.about_hero.is_stacked
    assert view.about_artwork.geometry().right() < view.about_hero.copy_box.geometry().left()
    assert view.signal_diagram.compute_layout(view.signal_diagram.width()).mode == "horizontal"
    assert view.pages[ABOUT_TAB].verticalScrollBar().maximum() == 0

    # 800 x 560 minimum: scrolls vertically inside About, no horizontal overflow, min window intact.
    window.resize(*tokens.MIN_WINDOW)
    qtbot.wait(30)
    area = view.pages[ABOUT_TAB]
    assert area.verticalScrollBar().maximum() > 0
    assert area.widget().width() <= area.viewport().width()
    assert window.minimumSize().width() == tokens.MIN_WINDOW[0]
    assert window.minimumSize().height() == tokens.MIN_WINDOW[1]

    # Narrow hero card (< 560 px): artwork stacks above native text column.
    hero = AboutHeroCard()
    qtbot.addWidget(hero)
    hero.resize(440, 360)
    hero.show()
    qtbot.waitExposed(hero)
    qtbot.wait(20)
    assert hero.is_stacked
    assert hero.artwork.geometry().bottom() <= hero.copy_box.geometry().top()
    # Widening back above the breakpoint restores side-by-side layout.
    hero.resize(760, 220)
    qtbot.wait(20)
    assert not hero.is_stacked
    assert hero.artwork.geometry().right() < hero.copy_box.geometry().left()


@pytest.mark.usefixtures("_restore")
def test_about_live_theme_and_system_color_mode_switching(
    qtbot: Any,
    qapp: QApplication,
    window: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window.resize(*tokens.DESIGN_WINDOW)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(ABOUT_TAB)
    qtbot.wait(30)

    grabs: dict[tuple[UiStyle, str], QImage] = {}
    for style in (UiStyle.DEFAULT, UiStyle.GLASS):
        for label, setting in (("light", Theme.LIGHT), ("dark", Theme.DARK)):
            apply_theme(qapp, setting, style)
            QApplication.processEvents()
            qtbot.wait(20)
            grabs[(style, label)] = view.pages[ABOUT_TAB].grab().toImage()

    # Every theme x colour-scheme combination renders distinctly while About stays open.
    assert grabs[(UiStyle.DEFAULT, "light")] != grabs[(UiStyle.DEFAULT, "dark")]
    assert grabs[(UiStyle.GLASS, "light")] != grabs[(UiStyle.GLASS, "dark")]
    assert grabs[(UiStyle.DEFAULT, "dark")] != grabs[(UiStyle.GLASS, "dark")]
    assert grabs[(UiStyle.DEFAULT, "light")] != grabs[(UiStyle.GLASS, "light")]

    # System mode follows both Light and Dark OS preferences across Default and Glass.
    hints = QGuiApplication.styleHints()
    for style in (UiStyle.DEFAULT, UiStyle.GLASS):
        monkeypatch.setattr(hints, "colorScheme", lambda: Qt.ColorScheme.Light)
        assert apply_theme(qapp, Theme.SYSTEM, style) == "light"
        QApplication.processEvents()
        sys_light = view.pages[ABOUT_TAB].grab().toImage()

        monkeypatch.setattr(hints, "colorScheme", lambda: Qt.ColorScheme.Dark)
        assert apply_theme(qapp, Theme.SYSTEM, style) == "dark"
        QApplication.processEvents()
        sys_dark = view.pages[ABOUT_TAB].grab().toImage()
        assert sys_light != sys_dark


def test_about_shared_copy_matches_web_strings_and_version_is_runtime(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)

    root = Path(__file__).resolve().parents[1]
    web_strings = (
        root / "src" / "chromecastplaylist" / "web" / "static" / "js" / "strings.js"
    ).read_text(encoding="utf-8")
    about_source = (root / "src" / "chromecastplaylist" / "ui" / "about.py").read_text(
        encoding="utf-8"
    )

    desc_match = re.search(r'aboutDescription:\s*"([^"]+)"', web_strings)
    url_match = re.search(r'githubUrl:\s*"([^"]+)"', web_strings)
    label_match = re.search(r'viewOnGithub:\s*"([^"]+)"', web_strings)
    assert desc_match and url_match and label_match
    assert view.about_description.text() == desc_match.group(1)
    assert url_match.group(1) == GITHUB_URL
    assert view.about_github_button.text() == label_match.group(1)
    assert __version__ not in about_source


def test_about_github_button_enter_return_activation_and_tab_order(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    window.resize(*tokens.DESIGN_WINDOW)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(ABOUT_TAB)
    qtbot.wait(20)

    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        staticmethod(lambda url: opened.append(url.toString()) or True),
    )

    # Artwork and diagram stay non-focusable; Tab reaches the GitHub link button.
    assert view.about_artwork.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert view.signal_diagram.focusPolicy() == Qt.FocusPolicy.NoFocus
    bar = view.tabs.tabBar()
    bar.setFocus()
    qtbot.waitUntil(bar.hasFocus)
    for _ in range(3):
        if view.about_github_button.hasFocus():
            break
        qtbot.keyClick(window.focusWidget() or bar, Qt.Key.Key_Tab)
    assert view.about_github_button.hasFocus()

    # Space, Return, and keypad Enter all open the confirmed GitHub repository URL.
    qtbot.keyClick(view.about_github_button, Qt.Key.Key_Space)
    qtbot.keyClick(view.about_github_button, Qt.Key.Key_Return)
    qtbot.keyClick(view.about_github_button, Qt.Key.Key_Enter)
    assert opened == [GITHUB_URL, GITHUB_URL, GITHUB_URL]


@pytest.mark.parametrize(
    ("tab", "key", "value", "code"),
    [
        (PLAYBACK_TAB, "subtitle_languages", ("not-a-lang",), "language_invalid"),
        (APPEARANCE_TAB, "temp_cap_gib", 1.0, "temp_cap_too_small"),
        (NETWORK_TAB, "web_port", 70000, "web_port_invalid"),
    ],
)
def test_about_field_errors_route_off_about_to_all_owning_tabs(
    qtbot: Any, window: MainWindow, tab: int, key: str, value: Any, code: str
) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(tab)
    view._send(key, value)
    view.tabs.setCurrentIndex(ABOUT_TAB)
    assert view.tabs.currentIndex() == ABOUT_TAB
    assert view.show_field_error(code)
    assert view.tabs.currentIndex() == tab
    assert view.errors[key].isVisible()


def test_about_signal_diagram_arrows_clear_all_nodes_across_widths(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    diag = view.signal_diagram

    def segment_hits_rect(p1: Any, p2: Any, rect: QRectF) -> bool:
        x1, y1, x2, y2 = p1.x(), p1.y(), p2.x(), p2.y()
        if abs(x1 - x2) < 1e-6:
            return (
                rect.left() <= x1 <= rect.right()
                and max(y1, y2) >= rect.top()
                and min(y1, y2) <= rect.bottom()
            )
        if abs(y1 - y2) < 1e-6:
            return (
                rect.top() <= y1 <= rect.bottom()
                and max(x1, x2) >= rect.left()
                and min(x1, x2) <= rect.right()
            )
        return False

    for width in range(220, 1201, 10):
        layout = diag.compute_layout(width)
        bounds = QRectF(0.0, 0.0, float(width), float(layout.height))
        for node in layout.nodes.values():
            assert bounds.contains(node.rect), (width, node.key)
        for arrow in layout.arrows:
            for pt in arrow.points:
                assert bounds.contains(pt), (width, arrow.source, arrow.target, pt)
            for p1, p2 in zip(arrow.points, arrow.points[1:], strict=False):
                for key, node in layout.nodes.items():
                    assert not segment_hits_rect(p1, p2, node.rect), (
                        width,
                        layout.mode,
                        arrow.source,
                        arrow.target,
                        key,
                    )


@pytest.mark.usefixtures("_restore")
def test_about_beside_reflow_reduce_effects_and_focus_ring_stability(
    qtbot: Any, qapp: QApplication, window: MainWindow
) -> None:
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(ABOUT_TAB)

    # Focus ring on View on GitHub is visually distinct and causes zero size shift in all themes.
    window.resize(*tokens.DESIGN_WINDOW)
    for style in (UiStyle.DEFAULT, UiStyle.GLASS):
        for setting in (Theme.LIGHT, Theme.DARK):
            apply_theme(qapp, setting, style)
            for reduce_on in (False, True):
                window.set_reduce_effects(reduce_on)
                qtbot.wait(15)
                btn = view.about_github_button
                view.tabs.tabBar().setFocus()
                QApplication.processEvents()
                rest_size = btn.size()
                rest_img = btn.grab().toImage()
                btn.setFocus(Qt.FocusReason.TabFocusReason)
                QApplication.processEvents()
                assert btn.size() == rest_size
                assert btn.grab().toImage() != rest_img

    # Beside Now Playing at 1100 x 700 narrows Settings: hero stacks, diagram goes vertical.
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.player_bar.expand_button.click()
    qtbot.wait(30)
    area = view.pages[ABOUT_TAB]
    assert view.about_hero.is_stacked
    assert view.signal_diagram.compute_layout(view.signal_diagram.width()).mode == "vertical"
    assert area.widget().width() <= area.viewport().width()
    assert area.verticalScrollBar().maximum() > 0


def test_about_github_button_does_not_steal_return_from_other_controls(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    window.resize(*tokens.DESIGN_WINDOW)
    view = open_settings(qtbot, window)
    view.tabs.setCurrentIndex(ABOUT_TAB)
    qtbot.wait(20)

    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        staticmethod(lambda url: opened.append(url.toString()) or True),
    )

    # Return/Enter on the About tab bar must not activate the GitHub button.
    bar = view.tabs.tabBar()
    bar.setFocus()
    qtbot.waitUntil(bar.hasFocus)
    qtbot.keyClick(bar, Qt.Key.Key_Return)
    qtbot.keyClick(bar, Qt.Key.Key_Enter)
    assert opened == []

    # Return in a QLineEdit on another tab must commit normally without opening GitHub.
    view.tabs.setCurrentIndex(PLAYBACK_TAB)
    qtbot.wait(20)
    edit = view.subtitle_languages
    return_hits: list[bool] = []
    edit.returnPressed.connect(lambda: return_hits.append(True))
    edit.setFocus()
    qtbot.waitUntil(edit.hasFocus)
    qtbot.keyClick(edit, Qt.Key.Key_Return)
    qtbot.keyClick(edit, Qt.Key.Key_Enter)
    assert len(return_hits) == 2
    assert opened == []


def test_about_signal_diagram_vertical_lanes_clear_tv_node_with_margin(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    diag = view.signal_diagram

    checked_vertical = 0
    for width in range(220, 621, 5):
        layout = diag.compute_layout(width)
        if layout.mode != "vertical":
            continue
        checked_vertical += 1
        tv_rect = layout.nodes["tv"].rect
        comp_rect = layout.nodes["computer"].rect
        phone_rect = layout.nodes["phone"].rect
        browser_rect = layout.nodes["browser"].rect
        by_source = {arrow.source: arrow for arrow in layout.arrows if arrow.kind == "remote"}

        left_lane = by_source["phone"].points[1].x()
        right_lane = by_source["browser"].points[1].x()

        assert left_lane >= 14.0, (width, left_lane)
        assert right_lane <= width - 14.0, (width, right_lane)
        assert tv_rect.left() - left_lane >= 16.0, (width, tv_rect.left(), left_lane)
        assert comp_rect.left() - left_lane >= 18.0, (width, comp_rect.left(), left_lane)
        assert phone_rect.left() - left_lane >= 16.0, (width, phone_rect.left(), left_lane)
        assert right_lane - tv_rect.right() >= 16.0, (width, tv_rect.right(), right_lane)
        assert right_lane - comp_rect.right() >= 18.0, (width, comp_rect.right(), right_lane)
        assert right_lane - browser_rect.right() >= 16.0, (width, browser_rect.right(), right_lane)
        assert right_lane - phone_rect.right() >= 16.0, (width, phone_rect.right(), right_lane)

    assert checked_vertical > 0


# ---- FT2.3 Web stream tab ----------------------------------------------------------------------

_SINCE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("state", "text", "disconnect", "error"),
    [
        (ExtensionState(listening=True), "Not connected", False, False),
        (ExtensionState(listening=False), "Browser connection unavailable", False, True),
        (
            ExtensionState(listening=True, browser="Brave", since=_SINCE, online=True),
            "Connected · Brave",
            True,
            False,
        ),
        (
            ExtensionState(listening=True, browser="Brave", since=_SINCE, online=False),
            "Browser not connected",
            True,
            False,
        ),
        (
            ExtensionState(
                listening=True, browser="Edge", since=_SINCE, online=True, enabled=False
            ),
            "Send to app is off in Edge",
            True,
            False,
        ),
    ],
)
def test_web_stream_tab_shows_the_extension_state(
    qtbot: Any, state: ExtensionState, text: str, disconnect: bool, error: bool
) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    view.show()
    view.tabs.setCurrentIndex(WEB_STREAM_TAB)
    view.show_extension(state)
    assert view.extension_status.text() == text
    assert view.extension_disconnect.isVisible() is disconnect
    assert view.extension_since.isVisible() is (state.since is not None)
    if state.since is not None:
        since = view.extension_since.text()
        assert since.startswith("since ") and "2026" in since
    assert view.extension_error.isVisible() is error
    assert (view.extension_error.text() == user_text("webstream_listen_failed")) is error
    assert view.extension_hint.text().startswith("Click Connect in the extension's panel")
    assert ("replaces" in view.extension_hint.text()) is (state.browser is not None)


@pytest.mark.parametrize("confirm", [True, False])
def test_disconnect_asks_first(qtbot: Any, confirm: bool) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    asked: list[str] = []

    def ask(browser: str) -> bool:
        asked.append(browser)
        return confirm

    view.dialogs.disconnect_browser = ask  # type: ignore[method-assign]
    view.show_extension(ExtensionState(listening=True, browser="Brave", since=_SINCE, online=True))
    got: list[bool] = []
    view.extensionDisconnectRequested.connect(lambda: got.append(True))
    view.extension_disconnect.click()
    assert asked == ["Brave"] and got == ([True] if confirm else [])


def test_install_row_shows_the_extension_folder(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FT2.9: the folder is asked for each time the Web stream tab shows; Copy and Show folder."""
    view = SettingsView()
    qtbot.addWidget(view)
    folder = tmp_path / "data" / "extension"
    asked: list[bool] = []

    def lookup() -> Path | None:
        asked.append(True)
        return folder

    view.extension_folder = lookup
    view.show()
    assert asked == []  # not on another tab
    view.tabs.setCurrentIndex(WEB_STREAM_TAB)
    assert asked == [True]
    assert view.tab_of["extension_install"] == WEB_STREAM_TAB
    assert view.extension_path.text() == str(folder) and view.extension_path.isReadOnly()
    page = view.pages[WEB_STREAM_TAB].widget()
    texts = [label.text() for label in page.findChildren(QLabel)]
    assert "3. Click Load unpacked and choose this folder:" in texts
    assert any(t.startswith("4. Pin it: click the puzzle icon") for t in texts)
    view.extension_copy.click()
    assert QGuiApplication.clipboard().text() == str(folder)
    assert view.extension_copy.text() == "Copied"
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    view.extension_show.click()
    assert opened == [str(folder)]
    view.hide()
    view.show()  # shown again on the Web stream tab: asked again (the copy is kept up to date)
    assert asked == [True, True]


def test_install_row_copied_label_returns_and_long_path_starts_at_the_left(
    qtbot: Any, tmp_path: Path
) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    folder = tmp_path.joinpath(*(["very-long-folder-name"] * 12), "extension")
    view.extension_folder = lambda: folder
    view.tabs.setCurrentIndex(WEB_STREAM_TAB)
    assert view.extension_path.cursorPosition() == 0  # the start of the path is visible
    assert view.extension_path.toolTip() == str(folder)
    view.extension_copy.click()
    assert view.extension_copy.text() == "Copied"
    qtbot.waitUntil(lambda: view.extension_copy.text() == "Copy", timeout=5000)


def test_install_row_without_a_shipped_extension(qtbot: Any) -> None:
    view = SettingsView()
    qtbot.addWidget(view)
    view.extension_folder = lambda: None
    view.tabs.setCurrentIndex(WEB_STREAM_TAB)
    assert view.extension_path.text() == "Not included in this copy of the app"
    assert not view.extension_copy.isEnabled() and not view.extension_show.isEnabled()


def test_web_stream_listen_failure_banner_opens_the_tab() -> None:
    assert [a.intent for a in error_actions("webstream_listen_failed", None, None)] == [
        Target.SETTINGS
    ]
    assert settings_field("webstream_listen_failed") == "extension_status"
