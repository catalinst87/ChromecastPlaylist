"""Test doubles for the cast ports: ``FakeCastAdapter`` and ``FakeDiscovery`` (M1.6.3).

The fake follows what a Gen1 did in the spike (docs/spikes/m0-cast-findings.md): a new LOAD gives
IDLE/INTERRUPTED for the old session, then BUFFERING and PLAYING with a new session id. Scripts
(``simulate_*`` and ``emit``) add the awkward cases: end of media, errors, takeover, socket loss.
Like the real adapter it delivers events on the loop that ran ``connect()``.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Sequence

from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    CastEvent,
    CastListener,
    CastState,
    ConnectionEvent,
    ConnectionState,
    DeviceInfo,
    DiscoveryCallback,
    DiscoveryKind,
    IdleReason,
    LoadFailure,
    LoadFailureKind,
    LoadRequest,
    MediaStatus,
    ReceiverStatus,
    check_position,
    check_tracks,
    check_volume,
)
from chromecastplaylist.core.errors import CastConnectError, NotConnectedError
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.core.subtitle_style import SubtitleStyle

log = logging.getLogger(__name__)

FOREIGN_APP_ID = "233637DE"  # YouTube, the app the spike used as "another sender"


async def wait_until(predicate: Callable[[], bool], seconds: float = 15.0) -> None:
    """Poll until ``predicate()`` holds; ``TimeoutError`` after ``seconds``."""
    async with asyncio.timeout(seconds):
        while not predicate():  # noqa: ASYNC110 - the predicate reads state set by threads
            await asyncio.sleep(0.01)


class FakeCastAdapter:
    def __init__(self, *, connect_error: Exception | None = None) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.loads: list[LoadRequest] = []
        self.connect_error = connect_error
        self.connect_timeouts: list[float | None] = []  # the timeout of each connect() call
        self.spurious_idle = True  # IDLE/INTERRUPTED for the old session on every load
        self.app_id: str | None = None
        self.volume = 1.0
        self.muted = False
        self.position = 0.0
        self.state = CastState.UNKNOWN
        self.session_id: int | None = None
        self.active_tracks: tuple[int, ...] = ()
        self.style = SubtitleStyle()  # last style sent in a LOAD or set_text_style
        self._next_session = 1
        self._listener: CastListener | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connected = False  # between connect() and disconnect()
        self._lost = False  # socket lost; commands fail until simulate_reconnect()
        self.taken_over = False  # another sender owns the receiver; media commands do nothing

    # -- port --------------------------------------------------------------------------

    def set_listener(self, listener: CastListener | None) -> None:
        self._listener = listener

    @property
    def connected(self) -> bool:
        return self._connected and not self._lost

    def _require(self) -> None:
        if not self.connected:
            raise NotConnectedError("not connected to a device")

    async def connect(self, device: DeviceInfo, *, wait_s: float | None = None) -> None:
        self.calls.append(("connect", device.uuid))
        self.connect_timeouts.append(wait_s)
        if self._connected:
            raise CastConnectError("already connected; disconnect first")
        if self.connect_error is not None:
            raise self.connect_error
        self._loop = asyncio.get_running_loop()
        self._connected, self._lost = True, False
        self.emit(ConnectionEvent(ConnectionState.CONNECTING))
        self.emit(ConnectionEvent(ConnectionState.CONNECTED))
        self.emit(self._receiver())

    async def load(self, request: LoadRequest) -> None:
        self._require()
        self.calls.append(("load", request.url))
        self.loads.append(request)
        self.taken_over = False
        if self.app_id != DMR_APP_ID:  # the real adapter starts the receiver app first
            self.app_id = DMR_APP_ID
            # a fresh app: no old session, ids from 1 again (Gen1, M4.8.2 device run)
            self.session_id, self._next_session = None, 1
            self.emit(self._receiver())
        if self.session_id is not None and self.spurious_idle:
            self.simulate_spurious_idle()
        self.session_id, self._next_session = self._next_session, self._next_session + 1
        self.position = request.start_position
        self.active_tracks = request.active_track_ids
        self.style = request.style
        self.state = CastState.BUFFERING
        self.emit(self._media())
        self.state = CastState.PLAYING if request.autoplay else CastState.PAUSED
        self.emit(self._media())

    async def play(self) -> None:
        self._require()
        self.calls.append(("play",))
        if self.taken_over:  # spike: INVALID_REQUEST, which pychromecast reports as success
            return
        self.state = CastState.PLAYING
        self.emit(self._media())

    async def pause(self) -> None:
        self._require()
        self.calls.append(("pause",))
        if self.taken_over:  # spike: INVALID_REQUEST, which pychromecast reports as success
            return
        self.state = CastState.PAUSED
        self.emit(self._media())

    async def seek(self, position: float) -> None:
        self._require()
        check_position(position)
        self.calls.append(("seek", position))
        if self.taken_over:
            return
        self.position = position
        self.emit(self._media())

    async def stop(self) -> None:
        self._require()
        self.calls.append(("stop",))
        if self.session_id is None or self.taken_over:
            return
        self.state = CastState.IDLE
        self.emit(self._media(IdleReason.CANCELLED))
        self.session_id = None

    async def set_volume(self, level: float) -> None:
        self._require()
        check_volume(level)
        self.calls.append(("set_volume", level))
        self.volume = level
        self.emit(self._receiver())

    async def set_muted(self, muted: bool) -> None:
        self._require()
        self.calls.append(("set_muted", muted))
        self.muted = muted
        self.emit(self._receiver())

    async def set_active_tracks(self, track_ids: Sequence[int]) -> None:
        self._require()
        ids = check_tracks(track_ids)
        self.calls.append(("set_active_tracks", ids))
        if self.taken_over:
            return
        self.active_tracks = ids
        self.emit(self._media())

    async def set_text_style(self, style: SubtitleStyle) -> None:
        self._require()
        self.calls.append(("set_text_style", style))
        if self.taken_over:
            return
        self.style = style
        self.emit(self._media())

    async def request_status(self) -> None:
        self._require()
        self.calls.append(("request_status",))
        self.emit(self._media())

    async def disconnect(self) -> None:
        self.calls.append(("disconnect",))
        self._connected = False  # events after this are dropped, like the real adapter

    # -- scripting ---------------------------------------------------------------------

    def emit(self, event: CastEvent) -> None:
        """Deliver an event now. Call it on the loop thread; use ``emit_threadsafe`` otherwise."""
        listener = self._listener
        if not self._connected or listener is None:
            return
        try:
            listener(event)
        except Exception:
            log.exception("listener failed")

    def emit_threadsafe(self, event: CastEvent) -> None:
        """What a pychromecast callback does: hand the event to the loop from another thread."""
        assert self._loop is not None, "connect() first"
        post_to_loop(self._loop, self.emit, event)

    def simulate_spurious_idle(self) -> None:
        """IDLE/INTERRUPTED for the current (old) session, as after every new LOAD."""
        self.state = CastState.IDLE
        self.emit(self._media(IdleReason.INTERRUPTED))

    def simulate_end_of_media(self) -> None:
        self.state = CastState.IDLE
        self.position = 0.0  # the receiver resets the clock; the session id stays
        self.emit(self._media(IdleReason.FINISHED))

    def simulate_playback_error(self, code: int = 104) -> None:
        """A brief PLAYING, raw ERROR (104 = MEDIA_SRC_NOT_SUPPORTED), then IDLE/ERROR."""
        self.emit(LoadFailure(LoadFailureKind.ERROR, code, "MEDIA_SRC_NOT_SUPPORTED"))
        self.state = CastState.IDLE
        self.emit(self._media(IdleReason.ERROR))

    def simulate_load_failed(self) -> None:
        """The 404 case: LOAD_FAILED without a code, then IDLE/ERROR."""
        self.emit(LoadFailure(LoadFailureKind.LOAD_FAILED, None, "unknown"))
        self.state = CastState.IDLE
        self.emit(self._media(IdleReason.ERROR))

    def simulate_takeover(self, app_id: str | None = FOREIGN_APP_ID) -> None:
        """Another sender takes the receiver: app id goes null, media UNKNOWN, foreign IDLEs.

        Afterwards play/pause/seek/stop/set_active_tracks return normally but change nothing, as on
        the device (INVALID_REQUEST, which pychromecast reports as success); only load() recovers.
        """
        self.taken_over = True
        self.app_id = None
        self.emit(self._receiver())
        self.state = CastState.UNKNOWN
        self.emit(self._media(session_id=None))
        self.app_id = app_id
        self.emit(self._receiver())
        self.state = CastState.IDLE
        self.emit(self._media(session_id=9000))  # the other app's session, no idle reason

    def simulate_socket_loss(self) -> None:
        self._lost = True
        self.emit(ConnectionEvent(ConnectionState.LOST))

    def simulate_reconnect(self) -> None:
        self._lost = False
        self.emit(ConnectionEvent(ConnectionState.CONNECTING))
        self.emit(ConnectionEvent(ConnectionState.CONNECTED))
        self.emit(self._receiver())

    # -- builders ----------------------------------------------------------------------

    def _receiver(self) -> ReceiverStatus:
        return ReceiverStatus(
            app_id=self.app_id,
            display_name=None if self.app_id is None else "Default Media Receiver",
            volume_level=self.volume,
            volume_muted=self.muted,
            is_stand_by=False,
        )

    def _media(
        self, idle_reason: IdleReason | None = None, *, session_id: int | None = -1
    ) -> MediaStatus:
        return MediaStatus(
            state=self.state,
            idle_reason=idle_reason,
            media_session_id=self.session_id if session_id == -1 else session_id,
            current_time=self.position,
            duration=None if self.session_id is None else 120.0,
            content_id=None if not self.loads else self.loads[-1].url,
            active_track_ids=self.active_tracks,
            playback_rate=1.0,
            supports_seek=True,
            received_at=time.monotonic(),
        )


class FakeDiscovery:
    """A ``DeviceDiscovery`` that reports what the test announces."""

    def __init__(self, *, start_error: Exception | None = None) -> None:
        self.start_error = start_error
        self.started = False
        self.stopped = False
        self.hosts: list[str] = []
        self._on_change: DiscoveryCallback | None = None

    def start(self, on_change: DiscoveryCallback) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started, self._on_change = True, on_change

    def add_host(self, host: str) -> None:
        self.hosts.append(host)

    def remove_host(self, host: str) -> None:
        if host in self.hosts:
            self.hosts.remove(host)

    def stop(self) -> None:
        self.stopped = True

    def announce(self, kind: DiscoveryKind, info: DeviceInfo) -> None:
        """Report a change; call it from any thread, as zeroconf would."""
        assert self._on_change is not None, "start() first"
        self._on_change(kind, info)
