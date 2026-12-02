"""M7.10: ``GET`` and ``PATCH /api/settings`` (``assets/docs/api.md`` 7.7).

``GET`` gives the web view and the allow-list; ``PATCH`` refuses any key outside it with
``setting_not_allowed``, checks types and values, then sends one ``update_settings``.
"""

import asyncio
import dataclasses
import json
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestClient

import helpers.web_api as web_api_helpers
from chromecastplaylist import __version__
from chromecastplaylist.core import commands as c
from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import OnQuit, Settings
from chromecastplaylist.core.subtitle_style import SubtitleStyle
from chromecastplaylist.web import api, auth
from chromecastplaylist.web.server import WebListener
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.web_api import FakeCore, headers
from helpers.web_auth import error
from helpers.web_server import LOCAL, free_port

client = web_api_helpers.client
fake = web_api_helpers.fake

SERVER_PATH = "/home/someone/bin/ffmpeg"


async def patch(client: TestClient, body: object, **kw: Any) -> Any:
    if body is not None:
        kw["json"] = body
    return await client.patch(
        "/api/settings", headers=headers(client, **kw.pop("headers", {})), **kw
    )


# ---- M7.10.1: GET -----------------------------------------------------------------------------


async def test_get_gives_the_web_view_and_the_allow_list(
    client: TestClient, fake: FakeCore
) -> None:
    fake.state = Snapshot(settings=Settings(ffmpeg_path=SERVER_PATH, web_roots=("/srv/media",)))
    r = await client.get("/api/settings")
    assert r.status == 200
    assert r.headers["Cache-Control"] == "no-store"
    body = await r.json()
    assert body["editable"] == list(api.EDITABLE)
    assert body["version"] == __version__  # Settings > About (M7.15, M11.28)
    full = fake.state.to_dict()["settings"]
    assert body["settings"] == {k: v for k, v in full.items() if k not in api.HIDDEN_SETTINGS}
    text = await r.text()
    for hidden in (*api.HIDDEN_SETTINGS, "web_pin", SERVER_PATH, "/srv/media"):
        assert hidden not in text


async def test_get_needs_a_session(client: TestClient) -> None:
    client.session.cookie_jar.clear()
    await error(await client.get("/api/settings"), 401, "not_signed_in")


# ---- M7.10.1: PATCH ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "command"),
    [
        ({}, c.UpdateSettings()),
        ({"resume_on_play": False}, c.UpdateSettings(resume_on_play=False)),
        (
            {
                "on_quit": "leave_playing",
                "audio_languages": ["en", "ro"],
                "subtitles_enabled": None,
            },
            c.UpdateSettings(on_quit=OnQuit.LEAVE_PLAYING, audio_languages=("en", "ro")),
        ),
        ({"subtitle_style": {}}, c.UpdateSettings(subtitle_style=SubtitleStyle())),
    ],
)
async def test_patch_sends_one_update(
    client: TestClient, fake: FakeCore, body: object, command: c.Command
) -> None:
    r = await patch(client, body)
    assert r.status == 202, await r.text()
    assert await r.json() == {"ok": True, "restart_required": []}
    assert fake.sent == [command]


@pytest.mark.parametrize(
    "key",
    [
        "ffmpeg_path",
        "web_roots",
        "temp_dir",
        "temp_cap_gib",
        "hardware_accel",
        "server_port_first",
        "server_port_last",
        "web_port",
        "web_bind",
        "web_pin",
        "web_interface_enabled",
        "theme",
        "ui_style",
        "no_such_setting",
        "v",
    ],
)
async def test_any_key_outside_the_allow_list_is_refused(
    client: TestClient, fake: FakeCore, key: str
) -> None:
    for value in (None, 5, "/bin/sh"):  # whatever the value, even null
        body = await error(
            await patch(client, {"resume_on_play": True, key: value}), 403, "setting_not_allowed"
        )
        assert body["field"] == key
    assert fake.sent == []


@pytest.mark.parametrize(
    ("body", "status", "code", "field"),
    [
        ({"resume_on_play": "yes"}, 400, "invalid_data", "resume_on_play"),
        ({"on_quit": "explode"}, 400, "invalid_data", "on_quit"),
        ({"audio_languages": "en"}, 400, "invalid_data", "audio_languages"),
        ({"subtitle_style": {"font_scale": 9}}, 400, "invalid_data", None),
        ({"audio_languages": ["english!"]}, 400, "language_invalid", "audio_languages"),
        ({"subtitle_languages": ["x"] * 1000}, 400, "language_invalid", "subtitle_languages"),
    ],
)
async def test_bad_values_fail_the_request(
    client: TestClient,
    fake: FakeCore,
    body: object,
    status: int,
    code: str,
    field: str | None,
) -> None:
    got = await error(await patch(client, body), status, code)
    if field is not None:
        assert got["field"] == field
    assert fake.sent == []


@pytest.mark.parametrize("raw", [b"[]", b'"x"', b"{", b"null"])
async def test_a_body_that_is_not_an_object_is_invalid_data(
    client: TestClient, fake: FakeCore, raw: bytes
) -> None:
    r = await patch(client, None, data=raw, headers={"Content-Type": "application/json"})
    await error(r, 400, "invalid_data")
    assert fake.sent == []


async def test_patch_needs_json_csrf_and_a_running_core(client: TestClient, fake: FakeCore) -> None:
    r = await patch(client, None, data=b"x=1", headers={"Content-Type": "text/plain"})
    await error(r, 415, "invalid_data")
    r = await client.patch("/api/settings", json={}, headers={"Origin": headers(client)["Origin"]})
    await error(r, 403, "csrf_invalid")
    fake.running = False
    await error(await patch(client, {"resume_on_play": True}), 500, "internal_error")
    assert fake.sent == []


# ---- M7.10.2: restart flags -------------------------------------------------------------------


async def test_changed_settings_that_need_a_restart_are_flagged(
    client: TestClient, fake: FakeCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "RESTART_REQUIRED", frozenset({"video_quality", "on_quit"}))
    r = await patch(client, {"video_quality": "quality", "resume_on_play": True, "on_quit": None})
    assert r.status == 202, await r.text()
    assert await r.json() == {"ok": True, "restart_required": ["video_quality"]}


def test_no_editable_setting_needs_a_restart_today() -> None:
    """api.md 7.7: the editable settings apply at once, so ``restart_required`` is ``[]``."""
    assert not api.RESTART_REQUIRED


def test_the_allow_list_names_real_settings() -> None:
    names = {f.name for f in dataclasses.fields(Settings)}
    assert set(api.EDITABLE) <= names
    assert not set(api.EDITABLE) & api.HIDDEN_SETTINGS
    assert "ui_style" not in api.EDITABLE


# ---- merged from test_web_api_settings_real_tester.py ----------------------------------
# M7.10 tester: settings routes against a real CoreService (PIN set), plus break attempts.


def run(scenario: Any) -> Any:
    port = free_port()
    listener = WebListener()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    listener.core = service
    service.start()

    async def go() -> Any:
        base = f"http://{LOCAL}:{port}"
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            h = {"Origin": base, auth.CSRF_HEADER: (await r.json())["csrf_token"]}
            return await scenario(service, s, base, h)

    try:
        return asyncio.run(go())
    finally:
        service.shutdown()


def test_patch_real_core_applies_and_never_leaks_the_pin() -> None:
    async def scenario(service: CoreService, s: aiohttp.ClientSession, base: str, h: dict) -> None:
        pin = service.web_pin()
        assert pin
        r = await s.patch(
            f"{base}/api/settings",
            json={"resume_on_play": False, "audio_languages": ["ro", "en"], "video_quality": None},
            headers=h,
        )
        assert r.status == 202
        assert await r.json() == {"ok": True, "restart_required": []}
        assert service.flush()
        got = await (await s.get(f"{base}/api/settings")).text()
        data = json.loads(got)
        assert data["settings"]["resume_on_play"] is False
        assert data["settings"]["audio_languages"] == ["ro", "en"]
        for hidden in ("web_pin", "ffmpeg_path", "temp_dir", "web_roots", "web_bind", "web_port"):
            assert hidden not in data["settings"]
        assert pin not in got
        assert pin not in await (await s.get(f"{base}/api/state")).text()
        # bad value: 400 with field, state unchanged
        r = await s.patch(f"{base}/api/settings", json={"audio_languages": "en"}, headers=h)
        assert r.status == 400
        assert (await r.json())["error"]["field"] == "audio_languages"
        # forbidden keys, any order, any value, duplicates: nothing changes, PIN unchanged
        for raw in (
            '{"resume_on_play":true,"web_pin":"1234"}',
            '{"web_pin":"1234","resume_on_play":true}',
            '{"web_pin":null}',
            '{"web_interface_enabled":false}',
            '{"web_port":1}',
            '{"ui_style":"glass"}',
            '{"settings":{"resume_on_play":true}}',
            '{"v":1}',
            '{"\\ud800":1}',
            '{"resume_on_play":true,"resume_on_play":false,"ffmpeg_path":"/x"}',
        ):
            r = await s.patch(
                f"{base}/api/settings",
                data=raw,
                headers={**h, "Content-Type": "application/json"},
            )
            assert r.status == 403, raw
            assert (await r.json())["error"]["code"] == "setting_not_allowed"
        assert service.flush()
        assert service.web_pin() == pin
        assert service.snapshot().settings.resume_on_play is False
        for body in ("[]", "null", "5", '"x"', "{", "NaN"):
            r = await s.patch(
                f"{base}/api/settings",
                data=body,
                headers={**h, "Content-Type": "application/json"},
            )
            assert r.status in (400, 403), body
        r = await s.patch(
            f"{base}/api/settings",
            json={"subtitle_style": {"font_scale": 1e999}},
            headers=h,
        )
        assert r.status == 400
        r = await s.patch(
            f"{base}/api/settings",
            data='{"subtitle_style":{"font_scale":NaN}}',
            headers={**h, "Content-Type": "application/json"},
        )
        assert r.status == 400
        # no CSRF / bad origin / wrong method
        assert (
            await s.patch(f"{base}/api/settings", json={}, headers={"Origin": base})
        ).status == 403
        bad = {**h, "Origin": "http://evil.example"}
        assert (await s.patch(f"{base}/api/settings", json={}, headers=bad)).status == 403
        for m in ("post", "put", "delete"):
            r = await getattr(s, m)(f"{base}/api/settings", headers=h)
            assert r.status == 405, m

    run(scenario)


def test_websocket_parity_on_a_real_core() -> None:
    async def scenario(service: CoreService, s: aiohttp.ClientSession, base: str, h: dict) -> None:
        async with s.ws_connect(f"{base}/api/ws", headers={"Origin": base}) as ws:
            await ws.receive_json()  # snapshot
            frames = {
                "a": (
                    '{"v":1,"type":"update_settings","req":"a","web_pin":null}',
                    "setting_not_allowed",
                ),
                "b": (
                    '{"v":1,"type":"update_settings","req":"b","web_pin":"9999"}',
                    "setting_not_allowed",
                ),
                "c": ('{"v":1,"type":"update_settings","req":"c","type":"x","web_pin":"1"}', None),
                "d": (
                    '{"v":1,"type":"update_settings","req":"d","audio_languages":"en"}',
                    "invalid_data",
                ),
                "u": (
                    '{"v":1,"type":"update_settings","req":"u","ui_style":"glass"}',
                    "setting_not_allowed",
                ),
            }
            for key, (frame, code) in frames.items():
                await ws.send_str(frame)
                while True:
                    m = await asyncio.wait_for(ws.receive_json(), 5)
                    if m.get("type") == "reply":
                        break
                if code:
                    assert m["error"]["code"] == code, key
            pin = service.web_pin()
            await ws.send_str('{"v":1,"type":"update_settings","req":"e","resume_on_play":false}')
            while True:
                m = await asyncio.wait_for(ws.receive_json(), 5)
                if m.get("type") == "reply":
                    break
            assert m.get("error") is None
            assert service.flush()
            assert service.snapshot().settings.resume_on_play is False
            assert service.web_pin() == pin

    run(scenario)
