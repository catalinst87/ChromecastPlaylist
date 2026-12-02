"""Bump ChromecastPlaylist's version across the repo in one command.

Usage::

    uv run python scripts/bump_version.py patch       # 1.0.5 -> 1.0.6
    uv run python scripts/bump_version.py minor       # 1.0.5 -> 1.1.0
    uv run python scripts/bump_version.py major       # 1.0.5 -> 2.0.0
    uv run python scripts/bump_version.py 1.2.3       # explicit version

Updates ``src/chromecastplaylist/__init__.py`` (the single source of truth for the
Python package, UI, CLI, web API and builds), adds a ``<release>`` entry to the
AppStream metainfo, updates the README version badge and docs examples, and
regenerates ``assets/badges/version.png``.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_REL = Path("src/chromecastplaylist/__init__.py")
METAINFO_REL = Path("data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml")
README_REL = Path("README.md")
BADGE_REL = Path("assets/badges/version.png")
API_DOC_REL = Path("assets/docs/api.md")
LINUX_DOC_REL = Path("packaging/docs/linux.md")
ISS_REL = Path("packaging/windows/chromecastplaylist.iss")

SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
INIT_VERSION_RE = re.compile(r'^(__version__\s*=\s*")([^"]+)(")', re.MULTILINE)
README_BADGE_RE = re.compile(r"(\[!\[Version )([^]]+)(\]\(assets/badges/version\.png\)\])")
RELEASES_OPEN_RE = re.compile(r"([ \t]*<releases>\n)([ \t]*)")
API_VERSION_RE = re.compile(r'("version": ")(\d+\.\d+\.\d+)(")')
APPIMAGE_VERSION_RE = re.compile(r"(ChromecastPlaylist-)(\d+\.\d+\.\d+)(-x86_64\.AppImage)")
ISS_VERSION_RE = re.compile(r"(/DAppVersion=)(\d+\.\d+\.\d+)(\b)")


def read_current_version(root: Path = ROOT) -> str:
    """Return the current ``__version__`` from ``src/chromecastplaylist/__init__.py``."""
    text = (root / INIT_REL).read_text(encoding="utf-8")
    match = INIT_VERSION_RE.search(text)
    if match is None:
        raise ValueError(f"Could not find __version__ in {root / INIT_REL}")
    return match.group(2)


def resolve_version(spec: str, current: str) -> str:
    """Turn ``patch``/``minor``/``major`` or an explicit ``X.Y.Z`` into a target version."""
    cur = SEMVER_RE.fullmatch(current)
    if spec in {"patch", "minor", "major"}:
        if cur is None:
            raise ValueError(f"Current version {current!r} is not MAJOR.MINOR.PATCH")
        major, minor, patch = (int(g) for g in cur.groups())
        if spec == "major":
            return f"{major + 1}.0.0"
        if spec == "minor":
            return f"{major}.{minor + 1}.0"
        return f"{major}.{minor}.{patch + 1}"
    if SEMVER_RE.fullmatch(spec) is None:
        raise ValueError(f"Version {spec!r} must be MAJOR.MINOR.PATCH or patch|minor|major")
    return spec


def _replace_once(path: Path, pattern: re.Pattern[str], replacement: str) -> bool:
    text = path.read_text(encoding="utf-8")
    updated, count = pattern.subn(replacement, text, count=1)
    if count == 0:
        raise ValueError(f"Expected version marker not found in {path}")
    if updated == text:
        return False
    path.write_text(updated, encoding="utf-8")
    return True


def _update_metainfo(path: Path, version: str, release_date: str) -> bool:
    text = path.read_text(encoding="utf-8")
    existing = re.compile(rf'(<release version="{re.escape(version)}" date=")([^"]+)("/>)')
    if existing.search(text):
        updated = existing.sub(rf"\g<1>{release_date}\g<3>", text, count=1)
        if updated == text:
            return False
        path.write_text(updated, encoding="utf-8")
        return True
    match = RELEASES_OPEN_RE.search(text)
    if match is None:
        raise ValueError(f"Could not find <releases> block in {path}")
    indent = match.group(2) or "    "
    entry = f'{indent}<release version="{version}" date="{release_date}"/>\n'
    updated = text[: match.start(2)] + entry + text[match.start(2) :]
    path.write_text(updated, encoding="utf-8")
    return True


def render_badge(output: Path, version: str) -> None:
    """Render ``assets/badges/version.png`` for ``version`` using Qt offscreen."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPainterPath
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])

    font = QFont("DejaVu Sans")
    font.setPixelSize(11)
    metrics = QFontMetrics(font)

    height = 22
    radius = 4.0
    left_width = 56
    right_width = max(44, metrics.horizontalAdvance(version) + 16)
    width = left_width + right_width

    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

    clip = QPainterPath()
    clip.addRoundedRect(QRectF(0, 0, width, height), radius, radius)
    painter.setClipPath(clip)
    painter.fillRect(0, 0, left_width, height, QColor("#242e3b"))
    painter.fillRect(left_width, 0, right_width, height, QColor("#0f766e"))

    painter.setFont(font)
    painter.setPen(QColor("#f8fafc"))
    painter.drawText(QRectF(0, 0, left_width, height), Qt.AlignmentFlag.AlignCenter, "version")
    painter.drawText(
        QRectF(left_width, 0, right_width, height), Qt.AlignmentFlag.AlignCenter, version
    )
    painter.end()

    output.parent.mkdir(parents=True, exist_ok=True)
    if not image.save(str(output)):
        raise OSError(f"Failed to save badge to {output}")


def bump(
    spec: str,
    *,
    root: Path = ROOT,
    release_date: str | None = None,
    update_badge: bool = True,
) -> tuple[str, list[Path]]:
    """Apply the version bump under ``root`` and return ``(new_version, touched_files)``."""
    current = read_current_version(root)
    version = resolve_version(spec, current)
    day = release_date or datetime.date.today().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError(f"Date {day!r} must be YYYY-MM-DD")

    touched: list[Path] = []
    if _replace_once(root / INIT_REL, INIT_VERSION_RE, rf"\g<1>{version}\g<3>"):
        touched.append(INIT_REL)
    if _update_metainfo(root / METAINFO_REL, version, day):
        touched.append(METAINFO_REL)
    if _replace_once(root / README_REL, README_BADGE_RE, rf"\g<1>{version}\g<3>"):
        touched.append(README_REL)

    for rel, pattern in (
        (API_DOC_REL, API_VERSION_RE),
        (LINUX_DOC_REL, APPIMAGE_VERSION_RE),
        (ISS_REL, ISS_VERSION_RE),
    ):
        candidate = root / rel
        if candidate.is_file() and _replace_once(candidate, pattern, rf"\g<1>{version}\g<3>"):
            touched.append(rel)

    if update_badge:
        render_badge(root / BADGE_REL, version)
        touched.append(BADGE_REL)

    return version, touched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bump ChromecastPlaylist version across code, metainfo, README and badge."
    )
    parser.add_argument(
        "version",
        help="Target version (MAJOR.MINOR.PATCH) or increment: patch, minor, major.",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Release date for AppStream metainfo (YYYY-MM-DD; defaults to today).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Repository root (defaults to this script's repository).",
    )
    parser.add_argument(
        "--no-badge",
        action="store_true",
        help="Skip regenerating assets/badges/version.png.",
    )
    args = parser.parse_args(argv)
    try:
        version, touched = bump(
            args.version,
            root=args.root,
            release_date=args.date,
            update_badge=not args.no_badge,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Bumped version to {version}")
    for rel in touched:
        print(f"  updated {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
