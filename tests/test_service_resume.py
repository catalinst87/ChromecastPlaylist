# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M5.3 through CoreService: periodic position save, the resume rule on Play, per-file track and
delay choices (kept across Stop and restarts; a stopped item only records them).

M9.5.2 merged into this file: ``test_resume_tester.py``, ``test_autoadvance.py``,
``test_autoadvance_tester.py``, ``test_pending_press_m618.py``, ``test_service_m610.py``,
``test_service_m67.py``.
"""

import gc
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import service as service_module
from chromecastplaylist.core import tempspace
from chromecastplaylist.core.cast_adapter import IdleReason
from chromecastplaylist.core.commands import (
    AddItems,
    CreatePlaylist,
    DeletePlaylist,
    LoadFiles,
    MoveItems,
    Next,
    Pause,
    Play,
    PlayItem,
    PlayNext,
    RemoveItems,
    RemoveWatched,
    Seek,
    SelectAudio,
    SelectDevice,
    SelectSubtitle,
    SetRepeat,
    SetShuffle,
    SetSubtitleDelay,
    SetVolume,
    Stop,
    UpdateSettings,
    command_from_json,
)
from chromecastplaylist.core.errors import InvalidDataError, StoreError
from chromecastplaylist.core.events import (
    PlayerState,
    PlaylistInfo,
    PlaylistsState,
    Snapshot,
    decode_event,
    event_from_json,
)
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.core.playlists import RepeatMode
from chromecastplaylist.core.resume import ResumeRule
from chromecastplaylist.core.service import ReconnectPolicy
from helpers.service import SHORT as SHORT_M67
from helpers.service import SHORT as SHORT_M610
from helpers.service import (
    TOP,
    PCore,
    SlowProbe,
    clips,
    entry,
    finish,
    hold_loads,
    info,
    media,
    media_rows,
    memory_writes,
    needs_ffmpeg,
    playing,
    position_at,
    probes,  # noqa: F401
    run,
    settle,
    start,
    stopped_at,
    titles,
    wait,
)
from helpers.service import library_db as db
from helpers.service import restart_with_resume as restart

# the fixtures are 10 s long: inside the default 2 min tail, so every resume would restart
SHORT = ResumeRule(min_s=2.0, watched_fraction=0.95, tail_s=0.5)


def resume_after_stop(core: PCore, at: float) -> float:
    """Position the playing item at ``at``, Stop, Play: the start position of the new LOAD."""
    position_at(core, at)
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    loads = len(core.adapter.loads)
    core.send(Play())
    wait(lambda: len(core.adapter.loads) > loads and core.snap.state is PlayerState.PLAYING)
    return core.adapter.loads[-1].start_position


@needs_ffmpeg
def test_position_is_saved_while_playing_and_not_while_paused(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.2)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))  # direct: receiver time is media time
        writes = memory_writes(core)
        position_at(core, 4.0)
        wait(lambda: any(w >= 4.0 for w in writes))  # no Pause/Stop: the timer wrote it
        assert stopped_at(tmp_path) is not None and stopped_at(tmp_path) >= 4.0
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        core.done()
        count = len(writes)
        time.sleep(1.0)  # five intervals while paused
        assert len(writes) == count
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.done()
        count = len(writes)
        time.sleep(1.0)  # and while idle
        assert len(writes) == count
        assert not core.errors()
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_unchanged_position_is_not_written_again(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.2)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 4.0)
        core.service._position_now = lambda: 4.0  # type: ignore[method-assign]  # frozen device
        time.sleep(0.5)
        writes = memory_writes(core)
        time.sleep(1.0)
        assert len(set(writes)) <= 1  # at most the one write of the frozen position
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_default_rule_restarts_a_ten_second_file(tmp_path: Path) -> None:
    """Stop at 99 % then Play started at 99 % before M5.3; now any position of a 10 s file is in
    the 2 min tail (watched), so Play restarts it, and the file is marked watched."""
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        assert resume_after_stop(core, 5.0) == 0.0
        # the 2 min tail restarts but does not mark watched (the row exists since M6.9: mode)
        assert [row[4] for row in media_rows(tmp_path)] == [0]
        assert resume_after_stop(core, 9.9) == 0.0
        core.done()
        assert [row[4] for row in media_rows(tmp_path)] == [1]  # 99 %: marked watched
        core.send(RemoveWatched())
        core.done()
        assert core.titles() == []
    finally:
        core.service.shutdown()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("at", "start_at"),
    [(1.9, 0.0), (2.0, 2.0), (6.0, 6.0), (9.4, 9.4), (9.6, 0.0)],
)
def test_rule_edges_through_play(tmp_path: Path, at: float, start_at: float) -> None:
    core = run(tmp_path, resume_rule=SHORT)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))  # 10.0 s: watched from 9.5 s
        assert resume_after_stop(core, at) == pytest.approx(start_at, abs=0.05)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_relaunch_resumes_at_the_saved_offset(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT, save_interval=0.2)
    core.connect()
    core.play(media("ext_sub.mp4"))
    position_at(core, 6.0)
    wait(lambda: (stopped_at(tmp_path) or 0.0) >= 6.0)  # the periodic save, no Stop
    core = restart(tmp_path, core, resume_rule=SHORT)
    try:
        core.connect()
        core.send(Play())
        wait(lambda: core.adapter.loads and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].start_position == pytest.approx(6.0, abs=0.6)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_resume_on_play_off_still_starts_at_zero(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT, resume_on_play=False)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        assert resume_after_stop(core, 6.0) == 0.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_choices_on_a_stopped_item_are_recorded_and_kept_by_play(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.send(SelectSubtitle("x:0"), SetSubtitleDelay(1500))
        settle(core)
        assert len(core.adapter.loads) == 1 and core.snap.state is PlayerState.IDLE
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.snap.tracks.subtitle_id == "x:0"
        assert core.snap.tracks.subtitle_delay_ms == 1500  # Play no longer resets it to 0
        assert core.adapter.loads[-1].active_track_ids == (100,)
        assert not core.errors()
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_audio_switch_on_a_stopped_item_does_not_start_playback(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE and core.service._output is None)
        core.send(SelectAudio("a:2"))
        settle(core)
        assert len(core.adapter.loads) == 1 and core.snap.state is PlayerState.IDLE
        assert core.snap.tracks.audio_id == "a:2"
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        plan = core.snap.plan and core.snap.plan.plan
        assert plan is not None and (plan.mode, plan.audio_index) == (PlayMode.AUDIO_TRANSCODE, 2)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_burn_in_on_a_stopped_item_waits_for_play(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("sub_pgs.mkv"))
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.send(SelectSubtitle("s:2"))
        settle(core)
        assert len(core.adapter.loads) == 1 and core.service._output is None
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        plan = core.snap.plan and core.snap.plan.plan
        assert plan is not None and plan.burn_subtitle_index == 2
        assert core.snap.tracks.subtitle_id == "s:2"
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_choices_survive_a_restart_and_a_new_load_of_the_file(tmp_path: Path) -> None:
    core = run(tmp_path)
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    core.send(SelectAudio("a:2"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    core.send(SetSubtitleDelay(-300))
    core.done()
    core = restart(tmp_path, core)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))  # LoadFiles: a new item of the same file
        assert core.snap.tracks.audio_id == "a:2"
        assert core.snap.tracks.subtitle_delay_ms == -300
        rows = media_rows(tmp_path)
        assert len(rows) == 1 and rows[0][1:4] == (2, None, -300)
        assert str(rows[0][0]).endswith("audio_two_lang.mkv")
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_subtitle_off_is_remembered(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        default = core.snap.tracks.subtitle_id
        core.send(SelectSubtitle(None))
        core.done()
        assert media_rows(tmp_path)[0][2] == "off"
        core.send(LoadFiles((media("ext_sub.mp4"),)))
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.snap.tracks.subtitle_id is None
        assert default is None or default != core.snap.tracks.subtitle_id
    finally:
        core.service.shutdown()


@needs_ffmpeg
@pytest.mark.parametrize(("audio", "subtitle"), [(9, "x:7"), (1, "s:99"), (None, "garbage")])
def test_a_remembered_track_that_is_gone_falls_back_to_the_defaults(
    tmp_path: Path, audio: int | None, subtitle: str
) -> None:
    path = media("audio_two_lang.mkv")
    fresh = run(tmp_path)
    try:
        fresh.connect()
        fresh.play(path)
        defaults = (fresh.snap.tracks.audio_id, fresh.snap.tracks.subtitle_id)
        loaded = fresh.service._media
        assert loaded is not None and loaded.fingerprint is not None
        key = loaded.fingerprint
    finally:
        fresh.service.shutdown()
    with sqlite3.connect(db(tmp_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO media (fingerprint, last_path, audio_pref, subtitle_pref)"
            " VALUES (?, ?, ?, ?)",
            (key, str(path), audio, subtitle),
        )
    core = start(tmp_path, db(tmp_path))
    try:
        core.connect()
        core.play(path)
        assert (core.snap.tracks.audio_id, core.snap.tracks.subtitle_id) == defaults
        assert not core.errors()
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_without_a_store_choices_are_kept_in_memory(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, None)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.send(SelectAudio("a:2"))
        settle(core)
        core.play(media("audio_two_lang.mkv"))
        assert core.snap.tracks.audio_id == "a:2"
    finally:
        core.service.shutdown()


# ---- from test_resume_tester.py ----------------------------------------------------
# M5.3 tester: the real default rule end to end on a long file, periodic save under faults,
# per-file choices on odd inputs. Tests only (the product code is untouched).

LONG_S = 400.0  # default rule: watched from 280 s (2 min tail; 95 % would be 380 s)


@pytest.fixture(scope="module")
def long_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A 400 s direct-playable clip (the shared fixtures are 10 s, inside the 2 min tail)."""
    path = tmp_path_factory.mktemp("long") / "long.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=2:duration={LONG_S}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={LONG_S}",
            "-c:v", "libx264", "-preset", "ultrafast", "-profile:v", "high", "-level", "4.1",
            "-pix_fmt", "yuv420p", "-g", "20", "-c:a", "aac", "-b:a", "16k", "-ac", "2",
            "-movflags", "+faststart", str(path),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip
    return path


def duration_of(core: PCore) -> float:
    d = core.service._duration()
    assert d is not None and d > 300
    return d


def stop_play(core: PCore, at: float) -> float:
    position_at(core, at)
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    loads = len(core.adapter.loads)
    core.send(Play())
    wait(lambda: len(core.adapter.loads) > loads and core.snap.state is PlayerState.PLAYING)
    return core.adapter.loads[-1].start_position


@needs_ffmpeg
def test_real_rule_on_a_long_file_edges_and_midpoint(tmp_path: Path, long_file: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(long_file)
        d = duration_of(core)
        tail = d - 120.0
        assert stop_play(core, 9.9) == 0.0
        assert stop_play(core, 10.2) == pytest.approx(10.2, abs=0.6)  # 10 s resumes
        assert stop_play(core, d / 2) == pytest.approx(d / 2, abs=0.6)  # Stop at 50 % resumes
        assert stop_play(core, tail - 0.5) == pytest.approx(tail - 0.5, abs=0.6)
        assert stop_play(core, tail + 0.5) == 0.0  # inside the last 2 min
        assert stop_play(core, d * 0.99) == 0.0  # Stop at 99 %, Play now starts at 0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_real_rule_95_percent_edges_with_no_tail(tmp_path: Path, long_file: Path) -> None:
    core = run(tmp_path, resume_rule=ResumeRule(tail_s=0.0))
    try:
        core.connect()
        core.play(long_file)
        d = duration_of(core)
        assert stop_play(core, d * 0.95 - 1.0) == pytest.approx(d * 0.95 - 1.0, abs=0.6)
        assert stop_play(core, d * 0.95 + 0.5) == 0.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_watched_mark_only_from_95_percent_not_from_the_tail(
    tmp_path: Path, long_file: Path
) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(long_file)
        d = duration_of(core)
        stop_play(core, d - 60.0)  # 85 %: restart (tail) but not marked
        core.done()
        assert [r[4] for r in media_rows(tmp_path)] in ([], [0])
        stop_play(core, d * 0.96)
        core.done()
        assert [r[4] for r in media_rows(tmp_path)] == [1]
        # decision to report: the mark is never cleared; replaying from 0 and stopping early
        # keeps it, and RemoveWatched still removes the item
        position_at(core, 3.0)
        core.send(Stop())
        core.done()
        assert [r[4] for r in media_rows(tmp_path)] == [1]
        core.send(RemoveWatched())
        core.done()
        assert core.titles() == []
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_the_rule_is_not_applied_to_a_takeover_resume(tmp_path: Path, long_file: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(long_file)
        d = duration_of(core)
        position_at(core, d - 30.0)  # watched zone
        core.on_loop(core.adapter.simulate_takeover)
        wait(lambda: "cast_taken_over" in core.errors())
        loads = len(core.adapter.loads)
        core.send(Play())  # take it back where we were: no rule
        wait(
            lambda: len(core.adapter.loads) == loads + 1 and core.snap.state is PlayerState.PLAYING
        )
        assert core.adapter.loads[-1].start_position == pytest.approx(d - 30.0, abs=1.0)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_play_item_and_next_never_resume(tmp_path: Path, long_file: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(long_file, media("ext_sub.mp4"))
        first = core.snap.queue.current_item_id
        assert first is not None
        position_at(core, 150.0)
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.send(PlayItem(first))  # an explicit pick plays from the top
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].start_position == 0.0
        core.send(Next())
        wait(lambda: len(core.adapter.loads) == 3)
        assert core.adapter.loads[-1].start_position == 0.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_resume_off_restarts_even_in_the_resume_zone(tmp_path: Path, long_file: Path) -> None:
    core = run(tmp_path, resume_on_play=False)
    try:
        core.connect()
        core.play(long_file)
        assert stop_play(core, 150.0) == 0.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_relaunch_with_the_real_rule_resumes_a_long_file(tmp_path: Path, long_file: Path) -> None:
    core = run(tmp_path, save_interval=0.1)
    core.connect()
    core.play(long_file)
    position_at(core, 150.0)
    wait(lambda: (stopped_at(tmp_path) or 0.0) >= 149.0)  # the timer, no Stop
    core = restart(tmp_path, core)
    try:
        core.connect()
        core.send(Play())
        wait(lambda: core.adapter.loads and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].start_position == pytest.approx(150.0, abs=1.0)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_no_periodic_write_while_the_connection_is_down(tmp_path: Path, long_file: Path) -> None:
    core = run(
        tmp_path,
        save_interval=0.05,
        reconnect=ReconnectPolicy(first=5.0, maximum=5.0, keep_load=60.0, attempt_timeout=1.0),
    )
    try:
        core.connect()
        core.play(long_file)
        position_at(core, 100.0)
        wait(lambda: (stopped_at(tmp_path) or 0.0) >= 99.0)
        core.on_loop(core.adapter.simulate_socket_loss)
        wait(lambda: core.snap.state is PlayerState.CONNECTING)
        core.done()
        writes = memory_writes(core)
        time.sleep(0.6)
        assert writes == []
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_seek_is_not_overwritten_by_the_timer(tmp_path: Path, long_file: Path) -> None:
    """The device answers the seek at once (the fake does): no later write has the old position."""
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(long_file)
        position_at(core, 50.0)
        wait(lambda: (stopped_at(tmp_path) or 0.0) >= 49.0)
        writes = memory_writes(core)
        core.send(Seek(300.0))
        wait(lambda: any(w == pytest.approx(300.0, abs=1.0) for w in writes))
        time.sleep(0.4)
        first = next(i for i, w in enumerate(writes) if w > 200.0)
        assert all(w > 200.0 for w in writes[first:]), writes
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_silent_device_seek_is_not_overwritten_by_the_second_tick(
    tmp_path: Path, long_file: Path
) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(long_file)
        position_at(core, 50.0)
        wait(lambda: (stopped_at(tmp_path) or 0.0) >= 49.0)
        writes = memory_writes(core)

        async def mute_seek(_position: float) -> None:  # the device has not answered yet
            return None

        core.adapter.seek = mute_seek  # type: ignore[method-assign]
        core.send(Seek(300.0))
        wait(lambda: any(w == pytest.approx(300.0, abs=1.0) for w in writes))
        time.sleep(0.4)
        first = next(i for i, w in enumerate(writes) if w > 200.0)
        assert all(w > 200.0 for w in writes[first:]), writes
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_periodic_store_failure_reports_keeps_memory_and_the_timer_goes_on(
    tmp_path: Path, long_file: Path
) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(long_file)
        position_at(core, 40.0)
        wait(lambda: (stopped_at(tmp_path) or 0.0) >= 39.0)
        service = core.service
        store = service._store
        assert store is not None and service._active is not None
        before = service._playlists[service._active]
        real = store.run
        broken = {"on": True}

        async def run_(fn: Any) -> Any:
            if broken["on"] and "save_memory" in repr(fn):
                raise StoreError("disk gone")
            return await real(fn)

        store.run = run_  # type: ignore[method-assign]
        position_at(core, 90.0)
        wait(lambda: "store_error" in core.errors())
        assert service._playlists[service._active] == before  # memory unchanged
        assert core.snap.state is PlayerState.PLAYING  # the loop keeps running
        broken["on"] = False
        wait(lambda: (stopped_at(tmp_path) or 0.0) >= 89.0)  # the next tick writes it
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_shutdown_with_a_save_due_leaves_no_task_thread_or_warning(
    tmp_path: Path, long_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    before = {t.name for t in threading.enumerate()}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        core = run(tmp_path, save_interval=0.001)
        core.connect()
        core.play(long_file)
        position_at(core, 20.0)
        time.sleep(0.3)  # about 300 saves due
        core.service.shutdown()
        time.sleep(0.2)
        gc.collect()
    bad = [str(w.message) for w in caught if "never awaited" in str(w.message)]
    assert bad == []
    assert not [
        r for r in caplog.records if "destroyed" in r.getMessage() or "never" in r.getMessage()
    ]
    assert {t.name for t in threading.enumerate()} <= before | {"MainThread"}


def two_lang_key(tmp_path: Path) -> str:
    with sqlite3.connect(db(tmp_path)) as conn:
        (key,) = conn.execute("SELECT fingerprint FROM media").fetchone()
    return str(key)


@needs_ffmpeg
def test_choices_follow_a_copy_of_the_file_under_another_path(tmp_path: Path) -> None:
    src = media("audio_two_lang.mkv")
    copy = tmp_path / "elsewhere" / "renamed.mkv"
    copy.parent.mkdir()
    shutil.copy2(src, copy)
    core = run(tmp_path)
    try:
        core.connect()
        core.play(src)
        core.send(SelectAudio("a:2"), SetSubtitleDelay(250))
        core.done()
        core.play(copy)
        assert core.snap.tracks.audio_id == "a:2" and core.snap.tracks.subtitle_delay_ms == 250
        assert len(media_rows(tmp_path)) == 1  # one media row: the same fingerprint
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_changed_file_gets_the_defaults(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        defaults = core.snap.tracks.audio_id
        core.send(SelectAudio("a:2"), SetSubtitleDelay(250))
        core.done()
        core.play(media("sub_srt.mkv"))  # another file
        assert core.snap.tracks.subtitle_delay_ms == 0
        assert core.snap.tracks.audio_id != "a:2" or defaults == "a:2"
    finally:
        core.service.shutdown()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("audio", "subtitle", "delay"),
    [
        ("abc", "s:abc", "x"),
        (-5, "x:-1", 10**12),
        (3.5, "", -(10**12)),
        (None, "off", 0),
        (2**62, "s:", 7),
        (b"\xff", b"\xff\xfe", b"\x00"),
    ],
)
def test_nonsense_in_the_media_row_does_not_break_a_load(
    tmp_path: Path, audio: object, subtitle: object, delay: object
) -> None:
    path = media("audio_two_lang.mkv")
    fresh = run(tmp_path)
    try:
        fresh.connect()
        fresh.play(path)
        defaults = (fresh.snap.tracks.audio_id, fresh.snap.tracks.subtitle_id)
        loaded = fresh.service._media
        assert loaded is not None and loaded.fingerprint is not None
        key = loaded.fingerprint
    finally:
        fresh.service.shutdown()
    with sqlite3.connect(db(tmp_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO media (fingerprint, last_path, audio_pref, subtitle_pref,"
            " subtitle_delay_ms) VALUES (?, ?, ?, ?, ?)",
            (key, str(path), audio, subtitle, delay),
        )
    core = start(tmp_path, db(tmp_path))
    try:
        core.connect()
        core.play(path)
        assert (core.snap.tracks.audio_id, core.snap.tracks.subtitle_id) == defaults or (
            subtitle == "off"
        )
        assert core.snap.tracks.subtitle_delay_ms in (0, 7)
        assert not core.errors()
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_failed_choice_write_reports_and_the_choice_still_plays(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        store = core.service._store
        assert store is not None

        async def broken(_fn: Any) -> Any:
            raise StoreError("disk gone")

        store.run = broken  # type: ignore[method-assign]
        core.send(SelectAudio("a:2"))
        wait(lambda: "store_error" in core.errors())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.snap.tracks.audio_id == "a:2"
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_choices_after_end_of_media_are_recorded_only(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: core.snap.state is PlayerState.FINISHED and core.service._output is None)
        core.send(SelectAudio("a:2"), SetSubtitleDelay(400))
        settle(core)
        assert len(core.adapter.loads) == 1 and core.snap.state is PlayerState.FINISHED
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.snap.tracks.audio_id == "a:2" and core.snap.tracks.subtitle_delay_ms == 400
        assert [r[4] for r in media_rows(tmp_path)] == [1]  # played to the end: watched
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_choices_after_a_takeover_are_recorded_only(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("sub_pgs.mkv"))
        core.on_loop(core.adapter.simulate_takeover)
        wait(lambda: "cast_taken_over" in core.errors())
        loads = len(core.adapter.loads)
        core.send(SelectSubtitle("s:2"), SetSubtitleDelay(100))
        settle(core)
        assert len(core.adapter.loads) == loads and core.service._output is None
        core.send(Play())
        wait(
            lambda: len(core.adapter.loads) == loads + 1 and core.snap.state is PlayerState.PLAYING
        )
        plan = core.snap.plan and core.snap.plan.plan
        assert plan is not None and plan.burn_subtitle_index == 2
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_paused_item_still_reloads_paused_on_an_audio_switch(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        core.send(SelectAudio("a:2"))
        wait(lambda: len(core.adapter.loads) == 2)
        assert core.adapter.loads[-1].autoplay is False
        wait(lambda: core.snap.state is PlayerState.PAUSED)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_choices_while_reconnecting_are_refused(tmp_path: Path) -> None:
    core = run(
        tmp_path,
        reconnect=ReconnectPolicy(first=5.0, maximum=5.0, keep_load=60.0, attempt_timeout=1.0),
    )
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        core.on_loop(core.adapter.simulate_socket_loss)
        wait(lambda: core.snap.state is PlayerState.CONNECTING)
        core.send(SelectAudio("a:2"))
        wait(lambda: "cast_not_connected" in core.errors())
        assert len(core.adapter.loads) == 1
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_the_same_file_twice_in_a_queue_shares_the_choice(tmp_path: Path) -> None:
    path = media("audio_two_lang.mkv")
    core = run(tmp_path)
    try:
        core.connect()
        core.play(path, path)
        core.send(SelectAudio("a:2"))
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        core.send(Next())
        wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
        assert core.snap.tracks.audio_id == "a:2"
        assert len(media_rows(tmp_path)) == 1
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_the_delay_survives_stop_then_play(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        core.send(SetSubtitleDelay(900), Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.snap.tracks.subtitle_delay_ms == 900
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_burn_in_choice_survives_a_restart(tmp_path: Path) -> None:
    core = run(tmp_path)
    core.connect()
    core.play(media("sub_pgs.mkv"))
    core.send(SelectSubtitle("s:2"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    core = restart(tmp_path, core)
    try:
        core.connect()
        core.play(media("sub_pgs.mkv"))
        plan = core.snap.plan and core.snap.plan.plan
        assert plan is not None and plan.burn_subtitle_index == 2
    finally:
        core.service.shutdown()


# ---- from test_autoadvance.py ------------------------------------------------------
# M5.4: auto-advance on FINISHED (repeat, shuffle, stale ends), preload of the next item and
# its cancellation, and the M5.4.5 seek target kept until the device reports it.


@pytest.fixture
def core(tmp_path: Path) -> Iterator[PCore]:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, None)
    yield harness
    harness.service.shutdown()


def play_through(core: PCore, loads: int) -> None:
    """Finish each load as soon as it plays, until ``loads`` LOADs were made."""
    for n in range(1, loads + 1):
        wait(lambda n=n: len(core.adapter.loads) == n and core.snap.state is PlayerState.PLAYING)
        finish(core)


@needs_ffmpeg
def test_a_five_file_playlist_plays_through_unattended(core: PCore, tmp_path: Path) -> None:
    core.connect()
    files = clips(tmp_path, 5)
    core.play(*files)
    play_through(core, 5)
    wait(lambda: core.snap.state is PlayerState.FINISHED and core.service._output is None)
    settle(core)
    assert titles(core) == ["c0", "c1", "c2", "c3", "c4"]  # each once, none skipped
    assert core.snap.queue.current_item_id == core.snap.queue.entries[-1].item_id
    assert not core.errors()


@needs_ffmpeg
def test_repeat_all_wraps_and_repeat_one_replays(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 2))
    core.send(SetRepeat(RepeatMode.ALL))
    play_through(core, 3)
    wait(lambda: len(core.adapter.loads) == 4)
    assert titles(core) == ["c0", "c1", "c0", "c1"]
    core.send(SetRepeat(RepeatMode.ONE))
    core.done()
    finish(core)
    wait(lambda: len(core.adapter.loads) == 5 and core.snap.state is PlayerState.PLAYING)
    assert titles(core)[-1] == "c1"


@needs_ffmpeg
def test_shuffle_follows_the_play_order(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 4))
    core.send(SetShuffle(True))
    core.done()
    order = [e.title for e in core.snap.queue.entries]
    assert order[0] == "c0"  # the current item stays first
    play_through(core, 4)
    wait(lambda: core.snap.state is PlayerState.FINISHED and core.service._output is None)
    settle(core)
    assert titles(core) == order


@needs_ffmpeg
def test_a_stale_finished_does_not_advance(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 3))
    old_session = core.adapter.session_id
    core.send(Next())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    core.on_loop(
        lambda: core.adapter.emit(core.adapter._media(IdleReason.FINISHED, session_id=old_session))
    )
    settle(core)
    assert titles(core) == ["c0", "c1"]
    assert core.snap.state is PlayerState.PLAYING


@needs_ffmpeg
def test_stop_then_a_late_finished_does_not_advance(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 2))
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    finish(core)
    settle(core)
    assert titles(core) == ["c0"]


@needs_ffmpeg
def test_an_error_end_does_not_advance(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 2))
    core.on_loop(core.adapter.simulate_playback_error)
    wait(lambda: core.errors() == ["cast_playback_failed"])
    settle(core)
    assert titles(core) == ["c0"]


@needs_ffmpeg
def test_the_next_item_is_probed_once_while_the_current_plays(
    core: PCore, tmp_path: Path, probes: list[str]
) -> None:
    core.connect()
    core.play(*clips(tmp_path, 3))
    wait(lambda: probes == ["c0", "c1"])  # c1 preloaded while c0 plays
    preload = core.service._preload
    assert preload is not None and preload[0] == core.snap.queue.entries[1].item_id
    finish(core)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    wait(lambda: probes == ["c0", "c1", "c2"])  # c1 not probed again; c2 preloaded
    settle(core)
    assert probes == ["c0", "c1", "c2"]


@needs_ffmpeg
def test_no_preload_after_the_last_item_or_with_repeat_one(
    core: PCore, tmp_path: Path, probes: list[str]
) -> None:
    core.connect()
    core.play(*clips(tmp_path, 2))
    core.send(SetRepeat(RepeatMode.ONE))
    settle(core)
    assert core.service._preload is None  # repeat one: the auto-advance replays c0
    core.send(SetRepeat(RepeatMode.OFF), Next())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    settle(core)
    assert core.service._preload is None  # c1 is the last item


@needs_ffmpeg
def test_a_jump_cancels_the_preload(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowProbe("c1")
    monkeypatch.setattr(service_module, "probe", slow)
    core.connect()
    core.play(*clips(tmp_path, 4))
    wait(lambda: "c1" in slow.started)  # preloading c1
    core.send(PlayItem(core.snap.queue.entries[2].item_id))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert slow.cancelled == ["c1"]
    assert titles(core) == ["c0", "c2"]
    wait(lambda: slow.started[-1] == "c3")  # the new next item is preloaded
    preload = core.service._preload
    assert preload is not None and preload[0] == core.snap.queue.entries[3].item_id


@needs_ffmpeg
def test_a_queue_change_cancels_the_preload_and_preloads_the_new_next(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowProbe("c1")
    monkeypatch.setattr(service_module, "probe", slow)
    core.connect()
    core.play(*clips(tmp_path, 3))
    wait(lambda: "c1" in slow.started)
    core.send(RemoveItems((core.snap.queue.entries[1].item_id,)))
    wait(lambda: slow.cancelled == ["c1"] and slow.started[-1] == "c2")
    finish(core)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert titles(core) == ["c0", "c2"]
    assert core.snap.state is PlayerState.PLAYING


@needs_ffmpeg
def test_a_failed_preload_is_reported_by_the_load(
    core: PCore, tmp_path: Path, probes: list[str]
) -> None:
    files = clips(tmp_path, 2)
    core.connect()
    core.play(files[0], tmp_path / "gone.mp4", files[1])
    wait(lambda: "gone" in probes)
    finish(core)
    wait(lambda: core.errors() == ["media_not_found"])
    assert probes.count("gone") == 2  # the preload failed quietly; the load probed and reported


@needs_ffmpeg
def test_shutdown_while_preloading_leaves_nothing_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowProbe("c1")
    monkeypatch.setattr(service_module, "probe", slow)
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, None)
    harness.connect()
    harness.play(*clips(tmp_path, 2))
    wait(lambda: "c1" in slow.started)
    harness.service.shutdown()
    assert slow.cancelled == ["c1"]


@needs_ffmpeg
def test_a_backward_seek_survives_a_stale_report_of_the_old_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 8.0)
        writes = memory_writes(core)

        async def mute_seek(_position: float) -> None:
            return None

        core.adapter.seek = mute_seek  # type: ignore[method-assign]
        core.send(Seek(2.0))
        wait(lambda: 2.0 in writes)
        position_at(core, 8.0)  # a status from before the seek: not the seek's answer
        settle(core, 0.3)
        assert all(w == 2.0 for w in writes[writes.index(2.0) :]), writes
        core.adapter.position = 2.5  # the device now reports the seek: its position counts
        core.on_loop(lambda: core.adapter.emit(core.adapter._media()))
        wait(lambda: core.service._seek_target is None)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_load_files_after_a_seek_drops_the_target(core: PCore, tmp_path: Path) -> None:
    core.connect()
    files = clips(tmp_path, 2)
    core.play(*files)
    core.send(Seek(5.0))
    core.done()
    core.send(LoadFiles((files[1],)))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert core.service._seek_target is None


# ---- from test_autoadvance_tester.py -----------------------------------------------
# M5.4 tester: attacks on auto-advance, preload and the seek target. Tests only.


def next_id(core: PCore) -> str:
    """Item id the auto-advance would play next, by the public queue."""
    ids = [e.item_id for e in core.snap.queue.entries]
    return ids[ids.index(core.snap.queue.current_item_id) + 1]


def leftover(name: str) -> list[str]:
    """Child processes of this test run named ``name`` (other runs in parallel do not count)."""
    out = subprocess.run(
        ["pgrep", "-a", "-P", str(os.getpid()), name], capture_output=True, text=True
    ).stdout
    return out.splitlines()


@needs_ffmpeg
def test_a_double_finished_advances_once(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 3))
    core.on_loop(
        lambda: (core.adapter.simulate_end_of_media(), core.adapter.simulate_end_of_media())
    )
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    settle(core)
    assert titles(core) == ["c0", "c1"]
    assert not core.errors()


@needs_ffmpeg
def test_repeat_all_with_one_item_replays_it(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 1))
    core.send(SetRepeat(RepeatMode.ALL))
    core.done()
    finish(core)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert titles(core) == ["c0", "c0"]


@needs_ffmpeg
def test_repeat_off_stops_after_the_last_item_without_error(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 1))
    finish(core)
    wait(lambda: core.snap.state is PlayerState.FINISHED)
    settle(core)
    assert titles(core) == ["c0"] and not core.errors()
    assert core.service._output is None


@needs_ffmpeg
def test_the_next_item_removed_at_the_finish_ends_quietly(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 2))
    core.send(RemoveItems((next_id(core),)))
    core.done()
    finish(core)
    wait(lambda: core.snap.state is PlayerState.FINISHED)
    settle(core)
    assert titles(core) == ["c0"] and not core.errors()


@needs_ffmpeg
def test_repeat_changed_just_before_the_finish(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 2))
    core.send(Next())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    core.send(SetRepeat(RepeatMode.ALL), SetRepeat(RepeatMode.OFF))
    core.done()
    finish(core)
    wait(lambda: core.snap.state is PlayerState.FINISHED)
    settle(core)
    assert titles(core) == ["c0", "c1"]


@needs_ffmpeg
def test_finished_while_offline_does_not_crash_or_skip(core: PCore, tmp_path: Path) -> None:
    """A FINISHED that arrives during an outage: the core stays alive and consistent."""
    core.connect()
    core.play(*clips(tmp_path, 3))
    core.on_loop(core.adapter.simulate_socket_loss)
    wait(lambda: core.snap.state is not PlayerState.PLAYING)
    finish(core)
    settle(core)
    loads_offline = len(core.adapter.loads)
    assert loads_offline <= 2, titles(core)  # never more than one advance
    core.on_loop(core.adapter.simulate_reconnect)
    settle(core, 1.0)
    # alive: a command still works and nothing was skipped past c1
    core.send(SetVolume(0.3))
    core.done()
    assert set(titles(core)) <= {"c0", "c1"}


@needs_ffmpeg
def test_advance_from_a_transcoded_item_leaves_no_ffmpeg(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(media("sub_pgs.mkv"), media("ext_sub.mp4"))
    core.send(SelectSubtitle("s:2"))  # PGS: burn-in, a video transcode job runs
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    wait(lambda: core.job_pid() is not None)
    pid = core.job_pid()
    finish(core)
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    wait(lambda: not _alive(pid))
    assert core.job_pid() is None  # the direct item runs no job
    assert core.snap.queue.entries[1].item_id == core.snap.queue.current_item_id


def _alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")


@needs_ffmpeg
def test_watched_mark_and_memory_follow_the_advance(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), media("container_mp4_faststart.mp4"))
        finish(core)
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        core.done()
        assert [r[4] for r in media_rows(tmp_path)].count(1) == 1  # only the finished one
        position_at(core, 0.5)
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.done()
        # the memory is the second item (a restart plays it), not the finished first one
        entries = core.snap.queue.entries
        assert core.snap.queue.current_item_id == entries[1].item_id
        assert stopped_at(tmp_path) is not None
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_removed_and_re_added_next_item_is_probed_afresh(
    core: PCore,
    tmp_path: Path,
    probes: list[str],
) -> None:
    files = clips(tmp_path, 3)
    core.connect()
    core.play(*files)
    wait(lambda: probes == ["c0", "c1"])
    old = next_id(core)
    core.send(RemoveItems((old,)), AddItems((files[1],), before=core.snap.queue.entries[2].item_id))
    core.done()
    wait(lambda: core.service._preload is not None and core.service._preload[0] != old)
    assert core.service._preload is not None
    assert core.service._preload[0] == next_id(core)
    finish(core)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    settle(core)
    # c1 probed by the first preload and by the new one, never a third time by the load
    assert probes.count("c1") <= 2, probes


@needs_ffmpeg
def test_the_preload_follows_shuffle_playnext_move_and_repeat(core: PCore, tmp_path: Path) -> None:
    files = clips(tmp_path, 5)
    core.connect()
    core.play(*files)

    def preload_is_next() -> bool:
        p = core.service._preload
        return p is not None and p[0] == next_id(core)

    wait(preload_is_next)
    extra = tmp_path / "extra.mp4"
    shutil.copy(media("ext_sub.mp4"), extra)
    core.send(PlayNext((extra,)))
    core.done()
    wait(preload_is_next)
    core.send(
        MoveItems((core.snap.queue.entries[3].item_id,), before=core.snap.queue.entries[1].item_id)
    )
    core.done()
    wait(preload_is_next)
    core.send(SetShuffle(True))
    core.done()
    wait(preload_is_next)
    core.send(SetShuffle(False))
    core.done()
    wait(preload_is_next)
    core.send(SetRepeat(RepeatMode.ONE))
    core.done()
    wait(lambda: core.service._preload is None)
    core.send(SetRepeat(RepeatMode.OFF))
    core.done()
    wait(preload_is_next)


@needs_ffmpeg
def test_a_slow_preload_does_not_delay_the_current_items_commands(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowProbe("c1")
    monkeypatch.setattr(service_module, "probe", slow)
    core.connect()
    core.play(*clips(tmp_path, 2))
    wait(lambda: "c1" in slow.started)
    start_t = time.monotonic()
    core.send(Pause())
    wait(lambda: core.snap.state is PlayerState.PAUSED, seconds=2)
    core.send(Play())
    wait(lambda: core.snap.state is PlayerState.PLAYING, seconds=2)
    core.send(Seek(3.0), SetVolume(0.2))
    core.done()
    assert time.monotonic() - start_t < 3
    assert core.service._preload is not None  # still hanging, untouched


@needs_ffmpeg
def test_load_files_during_a_preload_cancels_it(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowProbe("c1")
    monkeypatch.setattr(service_module, "probe", slow)
    core.connect()
    core.play(*clips(tmp_path, 2))
    wait(lambda: "c1" in slow.started)
    other = tmp_path / "other.mp4"
    shutil.copy(media("ext_sub.mp4"), other)
    core.send(LoadFiles((other,)))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert slow.cancelled == ["c1"]
    settle(core)
    assert core.service._preload is None  # a one-item queue has no next


@needs_ffmpeg
def test_stop_then_play_of_the_current_item_cancels_a_kept_preload(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowProbe("c1")
    monkeypatch.setattr(service_module, "probe", slow)
    core.connect()
    core.play(*clips(tmp_path, 3))
    wait(lambda: "c1" in slow.started)
    core.send(Stop())
    wait(lambda: core.snap.state is PlayerState.IDLE)
    core.send(Play())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert slow.cancelled == ["c1"]  # c0 replays; the preload of c1 is dropped and re-made
    wait(lambda: slow.started.count("c1") == 2)


@needs_ffmpeg
def test_a_device_switch_during_a_preload_leaves_no_process(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core.connect()
    core.play(*clips(tmp_path, 3))
    core.send(SelectDevice(None))
    wait(lambda: core.snap.devices.selected is None)
    settle(core, 1.0)
    assert leftover("ffprobe") == []
    assert leftover("ffmpeg") == []


@needs_ffmpeg
def test_a_preload_exception_other_than_cancel_never_reaches_the_user(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = service_module.probe

    async def probe(path: Path, **kw: Any) -> Any:
        if path.stem == "c1":
            raise RuntimeError("secret /home/x/path")
        return await real(path, **kw)

    monkeypatch.setattr(service_module, "probe", probe)
    core.connect()
    core.play(*clips(tmp_path, 2))
    settle(core)
    assert core.errors() == []  # the failed preload is silent while c0 plays
    assert core.snap.state is PlayerState.PLAYING


def silent_seek(core: PCore) -> None:
    async def mute(_position: float) -> None:
        return None

    core.adapter.seek = mute  # type: ignore[method-assign]


@needs_ffmpeg
def test_a_forward_seek_is_confirmed_by_a_report_near_the_target(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 1.0)
        silent_seek(core)
        core.send(Seek(7.0))
        wait(lambda: core.service._seek_target is not None)
        position_at(core, 1.5)  # old position: not confirmation
        assert core.service._seek_target is not None
        position_at(core, 7.4)  # within the slack of the target
        wait(lambda: core.service._seek_target is None)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_report_far_past_the_target_is_not_confirmation(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 1.0)
        silent_seek(core)
        core.send(Seek(3.0))
        wait(lambda: core.service._seek_target is not None)
        position_at(core, 9.0)  # 6 s past the target, 0 s since the seek
        assert core.service._seek_target == (core.snap.queue.current_item_id, 3.0)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_next_with_a_pending_seek_leaves_no_old_target(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), media("container_mp4_faststart.mp4"))
        position_at(core, 1.0)
        silent_seek(core)
        core.send(Seek(6.0))
        wait(lambda: core.service._seek_target is not None)
        writes = memory_writes(core)
        core.send(Next())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        settle(core, 0.4)
        assert core.service._seek_target is None
        second = core.snap.queue.entries[1].item_id
        assert core.snap.queue.current_item_id == second
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.done()
        assert 6.0 not in writes, writes  # the old item's target is never written again
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_pause_with_a_pending_seek_writes_the_target_once_and_keeps_it(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 1.0)
        silent_seek(core)
        core.send(Seek(6.0))
        wait(lambda: core.service._seek_target is not None)
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        core.done()
        assert stopped_at(tmp_path) == pytest.approx(6.0)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_play_item_of_the_same_item_after_a_seek_starts_at_zero_and_drops_the_target(
    tmp_path: Path,
) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 1.0)
        silent_seek(core)
        core.send(Seek(6.0))
        wait(lambda: core.service._seek_target is not None)
        core.send(PlayItem(core.snap.queue.current_item_id))
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.service._seek_target is None
        assert core.adapter.loads[-1].start_position == 0.0
        settle(core, 0.3)
        assert stopped_at(tmp_path) == pytest.approx(0.0, abs=1.0)  # not the old target 6
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_device_switch_with_a_pending_seek_writes_the_target(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 1.0)
        silent_seek(core)
        core.send(Seek(6.0))
        wait(lambda: core.service._seek_target is not None)
        core.send(SelectDevice(None))
        wait(lambda: core.snap.devices.selected is None)
        core.done()
        assert stopped_at(tmp_path) == pytest.approx(6.0)
        assert core.service._seek_target is None or core.service._seek_target[1] == 6.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_silent_device_second_and_third_ticks_keep_the_target(tmp_path: Path) -> None:
    core = run(tmp_path, save_interval=0.05)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 2.0)
        silent_seek(core)
        writes = memory_writes(core)
        core.send(Seek(8.0))
        wait(lambda: 8.0 in writes)
        settle(core, 0.5)  # ~10 periodic ticks
        # ticks before the Seek reached the loop may save the old position (load race): only
        # the ticks from the first save of the target on must keep it
        assert set(writes[writes.index(8.0) :]) == {8.0}, writes
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_finish_learned_after_a_reconnect_advances_once(core: PCore, tmp_path: Path) -> None:
    core.connect()
    core.play(*clips(tmp_path, 3))
    core.on_loop(core.adapter.simulate_socket_loss)
    wait(lambda: core.snap.state is not PlayerState.PLAYING)
    core.on_loop(core.adapter.simulate_reconnect)
    core.on_loop(core.adapter.simulate_end_of_media)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    settle(core, 0.5)
    assert titles(core) == ["c0", "c1"] and not core.errors()


# ---- from test_pending_press_m618.py -----------------------------------------------
# M6.18.3: Pause/Play pressed in LOADING is remembered (last press wins) and applied when the
# load lands; a new item, Stop or a device change drops it.


def held_load(core: PCore, name: str = "ext_sub.mp4") -> object:
    """Open ``name`` with its LOAD held after ``_prepare`` (state LOADING); returns the hold."""
    hold, held = hold_loads(core)
    hold.set()
    core.send(LoadFiles((media(name),)))
    assert held.wait(10)
    wait(lambda: core.snap.state is PlayerState.LOADING)
    return hold


def release(core: PCore, hold: object) -> None:
    hold.clear()  # type: ignore[attr-defined]
    wait(lambda: core.service._loading() is False)
    core.done()


@needs_ffmpeg
def test_pause_after_the_load_was_sent_pauses_when_it_lands(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Pause())
        core.done()
        assert core.calls("pause") == []  # nothing to pause yet
        release(core, hold)
        assert core.adapter.loads[-1].autoplay is True  # the LOAD was out before the press
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        assert len(core.calls("pause")) == 1
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_last_press_wins(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Pause(), Play(), Pause(), Play())
        core.done()
        release(core, hold)
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        core.done()
        assert core.calls("pause") == []
        hold = held_load(core)
        core.send(Play(), Pause())
        core.done()
        release(core, hold)
        wait(lambda: core.snap.state is PlayerState.PAUSED)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_play_in_loading_of_a_paused_position_reload_plays_when_it_lands(tmp_path: Path) -> None:
    core = playing(tmp_path)
    try:
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        hold, held = hold_loads(core)
        hold.set()
        core.send(UpdateSettings(subtitle_style=TOP))  # a paused reload
        assert held.wait(10)
        wait(lambda: core.snap.state is PlayerState.LOADING)
        core.send(Play())
        core.done()
        release(core, hold)
        assert core.adapter.loads[-1].autoplay is False  # sent before the press
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        assert len(core.calls("play")) >= 1
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_new_item_drops_the_press_but_a_later_press_applies_to_it(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Pause())  # for the held item
        core.done()
        loads = len(core.adapter.loads)
        core.send(LoadFiles((media("ext_sub.mp4"),)))  # a new item: the press is dropped
        wait(lambda: len(core.adapter.loads) > loads or core.service._pending_play is None)
        core.done()
        assert core.service._pending_play is None
        core.send(Pause())  # still LOADING (the old LOAD): this press is for the new item
        core.done()
        release(core, hold)
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        assert core.adapter.loads[-1].autoplay is False  # the LOAD itself carried the press
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_stop_drops_the_press(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Pause())
        core.done()
        assert core.service._pending_play is False
        core.send(Stop())
        core.done()
        assert core.service._pending_play is None
        hold.clear()  # type: ignore[attr-defined]
        loads = len(core.adapter.loads)
        core.send(Play())
        wait(lambda: len(core.adapter.loads) > loads and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].autoplay is True
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_device_change_drops_the_press(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Play())
        core.done()
        assert core.service._pending_play is True
        hold.clear()  # type: ignore[attr-defined]
        core.send(SelectDevice(None))
        wait(lambda: core.snap.devices.selected is None)
        core.done()
        assert core.service._pending_play is None
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_takeover_drops_the_press(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Pause())
        core.done()
        assert core.service._pending_play is False
        core.on_loop(core.adapter.simulate_takeover)
        core.done()
        assert core.service._pending_play is None
        hold.clear()  # type: ignore[attr-defined]
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_press_survives_a_same_device_reconnect_in_loading(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Pause())
        core.done()
        core.on_loop(core.adapter.simulate_socket_loss)
        core.on_loop(core.adapter.simulate_reconnect)
        core.done()
        assert core.service._pending_play is False
        release(core, hold)
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        assert core.service._pending_play is None
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_play_then_load_failure_does_not_start_the_queue_or_leave_a_press(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Play())
        core.done()
        core.on_loop(core.adapter.simulate_load_failed)
        hold.clear()  # type: ignore[attr-defined]
        wait(lambda: core.service._loading() is False)
        core.done()
        loads = len(core.adapter.loads)
        core.done()
        assert len(core.adapter.loads) == loads  # no extra LOAD started by a stale press
        assert core.snap.state is not PlayerState.PLAYING or core.service._pending_play is None
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_press_in_loading_of_a_burned_in_transcode_load(tmp_path: Path) -> None:
    core = playing(tmp_path, "sub_pgs.mkv", None)
    try:
        hold, held = hold_loads(core)
        hold.set()
        core.send(SelectSubtitle("s:2"))  # burn-in: a transcode LOAD
        assert held.wait(10)
        wait(lambda: core.snap.state is PlayerState.LOADING)
        core.send(Pause(), Play(), Pause())
        core.done()
        release(core, hold)
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        assert core.service._pending_play is None
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_press_after_the_owed_press_was_queued_last_wins(tmp_path: Path) -> None:
    core = playing(tmp_path, track=None)
    try:
        hold = held_load(core)
        core.send(Pause())
        core.done()
        hold.clear()  # type: ignore[attr-defined]
        core.send(Play())  # may land before or after the owed Pause: Play is the last press
        wait(lambda: core.service._loading() is False)
        core.done()
        wait(lambda: core.snap.state is PlayerState.PLAYING)
    finally:
        core.service.shutdown()


# ---- from test_service_m610.py -----------------------------------------------------
# M6.10 (spec N9): the "Continue" candidate in the playlists snapshot section. Per playlist the
# remembered item and its raw stopped position; the entry has the rule-applied resume position.
# Kept across quit and relaunch (persisted store); no directories in the snapshot.


def test_candidate_fields_round_trip_and_old_json_reads_none() -> None:
    pl = PlaylistInfo("p", "Queue", remembered_item_id="i", stopped_at=261.5)
    snap = Snapshot(playlists=PlaylistsState((pl,), "p"))
    assert event_from_json(snap.to_json()) == snap
    data = snap.to_dict()
    data["playlists"] = {"playlists": [{"playlist_id": "p", "name": "Queue"}]}  # before M6.10
    old = decode_event(data)
    assert isinstance(old, Snapshot)
    (row,) = old.playlists.playlists
    assert (row.remembered_item_id, row.stopped_at) == (None, None)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("stopped_at", -1.0),
        ("stopped_at", float("nan")),
        ("stopped_at", float("inf")),
        ("remembered_item_id", ""),
    ],
)
def test_candidate_fields_refuse_bad_values(field: str, bad: object) -> None:
    with pytest.raises(InvalidDataError, match=field):
        PlaylistInfo("p", "Queue", **{field: bad})  # type: ignore[arg-type]


def test_hostile_json_is_refused() -> None:
    data = Snapshot().to_dict()
    pl = {"playlist_id": "p", "name": "Q", "stopped_at": True, "remembered_item_id": "i"}
    data["playlists"] = {"playlists": [pl]}
    with pytest.raises(InvalidDataError):
        decode_event(data)


@needs_ffmpeg
def test_candidate_after_stop_and_after_quit_and_relaunch(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT_M610)
    try:
        assert all(p.remembered_item_id is None for p in core.snap.playlists.playlists)
        core.connect()
        core.play(media("audio_two_lang.mkv"), media("ext_sub.mp4"))
        core.send(Next())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        position_at(core, 6.0)
        core.send(Stop())
        wait(lambda: (info(core, "Queue").stopped_at or 0.0) == pytest.approx(6.0, abs=0.1))
        assert info(core, "Queue").remembered_item_id == core.item_id("ext_sub")
        assert entry(core, "ext_sub").resume_position == pytest.approx(6.0, abs=0.1)
        core = restart(tmp_path, core, resume_rule=SHORT_M610)
        wait(lambda: bool(core.snap.queue.entries))
        queue = info(core, "Queue")
        assert queue.remembered_item_id == core.item_id("ext_sub")  # ids are new per run
        assert queue.stopped_at == pytest.approx(6.0, abs=0.1)
        row = entry(core, "ext_sub")
        assert row.resume_position == pytest.approx(6.0, abs=0.1)
        assert row.duration == pytest.approx(10.0, abs=0.1)
        assert core.snap.state is not PlayerState.PLAYING and not core.adapter.loads
        text = core.snap.to_json()
        assert str(media("ext_sub.mp4").parent) not in text and str(tmp_path) not in text
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_watched_position_keeps_stopped_at_but_no_resume(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT_M610)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 9.8)  # watched zone: Play would restart
        core.send(Stop())
        wait(lambda: (info(core, "Queue").stopped_at or 0.0) == pytest.approx(9.8, abs=0.1))
        core = restart(tmp_path, core, resume_rule=SHORT_M610)
        wait(lambda: bool(core.snap.queue.entries))
        assert info(core, "Queue").remembered_item_id == core.item_id("ext_sub")
        assert info(core, "Queue").stopped_at == pytest.approx(9.8, abs=0.1)
        assert entry(core, "ext_sub").resume_position is None
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_each_playlist_keeps_its_own_candidate_across_a_relaunch(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT_M610)
    try:
        core.send(CreatePlaylist("Other"))
        core.done()
        other = info(core, "Other").playlist_id
        core.send(AddItems((media("audio_two_lang.mkv"),), playlist_id=other))
        core.done()
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 5.0)
        assert info(core, "Queue").stopped_at == 0.0  # item start writes 0; playing is quiet
        (second,) = [e.item_id for e in info(core, "Other").entries]
        loads = len(core.adapter.loads)
        core.send(PlayItem(second))  # switch: the playlist left keeps its item and position
        wait(lambda: len(core.adapter.loads) > loads and core.snap.state is PlayerState.PLAYING)
        assert core.snap.playlists.active_id == other
        position_at(core, 3.0)
        core.send(Stop())
        wait(lambda: (info(core, "Other").stopped_at or 0.0) == pytest.approx(3.0, abs=0.1))
        core = restart(tmp_path, core, resume_rule=SHORT_M610)
        wait(lambda: bool(core.snap.queue.entries))
        queue, again = info(core, "Queue"), info(core, "Other")
        titles = {e.item_id: e.title for p in (queue, again) for e in p.entries}
        assert titles[queue.remembered_item_id or ""] == "ext_sub"  # ids are new per run
        assert titles[again.remembered_item_id or ""] == "audio_two_lang"
        assert queue.stopped_at == pytest.approx(5.0, abs=0.1)
        assert again.stopped_at == pytest.approx(3.0, abs=0.1)
        (q_row,) = [e for e in queue.entries if e.item_id == queue.remembered_item_id]
        assert q_row.resume_position == pytest.approx(5.0, abs=0.1)
        with sqlite3.connect(db(tmp_path)) as conn:  # the store agrees with the snapshot
            rows = conn.execute("SELECT name, stopped_at_s FROM playlist ORDER BY id").fetchall()
        assert {n: pytest.approx(s, abs=0.1) for n, s in rows} == {"Queue": 5.0, "Other": 3.0}
    finally:
        core.service.shutdown()


def _ids(core: PCore, name: str) -> set[str]:
    return {e.item_id for e in info(core, name).entries}


def _consistent(core: PCore) -> None:
    for p in core.snap.playlists.playlists:
        if p.remembered_item_id is None:
            assert p.stopped_at is None
        else:
            assert p.remembered_item_id in {e.item_id for e in p.entries}
            assert p.stopped_at is not None and p.stopped_at >= 0.0


@needs_ffmpeg
def test_candidate_never_dangles_after_remove_load_clear_delete(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT_M610)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"), media("ext_sub.mp4"))
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        core.send(Stop())
        core.done()
        remembered = info(core, "Queue").remembered_item_id
        assert remembered is not None
        _consistent(core)
        core.send(RemoveItems((remembered,)))
        core.done()
        _consistent(core)
        assert info(core, "Queue").remembered_item_id != remembered
        core.send(LoadFiles((media("ext_sub.mp4"),), 0))
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        core.send(Stop())
        core.done()
        _consistent(core)
        core.send(CreatePlaylist("Other"))
        core.done()
        core.send(DeletePlaylist(info(core, "Other").playlist_id))
        core.done()
        _consistent(core)
        core.send(RemoveItems(tuple(_ids(core, "Queue"))))
        core.done()
        _consistent(core)
        assert info(core, "Queue").remembered_item_id is None
        assert info(core, "Queue").stopped_at is None
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_hostile_store_row_drops_the_candidate_without_a_crash(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT_M610)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        core.send(Stop())
        core.done()
    finally:
        core.service.shutdown()
    for bad in (-5.0, float("inf"), float("nan"), "abc"):
        with sqlite3.connect(db(tmp_path)) as conn:
            conn.execute("UPDATE playlist SET stopped_at_s = ?", (bad,))
        again = run(tmp_path, resume_rule=SHORT_M610)
        try:
            wait(lambda c=again: bool(c.snap.queue.entries))
            _consistent(again)
        finally:
            again.service.shutdown()
    with sqlite3.connect(db(tmp_path)) as conn:
        conn.execute("UPDATE playlist SET current_position = 99999")
    again = run(tmp_path, resume_rule=SHORT_M610)
    try:
        wait(lambda: bool(again.snap.queue.entries))
        _consistent(again)
    finally:
        again.service.shutdown()


# ---- from test_service_m67.py ------------------------------------------------------
# M6.7.2: ``PlayItem(item_id, resume=True)``, what the Continue card sends. Through the core on
# ``FakeCastAdapter``: quit mid-episode, relaunch, Continue resumes at the stored position (also in
# a playlist that is not the active one); with ``resume_on_play`` off it starts at 0 and the stored
# position stays; a plain ``PlayItem`` still starts at 0.


def test_play_item_resume_round_trip_and_old_json_reads_false() -> None:
    assert command_from_json(PlayItem("i", resume=True).to_json()) == PlayItem("i", resume=True)
    assert command_from_json('{"v": 1, "type": "play_item", "item_id": "i"}') == PlayItem("i")


def _stopped_mid_episode(tmp_path: Path, **options: object) -> PCore:
    """Two items, the second stopped at 6 s, then quit and relaunch."""
    core = run(tmp_path, resume_rule=SHORT_M67, **options)
    core.connect()
    core.play(media("audio_two_lang.mkv"), media("ext_sub.mp4"))
    core.send(Next())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    position_at(core, 6.0)
    core.send(Stop())
    wait(lambda: (info(core, "Queue").stopped_at or 0.0) == pytest.approx(6.0, abs=0.1))
    core = restart(tmp_path, core, resume_rule=SHORT_M67, **options)
    wait(lambda: bool(core.snap.queue.entries))
    core.connect()
    return core


def _play(core: PCore, command: PlayItem) -> float:
    loads = len(core.adapter.loads)
    core.send(command)
    wait(lambda: len(core.adapter.loads) > loads and core.snap.state is PlayerState.PLAYING)
    return core.adapter.loads[-1].start_position


@needs_ffmpeg
def test_continue_resumes_after_quit_and_relaunch(tmp_path: Path) -> None:
    core = _stopped_mid_episode(tmp_path)
    try:
        candidate = info(core, "Queue").remembered_item_id
        assert candidate == core.item_id("ext_sub")  # the id of this run
        assert _play(core, PlayItem(candidate, resume=True)) == pytest.approx(6.0, abs=0.1)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_plain_play_item_still_starts_at_zero(tmp_path: Path) -> None:
    core = _stopped_mid_episode(tmp_path)
    try:
        assert _play(core, PlayItem(core.item_id("ext_sub"))) == 0.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_resume_flag_on_another_item_starts_at_zero(tmp_path: Path) -> None:
    core = _stopped_mid_episode(tmp_path)
    try:
        assert _play(core, PlayItem(core.item_id("audio_two_lang"), resume=True)) == 0.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_resume_off_starts_at_zero_and_keeps_the_stored_position(tmp_path: Path) -> None:
    core = _stopped_mid_episode(tmp_path, resume_on_play=False)
    try:
        candidate = core.item_id("ext_sub")
        assert _play(core, PlayItem(candidate, resume=True)) == 0.0
        core.done()
        assert stopped_at(tmp_path) == pytest.approx(6.0, abs=0.1)
        assert info(core, "Queue").remembered_item_id == candidate
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_continue_in_a_playlist_that_is_not_active(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT_M67)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 5.0)
        core.send(Stop())
        wait(lambda: (info(core, "Queue").stopped_at or 0.0) == pytest.approx(5.0, abs=0.1))
        core.send(CreatePlaylist("Other"))
        core.done()
        other = info(core, "Other").playlist_id
        core.send(AddItems((media("audio_two_lang.mkv"),), playlist_id=other))
        core.done()
        (second,) = [e.item_id for e in info(core, "Other").entries]
        _play(core, PlayItem(second))  # Other becomes active
        core.send(Stop())
        core.done()
        core = restart(tmp_path, core, resume_rule=SHORT_M67)
        wait(lambda: bool(core.snap.queue.entries))
        core.connect()
        queue = info(core, "Queue")
        assert core.snap.playlists.active_id != queue.playlist_id
        assert queue.remembered_item_id is not None
        start = _play(core, PlayItem(queue.remembered_item_id, resume=True))
        assert start == pytest.approx(5.0, abs=0.1)
        assert core.snap.playlists.active_id == queue.playlist_id
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_tester_resume_of_unknown_item_loads_nothing(tmp_path: Path) -> None:
    core = _stopped_mid_episode(tmp_path)
    try:
        candidate = core.item_id("ext_sub")
        loads = len(core.adapter.loads)
        core.send(PlayItem("00000000-no-such-item", resume=True))
        core.done()
        assert len(core.adapter.loads) == loads  # unknown id loads nothing
        assert info(core, "Queue").remembered_item_id == candidate
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_tester_resume_again_while_playing_reloads(tmp_path: Path) -> None:
    core = _stopped_mid_episode(tmp_path)
    try:
        candidate = core.item_id("ext_sub")
        assert _play(core, PlayItem(candidate, resume=True)) == pytest.approx(6.0, abs=0.1)
        assert _play(core, PlayItem(candidate, resume=True)) >= 0.0  # reload, no crash, no hang
    finally:
        core.service.shutdown()
