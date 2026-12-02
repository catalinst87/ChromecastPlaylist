"""M11.15.1: the one way for a test to walk the repository tree.

Skips tool caches and git-ignored build/packaging output (``build/``, ``build-flatpak/``,
``.flatpak-builder/``, ``dist/``, ``*.egg-info``) so a leftover local build never decides a test.
Only packaging tests (``tests/test_packaging*.py``) may read those folders, directly.
"""

import os
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = frozenset(
    {".git", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
)
# Packaging output at the repository root (all in .gitignore).
BUILD_DIRS = frozenset({"build", "build-flatpak", ".flatpak-builder", "dist"})


def repo_files(root: Path = ROOT) -> Iterator[Path]:
    """Every file under ``root`` except caches and packaging output."""
    for dirpath, dirnames, filenames in os.walk(root):
        top = Path(dirpath) == root
        dirnames[:] = [
            d
            for d in dirnames
            if d not in SKIP_DIRS and not d.endswith(".egg-info") and not (top and d in BUILD_DIRS)
        ]
        for name in filenames:
            yield Path(dirpath) / name
