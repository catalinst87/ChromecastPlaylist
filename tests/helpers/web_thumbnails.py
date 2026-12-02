"""Web thumbnail route helpers: thumbnail keys, JPEG bytes and sprites."""

import json
from pathlib import Path

import pytest

from chromecastplaylist.core import thumbnails
from chromecastplaylist.core.events import Snapshot, ThumbnailInfo, ThumbnailStatus
from helpers.web_api import FakeCore

KEY = "0123456789abcdef0123456789abcdef"


JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


@pytest.fixture
def sprite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCore) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    folder = thumbnails.thumbnails_dir() / KEY
    folder.mkdir(parents=True)
    for n in range(2):
        (folder / thumbnails.sheet_name(n)).write_bytes(JPEG + bytes([n]))
    (folder / thumbnails.MANIFEST).write_text(json.dumps({"version": 1}))
    info = ThumbnailInfo("i1", ThumbnailStatus.READY, KEY, 3.0, 150, sheets=2)
    fake.state = Snapshot(thumbnails=info)
    return folder
