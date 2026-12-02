"""Diagnostics bundle helpers (``core/diagnostics.py``): a fake home and an open zip."""

import io
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from chromecastplaylist.core import tempspace
from helpers.service import Core

HOME = Path("/home/someone")


URL_KEY = "AbCdEfGhIjKlMnOpQrStUvWxYz012345"


def _open(data: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n).decode() for n in z.namelist()}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``tmp_path`` is the home directory; the log directory lives under it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path


@pytest.fixture
def core(home: Path) -> Iterator[Core]:
    tempspace.configure(home / "temp")
    harness = Core(home)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    yield harness
    harness.service.shutdown()
