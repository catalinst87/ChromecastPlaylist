"""M5.2: pure playlist edits, shuffle, repeat stepping, and the store functions."""

import itertools
import json
import random
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import playlists as pl
from chromecastplaylist.core.errors import (
    InvalidDataError,
    PlaylistItemNotFoundError,
    StoreMigrationError,
)
from chromecastplaylist.core.models import PlaylistItem
from chromecastplaylist.core.playlists import Playlist, RepeatMode, SortKey
from chromecastplaylist.core.store import MIGRATIONS, migrate

OFF, ALL, ONE = RepeatMode.OFF, RepeatMode.ALL, RepeatMode.ONE


def rng(seed: int) -> random.Random:
    return random.Random(seed)  # noqa: S311  # play order, not security


def item(n: int | str, path: str | None = None, **kw: object) -> PlaylistItem:
    return PlaylistItem(str(n), Path(path or f"/m/{n}.mkv"), **kw)  # type: ignore[arg-type]


def playlist(count: int, **kw: object) -> Playlist:
    return Playlist("1", "P", tuple(item(n) for n in range(count)), **kw)  # type: ignore[arg-type]


def ids(items: tuple[PlaylistItem, ...]) -> list[str]:
    return [x.item_id for x in items]


# ---- invariants ----------------------------------------------------------------------------


def test_duplicate_item_ids_and_bad_shuffle_orders_are_rejected() -> None:
    with pytest.raises(InvalidDataError):
        Playlist("1", "P", (item(1), item(1, "/other.mkv")))
    with pytest.raises(InvalidDataError):
        playlist(3, shuffle_order=("0", "1"))
    with pytest.raises(InvalidDataError):
        playlist(2, shuffle_order=("0", "0"))
    with pytest.raises(InvalidDataError):
        playlist(2, shuffle_order=("0", "9"))


@pytest.mark.parametrize("name", ["", "   ", "x" * 201])
def test_check_name_rejects(name: str) -> None:
    with pytest.raises(InvalidDataError):
        pl.check_name("n", name)


def test_new_items_have_unique_ids() -> None:
    assert len({pl.new_item(Path("/a")).item_id for _ in range(1000)}) == 1000


# ---- add / play next / remove / move -------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        (None, ["0", "1", "2", "a", "b"]),
        ("0", ["a", "b", "0", "1", "2"]),
        ("2", ["0", "1", "a", "b", "2"]),
    ],
)
def test_add_inserts_before_an_item_or_at_the_end(before: str | None, expected: list[str]) -> None:
    out = pl.add(playlist(3, sort=SortKey.TITLE), [item("a"), item("b")], before=before, rng=rng(0))
    assert ids(out.items) == expected
    assert out.sort is None


def test_add_before_unknown_item_fails() -> None:
    with pytest.raises(PlaylistItemNotFoundError):
        pl.add(playlist(2), [item("a")], before="nope", rng=rng(0))


def test_add_while_shuffled_never_lands_before_the_current_item() -> None:
    base = pl.set_shuffle(playlist(10), True, "4", rng(1))
    for seed in range(50):
        out = pl.add(base, [item("a"), item("b")], current="4", rng=rng(seed))
        order = list(out.shuffle_order or ())
        assert order[0] == "4"
        assert order.index("a") > 0 and order.index("b") > 0
        assert ids(out.items)[-2:] == ["a", "b"]  # manual order: appended


@pytest.mark.parametrize(
    ("current", "expected"),
    [(None, ["a", "0", "1", "2"]), ("0", ["0", "a", "1", "2"]), ("2", ["0", "1", "2", "a"])],
)
def test_play_next_goes_right_after_the_current_item(
    current: str | None, expected: list[str]
) -> None:
    assert ids(pl.play_next(playlist(3), [item("a")], current).items) == expected


def test_play_next_while_shuffled_is_next_in_play_order() -> None:
    base = pl.set_shuffle(playlist(6), True, "3", rng(2))
    out = pl.play_next(base, [item("a"), item("b")], "3")
    assert list(out.shuffle_order or ())[:3] == ["3", "a", "b"]
    assert ids(out.items) == ["0", "1", "2", "3", "a", "b", "4", "5"]


def test_remove_drops_from_both_orders_and_unknown_ids_change_nothing() -> None:
    base = pl.set_shuffle(playlist(4, sort=SortKey.PATH), True, None, rng(3))
    out = pl.remove(base, ["1", "3"])
    assert ids(out.items) == ["0", "2"]
    assert set(out.shuffle_order or ()) == {"0", "2"}
    assert out.sort is SortKey.PATH  # still in order
    with pytest.raises(PlaylistItemNotFoundError):
        pl.remove(base, ["1", "nope"])


@pytest.mark.parametrize(
    ("moving", "before", "expected"),
    [
        (["3"], "0", ["3", "0", "1", "2", "4"]),
        (["0"], None, ["1", "2", "3", "4", "0"]),
        (["4", "1"], "3", ["0", "2", "1", "4", "3"]),  # moved items keep their manual order
        (["1", "2"], "3", ["0", "1", "2", "3", "4"]),  # no change
    ],
)
def test_move(moving: list[str], before: str | None, expected: list[str]) -> None:
    out = pl.move(playlist(5), moving, before)
    assert ids(out.items) == expected


def test_move_keeps_sort_only_when_nothing_changed_and_rejects_bad_targets() -> None:
    sorted_pl = playlist(3, sort=SortKey.TITLE)
    assert pl.move(sorted_pl, ["1"], "2").sort is SortKey.TITLE
    assert pl.move(sorted_pl, ["2"], "0").sort is None
    with pytest.raises(InvalidDataError):
        pl.move(sorted_pl, ["1"], "1")
    with pytest.raises(PlaylistItemNotFoundError):
        pl.move(sorted_pl, ["1"], "nope")
    with pytest.raises(PlaylistItemNotFoundError):
        pl.move(sorted_pl, ["nope"], None)


def test_move_does_not_change_a_shuffled_play_order() -> None:
    base = pl.set_shuffle(playlist(5), True, None, rng(4))
    assert pl.move(base, ["4"], "0").shuffle_order == base.shuffle_order


# ---- sort / dedupe -------------------------------------------------------------------------


def test_natural_title_sort() -> None:
    titles = ["Ep 10", "ep 2", "Ep 1", "Ep 002b", "Ep 0010", "Ep 99999999999999999999999", "Ep"]
    p = Playlist("1", "P", tuple(item(i, f"/m/{t}.mkv") for i, t in enumerate(titles)))
    out = pl.sort_items(p, SortKey.TITLE)
    assert [x.display_title for x in out.items] == [
        "Ep",
        "Ep 1",
        "ep 2",
        "Ep 002b",
        "Ep 10",
        "Ep 0010",
        "Ep 99999999999999999999999",
    ]
    assert out.sort is SortKey.TITLE


def test_path_and_duration_sort() -> None:
    p = Playlist(
        "1",
        "P",
        (
            item("a", "/b/1.mkv", duration=30.0),
            item("b", "/a/2.mkv"),
            item("c", "/a/10.mkv", duration=5.0),
            item("d", "/a/1.mkv", duration=30.0),
        ),
    )
    assert ids(pl.sort_items(p, SortKey.PATH).items) == ["d", "b", "c", "a"]
    assert ids(pl.sort_items(p, SortKey.DURATION).items) == [
        "c",
        "a",
        "d",
        "b",
    ]  # stable, None last


def test_duplicate_ids_by_path_or_fingerprint_keeps_the_first() -> None:
    items = (
        item("a", "/x.mkv"),
        item("b", "/y.mkv", fingerprint="F"),
        item("c", "/x.mkv"),
        item("d", "/moved/y.mkv", fingerprint="F"),
        item("e", "/z.mkv"),
    )
    assert pl.duplicate_ids(items) == ("c", "d")


# ---- shuffle -------------------------------------------------------------------------------


def test_shuffle_puts_the_current_item_first_and_off_restores_manual_order() -> None:
    base = playlist(20, repeat=ALL)
    on = pl.set_shuffle(base, True, "7", rng(5))
    assert on.shuffle and (on.shuffle_order or ())[0] == "7"
    assert on.items == base.items
    assert ids(on.play_order()) == list(on.shuffle_order or ())
    off = pl.set_shuffle(on, False, "7", rng(5))
    assert off == base


# ---- step (Next / Previous / auto-advance) -------------------------------------------------


@pytest.mark.parametrize(
    ("length", "index", "delta", "repeat", "auto", "expected"),
    [
        (0, None, 1, ALL, False, None),
        (3, None, 1, OFF, False, 0),
        (3, None, -1, OFF, False, 0),
        (3, 0, 1, OFF, False, 1),
        (3, 2, 1, OFF, False, None),
        (3, 2, 1, OFF, True, None),
        (3, 0, -1, OFF, False, 0),
        (3, 2, 1, ALL, False, 0),
        (3, 0, -1, ALL, False, 2),
        (3, 2, 1, ALL, True, 0),
        (3, 1, 1, ONE, True, 1),
        (3, 2, 1, ONE, False, 0),
        (3, 0, -1, ONE, False, 2),
        (1, 0, 1, ALL, False, 0),
    ],
)
def test_step(
    length: int, index: int | None, delta: int, repeat: RepeatMode, auto: bool, expected: int | None
) -> None:
    assert pl.step(length, index, delta, repeat, auto=auto) == expected


# ---- properties ----------------------------------------------------------------------------

sizes = st.integers(min_value=0, max_value=40)


@given(n=sizes, seed=st.integers(), current=st.integers(min_value=-1, max_value=40))
def test_property_shuffle_never_drops_or_duplicates(n: int, seed: int, current: int) -> None:
    base = playlist(n)
    cur = str(current) if 0 <= current < n else None
    on = pl.set_shuffle(base, True, cur, rng(seed))
    order = on.shuffle_order or ()
    assert len(order) == n and sorted(order) == sorted(ids(base.items))
    assert sorted(ids(on.play_order())) == sorted(ids(base.items))
    if cur is not None:
        assert order[0] == cur
    assert pl.set_shuffle(on, False, cur, rng(seed)).items == base.items


@given(n=st.integers(min_value=1, max_value=30), data=st.data())
def test_property_move_is_stable(n: int, data: st.DataObject) -> None:
    base = playlist(n)
    all_ids = ids(base.items)
    moving = data.draw(st.lists(st.sampled_from(all_ids), min_size=1, unique=True))
    others = [i for i in all_ids if i not in moving]
    before = data.draw(st.none() | st.sampled_from(others)) if others else None
    out = ids(pl.move(base, moving, before).items)
    assert sorted(out) == sorted(all_ids)
    assert [i for i in out if i in moving] == [i for i in all_ids if i in moving]
    assert [i for i in out if i not in moving] == others
    block = out.index(next(i for i in all_ids if i in moving))
    assert out[block : block + len(moving)] == [i for i in all_ids if i in moving]
    if before is None:
        assert out[-len(moving) :] == [i for i in all_ids if i in moving]
    else:
        assert out[block + len(moving)] == before


@given(titles=st.lists(st.sampled_from(["a", "B", "a 2", "a 10", "c"]), max_size=20))
def test_property_sort_is_stable(titles: list[str]) -> None:
    p = Playlist("1", "P", tuple(item(i, f"/m/{t}.mkv") for i, t in enumerate(titles)))
    out = pl.sort_items(p, SortKey.TITLE).items
    for a, b in itertools.pairwise(out):
        ka, kb = pl.natural_key(a.display_title), pl.natural_key(b.display_title)
        assert ka < kb or (ka == kb and int(a.item_id) < int(b.item_id))


operations = st.lists(
    st.tuples(
        st.sampled_from(
            ["add", "next", "remove", "move", "sort", "dedupe", "shuffle", "unshuffle"]
        ),
        st.integers(min_value=0, max_value=10_000),
    ),
    max_size=25,
)


@given(ops=operations, seed=st.integers())
def test_property_any_edit_sequence_keeps_the_invariants(
    ops: list[tuple[str, int]], seed: int
) -> None:
    gen = rng(seed)
    p = playlist(5)
    expected = set(ids(p.items))  # model: which items must be in the playlist
    for n, (op, k) in enumerate(ops):
        current_ids = ids(p.items)
        current = current_ids[k % len(current_ids)] if current_ids else None
        fresh = [item(f"n{n}-{j}", f"/m/{k % 3}.mkv") for j in range(1 + k % 3)]
        match op:
            case "add":
                p = pl.add(p, fresh, current=current, rng=gen)
                expected |= set(ids(tuple(fresh)))
            case "next":
                p = pl.play_next(p, fresh, current)
                expected |= set(ids(tuple(fresh)))
            case "remove" if current is not None:
                p = pl.remove(p, [current])
                expected.discard(current)
            case "move" if len(current_ids) > 1:
                target = current_ids[(k + 1) % len(current_ids)]
                p = pl.move(p, [current_ids[k % len(current_ids)]], target)
            case "sort":
                p = pl.sort_items(p, list(SortKey)[k % 3])
            case "dedupe":
                dupes = pl.duplicate_ids(p.items)
                p = pl.remove(p, dupes)
                expected -= set(dupes)
            case "shuffle":
                p = pl.set_shuffle(p, True, current, gen)
            case "unshuffle":
                manual = p.items
                p = pl.set_shuffle(p, False, current, gen)
                assert p.items == manual  # off restores the manual order
        # constructing re-checks unique ids and the permutation (Playlist.__post_init__)
        Playlist(p.playlist_id, p.name, p.items, p.repeat, p.shuffle_order, p.sort)
        assert set(ids(p.items)) == expected and len(p.items) == len(expected)
        assert sorted(ids(p.play_order())) == sorted(ids(p.items))


# ---- store functions -----------------------------------------------------------------------


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c)
    yield c
    c.close()


def test_store_round_trip(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO media (id, fingerprint, last_path, duration_s) VALUES (5, 'F', 'x', 12.5)"
    )
    first = pl.create_playlist(conn, "Films")
    second = pl.create_playlist(conn, "Other")
    weird = Path(b"/m/caf\xe9.mkv".decode("utf-8", "surrogateescape"))  # not UTF-8 on disk
    items = (
        item("a", "/m/é ☃.mkv", title="T"),
        item("b", fingerprint="F"),
        PlaylistItem("c", weird),
    )
    saved = Playlist(first, "Films 2", items, ALL, ("c", "a", "b"), SortKey.PATH)
    pl.save_playlist(conn, saved)
    loaded = pl.load_playlists(conn)
    assert [(p.playlist_id, p.name, reshuffle) for p, reshuffle in loaded] == [
        (first, "Films 2", False),  # schema v5 stores the order: no new one needed
        (second, "Other", False),
    ]
    back = loaded[0][0]
    assert back.repeat is ALL and back.sort is SortKey.PATH
    assert back.shuffle_order is not None
    assert [back.items[back.index_of(i) or 0].path for i in back.shuffle_order] == [
        weird,
        Path("/m/é ☃.mkv"),
        items[1].path,
    ]
    assert [x.path for x in back.items] == [x.path for x in items]
    assert back.items[0].title == "T"
    assert (back.items[1].fingerprint, back.items[1].duration) == ("F", 12.5)  # linked media row
    assert len({x.item_id for x in back.items}) == 3
    pl.delete_playlist(conn, first)
    assert [p.playlist_id for p, _ in pl.load_playlists(conn)] == [second]
    assert conn.execute("SELECT COUNT(*) FROM playlist_item").fetchone() == (0,)


def test_save_of_a_missing_playlist_is_a_database_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.Error):
        pl.save_playlist(conn, Playlist("99", "Gone"))


def test_load_tolerates_unknown_modes_and_blank_names(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO playlist (id, name, repeat_mode, shuffle, sort) VALUES (3, NULL, 'x', 1, 'y')"
    )
    ((p, shuffled),) = pl.load_playlists(conn)
    assert (p.name, p.repeat, p.sort, shuffled) == ("Playlist 3", OFF, None, True)


def test_watched_media(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO media (fingerprint, last_path, watched) VALUES ('A', '/w.mkv', 1)")
    conn.execute("INSERT INTO media (fingerprint, last_path, watched) VALUES ('B', '/u.mkv', 0)")
    assert pl.watched_media(conn) == (frozenset({Path("/w.mkv")}), frozenset({"A"}))


def test_migration_3_keeps_existing_entries() -> None:
    from chromecastplaylist.core.store import MIGRATIONS

    c = sqlite3.connect(":memory:", isolation_level=None)
    migrate(c, MIGRATIONS[:2])
    c.execute("INSERT INTO media (id, fingerprint, last_path) VALUES (1, 'F', '/a.mkv')")
    c.execute("INSERT INTO playlist (id, name) VALUES (1, 'p')")
    c.execute("INSERT INTO playlist_item VALUES (1, 1, 0)")
    migrate(c)
    ((p, _),) = pl.load_playlists(c)
    assert [(x.path, x.fingerprint) for x in p.items] == [(Path("/a.mkv"), "F")]
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("DELETE FROM media")  # entries outlive their media row
    ((p, _),) = pl.load_playlists(c)
    assert [(x.path, x.fingerprint) for x in p.items] == [(Path("/a.mkv"), None)]


# ---- schema v4: playlist ids are never reused ---------------------------------------------


def _seed(c: sqlite3.Connection, version: int) -> None:
    """Playlists 1, 2 and 7 (a gap), media 1, entries in 1 and 7; columns of ``version``."""
    c.execute("INSERT INTO media (id, fingerprint, last_path) VALUES (1, 'F', '/a.mkv')")
    for pid in (1, 2, 7):
        c.execute(
            "INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (?, ?, 'all', 1)",
            (pid, f"p{pid}"),
        )
    if version >= 2:
        c.execute("UPDATE playlist SET sort = 'title' WHERE id = 7")
    for pid, pos in ((1, 0), (7, 0), (7, 1)):
        if version >= 3:
            c.execute(
                "INSERT INTO playlist_item (playlist_id, media_id, position, path)"
                " VALUES (?, 1, ?, '/a.mkv')",
                (pid, pos),
            )
        else:
            c.execute("INSERT INTO playlist_item VALUES (?, 1, ?)", (pid, pos))


@pytest.mark.parametrize("version", [1, 2, 3])
def test_migration_4_keeps_ids_rows_and_foreign_keys(version: int) -> None:
    from chromecastplaylist.core.store import MIGRATIONS

    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, MIGRATIONS[:version])
    _seed(c, version)
    migrate(c)
    assert c.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),)
    loaded = {p.playlist_id: p for p, _ in pl.load_playlists(c)}
    assert sorted(loaded) == ["1", "2", "7"]
    assert loaded["7"].repeat is ALL and loaded["7"].sort is (
        SortKey.TITLE if version >= 2 else None
    )
    assert [len(p.items) for p in loaded.values()] == [1, 0, 2]
    assert loaded["1"].items[0].fingerprint == "F"
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
    assert not {"playlist_v4", "playlist_item_v4"} & names and "playlist_item_media" in names
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    # foreign keys still point at playlist: cascade on delete, rejection of unknown ids
    pl.delete_playlist(c, "7")
    assert c.execute("SELECT COUNT(*) FROM playlist_item").fetchone() == (1,)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO playlist_item (playlist_id, position, path) VALUES (99, 0, '/x')")
    c.execute("DELETE FROM media")
    assert c.execute("SELECT media_id FROM playlist_item").fetchall() == [(None,)]
    # the sequence starts above the highest id, deleted or not
    assert pl.create_playlist(c, "new") == "8"
    pl.delete_playlist(c, "8")
    assert pl.create_playlist(c, "newer") == "9"


def test_failed_migration_4_rolls_back_to_version_3() -> None:
    from chromecastplaylist.core.store import MIGRATIONS, StoreMigrationError

    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, MIGRATIONS[:3])
    _seed(c, 3)
    schema = sorted(c.execute("SELECT name, sql FROM sqlite_master").fetchall(), key=str)
    rows = (
        c.execute("SELECT * FROM playlist ORDER BY id").fetchall(),
        c.execute("SELECT * FROM playlist_item ORDER BY 1, 3").fetchall(),
    )
    broken = (*MIGRATIONS[:3], (*MIGRATIONS[3], "SELECT * FROM table_that_is_not_there"))
    with pytest.raises(StoreMigrationError):
        migrate(c, broken)
    assert c.execute("PRAGMA user_version").fetchone() == (3,)
    assert sorted(c.execute("SELECT name, sql FROM sqlite_master").fetchall(), key=str) == schema
    assert (
        c.execute("SELECT * FROM playlist ORDER BY id").fetchall(),
        c.execute("SELECT * FROM playlist_item ORDER BY 1, 3").fetchall(),
    ) == rows
    migrate(c)  # the real migration works afterwards
    assert c.execute("SELECT COUNT(*) FROM playlist_item").fetchone() == (3,)


def test_migration_4_applies_the_foreign_key_actions_to_dangling_rows() -> None:
    """A v3 file written with foreign keys off must still upgrade (with them on)."""
    from chromecastplaylist.core.store import MIGRATIONS

    c = sqlite3.connect(":memory:", isolation_level=None)
    migrate(c, MIGRATIONS[:3])
    _seed(c, 3)
    c.execute(
        "INSERT INTO playlist_item (playlist_id, media_id, position, path) VALUES (5, 1, 0, '/o')"
    )
    c.execute(
        "INSERT INTO playlist_item (playlist_id, media_id, position, path) VALUES (2, 9, 0, '/m')"
    )
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c)
    rows = c.execute(
        "SELECT playlist_id, media_id FROM playlist_item ORDER BY playlist_id, position"
    ).fetchall()
    assert rows == [(1, 1), (2, None), (7, 1), (7, 1)]
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []


# ----------------------------------------------------------------------
# M5.2 tester: adversarial checks (pure edits, wire decoding, store migration v3).

SECRET = "/home/user/very-secret-dir/zzz-needle"  # noqa: S105


def mk(count: int, **kw: object) -> Playlist:
    items = tuple(PlaylistItem(f"i{n}", Path(f"/m/{n}.mkv")) for n in range(count))
    return Playlist("1", "P", items, **kw)  # type: ignore[arg-type]


# ---- step: every cell of the table ----------------------------------------------------------


@pytest.mark.parametrize("length", [0, 1, 2, 3])
@pytest.mark.parametrize("repeat", list(RepeatMode))
@pytest.mark.parametrize("delta", [1, -1])
@pytest.mark.parametrize("auto", [False, True])
def test_step_table(length: int, repeat: RepeatMode, delta: int, auto: bool) -> None:
    assert pl.step(length, None, delta, repeat, auto=auto) == (None if length == 0 else 0)
    for index in range(length):
        got = pl.step(length, index, delta, repeat, auto=auto)
        target = index + delta
        if auto and repeat is RepeatMode.ONE:
            want: int | None = index
        elif 0 <= target < length:
            want = target
        elif repeat is RepeatMode.OFF:
            want = 0 if target < 0 else None
        else:
            want = target % length
        assert got == want
        assert got is None or 0 <= got < length


# ---- shuffle / edits ------------------------------------------------------------------------


@settings(max_examples=150, deadline=None)
@given(
    n=st.integers(0, 12),
    seed=st.integers(0, 10_000),
    ops=st.lists(st.tuples(st.sampled_from("arpmdsx"), st.integers(0, 50)), max_size=25),
)
def test_off_always_restores_the_manual_order_after_any_edits(
    n: int, seed: int, ops: list[tuple[str, int]]
) -> None:
    rnd = random.Random(seed)  # noqa: S311
    p = pl.set_shuffle(mk(n), True, "i0" if n else None, rnd)
    manual = [x.item_id for x in p.items]
    fresh = itertools.count(1000)
    for op, k in ops:
        have = [x.item_id for x in p.items]
        pick = have[k % len(have)] if have else None
        order = [x.item_id for x in p.play_order()]
        cur = order[k % len(order)] if order else None
        new = [PlaylistItem(f"n{next(fresh)}", Path("/x.mkv"))]
        if op == "a":
            p = pl.add(p, new, before=pick if k % 2 else None, current=cur, rng=rnd)
        elif op == "p":
            p = pl.play_next(p, new, cur)
        elif op == "r" and pick:
            p = pl.remove(p, [pick])
        elif op == "m" and len(have) > 1:
            p = pl.move(p, [have[0]], have[-1] if have[-1] != have[0] else None)
        elif op == "d":
            p = pl.remove(p, pl.duplicate_ids(p.items))
        elif op == "s":
            p = pl.sort_items(p, pl.SortKey.TITLE)
        elif op == "x":
            p = pl.set_shuffle(p, True, cur, rnd)
        manual = [x.item_id for x in p.items]
        assert sorted(x.item_id for x in p.play_order()) == sorted(manual)  # no drop/dup
        assert len({*manual}) == len(manual)
    off = pl.set_shuffle(p, False, None, rnd)
    assert [x.item_id for x in off.play_order()] == manual
    assert off.shuffle_order is None


def test_add_while_shuffled_with_the_current_last_appends_after_it() -> None:
    rnd = random.Random(1)  # noqa: S311
    p = pl.set_shuffle(mk(5), True, "i2", rnd)
    last = p.shuffle_order[-1]  # type: ignore[index]
    p2 = pl.add(p, [PlaylistItem("new", Path("/n.mkv"))], current=last, rng=rnd)
    assert p2.shuffle_order[-1] == "new"  # type: ignore[index]


def test_move_to_same_place_is_a_no_op_and_keeps_sort() -> None:
    p = pl.sort_items(mk(4), pl.SortKey.TITLE)
    assert pl.move(p, ["i1", "i2"], "i3") == p


def test_remove_with_an_unknown_id_changes_nothing_and_raises() -> None:
    p = mk(3)
    with pytest.raises(PlaylistItemNotFoundError):
        pl.remove(p, ["i0", "ghost"])


def test_dedupe_keeps_first_and_relative_order() -> None:
    items = tuple(PlaylistItem(f"i{n}", Path(f"/m/{n % 3}.mkv")) for n in range(9))
    p = Playlist("1", "P", items)
    kept = pl.remove(p, pl.duplicate_ids(p.items))
    assert [x.item_id for x in kept.items] == ["i0", "i1", "i2"]


# ---- wire -----------------------------------------------------------------------------------


def _decode(data: object) -> c.Command:
    return c.decode_command(data)


@pytest.mark.parametrize(
    "body",
    [
        {"type": "create_playlist", "name": None},
        {"type": "create_playlist"},
        {"type": "create_playlist", "name": 5},
        {"type": "rename_playlist", "playlist_id": None, "name": "x"},
        {"type": "delete_playlist", "playlist_id": 3},
        {"type": "add_items", "paths": None},
        {"type": "add_items", "paths": "single-string"},
        {"type": "add_items", "paths": [5]},
        {"type": "add_items", "paths": ["/a"], "playlist_id": 4},
        {"type": "play_next", "paths": []},
        {"type": "remove_items", "item_ids": ["a", "a"]},
        {"type": "remove_items", "item_ids": "a"},
        {"type": "move_items", "item_ids": ["a", "b"], "before": "b"},
        {"type": "move_items", "item_ids": [None]},
        {"type": "sort_playlist", "key": None},
        {"type": "sort_playlist", "key": "size"},
        {"type": "set_shuffle"},
        {"type": "set_shuffle", "enabled": "true"},
        {"type": "set_repeat", "mode": None},
        {"type": "set_repeat", "mode": "ONE"},
        {"type": "dedupe_playlist", "playlist_id": ""},
        {"type": "remove_watched", "playlist_id": 0},
    ],
)
def test_bad_playlist_commands_are_invalid_data_and_never_echo_input(
    body: dict[str, object],
) -> None:
    with pytest.raises(InvalidDataError) as caught:
        _decode({"v": 1, **body})
    assert "needle" not in str(caught.value)


def test_secret_values_never_echo() -> None:
    for body in (
        {"type": "sort_playlist", "key": SECRET},
        {"type": "set_repeat", "mode": SECRET},
        {"type": "play_next", "paths": [SECRET, ""]},
        {"type": "create_playlist", "name": " " * 3},
        {"type": "remove_items", "item_ids": [SECRET, SECRET]},
        {"type": "move_items", "item_ids": ["a"], "before": SECRET * 40},
    ):
        try:
            _decode({"v": 1, **body})
        except InvalidDataError as exc:
            assert "needle" not in str(exc)
            assert "needle" not in repr(exc)


@pytest.mark.parametrize("name", ["n", "x" * 200, "Séries ☃ 日本語", "  trimmed  "])
def test_good_names_round_trip(name: str) -> None:
    cmd = _decode(json.loads(c.CreatePlaylist(name).to_json()))
    assert cmd == c.CreatePlaylist(name)


def test_move_items_round_trips() -> None:
    cmd = c.MoveItems(("a", "b"), before="z", playlist_id="2")
    assert _decode(json.loads(cmd.to_json())) == cmd


# ---- store schema v3 ------------------------------------------------------------------------


def _seed_v1(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = ON")
    for n in range(4):
        conn.execute(
            "INSERT INTO media (id, fingerprint, last_path, duration_s) VALUES (?, ?, ?, ?)",
            (n + 1, f"F{n}", f"/lib/é{n}.mkv", 10.0 + n),
        )
    conn.execute("INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (1, 'A', 'all', 1)")
    conn.execute("INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (2, 'B', 'off', 0)")
    for playlist_id, media_id, position in [(1, 3, 0), (1, 1, 1), (1, 4, 2), (2, 2, 0), (2, 2, 1)]:
        conn.execute(
            "INSERT INTO playlist_item (playlist_id, media_id, position) VALUES (?, ?, ?)",
            (playlist_id, media_id, position),
        )


EXPECTED = {
    "A": [Path("/lib/é2.mkv"), Path("/lib/é0.mkv"), Path("/lib/é3.mkv")],
    "B": [Path("/lib/é1.mkv"), Path("/lib/é1.mkv")],
}


@pytest.mark.parametrize("start", [1, 2])
def test_v3_migration_from_v1_and_v2_preserves_every_row(start: int) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn, MIGRATIONS[:start])
    if start == 1:
        _seed_v1(conn)
    else:
        _seed_v1(conn)
        conn.execute("UPDATE playlist SET sort = 'title' WHERE id = 1")
        conn.execute("UPDATE media SET last_device = 'dev' WHERE id = 1")
    migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    loaded = {p.name: p for p, _ in pl.load_playlists(conn)}
    assert {k: [x.path for x in p.items] for k, p in loaded.items()} == EXPECTED
    assert loaded["A"].repeat is RepeatMode.ALL
    assert [x.fingerprint for x in loaded["A"].items] == ["F2", "F0", "F3"]
    assert [x.duration for x in loaded["A"].items] == [12.0, 10.0, 13.0]
    # media rows, indexes and v2 columns intact; no scratch table left behind
    assert conn.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 4
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert "playlist_item_v3" not in names and "playlist_item_media" in names
    migrate(conn)  # idempotent
    assert conn.execute("SELECT COUNT(*) FROM playlist_item").fetchone()[0] == 5
    if start == 2:
        assert conn.execute("SELECT sort FROM playlist WHERE id = 1").fetchone()[0] == "title"


def test_failed_v3_migration_rolls_back_to_the_old_table_and_rows() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn, MIGRATIONS[:2])
    _seed_v1(conn)
    before = conn.execute("SELECT * FROM playlist_item ORDER BY 1, 3").fetchall()
    broken = (*MIGRATIONS[:2], (*MIGRATIONS[2], "SELECT * FROM table_that_is_not_there"))
    with pytest.raises(StoreMigrationError):
        migrate(conn, broken)
    assert not conn.in_transaction
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT * FROM playlist_item ORDER BY 1, 3").fetchall() == before
    cols = [r[1] for r in conn.execute("PRAGMA table_info(playlist_item)")]
    assert cols == ["playlist_id", "media_id", "position"]
    assert "playlist_item_v3" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    migrate(conn)  # and the real migration still works afterwards
    assert conn.execute("SELECT COUNT(*) FROM playlist_item").fetchone()[0] == 5


def test_v3_cascades_and_set_null() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("INSERT INTO media (id, fingerprint, last_path) VALUES (1, 'F', '/a.mkv')")
    conn.execute("INSERT INTO playlist (id, name) VALUES (1, 'p')")
    conn.execute(
        "INSERT INTO playlist_item (playlist_id, media_id, position, path) VALUES (1, 1, 0, '/a')"
    )
    conn.execute("DELETE FROM media")
    assert conn.execute("SELECT media_id FROM playlist_item").fetchall() == [(None,)]
    conn.execute("DELETE FROM playlist")
    assert conn.execute("SELECT COUNT(*) FROM playlist_item").fetchone()[0] == 0


def test_non_utf8_and_unicode_paths_round_trip_through_store_fns() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    pid = pl.create_playlist(conn, "N" * 200)
    raw = Path(b"/m/bad-\xff-name.mkv".decode("utf-8", "surrogateescape"))
    items = (
        PlaylistItem("1", raw),
        PlaylistItem("2", Path("/m/日本語 ☃.mkv"), "Titel"),
        PlaylistItem("3", Path("/m/with space/x'y\".mkv")),
    )
    pl.save_playlist(conn, Playlist(pid, "N" * 200, items))
    ((back, _),) = pl.load_playlists(conn)
    assert back.name == "N" * 200
    assert [x.path for x in back.items] == [x.path for x in items]
    assert back.items[1].title == "Titel"
