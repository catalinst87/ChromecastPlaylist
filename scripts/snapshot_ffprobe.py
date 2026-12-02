#!/usr/bin/env python3
"""Write the ffprobe JSON of every generated fixture to ``tests/fixtures/ffprobe/`` (committed).

Usage:
  snapshot_ffprobe.py                    probe every media file in tests/media
  snapshot_ffprobe.py video_hdr10.mkv    probe only the named files
  snapshot_ffprobe.py --media DIR --out DIR

The JSON is what ``ffprobe -print_format json -show_format -show_streams -show_chapters``
prints, with machine-specific parts removed so that a re-run on another machine gives the
same diff: ``format.filename`` is reduced to the file name, and the ``encoder``, ``software``
(ffmpeg/libx264/Lavf versions) and ``creation_time`` tags are dropped. Keys keep ffprobe's
order; the file ends with a newline.

Run ``scripts/make_fixtures.py`` first.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MEDIA = ROOT / "tests" / "media"
DEFAULT_OUT = ROOT / "tests" / "fixtures" / "ffprobe"
MEDIA_SUFFIXES = frozenset({".mp4", ".mkv", ".avi", ".webm", ".ts", ".mpg"})
VOLATILE_TAGS = frozenset(
    {"encoder", "ENCODER", "creation_time", "CREATION_TIME", "software", "SOFTWARE"}
)
PARTIAL_MARKER = ".partial."  # make_fixtures writes <name>.partial.<ext> and renames when done
PROBE_TIMEOUT_S = 60
EXIT_INTERRUPTED = 130  # conventional exit code for SIGINT (128 + 2)


def ffprobe_command(ffprobe: str, media: Path) -> list[str]:
    """The ffprobe argv for ``media`` (also the command the app's probe step will use)."""
    return [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "--",
        str(media),
    ]


def normalize(probe: dict[str, Any], media_name: str) -> dict[str, Any]:
    """Remove paths and tool-version noise from a parsed ffprobe document (returns a copy)."""
    doc: dict[str, Any] = json.loads(json.dumps(probe))
    fmt = doc.get("format")
    if isinstance(fmt, dict) and "filename" in fmt:
        fmt["filename"] = media_name
    for holder in [fmt, *doc.get("streams", [])]:
        tags = holder.get("tags") if isinstance(holder, dict) else None
        if isinstance(tags, dict):
            for key in [k for k in tags if k in VOLATILE_TAGS]:
                del tags[key]
            if not tags:
                del holder["tags"]
    return doc


def probe_file(ffprobe: str, media: Path) -> dict[str, Any]:
    proc = subprocess.run(
        ffprobe_command(ffprobe, media),
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT_S,
    )
    if proc.returncode != 0:
        tail = " | ".join(proc.stderr.strip().splitlines()[-3:])
        raise RuntimeError(f"ffprobe exit {proc.returncode}: {tail}")
    parsed = json.loads(proc.stdout)
    if not isinstance(parsed, dict):
        raise RuntimeError("ffprobe did not return a JSON object")
    return normalize(parsed, media.name)


def list_media(media_dir: Path, names: Sequence[str] = ()) -> list[Path]:
    """Top-level media files in ``media_dir`` (all, or only ``names``), sorted by name.

    Leftover ``<name>.partial.<ext>`` files of an interrupted build are never listed.
    """
    if names:
        return [media_dir / n for n in sorted(set(names))]
    return sorted(
        p
        for p in media_dir.iterdir()
        if p.is_file() and p.suffix in MEDIA_SUFFIXES and PARTIAL_MARKER not in p.name
    )


def snapshot_path(out_dir: Path, media: Path) -> Path:
    """``video_hdr10.mkv`` -> ``<out>/video_hdr10.json`` (extension dropped)."""
    return out_dir / f"{media.stem}.json"


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: Ctrl-C anywhere in ``_run`` prints one line and exits 130, never a traceback.

    Residual window: a SIGINT while the interpreter is still importing this module (the stdlib
    imports above, a few ms) cannot be caught from inside the script and gives a traceback.
    """
    try:
        return _run(argv)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


def _run(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("names", nargs="*", help="file names inside --media (default: all)")
    parser.add_argument("--media", type=Path, default=DEFAULT_MEDIA)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        print("error: ffprobe not found on PATH", file=sys.stderr)
        return 2
    if not args.media.is_dir():
        print(
            f"error: {args.media} does not exist; run scripts/make_fixtures.py first",
            file=sys.stderr,
        )
        return 2

    files = list_media(args.media, args.names)
    if not files:
        print(f"error: no media files in {args.media}", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    failed = 0
    for media in files:
        try:
            doc = probe_file(ffprobe, media)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            print(f"[failed] {media.name}: {exc}")
            failed += 1
            continue
        target = snapshot_path(args.out, media)
        target.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"[wrote ] {target.relative_to(ROOT) if target.is_relative_to(ROOT) else target}")
    print(f"done: {len(files) - failed} written, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
