"""M8.1.2: the freedesktop .desktop file."""

import configparser
import shutil
import subprocess
from pathlib import Path

import pytest

from chromecastplaylist.app import DESKTOP_FILE_NAME

DESKTOP = Path(__file__).parents[1] / "data" / "linux" / f"{DESKTOP_FILE_NAME}.desktop"


def _entry() -> configparser.SectionProxy:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # keys are case-sensitive
    parser.read(DESKTOP, encoding="utf-8")
    return parser["Desktop Entry"]


def test_entry_launches_the_gui_script() -> None:
    entry = _entry()
    assert entry["Type"] == "Application"
    assert entry["Name"] == "ChromecastPlaylist"
    assert entry["Exec"] == "chromecastplaylist"  # the console script; no file arguments yet
    assert entry["Terminal"] == "false"
    assert "AudioVideo" in entry["Categories"].split(";")


@pytest.mark.skipif(shutil.which("desktop-file-validate") is None, reason="no desktop-file-utils")
def test_desktop_file_validate_accepts_it() -> None:
    done = subprocess.run(
        ["desktop-file-validate", str(DESKTOP)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout == ""  # no warnings or hints either
