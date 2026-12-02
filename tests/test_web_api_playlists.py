"""M7.7: playlist and queue routes (``assets/docs/api.md`` sections 4 to 7).

Each route dispatches its ``Command`` to a fake core; a path parameter fills the field of the
same name and may not also come in the body; bad input gives a typed error and sends nothing.
"""

import asyncio
import json

import aiohttp
import pytest
from aiohttp.test_utils import TestClient

import helpers.web_api as web_api_helpers
from chromecastplaylist.core import commands as c
from chromecastplaylist.core.events import PlaylistInfo, PlaylistsState, QueueEntry, Snapshot
from chromecastplaylist.core.playlists import RepeatMode, SortKey
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web import api, auth, ws
from chromecastplaylist.web.server import WebListener
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.web_api import FakeCore, headers, post
from helpers.web_auth import error
from helpers.web_server import LOCAL, free_port

client = web_api_helpers.client  # the fixtures of the M7.5 route tests
fake = web_api_helpers.fake

P = "/api/playlists/9c1d"


@pytest.mark.parametrize(
    ("method", "path", "body", "command"),
    [
        ("POST", "/api/playlists", {"name": "Films"}, c.CreatePlaylist("Films")),
        ("PATCH", P, {"name": "Series"}, c.RenamePlaylist("9c1d", "Series")),
        ("DELETE", P, None, c.DeletePlaylist("9c1d")),
        ("DELETE", P, {}, c.DeletePlaylist("9c1d")),
        (
            "POST",
            f"{P}/items/move",
            {"item_ids": ["a", "b"], "before": "c"},
            c.MoveItems(("a", "b"), "c", "9c1d"),
        ),
        ("POST", f"{P}/items/move", {"item_ids": ["a"]}, c.MoveItems(("a",), None, "9c1d")),
        (
            "POST",
            f"{P}/items/move",
            {"item_ids": ["a"], "before": None},
            c.MoveItems(("a",), None, "9c1d"),
        ),
        ("POST", f"{P}/items/remove", {"item_ids": ["a"]}, c.RemoveItems(("a",), "9c1d")),
        ("POST", f"{P}/sort", {"key": "duration"}, c.SortPlaylist(SortKey.DURATION, "9c1d")),
        ("POST", f"{P}/dedupe", None, c.DedupePlaylist("9c1d")),
        ("POST", f"{P}/remove-watched", None, c.RemoveWatched("9c1d")),
        ("POST", f"{P}/shuffle", {"enabled": True}, c.SetShuffle(True, "9c1d")),
        ("POST", f"{P}/shuffle", {"enabled": False}, c.SetShuffle(False, "9c1d")),
        ("POST", f"{P}/repeat", {"mode": "one"}, c.SetRepeat(RepeatMode.ONE, "9c1d")),
        ("POST", f"{P}/repeat", {"mode": "all"}, c.SetRepeat(RepeatMode.ALL, "9c1d")),
        ("POST", "/api/items/3f2a/play", None, c.PlayItem("3f2a")),
        ("POST", "/api/items/3f2a/play", {"resume": True}, c.PlayItem("3f2a", resume=True)),
        # a percent-encoded id reaches the core decoded, as one opaque string
        ("POST", "/api/items/a%20b%2Fc/play", None, c.PlayItem("a b/c")),
    ],
)
async def test_route_dispatches_its_command(
    client: TestClient, fake: FakeCore, method: str, path: str, body: object, command: c.Command
) -> None:
    kw = {} if body is None else {"json": body}
    r = await client.request(method, path, headers=headers(client), **kw)
    assert r.status == 202, await r.text()
    assert await r.json() == {"ok": True}
    assert fake.sent == [command]


def test_the_m77_routes_match_the_route_index() -> None:
    from helpers.api_contract import ROUTES

    built = {("POST", p) for p in api.COMMAND_ROUTES} | set(api.OTHER_COMMAND_ROUTES)
    documented = {(r["Method"], r["Path"].strip("`")) for r in ROUTES if r["Step"] == "M7.7"}
    assert documented - {("GET", "/api/playlists")} <= built
    assert {(m, p) for m, p in built if "playlist" in p or "/items/" in p} == documented - {
        ("GET", "/api/playlists")
    }


@pytest.mark.parametrize(
    ("method", "path", "body", "code", "field"),
    [
        ("POST", "/api/playlists", {}, "invalid_data", "name"),
        ("POST", "/api/playlists", {"name": "  "}, "playlist_name_invalid", "name"),
        ("POST", "/api/playlists", {"name": "x" * 201}, "playlist_name_invalid", "name"),
        ("POST", "/api/playlists", {"name": 3}, "invalid_data", "name"),
        ("PATCH", P, {}, "invalid_data", "name"),
        # a field the path sets cannot come in the body too (api.md 4)
        ("PATCH", P, {"name": "x", "playlist_id": "other"}, "invalid_data", "playlist_id"),
        ("DELETE", P, {"playlist_id": "9c1d"}, "invalid_data", "playlist_id"),
        (
            "POST",
            f"{P}/items/move",
            {"item_ids": ["a"], "playlist_id": None},
            "invalid_data",
            "playlist_id",
        ),
        ("POST", f"{P}/dedupe", {"playlist_id": None}, "invalid_data", "playlist_id"),
        ("POST", "/api/items/3f2a/play", {"item_id": "3f2a"}, "invalid_data", "item_id"),
        ("POST", f"{P}/items/move", {}, "invalid_data", "item_ids"),
        ("POST", f"{P}/items/move", {"item_ids": []}, "invalid_data", "item_ids"),
        ("POST", f"{P}/items/move", {"item_ids": ["a", "a"]}, "invalid_data", "item_ids"),
        ("POST", f"{P}/items/move", {"item_ids": [""]}, "invalid_data", "item_ids"),
        ("POST", f"{P}/items/move", {"item_ids": "a"}, "invalid_data", "item_ids"),
        ("POST", f"{P}/items/move", {"item_ids": ["a"], "before": "a"}, "invalid_data", "before"),
        ("POST", f"{P}/items/move", {"item_ids": ["a"], "before": ""}, "invalid_data", "before"),
        ("POST", f"{P}/items/remove", {"item_ids": [1]}, "invalid_data", "item_ids"),
        ("POST", f"{P}/sort", {}, "invalid_data", "key"),
        ("POST", f"{P}/sort", {"key": "size"}, "invalid_data", "key"),
        ("POST", f"{P}/shuffle", {}, "invalid_data", "enabled"),
        ("POST", f"{P}/shuffle", {"enabled": 1}, "invalid_data", "enabled"),
        ("POST", f"{P}/repeat", {"mode": "ALL"}, "invalid_data", "mode"),
        ("POST", f"{P}/repeat", {"mode": None}, "invalid_data", "mode"),
        ("POST", "/api/items/3f2a/play", {"resume": "yes"}, "invalid_data", "resume"),
        ("POST", f"{P}/sort", ["title"], "invalid_data", None),
    ],
)
async def test_bad_input_gives_a_typed_error_and_sends_nothing(
    client: TestClient,
    fake: FakeCore,
    method: str,
    path: str,
    body: object,
    code: str,
    field: str | None,
) -> None:
    r = await client.request(method, path, json=body, headers=headers(client))
    assert (await error(r, 400, code))["field"] == field
    assert fake.sent == []


async def test_writes_need_csrf_and_a_session(client: TestClient, fake: FakeCore) -> None:
    r = await client.delete(P, headers={"Origin": headers(client)["Origin"]})
    await error(r, 403, "csrf_invalid")
    client.session.cookie_jar.clear()
    await error(await client.get("/api/playlists"), 401, "not_signed_in")
    await error(await post(client, "/api/items/3f2a/play"), 401, "not_signed_in")
    assert fake.sent == []


async def test_a_wrong_method_is_method_not_allowed(client: TestClient, fake: FakeCore) -> None:
    r = await post(client, P, {"name": "x"})
    await error(r, 405, "method_not_allowed")
    assert {"PATCH", "DELETE"} <= set(r.headers["Allow"].split(","))
    await error(await client.get(f"{P}/sort"), 405, "method_not_allowed")
    await error(await client.get("/api/items/3f2a/play"), 405, "method_not_allowed")
    await error(await post(client, "/api/playlists/9c1d/items"), 404, "route_not_found")
    await error(await post(client, "/api/items//play"), 404, "route_not_found")
    assert fake.sent == []


async def test_playlists_list_is_the_playlists_section(client: TestClient, fake: FakeCore) -> None:
    info = PlaylistInfo("9c1d", "Films", (QueueEntry("3f2a", "Film \udcff"),), RepeatMode.ALL)
    fake.state = Snapshot(playlists=PlaylistsState((info,), "9c1d"))
    r = await client.get("/api/playlists")
    assert r.status == 200
    body = await r.json()
    assert body["active_id"] == "9c1d"
    assert body["playlists"][0]["repeat"] == "all"
    assert body["playlists"][0]["entries"][0]["title"] == "Film �"  # surrogate-safe
    assert "v" not in body and "type" not in body
    assert r.headers["Cache-Control"] == "no-store"


def test_playlist_routes_reach_the_real_core() -> None:
    port = free_port()
    listener = WebListener()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    listener.core = service
    service.start()

    async def go() -> list[tuple[str, str, bool]]:
        base = f"http://{LOCAL}:{port}"
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            h = {"Origin": base, auth.CSRF_HEADER: (await r.json())["csrf_token"]}
            assert (await s.post(f"{base}/api/playlists", json={"name": "A"}, headers=h)).ok
            assert service.flush()
            lists = (await (await s.get(f"{base}/api/playlists")).json())["playlists"]
            pid = next(p["playlist_id"] for p in lists if p["name"] == "A")
            r = await s.patch(f"{base}/api/playlists/{pid}", json={"name": "B"}, headers=h)
            assert r.status == 202
            r = await s.post(
                f"{base}/api/playlists/{pid}/shuffle", json={"enabled": True}, headers=h
            )
            assert r.status == 202
            r = await s.post(f"{base}/api/playlists/{pid}/repeat", json={"mode": "one"}, headers=h)
            assert r.status == 202
            assert service.flush()
            lists = (await (await s.get(f"{base}/api/playlists")).json())["playlists"]
            return [
                (p["name"], p["repeat"], p["shuffle"]) for p in lists if p["playlist_id"] == pid
            ]

    try:
        assert asyncio.run(go()) == [("B", "one", True)]
    finally:
        service.shutdown()


@pytest.mark.parametrize(
    ("frame", "command"),
    [
        (
            '{"v": 1, "type": "move_items", "item_ids": ["a"], "playlist_id": null}',
            c.MoveItems(("a",)),
        ),
        ('{"v": 1, "type": "set_repeat", "mode": "all"}', c.SetRepeat(RepeatMode.ALL)),
        ('{"v": 1, "type": "delete_playlist", "playlist_id": "9c1d"}', c.DeletePlaylist("9c1d")),
        (
            '{"v": 1, "type": "play_item", "item_id": "3f2a", "resume": true}',
            c.PlayItem("3f2a", resume=True),
        ),
    ],
)
def test_the_socket_sends_the_same_commands(frame: str, command: c.Command) -> None:
    """Over the WebSocket a null ``playlist_id`` still means the active playlist (api.md 5)."""
    core = FakeCore()
    assert ws.answer(core, frame) == [ws.reply(None)]
    assert core.sent == [command]


# ---- merged from test_web_api_playlists_tester.py --------------------------------------
# M7.7 tester: break the playlist routes (odd ids, origin/csrf on every write, 202 + socket error).


WRITES = [
    ("POST", "/api/playlists", {"name": "x"}),
    ("PATCH", P, {"name": "x"}),
    ("DELETE", P, None),
    ("POST", f"{P}/items/move", {"item_ids": ["a"]}),
    ("POST", f"{P}/items/remove", {"item_ids": ["a"]}),
    ("POST", f"{P}/sort", {"key": "title"}),
    ("POST", f"{P}/dedupe", None),
    ("POST", f"{P}/remove-watched", None),
    ("POST", f"{P}/shuffle", {"enabled": True}),
    ("POST", f"{P}/repeat", {"mode": "off"}),
    ("POST", "/api/items/3f2a/play", None),
]


@pytest.mark.parametrize(("method", "path", "body"), WRITES)
async def test_every_write_needs_origin_csrf_and_session(
    client: TestClient, fake: FakeCore, method: str, path: str, body: object
) -> None:
    kw = {} if body is None else {"json": body}
    good = headers(client)
    r = await client.request(method, path, headers={**good, "Origin": "http://evil.example"}, **kw)
    assert r.status == 403
    r = await client.request(
        method, path, headers={k: v for k, v in good.items() if k != "Origin"}, **kw
    )
    assert r.status == 403
    r = await client.request(method, path, headers={**good, auth.CSRF_HEADER: "nope"}, **kw)
    await error(r, 403, "csrf_invalid")
    r = await client.request(method, path, headers={"Origin": good["Origin"]}, **kw)
    await error(r, 403, "csrf_invalid")
    client.session.cookie_jar.clear()
    r = await client.request(method, path, headers=good, **kw)
    assert r.status == 401
    assert fake.sent == []


@pytest.mark.parametrize(
    "pid",
    [
        "%00",
        "%ff",
        "%2e%2e",
        "..",
        "%E2%82%AC",
        "x" * 5000,
        "a%20b",
        "%ED%A0%80",
        "%F0%9F%98%80",
        "a;b",
        "a%3Fb%23c",
    ],
)
async def test_odd_ids_reach_the_core_or_get_a_typed_error(
    client: TestClient, fake: FakeCore, pid: str
) -> None:
    r = await post(client, f"/api/playlists/{pid}/dedupe")
    assert r.status in (202, 400, 404), await r.text()
    if r.status != 202:
        assert (await r.json())["error"]["code"] in ("invalid_data", "route_not_found")
    r = await post(client, f"/api/items/{pid}/play")
    assert r.status in (202, 400, 404), await r.text()
    r = await client.delete(f"/api/playlists/{pid}", headers=headers(client))
    assert r.status in (202, 400, 404), await r.text()
    for cmd in fake.sent:  # whatever arrived is a valid non-empty string
        assert isinstance(cmd, c.Command)


async def test_slash_and_empty_ids(client: TestClient, fake: FakeCore) -> None:
    await error(await post(client, "/api/playlists//dedupe"), 404, "route_not_found")
    await error(await post(client, "/api/playlists/a/b/dedupe"), 404, "route_not_found")
    r = await post(client, "/api/playlists/a%2Fb/dedupe")
    assert r.status == 202 and fake.sent == [c.DedupePlaylist("a/b")]


@pytest.mark.parametrize("val", ["x", None, 0, [], {}, False])
async def test_body_playlist_id_of_any_type_clashes(
    client: TestClient, fake: FakeCore, val: object
) -> None:
    r = await post(client, f"{P}/shuffle", {"enabled": True, "playlist_id": val})
    assert (await error(r, 400, "invalid_data"))["field"] == "playlist_id"
    r = await post(client, "/api/items/a/play", {"item_id": val})
    assert (await error(r, 400, "invalid_data"))["field"] == "item_id"
    assert fake.sent == []


async def test_v_and_type_keys_ignored_and_unknown_keys(client: TestClient, fake: FakeCore) -> None:
    r = await post(client, f"{P}/dedupe", {"v": 1, "type": "stop"})
    assert r.status == 202 and fake.sent == [c.DedupePlaylist("9c1d")]
    r = await post(client, f"{P}/dedupe", {"bogus": 1})
    assert r.status in (202, 400)


async def test_delete_variants(client: TestClient, fake: FakeCore) -> None:
    h = headers(client)
    r = await client.delete(P, data=b"not json", headers={**h, "Content-Type": "text/plain"})
    await error(r, 415, "invalid_data")
    r = await client.delete(
        P, data=b"x" * (1 << 21), headers={**h, "Content-Type": "application/json"}
    )
    assert r.status == 413
    r = await client.delete(P + "/", headers=h)
    await error(r, 404, "route_not_found")
    assert fake.sent == []


async def test_methods(client: TestClient, fake: FakeCore) -> None:
    h = headers(client)
    for m in ("PUT", "GET", "POST"):
        r = await client.request(m, P, headers=h)
        await error(r, 405, "method_not_allowed")
        assert "PATCH" in r.headers["Allow"] and "DELETE" in r.headers["Allow"]
    for m in ("GET", "PUT", "DELETE", "PATCH"):
        r = await client.request(m, f"{P}/items/move", headers=h)
        await error(r, 405, "method_not_allowed")
    r = await client.head("/api/playlists")
    assert r.status == 200
    r = await client.post("/api/playlists", headers=h, json={"name": "x"})
    assert r.status == 202
    assert fake.sent == [c.CreatePlaylist("x")]


async def test_edge_values(client: TestClient, fake: FakeCore) -> None:
    for body in (
        {"item_ids": ["a"], "before": "a"},
        {"item_ids": ["a", "a"]},
        {"item_ids": []},
        {"item_ids": "ab"},
        {"item_ids": [None]},
        {"item_ids": [["a"]]},
        {"item_ids": ["a"], "before": 5},
    ):
        r = await post(client, f"{P}/items/move", body)
        assert r.status == 400, body
    ok = await post(client, f"{P}/items/move", {"item_ids": ["é", "x" * 3000], "before": "zz"})
    assert ok.status == 202
    r = await post(client, "/api/playlists", {"name": "\ud800"})  # lone surrogate through JSON
    assert r.status in (202, 400)
    r = await post(client, "/api/playlists", {"name": "x" * 200})
    assert r.status == 202
    r = await post(client, "/api/playlists", {"name": " x "})
    assert r.status in (202, 400)


async def test_playlists_get_with_non_utf8_name(client: TestClient, fake: FakeCore) -> None:
    info = PlaylistInfo(
        "9\udcff", "N\udcffame", (QueueEntry("i\udcfe", "t\ud800"),), RepeatMode.OFF
    )
    fake.state = Snapshot(playlists=PlaylistsState((info,), "9\udcff"))
    r = await client.get("/api/playlists")
    assert r.status == 200
    json.loads(await r.text())
    r = await client.get("/api/state")
    assert r.status == 200
    json.loads(await r.text())


async def test_unknown_ids_give_202_and_a_socket_error_event() -> None:
    port = free_port()
    listener = WebListener()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    listener.core = service
    service.start()

    async def codes(ws: aiohttp.ClientWebSocketResponse, n: int) -> list[str]:
        got: list[str] = []
        async with asyncio.timeout(10):
            while len(got) < n:
                m = json.loads((await ws.receive()).data)
                if m.get("type") == "error":
                    got.append(m["code"])
        return got

    async def go() -> None:
        base = f"http://{LOCAL}:{port}"
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            h = {"Origin": base, auth.CSRF_HEADER: (await r.json())["csrf_token"]}
            async with s.ws_connect(f"{base}/api/ws", headers={"Origin": base}) as ws:
                for method, path, body in [
                    ("PATCH", "/api/playlists/nope", {"name": "x"}),
                    ("DELETE", "/api/playlists/nope", None),
                    ("POST", "/api/playlists/nope/dedupe", None),
                    ("POST", "/api/playlists/nope/items/remove", {"item_ids": ["a"]}),
                    ("POST", "/api/items/nope/play", None),
                ]:
                    kw = {} if body is None else {"json": body}
                    r = await s.request(method, f"{base}{path}", headers=h, **kw)
                    assert r.status == 202, (method, path)
                got = await codes(ws, 5)
                assert set(got) <= {"playlist_not_found", "playlist_item_not_found"}, got
                # same commands over the socket
                for frame in (
                    {"v": 1, "type": "delete_playlist", "playlist_id": "nope"},
                    {"v": 1, "type": "play_item", "item_id": "nope"},
                    {"v": 1, "type": "move_items", "item_ids": ["a"], "playlist_id": "nope"},
                ):
                    await ws.send_str(json.dumps(frame))
                got = await codes(ws, 3)
                assert set(got) <= {"playlist_not_found", "playlist_item_not_found"}, got

    try:
        await go()
    finally:
        service.shutdown()
