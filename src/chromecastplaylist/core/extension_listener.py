"""The browser extension listener (FT2.3): a third aiohttp listener, on ``127.0.0.1`` only.

Separate from the media server (Chromecast-facing) and from the web interface (phone-facing,
off by default): its own app, port and route table (architecture rule 6). It runs whenever the
desktop app runs, also with the web interface off. Only the ChromecastPlaylist extension talks
to it, over one WebSocket (``GET /ws``); the other end is ``extension/background.js``.

Pairing (FT2 decision 9, design 3.6): the extension sends ``pair_request {browser}``; the listener
answers ``pair_code {code, expires_s}`` and asks the desktop (``ExtensionState.request``); the
user compares the code and clicks Allow; the listener then stores a SHA-256 hash of a new random
token with the extension's ``chrome-extension://<id>`` origin and sends the token once
(``pair_result``). Later connections send ``hello {token}`` from that same origin. One browser is
paired at a time; a new pairing or Disconnect revokes the old token at once.

Trust boundary: the Host must be the loopback address and port, the Origin a
``chrome-extension://`` origin (a web page cannot set one), at most ``MAX_SOCKETS`` sockets,
``MAX_MESSAGE_BYTES`` per message, ``RATE_PER_S`` messages per second, a first message within
``HELLO_TIMEOUT_S``, and every message checked against ``_SCHEMA`` before it is used. The pairing
code and the token are secrets: never logged, never in an event, the snapshot or the web API
(the code reaches the desktop dialog only, through ``CoreService.extension_state``).
"""

import asyncio
import contextlib
import enum
import functools
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import time
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from aiohttp import WSCloseCode, WSMessage, WSMsgType, web

from chromecastplaylist.core.errors import (
    WebStreamExtensionOutdatedError,
    WebStreamListenError,
    WebStreamMessageInvalidError,
    WebStreamNotConnectedError,
    WebStreamPairBlockedError,
    WebStreamPairBusyError,
    WebStreamPairDeniedError,
    WebStreamPairExpiredError,
    WebStreamProtectedError,
    user_text,
)
from chromecastplaylist.core.webstream import CapturedStream, parse_stream_message

log = logging.getLogger(__name__)

HOST: Final = "127.0.0.1"  # loopback only: nothing outside this computer can connect
EXTENSION_PORT: Final = 8766  # fixed: the extension cannot find another (extension/config.js)
PROTOCOL: Final = 1  # the "v" of every message; another value is webstream_extension_outdated
BROWSERS: Final = ("Brave", "Chrome", "Edge", "Chromium")  # the extension's brand detection
CODE_ALPHABET: Final = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I (design 3.6)
CODE_LENGTH: Final = 6
PAIR_TTL_S: Final = 120.0  # a pairing request ends after 2 minutes
REFUSALS_TO_BLOCK: Final = 3  # requests not allowed (denied, expired, cancelled) ...
REFUSAL_WINDOW_S: Final = 600.0  # ... within 10 minutes block new requests ...
BLOCK_S: Final = 600.0  # ... for 10 minutes (webstream_pair_blocked)
HELLO_TIMEOUT_S: Final = 5.0  # a socket must say hello or ask to pair within this time
MAX_SOCKETS: Final = 4  # open sockets at once: the paired one, a pairing one, two spare
MAX_MESSAGE_BYTES: Final = 256 * 1024  # FT2.4 stream messages carry a 64 KB poster (design 10.7)
RATE_PER_S: Final = 20.0  # sustained messages per second per socket ...
RATE_BURST: Final = 40.0  # ... with this burst; more closes the socket
HEARTBEAT_S: Final = 20.0
CLOSE_TIMEOUT_S: Final = 2.0  # how long a close waits for the client's close reply
MAX_TOKEN_CHARS: Final = 64
PAIRING_KEY: Final = "webstream_pairing"  # store ``settings`` table key
CLOSE_ERROR: Final = 4000  # after an error frame
CLOSE_REPLACED: Final = 4001  # a newer connection of the paired extension took over
_ORIGIN: Final = re.compile(r"chrome-extension://[a-p]{32}")
_SHUTDOWN_TIMEOUT_S: Final = 2.0
_SOCKETS: Final = web.AppKey("sockets", weakref.WeakSet["_Conn"])

# type -> field -> expected: a type (exact; bool is not int), a tuple of allowed strings, or a
# maximum string length. Unknown keys are ignored (a newer extension may add optional fields).
_Rule = type | tuple[str, ...] | int
_SCHEMA: Final[Mapping[str, Mapping[str, _Rule]]] = {
    "hello": {"token": MAX_TOKEN_CHARS, "enabled": bool},  # token "": not paired, only asking
    "pair_request": {"browser": BROWSERS},
    "pair_cancel": {},
    "state": {"enabled": bool},
    "ping": {},
    "unpair": {},
    "stream": {"id": 64},  # deep field validation runs in core.webstream.parse_stream_message
    "switch_progress": {"id": 64, "step": ("opened", "capturing", "starting")},
    "switch_status": {
        "id": 64,
        "status": ("needs_click", "needs_tab", "needs_pick", "cancelled", "failed"),
    },
}


class _Stage(enum.Enum):
    NEW = enum.auto()  # nothing received yet: hello or pair_request
    PAIRING = enum.auto()  # waiting for the user's answer: pair_cancel, ping
    PAIRED = enum.auto()  # the paired extension: state, ping, unpair, stream, switch_*


_ALLOWED: Final[Mapping[_Stage, frozenset[str]]] = {
    _Stage.NEW: frozenset({"hello", "pair_request"}),
    _Stage.PAIRING: frozenset({"pair_cancel", "ping"}),  # ping keeps its service worker awake
    _Stage.PAIRED: frozenset(
        {"state", "ping", "unpair", "stream", "switch_progress", "switch_status"}
    ),
}


@dataclass(frozen=True, slots=True)
class Pairing:
    """The paired extension, as stored: its origin, browser name, the token's SHA-256 (hex) and
    when it was paired (UTC). The token itself is never stored."""

    origin: str
    browser: str
    token_sha256: str = field(repr=False)
    since: datetime


@dataclass(frozen=True, slots=True)
class PairRequest:
    """A pairing request waiting for the user: ``replaces`` names the paired browser it would
    replace. ``code`` is a secret for the desktop dialog only."""

    browser: str
    code: str = field(repr=False)
    replaces: str | None = None


@dataclass(frozen=True, slots=True)
class ExtensionState:
    """What the desktop shows (Qt-only, never in the snapshot or the web API).

    ``listening``: the listener runs. ``browser``/``since``: the paired browser (None: none).
    ``online``: the paired extension is connected now. ``enabled``: its on/off switch as it last
    said. ``request``: a pairing request waiting for Allow / Don't allow."""

    listening: bool = False
    browser: str | None = None
    since: datetime | None = None
    online: bool = False
    enabled: bool = True
    request: PairRequest | None = None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def parse_message(text: str) -> tuple[str, dict[str, object]]:
    """``(type, message)`` of one text frame; raises ``WebStreamExtensionOutdatedError`` for
    another protocol version and ``WebStreamMessageInvalidError`` for anything off-schema."""
    try:
        msg = json.loads(text)
    except (
        ValueError,
        RecursionError,
    ):  # RecursionError: nested too deep, still under the size cap
        raise WebStreamMessageInvalidError("not JSON") from None
    if not isinstance(msg, dict):
        raise WebStreamMessageInvalidError("not an object")
    version = msg.get("v")
    if type(version) is not int:
        raise WebStreamMessageInvalidError("no version")
    if version != PROTOCOL:
        raise WebStreamExtensionOutdatedError("another protocol version")
    kind = msg.get("type")
    rules = _SCHEMA.get(kind) if isinstance(kind, str) else None
    if rules is None or not isinstance(kind, str):
        raise WebStreamMessageInvalidError("unknown type")
    for name, rule in rules.items():
        value = msg.get(name)
        if isinstance(rule, type):
            ok = type(value) is rule
        elif isinstance(rule, tuple):
            ok = isinstance(value, str) and value in rule
        else:
            ok = isinstance(value, str) and len(value) <= rule
        if not ok:
            raise WebStreamMessageInvalidError(f"{kind}.{name}")  # the field, never the value
    return kind, msg


def load_pairing(conn: sqlite3.Connection) -> Pairing | None:
    """The stored pairing; None when there is none or it does not read back (logged)."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (PAIRING_KEY,)).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0])
        pairing = Pairing(
            origin=data["origin"],
            browser=data["browser"],
            token_sha256=data["token_sha256"],
            since=datetime.fromisoformat(data["since"]),
        )
    except (TypeError, ValueError, KeyError):
        log.warning("the stored browser extension pairing cannot be read; it is dropped")
        return None
    good = (
        _ORIGIN.fullmatch(pairing.origin) is not None
        and pairing.browser in BROWSERS
        and re.fullmatch(r"[0-9a-f]{64}", pairing.token_sha256) is not None
        and pairing.since.tzinfo is not None
    )
    if not good:
        log.warning("the stored browser extension pairing is not valid; it is dropped")
        return None
    return pairing


def save_pairing(conn: sqlite3.Connection, pairing: Pairing | None) -> None:
    if pairing is None:
        conn.execute("DELETE FROM settings WHERE key = ?", (PAIRING_KEY,))
        return
    value = json.dumps(
        {
            "origin": pairing.origin,
            "browser": pairing.browser,
            "token_sha256": pairing.token_sha256,
            "since": pairing.since.isoformat(),
        }
    )
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (PAIRING_KEY, value))


class _Conn:
    """One extension socket and its rate bucket."""

    def __init__(self, ws: web.WebSocketResponse, origin: str, now: float) -> None:
        self.ws = ws
        self.origin = origin
        self.stage = _Stage.NEW
        # a close asked for by another task, run by the socket's own handler (``_close_soon``)
        self.close_with: Callable[[], Awaitable[object]] | None = None
        self.kick = asyncio.Event()
        self.done = asyncio.Event()  # the handler has returned
        self.wants_status = False  # opt-in for tv_status pushes (FT2.7 panel E2/TV strip/A1/A2)
        self._tokens = RATE_BURST
        self._at = now

    def take(self, now: float) -> bool:
        """One message's worth of the bucket; False: over the rate."""
        self._tokens = min(RATE_BURST, self._tokens + (now - self._at) * RATE_PER_S)
        self._at = now
        if self._tokens < 1:
            return False
        self._tokens -= 1
        return True


@dataclass(slots=True)
class _Pending:
    conn: _Conn
    request: PairRequest
    timer: asyncio.TimerHandle


SavePairing = Callable[[Pairing | None], Awaitable[None]]
StreamHandler = Callable[[CapturedStream], Awaitable[str | None] | str | None]
EventHandler = Callable[[str, Mapping[str, object]], None]


async def _no_save(_pairing: Pairing | None) -> None:
    return None


class ExtensionListener:
    """Run on the core loop: ``await start(pairing, save)``, ``await stop()``.

    ``watcher`` (set by the core for the desktop) is called on the loop with the new
    :class:`ExtensionState` after every change. ``save`` persists the pairing (the core's store);
    a failed save is logged and the pairing still holds for this run."""

    def __init__(
        self,
        port: int = EXTENSION_PORT,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._port = port
        self._clock = clock
        self._runner: web.AppRunner | None = None
        self._pairing: Pairing | None = None
        self._save: SavePairing = _no_save
        self._active: _Conn | None = None  # the paired extension's socket
        self._pending: _Pending | None = None
        self._refusals: deque[float] = deque()
        self._blocked_until = 0.0
        self._enabled = True
        self.state = ExtensionState()
        self.last_stream: CapturedStream | None = None  # in memory only; cleared on stop/disconnect
        self.watcher: Callable[[ExtensionState], None] | None = None
        self.on_stream: StreamHandler | None = None
        self.on_event: EventHandler | None = None

    @property
    def port(self) -> int | None:
        """The port listened on (tests start at port 0); None when stopped."""
        if self._runner is None:
            return None
        port: int = self._runner.addresses[0][1]
        return port

    async def start(self, pairing: Pairing | None = None, save: SavePairing = _no_save) -> None:
        """Listen on ``127.0.0.1``; raises ``WebStreamListenError`` when the port is taken."""
        if self._runner is not None:
            raise RuntimeError("the extension listener is already listening")
        self._pairing, self._save = pairing, save
        app = web.Application(client_max_size=1024)  # no request bodies: the socket only
        app[_SOCKETS] = weakref.WeakSet()
        app.router.add_get("/ws", self._socket)
        app.on_shutdown.append(self._close_sockets)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=_SHUTDOWN_TIMEOUT_S)
        await runner.setup()
        try:
            await web.TCPSite(runner, HOST, self._port).start()
        except OSError as exc:
            await runner.cleanup()
            log.warning("the browser extension listener cannot listen: errno %s", exc.errno)
            self._publish()
            raise WebStreamListenError("the extension port is not usable") from None
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        log.info("browser extension listener on port %d", self.port)
        self._publish()

    async def stop(self) -> None:
        """Close every socket and stop listening; a no-op when stopped."""
        runner, self._runner = self._runner, None
        if runner is None:
            return
        self._end_request(None)
        await runner.cleanup()
        self._active = None
        self.last_stream = None
        self._publish()
        log.info("browser extension listener stopped")

    # ---- desktop calls (on the loop) --------------------------------------------------------

    async def answer(self, allow: bool) -> None:
        """The user's answer to the waiting request (a no-op when none waits)."""
        pending = self._pending
        if pending is None:
            return
        if not allow:
            self._end_request(WebStreamPairDeniedError.code)
            return
        self._pending = None
        pending.timer.cancel()
        conn = pending.conn
        token = secrets.token_urlsafe(32)
        self._pairing = Pairing(
            origin=conn.origin,
            browser=pending.request.browser,
            token_sha256=token_hash(token),
            since=datetime.now(UTC),
        )
        old = self._active
        self._active = None
        if old is not None:  # its token is revoked now
            _close_soon(old, lambda: self._fail(old, WebStreamNotConnectedError.code))
        await self._persist()
        conn.stage = _Stage.PAIRED
        self._active = conn
        self._enabled = True
        log.info("browser extension paired (%s)", pending.request.browser)
        self._publish()
        await self._send(conn, {"type": "pair_result", "token": token})

    async def disconnect(self) -> None:
        """Forget the pairing (revoke the token) and close the paired socket."""
        if self._pairing is None:
            return
        self._pairing = None
        active, self._active = self._active, None
        self.last_stream = None
        log.info("browser extension disconnected")
        await self._persist()
        self._publish()
        if active is not None:
            _close_soon(active, lambda: self._fail(active, WebStreamNotConnectedError.code))

    async def send_command(self, message: dict[str, object]) -> bool:
        """Send one protocol message to the paired online extension (False if offline or off)."""
        conn = self._active
        if conn is None or conn.ws.closed or not self._enabled:
            return False
        await self._send(conn, message)
        return True

    @property
    def wants_status(self) -> bool:
        """True when the active paired socket opted into ``tv_status`` updates."""
        conn = self._active
        return conn is not None and not conn.ws.closed and self._enabled and conn.wants_status

    async def send_status(self, message: dict[str, object]) -> bool:
        """Push a ``tv_status`` update only when the paired extension opted in."""
        conn = self._active
        if conn is None or conn.ws.closed or not self._enabled or not conn.wants_status:
            return False
        await self._send(conn, message)
        return True

    # ---- the socket -------------------------------------------------------------------------

    async def _socket(self, request: web.Request) -> web.StreamResponse:
        origin = request.headers.get("Origin", "")
        sockets = request.app[_SOCKETS]
        if request.host != f"{HOST}:{self.port}" or _ORIGIN.fullmatch(origin) is None:
            log.debug("browser extension listener: refused a connection (host or origin)")
            raise web.HTTPForbidden()
        if len(sockets) >= MAX_SOCKETS:
            log.debug("browser extension listener: refused a connection (too many)")
            raise web.HTTPServiceUnavailable()
        ws = web.WebSocketResponse(
            timeout=CLOSE_TIMEOUT_S, heartbeat=HEARTBEAT_S, max_msg_size=MAX_MESSAGE_BYTES
        )
        await ws.prepare(request)
        conn = _Conn(ws, origin, self._clock())
        sockets.add(conn)
        timer = asyncio.get_running_loop().call_later(HELLO_TIMEOUT_S, self._hello_late, conn)
        try:
            while (msg := await _receive(conn)) is not None:
                if msg.type is not WSMsgType.TEXT:
                    await self._fail(conn, WebStreamMessageInvalidError.code)
                    break
                if not conn.take(self._clock()):
                    log.info("browser extension listener: a socket sent too fast; closed")
                    await self._fail(conn, WebStreamMessageInvalidError.code)
                    break
                try:
                    kind, data = parse_message(msg.data)
                    if kind not in _ALLOWED[conn.stage]:
                        raise WebStreamMessageInvalidError(f"{kind} now")
                    await self._handle(conn, kind, data)
                except (WebStreamMessageInvalidError, WebStreamExtensionOutdatedError) as exc:
                    log.info("browser extension listener: refused a message: %s", exc.code)
                    await self._fail(conn, exc.code)
                    break
        finally:
            timer.cancel()
            sockets.discard(conn)
            if self._pending is not None and self._pending.conn is conn:
                self._end_request(None)  # the extension went away (Cancel, panel closed)
            if self._active is conn:
                self._active = None
                log.info("browser extension offline")
                self._publish()
            conn.done.set()
        return ws

    async def _handle(self, conn: _Conn, kind: str, data: Mapping[str, object]) -> None:
        match kind:
            case "hello":
                conn.wants_status = data.get("status_updates") is True
                await self._hello(conn, str(data["token"]), data["enabled"] is True)
            case "pair_request":
                conn.wants_status = data.get("status_updates") is True
                await self._pair_request(conn, str(data["browser"]))
            case "pair_cancel":
                self._end_request(None)
            case "state":
                self._enabled = data["enabled"] is True
                self._publish()
            case "ping":
                await self._send(conn, {"type": "pong"})
            case "unpair":
                await self.disconnect()
            case "stream":
                await self._stream(conn, data)
            case "switch_progress" | "switch_status":
                if kind == "switch_status" and "code" in data:
                    raw_code = data["code"]
                    if raw_code is not None and (
                        not isinstance(raw_code, str) or len(raw_code) > 64
                    ):
                        raise WebStreamMessageInvalidError("switch_status.code")
                handler = self.on_event
                if handler is not None:
                    handler(kind, data)

    async def _stream(self, conn: _Conn, data: Mapping[str, object]) -> None:
        """Accept one captured stream (FT2.4) or answer with a refusal code without closing."""
        req_id = str(data["id"])
        try:
            req_id, stream = parse_stream_message(data)
        except WebStreamProtectedError as exc:
            log.info("browser extension listener: refused a protected stream")
            await self._send(
                conn,
                {
                    "type": "stream_ack",
                    "id": req_id,
                    "ok": False,
                    "code": exc.code,
                    "message": user_text(exc.code),
                },
            )
            return
        handler = self.on_stream
        if handler is not None:
            result = handler(stream)
            code = await result if isinstance(result, Awaitable) else result
            if code is not None:
                log.info("browser extension listener: stream refused (%s)", code)
                await self._send(
                    conn,
                    {
                        "type": "stream_ack",
                        "id": req_id,
                        "ok": False,
                        "code": code,
                        "message": user_text(code),
                    },
                )
                return
        self.last_stream = stream
        log.info(
            "browser extension stream received: %s (%s, %d variants, %d subtitles, %d episodes)",
            stream.domain,
            stream.kind,
            len(stream.variants),
            len(stream.subtitles),
            len(stream.episodes),
        )
        await self._send(conn, {"type": "stream_ack", "id": req_id, "ok": True})

    async def _hello(self, conn: _Conn, token: str, enabled: bool) -> None:
        pairing = self._pairing
        good = (
            pairing is not None
            and bool(token)
            and hmac.compare_digest(pairing.origin, conn.origin)
            and hmac.compare_digest(token_hash(token), pairing.token_sha256)
        )
        if pairing is None or not good:
            await self._fail(conn, WebStreamNotConnectedError.code)
            return
        old, self._active = self._active, conn
        conn.stage = _Stage.PAIRED
        self._enabled = enabled
        if old is not None and old is not conn:
            _close_soon(old, lambda: old.ws.close(code=CLOSE_REPLACED, message=b"replaced"))
        log.info("browser extension online (%s)", pairing.browser)
        self._publish()
        await self._send(conn, {"type": "welcome", "browser": pairing.browser})

    async def _pair_request(self, conn: _Conn, browser: str) -> None:
        now = self._clock()
        if now < self._blocked_until:
            await self._fail(conn, WebStreamPairBlockedError.code)
            return
        if self._pending is not None:
            await self._fail(conn, WebStreamPairBusyError.code)
            return
        replaces = self._pairing.browser if self._pairing is not None else None
        request = PairRequest(browser, new_code(), replaces)
        timer = asyncio.get_running_loop().call_later(
            PAIR_TTL_S, self._end_request, WebStreamPairExpiredError.code
        )
        self._pending = _Pending(conn, request, timer)
        conn.stage = _Stage.PAIRING
        log.info("browser extension asks to pair (%s)", browser)
        self._publish()
        await self._send(conn, {"type": "pair_code", "code": request.code, "expires_s": PAIR_TTL_S})

    def _end_request(self, code: str | None) -> None:
        """End the waiting request: refused with ``code`` (sent to its socket, which closes),
        or None (cancelled, socket gone, stop). Counts towards the block in every case."""
        pending, self._pending = self._pending, None
        if pending is None:
            return
        pending.timer.cancel()
        now = self._clock()
        self._refusals.append(now)
        while self._refusals and self._refusals[0] < now - REFUSAL_WINDOW_S:
            self._refusals.popleft()
        if len(self._refusals) >= REFUSALS_TO_BLOCK:
            self._refusals.clear()
            self._blocked_until = now + BLOCK_S
            log.warning("browser extension pairing blocked for %d s", int(BLOCK_S))
        log.info("browser extension pairing ended: %s", code or "cancelled")
        if not pending.conn.ws.closed:
            conn = pending.conn
            _close_soon(conn, lambda: self._fail(conn, code or WebStreamPairDeniedError.code))
        self._publish()

    def _hello_late(self, conn: _Conn) -> None:
        if conn.stage is _Stage.NEW and not conn.ws.closed:
            log.debug("browser extension listener: no hello in time; closed")
            _close_soon(conn, lambda: self._fail(conn, WebStreamMessageInvalidError.code))

    # ---- helpers ----------------------------------------------------------------------------

    async def _send(self, conn: _Conn, message: dict[str, object]) -> None:
        with contextlib.suppress(ConnectionError, RuntimeError):  # it closed meanwhile
            await conn.ws.send_str(json.dumps({"v": PROTOCOL, **message}))

    async def _fail(self, conn: _Conn, code: str) -> None:
        """Send ``error {code, message}`` and close the socket."""
        await self._send(conn, {"type": "error", "code": code, "message": user_text(code)})
        await conn.ws.close(code=CLOSE_ERROR, message=code.encode())

    async def _persist(self) -> None:
        try:
            await self._save(self._pairing)
        except Exception:  # the store logs its own detail; the pairing holds for this run
            log.warning("the browser extension pairing cannot be saved")

    def _publish(self) -> None:
        pairing = self._pairing
        self.state = ExtensionState(
            listening=self._runner is not None,
            browser=pairing.browser if pairing is not None else None,
            since=pairing.since if pairing is not None else None,
            online=self._active is not None,
            enabled=self._enabled,
            request=self._pending.request if self._pending is not None else None,
        )
        watcher = self.watcher
        if watcher is not None:
            try:
                watcher(self.state)
            except Exception:
                log.exception("the extension state watcher failed")

    @staticmethod
    async def _close_sockets(app: web.Application) -> None:
        open_conns = app[_SOCKETS]
        conns = list(open_conns)  # a copy: closing removes them from the weak set
        for conn in conns:
            bye = functools.partial(
                conn.ws.close, code=WSCloseCode.GOING_AWAY, message=b"app closing"
            )
            _close_soon(conn, bye)
        if conns:  # the handlers close them; the server cancels what is left after this
            await asyncio.wait(
                [asyncio.ensure_future(c.done.wait()) for c in conns], timeout=CLOSE_TIMEOUT_S + 1
            )


def _close_soon(conn: _Conn, close: Callable[[], Awaitable[object]]) -> None:
    """Have ``conn``'s handler run ``close`` (it closes the socket); only the first one counts.
    aiohttp skips the close handshake when one task closes a socket another task reads, so the
    client's close reply fails and it sees 1006 instead of our code."""
    if conn.close_with is None:
        conn.close_with = close
        conn.kick.set()


async def _receive(conn: _Conn) -> WSMessage | None:
    """The next frame of ``conn``; None when the socket closed or a close was asked for (the
    close then runs here, in the handler's task)."""
    if conn.close_with is None:
        receive = asyncio.ensure_future(conn.ws.receive())
        kicked = asyncio.ensure_future(conn.kick.wait())
        try:
            either: list[asyncio.Future[Any]] = [receive, kicked]
            await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
        finally:
            receive.cancel()  # a no-op once it is done
            kicked.cancel()
        if conn.close_with is None:
            msg = receive.result()
            closing = (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED)
            return None if msg.type in closing else msg  # as ``async for msg in ws``
        await asyncio.wait([receive])  # the cancel has run: the socket is no longer read
    await conn.close_with()
    return None
