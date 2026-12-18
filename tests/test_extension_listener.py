"""Browser extension listener (``core/extension_listener.py``, FT2.3): loopback binding, Origin
and Host checks, pairing by approval, revoke, schema, size and rate limits, secrets in logs, the
stored pairing, and the ``CoreService`` hand-over to the desktop."""

import asyncio
import contextlib
import dataclasses
import json
import logging
import socket
import sqlite3
import threading
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from chromecastplaylist.core import extension_listener as ext
from chromecastplaylist.core.errors import (
    USER_TEXT,
    WebStreamListenError,
    WebStreamMessageInvalidError,
)
from chromecastplaylist.core.extension_listener import (
    CODE_ALPHABET,
    ExtensionListener,
    ExtensionState,
    Pairing,
    load_pairing,
    parse_message,
    save_pairing,
)
from chromecastplaylist.core.service import CoreService
from chromecastplaylist.core.store import Store
from helpers.service import Core, wait

ORIGIN = "chrome-extension://" + "a" * 32
OTHER = "chrome-extension://" + "b" * 32


class Saved:
    def __init__(self) -> None:
        self.pairings: list[Pairing | None] = []

    async def __call__(self, pairing: Pairing | None) -> None:
        self.pairings.append(pairing)


@pytest.fixture
async def listener() -> AsyncIterator[ExtensionListener]:
    lst = ExtensionListener(0)
    await lst.start(None, Saved())
    yield lst
    await lst.stop()


@pytest.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


def url(lst: ExtensionListener) -> str:
    return f"http://127.0.0.1:{lst.port}/ws"


async def connect(
    http: aiohttp.ClientSession, lst: ExtensionListener, origin: str = ORIGIN
) -> aiohttp.ClientWebSocketResponse:
    return await http.ws_connect(url(lst), headers={"Origin": origin})


async def send(ws: aiohttp.ClientWebSocketResponse, kind: str, /, **fields: object) -> None:
    await ws.send_str(json.dumps({"v": 1, "type": kind, **fields}))


async def recv(ws: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
    msg = await ws.receive(timeout=5)
    assert msg.type is aiohttp.WSMsgType.TEXT, msg
    data: dict[str, Any] = json.loads(msg.data)
    assert data["v"] == 1
    return data


async def closed(ws: aiohttp.ClientWebSocketResponse) -> int | None:
    """Read until the socket closes; its close code."""
    while True:
        msg = await ws.receive(timeout=5)
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
            return ws.close_code
        if msg.type is aiohttp.WSMsgType.CLOSING:
            continue


async def error_then_close(ws: aiohttp.ClientWebSocketResponse, code: str) -> None:
    frame = await recv(ws)
    assert frame == {"v": 1, "type": "error", "code": code, "message": USER_TEXT[code]}
    assert await closed(ws) == ext.CLOSE_ERROR


async def until(predicate: Any) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def pair(
    http: aiohttp.ClientSession, lst: ExtensionListener, origin: str = ORIGIN
) -> tuple[aiohttp.ClientWebSocketResponse, str]:
    """A paired socket and its token (the user clicked Allow)."""
    ws = await connect(http, lst, origin)
    await send(ws, "pair_request", browser="Brave")
    assert (await recv(ws))["type"] == "pair_code"
    await lst.answer(True)
    result = await recv(ws)
    assert result["type"] == "pair_result"
    return ws, result["token"]


# ---- binding and handshake checks -------------------------------------------------------


async def test_listens_on_loopback_only(listener: ExtensionListener) -> None:
    assert listener._runner is not None
    assert [a[0] for a in listener._runner.addresses] == ["127.0.0.1"]
    assert listener.state.listening


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "null",
        "http://127.0.0.1:8765",
        "https://evil.example",
        "chrome-extension://" + "a" * 31,
        "chrome-extension://" + "z" * 32,  # ids use the letters a-p only
        ORIGIN + "/",
        "moz-extension://" + "a" * 32,
    ],
)
async def test_a_foreign_origin_is_refused(
    listener: ExtensionListener, http: aiohttp.ClientSession, origin: str | None
) -> None:
    headers = {} if origin is None else {"Origin": origin}
    with pytest.raises(aiohttp.WSServerHandshakeError) as info:
        await http.ws_connect(url(listener), headers=headers)
    assert info.value.status == 403


@pytest.mark.parametrize("host", ["localhost", "evil.example", "127.0.0.1"])
async def test_another_host_header_is_refused(
    listener: ExtensionListener, http: aiohttp.ClientSession, host: str
) -> None:
    """DNS rebinding: a page's name pointing at 127.0.0.1 sends its own Host."""
    with pytest.raises(aiohttp.WSServerHandshakeError) as info:
        await http.ws_connect(url(listener), headers={"Origin": ORIGIN, "Host": host})
    assert info.value.status == 403


async def test_only_the_socket_route_exists(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    for path in ("/", "/api/ws", "/static/index.html"):
        async with http.get(f"http://127.0.0.1:{listener.port}{path}") as resp:
            assert resp.status == 404
    async with http.get(url(listener), headers={"Origin": ORIGIN}) as resp:
        assert resp.status == 400  # not a WebSocket upgrade


async def test_too_many_sockets_are_refused(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    sockets = [await connect(http, listener) for _ in range(ext.MAX_SOCKETS)]
    with pytest.raises(aiohttp.WSServerHandshakeError) as info:
        await connect(http, listener)
    assert info.value.status == 503
    for ws in sockets:
        await ws.close()


async def test_a_taken_port_is_a_listen_error() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        lst = ExtensionListener(taken.getsockname()[1])
        with pytest.raises(WebStreamListenError):
            await lst.start()
    assert lst.state.listening is False
    assert lst.port is None


async def test_a_silent_socket_is_closed(
    listener: ExtensionListener, http: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ext, "HELLO_TIMEOUT_S", 0.05)
    ws = await connect(http, listener)
    await error_then_close(ws, "webstream_message_invalid")


# ---- pairing ------------------------------------------------------------------------------


async def test_unpaired_hello_is_not_connected(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws = await connect(http, listener)
    await send(ws, "hello", token="", enabled=True)
    await error_then_close(ws, "webstream_not_connected")


async def test_pairing_allowed_gives_a_token_and_stores_only_its_hash(
    http: aiohttp.ClientSession,
) -> None:
    saved = Saved()
    seen: list[ExtensionState] = []
    lst = ExtensionListener(0)
    lst.watcher = seen.append
    await lst.start(None, saved)
    try:
        ws = await connect(http, lst)
        await send(ws, "pair_request", browser="Edge")
        frame = await recv(ws)
        assert frame["type"] == "pair_code"
        assert frame["expires_s"] == ext.PAIR_TTL_S
        code = frame["code"]
        assert len(code) == 6 and set(code) <= set(CODE_ALPHABET)
        request = lst.state.request
        assert request is not None and request.code == code and request.browser == "Edge"
        assert request.replaces is None
        assert code not in repr(lst.state)  # the dataclass repr hides it
        await lst.answer(True)
        result = await recv(ws)
        token = result["token"]
        assert result == {"v": 1, "type": "pair_result", "token": token}
        assert len(token) >= 40
        assert lst.state.browser == "Edge" and lst.state.online and lst.state.request is None
        (stored,) = saved.pairings
        assert stored is not None and stored.origin == ORIGIN and stored.browser == "Edge"
        assert stored.token_sha256 == ext.token_hash(token) != token
        assert token not in repr(stored)
        assert any(s.request is not None for s in seen) and seen[-1].online
        # the same socket stays the paired one
        await send(ws, "ping")
        assert (await recv(ws))["type"] == "pong"
        await ws.close()
        await until(lambda: not lst.state.online)
        assert lst.state.browser == "Edge"
    finally:
        await lst.stop()


async def test_hello_with_the_token_reconnects_and_replaces_the_old_socket(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    first, token = await pair(http, listener)
    second = await connect(http, listener)
    await send(second, "hello", token=token, enabled=False)
    assert await recv(second) == {"v": 1, "type": "welcome", "browser": "Brave"}
    assert await closed(first) == ext.CLOSE_REPLACED
    assert listener.state.online and listener.state.enabled is False
    await send(second, "state", enabled=True)
    await until(lambda: listener.state.enabled)
    await second.close()


@pytest.mark.parametrize("origin", [OTHER])
async def test_the_token_works_only_from_the_paired_origin(
    listener: ExtensionListener, http: aiohttp.ClientSession, origin: str
) -> None:
    ws, token = await pair(http, listener)
    other = await connect(http, listener, origin)
    await send(other, "hello", token=token, enabled=True)
    await error_then_close(other, "webstream_not_connected")
    wrong = await connect(http, listener)
    await send(wrong, "hello", token=token[:-1] + ("A" if token[-1] != "A" else "B"), enabled=True)
    await error_then_close(wrong, "webstream_not_connected")
    await ws.close()


async def test_dont_allow_refuses(listener: ExtensionListener, http: aiohttp.ClientSession) -> None:
    ws = await connect(http, listener)
    await send(ws, "pair_request", browser="Chrome")
    await recv(ws)
    await listener.answer(False)
    await error_then_close(ws, "webstream_pair_denied")
    assert listener.state.request is None and listener.state.browser is None


async def test_a_request_expires(
    listener: ExtensionListener, http: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ext, "PAIR_TTL_S", 0.05)
    ws = await connect(http, listener)
    await send(ws, "pair_request", browser="Chrome")
    await recv(ws)
    await error_then_close(ws, "webstream_pair_expired")
    assert listener.state.request is None
    await listener.answer(True)  # too late: nothing happens
    assert listener.state.browser is None


async def test_cancel_and_closing_end_the_request(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws = await connect(http, listener)
    await send(ws, "pair_request", browser="Chrome")
    await recv(ws)
    await send(ws, "pair_cancel")
    await error_then_close(ws, "webstream_pair_denied")
    assert listener.state.request is None
    ws = await connect(http, listener)
    await send(ws, "pair_request", browser="Chrome")
    await recv(ws)
    await ws.close()
    await until(lambda: listener.state.request is None)


async def test_one_request_at_a_time(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    first = await connect(http, listener)
    await send(first, "pair_request", browser="Chrome")
    await recv(first)
    second = await connect(http, listener, OTHER)
    await send(second, "pair_request", browser="Brave")
    await error_then_close(second, "webstream_pair_busy")
    assert listener.state.request is not None and listener.state.request.browser == "Chrome"
    await first.close()


async def test_three_refusals_block_new_requests(http: aiohttp.ClientSession) -> None:
    now = [100.0]
    lst = ExtensionListener(0, clock=lambda: now[0])
    await lst.start()
    try:
        for _ in range(ext.REFUSALS_TO_BLOCK):
            ws = await connect(http, lst)
            await send(ws, "pair_request", browser="Chrome")
            await recv(ws)
            await lst.answer(False)
            await error_then_close(ws, "webstream_pair_denied")
        ws = await connect(http, lst)
        await send(ws, "pair_request", browser="Chrome")
        await error_then_close(ws, "webstream_pair_blocked")
        now[0] += ext.BLOCK_S + 1
        ws = await connect(http, lst)
        await send(ws, "pair_request", browser="Chrome")
        assert (await recv(ws))["type"] == "pair_code"
        await ws.close()
    finally:
        await lst.stop()


async def test_refusals_spread_over_time_do_not_block(http: aiohttp.ClientSession) -> None:
    now = [100.0]
    lst = ExtensionListener(0, clock=lambda: now[0])
    await lst.start()
    try:
        for _ in range(ext.REFUSALS_TO_BLOCK + 1):
            ws = await connect(http, lst)
            await send(ws, "pair_request", browser="Chrome")
            assert (await recv(ws))["type"] == "pair_code"
            await lst.answer(False)
            await error_then_close(ws, "webstream_pair_denied")
            now[0] += ext.REFUSAL_WINDOW_S / 2 + 1
    finally:
        await lst.stop()


async def test_a_new_pairing_replaces_and_revokes_the_old(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    old, old_token = await pair(http, listener)
    ws = await connect(http, listener, OTHER)
    await send(ws, "pair_request", browser="Chrome")
    await recv(ws)
    assert listener.state.request is not None and listener.state.request.replaces == "Brave"
    await listener.answer(True)
    assert (await recv(ws))["type"] == "pair_result"
    await error_then_close(old, "webstream_not_connected")
    retry = await connect(http, listener)
    await send(retry, "hello", token=old_token, enabled=True)
    await error_then_close(retry, "webstream_not_connected")
    assert listener.state.browser == "Chrome" and listener.state.online
    await ws.close()


async def test_disconnect_revokes_the_token(http: aiohttp.ClientSession) -> None:
    saved = Saved()
    lst = ExtensionListener(0)
    await lst.start(None, saved)
    try:
        ws, token = await pair(http, lst)
        await lst.disconnect()
        await error_then_close(ws, "webstream_not_connected")
        assert saved.pairings[-1] is None
        assert lst.state.browser is None and not lst.state.online
        again = await connect(http, lst)
        await send(again, "hello", token=token, enabled=True)
        await error_then_close(again, "webstream_not_connected")
    finally:
        await lst.stop()


async def test_unpair_from_the_extension_revokes(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws, _token = await pair(http, listener)
    await send(ws, "unpair")
    await error_then_close(ws, "webstream_not_connected")
    assert listener.state.browser is None


async def test_a_stored_pairing_is_used_after_a_restart(http: aiohttp.ClientSession) -> None:
    saved = Saved()
    lst = ExtensionListener(0)
    await lst.start(None, saved)
    ws, token = await pair(http, lst)
    await ws.close()
    await lst.stop()
    assert lst.state.listening is False
    await lst.start(saved.pairings[-1], saved)
    try:
        assert lst.state.browser == "Brave" and not lst.state.online
        ws = await connect(http, lst)
        await send(ws, "hello", token=token, enabled=True)
        assert (await recv(ws))["type"] == "welcome"
        await ws.close()
    finally:
        await lst.stop()


async def test_stop_closes_the_paired_socket(http: aiohttp.ClientSession) -> None:
    lst = ExtensionListener(0)
    await lst.start()
    ws, _token = await pair(http, lst)
    code, _ = await asyncio.gather(closed(ws), lst.stop())  # a browser reads while the app stops
    assert code == aiohttp.WSCloseCode.GOING_AWAY
    assert not lst.state.online and not lst.state.listening


# ---- schema, size and rate ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("not json", "webstream_message_invalid"),
        ("[1, 2]", "webstream_message_invalid"),
        ('{"type": "ping"}', "webstream_message_invalid"),
        ('{"v": "1", "type": "ping"}', "webstream_message_invalid"),
        ('{"v": true, "type": "ping"}', "webstream_message_invalid"),
        ('{"v": 2, "type": "ping"}', "webstream_extension_outdated"),
        ('{"v": 1, "type": "nope"}', "webstream_message_invalid"),
        ('{"v": 1, "type": 5}', "webstream_message_invalid"),
        ('{"v": 1, "type": "hello", "token": "x"}', "webstream_message_invalid"),
        ('{"v": 1, "type": "hello", "token": "x", "enabled": 1}', "webstream_message_invalid"),
        ('{"v": 1, "type": "hello", "token": 5, "enabled": true}', "webstream_message_invalid"),
        ('{"v": 1, "type": "pair_request", "browser": "Firefox"}', "webstream_message_invalid"),
        ('{"v": 1, "type": "pair_request", "browser": "<b>Brave"}', "webstream_message_invalid"),
        ('{"v": 1, "type": "state", "enabled": null}', "webstream_message_invalid"),
    ],
)
def test_parse_refuses_off_schema_messages(text: str, code: str) -> None:
    with pytest.raises(Exception) as info:
        parse_message(text)
    assert getattr(info.value, "code", None) == code
    assert "Brave" not in str(info.value) and '"x"' not in str(info.value)  # never the value


def test_parse_ignores_unknown_keys_and_takes_the_exact_types() -> None:
    kind, msg = parse_message(
        json.dumps({"v": 1, "type": "hello", "token": "t" * 64, "enabled": False, "new": [1]})
    )
    assert kind == "hello" and msg["enabled"] is False
    with pytest.raises(Exception, match=r"hello\.token"):
        parse_message(json.dumps({"v": 1, "type": "hello", "token": "t" * 65, "enabled": True}))


@pytest.mark.parametrize(
    "first",
    [
        '{"v": 1, "type": "state", "enabled": true}',  # only after hello
        '{"v": 1, "type": "ping"}',
        '{"v": 1, "type": "unpair"}',
        '{"v": 1, "type": "pair_cancel"}',
        '{"v": 2, "type": "hello", "token": "", "enabled": true}',
        "{",
    ],
)
async def test_a_wrong_first_message_closes(
    listener: ExtensionListener, http: aiohttp.ClientSession, first: str
) -> None:
    ws = await connect(http, listener)
    await ws.send_str(first)
    frame = await recv(ws)
    assert frame["type"] == "error"
    assert frame["code"] in {"webstream_message_invalid", "webstream_extension_outdated"}
    assert await closed(ws) == ext.CLOSE_ERROR


async def test_a_paired_socket_cannot_pair_or_hello_again(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws, token = await pair(http, listener)
    await send(ws, "hello", token=token, enabled=True)
    await error_then_close(ws, "webstream_message_invalid")
    await until(lambda: not listener.state.online)


async def test_a_binary_frame_closes(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws = await connect(http, listener)
    await ws.send_bytes(b"\x00\x01")
    await error_then_close(ws, "webstream_message_invalid")


async def test_an_oversized_message_closes(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws, _token = await pair(http, listener)
    await ws.send_str(json.dumps({"v": 1, "type": "ping", "pad": "x" * ext.MAX_MESSAGE_BYTES}))
    assert await closed(ws) == aiohttp.WSCloseCode.MESSAGE_TOO_BIG
    await until(lambda: not listener.state.online)


async def test_a_flood_closes_the_socket(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws, _token = await pair(http, listener)
    for _ in range(int(ext.RATE_BURST) + 10):
        await send(ws, "ping")
    codes = []
    while True:
        msg = await ws.receive(timeout=5)
        if msg.type is not aiohttp.WSMsgType.TEXT:
            break
        codes.append(json.loads(msg.data).get("code"))
    assert codes[-1] == "webstream_message_invalid"
    assert ws.close_code == ext.CLOSE_ERROR


def test_the_rate_bucket_refills() -> None:
    conn = ext._Conn(None, ORIGIN, 0.0)  # type: ignore[arg-type]
    assert all(conn.take(0.0) for _ in range(int(ext.RATE_BURST)))
    assert not conn.take(0.0)
    assert conn.take(1 / ext.RATE_PER_S)


# ---- secrets ------------------------------------------------------------------------------


async def test_the_code_and_token_are_never_logged(
    http: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="chromecastplaylist")
    lst = ExtensionListener(0)
    lst.watcher = lambda state: logging.getLogger("chromecastplaylist.test").debug("%r", state)
    await lst.start()
    try:
        ws = await connect(http, lst)
        await send(ws, "pair_request", browser="Brave")
        code = (await recv(ws))["code"]
        await lst.answer(True)
        token = (await recv(ws))["token"]
        await ws.close()
        again = await connect(http, lst)
        await send(again, "hello", token=token, enabled=True)
        await recv(again)
        await lst.disconnect()
    finally:
        await lst.stop()
    text = caplog.text
    assert "paired (Brave)" in text
    assert code not in text and token not in text and ext.token_hash(token) not in text


# ---- stored pairing -----------------------------------------------------------------------


def _settings_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def test_pairing_round_trips_through_the_store_table() -> None:
    conn = _settings_db()
    assert load_pairing(conn) is None
    pairing = Pairing(ORIGIN, "Brave", ext.token_hash("t"), datetime(2026, 12, 14, tzinfo=UTC))
    save_pairing(conn, pairing)
    assert load_pairing(conn) == pairing
    save_pairing(conn, None)
    assert load_pairing(conn) is None


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        "[]",
        '{"origin": "x"}',
        json.dumps({"origin": "https://evil.example", "browser": "Brave",
                    "token_sha256": "0" * 64, "since": "2026-12-14T00:00:00+00:00"}),
        json.dumps({"origin": ORIGIN, "browser": "Lynx",
                    "token_sha256": "0" * 64, "since": "2026-12-14T00:00:00+00:00"}),
        json.dumps({"origin": ORIGIN, "browser": "Brave",
                    "token_sha256": "plain-token", "since": "2026-12-14T00:00:00+00:00"}),
        json.dumps({"origin": ORIGIN, "browser": "Brave",
                    "token_sha256": "0" * 64, "since": "2026-12-14T00:00:00"}),
        json.dumps({"origin": ORIGIN, "browser": "Brave", "token_sha256": "0" * 64, "since": 5}),
    ],
)  # fmt: skip
def test_a_bad_stored_pairing_is_dropped(value: str) -> None:
    conn = _settings_db()
    conn.execute("INSERT INTO settings VALUES (?, ?)", (ext.PAIRING_KEY, value))
    assert load_pairing(conn) is None


# ---- CoreService hand-over ----------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def test_core_runs_the_listener_and_hands_state_to_the_desktop(tmp_path: Path) -> None:
    """Started with the core, also with the web interface off; the pairing is stored in the
    database and read back at the next start; the Qt-only calls work from another thread."""
    port = _free_port()
    db = tmp_path / "library.db"
    seen: list[ExtensionState] = []
    got = threading.Event()

    def make() -> CoreService:
        core = Core(tmp_path)
        deps = dataclasses.replace(
            core.service._deps,
            store=lambda: Store(db),
            extension=lambda: ExtensionListener(port),
        )
        return CoreService(deps)

    async def pair_and_hello(token: str | None) -> str:
        async with aiohttp.ClientSession() as session:
            ws = await session.ws_connect(f"http://127.0.0.1:{port}/ws", headers={"Origin": ORIGIN})
            if token is not None:
                await send(ws, "hello", token=token, enabled=True)
                assert (await recv(ws))["type"] == "welcome"
                await ws.close()
                return token
            await send(ws, "pair_request", browser="Chrome")
            assert (await recv(ws))["type"] == "pair_code"
            await asyncio.to_thread(got.wait, 5)
            assert service.answer_extension_pairing(True)
            new: str = (await recv(ws))["token"]
            await ws.close()
            return new

    service = make()
    assert service.extension_state() == ExtensionState()  # made, not started
    service.start()
    try:
        assert not service.snapshot().settings.web_interface_enabled
        state = service.extension_state()
        assert state is not None and state.listening

        def watch(state: ExtensionState) -> None:
            seen.append(state)
            if state.request is not None:
                got.set()

        service.watch_extension(watch)
        token = asyncio.run(pair_and_hello(None))
        wait(lambda: getattr(service.extension_state(), "browser", None) == "Chrome")
        assert seen[-1].browser == "Chrome"
    finally:
        service.shutdown()
    assert not service.answer_extension_pairing(True)  # stopped: refused, no raise
    service = make()
    service.start()
    try:
        assert getattr(service.extension_state(), "browser", None) == "Chrome"
        asyncio.run(pair_and_hello(token))
        assert service.disconnect_extension()
        wait(lambda: getattr(service.extension_state(), "browser", None) is None)
    finally:
        service.shutdown()


def test_core_without_an_extension_listener_has_none(tmp_path: Path) -> None:
    core = Core(tmp_path)
    core.service.start()
    try:
        assert core.service.extension_state() is None
        core.service.watch_extension(lambda _s: None)
        assert not core.service.answer_extension_pairing(True)
        assert not core.service.disconnect_extension()
    finally:
        core.service.shutdown()


# ---- more break attempts at the trust boundary (FT2.3.2) ----------------------------------

DEEP = '{"v": 1, "type": "ping", "x": ' + "[" * 100_000 + "]" * 100_000 + "}"


def test_parse_refuses_json_nested_too_deep() -> None:
    """Under the size limit, but too deep for the json module (RecursionError): off-schema."""
    assert len(DEEP) < ext.MAX_MESSAGE_BYTES
    with pytest.raises(WebStreamMessageInvalidError):
        parse_message(DEEP)


async def test_json_nested_too_deep_gets_an_error_frame_and_no_traceback(
    listener: ExtensionListener, http: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)  # the root logger: aiohttp's request errors too
    ws = await connect(http, listener)
    await ws.send_str(DEEP)
    await error_then_close(ws, "webstream_message_invalid")
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_a_message_just_under_the_size_limit_is_read(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    """aiohttp refuses a frame of exactly ``max_msg_size`` bytes, so the bound is "below"."""
    ws, _token = await pair(http, listener)
    pad = ext.MAX_MESSAGE_BYTES - len(json.dumps({"v": 1, "type": "ping", "pad": ""}))
    await ws.send_str(json.dumps({"v": 1, "type": "ping", "pad": "x" * (pad - 1)}))
    assert (await recv(ws))["type"] == "pong"
    await ws.send_str(json.dumps({"v": 1, "type": "ping", "pad": "x" * (pad + 1)}))
    assert await closed(ws) == aiohttp.WSCloseCode.MESSAGE_TOO_BIG


async def test_concurrent_handshakes_never_exceed_the_socket_limit(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    async def one() -> aiohttp.ClientWebSocketResponse | int:
        try:
            return await connect(http, listener)
        except aiohttp.WSServerHandshakeError as exc:
            return exc.status

    results = await asyncio.gather(*(one() for _ in range(ext.MAX_SOCKETS * 3)))
    opened = [r for r in results if not isinstance(r, int)]
    assert len(opened) == ext.MAX_SOCKETS
    assert {r for r in results if isinstance(r, int)} == {503}
    for ws in opened:
        await ws.close()


def _non_loopback_address() -> str | None:
    """This computer's address on its default route (None: none); found without sending."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: connect() on UDP sends nothing
        except OSError:
            return None
        address: str = probe.getsockname()[0]
    return None if address.startswith("127.") else address


async def test_a_non_loopback_address_of_this_computer_cannot_connect(
    listener: ExtensionListener,
) -> None:
    address = _non_loopback_address()
    if address is None:
        pytest.skip("this computer has no non-loopback address")
    with pytest.raises(OSError):
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(address, listener.port), 2)
        writer.close()


def test_secrets_stay_out_of_the_debug_log_and_the_database_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The real core and store: the code and token appear in no log record (root logger at
    DEBUG) and in no byte of the SQLite files; only the token's SHA-256 is stored."""
    caplog.set_level(logging.DEBUG)
    port = _free_port()
    db = tmp_path / "library.db"
    asked = threading.Event()
    core = Core(tmp_path)
    service = CoreService(
        dataclasses.replace(
            core.service._deps, store=lambda: Store(db), extension=lambda: ExtensionListener(port)
        )
    )

    async def pair_then_hello() -> tuple[str, str]:
        async with aiohttp.ClientSession() as session:
            ws = await session.ws_connect(f"http://127.0.0.1:{port}/ws", headers={"Origin": ORIGIN})
            await send(ws, "pair_request", browser="Brave")
            code: str = (await recv(ws))["code"]
            await asyncio.to_thread(asked.wait, 5)
            assert service.answer_extension_pairing(True)
            token: str = (await recv(ws))["token"]
            await send(ws, "state", enabled=False)
            again = await session.ws_connect(
                f"http://127.0.0.1:{port}/ws", headers={"Origin": ORIGIN}
            )
            await send(again, "hello", token=token, enabled=True)
            assert (await recv(again))["type"] == "welcome"
            await closed(ws)  # replaced (its close code: the test below)
            wrong = await session.ws_connect(
                f"http://127.0.0.1:{port}/ws", headers={"Origin": ORIGIN}
            )
            await send(wrong, "hello", token=token[::-1], enabled=True)
            await error_then_close(wrong, "webstream_not_connected")
            await again.close()
            return code, token

    service.start()
    try:
        service.watch_extension(lambda state: asked.set() if state.request else None)
        code, token = asyncio.run(pair_then_hello())
        wait(lambda: getattr(service.extension_state(), "browser", None) == "Brave")
    finally:
        service.shutdown()
    stored = b"".join(p.read_bytes() for p in tmp_path.glob("library.db*"))
    assert ext.token_hash(token).encode() in stored
    assert code.encode() not in stored and token.encode() not in stored
    text = caplog.text + "".join(repr(r.args) for r in caplog.records)
    assert "paired (Brave)" in text
    assert code not in text and token not in text and ext.token_hash(token) not in text


def test_a_replaced_socket_closes_with_4001_when_the_listener_runs_on_its_own_loop() -> None:
    """Like the app: the listener on the core thread, the extension elsewhere. Every older socket
    of the paired extension ends with close code 4001 when a newer hello replaces it."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    lst = ExtensionListener(0)

    def on_loop(coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(5)

    async def replace(times: int) -> list[int | None]:
        codes: list[int | None] = []
        async with aiohttp.ClientSession() as session:
            ws = await connect(session, lst)
            await send(ws, "pair_request", browser="Brave")
            assert (await recv(ws))["type"] == "pair_code"
            asyncio.run_coroutine_threadsafe(lst.answer(True), loop)
            token = (await recv(ws))["token"]
            for _ in range(times):
                new = await connect(session, lst)
                await send(new, "hello", token=token, enabled=True)
                assert (await recv(new))["type"] == "welcome"
                codes.append(await closed(ws))
                ws = new
            await ws.close()
        return codes

    on_loop(lst.start())
    try:
        codes = asyncio.run(replace(30))
    finally:
        on_loop(lst.stop())
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
    assert codes == [ext.CLOSE_REPLACED] * 30


def test_a_revoke_or_denial_from_another_thread_closes_with_4000() -> None:
    """The listener on its own loop thread, as in the app: a revoke (disconnect) and a denied
    pairing, both started outside the socket's handler, end with the error frame and code 4000
    every time (the handler itself runs the close, so the close handshake completes)."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    lst = ExtensionListener(0)

    def on_loop(coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(5)

    async def cycle(session: aiohttp.ClientSession, allow: bool) -> None:
        ws = await connect(session, lst)
        await send(ws, "pair_request", browser="Brave")
        assert (await recv(ws))["type"] == "pair_code"
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(lst.answer(allow), loop))
        if allow:
            assert "token" in await recv(ws)
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(lst.disconnect(), loop))
            await error_then_close(ws, "webstream_not_connected")
        else:
            await error_then_close(ws, "webstream_pair_denied")

    async def cycles(times: int) -> None:
        async with aiohttp.ClientSession() as session:
            for _ in range(times):
                await cycle(session, allow=True)
            for _ in range(ext.REFUSALS_TO_BLOCK - 1):  # one more would block pairing
                await cycle(session, allow=False)

    on_loop(lst.start())
    try:
        asyncio.run(cycles(20))
    finally:
        on_loop(lst.stop())
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


# ---- closes started outside the socket's handler (fix round 1 of FT2.3) ---------------------


class _OwnLoop:
    """The listener on its own loop thread, as in the app (the core loop); the test's client
    runs on another loop."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    async def call(self, coro: Any) -> Any:
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop))

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


async def _frames_until_close(ws: aiohttp.ClientWebSocketResponse) -> tuple[list[str], int | None]:
    """Every text frame's type (or error code) until the socket closes, and the close code."""
    seen: list[str] = []
    while True:
        msg = await ws.receive(timeout=5)
        if msg.type is aiohttp.WSMsgType.TEXT:
            data = json.loads(msg.data)
            seen.append(data.get("code") or data["type"])
        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
            return seen, ws.close_code


def test_a_new_pairing_closes_the_old_socket_with_4000_when_the_listener_runs_on_its_own_loop() -> (
    None
):
    """``answer(True)`` runs outside the old socket's handler: the old socket still gets the
    error frame and 4000 (not 1006) every time."""
    own = _OwnLoop()
    lst = ExtensionListener(0)

    async def cycles(times: int) -> list[tuple[list[str], int | None]]:
        ends = []
        async with aiohttp.ClientSession() as session:
            ws = await connect(session, lst)
            await send(ws, "pair_request", browser="Brave")
            assert (await recv(ws))["type"] == "pair_code"
            await own.call(lst.answer(True))
            assert (await recv(ws))["type"] == "pair_result"
            for _ in range(times):
                new = await connect(session, lst)
                await send(new, "pair_request", browser="Chrome")
                assert (await recv(new))["type"] == "pair_code"
                await own.call(lst.answer(True))
                assert (await recv(new))["type"] == "pair_result"
                ends.append(await _frames_until_close(ws))
                ws = new
            await ws.close()
        return ends

    own.run(lst.start())
    try:
        ends = asyncio.run(cycles(20))
    finally:
        own.run(lst.stop())
        own.close()
    assert [frames for frames, _ in ends] == [["webstream_not_connected"]] * 20
    codes = [code for _, code in ends]
    assert codes == [ext.CLOSE_ERROR] * 20, (
        f"{codes.count(ext.CLOSE_ERROR)} of 20 were 4000: {codes}"
    )


def test_a_revoke_racing_a_replacement_closes_each_socket_once_and_cleanly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Disconnect from the desktop while a newer hello replaces the paired socket: whichever
    comes first, every socket ends with 4000 or 4001 (never 1006), nothing is logged at ERROR and
    the listener ends unpaired and offline."""
    caplog.set_level(logging.DEBUG)
    own = _OwnLoop()
    lst = ExtensionListener(0)

    async def cycle(session: aiohttp.ClientSession) -> list[int | None]:
        old = await connect(session, lst)
        await send(old, "pair_request", browser="Brave")
        assert (await recv(old))["type"] == "pair_code"
        await own.call(lst.answer(True))
        token = (await recv(old))["token"]
        new = await connect(session, lst)
        await send(new, "hello", token=token, enabled=True)
        revoke = own.call(lst.disconnect())
        ends = await asyncio.gather(_frames_until_close(old), _frames_until_close(new), revoke)
        return [ends[0][1], ends[1][1]]

    async def cycles(times: int) -> list[int | None]:
        codes: list[int | None] = []
        async with aiohttp.ClientSession() as session:
            for _ in range(times):
                codes += await cycle(session)
        return codes

    own.run(lst.start())
    try:
        codes = asyncio.run(cycles(15))
    finally:
        own.run(lst.stop())
        own.close()
    assert set(codes) <= {ext.CLOSE_ERROR, ext.CLOSE_REPLACED}, codes
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert lst.state.browser is None and not lst.state.online


@pytest.mark.parametrize("run", range(5))
def test_a_denial_racing_a_stop_closes_the_pairing_socket_once(run: int) -> None:
    """Don't allow and the app quitting at the same moment: the first close wins (the denial),
    the socket gets one error frame and 4000, and the stop completes."""
    own = _OwnLoop()
    lst = ExtensionListener(0)

    async def both() -> None:
        await asyncio.gather(lst.answer(False), lst.stop())

    async def race() -> tuple[list[str], int | None]:
        async with aiohttp.ClientSession() as session:
            ws = await connect(session, lst)
            await send(ws, "pair_request", browser="Edge")
            assert (await recv(ws))["type"] == "pair_code"
            end, _ = await asyncio.gather(_frames_until_close(ws), own.call(both()))
            return end

    own.run(lst.start())
    try:
        end = asyncio.run(race())
    finally:
        own.run(lst.stop())
        own.close()
    assert end == (["webstream_pair_denied"], ext.CLOSE_ERROR)
    assert not lst.state.listening and lst.state.request is None


async def test_stop_returns_soon_when_a_client_never_reads(http: aiohttp.ClientSession) -> None:
    """A frozen browser never answers the close frame: stop() still returns within about
    ``CLOSE_TIMEOUT_S + 1`` s, and the port can be listened on again at once."""
    lst = ExtensionListener(0)
    await lst.start()
    _ws, _token = await pair(http, lst)
    port = lst.port
    loop = asyncio.get_running_loop()
    started = loop.time()
    await lst.stop()
    took = loop.time() - started
    assert took < ext.CLOSE_TIMEOUT_S + 1.5, took
    assert not lst.state.listening and not lst.state.online
    again = ExtensionListener(port)  # type: ignore[arg-type]
    await again.start()
    try:
        assert again.port == port
    finally:
        await again.stop()


async def test_the_heartbeat_keeps_a_quiet_paired_socket_open(
    monkeypatch: pytest.MonkeyPatch, http: aiohttp.ClientSession
) -> None:
    """The listener pings every ``HEARTBEAT_S`` through the new read loop; a client that answers
    stays connected well past several heartbeats without sending a message."""
    monkeypatch.setattr(ext, "HEARTBEAT_S", 0.2)
    lst = ExtensionListener(0)
    await lst.start()
    try:
        ws, token = await pair(http, lst)
        await ws.close()
        quiet = await http.ws_connect(url(lst), headers={"Origin": ORIGIN}, autoping=False)
        await send(quiet, "hello", token=token, enabled=True)
        assert (await recv(quiet))["type"] == "welcome"
        pings = 0
        loop = asyncio.get_running_loop()
        end = loop.time() + 1.5
        while (left := end - loop.time()) > 0:
            try:
                msg = await quiet.receive(timeout=left)
            except TimeoutError:
                break
            assert msg.type is aiohttp.WSMsgType.PING, msg
            pings += 1
            await quiet.pong(msg.data)
        assert pings >= 3
        assert not quiet.closed and lst.state.online
        await send(quiet, "ping")
        assert (await recv(quiet))["type"] == "pong"
        await quiet.close()
    finally:
        await lst.stop()


def test_a_revoke_while_frames_arrive_is_not_lost() -> None:
    """The extension keeps sending while the desktop revokes from another thread: the pongs
    it is owed may come first, then the error frame and 4000; no hang, no lost close."""
    own = _OwnLoop()
    lst = ExtensionListener(0)

    async def cycle(session: aiohttp.ClientSession) -> tuple[list[str], int | None]:
        ws = await connect(session, lst)
        await send(ws, "pair_request", browser="Brave")
        assert (await recv(ws))["type"] == "pair_code"
        await own.call(lst.answer(True))
        assert (await recv(ws))["type"] == "pair_result"

        async def chatter() -> None:
            with contextlib.suppress(ConnectionError):
                for _ in range(15):
                    await send(ws, "ping")
                    await asyncio.sleep(0.002)

        async def revoke() -> None:
            await asyncio.sleep(0.01)
            await own.call(lst.disconnect())

        end, _, _ = await asyncio.gather(_frames_until_close(ws), chatter(), revoke())
        return end

    async def cycles(times: int) -> list[tuple[list[str], int | None]]:
        async with aiohttp.ClientSession() as session:
            return [await cycle(session) for _ in range(times)]

    own.run(lst.start())
    try:
        ends = asyncio.run(cycles(15))
    finally:
        own.run(lst.stop())
        own.close()
    for frames, code in ends:
        assert code == ext.CLOSE_ERROR, ends
        assert frames[-1] == "webstream_not_connected" and set(frames[:-1]) <= {"pong"}, ends


# ---- a new pairing closes the old socket from the desktop's task (fix round 2 of FT2.3) ------


def test_a_new_pairing_does_not_wait_for_the_save_and_stores_the_new_pairing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The old paired socket's close no longer waits in ``answer()``: it finishes (error frame,
    4000) while the store is still writing. Only then does the new socket get ``pair_result``,
    and the stored pairing is the new one (its origin, browser and token hash)."""
    caplog.set_level(logging.DEBUG)
    own = _OwnLoop()
    lst = ExtensionListener(0)
    saved: list[Pairing | None] = []
    hold = asyncio.Event()  # on the listener's loop; built there in ``started``

    async def held_save(pairing: Pairing | None) -> None:
        if len(saved) >= 1:  # the first pairing saves at once; the new one waits for the test
            await hold.wait()
        saved.append(pairing)

    async def go() -> tuple[tuple[list[str], int | None], str, str]:
        async with aiohttp.ClientSession() as session:
            old = await connect(session, lst)
            await send(old, "pair_request", browser="Brave")
            await recv(old)
            await own.call(lst.answer(True))
            old_token = (await recv(old))["token"]
            new = await connect(session, lst, OTHER)
            await send(new, "pair_request", browser="Chrome")
            await recv(new)
            answering = asyncio.ensure_future(own.call(lst.answer(True)))
            old_end = await _frames_until_close(old)  # while the save is held
            assert not answering.done() and len(saved) == 1
            own.loop.call_soon_threadsafe(hold.set)
            await answering
            result = await recv(new)
            assert result["type"] == "pair_result"
            retry = await connect(session, lst)
            await send(retry, "hello", token=old_token, enabled=True)
            assert await _frames_until_close(retry) == (
                ["webstream_not_connected"],
                ext.CLOSE_ERROR,
            )
            await new.close()
            return old_end, result["token"], old_token

    own.run(lst.start(None, held_save))
    try:
        old_end, token, old_token = asyncio.run(go())
    finally:
        own.run(lst.stop())
        own.close()
    assert old_end == (["webstream_not_connected"], ext.CLOSE_ERROR)
    stored = saved[-1]
    assert stored is not None and len(saved) == 2
    assert (stored.origin, stored.browser) == (OTHER, "Chrome")
    assert stored.token_sha256 == ext.token_hash(token) != ext.token_hash(old_token)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_a_new_pairing_while_the_old_socket_sends_loses_no_close() -> None:
    """The old paired extension keeps sending pings while a new pairing is allowed: it gets the
    pongs it is owed, then the error frame and 4000; the new socket gets its ``pair_result``."""
    own = _OwnLoop()
    lst = ExtensionListener(0)

    async def cycle(session: aiohttp.ClientSession) -> tuple[list[str], int | None]:
        old = await connect(session, lst)
        await send(old, "pair_request", browser="Brave")
        await recv(old)
        await own.call(lst.answer(True))
        assert (await recv(old))["type"] == "pair_result"
        new = await connect(session, lst, OTHER)
        await send(new, "pair_request", browser="Chrome")
        assert (await recv(new))["type"] == "pair_code"

        async def chatter() -> None:
            with contextlib.suppress(ConnectionError):
                for _ in range(15):
                    await send(old, "ping")
                    await asyncio.sleep(0.002)

        async def allow() -> None:
            await asyncio.sleep(0.01)
            await own.call(lst.answer(True))

        end, _, _ = await asyncio.gather(_frames_until_close(old), chatter(), allow())
        assert (await recv(new))["type"] == "pair_result"
        await new.close()
        return end

    async def cycles(times: int) -> list[tuple[list[str], int | None]]:
        async with aiohttp.ClientSession() as session:
            return [await cycle(session) for _ in range(times)]

    own.run(lst.start())
    try:
        ends = asyncio.run(cycles(15))
    finally:
        own.run(lst.stop())
        own.close()
    for frames, code in ends:
        assert code == ext.CLOSE_ERROR, ends
        assert frames[-1] == "webstream_not_connected" and set(frames[:-1]) <= {"pong"}, ends


def test_a_new_pairing_right_after_the_old_socket_left_does_not_hang() -> None:
    """The old paired socket closed by itself just before Allow: asking its finished handler to
    close only sets an event, so ``answer()`` returns and the new socket is paired and online."""
    own = _OwnLoop()
    lst = ExtensionListener(0)

    async def go() -> None:
        async with aiohttp.ClientSession() as session:
            for _ in range(10):
                old = await connect(session, lst)
                await send(old, "pair_request", browser="Brave")
                await recv(old)
                await own.call(lst.answer(True))
                await recv(old)
                new = await connect(session, lst, OTHER)
                await send(new, "pair_request", browser="Chrome")
                await recv(new)
                await old.close()
                await asyncio.wait_for(own.call(lst.answer(True)), 3)
                assert (await recv(new))["type"] == "pair_result"
                assert lst.state.browser == "Chrome" and lst.state.online
                await new.close()

    own.run(lst.start())
    try:
        asyncio.run(go())
    finally:
        own.run(lst.stop())
        own.close()


@pytest.mark.parametrize("other", ["disconnect", "stop"])
def test_a_new_pairing_racing_a_disconnect_or_stop_closes_the_old_socket_once(
    other: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Allow and Disconnect (or the app quitting) on the loop at the same moment, with a store
    that takes a while: the old paired socket gets one error frame and 4000 (the stop's 1001 does
    not replace it), the new socket never sees 1006, and nothing is logged at ERROR."""
    caplog.set_level(logging.DEBUG)
    own = _OwnLoop()
    lst = ExtensionListener(0)

    async def slow_save(_pairing: Pairing | None) -> None:
        await asyncio.sleep(0.05)

    async def both() -> None:
        await asyncio.gather(lst.answer(True), getattr(lst, other)())

    async def new_end(ws: aiohttp.ClientWebSocketResponse) -> int | None:
        """The close code, or None when it is still open after 1 s (a client read timeout
        would mark it 1006 itself, so stop reading before that)."""
        try:
            return (await asyncio.wait_for(_frames_until_close(ws), 1))[1]
        except TimeoutError:
            return None

    async def go() -> tuple[tuple[list[str], int | None], int | None]:
        async with aiohttp.ClientSession() as session:
            old = await connect(session, lst)
            await send(old, "pair_request", browser="Brave")
            await recv(old)
            await own.call(lst.answer(True))
            await recv(old)
            new = await connect(session, lst, OTHER)
            await send(new, "pair_request", browser="Chrome")
            await recv(new)
            old_end, new_code, _ = await asyncio.gather(
                _frames_until_close(old), new_end(new), own.call(both())
            )
            await new.close()
            return old_end, new_code

    own.run(lst.start(None, slow_save))
    try:
        old_end, new_code = asyncio.run(go())
    finally:
        own.run(lst.stop())
        own.close()
    assert old_end == (["webstream_not_connected"], ext.CLOSE_ERROR)
    assert new_code != aiohttp.WSCloseCode.ABNORMAL_CLOSURE
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


# ---- FT2.4 stream capture message validation, DRM refusal, posters and masking -------------


def _png_bytes(width: int, height: int) -> bytes:
    import struct
    import zlib

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    row = b"\x00" + b"\x10\x20\x30" * width
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(row * height))
        + chunk(b"IEND", b"")
    )


def _jpeg_bytes(width: int, height: int) -> bytes:
    import struct

    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + sof0 + b"\xff\xd9"


def _webp_vp8x_bytes(width: int, height: int) -> bytes:
    import struct

    payload = (
        b"WEBP"
        + b"VP8X"
        + struct.pack("<I", 10)
        + b"\x00\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def _stream_payload(**overrides: Any) -> dict[str, Any]:
    import base64

    poster_b64 = base64.b64encode(_png_bytes(200, 300)).decode("ascii")
    fav_b64 = base64.b64encode(_png_bytes(32, 32)).decode("ascii")
    base: dict[str, Any] = {
        "id": "s1",
        "tab_id": 7,
        "page_url": "https://streamsite.example/watch/starfall-academy/7?token=secret-page",
        "domain": "streamsite.example",
        "kind": "hls",
        "master_url": "https://cdn.example/m/master.m3u8?sig=secret-sig",
        "headers": {
            "referer": "https://player.example/embed/7",
            "Origin": "https://player.example",
            "User-Agent": "TestBrowser/1.0",
            "Cookie": "sid=super-secret-cookie",
        },
        "variants": [
            {
                "url": "https://cdn.example/m/v1080.m3u8?sig=secret-v",
                "bandwidth": 2500000,
                "width": 1920,
                "height": 1080,
                "codecs": "avc1.640028,mp4a.40.2",
                "frame_rate": 23.976,
                "audio_group": "audio",
            }
        ],
        "audio_renditions": [
            {
                "group_id": "audio",
                "name": "English",
                "language": "en",
                "url": None,
                "default": True,
                "autoselect": True,
                "channels": "2",
            }
        ],
        "subtitles": [
            {
                "url": "https://subs.example/en.vtt?sig=secret-sub",
                "label": "English",
                "language": "en",
                "format": "vtt",
                "default": True,
            }
        ],
        "server_label": "HD-1",
        "metadata": {
            "title": "Starfall Academy",
            "season": 1,
            "episode": 7,
            "episode_title": "The Quiet Comet",
            "audio_label": "Dub",
            "duration_s": 1420.5,
        },
        "episodes": [
            {
                "number": 1,
                "label": "1",
                "title": "Arrival",
                "url": "https://streamsite.example/watch/starfall-academy/1",
                "current": False,
                "opened": True,
            },
            {
                "number": 7,
                "label": "7",
                "title": "The Quiet Comet",
                "url": "https://streamsite.example/watch/starfall-academy/7",
                "current": True,
                "opened": True,
            },
        ],
        "poster": {"type": "image/png", "data": poster_b64, "source": "jsonld"},
        "favicon": {"type": "image/png", "data": fav_b64},
    }
    base.update(overrides)
    return base


def test_fnv1a_and_poster_shift_match_design_vectors() -> None:
    from chromecastplaylist.core.webstream import fnv1a_32, poster_shift

    assert (fnv1a_32("Starfall Academy"), poster_shift("Starfall Academy")) == (0xD6AEF516, 10)
    assert (fnv1a_32("Harbor Lights"), poster_shift("Harbor Lights")) == (0x887ED1B8, 4)
    assert (
        fnv1a_32("The Clockmaker's Daughter"),
        poster_shift("The Clockmaker's Daughter"),
    ) == (0x930B208C, 0)
    # Normalisation: case, leading/trailing and internal whitespace collapse
    assert fnv1a_32("  starfall   ACADEMY \n") == 0xD6AEF516


def test_parse_image_dimensions_checks_magic_and_dimensions() -> None:
    from chromecastplaylist.core.webstream import parse_image_dimensions

    assert parse_image_dimensions("image/png", _png_bytes(120, 180)) == (120, 180)
    assert parse_image_dimensions("image/jpeg", _jpeg_bytes(320, 180)) == (320, 180)
    assert parse_image_dimensions("image/webp", _webp_vp8x_bytes(200, 300)) == (200, 300)
    # Wrong magic for declared content type
    assert parse_image_dimensions("image/jpeg", _png_bytes(100, 100)) is None
    assert parse_image_dimensions("image/webp", b"not-a-webp") is None
    assert parse_image_dimensions("image/svg+xml", b"<svg/>") is None


def test_parse_stream_message_accepts_full_payload_and_masks_secrets() -> None:
    from chromecastplaylist.core.webstream import StreamKind, parse_stream_message

    req_id, stream = parse_stream_message(_stream_payload())
    assert req_id == "s1"
    assert stream.domain == "streamsite.example"
    assert stream.kind is StreamKind.HLS
    assert stream.headers["Referer"] == "https://player.example/embed/7"
    assert stream.headers["Cookie"] == "sid=super-secret-cookie"
    assert len(stream.variants) == 1 and stream.variants[0].height == 1080
    assert len(stream.audio_renditions) == 1 and stream.audio_renditions[0].name == "English"
    assert len(stream.subtitles) == 1 and stream.subtitles[0].label == "English"
    assert stream.server_label == "HD-1"
    assert stream.metadata.title == "Starfall Academy" and stream.metadata.episode == 7
    assert [e.number for e in stream.episodes] == [1, 7]
    assert stream.poster is not None and (stream.poster.width, stream.poster.height) == (200, 300)
    assert stream.favicon is not None and (stream.favicon.width, stream.favicon.height) == (32, 32)
    # Secrets, signed URLs, cookies and image bytes never appear in repr
    shown = repr(stream)
    for secret in ("secret-page", "secret-sig", "super-secret-cookie", "secret-v", "secret-sub"):
        assert secret not in shown
    # BF7.5: no page choice sent means none recorded (older extension builds).
    assert not stream.audio_renditions[0].active and not stream.subtitles[0].active


def test_parse_stream_message_reads_the_page_choice() -> None:
    """BF7.5: ``active`` marks the audio rendition and subtitle the page's player uses."""
    from chromecastplaylist.core.webstream import parse_stream_message

    payload = _stream_payload()
    audio = payload["audio_renditions"]
    subs = payload["subtitles"]
    assert isinstance(audio, list) and isinstance(subs, list)
    audio.append({"group_id": "audio", "name": "Japanese", "language": "ja", "active": True})
    subs.append({"url": "https://subs.example/fr.vtt", "label": "French", "active": True})
    _id, stream = parse_stream_message(payload)
    assert [r.active for r in stream.audio_renditions] == [False, True]
    assert [s.active for s in stream.subtitles] == [False, True]


@pytest.mark.parametrize(
    "bad_poster",
    [
        "not-an-object",
        {"type": "image/svg+xml", "data": "PHN2Zy8+", "source": "og"},
        {"type": "image/png", "data": "!!!not-base64!!!", "source": "img"},
        {"type": "image/jpeg", "data": "iVBORw0KGgo=", "source": "jsonld"},  # wrong magic
        {"type": "image/png", "data": "", "source": "og"},
        {"type": "image/png", "data": "AAAA", "source": "unknown_src"},
    ],
)
def test_bad_poster_is_dropped_and_stream_accepted(
    bad_poster: object, caplog: pytest.LogCaptureFixture
) -> None:
    from chromecastplaylist.core.webstream import parse_stream_message

    caplog.set_level(logging.DEBUG)
    _id, stream = parse_stream_message(_stream_payload(poster=bad_poster))
    assert stream.poster is None
    assert any("dropped webstream poster" in r.getMessage() for r in caplog.records)


def test_poster_dimension_and_size_limits_drop_only_poster() -> None:
    import base64

    from chromecastplaylist.core.webstream import MAX_POSTER_BYTES, parse_stream_message

    tiny = base64.b64encode(_png_bytes(16, 16)).decode("ascii")
    huge = base64.b64encode(_png_bytes(600, 600)).decode("ascii")
    oversize = base64.b64encode(_png_bytes(64, 64) + b"\x00" * MAX_POSTER_BYTES).decode("ascii")
    for raw in (tiny, huge, oversize):
        _id, stream = parse_stream_message(
            _stream_payload(poster={"type": "image/png", "data": raw, "source": "img"})
        )
        assert stream.poster is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"id": ""},
        {"tab_id": -1},
        {"tab_id": True},
        {"page_url": "javascript:alert(1)"},
        {"page_url": "file:///etc/passwd"},
        {"domain": "other.example"},  # domain must match page_url host
        {"kind": "rtmp"},
        {"master_url": "ftp://cdn.example/a.m3u8"},
        {"headers": {"X-Evil": "1"}},  # not in ALLOWED_HEADERS
        {"headers": {"Referer": "https://a.example/\r\nX-Inject: 1"}},
        {"variants": [{"url": "data:text/plain,hi"}]},
        {"subtitles": [{"url": "https://s.example/a.vtt", "label": "En", "format": "exe"}]},
        {"metadata": {"title": "Bad\nTitle"}},
        {"metadata": {"title": "Show", "season": 0}},
        {"metadata": {"title": "Show", "duration_s": float("nan")}},
        # BF7.5: the page's choice is a bool, and at most one per list.
        {"audio_renditions": [{"group_id": "a", "name": "En", "active": "yes"}]},
        {
            "audio_renditions": [
                {"group_id": "a", "name": "En", "active": True},
                {"group_id": "a", "name": "Ja", "active": True},
            ]
        },
        {"subtitles": [{"url": "https://s.example/a.vtt", "label": "En", "active": 1}]},
        {
            "subtitles": [
                {"url": "https://s.example/a.vtt", "label": "En", "active": True},
                {"url": "https://s.example/b.vtt", "label": "Fr", "active": True},
            ]
        },
    ],
)
def test_stream_schema_rejects_malformed_fields(overrides: dict[str, Any]) -> None:
    from chromecastplaylist.core.webstream import parse_stream_message

    with pytest.raises(WebStreamMessageInvalidError):
        parse_stream_message(_stream_payload(**overrides))


async def test_two_page_choices_close_the_socket_and_log_no_url(
    listener: ExtensionListener, http: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    """BF7.5: two ``active`` subtitles (or a non-bool ``active``) are a schema error at the trust
    boundary: error frame, close 4000, nothing recorded, and no captured URL in any log line.
    ``active: null`` counts as missing (unknown), like the other optional flags."""
    from chromecastplaylist.core.webstream import parse_stream_message

    _id, stream = parse_stream_message(
        _stream_payload(
            subtitles=[
                {"url": "https://s.example/a.vtt?sig=secret-sub", "label": "En", "active": None}
            ],
            audio_renditions=[{"group_id": "a", "name": "En", "active": None}],
        )
    )
    assert not stream.subtitles[0].active and not stream.audio_renditions[0].active
    for bad in (
        [
            {"url": "https://s.example/a.vtt?sig=secret-sub", "label": "En", "active": True},
            {"url": "https://s.example/b.vtt?sig=secret-sub", "label": "Fr", "active": True},
        ],
        [{"url": "https://s.example/a.vtt?sig=secret-sub", "label": "En", "active": 0}],
    ):
        caplog.clear()
        caplog.set_level(logging.DEBUG)
        ws, _token = await pair(http, listener)
        await send(ws, "stream", **_stream_payload(subtitles=bad))
        await error_then_close(ws, "webstream_message_invalid")
        assert listener.last_stream is None
        logged = "\n".join(r.getMessage() for r in caplog.records)
        for secret in ("secret-page", "secret-sig", "secret-sub", "s.example", "cdn.example"):
            assert secret not in logged
        await listener.disconnect()


async def test_listener_accepts_stream_and_never_logs_secrets(
    listener: ExtensionListener, http: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    ws, _token = await pair(http, listener)
    await send(ws, "stream", **_stream_payload())
    ack = await recv(ws)
    assert ack == {"v": 1, "type": "stream_ack", "id": "s1", "ok": True}
    assert listener.last_stream is not None
    assert listener.last_stream.domain == "streamsite.example"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for secret in ("secret-page", "secret-sig", "super-secret-cookie", "secret-v", "secret-sub"):
        assert secret not in logged
    # Cleared in memory on disconnect
    await listener.disconnect()
    assert listener.last_stream is None
    await ws.close()


async def test_listener_refuses_drm_and_browser_only_without_closing_socket(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws, _token = await pair(http, listener)
    # DRM refused at trust boundary; socket stays alive
    await send(ws, "stream", **_stream_payload(id="s-drm", drm=True))
    ack = await recv(ws)
    assert ack == {
        "v": 1,
        "type": "stream_ack",
        "id": "s-drm",
        "ok": False,
        "code": "webstream_protected",
        "message": USER_TEXT["webstream_protected"],
    }
    assert listener.last_stream is None

    # on_stream hook returning webstream_browser_only; socket stays alive
    listener.on_stream = lambda _s: "webstream_browser_only"
    await send(ws, "stream", **_stream_payload(id="s-bo"))
    ack2 = await recv(ws)
    assert ack2 == {
        "v": 1,
        "type": "stream_ack",
        "id": "s-bo",
        "ok": False,
        "code": "webstream_browser_only",
        "message": USER_TEXT["webstream_browser_only"],
    }
    assert listener.last_stream is None

    # Socket still accepts ping afterwards
    await send(ws, "ping")
    assert (await recv(ws))["type"] == "pong"
    await ws.close()


async def test_stream_message_refused_before_pairing_and_off_schema_closes(
    listener: ExtensionListener, http: aiohttp.ClientSession
) -> None:
    ws_new = await connect(http, listener)
    await send(ws_new, "stream", **_stream_payload())
    await error_then_close(ws_new, "webstream_message_invalid")

    ws_paired, _token = await pair(http, listener)
    await send(ws_paired, "stream", **_stream_payload(headers={"X-Inject": "bad"}))
    await error_then_close(ws_paired, "webstream_message_invalid")


def _webp_vp8_bytes(width: int, height: int) -> bytes:
    import struct

    frame = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height)
    payload = b"WEBP" + b"VP8 " + struct.pack("<I", len(frame)) + frame
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def _webp_vp8l_bytes(width: int, height: int) -> bytes:
    import struct

    bits = (width - 1) | ((height - 1) << 14)
    # Pad to >= 30 bytes like real VP8L files with compressed payload
    frame = b"\x2f" + struct.pack("<I", bits) + b"\x00" * 6
    payload = b"WEBP" + b"VP8L" + struct.pack("<I", len(frame)) + frame
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def test_parse_image_dimensions_covers_webp_vp8_and_vp8l_and_exact_bounds() -> None:
    import base64

    from chromecastplaylist.core.webstream import (
        FAVICON_MAX_PX,
        FAVICON_MIN_PX,
        MAX_FAVICON_BYTES,
        MAX_POSTER_BYTES,
        POSTER_MAX_PX,
        POSTER_MIN_PX,
        parse_image_dimensions,
        parse_stream_message,
    )

    assert parse_image_dimensions("image/webp", _webp_vp8_bytes(160, 240)) == (160, 240)
    assert parse_image_dimensions("image/webp", _webp_vp8l_bytes(96, 144)) == (96, 144)

    # Exact poster dimension boundaries: 32..480 accepted, 31 and 481 dropped
    for w, h, ok in (
        (POSTER_MIN_PX, POSTER_MIN_PX, True),
        (POSTER_MAX_PX, POSTER_MAX_PX, True),
        (POSTER_MIN_PX - 1, POSTER_MIN_PX, False),
        (POSTER_MAX_PX + 1, POSTER_MAX_PX, False),
    ):
        b64 = base64.b64encode(_jpeg_bytes(w, h)).decode("ascii")
        _id, stream = parse_stream_message(
            _stream_payload(poster={"type": "image/jpeg", "data": b64, "source": "og"})
        )
        assert (stream.poster is not None) is ok, (w, h)

    # Exact poster byte boundary: MAX_POSTER_BYTES accepted, +1 dropped
    base_jpeg = _jpeg_bytes(64, 96)
    exact_poster = base_jpeg + b"\x00" * (MAX_POSTER_BYTES - len(base_jpeg))
    over_poster = exact_poster + b"\x00"
    _id, s_ok = parse_stream_message(
        _stream_payload(
            poster={
                "type": "image/jpeg",
                "data": base64.b64encode(exact_poster).decode("ascii"),
                "source": "img",
            }
        )
    )
    _id, s_drop = parse_stream_message(
        _stream_payload(
            poster={
                "type": "image/jpeg",
                "data": base64.b64encode(over_poster).decode("ascii"),
                "source": "img",
            }
        )
    )
    assert s_ok.poster is not None and len(s_ok.poster.data) == MAX_POSTER_BYTES
    assert s_drop.poster is None

    # Exact favicon dimension & byte boundaries: 16..256 px, <= 8 KiB
    for w, h, ok in (
        (FAVICON_MIN_PX, FAVICON_MIN_PX, True),
        (FAVICON_MAX_PX, FAVICON_MAX_PX, True),
        (FAVICON_MIN_PX - 1, FAVICON_MIN_PX, False),
        (FAVICON_MAX_PX + 1, FAVICON_MAX_PX, False),
    ):
        b64 = base64.b64encode(_jpeg_bytes(w, h)).decode("ascii")
        _id, stream = parse_stream_message(
            _stream_payload(favicon={"type": "image/jpeg", "data": b64})
        )
        assert (stream.favicon is not None) is ok, (w, h)

    over_fav = _jpeg_bytes(32, 32) + b"\x00" * MAX_FAVICON_BYTES
    _id, s_fav_drop = parse_stream_message(
        _stream_payload(
            favicon={"type": "image/jpeg", "data": base64.b64encode(over_fav).decode("ascii")}
        )
    )
    assert s_fav_drop.favicon is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"headers": {"Referer": "https://a.example/\x00"}},
        {"headers": {"Referer": "https://a.example/" + "a" * 5000}},
        {"headers": {"Accept": "x", "X-Bad": "y"}},
        {"variants": [{"url": "https://cdn.example/v.m3u8"} for _ in range(65)]},
        {"audio_renditions": [{"group_id": "a", "name": f"A{i}"} for i in range(65)]},
        {"subtitles": [{"url": f"https://s.example/{i}.vtt", "label": "En"} for i in range(129)]},
        {"episodes": [{"number": i, "label": str(i)} for i in range(501)]},
        {"episodes": [{"number": 1, "label": "   "}]},
        {"metadata": {"title": "Show", "duration_s": float("inf")}},
        {"metadata": {"title": "Show", "duration_s": -1.0}},
        {"metadata": {"title": "Show", "episode": True}},
        {"drm": "yes"},
    ],
)
def test_stream_schema_enforces_list_and_value_bounds(overrides: dict[str, Any]) -> None:
    from chromecastplaylist.core.webstream import parse_stream_message

    with pytest.raises(WebStreamMessageInvalidError):
        parse_stream_message(_stream_payload(**overrides))


async def test_listener_async_on_stream_hook_and_stop_clears_last_stream_and_size_cap(
    http: aiohttp.ClientSession,
) -> None:
    lst = ExtensionListener(0)
    await lst.start()
    try:
        ws, _token = await pair(http, lst)
        seen: list[str] = []

        async def reject_once(stream: Any) -> str | None:
            seen.append(stream.domain)
            return "webstream_browser_only" if len(seen) == 1 else None

        lst.on_stream = reject_once
        await send(ws, "stream", **_stream_payload(id="s-async-1"))
        ack1 = await recv(ws)
        assert ack1["ok"] is False and ack1["code"] == "webstream_browser_only"
        assert lst.last_stream is None

        await send(ws, "stream", **_stream_payload(id="s-async-2"))
        ack2 = await recv(ws)
        assert ack2 == {"v": 1, "type": "stream_ack", "id": "s-async-2", "ok": True}
        assert lst.last_stream is not None

        # Oversized stream frame (> 256 KiB) closes with 1009
        await ws.send_str(
            json.dumps(
                {
                    "v": 1,
                    "type": "stream",
                    **_stream_payload(id="s-big"),
                    "pad": "x" * ext.MAX_MESSAGE_BYTES,
                }
            )
        )
        assert await closed(ws) == aiohttp.WSCloseCode.MESSAGE_TOO_BIG
    finally:
        await lst.stop()
    assert lst.last_stream is None


async def test_listener_switch_events_and_status_opt_in(http: aiohttp.ClientSession) -> None:
    """FT2.7: switch_progress/switch_status validation and status_updates opt-in."""
    lst = ExtensionListener(0)
    await lst.start()
    try:
        ws, token = await pair(http, lst)
        # Default pairing did not opt in to status_updates
        assert not lst.wants_status
        assert await lst.send_status({"type": "tv_status", "phase": "playing"}) is False

        events: list[tuple[str, dict[str, object]]] = []
        lst.on_event = lambda kind, data: events.append((kind, dict(data)))

        await send(ws, "switch_progress", id="sw-1", step="opened")
        await send(ws, "switch_progress", id="sw-1", step="capturing")
        await send(ws, "switch_status", id="sw-1", status="needs_click")
        await send(ws, "switch_status", id="sw-1", status="failed", code="webstream_no_stream")
        # Ping round-trip ensures all earlier frames were processed
        await send(ws, "ping")
        assert (await recv(ws))["type"] == "pong"
        assert [(k, d.get("step") or d.get("status")) for k, d in events] == [
            ("switch_progress", "opened"),
            ("switch_progress", "capturing"),
            ("switch_status", "needs_click"),
            ("switch_status", "failed"),
        ]

        # Reconnect with status_updates=True -> wants_status becomes True and receives tv_status
        await ws.close()
        ws2 = await connect(http, lst)
        await send(ws2, "hello", token=token, enabled=True, status_updates=True)
        assert (await recv(ws2))["type"] == "welcome"
        assert lst.wants_status is True
        assert await lst.send_status({"type": "tv_status", "phase": "switching"}) is True
        st = await recv(ws2)
        assert st == {"v": 1, "type": "tv_status", "phase": "switching"}

        # Bad step or non-string code closes with 4000 (webstream_message_invalid)
        await send(ws2, "switch_status", id="sw-1", status="failed", code=123)
        err = await recv(ws2)
        assert err["type"] == "error" and err["code"] == "webstream_message_invalid"
        assert await closed(ws2) == ext.CLOSE_ERROR
    finally:
        await lst.stop()
