"""M6.2: derived UI states of desktop spec 5.0 (``ui/derived.py``, pure, no Qt)."""

import dataclasses

import pytest

from chromecastplaylist.core.commands import (
    Next,
    Pause,
    Play,
    Reload,
    Seek,
    SelectAudio,
    SelectSubtitle,
    SetSubtitleDelay,
    Stop,
)
from chromecastplaylist.core.events import (
    DeviceSummary,
    ErrorOccurred,
    PlayerState,
    PositionChanged,
    Progress,
    QueueChanged,
    Snapshot,
    StateChanged,
)
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.ui import derived
from chromecastplaylist.ui.derived import DeviceStatus, SwitchKind, UiMemory
from helpers.ui import DERIVED_DEV as DEV
from helpers.ui import derived_plan as plan
from helpers.ui import derived_snap as snap


@pytest.mark.parametrize(
    ("s", "expected"),
    [
        (snap(selected=None), DeviceStatus.NONE),
        (snap(selected=None, state=PlayerState.CONNECTING), DeviceStatus.NONE),
        (snap(PlayerState.CONNECTING), DeviceStatus.CONNECTING),
        (snap(PlayerState.CONNECTING, with_plan=plan()), DeviceStatus.RECONNECTING),
        (snap(PlayerState.DISCONNECTED), DeviceStatus.UNREACHABLE),
        (snap(PlayerState.DISCONNECTED, with_plan=plan()), DeviceStatus.UNREACHABLE),
        (snap(PlayerState.IDLE), DeviceStatus.CONNECTED),
        (snap(PlayerState.PLAYING, with_plan=plan()), DeviceStatus.CONNECTED),
        (snap(PlayerState.FINISHED), DeviceStatus.CONNECTED),
    ],
)
def test_device_status(s: Snapshot, expected: DeviceStatus) -> None:
    assert derived.device_status(s) is expected


@pytest.mark.parametrize(
    ("available", "now", "since", "expected"),
    [
        ((), 100.0, 0.0, True),  # nothing found: always searching
        ((DEV,), 5.0, 0.0, True),  # found, but within 10 s of start
        ((DEV,), 9.999, 0.0, True),
        ((DEV,), 10.0, 0.0, False),
        ((DEV,), 25.0, 20.0, True),  # popup opened at 20
    ],
)
def test_discovering(
    available: tuple[DeviceSummary, ...], now: float, since: float, expected: bool
) -> None:
    assert derived.discovering(snap(selected=None, available=available), now, since) is expected


@pytest.mark.parametrize("state", [PlayerState.IDLE, PlayerState.CONNECTING, PlayerState.PLAYING])
@pytest.mark.parametrize("available", [(), (DEV,)])
def test_not_discovering_while_a_device_is_selected(
    state: PlayerState, available: tuple[DeviceSummary, ...]
) -> None:
    """M11.26.1: connected, even when discovery dropped the device, and within the window."""
    assert derived.discovering(snap(state, available=available), 5.0, 0.0) is False


def test_nothing_loaded_and_mode() -> None:
    assert derived.nothing_loaded(snap()) and derived.mode(snap()) is None
    loaded = snap(with_plan=plan(PlayMode.VIDEO_TRANSCODE))
    assert not derived.nothing_loaded(loaded)
    assert derived.mode(loaded) is PlayMode.VIDEO_TRANSCODE


@pytest.mark.parametrize(
    ("command", "s", "expected"),
    [
        (SelectAudio("a:1"), snap(), SwitchKind.AUDIO),
        (SelectSubtitle("s:3"), snap(), SwitchKind.SUBTITLES),  # to a bitmap track
        (SelectSubtitle(None), snap(subtitle_id="s:3"), SwitchKind.SUBTITLES),  # from one
        (SelectSubtitle("s:2"), snap(subtitle_id="s:3"), SwitchKind.SUBTITLES),
        (SelectSubtitle("s:2"), snap(), None),  # text to text: no reload
        (SelectSubtitle(None), snap(subtitle_id="s:2"), None),
        (Seek(10.0), snap(with_plan=plan(PlayMode.REMUX)), SwitchKind.SEEK),
        (Seek(10.0), snap(with_plan=plan(PlayMode.VIDEO_TRANSCODE)), SwitchKind.SEEK),
        (Seek(10.0), snap(with_plan=plan(PlayMode.DIRECT)), None),
        (Seek(10.0), snap(), None),  # nothing loaded
        (SetSubtitleDelay(100), snap(subtitle_id="s:2"), SwitchKind.DELAY),
        (SetSubtitleDelay(100), snap(), None),  # subtitles off
        (Reload(), snap(), SwitchKind.RELOAD),
        (Play(), snap(), None),
        (Pause(), snap(), None),
        (Next(), snap(), None),
        (Stop(), snap(), None),
    ],
)
def test_switch_kind(command: object, s: Snapshot, expected: SwitchKind | None) -> None:
    assert derived.switch_kind(command, s) == expected  # type: ignore[arg-type]


def _run(m: UiMemory, s: Snapshot, *events: object) -> tuple[UiMemory, Snapshot]:
    for event in events:
        s = s.apply(event)  # type: ignore[arg-type]
        m = derived.after_event(m, event, s)  # type: ignore[arg-type]
    return m, s


def test_switch_starts_on_loading_and_ends_on_playing() -> None:
    s = snap(with_plan=plan())
    m = derived.after_command(UiMemory(), SelectAudio("a:2"), s, now=100.0)
    assert derived.switching(m, s, 100.0) is None  # dispatched, but the state did not move yet
    m, s = _run(m, s, StateChanged(PlayerState.LOADING))
    assert derived.switching(m, s, 101.0) is SwitchKind.AUDIO
    m, s = _run(m, s, StateChanged(PlayerState.BUFFERING), PositionChanged(Progress(3.0)))
    assert derived.switching(m, s, 102.0) is SwitchKind.AUDIO
    m, s = _run(m, s, StateChanged(PlayerState.PLAYING))
    assert derived.switching(m, s, 103.0) is None and m.switch is None


def test_switch_survives_the_playing_state_before_the_reload() -> None:
    s = snap(with_plan=plan())
    m = derived.after_command(UiMemory(), Reload(), s, now=0.0)
    m, s = _run(m, s, StateChanged(PlayerState.PLAYING))  # still the old load
    assert m.switch is SwitchKind.RELOAD
    m, s = _run(m, s, StateChanged(PlayerState.LOADING))
    assert derived.switching(m, s, 1.0) is SwitchKind.RELOAD


@pytest.mark.parametrize("end", ["paused", "error", "item", "timeout"])
def test_switch_ends(end: str) -> None:
    s = snap(with_plan=plan())
    m = derived.after_command(UiMemory(), Reload(), s, now=0.0)
    m, s = _run(m, s, StateChanged(PlayerState.LOADING))
    now = 1.0
    if end == "paused":
        m, s = _run(m, s, StateChanged(PlayerState.PAUSED))
    elif end == "error":
        m, s = _run(m, s, ErrorOccurred("transcode_failed"))
    elif end == "item":
        m, s = _run(m, s, QueueChanged(dataclasses.replace(s.queue, current_item_id="i2")))
    else:
        now = derived.SWITCH_TIMEOUT_S
    assert derived.switching(m, s, now) is None


def test_switch_not_shown_for_another_items_loading() -> None:
    s = snap(with_plan=plan())
    m = derived.after_command(UiMemory(), Reload(), s, now=0.0)
    m, s = _run(
        m, s, QueueChanged(dataclasses.replace(s.queue, current_item_id="i2"))
    )  # Next from another front end
    m, s = _run(m, s, StateChanged(PlayerState.LOADING))
    assert derived.switching(m, s, 1.0) is None


def test_non_switch_command_keeps_memory() -> None:
    s = snap(with_plan=plan())
    m = derived.after_command(UiMemory(), Reload(), s, now=0.0)
    assert derived.after_command(m, Pause(), s, now=1.0) == m


@pytest.mark.parametrize(
    ("code", "query"),
    [("cast_taken_over", derived.takeover), ("cast_device_lost", derived.device_lost)],
)
def test_release_states(code: str, query: object) -> None:
    s = snap(PlayerState.PLAYING, with_plan=plan())
    m, s = _run(UiMemory(), s, ErrorOccurred(code, "i1"), StateChanged(PlayerState.IDLE))
    assert query(m)  # type: ignore[operator]
    m, s = _run(m, s, PositionChanged(Progress(5.0)), ErrorOccurred("network_error"))
    assert query(m), "another error does not end it"  # type: ignore[operator]
    for back in (PlayerState.LOADING, PlayerState.PLAYING):
        again, _ = _run(m, s, StateChanged(back))
        assert not query(again)  # type: ignore[operator]
    for other in (PlayerState.BUFFERING, PlayerState.PAUSED, PlayerState.CONNECTING):
        same, _ = _run(m, s, StateChanged(other))
        assert query(same)  # type: ignore[operator]
    assert not query(derived.after_command(m, Stop(), s, 0.0))  # type: ignore[operator]
    assert query(derived.after_command(m, Pause(), s, 0.0))  # type: ignore[operator]


def test_takeover_and_device_lost_replace_each_other() -> None:
    m, _ = _run(UiMemory(), snap(), ErrorOccurred("cast_taken_over"))
    m, _ = _run(m, snap(), ErrorOccurred("cast_device_lost"))
    assert derived.device_lost(m) and not derived.takeover(m)


def test_snapshot_event_counts_as_a_state_move() -> None:
    m, s = _run(UiMemory(), snap(PlayerState.IDLE), ErrorOccurred("cast_taken_over"))
    m, _ = _run(m, s, snap(PlayerState.PLAYING))
    assert not derived.takeover(m)
