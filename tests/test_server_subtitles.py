"""M3.3.1: ``/sub/<token>/<track>.vtt`` on the media server. Real sockets on loopback."""

import asyncio
import functools
import logging
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import pytest
from yarl import URL

from chromecastplaylist.core.errors import SubtitleExtractError
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import VTT_CONTENT_TYPE, MediaServer
from chromecastplaylist.core.subtitles import EmbeddedSubtitleWorker, SubtitleCache
from fake_cast import wait_until
from helpers.subtitles_embedded import SRT, alive, fake_ffmpeg, media

RANGE = PortRange(20300, 20399)
VTT = "WEBVTT\n\n00:00.500 --> 00:02.000\nHello\n"


@pytest.fixture
async def server() -> AsyncIterator[MediaServer]:
    srv = MediaServer("127.0.0.1", RANGE, allow_loopback=True)
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
def files(tmp_path: Path) -> tuple[Path, Path]:
    film, vtt = tmp_path / "film.mp4", tmp_path / "en.vtt"
    film.write_bytes(b"x" * 100)
    vtt.write_text(VTT, encoding="utf-8")
    return film, vtt


async def test_track_is_served_with_cors_and_vtt_type(
    server: MediaServer, http: aiohttp.ClientSession, files: tuple[Path, Path]
) -> None:
    media_url = server.add(files[0], "video/mp4")
    url = server.add_subtitle(media_url, 100, files[1])
    token = media_url.rsplit("/", 1)[-1]
    assert url == f"http://127.0.0.1:{server.port}/sub/{token}/100.vtt"
    async with http.get(url, headers={"Range": "bytes=0-3"}) as response:
        assert response.status == 200  # Range ignored: the whole small file
        assert response.headers["Content-Type"] == VTT_CONTENT_TYPE
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert await response.text() == VTT
    async with http.head(url) as response:
        assert response.status == 200 and response.headers["Content-Type"] == VTT_CONTENT_TYPE
    async with http.options(url) as response:
        assert response.status == 204
        assert response.headers["Access-Control-Allow-Origin"] == "*"


async def test_unknown_tracks_and_tokens_are_404(
    server: MediaServer, http: aiohttp.ClientSession, files: tuple[Path, Path]
) -> None:
    media_url = server.add(files[0], "video/mp4")
    url = server.add_subtitle(media_url, 100, files[1])
    base = url.rsplit("/", 1)[0]
    token = media_url.rsplit("/", 1)[-1]
    port = server.port
    for bad in (
        f"{base}/101.vtt",
        f"http://127.0.0.1:{port}/sub/nope/100.vtt",
        f"{base}/100.srt",
        f"{base}/abc.vtt",
        f"{base}/-1.vtt",
        f"{base}/1234567890.vtt",
        f"http://127.0.0.1:{port}/sub/{token}/../100.vtt",
    ):
        async with http.get(bad) as response:
            assert response.status == 404, bad


async def test_strangers_get_403(files: tuple[Path, Path], http: aiohttp.ClientSession) -> None:
    srv = MediaServer("127.0.0.1", RANGE, allowed_ips=["192.0.2.10"])  # loopback not allowed
    await srv.start()
    try:
        url = srv.add_subtitle(srv.add(files[0], "video/mp4"), 100, files[1])
        async with http.get(url) as response:
            assert response.status == 403
        async with http.options(url) as response:
            assert response.status == 403
    finally:
        await srv.stop()


async def test_tracks_expire_with_their_media(
    server: MediaServer, http: aiohttp.ClientSession, files: tuple[Path, Path]
) -> None:
    first = server.add(files[0], "video/mp4")
    second = server.add(files[0], "video/mp4")
    a = server.add_subtitle(first, 100, files[1])
    b = server.add_subtitle(second, 100, files[1])
    server.revoke(first)
    async with http.get(a) as response:
        assert response.status == 404
    async with http.get(b) as response:
        assert response.status == 200
    server.clear()
    async with http.get(b) as response:
        assert response.status == 404


async def test_add_subtitle_refuses_unknown_media_and_bad_ids(
    server: MediaServer, files: tuple[Path, Path]
) -> None:
    media_url = server.add(files[0], "video/mp4")
    with pytest.raises(ValueError):
        server.add_subtitle(media_url + "x", 100, files[1])
    for bad in (0, -1, True):
        with pytest.raises(ValueError):
            server.add_subtitle(media_url, bad, files[1])


async def test_missing_file_and_failing_provider_are_404(
    server: MediaServer, http: aiohttp.ClientSession, files: tuple[Path, Path], tmp_path: Path
) -> None:
    async def failing() -> Path:
        raise SubtitleExtractError("ffmpeg could not extract the subtitle track at /secret")

    media_url = server.add(files[0], "video/mp4")
    gone = server.add_subtitle(media_url, 100, tmp_path / "gone.vtt")
    failed = server.add_subtitle(media_url, 101, failing)
    for url in (gone, failed):
        async with http.get(url) as response:
            assert response.status == 404
            assert "secret" not in await response.text()


async def test_provider_is_awaited_on_request(
    server: MediaServer, http: aiohttp.ClientSession, files: tuple[Path, Path]
) -> None:
    calls = 0

    async def provide() -> Path:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return files[1]

    url = server.add_subtitle(server.add(files[0], "video/mp4"), 100, provide)
    assert calls == 0  # nothing runs before the device asks
    async with http.get(url) as response:
        assert response.status == 200 and await response.text() == VTT
    assert calls == 1


async def test_revoked_while_the_provider_runs_is_404(
    server: MediaServer, http: aiohttp.ClientSession, files: tuple[Path, Path]
) -> None:
    started = asyncio.Event()

    async def slow() -> Path:
        started.set()
        await asyncio.sleep(0.2)
        return files[1]

    media_url = server.add(files[0], "video/mp4")
    url = server.add_subtitle(media_url, 100, slow)
    request = asyncio.create_task(http.get(url))
    await started.wait()
    server.revoke(media_url)
    async with await request as response:
        assert response.status == 404


async def test_worker_close_while_the_device_waits_is_503_not_a_crash(
    server: MediaServer,
    http: aiohttp.ClientSession,
    files: tuple[Path, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tester 113: ``close()`` raises CancelledError in a waiting ``get``; the server copes."""
    worker = EmbeddedSubtitleWorker(
        SubtitleCache(tmp_path / "cache"), ffmpeg=fake_ffmpeg(tmp_path, "time.sleep(30)")
    )
    getter = functools.partial(worker.get, "fp", files[0], SRT)
    url = server.add_subtitle(server.add(files[0], "video/mp4"), 100, getter)
    request = asyncio.create_task(http.get(url))
    await wait_until(lambda: bool(worker._jobs), 5)  # the device's request started the job
    await worker.close()
    async with asyncio.timeout(5), await request as response:
        assert response.status == 503
    assert "Traceback" not in caplog.text and not worker._jobs


async def test_client_gone_while_waiting_does_not_cancel_the_shared_job(
    server: MediaServer, files: tuple[Path, Path], tmp_path: Path
) -> None:
    worker = EmbeddedSubtitleWorker(
        SubtitleCache(tmp_path / "cache"), ffmpeg=fake_ffmpeg(tmp_path, "time.sleep(30)")
    )
    getter = functools.partial(worker.get, "fp", files[0], SRT)
    url = server.add_subtitle(server.add(files[0], "video/mp4"), 100, getter)
    async with aiohttp.ClientSession() as session:
        request = asyncio.create_task(session.get(url))
        await wait_until(lambda: bool(worker._jobs), 5)
        request.cancel()  # the device hangs up
        with pytest.raises(asyncio.CancelledError):
            await request
    await asyncio.sleep(0.1)
    assert len(worker._jobs) == 1 and not next(iter(worker._jobs.values())).done()
    await worker.close()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")
async def test_embedded_track_extracted_on_request_through_the_worker(
    server: MediaServer, http: aiohttp.ClientSession, tmp_path: Path
) -> None:
    source = media("sub_srt.mkv")
    worker = EmbeddedSubtitleWorker(SubtitleCache(tmp_path / "cache"))
    getter = functools.partial(worker.get, "fp", source, SRT)
    url = server.add_subtitle(server.add(source, "video/x-matroska"), 100, getter)
    try:
        async with http.get(url) as response:
            assert response.status == 200
            text = await response.text()
        assert text.startswith("WEBVTT") and text.count("-->") == 5
    finally:
        await worker.close()


# ----------------------------------------------------------------------
# M3.3.1 tester additions: attacks on ``/sub/<token>/<track>.vtt``. Real sockets on loopback.


async def raw_status(port: int, target: str, method: str = "GET") -> int:
    """Send the request line as written (no client-side normalisation of ``..`` or ``%``)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"{method} {target} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
    await writer.drain()
    line = await reader.readline()
    writer.close()
    return int(line.split()[1])


async def test_path_tricks_never_reach_a_file(
    server: MediaServer, files: tuple[Path, Path]
) -> None:
    media_url = server.add(files[0], "video/mp4")
    token = media_url.rsplit("/", 1)[-1]
    server.add_subtitle(media_url, 100, files[1])
    port = server.port
    assert port is not None
    for target in (
        f"/sub/{token}/../../etc/passwd",
        f"/sub/{token}/%2e%2e/100.vtt",
        f"/sub/{token}%2F..%2F100.vtt",
        f"/sub/{token}/100.vtt%00",
        f"/sub/{token}/100.vtt/extra",
        f"/sub/{token}/1e2.vtt",
        f"/sub/{token}/+100.vtt",
        f"/sub/{token}/ 100.vtt",
        f"/sub/{token}/٢٠٠.vtt",  # arabic-indic digits
        "/sub/%2e%2e/100.vtt",
        "/sub/",
        "/sub",
    ):
        status = await raw_status(port, target.replace("٢٠٠", "%D9%A2%D9%A0%D9%A0"))
        assert status in (400, 404, 405), (target, status)
    # control: the legitimate path works
    assert await raw_status(port, f"/sub/{token}/100.vtt") == 200


async def test_track_under_another_medias_token_is_404(
    server: MediaServer, files: tuple[Path, Path]
) -> None:
    first = server.add(files[0], "video/mp4")
    second = server.add(files[0], "video/mp4")
    server.add_subtitle(first, 100, files[1])
    t2 = second.rsplit("/", 1)[-1]
    assert await raw_status(server.port or 0, f"/sub/{t2}/100.vtt") == 404


async def test_add_subtitle_refuses_sub_urls_and_revoked_media(
    server: MediaServer, files: tuple[Path, Path]
) -> None:
    media_url = server.add(files[0], "video/mp4")
    sub_url = server.add_subtitle(media_url, 100, files[1])
    with pytest.raises(ValueError):
        server.add_subtitle(sub_url, 101, files[1])  # token would be "100.vtt"
    server.revoke(media_url)
    with pytest.raises(ValueError):
        server.add_subtitle(media_url, 101, files[1])
    assert server._subs == {}


async def test_foreign_exception_text_and_path_stay_out_of_body_and_log(
    server: MediaServer, files: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    async def boom() -> Path:
        raise RuntimeError("/home/secret/dir/file.mkv leaked pin=1234")

    url = server.add_subtitle(server.add(files[0], "video/mp4"), 100, boom)
    caplog.set_level(logging.DEBUG)
    async with aiohttp.ClientSession() as http, http.get(url) as response:
        assert response.status == 404
        body = await response.text()
    assert "secret" not in body and "secret" not in caplog.text and "1234" not in caplog.text


async def test_provider_returning_a_directory_or_unreadable_is_404(
    server: MediaServer, files: tuple[Path, Path], tmp_path: Path
) -> None:
    media_url = server.add(files[0], "video/mp4")
    server.add_subtitle(media_url, 100, tmp_path)  # a directory
    assert await raw_status(server.port or 0, f"/sub/{media_url.rsplit('/', 1)[-1]}/100.vtt") == 404


async def test_stop_does_not_hang_on_a_provider_that_never_returns(
    files: tuple[Path, Path],
) -> None:
    srv = MediaServer("127.0.0.1", RANGE, allow_loopback=True)
    await srv.start()
    started = asyncio.Event()

    async def never() -> Path:
        started.set()
        await asyncio.Event().wait()
        return files[1]

    url = srv.add_subtitle(srv.add(files[0], "video/mp4"), 100, never)
    async with aiohttp.ClientSession() as http:
        request = asyncio.create_task(http.get(url))
        await started.wait()
        begin = time.monotonic()
        await asyncio.wait_for(srv.stop(), 5)
        assert time.monotonic() - begin < 2.5
        with pytest.raises((aiohttp.ClientError, asyncio.CancelledError)):
            async with await request:
                pass


async def test_clear_while_a_provider_runs_is_404(
    server: MediaServer, files: tuple[Path, Path]
) -> None:
    started = asyncio.Event()

    async def slow() -> Path:
        started.set()
        await asyncio.sleep(0.2)
        return files[1]

    server.add_subtitle(url_media := server.add(files[0], "video/mp4"), 100, slow)
    path = f"/sub/{url_media.rsplit('/', 1)[-1]}/100.vtt"
    request = asyncio.create_task(raw_status(server.port or 0, path))
    await started.wait()
    server.clear()
    assert await request == 404


async def test_replacing_a_track_source_while_it_runs_is_404_not_stale(
    server: MediaServer, files: tuple[Path, Path]
) -> None:
    """Documented behaviour: the in-flight request sees a replaced source as gone."""
    started = asyncio.Event()

    async def slow() -> Path:
        started.set()
        await asyncio.sleep(0.2)
        return files[1]

    media_url = server.add(files[0], "video/mp4")
    server.add_subtitle(media_url, 100, slow)
    path = f"/sub/{media_url.rsplit('/', 1)[-1]}/100.vtt"
    request = asyncio.create_task(raw_status(server.port or 0, path))
    await started.wait()
    server.add_subtitle(media_url, 100, files[1])
    assert await request == 404
    assert await raw_status(server.port or 0, path) == 200  # the new source works


async def test_head_runs_the_provider_once_and_is_harmless(
    server: MediaServer, files: tuple[Path, Path]
) -> None:
    calls = 0

    async def provide() -> Path:
        nonlocal calls
        calls += 1
        return files[1]

    media_url = server.add(files[0], "video/mp4")
    url = server.add_subtitle(media_url, 100, provide)
    async with aiohttp.ClientSession() as http, http.head(url) as response:
        assert response.status == 200
        assert await response.read() == b""
    assert calls == 1


async def test_fifty_concurrent_readers_run_ffmpeg_once(
    server: MediaServer, files: tuple[Path, Path], tmp_path: Path
) -> None:
    counter, pid_file = tmp_path / "runs", tmp_path / "pid"
    body = (
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"open({str(counter)!r}, 'a').write('x')\n"
        "time.sleep(0.5)\n"
        "sys.stdout.write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\nhi\\n')\n"
    )
    worker = EmbeddedSubtitleWorker(
        SubtitleCache(tmp_path / "cache"), ffmpeg=fake_ffmpeg(tmp_path, body)
    )
    getter = functools.partial(worker.get, "fp", files[0], SRT)
    url = server.add_subtitle(server.add(files[0], "video/mp4"), 100, getter)
    try:
        async with aiohttp.ClientSession() as http:

            async def one() -> tuple[int, str]:
                async with http.get(url) as response:
                    return response.status, await response.text()

            results = await asyncio.gather(*(one() for _ in range(50)))
        assert {status for status, _ in results} == {200}
        assert {text for _, text in results} == {"WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n"}
        assert counter.read_text() == "x"
    finally:
        await worker.close()
    assert not alive(int(pid_file.read_text()))


async def test_client_hangup_then_close_leaves_no_ffmpeg(
    server: MediaServer, files: tuple[Path, Path], tmp_path: Path
) -> None:
    pid_file = tmp_path / "pid"
    body = f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)"
    worker = EmbeddedSubtitleWorker(
        SubtitleCache(tmp_path / "cache"), ffmpeg=fake_ffmpeg(tmp_path, body)
    )
    getter = functools.partial(worker.get, "fp", files[0], SRT)
    url = server.add_subtitle(server.add(files[0], "video/mp4"), 100, getter)
    async with aiohttp.ClientSession() as http:
        request = asyncio.create_task(http.get(URL(url)))
        await wait_until(lambda: pid_file.is_file() and pid_file.stat().st_size > 0, 5)
        request.cancel()
    await worker.close()
    await asyncio.sleep(0.2)
    assert not alive(int(pid_file.read_text()))


async def test_real_embedded_fixture_with_bad_track_index_is_404(
    server: MediaServer, files: tuple[Path, Path], tmp_path: Path
) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg")
    source = media("sub_srt.mkv")
    worker = EmbeddedSubtitleWorker(SubtitleCache(tmp_path / "cache"))
    from dataclasses import replace

    bad = replace(SRT, index=99)
    url = server.add_subtitle(
        server.add(source, "video/x-matroska"),
        100,
        functools.partial(worker.get, "fp", source, bad),
    )
    try:
        async with aiohttp.ClientSession() as http, http.get(url) as response:
            assert response.status == 404
    finally:
        await worker.close()
