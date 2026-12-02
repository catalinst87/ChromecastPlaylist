"""M5.3: the resume rule (pure) and the per-file choices in the media table."""

import math
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from chromecastplaylist.core import resume
from chromecastplaylist.core.commands import MAX_SUBTITLE_DELAY_MS
from chromecastplaylist.core.resume import FileChoices, ResumeRule
from chromecastplaylist.core.store import migrate

RULE = ResumeRule()


def under(x: float) -> float:
    return math.nextafter(x, -math.inf)


def over(x: float) -> float:
    return math.nextafter(x, math.inf)


# ---- the rule: boundaries -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("position", "duration", "start"),
    [
        (9.9, 3600.0, 0.0),  # under 10 s: ignored
        (under(10.0), 3600.0, 0.0),
        (10.0, 3600.0, 10.0),  # 10 s exactly resumes
        (10.0, None, 10.0),
        (9.9, None, 0.0),
        (0.0, 3600.0, 0.0),
        # 95 % (duration 4000 s: 95 % is 3800 s, the 2 min tail starts at 3880 s)
        (under(3800.0), 4000.0, under(3800.0)),
        (3800.0, 4000.0, 0.0),  # at 95 %: watched
        (over(3800.0), 4000.0, 0.0),
        # 2 min before the end (duration 1000 s: the tail starts at 880 s, 95 % is 950 s)
        (under(880.0), 1000.0, under(880.0)),
        (880.0, 1000.0, 0.0),  # exactly 2 min left: watched
        (over(880.0), 1000.0, 0.0),
        (999.0, 1000.0, 0.0),
        (1000.0, 1000.0, 0.0),
        (5000.0, 1000.0, 0.0),  # past the end
        # unknown or unusable duration: only the 10 s rule
        (99999.0, None, 99999.0),
        (500.0, 0.0, 500.0),
        (500.0, -1.0, 500.0),
        (500.0, math.nan, 500.0),
        (500.0, math.inf, 500.0),
        # a short file is always in its 2 min tail
        (60.0, 100.0, 0.0),
        # unusable positions
        (math.nan, 3600.0, 0.0),
        (math.inf, 3600.0, 0.0),
        (-5.0, 3600.0, 0.0),
    ],
)
def test_start_at_boundaries(position: float, duration: float | None, start: float) -> None:
    assert RULE.start_at(position, duration) == start


def test_watched_marks_are_inclusive() -> None:
    assert RULE.watched(3800.0, 4000.0) and not RULE.watched(under(3800.0), 4000.0)
    assert RULE.watched(880.0, 1000.0) and not RULE.watched(under(880.0), 1000.0)
    assert not RULE.watched(500.0, None)


def test_near_end_is_only_the_fraction() -> None:
    assert RULE.near_end(3800.0, 4000.0) and not RULE.near_end(under(3800.0), 4000.0)
    assert RULE.watched(880.0, 1000.0) and not RULE.near_end(880.0, 1000.0)
    for duration in (None, 0.0, math.nan, math.inf):
        assert not RULE.near_end(1e9, duration)
    assert not RULE.near_end(math.nan, 1000.0)


@given(
    position=st.floats(allow_nan=True, allow_infinity=True),
    duration=st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True)),
)
def test_start_is_zero_or_the_position_and_never_in_a_skipped_zone(
    position: float, duration: float | None
) -> None:
    start = RULE.start_at(position, duration)
    assert start == 0.0 or start == position
    if start != 0.0:
        assert math.isfinite(start) and start >= RULE.min_s
        assert not RULE.watched(start, duration)
        assert not RULE.near_end(start, duration)
        if duration is not None and math.isfinite(duration) and duration > 0:
            assert start < duration * RULE.watched_fraction
            assert duration - start > RULE.tail_s


@given(position=st.floats(10.0, 1e9), duration=st.floats(1.0, 1e9))
def test_resuming_is_monotonic_in_the_duration(position: float, duration: float) -> None:
    """A longer file never turns a resume into a restart."""
    if RULE.start_at(position, duration) == position:
        assert RULE.start_at(position, duration * 2) == position


# ---- media table: choices and watched mark ----------------------------------------------------


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c)
    yield c
    c.close()


def test_choices_round_trip_and_update(conn: sqlite3.Connection) -> None:
    assert resume.load_choices(conn, "fp") == FileChoices()
    resume.save_choices(conn, "fp", Path("/m/a.mkv"), 12.5, FileChoices(2, "s:3", -250))
    assert resume.load_choices(conn, "fp") == FileChoices(2, "s:3", -250)
    resume.save_choices(conn, "fp", Path("/n/b.mkv"), 12.5, FileChoices(None, "off", 0))
    assert resume.load_choices(conn, "fp") == FileChoices(None, "off", 0)
    assert conn.execute("SELECT count(*), last_path FROM media").fetchone() == (1, "/n/b.mkv")
    assert resume.load_choices(conn, "other") == FileChoices()


def test_non_utf8_path_is_stored_as_bytes(conn: sqlite3.Connection) -> None:
    path = Path(b"/m/caf\xe9.mkv".decode("utf-8", "surrogateescape"))
    resume.save_choices(conn, "fp", path, None, FileChoices(delay_ms=5))
    assert conn.execute("SELECT last_path FROM media").fetchone() == (b"/m/caf\xe9.mkv",)


@pytest.mark.parametrize(
    ("audio", "subtitle", "delay"),
    [
        ("a", "", "x"),  # INTEGER affinity keeps text that is not a number
        (1.5, "", 1.5),
        (-1, None, MAX_SUBTITLE_DELAY_MS + 1),
        (None, b"s:1", None),
    ],
)
def test_bad_stored_choices_read_as_not_chosen(
    conn: sqlite3.Connection, audio: object, subtitle: object, delay: object
) -> None:
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, audio_pref, subtitle_pref, subtitle_delay_ms)"
        " VALUES ('fp', '/m/a.mkv', ?, ?, ?)",
        (audio, subtitle, delay),
    )
    assert resume.load_choices(conn, "fp") == FileChoices()


def test_mark_watched_creates_or_updates_the_row_and_keeps_choices(
    conn: sqlite3.Connection,
) -> None:
    resume.mark_watched(conn, "new", Path("/m/new.mkv"), 10.0)
    resume.save_choices(conn, "old", Path("/m/old.mkv"), 10.0, FileChoices(1, None, 100))
    resume.mark_watched(conn, "old", Path("/m/old.mkv"), 10.0)
    rows = conn.execute("SELECT fingerprint, watched FROM media ORDER BY fingerprint").fetchall()
    assert rows == [("new", 1), ("old", 1)]
    assert resume.load_choices(conn, "old") == FileChoices(1, None, 100)
