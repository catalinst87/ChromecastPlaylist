"""Seek-bar preview sprites: generation, cache and frame lookup (M8.2.1).

Spec: ``docs/design/seek-preview-m8.2.md`` section 2. One ffmpeg run decodes keyframes only
(``-skip_frame nokey``), takes one frame every ``interval_s`` seconds, letterboxes it into a
160 x 90 cell and tiles 10 x 10 cells into one JPEG sheet. At most 400 frames (4 sheets) a file.

Cache: ``cache_dir()/thumbnails/<key>/`` holds ``sheet-000.jpg ...`` and ``manifest.json``; the key
is blake2b-128 of the file's fingerprint, so it names the content and holds no path. A sprite is
written into ``<key>.partial/`` and renamed when complete, so a folder without the suffix is always
whole. Leftover ``.partial`` folders are removed by :func:`sweep_partials`. The cache is held
under :data:`CACHE_CAP_BYTES` by deleting the least recently used sprites (manifest mtime, touched
on every hit).

The exact frame count comes from ffmpeg's ``-progress`` ``frame=`` of a ``null`` output that gets
the same frames as the tiles (``split``): the count cannot be computed beforehand, because the
frame at ``i * interval_s`` is the nearest earlier keyframe and the last one depends on the GOP.

Blocking helpers (``lookup``, ``sweep_partials``, ``prune``, :func:`sheet_path`) touch the disk:
the core runs them in an executor.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import time
from pathlib import Path

from chromecastplaylist.core import paths
from chromecastplaylist.core.errors import TranscodeError
from chromecastplaylist.core.events import THUMB_KEY, ThumbnailInfo, ThumbnailStatus
from chromecastplaylist.core.transcode import TranscodeJob

log = logging.getLogger(__name__)

COLUMNS = 10
ROWS = 10
PER_SHEET = COLUMNS * ROWS
FRAME_WIDTH = 160
FRAME_HEIGHT = 90
MAX_FRAMES = 400
MIN_INTERVAL_S = 2
MIN_DURATION_S = 1.0
MAX_SHEETS = 999  # the sheet route's ``n`` has at most 3 digits
CACHE_CAP_BYTES = 200 * 1024 * 1024
TIMEOUT_S = 600.0
NICENESS = 19
MANIFEST = "manifest.json"
MANIFEST_VERSION = 1
PARTIAL = ".partial"
SUBDIR = "thumbnails"


def thumbnails_dir() -> Path:
    """Where sprites are cached (not created here)."""
    return paths.cache_dir() / SUBDIR


def thumb_key(fingerprint: str) -> str:
    """The opaque cache key of a file: 32 lower-case hex digits."""
    return hashlib.blake2b(fingerprint.encode("utf-8"), digest_size=16).hexdigest()


def interval_for(duration_s: float) -> int:
    """Whole seconds between frames: at most :data:`MAX_FRAMES` frames, at least 2 s apart."""
    return max(MIN_INTERVAL_S, math.ceil(duration_s / MAX_FRAMES))


def frame_rect(info: ThumbnailInfo, t: float) -> tuple[int, int, int] | None:
    """``(sheet, x, y)`` of the frame for media time ``t`` (spec 2.1); None: no frame to show.
    Rounds half up like the web page's ``Math.round``."""
    if info.status is not ThumbnailStatus.READY or info.count <= 0 or info.interval_s <= 0:
        return None
    if not math.isfinite(t):
        return None
    i = min(max(math.floor(t / info.interval_s + 0.5), 0), info.count - 1)
    per = info.columns * info.rows
    cell = i % per
    x = (cell % info.columns) * info.frame_width
    return i // per, x, (cell // info.columns) * info.frame_height


def sheet_name(n: int) -> str:
    return f"sheet-{n:03d}.jpg"


def sheet_path(key: str, n: int, root: Path | None = None) -> Path | None:
    """The file of sheet ``n`` of sprite ``key``; None for a malformed key or ``n``, or a missing
    file. Never builds a path from anything but the checked key and number."""
    if not isinstance(key, str) or not THUMB_KEY.fullmatch(key):
        return None
    if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= MAX_SHEETS:
        return None
    path = (root or thumbnails_dir()) / key / sheet_name(n)
    return path if path.is_file() else None


def build_command(
    ffmpeg: str, source: Path, stream_index: int, interval_s: int, out_dir: Path
) -> list[str]:
    """The sprite command (spec 2.3): keyframes only, one thread; output 0 is a ``null`` copy of
    the frames so ``-progress`` counts them, output 1 the tiled sheets."""
    chain = (
        f"[0:{stream_index}]fps=1/{interval_s},"
        f"scale={FRAME_WIDTH}:{FRAME_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={FRAME_WIDTH}:{FRAME_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,"
        f"format=yuvj420p,split[count][cells];[cells]tile={COLUMNS}x{ROWS}[sheets]"
    )
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
        "-skip_frame",
        "nokey",
        "-threads",
        "1",
        "-i",
        paths.tool_arg(source),
        "-filter_complex",
        chain,
        "-map",
        "[count]",
        "-fps_mode",
        "passthrough",
        "-f",
        "null",
        "-",
        "-map",
        "[sheets]",
        "-fps_mode",
        "passthrough",
        "-q:v",
        "5",
        "-threads",
        "1",
        "-start_number",
        "0",
        str(out_dir / "sheet-%03d.jpg"),
    ]


def _info(item_id: str, key: str, interval_s: float, count: int, sheets: int) -> ThumbnailInfo:
    return ThumbnailInfo(
        item_id, ThumbnailStatus.READY, key, float(interval_s), count, sheets=sheets
    )


def lookup(key: str, item_id: str, root: Path) -> ThumbnailInfo | None:
    """The cached sprite ``key`` as ``ready`` (its manifest mtime touched for the LRU), or None
    when it is missing, incomplete or unreadable."""
    if not THUMB_KEY.fullmatch(key):
        return None
    folder = root / key
    manifest = folder / MANIFEST
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        interval, count, sheets = data["interval_s"], data["count"], data["sheets"]
        valid = (
            data.get("version") == MANIFEST_VERSION
            and isinstance(interval, int | float)
            and not isinstance(interval, bool)
            and interval > 0
            and type(count) is int
            and type(sheets) is int
            and 0 < count <= sheets * PER_SHEET
            and 0 < sheets <= MAX_SHEETS
            and all((folder / sheet_name(n)).is_file() for n in range(sheets))
        )
        if not valid:
            return None
        os.utime(manifest)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return _info(item_id, key, interval, count, sheets)


def sweep_partials(root: Path) -> int:
    """Delete leftover ``.partial`` folders of runs that did not finish; return the count."""
    removed = 0
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    for entry in entries:
        if entry.name.endswith(PARTIAL) and entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)
            removed += 1
    return removed


def _folder_size(folder: Path) -> int:
    total = 0
    with contextlib.suppress(OSError):
        for entry in os.scandir(folder):
            with contextlib.suppress(OSError):
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    return total


def _last_used(folder: Path) -> float:
    try:
        return (folder / MANIFEST).stat().st_mtime
    except OSError:
        return 0.0


def prune(root: Path, cap: int = CACHE_CAP_BYTES, keep: str | None = None) -> int:
    """Delete the least recently used sprites until the cache is at most ``cap`` bytes; ``keep``
    is never deleted. Returns the number deleted."""
    try:
        folders = [
            Path(e.path)
            for e in os.scandir(root)
            if THUMB_KEY.fullmatch(e.name) and e.is_dir(follow_symlinks=False)
        ]
    except OSError:
        return 0
    sizes = {f: _folder_size(f) for f in folders}
    total = sum(sizes.values())
    removed = 0
    for folder in sorted(folders, key=_last_used):
        if total <= cap:
            break
        if folder.name == keep:
            continue
        shutil.rmtree(folder, ignore_errors=True)
        total -= sizes[folder]
        removed += 1
    return removed


def _fresh(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    paths.ensure_dir(folder)


def _complete(
    root: Path, key: str, partial: Path, interval_s: int, count: int | None
) -> tuple[int, int]:
    """Check the sheets, write the manifest, rename the folder, prune. ``(count, sheets)``."""
    sheets = sum(1 for n in range(MAX_SHEETS + 1) if (partial / sheet_name(n)).is_file())
    if not count or sheets != math.ceil(count / PER_SHEET):
        raise TranscodeError("the sprite sheets do not match the frame count")
    manifest = {
        "version": MANIFEST_VERSION,
        "interval_s": interval_s,
        "count": count,
        "columns": COLUMNS,
        "rows": ROWS,
        "frame_width": FRAME_WIDTH,
        "frame_height": FRAME_HEIGHT,
        "sheets": sheets,
    }
    (partial / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    final = root / key
    shutil.rmtree(final, ignore_errors=True)
    partial.rename(final)
    prune(root, keep=key)
    return count, sheets


def _lower_priority(pid: int | None) -> None:
    """nice 19 for the running ffmpeg where the platform has it (Linux and other POSIX)."""
    if pid is None or not hasattr(os, "setpriority"):
        return
    with contextlib.suppress(OSError):
        os.setpriority(os.PRIO_PROCESS, pid, NICENESS)


async def generate(
    ffmpeg: str,
    source: Path,
    stream_index: int,
    duration_s: float,
    key: str,
    item_id: str,
    root: Path,
    *,
    timeout_s: float = TIMEOUT_S,
) -> ThumbnailInfo:
    """Make sprite ``key`` of ``source`` and return it as ``ready``. Raises a
    ``ChromecastPlaylistError`` (or ``TimeoutError``) on failure; cancelling stops ffmpeg's
    process group. Either way no ``.partial`` folder and no process is left."""
    interval = interval_for(duration_s)
    partial = root / (key + PARTIAL)
    started = time.monotonic()
    log.info("thumbnails: start %s interval=%ds", source.name, interval)
    await asyncio.to_thread(_fresh, partial)
    job = TranscodeJob(
        build_command(ffmpeg, source, stream_index, interval, partial), partial / sheet_name(0)
    )
    try:
        await job.start()
        _lower_priority(job.pid)
        await asyncio.wait_for(job.wait(), timeout_s)
        frames = job.progress.frame if job.progress is not None else None
        count, sheets = await asyncio.to_thread(_complete, root, key, partial, interval, frames)
    except BaseException:
        await asyncio.shield(job.stop())
        await asyncio.shield(asyncio.to_thread(shutil.rmtree, partial, True))
        raise
    log.info(
        "thumbnails: ready %s frames=%d in %.1fs", source.name, count, time.monotonic() - started
    )
    return _info(item_id, key, interval, count, sheets)
