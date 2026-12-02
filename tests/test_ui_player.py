# ruff: noqa: F401, F811
"""Desktop player: player bar, now-playing panel, seek drag and seek preview (M6.4, M8.2)."""

import dataclasses
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent, QPainter, QWheelEvent
from PySide6.QtWidgets import QApplication, QPushButton

from chromecastplaylist.core import thumbnails
from chromecastplaylist.core.commands import (
    Command,
    Next,
    Pause,
    Play,
    Previous,
    Seek,
    SetMuted,
    SetRepeat,
    SetShuffle,
    SetVolume,
    Stop,
)
from chromecastplaylist.core.events import (
    DeviceState,
    DeviceSummary,
    PlanInfo,
    PlayerState,
    PlaylistInfo,
    PlaylistsState,
    PositionChanged,
    Progress,
    QueueEntry,
    QueueState,
    Snapshot,
    ThumbnailInfo,
    ThumbnailStatus,
    VolumeState,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.playlists import RepeatMode
from chromecastplaylist.ui import player
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.derived import SwitchKind, UiMemory
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.ui.player import (
    NowPlayingView,
    PlayerBar,
    controls,
    format_time,
    spoken_time,
    status_line,
)
from chromecastplaylist.ui.sidebar import View
from helpers.ui import (  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]
    NOW,
    Core,
    bar,
    bridge,
    clock,
    core,
    got,
    make_window,
    plan,
    push,
    sent,
    snap,
    ui_settings,
    window,
)

pytestmark = pytest.mark.gui


# ----------------------------------------------------------------------
# M6.4: player bar (transport, volume, seek, status line), now-playing panel, seek drag that
# does not fight position updates, and the M6.3 designer polish (launch focus, floating toast).


SEEKING = UiMemory(SwitchKind.SEEK, "i1", NOW - 1, switch_started=True)
TAKEOVER = UiMemory(released="cast_taken_over")
LOST = UiMemory(released="cast_device_lost")


# ---- pure helpers ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "text", "spoken"),
    [
        (0, "0:00", "0 seconds"),
        (5.9, "0:05", "5 seconds"),
        (61, "1:01", "1 minute 1 second"),
        (261, "4:21", "4 minutes 21 seconds"),
        (3723, "1:02:03", "1 hour 2 minutes 3 seconds"),
        (-3, "0:00", "0 seconds"),
    ],
)
def test_time_texts(seconds: float, text: str, spoken: str) -> None:
    assert format_time(seconds) == text
    assert spoken_time(seconds) == spoken


@pytest.mark.parametrize(
    ("s", "m", "text"),
    [
        (snap(PlayerState.LOADING), SEEKING, "Seeking..."),
        (
            snap(PlayerState.BUFFERING),
            dataclasses.replace(SEEKING, switch=SwitchKind.AUDIO),
            "Switching audio...",
        ),
        (snap(PlayerState.LOADING), UiMemory(), "Loading..."),
        (snap(PlayerState.BUFFERING), UiMemory(), "Buffering..."),
        (snap(PlayerState.CONNECTING), UiMemory(), "Reconnecting..."),
        (snap(with_plan=None), UiMemory(), ""),
        (snap(PlayerState.FINISHED), UiMemory(), "Finished"),
        (snap(), UiMemory(), "4:21 / 12:14"),
        (snap(PlayerState.PAUSED, duration=None), UiMemory(), "4:21 / --:--"),
        (snap(PlayerState.IDLE), UiMemory(), "4:21 / 12:14"),
    ],
)
def test_status_line(s: Snapshot, m: UiMemory, text: str) -> None:
    assert status_line(s, m, NOW) == text


def test_switch_older_than_20_s_is_plain_loading() -> None:
    assert status_line(snap(PlayerState.LOADING), SEEKING, NOW + 30) == "Loading..."


_ALL = dict.fromkeys(("play", "transport", "playlist", "stop", "seek", "volume"), True)


@pytest.mark.parametrize(
    ("s", "m", "expected"),
    [
        (snap(), UiMemory(), _ALL),
        (snap(selected=None), UiMemory(), dict.fromkeys(_ALL, False)),
        (snap(PlayerState.DISCONNECTED), UiMemory(), dict.fromkeys(_ALL, False)),
        (snap(entries=()), UiMemory(), {**_ALL, "play": False, "playlist": True}),
        (
            snap(PlayerState.IDLE, with_plan=None),
            UiMemory(),
            {**_ALL, "stop": False, "seek": False},
        ),
        (snap(duration=None), UiMemory(), {**_ALL, "seek": False}),
        (snap(PlayerState.LOADING), UiMemory(), {**_ALL, "seek": False}),
        (snap(PlayerState.BUFFERING), UiMemory(), _ALL),
        (snap(PlayerState.BUFFERING), SEEKING, {**_ALL, "seek": False}),
        (snap(PlayerState.FINISHED), UiMemory(), {**_ALL, "stop": False}),
        (snap(level=None), UiMemory(), {**_ALL, "volume": False}),
        (
            snap(PlayerState.CONNECTING),
            UiMemory(),
            {**dict.fromkeys(_ALL, False), "volume": True},
        ),
        (
            snap(PlayerState.IDLE),
            TAKEOVER,
            {**dict.fromkeys(_ALL, False), "play": True, "volume": True},
        ),
        (snap(PlayerState.DISCONNECTED), LOST, {**dict.fromkeys(_ALL, False), "play": True}),
    ],
)
def test_controls(s: Snapshot, m: UiMemory, expected: dict[str, bool]) -> None:
    c = controls(s, m, NOW)
    assert {k: getattr(c, k) for k in expected} == expected


def test_take_back_only_on_takeover() -> None:
    assert controls(snap(), TAKEOVER, NOW).take_back
    assert not controls(snap(), LOST, NOW).take_back


# ---- player bar ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "command", "glyph", "name"),
    [
        (PlayerState.PLAYING, Pause(), "pause", "Pause"),
        (PlayerState.BUFFERING, Pause(), "pause", "Pause"),
        (PlayerState.PAUSED, Play(), "play", "Play"),
        (PlayerState.IDLE, Play(), "play", "Play"),
        (PlayerState.FINISHED, Play(), "play", "Play"),
    ],
)
def test_play_pause_dispatch(
    qtbot: Any,
    bar: PlayerBar,
    got: list[Command],
    state: PlayerState,
    command: Command,
    glyph: str,
    name: str,
) -> None:
    bar.show_state(snap(state), UiMemory(), NOW)
    assert bar.play_button.property("ccIconName") == glyph
    assert bar.play_button.accessibleName() == name
    qtbot.mouseClick(bar.play_button, Qt.MouseButton.LeftButton)
    assert got == [command]


def test_take_control_back(qtbot: Any, bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(PlayerState.PLAYING), TAKEOVER, NOW)
    assert bar.play_button.accessibleName() == "Take control back"
    assert not bar.next_button.isEnabled() and not bar.seek.isEnabled()
    qtbot.mouseClick(bar.play_button, Qt.MouseButton.LeftButton)
    assert got == [Play()]


def test_transport_buttons_dispatch(qtbot: Any, bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(), UiMemory(), NOW)
    for button in (bar.previous_button, bar.next_button, bar.stop_button):
        qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    assert got == [Previous(), Next(), Stop()]


def test_shuffle_and_repeat(qtbot: Any, bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(), UiMemory(), NOW)
    assert bar.shuffle_button.accessibleName() == "Shuffle, off"
    qtbot.mouseClick(bar.shuffle_button, Qt.MouseButton.LeftButton)
    assert not bar.shuffle_button.isChecked()  # only the core's answer checks it
    bar.show_state(snap(shuffle=True), UiMemory(), NOW)
    assert bar.shuffle_button.isChecked()
    assert bar.shuffle_button.accessibleName() == "Shuffle, on"
    qtbot.mouseClick(bar.shuffle_button, Qt.MouseButton.LeftButton)
    for mode in RepeatMode:
        bar.show_state(snap(repeat=mode), UiMemory(), NOW)
        assert bar.repeat_button.isChecked() is (mode is not RepeatMode.OFF)
        assert bar.repeat_button.accessibleName() == f"Repeat {mode.value}"
        assert bar.repeat_button.property("ccIconName") == (
            "repeat-1" if mode is RepeatMode.ONE else "repeat"
        )
        qtbot.mouseClick(bar.repeat_button, Qt.MouseButton.LeftButton)
    assert got == [
        SetShuffle(True),
        SetShuffle(False),
        SetRepeat(RepeatMode.ALL),
        SetRepeat(RepeatMode.ONE),
        SetRepeat(RepeatMode.OFF),
    ]


def test_no_device_disables_with_tooltip(bar: PlayerBar) -> None:
    bar.show_state(snap(selected=None), UiMemory(), NOW)
    for button in (bar.play_button, bar.next_button, bar.stop_button, bar.shuffle_button):
        assert not button.isEnabled()
        assert button.toolTip() == "Choose a device first"
    assert not bar.seek.isEnabled() and not bar.volume.isEnabled()
    assert bar.queue_button.isEnabled()


def test_title_and_status(bar: PlayerBar) -> None:
    bar.show_state(snap(), UiMemory(), NOW)
    assert bar.title.full_text == "Tears of Steel"
    assert bar.status.text() == "4:21 / 12:14"
    bar.show_state(snap(PlayerState.IDLE, with_plan=None), UiMemory(), NOW)
    assert bar.title.full_text == "Nothing playing"
    assert bar.status.text() == ""


def test_long_title_is_elided(bar: PlayerBar) -> None:
    long = "A very long title " * 20
    bar.show_state(snap(entries=(QueueEntry("i1", long, 10.0),)), UiMemory(), NOW)
    assert bar.title.text() != long and bar.title.text().endswith("…")
    assert bar.title.toolTip() == long and bar.title.accessibleName() == long


def test_queue_button_opens_queue(qtbot: Any, bar: PlayerBar) -> None:
    with qtbot.waitSignal(bar.queueRequested, timeout=1000):
        qtbot.mouseClick(bar.queue_button, Qt.MouseButton.LeftButton)


# ---- volume ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "muted", "glyph", "name"),
    [
        (0.8, False, "volume-2", "Mute"),
        (0.2, False, "volume-1", "Mute"),
        (0.8, True, "volume-x", "Unmute"),
    ],
)
def test_volume_button(
    qtbot: Any,
    bar: PlayerBar,
    got: list[Command],
    level: float,
    muted: bool,
    glyph: str,
    name: str,
) -> None:
    bar.show_state(snap(level=level, muted=muted), UiMemory(), NOW)
    assert bar.volume_button.property("ccIconName") == glyph
    assert bar.volume_button.accessibleName() == name
    assert bar.volume.value() == round(level * 100)
    assert bar.volume.accessibleDescription() == f"{round(level * 100)} percent"
    qtbot.mouseClick(bar.volume_button, Qt.MouseButton.LeftButton)
    assert got == [SetMuted(not muted)]


def test_volume_render_sends_nothing(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(level=0.3), UiMemory(), NOW)
    bar.show_state(snap(level=0.7), UiMemory(), NOW)
    assert got == []


def test_volume_drag_throttled_and_echo_ignored(
    qtbot: Any, bar: PlayerBar, got: list[Command]
) -> None:
    bar.show_state(snap(level=0.5), UiMemory(), NOW)
    bar.volume.setSliderDown(True)
    for value in (52, 54, 56, 58):
        bar.volume.setValue(value)
    assert got == [SetVolume(0.52)]  # the rest within 100 ms are folded
    bar.show_state(snap(level=0.1), UiMemory(), NOW)  # device echo while pressed
    assert bar.volume.value() == 58
    qtbot.waitUntil(lambda: SetVolume(0.58) in got, timeout=1000)
    bar.volume.setValue(70)
    bar.volume.setSliderDown(False)  # release sends the final value
    assert got[-1] == SetVolume(0.7)
    assert got.count(SetVolume(0.7)) == 1


def test_volume_wheel_steps_5(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(level=0.5), UiMemory(), NOW)
    centre = QPointF(bar.volume.rect().center())
    event = QWheelEvent(
        centre,
        QPointF(bar.volume.mapToGlobal(centre.toPoint())),
        QPoint(),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(bar.volume, event)
    assert got == [SetVolume(0.55)]


def test_volume_disabled_without_level(bar: PlayerBar) -> None:
    bar.show_state(snap(level=None), UiMemory(), NOW)
    assert not bar.volume.isEnabled() and not bar.volume_button.isEnabled()


# ---- seek bar --------------------------------------------------------------------------------


def test_seek_range_and_value(bar: PlayerBar) -> None:
    bar.show_state(snap(position=261, duration=734), UiMemory(), NOW)
    assert (bar.seek.minimum(), bar.seek.maximum(), bar.seek.value()) == (0, 734000, 261000)
    assert bar.seek.accessibleName() == "Seek"
    assert bar.seek.accessibleDescription() == "4 minutes 21 seconds of 12 minutes 14 seconds"


def test_seek_disabled_with_unknown_duration(bar: PlayerBar) -> None:
    bar.show_state(snap(duration=None), UiMemory(), NOW)
    assert not bar.seek.isEnabled()
    assert bar.status.text() == "4:21 / --:--"


def test_drag_ignores_progress_and_seeks_on_release(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(position=100), UiMemory(), NOW)
    bar.seek.setSliderDown(True)
    bar.seek.setValue(400_000)
    for pos in (101, 102, 103):  # live updates while the handle is held
        bar.show_state(snap(position=pos), UiMemory(), NOW)
        assert bar.seek.value() == 400_000
    assert got == []
    bar.seek.setSliderDown(False)
    assert got == [Seek(400.0)]


def test_released_value_held_until_device_catches_up(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(position=100), UiMemory(), NOW)
    bar.seek.setSliderDown(True)
    bar.seek.setValue(400_000)
    bar.seek.setSliderDown(False)
    bar.show_state(snap(position=104), UiMemory(), NOW)  # stale tick from before the seek
    assert bar.seek.value() == 400_000
    bar.show_state(snap(PlayerState.LOADING, position=400), UiMemory(), NOW)  # still loading
    assert bar.seek.value() == 400_000
    bar.show_state(snap(position=401), UiMemory(), NOW)  # caught up: follow again
    assert bar.seek.value() == 401_000 and bar.seek.holding is None
    bar.show_state(snap(position=402), UiMemory(), NOW)
    assert bar.seek.value() == 402_000


def test_hold_ends_after_timeout(qtbot: Any, bar: PlayerBar) -> None:
    bar.seek._hold_timer.setInterval(50)
    bar.show_state(snap(position=100), UiMemory(), NOW)
    bar.seek.setSliderDown(True)
    bar.seek.setValue(400_000)
    bar.seek.setSliderDown(False)
    bar.show_state(snap(position=104), UiMemory(), NOW)  # the seek failed or went elsewhere
    qtbot.waitUntil(lambda: bar.seek.value() == 104_000, timeout=2000)
    assert bar.seek.holding is None


def test_click_on_groove_jumps_and_seeks(qtbot: Any, bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(position=0, duration=1000), UiMemory(), NOW)
    x = bar.seek.x_of(750_000)
    point = QPoint(x, bar.seek.height() // 2)
    qtbot.mouseClick(bar.seek, Qt.MouseButton.LeftButton, pos=point)
    assert len(got) == 1 and isinstance(got[0], Seek)
    assert got[0].position == pytest.approx(750, abs=1000 / bar.seek.width() * 2 + 1)


def test_keyboard_seeks_accumulate(qtbot: Any, bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(position=100), UiMemory(), NOW)
    bar.seek.setFocus()
    for _ in range(3):
        qtbot.keyClick(bar.seek, Qt.Key.Key_Right)
    bar.show_state(snap(position=101), UiMemory(), NOW)  # ignored while keys are pending
    assert bar.seek.value() == 130_000 and got == []
    qtbot.keyClick(bar.seek, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    qtbot.keyClick(bar.seek, Qt.Key.Key_PageDown)
    qtbot.keyClick(bar.seek, Qt.Key.Key_Left)
    qtbot.waitUntil(lambda: bool(got), timeout=2000)
    assert got == [Seek(120.0)]  # 100 + 30 + 60 - 60 - 10: one Seek after the last key
    qtbot.keyClick(bar.seek, Qt.Key.Key_End)
    qtbot.waitUntil(lambda: len(got) == 2, timeout=2000)
    qtbot.keyClick(bar.seek, Qt.Key.Key_Home)
    qtbot.keyClick(bar.seek, Qt.Key.Key_Left)  # clamped at 0
    qtbot.waitUntil(lambda: len(got) == 3, timeout=2000)
    assert got[1:] == [Seek(734.0), Seek(0.0)]


def test_up_down_and_wheel_do_not_move_the_seek_bar(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(position=100), UiMemory(), NOW)
    bar.seek.setFocus()
    for key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
        QApplication.sendEvent(
            bar.seek,
            QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier),
        )
    centre = QPointF(bar.seek.rect().center())
    QApplication.sendEvent(
        bar.seek,
        QWheelEvent(
            centre,
            QPointF(bar.seek.mapToGlobal(centre.toPoint())),
            QPoint(),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        ),
    )
    assert bar.seek.value() == 100_000 and got == []


def _pixel(bar: PlayerBar, seconds: float) -> QColor:
    image = bar.seek.grab().toImage()
    return image.pixelColor(bar.seek.x_of(int(seconds * 1000)), image.height() // 2)


def test_buffered_range_is_painted(bar: PlayerBar) -> None:
    bar.show_state(snap(position=100, duration=1000), UiMemory(), NOW)
    plain = _pixel(bar, 500)
    bar.show_state(snap(position=100, duration=1000, buffered=(0, 800)), UiMemory(), NOW)
    assert _pixel(bar, 500) != plain  # buffered tint over the groove
    assert _pixel(bar, 900) == plain  # beyond the buffered end: groove only


def test_buffered_range_populates_to_the_end_of_the_groove(
    qtbot: Any, bar: PlayerBar, got: list[Command]
) -> None:
    """When buffered_end reaches duration, the buffered bar fills all the way to the groove end
    (no unpopulated half-thumb gap), and clicking that rightmost end still seeks to duration."""
    bar.show_state(snap(position=200, duration=1000), UiMemory(), NOW)
    _opt, groove, _handle = bar.seek._geometry()
    mid_y = groove.center().y()
    right_x = groove.right() - 2
    plain_end = bar.seek.grab().toImage().pixelColor(right_x, mid_y)

    bar.show_state(snap(position=200, duration=1000, buffered=(0, 1000)), UiMemory(), NOW)
    image = bar.seek.grab().toImage()
    mid_buf = image.pixelColor(groove.center().x(), mid_y)
    assert image.pixelColor(right_x, mid_y) == mid_buf
    assert mid_buf != plain_end

    # When buffered_end does not exceed the current position, no buffered tint leaks past the thumb.
    bar.show_state(snap(position=990, duration=1000, buffered=(0, 990)), UiMemory(), NOW)
    assert bar.seek.grab().toImage().pixelColor(right_x, mid_y) == plain_end

    # Clicking the rightmost end of the groove jumps to duration and emits Seek(1000.0).
    bar.show_state(snap(position=200, duration=1000, buffered=(0, 1000)), UiMemory(), NOW)
    end_pos = QPoint(right_x, bar.seek.height() // 2)
    qtbot.mouseClick(bar.seek, Qt.MouseButton.LeftButton, pos=end_pos)
    assert got == [Seek(1000.0)]


def test_switching_disables_seek_and_shows_stripes(bar: PlayerBar) -> None:
    bar.show_state(snap(PlayerState.BUFFERING, position=100, duration=1000), SEEKING, NOW)
    assert bar.seek.shimmer and not bar.seek.isEnabled()
    assert bar.status.text() == "Seeking..."
    bar.seek.grab()  # paints without error


# ---- narrow ----------------------------------------------------------------------------------


def test_narrow_moves_volume_into_popup(qtbot: Any, bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(), UiMemory(), NOW)
    bar.set_narrow(True)
    assert bar.centre_box.width() == 360
    assert bar.stop_button.isHidden() and bar.subtitles_button.isHidden()
    assert bar.volume.parentWidget() is bar.volume_popup
    assert bar.volume_button.accessibleName() == "Volume"
    qtbot.mouseClick(bar.volume_button, Qt.MouseButton.LeftButton)
    assert bar.volume_popup.isVisible() and got == []
    bar.volume_popup.hide()
    bar.set_narrow(False)
    assert bar.volume.parentWidget() is not bar.volume_popup and bar.volume.isVisible()
    assert not bar.stop_button.isHidden()
    assert bar.volume_button.accessibleName() == "Mute"


# ---- now-playing panel -----------------------------------------------------------------------


@pytest.fixture
def panel(qtbot: Any) -> NowPlayingView:
    view = NowPlayingView()
    qtbot.addWidget(view)
    view.resize(700, 200)
    view.show()
    return view


@pytest.mark.parametrize(
    ("mode", "key", "text"),
    [
        (PlayMode.DIRECT, "direct", "Direct"),
        (PlayMode.REMUX, "remux", "Remux"),
        (PlayMode.AUDIO_TRANSCODE, "audio", "Audio"),
        (PlayMode.VIDEO_TRANSCODE, "transcode", "Transcode"),
    ],
)
def test_panel_shows_title_device_badge(
    panel: NowPlayingView, mode: PlayMode, key: str, text: str
) -> None:
    panel.show_state(snap(with_plan=plan(mode)), UiMemory(), NOW)
    assert panel.title.full_text == "Tears of Steel"
    assert panel.device.text() == "on Living Room TV"
    assert panel.badge.isVisible() and panel.badge.text() == text
    assert panel.badge.property("badge") == key
    assert panel.badge.toolTip() == player.BADGES[mode][2]
    assert panel.thumbnail.size().toTuple() == (160, 90)
    assert panel.thumbnail.pixmap() is not None and not panel.thumbnail.pixmap().isNull()


def test_panel_nothing_playing(panel: NowPlayingView) -> None:
    panel.show_state(snap(PlayerState.IDLE, with_plan=None), UiMemory(), NOW)
    assert panel.title.full_text == "Nothing playing"
    assert panel.device.text() == "" and not panel.badge.isVisible()
    assert not panel.stop_button.isEnabled()


def test_panel_stop(qtbot: Any, panel: NowPlayingView) -> None:
    got: list[Command] = []
    panel.commandRequested.connect(got.append)
    panel.show_state(snap(), UiMemory(), NOW)
    qtbot.mouseClick(panel.stop_button, Qt.MouseButton.LeftButton)
    assert got == [Stop()]


# ---- main window: wiring through the bridge --------------------------------------------------


def test_window_play_reaches_the_core(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    push(qtbot, core, bridge, snap(PlayerState.PAUSED))
    assert window.bar_title.full_text == "Tears of Steel"
    assert window.panel_title.full_text == "Tears of Steel"
    qtbot.mouseClick(window.player_bar.play_button, Qt.MouseButton.LeftButton)
    assert sent == [Play()]


def test_window_follows_progress_events(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    push(qtbot, core, bridge, snap(position=10))
    with qtbot.waitSignal(bridge.progressChanged, timeout=5000):
        core.emit(PositionChanged(Progress(20.0, 734.0)))
    assert window.player_bar.seek.value() == 20_000
    assert window.player_bar.status.text() == "0:20 / 12:14"


def test_window_queue_button_selects_queue(qtbot: Any, window: MainWindow) -> None:
    qtbot.mouseClick(window.player_bar.queue_button, Qt.MouseButton.LeftButton)
    assert window.sidebar.current() is View.QUEUE


def test_window_narrow_hides_bar_stop(window: MainWindow) -> None:
    window.resize(800, 600)
    assert window.player_bar.narrow and window.player_bar.stop_button.isHidden()
    window.resize(1100, 700)
    assert not window.player_bar.narrow and not window.player_bar.stop_button.isHidden()


# ---- M6.4.4 polish ---------------------------------------------------------------------------


def test_no_focus_ring_on_launch(qtbot: Any, window: MainWindow) -> None:
    window.activateWindow()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is not None, timeout=2000)
    assert QApplication.focusWidget() is window.content
    navs = [b for b in window.sidebar.findChildren(QPushButton) if b.property("nav")]
    assert navs and not any(b.hasFocus() for b in navs)


def test_toast_floats_over_the_content(qtbot: Any, window: MainWindow) -> None:
    window.resize(1100, 700)
    qtbot.wait(20)
    splitter_height = window.splitter.height()
    assert window.content.layout().indexOf(window.toast) == -1
    window.toast.show_message("Added 12 files")
    qtbot.wait(20)
    assert window.toast.isVisible()
    assert window.splitter.height() == splitter_height  # nothing pushed up
    geo, content = window.toast.geometry(), window.content.rect()
    assert content.contains(geo)
    assert abs(geo.center().x() - content.center().x()) <= 1
    assert content.bottom() - geo.bottom() <= 24
    window.resize(1300, 800)  # follows the content
    qtbot.waitUntil(
        lambda: abs(window.toast.geometry().center().x() - window.content.rect().center().x()) <= 1,
        timeout=2000,
    )


@pytest.mark.parametrize(
    ("width", "centre"), [(1000, (360, 400)), (1100, (440, 500)), (1300, (520, 520))]
)
def test_bar_fits_wide_windows(
    qtbot: Any, window: MainWindow, width: int, centre: tuple[int, int]
) -> None:
    window.resize(width, 700)
    qtbot.waitUntil(lambda: window.width() == width, timeout=2000)
    qtbot.wait(20)
    low, high = centre
    assert low <= window.player_bar.centre_box.width() <= high
    bar = window.player_bar
    assert bar.geometry().right() < window.width()  # nothing pushed out of the window


# ----------------------------------------------------------------------
# M6.4 tester: break attempts on the seek bar, volume and layout.


def test_drag_during_hold_sends_new_seek(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(position=100), UiMemory(), NOW)
    bar.seek.setSliderDown(True)
    bar.seek.setValue(400_000)
    bar.seek.setSliderDown(False)
    assert bar.seek.holding == 400.0
    bar.seek.setSliderDown(True)
    bar.seek.setValue(200_000)
    bar.show_state(snap(position=401), UiMemory(), NOW)  # near old target while dragging: ignored
    assert bar.seek.value() == 200_000
    bar.seek.setSliderDown(False)
    assert got == [Seek(400.0), Seek(200.0)]


def test_render_never_sends(bar: PlayerBar, got: list[Command]) -> None:
    for p in (0, 5, 3000, 5):
        bar.show_state(snap(position=p), UiMemory(), NOW)
    assert got == []


def test_duration_change_mid_drag_keeps_handle_in_range(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(position=100, duration=734), UiMemory(), NOW)
    bar.seek.setSliderDown(True)
    bar.seek.setValue(700_000)
    bar.show_state(snap(position=100, duration=300), UiMemory(), NOW)
    assert bar.seek.value() <= bar.seek.maximum() == 300_000
    bar.seek.setSliderDown(False)
    assert len(got) == 1 and got[0].position <= 300  # type: ignore[attr-defined]


@pytest.mark.parametrize("duration", [0, 0.0, None, 86400 * 20, 2_000_000.0])
def test_extreme_durations_do_not_raise(bar: PlayerBar, duration: float | None) -> None:
    bar.show_state(snap(position=10, duration=duration), UiMemory(), NOW)
    bar.repaint()


@pytest.mark.parametrize("duration", [86400 * 30, 3_000_000.0, 1e12])
def test_duration_over_int32_ms_is_clamped(bar: PlayerBar, duration: float) -> None:
    """T-M64-1: ms values beyond int32 clamp instead of raising OverflowError."""
    bar.show_state(
        snap(position=duration, duration=duration, buffered=(0.0, duration)), UiMemory(), NOW
    )
    bar.repaint()
    assert bar.seek.maximum() == bar.seek.value() == 2**31 - 1


@pytest.mark.parametrize("position", [9999.0, 1e6])
def test_position_outside_duration_is_clamped(bar: PlayerBar, position: float) -> None:
    bar.show_state(snap(position=position, duration=100), UiMemory(), NOW)
    assert 0 <= bar.seek.value() <= 100_000


@pytest.mark.parametrize("buffered", [(500.0, 600.0), (50.0, 5000.0), (0.0, 0.0)])
def test_odd_buffered_ranges_paint(bar: PlayerBar, buffered: tuple[float, float]) -> None:
    bar.show_state(snap(position=20, duration=100, buffered=buffered), UiMemory(), NOW)
    bar.repaint()


def test_keys_ignored_without_duration(qtbot: Any, bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(duration=None), UiMemory(), NOW)
    bar.seek.setFocus()
    qtbot.keyClick(bar.seek, Qt.Key.Key_Right)
    qtbot.wait(300)
    assert got == []


def test_volume_wheel_bounds_and_level_none(bar: PlayerBar, got: list[Command]) -> None:
    bar.show_state(snap(level=None), UiMemory(), NOW)
    assert not bar.volume.isEnabled()
    bar.show_state(snap(level=0.0), UiMemory(), NOW)
    assert bar.volume.isEnabled() and bar.volume.value() == 0
    bar.show_state(snap(level=1.0), UiMemory(), NOW)
    assert bar.volume.value() == 100


@pytest.mark.parametrize("width", [1000, 1050, 1100, 1140, 1400])
def test_bar_does_not_exceed_width(qtbot: Any, width: int) -> None:
    w = PlayerBar()
    qtbot.addWidget(w)
    w.show_state(snap(entries=snap().queue.entries[:1]), UiMemory(), NOW)
    w.resize(width, 92)
    w.show()
    qtbot.waitExposed(w)
    assert w.width() == width
    assert w.minimumSizeHint().width() <= width


@pytest.mark.parametrize("duration", [1e12, 3_000_000.0])
def test_clamped_slider_keys_and_extreme_buffered(
    qtbot: Any, bar: PlayerBar, got: list[Command], duration: float
) -> None:
    """Re-check: End/Home/arrows at MAX_MS, huge buffered start/end with small duration."""
    bar.show_state(snap(position=1, duration=duration), UiMemory(), NOW)
    bar.seek.setFocus()
    qtbot.keyClick(bar.seek, Qt.Key.Key_End)
    qtbot.keyClick(bar.seek, Qt.Key.Key_Right)
    qtbot.keyClick(bar.seek, Qt.Key.Key_Home)
    qtbot.wait(300)
    assert all(isinstance(c, Seek) and 0 <= c.position <= duration for c in got)


def test_stacked_panel_keeps_enable_rules_and_dispatch(qtbot: Any, bar: PlayerBar) -> None:
    """Designer layout change (stack below 480 px, accent toggles) keeps rules and commands."""
    from PySide6.QtWidgets import QBoxLayout

    from chromecastplaylist.core.commands import SetRepeat, SetShuffle

    sent: list[Command] = []
    bar.commandRequested.connect(sent.append)
    bar.show_state(snap(), UiMemory(), NOW)
    bar.show()
    qtbot.waitExposed(bar)
    for b in (bar.shuffle_button, bar.repeat_button):
        assert b.isEnabled()
    bar.shuffle_button.click()
    bar.repeat_button.click()
    assert [type(c) for c in sent] == [SetShuffle, SetRepeat]
    bar.show_state(snap(selected=None), UiMemory(), NOW)
    from chromecastplaylist.ui.player import NowPlayingView

    view = NowPlayingView()
    qtbot.addWidget(view)
    view.show_state(snap(), UiMemory(), NOW)
    for width, direction in (
        (300, QBoxLayout.Direction.TopToBottom),
        (479, QBoxLayout.Direction.TopToBottom),
        (480, QBoxLayout.Direction.LeftToRight),
        (700, QBoxLayout.Direction.LeftToRight),
        (300, QBoxLayout.Direction.TopToBottom),
    ):
        view.resize(width, 400)
        view.show()
        qtbot.waitExposed(view)
        assert view._row.direction() == direction
        assert view.stop_button.isEnabled()


def test_huge_buffered_and_position_small_duration(bar: PlayerBar) -> None:
    bar.show_state(snap(position=1e15, duration=100, buffered=(1e15, 1e18)), UiMemory(), NOW)
    bar.repaint()
    assert bar.seek.value() == 100_000


# ----------------------------------------------------------------------
# M8.2.2: the desktop seek preview (``SeekPreview``, seek-preview spec 4).
#
# Sheets are painted here: every cell a different colour, so the cell shown can be checked.
KEY = "0123456789abcdef0123456789abcdef"
INFO = ThumbnailInfo("i1", ThumbnailStatus.READY, KEY, 3.0, 245, sheets=3)  # 734 s / 3


def colour(i: int) -> QColor:
    return QColor((i * 37) % 256, (i * 91) % 256, (i * 53) % 256)


@pytest.fixture
def sheets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    folder = thumbnails.thumbnails_dir() / KEY
    folder.mkdir(parents=True)
    for n in range(3):
        image = QImage(1600, 900, QImage.Format.Format_RGB32)
        painter = QPainter(image)
        for cell in range(100):
            x, y = (cell % 10) * 160, (cell // 10) * 90
            painter.fillRect(x, y, 160, 90, colour(n * 100 + cell))
        painter.end()
        assert image.save(str(folder / thumbnails.sheet_name(n)), "PNG")  # any format Qt reads
    return folder


def shown(bar: PlayerBar, info: ThumbnailInfo | None = INFO, **changes: Any) -> None:
    bar.show_state(dataclasses.replace(snap(**changes), thumbnails=info), UiMemory(), NOW)


def loaded(qtbot: Any, bar: PlayerBar, count: int = 3) -> None:
    qtbot.waitUntil(lambda: len(bar.seek._sheets) == count, timeout=3000)


def active(qtbot: Any, bar: PlayerBar, y: int = 300) -> None:
    bar.move(0, y)  # room above the bar on the (offscreen) screen
    bar.activateWindow()
    qtbot.waitUntil(bar.seek.isActiveWindow, timeout=3000)


def hover(bar: PlayerBar, fraction: float) -> int:
    seek = bar.seek
    _opt, groove, _handle = seek._geometry()
    x = int(groove.x() + groove.width() * fraction)
    point = QPointF(x, seek.height() / 2)
    event = QMouseEvent(
        QMouseEvent.Type.MouseMove,
        point,
        seek.mapToGlobal(point),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(seek, event)
    return seek.value_at(x)


def mean(pixmap: Any) -> QColor:
    return pixmap.toImage().pixelColor(80, 45)


def test_hover_shows_the_frame_of_that_time_above_the_bar(
    qtbot: Any, bar: PlayerBar, sheets: Path
) -> None:
    shown(bar)
    loaded(qtbot, bar)
    active(qtbot, bar)
    value = hover(bar, 0.5)
    preview = bar.seek.preview
    assert preview.isVisible() and preview.frame.isVisible()
    i = min(round(value / 1000 / 3.0), 244)
    assert mean(preview.frame.pixmap()) == colour(i)
    assert preview.frame.size().width() == 160 and preview.frame.size().height() == 90
    assert preview.time.text() == player_time(value)
    top = bar.seek.mapToGlobal(QPoint(0, 0)).y()
    assert preview.geometry().bottom() < top  # above the slider
    window = bar.window()
    left = window.mapToGlobal(QPoint(0, 0)).x()
    assert preview.x() >= left + 8 and preview.geometry().right() <= left + window.width() - 8
    assert preview.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert preview.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)


def test_at_the_top_of_the_screen_it_flips_below(qtbot: Any, bar: PlayerBar, sheets: Path) -> None:
    shown(bar)
    loaded(qtbot, bar)
    active(qtbot, bar, y=0)
    hover(bar, 0.5)
    below = bar.seek.mapToGlobal(QPoint(0, bar.seek.height())).y()
    assert bar.seek.preview.y() >= below


def player_time(ms: int) -> str:
    from chromecastplaylist.ui.player import format_time

    return format_time(ms / 1000)


def test_near_the_ends_the_box_stays_inside_the_window(
    qtbot: Any, bar: PlayerBar, sheets: Path
) -> None:
    shown(bar)
    loaded(qtbot, bar)
    active(qtbot, bar)
    window = bar.window()
    left = window.mapToGlobal(QPoint(0, 0)).x()
    for fraction in (0.0, 1.0):
        value = hover(bar, fraction)
        box = bar.seek.preview.geometry()
        assert box.left() >= left + 8 and box.right() <= left + window.width() - 8
        last = colour(244) if value else colour(0)
        assert mean(bar.seek.preview.frame.pixmap()) == last


@pytest.mark.parametrize(
    "info",
    [
        None,
        ThumbnailInfo("i1", ThumbnailStatus.PENDING),
        ThumbnailInfo("i1", ThumbnailStatus.UNAVAILABLE),
    ],
)
def test_without_a_ready_sprite_the_preview_is_time_only(
    qtbot: Any, bar: PlayerBar, info: ThumbnailInfo | None
) -> None:
    shown(bar, info)
    active(qtbot, bar)
    value = hover(bar, 0.25)
    assert bar.seek.preview.isVisible() and not bar.seek.preview.frame.isVisible()
    assert bar.seek.preview.time.text() == player_time(value)


def test_a_missing_sheet_falls_back_to_time_only_for_its_frames(
    qtbot: Any, bar: PlayerBar, sheets: Path
) -> None:
    (sheets / thumbnails.sheet_name(2)).unlink()
    shown(bar)
    loaded(qtbot, bar, 2)
    active(qtbot, bar)
    hover(bar, 0.99)  # frame 24x: sheet 2
    assert not bar.seek.preview.frame.isVisible()
    hover(bar, 0.1)
    assert bar.seek.preview.frame.isVisible()


def test_hidden_when_disabled_nothing_loaded_or_the_pointer_leaves(
    qtbot: Any, bar: PlayerBar, sheets: Path
) -> None:
    shown(bar)
    active(qtbot, bar)
    hover(bar, 0.5)
    assert bar.seek.preview.isVisible()
    QApplication.sendEvent(bar.seek, QMouseEvent(QMouseEvent.Type.Leave, QPointF(), QPointF(),
                                                 Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                                                 Qt.KeyboardModifier.NoModifier))  # fmt: skip
    assert not bar.seek.preview.isVisible()
    hover(bar, 0.5)
    shown(bar, selected=None)  # no device: the slider is disabled
    assert not bar.seek.isEnabled() and not bar.seek.preview.isVisible()
    hover(bar, 0.5)
    assert not bar.seek.preview.isVisible()
    shown(bar, duration=None)  # nothing to seek in
    hover(bar, 0.5)
    assert not bar.seek.preview.isVisible()


def test_keys_show_the_pending_target_then_it_hides(
    qtbot: Any, bar: PlayerBar, sheets: Path
) -> None:
    shown(bar, position=261.0)
    loaded(qtbot, bar)
    active(qtbot, bar)
    bar.seek.setFocus()
    qtbot.keyClick(bar.seek, Qt.Key.Key_Right)
    preview = bar.seek.preview
    assert preview.isVisible() and preview.time.text() == "4:31"
    assert mean(preview.frame.pixmap()) == colour(round(271 / 3))
    handle_x = bar.seek.mapToGlobal(QPoint(bar.seek.x_of(bar.seek.value()), 0)).x()
    assert abs(preview.geometry().center().x() - handle_x) <= 1 or preview.x() <= handle_x
    qtbot.waitUntil(lambda: not bar.seek.key_pending(), timeout=2000)
    assert preview.isVisible()  # stays 600 ms after the commit
    qtbot.waitUntil(lambda: not preview.isVisible(), timeout=2000)


def test_drag_previews_the_handle_and_hides_on_release(
    qtbot: Any, bar: PlayerBar, sheets: Path
) -> None:
    shown(bar)
    loaded(qtbot, bar)
    active(qtbot, bar)
    bar.seek.setSliderDown(True)
    bar.seek.setSliderPosition(600_000)  # what a drag does: sliderMoved
    preview = bar.seek.preview
    assert preview.isVisible() and preview.time.text() == "10:00"
    assert mean(preview.frame.pixmap()) == colour(200)
    bar.seek.setSliderDown(False)
    assert not preview.isVisible()


def test_a_new_item_drops_the_old_sheets(qtbot: Any, bar: PlayerBar, sheets: Path) -> None:
    shown(bar)
    loaded(qtbot, bar)
    shown(bar, ThumbnailInfo("i2", ThumbnailStatus.PENDING))
    assert bar.seek._sheets == {} and bar.seek.frame_at(10.0) is None


def test_hover_to_visible_frame_is_within_200_ms_with_loaded_sheets(
    qtbot: Any, bar: PlayerBar, sheets: Path
) -> None:
    import time

    shown(bar)
    loaded(qtbot, bar)
    active(qtbot, bar)
    start = time.perf_counter()
    hover(bar, 0.4)
    QApplication.processEvents()
    took = time.perf_counter() - start
    assert bar.seek.preview.isVisible() and bar.seek.preview.frame.isVisible()
    assert took < 0.2
