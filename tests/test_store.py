"""M5.1: SQLite store, migrations, WAL, corruption recovery and serialised access."""

import asyncio
import logging
import sqlite3
import threading
from pathlib import Path

import pytest

from chromecastplaylist.core import errors, store
from chromecastplaylist.core.store import MIGRATIONS, SCHEMA_VERSION, Store, migrate, schema_version


def _columns(conn: sqlite3.Connection, table: str) -> list[tuple[object, ...]]:
    return [tuple(r) for r in conn.execute(f"PRAGMA table_info({table})")]


def _schema(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    rows = conn.execute("SELECT type, name, tbl_name FROM sqlite_master ORDER BY name").fetchall()
    return [tuple(r) for r in rows] + [
        (t, *_columns(conn, t)) for (kind, t, _) in rows if kind == "table"
    ]


def _raw(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path, isolation_level=None)


def _backups(directory: Path) -> list[Path]:
    return list(directory.glob("*.corrupt-*"))


async def _opened(path: Path) -> Store:
    s = Store(path)
    await s.open()
    return s


async def test_fresh_database_has_full_schema_wal_and_foreign_keys(tmp_path: Path) -> None:
    db = tmp_path / "sub" / "lib.sqlite3"
    s = await _opened(db)
    try:
        assert db.exists() and s.recovered_backup is None and s.wal_enabled

        def check(conn: sqlite3.Connection) -> tuple[int, str, int, set[str], set[str]]:
            return (
                schema_version(conn),
                conn.execute("PRAGMA journal_mode").fetchone()[0],
                conn.execute("PRAGMA foreign_keys").fetchone()[0],
                {r[1] for r in conn.execute("PRAGMA table_info(playlist)")},
                {r[1] for r in conn.execute("PRAGMA table_info(media)")},
            )

        version, mode, fk, playlist_cols, media_cols = await s.run(check)
        assert version == SCHEMA_VERSION == len(MIGRATIONS)
        assert mode == "wal" and fk == 1
        assert {
            "id",
            "name",
            "repeat_mode",
            "shuffle",
            "sort",
            "shuffle_order",
            "current_position",
            "stopped_at_s",
            "active",
        } == playlist_cols
        assert {"fingerprint", "last_path", "resume_pos_s", "subtitle_pref", "last_device"} <= (
            media_cols
        )
    finally:
        await s.close()


async def test_reopen_is_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    await s.run(lambda c: c.execute("INSERT INTO playlist(name) VALUES ('a')"))
    await s.close()
    with _raw(db) as conn:
        before = _schema(conn)
    for _ in range(2):
        s = await _opened(db)
        assert await s.run(lambda c: c.execute("SELECT name FROM playlist").fetchall()) == [("a",)]
        await s.close()
    with _raw(db) as conn:
        assert _schema(conn) == before and schema_version(conn) == SCHEMA_VERSION


def test_migrate_twice_does_nothing() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    assert migrate(conn) == SCHEMA_VERSION
    schema = _schema(conn)
    assert migrate(conn) == SCHEMA_VERSION and _schema(conn) == schema


@pytest.mark.parametrize("start", range(SCHEMA_VERSION))
async def test_upgrade_from_every_prior_version_keeps_data(tmp_path: Path, start: int) -> None:
    old = tmp_path / "old.sqlite3"
    with _raw(old) as conn:
        migrate(conn, MIGRATIONS[:start])
        assert schema_version(conn) == start
        if start >= 1:
            conn.execute("INSERT INTO media(id, fingerprint, last_path) VALUES (1, 'fp', 'a.mkv')")
            conn.execute("INSERT INTO playlist(id, name) VALUES (1, 'p')")
            if start >= 3:  # v3: an entry is a path
                conn.execute("INSERT INTO playlist_item VALUES (1, 1, 0, 'a.mkv', NULL)")
            else:
                conn.execute("INSERT INTO playlist_item VALUES (1, 1, 0)")
    s = await _opened(old)
    try:
        assert await s.run(schema_version) == SCHEMA_VERSION
        if start >= 1:
            rows = await s.run(
                lambda c: c.execute(
                    "SELECT m.fingerprint, p.name, p.sort, m.last_device FROM playlist_item i"
                    " JOIN media m ON m.id = i.media_id JOIN playlist p ON p.id = i.playlist_id"
                ).fetchall()
            )
            assert rows == [("fp", "p", None, None)]
    finally:
        await s.close()
    fresh = tmp_path / "fresh.sqlite3"
    await (await _opened(fresh)).close()
    with _raw(old) as a, _raw(fresh) as b:
        assert _schema(a) == _schema(b)


def test_failed_migration_rolls_back_to_previous_version() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    broken = (*MIGRATIONS, ("CREATE TABLE extra (x INTEGER)", "THIS IS NOT SQL"))
    with pytest.raises(errors.StoreMigrationError) as caught:
        migrate(conn, broken)
    assert caught.value.code == "store_migration_failed"
    assert "THIS" not in str(caught.value)
    assert schema_version(conn) == SCHEMA_VERSION
    assert not conn.in_transaction
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert "extra" not in names  # the half-done migration left nothing behind


async def test_failed_migration_at_open_keeps_file_and_data(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('k', 'v')"))
    await s.close()
    bad = Store(db, migrations=(*MIGRATIONS, ("ALTER TABLE nope ADD COLUMN x",)))
    with pytest.raises(errors.StoreMigrationError):
        await bad.open()
    await bad.close()
    assert _backups(tmp_path) == []  # a failed upgrade is not "corrupt"
    s = await _opened(db)
    try:
        assert await s.run(lambda c: c.execute("SELECT * FROM settings").fetchall()) == [("k", "v")]
    finally:
        await s.close()


async def test_newer_database_is_refused_and_untouched(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    with _raw(db) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    before = db.read_bytes()
    s = Store(db)
    with pytest.raises(errors.StoreTooNewError):
        await s.open()
    await s.close()
    assert db.read_bytes() == before
    assert _backups(tmp_path) == []


async def test_not_a_database_is_backed_up_and_replaced(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    junk = b"this is not an sqlite file\n" * 500
    db.write_bytes(junk)
    (tmp_path / "lib.sqlite3-wal").write_bytes(b"junk wal")
    s = await _opened(db)
    try:
        backup = s.recovered_backup
        assert backup is not None and backup.parent == tmp_path
        assert backup.name.startswith("lib.sqlite3.corrupt-")
        assert backup.read_bytes() == junk
        # The junk WAL is not checked: SQLite deletes a WAL that belongs to no readable database
        # when the checking connection closes (see the store module docstring).
        assert await s.run(schema_version) == SCHEMA_VERSION
    finally:
        await s.close()


async def test_damaged_pages_are_backed_up_and_replaced(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    await s.run(
        lambda c: c.executemany(
            "INSERT INTO settings VALUES (?, ?)", [(f"k{i}", "v" * 200) for i in range(500)]
        )
    )
    await s.close()
    data = bytearray(db.read_bytes())
    page = 4096
    assert len(data) > 4 * page
    data[page : 3 * page] = b"\xff" * (2 * page)  # wipe pages 2 and 3, keep the header
    db.write_bytes(bytes(data))
    s = await _opened(db)
    try:
        assert s.recovered_backup is not None and s.recovered_backup.exists()
        assert await s.run(lambda c: c.execute("SELECT count(*) FROM settings").fetchone()) == (0,)
    finally:
        await s.close()


async def test_locked_database_is_an_open_error_not_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "BUSY_TIMEOUT_MS", 100)
    db = tmp_path / "lib.sqlite3"
    holder = _raw(db)
    holder.execute("BEGIN EXCLUSIVE")
    holder.execute("CREATE TABLE t (x)")
    try:
        s = Store(db)
        with pytest.raises(errors.StoreOpenError) as caught:
            await s.open()
        await s.close()
        assert caught.value.code == "store_open_failed"
        assert _backups(tmp_path) == []
    finally:
        holder.execute("ROLLBACK")
        holder.close()


async def test_unwritable_directory_is_an_open_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    s = Store(blocker / "lib.sqlite3")
    with pytest.raises(errors.StoreOpenError):
        await s.open()
    await s.close()


async def test_run_rolls_back_on_exception(tmp_path: Path) -> None:
    s = await _opened(tmp_path / "lib.sqlite3")
    try:

        def half(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT INTO settings VALUES ('a', '1')")
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            await s.run(half)

        def bad_sql(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT INTO settings VALUES ('b', '2')")
            conn.execute("INSERT INTO settings VALUES ('b', '3')")  # primary key clash

        with pytest.raises(errors.StoreError) as caught:
            await s.run(bad_sql)
        assert type(caught.value) is errors.StoreError
        assert "UNIQUE" not in str(caught.value)  # no SQLite text in the error
        assert await s.run(lambda c: c.execute("SELECT * FROM settings").fetchall()) == []
    finally:
        await s.close()


_ITEM_SQL = "INSERT INTO playlist_item (playlist_id, media_id, position, path) VALUES (?, ?, ?, ?)"


async def test_foreign_keys_cascade(tmp_path: Path) -> None:
    s = await _opened(tmp_path / "lib.sqlite3")
    try:

        def setup(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT INTO media(id, fingerprint, last_path) VALUES (1, 'f', 'a')")
            conn.execute("INSERT INTO playlist(id, name) VALUES (1, 'p')")
            conn.execute(_ITEM_SQL, (1, 1, 0, "a"))

        await s.run(setup)
        with pytest.raises(errors.StoreError):
            await s.run(lambda c: c.execute(_ITEM_SQL, (9, 1, 0, "a")))
        await s.run(lambda c: c.execute("DELETE FROM playlist WHERE id = 1"))
        assert await s.run(lambda c: c.execute("SELECT * FROM playlist_item").fetchall()) == []
    finally:
        await s.close()


async def test_concurrent_writers_are_serialised_on_one_thread(tmp_path: Path) -> None:
    s = await _opened(tmp_path / "lib.sqlite3")
    threads: set[str] = set()
    await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('n', '0')"))

    def bump(conn: sqlite3.Connection) -> None:
        threads.add(threading.current_thread().name)
        (value,) = conn.execute("SELECT value FROM settings WHERE key = 'n'").fetchone()
        conn.execute("UPDATE settings SET value = ? WHERE key = 'n'", (str(int(value) + 1),))

    def other_thread() -> None:  # a second event loop in a second thread uses the same store
        async def many() -> None:
            await asyncio.gather(*(s.run(bump) for _ in range(100)))

        asyncio.run(many())

    try:
        worker = threading.Thread(target=other_thread)
        worker.start()
        await asyncio.gather(*(s.run(bump) for _ in range(100)))
        await asyncio.to_thread(worker.join)
        value = await s.run(lambda c: c.execute("SELECT value FROM settings").fetchone())
        assert value == ("200",)
        assert len(threads) == 1 and next(iter(threads)).startswith("store")
    finally:
        await s.close()


async def test_closed_or_unopened_store_raises_store_error(tmp_path: Path) -> None:
    s = Store(tmp_path / "lib.sqlite3")
    with pytest.raises(errors.StoreError):
        await s.run(schema_version)
    await s.open()
    await s.close()
    await s.close()  # twice is fine
    with pytest.raises(errors.StoreError):
        await s.run(schema_version)


def test_default_path_is_in_data_dir() -> None:
    from chromecastplaylist.core import paths

    assert store.default_db_path() == paths.data_dir() / "library.sqlite3"


# ----------------------------------------------------------------------
# M5.1 tester attacks on the SQLite store: rollback, corruption, locks, close races.


def _master(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY 2")]


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def test_failure_on_last_statement_rolls_back_whole_version() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    before = _master(conn)
    bad = (("CREATE TABLE a (x)", "CREATE TABLE b (x)", "CREATE INDEX i ON missing(x)"),)
    with pytest.raises(errors.StoreMigrationError):
        migrate(conn, bad)
    assert schema_version(conn) == 0 and _master(conn) == before and not conn.in_transaction


def test_multi_version_upgrade_where_last_fails_stays_at_previous_version(tmp_path: Path) -> None:
    db = tmp_path / "x.sqlite3"
    conn = _raw(db)
    broken = (*MIGRATIONS[:1], ("ALTER TABLE playlist ADD COLUMN sort TEXT", "ALTER TABLE nope"))
    with pytest.raises(errors.StoreMigrationError):
        migrate(conn, broken)
    assert schema_version(conn) == 1 and not conn.in_transaction
    cols = {r[1] for r in conn.execute("PRAGMA table_info(playlist)")}
    assert "sort" not in cols
    conn.close()
    # usable afterwards with the real migrations
    conn = _raw(db)
    assert migrate(conn) == SCHEMA_VERSION
    conn.close()


async def test_too_new_leaves_no_wal_and_no_sidecars(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    with _raw(db) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    before = db.read_bytes()
    for _ in range(2):
        s = Store(db)
        with pytest.raises(errors.StoreTooNewError) as caught:
            await s.open()
        await s.close()
        assert caught.value.code == "store_too_new"
    assert db.read_bytes() == before
    assert _names(tmp_path) == ["lib.sqlite3"]


async def test_zero_byte_file_is_just_created(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    db.write_bytes(b"")
    s = await _opened(db)
    try:
        assert s.recovered_backup is None and _backups(tmp_path) == []
        assert await s.run(schema_version) == SCHEMA_VERSION
    finally:
        await s.close()


async def test_zeroed_header_is_recovered(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('k', 'v')"))
    await s.close()
    data = bytearray(db.read_bytes())
    data[:100] = bytes(100)
    db.write_bytes(bytes(data))
    s = await _opened(db)
    try:
        assert s.recovered_backup is not None and s.recovered_backup.read_bytes() == bytes(data)
        assert await s.run(lambda c: c.execute("SELECT count(*) FROM settings").fetchone()) == (0,)
    finally:
        await s.close()


async def test_truncated_file_never_loses_the_original_bytes(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    await s.run(
        lambda c: c.executemany(
            "INSERT INTO settings VALUES (?, ?)", [(f"k{i}", "v" * 200) for i in range(300)]
        )
    )
    await s.close()
    data = db.read_bytes()
    cut = data[: len(data) // 2 + 123]  # mid-page truncation
    db.write_bytes(cut)
    s = await _opened(db)
    try:
        # SQLite may open a truncated file without noticing; either outcome must keep data safe.
        if s.recovered_backup is not None:
            assert s.recovered_backup.read_bytes() == cut
        assert await s.run(schema_version) == SCHEMA_VERSION
    finally:
        await s.close()


async def test_directory_in_place_of_file_is_open_error_and_kept(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    db.mkdir()
    (db / "keep.txt").write_text("x")
    s = Store(db)
    with pytest.raises(errors.StoreOpenError):
        await s.open()
    await s.close()
    assert (db / "keep.txt").read_text() == "x" and _backups(tmp_path) == []


async def test_symlinked_database_works(tmp_path: Path) -> None:
    real = tmp_path / "real.sqlite3"
    link = tmp_path / "link.sqlite3"
    link.symlink_to(real)
    s = await _opened(link)
    await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('k', 'v')"))
    await s.close()
    assert real.exists() and link.is_symlink()
    s = await _opened(link)
    try:
        assert await s.run(lambda c: c.execute("SELECT * FROM settings").fetchall()) == [("k", "v")]
    finally:
        await s.close()


async def test_committed_wal_data_survives_reopen_without_clean_close(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('k', 'v')"))
    assert (tmp_path / "lib.sqlite3-wal").exists()  # WAL really in use
    # a second process-like connection sees the commit before the first one closes
    with _raw(db) as other:
        assert other.execute("SELECT * FROM settings").fetchall() == [("k", "v")]
    await s.close()


async def test_run_during_foreign_write_lock_is_store_error_not_hang(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    await s.run(lambda c: c.execute("PRAGMA busy_timeout = 100"))  # keep the test fast
    holder = _raw(db)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(errors.StoreError) as caught:
            await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('a', '1')"))
        assert type(caught.value) is errors.StoreError
        assert "locked" not in str(caught.value).lower()
        holder.execute("ROLLBACK")
        assert await s.run(schema_version) == SCHEMA_VERSION  # store still usable
    finally:
        holder.close()
        await s.close()


async def test_base_exception_in_fn_rolls_back(tmp_path: Path) -> None:
    s = await _opened(tmp_path / "lib.sqlite3")
    try:

        def die(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT INTO settings VALUES ('a', '1')")
            raise KeyboardInterrupt

        # run_in_executor turns a BaseException in the worker into a future exception
        with pytest.raises(KeyboardInterrupt):
            await s.run(die)
        assert await s.run(lambda c: c.execute("SELECT * FROM settings").fetchall()) == []
        assert await s.run(lambda c: c.in_transaction) is True  # inside run's own transaction
        assert await s.run(schema_version) == SCHEMA_VERSION
    finally:
        await s.close()


async def test_cancelled_waiter_does_not_corrupt_state(tmp_path: Path) -> None:
    s = await _opened(tmp_path / "lib.sqlite3")
    gate = threading.Event()
    try:

        def slow(conn: sqlite3.Connection) -> None:
            gate.wait(5)
            conn.execute("INSERT INTO settings VALUES ('slow', '1')")

        task = asyncio.create_task(s.run(slow))
        await asyncio.sleep(0.05)
        task.cancel()
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        rows = await s.run(lambda c: c.execute("SELECT key FROM settings").fetchall())
        assert rows == [("slow",)]  # fn still finished on the store thread, committed whole
        await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('after', '1')"))
    finally:
        gate.set()
        await s.close()


async def test_close_with_runs_in_flight_completes_queued_and_rejects_later(
    tmp_path: Path,
) -> None:
    s = await _opened(tmp_path / "lib.sqlite3")
    await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('n', '0')"))

    def bump(conn: sqlite3.Connection) -> None:
        (v,) = conn.execute("SELECT value FROM settings WHERE key='n'").fetchone()
        conn.execute("UPDATE settings SET value=? WHERE key='n'", (str(int(v) + 1),))

    queued = [asyncio.ensure_future(s.run(bump)) for _ in range(50)]
    await asyncio.sleep(0)  # let them be submitted
    closing = asyncio.ensure_future(s.close())
    await asyncio.sleep(0)
    with pytest.raises(errors.StoreError):
        await s.run(bump)
    await asyncio.gather(*queued, closing)
    assert s._conn is None
    reopen = Store(tmp_path / "lib.sqlite3")
    await reopen.open()
    try:
        assert await reopen.run(lambda c: c.execute("SELECT value FROM settings").fetchone()) == (
            "50",
        )
    finally:
        await reopen.close()


async def test_close_does_not_leave_store_threads(tmp_path: Path) -> None:
    before = {t.name for t in threading.enumerate()}
    s = await _opened(tmp_path / "lib.sqlite3")
    await s.close()
    after = {t.name for t in threading.enumerate() if t.name.startswith("store")}
    assert after <= before


async def test_many_threads_many_loops_no_lost_updates(tmp_path: Path) -> None:
    s = await _opened(tmp_path / "lib.sqlite3")
    await s.run(lambda c: c.execute("INSERT INTO settings VALUES ('n', '0')"))
    names: set[str] = set()

    def bump(conn: sqlite3.Connection) -> None:
        names.add(threading.current_thread().name)
        (v,) = conn.execute("SELECT value FROM settings WHERE key='n'").fetchone()
        conn.execute("UPDATE settings SET value=? WHERE key='n'", (str(int(v) + 1),))

    def loop_thread() -> None:
        async def many() -> None:
            await asyncio.gather(*(s.run(bump) for _ in range(60)))

        asyncio.run(many())

    try:
        workers = [threading.Thread(target=loop_thread) for _ in range(6)]
        for w in workers:
            w.start()
        await asyncio.gather(*(s.run(bump) for _ in range(60)))
        for w in workers:
            await asyncio.to_thread(w.join)
        assert await s.run(lambda c: c.execute("SELECT value FROM settings").fetchone()) == ("420",)
        assert len(names) == 1
    finally:
        await s.close()


async def test_errors_and_logs_leak_no_sqlite_text_or_paths(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    secret_dir = tmp_path / "private-dir-xyz"
    db = secret_dir / "lib.sqlite3"
    s = await _opened(db)
    try:
        with pytest.raises(errors.StoreError) as caught:
            await s.run(lambda c: c.execute("SELECT * FROM no_such_table"))
        text = str(caught.value)
        assert "no_such_table" not in text and "no such" not in text.lower()
        assert "private-dir-xyz" not in text
        with pytest.raises(errors.StoreMigrationError) as mig:
            migrate(sqlite3.connect(":memory:", isolation_level=None), (("SELECT bad syntax",),))
        assert "bad syntax" not in str(mig.value)
    finally:
        await s.close()
    db.write_bytes(b"garbage" * 1000)
    s = await _opened(db)
    await s.close()
    blob = "\n".join(r.getMessage() for r in caplog.records)
    assert "private-dir-xyz" not in blob and str(tmp_path) not in blob
    assert "no_such_table" not in blob and "no such table" not in blob.lower()


def test_user_text_covers_all_store_codes() -> None:
    for cls in (
        errors.StoreError,
        errors.StoreOpenError,
        errors.StoreMigrationError,
        errors.StoreTooNewError,
    ):
        assert cls.code in errors.USER_TEXT
        assert "sqlite" not in errors.USER_TEXT[cls.code].lower()


async def test_checkpoint_flushes_wal_and_keeps_store_usable(tmp_path: Path) -> None:
    db = tmp_path / "lib.sqlite3"
    s = await _opened(db)
    try:
        await s.run(lambda c: c.execute("INSERT INTO settings(key, value) VALUES ('k1', 'v1')"))
        await s.checkpoint()
        wal = db.with_name(db.name + "-wal")
        if s.wal_enabled and wal.exists():
            assert wal.stat().st_size == 0
        # Store remains open and writable after checkpoint (for power-off error recovery).
        await s.run(lambda c: c.execute("INSERT INTO settings(key, value) VALUES ('k2', 'v2')"))
        rows = await s.run(
            lambda c: c.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
        )
        assert rows == [("k1", "v1"), ("k2", "v2")]
    finally:
        await s.close()
    with pytest.raises(errors.StoreError):
        await s.checkpoint()
