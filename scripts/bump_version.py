"""Bump ChromecastPlaylist's version across the repo in one command.

Usage::

    uv run python scripts/bump_version.py patch       # 1.0.5 -> 1.0.6
    uv run python scripts/bump_version.py minor       # 1.0.5 -> 1.1.0
    uv run python scripts/bump_version.py major       # 1.0.5 -> 2.0.0
    uv run python scripts/bump_version.py 1.2.3       # explicit version

Updates ``src/chromecastplaylist/__init__.py`` (the single source of truth for the
Python package, UI, CLI, web API and builds), adds a ``<release>`` entry to the
AppStream metainfo, updates the docs examples, and regenerates the README badges in
``assets/badges/``.
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_REL = Path("src/chromecastplaylist/__init__.py")
METAINFO_REL = Path("data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml")
API_DOC_REL = Path("assets/docs/api.md")
LINUX_DOC_REL = Path("packaging/docs/linux.md")
ISS_REL = Path("packaging/windows/chromecastplaylist.iss")

SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
INIT_VERSION_RE = re.compile(r'^(__version__\s*=\s*")([^"]+)(")', re.MULTILINE)
BADGE_DIR_REL = Path("assets/badges")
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


# README badges, one SVG per badge (assets/badges/<label>.svg) so each can be a link.
# Each badge is (label, segments); a segment is (text, colour, icon). Icons live in
# assets/badges/icons: python and linux are Simple Icons (CC0), windows is a plain pane grid.
BADGES: tuple[tuple[str, tuple[tuple[str, str, str | None], ...]], ...] = (
    ("version", (("{version}", "#0f766e", None),)),
    ("status", (("alpha", "#c2410c", None),)),
    ("python", (("3.12+", "#3776ab", "python"),)),
    ("platform", (("Linux", "#9a6700", "linux"), ("Windows (untested)", "#0067b8", "windows"))),
    ("license", (("MIT", "#2f8132", None),)),
)
_NARROW = set("fijlrtI.,:;!|' ()")
_WIDE = set("mwMW")


def _text_width(text: str) -> int:
    """Approximate width of ``text`` in 11px Verdana; ``textLength`` makes it exact in the SVG."""
    width = 0.0
    for ch in text:
        if ch in _NARROW:
            width += 3.9
        elif ch in _WIDE:
            width += 10.0
        elif ch.isupper():
            width += 7.6
        else:
            width += 6.8
    return round(width)


def badge_svg(
    label: str, segments: list[tuple[str, str, str | None]], x0: int = 0, uid: int = 0
) -> tuple[int, str]:
    """Return ``(width, markup)`` for one flat badge at ``x0``: grey label, coloured segments."""
    lw = _text_width(label) + 12
    rects = [f'<rect x="{x0}" width="{lw}" height="20" fill="#555"/>']
    parts = [f'<text x="{x0 + lw / 2}" y="14" textLength="{lw - 12}">{label}</text>']
    icons = []
    x = x0 + lw
    for text, colour, icon_path in segments:
        icon_w = 17 if icon_path else 0
        tw = _text_width(text)
        sw = tw + 12 + icon_w
        rects.append(f'<rect x="{x}" width="{sw}" height="20" fill="{colour}"/>')
        if icon_path:
            icons.append(
                f'<g transform="translate({x + 6} 3) scale(0.5833)"><path d="{icon_path}"/></g>'
            )
        parts.append(f'<text x="{x + icon_w + 6 + tw / 2}" y="14" textLength="{tw}">{text}</text>')
        x += sw
    markup = (
        f'<clipPath id="r{uid}"><rect x="{x0}" width="{x - x0}" height="20" rx="3"/></clipPath>'
        f'<g clip-path="url(#r{uid})">{"".join(rects)}</g>'
        f'<g fill="#fff">{"".join(icons)}</g><g fill="#fff">{"".join(parts)}</g>'
    )
    return x - x0, markup


def _icon_path(root: Path, icon: str) -> str:
    icon_svg = (root / BADGE_DIR_REL / "icons" / f"{icon}.svg").read_text(encoding="utf-8")
    match = re.search(r'<path d="([^"]+)"', icon_svg)
    if match is None:
        raise ValueError(f"No <path> in icon {icon}.svg")
    return match.group(1)


def write_badges(root: Path, version: str) -> list[Path]:
    """Write every README badge SVG under ``root`` and return the changed paths."""
    touched = []
    for label, segments in BADGES:
        resolved = [
            (text.format(version=version), colour, _icon_path(root, icon) if icon else None)
            for text, colour, icon in segments
        ]
        w, markup = badge_svg(label, resolved)
        title = f"{label}: {', '.join(t for t, _, _ in resolved)}"
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="20" '
            f'viewBox="0 0 {w} 20" role="img" aria-label="{title}"><title>{title}</title>'
            '<g text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" '
            f'font-size="11">{markup}</g></svg>\n'
        )
        rel = BADGE_DIR_REL / f"{label}.svg"
        target = root / rel
        if not target.is_file() or target.read_text(encoding="utf-8") != svg:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(svg, encoding="utf-8")
            touched.append(rel)
    return touched


def bump(
    spec: str,
    *,
    root: Path = ROOT,
    release_date: str | None = None,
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

    for rel, pattern in (
        (API_DOC_REL, API_VERSION_RE),
        (LINUX_DOC_REL, APPIMAGE_VERSION_RE),
        (ISS_REL, ISS_VERSION_RE),
    ):
        candidate = root / rel
        if candidate.is_file() and _replace_once(candidate, pattern, rf"\g<1>{version}\g<3>"):
            touched.append(rel)

    touched += write_badges(root, version)
    return version, touched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bump ChromecastPlaylist version across code, metainfo, docs and README badges."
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
    args = parser.parse_args(argv)
    try:
        version, touched = bump(
            args.version,
            root=args.root,
            release_date=args.date,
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
