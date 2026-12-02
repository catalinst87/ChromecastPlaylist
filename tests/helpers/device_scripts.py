"""Fakes for the device scripts in ``scripts/`` (``spike_cast.py``,
``device_subtitles.py``, ``device_reconnect.py``).
"""

import shutil
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import aiohttp
import pytest

from chromecastplaylist.core import tempspace
from chromecastplaylist.core.cast_adapter import (
    CastState,
    DeviceInfo,
    DiscoveryKind,
    LoadRequest,
    MediaStatus,
    ReceiverStatus,
)
from chromecastplaylist.core.errors import CastConnectError
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.service import CoreDeps
from chromecastplaylist.core.subtitles import SubtitleCache
from fake_cast import FakeCastAdapter, FakeDiscovery
from script_modules import load_script

# --- spike_cast.py: fake session that reads the URL like the Gen1 ---


sc = load_script("spike_cast")


HAVE_FFMPEG = shutil.which("ffmpeg") is not None


class _FakeDevice:
    """Reads a URL the way the Gen1 does: one GET kept open; a seek sends a second GET."""

    def __init__(self) -> None:
        self.url = ""
        self.got = 0
        self.ended: str | None = None  # "clean" or the error type name
        self.second: int | None = None

    def fetch(self, url: str) -> None:
        assert url.startswith("http://127.0.0.1:")  # the product server on loopback only
        self.url = url
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            with urllib.request.urlopen(self.url, timeout=30) as resp:  # noqa: S310
                while chunk := resp.read(64 * 1024):
                    self.got += len(chunk)
            self.ended = "clean"
        except Exception as exc:  # the body was cut
            self.ended = type(exc).__name__

    def again(self) -> None:
        try:
            with urllib.request.urlopen(self.url, timeout=10) as resp:  # noqa: S310
                self.second = resp.status
        except urllib.error.HTTPError as exc:
            self.second = exc.code


class _FakeMc:
    status = None

    def __init__(self, device: _FakeDevice) -> None:
        self.device = device

    def seek(self, target: float, timeout: float = 0) -> None:
        self.device.again()

    def stop(self, timeout: float = 0) -> None:
        pass


class _FakeSession:
    def __init__(self) -> None:
        self.rec = sc.Recorder()
        self.info = SimpleNamespace(host="127.0.0.1")
        self.port = 20651
        self.device = _FakeDevice()
        self.mc = _FakeMc(self.device)

    def play(self, url: str, ctype: str, *, name: str) -> tuple[int, str]:
        mark = self.rec.mark()
        self.rec.add("load", name=name)
        self.device.fetch(url)
        return mark, url

    def observe(self, name: str, mark: int, seconds: float) -> dict[str, object]:
        deadline = time.monotonic() + 15
        while self.device.got < 1024 and time.monotonic() < deadline:
            time.sleep(0.05)
        ok = self.device.got >= 1024
        return {"reached_playing": ok, "t_to_playing": 1.0 if ok else None,
                "verdict": "PLAYING" if ok else "NO_PLAYBACK", "times": [1.0, 3.0, 5.0],
                "error_codes": [], "duration": 8.0, "idle_reasons_seen": []}  # fmt: skip

    def poll_time(self) -> float:
        return 5.0


# --- device_subtitles.py: fake that records the cue text per track ---


subtitles_script = load_script("device_subtitles")


class FetchingFake(FakeCastAdapter):
    """Downloads the active track like the Gen1 does; remembers the cue text it got."""

    texts: ClassVar[dict[int, str]] = {}

    async def load(self, request: LoadRequest) -> None:
        self.urls = {t.track_id: t.url for t in request.tracks}
        await super().load(request)
        await self._fetch(request.active_track_ids)

    async def set_active_tracks(self, track_ids: Sequence[int]) -> None:
        await super().set_active_tracks(track_ids)
        await self._fetch(tuple(track_ids))

    async def _fetch(self, ids: tuple[int, ...]) -> None:
        async with aiohttp.ClientSession() as http:
            for i in ids:
                async with http.get(self.urls[i]) as response:
                    assert response.status == 200
                    assert response.headers["Access-Control-Allow-Origin"] == "*"
                    FetchingFake.texts[i] = await response.text()


def _patch(monkeypatch: pytest.MonkeyPatch, fakes: list[FetchingFake]) -> None:
    def make() -> FetchingFake:
        fakes.append(FetchingFake())
        return fakes[-1]

    monkeypatch.setattr(subtitles_script, "PyChromecastAdapter", make)
    monkeypatch.setattr(subtitles_script, "local_address_for", lambda _hosts: "127.0.0.1")
    monkeypatch.setattr(subtitles_script, "STEP_CLIP_SECONDS", 30)  # keep the build short
    monkeypatch.setattr(subtitles_script, "GATE_POLL_S", 0.02)


# --- device_reconnect.py: recorder, receiver and discovery fakes ---


reconnect_script = load_script("device_reconnect")


Rec = reconnect_script.Rec


URL = "http://192.0.2.1:8000/media/token/file.mp4"  # documentation address, never a real one


MEDIA = Path(__file__).parent.parent / "media"


def media(session: int | None = 1, t: float = 0.0, at: float = 0.0, **kw: object) -> MediaStatus:
    fields: dict[str, object] = {
        "state": CastState.PLAYING,
        "idle_reason": None,
        "media_session_id": session,
        "current_time": t,
        "duration": 600.0,
        "content_id": URL,
        "active_track_ids": (),
        "playback_rate": 1.0,
        "supports_seek": True,
        "received_at": at,
    } | kw
    return MediaStatus(**fields)  # type: ignore[arg-type]


def receiver(app: str | None) -> ReceiverStatus:
    return ReceiverStatus(app, None, 1.0, False, False)


def ev(t: float, what: object) -> object:
    return Rec(t, "event", what)


def call(t: float, name: str, note: str = "start") -> object:
    return Rec(t, "call", name, note)


class Device(FakeCastAdapter):
    """Advances its position while playing, so status polls show real-looking drift."""

    def __init__(self) -> None:
        super().__init__()
        self._since = time.monotonic()

    async def request_status(self) -> None:
        now = time.monotonic()
        if self.state is CastState.PLAYING:
            self.position += now - self._since
        self._since = now
        await super().request_status()

    def act(self, fn: object) -> None:
        assert self._loop is not None
        post_to_loop(self._loop, fn)  # type: ignore[arg-type]

    def unplug(self) -> None:
        self.connect_error = CastConnectError("no device")
        self.simulate_socket_loss()

    def replug(self) -> None:
        self.connect_error = None


INFO = DeviceInfo("0a1b2c3d-56b1-4a1f-9a37-6f44b4e1b001", "Living Room", "127.0.0.1", 8009)


class Discovery(FakeDiscovery):
    def start(self, on_change: object) -> None:
        super().start(on_change)  # type: ignore[arg-type]
        self.announce(DiscoveryKind.ADDED, INFO)


FAST = reconnect_script.Timeouts(
    action=10, lost=20, replug=20, drift=1.0, poll=0.2, probe=0.1, play=30, settle=0.3
)


@pytest.fixture
def clip() -> Path:
    path = MEDIA / "ext_sub.mp4"
    if shutil.which("ffmpeg") is None or not path.is_file():
        pytest.skip("needs ffmpeg and the generated fixtures")
    return path


def deps(tmp_path: Path, device: Device) -> CoreDeps:
    tempspace.configure(tmp_path / "temp")
    return CoreDeps(
        discovery=Discovery,
        adapter=lambda: device,
        server=lambda _d: MediaServer("127.0.0.1", PortRange(21400, 21499), allow_loopback=True),
        subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
    )
