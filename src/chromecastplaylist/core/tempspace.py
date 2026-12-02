"""Per-instance temporary directory for transcode outputs, with a size cap and a start-up sweep.

Single-instance protection (decision 2026-11-16, M2.2): every running process owns its own
sub-directory ``<temp_dir>/inst-<random>/`` and holds an exclusive ``flock`` on ``.lock`` inside it.
The kernel drops the lock when the process dies, however it dies, so :meth:`TempSpace.sweep` can
tell a dead instance's directory (lock free) from a live one (lock held) without pid files or
pid-reuse races. A second instance therefore never deletes or evicts files of the first one.

Outputs are *pinned* while in use (a running job, the file being served); the cap evicts only
unpinned files, oldest first. Blocking: call from an executor, never from the actor loop.
Windows has no ``flock`` here: there the sweep removes nothing (advisory platform).
File systems without ``flock`` (a Flatpak portal FUSE mount gives ``ENOSYS``, M11.18) are treated
the same way: the instance directory is made without a lock and the sweep removes nothing there.
"""

import atexit
import contextlib
import errno
import logging
import os
import shutil
import signal
import sys
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path

from chromecastplaylist.core import paths
from chromecastplaylist.core.errors import TranscodeError

if sys.platform != "win32":
    import fcntl

log = logging.getLogger(__name__)

OUTPUT_PREFIX = "job-"
"""Every output file starts with this; eviction and ``cleanup_stale`` touch nothing else."""

INSTANCE_PREFIX = "inst-"
LOCK_NAME = ".lock"
DEFAULT_TEMP_CAP_BYTES = 20 * 1024**3
"""Default for the temp-cap setting (no settings store exists yet; the controller passes it in)."""

GUARD_NAME = ".guard"
"""Root-level lock held while an instance is created and while the sweep runs, so the sweep never
sees a new directory in the moment between its creation and its lock."""

_NO_FLOCK = frozenset({errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})
"""``flock`` errnos meaning the file system cannot lock at all (not: someone holds the lock)."""


def unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("could not delete temporary file %s", path.name)


def _try_lock(fd: int) -> bool:
    if sys.platform == "win32":
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextlib.contextmanager
def _guard(root: Path) -> Iterator[bool]:
    """Hold the root's guard lock; yields False when the file system has no ``flock``."""
    if sys.platform == "win32":
        yield True  # Windows keeps its own advisory path (_try_lock is always False)
        return
    fd = os.open(paths.ensure_dir(root) / GUARD_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            if exc.errno not in _NO_FLOCK:
                raise
            yield False
            return
        yield True
    finally:
        os.close(fd)  # closing drops the lock


def _kill_processes_using(directory: Path) -> int:
    """SIGKILL every process whose command line names a path inside ``directory`` (Linux only).

    Finds ffmpeg children that outlived a dead instance (the in-process kill and PDEATHSIG both
    failed, or a non-Linux build). The directory name holds a random id, so a false match is not
    realistic. Returns the number of processes signalled.
    """
    proc = Path("/proc")
    if not proc.is_dir():
        return 0
    prefix = str(directory) + os.sep
    killed = 0
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if not any(a.decode("utf-8", "replace").startswith(prefix) for a in args):
            continue
        pid = int(entry.name)
        try:
            if os.getpgid(pid) == pid:  # a job we started: its own group leader
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
            killed += 1
        except (ProcessLookupError, PermissionError):
            pass
    return killed


def _create_instance(root: Path) -> tuple[Path, int | None]:
    """Make and lock a new ``inst-*`` directory in ``root``; return it and the lock's fd.

    The fd is None on a file system without ``flock`` (no lock is taken there).
    Raises TranscodeError and then leaves no half-made directory behind.
    """
    try:
        with _guard(root) as can_lock:
            directory = paths.ensure_dir(root) / f"{INSTANCE_PREFIX}{uuid.uuid4().hex}"
            directory.mkdir(mode=paths.PRIVATE_MODE)
            if not can_lock:
                log.info("temp folder: file locking is unavailable there; stale-file sweep is off")
                return directory, None
            try:
                fd = os.open(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
                if not _try_lock(fd) and sys.platform != "win32":
                    os.close(fd)
                    raise OSError("the instance lock was not taken")
            except OSError:
                shutil.rmtree(directory, ignore_errors=True)
                raise
    except OSError:
        raise TranscodeError("the temporary directory cannot be created") from None
    return directory, fd


class TempSpace:
    """One process's private temp directory. ``acquire()`` before use, ``release()`` when done."""

    def __init__(self, root: Path | None = None, *, cap_bytes: int | None = DEFAULT_TEMP_CAP_BYTES):
        """``cap_bytes``: total size the unpinned outputs may keep; None means no cap."""
        self.root = root if root is not None else paths.temp_dir()
        self.cap_bytes = cap_bytes
        self._path: Path | None = None
        self._lock_fd: int | None = None
        self._pinned: set[Path] = set()
        self._mutex = threading.Lock()

    @property
    def path(self) -> Path:
        if self._path is None:
            raise TranscodeError("the temporary directory is not acquired")
        return self._path

    def acquire(self) -> Path:
        """Create and lock this instance's directory (idempotent). Raises TranscodeError."""
        with self._mutex:
            if self._path is None:
                self._path, self._lock_fd = _create_instance(self.root)
            return self._path

    def release(self) -> None:
        """Delete this instance's directory and drop the lock (idempotent)."""
        with self._mutex:
            directory, fd = self._path, self._lock_fd
            self._path = self._lock_fd = None
            self._pinned.clear()
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
        if fd is not None:
            os.close(fd)

    def make_output(self, suffix: str) -> Path:
        """A new, pinned output path (not created); first evicts old files to fit the cap.

        Raises TranscodeError (not acquired, or the directory vanished or cannot be read).
        """
        directory = self.path
        self.enforce_cap()
        output = directory / f"{OUTPUT_PREFIX}{uuid.uuid4().hex}{suffix}"
        self._pinned.add(output)
        return output

    def unpin(self, output: Path) -> None:
        """Keep the file but let the cap evict it (the track is no longer playing). Never raises."""
        self._pinned.discard(output)
        try:
            self.enforce_cap()
        except TranscodeError:
            log.warning("temp cap: cannot read the temporary directory")

    def discard(self, output: Path) -> None:
        """Delete the file now (stop, or a finished track nobody needs)."""
        self._pinned.discard(output)
        unlink_quietly(output)

    def enforce_cap(self) -> int:
        """Delete unpinned outputs, oldest first, until the total fits the cap; return the count.

        Raises TranscodeError when the directory is not acquired, vanished or cannot be read.
        """
        if self.cap_bytes is None:
            return 0
        files: list[tuple[float, int, Path]] = []
        pinned_total = 0
        try:
            entries = list(os.scandir(self.path))
        except OSError:
            raise TranscodeError("the temporary directory cannot be read") from None
        for entry in entries:
            try:
                if not entry.name.startswith(OUTPUT_PREFIX) or not entry.is_file(
                    follow_symlinks=False
                ):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue  # removed meanwhile
            if Path(entry.path) in self._pinned:
                pinned_total += st.st_size
            else:
                files.append((st.st_mtime, st.st_size, Path(entry.path)))
        total = pinned_total + sum(size for _, size, _ in files)
        removed = 0
        for _, size, file in sorted(files):
            if total <= self.cap_bytes:
                break
            unlink_quietly(file)
            total -= size
            removed += 1
        if removed:
            log.info("temp cap: removed %d old output file(s)", removed)
        return removed

    def sweep(self) -> int:
        """Remove what dead instances left in the root; return how many entries were removed.

        Instance directories whose lock is free are stale: processes still using them (orphaned
        ffmpeg) are killed, then the directory is deleted. Directories of live instances (lock
        held) and foreign entries stay. Flat ``job-*`` files directly in the root belong to
        versions before M2.2 (nothing writes there now) and are removed.
        """
        if not self.root.is_dir():
            return 0
        try:
            with _guard(self.root) as can_lock:
                # without locks a live instance looks dead: remove nothing (as on Windows)
                return self._sweep() if can_lock else 0
        except OSError:
            return 0

    def _sweep(self) -> int:
        removed = 0
        for entry in list(os.scandir(self.root)):
            path = Path(entry.path)
            if entry.name.startswith(OUTPUT_PREFIX) and not entry.is_dir(follow_symlinks=False):
                unlink_quietly(path)
                removed += 1
            elif (
                entry.name.startswith(INSTANCE_PREFIX)
                and entry.is_dir(follow_symlinks=False)
                and path != self._path
                and self._sweep_instance(path)
            ):
                removed += 1
        if removed:
            log.info("removed %d stale temporary entr(y/ies)", removed)
        return removed

    @staticmethod
    def _sweep_instance(directory: Path) -> bool:
        try:
            fd: int | None = os.open(directory / LOCK_NAME, os.O_RDWR)
        except FileNotFoundError:
            fd = None  # created but never locked: its owner died in between
        except OSError:
            return False
        try:
            if fd is not None and not _try_lock(fd):
                return False  # a live instance
            killed = _kill_processes_using(directory)
            if killed:
                log.warning("killed %d orphaned process(es) of a dead instance", killed)
            shutil.rmtree(directory, ignore_errors=True)
            return True
        finally:
            if fd is not None:
                os.close(fd)


_process_space: TempSpace | None = None
_process_lock = threading.Lock()
_configured_root: Path | None = None
_configured_cap: int | None = DEFAULT_TEMP_CAP_BYTES


def configure(root: Path | None, cap_bytes: int | None = DEFAULT_TEMP_CAP_BYTES) -> None:
    """Set where and how big this process's temp space is (``core/tempconfig.py`` calls this).

    ``root`` None means ``paths.temp_dir()``. Takes effect at the next :func:`process_temp_space`;
    a space already in use is replaced if the root changed, else only its cap changes.
    """
    global _configured_root, _configured_cap
    with _process_lock:
        _configured_root, _configured_cap = root, cap_bytes


def process_temp_space() -> TempSpace:
    """This process's acquired :class:`TempSpace` (created on first use, released at exit).

    Follows the configured root, else ``paths.temp_dir()``: if the location changed (a new
    setting, or tests redirect it) the old space is released and a new one made.
    """
    global _process_space
    with _process_lock:
        root = _configured_root if _configured_root is not None else paths.temp_dir()
        if _process_space is not None and _process_space.root != root:
            _process_space.release()
            _process_space = None
        if _process_space is None:
            _process_space = TempSpace(root)
        _process_space.cap_bytes = _configured_cap
        _process_space.acquire()
        return _process_space


@atexit.register
def _release_process_space() -> None:
    if _process_space is not None:
        with contextlib.suppress(Exception):
            _process_space.release()
