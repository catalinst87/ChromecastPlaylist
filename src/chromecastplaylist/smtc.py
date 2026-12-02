"""Windows media keys (M9.3.1): System Media Transport Controls (SMTC).

A front end like MPRIS on Linux: it renders core events and sends commands, nothing else. It
runs its own asyncio loop on the ``smtc`` thread; core events reach it with
``call_soon_threadsafe``, and SMTC button presses (WinRT thread pool) are posted to the same
loop, which turns them into ``CoreService.dispatch`` calls. Qt-free.

The Windows binding (``winrt-Windows.Media.Playback``, the ``windows`` extra) is imported
lazily inside :func:`winrt_adapter`: without it (Linux, or a Windows install without the
extra) the service logs once and stays off. Everything else talks to a :class:`SmtcAdapter`,
so tests use a fake.

Shown: playback status, the item title, the timeline. Buttons: play, pause, stop, next,
previous, and seeking from the timeline. Not shown: file paths, a thumbnail, shuffle/repeat.
"""

import asyncio
import contextlib
import enum
import importlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from chromecastplaylist.core import commands as cmd
from chromecastplaylist.core.events import Event, PlayerState, Snapshot
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.ui.derived import DeviceStatus, device_status

log = logging.getLogger(__name__)

START_TIMEOUT_S = 5.0
_PLAYING = frozenset({PlayerState.PLAYING, PlayerState.BUFFERING})


class Core(Protocol):
    """The part of ``CoreService`` this front end uses."""

    def dispatch(self, command: cmd.Command, done: Any = None) -> bool: ...
    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]: ...


class Status(enum.StrEnum):
    PLAYING = "playing"
    PAUSED = "paused"
    STOPPED = "stopped"


class Button(enum.StrEnum):
    PLAY = "play"
    PAUSE = "pause"
    STOP = "stop"
    NEXT = "next"
    PREVIOUS = "previous"


@dataclass(frozen=True, slots=True)
class SmtcView:
    """What the overlay shows. Same rules as MPRIS (``mpris.player_properties``)."""

    status: Status = Status.STOPPED
    title: str | None = None
    duration: float | None = None  # seconds
    position: float = 0.0  # seconds, clamped to the duration
    can_play: bool = False  # play, pause, next, previous
    can_stop: bool = False
    can_seek: bool = False


def view(s: Snapshot) -> SmtcView:
    connected = device_status(s) is DeviceStatus.CONNECTED
    item = s.queue.current_item_id if s.plan is not None else None
    entry = next((e for e in s.queue.entries if e.item_id == item), None)
    duration = (s.progress.duration or entry.duration) if entry is not None else None
    if s.state in _PLAYING:
        status = Status.PLAYING
    elif s.state is PlayerState.PAUSED:
        status = Status.PAUSED
    else:
        status = Status.STOPPED
    return SmtcView(
        status=status,
        title=entry.title if entry is not None else None,
        duration=duration or None,
        position=min(s.progress.position, duration) if duration else s.progress.position,
        can_play=connected and bool(s.queue.entries),
        can_stop=connected and item is not None,
        can_seek=(
            connected
            and item is not None
            and bool(s.progress.duration)
            and s.state is not PlayerState.LOADING
        ),
    )


def command_for(button: Button, s: Snapshot) -> cmd.Command | None:
    """The command a button press sends, or None when the button is disabled (spec of MPRIS)."""
    v = view(s)
    if button is Button.STOP:
        return cmd.Stop() if v.can_stop else None
    if not v.can_play:
        return None
    if button is Button.PLAY:
        return cmd.Play() if s.state not in _PLAYING else None
    if button is Button.PAUSE:
        return cmd.Pause() if s.state in _PLAYING else None
    return cmd.Next() if button is Button.NEXT else cmd.Previous()


def seek_command(position: float, s: Snapshot) -> cmd.Command | None:
    """A timeline drag to ``position`` seconds; out of range is clamped, NaN is ignored."""
    v = view(s)
    if not v.can_seek or v.duration is None or position != position:
        return None
    return cmd.Seek(min(max(0.0, position), v.duration))


class SmtcAdapter(Protocol):
    """The Windows side. Methods run on the SMTC thread."""

    def update(self, view: SmtcView) -> None: ...
    def close(self) -> None: ...


# on_button and on_seek may be called from any thread.
AdapterFactory = Callable[[Callable[[Button], None], Callable[[float], None]], SmtcAdapter | None]


# ---------------------------------------------------------------------------------------------
# WinRT adapter (Windows only; not testable on Linux except with fake modules)
# ---------------------------------------------------------------------------------------------


class _WinrtSmtc:
    def __init__(
        self,
        media: Any,
        playback: Any,
        on_button: Callable[[Button], None],
        on_seek: Callable[[float], None],
    ) -> None:
        self._media = media
        self._on_button, self._on_seek = on_button, on_seek
        b = media.SystemMediaTransportControlsButton
        self._buttons = {
            b.PLAY: Button.PLAY,
            b.PAUSE: Button.PAUSE,
            b.STOP: Button.STOP,
            b.NEXT: Button.NEXT,
            b.PREVIOUS: Button.PREVIOUS,
        }
        st = media.MediaPlaybackStatus
        self._status = {Status.PLAYING: st.PLAYING, Status.PAUSED: st.PAUSED}
        self._stopped = st.STOPPED
        # A desktop app gets SMTC from a MediaPlayer that never plays; its own command manager
        # is off so the buttons reach only our handlers.
        self._player = playback.MediaPlayer()
        self._player.command_manager.is_enabled = False
        c = self._smtc = self._player.system_media_transport_controls
        c.is_enabled = True
        self._shown: tuple[str | None, float | None] | None = None
        self._tokens = (
            c.add_button_pressed(self._pressed),
            c.add_playback_position_change_requested(self._seek),
        )

    def _pressed(self, _sender: Any, args: Any) -> None:
        button = self._buttons.get(args.button)
        if button is not None:
            self._on_button(button)

    def _seek(self, _sender: Any, args: Any) -> None:
        self._on_seek(args.requested_playback_position.total_seconds())

    def update(self, view: SmtcView) -> None:
        c, media = self._smtc, self._media
        c.is_play_enabled = c.is_pause_enabled = view.can_play
        c.is_next_enabled = c.is_previous_enabled = view.can_play
        c.is_stop_enabled = view.can_stop
        c.playback_status = self._status.get(view.status, self._stopped)
        if (view.title, view.duration) != self._shown:
            self._shown = (view.title, view.duration)
            d = c.display_updater
            if view.title is None:
                d.clear_all()
            else:
                d.type = media.MediaPlaybackType.VIDEO
                d.video_properties.title = view.title
            d.update()
        end = timedelta(seconds=view.duration or 0.0)
        t = media.SystemMediaTransportControlsTimelineProperties()
        t.start_time = t.min_seek_time = timedelta(0)
        t.end_time = end
        t.max_seek_time = end if view.can_seek else timedelta(0)
        t.position = timedelta(seconds=view.position)
        c.update_timeline_properties(t)

    def close(self) -> None:
        c = self._smtc
        with contextlib.suppress(Exception):
            c.remove_button_pressed(self._tokens[0])
            c.remove_playback_position_change_requested(self._tokens[1])
            c.is_enabled = False
        with contextlib.suppress(Exception):
            self._player.close()


def winrt_adapter(
    on_button: Callable[[Button], None], on_seek: Callable[[float], None]
) -> SmtcAdapter | None:
    """The real SMTC, or None (logged) when the ``winrt`` binding is not installed."""
    try:
        media = importlib.import_module("winrt.windows.media")
        playback = importlib.import_module("winrt.windows.media.playback")
    except ImportError:
        log.info("media keys (SMTC) off: the winrt binding is not installed")
        return None
    return _WinrtSmtc(media, playback, on_button, on_seek)


# ---------------------------------------------------------------------------------------------
# Service thread
# ---------------------------------------------------------------------------------------------


class SmtcService:
    """Owns the SMTC thread. ``start`` returns False (logged) when SMTC is not available."""

    def __init__(self, core: Core, factory: AdapterFactory = winrt_adapter) -> None:
        self._core = core
        self._factory = factory
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.snapshot = Snapshot()
        self.adapter: SmtcAdapter | None = None  # set once started
        self._shown: SmtcView | None = None
        self._failed = False

    def start(self, timeout: float = START_TIMEOUT_S) -> bool:
        self._thread = threading.Thread(target=self._run, name="smtc", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self.adapter is not None

    def stop(self, timeout: float = START_TIMEOUT_S) -> None:
        """Unsubscribe, close the controls and end the thread. Idempotent."""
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
            log.exception("media keys (SMTC) stopped")
        finally:
            self._ready.set()

    async def _main(self) -> None:
        loop = self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()

        def on_button(button: Button) -> None:  # WinRT thread -> SMTC loop
            post_to_loop(loop, self._press, button)

        def on_seek(position: float) -> None:
            post_to_loop(loop, self._seek, position)

        try:
            adapter = self._factory(on_button, on_seek)
        except Exception as exc:  # WinRT present but unusable (old Windows, no media stack)
            log.info("media keys (SMTC) off: %s", type(exc).__name__)
            return
        if adapter is None:
            return
        try:

            def deliver(event: Event) -> None:  # core thread -> SMTC loop
                post_to_loop(loop, self.on_event, event)

            self.adapter = adapter
            unsubscribe = self._core.subscribe(deliver)
            log.info("media keys (SMTC) on")
            self._ready.set()
            try:
                await self._stop.wait()
            finally:
                unsubscribe()
        finally:
            adapter.close()

    # -- on the SMTC loop -----------------------------------------------------------------

    def on_event(self, event: Event) -> None:
        self.snapshot = self.snapshot.apply(event)
        shown = view(self.snapshot)
        if shown == self._shown or self.adapter is None:
            return
        try:
            self.adapter.update(shown)
        except Exception:  # retried with the next event; warn once, not every second
            level = logging.DEBUG if self._failed else logging.WARNING
            log.log(level, "media keys (SMTC): update failed", exc_info=True)
            self._failed = True
            return
        self._shown = shown

    def _press(self, button: Button) -> None:
        command = command_for(button, self.snapshot)
        if command is not None:
            self._core.dispatch(command)

    def _seek(self, position: float) -> None:
        command = seek_command(position, self.snapshot)
        if command is not None:
            self._core.dispatch(command)
