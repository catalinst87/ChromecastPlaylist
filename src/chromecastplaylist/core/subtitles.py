"""External subtitle files: discovery, decoding to text, conversion to WebVTT, and a cache.

The Default Media Receiver reads WebVTT only, so every external subtitle is converted.

Discovery (:func:`discover_external`) looks in the video's directory for files named
``<video stem>.<ext>`` or ``<video stem>.<tag>[.<tag>...].<ext>`` with ``ext`` one of
:data:`SUBTITLE_EXTENSIONS` (compared case-insensitively, as is the stem). Tags are read from the
last one backwards: ``forced``, ``sdh``/``cc`` (hearing impaired) and ``default`` are flags; the
last tag that looks like a language code (``fr``, ``fre``, ``pt-br``) is the language; anything
else (``1080p``, a release group) is ignored. A subtitle that also matches a longer sibling video
(``Movie.2020.en.srt`` next to ``Movie.mkv`` and ``Movie.2020.mkv``) belongs to that video only.
A ``.sub`` file with a ``.idx`` next to it is a
VobSub bitmap track and is not offered (burn-in only, M3.5). :func:`manual_subtitle` takes any file
the user picks and reads tags the same way from its own name.

Decoding (:func:`decode_subtitle_bytes`) follows the 2026-11-15 project
decision:

1. a BOM (UTF-32, UTF-16, UTF-8) decides;
2. otherwise strict UTF-8;
3. otherwise charset-normalizer's best guess, with one correction, because short single-byte
   Western text is ambiguous between code pages: ``cp1252`` replaces the guess when the bytes
   decode cleanly as ``cp1252`` and either the language is a Western one (any guess), or there is
   no language and the guess is another Western or Baltic single-byte code page. A non-Western
   language (``pl``, ``lt``, ``ru``, ...) keeps the detector's answer.

Conversion (:func:`to_webvtt`) uses pysubs2 (SRT, ASS/SSA, WebVTT, MicroDVD). The
:class:`SubtitleCache` keeps the result as ``<cache dir>/subtitles/<key>.vtt`` where the key hashes
the media fingerprint and a track key (:func:`external_track_key`: the subtitle's name, size and
modification time), so an edited subtitle file is converted again. All of this is blocking file
work: call it from an executor (:meth:`SubtitleCache.get_or_convert_async`).

Embedded text tracks (M3.2, :func:`extract_embedded`) are extracted by ffmpeg with an explicit
``-map 0:<stream index>`` (the absolute index from ffprobe, same stream as ``0:s:N``). ASS/SSA is
copied out as ASS and converted by pysubs2 (it drops override tags and drawings cleanly); every
other text codec (SRT, mov_text, WebVTT, ...) goes through ffmpeg's ``webvtt`` encoder. Bitmap
tracks (``SubtitleStream.burn_in_only``) are refused with :class:`SubtitleUnsupportedError`.
:class:`EmbeddedSubtitleWorker` extracts in the background, one ffmpeg at a time by default,
de-duplicates concurrent requests and caches by fingerprint + ``emb:<index>:<codec>``.
"""

import asyncio
import codecs
import functools
import hashlib
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import charset_normalizer
import pysubs2

from chromecastplaylist.core import paths, winjob
from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    FfmpegNotFoundError,
    SubtitleCacheError,
    SubtitleEncodingError,
    SubtitleExtractError,
    SubtitleExtractTimeoutError,
    SubtitleNotFoundError,
    SubtitleParseError,
    SubtitleReadError,
    SubtitleTooLargeError,
    SubtitleUnsupportedError,
)
from chromecastplaylist.core.logging import log_ffmpeg_command
from chromecastplaylist.core.models import SubtitleStream

log = logging.getLogger(__name__)

SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
# Sibling files with these extensions (or the video's own) count as videos for discovery.
VIDEO_EXTENSIONS = frozenset(
    {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".mts", ".mpg", ".mpeg",
     ".wmv", ".flv", ".ogv"}
)  # fmt: skip
MAX_BYTES = 16 * 1024 * 1024
"""Larger files are refused: real text subtitles are well under 1 MiB."""

CACHE_SUBDIR = "subtitles"
CONVERTER_VERSION = "1"
"""Part of every cache key; bump it when the conversion output changes."""

MICRODVD_DEFAULT_FPS = 23.976
# shortcut: MicroDVD with no fps line assumes 23.976; pass the probed fps once M3.3 wires it.

_LANGUAGE_TAG = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{2,4})?")
_FLAG_TAGS = {"forced": "forced", "sdh": "hi", "cc": "hi", "default": "default"}

_WESTERN_LANGUAGES = frozenset(
    (  # noqa: SIM905 - a word list reads better than one item per line
        "en eng fr fre fra de ger deu es spa it ita pt por nl dut nld da dan sv swe no nor nb nob "
        "nn nno fi fin is ice isl ga gle ca cat eu baq eus gl glg af afr sq alb sqi id ind ms may "
        "msa sw swa"
    ).split()
)
_WESTERN_OR_BALTIC_CODECS = frozenset(
    ("iso8859-1", "iso8859-15", "mac-roman", "cp850", "cp1257", "iso8859-4", "iso8859-13")
)
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


@dataclass(frozen=True, slots=True)
class ExternalSubtitle:
    """A subtitle file outside the media file. ``language`` is the lower-cased tag, or None."""

    path: Path
    language: str | None = None
    forced: bool = False
    hearing_impaired: bool = False
    default: bool = False
    manual: bool = False

    @property
    def format(self) -> str:
        """The lower-case extension without the dot (``srt``, ``ass``, ...)."""
        return self.path.suffix.lower().lstrip(".")


def _from_tags(path: Path, tags: list[str], *, manual: bool) -> ExternalSubtitle:
    language: str | None = None
    flags: set[str] = set()
    for tag in reversed(tags):
        tag = tag.lower()
        if tag in _FLAG_TAGS:
            flags.add(_FLAG_TAGS[tag])
        elif language is None and _LANGUAGE_TAG.fullmatch(tag):
            language = tag
    return ExternalSubtitle(
        path=path,
        language=language,
        forced="forced" in flags,
        hearing_impaired="hi" in flags,
        default="default" in flags,
        manual=manual,
    )


def _is_vobsub(path: Path) -> bool:
    return path.suffix.lower() == ".sub" and any(
        path.with_suffix(ext).is_file() for ext in (".idx", ".IDX")
    )


def _tags_start(name: str, stem: str) -> int | None:
    """Index in ``name`` of the dot after the part that case-folds to ``stem``, or None.

    Case-folding can change the length (``ß`` -> ``ss``), so the matched part is walked, not sliced.
    """
    folded = ""
    for index, char in enumerate(name):
        if folded == stem:
            return index if char == "." else None
        folded += char.casefold()
        if not stem.startswith(folded):
            return None
    return None


def discover_external(video: Path) -> tuple[ExternalSubtitle, ...]:
    """Subtitle files next to ``video`` that belong to it (bare name first, then by name).

    An unreadable directory gives an empty result: missing subtitles never stop playback.
    """
    stem = video.stem.casefold()
    found: list[ExternalSubtitle] = []
    try:
        entries = list(os.scandir(video.parent))
    except OSError:
        return ()
    video_extensions = VIDEO_EXTENSIONS | {video.suffix.lower()}
    longer_videos = [
        sibling
        for entry in entries
        if Path(entry.name).suffix.lower() in video_extensions
        and (sibling := Path(entry.name).stem.casefold()).startswith(stem + ".")
    ]
    for entry in entries:
        name = entry.name
        path = Path(entry.path)
        ext = path.suffix.lower()
        start = _tags_start(name, stem) if ext in SUBTITLE_EXTENSIONS else None
        if start is None:
            continue
        folded = name.casefold()
        if any(folded.startswith(sibling + ".") for sibling in longer_videos):
            continue
        try:
            if not entry.is_file() or _is_vobsub(path):
                continue
        except OSError:
            continue
        middle = name[start + 1 : len(name) - len(ext)]
        found.append(_from_tags(path, middle.split(".") if middle else [], manual=False))
    found.sort(key=lambda s: (s.path.stem.casefold() != stem, s.path.name))
    return tuple(found)


def manual_subtitle(path: Path) -> ExternalSubtitle:
    """A subtitle file the user added by hand; tags are read from its own name.

    Raises :class:`SubtitleNotFoundError`, :class:`SubtitleUnsupportedError` (extension, VobSub)
    or :class:`SubtitleReadError` (not a regular file).
    """
    if path.suffix.lower() not in SUBTITLE_EXTENSIONS:
        raise SubtitleUnsupportedError("not a supported subtitle extension")
    try:
        if not path.exists():
            raise SubtitleNotFoundError("subtitle file not found")
        if not path.is_file():
            raise SubtitleReadError("subtitle path is not a regular file")
        if _is_vobsub(path):
            raise SubtitleUnsupportedError("VobSub subtitles need burn-in")
    except OSError:
        raise SubtitleReadError("subtitle file cannot be read") from None
    return _from_tags(path, path.stem.split(".")[1:], manual=True)


def _is_western(language: str) -> bool:
    return language.split("-")[0] in _WESTERN_LANGUAGES


def decode_subtitle_bytes(data: bytes, language: str | None = None) -> str:
    """Decode subtitle bytes to text (see the module docstring for the order of the rules).

    ``language`` is the hint from the file name or the track. Raises
    :class:`SubtitleEncodingError` when no encoding fits.
    """
    for bom, codec in _BOMS:
        if data.startswith(bom):
            try:
                return data.decode(codec)
            except UnicodeDecodeError:
                raise SubtitleEncodingError("text does not match its byte order mark") from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    best = charset_normalizer.from_bytes(data).best()
    if best is None:
        raise SubtitleEncodingError("text encoding cannot be determined")
    detected = codecs.lookup(best.encoding).name
    hint = language.lower() if language else None
    use_cp1252 = detected != "cp1252" and (
        _is_western(hint) if hint else detected in _WESTERN_OR_BALTIC_CODECS
    )
    if use_cp1252:
        try:
            return data.decode("cp1252")
        except UnicodeDecodeError:
            pass
    return str(best)


def to_webvtt(text: str) -> str:
    """Convert subtitle text (SRT, ASS/SSA, WebVTT, MicroDVD) to WebVTT.

    Raises :class:`SubtitleParseError` when the format is unknown or there are no cues.
    """
    try:
        try:
            subs = pysubs2.SSAFile.from_string(text)
        except pysubs2.exceptions.UnknownFPSError:
            subs = pysubs2.SSAFile.from_string(text, fps=MICRODVD_DEFAULT_FPS)
    except Exception:  # pysubs2 raises many types on hostile input
        raise SubtitleParseError("not a readable subtitle file") from None
    if not subs.events:
        raise SubtitleParseError("subtitle file has no cues")
    try:
        return subs.to_string("vtt")
    except Exception:
        raise SubtitleParseError("subtitle file cannot be written as WebVTT") from None


def _read_limited(path: Path) -> bytes:
    try:
        if not stat.S_ISREG(path.stat().st_mode):  # a FIFO or device would block or never end
            raise SubtitleReadError("subtitle path is not a regular file")
        with path.open("rb") as handle:
            if os.fstat(handle.fileno()).st_size > MAX_BYTES:
                raise SubtitleTooLargeError("subtitle file is too large")
            data = handle.read(MAX_BYTES + 1)
    except FileNotFoundError:
        raise SubtitleNotFoundError("subtitle file not found") from None
    except OSError:
        raise SubtitleReadError("subtitle file cannot be read") from None
    if len(data) > MAX_BYTES:
        raise SubtitleTooLargeError("subtitle file is too large")
    return data


def convert_file(subtitle: ExternalSubtitle) -> str:
    """Read, decode and convert ``subtitle`` to WebVTT text. Blocking."""
    if subtitle.path.suffix.lower() not in SUBTITLE_EXTENSIONS:
        raise SubtitleUnsupportedError("not a supported subtitle extension")
    vtt = to_webvtt(decode_subtitle_bytes(_read_limited(subtitle.path), subtitle.language))
    log.info("converted subtitle %s to WebVTT", subtitle.path.name)
    log.debug("converted subtitle %s to WebVTT", subtitle.path)
    return vtt


def external_track_key(subtitle: ExternalSubtitle) -> str:
    """Track key of an external file: name, size and mtime, so an edited file is converted again."""
    try:
        st = subtitle.path.stat()
    except FileNotFoundError:
        raise SubtitleNotFoundError("subtitle file not found") from None
    except OSError:
        raise SubtitleReadError("subtitle file cannot be read") from None
    return f"ext:{st.st_size}:{st.st_mtime_ns}:{subtitle.path.name}"


class SubtitleCache:
    """Converted WebVTT files keyed by media fingerprint and track key.

    Writes are atomic (temp file in the same directory, then ``os.replace``), so concurrent
    conversions of the same track and a crash mid-write never leave a partial file.
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = root if root is not None else paths.cache_dir() / CACHE_SUBDIR

    def path_for(self, fingerprint: str, track_key: str) -> Path:
        """Where the WebVTT for this track lives (whether or not it exists yet)."""
        digest = hashlib.blake2b(
            "\0".join((CONVERTER_VERSION, fingerprint, track_key)).encode("utf-8"),
            digest_size=16,
        ).hexdigest()
        return self.root / f"{digest}.vtt"

    def store(self, fingerprint: str, track_key: str, vtt: str) -> Path:
        """Write ``vtt`` for this track and return its path."""
        return self.store_bytes(fingerprint, track_key, vtt.encode("utf-8"))

    def store_bytes(self, fingerprint: str, track_key: str, data: bytes) -> Path:
        """Write raw WebVTT ``data`` byte-for-byte for this track (lesson L6)."""
        target = self.path_for(fingerprint, track_key)
        try:
            paths.ensure_dir(self.root)
            fd, temp = tempfile.mkstemp(dir=self.root, suffix=".partial")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                Path(temp).replace(target)
            except BaseException:
                Path(temp).unlink(missing_ok=True)
                raise
        except OSError:
            raise SubtitleCacheError("converted subtitle cannot be cached") from None
        return target

    def get_or_convert(self, fingerprint: str, subtitle: ExternalSubtitle) -> Path:
        """The cached WebVTT for ``subtitle`` of the media ``fingerprint``; converts on a miss."""
        key = external_track_key(subtitle)
        target = self.path_for(fingerprint, key)
        if target.is_file():
            return target
        return self.store(fingerprint, key, convert_file(subtitle))

    async def get_or_convert_async(self, fingerprint: str, subtitle: ExternalSubtitle) -> Path:
        """:meth:`get_or_convert` on the default executor, for use from the actor loop."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.get_or_convert, fingerprint, subtitle)


# --- M3.2 embedded text tracks -----------------------------------------------------------------

EXTRACT_TIMEOUT_S = 300.0
"""ffmpeg demuxes the whole file to collect embedded tracks; long films on slow disks take time."""
HEAD_WINDOW_S = 480.0
"""Fast-head subtitle window (8 min) extracted before LOAD on long uncached files so video and
subtitles start within seconds while the full-file batch runs in the background."""
HEAD_PREROLL_S = 5.0
"""Extract a few seconds before the start position so cues straddling it are included."""
EMPTY_VTT = "WEBVTT\n\n"
"""Valid cue-less WebVTT for a sparse track (e.g. Forced) that has no cues in a head window."""
MAX_BATCH_STREAMS = 64
"""Cap outputs per single-pass batch command so argv stays well below platform limits."""
_ASS_CODECS = frozenset({"ass", "ssa"})
_STDERR_TAIL = 4096


def _validate_text_stream(stream: SubtitleStream) -> None:
    if stream.burn_in_only:
        raise SubtitleUnsupportedError("bitmap subtitles need burn-in")
    if stream.index < 0:
        raise SubtitleUnsupportedError("subtitle stream index is invalid")


def extract_command(ffmpeg: str, source: Path, stream: SubtitleStream) -> list[str]:
    """ffmpeg writing the text ``stream`` of ``source`` to stdout (ASS for ASS/SSA, else VTT)."""
    _validate_text_stream(stream)
    ass = stream.codec.lower() in _ASS_CODECS
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-v", "error",
        "-protocol_whitelist", "file", "-i", paths.tool_arg(source),
        "-map", f"0:{stream.index}",
        "-c:s", "copy" if ass else "webvtt", "-f", "ass" if ass else "webvtt", "pipe:1",
    ]  # fmt: skip


def extract_batch_command(
    ffmpeg: str,
    source: Path,
    outputs: Sequence[tuple[SubtitleStream, Path]],
    *,
    start_s: float | None = None,
    end_s: float | None = None,
) -> list[str]:
    """Single-pass ffmpeg command writing multiple text streams of ``source`` to files.

    When ``end_s`` is set, extracts only the time window ``[start_s or 0, end_s]`` while keeping
    rebased media timestamps (``-copyts -start_at_zero``) so non-zero ``start_time`` files match
    full extraction and downstream offset shifting works unchanged.
    """
    if not outputs:
        raise SubtitleUnsupportedError("no subtitle streams to extract")
    seen: set[int] = set()
    argv = [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-protocol_whitelist", "file",
    ]  # fmt: skip
    if end_s is not None:
        argv += ["-copyts", "-start_at_zero"]
        if start_s is not None and start_s > 0:
            argv += ["-ss", f"{start_s:.3f}"]
    argv += ["-i", paths.tool_arg(source)]
    for stream, out in outputs:
        _validate_text_stream(stream)
        if stream.index in seen:
            raise SubtitleUnsupportedError("duplicate subtitle stream index")
        seen.add(stream.index)
        ass = stream.codec.lower() in _ASS_CODECS
        argv += ["-map", f"0:{stream.index}"]
        if end_s is not None:
            argv += ["-to", f"{end_s:.3f}"]
        argv += [
            "-c:s", "copy" if ass else "webvtt",
            "-f", "ass" if ass else "webvtt",
            paths.tool_arg(out),
        ]  # fmt: skip
    return argv


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """Kill ffmpeg's process group (also after the leader exited, to catch leftovers)."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        elif not winjob.kill(proc.pid) and proc.returncode is None:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


async def _read_limited_stream(reader: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while chunk := await reader.read(65536):
        data += chunk
        if len(data) > limit:
            raise SubtitleTooLargeError("subtitle track is too large")
    return bytes(data)


async def _read_tail(reader: asyncio.StreamReader) -> bytes:
    tail = b""
    while chunk := await reader.read(65536):
        tail = (tail + chunk)[-_STDERR_TAIL:]
    return tail


async def _reap(proc: asyncio.subprocess.Process, readers: Iterable[asyncio.Future[bytes]]) -> None:
    """Wait for a killed ffmpeg. Pipes are drained first: asyncio's ``wait()`` also waits for
    them to close, and a full, unread pipe would never report its end."""
    await asyncio.gather(*readers, return_exceptions=True)
    for stream in (proc.stdout, proc.stderr):
        while stream is not None and await stream.read(65536):
            pass
    await proc.wait()


async def _run_extract(argv: list[str], source: Path, timeout_s: float) -> bytes:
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
        raise FfmpegNotFoundError("ffmpeg was not found. Install ffmpeg.", tool="ffmpeg") from None
    except OSError:
        raise SubtitleExtractError("ffmpeg could not be started") from None
    winjob.adopt(proc.pid)
    if proc.stdout is None or proc.stderr is None:  # cannot happen with PIPE; narrows the type
        _kill_group(proc)
        raise SubtitleExtractError("ffmpeg could not be started")
    readers = (
        asyncio.ensure_future(_read_limited_stream(proc.stdout, MAX_BYTES)),
        asyncio.ensure_future(_read_tail(proc.stderr)),
    )
    try:
        async with asyncio.timeout(timeout_s):
            stdout, stderr = await asyncio.gather(*readers)
            await proc.wait()
    except TimeoutError:
        raise SubtitleExtractTimeoutError("subtitle extraction timed out") from None
    finally:
        for reader in readers:
            reader.cancel()
        _kill_group(proc)
        await asyncio.shield(_reap(proc, readers))
    if proc.returncode != 0:
        tail = stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        log.warning(
            "subtitle extraction failed for %s (exit code %s)", source.name, proc.returncode
        )
        log.debug("ffmpeg error output: %s", " | ".join(tail))
        raise SubtitleExtractError("ffmpeg could not extract the subtitle track")
    return stdout


async def _parse_extracted(stream: SubtitleStream, data: bytes) -> str:
    text = data.decode("utf-8", "replace")  # ffmpeg always writes UTF-8
    if stream.codec.lower() in _ASS_CODECS:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, to_webvtt, text)
    if not text.startswith("WEBVTT") or "-->" not in text:
        raise SubtitleParseError("subtitle track has no cues")
    return text


async def extract_embedded(
    source: Path,
    stream: SubtitleStream,
    *,
    ffmpeg: str = "ffmpeg",
    timeout_s: float = EXTRACT_TIMEOUT_S,
) -> str:
    """WebVTT text of the embedded text ``stream`` of ``source``. Safe to cancel.

    Raises :class:`SubtitleUnsupportedError` (bitmap track), :class:`SubtitleExtractError`,
    :class:`SubtitleExtractTimeoutError`, :class:`SubtitleTooLargeError`,
    :class:`SubtitleParseError` (no cues) or :class:`FfmpegNotFoundError`.
    """
    argv = extract_command(ffmpeg, source, stream)
    data = await _run_extract(argv, source, timeout_s)
    return await _parse_extracted(stream, data)


def _is_sparse_head_stream(stream: SubtitleStream) -> bool:
    """Forced tracks often have no cue inside the head window, which would make ffmpeg scan the
    whole file waiting for a packet past ``-to``."""
    return stream.forced or (stream.title is not None and "forced" in stream.title.lower())


async def _run_batch_extract(
    source: Path,
    streams: Sequence[SubtitleStream],
    *,
    work_dir: Path,
    prefix: str,
    ffmpeg: str,
    timeout_s: float,
    start_s: float | None = None,
    end_s: float | None = None,
) -> dict[int, str | ChromecastPlaylistError]:
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, paths.ensure_dir, work_dir)
        tmp_dir = Path(
            await loop.run_in_executor(None, lambda: tempfile.mkdtemp(dir=work_dir, prefix=prefix))
        )
    except OSError:
        raise SubtitleCacheError("converted subtitle cannot be cached") from None
    try:
        results: dict[int, str | ChromecastPlaylistError] = {}
        for pos in range(0, len(streams), MAX_BATCH_STREAMS):
            chunk = streams[pos : pos + MAX_BATCH_STREAMS]
            outputs = [
                (s, tmp_dir / f"{s.index}.{'ass' if s.codec.lower() in _ASS_CODECS else 'vtt'}")
                for s in chunk
            ]
            argv = extract_batch_command(ffmpeg, source, outputs, start_s=start_s, end_s=end_s)
            await _run_extract(argv, source, timeout_s)
            for stream, out_path in outputs:
                try:
                    data = await loop.run_in_executor(None, _read_limited, out_path)
                    results[stream.index] = await _parse_extracted(stream, data)
                except ChromecastPlaylistError as exc:
                    results[stream.index] = exc
        return results
    finally:
        await asyncio.shield(loop.run_in_executor(None, shutil.rmtree, tmp_dir, True))


async def extract_embedded_batch(
    source: Path,
    streams: Sequence[SubtitleStream],
    *,
    work_dir: Path,
    ffmpeg: str = "ffmpeg",
    timeout_s: float = EXTRACT_TIMEOUT_S,
) -> dict[int, str | ChromecastPlaylistError]:
    """Extract multiple embedded text streams of ``source`` in one ffmpeg pass.

    Returns ``stream.index -> WebVTT`` (or a per-stream :class:`ChromecastPlaylistError` such as
    :class:`SubtitleParseError` when one track is empty while sibling tracks succeed). Process-level
    failures (:class:`SubtitleExtractError`, :class:`SubtitleExtractTimeoutError`,
    :class:`FfmpegNotFoundError`) and invalid inputs (:class:`SubtitleUnsupportedError`) raise.
    """
    unique = _unique_text_streams(streams, allow_bitmap=False)
    if not unique:
        raise SubtitleUnsupportedError("no subtitle streams to extract")
    return await _run_batch_extract(
        source, unique, work_dir=work_dir, prefix=".extract-", ffmpeg=ffmpeg, timeout_s=timeout_s
    )


async def extract_embedded_window(
    source: Path,
    streams: Sequence[SubtitleStream],
    *,
    start_s: float,
    end_s: float,
    work_dir: Path,
    ffmpeg: str = "ffmpeg",
    timeout_s: float = EXTRACT_TIMEOUT_S,
) -> dict[int, str]:
    """Extract a bounded ``[start_s, end_s]`` WebVTT window of multiple embedded text streams.

    Forced tracks are skipped in the blocking head pass and receive :data:`EMPTY_VTT` until full
    extraction finishes, so sparse late-cue Forced tracks never force ffmpeg to scan the whole
    file. Tracks with no cues or per-stream read/parse errors inside the window also receive
    :data:`EMPTY_VTT` rather than aborting sibling streams. Preserves rebased media timestamps via
    ``-copyts -start_at_zero``.
    """
    unique = _unique_text_streams(streams, allow_bitmap=True)
    if not unique:
        return {}
    results: dict[int, str] = {s.index: EMPTY_VTT for s in unique}
    # shortcut: skips forced tracks (forced flag or "forced" title) in the head pass; an unflagged
    # sparse track with no cue before end_s still scans to its first cue; add a continuous clock
    # stop if such files appear in the wild.
    mapped = [s for s in unique if not _is_sparse_head_stream(s)]
    if not mapped:
        return results
    raw = await _run_batch_extract(
        source,
        mapped,
        work_dir=work_dir,
        prefix=".window-",
        ffmpeg=ffmpeg,
        timeout_s=timeout_s,
        start_s=start_s,
        end_s=end_s,
    )
    for index, result in raw.items():
        if isinstance(result, str):
            results[index] = result
        elif not isinstance(result, SubtitleParseError):
            log.debug("head-window subtitle stream %d skipped: %s", index, result.code)
    return results


def _unique_text_streams(
    streams: Iterable[SubtitleStream], *, allow_bitmap: bool
) -> list[SubtitleStream]:
    unique: list[SubtitleStream] = []
    seen: set[int] = set()
    for stream in streams:
        if stream.burn_in_only:
            if allow_bitmap:
                continue
            raise SubtitleUnsupportedError("bitmap subtitles need burn-in")
        if stream.index < 0:
            raise SubtitleUnsupportedError("subtitle stream index is invalid")
        if stream.index not in seen:
            seen.add(stream.index)
            unique.append(stream)
    return unique


def embedded_track_key(stream: SubtitleStream) -> str:
    """Track key of an embedded stream; the media fingerprint already pins the file content."""
    return f"emb:{stream.index}:{stream.codec.lower()}"


class EmbeddedSubtitleWorker:
    """Extracts embedded text tracks in the background and caches the WebVTT.

    Lives on the actor loop. At most ``max_jobs`` ffmpeg processes run at once; a second request
    for a track already being extracted waits for the same job. When given all embedded text
    streams of a file (``prepare_batch`` or ``get(..., batch=...)``), uncached tracks are
    extracted together in one single-pass ffmpeg run so large multi-track files are read once.
    A failed job is forgotten, so a later :meth:`get` tries again.
    """

    def __init__(
        self,
        cache: SubtitleCache,
        *,
        ffmpeg: str = "ffmpeg",
        max_jobs: int = 1,
        timeout_s: float = EXTRACT_TIMEOUT_S,
    ) -> None:
        self.cache = cache
        self._ffmpeg = ffmpeg
        self._timeout_s = timeout_s
        self._slots = asyncio.Semaphore(max_jobs)
        self._jobs: dict[Path, asyncio.Task[Path]] = {}
        self._job_owners: dict[Path, tuple[str, Path]] = {}
        self._batches: dict[asyncio.Task[None], tuple[str, Path]] = {}
        self._batch_failed: set[tuple[str, Path]] = set()
        self._idle = asyncio.Event()
        self._idle.set()

    async def wait_idle(self) -> None:
        """Wait until no embedded subtitle extraction job is running."""
        await self._idle.wait()

    async def uncached(
        self, fingerprint: str, streams: Iterable[SubtitleStream]
    ) -> list[SubtitleStream]:
        """Text streams in ``streams`` that do not yet have a cached WebVTT on disk."""
        unique = _unique_text_streams(streams, allow_bitmap=True)
        if not unique:
            return []
        targets = [self.cache.path_for(fingerprint, embedded_track_key(s)) for s in unique]
        loop = asyncio.get_running_loop()
        hits = await loop.run_in_executor(None, lambda: [t.is_file() for t in targets])
        return [s for s, hit in zip(unique, hits, strict=True) if not hit]

    async def all_cached(self, fingerprint: str, streams: Iterable[SubtitleStream]) -> bool:
        """True when every text stream in ``streams`` already has a cached WebVTT on disk."""
        return not await self.uncached(fingerprint, streams)

    def has_job(self, fingerprint: str, source: Path) -> bool:
        """True when an extraction job or batch for ``(fingerprint, source)`` is running."""
        owner = (fingerprint, source)
        return any(o == owner for o in self._batches.values()) or any(
            o == owner for o in self._job_owners.values()
        )

    def prefetch(self, fingerprint: str, source: Path, streams: Iterable[SubtitleStream]) -> None:
        """Start extracting every text track of ``source`` (bitmap tracks are skipped)."""
        for stream in streams:
            if not stream.burn_in_only:
                self._job(fingerprint, source, stream).add_done_callback(_log_prefetch_failure)

    async def prepare_batch(
        self,
        fingerprint: str,
        source: Path,
        streams: Iterable[SubtitleStream],
        *,
        active: SubtitleStream | None = None,
    ) -> None:
        """Extract every uncached text track of ``source`` and wait until the cache is populated.

        Joins any in-flight batch for the same file instead of starting a second ffmpeg pass.
        Per-stream or extraction errors are logged and never raised, so broken subtitle tracks
        never prevent playback; if a batch fails with :class:`SubtitleExtractError` and ``active``
        is a text track, retries ``active`` alone. Cancelling the caller leaves a shared batch
        running (use :meth:`cancel_other` to preempt another file or stop extraction).
        """
        unique = _unique_text_streams(streams, allow_bitmap=True)
        if not unique or await self.all_cached(fingerprint, unique):
            return
        owner = (fingerprint, source)
        was_batch_failed = owner in self._batch_failed
        jobs: list[asyncio.Task[Path]] = []
        if was_batch_failed:
            if active is None or active.burn_in_only:
                return
            jobs = [self._job(fingerprint, source, active)]
        elif len(unique) == 1:
            jobs = [self._job(fingerprint, source, unique[0])]
        else:
            for start in range(0, len(unique), MAX_BATCH_STREAMS):
                chunk = unique[start : start + MAX_BATCH_STREAMS]
                self._ensure_batch(fingerprint, source, chunk)
                for stream in chunk:
                    target = self.cache.path_for(fingerprint, embedded_track_key(stream))
                    job = self._jobs.get(target)
                    if job is not None:
                        jobs.append(job)
        if not jobs:
            return
        for job in jobs:
            job.add_done_callback(_consume_exception)
        results = await asyncio.gather(*(asyncio.shield(j) for j in jobs), return_exceptions=True)
        if not was_batch_failed and owner in self._batch_failed:
            if active is not None and not active.burn_in_only:
                try:
                    await asyncio.shield(self._job(fingerprint, source, active))
                except ChromecastPlaylistError as exc:
                    log.warning("subtitle preparation failed: %s", exc.code)
                except Exception as exc:
                    log.warning("subtitle preparation failed: %s", type(exc).__name__)
            return
        seen_codes: set[str] = set()
        for result in results:
            if isinstance(result, ChromecastPlaylistError):
                if result.code not in seen_codes:
                    seen_codes.add(result.code)
                    log.warning("subtitle preparation failed: %s", result.code)
            elif isinstance(result, Exception):
                log.warning("subtitle preparation failed: %s", type(result).__name__)

    async def get(
        self,
        fingerprint: str,
        source: Path,
        stream: SubtitleStream,
        *,
        batch: Sequence[SubtitleStream] | None = None,
    ) -> Path:
        """Path of the cached WebVTT for ``stream``; extracts it if needed (raises like
        :func:`extract_embedded`). Cancelling the caller does not cancel a shared job."""
        if stream.burn_in_only:
            raise SubtitleUnsupportedError("bitmap subtitles need burn-in")
        target = self.cache.path_for(fingerprint, embedded_track_key(stream))
        job = self._jobs.get(target)
        if job is not None:
            return await self._await_with_fallback(job, fingerprint, source, stream)
        loop = asyncio.get_running_loop()
        if await loop.run_in_executor(None, target.is_file):
            return target
        job = self._jobs.get(target)
        if job is not None:
            return await self._await_with_fallback(job, fingerprint, source, stream)
        chunk = self._batch_chunk(fingerprint, source, stream, batch)
        if len(chunk) > 1:
            self._ensure_batch(fingerprint, source, chunk)
            job = self._jobs[target]
            return await self._await_with_fallback(job, fingerprint, source, stream)
        return await asyncio.shield(self._job(fingerprint, source, stream))

    async def _await_with_fallback(
        self, job: asyncio.Task[Path], fingerprint: str, source: Path, stream: SubtitleStream
    ) -> Path:
        """Await ``job``; if a shared batch failed on a sibling stream, retry ``stream`` alone."""
        was_batch_failed = (fingerprint, source) in self._batch_failed
        try:
            return await asyncio.shield(job)
        except SubtitleExtractError:
            if not was_batch_failed and (fingerprint, source) in self._batch_failed:
                return await asyncio.shield(self._job(fingerprint, source, stream))
            raise

    def _batch_chunk(
        self,
        fingerprint: str,
        source: Path,
        stream: SubtitleStream,
        batch: Sequence[SubtitleStream] | None,
    ) -> list[SubtitleStream]:
        if not batch or (fingerprint, source) in self._batch_failed:
            return [stream]
        unique = _unique_text_streams(batch, allow_bitmap=True)
        if all(s.index != stream.index for s in unique):
            unique.insert(0, stream)
        if len(unique) <= MAX_BATCH_STREAMS:
            return unique
        pos = next(i for i, s in enumerate(unique) if s.index == stream.index)
        start = (pos // MAX_BATCH_STREAMS) * MAX_BATCH_STREAMS
        return unique[start : start + MAX_BATCH_STREAMS]

    async def cancel_other(self, keep: tuple[str, Path] | None = None) -> None:
        """Cancel running jobs that do not belong to ``keep`` (None: cancel every job)."""
        tasks: list[asyncio.Task[object]] = [
            *(runner for runner, owner in self._batches.items() if owner != keep),
            *(job for target, job in self._jobs.items() if self._job_owners.get(target) != keep),
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._update_idle()

    async def close(self) -> None:
        """Cancel every running job and wait for its ffmpeg to be gone."""
        await self.cancel_other(None)
        self._batch_failed.clear()

    def _update_idle(self) -> None:
        if self._jobs or self._batches:
            self._idle.clear()
        else:
            self._idle.set()

    def _job(self, fingerprint: str, source: Path, stream: SubtitleStream) -> asyncio.Task[Path]:
        target = self.cache.path_for(fingerprint, embedded_track_key(stream))
        job = self._jobs.get(target)
        if job is None:
            job = asyncio.create_task(self._extract(fingerprint, source, stream, target))
            self._jobs[target] = job
            self._job_owners[target] = (fingerprint, source)
            self._update_idle()
            job.add_done_callback(lambda done: self._forget(target, done))
            job.add_done_callback(_consume_exception)
        return job

    def _ensure_batch(
        self, fingerprint: str, source: Path, streams: Sequence[SubtitleStream]
    ) -> list[asyncio.Task[Path]]:
        loop = asyncio.get_running_loop()
        owner = (fingerprint, source)
        pending: list[tuple[SubtitleStream, Path, asyncio.Future[Path]]] = []
        created: list[asyncio.Task[Path]] = []
        for stream in streams:
            target = self.cache.path_for(fingerprint, embedded_track_key(stream))
            if target in self._jobs:
                continue
            future: asyncio.Future[Path] = loop.create_future()
            job = asyncio.create_task(_wait_future(future))
            self._jobs[target] = job
            self._job_owners[target] = owner
            job.add_done_callback(functools.partial(self._forget, target))
            job.add_done_callback(_consume_exception)
            pending.append((stream, target, future))
            created.append(job)
        if pending:
            runner = asyncio.create_task(self._run_batch(fingerprint, source, pending))
            self._batches[runner] = owner
            self._update_idle()
            runner.add_done_callback(self._forget_batch)
        return created

    def _forget(self, target: Path, job: asyncio.Task[Path]) -> None:
        if self._jobs.get(target) is job:
            del self._jobs[target]
            self._job_owners.pop(target, None)
        self._update_idle()

    def _forget_batch(self, runner: asyncio.Task[None]) -> None:
        self._batches.pop(runner, None)
        self._update_idle()

    async def _run_batch(
        self,
        fingerprint: str,
        source: Path,
        pending: list[tuple[SubtitleStream, Path, asyncio.Future[Path]]],
    ) -> None:
        loop = asyncio.get_running_loop()
        try:
            async with self._slots:
                existing = await loop.run_in_executor(
                    None, lambda: [t.is_file() for _, t, _ in pending]
                )
                missing: list[tuple[SubtitleStream, Path, asyncio.Future[Path]]] = []
                for item, hit in zip(pending, existing, strict=True):
                    _, target, future = item
                    if hit:
                        if not future.done():
                            future.set_result(target)
                    else:
                        missing.append(item)
                if not missing:
                    return
                if len(missing) == 1:
                    stream, _, future = missing[0]
                    vtt = await extract_embedded(
                        source, stream, ffmpeg=self._ffmpeg, timeout_s=self._timeout_s
                    )
                    path = await loop.run_in_executor(
                        None, self.cache.store, fingerprint, embedded_track_key(stream), vtt
                    )
                    log.info(
                        "extracted subtitle stream %s of %s to WebVTT", stream.index, source.name
                    )
                    if not future.done():
                        future.set_result(path)
                    return
                try:
                    results = await extract_embedded_batch(
                        source,
                        [s for s, _, _ in missing],
                        work_dir=self.cache.root,
                        ffmpeg=self._ffmpeg,
                        timeout_s=self._timeout_s,
                    )
                except SubtitleExtractError:
                    self._batch_failed.add((fingerprint, source))
                    raise
                extracted = 0
                for stream, _, future in missing:
                    if future.done():
                        continue
                    result = results[stream.index]
                    if isinstance(result, ChromecastPlaylistError):
                        future.set_exception(result)
                        continue
                    try:
                        path = await loop.run_in_executor(
                            None, self.cache.store, fingerprint, embedded_track_key(stream), result
                        )
                    except Exception as exc:
                        future.set_exception(exc)
                    else:
                        extracted += 1
                        future.set_result(path)
                if extracted:
                    log.info(
                        "extracted %d subtitle streams of %s to WebVTT", extracted, source.name
                    )
        except asyncio.CancelledError:
            for _, _, future in pending:
                if not future.done():
                    future.cancel()
            raise
        except Exception as exc:
            for _, _, future in pending:
                if not future.done():
                    future.set_exception(exc)
        finally:
            for _, _, future in pending:
                if not future.done():
                    future.cancel()

    async def _extract(
        self, fingerprint: str, source: Path, stream: SubtitleStream, target: Path
    ) -> Path:
        loop = asyncio.get_running_loop()
        if await loop.run_in_executor(None, target.is_file):
            return target
        async with self._slots:
            vtt = await extract_embedded(
                source, stream, ffmpeg=self._ffmpeg, timeout_s=self._timeout_s
            )
        key = embedded_track_key(stream)
        path = await loop.run_in_executor(None, self.cache.store, fingerprint, key, vtt)
        log.info("extracted subtitle stream %s of %s to WebVTT", stream.index, source.name)
        return path


async def _wait_future(future: asyncio.Future[Path]) -> Path:
    return await future


def _consume_exception(job: asyncio.Task[Path]) -> None:
    if not job.cancelled():
        job.exception()


def _log_prefetch_failure(job: asyncio.Task[Path]) -> None:
    if job.cancelled():
        return
    error = job.exception()
    if isinstance(error, ChromecastPlaylistError):
        log.warning("background subtitle extraction failed: %s", error.code)
    elif error is not None:
        log.warning("background subtitle extraction failed: %s", type(error).__name__)
