"""FT2.6 core end-to-end tests: web stream playback, relay, subtitles, expiry, resume, privacy.

Uses a real local HTTP upstream server, real ``LoopbackRelay`` (with ``allow_private_upstreams``
for localhost tests), real ``ExtensionListener`` + fake WebSocket client, ``FakeCastAdapter``,
real ``MediaServer``, real SQLite ``Store``, and real ``ffmpeg``/``ffprobe``.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import io
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web

from chromecastplaylist.core import decision, playlists, resume, tempspace
from chromecastplaylist.core.cast_adapter import (
    ConnectionEvent,
    ConnectionState,
    DeviceInfo,
    DiscoveryKind,
)
from chromecastplaylist.core.commands import (
    CancelWebStreamWait,
    ClearWebStream,
    LoadFiles,
    Pause,
    Play,
    PlayItem,
    PlayWebStream,
    RemoveWatched,
    Seek,
    SelectDevice,
    SelectSubtitle,
    SetSubtitleDelay,
    Stop,
    UpdateSettings,
)
from chromecastplaylist.core.decision import PlanChoices
from chromecastplaylist.core.devices import DEFAULT_PROFILE
from chromecastplaylist.core.errors import (
    CastConnectError,
    MediaNotFoundError,
    NoFreePortError,
    NotConnectedError,
    ProbeError,
    WebStreamExpiredError,
    WebStreamNotReadyError,
    WebStreamNoVideoError,
)
from chromecastplaylist.core.events import (
    ErrorOccurred,
    Event,
    PlaybackSource,
    PlayerState,
    WebStreamPhase,
)
from chromecastplaylist.core.extension_listener import ExtensionListener
from chromecastplaylist.core.models import (
    AudioStream,
    MediaInfo,
    PlayMode,
    VideoStream,
)
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.power import FakePowerAdapter
from chromecastplaylist.core.relay import LoopbackRelay, RelayConfig
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.store import Store
from chromecastplaylist.core.subtitles import SubtitleCache
from chromecastplaylist.core.webstream import (
    StreamVariant,
    constant_query_params,
    normalise_page_url,
    page_key,
    variant_lists_video,
)
from fake_cast import FakeCastAdapter, FakeDiscovery

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
requires_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe required")

ORIGIN = "chrome-extension://" + "d" * 32
SAMPLE_VTT = (
    b"WEBVTT\n\n"
    b"STYLE\n::cue { color: yellow; }\n\n"
    b"REGION\nid:top\nwidth:80%\n\n"
    b"00:00:01.000 --> 00:00:03.500 region:top align:start\nHello verbatim\n\n"
    b"00:00:05.000 --> 00:00:07.500\nSecond cue\n"
)
SAMPLE_SRT = (
    b"1\r\n00:00:01,000 --> 00:00:03,000\r\nHello from SRT\r\n\r\n"
    b"2\r\n00:00:05,000 --> 00:00:07,000\r\nLater cue\r\n"
)
SAMPLE_ASS = (
    b"[Script Info]\nScriptType: v4.00+\n\n"
    b"[V4+ Styles]\n"
    b"Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    b"Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
    b"Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    b"Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
    b"0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    b"[Events]\n"
    b"Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    b"Dialogue: 0,0:00:01.00,0:00:03.50,Default,,0,0,0,,{\\b1}Hallo aus ASS{\\b0}\n"
)
SAMPLE_CP1252_SRT = "1\r\n00:00:01,000 --> 00:00:03,000\r\nCafé naïve\r\n".encode("cp1252")
SECRET_TOKEN = "super-secret-signed-token-998877"  # noqa: S105
SECRET_COOKIE = "session_secret=topsecretcookievalue"  # noqa: S105
SECRET_PAGE_PATH = "/private-watch/secret-show-slug"  # noqa: S105
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAKUlEQVR4nO3NQQ0AAAgEoNP+nTWFD"
    "x4gY2ZmZmZmZmZmZmZmZmZmZn4W2wAA/7Q4GAAAAABJRU5ErkJggg=="
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_media_assets(root: Path) -> dict[str, Path]:
    """Generate minimal real HLS (video+audio), MP4 (faststart), and audio-only HLS clips."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    hls_dir = root / "hls"
    hls_dir.mkdir(parents=True, exist_ok=True)
    # 8-second H.264 + AAC HLS (4 x 2 s TS segments so seek by restart has real keyframes).
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=25:duration=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=8",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "50",
            "-keyint_min",
            "50",
            "-sc_threshold",
            "0",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "hls",
            "-hls_time",
            "2",
            "-hls_list_size",
            "0",
            "-hls_segment_filename",
            str(hls_dir / "seg%d.ts"),
            str(hls_dir / "index.m3u8"),
        ],
        check=True,
    )
    # Faststart MP4 (which would be DIRECT for local files, must be REMUX for web streams).
    mp4 = root / "clip.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=25:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(mp4),
        ],
        check=True,
    )
    # Audio-only HLS for L7 test.
    audio_dir = root / "audio_hls"
    audio_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=4",
            "-c:a",
            "aac",
            "-f",
            "hls",
            "-hls_time",
            "2",
            "-hls_list_size",
            "0",
            "-hls_segment_filename",
            str(audio_dir / "seg%d.ts"),
            str(audio_dir / "index.m3u8"),
        ],
        check=True,
    )
    return {"hls": hls_dir, "mp4": mp4, "audio_hls": audio_dir}


class FakeUpstream:
    """Real local HTTP server on a background thread acting as a streaming CDN."""

    def __init__(self, assets: dict[str, Path]) -> None:
        self.assets = assets
        self.expire_status: int | None = None
        self.expire_segments_after: int | None = None
        self.segment_requests = 0
        self.seen_cookies: list[str] = []
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self._runner: web.AppRunner | None = None
        self.port = self._run(self._start())

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    async def _start(self) -> int:
        app = web.Application()
        app.router.add_get("/hls/master.m3u8", self._master)
        app.router.add_get("/hls/audio_master.m3u8", self._audio_master)
        app.router.add_get("/hls/genuine_audio_master.m3u8", self._genuine_audio_master)
        app.router.add_get("/hls/{name}", self._hls_file)
        app.router.add_get("/audio_hls/{name}", self._audio_hls_file)
        app.router.add_get("/file/clip.mp4", self._mp4_file)
        app.router.add_get("/file/corrupt.mp4", self._corrupt_file)
        app.router.add_get("/subs/en.vtt", self._sub_vtt)
        app.router.add_get("/subs/fr.srt", self._sub_srt)
        app.router.add_get("/subs/de.ass", self._sub_ass)
        app.router.add_get("/subs/cp1252.srt", self._sub_cp1252)
        app.router.add_get("/subs/broken.vtt", self._sub_broken)
        app.router.add_get("/subs/huge.vtt", self._sub_huge)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        port = int(sock.getsockname()[1])
        site = web.SockSite(runner, sock)
        await site.start()
        self._runner = runner
        return port

    def _check_auth(self, request: web.Request) -> web.Response | None:
        if "Cookie" in request.headers:
            self.seen_cookies.append(request.headers["Cookie"])
        if self.expire_status is not None:
            return web.Response(status=self.expire_status, text="expired")
        return None

    async def _master(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        body = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=320x180,CODECS="avc1.64001e,mp4a.40.2"\n'
            f"index.m3u8?sig={SECRET_TOKEN}\n"
        )
        return web.Response(text=body, content_type="application/vnd.apple.mpegurl")

    async def _audio_master(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        body = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"\n'
            f"/audio_hls/index.m3u8?sig={SECRET_TOKEN}\n"
        )
        return web.Response(text=body, content_type="application/vnd.apple.mpegurl")

    async def _genuine_audio_master(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        body = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"\n'
            f"/audio_hls/index.m3u8?sig={SECRET_TOKEN}\n"
        )
        return web.Response(text=body, content_type="application/vnd.apple.mpegurl")

    async def _hls_file(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        name = request.match_info["name"]
        if name.endswith(".ts"):
            self.segment_requests += 1
            if (
                self.expire_segments_after is not None
                and self.segment_requests > self.expire_segments_after
            ):
                return web.Response(status=403, text="segment expired")
        target = self.assets["hls"] / name
        if not target.is_file():
            return web.Response(status=404)
        return web.FileResponse(target)

    async def _audio_hls_file(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        target = self.assets["audio_hls"] / request.match_info["name"]
        if not target.is_file():
            return web.Response(status=404)
        return web.FileResponse(target)

    async def _mp4_file(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        return web.FileResponse(self.assets["mp4"])

    async def _corrupt_file(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        return web.Response(body=b"not a valid media container", content_type="video/mp4")

    async def _sub_vtt(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        return web.Response(body=SAMPLE_VTT, content_type="text/vtt")

    async def _sub_srt(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        return web.Response(body=SAMPLE_SRT, content_type="text/plain")

    async def _sub_ass(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        return web.Response(body=SAMPLE_ASS, content_type="text/plain")

    async def _sub_cp1252(self, request: web.Request) -> web.StreamResponse:
        if (err := self._check_auth(request)) is not None:
            return err
        return web.Response(body=SAMPLE_CP1252_SRT, content_type="text/plain")

    async def _sub_broken(self, _request: web.Request) -> web.StreamResponse:
        return web.Response(status=500, text="upstream error")

    async def _sub_huge(self, _request: web.Request) -> web.StreamResponse:
        # Exceeds subtitles.MAX_BYTES (16 MiB)
        return web.Response(
            body=b"WEBVTT\n\n"
            + (b"00:00:01.000 --> 00:00:02.000\n" + b"x" * 1024 + b"\n\n") * 17000,
            content_type="text/vtt",
        )

    def stop(self) -> None:
        async def _close() -> None:
            if self._runner is not None:
                await self._runner.cleanup()

        self._run(_close())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


class FakeExtensionClient:
    """Fake browser extension speaking the real FT2.3/FT2.4 JSON WebSocket protocol."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.session: aiohttp.ClientSession | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.token: str | None = None

    def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    def pair_and_connect(self, service: CoreService, browser: str = "Brave") -> None:
        async def _connect_pair() -> dict[str, Any]:
            self.session = aiohttp.ClientSession()
            self.ws = await self.session.ws_connect(
                f"http://127.0.0.1:{self.port}/ws", headers={"Origin": ORIGIN}
            )
            await self.ws.send_str(json.dumps({"v": 1, "type": "pair_request", "browser": browser}))
            msg = await self.ws.receive(timeout=5)
            return json.loads(msg.data)  # type: ignore[no-any-return]

        frame = self._run(_connect_pair())
        assert frame["type"] == "pair_code"
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = service.extension_state()
            if st is not None and st.request is not None:
                break
            time.sleep(0.02)
        service.answer_extension_pairing(True)
        paired = self.receive()
        assert paired["type"] == "pair_result"
        assert paired.get("token")
        self.token = str(paired["token"])
        _wait_until(
            lambda: (st := service.extension_state()) is not None and st.online and st.enabled
        )

    def send_stream(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.send(payload)
        ack = self.receive(timeout=5.0)
        assert ack["type"] == "stream_ack"
        return ack

    def send(self, payload: dict[str, Any]) -> None:
        assert self.ws is not None
        self._run(self.ws.send_str(json.dumps(payload)))

    def receive(self, timeout: float = 5.0) -> dict[str, Any]:
        assert self.ws is not None
        msg = self._run(self.ws.receive(timeout=timeout))
        assert msg.type is aiohttp.WSMsgType.TEXT, msg
        return json.loads(msg.data)  # type: ignore[no-any-return]

    def close(self) -> None:
        async def _close() -> None:
            if self.ws is not None:
                await self.ws.close()
            if self.session is not None:
                await self.session.close()

        self._run(_close())
        self.ws = self.session = None

    def stop(self) -> None:
        self.close()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


def _wait_until(predicate: Any, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("timed out waiting for condition")


def _stream_payload(
    upstream: FakeUpstream,
    *,
    kind: str = "hls",
    master_path: str = "/hls/master.m3u8",
    page_url: str = f"https://streamsite.example{SECRET_PAGE_PATH}?ep=7",
    title: str = "Starfall Academy",
    episode: int = 7,
    variants: list[dict[str, Any]] | None = None,
    subtitles: list[dict[str, Any]] | None = None,
    episodes: list[dict[str, Any]] | None = None,
    include_poster: bool = True,
) -> dict[str, Any]:
    base = upstream.base
    if variants is None:
        variants = (
            [
                {
                    "url": f"{base}/hls/index.m3u8?sig={SECRET_TOKEN}",
                    "bandwidth": 800_000,
                    "width": 320,
                    "height": 180,
                    "codecs": "avc1.64001e,mp4a.40.2",
                }
            ]
            if kind == "hls"
            else []
        )
    if subtitles is None:
        subtitles = [
            {
                "url": f"{base}/subs/en.vtt?sig={SECRET_TOKEN}",
                "label": "English",
                "language": "en",
                "format": "vtt",
                "default": True,
            },
            {
                "url": f"{base}/subs/fr.srt?sig={SECRET_TOKEN}",
                "label": "French",
                "language": "fr",
                "format": "srt",
                "default": False,
            },
        ]
    if episodes is None:
        episodes = [
            {
                "number": 6,
                "label": "6",
                "title": "Drift",
                "url": f"https://streamsite.example{SECRET_PAGE_PATH}?ep=6",
                "current": False,
                "opened": True,
            },
            {
                "number": 7,
                "label": "7",
                "title": "The Quiet Comet",
                "url": page_url,
                "current": True,
                "opened": True,
            },
            {
                "number": 8,
                "label": "8",
                "title": "Eclipse Drill",
                "url": f"https://streamsite.example{SECRET_PAGE_PATH}?ep=8",
                "current": False,
                "opened": False,
            },
        ]
    payload: dict[str, Any] = {
        "v": 1,
        "id": "req-1",
        "type": "stream",
        "tab_id": 42,
        "page_url": page_url,
        "domain": "streamsite.example",
        "kind": kind,
        "master_url": f"{base}{master_path}?sig={SECRET_TOKEN}",
        "headers": {
            "Referer": "https://streamsite.example/",
            "Cookie": SECRET_COOKIE,
        },
        "variants": variants,
        "audio_renditions": [],
        "subtitles": subtitles,
        "server_label": "HD-1",
        "metadata": {
            "title": title,
            "season": 1,
            "episode": episode,
            "episode_title": "The Quiet Comet",
            "audio_label": "Sub",
            "duration_s": 8.0,
        },
        "episodes": episodes,
    }
    if include_poster:
        b64 = base64.b64encode(TINY_PNG).decode("ascii")
        payload["poster"] = {
            "type": "image/png",
            "data": b64,
            "source": "og",
        }
        payload["favicon"] = {
            "type": "image/png",
            "data": b64,
        }
    return payload


class Rig:
    """End-to-end CoreService + FakeCastAdapter + LoopbackRelay + ExtensionListener harness."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        db_path: Path | None = None,
        refresh_timeout_s: float = 10.0,
        autostart: bool = True,
    ) -> None:
        self.tmp_path = tmp_path
        self.db_path = db_path or (tmp_path / "app.db")
        tempspace.configure(tmp_path / "temp")
        self.ext_port = _free_port()
        self.adapter = FakeCastAdapter()
        self.discovery = FakeDiscovery()
        self.device = DeviceInfo("dev-1", "Living Room", "127.0.0.1", 8009, "Chromecast", "cast")
        self.events: list[Event] = []
        self.relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True))
        deps = CoreDeps(
            adapter=lambda: self.adapter,
            discovery=lambda: self.discovery,
            server=lambda _d: MediaServer(
                "127.0.0.1", PortRange(20900, 20999), allowed_ips=["127.0.0.1"]
            ),
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
            store=lambda: Store(self.db_path),
            extension=lambda: ExtensionListener(self.ext_port),
            relay=lambda: self.relay,
            thumbnails=False,
            durations=False,
        )
        self.service = CoreService(
            deps,
            position_interval=0.0,
            resume_rule=resume.ResumeRule(min_s=1.0, tail_s=1.0),
            power=FakePowerAdapter(),
            web_refresh_timeout_s=refresh_timeout_s,
        )
        self.service.start()
        self.service.subscribe(self.events.append)
        self.discovery.announce(DiscoveryKind.ADDED, self.device)
        _wait_until(lambda: bool(self.service.snapshot().devices.available))
        self.service.dispatch(SelectDevice(self.device.uuid))
        _wait_until(lambda: self.service.snapshot().devices.selected == self.device.uuid)
        if not autostart:
            self.service.dispatch(UpdateSettings(web_stream_autostart=False))
            self.service.flush()

    def connect_extension(self) -> FakeExtensionClient:
        client = FakeExtensionClient(self.ext_port)
        client.pair_and_connect(self.service)
        return client

    def close(self) -> None:
        self.service.shutdown()


@pytest.fixture(scope="module")
def media_assets(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg/ffprobe required")
    return _make_media_assets(tmp_path_factory.mktemp("ws_media"))


@pytest.fixture
def upstream(media_assets: dict[str, Path]) -> Iterator[FakeUpstream]:
    srv = FakeUpstream(media_assets)
    yield srv
    srv.stop()


# ---- pure unit tests (no ffmpeg needed) -----------------------------------------------------


def test_normalise_page_url_and_constant_query_params() -> None:
    urls = [
        "https://Example.COM/watch/show/?ep=1&server=hd1&utm_source=abc#top",
        "https://example.com/watch/show?ep=2&server=hd1",
    ]
    const = constant_query_params(urls)
    assert const == frozenset({"server"})
    assert normalise_page_url(urls[0], ignore_params=const) == "https://example.com/watch/show?ep=1"
    assert page_key(urls[0], ignore_params=const) == page_key(
        "https://example.com/watch/show?ep=1&utm_medium=x&fbclid=99", ignore_params=const
    )


def test_variant_lists_video_distinguishes_video_and_audio_only() -> None:
    assert variant_lists_video(StreamVariant("https://x/v.m3u8", width=1920, height=1080))
    assert variant_lists_video(StreamVariant("https://x/v.m3u8", codecs="avc1.640028,mp4a.40.2"))
    assert not variant_lists_video(StreamVariant("https://x/a.m3u8", codecs="mp4a.40.2"))


def test_decision_plan_forbids_direct_for_web_streams() -> None:
    info = MediaInfo(
        path=Path("webstream"),
        format_name="mp4",
        size=0,
        duration=120.0,
        faststart=True,
        video=(VideoStream(0, "h264", 1280, 720, profile="High", level=40, fps=24.0),),
        audio=(AudioStream(1, "aac", 2, language="en"),),
    )
    local = decision.plan(info, DEFAULT_PROFILE, PlanChoices(allow_direct=True))
    assert local.mode is PlayMode.DIRECT
    web_plan = decision.plan(info, DEFAULT_PROFILE, PlanChoices(allow_direct=False))
    assert web_plan.mode is PlayMode.REMUX
    assert "web_stream_relay" in web_plan.reasons


def test_web_resume_persistence_leaves_last_path_empty_and_hidden_from_local_queries(
    tmp_path: Path,
) -> None:
    db = tmp_path / "test.db"
    conn = sqlite3.connect(db)
    try:
        from chromecastplaylist.core.store import migrate

        migrate(conn)
        k = page_key("https://streamsite.example/ep/1")
        resume.save_web_resume(conn, k, 123.5, 1440.0, watched=False)
        loaded = resume.load_web_resume(conn, [k])
        assert loaded[k] == resume.WebResume(position=123.5, duration=1440.0, watched=False)
        resume.save_web_resume(conn, k, 0.0, 1440.0, watched=True)
        # Watched mark is monotonic (never cleared by a later non-watched write).
        resume.save_web_resume(conn, k, 42.0, 1440.0, watched=False)
        loaded2 = resume.load_web_resume(conn, [k])
        assert loaded2[k].watched is True
        assert loaded2[k].position == 42.0
        # Raw URL never written; last_path is empty; local watched_media skips empty last_path.
        row = conn.execute(
            "SELECT fingerprint, last_path FROM media WHERE fingerprint = ?",
            (f"web:{k}",),
        ).fetchone()
        assert row == (f"web:{k}", "")
        watched_paths, _ = playlists.watched_media(conn)
        assert not watched_paths
    finally:
        conn.close()


# ---- end-to-end playback, subtitles, seek, expiry, resume, privacy -------------------------


@requires_ffmpeg
def test_hls_autostart_playback_subtitles_verbatim_seek_and_privacy(
    tmp_path: Path, upstream: FakeUpstream, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = Rig(tmp_path)
    ext = rig.connect_extension()
    try:
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)

        snap = rig.service.snapshot()
        assert snap.web_stream.current_source is PlaybackSource.WEB_STREAM
        assert snap.web_stream.phase is WebStreamPhase.PLAYING
        assert snap.web_stream.playing_title == "Starfall Academy · S1 E7"
        assert snap.plan is not None
        assert snap.plan.plan.mode is not PlayMode.DIRECT
        assert snap.media is not None
        assert snap.media.source is not None
        assert snap.media.source.domain == "streamsite.example"
        assert snap.media.source.server_label == "HD-1"
        assert snap.media.source.browser == "Brave"

        # Verify relay forwarded the Cookie header upstream.
        assert any(SECRET_COOKIE in c for c in upstream.seen_cookies)

        # L6: default WebVTT subtitle served verbatim (STYLE, REGION, cue settings preserved).
        load_req = rig.adapter.loads[-1]
        assert len(load_req.tracks) == 2
        vtt_bytes = urllib.request.urlopen(load_req.tracks[0].url, timeout=5).read()  # noqa: S310
        assert vtt_bytes == SAMPLE_VTT

        # SRT subtitle converted to WebVTT cleanly.
        srt_vtt = urllib.request.urlopen(load_req.tracks[1].url, timeout=5).read().decode("utf-8")  # noqa: S310
        assert srt_vtt.startswith("WEBVTT")
        assert "Hello from SRT" in srt_vtt

        # L5: seek by restart shifts WebVTT cues by -measured_offset (preserving STYLE/REGION).
        loads_before = len(rig.adapter.loads)
        rig.service.dispatch(Seek(4.0))
        _wait_until(lambda: len(rig.adapter.loads) > loads_before)
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        restarted_req = rig.adapter.loads[-1]
        shifted_vtt = urllib.request.urlopen(restarted_req.tracks[0].url, timeout=5).read().decode()  # noqa: S310
        assert "STYLE" in shifted_vtt
        assert "REGION" in shifted_vtt
        assert "region:top align:start" in shifted_vtt
        assert "Second cue" in shifted_vtt
        assert "00:00:01.000 --> 00:00:03.500" not in shifted_vtt
        assert "00:00:05.000 --> 00:00:07.500" not in shifted_vtt

        # Privacy check: no URL path/token/cookie/poster bytes in snapshot, events, command or logs.
        assert rig.service._relay_session is not None
        relay_token = rig.service._relay_session.token
        all_text = "\n".join(
            [
                snap.to_json(),
                *(ev.to_json() for ev in rig.events),
                snap.plan.command or "",
                *(rec.getMessage() for rec in caplog.records),
            ]
        )
        for secret in (SECRET_TOKEN, SECRET_COOKIE, SECRET_PAGE_PATH, relay_token):
            assert secret not in all_text, f"secret leaked: {secret!r}"
        assert "token=***" in (snap.plan.command or "")
        assert rig.service.web_stream_poster() is not None
        assert rig.service.web_stream_favicon() is not None
        assert rig.service.web_stream_page_url() == (
            f"https://streamsite.example{SECRET_PAGE_PATH}?ep=7"
        )
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_file_mp4_stream_never_direct_and_w1_when_autostart_off(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    rig = Rig(tmp_path, autostart=False)
    ext = rig.connect_extension()
    try:
        ext.send_stream(
            _stream_payload(
                upstream,
                kind="file",
                master_path="/file/clip.mp4",
                variants=[],
                subtitles=[],
                episodes=[],
            )
        )
        _wait_until(lambda: rig.service.snapshot().web_stream.stream is not None)
        # Autostart off -> waits in W1 READY without starting playback.
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY
        assert rig.service.snapshot().state is PlayerState.IDLE

        rig.service.dispatch(PlayWebStream(resume=True))
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        plan = rig.service.snapshot().plan
        assert plan is not None
        assert plan.plan.mode is PlayMode.REMUX  # L4: never DIRECT!
        assert "web_stream_relay" in plan.plan.reasons
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_l7_no_video_stream_fails_cleanly_when_variants_list_video(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    rig = Rig(tmp_path, autostart=False)
    ext = rig.connect_extension()
    try:
        ext.send_stream(
            _stream_payload(
                upstream,
                kind="hls",
                master_path="/hls/audio_master.m3u8",
                variants=[
                    {
                        "url": f"{upstream.base}/audio_hls/index.m3u8?sig={SECRET_TOKEN}",
                        "bandwidth": 800_000,
                        "width": 1920,
                        "height": 1080,
                        "codecs": "avc1.640028,mp4a.40.2",
                    }
                ],
                subtitles=[],
            )
        )
        _wait_until(lambda: rig.service.snapshot().web_stream.stream is not None)
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamNoVideoError.code
                for ev in rig.events
            )
        )
        assert not rig.adapter.loads  # never cast audio-only!
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_expiry_triggers_refresh_and_resumes_at_current_position(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    rig = Rig(tmp_path)
    ext = rig.connect_extension()
    try:
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        # Simulate playback advancing to 3.5 s, then upstream returning 403 on a seek restart.
        rig.adapter.position = 3.5
        rig.adapter.emit_threadsafe(rig.adapter._media())
        time.sleep(0.05)
        upstream.expire_status = 403
        rig.service.dispatch(Seek(5.0))
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)

        # Fake extension must receive load_episode with refresh=True.
        cmd = ext.receive(timeout=5.0)
        assert cmd["type"] == "load_episode"
        assert cmd["refresh"] is True
        assert cmd["tab_id"] == 42

        # Upstream works again and extension sends fresh stream -> resumes automatically!
        upstream.expire_status = None
        loads_before = len(rig.adapter.loads)
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: len(rig.adapter.loads) > loads_before)
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_expiry_timeout_fails_cleanly_with_webstream_expired(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    rig = Rig(tmp_path, refresh_timeout_s=0.3)
    ext = rig.connect_extension()
    try:
        upstream.expire_status = 410
        ext.send_stream(_stream_payload(upstream))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamExpiredError.code
                for ev in rig.events
            )
        )
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_resume_persists_across_restart_while_stream_list_clears_and_local_playlist_untouched(
    tmp_path: Path, upstream: FakeUpstream, media_assets: dict[str, Path]
) -> None:
    db = tmp_path / "persist.db"
    # Run 1: play local file, then switch to web stream, save resume, then finish another episode.
    rig1 = Rig(tmp_path / "r1", db_path=db, autostart=False)
    ext1 = rig1.connect_extension()
    try:
        rig1.service.dispatch(LoadFiles((media_assets["mp4"],), 0))
        _wait_until(lambda: rig1.service.snapshot().state is PlayerState.PLAYING)
        local_id = rig1.service.snapshot().queue.current_item_id
        assert local_id is not None

        # While local plays, new web stream arrives -> W11 waits in READY, local keeps playing!
        ext1.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig1.service.snapshot().web_stream.stream is not None)
        assert rig1.service.snapshot().web_stream.phase is WebStreamPhase.READY
        assert rig1.service.snapshot().web_stream.current_source is PlaybackSource.QUEUE

        # Play web stream, advance to 4.5 s (between 2% and 95% of 8 s -> valid resume!), stop.
        rig1.service.dispatch(PlayWebStream(resume=True))
        _wait_until(lambda: rig1.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        rig1.adapter.position = 4.5
        rig1.adapter.emit_threadsafe(rig1.adapter._media())
        time.sleep(0.05)
        rig1.service.dispatch(Stop())
        rig1.service.flush()
        assert rig1.service.snapshot().queue.entries[0].item_id == local_id
        assert rig1.service.snapshot().web_stream.stream is not None
        assert rig1.service.snapshot().web_stream.stream.resume_position is not None
    finally:
        ext1.stop()
        rig1.close()

    # Run 2: restart CoreService on the same DB -> sent stream & episode list cleared,
    # resume restored when the same normalised URL (with extra tracking param) is sent again!
    rig2 = Rig(tmp_path / "r2", db_path=db, autostart=False)
    ext2 = rig2.connect_extension()
    try:
        assert rig2.service.snapshot().web_stream.stream is None
        assert rig2.service.snapshot().web_stream.episodes == ()
        # Re-send same page with tracking query param + fragment.
        ext2.send_stream(
            _stream_payload(
                upstream,
                page_url=f"https://streamsite.example{SECRET_PAGE_PATH}?ep=7&utm_source=test#sec",
            )
        )
        _wait_until(lambda: rig2.service.snapshot().web_stream.stream is not None)
        summary = rig2.service.snapshot().web_stream.stream
        assert summary is not None
        assert summary.resume_position is not None
        assert summary.resume_position > 0

        # Finishing marks watched=True in SQLite.
        rig2.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        assert rig2.adapter._loop is not None
        rig2.adapter._loop.call_soon_threadsafe(rig2.adapter.simulate_end_of_media)
        _wait_until(
            lambda: (
                rig2.service.snapshot().web_stream.stream is not None
                and rig2.service.snapshot().web_stream.stream.watched
            )
        )
        # ClearWebStream empties the in-memory stream and cancels wait cleanly.
        rig2.service.dispatch(ClearWebStream())
        rig2.service.flush()
        assert rig2.service.snapshot().web_stream.stream is None
        assert rig2.service.snapshot().web_stream.phase is WebStreamPhase.IDLE
        rig2.service.dispatch(CancelWebStreamWait())
        rig2.service.flush()
    finally:
        ext2.stop()
        rig2.close()


@requires_ffmpeg
def test_stop_and_shutdown_leave_no_orphan_ffmpeg(tmp_path: Path, upstream: FakeUpstream) -> None:
    rig = Rig(tmp_path)
    ext = rig.connect_extension()
    try:
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        rig.service.dispatch(Stop())
        rig.service.flush()
        assert rig.service._relay_session is None
    finally:
        ext.stop()
        rig.close()
    # Verify no direct child ffmpeg/ffprobe of this test process survived shutdown.
    if os.name == "posix" and Path("/proc").is_dir():
        my_pid = str(os.getpid())
        leftovers = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                status = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            name_line = next((ln for ln in status.splitlines() if ln.startswith("Name:")), "")
            ppid_line = next((ln for ln in status.splitlines() if ln.startswith("PPid:")), "")
            if ppid_line.endswith(f"\t{my_pid}") and any(
                tool in name_line for tool in ("ffmpeg", "ffprobe")
            ):
                leftovers.append(name_line)
        assert not leftovers, f"orphan processes left: {leftovers}"


def _parse_first_cue_start_ms(vtt_text: str) -> int:
    match = re.search(r"(\d+):(\d{2}):(\d{2})\.(\d{3})\s+-->", vtt_text)
    assert match is not None, f"no cue found in:\n{vtt_text}"
    h, m, s, ms = (int(g) for g in match.groups())
    return ((h * 60 + m) * 60 + s) * 1000 + ms


@requires_ffmpeg
def test_multiple_seeks_subtitle_delay_ass_cp1252_broken_and_choices_privacy(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    """Consecutive seeks, delay + measured_offset shift (L5), ASS/cp1252/broken/huge subs,
    and SQLite save_choices keeping last_path == ''."""
    rig = Rig(tmp_path)
    ext = rig.connect_extension()
    try:
        base = upstream.base
        subs = [
            {
                "url": f"{base}/subs/en.vtt?sig={SECRET_TOKEN}",
                "label": "English",
                "language": "en",
                "format": "vtt",
                "default": True,
            },
            {
                "url": f"{base}/subs/de.ass?sig={SECRET_TOKEN}",
                "label": "German",
                "language": "de",
                "format": "ass",
                "default": False,
            },
            {
                "url": f"{base}/subs/cp1252.srt?sig={SECRET_TOKEN}",
                "label": "French",
                "language": "fr",
                "format": "srt",
                "default": False,
            },
            {
                "url": f"{base}/subs/broken.vtt?sig={SECRET_TOKEN}",
                "label": "Broken",
                "language": "es",
                "format": "vtt",
                "default": False,
            },
            {
                "url": f"{base}/subs/huge.vtt?sig={SECRET_TOKEN}",
                "label": "Huge",
                "language": "it",
                "format": "vtt",
                "default": False,
            },
        ]
        ext.send_stream(_stream_payload(upstream, subtitles=subs))
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        assert rig.service._relay_session is not None
        initial_token = rig.service._relay_session.token

        load0 = rig.adapter.loads[-1]
        assert len(load0.tracks) == 5
        # ASS converted to WebVTT with override tags stripped
        ass_vtt = urllib.request.urlopen(load0.tracks[1].url, timeout=5).read().decode("utf-8")  # noqa: S310
        assert ass_vtt.startswith("WEBVTT")
        assert "Hallo aus ASS" in ass_vtt
        assert "{\\b1}" not in ass_vtt
        # Non-UTF-8 cp1252 SRT decoded cleanly
        cp_vtt = urllib.request.urlopen(load0.tracks[2].url, timeout=5).read().decode("utf-8")  # noqa: S310
        assert "Café naïve" in cp_vtt
        # Broken (500) and oversized (>16 MiB) subtitle fetches return 404 without crashing playback
        for broken_idx in (3, 4):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(load0.tracks[broken_idx].url, timeout=10)  # noqa: S310
            assert exc_info.value.code == 404
        assert rig.service.snapshot().state is PlayerState.PLAYING

        # Track the cached web subtitle files created on disk
        cached_sub_files = list(rig.service._web_sub_paths.values())
        assert len(cached_sub_files) >= 2
        assert all(p.is_file() for p in cached_sub_files)

        # Consecutive seeks keep the same relay session alive
        for target in (2.0, 4.0):
            before = len(rig.adapter.loads)
            rig.service.dispatch(Seek(target))
            _wait_until(lambda b=before: len(rig.adapter.loads) > b)
            _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
            assert rig.service._relay_session is not None
            assert rig.service._relay_session.token == initial_token

        # Non-zero SetSubtitleDelay + Seek: verify exact shift = delay - round(measured_offset*1000)
        before_delay = len(rig.adapter.loads)
        rig.service.dispatch(SetSubtitleDelay(1500))
        _wait_until(lambda: len(rig.adapter.loads) > before_delay)
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)

        before_seek = len(rig.adapter.loads)
        rig.service.dispatch(Seek(4.0))
        _wait_until(lambda: len(rig.adapter.loads) > before_seek)
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        restarted = rig.adapter.loads[-1]
        shifted_vtt = urllib.request.urlopen(restarted.tracks[0].url, timeout=5).read().decode()  # noqa: S310
        assert rig.service._output is not None and rig.service._output.stream is not None
        measured_ms = round(rig.service._output.stream.mapper.offset * 1000)
        expected_shift = 1500 - measured_ms
        # Second cue starts at 5000 ms (first cue 1000..3500 may drop/clamp by offset)
        cue_start_ms = _parse_first_cue_start_ms(shifted_vtt)
        if "Hello verbatim" in shifted_vtt:
            assert cue_start_ms == max(1000 + expected_shift, 0)
        else:
            assert "Second cue" in shifted_vtt
            assert cue_start_ms == max(5000 + expected_shift, 0)

        # SelectSubtitle + off persist choices while keeping media.last_path == ""
        rig.service.dispatch(SelectSubtitle("x:1"))
        rig.service.dispatch(SelectSubtitle(None))
        rig.service.flush()
        conn = sqlite3.connect(rig.db_path)
        try:
            rows = conn.execute(
                "SELECT fingerprint, last_path, subtitle_pref, subtitle_delay_ms FROM media"
            ).fetchall()
            assert len(rows) == 1
            assert rows[0][0].startswith("web:")
            assert rows[0][1] == ""
            assert rows[0][2] == resume.SUBTITLE_OFF
            assert rows[0][3] == 1500
        finally:
            conn.close()

        # Stop revokes relay AND unlinks temporary web subtitle cache files
        rig.service.dispatch(Stop())
        rig.service.flush()
        assert rig.service._relay_session is None
        assert all(not p.exists() for p in cached_sub_files)
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_genuine_audio_only_hls_plays_normally(tmp_path: Path, upstream: FakeUpstream) -> None:
    """L7 boundary: HLS with only audio variants plays without webstream_no_video."""
    rig = Rig(tmp_path, autostart=True)
    ext = rig.connect_extension()
    try:
        ext.send_stream(
            _stream_payload(
                upstream,
                kind="hls",
                master_path="/hls/genuine_audio_master.m3u8",
                variants=[
                    {
                        "url": f"{upstream.base}/audio_hls/index.m3u8?sig={SECRET_TOKEN}",
                        "bandwidth": 128_000,
                        "codecs": "mp4a.40.2",
                    }
                ],
                subtitles=[],
            )
        )
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        assert not any(
            isinstance(ev, ErrorOccurred) and ev.code == WebStreamNoVideoError.code
            for ev in rig.events
        )
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_expiry_edge_cases_offline_disconnect_cancel_and_double_403(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    """Expiry while extension offline, disconnect mid-refresh, CancelWebStreamWait, double-403."""
    # 1) PlayWebStream with no stream emits webstream_not_ready
    rig = Rig(tmp_path / "e1", autostart=False, refresh_timeout_s=10.0)
    ext = rig.connect_extension()
    try:
        rig.service.dispatch(PlayWebStream())
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamNotReadyError.code
                for ev in rig.events
            )
        )

        # 2) CancelWebStreamWait during REFRESHING cancels without emitting webstream_expired
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig.service.snapshot().web_stream.stream is not None)
        upstream.expire_status = 403
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        cmd = ext.receive(timeout=5.0)
        assert cmd["type"] == "load_episode"
        rig.service.dispatch(CancelWebStreamWait())
        rig.service.flush()
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY
        assert not any(
            isinstance(ev, ErrorOccurred) and ev.code == WebStreamExpiredError.code
            for ev in rig.events
        )

        # 3) Double-403: refreshed stream ALSO 403s -> fails once with webstream_expired, no loop
        rig.events.clear()
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        cmd2 = ext.receive(timeout=5.0)
        assert cmd2["type"] == "load_episode"
        # Send another stream while upstream STILL returns 403
        ext.send_stream(_stream_payload(upstream))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamExpiredError.code
                for ev in rig.events
            )
        )
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY

        # 4) Extension disconnects mid-refresh -> exits REFRESHING with webstream_expired
        rig.events.clear()
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext.receive(timeout=5.0)
        ext.close()
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamExpiredError.code
                for ev in rig.events
            )
        )
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY

        # 5) Expiry while extension is already offline -> immediate webstream_expired, no REFRESHING
        rig.events.clear()
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamExpiredError.code
                for ev in rig.events
            )
        )
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY
    finally:
        upstream.expire_status = None
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_takeover_local_switch_remove_watched_and_diagnostics_privacy(
    tmp_path: Path, upstream: FakeUpstream, media_assets: dict[str, Path]
) -> None:
    """Takeover releases relay & allows Play back; switching local->web->local preserves both
    positions; RemoveWatched ignores web rows; diagnostics bundle leaks no secrets."""
    rig = Rig(tmp_path, autostart=False)
    ext = rig.connect_extension()
    try:
        # Start local file, advance to 2.5 s
        rig.service.dispatch(LoadFiles((media_assets["mp4"],), 0))
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        local_id = rig.service.snapshot().queue.current_item_id
        assert local_id is not None
        rig.adapter.position = 2.5
        rig.adapter.emit_threadsafe(rig.adapter._media())
        time.sleep(0.05)

        # Send web stream and play it
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig.service.snapshot().web_stream.stream is not None)
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        assert rig.service._relay_session is not None
        relay_token = rig.service._relay_session.token

        # Fetch a subtitle so a temp file exists, then verify diagnostics_bundle & ffmpeg_command
        urllib.request.urlopen(rig.adapter.loads[-1].tracks[0].url, timeout=5).read()  # noqa: S310
        sub_paths = list(rig.service._web_sub_paths.values())
        assert sub_paths and all(p.is_file() for p in sub_paths)

        cmd_str = rig.service.ffmpeg_command() or ""
        assert relay_token not in cmd_str
        assert "token=***" in cmd_str

        bundle = rig.service.diagnostics_bundle()
        with zipfile.ZipFile(io.BytesIO(bundle)) as zf:
            blob = "\n".join(zf.read(name).decode("utf-8", "replace") for name in zf.namelist())
        for secret in (SECRET_TOKEN, SECRET_COOKIE, SECRET_PAGE_PATH, relay_token):
            assert secret not in blob, f"diagnostics leaked {secret!r}"

        # Pause + resume on web stream works
        rig.service.dispatch(Pause())
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PAUSED)
        rig.service.dispatch(Play())
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)

        # Takeover releases relay, unlinks web subtitles, and Play() resumes web stream
        rig.adapter.position = 3.2
        rig.adapter.emit_threadsafe(rig.adapter._media())
        time.sleep(0.05)
        assert rig.adapter._loop is not None
        rig.adapter._loop.call_soon_threadsafe(rig.adapter.simulate_takeover)
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.READY)
        assert rig.service._relay_session is None
        assert all(not p.exists() for p in sub_paths)

        rig.service.dispatch(Play())
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)

        # Switch back to local playlist item -> revokes relay, saves web resume, plays local
        # (adapter.position is receiver time after the 3.2 s takeover restart: 3.2 + 1.5 = 4.7 s)
        rig.adapter.position = 1.5
        rig.adapter.emit_threadsafe(rig.adapter._media())
        time.sleep(0.05)
        rig.service.dispatch(PlayItem(local_id, resume=True))
        _wait_until(
            lambda: (
                rig.service.snapshot().web_stream.current_source is PlaybackSource.QUEUE
                and rig.service.snapshot().state is PlayerState.PLAYING
            )
        )
        assert rig.service._relay_session is None
        assert rig.service.snapshot().web_stream.stream is not None
        assert rig.service.snapshot().web_stream.stream.resume_position is not None
        # Local playlist's remembered position (2.5 s) was also preserved across the web play
        active_pl = rig.service.snapshot().playlists.playlists[0]
        assert active_pl.remembered_item_id == local_id
        assert active_pl.stopped_at >= 2.0

        # Mark web episode watched in DB, run RemoveWatched on local playlist -> local untouched
        key = rig.service.snapshot().web_stream.stream.page_key
        conn = sqlite3.connect(rig.db_path)
        try:
            resume.save_web_resume(conn, key, 0.0, 8.0, watched=True)
            conn.commit()
        finally:
            conn.close()
        rig.service.dispatch(RemoveWatched())
        rig.service.flush()
        assert [e.item_id for e in rig.service.snapshot().queue.entries] == [local_id]
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_initial_probe_expiry_preserves_stored_resume_and_never_leaks_local_position(
    tmp_path: Path, upstream: FakeUpstream, media_assets: dict[str, Path]
) -> None:
    """D1 regression: initial-probe 403 must keep stored SQLite resume on resume=True and must
    never leak a prior local file's position on resume=False."""
    db = tmp_path / "d1.db"
    # Case A: save a 4.5 s web resume, restart CoreService, hit 403 on initial probe with
    # PlayWebStream(resume=True) -> stored resume stays intact and refresh resumes at ~4.5 s.
    rig1 = Rig(tmp_path / "r1", db_path=db, autostart=False)
    ext1 = rig1.connect_extension()
    try:
        ext1.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig1.service.snapshot().web_stream.stream is not None)
        rig1.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig1.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        rig1.adapter.position = 4.5
        rig1.adapter.emit_threadsafe(rig1.adapter._media())
        time.sleep(0.05)
        rig1.service.dispatch(Stop())
        rig1.service.flush()
        saved = rig1.service.snapshot().web_stream.stream
        assert saved is not None and saved.resume_position is not None
        assert saved.resume_position >= 4.0
    finally:
        ext1.stop()
        rig1.close()

    rig2 = Rig(tmp_path / "r2", db_path=db, autostart=False, refresh_timeout_s=10.0)
    ext2 = rig2.connect_extension()
    try:
        ext2.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig2.service.snapshot().web_stream.stream is not None)
        before_summary = rig2.service.snapshot().web_stream.stream
        assert before_summary is not None and before_summary.resume_position is not None
        before_resume = before_summary.resume_position
        assert before_resume >= 4.0

        upstream.expire_status = 403
        rig2.service.dispatch(PlayWebStream(resume=True))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        cmd = ext2.receive(timeout=5.0)
        assert cmd["type"] == "load_episode"
        assert cmd["refresh"] is True

        # Stored resume in snapshot & SQLite must still be untouched (not overwritten with 0.0).
        during_summary = rig2.service.snapshot().web_stream.stream
        assert during_summary is not None
        assert during_summary.resume_position == pytest.approx(before_resume, abs=0.2)
        conn = sqlite3.connect(db)
        try:
            loaded = resume.load_web_resume(conn, [before_summary.page_key])
            assert loaded[before_summary.page_key].position == pytest.approx(before_resume, abs=0.2)
        finally:
            conn.close()

        # Refreshed stream arrives -> starts near the stored resume position (not 0.0).
        upstream.expire_status = None
        ext2.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        assert rig2.service._output is not None and rig2.service._output.stream is not None
        assert rig2.service._output.stream.mapper.offset >= 2.0
    finally:
        upstream.expire_status = None
        ext2.stop()
        rig2.close()

    # Case B: play a local file to 3.2 s, send an expired web stream on a new URL, dispatch
    # PlayWebStream(resume=False) -> never write 3.2 s to web resume, refresh starts at 0.0 s.
    rig3 = Rig(tmp_path / "r3", autostart=False, refresh_timeout_s=10.0)
    ext3 = rig3.connect_extension()
    try:
        rig3.service.dispatch(LoadFiles((media_assets["mp4"],), 0))
        _wait_until(lambda: rig3.service.snapshot().state is PlayerState.PLAYING)
        rig3.adapter.position = 3.2
        rig3.adapter.emit_threadsafe(rig3.adapter._media())
        time.sleep(0.05)

        fresh_url = f"https://streamsite.example{SECRET_PAGE_PATH}?ep=99"
        ext3.send_stream(_stream_payload(upstream, page_url=fresh_url, episode=99))
        _wait_until(lambda: rig3.service.snapshot().web_stream.stream is not None)
        fresh_summary = rig3.service.snapshot().web_stream.stream
        assert fresh_summary is not None

        upstream.expire_status = 403
        rig3.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig3.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        cmd_b = ext3.receive(timeout=5.0)
        assert cmd_b["type"] == "load_episode"
        assert cmd_b["refresh"] is True

        # Must not have written the local file's 3.2 s into SQLite or snapshot.
        during_b = rig3.service.snapshot().web_stream.stream
        assert during_b is not None
        assert during_b.resume_position is None
        conn = sqlite3.connect(rig3.db_path)
        try:
            assert resume.load_web_resume(conn, [fresh_summary.page_key]) == {}
        finally:
            conn.close()

        upstream.expire_status = None
        ext3.send_stream(_stream_payload(upstream, page_url=fresh_url, episode=99))
        _wait_until(lambda: rig3.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        assert rig3.service._output is not None and rig3.service._output.stream is not None
        assert rig3.service._output.stream.mapper.offset == pytest.approx(0.0, abs=0.5)
    finally:
        upstream.expire_status = None
        ext3.stop()
        rig3.close()


@requires_ffmpeg
def test_same_page_resend_keeps_playing_phase_and_probed_metadata(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    """D2 regression: re-sending the same page while playing keeps phase=PLAYING across Pause/Play
    and preserves probed height/duration."""
    rig = Rig(tmp_path, autostart=True)
    ext = rig.connect_extension()
    try:
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        snap_before = rig.service.snapshot()
        assert snap_before.web_stream.stream is not None
        probed_height = snap_before.web_stream.stream.height
        probed_duration = snap_before.web_stream.stream.duration
        assert probed_height == 180
        assert probed_duration is not None and probed_duration > 0

        # Re-send same page without variant height so probed height proves alignment.
        ext.send_stream(
            _stream_payload(
                upstream,
                variants=[
                    {
                        "url": f"{upstream.base}/hls/index.m3u8?sig={SECRET_TOKEN}",
                        "bandwidth": 800_000,
                        "codecs": "avc1.64001e,mp4a.40.2",
                    }
                ],
            )
        )
        time.sleep(0.05)
        rig.service.flush()
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING

        rig.service.dispatch(Pause())
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PAUSED)
        snap_paused = rig.service.snapshot()
        assert snap_paused.web_stream.phase is WebStreamPhase.PLAYING
        assert snap_paused.web_stream.stream is not None
        assert snap_paused.web_stream.stream.height == probed_height
        assert snap_paused.web_stream.stream.duration == pytest.approx(probed_duration, abs=0.1)

        rig.service.dispatch(Play())
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_select_device_none_during_refreshing_exits_refreshing(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    """D3 regression: SelectDevice(None) while REFRESHING resets phase to READY."""
    rig = Rig(tmp_path, autostart=False, refresh_timeout_s=60.0)
    ext = rig.connect_extension()
    try:
        ext.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig.service.snapshot().web_stream.stream is not None)
        upstream.expire_status = 403
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext.receive(timeout=5.0)

        rig.service.dispatch(SelectDevice(None))
        _wait_until(lambda: rig.service.snapshot().devices.selected is None)
        rig.service.flush()
        assert rig.service.snapshot().web_stream.phase is WebStreamPhase.READY
        assert rig.service._web_refresh_timer is None
    finally:
        upstream.expire_status = None
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_web_stream_error_never_attaches_local_queue_item_id(
    tmp_path: Path, upstream: FakeUpstream, media_assets: dict[str, Path]
) -> None:
    """D4 regression: web stream errors after local playback must emit item_id=None."""
    rig = Rig(tmp_path, autostart=False)
    ext = rig.connect_extension()
    try:
        rig.service.dispatch(LoadFiles((media_assets["mp4"],), 0))
        _wait_until(lambda: rig.service.snapshot().state is PlayerState.PLAYING)
        local_id = rig.service.snapshot().queue.current_item_id
        assert local_id is not None

        # PlayWebStream with no stream yet -> webstream_not_ready with item_id=None.
        rig.events.clear()
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamNotReadyError.code
                for ev in rig.events
            )
        )
        not_ready_ev = next(
            ev
            for ev in rig.events
            if isinstance(ev, ErrorOccurred) and ev.code == WebStreamNotReadyError.code
        )
        assert not_ready_ev.item_id is None

        # Broken web stream (audio-only when variants advertise video) -> item_id=None.
        rig.events.clear()
        ext.send_stream(
            _stream_payload(
                upstream,
                kind="hls",
                master_path="/hls/audio_master.m3u8",
                variants=[
                    {
                        "url": f"{upstream.base}/audio_hls/index.m3u8?sig={SECRET_TOKEN}",
                        "bandwidth": 800_000,
                        "width": 1920,
                        "height": 1080,
                        "codecs": "avc1.640028,mp4a.40.2",
                    }
                ],
                subtitles=[],
            )
        )
        _wait_until(lambda: rig.service.snapshot().web_stream.stream is not None)
        rig.service.dispatch(PlayWebStream(resume=False))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamNoVideoError.code
                for ev in rig.events
            )
        )
        err_ev = next(
            ev
            for ev in rig.events
            if isinstance(ev, ErrorOccurred) and ev.code == WebStreamNoVideoError.code
        )
        assert err_ev.item_id is None
    finally:
        ext.stop()
        rig.close()


@requires_ffmpeg
def test_expiry_cancel_timeout_w11_return_device_switch_and_probe_error_isolation(
    tmp_path: Path, upstream: FakeUpstream, media_assets: dict[str, Path]
) -> None:
    """Edge cases around D1-D4:
    - D1: cancel & timeout during initial-probe expiry keep stored resume; mid-play seek expiry
      resumes at the target position.
    - D2: W11 (different page -> READY) then re-sending the playing page restores PLAYING.
    - D3: switching to a second device or takeover during REFRESHING exits REFRESHING cleanly.
    - D4: non-webstream_* error (probe_failed) on web stream has item_id=None while local
      media_not_found keeps its local item_id.
    """
    db = tmp_path / "edge.db"
    # Seed a 4.5 s resume in SQLite via a first session.
    rig1 = Rig(tmp_path / "e1", db_path=db, autostart=False)
    ext1 = rig1.connect_extension()
    try:
        ext1.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig1.service.snapshot().web_stream.stream is not None)
        rig1.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig1.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        rig1.adapter.position = 4.5
        rig1.adapter.emit_threadsafe(rig1.adapter._media())
        time.sleep(0.05)
        rig1.service.dispatch(Stop())
        rig1.service.flush()
    finally:
        ext1.stop()
        rig1.close()

    # D1 cancel/timeout/stream-start 403/mid-playback resume + D2 W11 return + D3 switch
    rig2 = Rig(tmp_path / "e2", db_path=db, autostart=False, refresh_timeout_s=0.4)
    ext2 = rig2.connect_extension()
    try:
        ep7_url = f"https://streamsite.example{SECRET_PAGE_PATH}?ep=7"
        ep8_url = f"https://streamsite.example{SECRET_PAGE_PATH}?ep=8"
        ext2.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(lambda: rig2.service.snapshot().web_stream.stream is not None)
        s0 = rig2.service.snapshot().web_stream.stream
        assert s0 is not None and s0.resume_position is not None and s0.resume_position >= 4.0
        saved_key = s0.page_key
        saved_pos = s0.resume_position

        # D1a: initial-probe 403 + CancelWebStreamWait -> SQLite & snapshot resume intact.
        upstream.expire_status = 403
        rig2.service.dispatch(PlayWebStream(resume=True))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext2.receive(timeout=5.0)
        rig2.service.dispatch(CancelWebStreamWait())
        rig2.service.flush()
        assert rig2.service.snapshot().web_stream.phase is WebStreamPhase.READY
        conn = sqlite3.connect(db)
        try:
            assert resume.load_web_resume(conn, [saved_key])[saved_key].position == pytest.approx(
                saved_pos, abs=0.2
            )
        finally:
            conn.close()

        # D1b: initial-probe 403 + refresh timeout -> SQLite & snapshot resume still intact.
        rig2.events.clear()
        rig2.service.dispatch(PlayWebStream(resume=True))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext2.receive(timeout=5.0)
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == WebStreamExpiredError.code
                for ev in rig2.events
            )
        )
        assert rig2.service.snapshot().web_stream.phase is WebStreamPhase.READY
        s_after_timeout = rig2.service.snapshot().web_stream.stream
        assert s_after_timeout is not None
        assert s_after_timeout.resume_position == pytest.approx(saved_pos, abs=0.2)

        # D1c: probe succeeds (reads 1st segment), then initial stream.start() hits 403 ->
        # stored resume untouched, refreshed stream starts at stored resume (~4.5 s).
        upstream.expire_status = None
        upstream.segment_requests = 0
        upstream.expire_segments_after = 1
        rig2.service.dispatch(PlayWebStream(resume=True))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext2.receive(timeout=5.0)
        conn = sqlite3.connect(db)
        try:
            assert resume.load_web_resume(conn, [saved_key])[saved_key].position == pytest.approx(
                saved_pos, abs=0.2
            )
        finally:
            conn.close()
        upstream.expire_segments_after = None
        ext2.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        assert rig2.service._output is not None and rig2.service._output.stream is not None
        assert rig2.service._output.stream.mapper.offset >= 2.0

        # D1d: mid-playback seek hits 403 -> saves and resumes near seek target (5.0 s).
        upstream.expire_status = 403
        rig2.service.dispatch(Seek(5.0))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext2.receive(timeout=5.0)
        upstream.expire_status = None
        ext2.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        assert rig2.service._output is not None and rig2.service._output.stream is not None
        assert rig2.service._output.stream.mapper.offset >= 3.0

        # D2: W11 (different page arrives -> READY while Ep 7 keeps playing), then re-sending Ep 7
        # returns phase to PLAYING and keeps it PLAYING across Pause().
        ext2.send_stream(_stream_payload(upstream, page_url=ep8_url, episode=8))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.READY)
        assert rig2.service.snapshot().web_stream.playing_title == "Starfall Academy · S1 E7"
        ext2.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(lambda: rig2.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        rig2.service.dispatch(Pause())
        _wait_until(lambda: rig2.service.snapshot().state is PlayerState.PAUSED)
        assert rig2.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING
    finally:
        upstream.expire_status = None
        upstream.expire_segments_after = None
        ext2.stop()
        rig2.close()

    # D3: switching to a second device and takeover during REFRESHING; D4: probe_failed vs local
    rig3 = Rig(tmp_path / "e3", autostart=False, refresh_timeout_s=60.0)
    ext3 = rig3.connect_extension()
    try:
        dev2 = DeviceInfo("dev-2", "Bedroom", "127.0.0.1", 8010, "Chromecast", "cast")
        rig3.discovery.announce(DiscoveryKind.ADDED, dev2)
        _wait_until(lambda: len(rig3.service.snapshot().devices.available) == 2)

        ext3.send_stream(_stream_payload(upstream))
        _wait_until(lambda: rig3.service.snapshot().web_stream.stream is not None)
        upstream.expire_status = 403
        rig3.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig3.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext3.receive(timeout=5.0)

        # D3a: SelectDevice(dev-2) exits REFRESHING cleanly and connects to dev-2.
        rig3.service.dispatch(SelectDevice(dev2.uuid))
        _wait_until(lambda: rig3.service.snapshot().devices.selected == dev2.uuid)
        rig3.service.flush()
        assert rig3.service.snapshot().web_stream.phase is WebStreamPhase.READY
        assert rig3.service._web_refresh_timer is None

        # D4: local file loaded -> corrupt web stream emits probe_failed with item_id=None,
        # while a missing local file still emits media_not_found with its local item_id.
        upstream.expire_status = None
        missing_file = tmp_path / "does-not-exist.mp4"
        rig3.service.dispatch(LoadFiles((media_assets["mp4"], missing_file), 0))
        _wait_until(lambda: rig3.service.snapshot().state is PlayerState.PLAYING)
        entries = rig3.service.snapshot().queue.entries
        assert len(entries) == 2
        missing_id = entries[1].item_id

        rig3.events.clear()
        ext3.send_stream(
            _stream_payload(
                upstream,
                kind="file",
                master_path="/file/corrupt.mp4",
                variants=[],
                subtitles=[],
            )
        )
        _wait_until(
            lambda: (
                rig3.service.snapshot().web_stream.stream is not None
                and rig3.service.snapshot().web_stream.stream.subtitle_count == 0
            )
        )
        rig3.service.dispatch(PlayWebStream(resume=False))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == ProbeError.code for ev in rig3.events
            )
        )
        probe_ev = next(
            ev for ev in rig3.events if isinstance(ev, ErrorOccurred) and ev.code == ProbeError.code
        )
        assert probe_ev.item_id is None

        rig3.events.clear()
        rig3.service.dispatch(PlayItem(missing_id, resume=False))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == MediaNotFoundError.code
                for ev in rig3.events
            )
        )
        local_ev = next(
            ev
            for ev in rig3.events
            if isinstance(ev, ErrorOccurred) and ev.code == MediaNotFoundError.code
        )
        assert local_ev.item_id == missing_id
    finally:
        upstream.expire_status = None
        upstream.expire_segments_after = None
        ext3.stop()
        rig3.close()


@requires_ffmpeg
def test_received_stream_play_failure_and_cross_page_during_refresh(
    tmp_path: Path, upstream: FakeUpstream
) -> None:
    """D7 regression + cross-page refresh guard:
    - Case A: socket loss mid-refresh -> refreshed stream arrives -> phase exits REFRESHING to
      READY (timer None), stays READY after reconnect, and plays on PlayWebStream.
    - Case B: autostart connect failure -> snapshot exposes the received stream with phase=READY.
    - Cross-page during REFRESHING: sending a different page cancels the old refresh and never
      bleeds the old page's resume_at onto the new page (tested for autostart=True and False).
    """
    ep7_url = f"https://streamsite.example{SECRET_PAGE_PATH}?ep=7"
    ep8_url = f"https://streamsite.example{SECRET_PAGE_PATH}?ep=8"

    # Case A: socket loss mid-refresh -> READY (never stuck in REFRESHING).
    rig_a = Rig(tmp_path / "d7a", autostart=False, refresh_timeout_s=60.0)
    ext_a = rig_a.connect_extension()
    try:
        ext_a.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(lambda: rig_a.service.snapshot().web_stream.stream is not None)
        upstream.expire_status = 403
        rig_a.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig_a.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext_a.receive(timeout=5.0)

        rig_a.adapter.emit_threadsafe(ConnectionEvent(ConnectionState.LOST))
        _wait_until(lambda: not rig_a.service._connected)

        rig_a.events.clear()
        upstream.expire_status = None
        ext_a.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == NotConnectedError.code
                for ev in rig_a.events
            )
        )
        rig_a.service.flush()
        snap_offline = rig_a.service.snapshot().web_stream
        assert snap_offline.stream is not None
        assert snap_offline.phase is WebStreamPhase.READY
        assert rig_a.service._web_refresh_timer is None

        rig_a.adapter.emit_threadsafe(ConnectionEvent(ConnectionState.CONNECTED))
        _wait_until(lambda: rig_a.service._connected)
        rig_a.service.flush()
        assert rig_a.service.snapshot().web_stream.phase is WebStreamPhase.READY
        assert rig_a.service._web_refresh_timer is None

        rig_a.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig_a.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
    finally:
        upstream.expire_status = None
        ext_a.stop()
        rig_a.close()

    # Case B: autostart connect failure -> stream is visible in snapshot with phase=READY.
    rig_b = Rig(tmp_path / "d7b", autostart=True)
    ext_b = rig_b.connect_extension()
    try:
        rig_b.service.dispatch(SelectDevice(None))
        _wait_until(lambda: rig_b.service.snapshot().devices.selected is None)
        assert rig_b.service.snapshot().web_stream.stream is None
        assert rig_b.service.snapshot().web_stream.phase is WebStreamPhase.IDLE

        rig_b.events.clear()
        rig_b.adapter.connect = AsyncMock(side_effect=CastConnectError("unreachable"))  # type: ignore[method-assign]
        ext_b.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == CastConnectError.code
                for ev in rig_b.events
            )
        )
        rig_b.service.flush()
        snap_b = rig_b.service.snapshot().web_stream
        assert snap_b.stream is not None
        assert snap_b.stream.episode == 7
        assert snap_b.phase is WebStreamPhase.READY

        # Non-connect autostart failure (NoFreePortError) also exposes stream in READY.
        rig_b.service.dispatch(ClearWebStream())
        rig_b.service.flush()
        orig_server = rig_b.service._deps.server

        def _failing_server(dev: Any) -> Any:
            srv = orig_server(dev)
            srv.start = AsyncMock(side_effect=NoFreePortError("port busy"))
            return srv

        rig_b.service._deps = dataclasses.replace(rig_b.service._deps, server=_failing_server)
        rig_b.events.clear()
        ext_b.send_stream(_stream_payload(upstream, page_url=ep8_url, episode=8))
        _wait_until(
            lambda: any(
                isinstance(ev, ErrorOccurred) and ev.code == NoFreePortError.code
                for ev in rig_b.events
            )
        )
        rig_b.service.flush()
        snap_b2 = rig_b.service.snapshot().web_stream
        assert snap_b2.stream is not None
        assert snap_b2.stream.episode == 8
        assert snap_b2.phase is WebStreamPhase.READY
    finally:
        ext_b.stop()
        rig_b.close()

    # Cross-page during REFRESHING (autostart=True): Ep 8 starts at 0.0 s, not Ep 7's 5.0 s.
    rig_c = Rig(tmp_path / "d7c", autostart=True, refresh_timeout_s=60.0)
    ext_c = rig_c.connect_extension()
    try:
        ext_c.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(lambda: rig_c.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)

        upstream.expire_status = 403
        rig_c.service.dispatch(Seek(5.0))
        _wait_until(lambda: rig_c.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext_c.receive(timeout=5.0)

        # Cross-page arriving while upstream STILL returns 403 resets _web_refresh_used so
        # Ep 8 gets its own refresh request instead of failing immediately with webstream_expired.
        rig_c.events.clear()
        ext_c.send_stream(_stream_payload(upstream, page_url=ep8_url, episode=8))
        cmd_ep8 = ext_c.receive(timeout=5.0)
        assert cmd_ep8["type"] == "load_episode"
        assert cmd_ep8["url"] == ep8_url
        assert cmd_ep8["refresh"] is True
        assert rig_c.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING
        assert not any(
            isinstance(ev, ErrorOccurred) and ev.code == WebStreamExpiredError.code
            for ev in rig_c.events
        )

        upstream.expire_status = None
        ext_c.send_stream(_stream_payload(upstream, page_url=ep8_url, episode=8))
        _wait_until(
            lambda: (
                rig_c.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING
                and rig_c.service.snapshot().web_stream.stream is not None
                and rig_c.service.snapshot().web_stream.stream.episode == 8
            )
        )
        assert rig_c.service._web_refresh_timer is None
        assert rig_c.service._output is not None and rig_c.service._output.stream is not None
        assert rig_c.service._output.stream.mapper.offset == pytest.approx(0.0, abs=0.5)

        # Cross-page during REFRESHING while offline (ConnectionState.LOST): cancels timer and
        # stays READY across reconnect without getting stuck in REFRESHING.
        upstream.expire_status = 403
        rig_c.service.dispatch(Seek(5.0))
        _wait_until(lambda: rig_c.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext_c.receive(timeout=5.0)
        rig_c.adapter.emit_threadsafe(ConnectionEvent(ConnectionState.LOST))
        _wait_until(lambda: not rig_c.service._connected)
        upstream.expire_status = None
        ext_c.send_stream(_stream_payload(upstream, page_url=ep7_url, episode=7))
        _wait_until(
            lambda: (
                rig_c.service.snapshot().web_stream.phase is WebStreamPhase.READY
                and rig_c.service.snapshot().web_stream.stream is not None
                and rig_c.service.snapshot().web_stream.stream.episode == 7
            )
        )
        assert rig_c.service._web_refresh_timer is None
        rig_c.adapter.emit_threadsafe(ConnectionEvent(ConnectionState.CONNECTED))
        _wait_until(lambda: rig_c.service._connected)
        rig_c.service.flush()
        assert rig_c.service.snapshot().web_stream.phase is WebStreamPhase.READY

        # Cross-page during REFRESHING (autostart=False): exits REFRESHING to READY with Ep 8.
        rig_c.service.dispatch(UpdateSettings(web_stream_autostart=False))
        rig_c.service.flush()
        rig_c.service.dispatch(PlayWebStream(resume=False))
        _wait_until(lambda: rig_c.service.snapshot().web_stream.phase is WebStreamPhase.PLAYING)
        upstream.expire_status = 403
        rig_c.service.dispatch(Seek(5.0))
        _wait_until(lambda: rig_c.service.snapshot().web_stream.phase is WebStreamPhase.REFRESHING)
        _ = ext_c.receive(timeout=5.0)

        upstream.expire_status = None
        ext_c.send_stream(_stream_payload(upstream, page_url=ep8_url, episode=8))
        _wait_until(
            lambda: (
                rig_c.service.snapshot().web_stream.phase is WebStreamPhase.READY
                and rig_c.service.snapshot().web_stream.stream is not None
                and rig_c.service.snapshot().web_stream.stream.episode == 8
            )
        )
        assert rig_c.service._web_refresh_timer is None
    finally:
        upstream.expire_status = None
        ext_c.stop()
        rig_c.close()
