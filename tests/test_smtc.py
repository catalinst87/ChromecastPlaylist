"""M9.3.1: Windows media keys (SMTC). Pure view, the service with a fake adapter, and the WinRT
adapter against fake ``winrt`` modules (the real binding is Windows only)."""

import logging
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from datetime import timedelta
from enum import IntEnum
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist import smtc
from chromecastplaylist.core import commands as cmd
from chromecastplaylist.core.events import (
    DeviceState,
    DeviceSummary,
    Event,
    PlanInfo,
    PlayerState,
    PositionChanged,
    Progress,
    QueueEntry,
    QueueState,
    Snapshot,
    StateChanged,
    VolumeState,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.smtc import Button, SmtcView, Status

ITEM = "item-1"
PLAN = PlanInfo(PlayPlan(PlayMode.REMUX, "mp4", 0, 1, video_codec="copy", audio_codec="copy"))


def snap(
    state: PlayerState = PlayerState.PLAYING,
    *,
    position: float = 10.0,
    duration: float | None = 600.0,
    loaded: bool = True,
    device: bool = True,
    entries: bool = True,
) -> Snapshot:
    return Snapshot(
        state=state,
        progress=Progress(position=position, duration=duration),
        devices=DeviceState(
            available=(DeviceSummary("dev-1", "Living room"),), selected="dev-1" if device else None
        ),
        volume=VolumeState(level=0.5),
        queue=QueueState(
            entries=(QueueEntry(ITEM, "Episode 1", duration=duration),) if entries else (),
            current_item_id=ITEM if entries else None,
        ),
        plan=PLAN if loaded else None,
    )


ALL_SNAPSHOTS = [
    snap(state, loaded=loaded, device=device, entries=entries, duration=duration)
    for state in PlayerState
    for loaded in (True, False)
    for device in (True, False)
    for entries in (True, False)
    for duration in (600.0, None)
]


# ---------------------------------------------------------------------------------------------
# Pure view
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (PlayerState.PLAYING, Status.PLAYING),
        (PlayerState.BUFFERING, Status.PLAYING),
        (PlayerState.PAUSED, Status.PAUSED),
        (PlayerState.IDLE, Status.STOPPED),
        (PlayerState.LOADING, Status.STOPPED),
    ],
)
def test_status(state: PlayerState, status: Status) -> None:
    assert smtc.view(snap(state)).status is status


def test_view_of_a_loaded_item() -> None:
    assert smtc.view(snap()) == SmtcView(
        Status.PLAYING, "Episode 1", 600.0, 10.0, can_play=True, can_stop=True, can_seek=True
    )


def test_view_of_nothing_loaded_has_no_title() -> None:
    v = smtc.view(snap(loaded=False))
    assert (v.title, v.duration, v.can_stop, v.can_seek) == (None, None, False, False)
    assert v.can_play


def test_view_clamps_the_position_to_the_duration() -> None:
    assert smtc.view(snap(position=700.0)).position == 600.0


def test_view_without_device_disables_everything() -> None:
    v = smtc.view(snap(device=False))
    assert not (v.can_play or v.can_stop or v.can_seek)


@pytest.mark.skipif(sys.platform != "linux", reason="MPRIS is Linux only")
@pytest.mark.parametrize("s", ALL_SNAPSHOTS)
def test_view_follows_the_mpris_rules(s: Snapshot) -> None:
    from chromecastplaylist import mpris

    v = smtc.view(s)
    assert v.can_play == mpris.can_play(s)
    assert v.can_seek == mpris.can_seek(s)
    assert v.status.capitalize() == mpris.playback_status(s)


@pytest.mark.parametrize(
    ("button", "state", "expected"),
    [
        (Button.PLAY, PlayerState.PAUSED, cmd.Play()),
        (Button.PLAY, PlayerState.IDLE, cmd.Play()),
        (Button.PLAY, PlayerState.PLAYING, None),
        (Button.PAUSE, PlayerState.PLAYING, cmd.Pause()),
        (Button.PAUSE, PlayerState.BUFFERING, cmd.Pause()),
        (Button.PAUSE, PlayerState.PAUSED, None),
        (Button.NEXT, PlayerState.PAUSED, cmd.Next()),
        (Button.PREVIOUS, PlayerState.PLAYING, cmd.Previous()),
        (Button.STOP, PlayerState.PLAYING, cmd.Stop()),
    ],
)
def test_button_commands(button: Button, state: PlayerState, expected: cmd.Command | None) -> None:
    assert smtc.command_for(button, snap(state)) == expected


@pytest.mark.parametrize("button", list(Button))
def test_buttons_do_nothing_without_a_device(button: Button) -> None:
    assert smtc.command_for(button, snap(device=False)) is None


def test_stop_needs_a_loaded_item() -> None:
    assert smtc.command_for(Button.STOP, snap(loaded=False)) is None
    assert smtc.command_for(Button.PLAY, snap(PlayerState.IDLE, loaded=False)) == cmd.Play()


@pytest.mark.parametrize(
    ("position", "expected"),
    [(30.0, cmd.Seek(30.0)), (-5.0, cmd.Seek(0.0)), (9999.0, cmd.Seek(600.0))],
)
def test_seek_is_clamped(position: float, expected: cmd.Command) -> None:
    assert smtc.seek_command(position, snap()) == expected


@pytest.mark.parametrize(
    ("position", "s"),
    [
        (float("nan"), snap()),
        (30.0, snap(PlayerState.LOADING)),
        (30.0, snap(duration=None)),
        (30.0, snap(loaded=False)),
        (30.0, snap(device=False)),
    ],
)
def test_seek_ignored(position: float, s: Snapshot) -> None:
    assert smtc.seek_command(position, s) is None


# ---------------------------------------------------------------------------------------------
# Service with a fake adapter
# ---------------------------------------------------------------------------------------------


class FakeCore:
    def __init__(self, first: Snapshot) -> None:
        self.first = first
        self.commands: list[cmd.Command] = []
        self.callback: Callable[[Event], None] | None = None
        self.unsubscribed = threading.Event()

    def dispatch(self, command: cmd.Command, done: Any = None) -> bool:
        self.commands.append(command)
        return True

    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]:
        self.callback = callback
        callback(self.first)
        return self.unsubscribed.set

    def emit(self, event: Event) -> None:
        assert self.callback is not None
        self.callback(event)


class FakeAdapter:
    def __init__(self, on_button: Callable[[Button], None], on_seek: Callable[[float], None]):
        self.on_button, self.on_seek = on_button, on_seek
        self.views: list[SmtcView] = []
        self.closed = False
        self.fail = 0  # this many updates raise

    def update(self, view: SmtcView) -> None:
        if self.fail:
            self.fail -= 1
            raise OSError("boom")
        self.views.append(view)

    def close(self) -> None:
        self.closed = True


def eventually(check: Callable[[], bool], timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


@pytest.fixture
def running() -> Iterator[tuple[smtc.SmtcService, FakeCore, list[FakeAdapter]]]:
    core = FakeCore(snap(PlayerState.PAUSED))
    made: list[FakeAdapter] = []

    def factory(on_button: Any, on_seek: Any) -> FakeAdapter:
        made.append(FakeAdapter(on_button, on_seek))
        return made[-1]

    svc = smtc.SmtcService(core, factory)
    assert svc.start()
    yield svc, core, made
    svc.stop()


def test_first_snapshot_is_shown(running: Any) -> None:
    _, _, (adapter,) = running
    eventually(lambda: bool(adapter.views))
    assert adapter.views[0].status is Status.PAUSED
    assert adapter.views[0].title == "Episode 1"


def test_events_update_only_when_the_view_changes(running: Any) -> None:
    _, core, (adapter,) = running
    eventually(lambda: len(adapter.views) == 1)
    core.emit(StateChanged(PlayerState.PAUSED))  # same view
    core.emit(StateChanged(PlayerState.PLAYING))
    core.emit(PositionChanged(Progress(42.0, 600.0)))
    eventually(lambda: len(adapter.views) == 3)
    assert adapter.views[1].status is Status.PLAYING
    assert adapter.views[2].position == 42.0


def test_buttons_and_seek_from_another_thread_dispatch(running: Any) -> None:
    _, core, (adapter,) = running
    eventually(lambda: len(adapter.views) == 1)

    def press() -> None:
        adapter.on_button(Button.PLAY)
        adapter.on_button(Button.PAUSE)  # paused: ignored
        adapter.on_button(Button.NEXT)
        adapter.on_seek(30.0)

    t = threading.Thread(target=press)
    t.start()
    t.join()
    eventually(lambda: len(core.commands) == 3)
    assert core.commands == [cmd.Play(), cmd.Next(), cmd.Seek(30.0)]


def test_failed_update_warns_once_and_retries(
    running: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _, core, (adapter,) = running
    eventually(lambda: len(adapter.views) == 1)
    adapter.fail = 2
    with caplog.at_level(logging.DEBUG, logger="chromecastplaylist.smtc"):
        core.emit(PositionChanged(Progress(20.0, 600.0)))
        core.emit(PositionChanged(Progress(21.0, 600.0)))
        core.emit(PositionChanged(Progress(22.0, 600.0)))
        eventually(lambda: len(adapter.views) == 2)
    failed = [r for r in caplog.records if "update failed" in r.message]
    assert [r.levelno for r in failed] == [logging.WARNING, logging.DEBUG]
    assert adapter.views[1].position == 22.0


def test_stop_unsubscribes_closes_and_ends_the_thread(running: Any) -> None:
    svc, core, (adapter,) = running
    svc.stop()
    assert core.unsubscribed.is_set()
    assert adapter.closed
    assert not any(t.name == "smtc" for t in threading.enumerate())
    svc.stop()  # idempotent


@pytest.mark.parametrize("factory", [lambda *_: None, lambda *_: 1 / 0])
def test_unavailable_smtc_means_off_not_a_crash(factory: Any) -> None:
    core = FakeCore(snap())
    svc = smtc.SmtcService(core, factory)
    assert svc.start() is False
    assert core.callback is None
    svc.stop()
    assert not any(t.name == "smtc" for t in threading.enumerate())


def test_missing_winrt_binding_gives_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(sys.modules, "winrt", None)  # import fails even on Windows
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.smtc"):
        assert smtc.winrt_adapter(lambda _b: None, lambda _p: None) is None
    assert "winrt binding is not installed" in caplog.text


# ---------------------------------------------------------------------------------------------
# WinRT adapter against fake modules
# ---------------------------------------------------------------------------------------------


class _Smtc:
    def __init__(self) -> None:
        self.is_enabled = False
        self.handlers: dict[str, Any] = {}
        self.removed: list[str] = []
        self.timeline: Any = None
        self.display_updater = types.SimpleNamespace(
            type=None,
            video_properties=types.SimpleNamespace(title=None),
            updates=0,
            cleared=0,
        )
        d = self.display_updater
        d.update = lambda: setattr(d, "updates", d.updates + 1)
        d.clear_all = lambda: setattr(d, "cleared", d.cleared + 1)

    def add_button_pressed(self, h: Any) -> str:
        self.handlers["button"] = h
        return "t-button"

    def add_playback_position_change_requested(self, h: Any) -> str:
        self.handlers["seek"] = h
        return "t-seek"

    def remove_button_pressed(self, token: str) -> None:
        self.removed.append(token)

    def remove_playback_position_change_requested(self, token: str) -> None:
        self.removed.append(token)

    def update_timeline_properties(self, t: Any) -> None:
        self.timeline = t


@pytest.fixture
def fake_winrt(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    media = types.ModuleType("winrt.windows.media")
    media.SystemMediaTransportControlsButton = IntEnum(  # type: ignore[attr-defined]
        "B", "PLAY PAUSE STOP RECORD FAST_FORWARD REWIND NEXT PREVIOUS", start=0
    )
    media.MediaPlaybackStatus = IntEnum(  # type: ignore[attr-defined]
        "S", "CLOSED CHANGING STOPPED PLAYING PAUSED", start=0
    )
    media.MediaPlaybackType = IntEnum("T", "UNKNOWN MUSIC VIDEO IMAGE", start=0)  # type: ignore[attr-defined]
    media.SystemMediaTransportControlsTimelineProperties = types.SimpleNamespace  # type: ignore[attr-defined]
    playback = types.ModuleType("winrt.windows.media.playback")
    controls = _Smtc()

    class MediaPlayer:
        def __init__(self) -> None:
            self.command_manager = types.SimpleNamespace(is_enabled=True)
            self.system_media_transport_controls = controls
            self.closed = False

        def close(self) -> None:
            self.closed = True

    playback.MediaPlayer = MediaPlayer  # type: ignore[attr-defined]
    for name, mod in [
        ("winrt", types.ModuleType("winrt")),
        ("winrt.windows", types.ModuleType("winrt.windows")),
        ("winrt.windows.media", media),
        ("winrt.windows.media.playback", playback),
    ]:
        monkeypatch.setitem(sys.modules, name, mod)
    return types.SimpleNamespace(media=media, controls=controls)


def test_winrt_adapter_drives_the_controls(fake_winrt: Any) -> None:
    pressed: list[Button] = []
    seeks: list[float] = []
    adapter = smtc.winrt_adapter(pressed.append, seeks.append)
    assert isinstance(adapter, smtc._WinrtSmtc)
    c, media = fake_winrt.controls, fake_winrt.media
    assert c.is_enabled
    assert adapter._player.command_manager.is_enabled is False

    adapter.update(smtc.view(snap()))
    assert (c.is_play_enabled, c.is_pause_enabled, c.is_next_enabled, c.is_previous_enabled) == (
        True,
        True,
        True,
        True,
    )
    assert c.is_stop_enabled
    assert c.playback_status == media.MediaPlaybackStatus.PLAYING
    d = c.display_updater
    assert (d.type, d.video_properties.title, d.updates) == (
        media.MediaPlaybackType.VIDEO,
        "Episode 1",
        1,
    )
    assert c.timeline.end_time == timedelta(seconds=600)
    assert c.timeline.max_seek_time == timedelta(seconds=600)
    assert c.timeline.position == timedelta(seconds=10)

    adapter.update(smtc.view(snap(PlayerState.LOADING, position=11.0)))
    assert d.updates == 1  # same title and duration: display not redone
    assert c.playback_status == media.MediaPlaybackStatus.STOPPED
    assert c.timeline.max_seek_time == timedelta(0)  # cannot seek while loading

    adapter.update(smtc.view(snap(loaded=False, device=False)))
    assert (d.cleared, d.updates) == (1, 2)
    assert not (c.is_play_enabled or c.is_stop_enabled)

    b = media.SystemMediaTransportControlsButton
    for raw in (b.PLAY, b.PAUSE, b.STOP, b.NEXT, b.PREVIOUS, b.RECORD, b.REWIND):
        c.handlers["button"](c, types.SimpleNamespace(button=raw))
    assert pressed == [Button.PLAY, Button.PAUSE, Button.STOP, Button.NEXT, Button.PREVIOUS]
    c.handlers["seek"](c, types.SimpleNamespace(requested_playback_position=timedelta(seconds=75)))
    assert seeks == [75.0]

    adapter.close()
    assert c.removed == ["t-button", "t-seek"]
    assert c.is_enabled is False
    assert adapter._player.closed


# ---------------------------------------------------------------------------------------------
# Desktop app wiring
# ---------------------------------------------------------------------------------------------


@pytest.mark.gui
def test_desktop_app_runs_smtc_on_windows(
    qapp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from chromecastplaylist import app as app_mod
    from helpers.ui import make_service

    made: list[FakeAdapter] = []

    def factory(on_button: Any, on_seek: Any) -> FakeAdapter:
        made.append(FakeAdapter(on_button, on_seek))
        return made[-1]

    monkeypatch.setattr(app_mod, "sys", types.SimpleNamespace(platform="win32", argv=sys.argv))
    monkeypatch.setattr(smtc, "SmtcService", partial(smtc.SmtcService, factory=factory))
    desktop = app_mod.DesktopApp(
        qapp, make_service(tmp_path), check=lambda _p: None, media_keys=True
    )
    desktop.start()
    try:
        assert desktop.mpris is None
        assert desktop.smtc is not None
        eventually(lambda: bool(made) and bool(made[0].views))
    finally:
        desktop.stop()
    assert desktop.smtc is None
    assert made[0].closed
    assert not any(t.name == "smtc" for t in threading.enumerate())


@pytest.mark.gui
def test_desktop_app_on_windows_without_winrt_still_starts(
    qapp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from chromecastplaylist import app as app_mod
    from helpers.ui import make_service

    monkeypatch.setitem(sys.modules, "winrt", None)
    monkeypatch.setattr(app_mod, "sys", types.SimpleNamespace(platform="win32", argv=sys.argv))
    desktop = app_mod.DesktopApp(
        qapp, make_service(tmp_path), check=lambda _p: None, media_keys=True
    )
    desktop.start()
    try:
        assert desktop.window is not None
        assert desktop.smtc is not None and desktop.smtc.adapter is None
    finally:
        desktop.stop()
    assert not any(t.name == "smtc" for t in threading.enumerate())


# ----------------------------------------------------------------------
# M9.3.1 tester: lifecycle and hostile-input checks for the SMTC service.


def _threads() -> bool:
    return any(t.name == "smtc" for t in threading.enumerate())


def test_stop_before_start_and_twice_are_harmless() -> None:
    svc = smtc.SmtcService(FakeCore(snap()), lambda *_: None)
    svc.stop()
    assert svc.start() is False
    svc.stop()
    svc.stop()
    assert not _threads()


def test_close_raising_is_logged_and_thread_ends(caplog: pytest.LogCaptureFixture) -> None:
    class Bad(FakeAdapter):
        def close(self) -> None:
            raise RuntimeError("close boom")

    core = FakeCore(snap())
    svc = smtc.SmtcService(core, lambda b, s: Bad(b, s))
    assert svc.start()
    with caplog.at_level(logging.ERROR):
        svc.stop()
    assert core.unsubscribed.is_set()
    assert not _threads()
    assert "stopped" in caplog.text


@pytest.mark.parametrize("pos", [float("inf"), float("-inf"), 1e300, -1e300])
def test_seek_extremes_clamp(pos: float) -> None:
    c = smtc.seek_command(pos, snap())
    assert isinstance(c, cmd.Seek) and 0.0 <= c.position <= 600.0


def test_concurrent_pauses_each_send_one_command_and_none_when_stopped() -> None:
    core = FakeCore(snap(PlayerState.PLAYING))
    made: list[FakeAdapter] = []

    def factory(b: Any, s: Any) -> FakeAdapter:
        made.append(FakeAdapter(b, s))
        return made[0]

    svc = smtc.SmtcService(core, factory)
    assert svc.start()
    try:
        ts = [
            threading.Thread(target=made[0].on_button, args=(smtc.Button.PAUSE,)) for _ in range(40)
        ]
        [t.start() for t in ts]
        [t.join() for t in ts]
        eventually(lambda: len(core.commands) == 40)
        assert set(core.commands) == {cmd.Pause()}
    finally:
        svc.stop()
    before = len(core.commands)
    made[0].on_button(smtc.Button.PAUSE)  # after stop: loop closed, must not raise
    assert len(core.commands) == before


def test_import_without_winrt_does_not_raise() -> None:
    code = (
        "import sys; sys.modules['winrt']=None; "
        "import chromecastplaylist.smtc as s; "
        "assert s.winrt_adapter(lambda b: None, lambda p: None) is None"
    )
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
