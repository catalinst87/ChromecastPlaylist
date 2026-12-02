"""M9.6.1: the device profile probe with ``FakeCastAdapter`` (no real device), the clip
commands, clip generation and the firmware reader."""

import asyncio
import datetime
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from chromecastplaylist import __version__
from chromecastplaylist.core import profile_probe
from chromecastplaylist.core.cast_adapter import (
    ConnectionEvent,
    ConnectionState,
    DeviceInfo,
    LoadRequest,
)
from chromecastplaylist.core.device_manager import Device
from chromecastplaylist.core.device_profile import (
    CLIPS,
    REFERENCE_CLIP,
    ClipKind,
    Outcome,
    ProbeClip,
    clip_by_id,
    to_json,
)
from chromecastplaylist.core.devices import GEN1_2, SelectionSource
from chromecastplaylist.core.errors import DeviceLostError, ProfileProbeError
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from fake_cast import FakeCastAdapter

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
PRIVATE_NAME = "Alice's Living Room TV"
PRIVATE_HOST = "192.0.2.77"
PRIVATE_UUID = str(uuid.uuid4())


def device(model: str | None = "Chromecast", cast_type: str | None = "cast") -> Device:
    info = DeviceInfo(
        PRIVATE_UUID, PRIVATE_NAME, PRIVATE_HOST, 8009, model, cast_type, "Google Inc."
    )
    return Device(info, GEN1_2, SelectionSource.MODEL)


def server() -> MediaServer:
    return MediaServer("127.0.0.1", PortRange(38300, 38399), allow_loopback=True)


class Scripted(FakeCastAdapter):
    """Plays every clip, except: ``reject`` (brief PLAYING, error 104, IDLE/ERROR, like HEVC on
    Gen1), ``nostart`` (no status at all), ``lost`` (the connection fails)."""

    def __init__(self, modes: dict[str, str] | None = None, *, fetch: bool = False) -> None:
        super().__init__()
        self.modes = modes or {}
        self.fetch = fetch
        self.fetched: dict[str, tuple[int, str, bytes]] = {}

    async def load(self, request: LoadRequest) -> None:
        clip = (request.title or "").removeprefix("Profile test: ")
        mode = self.modes.get(clip)
        if self.fetch:
            async with aiohttp.ClientSession() as session:
                for url in (request.url, *(t.url for t in request.tracks)):
                    async with session.get(url) as response:
                        self.fetched[url] = (
                            response.status,
                            response.headers.get("Content-Type", ""),
                            await response.read(),
                        )
        if mode == "nostart":
            self.calls.append(("load", request.url))
            self.loads.append(request)
            return
        await super().load(request)
        if mode == "reject":
            self.simulate_playback_error(104)
        elif mode == "lost":
            self.emit(ConnectionEvent(ConnectionState.FAILED))


def dummy_files(directory: Path, clips: tuple[ProbeClip, ...] = CLIPS) -> dict[str, Path | None]:
    files: dict[str, Path | None] = {}
    for clip in clips:
        path = directory / f"{clip.id}{clip.extension}"
        path.write_bytes(b"\0" * 64)
        files[clip.id] = path
    (directory / "vtt_subtitle.vtt").write_text(profile_probe.subtitle_vtt(), encoding="utf-8")
    return files


async def probe(adapter: FakeCastAdapter, files: dict[str, Path | None], **kw: Any) -> Any:
    return await profile_probe.run_probe(
        device(), adapter, server(), files, load_wait_s=0.3, play_s=0.05, **kw
    )


# --------------------------------------------------------------------------------------------
# run_probe
# --------------------------------------------------------------------------------------------


async def test_every_clip_is_cast_once_and_recorded_in_order(tmp_path: Path) -> None:
    adapter = Scripted()
    results = await probe(adapter, dummy_files(tmp_path))
    assert [r.clip for r in results] == [c.id for c in CLIPS]
    assert {r.outcome for r in results} == {Outcome.PLAYED}
    assert all(r.confirmed is None for r in results)  # nobody was asked
    assert len(adapter.loads) == len(CLIPS)
    assert adapter.calls[0] == ("connect", PRIVATE_UUID)
    assert adapter.calls[-1] == ("disconnect",)
    assert adapter.calls.count(("stop",)) == len(CLIPS)  # every clip is stopped after its turn
    assert adapter._listener is None  # the listener is detached at the end


async def test_rejected_nostart_and_skipped_clips(tmp_path: Path) -> None:
    files = dummy_files(tmp_path)
    files["vp9_p2_1080p30"] = None  # this ffmpeg could not make it
    adapter = Scripted({"hevc_main_1080p30": "reject", "ac3_51": "nostart"})
    results = {r.clip: r for r in await probe(adapter, files)}
    assert results["hevc_main_1080p30"].outcome is Outcome.REJECTED
    assert results["hevc_main_1080p30"].error_code == 104
    assert results["ac3_51"].outcome is Outcome.NO_START
    assert results["vp9_p2_1080p30"].outcome is Outcome.SKIPPED
    assert results["h264_main_720p30"].outcome is Outcome.PLAYED
    assert len(adapter.loads) == len(CLIPS) - 1  # the skipped clip is never loaded


async def test_ask_is_called_only_for_played_clips_and_recorded(tmp_path: Path) -> None:
    asked: list[str] = []
    answers = {"h264_high_1080p60": False, "eac3_51": None}

    async def ask(clip: ProbeClip) -> bool | None:
        asked.append(clip.id)
        return answers.get(clip.id, True)

    adapter = Scripted({"hevc_main_1080p30": "reject"})
    results = {r.clip: r for r in await probe(adapter, dummy_files(tmp_path), ask=ask)}
    assert "hevc_main_1080p30" not in asked
    assert len(asked) == len(CLIPS) - 1
    assert results["h264_high_1080p60"].confirmed is False
    assert results["h264_high_1080p60"].verdict is False
    assert results["eac3_51"].confirmed is None
    assert results["h264_high_1080p30"].verdict is True
    assert results["hevc_main_1080p30"].confirmed is None


@pytest.mark.parametrize("mode", ["reject", "nostart"])
async def test_reference_clip_failure_stops_the_probe(tmp_path: Path, mode: str) -> None:
    adapter = Scripted({REFERENCE_CLIP.id: mode})
    srv = server()
    with pytest.raises(ProfileProbeError) as exc:
        await profile_probe.run_probe(
            device(), adapter, srv, dummy_files(tmp_path), load_wait_s=0.2, play_s=0.05
        )
    assert exc.value.code == "profile_probe_failed"
    assert len(adapter.loads) == 1  # nothing after the reference clip
    assert adapter.calls[-1] == ("disconnect",)
    assert srv.port is None or srv._runner is None  # the server was stopped


async def test_missing_reference_clip_stops_the_probe(tmp_path: Path) -> None:
    files = dummy_files(tmp_path)
    files[REFERENCE_CLIP.id] = None
    with pytest.raises(ProfileProbeError):
        await probe(Scripted(), files)


async def test_lost_connection_raises_and_cleans_up(tmp_path: Path) -> None:
    adapter = Scripted({"h264_main_720p30": "lost"})
    with pytest.raises(DeviceLostError):
        await probe(adapter, dummy_files(tmp_path))
    assert adapter.calls[-1] == ("disconnect",)


async def test_cancel_during_the_probe_stops_and_disconnects(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def ask(clip: ProbeClip) -> bool | None:
        started.set()
        await asyncio.Event().wait()  # never answered
        return None

    adapter = Scripted()
    task = asyncio.create_task(probe(adapter, dummy_files(tmp_path), ask=ask))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ("stop",) in adapter.calls
    assert adapter.calls[-1] == ("disconnect",)


async def test_clips_and_subtitle_are_served_to_the_device(tmp_path: Path) -> None:
    adapter = Scripted(fetch=True)
    await probe(adapter, dummy_files(tmp_path), clips=(REFERENCE_CLIP, clip_by_id("vtt_subtitle")))
    sub_load = adapter.loads[-1]
    assert sub_load.title == "Profile test: vtt_subtitle"
    assert len(sub_load.tracks) == 1 and sub_load.active_track_ids == (sub_load.tracks[0].track_id,)
    status, ctype, body = adapter.fetched[sub_load.tracks[0].url]
    assert status == 200 and ctype.startswith("text/vtt")
    assert profile_probe.SUBTITLE_TEXT in body.decode()
    status, ctype, _ = adapter.fetched[sub_load.url]
    assert status in (200, 206) and ctype == "video/mp4"
    assert PRIVATE_NAME not in repr(adapter.loads)  # titles carry the clip id only


async def test_progress_is_reported_for_every_clip(tmp_path: Path) -> None:
    seen: list[tuple[int, int, str]] = []
    await probe(
        Scripted(), dummy_files(tmp_path), progress=lambda i, n, c: seen.append((i, n, c.id))
    )
    assert seen == [(i, len(CLIPS), c.id) for i, c in enumerate(CLIPS, start=1)]


# --------------------------------------------------------------------------------------------
# profile_device: the whole run and the privacy of the export
# --------------------------------------------------------------------------------------------


async def test_profile_device_builds_a_private_export(tmp_path: Path) -> None:
    dummy_files(tmp_path)
    hosts: list[str] = []

    async def firmware(host: str) -> str | None:
        hosts.append(host)
        return "1.36.157768"

    export = await profile_probe.profile_device(
        device(),
        adapter=Scripted({"vp9_p0_1080p30": "reject"}),
        server=server(),
        ffmpeg="ffmpeg-not-used",  # every clip is already in the folder
        directory=tmp_path,
        firmware=firmware,
        load_wait_s=0.3,
        play_s=0.05,
        today=lambda: datetime.date(2026, 11, 24),
    )
    assert hosts == [PRIVATE_HOST]
    assert export.model == "Chromecast" and export.firmware == "1.36.157768"
    assert export.base_profile == "gen1_2" and export.app_version == __version__
    text = to_json(export)
    for secret in (PRIVATE_NAME, PRIVATE_HOST, PRIVATE_UUID, str(tmp_path), os.sep + "home"):
        assert secret not in text
    assert set(json.loads(text)) == {
        "format",
        "format_version",
        "app_version",
        "created",
        "device",
        "base_profile",
        "results",
    }


async def test_firmware_reader_failure_is_not_fatal(tmp_path: Path) -> None:
    dummy_files(tmp_path)

    async def firmware(host: str) -> str | None:
        return None

    export = await profile_probe.profile_device(
        device(),
        adapter=Scripted(),
        server=server(),
        ffmpeg="unused",
        directory=tmp_path,
        firmware=firmware,
        load_wait_s=0.3,
        play_s=0.05,
    )
    assert export.firmware is None


async def test_base_profile_ignores_overrides_and_exports() -> None:
    from chromecastplaylist.core.devices import ULTRA

    pinned = Device(device().info, ULTRA, SelectionSource.OVERRIDE)
    assert profile_probe.base_profile_id(pinned) == "gen1_2"
    ultra = Device(
        DeviceInfo("u", "n", "192.0.2.1", 8009, "Chromecast Ultra", "cast"),
        ULTRA,
        SelectionSource.MODEL,
    )
    assert profile_probe.base_profile_id(ultra) == "ultra"
    group = Device(
        DeviceInfo("g", "n", "192.0.2.1", 8009, None, "group"), GEN1_2, SelectionSource.CAST_TYPE
    )
    assert profile_probe.base_profile_id(group) == "group"


# --------------------------------------------------------------------------------------------
# Clip commands and generation
# --------------------------------------------------------------------------------------------


def test_clip_command_golden() -> None:
    clip = REFERENCE_CLIP
    out = Path("/cache/clips/h264_high_1080p30.part.mp4")
    assert profile_probe.clip_command("ffmpeg", clip, out) == [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=10",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=10",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "veryfast", "-g", "60",
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "4.1",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-t", "10",
        "-movflags", "+faststart", "-f", "mp4", str(out),
    ]  # fmt: skip


def test_audio_only_clip_command_has_one_input_and_no_video() -> None:
    clip = clip_by_id("opus_stereo")
    assert clip is not None and not clip.has_video
    argv = profile_probe.clip_command("ffmpeg", clip, Path("o.webm"))
    assert argv.count("-i") == 1 and "-c:v" not in argv
    assert argv[argv.index("-map") + 1] == "0:a:0"
    assert argv[-3:] == ["-f", "webm", "o.webm"]


def test_every_clip_command_is_an_argument_list_without_a_shell() -> None:
    ids = [c.id for c in CLIPS]
    assert len(ids) == len(set(ids))
    for clip in CLIPS:
        argv = profile_probe.clip_command("ffmpeg", clip, Path(f"x{clip.extension}"))
        assert all(isinstance(a, str) and a for a in argv)
        assert argv[argv.index("-ac") + 1] == str(clip.channels)
        assert clip.kind in ClipKind


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_generate_makes_reuses_and_skips(tmp_path: Path) -> None:
    small = ProbeClip(
        "tiny", ClipKind.VIDEO, "mp4", "?", ("-c:v", "libx264", "-preset", "veryfast"),
        ("-c:a", "aac"), 160, 90, 10, "h264", "high",
    )  # fmt: skip
    broken = ProbeClip(
        "broken", ClipKind.VIDEO, "mp4", "?", ("-c:v", "no_such_encoder"), ("-c:a", "aac"),
        160, 90, 10, "h264",
    )  # fmt: skip
    files = await profile_probe.generate_clips("ffmpeg", tmp_path, (small, broken))
    assert files["tiny"] == tmp_path / "tiny.mp4" and files["tiny"].stat().st_size > 0
    assert files["broken"] is None
    assert sorted(p.name for p in tmp_path.iterdir())  # noqa: ASYNC240 == ["tiny.mp4", "vtt_subtitle.vtt"]
    stamp = files["tiny"].stat().st_mtime_ns
    again = await profile_probe.generate_clips("ffmpeg", tmp_path, (small,))
    assert again["tiny"] == files["tiny"] and files["tiny"].stat().st_mtime_ns == stamp


def _processes_naming(text: str) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if text.encode() in (entry / "cmdline").read_bytes():
                    found.append(int(entry.name))
            except OSError:
                pass
    return found


@pytest.mark.skipif(
    not HAVE_FFMPEG or not Path("/proc/self/cmdline").exists(), reason="needs ffmpeg and /proc"
)
async def test_cancelled_generation_kills_ffmpeg_and_leaves_no_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(ffmpeg: str, clip: ProbeClip, output: Path) -> list[str]:  # real time: little CPU
        return [ffmpeg, "-nostdin", "-y", "-re", "-f", "lavfi", "-i",
                "testsrc2=size=160x90:rate=10:duration=60", "-f", "mp4", str(output)]  # fmt: skip

    monkeypatch.setattr(profile_probe, "clip_command", slow)
    task = asyncio.create_task(profile_probe.generate_clips("ffmpeg", tmp_path, (REFERENCE_CLIP,)))
    part = tmp_path / "h264_high_1080p30.part.mp4"
    for _ in range(250):
        await asyncio.sleep(0.02)
        if part.exists():
            break
    assert part.exists() and _processes_naming(str(part))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not part.exists() and not (tmp_path / "h264_high_1080p30.mp4").exists()
    assert _processes_naming(str(part)) == []


# --------------------------------------------------------------------------------------------
# Firmware
# --------------------------------------------------------------------------------------------


async def _eureka(handler: Any) -> TestServer:
    app = web.Application()
    app.router.add_get("/setup/eureka_info", handler)
    srv = TestServer(app, host="127.0.0.1")
    await srv.start_server()
    return srv


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"cast_build_revision": "1.36.157768", "name": PRIVATE_NAME, "ip": PRIVATE_HOST},
            "1.36.157768",
        ),
        ({"build_version": "157768"}, "157768"),
        ({"build_info": {"cast_build_revision": "3.72.4"}}, "3.72.4"),
        ({"cast_build_revision": "1.0 /home/x"}, None),
        ({"cast_build_revision": 12}, None),
        ([1, 2], None),
        ({}, None),
    ],
)  # fmt: skip
async def test_fetch_firmware_keeps_only_a_build_string(
    monkeypatch: pytest.MonkeyPatch, body: Any, expected: str | None
) -> None:
    async def handler(request: web.Request) -> web.Response:
        return web.json_response(body)

    srv = await _eureka(handler)
    try:
        monkeypatch.setattr(profile_probe, "EUREKA_PORT", srv.port)
        assert await profile_probe.fetch_firmware("127.0.0.1") == expected
    finally:
        await srv.close()


@pytest.mark.parametrize("kind", ["status", "garbage", "huge"])
async def test_fetch_firmware_bad_replies_give_none(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async def handler(request: web.Request) -> web.Response:
        if kind == "status":
            return web.Response(status=403)
        if kind == "garbage":
            return web.Response(text="not json{")
        return web.Response(text=" " * (profile_probe.FIRMWARE_MAX_BYTES + 10))

    srv = await _eureka(handler)
    try:
        monkeypatch.setattr(profile_probe, "EUREKA_PORT", srv.port)
        assert await profile_probe.fetch_firmware("127.0.0.1") is None
    finally:
        await srv.close()


async def test_fetch_firmware_unreachable_gives_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(profile_probe, "EUREKA_PORT", 9)  # discard port: nothing listens
    monkeypatch.setattr(profile_probe, "FIRMWARE_TIMEOUT_S", 1.0)
    assert await profile_probe.fetch_firmware("127.0.0.1") is None


# ----------------------------------------------------------------------
# M9.6 tester: probe flow with a raising ask callback and a mid-clip rejection, cleanup.


async def test_ask_raising_ends_the_probe_but_disconnects(tmp_path: Path) -> None:
    async def ask(clip: ProbeClip) -> bool | None:
        raise RuntimeError("boom")

    adapter = Scripted()
    with pytest.raises(RuntimeError):
        await probe(adapter, dummy_files(tmp_path), ask=ask)
    assert adapter.calls[-1] == ("disconnect",)
    assert adapter._listener is None


async def test_rejection_mid_run_does_not_poison_next_clips(tmp_path: Path) -> None:
    adapter = Scripted({"hevc_main_1080p30": "reject"})
    results = {r.clip: r for r in await probe(adapter, dummy_files(tmp_path))}
    assert results["hevc_main_1080p30"].outcome is Outcome.REJECTED
    assert results["hevc_main10_1080p30"].outcome is Outcome.PLAYED
    assert len(results) == len(CLIPS)


async def test_cancel_at_every_early_point_leaves_no_task(tmp_path: Path) -> None:
    for delay in (0, 0.01, 0.05, 0.2):
        adapter = Scripted()
        task = asyncio.create_task(probe(adapter, dummy_files(tmp_path)))
        await asyncio.sleep(delay)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if adapter.calls:  # delay 0: cancelled before the task started
            assert adapter.calls[-1] == ("disconnect",)
    others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    assert not others


@pytest.mark.parametrize("kind", ["redirect", "slow", "deep", "ipbuild"])
async def test_firmware_smuggling_and_slow_replies(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from chromecastplaylist.core import profile_probe

    async def handler(request: web.Request) -> web.Response:
        if kind == "redirect":
            raise web.HTTPFound("/elsewhere")
        if kind == "slow":
            await asyncio.sleep(5)
        if kind == "deep":
            return web.Response(text="[" * 20000 + "]" * 20000)
        return web.json_response({"cast_build_revision": "1.2.3.4"})

    async def elsewhere(request: web.Request) -> web.Response:
        return web.json_response({"cast_build_revision": "9.9.9"})

    app = web.Application()
    app.router.add_get("/setup/eureka_info", handler)
    app.router.add_get("/elsewhere", elsewhere)
    srv = TestServer(app, host="127.0.0.1")
    await srv.start_server()
    try:
        monkeypatch.setattr(profile_probe, "EUREKA_PORT", srv.port)
        monkeypatch.setattr(profile_probe, "FIRMWARE_TIMEOUT_S", 0.5)
        assert await profile_probe.fetch_firmware("127.0.0.1") is None
    finally:
        await srv.close()
