"""Store test helpers (``core/store.py``): old-version database files."""

import sqlite3
from pathlib import Path

from chromecastplaylist.core.store import MIGRATIONS, migrate


def _old_file(path: Path, version: int, playlists: int = 40, per: int = 12) -> dict[int, int]:
    """A real WAL file at ``version`` with many playlists (ids with gaps) and entries.
    Foreign keys are off while writing, as an older build may have left them."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn, MIGRATIONS[:version])
    for m in range(1, 6):
        conn.execute(
            "INSERT INTO media (id, fingerprint, last_path) VALUES (?, ?, ?)",
            (m, f"fp{m}", f"/m/ünï{m}.mkv"),
        )
    counts: dict[int, int] = {}
    for n in range(playlists):
        pid = 1 + n * 3  # gaps
        conn.execute(
            "INSERT INTO playlist (id, name, repeat_mode, shuffle) VALUES (?, ?, 'one', 0)",
            (pid, f"pl{pid}"),
        )
        counts[pid] = per if n % 4 else 0
        for pos in range(counts[pid]):
            media_id = 1 + pos % 5
            if version >= 3:
                conn.execute(
                    "INSERT INTO playlist_item (playlist_id, media_id, position, path, title)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (pid, media_id, pos, f"/m/ünï{media_id}.mkv", f"t{pos}"),
                )
            else:
                conn.execute("INSERT INTO playlist_item VALUES (?, ?, ?)", (pid, media_id, pos))
    conn.close()
    return counts
