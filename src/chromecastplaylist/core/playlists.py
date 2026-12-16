"""Named playlists and queue rules (M5.2): pure edits, play order, repeat, and the SQL to keep them.

A :class:`Playlist` is an immutable value. ``items`` is the manual order (what a playlist tab
shows); the play order (what the queue plays) is ``items`` itself, or ``shuffle_order`` while
shuffle is on. Shuffle never touches ``items``, so switching it off restores the manual order
exactly. Every edit below returns a new playlist and keeps the invariants that ``__post_init__``
checks: item ids are unique, and ``shuffle_order`` is a permutation of them.

Rules
    * ``add``: inserts before an item (or at the end); while shuffled the new items go to random
      places after the current item of the play order (never before it, so they are not skipped).
    * ``play_next``: right after the current item in both orders (at the front without one).
    * ``move``: the moved items keep their relative order, and so do the others (stable). It edits
      the manual order only; the play order of a shuffled playlist does not change.
    * ``sort_items``: stable sort of the manual order; ``sort`` records the key until the next
      ``add``/``play_next``/``move`` puts items out of that order.
    * ``duplicate_ids``: later copies of a path (or of a known fingerprint), for dedupe.
    * ``step``: the next play-order position for Next/Previous and auto-advance under a repeat mode.
    * ``remembered`` (M5.8): the item the playlist resumes and where it stopped; ``remove`` of
      that item clears it.

The SQL functions at the end are ``fn``s for ``Store.run`` (store thread, one transaction each).
Item ids are not stored; they are new each time a playlist is loaded, so the shuffle order and the
remembered item are stored as manual-order positions (schema v5).
"""

import dataclasses
import json
import math
import os
import random
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from chromecastplaylist.core.errors import (
    InvalidDataError,
    PlaylistItemNotFoundError,
    PlaylistNameError,
)
from chromecastplaylist.core.models import PlaylistItem

MAX_NAME_LENGTH = 200


class RepeatMode(StrEnum):
    OFF = "off"
    ALL = "all"
    ONE = "one"  # auto-advance replays the item; Next/Previous still move (and wrap, like ALL)


class SortKey(StrEnum):
    TITLE = "title"  # natural order of the shown title (file name without extension)
    PATH = "path"  # natural order of the full path: folder first, then file name
    DURATION = "duration"  # shortest first, unknown durations last


@dataclass(frozen=True, slots=True)
class Playlist:
    playlist_id: str
    name: str
    items: tuple[PlaylistItem, ...] = ()
    repeat: RepeatMode = RepeatMode.OFF
    shuffle_order: tuple[str, ...] | None = None
    """Item ids in play order while shuffle is on; None: shuffle off."""
    sort: SortKey | None = None
    """The sort last applied, while the manual order still follows it."""
    remembered: str | None = None
    """The item this playlist resumes: its current item, or the one playing when it was left."""
    remembered_at: float = 0.0
    """Where ``remembered`` was stopped, in seconds of the media."""

    def __post_init__(self) -> None:
        ids = [item.item_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise InvalidDataError("playlist.items: item ids must be unique")
        order = self.shuffle_order
        if order is not None and (len(order) != len(ids) or set(order) != set(ids)):
            raise InvalidDataError("playlist.shuffle_order: expected a permutation of the items")
        if self.remembered is not None and self.remembered not in ids:
            raise InvalidDataError("playlist.remembered: expected an item of the playlist")
        if not (math.isfinite(self.remembered_at) and self.remembered_at >= 0):
            raise InvalidDataError("playlist.remembered_at: expected a position >= 0")

    @property
    def shuffle(self) -> bool:
        return self.shuffle_order is not None

    def play_order(self) -> tuple[PlaylistItem, ...]:
        if self.shuffle_order is None:
            return self.items
        by_id = {item.item_id: item for item in self.items}
        return tuple(by_id[item_id] for item_id in self.shuffle_order)

    def index_of(self, item_id: str) -> int | None:
        """Position of ``item_id`` in the manual order."""
        return next((i for i, item in enumerate(self.items) if item.item_id == item_id), None)


def check_name(owner: str, name: str) -> None:
    if not name.strip() or len(name) > MAX_NAME_LENGTH:
        raise PlaylistNameError(f"{owner}: expected a non-blank name of at most 200 characters")


def new_item(path: Path, title: str | None = None) -> PlaylistItem:
    """An item with a fresh id (unique across all playlists)."""
    return PlaylistItem(uuid.uuid4().hex, path, title)


# ---------------------------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------------------------


def _require(playlist: Playlist, item_ids: Iterable[str]) -> None:
    known = {item.item_id for item in playlist.items}
    if any(item_id not in known for item_id in item_ids):
        raise PlaylistItemNotFoundError("no item of the playlist has this id")


def add(
    playlist: Playlist,
    items: Sequence[PlaylistItem],
    *,
    before: str | None = None,
    current: str | None = None,
    rng: random.Random,
) -> Playlist:
    """Insert ``items`` before the item ``before`` (None: at the end); see the module docstring."""
    at = len(playlist.items) if before is None else playlist.index_of(before)
    if at is None:
        raise PlaylistItemNotFoundError("no item of the playlist has this id")
    manual = (*playlist.items[:at], *items, *playlist.items[at:])
    order = playlist.shuffle_order
    if order is not None:
        shuffled = list(order)
        start = shuffled.index(current) + 1 if current in shuffled else 0
        for item in items:
            shuffled.insert(rng.randint(start, len(shuffled)), item.item_id)
        order = tuple(shuffled)
    return dataclasses.replace(playlist, items=manual, shuffle_order=order, sort=None)


def play_next(playlist: Playlist, items: Sequence[PlaylistItem], current: str | None) -> Playlist:
    """Insert ``items`` right after ``current`` in the manual and the play order."""
    new_ids = tuple(item.item_id for item in items)
    at = 0 if current is None else playlist.index_of(current)
    if at is None:
        raise PlaylistItemNotFoundError("no item of the playlist has this id")
    if current is not None:
        at += 1
    manual = (*playlist.items[:at], *items, *playlist.items[at:])
    order = playlist.shuffle_order
    if order is not None:
        cut = order.index(current) + 1 if current is not None else 0
        order = (*order[:cut], *new_ids, *order[cut:])
    return dataclasses.replace(playlist, items=manual, shuffle_order=order, sort=None)


def remove(playlist: Playlist, item_ids: Iterable[str]) -> Playlist:
    """Drop these items (every id must be in the playlist; else nothing changes)."""
    gone = set(item_ids)
    _require(playlist, gone)
    order = playlist.shuffle_order
    forget = playlist.remembered in gone
    return dataclasses.replace(
        playlist,
        items=tuple(item for item in playlist.items if item.item_id not in gone),
        shuffle_order=None if order is None else tuple(i for i in order if i not in gone),
        remembered=None if forget else playlist.remembered,
        remembered_at=0.0 if forget else playlist.remembered_at,
    )


def move(playlist: Playlist, item_ids: Sequence[str], before: str | None) -> Playlist:
    """Put ``item_ids`` (in manual order) before the item ``before`` (None: at the end)."""
    moving = set(item_ids)
    _require(playlist, moving)
    if before is not None:
        _require(playlist, (before,))
        if before in moving:
            raise InvalidDataError("move: the target item is one of the moved items")
    picked = tuple(item for item in playlist.items if item.item_id in moving)
    rest = [item for item in playlist.items if item.item_id not in moving]
    at = len(rest) if before is None else next(i for i, x in enumerate(rest) if x.item_id == before)
    manual = (*rest[:at], *picked, *rest[at:])
    sort = playlist.sort if manual == playlist.items else None
    return dataclasses.replace(playlist, items=manual, sort=sort)


_DIGITS = re.compile(r"(\d+)")


def natural_key(text: str) -> tuple[tuple[int, str], ...]:
    """ "Episode 2" before "Episode 10"; case-insensitive; numbers of any length."""
    parts = _DIGITS.split(text.casefold())
    # odd parts are digit runs: compared by length without leading zeros, then digit by digit
    return tuple(
        (len(p.lstrip("0")), p.lstrip("0")) if i % 2 else (-1, p) for i, p in enumerate(parts)
    )


def sort_items(
    playlist: Playlist,
    key: SortKey,
    duration_of: Callable[[PlaylistItem], float | None] | None = None,
) -> Playlist:
    """Stable sort of the manual order by ``key``. ``duration_of``: an item's duration when it
    knows more than ``item.duration`` (the core's notes of played and probed files)."""
    duration = duration_of or (lambda x: x.duration)
    match key:
        case SortKey.TITLE:
            items = sorted(playlist.items, key=lambda x: natural_key(x.display_title))
        case SortKey.PATH:
            items = sorted(playlist.items, key=lambda x: natural_key(str(x.path)))
        case SortKey.DURATION:
            items = sorted(playlist.items, key=lambda x: (duration(x) is None, duration(x) or 0.0))
    return dataclasses.replace(playlist, items=tuple(items), sort=key)


def duplicate_ids(items: Sequence[PlaylistItem]) -> tuple[str, ...]:
    """Ids of the items that repeat an earlier item's path or (known) fingerprint."""
    paths: set[Path] = set()
    fingerprints: set[str] = set()
    found: list[str] = []
    for item in items:
        if item.path in paths or (
            item.fingerprint is not None and item.fingerprint in fingerprints
        ):
            found.append(item.item_id)
            continue
        paths.add(item.path)
        if item.fingerprint is not None:
            fingerprints.add(item.fingerprint)
    return tuple(found)


def set_shuffle(
    playlist: Playlist, enabled: bool, current: str | None, rng: random.Random
) -> Playlist:
    """Shuffle on: a new random play order with ``current`` first. Off: back to the manual order.
    Switching on an already shuffled playlist shuffles it again."""
    if not enabled:
        return dataclasses.replace(playlist, shuffle_order=None)
    order = [item.item_id for item in playlist.items]
    rng.shuffle(order)
    if current is not None and current in order:
        order.remove(current)
        order.insert(0, current)
    return dataclasses.replace(playlist, shuffle_order=tuple(order))


def step(
    length: int, index: int | None, delta: int, repeat: RepeatMode, *, auto: bool = False
) -> int | None:
    """The play-order position to go to from ``index`` (None: nothing to play).

    ``delta`` +1 is Next, -1 Previous; ``auto`` is the advance at the end of an item. Without a
    current item both start at the first one. Repeat off: Next after the last item gives None and
    Previous on the first item replays it. Repeat all wraps. Repeat one replays the item on
    ``auto`` and behaves like all for Next/Previous.
    """
    if length <= 0:
        return None
    if index is None:
        return 0
    if auto and repeat is RepeatMode.ONE:
        return index
    target = index + delta
    if 0 <= target < length:
        return target
    if repeat is RepeatMode.OFF:
        return 0 if target < 0 else None
    return target % length


# ---------------------------------------------------------------------------------------------
# Store functions (``await store.run(fn)``)
# ---------------------------------------------------------------------------------------------


def path_value(path: Path) -> str | bytes:
    """Text when the path is valid UTF-8; the raw bytes otherwise (a non-UTF-8 Linux name)."""
    text = str(path)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return os.fsencode(text)
    return text


def _path_from(value: str | bytes) -> Path:
    return Path(os.fsdecode(value))


def create_playlist(conn: sqlite3.Connection, name: str, activate: bool = False) -> str:
    """Insert an empty playlist (``activate``: it becomes the active one); returns its id."""
    cursor = conn.execute(
        "INSERT INTO playlist (name, repeat_mode, shuffle) VALUES (?, ?, 0)",
        (name, RepeatMode.OFF.value),
    )
    playlist_id = str(cursor.lastrowid)
    if activate:
        set_active(conn, playlist_id)
    return playlist_id


def _memory_values(playlist: Playlist) -> tuple[int | None, float]:
    at = playlist.index_of(playlist.remembered) if playlist.remembered is not None else None
    return at, playlist.remembered_at


def save_playlist(conn: sqlite3.Connection, playlist: Playlist) -> None:
    """Write name, modes, shuffle order, memory and the manual order of an existing playlist."""
    row_id = int(playlist.playlist_id)
    order = None
    if playlist.shuffle_order is not None:
        positions = {item.item_id: n for n, item in enumerate(playlist.items)}
        order = json.dumps([positions[item_id] for item_id in playlist.shuffle_order])
    cursor = conn.execute(
        "UPDATE playlist SET name = ?, repeat_mode = ?, shuffle = ?, sort = ?, shuffle_order = ?,"
        " current_position = ?, stopped_at_s = ? WHERE id = ?",
        (
            playlist.name,
            playlist.repeat.value,
            int(playlist.shuffle),
            None if playlist.sort is None else playlist.sort.value,
            order,
            *_memory_values(playlist),
            row_id,
        ),
    )
    if cursor.rowcount != 1:
        raise sqlite3.IntegrityError("playlist row missing")  # becomes store_error
    conn.execute("DELETE FROM playlist_item WHERE playlist_id = ?", (row_id,))
    conn.executemany(
        "INSERT INTO playlist_item (playlist_id, position, path, title, media_id)"
        " VALUES (?, ?, ?, ?, (SELECT id FROM media WHERE fingerprint = ?))",
        [
            (row_id, position, path_value(item.path), item.title, item.fingerprint)
            for position, item in enumerate(playlist.items)
        ],
    )


def save_memory(conn: sqlite3.Connection, playlist: Playlist) -> None:
    """Write only the remembered item and position (the items are as stored)."""
    cursor = conn.execute(
        "UPDATE playlist SET current_position = ?, stopped_at_s = ? WHERE id = ?",
        (*_memory_values(playlist), int(playlist.playlist_id)),
    )
    if cursor.rowcount != 1:
        raise sqlite3.IntegrityError("playlist row missing")  # becomes store_error


def set_active(conn: sqlite3.Connection, playlist_id: str | None) -> None:
    """Mark the active playlist (None: none is active)."""
    key = None if playlist_id is None else int(playlist_id)
    conn.execute("UPDATE playlist SET active = CASE WHEN id = ? THEN 1 ELSE 0 END", (key,))


def switch_active(conn: sqlite3.Connection, playlist_id: str, left: Playlist | None) -> None:
    """Make ``playlist_id`` active; ``left`` (the playlist left) keeps its memory."""
    if left is not None:
        save_memory(conn, left)
    set_active(conn, playlist_id)


def delete_playlist(
    conn: sqlite3.Connection, playlist_id: str, activate: str | None = None
) -> None:
    """Delete a playlist; ``activate``: the playlist that becomes active instead."""
    conn.execute("DELETE FROM playlist WHERE id = ?", (int(playlist_id),))
    if activate is not None:
        set_active(conn, activate)


def _enum[E: StrEnum](cls: type[E], value: object, default: E | None) -> E | None:
    try:
        return cls(value) if isinstance(value, str) else default
    except ValueError:
        return default


def _stored_order(value: object, count: int) -> tuple[int, ...] | None:
    """The stored shuffle order as positions: unknown or repeated ones dropped, missing ones
    appended in manual order. None: nothing usable is stored."""
    try:
        data = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    kept = dict.fromkeys(p for p in data if type(p) is int and 0 <= p < count)
    return (*kept, *(p for p in range(count) if p not in kept))


def _seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value) if math.isfinite(value) and value >= 0 else 0.0


def load_playlists(conn: sqlite3.Connection) -> list[tuple[Playlist, bool]]:
    """Every stored playlist (by id), with True when it is shuffled but has no usable stored
    order (a file from before schema v5): the caller makes a new one."""
    result: list[tuple[Playlist, bool]] = []
    rows = conn.execute(
        "SELECT id, name, repeat_mode, shuffle, sort, shuffle_order, current_position,"
        " stopped_at_s FROM playlist ORDER BY id"
    )
    for row_id, name, repeat, shuffle, sort, stored, current, stopped in rows.fetchall():
        items = tuple(
            PlaylistItem(uuid.uuid4().hex, _path_from(path), title, fingerprint, duration)
            for path, title, fingerprint, duration in conn.execute(
                "SELECT i.path, i.title, m.fingerprint, m.duration_s FROM playlist_item i"
                " LEFT JOIN media m ON m.id = i.media_id"
                " WHERE i.playlist_id = ? ORDER BY i.position",
                (row_id,),
            )
        )
        order = _stored_order(stored, len(items)) if shuffle else None
        known = type(current) is int and 0 <= current < len(items)
        playlist = Playlist(
            str(row_id),
            name if isinstance(name, str) and name.strip() else f"Playlist {row_id}",
            items,
            _enum(RepeatMode, repeat, RepeatMode.OFF) or RepeatMode.OFF,
            None if order is None else tuple(items[p].item_id for p in order),
            sort=_enum(SortKey, sort, None),
            remembered=items[current].item_id if known else None,
            remembered_at=_seconds(stopped) if known else 0.0,
        )
        result.append((playlist, bool(shuffle) and order is None))
    return result


def load_active(conn: sqlite3.Connection) -> str | None:
    """The stored active playlist id (None: none stored)."""
    row = conn.execute("SELECT id FROM playlist WHERE active = 1 ORDER BY id LIMIT 1").fetchone()
    return None if row is None else str(row[0])


def watched_media(conn: sqlite3.Connection) -> tuple[frozenset[Path], frozenset[str]]:
    """Paths and fingerprints of media marked watched (M5.3 sets the mark)."""
    rows = conn.execute("SELECT last_path, fingerprint FROM media WHERE watched = 1").fetchall()
    return (
        frozenset(_path_from(path) for path, _ in rows if isinstance(path, str | bytes) and path),
        frozenset(fingerprint for _, fingerprint in rows),
    )
