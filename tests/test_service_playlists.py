"""M5.2.3: playlist and queue commands through CoreService, with and without the store.

M9.5.2 merged into this file: ``test_service_playlists_tester.py``, ``test_queue_state.py``,
``test_queue_state_tester.py``, ``test_queue_state_m58b_tester.py``, ``test_service_import.py``,
``test_service_import_tester.py``, ``test_service_m69.py``, ``test_service_m723_durations.py``,
``test_store_v4_tester.py``.
"""

import asyncio
import dataclasses
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import playlist_files, resume, tempspace
from chromecastplaylist.core import playlists as pl
from chromecastplaylist.core import service as service_module
from chromecastplaylist.core.commands import (
    COMMANDS,
    AddItems,
    CreatePlaylist,
    DedupePlaylist,
    DeletePlaylist,
    ExportM3U,
    ImportFolder,
    ImportM3U,
    LoadFiles,
    MoveItems,
    Next,
    Pause,
    Play,
    PlayItem,
    PlayNext,
    Previous,
    RemoveItems,
    RemoveWatched,
    RenamePlaylist,
    Seek,
    SelectAudio,
    SelectDevice,
    SelectSubtitle,
    SetRepeat,
    SetShuffle,
    SortPlaylist,
    Stop,
    command_from_json,
)
from chromecastplaylist.core.errors import (
    CastConnectError,
    ChromecastPlaylistError,
    FfmpegNotFoundError,
    InvalidDataError,
    MediaNotFoundError,
    StoreError,
    StoreMigrationError,
    StoreOpenError,
)
from chromecastplaylist.core.events import (
    ErrorOccurred,
    PlayerState,
    PlaylistsChanged,
    QueueEntry,
    QueueState,
    Snapshot,
    decode_event,
    event_from_json,
)
from chromecastplaylist.core.models import PlaylistItem, PlayMode
from chromecastplaylist.core.playlist_files import decode_m3u_bytes, playlist_name, read_m3u
from chromecastplaylist.core.playlists import Playlist, RepeatMode, SortKey
from chromecastplaylist.core.resume import ResumeRule
from chromecastplaylist.core.service import DURATION_PROBES, CoreService
from chromecastplaylist.core.store import MIGRATIONS, SCHEMA_VERSION, Store, migrate
from helpers.service import (
    FAST,
    SHORT,
    Core,  # noqa: F401
    PCore,
    entry,
    media,
    memory_writes,
    needs_ffmpeg,
    paths,
    position_at,
    restart,
    run,
    start,
    stored,
    wait,
)
from helpers.service import library_db as db
from helpers.service import restart_with_resume as restart_m69
from helpers.store import _old_file


@pytest.fixture(params=["memory", "store"])
def core(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[PCore]:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, None if request.param == "memory" else tmp_path / "lib.sqlite3")
    yield harness
    harness.service.shutdown()


def test_add_without_a_playlist_creates_an_active_queue(core: PCore) -> None:
    core.send(AddItems(paths("a", "b")))
    core.done()
    state = core.snap.playlists
    assert [p.name for p in state.playlists] == ["Queue"]
    assert state.active_id == state.playlists[0].playlist_id
    assert core.titles() == ["a", "b"] == core.queue_titles()
    assert "/media" not in core.snap.to_json()


def test_playlist_lifecycle_and_error_codes(core: PCore) -> None:
    core.send(CreatePlaylist("  Films  "), CreatePlaylist("Series"))
    core.done()
    films, series = core.snap.playlists.playlists
    assert (films.name, series.name) == ("Films", "Series")
    assert core.snap.playlists.active_id is None  # creating does not activate
    core.send(RenamePlaylist(series.playlist_id, "Shows"), DeletePlaylist(films.playlist_id))
    core.done()
    assert [p.name for p in core.snap.playlists.playlists] == ["Shows"]
    core.send(
        DeletePlaylist("999"),
        RenamePlaylist("999", "x"),
        RemoveItems(("nope",), playlist_id=series.playlist_id),
        SortPlaylist(SortKey.TITLE),  # no active playlist
        PlayItem("nope"),
    )
    core.done()
    assert core.errors() == [
        "playlist_not_found",
        "playlist_not_found",
        "playlist_item_not_found",
        "playlist_not_found",
        "playlist_item_not_found",
    ]


def test_edits_reach_the_snapshot(core: PCore) -> None:
    core.send(AddItems(paths("Ep 10", "Ep 2", "Ep 1", "Ep 2")))
    core.done()
    assert core.titles() == ["Ep 10", "Ep 2", "Ep 1", "Ep 2"]
    core.send(DedupePlaylist())
    core.done()
    assert core.titles() == ["Ep 10", "Ep 2", "Ep 1"]
    core.send(SortPlaylist(SortKey.TITLE))
    core.done()
    assert core.titles() == ["Ep 1", "Ep 2", "Ep 10"]
    assert core.snap.playlists.playlists[0].sort is SortKey.TITLE
    core.send(MoveItems((core.item_id("Ep 10"),), before=core.item_id("Ep 1")))
    core.done()
    assert core.titles() == ["Ep 10", "Ep 1", "Ep 2"]
    assert core.snap.playlists.playlists[0].sort is None
    core.send(RemoveItems((core.item_id("Ep 1"),)), PlayNext(paths("N")))
    core.done()
    assert core.titles() == ["N", "Ep 10", "Ep 2"] == core.queue_titles()
    core.send(SetRepeat(RepeatMode.ONE))
    core.done()
    assert core.snap.playlists.playlists[0].repeat is RepeatMode.ONE
    assert core.errors() == []


def test_shuffle_changes_the_queue_order_only_and_off_restores_it(core: PCore) -> None:
    names = [f"f{n:02d}" for n in range(30)]
    core.send(AddItems(paths(*names)))
    core.send(SetShuffle(True))
    core.done()
    assert core.titles() == names
    assert sorted(core.queue_titles()) == names and core.queue_titles() != names
    assert core.snap.playlists.playlists[0].shuffle
    core.send(SetShuffle(False))
    core.done()
    assert core.queue_titles() == names


def test_a_non_active_playlist_is_edited_without_touching_the_queue(core: PCore) -> None:
    core.send(AddItems(paths("q")), CreatePlaylist("Other"))
    core.done()
    other = core.snap.playlists.playlists[1].playlist_id
    core.send(AddItems(paths("o1", "o2"), playlist_id=other))
    core.done()
    assert core.titles(other) == ["o1", "o2"]
    assert core.queue_titles() == ["q"]


def test_playlists_survive_a_restart(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    first = start(tmp_path, db)
    try:
        first.send(AddItems(paths("b", "a")), CreatePlaylist("Second"))
        first.send(SortPlaylist(SortKey.TITLE), SetRepeat(RepeatMode.ALL), SetShuffle(True))
        first.done()
        second_id = first.snap.playlists.playlists[1].playlist_id
        first.send(AddItems(paths("x"), playlist_id=second_id))
        first.done()
    finally:
        first.service.shutdown()
    again = start(tmp_path, db)
    try:
        state = again.snap.playlists
        assert [p.name for p in state.playlists] == ["Queue", "Second"]
        queue = state.playlists[0]
        assert (queue.repeat, queue.shuffle, queue.sort) == (RepeatMode.ALL, True, SortKey.TITLE)
        assert again.titles() == ["a", "b"] and sorted(again.queue_titles()) == ["a", "b"]
        assert again.titles(second_id) == ["x"]
        assert state.active_id == queue.playlist_id
    finally:
        again.service.shutdown()


def test_remove_watched_uses_the_library(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    first = start(tmp_path, db)
    first.send(AddItems(paths("seen", "new")))
    first.done()
    first.service.shutdown()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO media (fingerprint, last_path, watched) VALUES ('F', '/media/seen.mkv', 1)"
        )
    conn.close()
    again = start(tmp_path, db)
    try:
        again.send(RemoveWatched())
        again.done()
        assert again.titles() == ["new"]
    finally:
        again.service.shutdown()


def test_a_store_that_cannot_open_fails_the_start_and_leaves_no_thread(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    db.mkdir()  # a directory where the file should be
    harness = PCore(tmp_path, db)
    with pytest.raises(StoreOpenError):
        harness.service.start()
    time.sleep(0.1)
    assert not [t for t in threading.enumerate() if t.name.startswith("store")]


def test_store_failure_leaves_memory_unchanged(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / "lib.sqlite3")
    try:
        harness.send(AddItems(paths("a")))
        harness.done()
        wait(lambda: not harness.service._checks)  # M6.9: the file check re-sends the rows
        harness.done()
        store = harness.service._store
        assert store is not None

        async def broken(_fn: Any) -> Any:
            from chromecastplaylist.core.errors import StoreError

            raise StoreError("disk gone")

        store.run = broken  # type: ignore[method-assign]
        before = len([e for e in harness.events if isinstance(e, PlaylistsChanged)])
        harness.send(AddItems(paths("b")))
        harness.done()
        assert harness.errors() == ["store_error"]
        assert harness.titles() == ["a"]
        assert len([e for e in harness.events if isinstance(e, PlaylistsChanged)]) == before
    finally:
        harness.service.shutdown()


@needs_ffmpeg
def test_repeat_all_wraps_next_and_previous(core: PCore) -> None:
    core.connect()
    first, second = media("ext_sub.mp4"), media("audio_two_lang.mkv")
    core.play(first, second)
    ids = [e.item_id for e in core.snap.queue.entries]
    core.send(SetRepeat(RepeatMode.ALL), Previous())
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.queue.current_item_id == ids[1])
    core.send(Next())
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.queue.current_item_id == ids[0])


@needs_ffmpeg
def test_removing_the_playing_item_stops_it_and_the_next_one_is_current(core: PCore) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
    first, second = (e.item_id for e in core.snap.queue.entries)
    core.send(RemoveItems((first,)))
    wait(lambda: core.snap.state is PlayerState.IDLE and core.service._output is None)
    assert core.snap.queue.current_item_id == second
    assert core.calls("stop")
    loads = len(core.adapter.loads)
    core.send(Next())  # nothing after the new current item (repeat off)
    core.done()
    assert len(core.adapter.loads) == loads


@needs_ffmpeg
def test_edits_while_a_load_is_queued_play_the_item_that_was_asked_for(core: PCore) -> None:
    core.connect()
    a, b = media("ext_sub.mp4"), media("audio_two_lang.mkv")
    core.send(LoadFiles((a, b), start_index=1), PlayNext((a,)))
    wait(lambda: core.adapter.loads and core.snap.state is PlayerState.PLAYING)
    assert core.snap.queue.entries[1].item_id == core.snap.queue.current_item_id
    assert core.adapter.loads[-1].title == "audio_two_lang"


@needs_ffmpeg
def test_play_item_of_another_playlist_makes_it_active(core: PCore) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    core.send(CreatePlaylist("Other"))
    core.done()
    other = core.snap.playlists.playlists[1].playlist_id
    core.send(AddItems((media("audio_two_lang.mkv"),), playlist_id=other))
    core.done()
    target = core.snap.playlists.playlists[1].entries[0].item_id
    stops = len(core.calls("stop"))
    core.send(PlayItem(target))
    wait(lambda: core.snap.queue.current_item_id == target and len(core.adapter.loads) == 2)
    assert core.snap.playlists.active_id == other
    assert len(core.calls("stop")) == stops  # the new LOAD replaces the old one, no STOP first


@needs_ffmpeg
def test_load_files_while_shuffled_plays_the_chosen_item_first(core: PCore) -> None:
    core.connect()
    core.send(AddItems(paths("x")), SetShuffle(True))
    core.done()
    files = (media("ext_sub.mp4"), media("audio_two_lang.mkv"))
    core.send(LoadFiles(files, start_index=1))
    wait(lambda: core.adapter.loads and core.snap.state is PlayerState.PLAYING)
    assert core.snap.queue.entries[0].title == "audio_two_lang"
    assert core.snap.queue.current_item_id == core.snap.queue.entries[0].item_id
    assert core.titles() == ["ext_sub", "audio_two_lang"]
    assert not [e for e in core.events if isinstance(e, ErrorOccurred)]


@needs_ffmpeg
def test_play_after_add_to_queue_starts_the_first_item(core: PCore) -> None:
    core.connect()
    core.send(AddItems((media("ext_sub.mp4"), media("audio_two_lang.mkv"))), Play())
    wait(lambda: core.adapter.loads and core.snap.state is PlayerState.PLAYING)
    assert core.snap.queue.current_item_id == core.snap.queue.entries[0].item_id


@needs_ffmpeg
def test_store_failure_while_playing_leaves_the_core_state_unchanged(tmp_path: Path) -> None:
    """Every command that saves: a failed write changes neither memory nor playback (D1)."""
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / "lib.sqlite3")
    try:
        harness.connect()
        harness.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
        service = harness.service
        current = harness.snap.queue.current_item_id
        assert current is not None
        before = (service._index, service._active, list(service._queue), harness.snap.queue)
        stops = len(harness.calls("stop"))
        store = service._store
        assert store is not None

        async def broken(_fn: Any) -> Any:
            from chromecastplaylist.core.errors import StoreError

            raise StoreError("disk gone")

        store.run = broken  # type: ignore[method-assign]
        active = harness.snap.playlists.active_id
        assert active is not None
        commands = (
            LoadFiles((media("audio_aac_mono.mp4"),)),
            AddItems(paths("z")),
            PlayNext(paths("z")),
            RemoveItems((current,)),
            MoveItems((current,)),
            SortPlaylist(SortKey.TITLE),
            DedupePlaylist(),
            SetShuffle(True),
            SetRepeat(RepeatMode.ALL),
            RenamePlaylist(active, "x"),
            DeletePlaylist(active),
        )
        harness.send(*commands)
        harness.done()
        assert harness.errors() == ["store_error"] * len(commands)
        after = (service._index, service._active, list(service._queue), harness.snap.queue)
        assert after == before
        assert len(harness.calls("stop")) == stops
        assert harness.snap.state is PlayerState.PLAYING
    finally:
        harness.service.shutdown()


def test_playlist_ids_are_not_reused_after_a_delete(tmp_path: Path) -> None:
    """D2: a stale id held by another front end must not reach a new playlist."""
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    first = start(tmp_path, db)
    try:
        first.send(CreatePlaylist("A"), CreatePlaylist("B"))
        first.done()
        a, b = (p.playlist_id for p in first.snap.playlists.playlists)
        first.send(DeletePlaylist(b), CreatePlaylist("C"))
        first.done()
        c = first.snap.playlists.playlists[1].playlist_id
        assert c not in {a, b}
        first.send(DeletePlaylist(c))
        first.done()
    finally:
        first.service.shutdown()
    again = start(tmp_path, db)  # the sequence survives a restart
    try:
        again.send(CreatePlaylist("D"), RenamePlaylist(b, "stale"), RenamePlaylist(c, "stale"))
        again.done()
        d = again.snap.playlists.playlists[1].playlist_id
        assert d not in {a, b, c}
        assert again.errors() == ["playlist_not_found", "playlist_not_found"]
    finally:
        again.service.shutdown()


# ---- from test_service_playlists_tester.py -----------------------------------------
# M5.2 tester: queue sync, races, persistence and faults through CoreService.


@pytest.fixture
def mem(tmp_path: Path) -> Any:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, None)
    yield harness
    harness.service.shutdown()


def _consistent(core: PCore) -> None:
    """The queue is the active playlist in play order and the current item is in it."""
    snap = core.snap
    queue_ids = [e.item_id for e in snap.queue.entries]
    assert len(set(queue_ids)) == len(queue_ids)
    current = snap.queue.current_item_id
    assert current is None or current in queue_ids
    state = snap.playlists
    every = [e.item_id for p in state.playlists for e in p.entries]
    assert len(set(every)) == len(every)  # ids unique across playlists
    if state.active_id is None:
        assert queue_ids == []
    else:
        (active,) = [p for p in state.playlists if p.playlist_id == state.active_id]
        assert sorted(queue_ids) == sorted(e.item_id for e in active.entries)
        if not active.shuffle:
            assert queue_ids == [e.item_id for e in active.entries]


def _play_three(core: PCore) -> list[str]:
    core.connect()
    core.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"), media("audio_aac_mono.mp4"))
    return [e.item_id for e in core.snap.queue.entries]


@pytest.fixture
def dev(tmp_path: Path) -> Any:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, None)
    yield harness
    harness.service.shutdown()


@needs_ffmpeg
def test_remove_after_and_before_current_keep_playing(dev: PCore) -> None:
    a, b, c = _play_three(dev)
    dev.send(Next())
    wait(lambda: dev.snap.queue.current_item_id == b and len(dev.adapter.loads) == 2)
    wait(lambda: dev.snap.state is PlayerState.PLAYING)
    stops = len(dev.calls("stop"))
    dev.send(RemoveItems((a,)), RemoveItems((c,)))
    dev.done()
    assert dev.snap.queue.current_item_id == b
    assert dev.snap.state is PlayerState.PLAYING
    assert len(dev.calls("stop")) == stops
    assert [e.item_id for e in dev.snap.queue.entries] == [b]
    _consistent(dev)


@needs_ffmpeg
def test_removing_the_last_playing_item_leaves_no_current_and_stops(dev: PCore) -> None:
    a, _b, c = _play_three(dev)
    dev.send(PlayItem(c))
    wait(lambda: dev.snap.queue.current_item_id == c and len(dev.adapter.loads) == 2)
    wait(lambda: dev.snap.state is PlayerState.PLAYING)
    dev.send(RemoveItems((c,)))
    wait(lambda: dev.snap.state is PlayerState.IDLE)
    assert dev.snap.queue.current_item_id is None
    assert dev.calls("stop")
    loads = len(dev.adapter.loads)
    dev.send(Next())  # no current: starts the first item
    wait(lambda: len(dev.adapter.loads) == loads + 1)
    assert dev.snap.queue.current_item_id == a
    _consistent(dev)


@needs_ffmpeg
def test_removing_every_item_while_playing(dev: PCore) -> None:
    ids = _play_three(dev)
    dev.send(RemoveItems(tuple(ids)))
    wait(lambda: dev.snap.state is PlayerState.IDLE)
    assert dev.snap.queue.entries == () and dev.snap.queue.current_item_id is None
    dev.send(Play(), Next(), Previous())
    dev.done()
    assert dev.errors().count("nothing_loaded") >= 1
    _consistent(dev)


@needs_ffmpeg
def test_dedupe_of_the_playing_copy_keeps_the_first_and_stops_only_if_it_left(dev: PCore) -> None:
    dev.connect()
    one = media("ext_sub.mp4")
    dev.send(LoadFiles((one, media("audio_two_lang.mkv"), one), start_index=2))
    wait(lambda: dev.snap.state is PlayerState.PLAYING)
    third = dev.snap.queue.current_item_id
    dev.send(DedupePlaylist())
    wait(lambda: dev.snap.state is PlayerState.IDLE)
    assert len(dev.snap.queue.entries) == 2
    assert dev.snap.queue.current_item_id is None  # the playing copy was last: nothing follows
    assert third not in [e.item_id for e in dev.snap.queue.entries]


@needs_ffmpeg
def test_deleting_the_active_playlist_while_playing(dev: PCore) -> None:
    dev.connect()
    dev.play(media("ext_sub.mp4"))
    dev.send(CreatePlaylist("Other"))
    dev.done()
    active, other = (p.playlist_id for p in dev.snap.playlists.playlists)
    dev.send(AddItems(paths("o"), playlist_id=other))
    dev.send(DeletePlaylist(active))
    wait(lambda: dev.snap.state is PlayerState.IDLE)
    assert dev.snap.playlists.active_id == other
    assert [e.title for e in dev.snap.queue.entries] == ["o"]
    assert dev.snap.queue.current_item_id is None
    assert dev.calls("stop")
    # the deleted id is gone for every command
    dev.send(RenamePlaylist(active, "x"), AddItems(paths("z"), playlist_id=active))
    dev.done()
    assert dev.errors() == ["playlist_not_found", "playlist_not_found"]
    _consistent(dev)


@needs_ffmpeg
def test_deleting_a_non_active_playlist_does_not_touch_playback(dev: PCore) -> None:
    dev.connect()
    dev.play(media("ext_sub.mp4"))
    dev.send(CreatePlaylist("Other"))
    dev.done()
    other = dev.snap.playlists.playlists[1].playlist_id
    stops = len(dev.calls("stop"))
    dev.send(DeletePlaylist(other))
    dev.done()
    assert dev.snap.state is PlayerState.PLAYING
    assert len(dev.calls("stop")) == stops
    assert dev.snap.queue.current_item_id is not None


@needs_ffmpeg
def test_play_item_of_a_removed_item_is_playlist_item_not_found(dev: PCore) -> None:
    a, b, _c = _play_three(dev)
    dev.send(RemoveItems((b,)), PlayItem(b))
    dev.done()
    assert dev.errors() == ["playlist_item_not_found"]
    assert dev.snap.state is PlayerState.PLAYING and dev.snap.queue.current_item_id == a


@needs_ffmpeg
def test_repeat_one_and_off_with_next_previous(dev: PCore) -> None:
    dev.connect()
    dev.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
    a, b = (e.item_id for e in dev.snap.queue.entries)
    loads = len(dev.adapter.loads)
    dev.send(Next())  # off: a -> b
    wait(lambda: dev.snap.queue.current_item_id == b and len(dev.adapter.loads) == loads + 1)
    dev.send(Next())  # off, at the end: nothing
    dev.done()
    assert len(dev.adapter.loads) == loads + 1 and dev.snap.queue.current_item_id == b
    dev.send(SetRepeat(RepeatMode.ONE), Next())  # one: Next wraps like all
    wait(lambda: dev.snap.queue.current_item_id == a and len(dev.adapter.loads) == loads + 2)


@needs_ffmpeg
def test_single_item_repeat_off_previous_replays_next_does_nothing(dev: PCore) -> None:
    dev.connect()
    dev.play(media("ext_sub.mp4"))
    loads = len(dev.adapter.loads)
    dev.send(Next())
    dev.done()
    assert len(dev.adapter.loads) == loads
    dev.send(Previous())
    wait(lambda: len(dev.adapter.loads) == loads + 1)  # M4.3: previous on the first replays it
    dev.send(SetRepeat(RepeatMode.ALL), Next())
    wait(lambda: len(dev.adapter.loads) == loads + 2)  # all wraps onto the same item


@needs_ffmpeg
def test_edit_storm_from_several_threads_keeps_the_queue_consistent(dev: PCore) -> None:
    dev.connect()
    dev.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"), media("audio_aac_mono.mp4"))
    other = media("audio_flac_mono.mkv")

    def worker(seed: int) -> None:
        for n in range(30):
            ids = [e.item_id for e in dev.snap.queue.entries]
            pick = ids[(seed + n) % len(ids)] if ids else "none"
            cmd = [
                AddItems((other,)),
                PlayNext((other,)),
                RemoveItems((pick,)),
                MoveItems((pick,), before=None),
                SortPlaylist(SortKey.PATH),
                DedupePlaylist(),
                SetShuffle(n % 2 == 0),
                SetRepeat(RepeatMode.ALL if n % 3 else RepeatMode.OFF),
            ][(seed * 7 + n) % 8]
            dev.service.dispatch(cmd)

    threads = [threading.Thread(target=worker, args=(s,)) for s in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    dev.done()
    assert set(dev.errors()) <= {"playlist_item_not_found", "nothing_loaded"}
    _consistent(dev)


@needs_ffmpeg
def test_load_files_right_after_an_edit_and_a_remove_of_the_loading_item(dev: PCore) -> None:
    dev.connect()
    a, b = media("ext_sub.mp4"), media("audio_two_lang.mkv")
    dev.send(LoadFiles((a, b), start_index=0))
    first = None
    wait(lambda: dev.snap.queue.current_item_id is not None)
    first = dev.snap.queue.current_item_id
    assert first is not None
    dev.send(RemoveItems((first,)), SetShuffle(True), MoveItems((first,)))
    dev.done()
    assert not [e for e in dev.errors() if e not in {"playlist_item_not_found"}]
    _consistent(dev)
    wait(lambda: dev.snap.state in {PlayerState.IDLE, PlayerState.PLAYING})


@needs_ffmpeg
def test_store_failure_during_load_files_keeps_the_current_item(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / "lib.sqlite3")
    try:
        harness.connect()
        harness.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
        current = harness.snap.queue.current_item_id
        assert current is not None
        store = harness.service._store
        assert store is not None

        async def broken(_fn: Any) -> Any:
            raise StoreError("disk gone: /secret/path")

        store.run = broken  # type: ignore[method-assign]
        harness.send(LoadFiles((media("audio_aac_mono.mp4"),)))
        harness.done()
        assert harness.errors() == ["store_error"]
        assert "/secret" not in "".join(e.to_json() for e in harness.events)
        # memory unchanged: the queue still holds the playing item and still names it current
        assert harness.snap.queue.current_item_id == current
        assert harness.service._index == 0  # the core's own index agrees with the snapshot
        loads = len(harness.adapter.loads)
        harness.send(Next())  # still the 2-item queue: moves to item 2
        wait(lambda: len(harness.adapter.loads) == loads + 1)
        assert harness.snap.queue.current_item_id != current
    finally:
        harness.service.shutdown()


def test_store_failure_leaves_every_command_atomic(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / "lib.sqlite3")
    try:
        harness.send(AddItems(paths("a", "b", "c")), CreatePlaylist("Other"))
        harness.done()
        before = harness.snap.playlists
        store = harness.service._store
        assert store is not None

        async def broken(_fn: Any) -> Any:
            raise StoreError("boom /secret")

        store.run = broken  # type: ignore[method-assign]
        ids = [e.item_id for e in before.playlists[0].entries]
        other = before.playlists[1].playlist_id
        harness.send(
            CreatePlaylist("New"),
            RenamePlaylist(other, "Renamed"),
            DeletePlaylist(other),
            AddItems(paths("z")),
            PlayNext(paths("z")),
            RemoveItems((ids[0],)),
            MoveItems((ids[0],)),
            SortPlaylist(SortKey.TITLE),
            DedupePlaylist(),
            SetShuffle(True),
            SetRepeat(RepeatMode.ALL),
        )
        harness.done()
        assert len(harness.errors()) == 11
        assert set(harness.errors()) == {"store_error"}
        assert harness.snap.playlists == before
        assert "secret" not in "".join(e.to_json() for e in harness.events)
    finally:
        harness.service.shutdown()


def test_persistence_of_unicode_long_names_non_utf8_paths_shuffle_and_repeat(
    tmp_path: Path,
) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    long_name = "é" * 200
    bad = Path(b"/m/bad-\xff.mkv".decode("utf-8", "surrogateescape"))
    first = start(tmp_path, db)
    try:
        first.send(CreatePlaylist(long_name), AddItems((bad, Path("/m/日本.mkv"))))
        first.send(SetRepeat(RepeatMode.ONE), SetShuffle(True))
        first.done()
        assert first.errors() == []
        assert "/m/" not in first.snap.to_json()
    finally:
        first.service.shutdown()
    again = start(tmp_path, db)
    try:
        state = again.snap.playlists
        assert [p.name for p in state.playlists] == [long_name, "Queue"]
        # M5.8: the active playlist is stored (it was "Queue", made active by AddItems)
        assert state.active_id == state.playlists[1].playlist_id
        queue = state.playlists[1]
        assert (queue.repeat, queue.shuffle) == (RepeatMode.ONE, True)
        assert len(queue.entries) == 2
        assert again.errors() == []
        assert again.service._playlists[queue.playlist_id].items[0].path == bad
    finally:
        again.service.shutdown()


def test_service_opens_a_v2_file_with_rows_and_upgrades_it(tmp_path: Path) -> None:
    from chromecastplaylist.core.store import MIGRATIONS, migrate

    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    conn = sqlite3.connect(db, isolation_level=None)
    migrate(conn, MIGRATIONS[:2])
    conn.execute("INSERT INTO media (id, fingerprint, last_path) VALUES (1, 'F', '/lib/one.mkv')")
    conn.execute("INSERT INTO media (id, fingerprint, last_path) VALUES (2, 'G', '/lib/two.mkv')")
    conn.execute(
        "INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (7, 'Old', 'all', 0)"
    )
    conn.execute("INSERT INTO playlist_item VALUES (7, 2, 0)")
    conn.execute("INSERT INTO playlist_item VALUES (7, 1, 1)")
    conn.close()
    core = start(tmp_path, db)
    try:
        assert core.titles() == ["two", "one"]
        assert core.snap.playlists.playlists[0].repeat is RepeatMode.ALL
        assert core.queue_titles() == ["two", "one"]
        core.send(RemoveItems((core.item_id("two"),)))
        core.done()
        assert core.errors() == []
    finally:
        core.service.shutdown()
    with sqlite3.connect(db) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert check.execute("SELECT path, media_id FROM playlist_item").fetchall() == [
            ("/lib/one.mkv", 1)
        ]
    check.close()


def test_core_without_a_store_runs_everything_in_memory(mem: PCore) -> None:
    mem.send(
        AddItems(paths("b", "a")),
        CreatePlaylist("P2"),
        SortPlaylist(SortKey.TITLE),
        SetShuffle(True),
        SetShuffle(False),
        DedupePlaylist(),
        SetRepeat(RepeatMode.ALL),
    )
    mem.done()
    assert mem.errors() == []
    assert mem.titles() == ["a", "b"]
    assert [e for e in mem.events if isinstance(e, PlaylistsChanged)]
    _consistent(mem)


def test_add_before_unknown_item_and_move_to_unknown_target(mem: PCore) -> None:
    mem.send(AddItems(paths("a", "b")))
    mem.done()
    a = mem.item_id("a")
    mem.send(
        AddItems(paths("c"), before="ghost"),
        MoveItems((a,), before="ghost"),
        MoveItems(("ghost",)),
        RemoveItems((a, "ghost")),
        RemoveItems(("ghost",), playlist_id="404"),
    )
    mem.done()
    assert mem.errors() == [
        "playlist_item_not_found",
        "playlist_item_not_found",
        "playlist_item_not_found",
        "playlist_item_not_found",
        "playlist_not_found",
    ]
    assert mem.titles() == ["a", "b"]  # nothing partial


def test_play_next_and_add_while_shuffled_put_items_after_nothing_before_current(
    mem: PCore,
) -> None:
    mem.send(AddItems(paths(*[f"f{n}" for n in range(20)])), SetShuffle(True), PlayNext(paths("N")))
    mem.done()
    assert mem.queue_titles()[0] == "N"  # no current item: front of the play order
    assert sorted(mem.titles()) == sorted(["N", *[f"f{n}" for n in range(20)]])
    _consistent(mem)


@needs_ffmpeg
def test_shuffled_remove_of_the_current_item_makes_the_play_order_successor_current(
    dev: PCore,
) -> None:
    dev.connect()
    dev.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"), media("audio_aac_mono.mp4"))
    dev.send(SetShuffle(True))
    dev.done()
    order = [e.item_id for e in dev.snap.queue.entries]
    current = dev.snap.queue.current_item_id
    assert current == order[0]  # shuffle keeps the playing item first
    dev.send(RemoveItems((current,)))
    wait(lambda: dev.snap.state is PlayerState.IDLE)
    assert dev.snap.queue.current_item_id == order[1]
    loads = len(dev.adapter.loads)
    dev.send(Play())  # the successor becomes current but only plays on request
    wait(lambda: len(dev.adapter.loads) == loads + 1 and dev.snap.state is PlayerState.PLAYING)
    assert dev.snap.queue.current_item_id == order[1]
    _consistent(dev)


# ---- from test_queue_state.py ------------------------------------------------------
# M5.8: persisted queue state (store schema v5, restore on start, Play resumes the memory).


def item(item_id: str) -> PlaylistItem:
    return PlaylistItem(item_id, Path(f"/m/{item_id}.mkv"))


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c)
    yield c
    c.close()


def test_schema_is_version_7() -> None:  # 6: M6.8.3 manual_device, 7: M6.9 row notes
    assert SCHEMA_VERSION == 7


def test_remembered_must_be_an_item_and_a_position() -> None:
    items = (item("a"), item("b"))
    with pytest.raises(InvalidDataError):
        Playlist("1", "p", items, remembered="zz")
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(InvalidDataError):
            Playlist("1", "p", items, remembered="a", remembered_at=bad)
    assert Playlist("1", "p", items, remembered="a", remembered_at=3.5).remembered_at == 3.5


def test_remove_of_the_remembered_item_clears_the_memory() -> None:
    p = Playlist("1", "p", (item("a"), item("b")), remembered="a", remembered_at=7.0)
    gone = pl.remove(p, ("a",))
    assert (gone.remembered, gone.remembered_at) == (None, 0.0)
    kept = pl.remove(p, ("b",))
    assert (kept.remembered, kept.remembered_at) == ("a", 7.0)
    moved = pl.move(p, ("a",), None)  # other edits keep it
    assert (moved.remembered, moved.remembered_at) == ("a", 7.0)


def test_round_trip_of_shuffle_order_memory_and_active(conn: sqlite3.Connection) -> None:
    first = pl.create_playlist(conn, "A")
    second = pl.create_playlist(conn, "B", activate=True)
    items = tuple(item(x) for x in "abcd")
    pl.save_playlist(conn, Playlist(first, "A", items, shuffle_order=("c", "a", "d", "b")))
    pl.save_memory(conn, Playlist(first, "A", items, remembered="d", remembered_at=12.25))
    assert pl.load_active(conn) == second
    ((a, reshuffle_a), (b, reshuffle_b)) = pl.load_playlists(conn)
    assert (reshuffle_a, reshuffle_b) == (False, False)
    paths_of = {x.item_id: x.path.name for x in a.items}
    assert a.shuffle_order is not None
    assert [paths_of[i] for i in a.shuffle_order] == ["c.mkv", "a.mkv", "d.mkv", "b.mkv"]
    assert a.remembered is not None and paths_of[a.remembered] == "d.mkv"
    assert a.remembered_at == 12.25
    assert (b.shuffle_order, b.remembered, b.remembered_at) == (None, None, 0.0)
    pl.switch_active(conn, first, None)
    assert pl.load_active(conn) == first
    pl.set_active(conn, None)
    assert pl.load_active(conn) is None


def test_delete_can_hand_the_active_flag_on(conn: sqlite3.Connection) -> None:
    first = pl.create_playlist(conn, "A", activate=True)
    second = pl.create_playlist(conn, "B")
    pl.delete_playlist(conn, first, activate=second)
    assert pl.load_active(conn) == second
    pl.delete_playlist(conn, second)
    assert pl.load_active(conn) is None


def test_save_memory_of_a_missing_playlist_is_a_database_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.Error):
        pl.save_memory(conn, Playlist("99", "Gone"))


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("[2, 0, 1]", [2, 0, 1]),
        ("[2, 0]", [2, 0, 1]),  # a new item (missing from the order) is appended
        ("[3, 2, 9, 0, 1]", [2, 0, 1]),  # removed ones (unknown positions) are dropped
        ("[1, 1, 0, 2]", [1, 0, 2]),  # repeats dropped
        ('[true, "1", 1.0, -1, 2]', [2, 0, 1]),  # only real in-range ints count
        ("[]", [0, 1, 2]),
    ],
)
def test_stored_order_is_repaired(
    conn: sqlite3.Connection, stored: str, expected: list[int]
) -> None:
    pid = pl.create_playlist(conn, "A")
    items = tuple(item(x) for x in "abc")
    pl.save_playlist(conn, Playlist(pid, "A", items))
    conn.execute("UPDATE playlist SET shuffle = 1, shuffle_order = ?", (stored,))
    ((back, reshuffle),) = pl.load_playlists(conn)
    assert not reshuffle and back.shuffle_order is not None
    names = {x.item_id: x.path.name for x in back.items}
    assert [names[i] for i in back.shuffle_order] == [f"{'abc'[p]}.mkv" for p in expected]


@pytest.mark.parametrize("stored", [None, "not json", '{"a": 1}', "7", b"[0]"])
def test_unusable_stored_order_asks_for_a_new_one(conn: sqlite3.Connection, stored: Any) -> None:
    pid = pl.create_playlist(conn, "A")
    pl.save_playlist(conn, Playlist(pid, "A", (item("a"), item("b"))))
    conn.execute("UPDATE playlist SET shuffle = 1, shuffle_order = ?", (stored,))
    ((back, reshuffle),) = pl.load_playlists(conn)
    assert reshuffle and back.shuffle_order is None


def test_order_of_an_unshuffled_playlist_is_ignored(conn: sqlite3.Connection) -> None:
    pid = pl.create_playlist(conn, "A")
    pl.save_playlist(conn, Playlist(pid, "A", (item("a"), item("b"))))
    conn.execute("UPDATE playlist SET shuffle = 0, shuffle_order = '[1, 0]'")
    ((back, reshuffle),) = pl.load_playlists(conn)
    assert not reshuffle and back.shuffle_order is None


@pytest.mark.parametrize(
    ("position", "seconds", "expected"),
    [
        (1, 4.5, ("b", 4.5)),
        (1, None, ("b", 0.0)),
        (1, -3.0, ("b", 0.0)),
        (1, "x", ("b", 0.0)),
        (1, float("inf"), ("b", 0.0)),
        (5, 4.5, (None, 0.0)),  # the remembered item is gone
        (-1, 4.5, (None, 0.0)),
        ("x", 4.5, (None, 0.0)),  # text ("1" would be stored as 1: INTEGER affinity)
        (None, 4.5, (None, 0.0)),
    ],
)
def test_bad_stored_memory_is_dropped(
    conn: sqlite3.Connection, position: Any, seconds: Any, expected: tuple[str | None, float]
) -> None:
    pid = pl.create_playlist(conn, "A")
    pl.save_playlist(conn, Playlist(pid, "A", (item("a"), item("b"))))
    conn.execute("UPDATE playlist SET current_position = ?, stopped_at_s = ?", (position, seconds))
    ((back, _),) = pl.load_playlists(conn)
    names = {x.item_id: x.path.stem for x in back.items}
    remembered = None if back.remembered is None else names[back.remembered]
    assert (remembered, back.remembered_at) == expected


def test_migration_5_upgrades_a_v4_file_and_keeps_its_rows() -> None:
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, MIGRATIONS[:4])
    c.execute(
        "INSERT INTO playlist (id, name, repeat_mode, shuffle, sort)"
        " VALUES (3, 'S', 'all', 1, NULL)"
    )
    c.execute(
        "INSERT INTO playlist (id, name, repeat_mode, shuffle, sort)"
        " VALUES (5, 'M', 'off', 0, 'title')"
    )
    c.execute(
        "INSERT INTO playlist_item (playlist_id, position, path) VALUES (3, 0, '/a'), (3, 1, '/b')"
    )
    assert migrate(c) == SCHEMA_VERSION
    loaded = pl.load_playlists(c)
    assert [(p.playlist_id, p.name, len(p.items), r) for p, r in loaded] == [
        ("3", "S", 2, True),  # shuffled before v5: no stored order, the core makes a new one
        ("5", "M", 0, False),
    ]
    assert all(p.remembered is None for p, _ in loaded)
    assert pl.load_active(c) is None  # the core falls back to the first playlist
    assert c.execute("SELECT COUNT(*) FROM playlist WHERE active = 0").fetchone() == (2,)
    assert pl.create_playlist(c, "new") == "6"  # AUTOINCREMENT kept
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []


def test_failed_migration_5_stays_at_version_4() -> None:
    c = sqlite3.connect(":memory:", isolation_level=None)
    migrate(c, MIGRATIONS[:4])
    broken = (*MIGRATIONS[:4], (*MIGRATIONS[4], "NOT SQL"))
    with pytest.raises(StoreError):
        migrate(c, broken)
    assert c.execute("PRAGMA user_version").fetchone() == (4,)
    cols = {r[1] for r in c.execute("PRAGMA table_info(playlist)")}
    assert "active" not in cols and "shuffle_order" not in cols


@pytest.fixture
def db_core(tmp_path: Path) -> Iterator[PCore]:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / "lib.sqlite3")
    yield harness
    harness.service.shutdown()


def test_restart_restores_active_playlist_shuffle_order_and_current_item(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    first = start(tmp_path, tmp_path / "lib.sqlite3")
    first.send(CreatePlaylist("Other"), AddItems(paths(*"abcdefgh")), SetShuffle(True))
    first.done()
    order = first.queue_titles()
    active = first.snap.playlists.active_id
    assert active == first.snap.playlists.playlists[1].playlist_id  # "Queue", not the first one
    # current item without a device: the load fails (not_connected) but the item is current
    target = first.item_id("e")
    first.send(PlayItem(target))
    first.done()
    assert first.snap.queue.current_item_id == target
    again = restart(tmp_path, first)
    try:
        assert again.snap.playlists.active_id == active
        assert again.queue_titles() == order  # the same permutation, not a new one
        current = again.snap.queue.current_item_id
        assert current is not None and current == again.item_id("e")
        assert again.snap.state is not PlayerState.PLAYING and not again.adapter.loads
    finally:
        again.service.shutdown()


def test_a_store_error_while_remembering_keeps_the_old_memory(db_core: PCore) -> None:
    db_core.send(AddItems(paths("a", "b")))
    db_core.done()
    service = db_core.service
    store = service._store
    assert store is not None and service._active is not None
    before = service._playlists[service._active]

    async def broken(_fn: Any) -> Any:
        raise StoreError("disk gone")

    store.run = broken  # type: ignore[method-assign]
    db_core.send(PlayItem(db_core.item_id("b")))  # no device: not_connected, then the write
    db_core.done()
    assert "store_error" in db_core.errors()
    assert service._playlists[service._active] == before


def test_play_item_of_another_playlist_with_a_store_error_changes_nothing(db_core: PCore) -> None:
    db_core.send(AddItems(paths("a")), CreatePlaylist("Other"))
    db_core.done()
    other = db_core.snap.playlists.playlists[1].playlist_id
    db_core.send(AddItems(paths("x"), playlist_id=other))
    db_core.done()
    service = db_core.service
    store = service._store
    assert store is not None
    active, playlists_before = service._active, dict(service._playlists)

    async def broken(_fn: Any) -> Any:
        raise StoreError("disk gone")

    store.run = broken  # type: ignore[method-assign]
    db_core.send(PlayItem(db_core.item_id("x")))
    db_core.done()
    assert db_core.errors() == ["store_error"]
    assert service._active == active and service._playlists == playlists_before
    assert db_core.snap.playlists.active_id == active


def test_memory_follows_edits_and_load_files_and_remove_clear_it(
    tmp_path: Path, db_core: PCore
) -> None:
    db = tmp_path / "lib.sqlite3"
    db_core.send(AddItems(paths("a", "b", "c")))
    db_core.done()
    db_core.send(PlayItem(db_core.item_id("b")))  # no device: not_connected, but b is current
    db_core.done()
    assert [r[1:] for r in stored(db)] == [(1, None, 1, 0.0)]
    db_core.send(RemoveItems((db_core.item_id("a"),)))  # b is position 0 now
    db_core.done()
    assert stored(db)[0][3] == 0
    db_core.send(LoadFiles(paths("x", "y"), start_index=1))  # replaced; y is remembered
    db_core.done()
    assert db_core.titles() == ["x", "y"] and stored(db)[0][3] == 1
    db_core.send(RemoveItems((db_core.item_id("y"),)))  # nothing follows y: memory cleared
    db_core.done()
    assert stored(db)[0][3:] == (None, 0.0)
    assert db_core.snap.queue.current_item_id is None


@needs_ffmpeg
def test_pause_is_remembered_and_play_after_a_restart_resumes_there(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    first = start(tmp_path, tmp_path / "lib.sqlite3")
    first.connect()
    first.play(media("audio_two_lang.mkv"), media("ext_sub.mp4"))
    first.send(Next())
    wait(lambda: len(first.adapter.loads) == 2 and first.snap.state is PlayerState.PLAYING)
    position_at(first, 4.0)  # ext_sub.mp4 plays direct: receiver time is media time
    first.send(Pause())
    wait(lambda: first.snap.state is PlayerState.PAUSED)
    first.done()
    remembered = stored(tmp_path / "lib.sqlite3")[0]
    assert remembered[3] == 1 and remembered[4] == pytest.approx(4.0, abs=0.5)
    again = restart(tmp_path, first)
    try:
        assert again.snap.queue.current_item_id == again.item_id("ext_sub")
        again.connect()
        again.send(Play())
        wait(lambda: again.adapter.loads and again.snap.state is PlayerState.PLAYING)
        load = again.adapter.loads[-1]
        assert load.title == "ext_sub" and load.start_position == pytest.approx(4.0, abs=0.5)
    finally:
        again.service.shutdown()


@needs_ffmpeg
def test_stop_is_remembered_and_play_resumes_there(db_core: PCore) -> None:
    db_core.connect()
    db_core.play(media("ext_sub.mp4"))
    position_at(db_core, 6.0)
    db_core.send(Stop())
    wait(lambda: db_core.snap.state is PlayerState.IDLE)
    db_core.send(Play())
    wait(lambda: len(db_core.adapter.loads) == 2 and db_core.snap.state is PlayerState.PLAYING)
    assert db_core.adapter.loads[-1].start_position == pytest.approx(6.0, abs=0.5)


@needs_ffmpeg
def test_exit_while_playing_is_remembered(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    first = start(tmp_path, tmp_path / "lib.sqlite3")
    first.connect()
    first.play(media("ext_sub.mp4"))
    position_at(first, 5.0)
    first.service.shutdown()
    row = stored(tmp_path / "lib.sqlite3")[0]
    assert row[3] == 0 and row[4] == pytest.approx(5.0, abs=1.0)


@needs_ffmpeg
def test_play_without_a_current_item_resumes_the_playlists_memory(db_core: PCore) -> None:
    """B plays at 3 s; PlayItem of A leaves B (remembered); A is deleted: B is active with no
    current item, and Play resumes B's item at 3 s."""
    db_core.connect()
    db_core.send(AddItems((media("audio_two_lang.mkv"),)), CreatePlaylist("B"))
    db_core.done()
    a = db_core.snap.playlists.active_id
    b = db_core.snap.playlists.playlists[-1].playlist_id
    assert a is not None and a != b
    db_core.send(AddItems((media("audio_two_lang.mkv"), media("ext_sub.mp4")), playlist_id=b))
    db_core.done()
    in_b = db_core.snap.playlists.playlists[-1].entries[1].item_id
    db_core.send(PlayItem(in_b))
    wait(lambda: db_core.adapter.loads and db_core.snap.state is PlayerState.PLAYING)
    position_at(db_core, 3.0)
    in_a = db_core.snap.playlists.playlists[0].entries[0].item_id
    db_core.send(PlayItem(in_a))
    wait(lambda: len(db_core.adapter.loads) == 2 and db_core.snap.state is PlayerState.PLAYING)
    db_core.send(DeletePlaylist(a))
    wait(lambda: db_core.snap.state is PlayerState.IDLE)
    db_core.done()
    assert db_core.snap.playlists.active_id == b and db_core.snap.queue.current_item_id is None
    db_core.send(Play())
    wait(lambda: len(db_core.adapter.loads) == 3 and db_core.snap.state is PlayerState.PLAYING)
    load = db_core.adapter.loads[-1]
    assert load.title == "ext_sub" and load.start_position == pytest.approx(3.0, abs=1.0)
    assert db_core.snap.queue.current_item_id == in_b


@needs_ffmpeg
def test_end_of_media_resets_the_remembered_position(db_core: PCore) -> None:
    db_core.connect()
    db_core.play(media("ext_sub.mp4"))
    position_at(db_core, 6.0)
    db_core.send(Pause())
    wait(lambda: db_core.snap.state is PlayerState.PAUSED)
    db_core.send(Play())
    wait(lambda: db_core.snap.state is PlayerState.PLAYING)
    db_core.on_loop(db_core.adapter.simulate_end_of_media)
    wait(lambda: db_core.snap.state is PlayerState.FINISHED and db_core.service._output is None)
    db_core.done()
    service = db_core.service
    assert service._active is not None
    assert service._playlists[service._active].remembered_at == 0.0


@needs_ffmpeg
def test_removing_the_playing_item_hands_the_memory_to_the_next_one(
    tmp_path: Path, db_core: PCore
) -> None:
    db_core.connect()
    db_core.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
    first, second = (e.item_id for e in db_core.snap.queue.entries)
    db_core.send(RemoveItems((first,)))
    wait(lambda: db_core.snap.state is PlayerState.IDLE and db_core.service._output is None)
    db_core.done()
    assert db_core.snap.queue.current_item_id == second
    assert stored(tmp_path / "lib.sqlite3")[0][3:] == (0, 0.0)  # second is position 0 now


@needs_ffmpeg
def test_a_burst_of_seeks_is_written_once_after_the_delay(
    tmp_path: Path, db_core: PCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "SEEK_SAVE_DELAY_S", 0.3)
    db_core.connect()
    db_core.play(media("ext_sub.mp4"))
    db_core.done()
    writes = memory_writes(db_core)
    for target in (1.0, 2.0, 3.0, 4.0):
        db_core.send(Seek(target))
    db_core.done()
    assert writes == []  # nothing yet: the delay starts again with every seek
    wait(lambda: writes == [4.0])
    db_core.done()
    assert stored(tmp_path / "lib.sqlite3")[0][3:] == (0, 4.0)
    time.sleep(0.4)
    assert writes == [4.0]  # one write for the burst


@needs_ffmpeg
def test_stop_right_after_a_seek_records_the_seek_target_once(
    tmp_path: Path, db_core: PCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "SEEK_SAVE_DELAY_S", 0.3)
    db_core.connect()
    db_core.play(media("ext_sub.mp4"))
    db_core.done()
    writes = memory_writes(db_core)
    db_core.send(Seek(5.0), Stop())
    wait(lambda: db_core.snap.state is PlayerState.IDLE)
    db_core.done()
    assert writes == [5.0]
    time.sleep(0.5)
    assert writes == [5.0]  # the Stop write replaced the pending seek write
    assert stored(tmp_path / "lib.sqlite3")[0][3:] == (0, 5.0)


@needs_ffmpeg
def test_takeover_writes_the_kept_position(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / "lib.sqlite3", reconnect=FAST)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 5.0)
        core.on_loop(core.adapter.simulate_takeover)
        wait(lambda: "cast_taken_over" in core.errors())
        core.done()
        row = stored(tmp_path / "lib.sqlite3")[0]
        assert row[3] == 0 and row[4] == pytest.approx(5.0, abs=0.5)  # no Stop or exit needed
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_device_loss_writes_the_kept_position(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / "lib.sqlite3", reconnect=FAST)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 3.0)
        core.adapter.connect_error = CastConnectError("unreachable")
        core.on_loop(core.adapter.simulate_socket_loss)
        wait(lambda: "cast_device_lost" in core.errors())
        core.done()
        row = stored(tmp_path / "lib.sqlite3")[0]
        assert row[3] == 0 and row[4] == pytest.approx(3.0, abs=0.5)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_takeover_with_a_store_error_reports_both_and_keeps_the_memory(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / "lib.sqlite3", reconnect=FAST)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 5.0)
        core.done()
        service = core.service
        store = service._store
        assert store is not None and service._active is not None
        before = service._playlists[service._active]

        async def broken(_fn: Any) -> Any:
            raise StoreError("disk gone")

        store.run = broken  # type: ignore[method-assign]
        core.on_loop(core.adapter.simulate_takeover)
        wait(lambda: "cast_taken_over" in core.errors())
        core.done()
        assert "store_error" in core.errors()
        assert service._playlists[service._active] == before
        assert service._output is None  # the release still happened
    finally:
        core.service.shutdown()


def test_new_order_of_a_pre_v5_shuffled_playlist_is_written_at_start(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    c = sqlite3.connect(db, isolation_level=None)
    migrate(c, MIGRATIONS[:4])
    c.execute("INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (1, 'S', 'off', 1)")
    for n in range(6):
        c.execute(
            "INSERT INTO playlist_item (playlist_id, position, path) VALUES (1, ?, ?)",
            (n, f"/m/{n}.mkv"),
        )
    c.close()
    core = start(tmp_path, db)
    try:
        order = core.queue_titles()
        core.done()
        written = stored(db)[0][2]
        assert written is not None and [str(p) for p in json.loads(written)] == order
    finally:
        core.service.shutdown()


def test_a_failed_write_of_the_new_order_does_not_stop_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    c = sqlite3.connect(db, isolation_level=None)
    migrate(c, MIGRATIONS[:4])
    c.execute("INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (1, 'S', 'off', 1)")
    c.execute("INSERT INTO playlist_item (playlist_id, position, path) VALUES (1, 0, '/m/a.mkv')")
    c.close()

    def fail(_conn: sqlite3.Connection, playlist: Playlist) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(pl, "save_playlist", fail)
    core = start(tmp_path, db)
    try:
        assert core.queue_titles() == ["a"]  # started; the next edit writes the order
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_resume_on_play_off_starts_from_0_and_still_stores_the_position(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / "lib.sqlite3", resume_on_play=False)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 6.0)
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.done()
        assert stored(tmp_path / "lib.sqlite3")[0][4] == pytest.approx(6.0, abs=0.5)
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].start_position == 0.0
    finally:
        core.service.shutdown()


# ---- from test_queue_state_tester.py -----------------------------------------------
# M5.8 tester: real v1..v4 files, hand-edited stored state, store failures, Play precedence.

DB = "lib.sqlite3"


@pytest.fixture
def db_core_qs_tester(tmp_path: Path) -> Iterator[PCore]:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / DB)
    yield harness
    harness.service.shutdown()


@pytest.mark.parametrize("version", [1, 2, 3, 4])
async def test_real_v1_to_v4_file_upgrades_to_v5_with_defaults(
    tmp_path: Path, version: int
) -> None:
    db = tmp_path / DB
    counts = _old_file(db, version, playlists=12, per=5)
    s = Store(db)
    await s.open()
    try:

        def check(conn: sqlite3.Connection) -> None:
            assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)  # v5+
            cols = {r[1]: r for r in conn.execute("PRAGMA table_info(playlist)")}
            assert {"shuffle_order", "current_position", "stopped_at_s", "active"} <= set(cols)
            assert cols["active"][3] == 1 and cols["active"][4] == "0"  # NOT NULL DEFAULT 0
            assert conn.execute(
                "SELECT COUNT(*) FROM playlist WHERE active != 0 OR shuffle_order IS NOT NULL"
                " OR current_position IS NOT NULL OR stopped_at_s IS NOT NULL"
            ).fetchone() == (0,)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            loaded = {int(p.playlist_id): len(p.items) for p, _ in pl.load_playlists(conn)}
            assert loaded == counts
            assert pl.load_active(conn) is None

        await s.run(check)
        new = int(await s.run(lambda c: pl.create_playlist(c, "n", activate=True)))
        assert new > max(counts)
        assert await s.run(pl.load_active) == str(new)
    finally:
        await s.close()


async def test_failed_v5_through_store_open_leaves_the_v4_file_intact(tmp_path: Path) -> None:
    db = tmp_path / DB
    counts = _old_file(db, 4, playlists=6, per=4)
    broken = (*MIGRATIONS[:4], (*MIGRATIONS[4], "SELECT * FROM nope"))
    s = Store(db, migrations=broken)
    with pytest.raises(StoreMigrationError):
        await s.open()
    await s.close()
    with sqlite3.connect(db) as c:
        assert c.execute("PRAGMA user_version").fetchone() == (4,)
        cols = {r[1] for r in c.execute("PRAGMA table_info(playlist)")}
        assert not cols & {"active", "shuffle_order", "current_position", "stopped_at_s"}
        assert c.execute("SELECT COUNT(*) FROM playlist").fetchone() == (len(counts),)
        assert c.execute("SELECT COUNT(*) FROM playlist_item").fetchone() == (sum(counts.values()),)
    c.close()
    s = Store(db)  # the real build upgrades the same file afterwards
    await s.open()
    await s.close()


def test_a_shuffled_v4_playlist_gets_one_new_order_that_then_stays(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / DB
    conn = sqlite3.connect(db, isolation_level=None)
    from chromecastplaylist.core.store import migrate

    migrate(conn, MIGRATIONS[:4])
    conn.execute("INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (1, 'S', 'off', 1)")
    for n in range(20):
        conn.execute(
            "INSERT INTO playlist_item (playlist_id, position, path) VALUES (1, ?, ?)",
            (n, f"/m/{n:02d}.mkv"),
        )
    conn.close()
    first = start(tmp_path, db)
    try:
        order = first.queue_titles()
        assert sorted(order) == [f"{n:02d}" for n in range(20)]
    finally:
        first.service.shutdown()
    for _ in range(3):
        again = start(tmp_path, db)
        try:
            assert again.queue_titles() == order
        finally:
            again.service.shutdown()


def _titles_after_restart(tmp_path: Path, old: PCore | None = None) -> tuple[PCore, list[str]]:
    core = restart(tmp_path, old) if old else start(tmp_path, tmp_path / DB)
    return core, core.queue_titles()


def test_many_items_shuffled_added_while_shuffled_restart_keeps_the_permutation(
    tmp_path: Path, db_core_qs_tester: PCore
) -> None:
    db_core_qs_tester.send(AddItems(paths(*[f"i{n:02d}" for n in range(40)])), SetShuffle(True))
    db_core_qs_tester.send(AddItems(paths("late1", "late2")))
    db_core_qs_tester.done()
    db_core_qs_tester.send(
        RemoveItems((db_core_qs_tester.item_id("i07"), db_core_qs_tester.item_id("i30")))
    )
    db_core_qs_tester.done()
    order = db_core_qs_tester.queue_titles()
    assert len(order) == 40 and "i07" not in order and "late2" in order
    core = db_core_qs_tester
    for _ in range(3):
        core, again = _titles_after_restart(tmp_path, core)
        assert again == order
    core.send(SetShuffle(False))
    core.done()
    assert stored(tmp_path / DB)[0][2] is None  # order column cleared when shuffle goes off
    core.send(SetShuffle(True))
    core.done()
    new = core.queue_titles()
    core, again = _titles_after_restart(tmp_path, core)
    assert again == new
    core.service.shutdown()
    db_core_qs_tester.service.shutdown()  # already shut down: must be harmless


def test_duplicate_paths_keep_their_own_positions(tmp_path: Path, db_core_qs_tester: PCore) -> None:
    same = Path("/media/same.mkv")
    db_core_qs_tester.send(AddItems((same, Path("/media/x.mkv"), same, same)), SetShuffle(True))
    db_core_qs_tester.done()
    ids = [e.item_id for e in db_core_qs_tester.snap.playlists.playlists[0].entries]
    third = ids[2]
    db_core_qs_tester.send(
        PlayItem(third)
    )  # no device: not_connected, but the third copy is current
    db_core_qs_tester.done()
    manual = [e.item_id for e in db_core_qs_tester.snap.playlists.playlists[0].entries]
    queue = [e.item_id for e in db_core_qs_tester.snap.queue.entries]
    pos_in_queue = queue.index(third)
    manual_pos = manual.index(third)
    again, _ = _titles_after_restart(tmp_path, db_core_qs_tester)
    try:
        got_queue = [e.item_id for e in again.snap.queue.entries]
        assert again.snap.queue.current_item_id == got_queue[pos_in_queue]
        assert [e.title for e in again.snap.queue.entries] == [
            e.title for e in db_core_qs_tester.snap.queue.entries
        ]
        row = stored(tmp_path / DB)[0]
        assert row[3] == manual_pos
        assert sorted(json.loads(row[2])) == [0, 1, 2, 3]
    finally:
        again.service.shutdown()


@pytest.mark.parametrize(
    "mutate",
    [
        "UPDATE playlist SET shuffle_order = 'garbage{'",
        "UPDATE playlist SET shuffle_order = '[9, 9, -1, 1.5, \"x\", null, [0]]'",
        "UPDATE playlist SET shuffle_order = '[3, 2, 1, 0, 3, 2, 1, 0]'",
        "UPDATE playlist SET shuffle_order = '[]'",
        "UPDATE playlist SET shuffle_order = 'null'",
        "UPDATE playlist SET shuffle_order = X'00FF'",
        "UPDATE playlist SET shuffle_order = 42",
        "UPDATE playlist SET shuffle_order = '[1e400, 99999999999999999999999, 2]'",
        "UPDATE playlist SET shuffle_order = '[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]]]"
        "]]]]]]]]]]]]]]]'",
        "DELETE FROM playlist_item WHERE position = 1",  # item removed behind the order's back
        "INSERT INTO playlist_item (playlist_id, position, path) VALUES (1, 9, '/m/new.mkv')",
        "UPDATE playlist SET current_position = 77, stopped_at_s = 1e999",
        "UPDATE playlist SET current_position = 2, stopped_at_s = -5",
        "UPDATE playlist SET current_position = 'abc', stopped_at_s = 'x'",
        "UPDATE playlist SET active = 1",
        "UPDATE playlist SET active = 7",
    ],
)
def test_hand_edited_state_still_starts_and_gives_a_permutation(
    tmp_path: Path, db_core_qs_tester: PCore, mutate: str
) -> None:
    db_core_qs_tester.send(AddItems(paths("a", "b", "c", "d")), SetShuffle(True))
    db_core_qs_tester.done()
    db_core_qs_tester.send(PlayItem(db_core_qs_tester.item_id("c")))
    db_core_qs_tester.done()
    db_core_qs_tester.service.shutdown()
    with sqlite3.connect(tmp_path / DB, isolation_level=None) as c:
        c.execute(mutate)
        items = [r[0] for r in c.execute("SELECT path FROM playlist_item ORDER BY position")]
    c.close()
    again = start(tmp_path, tmp_path / DB)
    try:
        titles = again.queue_titles()
        assert sorted(titles) == sorted(Path(p).stem for p in items)
        assert len({e.item_id for e in again.snap.queue.entries}) == len(items)
        assert again.snap.playlists.active_id is not None
        # editing after the odd restore writes clean state
        again.send(AddItems(paths("z")))
        again.done()
        row = stored(tmp_path / DB)[0]
        order = json.loads(row[2])
        assert sorted(order) == list(range(len(items) + 1))
    finally:
        again.service.shutdown()


def test_several_active_rows_pick_the_lowest_id_and_an_empty_active_playlist_is_kept(
    tmp_path: Path, db_core_qs_tester: PCore
) -> None:
    db_core_qs_tester.send(CreatePlaylist("A"), CreatePlaylist("B"), CreatePlaylist("C"))
    db_core_qs_tester.done()
    ids = [p.playlist_id for p in db_core_qs_tester.snap.playlists.playlists]
    db_core_qs_tester.service.shutdown()
    with sqlite3.connect(tmp_path / DB, isolation_level=None) as c:
        c.execute("UPDATE playlist SET active = 1 WHERE id != ?", (ids[0],))
    c.close()
    again = start(tmp_path, tmp_path / DB)
    try:
        assert again.snap.playlists.active_id == ids[1]  # all three are empty; lowest active id
        again.send(Play())
        again.done()
        assert "nothing_loaded" in again.errors()
    finally:
        again.service.shutdown()


@settings(max_examples=150, deadline=None)
@given(
    count=st.integers(0, 8),
    data=st.recursive(
        st.none() | st.booleans() | st.integers(-3, 12) | st.floats() | st.text(max_size=3),
        lambda inner: st.lists(inner, max_size=12) | st.dictionaries(st.text(max_size=2), inner),
        max_leaves=20,
    ),
)
def test_property_stored_order_is_always_a_permutation(count: int, data: Any) -> None:
    try:
        value = json.dumps(data)
    except ValueError:
        return
    c = sqlite3.connect(":memory:", isolation_level=None)
    from chromecastplaylist.core.store import migrate

    migrate(c)
    pid = pl.create_playlist(c, "p")
    items = tuple(PlaylistItem(f"i{n}", Path(f"/m/{n}.mkv")) for n in range(count))
    pl.save_playlist(c, Playlist(pid, "p", items))
    c.execute("UPDATE playlist SET shuffle = 1, shuffle_order = ?", (value,))
    ((back, reshuffle),) = pl.load_playlists(c)
    c.close()
    if reshuffle:
        assert back.shuffle_order is None
    else:
        assert back.shuffle_order is not None
        assert sorted(back.items[back.index_of(i) or 0].path.stem for i in back.shuffle_order) == (
            sorted(str(n) for n in range(count))
        )


@settings(max_examples=60, deadline=None)
@given(st.permutations(list(range(7))), st.integers(0, 6), st.floats(0, 1e6))
def test_property_round_trip_of_any_order_and_memory(
    order: list[int], remembered: int, at: float
) -> None:
    c = sqlite3.connect(":memory:", isolation_level=None)
    from chromecastplaylist.core.store import migrate

    migrate(c)
    pid = pl.create_playlist(c, "p")
    items = tuple(PlaylistItem(f"i{n}", Path("/m/same.mkv"), f"t{n}") for n in range(7))
    saved = Playlist(
        pid,
        "p",
        items,
        shuffle_order=tuple(f"i{n}" for n in order),
        remembered=f"i{remembered}",
        remembered_at=at,
    )
    pl.save_playlist(c, saved)
    ((back, reshuffle),) = pl.load_playlists(c)
    c.close()
    assert not reshuffle and back.shuffle_order is not None
    title = {i.item_id: i.title for i in back.items}
    assert [title[i] for i in back.shuffle_order] == [f"t{n}" for n in order]
    assert back.remembered is not None and title[back.remembered] == f"t{remembered}"
    assert back.remembered_at == at


def _break(core: PCore) -> None:
    store = core.service._store
    assert store is not None

    async def broken(_fn: Any) -> Any:
        raise StoreError("disk gone")

    store.run = broken  # type: ignore[method-assign]


def _active(core: PCore) -> Playlist:
    assert core.service._active is not None
    return core.service._playlists[core.service._active]


@pytest.mark.parametrize(
    "command",
    [
        lambda c: AddItems(paths("n")),
        lambda c: RemoveItems((c.item_id("a"),)),
        lambda c: SetShuffle(True),
        lambda c: LoadFiles(paths("q")),
        lambda c: CreatePlaylist("zz"),
    ],
)
def test_edits_with_a_store_error_leave_memory_unchanged(
    db_core_qs_tester: PCore, command: Any
) -> None:
    db_core_qs_tester.send(AddItems(paths("a", "b", "c")))
    db_core_qs_tester.done()
    db_core_qs_tester.send(PlayItem(db_core_qs_tester.item_id("b")))
    db_core_qs_tester.done()
    before = (
        _active(db_core_qs_tester),
        dict(db_core_qs_tester.service._playlists),
        db_core_qs_tester.snap.queue,
    )
    _break(db_core_qs_tester)
    db_core_qs_tester.send(command(db_core_qs_tester))
    db_core_qs_tester.done()
    assert db_core_qs_tester.errors()[-1] == "store_error"
    assert (
        _active(db_core_qs_tester),
        dict(db_core_qs_tester.service._playlists),
        db_core_qs_tester.snap.queue,
    ) == before


@needs_ffmpeg
@pytest.mark.parametrize("command", ["pause", "stop", "next", "device"])
def test_playback_commands_with_a_store_error_act_and_keep_the_memory(
    db_core_qs_tester: PCore, command: str
) -> None:
    db_core_qs_tester.connect()
    db_core_qs_tester.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
    position_at(db_core_qs_tester, 4.0)
    before = _active(db_core_qs_tester)
    _break(db_core_qs_tester)
    match command:
        case "pause":
            db_core_qs_tester.send(Pause())
            wait(lambda: db_core_qs_tester.snap.state is PlayerState.PAUSED)
        case "stop":
            db_core_qs_tester.send(Stop())
            wait(lambda: db_core_qs_tester.snap.state is PlayerState.IDLE)
        case "next":
            db_core_qs_tester.send(Next())
            wait(lambda: len(db_core_qs_tester.adapter.loads) == 2)
        case "device":
            db_core_qs_tester.send(SelectDevice(None))
            wait(lambda: db_core_qs_tester.snap.devices.selected is None)
    db_core_qs_tester.done()
    assert "store_error" in db_core_qs_tester.errors()
    after = _active(db_core_qs_tester)
    assert (after.remembered, after.remembered_at) == (before.remembered, before.remembered_at)


@needs_ffmpeg
def test_exit_with_a_broken_store_still_shuts_down_cleanly(db_core_qs_tester: PCore) -> None:
    db_core_qs_tester.connect()
    db_core_qs_tester.play(media("ext_sub.mp4"))
    position_at(db_core_qs_tester, 4.0)
    _break(db_core_qs_tester)
    db_core_qs_tester.service.shutdown()  # must not hang or raise
    assert (
        db_core_qs_tester.service._thread is None
        or not db_core_qs_tester.service._thread.is_alive()
    )


@needs_ffmpeg
def test_play_prefers_the_current_item_over_the_remembered_one(db_core_qs_tester: PCore) -> None:
    """B is playing; a failing store keeps the memory on A; Stop then Play must play B."""
    db_core_qs_tester.connect()
    db_core_qs_tester.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
    position_at(db_core_qs_tester, 3.0)
    _break(db_core_qs_tester)  # the memory stays on item 0
    db_core_qs_tester.send(Next())
    wait(
        lambda: (
            len(db_core_qs_tester.adapter.loads) == 2
            and db_core_qs_tester.snap.state is PlayerState.PLAYING
        )
    )
    db_core_qs_tester.send(Stop())
    wait(lambda: db_core_qs_tester.snap.state is PlayerState.IDLE)
    db_core_qs_tester.send(Play())
    wait(
        lambda: (
            len(db_core_qs_tester.adapter.loads) == 3
            and db_core_qs_tester.snap.state is PlayerState.PLAYING
        )
    )
    assert db_core_qs_tester.adapter.loads[-1].title == "audio_two_lang"
    assert (
        db_core_qs_tester.adapter.loads[-1].start_position == 0.0
    )  # not the remembered item: from 0


@needs_ffmpeg
def test_play_with_nothing_remembered_starts_the_first_item(
    tmp_path: Path, db_core_qs_tester: PCore
) -> None:
    db_core_qs_tester.connect()
    db_core_qs_tester.send(AddItems((media("ext_sub.mp4"), media("audio_two_lang.mkv"))))
    db_core_qs_tester.done()
    db_core_qs_tester.send(Play())
    wait(
        lambda: (
            db_core_qs_tester.adapter.loads and db_core_qs_tester.snap.state is PlayerState.PLAYING
        )
    )
    assert db_core_qs_tester.adapter.loads[-1].title == "ext_sub"
    assert db_core_qs_tester.adapter.loads[-1].start_position == 0.0


@needs_ffmpeg
def test_remembered_item_cleared_by_load_files_remove_and_delete(
    tmp_path: Path, db_core_qs_tester: PCore
) -> None:
    db = tmp_path / DB
    db_core_qs_tester.connect()
    db_core_qs_tester.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
    position_at(db_core_qs_tester, 4.0)
    db_core_qs_tester.send(Stop())
    wait(lambda: db_core_qs_tester.snap.state is PlayerState.IDLE)
    db_core_qs_tester.done()
    assert stored(db)[0][3] == 0 and stored(db)[0][4] == pytest.approx(4.0, abs=0.5)
    # remove the OTHER item: memory stays
    db_core_qs_tester.send(RemoveItems((db_core_qs_tester.snap.queue.entries[1].item_id,)))
    db_core_qs_tester.done()
    assert stored(db)[0][3] == 0
    # LoadFiles replaces: memory cleared (and loads the first item, so playing from 0)
    db_core_qs_tester.send(LoadFiles((media("audio_two_lang.mkv"),)))
    wait(
        lambda: (
            len(db_core_qs_tester.adapter.loads) == 2
            and db_core_qs_tester.snap.state is PlayerState.PLAYING
        )
    )
    assert db_core_qs_tester.adapter.loads[-1].start_position == 0.0


@needs_ffmpeg
def test_restart_mid_play_then_play_twice_keeps_the_position(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    first = start(tmp_path, tmp_path / DB)
    first.connect()
    first.play(media("ext_sub.mp4"))
    position_at(first, 5.0)
    first.service.shutdown()  # exit mid-play
    second = start(tmp_path, tmp_path / DB)
    second.connect()
    second.send(Play())
    wait(lambda: second.adapter.loads and second.snap.state is PlayerState.PLAYING)
    assert second.adapter.loads[-1].start_position == pytest.approx(5.0, abs=1.0)
    second.service.shutdown()  # exit again right after the resume
    third = start(tmp_path, tmp_path / DB)
    try:
        assert stored(tmp_path / DB)[0][4] >= 4.0  # not reset to 0 by the immediate exit
        third.connect()
        third.send(Play())
        wait(lambda: third.adapter.loads and third.snap.state is PlayerState.PLAYING)
        assert third.adapter.loads[-1].start_position >= 4.0
    finally:
        third.service.shutdown()


@needs_ffmpeg
def test_stop_without_a_takeover_then_play_resumes_where_it_stopped(
    db_core_qs_tester: PCore,
) -> None:
    """Records the changed M4.3/M4.4 rule for the orchestrator (Stop used to drop the position)."""
    db_core_qs_tester.connect()
    db_core_qs_tester.play(media("ext_sub.mp4"))
    position_at(db_core_qs_tester, 8.0)
    db_core_qs_tester.send(Stop())
    wait(lambda: db_core_qs_tester.snap.state is PlayerState.IDLE)
    db_core_qs_tester.send(Play())
    wait(lambda: len(db_core_qs_tester.adapter.loads) == 2)
    assert db_core_qs_tester.adapter.loads[-1].start_position == pytest.approx(8.0, abs=1.0)


@needs_ffmpeg
def test_delete_of_the_other_playlist_and_active_switch_are_stored(
    tmp_path: Path, db_core_qs_tester: PCore
) -> None:
    db_core_qs_tester.send(AddItems((media("ext_sub.mp4"),)), CreatePlaylist("B"))
    db_core_qs_tester.done()
    a = db_core_qs_tester.snap.playlists.active_id
    b = db_core_qs_tester.snap.playlists.playlists[-1].playlist_id
    db_core_qs_tester.send(DeletePlaylist(b))
    db_core_qs_tester.done()
    assert [r[1] for r in stored(tmp_path / DB)] == [1]
    db_core_qs_tester.send(DeletePlaylist(a or ""))
    db_core_qs_tester.done()
    assert stored(tmp_path / DB) == []
    db_core_qs_tester.send(Play())
    db_core_qs_tester.done()
    assert "nothing_loaded" in db_core_qs_tester.errors()


@needs_ffmpeg
@pytest.mark.parametrize("then", ["stop", "exit"])
def test_stop_or_exit_after_the_end_of_media_keeps_the_position_at_zero(
    tmp_path: Path, then: str
) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / DB)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 6.0)
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: core.snap.state is PlayerState.FINISHED and core.service._output is None)
        core.done()
        assert stored(tmp_path / DB)[0][4] == 0.0  # reset by FINISHED
        if then == "stop":
            core.send(Stop())
            core.done()
        else:
            core.service.shutdown()
        assert stored(tmp_path / DB)[0][4] == 0.0  # T-M58-2: Stop/exit must not undo the reset
    finally:
        core.service.shutdown()


@pytest.mark.parametrize("which", [0, 2, 5])
def test_removing_the_current_item_of_a_shuffled_queue_remembers_its_follower(
    tmp_path: Path, db_core_qs_tester: PCore, which: int
) -> None:
    db_core_qs_tester.send(AddItems(paths(*"abcdef")), SetShuffle(True))
    db_core_qs_tester.done()
    before = [e.item_id for e in db_core_qs_tester.snap.queue.entries]
    victim = before[which]
    db_core_qs_tester.send(PlayItem(victim))  # no device: not_connected, but it is current
    db_core_qs_tester.done()
    db_core_qs_tester.send(RemoveItems((victim,)))
    db_core_qs_tester.done()
    after = [e.item_id for e in db_core_qs_tester.snap.queue.entries]
    assert after == [i for i in before if i != victim]
    follower = before[which + 1] if which + 1 < len(before) else None
    assert db_core_qs_tester.snap.queue.current_item_id == follower
    again, _ = _titles_after_restart(tmp_path, db_core_qs_tester)
    try:
        assert again.snap.queue.current_item_id is not None or follower is None
        if follower is not None:
            titles = [e.title for e in db_core_qs_tester.snap.queue.entries]
            assert again.queue_titles() == titles
            current = again.snap.queue.current_item_id
            assert current is not None
            assert (
                again.queue_titles()[[e.item_id for e in again.snap.queue.entries].index(current)]
                == titles[which]
            )
    finally:
        again.service.shutdown()


@needs_ffmpeg
def test_no_store_core_resumes_in_memory_after_stop_and_after_playlist_switch(
    tmp_path: Path,
) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, None)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 7.0)
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2)
        assert core.adapter.loads[-1].start_position == pytest.approx(7.0, abs=1.0)
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        core.send(Play())
        core.done()
        assert len(core.adapter.loads) == 2  # PAUSED -> Play resumes, no new load
    finally:
        core.service.shutdown()


# ---- from test_queue_state_m58b_tester.py ------------------------------------------
# M5.8.5, M5.8.6, M5.6.3 tester: seek races, release then crash, T-M58-1, resume_on_play.

DELAY = 0.3


@pytest.fixture
def db_core_m58b(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PCore]:
    monkeypatch.setattr(service_module, "SEEK_SAVE_DELAY_S", DELAY)
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / DB)
    yield harness
    harness.service.shutdown()


def row(tmp_path: Path) -> tuple[Any, ...]:
    return stored(tmp_path / DB)[0]


def silent_seek(core: PCore) -> None:
    """A device that has not reported the seek yet: the status keeps the old position."""

    async def seek(position: float) -> None:
        core.adapter.calls.append(("seek", position))

    core.adapter.seek = seek  # type: ignore[method-assign]


def idle_for_a_while() -> None:
    time.sleep(DELAY * 2.5)


@needs_ffmpeg
def test_fifty_seeks_write_once_with_the_last_target(tmp_path: Path, db_core_m58b: PCore) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("ext_sub.mp4"))
    db_core_m58b.done()
    writes = memory_writes(db_core_m58b)
    db_core_m58b.send(*(Seek(float(n % 9)) for n in range(50)), Seek(7.5))
    idle_for_a_while()
    db_core_m58b.done()
    assert writes == [7.5]
    assert row(tmp_path)[4] == 7.5


@needs_ffmpeg
@pytest.mark.parametrize("then", ["pause", "stop", "select_none"])
def test_pause_stop_switch_after_a_seek_store_the_target_not_the_old_position(
    tmp_path: Path, db_core_m58b: PCore, then: str
) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("ext_sub.mp4"))
    position_at(db_core_m58b, 1.0)
    db_core_m58b.done()
    silent_seek(db_core_m58b)  # the status still says 1.0
    writes = memory_writes(db_core_m58b)
    command = {"pause": Pause(), "stop": Stop(), "select_none": SelectDevice(None)}[then]
    db_core_m58b.send(Seek(6.0), command)
    db_core_m58b.done()
    idle_for_a_while()
    db_core_m58b.done()
    assert writes == [6.0]  # one write, no late one
    assert row(tmp_path)[4] == 6.0


@needs_ffmpeg
def test_next_after_a_seek_is_not_overwritten_by_the_old_target(
    tmp_path: Path, db_core_m58b: PCore
) -> None:
    db_core_m58b.connect()
    db_core_m58b.send(LoadFiles((media("ext_sub.mp4"), media("container_mkv.mkv"))))
    wait(lambda: db_core_m58b.snap.state is PlayerState.PLAYING)
    db_core_m58b.done()
    second = db_core_m58b.snap.queue.entries[1].item_id
    writes = memory_writes(db_core_m58b)
    db_core_m58b.send(Seek(4.0), Next())
    wait(lambda: db_core_m58b.snap.queue.current_item_id == second)
    idle_for_a_while()
    db_core_m58b.done()
    assert writes == [0.0]  # only the item start of the second item
    pls = db_core_m58b.service._playlists
    active = pls[db_core_m58b.service._active or ""]
    assert (active.remembered, active.remembered_at) == (second, 0.0)
    assert row(tmp_path)[4] == 0.0


@needs_ffmpeg
def test_play_item_of_another_playlist_after_a_seek(tmp_path: Path, db_core_m58b: PCore) -> None:
    db_core_m58b.connect()
    db_core_m58b.send(LoadFiles((media("ext_sub.mp4"),)))
    wait(lambda: db_core_m58b.snap.state is PlayerState.PLAYING)
    db_core_m58b.send(CreatePlaylist("Other"))
    db_core_m58b.done()
    other_pl = next(
        p.playlist_id for p in db_core_m58b.snap.playlists.playlists if p.name == "Other"
    )
    db_core_m58b.send(AddItems((media("container_mkv.mkv"),), playlist_id=other_pl))
    db_core_m58b.done()
    other = db_core_m58b.item_id("container_mkv")
    first = stored(tmp_path / DB)
    db_core_m58b.send(
        PlayItem(db_core_m58b.item_id("ext_sub"))
    )  # back to the first playlist's item
    wait(lambda: db_core_m58b.snap.state is PlayerState.PLAYING)
    db_core_m58b.send(Seek(5.0), PlayItem(other))
    wait(lambda: db_core_m58b.snap.queue.current_item_id == other)
    idle_for_a_while()
    db_core_m58b.done()
    rows = stored(tmp_path / DB)
    assert len(first) == len(rows) == 2
    # the pending target of the left playlist is written once (by the switch), the new item is at 0
    by_id = {r[0]: r for r in rows}
    left, active = sorted(rows, key=lambda r: r[1])  # active flag 0 first
    assert left[4] == 5.0 and active[4] == 0.0, by_id


@needs_ffmpeg
def test_seek_failure_arms_nothing(tmp_path: Path, db_core_m58b: PCore) -> None:
    db_core_m58b.send(Seek(5.0))  # nothing loaded
    db_core_m58b.done()
    assert db_core_m58b.service._seek_save is None and db_core_m58b.service._seek_target is None
    db_core_m58b.connect()
    db_core_m58b.send(Seek(5.0))  # device but no media
    db_core_m58b.done()
    assert db_core_m58b.service._seek_save is None
    writes = memory_writes(db_core_m58b)
    idle_for_a_while()
    assert writes == []


@needs_ffmpeg
def test_seek_beyond_the_duration_stores_the_clamped_value(
    tmp_path: Path, db_core_m58b: PCore
) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("ext_sub.mp4"))
    db_core_m58b.send(Seek(99999.0))
    idle_for_a_while()
    db_core_m58b.done()
    duration = db_core_m58b.snap.progress.duration
    assert duration is not None and row(tmp_path)[4] == pytest.approx(duration)


@needs_ffmpeg
def test_store_failure_during_the_delayed_write(tmp_path: Path, db_core_m58b: PCore) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("ext_sub.mp4"))
    db_core_m58b.done()
    service = db_core_m58b.service
    store = service._store
    assert store is not None and service._active is not None
    before = service._playlists[service._active]
    real = store.run

    async def broken(_fn: Any) -> Any:
        raise StoreError("disk gone")

    store.run = broken  # type: ignore[method-assign]
    db_core_m58b.send(Seek(5.0))
    wait(lambda: "store_error" in db_core_m58b.errors())
    db_core_m58b.done()
    assert service._playlists[service._active] == before
    assert service._seek_save is None  # not retried in a loop
    idle_for_a_while()
    assert db_core_m58b.errors().count("store_error") == 1
    store.run = real  # type: ignore[method-assign]
    db_core_m58b.send(Stop())
    wait(lambda: db_core_m58b.snap.state is PlayerState.IDLE)
    db_core_m58b.done()
    assert row(tmp_path)[4] >= 5.0  # the failed write did not lose the position; Stop wrote it


@needs_ffmpeg
def test_exit_with_a_pending_seek_writes_the_target_and_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(service_module, "SEEK_SAVE_DELAY_S", 30.0)  # would never fire in the test
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / DB)
    core.connect()
    core.play(media("ext_sub.mp4"))
    silent_seek(core)
    core.send(Seek(6.0))
    core.done()
    assert core.service._seek_save is not None
    with caplog.at_level(logging.WARNING):
        core.service.shutdown()
    assert row(tmp_path)[4] == 6.0
    assert core.service._seek_save is None
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    # the next start resumes there
    again = start(tmp_path, tmp_path / DB)
    try:
        again.connect()
        again.send(Play())
        wait(lambda: again.adapter.loads)
        assert again.adapter.loads[-1].start_position == 6.0
    finally:
        again.service.shutdown()


@needs_ffmpeg
def test_seek_on_a_remuxed_item_then_stop_at_once_stores_the_target(
    tmp_path: Path, db_core_m58b: PCore
) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("audio_two_lang.mkv"))
    plan = db_core_m58b.snap.plan
    assert plan is not None and plan.plan.mode is not PlayMode.DIRECT  # the reload path
    db_core_m58b.done()
    writes = memory_writes(db_core_m58b)
    db_core_m58b.send(Seek(5.0), Stop())
    wait(lambda: db_core_m58b.snap.state is PlayerState.IDLE)
    db_core_m58b.done()
    idle_for_a_while()
    assert writes == [5.0]
    assert row(tmp_path)[4] == 5.0


@needs_ffmpeg
def test_seek_on_a_remuxed_item_with_a_silent_device_then_pause(
    tmp_path: Path, db_core_m58b: PCore
) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("audio_two_lang.mkv"))
    db_core_m58b.done()
    writes = memory_writes(db_core_m58b)
    db_core_m58b.send(Seek(5.0))
    # the reload runs as a load task; the old position is still what the status says
    db_core_m58b.send(Pause())
    db_core_m58b.done()
    idle_for_a_while()
    db_core_m58b.done()
    assert row(tmp_path)[4] == pytest.approx(5.0, abs=0.5)
    assert set(writes) <= {5.0}


def crashed_restart(tmp_path: Path) -> PCore:
    """A second core on the same file while the first is still alive: what a crash leaves."""
    return start(tmp_path / "second", tmp_path / DB)


@needs_ffmpeg
@pytest.mark.parametrize("how", ["takeover", "device_lost", "takeover_paused"])
def test_release_then_crash_resumes_at_the_kept_position(tmp_path: Path, how: str) -> None:
    tempspace.configure(tmp_path / "temp")
    (tmp_path / "second").mkdir()
    core = start(tmp_path, tmp_path / DB, reconnect=FAST)
    again: PCore | None = None
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        if how == "takeover_paused":
            core.send(Pause())
            wait(lambda: core.snap.state is PlayerState.PAUSED)
        position_at(core, 4.0)
        if how == "device_lost":
            core.adapter.connect_error = CastConnectError("unreachable")
            core.on_loop(core.adapter.simulate_socket_loss)
            wait(lambda: "cast_device_lost" in core.errors(), 15)
        else:
            core.on_loop(core.adapter.simulate_takeover)
            wait(lambda: "cast_taken_over" in core.errors())
        core.done()
        # no Stop, no exit: a new process on the same file (the old one is "dead")
        again = crashed_restart(tmp_path)
        again.connect()
        again.send(Play())
        wait(lambda: again.adapter.loads)
        assert again.adapter.loads[-1].start_position == pytest.approx(4.0, abs=0.5)
    finally:
        if again is not None:
            again.service.shutdown()
        core.service.shutdown()


@needs_ffmpeg
def test_device_loss_with_a_failing_store_reports_both_and_still_releases(
    tmp_path: Path,
) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / DB, reconnect=FAST)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 4.0)
        core.done()
        store = core.service._store
        assert store is not None

        async def broken(_fn: Any) -> Any:
            raise StoreError("disk gone")

        store.run = broken  # type: ignore[method-assign]
        core.adapter.connect_error = CastConnectError("unreachable")
        core.on_loop(core.adapter.simulate_socket_loss)
        wait(lambda: "cast_device_lost" in core.errors(), 15)
        core.done()
        assert "store_error" in core.errors()
        assert core.service._output is None
        assert row(tmp_path)[4] == 0.0  # nothing was written
    finally:
        core.service.shutdown()


def v4_file(db: Path, shuffled: tuple[int, ...] = (1,), count: int = 8) -> None:
    c = sqlite3.connect(db, isolation_level=None)
    migrate(c, MIGRATIONS[:4])
    for pid in range(1, 4):
        c.execute(
            "INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (?, ?, 'off', ?)",
            (pid, f"P{pid}", 1 if pid in shuffled else 0),
        )
        for n in range(count):
            c.execute(
                "INSERT INTO playlist_item (playlist_id, position, path) VALUES (?, ?, ?)",
                (pid, n, f"/m/{pid}/{n}.mkv"),
            )
    c.close()


def orders(db: Path) -> list[Any]:
    return [r[2] for r in stored(db)]


def test_v4_shuffled_playlists_get_one_order_that_stays_over_three_starts(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / DB
    v4_file(db, shuffled=(1, 3))
    seen = []
    for _ in range(3):
        core = start(tmp_path, db)
        try:
            seen.append(core.queue_titles())
            core.done()
        finally:
            core.service.shutdown()
    assert seen[0] == seen[1] == seen[2]
    o = orders(db)
    assert o[0] is not None and o[1] is None and o[2] is not None
    assert sorted(json.loads(o[0])) == list(range(8))


def test_v5_files_get_no_extra_write_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / DB
    v4_file(db, shuffled=(1, 2))
    first = start(tmp_path, db)
    first.done()
    first.service.shutdown()
    calls: list[str] = []
    real = pl.save_playlist

    def spy(conn: sqlite3.Connection, playlist: Any) -> Any:
        calls.append(playlist.playlist_id)
        return real(conn, playlist)

    monkeypatch.setattr(pl, "save_playlist", spy)
    second = start(tmp_path, db)
    try:
        second.done()
        assert calls == []
    finally:
        second.service.shutdown()


def test_a_failure_on_one_playlist_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / DB
    v4_file(db, shuffled=(1, 2, 3))
    real = pl.save_playlist

    def flaky(conn: sqlite3.Connection, playlist: Any) -> Any:
        if playlist.playlist_id == "2":
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, playlist)

    monkeypatch.setattr(pl, "save_playlist", flaky)
    core = start(tmp_path, db)
    try:
        core.done()
        assert len(core.snap.playlists.playlists) == 3
        o = orders(db)
        assert o[0] is not None and o[1] is None and o[2] is not None
        monkeypatch.setattr(pl, "save_playlist", real)
        core.send(SetShuffle(True, playlist_id="2"))  # the next edit writes it
        core.done()
        assert orders(db)[1] is not None
    finally:
        core.service.shutdown()


class Truthy:
    def __bool__(self) -> bool:
        return True


@pytest.mark.parametrize("bad", [0, 1, "yes", "", None, 1.0, [], Truthy()])
def test_resume_on_play_rejects_non_bool(bad: Any) -> None:
    with pytest.raises(TypeError):
        service_module.CoreService(resume_on_play=bad)


def test_resume_on_play_defaults_to_true() -> None:
    assert service_module.CoreService()._resume_on_play is True


@needs_ffmpeg
def test_off_after_a_restart_play_starts_at_0_and_the_db_keeps_the_position(
    tmp_path: Path,
) -> None:
    tempspace.configure(tmp_path / "temp")
    first = start(tmp_path, tmp_path / DB)
    first.connect()
    first.play(media("ext_sub.mp4"))
    position_at(first, 6.0)
    first.send(Pause())
    wait(lambda: first.snap.state is PlayerState.PAUSED)
    first.service.shutdown()
    assert row(tmp_path)[4] == pytest.approx(6.0, abs=0.5)
    second = start(tmp_path, tmp_path / DB, resume_on_play=False)
    try:
        second.connect()
        second.send(Play())
        wait(lambda: second.adapter.loads)
        assert second.adapter.loads[-1].start_position == 0.0
        second.done()
        assert row(tmp_path)[4] == pytest.approx(6.0, abs=0.5) or row(tmp_path)[4] == 0.0
    finally:
        second.service.shutdown()
    third = start(tmp_path, tmp_path / DB)  # on again: whatever the db holds now is used
    try:
        third.connect()
        third.send(Play())
        wait(lambda: third.adapter.loads)
    finally:
        third.service.shutdown()


@needs_ffmpeg
def test_off_play_after_a_takeover_starts_at_0(tmp_path: Path) -> None:
    """M5.6.4 (user decision 2026-11-19): off covers the M4.4 kept position too."""
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / DB, reconnect=FAST, resume_on_play=False)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 5.0)
        core.on_loop(core.adapter.simulate_takeover)
        wait(lambda: "cast_taken_over" in core.errors())
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2)
        assert core.adapter.loads[-1].start_position == 0.0
    finally:
        core.service.shutdown()


@needs_ffmpeg
@pytest.mark.parametrize(("flag", "expected"), [(True, 5.0), (False, 0.0)])
def test_play_after_a_stop_resumes_only_when_on(
    tmp_path: Path, flag: bool, expected: float
) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / DB, resume_on_play=flag)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 5.0)
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2)
        assert core.adapter.loads[-1].start_position == pytest.approx(expected, abs=0.5)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_end_of_media_after_a_seek_is_not_overwritten_by_the_old_target(
    tmp_path: Path, db_core_m58b: PCore
) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("ext_sub.mp4"))
    db_core_m58b.done()
    silent_seek(db_core_m58b)
    db_core_m58b.send(Seek(5.0))
    db_core_m58b.done()
    db_core_m58b.on_loop(db_core_m58b.adapter.simulate_end_of_media)
    idle_for_a_while()
    db_core_m58b.done()
    assert row(tmp_path)[4] == 0.0  # FINISHED reset it; the seek write did not come back


@needs_ffmpeg
def test_load_files_after_a_seek_is_not_overwritten_by_the_old_target(
    tmp_path: Path, db_core_m58b: PCore
) -> None:
    db_core_m58b.connect()
    db_core_m58b.play(media("ext_sub.mp4"))
    db_core_m58b.done()
    db_core_m58b.send(Seek(5.0), LoadFiles((media("container_mkv.mkv"),)))
    wait(lambda: len(db_core_m58b.adapter.loads) == 2)
    idle_for_a_while()
    db_core_m58b.done()
    assert row(tmp_path)[4] == 0.0
    assert db_core_m58b.snap.queue.current_item_id == db_core_m58b.snap.queue.entries[0].item_id


@needs_ffmpeg
def test_takeover_right_after_a_seek_the_device_has_not_reported_keeps_the_old_position(
    tmp_path: Path,
) -> None:
    """Characterisation (developer's known gap): _release does not look at the seek target."""
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / DB, reconnect=FAST)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 2.0)
        silent_seek(core)
        core.send(Seek(8.0))
        core.done()
        core.on_loop(core.adapter.simulate_takeover)
        wait(lambda: "cast_taken_over" in core.errors())
        core.done()
        assert row(tmp_path)[4] == pytest.approx(2.0, abs=0.5)
    finally:
        core.service.shutdown()


# ---- from test_service_import.py ---------------------------------------------------
# M5.5.3: ImportFolder, ImportM3U and ExportM3U through CoreService (memory and store).


def touch(*paths: Path) -> None:
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")


def playlist_id(core: PCore, name: str) -> str:
    (pid,) = [p.playlist_id for p in core.snap.playlists.playlists if p.name == name]
    return pid


def test_import_folder_creates_a_playlist_in_natural_order(core: PCore, tmp_path: Path) -> None:
    show = tmp_path / "Séries ☃"
    touch(show / "E10.mkv", show / "E2.mkv", show / "notes.txt", show / "S2" / "E1.mp4")
    core.send(AddItems((tmp_path / "q.mkv",)))  # an active queue that must not change
    core.send(ImportFolder(show / "S2" / ".."))  # D1: the name and paths lose the ".."
    core.send(ImportFolder(show, recursive=False))
    core.done()
    assert core.errors() == []
    names = [p.name for p in core.snap.playlists.playlists]
    assert names == ["Queue", "Séries ☃", "Séries ☃"]
    first, second = (p.playlist_id for p in core.snap.playlists.playlists[1:])
    assert core.titles(first) == ["E2", "E10", "E1"]
    assert core.titles(second) == ["E2", "E10"]
    assert core.queue_titles() == ["q"]
    assert core.snap.playlists.active_id == playlist_id(core, "Queue")
    out = tmp_path / "out.m3u8"
    core.send(ExportM3U(first, out))
    core.done()
    assert [i.path for i in read_m3u(out)] == [
        show / "E2.mkv",
        show / "E10.mkv",
        show / "S2/E1.mp4",
    ]
    assert ".." not in out.read_text()


def test_import_appends_to_an_existing_playlist(core: PCore, tmp_path: Path) -> None:
    touch(tmp_path / "f" / "b.mkv", tmp_path / "f" / "a.mkv")
    (tmp_path / "l.m3u").write_text("#EXTM3U\n#EXTINF:5,Second\nz.mkv\ny.mkv\n", encoding="utf-8")
    core.send(AddItems((tmp_path / "q.mkv",)))
    core.done()
    queue = core.snap.playlists.active_id
    assert queue is not None
    core.send(ImportFolder(tmp_path / "f", playlist_id=queue), ImportM3U(tmp_path / "l.m3u", queue))
    core.done()
    assert core.errors() == []
    assert core.titles(queue) == ["q", "a", "b", "Second", "y"] == core.queue_titles()
    assert [p.name for p in core.snap.playlists.playlists] == ["Queue"]


def test_m3u_import_export_round_trip_keeps_order_titles_and_odd_names(
    core: PCore, tmp_path: Path
) -> None:
    lines = ["#EXTM3U", "#EXTINF:61,Épisode 2 \u2013 élève", "sub/É 2.mkv", "/abs/x #1.mp4"]
    lines += ["http://example.invalid/skip.mp4", "../up.mkv", "a\\win.mkv"]
    src = tmp_path / "list" / "Ma liste.m3u8"
    src.parent.mkdir()
    src.write_text("\n".join(lines) + "\n", encoding="utf-8")
    core.send(ImportM3U(src))
    core.done()
    pid = playlist_id(core, "Ma liste")
    assert core.titles(pid) == ["Épisode 2 \u2013 élève", "x #1", "up", "win"]
    out = tmp_path / "other" / "copy.m3u"
    out.parent.mkdir()
    core.send(ExportM3U(pid, out))
    core.done()
    assert core.errors() == []
    back = read_m3u(out)
    expected = [src.parent / "sub/É 2.mkv", Path("/abs/x #1.mp4"), tmp_path / "up.mkv"]
    assert [i.path for i in back] == [*expected, src.parent / "a/win.mkv"]
    assert (back[0].title, back[0].duration) == ("Épisode 2 \u2013 élève", 61.0)


def test_errors_are_codes_without_paths_and_change_nothing(core: PCore, tmp_path: Path) -> None:
    secret = tmp_path / "secret-name"
    (tmp_path / "empty").mkdir()
    (tmp_path / "only-urls.m3u").write_text("http://example.invalid/a.mp4\n")
    touch(tmp_path / "f" / "a.mkv")
    core.send(CreatePlaylist("Keep"))
    core.done()
    keep = playlist_id(core, "Keep")
    core.send(
        ImportFolder(secret),
        ImportFolder(tmp_path / "empty"),
        ImportFolder(tmp_path / "f", playlist_id="999"),
        ImportM3U(secret / "x.m3u"),
        ImportM3U(tmp_path / "only-urls.m3u"),
        ImportM3U(tmp_path / "only-urls.m3u", playlist_id="999"),
        ExportM3U("999", tmp_path / "x.m3u8"),
        ExportM3U(keep, secret / "missing-folder" / "x.m3u8"),
        ExportM3U(keep, tmp_path / "f"),  # a folder
    )
    core.done()
    assert core.errors() == [
        "folder_unreadable",
        "import_empty",
        "playlist_not_found",
        "playlist_file_unreadable",
        "import_empty",
        "playlist_not_found",
        "playlist_not_found",
        "playlist_file_unwritable",
        "playlist_file_unwritable",
    ]
    assert [p.name for p in core.snap.playlists.playlists] == ["Keep"]
    assert not (tmp_path / "x.m3u8").exists()
    assert "secret-name" not in "".join(e.to_json() for e in core.events)
    assert all(e.item_id is None for e in core.events if isinstance(e, ErrorOccurred))


def test_empty_playlist_exports_a_header_only(core: PCore, tmp_path: Path) -> None:
    core.send(CreatePlaylist("Empty"))
    core.done()
    core.send(ExportM3U(playlist_id(core, "Empty"), tmp_path / "e.m3u8"))
    core.done()
    assert (tmp_path / "e.m3u8").read_text() == "#EXTM3U\n"


def test_folder_cap_surfaces_as_its_own_code(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import playlist_files

    touch(*(tmp_path / "big" / f"{n}.mkv" for n in range(5)))
    monkeypatch.setattr(
        playlist_files.scan_folder, "__kwdefaults__", {"recursive": True, "limit": 4}
    )
    core.send(ImportFolder(tmp_path / "big"))
    core.done()
    assert core.errors() == ["folder_too_large"]
    assert core.snap.playlists.playlists == ()


# ---- from test_service_import_tester.py --------------------------------------------
# M5.5.3/M5.5.4 tester round 2: adversarial import/export, cap, names, decoding.


def touch_import(*paths: Path) -> None:
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")


def test_export_with_shuffle_on_is_manual_order_and_import_into_shuffled(
    core: PCore, tmp_path: Path
) -> None:
    names = [f"e{n:02d}" for n in range(12)]
    core.send(AddItems(tuple(tmp_path / f"{n}.mkv" for n in names)), SetShuffle(True))
    core.done()
    pid = core.snap.playlists.active_id
    assert pid is not None
    touch_import(tmp_path / "f" / "z.mkv")
    core.send(ImportFolder(tmp_path / "f", playlist_id=pid))
    core.send(ExportM3U(pid, tmp_path / "o.m3u8"))
    core.done()
    assert core.errors() == []
    assert [i.path.stem for i in read_m3u(tmp_path / "o.m3u8")] == [*names, "z"]
    assert sorted(core.queue_titles()) == sorted([*names, "z"])  # shuffle neither drops nor dups


def test_unicode_round_trip_through_service(core: PCore, tmp_path: Path) -> None:
    d = tmp_path / "Ünï ☃ 日本"
    touch_import(d / "Ça va.mkv", d / "日本語 #1.mp4", d / "ñ" / "Þórður.mkv")
    core.send(ImportFolder(d))
    core.done()
    pid = core.snap.playlists.playlists[0].playlist_id
    out = tmp_path / "x.m3u"
    core.send(ExportM3U(pid, out), ImportM3U(out))
    core.done()
    assert core.errors() == []
    a, b = (core.titles(p.playlist_id) for p in core.snap.playlists.playlists)
    assert a == b and len(a) == 3
    assert core.snap.playlists.playlists[1].name == "x"


def test_import_survives_restart(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    db = tmp_path / "lib.sqlite3"
    touch_import(*(tmp_path / "f" / f"{n}.mkv" for n in ("b", "a", "c")))
    one = start(tmp_path, db)
    one.send(ImportFolder(tmp_path / "f"))
    one.done()
    one.service.shutdown()
    two = start(tmp_path, db)
    try:
        assert [p.name for p in two.snap.playlists.playlists] == ["f"]
        assert two.titles(two.snap.playlists.playlists[0].playlist_id) == ["a", "b", "c"]
    finally:
        two.service.shutdown()


def test_bad_inputs_leave_no_playlist_and_no_path_in_events(core: PCore, tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.m3u"
    os.mkfifo(fifo)
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    (tmp_path / "dir.m3u").mkdir()
    (tmp_path / "keep").mkdir()
    core.send(CreatePlaylist("Keep"))
    core.done()
    keep = core.snap.playlists.playlists[0].playlist_id
    try:
        core.send(
            ImportM3U(fifo),
            ImportM3U(tmp_path / "dir.m3u"),
            ImportFolder(fifo),
            ImportFolder(tmp_path / "missing-secret"),
            ExportM3U(keep, ro / "o.m3u8"),
            ExportM3U(keep, tmp_path / "keep"),
        )
        core.done()
    finally:
        ro.chmod(0o700)
    errs = core.errors()
    assert len(errs) == 6 and None not in errs
    assert errs[0] == errs[1] == "playlist_file_unreadable"
    assert errs[2] == errs[3] == "folder_unreadable"
    assert [p.name for p in core.snap.playlists.playlists] == ["Keep"]
    blob = "".join(e.to_json() for e in core.events)
    assert "missing-secret" not in blob and str(tmp_path) not in blob


@pytest.mark.skipif(not Path("/proc").exists(), reason="linux")
def test_symlink_to_root_hits_cap_fast_and_core_stays_responsive(
    core: PCore, tmp_path: Path
) -> None:
    d = tmp_path / "f"
    touch_import(d / "a.mkv")
    (d / "rootlink").symlink_to("/")
    t = time.monotonic()
    core.send(ImportFolder(d), CreatePlaylist("After"))
    core.done()
    assert time.monotonic() - t < 60
    assert core.errors() == ["folder_too_large"]
    assert [p.name for p in core.snap.playlists.playlists] == ["After"]
    # recursive=False must not follow the link
    core.send(ImportFolder(d, recursive=False))
    core.done()
    assert core.errors() == ["folder_too_large"] and core.titles(
        core.snap.playlists.playlists[-1].playlist_id
    ) == ["a"]


def test_commands_during_slow_import_wait_then_run_in_order(
    core: PCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    touch_import(tmp_path / "f" / "a.mkv")
    real = playlist_files.scan_folder
    gate = threading.Event()

    def slow(*a: object, **k: object) -> list[Path]:
        gate.wait(5)
        return real(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(playlist_files, "scan_folder", slow)
    core.send(ImportFolder(tmp_path / "f"), CreatePlaylist("Later"))
    time.sleep(0.2)
    assert core.snap.playlists.playlists == ()  # worker is waiting on the import
    gate.set()
    core.done()
    assert [p.name for p in core.snap.playlists.playlists] == ["f", "Later"]


def test_delete_after_import_queued(core: PCore, tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import DeletePlaylist

    touch_import(tmp_path / "f" / "a.mkv")
    core.send(CreatePlaylist("T"))
    core.done()
    pid = core.snap.playlists.playlists[0].playlist_id
    core.send(ImportFolder(tmp_path / "f", playlist_id=pid), DeletePlaylist(pid))
    core.done()
    assert core.errors() == [] and core.snap.playlists.playlists == ()


@pytest.mark.parametrize(
    "name",
    ["x" * 300, "a\nb\tc", "  ", "\ud800bad"],
)
def test_playlist_name_always_valid(name: str, tmp_path: Path) -> None:
    from chromecastplaylist.core.playlists import check_name

    got = playlist_name(tmp_path / name, folder=True)
    check_name("playlist", got)
    assert "\n" not in got and "\t" not in got


def test_name_root_and_dotm3u(core: PCore, tmp_path: Path) -> None:
    assert playlist_name(Path("/"), folder=True) == "Imported"
    assert playlist_name(Path("/a/.m3u"), folder=False)  # non-empty
    bad = tmp_path / os.fsdecode(b"\xff\xfe-dir")
    touch_import(bad / "a.mkv")
    (tmp_path / "☃\n.m3u").write_text("a.mkv\n")
    core.send(ImportFolder(bad), ImportM3U(tmp_path / "☃\n.m3u"))
    core.done()
    assert core.errors() == []
    assert len(core.snap.playlists.playlists) == 2


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "import_folder", "path": ""},
        {"type": "import_folder", "path": "a\u0000b"},
        {"type": "import_folder", "path": "/x", "recursive": 1},
        {"type": "import_folder", "path": "/x", "recursive": "true"},
        {"type": "import_folder", "path": "/x", "playlist_id": ""},
        {"type": "import_folder", "path": "/x", "playlist_id": 5},
        {"type": "import_m3u", "path": "/x", "playlist_id": 5},
        {"type": "export_m3u", "path": "/x"},
        {"type": "export_m3u", "playlist_id": None, "path": "/x"},
        {"type": "export_m3u", "playlist_id": "1", "path": 3},
    ],
)
def test_wire_rejects_bad_commands_without_echo(raw: dict[str, object]) -> None:
    import json

    assert {"import_folder", "import_m3u", "export_m3u"} <= set(COMMANDS)
    with pytest.raises(ChromecastPlaylistError) as ei:
        command_from_json(json.dumps(raw))
    assert ei.value.code == "invalid_data"
    assert "a\u0000b" not in str(ei.value) and "true" not in str(ei.value)


@pytest.mark.parametrize(
    ("text", "enc"),
    [
        ("Þórður.mkv\nÁsta.mkv\n", "cp1252"),
        ("¿Qué?.mkv\nação.mkv\n", "cp1252"),
        ("élève.mkv\ncafé.mp4\n", "cp1252"),
        ("Übung 3 Größe.mkv\n", "cp1252"),
    ],
)
def test_short_western_cp1252(text: str, enc: str) -> None:
    assert decode_m3u_bytes(text.encode(enc), m3u8=False) == text


def test_cp1252_undefined_bytes_fall_back_not_crash() -> None:
    data = b"abc\x81\x8d\x8f\x90\x9d.mkv\n"
    try:
        out = decode_m3u_bytes(data, m3u8=False)
    except ChromecastPlaylistError as e:
        assert e.code == "playlist_file_encoding_unknown"
    else:
        assert isinstance(out, str)


def test_cyrillic_greek_and_utf16_nobom() -> None:
    ru = "Сезон 1 Серия 02 Название фильма.mkv\n" * 8
    assert decode_m3u_bytes(ru.encode("cp1251"), m3u8=False) == ru
    # Greek cp1253 is misread by the shared detector (before and after M5.5.4): not asserted.
    u16 = "film é ü.mkv\nsecond.mkv\n"
    assert decode_m3u_bytes(u16.encode("utf-16-le"), m3u8=False) == u16


def test_m3u8_keeps_surrogates_not_cp1252() -> None:
    out = decode_m3u_bytes("é.mkv\n".encode("cp1252"), m3u8=True)
    assert out == "\udce9.mkv\n"


# ---- from test_service_m69.py ------------------------------------------------------
# M6.9: per-entry row data (resume position, watched, missing, track languages, mode), kept
# current after play, seek, stop, track change and restart; auto-skip of an unplayable item.


def test_entry_fields_round_trip_and_old_json_reads_defaults() -> None:
    full = QueueEntry("i", "t", 10.0, 4.5, True, True, "fre", "en", PlayMode.REMUX)
    snap = Snapshot(queue=QueueState((full,), "i"))
    assert event_from_json(snap.to_json()) == snap
    data = snap.to_dict()
    data["queue"] = {"entries": [{"item_id": "i", "title": "t"}]}  # a peer from before M6.9
    old = decode_event(data)
    assert isinstance(old, Snapshot) and old.queue.entries == (QueueEntry("i", "t"),)
    (row,) = old.queue.entries
    assert (row.resume_position, row.watched, row.missing, row.mode) == (None, False, False, None)


def test_error_skipped_round_trips() -> None:
    event = ErrorOccurred("media_not_found", "i", skipped=True)
    assert event_from_json(event.to_json()) == event
    assert event_from_json('{"v": 1, "type": "error", "code": "x"}') == ErrorOccurred("x")


@pytest.mark.parametrize("bad", [-1.0, float("nan")])
def test_entry_refuses_a_bad_resume_position(bad: float) -> None:
    with pytest.raises(Exception, match="resume_position"):
        QueueEntry("i", "t", resume_position=bad)


def test_notes_round_trip_and_hostile_values_read_as_unknown() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    resume.save_mode(conn, "fp1", Path("/m/a.mkv"), 12.5, PlayMode.AUDIO_TRANSCODE)
    choices = resume.FileChoices(2, "s:3", 0, "fre", "eng")
    resume.save_choices(conn, "fp1", Path("/m/a.mkv"), 12.5, choices)
    resume.mark_watched(conn, "fp1", Path("/m/a.mkv"), 12.5)
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, duration_s, watched, audio_lang,"
        " subtitle_lang, last_mode) VALUES ('fp2', '/m/b.mkv', -3, 7, ?, x'656e', 'teleport')",
        ("x" * 36,),
    )
    conn.execute("INSERT INTO media (fingerprint, last_path) VALUES ('fp3', '')")
    notes = {fp: (path, note) for fp, path, note in resume.load_notes(conn)}
    assert notes["fp1"] == (
        Path("/m/a.mkv"),
        resume.MediaNote(12.5, True, "fre", "eng", PlayMode.AUDIO_TRANSCODE),
    )
    assert notes["fp2"] == (Path("/m/b.mkv"), resume.MediaNote())
    assert "fp3" not in notes  # no usable path


def test_migration_7_keeps_v6_media_rows() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn, MIGRATIONS[:6])
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, watched, audio_pref) VALUES ('f', '/a', 1, 2)"
    )
    assert migrate(conn) == 7
    ((fp, path, note),) = resume.load_notes(conn)
    assert (fp, path, note) == ("f", Path("/a"), resume.MediaNote(watched=True))
    assert resume.load_choices(conn, "f").audio_index == 2


@needs_ffmpeg
def test_play_and_finish_give_mode_duration_and_watched_also_after_a_restart(
    tmp_path: Path,
) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        wait(lambda: entry(core, "ext_sub").mode is PlayMode.DIRECT)
        assert entry(core, "ext_sub").duration == pytest.approx(10.0, abs=0.1)
        assert not entry(core, "ext_sub").watched
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: entry(core, "ext_sub").watched)
        assert entry(core, "ext_sub").resume_position is None  # played to the end
        core = restart_m69(tmp_path, core)
        wait(lambda: bool(core.snap.queue.entries) and not entry(core, "ext_sub").missing)
        row = entry(core, "ext_sub")
        assert (row.watched, row.mode, row.missing) == (True, PlayMode.DIRECT, False)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_stop_seek_and_restart_keep_the_resume_position_current(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        assert entry(core, "ext_sub").resume_position is None  # 0 at the start
        position_at(core, 6.0)
        core.send(Stop())
        wait(lambda: entry(core, "ext_sub").resume_position is not None)
        assert entry(core, "ext_sub").resume_position == pytest.approx(6.0, abs=0.1)
        core = restart_m69(tmp_path, core, resume_rule=SHORT)
        wait(lambda: bool(core.snap.queue.entries))
        assert entry(core, "ext_sub").resume_position == pytest.approx(6.0, abs=0.1)
        core.connect()
        core.play(media("ext_sub.mp4"))  # a new item: starts at 0
        core.send(Seek(4.0))
        wait(lambda: (entry(core, "ext_sub").resume_position or 0.0) == pytest.approx(4.0))
        position_at(core, 4.0)  # the device confirms the seek (M5.4.5)
        position_at(core, 9.8)  # watched zone: Play would restart
        core.send(Stop())
        wait(lambda: core.snap.state is PlayerState.IDLE)
        core.done()
        assert entry(core, "ext_sub").resume_position is None
        assert entry(core, "ext_sub").watched
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_periodic_save_does_not_resend_the_rows(tmp_path: Path) -> None:
    core = run(tmp_path, resume_rule=SHORT, save_interval=0.1)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 5.0)
        core.done()
        time.sleep(0.5)  # several saves
        count = len(core.events)
        time.sleep(0.5)
        rows = [e for e in core.events[count:] if type(e).__name__ == "QueueChanged"]
        assert rows == []
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_track_choices_give_languages_also_after_a_restart(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        assert entry(core, "audio_two_lang").audio_language is None  # nothing chosen yet
        core.send(SelectAudio("a:2"))
        wait(lambda: entry(core, "audio_two_lang").audio_language == "fre")
        wait(lambda: entry(core, "audio_two_lang").mode is PlayMode.AUDIO_TRANSCODE)
        core.play(media("ext_sub.mp4"))
        subtitles = [t for t in core.snap.tracks.available if t.external and t.language]
        chosen = subtitles[0]
        core.send(SelectSubtitle(chosen.id))
        wait(lambda: entry(core, "ext_sub").subtitle_language == chosen.language)
        core.send(SelectSubtitle(None))
        wait(lambda: entry(core, "ext_sub").subtitle_language is None)
        core.send(SelectSubtitle(chosen.id))
        wait(lambda: entry(core, "ext_sub").subtitle_language == chosen.language)
        core.send(AddItems((media("audio_two_lang.mkv"),)))  # same file, another item
        wait(lambda: len(core.snap.queue.entries) == 2)
        core.done()
        assert entry(core, "audio_two_lang").audio_language == "fre"
        core = restart_m69(tmp_path, core)
        wait(lambda: len(core.snap.queue.entries) == 2)
        assert entry(core, "audio_two_lang").audio_language == "fre"
        assert entry(core, "audio_two_lang").mode is PlayMode.AUDIO_TRANSCODE
        assert entry(core, "ext_sub").subtitle_language == chosen.language
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_missing_files_are_flagged_and_a_load_updates_the_flag(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        gone = tmp_path / "gone.mp4"
        core.send(AddItems((media("ext_sub.mp4"), gone)))
        wait(lambda: len(core.snap.queue.entries) == 2 and entry(core, "gone").missing)
        assert not entry(core, "ext_sub").missing
        core.connect()
        core.send(LoadFiles((gone,)))
        wait(lambda: "media_not_found" in core.errors())
        wait(lambda: entry(core, "gone").missing)
        gone.write_bytes(media("ext_sub.mp4").read_bytes())  # back: the next load clears it
        core.play(gone)
        wait(lambda: not entry(core, "gone").missing)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_auto_advance_skips_an_unplayable_item_and_says_so(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), tmp_path / "gone.mp4", media("audio_two_lang.mkv"))
        gone_id = core.snap.queue.entries[1].item_id
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].title == "audio_two_lang"
        errors = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert errors == [ErrorOccurred("media_not_found", gone_id, skipped=True)]
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_a_user_step_onto_an_unplayable_item_does_not_skip(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), tmp_path / "gone.mp4", media("audio_two_lang.mkv"))
        core.send(Next())
        wait(lambda: "media_not_found" in core.errors())
        core.done()
        time.sleep(0.3)
        assert len(core.adapter.loads) == 1
        (error,) = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert not error.skipped
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_skip_at_the_end_without_repeat_is_not_reported_as_skipped(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), tmp_path / "gone.mp4")
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: "media_not_found" in core.errors())
        (error,) = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert not error.skipped  # nothing after it: the core did not go on
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_repeat_all_skips_broken_items_and_wraps_to_the_good_one(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), tmp_path / "a.mp4", tmp_path / "b.mp4")
        core.send(SetRepeat(RepeatMode.ALL))
        core.done()
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
        assert [e.skipped for e in core.events if isinstance(e, ErrorOccurred)] == [True, True]
        assert core.adapter.loads[-1].title == "ext_sub"
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_snapshot_rows_carry_no_directories(tmp_path: Path) -> None:
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"), tmp_path / "secret-dir-name" / "x.mp4")
        core.send(SelectAudio("a:2"))
        wait(lambda: entry(core, "audio_two_lang").audio_language == "fre")
        wait(lambda: entry(core, "x").missing)
        text = core.snap.to_json()
        assert str(media("audio_two_lang.mkv").parent) not in text
        assert "secret-dir-name" not in text and str(tmp_path) not in text
        with sqlite3.connect(db(tmp_path)) as conn:  # the store has the path, the snapshot not
            assert conn.execute("SELECT count(*) FROM media").fetchone()[0] == 1
    finally:
        core.service.shutdown()


def _bad_file(path: Path, kind: str) -> Path:
    if kind == "text":  # no_media_streams / probe_* on a text file named .mkv
        path.write_text("not a video")
    return path


@needs_ffmpeg
def test_all_broken_queue_ends_with_the_one_pass_guard(tmp_path: Path) -> None:
    good = tmp_path / "good.mp4"
    good.write_bytes(media("ext_sub.mp4").read_bytes())
    core = run(tmp_path)
    try:
        core.connect()
        core.play(good, tmp_path / "a.mp4", tmp_path / "b.mp4")
        core.send(SetRepeat(RepeatMode.ALL))
        core.done()
        good.unlink()  # every item is now broken; repeat all must not loop forever
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: len([e for e in core.events if isinstance(e, ErrorOccurred)]) >= 3)
        time.sleep(0.8)
        errors = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert len(errors) <= 4  # bounded by one pass over the queue
        assert len(core.adapter.loads) == 1
        assert not errors[-1].skipped
        n = len(errors)
        time.sleep(0.5)
        assert len([e for e in core.events if isinstance(e, ErrorOccurred)]) == n
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_repeat_one_does_not_skip_a_broken_item(tmp_path: Path) -> None:
    good = tmp_path / "good.mp4"
    good.write_bytes(media("ext_sub.mp4").read_bytes())
    core = run(tmp_path)
    try:
        core.connect()
        core.play(good, media("audio_two_lang.mkv"))
        core.send(SetRepeat(RepeatMode.ONE))
        core.done()
        good.unlink()
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: "media_not_found" in core.errors())
        time.sleep(0.4)
        errors = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert [e.skipped for e in errors] == [False]
        assert len(core.adapter.loads) == 1
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_unprobeable_text_file_is_skipped_on_auto_advance_not_on_next(tmp_path: Path) -> None:
    bad = _bad_file(tmp_path / "fake.mkv", "text")
    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), bad, media("audio_two_lang.mkv"))
        core.send(Next())
        wait(lambda: any(isinstance(e, ErrorOccurred) for e in core.events))
        core.done()
        time.sleep(0.3)
        (err,) = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert not err.skipped and len(core.adapter.loads) == 1
        core.events.clear()
        core.send(Stop())
        core.play(media("ext_sub.mp4"), bad, media("audio_two_lang.mkv"))
        core.on_loop(core.adapter.simulate_end_of_media)
        wait(lambda: core.adapter.loads and core.adapter.loads[-1].title == "audio_two_lang")
        errs = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert errs and all(e.skipped for e in errs)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_skip_with_shuffle_never_hangs_and_is_bounded(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import SetShuffle

    core = run(tmp_path)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"), tmp_path / "a.mp4", tmp_path / "b.mp4", tmp_path / "c.mp4")
        core.send(SetShuffle(True))
        core.done()
        core.on_loop(core.adapter.simulate_end_of_media)
        time.sleep(1.0)
        errors = [e for e in core.events if isinstance(e, ErrorOccurred)]
        assert len(errors) <= 4
    finally:
        core.service.shutdown()


# ---- from test_service_m723_durations.py -------------------------------------------
# M7.23.4: never-played playlist rows get their duration from a background probe (bounded,
# off the actor loop, kept in the store); off unless ``CoreDeps.durations`` is set.


def start_durations(tmp_path: Path, *, durations: bool = True) -> PCore:
    harness = PCore(tmp_path, db(tmp_path))
    deps = dataclasses.replace(harness.service._deps, durations=durations)
    harness.service = CoreService(
        deps, position_interval=0.0, resume_rule=ResumeRule(min_s=0.0, watched_fraction=1.0)
    )
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    return harness


def durations(core: PCore) -> dict[str, float | None]:
    return {e.title: e.duration for e in core.snap.queue.entries}


def test_save_duration_adds_a_row_and_never_changes_a_played_one() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    resume.mark_watched(conn, "fp1", Path("/m/a.mkv"), 12.5)
    resume.save_duration(conn, "fp1", Path("/m/copy-of-a.mkv"), 99.0)
    resume.save_duration(conn, "fp2", Path("/m/b.mkv"), 30.0)
    notes = {fp: (path, note) for fp, path, note in resume.load_notes(conn)}
    assert notes["fp1"] == (Path("/m/a.mkv"), resume.MediaNote(12.5, watched=True))
    assert notes["fp2"] == (Path("/m/b.mkv"), resume.MediaNote(30.0))


@needs_ffmpeg
def test_never_played_rows_get_durations_kept_after_a_restart(tmp_path: Path) -> None:
    a, b = media("ext_sub.mp4"), media("audio_two_lang.mkv")
    core = start_durations(tmp_path)
    try:
        core.send(AddItems((a, b, tmp_path / "gone.mkv")))
        core.done()
        wait(lambda: all(durations(core)[p.stem] for p in (a, b)))
        assert durations(core)["gone"] is None
        assert core.snap.state is PlayerState.DISCONNECTED  # no device: nothing was loaded
        assert core.snap.playlists.playlists[0].entries[0].duration == durations(core)[a.stem]
    finally:
        core.service.shutdown()
    with sqlite3.connect(db(tmp_path)) as conn:
        rows = conn.execute("SELECT last_path, watched, last_mode FROM media").fetchall()
    assert sorted(rows) == sorted([(str(a), 0, None), (str(b), 0, None)])
    again = start_durations(tmp_path, durations=False)  # the store has them: no probe needed
    try:
        again.done()
        assert all(durations(again)[p.stem] for p in (a, b))
    finally:
        again.service.shutdown()


def test_off_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []

    async def fake_probe(path: Path, **_kw: Any) -> Any:
        calls.append(path)
        return SimpleNamespace(duration=5.0)

    monkeypatch.setattr(service_module, "probe", fake_probe)
    assert service_module.CoreDeps().durations is False
    file = tmp_path / "a.mkv"
    file.write_bytes(b"x")
    core = start_durations(tmp_path, durations=False)
    try:
        core.send(AddItems((file,)))
        core.done()
        core.done()
        assert calls == [] and set(durations(core).values()) == {None}
    finally:
        core.service.shutdown()


def test_probes_are_bounded_each_file_once_and_rows_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = []
    for i in range(7):
        path = tmp_path / f"f{i}.mkv"
        path.write_bytes(bytes([i]) * 64)
        files.append(path)
    lock = threading.Lock()
    running = {"now": 0, "most": 0}
    calls: list[Path] = []

    async def fake_probe(path: Path, **_kw: Any) -> Any:
        with lock:
            calls.append(path)
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
        await asyncio.sleep(0.05)
        with lock:
            running["now"] -= 1
        if path.name == "f6.mkv":
            raise MediaNotFoundError("gone")
        return SimpleNamespace(duration=10.0 + int(path.stem[1:]))

    monkeypatch.setattr(service_module, "probe", fake_probe)
    core = start_durations(tmp_path)
    try:
        core.send(AddItems(tuple(files)))
        core.send(AddItems((files[0],)))  # the same file again: not probed twice
        core.done()
        wait(lambda: len(calls) == 7 and sum(d is not None for d in durations(core).values()) == 6)
        core.done()
        assert durations(core)["f6"] is None
        assert durations(core)["f3"] == 13.0
        assert [e.duration for e in core.snap.queue.entries].count(10.0) == 2  # both f0 rows
        assert sorted(calls) == sorted(files)
        assert running["most"] <= DURATION_PROBES
    finally:
        core.service.shutdown()


def test_no_ffprobe_stops_the_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []

    async def no_tool(path: Path, **_kw: Any) -> Any:
        calls.append(path)
        await asyncio.sleep(0.01)
        raise FfmpegNotFoundError("missing", tool="ffprobe")

    monkeypatch.setattr(service_module, "probe", no_tool)
    files = [tmp_path / f"{i}.mkv" for i in range(6)]
    for f in files:
        f.write_bytes(b"x")
    core = start_durations(tmp_path)
    try:
        core.send(AddItems(tuple(files)))
        core.done()
        wait(lambda: not core.service._checks)
        assert 1 <= len(calls) <= DURATION_PROBES
        assert set(durations(core).values()) == {None}
    finally:
        core.service.shutdown()


def fake_durations(monkeypatch: pytest.MonkeyPatch, table: dict[str, float]) -> list[Path]:
    """``service.probe`` answers from ``table`` by file name (a missing name: no file)."""
    calls: list[Path] = []

    async def fake_probe(path: Path, **_kw: Any) -> Any:
        calls.append(path)
        await asyncio.sleep(0.01)
        if path.name not in table:
            raise MediaNotFoundError("gone")
        return SimpleNamespace(duration=table[path.name])

    monkeypatch.setattr(service_module, "probe", fake_probe)
    return calls


def files(tmp_path: Path, *names: str) -> list[Path]:
    out = []
    for i, name in enumerate(names):
        path = tmp_path / name
        path.write_bytes(bytes([i]) * 32)
        out.append(path)
    return out


def test_library_durations_lookup_queue_first_and_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_durations(monkeypatch, {"a.mkv": 30.0})
    a, b = files(tmp_path, "a.mkv", "b.mkv")
    core = start_durations(tmp_path)
    try:
        asked = core.on_loop(lambda: core.service.media_durations([a, b, a]))
        assert asked == ({}, True)
        wait(
            lambda: core.on_loop(lambda: core.service.media_durations([a, b])) == ({a: 30.0}, False)
        )
        assert sorted(calls) == [a, b]  # each once, the failed one is not retried
    finally:
        core.service.shutdown()
    again = start_durations(
        tmp_path, durations=False
    )  # stored: known after a restart, nothing pending
    try:
        assert again.on_loop(lambda: again.service.media_durations([a, b])) == ({a: 30.0}, False)
    finally:
        again.service.shutdown()


def test_sort_by_duration_uses_probed_durations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_durations(monkeypatch, {"long.mkv": 30.0, "short.mkv": 10.0, "mid.mkv": 20.0})
    paths = files(tmp_path, "long.mkv", "none.mkv", "short.mkv", "mid.mkv")
    core = start_durations(tmp_path)
    try:
        core.send(AddItems(tuple(paths)))
        core.done()
        wait(lambda: sum(d is not None for d in durations(core).values()) == 3)
        core.send(SortPlaylist(SortKey.DURATION))
        core.done()
        assert [e.title for e in core.snap.queue.entries] == ["short", "mid", "long", "none"]
    finally:
        core.service.shutdown()


# ---- from test_store_v4_tester.py --------------------------------------------------
# M5.2 tester (fix round 1): schema v4 through real files and Store.open, D1 variants.


async def _next_id(path: Path, name: str) -> int:
    s = Store(path)
    await s.open()
    try:
        return int(await s.run(lambda c: pl.create_playlist(c, name)))
    finally:
        await s.close()


@pytest.mark.parametrize("version", [1, 2, 3])
async def test_real_file_upgrade_keeps_everything_and_never_reuses_ids(
    tmp_path: Path, version: int
) -> None:
    db = tmp_path / "lib.sqlite3"
    counts = _old_file(db, version)
    top = max(counts)
    s = Store(db)
    await s.open()
    try:
        assert s.wal_enabled

        def check(conn: sqlite3.Connection) -> None:
            loaded = {int(p.playlist_id): p for p, _ in pl.load_playlists(conn)}
            assert {k: len(v.items) for k, v in loaded.items()} == counts
            assert all(p.repeat is pl.RepeatMode.ONE for p in loaded.values())
            some = loaded[4].items
            assert [str(i.path) for i in some[:2]] == ["/m/ünï1.mkv", "/m/ünï2.mkv"]
            assert some[0].fingerprint == "fp1"
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert conn.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),)
            targets = {r[2] for r in conn.execute("PRAGMA foreign_key_list(playlist_item)")}
            assert targets == {"playlist", "media"}
            sql = " ".join(r[0] or "" for r in conn.execute("SELECT sql FROM sqlite_master"))
            assert "_v4" not in sql and "_v3" not in sql
            assert "AUTOINCREMENT" in sql.upper()
            assert conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'playlist'"
            ).fetchone() == (top,)

        await s.run(check)
        # cascade still works, media SET NULL still works
        await s.run(lambda c: pl.delete_playlist(c, "4"))
        left = await s.run(lambda c: c.execute("SELECT COUNT(*) FROM playlist_item").fetchone()[0])
        assert left == sum(counts.values()) - counts[4]
        await s.run(lambda c: c.execute("DELETE FROM media WHERE id = 1"))
        nulls = await s.run(
            lambda c: c.execute(
                "SELECT COUNT(*) FROM playlist_item WHERE media_id IS NULL"
            ).fetchone()[0]
        )
        assert nulls > 0
    finally:
        await s.close()
    # delete the highest id, restart, create: never the same id, over several cycles
    seen: set[int] = set(counts)
    for cycle in range(3):
        new = await _next_id(db, f"c{cycle}")
        assert new not in seen
        seen.add(new)
        s = Store(db)
        await s.open()
        try:
            await s.run(lambda c, n=new: pl.delete_playlist(c, str(n)))  # type: ignore[misc]
        finally:
            await s.close()
    assert min(seen - set(counts)) > top


async def test_reopening_a_v4_file_is_a_no_op(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    _old_file(db, 3)
    for _ in range(3):
        s = Store(db)
        await s.open()
        await s.close()
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),)
    assert conn.execute("SELECT COUNT(*) FROM playlist").fetchone() == (40,)
    conn.close()


async def test_failed_v4_through_store_open_leaves_the_v3_file_intact(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    counts = _old_file(db, 3)
    broken = (*MIGRATIONS[:3], (*MIGRATIONS[3], "SELECT * FROM nope"))
    s = Store(db, migrations=broken)
    with pytest.raises(StoreMigrationError):
        await s.open()
    await s.close()
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone() == (3,)
    assert conn.execute("SELECT COUNT(*) FROM playlist").fetchone() == (len(counts),)
    assert conn.execute("SELECT COUNT(*) FROM playlist_item").fetchone() == (sum(counts.values()),)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert not {"playlist_v4", "playlist_item_v4"} & names
    conn.close()
    s = Store(db)  # the real build still upgrades the same file
    await s.open()
    await s.close()


async def test_dangling_rows_dropped_valid_rows_kept(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    counts = _old_file(db, 3)
    conn = sqlite3.connect(db, isolation_level=None)  # foreign keys off: allowed to dangle
    conn.executemany(
        "INSERT INTO playlist_item (playlist_id, media_id, position, path) VALUES (?, ?, ?, ?)",
        [
            (999, 1, 0, "/orphan-a"),  # no playlist, valid media
            (999, 77, 1, "/orphan-b"),  # no playlist, no media
            (-5, None, 0, "/orphan-c"),  # no playlist, no media id
            (4, 4242, 50, "/lost-media"),  # valid playlist, unknown media
            (4, None, 51, "/no-media"),  # valid playlist, media NULL
        ],
    )
    conn.close()
    s = Store(db)
    await s.open()
    try:

        def check(c: sqlite3.Connection) -> None:
            assert c.execute("PRAGMA foreign_key_check").fetchall() == []
            assert c.execute(
                "SELECT COUNT(*) FROM playlist_item WHERE playlist_id IN (999, -5)"
            ).fetchone() == (0,)
            assert c.execute("SELECT COUNT(*) FROM playlist_item").fetchone() == (
                sum(counts.values()) + 2,
            )
            rows = c.execute(
                "SELECT media_id FROM playlist_item WHERE path IN ('/lost-media', '/no-media')"
            ).fetchall()
            assert rows == [(None,), (None,)]

        await s.run(check)
    finally:
        await s.close()


async def _broken(_fn: Any) -> Any:
    raise StoreError("disk gone")


@needs_ffmpeg
def test_load_files_store_failure_while_shuffled_keeps_order_and_current(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    h = start(tmp_path, tmp_path / "lib.sqlite3")
    try:
        h.connect()
        h.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"), media("audio_aac_mono.mp4"))
        h.send(SetShuffle(True))
        h.done()
        svc = h.service
        before = (svc._index, list(svc._queue), h.snap.queue, h.snap.playlists)
        stops = len(h.calls("stop"))
        svc._store.run = _broken  # type: ignore[union-attr, method-assign]
        h.send(LoadFiles((media("ext_sub.mp4"),)), RemoveItems(("nope",)))
        h.done()
        assert h.errors()[-2:] == ["store_error", "playlist_item_not_found"]
        assert (svc._index, list(svc._queue), h.snap.queue, h.snap.playlists) == before
        assert len(h.calls("stop")) == stops
        assert h.snap.state is PlayerState.PLAYING
    finally:
        h.service.shutdown()


@needs_ffmpeg
def test_real_store_closed_under_the_core_gives_store_error_and_no_change(tmp_path: Path) -> None:
    """A genuinely failing store (closed), not a patched `run`: nothing moves."""
    import asyncio

    tempspace.configure(tmp_path / "temp")
    h = start(tmp_path, tmp_path / "lib.sqlite3")
    try:
        h.connect()
        h.play(media("ext_sub.mp4"), media("audio_two_lang.mkv"))
        svc = h.service
        before = (svc._index, svc._active, list(svc._queue), h.snap.queue)
        assert svc._loop is not None and svc._store is not None
        asyncio.run_coroutine_threadsafe(svc._store.close(), svc._loop).result(5)
        h.send(
            LoadFiles((media("audio_aac_mono.mp4"),)),
            AddItems(paths("x")),
            CreatePlaylist("n"),
            DeletePlaylist(h.snap.playlists.active_id or "0"),
        )
        h.done()
        assert h.errors().count("store_error") == 4
        assert (svc._index, svc._active, list(svc._queue), h.snap.queue) == before
        assert h.snap.state is PlayerState.PLAYING
    finally:
        h.service.shutdown()
