"""ffmpeg jobs: remux, audio and video transcode commands, their runners and ``TranscodeJob``.

``build_remux_command``, ``build_audio_transcode_command`` (M2.3: video copied, audio to AAC
stereo or AC-3 5.1) and ``build_video_transcode_command`` (M2.4: H.264 8-bit SDR through an
:class:`~chromecastplaylist.core.encoders.VideoEncoder`) are pure functions (golden-tested);
``remux``/``audio_transcode``/``video_transcode`` run them. ``SpeedMonitor`` logs a video job's
speed and warns when it is slower than realtime.
``TranscodeJob`` (M2.2) runs any ffmpeg command line with ``-progress`` parsing, stderr capture
and failure classification, and is how growing outputs are produced (M2.5). Both runners use a
``TranscodeJob`` and return the path of the finished file; the caller owns it and deletes it.
Every ffmpeg process of the application starts in ``TranscodeJob.start``.

Process safety: ffmpeg always runs in its own session/process group. The whole group is killed on
``stop()``, on cancellation of ``wait()``, on interpreter exit (``atexit``) and, on Linux, when the
parent thread dies (``PR_SET_PDEATHSIG``, which also covers SIGKILL of the whole app). Outputs go
to this process's :class:`~chromecastplaylist.core.tempspace.TempSpace` (a private directory under
the configured temp folder, see ``core/tempconfig.py``), never next to the media.
``cleanup_stale`` only removes flat leftovers of versions before M2.2; ``TempSpace.sweep`` is the
start-up sweep.
"""

import asyncio
import atexit
import collections
import contextlib
import ctypes
import itertools
import logging
import math
import os
import re
import signal
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from chromecastplaylist.core import paths, winjob
from chromecastplaylist.core.devices import H264_L4_1
from chromecastplaylist.core.encoders import (
    BURN_OUTPUT,
    LIBX264,
    SDR_TAGS,
    TEXT_BURN_SHIFT,
    VideoEncoder,
    VideoQuality,
    level_text,
    overlay_graph,
    subtitles_filter,
    video_filters,
)
from chromecastplaylist.core.errors import (
    BadInputError,
    DiskFullError,
    FfmpegNotFoundError,
    InvalidDataError,
    MissingEncoderError,
    MissingFilterError,
    TranscodeError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.logging import log_ffmpeg_command, redact
from chromecastplaylist.core.models import COPY, MediaInfo, PlayMode, PlayPlan, SubtitleStream
from chromecastplaylist.core.tempspace import OUTPUT_PREFIX, process_temp_space, unlink_quietly
from chromecastplaylist.core.webstream import (
    LOCAL_PROTOCOL_WHITELIST,
    RELAY_PROTOCOL_WHITELIST,
    is_relay_url,
)

log = logging.getLogger(__name__)

FRAGMENTED_MP4 = "frag_keyframe+empty_moov+default_base_moof"
"""Growing-safe MP4 (the file is playable while it is written); see the ffmpeg recipes. Used for a
file served while ffmpeg still writes it; a complete file uses :data:`FASTSTART_MP4`. A Gen1 plays
a complete fragmented file too: the 2026-11-16 "never played" run was TS-AAC without
``delay_moov`` (M2.1 decision 7), not the fragmented layout."""

RELAY_FRAGMENT_US = "2000000"
"""``-frag_duration`` (microseconds) for a fragmented MP4 read from the loopback relay (BF7.1.2).
A copied video keeps the source's keyframe interval, so ``frag_keyframe`` alone makes one fragment
per source GOP (often 4-10 s on HLS sites), and a relayed output grows only at network speed. A Gen1
never advanced on a growing output with 8 s fragments and played with 2 s ones (M2.4 run 10), so a
relayed output also cuts a fragment once it holds 2 s, keyframe or not."""

FASTSTART_MP4 = "+faststart"
"""MP4 for a complete file: ffmpeg moves the moov to the front when it finishes, so the file is
only complete once ffmpeg has exited (``remux`` returns after that)."""

DELAYED_MOOV_AUDIO = frozenset({"aac", "ac3", "eac3"})
"""Audio codecs that need ``delay_moov`` in a fragmented MP4 (the moov waits for the first
fragment, i.e. the first keyframe). AC-3/E-AC-3: ffmpeg refuses an empty moov. AAC: from MPEG-TS
(ADTS) ``aac_adtstoasc`` only knows the AudioSpecificConfig after the first packet, so with an
empty moov the ``esds`` is empty and a Gen1 never advances (M2.1, device-measured)."""

PIPE_OUTPUT = "pipe:1"
"""The output of a live-pipe job (``output=None``): ffmpeg writes to its stdout (M2.5.3)."""

STDERR_LOG_LINES = 5


@dataclass(frozen=True, slots=True)
class _Muxer:
    format: str
    suffix: str
    extra: tuple[str, ...] = ()


# Plan container name (``PlayPlan.container``, the decision engine's names) -> ffmpeg muxer.
_MUXERS: dict[str, _Muxer] = {
    "mp4": _Muxer("mp4", ".mp4"),
    "mpegts": _Muxer("mpegts", ".ts"),
    "matroska": _Muxer("matroska", ".mkv"),
    "webm": _Muxer("webm", ".webm"),
    "mp3": _Muxer("mp3", ".mp3"),
    "ogg": _Muxer("ogg", ".ogg"),
}


def _muxer(plan: PlayPlan, mode: PlayMode = PlayMode.REMUX) -> _Muxer:
    if plan.mode is not mode:
        raise UnsupportedPlanError(f"only a {mode} plan can be run by this job")
    if plan.video_index is None and plan.audio_index is None:
        raise UnsupportedPlanError("the plan selects no stream")
    muxer = _MUXERS.get(plan.container.lower())
    if muxer is None:
        raise UnsupportedPlanError("the plan names a container the remux job cannot write")
    return muxer


def _audio_codec(plan: PlayPlan, audio_source_codec: str | None) -> str:
    codec = (audio_source_codec or "").strip().lower()
    if plan.audio_index is not None and not codec:
        raise UnsupportedPlanError("the plan has an audio stream but its codec is not known")
    return codec


def output_suffix(plan: PlayPlan) -> str:
    """File suffix for the plan's container (``.mp4`` for ``mp4``); a DIRECT plan is refused."""
    return _muxer(plan, PlayMode.REMUX if plan.mode is PlayMode.DIRECT else plan.mode).suffix


def _source_input(source: Path | str) -> tuple[str, str]:
    """``(protocol_whitelist, input_arg)`` for a local path (``file``) or a loopback relay URL."""
    if isinstance(source, Path):
        return LOCAL_PROTOCOL_WHITELIST, paths.tool_arg(source)
    if not is_relay_url(source):
        raise InvalidDataError("source is not a loopback relay URL")
    return RELAY_PROTOCOL_WHITELIST, source


def _input_args(
    ffmpeg: str, source: Path | str, plan: PlayPlan, video_map: str | None = None
) -> list[str]:
    """Executable, quiet flags, protocol-whitelisted input and one ``-map`` per planned stream.

    Local files keep ``-protocol_whitelist file``; validated loopback relay URLs get
    ``file,http,tcp`` (FT2.5). ``video_map`` replaces the video stream's map (a filtergraph label).
    """
    whitelist, target = _source_input(source)
    argv = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-protocol_whitelist",
        whitelist,
        "-i",
        target,
    ]
    if plan.video_index is not None:
        argv += ["-map", video_map or f"0:{plan.video_index}"]
    if plan.audio_index is not None:
        argv += ["-map", f"0:{plan.audio_index}"]
    return argv


def _output_args(
    muxer: _Muxer,
    output: Path | None,
    *,
    fragmented: bool,
    delay_moov: bool,
    source: Path | str,
) -> list[str]:
    """Output options; ``output=None`` writes to stdout, always fragmented (a pipe cannot seek).
    A fragmented MP4 from a relay URL (``source`` not a Path) gets :data:`RELAY_FRAGMENT_US`."""
    extra = muxer.extra
    fragmented = fragmented or output is None
    if muxer.format == "mp4":
        flags = FRAGMENTED_MP4 if fragmented else FASTSTART_MP4
        if fragmented and delay_moov:
            flags += "+delay_moov"
        extra = ("-movflags", flags)
        if fragmented and not isinstance(source, Path):
            extra += ("-frag_duration", RELAY_FRAGMENT_US)
    target = PIPE_OUTPUT if output is None else paths.tool_arg(output)
    return ["-sn", *extra, "-f", muxer.format, target]


def build_remux_command(
    ffmpeg: str,
    source: Path | str,
    output: Path | None,
    plan: PlayPlan,
    *,
    audio_source_codec: str | None = None,
    fragmented: bool = False,
) -> list[str]:
    """The ffmpeg argument list for a remux plan. Pure; raises :class:`UnsupportedPlanError`.

    ``fragmented`` (MP4 only; default off) writes the growing-safe fragmented layout, for a file
    that is served while ffmpeg still writes it. Without it an MP4 is a plain ``+faststart`` file,
    meant to be served complete (simpler; a complete fragmented file also plays, M2.1). Other
    containers ignore it.

    ``audio_source_codec`` is the ffprobe codec name of the planned audio stream (the plan does not
    carry it; see :func:`planned_audio_codec`). It adds what MP4 needs: ``aac_adtstoasc`` for AAC
    (ADTS AAC from MPEG-TS; a no-op on AAC that is already raw) and, only when ``fragmented``,
    ``delay_moov`` for AAC, AC-3 and E-AC-3. ``output=None`` writes a live pipe (stdout,
    always fragmented). Required when the plan has an audio stream (a missing codec
    would build a command that fails for AC-3 and TS-AAC), so ``None``/empty then raises; a plan
    without audio needs none.

    Maps exactly the planned video and audio stream (``plan`` indexes are ffprobe stream indexes),
    copies them and drops subtitles (they travel as separate WebVTT tracks). Paths are made
    absolute, so ffmpeg cannot read one as a protocol or an option; the input is also limited to
    the ``file`` protocol.
    """
    muxer = _muxer(plan)
    codec = _audio_codec(plan, audio_source_codec)
    argv = [*_input_args(ffmpeg, source, plan), "-c", "copy"]
    if muxer.format == "mp4" and plan.audio_index is not None and codec == "aac":
        argv += ["-bsf:a", "aac_adtstoasc"]
    delay = plan.audio_index is not None and codec in DELAYED_MOOV_AUDIO
    return argv + _output_args(
        muxer, output, fragmented=fragmented, delay_moov=delay, source=source
    )


AUDIO_SAMPLE_RATE = "48000"
"""Every re-encoded audio stream is 48 kHz: AAC would keep a 96 kHz FLAC rate, which no device
was measured with; AC-3 allows 32/44.1/48 kHz only."""

# Target codec (``PlayPlan.audio_codec``) -> (ffmpeg encoder, channels when the plan says none,
# most channels the encoder writes, bitrate for ``channels``).
_AUDIO_ENCODERS: dict[str, tuple[str, int, int, Callable[[int], str]]] = {
    "aac": ("aac", 2, 8, lambda channels: f"{96 * channels}k"),
    "ac3": ("ac3", 6, 6, lambda _channels: "448k"),
}


def build_audio_transcode_command(
    ffmpeg: str,
    source: Path | str,
    output: Path | None,
    plan: PlayPlan,
    *,
    fragmented: bool = False,
) -> list[str]:
    """The ffmpeg argument list for an ``AUDIO_TRANSCODE`` plan. Pure; raises UnsupportedPlanError.

    Copies the planned video stream (``-c:v copy``) and re-encodes the planned audio stream to
    ``plan.audio_codec`` (``aac``: stereo by default, 96 kbit/s per channel; ``ac3``: 5.1 by
    default, 448 kbit/s) with ``plan.audio_channels`` channels (ffmpeg downmixes) at 48 kHz.
    Exactly one ``-map`` per planned stream; subtitles are dropped. ``fragmented``: see
    :func:`build_remux_command` (an AC-3 output then also gets ``delay_moov``). The encoder writes
    raw AAC, so no ``aac_adtstoasc`` is needed.
    """
    muxer = _muxer(plan, PlayMode.AUDIO_TRANSCODE)
    argv = [*_input_args(ffmpeg, source, plan), "-c:v", "copy", *_audio_encode_args(plan)]
    delay = plan.audio_codec.lower() in DELAYED_MOOV_AUDIO
    return argv + _output_args(
        muxer, output, fragmented=fragmented, delay_moov=delay, source=source
    )


def _audio_encode_args(plan: PlayPlan) -> list[str]:
    encoder = _AUDIO_ENCODERS.get(plan.audio_codec.lower())
    if encoder is None:
        raise UnsupportedPlanError("the plan names an audio codec this job cannot encode")
    name, default_channels, max_channels, bitrate = encoder
    channels = plan.audio_channels or default_channels
    if channels > max_channels:
        raise UnsupportedPlanError("the plan asks for more audio channels than the codec has")
    return ["-c:a", name, "-ac", str(channels), "-ar", AUDIO_SAMPLE_RATE, "-b:a", bitrate(channels)]


VIDEO_CONTAINERS = frozenset({"mp4", "matroska"})
"""Muxers a video transcode writes (H.264 does not fit WebM, Ogg or MP3)."""

KEYFRAME_SECONDS = 2
"""A keyframe every 2 s of output: fragments of a growing MP4 end at keyframes (start-up time),
and a seek-by-restart lands on one."""


def build_video_transcode_command(
    ffmpeg: str,
    source: Path | str,
    output: Path | None,
    plan: PlayPlan,
    *,
    audio_source_codec: str | None = None,
    fragmented: bool = False,
    encoder: VideoEncoder = LIBX264,
    quality: VideoQuality = VideoQuality.BALANCED,
    level: int = H264_L4_1,
    subtitles: Sequence[SubtitleStream] = (),
) -> list[str]:
    """The ffmpeg argument list for a ``VIDEO_TRANSCODE`` plan. Pure; raises UnsupportedPlanError.

    Re-encodes the planned video stream to H.264 with ``encoder`` at ``quality``, declaring
    ``level`` (ffprobe units, 41 = 4.1; :func:`~chromecastplaylist.core.encoders.target_level`
    reads it from the device profile), through the filter chain of
    :func:`~chromecastplaylist.core.encoders.video_filters` (deinterlace, fps cap, fit-in-box
    scale, HDR to SDR tone-map, 8-bit 4:2:0), with a keyframe every :data:`KEYFRAME_SECONDS`.
    A tone-mapped output is tagged BT.709. Audio: copied like :func:`build_remux_command`
    (``audio_source_codec`` then required) or re-encoded like
    :func:`build_audio_transcode_command`.

    Burn-in (M3.5): ``subtitles`` are the file's subtitle streams (``MediaInfo.subtitles``); the
    plan's ``burn_subtitle_index`` must be one of them. A text stream is drawn by libass from
    ``source`` (``-vf ... subtitles=``, path escaped by
    :func:`~chromecastplaylist.core.encoders.filter_value`), a bitmap one is overlaid from the
    input (``-filter_complex``, the video mapped from its output label).
    """
    muxer = _muxer(plan, PlayMode.VIDEO_TRANSCODE)
    if muxer.format not in VIDEO_CONTAINERS:
        raise UnsupportedPlanError("the plan names a container that cannot carry H.264")
    if plan.video_codec.lower() != "h264":
        raise UnsupportedPlanError("the plan names a video codec this job cannot encode")
    burn = _burn_stream(plan, subtitles)
    if burn is None:
        argv = [*_input_args(ffmpeg, source, plan), "-vf", video_filters(plan, encoder)]
    elif burn.is_text:
        if not isinstance(source, Path):
            raise UnsupportedPlanError("text subtitle burn-in requires a local file")
        position = sorted(s.index for s in subtitles).index(burn.index)
        text = subtitles_filter(paths.tool_arg(source), position)
        argv = [*_input_args(ffmpeg, source, plan), "-vf", video_filters(plan, encoder, text)]
    else:
        argv = [
            *_input_args(ffmpeg, source, plan, BURN_OUTPUT),
            "-filter_complex",
            overlay_graph(plan, encoder, burn.index),
        ]
    argv += [
        *encoder.args(quality, level),
        "-force_key_frames",
        f"expr:gte(t,n_forced*{KEYFRAME_SECONDS})",
    ]
    if plan.tone_map:
        argv += SDR_TAGS
    level_text(level)  # a bad level fails here even for an encoder that ignores it
    if plan.audio_codec == COPY:
        codec = _audio_codec(plan, audio_source_codec)
        if plan.audio_index is not None:
            argv += ["-c:a", "copy"]
            if muxer.format == "mp4" and codec == "aac":
                argv += ["-bsf:a", "aac_adtstoasc"]
    else:
        codec = plan.audio_codec.lower()
        argv += _audio_encode_args(plan)
    delay = plan.audio_index is not None and codec in DELAYED_MOOV_AUDIO
    return argv + _output_args(
        muxer, output, fragmented=fragmented, delay_moov=delay, source=source
    )


def _burn_stream(plan: PlayPlan, subtitles: Sequence[SubtitleStream]) -> SubtitleStream | None:
    if plan.burn_subtitle_index is None:
        return None
    for stream in subtitles:
        if stream.index == plan.burn_subtitle_index:
            return stream
    raise UnsupportedPlanError("the plan burns in a subtitle stream the file does not list")


def planned_audio_codec(info: MediaInfo, plan: PlayPlan) -> str | None:
    """Codec of the audio stream ``plan.audio_index`` in ``info``; None if the plan has no audio.

    The value to pass as ``audio_source_codec``. A plan index that names no audio stream of
    ``info`` (a stale plan) gives None, which the remux then rejects.
    """
    if plan.audio_index is None:
        return None
    return next((a.codec for a in info.audio if a.index == plan.audio_index), None)


def _signal_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL ffmpeg's whole process group (its job object on Windows). Safe to call twice."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        elif not winjob.kill(proc.pid):
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


def _make_output(directory: Path | None, suffix: str) -> Path:
    """A fresh output path; ``None`` means this process's temp space (acquired on first use)."""
    base = process_temp_space().path if directory is None else paths.ensure_dir(directory)
    return base / f"{OUTPUT_PREFIX}{uuid.uuid4().hex}{suffix}"


def cleanup_stale(directory: Path | None = None) -> int:
    """Delete leftovers of earlier runs (files starting with ``OUTPUT_PREFIX``); return the count.

    Only for flat files left by versions before M2.2 (jobs now write into per-instance
    directories; use ``TempSpace.sweep`` for those). Blocking (run it on an executor). Only
    regular files and symlinks directly in the directory are removed (a symlink is unlinked, never
    followed); sub-directories and foreign files stay. A missing directory is fine; an entry that
    cannot be removed is logged and skipped.
    """
    directory = directory if directory is not None else paths.temp_dir()
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return 0
    except OSError:
        log.warning("cannot list the temporary directory")
        return 0
    removed = 0
    for entry in entries:
        if not entry.name.startswith(OUTPUT_PREFIX) or entry.is_dir(follow_symlinks=False):
            continue
        try:
            Path(entry.path).unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("could not delete stale file %s", entry.name)
    if removed:
        log.info("removed %d stale temporary file(s)", removed)
    return removed


# ---- supervised jobs (M2.2) ------------------------------------------------------------------

PROGRESS_ARGS = ("-progress", "pipe:1", "-nostats")
STDERR_KEEP_LINES = 50
LIVE_CHUNK_BYTES = 256 * 1024
_PROGRESS_LINE = re.compile(r"[a-z0-9_]+=")  # a -progress key=value line (live jobs, on stderr)
_MAX_LINE_BYTES = 64 * 1024
_MAX_PROGRESS_KEYS = 64
_PR_SET_PDEATHSIG = 1
_EXIT_POLL_SECONDS = 0.1

_live_groups: set[int] = set()
"""Process-group ids of running jobs, for the ``atexit`` hook."""


@atexit.register
def _kill_live_groups() -> None:
    for pgid in list(_live_groups):
        with contextlib.suppress(ProcessLookupError, PermissionError, AttributeError):
            os.killpg(pgid, signal.SIGKILL)


def with_progress(argv: list[str], *, to: str = "pipe:1") -> list[str]:
    """``argv`` with ``-v error -progress pipe:1 -nostats`` after the executable (a new list).

    ``to`` is where the progress goes: ``pipe:2`` (stderr) when stdout carries the output.

    Any ``-v``/``-loglevel`` pair is replaced by ``-v error``: at ``-v info`` ffmpeg echoes file
    titles and metadata, and :func:`classify_failure` would match error markers inside them.
    """
    rest, it = [], iter(argv[1:])
    for arg in it:
        if arg in ("-v", "-loglevel"):
            next(it, None)
        else:
            rest.append(arg)
    return [argv[0], "-v", "error", "-progress", to, *PROGRESS_ARGS[2:], *rest]


def with_start(argv: list[str], seconds: float) -> list[str]:
    """``argv`` (a builder's command) starting at ``seconds`` of the input (a new list; M2.6).

    Inserts ``-ss <seconds>`` as an input option before the first ``-i``: ffmpeg seeks the input,
    so the output starts at about ``seconds`` with its own clock at 0. A transcode decodes up to
    the exact point; ``-c copy`` starts at the keyframe before it (up to one GOP earlier), at
    negative timestamps. A fragmented MP4 keeps that pre-roll visible (negative times) only with
    ``delay_moov``: with a bare ``empty_moov`` the moov is written before the first packet and
    ffmpeg shifts everything to start at 0, so the pre-roll could not be read back (M2.6 D1:
    AVI/MP3 or video-only copy). So ``+delay_moov`` is added to such ``-movflags``;
    :class:`~chromecastplaylist.core.seek.RestartingStream` reads the earliest packet time back
    for the offset (a Gen1 starts its clock there).
    A text burn-in chain (``-vf`` wrapped in
    :data:`~chromecastplaylist.core.encoders.TEXT_BURN_SHIFT`) gets the same offset in its
    ``setpts`` pair, so libass sees the media's timestamps.
    ``0`` returns the command unchanged. Raises :class:`InvalidDataError` for a negative or
    non-finite value and :class:`UnsupportedPlanError` for a command without ``-i``.
    """
    if not (math.isfinite(seconds) and seconds >= 0):
        raise InvalidDataError("the start offset must be finite and not negative")
    if "-i" not in argv:
        raise UnsupportedPlanError("the command has no input")
    if seconds == 0:
        return list(argv)
    argv = list(argv)
    if "-movflags" in argv:
        flags = argv.index("-movflags") + 1
        names = argv[flags].lstrip("+").split("+")
        if "empty_moov" in names and "delay_moov" not in names:
            argv[flags] += "+delay_moov"
    start = f"{seconds:.3f}"
    if "-vf" in argv:
        vf = argv.index("-vf") + 1
        head, tail = TEXT_BURN_SHIFT[0] + ",", "," + TEXT_BURN_SHIFT[1]
        if argv[vf].startswith(head) and argv[vf].endswith(tail):
            middle = argv[vf][len(head) : -len(tail)]
            argv[vf] = f"setpts=PTS+{start}/TB,{middle},setpts=PTS-{start}/TB"
    at = argv.index("-i")
    return [*argv[:at], "-ss", start, *argv[at:]]


@dataclass(frozen=True, slots=True)
class Progress:
    """One ``-progress`` block. ``None`` means ffmpeg printed ``N/A`` or nothing."""

    out_time_us: int | None = None
    frame: int | None = None
    total_size: int | None = None
    speed: float | None = None
    done: bool = False


def _int(value: str | None) -> int | None:
    try:
        return max(int(value), 0) if value is not None else None
    except ValueError:
        return None


def _speed(value: str | None) -> float | None:
    try:
        result = float(value.strip().removesuffix("x")) if value is not None else None
    except ValueError:
        return None
    return result if result is not None and math.isfinite(result) and result >= 0 else None


class ProgressParser:
    """Feeds ``key=value`` lines; returns a :class:`Progress` at each ``progress=`` line."""

    def __init__(self) -> None:
        self._block: dict[str, str] = {}

    def feed(self, line: str) -> Progress | None:
        key, sep, value = line.strip().partition("=")
        if not sep:
            return None
        if key != "progress":
            if len(self._block) < _MAX_PROGRESS_KEYS:
                self._block[key] = value
            return None
        block, self._block = self._block, {}
        # out_time_ms is microseconds too (a long-standing ffmpeg naming bug); prefer out_time_us.
        time_us = _int(block.get("out_time_us", block.get("out_time_ms")))
        return Progress(
            out_time_us=time_us,
            frame=_int(block.get("frame")),
            total_size=_int(block.get("total_size")),
            speed=_speed(block.get("speed")),
            done=value.strip() == "end",
        )


# (marker in stderr, lower case) -> error class; first match wins, so order matters.
_FAILURES: tuple[tuple[tuple[str, ...], type[TranscodeError]], ...] = (
    (("no space left on device", "disk quota exceeded"), DiskFullError),
    (("unknown encoder", "automatic encoder selection failed"), MissingEncoderError),
    # before "error opening output": ffmpeg 6.1 reports a missing filter through that line too
    (("no such filter:", "filter not found"), MissingFilterError),
    (("error opening output",), TranscodeError),  # output not writable: not the input's fault
    (
        (
            "invalid data found when processing input",
            "moov atom not found",
            "no such file or directory",
            "permission denied",
            "does not contain any stream",
            "could not find codec parameters",
            "end of file",
        ),
        BadInputError,
    ),
)


_NO_SUCH_FILTER = re.compile(r"no such filter: '([a-z0-9_]+)'")  # on the lower-cased text

# "Error opening input file <path>." echoes the user's file name at every log level; the reason is
# on the "[in#0 @ ...] Error opening input: ..." line, which stays. The trailing space keeps
# "Error opening input files: <reason>".
_ECHO_PREFIXES = (
    "input #",
    "output #",
    "stream #",
    "error opening input file ",
    "[parsed_subtitles_",
)
# "[Parsed_subtitles_0 @ 0x..] Unable to open <path>" (and "Unable to locate subtitle stream in
# <path>") echo the burn-in source (M3.5.3); the filter itself never reports a missing filter.

# "[out#0/mp4 @ 0x..] Error opening output <path>: <reason>" and "Error opening output file <path>."
# echo the output path (a user-chosen temp dir) at every log level. Each becomes the bare marker,
# so the path and the reason never pick a class. The negative lookahead keeps the path-free
# "Error opening output files: <reason>" line, which names a missing filter (ffmpeg 6.1.1).
# shortcut: a relative output path starting "files:" would be kept; job outputs are absolute.
_OUTPUT_ECHO = re.compile(r"^\s*(?:\[out#[^\]]*\]\s*)?error opening output (?!files:)")


# ffmpeg's av_log prints bytes below 0x08 and 0x0E-0x1F as "?" (libavutil/log.c sanitize()).
_AV_LOG_SANITIZE = bytes(ord("?") if b < 0x08 or 0x0E <= b < 0x20 else b for b in range(256))


def _as_logged(path: str) -> str:
    """``path`` as it reads in the stderr lines: sanitised by av_log, decoded like the reader."""
    text = os.fsencode(path).translate(_AV_LOG_SANITIZE).decode("utf-8", "replace")
    return re.sub(r"\r+\n", "\n", text)  # the line reader strips "\r" before each newline


def classify_failure(stderr_lines: list[str], file_paths: Iterable[str] = ()) -> TranscodeError:
    """The typed error for a failed ffmpeg run, from its stderr. Never carries ffmpeg's text.

    ``file_paths`` are the job's input and output paths. Each one with a newline is cut out of the
    stderr text before the text is split into lines, so the part after the newline cannot escape
    the echo rules below as a line of its own (T-M115-1). Paths without a newline stay: the line
    rules already cover them, and cutting a short relative name could break a marker.
    """
    text = "\n".join(stderr_lines)
    cut = {_as_logged(p) for p in file_paths if "\n" in p}
    for path in sorted(cut, key=len, reverse=True):
        text = text.replace(path, "<path>")
    # The bounded tail can start inside a path's echo (T-M116-1): cut the longest path tail that
    # starts after one of its newlines and opens the text.
    tails = (p.split("\n", k)[k] for p in cut for k in range(1, p.count("\n") + 1))
    lost = max((h for h in tails if h and text.startswith(h)), key=len, default="")
    text = "<path>" + text[len(lost) :] if lost else text
    # -v info echoes the (user-chosen) file title on these lines, so they must not pick the class.
    kept = [
        "error opening output" if _OUTPUT_ECHO.match(low) else low
        for low in text.lower().split("\n")
        if not low.lstrip().startswith(_ECHO_PREFIXES)
    ]
    text = "\n".join(kept)
    for markers, error in _FAILURES:
        if any(m in text for m in markers):
            if error is MissingFilterError:  # name it only from a kept line; detail is allow-listed
                found = _NO_SUCH_FILTER.search(text)
                return MissingFilterError("ffmpeg failed", filter_name=found[1] if found else None)
            return error("ffmpeg failed")
    return TranscodeError("ffmpeg failed")


def _pdeathsig_hook(parent_pid: int) -> Callable[[], None] | None:
    """A ``preexec_fn`` asking the kernel to SIGKILL ffmpeg when its parent thread dies (Linux).

    Covers SIGKILL or a crash of the whole app, where no Python cleanup runs. The libc handle is
    loaded before the fork; the hook only makes two system calls. The parent-pid check closes the
    race where the parent died before ``prctl`` took effect.
    """
    if sys.platform != "linux":
        return None
    prctl = ctypes.CDLL(None, use_errno=True).prctl

    def hook() -> None:
        prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
        if os.getppid() != parent_pid:
            os._exit(1)

    return hook


async def _read_lines(stream: asyncio.StreamReader, handle: Callable[[str], None]) -> None:
    """Call ``handle`` per line; a line over 64 KiB is dropped whole, so memory stays bounded."""
    buffer = b""
    skipping = False  # inside a line that already went over the cap
    while chunk := await stream.read(_MAX_LINE_BYTES):
        for i, piece in enumerate(chunk.split(b"\n")):
            if i and not skipping:  # a newline ended the line in ``buffer``
                handle(buffer.decode("utf-8", "replace").rstrip("\r"))
            if i:
                buffer, skipping = b"", False
            if not skipping:
                buffer += piece
                if len(buffer) > _MAX_LINE_BYTES:
                    buffer, skipping = b"", True
    if buffer and not skipping:
        handle(buffer.decode("utf-8", "replace").rstrip("\r"))


class TranscodeJob:
    """One supervised ffmpeg process: ``start()``, then ``wait()``; ``stop()`` ends it any time.

    ``argv`` is the finished command line (``output`` must be its output file); the job adds
    ``-progress pipe:1 -nostats``. ``output=None`` is a live-pipe job (M2.5.3): ``argv`` writes to
    :data:`PIPE_OUTPUT`, the progress goes to stderr and :meth:`chunks` yields the output.
    ``wait()`` returns when ffmpeg exited with status 0, raises the typed error from
    :func:`classify_failure` when it failed (the partial output is deleted), and returns quietly
    after ``stop()``. Cancelling ``wait()`` stops the job. ``stop()`` kills the whole process group,
    reaps it and deletes the output (also a finished one: the caller says "I am done with this file"
    by stopping the job), and is safe to call twice or before ``start()``.
    """

    def __init__(
        self,
        argv: list[str],
        output: Path | None,
        *,
        on_progress: Callable[[Progress], None] | None = None,
    ) -> None:
        self.argv = list(argv)
        self.output = output
        self.progress: Progress | None = None
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=STDERR_KEEP_LINES)
        self._on_progress = on_progress
        self._parser = ProgressParser()
        self._proc: asyncio.subprocess.Process | None = None
        self._readers: list[asyncio.Task[None]] = []
        self._stopped = False
        # live jobs: our own pipe for stdout, so stop() can close it even when nobody reads it
        # (an unread asyncio subprocess pipe would keep proc.wait() from ever returning)
        self._live: tuple[asyncio.StreamReader, asyncio.ReadTransport] | None = None

    @property
    def command(self) -> list[str]:
        """The exact command line :meth:`start` runs: ``argv`` plus the progress options."""
        return with_progress(self.argv, to="pipe:1" if self.output else "pipe:2")

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc else None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def stopped(self) -> bool:
        return self._stopped

    async def start(self) -> None:
        """Start ffmpeg. Raises FfmpegNotFoundError or TranscodeError; nothing is left running.

        Cancelling ``start()`` also leaves nothing running: the spawn is shielded and, once it
        has finished, the job is stopped (asyncio itself would kill only ffmpeg and then wait for
        pipes that a child in ffmpeg's group may hold open).
        """
        if self._proc is not None or self._stopped:
            raise TranscodeError("the job was already started")
        argv = self.command
        log_ffmpeg_command(log, argv)
        spawn = asyncio.ensure_future(self._spawn(argv))
        try:
            await asyncio.shield(spawn)
        except asyncio.CancelledError:
            await asyncio.shield(self._stop_after(spawn))
            raise
        except Exception:
            await asyncio.shield(self.stop())  # ffmpeg may be running (live pipe setup failed)
            raise
        if self._stopped:  # stop() ran while the process was being spawned
            await self.stop()
            raise TranscodeError("the job was stopped")

    async def _spawn(self, argv: list[str]) -> None:
        posix = os.name == "posix"
        live_read, stdout = os.pipe() if self.output is None else (-1, subprocess.PIPE)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.PIPE,
                start_new_session=posix,
                creationflags=winjob.creationflags(),
                preexec_fn=_pdeathsig_hook(os.getpid()) if posix else None,
            )
        except BaseException as error:
            if live_read >= 0:
                os.close(live_read)
            if isinstance(error, FileNotFoundError):
                raise FfmpegNotFoundError(
                    "ffmpeg was not found. Install ffmpeg.", tool="ffmpeg"
                ) from None
            if isinstance(error, (OSError, ValueError)):  # ValueError: a NUL byte in an argument
                raise TranscodeError("ffmpeg could not be started") from None
            raise
        finally:
            if live_read >= 0:
                os.close(stdout)  # the child has its copy
        winjob.adopt(proc.pid)
        self._proc = proc
        _live_groups.add(proc.pid)
        if live_read >= 0:
            reader = asyncio.StreamReader(limit=2 * LIVE_CHUNK_BYTES)
            pipe = os.fdopen(live_read, "rb", buffering=0)
            try:
                transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), pipe
                )
            except BaseException:
                pipe.close()
                raise
            self._live = (reader, transport)
        streams: list[tuple[asyncio.StreamReader | None, Callable[[str], None]]] = [
            (proc.stdout, self._on_stdout_line),
            (proc.stderr, self.stderr_tail.append),
        ]
        if self.output is None:  # stdout is the media: chunks() reads it
            streams = [(proc.stderr, self._on_live_stderr_line)]
        self._readers = [
            asyncio.create_task(_read_lines(stream, handle))
            for stream, handle in streams
            if stream is not None
        ]

    async def _stop_after(self, spawn: "asyncio.Future[None]") -> None:
        with contextlib.suppress(Exception):  # a failed spawn left nothing to kill
            await spawn
        await self.stop()

    def _on_live_stderr_line(self, line: str) -> None:
        if _PROGRESS_LINE.match(line):
            self._on_stdout_line(line)
        else:
            self.stderr_tail.append(line)

    async def chunks(self) -> AsyncIterator[bytes]:
        """The output of a started live-pipe job, until ffmpeg closes its stdout. One reader."""
        if self._live is None:
            raise TranscodeError("the job has no live output")
        while chunk := await self._live[0].read(LIVE_CHUNK_BYTES):
            yield chunk

    def _on_stdout_line(self, line: str) -> None:
        progress = self._parser.feed(line)
        if progress is None:
            return
        self.progress = progress
        if self._on_progress is not None:
            try:
                self._on_progress(progress)
            except Exception:  # a front end bug must not stall ffmpeg's pipes
                log.exception("progress callback failed")

    async def wait(self) -> None:
        proc = self._proc
        if proc is None:
            raise TranscodeError("the job was not started")
        exited = asyncio.ensure_future(proc.wait())
        try:
            # asyncio's wait() also waits for the pipes to close, which a grandchild holding them
            # prevents; ``returncode`` is set when ffmpeg exits, so poll it and kill the group.
            while not exited.done() and proc.returncode is None:
                await asyncio.wait({exited}, timeout=_EXIT_POLL_SECONDS)
            _signal_group(proc)
            returncode = await exited
            await asyncio.gather(*self._readers, return_exceptions=True)
        except asyncio.CancelledError:
            await asyncio.shield(self.stop())
            raise
        finally:
            exited.cancel()
            _live_groups.discard(proc.pid)
        if self._stopped:
            return
        output = self.output
        if returncode == 0 and (
            output is None or await asyncio.get_running_loop().run_in_executor(None, output.is_file)
        ):
            return
        log.warning("ffmpeg job failed (exit code %s)", returncode)
        log.debug(
            "ffmpeg error output: %s",
            redact(" | ".join(list(self.stderr_tail)[-STDERR_LOG_LINES:])),
        )
        inputs = [b for a, b in itertools.pairwise(self.argv) if a == "-i"]
        outputs = [] if output is None else [str(output)]
        error = classify_failure(list(self.stderr_tail), [*inputs, *outputs])
        await self.stop()
        raise error

    async def stop(self) -> None:
        """Kill the process group, reap ffmpeg, delete the output. Idempotent."""
        self._stopped = True
        proc = self._proc
        try:
            if proc is not None:
                _signal_group(proc)
                _live_groups.discard(proc.pid)  # killed; a cancel below must not leave the pid
                if self._live is not None:
                    self._live[1].close()  # a reader of chunks() sees the end of the output
                if proc.returncode is None:
                    await asyncio.shield(proc.wait())
                for task in self._readers:
                    task.cancel()
        finally:  # also when stop() is cancelled while waiting for the reap
            if self.output is not None:
                await asyncio.shield(
                    asyncio.get_running_loop().run_in_executor(None, unlink_quietly, self.output)
                )


async def remux(
    source: Path | str,
    plan: PlayPlan,
    *,
    ffmpeg: str = "ffmpeg",
    out_dir: Path | None = None,
    audio_source_codec: str | None = None,
    fragmented: bool = False,
) -> Path:
    """Remux ``source`` as ``plan`` says into a new file in ``out_dir`` (default: the temp space).

    ``audio_source_codec``: see :func:`build_remux_command` (required when the plan has audio;
    :func:`planned_audio_codec` reads it from the probe); ``fragmented``: see
    :func:`build_remux_command`. Returns the output path once ffmpeg has exited with status 0 and
    written the file (a ``+faststart`` MP4 is rewritten at the end, so it is complete only then).
    Raises :class:`UnsupportedPlanError` (also for a missing codec), :class:`FfmpegNotFoundError`
    or a :class:`TranscodeError` from :func:`classify_failure` (the partial file is deleted).

    Runs as a :class:`TranscodeJob`, so it has the same process safety (own process group,
    parent-death signal, ``atexit`` kill, bounded stderr). On cancellation (and any other exit)
    the group is killed, the partial file is deleted and the cancel propagates.
    """
    _muxer(plan)  # fail on a bad (or non-REMUX) plan before touching the disk
    _audio_codec(plan, audio_source_codec)
    return await _run_to_file(
        plan,
        out_dir,
        lambda output: build_remux_command(
            ffmpeg,
            source,
            output,
            plan,
            audio_source_codec=audio_source_codec,
            fragmented=fragmented,
        ),
    )


async def audio_transcode(
    source: Path | str,
    plan: PlayPlan,
    *,
    ffmpeg: str = "ffmpeg",
    out_dir: Path | None = None,
    fragmented: bool = False,
) -> Path:
    """Run an ``AUDIO_TRANSCODE`` plan (:func:`build_audio_transcode_command`) into a new file.

    Same contract as :func:`remux`: returns the finished file in ``out_dir`` (default: the temp
    space), raises the same typed errors, and leaves nothing behind on failure or cancellation.
    """
    _muxer(plan, PlayMode.AUDIO_TRANSCODE)  # fail on a bad plan before touching the disk
    _audio_encode_args(plan)
    return await _run_to_file(
        plan,
        out_dir,
        lambda output: build_audio_transcode_command(
            ffmpeg, source, output, plan, fragmented=fragmented
        ),
    )


async def video_transcode(
    source: Path | str,
    plan: PlayPlan,
    *,
    ffmpeg: str = "ffmpeg",
    out_dir: Path | None = None,
    audio_source_codec: str | None = None,
    fragmented: bool = False,
    encoder: VideoEncoder = LIBX264,
    quality: VideoQuality = VideoQuality.BALANCED,
    level: int = H264_L4_1,
    subtitles: Sequence[SubtitleStream] = (),
) -> Path:
    """Run a ``VIDEO_TRANSCODE`` plan (:func:`build_video_transcode_command`) into a new file.

    Same contract as :func:`remux`. The job's speed is logged by a :class:`SpeedMonitor`.
    """

    def build(output: Path) -> list[str]:
        return build_video_transcode_command(
            ffmpeg,
            source,
            output,
            plan,
            audio_source_codec=audio_source_codec,
            fragmented=fragmented,
            encoder=encoder,
            quality=quality,
            level=level,
            subtitles=subtitles,
        )

    build(Path("unused"))  # fail on a bad plan before touching the disk
    return await _run_to_file(plan, out_dir, build, on_progress=SpeedMonitor())


REALTIME_WARMUP_US = 2_000_000
"""Output time before the speed is judged: ffmpeg's speed is an average since the start, and the
first second includes opening the input."""


class SpeedMonitor:
    """``on_progress`` callback: logs ffmpeg's speed and warns when it is below realtime (1.0x).

    The speed is judged once, at :data:`REALTIME_WARMUP_US` of output (or at the end of a shorter
    job): INFO when the job keeps up, one WARNING when it does not (a growing output then stalls
    on the device). Every block is logged at DEBUG, the final speed at INFO.
    """

    def __init__(self) -> None:
        self.judged = False
        self.slow = False

    def __call__(self, progress: Progress) -> None:
        speed = progress.speed
        if speed is None:
            return
        log.debug("ffmpeg speed %.2fx", speed)
        warm = (progress.out_time_us or 0) >= REALTIME_WARMUP_US
        if not self.judged and (warm or progress.done):
            self.judged = True
            self.slow = speed < 1.0
            if self.slow:
                log.warning("transcode is slower than realtime (%.2fx): playback may stall", speed)
            else:
                log.info("transcode speed %.2fx", speed)
        if progress.done:
            log.info("transcode finished at %.2fx", speed)


async def _run_to_file(
    plan: PlayPlan,
    out_dir: Path | None,
    build: Callable[[Path], list[str]],
    *,
    on_progress: Callable[[Progress], None] | None = None,
) -> Path:
    """Make an output path, run ``build(output)`` as a :class:`TranscodeJob`, return the file."""
    try:
        output = await asyncio.get_running_loop().run_in_executor(
            None, _make_output, out_dir, output_suffix(plan)
        )
    except (OSError, ValueError):
        raise TranscodeError("the temporary directory cannot be created") from None
    argv = build(output)
    log.info("%s plan: %s, reasons %s", plan.mode, plan.container, ",".join(plan.reasons) or "-")
    job = TranscodeJob(argv, output, on_progress=on_progress)
    try:
        await job.start()
        await job.wait()
    except BaseException:
        await asyncio.shield(job.stop())  # kill, reap, delete the partial file
        raise
    return output


# ---- growing outputs (M2.5) ------------------------------------------------------------------

_FILE_POLL_SECONDS = 0.05


@dataclass(frozen=True, slots=True)
class GrowingOutput:
    """A started job whose output is served while ffmpeg writes it.

    ``job.output`` is the growing file, or ``None`` for the live-pipe fallback (``job.chunks()``,
    no seeking, one reader). ``done`` finishes when ffmpeg exited with status 0 and raises the
    job's typed error when it failed or was stopped, so a server never ends a body cleanly for a
    job that did not finish. Stop the job (``job.stop()``) when the output is no longer needed.
    """

    job: TranscodeJob
    done: "asyncio.Task[None]"

    @property
    def live(self) -> bool:
        return self.job.output is None


async def _finish(job: TranscodeJob) -> None:
    await job.wait()
    if job.stopped:
        raise TranscodeError("the job was stopped")


async def _start(
    argv: list[str], output: Path | None, on_progress: Callable[[Progress], None] | None
) -> GrowingOutput:
    job = TranscodeJob(argv, output, on_progress=on_progress)
    await job.start()
    done = asyncio.create_task(_finish(job))
    # a stopped job's error is expected and often never awaited: mark it retrieved (T-M25-1)
    done.add_done_callback(_retrieve)
    return GrowingOutput(job, done)


def _retrieve(task: "asyncio.Task[None]") -> None:
    if not task.cancelled():
        task.exception()


async def start_growing(
    plan: PlayPlan,
    build: Callable[[Path | None], list[str]],
    *,
    out_dir: Path | None = None,
    on_progress: Callable[[Progress], None] | None = None,
) -> GrowingOutput:
    """Start ``build(output)`` for an output that is served while it grows (M2.5).

    File mode first: a new file in ``out_dir`` (default: the temp space); returns once ffmpeg has
    created it. ``build`` must make a fragmented command for it (``fragmented=True``). The
    live-pipe fallback (``build(None)``: ffmpeg's stdout, no seeking) is chosen automatically when
    the file mode fails: the output cannot be created, or ffmpeg exits with an output-side error
    (``TranscodeError``/``DiskFullError``) before the file exists. Any other failure (a bad input,
    a missing encoder) is raised. Raises :class:`UnsupportedPlanError` before touching the disk.
    Nothing is left running when this raises or is cancelled.
    """
    build(None)  # fail on a bad plan before touching the disk
    loop = asyncio.get_running_loop()
    log.info("%s plan: %s, reasons %s", plan.mode, plan.container, ",".join(plan.reasons) or "-")
    try:
        output = await loop.run_in_executor(None, _make_output, out_dir, output_suffix(plan))
    except (OSError, ValueError):
        log.warning("temporary output cannot be created; streaming live (no seeking)")
        return await _start(build(None), None, on_progress)
    started = await _start(build(output), output, on_progress)
    try:
        while not started.done.done():
            if await loop.run_in_executor(None, output.exists):
                return started
            await asyncio.sleep(_FILE_POLL_SECONDS)
    except BaseException:
        await asyncio.shield(started.job.stop())
        started.done.cancel()
        raise
    error = started.done.exception()
    if error is None:
        return started  # finished before the poll saw the file: it is complete
    if type(error) not in (TranscodeError, DiskFullError):  # not the output's fault: no retry
        raise error
    log.warning("temporary output failed; streaming live (no seeking)")
    return await _start(build(None), None, on_progress)
