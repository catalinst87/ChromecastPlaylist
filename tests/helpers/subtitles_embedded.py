"""Embedded subtitle extraction helpers: media files and a fake ffmpeg."""

import os
import stat
import sys
from pathlib import Path

import pytest

from chromecastplaylist.core.models import SubtitleStream
from script_modules import ROOT

MEDIA = ROOT / "tests" / "media"


SRT = SubtitleStream(index=2, codec="subrip", is_text=True, language="eng")


def media(name: str) -> Path:
    path = MEDIA / name
    if not path.exists():
        pytest.skip("tests/media not built (scripts/make_fixtures.py)")
    return path


def fake_ffmpeg(tmp_path: Path, body: str, name: str = "fake-ffmpeg") -> str:
    """An executable standing in for ffmpeg; ``body`` is Python run with ``sys`` imported."""
    script = tmp_path / name
    script.write_text(f"#!{sys.executable}\nimport os, subprocess, sys, time\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
