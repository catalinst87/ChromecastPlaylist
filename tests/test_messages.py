"""M4.1: commands, events, snapshot, JSON codec and position throttling."""

import contextlib
import copy
import dataclasses
import itertools
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.core.errors import InvalidDataError, ProtocolVersionError
from chromecastplaylist.core.messages import PROTOCOL_VERSION, Message, loads
from chromecastplaylist.core.models import (
    AudioStream,
    Chapter,
    Device,
    HdrFormat,
    MediaInfo,
    PlaylistItem,
    PlayMode,
    PlayPlan,
    SubtitleStream,
    VideoStream,
)
from chromecastplaylist.core.playlists import RepeatMode, SortKey
from chromecastplaylist.core.settings import HardwareAccel, OnQuit, Theme
from chromecastplaylist.core.subtitle_delay import MAX_DELAY_MS
from chromecastplaylist.core.subtitle_style import EdgeType, SubtitleStyle
from chromecastplaylist.core.subtitles import ExternalSubtitle

PLAN = PlayPlan(
    mode=PlayMode.AUDIO_TRANSCODE,
    container="mp4",
    video_index=0,
    audio_index=1,
    audio_codec="aac",
    audio_channels=2,
    reasons=("audio_codec_unsupported",),
)
PLAN_INFO = e.PlanInfo.of(
    PLAN, ["ffmpeg", "-i", "/home/u/Films/a b.mkv", "-c:v", "copy", "out.mp4"]
)
TRACKS = e.TrackState(
    available=(
        e.Track("a:1", e.TrackKind.AUDIO, "dts", "en", "Main", channels=6, default=True),
        e.Track("s:3", e.TrackKind.SUBTITLE, "hdmv_pgs_subtitle", "fr", needs_burn_in=True),
        e.Track("x:0", e.TrackKind.SUBTITLE, "srt", None, external=True, forced=True),
    ),
    audio_id="a:1",
    subtitle_id="x:0",
    subtitle_delay_ms=-250,
)
DEVICES = e.DeviceState(
    available=(
        e.DeviceSummary("u-1", "Living room", "Chromecast", profile_override="gen3"),
        e.DeviceSummary("u-2", "Ñ ☃"),
    ),
    selected="u-1",
    manual=(e.ManualDevice("192.0.2.10", "u-1"), e.ManualDevice("2001:db8::1")),
)
QUEUE = e.QueueState((e.QueueEntry("i1", "Film", 5400.5), e.QueueEntry("i2", "Ep 2")), "i2")
SETTINGS = e.SettingsSubset(
    ("en", "fr"),
    ("ro",),
    subtitles_enabled=False,
    web_interface_enabled=True,
    resume_on_play=False,
    on_quit=OnQuit.LEAVE_PLAYING,
    hardware_accel=HardwareAccel.VAAPI,
    temp_dir="~/tmp ☃",
    web_roots=("/media/a", "/media/b"),
    subtitle_style=SubtitleStyle(2.0, "#FFFF00FF", EdgeType.RAISED),
)
PROGRESS = e.Progress(12.5, 100.0, 0.0, 40.25)
PLAYLISTS = e.PlaylistsState(
    (
        e.PlaylistInfo("1", "Queue", QUEUE.entries, RepeatMode.ALL, shuffle=True),
        e.PlaylistInfo("2", "Séries ☃", (), sort=SortKey.TITLE),
    ),
    active_id="1",
)
POWER = e.PowerState(can_shutdown=True, shutdown_after_current=True, countdown_remaining_s=12)
MEDIA = e.MediaSummary(
    container="matroska",
    size=4_820_000_000,
    duration=7680.0,
    bit_rate=5_100_000,
    faststart=None,
    chapter_count=16,
    video=e.VideoSummary(
        codec="hevc",
        width=3840,
        height=2160,
        profile="Main 10",
        level=153,
        fps=23.976,
        bit_depth=10,
        interlaced=False,
        hdr=HdrFormat.HDR10,
        bit_rate=14_200_000,
    ),
    audio=e.AudioSummary(
        codec="eac3",
        channels=6,
        channel_layout="5.1(side)",
        sample_rate=48000,
        bit_rate=640000,
        profile="Dolby Digital Plus",
        language="en",
        title="Main",
    ),
)
FULL_SNAPSHOT = e.Snapshot(
    state=e.PlayerState.PLAYING,
    progress=PROGRESS,
    devices=DEVICES,
    volume=e.VolumeState(0.35, muted=True),
    queue=QUEUE,
    plan=PLAN_INFO,
    tracks=TRACKS,
    settings=SETTINGS,
    playlists=PLAYLISTS,
    power=POWER,
    media=MEDIA,
)

COMMAND_SAMPLES: list[c.Command] = [
    c.Play(),
    c.Pause(),
    c.Stop(),
    c.Seek(0.0),
    c.Seek(3600.125),
    c.Next(),
    c.Previous(),
    c.SetVolume(0.0),
    c.SetVolume(1.0),
    c.SetMuted(True),
    c.SelectDevice("u-1"),
    c.SelectDevice(None),
    c.AddManualDevice("192.0.2.10"),
    c.AddManualDevice("2001:db8::1"),
    c.RemoveManualDevice("192.0.2.10"),
    c.SetProfileOverride("u-1", "ultra"),
    c.SetProfileOverride("u-1", None),
    c.LoadFiles((Path("/media/a b.mkv"), Path("/media/é/☃.mp4")), start_index=1),
    c.PlayItem("i2"),
    c.SelectAudio("a:1"),
    c.SelectSubtitle("s:3"),
    c.SelectSubtitle(None),
    c.AddExternalSubtitle("3f2a", Path("/subs/film.en.srt")),
    c.SetSubtitleDelay(-MAX_DELAY_MS),
    c.SetSubtitleDelay(1500),
    c.Reload(),
    c.CreatePlaylist("Films ☃"),
    c.RenamePlaylist("1", "New name"),
    c.DeletePlaylist("2"),
    c.AddItems((Path("/media/a.mkv"),)),
    c.AddItems((Path("/media/a.mkv"), Path("/b.mp4")), playlist_id="2", before="i1"),
    c.PlayNext((Path("/media/é.mkv"),)),
    c.RemoveItems(("i1", "i2"), playlist_id="1"),
    c.MoveItems(("i2",), before="i1"),
    c.MoveItems(("i1",)),
    c.SortPlaylist(SortKey.PATH),
    c.DedupePlaylist("1"),
    c.RemoveWatched(),
    c.SetShuffle(True),
    c.SetRepeat(RepeatMode.ONE, playlist_id="2"),
    c.ImportFolder(Path("/media/Séries ☃")),
    c.ImportFolder(Path("/media/a"), playlist_id="2", recursive=False),
    c.ImportM3U(Path("/media/list.m3u")),
    c.ImportM3U(Path("/media/é.m3u8"), playlist_id="1"),
    c.ExportM3U("1", Path("/media/out ☃.m3u8")),
    c.UpdateSettings(),
    c.UpdateSettings(
        audio_languages=("en", "pt-BR"),
        theme=Theme.DARK,
        temp_cap_gib=2.5,
        web_roots=("/media/Films ☃",),
        web_pin="0042",
        subtitle_style=SubtitleStyle(edge_type=EdgeType.NONE),
    ),
    c.PowerOffNow(),
    c.SetShutdownAfterCurrent(True),
    c.SetShutdownAfterCurrent(False),
    c.CancelPendingShutdown(),
    c.PlayWebStream(),
    c.PlayWebStream(resume=False),
    c.PlayWebEpisode(0),
    c.PlayWebEpisode(7),
    c.ShowEpisodeTab(),
    c.ClearWebStream(),
    c.CancelWebStreamWait(),
]
EVENT_SAMPLES: list[e.Event] = [
    e.StateChanged(e.PlayerState.BUFFERING),
    e.PositionChanged(PROGRESS),
    e.PositionChanged(e.Progress()),
    e.DevicesChanged(DEVICES),
    e.DevicesChanged(e.DeviceState(profiles=())),
    e.VolumeChanged(e.VolumeState(1.0)),
    e.QueueChanged(QUEUE),
    e.PlanChanged(PLAN_INFO),
    e.PlanChanged(e.PlanInfo.of(PLAN)),
    e.PlanChanged(None),
    e.TracksChanged(TRACKS),
    e.SettingsChanged(SETTINGS),
    e.PlaylistsChanged(PLAYLISTS),
    e.PlaylistsChanged(e.PlaylistsState()),
    e.ThumbnailsChanged(None),
    e.ThumbnailsChanged(e.ThumbnailInfo("i1", e.ThumbnailStatus.PENDING)),
    e.ThumbnailsChanged(
        e.ThumbnailInfo("i1", e.ThumbnailStatus.READY, "0" * 32, 18.0, 400, sheets=4)
    ),
    e.PowerChanged(e.PowerState()),
    e.PowerChanged(POWER),
    e.MediaChanged(MEDIA),
    e.MediaChanged(None),
    e.WebStreamChanged(e.WebStreamState()),
    e.WebStreamChanged(
        e.WebStreamState(
            extension=e.WebStreamExtension(e.ExtensionStatus.CONNECTED, "Brave"),
            stream=e.WebStreamSummary(
                domain="streamsite.example",
                title="Starfall Academy",
                season=1,
                episode=7,
                episode_title="The Quiet Comet",
                audio_label="Sub",
                server_label="HD-1",
                height=1080,
                subtitle_languages=("en", "fr"),
                subtitle_count=2,
                sent_at=1700000000.0,
                page_key="a" * 32,
                duration=1440.0,
                resume_position=751.0,
                watched=False,
                has_poster=True,
                has_favicon=True,
            ),
            episodes=(
                e.WebStreamEpisode(number=1, label="1", title="Arrival", watched=True),
                e.WebStreamEpisode(
                    number=7,
                    label="7",
                    title="The Quiet Comet",
                    current=True,
                    resume_fraction=0.52,
                    remaining_s=689.0,
                ),
            ),
            up_next=8,
            up_next_index=1,
            phase=e.WebStreamPhase.READY,
            current_source=e.PlaybackSource.QUEUE,
        )
    ),
    e.ErrorOccurred("cast_timeout", "i1"),
    e.ErrorOccurred("probe_failed"),
    e.Snapshot(),
    FULL_SNAPSHOT,
]


def _concrete(base: type) -> set[type]:
    found: set[type] = set()
    for sub in base.__subclasses__():
        found |= _concrete(sub)
        # slots=True dataclasses replace the class; skip the discarded original
        if sub.TYPE and getattr(sys.modules[sub.__module__], sub.__name__) is sub:  # type: ignore[attr-defined]
            found.add(sub)
    return found


# --- schema: every command and event is registered, sampled and round-trips -----------------


def test_every_command_class_is_registered_and_sampled() -> None:
    assert _concrete(c.Command) == set(c.COMMAND_TYPES) == set(c.COMMANDS.values())
    assert {type(s) for s in COMMAND_SAMPLES} == set(c.COMMAND_TYPES)


def test_every_event_class_is_registered_and_sampled() -> None:
    assert _concrete(e.Event) == set(e.EVENT_TYPES) == set(e.EVENTS.values())
    assert {type(s) for s in EVENT_SAMPLES} == set(e.EVENT_TYPES)


def test_type_tags_are_unique_snake_case() -> None:
    tags = [cls.TYPE for cls in (*c.COMMAND_TYPES, *e.EVENT_TYPES)]
    assert len(tags) == len(set(tags))
    assert all(re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)*", tag) for tag in tags)  # import_m3u


@pytest.mark.parametrize("message", COMMAND_SAMPLES, ids=repr)
def test_command_round_trip(message: c.Command) -> None:
    data = message.to_dict()
    assert data["v"] == PROTOCOL_VERSION
    assert data["type"] == message.TYPE
    assert c.decode_command(data) == message
    assert c.command_from_json(message.to_json()) == message
    assert c.command_from_json(message.to_json().encode()) == message
    assert json.loads(json.dumps(data, allow_nan=False)) == data  # JSON-compatible only


@pytest.mark.parametrize("message", EVENT_SAMPLES, ids=lambda m: m.TYPE)
def test_event_round_trip(message: e.Event) -> None:
    data = message.to_dict()
    assert data["type"] == message.TYPE
    assert e.decode_event(data) == message
    assert e.event_from_json(message.to_json()) == message
    assert json.loads(json.dumps(data, allow_nan=False)) == data


def test_wire_format_is_flat_and_readable() -> None:
    assert c.Seek(5).to_dict() == {"v": 1, "type": "seek", "position": 5}
    assert e.StateChanged(e.PlayerState.PAUSED).to_dict() == {
        "v": 1,
        "type": "state_changed",
        "state": "paused",
    }
    assert c.LoadFiles((Path("/m/a.mkv"),)).to_dict()["paths"] == ["/m/a.mkv"]
    assert e.PlanChanged(PLAN_INFO).to_dict()["plan"] == {
        "plan": PLAN.to_dict(),
        "reasons": ["The device cannot decode this audio."],
        "command": "ffmpeg -i 'a b.mkv' -c:v copy out.mp4",
    }


def test_commands_and_events_do_not_cross_decode() -> None:
    with pytest.raises(InvalidDataError):
        c.decode_command(e.StateChanged(e.PlayerState.IDLE).to_dict())
    with pytest.raises(InvalidDataError):
        e.decode_event(c.Play().to_dict())


def test_messages_are_frozen() -> None:
    seek = c.Seek(1.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        seek.position = 2.0  # type: ignore[misc]
    assert hash(FULL_SNAPSHOT) == hash(e.event_from_json(FULL_SNAPSHOT.to_json()))


def test_defaults_fill_missing_keys_and_unknown_keys_are_ignored() -> None:
    assert c.decode_command({"v": 1, "type": "load_files", "paths": ["/a"], "extra": 1}) == (
        c.LoadFiles((Path("/a"),))
    )
    assert e.decode_event({"v": 1, "type": "snapshot"}) == e.Snapshot()
    partial = {"v": 1, "type": "snapshot", "progress": {"position": 3}}
    assert e.decode_event(partial) == e.Snapshot(progress=e.Progress(3.0))


def test_subtitle_delay_limit_matches_subtitle_delay_module() -> None:
    assert c.MAX_SUBTITLE_DELAY_MS == MAX_DELAY_MS


# --- decode rejects bad input with InvalidDataError and never echoes it ----------------------

SECRET = "/home/someone/private.mkv"  # noqa: S105 (a path, not a password)

BAD_COMMANDS: list[tuple[object, str]] = [
    ([], "message"),
    (SECRET, "message"),
    ({"type": "play"}, "message.v"),
    ({"v": True, "type": "play"}, "message.v"),
    ({"v": "1", "type": "play"}, "message.v"),
    ({"v": 1}, "message.type"),
    ({"v": 1, "type": SECRET}, "message.type"),
    ({"v": 1, "type": ["play"]}, "message.type"),
    ({"v": 1, "type": "TYPE"}, "message.type"),
    ({"v": 1, "type": "seek"}, "seek.position: required"),
    ({"v": 1, "type": "seek", "position": None}, "seek.position"),
    ({"v": 1, "type": "seek", "position": True}, "seek.position"),
    ({"v": 1, "type": "seek", "position": SECRET}, "seek.position"),
    ({"v": 1, "type": "seek", "position": float("nan")}, "seek.position"),
    ({"v": 1, "type": "seek", "position": float("inf")}, "seek.position"),
    ({"v": 1, "type": "seek", "position": 10**400}, "seek.position"),
    ({"v": 1, "type": "seek", "position": -0.5}, "seek.position"),
    ({"v": 1, "type": "set_volume", "level": 1.01}, "set_volume.level"),
    ({"v": 1, "type": "set_volume", "level": -0.01}, "set_volume.level"),
    ({"v": 1, "type": "set_muted", "muted": 1}, "set_muted.muted"),
    ({"v": 1, "type": "set_muted", "muted": "true"}, "set_muted.muted"),
    ({"v": 1, "type": "set_shutdown_after_current"}, "set_shutdown_after_current.enabled"),
    ({"v": 1, "type": "set_shutdown_after_current", "enabled": 1}, "set_shutdown_after_current"),
    ({"v": 1, "type": "select_device", "uuid": ""}, "select_device.uuid"),
    ({"v": 1, "type": "select_device", "uuid": 7}, "select_device.uuid"),
    ({"v": 1, "type": "load_files", "paths": []}, "load_files.paths"),
    ({"v": 1, "type": "load_files", "paths": SECRET}, "load_files.paths"),
    ({"v": 1, "type": "load_files", "paths": [""]}, "load_files.paths"),
    ({"v": 1, "type": "load_files", "paths": ["/a\x00b"]}, "load_files.paths"),
    ({"v": 1, "type": "load_files", "paths": [SECRET, 3]}, "load_files.paths"),
    ({"v": 1, "type": "load_files", "paths": ["/a"], "start_index": 1}, "load_files.start_index"),
    ({"v": 1, "type": "load_files", "paths": ["/a"], "start_index": -1}, "load_files.start_index"),
    ({"v": 1, "type": "load_files", "paths": ["/a"], "start_index": 0.0}, "load_files.start_index"),
    ({"v": 1, "type": "play_item", "item_id": ""}, "play_item.item_id"),
    ({"v": 1, "type": "select_audio", "track_id": None}, "select_audio.track_id"),
    ({"v": 1, "type": "select_subtitle"}, "select_subtitle.track_id: required"),
    ({"v": 1, "type": "set_subtitle_delay", "delay_ms": MAX_DELAY_MS + 1}, "delay_ms"),
    ({"v": 1, "type": "set_subtitle_delay", "delay_ms": 1.5}, "delay_ms"),
    ({"v": 1, "type": "create_playlist", "name": "   "}, "create_playlist.name"),
    ({"v": 1, "type": "create_playlist", "name": "x" * 201}, "create_playlist.name"),
    ({"v": 1, "type": "rename_playlist", "playlist_id": "", "name": "a"}, "playlist_id"),
    ({"v": 1, "type": "add_items", "paths": []}, "add_items.paths"),
    ({"v": 1, "type": "add_items", "paths": ["/a"], "before": ""}, "add_items.before"),
    ({"v": 1, "type": "play_next", "paths": [SECRET, ""]}, "play_next.paths"),
    ({"v": 1, "type": "remove_items", "item_ids": []}, "remove_items.item_ids"),
    ({"v": 1, "type": "remove_items", "item_ids": ["a", "a"]}, "remove_items.item_ids"),
    ({"v": 1, "type": "move_items", "item_ids": ["a"], "before": "a"}, "move_items.before"),
    ({"v": 1, "type": "sort_playlist", "key": SECRET}, "sort_playlist.key"),
    ({"v": 1, "type": "set_shuffle", "enabled": 1}, "set_shuffle.enabled"),
    ({"v": 1, "type": "set_repeat", "mode": "twice"}, "set_repeat.mode"),
    ({"v": 1, "type": "import_folder"}, "import_folder.path: required"),
    ({"v": 1, "type": "import_folder", "path": ""}, "import_folder.path"),
    ({"v": 1, "type": "import_folder", "path": [SECRET]}, "import_folder.path"),
    ({"v": 1, "type": "import_folder", "path": "/a", "recursive": "no"}, "recursive"),
    ({"v": 1, "type": "import_folder", "path": "/a", "playlist_id": ""}, "playlist_id"),
    ({"v": 1, "type": "import_m3u", "path": "/a\x00b"}, "import_m3u.path"),
    ({"v": 1, "type": "import_m3u", "path": "/a", "playlist_id": 3}, "playlist_id"),
    ({"v": 1, "type": "export_m3u", "path": "/a"}, "export_m3u.playlist_id: required"),
    ({"v": 1, "type": "export_m3u", "playlist_id": None, "path": "/a"}, "playlist_id"),
    ({"v": 1, "type": "export_m3u", "playlist_id": "1"}, "export_m3u.path: required"),
]


@pytest.mark.parametrize(("data", "where"), BAD_COMMANDS)
def test_bad_command_is_rejected_without_echo(data: object, where: str) -> None:
    with pytest.raises(InvalidDataError) as info:
        c.decode_command(data)
    assert where in str(info.value)
    assert SECRET not in str(info.value)
    assert "nan" not in str(info.value).lower()


@pytest.mark.parametrize("version", [0, 2, -1, 10**30])
def test_other_protocol_version_has_its_own_code(version: int) -> None:
    with pytest.raises(ProtocolVersionError) as info:
        c.decode_command({"v": version, "type": "play"})
    assert info.value.code == "protocol_version"


BAD_EVENTS: list[tuple[dict[str, Any], str]] = [
    ({"v": 1, "type": "state_changed", "state": "Playing"}, "state_changed.state"),
    ({"v": 1, "type": "position_changed", "progress": []}, "position_changed.progress"),
    (
        {"v": 1, "type": "position_changed", "progress": {"position": 1, "buffered_end": 2}},
        "buffered",
    ),
    (
        {"v": 1, "type": "position_changed", "progress": {"buffered_start": 3, "buffered_end": 2}},
        "buffered",
    ),
    ({"v": 1, "type": "volume_changed", "volume": {"level": 2}}, "volume.level"),
    ({"v": 1, "type": "devices_changed", "devices": {"available": [{"name": "x"}]}}, "uuid"),
    (
        {"v": 1, "type": "queue_changed", "queue": {"entries": [{"item_id": "", "title": "t"}]}},
        "item_id",
    ),
    ({"v": 1, "type": "tracks_changed", "tracks": {"available": [{"id": "a:1"}]}}, "kind"),
    (
        {
            "v": 1,
            "type": "tracks_changed",
            "tracks": {"available": [{"id": "a", "kind": "video", "codec": "x"}]},
        },
        "kind",
    ),
    ({"v": 1, "type": "plan_changed", "plan": {"plan": {"mode": "direct"}}}, "PlayPlan"),
    ({"v": 1, "type": "plan_changed"}, "plan_changed.plan: required"),
    (
        {"v": 1, "type": "settings_changed", "settings": {"audio_languages": "en"}},
        "audio_languages",
    ),
    ({"v": 1, "type": "error", "code": "Traceback (most recent call last)"}, "error.code"),
    ({"v": 1, "type": "error", "code": SECRET}, "error.code"),
    ({"v": 1, "type": "error", "code": ""}, "error.code"),
    ({"v": 1, "type": "snapshot", "state": None}, "snapshot.state"),
    ({"v": 1, "type": "snapshot", "tracks": {"subtitle_delay_ms": True}}, "subtitle_delay_ms"),
    ({"v": 1, "type": "power_changed"}, "power_changed.power: required"),
    ({"v": 1, "type": "power_changed", "power": {"can_shutdown": 1}}, "power.can_shutdown"),
    (
        {"v": 1, "type": "power_changed", "power": {"countdown_remaining_s": -1}},
        "power.countdown_remaining_s",
    ),
    (
        {"v": 1, "type": "power_changed", "power": {"countdown_remaining_s": True}},
        "power.countdown_remaining_s",
    ),
]


@pytest.mark.parametrize(("data", "where"), BAD_EVENTS)
def test_bad_event_is_rejected_without_echo(data: dict[str, Any], where: str) -> None:
    with pytest.raises(InvalidDataError) as info:
        e.decode_event(data)
    assert where in str(info.value)
    assert SECRET not in str(info.value)


@pytest.mark.parametrize("text", ["", "{", "nan", b"\xff\xfe{", "[" * 100_000 + "]" * 100_000])
def test_bad_json_text_is_invalid_data(text: str | bytes) -> None:
    with pytest.raises(InvalidDataError):
        loads(text)
    with pytest.raises(InvalidDataError):
        c.command_from_json(text)


def test_json_nan_literal_is_rejected() -> None:
    with pytest.raises(InvalidDataError):
        c.command_from_json('{"v": 1, "type": "seek", "position": NaN}')


# --- construction checks the same ranges ----------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda: c.Seek(-1.0),
        lambda: c.Seek(float("nan")),
        lambda: c.SetVolume(1.5),
        lambda: c.LoadFiles(()),
        lambda: c.LoadFiles((Path("/a"),), start_index=1),
        lambda: c.SetSubtitleDelay(-MAX_DELAY_MS - 1),
        lambda: c.PlayItem(""),
        lambda: e.ErrorOccurred("Bad Code"),
        lambda: e.ErrorOccurred("a" * 65),
        lambda: e.Progress(-1.0),
        lambda: e.Progress(1.0, buffered_start=1.0),
        lambda: e.VolumeState(float("inf")),
        lambda: e.QueueEntry("i", "t", -3.0),
        lambda: e.Track("", e.TrackKind.AUDIO, "aac"),
        lambda: e.DeviceSummary("", "n"),
        lambda: e.DeviceSummary("u", "n", profile_override=""),
        lambda: e.ProfileOption("", "n"),
        lambda: e.ManualDevice(""),
        lambda: e.ManualDevice("192.0.2.10", ""),
        lambda: c.SetProfileOverride("", "gen3"),
        lambda: c.SetProfileOverride("u", ""),
        lambda: c.SetShutdownAfterCurrent(1),  # type: ignore[arg-type]
        lambda: e.PowerState(can_shutdown=1),  # type: ignore[arg-type]
        lambda: e.PowerState(shutdown_after_current="yes"),  # type: ignore[arg-type]
        lambda: e.PowerState(countdown_remaining_s=-1),
        lambda: e.PowerState(countdown_remaining_s=True),
    ],
)
def test_constructor_rejects_out_of_range(build: Any) -> None:
    with pytest.raises(InvalidDataError):
        build()


def test_message_base_is_not_a_real_message() -> None:
    assert Message.TYPE == ""
    with pytest.raises(InvalidDataError):
        c.decode_command({"v": 1, "type": ""})


# --- snapshot -------------------------------------------------------------------------------

SECTION_EVENTS = [m for m in EVENT_SAMPLES if isinstance(m, e.SectionEvent)]


@pytest.mark.parametrize("event", SECTION_EVENTS, ids=lambda m: m.TYPE)
def test_section_event_replaces_only_its_section(event: e.SectionEvent) -> None:
    (field,) = dataclasses.fields(event)
    assert field.name in {f.name for f in dataclasses.fields(e.Snapshot)}
    before = e.Snapshot()
    after = before.apply(event)
    assert getattr(after, field.name) == getattr(event, field.name)
    for other in dataclasses.fields(e.Snapshot):
        if other.name != field.name:
            assert getattr(after, other.name) == getattr(before, other.name)


def test_every_snapshot_section_has_an_event() -> None:
    covered = {
        dataclasses.fields(cls)[0].name for cls in e.EVENT_TYPES if issubclass(cls, e.SectionEvent)
    }
    assert covered == {f.name for f in dataclasses.fields(e.Snapshot)}


def test_events_rebuild_the_full_snapshot() -> None:
    snap = e.Snapshot()
    for event in (
        e.StateChanged(FULL_SNAPSHOT.state),
        e.PositionChanged(FULL_SNAPSHOT.progress),
        e.DevicesChanged(FULL_SNAPSHOT.devices),
        e.VolumeChanged(FULL_SNAPSHOT.volume),
        e.QueueChanged(FULL_SNAPSHOT.queue),
        e.ErrorOccurred("cast_timeout"),
        e.PlanChanged(FULL_SNAPSHOT.plan),
        e.TracksChanged(FULL_SNAPSHOT.tracks),
        e.SettingsChanged(FULL_SNAPSHOT.settings),
        e.PlaylistsChanged(FULL_SNAPSHOT.playlists),
        e.PowerChanged(FULL_SNAPSHOT.power),
        e.MediaChanged(FULL_SNAPSHOT.media),
    ):
        snap = snap.apply(event)
    assert snap == FULL_SNAPSHOT
    assert snap.apply(e.Snapshot()) == e.Snapshot()
    assert snap.apply(e.ErrorOccurred("x")) is snap


def test_power_state_dict_round_trip_and_unthrottled_event() -> None:
    state = e.PowerState(can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=30)
    assert e.PowerState.from_dict(state.to_dict()) == state
    assert e.PowerState.from_dict({}) == e.PowerState()
    throttle = e.EventThrottle(1.0)
    assert throttle.admit(e.PositionChanged(e.Progress(1.0)), 1.0) is True
    assert throttle.admit(e.PowerChanged(state), 1.1) is True
    assert throttle.admit(e.PowerChanged(e.PowerState(True, False, 29)), 1.15) is True
    # PowerChanged is immediate and resets the position throttle
    assert throttle.admit(e.PositionChanged(e.Progress(1.2)), 1.2) is True


def test_snapshot_holds_no_path_or_address() -> None:
    device = Device("u-1", "TV", "192.0.2.7", model_name="Chromecast")
    item = PlaylistItem("i1", Path("/home/someone/Films/Secret Film.mkv"))
    external = ExternalSubtitle(Path("/home/someone/Films/Secret Film.en.srt"), language="en")
    snap = e.Snapshot(
        devices=e.DeviceState((e.DeviceSummary.from_device(device),), "u-1"),
        queue=e.QueueState((e.QueueEntry.from_item(item),), "i1"),
        tracks=e.TrackState((e.Track.from_external(external, 0),), subtitle_id="x:0"),
    )
    text = snap.to_json()
    assert "192.0.2.7" not in text
    assert "/home" not in text
    assert "Secret Film.en" not in text
    assert snap.queue.entries[0].title == "Secret Film"


def test_track_ids_from_streams() -> None:
    audio = AudioStream(index=2, codec="ac3", channels=6, language="de", title="DD", default=True)
    pgs = SubtitleStream(index=5, codec="hdmv_pgs_subtitle", is_text=False, forced=True)
    srt = SubtitleStream(index=6, codec="subrip", is_text=True, hearing_impaired=True)
    external = ExternalSubtitle(Path("/x/v.fr.forced.ass"), language="fr", forced=True)
    assert e.Track.from_audio(audio) == e.Track(
        "a:2", e.TrackKind.AUDIO, "ac3", "de", "DD", channels=6, default=True
    )
    assert e.Track.from_subtitle(pgs) == e.Track(
        "s:5", e.TrackKind.SUBTITLE, "hdmv_pgs_subtitle", forced=True, needs_burn_in=True
    )
    assert e.Track.from_subtitle(srt).hearing_impaired
    assert not e.Track.from_subtitle(srt).needs_burn_in
    assert e.Track.from_external(external, 3) == e.Track(
        "x:3", e.TrackKind.SUBTITLE, "ass", "fr", forced=True, external=True
    )


# --- throttling ------------------------------------------------------------------------------

POS = e.PositionChanged(e.Progress(1.0))
STATE = e.StateChanged(e.PlayerState.PLAYING)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        # 4 Hz position updates pass once per second
        ([(POS, 0.0), (POS, 0.25), (POS, 0.5), (POS, 0.99), (POS, 1.0), (POS, 1.5), (POS, 2.0)],
         [True, False, False, False, True, False, True]),
        # state events are never held and let the next position through at once
        ([(POS, 0.0), (STATE, 0.1), (STATE, 0.1), (POS, 0.2), (POS, 0.3), (POS, 1.2)],
         [True, True, True, True, False, True]),
        # an error event resets too (it is not a position)
        ([(POS, 5.0), (e.ErrorOccurred("x"), 5.1), (POS, 5.2)], [True, True, True]),
        # a clock that goes back does not freeze positions
        ([(POS, 10.0), (POS, 3.0), (POS, 3.5), (POS, 4.0)], [True, True, False, True]),
    ],
)  # fmt: skip
def test_throttle_script(script: list[tuple[e.Event, float]], expected: list[bool]) -> None:
    throttle = e.EventThrottle()
    assert [throttle.admit(event, now) for event, now in script] == expected


def test_throttle_interval_is_configurable_and_checked() -> None:
    throttle = e.EventThrottle(position_interval=0.0)
    assert all(throttle.admit(POS, 1.0) for _ in range(5))
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(InvalidDataError):
            e.EventThrottle(bad)


@given(st.lists(st.floats(0, 0.5), min_size=1, max_size=200))
def test_throttle_never_passes_two_positions_within_interval(gaps: list[float]) -> None:
    throttle = e.EventThrottle(1.0)
    now = 0.0
    passed: list[float] = []
    for gap in gaps:
        now += gap
        if throttle.admit(POS, now):
            passed.append(now)
    assert passed[0] == gaps[0]
    assert all(b - a >= 1.0 for a, b in itertools.pairwise(passed))
    # while updates keep coming, none is held back for more than interval + one gap
    assert now - passed[-1] < 1.0 + max(gaps) + 1e-9


# --- property: random values survive JSON ---------------------------------------------------

finite = st.floats(min_value=0, max_value=1e9, allow_nan=False)


@given(
    position=finite,
    duration=st.none() | finite,
    buffered=st.none() | st.tuples(finite, finite).map(sorted),
    text=st.text(),
)
def test_random_messages_round_trip(
    position: float, duration: float | None, buffered: list[float] | None, text: str
) -> None:
    start, end = buffered if buffered else (None, None)
    progress = e.Progress(position, duration, start, end)
    for message in (
        e.PositionChanged(progress),
        c.Seek(position),
        e.QueueChanged(e.QueueState((e.QueueEntry("id", text, duration),), "id")),
        c.SelectAudio(text or "a"),
    ):
        assert type(message).TYPE in (c.COMMANDS | e.EVENTS)
        decoded = (c.command_from_json if isinstance(message, c.Command) else e.event_from_json)(
            message.to_json()
        )
        assert decoded == message


# --- module boundaries ----------------------------------------------------------------------


def test_message_modules_import_no_qt_cast_or_http() -> None:
    code = (
        "import sys\n"
        "import chromecastplaylist.core.commands, chromecastplaylist.core.events\n"
        "names = ('PySide6', 'pychromecast', 'aiohttp', 'zeroconf')\n"
        "bad = [m for m in names if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


# --- M6.8: profile names in the devices section ---------------------------------------------


def test_devices_section_lists_every_profile_by_default() -> None:
    from chromecastplaylist.core.devices import PROFILES

    profiles = e.Snapshot().devices.profiles
    assert [p.id for p in profiles] == list(PROFILES)
    assert [p.name for p in profiles] == [p.display_name for p in PROFILES.values()]
    wire = e.Snapshot().to_dict()["devices"]
    assert wire["profiles"][0] == {"id": "gen1_2", "name": "Chromecast (1st/2nd generation)"}
    assert e.decode_event(e.Snapshot().to_dict()) == e.Snapshot()


def test_devices_section_from_an_older_peer_gets_defaults() -> None:
    data = e.DevicesChanged(DEVICES).to_dict()
    del data["devices"]["profiles"]
    del data["devices"]["manual"]
    for summary in data["devices"]["available"]:
        summary.pop("profile_override", None)
    decoded = e.decode_event(data)
    assert isinstance(decoded, e.DevicesChanged)
    assert decoded.devices.profiles == e.PROFILE_OPTIONS
    assert decoded.devices.available[0].profile_override is None
    assert decoded.devices.manual == ()


@pytest.mark.parametrize(
    "data",
    [
        {"v": 1, "type": "add_manual_device"},
        {"v": 1, "type": "add_manual_device", "host": 3},
        {"v": 1, "type": "add_manual_device", "host": None},
        {"v": 1, "type": "remove_manual_device"},
        {"v": 1, "type": "remove_manual_device", "host": 3},
        {"v": 1, "type": "set_profile_override", "uuid": "u", "profile_id": 1},
        {"v": 1, "type": "set_profile_override", "profile_id": "gen3"},
        {"v": 1, "type": "set_profile_override", "uuid": "u"},
    ],
)
def test_bad_device_commands_are_invalid_data(data: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError):
        c.decode_command(data)


# ----------------------------------------------------------------------
# M4.1 tester additions: hostile input, privacy, snapshot folding, throttle properties.

SECRET_UNICODE = "/home/someone/private-☃.mkv"  # noqa: S105 (a path, not a password)
HOSTILE: list[object] = [
    None,
    True,
    False,
    0,
    -1,
    10**400,
    -(10**400),
    1e308,
    -0.0,
    "",
    SECRET_UNICODE,
    "a\x00b",
    [],
    [SECRET_UNICODE],
    {},
    {"v": 1},
    [[[]]],
]
# JSON text cannot carry NaN/Infinity through json.loads(strict) but Python's loader accepts the
# literals, so a hand-built dict can too.
HOSTILE_FLOATS = [float("nan"), float("inf"), float("-inf")]


def _paths(value: object, prefix: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    """Paths of every field below the top-level ``v``/``type`` keys."""
    found: list[tuple[object, ...]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if not prefix and key in ("v", "type"):
                continue
            found.append((*prefix, key))
            found += _paths(item, (*prefix, key))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            found.append((*prefix, i))
            found += _paths(item, (*prefix, i))
    return found


def _set(data: Any, path: tuple[object, ...], value: object) -> Any:
    data = copy.deepcopy(data)
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return data


def _mutations() -> list[tuple[str, dict[str, Any], tuple[object, ...], object]]:
    out = []
    for msg in (*COMMAND_SAMPLES, *EVENT_SAMPLES):
        data = msg.to_dict()
        for path in _paths(data):
            for bad in (*HOSTILE, *HOSTILE_FLOATS):
                out.append((msg.TYPE, data, path, bad))
    return out


MUTATIONS = _mutations()


def test_mutation_corpus_is_big_enough() -> None:
    assert len(MUTATIONS) > 2000


def test_every_hostile_value_at_every_field_is_a_clean_rejection_or_a_valid_message() -> None:
    accepted = 0
    for type_tag, data, path, bad in MUTATIONS:
        mutated = _set(data, path, bad)
        decode = c.decode_command if type_tag in c.COMMANDS else e.decode_event
        try:
            message = decode(mutated)
        except InvalidDataError as err:
            assert SECRET_UNICODE not in str(err), (type_tag, path)
            assert "\x00" not in str(err)
            continue
        # accepted: it must be a real, re-encodable message (no half-built objects)
        accepted += 1
        assert decode(message.to_dict()) == message
    assert accepted > 0


# --- version and envelope ---------------------------------------------------------------------


@pytest.mark.parametrize("version", [1.0, 1.5, "1", None, True, [], float("nan")])
def test_version_must_be_an_int(version: object) -> None:
    with pytest.raises(InvalidDataError) as info:
        c.decode_command({"v": version, "type": "play"})
    assert not isinstance(info.value, ProtocolVersionError)


def test_version_is_checked_before_type_and_fields() -> None:
    with pytest.raises(ProtocolVersionError):
        c.decode_command({"v": 2, "type": "nope", "junk": object()})
    with pytest.raises(ProtocolVersionError):
        e.decode_event({"v": 2, "type": "snapshot", "state": 5})


def test_newer_peer_with_unknown_keys_and_same_version_still_decodes() -> None:
    data = FULL_SNAPSHOT.to_dict()
    data["future"] = {"x": 1}
    data["queue"]["entries"][0]["future"] = [1]
    data["tracks"]["available"][0]["future"] = None
    assert e.decode_event(data) == FULL_SNAPSHOT


@pytest.mark.parametrize("data", [None, 5, "play", b"play", ["v", 1], ()])
def test_non_object_envelope(data: object) -> None:
    with pytest.raises(InvalidDataError):
        c.decode_command(data)
    with pytest.raises(InvalidDataError):
        e.decode_event(data)


@pytest.mark.parametrize(
    "text",
    [
        b"\xef\xbb\xbf{}",
        b"\xc3\x28",
        "[1,",
        "{'v':1}",
        '{"v":1,"type":"play"} trailing',
        "Infinity",
    ],
)
def test_bad_text_never_leaks_a_raw_exception(text: str | bytes) -> None:
    with pytest.raises(InvalidDataError):
        c.command_from_json(text)
    with pytest.raises(InvalidDataError):
        e.event_from_json(text)


def test_deeply_nested_but_valid_json_is_clean() -> None:
    text = '{"v":1,"type":"play","x":' + "[" * 50_000 + "]" * 50_000 + "}"
    with contextlib.suppress(InvalidDataError):  # a clean refusal is also acceptable
        assert c.command_from_json(text) == c.Play()


def test_nested_plan_errors_do_not_echo_values() -> None:
    for plan in (
        {"mode": SECRET_UNICODE},
        {"mode": "direct", "container": 5, "video_index": SECRET_UNICODE},
        SECRET_UNICODE,
        [SECRET_UNICODE],
    ):
        with pytest.raises(InvalidDataError) as info:
            e.decode_event({"v": 1, "type": "plan_changed", "plan": {"plan": plan}})
        assert SECRET_UNICODE not in str(info.value)
    plan_dict = PLAN.to_dict()
    plan_dict["reasons"] = [SECRET_UNICODE, 3]
    with pytest.raises(InvalidDataError) as info:
        e.decode_event({"v": 1, "type": "plan_changed", "plan": {"plan": plan_dict}})
    assert SECRET_UNICODE not in str(info.value)


# --- round trips ------------------------------------------------------------------------------


def test_odd_but_valid_values_round_trip() -> None:
    odd = [
        c.Seek(-0.0),
        c.Seek(1e308),
        c.Seek(5e-324),
        c.SelectAudio("\u202e\U0001f600x"),
        c.LoadFiles((Path("/a/é☃\U0001f600 b.mkv"), Path("rel/x")), 1),
        e.QueueChanged(e.QueueState((e.QueueEntry("i", 'q"\\\n\t\u2028\U0001f600', 0.0),), None)),
    ]
    for message in odd:
        decode = c.command_from_json if isinstance(message, c.Command) else e.event_from_json
        text = message.to_json()
        assert decode(text) == message
        assert decode(text.encode()) == message
        assert decode(message.to_json().encode("utf-8")) == message


def test_negative_zero_position_serialises_as_json_number() -> None:
    assert json.loads(c.Seek(-0.0).to_json())["position"] == 0


def test_large_queue_round_trips() -> None:
    entries = tuple(e.QueueEntry(f"i{n}", f"Title {n}", float(n)) for n in range(20_000))
    event = e.QueueChanged(e.QueueState(entries, "i5"))
    assert e.event_from_json(event.to_json()) == event


def _words(text: str) -> list[str]:
    return sorted(text.split())


def test_wire_tags_are_stable() -> None:
    """Changing a tag breaks every deployed client; record it in its feature/bugfix item first."""
    assert sorted(c.COMMANDS) == sorted(
        _words(
            "play pause stop seek next previous set_volume set_muted select_device load_files "
            "play_item select_audio select_subtitle set_subtitle_delay reload "
            # M5.2.3 playlist commands
            "create_playlist rename_playlist delete_playlist add_items play_next remove_items "
            "move_items sort_playlist dedupe_playlist remove_watched set_shuffle set_repeat "
            # M5.5.3 import and export
            "import_folder import_m3u export_m3u "
            # M5.6.2 settings
            "update_settings "
            # M6.8 manual device and profile override
            "add_manual_device set_profile_override "
            # M6.8.3 remove a manual device
            "remove_manual_device "
            # M7.8.2 add an external subtitle file
            "add_external_subtitle "
            # M11.21.3 host computer shutdown
            "power_off_now set_shutdown_after_current cancel_pending_shutdown "
            # FT2.6-FT2.7 web stream playback & episode switching
            "play_web_stream play_web_episode show_episode_tab "
            "clear_web_stream cancel_web_stream_wait"
        )
    )
    assert sorted(e.EVENTS) == sorted(
        _words(
            "state_changed position_changed devices_changed volume_changed queue_changed "
            "plan_changed tracks_changed settings_changed error snapshot playlists_changed "
            # M8.2 seek-preview sprite
            "thumbnails_changed "
            # M11.21.3 host computer shutdown
            "power_changed "
            # M11.34 path-free playing file info summary
            "media_changed "
            # FT2.6 web stream state
            "web_stream_changed"
        )
    )
    assert PROTOCOL_VERSION == 1
    assert sorted(e.Snapshot().to_dict()) == sorted(
        _words(
            "v type state progress devices volume queue plan tracks settings playlists thumbnails "
            "power media web_stream"
        )
    )
    assert sorted(e.PlayerState) == sorted(
        _words("disconnected connecting idle loading buffering playing paused finished")
    )


# --- defects found by the tester (T-1, T-2; regression tests) ------------------------------

BAD_NAME = Path(b"/m/caf\xe9.mkv".decode("utf-8", "surrogateescape"))  # a Latin-1 file name


def test_message_with_non_utf8_file_name_can_be_sent_as_utf8() -> None:
    c.LoadFiles((BAD_NAME,)).to_json().encode("utf-8")


def test_snapshot_with_non_utf8_file_name_can_be_sent_as_utf8() -> None:
    item = PlaylistItem("i1", BAD_NAME)
    snap = e.Snapshot(queue=e.QueueState((e.QueueEntry.from_item(item),), "i1"))
    snap.to_json().encode("utf-8")


def test_accepted_lone_surrogate_text_can_be_encoded_again() -> None:
    cmd = c.command_from_json('{"v":1,"type":"select_audio","track_id":"\\ud800"}')
    cmd.to_json().encode("utf-8")


@pytest.mark.parametrize("bad", [10**400, "x", True, None])
def test_constructor_with_bad_number_raises_invalid_data(bad: object) -> None:
    with pytest.raises(InvalidDataError):
        c.Seek(bad)  # type: ignore[arg-type]


def test_non_utf8_file_name_round_trips_exactly() -> None:
    cmd = c.LoadFiles((BAD_NAME,))
    assert c.command_from_json(cmd.to_json().encode("utf-8")) == cmd


BAD_NUMBERS: list[object] = [
    10**400,
    -(10**400),
    "x",
    "1",
    True,
    False,
    None,
    float("nan"),
    float("inf"),
]


@pytest.mark.parametrize("bad", BAD_NUMBERS)
@pytest.mark.parametrize(
    "build",
    [
        lambda v: c.Seek(v),
        lambda v: c.SetVolume(v),
        lambda v: e.Progress(position=v),
        lambda v: e.Progress(duration=v),
        lambda v: e.Progress(buffered_start=v),
        lambda v: e.Progress(buffered_end=v),
        lambda v: e.VolumeState(level=v),
        lambda v: e.QueueEntry("i", "t", v),
        lambda v: e.EventThrottle(position_interval=v),
    ],
    ids=[
        "seek",
        "volume_cmd",
        "pos",
        "dur",
        "bstart",
        "bend",
        "vol_state",
        "entry_dur",
        "throttle",
    ],
)
def test_every_numeric_constructor_gives_only_invalid_data(build: Any, bad: Any) -> None:
    # None is a valid value for optional fields; everything else must be refused cleanly.
    try:
        build(bad)
    except InvalidDataError as exc:
        assert "expected" in str(exc)
    else:
        assert bad is None


def test_bad_number_error_does_not_echo_value() -> None:
    with pytest.raises(InvalidDataError) as info:
        c.Seek("secret-/home/x")  # type: ignore[arg-type]
    assert "secret" not in str(info.value)


def test_int_numbers_still_accepted() -> None:
    assert c.Seek(5).position == 5
    assert c.SetVolume(1).level == 1


MIXED = "a\ud800b\udce9c\U0001f600\udcff"


@pytest.mark.parametrize(
    "text", ["\udce9", "\ud800", "\udcff\udcfe", "x\udc80y", "\U0001f600", MIXED, "\\ud800", '"\\']
)
def test_text_with_odd_code_points_round_trips_as_utf8(text: str) -> None:
    cmd = c.SelectAudio(text)
    wire = cmd.to_json().encode("utf-8")
    assert wire.isascii()
    assert c.command_from_json(wire) == cmd
    assert c.command_from_json(wire.decode("ascii")) == cmd


@given(
    st.text(
        alphabet=st.characters(min_codepoint=1, codec="utf-8", exclude_categories=())
        | st.characters(min_codepoint=0xD800, max_codepoint=0xDFFF),
        min_size=1,
    )
)
@settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow])
def test_any_text_without_a_high_then_low_surrogate_pair_round_trips(text: str) -> None:
    # A literal high+low pair written as two escapes is indistinguishable from one astral char
    # (JSON limit); everything else must survive.
    import re

    if re.search("[\ud800-\udbff][\udc00-\udfff]", text):
        return
    cmd = c.SelectAudio(text)
    assert c.command_from_json(cmd.to_json().encode("utf-8")) == cmd


@given(st.binary(min_size=1, max_size=40).filter(lambda b: b"\x00" not in b and b"/" not in b))
@settings(max_examples=200)
def test_any_file_name_bytes_round_trip_through_load_and_snapshot(raw: bytes) -> None:
    name = Path("/m/" + raw.decode("utf-8", "surrogateescape"))
    cmd = c.LoadFiles((name,))
    assert c.command_from_json(cmd.to_json().encode("utf-8")) == cmd
    snap = e.Snapshot(queue=e.QueueState((e.QueueEntry.from_item(PlaylistItem("i", name)),), "i"))
    wire = snap.to_json().encode("utf-8")
    assert e.event_from_json(wire) == snap


def test_every_sample_message_serialises_to_ascii_and_round_trips_from_bytes() -> None:
    for sample in [*COMMAND_SAMPLES, *EVENT_SAMPLES, FULL_SNAPSHOT]:
        wire = sample.to_json().encode("ascii")
        decode = c.command_from_json if isinstance(sample, c.Command) else e.event_from_json
        assert decode(wire) == sample
        assert decode(wire.decode()) == sample


# --- privacy ----------------------------------------------------------------------------------


def test_snapshot_from_real_objects_leaks_no_host_path_or_file_name() -> None:
    device = Device("u-1", "TV", "192.0.2.77", port=8009, model_name="Chromecast")
    item = PlaylistItem("i1", Path("/home/someone/Films/Secret Film (2020).mkv"))
    titled = PlaylistItem("i2", Path("/home/someone/Films/other.mkv"), title="Nice")
    ext = ExternalSubtitle(Path("/home/someone/Films/Secret Film (2020).en.srt"), language="en")
    snap = e.Snapshot(
        devices=e.DeviceState((e.DeviceSummary.from_device(device),), "u-1"),
        queue=e.QueueState((e.QueueEntry.from_item(item), e.QueueEntry.from_item(titled)), "i1"),
        tracks=e.TrackState((e.Track.from_external(ext, 0),), subtitle_id="x:0"),
    )
    text = snap.to_json()
    for needle in ("192.0.2", "8009", "/home", "someone", "Films", ".srt", "other.mkv", "\\\\"):
        assert needle not in text, needle
    keys: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            keys.update(node)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    full = FULL_SNAPSHOT.to_dict()
    # M6.8.3 exception: the addresses the user typed are listed (offline state, removal)
    assert all(set(m) == {"host", "uuid"} for m in full["devices"].pop("manual"))
    walk(full)
    walk(snap.to_dict())
    assert not {k for k in keys if k in {"host", "ip", "address", "path", "paths", "file", "url"}}


def test_no_event_class_has_a_path_or_host_field() -> None:
    def fields_of(cls: type) -> set[str]:
        out = set()
        for f in dataclasses.fields(cls):  # type: ignore[arg-type]
            out.add(f.name)
            for arg in getattr(f.type, "__args__", ()):
                if dataclasses.is_dataclass(arg):
                    out |= fields_of(arg)
        return out

    for cls in e.EVENT_TYPES:
        assert not fields_of(cls) & {"host", "ip", "path", "paths", "port", "file", "token"}, cls


# --- snapshot folding ---------------------------------------------------------------------

SECTION_SAMPLES = [m for m in EVENT_SAMPLES if isinstance(m, e.SectionEvent)]


@given(st.lists(st.sampled_from(EVENT_SAMPLES), max_size=40))
def test_apply_is_last_write_wins_per_section(sequence: list[e.Event]) -> None:
    snap = e.Snapshot()
    for event in sequence:
        snap = snap.apply(event)
    # Fold the same sequence by hand: a snapshot resets everything, a section event sets one.
    expected: dict[str, Any] = {
        f.name: getattr(e.Snapshot(), f.name) for f in dataclasses.fields(e.Snapshot)
    }
    for event in sequence:
        if isinstance(event, e.Snapshot):
            expected = {f.name: getattr(event, f.name) for f in dataclasses.fields(e.Snapshot)}
        elif isinstance(event, e.SectionEvent):
            (field,) = dataclasses.fields(event)
            expected[field.name] = getattr(event, field.name)
    assert snap == e.Snapshot(**expected)


@pytest.mark.parametrize("event", SECTION_SAMPLES, ids=lambda m: m.TYPE)
def test_apply_keeps_other_sections_by_identity_and_does_not_mutate(event: e.SectionEvent) -> None:
    before = FULL_SNAPSHOT
    frozen_copy = copy.deepcopy(before)
    after = before.apply(event)
    (field,) = dataclasses.fields(event)
    for f in dataclasses.fields(e.Snapshot):
        if f.name != field.name:
            assert getattr(after, f.name) is getattr(before, f.name)
    assert before == frozen_copy
    assert after.apply(event) == after  # idempotent


def test_snapshot_event_replaces_everything_including_plan_back_to_none() -> None:
    assert FULL_SNAPSHOT.apply(e.Snapshot()) == e.Snapshot()
    assert FULL_SNAPSHOT.apply(e.PlanChanged(None)).plan is None


def test_decoded_events_apply_like_built_ones() -> None:
    for event in SECTION_SAMPLES:
        decoded = e.event_from_json(event.to_json())
        assert e.Snapshot().apply(decoded) == e.Snapshot().apply(event)


# --- throttle -------------------------------------------------------------------------------

ERR = e.ErrorOccurred("x")


@given(
    st.lists(
        st.tuples(st.sampled_from([POS, POS, POS, STATE, ERR, FULL_SNAPSHOT]), st.floats(0, 3)),
        max_size=300,
    ),
    st.floats(0, 5),
)
def test_throttle_invariants(script: list[tuple[e.Event, float]], interval: float) -> None:
    throttle = e.EventThrottle(interval)
    now = 0.0
    last_pass: float | None = None
    after_other = True
    for event, gap in script:
        now += gap
        admitted = throttle.admit(event, now)
        if not isinstance(event, e.PositionChanged):
            assert admitted  # state, error, snapshot: never held
            after_other = True
            continue
        if after_other:
            assert admitted  # first position after anything else is never held
        elif last_pass is not None and now - last_pass < interval:
            assert not admitted
        if admitted:
            last_pass = now
            after_other = False
        else:
            assert last_pass is not None and now - last_pass < interval


@given(st.lists(st.floats(0, 2), min_size=1, max_size=200))
def test_throttle_interval_zero_is_a_pass_through(gaps: list[float]) -> None:
    throttle = e.EventThrottle(0.0)
    now = 0.0
    for gap in gaps:
        now += gap
        assert throttle.admit(POS, now)


def test_throttle_boundaries() -> None:
    t = e.EventThrottle(1.0)
    assert t.admit(POS, 100.0)
    assert not t.admit(POS, 100.0)  # equal timestamp
    assert not t.admit(POS, 100.999999)
    assert t.admit(POS, 101.0)  # exactly one interval
    assert t.admit(STATE, 101.0)
    assert t.admit(POS, 101.0)  # same instant as a state event: let through
    assert not t.admit(POS, 101.5)


def test_throttle_instances_are_independent() -> None:
    a, b = e.EventThrottle(), e.EventThrottle()
    assert a.admit(POS, 0.0)
    assert not a.admit(POS, 0.1)
    assert b.admit(POS, 0.1)


def test_throttle_first_event_is_a_position_and_passes() -> None:
    assert e.EventThrottle().admit(POS, 0.0)
    assert e.EventThrottle().admit(POS, -5.0)


@settings(suppress_health_check=[HealthCheck.too_slow], max_examples=50)
@given(st.integers(1, 5000))
def test_throttle_bounds_position_rate_for_a_fast_producer(per_second: int) -> None:
    t = e.EventThrottle(1.0)
    passed = sum(t.admit(POS, n / per_second) for n in range(per_second * 10))
    assert 10 <= passed <= 11


# --- module boundary -------------------------------------------------------------------------


def test_import_is_warning_free_and_isolated() -> None:
    code = (
        "import sys\n"
        "import chromecastplaylist.core.commands, chromecastplaylist.core.events\n"
        "bad = [m for m in ('PySide6', 'pychromecast', 'aiohttp', 'zeroconf', 'ffmpeg')"
        " if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-W", "error", "-c", code], check=True)


def test_loads_returns_plain_objects() -> None:
    assert loads('{"a": [1, 2.5, null]}') == {"a": [1, 2.5, None]}


# --- M11.34: MediaSummary / VideoSummary / AudioSummary / MediaChanged ---------------------


def test_media_summary_dict_and_event_round_trips() -> None:
    assert MEDIA.video is not None and MEDIA.audio is not None
    assert e.VideoSummary.from_dict(MEDIA.video.to_dict()) == MEDIA.video
    assert e.AudioSummary.from_dict(MEDIA.audio.to_dict()) == MEDIA.audio
    assert e.MediaSummary.from_dict(MEDIA.to_dict()) == MEDIA
    # Optional fields default cleanly and unknown forward-compat keys are ignored
    minimal_video = e.VideoSummary.from_dict(
        {"codec": "h264", "width": 1920, "height": 1080, "future": 1}
    )
    assert minimal_video == e.VideoSummary("h264", 1920, 1080)
    minimal_audio = e.AudioSummary.from_dict({"codec": "aac", "channels": 2, "future": True})
    assert minimal_audio == e.AudioSummary("aac", 2)
    minimal_media = e.MediaSummary.from_dict({"container": "mp4", "size": 1024, "extra": "x"})
    assert minimal_media == e.MediaSummary("mp4", 1024)
    # Event + Snapshot round-trip through JSON
    for ev in (e.MediaChanged(MEDIA), e.MediaChanged(None), e.Snapshot(media=MEDIA)):
        assert e.decode_event(ev.to_dict()) == ev
        assert e.event_from_json(ev.to_json()) == ev
    # Snapshot.apply updates only media and clears cleanly to None
    snap = e.Snapshot().apply(e.MediaChanged(MEDIA))
    assert snap.media == MEDIA
    assert snap.apply(e.MediaChanged(None)).media is None


@pytest.mark.parametrize(
    "build",
    [
        lambda: e.VideoSummary.from_dict("not-an-object"),
        lambda: e.VideoSummary.from_dict({"codec": "h264", "width": -1, "height": 1080}),
        lambda: e.VideoSummary.from_dict({"codec": "h264", "width": True, "height": 1080}),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "bit_depth": 0}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "bit_depth": 64}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "fps": -24.0}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "fps": float("nan")}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "hdr": "hdr99"}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "bit_rate": -10}
        ),
        lambda: e.AudioSummary.from_dict({"codec": "aac", "channels": -1}),
        lambda: e.AudioSummary.from_dict({"codec": "aac", "channels": False}),
        lambda: e.AudioSummary.from_dict({"codec": "aac", "channels": 2, "sample_rate": -48000}),
        lambda: e.AudioSummary.from_dict({"codec": "aac", "channels": 2, "bit_rate": -1}),
        lambda: e.MediaSummary.from_dict({"container": "mkv", "size": -1}),
        lambda: e.MediaSummary.from_dict({"container": "mkv", "size": 10, "duration": -1.0}),
        lambda: e.MediaSummary.from_dict(
            {"container": "mkv", "size": 10, "duration": float("inf")}
        ),
        lambda: e.MediaSummary.from_dict({"container": "mkv", "size": 10, "chapter_count": -1}),
        lambda: e.MediaSummary.from_dict({"container": "mkv", "size": 10, "faststart": "yes"}),
        lambda: e.MediaSummary.from_dict({"container": "mkv", "size": 10, "video": "bad"}),
    ],
)
def test_media_summary_validation_rejects_bad_values(build: Any) -> None:
    with pytest.raises(InvalidDataError):
        build()


def test_media_summary_from_media_selection_and_edge_cases() -> None:
    v0 = VideoStream(
        index=0,
        codec="hevc",
        width=3840,
        height=2160,
        profile="Main 10",
        level=153,
        fps=23.976,
        bit_depth=10,
        hdr=HdrFormat.HDR10,
        bit_rate=14_000_000,
    )
    v3 = VideoStream(index=3, codec="h264", width=1280, height=720, level=31, fps=30.0)
    a1 = AudioStream(
        index=1, codec="eac3", channels=6, channel_layout="5.1", sample_rate=48000, language="en"
    )
    a2 = AudioStream(
        index=2,
        codec="aac",
        channels=2,
        channel_layout="stereo",
        sample_rate=44100,
        bit_rate=192000,
        language="fr",
        title="Commentary",
    )
    info = MediaInfo(
        path=Path("/private/secret_user/Downloads/hidden_movie_2026.mkv"),
        format_name="matroska,webm",
        size=1_234_567,
        duration=3661.0,
        bit_rate=2_500_000,
        video=(v0, v3),
        audio=(a1, a2),
        subtitles=(SubtitleStream(index=4, codec="subrip", is_text=True, language="en"),),
        chapters=(Chapter(0.0, 600.0, "Intro"), Chapter(600.0, 3661.0, "Main")),
        faststart=None,
    )
    # Picks active video & audio from PlayPlan
    plan = PlayPlan(PlayMode.DIRECT, "matroska", video_index=3, audio_index=2)
    summary = e.MediaSummary.from_media(info, plan, e.TrackState(audio_id="a:1"))
    assert summary.container == "matroska"
    assert summary.size == 1_234_567
    assert summary.duration == 3661.0
    assert summary.bit_rate == 2_500_000
    assert summary.chapter_count == 2
    assert summary.video is not None and summary.video.codec == "h264"
    assert summary.audio is not None and summary.audio.codec == "aac"
    assert summary.audio.language == "fr" and summary.audio.title == "Commentary"

    # Privacy: zero path, directory, or filename leakage in serialized MediaChanged / Snapshot
    for payload in (e.MediaChanged(summary).to_json(), e.Snapshot(media=summary).to_json()):
        for sensitive in ("/private", "secret_user", "Downloads", "hidden_movie_2026"):
            assert sensitive not in payload

    # plan=None: picks first video and selected tracks.audio_id (else first audio)
    from_tracks = e.MediaSummary.from_media(info, None, e.TrackState(audio_id="a:2"))
    assert from_tracks.video is not None and from_tracks.video.codec == "hevc"
    assert from_tracks.audio is not None and from_tracks.audio.codec == "aac"

    from_defaults = e.MediaSummary.from_media(info, None, e.TrackState())
    assert from_defaults.video is not None and from_defaults.video.codec == "hevc"
    assert from_defaults.audio is not None and from_defaults.audio.codec == "eac3"

    # Audio-only file (no video streams) -> video is None
    audio_only = MediaInfo(
        path=Path("/secret/music/track01.flac"),
        format_name="flac",
        size=42_000_000,
        duration=215.5,
        audio=(AudioStream(index=0, codec="flac", channels=2, sample_rate=44100),),
    )
    audio_plan = PlayPlan(PlayMode.DIRECT, "flac", video_index=None, audio_index=0)
    audio_summary = e.MediaSummary.from_media(audio_only, audio_plan, e.TrackState())
    assert audio_summary.video is None
    assert audio_summary.audio is not None and audio_summary.audio.codec == "flac"

    # Audio-only device plan on video file -> video is None
    audio_device_plan = PlayPlan(PlayMode.DIRECT, "mp4", video_index=None, audio_index=1)
    assert e.MediaSummary.from_media(info, audio_device_plan, e.TrackState()).video is None

    # Silent video (no audio streams) -> audio is None
    silent = MediaInfo(
        path=Path("/secret/clip.mp4"),
        format_name="mov,mp4,m4a,3gp,3g2,mj2",
        size=500_000,
        duration=10.0,
        video=(v0,),
        faststart=True,
    )
    silent_plan = PlayPlan(PlayMode.DIRECT, "mp4", video_index=0, audio_index=None)
    silent_summary = e.MediaSummary.from_media(silent, silent_plan, e.TrackState())
    assert silent_summary.container == "mp4" and silent_summary.faststart is True
    assert silent_summary.video is not None and silent_summary.audio is None

    # Non-UTF-8 / surrogate filenames and sensitive dirs never leak into serialized JSON
    weird = MediaInfo(
        path=Path("/home/private_user/SecretFolder") / os.fsdecode(b"movie_\xff_hidden.mkv"),
        format_name="matroska,webm",
        size=4096,
        duration=60.0,
        video=(v0,),
        audio=(a1,),
    )
    weird_summary = e.MediaSummary.from_media(weird, PlayPlan(PlayMode.DIRECT, "matroska", 0, 1))
    for payload in (
        e.MediaChanged(weird_summary).to_json(),
        e.Snapshot(media=weird_summary).to_json(),
    ):
        for leaked in ("private_user", "SecretFolder", "movie_", "\\udcff"):
            assert leaked not in payload


@pytest.mark.parametrize(
    "build",
    [
        lambda: e.VideoSummary.from_dict({"codec": "h264", "width": 1920, "height": False}),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "level": True}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "fps": float("-inf")}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "fps": 10**400}
        ),
        lambda: e.VideoSummary.from_dict(
            {"codec": "h264", "width": 1920, "height": 1080, "bit_rate": True}
        ),
        lambda: e.AudioSummary.from_dict({"codec": "aac", "channels": 2, "sample_rate": True}),
        lambda: e.AudioSummary.from_dict({"codec": "aac", "channels": 2, "bit_rate": False}),
        lambda: e.MediaSummary.from_dict({"container": "mp4", "size": True}),
        lambda: e.MediaSummary.from_dict({"container": "mp4", "size": 10, "duration": 10**400}),
        lambda: e.MediaSummary.from_dict({"container": "mp4", "size": 10, "chapter_count": True}),
        lambda: e.MediaSummary.from_dict({"container": "mp4", "size": 10, "bit_rate": -5}),
    ],
)
def test_media_summary_fuzz_rejects_bools_and_non_finite(build: Any) -> None:
    with pytest.raises(InvalidDataError):
        build()
