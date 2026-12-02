#!/usr/bin/env python3
"""M4.4 device run: reconnect, takeover, device loss and position drift on a Chromecast.

Product code end to end: the real ``CoreService`` (its own discovery, media server, decision
engine and reconnect task) with ``PyChromecastAdapter``. The adapter is wrapped in a
``Recorder`` that timestamps every cast event the core receives and every call the core makes,
so the order of events can be read afterwards. The clip is the M3.3 one (15 min, direct play).

  uv run python scripts/device_reconnect.py --device "Living room"
  uv run python scripts/device_reconnect.py --device "Living room" --out findings.json
  uv run python scripts/device_reconnect.py --steps drift,reconnect   # no user action needed
  uv run python scripts/device_reconnect.py --host <device ip>        # no mDNS
  uv run python scripts/device_reconnect.py --play-timeout 180        # LOAD -> playing wait
  uv run python scripts/device_reconnect.py --steps takeover --takeover-resume phone-stopped

When the clip does not start (or the device does not connect), the script prints the recorded
timeline and the last cast events to stderr before it exits. The media server's request log
(method, file name or subtitle track, range, status; no address, no token) is on, at DEBUG.

Steps (default all, in this order):

drift      ~60 s of playback; the script asks for a status every 5 s and compares each one with
           the position interpolated from the previous one (the core's formula).
reconnect  the script drops the TCP socket under pychromecast (no CLOSE, no STOP; the core is
           not told), as a lost connection does: pychromecast's own reconnect and the core's
           resync run. Is the first media status after CONNECTED the answer to the core's
           request_status()? Does our session come back, with no LOAD sent?
takeover   USER: cast something else to the device (e.g. YouTube from a phone). Order of receiver
           status (app null / foreign) and media status; the core must report cast_taken_over
           and send no STOP. Then the core plays ours again (Play, at the kept position);
           ``resume`` in the findings has every status from that Play until PLAYING, a second
           cast_taken_over or the play timeout, plus pychromecast's app launches and receiver
           session ids. ``--takeover-resume phone-stopped`` first asks the user to stop the
           phone's cast and waits for the other app to end; ``now`` (default) resumes with it on.
vanish     USER: unplug the device's power, then (when asked) plug it back in. Time from the last
           device answer to LOST/FAILED and to cast_device_lost; pychromecast's own retries next
           to the core's attempts; time to CONNECTED after the replug.

A step whose user action does not happen in time is skipped (``skipped`` in its findings). The
device address is never printed. Playback is always stopped at the end (ours only: a foreign
app's cast is left alone). The last stdout line is the JSON findings (also written to --out).
"""

import argparse
import asyncio
import contextlib
import dataclasses
import itertools
import json
import logging
import os
import shutil
import socket
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).resolve().parent))
import device_subtitles as m33  # reuse the M3.3 clip

from chromecastplaylist.core.cast_adapter import (
    CastAdapter,
    CastEvent,
    CastListener,
    CastState,
    ConnectionEvent,
    ConnectionState,
    LoadFailure,
    MediaStatus,
    ReceiverStatus,
)
from chromecastplaylist.core.commands import LoadFiles, Play, SelectDevice, Stop
from chromecastplaylist.core.errors import (
    CastTakenOverError,
    ChromecastPlaylistError,
    DeviceLostError,
)
from chromecastplaylist.core.events import (
    DeviceSummary,
    ErrorOccurred,
    Event,
    PlayerState,
    StateChanged,
)
from chromecastplaylist.core.paths import temp_dir
from chromecastplaylist.core.service import CoreDeps, CoreService, ReconnectPolicy

STEPS = ("drift", "reconnect", "takeover", "vanish")
RESUME_MODES = ("now", "phone-stopped")  # takeover: resume with the other sender's cast on / ended
BACKDROP_APP_ID = "E8C28D3C"  # the receiver's idle screen: no cast app running
RECORDED_CALLS = frozenset(
    {"connect", "disconnect", "load", "stop", "play", "pause", "seek", "request_status"}
)
ACTIVE = frozenset({CastState.BUFFERING, CastState.PLAYING, CastState.PAUSED})
SESSION = frozenset({PlayerState.BUFFERING, PlayerState.PLAYING, PlayerState.PAUSED})
TIMELINE_MAX = 30
Prompt = Callable[[str, str], None]  # (step, text): tell the user what to do now
Drop = Callable[[CastAdapter], None]  # blocking: lose the adapter's socket (``reconnect`` step)


@dataclass(frozen=True, slots=True)
class Rec:
    """One recorded fact. ``kind``: ``event`` (cast event the core got), ``call`` (a call the
    core made), ``probe`` (a call the script made), ``core`` (a core event), ``raw`` (seen inside
    pychromecast: an app launch or a receiver status with its session id)."""

    t: float  # time.monotonic()
    kind: str
    what: object  # CastEvent, core Event, or the call name
    note: str = ""  # calls: "start", "ok" or the error code


@dataclass(frozen=True, slots=True)
class Timeouts:
    action: float = 120.0  # the user's takeover cast / unplug
    lost: float = 300.0  # connection loss seen -> cast_device_lost
    replug: float = 300.0  # replug prompt -> CONNECTED
    drift: float = 60.0  # drift step length
    poll: float = 5.0  # drift: status request interval
    probe: float = 2.0  # vanish: status request interval until the loss is seen
    play: float = 120.0  # a LOAD -> PLAYING (--play-timeout)
    settle: float = 5.0  # after a step's trigger: the statuses that follow it


class Recorder:
    """A ``CastAdapter`` that records what passes through it to ``inner``."""

    def __init__(self, inner: CastAdapter, log: list[Rec], drop: Drop | None = None) -> None:
        self.inner = inner
        self.log = log
        self.drop = drop_socket if drop is None else drop
        self.load_urls: set[str] = set()  # every URL the core loaded: "our" content
        self._listener: CastListener | None = None

    def set_listener(self, listener: CastListener | None) -> None:
        self._listener = listener
        self.inner.set_listener(None if listener is None else self._event)

    def _event(self, event: CastEvent) -> None:
        self.log.append(Rec(time.monotonic(), "event", event))
        if self._listener is not None:
            self._listener(event)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.inner, name)
        if name not in RECORDED_CALLS:
            return attr

        async def call(*args: Any, **kwargs: Any) -> Any:
            if name == "load":
                self.load_urls.add(args[0].url)
            return await self.timed("call", name, attr(*args, **kwargs))

        return call

    async def timed(self, kind: str, name: str, work: Awaitable[Any]) -> Any:
        self.log.append(Rec(time.monotonic(), kind, name, "start"))
        try:
            result = await work
        except ChromecastPlaylistError as exc:
            self.log.append(Rec(time.monotonic(), kind, name, exc.code))
            raise
        self.log.append(Rec(time.monotonic(), kind, name, "ok"))
        return result

    async def bounce(self) -> None:
        """Lose the socket (no CLOSE, no STOP); the core is not told. pychromecast reconnects by
        itself on the same object, the core sees LOST, CONNECTING, CONNECTED and resyncs."""
        loop = asyncio.get_running_loop()
        await self.timed("probe", "drop_socket", loop.run_in_executor(None, self.drop, self.inner))

    async def probe_status(self) -> None:
        with contextlib.suppress(ChromecastPlaylistError):
            await self.timed("probe", "request_status", self.inner.request_status())

    async def stop_ours(self) -> None:
        await self.timed("probe", "stop", self.inner.stop())


def drop_socket(adapter: CastAdapter) -> None:
    """Shut the TCP socket of a connected ``PyChromecastAdapter`` down, as a network loss would.

    No CONNECT/CLOSE handshake and no app stop: pychromecast's worker reads EOF, reports LOST
    (its channel CLOSE fails silently: it refuses to send while reconnecting) and reconnects on
    the same ``Chromecast`` object. ``SSLSocket.shutdown`` sends no TLS close_notify; the device
    sees a TCP FIN (a real loss sends nothing and is seen by the heartbeat; the ``vanish`` step
    covers that). Taken under pychromecast's socket lock, so no read or write is cut in half.
    """
    session = getattr(adapter, "_session", None)
    client = getattr(getattr(session, "cast", None), "socket_client", None)
    if client is None or client.socket is None:
        raise RuntimeError("no connected pychromecast socket to drop")
    with client._socket_lock:
        client.socket.shutdown(socket.SHUT_RDWR)


def watch_receiver(adapter: CastAdapter, log: list[Rec]) -> None:
    """Record, on the current pychromecast cast of a ``PyChromecastAdapter``, every app launch
    pychromecast sends (``start_app`` and the media controller's own launch) and every receiver
    status with the first 8 characters of its session id (tells a relaunch of our app from the
    same session). Script-only instrumentation for the takeover resume (handoff 152 D4)."""
    session = getattr(adapter, "_session", None)
    client = getattr(getattr(session, "cast", None), "socket_client", None)
    receiver = getattr(client, "receiver_controller", None)
    if receiver is None:
        return  # not a pychromecast adapter (tests) or not connected
    launch = receiver.launch_app

    def launch_app(app_id: str, **kwargs: Any) -> None:
        log.append(Rec(time.monotonic(), "raw", "launch_app", app_id))
        launch(app_id, **kwargs)

    receiver.launch_app = launch_app

    class Listener:
        def new_cast_status(self, status: Any) -> None:
            app = "null" if status.app_id is None else status.app_id
            sid = (status.session_id or "none")[:8]
            log.append(Rec(time.monotonic(), "raw", "receiver", f"app={app} session={sid}"))

    receiver.register_status_listener(Listener())


# -- pure helpers (unit tested) ------------------------------------------------------------


def pick_device(available: Sequence[DeviceSummary], name: str | None) -> DeviceSummary | None:
    """The device named ``name`` (case-insensitive), or the only one when no name is given."""
    if name is None:
        return available[0] if len(available) == 1 else None
    wanted = name.casefold()
    return next((d for d in available if d.name.casefold() == wanted), None)


def describe(rec: Rec, ours: Iterable[str]) -> str:
    """One line without addresses or URLs."""
    what = rec.what
    if isinstance(what, ReceiverStatus):
        app = "ours" if what.is_ours else ("null" if what.app_id is None else what.app_id)
        return f"receiver app={app}"
    if isinstance(what, MediaStatus):
        content = (
            "none"
            if what.content_id is None
            else ("ours" if what.content_id in set(ours) else "foreign")
        )
        reason = f"/{what.idle_reason}" if what.idle_reason else ""
        return (
            f"media {what.state}{reason} session={what.media_session_id} "
            f"content={content} t={what.current_time:.1f}"
        )
    if isinstance(what, ConnectionEvent):
        return f"connection {what.state}"
    if isinstance(what, LoadFailure):
        return f"load failure {what.kind} {what.error_code}"
    if isinstance(what, ErrorOccurred):
        return f"core error {what.code}"
    if isinstance(what, StateChanged):
        return f"core state {what.state}"
    if isinstance(what, str):
        return f"{rec.kind} {what} {rec.note}"
    return f"{rec.kind} {type(what).__name__}"


def timeline(
    recs: Sequence[Rec], origin: float, ours: Iterable[str], limit: int = TIMELINE_MAX
) -> list[str]:
    """``+<ms> <description>``, positions left out (they are many and say little here)."""
    urls = set(ours)
    lines = [
        f"+{(r.t - origin) * 1000:.0f}ms {describe(r, urls)}"
        for r in recs
        if not (r.kind == "core" and type(r.what).__name__ == "PositionChanged")
    ]
    return lines[:limit]


def _first(recs: Sequence[Rec], test: Callable[[Rec], bool]) -> Rec | None:
    return next((r for r in recs if test(r)), None)


def _secs(later: Rec | None, earlier: Rec | float | None) -> float | None:
    if later is None or earlier is None:
        return None
    start = earlier.t if isinstance(earlier, Rec) else earlier
    return round(later.t - start, 3)


def _starts(recs: Sequence[Rec], kind: str, name: str) -> int:
    return sum(1 for r in recs if r.kind == kind and r.what == name and r.note == "start")


def _is(cls: type) -> Callable[[Rec], bool]:
    return lambda r: r.kind == "event" and isinstance(r.what, cls)


LOSS = frozenset({ConnectionState.LOST, ConnectionState.FAILED, ConnectionState.DISCONNECTED})


def is_blank(status: object) -> bool:
    """pychromecast's own empty media status at a channel loss or app change (no device answer)."""
    return (
        isinstance(status, MediaStatus)
        and status.media_session_id is None
        and status.content_id is None
        and status.state is CastState.UNKNOWN
    )


def is_loss(r: Rec) -> bool:
    return r.kind == "event" and isinstance(r.what, ConnectionEvent) and r.what.state in LOSS


def _core_error(code: str) -> Callable[[Rec], bool]:
    return lambda r: isinstance(r.what, ErrorOccurred) and r.what.code == code


def our_session(recs: Sequence[Rec], ours: Iterable[str]) -> int | None:
    """The session id of the last active media status for our content."""
    urls = set(ours)
    for r in reversed(recs):
        s = r.what
        if isinstance(s, MediaStatus) and s.content_id in urls and s.state in ACTIVE:
            return s.media_session_id
    return None


def drift_findings(statuses: Sequence[MediaStatus]) -> dict[str, object]:
    """Error of the core's interpolation (last status moved on by the time since, at its rate)
    against the next status, over consecutive PLAYING statuses of one session."""
    errors = [
        b.current_time - (a.current_time + (b.received_at - a.received_at) * a.playback_rate)
        for a, b in itertools.pairwise(statuses)
        if a.state is b.state is CastState.PLAYING and a.media_session_id == b.media_session_id
    ]
    if not errors:
        return {"samples": 0}
    playing = [s for s in statuses if s.state is CastState.PLAYING]
    span = playing[-1].received_at - playing[0].received_at
    rate = (playing[-1].current_time - playing[0].current_time) / span if span > 0 else None
    return {
        "samples": len(errors),
        "max_abs_error_s": round(max(abs(e) for e in errors), 3),
        "mean_error_s": round(sum(errors) / len(errors), 3),
        "measured_rate": None if rate is None else round(rate, 4),
        "span_s": round(span, 1),
    }


def reconnect_findings(
    recs: Sequence[Rec], ours: Iterable[str], session_before: int | None
) -> dict[str, object]:
    """After the bounce: the first media status vs the core's request_status()."""
    urls = set(ours)
    connected = _first(recs, lambda r: r.what == ConnectionEvent(ConnectionState.CONNECTED))
    after = [] if connected is None else [r for r in recs if r.t >= connected.t]
    request = _first(after, lambda r: r.kind == "call" and r.what == "request_status")
    media = [r for r in after if _is(MediaStatus)(r)]
    first = media[0] if media else None
    first_status = first.what if first is not None and isinstance(first.what, MediaStatus) else None
    return {
        "connected": connected is not None,
        "request_status_sent": request is not None,
        "request_after_connected_s": _secs(request, connected),
        "media_statuses_before_request": sum(
            1 for r in media if request is None or r.t < request.t
        ),
        "first_media_after_connected_s": _secs(first, connected),
        "first_media_status": None if first is None else describe(first, urls),
        "first_status_after_request": None
        if first is None or request is None
        else first.t >= request.t,
        "session_before": session_before,
        "session_same": None
        if first_status is None
        else first_status.media_session_id == session_before,
        "loads_sent": _starts(recs, "call", "load"),
        "stops_sent": _starts(recs, "call", "stop"),
        "timeline": timeline(recs, recs[0].t if recs else 0.0, urls),
    }


def takeover_findings(recs: Sequence[Rec], ours: Iterable[str]) -> dict[str, object]:
    """Order of the receiver and media statuses when another app takes the receiver."""
    urls = set(ours)

    def foreign_media(r: Rec) -> bool:
        s = r.what
        return r.kind == "event" and isinstance(s, MediaStatus) and s.content_id not in urls

    def foreign_receiver(r: Rec) -> bool:
        return r.kind == "event" and isinstance(r.what, ReceiverStatus) and not r.what.is_ours

    receiver = _first(recs, foreign_receiver)
    media = _first(recs, foreign_media)
    starts = [r for r in (receiver, media) if r is not None]
    origin = min(r.t for r in starts) if starts else None
    reported = [r for r in recs if _core_error(CastTakenOverError.code)(r)]
    return {
        "seen": origin is not None,
        "receiver_not_ours_first": receiver is not None
        and (media is None or receiver.t <= media.t),
        "first_receiver_app": None if receiver is None else describe(receiver, urls),
        "app_null_seen": any(
            isinstance(r.what, ReceiverStatus) and r.what.app_id is None for r in recs
        ),
        "taken_over_reported": len(reported),
        "report_after_s": _secs(reported[0] if reported else None, origin),
        "stops_sent": _starts(recs, "call", "stop"),
        "loads_sent": _starts(recs, "call", "load"),
        "timeline": []
        if origin is None
        else timeline([r for r in recs if r.t >= origin], origin, urls),
    }


def vanish_findings(recs: Sequence[Rec], replug_at: float | None) -> dict[str, object]:
    """Times from the device's last answer to the connection events and to cast_device_lost."""
    loss = _first(recs, is_loss)
    if loss is None:
        return {"loss_seen": False}
    answers = [
        r
        for r in recs
        if r.t < loss.t
        and r.kind == "event"
        and isinstance(r.what, MediaStatus | ReceiverStatus)
        and not is_blank(r.what)  # D3: pychromecast's blank status at the loss is no answer
    ]
    last_answer = answers[-1] if answers else None
    after = [r for r in recs if r.t >= loss.t]
    states = [r.what.state for r in after if isinstance(r.what, ConnectionEvent)]
    attempts: list[dict[str, object]] = []
    start: Rec | None = None
    for r in after:  # the core's connect() calls: start, then "ok" or an error code
        if r.kind == "call" and r.what == "connect":
            if r.note == "start":
                start = r
            elif start is not None:
                attempts.append(
                    {"at_s": _secs(start, loss), "result": r.note, "took_s": _secs(r, start)}
                )
                start = None
    device_lost = _first(after, _core_error(DeviceLostError.code))
    back = (
        None
        if replug_at is None
        else _first(
            [r for r in after if r.t >= replug_at],
            lambda r: r.what == ConnectionEvent(ConnectionState.CONNECTED),
        )
    )
    return {
        "loss_seen": True,
        "first_loss_event": str(states[0]) if states else None,
        "detect_after_last_answer_s": _secs(loss, last_answer),
        "device_lost_after_loss_s": _secs(device_lost, loss),
        "connection_events": {str(s): states.count(s) for s in dict.fromkeys(states)},
        "connection_events_s": [
            f"+{(r.t - loss.t):.1f}s {describe(r, ())}"
            for r in after
            if isinstance(r.what, ConnectionEvent)
        ][:TIMELINE_MAX],
        "core_connect_attempts": attempts[:TIMELINE_MAX],
        "replugged": replug_at is not None,
        "connected_after_replug_s": _secs(back, replug_at),
        "loads_sent": _starts(after, "call", "load"),
        "stops_sent": _starts(after, "call", "stop"),
    }


RESUME_TIMELINE_MAX = 80


def resume_findings(recs: Sequence[Rec], ours: Iterable[str]) -> dict[str, object]:
    """From the ``Play`` after a takeover: did our app start, and what ended it again."""
    urls = set(ours)
    origin = recs[0].t if recs else 0.0
    apps = [r for r in recs if _is(ReceiverStatus)(r)]
    ours_at = _first(apps, lambda r: isinstance(r.what, ReceiverStatus) and r.what.is_ours)
    left = (
        None
        if ours_at is None
        else _first(
            [r for r in apps if r.t > ours_at.t],
            lambda r: isinstance(r.what, ReceiverStatus) and not r.what.is_ours,
        )
    )
    playing = _first(
        recs, lambda r: isinstance(r.what, StateChanged) and r.what.state is PlayerState.PLAYING
    )
    load = _first(recs, lambda r: r.kind == "call" and r.what == "load" and r.note == "start")
    return {
        "receiver_apps": [describe(r, urls) for r in apps][:TIMELINE_MAX],
        "ours_after_s": _secs(ours_at, origin),
        "left_ours_after_s": _secs(left, origin),
        "left_ours_to": None if left is None else describe(left, urls),
        "left_ours_after_load_s": _secs(left, load),
        "playing_after_s": _secs(playing, origin),
        "taken_over_again": sum(1 for r in recs if _core_error(CastTakenOverError.code)(r)),
        "launches": [r.note for r in recs if r.kind == "raw" and r.what == "launch_app"],
        "loads_sent": _starts(recs, "call", "load"),
        "stops_sent": _starts(recs, "call", "stop"),
        "timeline": timeline(recs, origin, urls, RESUME_TIMELINE_MAX),
    }


def other_app_ended(recs: Sequence[Rec]) -> bool:
    """The last receiver status shows no app (or the idle screen): the other sender stopped."""
    apps = [r.what for r in recs if isinstance(r.what, ReceiverStatus)]
    return bool(apps) and apps[-1].app_id in (None, BACKDROP_APP_ID)


# -- the run -------------------------------------------------------------------------------


def wait_for(predicate: Callable[[], bool], timeout: float, step: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(step)
    return True


def print_prompt(step: str, text: str) -> None:
    print(f"\nUSER ACTION ({step}): {text}", flush=True)


class Run:
    def __init__(
        self,
        deps: CoreDeps,
        *,
        manual_hosts: Sequence[str] = (),
        timeouts: Timeouts = Timeouts(),
        reconnect: ReconnectPolicy | None = None,
        prompt: Prompt = print_prompt,
        drop: Drop | None = None,
        resume: str = "now",
    ) -> None:
        if resume not in RESUME_MODES:
            raise ValueError(f"resume must be one of {RESUME_MODES}")
        self.log: list[Rec] = []
        self.timeouts = timeouts
        self.prompt = prompt
        self.resume = resume
        made: list[Recorder] = []

        def adapter() -> CastAdapter:
            made.append(Recorder(deps.adapter(), self.log, drop))
            return made[-1]

        self.service = CoreService(
            dataclasses.replace(deps, adapter=adapter),
            manual_hosts=manual_hosts,
            reconnect=reconnect,
        )
        self.rec = made[0]

    # -- plumbing ----------------------------------------------------------------------

    def on_loop(self, work: Coroutine[Any, Any, Any], timeout: float = 60.0) -> Any:
        loop = self.service._loop
        if loop is None:
            raise RuntimeError("the core is not running")
        return asyncio.run_coroutine_threadsafe(work, loop).result(timeout)

    def since(self, mark: int) -> list[Rec]:
        return self.log[mark:]

    def seen(self, mark: int, test: Callable[[Rec], bool]) -> bool:
        return any(test(r) for r in self.log[mark:])

    @property
    def state(self) -> PlayerState:
        return self.service.snapshot().state

    def _core_event(self, event: Event) -> None:
        self.log.append(Rec(time.monotonic(), "core", event))

    def ensure_playing(self) -> bool:
        if self.state in SESSION:
            return True
        self.service.dispatch(Play())  # after a release: reload at the kept position
        return wait_for(lambda: self.state is PlayerState.PLAYING, self.timeouts.play)

    # -- steps -------------------------------------------------------------------------

    def start(self, name: str | None, video: Path) -> None:
        self.service.start()
        self.service.subscribe(self._core_event)
        found: list[DeviceSummary] = []

        def chosen() -> bool:
            device = pick_device(self.service.snapshot().devices.available, name)
            found[:] = [] if device is None else [device]
            return bool(found)

        if not wait_for(chosen, m33.DISCOVERY_SECONDS * 2):
            raise SystemExit("the device was not found (use --device NAME, or --host)")
        print(f"found device {found[0].name!r}", flush=True)
        self.service.dispatch(SelectDevice(found[0].uuid))
        if not wait_for(lambda: self.service.snapshot().devices.selected == found[0].uuid, 30):
            self.report()
            raise SystemExit("could not connect to the device")
        self.service.dispatch(LoadFiles((video,)))
        if not wait_for(lambda: self.state is PlayerState.PLAYING, self.timeouts.play):
            self.report()
            raise SystemExit(f"the clip did not start playing (state {self.state})")

    def report(self, out: TextIO | None = None) -> None:
        """What happened so far, address-free: the timeline from the start (core events, the
        core's calls) and the last cast events the core got. For a start that failed."""
        out = out or sys.stderr
        urls, log = self.rec.load_urls, list(self.log)
        print("timeline (first entries):", file=out)
        for line in timeline(log, log[0].t if log else 0.0, urls):
            print(f"  {line}", file=out)
        events = [r for r in log if r.kind == "event"][-TIMELINE_MAX:]
        print(f"last cast events ({len(events)}):", file=out)
        for line in timeline(events, log[0].t if log else 0.0, urls):
            print(f"  {line}", file=out)
        out.flush()

    def drift(self) -> dict[str, object]:
        mark = len(self.log)
        end = time.monotonic() + self.timeouts.drift
        while time.monotonic() < end:
            self.on_loop(self.rec.probe_status())
            time.sleep(self.timeouts.poll)
        self.on_loop(self.rec.probe_status())
        time.sleep(0.5)
        urls = self.rec.load_urls
        statuses = [
            r.what
            for r in self.since(mark)
            if r.kind == "event" and isinstance(r.what, MediaStatus) and r.what.content_id in urls
        ]
        return drift_findings(statuses)

    def reconnect(self) -> dict[str, object]:
        session = our_session(self.log, self.rec.load_urls)
        mark = len(self.log)
        self.on_loop(self.rec.bounce())
        wait_for(lambda: self.seen(mark, _is(MediaStatus)) and self.state in SESSION, 20)
        time.sleep(self.timeouts.settle)  # late statuses (pychromecast's own GET_STATUS) count too
        found = reconnect_findings(self.since(mark), self.rec.load_urls, session)
        return found | {"core_state_after": str(self.state)}

    def takeover(self) -> dict[str, object]:
        mark = len(self.log)
        self.prompt(
            "takeover",
            "cast something else to this device now (for example a YouTube video from a "
            f"phone). Waiting up to {self.timeouts.action:.0f} s.",
        )
        if not wait_for(
            lambda: self.seen(mark, _core_error(CastTakenOverError.code)), self.timeouts.action
        ):
            return {"skipped": "no takeover seen in time"} | takeover_findings(
                self.since(mark), self.rec.load_urls
            )
        time.sleep(self.timeouts.settle)  # the statuses that follow the takeover
        found = takeover_findings(self.since(mark), self.rec.load_urls)
        found["resume_mode"] = self.resume
        if self.resume == "phone-stopped":
            self.prompt(
                "takeover",
                "stop the cast on the phone now (disconnect in the phone app). "
                f"Waiting up to {self.timeouts.action:.0f} s for the other app to end.",
            )
            found["other_app_ended"] = wait_for(
                lambda: other_app_ended(self.log), self.timeouts.action
            )
            time.sleep(self.timeouts.settle)
        self.prompt("takeover", "the script now casts its clip again (no action needed).")
        watch_receiver(self.rec.inner, self.log)  # D4: launches and session ids from here on
        mark = len(self.log)
        self.service.dispatch(Play())  # reload at the kept position
        wait_for(
            lambda: (
                self.state is PlayerState.PLAYING
                or self.seen(mark, _core_error(CastTakenOverError.code))
            ),
            self.timeouts.play,
        )
        time.sleep(self.timeouts.settle)  # D4: what follows PLAYING or the second release
        found["resumed"] = self.state is PlayerState.PLAYING
        found["resume"] = resume_findings(self.since(mark), self.rec.load_urls)
        return found

    def vanish(self) -> dict[str, object]:
        mark = len(self.log)
        self.prompt(
            "vanish",
            "unplug the Chromecast's power now. "
            f"Waiting up to {self.timeouts.action:.0f} s for the connection to drop.",
        )
        deadline = time.monotonic() + self.timeouts.action
        while not self.seen(mark, is_loss):  # a status request every few s dates the unplug
            if time.monotonic() > deadline:
                return {"skipped": "no connection loss seen in time"}
            with contextlib.suppress(TimeoutError, ChromecastPlaylistError):
                self.on_loop(self.rec.probe_status(), self.timeouts.probe * 5)
            time.sleep(self.timeouts.probe)
        wait_for(
            lambda: self.seen(mark, _core_error(DeviceLostError.code)), self.timeouts.lost, 0.5
        )
        self.prompt(
            "vanish",
            "plug the Chromecast back in now. "
            f"Waiting up to {self.timeouts.replug:.0f} s for it to reconnect.",
        )
        replug_at = time.monotonic()
        back = ConnectionEvent(ConnectionState.CONNECTED)
        wait_for(
            lambda: any(r.what == back and r.t >= replug_at for r in self.since(mark)),
            self.timeouts.replug,
            0.5,
        )
        time.sleep(self.timeouts.settle)
        return vanish_findings(self.since(mark), replug_at) | {"core_state_after": str(self.state)}

    def finish(self) -> None:
        """Stop our playback (the core's Stop, then a direct STOP if ours still runs)."""
        try:
            self.service.dispatch(Stop())
            wait_for(lambda: self.state not in SESSION, 10)
            receivers = [r.what for r in self.log if isinstance(r.what, ReceiverStatus)]
            media = [
                r.what
                for r in self.log
                if isinstance(r.what, MediaStatus) and r.what.content_id in self.rec.load_urls
            ]
            if receivers and receivers[-1].is_ours and media and media[-1].state in ACTIVE:
                with contextlib.suppress(Exception):
                    self.on_loop(self.rec.stop_ours(), 15)
        finally:
            self.service.shutdown()


def run(
    deps: CoreDeps,
    name: str | None,
    video: Path,
    steps: Sequence[str] = STEPS,
    **options: Any,
) -> dict[str, object]:
    """Play ``video`` on the device and run ``steps``; returns the findings."""
    session = Run(deps, **options)
    findings: dict[str, object] = {}
    try:
        session.start(name, video)
        for step in steps:
            print(f"\nSTEP {step}", flush=True)
            if not session.ensure_playing():
                findings[step] = {"skipped": "our clip is not playing"}
                continue
            findings[step] = getattr(session, step)()
            print(json.dumps({step: findings[step]}, indent=2), flush=True)
    finally:
        session.finish()
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=os.environ.get("CHROMECAST_TEST_HOST"))
    parser.add_argument("--device", help="friendly name, when mDNS finds several devices")
    parser.add_argument("--work", type=Path, default=temp_dir() / "m44-device")
    parser.add_argument("--steps", default=",".join(STEPS), help=f"comma list of {STEPS}")
    parser.add_argument("--drift", type=float, default=60.0, help="drift step seconds")
    parser.add_argument("--action-timeout", type=float, default=120.0)
    parser.add_argument(
        "--play-timeout", type=float, default=120.0, help="seconds from LOAD to playing"
    )
    parser.add_argument(
        "--takeover-resume",
        choices=RESUME_MODES,
        default="now",
        help="takeover: resume with the other cast still on (now) or after the user stopped it",
    )
    parser.add_argument("--out", type=Path, help="also write the JSON findings here")
    args = parser.parse_args()
    steps = [s for s in args.steps.split(",") if s]
    if unknown := set(steps) - set(STEPS):
        parser.error(f"unknown steps: {sorted(unknown)}")
    if shutil.which("ffmpeg") is None:
        print("ffmpeg is not installed", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("pychromecast").setLevel(logging.WARNING)  # its INFO lines name the host
    # media server request log (DEBUG): method, file name or track, range, status; no address
    logging.getLogger("chromecastplaylist.core.server").setLevel(logging.DEBUG)
    video, _ext = asyncio.run(m33.prepare(args.work, m33.STEP_CLIP_SECONDS, fast=True))
    timeouts = Timeouts(action=args.action_timeout, drift=args.drift, play=args.play_timeout)
    findings = run(
        CoreDeps(),
        args.device,
        video,
        steps,
        manual_hosts=[args.host] if args.host else [],
        timeouts=timeouts,
        resume=args.takeover_resume,
    )
    text = json.dumps(findings)
    if args.out:
        args.out.write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
