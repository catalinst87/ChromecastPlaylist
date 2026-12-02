"""Browse, load, subtitle upload and M3U export routes of the web interface (M7.8;
``assets/docs/api.md`` 7.3 to 7.6).

The only routes that touch files. A client names files by browse address (root id and a path
below it); every address goes through ``core/browse.py`` (allow-list, containment, kind) before
a path reaches a command, and no server path is ever sent back. The uploaded subtitle is the one
file the web writes: under :data:`UPLOADS` in a fresh folder, with a cleaned file name.
"""

import asyncio
import dataclasses
import logging
import secrets
import shutil
import urllib.parse
from pathlib import Path
from typing import Any, Final

from aiohttp import BodyPartReader, web
from aiohttp.http_exceptions import HttpProcessingError

from chromecastplaylist.core import browse, paths
from chromecastplaylist.core import commands as c
from chromecastplaylist.core.browse import EntryKind
from chromecastplaylist.core.errors import (
    BrowseError,
    ChromecastPlaylistError,
    InvalidDataError,
    PlaylistItemNotFoundError,
    PlaylistNotFoundError,
    SubtitleTooLargeError,
    SubtitleUnsupportedError,
)
from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.core.subtitles import MAX_BYTES, SUBTITLE_EXTENSIONS
from chromecastplaylist.web import wire
from chromecastplaylist.web.api import CORE, ContentTypeError, json_body
from chromecastplaylist.web.auth import error_response

log = logging.getLogger(__name__)

UPLOADS: Final = web.AppKey("uploads", Path)
"""Folder of uploaded subtitle files (default ``<cache>/subtitle-uploads``).
shortcut: uploads are never deleted (the core keeps them for the session); sweep them at start-up
if the folder ever grows noticeably."""

MAX_LOAD_ITEMS: Final = 1000
MAX_UPLOAD_NAME_CHARS: Final = 100
_ACTIONS: Final = ("play_now", "play_next", "add")
_MAX_INT_DIGITS: Final = 9
_CHUNK: Final = 64 * 1024
_VOBSUB_MAGIC: Final = b"\x00\x00\x01\xba"  # MPEG-PS pack header: a VobSub .sub, not text
_UNSAFE_NAME_CHARS: Final = frozenset('\\/:*?"<>|')


def _bad(field_name: str, what: str) -> web.Response:
    return error_response(InvalidDataError(f"{field_name}: {what}"), field_name)


class _BadQuery(Exception):
    """A query parameter that is not a plain integer in range; ``args[0]``: its name."""


def _query_int(query: Any, name: str, default: int, low: int, high: int) -> int:
    """The integer query parameter ``name`` in ``low..high`` (``_BadQuery`` otherwise)."""
    raw = query.get(name)
    if raw is None:
        return default
    if not (raw.isascii() and raw.isdigit() and len(raw) <= _MAX_INT_DIGITS):
        raise _BadQuery(name)  # no sign, space, "_" or non-ASCII digit, as int() would take
    value = int(raw)
    if not low <= value <= high:
        raise _BadQuery(name)
    return value


# ---- GET /api/browse (7.3) ---------------------------------------------------------------------


async def _browse(request: web.Request) -> web.Response:
    roots = request.app[CORE].snapshot().settings.web_roots
    query = request.query
    if "root" not in query:
        listed = [dataclasses.asdict(r) for r in browse.list_roots(roots)]
        return wire.json_response({"roots": listed})
    try:
        root = _query_int(query, "root", 0, 0, 10**_MAX_INT_DIGITS)
        offset = _query_int(query, "offset", 0, 0, 10**_MAX_INT_DIGITS)
        limit = _query_int(query, "limit", browse.DEFAULT_PAGE_SIZE, 1, browse.MAX_PAGE_SIZE)
    except _BadQuery as exc:
        return _bad(exc.args[0], "expected an integer in range")
    rel = query.get("path", "")
    try:
        page = await asyncio.to_thread(browse.list_dir, roots, root, rel, offset, limit)
    except BrowseError as exc:
        return error_response(exc, "path")
    # durations the core knows; the others are probed in the background (M7.23.4, api.md 7.3)
    real = await asyncio.to_thread(browse.media_paths, roots, page)
    known, pending = request.app[CORE].media_durations(list(real.values()))
    entries = tuple(
        dataclasses.replace(e, duration=known.get(real[e.path])) if e.path in real else e
        for e in page.entries
    )
    page = dataclasses.replace(page, entries=entries, durations_pending=pending)
    return wire.json_response(dataclasses.asdict(page))


# ---- POST /api/load (7.4) ----------------------------------------------------------------------


def _resolve_all(
    roots: tuple[str, ...], addresses: list[tuple[Any, Any]], kinds: frozenset[EntryKind]
) -> list[tuple[Path, EntryKind]]:
    """Blocking: every address through the browse checks, in order (``BrowseError``)."""
    return [browse.resolve_entry(roots, root, rel, kinds) for root, rel in addresses]


def _load_commands(
    action: str,
    found: list[tuple[Path, EntryKind]],
    playlist_id: str | None,
    start_index: int,
) -> list[c.Command]:
    """The commands of api.md 7.4 (``InvalidDataError``: a bad ``start_index``)."""
    files = tuple(p for p, kind in found if kind is EntryKind.MEDIA)
    if action == "play_now":
        return [c.LoadFiles(files, start_index)]
    if action == "play_next":
        return [c.PlayNext(files)]
    sent: list[c.Command] = [c.AddItems(files, playlist_id)] if files else []
    for path, kind in found:
        if kind is EntryKind.DIR:
            sent.append(c.ImportFolder(path, playlist_id, recursive=True))
        elif kind is EntryKind.PLAYLIST:
            sent.append(c.ImportM3U(path, playlist_id))
    return sent


async def _load(request: web.Request) -> web.Response:
    try:
        data = await json_body(request)
    except ContentTypeError:
        return error_response(InvalidDataError("not JSON"), status=415)
    except InvalidDataError as exc:
        return error_response(exc)
    action = data.get("action")
    if action not in _ACTIONS:
        return _bad("action", "expected play_now, play_next or add")
    items = data.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_LOAD_ITEMS:
        return _bad("items", f"expected 1 to {MAX_LOAD_ITEMS} addresses")
    if not all(isinstance(i, dict) for i in items):
        return _bad("items", "expected objects with root and path")
    playlist_id = data.get("playlist_id")
    if playlist_id is not None and (action != "add" or not isinstance(playlist_id, str)):
        return _bad("playlist_id", "a playlist id string, with add only")
    start_index = data.get("start_index", 0)
    if type(start_index) is not int or (action != "play_now" and start_index != 0):
        return _bad("start_index", "an integer, with play_now only")
    if action != "add":
        kinds = frozenset({EntryKind.MEDIA})
    elif playlist_id is None:  # each folder or M3U becomes a new playlist; loose files cannot
        kinds = frozenset({EntryKind.DIR, EntryKind.PLAYLIST})
    else:
        kinds = browse.LOADABLE
    roots = request.app[CORE].snapshot().settings.web_roots
    addresses = [(i.get("root"), i.get("path", "")) for i in items]
    try:
        found = await asyncio.to_thread(_resolve_all, roots, addresses, kinds)
    except BrowseError as exc:
        return error_response(exc, "items")
    try:
        sent = _load_commands(action, found, playlist_id, start_index)
    except InvalidDataError as exc:  # an empty playlist id or a start index out of range
        return error_response(exc, "start_index" if action == "play_now" else "playlist_id")
    core = request.app[CORE]
    for command in sent:
        if not core.dispatch(command):
            return error_response(ChromecastPlaylistError("the core is not running"))
    log.info("web load: %s of %d entries as %d commands", action, len(found), len(sent))
    return wire.json_response({"ok": True}, status=202)


# ---- POST /api/items/{item_id}/subtitles (7.5) -------------------------------------------------


def _known_item(snapshot: Snapshot, item_id: str) -> bool:
    return any(e.item_id == item_id for pl in snapshot.playlists.playlists for e in pl.entries)


def upload_name(filename: str | None) -> str:
    """A safe file name for an uploaded subtitle: no folder, no control or reserved character,
    not hidden, the stem cut to :data:`MAX_UPLOAD_NAME_CHARS`; the extension (lower-cased) must
    be a text subtitle one (``SubtitleUnsupportedError``). Language tags in the name
    (``film.en.srt``) are kept: they name the track's language."""
    name = (filename or "").replace("\\", "/").rpartition("/")[2]
    name = "".join(
        ch for ch in wire.clean(name) if ch.isprintable() and ch not in _UNSAFE_NAME_CHARS
    )
    name = name.strip().lstrip(".")
    ext = Path(name).suffix.lower()
    if ext not in SUBTITLE_EXTENSIONS:
        raise SubtitleUnsupportedError("not a text subtitle extension")
    stem = Path(name).stem[:MAX_UPLOAD_NAME_CHARS].strip().rstrip(".") or "subtitle"
    return stem + ext


def _save(folder: Path, name: str, data: bytes) -> Path:
    """Blocking: write ``data`` as ``<folder>/<random>/<name>`` (private folders)."""
    target = paths.ensure_dir(paths.ensure_dir(folder) / secrets.token_hex(16)) / name
    target.write_bytes(data)
    return target


async def _read_part(part: Any) -> bytes:
    """The part's bytes; ``SubtitleTooLargeError`` past ``MAX_BYTES``."""
    data = bytearray()
    while chunk := await part.read_chunk(_CHUNK):
        data += chunk
        if len(data) > MAX_BYTES:
            raise SubtitleTooLargeError("uploaded subtitle is too large")
    return bytes(data)


async def _subtitle(request: web.Request) -> web.Response:
    item_id = request.match_info["item_id"]
    core = request.app[CORE]
    if not _known_item(core.snapshot(), item_id):
        return error_response(PlaylistItemNotFoundError("unknown item"), "item_id")
    if request.content_type != "multipart/form-data":
        return error_response(InvalidDataError("not multipart"), status=415)
    try:
        reader = await request.multipart()
        part = await reader.next()  # only the first part is read (api.md 7.5: one part)
        if not isinstance(part, BodyPartReader) or part.name != "file" or part.filename is None:
            return _bad("file", "expected a file part named file")
        name = upload_name(part.filename)
        data = await _read_part(part)
    except (SubtitleUnsupportedError, SubtitleTooLargeError) as exc:
        return error_response(exc, "file")
    except (ValueError, AssertionError, RuntimeError, HttpProcessingError):  # malformed body
        return _bad("file", "unreadable multipart body")
    if data.startswith(_VOBSUB_MAGIC):
        return error_response(SubtitleUnsupportedError("a VobSub .sub"), "file")
    try:
        path = await asyncio.to_thread(_save, request.app[UPLOADS], name, data)
    except OSError:
        log.warning("an uploaded subtitle could not be saved")
        return error_response(ChromecastPlaylistError("upload not saved"))
    try:
        command = c.AddExternalSubtitle(item_id, path)
    except InvalidDataError as exc:  # pragma: no cover - the item id is a known one
        return error_response(exc, "item_id")
    if not core.dispatch(command):
        await asyncio.to_thread(shutil.rmtree, path.parent, True)
        return error_response(ChromecastPlaylistError("the core is not running"))
    log.info("web upload: a subtitle of %d bytes for an item", len(data))
    return wire.json_response({"ok": True}, status=202)


# ---- GET /api/playlists/{playlist_id}/export.m3u (7.6) -----------------------------------------


def download_name(playlist_name: str) -> str:
    """``Content-Disposition`` of the export: an ASCII ``filename`` (others as ``_``) and the
    UTF-8 ``filename*``; no quote, separator or control character survives."""
    clean = wire.clean(playlist_name)
    stem = "".join(ch for ch in clean if ch.isprintable() and ch not in _UNSAFE_NAME_CHARS)
    stem = stem.strip().strip(".") or "playlist"
    ascii_stem = "".join(ch if ch.isascii() else "_" for ch in stem)
    utf8 = urllib.parse.quote(f"{stem}.m3u8", safe="")
    return f"attachment; filename=\"{ascii_stem}.m3u8\"; filename*=UTF-8''{utf8}"


async def _export(request: web.Request) -> web.Response:
    playlist_id = request.match_info["playlist_id"]
    found = request.app[CORE].playlist_export(playlist_id)
    if found is None:
        return error_response(PlaylistNotFoundError("unknown playlist"), "playlist_id")
    name, text = found
    return web.Response(
        body=text.encode("utf-8", "replace"),
        headers={
            "Content-Type": "audio/x-mpegurl; charset=utf-8",
            "Content-Disposition": download_name(name),
        },
    )


def add_routes(app: web.Application) -> None:
    """The M7.8 routes; ``app[api.CORE]`` must be set (``api.add_routes``)."""
    app[UPLOADS] = paths.cache_dir() / "subtitle-uploads"
    app.router.add_get("/api/browse", _browse)
    app.router.add_post("/api/load", _load)
    app.router.add_post("/api/items/{item_id}/subtitles", _subtitle)
    app.router.add_get("/api/playlists/{playlist_id}/export.m3u", _export)
