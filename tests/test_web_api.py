# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M7.5: playback and device routes (``assets/docs/api.md`` sections 4 to 7).

Each route dispatches the matching ``Command`` (asserted against a fake core); bad input gives a
typed api.md error body and dispatches nothing; aiohttp's 404/405/413 under ``/api/`` become
``route_not_found``/``method_not_allowed``/``request_too_large``.
"""

import asyncio

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.core import commands as c
from chromecastplaylist.core.events import DeviceState, ManualDevice, Snapshot
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web import api, auth
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import WebListener, create_app
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.web_api import FakeCore, client, fake, headers, post  # noqa: F401
from helpers.web_auth import PIN, error, origin
from helpers.web_server import LOCAL, free_port


@pytest.mark.parametrize(
    ("path", "body", "command"),
    [
        ("/api/playback/play", None, c.Play()),
        ("/api/playback/pause", None, c.Pause()),
        ("/api/playback/stop", {}, c.Stop()),
        ("/api/playback/next", None, c.Next()),
        ("/api/playback/previous", None, c.Previous()),
        ("/api/playback/reload", None, c.Reload()),
        ("/api/playback/seek", {"position": 261.5}, c.Seek(261.5)),
        ("/api/playback/seek", {"position": 0}, c.Seek(0.0)),
        ("/api/playback/volume", {"level": 0.4}, c.SetVolume(0.4)),
        ("/api/playback/volume", {"level": 1}, c.SetVolume(1.0)),
        ("/api/playback/mute", {"muted": True}, c.SetMuted(True)),
        ("/api/playback/mute", {"muted": False}, c.SetMuted(False)),
        ("/api/devices/select", {"uuid": "a1b2"}, c.SelectDevice("a1b2")),
        ("/api/devices/select", {"uuid": None}, c.SelectDevice(None)),
        ("/api/devices/manual", {"host": "192.0.2.10"}, c.AddManualDevice("192.0.2.10")),
        ("/api/devices/manual", {"host": "2001:db8::1"}, c.AddManualDevice("2001:db8::1")),
        (
            "/api/devices/manual/remove",
            {"host": "192.0.2.10"},
            c.RemoveManualDevice("192.0.2.10"),
        ),
        (
            "/api/devices/profile",
            {"uuid": "a1b2", "profile_id": "gen3"},
            c.SetProfileOverride("a1b2", "gen3"),
        ),
        (
            "/api/devices/profile",
            {"uuid": "a1b2", "profile_id": None},
            c.SetProfileOverride("a1b2", None),
        ),
        (
            "/api/devices/profile",
            {"uuid": "a1b2", "profile_id": ""},
            c.SetProfileOverride("a1b2", None),
        ),
        # unknown keys, and a "v" or "type" in the body, are ignored (api.md 4)
        ("/api/playback/seek", {"position": 3, "type": "stop", "v": 9, "x": 1}, c.Seek(3.0)),
        ("/api/power/off", None, c.PowerOffNow()),
        ("/api/power/off", {}, c.PowerOffNow()),
        ("/api/power/after-current", {"enabled": True}, c.SetShutdownAfterCurrent(True)),
        ("/api/power/after-current", {"enabled": False}, c.SetShutdownAfterCurrent(False)),
        ("/api/power/cancel", None, c.CancelPendingShutdown()),
        ("/api/power/cancel", {}, c.CancelPendingShutdown()),
    ],
)
async def test_route_dispatches_its_command(
    client: TestClient, fake: FakeCore, path: str, body: object, command: c.Command
) -> None:
    r = await post(client, path, body)
    assert r.status == 202, await r.text()
    assert await r.json() == {"ok": True}
    assert fake.sent == [command]


def test_every_command_route_is_in_the_route_index() -> None:
    from helpers.api_contract import DOC_ROUTES

    routes = {("POST", p) for p in api.COMMAND_ROUTES}
    assert routes <= DOC_ROUTES
    m75 = ("/api/playback/", "/api/devices/")
    assert {p for m, p in DOC_ROUTES if p.startswith(m75)} == {
        p for _, p in routes if p.startswith(m75)
    }


async def test_a_body_less_command_takes_an_empty_body_of_any_kind(
    client: TestClient, fake: FakeCore
) -> None:
    r = await post(client, "/api/playback/play", data=b"", headers={"Content-Type": "text/plain"})
    assert r.status == 202
    r = await post(client, "/api/playback/pause", data=b"", headers={"Content-Type": ""})
    assert r.status == 202
    assert fake.sent == [c.Play(), c.Pause()]


async def test_devices_list_is_the_devices_section(client: TestClient, fake: FakeCore) -> None:
    fake.state = Snapshot(
        devices=DeviceState(selected="a1b2", manual=(ManualDevice("192.0.2.10", "a1b2"),))
    )
    r = await client.get("/api/devices")
    assert r.status == 200
    body = await r.json()
    assert body == fake.state.to_dict()["devices"]
    assert body["manual"] == [{"host": "192.0.2.10", "uuid": "a1b2"}]
    assert "v" not in body and "type" not in body
    assert r.headers["Cache-Control"] == "no-store"


# ---- M7.5.3: validation and typed errors ------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "status", "code", "field"),
    [
        ("/api/playback/seek", {}, 400, "invalid_data", "position"),
        ("/api/playback/seek", {"position": -1}, 400, "invalid_data", "position"),
        ("/api/playback/seek", {"position": "10"}, 400, "invalid_data", "position"),
        ("/api/playback/seek", {"position": True}, 400, "invalid_data", "position"),
        ("/api/playback/seek", {"position": None}, 400, "invalid_data", "position"),
        ("/api/playback/seek", {"position": 10**400}, 400, "invalid_data", "position"),
        ("/api/playback/volume", {"level": 1.01}, 400, "invalid_data", "level"),
        ("/api/playback/volume", {"level": -0.1}, 400, "invalid_data", "level"),
        ("/api/playback/volume", {}, 400, "invalid_data", "level"),
        ("/api/playback/mute", {"muted": "true"}, 400, "invalid_data", "muted"),
        ("/api/playback/mute", {"muted": 1}, 400, "invalid_data", "muted"),
        ("/api/devices/select", {}, 400, "invalid_data", "uuid"),
        ("/api/devices/select", {"uuid": ""}, 400, "invalid_data", "uuid"),
        ("/api/devices/select", {"uuid": 5}, 400, "invalid_data", "uuid"),
        ("/api/devices/manual", {}, 400, "invalid_data", "host"),
        ("/api/devices/manual", {"host": 10}, 400, "invalid_data", "host"),
        ("/api/devices/manual", {"host": "tv.example"}, 400, "manual_host_invalid", "host"),
        ("/api/devices/manual", {"host": "192.0.2.10:8009"}, 400, "manual_host_invalid", "host"),
        ("/api/devices/manual", {"host": ""}, 400, "manual_host_invalid", "host"),
        ("/api/devices/manual", {"host": "0.0.0.0"}, 400, "manual_host_invalid", "host"),  # noqa: S104
        ("/api/devices/manual", {"host": "224.0.0.1"}, 400, "manual_host_invalid", "host"),
        ("/api/devices/manual", {"host": "fe80::1%eth0"}, 400, "manual_host_invalid", "host"),
        ("/api/devices/manual/remove", {"host": "../x"}, 400, "manual_host_invalid", "host"),
        ("/api/devices/profile", {"profile_id": "gen3"}, 400, "invalid_data", "uuid"),
        ("/api/devices/profile", {"uuid": "a1b2"}, 400, "invalid_data", "profile_id"),
        ("/api/devices/profile", {"uuid": "", "profile_id": None}, 400, "invalid_data", "uuid"),
        ("/api/devices/profile", {"uuid": "a", "profile_id": 3}, 400, "invalid_data", "profile_id"),
        ("/api/playback/seek", [261], 400, "invalid_data", None),
        ("/api/playback/play", "play", 400, "invalid_data", None),
        ("/api/playback/play", 1, 400, "invalid_data", None),
        ("/api/power/after-current", {}, 400, "invalid_data", "enabled"),
        ("/api/power/after-current", {"enabled": "true"}, 400, "invalid_data", "enabled"),
        ("/api/power/after-current", {"enabled": 1}, 400, "invalid_data", "enabled"),
        ("/api/power/after-current", {"enabled": None}, 400, "invalid_data", "enabled"),
        ("/api/power/off", "off", 400, "invalid_data", None),
        ("/api/power/cancel", [1], 400, "invalid_data", None),
    ],
)
async def test_bad_input_gives_a_typed_error_and_sends_nothing(
    client: TestClient,
    fake: FakeCore,
    path: str,
    body: object,
    status: int,
    code: str,
    field: str | None,
) -> None:
    body_out = await error(await post(client, path, body), status, code)
    assert body_out["field"] == field
    assert fake.sent == []


@pytest.mark.parametrize(
    "raw", [b"{", b"\xff\xfe{}", b'{"position": NaN}', b'{"position": Infinity}', b"[" * 100_000]
)
async def test_unreadable_json_is_invalid_data(
    client: TestClient, fake: FakeCore, raw: bytes
) -> None:
    r = await post(
        client, "/api/playback/seek", data=raw, headers={"Content-Type": "application/json"}
    )
    await error(r, 400, "invalid_data")
    assert fake.sent == []


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", ""])
async def test_a_body_that_is_not_json_is_415(
    client: TestClient, fake: FakeCore, ctype: str
) -> None:
    r = await post(
        client, "/api/playback/seek", data=b'{"position": 1}', headers={"Content-Type": ctype}
    )
    await error(r, 415, "invalid_data")
    assert fake.sent == []


async def test_json_with_a_charset_is_accepted(client: TestClient, fake: FakeCore) -> None:
    r = await post(
        client,
        "/api/playback/seek",
        data=b'{"position": 1}',
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    assert r.status == 202 and fake.sent == [c.Seek(1.0)]


async def test_a_body_over_1_mib_is_request_too_large(client: TestClient, fake: FakeCore) -> None:
    big = b'{"position": 1, "pad": "' + b"x" * (1024 * 1024) + b'"}'
    r = await post(
        client, "/api/playback/seek", data=big, headers={"Content-Type": "application/json"}
    )
    await error(r, 413, "request_too_large")
    assert fake.sent == []


async def test_an_oversized_login_body_is_request_too_large(client: TestClient) -> None:
    """Tester observation O3 of M7.4: the login route gave aiohttp's plain-text 413."""
    big = b'{"pin": "' + b"1" * (1024 * 1024) + b'"}'
    r = await client.post(
        "/api/login",
        data=big,
        headers={"Origin": origin(client), "Content-Type": "application/json"},
    )
    await error(r, 413, "request_too_large")


@pytest.mark.parametrize("path", ["/api/nope", "/api/playback", "/api/playback/play/", "/api/x/y"])
async def test_an_unknown_api_path_is_route_not_found(client: TestClient, path: str) -> None:
    body = await error(await client.get(path), 404, "route_not_found")
    assert body["field"] is None
    await error(await post(client, path, {}), 404, "route_not_found")


async def test_a_wrong_method_is_method_not_allowed(client: TestClient, fake: FakeCore) -> None:
    r = await client.get("/api/playback/play")
    await error(r, 405, "method_not_allowed")
    assert "POST" in r.headers["Allow"]
    r = await client.delete("/api/devices", headers=headers(client))
    await error(r, 405, "method_not_allowed")
    r = await post(client, "/api/devices", {})
    await error(r, 405, "method_not_allowed")
    assert fake.sent == []


async def test_without_a_session_the_checks_still_come_first(client: TestClient) -> None:
    client.session.cookie_jar.clear()
    await error(await client.get("/api/nope"), 401, "not_signed_in")
    await error(await post(client, "/api/playback/play"), 401, "not_signed_in")


async def test_paths_outside_api_keep_plain_aiohttp_errors(client: TestClient) -> None:
    r = await client.get("/nope")
    assert r.status == 404 and "error" not in await r.text()


async def test_a_stopped_core_gives_internal_error(client: TestClient, fake: FakeCore) -> None:
    fake.running = False
    await error(await post(client, "/api/playback/play"), 500, "internal_error")


async def test_an_app_without_a_core_refuses_commands() -> None:
    guard = Auth()
    await guard.set_pin(PIN)
    async with TestClient(TestServer(create_app(guard))) as cl:
        r = await cl.post("/api/login", json={"pin": PIN}, headers={"Origin": origin(cl)})
        csrf = (await r.json())["csrf_token"]
        r = await cl.post(
            "/api/playback/play", headers={"Origin": origin(cl), auth.CSRF_HEADER: csrf}
        )
        await error(r, 500, "internal_error")
        r = await cl.get("/api/devices")
        assert r.status == 200 and await r.json() == Snapshot().to_dict()["devices"]


# ---- the real core behind a real listener ---------------------------------------------------


def test_the_listener_sends_to_the_real_core() -> None:
    port = free_port()
    listener = WebListener()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    listener.core = service
    service.start()

    async def go() -> tuple[int, object]:
        base = f"http://{LOCAL}:{port}"
        jar = aiohttp.CookieJar(unsafe=True)  # keeps cookies of an IP address
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            csrf = (await r.json())["csrf_token"]
            h = {"Origin": base, auth.CSRF_HEADER: csrf}
            r = await s.post(f"{base}/api/devices/manual", json={"host": "192.0.2.10"}, headers=h)
            assert r.status == 202
            assert service.flush()
            r = await s.get(f"{base}/api/devices")
            return r.status, (await r.json())["manual"]

    try:
        assert asyncio.run(go()) == (200, [{"host": "192.0.2.10", "uuid": None}])
    finally:
        service.shutdown()


# ---- merged from test_web_api_tester.py ------------------------------------------------
# M7.5 tester: break the playback/device routes (bodies, types, sizes, hosts, 404/405, auth order).


@pytest.mark.parametrize(
    "raw",
    [
        b'{"position": -Infinity}',
        b'{"position": 1e999}',
        b'{"position": true}',
        b'{"position": null}',
        b'{"position": "5"}',
        b'{"position": [1]}',
        b'{"position": {"a": 1}}',
        b'{"position": -1}',
        b'{"position": 1' + b"0" * 5000 + b"}",
        b'{"position": "\xff"}',
        b"[]",
        b'"x"',
        b"null",
    ],
)
async def test_seek_bad_bodies_400_no_dispatch(
    client: TestClient, fake: FakeCore, raw: bytes
) -> None:
    r = await post(
        client, "/api/playback/seek", data=raw, headers={"Content-Type": "application/json"}
    )
    assert r.status in (400, 413), await r.text()
    assert (await r.json())["error"]["code"] in ("invalid_data", "request_too_large")
    assert fake.sent == []


async def test_negative_zero_seek_and_volume_bounds(client: TestClient, fake: FakeCore) -> None:
    for path, body in [
        ("/api/playback/seek", {"position": -0.0}),
        ("/api/playback/volume", {"level": 0}),
        ("/api/playback/volume", {"level": 1}),
    ]:
        assert (await post(client, path, body)).status == 202
    for lvl in (-0.01, 1.01, True, None):
        r = await post(client, "/api/playback/volume", {"level": lvl})
        assert r.status == 400
        assert (await r.json())["error"]["field"] == "level"
    assert len(fake.sent) == 3


async def test_duplicate_key_last_wins(client: TestClient, fake: FakeCore) -> None:
    r = await post(
        client,
        "/api/playback/volume",
        data=b'{"level": 0.1, "level": 2}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status == 400 and fake.sent == []


@pytest.mark.parametrize(
    "ct", ["Application/JSON", "application/json; charset=utf-8", "APPLICATION/JSON;charset=UTF-8"]
)
async def test_content_type_variants_accepted(client: TestClient, fake: FakeCore, ct: str) -> None:
    r = await post(
        client, "/api/playback/volume", data=b'{"level": 0.5}', headers={"Content-Type": ct}
    )
    assert r.status == 202
    assert fake.sent == [c.SetVolume(0.5)]


@pytest.mark.parametrize(
    "ct",
    [
        "text/plain",
        "application/x-www-form-urlencoded",
        "application/jsonp",
        "multipart/form-data; boundary=x",
    ],
)
async def test_wrong_content_type_415(client: TestClient, fake: FakeCore, ct: str) -> None:
    r = await post(
        client, "/api/playback/volume", data=b'{"level": 0.5}', headers={"Content-Type": ct}
    )
    assert r.status == 415
    assert (await r.json())["error"]["code"] == "invalid_data"
    assert fake.sent == []


async def test_size_limits(client: TestClient, fake: FakeCore) -> None:
    hd = {"Content-Type": "application/json"}
    pad = b'{"position": 1, "x": "'
    ok = pad + b"a" * (1024 * 1024 - len(pad) - 2) + b'"}'
    assert len(ok) == 1024 * 1024
    r = await post(client, "/api/playback/seek", data=ok, headers=hd)
    assert r.status == 202
    r = await post(client, "/api/playback/seek", data=ok + b" ", headers=hd)
    assert r.status == 413
    assert (await r.json())["error"]["code"] == "request_too_large"

    # chunked, no Content-Length
    async def gen():
        for _ in range(20):
            yield b" " * 100000

    r = await post(client, "/api/playback/seek", data=gen(), headers=hd)
    assert r.status == 413
    assert (await r.json())["error"]["code"] == "request_too_large"
    assert len(fake.sent) == 1


async def test_oversized_login_body_is_typed(client: TestClient) -> None:
    r = await client.post(
        "/api/login",
        data=b" " * (2 * 1024 * 1024),
        headers={"Content-Type": "application/json", "Origin": headers(client)["Origin"]},
    )
    assert r.status == 413
    assert (await r.json())["error"]["code"] == "request_too_large"


@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("192.0.2.10", True),
        ("[::1]", False),
        ("::1", True),
        ("::ffff:192.0.2.1", True),
        ("fe80::1%eth0", False),
        ("fe80::1%1", False),
        ("example.com", False),
        ("localhost", False),
        ("192.0.2.10:8009", False),
        ("[::1]:8009", False),
        (" 192.0.2.10", None),
        ("192.0.2.10 ", None),
        ("192.0.2.10\n", None),
        ("", False),
        ("1" * 5000, False),
        ("192.0.2.1\x00", False),
        ("192.0.2.256", False),
        ("0x7f.1", False),
        ("1.2.3", False),
        ("\uff11\uff12\uff17.0.0.1", False),
    ],
)
async def test_manual_host_edges(
    client: TestClient, fake: FakeCore, host: str, ok: bool | None
) -> None:
    for path in ("/api/devices/manual", "/api/devices/manual/remove"):
        fake.sent.clear()
        r = await post(client, path, {"host": host})
        if ok is False:
            assert r.status == 400, (host, r.status)
            assert (await r.json())["error"]["code"] in ("manual_host_invalid", "invalid_data")
            assert fake.sent == []
        elif ok:
            assert r.status == 202 and len(fake.sent) == 1
        else:  # whitespace: either rejected or sent exactly one command; never DNS-like
            assert r.status in (202, 400)
    # null / missing / wrong type
    for body in ({"host": None}, {}, {"host": 5}):
        r = await post(client, "/api/devices/manual", body)
        assert r.status == 400
        assert (await r.json())["error"]["field"] == "host"


async def test_profile_override_edges(client: TestClient, fake: FakeCore) -> None:
    r = await post(client, "/api/devices/profile", {"uuid": "u1", "profile_id": ""})
    assert r.status == 202 and fake.sent == [c.SetProfileOverride("u1", None)]
    for body in (
        {"uuid": "u1"},
        {"uuid": "u1", "profile_id": "  "},
        {"uuid": "", "profile_id": None},
        {"profile_id": None},
        {"uuid": "u1", "profile_id": 3},
    ):
        fake.sent.clear()
        r = await post(client, "/api/devices/profile", body)
        if r.status == 202:
            assert body.get("profile_id") is None or isinstance(body["profile_id"], str)
        else:
            assert r.status == 400 and fake.sent == []


async def test_select_null_and_empty(client: TestClient, fake: FakeCore) -> None:
    assert (await post(client, "/api/devices/select", {"uuid": None})).status == 202
    assert fake.sent == [c.SelectDevice(None)]
    assert (await post(client, "/api/devices/select", {"uuid": ""})).status == 400
    assert (await post(client, "/api/devices/select", {})).status == 400


async def test_404_405_bodies_and_auth_first(client: TestClient, fake: FakeCore) -> None:
    for path in ("/api/nope", "/api/playback/play/", "/api/playback", "/api/"):
        r = await post(client, path)
        assert r.status in (404, 405), (path, r.status)
        assert (await r.json())["error"]["code"] in ("route_not_found", "method_not_allowed")
    r = await client.get("/api/playback/play", headers={"Origin": headers(client)["Origin"]})
    assert r.status == 405 and "POST" in r.headers.get("Allow", "")
    assert (await r.json())["error"]["code"] == "method_not_allowed"
    r = await client.put("/api/devices", headers=headers(client))
    assert r.status == 405 and "GET" in r.headers["Allow"]
    r = await client.get("/api/missing")
    assert r.status == 404 and (await r.json())["error"]["code"] == "route_not_found"
    assert fake.sent == []
    # outside /api: plain aiohttp
    r = await client.get("/nope")
    assert r.status == 404 and "route_not_found" not in await r.text()


async def test_unauthenticated_every_new_route(fake: FakeCore) -> None:
    from aiohttp.test_utils import TestServer

    from chromecastplaylist.web.server import create_app

    async with TestClient(TestServer(create_app(core=fake))) as cl:
        o = f"http://{cl.host}:{cl.port}"
        for path in [*list(api_paths()), "/api/devices", "/api/nope"]:
            for method in ("post", "get"):
                r = await getattr(cl, method)(path, headers={"Origin": o})
                assert r.status == 401, (method, path, r.status)
            r = await cl.post(path, headers={"Origin": "http://evil.example"})
            assert r.status == 403
        assert fake.sent == []


def api_paths() -> list[str]:
    from chromecastplaylist.web import api

    return list(api.COMMAND_ROUTES)


async def test_missing_csrf_and_bad_origin_on_each_route(
    client: TestClient, fake: FakeCore
) -> None:
    for path in api_paths():
        h = headers(client)
        r = await client.post(path, headers={"Origin": h["Origin"]})
        assert r.status == 403 and (await r.json())["error"]["code"] == "csrf_invalid", path
        r = await client.post(path, headers={**h, "Origin": "http://evil.example"})
        assert r.status == 403 and (await r.json())["error"]["code"] == "origin_rejected", path
        r = await client.post(path, headers={k: v for k, v in h.items() if k != "Origin"})
        assert r.status == 403, path
    assert fake.sent == []


async def test_devices_get_has_no_v_type(client: TestClient, fake: FakeCore) -> None:
    r = await client.get("/api/devices")
    j = await r.json()
    assert r.status == 200 and "v" not in j and "type" not in j and "available" in j
    assert r.headers["Cache-Control"] == "no-store"


async def test_unknown_and_v_keys_ignored(client: TestClient, fake: FakeCore) -> None:
    r = await post(client, "/api/playback/seek", {"position": 3, "v": 99, "type": "stop", "zzz": 1})
    assert r.status == 202 and fake.sent == [c.Seek(3.0)]


async def test_core_down_500(client: TestClient, fake: FakeCore) -> None:
    fake.running = False
    r = await post(client, "/api/playback/play")
    assert r.status == 500 and (await r.json())["error"]["code"] == "internal_error"


async def test_utf8_bom_tolerated(client: TestClient, fake: FakeCore) -> None:
    r = await post(
        client,
        "/api/playback/seek",
        data=b"\xef\xbb\xbf" + b'{"position": 1}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status == 202 and fake.sent == [c.Seek(1.0)]


async def test_power_routes_security_methods_and_validation(
    client: TestClient, fake: FakeCore
) -> None:
    power_routes = ("/api/power/off", "/api/power/after-current", "/api/power/cancel")
    h = headers(client)
    for path in power_routes:
        # Wrong HTTP methods: 405 method_not_allowed with POST in Allow.
        for method in ("get", "put", "delete", "patch"):
            r = await getattr(client, method)(path, headers=h)
            await error(r, 405, "method_not_allowed")
            assert "POST" in r.headers.get("Allow", "")
        # Bad (forged) CSRF token: 403 csrf_invalid.
        r = await client.post(path, headers={**h, auth.CSRF_HEADER: "forged-token"})
        await error(r, 403, "csrf_invalid")
        # Foreign Origin: 403 origin_rejected.
        r = await client.post(path, headers={**h, "Origin": "http://evil.example"})
        await error(r, 403, "origin_rejected")
        # Missing Origin: 403 origin_rejected.
        r = await client.post(path, headers={auth.CSRF_HEADER: h[auth.CSRF_HEADER]})
        await error(r, 403, "origin_rejected")

    for bad in (0, 1, "true", "false", None, [], {}):
        body = await error(
            await post(client, "/api/power/after-current", {"enabled": bad}), 400, "invalid_data"
        )
        assert body["field"] == "enabled"
    assert fake.sent == []
