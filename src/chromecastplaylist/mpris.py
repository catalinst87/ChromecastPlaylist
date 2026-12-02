"""MPRIS media keys (M8.1.1): ``org.mpris.MediaPlayer2`` on the D-Bus session bus.

A front end like the Qt and web UIs: it renders core events and sends commands, nothing else.
It runs its own asyncio loop on a thread of its own (dbus-fast); core events reach it with
``call_soon_threadsafe``, and D-Bus calls become ``CoreService.dispatch`` calls (thread-safe).
Qt-free; Linux only (``dbus-fast`` is a Linux dependency). No session bus: it logs and stays off.

Not exposed: file paths (``xesam:url``), Raise/Quit (``CanRaise``/``CanQuit`` false), a track
list, loop/shuffle.
"""

import asyncio
import contextlib
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from typing import Annotated, Any, Protocol

from dbus_fast import BusType, NameFlag, RequestNameReply, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import (
    DBusBool,
    DBusDict,
    DBusDouble,
    DBusInt64,
    DBusObjectPath,
    DBusSignature,
    DBusStr,
)
from dbus_fast.service import (
    PropertyAccess,
    ServiceInterface,
    dbus_method,
    dbus_property,
    dbus_signal,
)

from chromecastplaylist.core import commands as cmd
from chromecastplaylist.core.events import (
    Event,
    PlayerState,
    PositionChanged,
    Snapshot,
)
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.core.packaging import desktop_id
from chromecastplaylist.ui.derived import DeviceStatus, device_status

log = logging.getLogger(__name__)

APP_NAME = "ChromecastPlaylist"
DESKTOP_ENTRY = desktop_id()  # data/linux/chromecastplaylist.desktop; the app ID in Flatpak
BUS_NAME = "org.mpris.MediaPlayer2.chromecastplaylist"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"
TRACK_PREFIX = "/org/chromecastplaylist/track/"
SEEKED_JUMP_S = 2.0  # a position this far from the expected one is a seek, not playback
START_TIMEOUT_S = 5.0

DBusStrList = Annotated[list[str], DBusSignature("as")]
_PLAYING = frozenset({PlayerState.PLAYING, PlayerState.BUFFERING})
_US = 1_000_000


class Core(Protocol):
    """The part of ``CoreService`` this front end uses."""

    def dispatch(self, command: cmd.Command, done: Any = None) -> bool: ...
    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]: ...


# ---------------------------------------------------------------------------------------------
# Pure view of the snapshot
# ---------------------------------------------------------------------------------------------


def track_id(item_id: str | None) -> str:
    """A valid object path for a queue item (hex keeps any item id legal), or ``NoTrack``."""
    return NO_TRACK if item_id is None else TRACK_PREFIX + "t" + item_id.encode().hex()


def _loaded_item(s: Snapshot) -> str | None:
    return s.queue.current_item_id if s.plan is not None else None


def _connected(s: Snapshot) -> bool:
    return device_status(s) is DeviceStatus.CONNECTED


def playback_status(s: Snapshot) -> str:
    if s.state in _PLAYING:
        return "Playing"
    if s.state is PlayerState.PAUSED:
        return "Paused"
    return "Stopped"


def can_play(s: Snapshot) -> bool:
    return _connected(s) and bool(s.queue.entries)


def can_seek(s: Snapshot) -> bool:
    return (
        _connected(s)
        and _loaded_item(s) is not None
        and bool(s.progress.duration)
        and s.state is not PlayerState.LOADING
    )


def metadata(s: Snapshot) -> dict[str, Variant]:
    """``mpris:trackid`` always; title and length (int64 microseconds) of the loaded item."""
    item = _loaded_item(s)
    entry = next((e for e in s.queue.entries if e.item_id == item), None)
    if item is None or entry is None:
        return {"mpris:trackid": Variant("o", NO_TRACK)}
    meta = {"mpris:trackid": Variant("o", track_id(item)), "xesam:title": Variant("s", entry.title)}
    duration = s.progress.duration or entry.duration
    if duration:
        meta["mpris:length"] = Variant("x", round(duration * _US))
    return meta


def player_properties(s: Snapshot) -> dict[str, Any]:
    """The Player properties that emit ``PropertiesChanged`` (Position does not)."""
    play = can_play(s)
    return {
        "PlaybackStatus": playback_status(s),
        "Metadata": metadata(s),
        "Volume": s.volume.level if s.volume.level is not None else 0.0,
        "CanGoNext": play,
        "CanGoPrevious": play,
        "CanPlay": play,
        "CanPause": play,
        "CanSeek": can_seek(s),
    }


# ---------------------------------------------------------------------------------------------
# D-Bus interfaces
# ---------------------------------------------------------------------------------------------


class _Root(ServiceInterface):
    def __init__(self) -> None:
        super().__init__("org.mpris.MediaPlayer2")

    @dbus_method()
    def Raise(self) -> None:  # D-Bus member names
        pass  # CanRaise is false

    @dbus_method()
    def Quit(self) -> None:
        pass  # CanQuit is false

    @dbus_property(access=PropertyAccess.READ)
    def CanQuit(self) -> DBusBool:
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanRaise(self) -> DBusBool:
        return False

    @dbus_property(access=PropertyAccess.READ)
    def HasTrackList(self) -> DBusBool:
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Identity(self) -> DBusStr:
        return APP_NAME

    @dbus_property(access=PropertyAccess.READ)
    def DesktopEntry(self) -> DBusStr:
        return DESKTOP_ENTRY

    @dbus_property(access=PropertyAccess.READ)
    def SupportedUriSchemes(self) -> DBusStrList:
        return []

    @dbus_property(access=PropertyAccess.READ)
    def SupportedMimeTypes(self) -> DBusStrList:
        return []


class Player(ServiceInterface):
    """``org.mpris.MediaPlayer2.Player``. Runs on the MPRIS loop only."""

    def __init__(self, core: Core, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__("org.mpris.MediaPlayer2.Player")
        self._core = core
        self._clock = clock
        self.snapshot = Snapshot()
        self._sent = player_properties(self.snapshot)
        self._position_at = clock()

    # -- events --------------------------------------------------------------------------

    def on_event(self, event: Event) -> None:
        before, expected = self.snapshot, self._position_s()
        self.snapshot = self.snapshot.apply(event)
        if isinstance(event, PositionChanged | Snapshot):
            self._position_at = self._clock()
        props = player_properties(self.snapshot)
        changed = {k: v for k, v in props.items() if self._sent.get(k) != v}
        self._sent = props
        if changed:
            self.emit_properties_changed(changed)
        item = _loaded_item(self.snapshot)
        same_item = item is not None and item == _loaded_item(before)
        if (
            isinstance(event, PositionChanged)
            and same_item
            and abs(self.snapshot.progress.position - expected) > SEEKED_JUMP_S
        ):
            self.Seeked(self._position_us())

    def _position_s(self) -> float:
        s = self.snapshot
        position = s.progress.position
        if s.state is PlayerState.PLAYING:
            position += max(0.0, self._clock() - self._position_at)
        if s.progress.duration:
            position = min(position, s.progress.duration)
        return position

    def _position_us(self) -> int:
        return round(self._position_s() * _US)

    def _send(self, command: cmd.Command) -> None:
        self._core.dispatch(command)

    # -- methods (spec: a method whose Can* is false has no effect) ------------------------

    @dbus_method()
    def Next(self) -> None:
        if can_play(self.snapshot):
            self._send(cmd.Next())

    @dbus_method()
    def Previous(self) -> None:
        if can_play(self.snapshot):
            self._send(cmd.Previous())

    @dbus_method()
    def Pause(self) -> None:
        if can_play(self.snapshot) and self.snapshot.state in _PLAYING:
            self._send(cmd.Pause())

    @dbus_method()
    def Play(self) -> None:
        if can_play(self.snapshot) and self.snapshot.state not in _PLAYING:
            self._send(cmd.Play())

    @dbus_method()
    def PlayPause(self) -> None:
        if can_play(self.snapshot):
            self._send(cmd.Pause() if self.snapshot.state in _PLAYING else cmd.Play())

    @dbus_method()
    def Stop(self) -> None:
        if _connected(self.snapshot) and _loaded_item(self.snapshot) is not None:
            self._send(cmd.Stop())

    @dbus_method()
    def Seek(self, offset: DBusInt64) -> None:
        if not can_seek(self.snapshot):
            return
        target = self._position_s() + offset / _US
        if target > (self.snapshot.progress.duration or 0.0):
            self._send(cmd.Next())  # spec: seeking past the end acts like Next
        else:
            self._send(cmd.Seek(max(0.0, target)))

    @dbus_method()
    def SetPosition(self, track: DBusObjectPath, position: DBusInt64) -> None:
        s = self.snapshot
        if not can_seek(s) or track != track_id(_loaded_item(s)):
            return
        if 0 <= position <= (s.progress.duration or 0.0) * _US:
            self._send(cmd.Seek(position / _US))

    @dbus_method()
    def OpenUri(self, uri: DBusStr) -> None:
        pass  # SupportedUriSchemes is empty

    @dbus_signal()
    def Seeked(self, position: int) -> DBusInt64:
        return position

    # -- properties -----------------------------------------------------------------------

    @dbus_property(access=PropertyAccess.READ)
    def PlaybackStatus(self) -> DBusStr:
        return playback_status(self.snapshot)

    @dbus_property(access=PropertyAccess.READ)
    def Rate(self) -> DBusDouble:
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MinimumRate(self) -> DBusDouble:
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MaximumRate(self) -> DBusDouble:
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def Metadata(self) -> DBusDict:
        return metadata(self.snapshot)

    @dbus_property()
    def Volume(self) -> DBusDouble:
        level = self.snapshot.volume.level
        return 0.0 if level is None else level

    @Volume.setter  # type: ignore[no-redef]
    def Volume(self, value: DBusDouble) -> None:
        if (
            _connected(self.snapshot)
            and self.snapshot.volume.level is not None
            and math.isfinite(value)  # NaN would clamp to 0 (silence)
        ):
            self._send(cmd.SetVolume(min(1.0, max(0.0, value))))

    @dbus_property(access=PropertyAccess.READ)
    def Position(self) -> DBusInt64:
        return self._position_us()

    @dbus_property(access=PropertyAccess.READ)
    def CanGoNext(self) -> DBusBool:
        return can_play(self.snapshot)

    @dbus_property(access=PropertyAccess.READ)
    def CanGoPrevious(self) -> DBusBool:
        return can_play(self.snapshot)

    @dbus_property(access=PropertyAccess.READ)
    def CanPlay(self) -> DBusBool:
        return can_play(self.snapshot)

    @dbus_property(access=PropertyAccess.READ)
    def CanPause(self) -> DBusBool:
        return can_play(self.snapshot)

    @dbus_property(access=PropertyAccess.READ)
    def CanSeek(self) -> DBusBool:
        return can_seek(self.snapshot)

    @dbus_property(access=PropertyAccess.READ)
    def CanControl(self) -> DBusBool:
        return True


# ---------------------------------------------------------------------------------------------
# Service thread
# ---------------------------------------------------------------------------------------------


class MprisService:
    """Owns the MPRIS thread. ``start`` returns False (and logs) when there is no session bus."""

    def __init__(self, core: Core, bus_address: str | None = None) -> None:
        self._core = core
        self._address = bus_address  # None: the session bus
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.bus_name: str | None = None  # the name owned, once started
        self.player: Player | None = None

    def start(self, timeout: float = START_TIMEOUT_S) -> bool:
        self._thread = threading.Thread(target=self._run, name="mpris", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self.bus_name is not None

    def stop(self, timeout: float = START_TIMEOUT_S) -> None:
        """Release the name and end the thread. Idempotent."""
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None:
            post_to_loop(loop, stop.set)
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception:  # never take the app down for media keys
            log.exception("media keys (MPRIS) stopped")
        finally:
            self._ready.set()

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        try:
            bus = await MessageBus(bus_address=self._address, bus_type=BusType.SESSION).connect()
        except Exception as exc:  # no session bus (headless, a container): media keys stay off
            log.info("media keys (MPRIS) off: no session bus (%s)", type(exc).__name__)
            return
        try:
            player = self.player = Player(self._core)
            bus.export(OBJECT_PATH, _Root())
            bus.export(OBJECT_PATH, player)
            name = await self._own_name(bus)
            if name is None:
                return
            loop = self._loop

            def deliver(event: Event) -> None:  # core thread -> MPRIS loop
                post_to_loop(loop, player.on_event, event)

            unsubscribe = self._core.subscribe(deliver)
            self.bus_name = name
            log.info("media keys (MPRIS) on as %s", name)
            self._ready.set()
            try:
                await self._stop.wait()
            finally:
                unsubscribe()
        finally:
            with contextlib.suppress(Exception):
                bus.disconnect()

    async def _own_name(self, bus: MessageBus) -> str | None:
        """Our name, or the spec's per-instance name when another process holds it."""
        for name in (BUS_NAME, f"{BUS_NAME}.instance{os.getpid()}"):
            reply = await bus.request_name(name, NameFlag.DO_NOT_QUEUE)
            if reply in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER):
                return name
        log.warning("media keys (MPRIS) off: bus name taken")
        return None
