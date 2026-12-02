"""Cheap, stable identity of a media file, used as the key for resume positions.

A fingerprint is ``"1:<size>:<digest>:<duration ms>"``:

- ``size``: the file size in bytes;
- ``digest``: BLAKE2b (16 bytes, hex) of the first 1 MiB and the last 1 MiB, or of the whole file
  when it is at most 2 MiB (so the two windows never overlap and a small file is hashed exactly
  once, byte for byte);
- ``duration ms``: the probed duration in whole milliseconds, ``-`` when unknown.

The windows are domain-separated (a length prefix per window), so moving bytes between the head
and the tail changes the digest. Renaming or moving a file keeps its fingerprint, which is the
point. Reading ends are enough in practice: re-encoded or truncated files change size or ends.

Hashing reads at most 2 MiB, but it is blocking file I/O: call :meth:`Fingerprinter.compute` from an
executor, or use :meth:`Fingerprinter.compute_async`. A ``(path, size, mtime_ns)`` memo skips the
read for an unchanged file; the memo holds the content digest only, so a different duration still
gives a different fingerprint.
"""

import asyncio
import hashlib
import math
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import BinaryIO

from chromecastplaylist.core.errors import MediaNotFoundError, MediaReadError

WINDOW = 1024 * 1024
"""Bytes hashed from each end of the file."""

DIGEST_SIZE = 16
MAX_DURATION_S = 1e12
"""Durations above this (about 31,000 years) are clamped, so the arithmetic cannot overflow."""
MEMO_LIMIT = 4096
VERSION = "1"

_MemoKey = tuple[str, int, int]


def format_fingerprint(size: int, digest: str, duration: float | None) -> str:
    """Compose the fingerprint string."""
    if duration is None or not math.isfinite(duration) or duration < 0:
        millis = "-"
    else:
        millis = str(round(min(duration, MAX_DURATION_S) * 1000))
    return f"{VERSION}:{size}:{digest}:{millis}"


def content_digest(path: Path) -> tuple[int, str]:
    """``(size, digest)`` of ``path``, reading only its first and last :data:`WINDOW` bytes.

    The size is taken from the open file, so the digest and the size always describe the same
    bytes even if the file is being replaced. Raises
    :class:`~chromecastplaylist.core.errors.MediaNotFoundError` or
    :class:`~chromecastplaylist.core.errors.MediaReadError`.
    """
    try:
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            return size, _digest_open_file(handle, size)
    except FileNotFoundError:
        raise MediaNotFoundError("media file not found") from None
    except OSError:
        raise MediaReadError("media file cannot be read") from None


def _digest_open_file(handle: BinaryIO, size: int) -> str:
    hasher = hashlib.blake2b(digest_size=DIGEST_SIZE)
    if size <= 2 * WINDOW:
        head = _read_exactly(handle, 0, size)
        hasher.update(len(head).to_bytes(8, "big"))
        hasher.update(head)
        return hasher.hexdigest()
    for offset in (0, size - WINDOW):
        window = _read_exactly(handle, offset, WINDOW)
        hasher.update(len(window).to_bytes(8, "big"))
        hasher.update(window)
    return hasher.hexdigest()


def _read_exactly(handle: BinaryIO, offset: int, length: int) -> bytes:
    """Read ``length`` bytes at ``offset``; shorter only if the file shrank under us."""
    handle.seek(offset)
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = handle.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class Fingerprinter:
    """Computes fingerprints and remembers the digest of unchanged files.

    Thread-safe: ``compute`` may run in several executor threads. The memo is bounded
    (:data:`MEMO_LIMIT` entries, least recently used first out).
    """

    def __init__(self, memo_limit: int = MEMO_LIMIT) -> None:
        self._limit = max(1, memo_limit)
        self._memo: OrderedDict[_MemoKey, str] = OrderedDict()
        self._lock = threading.Lock()
        self.reads = 0
        """How many times file content was read (not memo hits); for tests and diagnostics."""

    def compute(self, path: Path, duration: float | None = None) -> str:
        """The fingerprint of ``path``. Blocking: run it in an executor."""
        try:
            before = path.stat()
        except FileNotFoundError:
            raise MediaNotFoundError("media file not found") from None
        except OSError:
            raise MediaReadError("media file cannot be read") from None
        key = (str(path), before.st_size, before.st_mtime_ns)
        with self._lock:
            digest = self._memo.get(key)
            if digest is not None:
                self._memo.move_to_end(key)
        if digest is None:
            size, digest = content_digest(path)
            self.reads += 1
            try:
                after = path.stat()
            except OSError:
                return format_fingerprint(size, digest, duration)
            if size == before.st_size and after.st_mtime_ns == before.st_mtime_ns:
                with self._lock:
                    self._memo[key] = digest
                    while len(self._memo) > self._limit:
                        self._memo.popitem(last=False)
            return format_fingerprint(size, digest, duration)
        return format_fingerprint(before.st_size, digest, duration)

    async def compute_async(self, path: Path, duration: float | None = None) -> str:
        """:meth:`compute` on the default executor, for use from the actor loop."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.compute, path, duration)

    def forget(self, path: Path | None = None) -> None:
        """Drop the memo for ``path`` (or everything)."""
        with self._lock:
            if path is None:
                self._memo.clear()
                return
            text = str(path)
            for key in [k for k in self._memo if k[0] == text]:
                del self._memo[key]
