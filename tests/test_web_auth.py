"""M7.4: web interface authentication and request safety (``assets/docs/api.md`` section 3).

PIN made on enable and kept secret, login with a signed HttpOnly SameSite=Strict cookie, login
throttling with backoff, constant-time compares, Origin/Host and CSRF checks, and the security
suite: every ``/api/`` route (built or documented) refuses a request without a session.
"""

import asyncio
import hmac
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.core import settings as settings_mod
from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.errors import (
    LoginThrottledError,
    PinWrongError,
    SessionExpiredError,
)
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web import auth
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import WebListener, create_app
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.api_contract import DOC_ROUTES, app_routes
from helpers.web_auth import PIN, Clock, client, clock, error, guard, http, login, origin, signed_in
from helpers.web_server import LOCAL, Harness, free_port, taken_port
from helpers.web_server import core as core

__all__ = ["client", "clock", "core", "guard"]


def api_routes() -> set[tuple[str, str]]:
    """Every ``/api/`` route of the app and of the document, path parameters filled in."""
    routes = app_routes(create_app()) | DOC_ROUTES
    return {(m, re.sub(r"\{[^}]+\}", "x1", p)) for m, p in routes if p.startswith("/api/")}


# ---- M7.4.1: PIN and login ------------------------------------------------------------------


def test_generate_pin_makes_valid_varied_pins() -> None:
    pins = {settings_mod.generate_pin() for _ in range(200)}
    assert all(settings_mod.check_pin(p) == p and len(p) == 6 for p in pins)
    assert len(pins) > 150


async def test_login_sets_a_signed_httponly_strict_cookie(client: TestClient) -> None:
    r = await login(client)
    assert r.status == 200
    body = await r.json()
    assert set(body) == {"csrf_token"} and len(body["csrf_token"]) >= 32
    header = r.headers["Set-Cookie"]
    assert header.startswith(f"{auth.COOKIE}=")
    for part in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=2592000"):
        assert part in header, header
    assert "Secure" not in header  # plain http on the LAN (api.md 1)
    assert PIN not in header and PIN not in await r.text()


async def test_session_route_gives_the_csrf_token_again(client: TestClient) -> None:
    cookie, csrf = await signed_in(client)
    r = await client.get("/api/session", cookies={auth.COOKIE: cookie})
    assert r.status == 200 and await r.json() == {"csrf_token": csrf}


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"pin": "000000"}, 401, "pin_wrong"),
        ({"pin": ""}, 401, "pin_wrong"),
        ({"pin": PIN + "0"}, 401, "pin_wrong"),
        ({"pin": "\ud800"}, 401, "pin_wrong"),
        ({"pin": 482916}, 400, "invalid_data"),
        ({}, 400, "invalid_data"),
        ([PIN], 400, "invalid_data"),
    ],
)
async def test_bad_logins_are_refused(
    client: TestClient, body: object, status: int, code: str
) -> None:
    r = await client.post("/api/login", json=body, headers={"Origin": origin(client)})
    got = await error(r, status, code)
    assert auth.COOKIE not in r.cookies
    if code == "pin_wrong":
        assert got["field"] == "pin"


async def test_login_needs_json(client: TestClient) -> None:
    for data, ctype in [(f'{{"pin": "{PIN}"}}', "text/plain"), (b"\xff\xfe", "application/json")]:
        r = await client.post(
            "/api/login", data=data, headers={"Origin": origin(client), "Content-Type": ctype}
        )
        await error(r, 415 if ctype == "text/plain" else 400, "invalid_data")


async def test_no_pin_means_nobody_signs_in(clock: Clock) -> None:
    async with TestClient(TestServer(create_app(Auth(clock)))) as c:
        await error(await login(c, ""), 401, "pin_wrong")
        await error(await login(c, "0000"), 401, "pin_wrong")


async def test_logout_ends_the_session_and_clears_the_cookie(client: TestClient) -> None:
    cookie, csrf = await signed_in(client)
    h = {"Origin": origin(client), auth.CSRF_HEADER: csrf}
    r = await client.post("/api/logout", cookies={auth.COOKIE: cookie}, headers=h)
    assert r.status == 200 and await r.json() == {"ok": True}
    cleared = r.headers["Set-Cookie"]
    assert cleared.startswith(f'{auth.COOKIE}=""') and "Max-Age=0" in cleared
    r = await client.get("/api/session", cookies={auth.COOKIE: cookie})
    await error(r, 401, "session_expired")


async def test_unknown_or_forged_cookies_are_not_signed_in(client: TestClient) -> None:
    cookie, _ = await signed_in(client)
    sid, _, mac = cookie.partition(".")
    other = "B" if mac[-1] == "A" else "A"  # the forged MAC must differ from the real one
    for bad in [
        "",
        "x",
        sid,
        f"{sid}.",
        f"{sid}.{mac[:-1]}{other}",
        f"A{sid[1:]}.{mac}",
        "é.é",
        ".",
    ]:
        r = await client.get("/api/session", cookies={auth.COOKIE: bad})
        await error(r, 401, "not_signed_in")


async def test_a_new_pin_ends_every_session_and_closes_its_sockets(
    client: TestClient, guard: Auth
) -> None:
    cookie, _ = await signed_in(client)

    class Ws:
        closed: ClassVar[list[int]] = []

        async def close(self, *, code: int, message: bytes) -> None:
            self.closed.append(code)

    session = guard.session_of(cookie)
    ws = Ws()
    session.sockets.add(ws)  # type: ignore[arg-type]
    await guard.set_pin(PIN)  # the same PIN: nothing ends
    assert guard.session_of(cookie) is session and Ws.closed == []
    await guard.set_pin("1234")
    assert Ws.closed == [auth.CLOSE_SESSION_ENDED]
    await error(
        await client.get("/api/session", cookies={auth.COOKIE: cookie}), 401, "session_expired"
    )
    await error(await login(client), 401, "pin_wrong")  # the old PIN
    assert (await login(client, "1234")).status == 200


async def test_sessions_end_after_thirty_days(guard: Auth, clock: Clock) -> None:
    session = await guard.login("a", PIN)
    cookie = guard.cookie(session)
    clock.now += auth.SESSION_MAX_AGE_S - 1
    assert guard.session_of(cookie) is session
    clock.now += 1
    with pytest.raises(SessionExpiredError):
        guard.session_of(cookie)


async def test_session_count_is_bounded(guard: Auth, clock: Clock) -> None:
    first = guard.cookie(await guard.login("a", PIN))
    for _ in range(auth.MAX_SESSIONS):
        clock.now += 1
        await guard.login("a", PIN)
    with pytest.raises(SessionExpiredError):
        guard.session_of(first)


async def test_a_stop_ends_sessions_and_the_cookie_reads_as_expired() -> None:
    listener = WebListener()
    await listener.set_pin(PIN)
    await listener.start(LOCAL, 0)
    base = f"http://{LOCAL}:{listener.port}"
    try:
        async with aiohttp.ClientSession() as s:
            r = await s.post(f"{base}/api/login", json={"pin": PIN}, headers={"Origin": base})
            cookie = r.cookies[auth.COOKIE].value
            await listener.stop()
            await listener.start(LOCAL, 0)
            base = f"http://{LOCAL}:{listener.port}"
            r = await s.get(f"{base}/api/session", headers={"Cookie": f"{auth.COOKIE}={cookie}"})
            await error(r, 401, "session_expired")
    finally:
        await listener.stop()


# ---- M7.4.2: throttling and constant time -----------------------------------------------------


async def test_backoff_doubles_after_the_free_failures(guard: Auth, clock: Clock) -> None:
    for _ in range(auth.FREE_FAILURES):
        with pytest.raises(PinWrongError):
            await guard.login("a", "0000")
    waits = []
    for _ in range(12):
        with pytest.raises(PinWrongError):
            await guard.login("a", "0000")
        with pytest.raises(LoginThrottledError) as caught:
            await guard.login("a", PIN)  # the right PIN is refused too while throttled
        waits.append(caught.value.retry_after_s)
        clock.now += caught.value.retry_after_s
    assert waits == [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300, 300]
    assert await guard.login("a", PIN)  # after the wait the right PIN works and resets
    with pytest.raises(PinWrongError):
        await guard.login("a", "0000")


async def test_throttling_is_per_address_and_forgotten(guard: Auth, clock: Clock) -> None:
    for _ in range(auth.FREE_FAILURES + 1):
        with pytest.raises(PinWrongError):
            await guard.login("a", "0000")
    with pytest.raises(LoginThrottledError):
        await guard.login("a", PIN)
    assert await guard.login("b", PIN)
    clock.now += auth.FORGET_AFTER_S
    assert await guard.login("a", PIN)


async def test_failure_records_are_bounded(guard: Auth, clock: Clock) -> None:
    for i in range(auth.MAX_ADDRESSES + 10):
        clock.now += 0.001
        with pytest.raises(PinWrongError):
            await guard.login(f"10.0.{i // 256}.{i % 256}", "0000")
    assert len(guard._failures) == auth.MAX_ADDRESSES


async def test_brute_force_over_http_is_throttled(client: TestClient, clock: Clock) -> None:
    for _ in range(auth.FREE_FAILURES + 1):
        await error(await login(client, "1111"), 401, "pin_wrong")
    r = await login(client)
    body = await error(r, 429, "login_throttled")
    assert body["retry_after_s"] == 1 and r.headers["Retry-After"] == "1"
    assert auth.COOKIE not in r.cookies
    clock.now += 1
    assert (await login(client)).status == 200


def test_pin_and_tokens_are_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr(auth.hmac, "compare_digest", spy)
    assert auth.same("1234", "1234") and not auth.same("1234", "123456789012")
    assert calls == [(32, 32), (32, 32)]  # equal-length digests: no length leak
    assert not auth.same("\udcff", "x")


# ---- M7.4.3: Origin/Host and CSRF -------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "scheme", "host", "ok"),
    [
        ("http://192.0.2.5:8765", "http", "192.0.2.5:8765", True),
        ("http://Box.Local:8765", "http", "box.local:8765", True),
        ("http://box", "http", "box:80", True),
        ("http://box:80", "http", "box", True),
        ("http://box:8765/", "http", "box:8765", True),
        ("http://box:8766", "http", "box:8765", False),
        ("https://box:8765", "http", "box:8765", False),
        ("http://evil.example:8765", "http", "box:8765", False),
        ("http://box.evil.example:8765", "http", "box:8765", False),
        ("http://user@box:8765", "http", "box:8765", False),
        ("http://box:8765/path", "http", "box:8765", False),
        ("null", "http", "box:8765", False),
        ("", "http", "box:8765", False),
        ("http://[::1]:8765", "http", "[::1]:8765", True),
        ("http://box:99999", "http", "box:8765", False),
        ("http://box:8765", "http", "", False),
    ],
)
def test_origin_matches(value: str, scheme: str, host: str, ok: bool) -> None:
    assert auth.origin_matches(value, scheme, host) is ok


async def test_writes_need_a_matching_origin(client: TestClient) -> None:
    cookie, csrf = await signed_in(client)
    for headers in [{}, {"Origin": "http://evil.example"}, {"Origin": "null"}]:
        r = await client.post("/api/login", json={"pin": PIN}, headers=headers)
        await error(r, 403, "origin_rejected")
        r = await client.post(
            "/api/logout",
            cookies={auth.COOKIE: cookie},
            headers={auth.CSRF_HEADER: csrf, **headers},
        )
        await error(r, 403, "origin_rejected")
    # still signed in: none of those got through
    assert (await client.get("/api/session", cookies={auth.COOKIE: cookie})).status == 200


async def test_reads_may_omit_origin_but_not_name_another_site(client: TestClient) -> None:
    cookie, _ = await signed_in(client)
    jar = {auth.COOKIE: cookie}
    assert (await client.get("/api/session", cookies=jar)).status == 200
    r = await client.get("/api/session", cookies=jar, headers={"Origin": "http://evil.example"})
    await error(r, 403, "origin_rejected")


async def test_websocket_upgrade_needs_origin_and_session(client: TestClient) -> None:
    cookie, _ = await signed_in(client)
    upgrade = {"Upgrade": "websocket", "Connection": "Upgrade"}
    r = await client.get("/api/ws", headers=upgrade, cookies={auth.COOKIE: cookie})
    await error(r, 403, "origin_rejected")
    r = await client.get("/api/ws", headers={**upgrade, "Origin": "http://evil.example"})
    await error(r, 403, "origin_rejected")
    r = await client.get("/api/ws", headers={**upgrade, "Origin": origin(client)})
    await error(r, 401, "not_signed_in")


async def test_writes_need_the_csrf_token_of_their_session(client: TestClient) -> None:
    cookie, csrf = await signed_in(client)
    _, other = await signed_in(client)
    jar = {auth.COOKIE: cookie}
    for token in [None, "", "x", other, csrf + "x", "é"]:
        headers = {"Origin": origin(client)}
        if token is not None:
            headers[auth.CSRF_HEADER] = token
        r = await client.post("/api/logout", cookies=jar, headers=headers)
        await error(r, 403, "csrf_invalid")
    headers = {"Origin": origin(client), auth.CSRF_HEADER: csrf}
    assert (await client.post("/api/logout", cookies=jar, headers=headers)).status == 200


async def test_static_files_need_no_session(client: TestClient) -> None:
    assert (await client.get("/")).status == 200
    assert (await client.get("/static/index.html")).status == 200


# ---- M7.4.4: every /api/ route needs a session ----------------------------------------------


def test_the_route_list_covers_the_built_and_documented_routes() -> None:
    routes = api_routes()
    assert ("POST", "/api/login") in routes and ("GET", "/api/session") in routes
    assert ("PATCH", "/api/settings") in routes and ("GET", "/api/ws") in routes
    assert len(routes) > 40


@pytest.mark.parametrize(("method", "path"), sorted(api_routes()))
async def test_every_api_route_refuses_a_request_without_a_session(
    client: TestClient, method: str, path: str
) -> None:
    cookie, csrf = await signed_in(client)
    h = {"Origin": origin(client), "Content-Type": "application/json"}
    if (method, path) == ("POST", "/api/login"):
        await error(await client.post(path, json={"pin": "0"}, headers=h), 401, "pin_wrong")
        return
    r = await client.request(method, path, headers=h, data="{}")
    await error(r, 401, "not_signed_in")
    r = await client.request(method, path, headers=h, data="{}", cookies={auth.COOKIE: "a.b"})
    await error(r, 401, "not_signed_in")
    if method != "GET":  # a session alone is not enough for a write
        jar = {auth.COOKIE: cookie}
        await error(await client.request(method, path, headers=h, cookies=jar), 403, "csrf_invalid")
        h.pop("Origin")
        r = await client.request(method, path, headers={auth.CSRF_HEADER: csrf}, cookies=jar)
        await error(r, 403, "origin_rejected")


async def test_unknown_api_paths_need_a_session_too(client: TestClient) -> None:
    for method, path in [("GET", "/api/nope"), ("DELETE", "/api/"), ("PUT", "/api/session")]:
        r = await client.request(method, path, headers={"Origin": origin(client)})
        await error(r, 401, "not_signed_in")


def test_every_route_of_the_app_is_guarded() -> None:
    """A new route added without going through the guard would fail here."""
    app = create_app()
    assert auth.guard in app.middlewares
    built = {(m, p) for m, p in app_routes(app) if p.startswith("/api/")}
    assert {("POST", "/api/login"), ("POST", "/api/logout"), ("GET", "/api/session")} <= built
    assert built <= DOC_ROUTES  # so the parametrized no-session test above covers each one


# ---- M7.4.1 through the core: PIN made on enable, secret, regenerable --------------------------


def test_turning_on_without_a_pin_makes_one(core: Callable[..., Harness]) -> None:
    port = free_port()
    h = core(web_port=port)
    assert h.service.web_pin() == ""
    h.send(UpdateSettings(web_interface_enabled=True))
    pin = h.service.web_pin()
    assert settings_mod.check_pin(pin) == pin and len(pin) == 6
    status, _, cookie = http(port, "POST", "/api/login", json={"pin": pin})
    assert status == 200 and cookie
    h.send(UpdateSettings(web_interface_enabled=False))
    h.send(UpdateSettings(web_interface_enabled=True))
    assert h.service.web_pin() == pin  # kept, not made again


def test_a_new_pin_from_the_desktop_ends_web_sessions(core: Callable[..., Harness]) -> None:
    port = free_port()
    h = core(web_port=port, web_interface_enabled=True)
    old = h.service.web_pin()
    assert old  # made at start
    _, _, cookie = http(port, "POST", "/api/login", json={"pin": old})
    jar = {"Cookie": f"{auth.COOKIE}={cookie}"}
    assert http(port, "GET", "/api/session", headers=jar)[0] == 200
    new = settings_mod.generate_pin()
    while new == old:
        new = settings_mod.generate_pin()
    h.send(UpdateSettings(web_pin=new))  # "New PIN" in the desktop
    assert h.service.web_pin() == new
    status, body, _ = http(port, "GET", "/api/session", headers=jar)
    assert status == 401 and body["error"]["code"] == "session_expired"  # type: ignore[index]
    assert http(port, "POST", "/api/login", json={"pin": old})[0] == 401
    assert http(port, "POST", "/api/login", json={"pin": new})[0] == 200


def test_clearing_the_pin_while_on_makes_a_new_one(core: Callable[..., Harness]) -> None:
    h = core(web_port=free_port(), web_interface_enabled=True)
    old = h.service.web_pin()
    assert old
    h.send(UpdateSettings(web_pin=""))
    new = h.service.web_pin()
    assert settings_mod.check_pin(new) == new and len(new) == 6  # never on without a PIN


def test_pin_made_at_start_is_saved_and_never_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    file = tmp_path / "config.toml"
    port = free_port()
    s = Settings(web_interface_enabled=True, web_bind=LOCAL, web_port=port)
    settings_mod.save_settings(file, settings_mod.StoredSettings(s, ""))
    caplog.set_level(logging.DEBUG)
    deps = CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=WebListener)
    service = CoreService(deps, settings_file=file)
    service.start()
    try:
        pin = service.web_pin()
        assert pin and settings_mod.load_settings(file).web_pin == pin
        events: list[object] = []
        service.subscribe(events.append)
        assert service.flush()
        assert http(port, "POST", "/api/login", json={"pin": "0" * 12})[0] == 401
        assert http(port, "POST", "/api/login", json={"pin": pin})[0] == 200
    finally:
        service.shutdown()
    assert pin not in caplog.text
    assert all(pin not in repr(e) for e in events)


def test_a_wrong_pin_is_never_logged(
    core: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    port = free_port()
    core(web_port=port, web_interface_enabled=True)
    caplog.set_level(logging.DEBUG)
    for _ in range(auth.FREE_FAILURES + 2):
        http(port, "POST", "/api/login", json={"pin": "97531864"})
    assert "97531864" not in caplog.text
    assert "throttled" in caplog.text


# ---- merged from test_web_auth_tester.py -----------------------------------------------
# M7.4 tester additions: throttle, Origin/Host, path and cookie bypass, refused PIN change.


async def test_forwarded_headers_do_not_change_the_throttled_address(
    client: TestClient,
) -> None:
    for i in range(auth.FREE_FAILURES + 1):
        await login(client, "1111", **{"X-Forwarded-For": f"10.0.0.{i}", "X-Real-IP": f"9.9.9.{i}"})
    r = await login(client, PIN, **{"X-Forwarded-For": "203.0.113.7", "Forwarded": "for=1.2.3.4"})
    await error(r, 429, "login_throttled")


async def test_concurrent_bad_logins_all_count(guard: Auth) -> None:
    async def bad() -> str:
        try:
            await guard.login("a", "0000")
        except Exception as exc:
            return type(exc).__name__
        return "ok"

    got = await asyncio.gather(*(bad() for _ in range(20)))
    # 4 reach the check (3 free + the one that starts the backoff), the rest are throttled
    assert got.count("PinWrongError") == auth.FREE_FAILURES + 1
    assert got.count("LoginThrottledError") == 20 - auth.FREE_FAILURES - 1
    assert "ok" not in got


async def test_concurrent_right_pins_make_distinct_sessions(guard: Auth) -> None:
    sessions = await asyncio.gather(*(guard.login("a", PIN) for _ in range(10)))
    assert len({s.sid for s in sessions}) == 10 and len({s.csrf for s in sessions}) == 10


async def test_throttle_does_not_extend_while_waiting(guard: Auth, clock: Clock) -> None:
    for _ in range(auth.FREE_FAILURES + 1):
        with pytest.raises(PinWrongError):
            await guard.login("a", "0000")
    until = guard._failures["a"].until
    for _ in range(10):  # hammering while throttled neither counts nor extends
        with pytest.raises(LoginThrottledError):
            await guard.login("a", "0000")
    assert guard._failures["a"].until == until and guard._failures["a"].count == 4


@pytest.mark.parametrize(
    "path",
    ["/%61pi/session", "/api/../api/session", "/api/session/", "/API/session"],
)
async def test_path_variants_never_answer_with_a_session_payload(
    client: TestClient, path: str
) -> None:
    r = await client.get(path, headers={"Origin": origin(client)})
    assert "csrf_token" not in await r.text()
    assert r.status in (401, 404)


async def test_two_cookies_or_a_forged_mac_never_sign_in(client: TestClient) -> None:
    cookie, _ = await signed_in(client)
    sid = cookie.partition(".")[0]
    for header in [
        f"{auth.COOKIE}={cookie}; {auth.COOKIE}=bad",
        f"{auth.COOKIE}={sid}.{'A' * 43}",
        f"{auth.COOKIE}={cookie}{cookie}",
        f"{auth.COOKIE}={cookie[:-1]}",
        f"{auth.COOKIE}={sid}",
    ]:
        r = await client.get("/api/session", headers={"Cookie": header})
        assert r.status == 401 and "csrf_token" not in await r.text(), header


async def test_a_cookie_replayed_after_logout_is_refused(client: TestClient) -> None:
    cookie, csrf = await signed_in(client)
    h = {"Origin": origin(client), auth.CSRF_HEADER: csrf}
    assert (
        await client.post("/api/logout", cookies={auth.COOKIE: cookie}, headers=h)
    ).status == 200
    for _ in range(2):
        r = await client.post("/api/logout", cookies={auth.COOKIE: cookie}, headers=h)
        await error(r, 401, "session_expired")


async def test_csrf_in_the_query_string_is_not_accepted(client: TestClient) -> None:
    cookie, csrf = await signed_in(client)
    r = await client.post(
        f"/api/logout?csrf_token={csrf}&X-CSRF-Token={csrf}",
        cookies={auth.COOKIE: cookie},
        headers={"Origin": origin(client)},
    )
    await error(r, 403, "csrf_invalid")
    r = await client.post(
        "/api/logout",
        cookies={auth.COOKIE: cookie},
        headers={"Origin": origin(client), auth.CSRF_HEADER: "a" * 5000},
    )
    await error(r, 403, "csrf_invalid")


async def test_origin_and_host_variants_over_the_wire(client: TestClient) -> None:
    good = origin(client)
    host = f"{client.host}:{client.port}"
    bad_origins = [
        good.upper(),  # scheme case is fine, host case too; the port stays: see below
        f"http://{client.host}.:{client.port}",
        f"http://{client.host}:{client.port + 1}",
        f"https://{client.host}:{client.port}",
        f"http://u@{client.host}:{client.port}",
        f"{good}/x",
        "http://[::1]:1",
        "null",
        "file://",
        "",
    ]
    for o in bad_origins:
        r = await client.post("/api/login", json={"pin": PIN}, headers={"Origin": o})
        if o == good.upper():  # URL() lower-cases scheme and host: an equal origin
            assert r.status == 200
        else:
            await error(r, 403, "origin_rejected")
    # hostile Origin equal to a spoofed Host: DNS rebinding (documented), the PIN is still needed
    r = await client.post(
        "/api/login",
        json={"pin": "0000"},
        headers={"Origin": "http://evil.example", "Host": "evil.example"},
    )
    await error(r, 401, "pin_wrong")
    # Origin of the real host with a spoofed other Host is refused
    r = await client.post(
        "/api/login",
        json={"pin": PIN},
        headers={"Origin": f"http://{host}", "Host": "evil.example"},
    )
    await error(r, 403, "origin_rejected")


async def test_two_origin_headers_are_not_a_bypass(client: TestClient) -> None:
    async with aiohttp.ClientSession() as s:
        r = await s.post(
            f"http://{client.host}:{client.port}/api/login",
            json={"pin": PIN},
            headers=[("Origin", "http://evil.example"), ("Origin", origin(client))],  # type: ignore[arg-type]
        )
        assert r.status in (200, 403, 400)
        if r.status == 200:  # first value is what aiohttp reads
            pytest.fail("the hostile first Origin was ignored")


def test_a_refused_settings_change_keeps_the_old_pin(core: Callable[..., Harness]) -> None:
    port = free_port()
    h = core(web_port=port, web_interface_enabled=True)
    old = h.service.web_pin()
    _, _, cookie = http(port, "POST", "/api/login", json={"pin": old})
    assert cookie
    new = settings_mod.generate_pin()
    while new == old:
        new = settings_mod.generate_pin()
    with taken_port() as taken:
        h.send(UpdateSettings(web_pin=new, web_port=taken))
    assert h.errors() == ["web_port_in_use"]
    assert h.service.web_pin() == old
    assert settings_mod.check_pin(old) == old
    assert http(port, "POST", "/api/login", json={"pin": new})[0] == 401
    assert http(port, "POST", "/api/login", json={"pin": old})[0] == 200


def test_a_refused_turn_on_keeps_no_pin_and_the_listener_has_none(
    core: Callable[..., Harness],
) -> None:
    with taken_port() as taken:
        h = core(web_port=taken)
        h.send(UpdateSettings(web_interface_enabled=True))
    assert h.errors() == ["web_port_in_use"]
    assert h.service.web_pin() == ""


def test_pin_is_not_in_snapshot_or_events(core: Callable[..., Harness]) -> None:
    h = core(web_port=free_port())
    h.send(UpdateSettings(web_interface_enabled=True))
    pin = h.service.web_pin()
    h.send(UpdateSettings(web_pin="135790"))
    new = h.service.web_pin()
    blob = repr(h.service.snapshot()) + repr(h.events)
    assert pin not in blob and new not in blob


async def test_double_slash_path_over_a_raw_socket(client: TestClient) -> None:
    reader, writer = await asyncio.open_connection(client.host, client.port)
    writer.write(
        f"GET //api/session HTTP/1.1\r\nHost: {client.host}:{client.port}\r\n\r\n".encode()
    )
    head = (await reader.read(4096)).decode()
    writer.close()
    assert head.split()[1] in ("401", "404") and "csrf_token" not in head
