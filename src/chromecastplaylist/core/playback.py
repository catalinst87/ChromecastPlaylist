"""Player state machine and load generations (M4.2).

:class:`PlaybackMachine` turns the cast adapter's events into the player state the front ends show
(``PlayerState``) and tells the controller when a loaded item ended and why. It does no I/O and
keeps no clock; the controller (M4.3) owns it on the actor loop, calls :meth:`begin_load` right
before ``CastAdapter.load`` and :meth:`feed` for every adapter event.

Which status belongs to the current load (Gen1 spike, docs/spikes/m0-cast-findings.md section 6):

* every load gets a new generation; a load's media session is *adopted* from the first status
  with a session id not seen before and the load's own URL as ``content_id`` (each load has a new
  token URL), in state ``BUFFERING``/``PLAYING``/``PAUSED`` or ``IDLE``+``ERROR``;
* a session id seen before (an older load, a foreign app) never counts again. This drops the
  spurious ``IDLE``/``INTERRUPTED`` of the old session after a new LOAD even when it already
  carries the new ``content_id`` (pychromecast carries it over), and a second ``FINISHED``;
* ``content_id`` alone is never trusted: an ``IDLE`` is not adopted (except ``ERROR``);
* but a plain ``IDLE``/``UNKNOWN`` (no reason) with the load's URL does not mark its session as
  seen: it is the first status of a LOAD into a freshly started receiver app, and the same
  session goes on to ``BUFFERING``/``PLAYING`` (M4.4 device run fix);
* session ids are unique only within one run of the receiver app: the Gen1's Default Media
  Receiver numbers them from 1 on every launch. A receiver status that is not our app, and the
  first one that shows our app again after it, forget every seen id, so the first session of a
  relaunched app (after a takeover) can be adopted (M4.8.2 device run fix).

Idle reasons of the current session end the load: ``FINISHED`` (the only one that advances the
queue), ``CANCELLED``, ``ERROR`` (with the code of a preceding raw ``ERROR``/``LOAD_FAILED``),
``INTERRUPTED``; an unknown reason counts as interrupted. ``IDLE`` without a reason changes
nothing (a LOAD the device never fetched stays ``LOADING``: the firewall case).

Connection (M4.4.3): ``LOST`` and ``FAILED`` keep the load (pychromecast reports ``FAILED`` for
each failed attempt and keeps trying); only ``DISCONNECTED`` ends it. After a reconnect the first
media status resyncs the load: our session id continues it, anything else (no session, another
session) means our session ended during the outage and ends the load as interrupted.
"""

import logging
from dataclasses import dataclass
from enum import StrEnum

from chromecastplaylist.core.cast_adapter import (
    CastEvent,
    CastState,
    ConnectionEvent,
    ConnectionState,
    IdleReason,
    LoadFailure,
    MediaStatus,
    ReceiverStatus,
)
from chromecastplaylist.core.errors import NotConnectedError
from chromecastplaylist.core.events import PlayerState

log = logging.getLogger(__name__)


class EndReason(StrEnum):
    FINISHED = "finished"  # end of media: advance the queue
    CANCELLED = "cancelled"  # stop (ours, or from the TV / another sender)
    ERROR = "error"  # the device could not play it
    INTERRUPTED = "interrupted"  # replaced on the device, connection closed, unknown reason


@dataclass(frozen=True, slots=True)
class LoadEnded:
    generation: int
    reason: EndReason
    error_code: int | None = None  # detailedErrorCode of a raw ERROR (104 = not supported)

    @property
    def advances_queue(self) -> bool:
        return self.reason is EndReason.FINISHED


@dataclass(frozen=True, slots=True)
class Step:
    """What one input did. ``stale``: the event belongs to an older load or another app."""

    state: PlayerState
    changed: bool = False
    ended: LoadEnded | None = None
    stale: bool = False


@dataclass(slots=True)
class _Load:
    generation: int
    url: str
    session_id: int | None = None
    error_code: int | None = None
    media_state: PlayerState = PlayerState.LOADING  # last state from our session
    resync: bool = False  # reconnected: the next media status says whether our session lives


_MEDIA_STATES = {
    CastState.BUFFERING: PlayerState.BUFFERING,
    CastState.PLAYING: PlayerState.PLAYING,
    CastState.PAUSED: PlayerState.PAUSED,
}
_END_REASONS = {
    IdleReason.FINISHED: EndReason.FINISHED,
    IdleReason.CANCELLED: EndReason.CANCELLED,
    IdleReason.ERROR: EndReason.ERROR,
    IdleReason.INTERRUPTED: EndReason.INTERRUPTED,
    IdleReason.OTHER: EndReason.INTERRUPTED,
}
_OFFLINE = frozenset({PlayerState.DISCONNECTED, PlayerState.CONNECTING})


class PlaybackMachine:
    """``Disconnected -> Connecting -> Idle -> Loading -> Buffering -> Playing <-> Paused ->
    Finished``. Not thread-safe: use it on the actor loop only.

    ``generation`` grows on every load, cancel and disconnect; a caller that awaited something
    compares it with the generation it started with to learn that it was superseded.
    """

    def __init__(self) -> None:
        self.state = PlayerState.DISCONNECTED
        self.generation = 0
        self._load: _Load | None = None
        self._seen: set[int] = set()  # session ids that can never be ours again
        self._app_ours = True  # last receiver status showed our app (assumed until told)

    @property
    def has_load(self) -> bool:
        """A load is current (loading, playing, paused, or kept through a reconnect)."""
        return self._load is not None

    def begin_preparing(self) -> None:
        """Enter ``LOADING`` while preparing media (e.g. subtitle extraction) before ``LOAD``.

        Any earlier load is superseded silently: its statuses are dropped from now on.
        """
        if self.state in _OFFLINE:
            raise NotConnectedError("not connected to a device")
        self._forget_load()
        self.generation += 1
        self._set(PlayerState.LOADING)

    def begin_load(self, url: str) -> int:
        """Start a new load of ``url`` (unique per load); returns its generation.

        Any earlier load is superseded silently: its statuses are dropped from now on.
        """
        if self.state in _OFFLINE:
            raise NotConnectedError("not connected to a device")
        self._forget_load()
        self.generation += 1
        self._load = _Load(self.generation, url)
        self._set(PlayerState.LOADING)
        log.debug("load generation %d", self.generation)
        return self.generation

    def cancel(self) -> Step:
        """The user stopped: end the current load now, whatever the device reports later."""
        self.generation += 1
        ended = self._end(EndReason.CANCELLED)
        changed = False if self.state in _OFFLINE else self._set(PlayerState.IDLE)
        return Step(self.state, changed, ended)

    def feed(self, event: CastEvent) -> Step:
        if isinstance(event, ConnectionEvent):
            return self._connection(event.state)
        if isinstance(event, LoadFailure):
            return self._failure(event)
        if isinstance(event, MediaStatus):
            return self._media(event)
        if isinstance(event, ReceiverStatus):
            if not (event.is_ours and self._app_ours):
                # our app ended or (re)started: a new run numbers its media sessions from 1 again
                self._seen.clear()
            self._app_ours = event.is_ours
        return Step(self.state)  # ReceiverStatus: takeover is the controller's (M4.4.2)

    # -- inputs ------------------------------------------------------------------------

    def _connection(self, connection: ConnectionState) -> Step:
        offline = (ConnectionState.CONNECTING, ConnectionState.LOST, ConnectionState.FAILED)
        if connection in offline:  # FAILED: one attempt failed, pychromecast keeps trying
            return self._go(PlayerState.CONNECTING)
        if connection is ConnectionState.CONNECTED:
            load = self._load
            if load is None:
                return self._go(PlayerState.IDLE)
            load.resync = load.session_id is not None
            return self._go(load.media_state)
        # DISCONNECTED: the connection is closed for good, the load cannot go on
        self.generation += 1
        ended = self._end(EndReason.INTERRUPTED)
        return self._go(PlayerState.DISCONNECTED, ended)

    def _failure(self, failure: LoadFailure) -> Step:
        load = self._load
        if load is None:
            return Step(self.state, stale=True)
        if failure.error_code is not None:
            load.error_code = failure.error_code
        if load.session_id is None:  # failed before it ever played (the 404 case)
            ended = self._end(EndReason.ERROR)
            return self._go(PlayerState.IDLE, ended)
        return Step(self.state)  # the IDLE/ERROR of our session follows and ends it

    def _media(self, status: MediaStatus) -> Step:
        load, session = self._load, status.media_session_id
        if load is not None and load.resync:
            load.resync = False
            if session != load.session_id:  # our session ended while we were away
                self._drop(session)
                return self._go(PlayerState.IDLE, self._end(EndReason.INTERRUPTED))
        if load is None or session is None:
            return self._drop(session)
        if load.session_id is None:
            if session not in self._seen and self._first_of_new_session(status, load):
                return Step(self.state, stale=True)  # not adopted yet, not poisoned either
            if session in self._seen or not self._adoptable(status, load):
                return self._drop(session)
            load.session_id = session
            log.debug("generation %d adopted media session %d", load.generation, session)
        elif session != load.session_id:
            return self._drop(session)
        if status.state is CastState.IDLE:
            reason = None if status.idle_reason is None else _END_REASONS[status.idle_reason]
            if reason is None:
                return Step(self.state)
            ended = self._end(reason)
            final = PlayerState.FINISHED if reason is EndReason.FINISHED else PlayerState.IDLE
            return self._go(final, ended)
        target = _MEDIA_STATES.get(status.state)
        if target is None:  # UNKNOWN
            return Step(self.state)
        load.media_state = target
        return self._go(target)

    # -- helpers -----------------------------------------------------------------------

    @staticmethod
    def _adoptable(status: MediaStatus, load: _Load) -> bool:
        if status.content_id != load.url:
            return False
        return status.state in _MEDIA_STATES or (
            status.state is CastState.IDLE and status.idle_reason is IdleReason.ERROR
        )

    @staticmethod
    def _first_of_new_session(status: MediaStatus, load: _Load) -> bool:
        """The first status of a LOAD into a freshly started receiver app: plain ``IDLE`` (or
        ``UNKNOWN``) with the new session id and our URL, before ``BUFFERING`` (spike logs
        ``subs.log``, ``basic.log``). Its session must stay adoptable (M4.4 device run)."""
        plain = status.state is CastState.UNKNOWN or (
            status.state is CastState.IDLE and status.idle_reason is None
        )
        return plain and status.content_id == load.url

    def _drop(self, session: int | None) -> Step:
        if session is not None:
            self._seen.add(session)
        return Step(self.state, stale=True)

    def _forget_load(self) -> None:
        if self._load is not None and self._load.session_id is not None:
            self._seen.add(self._load.session_id)
        self._load = None

    def _end(self, reason: EndReason) -> LoadEnded | None:
        load = self._load
        if load is None:
            return None
        self._forget_load()
        ended = LoadEnded(load.generation, reason, load.error_code)
        log.info("load generation %d ended: %s", load.generation, reason)
        return ended

    def _go(self, state: PlayerState, ended: LoadEnded | None = None) -> Step:
        changed = self._set(state)
        return Step(self.state, changed, ended)

    def _set(self, state: PlayerState) -> bool:
        if state is self.state:
            return False
        log.debug("player state %s -> %s", self.state, state)
        self.state = state
        return True
