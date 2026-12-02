# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M2.6: seek-by-restart and the timeline offset.

The stream tests use a shell-script fake ffmpeg (it logs its pid and arguments, creates its output
and sleeps), the real ``MediaServer`` on loopback and ``FakeCastAdapter``. The tests at the end run
real ffmpeg on the generated fixtures (seek to 50 % of a remux and of a video transcode).
"""

import asyncio
import contextlib
import logging
import math
import os
import random
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

import aiohttp
import pytest

from chromecastplaylist.core import probe as probe_module
from chromecastplaylist.core import seek as seek_module
from chromecastplaylist.core.cast_adapter import LoadRequest
from chromecastplaylist.core.decision import plan as decide
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.encoders import target_level
from chromecastplaylist.core.errors import (
    BadInputError,
    CastError,
    FfmpegNotFoundError,
    InvalidDataError,
    MediaNotFoundError,
    ProbeError,
    ProbeTimeoutError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.probe import (
    MAX_OUTPUT_BYTES,
    first_packet_times,
    first_packets_command,
    probe,
)
from chromecastplaylist.core.seek import RestartingStream, TimelineMapper
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.transcode import (
    build_audio_transcode_command,
    build_remux_command,
    build_video_transcode_command,
    planned_audio_codec,
    with_progress,
    with_start,
)
from fake_cast import FakeCastAdapter
from helpers.seek import (  # noqa: F401
    CT,
    DEVICE,
    HAVE_FFMPEG,
    MEDIA,
    Fake,
    _fetch,
    _last_pts,
    _need,
    cast,
    fast_poll,
    posix_only,
    rplan,
    server,
    start_of,
    stream_for,
)

# ---- with_start (golden) ---------------------------------------------------------------------


def test_with_start_puts_ss_before_the_input() -> None:
    argv = build_remux_command(
        "ff", Path("/m/a.mkv"), Path("/t/o.mp4"), rplan(), audio_source_codec="aac", fragmented=True
    )
    started = with_start(argv, 12.5)
    at = argv.index("-i")
    assert started == [*argv[:at], "-ss", "12.500", *argv[at:]]
    assert argv.index("-i") == at  # the input list is not changed


def test_with_start_zero_is_the_unchanged_command() -> None:
    argv = ["ff", "-i", "/m/a.mkv", "/t/o.mp4"]
    assert with_start(argv, 0.0) == argv and with_start(argv, 0.0) is not argv


def test_with_start_survives_with_progress() -> None:
    argv = with_progress(with_start(["ff", "-v", "info", "-i", "/a", "/o"], 3))
    assert argv[argv.index("-ss") :] == ["-ss", "3.000", "-i", "/a", "/o"]


def test_with_start_rounds_to_milliseconds() -> None:
    assert with_start(["ff", "-i", "/a", "/o"], 1 / 3)[1:3] == ["-ss", "0.333"]


@pytest.mark.parametrize("bad", [-0.001, -5.0, math.nan, math.inf, -math.inf])
def test_with_start_rejects_bad_offsets(bad: float) -> None:
    with pytest.raises(InvalidDataError):
        with_start(["ff", "-i", "/a", "/o"], bad)


FRAG = "frag_keyframe+empty_moov+default_base_moof"


@pytest.mark.parametrize(
    ("audio_index", "codec", "before", "after"),
    [
        (1, "mp3", FRAG, FRAG + "+delay_moov"),  # D1: AVI/MP3 copy
        (None, None, FRAG, FRAG + "+delay_moov"),  # D1: video-only copy
        (1, "aac", FRAG + "+delay_moov", FRAG + "+delay_moov"),  # already there: not doubled
    ],
)
def test_with_start_keeps_the_copy_pre_roll_negative(
    audio_index: int | None, codec: str | None, before: str, after: str
) -> None:
    plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=audio_index)
    argv = build_remux_command(
        "ff", Path("/m/a.avi"), Path("/t/o.mp4"), plan, audio_source_codec=codec, fragmented=True
    )
    assert argv[argv.index("-movflags") + 1] == before
    started = with_start(argv, 15.0)
    assert started[started.index("-movflags") + 1] == after
    assert argv[argv.index("-movflags") + 1] == before  # the input list is not changed
    assert with_start(argv, 0.0) == argv  # no seek: golden command unchanged


def test_with_start_leaves_faststart_and_other_muxers_alone() -> None:
    plain = build_remux_command(
        "ff", Path("/m/a.avi"), Path("/t/o.mp4"), rplan(), audio_source_codec="mp3"
    )
    started = with_start(plain, 5.0)
    assert started[started.index("-movflags") + 1] == plain[plain.index("-movflags") + 1]
    mkv = ["ff", "-i", "/a", "-f", "matroska", "/o.mkv"]
    assert with_start(mkv, 5.0) == ["ff", "-ss", "5.000", "-i", "/a", "-f", "matroska", "/o.mkv"]


def test_with_start_needs_an_input() -> None:
    with pytest.raises(UnsupportedPlanError):
        with_start(["ff", "/o"], 1.0)


# ---- TimelineMapper (offset arithmetic) ------------------------------------------------------


@pytest.mark.parametrize(
    ("offset", "duration", "receiver", "media"),
    [
        (0.0, None, 0.0, 0.0),
        (0.0, None, 12.5, 12.5),
        (600.0, None, 0.0, 600.0),
        (600.0, None, 1.25, 601.25),
        (600.0, 1200.0, 700.0, 1200.0),  # past the end: clamped
        (600.0, 1200.0, -3.0, 600.0),  # a negative clock counts as 0
        (600.0, 1200.0, math.nan, 600.0),
        (600.0, 1200.0, math.inf, 600.0),
        (0.0, 0.0, 5.0, 0.0),
    ],
)
def test_to_media(offset: float, duration: float | None, receiver: float, media: float) -> None:
    assert TimelineMapper(offset, duration).to_media(receiver) == media


@pytest.mark.parametrize(
    ("offset", "duration", "media", "receiver"),
    [
        (0.0, None, 30.0, 30.0),
        (600.0, None, 630.0, 30.0),
        (600.0, None, 500.0, 0.0),  # before the offset
        (600.0, 1200.0, 5000.0, 600.0),
        (600.0, 1200.0, -1.0, 0.0),
    ],
)
def test_to_receiver(offset: float, duration: float | None, media: float, receiver: float) -> None:
    assert TimelineMapper(offset, duration).to_receiver(media) == receiver


def test_round_trip_inside_the_media() -> None:
    mapper = TimelineMapper(321.5, 3600.0)
    for media in (321.5, 400.0, 3599.0):
        assert mapper.to_media(mapper.to_receiver(media)) == pytest.approx(media)


@pytest.mark.parametrize(
    ("offset", "duration"), [(-1.0, None), (math.nan, None), (math.inf, None), (0.0, -1.0)]
)
def test_mapper_rejects_bad_values(offset: float, duration: float | None) -> None:
    with pytest.raises(InvalidDataError):
        TimelineMapper(offset, duration)


# ---- RestartingStream with a fake ffmpeg -----------------------------------------------------


async def status_of(url: str) -> int:
    async with aiohttp.ClientSession() as http, http.get(url) as resp:
        return resp.status


@posix_only
async def test_start_at_zero_loads_without_ss(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0, title="T")
    await stream.start()
    try:
        [(_, args)] = fake.runs()
        assert "-ss" not in args
        [load] = cast.loads
        assert load == LoadRequest(url=stream.url or "", content_type=CT, title="T")
        assert stream.generation == 1 and stream.mapper == TimelineMapper(0.0, 100.0)
    finally:
        await stream.stop()
    assert fake.alive() == [] and stream.url is None and stream.output is None


@posix_only
async def test_start_at_offset_for_resume(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=3600.0)
    await stream.start(at=1234.5)
    try:
        [(_, args)] = fake.runs()
        assert args[args.index("-ss") : args.index("-ss") + 3] == ["-ss", "1234.500", "-i"]
        [load] = cast.loads
        assert load.start_position == 0.0  # the output itself starts at the offset
        cast.position = 10.0
        status = cast._media()
        assert stream.position(status) == 1244.5
        assert stream.mapper.offset == 1234.5
    finally:
        await stream.stop()


@posix_only
async def test_seek_inside_the_written_part_restarts_and_never_sends_seek(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0)
    await stream.start()
    first_url, first_job = stream.url, stream.output
    assert first_url is not None and first_job is not None
    old_status = cast._media()
    await stream.seek(1.0)  # well inside what the fake has written: still a restart
    try:
        assert not first_job.job.running and first_job.job.stopped
        assert await status_of(first_url) == 404
        assert stream.url != first_url and await status_of(stream.url or "") == 200
        assert [start_of(a) for a in fake.alive()] == [1.0]
        assert [c[0] for c in cast.calls] == ["connect", "load", "load"]
        assert not any(c[0] == "seek" for c in cast.calls)
        assert stream.generation == 2 and stream.mapper.offset == 1.0
        assert stream.position(old_status) is None  # the older load's status is dropped
        assert stream.position(cast._media()) == 1.0
    finally:
        await stream.stop()
    assert fake.alive() == []


@posix_only
async def test_every_seek_restarts(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0)
    await stream.start()
    targets = [50.0, 50.0, 10.0, 0.0, 99.0]
    try:
        for target in targets:
            await stream.seek(target)
            assert [start_of(a) for a in fake.alive()] == [target]
        assert [start_of(a) for _, a in fake.runs()] == [0.0, *targets]
        assert len(cast.loads) == 1 + len(targets) and len({r.url for r in cast.loads}) == 6
        assert ("seek",) not in [c[:1] for c in cast.calls]
    finally:
        await stream.stop()


@posix_only
async def test_rapid_successive_seeks_cancel_the_previous_jobs(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0)
    await stream.start()
    targets = [10.0, 20.0, 30.0, 40.0, 50.0]
    await asyncio.gather(*(stream.seek(t) for t in targets))
    try:
        assert [start_of(a) for a in fake.alive()] == [50.0]
        assert cast.loads[-1].url == stream.url and stream.mapper.offset == 50.0
        assert len(cast.loads) == 2  # the start and the last seek; superseded seeks load nothing
        assert stream.generation == 6
        assert sorted(p.name for p in (tmp_path / "o").iterdir()) == [stream.output.job.output.name]  # type: ignore[union-attr]
    finally:
        await stream.stop()
    assert fake.alive() == [] and list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_rapid_seeks_while_files_appear_slowly(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    """Each job creates its file late, so every seek is superseded inside start_growing."""
    fake = Fake(tmp_path, file_line='sleep 0.2; printf a > "$last"; sleep 30')
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0)
    tasks = []
    for target in (5.0, 15.0, 25.0):
        tasks.append(asyncio.create_task(stream.seek(target)))
        await asyncio.sleep(0.05)
    await asyncio.gather(*tasks)
    try:
        assert [start_of(a) for a in fake.alive()] == [25.0]
        assert [r.url for r in cast.loads] == [stream.url]
    finally:
        await stream.stop()
    assert fake.alive() == []


class SlowLoadCast(FakeCastAdapter):
    """The first load waits until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.blocked = asyncio.Event()

    async def load(self, request: LoadRequest) -> None:
        if not self.blocked.is_set():
            self.blocked.set()
            await self.release.wait()
        await super().load(request)


@posix_only
async def test_loads_reach_the_device_in_call_order(tmp_path: Path, server: MediaServer) -> None:
    cast = SlowLoadCast()
    await cast.connect(DEVICE)
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0)  # type: ignore[arg-type]
    first = asyncio.create_task(stream.seek(10.0))
    await asyncio.wait_for(cast.blocked.wait(), 5)
    url10 = stream.url
    middle = asyncio.create_task(stream.seek(15.0))
    await asyncio.sleep(0.2)
    last = asyncio.create_task(stream.seek(20.0))
    await asyncio.sleep(0.2)
    cast.release.set()
    await asyncio.gather(first, middle, last)
    try:
        assert [r.url for r in cast.loads] == [url10, stream.url]  # 15 was superseded: no load
        assert [start_of(a) for a in fake.alive()] == [20.0]
        assert stream.mapper.offset == 20.0
    finally:
        await stream.stop()


@posix_only
async def test_stop_during_a_seek_leaves_nothing(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path, file_line='sleep 0.2; printf a > "$last"; sleep 30')
    stream = stream_for(fake, cast, server, tmp_path)
    task = asyncio.create_task(stream.seek(42.0))
    await asyncio.sleep(0.05)
    await stream.stop()
    await task
    assert fake.alive() == [] and cast.loads == [] and stream.url is None
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_cancelled_seek_leaves_nothing(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path, file_line='sleep 0.2; printf a > "$last"; sleep 30')
    stream = stream_for(fake, cast, server, tmp_path)
    task = asyncio.create_task(stream.seek(42.0))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)  # the fake would have created its file by now
    assert fake.alive() == [] and cast.loads == [] and stream.url is None


@posix_only
async def test_failed_load_stops_the_job(tmp_path: Path, server: MediaServer) -> None:
    cast = FakeCastAdapter()  # not connected: load raises NotConnectedError
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path)
    with pytest.raises(CastError):
        await stream.start(5.0)
    assert fake.alive() == [] and stream.url is None and stream.output is None


@posix_only
async def test_failed_job_start_keeps_no_state(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path, file_line='echo "Invalid data found when processing input" >&2; exit 1')
    stream = stream_for(fake, cast, server, tmp_path)
    with pytest.raises(BadInputError):
        await stream.seek(3.0)
    assert stream.url is None and cast.loads == [] and stream.mapper.offset == 0.0


@posix_only
@pytest.mark.parametrize("bad", [-1.0, math.nan, math.inf])
async def test_bad_target_changes_nothing(
    bad: float, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0)
    await stream.start(7.0)
    url = stream.url
    try:
        with pytest.raises(InvalidDataError):
            await stream.seek(bad)
        assert stream.url == url and stream.generation == 1
        assert [start_of(a) for a in fake.alive()] == [7.0]
    finally:
        await stream.stop()


@posix_only
async def test_target_past_the_end_is_clamped_to_the_duration(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = stream_for(fake, cast, server, tmp_path, duration=100.0)
    await stream.seek(500.0)
    try:
        assert [start_of(a) for a in fake.alive()] == [100.0] and stream.mapper.offset == 100.0
    finally:
        await stream.stop()


@posix_only
async def test_seek_on_the_live_pipe_fallback_restarts_too(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    stream = RestartingStream(
        cast, server, rplan(), fake.build, content_type=CT, out_dir=blocker / "sub"
    )
    await stream.start()
    assert stream.output is not None and stream.output.live
    first = stream.url
    await stream.seek(30.0)
    try:
        assert stream.output is not None and stream.output.live and stream.url != first
        assert [start_of(a) for a in fake.alive()] == [30.0]
        assert [c[0] for c in cast.calls] == ["connect", "load", "load"]
        async with aiohttp.ClientSession() as http, http.get(stream.url or "") as resp:
            assert resp.status == 200 and await resp.content.readexactly(4) == b"live"
        await asyncio.sleep(0.6)
        assert stream.mapper.offset == 30.0  # a pipe cannot be read back: the target stays
    finally:
        await stream.stop()
    assert fake.alive() == []


@posix_only
async def test_stop_ends_the_offset_measurement(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(
        tmp_path, file_line='printf %040d 0 > "$last"; sleep 30'
    )  # not an MP4: ffprobe fails
    stream = stream_for(fake, cast, server, tmp_path)
    await stream.seek(12.0)
    await asyncio.sleep(0.6)  # a few failed reads
    assert stream.mapper.offset == 12.0
    await stream.stop()
    pending = [t for t in asyncio.all_tasks() if "RestartingStream._measure" in repr(t.get_coro())]
    assert pending == [] and fake.alive() == [] and list((tmp_path / "o").iterdir()) == []


# ---- real ffmpeg: seek to 50 % lands within 2 s ----------------------------------------------


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("name", ["container_mkv.mkv", "video_hevc_8bit.mp4"])
async def test_seek_to_half_lands_within_two_seconds(
    name: str, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    src = _need(name)
    info = await probe(src)
    assert info.duration is not None
    profile = PROFILES["gen1_2"]
    if name.startswith("video_"):
        chosen = decide(info, profile)
        assert chosen.mode is PlayMode.VIDEO_TRANSCODE

        def build(out: Path | None) -> list[str]:
            return build_video_transcode_command(
                "ffmpeg", src, out, chosen, audio_source_codec=planned_audio_codec(info, chosen),
                fragmented=True, level=target_level(profile),
            )  # fmt: skip
    else:
        chosen = rplan()

        def build(out: Path | None) -> list[str]:
            return build_remux_command(
                "ffmpeg", src, out, chosen, audio_source_codec="aac", fragmented=True
            )

    stream = RestartingStream(
        cast, server, chosen, build, content_type=CT, duration=info.duration,
        out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    old = stream.output
    target = info.duration / 2
    await stream.seek(target)
    try:
        assert old is not None and old.job.stopped and not old.job.running
        assert stream.position(cast._media()) == pytest.approx(target)  # receiver clock at 0
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        # The output's time 0 (the receiver's currentTime 0, mapped to the offset) is the media
        # time where the end of the source and the end of the output line up.
        lands = await _last_pts(src) - await _last_pts(played)
        assert abs(lands - target) <= 2.0, (lands, target)
    finally:
        await stream.stop()


# ---- the measured offset (M2.6 D1 and device round) ------------------------------------------


def test_first_packets_command_is_safe() -> None:
    argv = first_packets_command("fp", Path("-odd.mp4"), 99)
    assert argv[:5] == ["fp", "-v", "error", "-protocol_whitelist", "file"]
    assert argv[argv.index("-read_intervals") + 1] == "%+#99"
    assert argv[-2] == "--" and Path(argv[-1]).is_absolute()


async def _long_gop_source(tmp_path: Path, suffix: str, acodec: str) -> Path:
    """12 s, 24 fps, a keyframe every 4 s (0, 4, 8 s)."""
    src = tmp_path / f"g4.{suffix}"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24",
        "-f", "lavfi", "-i", "sine", "-t", "12", "-c:v", "libx264", "-g", "96",
        "-keyint_min", "96", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", acodec, str(src),
    )  # fmt: skip
    assert await proc.wait() == 0
    return src


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_first_packet_times_sees_the_copy_pre_roll(tmp_path: Path) -> None:
    src = await _long_gop_source(tmp_path, "avi", "libmp3lame")
    plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    out = tmp_path / "o.mp4"
    argv = with_start(
        build_remux_command("ffmpeg", src, out, plan, audio_source_codec="mp3", fragmented=True),
        6.0,
    )
    proc = await asyncio.create_subprocess_exec(*argv)
    assert await proc.wait() == 0
    first = await first_packet_times(out)
    assert set(first) == {0, 1}
    assert first[0] == pytest.approx(-2.0, abs=0.05)  # keyframe at 4 s, target 6 s
    assert min(first.values()) == pytest.approx(-2.0, abs=0.05)
    (tmp_path / "ftyp.mp4").write_bytes(out.read_bytes()[:28])  # no moov yet
    with pytest.raises(ProbeError):
        await first_packet_times(tmp_path / "ftyp.mp4")


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize(("suffix", "acodec"), [("avi", "libmp3lame"), ("mkv", "aac")])
async def test_offset_is_the_earliest_packet_of_a_copy(
    suffix: str, acodec: str, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    """D1 and the device round: a Gen1's clock 0 is the keyframe before the target."""
    src = await _long_gop_source(tmp_path, suffix, acodec)
    codec = "mp3" if acodec == "libmp3lame" else "aac"

    def build(out: Path | None) -> list[str]:
        return build_remux_command(
            "ffmpeg", src, out, rplan(), audio_source_codec=codec, fragmented=True
        )

    stream = RestartingStream(
        cast, server, rplan(), build, content_type=CT, duration=12.0, out_dir=tmp_path / "o"
    )
    await stream.seek(6.0)
    try:
        for _ in range(100):
            if stream.mapper.offset != 6.0:
                break
            await asyncio.sleep(0.05)
        assert stream.mapper.offset == pytest.approx(4.0, abs=0.1)
        assert stream.position(cast._media()) == pytest.approx(4.0, abs=0.1)  # clock at 0
    finally:
        await stream.stop()


# ----------------------------------------------------------------------
# M2.6 tester additions: break the generation logic, hostile values, real ffmpeg on more media.
#
# Same helpers as ``test_seek.py`` (fake ffmpeg shell script, real ``MediaServer``,
# FakeCastAdapter).


class FakeDelayed:
    """Fake ffmpeg: logs ``<pid> <args>``, writes its output after ``delay`` s, keeps running."""

    def __init__(self, tmp_path: Path, *, delay: float = 0.0) -> None:
        self.log = tmp_path / "runs.log"
        self.path = tmp_path / "fake-ffmpeg"
        self.path.write_text(
            '#!/bin/sh\nfor a; do last="$a"; done\n'
            f'echo "$$ $*" >> "{self.log}"\n'
            'if [ "$last" = pipe:1 ]; then printf live; exec sleep 30; fi\n'
            f'sleep {delay}; printf a > "$last"; sleep 30\n'
        )
        self.path.chmod(0o755)

    def build(self, out: Path | None) -> list[str]:
        return build_remux_command(
            str(self.path), Path("/m/in.mkv"), out, rplan(), audio_source_codec="aac",
            fragmented=True,
        )  # fmt: skip

    def alive(self) -> list[float]:
        import os

        result = []
        if not self.log.exists():
            return result
        for line in self.log.read_text().splitlines():
            pid, _, args = line.partition(" ")
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                continue
            parts = args.split()
            result.append(float(parts[parts.index("-ss") + 1]) if "-ss" in parts else 0.0)
        return result


def make(
    fake: FakeDelayed, cast: FakeCastAdapter, server: MediaServer, tmp_path: Path, **kw: object
) -> RestartingStream:
    kw.setdefault("duration", 100.0)
    return RestartingStream(
        cast, server, rplan(), fake.build, content_type=CT, out_dir=tmp_path / "o", **kw
    )  # type: ignore[arg-type]


def out_files(tmp_path: Path) -> list[Path]:
    d = tmp_path / "o"
    return sorted(d.iterdir()) if d.exists() else []


class GateCast(FakeCastAdapter):
    """``load`` waits on a gate until released (to hold a seek inside its LOAD)."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()
        self.count = 0

    async def load(self, request: LoadRequest) -> None:
        self.entered.set()
        self.count += 1
        await self.gate.wait()
        await super().load(request)


# ---- stop / start interleavings ------------------------------------------------------------


@posix_only
async def test_start_after_stop_and_double_stop(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = FakeDelayed(tmp_path)
    stream = make(fake, cast, server, tmp_path)
    await stream.start(5.0)
    await stream.stop()
    await stream.stop()
    assert fake.alive() == [] and stream.url is None and out_files(tmp_path) == []
    await stream.start(9.0)
    try:
        assert fake.alive() == [9.0] and stream.mapper.offset == 9.0
        assert stream.generation == 4
    finally:
        await stream.stop()
    assert fake.alive() == [] and out_files(tmp_path) == []


@posix_only
async def test_stop_while_a_load_is_in_flight_then_it_completes(
    tmp_path: Path, server: MediaServer
) -> None:
    """stop() during LOAD: nothing alive, the device got one load of an URL that is now revoked."""
    cast = GateCast()
    await cast.connect(DEVICE)
    fake = FakeDelayed(tmp_path)
    stream = make(fake, cast, server, tmp_path)  # type: ignore[arg-type]
    task = asyncio.create_task(stream.seek(10.0))
    await asyncio.wait_for(cast.entered.wait(), 5)
    await stream.stop()
    cast.gate.set()
    await task
    assert fake.alive() == [] and stream.url is None and out_files(tmp_path) == []
    assert len(cast.loads) == 1


@posix_only
async def test_seek_cancelled_while_waiting_for_the_load_lock(
    tmp_path: Path, server: MediaServer
) -> None:
    cast = GateCast()
    await cast.connect(DEVICE)
    fake = FakeDelayed(tmp_path)
    stream = make(fake, cast, server, tmp_path)  # type: ignore[arg-type]
    a = asyncio.create_task(stream.seek(10.0))
    await asyncio.wait_for(cast.entered.wait(), 5)
    b = asyncio.create_task(stream.seek(20.0))  # waits for the lock behind a's LOAD
    await asyncio.sleep(0.3)
    assert fake.alive() == [20.0]
    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await b
    cast.gate.set()
    await a
    assert fake.alive() == [] and stream.url is None and out_files(tmp_path) == []
    assert cast.count == 1  # b never sent a LOAD


@posix_only
async def test_seek_cancelled_inside_its_own_load(tmp_path: Path, server: MediaServer) -> None:
    cast = GateCast()
    await cast.connect(DEVICE)
    fake = FakeDelayed(tmp_path)
    stream = make(fake, cast, server, tmp_path)  # type: ignore[arg-type]
    a = asyncio.create_task(stream.seek(10.0))
    await asyncio.wait_for(cast.entered.wait(), 5)
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a
    assert fake.alive() == [] and stream.url is None and out_files(tmp_path) == []
    # and the stream is usable again
    cast.gate.set()
    await stream.seek(30.0)
    try:
        assert fake.alive() == [30.0]
    finally:
        await stream.stop()


@posix_only
@pytest.mark.parametrize("cancel_after", [0.0, 0.001, 0.02, 0.05, 0.1, 0.2, 0.4])
async def test_cancel_at_every_point_of_a_seek(
    cancel_after: float, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = FakeDelayed(tmp_path, delay=0.15)
    stream = make(fake, cast, server, tmp_path)
    await stream.start(1.0)
    task = asyncio.create_task(stream.seek(50.0))
    await asyncio.sleep(cancel_after)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)
    alive = fake.alive()
    # either the seek finished first (one job at 50) or it was cancelled (none)
    assert alive in ([], [50.0]), alive
    assert len(out_files(tmp_path)) == len(alive)
    assert (stream.url is None) == (alive == [])
    await stream.stop()
    assert fake.alive() == [] and out_files(tmp_path) == []


@posix_only
@pytest.mark.parametrize("seed", range(12))
async def test_random_seek_start_stop_cancel_storm(
    seed: int, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    rng = random.Random(seed)  # noqa: S311
    fake = FakeDelayed(tmp_path, delay=rng.choice([0.0, 0.05, 0.15]))
    stream = make(fake, cast, server, tmp_path)
    tasks: list[asyncio.Task[None]] = []
    for _ in range(14):
        op = rng.choice(["seek", "seek", "seek", "start", "stop"])
        if op == "stop":
            tasks.append(asyncio.create_task(stream.stop()))
        else:
            fn = stream.seek if op == "seek" else stream.start
            tasks.append(asyncio.create_task(fn(rng.uniform(0, 100))))
        await asyncio.sleep(rng.choice([0, 0, 0.01, 0.05]))
        if rng.random() < 0.25:
            rng.choice(tasks).cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for r in results:
        assert r is None or isinstance(r, asyncio.CancelledError), r
    await asyncio.sleep(0.2)
    alive = fake.alive()
    assert len(alive) <= 1, alive
    assert len(out_files(tmp_path)) == len(alive)
    if stream.url is None:
        assert alive == []
    else:
        assert len(alive) == 1 and stream.mapper.offset == pytest.approx(alive[0], abs=1e-3)
        async with aiohttp.ClientSession() as http, http.get(stream.url) as resp:
            assert resp.status == 200
    assert not any(c[0] == "seek" for c in cast.calls)
    await stream.stop()
    assert fake.alive() == [] and out_files(tmp_path) == []


@posix_only
async def test_live_pipe_seek_superseded_by_a_newer_seek(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = FakeDelayed(tmp_path)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    stream = RestartingStream(
        cast, server, rplan(), fake.build, content_type=CT, duration=100.0, out_dir=blocker / "s"
    )
    await asyncio.gather(*(stream.seek(t) for t in (5.0, 6.0, 7.0, 8.0)))
    try:
        assert fake.alive() == [8.0]
        assert stream.output is not None and stream.output.live
        assert not any(c[0] == "seek" for c in cast.calls)
        assert [r.url for r in cast.loads] == [stream.url]
    finally:
        await stream.stop()
    assert fake.alive() == []


@posix_only
async def test_failed_start_leaves_no_file_in_out_dir(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = FakeDelayed(tmp_path)
    fake.path.write_text('#!/bin/sh\necho "Invalid data found when processing input" >&2\nexit 1\n')
    stream = make(fake, cast, server, tmp_path)
    with pytest.raises(BadInputError):
        await stream.seek(3.0)
    assert out_files(tmp_path) == [] and stream.url is None


# ---- hostile values ------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -1.0, -1e-9])
async def test_hostile_status_time_maps_to_the_offset(
    bad: float, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = FakeDelayed(tmp_path)
    stream = make(fake, cast, server, tmp_path)
    await stream.start(40.0)
    try:
        status = cast._media()
        import dataclasses

        hostile = dataclasses.replace(status, current_time=bad)
        pos = stream.position(hostile)
        assert pos is not None
        assert pos == 40.0  # not finite or negative counts as 0 (documented)
        none_id = dataclasses.replace(status, content_id=None)
        assert stream.position(none_id) is None
    finally:
        await stream.stop()


@posix_only
@pytest.mark.parametrize("target", [1e300, 1e15, 0.0004, 5e-324])
async def test_extreme_finite_targets(
    target: float, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = FakeDelayed(tmp_path)
    stream = make(fake, cast, server, tmp_path)  # duration 100: clamped
    await stream.seek(target)
    try:
        assert fake.alive() in ([100.0], [0.0])
        assert 0 <= stream.mapper.offset <= 100
    finally:
        await stream.stop()


@posix_only
async def test_huge_target_without_duration_is_rejected_or_harmless(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    """duration unknown: nothing clamps. The argument must still be a plain number for ffmpeg."""
    fake = FakeDelayed(tmp_path)
    argv = with_start(fake.build(None), 1e300)
    ss = argv[argv.index("-ss") + 1]
    assert ss.replace(".", "").isdigit()  # no exponent form
    stream = make(fake, cast, server, tmp_path, duration=None)
    await stream.seek(1e15)
    await stream.stop()


@pytest.mark.parametrize("bad", ["5", None])
def test_mapper_keeps_to_numbers(bad: object) -> None:
    with pytest.raises((InvalidDataError, TypeError)):
        TimelineMapper(bad)  # type: ignore[arg-type]


# ---- real ffmpeg: more media and targets ---------------------------------------------------


async def _packet_times(path: Path) -> list[float]:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "packet=pts_time", "-of", "csv=p=0",
        str(path), stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await proc.communicate()
    return [float(t) for t in (x.strip(",") for x in out.decode().split()) if t not in ("", "N/A")]


def _growing_plan(info: object, chosen: PlayPlan) -> PlayPlan:
    """A direct-play file is forced through a remux: the stream under test is a growing output."""
    if chosen.mode is not PlayMode.DIRECT:
        return chosen
    return PlayPlan(
        mode=PlayMode.REMUX, container="mp4", video_index=chosen.video_index,
        audio_index=chosen.audio_index,
    )  # fmt: skip


def _builder(
    name: str, src: Path, chosen: PlayPlan, info: object
) -> Callable[[Path | None], list[str]]:
    profile = PROFILES["gen1_2"]
    ac = planned_audio_codec(info, chosen)  # type: ignore[arg-type]
    if chosen.mode is PlayMode.VIDEO_TRANSCODE:
        return lambda out: build_video_transcode_command(
            "ffmpeg", src, out, chosen, audio_source_codec=ac, fragmented=True,
            level=target_level(profile),
        )  # fmt: skip
    if chosen.mode is PlayMode.AUDIO_TRANSCODE:
        return lambda out: build_audio_transcode_command(
            "ffmpeg", src, out, chosen, fragmented=True
        )
    return lambda out: build_remux_command(
        "ffmpeg", src, out, chosen, audio_source_codec=ac, fragmented=True
    )


MEDIA_NAMES = [
    "container_mkv.mkv",
    "container_ts.ts",
    "container_avi.avi",
    "video_vp9.webm",
    "video_hevc_8bit.mp4",
    "video_h264_8bit_l40.mp4",
]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("name", MEDIA_NAMES)
@pytest.mark.parametrize("fraction", [0.02, 0.5, 0.95])
async def test_real_ffmpeg_seek_lands_near_the_target(
    name: str, fraction: float, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip(f"{name} not generated")
    info = await probe(src)
    assert info.duration is not None
    chosen = _growing_plan(info, decide(info, PROFILES["gen1_2"]))
    stream = RestartingStream(
        cast, server, chosen, _builder(name, src, chosen, info), content_type=CT,
        duration=info.duration, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    first = stream.output
    target = info.duration * fraction
    await stream.seek(target)
    try:
        assert first is not None and first.job.stopped and not first.job.running
        assert not any(c[0] == "seek" for c in cast.calls)
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        src_times, out_times = await _packet_times(src), await _packet_times(played)
        lands = (max(src_times) - min(src_times)) - max(out_times)
        assert abs(lands - target) <= 2.0, (name, chosen.mode, lands, target)
        # pre-roll of a copy (negative output time) must stay within one GOP-ish bound
        assert min(out_times) > -4.0, (name, min(out_times))
    finally:
        await stream.stop()
    assert out_files(tmp_path) == []


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("name", ["container_mkv.mkv", "video_hevc_8bit.mp4"])
@pytest.mark.parametrize("where", ["duration", "past"])
async def test_real_ffmpeg_seek_to_the_end(
    name: str, where: str, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    """Seek to exactly the duration (or past it): must not hang, leak or leave a job."""
    src = MEDIA / name
    if not src.is_file():
        pytest.skip(f"{name} not generated")
    info = await probe(src)
    assert info.duration is not None
    chosen = _growing_plan(info, decide(info, PROFILES["gen1_2"]))
    stream = RestartingStream(
        cast, server, chosen, _builder(name, src, chosen, info), content_type=CT,
        duration=info.duration, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    target = info.duration if where == "duration" else info.duration + 50
    try:
        with contextlib.suppress(Exception):  # a typed error is fine; a hang or a leak is not
            await asyncio.wait_for(stream.seek(target), 30)
    finally:
        await stream.stop()
    proc = await asyncio.create_subprocess_exec(
        "pgrep", "-f", str(tmp_path), stdout=asyncio.subprocess.PIPE
    )
    out, _ = await proc.communicate()
    assert out.decode().strip() == ""
    assert out_files(tmp_path) == []


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_real_ffmpeg_rapid_seeks_leave_one_job(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    name = "video_hevc_8bit.mp4"
    src = MEDIA / name
    if not src.is_file():
        pytest.skip(f"{name} not generated")
    info = await probe(src)
    assert info.duration is not None
    chosen = _growing_plan(info, decide(info, PROFILES["gen1_2"]))
    stream = RestartingStream(
        cast, server, chosen, _builder(name, src, chosen, info), content_type=CT,
        duration=info.duration, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    first = stream.output
    await asyncio.gather(*(stream.seek(t) for t in (1.0, 3.0, 5.0, 7.0, 2.0, 8.0)))
    try:
        assert first is not None and first.job.stopped
        assert stream.mapper.offset == 8.0 and len(cast.loads) == 2
        assert len(out_files(tmp_path)) == 1
        played = tmp_path / "p.mp4"
        await _fetch(stream.url or "", played)
        assert abs((max(await _packet_times(src)) - max(await _packet_times(played))) - 8.0) <= 2.0
    finally:
        await stream.stop()
    assert out_files(tmp_path) == []


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize(
    ("suffix", "acodec", "extra"),
    [
        ("mp4", "aac", []),
        ("mkv", "aac", []),
        ("ts", "aac", []),
        ("avi", "mp3", []),  # D1 (tester 099): fixed by +delay_moov in with_start
        ("mkv", "libmp3lame", []),  # same root cause, not AVI-specific: MP3 audio
        ("mp4", "aac", ["-an"]),  # video-only copy: no audio, so no delay_moov from the builder
    ],
)
async def test_real_ffmpeg_copy_seek_with_a_10_second_gop(
    suffix: str,
    acodec: str,
    extra: list[str],
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
) -> None:
    """Copy remux of a long-GOP file: output time 0 must still be near the target (M2.6 offset)."""
    src = tmp_path / f"long.{suffix}"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24",
        "-f", "lavfi", "-i", "sine", "-t", "30", "-c:v", "libx264", "-g", "240",
        "-keyint_min", "240", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", acodec,
        *extra, str(src),
    )  # fmt: skip
    assert await proc.wait() == 0
    info = await probe(src)
    assert info.duration is not None
    chosen = _growing_plan(info, decide(info, PROFILES["gen1_2"]))
    assert chosen.mode is PlayMode.REMUX
    stream = RestartingStream(
        cast, server, chosen, _builder(src.name, src, chosen, info), content_type=CT,
        duration=info.duration, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.seek(15.0)
    try:
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        src_times, out_times = await _packet_times(src), await _packet_times(played)
        lands = (max(src_times) - min(src_times)) - max(out_times)
        assert abs(lands - 15.0) <= 2.0, (suffix, lands)
        # A Gen1 starts its clock at the earliest packet (M2.6 device round): the keyframe at
        # 10 s for mp4/mkv/avi, the first audio packet near 15 s for TS (its video waits for the
        # next keyframe). The measured offset must be that media time, not the target.
        for _ in range(100):
            if stream.mapper.offset != 15.0:
                break
            await asyncio.sleep(0.05)
        device_zero = lands + min(out_times)
        assert 9.9 <= device_zero <= 15.1, (suffix, device_zero)
        if suffix != "ts":
            assert abs(device_zero - 10.0) <= 0.1, (suffix, device_zero)
        assert abs(stream.mapper.offset - device_zero) <= 0.1, (suffix, stream.mapper.offset)
    finally:
        await stream.stop()


# ----------------------------------------------------------------------
# M2.6 tester round 2: break the measured offset (D1 fix) and the ffprobe refactor.
#
# Part 1: ``first_packet_times`` against fake ffprobes (garbage, failure, hang, flood, cancel) and
# ``probe()`` after the ``_run_ffprobe`` refactor. Part 2: ``RestartingStream._measure`` with a
# stubbed reader (partial reads, errors, stale reads, stop and restart while a read runs, deleted
# folder, never readable). Part 3: real ffmpeg, the invariant "offset = media time of the earliest
# output packet" on more media than the developer's tests.

BIG = 'printf "%040d" 0 > "$last"; sleep 30'  # an output file past the 28 ftyp bytes


@pytest.fixture
def fast_measure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seek_module, "MEASURE_EVERY_S", 0.02)


uses_fast_measure = pytest.mark.usefixtures("fast_measure")


def _script(directory: Path, body: str, name: str = "ffprobe") -> str:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _pending_measures() -> list[asyncio.Task[object]]:
    return [t for t in asyncio.all_tasks() if "RestartingStream._measure" in repr(t.get_coro())]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ---- part 1: first_packet_times and the _run_ffprobe refactor --------------------------------


@uses_fast_measure
@posix_only
async def test_first_packet_times_takes_the_minimum_and_skips_garbage(tmp_path: Path) -> None:
    tool = _script(
        tmp_path,
        "printf '0,-1.500000,\\n1,N/A,\\nxx\\n,,\\n1,nan\\n1,inf\\n1,-inf\\n1,-0.250000,\\n"
        "2,\\n0,0.5\\n3,1e400\\n\\n 4,2.0\\n'",
    )
    got = await first_packet_times(tmp_path / "x.mp4", ffprobe=tool)
    # N/A, text, empty fields, nan, +-inf and 1e400 (inf) are skipped; 2 has no value
    assert got == {0: -1.5, 1: -0.25, 4: 2.0}


@uses_fast_measure
@posix_only
async def test_first_packet_times_empty_output_is_an_empty_result(tmp_path: Path) -> None:
    tool = _script(tmp_path, "exit 0")
    assert await first_packet_times(tmp_path / "x.mp4", ffprobe=tool) == {}


@uses_fast_measure
@posix_only
async def test_first_packet_times_failure_flood_and_missing_tool(tmp_path: Path) -> None:
    bad = _script(tmp_path, "echo 'moov atom not found' >&2; exit 1", "bad")
    with pytest.raises(ProbeError):
        await first_packet_times(tmp_path / "x.mp4", ffprobe=bad)
    flood = _script(tmp_path, f"head -c {MAX_OUTPUT_BYTES + 10} /dev/zero | tr '\\0' 0", "flood")
    with pytest.raises(ProbeError):
        await first_packet_times(tmp_path / "x.mp4", ffprobe=flood)
    with pytest.raises(FfmpegNotFoundError):
        await first_packet_times(tmp_path / "x.mp4", ffprobe=str(tmp_path / "nope"))


@uses_fast_measure
@posix_only
async def test_first_packet_times_hang_is_killed_with_its_children(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    tool = _script(tmp_path, f'echo $$ >> "{pids}"; sleep 30 & echo $! >> "{pids}"; wait')
    with pytest.raises(ProbeTimeoutError):
        await first_packet_times(tmp_path / "x.mp4", ffprobe=tool, timeout_s=0.3)
    ids = [int(p) for p in pids.read_text().split()]
    assert len(ids) == 2
    await asyncio.sleep(0.2)
    assert not any(_alive(p) for p in ids)


@uses_fast_measure
@posix_only
async def test_first_packet_times_cancel_kills_the_process_group(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    tool = _script(tmp_path, f'echo $$ >> "{pids}"; sleep 30 & echo $! >> "{pids}"; wait')
    task = asyncio.create_task(first_packet_times(tmp_path / "x.mp4", ffprobe=tool))
    for _ in range(100):
        if pids.exists() and len(pids.read_text().split()) == 2:
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert not any(_alive(int(p)) for p in pids.read_text().split())


@uses_fast_measure
@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_probe_is_unchanged_after_the_refactor(tmp_path: Path) -> None:
    src = tmp_path / "t.mp4"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10",
        "-f", "lavfi", "-i", "sine", "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", str(src),
    )  # fmt: skip
    assert await proc.wait() == 0
    info = await probe(src)
    assert info.video[0].codec == "h264" and info.audio[0].codec == "aac"
    assert info.duration is not None and info.duration == pytest.approx(1.0, abs=0.3)
    with pytest.raises(MediaNotFoundError):
        await probe(tmp_path / "missing.mp4")
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"\0" * 64)
    with pytest.raises(ProbeError):
        await probe(junk)
    with pytest.raises(FfmpegNotFoundError):
        await probe(src, ffprobe=str(tmp_path / "nope"))


@uses_fast_measure
@posix_only
async def test_probe_timeout_and_garbage_json_still_typed(tmp_path: Path) -> None:
    hang = _script(tmp_path, "sleep 30", "hang")
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x")
    with pytest.raises(ProbeTimeoutError):
        await probe(src, ffprobe=hang, timeout_s=0.2)
    junk = _script(tmp_path, "echo '{{{'", "junk")
    with pytest.raises(ProbeError):
        await probe(src, ffprobe=junk)
    assert probe_module._run_ffprobe  # the shared runner exists


# ---- part 2: RestartingStream._measure with a stubbed reader ---------------------------------


class Reader:
    """Stand-in for ``first_packet_times``: scripted results per call, optional gate."""

    def __init__(self, results: list[object]) -> None:
        self.results = list(results)
        self.calls: list[Path] = []
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()

    async def __call__(self, path: Path, **_: object) -> dict[int, float]:
        self.calls.append(path)
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        item = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(item, BaseException):
            raise item
        assert isinstance(item, dict)
        return item


async def _until(check: Callable[[], bool], seconds: float = 3.0) -> None:
    for _ in range(int(seconds / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


@uses_fast_measure
@posix_only
async def test_offset_waits_for_every_mapped_stream_and_uses_the_minimum(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader([{}, {0: -1.0}, {0: -1.0, 1: -2.5}])
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    stream = stream_for(Fake(tmp_path, file_line=BIG), cast, server, tmp_path)
    await stream.seek(10.0)
    try:
        await _until(lambda: stream.mapper.offset != 10.0)
        assert stream.mapper.offset == 7.5 and len(reader.calls) == 3
        await asyncio.sleep(0.1)
        assert len(reader.calls) == 3  # it stops reading once it has the offset
        assert _pending_measures() == []
    finally:
        await stream.stop()


@uses_fast_measure
@posix_only
@pytest.mark.parametrize(
    ("at", "first", "offset"),
    [
        (1.0, {0: -5.0, 1: -5.0}, 0.0),  # pre-roll longer than the target: never negative
        (10.0, {0: 3.0, 1: 4.0}, 10.0),  # only positive times: the target stays (device unknown)
        (10.0, {0: 0.0, 1: 0.0}, 10.0),
        (10.0, {0: -0.085, 1: 0.0}, 9.915),
    ],
)
async def test_offset_arithmetic(
    at: float,
    first: dict[int, float],
    offset: float,
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader([first])
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    stream = stream_for(Fake(tmp_path, file_line=BIG), cast, server, tmp_path)
    await stream.seek(at)
    try:
        await _until(lambda: bool(reader.calls) and _pending_measures() == [])
        assert stream.mapper.offset == pytest.approx(offset)
        assert stream.mapper.duration is None
    finally:
        await stream.stop()


@uses_fast_measure
@posix_only
async def test_read_errors_are_retried_and_never_escape(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader(
        [
            ProbeError("moov"),
            ProbeTimeoutError("slow"),
            FfmpegNotFoundError("gone", tool="ffprobe"),
            OSError("boom"),
            {0: -2.0, 1: -1.0},
        ]
    )
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    stream = stream_for(Fake(tmp_path, file_line=BIG), cast, server, tmp_path)
    await stream.seek(10.0)
    try:
        await _until(lambda: stream.mapper.offset != 10.0)
        assert stream.mapper.offset == 8.0 and len(reader.calls) == 5
    finally:
        await stream.stop()


@uses_fast_measure
@posix_only
async def test_never_readable_warns_and_keeps_the_target(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(seek_module, "MEASURE_FOR_S", 0.3)
    reader = Reader([ProbeError("never")])
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    stream = stream_for(Fake(tmp_path, file_line=BIG), cast, server, tmp_path)
    with caplog.at_level(logging.WARNING, logger="chromecastplaylist.core.seek"):
        await stream.seek(10.0)
        try:
            await _until(lambda: _pending_measures() == [])
            assert stream.mapper.offset == 10.0
            assert any("offset stays at the target" in r.message for r in caplog.records)
        finally:
            await stream.stop()


@uses_fast_measure
@posix_only
async def test_no_read_while_the_file_is_only_ftyp(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader([{0: -1.0, 1: -1.0}])
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    # 28 bytes now, more after 0.4 s
    fake = Fake(
        tmp_path,
        file_line='printf "%028d" 0 > "$last"; sleep 0.4; printf "%040d" 0 >> "$last"; sleep 30',
    )
    stream = stream_for(fake, cast, server, tmp_path)
    await stream.seek(10.0)
    try:
        await asyncio.sleep(0.25)
        assert reader.calls == []  # <= 28 bytes: not read
        await _until(lambda: stream.mapper.offset != 10.0)
        assert stream.mapper.offset == 9.0
    finally:
        await stream.stop()


@uses_fast_measure
@posix_only
async def test_seek_to_zero_starts_no_measurement(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader([{0: -1.0, 1: -1.0}])
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    stream = stream_for(Fake(tmp_path, file_line=BIG), cast, server, tmp_path)
    await stream.start()
    await stream.seek(0.0)
    await asyncio.sleep(0.2)
    try:
        assert reader.calls == [] and stream.mapper.offset == 0.0 and _pending_measures() == []
    finally:
        await stream.stop()


@uses_fast_measure
@posix_only
async def test_a_slow_read_of_an_older_load_never_sets_the_newer_offset(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class PerPath(Reader):
        async def __call__(self, path: Path, **_: object) -> dict[int, float]:
            self.calls.append(path)
            self.entered.set()
            if len(self.calls) == 1:  # the first load's read: slow, answers -3 s
                assert self.gate is not None
                await self.gate.wait()
                return {0: -3.0, 1: -3.0}
            raise ProbeError("the newer output is not readable")

    reader = PerPath([{}])
    reader.gate = asyncio.Event()
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    stream = stream_for(Fake(tmp_path, file_line=BIG), cast, server, tmp_path)
    await stream.seek(10.0)
    await asyncio.wait_for(reader.entered.wait(), 3)
    await stream.seek(20.0)  # supersedes it while the read is in flight
    reader.gate.set()
    try:
        await asyncio.sleep(0.3)
        assert stream.mapper.offset == 20.0  # not 7.0
        assert len(_pending_measures()) == 1  # only the newer one is still trying
    finally:
        await stream.stop()
    assert _pending_measures() == []


@uses_fast_measure
@posix_only
async def test_stop_while_a_read_is_in_flight_leaves_nothing(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader([{0: -3.0, 1: -3.0}])
    reader.gate = asyncio.Event()  # never opened: the read hangs until cancelled
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    fake = Fake(tmp_path, file_line=BIG)
    stream = stream_for(fake, cast, server, tmp_path)
    await stream.seek(10.0)
    await asyncio.wait_for(reader.entered.wait(), 3)
    await stream.stop()
    assert _pending_measures() == [] and fake.alive() == []
    assert stream.mapper.offset == 10.0 and list((tmp_path / "o").iterdir()) == []


@uses_fast_measure
@posix_only
async def test_cancelling_the_seek_while_a_read_is_in_flight(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader([{0: -3.0, 1: -3.0}])
    reader.gate = asyncio.Event()
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    fake = Fake(tmp_path, file_line=BIG)
    stream = stream_for(fake, cast, server, tmp_path)
    await stream.seek(10.0)
    await asyncio.wait_for(reader.entered.wait(), 3)
    task = asyncio.create_task(stream.seek(30.0))  # restart during the measure
    await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await stream.stop()
    await _until(lambda: fake.alive() == [])  # the cancelled restart's shielded stop finishes
    assert _pending_measures() == []


@uses_fast_measure
@posix_only
async def test_a_deleted_output_folder_does_not_break_the_measure(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = Reader([{0: -1.0, 1: -1.0}])
    reader.gate = asyncio.Event()
    monkeypatch.setattr(seek_module, "first_packet_times", reader)
    fake = Fake(tmp_path, file_line=BIG)
    stream = stream_for(fake, cast, server, tmp_path)
    await stream.seek(10.0)
    await asyncio.wait_for(reader.entered.wait(), 3)
    shutil.rmtree(tmp_path / "o")  # the file is gone under the running measure
    reader.gate.set()
    await asyncio.sleep(0.2)
    await stream.stop()
    assert _pending_measures() == [] and fake.alive() == []


@uses_fast_measure
@posix_only
async def test_real_ffprobe_is_killed_when_the_stream_stops(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pids = tmp_path / "pids"
    tool = _script(tmp_path, f'echo $$ >> "{pids}"; sleep 30 & echo $! >> "{pids}"; wait')
    real = first_packet_times

    async def with_fake_tool(path: Path, **_: object) -> dict[int, float]:
        return await real(path, ffprobe=tool)

    monkeypatch.setattr(seek_module, "first_packet_times", with_fake_tool)
    fake = Fake(tmp_path, file_line=BIG)
    stream = stream_for(fake, cast, server, tmp_path)
    await stream.seek(10.0)
    await _until(lambda: pids.exists() and len(pids.read_text().split()) >= 2)
    await stream.stop()
    await asyncio.sleep(0.2)
    assert not any(_alive(int(p)) for p in pids.read_text().split())
    assert _pending_measures() == [] and fake.alive() == []


# ---- part 3: real ffmpeg, offset == earliest output packet -----------------------------------


async def _ffmpeg(*args: str) -> None:
    proc = await asyncio.create_subprocess_exec("ffmpeg", "-v", "error", "-y", *args)
    assert await proc.wait() == 0


async def _times(path: Path, select: str | None = None) -> list[float]:
    argv = ["ffprobe", "-v", "error"]
    if select:
        argv += ["-select_streams", select]
    argv += ["-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)]
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE)
    out, _ = await proc.communicate()
    return [float(t) for t in (x.strip(",") for x in out.decode().split()) if t not in ("", "N/A")]


CASES = {
    # name: (container, video args, audio args, video mapped only?)
    "mp4-bframes-aac": ("mp4", ["-bf", "3", "-b_strategy", "2"], ["-c:a", "aac"], False),
    "mkv-ac3": ("mkv", [], ["-c:a", "ac3"], False),
    "mkv-nonzero-start": ("mkv", ["-output_ts_offset", "100"], ["-c:a", "aac"], False),
    "avi-mp3": ("avi", [], ["-c:a", "libmp3lame"], False),
}


@uses_fast_measure
@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("name", list(CASES))
@pytest.mark.parametrize("target", [3.0, 15.0])
async def test_measured_offset_is_the_earliest_output_packet(
    name: str,
    target: float,
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(seek_module, "MEASURE_EVERY_S", 0.05)
    container, vargs, aargs, video_only = CASES[name]
    src = tmp_path / f"long.{container}"
    await _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24", "-f", "lavfi", "-i", "sine", "-t",
        "30", "-c:v", "libx264", "-g", "240", "-keyint_min", "240", "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", *vargs, *aargs, str(src),
    )  # fmt: skip
    plan = PlayPlan(
        mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=None if video_only else 1
    )
    codec = {"ac3": "ac3", "mp3": "mp3"}.get(aargs[-1].replace("libmp3lame", "mp3"), "aac")

    def build(out: Path | None) -> list[str]:
        return build_remux_command(
            "ffmpeg", src, out, plan, audio_source_codec=codec, fragmented=True
        )

    stream = RestartingStream(
        cast, server, plan, build, content_type=CT, duration=30.0, out_dir=tmp_path / "o"
    )
    await stream.seek(target)
    try:
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        await _until(lambda: stream.mapper.offset != target or _pending_measures() == [], 8)
        await asyncio.sleep(0.3)
        src_times, out_times = await _times(src), await _times(played)
        lands = (max(src_times) - min(src_times)) - max(out_times)
        zero = lands + min(out_times)  # media time of the earliest output packet
        assert zero <= target + 0.1
        expect = max(zero, 0.0) if min(out_times) < 0 else target
        assert stream.mapper.offset == pytest.approx(expect, abs=0.15), (name, target, zero)
        # the mapped position is within one GOP (10 s) below the target and never above it
        assert 0 <= target - stream.mapper.offset <= 10.0
    finally:
        await stream.stop()
    assert _pending_measures() == []


@uses_fast_measure
@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_video_transcode_with_audio_copy_measures_the_audio_pre_roll(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The device case 'libx264 + audio copy, 10 s GOP': audio starts at the keyframe."""
    monkeypatch.setattr(seek_module, "MEASURE_EVERY_S", 0.05)
    src = tmp_path / "g10.mp4"
    await _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24", "-f", "lavfi", "-i", "sine", "-t",
        "30", "-c:v", "libx264", "-g", "240", "-keyint_min", "240", "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(src),
    )  # fmt: skip
    plan = PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE, container="mp4", video_index=0, audio_index=1,
        video_codec="h264",
    )  # fmt: skip

    def build(out: Path | None) -> list[str]:
        return build_video_transcode_command(
            "ffmpeg", src, out, plan, audio_source_codec="aac", fragmented=True, level=40
        )

    stream = RestartingStream(
        cast, server, plan, build, content_type=CT, duration=30.0, out_dir=tmp_path / "o"
    )
    await stream.seek(15.0)
    try:
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        await _until(lambda: stream.mapper.offset != 15.0, 8)
        a, v = await _times(played, "a"), await _times(played, "v")
        # the audio copy starts before the first video frame: the device clock starts there
        assert min(a) < -3.0 and min(v) >= -0.1
        assert stream.mapper.offset == pytest.approx(15.0 + min(a + v), abs=0.15)
    finally:
        await stream.stop()


@uses_fast_measure
@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_all_positive_output_times_keep_the_target_as_offset(
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observation O1 (not a pass/fail judgement of the device): a video-only TS copy has its
    first packet at the NEXT keyframe, so every output time is positive. ``_measure`` only looks
    at pre-roll (<= 0), so the offset stays the target while the first picture is up to one GOP
    later. Whether a Gen1 starts its clock at 0 or at that first packet is not verified; if it
    starts at the packet, the position is off by the gap (here 7 s). Pins current behaviour."""
    monkeypatch.setattr(seek_module, "MEASURE_EVERY_S", 0.05)
    src = tmp_path / "v.ts"
    await _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24", "-t", "30", "-c:v", "libx264",
        "-g", "240", "-keyint_min", "240", "-sc_threshold", "0", "-pix_fmt", "yuv420p", str(src),
    )  # fmt: skip
    plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=None)

    def build(out: Path | None) -> list[str]:
        return build_remux_command(
            "ffmpeg", src, out, plan, audio_source_codec="aac", fragmented=True
        )

    stream = RestartingStream(
        cast, server, plan, build, content_type=CT, duration=30.0, out_dir=tmp_path / "o"
    )
    await stream.seek(3.0)
    try:
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        await asyncio.sleep(0.5)
        first = min(await _times(played))
        assert first == pytest.approx(7.0, abs=0.2)  # keyframe at 10 s, target 3 s
        assert stream.mapper.offset == 3.0
    finally:
        await stream.stop()
