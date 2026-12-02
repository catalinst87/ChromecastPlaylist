"""M7.9: track, subtitle and plan routes (``assets/docs/api.md`` 5, 7.8).

Each command route dispatches its ``Command`` to a fake core; the ``GET`` routes return the
snapshot section; the style route sends ``update_settings`` with ``subtitle_style`` only.
"""

import asyncio
import json

import aiohttp
import pytest
from aiohttp.test_utils import TestClient

import helpers.web_api as web_api_helpers
from chromecastplaylist.core import commands as c
from chromecastplaylist.core.events import PlanInfo, Snapshot, Track, TrackKind, TrackState
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.core.subtitle_style import EdgeType, SubtitleStyle
from chromecastplaylist.web import api, auth
from chromecastplaylist.web.server import WebListener
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.web_api import FakeCore, post
from helpers.web_auth import error
from helpers.web_server import LOCAL, free_port

client = web_api_helpers.client  # the fixtures of the M7.5 route tests
fake = web_api_helpers.fake

STYLE = {"font_scale": 1.5, "foreground_color": "#FFFF00FF", "edge_type": "OUTLINE"}


# ---- M7.9.1: track commands ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "command"),
    [
        ("/api/tracks/audio", {"track_id": "a:1"}, c.SelectAudio("a:1")),
        ("/api/tracks/subtitle", {"track_id": "s:3"}, c.SelectSubtitle("s:3")),
        ("/api/tracks/subtitle", {"track_id": "x:0"}, c.SelectSubtitle("x:0")),
        ("/api/tracks/subtitle", {"track_id": None}, c.SelectSubtitle(None)),
        ("/api/tracks/subtitle-delay", {"delay_ms": 250}, c.SetSubtitleDelay(250)),
        ("/api/tracks/subtitle-delay", {"delay_ms": -600000}, c.SetSubtitleDelay(-600000)),
        ("/api/tracks/subtitle-delay", {"delay_ms": 0}, c.SetSubtitleDelay(0)),
        (
            "/api/tracks/subtitle-style",
            {"subtitle_style": STYLE},
            c.UpdateSettings(subtitle_style=SubtitleStyle(1.5, "#FFFF00FF", EdgeType.OUTLINE)),
        ),
        # only subtitle_style is read: other settings in the body are ignored, never sent
        (
            "/api/tracks/subtitle-style",
            {"subtitle_style": {}, "ffmpeg_path": "/bin/sh", "web_roots": ["/"], "web_pin": "1"},
            c.UpdateSettings(subtitle_style=SubtitleStyle()),
        ),
    ],
)
async def test_track_route_dispatches_its_command(
    client: TestClient, fake: FakeCore, path: str, body: object, command: c.Command
) -> None:
    r = await post(client, path, body)
    assert r.status == 202, await r.text()
    assert await r.json() == {"ok": True}
    assert fake.sent == [command]


@pytest.mark.parametrize(
    ("path", "body", "field"),
    [
        ("/api/tracks/audio", {}, "track_id"),
        ("/api/tracks/audio", {"track_id": ""}, "track_id"),
        ("/api/tracks/audio", {"track_id": None}, "track_id"),
        ("/api/tracks/audio", {"track_id": 1}, "track_id"),
        ("/api/tracks/subtitle", {}, "track_id"),  # off is an explicit null
        ("/api/tracks/subtitle", {"track_id": ""}, "track_id"),
        ("/api/tracks/subtitle", {"track_id": False}, "track_id"),
        ("/api/tracks/subtitle-delay", {}, "delay_ms"),
        ("/api/tracks/subtitle-delay", {"delay_ms": 600001}, "delay_ms"),
        ("/api/tracks/subtitle-delay", {"delay_ms": 1.5}, "delay_ms"),
        ("/api/tracks/subtitle-delay", {"delay_ms": True}, "delay_ms"),
        ("/api/tracks/subtitle-delay", {"delay_ms": "100"}, "delay_ms"),
        ("/api/tracks/subtitle-style", {}, "subtitle_style"),
        ("/api/tracks/subtitle-style", {"subtitle_style": None}, "subtitle_style"),
        ("/api/tracks/subtitle-style", {"subtitle_style": []}, "subtitle_style"),
        ("/api/tracks/subtitle-style", {"subtitle_style": {"font_scale": 9}}, "subtitle_style"),
        (
            "/api/tracks/subtitle-style",
            {"subtitle_style": {"font_scale": True}},
            "subtitle_style",
        ),
        (
            "/api/tracks/subtitle-style",
            {"subtitle_style": {"foreground_color": "red"}},
            "subtitle_style",
        ),
        (
            "/api/tracks/subtitle-style",
            {"subtitle_style": {"edge_type": "GLOW"}},
            "subtitle_style",
        ),
    ],
)
async def test_bad_track_input_is_invalid_data_and_sends_nothing(
    client: TestClient, fake: FakeCore, path: str, body: object, field: str
) -> None:
    r = await post(client, path, body)
    assert (await error(r, 400, "invalid_data"))["field"] == field
    assert fake.sent == []


@pytest.mark.parametrize("path", ["/api/tracks/subtitle", "/api/tracks/subtitle-style"])
async def test_track_routes_check_body_type_and_csrf(
    client: TestClient, fake: FakeCore, path: str
) -> None:
    r = await post(client, path, data=b"x", headers={"Content-Type": "text/plain"})
    assert r.status == 415
    r = await post(client, path, data=b"[1]", headers={"Content-Type": "application/json"})
    assert r.status == 400
    r = await client.post(path, json={"track_id": None}, headers={"Origin": "x"})
    assert r.status == 403
    assert fake.sent == []


async def test_a_stopped_core_refuses_the_style(client: TestClient, fake: FakeCore) -> None:
    fake.running = False
    r = await post(client, "/api/tracks/subtitle-style", {"subtitle_style": STYLE})
    await error(r, 500, "internal_error")


def test_track_command_routes_are_in_the_route_index() -> None:
    from helpers.api_contract import DOC_ROUTES

    tracks = {("POST", p) for p in api.COMMAND_ROUTES if p.startswith("/api/tracks/")}
    tracks.add(("POST", "/api/tracks/subtitle-style"))
    assert {(m, p) for m, p in DOC_ROUTES if p.startswith("/api/tracks/")} == tracks


# ---- M7.9.1 / M7.9.2: GET sections -------------------------------------------------------------


async def test_tracks_and_plan_are_their_sections(client: TestClient, fake: FakeCore) -> None:
    r = await client.get("/api/plan")
    assert r.status == 200 and await r.json() is None
    empty = await (await client.get("/api/tracks")).json()
    assert empty == {"available": [], "audio_id": None, "subtitle_id": None, "subtitle_delay_ms": 0}

    plan = PlayPlan(
        PlayMode.AUDIO_TRANSCODE, "mp4", 0, 1, audio_codec="aac", reasons=("audio_dts",)
    )
    fake.state = Snapshot(
        tracks=TrackState(
            (
                Track("a:1", TrackKind.AUDIO, "dts", "en", channels=6),
                Track("s:2", TrackKind.SUBTITLE, "subrip"),
            ),
            audio_id="a:1",
            subtitle_id="s:2",
            subtitle_delay_ms=-300,
        ),
        plan=PlanInfo.of(plan, ["ffmpeg", "-i", "/media/films/a.mkv", "out.mp4"]),
    )
    for path, key in (("/api/tracks", "tracks"), ("/api/plan", "plan")):
        r = await client.get(path)
        assert r.status == 200
        body = await r.json()
        assert body == fake.state.to_dict()[key]
        assert "v" not in body and "type" not in body
        assert r.headers["Cache-Control"] == "no-store"
    info = await (await client.get("/api/plan")).json()
    assert info["reasons"] == list(plan.explain()) and info["reasons"]
    assert info["plan"]["mode"] == "audio_transcode"
    assert "/media" not in info["command"] and "a.mkv" in info["command"]


async def test_get_sections_need_a_session(client: TestClient) -> None:
    client.session.cookie_jar.clear()
    for path in ("/api/tracks", "/api/plan"):
        r = await client.get(path)
        assert r.status == 401


# ---- the routes reach the real core ------------------------------------------------------------


def test_track_routes_reach_the_real_core() -> None:
    port = free_port()
    listener = WebListener()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    listener.core = service
    service.start()

    async def go() -> tuple[object, list[str], object]:
        base = f"http://{LOCAL}:{port}"
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            h = {"Origin": base, auth.CSRF_HEADER: (await r.json())["csrf_token"]}
            r = await s.post(
                f"{base}/api/tracks/subtitle-style", json={"subtitle_style": STYLE}, headers=h
            )
            assert r.status == 202
            r = await s.post(f"{base}/api/tracks/audio", json={"track_id": "a:1"}, headers=h)
            assert r.status == 202  # nothing loaded: the core answers with an error event
            assert service.flush()
            state = await (await s.get(f"{base}/api/state")).json()
            plan = await (await s.get(f"{base}/api/plan")).json()
            tracks = await (await s.get(f"{base}/api/tracks")).json()
            return state["settings"]["subtitle_style"], tracks["available"], plan

    try:
        style, available, plan = asyncio.run(go())
    finally:
        service.shutdown()
    assert style == SubtitleStyle(1.5, "#FFFF00FF", EdgeType.OUTLINE).to_dict()
    assert available == [] and plan is None


# ---- merged from test_web_api_tracks_break.py ------------------------------------------
# M7.9 tester: attempts to break the track routes (smuggling, raw bodies, methods, limits).


JSON = {"Content-Type": "application/json"}


async def _raw(client: TestClient, path: str, data: bytes) -> object:
    return await post(client, path, data=data, headers=JSON)


@pytest.mark.parametrize(
    "style",
    [
        {"ffmpeg_path": "/bin/sh", "web_pin": "1", "web_roots": ["/"]},
        {"settings": {"ffmpeg_path": "/bin/sh"}, "subtitle_style": {"font_scale": 1.0}},
    ],
)
async def test_style_with_foreign_keys_never_sends_other_settings(
    client: TestClient, fake: FakeCore, style: dict[str, object]
) -> None:
    r = await post(client, "/api/tracks/subtitle-style", {"subtitle_style": style})
    for cmd in fake.sent:
        assert isinstance(cmd, c.UpdateSettings)
        set_keys = {k for k, v in cmd.to_dict().items() if v is not None} - {"v", "type"}
        assert set_keys == {"subtitle_style"}
        assert cmd.subtitle_style == SubtitleStyle() or r.status == 400
    assert r.status in (202, 400)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"subtitle_style": {"font_scale": NaN}}',
        b'{"subtitle_style": {"font_scale": Infinity}}',
        b'{"subtitle_style": {"font_scale": 1e999}}',
        b'{"subtitle_style": {"font_scale": 99999999999999999999999}}',
        b'{"subtitle_style": {"font_family": "\\ud800"}}',
        b"{" * 5000,
        b'{"subtitle_style": ' + b"[" * 5000 + b"]" * 5000 + b"}",
    ],
)
async def test_hostile_style_bodies_are_400_not_500(
    client: TestClient, fake: FakeCore, raw: bytes
) -> None:
    r = await _raw(client, "/api/tracks/subtitle-style", raw)  # type: ignore[misc]
    assert r.status in (202, 400), (r.status, await r.text())  # type: ignore[attr-defined]
    for cmd in fake.sent:
        assert isinstance(cmd, c.UpdateSettings)
        json.dumps(cmd.to_dict(), allow_nan=False)


async def test_duplicate_keys_last_wins_but_only_style_is_read(
    client: TestClient, fake: FakeCore
) -> None:
    raw = b'{"web_pin": "1", "subtitle_style": {"font_scale": 2.0}, "subtitle_style": {}}'
    r = await _raw(client, "/api/tracks/subtitle-style", raw)
    assert r.status == 202  # type: ignore[attr-defined]
    assert fake.sent == [c.UpdateSettings(subtitle_style=SubtitleStyle())]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/tracks/audio", {"track_id": ["a:1"]}),
        ("/api/tracks/audio", {"track_id": {"a": 1}}),
        ("/api/tracks/subtitle", {"track_id": ["s:1"]}),
        ("/api/tracks/subtitle-delay", {"delay_ms": [1]}),
        ("/api/tracks/subtitle-delay", {"delay_ms": -600001}),
        ("/api/tracks/subtitle-delay", {"delay_ms": 1e3}),
        ("/api/tracks/subtitle-delay", {"delay_ms": 10**30}),
        ("/api/tracks/subtitle-delay", {"delay_ms": None}),
    ],
)
async def test_bad_shapes_rejected(
    client: TestClient, fake: FakeCore, path: str, body: object
) -> None:
    r = await post(client, path, body)
    assert r.status == 400, await r.text()
    assert fake.sent == []


async def test_delay_limits_and_negative_zero(client: TestClient, fake: FakeCore) -> None:
    for raw in (b'{"delay_ms": -0}', b'{"delay_ms": 600000}'):
        assert (await _raw(client, "/api/tracks/subtitle-delay", raw)).status == 202  # type: ignore[attr-defined]
    assert fake.sent == [c.SetSubtitleDelay(0), c.SetSubtitleDelay(600000)]


@pytest.mark.parametrize("track_id", ["a:" + "9" * 100000, "a:\u00e9\u4e2d", "\ud800"])
async def test_odd_track_ids_never_500(client: TestClient, fake: FakeCore, track_id: str) -> None:
    raw = json.dumps({"track_id": track_id}).encode()
    r = await _raw(client, "/api/tracks/audio", raw)
    assert r.status in (202, 400)  # type: ignore[attr-defined]


async def test_body_over_1mib_rejected(client: TestClient, fake: FakeCore) -> None:
    raw = b'{"track_id": "' + b"a" * (1024 * 1024 + 10) + b'"}'
    r = await _raw(client, "/api/tracks/audio", raw)
    assert r.status in (400, 413)  # type: ignore[attr-defined]
    assert fake.sent == []


async def test_body_key_does_not_fill_pathless_route(client: TestClient, fake: FakeCore) -> None:
    r = await post(client, "/api/tracks/audio", {"track_id": "a:1", "item_id": "i"})
    assert r.status == 202 and fake.sent == [c.SelectAudio("a:1")]


@pytest.mark.parametrize(
    "path",
    [
        "/api/tracks/audio",
        "/api/tracks/subtitle",
        "/api/tracks/subtitle-delay",
        "/api/tracks/subtitle-style",
    ],
)
async def test_wrong_methods_405_and_no_origin_403(
    client: TestClient, fake: FakeCore, path: str
) -> None:
    for method in ("get", "put", "patch", "delete"):
        assert (await getattr(client, method)(path)).status in (405, 403)
    r = await client.post(path, json={}, headers={"Origin": "http://evil.example"})
    assert r.status == 403
    client.session.cookie_jar.clear()
    assert (await client.post(path, json={})).status in (401, 403)
    assert fake.sent == []
