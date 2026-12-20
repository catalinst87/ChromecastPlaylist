"""Describe a media file with ffprobe.

``parse_probe`` is a pure function from ffprobe's JSON document to a
:class:`~chromecastplaylist.core.models.MediaInfo`; ``probe`` runs ffprobe (an asyncio subprocess in
its own process group, killed on timeout and on cancellation) and calls it.

The parser trusts nothing: ffprobe reports numbers as strings, uses ``N/A``, ``-99`` and ``0/0``
for unknown values, and the file may be hostile. A field that cannot be understood becomes "unknown"
(None or the model default); only a document that is not an ffprobe document at all, or a file with
neither audio nor video, raises (:class:`~chromecastplaylist.core.errors.ProbeError`).

Interpretation rules:

- Cover art (``disposition.attached_pic``) is not a video stream.
- HDR: a Dolby Vision configuration record is ``DOLBY_VISION``; otherwise the transfer function
  decides (``smpte2084`` is ``HDR10``, ``arib-std-b67`` is ``HLG``).
- Interlaced: ``field_order`` is one of ``tt``, ``bb``, ``tb``, ``bt``.
- Bit depth: the larger of ``bits_per_raw_sample`` and the depth implied by ``pix_fmt``.
- Frame rate: ``avg_frame_rate``, else ``r_frame_rate``.
- Subtitles are text only for codecs known to be text (SRT, ASS/SSA, mov_text, WebVTT, ...);
  bitmap codecs and unknown codecs are not text.
- ``faststart`` (MP4 family only) is read from the top-level boxes of the file, not from ffprobe.
"""

import asyncio
import json
import logging
import math
import os
import re
import signal
import struct
import subprocess
import unicodedata
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from chromecastplaylist.core import paths, winjob
from chromecastplaylist.core.errors import (
    FfmpegNotFoundError,
    InvalidDataError,
    MediaNotFoundError,
    MediaReadError,
    NoMediaStreamsError,
    ProbeError,
    ProbeTimeoutError,
)
from chromecastplaylist.core.logging import log_ffmpeg_command, redact
from chromecastplaylist.core.models import (
    AudioStream,
    Chapter,
    HdrFormat,
    MediaInfo,
    SubtitleStream,
    VideoStream,
)
from chromecastplaylist.core.webstream import (
    LOCAL_PROTOCOL_WHITELIST,
    RELAY_PROTOCOL_WHITELIST,
    is_relay_url,
)

log = logging.getLogger(__name__)

PROBE_TIMEOUT_S = 30.0
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
"""ffprobe output larger than this is refused (a hostile file with millions of chapters)."""

MAX_TEXT = 500
MAX_STREAMS = 1000
MAX_CHAPTERS = 20_000
_INT63 = 2**63 - 1

TEXT_SUBTITLE_CODECS = frozenset(
    {
        "subrip",
        "srt",
        "ass",
        "ssa",
        "mov_text",
        "webvtt",
        "text",
        "subviewer",
        "subviewer1",
        "microdvd",
        "mpl2",
        "jacosub",
        "realtext",
        "sami",
        "stl",
        "vplayer",
        "pjs",
        "aqtitle",
        "ttml",
    }
)
"""Codecs ffmpeg can convert to WebVTT. Bitmap ones (hdmv_pgs_subtitle, dvd_subtitle,
dvb_subtitle, xsub) and anything unknown are treated as not text."""

# ASCII digits only: ``\d`` alone also matches other scripts' digits, which int() accepts.
_DECIMAL = re.compile(r"\d{1,19}", re.ASCII)
_FLOAT = re.compile(r"\d{1,19}(?:\.\d{1,12})?", re.ASCII)
_RATIONAL = re.compile(r"(\d{1,12})/(\d{1,12})", re.ASCII)
_CLOCK = re.compile(r"(\d{1,6}):(\d{2}):(\d{2}(?:\.\d{1,12})?)", re.ASCII)
_PIX_FMT_DEPTH = re.compile(r"(\d{1,2})(?:le|be)$", re.ASCII)
_INTERLACED_ORDERS = frozenset({"tt", "bb", "tb", "bt"})
_MP4_FAMILY = frozenset({"mp4", "mov"})
_MAX_FPS = 1000.0


# ---------------------------------------------------------------------------------------------
# Tolerant field readers
# ---------------------------------------------------------------------------------------------


def _as_int(value: object, *, minimum: int = 0) -> int | None:
    """An integer from an int or a decimal string; None for anything else or out of range."""
    if isinstance(value, bool):
        return None
    number: int
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and _DECIMAL.fullmatch(value.strip()):
        number = int(value.strip())
    else:
        return None
    return number if minimum <= number <= _INT63 else None


def _as_signed(value: object) -> int | None:
    """Like :func:`_as_int` but allows a leading minus (ffprobe's ``level`` is -99 if unknown)."""
    if isinstance(value, str) and value.strip().startswith("-"):
        inner = _as_int(value.strip()[1:])
        return None if inner is None else -inner
    if isinstance(value, int) and not isinstance(value, bool) and value < 0:
        return value if value >= -_INT63 else None
    return _as_int(value)


def _as_float(value: object) -> float | None:
    """A finite non-negative float from a number or a plain decimal string."""
    if isinstance(value, bool):
        return None
    number: float
    if isinstance(value, int):
        if not 0 <= value <= _INT63:
            return None
        number = float(value)
    elif isinstance(value, float):
        number = value
    elif isinstance(value, str) and _FLOAT.fullmatch(value.strip()):
        number = float(value.strip())
    else:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _rate(value: object) -> float | None:
    """A frame rate from ``"24000/1001"``; None for ``0/0``, zero or implausible values."""
    if not isinstance(value, str):
        return None
    match = _RATIONAL.fullmatch(value.strip())
    if match is None:
        return None
    denominator = int(match.group(2))
    if denominator == 0:
        return None
    rate = int(match.group(1)) / denominator
    return rate if 0 < rate <= _MAX_FPS else None


def _clean_text(value: object) -> str | None:
    """A display string: control characters removed, trimmed, capped; None if empty."""
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cs"}).strip()
    return cleaned[:MAX_TEXT] or None


def _tag(holder: Mapping[str, Any], name: str) -> str | None:
    """A tag value, matching the key case-insensitively (MKV tags are upper case in places)."""
    tags = holder.get("tags")
    if not isinstance(tags, Mapping):
        return None
    for key, value in tags.items():
        if isinstance(key, str) and key.lower() == name.lower():
            return _clean_text(value)
    return None


def _flag(holder: Mapping[str, Any], name: str) -> bool:
    disposition = holder.get("disposition")
    value = disposition.get(name) if isinstance(disposition, Mapping) else None
    return type(value) is int and value == 1  # ffprobe writes 0 or 1; not True, not 1.0


def _clock_seconds(text: str | None) -> float | None:
    """``"00:01:02.5"`` -> seconds (the MKV ``DURATION`` tag)."""
    if text is None:
        return None
    match = _CLOCK.fullmatch(text.strip())
    if match is None:
        return None
    seconds = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
    return seconds if math.isfinite(seconds) else None


def _bit_depth(stream: Mapping[str, Any]) -> int:
    depths: list[int] = []
    raw = _as_int(stream.get("bits_per_raw_sample"), minimum=1)
    if raw is not None:
        depths.append(raw)
    pix_fmt = stream.get("pix_fmt")
    if isinstance(pix_fmt, str):
        match = _PIX_FMT_DEPTH.search(pix_fmt)
        if match is not None:
            depths.append(int(match.group(1)))
    depth = max(depths, default=8)
    return depth if 1 <= depth <= 32 else 8


def _hdr(stream: Mapping[str, Any]) -> HdrFormat:
    side_data = stream.get("side_data_list")
    if isinstance(side_data, list):
        for item in side_data:
            if (
                isinstance(item, Mapping)
                and item.get("side_data_type") == "DOVI configuration record"
            ):
                return HdrFormat.DOLBY_VISION
    transfer = stream.get("color_transfer")
    if transfer == "smpte2084":
        return HdrFormat.HDR10
    if transfer == "arib-std-b67":
        return HdrFormat.HLG
    return HdrFormat.NONE


# ---------------------------------------------------------------------------------------------
# Streams, chapters, document
# ---------------------------------------------------------------------------------------------


def _bit_rate(stream: Mapping[str, Any]) -> int | None:
    rate = _as_int(stream.get("bit_rate"))
    if rate is None:
        rate = _as_int(_tag(stream, "BPS"))
    return rate if rate else None


def _text(value: object) -> str | None:
    return _clean_text(value)


def _video(stream: Mapping[str, Any], index: int) -> VideoStream:
    order = stream.get("field_order")
    level = _as_signed(stream.get("level"))
    fps = _rate(stream.get("avg_frame_rate"))
    if fps is None:
        fps = _rate(stream.get("r_frame_rate"))
    return VideoStream(
        index=index,
        codec=_text(stream.get("codec_name")) or "unknown",
        width=_as_int(stream.get("width")) or 0,
        height=_as_int(stream.get("height")) or 0,
        profile=_text(stream.get("profile")),
        level=level,
        fps=fps,
        pix_fmt=_text(stream.get("pix_fmt")),
        bit_depth=_bit_depth(stream),
        interlaced=isinstance(order, str) and order in _INTERLACED_ORDERS,
        hdr=_hdr(stream),
        bit_rate=_bit_rate(stream),
        default=_flag(stream, "default"),
    )


def _audio(stream: Mapping[str, Any], index: int) -> AudioStream:
    return AudioStream(
        index=index,
        codec=_text(stream.get("codec_name")) or "unknown",
        channels=_as_int(stream.get("channels")) or 0,
        channel_layout=_text(stream.get("channel_layout")),
        sample_rate=_as_int(stream.get("sample_rate")) or None,
        profile=_text(stream.get("profile")),
        language=_tag(stream, "language"),
        title=_tag(stream, "title"),
        default=_flag(stream, "default"),
        bit_rate=_bit_rate(stream),
    )


def _subtitle(stream: Mapping[str, Any], index: int) -> SubtitleStream:
    codec = _text(stream.get("codec_name")) or "unknown"
    return SubtitleStream(
        index=index,
        codec=codec,
        is_text=codec.lower() in TEXT_SUBTITLE_CODECS,
        language=_tag(stream, "language"),
        title=_tag(stream, "title"),
        default=_flag(stream, "default"),
        forced=_flag(stream, "forced"),
        hearing_impaired=_flag(stream, "hearing_impaired"),
    )


def _chapter_time(chapter: Mapping[str, Any], text_key: str, tick_key: str) -> float | None:
    seconds = _as_float(chapter.get(text_key))
    if seconds is not None:
        return seconds
    ticks = chapter.get(tick_key)
    base = chapter.get("time_base")
    if isinstance(ticks, bool) or not isinstance(ticks, int | str):
        return None
    count = _as_int(ticks)
    scale = _RATIONAL.fullmatch(base.strip()) if isinstance(base, str) else None
    if count is None or scale is None or int(scale.group(2)) == 0:
        return None
    return count * int(scale.group(1)) / int(scale.group(2))


def _chapters(document: Mapping[str, Any]) -> tuple[Chapter, ...]:
    raw = document.get("chapters")
    if not isinstance(raw, list):
        return ()
    chapters: list[Chapter] = []
    for item in raw[:MAX_CHAPTERS]:
        if not isinstance(item, Mapping):
            continue
        start = _chapter_time(item, "start_time", "start")
        end = _chapter_time(item, "end_time", "end")
        if start is None or end is None or end < start or not math.isfinite(end):
            continue
        chapters.append(Chapter(start=start, end=end, title=_tag(item, "title")))
    return tuple(chapters)


def _duration(fmt: Mapping[str, Any], streams: list[Mapping[str, Any]]) -> float | None:
    duration = _as_float(fmt.get("duration"))
    if not duration:
        candidates: list[float] = []
        for stream in streams:
            value = _as_float(stream.get("duration")) or _clock_seconds(_tag(stream, "DURATION"))
            if value:
                candidates.append(value)
        duration = max(candidates, default=None)
    return duration if duration else None


def parse_probe(
    document: object, path: Path, *, size: int | None = None, faststart: bool | None = None
) -> MediaInfo:
    """Turn a parsed ``ffprobe -print_format json`` document into a :class:`MediaInfo`.

    ``size`` is the file size from ``stat`` (used when ffprobe gives none). ``faststart`` is passed
    through for MP4-family files (see :func:`detect_faststart`).
    Raises :class:`ProbeError` if ``document`` is not an ffprobe document and
    :class:`NoMediaStreamsError` if it has no audio or video stream.
    """
    if not isinstance(document, Mapping):
        raise ProbeError("ffprobe output is not an object")
    raw_streams = document.get("streams")
    if not isinstance(raw_streams, list):
        raise ProbeError("ffprobe output has no stream list")
    fmt_raw = document.get("format")
    fmt: Mapping[str, Any] = fmt_raw if isinstance(fmt_raw, Mapping) else {}

    streams = [s for s in raw_streams[:MAX_STREAMS] if isinstance(s, Mapping)]
    video: list[VideoStream] = []
    audio: list[AudioStream] = []
    subtitles: list[SubtitleStream] = []
    seen: set[int] = set()
    for stream in streams:
        index = _as_int(stream.get("index"))
        if index is None or index in seen:
            continue
        seen.add(index)
        kind = stream.get("codec_type")
        if kind == "video" and not _flag(stream, "attached_pic"):
            video.append(_video(stream, index))
        elif kind == "audio":
            audio.append(_audio(stream, index))
        elif kind == "subtitle":
            subtitles.append(_subtitle(stream, index))
    if not video and not audio:
        raise NoMediaStreamsError("the file has no video or audio stream")

    format_name = _text(fmt.get("format_name")) or "unknown"
    file_size = _as_int(fmt.get("size"))
    if file_size is None:
        file_size = size if size is not None and size >= 0 else 0
    info = MediaInfo(
        path=path,
        format_name=format_name,
        size=file_size,
        duration=_duration(fmt, streams),
        bit_rate=_as_int(fmt.get("bit_rate")) or None,
        video=tuple(video),
        audio=tuple(audio),
        subtitles=tuple(subtitles),
        chapters=_chapters(document),
        faststart=None,
    )
    if info.container in _MP4_FAMILY:
        return replace(info, faststart=faststart)
    return info


# ---------------------------------------------------------------------------------------------
# faststart (MP4 box order)
# ---------------------------------------------------------------------------------------------

_MAX_BOXES = 64
_BOX_HEADER = struct.Struct(">I4s")


def detect_faststart(path: Path) -> bool | None:
    """True if ``moov`` comes before ``mdat`` in an ISO base media file, False if after, else None.

    Walks the top-level boxes only (a few reads, not the whole file). None when neither box is
    found among the first 64 boxes or the file cannot be read. Blocking: use an executor.
    """
    try:
        with path.open("rb") as handle:
            file_size = os.fstat(handle.fileno()).st_size
            offset = 0
            for _ in range(_MAX_BOXES):
                handle.seek(offset)
                header = handle.read(_BOX_HEADER.size)
                if len(header) < _BOX_HEADER.size:
                    return None
                length, kind = _BOX_HEADER.unpack(header)
                if kind == b"moov":
                    return True
                if kind == b"mdat":
                    return False
                if length == 1:
                    extended = handle.read(8)
                    if len(extended) < 8:
                        return None
                    (length,) = struct.unpack(">Q", extended)
                elif length == 0:
                    return None  # the box runs to the end of the file; nothing follows it
                if length < _BOX_HEADER.size or offset + length >= file_size:
                    return None
                offset += length
    except OSError:
        return None
    return None


# ---------------------------------------------------------------------------------------------
# Running ffprobe
# ---------------------------------------------------------------------------------------------


def ffprobe_command(ffprobe: str, path: Path) -> list[str]:
    """The ffprobe argument list for ``path``.

    The path is made absolute so ffprobe cannot read it as a protocol (``concat:``, ``http:``) and
    is passed after ``--`` so a name starting with ``-`` is not an option. ``-protocol_whitelist
    file`` is defence in depth: a playlist or concat file inside the media cannot make ffprobe open
    other protocols or network addresses (ffmpeg 6.1 already refuses ``http`` from a local
    playlist by default, verified 2026-11-15; the flag means we do not depend on that default).
    """
    return [
        ffprobe,
        "-v",
        "error",
        "-protocol_whitelist",
        LOCAL_PROTOCOL_WHITELIST,
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "--",
        paths.tool_arg(path),
    ]


def ffprobe_relay_command(ffprobe: str, url: str) -> list[str]:
    """The ffprobe argument list for a loopback relay URL (FT2.5).

    Allows ``file,http,tcp`` only after confirming ``url`` is an ``http://127.0.0.1:<port>/r/...``
    relay URL; local files always go through :func:`ffprobe_command` with ``file`` only.
    """
    if not is_relay_url(url):
        raise InvalidDataError("source is not a loopback relay URL")
    return [
        ffprobe,
        "-v",
        "error",
        "-protocol_whitelist",
        RELAY_PROTOCOL_WHITELIST,
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "--",
        url,
    ]


def _kill_group(proc: asyncio.subprocess.Process, *, leftovers: bool = False) -> None:
    """Kill ffprobe's process group (its job object on Windows).

    ``leftovers`` also signals the group after the leader has exited, to catch children it left
    behind; a group id is not reused while any member lives, so this cannot hit another process.
    """
    if proc.returncode is not None and not leftovers:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        elif not winjob.kill(proc.pid) and proc.returncode is None:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


def _stat_size(path: Path) -> int:
    try:
        info = path.stat()
    except FileNotFoundError:
        raise MediaNotFoundError("media file not found") from None
    except OSError:
        raise MediaReadError("media file cannot be read") from None
    if not path.is_file():
        raise MediaReadError("media path is not a regular file")
    if not os.access(path, os.R_OK):  # ffprobe would fail with a generic error
        raise MediaReadError("media file cannot be read")
    return info.st_size


async def _run_ffprobe(argv: list[str], path: Path, timeout_s: float) -> bytes:
    """Run ffprobe in its own process group and return its stdout (bounded); killed on any exit.

    Raises :class:`ProbeTimeoutError`, :class:`ProbeError` or
    :class:`~chromecastplaylist.core.errors.FfmpegNotFoundError`.
    """
    log_ffmpeg_command(log, argv)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
            creationflags=winjob.creationflags(),
        )
    except FileNotFoundError:
        raise FfmpegNotFoundError(
            "ffprobe was not found. Install ffmpeg.", tool="ffprobe"
        ) from None
    except OSError:
        raise ProbeError("ffprobe could not be started") from None
    winjob.adopt(proc.pid)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        _kill_group(proc)
        await proc.wait()
        raise ProbeTimeoutError("ffprobe timed out") from None
    except BaseException:
        _kill_group(proc)
        await asyncio.shield(proc.wait())
        raise
    finally:
        _kill_group(proc, leftovers=True)
    if proc.returncode != 0:
        tail = stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        log.warning("ffprobe failed for %s (exit code %s)", path.name, proc.returncode)
        log.debug("ffprobe error output: %s", redact(" | ".join(tail)))
        raise ProbeError("ffprobe could not read the file")
    if len(stdout) > MAX_OUTPUT_BYTES:
        raise ProbeError("ffprobe output is too large")
    return stdout


FIRST_PACKETS = 4000
"""Packets read by :func:`first_packet_times`: more than one 10 s fragment of 60 fps video plus
its audio, so the first fragment of every stream is inside."""


def first_packets_command(ffprobe: str, path: Path, packets: int) -> list[str]:
    """ffprobe listing ``stream_index,pts_time`` of the first ``packets`` packets (as
    :func:`ffprobe_command`: absolute path after ``--``, file protocol only)."""
    return [
        ffprobe, "-v", "error", "-protocol_whitelist", "file", "-read_intervals",
        f"%+#{packets}", "-show_entries", "packet=stream_index,pts_time", "-of", "csv=p=0",
        "--", paths.tool_arg(path),
    ]  # fmt: skip


async def first_packet_times(
    path: Path,
    *,
    ffprobe: str = "ffprobe",
    packets: int = FIRST_PACKETS,
    timeout_s: float = PROBE_TIMEOUT_S,
) -> dict[int, float]:
    """Earliest ``pts`` (s) per stream index among the first ``packets`` packets of ``path``.

    Meant for an output that ffmpeg still writes (M2.6 seek offset); a partial last fragment is
    fine. A stream without a readable packet is missing from the result. Raises like
    :func:`probe` when ffprobe fails.
    """
    argv = first_packets_command(ffprobe, path, packets)
    stdout = await _run_ffprobe(argv, path, timeout_s)
    first: dict[int, float] = {}
    for line in stdout.decode("ascii", "replace").split():
        index, _, pts = line.strip(",").partition(",")
        try:
            stream, value = int(index), float(pts)
        except ValueError:
            continue  # N/A or a broken line
        if math.isfinite(value):
            first[stream] = min(first.get(stream, value), value)
    return first


async def probe_document(
    path: Path, *, ffprobe: str = "ffprobe", timeout_s: float = PROBE_TIMEOUT_S
) -> Any:
    """The parsed ffprobe JSON document of ``path`` (also the diagnostics bundle's, M8.4).
    Raises like :func:`probe` (``ProbeError`` for output that is not JSON)."""
    stdout = await _run_ffprobe(ffprobe_command(ffprobe, path), path, timeout_s)
    try:
        return json.loads(stdout)
    except (ValueError, RecursionError):  # JSONDecodeError, UnicodeDecodeError, absurd nesting
        raise ProbeError("ffprobe output is not valid JSON") from None


async def probe(
    path: Path, *, ffprobe: str = "ffprobe", timeout_s: float = PROBE_TIMEOUT_S
) -> MediaInfo:
    """Probe ``path``. Never blocks the event loop; safe to cancel.

    Raises :class:`MediaNotFoundError`, :class:`MediaReadError`, :class:`ProbeTimeoutError`,
    :class:`ProbeError`, :class:`NoMediaStreamsError` or
    :class:`~chromecastplaylist.core.errors.FfmpegNotFoundError` (ffprobe is not installed).
    """
    loop = asyncio.get_running_loop()
    size = await loop.run_in_executor(None, _stat_size, path)
    document = await probe_document(path, ffprobe=ffprobe, timeout_s=timeout_s)
    info = parse_probe(document, path, size=size)
    if info.container in _MP4_FAMILY:
        faststart = await loop.run_in_executor(None, detect_faststart, path)
        info = replace(info, faststart=faststart)
    log.info(
        "probed %s: %s, %d video, %d audio, %d subtitle streams",
        path.name,
        info.container,
        len(info.video),
        len(info.audio),
        len(info.subtitles),
    )
    return info


async def probe_relay(
    url: str, *, ffprobe: str = "ffprobe", timeout_s: float = PROBE_TIMEOUT_S
) -> MediaInfo:
    """Probe a loopback relay URL with ``-protocol_whitelist file,http,tcp`` (FT2.5).

    Never touches the local filesystem, never logs the URL or token at INFO, and raises
    :class:`InvalidDataError` if ``url`` is not a loopback relay URL.
    """
    argv = ffprobe_relay_command(ffprobe, url)
    label = Path("webstream")
    stdout = await _run_ffprobe(argv, label, timeout_s)
    try:
        document = json.loads(stdout)
    except (ValueError, RecursionError):
        raise ProbeError("ffprobe output is not valid JSON") from None
    info = parse_probe(document, label, size=0, faststart=None)
    log.info(
        "probed webstream: %s, %d video, %d audio, %d subtitle streams",
        info.container,
        len(info.video),
        len(info.audio),
        len(info.subtitles),
    )
    return info
