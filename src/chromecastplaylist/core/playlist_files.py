"""Folder import and M3U/M3U8 import and export (M5.5).

All functions here do blocking file work: call them from an executor, never on the actor loop.
They take local paths the user picked. A web request must pass the ``core/browse.py`` allow-list
before its path reaches them (M7.8).

Folder import (:func:`scan_folder`)
    Recursive unless ``recursive`` is False. The root is made absolute and normalised (``a/..``
    becomes the parent), so one folder always gives the same paths. Hidden entries (name starts
    with ``.``) are skipped. Symlinked folders are
    followed once: a loop or a second path to a folder already seen is skipped (inside one
    folder, real folders are walked before links, so the real path wins there). Subfolders that
    cannot be listed are skipped; only an unreadable root raises :class:`FolderReadError`. Only
    regular files with an extension from ``extensions`` (case-insensitive) are kept. The result
    is in natural order of the path below the root, part by part (``Season 2`` before
    ``Season 10``, ``E2`` before ``E10``). A walk that meets more than ``limit`` entries
    (:data:`MAX_SCAN_ENTRIES`; a symlink to ``/`` inside the folder) stops with
    :class:`FolderTooLargeError`, so an import cannot hold the core for minutes.

M3U import (:func:`read_m3u`, :func:`parse_m3u`)
    Decoding: a BOM decides; otherwise strict UTF-8. If that fails, an ``.m3u8`` file keeps the
    undecodable bytes (a non-UTF-8 Linux file name, surrogate escapes). Any other file is read as
    ``cp1252`` (Winamp-era Western playlists) when it decodes cleanly and at most half of its
    letters are non-ASCII; otherwise (Cyrillic, Greek, UTF-16 without a BOM, ...) it goes through
    the subtitle decoder (charset-normalizer, which is unreliable on a few short lines: it reads
    short ``cp1252`` French as ``cp1250``). ``#EXTINF``
    gives the title and duration of the next path; other ``#`` lines are ignored. Relative paths
    are relative to the playlist's folder. ``file://`` URIs are read; other URLs (``http``,
    ``rtsp``, ...) are skipped. A line with ``\\`` and no ``/`` is a Windows relative path.
    Files are not checked for existence: a missing file stays in the list and fails when played.

M3U export (:func:`format_m3u`, :func:`write_m3u`)
    Always UTF-8 with ``#EXTM3U``. A path inside the playlist's folder is written relative to it,
    others absolute. A path a plain line cannot hold (line breaks, leading or trailing spaces, a
    leading ``#``, bytes that are not UTF-8) is written as a ``file://`` URI, so every path the
    app can play survives a round trip. The file is replaced atomically.
"""

import codecs
import contextlib
import dataclasses
import logging
import os
import re
import stat
import tempfile
import urllib.parse
from collections.abc import Collection, Iterable
from pathlib import Path

from chromecastplaylist.core import paths
from chromecastplaylist.core.errors import (
    FolderReadError,
    FolderTooLargeError,
    PlaylistFileEncodingError,
    PlaylistFileError,
    PlaylistFileWriteError,
    SubtitleEncodingError,
)
from chromecastplaylist.core.models import PlaylistItem
from chromecastplaylist.core.playlists import MAX_NAME_LENGTH, natural_key, new_item
from chromecastplaylist.core.subtitles import VIDEO_EXTENSIONS, decode_subtitle_bytes

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wav", ".wma", ".mka"}
)
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
"""The default filter of :func:`scan_folder`; pass ``VIDEO_EXTENSIONS`` for video only."""

MAX_PLAYLIST_BYTES = 8 * 1024 * 1024
"""Larger M3U files are refused (about 50 000 entries with long paths)."""

MAX_SCAN_ENTRIES = 100_000
"""A folder walk that meets more entries (files and folders, at any depth) is refused."""

_EXTINF = re.compile(r"#EXTINF:\s*(-?\d+(?:\.\d+)?)(?:\s+[^\s=,]+=\"[^\"]*\")*\s*,(.*)", re.I)
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+://")


# ---------------------------------------------------------------------------------------------
# Folder import
# ---------------------------------------------------------------------------------------------


def scan_folder(
    root: Path,
    extensions: Collection[str] = MEDIA_EXTENSIONS,
    *,
    recursive: bool = True,
    limit: int = MAX_SCAN_ENTRIES,
) -> list[Path]:
    """Media files below ``root`` in natural order (see the module docstring)."""
    root = Path(os.path.normpath(root.absolute()))
    wanted = {ext.lower() for ext in extensions}
    try:
        info = root.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise FolderReadError("import root is not a folder")
        top = list(os.scandir(root))
    except OSError:
        raise FolderReadError("import root cannot be listed") from None
    seen = {(info.st_dev, info.st_ino)}
    found: list[tuple[str, ...]] = []
    pending: list[tuple[tuple[str, ...], list[os.DirEntry[str]]]] = [((), top)]
    met = 0
    while pending:
        parts, entries = pending.pop()
        met += len(entries)
        if met > limit:
            raise FolderTooLargeError("import folder holds too many entries")
        entries.sort(key=_listing_key)
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir():
                    if not recursive:
                        continue
                    st = entry.stat()
                    if (st.st_dev, st.st_ino) in seen:
                        continue
                    seen.add((st.st_dev, st.st_ino))
                    pending.append(((*parts, entry.name), list(os.scandir(entry.path))))
                elif entry.is_file() and Path(entry.name).suffix.lower() in wanted:
                    found.append((*parts, entry.name))
            except OSError:
                log.debug("folder import: skipped an entry that cannot be read")
    found.sort(key=lambda p: (tuple(natural_key(part) for part in p), p))
    return [root.joinpath(*parts) for parts in found]


def playlist_name(path: Path, *, folder: bool) -> str:
    """Name for a playlist imported from ``path``: the folder name, or the file name without its
    extension, on one line and valid as a playlist name ("Imported" when nothing is left)."""
    full = Path(os.path.normpath(path.absolute()))
    name = _clean_title(full.name if folder else full.stem)[:MAX_NAME_LENGTH].strip()
    return name or "Imported"


def _listing_key(entry: os.DirEntry[str]) -> tuple[bool, tuple[tuple[int, str], ...], str]:
    """Real folders before links, so a folder reached twice keeps its real path."""
    try:
        link = entry.is_symlink()
    except OSError:
        link = True
    return link, natural_key(entry.name), entry.name


# ---------------------------------------------------------------------------------------------
# M3U import
# ---------------------------------------------------------------------------------------------


def decode_m3u_bytes(data: bytes, *, m3u8: bool) -> str:
    """Text of an M3U file (see the module docstring)."""
    if data.startswith(codecs.BOM_UTF8):
        data = data[len(codecs.BOM_UTF8) :]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if m3u8:
            return data.decode("utf-8", "surrogateescape")
    if b"\0" not in data and not data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        with contextlib.suppress(UnicodeDecodeError):
            text = data.decode("cp1252")
            letters = [ch for ch in text if ch.isalpha()]
            if 2 * sum(not ch.isascii() for ch in letters) <= len(letters):
                return text
    try:
        return decode_subtitle_bytes(data)  # also handles UTF-16/32 BOMs
    except SubtitleEncodingError:
        raise PlaylistFileEncodingError("playlist file encoding cannot be determined") from None


def _entry_path(line: str, base: Path) -> Path | None:
    if line.lower().startswith("file://"):
        found = file_uri_path(line)
        return None if found is None else Path(found)
    if _URL.match(line) or "\0" in line:
        return None
    if os.sep == "/" and "\\" in line and "/" not in line:
        line = line.replace("\\", "/")
    return Path(os.path.normpath(base / line))


def file_uri_path(uri: str, *, windows: bool = paths.WINDOWS) -> str | None:
    """The local path a ``file://`` URI names, or None (another host off Windows, NUL, bad bytes).

    POSIX: the host must be empty or ``localhost``; the percent-decoded bytes are the name (any
    bytes, as the file system takes them). Windows: ``file:///C:/x`` is ``C:\\x``, a host other than
    ``localhost`` is a UNC share (``file://server/share/x`` is ``\\\\server\\share\\x``), and the
    bytes must be UTF-8 (lone surrogates allowed, as Windows names can hold them).
    """
    url = urllib.parse.urlsplit(uri)
    raw = urllib.parse.unquote_to_bytes(url.path)
    if b"\0" in raw:  # no file name holds NUL
        return None
    if not windows:
        return os.fsdecode(raw) if url.netloc in ("", "localhost") else None
    try:
        text = raw.decode("utf-8", "surrogatepass").replace("/", "\\")
    except UnicodeDecodeError:
        return None
    if url.netloc not in ("", "localhost"):
        return f"\\\\{url.netloc}{text}"
    if re.match(r"\\[A-Za-z]:", text):
        text = text[1:]  # "/C:/x" -> "C:\x"
    return text


def file_uri(path: str, *, windows: bool = paths.WINDOWS) -> str:
    """A ``file://`` URI for the absolute ``path`` (the reverse of :func:`file_uri_path`)."""
    if not windows:
        return "file://" + urllib.parse.quote(os.fsencode(path))
    data = path.replace("\\", "/").encode("utf-8", "surrogatepass")
    if data.startswith(b"//"):  # UNC: the server becomes the host
        host, _, rest = data[2:].partition(b"/")
        return f"file://{urllib.parse.quote(host)}/{urllib.parse.quote(rest)}"
    if re.match(rb"[A-Za-z]:/", data):
        return f"file:///{data[:2].decode()}{urllib.parse.quote(data[2:])}"
    return "file://" + urllib.parse.quote(data)


def parse_m3u(text: str, base: Path) -> list[PlaylistItem]:
    """Items (fresh ids) of an M3U text; ``base`` is the folder relative paths start from."""
    items: list[PlaylistItem] = []
    title: str | None = None
    duration: float | None = None
    skipped = 0
    text = text.replace("\r\n", "\n").replace("\r", "\n")  # CRLF and old Mac files
    for raw in text.split("\n"):  # not splitlines(): U+2028, U+0085 can be in a file name
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if match := _EXTINF.fullmatch(line):
                seconds = float(match.group(1))
                duration = seconds if seconds >= 0 else None
                title = match.group(2).strip() or None
            elif line.upper().startswith("#EXTINF:"):
                title, duration = line.partition(",")[2].strip() or None, None
            continue
        path = _entry_path(line, base)
        if path is None:
            skipped += 1
        else:
            # the export writes the file name when an item has no title: read that back as None
            default = title in (path.stem, _clean_title(path.stem))
            item = new_item(path, None if default else title)
            items.append(item if duration is None else _with_duration(item, duration))
        title, duration = None, None
    if skipped:
        log.info("M3U import: skipped %d entries that are not local files", skipped)
    return items


def _with_duration(item: PlaylistItem, duration: float) -> PlaylistItem:
    return PlaylistItem(item.item_id, item.path, item.title, item.fingerprint, duration)


def read_m3u(path: Path) -> list[PlaylistItem]:
    """Read and parse an M3U/M3U8 file (``.m3u8``: UTF-8 rules, see the module docstring)."""
    path = path.absolute()
    try:
        if not stat.S_ISREG(path.stat().st_mode):  # a FIFO would block the open
            raise PlaylistFileError("playlist path is not a regular file")
        with path.open("rb") as handle:
            data = handle.read(MAX_PLAYLIST_BYTES + 1)
    except OSError:
        raise PlaylistFileError("playlist file cannot be read") from None
    if len(data) > MAX_PLAYLIST_BYTES:
        raise PlaylistFileError("playlist file is too large")
    text = decode_m3u_bytes(data, m3u8=path.suffix.lower() == ".m3u8")
    return parse_m3u(text, path.parent)


# ---------------------------------------------------------------------------------------------
# M3U export
# ---------------------------------------------------------------------------------------------


def _plain(line: str) -> bool:
    if not line or line != line.strip() or line.startswith("#") or _URL.match(line):
        return False
    if any(ch < " " or ch == "\x7f" for ch in line):
        return False
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _path_line(path: Path, base: Path) -> str:
    full = os.path.normpath(path.absolute())
    rel = os.path.relpath(full, base)
    inside = rel != os.pardir and not rel.startswith(os.pardir + os.sep)
    windows_like = "\\" in rel and "/" not in rel  # import would read it as a Windows path
    if inside and not windows_like and _plain(rel):
        return rel
    if _plain(full):
        return full
    return file_uri(full)


def _clean_title(title: str) -> str:
    return " ".join(title.split()).encode("utf-8", "replace").decode("utf-8")


def format_m3u(items: Iterable[PlaylistItem], base: Path) -> str:
    """M3U8 text for ``items``; ``base`` is the folder the file will be saved in."""
    base = Path(os.path.normpath(base.absolute()))
    lines = ["#EXTM3U"]
    for item in items:
        if item.title is not None or item.duration is not None:
            seconds = -1 if item.duration is None else round(item.duration)
            lines.append(f"#EXTINF:{seconds},{_clean_title(item.display_title)}")
        lines.append(_path_line(item.path, base))
    return "\n".join(lines) + "\n"


def format_m3u_names(items: Iterable[PlaylistItem]) -> str:
    """M3U8 text for ``items`` with file names only, no directory (the web download, M7.8.4).

    Each entry is the item's file name, as if the playlist were saved beside the files. A name a
    relative line cannot hold (a leading ``#``) is written as ``/<name>``, one a plain line cannot
    hold (line breaks, bytes that are not UTF-8) as a ``file:///<name>`` URI: no directory either.
    """
    base = Path(os.sep).absolute()
    return format_m3u((dataclasses.replace(i, path=base / i.path.name) for i in items), base)


def write_m3u(items: Iterable[PlaylistItem], path: Path) -> None:
    """Save ``items`` as an M3U8 file at ``path`` (replaced atomically)."""
    path = path.absolute()
    data = format_m3u(items, path.parent).encode("utf-8")
    tmp: Path | None = None
    try:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)  # keep the mode of a file we replace
        except FileNotFoundError:
            mode = 0o644
        fd, name = tempfile.mkstemp(prefix=".m3u-", dir=path.parent)
        tmp = Path(name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(mode)
        tmp.replace(path)
        tmp = None
    except OSError:
        raise PlaylistFileWriteError("playlist file cannot be written") from None
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()
