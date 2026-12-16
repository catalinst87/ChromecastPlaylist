"""Authentication and request safety of the web interface (M7.4, ``assets/docs/api.md`` section 3).

:class:`Auth` holds the PIN, the sessions and the failed-login counts of one ``WebListener``.
It lives as long as the listener object, so a restart of the listener ends every session (the
sessions are dropped) while their cookies, signed with the in-memory key, still read as
``session_expired``. :func:`guard` is the middleware that checks ``Origin``, the session and the
CSRF token on every ``/api/`` route; the login, logout and session routes are below it.
"""

import base64
import hashlib
import hmac
import logging
import math
import secrets
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

from aiohttp import web
from yarl import URL

from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    ConfigError,
    CsrfInvalidError,
    InvalidDataError,
    LoginThrottledError,
    MethodNotAllowedError,
    NotSignedInError,
    OriginRejectedError,
    PinWrongError,
    RequestTooLargeError,
    RouteNotFoundError,
    SessionExpiredError,
    user_text,
)
from chromecastplaylist.web import wire

log = logging.getLogger(__name__)

COOKIE: Final = "cp_session"
CSRF_HEADER: Final = "X-CSRF-Token"
SESSION_MAX_AGE_S: Final = 30 * 24 * 3600  # the cookie's Max-Age; the server ends it then too
MAX_SESSIONS: Final = 64  # a new login past this ends the oldest session
FREE_FAILURES: Final = 3  # failed logins per address before the backoff starts
MAX_DELAY_S: Final = 300.0  # the backoff doubles from 1 s up to this
FORGET_AFTER_S: Final = 3600.0  # an address with no failure for this long starts from zero
MAX_ADDRESSES: Final = 4096  # failure records kept; past it the stalest is dropped
CLOSE_SESSION_ENDED: Final = 4401  # WebSocket close code (api.md 8.1)
_SAFE_METHODS: Final = frozenset({"GET", "HEAD"})
_LOGIN: Final = "/api/login"
_STATUS: Final = {
    "not_signed_in": 401,
    "session_expired": 401,
    "pin_wrong": 401,
    "login_throttled": 429,
    "origin_rejected": 403,
    "csrf_invalid": 403,
    "invalid_data": 400,
    "protocol_version": 400,
    "manual_host_invalid": 400,
    "route_not_found": 404,
    "thumbnail_not_found": 404,
    "webstream_image_not_found": 404,
    "method_not_allowed": 405,
    "request_too_large": 413,
    "command_not_allowed": 403,
    "setting_not_allowed": 403,
    "browse_path_invalid": 400,
    "browse_not_loadable": 400,
    "browse_unreadable": 403,
    "browse_not_found": 404,
    "playlist_not_found": 404,
    "playlist_item_not_found": 404,
    "playlist_name_invalid": 400,
    "subtitle_too_large": 413,
    "subtitle_unsupported": 415,
}


@dataclass(slots=True, eq=False)
class Session:
    """One signed-in browser. ``sockets``: its WebSockets (``web/ws.py`` adds them), closed
    with 4401 when the session ends."""

    sid: str
    csrf: str
    started: float
    sockets: weakref.WeakSet[web.WebSocketResponse] = field(default_factory=weakref.WeakSet)


SESSION: Final = web.RequestKey("session", Session)
"""The request's session, set by :func:`guard` on every ``/api/`` route that needs one."""


@dataclass(slots=True)
class _Failures:
    count: int = 0
    last: float = 0.0  # monotonic time of the last failure
    until: float = 0.0  # throttled before this monotonic time


def _digest(text: str) -> bytes:
    # equal-length digests, so compare_digest leaks neither content nor length
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()


def same(a: str, b: str) -> bool:
    """Constant-time comparison of two strings (any length, any code points)."""
    return hmac.compare_digest(_digest(a), _digest(b))


def origin_matches(origin: str, scheme: str, host: str) -> bool:
    """True when ``origin`` names the scheme, host and port of the ``Host`` header ``host``."""
    try:
        o, h = URL(origin), URL(f"{scheme}://{host}")
        bare = o.user is None and o.raw_path in ("", "/") and not o.raw_query_string
        return (
            bare
            and o.host is not None
            and (o.scheme, o.host, o.port)
            == (
                h.scheme,
                h.host,
                h.port,
            )
        )
    except ValueError:
        return False


class Auth:
    """PIN, sessions and login throttling. Runs on the listener's loop (the core loop)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._key = secrets.token_bytes(32)  # in memory only: a new process signs anew
        self._pin = ""  # "": nobody can sign in
        self._sessions: dict[str, Session] = {}
        self._failures: dict[str, _Failures] = {}

    # -- PIN and sessions ----------------------------------------------------------------

    async def set_pin(self, pin: str) -> None:
        """Use ``pin`` from now on; a different PIN ends every session."""
        if pin != self._pin:
            self._pin = pin
            await self.end_all()

    async def end_all(self) -> None:
        """End every session and close its sockets (4401)."""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            await _close_sockets(session)

    async def end(self, session: Session) -> None:
        """End ``session`` (logout) and close its sockets (4401)."""
        self._sessions.pop(session.sid, None)
        await _close_sockets(session)

    def _sign(self, sid: str) -> str:
        mac = hmac.new(self._key, sid.encode("ascii"), hashlib.sha256).digest()
        return f"{sid}.{base64.urlsafe_b64encode(mac).decode('ascii').rstrip('=')}"

    def cookie(self, session: Session) -> str:
        """The signed cookie value of ``session``."""
        return self._sign(session.sid)

    def session_of(self, cookie: str | None) -> Session:
        """The live session of a cookie value. Raises ``NotSignedInError`` (none, or not signed
        by this listener) or ``SessionExpiredError`` (signed, but ended)."""
        if not cookie:
            raise NotSignedInError("no session cookie")
        sid = cookie.partition(".")[0]
        if not sid.isascii() or not same(self._sign(sid), cookie):
            raise NotSignedInError("unknown session cookie")
        session = self._sessions.get(sid)
        if session is None:
            raise SessionExpiredError("the session ended")
        if self._clock() - session.started >= SESSION_MAX_AGE_S:
            del self._sessions[sid]
            raise SessionExpiredError("the session is too old")
        return session

    # -- login ---------------------------------------------------------------------------

    async def login(self, address: str, pin: str) -> Session:
        """A new session for a correct PIN. Raises ``LoginThrottledError`` while ``address`` is
        throttled (even for the right PIN) and ``PinWrongError``, which counts a failure."""
        now = self._clock()
        record = self._failures.get(address)
        if record is not None and now - record.last >= FORGET_AFTER_S:
            del self._failures[address]
            record = None
        if record is not None and now < record.until:
            raise LoginThrottledError(max(1, math.ceil(record.until - now)))
        if not self._pin or not same(pin, self._pin):
            self._fail(address, record, now)
            raise PinWrongError("wrong PIN")
        self._failures.pop(address, None)
        if len(self._sessions) >= MAX_SESSIONS:
            await self.end(min(self._sessions.values(), key=lambda s: s.started))
        session = Session(secrets.token_urlsafe(32), secrets.token_urlsafe(32), now)
        self._sessions[session.sid] = session
        return session

    def _fail(self, address: str, record: _Failures | None, now: float) -> None:
        if record is None:
            if len(self._failures) >= MAX_ADDRESSES:
                del self._failures[min(self._failures, key=lambda a: self._failures[a].last)]
            record = self._failures[address] = _Failures()
        record.count += 1
        record.last = now
        over = record.count - FREE_FAILURES
        if over > 0:
            record.until = now + min(2.0 ** (over - 1), MAX_DELAY_S)
            log.warning("web login throttled after %d failed attempts", record.count)


AUTH: Final = web.AppKey("auth", Auth)


async def _close_sockets(session: Session) -> None:
    for ws in list(session.sockets):
        await ws.close(code=CLOSE_SESSION_ENDED, message=b"session ended")


def error_body(exc: ChromecastPlaylistError, field_name: str | None = None) -> dict[str, object]:
    """The api.md section 4 error object for ``exc``; never its raw text."""
    body: dict[str, object] = {
        "code": exc.code,
        "message": user_text(exc.code),
        "field": field_name,
    }
    if isinstance(exc, LoginThrottledError):
        body["retry_after_s"] = exc.retry_after_s
    return body


def error_response(
    exc: ChromecastPlaylistError, field_name: str | None = None, status: int | None = None
) -> web.Response:
    """The api.md section 4 error response for ``exc``."""
    headers: dict[str, str] = {}
    if isinstance(exc, LoginThrottledError):
        headers["Retry-After"] = str(exc.retry_after_s)
    return wire.json_response(
        {"error": error_body(exc, field_name)},
        # config_invalid and its subclasses: a settings check failed (api.md 4)
        status=status or _STATUS.get(exc.code) or (400 if isinstance(exc, ConfigError) else 500),
        headers=headers,
    )


Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


@web.middleware
async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Origin, session and CSRF checks of every ``/api/`` route (api.md 3). Static files and
    ``/`` hold no user data and are not checked. Below the checks, aiohttp's 404, 405 and 413
    of an ``/api/`` request become api.md error bodies (M7.5.3)."""
    if not request.path.startswith("/api/"):
        return await handler(request)
    auth = request.app[AUTH]
    write = request.method not in _SAFE_METHODS
    upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
    try:
        origin = request.headers.get("Origin")
        if origin is None:
            if write or upgrade:
                raise OriginRejectedError("no Origin on a write or upgrade")
        elif not origin_matches(origin, request.scheme, request.host):
            raise OriginRejectedError("Origin does not match Host")
        if (request.method, request.path) != ("POST", _LOGIN):
            session = auth.session_of(request.cookies.get(COOKIE))
            if write and not same(request.headers.get(CSRF_HEADER, ""), session.csrf):
                raise CsrfInvalidError("missing or wrong CSRF token")
            request[SESSION] = session
    except ChromecastPlaylistError as exc:
        return error_response(exc)
    try:
        return await handler(request)
    except web.HTTPNotFound:
        return error_response(RouteNotFoundError("no such route"))
    except web.HTTPMethodNotAllowed as exc:
        response = error_response(MethodNotAllowedError("wrong method"))
        response.headers["Allow"] = exc.headers.get("Allow", "")
        return response
    except web.HTTPRequestEntityTooLarge:
        return error_response(RequestTooLargeError("body too large"))


async def _login(request: web.Request) -> web.Response:
    if request.content_type != "application/json":
        return error_response(InvalidDataError("not JSON"), status=415)
    try:
        data = await request.json()
    except ValueError:  # bad JSON or bad UTF-8
        return error_response(InvalidDataError("bad JSON"))
    pin = data.get("pin") if isinstance(data, dict) else None
    if not isinstance(pin, str):
        return error_response(InvalidDataError("no PIN"), "pin")
    auth = request.app[AUTH]
    try:
        session = await auth.login(request.remote or "", pin)
    except ChromecastPlaylistError as exc:
        return error_response(exc, "pin" if isinstance(exc, PinWrongError) else None)
    response = wire.json_response({"csrf_token": session.csrf})
    response.set_cookie(
        COOKIE,
        auth.cookie(session),
        max_age=SESSION_MAX_AGE_S,
        path="/",
        httponly=True,
        samesite="Strict",
    )
    return response


async def _logout(request: web.Request) -> web.Response:
    await request.app[AUTH].end(request[SESSION])
    response = wire.json_response({"ok": True})
    response.del_cookie(COOKIE, path="/", httponly=True, samesite="Strict")
    return response


async def _session(request: web.Request) -> web.Response:
    return wire.json_response({"csrf_token": request[SESSION].csrf})


def add_routes(app: web.Application) -> None:
    """The M7.4 routes and :func:`guard`; ``app[AUTH]`` must be set before it starts."""
    app.middlewares.append(guard)
    app.router.add_post(_LOGIN, _login)
    app.router.add_post("/api/logout", _logout)
    app.router.add_get("/api/session", _session)
