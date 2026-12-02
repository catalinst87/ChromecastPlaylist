"""Subtitle delay (M3.4): the WebVTT is regenerated with every cue moved, then reloaded.

The Default Media Receiver has no text-track offset, so the delay is applied to the cue times:
:func:`shift_vtt` moves every cue by ``offset_ms`` (positive: later), clamps negative times to 0
and drops cues that end at or before 0. Only cue timing lines change; headers, ``NOTE``/``STYLE``
blocks, cue ids, cue settings and text are kept byte for byte. M6.16.3: the same rewrite also sets
the subtitle position, a ``line:NN%`` cue setting on every cue (any ``line:`` there is replaced).

:func:`reload_with_delay` delivers it (M3.4.3): a Gen1 reads a track once, at the LOAD, and not
again after an off/on switch (device run 2026-11-17), so a delay change is a new LOAD of the same
media URL at the current position, with the shifted track under a new track URL.
"""

import asyncio
import dataclasses
import logging
import re
import secrets
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from chromecastplaylist.core.cast_adapter import CastAdapter, LoadRequest
from chromecastplaylist.core.errors import (
    CastCommandError,
    ChromecastPlaylistError,
    InvalidDataError,
    SubtitleReadError,
    SubtitleTooLargeError,
)
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.subtitles import MAX_BYTES, SubtitleCache

log = logging.getLogger(__name__)

MAX_DELAY_MS = 600_000  # 10 min either way; more is a typo, not a subtitle out of sync

_STAMP = r"(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})"
_TIMING = re.compile(rf"^{_STAMP}[ \t]+-->[ \t]+{_STAMP}(.*)$")
_BLOCK_SEP = re.compile(r"\n{2,}")
_LINE_SETTING = re.compile(r"[ \t]+line:\S*")


def _ms(hours: str | None, minutes: str, seconds: str, millis: str) -> int:
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis)


def _stamp(ms: int) -> str:
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def check_delay(offset_ms: int, limit: int | None = MAX_DELAY_MS) -> int:
    """``offset_ms`` if it is whole milliseconds within ``limit`` either way (None: no limit)."""
    if isinstance(offset_ms, bool) or not isinstance(offset_ms, int):
        raise InvalidDataError("subtitle delay must be whole milliseconds")
    if limit is not None and abs(offset_ms) > limit:
        raise InvalidDataError("subtitle delay is out of range")
    return offset_ms


def check_line(line_percent: int | None) -> int | None:
    """``line_percent`` if it is None or a whole percentage 0-100."""
    if line_percent is not None and (
        isinstance(line_percent, bool)
        or not isinstance(line_percent, int)
        or not 0 <= line_percent <= 100
    ):
        raise InvalidDataError("subtitle position must be a whole percentage")
    return line_percent


def shift_vtt(
    vtt: str,
    offset_ms: int,
    *,
    limit: int | None = MAX_DELAY_MS,
    line_percent: int | None = None,
) -> str:
    """``vtt`` with every cue moved by ``offset_ms`` and, unless ``line_percent`` is None, placed
    at ``line:NN%``. Pure. Line ends become ``\\n``.

    ``limit``: see :func:`check_delay`; the controller lifts it to move cues by a restart offset.
    """
    check_delay(offset_ms, limit)
    check_line(line_percent)
    text = vtt.replace("\r\n", "\n").replace("\r", "\n")
    if offset_ms == 0 and line_percent is None:
        return text
    blocks = []
    for block in _BLOCK_SEP.split(text):
        lines = block.split("\n")
        # the timing line is the cue's first line, or its second after a cue id
        for i, line in enumerate(lines[:2]):
            match = _TIMING.match(line)
            if match is not None:
                start = _ms(*match.group(1, 2, 3, 4)) + offset_ms
                end = _ms(*match.group(5, 6, 7, 8)) + offset_ms
                if end <= 0:
                    break  # the whole cue is now before the start: drop it
                settings = match.group(9)
                if line_percent is not None:
                    settings = f"{_LINE_SETTING.sub('', settings)} line:{line_percent}%"
                lines[i] = f"{_stamp(max(start, 0))} --> {_stamp(end)}{settings}"
                blocks.append("\n".join(lines))
                break
        else:
            blocks.append(block)  # header, NOTE, STYLE, REGION: unchanged
    return "\n\n".join(blocks)


def shifted_file(
    cache: SubtitleCache,
    vtt_path: Path,
    offset_ms: int,
    *,
    limit: int | None = MAX_DELAY_MS,
    line_percent: int | None = None,
) -> Path:
    """A cached copy of ``vtt_path`` moved by ``offset_ms`` and placed at ``line_percent`` (see
    :func:`shift_vtt`; itself for 0 and None). Blocking."""
    if check_delay(offset_ms, limit) == 0 and check_line(line_percent) is None:
        return vtt_path
    try:
        st = vtt_path.stat()
        if not stat.S_ISREG(st.st_mode):  # a FIFO would block the read forever
            raise SubtitleReadError("subtitle path is not a regular file")
        if st.st_size > MAX_BYTES:
            raise SubtitleTooLargeError("subtitle file is too large")
        data = vtt_path.read_bytes()
    except OSError:
        raise SubtitleReadError("subtitle file cannot be read") from None
    # the source is our own UTF-8 output; the key pins its content (size, mtime) and the offset
    key = f"shift:{offset_ms}:{st.st_size}:{st.st_mtime_ns}"
    if line_percent is not None:
        key += f":line:{line_percent}"  # keys without it stay those of earlier versions
    target = cache.path_for(str(vtt_path), key)
    if target.is_file():
        return target
    vtt = shift_vtt(
        data.decode("utf-8", "replace"), offset_ms, limit=limit, line_percent=line_percent
    )
    return cache.store(str(vtt_path), key, vtt)


async def reload_with_delay(
    server: MediaServer,
    adapter: CastAdapter,
    cache: SubtitleCache,
    current: LoadRequest,
    track_id: int,
    source: Path | Callable[[], Awaitable[Path]],
    offset_ms: int,
    position: float,
) -> LoadRequest:
    """Reload ``current`` at ``position`` with track ``track_id`` moved by ``offset_ms``.

    ``source`` is the unshifted track (a path or a provider, as for ``add_subtitle``), so the
    offset is absolute, never added to an earlier one. Same media URL, track id, active tracks,
    style and autoplay; only ``start_position`` and the track URL change. The track URL gets a new
    query so the device cannot reuse its copy of the old one. Returns the request that was loaded;
    the caller makes it current and starts a new generation (the device sends IDLE for the old
    session).

    Failure: a bad offset, position, track or source raises before anything changes. If the LOAD
    raises, the track's old file is served again and the error is raised with its stable code
    (anything uncoded becomes ``cast_command_failed``); ``current`` stays valid. If the media is
    revoked meanwhile (Stop), ``invalid_data`` is raised before the LOAD, and a LOAD error or
    cancel after it propagates as is, with nothing restored.
    """
    check_delay(offset_ms)
    target = dataclasses.replace(current, start_position=position)  # checks the position
    old = server.subtitle_source(current.url, track_id)
    if old is None or track_id not in {t.track_id for t in current.tracks}:
        raise InvalidDataError("subtitle delay: the track is not part of the current media")
    base = source if isinstance(source, Path) else await source()
    loop = asyncio.get_running_loop()
    shifted = await loop.run_in_executor(None, shifted_file, cache, base, offset_ms)
    if server.subtitle_source(current.url, track_id) is None:  # revoked (Stop) while we waited
        raise InvalidDataError("subtitle delay: the media is no longer served")
    url = f"{server.add_subtitle(current.url, track_id, shifted)}?v={secrets.token_hex(4)}"
    target = dataclasses.replace(
        target,
        tracks=tuple(
            dataclasses.replace(t, url=url) if t.track_id == track_id else t for t in current.tracks
        ),
    )
    log.info("subtitle track %d delay %+d ms: reload at %.1f s", track_id, offset_ms, position)
    try:
        await adapter.load(target)
    except BaseException as exc:
        # what the device and app last agreed on; nothing to restore if the media was revoked
        if server.subtitle_source(current.url, track_id) is not None:
            server.add_subtitle(current.url, track_id, old)
        if isinstance(exc, ChromecastPlaylistError) or not isinstance(exc, Exception):
            raise  # a coded error, or a cancel
        log.warning("subtitle delay reload failed: %s", type(exc).__name__)
        raise CastCommandError("subtitle delay: the reload failed") from None
    return target
