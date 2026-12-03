# ruff: noqa: S104
"""M4.3: CoreService (actor loop thread, dispatch/subscribe/snapshot), load pipeline, transport
and shutdown, end to end with ``FakeCastAdapter``, ``FakeDiscovery``, the real media server and
real ffmpeg/ffprobe on the generated fixtures (``scripts/make_fixtures.py``).

M9.5.2 merged into this file: ``test_service_tester.py``, ``test_service_m47.py``,
``test_service_m47_tester.py``, ``test_service_m66.py``, ``test_m66_tester.py``, ``test_m716.py``,
``test_m716_tester.py``, ``test_service_m78.py``, ``test_service_m82.py``.
"""

import asyncio
import concurrent.futures
import dataclasses
import gc
import logging
import os
import random
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtGui import QGuiApplication

import helpers.service as service_helpers
from chromecastplaylist import cli
from chromecastplaylist.app import make_service
from chromecastplaylist.core import seek, tempspace, thumbnails
from chromecastplaylist.core import settings as settings_mod
from chromecastplaylist.core.cast_adapter import (
    DiscoveryKind,
    IdleReason,
    LoadFailure,
    LoadFailureKind,
    LoadRequest,
)
from chromecastplaylist.core.commands import (
    AddExternalSubtitle,
    AddItems,
    CreatePlaylist,
    DeletePlaylist,
    LoadFiles,
    Next,
    Pause,
    Play,
    PlayItem,
    Previous,
    Reload,
    RemoveItems,
    Seek,
    SelectAudio,
    SelectDevice,
    SelectSubtitle,
    SetMuted,
    SetSubtitleDelay,
    SetVolume,
    Stop,
    UpdateSettings,
)
from chromecastplaylist.core.errors import InvalidDataError, LocalAddressError, ProbeError
from chromecastplaylist.core.events import (
    ErrorOccurred,
    Event,
    MediaChanged,
    MediaSummary,
    PlanChanged,
    PlayerState,
    PositionChanged,
    SettingsSubset,
    Snapshot,
    StateChanged,
    ThumbnailInfo,
    ThumbnailsChanged,
    ThumbnailStatus,
)
from chromecastplaylist.core.ffmpeg import FfmpegTools
from chromecastplaylist.core.logging import format_command
from chromecastplaylist.core.models import COPY, PlayMode
from chromecastplaylist.core.net import PortRange, web_url
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings, SubtitleStyle
from chromecastplaylist.core.subtitle_delay import (
    MAX_DELAY_MS,
    check_delay,
    shift_vtt,
    shifted_file,
)
from chromecastplaylist.core.subtitles import SubtitleCache
from chromecastplaylist.ui.tracks import PlanDialog
from chromecastplaylist.web.server import WebListener
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.service import (
    COPY_TOLERANCE,
    EXACT_TOLERANCE,
    HAVE_FFMPEG,
    HIDDEN,
    SLOW,
    Core,
    Gate,
    _hidden_copy,
    _job_command,
    _plan,
    _start,
    check_cues,
    cue_starts,
    device,
    fetch,
    ffmpeg_children,
    ffmpeg_jobs,
    linux_only,
    media,
    output_path,
    output_start,
    play_with_subtitles,
    wait,
    with_srt,
)
from helpers.thumbnails import endless

pytestmark_service = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")


@pytest.fixture
def core(tmp_path: Path) -> Iterator[Core]:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    yield harness
    harness.service.shutdown()


@pytestmark_service
def test_snapshot_first_then_events_and_unsubscribe(core: Core) -> None:
    got: list[Event] = []
    unsubscribe = core.service.subscribe(got.append)
    wait(lambda: len(got) >= 1)
    assert isinstance(got[0], Snapshot)
    core.connect()
    wait(lambda: any(isinstance(e, StateChanged) for e in got))
    unsubscribe()
    count = len(got)
    core.send(SetVolume(0.5))
    wait(lambda: core.snap.volume.level == 0.5)
    assert len(got) == count
    # the front end's copy, kept with apply(), equals the core's snapshot
    copy = Snapshot()
    for event in core.events:
        copy = copy.apply(event)
    assert copy == core.snap


@pytestmark_service
def test_a_failing_subscriber_does_not_stop_the_others(core: Core) -> None:
    def broken(_event: Event) -> None:
        raise RuntimeError("boom")

    core.service.subscribe(broken)
    core.connect()
    core.send(SetVolume(0.25))
    wait(lambda: core.snap.volume.level == 0.25)
    assert any(isinstance(e, StateChanged) for e in core.events)


@pytestmark_service
def test_dispatch_from_many_threads_runs_every_command_once(core: Core) -> None:
    core.connect()
    levels = [round(i / 100, 2) for i in range(100)]

    def send(part: list[float]) -> None:
        for level in part:
            core.service.dispatch(SetVolume(level))

    threads = [threading.Thread(target=send, args=(levels[i::4],)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wait(lambda: len(core.calls("set_volume")) == 100)
    assert sorted(c[1] for c in core.calls("set_volume")) == levels  # type: ignore[type-var]


@pytestmark_service
def test_a_load_cancelled_before_it_starts_leaves_no_unawaited_coroutine(core: Core) -> None:
    """D3 (M4.3 fix round 1): the task creates the load coroutine, so cancelling it early
    drops nothing unawaited."""
    core.connect()
    path = media("ext_sub.mp4")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for _ in range(5):
            core.send(LoadFiles((path,)), Stop())
            core.send(LoadFiles((path,)), Seek(1.0), Seek(2.0), Stop())
        core.send(SetVolume(0.5))  # commands run in order: this one marks the end
        wait(lambda: bool(core.calls("set_volume")))
        time.sleep(0.5)
        gc.collect()
    assert [str(w.message) for w in caught if "never awaited" in str(w.message)] == []


@pytestmark_service
def test_dispatch_before_start_and_after_shutdown_is_refused(tmp_path: Path) -> None:
    harness = Core(tmp_path)
    assert harness.service.dispatch(Play()) is False
    with pytest.raises(RuntimeError):
        harness.service.subscribe(lambda _e: None)
    harness.service.start()
    harness.service.shutdown()
    harness.service.shutdown()  # idempotent
    assert harness.service.dispatch(Play()) is False
    with pytest.raises(TypeError):
        harness.service.dispatch("play")  # type: ignore[arg-type]


@pytestmark_service
def test_shutdown_from_the_core_thread_is_refused(core: Core) -> None:
    with pytest.raises(RuntimeError):
        core.on_loop(core.service.shutdown)


@pytestmark_service
@pytest.mark.parametrize(
    ("commands", "code"),
    [
        ([Seek(3.0)], "nothing_loaded"),
        ([Next()], "nothing_loaded"),
        ([Play()], "nothing_loaded"),
        ([SelectAudio("a:1")], "nothing_loaded"),
        ([SelectDevice("no-such-device")], "device_not_found"),
    ],
)
def test_commands_that_cannot_run_report_a_code(core: Core, commands: list[Any], code: str) -> None:
    core.connect()
    core.send(*commands)
    wait(lambda: code in core.errors())


@pytestmark_service
def test_load_without_a_device_reports_not_connected(core: Core) -> None:
    core.send(LoadFiles((media("ext_sub.mp4"),)))
    wait(lambda: "cast_no_device" in core.errors())  # M6.15.3: no device found to connect to
    assert core.snap.queue.current_item_id is not None  # the queue is kept
    assert not core.adapter.loads


@pytestmark_service
def test_missing_file_reports_its_code_without_the_path(core: Core, tmp_path: Path) -> None:
    core.connect()
    core.send(LoadFiles((tmp_path / "secret-name.mkv",)))
    wait(lambda: "media_not_found" in core.errors())
    error = next(e for e in core.events if isinstance(e, ErrorOccurred))
    assert "secret-name" not in error.to_json()


@pytestmark_service
def test_bad_track_ids_report_track_codes(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.send(SelectAudio("a:99"), SelectAudio("s:1"), SelectSubtitle("x:7"), SelectSubtitle("s:0"))
    wait(lambda: len(core.errors()) == 4)
    assert core.errors() == [
        "audio_track_invalid",
        "audio_track_invalid",
        "subtitle_track_invalid",
        "subtitle_track_invalid",
    ]
    assert len(core.adapter.loads) == 1  # nothing reloaded


@pytestmark_service
def test_direct_play_loads_the_file_with_its_text_tracks(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    snap, request = core.snap, core.adapter.loads[-1]
    assert snap.plan is not None and snap.plan.plan.mode is PlayMode.DIRECT
    assert request.content_type == "video/mp4"
    assert request.title == "ext_sub"
    assert len(request.tracks) == 4  # ext_sub.srt, .en, .es.forced, .fr
    assert [t.track_id for t in request.tracks] == [100, 101, 102, 103]
    assert len(request.active_track_ids) <= 1
    headers, body = fetch(request.tracks[0].url)
    assert headers["Access-Control-Allow-Origin"] == "*"
    assert body.startswith(b"WEBVTT")
    assert {t.id for t in snap.tracks.available} >= {"a:1", "x:0", "x:3"}
    assert snap.tracks.audio_id == "a:1"
    assert snap.queue.entries[0].title == "ext_sub"
    assert snap.progress.duration == pytest.approx(10.0, abs=0.1)


@pytestmark_service
def test_remux_runs_a_job_and_loads_its_growing_url(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and plan.mode is PlayMode.REMUX
    assert core.service._output is not None and core.service._output.stream is not None
    headers, body = fetch(core.adapter.loads[-1].url)
    assert headers["Access-Control-Allow-Origin"] == "*"
    assert body[4:8] == b"ftyp"


@pytestmark_service
def test_every_load_gets_a_new_url(core: Core) -> None:
    core.connect()
    path = media("ext_sub.mp4")
    core.play(path)
    core.send(Reload())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    core.play(path)
    urls = [r.url for r in core.adapter.loads]
    assert len(set(urls)) == 3


@pytestmark_service
def test_a_playback_error_is_reported_and_the_job_stopped(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.on_loop(core.adapter.simulate_playback_error)
    wait(lambda: "cast_playback_failed" in core.errors())
    wait(lambda: core.service._output is None)
    assert core.snap.state is PlayerState.IDLE


@pytestmark_service
def test_end_of_media_finishes_and_releases_the_output(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.on_loop(core.adapter.simulate_end_of_media)
    wait(lambda: core.snap.state is PlayerState.FINISHED)
    wait(lambda: core.service._output is None)
    assert not core.errors()
    core.on_loop(core.adapter.simulate_end_of_media)  # a second FINISHED changes nothing
    time.sleep(0.1)
    assert core.snap.state is PlayerState.FINISHED


@pytestmark_service
def test_pause_play_volume_mute(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    core.send(Pause())
    wait(lambda: core.snap.state is PlayerState.PAUSED)
    core.send(Play())
    wait(lambda: core.snap.state is PlayerState.PLAYING)
    core.send(SetVolume(0.4), SetMuted(True))
    wait(lambda: core.snap.volume.level == 0.4 and core.snap.volume.muted)
    assert len(core.adapter.loads) == 1  # Play on a paused item resumes, no LOAD


@pytestmark_service
def test_seek_is_native_for_direct_play(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    core.send(Seek(4.0), Seek(99.0))
    wait(lambda: len(core.calls("seek")) == 2)
    assert core.calls("seek") == [("seek", 4.0), ("seek", pytest.approx(10.0, abs=0.1))]
    assert len(core.adapter.loads) == 1


@pytestmark_service
def test_seek_restarts_a_growing_output_at_the_target(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    first = core.adapter.loads[-1].url
    core.send(Seek(5.0))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert core.adapter.loads[-1].url != first
    assert not core.calls("seek")  # never a device SEEK on a growing output
    assert core.snap.progress.position == pytest.approx(5.0, abs=2.5)  # measured offset, M2.6
    assert not core.errors()  # the old session's spurious IDLE ended nothing


@pytestmark_service
def test_a_paused_item_stays_paused_after_a_restart_seek(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.send(Pause())
    wait(lambda: core.snap.state is PlayerState.PAUSED)
    core.send(Seek(5.0))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PAUSED)
    assert core.adapter.loads[-1].autoplay is False


@pytestmark_service
def test_switch_audio_reloads_at_the_position_with_the_new_plan(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.send(Seek(4.0))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    core.send(SelectAudio("a:2"))
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and (plan.mode, plan.audio_index) == (PlayMode.AUDIO_TRANSCODE, 2)
    assert core.snap.tracks.audio_id == "a:2"
    assert core.snap.progress.position == pytest.approx(4.0, abs=2.5)
    core.send(SelectAudio("a:2"))  # the same track again: no reload
    time.sleep(0.2)
    assert len(core.adapter.loads) == 3
    assert not core.errors()


@pytestmark_service
def test_next_and_previous_move_through_the_queue(core: Core) -> None:
    core.connect()
    first, second = media("ext_sub.mp4"), media("audio_two_lang.mkv")
    core.play(first, second)
    ids = [e.item_id for e in core.snap.queue.entries]
    assert core.snap.queue.current_item_id == ids[0]
    core.send(Next())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert core.snap.queue.current_item_id == ids[1]
    core.send(Next())  # at the end: nothing
    time.sleep(0.2)
    assert len(core.adapter.loads) == 2
    core.send(Previous())
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.queue.current_item_id == ids[0])
    core.send(Previous())  # at the start: the first item again
    wait(lambda: len(core.adapter.loads) == 4)
    assert core.snap.queue.current_item_id == ids[0]


@pytestmark_service
def test_stop_ends_the_cast_and_the_job_then_play_starts_again(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE and core.service._output is None)
    assert core.calls("stop")
    core.send(Play())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)


@pytestmark_service
def test_select_text_subtitle_switches_without_reload(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    core.send(SelectSubtitle("x:3"))
    wait(lambda: core.snap.tracks.subtitle_id == "x:3")
    wait(lambda: core.adapter.active_tracks == (103,))
    core.send(SelectSubtitle(None))
    wait(lambda: core.adapter.active_tracks == ())
    assert core.snap.tracks.subtitle_id is None
    assert len(core.adapter.loads) == 1


@pytestmark_service
def test_subtitle_delay_reloads_with_moved_cues(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    core.send(SelectSubtitle("x:0"))
    wait(lambda: core.adapter.active_tracks == (100,))
    _, before = fetch(core.adapter.loads[-1].tracks[0].url)
    core.send(SetSubtitleDelay(2000))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    request = core.adapter.loads[-1]
    assert request.active_track_ids == (100,)
    _, after = fetch(request.tracks[0].url)
    assert after != before
    assert core.snap.tracks.subtitle_delay_ms == 2000


@pytestmark_service
def test_subtitles_of_a_restarted_output_are_moved_by_its_measured_offset(
    core: Core, tmp_path: Path
) -> None:
    folder = tmp_path / "lib"
    folder.mkdir()
    video = folder / "two.mkv"
    shutil.copy(media("audio_two_lang.mkv"), video)
    (folder / "two.srt").write_text("1\n00:00:06,000 --> 00:00:07,000\nlater\n", encoding="utf-8")
    core.connect()
    core.play(video)
    _, start = fetch(core.adapter.loads[-1].tracks[0].url)
    assert b"00:00:06.000 --> 00:00:07.000" in start
    core.send(Seek(5.0))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    _, moved = fetch(core.adapter.loads[-1].tracks[0].url)
    stream = core.service._output and core.service._output.stream
    assert stream is not None and stream.mapper.offset < 5.0  # copied video: keyframe before
    start_ms = 6000 - round(stream.mapper.offset * 1000)  # M4.7: not 6000 - 5000
    assert f"00:00:{start_ms // 1000:02d}.{start_ms % 1000:03d} --> ".encode() in moved


@pytestmark_service
def test_bitmap_subtitle_burn_in_reloads_with_a_video_transcode(core: Core) -> None:
    core.connect()
    core.play(media("sub_pgs.mkv"))
    core.send(SelectSubtitle("s:2"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and plan.mode is PlayMode.VIDEO_TRANSCODE
    assert plan.burn_subtitle_index == 2
    assert core.snap.tracks.subtitle_id == "s:2"
    core.send(SelectSubtitle(None))  # burn-in off: back to the plan without it
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and plan.mode is PlayMode.DIRECT
    assert not core.errors()


@pytestmark_service
def test_select_another_device_moves_the_connection(core: Core) -> None:
    first = core.connect()
    core.play(media("audio_two_lang.mkv"))
    second = device("Bedroom")
    core.discovery.announce(DiscoveryKind.ADDED, second)
    wait(lambda: len(core.snap.devices.available) == 2)
    core.send(SelectDevice(second.uuid))
    wait(lambda: core.snap.devices.selected == second.uuid)
    wait(lambda: core.snap.state is PlayerState.IDLE)
    assert core.calls("connect") == [("connect", first.uuid), ("connect", second.uuid)]
    assert core.calls("stop") and core.calls("disconnect")
    assert core.service._output is None
    assert core.servers[0].port is None  # the first server is stopped
    core.send(SelectDevice(None))
    wait(lambda: core.snap.devices.selected is None)
    wait(lambda: core.snap.state is PlayerState.DISCONNECTED)


@pytestmark_service
def test_positions_are_media_time(core: Core) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.send(Seek(6.0))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)

    def tick() -> None:
        core.adapter.position = 1.0
        core.adapter.emit(core.adapter._media())

    core.on_loop(tick)
    output = core.service._output
    assert output is not None and output.stream is not None
    expected = output.stream.mapper.to_media(1.0)
    wait(lambda: core.snap.progress.position == pytest.approx(expected))
    assert any(isinstance(e, PositionChanged) for e in core.events)


@pytestmark_service
@linux_only
def test_end_to_end_then_shutdown_leaves_nothing_behind(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Done-when of M4.3: load, play, seek, switch audio, stop, shut down; no tasks, no ffmpeg."""
    caplog.set_level(logging.INFO)
    tempspace.configure(tmp_path / "temp")
    core = Core(tmp_path)
    core.service.start()
    core.service.subscribe(core.events.append)
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.send(Pause(), Play())
    wait(lambda: len(core.calls("play")) == 1 and core.snap.state is PlayerState.PLAYING)
    core.send(Seek(3.0))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    core.send(SelectAudio("a:2"))
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    core.send(SelectAudio("a:1"))  # M5.3: a stopped item records it; Play loads with it
    core.send(Play())  # then shut down mid-play
    wait(lambda: len(core.adapter.loads) == 4 and core.snap.state is PlayerState.PLAYING)
    assert core.snap.tracks.audio_id == "a:1"
    server = core.servers[0]
    thread = core.service._thread
    core.service.shutdown()
    assert thread is not None and not thread.is_alive()
    assert ffmpeg_children() == []
    assert server.port is None
    assert core.adapter.calls[-1] == ("disconnect",)
    assert core.discovery.stopped
    assert "tasks still running" not in caplog.text
    assert not list((tmp_path / "temp").rglob("job-*"))
    assert not core.errors()


@pytestmark_service
@linux_only
def test_shutdown_during_a_load_stops_it(core: Core) -> None:
    core.connect()
    core.send(LoadFiles((media("audio_two_lang.mkv"),)))
    core.service.shutdown()
    assert ffmpeg_children() == []


# ---- from test_service_tester.py ---------------------------------------------------
# M4.3 tester: break-it tests for CoreService (threads, load races, generations, shutdown in every
# state, privacy, bad input) and for the ``limit`` parameter of the subtitle delay helpers.

pytestmark_tester = pytest.mark.skipif(
    not service_helpers.HAVE_FFMPEG, reason="needs ffmpeg and ffprobe"
)


# Was autouse in test_service_tester.py; each of those tests now asks for it with usefixtures.
@pytest.fixture
def _own_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_helpers, "RANGE", PortRange(20800, 20899))


@pytest.fixture
def core_tester(tmp_path: Path) -> Iterator[Core]:
    """Like ``test_service.core`` but ffmpeg runs in real time, so jobs outlive the test steps."""
    harness = _make(tmp_path, _tools(tmp_path, realtime=True))
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    yield harness
    harness.service.shutdown()
    assert ffmpeg_children() == []


def settle(core_tester: Core, seconds: float = 0.3) -> None:
    """Let queued commands and cancelled loads finish."""
    time.sleep(seconds)
    core_tester.on_loop(lambda: None)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_stress_dispatch_subscribe_snapshot_from_many_threads(core_tester: Core) -> None:
    """Late subscribers rebuild exactly the final snapshot (snapshot first, then every event)."""
    core_tester.connect()
    core_tester.play(media("ext_sub.mp4"))
    stop = threading.Event()
    problems: list[BaseException] = []
    replays: list[tuple[list[Event], Callable[[], None]]] = []
    lock = threading.Lock()

    def commander(seed: int) -> None:
        rng = random.Random(seed)  # noqa: S311
        try:
            while not stop.is_set():
                core_tester.service.dispatch(
                    rng.choice([Pause(), Play(), Seek(rng.uniform(0, 9)), SetVolume(rng.random())])
                )
                time.sleep(0.001)
        except BaseException as exc:
            problems.append(exc)

    def watcher() -> None:
        try:
            while not stop.is_set():
                snap = core_tester.service.snapshot()
                assert isinstance(snap, Snapshot)
                got: list[Event] = []
                unsubscribe = core_tester.service.subscribe(got.append)
                with lock:
                    replays.append((got, unsubscribe))
                time.sleep(0.005)
        except BaseException as exc:
            problems.append(exc)

    threads = [threading.Thread(target=commander, args=(i,)) for i in range(4)]
    threads += [threading.Thread(target=watcher) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(1.5)
    stop.set()
    for thread in threads:
        thread.join()
    assert not problems
    settle(core_tester)
    # read the final snapshot and every stream at one instant on the core thread: playback goes
    # on, so a later event (the watched mark near the end) must reach both or neither (M8.9 D3)
    final, streams = core_tester.on_loop(
        lambda: (core_tester.snap, [list(got) for got, _ in replays])
    )
    # every subscriber that is still attached has seen a consistent stream
    checked = 0
    for got in streams:
        if not got:
            continue
        assert isinstance(got[0], Snapshot)
        copy = got[0]
        for event in got[1:]:
            copy = copy.apply(event)
        # position events are throttled per subscriber stream: compare the other sections
        assert copy.state == final.state
        assert copy.volume == final.volume
        assert copy.queue == final.queue
        assert copy.tracks == final.tracks
        checked += 1
    assert checked > 10
    for _got, unsubscribe in replays:
        unsubscribe()


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_dispatch_while_starting_never_raises(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    results: list[bool] = []
    starter = threading.Thread(target=harness.service.start)
    starter.start()
    deadline = time.monotonic() + 5
    while starter.is_alive() and time.monotonic() < deadline:
        results.append(harness.service.dispatch(SetVolume(0.5)))
    starter.join()
    harness.service.shutdown()
    assert harness.service.dispatch(SetVolume(0.5)) is False
    assert results  # the calls were made, and none raised


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_dispatch_during_shutdown_is_dropped_without_error(core_tester: Core) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    stop = threading.Event()
    problems: list[BaseException] = []

    def spam() -> None:
        try:
            while not stop.is_set():
                core_tester.service.dispatch(Seek(random.uniform(0, 9)))  # noqa: S311
                core_tester.service.dispatch(Next())
        except BaseException as exc:
            problems.append(exc)

    threads = [threading.Thread(target=spam) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.3)
    core_tester.service.shutdown()
    stop.set()
    for thread in threads:
        thread.join()
    assert not problems
    assert ffmpeg_children() == []
    assert core_tester.service.dispatch(Play()) is False


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_subscribe_after_shutdown_raises(tmp_path: Path) -> None:
    harness = Core(tmp_path)
    harness.service.start()
    harness.service.shutdown()
    with pytest.raises(RuntimeError):
        harness.service.subscribe(lambda _e: None)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_subscriber_reentrancy(core_tester: Core, caplog: pytest.LogCaptureFixture) -> None:
    """A callback may unsubscribe itself, subscribe, dispatch and read the snapshot; shutdown()
    from it raises (logged) instead of deadlocking."""
    seen: list[Event] = []
    holder: dict[str, Callable[[], None]] = {}
    errors: list[BaseException] = []
    later: list[Event] = []

    def callback(event: Event) -> None:
        seen.append(event)
        core_tester.service.snapshot()
        core_tester.service.dispatch(SetVolume(0.3))
        if "unsubscribe" not in holder:
            return
        holder["unsubscribe"]()
        core_tester.service.subscribe(later.append)
        try:
            core_tester.service.shutdown(timeout=0.5)
        except RuntimeError as exc:
            errors.append(exc)
            raise

    holder["unsubscribe"] = core_tester.service.subscribe(callback)
    wait(lambda: len(seen) >= 1)
    core_tester.connect()
    wait(lambda: bool(errors))
    count = len(seen)
    core_tester.send(SetVolume(0.9))
    wait(lambda: core_tester.snap.volume.level == 0.9)
    assert len(seen) <= count + 1  # unsubscribed (one event may have been in flight)
    assert later  # the subscription made inside the callback works
    assert "an event subscriber failed" in caplog.text


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
@pytest.mark.parametrize(
    "after",
    [Stop(), Next(), Seek(3.0), SelectAudio("a:2"), SelectDevice(None), Pause(), Reload()],
    ids=lambda c: type(c).__name__,
)
def test_command_right_after_load_files_leaves_a_consistent_core(
    core_tester: Core, after: Any
) -> None:
    core_tester.connect()
    paths = (media("audio_two_lang.mkv"), media("ext_sub.mp4"))
    core_tester.send(LoadFiles(paths), after)
    settle(core_tester, 1.0)
    snap = core_tester.snap
    output = core_tester.service._output
    jobs = ffmpeg_jobs()
    if output is None:
        assert not jobs
    else:
        assert len(jobs) <= 1
        assert (output.stream is not None) == bool(jobs) or output.url is not None
    if snap.state in (PlayerState.PLAYING, PlayerState.BUFFERING, PlayerState.PAUSED):
        assert output is not None and output.current_url == core_tester.adapter.loads[-1].url
        assert snap.plan is not None
    if not core_tester.service._loading():
        assert snap.state is not PlayerState.LOADING
    # the core still works
    core_tester.send(Stop())
    wait(lambda: core_tester.service._output is None)
    assert not ffmpeg_jobs()


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_ten_rapid_seeks_leave_exactly_one_job(core_tester: Core) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    core_tester.send(*(Seek(float(i % 9)) for i in range(10)))
    wait(
        lambda: core_tester.snap.state is PlayerState.PLAYING and not core_tester.service._loading()
    )
    settle(core_tester, 0.5)
    assert len(ffmpeg_jobs()) == 1
    output = core_tester.service._output
    assert output is not None and output.current_url == core_tester.adapter.loads[-1].url
    assert core_tester.service.snapshot().progress.position == pytest.approx(
        0.0, abs=3.0
    )  # the last seek
    assert not core_tester.errors()
    # the last LOAD sent is the last seek, loads are in order
    assert len({r.url for r in core_tester.adapter.loads}) == len(core_tester.adapter.loads)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_old_session_end_events_do_not_release_a_newer_output(core_tester: Core) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    old_session = core_tester.adapter.session_id
    core_tester.send(Seek(4.0))
    wait(
        lambda: (
            len(core_tester.adapter.loads) == 2 and core_tester.snap.state is PlayerState.PLAYING
        )
    )
    settle(core_tester)
    assert core_tester.service._output is not None

    def late() -> None:
        adapter = core_tester.adapter
        saved = adapter.session_id
        adapter.emit(adapter._media(IdleReason.FINISHED, session_id=old_session))
        adapter.emit(adapter._media(IdleReason.ERROR, session_id=old_session))
        adapter.emit(adapter._media(IdleReason.CANCELLED, session_id=old_session))
        assert adapter.session_id == saved

    core_tester.on_loop(late)
    settle(core_tester)
    assert core_tester.service._output is not None
    assert not core_tester.errors()
    assert len(ffmpeg_jobs()) == 1
    assert core_tester.snap.state is PlayerState.PLAYING


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_finished_of_the_current_load_releases_once(core_tester: Core) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    core_tester.on_loop(core_tester.adapter.simulate_end_of_media)
    wait(lambda: core_tester.service._output is None)
    core_tester.on_loop(core_tester.adapter.simulate_end_of_media)
    settle(core_tester)
    assert not ffmpeg_jobs() and not core_tester.errors()
    assert core_tester.snap.state is PlayerState.FINISHED


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_known_limit_late_raw_load_failure_ends_the_new_load(core_tester: Core) -> None:
    """Characterisation (developer decision 2, device check in M4.4): a raw ERROR of the previous
    item arriving between the new LOAD and the adoption of the new session ends the new load."""
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"), media("audio_two_lang.mkv"))
    adapter = core_tester.adapter
    real_load = adapter.load

    async def load_with_stray_failure(request: LoadRequest) -> None:
        # the previous item's failure lands after begin_load, before the new session is adopted
        adapter.emit(LoadFailure(LoadFailureKind.ERROR, 104, "stray"))
        await real_load(request)

    adapter.load = load_with_stray_failure  # type: ignore[method-assign]
    core_tester.send(Next())
    wait(lambda: len(adapter.loads) == 2)
    settle(core_tester, 0.5)
    assert (
        "cast_playback_failed" in core_tester.errors()
    )  # documents the risk; flip when M4.4 fixes it
    assert core_tester.service._output is None
    assert not ffmpeg_jobs()


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_failed_probe_of_the_next_item_leaves_a_consistent_state(
    core_tester: Core, tmp_path: Path
) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    core_tester.send(LoadFiles((tmp_path / "missing.mkv",)))
    wait(lambda: "media_not_found" in core_tester.errors())
    settle(core_tester)
    snap = core_tester.snap
    # the old output is gone (its job stopped before the probe); the snapshot must not claim that
    # the missing item is playing
    assert core_tester.service._output is None
    # D2 (M4.3 fix round 1): the core is idle, the device was stopped, nothing of A is left
    assert snap.state is PlayerState.IDLE
    assert snap.plan is None
    assert snap.tracks.available == () and snap.tracks.audio_id is None
    assert core_tester.calls("stop")
    assert not ffmpeg_jobs()
    loads = len(core_tester.adapter.loads)
    core_tester.send(Seek(3.0))
    wait(lambda: "nothing_loaded" in core_tester.errors())
    settle(core_tester)
    assert len(core_tester.adapter.loads) == loads  # no LOAD of A while the queue says "missing"
    # a new good load recovers
    core_tester.play(media("ext_sub.mp4"))
    assert core_tester.snap.state is PlayerState.PLAYING


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_stop_right_after_next_while_playing(core_tester: Core) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"), media("audio_two_lang.mkv"))
    core_tester.send(Next(), Stop())
    settle(core_tester, 1.0)
    assert core_tester.snap.state is PlayerState.IDLE
    assert core_tester.service._output is None and ffmpeg_jobs() == []
    assert core_tester.calls("stop")
    core_tester.send(Previous())
    wait(lambda: core_tester.snap.state is PlayerState.PLAYING)
    assert len(ffmpeg_jobs()) == 1


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_connect_failure_reports_and_a_retry_works(core_tester: Core) -> None:
    from chromecastplaylist.core.errors import CastConnectError

    info = device()
    core_tester.discovery.announce(DiscoveryKind.ADDED, info)
    wait(lambda: any(d.uuid == info.uuid for d in core_tester.snap.devices.available))
    core_tester.adapter.connect_error = CastConnectError("refused")
    core_tester.send(SelectDevice(info.uuid))
    wait(lambda: "cast_connect_failed" in core_tester.errors() or bool(core_tester.errors()))
    assert core_tester.snap.devices.selected is None
    assert all(
        s.port is None for s in core_tester.servers
    )  # the server of the failed attempt is closed
    core_tester.adapter.connect_error = None
    core_tester.send(SelectDevice(info.uuid))
    wait(lambda: core_tester.snap.devices.selected == info.uuid)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_track_and_delay_change_after_stop(core_tester: Core) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    core_tester.send(Stop())
    wait(lambda: core_tester.snap.state is PlayerState.IDLE)
    core_tester.send(SetSubtitleDelay(500))
    settle(core_tester)
    assert (
        len(core_tester.adapter.loads) == 1
    )  # a delay change while stopped does not start playback
    assert core_tester.snap.state is PlayerState.IDLE
    core_tester.send(SelectAudio("a:2"))
    settle(core_tester, 1.0)
    assert core_tester.snap.tracks.audio_id == "a:2"
    # M5.3 note: a stopped item only records the choice; Play loads with it and keeps the delay
    assert len(core_tester.adapter.loads) == 1 and core_tester.snap.state is PlayerState.IDLE
    core_tester.send(Play())
    wait(
        lambda: (
            len(core_tester.adapter.loads) == 2 and core_tester.snap.state is PlayerState.PLAYING
        )
    )
    assert (
        core_tester.snap.tracks.audio_id == "a:2"
        and core_tester.snap.tracks.subtitle_delay_ms == 500
    )
    core_tester.send(Stop())
    wait(lambda: core_tester.service._output is None)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_device_switch_while_transcoding_cleans_the_old_device(core_tester: Core) -> None:
    first = core_tester.connect()
    core_tester.play(media("sub_pgs.mkv"))
    core_tester.send(SelectSubtitle("s:2"))
    wait(
        lambda: (
            len(core_tester.adapter.loads) == 2 and core_tester.snap.state is PlayerState.PLAYING
        )
    )
    assert len(ffmpeg_jobs()) == 1
    second = device("Bedroom")
    core_tester.discovery.announce(DiscoveryKind.ADDED, second)
    wait(lambda: len(core_tester.snap.devices.available) == 2)
    core_tester.send(SelectDevice(second.uuid))
    wait(
        lambda: (
            core_tester.snap.devices.selected == second.uuid
            and core_tester.snap.state is PlayerState.IDLE
        )
    )
    assert not ffmpeg_jobs()
    names = [c[0] for c in core_tester.adapter.calls]
    assert names.index("stop") < names.index("disconnect") < len(names) - 1
    assert core_tester.calls("connect") == [("connect", first.uuid), ("connect", second.uuid)]
    assert core_tester.servers[0].port is None and core_tester.servers[1].port is not None
    assert core_tester.service._output is None


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_select_a_removed_device_reports_and_keeps_the_current_one(core_tester: Core) -> None:
    first = core_tester.connect()
    other = device("Gone")
    core_tester.discovery.announce(DiscoveryKind.ADDED, other)
    wait(lambda: len(core_tester.snap.devices.available) == 2)
    core_tester.discovery.announce(DiscoveryKind.REMOVED, other)
    wait(lambda: len(core_tester.snap.devices.available) == 1)
    core_tester.send(SelectDevice(other.uuid))
    wait(lambda: "device_not_found" in core_tester.errors())
    assert core_tester.snap.devices.selected == first.uuid


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_directory_and_non_media_file_report_codes_and_core_survives(
    core_tester: Core, tmp_path: Path
) -> None:
    core_tester.connect()
    folder = tmp_path / "somedir"
    folder.mkdir()
    text = tmp_path / "notes.txt"
    text.write_text("hello")
    for command in (LoadFiles((folder,)), LoadFiles((text,)), PlayItem("nope")):
        before = len(core_tester.errors())
        core_tester.send(command)
        wait(lambda: len(core_tester.errors()) > before)  # noqa: B023
    assert all(code for code in core_tester.errors())
    assert "playlist_item_not_found" in core_tester.errors()  # M5.2: was invalid_data
    assert not core_tester.adapter.loads
    assert str(tmp_path) not in "".join(e.to_json() for e in core_tester.events)
    core_tester.play(media("ext_sub.mp4"))  # still alive


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@pytest.mark.parametrize(
    "command",
    [
        SelectAudio("a:"),
        SelectAudio("a:-1"),
        SelectAudio("a:x"),
        SelectSubtitle("a:1"),
    ],
    ids=repr,
)
def test_malformed_track_ids(core_tester: Core, command: Any) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    core_tester.send(command)
    wait(lambda: bool(core_tester.errors()))
    assert len(core_tester.adapter.loads) == 1


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_unicode_and_space_paths(core_tester: Core, tmp_path: Path) -> None:
    folder = tmp_path / "Filme și seriale ☃"
    folder.mkdir()
    for name in ("ext_sub.mp4", "audio_two_lang.mkv"):
        shutil.copy(media(name), folder / f"Încă o zi {name}")
    core_tester.connect()
    core_tester.play(folder / "Încă o zi ext_sub.mp4")
    core_tester.play(folder / "Încă o zi audio_two_lang.mkv")
    assert not core_tester.errors()
    assert "Încă o zi" in core_tester.adapter.loads[-1].title  # type: ignore[operator]


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_subtitles_disabled_in_settings(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.service = CoreService(
        CoreDeps(
            discovery=lambda: harness.discovery,
            adapter=lambda: harness.adapter,
            server=lambda _d: _server(harness),
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
        ),
        settings=SettingsSubset(subtitles_enabled=False),
        position_interval=0.0,
    )
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    try:
        harness.connect()
        harness.play(media("ext_sub.mp4"))
        request = harness.adapter.loads[-1]
        assert request.active_track_ids == ()
        assert len(request.tracks) == 4  # still selectable
        assert harness.snap.tracks.subtitle_id is None
    finally:
        harness.service.shutdown()


def _server(harness: Core) -> Any:
    from chromecastplaylist.core.server import MediaServer

    srv = MediaServer("127.0.0.1", service_helpers.RANGE, allow_loopback=True)
    harness.servers.append(srv)
    return srv


def _folder_with_cue(tmp_path: Path, cue_at: int) -> Path:
    folder = tmp_path / "lib"
    folder.mkdir()
    video = folder / "two.mkv"
    shutil.copy(media("audio_two_lang.mkv"), video)
    (folder / "two.srt").write_text(
        f"1\n00:00:{cue_at:02d},000 --> 00:00:{cue_at + 1:02d},000\ncue\n", encoding="utf-8"
    )
    return video


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@pytest.mark.parametrize(
    ("delay", "expected_start"),
    [(3000, "00:00:04.000"), (-3000, ""), (8000, "00:00:09.000")],
    ids=["delay+3s", "delay-3s-clamps-at-0", "delay+8s-target+5s"],
)
def test_delay_plus_restart_seek_moves_cues_by_delay_minus_target(
    core_tester: Core, tmp_path: Path, delay: int, expected_start: str
) -> None:
    video = _folder_with_cue(tmp_path, 6)
    core_tester.connect()
    core_tester.play(video)
    core_tester.send(SelectSubtitle("x:0"))
    wait(lambda: core_tester.adapter.active_tracks == (100,))
    core_tester.send(SetSubtitleDelay(delay))
    wait(
        lambda: (
            len(core_tester.adapter.loads) == 2 and core_tester.snap.state is PlayerState.PLAYING
        )
    )
    core_tester.send(Seek(5.0))
    wait(
        lambda: (
            len(core_tester.adapter.loads) == 3 and core_tester.snap.state is PlayerState.PLAYING
        )
    )
    request = core_tester.adapter.loads[-1]
    assert request.active_track_ids == (100,)
    with urllib.request.urlopen(request.tracks[0].url, timeout=10) as response:  # noqa: S310
        body = response.read().decode()
    # target 5 s: cue at 6 s + delay - offset (M4.7: the measured start of the copied output,
    # the keyframe before the target; M4.3 used the target itself)
    stream = core_tester.service._output and core_tester.service._output.stream
    assert stream is not None and stream.mapper.offset < 5.0
    shift = delay - round(stream.mapper.offset * 1000)
    start_ms = max(6000 + shift, 0)
    stamp = f"00:00:{start_ms // 1000:02d}.{start_ms % 1000:03d}"
    if 7000 + shift <= 0:
        assert "-->" not in body  # a cue that would end before 0 is dropped, not negative
    else:
        assert stamp in body, (body, expected_start)


def _tools(
    tmp_path: Path, *, slow_probe: bool = False, slow_extract: bool = False, realtime: bool = False
) -> FfmpegTools:
    real_ffmpeg, real_ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    assert real_ffmpeg and real_ffprobe
    ffprobe = tmp_path / "ffprobe-wrap"
    ffmpeg = tmp_path / "ffmpeg-wrap"
    ffprobe.write_text(
        "#!/bin/sh\n"
        + ('[ "$1" = -version ] || exec sleep 29.5171\n' if slow_probe else "")
        + f'exec {real_ffprobe} "$@"\n'
    )
    ffmpeg.write_text(
        "#!/bin/sh\n"
        + ('case "$*" in *webvtt*) exec sleep 29.5172;; esac\n' if slow_extract else "")
        + f'exec {real_ffmpeg} {"-re " if realtime else ""}"$@"\n'
    )
    for script in (ffprobe, ffmpeg):
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return FfmpegTools(str(ffmpeg), str(ffprobe), "test", None)


class SlowLoadAdapter(FakeCastAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()

    async def load(self, request: LoadRequest) -> None:
        self.entered.set()
        await asyncio.sleep(60)
        await super().load(request)


def _sleepers() -> list[str]:
    out = subprocess.run(["pgrep", "-af", "sleep 29.517"], capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if "pgrep" not in line]


def _threads() -> set[str]:
    return {t.name for t in threading.enumerate()}


def _make(
    tmp_path: Path, tools: FfmpegTools | None = None, adapter: FakeCastAdapter | None = None
) -> Core:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    if adapter is not None:
        harness.adapter = adapter
    deps = CoreDeps(
        discovery=lambda: harness.discovery,
        adapter=lambda: harness.adapter,
        server=lambda _d: _server(harness),
        subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
        **({"tools": _async(tools)} if tools is not None else {}),
    )
    harness.service = CoreService(deps, position_interval=0.0)
    return harness


def _async(tools: FfmpegTools) -> Callable[[], Any]:
    async def get() -> FfmpegTools:
        return tools

    return get


def _assert_clean(harness: Core, tmp_path: Path, before: set[str]) -> None:
    thread = harness.service._thread
    assert thread is not None and not thread.is_alive()
    assert ffmpeg_children() == []
    assert not ffmpeg_jobs()
    assert not _sleepers()
    assert all(s.port is None for s in harness.servers)
    assert harness.adapter.calls[-1] == ("disconnect",)
    assert harness.discovery.stopped
    assert not list((tmp_path / "temp").rglob("job-*"))
    assert _threads() <= before | {"MainThread"}


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_shutdown_mid_probe(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    before = _threads()
    harness = _make(tmp_path, _tools(tmp_path, slow_probe=True))
    harness.service.start()
    harness.connect()
    harness.send(LoadFiles((media("audio_two_lang.mkv"),)))
    wait(lambda: bool(_sleepers()))
    t0 = time.monotonic()
    harness.service.shutdown()
    assert time.monotonic() - t0 < 10
    _assert_clean(harness, tmp_path, before)
    assert "tasks still running" not in caplog.text


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_shutdown_mid_load_call(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    before = _threads()
    adapter = SlowLoadAdapter()
    harness = _make(tmp_path, _tools(tmp_path, realtime=True), adapter=adapter)
    harness.service.start()
    harness.connect()
    harness.send(LoadFiles((media("audio_two_lang.mkv"),)))
    assert adapter.entered.wait(15)
    wait(lambda: bool(ffmpeg_jobs()))  # the job runs while the LOAD is pending
    harness.service.shutdown()
    _assert_clean(harness, tmp_path, before)
    assert "tasks still running" not in caplog.text
    # M8.3.2 replaced developer decision 4 (device left as is): on_quit "stop" is the default
    assert harness.adapter.calls.count(("stop",)) == 1


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_shutdown_mid_direct_load(tmp_path: Path) -> None:
    before = _threads()
    adapter = SlowLoadAdapter()
    harness = _make(tmp_path, adapter=adapter)
    harness.service.start()
    harness.connect()
    harness.send(LoadFiles((media("ext_sub.mp4"),)))
    assert adapter.entered.wait(15)
    harness.service.shutdown()
    _assert_clean(harness, tmp_path, before)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_shutdown_with_burn_in_transcode_running(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    before = _threads()
    harness = _make(tmp_path)
    harness.service.start()
    harness.connect()
    harness.play(media("sub_pgs.mkv"))
    harness.send(SelectSubtitle("s:2"))
    wait(lambda: len(harness.adapter.loads) == 2 and harness.snap.state is PlayerState.PLAYING)
    assert harness.snap.plan is not None and harness.snap.plan.plan.burn_subtitle_index == 2
    harness.service.shutdown()
    _assert_clean(harness, tmp_path, before)
    assert "tasks still running" not in caplog.text


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_shutdown_with_subtitle_extraction_running(tmp_path: Path) -> None:
    before = _threads()
    harness = _make(tmp_path, _tools(tmp_path, slow_extract=True))
    harness.service.start()
    harness.connect()
    harness.send(LoadFiles((media("sub_srt.mkv"),)))
    wait(lambda: bool(_sleepers()) and harness.snap.state is PlayerState.LOADING)
    assert not harness.adapter.loads  # extraction happens before LOAD is sent
    t0 = time.monotonic()
    harness.service.shutdown()
    assert time.monotonic() - t0 < 10
    _assert_clean(harness, tmp_path, before)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
@pytest.mark.parametrize("state", ["idle", "stopped", "finished", "paused", "no_device"])
def test_shutdown_in_other_states(tmp_path: Path, state: str) -> None:
    before = _threads()
    harness = _make(tmp_path)
    harness.service.start()
    if state != "no_device":
        harness.connect()
    if state in ("stopped", "finished", "paused"):
        harness.play(media("audio_two_lang.mkv"))
        if state == "stopped":
            harness.send(Stop())
            wait(lambda: harness.snap.state is PlayerState.IDLE)
        elif state == "finished":
            harness.on_loop(harness.adapter.simulate_end_of_media)
            wait(lambda: harness.snap.state is PlayerState.FINISHED)
        else:
            harness.send(Pause())
            wait(lambda: harness.snap.state is PlayerState.PAUSED)
    harness.service.shutdown()
    if state == "no_device":
        assert ffmpeg_children() == [] and not harness.service._thread.is_alive()  # type: ignore[union-attr]
    else:
        _assert_clean(harness, tmp_path, before)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_shutdown_twice_and_concurrently(core_tester: Core) -> None:
    core_tester.connect()
    core_tester.play(media("ext_sub.mp4"))
    threads = [threading.Thread(target=core_tester.service.shutdown) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
        assert not thread.is_alive()
    core_tester.service.shutdown()
    assert core_tester.adapter.calls.count(("disconnect",)) == 1


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_start_failure_is_raised_and_leaves_no_thread(tmp_path: Path) -> None:
    before = _threads()
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.discovery.start_error = RuntimeError("no network")
    with pytest.raises(RuntimeError, match="no network"):
        harness.service.start()
    assert _threads() <= before | {"MainThread"}
    harness.service.shutdown()


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_info_logs_hold_no_path_url_or_token(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    harness = _make(tmp_path)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    secret = tmp_path / "Private Folder"
    secret.mkdir()
    video = secret / "secret-title.mkv"
    shutil.copy(media("audio_two_lang.mkv"), video)
    (secret / "secret-title.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nx\n")
    harness.connect()
    harness.play(video)
    harness.send(Seek(4.0))
    wait(lambda: len(harness.adapter.loads) == 2 and harness.snap.state is PlayerState.PLAYING)
    harness.send(SetSubtitleDelay(1000), SelectAudio("a:2"))
    wait(lambda: len(harness.adapter.loads) >= 3)
    urls = [r.url for r in harness.adapter.loads] + [
        t.url for r in harness.adapter.loads for t in r.tracks
    ]
    harness.send(LoadFiles((secret / "absent.mkv",)))
    wait(lambda: "media_not_found" in harness.errors())
    harness.service.shutdown()
    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.INFO)
    assert text
    assert str(tmp_path) not in text and "Private Folder" not in text
    for url in urls:
        token = re.findall(r"[0-9A-Za-z_-]{16,}", url)[0]  # the media URL's last segment is it
        assert url not in text
        assert token not in text
    assert "http://" not in text and "127.0.0.1" not in text
    assert "".join(e.to_json() for e in harness.events).count(str(tmp_path)) == 0


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_delay_helpers_defaults_unchanged_and_limit_none_lifts_the_range(tmp_path: Path) -> None:
    vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\n"
    over = MAX_DELAY_MS + 1
    for bad in (over, -over):
        with pytest.raises(InvalidDataError):
            check_delay(bad)
        with pytest.raises(InvalidDataError):
            shift_vtt(vtt, bad)
        with pytest.raises(InvalidDataError):
            shifted_file(SubtitleCache(tmp_path / "c"), tmp_path / "x.vtt", bad)
    assert check_delay(MAX_DELAY_MS) == MAX_DELAY_MS
    assert check_delay(over, None) == over
    assert check_delay(-over, limit=None) == -over
    for junk in (True, 1.5, "1"):
        with pytest.raises(InvalidDataError):
            check_delay(junk, None)  # type: ignore[arg-type]
    assert "00:11:41.000" in shift_vtt(vtt, 700_000, limit=None)
    file = tmp_path / "a.vtt"
    file.write_text(vtt)
    cache = SubtitleCache(tmp_path / "c2")
    moved = shifted_file(cache, file, 700_000, limit=None)
    assert "00:11:41.000" in moved.read_text()
    # the cache key must not mix a limited and an unlimited request for the same offset
    with pytest.raises(InvalidDataError):
        shifted_file(cache, file, 700_000)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_restarting_stream_prepare_default_is_unchanged() -> None:
    import inspect

    from chromecastplaylist.core.seek import RestartingStream

    param = inspect.signature(RestartingStream.__init__).parameters["prepare"]
    assert param.default is None


def _bad_file(tmp_path: Path) -> Path:
    bad = tmp_path / "not media.mkv"
    bad.write_bytes(b"this is not a video\n" * 50)
    return bad


def _assert_nothing_current(core_tester: Core) -> None:
    snap = core_tester.snap
    assert snap.state is PlayerState.IDLE
    assert snap.plan is None
    assert snap.tracks.available == () and snap.tracks.audio_id is None
    assert core_tester.service._output is None
    assert not ffmpeg_jobs()


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@pytest.mark.parametrize("where", ["playing", "paused"])
def test_next_onto_an_unreadable_item_leaves_nothing_current(
    core_tester: Core, tmp_path: Path, where: str
) -> None:
    core_tester.connect()
    core_tester.send(
        LoadFiles((media("audio_two_lang.mkv"), tmp_path / "missing.mkv", media("ext_sub.mp4")))
    )
    wait(lambda: core_tester.snap.state is PlayerState.PLAYING)
    if where == "paused":
        core_tester.send(Pause())
        wait(lambda: core_tester.snap.state is PlayerState.PAUSED)
    stops = len(core_tester.calls("stop"))
    core_tester.send(Next())
    wait(lambda: "media_not_found" in core_tester.errors())
    settle(core_tester)
    _assert_nothing_current(core_tester)
    assert len(core_tester.calls("stop")) == stops + 1  # the session of the old item was ended once
    assert core_tester.snap.queue.current_item_id == core_tester.snap.queue.entries[1].item_id
    # Next again moves on to the good third item
    core_tester.send(Next())
    wait(lambda: core_tester.snap.state is PlayerState.PLAYING)
    assert core_tester.snap.queue.current_item_id == core_tester.snap.queue.entries[2].item_id


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@pytest.mark.parametrize(
    ("command", "code"),
    [
        (SelectAudio("a:1"), "nothing_loaded"),
        (SelectSubtitle(None), "nothing_loaded"),
        (SelectSubtitle("s:2"), "nothing_loaded"),
        (SetSubtitleDelay(500), "nothing_loaded"),
        (Reload(), "nothing_loaded"),
        (Seek(2.0), "nothing_loaded"),
    ],
)
def test_after_a_failed_open_track_commands_report_nothing_loaded(
    core_tester: Core, tmp_path: Path, command: Any, code: str
) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    core_tester.send(LoadFiles((tmp_path / "missing.mkv",)))
    wait(lambda: "media_not_found" in core_tester.errors())
    settle(core_tester)
    loads = len(core_tester.adapter.loads)
    core_tester.send(command)
    wait(lambda: code in core_tester.errors())
    settle(core_tester)
    assert len(core_tester.adapter.loads) == loads
    _assert_nothing_current(core_tester)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_play_after_a_failed_open_retries_the_failing_item_and_stays_idle(
    core_tester: Core, tmp_path: Path
) -> None:
    core_tester.connect()
    core_tester.play(media("audio_two_lang.mkv"))
    core_tester.send(LoadFiles((tmp_path / "missing.mkv",)))
    wait(lambda: core_tester.errors().count("media_not_found") == 1)
    core_tester.send(Play())
    wait(lambda: core_tester.errors().count("media_not_found") == 2)
    settle(core_tester)
    _assert_nothing_current(core_tester)
    # the file appears: Play now works
    shutil.copy(media("ext_sub.mp4"), tmp_path / "missing.mkv")
    core_tester.send(Play())
    wait(lambda: core_tester.snap.state is PlayerState.PLAYING)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_non_media_file_while_a_burn_in_transcode_runs(core_tester: Core, tmp_path: Path) -> None:
    core_tester.connect()
    core_tester.play(media("sub_pgs.mkv"), _bad_file(tmp_path))
    core_tester.send(SelectSubtitle("s:2"))
    wait(
        lambda: (
            len(core_tester.adapter.loads) == 2 and core_tester.snap.state is PlayerState.PLAYING
        )
    )
    assert len(ffmpeg_jobs()) == 1
    core_tester.send(Next())
    wait(lambda: any(e for e in core_tester.errors() if e != "nothing_loaded"))
    settle(core_tester, 1.0)
    _assert_nothing_current(core_tester)
    assert core_tester.service._media is None  # type: ignore[attr-defined]


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_failed_open_without_a_session_sends_no_stop(core_tester: Core, tmp_path: Path) -> None:
    core_tester.connect()
    core_tester.send(LoadFiles((tmp_path / "missing.mkv",)))
    wait(lambda: "media_not_found" in core_tester.errors())
    settle(core_tester)
    assert core_tester.calls("stop") == []
    _assert_nothing_current(core_tester)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_failed_open_with_no_device_reports_cast_not_connected(
    core_tester: Core, tmp_path: Path
) -> None:
    core_tester.send(LoadFiles((media("ext_sub.mp4"),)))
    wait(lambda: bool(core_tester.errors()))
    settle(core_tester)
    assert core_tester.errors() == ["cast_no_device"]  # M6.15.3: no device found to connect to
    assert core_tester.snap.state is PlayerState.DISCONNECTED and core_tester.snap.plan is None
    assert core_tester.adapter.loads == []
    core_tester.connect()
    core_tester.send(Play())
    wait(lambda: core_tester.snap.state is PlayerState.PLAYING)


class SlowStopAdapter(FakeCastAdapter):
    """STOP takes 0.6 s, so a newer load can arrive while a failed open is ending its session."""

    async def stop(self) -> None:
        await asyncio.sleep(0.6)
        await super().stop()


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_newer_load_cancels_a_failed_open_that_is_stopping_the_device(
    tmp_path: Path,
) -> None:
    adapter = SlowStopAdapter()
    harness = _make(tmp_path, _tools(tmp_path, realtime=True), adapter=adapter)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    try:
        harness.connect()
        harness.play(media("audio_two_lang.mkv"))
        harness.send(LoadFiles((tmp_path / "missing.mkv",)))
        wait(lambda: "media_not_found" in harness.errors())  # now inside the slow STOP
        loads = len(adapter.loads)
        harness.send(LoadFiles((media("ext_sub.mp4"),)))
        wait(lambda: len(adapter.loads) > loads and harness.snap.state is PlayerState.PLAYING)
        settle(harness, 1.5)
        # the newer load wins; no STOP lands after its LOAD
        names = [c[0] for c in adapter.calls]
        assert (
            names[-1] != "stop" and names[names.index("load", len(names) - 2) :].count("stop") == 0
        )
        assert harness.snap.state is PlayerState.PLAYING
        assert harness.snap.plan is not None
    finally:
        harness.service.shutdown()
    assert ffmpeg_children() == []


def _selective_probe_tools(tmp_path: Path) -> FfmpegTools:
    """ffprobe hangs (a marker sleep) for any path containing 'slowbad', else real."""
    real_ffmpeg, real_ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    assert real_ffmpeg and real_ffprobe
    ffprobe, ffmpeg = tmp_path / "ffprobe-sel", tmp_path / "ffmpeg-sel"
    ffprobe.write_text(
        f'#!/bin/sh\ncase "$*" in *slowbad*) exec sleep 29.5173;; esac\nexec {real_ffprobe} "$@"\n'
    )
    ffmpeg.write_text(f'#!/bin/sh\nexec {real_ffmpeg} -re "$@"\n')
    for script in (ffprobe, ffmpeg):
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return FfmpegTools(str(ffmpeg), str(ffprobe), "test", None)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@pytest.mark.parametrize("from_playing", [True, False])
def test_newer_load_interrupts_a_slow_probe_no_stray_stop_and_no_leak(
    tmp_path: Path, from_playing: bool
) -> None:
    before = _threads()
    slow = tmp_path / "slowbad.mkv"
    shutil.copy(media("audio_two_lang.mkv"), slow)
    harness = _make(tmp_path, _selective_probe_tools(tmp_path))
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    harness.connect()
    if from_playing:
        harness.play(media("audio_two_lang.mkv"))
    harness.send(LoadFiles((slow,)))
    wait(lambda: bool(_sleepers()))
    loads = len(harness.adapter.loads)
    stops_before = len(harness.calls("stop"))
    harness.send(LoadFiles((media("ext_sub.mp4"),)))
    wait(lambda: len(harness.adapter.loads) > loads and harness.snap.state is PlayerState.PLAYING)
    settle(harness, 0.8)
    assert not _sleepers()  # the cancelled probe was killed
    assert len(harness.calls("stop")) == stops_before  # no STOP from the interrupted open
    assert [c[0] for c in harness.adapter.calls][-1] != "stop"
    assert harness.errors() == []  # a cancel is not an error
    assert harness.snap.state is PlayerState.PLAYING and harness.snap.plan is not None
    harness.service.shutdown()
    _assert_clean(harness, tmp_path, before)


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_failed_open_then_newer_good_load_while_probe_of_third_is_slow(
    tmp_path: Path,
) -> None:
    """A fails (missing), B slow probe, C good: only C's load reaches the device."""
    before = _threads()
    slow = tmp_path / "slowbad.mkv"
    shutil.copy(media("audio_two_lang.mkv"), slow)
    harness = _make(tmp_path, _selective_probe_tools(tmp_path))
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    harness.connect()
    harness.send(LoadFiles((tmp_path / "missing.mkv", slow, media("ext_sub.mp4"))))
    wait(lambda: "media_not_found" in harness.errors())
    harness.send(Next())  # onto the slow one
    wait(lambda: bool(_sleepers()))
    harness.send(Next())  # onto the good one: cancels the slow probe
    wait(lambda: harness.snap.state is PlayerState.PLAYING)
    settle(harness, 0.5)
    assert len(harness.adapter.loads) == 1 and not _sleepers()
    harness.service.shutdown()
    _assert_clean(harness, tmp_path, before)


def _rapid_round(base: Path, racing_dispatch: bool) -> None:
    base.mkdir(parents=True, exist_ok=True)
    harness = _make(base, _tools(base))
    harness.service.start()
    harness.connect()
    harness.send(LoadFiles((media("audio_two_lang.mkv"), media("ext_sub.mp4"))))
    harness.send(Next(), Previous(), Seek(1.0), Seek(2.0), Seek(3.0), Next(), Stop())
    harness.send(LoadFiles((media("ext_sub.mp4"),)), Reload(), Reload())
    threads = [
        threading.Thread(target=harness.service.dispatch, args=(Seek(1.0),))
        for _ in range(8 if racing_dispatch else 0)
    ]
    for t in threads:
        t.start()
    harness.service.shutdown()
    for t in threads:
        t.join()


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_no_unawaited_coroutine_under_rapid_commands_and_shutdown(
    tmp_path: Path, recwarn: pytest.WarningsRecorder
) -> None:
    import gc

    for round_ in range(4):
        _rapid_round(tmp_path / f"r{round_}", bool(round_ % 2))
    gc.collect()
    bad = [str(w.message) for w in recwarn if "never awaited" in str(w.message)]
    assert bad == []
    assert ffmpeg_children() == []


def _subscribe_often(service: CoreService, results: list[str]) -> None:
    for _ in range(50):
        try:
            service.subscribe(lambda _e: None)()
            results.append("ok")
        except RuntimeError:
            results.append("raised")
        except BaseException as exc:  # anything else is a defect
            results.append(f"BAD {exc!r}")


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
def test_subscribe_racing_shutdown_never_hangs_or_leaks(tmp_path: Path) -> None:
    for i in range(5):
        harness = _make(tmp_path / f"s{i}")
        harness.service.start()
        results: list[str] = []
        threads = [
            threading.Thread(target=_subscribe_often, args=(harness.service, results))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        harness.service.shutdown()
        for t in threads:
            t.join(10)
            assert not t.is_alive()
        assert not [r for r in results if r.startswith("BAD")], results
        with pytest.raises(RuntimeError):
            harness.service.subscribe(lambda _e: None)


# ---- from test_service_m47.py ------------------------------------------------------
# M4.7: subtitle cues after a restart seek follow the measured output offset.
#
# End to end with ``FakeCastAdapter``, the real media server and real ffmpeg on the generated
# fixtures (2 s GOP). The "dialogue" time of a cue is its time in the source file; on the device a
# cue at receiver time ``r`` shows with the video frame at media time ``r + start``, where ``start``
# is the earliest packet of the output (the Gen1 starts its clock there, M2.6). ``start`` is read
# here with a plain ffprobe over the whole output, independent of the stream's own measurement.

pytestmark_m47 = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")


def seek_and_fetch(core: Core, target: float) -> tuple[dict[str, float], float]:
    loads = len(core.adapter.loads)
    core.send(Seek(target))
    wait(lambda: len(core.adapter.loads) == loads + 1 and core.snap.state is PlayerState.PLAYING)
    start = output_start(output_path(core), target)
    _, body = fetch(core.adapter.loads[-1].tracks[0].url)
    return cue_starts(body), start


@pytestmark_m47
@pytest.mark.parametrize("target", [4.0, 4.15, 5.0, 6.15, 7.9])
def test_cues_follow_the_keyframe_start_of_copied_video(
    core: Core, tmp_path: Path, target: float
) -> None:
    play_with_subtitles(core, with_srt(tmp_path, "audio_two_lang.mkv"))
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and plan.mode is PlayMode.REMUX  # video copied
    cues, start = seek_and_fetch(core, target)
    assert target - start < 2.0 + COPY_TOLERANCE  # within one GOP of the target
    check_cues(cues, start, 0.0, COPY_TOLERANCE)


@pytestmark_m47
@pytest.mark.parametrize("target", [5.0, 6.15])
def test_the_old_target_rule_would_be_early_here(core: Core, tmp_path: Path, target: float) -> None:
    play_with_subtitles(core, with_srt(tmp_path, "audio_two_lang.mkv"))
    cues, start = seek_and_fetch(core, target)
    assert target - start > 0.5  # the copied output starts well before the target
    cue = cues["cue 7"]
    assert cue + start == pytest.approx(7.0, abs=COPY_TOLERANCE)
    assert abs(cue - (7.0 - target)) > 0.5  # what the M4.3 rule (shift by -target) served


@pytestmark_m47
def test_reencoded_video_stays_exact(core: Core, tmp_path: Path) -> None:
    play_with_subtitles(core, with_srt(tmp_path, "video_hevc_8bit.mp4"))
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and plan.mode is PlayMode.VIDEO_TRANSCODE
    cues, start = seek_and_fetch(core, 5.0)
    # the copied audio can start before the target (its earliest packet sets the clock): the
    # cues follow that start exactly, as they follow the keyframe start of copied video
    check_cues(cues, start, 0.0, EXACT_TOLERANCE)


@pytestmark_m47
@pytest.mark.parametrize("delay_ms", [2000, -1500])
def test_the_user_delay_is_still_applied(core: Core, tmp_path: Path, delay_ms: int) -> None:
    play_with_subtitles(core, with_srt(tmp_path, "audio_two_lang.mkv"))
    core.send(SetSubtitleDelay(delay_ms))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    cues, start = seek_and_fetch(core, 5.0)
    check_cues(cues, start, delay_ms / 1000, COPY_TOLERANCE)
    assert core.snap.tracks.subtitle_delay_ms == delay_ms


@pytestmark_m47
def test_direct_play_moves_cues_by_the_delay_only(core: Core, tmp_path: Path) -> None:
    play_with_subtitles(core, with_srt(tmp_path, "ext_sub.mp4"))
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and plan.mode is PlayMode.DIRECT
    core.send(SetSubtitleDelay(500))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    _, body = fetch(core.adapter.loads[-1].tracks[0].url)
    assert cue_starts(body)["cue 6"] == pytest.approx(6.5, abs=0.001)


@pytestmark_m47
def test_a_fetch_before_the_offset_is_measured_waits_for_it(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    play_with_subtitles(core, with_srt(tmp_path, "audio_two_lang.mkv"))
    gate = Gate(monkeypatch)
    try:
        core.send(Seek(5.0))
        wait(lambda: len(core.adapter.loads) == 2 and gate.calls > 0)
        url = core.adapter.loads[-1].tracks[0].url
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            pending = pool.submit(fetch, url)
            time.sleep(0.5)
            assert not pending.done()  # no cues shifted by the bare target
            gate.open.set()
            _, body = pending.result(20)
    finally:
        gate.open.set()
    start = output_start(output_path(core), 5.0)
    assert 5.0 - start > 0.5
    check_cues(cue_starts(body), start, 0.0, COPY_TOLERANCE)  # not shifted by the bare target


@pytestmark_m47
def test_a_fetch_for_a_superseded_load_is_refused(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    play_with_subtitles(core, with_srt(tmp_path, "audio_two_lang.mkv"))
    gate = Gate(monkeypatch)
    try:
        core.send(Seek(5.0))
        wait(lambda: len(core.adapter.loads) == 2 and gate.calls > 0)
        old = core.adapter.loads[-1].tracks[0].url
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            pending = pool.submit(fetch, old)
            time.sleep(0.3)
            core.send(Seek(7.0))  # restart: the old output and its tracks are gone
            with pytest.raises(urllib.error.HTTPError) as caught:
                pending.result(20)
        assert caught.value.code == 404  # no stale cues from the old offset
    finally:
        gate.open.set()
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    _, body = fetch(core.adapter.loads[-1].tracks[0].url)
    check_cues(cue_starts(body), output_start(output_path(core), 7.0), 0.0, COPY_TOLERANCE)


@pytestmark_m47
def test_a_measurement_that_gives_up_falls_back_to_the_target(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(_path: Path) -> dict[int, float]:
        raise ProbeError("unreadable")

    play_with_subtitles(core, with_srt(tmp_path, "audio_two_lang.mkv"))
    monkeypatch.setattr(seek, "first_packet_times", broken)
    monkeypatch.setattr(seek, "MEASURE_FOR_S", 0.5)
    cues, _ = seek_and_fetch(core, 5.0)
    assert cues["cue 6"] == pytest.approx(1.0, abs=0.001)  # target: up to one GOP early


# ---- from test_service_m47_tester.py -----------------------------------------------
# M4.7 tester: break-it tests for the lazy, measured subtitle shift.
#
# Same method as ``test_service_m47.py`` (real ffmpeg, ``FakeCastAdapter``, real media server).
# A cue at receiver time ``r`` shows with media time ``r + start``; ``start`` is read with ffprobe
# from the output itself.

pytestmark_m47_tester = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")


@pytest.fixture
def core_m47_tester(tmp_path: Path) -> Iterator[Core]:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    yield harness
    harness.service.shutdown()
    assert ffmpeg_children() == []


def any_cues(vtt: bytes) -> dict[str, float]:
    """First line of each cue's text -> start (s), for fixtures with their own cue texts."""
    found = re.findall(r"(?:(\d+):)?(\d+):(\d+)\.(\d+) --> [^\n]+\n([^\n]+)", vtt.decode())
    return {
        t: int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000 for h, m, s, ms, t in found
    }


def status(url: str) -> int:
    try:
        fetch(url)
        return 200
    except urllib.error.HTTPError as exc:
        return exc.code


@pytestmark_m47_tester
def test_fully_reencoded_video_and_audio_stay_exact(core_m47_tester: Core, tmp_path: Path) -> None:
    """MPEG-2 + MP2 are both re-encoded: video_transcode with a transcoded audio track."""
    play_with_subtitles(core_m47_tester, with_srt(tmp_path, "video_mpeg2.mpg"))
    assert core_m47_tester.snap.plan is not None
    plan = core_m47_tester.snap.plan.plan
    assert plan.mode is PlayMode.VIDEO_TRANSCODE
    assert plan.video_codec != COPY and plan.audio_codec != COPY
    for target in (5.0, 6.15):
        want = len(core_m47_tester.adapter.loads) + 1
        core_m47_tester.send(Seek(target))
        wait(
            lambda w=want: (
                len(core_m47_tester.adapter.loads) == w
                and core_m47_tester.snap.state is PlayerState.PLAYING
            )
        )
        start = output_start(output_path(core_m47_tester), target)
        assert target - start < 0.1  # nothing is copied: the output starts at the target
        _, body = fetch(core_m47_tester.adapter.loads[-1].tracks[0].url)
        check_cues(cue_starts(body), start, 0.0, EXACT_TOLERANCE)
        assert cue_starts(body)["cue 7"] == pytest.approx(7.0 - target, abs=EXACT_TOLERANCE)


@pytestmark_m47_tester
@pytest.mark.parametrize("target", [0.0, 9.5])
def test_seek_to_the_edges(core_m47_tester: Core, tmp_path: Path, target: float) -> None:
    play_with_subtitles(core_m47_tester, with_srt(tmp_path, "audio_two_lang.mkv"))
    loads = len(core_m47_tester.adapter.loads)
    core_m47_tester.send(Seek(target))
    wait(lambda: len(core_m47_tester.adapter.loads) == loads + 1)
    wait(lambda: core_m47_tester.snap.state is PlayerState.PLAYING)
    start = output_start(output_path(core_m47_tester), target)
    _, body = fetch(core_m47_tester.adapter.loads[-1].tracks[0].url)
    check_cues(cue_starts(body), start, 0.0, COPY_TOLERANCE)


@pytestmark_m47_tester
def test_stop_while_a_fetch_waits_ends_the_fetch(
    core_m47_tester: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    play_with_subtitles(core_m47_tester, with_srt(tmp_path, "audio_two_lang.mkv"))
    gate = Gate(monkeypatch)
    try:
        core_m47_tester.send(Seek(5.0))
        wait(lambda: len(core_m47_tester.adapter.loads) == 2 and gate.calls > 0)
        url = core_m47_tester.adapter.loads[-1].tracks[0].url
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            pending = pool.submit(fetch, url)
            time.sleep(0.3)
            assert not pending.done()
            core_m47_tester.send(Stop())
            try:
                body = pending.result(8)[1]
            except urllib.error.HTTPError as exc:
                assert exc.code in (404, 503)
            else:  # a 200 after Stop is tolerated only if the cues are not the bare-target ones
                assert b"cue" in body
    finally:
        gate.open.set()
    wait(lambda: core_m47_tester.snap.state is PlayerState.IDLE)
    wait(lambda: ffmpeg_children() == [])


@pytestmark_m47_tester
def test_parallel_fetches_during_the_measurement_get_the_same_cues(
    core_m47_tester: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    play_with_subtitles(core_m47_tester, with_srt(tmp_path, "audio_two_lang.mkv"))
    gate = Gate(monkeypatch)
    try:
        core_m47_tester.send(Seek(5.0))
        wait(lambda: len(core_m47_tester.adapter.loads) == 2 and gate.calls > 0)
        url = core_m47_tester.adapter.loads[-1].tracks[0].url
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            pending = [pool.submit(fetch, url) for _ in range(12)]
            time.sleep(0.4)
            assert not any(p.done() for p in pending)
            gate.open.set()
            bodies = {p.result(20)[1] for p in pending}
    finally:
        gate.open.set()
    assert len(bodies) == 1
    start = output_start(output_path(core_m47_tester), 5.0)
    check_cues(cue_starts(bodies.pop()), start, 0.0, COPY_TOLERANCE)
    _, again = fetch(url)  # the cached file is intact
    check_cues(cue_starts(again), start, 0.0, COPY_TOLERANCE)


@pytestmark_m47_tester
def test_a_seek_burst_serves_cues_of_the_last_load_only(
    core_m47_tester: Core, tmp_path: Path
) -> None:
    play_with_subtitles(core_m47_tester, with_srt(tmp_path, "audio_two_lang.mkv"))
    core_m47_tester.send(Seek(3.0), Seek(5.0), Seek(7.0), Seek(4.0), Seek(6.15))
    wait(
        lambda: (
            core_m47_tester.snap.state is PlayerState.PLAYING
            and len(core_m47_tester.adapter.loads) >= 2
        )
    )
    time.sleep(1.0)  # let a superseded load finish its cancellation
    last = core_m47_tester.adapter.loads[-1]
    start = output_start(output_path(core_m47_tester), 6.15)
    codes = {
        load.url: status(load.tracks[0].url)
        for load in core_m47_tester.adapter.loads
        if load.tracks
    }
    for load in core_m47_tester.adapter.loads[:-1]:
        if load.url != last.url:
            assert codes[load.url] == 404, codes  # never cues for another load's offset
    assert codes[last.url] == 200
    check_cues(cue_starts(fetch(last.tracks[0].url)[1]), start, 0.0, COPY_TOLERANCE)


@pytestmark_m47_tester
def test_audio_switch_after_a_seek_follows_the_new_output(
    core_m47_tester: Core, tmp_path: Path
) -> None:
    play_with_subtitles(core_m47_tester, with_srt(tmp_path, "audio_two_lang.mkv"))
    core_m47_tester.send(Seek(5.0))
    wait(
        lambda: (
            len(core_m47_tester.adapter.loads) == 2
            and core_m47_tester.snap.state is PlayerState.PLAYING
        )
    )
    core_m47_tester.send(SelectAudio("a:2"))
    wait(
        lambda: (
            len(core_m47_tester.adapter.loads) == 3
            and core_m47_tester.snap.state is PlayerState.PLAYING
        )
    )
    load = core_m47_tester.adapter.loads[-1]
    assert core_m47_tester.snap.plan is not None and core_m47_tester.snap.plan.command
    ss = re.search(r"-ss (\S+)", core_m47_tester.snap.plan.command)
    assert ss
    target = float(ss.group(1))
    assert target > 4.0  # resumed near the position, not 0
    start = output_start(output_path(core_m47_tester), target)
    _, body = fetch(load.tracks[0].url)
    check_cues(cue_starts(body), start, 0.0, COPY_TOLERANCE)


@pytestmark_m47_tester
def test_burn_in_switch_after_a_seek_keeps_text_cues_aligned(
    core_m47_tester: Core, tmp_path: Path
) -> None:
    folder = tmp_path / "lib"
    folder.mkdir()
    video = folder / "clip.mkv"
    shutil.copy(media("sub_mixed_text_bitmap.mkv"), video)
    core_m47_tester.connect()
    core_m47_tester.play(video)
    wait(lambda: len(core_m47_tester.adapter.active_tracks) == 1)  # the default embedded SRT
    base = any_cues(fetch(core_m47_tester.adapter.loads[-1].tracks[0].url)[1])
    assert base
    core_m47_tester.send(Seek(3.0))  # direct play: a native seek, no reload
    wait(lambda: bool(core_m47_tester.calls("seek")))
    n = len(core_m47_tester.adapter.loads)
    core_m47_tester.send(SelectSubtitle("s:4"))  # the PGS track: burn-in, a video transcode
    wait(
        lambda: (
            len(core_m47_tester.adapter.loads) == n + 1
            and core_m47_tester.snap.state is PlayerState.PLAYING
        )
    )
    assert core_m47_tester.snap.plan is not None
    plan = core_m47_tester.snap.plan.plan
    assert plan.burn_subtitle_index is not None
    load = core_m47_tester.adapter.loads[-1]
    assert core_m47_tester.snap.plan and core_m47_tester.snap.plan.command
    target = float(re.search(r"-ss (\S+)", core_m47_tester.snap.plan.command)[1])  # type: ignore[index]
    start = output_start(output_path(core_m47_tester), target)
    for track in load.tracks[:1]:  # the SRT; the ASS track has its own markup
        for text, t in any_cues(fetch(track.url)[1]).items():
            if base[text] < start:
                continue  # started before the output: cut at 0
            assert t + start == pytest.approx(base[text], abs=EXACT_TOLERANCE + 0.2), (text, t)


@pytestmark_m47_tester
def test_a_delay_change_while_a_fetch_waits_refuses_the_old_fetch(
    core_m47_tester: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    play_with_subtitles(core_m47_tester, with_srt(tmp_path, "audio_two_lang.mkv"))
    gate = Gate(monkeypatch)
    try:
        core_m47_tester.send(Seek(5.0))
        wait(lambda: len(core_m47_tester.adapter.loads) == 2 and gate.calls > 0)
        old = core_m47_tester.adapter.loads[-1].tracks[0].url
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            pending = pool.submit(fetch, old)
            time.sleep(0.3)
            core_m47_tester.send(SetSubtitleDelay(1000))
            with pytest.raises(urllib.error.HTTPError) as caught:
                pending.result(20)
        assert caught.value.code == 404
    finally:
        gate.open.set()
    wait(
        lambda: (
            len(core_m47_tester.adapter.loads) == 3
            and core_m47_tester.snap.state is PlayerState.PLAYING
        )
    )
    load = core_m47_tester.adapter.loads[-1]
    assert core_m47_tester.snap.plan and core_m47_tester.snap.plan.command
    target = float(re.search(r"-ss (\S+)", core_m47_tester.snap.plan.command)[1])  # type: ignore[index]
    start = output_start(output_path(core_m47_tester), target)
    check_cues(cue_starts(fetch(load.tracks[0].url)[1]), start, 1.0, COPY_TOLERANCE)


@pytestmark_m47_tester
def test_shutdown_while_a_fetch_waits_does_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    gate = Gate(monkeypatch)
    try:
        play_with_subtitles(harness, with_srt(tmp_path, "audio_two_lang.mkv"))
        harness.send(Seek(5.0))
        wait(lambda: len(harness.adapter.loads) == 2 and gate.calls > 0)
        url = harness.adapter.loads[-1].tracks[0].url
        outcome: list[object] = []

        def get() -> None:
            try:
                outcome.append(fetch(url))
            except Exception as exc:
                outcome.append(exc)

        thread = threading.Thread(target=get)
        thread.start()
        time.sleep(0.3)
        begun = time.monotonic()
        harness.service.shutdown()
        assert time.monotonic() - begun < 6.0
        thread.join(8)
        assert not thread.is_alive() and outcome
    finally:
        gate.open.set()
    assert ffmpeg_children() == []


# ---- from test_service_m66.py ------------------------------------------------------
# M6.6.2: the Qt-only full-path ffmpeg command query, and the "Why transcoding?" panel built
# from a real transcode plan (FakeCastAdapter; no device).


@pytest.fixture
def core_m66(tmp_path: Path) -> Iterator[Core]:
    harness = _start(tmp_path, tick_interval=0.05, reconnect=SLOW)
    yield harness
    harness.service.shutdown()


def _wire(core_m66: Core) -> str:
    """Everything a web client could see: the snapshot and every event, as JSON."""
    return core_m66.snap.to_json() + "".join(e.to_json() for e in core_m66.events)


def test_full_command_has_full_paths_and_the_web_snapshot_has_none(
    core_m66: Core, tmp_path: Path
) -> None:
    path = _hidden_copy(tmp_path, "audio_two_lang.mkv")
    core_m66.connect()
    core_m66.play(path)
    full = core_m66.service.ffmpeg_command()
    assert full is not None
    assert full == format_command(_job_command(core_m66))
    assert str(path) in shlex.split(full)  # the real input path, directories and all
    assert _plan(core_m66.snap).command is not None and HIDDEN not in _plan(core_m66.snap).command
    wire = _wire(core_m66)
    assert HIDDEN not in wire and str(tmp_path) not in wire  # the web snapshot: names only


def test_full_command_follows_the_plan(core_m66: Core) -> None:
    core_m66.connect()
    core_m66.play(media("audio_two_lang.mkv"), media("ext_sub.mp4"))
    first = core_m66.service.ffmpeg_command()
    assert first is not None
    core_m66.send(SelectAudio("a:2"))
    wait(lambda: len(core_m66.adapter.loads) == 2 and core_m66.snap.state is PlayerState.PLAYING)
    second = core_m66.service.ffmpeg_command()
    assert second is not None and second != first
    assert second == format_command(_job_command(core_m66))
    core_m66.send(Next())  # direct: no ffmpeg, the old command must not linger
    wait(lambda: len(core_m66.adapter.loads) == 3 and core_m66.snap.state is PlayerState.PLAYING)
    assert _plan(core_m66.snap).plan.mode is PlayMode.DIRECT
    assert core_m66.service.ffmpeg_command() is None


def test_full_command_is_none_before_anything_plays(core_m66: Core) -> None:
    assert core_m66.service.ffmpeg_command() is None
    assert not any(isinstance(e, PlanChanged) for e in core_m66.events)


@pytest.mark.gui
def test_panel_shows_the_reasons_of_a_transcode_fixture(
    qtbot: Any, core_m66: Core, tmp_path: Path
) -> None:
    path = _hidden_copy(tmp_path, "audio_two_lang.mkv")
    core_m66.connect()
    core_m66.play(path)
    info = _plan(core_m66.snap)
    assert info.plan.mode is not PlayMode.DIRECT and info.reasons
    dialog = PlanDialog()
    qtbot.addWidget(dialog)
    dialog.show_plan(info, core_m66.service.ffmpeg_command())
    for reason in info.reasons:
        assert reason in dialog.reasons.text()
    assert str(path) in shlex.split(dialog.command.toPlainText())  # full path shown
    dialog.copy_button.click()
    assert QGuiApplication.clipboard().text() == core_m66.service.ffmpeg_command()


# ---- from test_m66_tester.py -------------------------------------------------------
# M6.6 tester: freshness of CoreService.ffmpeg_command() against snapshot().plan.


@pytest.fixture
def core_m66_tester(tmp_path: Path) -> Iterator[Core]:
    harness = _start(tmp_path, tick_interval=0.05, reconnect=SLOW)
    yield harness
    harness.service.shutdown()


def _paired(core_m66_tester: Core) -> None:
    info = core_m66_tester.snap.plan
    full = core_m66_tester.service.ffmpeg_command()
    assert (full is None) == (info is None or info.command is None)


def test_pairs_after_seek_restart(core_m66_tester: Core, tmp_path: Path) -> None:
    path = _hidden_copy(tmp_path, "audio_two_lang.mkv")
    core_m66_tester.connect()
    core_m66_tester.play(path)
    core_m66_tester.send(Seek(5.0))
    wait(lambda: core_m66_tester.snap.state is PlayerState.PLAYING)
    _paired(core_m66_tester)
    full = core_m66_tester.service.ffmpeg_command()
    assert full is None or full == format_command(_job_command(core_m66_tester))
    assert HIDDEN not in (_plan(core_m66_tester.snap).command or "")


def test_cleared_by_stop_and_failed_open(core_m66_tester: Core, tmp_path: Path) -> None:
    core_m66_tester.connect()
    core_m66_tester.play(media("audio_two_lang.mkv"))
    assert core_m66_tester.service.ffmpeg_command() is not None
    bad = tmp_path / "broken.mkv"
    bad.write_bytes(b"not media at all")
    core_m66_tester.send(LoadFiles((bad,)))
    wait(lambda: core_m66_tester.snap.plan is None or core_m66_tester.snap.plan.command is None)
    _paired(core_m66_tester)
    assert core_m66_tester.service.ffmpeg_command() is None


def test_cleared_by_stop(core_m66_tester: Core) -> None:
    core_m66_tester.connect()
    core_m66_tester.play(media("audio_two_lang.mkv"))
    core_m66_tester.send(Stop())
    wait(lambda: core_m66_tester.snap.state is PlayerState.IDLE)
    _paired(core_m66_tester)


def test_device_deselected_leaves_no_stale_command(core_m66_tester: Core) -> None:
    core_m66_tester.connect()
    core_m66_tester.play(media("audio_two_lang.mkv"))
    core_m66_tester.send(SelectDevice(None))
    wait(lambda: core_m66_tester.snap.devices.selected is None)
    _paired(core_m66_tester)


# ---- from test_m716.py -------------------------------------------------------------
# M7.16.1 and M7.16.3 without Qt: ``net.web_url``, ``CoreService.web_address`` and
# ``chromecastplaylist serve --web [--pin]`` (real web listener on loopback, fake devices).


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def routes(table: dict[str, str]) -> Callable[[str], str]:
    def probe(remote: str) -> str:
        if remote not in table:
            raise OSError("no route")
        return table[remote]

    return probe


@pytest.mark.parametrize(
    ("bind", "table", "expected"),
    [
        ("192.0.2.7", {}, "http://192.0.2.7:8765/"),  # a set address is used as it is
        ("2001:db8::7", {}, "http://[2001:db8::7]:8765/"),
        ("0.0.0.0", {"192.0.2.1": "198.51.100.4"}, "http://198.51.100.4:8765/"),
        ("0.0.0.0", {}, "http://127.0.0.1:8765/"),  # no default route
        ("0.0.0.0", {"192.0.2.1": "0.0.0.0"}, "http://127.0.0.1:8765/"),
        (
            "::",
            {"192.0.2.1": "198.51.100.4", "2001:db8::1": "2001:db8::9"},
            "http://198.51.100.4:8765/",
        ),
        ("::", {"2001:db8::1": "2001:db8::9"}, "http://[2001:db8::9]:8765/"),
        ("::", {}, "http://127.0.0.1:8765/"),
        (" 192.0.2.7 ", {}, "http://192.0.2.7:8765/"),
        ("fe80::1%eth0", {}, "http://[fe80::1%25eth0]:8765/"),
    ],
)
def test_web_url(bind: str, table: dict[str, str], expected: str) -> None:
    assert web_url(bind, 8765, probe=routes(table)) == expected


@pytest.mark.parametrize("bind", ["", "localhost", "999.1.1.1", "192.0.2.7/24"])
def test_web_url_refuses_a_non_address(bind: str) -> None:
    with pytest.raises(LocalAddressError):
        web_url(bind, 8765, probe=routes({}))


def test_web_url_real_probe_gives_an_address() -> None:
    assert re.fullmatch(r"http://\S+:8765/", web_url("0.0.0.0", 8765))


def test_web_address_follows_the_listener() -> None:
    listener = WebListener()
    port = free_port()
    deps = CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener)
    service = CoreService(deps, settings=Settings(web_bind="127.0.0.1", web_port=port))
    listener.core = service
    assert service.web_address() is None
    service.start()
    try:
        assert service.web_address() is None  # off by default
        service.dispatch(UpdateSettings(web_interface_enabled=True))
        assert service.flush()
        assert service.web_address() == ("127.0.0.1", port) and listener.port == port
        service.dispatch(UpdateSettings(web_interface_enabled=False))
        assert service.flush()
        assert service.web_address() is None and listener.port is None
    finally:
        service.shutdown()


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, int]:
    monkeypatch.setattr(cli, "setup_logging", lambda **_: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    port = free_port()
    path = settings_mod.settings_path()
    stored = settings_mod.StoredSettings(Settings(web_bind="127.0.0.1", web_port=port), "")
    settings_mod.save_settings(path, stored)
    return path, port


def services() -> cli.Services:
    return cli.Services(discovery=FakeDiscovery, adapter=FakeCastAdapter)


def serve(
    capsys: pytest.CaptureFixture[str], *args: str, then: Callable[[], object]
) -> tuple[int, str, str]:
    """Run ``serve`` with ``args``; ``then`` runs once the web interface answers, then SIGINT."""
    done = threading.Event()

    def kill_when_running() -> None:
        try:
            then()
        finally:
            done.set()
            os.kill(os.getpid(), signal.SIGINT)

    killer = threading.Thread(target=kill_when_running)
    killer.start()
    code = cli.main(["serve", *args], services())
    killer.join(10)
    assert done.is_set()
    out, err = capsys.readouterr()
    return code, out, err


def get(url: str) -> int:
    deadline = time.monotonic() + 10
    while True:
        try:
            with urllib.request.urlopen(url, timeout=2) as reply:  # noqa: S310 - loopback test
                status: int = reply.status
                return status
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_serve_web_with_a_pin_listens_saves_and_prints_no_pin(
    config: tuple[Path, int], capsys: pytest.CaptureFixture[str]
) -> None:
    path, port = config
    statuses: list[int] = []
    code, out, _ = serve(
        capsys,
        "--web",
        "--pin",
        "24680",
        then=lambda: statuses.append(get(f"http://127.0.0.1:{port}/")),
    )
    assert code == 0 and statuses == [200]
    assert f"Web interface: http://127.0.0.1:{port}/" in out
    assert "PIN" not in out and "24680" not in out
    stored = settings_mod.load_settings(path)
    assert stored.settings.web_interface_enabled and stored.web_pin == "24680"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_serve_web_prints_a_pin_made_in_this_run_only(
    config: tuple[Path, int], capsys: pytest.CaptureFixture[str]
) -> None:
    path, port = config
    url = f"http://127.0.0.1:{port}/"
    code, out, _ = serve(capsys, "--web", then=lambda: get(url))
    assert code == 0
    pin = settings_mod.load_settings(path).web_pin
    assert re.fullmatch(r"\d{6}", pin) and f"PIN: {pin}\n" in out
    # next run: the setting is on and the PIN stored, so plain serve listens and keeps it secret
    code, out, _ = serve(capsys, then=lambda: get(url))
    assert code == 0 and f"Web interface: {url}" in out and "PIN" not in out


def test_serve_without_web_does_not_listen(
    config: tuple[Path, int], capsys: pytest.CaptureFixture[str]
) -> None:
    _path, port = config

    def check() -> None:
        time.sleep(0.5)  # the core has started by then (fake discovery, no tools wait)
        with pytest.raises(OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)

    code, out, _ = serve(capsys, then=check)
    assert code == 0 and "Web interface" not in out


def test_serve_web_port_in_use_fails_and_saves_nothing(
    config: tuple[Path, int], capsys: pytest.CaptureFixture[str]
) -> None:
    path, port = config
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", port))
        taken.listen()
        code = cli.main(["serve", "--web", "--pin", "1357"], services())
    _out, err = capsys.readouterr()
    assert code == cli.EXIT_CAST and "(web_port_in_use)" in err
    stored = settings_mod.load_settings(path)
    assert not stored.settings.web_interface_enabled and stored.web_pin == ""


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--pin", "1234"], "--pin needs --web"),
        (["--web", "--pin", "12"], "The PIN must be 4 to 12 digits."),
        (["--web", "--pin", ""], "The PIN must be 4 to 12 digits."),
        (["--web", "--pin", "12345678901234"], "The PIN must be 4 to 12 digits."),
        (["--web", "--pin", "12a4"], "The PIN must be 4 to 12 digits."),
    ],
)
def test_serve_pin_usage_errors(
    config: tuple[Path, int], capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["serve", *args], services())
    assert exit_info.value.code == 2 and message in capsys.readouterr().err


# ---- from test_m716_tester.py ------------------------------------------------------
# Tester additions for M7.16: the desktop's real core (app.make_service) really listens when
# the setting is on at launch and stops on shutdown.


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def test_make_service_listens_at_launch_and_stops_on_quit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("CONFIG", "DATA", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    first = make_service()
    first.start()
    try:
        first.dispatch(
            UpdateSettings(web_interface_enabled=True, web_port=port, web_bind="127.0.0.1")
        )
        first.flush()
        assert first.web_address() == ("127.0.0.1", port) and _listening(port)
        pin = first.web_pin()
    finally:
        first.shutdown()
    assert not _listening(port)
    second = make_service()  # a new launch with the setting persisted
    second.start()
    try:
        assert second.web_address() == ("127.0.0.1", port) and _listening(port)
        assert second.web_pin() == pin
    finally:
        second.shutdown()
    assert not _listening(port)


# ---- from test_service_m78.py ------------------------------------------------------
# M7.8.2 / M7.8.4 core side: ``AddExternalSubtitle`` and ``CoreService.playlist_export``, end to
# end with the ``test_service`` harness (fake cast adapter, real media server, ffprobe).

pytestmark_m78 = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")


SRT = "1\n00:00:01,000 --> 00:00:02,000\nHallo\n"


def subtitle(tmp_path: Path, name: str = "film.de.srt", text: str = SRT) -> Path:
    folder = tmp_path / "upload"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


@pytestmark_m78
def test_a_subtitle_added_to_the_current_item_is_selected_and_loaded(
    core: Core, tmp_path: Path
) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    item = core.snap.queue.current_item_id
    assert item is not None
    core.send(AddExternalSubtitle(item, subtitle(tmp_path)))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    snap, request = core.snap, core.adapter.loads[-1]
    assert snap.tracks.subtitle_id == "x:4"  # after the four files next to the media
    added = next(t for t in snap.tracks.available if t.id == "x:4")
    assert (added.language, added.external, added.codec) == ("de", True, "srt")
    assert [t.track_id for t in request.tracks] == [100, 101, 102, 103, 104]
    assert request.active_track_ids == (104,)
    _, body = fetch(request.tracks[4].url)
    assert body.startswith(b"WEBVTT") and b"Hallo" in body
    # the same file again changes nothing
    core.send(AddExternalSubtitle(item, subtitle(tmp_path)))
    core.service.flush()
    assert len(core.adapter.loads) == 2
    assert [t.id for t in core.snap.tracks.available].count("x:4") == 1
    assert core.errors() == []


@pytestmark_m78
def test_a_subtitle_added_to_another_item_shows_when_it_plays(core: Core, tmp_path: Path) -> None:
    core.connect()
    core.send(LoadFiles((media("ext_sub.mp4"), media("container_mp4_faststart.mp4"))))
    wait(lambda: len(core.adapter.loads) == 1 and core.snap.state is PlayerState.PLAYING)
    second = core.snap.queue.entries[1].item_id
    core.send(AddExternalSubtitle(second, subtitle(tmp_path)))
    core.service.flush()
    assert len(core.adapter.loads) == 1  # the current item is not touched
    assert "x:4" not in {t.id for t in core.snap.tracks.available}
    core.send(Next())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    tracks = core.snap.tracks.available
    assert [(t.id, t.language) for t in tracks if t.external] == [("x:0", "de")]
    core.send(SelectSubtitle("x:0"))
    wait(lambda: core.snap.tracks.subtitle_id == "x:0")


@pytestmark_m78
@pytest.mark.parametrize(
    ("item", "name", "code"),
    [
        ("nope", "film.srt", "playlist_item_not_found"),
        (None, "film.idx", "subtitle_unsupported"),
        (None, "gone.srt", "subtitle_not_found"),
    ],
)
def test_add_subtitle_failures_are_error_events(
    core: Core, tmp_path: Path, item: str | None, name: str, code: str
) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    path = subtitle(tmp_path, name)
    if name.startswith("gone"):
        path.unlink()
    core.send(AddExternalSubtitle(item or core.snap.queue.current_item_id or "", path))
    wait(lambda: code in core.errors())
    assert len(core.adapter.loads) == 1
    assert str(tmp_path) not in repr(core.events)


@pytestmark_m78
def test_playlist_export_writes_file_names_only(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"), media("container_mp4_faststart.mp4"))
    playlist_id = core.snap.playlists.active_id
    assert playlist_id is not None
    found = core.service.playlist_export(playlist_id)
    assert found is not None
    name, text = found
    assert name == core.snap.playlists.playlists[0].name
    lines = text.splitlines()
    assert lines[0] == "#EXTM3U"
    assert [x for x in lines if not x.startswith("#")] == [
        "ext_sub.mp4",
        "container_mp4_faststart.mp4",
    ]
    assert str(media("ext_sub.mp4").parent) not in text
    assert core.service.playlist_export("nope") is None


@pytestmark_m78
def test_adding_a_subtitle_during_burn_in_switches_back_to_the_text_track(
    core: Core, tmp_path: Path
) -> None:
    core.connect()
    core.play(media("sub_pgs.mkv"))
    core.send(SelectSubtitle("s:2"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    item = core.snap.queue.current_item_id
    assert item is not None
    core.send(AddExternalSubtitle(item, subtitle(tmp_path)))
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    plan = core.snap.plan and core.snap.plan.plan
    assert plan is not None and plan.burn_subtitle_index is None
    assert core.snap.tracks.subtitle_id == "x:0"
    request = core.adapter.loads[-1]
    assert request.active_track_ids == (request.tracks[0].track_id,)
    assert not core.errors()


# ---- from test_service_m82.py ------------------------------------------------------
# M8.2.1: the core makes the seek-preview sprite after the first PLAYING, caches it, and stops
# the job on an item change. ``FakeCastAdapter`` and the real ffmpeg on short fixtures; the cache
# folder is this test's own (``XDG_CACHE_HOME``).

pytestmark_m82 = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


FILM = "container_mp4_faststart.mp4"


OTHER = "container_mkv.mkv"


class TCore(Core):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        deps = dataclasses.replace(self.service._deps, thumbnails=True)
        self.service = CoreService(deps, position_interval=0.0)

    def thumbs(self) -> list[ThumbnailInfo | None]:
        return [e.thumbnails for e in self.events if isinstance(e, ThumbnailsChanged)]


@pytest.fixture
def core_m82(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TCore]:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    tempspace.configure(tmp_path / "temp")
    harness = TCore(tmp_path)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    yield harness
    harness.service.shutdown()


def status_m82(core_m82: TCore) -> ThumbnailStatus | None:
    info = core_m82.snap.thumbnails
    return None if info is None else info.status


@pytestmark_m82
def test_first_play_makes_the_sprite_and_the_next_play_hits_the_cache(
    core_m82: TCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    core_m82.connect()
    film = media(FILM)
    core_m82.play(film)
    wait(lambda: status_m82(core_m82) is ThumbnailStatus.READY)
    info = core_m82.snap.thumbnails
    assert info is not None and info.item_id == core_m82.snap.queue.current_item_id
    assert info.key is not None and info.sheets == 1 and info.count >= 1
    assert info.interval_s == 2.0
    assert ThumbnailStatus.PENDING in [i.status for i in core_m82.thumbs() if i is not None]
    assert thumbnails.sheet_path(info.key, 0) is not None
    assert not any(p.name.endswith(".partial") for p in thumbnails.thumbnails_dir().iterdir())
    wait(lambda: ffmpeg_children() == [])
    assert core_m82.errors() == []

    calls: list[Any] = []

    async def counted(*args: Any, **kwargs: Any) -> ThumbnailInfo:
        calls.append(args)
        raise RuntimeError("not cached")

    monkeypatch.setattr(thumbnails, "generate", counted)
    core_m82.play(media(OTHER), film)  # new items: the other file, then the film again
    core_m82.send(Next())
    wait(lambda: core_m82.snap.queue.entries[-1].item_id == core_m82.snap.queue.current_item_id)
    wait(lambda: status_m82(core_m82) is ThumbnailStatus.READY)
    again = core_m82.snap.thumbnails
    assert again is not None and again.key == info.key and again.item_id != info.item_id
    assert all(c[4] != info.key for c in calls)  # the film's sprite was never made again


@pytestmark_m82
def test_audio_only_is_unavailable_and_runs_no_job(core_m82: TCore, tmp_path: Path) -> None:
    song = tmp_path / "song.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=3", "-c:a", "aac", str(song)],
        check=True,
        timeout=60,
    )
    core_m82.connect()
    core_m82.play(song)
    wait(lambda: status_m82(core_m82) is ThumbnailStatus.UNAVAILABLE)
    time.sleep(0.3)
    assert ffmpeg_children() == []
    assert not thumbnails.thumbnails_dir().exists() or not any(
        thumbnails.thumbnails_dir().iterdir()
    )


@pytestmark_m82
def test_an_item_change_stops_the_job_and_leaves_no_partial(
    core_m82: TCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(thumbnails, "build_command", endless)
    core_m82.connect()
    core_m82.play(media(FILM), media(OTHER))
    wait(lambda: len(ffmpeg_children()) == 1)  # the endless sprite job runs
    partial = [p for p in thumbnails.thumbnails_dir().iterdir() if p.name.endswith(".partial")]
    assert len(partial) == 1
    first = core_m82.snap.queue.current_item_id
    core_m82.send(Next())
    wait(lambda: core_m82.snap.queue.current_item_id != first)
    wait(lambda: not partial[0].exists())
    # the new item's job starts after its own first PLAYING; its own .partial only
    wait(lambda: len(ffmpeg_children()) <= 1)
    pending = core_m82.snap.thumbnails
    assert pending is not None and pending.item_id != first
    assert pending.status is ThumbnailStatus.PENDING
    assert not any(isinstance(e, ErrorOccurred) for e in core_m82.events)
    wait(lambda: len(ffmpeg_children()) == 1)  # the second item's job, until the shutdown
    core_m82.service.shutdown()
    assert ffmpeg_children() == []
    assert not any(p.name.endswith(".partial") for p in thumbnails.thumbnails_dir().iterdir())


@pytestmark_m82
def test_a_failed_job_is_unavailable_with_a_warning_and_no_error_event(
    core_m82: TCore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(ffmpeg: str, source: Path, index: int, interval: int, out: Path) -> list[str]:
        return [ffmpeg, "-nostdin", "-f", "lavfi", "-i", "nullsrc=d=0.1", "-f", "nonsense", "-"]

    monkeypatch.setattr(thumbnails, "build_command", broken)
    core_m82.connect()
    with caplog.at_level("WARNING"):
        core_m82.play(media(FILM))
        wait(lambda: status_m82(core_m82) is ThumbnailStatus.UNAVAILABLE)
    assert core_m82.errors() == []
    assert any("thumbnails: failed" in r.getMessage() for r in caplog.records)
    assert not any(str(media(FILM).parent) in r.getMessage() for r in caplog.records)
    core_m82.send(PlayItem(core_m82.snap.queue.entries[0].item_id))  # tries again on the next play
    wait(lambda: status_m82(core_m82) is ThumbnailStatus.PENDING, 10)


@pytestmark_service
def test_multi_track_mkv_extracts_all_embedded_subtitles_in_one_pass(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    batch_calls: list[int] = []
    single_calls: list[int] = []
    real_batch = subs.extract_embedded_batch
    real_single = subs.extract_embedded

    async def count_batch(*args: object, **kwargs: object) -> object:
        batch_calls.append(len(args[1]))  # type: ignore[arg-type]
        return await real_batch(*args, **kwargs)  # type: ignore[arg-type]

    async def count_single(*args: object, **kwargs: object) -> str:
        single_calls.append(1)
        return await real_single(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subs, "extract_embedded_batch", count_batch)
    monkeypatch.setattr(subs, "extract_embedded", count_single)

    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    request = core.adapter.loads[-1]
    assert len(request.tracks) == 3
    bodies = [fetch(t.url)[1].decode("utf-8") for t in request.tracks]
    assert all(b.startswith("WEBVTT") and "-->" in b for b in bodies)
    assert batch_calls == [3]
    assert single_calls == []


@pytestmark_m82
def test_thumbnails_wait_for_active_subtitle_extraction(
    core_m82: TCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    order: list[str] = []
    real_batch = subs.extract_embedded_batch
    real_generate = thumbnails.generate

    async def slow_batch(*args: object, **kwargs: object) -> object:
        order.append("sub_start")
        await asyncio.sleep(0.3)
        res = await real_batch(*args, **kwargs)  # type: ignore[arg-type]
        order.append("sub_done")
        return res

    async def tracked_generate(*args: object, **kwargs: object) -> ThumbnailInfo:
        order.append("thumb_start")
        return await real_generate(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subs, "extract_embedded_batch", slow_batch)
    monkeypatch.setattr(thumbnails, "generate", tracked_generate)

    core_m82.connect()
    core_m82.send(UpdateSettings(subtitle_languages=("spa",)))
    wait(lambda: core_m82.snap.settings.subtitle_languages == ("spa",))
    core_m82.play(media("sub_multi_lang.mkv"))
    wait(lambda: status_m82(core_m82) is ThumbnailStatus.READY, 30)
    assert order == ["sub_start", "sub_done", "thumb_start"]


@pytestmark_service
def test_embedded_subtitles_are_extracted_before_load_even_when_off(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    order: list[str] = []
    real_batch = subs.extract_embedded_batch
    real_load = core.adapter.load

    async def tracked_batch(*args: object, **kwargs: object) -> object:
        order.append("sub_start")
        assert core.snap.state is PlayerState.LOADING
        assert not core.adapter.loads
        res = await real_batch(*args, **kwargs)  # type: ignore[arg-type]
        order.append("sub_done")
        return res

    async def tracked_load(request: LoadRequest) -> None:
        order.append("load")
        await real_load(request)

    monkeypatch.setattr(subs, "extract_embedded_batch", tracked_batch)
    monkeypatch.setattr(core.adapter, "load", tracked_load)

    core.connect()
    core.send(UpdateSettings(subtitles_enabled=False))
    wait(lambda: not core.snap.settings.subtitles_enabled)
    core.play(media("sub_multi_lang.mkv"))
    assert order == ["sub_start", "sub_done", "load"]
    request = core.adapter.loads[-1]
    assert request.active_track_ids == ()
    assert len(request.tracks) == 3
    # Every track is already cached before LOAD: fetching and selecting triggers no extraction.
    for track in request.tracks:
        _, body = fetch(track.url)
        assert body.startswith(b"WEBVTT")
    core.send(SelectSubtitle("s:4"))
    wait(lambda: core.adapter.active_tracks == (102,))
    assert order == ["sub_start", "sub_done", "load"]


@pytestmark_tester
@pytest.mark.usefixtures("_own_ports")
@linux_only
def test_stop_and_item_switch_while_preparing_subtitles_cancel_extraction(tmp_path: Path) -> None:
    harness = _make(tmp_path, _tools(tmp_path, slow_extract=True))
    harness.service.start()
    try:
        harness.connect()
        harness.send(LoadFiles((media("sub_srt.mkv"),)))
        wait(lambda: bool(_sleepers()) and harness.snap.state is PlayerState.LOADING)
        assert not harness.adapter.loads
        harness.send(Stop())
        wait(lambda: harness.snap.state is PlayerState.IDLE and not _sleepers(), 10)
        assert not harness.adapter.loads
        # Switching from a slow-extracting file to another file preempts the old extraction.
        harness.send(LoadFiles((media("sub_srt.mkv"), media("audio_two_lang.mkv"))))
        wait(lambda: bool(_sleepers()) and harness.snap.state is PlayerState.LOADING)
        second_id = harness.snap.queue.entries[1].item_id
        harness.send(PlayItem(second_id))
        wait(lambda: harness.snap.state is PlayerState.PLAYING and len(harness.adapter.loads) == 1)
        assert not _sleepers()
    finally:
        harness.service.shutdown()


@pytestmark_service
@pytest.mark.usefixtures("_own_ports")
def test_prefetch_subtitles_pre_extracts_idle_and_next_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    tempspace.configure(tmp_path / "temp")
    cache = SubtitleCache(tmp_path / "subs")
    harness = Core(tmp_path)
    harness.service = CoreService(
        CoreDeps(
            discovery=lambda: harness.discovery,
            adapter=lambda: harness.adapter,
            server=lambda _d: _server(harness),
            subtitle_cache=lambda: cache,
            prefetch_subtitles=True,
        ),
        position_interval=0.0,
    )
    extracted_names: list[str] = []
    real_batch = subs.extract_embedded_batch
    real_single = subs.extract_embedded

    async def tracked_batch(source: Path, *args: object, **kwargs: object) -> object:
        extracted_names.append(source.name)
        return await real_batch(source, *args, **kwargs)  # type: ignore[arg-type]

    async def tracked_single(source: Path, *args: object, **kwargs: object) -> str:
        extracted_names.append(source.name)
        return await real_single(source, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subs, "extract_embedded_batch", tracked_batch)
    monkeypatch.setattr(subs, "extract_embedded", tracked_single)

    harness.service.start()
    harness.service.subscribe(harness.events.append)
    try:
        harness.connect()
        # 1. Idle prefetch: adding files pre-extracts the first item's embedded subtitles.
        harness.send(AddItems((media("sub_multi_lang.mkv"), media("sub_srt.mkv"))))
        wait(lambda: "sub_multi_lang.mkv" in extracted_names, 15)
        wait(lambda: len(list((tmp_path / "subs").glob("*.vtt"))) >= 3, 15)
        # Playing the first item hits cache (no second extraction) and prefetches the next item.
        harness.send(Play())
        wait(lambda: harness.snap.state is PlayerState.PLAYING and len(harness.adapter.loads) == 1)
        wait(lambda: "sub_srt.mkv" in extracted_names, 15)
        wait(lambda: len(list((tmp_path / "subs").glob("*.vtt"))) >= 4, 15)
        assert extracted_names == ["sub_multi_lang.mkv", "sub_srt.mkv"]
        # Advancing to item 2 hits cache with zero additional extraction.
        harness.send(Next())
        wait(lambda: len(harness.adapter.loads) == 2 and harness.snap.state is PlayerState.PLAYING)
        assert extracted_names == ["sub_multi_lang.mkv", "sub_srt.mkv"]
        for track in harness.adapter.loads[-1].tracks:
            _, body = fetch(track.url)
            assert body.startswith(b"WEBVTT")
    finally:
        harness.service.shutdown()


@pytestmark_service
def test_long_mkv_uses_fast_head_subtitles_then_switches_to_full_on_reload(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)

    release_full = threading.Event()
    full_calls: list[int] = []
    window_calls: list[int] = []
    real_window = subs.extract_embedded_window
    real_batch = subs.extract_embedded_batch

    async def tracked_window(*args: object, **kwargs: object) -> dict[int, str]:
        window_calls.append(len(args[1]))  # type: ignore[arg-type]
        return await real_window(*args, **kwargs)  # type: ignore[arg-type]

    async def gated_batch(*args: object, **kwargs: object) -> object:
        full_calls.append(len(args[1]))  # type: ignore[arg-type]
        await asyncio.to_thread(release_full.wait, 15.0)
        return await real_batch(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subs, "extract_embedded_window", tracked_window)
    monkeypatch.setattr(subs, "extract_embedded_batch", gated_batch)

    core.connect()
    core.send(UpdateSettings(subtitle_languages=("spa",)))
    wait(lambda: core.snap.settings.subtitle_languages == ("spa",))
    # 1. Playback starts immediately after fast-head extraction with a single track set.
    core.play(media("sub_multi_lang.mkv"))
    assert window_calls == [3]
    request = core.adapter.loads[-1]
    # M11.31: the head tracks, then one held full track for the active language only, last
    assert [(t.track_id, t.language) for t in request.tracks][3:] == [(103, "spa")]
    assert request.active_track_ids == (102,)
    assert core.adapter.active_tracks == (102,)
    for track in request.tracks[:3]:
        _, body = fetch(track.url)
        assert body.startswith(b"WEBVTT") and b"-->" in body
    # Switching languages before full extraction uses fast-head tracks with zero reload.
    core.send(SelectSubtitle("s:3"))
    wait(lambda: core.adapter.active_tracks == (101,))
    assert len(core.adapter.loads) == 1
    # 2. Release full extraction -> caches permanently; no spontaneous reload while early in window.
    release_full.set()
    wait(lambda: (head := core.service._head_window) is not None and len(head.cached_ids) == 3, 15)
    assert len(core.adapter.loads) == 1
    assert full_calls == [3]
    # Switching languages after full extraction finishes reloads onto verified cached full tracks.
    core.send(SelectSubtitle("s:2"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    assert core.adapter.loads[-1].active_track_ids == (100,)
    assert len(core.adapter.loads[-1].tracks) == 3
    assert core.service._head_window is None
    assert not list((tmp_path / "subs").glob(".head-*"))
    _, full_body = fetch(core.adapter.loads[-1].tracks[0].url)
    assert b"00:05." in full_body or b"00:06." in full_body or b"00:07." in full_body
    # 3. Stop and play again -> hits permanent cache directly with zero head/full extraction.
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    core.play(media("sub_multi_lang.mkv"))
    assert len(core.adapter.loads[-1].tracks) == 3
    assert window_calls == [3] and full_calls == [3]


@pytestmark_service
def test_fast_head_reloads_onto_cached_full_tracks_near_window_end(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)

    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    assert len(core.adapter.loads) == 1
    wait(lambda: (head := core.service._head_window) is not None and len(head.cached_ids) == 3, 15)

    # Approaching head.end_s (4.0 s, lead 1.0 s) triggers a single reload onto cached full tracks.
    def advance() -> None:
        core.adapter.position = 3.2
        core.adapter.emit(core.adapter._media())

    core.on_loop(advance)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    assert core.service._head_window is None
    assert not list((tmp_path / "subs").glob(".head-*"))


@pytestmark_service
def test_fast_head_stop_disconnect_and_shifted_cache_hygiene(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)

    batch_started = threading.Event()
    batch_cancelled = threading.Event()
    batch_calls: list[int] = []

    async def blocking_batch(*args: object, **kwargs: object) -> dict[int, str]:
        batch_calls.append(1)
        batch_started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            batch_cancelled.set()
            raise
        return {}

    monkeypatch.setattr(subs, "extract_embedded_batch", blocking_batch)

    core.connect()
    # Set position_percent so head tracks go through _shifted().
    core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=20)))
    wait(lambda: core.snap.settings.subtitle_style.position_percent == 20)
    core.play(media("sub_multi_lang.mkv"))
    request = core.adapter.loads[-1]
    assert len(request.tracks) == 4  # 3 head tracks + the held full track (M11.31)
    # Fetching a shifted head track must store its shifted copy inside .head-*, never in cache root.
    _, body = fetch(request.tracks[0].url)
    assert b"line:20%" in body
    assert not list((tmp_path / "subs").glob("*.vtt"))
    assert list((tmp_path / "subs").glob(".head-*"))
    assert batch_started.wait(10.0)

    # Stop cancels background extraction, cleans .head-*, leaks zero .vtt, spawns no rogue jobs.
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    assert batch_cancelled.wait(5.0)
    assert not list((tmp_path / "subs").glob(".head-*"))
    assert not list((tmp_path / "subs").glob("*.vtt"))
    calls_at_stop = len(batch_calls)
    time.sleep(0.1)
    assert len(batch_calls) == calls_at_stop

    # Same on disconnect (SelectDevice(None)) while full extraction is running.
    batch_started.clear()
    batch_cancelled.clear()
    core.play(media("sub_multi_lang.mkv"))
    assert batch_started.wait(10.0)
    core.send(SelectDevice(None))
    wait(lambda: core.snap.devices.selected is None)
    assert batch_cancelled.wait(5.0)
    assert not list((tmp_path / "subs").glob(".head-*"))
    assert not list((tmp_path / "subs").glob("*.vtt"))
    calls_at_disc = len(batch_calls)
    time.sleep(0.1)
    assert len(batch_calls) == calls_at_disc


@pytestmark_service
def test_fast_head_keeps_working_head_subtitles_when_full_batch_fails(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import SubtitleExtractError

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)

    async def fail_batch(*args: object, **kwargs: object) -> dict[int, str]:
        raise SubtitleExtractError("simulated full batch failure")

    async def fail_single(*args: object, **kwargs: object) -> str:
        raise SubtitleExtractError("simulated single fallback failure")

    monkeypatch.setattr(subs, "extract_embedded_batch", fail_batch)
    monkeypatch.setattr(subs, "extract_embedded", fail_single)

    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    request = core.adapter.loads[-1]
    wait(
        lambda: (
            (head := core.service._head_window) is not None
            and head.task is not None
            and head.task.done()
        ),
        10,
    )
    head = core.service._head_window
    assert head is not None and not head.cached_ids
    # Switching languages keeps working head subtitles with zero reload (never 404).
    core.send(SelectSubtitle("s:3"))
    wait(lambda: core.adapter.active_tracks == (101,))
    assert len(core.adapter.loads) == 1
    _, body = fetch(request.tracks[1].url)
    assert body.startswith(b"WEBVTT") and b"-->" in body

    # Reaching head.end_s does not reload into uncached 404 tracks either.
    def advance() -> None:
        core.adapter.position = 3.8
        core.adapter.emit(core.adapter._media())

    core.on_loop(advance)
    time.sleep(0.15)
    assert len(core.adapter.loads) == 1


@pytestmark_service
def test_next_item_prefetch_waits_for_current_full_subtitles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)

    tempspace.configure(tmp_path / "temp")
    cache = SubtitleCache(tmp_path / "subs")
    harness = Core(tmp_path)
    harness.service = CoreService(
        CoreDeps(
            discovery=lambda: harness.discovery,
            adapter=lambda: harness.adapter,
            server=lambda _d: _server(harness),
            subtitle_cache=lambda: cache,
            prefetch_subtitles=True,
        ),
        position_interval=0.0,
    )
    release_item1 = threading.Event()
    item1_full_started = threading.Event()
    order: list[str] = []
    real_batch = subs.extract_embedded_batch
    real_single = subs.extract_embedded

    async def gated_batch(source: Path, *args: object, **kwargs: object) -> object:
        order.append(f"start:{source.name}")
        if source.name == "sub_multi_lang.mkv":
            item1_full_started.set()
            await asyncio.to_thread(release_item1.wait, 15.0)
        res = await real_batch(source, *args, **kwargs)  # type: ignore[arg-type]
        order.append(f"done:{source.name}")
        return res

    async def tracked_single(source: Path, *args: object, **kwargs: object) -> str:
        order.append(f"start:{source.name}")
        res = await real_single(source, *args, **kwargs)  # type: ignore[arg-type]
        order.append(f"done:{source.name}")
        return res

    monkeypatch.setattr(subs, "extract_embedded_batch", gated_batch)
    monkeypatch.setattr(subs, "extract_embedded", tracked_single)

    harness.service.start()
    harness.service.subscribe(harness.events.append)
    try:
        harness.connect()
        harness.send(LoadFiles((media("sub_multi_lang.mkv"), media("sub_srt.mkv"))))
        wait(lambda: harness.snap.state is PlayerState.PLAYING and len(harness.adapter.loads) == 1)
        assert item1_full_started.wait(10.0)
        # Next-item prefetch must not start while item 1's full-subtitle task is still running.
        time.sleep(0.2)
        assert "start:sub_srt.mkv" not in order
        release_item1.set()
        wait(lambda: "done:sub_srt.mkv" in order, 15)
        assert order.index("done:sub_multi_lang.mkv") < order.index("start:sub_srt.mkv")
    finally:
        release_item1.set()
        harness.service.shutdown()


@pytestmark_service
def test_idle_subtitle_prefetch_cancelled_on_playlist_empty_and_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    tempspace.configure(tmp_path / "temp")
    cache = SubtitleCache(tmp_path / "subs")
    harness = Core(tmp_path)
    harness.service = CoreService(
        CoreDeps(
            discovery=lambda: harness.discovery,
            adapter=lambda: harness.adapter,
            server=lambda _d: _server(harness),
            subtitle_cache=lambda: cache,
            prefetch_subtitles=True,
        ),
        position_interval=0.0,
    )
    started = threading.Event()
    cancelled = threading.Event()

    async def blocking_batch(*args: object, **kwargs: object) -> dict[int, str]:
        started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    monkeypatch.setattr(subs, "extract_embedded_batch", blocking_batch)

    def worker_idle() -> bool:
        worker = harness.service._subtitle_worker
        return worker is not None and worker._idle.is_set()

    harness.service.start()
    harness.service.subscribe(harness.events.append)
    try:
        # 1. Emptying the active playlist cancels the running idle worker job.
        harness.send(AddItems((media("sub_multi_lang.mkv"),)))
        assert started.wait(10.0)
        item_id = harness.snap.queue.entries[0].item_id
        harness.send(RemoveItems((item_id,)))
        assert cancelled.wait(5.0)
        wait(worker_idle)

        # 2. Deleting the active playlist cancels the running idle worker job.
        started.clear()
        cancelled.clear()
        harness.send(AddItems((media("sub_multi_lang.mkv"),)))
        assert started.wait(10.0)
        active_id = harness.snap.playlists.active_id
        assert active_id is not None
        harness.send(DeletePlaylist(active_id))
        assert cancelled.wait(5.0)
        wait(worker_idle)

        # 3. Replacing the idle target with a file that has no embedded subs cancels the old job.
        started.clear()
        cancelled.clear()
        harness.send(AddItems((media("sub_multi_lang.mkv"),)))
        assert started.wait(10.0)
        old_id = harness.snap.queue.entries[0].item_id
        harness.send(AddItems((media("video_h264_8bit_l40.mp4"),)))
        wait(lambda: len(harness.snap.queue.entries) == 2)
        harness.send(RemoveItems((old_id,)))
        assert cancelled.wait(5.0)
        wait(worker_idle)

        # 4. Deleting the active playlist when fallback playlist's first item is already cached.
        harness.send(RemoveItems((harness.snap.queue.entries[0].item_id,)))
        wait(lambda: not harness.snap.queue.entries)
        harness.send(AddItems((media("sub_srt.mkv"),)))
        wait(lambda: len(list((tmp_path / "subs").glob("*.vtt"))) == 1, 15)
        harness.send(CreatePlaylist("Cached"))
        wait(lambda: len(harness.snap.playlists.playlists) == 2)
        cached_pl = next(
            p.playlist_id for p in harness.snap.playlists.playlists if p.name == "Cached"
        )
        harness.send(AddItems((media("sub_srt.mkv"),), playlist_id=cached_pl))
        started.clear()
        cancelled.clear()
        work_pl = harness.snap.playlists.active_id
        assert work_pl is not None
        first_id = harness.snap.queue.entries[0].item_id
        harness.send(AddItems((media("sub_multi_lang.mkv"),), before=first_id))
        assert started.wait(10.0)
        harness.send(DeletePlaylist(work_pl))
        assert cancelled.wait(5.0)
        wait(worker_idle)
    finally:
        harness.service.shutdown()


@pytestmark_service
def test_style_position_change_during_preparing_does_not_reload_at_old_position(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    # A short file extracts in full before its LOAD (begin_preparing); long files no longer wait.
    in_preparing = threading.Event()
    release_preparing = threading.Event()
    real_batch = subs.extract_embedded_batch

    async def gated_batch(*args: object, **kwargs: object) -> object:
        in_preparing.set()
        await asyncio.to_thread(release_preparing.wait, 15.0)
        return await real_batch(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subs, "extract_embedded_batch", gated_batch)

    core.connect()
    # Play item 1 and advance its reported playback position to 4.5 s.
    core.play(media("video_h264_8bit_l40.mp4"))

    def advance() -> None:
        core.adapter.position = 4.5
        core.adapter.emit(core.adapter._media())

    core.on_loop(advance)
    wait(lambda: core.snap.progress.position >= 4.0)
    # Start item 2 (in begin_preparing() before LOAD; progress still holds item 1's 4.5 s).
    core.send(LoadFiles((media("sub_multi_lang.mkv"),)))
    assert in_preparing.wait(10.0)
    assert core.snap.state is PlayerState.LOADING
    # Changing subtitle_style.position_percent during begin_preparing() must NOT reload at 4.5 s.
    core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=30)))
    wait(lambda: core.snap.settings.subtitle_style.position_percent == 30)
    release_preparing.set()
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    assert core.adapter.loads[-1].start_position == 0.0
    output = core.service._output
    assert output is not None and output.to_media(0.0) == pytest.approx(0.0, abs=0.5)
    assert core.snap.progress.position < 1.0
    assert core.adapter.loads[-1].style.position_percent == 30


@pytestmark_service
def test_fast_head_direct_seek_inside_outside_and_after_full(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release_full = threading.Event()
    real_batch = subs.extract_embedded_batch

    async def gated_batch(*args: object, **kwargs: object) -> object:
        await asyncio.to_thread(release_full.wait, 15.0)
        return await real_batch(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subs, "extract_embedded_batch", gated_batch)

    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    assert len(core.adapter.loads) == 1
    # Seek inside [head.start_s, head.end_s) before full finishes -> native seek, no reload.
    core.send(Seek(2.0))
    wait(lambda: any(c[0] == "seek" for c in core.adapter.calls))
    assert len(core.adapter.loads) == 1
    # Seek outside [head.start_s, head.end_s) before full finishes -> reload with fresh head window.
    core.send(Seek(5.5))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    head = core.service._head_window
    assert head is not None and head.start_s == pytest.approx(0.5) and head.end_s > 5.5
    # After full finishes, seek switches onto verified cached full tracks and removes .head-*.
    release_full.set()
    wait(lambda: (h := core.service._head_window) is not None and len(h.cached_ids) == 3, 15)
    # M11.30: cached full tracks alone do not turn a seek inside the window into a reload.
    loads = len(core.adapter.loads)
    calls = len(core.adapter.calls)
    core.send(Seek(1.0))
    wait(lambda: len(core.adapter.calls) > calls)
    assert core.adapter.calls[calls:] == [("seek", 1.0)]
    assert len(core.adapter.loads) == loads
    # A seek the head track does not cover reloads onto the cached full tracks.
    core.send(Seek(0.2))
    wait(lambda: len(core.adapter.loads) == loads + 1 and core.snap.state is PlayerState.PLAYING)
    assert core.service._head_window is None
    assert not list((tmp_path / "subs").glob(".head-*"))


@pytestmark_service
def test_fast_head_partial_full_batch_failure_keeps_uncached_head_without_loop(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import SubtitleParseError

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    real_batch = subs.extract_embedded_batch

    async def partial_batch(*args: object, **kwargs: object) -> dict[int, object]:
        res = await real_batch(*args, **kwargs)  # type: ignore[arg-type]
        if 3 in res:
            res[3] = SubtitleParseError("empty sibling")
        return res  # type: ignore[return-value]

    monkeypatch.setattr(subs, "extract_embedded_batch", partial_batch)

    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    wait(
        lambda: (
            (h := core.service._head_window) is not None and h.task is not None and h.task.done()
        ),
        15,
    )
    head = core.service._head_window
    assert head is not None and head.cached_ids == frozenset({"s:2", "s:4"})
    # Switching to the uncached/failed track keeps working head subtitles (no 404, no reload).
    core.send(SelectSubtitle("s:3"))
    wait(lambda: core.adapter.active_tracks == (101,))
    assert len(core.adapter.loads) == 1
    _, body = fetch(core.adapter.loads[-1].tracks[1].url)
    assert body.startswith(b"WEBVTT") and b"-->" in body
    # Switching to a cached sibling reloads onto permanent cache without a reload loop.
    core.send(SelectSubtitle("s:4"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    time.sleep(0.25)
    assert len(core.adapter.loads) == 2


@pytestmark_service
def test_fast_head_takeover_cancels_full_extraction_and_cleans_head_dir(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    started = threading.Event()
    cancelled = threading.Event()

    async def blocking_batch(*args: object, **kwargs: object) -> dict[int, str]:
        started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    monkeypatch.setattr(subs, "extract_embedded_batch", blocking_batch)

    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    assert started.wait(10.0)
    core.on_loop(core.adapter.simulate_takeover)
    wait(lambda: core.snap.state is PlayerState.IDLE)
    assert cancelled.wait(5.0)
    assert core.service._head_window is None
    assert not list((tmp_path / "subs").glob(".head-*"))
    worker = core.service._subtitle_worker
    assert worker is not None and worker._idle.is_set()


def _make_remux_mkv(tmp_path: Path, *, subtitle_tracks: int = 1) -> Path:
    """8 s 2-audio H.264/AAC MKV with ``subtitle_tracks`` SRT tracks (forces PlayMode.REMUX)."""
    srt = tmp_path / "cues.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nEN1\n\n2\n00:00:06,000 --> 00:00:07,000\nEN2\n",
        encoding="utf-8",
    )
    remux_mkv = tmp_path / f"remux_subs_{subtitle_tracks}.mkv"
    maps = ["-map", "0:v", "-map", "1:a", "-map", "2:a"]
    for _ in range(subtitle_tracks):
        maps.extend(["-map", "3:0"])
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=25:duration=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:duration=8",
            "-i",
            str(srt),
            *maps,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "25",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-c:s",
            "srt",
            str(remux_mkv),
        ],
        check=True,
    )
    return remux_mkv


@pytestmark_service
def test_style_position_and_delay_during_remux_start_do_not_reload_at_old_position(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    remux_mkv = _make_remux_mkv(tmp_path)
    in_start_growing = threading.Event()
    release_start_growing = threading.Event()
    real_start_growing = seek.start_growing

    async def gated_start_growing(*args: object, **kwargs: object) -> object:
        in_start_growing.set()
        await asyncio.to_thread(release_start_growing.wait, 15.0)
        return await real_start_growing(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(seek, "start_growing", gated_start_growing)

    core.connect()
    core.play(media("video_h264_8bit_l40.mp4"))

    def advance() -> None:
        core.adapter.position = 4.5
        core.adapter.emit(core.adapter._media())

    core.on_loop(advance)
    wait(lambda: core.snap.progress.position >= 4.0)
    core.send(LoadFiles((remux_mkv,)))
    assert in_start_growing.wait(10.0)
    assert core.service._output is not None and core.service._output_generation is None
    core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=25)))
    core.send(SetSubtitleDelay(500))
    wait(
        lambda: (
            core.snap.settings.subtitle_style.position_percent == 25
            and core.snap.tracks.subtitle_delay_ms == 500
        )
    )
    release_start_growing.set()
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    assert core.adapter.loads[-1].start_position == 0.0
    output = core.service._output
    assert output is not None and output.to_media(0.0) == pytest.approx(0.0, abs=0.5)
    _, body = fetch(core.adapter.loads[-1].tracks[0].url)
    assert b"line:25%" in body and b"01.5" in body


@pytestmark_service
@pytest.mark.parametrize(
    ("scenario", "mode"),
    [
        ("stop", PlayMode.REMUX),
        ("disconnect", PlayMode.REMUX),
        ("seek", PlayMode.REMUX),
        ("load_error", PlayMode.REMUX),
        ("stop", PlayMode.DIRECT),
        ("disconnect", PlayMode.DIRECT),
        ("seek", PlayMode.DIRECT),
        ("load_error", PlayMode.DIRECT),
    ],
)
def test_fast_head_mid_load_cancel_or_error_spawns_no_rogue_batch(
    core: Core,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    mode: PlayMode,
) -> None:
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import CastCommandError
    from chromecastplaylist.core.transcode import GrowingOutput

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    path = (
        _make_remux_mkv(tmp_path, subtitle_tracks=2)
        if mode is PlayMode.REMUX
        else media("sub_multi_lang.mkv")
    )

    batch_calls: list[int] = []

    async def slow_batch(*args: object, **kwargs: object) -> dict[int, str]:
        batch_calls.append(1)
        await asyncio.sleep(30.0)
        return {}

    monkeypatch.setattr(subs, "extract_embedded_batch", slow_batch)

    real_start_growing = seek.start_growing

    async def delayed_start_growing(*args: Any, **kwargs: Any) -> GrowingOutput:
        out = await real_start_growing(*args, **kwargs)
        gate = asyncio.Event()
        real_stop = out.job.stop

        async def slow_stop() -> None:
            await real_stop()
            gate.set()
            await asyncio.sleep(0.05)

        monkeypatch.setattr(out.job, "stop", slow_stop)
        orig_done = out.done

        async def hold_done() -> None:
            await orig_done
            await gate.wait()

        return GrowingOutput(out.job, asyncio.create_task(hold_done()))

    monkeypatch.setattr(seek, "start_growing", delayed_start_growing)

    in_first_load = threading.Event()
    in_second_load = threading.Event()
    release_second_load = threading.Event()
    load_count = 0
    real_load = core.adapter.load

    async def hooked_load(req: LoadRequest) -> None:
        nonlocal load_count
        load_count += 1
        if load_count == 1:
            await asyncio.sleep(0.02)
            in_first_load.set()
            if scenario == "load_error":
                await asyncio.sleep(0.05)
                raise CastCommandError("simulated load error")
            await asyncio.sleep(10.0)
        else:
            in_second_load.set()
            if mode is PlayMode.DIRECT:
                await asyncio.to_thread(release_second_load.wait, 10.0)
            await real_load(req)

    monkeypatch.setattr(core.adapter, "load", hooked_load)

    core.connect()
    core.send(LoadFiles((path,)))
    assert in_first_load.wait(10.0)
    assert core.service._plan is not None and core.service._plan.mode is mode

    if scenario == "stop":
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
    elif scenario == "disconnect":
        core.send(SelectDevice(None))
        wait(lambda: core.snap.devices.selected is None)
    elif scenario == "load_error":
        wait(lambda: core.snap.state is PlayerState.IDLE)
    elif scenario == "seek":
        core.send(Seek(2.0))
        assert in_second_load.wait(10.0)

    time.sleep(0.15)
    worker = core.service._subtitle_worker
    assert len(batch_calls) == 0
    assert worker is None or worker._idle.is_set()
    if scenario != "seek":
        assert core.service._head_window is None
        assert not list((tmp_path / "subs").glob(".head-*"))
    else:
        release_second_load.set()
        if mode is PlayMode.REMUX:
            wait(lambda: core.snap.state is PlayerState.PLAYING)
            assert len(batch_calls) == 0
            assert worker is None or worker._idle.is_set()
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)


@pytestmark_service
@pytest.mark.parametrize("outcome", ["error", "cancelled", "replaced"])
def test_fast_head_failed_remux_does_not_start_full_extraction(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import TranscodeError
    from chromecastplaylist.core.transcode import GrowingOutput

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    remux_mkv = _make_remux_mkv(tmp_path, subtitle_tracks=2)

    batch_calls: list[int] = []

    async def spy_batch(*args: object, **kwargs: object) -> dict[int, str]:
        batch_calls.append(1)
        return {}

    monkeypatch.setattr(subs, "extract_embedded_batch", spy_batch)

    real_start_growing = seek.start_growing
    fail_event: list[asyncio.Event] = []
    done_tasks: list[asyncio.Task[None]] = []

    async def failing_start_growing(*args: Any, **kwargs: Any) -> GrowingOutput:
        out = await real_start_growing(*args, **kwargs)
        trigger = asyncio.Event()
        fail_event.append(trigger)
        orig_done = out.done

        async def finish_later() -> None:
            await orig_done
            await trigger.wait()
            if outcome == "error":
                raise TranscodeError("simulated remux failure")

        task = asyncio.create_task(finish_later())
        done_tasks.append(task)
        return GrowingOutput(out.job, task)

    monkeypatch.setattr(seek, "start_growing", failing_start_growing)

    core.connect()
    core.play(remux_mkv)
    assert core.service._plan is not None and core.service._plan.mode is PlayMode.REMUX
    wait(lambda: (head := core.service._head_window) is not None and head.task is not None)
    assert fail_event and done_tasks

    def trigger_outcome() -> None:
        if outcome == "cancelled":
            done_tasks[0].cancel()
        elif outcome == "replaced":
            output = core.service._output
            assert output is not None and output.stream is not None
            output.stream._current = None
            fail_event[0].set()
        else:
            fail_event[0].set()

    core.on_loop(trigger_outcome)
    wait(
        lambda: (
            (head := core.service._head_window) is not None
            and head.task is not None
            and head.task.done()
        ),
        10,
    )
    time.sleep(0.1)
    worker = core.service._subtitle_worker
    assert len(batch_calls) == 0
    assert worker is None or worker._idle.is_set()


@pytestmark_service
def test_fast_head_hw_encoder_fallback_starts_single_full_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.hwaccel import LIBX264, EncoderChoice
    from chromecastplaylist.core.settings import HardwareAccel, VideoQuality

    @dataclasses.dataclass(frozen=True, slots=True)
    class _BrokenHwEncoder:
        name: str = "h264_standin"

        @property
        def pixel_filters(self) -> tuple[str, ...]:
            return ("format=yuv420p",)

        def args(self, quality: VideoQuality, level: int) -> list[str]:
            return ["-c:v", "h264_no_such_encoder"]

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    srt = tmp_path / "hw.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHW1\n\n2\n00:00:06,000 --> 00:00:07,000\nHW2\n",
        encoding="utf-8",
    )
    transcode_mkv = tmp_path / "hw_transcode_subs.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=25:duration=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=8",
            "-i",
            str(srt),
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-map",
            "2:0",
            "-map",
            "2:0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p10le",
            "-preset",
            "ultrafast",
            "-g",
            "25",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-c:s",
            "srt",
            str(transcode_mkv),
        ],
        check=True,
    )

    batch_calls: list[int] = []
    real_batch = subs.extract_embedded_batch

    async def tracked_batch(*args: object, **kwargs: object) -> object:
        batch_calls.append(1)
        return await real_batch(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subs, "extract_embedded_batch", tracked_batch)

    tempspace.configure(tmp_path / "temp")
    cache = SubtitleCache(tmp_path / "subs")
    harness = Core(tmp_path)

    async def broken_encoder(ffmpeg: str, accel: HardwareAccel) -> EncoderChoice:
        return EncoderChoice(_BrokenHwEncoder(), "stand-in")

    deps = dataclasses.replace(
        harness.service._deps,
        subtitle_cache=lambda: cache,
        encoder=broken_encoder,
    )
    harness.service = CoreService(
        deps, settings=Settings(hardware_accel=HardwareAccel.AUTO), position_interval=0.0
    )
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    try:
        harness.connect()
        harness.play(transcode_mkv)
        assert harness.service._plan is not None
        assert harness.service._plan.mode is PlayMode.VIDEO_TRANSCODE
        assert harness.snap.state is PlayerState.PLAYING and harness.errors() == []
        enc = harness.service._encoder
        assert enc is not None and enc[1].encoder is LIBX264
        # Fallback load carries working fast-head tracks and runs exactly one full batch.
        request = harness.adapter.loads[-1]
        assert len(request.tracks) == 3  # 2 head tracks + the held full track (M11.31)
        _, body = fetch(request.tracks[0].url)
        assert body.startswith(b"WEBVTT") and b"HW1" in body
        wait(
            lambda: (
                (head := harness.service._head_window) is not None and len(head.cached_ids) == 2
            ),
            15,
        )
        assert len(batch_calls) == 1
        harness.send(Stop())
        wait(lambda: harness.snap.state is PlayerState.IDLE)
        assert harness.service._head_window is None
        assert not list((tmp_path / "subs").glob(".head-*"))
        worker = harness.service._subtitle_worker
        assert worker is not None and worker._idle.is_set()
    finally:
        harness.service.shutdown()


@pytestmark_service
@pytest.mark.parametrize("mode", ["direct", "remux"])
def test_fast_head_load_and_seek_restart_do_not_wait_for_head_window(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """M11.30: the head window extracts alongside the LOAD; its track URLs answer when it is
    written. A seek by restart (remux) sends its LOAD at once too, with no preparing state."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    source = media("sub_multi_lang.mkv") if mode == "direct" else _make_remux_mkv(tmp_path)
    started = threading.Event()
    release = threading.Event()
    real_window = subs.extract_embedded_window

    passed: list[bool] = []

    async def gated_window(*args: object, **kwargs: object) -> dict[int, str]:
        started.set()
        passed.append(await asyncio.to_thread(release.wait, 15.0))
        return await real_window(*args, **kwargs)  # type: ignore[arg-type]

    async def idle_batch(*args: object, **kwargs: object) -> dict[int, str]:
        await asyncio.sleep(30.0)  # full extraction never finishes here: head tracks stay
        return {}

    monkeypatch.setattr(subs, "extract_embedded_window", gated_window)
    monkeypatch.setattr(subs, "extract_embedded_batch", idle_batch)

    core.connect()
    core.play(source)
    expected = PlayMode.DIRECT if mode == "direct" else PlayMode.REMUX
    assert core.service._plan is not None and core.service._plan.mode is expected
    assert started.wait(10.0)
    assert not passed and len(core.adapter.loads) == 1  # LOAD sent, window still gated
    url = core.adapter.loads[-1].tracks[0].url
    threading.Timer(0.3, release.set).start()
    _, body = fetch(url)  # waits for the window, then serves the head cues
    assert body.startswith(b"WEBVTT") and b"-->" in body
    if mode == "remux":
        release.clear()
        started.clear()
        core.send(Seek(5.0))  # outside the head window and a restart anyway
        wait(lambda: len(core.adapter.loads) == 2 and started.is_set())
        assert len(passed) == 1  # the restart LOAD did not wait for the new window
        release.set()
        head = core.service._head_window
        assert head is not None and head.start_s == pytest.approx(0.0, abs=0.01)
    release.set()


@pytestmark_service
def test_fast_head_window_failure_serves_the_full_track(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import SubtitleExtractError

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)

    async def fail_window(*args: object, **kwargs: object) -> dict[int, str]:
        raise SubtitleExtractError("simulated head failure")

    monkeypatch.setattr(subs, "extract_embedded_window", fail_window)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    _, body = fetch(core.adapter.loads[-1].tracks[0].url)  # falls back to the full extraction
    assert body.startswith(b"WEBVTT") and b"-->" in body


def _held_fetch(url: str) -> concurrent.futures.Future[int]:
    """GET ``url`` in a thread; the future holds the HTTP status (-1: connection dropped)."""

    def run() -> int:
        try:
            with urllib.request.urlopen(url, timeout=20) as response:  # noqa: S310 - our own URL
                return int(response.status)
        except urllib.error.HTTPError as exc:
            return exc.code
        except (urllib.error.URLError, ConnectionError):
            return -1

    pool = concurrent.futures.ThreadPoolExecutor(1)
    try:
        return pool.submit(run)
    finally:
        pool.shutdown(wait=False)


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (ProcessLookupError, FileNotFoundError):  # reaped between the two calls
        return True
    return stat.split(")")[-1].split()[0] == "Z"


@pytestmark_service
@pytest.mark.parametrize(
    "action", ["stop", "disconnect", "next", "takeover", "seek_direct", "seek_remux"]
)
def test_fast_head_teardown_during_window_kills_it_and_frees_held_track(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """M11.30: the head window runs after the LOAD. Ending or restarting the output while it
    runs kills its ffmpeg, removes its .head-* dir, answers the held track request (no hang),
    and a restart runs exactly one full batch afterwards."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    pid_file = tmp_path / "slow.pid"
    slow = tmp_path / "slow-ffmpeg"
    slow.write_text(f'#!/bin/sh\necho $$ > "{pid_file}"\nexec sleep 30\n', encoding="utf-8")
    slow.chmod(0o755)
    real_window, real_batch = subs.extract_embedded_window, subs.extract_embedded_batch
    windows: list[int] = []
    batches: list[int] = []

    async def first_window_hangs(*args: Any, **kwargs: Any) -> dict[int, str]:
        windows.append(1)
        if len(windows) == 1:
            kwargs["ffmpeg"] = str(slow)
        return await real_window(*args, **kwargs)

    async def counted_batch(*args: Any, **kwargs: Any) -> Any:
        batches.append(1)
        return await real_batch(*args, **kwargs)

    monkeypatch.setattr(subs, "extract_embedded_window", first_window_hangs)
    monkeypatch.setattr(subs, "extract_embedded_batch", counted_batch)

    core.connect()
    remux = action == "seek_remux"
    source = _make_remux_mkv(tmp_path, subtitle_tracks=2) if remux else media("sub_multi_lang.mkv")
    if action == "next":
        core.play(source, media("container_mkv.mkv"))
    else:
        core.play(source)
    old = core.service._head_window
    assert old is not None
    wait(lambda: pid_file.exists() and pid_file.read_text().strip() != "")
    pid = int(pid_file.read_text())
    held = _held_fetch(core.adapter.loads[-1].tracks[0].url)
    time.sleep(0.3)
    assert not held.done()  # the track request waits for the window
    loads = len(core.adapter.loads)

    if action == "stop":
        core.send(Stop())
    elif action == "disconnect":
        core.send(SelectDevice(None))
    elif action == "next":
        core.send(Next())
    elif action == "takeover":
        core.on_loop(core.adapter.simulate_takeover)
    else:
        core.send(Seek(5.5))

    wait(lambda: _pid_gone(pid), 10)
    status = held.result(10)
    assert status in (503, 404) or (action in ("disconnect", "takeover") and status == -1)
    wait(lambda: not old.temp_dir.exists(), 10)
    root = tmp_path / "subs"
    wait(lambda: not list(root.glob(".window-*")), 10)
    if action in ("stop", "disconnect", "takeover"):
        wait(lambda: core.snap.state is PlayerState.IDLE or core.snap.devices.selected is None)
        assert core.service._head_window is None and not list(root.glob(".head-*"))
        assert batches == []  # the full batch waited for the window and never ran
        assert not list(root.glob("*.vtt"))
        return
    wait(lambda: len(core.adapter.loads) == loads + 1 and core.snap.state is PlayerState.PLAYING)
    if action == "next":
        assert core.service._head_window is None and not list(root.glob(".head-*"))
        assert batches == []
        return
    # Restart (DIRECT out of window, REMUX seek by restart): a new window, then one full batch.
    new = core.service._head_window
    assert new is not None and new is not old and len(windows) == 2
    wait(
        lambda: (
            (h := core.service._head_window) is not None and h.cached_ids == frozenset(h.head_files)
        )
    )
    _, body = fetch(core.adapter.loads[-1].tracks[0].url)
    assert body.startswith(b"WEBVTT")
    time.sleep(0.3)
    assert len(batches) == 1
    # only the permanent full-track cache files sit in the root, no stray head/shifted copies
    assert len(list(root.glob("*.vtt"))) == len(new.head_files)


@pytestmark_service
def test_fast_head_window_write_failure_serves_full_track_with_one_batch(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError writing the head files falls back to the full-track source; the fallback and
    the background full extraction share one batch."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    real_window, real_batch = subs.extract_embedded_window, subs.extract_embedded_batch
    batches: list[int] = []

    async def window_then_dir_gone(*args: Any, **kwargs: Any) -> dict[int, str]:
        result = await real_window(*args, **kwargs)
        for head_dir in (tmp_path / "subs").glob(".head-*"):
            shutil.rmtree(head_dir)  # the head file write now raises FileNotFoundError
        return result

    async def counted_batch(*args: Any, **kwargs: Any) -> Any:
        batches.append(1)
        return await real_batch(*args, **kwargs)

    monkeypatch.setattr(subs, "extract_embedded_window", window_then_dir_gone)
    monkeypatch.setattr(subs, "extract_embedded_batch", counted_batch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    _, body = fetch(core.adapter.loads[-1].tracks[0].url)
    assert body.startswith(b"WEBVTT") and b"-->" in body
    wait(
        lambda: (
            (h := core.service._head_window) is not None and h.task is not None and h.task.done()
        )
    )
    time.sleep(0.3)
    assert len(batches) == 1


@pytestmark_service
def test_fast_head_direct_seek_with_subtitles_off_never_reloads(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    core.send(SelectSubtitle(None))
    wait(lambda: core.adapter.active_tracks == () and core.snap.state is PlayerState.PLAYING)
    loads = len(core.adapter.loads)
    for target in (2.0, 5.5, 0.2):
        calls = len(core.adapter.calls)
        core.send(Seek(target))
        wait(lambda t=target, c=calls: ("seek", t) in core.adapter.calls[c:])
    assert len(core.adapter.loads) == loads


def _held_body(url: str) -> concurrent.futures.Future[tuple[dict[str, str], bytes]]:
    """GET ``url`` in a thread; the future holds headers and body (raises on HTTP errors)."""
    pool = concurrent.futures.ThreadPoolExecutor(1)
    try:
        return pool.submit(fetch, url)
    finally:
        pool.shutdown(wait=False)


def _gated_full_batch(
    monkeypatch: pytest.MonkeyPatch, *, fail: bool = False
) -> tuple[threading.Event, list[int]]:
    """Hold the full-file batch until the event is set; ``fail``: it then fails."""
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import SubtitleExtractError

    release = threading.Event()
    calls: list[int] = []
    real_batch = subs.extract_embedded_batch

    async def gated(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        for _ in range(1500):  # up to 30 s; cancellable, unlike a thread wait
            if release.is_set():
                break
            await asyncio.sleep(0.02)
        if fail:
            raise SubtitleExtractError("simulated full batch failure")
        return await real_batch(*args, **kwargs)

    async def fail_single(*args: Any, **kwargs: Any) -> str:
        raise SubtitleExtractError("simulated single fallback failure")

    monkeypatch.setattr(subs, "extract_embedded_batch", gated)
    if fail:
        monkeypatch.setattr(subs, "extract_embedded", fail_single)
    return release, calls


def _advance(core: Core, position: float) -> None:
    def run() -> None:
        core.adapter.position = position
        core.adapter.emit(core.adapter._media())

    core.on_loop(run)


@pytestmark_service
def test_fast_head_window_end_switches_to_held_full_track_without_load(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M11.31: one extra inactive full track for the active language, last in the LOAD, held
    until full extraction ends; the window end switches activeTrackIds to it, with no LOAD."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    request = core.adapter.loads[-1]
    head = core.service._head_window
    assert head is not None and head.full_id is not None
    chosen = core.snap.tracks.subtitle_id
    assert chosen == head.full_id
    *heads, full = request.tracks
    assert len(heads) == 3 and full.track_id == 103 == head.full_cast_id
    assert full.language == heads[request.active_track_ids[0] - 100].language
    assert request.active_track_ids != (103,)
    # The head tracks answer once the window is written; only the full track stays held (1 <= 4).
    for track in heads:
        _, body = fetch(track.url)
        assert body.startswith(b"WEBVTT")
    held = _held_body(full.url)
    time.sleep(0.3)
    assert not held.done()
    release.set()
    _, full_body = held.result(15)
    assert b"00:05." in full_body or b"00:06." in full_body or b"00:07." in full_body
    wait(lambda: head.full_served and head.full_id in head.cached_ids)
    loads = len(core.adapter.loads)
    _advance(core, 3.2)  # window end 4.0 s, lead 1.0 s
    wait(lambda: core.adapter.active_tracks == (103,))
    assert ("set_active_tracks", (103,)) in core.adapter.calls
    time.sleep(0.2)
    assert len(core.adapter.loads) == loads
    # The user still sees their own language; the extra track is no choice of its own.
    assert core.snap.tracks.subtitle_id == chosen
    subtitle_ids = [t.id for t in core.snap.tracks.available if t.id.startswith("s:")]
    assert len(subtitle_ids) == len(set(subtitle_ids)) == 3
    # Full cues are shown: a seek out of the head window is a device seek now, no reload.
    calls = len(core.adapter.calls)
    core.send(Seek(5.5))
    wait(lambda: ("seek", 5.5) in core.adapter.calls[calls:])
    assert len(core.adapter.loads) == loads
    # A user language change keeps today's behaviour: cached full tracks reload.
    other = next(i for i in subtitle_ids if i != chosen)
    core.send(SelectSubtitle(other))
    wait(lambda: len(core.adapter.loads) == loads + 1 and core.snap.state is PlayerState.PLAYING)
    assert len(core.adapter.loads[-1].tracks) == 3 and core.service._head_window is None


@pytestmark_service
def test_fast_head_full_track_failure_answers_404_and_never_reloads(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch, fail=True)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    held = _held_fetch(core.adapter.loads[-1].tracks[-1].url)
    time.sleep(0.3)
    assert not held.done()
    release.set()
    assert held.result(15) == 404
    head = core.service._head_window
    assert head is not None and not head.full_served and not head.cached_ids
    _advance(core, 3.2)
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1  # the head track stays, as before M11.31
    assert core.adapter.active_tracks == core.adapter.loads[-1].active_track_ids


@pytestmark_service
def test_fast_head_unfetched_full_track_falls_back_to_reload(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The device never asked for the full track (no answer went out): the window end reloads."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    wait(lambda: (h := core.service._head_window) is not None and len(h.cached_ids) == 3, 15)
    _advance(core, 3.2)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    assert not any(c[0] == "set_active_tracks" for c in core.adapter.calls)


@pytestmark_service
@pytest.mark.parametrize(
    "action",
    [
        "stop",
        "disconnect",
        "next",
        "takeover",
        "seek_direct",
        "seek_remux",
        "delay",
        "style",
        "language",
    ],
)
def test_fast_head_teardown_answers_held_full_track(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """M11.31: a held full-track request is answered or closed by every teardown and reload, so
    it never takes a Gen1 pool slot into the next LOAD."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    _gated_full_batch(monkeypatch)  # never released: the full track stays held
    core.connect()
    remux = action == "seek_remux"
    source = _make_remux_mkv(tmp_path, subtitle_tracks=2) if remux else media("sub_multi_lang.mkv")
    if action == "next":
        core.play(source, media("container_mkv.mkv"))
    else:
        core.play(source)
    head = core.service._head_window
    assert head is not None and head.full_ready is not None
    wait(lambda: head.ready is not None and head.ready.done())
    held = _held_fetch(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    loads = len(core.adapter.loads)

    if action == "stop":
        core.send(Stop())
    elif action == "disconnect":
        core.send(SelectDevice(None))
    elif action == "next":
        core.send(Next())
    elif action == "takeover":
        core.on_loop(core.adapter.simulate_takeover)
    elif action == "delay":
        core.send(SetSubtitleDelay(500))
    elif action == "style":
        core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=30)))
    elif action == "language":
        core.send(SelectSubtitle(None))  # today's behaviour: no reload, the request stays held
    else:
        core.send(Seek(5.5))

    if action == "language":
        wait(lambda: core.adapter.active_tracks == ())
        time.sleep(0.3)
        assert not held.done() and len(core.adapter.loads) == loads
        core.send(Stop())  # the held request is still released at teardown
    status = held.result(10)
    assert status in (503, 404) or (action in ("disconnect", "takeover") and status == -1)
    assert head.full_ready.cancelled()
    if action in ("next", "seek_direct", "seek_remux", "delay", "style"):
        wait(lambda: len(core.adapter.loads) == loads + 1)


@pytestmark_service
def test_fast_head_window_end_waits_for_in_flight_full_answer(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extraction ends after the window-end lead: the held full request is answered right then,
    so the switch must wait for that answer (set_active_tracks), never reload instead."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    wait(lambda: head.ready is not None and head.ready.done())
    held = _held_body(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    _advance(core, 3.2)  # past the lead, nothing cached yet
    time.sleep(0.2)
    release.set()
    _, body = held.result(15)
    assert body.startswith(b"WEBVTT")
    wait(lambda: head.full_served)
    time.sleep(0.5)
    assert len(core.adapter.loads) == 1
    assert core.adapter.active_tracks == (head.full_cast_id,)


def _text_with(core: Core, prefix: str) -> Any:
    """The current item's ``_Text`` whose language starts with ``prefix``."""
    return next(t for t in core.service._texts if (t.language or "").startswith(prefix))


@pytestmark_service
def test_fast_head_language_change_while_held_switches_to_new_language_without_load(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M11.32: the held full track is answered with the language selected at answer time, so a
    change made before full extraction ends still switches at the window end with no LOAD."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    en, fr = _text_with(core, "en"), _text_with(core, "fr")
    assert head.full_id == core.snap.tracks.subtitle_id == en.track_id
    wait(lambda: head.ready is not None and head.ready.done())
    held = _held_body(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    core.send(SelectSubtitle(fr.track_id))  # uncached yet: today's head-track switch
    wait(lambda: core.adapter.active_tracks == (fr.cast_id,))
    assert len(core.adapter.loads) == 1 and not held.done()
    release.set()
    _, body = held.result(15)
    assert b"Bonjour" in body and b"Hello" not in body
    wait(lambda: head.full_served)
    assert head.full_id == fr.track_id
    _advance(core, 3.2)  # window end 4.0 s, lead 1.0 s
    wait(lambda: core.adapter.active_tracks == (head.full_cast_id,))
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1
    assert core.snap.tracks.subtitle_id == fr.track_id
    subtitle_ids = [t.id for t in core.snap.tracks.available if t.id.startswith("s:")]
    assert len(subtitle_ids) == len(set(subtitle_ids)) == 3


@pytestmark_service
def test_fast_head_subtitles_off_while_held_serves_load_language_and_never_switches(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off at answer time: the LOAD's language is served, the window end changes nothing; picking
    that language again shows the answered full track with no reload (M11.32)."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    en = _text_with(core, "en")
    wait(lambda: head.ready is not None and head.ready.done())
    held = _held_body(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    core.send(SelectSubtitle(None))
    wait(lambda: core.adapter.active_tracks == ())
    release.set()
    _, body = held.result(15)
    assert b"Hello" in body
    wait(lambda: head.full_served and head.full_id == en.track_id)
    calls = len(core.adapter.calls)
    _advance(core, 3.2)
    time.sleep(0.5)
    assert len(core.adapter.loads) == 1
    assert not any(c[0] == "set_active_tracks" for c in core.adapter.calls[calls:])
    core.send(SelectSubtitle(en.track_id))
    wait(lambda: core.adapter.active_tracks == (head.full_cast_id,))
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1 and core.snap.tracks.subtitle_id == en.track_id


@pytestmark_service
def test_fast_head_language_change_after_full_answer_reloads_once(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change after the extra track was answered (with the old language) reloads once."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    fr = _text_with(core, "fr")
    wait(lambda: head.ready is not None and head.ready.done())
    held = _held_body(core.adapter.loads[-1].tracks[-1].url)
    release.set()
    _, body = held.result(15)
    assert b"Hello" in body
    wait(lambda: head.full_served)
    core.send(SelectSubtitle(fr.track_id))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    time.sleep(0.3)
    assert len(core.adapter.loads) == 2 and core.service._head_window is None
    assert core.adapter.loads[-1].active_track_ids == (fr.cast_id,)


def _held_after_language_changes(
    core: Core, monkeypatch: pytest.MonkeyPatch, *picks: str | None, fail: str | None = None
) -> tuple[Any, threading.Event, Any]:
    """Play the 3-language MKV with the full batch gated (``fail``: that track's full extraction
    fails), hold the extra full track, then select ``picks`` (language prefixes, None = off)."""
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import SubtitleParseError

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    gated = subs.extract_embedded_batch

    async def batch(*args: Any, **kwargs: Any) -> Any:
        res = await gated(*args, **kwargs)
        for stream in args[1]:
            if fail is not None and (stream.language or "").startswith(fail):
                res[stream.index] = SubtitleParseError("simulated per-stream failure")
        return res

    monkeypatch.setattr(subs, "extract_embedded_batch", batch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    wait(lambda: head.ready is not None and head.ready.done())
    held = _held_body(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    for pick in picks:
        cast_ids = () if pick is None else (_text_with(core, pick).cast_id,)
        core.send(SelectSubtitle(None if pick is None else _text_with(core, pick).track_id))
        wait(lambda c=cast_ids: core.adapter.active_tracks == c)  # type: ignore[misc]
    return head, release, held


@pytestmark_service
def test_fast_head_language_change_while_held_past_window_end_switches_without_load(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The M11.31 Gen1 run: language changed while the full track was held, window end passed
    before full extraction ended. M11.31 answered 404 and reloaded; now the new language is
    served (shifted and styled like head tracks) and shown with no LOAD."""
    core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=20)))
    head, release, held = _held_after_language_changes(core, monkeypatch, "fr")
    _advance(core, 3.9)  # past the window end lead while held: nothing may happen yet
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1 and not held.done()
    release.set()
    _, body = held.result(15)
    assert b"Bonjour" in body and b"Hello" not in body and b"line:20%" in body
    wait(lambda: core.adapter.active_tracks == (head.full_cast_id,))
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1 and core.service._head_window is head


@pytestmark_service
def test_fast_head_two_language_changes_while_held_serve_the_last(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, release, held = _held_after_language_changes(core, monkeypatch, "fr", "spa")
    release.set()
    _, body = held.result(15)
    assert b"Hola" in body and b"Bonjour" not in body and b"Hello" not in body
    _advance(core, 3.2)
    wait(lambda: core.adapter.active_tracks == (head.full_cast_id,))
    assert len(core.adapter.loads) == 1 and core.snap.tracks.subtitle_id == head.full_id


@pytestmark_service
def test_fast_head_off_while_held_then_other_cached_language_reloads_once(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, release, held = _held_after_language_changes(core, monkeypatch, None)
    release.set()
    _, body = held.result(15)
    assert b"Hello" in body
    wait(lambda: head.full_served)
    fr = _text_with(core, "fr")
    core.send(SelectSubtitle(fr.track_id))  # cached, not the answered track: one reload
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    time.sleep(0.3)
    assert len(core.adapter.loads) == 2
    assert core.adapter.loads[-1].active_track_ids == (fr.cast_id,)


@pytestmark_service
def test_fast_head_change_to_language_whose_full_extraction_failed_keeps_head_track(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new language is not cached: the LOAD's language answers the held track, the new
    language's head track stays, no reload at the window end; back to the LOAD's language
    shows the answered full track with no reload."""
    head, release, held = _held_after_language_changes(core, monkeypatch, "fr", fail="fr")
    fr = _text_with(core, "fr")
    release.set()
    _, body = held.result(15)
    assert b"Hello" in body and b"Bonjour" not in body
    wait(lambda: head.full_served)
    _advance(core, 3.2)
    time.sleep(0.5)
    assert len(core.adapter.loads) == 1 and core.adapter.active_tracks == (fr.cast_id,)
    core.send(SelectSubtitle(_text_with(core, "en").track_id))
    wait(lambda: core.adapter.active_tracks == (head.full_cast_id,))
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1


def _drop_after_send(url: str) -> socket.socket:
    """Send a GET for ``url`` and return the open socket; closing it drops the request."""
    host_port, path = url.split("://", 1)[1].split("/", 1)
    host, port = host_port.rsplit(":", 1)
    sock = socket.create_connection((host, int(port)), timeout=5)
    sock.sendall(f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\n\r\n".encode())
    return sock


@pytestmark_service
@pytest.mark.parametrize("outcome", ["drop", "fail"])
def test_fast_head_held_full_track_lost_after_lead(
    core: Core, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Past the lead with the full request held: a dropped request means one fallback reload once
    extraction lands; failed extraction means 404 and the head track kept. Never a switch."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch, fail=outcome == "fail")
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    wait(lambda: head.ready is not None and head.ready.done())
    url = core.adapter.loads[-1].tracks[-1].url
    sock = _drop_after_send(url) if outcome == "drop" else None
    held = None if sock else _held_fetch(url)
    wait(lambda: head.full_fetching)
    _advance(core, 3.2)
    time.sleep(0.2)
    if sock is not None:
        sock.close()
        wait(lambda: not head.full_fetching)
        time.sleep(0.2)
    assert len(core.adapter.loads) == 1
    release.set()
    if outcome == "drop":
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 15)
    else:
        assert held is not None and held.result(15) == 404
    time.sleep(0.5)
    _advance(core, 3.6)
    time.sleep(0.3)
    assert len(core.adapter.loads) == (2 if outcome == "drop" else 1)
    assert not head.full_served and not head.full_shown
    assert ("set_active_tracks", (103,)) not in core.adapter.calls


@pytestmark_service
@pytest.mark.parametrize("action", ["stop", "disconnect", "seek_direct", "seek_remux"])
def test_fast_head_teardown_past_lead_with_held_full_track(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Teardown while the full request is held past the lead: 503, then no switch or extra
    reload once the batch would have landed, and the old head's tasks are done."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    core.connect()
    remux = action == "seek_remux"
    core.play(
        _make_remux_mkv(tmp_path, subtitle_tracks=2) if remux else media("sub_multi_lang.mkv")
    )
    head = core.service._head_window
    assert head is not None and head.full_ready is not None
    wait(lambda: head.ready is not None and head.ready.done())
    held = _held_fetch(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    _advance(core, 3.2)
    time.sleep(0.2)
    loads = len(core.adapter.loads)
    assert loads == 1
    if action == "stop":
        core.send(Stop())
    elif action == "disconnect":
        core.send(SelectDevice(None))
    else:
        core.send(Seek(5.5))  # outside the head window: a restart for both DIRECT and REMUX
    status = held.result(10)
    assert status in (503, 404) or (action == "disconnect" and status == -1)
    assert head.full_ready.cancelled()
    expected = loads + (1 if action.startswith("seek") else 0)
    wait(lambda: len(core.adapter.loads) == expected, 15)
    release.set()
    time.sleep(0.8)
    assert len(core.adapter.loads) == expected
    assert ("set_active_tracks", (head.full_cast_id,)) not in core.adapter.calls
    assert not head.full_served and not head.full_shown
    wait(lambda: all(t is None or t.done() for t in (head.ready, head.task)))


@pytestmark_service
def test_fast_head_extraction_outlasting_window_waits_then_switches(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full request held while playback runs through and past the window end: no reload storm,
    the head track stays, and the switch happens once extraction lands."""
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    release, _ = _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    wait(lambda: head.ready is not None and head.ready.done())
    first_active = core.adapter.active_tracks
    held = _held_body(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    for position in (3.0, 3.2, 3.6, 4.0, 4.5, 6.0, 7.5):
        _advance(core, position)
        time.sleep(0.1)
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1
    assert core.adapter.active_tracks == first_active
    assert not any(c[0] == "set_active_tracks" for c in core.adapter.calls)
    release.set()
    _, body = held.result(15)
    assert body.startswith(b"WEBVTT")
    wait(lambda: core.adapter.active_tracks == (head.full_cast_id,))
    _advance(core, 8.0)
    time.sleep(0.5)
    assert len(core.adapter.loads) == 1
    assert core.adapter.calls.count(("set_active_tracks", (head.full_cast_id,))) == 1


@pytestmark_service
def test_fast_head_full_track_shifted_and_styled_like_head_tracks(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    core.connect()
    core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=20)))
    wait(lambda: core.snap.settings.subtitle_style.position_percent == 20)
    core.play(media("sub_multi_lang.mkv"))
    request = core.adapter.loads[-1]
    full = request.tracks[-1]
    head_track = request.tracks[request.active_track_ids[0] - 100]
    _, head_body = fetch(head_track.url)
    _, full_body = fetch(full.url)
    assert b"line:20%" in head_body and b"line:20%" in full_body
    first = re.search(rb"(\d\d:\d\d[:.][\d.]+) -->", head_body)
    assert first is not None and first.group(1) in full_body  # same timing
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    root = tmp_path / "subs"
    assert not list(root.glob(".head-*"))
    # Shifted full-track copy sits in the cache root like any cached full track's (pre-M11.31).
    assert len([p for p in root.glob("*.vtt") if b"line:20%" in p.read_bytes()]) <= 1


@pytestmark_service
def test_fast_head_load_failure_answers_held_full_track(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The device fetched the held full track, then the LOAD failed: the request is released."""
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import CastCommandError

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    _gated_full_batch(monkeypatch)
    held: list[concurrent.futures.Future[int]] = []

    async def fail_load(req: LoadRequest) -> None:
        held.append(_held_fetch(req.tracks[-1].url))
        for _ in range(250):
            head = core.service._head_window
            if head is not None and head.full_fetching:
                break
            await asyncio.sleep(0.02)
        raise CastCommandError("simulated load error")

    monkeypatch.setattr(core.adapter, "load", fail_load)
    core.connect()
    core.send(AddItems((media("sub_multi_lang.mkv"),)), Play())
    wait(lambda: len(held) == 1)
    assert held[0].result(10) in (503, 404)
    wait(lambda: core.service._head_window is None)


@pytestmark_service
def test_fast_head_remux_window_end_switches_to_full_track_without_load(
    core: Core, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    core.connect()
    core.play(_make_remux_mkv(tmp_path, subtitle_tracks=2))
    request = core.adapter.loads[-1]
    head = core.service._head_window
    assert head is not None and request.tracks[-1].track_id == head.full_cast_id
    _, body = fetch(request.tracks[-1].url)
    assert body.startswith(b"WEBVTT") and head.full_served
    _advance(core, 3.2)
    wait(lambda: core.adapter.active_tracks == (head.full_cast_id,))
    time.sleep(0.2)
    assert len(core.adapter.loads) == 1


@pytestmark_service
def test_fast_head_shutdown_answers_held_full_track(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    head = core.service._head_window
    assert head is not None
    held = _held_fetch(core.adapter.loads[-1].tracks[-1].url)
    wait(lambda: head.full_fetching)
    core.service.shutdown()
    assert held.result(10) in (503, 404, -1)


@pytestmark_service
def test_fast_head_subtitles_off_lists_no_full_track(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    _gated_full_batch(monkeypatch)
    core.connect()
    core.play(media("sub_multi_lang.mkv"))
    core.send(SelectSubtitle(None))
    wait(lambda: core.adapter.active_tracks == ())
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    core.send(Play())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    head = core.service._head_window
    assert head is not None and head.full_ready is None
    assert [t.track_id for t in core.adapter.loads[-1].tracks] == [100, 101, 102]


@pytestmark_service
def test_fast_head_load_error_cancels_inherited_subtitle_worker_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import subtitles as subs
    from chromecastplaylist.core.errors import CastCommandError

    monkeypatch.setattr(subs, "HEAD_WINDOW_S", 4.0)
    tempspace.configure(tmp_path / "temp")
    cache = SubtitleCache(tmp_path / "subs")
    harness = Core(tmp_path)
    harness.service = CoreService(
        CoreDeps(
            discovery=lambda: harness.discovery,
            adapter=lambda: harness.adapter,
            server=lambda _d: _server(harness),
            subtitle_cache=lambda: cache,
            prefetch_subtitles=True,
        ),
        position_interval=0.0,
    )
    started = threading.Event()
    cancelled = threading.Event()

    async def blocking_batch(*args: object, **kwargs: object) -> dict[int, str]:
        started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    monkeypatch.setattr(subs, "extract_embedded_batch", blocking_batch)

    async def fail_load(req: LoadRequest) -> None:
        raise CastCommandError("simulated load error")

    monkeypatch.setattr(harness.adapter, "load", fail_load)

    harness.service.start()
    harness.service.subscribe(harness.events.append)
    try:
        harness.connect()
        harness.send(AddItems((media("sub_multi_lang.mkv"),)))
        assert started.wait(10.0)
        harness.send(Play())
        wait(lambda: any(isinstance(e, ErrorOccurred) for e in harness.events))
        wait(lambda: harness.snap.state is PlayerState.IDLE)
        assert cancelled.wait(5.0)
        worker = harness.service._subtitle_worker
        assert worker is not None and worker._idle.is_set()
        assert not list((tmp_path / "subs").glob(".head-*"))
    finally:
        harness.service.shutdown()


# ---- M11.34.2: MediaChanged and Snapshot.media lifecycle ------------------------------------


@pytestmark_service
def test_media_summary_load_audio_switch_stop_disconnect_clear_and_unload(
    core: Core, tmp_path: Path
) -> None:
    path = _hidden_copy(tmp_path, "audio_two_lang.mkv")
    core.connect()
    assert core.snap.media is None

    # Load emits MediaChanged with probed video/audio and zero directory/filename leakage
    core.play(path)
    loaded = core.snap.media
    assert loaded is not None
    assert loaded.container == "matroska"
    assert loaded.size == path.stat().st_size
    assert loaded.duration is not None and loaded.duration > 0
    assert loaded.video is not None and loaded.video.width > 0 and loaded.video.height > 0
    assert loaded.audio is not None and loaded.audio.language == "eng"
    assert loaded.audio.codec == "aac"
    assert any(isinstance(ev, MediaChanged) and ev.media == loaded for ev in core.events)
    assert HIDDEN not in core.snap.to_json()
    assert HIDDEN not in MediaChanged(loaded).to_json()

    # Switching audio track updates AudioSummary via MediaChanged
    core.send(SelectAudio("a:2"))
    wait(
        lambda: (
            core.snap.media is not None
            and core.snap.media.audio is not None
            and core.snap.media.audio.language == "fre"
        )
    )
    switched = core.snap.media
    assert switched is not None and switched.audio is not None
    assert switched.audio.language == "fre" and switched.audio.codec == "opus"
    assert switched.audio != loaded.audio

    # Stop clears Snapshot.media to None and emits MediaChanged(None)
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE and core.snap.media is None)
    assert core.service.snapshot().media is None
    assert any(isinstance(ev, MediaChanged) and ev.media is None for ev in core.events)

    # Playing again restores MediaSummary
    core.send(Play())
    wait(lambda: core.snap.state is PlayerState.PLAYING and core.snap.media is not None)
    assert core.snap.media is not None and core.snap.media.audio is not None
    assert core.snap.media.audio.language == "fre" and core.snap.media.audio.codec == "opus"

    # Removing the current item stops playback and clears Snapshot.media
    current_id = core.snap.queue.current_item_id
    assert current_id is not None
    core.send(RemoveItems((current_id,)))
    wait(lambda: core.snap.state is PlayerState.IDLE and core.snap.media is None)
    assert core.service.snapshot().media is None

    # Disconnecting clears Snapshot.media
    core.play(path)
    assert core.snap.media is not None
    core.send(SelectDevice(None))
    wait(lambda: core.snap.state is PlayerState.DISCONNECTED and core.snap.media is None)
    assert core.service.snapshot().media is None

    # Failed open (unload) clears Snapshot.media
    core.connect()
    core.play(path)
    assert core.snap.media is not None
    broken = tmp_path / "broken.mkv"
    broken.write_bytes(b"not a media file")
    core.send(LoadFiles((broken,)))
    wait(lambda: core.snap.plan is None and core.snap.media is None)
    assert core.service.snapshot().media is None


@pytestmark_service
def test_media_summary_audio_only_file_has_no_video(core: Core, tmp_path: Path) -> None:
    audio_file = tmp_path / "tone_only.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(audio_file),
        ],
        check=True,
    )
    core.connect()
    core.play(audio_file)
    summary = core.snap.media
    assert isinstance(summary, MediaSummary)
    assert summary.video is None
    assert summary.audio is not None and summary.audio.codec == "mp3"
    assert summary.size == audio_file.stat().st_size
    assert "tone_only" not in MediaChanged(summary).to_json()
