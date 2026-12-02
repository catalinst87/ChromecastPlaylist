"""Library browse helpers (``core/browse.py``): a library tree with hidden entries and links."""

import os
from pathlib import Path

import pytest

IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


@pytest.fixture
def lib(tmp_path: Path) -> tuple[list[str], Path]:
    """root/ with media, other files, hidden entries, folders and links; ``outside/`` beside it."""
    root = tmp_path / "Library"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.mkv").write_bytes(b"s")
    (outside / "dir").mkdir()
    root.mkdir()
    for name in ("Episode 10.mkv", "Episode 2.mkv", "notes.txt", "list.m3u8", "song.MP3"):
        (root / name).write_bytes(b"12345")
    (root / ".hidden.mkv").write_bytes(b"h")
    (root / ".hiddendir").mkdir()
    (root / "Season 10").mkdir()
    (root / "Season 2").mkdir()
    (root / "Season 2" / "e1.mp4").write_bytes(b"x")
    (root / "esc_file.mkv").symlink_to(outside / "secret.mkv")
    (root / "esc_dir").symlink_to(outside)
    (root / "in_link.mkv").symlink_to(root / "Episode 2.mkv")
    (root / "in_dir").symlink_to(root / "Season 2")
    (root / "broken.mkv").symlink_to(root / "missing.mkv")
    (root / "loop").symlink_to(root / "loop")
    return [str(root)], root
