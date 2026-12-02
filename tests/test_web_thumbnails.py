# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M8.2.2: ``GET /api/thumbnails`` and the sheet route (``assets/docs/api.md`` 3, 5, 7.9).

The sheet route serves only the current item's ready sprite, from ``thumbnails.sheet_path``;
every miss is ``404 thumbnail_not_found``. It is the one ``/api/`` route with a long cache.
"""

from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient

import helpers.web_api as web_api_helpers
from chromecastplaylist.core import thumbnails
from chromecastplaylist.core.events import Snapshot, ThumbnailInfo, ThumbnailStatus
from helpers.web_api import FakeCore
from helpers.web_thumbnails import JPEG, KEY, sprite  # noqa: F401

client = web_api_helpers.client
fake = web_api_helpers.fake


async def test_section_route(client: TestClient, fake: FakeCore, sprite: Path) -> None:
    r = await client.get("/api/thumbnails")
    assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
    assert await r.json() == {
        "item_id": "i1", "status": "ready", "key": KEY, "interval_s": 3.0, "count": 150,
        "columns": 10, "rows": 10, "frame_width": 160, "frame_height": 90, "sheets": 2,
    }  # fmt: skip
    fake.state = Snapshot()
    r = await client.get("/api/thumbnails")
    assert r.status == 200 and await r.json() is None
    state = await (await client.get("/api/state")).json()
    assert state["thumbnails"] is None


async def test_sheet_is_served_with_a_long_private_cache(client: TestClient, sprite: Path) -> None:
    for n in (0, 1):
        r = await client.get(f"/api/thumbnails/{KEY}/{n}.jpg")
        assert r.status == 200
        assert await r.read() == JPEG + bytes([n])
        assert r.headers["Content-Type"] == "image/jpeg"
        assert r.headers["Cache-Control"] == "private, max-age=86400, immutable"
        assert r.headers["ETag"] == f'"{KEY}-{n}"'
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        assert "Access-Control-Allow-Origin" not in r.headers


@pytest.mark.parametrize(
    ("path", "field"),
    [
        (f"/api/thumbnails/{KEY}/2.jpg", "n"),  # n >= sheets
        (f"/api/thumbnails/{KEY}/-1.jpg", "n"),
        (f"/api/thumbnails/{KEY}/1000.jpg", "n"),
        (f"/api/thumbnails/{KEY}/01x.jpg", "n"),
        (f"/api/thumbnails/{KEY}/0.jpg.jpg", "n"),
        (f"/api/thumbnails/{KEY}/%30.png", None),  # not the route at all
        ("/api/thumbnails/" + "f" * 32 + "/0.jpg", "key"),  # cached, but not the current item
        (f"/api/thumbnails/{KEY.upper()}/0.jpg", "key"),
        ("/api/thumbnails/..%2F..%2Fsecret/0.jpg", "key"),
        ("/api/thumbnails/manifest/0.jpg", "key"),
    ],
)
async def test_every_miss_is_thumbnail_not_found(
    client: TestClient, sprite: Path, path: str, field: str | None
) -> None:
    other = sprite.parent / ("f" * 32)
    other.mkdir()
    (other / thumbnails.sheet_name(0)).write_bytes(JPEG)
    r = await client.get(path)
    assert r.status == 404
    assert r.headers["Cache-Control"] == "no-store"
    body = await r.json()
    if field is None:
        assert body["error"]["code"] == "route_not_found"
    else:
        assert body["error"] == {
            "code": "thumbnail_not_found",
            "message": "This preview is not available.",
            "field": field,
        }


@pytest.mark.parametrize(
    "info",
    [
        None,
        ThumbnailInfo("i1", ThumbnailStatus.PENDING),
        ThumbnailInfo("i1", ThumbnailStatus.UNAVAILABLE, KEY),
    ],
)
async def test_no_sheet_unless_the_current_sprite_is_ready(
    client: TestClient, fake: FakeCore, sprite: Path, info: ThumbnailInfo | None
) -> None:
    fake.state = Snapshot(thumbnails=info)
    r = await client.get(f"/api/thumbnails/{KEY}/0.jpg")
    assert r.status == 404 and (await r.json())["error"]["code"] == "thumbnail_not_found"


async def test_a_sheet_gone_from_disk_is_not_found(client: TestClient, sprite: Path) -> None:
    (sprite / thumbnails.sheet_name(1)).unlink()
    r = await client.get(f"/api/thumbnails/{KEY}/1.jpg")
    assert r.status == 404 and (await r.json())["error"]["field"] == "n"


async def test_the_sheet_needs_a_session(sprite: Path, fake: FakeCore) -> None:
    from aiohttp.test_utils import TestServer

    from chromecastplaylist.web.auth import Auth
    from chromecastplaylist.web.server import create_app
    from helpers.web_auth import PIN

    guard = Auth()
    await guard.set_pin(PIN)
    async with TestClient(TestServer(create_app(guard, fake))) as anon:
        r = await anon.get(f"/api/thumbnails/{KEY}/0.jpg")
        assert r.status == 401 and r.headers["Cache-Control"] == "no-store"
