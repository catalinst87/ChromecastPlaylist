"""Library browser over allow-listed roots (M5.7).

The only way a web request may reach the file system. Blocking file work: call from an executor.

Addressing
    A caller names a root by its index in the configured roots (``Settings.web_roots``) and a
    path relative to it, ``/``-separated (``\\`` too on Windows). No absolute path is ever taken
    from or sent to a client: :class:`BrowseRoot` carries only the root's folder name and
    :class:`BrowseEntry` the path below the root.

Checks, in order
    1. Syntax (:class:`BrowsePathInvalidError`): not text, NUL, longer than
       :data:`MAX_PATH_CHARS`, absolute (leading separator; a drive on Windows), or a ``..``
       part. Empty and ``.`` parts are dropped. Text is never URL-decoded here: ``%2e%2e`` is a
       file name (the HTTP layer decodes once).
    2. Hidden (:class:`BrowseNotFoundError`): a part that starts with ``.``.
    3. Containment (:class:`BrowseNotFoundError`): ``os.path.realpath`` of the joined path must
       be the real root or below it, so a symlink that leaves the root is refused. Escapes,
       missing entries and unknown roots share one code: a client cannot probe what exists.
    4. Kind (:func:`resolve` only, :class:`BrowseNotLoadableError`): folders, regular files
       with a media extension, and M3U playlists are loadable; anything else (other
       extensions, FIFOs, devices) is listed but not loadable.

Listing (:func:`list_dir`)
    Hidden entries (and, on Windows, entries with the hidden attribute) are left out, and so are
    symlinks that leave the root or point nowhere. Folders first, then files, natural order.
    Pages of ``limit`` entries from ``offset``. A folder with more than :data:`MAX_DIR_ENTRIES`
    entries is cut there (``truncated``), so one huge folder cannot hold a worker for long.
    Sizes are read only for the entries of the page.
"""

import enum
import os
import re
import stat
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from chromecastplaylist.core.errors import (
    BrowseError,
    BrowseNotFoundError,
    BrowseNotLoadableError,
    BrowsePathInvalidError,
    BrowseUnreadableError,
    InvalidDataError,
)
from chromecastplaylist.core.playlist_files import MEDIA_EXTENSIONS
from chromecastplaylist.core.playlists import natural_key

PLAYLIST_EXTENSIONS = frozenset({".m3u", ".m3u8"})
MAX_PATH_CHARS = 4096
DEFAULT_PAGE_SIZE = 200
MAX_PAGE_SIZE = 1000
MAX_DIR_ENTRIES = 100_000
"""Entries read from one folder (hidden ones included); more are cut off (``truncated``)."""

_WINDOWS = os.name == "nt"
_SEPARATORS = re.compile(r"[/\\]" if _WINDOWS else "/")


class EntryKind(enum.StrEnum):
    DIR = "dir"
    MEDIA = "media"
    PLAYLIST = "playlist"
    OTHER = "other"


LOADABLE = frozenset({EntryKind.DIR, EntryKind.MEDIA, EntryKind.PLAYLIST})


@dataclass(frozen=True, slots=True)
class BrowseRoot:
    id: int
    name: str


@dataclass(frozen=True, slots=True)
class BrowseEntry:
    name: str
    path: str
    """Below the root, ``/``-separated: pass it back to :func:`list_dir` or :func:`resolve`."""
    kind: EntryKind
    size: int | None
    """Bytes for files; None for folders or when it cannot be read."""
    duration: float | None = None
    """Seconds, for a media file whose duration the core knows (M7.23.4); else None."""


@dataclass(frozen=True, slots=True)
class BrowsePage:
    root: int
    path: str
    entries: tuple[BrowseEntry, ...]
    offset: int
    total: int
    truncated: bool
    durations_pending: bool = False
    """The core still probes the duration of a media entry here (M7.23.4); set by the web."""


def list_roots(roots: Sequence[str]) -> tuple[BrowseRoot, ...]:
    """The configured roots as ids and folder names (``/`` stays ``/``); no full paths."""
    return tuple(BrowseRoot(i, Path(r).name or r) for i, r in enumerate(roots))


def resolve(
    roots: Sequence[str],
    root_id: int,
    rel: str,
    kinds: Collection[EntryKind] = LOADABLE,
) -> Path:
    """The real path of ``rel`` under root ``root_id``, if it exists, is readable and of ``kinds``.

    shortcut: checked then used (TOCTOU), a symlink swapped in between is followed; upgrade to
    openat/O_NOFOLLOW if the web UI ever serves file contents itself.
    """
    return resolve_entry(roots, root_id, rel, kinds)[0]


def resolve_entry(
    roots: Sequence[str],
    root_id: int,
    rel: str,
    kinds: Collection[EntryKind] = LOADABLE,
) -> tuple[Path, EntryKind]:
    """:func:`resolve` and the entry's kind (as the listing shows it)."""
    _, real, rel_path = _locate(roots, root_id, rel)
    st = _stat(real)
    # judged by the name the client sees (a link's name, as in the listing), not the target's
    kind = _kind(rel_path.rpartition("/")[2], st.st_mode)
    if kind not in kinds:
        raise BrowseNotLoadableError("the entry is not of a loadable kind")
    mode = os.R_OK | os.X_OK if stat.S_ISDIR(st.st_mode) else os.R_OK
    if not os.access(real, mode):
        raise BrowseUnreadableError("the entry cannot be read")
    return Path(real), kind


def list_dir(
    roots: Sequence[str],
    root_id: int,
    rel: str = "",
    offset: int = 0,
    limit: int = DEFAULT_PAGE_SIZE,
) -> BrowsePage:
    """One page of the folder ``rel`` under root ``root_id`` (see the module docstring)."""
    if type(offset) is not int or type(limit) is not int:
        raise InvalidDataError("offset and limit must be integers")
    if offset < 0 or not 1 <= limit <= MAX_PAGE_SIZE:
        raise InvalidDataError("offset or limit out of range")
    real_root, real, rel_path = _locate(roots, root_id, rel)
    if not stat.S_ISDIR(_stat(real).st_mode):
        raise BrowseNotFoundError("the entry is not a folder")
    found: list[tuple[os.DirEntry[str], EntryKind]] = []
    truncated = False
    try:
        with os.scandir(real) as it:
            for count, entry in enumerate(it):
                if count >= MAX_DIR_ENTRIES:
                    truncated = True
                    break
                kind = _entry_kind(entry, real_root)
                if kind is not None:
                    found.append((entry, kind))
    except (FileNotFoundError, NotADirectoryError):
        raise BrowseNotFoundError("the folder is gone") from None
    except OSError:
        raise BrowseUnreadableError("the folder cannot be listed") from None
    found.sort(key=lambda f: (f[1] != EntryKind.DIR, natural_key(f[0].name), f[0].name))
    prefix = f"{rel_path}/" if rel_path else ""
    page = tuple(
        BrowseEntry(e.name, prefix + e.name, kind, None if kind == EntryKind.DIR else _size(e))
        for e, kind in found[offset : offset + limit]
    )
    return BrowsePage(root_id, rel_path, page, offset, len(found), truncated)


def media_paths(roots: Sequence[str], page: BrowsePage) -> dict[str, Path]:
    """Blocking: the real path of each media entry of ``page`` (by entry ``path``), through the
    same checks as :func:`resolve_entry`; an entry that fails them is left out. For the core's
    duration lookup only: these paths never leave the server."""
    found: dict[str, Path] = {}
    for entry in page.entries:
        if entry.kind is EntryKind.MEDIA:
            try:
                found[entry.path] = resolve_entry(roots, page.root, entry.path, (EntryKind.MEDIA,))[
                    0
                ]
            except BrowseError:
                continue
    return found


def _locate(roots: Sequence[str], root_id: int, rel: str) -> tuple[str, str, str]:
    """(real root, real path, normalised relative path) after the syntax and containment checks."""
    if not isinstance(rel, str) or len(rel) > MAX_PATH_CHARS or "\0" in rel:
        raise BrowsePathInvalidError("the path is not usable text")
    try:
        os.fsencode(rel)  # a lone surrogate outside surrogateescape cannot become a file name
    except UnicodeEncodeError:
        raise BrowsePathInvalidError("the path is not usable text") from None
    if rel.startswith("/") or (_WINDOWS and re.match(r"[\\]|[A-Za-z]:", rel)):
        raise BrowsePathInvalidError("the path is absolute")
    if _WINDOWS and ":" in rel:  # a drive (`a/C:x`) or an alternate data stream (`a.mkv:s`)
        raise BrowsePathInvalidError("the path is not usable text")
    parts = [p for p in _SEPARATORS.split(rel) if p not in ("", ".")]
    if ".." in parts:
        raise BrowsePathInvalidError("the path climbs out")
    if any(p.startswith(".") for p in parts):
        raise BrowseNotFoundError("hidden entry")
    if type(root_id) is not int or not 0 <= root_id < len(roots):
        raise BrowseNotFoundError("unknown root")
    real_root = os.path.realpath(roots[root_id])
    real = os.path.realpath(Path(real_root, *parts))
    if not _inside(real, real_root):
        raise BrowseNotFoundError("the path leaves its root")
    return real_root, real, "/".join(parts)


def _inside(real: str, real_root: str) -> bool:
    a, b = os.path.normcase(real), os.path.normcase(real_root)
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # different drives on Windows
        return False


def _stat(real: str) -> os.stat_result:
    try:
        return Path(real).stat()
    except PermissionError:
        raise BrowseUnreadableError("the entry cannot be read") from None
    except OSError:  # missing, a loop, a file used as a folder
        raise BrowseNotFoundError("the entry does not exist") from None


def _kind(name: str, mode: int) -> EntryKind:
    if stat.S_ISDIR(mode):
        return EntryKind.DIR
    if stat.S_ISREG(mode):
        ext = Path(name).suffix.lower()
        if ext in MEDIA_EXTENSIONS:
            return EntryKind.MEDIA
        if ext in PLAYLIST_EXTENSIONS:
            return EntryKind.PLAYLIST
    return EntryKind.OTHER


def _entry_kind(entry: os.DirEntry[str], real_root: str) -> EntryKind | None:
    """The kind of a listed entry, or None to leave it out (hidden, escaping or broken link)."""
    if entry.name.startswith("."):
        return None
    try:
        if _WINDOWS and _hidden_attribute(entry):
            return None
        if entry.is_symlink():
            if not _inside(os.path.realpath(entry.path), real_root):
                return None
            return _kind(entry.name, entry.stat().st_mode)  # raises for a broken link
        # no stat call: the folder listing already says dir / regular file / other
        mode = stat.S_IFDIR if entry.is_dir() else stat.S_IFREG if entry.is_file() else 0
        return _kind(entry.name, mode)
    except OSError:  # broken link, a loop, gone since the listing
        return None


def _hidden_attribute(entry: os.DirEntry[str]) -> bool:
    """Windows only (cached there, a syscall on POSIX)."""
    return bool(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 2)


def _size(entry: os.DirEntry[str]) -> int | None:
    try:
        return entry.stat().st_size
    except OSError:
        return None
