# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M7.3: web listener skeleton and lifecycle (web/server.py, CoreService wiring)."""

import asyncio
import logging
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    WebListenError,
    WebPortInUseError,
)
from chromecastplaylist.core.events import ErrorOccurred, Event, SettingsChanged
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web import server
from chromecastplaylist.web.server import SOCKETS, WebListener, create_app
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.web_server import (  # noqa: F401
    LOCAL,
    NOT_OURS,
    Harness,
    accepts,
    check_security_headers,
    core,
    free_port,
    open_fds,
    taken_port,
)


@pytest.fixture
async def client() -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app())) as c:
        yield c


# ---- M7.3.3: static assets and headers ---------------------------------------------------


async def test_index_is_served_with_the_security_headers(client: TestClient) -> None:
    response = await client.get("/")
    assert response.status == 200
    assert response.content_type == "text/html"
    assert "<title>ChromecastPlaylist</title>" in await response.text()
    check_security_headers(response.headers, "no-cache")


@pytest.mark.parametrize(("path", "kind"), [("css/tokens.css", "text/css"), ("index.html", "")])
async def test_static_assets_come_from_the_package(
    client: TestClient, path: str, kind: str
) -> None:
    response = await client.get(f"/static/{path}")
    assert response.status == 200
    assert await response.read() == (server.STATIC_DIR / path).read_bytes()
    if kind:
        assert response.content_type == kind
    check_security_headers(response.headers, "no-cache")


@pytest.mark.parametrize(
    "path",
    [
        "/static/../server.py",
        "/static/%2e%2e/server.py",
        "/static/css/..%2f..%2fserver.py",
        "/static/css/",  # no directory listing
        "/static/",
        "/static/missing.js",
        "/server.py",
        "/static//etc/passwd",
    ],
)
async def test_nothing_outside_the_static_folder_is_served(client: TestClient, path: str) -> None:
    response = await client.get(path, allow_redirects=False)
    assert response.status in (403, 404)
    body = await response.read()
    assert b"import" not in body and b"root:" not in body
    check_security_headers(response.headers, "no-cache")


async def test_api_paths_are_never_cached(client: TestClient) -> None:
    response = await client.get("/api/state")  # no session (M7.4): a 401, still no-store
    assert response.status == 401
    check_security_headers(response.headers, "no-store")


def test_static_folder_follows_no_symlinks() -> None:
    (static,) = [r for r in create_app().router.resources() if isinstance(r, web.StaticResource)]
    assert static._follow_symlinks is False
    assert static._show_index is False


# ---- M7.3.1, M7.3.2: listener lifecycle --------------------------------------------------


async def test_start_stop_and_restart() -> None:
    listener = WebListener()
    assert listener.port is None
    await listener.stop()  # stopped: a no-op
    await listener.start(LOCAL, 0)
    port = listener.port
    assert port is not None and accepts(port)
    with pytest.raises(RuntimeError):
        await listener.start(LOCAL, 0)
    await listener.stop()
    assert listener.port is None and not accepts(port)
    await listener.start(LOCAL, port)  # the same port again at once
    assert accepts(port)
    await listener.stop()
    await listener.stop()


async def test_a_taken_port_gives_a_stable_error_and_leaves_nothing() -> None:
    listener = WebListener()
    before = len(asyncio.all_tasks())
    with taken_port() as port:
        with pytest.raises(WebPortInUseError) as caught:
            await listener.start(LOCAL, port)
        assert caught.value.code == "web_port_in_use"
        assert str(port) not in str(caught.value) and LOCAL not in str(caught.value)
    assert listener.port is None and len(asyncio.all_tasks()) == before
    await listener.start(LOCAL, 0)  # still usable
    await listener.stop()


async def test_an_address_of_another_machine_gives_a_stable_error() -> None:
    listener = WebListener()
    with pytest.raises(WebListenError) as caught:
        await listener.start(NOT_OURS, free_port())
    assert caught.value.code == "web_listen_failed"
    assert NOT_OURS not in str(caught.value)
    assert listener.port is None


@pytest.mark.skipif(sys.platform != "linux", reason="counts /proc/self/fd")
async def test_toggling_leaks_no_sockets_or_tasks_and_the_media_server_keeps_serving(
    tmp_path: Path,
) -> None:
    """Plan M7.3 'Done when'."""
    movie = tmp_path / "movie.mp4"
    movie.write_bytes(b"x" * 1000)
    media = MediaServer(LOCAL, PortRange(20800, 20899), allow_loopback=True)
    await media.start()
    url = media.add(movie, "video/mp4")
    listener = WebListener()
    async with aiohttp.ClientSession() as session:

        async def fetch_media() -> bytes:
            async with session.get(url) as response:
                assert response.status == 200
                return await response.read()

        assert await fetch_media() == movie.read_bytes()
        # one round first: aiohttp and the resolver open what they keep for the process
        await listener.start(LOCAL, 0)
        await listener.stop()
        fds, tasks = open_fds(), len(asyncio.all_tasks())
        for _ in range(25):
            await listener.start(LOCAL, 0)
            port = listener.port
            assert port is not None
            async with session.get(f"http://{LOCAL}:{port}/") as response:
                assert response.status == 200
            assert await fetch_media() == movie.read_bytes()
            await listener.stop()
            assert not accepts(port)
        assert await fetch_media() == movie.read_bytes()
    await asyncio.sleep(0)  # let the closed client connections go
    assert len(asyncio.all_tasks()) <= tasks
    assert open_fds() <= fds
    await media.stop()


# ---- M7.3.4: graceful shutdown -----------------------------------------------------------


async def test_stop_closes_every_websocket(monkeypatch: pytest.MonkeyPatch) -> None:
    ended: list[str] = []

    async def ws_route(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        request.app[SOCKETS].add(ws)
        async for _msg in ws:
            pass
        ended.append("handler")
        return ws

    def app_with_socket() -> web.Application:
        app = create_app()
        app.router.add_get("/test-ws", ws_route)  # the real socket route comes in M7.6
        return app

    monkeypatch.setattr(server, "create_app", app_with_socket)
    listener = WebListener()
    await listener.start(LOCAL, 0)
    async with aiohttp.ClientSession() as session:
        url = f"http://{LOCAL}:{listener.port}/test-ws"
        sockets = [await session.ws_connect(url) for _ in range(3)]
        started = time.monotonic()
        stopping = asyncio.create_task(listener.stop())
        for ws in sockets:
            msg = await asyncio.wait_for(ws.receive(), 5)
            assert msg.type is aiohttp.WSMsgType.CLOSE
            assert msg.data == aiohttp.WSCloseCode.GOING_AWAY
            await ws.close()
        await asyncio.wait_for(stopping, 10)
        assert time.monotonic() - started < 4  # closed, not cut off by the shutdown timeout
    assert ended == ["handler"] * 3


async def test_stop_does_not_wait_for_a_client_that_never_answers_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled socket client (it never reads) must not hold the listener open for ever."""

    async def ws_route(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(timeout=1.0)
        await ws.prepare(request)
        request.app[SOCKETS].add(ws)
        async for _msg in ws:
            pass
        return ws

    def app_with_socket() -> web.Application:
        app = create_app()
        app.router.add_get("/test-ws", ws_route)
        return app

    monkeypatch.setattr(server, "create_app", app_with_socket)
    listener = WebListener()
    await listener.start(LOCAL, 0)
    async with aiohttp.ClientSession() as session:
        ws = await session.ws_connect(f"http://{LOCAL}:{listener.port}/test-ws")
        await asyncio.wait_for(listener.stop(), 10)  # the client never reads the close frame
        await ws.close()


# ---- M7.3.1, M7.3.2: driven by the settings through the core -----------------------------


def test_off_by_default_and_toggled_by_a_command(core: Callable[..., Harness]) -> None:
    port = free_port()
    h = core(web_port=port)
    assert Settings().web_interface_enabled is False
    assert not accepts(port)
    for _ in range(5):
        h.send(UpdateSettings(web_interface_enabled=True))
        assert accepts(port)
        h.send(UpdateSettings(web_interface_enabled=False))
        assert not accepts(port)
    assert h.errors() == [] and len(h.listeners) == 1


def test_a_new_port_moves_the_listener(core: Callable[..., Harness]) -> None:
    first, second = free_port(), free_port()
    h = core(web_port=first, web_interface_enabled=True)
    assert accepts(first)
    h.send(UpdateSettings(web_port=second))
    assert accepts(second) and not accepts(first)


def test_a_taken_port_refuses_the_change_and_keeps_the_old_listener(
    core: Callable[..., Harness],
) -> None:
    first = free_port()
    h = core(web_port=first, web_interface_enabled=True)
    with taken_port() as taken:
        h.send(UpdateSettings(web_port=taken))
        assert h.errors() == ["web_port_in_use"]
        assert h.settings.web_port == first
        assert not [e for e in h.events if isinstance(e, SettingsChanged)]
    assert accepts(first)


def test_turning_on_at_a_taken_port_stays_off(core: Callable[..., Harness]) -> None:
    with taken_port() as taken:
        h = core(web_port=taken)
        h.send(UpdateSettings(web_interface_enabled=True))
        assert h.errors() == ["web_port_in_use"]
        assert h.settings.web_interface_enabled is False
    h.send(UpdateSettings(web_bind=NOT_OURS, web_port=free_port(), web_interface_enabled=True))
    assert h.errors() == ["web_port_in_use", "web_listen_failed"]
    assert h.settings.web_interface_enabled is False


def test_a_save_failure_puts_the_listener_back(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    port = free_port()
    deps = CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=WebListener)
    service = CoreService(deps, settings_file=file)
    events: list[Event] = []
    service.start()
    try:
        service.subscribe(events.append)
        service.dispatch(UpdateSettings(web_bind=LOCAL, web_port=port))
        assert service.flush()
        file.unlink()
        file.mkdir()  # the file's place is taken by a folder: the save fails
        service.dispatch(UpdateSettings(web_interface_enabled=True))
        assert service.flush()
        assert [e.code for e in events if isinstance(e, ErrorOccurred)] == ["settings_unwritable"]
        assert not accepts(port)
    finally:
        service.shutdown()


def test_enabled_at_start_listens_and_shutdown_stops_it(core: Callable[..., Harness]) -> None:
    port = free_port()
    h = core(web_port=port, web_interface_enabled=True)
    assert accepts(port)
    h.service.shutdown()
    assert not accepts(port)


def test_a_taken_port_at_start_does_not_stop_the_core(
    core: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    with taken_port() as taken:
        h = core(web_port=taken, web_interface_enabled=True)
    assert "web start failed: web_port_in_use" in caplog.text
    assert h.settings.web_interface_enabled is True  # the setting is the user's; kept
    h.send(UpdateSettings(web_port=free_port()))  # a new port starts it
    assert accepts(h.settings.web_port) and h.errors() == []


def test_without_a_web_listener_the_setting_does_nothing() -> None:
    port = free_port()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    service.start()
    try:
        assert not accepts(port)
    finally:
        service.shutdown()


# ---- merged from test_web_server_tester.py ---------------------------------------------
# M7.3 tester additions: real-HTTP traversal, header kinds, symlink escape, rapid toggles,
# rollback of a move, WebSocket shutdown through the core, no bind address in logs.


def raw(port: int, request: bytes) -> bytes:
    with socket.create_connection((LOCAL, port), timeout=5) as s:
        s.sendall(request)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    return data


@pytest.mark.parametrize(
    "target",
    [
        "/static/%2e%2e/server.py",
        "/static/%2e%2e%2fserver.py",
        "/static/..%5cserver.py",
        "/static/css/%2e%2e/%2e%2e/server.py",
        "/static/%00",
        "/static/index.html%00.png",
        "/static//etc/passwd",
        "/static/%2fetc%2fpasswd",
        "/static/" + "a" * 9000,
        "/static/....//server.py",
    ],
)
async def test_raw_traversal_never_leaks(target: str) -> None:
    listener = WebListener()
    await listener.start(LOCAL, 0)
    try:
        req = f"GET {target} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode()
        out = await asyncio.to_thread(raw, listener.port or 0, req)
        head, _, body = out.partition(b"\r\n\r\n")
        status = int(head.split()[1]) if head else 0
        assert status in (400, 403, 404, 414, 431), head
        assert b"root:" not in body and b"import asyncio" not in body
        if status in (403, 404):
            assert b"nosniff" in head.lower() or b"x-content-type-options" in head.lower()
    finally:
        await listener.stop()


async def test_header_kinds_304_405_head_and_404() -> None:
    listener = WebListener()
    await listener.start(LOCAL, 0)
    base = f"http://{LOCAL}:{listener.port}"
    try:
        async with aiohttp.ClientSession() as s:
            r = await s.get(f"{base}/static/index.html")
            etag = r.headers["ETag"]
            check_security_headers(r.headers, "no-cache")
            r = await s.get(f"{base}/static/index.html", headers={"If-None-Match": etag})
            assert r.status == 304
            check_security_headers(r.headers, "no-cache")
            r = await s.post(f"{base}/")
            assert r.status == 405
            check_security_headers(r.headers, "no-cache")
            r = await s.head(f"{base}/")
            assert r.status == 200
            check_security_headers(r.headers, "no-cache")
            r = await s.get(f"{base}/nope", headers={"Origin": "http://evil.example"})
            assert r.status == 404
            check_security_headers(r.headers, "no-cache")
            r = await s.options(f"{base}/", headers={"Origin": "http://evil.example"})
            assert "Access-Control-Allow-Origin" not in r.headers
    finally:
        await listener.stop()


async def test_symlink_in_a_scratch_static_folder_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    static = tmp_path / "static"
    static.mkdir()
    (static / "ok.txt").write_text("fine")
    (static / "link.txt").symlink_to(secret)
    (static / "dirlink").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setattr(server, "STATIC_DIR", static)
    listener = WebListener()
    await listener.start(LOCAL, 0)
    try:
        async with aiohttp.ClientSession() as s:
            base = f"http://{LOCAL}:{listener.port}/static"
            assert (await s.get(f"{base}/ok.txt")).status == 200
            for p in ("link.txt", "dirlink/secret.txt"):
                r = await s.get(f"{base}/{p}")
                assert r.status in (403, 404)
                assert "TOPSECRET" not in await r.text()
    finally:
        await listener.stop()


async def test_bad_bind_values_raise_stable_errors() -> None:
    for host in ("256.1.1.1", "not-an-address"):
        listener = WebListener()
        with pytest.raises((ChromecastPlaylistError, OSError, ValueError)):
            await listener.start(host, free_port())
        assert listener.port is None
    listener = WebListener()
    with pytest.raises(ChromecastPlaylistError):
        await listener.start(NOT_OURS, free_port())
    with taken_port() as p, pytest.raises(ChromecastPlaylistError) as info:
        await listener.start(LOCAL, p)
    assert info.value.code == "web_port_in_use"
    assert "127.0.0.1" not in str(info.value)


async def test_double_start_refused_and_stop_twice_ok() -> None:
    listener = WebListener()
    await listener.start(LOCAL, 0)
    with pytest.raises(RuntimeError):
        await listener.start(LOCAL, 0)
    await listener.stop()
    await listener.stop()


async def test_many_toggles_do_not_leak_tasks_or_fds() -> None:
    listener = WebListener()
    await listener.start(LOCAL, 0)
    await listener.stop()
    tasks, fds = len(asyncio.all_tasks()), open_fds()
    for _ in range(25):
        await listener.start(LOCAL, 0)
        async with aiohttp.ClientSession() as s:
            await (await s.get(f"http://{LOCAL}:{listener.port}/")).read()
        await listener.stop()
    await asyncio.sleep(0.1)
    assert len(asyncio.all_tasks()) <= tasks
    assert open_fds() <= fds


def test_rapid_toggles_and_moves_match_settings(
    core: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    a, b = free_port(), free_port()
    h = core(web_port=a)
    for _ in range(10):
        h.service.dispatch(UpdateSettings(web_interface_enabled=True))
        h.service.dispatch(UpdateSettings(web_interface_enabled=False))
    h.service.dispatch(UpdateSettings(web_interface_enabled=True))
    assert h.service.flush()
    assert accepts(a)
    with taken_port() as t:
        h.send(UpdateSettings(web_port=t))
        assert h.settings.web_port == a and accepts(a)
        assert h.errors()[-1] == "web_port_in_use"
    h.send(UpdateSettings(web_port=b))
    assert accepts(b) and not accepts(a) and h.settings.web_port == b
    h.send(UpdateSettings(web_bind=NOT_OURS))
    assert h.errors()[-1] == "web_listen_failed"
    assert h.settings.web_bind == LOCAL and accepts(b)
    h.send(UpdateSettings(web_interface_enabled=False))
    assert not accepts(b)
    assert NOT_OURS not in caplog.text
    assert not [e for e in h.events if NOT_OURS in repr(e)]


def test_save_failure_during_a_move_keeps_the_old_port(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    a, b = free_port(), free_port()
    deps = CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=WebListener)
    service = CoreService(deps, settings_file=file)
    service.start()
    try:
        service.dispatch(UpdateSettings(web_bind=LOCAL, web_port=a, web_interface_enabled=True))
        assert service.flush() and accepts(a)
        file.unlink()
        file.mkdir()
        service.dispatch(UpdateSettings(web_port=b))
        assert service.flush()
        assert accepts(a) and not accepts(b)
        assert service.snapshot().settings.web_port == a
    finally:
        service.shutdown()


def test_shutdown_through_the_core_closes_a_stalled_websocket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    async def ws_route(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        request.app[SOCKETS].add(ws)
        async for _ in ws:
            pass
        return ws

    def app() -> web.Application:
        a = create_app()
        a.router.add_get("/ws", ws_route)
        return a

    monkeypatch.setattr(server, "create_app", app)
    port = free_port()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=WebListener),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    service.start()
    s = socket.create_connection((LOCAL, port), timeout=5)
    try:
        s.sendall(
            b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        assert b"101" in s.recv(1024)  # then never read again
        t = time.monotonic()
        service.shutdown()
        assert time.monotonic() - t < 15
        assert not accepts(port)
    finally:
        s.close()
