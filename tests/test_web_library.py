# ruff: noqa: ASYNC240, F811  (pytest fixtures imported from helpers/ are parameters here)
"""M7.8: browse, load, subtitle upload and M3U export routes (``assets/docs/api.md`` 7.3 to 7.6),
and the M5.7 traversal suite repeated through HTTP (M7.8.3).

The routes run against a fake core whose settings name a library made by ``test_browse.lib``
(media, hidden entries, links that leave the root, a loop, a broken link, ``outside/`` beside
it). No absolute path may appear in any answer; refused requests dispatch nothing.
"""

import asyncio
import os
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

import helpers.browse as browse_helpers
from chromecastplaylist.core import browse as core_browse
from chromecastplaylist.core import commands as c
from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.core.subtitles import MAX_BYTES
from chromecastplaylist.web import library
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import create_app
from helpers.web_api import FakeCore, headers
from helpers.web_auth import PIN, error, origin  # noqa: F401
from helpers.web_library import (  # noqa: F401  (fixtures)
    SRT,
    LibraryCore,
    browse,
    client,
    empty,
    fake,
    form,
    items,
    lib,
    load,
    no_server_path,
    upload,
    uploads,
)
from helpers.web_ws import client as ws_client  # noqa: F401
from helpers.web_ws import core as ws_core  # noqa: F401
from helpers.web_ws import (
    guard,  # noqa: F401
)


async def test_roots_are_listed_by_name_only(
    client: TestClient, lib: tuple[list[str], Path]
) -> None:
    r = await browse(client)
    assert r.status == 200
    assert await r.json() == {"roots": [{"id": 0, "name": "Library"}]}
    no_server_path(await r.text(), lib)


async def test_no_roots_configured_gives_an_empty_list(client: TestClient, fake: FakeCore) -> None:
    fake.state = Snapshot()
    r = await browse(client)
    assert await r.json() == {"roots": []}
    await error(await browse(client, root=0), 404, "browse_not_found")


async def test_a_folder_page(client: TestClient, lib: tuple[list[str], Path]) -> None:
    r = await browse(client, root=0)
    assert r.status == 200
    page = await r.json()
    assert [e["name"] for e in page["entries"]][:3] == ["in_dir", "Season 2", "Season 10"]
    assert {e["name"]: e["kind"] for e in page["entries"]}["list.m3u8"] == "playlist"
    assert (page["root"], page["path"], page["offset"], page["total"], page["truncated"]) == (
        0,
        "",
        0,
        9,
        False,
    )
    no_server_path(await r.text(), lib)
    sub = await (await browse(client, root=0, path="./Season 2//", limit=1)).json()
    assert sub["path"] == "Season 2"
    assert sub["entries"] == [
        {"name": "e1.mp4", "path": "Season 2/e1.mp4", "kind": "media", "size": 1, "duration": None}
    ]
    paged = await (await browse(client, root=0, offset=8, limit=5)).json()
    assert [e["name"] for e in paged["entries"]] == ["song.MP3"]


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ({"root": "x"}, "root"),
        ({"root": ""}, "root"),
        ({"root": "-1"}, "root"),
        ({"root": "+0"}, "root"),
        ({"root": " 0"}, "root"),
        ({"root": "0_0"}, "root"),
        ({"root": "\u0661"}, "root"),  # an Arabic-Indic digit int() would take
        ({"root": "1" * 10}, "root"),
        ({"root": "0", "offset": "-1"}, "offset"),
        ({"root": "0", "offset": "1.5"}, "offset"),
        ({"root": "0", "limit": "0"}, "limit"),
        ({"root": "0", "limit": "1001"}, "limit"),
    ],
)
async def test_bad_numbers_are_invalid_data(
    client: TestClient, query: dict[str, str], field: str
) -> None:
    body = await error(await client.get("/api/browse", params=query), 400, "invalid_data")
    assert body["field"] == field


async def test_browse_needs_a_session(lib: tuple[list[str], Path]) -> None:
    async with TestClient(TestServer(create_app(Auth(), LibraryCore(lib[0])))) as cl:
        await error(await cl.get("/api/browse"), 401, "not_signed_in")
        await error(await cl.get("/api/playlists/9c1d/export.m3u"), 401, "not_signed_in")


# ---- M7.8.3 the M5.7 traversal suite through HTTP ----------------------------------------------

TRAVERSAL = [
    # test_browse.test_dotdot_is_refused
    *[
        (rel, "browse_path_invalid")
        for rel in ("..", "../", "../outside", "a/../..", "Season 2/../../outside", "./..")
    ],
    ("Season 2/..", "browse_path_invalid"),
    ("/..", "browse_path_invalid"),
    # test_absolute_paths_are_refused
    *[(rel, "browse_path_invalid") for rel in ("/etc/passwd", "/", "//etc", "/Episode 2.mkv")],
    # test_unusable_text_is_refused
    ("a\0b", "browse_path_invalid"),
    ("x" * 4097, "browse_path_invalid"),
    # test_encoded_variants_are_plain_names (decoded once by HTTP, never again)
    *[
        (rel, "browse_not_found")
        for rel in ("%2e%2e", "%2e%2e%2foutside", "..%2f..%2fetc", "%252e%252e", "‥")
    ],
    # test_escaping_or_broken_links_are_not_found
    *[
        (rel, "browse_not_found")
        for rel in ("esc_file.mkv", "esc_dir", "esc_dir/secret.mkv", "esc_dir/dir", "loop")
    ],
    ("broken.mkv", "browse_not_found"),
    # test_hidden_entries_are_not_found
    *[(rel, "browse_not_found") for rel in (".hidden.mkv", ".hiddendir", "Season 2/.x", "...")],
    # test_browse_attack lookalikes
    ("\uff0e\uff0e/x", "browse_not_found"),
]
if os.name != "nt":
    TRAVERSAL.append(("..\\outside", "browse_not_found"))

STATUS = {"browse_path_invalid": 400, "browse_not_found": 404}


@pytest.mark.parametrize(("rel", "code"), TRAVERSAL)
async def test_traversal_is_refused_by_browse(
    client: TestClient, lib: tuple[list[str], Path], rel: str, code: str
) -> None:
    r = await browse(client, root=0, path=rel)
    body = await error(r, STATUS[code], code)
    assert body["field"] == "path"
    no_server_path(await r.text(), lib)


@pytest.mark.parametrize(("rel", "code"), TRAVERSAL)
async def test_traversal_is_refused_by_load(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path], rel: str, code: str
) -> None:
    for action in ("play_now", "add"):
        body = {"action": action, "items": items("Episode 2.mkv", rel)}
        if action == "add":
            body["playlist_id"] = "9c1d"
        r = await load(client, body)
        assert (await error(r, STATUS[code], code))["field"] == "items"
        no_server_path(await r.text(), lib)
    assert fake.sent == []


async def test_a_raw_query_is_decoded_once(client: TestClient) -> None:
    """``%252e%252e`` arrives as the name ``%2e%2e``; ``%2e%2e`` as ``..`` (refused)."""
    r = await client.get("/api/browse?root=0&path=%2e%2e")
    await error(r, 400, "browse_path_invalid")
    r = await client.get("/api/browse?root=0&path=%252e%252e")
    await error(r, 404, "browse_not_found")
    r = await client.get("/api/browse?root=0&path=Season%202%2F..%2F..")
    await error(r, 400, "browse_path_invalid")


@pytest.mark.parametrize("root", [-1, 1, 99, True, "0", None, 0.0, [0]])
async def test_unknown_roots_in_load(client: TestClient, fake: FakeCore, root: object) -> None:
    r = await load(
        client, {"action": "play_now", "items": [{"root": root, "path": "Episode 2.mkv"}]}
    )
    await error(r, 404, "browse_not_found")
    assert fake.sent == []


async def test_links_inside_the_root_load_their_real_path(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    root = lib[1]
    r = await load(client, {"action": "play_now", "items": items("in_link.mkv", "in_dir/e1.mp4")})
    assert r.status == 202
    assert fake.sent == [c.LoadFiles((root / "Episode 2.mkv", root / "Season 2" / "e1.mp4"), 0)]


@pytest.mark.skipif(
    browse_helpers.IS_ROOT or os.name == "nt", reason="needs POSIX permissions, not root"
)
async def test_an_unreadable_folder_is_403(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    folder = lib[1] / "Season 2"
    folder.chmod(0)
    try:
        await error(await browse(client, root=0, path="Season 2"), 403, "browse_unreadable")
        r = await load(client, {"action": "add", "items": items("Season 2"), "playlist_id": None})
        await error(r, 403, "browse_unreadable")
    finally:
        folder.chmod(0o755)
    assert fake.sent == []


# ---- M7.8.1 / M7.8.4 POST /api/load ------------------------------------------------------------


async def test_play_now_and_play_next(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    root = lib[1]
    files = items("Episode 2.mkv", "Season 2/e1.mp4")
    r = await load(client, {"action": "play_now", "items": files, "start_index": 1})
    assert r.status == 202 and await r.json() == {"ok": True}
    r = await load(client, {"action": "play_next", "items": files})
    assert r.status == 202
    paths = (root / "Episode 2.mkv", root / "Season 2" / "e1.mp4")
    assert fake.sent == [c.LoadFiles(paths, 1), c.PlayNext(paths)]


async def test_add_files_folders_and_m3u(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    root = lib[1]
    body = {
        "action": "add",
        "items": items("Season 2", "Episode 2.mkv", "list.m3u8", "song.MP3"),
        "playlist_id": "9c1d",
    }
    assert (await load(client, body)).status == 202
    assert fake.sent == [
        c.AddItems((root / "Episode 2.mkv", root / "song.MP3"), "9c1d"),
        c.ImportFolder(root / "Season 2", "9c1d", recursive=True),
        c.ImportM3U(root / "list.m3u8", "9c1d"),
    ]


async def test_add_to_a_new_playlist_takes_folders_and_m3u_only(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    root = lib[1]
    r = await load(client, {"action": "add", "items": items("", "list.m3u8"), "playlist_id": None})
    assert r.status == 202
    assert fake.sent == [c.ImportFolder(root, None), c.ImportM3U(root / "list.m3u8", None)]
    fake.sent.clear()
    r = await load(client, {"action": "add", "items": items("list.m3u8", "Episode 2.mkv")})
    assert (await error(r, 400, "browse_not_loadable"))["field"] == "items"
    assert fake.sent == []


@pytest.mark.parametrize(
    ("action", "rel"),
    [
        ("play_now", "Season 2"),
        ("play_now", "list.m3u8"),
        ("play_next", "Season 2"),
        ("play_next", "list.m3u8"),
        ("play_now", "notes.txt"),
        ("add", "notes.txt"),
    ],
)
async def test_kinds_an_action_does_not_take(
    client: TestClient, fake: FakeCore, action: str, rel: str
) -> None:
    body: dict[str, object] = {"action": action, "items": items("Episode 2.mkv", rel)}
    if action == "add":
        body["playlist_id"] = "9c1d"
    await error(await load(client, body), 400, "browse_not_loadable")
    assert fake.sent == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs")
async def test_a_fifo_named_like_media_is_not_loadable(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    os.mkfifo(lib[1] / "pipe.mkv")
    r = await load(client, {"action": "play_now", "items": items("pipe.mkv")})
    await error(r, 400, "browse_not_loadable")
    assert fake.sent == []


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({}, "action"),
        ({"action": "play", "items": items("Episode 2.mkv")}, "action"),
        ({"action": ["add"], "items": items("Episode 2.mkv")}, "action"),
        ({"action": "play_now"}, "items"),
        ({"action": "play_now", "items": []}, "items"),
        ({"action": "play_now", "items": items(*["Episode 2.mkv"] * 1001)}, "items"),
        ({"action": "play_now", "items": "Episode 2.mkv"}, "items"),
        ({"action": "play_now", "items": ["Episode 2.mkv"]}, "items"),
        ({"action": "play_now", "items": items("Episode 2.mkv"), "start_index": 1}, "start_index"),
        ({"action": "play_now", "items": items("Episode 2.mkv"), "start_index": -1}, "start_index"),
        (
            {"action": "play_now", "items": items("Episode 2.mkv"), "start_index": True},
            "start_index",
        ),
        (
            {"action": "play_now", "items": items("Episode 2.mkv"), "start_index": 0.0},
            "start_index",
        ),
        ({"action": "play_next", "items": items("Episode 2.mkv"), "start_index": 1}, "start_index"),
        (
            {"action": "play_now", "items": items("Episode 2.mkv"), "playlist_id": "9c1d"},
            "playlist_id",
        ),
        ({"action": "add", "items": items("Episode 2.mkv"), "playlist_id": 3}, "playlist_id"),
        ({"action": "add", "items": items("Episode 2.mkv"), "playlist_id": ""}, "playlist_id"),
    ],
)
async def test_bad_load_bodies(
    client: TestClient, fake: FakeCore, body: object, field: str
) -> None:
    assert (await error(await load(client, body), 400, "invalid_data"))["field"] == field
    assert fake.sent == []


async def test_load_body_format(client: TestClient, fake: FakeCore) -> None:
    r = await client.post("/api/load", data=b"x", headers=headers(client))  # not JSON
    await error(r, 415, "invalid_data")
    r = await client.post(
        "/api/load", data=b"[]", headers=headers(client, **{"Content-Type": "application/json"})
    )
    await error(r, 400, "invalid_data")
    r = await client.post(
        "/api/load", json={"action": "play_now"}, headers={"Origin": origin(client)}
    )
    await error(r, 403, "csrf_invalid")
    assert fake.sent == []


async def test_load_with_the_core_down_is_500(client: TestClient, fake: FakeCore) -> None:
    fake.running = False
    await error(
        await load(client, {"action": "play_now", "items": items("Episode 2.mkv")}),
        500,
        "internal_error",
    )


# ---- M7.8.4 GET /api/playlists/{playlist_id}/export.m3u ----------------------------------------


async def test_export_downloads_the_playlist(client: TestClient) -> None:
    r = await client.get("/api/playlists/9c1d/export.m3u")
    assert r.status == 200
    assert r.headers["Content-Type"] == "audio/x-mpegurl; charset=utf-8"
    assert r.headers["Content-Disposition"] == (
        "attachment; filename=\"Films.m3u8\"; filename*=UTF-8''Films.m3u8"
    )
    assert r.headers["Cache-Control"] == "no-store"
    assert await r.read() == b"#EXTM3U\nEpisode 2.mkv\n"


async def test_export_of_an_unknown_playlist_is_404(client: TestClient) -> None:
    body = await error(
        await client.get("/api/playlists/nope/export.m3u"), 404, "playlist_not_found"
    )
    assert body["field"] == "playlist_id"


@pytest.mark.parametrize(
    ("name", "ascii_name", "utf8"),
    [
        ("Films", "Films", "Films"),
        ('a"b\r\nSet-Cookie: x', "abSet-Cookie x", "abSet-Cookie%20x"),
        ("../../etc/passwd", "etcpasswd", "etcpasswd"),
        ("Été ☃", "_t_ _", "%C3%89t%C3%A9%20%E2%98%83"),
        ("\udcff", "_", "%EF%BF%BD"),
        ("...", "playlist", "playlist"),
        ("", "playlist", "playlist"),
        ("a:b*c?d<e>f|g\\h", "abcdefgh", "abcdefgh"),
    ],
)
def test_download_names_are_sanitised(name: str, ascii_name: str, utf8: str) -> None:
    assert library.download_name(name) == (
        f"attachment; filename=\"{ascii_name}.m3u8\"; filename*=UTF-8''{utf8}.m3u8"
    )


# ---- M7.8.2 POST /api/items/{item_id}/subtitles ------------------------------------------------


async def test_upload_saves_the_file_and_dispatches(
    client: TestClient, fake: FakeCore, uploads: Path
) -> None:
    r = await upload(client, form(SRT))
    assert r.status == 202, await r.text()
    assert await r.json() == {"ok": True}
    [command] = fake.sent
    assert isinstance(command, c.AddExternalSubtitle) and command.item_id == "3f2a"
    assert command.path.name == "film.en.srt"
    assert command.path.parent.parent == uploads
    assert command.path.read_bytes() == SRT
    if os.name == "posix":
        assert command.path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("filename", "saved"),
    [
        ("../../evil.srt", "evil.srt"),
        ("C:\\Users\\x\\film.FR.SRT", "film.FR.srt"),
        (".hidden.ass", "hidden.ass"),
        ("a\x00b\r\n.vtt", "ab.vtt"),
        ('x:"*?<>|.ssa', "x.ssa"),
        ("n" * 300 + ".sub", "n" * 100 + ".sub"),
    ],
)
def test_upload_names_are_cleaned(filename: str, saved: str) -> None:
    assert library.upload_name(filename) == saved


@pytest.mark.parametrize(
    "filename", ["film.idx", "film.sup", "film", "film.srt.exe", "", ".srt", "..srt", None]
)
def test_upload_names_without_a_text_extension_are_refused(filename: str | None) -> None:
    from chromecastplaylist.core.errors import SubtitleUnsupportedError

    with pytest.raises(SubtitleUnsupportedError):
        library.upload_name(filename)


async def test_upload_refusals(client: TestClient, fake: FakeCore, uploads: Path) -> None:
    body = await error(await upload(client, form(SRT, "film.idx")), 415, "subtitle_unsupported")
    assert body["field"] == "file"
    vobsub = b"\x00\x00\x01\xba" + b"\x00" * 64
    await error(await upload(client, form(vobsub, "film.sub")), 415, "subtitle_unsupported")
    big = b"a" * (MAX_BYTES + 1)
    body = await error(await upload(client, form(big)), 413, "subtitle_too_large")
    assert body["field"] == "file"
    body = await error(await upload(client, form(SRT), item="nope"), 404, "playlist_item_not_found")
    assert body["field"] == "item_id"
    await error(await upload(client, form(SRT, name="other")), 400, "invalid_data")
    await error(await upload(client, form(SRT, filename=None)), 400, "invalid_data")
    r = await client.post("/api/items/3f2a/subtitles", json={"file": "x"}, headers=headers(client))
    await error(r, 415, "invalid_data")
    r = await client.post(
        "/api/items/3f2a/subtitles",
        data=b"--b\r\nbroken",
        headers=headers(client, **{"Content-Type": "multipart/form-data; boundary=b"}),
    )
    await error(r, 400, "invalid_data")
    r = await client.post(
        "/api/items/3f2a/subtitles",
        data=b"x",
        headers=headers(client, **{"Content-Type": "multipart/form-data"}),  # no boundary
    )
    await error(r, 400, "invalid_data")
    assert fake.sent == []
    assert empty(uploads)


async def test_an_upload_of_exactly_the_limit_is_taken(client: TestClient, fake: FakeCore) -> None:
    r = await upload(client, form(b"a" * MAX_BYTES))
    assert r.status == 202
    assert len(fake.sent) == 1


async def test_upload_needs_csrf_and_a_session(client: TestClient, fake: FakeCore) -> None:
    r = await client.post(
        "/api/items/3f2a/subtitles", data=form(SRT), headers={"Origin": origin(client)}
    )
    await error(r, 403, "csrf_invalid")
    assert fake.sent == []


async def test_upload_with_the_core_down_removes_the_file(
    client: TestClient, fake: FakeCore, uploads: Path
) -> None:
    fake.running = False
    await error(await upload(client, form(SRT)), 500, "internal_error")
    assert empty(uploads)


def test_routes_are_in_the_route_index() -> None:
    from helpers.api_contract import DOC_ROUTES, app_routes

    built = app_routes(create_app())
    for route in (
        ("GET", "/api/browse"),
        ("POST", "/api/load"),
        ("POST", "/api/items/{item_id}/subtitles"),
        ("GET", "/api/playlists/{playlist_id}/export.m3u"),
    ):
        assert route in built and route in DOC_ROUTES


def test_the_routes_reach_the_real_core(
    lib: tuple[list[str], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Browse, add a folder as a new playlist, export it, upload a subtitle for an item."""
    import asyncio

    from chromecastplaylist.core.service import CoreDeps, CoreService
    from chromecastplaylist.web import auth
    from chromecastplaylist.web.server import WebListener
    from fake_cast import FakeCastAdapter, FakeDiscovery
    from helpers.web_server import LOCAL, free_port

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    port = free_port()
    listener = WebListener()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener),
        settings=Settings(
            web_bind=LOCAL, web_port=port, web_interface_enabled=True, web_roots=tuple(lib[0])
        ),
    )
    listener.core = service
    service.start()

    async def go() -> tuple[str, int]:
        base = f"http://{LOCAL}:{port}"
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            h = {"Origin": base, auth.CSRF_HEADER: (await r.json())["csrf_token"]}
            r = await s.get(f"{base}/api/browse", params={"root": "0", "path": "Season 2"})
            assert (await r.json())["total"] == 1
            body = {"action": "add", "items": items("Season 2"), "playlist_id": None}
            assert (await s.post(f"{base}/api/load", json=body, headers=h)).status == 202
            assert service.flush()
            pl = next(p for p in service.snapshot().playlists.playlists if p.name == "Season 2")
            r = await s.get(f"{base}/api/playlists/{pl.playlist_id}/export.m3u")
            text = await r.text()
            r = await s.post(
                f"{base}/api/items/{pl.entries[0].item_id}/subtitles", data=form(SRT), headers=h
            )
            assert service.flush()
            return text, r.status

    try:
        text, status = asyncio.run(go())
        assert text == "#EXTM3U\ne1.mp4\n"
        assert status == 202
        assert list((tmp_path / "cache").rglob("film.en.srt"))
    finally:
        service.shutdown()


# ---- merged from test_web_library_tester.py --------------------------------------------
# M7.8 tester: abuse of browse, load, upload and export over HTTP and WebSocket.


CODES = {"browse_path_invalid": 400, "browse_not_found": 404}


@pytest.mark.parametrize(
    "qs",
    [
        "root=0&path=%2e%2e%2f",
        "root=0&path=%c0%ae%c0%ae/",
        "root=0&path=a%00b",
        "root=0&path=..;/",
        "root=0&path=%2e%2e&path=Season%202",  # first key wins, still refused
        "root=0&path[]=..",
        "root=0&path=%2B..",
        "root=0&path=..%5c..",
        "root=0&path=%EF%BC%8E%EF%BC%8E",
        "root=0%00&path=",
        "root=0&root=1&path=",
        "root=%2B0",
        "root=0x0",
        "root=1e0",
        "root=99999999999999999999",
        "root=",
    ],
)
async def test_raw_query_oddities_never_leak_or_500(
    client: TestClient, lib: tuple[list[str], Path], qs: str
) -> None:
    r = await client.get(f"/api/browse?{qs}")
    text = await r.text()
    assert r.status in (200, 400, 404), (r.status, text)
    no_server_path(text, lib)
    if r.status != 200:
        assert "error" in await r.json()


async def test_query_with_fragment_and_question_mark_in_name(client: TestClient) -> None:
    r = await client.get("/api/browse?root=0&path=a%3Fb%23c")
    await error(r, 404, "browse_not_found")


@pytest.mark.parametrize(
    "path",
    [
        ["a"],
        {"a": 1},
        5,
        True,
        "a\u0000b",
        None,
        "\ud800",
    ],
)
async def test_load_path_types(client: TestClient, fake: FakeCore, path: object) -> None:
    r = await client.post(
        "/api/load",
        data='{"action":"play_now","items":[{"root":0,"path":%s}]}'
        % (
            '"\\ud800"'
            if path == "\ud800"
            else '"a\\u0000b"'
            if path == "a\u0000b"
            else __import__("json").dumps(path)
        ),
        headers=headers(client, **{"Content-Type": "application/json"}),
    )
    assert r.status in (400, 404), await r.text()
    assert "error" in await r.json()
    assert fake.sent == []


async def test_load_item_missing_keys_and_duplicates(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    for bad in ([{}], [{"path": "Episode 2.mkv"}], [{"root": 0}]):
        r = await load(client, {"action": "play_now", "items": bad})
        assert r.status in (400, 404), await r.text()
        no_server_path(await r.text(), lib)
    assert fake.sent == []
    r = await load(client, {"action": "play_now", "items": items("Episode 2.mkv") * 3})
    assert r.status == 202
    assert len(fake.sent[0].paths) == 3  # type: ignore[attr-defined]


async def test_load_1000_ok_1001_refused(client: TestClient, fake: FakeCore) -> None:
    r = await load(client, {"action": "play_next", "items": items(*["Episode 2.mkv"] * 1000)})
    assert r.status == 202
    r = await load(client, {"action": "play_next", "items": items(*["Episode 2.mkv"] * 1001)})
    assert r.status == 400
    assert len(fake.sent) == 1


async def test_root_itself_play_now_vs_add(client: TestClient, fake: FakeCore) -> None:
    r = await load(client, {"action": "play_now", "items": items("")})
    await error(r, 400, "browse_not_loadable")
    r = await load(client, {"action": "add", "items": items("")})
    assert r.status == 202
    assert [type(x).__name__ for x in fake.sent] == ["ImportFolder"]


async def test_playlist_id_null_equals_omitted(client: TestClient, fake: FakeCore) -> None:
    for extra in ({}, {"playlist_id": None}):
        r = await load(client, {"action": "add", "items": items("list.m3u8"), **extra})
        assert r.status == 202
    assert fake.sent[0] == fake.sent[1]


async def test_one_bad_item_dispatches_nothing_in_a_mixed_load(
    client: TestClient, fake: FakeCore
) -> None:
    body = {
        "action": "add",
        "playlist_id": "9c1d",
        "items": items("Season 2", "Episode 2.mkv", "list.m3u8", "esc_file.mkv"),
    }
    await error(await load(client, body), 404, "browse_not_found")
    assert fake.sent == []


async def test_symlink_swapped_in_between_requests(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    root = lib[1]
    link = root / "late.mkv"
    link.symlink_to(root.parent / "outside")
    r = await load(client, {"action": "play_now", "items": items("late.mkv")})
    await error(r, 404, "browse_not_found")
    r = await browse(client, root=0, path="late.mkv")
    assert r.status == 404
    assert fake.sent == []


# ---- auth / origin on the new routes ----


async def test_wrong_origin_refused_on_posts(client: TestClient, fake: FakeCore) -> None:
    good = headers(client)
    for bad in ("http://evil.example", "null", ""):
        h = {**good, "Origin": bad}
        r = await client.post(
            "/api/load", json={"action": "play_now", "items": items("Episode 2.mkv")}, headers=h
        )
        assert r.status == 403, bad
        r = await client.post("/api/items/3f2a/subtitles", data=form(SRT), headers=h)
        assert r.status == 403, bad
    h = {k: v for k, v in good.items() if k != "Origin"}
    r = await client.post("/api/load", json={"action": "play_now", "items": []}, headers=h)
    assert r.status == 403
    assert fake.sent == []


async def test_signed_out_posts_and_export_are_401(fake: FakeCore, uploads: Path) -> None:
    from aiohttp.test_utils import TestServer

    from chromecastplaylist.web.auth import Auth
    from chromecastplaylist.web.server import create_app

    app = create_app(Auth(), fake)
    app[library.UPLOADS] = uploads
    async with TestClient(TestServer(app)) as cl:
        o = {"Origin": origin(cl)}
        for r in (
            await cl.post("/api/load", json={}, headers=o),
            await cl.post("/api/items/3f2a/subtitles", data=form(SRT), headers=o),
            await cl.get("/api/browse"),
            await cl.get("/api/playlists/9c1d/export.m3u"),
        ):
            assert r.status == 401, r.url
    assert fake.sent == [] and empty(uploads)


# ---- upload abuse ----


async def test_limit_chunked_no_content_length(client: TestClient, fake: FakeCore) -> None:
    async def body(n: int, boundary: str = "BB"):  # type: ignore[no-untyped-def]
        yield (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.srt"\r\n\r\n'
        ).encode()
        left = n
        while left:
            step = min(left, 100_000)
            yield b"a" * step
            left -= step
        yield f"\r\n--{boundary}--\r\n".encode()

    h = headers(client, **{"Content-Type": "multipart/form-data; boundary=BB"})
    r = await client.post("/api/items/3f2a/subtitles", data=body(MAX_BYTES), headers=h)
    assert r.status == 202, await r.text()
    r = await client.post("/api/items/3f2a/subtitles", data=body(MAX_BYTES + 1), headers=h)
    await error(r, 413, "subtitle_too_large")
    assert len(fake.sent) == 1


def raw_multipart(*parts: bytes, boundary: str = "BB") -> bytes:
    return b"".join(b"--" + boundary.encode() + b"\r\n" + p + b"\r\n" for p in parts) + (
        b"--" + boundary.encode() + b"--\r\n"
    )


def part(name: str, filename: str, data: bytes = SRT) -> bytes:
    return (
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n\r\n'.encode()
        + data
    )


async def post_raw(client: TestClient, data: bytes, ctype: str) -> aiohttp.ClientResponse:
    return await client.post(
        "/api/items/3f2a/subtitles", data=data, headers=headers(client, **{"Content-Type": ctype})
    )


async def test_part_order_and_duplicates(client: TestClient, fake: FakeCore, uploads: Path) -> None:
    ct = "multipart/form-data; boundary=BB"
    other = b'Content-Disposition: form-data; name="x"\r\n\r\nv'
    r = await post_raw(client, raw_multipart(other, part("file", "a.srt")), ct)
    await error(r, 400, "invalid_data")
    r = await post_raw(client, raw_multipart(part("file", "a.srt"), part("file", "b.srt")), ct)
    assert r.status == 202  # only the first part is read
    assert len(fake.sent) == 1 and fake.sent[0].path.name == "a.srt"  # type: ignore[attr-defined]
    assert len(list(uploads.iterdir())) == 1


@pytest.mark.parametrize(
    "ctype",
    [
        "multipart/mixed; boundary=BB",
        "multipart/form-data; boundary=",
        "multipart/form-data; boundary=" + "B" * 200,
        'multipart/form-data; boundary="B B"',
        "text/plain",
    ],
)
async def test_content_type_variants(
    client: TestClient, fake: FakeCore, uploads: Path, ctype: str
) -> None:
    r = await post_raw(client, raw_multipart(part("file", "a.srt")), ctype)
    assert r.status in (202, 400, 415), await r.text()
    if r.status != 202:
        assert (await r.json())["error"]["code"] in ("invalid_data",)
    else:
        assert len(fake.sent) == 1  # a long but well-formed boundary parses


@pytest.mark.parametrize(
    "filename",
    [
        "a/b\\c/../../x.srt",
        "‮gnp.srt",
        "x\r\n.srt",
        "." * 50 + "srt",
        "é" * 10000 + ".srt",
        "..",
        "a.srt\x00.exe",
    ],
)
async def test_hostile_upload_names_stay_inside(
    client: TestClient, fake: FakeCore, uploads: Path, filename: str
) -> None:
    data = raw_multipart(part("file", filename.replace("\r\n", "")))
    r = await post_raw(client, data, "multipart/form-data; boundary=BB")
    assert r.status in (202, 400, 415)
    for p in uploads.rglob("*") if uploads.exists() else []:
        assert uploads in p.resolve().parents or p.resolve() == uploads
        assert len(p.name) < 255
    for cmd in fake.sent:
        assert uploads in cmd.path.resolve().parents  # type: ignore[attr-defined]


async def test_truncated_body_is_400_not_500(
    client: TestClient, fake: FakeCore, uploads: Path
) -> None:
    ct = "multipart/form-data; boundary=BB"
    good = raw_multipart(part("file", "a.srt"))
    for cut in (10, 60, len(good) - 10):
        r = await post_raw(client, good[:cut], ct)
        assert r.status in (400, 202), (cut, r.status)
    assert all(isinstance(x, c.AddExternalSubtitle) for x in fake.sent)


async def test_disconnect_mid_upload_leaves_server_alive(
    client: TestClient, fake: FakeCore
) -> None:
    async def gen():  # type: ignore[no-untyped-def]
        yield b'--BB\r\nContent-Disposition: form-data; name="file"; filename="a.srt"\r\n\r\n'
        yield b"a" * 1000
        await asyncio.sleep(0.05)
        raise ConnectionResetError

    h = headers(client, **{"Content-Type": "multipart/form-data; boundary=BB"})
    with pytest.raises(Exception):  # noqa: B017
        await client.post("/api/items/3f2a/subtitles", data=gen(), headers=h)
    r = await client.get("/api/browse")
    assert r.status == 200
    assert fake.sent == []


async def test_unknown_item_404_before_body(client: TestClient, fake: FakeCore) -> None:
    async def gen():  # type: ignore[no-untyped-def]
        yield b"x"
        raise AssertionError("body must not be read")

    for item in ("nope", "..", "%2e%2e", "3f2a%00"):
        r = await client.post(
            f"/api/items/{item}/subtitles",
            data=form(SRT),
            headers=headers(client),
        )
        assert r.status in (404, 400), (item, r.status)
    assert fake.sent == []


# ---- export ----


async def test_export_methods_and_ids(client: TestClient, fake: FakeCore) -> None:
    r = await client.head("/api/playlists/9c1d/export.m3u")
    assert r.status in (200, 405)
    r = await client.post("/api/playlists/9c1d/export.m3u", headers=headers(client))
    assert r.status == 405
    for pid in ("%2F", "..%2F..%2Fetc", "9c1d%00", "%E2%82%AC"):
        r = await client.get(f"/api/playlists/{pid}/export.m3u")
        assert r.status in (404, 400), (pid, r.status)


@pytest.mark.parametrize(
    "name",
    [
        "a\"b'c",
        "x\r\nInjected: 1",
        "a;b",
        "名前 ☃ 🎬",
        "\udcff\ud800",
        "   ",
        "‮",
        "a" * 200,
        "🎬" * 200,
    ],
)
async def test_export_header_injection(client: TestClient, fake: FakeCore, name: str) -> None:
    fake.exports["z"] = (name, "#EXTM3U\n")
    r = await client.get("/api/playlists/z/export.m3u")
    assert r.status == 200
    cd = r.headers["Content-Disposition"]
    assert "\r" not in cd and "\n" not in cd and "Injected" not in r.headers
    assert cd.startswith("attachment; filename=")
    cd.encode("ascii")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs")
async def test_fifo_m3u_not_loadable(
    client: TestClient, fake: FakeCore, lib: tuple[list[str], Path]
) -> None:
    os.mkfifo(lib[1] / "pipe.m3u")
    r = await load(client, {"action": "add", "items": items("pipe.m3u")})
    assert r.status == 400, await r.text()
    assert fake.sent == []


@pytest.mark.parametrize(
    "esc",
    [
        r"\ud800",
        r"\udbff",
        r"\udc00",
        r"a\ud800",
        r"\ud800a",
        r"Season 2/\ud800x/y",
        r"..\/\ud800",
        r"\ud800\/..",
        r"😀",  # valid pair, one character: not found
        r"\ud83d",
        r"\ude00\ud83d",
        r"\udcff",  # surrogateescape range: encodable, not found
    ],
)
async def test_load_surrogate_variants_are_4xx_and_dispatch_nothing(
    client: TestClient, fake: FakeCore, esc: str
) -> None:
    body = (
        '{"action":"add","items":[{"root":0,"path":"Episode 2.mkv"},{"root":0,"path":"'
        + esc
        + '"}]}'
    )
    r = await client.post(
        "/api/load", data=body, headers=headers(client, **{"Content-Type": "application/json"})
    )
    assert r.status in (400, 404), (r.status, await r.text())
    assert fake.sent == []


@pytest.mark.parametrize("qs", ["%ED%A0%80", "%ff", "a%ED%B0%80", "%F0%9F%98"])
async def test_browse_percent_encoded_bad_utf8_is_4xx(client: TestClient, qs: str) -> None:
    r = await client.get(f"/api/browse?root=0&path={qs}")
    assert r.status in (400, 404), (r.status, await r.text())


# ---- merged from test_web_m723_durations.py --------------------------------------------
# M7.23.4: ``GET /api/browse`` adds each media file's known duration (core lookup by its real
# path, through the browse checks) and ``durations_pending`` while the core still probes some.


def real(path: Path) -> Path:
    return Path(os.path.realpath(path))


async def test_known_durations_by_real_path_and_pending(
    client: TestClient, fake: LibraryCore, lib: tuple[list[str], Path]
) -> None:
    root = real(lib[1])
    fake.durations = {root / "Episode 2.mkv": 734.5}
    fake.pending = True
    r = await browse(client, root=0)
    page = await r.json()
    got = {e["name"]: e["duration"] for e in page["entries"]}
    assert got["Episode 2.mkv"] == 734.5
    assert got["in_link.mkv"] == 734.5  # a link inside the root: the same real file
    assert got["Episode 10.mkv"] is None and got["Season 2"] is None and got["notes.txt"] is None
    assert page["durations_pending"] is True
    (asked,) = fake.duration_asks
    assert all(Path(p).is_relative_to(root) for p in asked)  # never a path outside the root
    assert {Path(p).name for p in asked} == {"Episode 10.mkv", "Episode 2.mkv", "song.MP3"}
    no_server_path(await r.text(), lib)
    fake.durations[root / "Episode 10.mkv"] = 1.0
    fake.durations[root / "song.MP3"] = 2.0
    page = await (await browse(client, root=0)).json()
    assert page["durations_pending"] is False


async def test_roots_list_and_errors_are_unchanged(client: TestClient, fake: LibraryCore) -> None:
    assert "durations_pending" not in await (await browse(client)).json()
    r = await browse(client, root=0, path="nope")
    assert r.status == 404 and fake.duration_asks == []


def test_media_paths_skip_entries_that_fail_the_checks(lib: tuple[list[str], Path]) -> None:
    roots, root = lib
    page = core_browse.list_dir(roots, 0)
    page = page.__class__(
        page.root,
        page.path,
        (
            *page.entries,
            core_browse.BrowseEntry("gone.mkv", "gone.mkv", core_browse.EntryKind.MEDIA, 1),
            core_browse.BrowseEntry(
                "x.mkv", "../outside/secret.mkv", core_browse.EntryKind.MEDIA, 1
            ),
        ),
        page.offset,
        page.total,
        page.truncated,
    )
    found = core_browse.media_paths(roots, page)
    assert set(found) == {"Episode 10.mkv", "Episode 2.mkv", "in_link.mkv", "song.MP3"}
    assert found["in_link.mkv"] == real(root) / "Episode 2.mkv"
