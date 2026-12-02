"""The only module that imports pychromecast (and zeroconf).

Everything else talks to a device through the :class:`CastAdapter` protocol and to discovery through
:class:`DeviceDiscovery`; tests use fakes. Findings behind the choices are in
``docs/spikes/m0-cast-findings.md`` and ``docs/decisions.md`` (Cast adapter rules).

Threads. pychromecast is blocking and calls back on its own threads. The adapter therefore runs
every blocking call in the loop's default executor and turns every callback into an immutable event
that it posts to the loop with ``call_soon_threadsafe`` (:func:`post_to_loop`). The listener set
with :meth:`CastAdapter.set_listener` is always called on the loop that ran ``connect()``, in the
order the device reported the events, and never for a connection that was already closed. Events of
a connection that ``connect()`` has not finished yet (pychromecast reports CONNECTED inside
``wait()``) are held and delivered once ``connect()`` has stored the connection, so a command sent
from the listener on CONNECTED works (M4.4 device run, D3); a failed connect drops them.

Generation tokens belong to the controller: this layer reports ``media_session_id`` and passes
events through unfiltered (including the spurious IDLE/INTERRUPTED for the old item after a load).
"""

import asyncio
import enum
import functools
import logging
import math
import threading
import time
import uuid as uuid_module
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import pychromecast
import zeroconf
from pychromecast import Chromecast
from pychromecast import error as pc_error
from pychromecast.controllers.media import (
    MEDIA_PLAYER_ERROR_CODES,
    MediaStatusListener,
)
from pychromecast.controllers.media import (
    MediaStatus as PcMediaStatus,
)
from pychromecast.controllers.receiver import CastStatus as PcCastStatus
from pychromecast.controllers.receiver import CastStatusListener
from pychromecast.discovery import AbstractCastListener, CastBrowser
from pychromecast.models import CastInfo, HostServiceInfo
from pychromecast.response_handler import WaitResponse
from pychromecast.socket_client import ConnectionStatus as PcConnectionStatus
from pychromecast.socket_client import ConnectionStatusListener

from chromecastplaylist.core.errors import (
    CastCommandError,
    CastConnectError,
    CastTimeoutError,
    InvalidDataError,
    NotConnectedError,
)
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.core.subtitle_style import SubtitleStyle

log = logging.getLogger(__name__)

DMR_APP_ID = "CC1AD845"  # Default Media Receiver: the app we cast to
# Subtitle track id. The receiver numbers its own VIDEO track 1 (or 2), so ids this low can collide.
DEFAULT_SUBTITLE_TRACK_ID = 100
CONNECT_TIMEOUT = 20.0
COMMAND_TIMEOUT = 10.0

_T = TypeVar("_T")


# --------------------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    """What discovery knows about a device (no capability profile; see ``device_manager``)."""

    uuid: str
    name: str
    host: str
    port: int
    model: str | None = None
    cast_type: str | None = None
    manufacturer: str | None = None


class StreamType(enum.StrEnum):
    BUFFERED = "BUFFERED"
    LIVE = "LIVE"


def _is_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


@dataclass(frozen=True, slots=True)
class TextTrack:
    """A WebVTT subtitle track, served with CORS (``MediaServer.add_subtitle``)."""

    track_id: int  # use DEFAULT_SUBTITLE_TRACK_ID and up: low ids collide with the receiver's own
    url: str
    language: str = "und"
    name: str | None = None

    def __post_init__(self) -> None:
        if not _is_id(self.track_id):
            raise InvalidDataError("TextTrack: track_id must be a positive int")
        if not self.url.startswith(("http://", "https://")):
            raise InvalidDataError("TextTrack: url must be http or https")


@dataclass(frozen=True, slots=True)
class LoadRequest:
    """One LOAD. Text tracks go in the LOAD; ``active_track_ids`` (0 or 1) shows from the start."""

    url: str
    content_type: str
    title: str | None = None
    start_position: float = 0.0
    autoplay: bool = True
    stream_type: StreamType = StreamType.BUFFERED
    tracks: tuple[TextTrack, ...] = ()
    active_track_ids: tuple[int, ...] = ()
    style: SubtitleStyle = field(default_factory=SubtitleStyle)  # the saved setting (M3.4.2)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tracks", tuple(self.tracks))
        object.__setattr__(self, "active_track_ids", tuple(self.active_track_ids))
        if not self.url.startswith(("http://", "https://")):
            raise InvalidDataError("LoadRequest: url must be http or https")
        if not self.content_type.strip():
            raise InvalidDataError("LoadRequest: content_type is empty")
        if not (math.isfinite(self.start_position) and self.start_position >= 0):
            raise InvalidDataError("LoadRequest: start_position must be finite and not negative")
        if not all(isinstance(t, TextTrack) for t in self.tracks):
            raise InvalidDataError("LoadRequest: tracks must be TextTrack")
        ids = [t.track_id for t in self.tracks]
        if len(set(ids)) != len(ids):
            raise InvalidDataError("LoadRequest: track ids must be unique")
        if len(self.active_track_ids) > 1 or not set(self.active_track_ids) <= set(ids):
            raise InvalidDataError("LoadRequest: at most one active track, from tracks")
        if not isinstance(self.style, SubtitleStyle):
            raise InvalidDataError("LoadRequest: style must be a SubtitleStyle")


class CastState(enum.StrEnum):
    IDLE = "IDLE"
    BUFFERING = "BUFFERING"
    PLAYING = "PLAYING"
    PAUSED = "PAUSED"
    UNKNOWN = "UNKNOWN"


class IdleReason(enum.StrEnum):
    FINISHED = "FINISHED"  # end of media: the only reason that advances the queue
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"  # also the spurious one for the old item after a new LOAD
    ERROR = "ERROR"
    OTHER = "OTHER"  # a reason this code does not know


@dataclass(frozen=True, slots=True)
class MediaStatus:
    """A media channel status. ``current_time`` is the value at ``received_at`` (monotonic)."""

    state: CastState
    idle_reason: IdleReason | None
    media_session_id: int | None
    current_time: float
    duration: float | None
    content_id: str | None
    active_track_ids: tuple[int, ...]
    playback_rate: float
    supports_seek: bool
    received_at: float


@dataclass(frozen=True, slots=True)
class ReceiverStatus:
    """The receiver (platform) status: which app runs, volume. ``app_id`` None means no app."""

    app_id: str | None
    display_name: str | None
    volume_level: float
    volume_muted: bool
    is_stand_by: bool | None

    @property
    def is_ours(self) -> bool:
        """False when another sender took the receiver over (decisions.md, takeover rule)."""
        return self.app_id == DMR_APP_ID


class ConnectionState(enum.StrEnum):
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DISCONNECTED = "DISCONNECTED"
    LOST = "LOST"  # socket lost; pychromecast keeps reconnecting by itself
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class ConnectionEvent:
    state: ConnectionState


class LoadFailureKind(enum.StrEnum):
    ERROR = "ERROR"  # raw ERROR message, e.g. detailedErrorCode 104 (HEVC/VP9)
    LOAD_FAILED = "LOAD_FAILED"  # raw LOAD_FAILED, e.g. a 404; usually without a code


@dataclass(frozen=True, slots=True)
class LoadFailure:
    kind: LoadFailureKind
    error_code: int | None
    meaning: str  # name of the code, "unknown" when absent


CastEvent = MediaStatus | ReceiverStatus | ConnectionEvent | LoadFailure
CastListener = Callable[[CastEvent], None]


# --------------------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------------------


class CastAdapter(Protocol):
    """One device. Commands raise subclasses of ``CastError``; none returns proof of success.

    Success is judged from the events (state ``PLAYING`` with a moving clock), because a blocking
    pychromecast command also returns normally on an ``INVALID_REQUEST`` reply.
    """

    def set_listener(self, listener: CastListener | None) -> None:
        """Receive events on the loop that runs ``connect()``. ``None`` stops delivery."""

    async def connect(self, device: DeviceInfo, *, wait_s: float | None = None) -> None:
        """Connect and wait until the device answered. ``CastConnectError`` on failure.

        ``wait_s`` (seconds) replaces the adapter's own connect timeout for this call (the
        core's reconnect attempts use a shorter one, ``ReconnectPolicy.attempt_timeout``).

        The connection events of this connect (CONNECTED included) reach the listener only once
        the adapter can serve commands such as ``request_status``.
        """

    async def load(self, request: LoadRequest) -> None:
        """Start the Default Media Receiver if another app runs, then send the LOAD."""

    async def play(self) -> None: ...

    async def pause(self) -> None: ...

    async def seek(self, position: float) -> None: ...

    async def stop(self) -> None:
        """Stop the media session; nothing happens when there is none."""

    async def set_volume(self, level: float) -> None: ...

    async def set_muted(self, muted: bool) -> None: ...

    async def set_active_tracks(self, track_ids: Sequence[int]) -> None:
        """Switch text tracks without a reload. The receiver shows at most one: 0 or 1 ids."""

    async def set_text_style(self, style: SubtitleStyle) -> None:
        """Change the subtitle look of the current media session (``EDIT_TRACKS_INFO``)."""

    async def request_status(self) -> None:
        """Ask the device for a media status (statuses are pushed only on changes)."""

    async def disconnect(self) -> None:
        """Close the connection. Idempotent. Sends no STOP and no app stop of its own.

        The device may still end the receiver app: on a Gen1 the app ended after a graceful
        disconnect of the sender that launched it (one observation, M4.4 device run 2; see
        decisions.md). Do not rely on the app surviving a ``disconnect()``.
        """


class DiscoveryKind(enum.StrEnum):
    ADDED = "added"
    UPDATED = "updated"
    REMOVED = "removed"


DiscoveryCallback = Callable[[DiscoveryKind, DeviceInfo], None]


class DeviceDiscovery(Protocol):
    """Continuous discovery. ``start``/``stop`` block; the callback runs on a foreign thread."""

    def start(self, on_change: DiscoveryCallback) -> None: ...

    def add_host(self, host: str) -> None:
        """Poll a device at this IP address as well (manual entry)."""

    def remove_host(self, host: str) -> None:
        """Stop polling an address given to :meth:`add_host` (unknown: no-op)."""

    def stop(self) -> None: ...


def check_position(position: float) -> None:
    """Argument check shared by every adapter: ``CastCommandError`` for a bad seek target."""
    if not (math.isfinite(position) and position >= 0):
        raise CastCommandError("seek: position must be finite and not negative")


def check_volume(level: float) -> None:
    if not 0.0 <= level <= 1.0:  # False for NaN too
        raise CastCommandError("set_volume: level must be between 0 and 1")


def check_tracks(track_ids: Sequence[int]) -> tuple[int, ...]:
    ids = tuple(track_ids)
    if len(ids) > 1 or not all(_is_id(i) for i in ids):
        raise CastCommandError("set_active_tracks: the receiver shows at most one text track")
    return ids


def load_message(request: LoadRequest) -> dict[str, Any]:
    """The LOAD message for ``request``: pychromecast's ``play_media`` layout, with a track list.

    ``play_media`` takes one subtitle only, so the message is built here and sent raw (M0.3 run D:
    a raw LOAD with ``tracks``, ``activeTrackIds`` and ``textTrackStyle`` is accepted).
    """
    metadata: dict[str, Any] = {}
    if request.title:
        metadata = {"title": request.title, "metadataType": 0}  # GENERIC
    media: dict[str, Any] = {
        "contentId": request.url,
        "streamType": str(request.stream_type),
        "contentType": request.content_type,
        "metadata": metadata,
    }
    message: dict[str, Any] = {
        "type": "LOAD",
        "media": media,
        "currentTime": request.start_position,
        "autoplay": request.autoplay,
        "customData": {},
    }
    if request.tracks:
        media["tracks"] = [
            {
                "trackId": t.track_id,
                "trackContentId": t.url,
                "trackContentType": "text/vtt",
                "type": "TEXT",
                "subtype": "SUBTITLES",
                "language": t.language,
                "name": t.name or t.language,
            }
            for t in request.tracks
        ]
        media["textTrackStyle"] = request.style.to_message()
        message["activeTrackIds"] = list(request.active_track_ids)
    return message


# --------------------------------------------------------------------------------------
# pychromecast: conversion
# --------------------------------------------------------------------------------------


def _enum_or(enum_type: type[enum.StrEnum], value: Any, default: Any) -> Any:
    try:
        return enum_type(value)
    except ValueError:
        return default


def media_status_from(status: PcMediaStatus) -> MediaStatus:
    """Immutable copy of a pychromecast media status (called on pychromecast's thread)."""
    reason = status.idle_reason
    tracks = tuple(t for t in (status.current_subtitle_tracks or []) if isinstance(t, int))
    return MediaStatus(
        state=_enum_or(CastState, status.player_state, CastState.UNKNOWN),
        idle_reason=None if reason is None else _enum_or(IdleReason, reason, IdleReason.OTHER),
        media_session_id=status.media_session_id,
        current_time=float(status.current_time or 0.0),
        duration=status.duration,
        content_id=status.content_id,
        active_track_ids=tracks,
        playback_rate=float(status.playback_rate),
        supports_seek=bool(status.supports_seek),
        received_at=time.monotonic(),
    )


def receiver_status_from(status: PcCastStatus) -> ReceiverStatus:
    return ReceiverStatus(
        app_id=status.app_id,
        display_name=status.display_name,
        volume_level=float(status.volume_level),
        volume_muted=bool(status.volume_muted),
        is_stand_by=status.is_stand_by,
    )


def failure_from_message(data: dict[str, Any]) -> LoadFailure | None:
    """A raw ``ERROR``/``LOAD_FAILED`` media message as a :class:`LoadFailure`, else None."""
    kind = _enum_or(LoadFailureKind, data.get("type"), None)
    if kind is None:
        return None
    code = data.get("detailedErrorCode")
    if isinstance(code, bool) or not isinstance(code, int):
        code = None
    meaning = "unknown" if code is None else MEDIA_PLAYER_ERROR_CODES.get(code, "unknown")
    return LoadFailure(kind=kind, error_code=code, meaning=meaning)


_CONNECTION_STATES = {
    "CONNECTING": ConnectionState.CONNECTING,
    "CONNECTED": ConnectionState.CONNECTED,
    "DISCONNECTED": ConnectionState.DISCONNECTED,
    "LOST": ConnectionState.LOST,
    "FAILED": ConnectionState.FAILED,
    "FAILED_RESOLVE": ConnectionState.FAILED,
}


class _Bridge(MediaStatusListener, CastStatusListener, ConnectionStatusListener):
    """pychromecast listener: converts on pychromecast's thread and passes the event on."""

    def __init__(self, emit: Callable[[CastEvent], None]) -> None:
        self._emit = emit

    def new_media_status(self, status: PcMediaStatus) -> None:
        self._emit(media_status_from(status))

    def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
        """Nothing to do: the wrapped ``receive_message`` reports ERROR/LOAD_FAILED itself."""

    def new_cast_status(self, status: PcCastStatus) -> None:
        self._emit(receiver_status_from(status))

    def new_connection_status(self, status: PcConnectionStatus) -> None:
        state = _CONNECTION_STATES.get(status.status)
        if state is None:
            log.debug("unknown connection status %s", status.status)
            return
        self._emit(ConnectionEvent(state))


# --------------------------------------------------------------------------------------
# pychromecast: adapter
# --------------------------------------------------------------------------------------

ChromecastFactory = Callable[[CastInfo], Chromecast]


def _default_factory(info: CastInfo) -> Chromecast:
    # No Zeroconf instance: the services are host based, so nothing has to be resolved and a cast
    # does not depend on the discovery browser staying open (stopping a browser closes its zconf).
    return pychromecast.get_chromecast_from_cast_info(info, None)


def cast_info_for(device: DeviceInfo) -> CastInfo:
    try:
        device_uuid = uuid_module.UUID(device.uuid)
    except ValueError as exc:
        raise CastConnectError("the device id is not valid") from exc
    return CastInfo(
        services={HostServiceInfo(device.host, device.port)},
        uuid=device_uuid,
        model_name=device.model,
        friendly_name=device.name,
        host=device.host,
        port=device.port,
        cast_type=device.cast_type,
        manufacturer=device.manufacturer,
    )


class _Session:
    """One connection. Identity decides whether an event is still wanted."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.cast: Chromecast | None = None  # set on the loop once the worker returned
        self.abandoned = threading.Event()  # tells a worker still connecting to give up
        # Hand-off lock: the worker publishes `pending` and `_abandon` reads it under this lock, so
        # either the worker sees `abandoned` or the cancel path sees the connected cast.
        self.lock = threading.Lock()
        self.pending: Chromecast | None = (
            None  # connected by the worker, not yet taken by connect()
        )
        # Events that arrived before connect() stored `cast` (loop only); None once delivered.
        self.held: list[CastEvent] | None = []


class PyChromecastAdapter:
    """:class:`CastAdapter` on pychromecast 14. Verified against a Gen1 only by ``-m device``."""

    def __init__(
        self,
        *,
        chromecast_factory: ChromecastFactory = _default_factory,
        connect_timeout: float = CONNECT_TIMEOUT,
        command_timeout: float = COMMAND_TIMEOUT,
    ) -> None:
        self._factory = chromecast_factory
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout
        self._listener: CastListener | None = None
        self._session: _Session | None = None

    def set_listener(self, listener: CastListener | None) -> None:
        self._listener = listener

    # -- events ------------------------------------------------------------------------

    def _emit_from_thread(self, session: _Session, event: CastEvent) -> None:
        post_to_loop(session.loop, self._dispatch, session, event)

    def _dispatch(self, session: _Session, event: CastEvent) -> None:
        listener = self._listener
        if session is not self._session:
            return  # a connection that was closed: its late events are not wanted
        if session.held is not None:
            session.held.append(event)  # connect() has not stored the cast yet
            return
        if listener is None:
            return
        try:
            listener(event)
        except Exception:
            log.exception("cast listener failed")

    # -- connect / disconnect ----------------------------------------------------------

    async def connect(self, device: DeviceInfo, *, wait_s: float | None = None) -> None:
        if self._session is not None:
            raise CastConnectError("already connected; disconnect first")
        loop = asyncio.get_running_loop()
        session = _Session(loop)
        self._session = session
        try:
            wait = self._connect_timeout if wait_s is None else wait_s
            cast = await loop.run_in_executor(None, self._open, session, device, wait)
        except (asyncio.CancelledError, CastConnectError):
            self._abandon(session)
            raise
        except Exception as exc:
            self._abandon(session)
            log.warning("connect failed: %s", type(exc).__name__)
            log.debug("connect failure detail", exc_info=True)
            raise CastConnectError("could not connect to the device") from exc
        session.pending = None  # taken: connect() owns the cast now (no await since the result)
        if self._session is not session:  # disconnect() ran between the worker and this resume
            await loop.run_in_executor(None, _quiet_disconnect, cast)
            raise CastConnectError("connection abandoned")
        session.cast = cast
        held, session.held = session.held or [], None
        for event in held:  # now a command from the listener (e.g. on CONNECTED) can run
            self._dispatch(session, event)

    def _abandon(self, session: _Session) -> None:
        with session.lock:
            session.abandoned.set()
            cast, session.pending = session.pending, None
        if self._session is session:
            self._session = None
        if cast is not None:  # a cancel landed after the worker returned: nobody else owns the cast
            session.loop.run_in_executor(None, _quiet_disconnect, cast)

    def _open(self, session: _Session, device: DeviceInfo, timeout: float) -> Chromecast:
        """Worker thread. Listeners go in before ``wait()`` (spike rule)."""
        cast = self._factory(cast_info_for(device))
        bridge = _Bridge(functools.partial(self._emit_from_thread, session))
        cast.register_connection_listener(bridge)
        cast.register_status_listener(bridge)
        media = cast.media_controller
        media.register_status_listener(bridge)
        self._wrap_raw_messages(media, session)
        try:
            cast.wait(timeout=timeout)
            with session.lock:
                if session.abandoned.is_set():
                    raise CastConnectError("connection abandoned")
                session.pending = cast
        except BaseException:
            _quiet_disconnect(cast)
            raise
        return cast

    def _wrap_raw_messages(self, media: Any, session: _Session) -> None:
        """Report raw ERROR and LOAD_FAILED, which pychromecast does not pass to listeners."""
        original = media.receive_message

        def receive(message: Any, data: dict[str, Any]) -> bool:
            failure = failure_from_message(data)
            if failure is not None:
                self._emit_from_thread(session, failure)
            return bool(original(message, data))

        media.receive_message = receive

    async def disconnect(self) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        session.abandoned.set()
        cast = session.cast
        if cast is not None:
            await session.loop.run_in_executor(None, _quiet_disconnect, cast)

    # -- commands ----------------------------------------------------------------------

    async def _run(self, name: str, fn: Callable[..., _T], *args: Any) -> _T:
        """Run a blocking pychromecast call off the loop and map its errors to ours."""
        session = self._session
        cast = None if session is None else session.cast
        if session is None or cast is None:
            raise NotConnectedError("not connected to a device")
        try:
            return await session.loop.run_in_executor(None, fn, cast, *args)
        except (CastCommandError, NotConnectedError):
            raise
        except (
            pc_error.NotConnected,
            pc_error.ChromecastConnectionClosed,
            pc_error.PyChromecastStopped,
        ) as exc:
            raise NotConnectedError("the connection to the device is closed") from exc
        except pc_error.RequestTimeout as exc:
            raise CastTimeoutError(f"{name}: the device did not answer in time") from exc
        except Exception as exc:
            log.warning("%s failed: %s", name, type(exc).__name__)
            log.debug("%s failure detail", name, exc_info=True)
            raise CastCommandError(f"{name}: the device did not accept the command") from exc

    async def load(self, request: LoadRequest) -> None:
        log.info(
            "load: %s, start %.1fs, text tracks %d, active %s",
            request.content_type,
            request.start_position,
            len(request.tracks),
            list(request.active_track_ids),
        )
        await self._run("load", self._load, request)

    def _load(self, cast: Chromecast, request: LoadRequest) -> None:
        if cast.app_id != DMR_APP_ID:  # a plain play_media would go to the foreign app
            started = time.monotonic()
            cast.start_app(DMR_APP_ID, timeout=self._command_timeout)
            # M6.15.1: a cold start of the receiver app is the slow part of a first load
            log.info("receiver app launched in %.2f s", time.monotonic() - started)
        else:
            log.info("receiver app already running")
        cast.media_controller.send_message(load_message(request), inc_session_id=True)

    async def play(self) -> None:
        await self._run("play", lambda c: c.media_controller.play(self._command_timeout))

    async def pause(self) -> None:
        await self._run("pause", lambda c: c.media_controller.pause(self._command_timeout))

    async def seek(self, position: float) -> None:
        check_position(position)
        await self._run("seek", lambda c: c.media_controller.seek(position, self._command_timeout))

    async def stop(self) -> None:
        await self._run("stop", self._stop)

    def _stop(self, cast: Chromecast) -> None:
        media = cast.media_controller
        if media.status.media_session_id is not None:
            media.stop(self._command_timeout)

    async def set_volume(self, level: float) -> None:
        check_volume(level)
        await self._run("set_volume", lambda c: c.set_volume(level, self._command_timeout))

    async def set_muted(self, muted: bool) -> None:
        await self._run("set_muted", lambda c: c.set_volume_muted(muted, self._command_timeout))

    async def set_active_tracks(self, track_ids: Sequence[int]) -> None:
        ids = check_tracks(track_ids)
        await self._run("set_active_tracks", functools.partial(self._set_tracks, ids))

    def _refreshed_media(self, cast: Chromecast) -> Any:
        """``update_status()`` and wait (the M0.3 workaround) before an ``EDIT_TRACKS_INFO``.

        The edit carries pychromecast's cached ``mediaSessionId``, which can still be the old
        session's (or none) right after a LOAD; a fresh status makes the edit hit the current one.
        """
        media = cast.media_controller
        refreshed = WaitResponse(self._command_timeout, "update status")
        media.update_status(callback_function=refreshed.callback)
        refreshed.wait_response()
        return media

    def _set_tracks(self, ids: tuple[int, ...], cast: Chromecast) -> None:
        media = self._refreshed_media(cast)
        if ids:
            media.enable_subtitle(ids[0], self._command_timeout)
        else:
            media.disable_subtitle(self._command_timeout)

    async def set_text_style(self, style: SubtitleStyle) -> None:
        if not isinstance(style, SubtitleStyle):
            raise CastCommandError("set_text_style: style must be a SubtitleStyle")
        await self._run("set_text_style", functools.partial(self._set_style, style))

    def _set_style(self, style: SubtitleStyle, cast: Chromecast) -> None:
        """M0.3 run C: an edit with ``textTrackStyle`` only restyles and keeps the active track."""
        media = self._refreshed_media(cast)
        done = WaitResponse(self._command_timeout, "set text style")
        # same path as pychromecast's enable_subtitle: adds the session id, fails without one
        media._send_command(
            {"type": "EDIT_TRACKS_INFO", "textTrackStyle": style.to_message()}, done.callback
        )
        done.wait_response()

    async def request_status(self) -> None:
        await self._run("request_status", lambda c: c.media_controller.update_status())


def _quiet_disconnect(cast: Chromecast) -> None:
    try:
        cast.disconnect(timeout=5)
    except Exception:
        log.debug("disconnect failed", exc_info=True)


# --------------------------------------------------------------------------------------
# pychromecast: discovery
# --------------------------------------------------------------------------------------


def device_info_from(info: CastInfo) -> DeviceInfo | None:
    """None when the record has no usable address."""
    if not info.host:
        return None
    return DeviceInfo(
        uuid=str(info.uuid),
        name=info.friendly_name or info.model_name or info.host,
        host=info.host,
        port=int(info.port),
        model=info.model_name,
        cast_type=info.cast_type,
        manufacturer=info.manufacturer,
    )


class _DiscoveryListener(AbstractCastListener):
    """Runs on zeroconf's and pychromecast's threads; must never raise into them."""

    def __init__(self, on_change: DiscoveryCallback) -> None:
        self._on_change = on_change
        self.browser: CastBrowser | None = None

    def _report(self, kind: DiscoveryKind, info: CastInfo | None) -> None:
        try:
            device = None if info is None else device_info_from(info)
            if device is not None:
                self._on_change(kind, device)
        except Exception:
            log.exception("discovery callback failed")

    def _current(self, uuid: uuid_module.UUID) -> CastInfo | None:
        browser = self.browser
        return None if browser is None else browser.devices.get(uuid)

    def add_cast(self, uuid: uuid_module.UUID, service: str) -> None:
        self._report(DiscoveryKind.ADDED, self._current(uuid))

    def update_cast(self, uuid: uuid_module.UUID, service: str) -> None:
        self._report(DiscoveryKind.UPDATED, self._current(uuid))

    def remove_cast(self, uuid: uuid_module.UUID, service: str, cast_info: CastInfo) -> None:
        self._report(DiscoveryKind.REMOVED, cast_info)


class PyChromecastDiscovery:
    """A ``CastBrowser`` that stays open until :meth:`stop` (mDNS plus polled manual hosts).

    A manual host is polled every 30 s by pychromecast, so a device added by IP can take up to 30 s
    to appear.
    """

    def __init__(self, known_hosts: Sequence[str] = ()) -> None:
        self._hosts = list(known_hosts)
        self._browser: CastBrowser | None = None
        self._zconf: zeroconf.Zeroconf | None = None

    def start(self, on_change: DiscoveryCallback) -> None:
        if self._browser is not None:
            return
        listener = _DiscoveryListener(on_change)
        zconf = zeroconf.Zeroconf()
        browser = CastBrowser(listener, zconf, self._hosts or None)
        listener.browser = browser
        self._zconf, self._browser = zconf, browser
        try:
            browser.start_discovery()
        except BaseException:
            self.stop()  # release the sockets and allow a retry
            raise

    def add_host(self, host: str) -> None:
        if host not in self._hosts:
            self._hosts.append(host)
        if self._browser is not None:
            self._browser.host_browser.add_hosts([host])

    def remove_host(self, host: str) -> None:
        if host in self._hosts:
            self._hosts.remove(host)
        if self._browser is not None:
            # stops polling it; pychromecast keeps a device it already found there
            self._browser.host_browser.update_hosts(list(self._hosts))

    def stop(self) -> None:
        browser, zconf = self._browser, self._zconf
        self._browser = self._zconf = None
        if browser is not None:
            try:
                browser.stop_discovery()  # also closes zconf
            except Exception:
                log.debug("stop_discovery failed", exc_info=True)
        if zconf is not None:
            try:
                zconf.close()
            except Exception:
                log.debug("zeroconf close failed", exc_info=True)
