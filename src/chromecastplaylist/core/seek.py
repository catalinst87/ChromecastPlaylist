"""Seek-by-restart for growing outputs and the timeline offset (M2.6).

A Gen1 cannot seek inside a growing (chunked) output: it re-requests ranges that carry no position
and restarts near 0 (M2.1, decision 4 of "How M2.5 serves growing files and how M2.6 seeks").
So every seek, and every start at an offset (resume, M5.3), kills the job, starts a new one with
``-ss <target>`` (:func:`~chromecastplaylist.core.transcode.with_start`), serves it under a new URL
(new token) and sends a new ``LOAD``. ``SEEK`` is never sent. The receiver clock then restarts at
0, so the media position is ``offset + currentTime`` (:class:`TimelineMapper`).

The offset is measured, not assumed. ``-ss`` puts output time 0 at the target, but a copied
stream starts at the keyframe before it (an audio copy in a video transcode too), at negative
timestamps, and a Gen1 starts its clock at the earliest packet of the output, not at 0 (M2.6
device round, docs/spikes/m2-growing-file-findings.md section 7). So once the first fragment
exists, the stream reads the earliest packet time ``p`` (<= 0) of the output and sets the offset
to ``target + p``. Until then (about one fragment) and for the live pipe, which cannot be read
back, the offset is the target. :meth:`RestartingStream.measured_offset` waits for the measurement,
so subtitle cues can be moved by the real offset when the device fetches them (M4.7).

Each load has a generation number; its URL is the token that identifies it in the device's
statuses (``content_id``), so :meth:`RestartingStream.position` drops a status of an older load.
Runs on the actor loop only (one owner, no locks across threads).
"""

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from chromecastplaylist.core.cast_adapter import CastAdapter, LoadRequest, MediaStatus
from chromecastplaylist.core.errors import ChromecastPlaylistError, InvalidDataError, TranscodeError
from chromecastplaylist.core.models import PlayPlan
from chromecastplaylist.core.probe import first_packet_times
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.transcode import GrowingOutput, Progress, start_growing, with_start

log = logging.getLogger(__name__)

FTYP_BYTES = 28
MEASURE_EVERY_S = 0.25
MEASURE_FOR_S = 60.0
"""How often and how long the stream tries to read the output's first packets (M2.6 offset)."""

Build = Callable[[Path | None], list[str]]
"""A fragmented command builder for :func:`~chromecastplaylist.core.transcode.start_growing`."""


def _check_time(value: float, what: str) -> None:
    if not (math.isfinite(value) and value >= 0):
        raise InvalidDataError(f"{what} must be finite and not negative")


@dataclass(frozen=True, slots=True)
class TimelineMapper:
    """Receiver time <-> media time for an output that starts at ``offset`` s of the media.

    ``duration`` (the media's, None if unknown) bounds every media time. Receiver times below 0
    (or not finite, as a status can carry) count as 0.
    """

    offset: float = 0.0
    duration: float | None = None

    def __post_init__(self) -> None:
        _check_time(self.offset, "TimelineMapper: offset")
        if self.duration is not None:
            _check_time(self.duration, "TimelineMapper: duration")

    def clamp(self, media_time: float) -> float:
        """``media_time`` limited to ``[0, duration]``."""
        media_time = max(media_time, 0.0)
        return media_time if self.duration is None else min(media_time, self.duration)

    def to_media(self, receiver_time: float) -> float:
        """Media position for the receiver's ``currentTime``."""
        receiver = receiver_time if math.isfinite(receiver_time) else 0.0
        return self.clamp(self.offset + max(receiver, 0.0))

    def to_receiver(self, media_time: float) -> float:
        """Receiver time at which the media reaches ``media_time`` (0 for a point before offset)."""
        return max(self.clamp(media_time) - self.offset, 0.0)


class RestartingStream:
    """One growing output on one receiver, seekable by restart.

    ``build`` makes the fragmented command for an output (``build(None)``: the live pipe), as for
    :func:`~chromecastplaylist.core.transcode.start_growing`; the stream adds ``-ss``. ``server``
    must be started. :meth:`start` (at an offset) and :meth:`seek` stop the current job, revoke its
    URL, start a new job and load its URL. A newer call supersedes an older one still in progress:
    the older one stops its own job and sends no ``LOAD``; loads go out in call order. ``stop()``
    ends the job and the URL, not the receiver session (the caller decides that).

    ``prepare`` (optional) gets each ``LoadRequest`` right before it is sent and returns the one
    to send (the controller adds subtitle tracks and starts a load generation, M4.3); if it raises,
    the new job is stopped as for a failed ``LOAD``.

    ``on_failure`` (optional) is called on the loop with the error of a job that failed while it
    was the current one (not one that was stopped or replaced); M8.5 uses it to fall back from a
    hardware encoder.
    """

    def __init__(
        self,
        cast: CastAdapter,
        server: MediaServer,
        plan: PlayPlan,
        build: Build,
        *,
        content_type: str,
        duration: float | None = None,
        title: str | None = None,
        out_dir: Path | None = None,
        on_progress: Callable[[Progress], None] | None = None,
        prepare: Callable[[LoadRequest], LoadRequest] | None = None,
        on_failure: Callable[[TranscodeError], None] | None = None,
    ) -> None:
        self._cast = cast
        self._on_failure = on_failure
        self._prepare = prepare
        self._server = server
        self._plan = plan
        self._build = build
        self._content_type = content_type
        self._title = title
        self._out_dir = out_dir
        self._on_progress = on_progress
        self.mapper = TimelineMapper(0.0, duration)
        self.generation = 0
        self._current: tuple[GrowingOutput, str] | None = None
        self._loading = asyncio.Lock()  # one LOAD at a time, so the device gets them in order
        self._measuring: asyncio.Task[None] | None = None

    @property
    def output(self) -> GrowingOutput | None:
        """The current job's output (None before the first start, after stop or a failure)."""
        return None if self._current is None else self._current[0]

    @property
    def url(self) -> str | None:
        return None if self._current is None else self._current[1]

    async def start(self, at: float = 0.0) -> None:
        """Start (or restart) the output at ``at`` s of the media and load it (M2.6.3, resume)."""
        await self._restart(at)

    async def seek(self, target: float) -> None:
        """Seek by restart (M2.6.2): never a device ``SEEK``, also inside the written part."""
        await self._restart(target)

    async def reload(self, plan: PlayPlan, build: Build, at: float) -> None:
        """Switch to ``plan`` (another audio stream, M2.7) and restart at ``at`` s of the media.

        The same restart as :meth:`seek`: new job, new URL, new ``LOAD``, measured offset. The
        caller passes the current media position (:meth:`position` of the latest status), so the
        playback continues where it was. Later starts and seeks use the new plan.
        """
        _check_time(at, "the start position")
        self._plan, self._build = plan, build
        await self._restart(at)

    async def stop(self) -> None:
        """Stop the job and revoke its URL; supersedes a start or seek in progress. Idempotent."""
        self.generation += 1
        await self._drop()

    async def measured_offset(self, url: str) -> float:
        """The offset of the load at ``url`` once measured (M4.7: subtitle cues follow it).

        Waits for a measurement in progress (at most ``MEASURE_FOR_S``); if it gives up, the
        offset stays the target. For a URL that is no longer current it returns at once with the
        current offset: the caller's result is stale and the server refuses to serve it.
        """
        measuring = self._measuring
        if measuring is not None and url == self.url:
            await asyncio.wait([measuring])  # never cancels the measurement itself
        return self.mapper.offset

    def position(self, status: MediaStatus) -> float | None:
        """Media position for a status of the current load; None for any other (stale) status."""
        if self._current is None or status.content_id != self._current[1]:
            return None
        return self.mapper.to_media(status.current_time)

    async def _drop(self) -> None:
        current, self._current = self._current, None
        measuring, self._measuring = self._measuring, None
        if measuring is not None:
            measuring.cancel()  # its ffprobe is killed (the task is awaited below)
        if current is not None:
            output, url = current
            self._server.revoke(url)
            await asyncio.shield(output.job.stop())
        if measuring is not None:
            await asyncio.shield(asyncio.wait([measuring]))

    async def _restart(self, at: float) -> None:
        _check_time(at, "the start position")
        at = self.mapper.clamp(at)
        self.generation += 1
        generation = self.generation
        log.info("restart at %.3f s (generation %d)", at, generation)
        await self._drop()
        if generation != self.generation:  # superseded while the old job was stopped
            return
        output = await start_growing(
            self._plan,
            lambda out: with_start(self._build(out), at),
            out_dir=self._out_dir,
            on_progress=self._on_progress,
        )
        if generation != self.generation:  # superseded while starting
            await asyncio.shield(output.job.stop())
            return
        if output.job.output is None:
            url = self._server.add_live(output.job.chunks(), self._content_type, output.done)
        else:
            url = self._server.add_growing(output.job.output, self._content_type, output.done)
        self._current = (output, url)
        output.done.add_done_callback(lambda done: self._job_ended(output, done))
        self.mapper = TimelineMapper(at, self.mapper.duration)
        if at > 0 and output.job.output is not None:
            self._measuring = asyncio.create_task(self._measure(generation, output.job.output, at))
        try:
            async with self._loading:
                if generation != self.generation:  # superseded while an older LOAD was sent
                    return
                request = LoadRequest(url=url, content_type=self._content_type, title=self._title)
                if self._prepare is not None:
                    request = self._prepare(request)
                await self._cast.load(request)
        except BaseException:
            if generation == self.generation:  # nothing plays it: do not leave ffmpeg running
                await asyncio.shield(self._drop())
            raise

    def _job_ended(self, output: GrowingOutput, done: "asyncio.Task[None]") -> None:
        current = self._current is not None and self._current[0] is output
        if not current or done.cancelled() or self._on_failure is None:
            return  # stopped or replaced: ``_drop`` clears ``_current`` before it stops the job
        error = done.exception()
        if isinstance(error, TranscodeError):
            self._on_failure(error)

    async def _measure(self, generation: int, path: Path, at: float) -> None:
        """Set the offset to ``at`` + the earliest packet time of the output, once readable."""
        streams = sum(i is not None for i in (self._plan.video_index, self._plan.audio_index))
        for _ in range(int(MEASURE_FOR_S / MEASURE_EVERY_S)):
            await asyncio.sleep(MEASURE_EVERY_S)
            try:
                size = (await asyncio.to_thread(path.stat)).st_size
                if size <= FTYP_BYTES:  # delay_moov: no moov before the first fragment
                    continue
                first = await first_packet_times(path)
            except (OSError, ChromecastPlaylistError):
                continue  # not written yet, or already gone (a stop cancels this task anyway)
            if generation != self.generation:
                return
            if len(first) < streams:
                continue  # the first fragment is still partial
            preroll = min(min(first.values()), 0.0)
            self.mapper = TimelineMapper(max(at + preroll, 0.0), self.mapper.duration)
            log.info(
                "output starts %.3f s before %.3f s: offset %.3f", -preroll, at, self.mapper.offset
            )
            return
        log.warning("no packet times read from the output; offset stays at the target")
