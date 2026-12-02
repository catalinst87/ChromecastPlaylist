"""SQLite store: schema, ``PRAGMA user_version`` migrations, and serialised access.

One :class:`Store` owns one ``sqlite3`` connection, and that connection lives on one dedicated
worker thread (a single-thread executor). Every open, read, write and close runs there, in the
order it was submitted, so writes are serialised without locks and the actor loop never blocks on
disk I/O: coroutines ``await store.run(fn)`` from any event loop or thread. ``fn`` receives the
connection and runs inside one transaction (committed on return, rolled back on any exception).
``fn`` must not call ``store.run`` itself (it would wait on its own thread forever).

Schema versions: ``MIGRATIONS[i]`` upgrades a database from version ``i`` to ``i + 1``; the
version lives in ``PRAGMA user_version``. Each migration runs in its own transaction together
with the version bump, so a failing migration leaves the file at the previous version
(:class:`StoreMigrationError`). A file with a higher version than this build knows is never
touched (:class:`StoreTooNewError`). Migrations are append-only: never edit a released one.

A file that SQLite reports as corrupt (or not a database) at open is renamed to
``<name>.corrupt-<UTC time>`` (with its ``-wal``/``-shm`` files) and a fresh database is created;
``Store.recovered_backup`` then names the backup so a front end can tell the user. (SQLite folds a
readable WAL into the file when the checking connection closes; a WAL beside a file that is not a
database at all is deleted by SQLite, it cannot be applied to anything.) A locked or
unreadable file is *not* treated as corrupt: that raises :class:`StoreOpenError` and keeps the file.
"""

import asyncio
import logging
import sqlite3
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from chromecastplaylist.core import paths
from chromecastplaylist.core.errors import (
    StoreError,
    StoreMigrationError,
    StoreOpenError,
    StoreTooNewError,
)

log = logging.getLogger(__name__)

DB_FILENAME: Final = "library.sqlite3"
BUSY_TIMEOUT_MS: Final = 5000

type Migration = tuple[str, ...]
"""SQL statements of one schema version (run one by one; no ``executescript``, it commits)."""

MIGRATIONS: Final[tuple[Migration, ...]] = (
    # 1: the schema of the original build plan (section 7), plus foreign keys on playlist_item.
    (
        """CREATE TABLE media (
            id INTEGER PRIMARY KEY,
            fingerprint TEXT UNIQUE NOT NULL,
            last_path TEXT NOT NULL,
            duration_s REAL,
            probe_json TEXT,
            resume_pos_s REAL DEFAULT 0,
            watched INTEGER DEFAULT 0,
            last_played_at TEXT,
            audio_pref INTEGER,
            subtitle_pref TEXT,
            subtitle_delay_ms INTEGER DEFAULT 0
        )""",
        "CREATE TABLE playlist ("
        "id INTEGER PRIMARY KEY, name TEXT, repeat_mode TEXT, shuffle INTEGER)",
        """CREATE TABLE playlist_item (
            playlist_id INTEGER NOT NULL REFERENCES playlist(id) ON DELETE CASCADE,
            media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            PRIMARY KEY (playlist_id, position)
        )""",
        "CREATE INDEX playlist_item_media ON playlist_item(media_id)",
        "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)",
        "CREATE TABLE device_override (device_uuid TEXT PRIMARY KEY, profile TEXT)",
    ),
    # 2: playlist sort order (NULL = manual order) and the device a file was last cast to (uuid).
    (
        "ALTER TABLE playlist ADD COLUMN sort TEXT",
        "ALTER TABLE media ADD COLUMN last_device TEXT",
    ),
    # 3 (M5.2): a playlist entry is a path; the media row (fingerprint, needs a probe) is optional.
    (
        """CREATE TABLE playlist_item_v3 (
            playlist_id INTEGER NOT NULL REFERENCES playlist(id) ON DELETE CASCADE,
            media_id INTEGER REFERENCES media(id) ON DELETE SET NULL,
            position INTEGER NOT NULL,
            path TEXT NOT NULL,
            title TEXT,
            PRIMARY KEY (playlist_id, position)
        )""",
        "INSERT INTO playlist_item_v3 (playlist_id, media_id, position, path)"
        " SELECT i.playlist_id, i.media_id, i.position, m.last_path"
        " FROM playlist_item i JOIN media m ON m.id = i.media_id",
        "DROP TABLE playlist_item",
        "ALTER TABLE playlist_item_v3 RENAME TO playlist_item",
        "CREATE INDEX playlist_item_media ON playlist_item(media_id)",
    ),
    # 4 (M5.2): playlist ids are never reused after a delete (AUTOINCREMENT). Both tables are
    # rebuilt: with foreign keys on, dropping a parent that still has children would cascade.
    # Copying the rows with their ids seeds sqlite_sequence with the current max id.
    (
        "CREATE TABLE playlist_v4 (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT, repeat_mode TEXT, shuffle INTEGER, sort TEXT)",
        "INSERT INTO playlist_v4 (id, name, repeat_mode, shuffle, sort)"
        " SELECT id, name, repeat_mode, shuffle, sort FROM playlist",
        """CREATE TABLE playlist_item_v4 (
            playlist_id INTEGER NOT NULL REFERENCES playlist_v4(id) ON DELETE CASCADE,
            media_id INTEGER REFERENCES media(id) ON DELETE SET NULL,
            position INTEGER NOT NULL,
            path TEXT NOT NULL,
            title TEXT,
            PRIMARY KEY (playlist_id, position)
        )""",
        # rows a foreign-key-off writer left dangling would fail the copy: apply the FK actions
        "INSERT INTO playlist_item_v4 (playlist_id, media_id, position, path, title)"
        " SELECT playlist_id, (SELECT id FROM media WHERE id = i.media_id), position, path, title"
        " FROM playlist_item i WHERE playlist_id IN (SELECT id FROM playlist)",
        "DROP TABLE playlist_item",
        "DROP TABLE playlist",
        # the rename also rewrites playlist_item_v4's reference and the sqlite_sequence row
        "ALTER TABLE playlist_v4 RENAME TO playlist",
        "ALTER TABLE playlist_item_v4 RENAME TO playlist_item",
        "CREATE INDEX playlist_item_media ON playlist_item(media_id)",
    ),
    # 5 (M5.8): persisted queue state. shuffle_order: JSON list of manual-order positions in play
    # order (NULL: none stored); current_position / stopped_at_s: the item the playlist resumes
    # (manual-order position) and where it stopped (seconds); active: 1 on the active playlist.
    (
        "ALTER TABLE playlist ADD COLUMN shuffle_order TEXT",
        "ALTER TABLE playlist ADD COLUMN current_position INTEGER",
        "ALTER TABLE playlist ADD COLUMN stopped_at_s REAL",
        "ALTER TABLE playlist ADD COLUMN active INTEGER NOT NULL DEFAULT 0",
    ),
    # 6 (M6.8.3): manual device addresses, in the order added (rowid). Profile overrides use the
    # device_override table of version 1.
    ("CREATE TABLE manual_device (host TEXT PRIMARY KEY)",),
    # 7 (M6.9): row notes: languages of the remembered audio/subtitle choice, last plan's mode.
    (
        "ALTER TABLE media ADD COLUMN audio_lang TEXT",
        "ALTER TABLE media ADD COLUMN subtitle_lang TEXT",
        "ALTER TABLE media ADD COLUMN last_mode TEXT",
    ),
)

SCHEMA_VERSION: Final = len(MIGRATIONS)

_CORRUPT_CODES: Final = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})


def default_db_path() -> Path:
    """The database file in the per-user data directory (not created here)."""
    return paths.data_dir() / DB_FILENAME


def schema_version(conn: sqlite3.Connection) -> int:
    """The ``PRAGMA user_version`` of an open database."""
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0])


def migrate(conn: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS) -> int:
    """Upgrade ``conn`` to ``len(migrations)``, one transaction per version; return the new version.

    ``conn`` must be in autocommit mode (``isolation_level=None``) so the explicit transactions
    here are the only ones. Already-applied versions are skipped, so a second call does nothing.
    """
    current = schema_version(conn)
    target = len(migrations)
    if current > target:
        raise StoreTooNewError(f"database schema {current} is newer than this build ({target})")
    for version in range(current + 1, target + 1):
        try:
            conn.execute("BEGIN IMMEDIATE")
            for statement in migrations[version - 1]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {int(version)}")  # PRAGMA takes no parameters
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            log.error("store migration to version %d failed (%s)", version, type(exc).__name__)
            raise StoreMigrationError(f"migration to schema version {version} failed") from exc
        log.info("store schema upgraded to version %d", version)
    return target


def _is_corrupt(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in _CORRUPT_CODES


class _CorruptDatabase(Exception):
    """Internal: the file is not a usable SQLite database."""


class Store:
    """Owner of the database connection; see the module docstring for the threading contract."""

    def __init__(self, path: Path, *, migrations: Sequence[Migration] = MIGRATIONS) -> None:
        self._path = path
        self._migrations = tuple(migrations)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="store")
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self.recovered_backup: Path | None = None
        """Where a corrupt file was moved at open, or None."""
        self.wal_enabled = False
        """True when SQLite accepted ``journal_mode=WAL`` (False on file systems without it)."""

    @property
    def path(self) -> Path:
        return self._path

    async def open(self) -> None:
        """Open (create, recover, migrate) the database on the store thread."""
        await self._submit(self._open_sync)

    async def run[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``fn(conn)`` on the store thread inside one transaction and return its result.

        A ``sqlite3.Error`` becomes :class:`StoreError` (no SQLite text reaches the caller's
        users); other exceptions from ``fn`` propagate unchanged. Both roll the transaction back.
        """
        return await self._submit(self._run_sync, fn)

    async def checkpoint(self) -> None:
        """Flush WAL frames into the main database file without closing the store (M11.21.3)."""
        await self._submit(self._checkpoint_sync)

    async def close(self) -> None:
        """Close the connection and stop the store thread. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._close_sync)
        self._executor.shutdown(wait=True)

    # -- store thread ---------------------------------------------------------------------------

    async def _submit[T, *Ts](self, fn: Callable[[*Ts], T], *args: *Ts) -> T:
        if self._closed:
            raise StoreError("store is closed")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    def _open_sync(self) -> None:
        if self._conn is not None:
            return
        try:
            paths.ensure_dir(self._path.parent)
        except OSError as exc:
            raise StoreOpenError("cannot create the database directory") from exc
        try:
            self._conn = self._connect()
        except _CorruptDatabase:
            self.recovered_backup = self._move_aside()
            log.warning(
                "store file %s was corrupt; moved to %s, starting empty",
                self._path.name,
                self.recovered_backup.name,
            )
            self._conn = self._connect()
        log.info("store %s open at schema version %d", self._path.name, SCHEMA_VERSION)

    def _connect(self) -> sqlite3.Connection:
        """Open, configure, check and migrate; raises _CorruptDatabase for a damaged file."""
        try:
            conn = sqlite3.connect(self._path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
        except sqlite3.Error as exc:
            raise StoreOpenError("cannot open the database file") from exc
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            # Read-only checks first: a too-new or damaged file must not be written (WAL switch).
            version = schema_version(conn)
            if version > len(self._migrations):
                raise StoreTooNewError(f"database schema {version} is newer than this build")
            check = conn.execute("PRAGMA quick_check").fetchone()[0]
            if check != "ok":
                raise _CorruptDatabase
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            self.wal_enabled = str(mode).lower() == "wal"
            if not self.wal_enabled:
                log.warning("store journal mode is %s, not WAL", mode)
            conn.execute("PRAGMA synchronous = NORMAL")  # safe with WAL; a crash loses no commits
            migrate(conn, self._migrations)
        except _CorruptDatabase:
            conn.close()
            raise
        except sqlite3.Error as exc:
            conn.close()
            if _is_corrupt(exc):
                raise _CorruptDatabase from exc
            raise StoreOpenError(f"cannot open the database ({type(exc).__name__})") from exc
        except BaseException:
            conn.close()
            raise
        return conn

    def _move_aside(self) -> Path:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        backup = self._path.with_name(f"{self._path.name}.corrupt-{stamp}")
        try:
            for suffix in ("-wal", "-shm"):
                side = self._path.with_name(self._path.name + suffix)
                if side.exists():
                    side.replace(backup.with_name(backup.name + suffix))
            self._path.replace(backup)
        except OSError as exc:
            raise StoreOpenError("cannot move the corrupt database aside") from exc
        return backup

    def _run_sync[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        conn = self._conn
        if conn is None:
            raise StoreError("store is not open")
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = fn(conn)
            conn.execute("COMMIT")
        except BaseException as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(exc, sqlite3.Error):
                log.error("store operation failed (%s)", type(exc).__name__)
                raise StoreError(f"database operation failed ({type(exc).__name__})") from exc
            raise
        return result

    def _checkpoint_sync(self) -> None:
        conn = self._conn
        if conn is None:
            raise StoreError("store is not open")
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error as exc:
            log.warning("store WAL checkpoint failed (%s)", type(exc).__name__)
            raise StoreError(f"database checkpoint failed ({type(exc).__name__})") from exc

    def _close_sync(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
