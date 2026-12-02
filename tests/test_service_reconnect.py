# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M4.4: status tracking (interpolated position, buffered range), takeover and reconnect.

Scripted faults with ``FakeCastAdapter`` (M4.4.4): socket loss mid-play (pychromecast's own
reconnect and ours), takeover, device vanishes, the session ending during an outage. The rule
under test throughout: after a reconnect the core follows the device's status and never sends a
LOAD by itself.

M9.5.2 merged into this file: ``test_service_m44_breakit.py``, ``test_service_m48.py``,
``test_service_m48_breakit.py``, ``test_service_m48_session_ids.py``, ``test_service_m615.py``,
``test_service_m615_tester.py``, ``test_service_m615_fix_tester.py``,
``test_service_m6155_tester.py``, ``test_service_m68.py``, ``test_service_m683.py``,
``test_service_m83.py``, ``test_service_profile.py``.
"""

import asyncio
import concurrent.futures
import dataclasses
import itertools
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from chromecastplaylist.core import device_manager, devices, store, tempspace
from chromecastplaylist.core import service as service_mod
from chromecastplaylist.core import service as service_module
from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    CastState,
    ConnectionEvent,
    ConnectionState,
    DeviceInfo,
    DiscoveryKind,
    IdleReason,
    LoadRequest,
    MediaStatus,
)
from chromecastplaylist.core.commands import (
    AddManualDevice,
    LoadFiles,
    Next,
    Pause,
    Play,
    PlayItem,
    Reload,
    RemoveManualDevice,
    Seek,
    SelectAudio,
    SelectDevice,
    SetProfileOverride,
    Stop,
    UpdateSettings,
)
from chromecastplaylist.core.device_manager import MAX_MANUAL_HOSTS
from chromecastplaylist.core.device_profile import CLIPS, ProbeClip, load_profiles, to_json
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.errors import (
    USER_TEXT,
    CastConnectError,
    ConfigError,
    DeviceNotFoundError,
    NotConnectedError,
    ProfileProbeError,
)
from chromecastplaylist.core.events import (
    DevicesChanged,
    ErrorOccurred,
    ManualDevice,
    PlayerState,
    PositionChanged,
    SettingsChanged,
)
from chromecastplaylist.core.service import ReconnectPolicy
from chromecastplaylist.core.settings import (
    OnQuit,
    Settings,
    StoredSettings,
    load_settings,
    save_settings,
)
from chromecastplaylist.ui.notices import Target, error_actions
from fake_cast import FOREIGN_APP_ID, FakeCastAdapter
from helpers.cast_adapter import DEVICE as ADAPTER_DEVICE
from helpers.cast_adapter import URL, StandInCast, make_rig
from helpers.device_profile import export
from helpers.service import (
    FAST,
    FILM,
    HOST,
    NAME,
    SLOW,
    Core,
    Gen1Relaunch,
    PCore,
    Relaunch,
    Rig,
    TimedAdapter,
    _start,
    _start_with,
    _status,
    _taken_over,
    _timing,
    boot,
    cores,
    db,
    device,
    ffmpeg_children,
    linux_only,
    media,
    needs_ffmpeg,
    rig,  # noqa: F401
    seen,
    start,
    stored_last,
    wait,
)


@pytest.fixture
def fast(tmp_path: Path) -> Iterator[Core]:
    harness = _start(tmp_path, tick_interval=0.05, reconnect=FAST)
    yield harness
    harness.service.shutdown()


@pytest.fixture
def slow(tmp_path: Path) -> Iterator[Core]:
    harness = _start(tmp_path, tick_interval=0.05, reconnect=SLOW)
    yield harness
    harness.service.shutdown()


def _url(core: Core) -> str | None:
    output = core.service._output
    return None if output is None else output.current_url


def test_reconnect_policy_doubles_up_to_the_maximum() -> None:
    policy = ReconnectPolicy(first=1.0, maximum=30.0)
    assert [policy.delay(n) for n in range(7)] == [1, 2, 4, 8, 16, 30, 30]
    assert policy.delay(10_000) == 30.0  # no overflow


def test_position_moves_between_statuses_while_playing_only(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))  # direct: no buffered range
    _status(fast, 2.0)
    t0 = time.monotonic()
    wait(lambda: fast.snap.progress.position > 2.3)
    assert fast.snap.progress.position <= 2.0 + (time.monotonic() - t0) + 0.2
    assert fast.snap.progress.buffered_end is None
    statuses = len(fast.calls("request_status"))
    assert statuses == 0  # interpolated, not polled

    _status(fast, 3.0, CastState.PAUSED)
    wait(lambda: fast.snap.state is PlayerState.PAUSED)
    time.sleep(0.3)
    assert fast.snap.progress.position == pytest.approx(3.0)


def test_interpolated_position_stops_at_the_duration(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    duration = fast.snap.progress.duration
    assert duration is not None
    _status(fast, duration - 0.1)
    time.sleep(0.5)
    assert fast.snap.progress.position == pytest.approx(duration)


def test_growing_output_reports_its_written_range(fast: Core) -> None:
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))  # remux: a growing output from 0
    duration = fast.snap.progress.duration
    assert duration is not None
    wait(lambda: (fast.snap.progress.buffered_end or 0.0) > 0.0)
    progress = fast.snap.progress
    assert progress.buffered_start == 0.0
    assert progress.buffered_end is not None and progress.buffered_end <= duration
    # the fixture remuxes in well under a second: the whole file is written
    wait(lambda: fast.snap.progress.buffered_end == pytest.approx(duration))


def test_restart_seek_moves_the_buffered_start(fast: Core) -> None:
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))
    fast.send(Seek(6.0))
    wait(lambda: len(fast.adapter.loads) == 2 and fast.snap.state is PlayerState.PLAYING)
    wait(lambda: (fast.snap.progress.buffered_start or 0.0) > 3.0)
    start = fast.snap.progress.buffered_start
    assert start is not None and start <= 6.0


def test_buffered_range_is_cleared_when_the_output_goes(fast: Core) -> None:
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))
    wait(lambda: fast.snap.progress.buffered_end is not None)
    fast.send(Stop())
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    wait(lambda: fast.snap.progress.buffered_end is None)


def test_takeover_releases_control_keeps_the_position_and_reports(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    _status(fast, 5.0)
    loads = len(fast.adapter.loads)
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in fast.errors())
    wait(lambda: fast.service._output is None)
    assert fast.snap.state is PlayerState.IDLE
    assert fast.snap.progress.position == pytest.approx(5.0, abs=0.5)
    assert fast.calls("stop") == []  # never STOP the other app's session
    assert fast.snap.plan is not None  # the item stays current
    assert len(fast.adapter.loads) == loads
    # the other app's statuses change nothing, and nothing ticks
    _status(fast, 50.0, CastState.PLAYING)
    time.sleep(0.2)
    assert fast.snap.state is PlayerState.IDLE
    assert fast.snap.progress.position == pytest.approx(5.0, abs=0.5)
    assert fast.errors().count("cast_taken_over") == 1

    fast.send(Play())  # take it back where we were
    wait(lambda: len(fast.adapter.loads) == loads + 1 and fast.snap.state is PlayerState.PLAYING)
    assert fast.adapter.loads[-1].start_position == pytest.approx(5.0, abs=0.5)


def test_takeover_of_a_paused_item_and_resume_after_stop_restarts(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.send(Pause())
    wait(lambda: fast.snap.state is PlayerState.PAUSED)
    _status(fast, 7.0, CastState.PAUSED)
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in fast.errors())
    assert fast.snap.progress.position == pytest.approx(7.0)
    fast.send(Stop())  # the user stops: the kept position is dropped
    wait(lambda: fast.service._resume_at is None)
    loads = len(fast.adapter.loads)
    fast.send(Play())
    wait(lambda: len(fast.adapter.loads) == loads + 1)
    # M5.8 (user decision 2026-11-19): Stop records the position in the playlist's memory and
    # Play resumes the remembered item there (was 0.0 before M5.8). M5.3: 7 s of a 10 s file is
    # inside the 2 min "watched" tail, so the resume rule restarts it at 0.
    assert fast.adapter.loads[-1].start_position == pytest.approx(0.0)


@linux_only
def test_takeover_stops_the_ffmpeg_job(fast: Core) -> None:
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: fast.service._output is None)
    wait(lambda: ffmpeg_children() == [])
    assert fast.snap.progress.buffered_end is None


def test_receiver_app_change_without_a_load_is_not_a_takeover(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.send(Stop())
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    fast.on_loop(fast.adapter.simulate_takeover)
    time.sleep(0.2)
    assert "cast_taken_over" not in fast.errors()


def test_socket_loss_then_pychromecast_reconnects_resyncs_without_reload(slow: Core) -> None:
    slow.connect()
    slow.play(media("audio_two_lang.mkv"))
    url, pid, loads = _url(slow), slow.job_pid(), len(slow.adapter.loads)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    wait(lambda: slow.snap.state is PlayerState.CONNECTING)
    slow.on_loop(lambda: slow.adapter.emit(ConnectionEvent(ConnectionState.FAILED)))
    time.sleep(0.1)
    assert slow.service._output is not None  # a failed attempt keeps everything
    slow.on_loop(slow.adapter.simulate_reconnect)
    wait(lambda: slow.calls("request_status") != [])
    wait(lambda: slow.snap.state is PlayerState.PLAYING)
    assert len(slow.adapter.loads) == loads  # never a blind reload
    assert _url(slow) == url and slow.job_pid() == pid
    assert len(slow.calls("connect")) == 1  # our own retry did not run
    assert slow.errors() == []


def test_socket_loss_without_auto_reconnect_uses_our_backoff(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    _status(fast, 4.0)
    url, loads = _url(fast), len(fast.adapter.loads)
    fast.on_loop(fast.adapter.simulate_socket_loss)
    wait(lambda: len(fast.calls("connect")) == 2 and fast.snap.state is PlayerState.PLAYING)
    wait(lambda: fast.calls("request_status") != [])
    assert len(fast.adapter.loads) == loads and _url(fast) == url
    assert fast.snap.progress.position >= 4.0
    assert fast.errors() == []


def test_backoff_delays_grow_between_failed_attempts(fast: Core) -> None:
    adapter = fast.adapter
    assert isinstance(adapter, TimedAdapter)
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    adapter.connect_error = CastConnectError("unreachable")
    lost = time.monotonic()
    fast.on_loop(adapter.simulate_socket_loss)
    wait(lambda: len(adapter.connect_times) >= 6)
    gaps = [b - a for a, b in itertools.pairwise([lost, *adapter.connect_times[1:]])]
    # 0.05, 0.1, 0.2, 0.2, 0.2: each wait at least the policy delay
    for n, gap in enumerate(gaps[:5]):
        assert gap >= FAST.delay(n) - 0.01, gaps
    assert gaps[2] > gaps[0]


def test_device_vanishes_then_returns(fast: Core) -> None:
    adapter = fast.adapter
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))
    _status(fast, 3.0)
    adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(adapter.simulate_socket_loss)
    wait(lambda: "cast_device_lost" in fast.errors())
    wait(lambda: fast.service._output is None)
    assert fast.snap.state is PlayerState.CONNECTING
    assert fast.snap.progress.position == pytest.approx(3.0, abs=0.3)
    assert fast.snap.plan is not None  # the item is kept
    assert fast.snap.devices.selected is not None
    attempts = len(fast.calls("connect"))
    wait(lambda: len(fast.calls("connect")) > attempts + 2)  # still retrying, at the maximum
    assert fast.errors().count("cast_device_lost") == 1

    fast.send(Play())  # offline: refused, the item stays
    wait(lambda: "cast_not_connected" in fast.errors())
    assert fast.snap.plan is not None

    loads = len(adapter.loads)
    adapter.connect_error = None
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    time.sleep(0.2)
    assert len(adapter.loads) == loads  # the device comes back: still no reload by itself
    fast.send(Play())
    wait(lambda: len(adapter.loads) == loads + 1 and fast.snap.state is PlayerState.PLAYING)
    output = fast.service._output
    assert output is not None and output.stream is not None
    assert output.stream.mapper.offset == pytest.approx(3.0, abs=3.0)  # restart at the position
    assert output.stream.mapper.offset > 0


def test_session_ended_during_the_outage_ends_the_load(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    loads = len(fast.adapter.loads)

    def device_forgets() -> None:
        fast.adapter.simulate_socket_loss()
        fast.adapter.session_id, fast.adapter.state = None, CastState.UNKNOWN

    fast.on_loop(device_forgets)
    wait(lambda: len(fast.calls("connect")) == 2)
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    wait(lambda: fast.service._output is None)
    assert len(fast.adapter.loads) == loads
    assert fast.errors() == []  # interrupted: not an error


def test_takeover_seen_after_the_reconnect(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))

    def other_app_while_away() -> None:
        fast.adapter.simulate_socket_loss()
        fast.adapter.app_id = "233637DE"

    fast.on_loop(other_app_while_away)
    wait(lambda: "cast_taken_over" in fast.errors())
    wait(lambda: fast.snap.state is PlayerState.IDLE and fast.service._output is None)


def test_commands_while_reconnecting_keep_the_load(slow: Core) -> None:
    slow.connect()
    slow.play(media("audio_two_lang.mkv"))
    loads = len(slow.adapter.loads)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    wait(lambda: slow.snap.state is PlayerState.CONNECTING)
    slow.send(Seek(5.0), Play())
    wait(lambda: slow.errors().count("cast_not_connected") == 2)
    assert slow.service._output is not None and slow.snap.plan is not None
    slow.on_loop(slow.adapter.simulate_reconnect)
    wait(lambda: slow.snap.state is PlayerState.PLAYING)
    assert len(slow.adapter.loads) == loads


def test_disconnected_from_the_adapter_releases_and_reconnects(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    _status(fast, 2.0)
    fast.on_loop(lambda: fast.adapter.emit(ConnectionEvent(ConnectionState.DISCONNECTED)))
    wait(lambda: "cast_device_lost" in fast.errors())
    wait(lambda: len(fast.calls("connect")) == 2 and fast.snap.state is PlayerState.IDLE)
    loads = len(fast.adapter.loads)
    fast.send(Play())
    wait(lambda: len(fast.adapter.loads) == loads + 1)
    assert fast.adapter.loads[-1].start_position == pytest.approx(2.0, abs=0.5)


def test_selecting_no_device_stops_the_reconnect(fast: Core) -> None:
    adapter = fast.adapter
    fast.connect()
    adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(adapter.simulate_socket_loss)
    wait(lambda: len(fast.calls("connect")) >= 3)
    fast.send(SelectDevice(None))
    wait(lambda: fast.snap.state is PlayerState.DISCONNECTED)
    attempts = len(fast.calls("connect"))
    time.sleep(0.5)
    assert len(fast.calls("connect")) == attempts
    assert fast.service._reconnect_task is None


def test_failed_first_connect_does_not_stay_connecting(tmp_path: Path) -> None:
    class Failing(FakeCastAdapter):
        async def connect(self, device: DeviceInfo, *, wait_s: float | None = None) -> None:
            self.calls.append(("connect", device.uuid))
            self._connected = True  # listener live, as during pychromecast's wait()
            self.emit(ConnectionEvent(ConnectionState.CONNECTING))
            self.emit(ConnectionEvent(ConnectionState.FAILED))
            self._connected = False
            raise CastConnectError("unreachable")

    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path, reconnect=FAST)
    harness.adapter = Failing()
    harness.service._adapter = harness.adapter
    harness.service.start()
    try:
        harness.service.subscribe(harness.events.append)
        info = device()
        harness.discovery.announce(DiscoveryKind.ADDED, info)
        wait(lambda: any(d.uuid == info.uuid for d in harness.snap.devices.available))
        harness.send(SelectDevice(info.uuid))
        wait(lambda: "cast_connect_failed" in harness.errors())
        wait(lambda: harness.snap.state is PlayerState.DISCONNECTED)
        time.sleep(0.3)
        assert len(harness.calls("connect")) == 1  # no device selected: no reconnect loop
    finally:
        harness.service.shutdown()


def test_shutdown_while_reconnecting_is_clean(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    harness = _start(tmp_path, reconnect=FAST)
    harness.connect()
    harness.play(media("audio_two_lang.mkv"))
    harness.adapter.connect_error = CastConnectError("unreachable")
    harness.on_loop(harness.adapter.simulate_socket_loss)
    wait(lambda: len(harness.calls("connect")) >= 3)
    t0 = time.monotonic()
    harness.service.shutdown()
    assert time.monotonic() - t0 < 10
    assert "tasks still running" not in caplog.text
    assert ffmpeg_children() == []


def test_positions_reach_subscribers_between_statuses(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    _status(fast, 1.0)
    before = sum(isinstance(e, PositionChanged) for e in fast.events)
    time.sleep(0.4)
    after = sum(isinstance(e, PositionChanged) for e in fast.events)
    assert after >= before + 3  # ticks at 0.05 s, position_interval 0 in the harness


def test_audio_switch_while_reconnecting_is_refused_and_not_recorded(slow: Core) -> None:
    slow.connect()
    slow.play(media("audio_two_lang.mkv"))
    plan = slow.snap.plan
    other = next(
        t.id
        for t in slow.snap.tracks.available
        if t.id.startswith("a:") and t.id != slow.snap.tracks.audio_id
    )
    slow.on_loop(slow.adapter.simulate_socket_loss)
    wait(lambda: slow.snap.state is PlayerState.CONNECTING)
    slow.send(SelectAudio(other))
    wait(lambda: "cast_not_connected" in slow.errors())
    assert slow.snap.plan == plan


# ---- from test_service_m44_breakit.py ----------------------------------------------
# M4.4 tester break-it tests: takeover sequences, reconnect storms, status tracking invariants.
#
# Rule under test everywhere: after an outage or takeover the core never sends a LOAD by itself.


def _settle(seconds: float = 0.3) -> None:
    time.sleep(seconds)


def test_two_takeovers_in_a_row_report_once(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in fast.errors())
    fast.on_loop(fast.adapter.simulate_takeover)
    _settle()
    assert fast.errors().count("cast_taken_over") == 1


def test_takeover_then_seek_reloads_at_the_target(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in fast.errors())
    loads = len(fast.adapter.loads)
    fast.send(Seek(9.0))
    wait(lambda: len(fast.adapter.loads) == loads + 1 and fast.snap.state is PlayerState.PLAYING)
    assert fast.adapter.loads[-1].start_position == pytest.approx(9.0, abs=0.5)
    assert fast.service._resume_at is None
    assert fast.adapter.app_id == "CC1AD845"


def test_takeover_then_select_audio_records_it_for_play(fast: Core) -> None:
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))
    other = next(
        t.id
        for t in fast.snap.tracks.available
        if t.id.startswith("a:") and t.id != fast.snap.tracks.audio_id
    )
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in fast.errors())
    loads = len(fast.adapter.loads)
    fast.send(SelectAudio(other))
    # M5.3 note: a released (not playing) item only records the choice; Play takes it back
    wait(lambda: fast.snap.tracks.audio_id == other)
    assert len(fast.adapter.loads) == loads and fast.service._resume_at is not None
    fast.send(Play())
    wait(lambda: len(fast.adapter.loads) == loads + 1 and fast.snap.state is PlayerState.PLAYING)
    assert fast.snap.tracks.audio_id == other
    assert fast.service._resume_at is None


def test_takeover_then_next_starts_the_next_item_from_zero(fast: Core) -> None:
    fast.connect()
    fast.send(LoadFiles((media("ext_sub.mp4"), media("audio_two_lang.mkv"))))
    wait(lambda: fast.snap.state is PlayerState.PLAYING)
    _status(fast, 6.0)
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in fast.errors())
    assert fast.service._resume_at is not None
    loads = len(fast.adapter.loads)
    fast.send(Next())
    wait(lambda: len(fast.adapter.loads) == loads + 1 and fast.snap.state is PlayerState.PLAYING)
    assert fast.adapter.loads[-1].start_position == 0.0
    assert fast.service._resume_at is None


def test_takeover_during_loading_before_a_session_is_adopted(fast: Core) -> None:
    """A takeover status in the middle of a load must not wedge the machine or leak a job."""
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))
    fast.on_loop(fast.adapter.simulate_takeover)
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    wait(lambda: fast.service._output is None)
    fast.send(Play())
    wait(lambda: fast.snap.state is PlayerState.PLAYING)


def test_ours_foreign_ours_without_a_load_is_silent(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.send(Stop())
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    for _ in range(3):
        fast.on_loop(fast.adapter.simulate_takeover)
        fast.on_loop(lambda: setattr(fast.adapter, "app_id", "CC1AD845"))
        fast.on_loop(lambda: fast.adapter.emit(fast.adapter._receiver()))
    _settle()
    assert fast.errors() == []


@linux_only
def test_takeover_mid_next_leaves_no_ffmpeg(fast: Core) -> None:
    fast.connect()
    fast.send(LoadFiles((media("audio_two_lang.mkv"), media("audio_two_lang.mkv"))))
    wait(lambda: fast.snap.state is PlayerState.PLAYING)
    fast.send(Next())
    fast.on_loop(fast.adapter.simulate_takeover)
    _settle(0.8)
    fast.send(Stop())
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    wait(lambda: ffmpeg_children() == [])


def test_lost_connected_storm_never_loads(slow: Core) -> None:
    slow.connect()
    slow.play(media("audio_two_lang.mkv"))
    loads = len(slow.adapter.loads)
    for _ in range(10):
        slow.on_loop(slow.adapter.simulate_socket_loss)
        slow.on_loop(slow.adapter.simulate_reconnect)
    wait(lambda: slow.snap.state is PlayerState.PLAYING)
    _settle()
    assert len(slow.adapter.loads) == loads
    assert len(slow.calls("connect")) == 1
    assert slow.errors() == []
    assert slow.service._output is not None


def test_failed_events_during_our_attempt_do_not_end_the_load(fast: Core) -> None:
    adapter = fast.adapter
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(adapter.simulate_socket_loss)
    for _ in range(5):
        fast.on_loop(lambda: adapter.emit(ConnectionEvent(ConnectionState.FAILED)))
        _settle(0.02)
    assert fast.service._machine.has_load or "cast_device_lost" in fast.errors()
    assert fast.snap.state is PlayerState.CONNECTING
    adapter.connect_error = None
    wait(lambda: fast.snap.state in (PlayerState.PLAYING, PlayerState.IDLE))


def test_only_one_reconnect_task_for_many_lost_events(fast: Core) -> None:
    adapter = fast.adapter
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(adapter.simulate_socket_loss)
    for _ in range(10):
        fast.on_loop(adapter.simulate_socket_loss)
    t0 = time.monotonic()
    wait(lambda: len(fast.calls("connect")) >= 4)
    # one task: attempts spaced by the policy, not 10 parallel loops
    assert time.monotonic() - t0 >= FAST.delay(0)


def test_select_other_device_during_reconnect_cancels_the_old(fast: Core) -> None:
    adapter = fast.adapter
    first = fast.connect()
    fast.play(media("ext_sub.mp4"))
    adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(adapter.simulate_socket_loss)
    wait(lambda: len(fast.calls("connect")) >= 3)
    other = device("Kitchen")
    fast.discovery.announce(DiscoveryKind.ADDED, other)
    wait(lambda: any(d.uuid == other.uuid for d in fast.snap.devices.available))
    adapter.connect_error = None
    fast.send(SelectDevice(other.uuid))
    wait(lambda: fast.snap.devices.selected == other.uuid and fast.snap.state is PlayerState.IDLE)
    connects = list(fast.calls("connect"))
    _settle(0.6)
    after = list(fast.calls("connect"))
    assert len(after) == len(connects)  # no reconnect of the old device afterwards
    assert after[-1] == ("connect", other.uuid)
    assert first.uuid != other.uuid
    assert fast.service._reconnect_task is None


def test_adapter_disconnected_while_paused_keeps_position_and_does_not_load(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.send(Pause())
    wait(lambda: fast.snap.state is PlayerState.PAUSED)
    _status(fast, 8.0, CastState.PAUSED)
    loads = len(fast.adapter.loads)
    fast.on_loop(lambda: fast.adapter.emit(ConnectionEvent(ConnectionState.DISCONNECTED)))
    wait(lambda: "cast_device_lost" in fast.errors())
    wait(lambda: len(fast.calls("connect")) >= 2)
    _settle()
    assert len(fast.adapter.loads) == loads
    assert fast.snap.progress.position == pytest.approx(8.0, abs=0.3)


def test_request_status_raising_after_reconnect_is_survived(tmp_path: Path) -> None:
    class Flaky(TimedAdapter):
        async def request_status(self) -> None:
            self.calls.append(("request_status",))
            raise NotConnectedError("gone")

    adapter = Flaky()
    harness = _start_with(tmp_path, adapter, tick_interval=0.05, reconnect=FAST)
    try:
        harness.connect()
        harness.play(media("ext_sub.mp4"))
        loads = len(adapter.loads)
        harness.on_loop(adapter.simulate_socket_loss)
        wait(lambda: len(harness.calls("request_status")) >= 1)
        _settle()
        assert len(adapter.loads) == loads
        assert harness.service._loop is not None
        harness.send(Pause())  # core still alive and answering
        wait(lambda: len(harness.calls("pause")) >= 1 or harness.errors() != [])
    finally:
        harness.service.shutdown()


def test_device_finishes_during_the_outage(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    loads = len(fast.adapter.loads)

    def finished_while_away() -> None:
        fast.adapter.simulate_socket_loss()
        fast.adapter.state = CastState.IDLE
        fast.adapter.position = 0.0
        # request_status answers with IDLE/FINISHED of the same session
        orig = fast.adapter._media

        def finished(idle_reason: IdleReason | None = None, **kw: object) -> object:
            return orig(IdleReason.FINISHED, **kw)  # type: ignore[arg-type]

        fast.adapter._media = finished  # type: ignore[method-assign]

    fast.on_loop(finished_while_away)
    wait(lambda: len(fast.calls("connect")) >= 2)
    wait(lambda: fast.snap.state in (PlayerState.FINISHED, PlayerState.IDLE))
    wait(lambda: fast.service._output is None)
    _settle()
    assert len(fast.adapter.loads) == loads  # a single-item queue: nothing to advance to
    assert ffmpeg_children() == []


def test_foreign_session_as_first_status_after_reconnect(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    loads = len(fast.adapter.loads)

    def foreign() -> None:
        fast.adapter.simulate_socket_loss()
        fast.adapter.session_id = 777
        fast.adapter.state = CastState.PLAYING

    fast.on_loop(foreign)
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    wait(lambda: fast.service._output is None)
    assert len(fast.adapter.loads) == loads
    # a later status of that foreign session must not revive our load
    _status(fast, 50.0)
    _settle()
    assert fast.snap.state is PlayerState.IDLE


def test_load_after_reconnect_is_a_normal_new_load(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.on_loop(fast.adapter.simulate_socket_loss)
    wait(lambda: fast.snap.state is PlayerState.PLAYING and len(fast.calls("connect")) == 2)
    loads = len(fast.adapter.loads)
    fast.send(Seek(3.0))
    wait(
        lambda: (
            fast.adapter.position == pytest.approx(3.0, abs=0.5) or len(fast.adapter.loads) > loads
        )
    )
    assert fast.errors() == []


def test_shutdown_during_connect_of_a_reconnect(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)

    class Hanging(TimedAdapter):
        hang = False

        async def connect(self, device: DeviceInfo, *, wait_s: float | None = None) -> None:
            if self.hang:
                self.calls.append(("connect", device.uuid))
                await asyncio.sleep(3600)
            await super().connect(device, wait_s=wait_s)

    adapter = Hanging()
    harness = _start_with(tmp_path, adapter, reconnect=FAST)
    harness.connect()
    harness.play(media("audio_two_lang.mkv"))
    adapter.hang = True
    harness.on_loop(adapter.simulate_socket_loss)
    wait(lambda: len(harness.calls("connect")) >= 2)
    t0 = time.monotonic()
    harness.service.shutdown()
    assert time.monotonic() - t0 < 10
    assert "tasks still running" not in caplog.text
    assert "never awaited" not in caplog.text
    assert ffmpeg_children() == []


def test_stop_during_outage_stops_the_device_after_the_reconnect(slow: Core) -> None:
    slow.connect()
    slow.play(media("ext_sub.mp4"))
    slow.on_loop(slow.adapter.simulate_socket_loss)
    wait(lambda: slow.snap.state is PlayerState.CONNECTING)
    slow.send(Stop())
    _settle()
    slow.on_loop(slow.adapter.simulate_reconnect)
    wait(lambda: slow.snap.state is PlayerState.IDLE)
    _settle()
    assert slow.adapter.state is not CastState.PLAYING


def test_no_positions_after_stop(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.send(Stop())
    wait(lambda: fast.snap.state is PlayerState.IDLE)
    _settle(0.2)
    before = sum(isinstance(e, PositionChanged) for e in fast.events)
    _settle(0.5)
    assert sum(isinstance(e, PositionChanged) for e in fast.events) == before


def test_no_positions_after_finished(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.on_loop(fast.adapter.simulate_end_of_media)
    wait(lambda: fast.snap.state is not PlayerState.PLAYING)
    _settle(0.2)
    before = sum(isinstance(e, PositionChanged) for e in fast.events)
    _settle(0.5)
    assert sum(isinstance(e, PositionChanged) for e in fast.events) == before


@linux_only
def test_buffered_range_is_consistent_across_restart_seeks_and_audio_switch(fast: Core) -> None:
    fast.connect()
    fast.play(media("audio_two_lang.mkv"))
    other = next(
        t.id
        for t in fast.snap.tracks.available
        if t.id.startswith("a:") and t.id != fast.snap.tracks.audio_id
    )
    stop_at = time.monotonic() + 4
    seeks = iter([20.0, 5.0, 40.0])
    switched = False
    while time.monotonic() < stop_at:
        progress = fast.snap.progress
        if progress.buffered_start is not None:
            assert progress.buffered_end is not None
            assert progress.buffered_start <= progress.buffered_end
            if progress.duration is not None:
                assert progress.buffered_end <= progress.duration + 1e-6
                assert progress.position <= progress.duration + 1e-6
        nxt = next(seeks, None)
        if nxt is not None:
            fast.send(Seek(nxt))
        elif not switched:
            fast.send(SelectAudio(other))
            switched = True
        time.sleep(0.05)
    assert fast.service._machine is not None


def test_duration_none_does_not_break_the_ticker(fast: Core) -> None:
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    fast.service._loop.call_soon_threadsafe(  # type: ignore[union-attr]
        lambda: setattr(fast.service, "_duration", lambda: None)
    )
    _status(fast, 2.0)
    _settle(0.4)
    assert fast.snap.state is PlayerState.PLAYING


# ---- from test_service_m48.py ------------------------------------------------------
# M4.8: reconnect retune (attempt timeout, keep_load by elapsed time) and the takeover-then-Play
# resume paths of handoff 152 O3, with ``FakeCastAdapter``.


def test_default_policy_is_the_m48_retune() -> None:
    policy = ReconnectPolicy()
    assert (policy.first, policy.maximum, policy.keep_load, policy.attempt_timeout) == (
        1.0,
        10.0,
        60.0,
        6.0,
    )
    assert [policy.delay(n) for n in range(6)] == [1, 2, 4, 8, 10, 10]


def test_reconnect_attempts_use_the_attempt_timeout(fast: Core) -> None:
    adapter = fast.adapter
    fast.connect()
    fast.play(media("ext_sub.mp4"))
    adapter.connect_error = CastConnectError("unreachable")
    fast.on_loop(adapter.simulate_socket_loss)
    wait(lambda: len(fast.calls("connect")) >= 3)
    timeouts = adapter.connect_timeouts
    assert timeouts[0] is None  # the user's own connect keeps the adapter's timeout
    assert set(timeouts[1:]) == {FAST.attempt_timeout}


class Hanging(TimedAdapter):
    """A reconnect attempt that never returns (a device that does not answer, long timeout)."""

    hang = False

    async def connect(self, device: DeviceInfo, *, wait_s: float | None = None) -> None:
        if self.hang:
            self.calls.append(("connect", device.uuid))
            await asyncio.sleep(3600)
        await super().connect(device, wait_s=wait_s)


def _hanging(tmp_path: Path, keep_load: float) -> Core:
    from helpers.service import _start_with

    policy = ReconnectPolicy(first=0.05, maximum=0.2, keep_load=keep_load)
    return _start_with(tmp_path, Hanging(), tick_interval=0.05, reconnect=policy)


def test_keep_load_is_elapsed_time_not_attempts(tmp_path: Path) -> None:
    core = _hanging(tmp_path, keep_load=0.6)
    try:
        adapter = core.adapter
        assert isinstance(adapter, Hanging)
        core.connect()
        core.play(media("ext_sub.mp4"))
        _status(core, 3.0)
        adapter.hang = True
        lost = time.monotonic()
        core.on_loop(adapter.simulate_socket_loss)
        wait(lambda: "cast_device_lost" in core.errors())
        took = time.monotonic() - lost
        # one attempt started and never ended: an attempt count would never release
        assert len(core.calls("connect")) == 2
        assert 0.55 <= took < 2.0, took
        wait(lambda: core.service._output is None)
        assert core.snap.state is PlayerState.CONNECTING
        assert core.snap.progress.position == pytest.approx(3.0, abs=0.5)
        time.sleep(0.8)
        assert core.errors().count("cast_device_lost") == 1
    finally:
        core.service.shutdown()


def test_back_within_keep_load_keeps_the_load(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.1, keep_load=0.5),
    )
    try:
        adapter = core.adapter
        core.connect()
        core.play(media("ext_sub.mp4"))
        loads = len(adapter.loads)
        adapter.connect_error = CastConnectError("unreachable")
        core.on_loop(adapter.simulate_socket_loss)
        wait(lambda: len(core.calls("connect")) >= 3)
        adapter.connect_error = None  # back after a few failed attempts, inside keep_load
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        time.sleep(0.8)  # past keep_load: the timer of the ended outage must not fire
        assert "cast_device_lost" not in core.errors()
        assert core.service._output is not None and len(adapter.loads) == loads
    finally:
        core.service.shutdown()


def test_a_second_outage_gets_its_own_keep_load(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.1, keep_load=0.6),
    )
    try:
        adapter = core.adapter
        core.connect()
        core.play(media("ext_sub.mp4"))
        adapter.connect_error = CastConnectError("unreachable")
        core.on_loop(adapter.simulate_socket_loss)
        time.sleep(0.4)
        adapter.connect_error = None
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        adapter.connect_error = CastConnectError("unreachable")
        second = time.monotonic()
        core.on_loop(adapter.simulate_socket_loss)
        wait(lambda: "cast_device_lost" in core.errors())
        assert time.monotonic() - second >= 0.55  # counted from the second loss, not the first
    finally:
        core.service.shutdown()


@pytest.fixture
def relaunch(tmp_path: Path) -> Iterator[Core]:
    from helpers.service import _start_with

    harness = _start_with(tmp_path, Relaunch(), tick_interval=0.05, reconnect=FAST)
    yield harness
    harness.service.shutdown()


@pytest.mark.parametrize(
    "before",
    [[], [None], [None, None], [FOREIGN_APP_ID, None]],
    ids=["straight", "null", "null-twice", "foreign-then-null"],
)
def test_resume_after_takeover_with_the_app_switch_statuses(
    relaunch: Core, before: list[str | None]
) -> None:
    adapter = _taken_over(relaunch)
    adapter.before = before
    loads = len(adapter.loads)
    relaunch.send(Play())
    wait(lambda: len(adapter.loads) == loads + 1 and relaunch.snap.state is PlayerState.PLAYING)
    time.sleep(0.2)
    assert relaunch.errors().count("cast_taken_over") == 1  # no second release
    assert adapter.loads[-1].start_position == pytest.approx(5.0, abs=0.5)
    assert relaunch.calls("stop") == []


def test_resume_after_takeover_in_the_gen1_order_reaches_playing(tmp_path: Path) -> None:
    """M4.8.2 device round: the core stayed LOADING while the device played session 1 again."""
    from helpers.service import _start_with

    core = _start_with(tmp_path, Gen1Relaunch(), tick_interval=0.05, reconnect=FAST)
    try:
        adapter = _taken_over(core)
        assert adapter.loads[0] is adapter.loads[-1] and adapter.session_id == 1  # first load: 1
        core.send(Play())
        wait(lambda: len(adapter.loads) == 2)
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        assert adapter.loads[-1].start_position == pytest.approx(5.0, abs=0.5)
        assert core.errors().count("cast_taken_over") == 1
        assert core.calls("stop") == []
    finally:
        core.service.shutdown()


@pytest.mark.parametrize(
    "after", [[None], [FOREIGN_APP_ID]], ids=["late-null", "phone-takes-it-back"]
)
def test_a_non_ours_status_after_the_relaunch_releases_again(
    relaunch: Core, after: list[str | None]
) -> None:
    """The O3 log shape: our app started, the LOAD went out, then one status that is not ours.
    The core cannot tell a late app-switch status from a real second takeover: by the rule
    (decisions.md, takeover) both release. Which one the Gen1 sent is the round 2 device run."""
    adapter = _taken_over(relaunch)
    adapter.after = after
    relaunch.send(Play())
    wait(lambda: relaunch.errors().count("cast_taken_over") == 2)
    wait(lambda: relaunch.service._output is None)
    assert relaunch.snap.state is PlayerState.IDLE
    assert relaunch.snap.progress.position == pytest.approx(5.0, abs=0.5)  # never moved
    assert relaunch.calls("stop") == []
    adapter.state = CastState.UNKNOWN
    relaunch.send(Play())  # a later Play resumes at the same kept position
    wait(lambda: relaunch.snap.state is PlayerState.PLAYING)
    assert adapter.loads[-1].start_position == pytest.approx(5.0, abs=0.5)


# ---- from test_service_m48_breakit.py ----------------------------------------------
# M4.8 tester break-it tests: the elapsed-time ``keep_load`` timer against device changes,
# shutdown, a recovered outage and a stop owed during the outage.


def _offline_with_load(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    _status(core, 4.0)
    core.adapter.connect_error = CastConnectError("unreachable")
    core.on_loop(core.adapter.simulate_socket_loss)


def test_selecting_another_device_during_the_outage_cancels_the_timer(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.1, keep_load=0.5),
    )
    try:
        _offline_with_load(core)
        wait(lambda: len(core.calls("connect")) >= 2)
        core.adapter.connect_error = None
        second = device("Bedroom")
        core.discovery.announce(DiscoveryKind.ADDED, second)
        wait(lambda: len(core.snap.devices.available) == 2)
        core.send(SelectDevice(second.uuid))
        wait(lambda: core.snap.devices.selected == second.uuid)
        core.play(media("ext_sub.mp4"))  # the new device's own load
        time.sleep(0.8)  # past the old timer
        assert "cast_device_lost" not in core.errors()
        assert core.snap.state is PlayerState.PLAYING
        assert core.service._output is not None
    finally:
        core.service.shutdown()


def test_selecting_no_device_during_the_outage_cancels_the_timer(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.1, keep_load=0.5),
    )
    try:
        _offline_with_load(core)
        wait(lambda: len(core.calls("connect")) >= 2)
        core.send(SelectDevice(None))
        wait(lambda: core.snap.devices.selected is None)
        time.sleep(0.8)
        assert "cast_device_lost" not in core.errors()
        assert core.snap.state is PlayerState.DISCONNECTED
    finally:
        core.service.shutdown()


def test_shutdown_with_the_timer_armed_is_clean(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.1, keep_load=0.4),
    )
    _offline_with_load(core)
    wait(lambda: len(core.calls("connect")) >= 2)
    core.service.shutdown()
    seen = len(core.events)
    time.sleep(0.7)  # past the timer
    assert len(core.events) == seen
    assert "cast_device_lost" not in core.errors()


def test_stop_during_the_outage_then_the_timer_releases_nothing_twice(tmp_path: Path) -> None:
    """M4.6.4: a Stop while offline is owed; the load ends at once, so the timer finds none."""
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.1, keep_load=0.5),
    )
    try:
        _offline_with_load(core)
        wait(lambda: len(core.calls("connect")) >= 2)
        core.send(Stop())
        wait(lambda: core.service._output is None)
        time.sleep(0.8)
        assert core.errors().count("cast_device_lost") == 0
        assert core.service._machine.has_load is False
    finally:
        core.service.shutdown()


def test_an_outage_that_recovered_and_returned_gets_a_full_keep_load(tmp_path: Path) -> None:
    """pychromecast's own retry wins at 0.2 s, before the core's first attempt (the reconnect task
    is still asleep until 0.5 s), then the socket is lost again at 0.4 s. The release must come
    ``keep_load`` after the second loss, not after the first. (Round 1 of this test let core
    attempts run first; their ``disconnect`` makes the fake drop the CONNECTED, so it never
    recovered.)"""
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.5, maximum=1.0, keep_load=1.0),
    )
    try:
        adapter = core.adapter
        core.connect()
        core.play(media("ext_sub.mp4"))
        _status(core, 4.0)
        adapter.connect_error = CastConnectError("unreachable")
        core.on_loop(adapter.simulate_socket_loss)  # the first core attempt is at about 0.5 s
        time.sleep(0.2)
        core.on_loop(adapter.simulate_reconnect)  # pychromecast's own retry
        wait(lambda: core.service._connected)
        time.sleep(0.2)
        assert len(core.calls("connect")) == 1  # no core attempt yet
        second = time.monotonic()
        core.on_loop(adapter.simulate_socket_loss)
        deadline = second + 2.5
        while time.monotonic() < deadline and "cast_device_lost" not in core.errors():
            time.sleep(0.02)
        assert "cast_device_lost" in core.errors()
        assert time.monotonic() - second >= 0.9, "released early: the first outage's timer ran on"
    finally:
        core.service.shutdown()


def _lost_and_wait_for_release(core: Core, limit: float) -> float:
    """Loss now; seconds until ``cast_device_lost`` (fails if none within ``limit``)."""
    start = time.monotonic()
    core.on_loop(core.adapter.simulate_socket_loss)
    while time.monotonic() - start < limit and "cast_device_lost" not in core.errors():
        time.sleep(0.02)
    assert "cast_device_lost" in core.errors()
    return time.monotonic() - start


def test_failed_events_during_an_outage_do_not_rearm_or_extend_the_timer(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=5.0, maximum=5.0, keep_load=0.8),  # no core attempt
    )
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        _status(core, 4.0)
        start = time.monotonic()
        core.on_loop(core.adapter.simulate_socket_loss)
        for _ in range(3):  # every FAILED/LOST/DISCONNECTED reaches _start_reconnect again
            time.sleep(0.2)
            for state in (ConnectionState.FAILED, ConnectionState.LOST):
                core.on_loop(lambda s=state: core.service._on_connection(s))
        while "cast_device_lost" not in core.errors() and time.monotonic() - start < 3:
            time.sleep(0.02)
        elapsed = time.monotonic() - start
        assert 0.75 <= elapsed <= 1.2, elapsed  # keep_load after the FIRST loss, not later
    finally:
        core.service.shutdown()


def test_leaked_events_in_a_recovered_outage_leave_no_timer_for_the_next_one(
    tmp_path: Path,
) -> None:
    """Loss, FAILED, recovery, then a new loss: a full keep_load again (no stale timer)."""
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=5.0, maximum=5.0, keep_load=1.0),
    )
    try:
        adapter = core.adapter
        core.connect()
        core.play(media("ext_sub.mp4"))
        _status(core, 4.0)
        core.on_loop(adapter.simulate_socket_loss)
        core.on_loop(lambda: core.service._on_connection(ConnectionState.FAILED))
        time.sleep(0.1)
        core.on_loop(adapter.simulate_reconnect)
        wait(lambda: core.service._connected and core.service._give_up is None)
        time.sleep(0.3)
        assert _lost_and_wait_for_release(core, 3.0) >= 0.9
    finally:
        core.service.shutdown()


def test_three_outages_in_a_row_each_get_their_own_timer(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=5.0, maximum=5.0, keep_load=0.7),
    )
    try:
        adapter = core.adapter
        core.connect()
        core.play(media("ext_sub.mp4"))
        _status(core, 4.0)
        for _ in range(2):  # outage 1 and 2 recover at 0.4 s, before keep_load
            core.on_loop(adapter.simulate_socket_loss)
            wait(lambda: core.service._give_up is not None)
            time.sleep(0.4)
            core.on_loop(adapter.simulate_reconnect)
            wait(lambda: core.service._give_up is None)
        time.sleep(0.5)  # past where a stale timer from outage 1 or 2 would have fired
        assert "cast_device_lost" not in core.errors()
        assert core.service._machine.has_load
        assert _lost_and_wait_for_release(core, 3.0) >= 0.65  # outage 3 stays down
        assert core.errors().count("cast_device_lost") == 1
    finally:
        core.service.shutdown()


def test_a_core_attempt_that_succeeds_cancels_the_timer(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.1, keep_load=0.4),
    )
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        _status(core, 4.0)
        core.on_loop(core.adapter.simulate_socket_loss)  # the attempt reconnects at once
        wait(lambda: len(core.calls("connect")) >= 2 and core.service._give_up is None)
        time.sleep(0.7)
        assert "cast_device_lost" not in core.errors()
        assert core.service._machine.has_load
    finally:
        core.service.shutdown()


def test_no_load_at_the_timer_releases_nothing_and_clears_it(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=5.0, maximum=5.0, keep_load=0.3),
    )
    try:
        core.connect()  # no load
        core.on_loop(core.adapter.simulate_socket_loss)
        wait(lambda: core.service._give_up is not None)
        wait(lambda: core.service._give_up is None)  # fired
        assert core.errors() == []
        core.on_loop(core.adapter.simulate_reconnect)  # and the next outage can arm again
        wait(lambda: core.service._connected)
        core.on_loop(core.adapter.simulate_socket_loss)
        wait(lambda: core.service._give_up is not None)
    finally:
        core.service.shutdown()


def test_a_loss_after_the_device_was_deselected_arms_nothing(tmp_path: Path) -> None:
    core = _start(
        tmp_path,
        tick_interval=0.05,
        reconnect=ReconnectPolicy(first=5.0, maximum=5.0, keep_load=0.3),
    )
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        core.send(SelectDevice(None))
        wait(lambda: core.snap.devices.selected is None)
        core.on_loop(lambda: core.service._on_connection(ConnectionState.LOST))
        time.sleep(0.2)
        assert core.service._give_up is None
        assert "cast_device_lost" not in core.errors()
    finally:
        core.service.shutdown()


# ---- from test_service_m48_session_ids.py ------------------------------------------
# M4.8.2 tester break-it at the service level: the old app's late statuses between ``app=null``
# and our relaunch must not be adopted by the resume load, which then reaches PLAYING with the
# reused media session id 1 (the Gen1 numbers sessions from 1 on every app launch).


class LateOldApp(Gen1Relaunch):
    """Gen1 order, but old-app session 1 (old URL) still reports after ``app=null``."""

    old_url: str | None = None

    async def load(self, request: LoadRequest) -> None:
        if self.app_id != DMR_APP_ID and self.old_url is not None:
            self._require()
            self._apps([None])
            for state, reason in (
                (CastState.PLAYING, None),
                (CastState.IDLE, IdleReason.INTERRUPTED),
            ):
                self.state, self.session_id = state, 1
                self.emit(dataclasses.replace(self._media(reason), content_id=self.old_url))
        await super().load(request)


def _wait_for(value: Callable[[], int], expected: int) -> None:
    wait(lambda: value() == expected)


@pytest.mark.parametrize("repeat", [1, 2], ids=["one-takeover", "two-takeovers"])
def test_late_old_app_statuses_do_not_block_or_hijack_the_resume(
    tmp_path: Path, repeat: int
) -> None:
    from helpers.service import _start_with

    core = _start_with(tmp_path, LateOldApp(), tick_interval=0.05, reconnect=FAST)
    try:
        adapter = _taken_over(core)
        assert isinstance(adapter, LateOldApp)
        for round_no in range(repeat):
            adapter.old_url = adapter.loads[-1].url
            core.send(Play())
            _wait_for(lambda: len(adapter.loads), round_no + 2)
            wait(lambda: core.snap.state is PlayerState.PLAYING)
            assert adapter.session_id == 1
            if round_no + 1 < repeat:
                _status(core, 7.0)
                core.on_loop(adapter.simulate_takeover)
                _wait_for(lambda: core.errors().count("cast_taken_over"), round_no + 2)
                wait(lambda: core.service._output is None)
        assert core.calls("stop") == []
    finally:
        core.service.shutdown()


# ---- from test_service_m615.py -----------------------------------------------------
# M6.15: faster first start after a relaunch.
#
# M6.15.1 timing log lines (receiver launch; LOAD or seek to the first PLAYING), M6.15.2 connect to
# the last used device at start-up, M6.15.3 Play while not connected. ``FakeCastAdapter``,
# ``FakeDiscovery`` and the adapter's stand-in cast only; documentation addresses only.


def test_relaunch_connects_to_the_last_device_as_soon_as_it_is_found(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device("Living Room")
    first = boot(tmp_path, db, cores)
    first.connect(last)
    first.done()
    assert stored_last(db) == last.uuid

    second = boot(tmp_path, db, cores)
    seen(second, device("Kitchen"))  # another device first: not connected to
    second.done()
    assert second.snap.devices.selected is None and second.calls("connect") == []
    second.discovery.announce(DiscoveryKind.ADDED, last)
    wait(lambda: second.snap.devices.selected == last.uuid)
    wait(lambda: second.snap.state is PlayerState.IDLE)
    second.discovery.announce(DiscoveryKind.UPDATED, last)  # a repeat report: no second connect
    second.done()
    assert second.calls("connect") == [("connect", last.uuid)]
    assert second.errors() == []


def test_the_setting_off_leaves_the_device_unconnected(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device()
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores, settings=Settings(connect_last_device=False))
    seen(core, last)
    core.done()
    assert core.snap.devices.selected is None and core.calls("connect") == []


def test_turning_the_setting_off_before_the_device_is_found_wins(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device()
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores)
    core.send(UpdateSettings(connect_last_device=False))
    core.done()
    seen(core, last)
    core.done()
    assert core.snap.devices.selected is None and core.calls("connect") == []


def test_a_device_chosen_first_is_kept(tmp_path: Path, db: Path, cores: list[PCore]) -> None:
    last, other = device("Living Room"), device("Kitchen")
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores)
    core.connect(other)
    seen(core, last)
    core.done()
    assert core.snap.devices.selected == other.uuid
    assert core.calls("connect") == [("connect", other.uuid)]
    assert stored_last(db) == other.uuid  # the next start connects to this one


def test_a_deselect_before_the_device_is_found_wins(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device()
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores)
    core.send(SelectDevice(None))
    core.done()
    seen(core, last)
    core.done()
    assert core.snap.devices.selected is None and core.calls("connect") == []


def test_a_failed_start_up_connect_is_quiet_and_not_repeated(
    tmp_path: Path, db: Path, cores: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    last = device()
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores)
    core.adapter.connect_error = CastConnectError("could not connect to the device")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    seen(core, last)
    wait(lambda: core.calls("connect") != [])
    core.discovery.announce(DiscoveryKind.UPDATED, last)
    core.done()
    assert core.errors() == []  # the user asked for nothing yet
    assert len(core.calls("connect")) == 1
    assert core.snap.devices.selected is None
    assert core.snap.state is PlayerState.DISCONNECTED
    assert "connecting to the last used device failed: cast_connect_failed" in caplog.text


def test_no_store_means_no_start_up_connect(tmp_path: Path, cores: list[PCore]) -> None:
    tempspace.configure(tmp_path / "temp")
    core = boot(tmp_path, None, cores)
    seen(core, device())
    core.done()
    assert core.calls("connect") == []


def test_last_device_store_helpers_refuse_unusable_rows(db: Path) -> None:
    with sqlite3.connect(db) as conn:
        for statement in store.MIGRATIONS[0]:
            if "settings" in statement:
                conn.execute(statement)
        assert device_manager.load_last_device(conn) is None
        device_manager.save_last_device(conn, "abc")
        device_manager.save_last_device(conn, "def")  # replaces, one row
        assert device_manager.load_last_device(conn) == "def"
        for bad in (b"blob", "", "x" * (device_manager.MAX_UUID_CHARS + 1), None):
            conn.execute("UPDATE settings SET value = ? WHERE key = 'last_device'", (bad,))
            assert device_manager.load_last_device(conn) is None


def test_the_setting_is_stored_in_the_settings_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    assert Settings().connect_last_device is True
    save_settings(path, StoredSettings(Settings(connect_last_device=False)))
    assert "[playback]\nconnect_last_device = false\n" in path.read_text()
    assert load_settings(path).settings.connect_last_device is False
    save_settings(path, StoredSettings(Settings()))  # the default is not written
    assert "connect_last_device" not in path.read_text()


@needs_ffmpeg
def test_continue_after_a_relaunch_connects_to_the_last_device_then_plays(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last, other = device("Living Room"), device("Kitchen")
    first = boot(tmp_path, db, cores)
    first.connect(last)
    first.play(media(FILM))
    first.send(Stop())
    first.done()
    core = boot(tmp_path, db, cores, settings=Settings(connect_last_device=False))
    wait(lambda: bool(core.snap.queue.entries))
    seen(core, other, last)
    core.done()
    assert core.snap.devices.selected is None
    core.send(PlayItem(core.snap.queue.entries[0].item_id, resume=True))
    wait(lambda: len(core.adapter.loads) == 1 and core.snap.state is PlayerState.PLAYING)
    assert core.snap.devices.selected == last.uuid
    assert core.calls("connect") == [("connect", last.uuid)]
    assert core.errors() == []


@needs_ffmpeg
def test_play_with_one_device_found_connects_to_it(tmp_path: Path, cores: list[PCore]) -> None:
    tempspace.configure(tmp_path / "temp")
    core = boot(tmp_path, None, cores)
    only = device()
    seen(core, only)
    core.send(LoadFiles((media(FILM),)))  # the playlist is set, then the connect and the load
    wait(lambda: len(core.adapter.loads) == 1 and core.snap.state is PlayerState.PLAYING)
    core.send(Stop())
    core.send(SelectDevice(None))
    core.done()
    core.send(Play())  # the same with Play
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert core.calls("connect") == [("connect", only.uuid)] * 2
    assert core.errors() == []


@needs_ffmpeg
@pytest.mark.parametrize("found", [0, 2])
def test_play_with_no_device_to_pick_names_the_next_action(
    tmp_path: Path, cores: list[PCore], found: int
) -> None:
    tempspace.configure(tmp_path / "temp")
    core = boot(tmp_path, None, cores)
    if found:
        seen(core, *(device(f"TV {i}") for i in range(found)))
    core.send(LoadFiles((media(FILM),)))
    wait(lambda: core.errors() == ["cast_no_device"])
    core.send(Play())
    wait(lambda: core.errors() == ["cast_no_device"] * 2)
    core.done()
    assert core.calls("connect") == [] and core.adapter.loads == []
    assert core.snap.queue.current_item_id is not None  # the item stays current
    assert "Choose a device" in USER_TEXT["cast_no_device"]


@needs_ffmpeg
def test_play_with_no_device_still_remembers_the_item(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    """Tester D2: ``cast_no_device`` comes after the playlist memory write, as before M6.15."""
    core = boot(tmp_path, db, cores)
    core.send(LoadFiles((media(FILM), media("container_mp4_faststart.mp4"))))
    core.done()
    core.send(PlayItem(core.snap.queue.entries[1].item_id))
    wait(lambda: core.errors() == ["cast_no_device"] * 2)  # LoadFiles, then PlayItem
    again = boot(tmp_path, db, cores)
    again.done()
    assert again.snap.queue.current_item_id == again.snap.queue.entries[1].item_id


@needs_ffmpeg
def test_play_while_reconnecting_still_refuses(tmp_path: Path, cores: list[PCore]) -> None:
    """A selected device that is offline is not replaced: the kept load must survive (M4.4)."""
    tempspace.configure(tmp_path / "temp")
    core = boot(tmp_path, None, cores)
    core.connect()
    core.play(media(FILM))
    core.on_loop(core.adapter.simulate_socket_loss)
    wait(lambda: core.snap.state is PlayerState.CONNECTING)
    core.send(Seek(1.0), PlayItem(core.snap.queue.entries[0].item_id))
    wait(lambda: "cast_not_connected" in core.errors())
    assert len(core.calls("connect")) == 1


@needs_ffmpeg
def test_every_load_and_seek_logs_the_time_to_the_first_playing(
    tmp_path: Path, cores: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    tempspace.configure(tmp_path / "temp")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    core = boot(tmp_path, None, cores)
    core.connect()
    core.play(media(FILM))
    wait(lambda: len(_timing(caplog)) == 1)
    (line,) = _timing(caplog)
    assert line.startswith("load generation ") and line.endswith(" s after the request")
    assert all(r.levelno == logging.INFO for r in caplog.records if "first PLAYING" in r.message)
    core.send(Seek(3.0))
    wait(lambda: len(_timing(caplog)) == 2)
    assert _timing(caplog)[1].startswith(("seek: first PLAYING", "load generation "))
    core.send(Pause())
    wait(lambda: core.snap.state is PlayerState.PAUSED)
    core.send(Seek(2.0))  # paused: the seek reaches no PLAYING, nothing is timed
    core.done()
    core.send(Play())
    wait(lambda: core.snap.state is PlayerState.PLAYING)
    core.done()
    assert len(_timing(caplog)) == 2


def test_a_paused_status_first_drops_the_clock() -> None:
    """The clock ends at the first PAUSED or IDLE: a later PLAYING (the user's Play) is not
    reported as the load's time."""
    from chromecastplaylist.core.cast_adapter import CastState, MediaStatus
    from chromecastplaylist.core.service import CoreService

    def status(state: CastState) -> MediaStatus:
        return MediaStatus(state, None, 1, 0.0, 10.0, "u", (), 1.0, True, 0.0)

    service = CoreService()
    service._playing_clock = ("load generation 1", 0.0, False)
    service._time_playing(status(CastState.BUFFERING))
    assert service._playing_clock is not None
    service._time_playing(status(CastState.PAUSED))
    assert service._playing_clock is None
    service._time_playing(status(CastState.PLAYING))  # nothing to report


async def test_a_seek_that_never_buffers_is_timed_to_its_first_playing(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tester D1: a seek PLAYING with no BUFFERING after it (a cached range) still ends the
    clock, after ``SEEK_ACK_WAIT_S``; a BUFFERING after it moves the end to the next PLAYING."""
    import asyncio

    from chromecastplaylist.core import service as service_module
    from chromecastplaylist.core.cast_adapter import CastState, MediaStatus

    def status(state: CastState) -> MediaStatus:
        return MediaStatus(state, None, 1, 0.0, 10.0, "u", (), 1.0, True, 0.0)

    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    monkeypatch.setattr(service_module, "SEEK_ACK_WAIT_S", 0.05)
    service = service_module.CoreService()
    service._playing_clock = ("seek", 0.0, False)
    service._time_playing(status(CastState.PLAYING))
    assert service._playing_clock is not None and not caplog.records  # maybe only the ack
    await asyncio.sleep(0.1)
    assert service._playing_clock is None
    assert caplog.records[0].message.startswith("seek: first PLAYING")
    caplog.clear()
    service._playing_clock = ("seek", 0.0, False)
    service._time_playing(status(CastState.PLAYING))  # the ack
    service._time_playing(status(CastState.BUFFERING))
    await asyncio.sleep(0.1)  # the ack's timer finds the clock moved on
    assert service._playing_clock is not None and not caplog.records
    service._time_playing(status(CastState.PLAYING))
    assert service._playing_clock is None and len(caplog.records) == 1


B, P, PAUSE = "BUFFERING", "PLAYING", "PAUSED"


# recorded Gen1 resume load (spike "M6.15.6 device re-check, part 1"): the first PLAYING, a
# re-buffer 0.4-0.5 s later, then the steady PLAYING
RESUME = (B, P, B, B, P)


async def _drive_load(
    states: tuple[str, ...], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, float]]:
    """Feed a load clock the statuses 20 ms apart; returns the (kind, seconds) lines logged."""
    import asyncio
    import re

    from chromecastplaylist.core import service as service_module
    from chromecastplaylist.core.cast_adapter import CastState, MediaStatus

    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    monkeypatch.setattr(service_module, "SEEK_ACK_WAIT_S", 0.1)
    service = service_module.CoreService()
    service._playing_clock = ("load generation 7", time.monotonic(), False)
    for state in states:
        await asyncio.sleep(0.02)
        status = MediaStatus(CastState[state], None, 1, 0.0, 10.0, "u", (), 1.0, True, 0.0)
        service._time_playing(status)
    await asyncio.sleep(0.3)
    lines = []
    for record in caplog.records:
        match = re.fullmatch(
            r"load generation 7: (first|steady) PLAYING (\d+\.\d\d) s after the request",
            record.getMessage(),
        )
        assert match is not None and record.levelno == logging.INFO
        lines.append((match[1], float(match[2])))
    return lines


async def test_a_resume_load_logs_its_first_and_its_steady_playing(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = await _drive_load(RESUME, caplog, monkeypatch)
    assert [kind for kind, _ in lines] == ["first", "steady"]
    (_, first), (_, steady) = lines
    # first PLAYING is the 2nd status, steady the 5th: about 3 x 20 ms later, not the wait later
    assert 0.04 <= steady - first < 0.1


async def test_a_load_that_never_rebuffers_is_steady_at_its_first_playing(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = await _drive_load((B, P, P), caplog, monkeypatch)
    assert [kind for kind, _ in lines] == ["first", "steady"]
    assert lines[0][1] == lines[1][1]


async def test_the_last_of_several_rebuffers_ends_the_steady_clock(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = await _drive_load((P, B, P, B, P), caplog, monkeypatch)
    assert [kind for kind, _ in lines] == ["first", "steady"]
    assert lines[1][1] - lines[0][1] >= 0.07  # the 5th status, not the 3rd


async def test_a_pause_before_steady_playback_logs_no_steady_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = await _drive_load((B, P, B, PAUSE, P), caplog, monkeypatch)
    assert [kind for kind, _ in lines] == ["first"]


async def test_a_new_request_in_the_steady_wait_drops_the_old_steady_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from chromecastplaylist.core import service as service_module
    from chromecastplaylist.core.cast_adapter import CastState, MediaStatus

    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    monkeypatch.setattr(service_module, "SEEK_ACK_WAIT_S", 0.05)
    service = service_module.CoreService()
    playing = MediaStatus(CastState.PLAYING, None, 1, 0.0, 10.0, "u", (), 1.0, True, 0.0)
    service._playing_clock = ("load generation 1", 0.0, False)
    service._time_playing(playing)
    service._playing_clock = ("seek", time.monotonic(), True)  # a seek replaces the clock
    await asyncio.sleep(0.15)
    assert [r.getMessage().split(" PLAYING")[0] for r in caplog.records] == [
        "load generation 1: first"
    ]


async def test_the_adapter_logs_the_receiver_launch_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.cast_adapter")
    cold = StandInCast(app_id=None)
    rig = make_rig(cold)
    await rig.adapter.connect(ADAPTER_DEVICE)
    await rig.adapter.load(LoadRequest(URL, "video/mp4"))
    assert cold.app_id == DMR_APP_ID
    await rig.adapter.load(LoadRequest(URL, "video/mp4"))  # a second load: the app runs
    await rig.adapter.disconnect()
    lines = [r.getMessage() for r in caplog.records if "receiver app" in r.getMessage()]
    assert len(lines) == 2
    assert lines[0].startswith("receiver app launched in ") and lines[0].endswith(" s")
    assert lines[1] == "receiver app already running"
    assert all(r.levelno == logging.INFO for r in caplog.records if "receiver app" in r.message)


@needs_ffmpeg
def test_a_takeover_in_the_steady_wait_logs_no_steady_line(
    tmp_path: Path,
    cores: list[PCore],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEF-1 (handoff 258): a release (takeover) ends the clock; the device's IDLE is stale."""
    from chromecastplaylist.core import service as service_module

    tempspace.configure(tmp_path / "temp")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    monkeypatch.setattr(service_module, "SEEK_ACK_WAIT_S", 0.3)
    core = boot(tmp_path, None, cores)
    core.connect()
    core.play(media(FILM))  # the fake: PLAYING at once, the steady timer is armed

    def kinds() -> list[str]:
        return [
            m.split(": ")[1].split()[0]
            for m in caplog.messages
            if "PLAYING" in m and "after the request" in m
        ]

    wait(lambda: kinds() == ["first"])
    core.on_loop(core.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in core.errors())
    time.sleep(0.9)
    assert kinds() == ["first"]
    assert core.service._playing_clock is None


# ---- from test_service_m615_tester.py ----------------------------------------------
# M6.15 tester: attempts to break the start-up connect, Play-while-disconnected and timing log.
#
# ``FakeCastAdapter`` and ``FakeDiscovery`` only; documentation addresses only.

__all__ = ["cores", "db"]  # fixtures re-used from helpers.service


def _gate_connect(core: PCore) -> asyncio.Event:
    """Make the fake's connect wait for the returned event (set it on the core loop)."""
    gate = asyncio.Event()
    real = core.adapter.connect

    async def slow(info: object, *, wait_s: float | None = None) -> None:
        await gate.wait()
        await real(info, wait_s=wait_s)  # type: ignore[arg-type]

    core.adapter.connect = slow  # type: ignore[method-assign]
    return gate


def test_user_choice_during_a_slow_start_up_connect_wins(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last, other = device("Living Room"), device("Kitchen")
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores)
    seen(core, other)
    gate = core.on_loop(lambda: _gate_connect(core))
    core.discovery.announce(DiscoveryKind.ADDED, last)
    wait(lambda: core.service._auto_device is None)  # the start-up connect is running
    core.send(SelectDevice(other.uuid))  # queued behind it
    core.discovery.announce(DiscoveryKind.UPDATED, last)  # a repeat while it waits
    core.on_loop(gate.set)  # type: ignore[attr-defined]
    wait(lambda: core.snap.devices.selected == other.uuid)
    core.done()
    assert core.snap.devices.selected == other.uuid
    assert [c[1] for c in core.calls("connect")] == [last.uuid, other.uuid]
    assert stored_last(db) == other.uuid
    assert core.errors() == []


def test_removed_then_added_before_handling_connects_once(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device()
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores)

    def flap() -> None:  # all three reports before the worker runs
        for kind in (DiscoveryKind.ADDED, DiscoveryKind.REMOVED, DiscoveryKind.ADDED):
            core.discovery.announce(kind, last)

    core.on_loop(flap)
    wait(lambda: core.snap.devices.selected == last.uuid)
    core.done()
    assert core.calls("connect") == [("connect", last.uuid)]
    assert core.errors() == []


def test_turning_the_setting_on_after_start_never_connects(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device()
    boot(tmp_path, db, cores).connect(last)
    core = boot(tmp_path, db, cores, settings=Settings(connect_last_device=False))
    core.send(UpdateSettings(connect_last_device=True))
    core.done()
    seen(core, last)
    core.done()
    assert core.snap.devices.selected is None and core.calls("connect") == []


@pytest.mark.parametrize("junk", [b"\x00blob", "x" * 5000, "not-a-known-uuid", 42, ""], ids=repr)
def test_a_junk_last_device_row_neither_crashes_nor_connects(
    tmp_path: Path, db: Path, cores: list[PCore], junk: object
) -> None:
    last = device()
    boot(tmp_path, db, cores).connect(last)
    cores[-1].service.shutdown()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE settings SET value = ? WHERE key = 'last_device'", (junk,))
    core = boot(tmp_path, db, cores)
    seen(core, last, device("Kitchen"))
    core.done()
    assert core.snap.devices.selected is None and core.calls("connect") == []
    assert core.snap.state is PlayerState.DISCONNECTED
    assert core.errors() == []


@needs_ffmpeg
def test_play_after_a_failed_start_up_connect_tries_again_and_reports(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device()
    first = boot(tmp_path, db, cores)
    first.connect(last)
    first.play(media(FILM))
    first.send(Stop())
    first.done()
    core = boot(tmp_path, db, cores)
    core.adapter.connect_error = CastConnectError("could not connect to the device")
    wait(lambda: bool(core.snap.queue.entries))
    seen(core, last)
    wait(lambda: len(core.calls("connect")) == 1)
    core.done()
    assert core.errors() == []
    core.send(PlayItem(core.snap.queue.entries[0].item_id, resume=True))
    wait(lambda: core.errors() == ["cast_connect_failed"])
    assert len(core.calls("connect")) == 2 and core.adapter.loads == []
    # the banner: nothing selected, so "Choose device" (Retry needs a selected device)
    actions = error_actions("cast_connect_failed", None, core.snap.devices.selected)
    assert [a.intent for a in actions] == [Target.CHOOSE_DEVICE]
    # the device comes back: the next Play connects and plays
    core.adapter.connect_error = None
    core.send(Play())
    wait(lambda: core.snap.state is PlayerState.PLAYING and len(core.adapter.loads) == 1)
    assert core.snap.devices.selected == last.uuid


def test_cast_no_device_banner_offers_choose_device() -> None:
    assert [a.intent for a in error_actions("cast_no_device", "i", None)] == [Target.CHOOSE_DEVICE]


@needs_ffmpeg
def test_play_during_a_takeover_keeps_the_selected_device(
    tmp_path: Path, cores: list[PCore]
) -> None:
    tempspace.configure(tmp_path / "temp")
    core = boot(tmp_path, None, cores)
    other = device("Kitchen")
    seen(core, other)
    first = core.connect()
    core.play(media(FILM))
    core.on_loop(core.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in core.errors())
    core.send(Play())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert core.snap.devices.selected == first.uuid
    assert core.calls("connect") == [("connect", first.uuid)]


@needs_ffmpeg
def test_a_failed_load_logs_no_playing_line_and_the_next_load_starts_fresh(
    tmp_path: Path, cores: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    tempspace.configure(tmp_path / "temp")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    core = boot(tmp_path, None, cores)
    core.connect()
    adapter = core.adapter
    real = adapter.load

    async def failing(request: LoadRequest) -> None:  # BUFFERING only, then LOAD_FAILED + IDLE
        emit = adapter.emit
        adapter.emit = lambda e: None if getattr(e, "state", None) is CastState.PLAYING else emit(e)  # type: ignore[method-assign]
        try:
            await real(request)
        finally:
            adapter.emit = emit  # type: ignore[method-assign]
        adapter.simulate_load_failed()

    adapter.load = failing  # type: ignore[method-assign]
    core.send(LoadFiles((media(FILM),)))
    wait(lambda: len(adapter.loads) == 1)
    wait(lambda: core.service._playing_clock is None)
    core.done()
    assert _timing(caplog) == []
    assert core.service._playing_clock is None
    adapter.load = real  # type: ignore[method-assign]
    core.send(PlayItem(core.snap.queue.entries[0].item_id))
    wait(lambda: len(_timing(caplog)) == 1)
    (line,) = _timing(caplog)
    seconds = float(re.search(r"([0-9.]+) s after", line).group(1))  # type: ignore[union-attr]
    assert seconds < 5.0


@needs_ffmpeg
def test_a_paused_reload_logs_nothing(
    tmp_path: Path, cores: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    tempspace.configure(tmp_path / "temp")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    core = boot(tmp_path, None, cores)
    core.connect()
    core.play(media(FILM))
    wait(lambda: len(_timing(caplog)) == 1)
    core.send(Pause())
    wait(lambda: core.snap.state is PlayerState.PAUSED)
    core.send(Reload())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PAUSED)
    core.done()
    assert core.service._playing_clock is None
    core.send(Play())
    wait(lambda: core.snap.state is PlayerState.PLAYING)
    core.done()
    assert len(_timing(caplog)) == 1


@needs_ffmpeg
def test_m615_info_lines_hold_no_path_url_token_or_address(
    tmp_path: Path, db: Path, cores: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    last = device()
    first = boot(tmp_path, db, cores)
    first.connect(last)
    first.play(media(FILM))
    first.send(Stop())
    first.done()
    caplog.set_level(logging.INFO, logger="chromecastplaylist")
    core = boot(tmp_path, db, cores)
    wait(lambda: bool(core.snap.queue.entries))
    seen(core, last)
    wait(lambda: core.snap.devices.selected == last.uuid)
    core.send(PlayItem(core.snap.queue.entries[0].item_id, resume=True))
    wait(lambda: len(_timing(caplog)) == 1)
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.INFO
        and re.search(r"last used device|first PLAYING|receiver app|play: connecting", r.msg)
    ]
    assert any("connecting to the last used device" in x for x in lines)
    for line in lines:
        assert "/" not in line and "http" not in line and last.uuid not in line, line
        assert not re.search(r"\d+\.\d+\.\d+\.\d+", line), line


@pytest.mark.parametrize("value", ['"yes"', "1", "[]"])
def test_a_wrong_type_in_the_settings_file_is_config_unparsable(tmp_path: Path, value: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"[playback]\nconnect_last_device = {value}\n")
    with pytest.raises(ConfigError) as info:
        load_settings(path)
    assert info.value.code == "config_unparsable"


def test_an_old_settings_file_without_the_key_loads_the_default(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[playback]\nresume_on_play = false\n")
    loaded = load_settings(path).settings
    assert loaded.connect_last_device is True and loaded.resume_on_play is False


@needs_ffmpeg
def test_a_native_seek_is_timed_to_the_playing_after_its_buffering(
    tmp_path: Path, cores: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    tempspace.configure(tmp_path / "temp")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    core = boot(tmp_path, None, cores)
    core.connect()
    core.play(media("container_mp4_faststart.mp4"))
    wait(lambda: len(_timing(caplog)) == 1)
    adapter = core.adapter
    real = adapter.seek

    async def gen1_seek(position: float) -> None:  # the device's order of statuses
        await real(position)  # PLAYING at the new position, at once
        adapter.state = CastState.BUFFERING
        adapter.emit(adapter._media())
        await asyncio.sleep(0.3)
        adapter.state = CastState.PLAYING
        adapter.emit(adapter._media())

    adapter.seek = gen1_seek  # type: ignore[method-assign]
    core.send(Seek(5.0))
    wait(lambda: len(_timing(caplog)) == 2)
    core.done()
    line = _timing(caplog)[1]
    assert line.startswith("seek: first PLAYING"), line
    seconds = float(re.search(r"([0-9.]+) s after", line).group(1))  # type: ignore[union-attr]
    assert seconds >= 0.3, line


# ---- from test_service_m615_fix_tester.py ------------------------------------------
# M6.15 fix round 1 tester: attempts to break the D1 (seek ack) and D2 (memory write) fixes.
#
# ``FakeCastAdapter`` and ``FakeDiscovery`` only.


WAIT = 0.05


def _status_m615_fix(state: CastState) -> MediaStatus:
    return MediaStatus(state, None, 1, 0.0, 10.0, "u", (), 1.0, True, 0.0)


@pytest.fixture
def svc(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> service_module.CoreService:
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    monkeypatch.setattr(service_module, "SEEK_ACK_WAIT_S", WAIT)
    return service_module.CoreService()


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "first PLAYING" in r.getMessage()]


def _feed(service: service_module.CoreService, *states: CastState) -> None:
    for state in states:
        service._time_playing(_status_m615_fix(state))


async def test_a_second_seek_in_the_ack_window_logs_only_its_own_line(
    svc: service_module.CoreService, caplog: pytest.LogCaptureFixture
) -> None:
    svc._playing_clock = ("seek", 0.0, False)
    _feed(svc, CastState.PLAYING)  # ack of seek 1
    svc._playing_clock = ("seek", time.monotonic(), False)  # seek 2 replaces the clock
    _feed(svc, CastState.PLAYING, CastState.BUFFERING)  # ack of seek 2, then its buffering
    await asyncio.sleep(WAIT * 3)  # both ack timers run and find the clock moved on
    assert _lines(caplog) == []
    _feed(svc, CastState.PLAYING)
    (line,) = _lines(caplog)
    assert line.startswith("seek: first PLAYING")
    assert float(line.split()[3]) < 1.0  # timed from seek 2, not from seek 1 at 0.0


async def test_pause_right_after_a_seek_ack_logs_nothing(
    svc: service_module.CoreService, caplog: pytest.LogCaptureFixture
) -> None:
    svc._playing_clock = ("seek", 0.0, False)
    _feed(svc, CastState.PLAYING, CastState.PAUSED)
    await asyncio.sleep(WAIT * 3)
    _feed(svc, CastState.PLAYING)  # the user's Play later
    await asyncio.sleep(WAIT * 3)
    assert _lines(caplog) == [] and svc._playing_clock is None


async def test_a_load_right_after_a_seek_ack_leaves_no_stale_seek_line(
    svc: service_module.CoreService, caplog: pytest.LogCaptureFixture
) -> None:
    svc._playing_clock = ("seek", 0.0, False)
    _feed(svc, CastState.PLAYING)  # the ack
    svc._playing_clock = ("load generation 2", time.monotonic(), False)  # a reload starts
    await asyncio.sleep(WAIT * 3)
    assert _lines(caplog) == []
    _feed(svc, CastState.BUFFERING, CastState.PLAYING)
    assert [x.split(":")[0] for x in _lines(caplog)] == ["load generation 2"]


async def test_repeated_acks_without_buffering_log_once(
    svc: service_module.CoreService, caplog: pytest.LogCaptureFixture
) -> None:
    svc._playing_clock = ("seek", 0.0, False)
    _feed(svc, CastState.PLAYING, CastState.PLAYING, CastState.PLAYING)  # three timers
    await asyncio.sleep(WAIT * 3)
    assert len(_lines(caplog)) == 1 and svc._playing_clock is None


async def test_repeated_acks_then_buffering_log_once_at_the_real_playing(
    svc: service_module.CoreService, caplog: pytest.LogCaptureFixture
) -> None:
    svc._playing_clock = ("seek", 0.0, False)
    _feed(svc, CastState.PLAYING, CastState.PLAYING, CastState.BUFFERING)
    await asyncio.sleep(WAIT * 3)
    assert _lines(caplog) == []
    _feed(svc, CastState.PLAYING, CastState.PLAYING)  # a later steady status logs no more
    await asyncio.sleep(WAIT * 3)
    assert len(_lines(caplog)) == 1


async def test_idle_after_a_seek_ack_logs_nothing(
    svc: service_module.CoreService, caplog: pytest.LogCaptureFixture
) -> None:
    svc._playing_clock = ("seek", 0.0, False)
    _feed(svc, CastState.PLAYING, CastState.UNKNOWN, CastState.IDLE)
    await asyncio.sleep(WAIT * 3)
    assert _lines(caplog) == [] and svc._playing_clock is None


async def test_a_load_clock_logs_its_first_playing_at_once(
    svc: service_module.CoreService, caplog: pytest.LogCaptureFixture
) -> None:
    """The ack rule is for seeks only: a load with no BUFFERING still logs at once."""
    svc._playing_clock = ("load generation 1", 0.0, False)
    _feed(svc, CastState.PLAYING)
    assert len(_lines(caplog)) == 1
    assert svc._playing_clock is not None  # M6.15.5: the clock goes on to the steady PLAYING


@needs_ffmpeg
def test_a_failed_connect_on_play_remembers_the_item_and_reports_connect_failed(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    last = device()
    first = boot(tmp_path, db, cores)
    first.connect(last)
    first.play(media(FILM), media("container_mp4_faststart.mp4"))
    first.send(Stop())
    first.done()
    core = boot(tmp_path, db, cores)
    core.adapter.connect_error = CastConnectError("could not connect to the device")
    wait(lambda: len(core.snap.queue.entries) == 2)
    seen(core, last)
    wait(lambda: len(core.calls("connect")) == 1)  # the quiet start-up attempt
    core.done()
    core.send(PlayItem(core.snap.queue.entries[1].item_id))
    wait(lambda: core.errors() == ["cast_connect_failed"])
    core.done()
    assert core.adapter.loads == []
    again = boot(tmp_path, db, cores)
    wait(lambda: len(again.snap.queue.entries) == 2)
    again.done()
    assert (
        again.snap.queue.current_item_id == again.snap.queue.entries[1].item_id
    )  # ids are per run


@needs_ffmpeg
def test_store_error_and_no_device_reports_both(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    from typing import Any

    from chromecastplaylist.core.errors import StoreError

    core = boot(tmp_path, db, cores)
    core.send(LoadFiles((media(FILM), media("container_mp4_faststart.mp4"))))
    core.done()
    service = core.service
    assert service._store is not None and service._active is not None
    before = service._playlists[service._active]

    async def broken(_fn: Any) -> Any:
        raise StoreError("disk gone")

    service._store.run = broken  # type: ignore[method-assign]
    core.send(PlayItem(core.snap.queue.entries[1].item_id))
    core.done()
    assert core.errors()[-2:] == ["store_error", "cast_no_device"]
    assert service._playlists[service._active] == before


@needs_ffmpeg
def test_play_of_the_remembered_item_with_resume_off_and_no_device_keeps_the_position(
    tmp_path: Path, db: Path, cores: list[PCore]
) -> None:
    """``remember=False`` (Play of the remembered item, resume on play off): nothing written."""
    first = boot(tmp_path, db, cores)
    first.send(LoadFiles((media(FILM), media("container_mp4_faststart.mp4"))))
    first.done()
    service = first.service
    assert service._active is not None
    pl = service._playlists[service._active]
    item = first.snap.queue.entries[1].item_id
    first.send(PlayItem(item))  # current and remembered, at 0 (no device)
    first.done()
    first.on_loop(lambda: asyncio.ensure_future(service._remember(item, 7.0)))
    wait(lambda: service._playlists[service._active].remembered_at == 7.0)  # type: ignore[index]
    core = boot(tmp_path, db, cores)
    core.send(UpdateSettings(resume_on_play=False))
    core.done()
    store = core.service._store
    assert store is not None
    writes: list[object] = []
    real = store.run

    async def spy(fn: object) -> object:
        writes.append(fn)
        return await real(fn)  # type: ignore[arg-type]

    store.run = spy  # type: ignore[method-assign]
    core.send(Play())
    wait(lambda: "cast_no_device" in core.errors())
    core.done()
    assert not any("save_memory" in repr(w) for w in writes), writes
    mem = core.service._playlists[core.service._active]  # type: ignore[index]
    assert mem.remembered == core.snap.queue.entries[1].item_id  # ids are per run
    assert mem.remembered_at == 7.0 and pl.playlist_id == mem.playlist_id


# ---- from test_service_m6155_tester.py ---------------------------------------------
# M6.15.5 tester: attempts to break the steady-playback timing line through the real actor loop.
#
# ``FakeCastAdapter`` and ``FakeDiscovery`` only; documentation addresses only.


WAIT_M6155 = 0.3  # SEEK_ACK_WAIT_S for these tests


DIRECT = "container_mp4_faststart.mp4"


LINE = re.compile(
    r"(load generation \d+|seek): (first|steady) PLAYING (\d+\.\d\d) s after the request"
)


def _lines_m6155(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, float]]:
    out = []
    for record in caplog.records:
        match = LINE.fullmatch(record.getMessage())
        if match:
            assert record.levelno == logging.INFO
            out.append((match[1], match[2], float(match[3])))
    return out


def _kinds(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [(what, kind) for what, kind, _ in _lines_m6155(caplog)]


def _settle_m6155() -> None:
    time.sleep(WAIT_M6155 * 3)


@pytest.fixture
def core(
    tmp_path: Path,
    cores: list[PCore],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> PCore:
    tempspace.configure(tmp_path / "temp")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    monkeypatch.setattr(service_module, "SEEK_ACK_WAIT_S", WAIT_M6155)
    harness = boot(tmp_path, None, cores)
    harness.connect()
    return harness


def _gen1_load(core: PCore, rebuffer_s: float = 0.1) -> None:
    """Make the fake send the recorded Gen1 load order: BUFFERING, PLAYING, BUFFERING, PLAYING."""
    adapter = core.adapter
    real = adapter.load

    async def gen1(request: LoadRequest) -> None:
        await real(request)  # the fake's own statuses, ending in PLAYING (the first PLAYING)
        if not request.autoplay:
            return
        await asyncio.sleep(rebuffer_s)
        adapter.state = CastState.BUFFERING
        adapter.emit(adapter._media())
        await asyncio.sleep(rebuffer_s)
        adapter.state = CastState.PLAYING
        adapter.emit(adapter._media())

    adapter.load = gen1  # type: ignore[method-assign]


def _generation(what: str) -> int:
    return int(what.rsplit(" ", 1)[1])


@needs_ffmpeg
@pytest.mark.parametrize("name", [DIRECT, FILM], ids=["direct", "transcoded"])
def test_a_load_logs_first_then_steady_through_the_actor_loop(
    core: PCore, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    _gen1_load(core)
    core.play(media(name))
    wait(lambda: len(_lines_m6155(caplog)) == 2)
    _settle_m6155()
    (what, kind1, first), (what2, kind2, steady) = _lines_m6155(caplog)
    assert what == what2 and what.startswith("load generation ")
    assert (kind1, kind2) == ("first", "steady")
    assert 0.15 <= steady - first < WAIT_M6155  # the PLAYING after the re-buffer, not the wait


@needs_ffmpeg
def test_stop_in_the_steady_wait_logs_no_steady_line(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    core.play(media(DIRECT))  # the fake: PLAYING at once, the steady timer is armed
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    _settle_m6155()
    assert [k for _, k in _kinds(caplog)] == ["first"]
    assert core.service._playing_clock is None


@needs_ffmpeg
def test_pause_in_the_steady_wait_logs_no_steady_line(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    core.send(Pause())
    wait(lambda: core.snap.state is PlayerState.PAUSED)
    _settle_m6155()
    assert [k for _, k in _kinds(caplog)] == ["first"]


@needs_ffmpeg
def test_a_new_load_in_the_steady_wait_drops_the_old_generation(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    core.send(LoadFiles((media(FILM),)))  # inside the 0.3 s wait of the first load
    wait(lambda: len(core.adapter.loads) == 2)
    _settle_m6155()
    wait(lambda: len(_lines_m6155(caplog)) >= 3)
    _settle_m6155()
    lines = _lines_m6155(caplog)
    old = lines[0][0]
    assert [(w == old, k) for w, k, _ in lines] == [
        (True, "first"),
        (False, "first"),
        (False, "steady"),
    ]
    assert _generation(lines[1][0]) > _generation(old)


@needs_ffmpeg
def test_a_seek_in_the_steady_wait_logs_the_seek_and_no_steady_line(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    core.send(Seek(5.0))
    wait(lambda: len(_lines_m6155(caplog)) == 2)
    _settle_m6155()
    assert [k for _, k in _kinds(caplog)] == ["first", "first"]
    assert _kinds(caplog)[1][0] == "seek"


@needs_ffmpeg
def test_shutdown_with_a_steady_timer_pending_is_clean(
    tmp_path: Path, cores: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    tempspace.configure(tmp_path / "temp")
    core = boot(tmp_path, None, cores)
    core.connect()
    core.play(media(DIRECT))  # the real 2.0 s wait: still pending at shutdown
    wait(lambda: core.snap.state is PlayerState.PLAYING)
    core.service.shutdown()
    cores.clear()
    time.sleep(0.1)
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@needs_ffmpeg
def test_the_steady_line_holds_no_path_url_or_id(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 2)
    (line,) = [r.getMessage() for r in caplog.records if "steady PLAYING" in r.getMessage()]
    assert LINE.fullmatch(line) and "/" not in line and "http" not in line


@needs_ffmpeg
def test_stop_in_a_seek_ack_wait_logs_no_seek_line(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    """Same root as the steady case: the IDLE after Stop is stale, so it never ends the clock."""
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    _settle_m6155()  # the load's steady line
    core.send(Seek(5.0))  # the fake acks with PLAYING at once: the seek's ack timer is armed
    wait(lambda: bool(core.calls("seek")))
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    _settle_m6155()
    assert [w for w, _ in _kinds(caplog)].count("seek") == 0


def _late_idle(core: PCore) -> None:
    """The device's IDLE after our STOP arrives after we disconnect: the fake sends none."""

    async def stop() -> None:
        core.adapter.calls.append(("stop",))

    core.adapter.stop = stop  # type: ignore[method-assign]


@needs_ffmpeg
def test_disconnect_in_the_steady_wait_logs_no_steady_line(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    """``_release_device`` (SelectDevice(None)) ends the clock at once, not the timer."""
    _late_idle(core)
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    core.send(SelectDevice(None))
    wait(lambda: core.snap.state is PlayerState.DISCONNECTED)
    assert core.service._playing_clock is None  # cleared before the 0.3 s timer fires
    _settle_m6155()
    assert [k for _, k in _kinds(caplog)] == ["first"]


@needs_ffmpeg
def test_another_device_in_the_steady_wait_logs_no_steady_line(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    _late_idle(core)
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    other = device("Bedroom")
    core.discovery.announce(DiscoveryKind.ADDED, other)
    wait(lambda: len(core.snap.devices.available) == 2)
    core.send(SelectDevice(other.uuid))
    wait(lambda: core.snap.devices.selected == other.uuid)
    assert core.service._playing_clock is None
    _settle_m6155()
    assert [k for _, k in _kinds(caplog)] == ["first"]


@needs_ffmpeg
def test_disconnect_in_a_seek_ack_wait_logs_no_seek_line(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    _settle_m6155()  # the load's steady line
    core.send(Seek(5.0))
    wait(lambda: bool(core.calls("seek")))
    _late_idle(core)
    core.send(SelectDevice(None))
    wait(lambda: core.snap.state is PlayerState.DISCONNECTED)
    _settle_m6155()
    assert [w for w, _ in _kinds(caplog)].count("seek") == 0


@needs_ffmpeg
def test_device_lost_in_the_steady_wait_logs_no_steady_line(
    tmp_path: Path,
    cores: list[PCore],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Socket loss, then ``keep_load`` runs out inside the wait: ``_release(device_lost)``."""
    tempspace.configure(tmp_path / "temp")
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    monkeypatch.setattr(service_module, "SEEK_ACK_WAIT_S", 1.0)
    harness = boot(tmp_path, None, cores)
    harness.service._reconnect_policy = dataclasses.replace(
        harness.service._reconnect_policy, keep_load=0.05
    )
    harness.connect()
    harness.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    harness.on_loop(harness.adapter.simulate_socket_loss)
    wait(lambda: any("load released (cast_device_lost)" in m for m in caplog.messages), 5.0)
    assert harness.service._playing_clock is None
    time.sleep(1.5)
    assert [k for _, k in _kinds(caplog)] == ["first"]


@needs_ffmpeg
def test_stop_then_an_immediate_new_load_logs_first_and_steady(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    """The clock cleared by Stop is set again by the next load, inside the old wait."""
    core.play(media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    core.send(Stop(), LoadFiles((media(DIRECT),)))  # both inside the 0.3 s wait
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    wait(lambda: len(_lines_m6155(caplog)) == 3)
    _settle_m6155()
    lines = _lines_m6155(caplog)
    assert [k for _, k, _ in lines] == ["first", "first", "steady"]
    assert lines[1][0] == lines[2][0] and _generation(lines[1][0]) > _generation(lines[0][0])


@needs_ffmpeg
def test_auto_advance_in_the_steady_wait_times_the_next_item(
    core: PCore, caplog: pytest.LogCaptureFixture
) -> None:
    core.play(media(DIRECT), media(DIRECT))
    wait(lambda: len(_lines_m6155(caplog)) == 1)
    core.on_loop(core.adapter.simulate_end_of_media)
    wait(lambda: len(core.adapter.loads) == 2)
    wait(lambda: len(_lines_m6155(caplog)) == 3)
    _settle_m6155()
    lines = _lines_m6155(caplog)
    assert [k for _, k, _ in lines] == ["first", "first", "steady"]
    assert _generation(lines[1][0]) > _generation(lines[0][0]) and lines[1][0] == lines[2][0]


# ---- from test_service_m68.py ------------------------------------------------------
# M6.8: manual device entry and per-device profile override through commands.
#
# ``FakeCastAdapter`` and ``FakeDiscovery`` only; documentation addresses (192.0.2.0/24,
# 2001:db8::/32) only.


@pytest.fixture
def core_m68(tmp_path: Path) -> Iterator[Core]:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    yield harness
    harness.service.shutdown()


def _flush(core_m68: Core) -> None:
    core_m68.service.flush()  # every queued command has run


def test_add_manual_device_reaches_discovery_in_canonical_form(core_m68: Core) -> None:
    core_m68.send(AddManualDevice(" 192.0.2.10 "), AddManualDevice("::ffff:192.0.2.11"))
    core_m68.send(AddManualDevice("192.0.2.10"))  # already known: not added twice
    wait(lambda: core_m68.discovery.hosts == ["192.0.2.10", "192.0.2.11"])
    _flush(core_m68)
    assert core_m68.discovery.hosts == ["192.0.2.10", "192.0.2.11"]
    assert core_m68.errors() == []


@pytest.mark.parametrize(
    "host",
    [
        "",
        "living-room.local",
        "192.0.2.10:8009",
        "0.0.0.0",  # noqa: S104 - refused, never bound
        "224.0.0.1",
        "fe80::1%eth0",
        "/etc",
    ],
)
def test_bad_manual_host_reports_its_code(core_m68: Core, host: str) -> None:
    core_m68.send(AddManualDevice(host))
    wait(lambda: core_m68.errors() == ["manual_host_invalid"])
    assert core_m68.discovery.hosts == []


def test_profile_override_shows_in_the_snapshot_and_clears(core_m68: Core) -> None:
    info = core_m68.connect()
    assert core_m68.snap.devices.available[0].profile_override is None
    core_m68.send(SetProfileOverride(info.uuid, "ULTRA"))
    wait(lambda: core_m68.snap.devices.available[0].profile_override == "ultra")
    assert core_m68.service._device is not None
    assert core_m68.service._device.profile.id == "ultra"  # the next plan uses it
    assert core_m68.service._device.info == info
    core_m68.send(SetProfileOverride(info.uuid, None))
    wait(lambda: core_m68.snap.devices.available[0].profile_override is None)
    assert core_m68.service._device.profile.id == "gen1_2"
    assert core_m68.errors() == []


def test_override_of_a_device_not_in_use_leaves_the_selection(core_m68: Core) -> None:
    used = core_m68.connect()
    other = device("Bedroom")
    core_m68.discovery.announce(DiscoveryKind.ADDED, other)
    wait(lambda: len(core_m68.snap.devices.available) == 2)
    core_m68.send(SetProfileOverride(other.uuid, "google_tv_4k"))
    wait(
        lambda: (
            {d.uuid: d.profile_override for d in core_m68.snap.devices.available}
            == {used.uuid: None, other.uuid: "google_tv_4k"}
        )
    )
    assert core_m68.service._device is not None and core_m68.service._device.uuid == used.uuid
    assert core_m68.service._device.profile.id == "gen1_2"


def test_override_survives_a_rediscovery(core_m68: Core) -> None:
    info = core_m68.connect()
    core_m68.send(SetProfileOverride(info.uuid, "gen3"))
    wait(lambda: core_m68.snap.devices.available[0].profile_override == "gen3")
    core_m68.discovery.announce(DiscoveryKind.UPDATED, info)
    _flush(core_m68)
    assert core_m68.snap.devices.available[0].profile_override == "gen3"


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda uuid: SetProfileOverride(uuid, "no_such_profile"), "unknown_profile"),
        (lambda _uuid: SetProfileOverride("no-such-device", "gen3"), "device_not_found"),
    ],
)
def test_bad_override_reports_its_code_and_changes_nothing(
    core_m68: Core, make: object, code: str
) -> None:
    info = core_m68.connect()
    before = core_m68.snap.devices
    core_m68.send(make(info.uuid))  # type: ignore[operator]
    wait(lambda: core_m68.errors() == [code])
    assert core_m68.snap.devices == before


def test_devices_section_lists_profiles_from_the_start(core_m68: Core) -> None:
    assert [p.id for p in core_m68.snap.devices.profiles] == list(PROFILES)
    core_m68.connect()
    changed = [e for e in core_m68.events if isinstance(e, DevicesChanged)]
    assert changed and all(e.devices.profiles == core_m68.snap.devices.profiles for e in changed)
    assert not [e for e in core_m68.events if isinstance(e, ErrorOccurred)]


@pytest.mark.parametrize("host", ["1" * 100_000, "192.0.2.1\x00", "http://192.0.2.1/"])
def test_hostile_manual_hosts_are_refused_and_never_echoed(core_m68: Core, host: str) -> None:
    core_m68.send(AddManualDevice(host))
    wait(lambda: core_m68.errors() == ["manual_host_invalid"])
    assert core_m68.discovery.hosts == []
    assert "192.0.2" not in repr(core_m68.snap.to_dict())


def test_manual_host_only_in_the_manual_list_of_the_snapshot(core_m68: Core) -> None:
    # M6.8.3: the entered address is listed (to show offline and to remove it), nowhere else
    core_m68.send(AddManualDevice("192.0.2.77"))
    wait(lambda: core_m68.discovery.hosts == ["192.0.2.77"])
    _flush(core_m68)
    snap = core_m68.snap.to_dict()
    assert snap["devices"]["manual"] == [{"host": "192.0.2.77", "uuid": None}]
    snap["devices"].pop("manual")
    assert "192.0.2.77" not in repr(snap)


def test_padded_profile_id_shows_as_the_canonical_id_and_blank_clears(core_m68: Core) -> None:
    info = core_m68.connect()
    core_m68.send(SetProfileOverride(info.uuid, " Gen3 "))
    wait(lambda: core_m68.snap.devices.available[0].profile_override == "gen3")
    core_m68.send(SetProfileOverride(info.uuid, "  "))  # blank = clear (manager rule)
    wait(lambda: core_m68.snap.devices.available[0].profile_override is None)
    assert core_m68.errors() == []


def test_clearing_without_an_override_is_harmless(core_m68: Core) -> None:
    info = core_m68.connect()
    core_m68.send(SetProfileOverride(info.uuid, None), SetProfileOverride(info.uuid, None))
    _flush(core_m68)
    assert core_m68.errors() == []
    assert core_m68.snap.devices.available[0].profile_override is None


def test_override_applies_again_after_remove_and_add(core_m68: Core) -> None:
    info = core_m68.connect()
    core_m68.send(SetProfileOverride(info.uuid, "ultra"))
    wait(lambda: core_m68.snap.devices.available[0].profile_override == "ultra")
    core_m68.discovery.announce(DiscoveryKind.REMOVED, info)
    wait(lambda: core_m68.snap.devices.available == ())
    core_m68.discovery.announce(DiscoveryKind.ADDED, info)
    wait(lambda: len(core_m68.snap.devices.available) == 1)
    assert core_m68.snap.devices.available[0].profile_override == "ultra"


# ---- from test_service_m683.py -----------------------------------------------------
# M6.8.3: manual device addresses and profile overrides are stored and restored at start.
#
# ``FakeCastAdapter`` and ``FakeDiscovery`` only; documentation addresses (192.0.2.0/24,
# 2001:db8::/32) only.


@pytest.fixture
def db_m683(tmp_path: Path) -> Path:
    tempspace.configure(tmp_path / "temp")
    return tmp_path / "lib.sqlite3"


@pytest.fixture
def run(tmp_path: Path, db_m683: Path) -> Iterator[list[PCore]]:
    """Start cores on the same database; every one is shut down at the end."""
    cores: list[PCore] = []
    yield cores
    for core in cores:
        core.service.shutdown()


def boot_m683(tmp_path: Path, db_m683: Path, cores: list[PCore]) -> PCore:
    if cores:
        cores[-1].service.shutdown()
    core = start(tmp_path, db_m683)
    cores.append(core)
    return core


def test_restart_restores_addresses_and_overrides(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    first = boot_m683(tmp_path, db_m683, run)
    info = first.connect()
    first.send(AddManualDevice("192.0.2.10"), AddManualDevice("2001:db8::5"))
    first.send(SetProfileOverride(info.uuid, " Gen3 "))
    first.done()
    assert first.errors() == []

    second = boot_m683(tmp_path, db_m683, run)
    assert second.discovery.hosts == ["192.0.2.10", "2001:db8::5"]
    assert second.snap.devices.manual == (ManualDevice("192.0.2.10"), ManualDevice("2001:db8::5"))
    second.discovery.announce(DiscoveryKind.ADDED, info)
    wait(lambda: len(second.snap.devices.available) == 1)
    assert second.snap.devices.available[0].profile_override == "gen3"
    assert second.errors() == []


def test_a_stored_address_that_does_not_answer_is_offline_not_an_error(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    boot_m683(tmp_path, db_m683, run).send(AddManualDevice("192.0.2.20"))
    run[-1].done()
    core = boot_m683(tmp_path, db_m683, run)
    assert core.snap.devices.manual == (ManualDevice("192.0.2.20", None),)  # offline
    core.done()
    assert core.errors() == []
    here = dataclasses.replace(device("Kitchen"), host="192.0.2.20")
    core.discovery.announce(DiscoveryKind.ADDED, here)
    wait(lambda: core.snap.devices.manual == (ManualDevice("192.0.2.20", here.uuid),))
    core.discovery.announce(DiscoveryKind.REMOVED, here)
    wait(lambda: core.snap.devices.manual == (ManualDevice("192.0.2.20", None),))


def test_remove_forgets_the_address_now_and_after_a_restart(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    core = boot_m683(tmp_path, db_m683, run)
    core.send(AddManualDevice("192.0.2.30"), AddManualDevice("192.0.2.31"))
    core.send(RemoveManualDevice(" 192.0.2.30 "))
    core.send(RemoveManualDevice("192.0.2.99"))  # not in the list: no-op
    core.done()
    assert core.errors() == []
    assert core.discovery.hosts == ["192.0.2.31"]
    assert core.snap.devices.manual == (ManualDevice("192.0.2.31"),)
    again = boot_m683(tmp_path, db_m683, run)
    assert again.discovery.hosts == ["192.0.2.31"]


def test_remove_of_a_bad_address_reports_its_code(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    core = boot_m683(tmp_path, db_m683, run)
    core.send(RemoveManualDevice("living-room.local"))
    wait(lambda: core.errors() == ["manual_host_invalid"])


def test_cleared_override_is_not_restored(tmp_path: Path, db_m683: Path, run: list[PCore]) -> None:
    first = boot_m683(tmp_path, db_m683, run)
    info = first.connect()
    first.send(SetProfileOverride(info.uuid, "ultra"), SetProfileOverride(info.uuid, None))
    first.done()
    second = boot_m683(tmp_path, db_m683, run)
    second.discovery.announce(DiscoveryKind.ADDED, info)
    wait(lambda: len(second.snap.devices.available) == 1)
    assert second.snap.devices.available[0].profile_override is None


def test_the_address_list_is_bounded(tmp_path: Path, db_m683: Path, run: list[PCore]) -> None:
    core = boot_m683(tmp_path, db_m683, run)
    core.send(*(AddManualDevice(f"192.0.2.{n}") for n in range(1, MAX_MANUAL_HOSTS + 1)))
    core.send(AddManualDevice("192.0.2.1"))  # already in the full list: still fine
    core.done()
    assert core.errors() == []
    core.send(AddManualDevice("192.0.2.200"))
    wait(lambda: core.errors() == ["manual_host_invalid"])
    assert len(core.snap.devices.manual) == MAX_MANUAL_HOSTS
    assert len(boot_m683(tmp_path, db_m683, run).discovery.hosts) == MAX_MANUAL_HOSTS


def test_corrupt_or_hostile_stored_values_are_ignored_with_a_log_line(
    tmp_path: Path, db_m683: Path, run: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    good = device("Den")
    boot_m683(tmp_path, db_m683, run).send(AddManualDevice("192.0.2.40"))
    run[-1].done()
    run[-1].service.shutdown()
    run.clear()
    conn = sqlite3.connect(db_m683)
    with conn:
        bad_hosts: list[object] = [
            "living-room.local",
            "0.0.0.0",  # noqa: S104 - refused, never bound
            "fe80::1%eth0",
            "1" * 100_000,
            "192.0.2.1\x00",
            42,
            b"192.0.2.41",
            None,
        ]
        for value in bad_hosts:
            conn.execute("INSERT INTO manual_device (host) VALUES (?)", (value,))
        rows: list[tuple[object, object]] = [
            (good.uuid, "GEN3"),
            ("bad-1", "no_such_profile"),
            ("bad-2", None),
            ("bad-3", 7),
            ("", "gen3"),
            (b"blob-uuid", "gen3"),  # an int would become text (TEXT affinity)
            ("x" * 10_000, "gen3"),
        ]
        conn.executemany("INSERT INTO device_override (device_uuid, profile) VALUES (?, ?)", rows)
    conn.close()

    caplog.set_level(logging.WARNING, logger="chromecastplaylist.core.device_manager")
    core = boot_m683(tmp_path, db_m683, run)
    assert core.discovery.hosts == ["192.0.2.40"]
    assert core.snap.devices.manual == (ManualDevice("192.0.2.40"),)
    warnings = [r.getMessage() for r in caplog.records]
    assert warnings.count("ignoring a stored manual device address that is not usable") == 8
    assert warnings.count("ignoring a stored profile override that is not usable") == 6
    assert not any("192.0.2" in w or "living-room" in w for w in warnings)  # no value logged
    core.discovery.announce(DiscoveryKind.ADDED, good)
    wait(lambda: len(core.snap.devices.available) == 1)
    assert core.snap.devices.available[0].profile_override == "gen3"
    assert core.errors() == []


def test_without_a_store_changes_live_in_memory(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, None)
    try:
        core.send(AddManualDevice("192.0.2.50"), RemoveManualDevice("192.0.2.50"))
        core.send(AddManualDevice("192.0.2.51"))
        core.done()
        assert core.errors() == []
        assert core.snap.devices.manual == (ManualDevice("192.0.2.51"),)
    finally:
        core.service.shutdown()


def _sql(db_m683: Path, *statements: str) -> None:
    conn = sqlite3.connect(db_m683)
    with conn:
        for s in statements:
            conn.execute(s)
    conn.close()


def test_store_write_failure_changes_nothing_and_reports_store_error(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    core = boot_m683(tmp_path, db_m683, run)
    info = core.connect()
    core.send(AddManualDevice("192.0.2.60"), SetProfileOverride(info.uuid, "gen3"))
    core.done()
    assert core.errors() == []
    _sql(
        db_m683,
        "CREATE TRIGGER no_ins BEFORE INSERT ON manual_device BEGIN SELECT RAISE(ABORT,'x'); END",
        "CREATE TRIGGER no_del BEFORE DELETE ON manual_device BEGIN SELECT RAISE(ABORT,'x'); END",
        "CREATE TRIGGER no_up BEFORE UPDATE ON device_override BEGIN SELECT RAISE(ABORT,'x'); END",
        "CREATE TRIGGER no_rep BEFORE DELETE ON device_override BEGIN SELECT RAISE(ABORT,'x'); END",
    )
    before = core.snap.devices
    n = len(core.errors())
    core.send(AddManualDevice("192.0.2.61"))
    core.send(RemoveManualDevice("192.0.2.60"))
    core.send(SetProfileOverride(info.uuid, None))
    core.done()
    errs = core.errors()[n:]
    assert errs == ["store_error"] * 3
    assert core.snap.devices.manual == before.manual
    assert core.snap.devices.available[0].profile_override == "gen3"
    assert core.discovery.hosts == ["192.0.2.60"]  # discovery not told about the failed add


def test_v5_database_upgrades_to_v6_keeping_playlists(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    from chromecastplaylist.core.store import MIGRATIONS, SCHEMA_VERSION, migrate

    conn = sqlite3.connect(db_m683, isolation_level=None)
    migrate(conn, MIGRATIONS[:5])
    conn.execute("INSERT INTO playlist (name) VALUES ('Old')")
    conn.close()
    core = boot_m683(tmp_path, db_m683, run)
    assert "Old" in [p.name for p in core.snap.playlists.playlists]
    core.send(AddManualDevice("192.0.2.62"))
    core.done()
    conn = sqlite3.connect(db_m683)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 7
    assert conn.execute("SELECT host FROM manual_device").fetchall() == [("192.0.2.62",)]
    conn.close()


def test_many_hostile_rows_are_capped_and_no_value_is_logged(
    tmp_path: Path, db_m683: Path, run: list[PCore], caplog: pytest.LogCaptureFixture
) -> None:
    boot_m683(tmp_path, db_m683, run).done()
    run[-1].service.shutdown()
    run.clear()
    conn = sqlite3.connect(db_m683)
    with conn:
        conn.executemany(
            "INSERT INTO manual_device (host) VALUES (?)",
            [(f"192.0.2.{i % 250}",) if i < 40 else (f"secret-{i}",) for i in range(10_000)],
        )
        conn.executemany(
            "INSERT INTO device_override (device_uuid, profile) VALUES (?, ?)",
            [(f"uuid-secret-{i}", "nonsense-secret") for i in range(5_000)],
        )
    conn.close()
    caplog.set_level(logging.DEBUG)
    core = boot_m683(tmp_path, db_m683, run)
    assert len(core.discovery.hosts) <= MAX_MANUAL_HOSTS
    assert len(core.snap.devices.manual) <= MAX_MANUAL_HOSTS
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret" not in text and "192.0.2." not in text
    assert core.errors() == []


def test_duplicate_adds_and_full_list_with_known_address(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    core = boot_m683(tmp_path, db_m683, run)
    core.send(*[AddManualDevice(f"192.0.2.{i}") for i in range(1, MAX_MANUAL_HOSTS + 1)])
    core.send(AddManualDevice(" 192.0.2.1 "), AddManualDevice("::ffff:192.0.2.1"))
    core.done()
    assert core.errors() == []
    assert len(core.snap.devices.manual) == MAX_MANUAL_HOSTS
    core.send(AddManualDevice("192.0.2.200"))
    core.done()
    assert core.errors() == ["manual_host_invalid"]
    conn = sqlite3.connect(db_m683)
    assert conn.execute("SELECT count(*) FROM manual_device").fetchone()[0] == MAX_MANUAL_HOSTS
    conn.close()
    again = boot_m683(tmp_path, db_m683, run)
    assert len(again.snap.devices.manual) == MAX_MANUAL_HOSTS


def test_override_for_unlisted_device_is_refused_and_not_stored(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    core = boot_m683(tmp_path, db_m683, run)
    core.send(SetProfileOverride("ghost", "gen3"))
    core.done()
    assert core.errors() == ["device_not_found"]
    conn = sqlite3.connect(db_m683)
    assert conn.execute("SELECT count(*) FROM device_override").fetchone()[0] == 0
    conn.close()


def test_wire_snapshot_has_host_only_under_devices_manual(
    tmp_path: Path, db_m683: Path, run: list[PCore]
) -> None:
    import json

    core = boot_m683(tmp_path, db_m683, run)
    core.connect()
    core.send(AddManualDevice("192.0.2.70"))
    core.done()
    d = core.service.snapshot().to_dict()
    assert d["devices"]["manual"][0]["host"] == "192.0.2.70"
    d["devices"]["manual"] = []
    assert "192.0.2.70" not in json.dumps(d)


# ---- from test_service_m83.py ------------------------------------------------------
# M8.3.2: the ``on_quit`` setting at shutdown (stop casting / leave playing).
#
# ``stop`` (the default) sends one STOP to the device when our session is on or loading;
# ``leave_playing`` sends none. Nothing is sent when nothing of ours plays: idle, after a takeover
# (the session is another app's) or while the connection is down.

FAST_M83 = ReconnectPolicy(first=0.05, maximum=0.2, keep_load=0.3)


def _start_m83(tmp_path: Path, on_quit: OnQuit = OnQuit.STOP) -> Core:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path, settings=Settings(on_quit=on_quit), reconnect=FAST_M83)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    return harness


@pytest.fixture
def core_m83(tmp_path: Path) -> Iterator[Core]:
    harness = _start_m83(tmp_path)
    yield harness
    harness.service.shutdown()  # idempotent: tests shut down themselves


def _stops_at_shutdown(core_m83: Core) -> int:
    before = len(core_m83.calls("stop"))
    core_m83.service.shutdown()
    return len(core_m83.calls("stop")) - before


def test_default_is_stop() -> None:
    assert Settings().on_quit is OnQuit.STOP


def test_stop_sends_one_stop_while_playing(
    core_m83: Core, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    assert _stops_at_shutdown(core_m83) == 1
    assert "on quit: stopping the device" in caplog.text
    disconnect = max(i for i, c in enumerate(core_m83.adapter.calls) if c[0] == "disconnect")
    stop = max(i for i, c in enumerate(core_m83.adapter.calls) if c[0] == "stop")
    assert stop < disconnect  # STOP goes out before the connection closes


def test_stop_sends_a_stop_while_paused(core_m83: Core) -> None:
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    core_m83.send(Pause())
    wait(lambda: core_m83.snap.state is PlayerState.PAUSED)
    assert _stops_at_shutdown(core_m83) == 1


def test_leave_playing_sends_no_stop(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="chromecastplaylist.core.service")
    core_m83 = _start_m83(tmp_path, OnQuit.LEAVE_PLAYING)
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    assert _stops_at_shutdown(core_m83) == 0
    assert "on quit: leaving the device playing" in caplog.text


def test_changed_setting_applies_at_the_next_quit(core_m83: Core) -> None:
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    core_m83.send(UpdateSettings(on_quit=OnQuit.LEAVE_PLAYING))
    wait(lambda: any(isinstance(e, SettingsChanged) for e in core_m83.events))
    assert core_m83.snap.settings.on_quit is OnQuit.LEAVE_PLAYING
    assert _stops_at_shutdown(core_m83) == 0


def test_no_stop_when_idle(core_m83: Core) -> None:
    core_m83.connect()
    assert _stops_at_shutdown(core_m83) == 0


def test_no_stop_without_a_device(core_m83: Core) -> None:
    assert _stops_at_shutdown(core_m83) == 0


def test_no_stop_after_a_takeover(core_m83: Core) -> None:
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    core_m83.on_loop(core_m83.adapter.simulate_takeover)
    wait(lambda: "cast_taken_over" in core_m83.errors())
    wait(lambda: core_m83.snap.state is PlayerState.IDLE)
    assert _stops_at_shutdown(core_m83) == 0  # never STOP the other app's session


def test_no_stop_while_the_device_is_lost(core_m83: Core) -> None:
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    core_m83.adapter.connect_error = CastConnectError("unreachable")
    core_m83.on_loop(core_m83.adapter.simulate_socket_loss)
    wait(lambda: "cast_device_lost" in core_m83.errors())
    assert core_m83.snap.state is PlayerState.CONNECTING
    assert _stops_at_shutdown(core_m83) == 0


class HangingStop(FakeCastAdapter):
    async def stop(self) -> None:
        self.calls.append(("stop",))
        await asyncio.sleep(3600)


def test_a_device_that_does_not_answer_the_stop_does_not_hold_the_quit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_mod, "CLEANUP_WAIT_S", 0.3)
    tempspace.configure(tmp_path / "temp")
    core_m83 = Core(tmp_path, settings=Settings(on_quit=OnQuit.STOP))
    core_m83.adapter = HangingStop()
    core_m83.service._adapter = core_m83.adapter  # before start(): the loop wires the listener
    core_m83.service.start()
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    t0 = time.monotonic()
    core_m83.service.shutdown()
    assert time.monotonic() - t0 < 5
    assert len(core_m83.calls("stop")) == 1
    assert core_m83.calls("disconnect") != []  # the shutdown went on after the timeout


def test_position_is_remembered_before_the_stop(
    core_m83: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    real = core_m83.service._remember

    async def remember(*args: object, **kwargs: object) -> None:
        order.append("remember")
        await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(core_m83.service, "_remember", remember)
    stop = core_m83.adapter.stop

    async def stopping() -> None:
        order.append("stop")
        await stop()

    monkeypatch.setattr(core_m83.adapter, "stop", stopping)
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    core_m83.service.shutdown()
    assert "stop" in order and "remember" in order
    assert order.index("remember") < order.index("stop")


def test_stop_while_buffering(core_m83: Core) -> None:
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    core_m83.on_loop(lambda: core_m83.service._machine.__setattr__("state", PlayerState.BUFFERING))
    assert _stops_at_shutdown(core_m83) == 1


def test_second_shutdown_sends_no_second_stop(core_m83: Core) -> None:
    core_m83.connect()
    core_m83.play(media("ext_sub.mp4"))
    assert _stops_at_shutdown(core_m83) == 1
    assert _stops_at_shutdown(core_m83) == 0


# ---- from test_service_profile.py --------------------------------------------------
# M9.6: ``CoreService.profile_device`` (the desktop's path to the probe) with fake adapters, and
# the exported profiles in the device snapshot.


def test_profile_device_uses_its_own_adapter_and_returns_the_export(rig: Rig) -> None:
    core_adapter = rig.adapters[0]
    asked: list[str] = []

    async def ask(clip: ProbeClip) -> bool | None:
        asked.append(clip.id)
        return True

    result = rig.service.profile_device(rig.info.uuid, ask)
    assert len(rig.adapters) == 2 and core_adapter.loads == []
    probe_adapter = rig.adapters[1]
    assert len(probe_adapter.loads) == len(CLIPS) and probe_adapter.calls[-1] == ("disconnect",)
    assert asked == [c.id for c in CLIPS]
    assert result.firmware == "1.36.157768" and all(r.confirmed for r in result.results)
    text = to_json(result)
    assert NAME not in text and HOST not in text and rig.info.uuid not in text
    # the core still works afterwards
    rig.service.dispatch(SelectDevice(rig.info.uuid))
    wait(lambda: rig.service.snapshot().devices.selected == rig.info.uuid)


def test_unknown_device_is_refused(rig: Rig) -> None:
    with pytest.raises(DeviceNotFoundError):
        rig.service.profile_device("no-such-uuid")


def test_one_probe_at_a_time_and_shutdown_cancels_it(rig: Rig) -> None:
    waiting = threading.Event()

    async def ask(clip: ProbeClip) -> bool | None:
        waiting.set()
        await asyncio.Event().wait()  # never answered
        return None

    outcome: list[BaseException | object] = []

    def first() -> None:
        try:
            outcome.append(rig.service.profile_device(rig.info.uuid, ask))
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=first)
    worker.start()
    assert waiting.wait(10)
    with pytest.raises(ProfileProbeError):
        rig.service.profile_device(rig.info.uuid)
    rig.service.shutdown()
    worker.join(10)
    assert not worker.is_alive()
    assert isinstance(outcome[0], concurrent.futures.CancelledError)
    probe_adapter = rig.adapters[1]
    assert ("stop",) in probe_adapter.calls and probe_adapter.calls[-1] == ("disconnect",)


def test_profile_device_refuses_a_stopped_core() -> None:
    with pytest.raises(RuntimeError):
        Rig().service.profile_device("x")


def test_device_snapshot_lists_exported_profiles(tmp_path: Path) -> None:
    (tmp_path / "ultra.json").write_text(to_json(export("ultra", "Chromecast Ultra")), "utf-8")
    devices.set_user_profiles(load_profiles(tmp_path))
    harness = Rig()
    try:
        harness.start()
        profiles = [p.id for p in harness.service.snapshot().devices.profiles]
        assert profiles[-1] == "user_ultra" and "gen1_2" in profiles
    finally:
        harness.service.shutdown()
        devices.set_user_profiles(())
