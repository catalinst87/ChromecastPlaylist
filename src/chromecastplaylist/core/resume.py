"""Resume rules and per-file choices (M5.3).

The resume rule (:meth:`ResumeRule.start_at`) is a pure function: where ``Play`` starts a
remembered item that was stopped at ``position`` of a file of ``duration`` seconds.

* under ``min_s`` (10 s): start at 0 (a few seconds in is not worth resuming);
* watched (:meth:`ResumeRule.watched`): at or past ``watched_fraction`` (95 %) of the duration, or
  ``tail_s`` (2 min) or less before the end: start at 0;
* otherwise: the position.

Each mark starts its zone: 10.0 s resumes, 95 % exactly and exactly 2 min before the end count as
watched. An unknown (or unusable) duration gives no watched zone: only the 10 s rule applies.

The library's watched mark (``media.watched``, read by ``RemoveWatched``) is set when an item plays
to its end or is left at or past the 95 % mark (:meth:`ResumeRule.near_end`); the 2 min tail only
decides the restart.

Per-file choices (:class:`FileChoices`: audio stream, subtitle track, subtitle delay) are kept in
the ``media`` table (schema v1 columns ``audio_pref``, ``subtitle_pref``, ``subtitle_delay_ms``),
keyed by the file's fingerprint, so a renamed or moved file keeps them. The SQL functions at the end
are ``fn``s for ``Store.run``.

Row notes (M6.9, :class:`MediaNote`): what a playlist row shows of a file it is not playing now:
duration, watched mark, the languages of the remembered audio and subtitle choice, and the
``PlayMode`` of the last plan made for it (schema v7 columns ``audio_lang``, ``subtitle_lang``,
``last_mode``). The languages are written with the choices; the mode at every plan.
"""

import math
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from chromecastplaylist.core.commands import MAX_SUBTITLE_DELAY_MS
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.core.playlists import path_value
from chromecastplaylist.core.webstream import web_stream_fingerprint

MAX_LANGUAGE_LENGTH = 35  # BCP 47 tags fit; anything longer in the store is not a language

SUBTITLE_OFF = "off"
"""``FileChoices.subtitle_id`` when the user turned subtitles off for the file."""


def _usable(position: float, duration: float) -> bool:
    return math.isfinite(position) and math.isfinite(duration) and duration > 0


@dataclass(frozen=True, slots=True)
class ResumeRule:
    min_s: float = 10.0
    watched_fraction: float = 0.95
    tail_s: float = 120.0

    def watched(self, position: float, duration: float | None) -> bool:
        """True when ``position`` is in the watched zone of a file of ``duration`` s."""
        if duration is None or not _usable(position, duration):
            return False
        return position >= duration * self.watched_fraction or duration - position <= self.tail_s

    def near_end(self, position: float, duration: float | None) -> bool:
        """Only the ``watched_fraction`` part. The service sets the library's watched mark on it
        (the 2 min tail alone would mark most of a short clip watched)."""
        if duration is None or not _usable(position, duration):
            return False
        return position >= duration * self.watched_fraction

    def start_at(self, position: float, duration: float | None) -> float:
        """Where ``Play`` starts an item remembered at ``position`` (seconds, 0 for a restart)."""
        if not math.isfinite(position) or position < self.min_s:
            return 0.0
        return 0.0 if self.watched(position, duration) else position


@dataclass(frozen=True, slots=True)
class FileChoices:
    """What the user picked for one file; None means "not chosen" (the defaults apply)."""

    audio_index: int | None = None
    """ffprobe index of the audio stream."""
    subtitle_id: str | None = None
    """A track id (``s:<index>``, ``x:<n>``) or :data:`SUBTITLE_OFF`."""
    delay_ms: int = 0
    audio_language: str | None = None
    """Language of the chosen audio stream (written for the row badges, M6.9; not read back)."""
    subtitle_language: str | None = None
    """Language of the chosen subtitle track; None also when subtitles are chosen off."""


@dataclass(frozen=True, slots=True)
class MediaNote:
    """What a playlist row shows of a file (M6.9); kept per fingerprint."""

    duration: float | None = None
    watched: bool = False
    audio_language: str | None = None
    subtitle_language: str | None = None
    mode: PlayMode | None = None


def _language(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= MAX_LANGUAGE_LENGTH and value.isprintable():
        return value
    return None


def _duration(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def _mode(value: object) -> PlayMode | None:
    try:
        return PlayMode(value) if isinstance(value, str) else None
    except ValueError:
        return None


def load_notes(conn: sqlite3.Connection) -> list[tuple[str, Path, MediaNote]]:
    """``(fingerprint, last path, note)`` of every media row; unusable values read as unknown."""
    rows = conn.execute(
        "SELECT fingerprint, last_path, duration_s, watched, audio_lang, subtitle_lang, last_mode"
        " FROM media"
    ).fetchall()
    return [
        (
            fingerprint,
            Path(os.fsdecode(path)),
            MediaNote(
                _duration(duration), watched == 1, _language(audio), _language(sub), _mode(m)
            ),
        )
        for fingerprint, path, duration, watched, audio, sub, m in rows
        if isinstance(fingerprint, str) and isinstance(path, str | bytes) and path
    ]


def save_mode(
    conn: sqlite3.Connection,
    fingerprint: str,
    path: Path,
    duration: float | None,
    mode: PlayMode,
) -> None:
    """Write the mode of the plan just made for a file (a new media row when it has none yet)."""
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, duration_s, last_mode) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(fingerprint) DO UPDATE SET last_path = excluded.last_path,"
        " duration_s = excluded.duration_s, last_mode = excluded.last_mode",
        (fingerprint, path_value(path), duration, mode.value),
    )


def save_duration(conn: sqlite3.Connection, fingerprint: str, path: Path, duration: float) -> None:
    """Keep the duration of a file probed in the background (M7.23.4). A file that already has
    a media row is left alone: its fingerprint includes the duration, so the row has it, and
    its last path stays the one it was played from."""
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, duration_s) VALUES (?, ?, ?)"
        " ON CONFLICT(fingerprint) DO NOTHING",
        (fingerprint, path_value(path), duration),
    )


def _int(value: object) -> int | None:
    return value if type(value) is int else None


def load_choices(conn: sqlite3.Connection, fingerprint: str) -> FileChoices:
    """The stored choices of a file; unusable stored values read as not chosen."""
    row = conn.execute(
        "SELECT audio_pref, subtitle_pref, subtitle_delay_ms FROM media WHERE fingerprint = ?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        return FileChoices()
    audio, subtitle, delay = row
    audio = _int(audio)
    delay = _int(delay)
    return FileChoices(
        audio if audio is not None and audio >= 0 else None,
        subtitle if isinstance(subtitle, str) and subtitle else None,
        delay if delay is not None and abs(delay) <= MAX_SUBTITLE_DELAY_MS else 0,
    )


def save_choices(
    conn: sqlite3.Connection,
    fingerprint: str,
    path: Path | None,
    duration: float | None,
    choices: FileChoices,
) -> None:
    """Write the choices of a file (a new media row when it has none yet)."""
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, duration_s, audio_pref, subtitle_pref,"
        " subtitle_delay_ms, audio_lang, subtitle_lang) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(fingerprint) DO UPDATE SET"
        " last_path = excluded.last_path, duration_s = excluded.duration_s,"
        " audio_pref = excluded.audio_pref, subtitle_pref = excluded.subtitle_pref,"
        " subtitle_delay_ms = excluded.subtitle_delay_ms, audio_lang = excluded.audio_lang,"
        " subtitle_lang = excluded.subtitle_lang",
        (
            fingerprint,
            "" if path is None else path_value(path),
            duration,
            choices.audio_index,
            choices.subtitle_id,
            choices.delay_ms,
            choices.audio_language,
            choices.subtitle_language,
        ),
    )


def mark_watched(
    conn: sqlite3.Connection, fingerprint: str, path: Path, duration: float | None
) -> None:
    """Set the watched mark of a file (``RemoveWatched`` reads it)."""
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, duration_s, watched) VALUES (?, ?, ?, 1)"
        " ON CONFLICT(fingerprint) DO UPDATE SET watched = 1, last_path = excluded.last_path,"
        " duration_s = excluded.duration_s",
        (fingerprint, path_value(path), duration),
    )


@dataclass(frozen=True, slots=True)
class WebResume:
    """Persisted resume position, duration and watched mark for one normalised web page URL."""

    position: float = 0.0
    duration: float | None = None
    watched: bool = False


def load_web_resume(conn: sqlite3.Connection, page_keys: Sequence[str]) -> dict[str, WebResume]:
    """Read stored resume/watched rows for ``page_keys`` (keyed by ``page_key``).

    Rows live in ``media`` with ``fingerprint = 'web:<page_key>'`` and empty ``last_path``, so
    no raw URL is written to disk and local playlist queries ignore them.
    """
    unique = list(dict.fromkeys(k for k in page_keys if k))
    if not unique:
        return {}
    fps = [web_stream_fingerprint(k) for k in unique]
    placeholders = ",".join("?" for _ in fps)
    rows = conn.execute(
        f"SELECT fingerprint, resume_pos_s, duration_s, watched FROM media"  # noqa: S608
        f" WHERE fingerprint IN ({placeholders})",
        fps,
    ).fetchall()
    out: dict[str, WebResume] = {}
    for fp, pos, duration, watched in rows:
        if not isinstance(fp, str) or not fp.startswith("web:"):
            continue
        key = fp.removeprefix("web:")
        pos_f = (
            float(pos)
            if not isinstance(pos, bool)
            and isinstance(pos, int | float)
            and math.isfinite(pos)
            and pos >= 0
            else 0.0
        )
        out[key] = WebResume(pos_f, _duration(duration), watched == 1)
    return out


def save_web_resume(
    conn: sqlite3.Connection,
    page_key: str,
    position: float,
    duration: float | None,
    *,
    watched: bool = False,
) -> None:
    """Upsert the resume position (and monotonic watched mark) for one web page key."""
    fp = web_stream_fingerprint(page_key)
    pos = float(position) if math.isfinite(position) and position > 0 else 0.0
    dur = _duration(duration)
    conn.execute(
        "INSERT INTO media (fingerprint, last_path, duration_s, resume_pos_s, watched)"
        " VALUES (?, '', ?, ?, ?)"
        " ON CONFLICT(fingerprint) DO UPDATE SET"
        " duration_s = COALESCE(excluded.duration_s, media.duration_s),"
        " resume_pos_s = excluded.resume_pos_s,"
        " watched = MAX(COALESCE(media.watched, 0), excluded.watched)",
        (fp, dur, pos, 1 if watched else 0),
    )
