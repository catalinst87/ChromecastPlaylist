"""Web auth helpers (``web/auth.py``): PIN, clock, guard, client and sign-in."""

import asyncio
from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.core.errors import (
    user_text,
)
from chromecastplaylist.web import auth
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import create_app
from helpers.web_server import LOCAL
from helpers.web_server import core as core

PIN = "482916"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def guard(clock: Clock) -> Auth:
    a = Auth(clock)
    await a.set_pin(PIN)
    return a


@pytest.fixture
async def client(guard: Auth) -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app(guard))) as c:
        yield c


def origin(client: TestClient) -> str:
    return f"http://{client.host}:{client.port}"


async def login(client: TestClient, pin: str = PIN, **headers: str) -> aiohttp.ClientResponse:
    return await client.post(
        "/api/login", json={"pin": pin}, headers={"Origin": origin(client), **headers}
    )


async def signed_in(client: TestClient) -> tuple[str, str]:
    """(cookie value, csrf token) of a new session."""
    r = await login(client)
    assert r.status == 200
    client.session.cookie_jar.clear()  # every test sends its cookie itself
    return r.cookies[auth.COOKIE].value, (await r.json())["csrf_token"]


async def error(r: aiohttp.ClientResponse, status: int, code: str) -> dict[str, object]:
    assert r.status == status, await r.text()
    body = (await r.json())["error"]
    assert body["code"] == code
    assert body["message"] == user_text(code)
    assert r.headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in r.headers
    return dict(body)


def http(port: int, method: str, path: str, **kw: object) -> tuple[int, dict[str, object], str]:
    """(status, JSON body, Set-Cookie value of cp_session or "") of one request."""

    async def go() -> tuple[int, dict[str, object], str]:
        base = f"http://{LOCAL}:{port}"
        headers = {"Origin": base, **kw.pop("headers", {})}  # type: ignore[dict-item]
        async with (
            aiohttp.ClientSession() as s,
            s.request(method, base + path, headers=headers, **kw) as r,  # type: ignore[arg-type]
        ):
            c = r.cookies.get(auth.COOKIE)
            return r.status, await r.json(), c.value if c else ""

    return asyncio.run(go())
