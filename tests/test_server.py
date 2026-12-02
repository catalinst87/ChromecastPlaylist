"""Media server (M1.5): ranges, tokens, client allow-list, binding. Real sockets on loopback."""

import asyncio
import hashlib
import os
import random
import shutil
import socket
import struct
from collections.abc import AsyncIterator
from pathlib import Path
from typing import BinaryIO

import aiohttp
import pytest

from chromecastplaylist.core import server as server_module
from chromecastplaylist.core.errors import NoFreePortError
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import (
    MediaServer,
    _parse_range,
    _Span,
    _Unsatisfiable,
    url_host,
)

SIZE = 1000
DATA = bytes(i % 251 for i in range(SIZE))
RANGE = PortRange(20100, 20199)


@pytest.fixture
def media_file(tmp_path: Path) -> Path:
    path = tmp_path / "film.mp4"
    path.write_bytes(DATA)
    return path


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


@pytest.fixture
def url(server: MediaServer, media_file: Path) -> str:
    return server.add(media_file, "video/mp4")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("bytes=0-0", _Span(0, 0)),
        ("bytes=10-19", _Span(10, 19)),
        ("bytes=990-", _Span(990, 999)),
        ("bytes=0-", _Span(0, 999)),
        ("bytes=-10", _Span(990, 999)),
        ("bytes=-5000", _Span(0, 999)),  # suffix longer than the file: all of it
        ("bytes=900-5000", _Span(900, 999)),  # end clipped
        ("BYTES=1-2", _Span(1, 2)),
        ("items=1-2", None),  # unknown unit: ignored
    ],
)
def test_parse_range_ok(header: str, expected: _Span | None) -> None:
    assert _parse_range(header, SIZE) == expected


@pytest.mark.parametrize(
    "header",
    ["bytes=1000-", "bytes=5000-6000", "bytes=-0", "bytes=-", "bytes=5-2", "bytes=0-1,5-6",
     "bytes=a-b", "bytes=1-2-3", "bytes=", "bytes=-1,-2"],
)  # fmt: skip
def test_parse_range_rejected(header: str) -> None:
    with pytest.raises(_Unsatisfiable):
        _parse_range(header, SIZE)


def test_parse_range_empty_file() -> None:
    for header in ("bytes=0-", "bytes=-1", "bytes=0-0"):
        with pytest.raises(_Unsatisfiable):
            _parse_range(header, 0)


async def test_full_get(http: aiohttp.ClientSession, url: str) -> None:
    async with http.get(url) as r:
        assert r.status == 200
        assert await r.read() == DATA
        assert r.headers["Accept-Ranges"] == "bytes"
        assert r.headers["Content-Type"] == "video/mp4"
        assert r.headers["Content-Length"] == str(SIZE)
        assert r.headers["Access-Control-Allow-Origin"] == "*"
        assert "Content-Range" in r.headers["Access-Control-Expose-Headers"]


@pytest.mark.parametrize(
    ("header", "first", "last"),
    [
        ("bytes=0-0", 0, 0),  # first byte
        ("bytes=-10", 990, 999),  # suffix
        ("bytes=500-", 500, 999),  # open ended
        ("bytes=990-5000", 990, 999),  # end beyond EOF is clipped
    ],
)
async def test_ranges(
    http: aiohttp.ClientSession, url: str, header: str, first: int, last: int
) -> None:
    async with http.get(url, headers={"Range": header}) as r:
        assert r.status == 206
        assert r.headers["Content-Range"] == f"bytes {first}-{last}/{SIZE}"
        assert r.headers["Content-Length"] == str(last - first + 1)
        assert r.headers["Access-Control-Allow-Origin"] == "*"
        assert await r.read() == DATA[first : last + 1]


@pytest.mark.parametrize(
    "header", ["bytes=1000-", "bytes=99999-", "bytes=-0", "bytes=0-1,5-6", "bytes=zz"]
)
async def test_unsatisfiable_and_multi_range_give_416(
    http: aiohttp.ClientSession, url: str, header: str
) -> None:
    async with http.get(url, headers={"Range": header}) as r:
        assert r.status == 416
        assert r.headers["Content-Range"] == f"bytes */{SIZE}"
        assert r.headers["Access-Control-Allow-Origin"] == "*"
        assert await r.read() == b""


async def test_unknown_range_unit_is_ignored(http: aiohttp.ClientSession, url: str) -> None:
    async with http.get(url, headers={"Range": "items=1-2"}) as r:
        assert r.status == 200
        assert await r.read() == DATA


async def test_if_range_is_ignored_safely(http: aiohttp.ClientSession, url: str) -> None:
    """No validators are sent, so If-Range never matches: the whole file, never a stale slice."""
    for value in ('"abc"', "Wed, 21 Oct 2015 07:28:00 GMT", ""):
        async with http.get(url, headers={"Range": "bytes=0-9", "If-Range": value}) as r:
            assert r.status == 200
            assert await r.read() == DATA
            assert "ETag" not in r.headers
            assert "Last-Modified" not in r.headers


async def test_head(http: aiohttp.ClientSession, url: str) -> None:
    async with http.head(url) as r:
        assert r.status == 200
        assert r.headers["Content-Length"] == str(SIZE)
        assert r.headers["Accept-Ranges"] == "bytes"
        assert r.headers["Content-Type"] == "video/mp4"
        assert await r.read() == b""
    async with http.head(url, headers={"Range": "bytes=10-19"}) as r:
        assert r.status == 206
        assert r.headers["Content-Length"] == "10"
        assert r.headers["Content-Range"] == f"bytes 10-19/{SIZE}"


async def test_preflight(http: aiohttp.ClientSession, url: str) -> None:
    async with http.options(
        url, headers={"Origin": "http://x", "Access-Control-Request-Headers": "range"}
    ) as r:
        assert r.status == 204
        assert r.headers["Access-Control-Allow-Origin"] == "*"
        assert "Range" in r.headers["Access-Control-Allow-Headers"]


@pytest.mark.parametrize("method", ["post", "put", "delete", "patch"])
async def test_other_methods_not_allowed(
    http: aiohttp.ClientSession, url: str, method: str
) -> None:
    async with getattr(http, method)(url) as r:
        assert r.status == 405


async def test_empty_file(http: aiohttp.ClientSession, server: MediaServer, tmp_path: Path) -> None:
    path = tmp_path / "empty.mp4"
    path.write_bytes(b"")
    url = server.add(path, "video/mp4")
    async with http.get(url) as r:
        assert r.status == 200
        assert await r.read() == b""
    async with http.get(url, headers={"Range": "bytes=0-"}) as r:
        assert r.status == 416


# --- tokens -----------------------------------------------------------------------------------


async def test_unknown_token_and_other_paths_are_404(
    http: aiohttp.ClientSession, server: MediaServer, url: str
) -> None:
    base = url.rsplit("/", 1)[0]
    root = f"http://127.0.0.1:{server.port}"
    targets = [f"{base}/nope", f"{base}/", f"{base}/..%2f..%2fetc%2fpasswd", f"{base}/a/b"]
    for target in [*targets, f"{root}/", f"{root}/media"]:
        async with http.get(target) as r:
            assert r.status == 404, target
            assert r.headers["Access-Control-Allow-Origin"] == "*"


async def test_path_is_never_taken_from_the_url(
    http: aiohttp.ClientSession, server: MediaServer, url: str, tmp_path: Path
) -> None:
    (tmp_path / "secret.txt").write_text("secret")
    for tail in ("secret.txt", f"{tmp_path}/secret.txt".lstrip("/"), "%2e%2e/secret.txt"):
        async with http.get(f"http://127.0.0.1:{server.port}/media/{tail}") as r:
            assert r.status == 404
        async with http.get(f"http://127.0.0.1:{server.port}/{tail}") as r:
            assert r.status == 404


async def test_tokens_are_random_and_long(server: MediaServer, media_file: Path) -> None:
    tokens = {server.add(media_file, "video/mp4").rsplit("/", 1)[1] for _ in range(50)}
    assert len(tokens) == 50
    assert all(len(t) >= 32 for t in tokens)


async def test_clear_expires_every_token(
    http: aiohttp.ClientSession, server: MediaServer, url: str, media_file: Path
) -> None:
    other = server.add(media_file, "video/mp4")
    server.clear()
    for u in (url, other):
        async with http.get(u) as r:
            assert r.status == 404
    new = server.add(media_file, "video/mp4")  # replacement item works
    async with http.get(new) as r:
        assert r.status == 200


async def test_revoke_one_token(
    http: aiohttp.ClientSession, server: MediaServer, url: str, media_file: Path
) -> None:
    other = server.add(media_file, "video/mp4")
    server.revoke(url)
    server.revoke("http://x/media/unknown")  # ignored
    async with http.get(url) as r:
        assert r.status == 404
    async with http.get(other) as r:
        assert r.status == 200


async def test_stop_expires_tokens_and_closes_port(
    http: aiohttp.ClientSession, server: MediaServer, url: str
) -> None:
    await server.stop()
    assert server.port is None
    with pytest.raises(aiohttp.ClientConnectionError):
        async with http.get(url):
            pass
    with pytest.raises(RuntimeError):
        server.add(Path("x"), "video/mp4")
    await server.stop()  # repeatable


async def test_file_that_vanished_or_is_a_directory_is_404(
    http: aiohttp.ClientSession, server: MediaServer, media_file: Path, tmp_path: Path
) -> None:
    gone = server.add(media_file, "video/mp4")
    directory = server.add(tmp_path, "video/mp4")
    await asyncio.to_thread(media_file.unlink)
    for u in (gone, directory):
        async with http.get(u) as r:
            assert r.status == 404
            assert str(tmp_path) not in await r.text()


# --- client allow-list ------------------------------------------------------------------------


async def test_only_allowed_ips_are_served(
    http: aiohttp.ClientSession, media_file: Path, tmp_path: Path
) -> None:
    srv = MediaServer("127.0.0.1", RANGE, allowed_ips=["127.0.0.2"])
    await srv.start()
    try:
        url = srv.add(media_file, "video/mp4")
        async with http.get(url) as r:  # we come from 127.0.0.1: not on the list
            assert r.status == 403
            assert await r.read() == b""
        # a wrong token from a stranger is 403 too: no way to probe which tokens exist
        async with http.get(url + "x") as r:
            assert r.status == 403
        async with http.options(url) as r:
            assert r.status == 403
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(local_addr=("127.0.0.2", 0))
        ) as device:
            async with device.get(url) as r:
                assert r.status == 200
                assert await r.read() == DATA
            async with device.get(url + "x") as r:
                assert r.status == 404
            srv.set_allowed_ips([])
            async with device.get(url) as r:
                assert r.status == 403
    finally:
        await srv.stop()


async def test_nobody_is_allowed_by_default(http: aiohttp.ClientSession, media_file: Path) -> None:
    srv = MediaServer("127.0.0.1", RANGE)
    await srv.start()
    try:
        async with http.get(srv.add(media_file, "video/mp4")) as r:
            assert r.status == 403
    finally:
        await srv.stop()


def test_allowed_ips_ignore_garbage_and_unmap() -> None:
    srv = MediaServer(
        "127.0.0.1", RANGE, allowed_ips=["", "nope", "::ffff:192.168.7.5", "fe80::1%eth0"]
    )
    assert {str(a) for a in srv._allowed} == {"192.168.7.5", "fe80::1"}


# --- concurrency and disconnects --------------------------------------------------------------


async def test_concurrent_readers(http: aiohttp.ClientSession, url: str) -> None:
    async def fetch(i: int) -> bytes:
        first = (i * 37) % SIZE
        async with http.get(url, headers={"Range": f"bytes={first}-"}) as r:
            assert r.status == 206
            return await r.read()

    results = await asyncio.gather(*(fetch(i) for i in range(40)))
    assert list(results) == [DATA[(i * 37) % SIZE :] for i in range(40)]


async def test_client_disconnect_mid_body_releases_the_file(
    http: aiohttp.ClientSession,
    server: MediaServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[BinaryIO] = []

    def tracking_open(path: Path) -> BinaryIO:
        handle = path.open("rb")
        opened.append(handle)  # keeps a reference, so only an explicit close() counts
        return handle

    monkeypatch.setattr(server_module, "_open", tracking_open)
    big = tmp_path / "big.mp4"
    big.write_bytes(os.urandom(1024) * 16 * 1024)  # 16 MiB
    url = server.add(big, "video/mp4")
    for _ in range(5):
        r = await http.get(url)
        await r.content.readexactly(1000)
        r.close()  # hang up mid-body
    for _ in range(100):
        await asyncio.sleep(0.05)
        if all(h.closed for h in opened):
            break
    assert len(opened) == 5
    assert all(h.closed for h in opened)
    async with http.get(url, headers={"Range": "bytes=0-9"}) as r:  # server still healthy
        assert r.status == 206


async def test_revoking_cuts_a_running_stream(
    http: aiohttp.ClientSession, server: MediaServer, tmp_path: Path
) -> None:
    big = tmp_path / "big.mp4"
    big.write_bytes(os.urandom(1024) * 16 * 1024)
    url = server.add(big, "video/mp4")
    async with http.get(url) as r:
        await r.content.readexactly(1000)
        server.clear()
        with pytest.raises((aiohttp.ClientPayloadError, asyncio.IncompleteReadError)):
            await r.read()


# --- binding ----------------------------------------------------------------------------------


async def test_bind_failure_after_pick_port_tries_the_next_port() -> None:
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))  # bound without SO_REUSEADDR, so the server cannot take it
    taken = holder.getsockname()[1]
    srv = MediaServer(
        "127.0.0.1",
        PortRange(taken, taken + 5),
        allow_loopback=True,
        is_free=lambda *_: True,  # the race: the check says free, the bind says no
    )
    try:
        assert await srv.start() == taken + 1
    finally:
        await srv.stop()
        holder.close()


async def test_start_fails_cleanly_when_the_range_is_taken() -> None:
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    taken = holder.getsockname()[1]
    try:
        for is_free in (lambda *_: True, lambda *_: False):
            srv = MediaServer("127.0.0.1", PortRange(taken, taken), is_free=is_free)
            with pytest.raises(NoFreePortError):
                await srv.start()
            assert srv.port is None
            await srv.stop()
    finally:
        holder.close()


async def test_start_twice_is_an_error() -> None:
    srv = MediaServer("127.0.0.1", RANGE)
    await srv.start()
    try:
        with pytest.raises(RuntimeError):
            await srv.start()
    finally:
        await srv.stop()


def test_url_host_brackets_ipv6() -> None:
    assert url_host("192.168.7.5") == "192.168.7.5"
    assert url_host("fd00::5") == "[fd00::5]"
    assert url_host("::1") == "[::1]"


async def test_media_url_for_an_ipv6_host(http: aiohttp.ClientSession, media_file: Path) -> None:
    srv = MediaServer("::1", RANGE, allow_loopback=True)
    try:
        await srv.start()
    except OSError:
        pytest.skip("no IPv6 loopback")
    try:
        url = srv.add(media_file, "video/mp4")
        assert url.startswith(f"http://[::1]:{srv.port}/media/")
        async with http.get(url) as r:
            assert r.status == 200
            assert await r.read() == DATA
    finally:
        await srv.stop()


async def test_debug_request_log_names_the_file_never_the_address_or_token(
    http: aiohttp.ClientSession,
    server: MediaServer,
    url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sub = server.add_subtitle(url, 100, Path("/nonexistent/x.vtt"))
    with caplog.at_level("DEBUG", logger="chromecastplaylist.core.server"):
        async with http.get(url, headers={"Range": "bytes=0-99"}) as response:
            await response.read()
        async with http.get(sub) as response:
            await response.read()
        async with http.get(url + "x") as response:
            await response.read()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("request ")]
    assert lines == [
        "request GET media film.mp4 range=bytes=0-99 -> 206",
        "request GET sub 100 range=- -> 404",
        "request GET unknown range=- -> 404",
    ]
    token = url.rsplit("/", 1)[-1]
    assert not any("127.0.0.1" in line or token in line for line in lines)


# ----------------------------------------------------------------------
# Media server (M1.5), tester additions: real ``curl`` and raw sockets on the real listener.

needs_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="curl not installed")

CURL_SIZE = 100_000
CURL_DATA = bytes((i * 7) % 251 for i in range(CURL_SIZE))
CURL_RANGE = PortRange(20300, 20399)


async def curl(*args: str, limit: float = 20) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "curl", "-s", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), limit)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    assert proc.returncode is not None
    return proc.returncode, out, err


def parse_headers(raw: bytes) -> tuple[int, dict[str, str]]:
    lines = raw.decode("latin-1").replace("\r", "").strip().split("\n")
    status = int(lines[0].split()[1])
    return status, {
        k.lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)
    }


@pytest.fixture
def curl_media_file(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(CURL_DATA)
    return path


@pytest.fixture
async def curl_server() -> AsyncIterator[MediaServer]:
    srv = MediaServer("127.0.0.1", CURL_RANGE, allow_loopback=True)
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture
def curl_url(curl_server: MediaServer, curl_media_file: Path) -> str:
    return curl_server.add(curl_media_file, "video/mp4")


async def fetch(curl_url: str, *extra: str) -> tuple[int, dict[str, str], bytes]:
    """(status, headers, body) from one real curl run."""
    rc, out, _err = await curl("-i", *extra, curl_url)
    assert rc == 0
    head, _, body = out.partition(b"\r\n\r\n")
    status, headers = parse_headers(head)
    return status, headers, body


@needs_curl
@pytest.mark.parametrize(
    ("rng", "status", "content_range", "expected"),
    [
        ("0-0", 206, f"bytes 0-0/{CURL_SIZE}", CURL_DATA[:1]),  # first byte
        ("0-99", 206, f"bytes 0-99/{CURL_SIZE}", CURL_DATA[:100]),
        ("500-", 206, f"bytes 500-{CURL_SIZE - 1}/{CURL_SIZE}", CURL_DATA[500:]),  # open-ended
        (
            "-50",
            206,
            f"bytes {CURL_SIZE - 50}-{CURL_SIZE - 1}/{CURL_SIZE}",
            CURL_DATA[-50:],
        ),  # suffix
        (
            "-999999",
            206,
            f"bytes 0-{CURL_SIZE - 1}/{CURL_SIZE}",
            CURL_DATA,
        ),  # suffix longer than the file
        (
            f"{CURL_SIZE - 1}-",
            206,
            f"bytes {CURL_SIZE - 1}-{CURL_SIZE - 1}/{CURL_SIZE}",
            CURL_DATA[-1:],
        ),  # last byte
        (
            "99900-9999999",
            206,
            f"bytes 99900-{CURL_SIZE - 1}/{CURL_SIZE}",
            CURL_DATA[99900:],
        ),  # end past EOF
        (f"{CURL_SIZE}-", 416, f"bytes */{CURL_SIZE}", b""),  # beyond EOF
        (f"{CURL_SIZE + 5}-{CURL_SIZE + 9}", 416, f"bytes */{CURL_SIZE}", b""),
        ("0-9,20-29", 416, f"bytes */{CURL_SIZE}", b""),  # multi-range rejected
        ("99999999999999999999-", 416, f"bytes */{CURL_SIZE}", b""),
        ("9-3", 416, f"bytes */{CURL_SIZE}", b""),
    ],
)
async def test_real_curl_ranges(
    curl_url: str, rng: str, status: int, content_range: str, expected: bytes
) -> None:
    got_status, headers, body = await fetch(curl_url, "-r", rng)
    assert got_status == status
    assert headers["content-range"] == content_range
    assert headers["accept-ranges"] == "bytes"
    assert headers["content-type"] == "video/mp4"
    assert headers["access-control-allow-origin"] == "*"
    assert int(headers["content-length"]) == len(expected)
    assert body == expected


@needs_curl
async def test_real_curl_full_get_and_head_parity(curl_url: str) -> None:
    status, headers, body = await fetch(curl_url)
    assert (status, body) == (200, CURL_DATA)
    assert "content-range" not in headers
    rc, out, _ = await curl("-I", curl_url)
    assert rc == 0
    h_status, h_headers = parse_headers(out)
    assert h_status == 200
    assert out.endswith(b"\r\n\r\n")  # HEAD: headers only, no body
    for key in ("content-length", "content-type", "accept-ranges", "access-control-allow-origin"):
        assert h_headers[key] == headers[key]
    _rc, out, _ = await curl("-I", "-r", "10-19", curl_url)
    h_status, h_headers = parse_headers(out)
    assert (h_status, h_headers["content-range"], h_headers["content-length"]) == (
        206,
        f"bytes 10-19/{CURL_SIZE}",
        "10",
    )


@needs_curl
async def test_real_curl_tokens_and_paths(curl_server: MediaServer, curl_url: str) -> None:
    base = curl_url.rsplit("/media/", 1)[0]
    token = curl_url.rsplit("/", 1)[-1]
    for bad in (
        f"{base}/media/nope",
        f"{base}/media/{token}x",
        f"{base}/media/{token[:-1]}",
        f"{base}/media/{token}/",
        f"{base}/media/",
        f"{base}/",
        f"{base}/media/..%2f..%2fetc%2fpasswd",
        f"{base}/media/%2e%2e/%2e%2e/etc/passwd",
        f"{base}/media/{'a' * 70000}",
        f"{base}/media/caf%C3%A9",
        f"{base}/media/%00",
    ):
        rc, out, _ = await curl("--path-as-is", "-o", "/dev/null", "-w", "%{http_code}", bad)
        assert rc == 0, bad
        assert out in (b"404", b"400", b"414", b"431"), (bad[:60], out)
    assert (await fetch(curl_url, "-r", "0-0"))[0] == 206  # token still fine
    curl_server.clear()
    assert (await fetch(curl_url))[0] == 404


@needs_curl
async def test_real_curl_wrong_client_ip_is_refused(curl_media_file: Path) -> None:
    srv = MediaServer("127.0.0.1", CURL_RANGE, allowed_ips=["127.0.0.2"])  # loopback flag off
    await srv.start()
    try:
        good = srv.add(curl_media_file, "video/mp4")
        for target in (good, good.rsplit("/", 1)[0] + "/nope"):
            status, headers, body = await fetch(target)  # we connect from 127.0.0.1
            assert (status, body) == (403, b"")  # same answer for a real and an unknown token
            assert headers["access-control-allow-origin"] == "*"
        _rc, out, _ = await curl(
            "--interface", "127.0.0.2", "-o", "/dev/null", "-w", "%{http_code}", good
        )
        assert out == b"200"  # the allowed address does get through
        srv.set_allowed_ips([])
        _rc, out, _ = await curl(
            "--interface", "127.0.0.2", "-o", "/dev/null", "-w", "%{http_code}", good
        )
        assert out == b"403"
    finally:
        await srv.stop()


@needs_curl
async def test_real_curl_50_concurrent_readers(curl_url: str) -> None:
    async def one(i: int) -> tuple[int, bytes]:
        first = (i * 1999) % CURL_SIZE
        _, headers, body = await fetch(curl_url, "-r", f"{first}-")
        assert headers["content-range"].startswith(f"bytes {first}-")
        return first, body

    for first, body in await asyncio.gather(*(one(i) for i in range(50))):
        assert hashlib.sha256(body).digest() == hashlib.sha256(CURL_DATA[first:]).digest()


@needs_curl
async def test_real_curl_disconnect_mid_body_leaves_server_healthy(
    curl_server: MediaServer, tmp_path: Path
) -> None:
    big = tmp_path / "big.mp4"
    big.write_bytes(os.urandom(1024) * 32 * 1024)  # 32 MiB
    curl_url = curl_server.add(big, "video/mp4")
    for _ in range(8):  # curl is killed while the body is still flowing
        proc = await asyncio.create_subprocess_exec(
            "curl", "-s", "--limit-rate", "200k", "-o", "/dev/null", curl_url
        )
        await asyncio.sleep(0.3)
        proc.kill()
        await proc.wait()
    # curl stopped itself: --max-time ends the transfer on the client side
    rc, _out, _ = await curl("--limit-rate", "100k", "--max-time", "1", "-o", "/dev/null", curl_url)
    assert rc == 28
    status, _headers, body = await fetch(curl_url, "-r", "0-9")
    assert (status, len(body)) == (206, 10)
    # sockets of the dead clients are all gone on the server side
    await asyncio.sleep(0.3)
    assert curl_server._runner is not None
    assert not any(
        t
        for t in asyncio.all_tasks()
        if "MediaServer._serve" in repr(t.get_coro()) and not t.done()
    )


# --- raw sockets: header shapes curl will not produce ------------------------------------------


async def raw(
    srv: MediaServer, curl_url: str, request_lines: list[str], method: str = "GET"
) -> bytes:
    token = curl_url.rsplit("/", 1)[-1]
    reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
    head = [f"{method} /media/{token} HTTP/1.1", "Host: x", "Connection: close", *request_lines]
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode())
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return data


@needs_curl
@pytest.mark.parametrize(
    ("range_value", "status"),
    [
        ("bytes=0-0,", 416),
        ("bytes=0--1", 416),
        ("bytes= 0-5", 416),
        ("bytes=00-05", 206),
        ("bytes=-", 416),
        ("bytes=", 416),
        ("bytes=0-5-", 416),
        ("BYTES=0-5", 206),
        ("items=0-5", 200),
        ("bytes=99999999999999999999999999-", 416),
        ("bytes=-99999999999999999999999999", 206),
    ],
)
async def test_raw_range_edges_never_crash(
    curl_server: MediaServer, curl_url: str, range_value: str, status: int
) -> None:
    data = await raw(curl_server, curl_url, [f"Range: {range_value}"])
    assert data.startswith(f"HTTP/1.1 {status} ".encode()), data[:80]
    assert (await fetch(curl_url))[0] == 200  # still alive


@needs_curl
async def test_raw_head_with_if_range_and_duplicate_range(
    curl_server: MediaServer, curl_url: str
) -> None:
    data = await raw(curl_server, curl_url, ["Range: bytes=0-4", 'If-Range: "abc"'], method="HEAD")
    assert data.startswith(b"HTTP/1.1 200 ")
    assert data.endswith(b"\r\n\r\n")
    data = await raw(curl_server, curl_url, ["Range: bytes=0-1", "Range: bytes=5-6"])
    assert data.split(b"\r\n")[0] in (
        b"HTTP/1.1 206 Partial Content",
        b"HTTP/1.1 416 Requested Range Not Satisfiable",
    )


@needs_curl
async def test_416_body_is_empty_and_content_length_matches(
    curl_server: MediaServer, curl_url: str
) -> None:
    data = await raw(curl_server, curl_url, ["Range: bytes=999999-"])
    head, _, body = data.partition(b"\r\n\r\n")
    assert b"Content-Length: 0" in head
    assert body == b""


# --- lifetime ----------------------------------------------------------------------------------


@needs_curl
async def test_stop_with_active_streams_closes_everything(tmp_path: Path) -> None:
    srv = MediaServer("127.0.0.1", CURL_RANGE, allow_loopback=True)
    await srv.start()
    big = tmp_path / "big.mp4"
    big.write_bytes(os.urandom(1024) * 16 * 1024)
    curl_url = srv.add(big, "video/mp4")
    token = curl_url.rsplit("/", 1)[-1]
    streams = []
    for _ in range(5):
        reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
        writer.write(f"GET /media/{token} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await writer.drain()
        await reader.readexactly(2000)
        streams.append((reader, writer))
    port = srv.port
    await asyncio.wait_for(srv.stop(), 8)
    assert srv.port is None
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    for _reader, writer in streams:
        writer.close()
    await srv.start()  # restartable
    try:
        assert (await fetch(srv.add(big, "video/mp4"), "-r", "0-3"))[0] == 206
    finally:
        await srv.stop()


@needs_curl
async def test_file_truncated_mid_stream_cuts_the_connection(
    curl_server: MediaServer, tmp_path: Path
) -> None:
    big = tmp_path / "grow.mp4"
    big.write_bytes(os.urandom(1024) * 8 * 1024)  # 8 MiB
    curl_url = curl_server.add(big, "video/mp4")
    token = curl_url.rsplit("/", 1)[-1]
    reader, writer = await asyncio.open_connection("127.0.0.1", curl_server.port)
    writer.write(f"GET /media/{token} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    await reader.readexactly(3000)
    big.write_bytes(b"x" * 10)  # truncated in place
    data = await asyncio.wait_for(reader.read(), 10)  # must end, not hang
    assert len(data) < 8 * 1024 * 1024
    writer.close()


@needs_curl
async def test_allow_list_change_does_not_cut_a_running_stream(
    curl_server: MediaServer, tmp_path: Path
) -> None:
    big = tmp_path / "big.mp4"
    big.write_bytes(os.urandom(1024) * 4 * 1024)
    curl_url = curl_server.add(big, "video/mp4")
    token = curl_url.rsplit("/", 1)[-1]
    reader, writer = await asyncio.open_connection("127.0.0.1", curl_server.port)
    writer.write(f"GET /media/{token} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
    await writer.drain()
    await reader.readexactly(1000)
    curl_server.set_allowed_ips([])
    curl_server._allow_loopback = False
    data = await asyncio.wait_for(reader.read(), 10)
    assert (
        len(data) >= 4 * 1024 * 1024 - 2000
    )  # rest of the body (1000 bytes already read) arrives (new requests are refused)
    writer.close()
    assert (await fetch(curl_url))[0] == 403


@needs_curl
async def test_sparse_file_beyond_2_gib(curl_server: MediaServer, tmp_path: Path) -> None:
    big = tmp_path / "sparse.mp4"
    with big.open("wb") as fh:
        fh.truncate(3 * 1024**3)  # sparse 3 GiB
        fh.seek(2**31 + 10)
        fh.write(b"ABCDEF")
    size = 3 * 1024**3
    curl_url = curl_server.add(big, "video/mp4")
    status, headers, body = await fetch(curl_url, "-r", f"{2**31 + 10}-{2**31 + 15}")
    assert (status, body) == (206, b"ABCDEF")
    assert headers["content-range"] == f"bytes {2**31 + 10}-{2**31 + 15}/{size}"
    status, headers, body = await fetch(curl_url, "-r", "-4")
    assert (status, headers["content-range"], body) == (
        206,
        f"bytes {size - 4}-{size - 1}/{size}",
        b"\0\0\0\0",
    )
    assert (await fetch(curl_url, "-r", f"{size}-"))[0] == 416
    _rc, out, _ = await curl("-I", curl_url)
    assert parse_headers(out)[1]["content-length"] == str(size)


@needs_curl
async def test_revoke_with_odd_urls_only_matches_the_token(
    curl_server: MediaServer, curl_url: str
) -> None:
    curl_server.revoke(curl_url + "?x=1")  # not the exact token: ignored (documented behaviour)
    assert (await fetch(curl_url))[0] == 200
    curl_server.revoke(curl_url)
    assert (await fetch(curl_url))[0] == 404


@needs_curl
async def test_non_ascii_digits_in_range_are_rejected(
    curl_server: MediaServer, curl_url: str
) -> None:
    data = await raw(curl_server, curl_url, ["Range: bytes=\u0663-\u0665"])
    assert data.startswith(b"HTTP/1.1 416 ")


# --- regressions for the M1.5 fix round -----------------------------------------------------------


async def _stalled_client(
    srv: MediaServer, curl_url: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open a stream, read a little, then stop reading (a paused cast)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
    writer.write(f"GET /media/{curl_url.rsplit('/', 1)[-1]} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    await reader.readexactly(2000)
    await asyncio.sleep(0.5)  # let the socket buffers fill so the handler waits in a write
    return reader, writer


async def _ends_within(reader: asyncio.StreamReader, seconds: float) -> bool:
    """True when the connection ends (EOF or reset) once the client drains what is buffered."""

    async def drain() -> None:
        try:
            while await reader.read(1 << 20):
                pass
        except ConnectionError:
            pass

    try:
        await asyncio.wait_for(drain(), seconds)
    except TimeoutError:
        return False
    return True


@pytest.fixture
def big_file(tmp_path: Path) -> Path:
    path = tmp_path / "big.mp4"
    path.write_bytes(os.urandom(1024) * 32 * 1024)  # 32 MiB: more than the socket buffers hold
    return path


@needs_curl
async def test_stop_is_fast_when_a_client_stopped_reading(
    curl_server: MediaServer, big_file: Path
) -> None:
    """T-M15-1: stop() used to wait about 120 s for a paused client."""
    curl_url = curl_server.add(big_file, "video/mp4")
    _reader, writer = await _stalled_client(curl_server, curl_url)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(curl_server.stop(), 5)
    assert asyncio.get_running_loop().time() - started < 0.5
    writer.close()


@needs_curl
async def test_clear_releases_a_stalled_stream(curl_server: MediaServer, big_file: Path) -> None:
    """T-M15-1: clear() must cut a handler that sits in a write nobody reads."""
    curl_url = curl_server.add(big_file, "video/mp4")
    reader, writer = await _stalled_client(curl_server, curl_url)
    curl_server.clear()
    await asyncio.sleep(0.3)
    assert not curl_server._streaming  # the handler is gone although the client still reads nothing
    assert await _ends_within(reader, 5)
    writer.close()


@needs_curl
async def test_revoke_releases_only_that_stalled_stream(
    curl_server: MediaServer, big_file: Path
) -> None:
    curl_url = curl_server.add(big_file, "video/mp4")
    other = curl_server.add(big_file, "video/mp4")
    reader, writer = await _stalled_client(curl_server, curl_url)
    other_reader, other_writer = await _stalled_client(curl_server, other)
    curl_server.revoke(curl_url)
    assert await _ends_within(reader, 5)
    assert not await _ends_within(other_reader, 0.5)  # the other one is still being served
    writer.close()
    other_writer.close()


# ----------------------------------------------------------------------
# Media server (M1.5) fix round 1, tester: try to break stream cutting (revoke/clear/stop).
#
# Real sockets on loopback. Checks timing, races, leaks (tasks, fds, ``_streaming``) and curl.

CUT_RANGE = PortRange(20500, 20599)
BIG = 32 * 1024 * 1024  # more than loopback socket buffers hold


def fd_count() -> int:
    return sum(1 for _ in Path("/proc/self/fd").iterdir())


def serve_tasks() -> list[asyncio.Task[object]]:
    return [
        t
        for t in asyncio.all_tasks()
        if getattr(t.get_coro(), "__qualname__", "") == "MediaServer._serve" and not t.done()
    ]


@pytest.fixture
def big(tmp_path: Path) -> Path:
    path = tmp_path / "big.mp4"
    with path.open("wb") as fh:
        fh.truncate(BIG)  # sparse: zero bytes are fine for a stall test
    return path


@pytest.fixture
async def cut_server() -> AsyncIterator[MediaServer]:
    srv = MediaServer("127.0.0.1", CUT_RANGE, allow_loopback=True)
    await srv.start()
    yield srv
    await srv.stop()


def token_of(url: str) -> str:
    return url.rsplit("/", 1)[-1]


async def open_stream(
    srv: MediaServer, url: str, method: str = "GET", read: int = 2000
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
    writer.write(f"{method} /media/{token_of(url)} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    if read:
        await reader.readexactly(read)
    return reader, writer


async def wait_idle(srv: MediaServer, seconds: float = 3) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while srv._streaming or serve_tasks():
        assert asyncio.get_running_loop().time() < deadline, "streams/handlers leaked"
        await asyncio.sleep(0.02)


async def ends(reader: asyncio.StreamReader, seconds: float = 5) -> bool:
    async def drain() -> None:
        try:
            while await reader.read(1 << 20):
                pass
        except ConnectionError:
            pass

    try:
        await asyncio.wait_for(drain(), seconds)
    except TimeoutError:
        return False
    return True


async def test_independent_stop_timing_raw_socket(big: Path) -> None:
    """The T-M15-1 reproduction: read 2000 bytes, stop reading, stop()."""
    srv = MediaServer("127.0.0.1", CUT_RANGE, allow_loopback=True)
    await srv.start()
    _r, w = await open_stream(srv, srv.add(big, "video/mp4"))
    await asyncio.sleep(0.5)
    t0 = asyncio.get_running_loop().time()
    await asyncio.wait_for(srv.stop(), 5)
    assert asyncio.get_running_loop().time() - t0 < 1.0
    w.close()
    await srv.stop()  # double stop is a no-op


async def test_stalled_stop_with_clear_then_stop_and_restart(big: Path) -> None:
    srv = MediaServer("127.0.0.1", CUT_RANGE, allow_loopback=True)
    port = await srv.start()
    _r, w = await open_stream(srv, srv.add(big, "video/mp4"))
    await asyncio.sleep(0.3)
    srv.clear()
    await asyncio.wait_for(srv.stop(), 3)
    await srv.stop()
    assert await srv.start() == port  # port released, same one picked again
    await srv.stop()
    w.close()


async def test_many_stalled_clients_all_released_no_leaks(
    cut_server: MediaServer, big: Path
) -> None:
    baseline_fds = fd_count()
    urls = [cut_server.add(big, "video/mp4") for _ in range(3)]
    clients = [await open_stream(cut_server, urls[i % 3]) for i in range(30)]
    await asyncio.sleep(0.5)
    assert len(cut_server._streaming) == 30
    cut_server.revoke(urls[0])
    for i in range(0, 30, 3):
        assert await ends(clients[i][0])
    await asyncio.sleep(0.2)
    assert len(cut_server._streaming) == 20
    cut_server.revoke(urls[0])  # again: no-op
    t0 = asyncio.get_running_loop().time()
    await asyncio.wait_for(cut_server.stop(), 3)
    assert asyncio.get_running_loop().time() - t0 < 1.0
    for _r, w in clients:
        w.close()
    await wait_idle(cut_server)
    await asyncio.sleep(0.2)
    assert fd_count() <= baseline_fds + 2  # listener closed, files closed


async def test_new_token_after_clear_is_unaffected_by_old_cut(
    cut_server: MediaServer, big: Path
) -> None:
    old = cut_server.add(big, "video/mp4")
    r_old, w_old = await open_stream(cut_server, old)
    cut_server.clear()
    new = cut_server.add(big, "video/mp4")
    r_new, w_new = await open_stream(cut_server, new)
    assert await ends(r_old)
    await asyncio.sleep(0.3)
    assert len(cut_server._streaming) == 1
    assert not await ends(r_new, 0.5)
    w_old.close()
    w_new.close()


async def test_revoke_race_with_stream_start(cut_server: MediaServer, big: Path) -> None:
    """Revoke at random moments around request start: always cut or 404, never a leak."""
    baseline_fds = fd_count()
    rng = random.Random(7)  # noqa: S311
    for _ in range(60):
        url = cut_server.add(big, "video/mp4")
        reader, writer = await asyncio.open_connection("127.0.0.1", cut_server.port)
        writer.write(f"GET /media/{token_of(url)} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await writer.drain()
        await asyncio.sleep(rng.uniform(0, 0.006))
        cut_server.revoke(url)
        assert await ends(reader, 5)  # connection ends (404 reply or cut stream)
        writer.close()
    await wait_idle(cut_server)
    assert fd_count() <= baseline_fds + 2


async def test_revoke_between_open_and_prepare_still_cuts(
    cut_server: MediaServer, big: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hold the handler in the executor open step; revoke; stream must not run."""
    import chromecastplaylist.core.server as mod

    gate = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_open = mod._open

    def slow_open(path: Path):  # type: ignore[no-untyped-def]
        loop.call_soon_threadsafe(gate.set)
        import time

        time.sleep(0.2)
        return real_open(path)

    monkeypatch.setattr(mod, "_open", slow_open)
    url = cut_server.add(big, "video/mp4")
    reader, writer = await asyncio.open_connection("127.0.0.1", cut_server.port)
    writer.write(f"GET /media/{token_of(url)} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    await asyncio.wait_for(gate.wait(), 3)
    cut_server.revoke(url)
    data = b""
    try:
        while chunk := await asyncio.wait_for(reader.read(1 << 20), 5):
            data += chunk
    except ConnectionError:
        pass
    assert len(data) < BIG  # never the whole body
    writer.close()
    await wait_idle(cut_server)


async def test_client_closes_at_the_same_time_as_the_cut(
    cut_server: MediaServer, big: Path
) -> None:
    for _ in range(25):
        url = cut_server.add(big, "video/mp4")
        _r, w = await open_stream(cut_server, url)
        sock = w.get_extra_info("socket")
        # RST from the client, then revoke in the same loop turn
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        w.close()
        cut_server.revoke(url)
        cut_server.clear()
    await wait_idle(cut_server)
    # still serves
    url = cut_server.add(big, "video/mp4")
    _r, w = await open_stream(cut_server, url, read=100)
    w.close()
    await wait_idle(cut_server)


async def test_head_is_never_tracked_and_survives_cuts(cut_server: MediaServer, big: Path) -> None:
    url = cut_server.add(big, "video/mp4")
    r, w = await open_stream(cut_server, url, "HEAD", read=0)
    head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
    assert head.startswith(b"HTTP/1.1 200")
    assert not cut_server._streaming
    cut_server.revoke(url)
    cut_server.clear()
    # keep-alive connection must not have been aborted by the cut of nothing
    w.write(f"HEAD /media/{token_of(url)} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await w.drain()
    second = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
    assert second.startswith(b"HTTP/1.1 404")
    w.close()
    await wait_idle(cut_server)


async def test_streaming_table_empty_after_every_ending(
    cut_server: MediaServer, tmp_path: Path
) -> None:
    small = tmp_path / "small.mp4"
    small.write_bytes(b"x" * 300_000)
    url = cut_server.add(small, "video/mp4")
    # complete body
    r, w = await open_stream(cut_server, url, read=0)
    await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
    await asyncio.wait_for(r.readexactly(300_000), 3)
    w.close()
    # client drops mid-body
    big = tmp_path / "b.mp4"
    big.write_bytes(b"y" * 8_000_000)
    _r2, w2 = await open_stream(cut_server, cut_server.add(big, "video/mp4"))
    w2.close()
    # file truncated mid-stream
    trunc = tmp_path / "t.mp4"
    trunc.write_bytes(b"z" * 8_000_000)
    r3, w3 = await open_stream(cut_server, cut_server.add(trunc, "video/mp4"), read=1000)
    trunc.write_bytes(b"z" * 1000)
    await ends(r3, 5)
    w3.close()
    await wait_idle(cut_server)


async def test_stop_while_handler_is_in_executor_open(
    cut_server: MediaServer, big: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    import chromecastplaylist.core.server as mod

    real_open = mod._open
    monkeypatch.setattr(mod, "_open", lambda p: (time.sleep(0.3), real_open(p))[1])
    url = cut_server.add(big, "video/mp4")
    _r, w = await asyncio.open_connection("127.0.0.1", cut_server.port)
    w.write(f"GET /media/{token_of(url)} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await w.drain()
    await asyncio.sleep(0.1)
    t0 = asyncio.get_running_loop().time()
    await asyncio.wait_for(cut_server.stop(), 5)
    assert asyncio.get_running_loop().time() - t0 < 2.5
    w.close()
    await asyncio.sleep(0.5)
    assert not cut_server._streaming


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl not installed")
async def test_real_curl_revoked_mid_stream_fails_and_server_lives(
    cut_server: MediaServer, big: Path
) -> None:
    url = cut_server.add(big, "video/mp4")
    proc = await asyncio.create_subprocess_exec(
        "curl",
        "-s",
        "--limit-rate",
        "2m",
        "-o",
        "/dev/null",
        url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await asyncio.sleep(1.0)
    assert proc.returncode is None  # still downloading (32 MiB at 2 MB/s)
    cut_server.revoke(url)
    await asyncio.wait_for(proc.wait(), 10)
    assert proc.returncode not in (0, None)  # 18 = partial file, 56 = reset
    await wait_idle(cut_server)
    again = cut_server.add(big, "video/mp4")
    proc2 = await asyncio.create_subprocess_exec(
        "curl", "-s", "-r", "0-9", "-o", "/dev/null", "-w", "%{http_code}", again,
        stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await asyncio.wait_for(proc2.communicate(), 10)
    assert out == b"206"
