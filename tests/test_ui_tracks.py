# ruff: noqa: F401, F811
"""Desktop tracks: track menus, Delay and style dialog, Why transcoding? (M6.6, M6.16, M6.19)."""

from __future__ import annotations

import dataclasses
import itertools
from collections.abc import Iterator
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QLocale, QPoint, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QStyle, QWidget

from chromecastplaylist.core.commands import (
    Command,
    SelectAudio,
    SelectSubtitle,
    SetSubtitleDelay,
    UpdateSettings,
)
from chromecastplaylist.core.events import (
    PlanInfo,
    PlayerState,
    Snapshot,
    Track,
    TrackKind,
    TrackState,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.settings import Settings, Theme
from chromecastplaylist.core.subtitle_style import EdgeType, FontFamily, FontStyle, SubtitleStyle
from chromecastplaylist.ui import derived
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.derived import SwitchKind, UiMemory
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.ui.notices import Target
from chromecastplaylist.ui.player import status_line
from chromecastplaylist.ui.theme import apply_theme
from chromecastplaylist.ui.tracks import (
    POSITION_DEBOUNCE_MS,
    STYLE_DEBOUNCE_MS,
    PlanDialog,
    StylePreview,
    SubtitleDialog,
    TrackMenus,
    alpha_byte,
    block_top,
    cast_colour,
    describe_style,
    language_name,
    next_track,
    non_default,
    opacity_percent,
    plan_title,
    preview_font,
    short_label,
    style_colour,
    track_label,
    wrap_words,
)
from helpers.ui import (  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]
    EN_51,
    FR_20,
    FULL,
    S_EN,
    S_PGS,
    TRACKS,
    X_ES,
    Core,
    bridge,
    clock,
    core,
    derived_snap,
    make_window,
    push,  # type: ignore[import-not-found]
    sent,
    snap,
    themed,  # type: ignore[import-not-found]
    ui_settings,
    window,
    with_tracks,
)
from helpers.ui import derived_plan as plan
from helpers.ui import (
    plan_info as info,
)

pytestmark = pytest.mark.gui


# ----------------------------------------------------------------------
# M6.6: track menus, the subtitle Delay and style dialog, the "Why transcoding?" panel.


# ---- pure helpers ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "name"),
    [
        ("en", "English"),
        ("eng", "English"),
        ("fre", "French"),
        ("pt-BR", "Portuguese"),
        ("und", "Unknown language"),
        ("zz", "Unknown language"),
        ("", "Unknown language"),
        (None, "Unknown language"),
    ],
)
def test_language_name(code: str | None, name: str) -> None:
    assert language_name(code) == name


def test_track_labels() -> None:
    assert track_label(EN_51) == "English - 5.1 AC3 (Default)"
    assert track_label(FR_20) == "French - Commentary - 2.0 AAC"
    assert track_label(S_EN) == "English - SRT (Default)"
    assert track_label(S_PGS) == "Unknown language - PGS (Forced)"
    assert track_label(X_ES) == "Spanish - SRT (SDH, External file)"
    odd = Track("a:9", TrackKind.AUDIO, "dts", None, channels=3)
    assert track_label(odd) == "Unknown language - 3 ch DTS"
    assert short_label(EN_51) == "English 5.1" and short_label(S_EN) == "English"


def test_cycle_order() -> None:
    assert next_track(TRACKS, TrackKind.AUDIO) == SelectAudio("a:2")
    assert next_track(dataclasses.replace(TRACKS, audio_id="a:2"), TrackKind.AUDIO) == (
        SelectAudio("a:1")
    )
    order = [None, "s:3", "s:4", "x:0", None]
    for here, then in itertools.pairwise(order):
        state = dataclasses.replace(TRACKS, subtitle_id=here)
        assert next_track(state, TrackKind.SUBTITLE) == SelectSubtitle(then)
    one = TrackState((EN_51,), "a:1")
    assert next_track(one, TrackKind.AUDIO) is None
    assert next_track(one, TrackKind.SUBTITLE) is None  # Off only: nothing to cycle
    stale = dataclasses.replace(TRACKS, audio_id="a:77")  # unknown: start at the first
    assert next_track(stale, TrackKind.AUDIO) == SelectAudio("a:1")


def test_non_default() -> None:
    assert not non_default(TRACKS, TrackKind.AUDIO)
    assert non_default(dataclasses.replace(TRACKS, audio_id="a:2"), TrackKind.AUDIO)
    assert not non_default(TRACKS, TrackKind.SUBTITLE)  # off
    assert non_default(dataclasses.replace(TRACKS, subtitle_id="x:0"), TrackKind.SUBTITLE)


def test_colour_round_trip() -> None:
    for value in ("#FFFFFFFF", "#FFFF00FF", "#12345678", "#00000000"):
        assert cast_colour(style_colour(value)) == value


# ---- track menus -----------------------------------------------------------------------------


def texts(menu: Any) -> list[str]:
    return [a.text() for a in menu.actions() if not a.isSeparator()]


def find(menu: Any, start: str) -> Any:
    return next(a for a in menu.actions() if a.text().startswith(start))


def test_menus_list_tracks_and_dispatch(qtbot: Any) -> None:
    from PySide6.QtWidgets import QWidget

    host = QWidget()
    qtbot.addWidget(host)
    menus = TrackMenus(host)
    got: list[Command] = []
    menus.commandRequested.connect(got.append)
    style: list[bool] = []
    menus.styleRequested.connect(lambda: style.append(True))
    menus.fill(dataclasses.replace(TRACKS, subtitle_id="s:3"), True)
    assert texts(menus.subtitles) == [
        "Off",
        "English - SRT (Default)",
        "Unknown language - PGS (Forced) - Burned into the video, restarts playback",
        "Spanish - SRT (SDH, External file)",
        "Delay and style...\tCtrl+Shift+S",
        "Load subtitle file...",
    ]
    assert find(menus.subtitles, "English").isChecked()
    assert not find(menus.subtitles, "Off").isChecked()
    assert not find(menus.subtitles, "Load subtitle").isEnabled()  # spec 13 N5
    assert texts(menus.audio) == ["English - 5.1 AC3 (Default)", "French - Commentary - 2.0 AAC"]
    assert find(menus.audio, "English").isChecked()
    find(menus.audio, "French").trigger()
    assert find(menus.audio, "English").isChecked()  # the core's answer moves the check
    find(menus.subtitles, "Off").trigger()
    find(menus.subtitles, "Spanish").trigger()
    find(menus.subtitles, "Delay and style").trigger()
    assert got == [SelectAudio("a:2"), SelectSubtitle(None), SelectSubtitle("x:0")]
    assert style == [True]


def test_menus_disabled_while_switching_and_with_one_audio(qtbot: Any) -> None:
    from PySide6.QtWidgets import QWidget

    host = QWidget()
    qtbot.addWidget(host)
    menus = TrackMenus(host)
    menus.fill(TRACKS, False)
    assert not any(a.isEnabled() for a in menus.audio.actions())
    assert not find(menus.subtitles, "English").isEnabled()
    menus.fill(TrackState((EN_51,), "a:1"), True)
    assert not menus.audio_enabled() and not find(menus.audio, "English").isEnabled()
    menus.fill(TrackState(), True)
    assert texts(menus.audio) == ["No audio tracks"]
    first = menus.audio.actions()[0]
    menus.fill(TrackState(), True)  # unchanged: an open menu is not rebuilt
    assert menus.audio.actions()[0] is first


# ---- main window -----------------------------------------------------------------------------


def test_window_track_buttons(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    bar, panel = window.player_bar, window.now_playing
    push(qtbot, core, bridge, with_tracks(dataclasses.replace(TRACKS, audio_id="a:2")))
    assert bar.subtitles_button.isEnabled() and bar.audio_button.isEnabled()
    assert bar.audio_button.accessibleName() == "Audio, French 2.0"
    assert bar.audio_button.dot and bar.audio_button.accessibleDescription() == "non-default"
    assert bar.subtitles_button.accessibleName() == "Subtitles, Off"
    assert not bar.subtitles_button.dot
    assert panel.audio_button.text() == "Audio: French 2.0"
    assert panel.subtitles_button.text() == "Subtitles: Off"
    assert bar.audio_button.menu() is window.track_menus.audio
    assert panel.subtitles_button.menu() is window.track_menus.subtitles
    overflow = [a.text() for a in window.overflow_menu.actions()]
    assert overflow[:4] == ["File", "Subtitles", "Audio", "View"]
    qtbot.keyClick(window, Qt.Key.Key_S, Qt.KeyboardModifier.ShiftModifier)
    qtbot.keyClick(window, Qt.Key.Key_A, Qt.KeyboardModifier.ShiftModifier)
    assert sent == [SelectSubtitle("s:3"), SelectAudio("a:1")]


def test_window_track_buttons_off_without_device(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, sent: list[Command]
) -> None:
    push(qtbot, core, bridge, with_tracks(selected=None))
    bar = window.player_bar
    assert not bar.subtitles_button.isEnabled() and not bar.audio_button.isEnabled()
    assert bar.audio_button.toolTip() == "Choose a device first"
    qtbot.keyClick(window, Qt.Key.Key_S, Qt.KeyboardModifier.ShiftModifier)
    assert sent == []


def test_window_track_buttons_off_while_switching(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow, clock: Any
) -> None:
    push(qtbot, core, bridge, with_tracks(state=PlayerState.LOADING))
    item = bridge.snapshot.queue.current_item_id
    bridge.memory = UiMemory(SwitchKind.AUDIO, item, clock.now, switch_started=True)
    window._render_player()
    assert not window.player_bar.audio_button.isEnabled()
    assert not window.now_playing.subtitles_button.isEnabled()


def test_window_opens_dialogs(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    window: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bridge, "ffmpeg_command", lambda: FULL)
    push(qtbot, core, bridge, with_tracks(with_plan=info(PlayMode.REMUX, ("Reason one.",))))
    qtbot.keyClick(
        window,
        Qt.Key.Key_S,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    assert window.subtitle_dialog is not None and window.subtitle_dialog.isVisible()
    window.carry_out(Target.WHY)  # the playlist row menu's "Why transcoding?"
    dialog = window.plan_dialog
    assert dialog is not None and dialog.isVisible()
    assert dialog.windowTitle() == "Why it plays directly"
    assert dialog.command.toPlainText() == FULL  # the Qt-only query, not PlanInfo.command
    window.now_playing.why_button.click()
    assert window.plan_dialog is dialog  # reused
    assert not window.now_playing.why_button.isHidden()  # the overlay panel itself is closed


# ---- Delay and style dialog ------------------------------------------------------------------


@pytest.fixture
def subtitle_dialog(qtbot: Any) -> tuple[SubtitleDialog, list[Command]]:
    picks: list[QColor | None] = [QColor(10, 20, 30, 255), None]
    dialog = SubtitleDialog(pick_colour=lambda _c, _p: picks.pop(0))
    qtbot.addWidget(dialog)
    got: list[Command] = []
    dialog.commandRequested.connect(got.append)
    return dialog, got


def test_delay_is_debounced_and_disabled_without_subtitles(
    qtbot: Any, subtitle_dialog: tuple[SubtitleDialog, list[Command]]
) -> None:
    dialog, got = subtitle_dialog
    dialog.show_tracks(TRACKS)  # subtitles off
    assert not dialog.delay.isEnabled()
    assert dialog.delay_caption.text() == "Turn subtitles on to adjust the delay"
    dialog.show_tracks(dataclasses.replace(TRACKS, subtitle_id="s:3", subtitle_delay_ms=1500))
    assert dialog.delay.isEnabled() and dialog.delay.value() == pytest.approx(1.5)
    assert dialog.delay.text().startswith("+") and dialog.delay.text().endswith(" s")
    for button, _step in dialog.delay_buttons[2:]:  # +0.1, +1
        button.click()
    dialog.delay_buttons[2][0].click()
    assert got == []  # still waiting
    with qtbot.waitSignal(dialog.commandRequested, timeout=2000):
        pass
    assert got == [SetSubtitleDelay(2700)]
    # an echo of the old value while a change is pending does not undo the user's value
    dialog.delay.setValue(-0.4)
    dialog.show_tracks(dataclasses.replace(TRACKS, subtitle_id="s:3", subtitle_delay_ms=2700))
    assert dialog.delay.value() == pytest.approx(-0.4)
    with qtbot.waitSignal(dialog.commandRequested, timeout=2000):
        pass
    assert got[-1] == SetSubtitleDelay(-400)
    dialog.reset_button.click()
    with qtbot.waitSignal(dialog.commandRequested, timeout=2000):
        pass
    assert got[-1] == SetSubtitleDelay(0)


def test_delay_typing_sends_once(
    qtbot: Any, subtitle_dialog: tuple[SubtitleDialog, list[Command]]
) -> None:
    dialog, got = subtitle_dialog
    dialog.show_tracks(dataclasses.replace(TRACKS, subtitle_id="s:3"))
    dialog.show()
    dialog.delay.lineEdit().selectAll()
    point = dialog.delay.locale().decimalPoint()
    qtbot.keyClicks(dialog.delay, f"12{point}3")
    qtbot.wait(800)
    assert got == [SetSubtitleDelay(12300)]
    assert dialog.delay.maximum() == 600 and dialog.delay.minimum() == -600


def test_style_sends_the_whole_style(
    qtbot: Any, subtitle_dialog: tuple[SubtitleDialog, list[Command]]
) -> None:
    dialog, got = subtitle_dialog
    dialog.show_style(SubtitleStyle())
    assert dialog.text_white.isChecked() and dialog.edge_black.isChecked()
    assert dialog.size_slider.value() == 100
    dialog.size_slider.setValue(153)  # snaps to 10 % steps
    dialog.text_yellow.click()
    dialog.edge.setCurrentIndex(dialog.edge.findData(EdgeType.DROP_SHADOW))
    with qtbot.waitSignal(dialog.commandRequested, timeout=2000):
        pass
    want = SubtitleStyle(1.5, "#FFFF00FF", EdgeType.DROP_SHADOW, "#000000FF")
    assert got == [UpdateSettings(subtitle_style=want)]
    assert dialog.preview.style_value == want
    dialog.edge_custom.click()  # picker returns a colour
    with qtbot.waitSignal(dialog.commandRequested, timeout=2000):
        pass
    assert got[-1] == UpdateSettings(
        subtitle_style=dataclasses.replace(want, edge_color="#0A141EFF")
    )
    dialog.text_custom.click()  # picker cancelled: nothing sent, Yellow stays checked
    qtbot.wait(500)
    assert len(got) == 2 and dialog.text_yellow.isChecked()


def test_style_echo_does_not_send(
    qtbot: Any, subtitle_dialog: tuple[SubtitleDialog, list[Command]]
) -> None:
    dialog, got = subtitle_dialog
    dialog.show_style(SubtitleStyle(2.0, "#12345678", EdgeType.RAISED, "#FF0000FF"))
    qtbot.wait(500)
    assert got == []
    assert dialog.text_custom.isChecked() and dialog.edge_custom.isChecked()
    assert dialog.edge.currentData() == EdgeType.RAISED and dialog.size_label.text() == "200 %"


# ---- "Why transcoding?" panel ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "title", "summary"),
    [
        (PlayMode.DIRECT, "Why it plays directly", "The file plays as it is."),
        (PlayMode.REMUX, "Why it plays directly", "No quality is lost."),
        (PlayMode.AUDIO_TRANSCODE, "Why transcoding?", "The audio is converted"),
        (PlayMode.VIDEO_TRANSCODE, "Why transcoding?", "This uses the CPU."),
    ],
)
def test_plan_dialog_per_mode(qtbot: Any, mode: PlayMode, title: str, summary: str) -> None:
    dialog = PlanDialog()
    qtbot.addWidget(dialog)
    dialog.show_plan(info(mode, ("First reason.", "Second reason.")), None)
    assert dialog.windowTitle() == title == plan_title(info(mode))
    assert summary in dialog.summary.text()
    assert dialog.reasons.text() == "• First reason.\n• Second reason."
    assert dialog.badge.property("badge") in {"direct", "remux", "audio", "transcode"}


def test_plan_dialog_details_and_copy(qtbot: Any) -> None:
    dialog = PlanDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.show_plan(info(PlayMode.VIDEO_TRANSCODE), FULL)
    assert dialog.reasons.text() == "• No conversion is needed."
    assert not dialog.details.isVisible()
    dialog.details_button.click()
    assert dialog.details.isVisible()
    assert dialog.facts.text() == "Container: mp4\nVideo: H264\nAudio: AAC"
    assert dialog.command.toPlainText() == FULL and not dialog.no_command.isVisible()
    dialog.copy_button.click()
    assert QGuiApplication.clipboard().text() == FULL
    dialog.show_plan(info(PlayMode.DIRECT), None)
    assert dialog.no_command.isVisible() and not dialog.command.isVisible()
    assert not dialog.copy_button.isVisible()
    assert dialog.facts.text() == "Container: mp4\nVideo: unchanged\nAudio: unchanged"
    dialog.show_plan(None, None)
    assert dialog.summary.text() == "Nothing playing" and not dialog.details_button.isVisible()


# ----------------------------------------------------------------------
# M6.6 tester: break-it tests for track menus, delay dialog and panel.


def test_triggering_every_menu_action_rebuilds_without_crash(qtbot: Any) -> None:
    from PySide6.QtWidgets import QWidget

    parent = QWidget()
    qtbot.addWidget(parent)
    menus = TrackMenus(parent)
    got: list[Command] = []
    menus.commandRequested.connect(got.append)
    menus.fill(TRACKS, True)
    for _ in range(5):  # rapid clicks: the clicked action is deleted by the rebuild
        for menu in (menus.subtitles, menus.audio):
            for i in range(len(menu.actions())):
                action = menu.actions()[i]
                if action.isCheckable() and action.isEnabled():
                    action.trigger()
    assert (
        SelectAudio("a:2") in got and SelectSubtitle("s:3") in got and SelectSubtitle(None) in got
    )


def test_menu_survives_hostile_track_data(qtbot: Any) -> None:
    from PySide6.QtWidgets import QWidget

    parent = QWidget()
    qtbot.addWidget(parent)
    menus = TrackMenus(parent)
    odd = tuple(
        Track(f"a:{i}", TrackKind.AUDIO, c, lang, None, channels=ch)
        for i, (c, lang, ch) in enumerate(
            [("", None, None), ("ac3", "und", 0), ("aac", "zz", 99), ("opus", "pt-BR", 2)]
        )
    )
    menus.fill(TrackState(odd, "a:9", None, 0), True)  # stale id
    menus.fill(TrackState(), True)
    menus.fill(TrackState(odd[:1], "a:0"), True)
    assert not menus.audio_enabled()


def test_delay_limits_and_pending_then_subtitles_off(qtbot: Any) -> None:
    dialog = SubtitleDialog(pick_colour=lambda _c, _p: None)
    qtbot.addWidget(dialog)
    got: list[Command] = []
    dialog.commandRequested.connect(got.append)
    dialog.show_tracks(dataclasses.replace(TRACKS, subtitle_id="s:3"))
    dialog.delay.setValue(9999)
    assert dialog.delay.value() == 600
    with qtbot.waitSignal(dialog.commandRequested, timeout=2000):
        pass
    assert got[-1] == SetSubtitleDelay(600_000)
    dialog.delay.setValue(-9999)
    assert dialog.delay.value() == -600
    dialog.show_tracks(TRACKS)  # subtitles off while a change is pending
    qtbot.wait(700)
    assert got[-1] == SetSubtitleDelay(600_000) and len(got) == 1


def test_window_keys_narrow_stale_audio(
    qtbot: Any, core: Core, bridge: Any, window: MainWindow, sent: list[Command]
) -> None:
    window.resize(420, 700)
    qtbot.waitUntil(lambda: window.narrow)
    push(qtbot, core, bridge, with_tracks(dataclasses.replace(TRACKS, audio_id="a:77")))
    QTest.keyClick(window, Qt.Key.Key_A, Qt.KeyboardModifier.ShiftModifier)
    assert sent == [SelectAudio("a:1")]
    push(qtbot, core, bridge, with_tracks(TrackState()))
    QTest.keyClick(window, Qt.Key.Key_A, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClick(window, Qt.Key.Key_S, Qt.KeyboardModifier.ShiftModifier)
    assert sent == [SelectAudio("a:1")]  # nothing to cycle


def test_plan_dialog_follows_updates_and_copy_is_full_command(qtbot: Any) -> None:
    dialog = PlanDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.details_button.click()
    dialog.show_plan(info(PlayMode.VIDEO_TRANSCODE, ("a",)), FULL)
    dialog.show_plan(info(PlayMode.DIRECT), None)
    assert dialog.windowTitle() == "Why it plays directly"
    assert dialog.no_command.isVisible() and not dialog.copy_button.isVisible()
    dialog.show_plan(info(PlayMode.AUDIO_TRANSCODE, ("b",)), FULL)
    assert dialog.windowTitle() == "Why transcoding?" and "b" in dialog.reasons.text()
    assert "a" not in dialog.reasons.text().replace("• ", "").replace("b", "")


# ----------------------------------------------------------------------
# M6.16.4: font, background and position controls of the Delay and style dialog (spec 5.8.1),
# the new preview, and the ``POSITION`` switch kind.

TEXT_ON = dataclasses.replace(TRACKS, subtitle_id="s:3")  # S_EN, a text track
BURNED = dataclasses.replace(TRACKS, subtitle_id="s:4")  # S_PGS, needs burn-in


@pytest.fixture
def dialog(qtbot: Any) -> tuple[SubtitleDialog, list[Command], list[QColor | None]]:
    picks: list[QColor | None] = []
    d = SubtitleDialog(pick_colour=lambda _c, _p: None, pick_background=lambda _c, _p: picks.pop(0))
    qtbot.addWidget(d)
    got: list[Command] = []
    d.commandRequested.connect(got.append)
    return d, got, picks


def styles(got: list[Command]) -> list[SubtitleStyle]:
    return [c.subtitle_style for c in got if isinstance(c, UpdateSettings) and c.subtitle_style]


# ---- pure helpers ----------------------------------------------------------------------------


@pytest.mark.parametrize(("percent", "alpha"), [(0, 0), (5, 13), (50, 0x80), (100, 255)])
def test_opacity_alpha_mapping(percent: int, alpha: int) -> None:
    assert alpha_byte(percent) == alpha
    assert opacity_percent(alpha) == percent


def test_opacity_of_any_alpha_lands_on_the_5_grid() -> None:
    assert all(opacity_percent(a) % 5 == 0 for a in range(256))
    assert opacity_percent(0x99) == 60  # a hand-written value rounds to the grid


def test_block_place() -> None:
    assert block_top(180, 20, None) == pytest.approx(180 * 0.92 - 20)  # 8 % above the bottom
    assert block_top(180, 20, 50) == 90
    assert block_top(180, 20, 0) == 4  # inset
    assert block_top(180, 20, 90) == 180 - 4 - 20  # clamped inside the frame
    assert block_top(180, 20, 85) < block_top(180, 20, None) + 20  # above TV default's bottom


def test_wrap_never_elides() -> None:
    assert wrap_words("Sample subtitle", lambda t: len(t) <= 20) == ["Sample subtitle"]
    assert wrap_words("Sample subtitle", lambda t: len(t) <= 8) == ["Sample", "subtitle"]
    assert wrap_words("Sample subtitle", lambda _t: False) == ["Sample", "subtitle"]


def test_preview_font_mapping(qtbot: Any) -> None:
    base = QFont()
    default = preview_font(base, SubtitleStyle())
    assert default.weight() == QFont.Weight.DemiBold and default.pixelSize() == 14
    serif = preview_font(base, SubtitleStyle(3.0, font_family=FontFamily.SERIF))
    assert serif.families()[0] == "serif" and serif.weight() == QFont.Weight.Normal
    assert serif.pixelSize() == 42
    assert preview_font(base, SubtitleStyle(0.5)).pixelSize() == 7
    caps = preview_font(base, SubtitleStyle(font_family=FontFamily.SMALL_CAPITALS))
    assert caps.capitalization() == QFont.Capitalization.SmallCaps
    both = preview_font(base, SubtitleStyle(font_style=FontStyle.BOLD_ITALIC))
    assert both.weight() == QFont.Weight.Bold and both.italic()
    mono = preview_font(base, SubtitleStyle(font_family=FontFamily.MONOSPACED_SERIF))
    assert mono.families()[:2] == ["Courier New", "Liberation Mono"]


def test_description() -> None:
    assert describe_style(SubtitleStyle()) == (
        "TV default, Regular, white, Outline, background 0 percent, position TV default"
    )
    look = SubtitleStyle(
        foreground_color="#12345678",
        font_family=FontFamily.CURSIVE,
        font_style=FontStyle.ITALIC,
        background_color="#00000080",
        position_percent=30,
    )
    assert describe_style(look) == (
        "Cursive, Italic, custom colour, Outline, background 50 percent,"
        " position 30 percent from the top"
    )


# ---- preview ---------------------------------------------------------------------------------


def _dark_pixels(preview: StylePreview, rows: range) -> int:
    image = preview.grab().toImage()
    return sum(
        1
        for y in rows
        for x in range(0, preview.width(), 2)
        if image.pixelColor(x, y).lightness() < 12
    )


def test_preview_box_and_place(qtbot: Any) -> None:
    preview = StylePreview()
    qtbot.addWidget(preview)
    assert (preview.width(), preview.height()) == (320, 180)
    assert preview.focusPolicy() == Qt.FocusPolicy.NoFocus
    bottom = range(120, 176)
    no_box = _dark_pixels(preview, bottom)
    preview.set_style_value(SubtitleStyle(background_color="#000000FF"))
    boxed = _dark_pixels(preview, bottom)
    assert boxed > no_box + 100  # an opaque black box under the text
    preview.set_style_value(SubtitleStyle(background_color="#000000FF", position_percent=10))
    assert _dark_pixels(preview, range(4, 50)) > 100 and _dark_pixels(preview, bottom) < boxed
    assert "position 10 percent from the top" in preview.accessibleDescription()


# ---- controls --------------------------------------------------------------------------------


def test_font_rows_send_live(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    assert [d.font_combo.itemText(i) for i in range(d.font_combo.count())] == [
        "TV default",
        "Sans serif",
        "Monospaced sans serif",
        "Serif",
        "Monospaced serif",
        "Casual",
        "Cursive",
        "Small capitals",
    ]
    assert d.font_combo.itemData(0, Qt.ItemDataRole.FontRole) is None  # platform font
    sample = d.font_combo.itemData(3, Qt.ItemDataRole.FontRole)
    assert isinstance(sample, QFont) and sample.families()[0] == "serif"
    d.font_combo.setCurrentIndex(3)
    d.font_style.setCurrentIndex(d.font_style.findData(FontStyle.BOLD))
    assert d._style_timer.interval() == STYLE_DEBOUNCE_MS
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got) == [SubtitleStyle(font_family=FontFamily.SERIF, font_style=FontStyle.BOLD)]
    assert d.font_combo.toolTip() == "Serif"


def test_background_opacity_and_swatch(qtbot: Any, dialog: Any) -> None:
    d, got, picks = dialog
    assert d.bg_opacity.value() == 0 and d.bg_label.text() == "0 %"
    assert not d.bg_swatch.isEnabled()
    assert d.bg_swatch.toolTip() == "Raise the opacity to show a box"
    assert d.bg_swatch.accessibleName() == "Background colour, black"
    d.bg_opacity.setValue(50)
    assert d.bg_swatch.isEnabled() and d.bg_label.text() == "50 %"
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got)[-1].background_color == "#00000080"
    picks.extend([QColor(255, 255, 255, 10), None])
    d.bg_swatch.click()  # white; the picked alpha is ignored, the slider's stays
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got)[-1].background_color == "#FFFFFF80"
    assert d.bg_swatch.accessibleName() == "Background colour, white"
    d.bg_swatch.click()  # cancelled: nothing sent
    qtbot.wait(STYLE_DEBOUNCE_MS + 200)
    assert len(got) == 2
    d.bg_opacity.setValue(100)
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got)[-1].background_color == "#FFFFFFFF"
    d.bg_opacity.setValue(37)  # a drag can stop anywhere: snapped to 35 %
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got)[-1].background_color == f"#FFFFFF{alpha_byte(35):02X}"


def test_tv_default_and_custom_height(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    d.show_tracks(TEXT_ON)
    assert d.position.currentText() == "TV default"
    assert not d.height_slider.isEnabled() and d.height_slider.value() == 80
    assert d.height_slider.toolTip() == "Choose Custom height to set the height"
    d.position.setCurrentIndex(1)
    assert d.height_slider.isEnabled()
    assert d._style_timer.interval() == POSITION_DEBOUNCE_MS
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got) == [SubtitleStyle(position_percent=80)]
    d.show_style(SubtitleStyle(position_percent=80))  # the core's echo
    d.position.setCurrentIndex(0)
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got)[-1] == SubtitleStyle()
    d.show_style(SubtitleStyle())
    assert d.height_slider.value() == 80  # the last custom value stays for this session
    d.show_style(SubtitleStyle(position_percent=15))  # stored value from the core
    assert d.position.currentIndex() == 1 and d.height_slider.value() == 15
    assert d.height_label.text() == "15 %"


def test_height_drag_sends_only_on_release(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    d.show_style(SubtitleStyle(position_percent=80))
    d.height_slider.setSliderDown(True)
    d.height_slider.setSliderPosition(31)  # emits sliderMoved, not valueChanged (no tracking)
    assert d.preview.style_value.position_percent == 30 and d.height_label.text() == "30 %"
    qtbot.wait(POSITION_DEBOUNCE_MS + 200)
    assert got == []
    d.height_slider.setSliderDown(False)  # release
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got) == [SubtitleStyle(position_percent=30)]


def test_height_keys_are_debounced_700(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    d.show_style(SubtitleStyle(position_percent=50))
    d.show()
    d.height_slider.setFocus()
    for _ in range(3):
        QTest.keyClick(d.height_slider, Qt.Key.Key_Right)
        qtbot.wait(100)
    qtbot.wait(STYLE_DEBOUNCE_MS + 100)
    assert got == []  # 300 ms is not enough for a position change
    qtbot.waitUntil(lambda: len(got) == 1, timeout=POSITION_DEBOUNCE_MS + 500)
    assert styles(got) == [SubtitleStyle(position_percent=65)]
    QTest.keyClick(d.height_slider, Qt.Key.Key_End)
    qtbot.waitUntil(lambda: len(got) == 2, timeout=2000)
    assert styles(got)[-1].position_percent == 90


def test_echo_does_not_overwrite_a_pending_change(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    d.position.setCurrentIndex(1)
    d.font_combo.setCurrentIndex(2)
    d.show_style(SubtitleStyle(font_family=FontFamily.CASUAL))  # an echo while pending
    assert d.font_combo.currentIndex() == 2 and d.position.currentIndex() == 1
    with qtbot.waitSignal(d.commandRequested, timeout=2000):
        pass
    assert styles(got) == [
        SubtitleStyle(font_family=FontFamily.MONOSPACED_SANS_SERIF, position_percent=80)
    ]


def test_closing_sends_the_pending_change(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    d.show()
    d.font_combo.setCurrentIndex(1)
    QTest.keyClick(d, Qt.Key.Key_Escape)
    assert not d.isVisible()
    assert styles(got) == [SubtitleStyle(font_family=FontFamily.SANS_SERIF)]
    qtbot.wait(STYLE_DEBOUNCE_MS + 200)
    assert len(got) == 1  # not sent twice


@pytest.mark.parametrize(
    ("tracks", "has_device", "switch", "caption"),
    [
        (TEXT_ON, True, SwitchKind.POSITION, "Moving subtitles..."),
        (TEXT_ON, True, SwitchKind.AUDIO, "Wait until the video has loaded."),
        (TEXT_ON, True, SwitchKind.DELAY, "Wait until the video has loaded."),
        (
            TEXT_ON,
            False,
            None,
            "Saved for all files. You see it on the TV the next time subtitles play.",
        ),
        (TRACKS, True, None, "Applies the next time subtitles play."),
        (
            BURNED,
            True,
            None,
            "This track is burned into the video and keeps its own place."
            " Other tracks use this setting.",
        ),
        (TEXT_ON, True, None, "Changing the position reloads the video at the same point."),
    ],
)
def test_position_caption_states(
    dialog: Any, tracks: TrackState, has_device: bool, switch: SwitchKind | None, caption: str
) -> None:
    d, _, _ = dialog
    d.show_style(SubtitleStyle(position_percent=40))
    d.show_tracks(tracks)
    d.show_activity(has_device, switch)
    assert d.position_caption.text() == caption
    busy = switch is not None
    assert d.position.isEnabled() is not busy and d.height_slider.isEnabled() is not busy
    assert d.delay.isEnabled() is (tracks.subtitle_id is not None and not busy)
    assert d.font_combo.isEnabled() and d.bg_opacity.isEnabled() and d.size_slider.isEnabled()
    if busy:
        assert d.height_slider.toolTip() == "Wait until the video has loaded."
    assert d.style_caption.text() == (
        "Applies to all files and to the subtitles playing now."
        " Burned-in subtitles keep their own look."
        if has_device
        else "Applies to all files. Burned-in subtitles keep their own look."
    )


def test_tab_order_and_mnemonics(qtbot: Any, dialog: Any) -> None:
    d, _, _ = dialog
    d.show_style(SubtitleStyle(background_color="#00000080", position_percent=40))
    d.show_tracks(TEXT_ON)
    d.show()
    want: list[QWidget] = [
        *(b for b, _ in d.delay_buttons[:2]),
        d.delay,
        *(b for b, _ in d.delay_buttons[2:]),
        d.reset_button,
        d.size_slider,
        d.font_combo,
        d.font_style,
        d.text_white,
        d.text_yellow,
        d.text_custom,
        d.edge,
        d.edge_black,
        d.edge_custom,
        d.bg_swatch,
        d.bg_opacity,
        d.position,
        d.height_slider,
    ]
    for first, second in itertools.pairwise(want):
        nxt = first.nextInFocusChain()
        while nxt.focusPolicy() == Qt.FocusPolicy.NoFocus or nxt.focusProxy() is not None:
            nxt = nxt.nextInFocusChain()
        assert nxt is second or second.isAncestorOf(nxt) or nxt.focusProxy() is second
    buddies = {
        label.text(): label.buddy() for label in d.findChildren(QLabel) if label.buddy() is not None
    }
    assert buddies == {
        "&Size": d.size_slider,
        "&Font": d.font_combo,
        "Te&xt colour": d.text_white,
        "&Edge": d.edge,
        "Edge co&lour": d.edge_black,
        "&Background": d.bg_swatch,
        "&Position": d.position,
        "&Height": d.height_slider,
    }
    assert d.preview.focusPolicy() == Qt.FocusPolicy.NoFocus


def fully_visible(w: QWidget, viewport: QWidget) -> bool:
    """Horizontally inside the viewport (vertical scrolling is allowed, horizontal is not)."""
    left = w.mapTo(viewport, QPoint(0, 0)).x()
    return w.isVisible() and left >= 0 and left + w.width() <= viewport.width()


@pytest.mark.parametrize("theme", [None, Theme.LIGHT, Theme.DARK])
def test_narrow_dialog_never_cuts_a_control(qtbot: Any, dialog: Any, theme: Theme | None) -> None:
    """D1 (M6.16 review): the floor is the content's minimum + the scroll bar, not 380."""
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    if theme is not None:
        apply_theme(app, theme)
    try:
        d, _, _ = dialog
        d.show()
        d.resize(380, 600)
        qtbot.wait(10)
        bar = d.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
        assert d.width() >= d._content.minimumSizeHint().width()
        assert d.minimumWidth() == d._content.minimumSizeHint().width() + bar
        viewport = d.scroll_area.viewport()
        for w in (d.reset_button, d.font_style, d.bg_label, d.height_label, d.height_bottom):
            assert fully_visible(w, viewport), w
        assert d.height_top.isVisible() and d.height_bottom.isVisible()
        # a theme switch while open re-measures the floor
        apply_theme(app, Theme.DARK if theme is Theme.LIGHT else Theme.LIGHT)
        qtbot.wait(10)
        assert d.minimumWidth() == d._content.minimumSizeHint().width() + bar
        d.resize(380, 600)
        qtbot.wait(10)
        assert fully_visible(d.reset_button, viewport)
    finally:
        app.setStyleSheet("")


# ---- switch kind and status line ----------------------------------------------------------------


def with_style(s: Snapshot, position: int | None) -> Snapshot:
    return dataclasses.replace(
        s, settings=Settings(subtitle_style=SubtitleStyle(position_percent=position))
    )


@pytest.mark.parametrize(
    ("s", "new", "expected"),
    [
        (derived_snap(with_plan=plan(), subtitle_id="s:2"), 30, SwitchKind.POSITION),
        (
            with_style(derived_snap(with_plan=plan(), subtitle_id="s:2"), 30),
            None,
            SwitchKind.POSITION,
        ),
        (with_style(derived_snap(with_plan=plan(), subtitle_id="s:2"), 30), 30, None),  # unchanged
        (derived_snap(with_plan=plan(), subtitle_id="s:3"), 30, None),  # burned in
        (derived_snap(with_plan=plan()), 30, None),  # subtitles off
        (derived_snap(subtitle_id="s:2"), 30, None),  # nothing loaded
    ],
)
def test_switch_kind_position(s: Snapshot, new: int | None, expected: SwitchKind | None) -> None:
    command = UpdateSettings(subtitle_style=SubtitleStyle(position_percent=new))
    assert derived.switch_kind(command, s) == expected
    assert derived.switch_kind(UpdateSettings(resume_on_play=False), s) is None


def test_status_line_moving_subtitles() -> None:
    s = derived_snap(PlayerState.LOADING, with_plan=plan(), subtitle_id="s:2")
    m = derived.after_command(
        UiMemory(), UpdateSettings(subtitle_style=SubtitleStyle(position_percent=30)), s, 1.0
    )
    m = derived.after_event(m, s, s)
    assert status_line(s, m, 2.0) == "Moving subtitles..."


# ---- tester additions (M6.16.4) --------------------------------------------------------------


def test_window_close_sends_the_pending_position(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    d.show()
    d.show_tracks(TEXT_ON)
    d.position.setCurrentIndex(1)  # 700 ms pending
    d.close()  # the window button
    assert styles(got) == [SubtitleStyle(position_percent=80)]
    qtbot.wait(POSITION_DEBOUNCE_MS + 200)
    assert len(got) == 1


def test_height_page_and_home_keys(qtbot: Any, dialog: Any) -> None:
    d, got, _ = dialog
    d.show_style(SubtitleStyle(position_percent=50))
    d.show()
    d.height_slider.setFocus()
    QTest.keyClick(d.height_slider, Qt.Key.Key_PageUp)
    qtbot.waitUntil(lambda: len(got) == 1, timeout=POSITION_DEBOUNCE_MS + 500)
    assert styles(got)[-1].position_percent == 60
    QTest.keyClick(d.height_slider, Qt.Key.Key_Home)
    qtbot.waitUntil(lambda: len(got) == 2, timeout=POSITION_DEBOUNCE_MS + 500)
    assert styles(got)[-1].position_percent == 0


def _bright_rows(preview: StylePreview) -> list[int]:
    image = preview.grab().toImage()
    return [
        y
        for y in range(preview.height())
        if any(image.pixelColor(x, y).lightness() > 230 for x in range(0, preview.width(), 2))
    ]


@pytest.mark.parametrize("position", [0, 90, None])
def test_big_text_wraps_and_stays_inside(qtbot: Any, position: int | None) -> None:
    preview = StylePreview()
    qtbot.addWidget(preview)
    preview.set_style_value(SubtitleStyle(font_scale=3.0, position_percent=position))
    rows = _bright_rows(preview)
    assert rows and rows[0] >= 3 and rows[-1] <= preview.height() - 4
    assert rows[-1] - rows[0] > 60  # two lines of 42 px text, not one elided line
    small = StylePreview()
    qtbot.addWidget(small)
    small.set_style_value(SubtitleStyle(font_scale=0.5, position_percent=position))
    tiny = _bright_rows(small)
    assert tiny and tiny[-1] - tiny[0] < 12  # 7 px text: tiny stays tiny


def test_size_hint_never_exceeds_the_screen(qtbot: Any, dialog: Any) -> None:
    d, _, _ = dialog
    screen = d.screen()
    assert screen is not None
    assert d.sizeHint().height() <= max(
        screen.availableGeometry().height() - 64, d._content.sizeHint().height()
    )
    assert d.sizeHint().height() <= screen.availableGeometry().height()
    assert d.scroll_area.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    d.show()
    # no horizontal scroll, so the width floor must hold the whole content (D1, 5.8.1)
    bar = d.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
    assert d.minimumWidth() == d._content.minimumSizeHint().width() + bar


# ----------------------------------------------------------------------
# M6.16 D1 re-check (tester): width floor under font growth, locale change, repeated show/hide.


def make(qtbot: Any) -> SubtitleDialog:
    d = SubtitleDialog(pick_colour=lambda _c, _p: None, pick_background=lambda _c, _p: None)
    qtbot.addWidget(d)
    return d


def floor(d: SubtitleDialog) -> int:
    return d._content.minimumSizeHint().width() + d.style().pixelMetric(
        QStyle.PixelMetric.PM_ScrollBarExtent
    )


def reset_inside(d: SubtitleDialog) -> bool:
    vp = d.scroll_area.viewport()
    return d.reset_button.mapTo(vp, QPoint(0, 0)).x() + d.reset_button.width() <= vp.width()


def test_repeated_show_hide_keeps_floor(qtbot: Any) -> None:
    d = make(qtbot)
    for _ in range(5):
        d.show()
        d.resize(300, 400)
        qtbot.wait(5)
        assert d.minimumWidth() == floor(d) and d.width() >= floor(d)
        assert reset_inside(d)
        d.hide()


def _grow_font(app: QApplication) -> Any:
    app.setStyleSheet("")  # a leftover app style sheet from another test would pin the font
    old = app.font()
    big = app.font()
    big.setPointSizeF(old.pointSizeF() * 1.6)
    app.setFont(big)
    return old


def test_larger_app_font_before_show_raises_the_floor(qtbot: Any) -> None:
    """HiDPI-like startup font: measured at show time, so nothing is cut."""
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    app.setStyleSheet("")
    base = make(qtbot)
    base.show()
    qtbot.wait(5)
    small = base.minimumWidth()
    base.hide()
    old = _grow_font(app)
    try:
        d = make(qtbot)
        d.show()
        d.resize(300, 400)
        qtbot.wait(20)
        assert d.minimumWidth() > small and d.minimumWidth() == floor(d)
        assert reset_inside(d)
    finally:
        app.setFont(old)


def test_font_change_while_open_remeasures(qtbot: Any) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    app.setStyleSheet("")
    d = make(qtbot)
    d.show()
    qtbot.wait(5)
    old = _grow_font(app)
    try:
        qtbot.wait(20)
        d.resize(300, 400)
        qtbot.wait(20)
        assert d.minimumWidth() == floor(d)
    finally:
        app.setFont(old)


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_locale_change_while_open_remeasures(qtbot: Any, theme: Theme) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    apply_theme(app, theme)
    try:
        d = make(qtbot)
        d.show()
        qtbot.wait(5)
        QApplication.sendEvent(d, QEvent(QEvent.Type.LocaleChange))
        qtbot.wait(20)
        assert d.minimumWidth() == floor(d)
        d.resize(300, 300)
        qtbot.wait(5)
        assert reset_inside(d)
    finally:
        app.setStyleSheet("")
        QLocale.setDefault(QLocale())


def test_short_screen_height_is_scrolled_not_cut(qtbot: Any) -> None:
    d = make(qtbot)
    d.show()
    d.resize(600, 200)
    qtbot.wait(5)
    assert d.width() >= floor(d)
    assert reset_inside(d)


def test_taller_dialog_keeps_the_section_gaps(qtbot: Any) -> None:
    """M6.18.2 (P1): extra height goes to a trailing stretch, not between the sections."""
    d = make(qtbot)
    d.show()
    qtbot.wait(5)
    tops = [w.y() for w in (d.delay_caption, d.preview, d.reset_button, d.position_caption)]
    d.resize(d.width(), d.height() + 400)
    qtbot.wait(20)
    assert [w.y() for w in (d.delay_caption, d.preview, d.reset_button, d.position_caption)] == tops


# ----------------------------------------------------------------------
# M6.19.2: the Subtitles pop-ups open at their full content height on the first show.
#
# The app applies its theme before the window exists (as ``app.py`` does), so the first show is the
# one the user sees. Qt sizes a new window to at most 2/3 of the screen (``adjustSize``), which cut
# the Delay and style dialog short on its first show.

SCREEN_MARGIN = 64  # SubtitleDialog.sizeHint leaves this much of the screen free


def open_dialog(qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow) -> Any:
    push(qtbot, core, bridge, with_tracks(TRACKS))
    window.open_subtitle_dialog()
    dialog = window.subtitle_dialog
    assert dialog is not None
    qtbot.waitExposed(dialog)
    return dialog


def test_delay_and_style_dialog_first_show_has_the_content_height(
    qtbot: Any, themed: QApplication, core: Core, bridge: CoreBridge, make_window: Any
) -> None:
    window = make_window()
    dialog = open_dialog(qtbot, core, bridge, window)
    content = dialog._content.sizeHint().height()
    available = dialog.screen().availableGeometry()
    assert content < available.height() - SCREEN_MARGIN  # the case this test is about
    assert content > available.height() * 2 // 3  # Qt's adjustSize cap would cut it
    assert dialog.height() >= content
    assert dialog.scroll_area.verticalScrollBar().maximum() == 0  # nothing hidden
    assert available.contains(dialog.frameGeometry().topLeft())
    first = dialog.height()
    dialog.hide()
    window.open_subtitle_dialog()
    qtbot.waitExposed(dialog)
    assert dialog.height() == first  # a later show keeps the size (the user's, if resized)


def test_delay_and_style_dialog_first_show_stops_at_the_screen(
    qtbot: Any, themed: QApplication
) -> None:
    dialog = SubtitleDialog()
    qtbot.addWidget(dialog)
    available = dialog.screen().availableGeometry()
    dialog._content.layout().addSpacing(available.height())  # content taller than the screen
    dialog.show()
    qtbot.waitExposed(dialog)
    assert dialog.height() == available.height() - SCREEN_MARGIN
    assert dialog.scroll_area.verticalScrollBar().maximum() > 0  # the rest scrolls


def test_subtitles_menu_first_show_has_every_row(
    qtbot: Any, themed: QApplication, core: Core, bridge: CoreBridge, make_window: Any
) -> None:
    window = make_window()
    push(qtbot, core, bridge, with_tracks(TRACKS))
    menu = window.track_menus.subtitles
    qtbot.keyClick(window, Qt.Key.Key_S)
    qtbot.waitUntil(menu.isVisible)
    last = menu.actions()[-1]
    assert menu.height() == menu.sizeHint().height()
    assert menu.rect().contains(menu.actionGeometry(last))
    menu.hide()


# ----------------------------------------------------------------------
# Tester additions for M6.19.2: a user resize survives a second show; a font change keeps it.


def test_user_resize_is_kept_on_second_show_and_after_a_font_change(
    qtbot: Any, themed: QApplication
) -> None:
    dialog = SubtitleDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert dialog.height() >= dialog._content.sizeHint().height()
    dialog.resize(dialog.width(), 300)  # the user shrinks it
    dialog.hide()
    dialog.show()
    qtbot.waitExposed(dialog)
    assert dialog.height() == 300
    font = QFont(dialog.font())
    font.setPointSize(font.pointSize() + 4)
    dialog.setFont(font)
    qtbot.wait(50)
    assert dialog.height() == 300 and dialog.width() >= dialog._content.sizeHint().width()
