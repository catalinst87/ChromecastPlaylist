"""Web API helpers (``web/api.py``): a fake core, an authenticated client and requests."""

from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.core import commands as c
from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.core.webstream import CapturedImage
from chromecastplaylist.web import auth
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import create_app
from helpers.web_auth import PIN, origin


class FakeCore:
    def __init__(self) -> None:
        self.sent: list[c.Command] = []
        self.running = True
        self.state = Snapshot()
        self.created_id: str | None = None  # what ``done`` gets (the core's new playlist id)
        self.hold = False  # True: keep ``done`` in ``held`` (the test calls it, M7.21.4)
        self.held: list[Callable[[str | None], None]] = []
        self.durations: dict[Path, float] = {}  # media_durations answers (M7.23.4)
        self.pending = False
        self.duration_asks: list[list[Path]] = []
        self.poster: CapturedImage | None = None  # web_stream_poster answers (FT2.8)
        self.favicon: CapturedImage | None = None

    def dispatch(
        self, command: c.Command, done: Callable[[str | None], None] | None = None
    ) -> bool:
        if self.running:
            self.sent.append(command)
            if done is not None and self.hold:
                self.held.append(done)
            elif done is not None:
                done(self.created_id)
        return self.running

    def snapshot(self) -> Snapshot:
        return self.state

    def media_durations(self, paths: Sequence[Path]) -> tuple[dict[Path, float], bool]:
        """``durations`` by real path; ``pending`` while any asked path has none (M7.23.4)."""
        self.duration_asks.append(list(paths))
        known = {p: self.durations[p] for p in paths if p in self.durations}
        return known, self.pending and len(known) < len(set(paths))

    def web_stream_poster(self) -> CapturedImage | None:
        return self.poster

    def web_stream_favicon(self) -> CapturedImage | None:
        return self.favicon


@pytest.fixture
def fake() -> FakeCore:
    return FakeCore()


@pytest.fixture
async def client(fake: FakeCore) -> AsyncIterator[TestClient]:
    guard = Auth()
    await guard.set_pin(PIN)
    async with TestClient(TestServer(create_app(guard, fake))) as cl:
        r = await cl.post("/api/login", json={"pin": PIN}, headers={"Origin": origin(cl)})
        assert r.status == 200
        cl.csrf = (await r.json())["csrf_token"]  # type: ignore[attr-defined]
        yield cl


def headers(client: TestClient, **extra: str) -> dict[str, str]:
    return {"Origin": origin(client), auth.CSRF_HEADER: client.csrf, **extra}  # type: ignore[attr-defined]


async def post(client: TestClient, path: str, body: object = None, **kw: Any) -> Any:
    if body is not None:
        kw["json"] = body
    return await client.post(path, headers=headers(client, **kw.pop("headers", {})), **kw)
