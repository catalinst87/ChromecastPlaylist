"""M2.5: growing-file serving (chunked tail, live-pipe fallback), delay_moov for AAC.

The server tests use a slow fake writer: the test itself appends bytes to a file (or feeds a
queue for the live pipe) and resolves a future the way ``GrowingOutput.done`` would.
"""

import asyncio
import gc
import json
import os
import random
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import aiohttp
import pytest

from chromecastplaylist.core import server as server_module
from chromecastplaylist.core.errors import (
    BadInputError,
    FfmpegNotFoundError,
    TranscodeError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.transcode import (
    DELAYED_MOOV_AUDIO,
    TranscodeJob,
    build_audio_transcode_command,
    build_remux_command,
    build_video_transcode_command,
    start_growing,
    with_progress,
)

RANGE = PortRange(20300, 20399)
FRAG = "frag_keyframe+empty_moov+default_base_moof"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="shell-script fake ffmpeg")
DATA = bytes(i % 251 for i in range(300_000))


def rplan(container: str = "mp4") -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container=container, video_index=0, audio_index=1)


@pytest.fixture
async def server() -> AsyncIterator[MediaServer]:
    srv = MediaServer("127.0.0.1", RANGE, allow_loopback=True)
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession(auto_decompress=False) as session:
        yield session


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_module, "GROWING_POLL_SECONDS", 0.01)


def append(path: Path, data: bytes) -> None:
    with path.open("ab") as handle:
        handle.write(data)


async def read_some(resp: aiohttp.ClientResponse, count: int) -> bytes:
    return await asyncio.wait_for(resp.content.readexactly(count), 5)


# ---- M2.5.2: command flags (golden) ----------------------------------------------------------


def test_aac_is_a_delayed_moov_codec() -> None:
    assert {"aac", "ac3", "eac3"} <= DELAYED_MOOV_AUDIO


@pytest.mark.parametrize("codec", ["aac", "AAC"])
def test_golden_fragmented_remux_of_aac_delays_the_moov(codec: str) -> None:
    argv = build_remux_command(
        "ff", Path("/a.ts"), Path("/t/o.mp4"), rplan(), audio_source_codec=codec, fragmented=True
    )
    assert argv[argv.index("-i") :] == [
        "-i", "/a.ts", "-map", "0:0", "-map", "0:1", "-c", "copy",
        "-bsf:a", "aac_adtstoasc", "-sn", "-movflags", FRAG + "+delay_moov",
        "-f", "mp4", "/t/o.mp4",
    ]  # fmt: skip


def test_complete_aac_remux_stays_faststart() -> None:
    argv = build_remux_command(
        "ff", Path("/a.ts"), Path("/o.mp4"), rplan(), audio_source_codec="aac"
    )
    assert argv[argv.index("-movflags") + 1] == "+faststart"


def test_fragmented_video_and_audio_transcodes_to_aac_delay_the_moov() -> None:
    vplan = PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE, container="mp4", video_index=0, audio_index=1,
        video_codec="h264",
    )  # fmt: skip
    video = build_video_transcode_command(
        "ff", Path("/a.mkv"), Path("/o.mp4"), vplan, audio_source_codec="aac", fragmented=True
    )
    aplan = PlayPlan(
        mode=PlayMode.AUDIO_TRANSCODE, container="mp4", video_index=0, audio_index=1,
        audio_codec="aac", audio_channels=2,
    )  # fmt: skip
    audio = build_audio_transcode_command(
        "ff", Path("/a.mkv"), Path("/o.mp4"), aplan, fragmented=True
    )
    for argv in (video, audio):
        assert argv[argv.index("-movflags") + 1] == FRAG + "+delay_moov"


def test_no_audio_plan_never_delays_the_moov() -> None:
    plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=None)
    argv = build_remux_command("ff", Path("/a.ts"), Path("/o.mp4"), plan, fragmented=True)
    assert argv[argv.index("-movflags") + 1] == FRAG


@pytest.mark.parametrize("fragmented", [False, True])
def test_pipe_output_is_stdout_and_always_fragmented(fragmented: bool) -> None:
    argv = build_remux_command(
        "ff", Path("/a.ts"), None, rplan(), audio_source_codec="aac", fragmented=fragmented
    )
    assert argv[-1] == "pipe:1" and argv[-3:-1] == ["-f", "mp4"]
    assert argv[argv.index("-movflags") + 1] == FRAG + "+delay_moov"


def test_pipe_output_for_mpegts() -> None:
    argv = build_remux_command(
        "ff", Path("/a.mkv"), None, rplan("mpegts"), audio_source_codec="aac"
    )
    assert argv[-3:] == ["-f", "mpegts", "pipe:1"]


def test_progress_target() -> None:
    assert with_progress(["ff", "-i", "x"], to="pipe:2")[:6] == [
        "ff", "-v", "error", "-progress", "pipe:2", "-nostats",
    ]  # fmt: skip
    assert with_progress(["ff"])[3:5] == ["-progress", "pipe:1"]


# ---- M2.5.1/M2.5.4: growing file, slow fake writer -------------------------------------------


async def test_growing_headers_range_ignored_and_bytes_before_the_end(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:1000])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url, headers={"Range": "bytes=500-"}) as resp:
        assert resp.status == 200
        assert "Content-Length" not in resp.headers
        assert resp.headers["Transfer-Encoding"] == "chunked"
        assert resp.headers["Accept-Ranges"] == "none"
        assert resp.headers["Access-Control-Allow-Origin"] == "*"
        assert resp.headers["Content-Type"] == "video/mp4"
        assert "Content-Range" not in resp.headers
        assert await read_some(resp, 1000) == DATA[:1000]  # from byte 0, while still writing
        append(path, DATA[1000:])
        writer.set_result(None)
        assert await asyncio.wait_for(resp.read(), 5) == DATA[1000:]


async def test_request_is_held_until_the_file_exists(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "late.mp4"
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)

    async def fetch() -> tuple[int, bytes]:
        async with http.get(url) as resp:
            return resp.status, await resp.read()

    task = asyncio.create_task(fetch())
    await asyncio.sleep(0.3)
    assert not task.done()
    path.write_bytes(DATA[:10])
    await asyncio.sleep(0.1)
    append(path, DATA[10:20])
    writer.set_result(None)
    assert await asyncio.wait_for(task, 5) == (200, DATA[:20])


async def test_reading_past_the_written_edge_waits_for_more(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:100])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url) as resp:
        assert await read_some(resp, 100) == DATA[:100]
        with pytest.raises(TimeoutError):  # at the edge: no end of body, no error, just waiting
            await asyncio.wait_for(resp.content.readexactly(1), 0.4)
        for start in range(100, 400, 100):  # the slow writer keeps going
            append(path, DATA[start : start + 100])
            assert await read_some(resp, 100) == DATA[start : start + 100]
        writer.set_result(None)
        assert await asyncio.wait_for(resp.read(), 5) == b""
        assert resp.content.at_eof()


async def test_job_finishing_mid_request_ends_the_body_cleanly(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(b"")
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)

    async def slow_writer() -> None:
        for start in range(0, len(DATA), 50_000):
            append(path, DATA[start : start + 50_000])
            await asyncio.sleep(0.03)
        writer.set_result(None)  # the last bytes land before the exit, like ffmpeg

    async with http.get(url) as resp:
        writing = asyncio.create_task(slow_writer())
        body = await asyncio.wait_for(resp.read(), 10)
        await writing
    assert body == DATA


@pytest.mark.parametrize("how", ["error", "cancelled"])
async def test_job_dying_mid_request_aborts_the_connection(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path, how: str
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:5000])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url) as resp:
        assert await read_some(resp, 5000) == DATA[:5000]
        append(path, DATA[5000:6000])
        if how == "error":
            writer.set_exception(TranscodeError("ffmpeg failed"))
        else:
            writer.cancel()
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 5)


async def test_job_dying_before_the_file_exists_is_404(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(tmp_path / "never.mp4", "video/mp4", writer)

    async def fetch() -> int:
        async with http.get(url) as resp:
            return resp.status

    task = asyncio.create_task(fetch())
    await asyncio.sleep(0.2)
    writer.set_exception(BadInputError("ffmpeg failed"))
    assert await asyncio.wait_for(task, 5) == 404


async def test_finished_job_is_served_with_ranges_after_byte_0(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:1000])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_result(None)
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url, headers={"Range": "bytes=10-19"}) as resp:
        assert resp.status == 206 and resp.headers["Content-Length"] == "10"
        assert resp.headers["Accept-Ranges"] == "bytes"
        assert await resp.read() == DATA[10:20]
    async with http.get(url, headers={"Range": "bytes=5000-"}) as resp:
        assert resp.status == 416 and resp.headers["Content-Range"] == "bytes */1000"
    async with http.get(url) as resp:  # M6.19.1: from byte 0 stays chunked
        assert resp.headers["Accept-Ranges"] == "none" and "Content-Length" not in resp.headers
        assert await resp.read() == DATA[:1000]


async def test_failed_job_url_is_404(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:1000])  # even if a partial file is still there
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_exception(TranscodeError("ffmpeg failed"))
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url) as resp:
        assert resp.status == 404


async def test_revoke_releases_a_held_request_and_cuts_a_tail(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    loop = asyncio.get_running_loop()
    held: asyncio.Future[None] = loop.create_future()
    held_url = server.add_growing(tmp_path / "none.mp4", "video/mp4", held)
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:100])
    tailing: asyncio.Future[None] = loop.create_future()
    tail_url = server.add_growing(path, "video/mp4", tailing)

    async def status(url: str) -> int:
        async with http.get(url) as resp:
            return resp.status

    hold = asyncio.create_task(status(held_url))
    async with http.get(tail_url) as resp:
        assert await read_some(resp, 100) == DATA[:100]
        await asyncio.sleep(0.1)
        server.revoke(held_url)
        server.revoke(tail_url)
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 5)
    assert await asyncio.wait_for(hold, 5) == 404


async def test_head_on_a_growing_file(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:100])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)
    async with http.head(url) as resp:
        assert resp.status == 200 and resp.headers["Accept-Ranges"] == "none"
        assert "Content-Length" not in resp.headers or resp.headers["Content-Length"] == "0"
    writer.set_result(None)


async def test_growing_and_live_urls_refuse_strangers(
    http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    srv = MediaServer("127.0.0.1", RANGE, allowed_ips=["192.0.2.1"])
    await srv.start()
    try:
        writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        urls = [
            srv.add_growing(tmp_path / "g.mp4", "video/mp4", writer),
            srv.add_live(_chunks(asyncio.Queue()), "video/mp4", writer),
        ]
        for url in urls:
            async with http.get(url) as resp:
                assert resp.status == 403
    finally:
        await srv.stop()


# ---- M2.5.3/M2.5.4: live pipe, slow fake writer ----------------------------------------------


async def _chunks(queue: "asyncio.Queue[bytes | None]") -> AsyncIterator[bytes]:
    while (chunk := await queue.get()) is not None:
        yield chunk


async def test_live_pipe_streams_once_and_ends_cleanly(
    server: MediaServer, http: aiohttp.ClientSession
) -> None:
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_live(_chunks(queue), "video/mp4", writer)
    async with http.head(url) as resp:  # a HEAD does not consume the pipe
        assert resp.status == 200 and resp.headers["Accept-Ranges"] == "none"
    queue.put_nowait(DATA[:100])
    async with http.get(url, headers={"Range": "bytes=50-"}) as resp:
        assert resp.status == 200 and "Content-Length" not in resp.headers
        assert resp.headers["Access-Control-Allow-Origin"] == "*"
        assert await read_some(resp, 100) == DATA[:100]
        async with http.get(url) as second:
            assert second.status == 410
        queue.put_nowait(DATA[100:200])
        queue.put_nowait(None)
        writer.set_result(None)
        assert await asyncio.wait_for(resp.read(), 5) == DATA[100:200]


async def test_live_pipe_job_dying_mid_request_aborts(
    server: MediaServer, http: aiohttp.ClientSession
) -> None:
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_live(_chunks(queue), "video/mp4", writer)
    queue.put_nowait(DATA[:100])
    async with http.get(url) as resp:
        assert await read_some(resp, 100) == DATA[:100]
        writer.set_exception(TranscodeError("ffmpeg failed"))
        queue.put_nowait(None)  # ffmpeg died: its stdout closes
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 5)


async def test_live_pipe_eof_without_an_exit_aborts(
    server: MediaServer, http: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_module, "LIVE_EXIT_WAIT_SECONDS", 0.2)
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_live(_chunks(queue), "video/mp4", writer)
    queue.put_nowait(DATA[:100])
    queue.put_nowait(None)
    async with http.get(url) as resp:
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 5)
    writer.cancel()


async def test_live_pipe_dying_before_any_byte_is_404(
    server: MediaServer, http: aiohttp.ClientSession
) -> None:
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_live(_chunks(queue), "video/mp4", writer)
    queue.put_nowait(None)
    writer.set_exception(TranscodeError("ffmpeg failed"))
    async with http.get(url) as resp:
        assert resp.status == 404


async def test_live_pipe_revoked_mid_request_is_cut(
    server: MediaServer, http: aiohttp.ClientSession
) -> None:
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_live(_chunks(queue), "video/mp4", writer)
    queue.put_nowait(DATA[:100])
    async with http.get(url) as resp:
        assert await read_some(resp, 100) == DATA[:100]
        server.clear()  # the handler is blocked in the pipe read
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 5)
    writer.cancel()


# ---- live-pipe job and the automatic fallback (fake ffmpeg) ----------------------------------


def fake_ffmpeg(tmp_path: Path, body: str, name: str = "fake-ffmpeg") -> str:
    script = tmp_path / name
    script.write_text(f'#!/bin/sh\nfor a; do last="$a"; done\n{body}\n')
    script.chmod(0o755)
    return str(script)


async def collect(chunks: AsyncIterator[bytes]) -> bytes:
    return b"".join([c async for c in chunks])


@posix_only
async def test_live_job_yields_stdout_and_parses_progress_from_stderr(tmp_path: Path) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        'test "$last" = pipe:1 || exit 9\n'
        'printf "out_time_us=1000000\\nspeed=2.0x\\nprogress=continue\\n" >&2\n'
        'echo "a warning line" >&2\n'
        "head -c 600000 /dev/zero",
    )
    seen = []
    job = TranscodeJob([fake, "-i", "/m/in.mkv", "pipe:1"], None, on_progress=seen.append)
    await job.start()
    body = await asyncio.wait_for(collect(job.chunks()), 10)
    await asyncio.wait_for(job.wait(), 10)
    assert body == bytes(600000)
    assert seen and seen[0].speed == 2.0
    assert list(job.stderr_tail) == ["a warning line"]


@posix_only
async def test_live_job_failure_is_classified(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, 'echo "/m/in.mkv: No such file or directory" >&2; exit 1')
    job = TranscodeJob([fake, "-i", "/m/in.mkv", "pipe:1"], None)
    await job.start()
    assert await collect(job.chunks()) == b""
    with pytest.raises(BadInputError):
        await asyncio.wait_for(job.wait(), 10)


@posix_only
async def test_live_job_stop_does_not_hang_on_an_unread_stdout(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, "head -c 5000000 /dev/zero; sleep 30")
    job = TranscodeJob([fake, "-i", "/m/in.mkv", "pipe:1"], None)
    await job.start()
    await asyncio.sleep(0.3)  # the pipe and asyncio's buffer are full: ffmpeg blocks
    await asyncio.wait_for(job.stop(), 5)
    assert not job.running


@posix_only
async def test_chunks_of_a_file_job_is_an_error(tmp_path: Path) -> None:
    job = TranscodeJob(["ff", "x"], tmp_path / "o.mp4")
    with pytest.raises(TranscodeError):
        await anext(job.chunks())


def frag(ffmpeg: str, plan: PlayPlan) -> Callable[[Path | None], list[str]]:
    return lambda o: build_remux_command(
        ffmpeg, Path("/m/in.mkv"), o, plan, audio_source_codec="aac", fragmented=True
    )


SLOW_FILE_WRITER = (
    'if [ "$last" = pipe:1 ]; then printf live; exit 0; fi\n'
    'printf a > "$last"; sleep 0.3; printf b >> "$last"'
)


@posix_only
async def test_start_growing_file_mode_returns_before_the_job_ends(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, SLOW_FILE_WRITER)
    plan = rplan()
    out = await start_growing(
        plan,
        frag(fake, plan),
        out_dir=tmp_path / "o",
    )
    try:
        assert not out.live and out.job.output is not None and out.job.output.exists()
        assert not out.done.done()  # playback can start before the job ends
        await asyncio.wait_for(out.done, 5)
        assert out.job.output.read_bytes() == b"ab"
    finally:
        await out.job.stop()


@posix_only
async def test_start_growing_falls_back_to_live_when_the_temp_dir_cannot_be_made(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = fake_ffmpeg(tmp_path, SLOW_FILE_WRITER)
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    plan = rplan()
    out = await start_growing(
        plan,
        frag(fake, plan),
        out_dir=blocker / "sub",
    )
    assert out.live and out.job.output is None
    assert await collect(out.job.chunks()) == b"live"
    await asyncio.wait_for(out.done, 5)
    assert "streaming live" in caplog.text


@posix_only
async def test_start_growing_falls_back_when_ffmpeg_cannot_open_the_output(tmp_path: Path) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        'if [ "$last" = pipe:1 ]; then printf live; exit 0; fi\n'
        'echo "Error opening output files: Permission denied" >&2; exit 1',
    )
    plan = rplan()
    out = await start_growing(
        plan,
        frag(fake, plan),
        out_dir=tmp_path / "o",
    )
    assert out.live
    assert await collect(out.job.chunks()) == b"live"
    await asyncio.wait_for(out.done, 5)
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_start_growing_does_not_retry_a_bad_input(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, 'echo "Invalid data found when processing input" >&2; exit 1')
    plan = rplan()
    with pytest.raises(BadInputError):
        await start_growing(
            plan,
            frag(fake, plan),
            out_dir=tmp_path / "o",
        )
    assert list((tmp_path / "o").iterdir()) == []  # one run, no live retry, nothing left


@posix_only
async def test_stopped_growing_job_makes_done_raise(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, 'printf a > "$last"; sleep 30')
    plan = rplan()
    out = await start_growing(
        plan,
        frag(fake, plan),
        out_dir=tmp_path / "o",
    )
    await out.job.stop()
    with pytest.raises(TranscodeError):
        await asyncio.wait_for(out.done, 5)


@posix_only
@pytest.mark.parametrize(
    ("body", "out_dir"),
    [
        ('if [ "$last" = pipe:1 ]; then printf x; sleep 30; fi', "file"),  # live, stopped
        ('printf a > "$last"; sleep 0.2; echo "boom" >&2; exit 1', "o"),  # file job fails
    ],
)
async def test_unread_done_of_a_stopped_or_failed_job_logs_nothing(
    tmp_path: Path, body: str, out_dir: str
) -> None:
    # T-M25-1 regression: the error of ``done`` is retrieved even when nobody awaits it
    loop = asyncio.get_running_loop()
    seen: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _l, ctx: seen.append(ctx))
    (tmp_path / "file").write_text("not a directory")  # out_dir "file/sub": live fallback
    plan = rplan()
    try:
        out = await start_growing(
            plan, frag(fake_ffmpeg(tmp_path, body), plan), out_dir=tmp_path / out_dir / "sub"
        )
        if out.live:
            await out.job.stop()
        await asyncio.wait({out.done}, timeout=5)
        assert out.done.done()  # failed; not read here, so only the fix retrieves the error
        del out
        gc.collect()
        await asyncio.sleep(0.05)
    finally:
        loop.set_exception_handler(None)
    assert seen == []


async def test_start_growing_rejects_a_bad_plan_before_the_disk(tmp_path: Path) -> None:
    plan = rplan()
    with pytest.raises(UnsupportedPlanError):
        await start_growing(
            plan,
            lambda o: build_remux_command("ff", Path("/a"), o, plan),  # audio codec missing
            out_dir=tmp_path / "o",
        )
    assert not (tmp_path / "o").exists()


# ---- real ffmpeg: a TS-AAC remux served while it grows (the M2.1 defect) ---------------------


def _ts_aac_source(tmp_path: Path) -> Path:
    src = tmp_path / "src.ts"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=d=6:s=320x240:r=25",
         "-f", "lavfi", "-i", "sine=d=6",
         "-c:v", "libx264", "-g", "25", "-c:a", "aac", "-f", "mpegts", str(src)],
        check=True,
    )  # fmt: skip
    return src


def _audio_profile(path: Path) -> tuple[str, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=profile,extradata_size", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip
    stream = json.loads(out)["streams"][0]
    return stream["profile"], int(stream.get("extradata_size", 0))


@needs_ffmpeg
@pytest.mark.parametrize("live", [False, True])
async def test_real_ts_aac_remux_served_while_growing_has_an_audio_config(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path, live: bool
) -> None:
    src = _ts_aac_source(tmp_path)
    plan = rplan()
    out_dir = tmp_path / "o"
    if live:  # an out_dir that cannot be created forces the fallback
        (tmp_path / "blocker").write_text("x")
        out_dir = tmp_path / "blocker" / "o"
    out = await start_growing(
        plan,
        lambda o: build_remux_command(
            "ffmpeg", src, o, plan, audio_source_codec="aac", fragmented=True
        ),
        out_dir=out_dir,
    )
    try:
        assert out.live is live
        if out.live:
            url = server.add_live(out.job.chunks(), "video/mp4", out.done)
        else:
            assert out.job.output is not None
            url = server.add_growing(out.job.output, "video/mp4", out.done)
        async with http.get(url) as resp:
            assert resp.status == 200  # chunked, or ranged if the fast job already finished
            body = await asyncio.wait_for(resp.read(), 30)
        await asyncio.wait_for(out.done, 30)
        got = tmp_path / "got.mp4"
        got.write_bytes(body)
        assert _audio_profile(got) == ("LC", 2)  # empty esds without delay_moov (M2.1)
    finally:
        await out.job.stop()
    if not live:
        assert list(out_dir.iterdir()) == []  # stop() deleted the served file


@posix_only
async def test_live_job_stop_ends_an_active_reader(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, "while :; do printf x; sleep 0.05; done")
    job = TranscodeJob([fake, "-i", "/m/in.mkv", "pipe:1"], None)
    await job.start()
    reader = asyncio.create_task(collect(job.chunks()))
    await asyncio.sleep(0.3)
    await asyncio.wait_for(job.stop(), 5)
    assert set(await asyncio.wait_for(reader, 5)) == {ord("x")}
    assert not job.running


# ----------------------------------------------------------------------
# M2.5 tester attacks: growing tail races, many readers, paused client, header invariants,
# live-pipe edge cases, fd leaks, cancellation of ``start_growing`` at every await, process
# groups.


def frag_mp4(ffmpeg: str) -> Callable[[Path | None], list[str]]:
    plan = rplan()
    return lambda o: build_remux_command(
        ffmpeg, Path("/m/in.mkv"), o, plan, audio_source_codec="aac", fragmented=True
    )


def fd_count() -> int:
    return sum(1 for _ in Path("/proc/self/fd").iterdir())


def ffmpeg_like_pids(marker: str) -> list[str]:
    out = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout
    return out.split()


# ---- tail: no byte is lost when the writer finishes at the written edge ----------------------


@pytest.mark.parametrize("seed", range(12))
async def test_no_byte_lost_when_the_writer_finishes_at_the_edge(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path, seed: int
) -> None:
    rng = random.Random(seed)  # noqa: S311 - test timing jitter
    path = tmp_path / "g.mp4"
    path.write_bytes(b"")
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)

    async def write_in_thread() -> None:
        loop = asyncio.get_running_loop()
        pos = 0
        while pos < len(DATA):
            step = rng.choice([1, 7, 4096, 65_536, 100_000])
            await loop.run_in_executor(None, append, path, DATA[pos : pos + step])
            pos += step
            await asyncio.sleep(rng.choice([0, 0, 0.001, 0.012]))
        writer.set_result(None)  # right after the last append, like ffmpeg's exit

    async with http.get(url) as resp:
        task = asyncio.create_task(write_in_thread())
        body = await asyncio.wait_for(resp.read(), 20)
        await task
    assert body == DATA


async def test_many_concurrent_readers_get_identical_bodies(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:1000])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)

    async def fetch() -> bytes:
        async with http.get(url) as resp:
            assert resp.status == 200
            return await resp.read()

    tasks = [asyncio.create_task(fetch()) for _ in range(50)]
    await asyncio.sleep(0.2)
    for start in range(1000, len(DATA), 30_000):
        append(path, DATA[start : start + 30_000])
        await asyncio.sleep(0.01)
    writer.set_result(None)
    bodies = await asyncio.wait_for(asyncio.gather(*tasks), 20)
    assert all(b == DATA for b in bodies)


async def test_truncated_file_mid_tail_does_not_crash_or_end_early(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    """A writer that truncates the file: the tail waits at the new edge, no exception."""
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:5000])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url) as resp:
        assert await asyncio.wait_for(resp.content.readexactly(5000), 5) == DATA[:5000]
        path.write_bytes(b"")  # truncate
        await asyncio.sleep(0.2)
        append(path, b"Z" * 10)
        writer.set_result(None)
        rest = await asyncio.wait_for(resp.read(), 5)
    assert rest == b""  # position 5000 > size 10: nothing more to read, body ends cleanly


async def test_paused_client_is_released_by_clear(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    """A client that stops reading with a big backlog: clear() must release the handler."""
    path = tmp_path / "big.mp4"
    path.write_bytes(os.urandom(40 * 1024 * 1024))
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)
    resp = await http.get(url)
    await resp.content.readexactly(1000)
    await asyncio.sleep(0.5)  # the server is blocked in a write on a full socket
    assert server._streaming
    server.clear()
    for _ in range(100):
        if not server._streaming:
            break
        await asyncio.sleep(0.05)
    assert not server._streaming
    resp.close()


async def test_stop_with_a_held_and_a_tailing_request_is_quick(tmp_path: Path) -> None:
    srv = MediaServer("127.0.0.1", RANGE, allow_loopback=True)
    await srv.start()
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:100])
    loop = asyncio.get_running_loop()
    held = srv.add_growing(tmp_path / "none.mp4", "video/mp4", loop.create_future())
    tail = srv.add_growing(path, "video/mp4", loop.create_future())
    async with aiohttp.ClientSession() as session:
        r1 = await session.get(tail)
        await r1.content.readexactly(100)
        t2 = asyncio.create_task(session.get(held))
        await asyncio.sleep(0.2)
        await asyncio.wait_for(srv.stop(), 5)
        t2.cancel()
        r1.close()
    await asyncio.gather(t2, return_exceptions=True)


# ---- headers: no length / range on growing and live, whatever the client sends ---------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Range": "bytes=0-99"},
        {"Range": "bytes=-50"},
        {"Range": "bytes=10-"},
        {"Range": "bytes=0-1,5-9"},
        {"Range": "bytes=99999999-"},
        {"Range": "garbage"},
        {"Range": "bytes=0-99", "If-Range": '"abc"'},
        {"If-Range": "Wed, 21 Oct 2015 07:28:00 GMT"},
        {"If-None-Match": "*", "If-Modified-Since": "Wed, 21 Oct 2015 07:28:00 GMT"},
    ],
)
async def test_growing_and_live_never_send_length_or_range(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path, headers: dict[str, str]
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:500])
    loop = asyncio.get_running_loop()
    w1: asyncio.Future[None] = loop.create_future()
    w2: asyncio.Future[None] = loop.create_future()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def chunks() -> AsyncIterator[bytes]:
        while (c := await queue.get()) is not None:
            yield c

    queue.put_nowait(DATA[:500])
    urls = [server.add_growing(path, "video/mp4", w1), server.add_live(chunks(), "video/mp4", w2)]
    for url in urls:
        async with http.get(url, headers=headers) as resp:
            assert resp.status == 200
            assert "Content-Length" not in resp.headers
            assert "Content-Range" not in resp.headers
            assert resp.headers["Accept-Ranges"] == "none"
            assert await asyncio.wait_for(resp.content.readexactly(500), 5) == DATA[:500]
            if url == urls[0]:
                w1.set_result(None)
            else:
                queue.put_nowait(None)
                w2.set_result(None)
            await asyncio.wait_for(resp.read(), 5)


async def test_finished_growing_url_has_all_the_range_edge_cases(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(DATA[:1000])
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_result(None)
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url, headers={"Range": "bytes=-50"}) as resp:
        assert resp.status == 206 and await resp.read() == DATA[950:1000]
        assert resp.headers["Content-Range"] == "bytes 950-999/1000"
    async with http.get(url, headers={"Range": "bytes=990-"}) as resp:
        assert resp.status == 206 and await resp.read() == DATA[990:1000]
    async with http.get(url, headers={"Range": "bytes=1000-"}) as resp:
        assert resp.status == 416
    async with http.get(url, headers={"Range": "bytes=0-1,5-9"}) as resp:
        assert resp.status in (200, 416)  # M1.5 policy: multi-range is not served as multipart
        assert "multipart" not in resp.headers.get("Content-Type", "")
    async with http.head(url) as resp:  # M6.19.1: from byte 0 is the chunked contract
        assert resp.status == 200 and resp.headers["Accept-Ranges"] == "none"
    assert not server._streaming


async def test_wrong_token_is_404_for_growing_and_live(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(tmp_path / "x", "video/mp4", writer)
    async with http.get(url[:-3] + "xxx") as resp:
        assert resp.status == 404
    server.revoke(url)
    async with http.get(url) as resp:
        assert resp.status == 404  # token expiry after stop


# ---- live pipe edge cases --------------------------------------------------------------------


async def test_live_two_concurrent_gets_exactly_one_streams(
    server: MediaServer, http: aiohttp.ClientSession
) -> None:
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def chunks() -> AsyncIterator[bytes]:
        while (c := await queue.get()) is not None:
            yield c

    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_live(chunks(), "video/mp4", writer)

    async def get() -> int:
        async with http.get(url) as resp:
            if resp.status == 200:
                return len(await resp.read())
            return resp.status

    tasks = [asyncio.create_task(get()) for _ in range(5)]
    await asyncio.sleep(0.2)
    queue.put_nowait(DATA[:100])
    queue.put_nowait(None)
    writer.set_result(None)
    results = sorted(await asyncio.wait_for(asyncio.gather(*tasks), 10))
    assert results == [100, 410, 410, 410, 410]


async def test_live_empty_output_with_clean_exit_is_an_empty_200(
    server: MediaServer, http: aiohttp.ClientSession
) -> None:
    """Documented behaviour: a job that writes nothing and exits 0 gives an empty chunked 200."""
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    queue.put_nowait(None)

    async def chunks() -> AsyncIterator[bytes]:
        while (c := await queue.get()) is not None:
            yield c

    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_result(None)
    url = server.add_live(chunks(), "video/mp4", writer)
    async with http.get(url) as resp:
        assert resp.status == 200
        assert await resp.read() == b""


async def test_live_eof_waits_for_the_writer_then_ends_cleanly(
    server: MediaServer, http: aiohttp.ClientSession
) -> None:
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    queue.put_nowait(DATA[:10])
    queue.put_nowait(None)

    async def chunks() -> AsyncIterator[bytes]:
        while (c := await queue.get()) is not None:
            yield c

    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_live(chunks(), "video/mp4", writer)
    async with http.get(url) as resp:
        task = asyncio.create_task(resp.read())
        await asyncio.sleep(0.5)
        assert not task.done()  # held, not ended, until the writer reports
        writer.set_result(None)
        assert await asyncio.wait_for(task, 5) == DATA[:10]


# ---- TranscodeJob live mode: fds, process group, warnings ------------------------------------


@posix_only
async def test_no_fd_leak_over_many_live_start_stop_cycles(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, "while :; do printf x; sleep 0.02; done")
    argv = [fake, "-i", "/m/in.mkv", "pipe:1"]
    for _ in range(3):  # warm up (loop internals, imports)
        job = TranscodeJob(argv, None)
        await job.start()
        await job.stop()
    before = fd_count()
    for i in range(40):
        job = TranscodeJob(argv, None)
        await job.start()
        if i % 3 == 0:
            reader = asyncio.create_task(anext(job.chunks()))
            await asyncio.sleep(0.05)
            assert await reader
        await job.stop()
    await asyncio.sleep(0.1)
    assert fd_count() <= before + 1  # allow one for the loop's own bookkeeping


@posix_only
async def test_no_fd_leak_when_ffmpeg_exits_by_itself_and_when_cancelled(tmp_path: Path) -> None:
    quick = fake_ffmpeg(tmp_path, "printf done", "quick")
    slow = fake_ffmpeg(tmp_path, "sleep 30", "slow")
    for _ in range(2):
        job = TranscodeJob([quick, "-i", "/m/in.mkv", "pipe:1"], None)
        await job.start()
        await job.wait()
        await job.stop()
    before = fd_count()
    for _ in range(15):
        job = TranscodeJob([quick, "-i", "/m/in.mkv", "pipe:1"], None)
        await job.start()
        await job.wait()  # the output is never read
        await job.stop()
        job = TranscodeJob([slow, "-i", "/m/in.mkv", "pipe:1"], None)
        await job.start()
        waiting = asyncio.create_task(job.wait())
        await asyncio.sleep(0.02)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        assert not job.running
    await asyncio.sleep(0.1)
    assert fd_count() <= before + 1


@posix_only
async def test_spawn_failures_leak_no_fds_live_and_file(tmp_path: Path) -> None:
    for _ in range(2):
        with pytest.raises(FfmpegNotFoundError):
            await TranscodeJob(["/nonexistent/ffmpeg", "pipe:1"], None).start()
    before = fd_count()
    for _ in range(20):
        with pytest.raises(FfmpegNotFoundError):
            await TranscodeJob(["/nonexistent/ffmpeg", "pipe:1"], None).start()
        with pytest.raises(TranscodeError):
            await TranscodeJob(["/bin/true", "bad\0arg", "pipe:1"], None).start()
        with pytest.raises(FfmpegNotFoundError):
            await TranscodeJob(["/nonexistent/ffmpeg", "o.mp4"], tmp_path / "o.mp4").start()
    assert fd_count() <= before


@posix_only
async def test_live_stop_kills_the_whole_process_group(tmp_path: Path) -> None:
    marker = "sleep 987.654"
    fake = fake_ffmpeg(tmp_path, f"{marker} & {marker}; wait")
    job = TranscodeJob([fake, "-i", "/m/in.mkv", "pipe:1"], None)
    await job.start()
    await asyncio.sleep(0.3)
    assert ffmpeg_like_pids("sleep 987.654")
    await job.stop()
    await asyncio.sleep(0.2)
    assert ffmpeg_like_pids("sleep 987.654") == []


@posix_only
async def test_live_cancelled_start_growing_everything_cleaned(tmp_path: Path) -> None:
    marker = "sleep 987.655"
    fake = fake_ffmpeg(tmp_path, f"{marker}")
    out_dir = tmp_path / "o"
    await asyncio.sleep(0)
    for _ in range(2):
        t = asyncio.create_task(start_growing(rplan(), frag_mp4(fake), out_dir=out_dir))
        await asyncio.sleep(0.02)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    await asyncio.sleep(0.2)
    assert ffmpeg_like_pids(marker) == []


@posix_only
async def test_a_key_value_stderr_line_is_not_kept_in_the_tail(tmp_path: Path) -> None:
    """Documents a known limit (reported as a note): lowercase ``key=value`` stderr is progress."""
    fake = fake_ffmpeg(tmp_path, 'echo "a=b.mkv: oops" >&2; echo "Normal line" >&2; printf x')
    job = TranscodeJob([fake, "-i", "/m/in.mkv", "pipe:1"], None)
    await job.start()
    await job.wait()
    assert "Normal line" in job.stderr_tail


# ---- start_growing: cancellation at every await point ----------------------------------------


@posix_only
@pytest.mark.parametrize("delay", [0, 0.001, 0.005, 0.01, 0.03, 0.06, 0.12, 0.25])
@pytest.mark.parametrize("fallback", [False, True])
async def test_cancelling_start_growing_at_any_point_leaves_nothing(
    tmp_path: Path, delay: float, fallback: bool
) -> None:
    marker = f"987.{int(delay * 1000):03d}{int(fallback)}"
    if fallback:  # the file mode fails, then the live job is started
        body = (
            f'if [ "$last" = pipe:1 ]; then sleep {marker}; exit 0; fi\n'
            'echo "Error opening output files: Permission denied" >&2; sleep 0.1; exit 1'
        )
    else:
        body = f'sleep 0.1; printf a > "$last"; sleep {marker}'
    fake = fake_ffmpeg(tmp_path, body)
    out_dir = tmp_path / "o"
    before = fd_count()
    task = asyncio.create_task(start_growing(rplan(), frag_mp4(fake), out_dir=out_dir))
    await asyncio.sleep(delay)
    task.cancel()
    try:
        out = await asyncio.wait_for(task, 10)
    except asyncio.CancelledError:
        out = None
    if out is not None:  # the call won the race: clean up like a caller would
        await out.job.stop()
        await asyncio.gather(out.done, return_exceptions=True)
    await asyncio.sleep(0.15)
    assert ffmpeg_like_pids(marker) == []
    assert not out_dir.exists() or list(out_dir.iterdir()) == []
    assert fd_count() <= before + 1


@posix_only
async def test_cancelled_start_growing_never_warns_about_unretrieved_exceptions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    loop = asyncio.get_running_loop()
    seen: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _l, ctx: seen.append(ctx))
    try:
        fake = fake_ffmpeg(tmp_path, 'sleep 0.1; printf a > "$last"; sleep 5')
        for delay in (0, 0.02, 0.06, 0.15):
            t = asyncio.create_task(start_growing(rplan(), frag_mp4(fake), out_dir=tmp_path / "o"))
            await asyncio.sleep(delay)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        await asyncio.sleep(0.3)
        gc.collect()
        await asyncio.sleep(0.05)
    finally:
        loop.set_exception_handler(None)
    assert seen == []


# ---- end to end: start_growing + server, job death aborts every body -------------------------


@posix_only
async def test_ffmpeg_dying_mid_file_aborts_the_body_and_later_requests_are_404(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        'head -c 20000 /dev/zero > "$last"; sleep 0.5; head -c 5000 /dev/zero >> "$last"; '
        'echo "Conversion failed!" >&2; exit 1',
    )
    out = await start_growing(rplan(), frag_mp4(fake), out_dir=tmp_path / "o")
    assert not out.live and out.job.output is not None
    url = server.add_growing(out.job.output, "video/mp4", out.done)
    async with http.get(url) as resp:
        assert resp.status == 200
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 10)
    with pytest.raises(TranscodeError):
        await out.done
    async with http.get(url) as resp:
        assert resp.status == 404
    await out.job.stop()


@posix_only
async def test_job_stopped_mid_body_aborts_the_body(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    fake = fake_ffmpeg(tmp_path, 'head -c 20000 /dev/zero > "$last"; sleep 30')
    out = await start_growing(rplan(), frag_mp4(fake), out_dir=tmp_path / "o")
    assert out.job.output is not None
    url = server.add_growing(out.job.output, "video/mp4", out.done)
    async with http.get(url) as resp:
        assert await asyncio.wait_for(resp.content.readexactly(20000), 5) == bytes(20000)
        await out.job.stop()  # file deleted too
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 10)


@posix_only
async def test_live_job_killed_mid_body_aborts_the_body(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    (tmp_path / "blocker").write_text("x")
    fake = fake_ffmpeg(tmp_path, "head -c 20000 /dev/zero; sleep 30")
    out = await start_growing(rplan(), frag_mp4(fake), out_dir=tmp_path / "blocker" / "o")
    assert out.live
    url = server.add_live(out.job.chunks(), "video/mp4", out.done)
    async with http.get(url) as resp:
        assert resp.status == 200
        await asyncio.wait_for(resp.content.readexactly(20000), 5)
        pid = out.job.pid
        assert pid is not None
        os.killpg(pid, signal.SIGKILL)
        with pytest.raises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(resp.read(), 10)
    await out.job.stop()


# ---- real ffmpeg, paced with -re: the first bytes arrive before the job ends ------------------


def _noisy_ts(tmp_path: Path) -> Path:
    src = tmp_path / "src.ts"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=d=5:s=640x360:r=25,noise=alls=40:allf=t",
         "-f", "lavfi", "-i", "sine=d=5",
         "-c:v", "libx264", "-b:v", "3M", "-minrate", "3M", "-maxrate", "3M", "-bufsize", "3M",
         "-g", "25", "-c:a", "aac", "-f", "mpegts", str(src)],
        check=True,
    )  # fmt: skip
    return src


@needs_ffmpeg
@pytest.mark.parametrize("live", [False, True])
async def test_real_paced_remux_streams_before_the_job_ends_and_matches_the_file(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path, live: bool
) -> None:
    src = _noisy_ts(tmp_path)
    plan = rplan()

    def build(o: Path | None) -> list[str]:
        argv = build_remux_command(
            "ffmpeg", src, o, plan, audio_source_codec="aac", fragmented=True
        )
        return [argv[0], "-re", *argv[1:]]  # real-time pace: slow writer

    out_dir = tmp_path / "o"
    if live:
        (tmp_path / "blocker").write_text("x")
        out_dir = tmp_path / "blocker" / "o"
    out = await start_growing(plan, build, out_dir=out_dir)
    try:
        assert out.live is live
        if live:
            url = server.add_live(out.job.chunks(), "video/mp4", out.done)
        else:
            assert out.job.output is not None
            url = server.add_growing(out.job.output, "video/mp4", out.done)
        async with http.get(url) as resp:
            assert resp.status == 200 and "Content-Length" not in resp.headers
            first = await asyncio.wait_for(resp.content.read(1024), 10)
            assert first and not out.done.done()  # bytes while ffmpeg is still running
            body = first + await asyncio.wait_for(resp.read(), 30)
        await asyncio.wait_for(out.done, 30)
        if not live:
            assert out.job.output is not None
            assert body == out.job.output.read_bytes()  # nothing lost at the end
        assert body[4:8] == b"ftyp"
    finally:
        await out.job.stop()


@posix_only
async def test_stopping_a_growing_job_without_reading_done_logs_nothing(tmp_path: Path) -> None:
    loop = asyncio.get_running_loop()
    seen: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _l, ctx: seen.append(ctx))
    try:
        fake = fake_ffmpeg(tmp_path, 'printf a > "$last"; sleep 30')
        out = await start_growing(rplan(), frag_mp4(fake), out_dir=tmp_path / "o")
        await out.job.stop()
        await asyncio.sleep(0.1)
        del out
        gc.collect()
        await asyncio.sleep(0.05)
    finally:
        loop.set_exception_handler(None)
    assert seen == []


# ----------------------------------------------------------------------
# M6.19.1: a growing output whose job has already finished is still served chunked from byte 0.
#
# With ``Content-Length`` and ranges the Gen1 reads every fragment header of a fragmented MP4 (one
# ranged request per fragment) before it plays (spike ``m2-growing-file-findings.md`` 2.3); a
# remux of a long remainder finishes before the device's first request, so a resume waited 40 to
# 54 s (``docs/spikes/m619-slow-resume-findings.md``). These tests act as that receiver.

SMALL_DATA = bytes(i % 251 for i in range(5000))


def chunked(resp: aiohttp.ClientResponse) -> bool:
    return (
        resp.status == 200
        and resp.headers["Accept-Ranges"] == "none"
        and "Content-Length" not in resp.headers
    )


@pytest.mark.parametrize(
    ("headers", "status", "body"),
    [
        ({}, 200, SMALL_DATA),
        ({"Range": "bytes=0-"}, 200, SMALL_DATA),  # what the Gen1 sends first
        (
            {"Range": " BYTES=0-99 "},
            200,
            SMALL_DATA,
        ),  # from 0: the range is ignored, as while growing
        ({"Range": "bytes=0-", "If-Range": '"x"'}, 200, SMALL_DATA),
        ({"Range": "items=5-"}, 200, SMALL_DATA),  # another unit: ignored
        ({"Range": "bytes=10-19"}, 206, SMALL_DATA[10:20]),  # a resume after a cut: real ranges
        ({"Range": "bytes=4990-"}, 206, SMALL_DATA[4990:]),
        ({"Range": "bytes=-10"}, 206, SMALL_DATA[-10:]),
        ({"Range": "bytes=6000-"}, 416, b""),
    ],
)
async def test_finished_growing_output_is_chunked_from_byte_0_only(
    server: MediaServer,
    http: aiohttp.ClientSession,
    tmp_path: Path,
    headers: dict[str, str],
    status: int,
    body: bytes,
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(SMALL_DATA)
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_result(None)
    url = server.add_growing(path, "video/mp4", writer)
    async with http.get(url, headers=headers) as resp:
        assert resp.status == status
        if status == 200:
            assert chunked(resp)
        elif status == 206:
            assert resp.headers["Accept-Ranges"] == "bytes"
            assert resp.headers["Content-Length"] == str(len(body))
        assert await asyncio.wait_for(resp.read(), 5) == body
    assert not server._streaming


async def test_head_of_a_finished_growing_output_is_chunked(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    path = tmp_path / "g.mp4"
    path.write_bytes(SMALL_DATA)
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_result(None)
    url = server.add_growing(path, "video/mp4", writer)
    async with http.head(url) as resp:
        assert chunked(resp)


async def test_complete_file_is_still_ranged_from_byte_0(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    """``add`` (DIRECT plans) keeps length and ranges: native seek needs them."""
    path = tmp_path / "d.mp4"
    path.write_bytes(SMALL_DATA)
    url = server.add(path, "video/mp4")
    async with http.get(url, headers={"Range": "bytes=0-"}) as resp:
        assert resp.status == 206 and resp.headers["Content-Length"] == str(len(SMALL_DATA))
        assert resp.headers["Accept-Ranges"] == "bytes"


def _h264_eac3_mkv(tmp_path: Path) -> Path:
    src = tmp_path / "src.mkv"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=d=6:s=160x120:r=25",
         "-f", "lavfi", "-i", "sine=d=6",
         "-c:v", "libx264", "-g", "25", "-c:a", "eac3", str(src)],
        check=True,
    )  # fmt: skip
    return src


@needs_ffmpeg
async def test_a_remux_that_ends_before_the_first_request_is_served_chunked(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    """The reported case offline: H.264 + E-AC-3 in MKV, remux to fragmented MP4 with ``-ss``;
    the job ends before the receiver's first ``GET bytes=0-`` (its launch takes about 1.6 s)."""
    src = _h264_eac3_mkv(tmp_path)
    plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    out = await start_growing(
        plan,
        lambda o: build_remux_command(
            "ffmpeg", src, o, plan, audio_source_codec="eac3", fragmented=True
        ),
        out_dir=tmp_path / "o",
    )
    try:
        assert not out.live and out.job.output is not None
        url = server.add_growing(out.job.output, "video/mp4", out.done)
        await asyncio.wait_for(out.done, 30)  # finished before the device asks
        async with http.get(url, headers={"Range": "bytes=0-"}) as resp:
            assert chunked(resp)
            body = await asyncio.wait_for(resp.read(), 10)
        assert body == out.job.output.read_bytes()
        assert body[4:8] == b"ftyp" and b"moof" in body
    finally:
        await out.job.stop()


# ----------------------------------------------------------------------
# Tester additions for M6.19.1: edges of the finished-growing-item rule.


def _done(path: Path, data: bytes = SMALL_DATA) -> "asyncio.Future[None]":
    path.write_bytes(data)
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_result(None)
    return writer


@pytest.mark.parametrize(
    ("rng", "status"),
    [
        ("bytes=0-0", 200),
        ("bytes=00-", 200),
        ("bytes= 0-", 416),  # malformed: the ranged handler, as before
        ("bytes=0-,5-9", 416),  # multi-range: unchanged 416
        ("BYTES=0-", 200),
        ("bytes=1-", 206),
        ("bytes=-0", 416),
    ],
)
async def test_range_forms(server, http, tmp_path, rng, status) -> None:  # type: ignore[no-untyped-def]
    url = server.add_growing(tmp_path / "g.mp4", "video/mp4", _done(tmp_path / "g.mp4"))
    async with http.get(url, headers={"Range": rng}) as resp:
        assert resp.status == status
        await resp.read()


async def test_failed_writer_is_404_even_from_zero(server, http, tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "g.mp4"
    path.write_bytes(SMALL_DATA)
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    writer.set_exception(RuntimeError("x"))
    url = server.add_growing(path, "video/mp4", writer)
    for headers in ({}, {"Range": "bytes=0-"}, {"Range": "bytes=10-"}):
        async with http.get(url, headers=headers) as resp:
            assert resp.status == 404
    path2 = tmp_path / "h.mp4"
    path2.write_bytes(SMALL_DATA)
    cancelled: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    cancelled.cancel()
    url = server.add_growing(path2, "video/mp4", cancelled)
    async with http.get(url, headers={"Range": "bytes=0-"}) as resp:
        assert resp.status == 404


async def test_concurrent_from_zero_requests_of_a_finished_item(server, http, tmp_path) -> None:  # type: ignore[no-untyped-def]
    big = bytes(i % 253 for i in range(3_000_000))
    url = server.add_growing(tmp_path / "g.mp4", "video/mp4", _done(tmp_path / "g.mp4", big))

    async def get(rng: str | None) -> tuple[int, bytes]:
        headers = {"Range": rng} if rng else {}
        async with http.get(url, headers=headers) as resp:
            return resp.status, await resp.read()

    results = await asyncio.wait_for(
        asyncio.gather(*[get(r) for r in (None, "bytes=0-", "bytes=100-", None, "bytes=0-") * 6]),
        20,
    )
    for (status, body), rng in zip(
        results, (None, "bytes=0-", "bytes=100-", None, "bytes=0-") * 6, strict=True
    ):
        assert (status, body) == ((206, big[100:]) if rng == "bytes=100-" else (200, big))
    assert not server._streaming


async def test_revoke_mid_body_aborts_a_finished_item(server, http, tmp_path) -> None:  # type: ignore[no-untyped-def]
    big = bytes(8_000_000)
    url = server.add_growing(tmp_path / "g.mp4", "video/mp4", _done(tmp_path / "g.mp4", big))
    async with http.get(url) as resp:
        assert resp.status == 200
        await resp.content.readexactly(1000)
        server.revoke(url)
        with pytest.raises((aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError)):
            await asyncio.wait_for(resp.read(), 10)
    async with http.get(url) as resp:
        assert resp.status == 404
    assert not server._streaming


async def test_writer_finishes_between_two_requests(server, http, tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "g.mp4"
    path.write_bytes(SMALL_DATA)
    writer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    url = server.add_growing(path, "video/mp4", writer)
    task = asyncio.ensure_future(http.get(url))
    resp = await asyncio.wait_for(task, 5)
    await resp.content.readexactly(100)  # held, running job
    writer.set_result(None)
    assert await asyncio.wait_for(resp.read(), 5) == SMALL_DATA[100:]
    resp.release()
    async with http.get(url, headers={"Range": "bytes=0-"}) as again:  # now finished
        assert again.status == 200 and again.headers["Accept-Ranges"] == "none"
        assert await again.read() == SMALL_DATA
    async with http.get(url, headers={"Range": "bytes=4000-"}) as again:
        assert again.status == 206 and await again.read() == SMALL_DATA[4000:]


async def test_very_short_and_empty_finished_files(server, http, tmp_path) -> None:  # type: ignore[no-untyped-def]
    for name, data in (("one", b"x"), ("empty", b"")):
        url = server.add_growing(tmp_path / name, "video/mp4", _done(tmp_path / name, data))
        async with http.get(url, headers={"Range": "bytes=0-"}) as resp:
            assert resp.status == 200 and await resp.read() == data
        async with http.get(url, headers={"Range": "bytes=1-"}) as resp:
            assert resp.status == 416


async def test_finished_file_deleted_is_404(server, http, tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "g.mp4"
    url = server.add_growing(path, "video/mp4", _done(path))
    path.unlink()
    async with http.get(url) as resp:
        assert resp.status == 404
