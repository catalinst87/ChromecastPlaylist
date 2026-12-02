"""Device profile probe (M9.6.1): make the test clips, cast each one, record what plays.

:func:`profile_device` runs everything for one device and returns a
:class:`~chromecastplaylist.core.device_profile.ProfileExport`:

1. :func:`generate_clips` makes the :data:`~chromecastplaylist.core.device_profile.CLIPS` with
   ffmpeg from ``lavfi`` sources (each a supervised ``TranscodeJob``: own process group, killed on
   cancel or failure). Finished clips are kept in a cache folder and reused; a clip this ffmpeg
   cannot make (no encoder) is ``SKIPPED``.
2. :func:`run_probe` serves each clip on a ``MediaServer`` and LOADs it through the
   ``CastAdapter`` (never pychromecast directly). ``PLAYED``: the device reported PLAYING for the
   clip and no error during the watch time; ``REJECTED``: a load failure or IDLE/ERROR;
   ``NO_START``: no PLAYING within the load timeout. When an ``ask`` callback is given, the
   person watching answers whether a played clip really looked and sounded right
   (``confirmed``), because the protocol alone validates nothing (decisions.md, M1.1).
   The reference clip (H.264 High 1080p30) must play, or :class:`ProfileProbeError` stops the run.
3. :func:`fetch_firmware` reads the build number from the device's ``/setup/eureka_info`` (only
   the build fields are kept; the rest of the reply, which holds the name and addresses, is
   dropped unread). None when the device does not answer it.
"""

import asyncio
import contextlib
import datetime
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

import aiohttp

from chromecastplaylist import __version__
from chromecastplaylist.core import paths
from chromecastplaylist.core.cast_adapter import (
    DEFAULT_SUBTITLE_TRACK_ID,
    CastAdapter,
    CastEvent,
    CastState,
    ConnectionEvent,
    ConnectionState,
    IdleReason,
    LoadFailure,
    LoadRequest,
    MediaStatus,
    TextTrack,
)
from chromecastplaylist.core.device_manager import Device
from chromecastplaylist.core.device_profile import (
    CLIP_SECONDS,
    CLIPS,
    REFERENCE_CLIP,
    ClipKind,
    ClipResult,
    Outcome,
    ProbeClip,
    ProfileExport,
    build_export,
    clean_firmware,
)
from chromecastplaylist.core.devices import select_profile
from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    DeviceLostError,
    ProfileProbeError,
)
from chromecastplaylist.core.server import MediaServer, content_type_for, url_host
from chromecastplaylist.core.transcode import TranscodeJob

log = logging.getLogger(__name__)

CLIPS_SUBDIR: Final = "profile-clips-v1"  # bump when a clip command changes
LOAD_WAIT_S: Final = 20.0
PLAY_WAIT_S: Final = 6.0
CLEANUP_WAIT_S: Final = 5.0
FIRMWARE_TIMEOUT_S: Final = 5.0
FIRMWARE_MAX_BYTES: Final = 64 * 1024
EUREKA_PORT: Final = 8008
SUBTITLE_TEXT: Final = "ChromecastPlaylist subtitle test"
_MUXERS: Final = {"mp4": "mp4", "matroska": "matroska", "webm": "webm"}

Ask = Callable[[ProbeClip], Awaitable[bool | None]]
"""Asked after a clip played: True looks/sounds right, False not, None not sure."""
Progress = Callable[[int, int, ProbeClip], None]
"""Called before each clip: ``(1-based index, total, clip)``."""
FirmwareReader = Callable[[str], Awaitable[str | None]]


def clips_dir() -> Path:
    """Where generated clips are cached (disposable)."""
    return paths.cache_dir() / CLIPS_SUBDIR


def clip_command(ffmpeg: str, clip: ProbeClip, output: Path) -> list[str]:
    """The ffmpeg command that makes ``clip`` at ``output`` (lavfi sources only, no input file)."""
    seconds = str(CLIP_SECONDS)
    argv = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if clip.has_video:
        size = f"{clip.width}x{clip.height}"
        argv += ["-f", "lavfi", "-i", f"testsrc2=size={size}:rate={clip.fps}:duration={seconds}"]
    argv += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}"]
    argv += ["-map", "0:v:0", "-map", "1:a:0"] if clip.has_video else ["-map", "0:a:0"]
    argv += [*clip.video, *clip.audio, "-ac", str(clip.channels), "-t", seconds]
    if clip.container == "mp4":
        argv += ["-movflags", "+faststart"]
    return [*argv, "-f", _MUXERS[clip.container], str(output)]


def subtitle_vtt() -> str:
    return f"WEBVTT\n\n00:00:00.000 --> 00:00:{CLIP_SECONDS:02d}.000\n{SUBTITLE_TEXT}\n"


def _finish_clip(part: Path, target: Path) -> None:
    part.replace(target)


async def generate_clips(
    ffmpeg: str, directory: Path, clips: Sequence[ProbeClip] = CLIPS
) -> dict[str, Path | None]:
    """Make the clips that are not in ``directory`` yet; ``clip id -> file`` (None: this ffmpeg
    could not make it). A clip is written as ``<id>.part<ext>`` and renamed when complete, so an
    interrupted run never leaves a half clip that a later run would reuse."""
    await asyncio.to_thread(paths.ensure_dir, directory)
    vtt = directory / "vtt_subtitle.vtt"
    await asyncio.to_thread(vtt.write_text, subtitle_vtt(), "utf-8")
    files: dict[str, Path | None] = {}
    for clip in clips:
        target = directory / f"{clip.id}{clip.extension}"
        if await asyncio.to_thread(target.is_file):
            files[clip.id] = target
            continue
        part = directory / f"{clip.id}.part{clip.extension}"
        job = TranscodeJob(clip_command(ffmpeg, clip, part), part)
        try:
            await job.start()
            await job.wait()
            await asyncio.to_thread(_finish_clip, part, target)
        except ChromecastPlaylistError as exc:
            await asyncio.shield(job.stop())
            log.warning("profile clip %s cannot be made (%s): skipped", clip.id, exc.code)
            files[clip.id] = None
            continue
        except BaseException:
            await asyncio.shield(job.stop())
            raise
        files[clip.id] = target
    return files


def _ours(status: MediaStatus, url: str) -> bool:
    return status.content_id in (None, url)


async def _watch(
    queue: "asyncio.Queue[CastEvent]", url: str, load_wait_s: float, play_s: float
) -> tuple[Outcome, int | None]:
    """Follow the events of one LOAD until it played ``play_s`` seconds, failed or timed out."""
    deadline = time.monotonic() + load_wait_s
    playing_until: float | None = None
    while True:
        end = deadline if playing_until is None else playing_until
        try:
            event = await asyncio.wait_for(queue.get(), max(0.0, end - time.monotonic()))
        except TimeoutError:
            return (Outcome.NO_START, None) if playing_until is None else (Outcome.PLAYED, None)
        match event:
            case LoadFailure():
                return Outcome.REJECTED, event.error_code
            case MediaStatus() if _ours(event, url):
                if event.state is CastState.PLAYING and playing_until is None:
                    playing_until = time.monotonic() + play_s
                elif event.state is CastState.IDLE and event.idle_reason is IdleReason.ERROR:
                    return Outcome.REJECTED, None
                elif event.state is CastState.IDLE and event.idle_reason is IdleReason.FINISHED:
                    played = playing_until is not None
                    return (Outcome.PLAYED if played else Outcome.NO_START), None
            case ConnectionEvent(state=ConnectionState.FAILED):
                raise DeviceLostError("the connection to the device failed during the probe")


async def _quietly(work: Awaitable[object]) -> None:
    try:
        await asyncio.wait_for(work, CLEANUP_WAIT_S)
    except (ChromecastPlaylistError, TimeoutError, OSError):
        log.debug("profile probe cleanup call failed", exc_info=True)


async def _probe_clip(
    clip: ProbeClip,
    path: Path,
    *,
    adapter: CastAdapter,
    server: MediaServer,
    queue: "asyncio.Queue[CastEvent]",
    ask: Ask | None,
    load_wait_s: float,
    play_s: float,
) -> ClipResult:
    url = server.add(path, content_type_for(clip.container, has_video=clip.has_video))
    tracks: tuple[TextTrack, ...] = ()
    if clip.kind is ClipKind.SUBTITLE:
        sub = server.add_subtitle(url, DEFAULT_SUBTITLE_TRACK_ID, path.with_suffix(".vtt"))
        tracks = (TextTrack(DEFAULT_SUBTITLE_TRACK_ID, sub, "en", "Test"),)
    try:
        while not queue.empty():  # statuses of the previous clip
            queue.get_nowait()
        request = LoadRequest(
            url=url,
            content_type=content_type_for(clip.container, has_video=clip.has_video),
            title=f"Profile test: {clip.id}",
            tracks=tracks,
            active_track_ids=tuple(t.track_id for t in tracks),
        )
        await adapter.load(request)
        outcome, code = await _watch(queue, url, load_wait_s, play_s)
        confirmed = await ask(clip) if ask is not None and outcome is Outcome.PLAYED else None
        log.info("profile clip %s: %s (code %s, confirmed %s)", clip.id, outcome, code, confirmed)
        return ClipResult(clip.id, outcome, code, confirmed)
    finally:
        await _quietly(adapter.stop())
        server.revoke(url)


async def run_probe(
    device: Device,
    adapter: CastAdapter,
    server: MediaServer,
    files: Mapping[str, Path | None],
    *,
    clips: Sequence[ProbeClip] = CLIPS,
    ask: Ask | None = None,
    progress: Progress | None = None,
    load_wait_s: float = LOAD_WAIT_S,
    play_s: float = PLAY_WAIT_S,
) -> tuple[ClipResult, ...]:
    """Cast every clip in ``clips`` (its file from ``files``) and return one result per clip.

    Raises :class:`ProfileProbeError` when the reference clip is missing or does not play,
    ``DeviceLostError`` when the connection fails. The server and the connection are always
    closed; a clip still playing is stopped.
    """
    queue: asyncio.Queue[CastEvent] = asyncio.Queue()
    results: list[ClipResult] = []
    await server.start()
    try:
        adapter.set_listener(queue.put_nowait)
        await adapter.connect(device.info)
        try:
            for index, clip in enumerate(clips, start=1):
                if progress is not None:
                    progress(index, len(clips), clip)
                path = files.get(clip.id)
                if path is None:
                    result = ClipResult(clip.id, Outcome.SKIPPED)
                else:
                    result = await _probe_clip(
                        clip,
                        path,
                        adapter=adapter,
                        server=server,
                        queue=queue,
                        ask=ask,
                        load_wait_s=load_wait_s,
                        play_s=play_s,
                    )
                if clip.id == REFERENCE_CLIP.id and result.outcome is not Outcome.PLAYED:
                    raise ProfileProbeError("the reference clip did not play")
                results.append(result)
        finally:
            await _quietly(adapter.disconnect())
            adapter.set_listener(None)
    finally:
        await server.stop()
    return tuple(results)


def _build_fields(data: object) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in ("cast_build_revision", "build_version", "system_build_number"):
        value = clean_firmware(data.get(key))
        if value is not None:
            return value
    return None


async def fetch_firmware(host: str) -> str | None:
    """The device's cast build (e.g. ``1.36.157768``) from ``/setup/eureka_info``, or None.

    **verify**: answered by a Gen1 (spike M0); newer firmware may refuse it, which gives None.
    Neither the address nor the reply is logged.
    """
    url = f"http://{url_host(host)}:{EUREKA_PORT}/setup/eureka_info?params=version,build_info"
    timeout = aiohttp.ClientTimeout(total=FIRMWARE_TIMEOUT_S)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.get(url, allow_redirects=False) as response,
        ):
            if response.status != 200:
                return None
            body = await response.content.read(FIRMWARE_MAX_BYTES + 1)
        if len(body) > FIRMWARE_MAX_BYTES:
            return None
        data = json.loads(body.decode("utf-8", "replace"))
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError, RecursionError):
        log.info("the device did not report its firmware")
        return None
    found = _build_fields(data)
    if found is None and isinstance(data, dict):
        found = _build_fields(data.get("build_info"))
    return found


def base_profile_id(device: Device) -> str:
    """The built-in profile the app picks for this model (never an override or an export)."""
    return select_profile(device.info.model, device.info.cast_type, exported=False).profile.id


async def profile_device(
    device: Device,
    *,
    adapter: CastAdapter,
    server: MediaServer,
    ffmpeg: str,
    directory: Path | None = None,
    clips: Sequence[ProbeClip] = CLIPS,
    ask: Ask | None = None,
    progress: Progress | None = None,
    firmware: FirmwareReader = fetch_firmware,
    load_wait_s: float = LOAD_WAIT_S,
    play_s: float = PLAY_WAIT_S,
    today: Callable[[], datetime.date] = lambda: datetime.datetime.now(datetime.UTC).date(),
) -> ProfileExport:
    """Make the clips, probe the device, read its firmware and build the export."""
    files = await generate_clips(ffmpeg, directory or clips_dir(), clips)
    results = await run_probe(
        device,
        adapter,
        server,
        files,
        clips=clips,
        ask=ask,
        progress=progress,
        load_wait_s=load_wait_s,
        play_s=play_s,
    )
    fw: str | None = None
    with contextlib.suppress(ChromecastPlaylistError):
        fw = await firmware(device.info.host)
    info = device.info
    return build_export(
        model=info.model,
        manufacturer=info.manufacturer,
        cast_type=info.cast_type,
        firmware=fw,
        base_profile=base_profile_id(device),
        app_version=__version__,
        created=today(),
        results=results,
    )
