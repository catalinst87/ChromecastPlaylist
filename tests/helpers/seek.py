"""Seek and restart helpers: a media server, a fake device and output timestamps."""

import asyncio
import os
import shutil
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import pytest

from chromecastplaylist.core import server as server_module
from chromecastplaylist.core.cast_adapter import DeviceInfo
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.seek import RestartingStream
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.transcode import (
    build_remux_command,
)
from fake_cast import FakeCastAdapter

ROOT = Path(__file__).resolve().parents[2]


MEDIA = ROOT / "tests" / "media"


RANGE = PortRange(20600, 20699)


CT = "video/mp4"


HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="shell-script fake ffmpeg")


DEVICE = DeviceInfo(str(uuid.uuid4()), "Fake", "192.0.2.10", 8009)


def rplan() -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_module, "GROWING_POLL_SECONDS", 0.02)


@pytest.fixture
async def server() -> AsyncIterator[MediaServer]:
    srv = MediaServer("127.0.0.1", RANGE, allow_loopback=True)
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture
async def cast() -> FakeCastAdapter:
    adapter = FakeCastAdapter()
    await adapter.connect(DEVICE)
    return adapter


class Fake:
    """A fake ffmpeg that logs ``<pid> <args>`` per run, writes its output and keeps running."""

    def __init__(self, tmp_path: Path, *, file_line: str = 'printf a > "$last"; sleep 30') -> None:
        self.log = tmp_path / "runs.log"
        self.path = tmp_path / "fake-ffmpeg"
        self.path.write_text(
            '#!/bin/sh\nfor a; do last="$a"; done\n'
            f'echo "$$ $*" >> "{self.log}"\n'
            'if [ "$last" = pipe:1 ]; then printf live; exec sleep 30; fi\n'
            f"{file_line}\n"
        )
        self.path.chmod(0o755)

    def build(self, out: Path | None) -> list[str]:
        return build_remux_command(
            str(self.path), Path("/m/in.mkv"), out, rplan(), audio_source_codec="aac",
            fragmented=True,
        )  # fmt: skip

    def runs(self) -> list[tuple[int, list[str]]]:
        if not self.log.exists():
            return []
        lines = self.log.read_text().splitlines()
        return [(int(pid), args.split()) for pid, _, args in (ln.partition(" ") for ln in lines)]

    def alive(self) -> list[list[str]]:
        result = []
        for pid, args in self.runs():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            result.append(args)
        return result


def start_of(args: list[str]) -> float:
    return float(args[args.index("-ss") + 1]) if "-ss" in args else 0.0


def stream_for(
    fake: Fake, cast: FakeCastAdapter, server: MediaServer, tmp_path: Path, **kwargs: object
) -> RestartingStream:
    return RestartingStream(
        cast, server, rplan(), fake.build, content_type=CT, out_dir=tmp_path / "o", **kwargs
    )  # type: ignore[arg-type]


def _need(name: str) -> Path:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip(f"{name} not generated (scripts/make_fixtures.py)")
    return src


async def _fetch(url: str, target: Path) -> None:
    async with aiohttp.ClientSession() as http, http.get(url) as resp:
        assert resp.status == 200
        body = await asyncio.wait_for(resp.read(), 60)
    await asyncio.to_thread(target.write_bytes, body)


async def _last_pts(path: Path) -> float:
    """Latest packet time of any stream (ffprobe's durations of a fragmented MP4 are not exact)."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "packet=pts_time", "-of", "csv=p=0",
        str(path), stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await proc.communicate()
    times = (t.strip(",") for t in out.decode().split())
    return max(float(t) for t in times if t not in ("", "N/A"))
