"""M3.4 subtitle delay: shift_vtt edge cases, the cached shifted file, the reload (M3.4.3)."""

import asyncio
import dataclasses
import logging
import os
import re
import time
from pathlib import Path

import aiohttp
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import subtitle_delay
from chromecastplaylist.core.cast_adapter import (
    CastEvent,
    DeviceInfo,
    LoadRequest,
    MediaStatus,
    TextTrack,
)
from chromecastplaylist.core.errors import (
    CastCommandError,
    CastTimeoutError,
    ChromecastPlaylistError,
    InvalidDataError,
    NotConnectedError,
    SubtitleReadError,
    SubtitleTooLargeError,
)
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.subtitle_delay import (
    MAX_DELAY_MS,
    reload_with_delay,
    shift_vtt,
    shifted_file,
)
from chromecastplaylist.core.subtitle_style import EdgeType, SubtitleStyle
from chromecastplaylist.core.subtitles import SubtitleCache
from fake_cast import FakeCastAdapter
from helpers.fetching_fake import FetchingFake
from script_modules import load_script

VTT = """WEBVTT
Kind: captions

NOTE a note --> with an arrow-like text 00:00:01.000

STYLE
::cue { color: yellow }

1
00:00:00.500 --> 00:00:01.500 align:start line:10%
first <i>line</i>

00:00:02.000 --> 00:00:04.000
second
two lines

intro
01:02:03.004 --> 01:02:05.000
late
"""


def cues(vtt: str) -> list[str]:
    return [line for line in vtt.split("\n") if " --> " in line and not line.startswith("NOTE")]


@pytest.mark.parametrize(
    ("offset", "expected"),
    [
        (
            0,
            [
                "00:00:00.500 --> 00:00:01.500 align:start line:10%",
                "00:00:02.000 --> 00:00:04.000",
                "01:02:03.004 --> 01:02:05.000",
            ],
        ),
        (
            1500,
            [
                "00:00:02.000 --> 00:00:03.000 align:start line:10%",
                "00:00:03.500 --> 00:00:05.500",
                "01:02:04.504 --> 01:02:06.500",
            ],
        ),
        (  # first cue starts before 0: start clamps to 0, end stays
            -1000,
            [
                "00:00:00.000 --> 00:00:00.500 align:start line:10%",
                "00:00:01.000 --> 00:00:03.000",
                "01:02:02.004 --> 01:02:04.000",
            ],
        ),
        (  # first cue ends exactly at 0: dropped
            -1500,
            ["00:00:00.500 --> 00:00:02.500", "01:02:01.504 --> 01:02:03.500"],
        ),
        (  # cue spanning 0 after the shift keeps its tail
            -3999,
            ["00:00:00.000 --> 00:00:00.001", "01:01:59.005 --> 01:02:01.001"],
        ),
        (-4000, ["01:01:59.004 --> 01:02:01.000"]),
        (-MAX_DELAY_MS, ["00:52:03.004 --> 00:52:05.000"]),
        (
            MAX_DELAY_MS,
            [
                "00:10:00.500 --> 00:10:01.500 align:start line:10%",
                "00:10:02.000 --> 00:10:04.000",
                "01:12:03.004 --> 01:12:05.000",
            ],
        ),
    ],
)
def test_shift_moves_every_cue_and_clamps_at_zero(offset: int, expected: list[str]) -> None:
    assert cues(shift_vtt(VTT, offset)) == expected


def test_shift_keeps_everything_but_the_timing_lines() -> None:
    out = shift_vtt(VTT, 250)
    assert out.startswith("WEBVTT\nKind: captions\n\nNOTE a note --> with an arrow-like text")
    assert "STYLE\n::cue { color: yellow }" in out
    assert "1\n00:00:00.750 --> 00:00:01.750 align:start line:10%\nfirst <i>line</i>" in out
    assert "second\ntwo lines" in out and "intro\n01:02:03.254" in out
    assert out.endswith("late\n")


def test_dropped_cue_takes_its_id_and_text_along() -> None:
    out = shift_vtt(VTT, -1500)
    assert "first" not in out and "\n1\n" not in out
    assert out.startswith("WEBVTT\nKind: captions\n\nNOTE")


def test_every_cue_dropped_leaves_a_valid_header() -> None:
    assert shift_vtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\n", -2000) == "WEBVTT"


def test_short_stamps_and_crlf_are_read() -> None:
    vtt = "WEBVTT\r\n\r\n00:01.000 --> 00:02.500\r\nx\r\n"
    assert shift_vtt(vtt, 61_000) == "WEBVTT\n\n00:01:02.000 --> 00:01:03.500\nx\n"


def test_round_trip_without_clamping_is_identity() -> None:
    assert shift_vtt(shift_vtt(VTT, 5000), -5000) == VTT


@pytest.mark.parametrize("bad", [MAX_DELAY_MS + 1, -MAX_DELAY_MS - 1, 1.5, True, "100", None])
def test_bad_offsets_are_refused(bad: object) -> None:
    with pytest.raises(InvalidDataError):
        shift_vtt(VTT, bad)  # type: ignore[arg-type]


def test_shifted_file_is_cached_and_zero_is_the_source(tmp_path: Path) -> None:
    cache = SubtitleCache(tmp_path / "cache")
    src = tmp_path / "track.vtt"
    src.write_text(VTT, encoding="utf-8")
    assert shifted_file(cache, src, 0) == src
    first = shifted_file(cache, src, 2000)
    assert first.parent == cache.root and cues(first.read_text())[0].startswith("00:00:02.500")
    assert shifted_file(cache, src, 2000) == first
    assert shifted_file(cache, src, -2000) != first
    src.write_text(VTT.replace("late", "changed"), encoding="utf-8")  # new content: new copy
    assert "changed" in shifted_file(cache, src, 2000).read_text()


def test_shifted_file_errors_carry_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = SubtitleCache(tmp_path / "cache")
    with pytest.raises(SubtitleReadError):
        shifted_file(cache, tmp_path / "missing.vtt", 100)
    big = tmp_path / "big.vtt"
    big.write_text("WEBVTT\n")
    monkeypatch.setattr("chromecastplaylist.core.subtitle_delay.MAX_BYTES", 3)
    with pytest.raises(SubtitleTooLargeError):
        shifted_file(cache, big, 100)


DEVICE = DeviceInfo("uuid-1", "Fake", "127.0.0.1", 8009)
BIG = SubtitleStyle(2.0, "#FFFF00FF", EdgeType.DROP_SHADOW, "#000000FF")


async def _setup(tmp_path: Path) -> tuple[MediaServer, FakeCastAdapter, LoadRequest, Path]:
    """A playing LOAD: track 100 (active, from ``src``) and track 101, style BIG, paused."""
    media = tmp_path / "film.mp4"
    media.write_bytes(b"\0" * 64)
    src = tmp_path / "track.vtt"
    src.write_text(VTT, encoding="utf-8")
    server = MediaServer("127.0.0.1", allow_loopback=True)
    await server.start()
    adapter = FakeCastAdapter()
    await adapter.connect(DEVICE)
    media_url = server.add(media, "video/mp4")
    other = tmp_path / "other.vtt"
    other.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nother\n", encoding="utf-8")
    current = LoadRequest(
        media_url,
        "video/mp4",
        title="Film",
        start_position=3.0,
        autoplay=False,
        tracks=(
            TextTrack(100, server.add_subtitle(media_url, 100, src), "en", "English"),
            TextTrack(101, server.add_subtitle(media_url, 101, other), "fr"),
        ),
        active_track_ids=(100,),
        style=BIG,
    )
    await adapter.load(current)
    return server, adapter, current, src


async def _fetch(url: str) -> str:
    async with aiohttp.ClientSession() as http, http.get(url) as response:
        assert response.status == 200
        return await response.text()


async def test_reload_keeps_everything_but_position_and_track_url(tmp_path: Path) -> None:
    server, adapter, current, src = await _setup(tmp_path)
    try:
        cache = SubtitleCache(tmp_path / "cache")
        loaded = await reload_with_delay(server, adapter, cache, current, 100, src, 1000, 42.5)
        assert adapter.loads[-1] == loaded and len(adapter.loads) == 2
        assert loaded.start_position == 42.5 and adapter.position == 42.5
        new, other = loaded.tracks
        old_url = current.tracks[0].url
        assert new.url != old_url and new.url.startswith(old_url + "?v=")
        assert (new.track_id, new.language, new.name) == (100, "en", "English")
        assert other == current.tracks[1]  # the other track is untouched
        assert loaded == dataclasses.replace(
            current, start_position=42.5, tracks=(new, other)
        )  # same media URL, title, autoplay, active track and style
        assert adapter.active_tracks == (100,) and adapter.style == BIG
        assert cues(await _fetch(new.url))[0].startswith("00:00:01.500 --> 00:00:02.500")
        assert not [c for c in adapter.calls if c[0] == "set_active_tracks"]
    finally:
        await server.stop()


async def test_repeated_delays_are_absolute_and_each_gets_a_new_url(tmp_path: Path) -> None:
    server, adapter, current, src = await _setup(tmp_path)
    try:
        cache = SubtitleCache(tmp_path / "cache")
        urls = {current.tracks[0].url}

        async def provide() -> Path:  # a provider source works too
            return src

        for offset, first in ((1000, "00:00:01.500"), (500, "00:00:01.000"), (0, None)):
            current = await reload_with_delay(
                server, adapter, cache, current, 100, provide, offset, 10.0
            )
            body = await _fetch(current.tracks[0].url)
            assert body == VTT if first is None else cues(body)[0].startswith(first)
            urls.add(current.tracks[0].url)
        assert len(urls) == 4  # offset 0 also reloads under a new URL
        assert len(adapter.loads) == 4
    finally:
        await server.stop()


async def test_bad_input_changes_nothing(tmp_path: Path) -> None:
    server, adapter, current, src = await _setup(tmp_path)
    try:
        cache = SubtitleCache(tmp_path / "cache")
        cases: list[tuple[int, Path, int, float, type[Exception]]] = [
            (100, src, MAX_DELAY_MS + 1, 1.0, InvalidDataError),
            (100, src, 100, -1.0, InvalidDataError),
            (100, src, 100, float("nan"), InvalidDataError),
            (999, src, 100, 1.0, InvalidDataError),  # not a track of this media
            (100, tmp_path / "gone.vtt", 100, 1.0, SubtitleReadError),
        ]
        for track, source, offset, position, error in cases:
            with pytest.raises(error):
                await reload_with_delay(
                    server, adapter, cache, current, track, source, offset, position
                )
        assert await _fetch(current.tracks[0].url) == VTT
        server.revoke(current.url)  # media gone: its tracks are gone too
        with pytest.raises(InvalidDataError):
            await reload_with_delay(server, adapter, cache, current, 100, src, 100, 1.0)
        assert len(adapter.loads) == 1
    finally:
        await server.stop()


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (CastTimeoutError("t"), "cast_timeout"),
        (NotConnectedError("n"), "cast_not_connected"),
        (RuntimeError("/home/someone/secret path"), "cast_command_failed"),
    ],
)
async def test_failed_reload_serves_the_old_track_and_raises_a_code(
    tmp_path: Path, error: Exception, code: str
) -> None:
    server, adapter, current, src = await _setup(tmp_path)
    try:
        cache = SubtitleCache(tmp_path / "cache")
        await reload_with_delay(server, adapter, cache, current, 100, src, 2000, 5.0)
        shifted = await _fetch(current.tracks[0].url)  # same server key: now the +2 s copy

        async def fail(_request: LoadRequest) -> None:
            raise error

        adapter.load = fail  # type: ignore[method-assign]
        with pytest.raises(ChromecastPlaylistError) as caught:
            await reload_with_delay(server, adapter, cache, current, 100, src, -1000, 6.0)
        assert caught.value.code == code and "secret" not in str(caught.value)
        assert caught.value.__cause__ is None or caught.value is error
        assert await _fetch(current.tracks[0].url) == shifted  # the old file, not the -1 s one
    finally:
        await server.stop()


async def test_cancelled_reload_serves_the_old_track(tmp_path: Path) -> None:
    server, adapter, current, src = await _setup(tmp_path)
    try:
        cache = SubtitleCache(tmp_path / "cache")
        started = asyncio.Event()

        async def hang(_request: LoadRequest) -> None:
            started.set()
            await asyncio.Event().wait()

        adapter.load = hang  # type: ignore[method-assign]
        task = asyncio.create_task(
            reload_with_delay(server, adapter, cache, current, 100, src, 3000, 6.0)
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _fetch(current.tracks[0].url) == VTT
    finally:
        await server.stop()


def test_shifted_file_does_not_block_on_a_fifo(tmp_path: Path) -> None:
    import os

    fifo = tmp_path / "fifo.vtt"
    os.mkfifo(fifo)
    with pytest.raises(SubtitleReadError):
        shifted_file(SubtitleCache(tmp_path / "cache"), fifo, 100)
    with pytest.raises(SubtitleReadError):
        shifted_file(SubtitleCache(tmp_path / "cache"), tmp_path, 100)


# ----------------------------------------------------------------------
# M3.4.3 tester additions: try to break reload_with_delay, the /sub query handling and
# MediaServer.subtitle_source.

SHORT_VTT = "WEBVTT\n\n00:00:10.000 --> 00:00:12.000\nhello\n"
OTHER = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nother\n"
STYLE = SubtitleStyle(2.0, "#FFFF00FF", EdgeType.DROP_SHADOW, "#000000FF")


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.server = MediaServer("127.0.0.1", allow_loopback=True)
        self.adapter = FakeCastAdapter()
        self.cache = SubtitleCache(tmp / "cache")
        self.src = tmp / "track.vtt"
        self.other = tmp / "other.vtt"
        self.current: LoadRequest

    async def start(self) -> "Rig":
        media = self.tmp / "film.mp4"
        media.write_bytes(b"\0" * 64)
        self.src.write_text(SHORT_VTT, encoding="utf-8")
        self.other.write_text(OTHER, encoding="utf-8")
        await self.server.start()
        await self.adapter.connect(DEVICE)
        url = self.server.add(media, "video/mp4")
        self.current = LoadRequest(
            url,
            "video/mp4",
            title="Film",
            start_position=3.0,
            autoplay=False,
            tracks=(
                TextTrack(100, self.server.add_subtitle(url, 100, self.src), "en"),
                TextTrack(101, self.server.add_subtitle(url, 101, self.other), "fr"),
            ),
            active_track_ids=(100,),
            style=STYLE,
        )
        await self.adapter.load(self.current)
        return self

    async def reload(
        self, offset: int = 1000, position: float = 5.0, track: int = 100, source: object = None
    ) -> LoadRequest:
        return await reload_with_delay(
            self.server,
            self.adapter,
            self.cache,
            self.current,
            track,
            source or self.src,  # type: ignore[arg-type]
            offset,
            position,
        )

    async def stop(self) -> None:
        await self.server.stop()


@pytest.fixture
async def rig(tmp_path: Path):  # type: ignore[no-untyped-def]
    r = await Rig(tmp_path).start()
    try:
        yield r
    finally:
        await r.stop()


async def get(url: str) -> tuple[int, str]:
    async with aiohttp.ClientSession() as http, http.get(url) as response:
        return response.status, await response.text()


# --- position -----------------------------------------------------------------------------------


@pytest.mark.parametrize("position", [0, 0.0, 7, 1e9, 0.001])
async def test_position_edges_are_loaded_as_given(rig: Rig, position: float) -> None:
    loaded = await rig.reload(position=position)
    assert loaded.start_position == position and rig.adapter.position == position


@pytest.mark.parametrize("position", [-1.0, -1e-9, float("nan"), float("inf"), float("-inf")])
async def test_bad_position_sends_nothing_and_changes_nothing(rig: Rig, position: float) -> None:
    with pytest.raises(InvalidDataError):
        await rig.reload(position=position)
    assert len(rig.adapter.loads) == 1
    assert await get(rig.current.tracks[0].url) == (200, SHORT_VTT)


# --- offsets ------------------------------------------------------------------------------------


@pytest.mark.parametrize("offset", [MAX_DELAY_MS, -MAX_DELAY_MS, 0, 1, -1])
async def test_offsets_inside_the_limit_reload(rig: Rig, offset: int) -> None:
    loaded = await rig.reload(offset=offset)
    status, body = await get(loaded.tracks[0].url)
    assert status == 200 and body.startswith("WEBVTT")


@pytest.mark.parametrize("offset", [MAX_DELAY_MS + 1, -MAX_DELAY_MS - 1, True, 1.5, "100", None])
async def test_offsets_outside_the_limit_or_of_the_wrong_type(rig: Rig, offset: object) -> None:
    with pytest.raises(InvalidDataError):
        await rig.reload(offset=offset)  # type: ignore[arg-type]
    assert len(rig.adapter.loads) == 1 and await get(rig.current.tracks[0].url) == (200, SHORT_VTT)


async def test_negative_offset_that_drops_every_cue_still_serves_a_valid_file(rig: Rig) -> None:
    loaded = await rig.reload(offset=-MAX_DELAY_MS)
    assert await get(loaded.tracks[0].url) == (200, "WEBVTT")


# --- track ids ----------------------------------------------------------------------------------


async def test_track_served_but_not_in_current_is_refused(rig: Rig) -> None:
    rig.server.add_subtitle(rig.current.url, 102, rig.other)  # served, not in the LOAD
    with pytest.raises(InvalidDataError):
        await rig.reload(track=102)
    assert len(rig.adapter.loads) == 1


async def test_track_in_current_but_not_served_is_refused(rig: Rig) -> None:
    ghost = dataclasses.replace(
        rig.current,
        tracks=(*rig.current.tracks, TextTrack(102, rig.current.tracks[0].url)),
    )
    rig.current = ghost
    with pytest.raises(InvalidDataError):
        await rig.reload(track=102)
    assert len(rig.adapter.loads) == 1


@pytest.mark.parametrize("track", [0, -1, 10**12])
async def test_odd_track_ids_are_invalid_data(rig: Rig, track: int) -> None:
    with pytest.raises(InvalidDataError):
        await rig.reload(track=track)


# --- URL and query handling ---------------------------------------------------------------------


async def test_reloading_a_reloaded_request_does_not_stack_queries(rig: Rig) -> None:
    rig.current = await rig.reload(offset=1000)
    rig.current = await rig.reload(offset=2000)
    url = rig.current.tracks[0].url
    assert url.count("?") == 1 and url.count("v=") == 1
    base, query = url.split("?")
    assert base == rig.server.add_subtitle(
        rig.current.url, 100, rig.server.subtitle_source(rig.current.url, 100)
    )  # type: ignore[arg-type]
    assert len(query) == len("v=") + 8 and int(query[2:], 16) >= 0


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?",
        "?v=",
        "?v=zzz",
        "?v=1&v=2",
        "?v=../../etc/passwd",
        "?v=%00",
        "?" + "a" * 4000,
        "?v=%2e%2e%2f",
        "?x#frag",
    ],
)
async def test_subtitle_route_ignores_the_query(rig: Rig, query: str) -> None:
    base = rig.current.tracks[0].url
    assert await get(base + query) == (200, SHORT_VTT)


async def test_query_does_not_make_a_wrong_token_or_track_work(rig: Rig) -> None:
    url = rig.current.tracks[0].url
    host, rest = url.split("/sub/")
    token = rest.split("/")[0]
    for bad in (
        f"{host}/sub/{token}x/100.vtt?v=1",
        f"{host}/sub/{token}/999.vtt?v=1",
        f"{host}/sub/{token}%2f..%2f{token}/100.vtt?v=1",
        f"{host}/sub/{token}/100.vtt%00?v=1",
    ):
        status, body = await get(bad)
        assert status in (404, 400) and "hello" not in body, bad


async def test_query_cannot_select_another_track(rig: Rig) -> None:
    url = rig.current.tracks[0].url
    status, body = await get(url + "?track=101&id=101")
    assert (status, body) == (200, SHORT_VTT)


async def test_old_and_new_url_serve_the_same_new_file(rig: Rig) -> None:
    old = rig.current.tracks[0].url
    loaded = await rig.reload(offset=1000)
    new = loaded.tracks[0].url
    assert new != old
    status_new, body_new = await get(new)
    assert (status_new, await get(old)) == (200, (200, body_new))
    assert "00:00:11.000" in body_new


async def test_new_url_is_unpredictable(rig: Rig) -> None:
    seen = set()
    for _ in range(20):
        seen.add((await rig.reload(offset=0)).tracks[0].url)
    assert len(seen) == 20


# --- what stays untouched -----------------------------------------------------------------------


async def test_success_leaves_other_track_style_active_and_media_alone(rig: Rig) -> None:
    other_source = rig.server.subtitle_source(rig.current.url, 101)
    loaded = await rig.reload(offset=-500, position=9.0)
    assert rig.server.subtitle_source(rig.current.url, 101) is other_source
    assert await get(loaded.tracks[1].url) == (200, OTHER)
    assert loaded.url == rig.current.url and loaded.style == STYLE
    assert loaded.active_track_ids == (100,) and loaded.autoplay is False
    assert rig.adapter.style == STYLE and rig.adapter.active_tracks == (100,)
    assert [c for c in rig.adapter.calls if c[0] in ("set_active_tracks", "set_text_style")] == []


async def test_reloading_the_inactive_track_keeps_it_inactive(rig: Rig) -> None:
    loaded = await rig.reload(track=101, source=rig.other, offset=500)
    assert loaded.active_track_ids == (100,) and rig.adapter.active_tracks == (100,)
    assert loaded.tracks[0] == rig.current.tracks[0]
    assert "00:00:01.500" in (await get(loaded.tracks[1].url))[1]


async def test_no_active_track_stays_none(rig: Rig) -> None:
    rig.current = dataclasses.replace(rig.current, active_track_ids=())
    loaded = await rig.reload()
    assert loaded.active_track_ids == () and rig.adapter.active_tracks == ()


async def test_failure_leaves_everything_as_it_was(rig: Rig) -> None:
    other_source = rig.server.subtitle_source(rig.current.url, 101)
    src_source = rig.server.subtitle_source(rig.current.url, 100)

    async def fail(_r: LoadRequest) -> None:
        raise CastTimeoutError("t")

    rig.adapter.load = fail  # type: ignore[method-assign]
    with pytest.raises(CastTimeoutError):
        await rig.reload(offset=3000)
    assert rig.server.subtitle_source(rig.current.url, 100) is src_source
    assert rig.server.subtitle_source(rig.current.url, 101) is other_source
    assert rig.adapter.style == STYLE and rig.adapter.active_tracks == (100,)
    assert await get(rig.current.tracks[0].url) == (200, SHORT_VTT)


async def test_failure_restores_a_provider_by_identity(rig: Rig) -> None:
    async def provide() -> Path:
        return rig.src

    rig.server.add_subtitle(rig.current.url, 100, provide)

    async def fail(_r: LoadRequest) -> None:
        raise CastTimeoutError("t")

    rig.adapter.load = fail  # type: ignore[method-assign]
    with pytest.raises(CastTimeoutError):
        await rig.reload(offset=3000)
    assert rig.server.subtitle_source(rig.current.url, 100) is provide


# --- failure kinds ------------------------------------------------------------------------------


async def test_keyboard_interrupt_restores_and_propagates(rig: Rig) -> None:
    async def fail(_r: LoadRequest) -> None:
        raise KeyboardInterrupt

    rig.adapter.load = fail  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await rig.reload(offset=3000)
    assert await get(rig.current.tracks[0].url) == (200, SHORT_VTT)


async def test_another_coded_error_keeps_its_code(rig: Rig) -> None:
    async def fail(_r: LoadRequest) -> None:
        raise SubtitleReadError("x")

    rig.adapter.load = fail  # type: ignore[method-assign]
    with pytest.raises(ChromecastPlaylistError) as caught:
        await rig.reload(offset=3000)
    assert caught.value.code == "subtitle_read_failed" or isinstance(
        caught.value, SubtitleReadError
    )


async def test_provider_raising_a_coded_error_changes_nothing(rig: Rig) -> None:
    async def boom() -> Path:
        raise SubtitleReadError("no source")

    with pytest.raises(SubtitleReadError):
        await rig.reload(source=boom)
    assert len(rig.adapter.loads) == 1 and await get(rig.current.tracks[0].url) == (200, SHORT_VTT)


async def test_cancel_while_the_provider_runs_changes_nothing(rig: Rig) -> None:
    started = asyncio.Event()

    async def slow() -> Path:
        started.set()
        await asyncio.Event().wait()
        return rig.src

    task = asyncio.create_task(rig.reload(source=slow))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(rig.adapter.loads) == 1 and await get(rig.current.tracks[0].url) == (200, SHORT_VTT)


async def test_failed_load_with_a_revoked_media_still_raises_the_load_error(rig: Rig) -> None:
    """Stop during a reload: the media is revoked, then the LOAD fails. The caller must see the
    LOAD's coded error, not the ValueError of the restore."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def fail(_r: LoadRequest) -> None:
        started.set()
        await release.wait()
        raise CastTimeoutError("t")

    rig.adapter.load = fail  # type: ignore[method-assign]
    task = asyncio.create_task(rig.reload(offset=3000))
    await started.wait()
    rig.server.revoke(rig.current.url)
    release.set()
    with pytest.raises(CastTimeoutError):
        await task


async def test_cancel_with_a_revoked_media_still_raises_cancelled(rig: Rig) -> None:
    started = asyncio.Event()

    async def hang(_r: LoadRequest) -> None:
        started.set()
        await asyncio.Event().wait()

    rig.adapter.load = hang  # type: ignore[method-assign]
    task = asyncio.create_task(rig.reload(offset=3000))
    await started.wait()
    rig.server.revoke(rig.current.url)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_media_revoked_while_the_provider_runs_is_a_coded_error(rig: Rig) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow() -> Path:
        started.set()
        await release.wait()
        return rig.src

    task = asyncio.create_task(rig.reload(source=slow))
    await started.wait()
    rig.server.revoke(rig.current.url)
    release.set()
    with pytest.raises(ChromecastPlaylistError):
        await task
    assert len(rig.adapter.loads) == 1


# --- concurrency --------------------------------------------------------------------------------


async def test_concurrent_reloads_all_succeed_with_distinct_urls_and_one_final_file(
    rig: Rig,
) -> None:
    results = await asyncio.gather(*(rig.reload(offset=o) for o in range(100, 1100, 100)))
    assert len({r.tracks[0].url for r in results}) == len(results)
    status, body = await get(rig.current.tracks[0].url)
    assert status == 200 and body.count(" --> ") == 1
    assert len(rig.adapter.loads) == 1 + len(results)
    assert not list(rig.cache.root.glob("*.partial"))


async def test_concurrent_success_and_failure_never_raise_uncoded(rig: Rig) -> None:
    real = rig.adapter.load
    n = 0

    async def flaky(request: LoadRequest) -> None:
        nonlocal n
        n += 1
        await asyncio.sleep(0.01 * n)
        if n % 2 == 0:
            raise CastTimeoutError("t")
        await real(request)

    rig.adapter.load = flaky  # type: ignore[method-assign]
    results = await asyncio.gather(
        *(rig.reload(offset=o) for o in (100, 200, 300, 400)), return_exceptions=True
    )
    assert all(isinstance(r, (LoadRequest, CastTimeoutError)) for r in results)
    status, body = await get(rig.current.tracks[0].url)
    assert status == 200 and body.count(" --> ") == 1  # a consistent file, whichever won


# --- logs and error text ------------------------------------------------------------------------


async def test_no_secret_path_or_url_in_logs_or_error_text(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    ok = await rig.reload(offset=1000)

    async def fail(_r: LoadRequest) -> None:
        raise RuntimeError(f"boom {rig.tmp} {rig.current.url}")

    rig.adapter.load = fail  # type: ignore[method-assign]
    with pytest.raises(CastCommandError) as caught:
        await rig.reload(offset=2000)
    token = rig.current.url.rsplit("/", 1)[-1]
    query = ok.tracks[0].url.split("?v=")[1]
    texts = [r.getMessage() for r in caplog.records] + [str(caught.value), repr(caught.value)]
    for text in texts:
        assert str(rig.tmp) not in text and token not in text and query not in text, text
        assert "boom" not in text and "http" not in text, text
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


# --- MediaServer.subtitle_source ----------------------------------------------------------------


async def test_subtitle_source_lookups(rig: Rig) -> None:
    url = rig.current.url
    assert rig.server.subtitle_source(url, 100) == rig.src
    assert rig.server.subtitle_source(url, 101) == rig.other
    assert rig.server.subtitle_source(url, 102) is None
    assert rig.server.subtitle_source(url, 0) is None
    assert rig.server.subtitle_source(url + "x", 100) is None
    assert rig.server.subtitle_source("", 100) is None
    assert rig.server.subtitle_source("http://x/media/nope", 100) is None
    rig.server.add_subtitle(url, 100, rig.other)
    assert rig.server.subtitle_source(url, 100) == rig.other
    rig.server.revoke(url)
    assert rig.server.subtitle_source(url, 100) is None
    assert rig.server.subtitle_source(url, 101) is None


async def test_subtitle_source_after_clear(rig: Rig) -> None:
    rig.server.clear()
    assert rig.server.subtitle_source(rig.current.url, 100) is None


# ----------------------------------------------------------------------
# M3.4.3 tester round 2: revoke at every point of reload_with_delay (D1/D2 re-check) and the
# device script's session wait with stale PLAYING statuses (D3 re-check).

script = load_script("device_subtitle_delay")


async def test_revoke_during_the_executor_shift_is_a_coded_error(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    real = subtitle_delay.shifted_file
    loop = asyncio.get_running_loop()

    def slow(*a, **k):  # type: ignore[no-untyped-def]
        loop.call_soon_threadsafe(started.set)
        end = time.monotonic() + 5
        while not release_flag and time.monotonic() < end:
            time.sleep(0.01)
        return real(*a, **k)

    release_flag = False
    monkeypatch.setattr(subtitle_delay, "shifted_file", slow)
    task = asyncio.create_task(rig.reload(offset=2000))
    await started.wait()
    rig.server.revoke(rig.current.url)
    release_flag = True
    with pytest.raises(InvalidDataError):
        await task
    assert len(rig.adapter.loads) == 1


async def test_clear_during_the_provider_is_a_coded_error(rig: Rig) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def slow() -> Path:
        started.set()
        await release.wait()
        return rig.src

    task = asyncio.create_task(rig.reload(source=slow))
    await started.wait()
    rig.server.clear()
    release.set()
    with pytest.raises(InvalidDataError):
        await task
    assert len(rig.adapter.loads) == 1


async def test_revoke_before_the_call_is_a_coded_error(rig: Rig) -> None:
    rig.server.revoke(rig.current.url)
    with pytest.raises(InvalidDataError):
        await rig.reload()
    assert len(rig.adapter.loads) == 1


@pytest.mark.parametrize("how", ["revoke", "clear"])
@pytest.mark.parametrize(
    "error", [CastTimeoutError("t"), RuntimeError("boom"), TimeoutError()], ids=str
)
async def test_load_error_with_revoked_media_is_never_a_value_error(
    rig: Rig, how: str, error: Exception
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def fail(_r: LoadRequest) -> None:
        started.set()
        await release.wait()
        raise error

    rig.adapter.load = fail  # type: ignore[method-assign]
    task = asyncio.create_task(rig.reload(offset=3000))
    await started.wait()
    if how == "revoke":
        rig.server.revoke(rig.current.url)
    else:
        rig.server.clear()
    release.set()
    expected = type(error) if isinstance(error, CastTimeoutError) else CastCommandError
    with pytest.raises(expected) as info:
        await task
    assert not isinstance(info.value, ValueError)
    assert info.value.__cause__ is None


async def test_load_succeeds_after_a_revoke_returns_the_request(rig: Rig) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    real = rig.adapter.load

    async def slow(r: LoadRequest) -> None:
        started.set()
        await release.wait()
        await real(r)

    rig.adapter.load = slow  # type: ignore[method-assign]
    task = asyncio.create_task(rig.reload(offset=3000))
    await started.wait()
    rig.server.revoke(rig.current.url)
    release.set()
    result = await task  # nothing to undo; the caller owns the Stop
    assert result.tracks[0].url != rig.current.tracks[0].url


async def test_revoke_then_re_add_same_file_during_load_failure_leaves_new_media_alone(
    rig: Rig, tmp_path: Path
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def fail(_r: LoadRequest) -> None:
        started.set()
        await release.wait()
        raise CastTimeoutError("t")

    rig.adapter.load = fail  # type: ignore[method-assign]
    task = asyncio.create_task(rig.reload(offset=3000))
    await started.wait()
    old_url = rig.current.url
    rig.server.revoke(old_url)
    media = tmp_path / "film.mp4"
    new_url = rig.server.add(media, "video/mp4")
    new_sub = rig.server.add_subtitle(new_url, 100, rig.other)
    release.set()
    with pytest.raises(CastTimeoutError):
        await task
    assert rig.server.subtitle_source(old_url, 100) is None  # not resurrected
    assert rig.server.subtitle_source(new_url, 100) == rig.other
    assert (await get(new_sub))[1].startswith("WEBVTT")


async def test_coded_load_error_with_media_still_served_restores(rig: Rig) -> None:
    before = rig.server.subtitle_source(rig.current.url, 100)

    async def fail(_r: LoadRequest) -> None:
        raise CastTimeoutError("t")

    rig.adapter.load = fail  # type: ignore[method-assign]
    with pytest.raises(CastTimeoutError):
        await rig.reload(offset=3000)
    assert rig.server.subtitle_source(rig.current.url, 100) == before


# --- device script (D3) ---------------------------------------------------------------------


class StickyOldFake(FetchingFake):
    """After a reload LOAD the OLD session keeps reporting PLAYING; the new one follows."""

    hold = False

    def emit(self, event: CastEvent) -> None:
        if self.hold and isinstance(event, MediaStatus):
            return
        super().emit(event)

    async def load(self, request: LoadRequest) -> None:
        old = self.session_id
        self.hold = old is not None
        await super().load(request)
        self.hold = False
        if old is not None:
            self.emit(self._media(session_id=old))  # stale PLAYING, old id
            loop = asyncio.get_running_loop()
            loop.call_later(0.2, lambda: self.emit(self._media(session_id=old)))
            loop.call_later(0.8, lambda: self.emit(self._media()))


async def test_stale_old_session_playing_does_not_satisfy_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes: list[StickyOldFake] = []

    def make() -> StickyOldFake:
        fakes.append(StickyOldFake())
        return fakes[-1]

    monkeypatch.setattr(script, "PyChromecastAdapter", make)
    monkeypatch.setattr(script, "local_address_for", lambda _h: "127.0.0.1")
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01)
    assert summary["reload_on_delay_only"] and summary["position_kept"]
    phases = summary["phases"]
    assert [p["same_session"] for p in phases] == [True, False, False, True, True]


class NeverNewFake(FetchingFake):
    """The new session never reports PLAYING; the old one does, forever."""

    hold = False

    def emit(self, event: CastEvent) -> None:
        if self.hold and isinstance(event, MediaStatus):
            return
        super().emit(event)

    async def load(self, request: LoadRequest) -> None:
        old = self.session_id
        self.hold = old is not None
        await super().load(request)
        self.hold = False
        if old is not None:
            self.emit(self._media(session_id=old))


async def test_script_does_not_proceed_when_only_the_old_session_plays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(script, "PyChromecastAdapter", NeverNewFake)
    monkeypatch.setattr(script, "local_address_for", lambda _h: "127.0.0.1")
    with pytest.raises(TimeoutError):  # the script itself would wait up to 30 s, then exit
        await asyncio.wait_for(script.run("127.0.0.1", tmp_path / "work", 0.01), 8)


# --- clock clip: failure and hostile paths ----------------------------------------------------


async def test_prepare_with_a_failing_ffmpeg_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build without drawtext fails inside ffmpeg: the script says so and does not trace."""
    shim = tmp_path / "bin"
    shim.mkdir()
    fake = shim / "ffmpeg"
    fake.write_text("#!/bin/sh\necho \"No such filter: 'drawtext'\" >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}:/usr/bin:/bin")
    with pytest.raises(SystemExit, match="ffmpeg could not build the test clip"):
        await script.m33.prepare(tmp_path / "work", 3, fast=True, variant=script.CLIP)
    assert not (tmp_path / "work" / "m33.key").exists()  # a failed build is not remembered


async def test_prepare_in_a_hostile_work_dir_name(tmp_path: Path) -> None:
    """The work dir path is only ever an argv item; it never enters the drawtext filter."""
    hostile = tmp_path / "a'b:c,d\\e [x]=y;z %{eif:t:d} é 日本 ,fontfile=/etc/passwd"
    video, _ext = await script.m33.prepare(hostile, 2, fast=True, variant=script.CLIP)
    assert video.exists() and video.stat().st_size > 0
    argv = script.m33.build_command("ffmpeg", hostile / "e.srt", video, 2, variant=script.CLIP)
    assert str(hostile) not in argv[argv.index("-vf") + 1]


async def test_switching_between_the_m33_and_m34_clip_rebuilds_and_clears_the_cache(
    tmp_path: Path,
) -> None:
    work = tmp_path / "w"
    await script.m33.prepare(work, 2, fast=True)
    (work / "subtitle-cache").mkdir(exist_ok=True)
    (work / "subtitle-cache" / "stale").write_text("x")
    first = (work / "m33.key").read_text()
    _video, ext = await script.m33.prepare(work, 2, fast=True, variant=script.CLIP)
    assert (work / "m33.key").read_text() != first
    assert "SUB says 0" in ext.read_text(encoding="utf-8")
    assert not (work / "subtitle-cache" / "stale").exists()


# ----------------------------------------------------------------------
# M3.4 tester additions: try to break shift_vtt, the delay reload, the style model and its file.

STAMP = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})")


def stamp(ms: int) -> str:
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, milli = divmod(rest, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{milli:03d}"


def cue_lines(vtt: str) -> list[str]:
    return [ln for ln in vtt.split("\n") if " --> " in ln]


# --- shift_vtt: timing line forms ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        # tabs around the arrow are read (and written back as spaces); settings after the end kept
        ("00:00:01.000\t-->\t00:00:02.000\tline:0", "00:00:02.000 --> 00:00:03.000\tline:0"),
        ("1:00:01.000 --> 1:00:02.000", "01:00:02.000 --> 01:00:03.000"),
        ("100:00:01.000 --> 100:00:02.000", "100:00:02.000 --> 100:00:03.000"),
        ("00:01.000 --> 00:02.000", "00:00:02.000 --> 00:00:03.000"),
        ("59:59.999 --> 60:00.000", "01:00:00.999 --> 01:00:01.000"),
    ],
)
def test_timing_line_forms(src: str, expected: str) -> None:
    assert shift_vtt(f"WEBVTT\n\n{src}\nx\n", 1000) == f"WEBVTT\n\n{expected}\nx\n"


@pytest.mark.parametrize(
    "bad_line",
    [
        "00:00:01.00 --> 00:00:02.00",  # 2 ms digits: invalid VTT, must stay as it is
        "00:00:01,000 --> 00:00:02,000",  # SRT comma
        "00:00:01.000-->00:00:02.000",  # no spaces around the arrow
        "00:00:01.000 -> 00:00:02.000",
    ],
)
def test_invalid_timing_lines_are_left_alone(bad_line: str) -> None:
    vtt = f"WEBVTT\n\n{bad_line}\nx\n"
    assert shift_vtt(vtt, 1000) == vtt


def test_a_cue_id_that_looks_like_text_does_not_hide_the_timing_line() -> None:
    vtt = "WEBVTT\n\nid --> not a time\n00:00:01.000 --> 00:00:02.000\nx\n"
    assert shift_vtt(vtt, 500) == "WEBVTT\n\nid --> not a time\n00:00:01.500 --> 00:00:02.500\nx\n"


def test_a_timing_looking_line_in_cue_text_is_not_shifted() -> None:
    vtt = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:02.000\n00:00:09.000 --> 00:00:09.500\n"
    out = shift_vtt(vtt, 1000)
    assert out.endswith("\n00:00:09.000 --> 00:00:09.500\n")  # third line of the cue: text


def test_bom_blank_runs_and_missing_final_newline() -> None:
    vtt = "﻿WEBVTT\n\n\n\n\n00:00:01.000 --> 00:00:02.000\na\n\n\n\n00:00:03.000 --> 00:00:04.000\nb"
    out = shift_vtt(vtt, 1000)
    assert out.startswith("﻿WEBVTT\n\n00:00:02.000")
    assert out.endswith("00:00:04.000 --> 00:00:05.000\nb")  # no newline added


def test_lone_cr_and_crlf_line_ends() -> None:
    assert shift_vtt("WEBVTT\r\r00:00:01.000 --> 00:00:02.000\rx\r", 1000) == (
        "WEBVTT\n\n00:00:02.000 --> 00:00:03.000\nx\n"
    )


def test_empty_and_header_only_input() -> None:
    assert shift_vtt("", 1000) == ""
    assert shift_vtt("WEBVTT", -1000) == "WEBVTT"
    assert shift_vtt("WEBVTT\n", 1000) == "WEBVTT\n"


def test_long_digit_line_is_not_a_redos() -> None:
    line = "1" * 200_000
    vtt = f"WEBVTT\n\n{line}\n{line} --> x\n00:00:01.000 --> 00:00:02.000\n"
    start = time.perf_counter()
    shift_vtt(vtt, 1000)
    assert time.perf_counter() - start < 2


def test_large_file_shifts_quickly() -> None:
    cues = "".join(
        f"{i}\n{stamp(i * 2000)} --> {stamp(i * 2000 + 1500)}\ntext {i}\n\n" for i in range(20_000)
    )
    start = time.perf_counter()
    out = shift_vtt("WEBVTT\n\n" + cues, 1234)
    assert time.perf_counter() - start < 5
    assert len(cue_lines(out)) == 20_000


@pytest.mark.parametrize("offset", [MAX_DELAY_MS, -MAX_DELAY_MS, 1, -1])
def test_offsets_at_the_limit_are_accepted(offset: int) -> None:
    shift_vtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\n", offset)


@pytest.mark.parametrize(
    "bad", [MAX_DELAY_MS + 1, -MAX_DELAY_MS - 1, 10**30, float("nan"), 0.0, b"1"]
)
def test_offsets_past_the_limit_or_of_the_wrong_type(bad: object) -> None:
    with pytest.raises(InvalidDataError):
        shift_vtt("WEBVTT\n", bad)  # type: ignore[arg-type]


# --- shift_vtt: properties -----------------------------------------------------------------------


@st.composite
def vtts(draw: st.DrawFn) -> str:
    n = draw(st.integers(0, 12))
    parts = ["WEBVTT"]
    t = 0
    for i in range(n):
        t += draw(st.integers(0, 20_000))
        dur = draw(st.integers(1, 10_000))
        ident = f"{i}\n" if draw(st.booleans()) else ""
        parts.append(f"{ident}{stamp(t)} --> {stamp(t + dur)}\ncue {i}")
    return "\n\n".join(parts) + "\n"


@settings(max_examples=150, deadline=None)
@given(vtts(), st.integers(-MAX_DELAY_MS, MAX_DELAY_MS))
def test_property_never_grows_never_negative_text_kept(vtt: str, offset: int) -> None:
    out = shift_vtt(vtt, offset)
    assert len(cue_lines(out)) <= len(cue_lines(vtt))
    for line in cue_lines(out):
        start, end = (STAMP.fullmatch(s) for s in line.split(" --> "))
        assert start is not None and end is not None  # still valid stamps, never a minus sign
        h, m, s_, ms = end.groups()
        assert ((int(h or 0) * 60 + int(m)) * 60 + int(s_)) * 1000 + int(ms) > 0  # not an empty cue
    kept = iter(re.findall(r"cue \d+", vtt))
    assert all(c in kept for c in re.findall(r"cue \d+", out))  # a subsequence: order kept


@settings(max_examples=150, deadline=None)
@given(vtts(), st.integers(0, 100_000))
def test_property_round_trip_when_nothing_clamps(vtt: str, offset: int) -> None:
    assert shift_vtt(shift_vtt(vtt, offset), -offset) == vtt


@settings(max_examples=100, deadline=None)
@given(vtts(), st.integers(-MAX_DELAY_MS, MAX_DELAY_MS))
def test_property_shift_is_deterministic_and_zero_is_identity(vtt: str, offset: int) -> None:
    assert shift_vtt(vtt, offset) == shift_vtt(vtt, offset)
    assert shift_vtt(vtt, 0) == vtt


# --- shifted_file / reload_with_delay ----------------------------------------------------------


async def _rig(tmp_path: Path) -> tuple[MediaServer, FakeCastAdapter, str, Path, SubtitleCache]:
    media = tmp_path / "film.mp4"
    media.write_bytes(b"\0" * 64)
    src = tmp_path / "track.vtt"
    src.write_text(SHORT_VTT, encoding="utf-8")
    server = MediaServer("127.0.0.1", allow_loopback=True)
    await server.start()
    adapter = FakeCastAdapter()
    await adapter.connect(DEVICE)
    return server, adapter, server.add(media, "video/mp4"), src, SubtitleCache(tmp_path / "cache")


def _current(server: MediaServer, media_url: str, src: Path) -> LoadRequest:
    url = server.add_subtitle(media_url, 100, src)
    return LoadRequest(
        media_url, "video/mp4", tracks=(TextTrack(100, url),), active_track_ids=(100,)
    )


async def test_delay_is_absolute_not_cumulative(tmp_path: Path) -> None:
    server, adapter, media_url, src, cache = await _rig(tmp_path)
    try:
        current = _current(server, media_url, src)
        for offset, first in (
            (1000, "00:00:11.000"),
            (500, "00:00:10.500"),
            (-500, "00:00:09.500"),
        ):
            current = await reload_with_delay(
                server, adapter, cache, current, 100, src, offset, 1.0
            )
            assert (await _fetch(current.tracks[0].url)).split("\n")[2].startswith(first)
    finally:
        await server.stop()


async def test_revoked_media_url_sends_nothing_to_the_device(tmp_path: Path) -> None:
    server, adapter, media_url, src, cache = await _rig(tmp_path)
    try:
        current = _current(server, media_url, src)
        server.revoke(media_url)
        with pytest.raises(InvalidDataError):
            await reload_with_delay(server, adapter, cache, current, 100, src, 500, 1.0)
        assert adapter.loads == []
    finally:
        await server.stop()


async def test_failing_provider_changes_nothing(tmp_path: Path) -> None:
    server, adapter, media_url, src, cache = await _rig(tmp_path)
    try:
        current = _current(server, media_url, src)

        async def boom() -> Path:
            raise SubtitleReadError("no source")

        with pytest.raises(SubtitleReadError):
            await reload_with_delay(server, adapter, cache, current, 100, boom, 500, 1.0)
        assert await _fetch(current.tracks[0].url) == SHORT_VTT and adapter.loads == []
    finally:
        await server.stop()


async def test_source_edited_between_calls_gets_a_new_copy(tmp_path: Path) -> None:
    server, adapter, media_url, src, cache = await _rig(tmp_path)
    try:
        current = _current(server, media_url, src)
        current = await reload_with_delay(server, adapter, cache, current, 100, src, 1000, 1.0)
        assert "00:00:11.000" in await _fetch(current.tracks[0].url)
        src.write_text("WEBVTT\n\n00:00:20.000 --> 00:00:21.000\nedited\n", encoding="utf-8")
        current = await reload_with_delay(server, adapter, cache, current, 100, src, 1000, 1.0)
        body = await _fetch(current.tracks[0].url)
        assert "00:00:21.000" in body and "edited" in body
    finally:
        await server.stop()


async def test_concurrent_calls_end_on_one_consistent_file(tmp_path: Path) -> None:
    server, adapter, media_url, src, cache = await _rig(tmp_path)
    try:
        current = _current(server, media_url, src)
        offsets = [100, 200, 300, 400, 500, 600, 700, 800]
        await asyncio.gather(
            *(reload_with_delay(server, adapter, cache, current, 100, src, o, 1.0) for o in offsets)
        )
        body = await _fetch(current.tracks[0].url)
        assert body.startswith("WEBVTT\n") and len(cue_lines(body)) == 1
        assert not list(cache.root.glob("*.partial"))
    finally:
        await server.stop()


def test_shifted_file_refuses_a_symlink_to_a_fifo(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    link = tmp_path / "link.vtt"
    link.symlink_to(fifo)
    with pytest.raises(SubtitleReadError):
        shifted_file(SubtitleCache(tmp_path / "c"), link, 100)


def test_invalid_utf8_source_is_replaced_not_fatal(tmp_path: Path) -> None:
    src = tmp_path / "t.vtt"
    src.write_bytes(b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n\xff\xfe bad\n")
    out = shifted_file(SubtitleCache(tmp_path / "c"), src, 1000).read_text(encoding="utf-8")
    assert "00:00:02.000 --> 00:00:03.000" in out


def test_no_temp_files_left_in_the_cache(tmp_path: Path) -> None:
    src = tmp_path / "t.vtt"
    src.write_text(SHORT_VTT, encoding="utf-8")
    cache = SubtitleCache(tmp_path / "c")
    for offset in (100, -100, 100, 0):
        shifted_file(cache, src, offset)
    assert not list(cache.root.glob("*.partial"))
    assert len(list(cache.root.glob("*.vtt"))) == 2  # +100 and -100; 0 is the source itself
