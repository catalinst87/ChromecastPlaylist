"""The WebSocket state stream ``GET /api/ws`` (M7.6, ``assets/docs/api.md`` section 8).

A socket gets the web snapshot (``seq`` 0), then every core event after the core's throttle, each
frame with the next ``seq``. Client frames are commands (decoded and checked like the REST routes)
or ``resync``; each gets one ``reply``. Frames to send wait in a per-socket :class:`Client` queue,
filled without blocking from the core's subscription and emptied by the socket's own sender task,
so a slow socket never holds up the core or the other sockets. A full queue is dropped for one
fresh snapshot; a second overflow within ``OVERFLOW_WINDOW_S`` closes the socket with 4408 only
when the sender is stuck in the same send since the first one (a stalled client). Every heartbeat
the socket's session is checked again; an ended or too old one closes the socket with 4401.
"""

import asyncio
import contextlib
import dataclasses
import logging
import time
import weakref
from collections import deque
from collections.abc import Callable
from typing import Any, ClassVar, Final

from aiohttp import WSCloseCode, WSMsgType, web

from chromecastplaylist.core import commands as c
from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    CommandNotAllowedError,
    InvalidDataError,
    ManualHostError,
    OriginRejectedError,
    ProtocolVersionError,
)
from chromecastplaylist.core.events import Event, Snapshot
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.core.messages import PROTOCOL_VERSION, Message, decode, loads
from chromecastplaylist.web import wire
from chromecastplaylist.web.api import (
    CORE,
    Refused,
    WebCore,
    check_command,
    field_of,
    settings_command,
    web_event,
)
from chromecastplaylist.web.auth import (
    AUTH,
    CLOSE_SESSION_ENDED,
    COOKIE,
    SESSION,
    error_body,
    error_response,
)

log = logging.getLogger(__name__)

PATH: Final = "/api/ws"
HEARTBEAT_S: Final = 45.0
MAX_FRAME_BYTES: Final = 64 * 1024  # bigger: aiohttp closes with 1009
QUEUE_FRAMES: Final = 256
OVERFLOW_WINDOW_S: Final = 10.0
CLOSE_TOO_FAR_BEHIND: Final = 4408
MAX_REQ_CHARS: Final = 64
FIRST_SNAPSHOT_TIMEOUT_S: Final = 10.0
SOCKETS: Final = web.AppKey("sockets", weakref.WeakSet[web.WebSocketResponse])
"""Every open WebSocket of the app; closed on shutdown (M7.3.4)."""

REFUSED: Final = frozenset(
    cls.TYPE
    for cls in (
        c.LoadFiles,
        c.AddItems,
        c.PlayNext,
        c.ImportFolder,
        c.ImportM3U,
        c.ExportM3U,
        c.AddExternalSubtitle,
        c.ShowEpisodeTab,
    )
)
"""Commands a socket may not send (api.md 6, ``no``): paths come only through ``POST /api/load``
and the subtitle upload. ``update_settings`` goes through the allow-list (:class:`_Settings`)."""


@dataclasses.dataclass(frozen=True, slots=True)
class Resync(Message):
    """Client frame: send a fresh snapshot (api.md 8.4)."""

    TYPE: ClassVar[str] = "resync"


@dataclasses.dataclass(frozen=True, slots=True)
class _Settings(Message):
    """An ``update_settings`` frame: ``decode`` checks only ``v``; the fields go through the
    allow-list of ``api.settings_command`` (api.md 7.7, 8.3)."""

    TYPE: ClassVar[str] = c.UpdateSettings.TYPE


_FRAME_KEYS: Final = frozenset({"v", "type", "req"})

_FRAMES: Final[dict[str, type[Message]]] = {
    **{name: cls for name, cls in c.COMMANDS.items() if name not in REFUSED},
    Resync.TYPE: Resync,
    _Settings.TYPE: _Settings,
}

Item = Event | dict[str, Any]
"""A queued frame: an event (encoded when sent) or a ready ``reply``."""


def reply(
    req: str | None, exc: ChromecastPlaylistError | None = None, field: str | None = None
) -> dict[str, Any]:
    """The ``reply`` frame (without ``seq``) for one client frame."""
    frame: dict[str, Any] = {"v": PROTOCOL_VERSION, "type": "reply", "req": req, "ok": exc is None}
    if exc is not None:
        frame["error"] = error_body(exc, field)
    return frame


def answer(
    core: WebCore, text: str | bytes, later: Callable[[Item], None] | None = None
) -> list[Item]:
    """The frames that answer one client frame; a valid command is dispatched to ``core``.

    With ``later``, an accepted ``create_playlist`` is answered through ``later`` once the core
    has run it, with the new ``playlist_id`` (null: not created) in the reply (M7.21.4)."""
    data: object = None
    req: str | None = None
    try:
        data = loads(text)
        if not isinstance(data, dict):
            raise InvalidDataError("frame: expected an object")
        tag = data.get("req")
        if tag is not None and not (isinstance(tag, str) and len(tag) <= MAX_REQ_CHARS):
            raise InvalidDataError("frame.req: expected a string of at most 64 characters")
        req = tag
        try:
            message = decode(data, _FRAMES)
        except ProtocolVersionError:
            raise
        except InvalidDataError:
            name = data.get("type")
            if isinstance(name, str) and name in REFUSED:  # a list or dict is unhashable
                raise CommandNotAllowedError("command not allowed on the socket") from None
            raise
        if isinstance(message, Resync):
            return [core.snapshot(), reply(req)]
        if isinstance(message, _Settings):
            fields = {k: v for k, v in data.items() if k not in _FRAME_KEYS}
            message = settings_command(fields, core.snapshot().settings)
        command: c.Command = message  # type: ignore[assignment]  # every other frame is one
        check_command(command)
        if later is not None and isinstance(command, c.CreatePlaylist):

            def created(playlist_id: str | None) -> None:
                later({**reply(req), "playlist_id": playlist_id})

            if not core.dispatch(command, created):
                raise ChromecastPlaylistError("the core is not running")
            return []
        if not core.dispatch(command):
            raise ChromecastPlaylistError("the core is not running")
    except ManualHostError as exc:
        return [reply(req, exc, "host")]
    except Refused as refused:
        return [reply(req, refused.error, refused.field)]
    except InvalidDataError as exc:
        owner = data.get("type") if isinstance(data, dict) else None
        name = field_of(exc, "message") or field_of(exc, "frame")
        if name is None and isinstance(owner, str):
            name = field_of(exc, owner)
        return [reply(req, exc, name)]
    except ChromecastPlaylistError as exc:
        return [reply(req, exc)]
    return [reply(req)]


class Client:
    """The send queue of one socket. :meth:`push` never blocks (core side); :meth:`run` sends."""

    def __init__(
        self,
        ws: web.WebSocketResponse,
        snapshot: Callable[[], Snapshot],
        *,
        limit: int = QUEUE_FRAMES,
        window: float = OVERFLOW_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ws = ws
        self._snapshot = snapshot
        self._limit = limit
        self._window = window
        self._clock = clock
        self._items: deque[Item] = deque()
        self._wake = asyncio.Event()
        self._seq = 0
        self._overflow_at: float | None = None
        self._taken = 0  # frames the sender took from the queue: its progress
        self._taken_at_overflow = 0
        self._sending = False
        self._closing: asyncio.Task[bool] | None = None
        self.ready = asyncio.Event()
        """Set when the first snapshot is queued: client frames are read only after it."""

    def push(self, item: Item) -> None:
        """Queue ``item``. A full queue is replaced by one fresh snapshot, or the socket is
        closed with 4408 when it was full already within ``window`` seconds and the sender has
        been stuck in one send since then (a stalled client, not a flooded one)."""
        if self._closing is not None:
            return
        if len(self._items) >= self._limit:
            self._items.clear()
            now = self._clock()
            stalled = self._sending and self._taken == self._taken_at_overflow
            if stalled and self._overflow_at is not None and now - self._overflow_at < self._window:
                log.info("a web socket stalled; closing it")
                self._closing = asyncio.ensure_future(
                    self._ws.close(code=CLOSE_TOO_FAR_BEHIND, message=b"too far behind")
                )
                return
            self._overflow_at = now
            self._taken_at_overflow = self._taken
            item = self._snapshot()
        if isinstance(item, Snapshot):
            self.ready.set()
        self._items.append(item)
        self._wake.set()

    async def run(self) -> None:
        """Send queued frames in order, each with the next ``seq``, until the socket goes."""
        try:
            while True:
                while not self._items:
                    self._wake.clear()
                    await self._wake.wait()
                item = self._items.popleft()
                self._taken += 1
                frame = web_event(item) if isinstance(item, Event) else item
                frame["seq"] = self._seq
                self._seq += 1
                self._sending = True
                await self._ws.send_str(wire.dumps(frame))
                self._sending = False
        except ConnectionError:
            pass  # the socket closed; the handler cleans up
        except Exception:
            log.exception("the web socket sender failed")
            await self._ws.close(code=WSCloseCode.INTERNAL_ERROR)


def _same_session(request: web.Request) -> bool:
    try:
        return request.app[AUTH].session_of(request.cookies.get(COOKIE)) is request[SESSION]
    except ChromecastPlaylistError:
        return False


async def _check_session(request: web.Request, ws: web.WebSocketResponse) -> None:
    """Close ``ws`` with 4401 at the first heartbeat tick its session has ended (logout, new PIN,
    30-day limit). Logout and a new PIN close it at once already; this catches the age limit."""
    while not ws.closed:
        await asyncio.sleep(HEARTBEAT_S)
        if not _same_session(request):
            log.info("a web socket's session ended; closing it")
            await ws.close(code=CLOSE_SESSION_ENDED, message=b"session ended")
            return


async def _handle(request: web.Request) -> web.StreamResponse:
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT_S, max_msg_size=MAX_FRAME_BYTES)
    if not ws.can_prepare(request).ok:
        return error_response(InvalidDataError("not a WebSocket upgrade"))
    # the guard requires Origin when it sees an upgrade; checked again for any upgrade aiohttp takes
    if "Origin" not in request.headers:
        return error_response(OriginRejectedError("no Origin on the upgrade"))
    await ws.prepare(request)
    if not _same_session(request):  # ended while upgrading
        await ws.close(code=CLOSE_SESSION_ENDED, message=b"session ended")
        return ws
    request[SESSION].sockets.add(ws)
    request.app[SOCKETS].add(ws)
    core = request.app[CORE]
    client = Client(ws, core.snapshot)
    loop = asyncio.get_running_loop()

    def deliver(event: Event) -> None:  # on the core thread
        post_to_loop(loop, client.push, event)

    try:
        unsubscribe = core.subscribe(deliver)
    except RuntimeError:
        await ws.close(code=WSCloseCode.INTERNAL_ERROR, message=b"core not running")
        return ws
    sender = asyncio.create_task(client.run())
    checker = asyncio.create_task(_check_session(request, ws))
    try:
        try:
            await asyncio.wait_for(client.ready.wait(), FIRST_SNAPSHOT_TIMEOUT_S)
        except TimeoutError:
            await ws.close(code=WSCloseCode.INTERNAL_ERROR, message=b"no snapshot")
            return ws
        async for msg in ws:
            if msg.type is WSMsgType.TEXT:
                for item in answer(core, msg.data, client.push):
                    client.push(item)
            elif msg.type is WSMsgType.BINARY:
                client.push(reply(None, InvalidDataError("binary frame")))
    finally:
        unsubscribe()
        for task in (sender, checker):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    return ws


def add_routes(app: web.Application) -> None:
    """``GET /api/ws``; ``app[CORE]`` must be set (``api.add_routes``)."""
    app.router.add_get(PATH, _handle)
