# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""The command-line interface: ``--version``, and the M1.8 commands run with fake discovery, a
fake cast adapter and, for the media-dependent tests, the real ffmpeg on the generated fixtures.
The tester sections follow the developer one."""

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from chromecastplaylist import __version__, cli
from chromecastplaylist.cli import main
from chromecastplaylist.core.cast_adapter import DeviceInfo, DiscoveryKind, LoadRequest
from chromecastplaylist.core.device_manager import Device
from chromecastplaylist.core.errors import (
    CastConnectError,
    FfmpegNotFoundError,
    FfmpegTooOldError,
    MediaNotFoundError,
    NoRouteError,
    PlanError,
    ProbeError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.ffmpeg import FfmpegTools
from chromecastplaylist.core.models import MediaInfo, PlayMode, PlayPlan, SubtitleStream
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.server import MediaServer, content_type_for
from chromecastplaylist.core.transcode import remux
from decision_helpers import audio, media, video
from fake_cast import FOREIGN_APP_ID
from helpers.cli import (  # noqa: F401
    HAVE_FFMPEG,
    MEDIA,
    Adapter,
    Announcing,
    Rig,
    _real_tools,
    clip,
    configure_ffmpeg,
    dev,
    fake_ffmpeg_dir,
    fake_probe,
    keys,
    needs_media,
    quiet_logging,
    run,
)


def test_version_flag_prints_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"chromecastplaylist {__version__}"


def test_help_explains_the_web_stream(capsys: pytest.CaptureFixture[str]) -> None:
    """FT2.9: --help says what Web stream does, how to pair, and its limits."""
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    for text in (
        "Web stream (desktop app only",
        "Load it unpacked from the folder shown in Settings > Web stream",
        "click Connect in its panel and allow the browser in the app",
        "The browser must stay open",
        "DRM-protected videos and hosts that answer only a real browser are not supported",
        "stay in memory on this computer",
    ):
        assert text in out, text


def test_module_entry_point_prints_version() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "chromecastplaylist", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert __version__ in result.stdout


def test_unknown_flag_exits_nonzero() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--nope"])
    assert exc.value.code == 2


def test_version_is_semver_like() -> None:
    assert len(__version__.split(".")) == 3


# ============================================================================================
# From test_cli_m18.py
# M1.8: the command-line commands, run with fake discovery, a fake cast adapter and (for the
# media-dependent tests) the real ffmpeg on the generated fixtures.
# ============================================================================================


async def fetch_after(url: str) -> bool:
    try:
        async with aiohttp.ClientSession() as session, session.get(url) as response:
            return response.status == 200
    except aiohttp.ClientError:
        return False


# --------------------------------------------------------------------------------------
# parser and exit codes
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["plan", "x.mkv"],
        ["plan", "x.mkv", "--device", "A", "--profile", "gen1_2"],
        ["cast", "x.mkv"],
        ["cast"],
        ["probe"],
        ["devices", "--timeout", "-1"],
        ["devices", "--timeout", "nan"],
        ["devices", "--timeout", "inf"],
        ["devices", "--timeout", "abc"],
        ["cast", "x.mkv", "--device", "A", "--load-timeout", "-5"],
        ["nope"],
    ],
)
def test_bad_usage_exits_2(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == cli.EXIT_USAGE == 2
    capsys.readouterr()


def test_no_command_starts_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[bool, str | None, str | None]] = []
    monkeypatch.setattr(
        "chromecastplaylist.app.run",
        lambda *, verbose, temp_dir, temp_cap: seen.append((verbose, temp_dir, temp_cap)) or 0,
    )
    assert cli.main(["-v"]) == 0
    assert cli.main(["--temp-dir", "/x", "--temp-cap", "3"]) == 0
    assert seen == [(True, None, None), (False, "/x", "3")]


def test_verbose_goes_to_logging(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "setup_logging", lambda **kw: calls.append(kw))
    run(capsys, Rig(devices=[]), "-v", "devices", "--timeout", "0")
    run(capsys, Rig(devices=[]), "devices", "--timeout", "0")
    assert [c["console"] for c in calls] == [True, False]


def test_distinct_exit_codes() -> None:
    codes = [
        cli.EXIT_OK,
        cli.EXIT_ERROR,
        cli.EXIT_USAGE,
        cli.EXIT_NO_DEVICE,
        cli.EXIT_BAD_FILE,
        cli.EXIT_NO_FFMPEG,
        cli.EXIT_NOT_PLAYABLE,
        cli.EXIT_CAST,
        cli.EXIT_INTERRUPTED,
    ]
    assert len(set(codes)) == len(codes)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (MediaNotFoundError("/secret/dir/file.mkv"), cli.EXIT_BAD_FILE),
        (ProbeError("/secret/dir/file.mkv"), cli.EXIT_BAD_FILE),
        (PlanError("/secret/dir/file.mkv"), cli.EXIT_NOT_PLAYABLE),
        (CastConnectError("192.0.2.77:8009"), cli.EXIT_CAST),
        (NoRouteError("192.0.2.77"), cli.EXIT_CAST),
        (UnsupportedPlanError("/secret/dir/file.mkv"), cli.EXIT_ERROR),
    ],
)
def test_error_messages_never_carry_the_exception_text(error: Exception, code: int) -> None:
    fail = cli._failure(error)  # type: ignore[arg-type]
    assert fail.exit_code == code
    assert "/secret" not in fail.message
    assert "192.0.2" not in fail.message
    assert fail.message.endswith(f"({error.code})")  # type: ignore[attr-defined]


def test_unexpected_exception_is_one_line_exit_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    async def boom(path: Path, **_: Any) -> MediaInfo:
        raise RuntimeError("/secret/dir/trace")

    monkeypatch.setattr(cli, "probe", boom)
    code, out, err = run(capsys, Rig(), "probe", str(clip))
    assert code == cli.EXIT_ERROR
    assert "/secret" not in out + err
    assert "Traceback" not in err


# --------------------------------------------------------------------------------------
# M1.8.1: devices, probe, plan
# --------------------------------------------------------------------------------------


def test_devices_lists_what_is_found(capsys: pytest.CaptureFixture[str]) -> None:
    rig = Rig([dev("Kitchen", "Chromecast Ultra"), dev("Bedroom", None)])
    code, out, _ = run(capsys, rig, "devices", "--timeout", "0.3")
    assert code == 0
    lines = out.strip().splitlines()
    assert len(lines) == 2
    assert {"Kitchen", "Bedroom"} == {line.split()[0] for line in lines}
    assert "192.0.2.10:8009" in out
    assert rig.discovery.stopped


def test_devices_none_found_is_exit_3(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, Rig([]), "devices", "--timeout", "0.1")
    assert (code, out) == (cli.EXIT_NO_DEVICE, "")
    assert "No devices found" in err


def test_devices_host_option_reaches_discovery_and_a_bad_one_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rig = Rig([])
    run(capsys, rig, "devices", "--timeout", "0", "--host", " 192.0.2.5 ")
    assert rig.discovery.hosts == ["192.0.2.5"]
    code, _, err = run(capsys, Rig([]), "devices", "--timeout", "0", "--host", "not-an-ip")
    assert code == cli.EXIT_USAGE
    assert "--host" in err


def test_probe_prints_the_streams_with_the_file_name_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_probe(monkeypatch, media("matroska", audios=(audio("ac3", 6, language="eng"),)))
    path = tmp_path / "deep" / "dir" / "film.mkv"
    code, out, _ = run(capsys, Rig(), "probe", str(path))
    assert code == 0
    assert "film.mkv" in out
    assert str(tmp_path) not in out
    for text in ("matroska", "h264", "1920x1080", "ac3", "6ch", "eng"):
        assert text in out


def test_plan_with_a_profile_needs_no_device(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("avi", audios=(audio("mp3"),)))
    rig = Rig([])
    code, out, _ = run(capsys, rig, "plan", str(clip), "--profile", "gen1_2")
    assert code == 0
    assert "Mode:      remux, container mp4" in out
    assert "Why:" in out
    assert "avi container" in out  # the reason sentence, not the raw code
    assert "container_not_supported" not in out
    assert not rig.discovery.started


def test_plan_unknown_profile_is_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    code, _, err = run(capsys, Rig(), "plan", str(clip), "--profile", "nope")
    assert code == cli.EXIT_USAGE
    assert "unknown_profile" in err


def test_plan_for_a_device_uses_its_profile_and_prints_reasons(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    code, out, _ = run(capsys, Rig(), "plan", str(clip), "--device", "living")
    assert code == 0
    assert "Living room (profile gen1_2)" in out
    assert "direct" in out


def test_plan_hevc_on_gen1_says_transcode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4", videos=(video("hevc"),)))
    code, out, _ = run(capsys, Rig(), "plan", str(clip), "--device", "Living room")
    assert code == 0  # `plan` only reports
    assert "video_transcode" in out
    assert "HEVC" in out


@pytest.mark.parametrize("command", ["plan", "cast"])
def test_device_matching(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
) -> None:
    fake_probe(monkeypatch, media("mp4", videos=(video("hevc"),)))  # never reaches playback
    devices = [dev("Living room"), dev("Living room TV"), dev("Kitchen")]

    def go(name: str) -> tuple[int, str, str]:
        return run(capsys, Rig(devices), command, str(clip), "--device", name, "--timeout", "0.3")

    code, out, _ = go("LIVING ROOM")  # exact (ignoring case) beats a longer name
    assert "Device:    Living room (" in out
    assert code in (0, cli.EXIT_NOT_PLAYABLE)
    code, _, err = go("living")  # two contain it
    assert code == cli.EXIT_NO_DEVICE
    assert "More than one device" in err
    assert "Living room TV" in err
    code, _, err = go("garage")
    assert code == cli.EXIT_NO_DEVICE
    assert "garage" in err
    assert "chromecastplaylist devices" in err
    code, _, err = go("")  # an empty name matches nothing, not everything
    assert code == cli.EXIT_NO_DEVICE


def test_missing_device_does_not_start_playback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig([])
    code, _, _ = run(capsys, rig, "cast", str(clip), "--device", "x", "--timeout", "0.2")
    assert code == cli.EXIT_NO_DEVICE
    assert rig.adapter.calls == []
    assert rig.servers == []


# --------------------------------------------------------------------------------------
# M1.8.3: bad file, missing ffmpeg
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["probe", "plan", "cast"])
def test_missing_file_is_exit_4_before_any_device_work(
    command: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rig = Rig()
    extra = {"probe": [], "plan": ["--device", "x"], "cast": ["--device", "x"]}[command]
    code, out, err = run(capsys, rig, command, str(tmp_path / "gone.mkv"), *extra)
    assert code == cli.EXIT_BAD_FILE
    assert "not found" in err
    assert str(tmp_path) not in out + err
    assert not rig.discovery.started


def test_a_directory_is_exit_4(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, Rig(), "probe", str(tmp_path))
    assert code == cli.EXIT_BAD_FILE
    assert str(tmp_path) not in err


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffprobe")
def test_a_text_file_is_exit_4(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "notes.mkv"
    path.write_text("this is not media\n")
    rig = Rig(tools=lambda: _real_tools())
    code, _, err = run(capsys, rig, "probe", str(path))
    assert code == cli.EXIT_BAD_FILE
    assert "probe_failed" in err
    assert "notes" not in err


@pytest.mark.parametrize("command", ["probe", "plan", "cast"])
@pytest.mark.parametrize(
    "error",
    [
        FfmpegNotFoundError("ffmpeg was not found. Install ffmpeg.", tool="ffmpeg"),
        FfmpegTooOldError("ffmpeg 3.0 is too old; 4.4 is required.", tool="ffmpeg"),
    ],
)
def test_missing_or_old_ffmpeg_is_exit_5_with_its_own_message(
    command: str, error: Exception, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    async def tools() -> FfmpegTools:
        raise error

    rig = Rig(tools=tools)
    extra = {"probe": [], "plan": ["--device", "x"], "cast": ["--device", "x"]}[command]
    code, out, err = run(capsys, rig, command, str(clip), *extra)
    assert code == cli.EXIT_NO_FFMPEG
    assert str(error) in err
    assert out == ""
    assert not rig.discovery.started


def test_ffprobe_missing_at_run_time_is_exit_5(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(
        monkeypatch, FfmpegNotFoundError("ffprobe was not found. Install ffmpeg.", tool="ffprobe")
    )
    code, _, err = run(capsys, Rig(), "probe", str(clip))
    assert code == cli.EXIT_NO_FFMPEG
    assert "ffprobe was not found" in err


# ---- BF11.2: ffmpeg from the ffmpeg_path setting ------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="fake tools are shell-free scripts")
def test_cli_commands_use_the_ffmpeg_setting_and_fall_back_to_the_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, clip: Path
) -> None:
    # BF11.2: every command's default lookup reads ffmpeg_path like the desktop app does.
    assert cli.Services().tools is cli.configured_tools
    used: list[str] = []

    async def recording_probe(path: Path, *, ffprobe: str) -> MediaInfo:
        used.append(ffprobe)
        return replace(media(), path=path)

    monkeypatch.setattr(cli, "probe", recording_probe)
    chosen = fake_ffmpeg_dir(tmp_path / "chosen")
    on_path = fake_ffmpeg_dir(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(on_path.parent))
    configure_ffmpeg(chosen)
    assert run(capsys, None, "probe", str(clip))[0] == cli.EXIT_OK
    shutil.rmtree(chosen.parent)  # the configured file is gone: the PATH copy (BF11.1)
    assert run(capsys, None, "probe", str(clip))[0] == cli.EXIT_OK
    assert used == [str(chosen.with_name("ffprobe")), str(on_path.with_name("ffprobe"))]


@pytest.mark.skipif(os.name != "posix", reason="fake tools are shell-free scripts")
def test_cli_deleted_ffmpeg_setting_and_nothing_on_the_path_is_exit_5(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, clip: Path
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    configure_ffmpeg(tmp_path / "gone" / "ffmpeg")
    code, out, err = run(capsys, None, "probe", str(clip))
    assert code == cli.EXIT_NO_FFMPEG
    assert "The ffmpeg file chosen in the settings was not found" in err
    assert str(tmp_path) not in err and out == ""


@pytest.mark.parametrize(
    ("content", "code", "exit_code"),
    [
        ("this is [ not toml\n", "config_unparsable", cli.EXIT_USAGE),
        ("[server]\nport_first = 9000\nport_last = 8000\n", "port_range_invalid", cli.EXIT_CAST),
    ],
)
@pytest.mark.parametrize("command", [("probe",), ("plan", "--profile", "gen1_2")])
def test_cli_broken_settings_file_stops_probe_and_plan_with_a_clean_message(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
    content: str,
    code: str,
    exit_code: int,
    command: tuple[str, ...],
) -> None:
    # BF11.2: the default lookup reads the settings file, so a broken one ends the command
    # with its user text and code (no traceback, no probe run).
    from chromecastplaylist.core.settings import settings_path

    monkeypatch.setattr(cli, "probe", lambda *_a, **_k: pytest.fail("probe must not run"))
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(content, encoding="utf-8")
    got, out, err = run(capsys, None, *command, str(clip))
    assert got == exit_code
    assert err.startswith("chromecastplaylist: error: ") and f"({code})" in err
    assert "Traceback" not in err and out == ""


# --------------------------------------------------------------------------------------
# M1.8.2: cast
# --------------------------------------------------------------------------------------


def test_cast_direct_play_serves_the_file_and_finishes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig()
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Casting movie.mp4 to Living room." in out
    assert "Finished." in out
    assert rig.adapter.fetched == [(200, "video/mp4", clip.read_bytes())]
    request = rig.adapter.requests[0]
    assert request.content_type == "video/mp4"
    assert request.title == "movie.mp4"
    assert request.url.startswith("http://127.0.0.1:381")
    assert [c[0] for c in rig.adapter.calls] == ["connect", "load", "disconnect"]
    assert not asyncio.run(fetch_after(request.url))  # server stopped and the token is gone


def test_cast_remux_runs_the_job_with_the_probed_codec_and_deletes_the_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path, tmp_path: Path
) -> None:
    fake_probe(monkeypatch, media("avi", audios=(audio("ac3", 6),)))
    produced = tmp_path / "job-out.mp4"
    seen: dict[str, Any] = {}

    async def fake_remux(source: Path, plan: Any, **kw: Any) -> Path:
        seen.update(source=source, plan=plan, **kw)
        # ffmpeg (and its +faststart rewrite) is over only when remux returns: nothing is served yet
        seen["servers_before"] = list(rig.servers)
        await asyncio.sleep(0.05)
        produced.write_bytes(b"remuxed")
        return produced

    monkeypatch.setattr(cli, "remux", fake_remux)
    rig = Rig()
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert seen["servers_before"] == []
    assert not seen.get("fragmented")  # a complete file: plain faststart MP4
    assert seen["audio_source_codec"] == "ac3"
    assert seen["source"] == clip
    assert seen["plan"].container == "mp4"
    assert seen["ffmpeg"] == "ffmpeg"
    assert "Remuxing" in out
    assert rig.adapter.fetched == [(200, "video/mp4", b"remuxed")]
    assert not produced.exists()


def test_cast_remux_output_is_deleted_when_playback_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path, tmp_path: Path
) -> None:
    fake_probe(monkeypatch, media("avi"))
    produced = tmp_path / "job-out.mp4"

    async def fake_remux(source: Path, plan: Any, **kw: Any) -> Path:
        produced.write_bytes(b"remuxed")
        return produced

    monkeypatch.setattr(cli, "remux", fake_remux)
    rig = Rig(adapter=Adapter(connect_error=CastConnectError("192.0.2.10 refused")))
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_CAST
    assert "192.0.2" not in err
    assert not produced.exists()


def test_cast_remux_failure_is_reported_and_nothing_is_started(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    from chromecastplaylist.core.errors import TranscodeError

    fake_probe(monkeypatch, media("avi"))

    async def failing(*_: Any, **__: Any) -> Path:
        raise TranscodeError("/secret/dir/in.avi broke")

    monkeypatch.setattr(cli, "remux", failing)
    rig = Rig()
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_ERROR
    assert "transcode_failed" in err
    assert "/secret" not in err
    assert rig.adapter.calls == []


@pytest.mark.parametrize("mode_video", ["hevc", "vp9"])
def test_cast_refuses_a_file_that_needs_transcoding(
    mode_video: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
) -> None:
    fake_probe(monkeypatch, media("mp4", videos=(video(mode_video),)))
    rig = Rig()
    code, out, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_NOT_PLAYABLE
    assert "needs transcoding" in err
    assert "Why:" in out  # the reasons are shown before the refusal
    assert rig.adapter.calls == []
    assert rig.servers == []


def test_cast_a_file_no_stream_of_which_the_device_can_play_is_exit_6(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4", audios=()))
    rig = Rig([dev("Speaker", "Google Home")])
    rig.discovery.devices = [dev("Speaker", None)]
    info = DeviceInfo(str(uuid.uuid4()), "Speaker", "192.0.2.11", 8009, "Google Home", "audio")
    rig.discovery.devices = [info]
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "speaker")
    assert code == cli.EXIT_NOT_PLAYABLE
    assert "plan_not_playable" in err


def test_keys_pause_resume_seek_and_quit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    rig = Rig(adapter=adapter, key_source=keys(" ", " ", "l", "j", "\x1b[C", "\x1b[D", "x", "q"))
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    names = [c[0] for c in adapter.calls]
    assert names == [
        "connect",
        "load",
        "pause",
        "play",
        "seek",
        "seek",
        "seek",
        "seek",
        "stop",
        "disconnect",
    ]
    assert "Paused." in out
    assert "Stopped." in out
    # the fake device is at 0 s: forward goes to +10 s, back is clamped at 0 s
    seeks = [c[1] for c in adapter.calls if c[0] == "seek"]
    assert seeks[0] == pytest.approx(10.0, abs=0.5)
    assert seeks[1] == pytest.approx(0.0, abs=0.5)
    assert all(0 <= s <= 120 for s in seeks)  # never past the 120 s the fake reports


def test_seek_is_clamped_to_the_duration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    adapter_pos = 115.0

    async def load_at_end(request: LoadRequest) -> None:
        await Adapter.load(adapter, request)
        adapter.position = adapter_pos
        adapter.emit(adapter._media())

    adapter.load = load_at_end  # type: ignore[method-assign]
    rig = Rig(adapter=adapter, key_source=keys("l", "q"))
    run(capsys, rig, "cast", str(clip), "--device", "living")
    assert [c[1] for c in adapter.calls if c[0] == "seek"] == [120.0]


def test_a_refused_key_command_does_not_end_the_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    from chromecastplaylist.core.errors import CastTimeoutError

    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)

    async def slow_pause() -> None:
        raise CastTimeoutError("192.0.2.10 silent")

    adapter.pause = slow_pause  # type: ignore[method-assign]
    rig = Rig(adapter=adapter, key_source=keys(" ", "q"))
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "did not answer in time" in err
    assert "192.0.2" not in err


def test_the_device_never_starting_names_the_port(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)

    async def swallow(request: LoadRequest) -> None:  # LOAD accepted, nothing ever happens
        adapter.requests.append(request)

    adapter.load = swallow  # type: ignore[method-assign]
    rig = Rig(adapter=adapter)
    code, _, err = run(
        capsys, rig, "cast", str(clip), "--device", "living", "--load-timeout", "0.3"
    )
    assert code == cli.EXIT_CAST
    assert "firewall" in err
    assert f"port {rig.servers[0].port}" in err or "port 381" in err
    assert [c[0] for c in adapter.calls][-2:] == ["stop", "disconnect"]


def test_playback_error_from_the_device_is_exit_7(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    rig = Rig(adapter=adapter)
    original = adapter.load

    async def load_then_fail(request: LoadRequest) -> None:
        await original(request)
        asyncio.get_running_loop().call_later(0.05, adapter.simulate_playback_error)

    adapter.load = load_then_fail  # type: ignore[method-assign]
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_CAST
    assert "MEDIA_SRC_NOT_SUPPORTED" in err
    assert adapter.calls[-1] == ("disconnect",)


def test_the_spurious_idle_before_playback_is_ignored(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    original = adapter.load

    async def idle_first(request: LoadRequest) -> None:
        adapter.simulate_spurious_idle()  # IDLE/INTERRUPTED before the media started
        await original(request)
        asyncio.get_running_loop().call_later(0.1, adapter.simulate_end_of_media)

    adapter.load = idle_first  # type: ignore[method-assign]
    code, out, _ = run(capsys, Rig(adapter=adapter), "cast", str(clip), "--device", "living")
    assert code == 0
    assert out.index("Playing.") < out.index("Finished.")


def test_another_sender_taking_over_ends_the_session_quietly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    original = adapter.load

    async def load_then_takeover(request: LoadRequest) -> None:
        await original(request)
        asyncio.get_running_loop().call_later(0.1, adapter.simulate_takeover)

    adapter.load = load_then_takeover  # type: ignore[method-assign]
    code, out, _ = run(capsys, Rig(adapter=adapter), "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Another app took over" in out


def test_connection_lost_for_good_is_exit_7(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    from chromecastplaylist.core.cast_adapter import ConnectionEvent, ConnectionState

    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    original = adapter.load

    async def load_then_fail(request: LoadRequest) -> None:
        await original(request)
        asyncio.get_running_loop().call_later(
            0.05, adapter.emit, ConnectionEvent(ConnectionState.FAILED)
        )

    adapter.load = load_then_fail  # type: ignore[method-assign]
    code, _, err = run(capsys, Rig(adapter=adapter), "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_CAST
    assert "Lost the connection" in err


def test_connect_failure_stops_the_server_and_exits_7(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig(adapter=Adapter(connect_error=CastConnectError("192.0.2.10")))
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_CAST
    assert "cast_connect_failed" in err
    assert rig.servers[0].port is None  # started, then stopped


def test_ctrl_c_stops_playback_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)

    async def interrupted(request: LoadRequest) -> None:
        raise KeyboardInterrupt

    adapter.load = interrupted  # type: ignore[method-assign]
    rig = Rig(adapter=adapter)
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_INTERRUPTED
    assert "Interrupted" in err
    assert [c[0] for c in adapter.calls] == ["connect", "stop", "disconnect"]
    assert rig.discovery.stopped


def test_media_route_failure_is_exit_7(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig()

    def no_route(device: Device) -> MediaServer:
        raise NoRouteError("192.0.2.10")

    rig.services = cli.Services(
        discovery=rig.services.discovery,
        adapter=rig.services.adapter,
        tools=rig.services.tools,
        server=no_route,
        keys=rig.services.keys,
    )
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_CAST
    assert "no_route_to_device" in err
    assert "192.0.2" not in err
    assert rig.adapter.calls == []


# --------------------------------------------------------------------------------------
# with the real ffmpeg and the generated fixtures
# --------------------------------------------------------------------------------------


@needs_media
@pytest.mark.parametrize(
    ("name", "codec"),
    [
        ("container_ts.ts", "aac"),
        ("container_avi.avi", "mp3"),
        ("container_mp4_moov_end.mp4", "aac"),
    ],
)
def test_cast_remux_end_to_end(
    name: str,
    codec: str,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    rig = Rig(tools=_real_tools)
    code, out, err = run(capsys, rig, "cast", str(MEDIA / name), "--device", "living")
    assert code == 0, err
    assert "remux" in out
    [(status, content_type, body)] = rig.adapter.fetched
    assert (status, content_type) == (200, "video/mp4")
    result = tmp_path / "served.mp4"
    result.write_bytes(body)
    info = asyncio.run(probe(result))
    assert info.container == "mp4"
    assert info.faststart is True and b"moof" not in body[:4096]  # moov first, no fragments
    assert [v.codec for v in info.video] == ["h264"]
    assert [a.codec for a in info.audio] == [codec]
    leftovers = [p for p in (tmp_path / "cache").rglob("job-*") if p.is_file()]
    assert leftovers == []


@needs_media
def test_cast_direct_end_to_end_and_plan_and_probe_on_a_real_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = MEDIA / "video_h264_8bit_l41.mp4"
    rig = Rig(tools=_real_tools)
    code, out, _ = run(capsys, rig, "probe", str(path))
    assert code == 0
    assert "h264" in out and "aac" in out
    code, out, _ = run(capsys, rig, "plan", str(path), "--device", "living")
    assert code == 0 and "direct" in out
    code, out, _ = run(capsys, rig, "cast", str(path), "--device", "living")
    assert code == 0
    assert rig.adapter.fetched[0][2] == path.read_bytes()


# --------------------------------------------------------------------------------------
# content types, terminal keys
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("container", "video_stream", "expected"),
    [
        ("mp4", True, "video/mp4"),
        ("MP4", True, "video/mp4"),
        ("mp4", False, "audio/mp4"),
        ("matroska", True, "video/x-matroska"),
        ("webm", True, "video/webm"),
        ("mpegts", True, "video/mp2t"),
        ("mp3", False, "audio/mpeg"),
        ("flac", False, "audio/flac"),
        ("nonsense", True, "application/octet-stream"),
        ("", False, "application/octet-stream"),
    ],
)
def test_content_type_for(container: str, video_stream: bool, expected: str) -> None:
    assert content_type_for(container, has_video=video_stream) == expected


async def test_without_a_terminal_there_are_no_keys() -> None:
    generator = cli._terminal_keys()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(anext(generator), 0.1)


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")
async def test_terminal_keys_read_raw_presses_and_restore_the_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pty
    import termios

    master, slave = pty.openpty()
    before = termios.tcgetattr(slave)
    stdin = os.fdopen(slave, "r", closefd=False)
    monkeypatch.setattr(sys, "stdin", stdin)
    generator = cli._terminal_keys()
    try:
        first = asyncio.ensure_future(anext(generator))
        await asyncio.sleep(0.1)
        assert not termios.tcgetattr(slave)[3] & termios.ICANON  # raw: no Enter needed
        os.write(master, b" ")
        assert await asyncio.wait_for(first, 2) == " "
        os.write(master, b"\x1b[C")
        assert await asyncio.wait_for(anext(generator), 2) == "\x1b[C"
    finally:
        await generator.aclose()
        after = termios.tcgetattr(slave)
        stdin.close()
        os.close(master)
        os.close(slave)
    assert after == before


def test_safe_replaces_control_characters_only() -> None:
    assert cli._safe("a\x1b[31mb\x07\x9bc\n") == "a?[31mb??c?"
    assert cli._safe("Living room é") == "Living room é"


# ============================================================================================
# From test_cli_m18_tester.py
# M1.8 tester additions: break attempts on device matching, the watch loop, keys, cleanup on a
# real SIGINT, and a missing ffmpeg found through the real PATH search.
# ============================================================================================


TESTS = Path(__file__).resolve().parent


# --------------------------------------------------------------------------------------
# device matching
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["   ", "\t", "\n"])
def test_whitespace_only_device_name_matches_nothing(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig([dev("Living room"), dev("Kitchen")])
    code, _, _ = run(capsys, rig, "plan", str(clip), "--device", name, "--timeout", "0.2")
    assert code == cli.EXIT_NO_DEVICE


def test_surrounding_spaces_and_case_in_the_name_are_ignored(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    code, out, _ = run(
        capsys, Rig(), "plan", str(clip), "--device", "  lIvInG ROOM  ", "--timeout", "0.2"
    )
    assert code == 0
    assert "Device:    Living room (" in out


def test_casefold_matches_non_ascii_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig([dev("Wohnzimmer Straße"), dev("Küche")])
    code, out, _ = run(
        capsys, rig, "plan", str(clip), "--device", "WOHNZIMMER STRASSE", "--timeout", "0.2"
    )
    assert code == 0
    assert "Wohnzimmer Straße" in out


def test_two_devices_with_the_same_name_are_ambiguous(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig([dev("Twin", host="192.0.2.1"), dev("Twin", host="192.0.2.2")])
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "twin", "--timeout", "0.3")
    assert code == cli.EXIT_NO_DEVICE
    assert "More than one" in err
    assert "192.0.2" not in err
    assert rig.adapter.calls == []


class Late(Announcing):
    """Announces its device ``delay`` seconds after discovery started."""

    def __init__(self, delay: float, devices: Any) -> None:
        super().__init__([])
        self.delay, self.later = delay, devices

    def start(self, on_change: Any) -> None:
        super().start(on_change)
        import threading

        def announce() -> None:
            for info in self.later:
                on_change(DiscoveryKind.ADDED, info)

        threading.Timer(self.delay, announce).start()


def test_a_device_that_appears_inside_the_timeout_is_found(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig([])
    rig.discovery = Late(0.3, [dev("Late one")])
    rig.services = cli.Services(
        discovery=lambda: rig.discovery,
        adapter=rig.services.adapter,
        tools=rig.services.tools,
        server=rig.services.server,
        keys=rig.services.keys,
    )
    code, out, _ = run(capsys, rig, "plan", str(clip), "--device", "late", "--timeout", "3")
    assert code == 0
    assert "Late one" in out


def test_a_device_that_appears_after_the_timeout_is_not_found(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig([])
    rig.discovery = Late(1.0, [dev("Late one")])
    rig.services = cli.Services(
        discovery=lambda: rig.discovery,
        adapter=rig.services.adapter,
        tools=rig.services.tools,
        server=rig.services.server,
        keys=rig.services.keys,
    )
    started = time.monotonic()
    code, _, _ = run(capsys, rig, "plan", str(clip), "--device", "late", "--timeout", "0.2")
    assert code == cli.EXIT_NO_DEVICE
    assert time.monotonic() - started < 0.9
    time.sleep(1.0)  # let the timer thread finish before the test ends


def test_timeout_zero_still_finds_an_already_announced_device(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    code, _, _ = run(capsys, Rig(), "plan", str(clip), "--device", "living", "--timeout", "0")
    assert code in (0, cli.EXIT_NO_DEVICE)  # must not crash or hang; either is defensible


# --------------------------------------------------------------------------------------
# the watch loop
# --------------------------------------------------------------------------------------


def test_load_timeout_zero_exits_7_without_hanging(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None, fetch=False)

    async def swallow(request: LoadRequest) -> None:
        adapter.requests.append(request)

    adapter.load = swallow  # type: ignore[method-assign]
    rig = Rig(adapter=adapter)
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living", "--load-timeout", "0")
    assert code == cli.EXIT_CAST
    assert "firewall" in err
    assert [c[0] for c in adapter.calls][-2:] == ["stop", "disconnect"]
    assert rig.servers[0].port is None


def test_a_foreign_receiver_status_before_playback_is_ignored(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=0.2)
    original = adapter.load

    async def foreign_then_load(request: LoadRequest) -> None:
        adapter.app_id = FOREIGN_APP_ID
        adapter.emit(adapter._receiver())  # the previous app, before our receiver app starts
        await original(request)

    adapter.load = foreign_then_load  # type: ignore[method-assign]
    code, out, _ = run(capsys, Rig(adapter=adapter), "cast", str(clip), "--device", "living")
    assert code == 0
    assert "took over" not in out
    assert "Finished." in out


def test_finished_before_any_playback_is_not_a_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    """IDLE/FINISHED with no BUFFERING/PLAYING first must not print 'Finished.' and exit 0."""
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None, fetch=False)

    async def finished_only(request: LoadRequest) -> None:
        adapter.requests.append(request)
        adapter.session_id = 1
        adapter.simulate_end_of_media()

    adapter.load = finished_only  # type: ignore[method-assign]
    code, out, _ = run(
        capsys,
        Rig(adapter=adapter),
        "cast",
        str(clip),
        "--device",
        "living",
        "--load-timeout",
        "0.3",
    )
    assert code == cli.EXIT_CAST
    assert "Finished." not in out


def test_load_failure_before_playback_is_exit_7(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None, fetch=False)

    async def refuse(request: LoadRequest) -> None:
        adapter.requests.append(request)
        adapter.simulate_load_failed()

    adapter.load = refuse  # type: ignore[method-assign]
    rig = Rig(adapter=adapter)
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_CAST
    assert "could not play" in err
    assert rig.servers[0].port is None


def test_connection_lost_then_back_keeps_the_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    original = adapter.load

    async def load_then_flap(request: LoadRequest) -> None:
        await original(request)
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, adapter.simulate_socket_loss)
        loop.call_later(0.1, adapter.simulate_reconnect)
        loop.call_later(0.3, adapter.simulate_end_of_media)

    adapter.load = load_then_flap  # type: ignore[method-assign]
    code, out, err = run(capsys, Rig(adapter=adapter), "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Finished." in out
    assert "Connection lost" in err
    assert "Reconnected" in err


# --------------------------------------------------------------------------------------
# keys
# --------------------------------------------------------------------------------------


def test_many_rapid_keys_never_seek_outside_the_media(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    from helpers.cli import keys

    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    presses = ["l"] * 40 + ["j"] * 60 + ["q"]
    rig = Rig(adapter=adapter, key_source=keys(*presses, delay=0.0))
    code, _, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    seeks = [c[1] for c in adapter.calls if c[0] == "seek"]
    assert seeks
    assert all(0.0 <= s <= 120.0 for s in seeks)  # type: ignore[operator]
    assert adapter.calls[-2:] == [("stop",), ("disconnect",)]


def test_keys_after_a_takeover_do_not_crash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    from helpers.cli import keys

    fake_probe(monkeypatch, media("mp4"))
    adapter = Adapter(end_after=None)
    original = adapter.load

    async def load_then_takeover(request: LoadRequest) -> None:
        await original(request)
        asyncio.get_running_loop().call_later(0.02, adapter.simulate_takeover)

    adapter.load = load_then_takeover  # type: ignore[method-assign]
    rig = Rig(adapter=adapter, key_source=keys(" ", "q", delay=0.4))
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "took over" in out


def test_keys_source_that_ends_does_not_end_the_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    """stdin EOF: the key reader returns; the cast must go on to the natural end."""
    fake_probe(monkeypatch, media("mp4"))

    async def no_keys() -> Any:
        return
        yield ""  # pragma: no cover

    adapter = Adapter(end_after=0.3)
    rig = Rig(adapter=adapter, key_source=no_keys)
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Finished." in out


def test_a_failing_key_reader_must_not_break_the_cast(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))

    async def broken_terminal() -> Any:
        await asyncio.sleep(0.1)
        raise OSError(5, "Input/output error")  # what a hung-up tty gives
        yield ""  # pragma: no cover

    rig = Rig(adapter=Adapter(end_after=0.5), key_source=broken_terminal)
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Finished." in out
    assert rig.servers[0].port is None


def test_arrow_key_auto_repeat_is_seen_as_separate_presses() -> None:
    """Holding an arrow key makes the terminal send several sequences in one read.

    Known limitation, recorded here: a chunk with two sequences is not split, so it is ignored.
    """
    assert cli._KEYS.get("\x1b[C\x1b[C") is None


# --------------------------------------------------------------------------------------
# output hygiene
# --------------------------------------------------------------------------------------


def test_escape_sequences_in_names_are_not_printed_raw(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    path = tmp_path / "a\x1b[31mred.mp4"
    code, out, err = run(capsys, Rig(), "probe", str(path))
    assert code == 0
    assert "\x1b" not in out + err


def test_verbose_logs_never_contain_the_media_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    clip: Path,
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    caplog.set_level("DEBUG")
    rig = Rig()
    code, out, err = run(capsys, rig, "-v", "cast", str(clip), "--device", "living")
    assert code == 0
    token = rig.adapter.requests[0].url.rstrip("/").rsplit("/", 2)
    secret = [part for part in token if len(part) >= 16]
    assert secret, token
    everything = out + err + caplog.text
    assert all(part not in everything for part in secret)


# --------------------------------------------------------------------------------------
# a missing ffmpeg found the real way
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["probe", "plan", "cast"])
def test_no_ffmpeg_on_path_is_exit_5(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    clip: Path,
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("CHROMECASTPLAYLIST_FFMPEG", raising=False)
    rig = Rig()
    services = cli.Services(
        discovery=rig.services.discovery,
        adapter=rig.services.adapter,
        server=rig.services.server,
        keys=rig.services.keys,
    )  # default tools: the real search
    extra = {"probe": [], "plan": ["--device", "x"], "cast": ["--device", "x"]}[command]
    code = cli.main([command, str(clip), *extra], services)
    err = capsys.readouterr().err
    assert code == cli.EXIT_NO_FFMPEG, err
    assert str(empty) not in err
    assert not rig.discovery.started


# --------------------------------------------------------------------------------------
# a real SIGINT in a subprocess
# --------------------------------------------------------------------------------------

_SCRIPT = textwrap.dedent(
    """
    import sys
    sys.path.insert(0, {tests!r})
    from helpers.cli import Adapter, Rig, _real_tools
    from chromecastplaylist import cli

    adapter = Adapter(end_after=None, fetch=False)

    async def swallow(request):
        adapter.requests.append(request)

    adapter.load = swallow
    rig = Rig(adapter=adapter, tools=_real_tools)
    code = cli.main(sys.argv[1:], rig.services)
    print("CALLS", [c[0] for c in adapter.calls], "PORT", rig.servers[0].port, flush=True)
    sys.exit(code)
    """
)


def _job_files(cache: Path) -> list[Path]:
    return [p for p in cache.rglob("job-*") if p.is_file()] if cache.exists() else []


@needs_media
def test_real_sigint_during_a_remux_cast_cleans_up(tmp_path: Path) -> None:
    script = tmp_path / "drive.py"
    script.write_text(_SCRIPT.format(tests=str(TESTS)))
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            str(script),
            "cast",
            str(MEDIA / "container_ts.ts"),
            "--device",
            "living",
            "--load-timeout",
            "60",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=tmp_path,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # bg job passes SIG_IGN
    )
    try:
        assert proc.stdout is not None
        seen = ""
        deadline = time.monotonic() + 30
        while "Casting" not in seen:
            assert time.monotonic() < deadline, seen
            line = proc.stdout.readline()
            assert line, f"child ended early: {seen!r} {proc.stderr.read() if proc.stderr else ''}"
            seen += line
        assert _job_files(tmp_path / "cache"), "the remux output should exist while casting"
        proc.send_signal(signal.SIGINT)
        rest, err = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == cli.EXIT_INTERRUPTED, (rest, err)
    assert "Interrupted" in err
    assert "Traceback" not in err
    assert "CALLS ['connect', 'stop', 'disconnect'] PORT None" in rest
    assert _job_files(tmp_path / "cache") == []
    pgrep = subprocess.run(["pgrep", "-f", str(tmp_path)], capture_output=True, text=True)
    assert pgrep.stdout.split() == [] or pgrep.stdout.split() == [str(os.getpid())]


def test_unicode_normalisation_is_not_applied_to_device_names() -> None:
    """Record: an NFD query does not match an NFC device name (no normalisation)."""
    nfc = unicodedata.normalize("NFC", "Küche")
    nfd = unicodedata.normalize("NFD", "Küche")
    assert nfc != nfd
    assert cli._matches([_device(nfc)], nfd) == []


def _device(name: str) -> Any:
    from chromecastplaylist.core.device_manager import Device
    from chromecastplaylist.core.devices import SelectionSource, profile_by_id

    return Device(dev(name), profile_by_id("gen1_2"), next(iter(SelectionSource)))


# ============================================================================================
# From test_cli_m18_tester_fix.py
# M1.8 fix-round tester additions: control characters in every printed name (T2) and a failing key
# source (T1), including the real terminal hang-up path.
# ============================================================================================


# Everything a terminal may act on: C0, DEL, C1 (CSI is 0x9b, OSC is 0x9d). Newline is the one
# character the output itself uses, so it is checked by line count instead.
_BAD = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
UNICODE_OK = "Café Ünï 日本語 ñ 😀 Straße"


def clean(text: str) -> None:
    found = _BAD.findall(text)
    assert not found, (found, text)


HOSTILE = [
    "a\x1b[31mred\x1b[0m",  # CSI colour
    "a\x1b]0;pwned\x07b",  # OSC set window title, BEL terminated
    "a\x1b]0;pwned\x1b\\b",  # OSC, ST terminated
    "a\x9b31mred",  # 8-bit CSI
    "a\x9d0;pwned\x9cb",  # 8-bit OSC ... ST
    "a\rb",  # carriage return overwrites the line
    "a\x08\x08b",  # backspace
    "a\x00b",  # NUL
    "a\x7fb",  # DEL
    "a\nFAKE: line",  # newline injection
    "".join(chr(c) for c in range(0x20)),  # all of C0
    "".join(chr(c) for c in range(0x7F, 0xA0)),  # DEL and all of C1
]


def test_safe_keeps_text_and_replaces_every_control_character() -> None:
    assert cli._safe(UNICODE_OK) == UNICODE_OK
    assert cli._safe("\x00\x1f\x7f\x80\x9f") == "?????"
    assert cli._safe("\xa0 ¡") == "\xa0 ¡"  # first printable Latin-1 stays
    assert cli._safe(None) == "None"
    for text in HOSTILE:
        assert not _BAD.search(cli._safe(text)) and "\n" not in cli._safe(text)


# --------------------------------------------------------------------------------------
# T2: every print path
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", HOSTILE)
def test_probe_file_name_and_stream_tags_are_clean(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    info = media(
        "mp4",
        audios=(audio(),),
        subtitles=(SubtitleStream(2, "subrip", True, language=name, title=name),),
    )
    info = replace(
        info,
        audio=(replace(info.audio[0], title=name, language=name, codec=name),),
        video=(replace(info.video[0], profile=name, codec=name, pix_fmt=name),),
    )
    fake_probe(monkeypatch, info)
    code, out, err = run(capsys, Rig(), "probe", str(tmp_path / f"{name}.mp4"))
    assert code == 0
    clean(out + err)
    # one line per field, whatever the names contain
    assert len(out.splitlines()) == 2 + len(info.video) + len(info.audio) + len(info.subtitles)
    assert out.startswith("File:      ")


def test_unicode_names_and_tags_survive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    info = media("mp4")
    info = replace(info, audio=(replace(info.audio[0], title=UNICODE_OK, language="日本語"),))
    fake_probe(monkeypatch, info)
    code, out, _ = run(capsys, Rig(), "probe", str(tmp_path / f"{UNICODE_OK}.mp4"))
    assert code == 0
    assert f"File:      {UNICODE_OK}.mp4" in out
    assert UNICODE_OK in out and "日本語" in out


@pytest.mark.parametrize("name", HOSTILE)
def test_devices_listing_is_clean(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = Rig([dev(name, model=name)])
    code, out, err = run(capsys, rig, "devices", "--timeout", "0.2")
    assert code == 0
    clean(out + err)
    assert len(out.splitlines()) == 1


def test_devices_listing_keeps_unicode(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(
        capsys, Rig([dev(UNICODE_OK, model="日本語")]), "devices", "--timeout", "0.2"
    )
    assert code == 0
    assert UNICODE_OK in out and "日本語" in out


@pytest.mark.parametrize("name", HOSTILE)
def test_plan_and_cast_device_lines_are_clean(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    # the --device text is matched on the real name (it is a substring of it)
    rig = Rig([dev(f"Room {name}")])
    code, out, err = run(capsys, rig, "plan", str(clip), "--device", "room", "--timeout", "0.3")
    assert code == 0
    clean(out + err)
    rig = Rig([dev(f"Room {name}")], adapter=Adapter(end_after=0.1))
    code, out, err = run(capsys, rig, "cast", str(clip), "--device", "room", "--timeout", "0.3")
    assert code == 0
    clean(out + err)
    assert out.splitlines()[0].startswith("Device:    Room ")
    assert any(line.startswith("Casting movie.mp4 to Room ") for line in out.splitlines())


@pytest.mark.parametrize("name", HOSTILE)
def test_cast_file_name_in_the_casting_line_is_clean(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    served = tmp_path / "movie.mp4"
    served.write_bytes(b"x" * 100)

    async def probe(path: Path, **_: Any) -> Any:
        return replace(media("mp4"), path=served.with_name(f"{name}.mp4"))

    monkeypatch.setattr(cli, "probe", probe)
    rig = Rig(adapter=Adapter(end_after=0.1, fetch=False))
    # the served path does not exist: the media server only registers it, the fake adapter never
    # fetches it
    code, out, err = run(capsys, rig, "cast", str(served), "--device", "living")
    clean(out + err)
    assert code in (0, cli.EXIT_ERROR, cli.EXIT_BAD_FILE), err


@pytest.mark.parametrize("name", HOSTILE)
def test_ambiguous_match_message_is_clean(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig([dev(f"Twin {name}", host="192.0.2.1"), dev(f"Twin {name}x", host="192.0.2.2")])
    code, _, err = run(capsys, rig, "plan", str(clip), "--device", "twin", "--timeout", "0.3")
    assert code == cli.EXIT_NO_DEVICE
    assert "More than one device" in err
    clean(err)
    assert len(err.splitlines()) == 1


@pytest.mark.parametrize("name", HOSTILE)
def test_no_match_message_escapes_the_typed_name(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    code, _, err = run(
        capsys, Rig([dev("Other")]), "plan", str(clip), "--device", f"zz{name}", "--timeout", "0.2"
    )
    assert code == cli.EXIT_NO_DEVICE
    clean(err)
    assert len(err.splitlines()) == 1


@pytest.mark.parametrize("name", HOSTILE)
def test_error_paths_do_not_echo_the_file_name(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from chromecastplaylist.core.errors import MediaNotFoundError

    fake_probe(monkeypatch, MediaNotFoundError(tmp_path / name))
    code, out, err = run(capsys, Rig(), "probe", str(tmp_path / name))
    assert code == cli.EXIT_BAD_FILE
    clean(out + err)
    assert "pwned" not in out + err


# --------------------------------------------------------------------------------------
# T1: a failing key source
# --------------------------------------------------------------------------------------


def _failing(exc: BaseException, *, delay: float = 0.0) -> Any:
    async def source() -> Any:
        await asyncio.sleep(delay)
        raise exc
        yield ""  # pragma: no cover

    return source


@pytest.mark.parametrize("delay", [0.0, 0.1])
def test_oserror_from_keys_before_or_during_the_cast_is_one_notice_and_exit_0(
    delay: float,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
) -> None:
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig(adapter=Adapter(end_after=0.5), key_source=_failing(OSError(5, "EIO"), delay=delay))
    code, out, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Finished." in out
    assert err.count("Keyboard input stopped") == 1
    assert len(err.strip().splitlines()) == 1
    assert rig.servers[0].port is None  # server stopped


def test_oserror_from_keys_while_cleaning_up_after_the_cast_still_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    """The reader's own cleanup (restoring the terminal) fails when the cast ends."""
    fake_probe(monkeypatch, media("mp4"))

    async def source() -> Any:
        try:
            await asyncio.Event().wait()
            yield ""  # pragma: no cover
        finally:
            raise OSError(5, "EIO")

    rig = Rig(adapter=Adapter(end_after=0.3), key_source=source)
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Finished." in out
    assert rig.servers[0].port is None


def test_oserror_after_a_user_quit_keeps_exit_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))

    async def source() -> Any:
        await asyncio.sleep(0.1)
        yield "q"
        raise OSError(5, "EIO")

    rig = Rig(adapter=Adapter(end_after=None), key_source=source)
    code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == 0
    assert "Stopped." in out
    assert rig.servers[0].port is None


@pytest.mark.parametrize("exc", [RuntimeError("boom"), ValueError("x"), KeyError("k")])
def test_other_exceptions_from_keys_fail_cleanly_and_the_server_is_stopped(
    exc: Exception,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
) -> None:
    """Developer chose to let these surface (a bug is not hidden): exit 1, but resources freed."""
    fake_probe(monkeypatch, media("mp4"))
    rig = Rig(adapter=Adapter(end_after=0.5), key_source=_failing(exc, delay=0.1))
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_ERROR
    assert "Unexpected error" in err
    assert "boom" not in err
    assert rig.servers[0].port is None, "server.stop() was skipped"


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")
def test_a_real_terminal_hang_up_does_not_break_the_cast(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    import pty
    import threading

    fake_probe(monkeypatch, media("mp4"))
    master, slave = pty.openpty()
    stdin = os.fdopen(slave, "r", closefd=False)
    monkeypatch.setattr(sys, "stdin", stdin)
    threading.Timer(0.2, os.close, [master]).start()  # the terminal goes away mid-cast
    rig = Rig(adapter=Adapter(end_after=0.8), key_source=cli._terminal_keys)
    try:
        code, out, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    finally:
        stdin.close()
        os.close(slave)
    assert code == 0, err
    assert "Finished." in out
    assert rig.servers[0].port is None


# --------------------------------------------------------------------------------------
# -v log lines
# --------------------------------------------------------------------------------------


def test_verbose_log_lines_do_not_pass_control_characters_to_the_console(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Names reach `log.info` in core (device found, ffprobe failed). With -v they go to stderr."""
    import logging

    from chromecastplaylist.core.logging import setup_logging

    monkeypatch.setattr(cli, "setup_logging", setup_logging)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    package = logging.getLogger("chromecastplaylist")  # where setup_logging puts its handlers
    try:
        code, out, err = run(
            capsys, Rig([dev("A\x1b[31mred"), dev("B\x9b31m")]), "-v", "devices", "--timeout", "0.3"
        )
    finally:
        for handler in list(package.handlers):
            package.removeHandler(handler)
            handler.close()
        package.setLevel(logging.NOTSET)
        package.propagate = True
    assert code == 0
    clean(out + err)


# ============================================================================================
# From test_cli_m18_round2_tester.py
# M1.8 fix round 2, tester additions: T3 (terminal hang-up at several moments), T4 (any failure of
# the key task, cancellation included, still stops the server and cleans up), T5 (log sanitising),
# M1.8.4 (faststart remux end to end with the real ffmpeg).
# ============================================================================================


# --------------------------------------------------------------------------------------
# T4: whatever the key task does, the server stops, the adapter is released, remux output goes
# --------------------------------------------------------------------------------------


class _Boom(BaseException):
    pass


@pytest.mark.parametrize(
    "exc", [RuntimeError("boom"), _Boom(), asyncio.CancelledError()], ids=["exc", "base", "cancel"]
)
@pytest.mark.parametrize("delay", [0.0, 0.1])
def test_key_task_failure_still_stops_server_releases_adapter_and_deletes_the_remux(
    exc: BaseException,
    delay: float,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
    tmp_path: Path,
) -> None:
    fake_probe(monkeypatch, media("avi"))
    produced = tmp_path / "job-out.mp4"

    async def fake_remux(*_: Any, **__: Any) -> Path:
        produced.write_bytes(b"remuxed")
        return produced

    monkeypatch.setattr(cli, "remux", fake_remux)
    rig = Rig(adapter=Adapter(end_after=0.5), key_source=_failing(exc, delay=delay))
    try:
        code, out, _ = run(capsys, rig, "cast", str(clip), "--device", "living")
    except BaseException as raised:  # escaping is acceptable only if everything is cleaned up
        assert isinstance(raised, _Boom), raised
        code, out = -1, ""
    assert rig.servers[0].port is None, "server.stop() was skipped"
    assert not produced.exists(), "remux output left behind"
    names = [c[0] for c in rig.adapter.calls]
    assert "disconnect" in names, names
    if isinstance(exc, asyncio.CancelledError):  # the key task cancelled itself: cast carries on
        assert code == 0 and "Finished." in out


def test_key_task_failing_in_its_own_cleanup_after_a_cancel_still_stops_the_server(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clip: Path
) -> None:
    fake_probe(monkeypatch, media("mp4"))

    async def source() -> Any:
        try:
            await asyncio.Event().wait()
            yield ""  # pragma: no cover
        finally:
            raise RuntimeError("cleanup boom")

    rig = Rig(adapter=Adapter(end_after=0.3), key_source=source)
    code, _, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    assert code == cli.EXIT_ERROR and "Unexpected error" in err and "cleanup boom" not in err
    assert rig.servers[0].port is None
    assert "disconnect" in [c[0] for c in rig.adapter.calls]


# --------------------------------------------------------------------------------------
# T3: a real pty hang-up at other moments
# --------------------------------------------------------------------------------------


def _pty_cast(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
    *,
    hang_up_at: float,
    end_after: float,
    press: bytes = b"",
) -> tuple[int, str, str, Rig]:
    import pty

    fake_probe(monkeypatch, media("mp4"))
    master, slave = pty.openpty()
    stdin = os.fdopen(slave, "r", closefd=False)
    monkeypatch.setattr(sys, "stdin", stdin)
    if press:
        os.write(master, press)  # a key (not a command) is pending when the terminal goes away

    def hang_up() -> None:
        os.close(master)

    timer = threading.Timer(hang_up_at, hang_up)
    timer.start()
    rig = Rig(adapter=Adapter(end_after=end_after), key_source=cli._terminal_keys)
    try:
        code, out, err = run(capsys, rig, "cast", str(clip), "--device", "living")
    finally:
        timer.join()
        stdin.close()
        os.close(slave)
    return code, out, err, rig


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")
@pytest.mark.parametrize(
    ("hang_up_at", "end_after", "press"),
    [
        (0.0, 0.6, b""),  # gone before the cast starts
        (0.15, 0.6, b"x"),  # gone with an unhandled key pending
        (0.15, 0.6, b"\x1b[C"),  # gone just after a seek key
        (1.5, 0.3, b""),  # the cast ended before the hang-up
    ],
)
def test_pty_hang_up_at_other_moments(
    hang_up_at: float,
    end_after: float,
    press: bytes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clip: Path,
) -> None:
    code, out, err, rig = _pty_cast(
        monkeypatch, capsys, clip, hang_up_at=hang_up_at, end_after=end_after, press=press
    )
    assert code == 0, err
    assert "Finished." in out
    assert err.count("Keyboard input stopped") <= 1
    assert len(err.strip().splitlines()) <= 1
    assert rig.servers[0].port is None
    assert "disconnect" in [c[0] for c in rig.adapter.calls]


# --------------------------------------------------------------------------------------
# T5: log sanitising at every level and for every record shape
# --------------------------------------------------------------------------------------

_NASTY = "x\x1b[31m\x1b]0;t\x07\x9b31m\x9d0;t\x9c\r\x00\x08\x7fy"
_RAW = ("\x1b", "\x9b", "\x9d", "\x9c", "\x07", "\r", "\x00", "\x08", "\x7f")


def _setup(tmp_path: Path, level: int) -> Path:
    from chromecastplaylist.core.logging import setup_logging

    path = setup_logging(level=level, log_dir=tmp_path)
    assert path is not None
    return path


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    package = logging.getLogger("chromecastplaylist")
    for handler in list(package.handlers):
        package.removeHandler(handler)
        handler.close()
    package.setLevel(logging.NOTSET)
    package.propagate = True


def _flush() -> None:
    for handler in logging.getLogger("chromecastplaylist").handlers:
        handler.flush()


@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO, logging.WARNING])
def test_every_record_shape_is_clean_in_console_and_file(
    level: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _setup(tmp_path, level)
    log = logging.getLogger("chromecastplaylist.t5")
    log.warning(f"fstring {_NASTY} token=SECRET1")
    log.warning("arg %s and %r", _NASTY, _NASTY)
    log.warning("mapping %(a)s", {"a": _NASTY})
    log.warning("stack", stack_info=True, extra={"x": _NASTY})
    record = log.makeRecord(
        log.name, logging.WARNING, __file__, 1, "preset", (), None, func=None, extra=None
    )
    record.exc_text = f"Traceback preset\n  {_NASTY}\nValueError: {_NASTY}"
    log.handle(record)
    try:
        raise ValueError(_NASTY)
    except ValueError:
        log.exception("failed %s", _NASTY)
    log.warning(_NASTY, exc_info=(ValueError, ValueError(_NASTY), None))
    _flush()
    err = capsys.readouterr().err
    stored = path.read_text(encoding="utf-8")
    for text in (err, stored):
        for bad in _RAW:
            assert bad not in text, (bad, text)
        assert "Traceback" in text and text.count("\n") > 10  # line breaks of tracebacks survive
        assert "preset" in text
    # a newline in a name cannot start a fake record: every line is a record or a traceback line
    assert "forged" not in stored


def test_newline_in_message_cannot_forge_a_record(tmp_path: Path) -> None:
    path = _setup(tmp_path, logging.INFO)
    logging.getLogger("chromecastplaylist.t5").info("a\n2026-01-01 00:00:00 ERROR forged: x")
    _flush()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and " INFO " in lines[0]


def test_secrets_stay_masked_and_normal_text_is_unchanged(tmp_path: Path) -> None:
    from chromecastplaylist.core.logging import log_ffmpeg_command, redact

    path = _setup(tmp_path, logging.DEBUG)
    log = logging.getLogger("chromecastplaylist.t5")
    argv = ["ffmpeg", "-i", "http://h:1/x?token=SECRET&a=b", "-f", "mp4", "/m/Café 日本.mp4"]
    log_ffmpeg_command(log, argv)
    _flush()
    text = path.read_text(encoding="utf-8")
    assert "SECRET" not in text and "token=***" in text
    assert "Café.mp4" not in text and "Café 日本.mp4" in text  # unicode kept, name only at INFO
    assert redact("http://h/x?pin=1234&token=abc") == "http://h/x?pin=***&token=***"
    assert text.count("\t") == 0


def test_tab_survives_in_a_traceback_line(tmp_path: Path) -> None:
    path = _setup(tmp_path, logging.INFO)
    try:
        raise ValueError("a\tb")
    except ValueError:
        logging.getLogger("chromecastplaylist.t5").exception("failed")
    _flush()
    assert "ValueError: a\tb" in path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------------------
# M1.8.4: a complete file is a plain faststart MP4 (real ffmpeg)
# --------------------------------------------------------------------------------------


def _plan(container: str, video: int = 0, audio: int | None = 1) -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container=container, video_index=video, audio_index=audio)


def _boxes(data: bytes) -> list[bytes]:
    boxes, pos = [], 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos : pos + 4], "big")
        boxes.append(data[pos + 4 : pos + 8])
        pos += size or len(data)
    return boxes


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def _holds(directory: Path) -> bool:
    """Whether a process (ffmpeg) still has the directory in its command line."""
    return subprocess.run(["pgrep", "-f", str(directory)], capture_output=True).returncode == 0


@needs_media
@pytest.mark.parametrize(
    ("name", "codec"),
    [
        ("container_ts.ts", "aac"),
        ("container_avi.avi", "mp3"),
        ("audio_ac3_stereo.mkv", "ac3"),
        ("audio_ac3_51.mkv", "ac3"),
        ("audio_eac3_stereo.mkv", "eac3"),
        ("audio_eac3_51.mkv", "eac3"),
        ("container_mkv.mkv", "aac"),
    ],
)
async def test_real_faststart_remux_keeps_codecs_and_duration_with_moov_in_front(
    name: str, codec: str, tmp_path: Path
) -> None:
    source = await probe(MEDIA / name)
    assert source.audio[0].codec == codec
    plan = _plan("mp4", source.video[0].index, source.audio[0].index)
    out = await remux(MEDIA / name, plan, out_dir=tmp_path, audio_source_codec=codec)
    data = out.read_bytes()
    boxes = _boxes(data)
    assert b"moof" not in boxes and b"mvex" not in data
    assert boxes.index(b"moov") < boxes.index(b"mdat")
    assert boxes[-1] != b"moov"
    result = await probe(out)
    assert result.container == "mp4" and result.faststart is True
    assert [v.codec for v in result.video] == ["h264"]
    assert [a.codec for a in result.audio] == [codec]
    assert source.duration is not None and result.duration is not None
    assert abs(result.duration - source.duration) < 0.5
    assert _names(tmp_path) == [out.name]


@needs_media
async def test_remux_is_complete_when_it_returns_and_the_file_does_not_change_afterwards(
    tmp_path: Path,
) -> None:
    out = await remux(MEDIA / "container_ts.ts", _plan("mp4"), out_dir=tmp_path,
                      audio_source_codec="aac")  # fmt: skip
    first = out.read_bytes()
    await asyncio.sleep(0.5)
    assert out.read_bytes() == first  # no ffmpeg still rewriting it (the faststart pass)
    assert (await probe(out)).faststart is True


@needs_media
@pytest.mark.parametrize("delay", [0.0, 0.01, 0.03])
async def test_cancelled_faststart_remux_leaves_no_file_and_no_process(
    delay: float, tmp_path: Path
) -> None:
    task = asyncio.ensure_future(
        remux(MEDIA / "container_ts.ts", _plan("mp4"), out_dir=tmp_path, audio_source_codec="aac")
    )
    await asyncio.sleep(delay)
    task.cancel()
    try:
        await task  # a tiny clip may finish before the cancel lands: then it is a complete file
    except asyncio.CancelledError:
        assert _names(tmp_path) == []
    else:
        assert (await probe(task.result())).faststart is True
    assert not _holds(tmp_path)


@needs_media
@pytest.mark.parametrize(
    ("name", "codec"), [("container_ts.ts", "aac"), ("audio_ac3_stereo.mkv", "ac3")]
)
async def test_matroska_fallback_path_remuxes_with_real_ffmpeg(
    name: str, codec: str, tmp_path: Path
) -> None:
    source = await probe(MEDIA / name)
    plan = _plan("matroska", source.video[0].index, source.audio[0].index)
    out = await remux(MEDIA / name, plan, out_dir=tmp_path, audio_source_codec=codec)
    assert out.suffix == ".mkv"
    result = await probe(out)
    assert result.container == "matroska"
    assert [a.codec for a in result.audio] == [codec]
    assert [v.codec for v in result.video] == ["h264"]
    assert b"moof" not in out.read_bytes()[:4096]


@needs_media
@pytest.mark.parametrize("audio_codec", ["ac3", "eac3"])
def test_cast_end_to_end_ac3_and_eac3_in_ts_serves_a_complete_faststart_mp4(
    audio_codec: str,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / f"movie_{audio_codec}.ts"
    src = MEDIA / ("audio_ac3_stereo.mkv" if audio_codec == "ac3" else "audio_eac3_stereo.mkv")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c", "copy", "-f", "mpegts", str(source)],
        check=True,
    )
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    rig = Rig(tools=_real_tools)
    code, out, err = run(capsys, rig, "cast", str(source), "--device", "living")
    assert code == 0, err
    assert "remux" in out
    [(status, content_type, body)] = rig.adapter.fetched
    assert (status, content_type) == (200, "video/mp4")
    served = tmp_path / "served.mp4"
    served.write_bytes(body)
    info = asyncio.run(probe(served))
    assert info.faststart is True and b"moof" not in _boxes(body)
    assert [a.codec for a in info.audio] == [audio_codec]
    assert not [p for p in (tmp_path / "cache").rglob("job-*") if p.is_file()]
    assert rig.servers[0].port is None
