"""Web library API helpers: a library root, a fake core, browse, load and upload requests."""

import os
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

import helpers.browse as browse_helpers
from chromecastplaylist.core.events import PlaylistInfo, PlaylistsState, QueueEntry, Snapshot
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web import library
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import create_app
from helpers.web_api import FakeCore, headers
from helpers.web_auth import PIN, origin

lib = browse_helpers.lib  # the M5.7 library fixture


class LibraryCore(FakeCore):
    def __init__(self, roots: list[str]) -> None:
        super().__init__()
        entries = (QueueEntry("3f2a", "Episode 2"),)
        self.state = Snapshot(
            settings=Settings(web_roots=tuple(roots)),
            playlists=PlaylistsState((PlaylistInfo("9c1d", "Films", entries),), "9c1d"),
        )
        self.exports: dict[str, tuple[str, str]] = {"9c1d": ("Films", "#EXTM3U\nEpisode 2.mkv\n")}

    def playlist_export(self, playlist_id: str) -> tuple[str, str] | None:
        return self.exports.get(playlist_id)


@pytest.fixture
def fake(lib: tuple[list[str], Path]) -> LibraryCore:
    return LibraryCore(lib[0])


@pytest.fixture
def uploads(tmp_path: Path) -> Path:
    return tmp_path / "uploads"


@pytest.fixture
async def client(fake: LibraryCore, uploads: Path) -> AsyncIterator[TestClient]:
    guard = Auth()
    await guard.set_pin(PIN)
    app = create_app(guard, fake)
    app[library.UPLOADS] = uploads
    async with TestClient(TestServer(app)) as cl:
        r = await cl.post("/api/login", json={"pin": PIN}, headers={"Origin": origin(cl)})
        assert r.status == 200
        cl.csrf = (await r.json())["csrf_token"]  # type: ignore[attr-defined]
        yield cl


def no_server_path(text: str, lib: tuple[list[str], Path]) -> None:
    root = lib[1]
    for secret in (str(root), str(root.parent), os.path.realpath(root)):
        assert secret not in text


async def browse(client: TestClient, **query: object) -> aiohttp.ClientResponse:
    return await client.get("/api/browse", params={k: str(v) for k, v in query.items()})


async def load(client: TestClient, body: object) -> aiohttp.ClientResponse:
    return await client.post("/api/load", json=body, headers=headers(client))


def empty(folder: Path) -> bool:
    return not folder.exists() or not any(folder.iterdir())


def items(*rels: str, root: int = 0) -> list[dict[str, object]]:
    return [{"root": root, "path": r} for r in rels]


def form(data: bytes, filename: str | None = "film.en.srt", name: str = "file") -> aiohttp.FormData:
    fd = aiohttp.FormData(default_to_multipart=True)
    if filename is None:
        fd.add_field(name, data.decode("latin-1"))
    else:
        fd.add_field(name, data, filename=filename, content_type="application/octet-stream")
    return fd


SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"


async def upload(client: TestClient, data: object, item: str = "3f2a") -> aiohttp.ClientResponse:
    return await client.post(f"/api/items/{item}/subtitles", data=data, headers=headers(client))
