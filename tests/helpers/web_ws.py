"""WebSocket helpers (``web/ws.py``): a streaming core, a guard, a client and frames."""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.core.events import (
    Event,
)
from chromecastplaylist.web import ws
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import create_app
from helpers.web_api import FakeCore
from helpers.web_auth import PIN, origin

BAD_NAME = os.fsdecode(b"caf\xe9 \xff.mkv")  # a Latin-1 file name on a UTF-8 system


SHOWN = "caf\ufffd \ufffd.mkv"  # each bad byte becomes U+FFFD


class StreamCore(FakeCore):
    """FakeCore with ``subscribe``: snapshot first, then what :meth:`emit` sends."""

    def __init__(self) -> None:
        super().__init__()
        self.subscribers: list[Callable[[Event], None]] = []
        self.refuse = False

    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]:
        if self.refuse:
            raise RuntimeError("the core is not running")
        callback(self.state)
        self.subscribers.append(callback)
        return lambda: self.subscribers.remove(callback)

    def emit(self, event: Event) -> None:
        self.state = self.state.apply(event)
        for callback in list(self.subscribers):
            callback(event)


@pytest.fixture
def core() -> StreamCore:
    return StreamCore()


@pytest.fixture
async def guard() -> Auth:
    g = Auth()
    await g.set_pin(PIN)
    return g


@pytest.fixture
async def client(core: StreamCore, guard: Auth) -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app(guard, core))) as cl:
        r = await cl.post("/api/login", json={"pin": PIN}, headers={"Origin": origin(cl)})
        assert r.status == 200
        cl.csrf = (await r.json())["csrf_token"]  # type: ignore[attr-defined]
        yield cl


async def connect(client: TestClient, **kw: Any) -> aiohttp.ClientWebSocketResponse:
    return await client.ws_connect(ws.PATH, headers={"Origin": origin(client)}, **kw)


async def frame(sock: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
    msg = await asyncio.wait_for(sock.receive(), 5)
    assert msg.type is WSMsgType.TEXT, msg
    data: dict[str, Any] = json.loads(msg.data)
    return data


async def closed(sock: aiohttp.ClientWebSocketResponse) -> int | None:
    msg = await asyncio.wait_for(sock.receive(), 5)
    assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING), msg
    return sock.close_code


async def ask(sock: aiohttp.ClientWebSocketResponse, data: object) -> dict[str, Any]:
    await sock.send_str(data if isinstance(data, str) else json.dumps(data))
    return await frame(sock)


class StuckSocket:
    """A socket whose sends block until released; records frames and the close."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.release = asyncio.Event()
        self.close_code: int | None = None

    async def send_str(self, text: str) -> None:
        await self.release.wait()
        self.sent.append(json.loads(text))

    async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
        self.close_code = code
        return True


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now
