"""CLI test rig (``cli.py``): fake discovery and device, key presses, media clips."""

import asyncio
import shutil
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from chromecastplaylist import cli
from chromecastplaylist.core.cast_adapter import DeviceInfo, DiscoveryKind, LoadRequest
from chromecastplaylist.core.device_manager import Device
from chromecastplaylist.core.ffmpeg import FfmpegTools, find_tools_async
from chromecastplaylist.core.models import MediaInfo
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.settings import settings_path
from fake_cast import FakeCastAdapter, FakeDiscovery

ROOT = Path(__file__).resolve().parent.parent.parent


MEDIA = ROOT / "tests" / "media"


HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


needs_media = pytest.mark.skipif(
    not (HAVE_FFMPEG and (MEDIA / "container_ts.ts").is_file()),
    reason="needs ffmpeg and the generated tests/media",
)


TOOLS = FfmpegTools("ffmpeg", "ffprobe", "test", (7, 0))


def dev(
    name: str = "Living room", model: str | None = "Chromecast", host: str = "192.0.2.10"
) -> Any:
    return DeviceInfo(str(uuid.uuid4()), name, host, 8009, model, "cast")


class Announcing(FakeDiscovery):
    """Announces its devices as soon as discovery starts (from the executor thread, like mDNS)."""

    def __init__(self, devices: Sequence[DeviceInfo]) -> None:
        super().__init__()
        self.devices = devices

    def start(self, on_change: Any) -> None:
        super().start(on_change)
        for info in self.devices:
            on_change(DiscoveryKind.ADDED, info)


class Adapter(FakeCastAdapter):
    """Fetches the URL it is given (like the device), then plays and ends (or not)."""

    def __init__(self, *, end_after: float | None = 0.05, fetch: bool = True, **kw: Any) -> None:
        super().__init__(**kw)
        self.end_after = end_after
        self.fetch = fetch
        self.fetched: list[tuple[int, str | None, bytes]] = []
        self.requests: list[LoadRequest] = []

    async def load(self, request: LoadRequest) -> None:
        self.requests.append(request)
        if self.fetch:
            async with aiohttp.ClientSession() as session, session.get(request.url) as response:
                body = await response.read()
                self.fetched.append((response.status, response.headers.get("Content-Type"), body))
        await super().load(request)
        if self.end_after is not None:
            asyncio.get_running_loop().call_later(self.end_after, self.simulate_end_of_media)


def keys(*presses: str, delay: float = 0.15) -> Callable[[], AsyncIterator[str]]:
    async def generate() -> AsyncIterator[str]:
        for press in presses:
            await asyncio.sleep(delay)
            yield press
        await asyncio.Event().wait()

    return generate


class Rig:
    def __init__(
        self,
        devices: Sequence[DeviceInfo] | None = None,
        adapter: Adapter | None = None,
        key_source: Callable[[], AsyncIterator[str]] | None = None,
        tools: Any = None,
    ) -> None:
        self.adapter = adapter or Adapter()
        self.discovery = Announcing([dev()] if devices is None else devices)
        self.servers: list[MediaServer] = []
        self.services = cli.Services(
            discovery=lambda: self.discovery,
            adapter=lambda: self.adapter,
            tools=tools or self._tools,
            server=self._server,
            keys=key_source or keys(),
        )

    @staticmethod
    async def _tools() -> FfmpegTools:
        return TOOLS

    def _server(self, device: Device) -> MediaServer:
        server = MediaServer("127.0.0.1", PortRange(38100, 38199), allow_loopback=True)
        self.servers.append(server)
        return server


@pytest.fixture(autouse=True)
def quiet_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "setup_logging", lambda **_: None)


def run(capsys: pytest.CaptureFixture[str], rig: Rig | None, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv), rig.services if rig else None)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def fake_probe(monkeypatch: pytest.MonkeyPatch, info: MediaInfo | Exception) -> None:
    async def fake(path: Path, **_: Any) -> MediaInfo:
        if isinstance(info, Exception):
            raise info
        return replace(info, path=path)

    monkeypatch.setattr(cli, "probe", fake)


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"0123456789" * 100)
    return path


async def _real_tools() -> FfmpegTools:
    return await find_tools_async()


def fake_ffmpeg_dir(directory: Path) -> Path:
    """Good fake ffmpeg and ffprobe (6.1, shell-free scripts) in ``directory``; returns ffmpeg."""
    directory.mkdir(parents=True)
    for tool in ("ffmpeg", "ffprobe"):
        script = directory / tool
        banner = f"{tool} version 6.1 Copyright (c) 2000-2023 the FFmpeg developers\n"
        script.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({banner!r})\n")
        script.chmod(0o755)
    return directory / "ffmpeg"


def configure_ffmpeg(path: Path) -> None:
    """Write ``path`` as the ``ffmpeg_path`` setting into the (test-isolated) settings file."""
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(f'[ffmpeg]\npath = "{path}"\n', encoding="utf-8")
