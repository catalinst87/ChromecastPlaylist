"""Thumbnail helpers (``core/thumbnails.py``): an endless ffmpeg source."""

from pathlib import Path


def endless(ffmpeg: str, source: Path, stream_index: int, interval_s: int, out: Path) -> list[str]:
    """A job that idles until killed (real-time input, no output file ever)."""
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-re", "-f", "lavfi",
        "-i", "testsrc2=size=32x18:rate=2", "-f", "null", "-",
    ]  # fmt: skip
