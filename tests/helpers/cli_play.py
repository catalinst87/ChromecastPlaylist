"""CLI ``play`` rig: scripted device, clips and core threads."""

import asyncio
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist import cli
from chromecastplaylist.core.cast_adapter import (
    CastState,
    DeviceInfo,
    DiscoveryKind,
)
from chromecastplaylist.core.device_manager import Device
from chromecastplaylist.core.errors import MediaNotFoundError
from chromecastplaylist.core.ffmpeg import FfmpegTools
from chromecastplaylist.core.models import MediaInfo
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from decision_helpers import media
from fake_cast import FakeCastAdapter, FakeDiscovery, wait_until

TOOLS = FfmpegTools("ffmpeg", "ffprobe", "test", (7, 0))


def dev(name: str = "Living room") -> DeviceInfo:
    return DeviceInfo(str(uuid.uuid4()), name, "192.0.2.10", 8009, "Chromecast", "cast")


class Announcing(FakeDiscovery):
    def __init__(self, devices: Sequence[DeviceInfo]) -> None:
        super().__init__()
        self.devices = devices

    def start(self, on_change: Any) -> None:
        super().start(on_change)
        for info in self.devices:
            on_change(DiscoveryKind.ADDED, info)


def on_core(adapter: FakeCastAdapter, fn: Callable[..., object], *args: object) -> None:
    """Run a device script on the core thread (where the fake delivers its events)."""
    assert adapter._loop is not None
    adapter._loop.call_soon_threadsafe(fn, *args)


async def playing(adapter: FakeCastAdapter, loads: int = 1) -> None:
    await wait_until(lambda: len(adapter.loads) >= loads and adapter.state is CastState.PLAYING)


def finish(adapter: FakeCastAdapter) -> None:
    on_core(adapter, adapter.simulate_end_of_media)


Script = Callable[[FakeCastAdapter], AsyncIterator[str]]


class Rig:
    def __init__(
        self,
        script: Script | None = None,
        *,
        adapter: FakeCastAdapter | None = None,
        devices: Sequence[DeviceInfo] | None = None,
        tools: Any = None,
    ) -> None:
        self.adapter = adapter or FakeCastAdapter()
        self.discovery = Announcing([dev()] if devices is None else devices)
        self.servers: list[MediaServer] = []
        self.script = script

        async def found() -> FfmpegTools:
            return TOOLS

        self.services = cli.Services(
            discovery=lambda: self.discovery,
            adapter=lambda: self.adapter,
            tools=tools or found,
            server=self._server,
            keys=self._keys,
        )

    def _server(self, _device: Device) -> MediaServer:
        server = MediaServer("127.0.0.1", PortRange(38200, 38299), allow_loopback=True)
        self.servers.append(server)
        return server

    async def _keys(self) -> AsyncIterator[str]:
        if self.script is not None:
            async for key in self.script(self.adapter):
                yield key
        await asyncio.Event().wait()

    def names(self) -> list[object]:
        return [c[0] for c in self.adapter.calls]


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "setup_logging", lambda **_: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    async def fake_probe(path: Path, **_: Any) -> MediaInfo:
        if not path.is_file():  # noqa: ASYNC240 - a test double
            raise MediaNotFoundError("missing")
        return replace(media("mp4"), path=path)  # H.264 + AAC in MP4: direct on a Gen1

    monkeypatch.setattr("chromecastplaylist.core.service.probe", fake_probe)


@pytest.fixture
def clips(tmp_path: Path) -> list[Path]:
    paths = []
    for name in ("one.mp4", "two.mp4"):
        path = tmp_path / name
        path.write_bytes(b"0123456789" * 100)
        paths.append(path)
    return paths


def core_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "core-loop"]


def run(capsys: pytest.CaptureFixture[str], rig: Rig, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv), rig.services)
    captured = capsys.readouterr()
    assert core_threads() == []  # every path shuts the core down
    return code, captured.out, captured.err


def play(*files: Path, extra: Sequence[str] = ()) -> list[str]:
    return ["play", *map(str, files), "--device", "living", *extra]
