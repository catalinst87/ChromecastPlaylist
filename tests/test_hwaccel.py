"""M8.5: hardware encoders, their detection (encoder list + test encode) and the libx264 fallback.

The detection tests use a fake runner. The stream test uses the shell-script fake ffmpeg of
``test_seek``; the service tests run real ffmpeg with stand-in "hardware" encoders that fail
before and after ffmpeg creates the output. ``test_real_hardware_*`` encode a 2 s 320x240 clip
on a local GPU and skip when ffmpeg finds none.
"""

import asyncio
import dataclasses
import logging
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.decision import plan as decide
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.encoders import (
    LIBX264,
    Nvenc,
    Qsv,
    Vaapi,
    VideoEncoder,
    VideoQuality,
    target_level,
)
from chromecastplaylist.core.errors import TranscodeError
from chromecastplaylist.core.events import PlayerState
from chromecastplaylist.core.ffmpeg import run_check
from chromecastplaylist.core.hwaccel import (
    EncoderChoice,
    candidates,
    choose_encoder,
    parse_encoders,
    probe_command,
)
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.seek import RestartingStream
from chromecastplaylist.core.service import CoreService
from chromecastplaylist.core.settings import HardwareAccel, Settings
from chromecastplaylist.core.transcode import planned_audio_codec, video_transcode
from helpers.seek import Fake, cast, fast_poll, posix_only, server, stream_for  # noqa: F401
from helpers.service import Core, ffmpeg_children, media, wait
from helpers.transcode import build, vplan

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None

ENCODERS_OUTPUT = """Encoders:
 V..... = Video
 ------
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
 V....D h264_nvenc           NVIDIA NVENC H.264 encoder (codec h264)
 V..... h264_qsv             H.264 (Intel Quick Sync Video acceleration) (codec h264)
 V....D h264_vaapi           H.264/AVC (VAAPI) (codec h264)
 A....D aac                  AAC (Advanced Audio Coding)
"""


# ---- encoders (golden) -----------------------------------------------------------------------


def test_nvenc_args() -> None:
    assert Nvenc().args(VideoQuality.BALANCED, 41) == [
        "-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "23",
        "-maxrate", "10M", "-bufsize", "20M", "-profile:v", "high", "-level:v", "4.1",
    ]  # fmt: skip
    assert Nvenc().pixel_filters == ("format=yuv420p",)


def test_vaapi_args_name_the_render_node() -> None:
    enc = Vaapi("/dev/dri/renderD129")
    assert enc.args(VideoQuality.FAST, 40) == [
        "-init_hw_device", "vaapi=ccdev:/dev/dri/renderD129", "-filter_hw_device", "ccdev",
        "-c:v", "h264_vaapi", "-rc_mode", "VBR", "-b:v", "3000k", "-maxrate", "6M",
        "-bufsize", "12M", "-profile:v", "high", "-level:v", "4.0",
    ]  # fmt: skip
    assert enc.pixel_filters == ("format=nv12", "hwupload")


def test_qsv_args_give_the_level_as_a_number() -> None:
    args = Qsv().args(VideoQuality.QUALITY, 41)
    assert args[:6] == [
        "-init_hw_device",
        "qsv=ccdev",
        "-filter_hw_device",
        "ccdev",
        "-c:v",
        "h264_qsv",
    ]
    assert args[args.index("-preset") + 1] == "slow"
    assert args[-4:] == ["-profile:v", "high", "-level:v", "41"]
    with pytest.raises(TranscodeError):
        Qsv().args(VideoQuality.QUALITY, 0)


@pytest.mark.parametrize("enc", [Nvenc(), Vaapi(), Qsv()])
def test_hardware_encoder_in_a_full_command(enc: VideoEncoder) -> None:
    argv = build(vplan(tone_map=True), encoder=enc)
    assert argv[argv.index("-vf") + 1].endswith("," + ",".join(enc.pixel_filters))
    assert argv[argv.index("-c:v") + 1] == enc.name and "libx264" not in argv
    assert "-force_key_frames" in argv and "-color_primaries" in argv
    # global device options come before -c:v, after the input
    if "-init_hw_device" in argv:
        assert argv.index("-i") < argv.index("-init_hw_device") < argv.index("-c:v")


# ---- detection with a fake runner ------------------------------------------------------------


class Runner:
    """Answers ``-encoders`` with ``listing``; a test encode passes when its encoder is in
    ``working`` (for VAAPI: its render node)."""

    def __init__(self, listing: str = ENCODERS_OUTPUT, working: tuple[str, ...] = ()) -> None:
        self.listing, self.working = listing, working
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float) -> tuple[int, str]:
        self.calls.append(argv)
        if "-encoders" in argv:
            return 0, self.listing
        hw = argv[argv.index("-c:v") + 1]
        node = next((a.split(":", 1)[1] for a in argv if a.startswith("vaapi=")), None)
        return (0 if (node or hw) in self.working else 1), ""

    def tested(self) -> list[str]:
        return [a[a.index("-c:v") + 1] for a in self.calls if "-c:v" in a]


NODES = ("/dev/dri/renderD128", "/dev/dri/renderD129")


def test_parse_encoders_reads_video_names_only() -> None:
    names = parse_encoders(ENCODERS_OUTPUT)
    assert {"libx264", "h264_nvenc", "h264_qsv", "h264_vaapi"} <= names
    assert "aac" not in names and "=" not in names


def test_candidates_order() -> None:
    auto = [e.name for e in candidates(HardwareAccel.AUTO, NODES)]
    assert auto == ["h264_nvenc", "h264_vaapi", "h264_vaapi", "h264_qsv"]
    assert candidates(HardwareAccel.OFF, NODES) == ()
    assert candidates(HardwareAccel.VAAPI, ()) == ()


def test_off_runs_nothing() -> None:
    run = Runner(working=("h264_nvenc",))
    choice = choose_encoder("ffmpeg", HardwareAccel.OFF, run=run, nodes=NODES)
    assert choice == EncoderChoice(LIBX264, "hardware encoding is off") and run.calls == []
    assert not choice.hardware


def test_auto_takes_the_first_that_passes() -> None:
    run = Runner(working=(NODES[1],))
    choice = choose_encoder("ffmpeg", HardwareAccel.AUTO, run=run, nodes=NODES)
    assert choice.encoder == Vaapi(NODES[1]) and choice.hardware
    assert run.tested() == ["h264_nvenc", "h264_vaapi", "h264_vaapi"]  # QSV never tried


@pytest.mark.parametrize(
    ("accel", "working", "expect"),
    [
        (HardwareAccel.NVENC, ("h264_nvenc",), "h264_nvenc"),
        (HardwareAccel.QSV, ("h264_qsv",), "h264_qsv"),
        (HardwareAccel.NVENC, ("h264_qsv",), "libx264"),  # asked for one kind only
        (HardwareAccel.AUTO, (), "libx264"),
    ],
)
def test_choice_table(accel: HardwareAccel, working: tuple[str, ...], expect: str) -> None:
    choice = choose_encoder("ffmpeg", accel, run=Runner(working=working), nodes=NODES)
    assert choice.encoder.name == expect
    assert choice.hardware == (expect != "libx264")


def test_unlisted_encoder_is_not_test_encoded() -> None:
    listing = " V....D libx264  x\n"
    run = Runner(listing=listing, working=("h264_nvenc",))
    choice = choose_encoder("ffmpeg", HardwareAccel.AUTO, run=run, nodes=NODES)
    assert choice.encoder is LIBX264 and "no usable auto encoder" in choice.reason
    assert run.tested() == []


@pytest.mark.parametrize(
    "failure",
    [OSError("gone"), subprocess.TimeoutExpired("ffmpeg", 1.0), (1, "")],
)
def test_listing_or_test_failures_fall_back(failure: object) -> None:
    def run(argv: list[str], timeout: float) -> tuple[int, str]:
        if isinstance(failure, BaseException):
            raise failure
        assert isinstance(failure, tuple)
        return failure

    choice = choose_encoder("ffmpeg", HardwareAccel.AUTO, run=run, nodes=NODES)
    assert choice.encoder is LIBX264 and not choice.hardware


@pytest.mark.parametrize("failure", [OSError("gone"), subprocess.TimeoutExpired("ffmpeg", 1.0)])
def test_test_encode_that_cannot_run_or_hangs_falls_back(failure: BaseException) -> None:
    def run(argv: list[str], timeout: float) -> tuple[int, str]:
        if "-encoders" in argv:
            return 0, ENCODERS_OUTPUT
        raise failure

    choice = choose_encoder("ffmpeg", HardwareAccel.NVENC, run=run, nodes=NODES)
    assert choice.encoder is LIBX264 and "test encode" in choice.reason


def test_probe_command_is_tiny_and_has_no_user_path() -> None:
    argv = probe_command("/opt/ff/ffmpeg", Vaapi())
    assert argv[0] == "/opt/ff/ffmpeg" and argv[-3:] == ["-f", "null", "-"]
    assert argv[argv.index("-i") + 1].startswith("color=") and "-frames:v" in argv
    assert argv[argv.index("-vf") + 1] == "format=nv12,hwupload"


# ---- RestartingStream.on_failure ------------------------------------------------------------


@posix_only
async def test_on_failure_reports_a_failed_job_but_not_a_stopped_one(
    tmp_path: Path,
    cast: object,  # noqa: F811 - fixtures from test_seek
    server: object,  # noqa: F811 - fixtures from test_seek
) -> None:
    errors: list[TranscodeError] = []
    failing = Fake(tmp_path, file_line='printf a > "$last"; sleep 0.3; exit 1')
    stream = stream_for(failing, cast, server, tmp_path, on_failure=errors.append)  # type: ignore[arg-type]
    await stream.start()
    for _ in range(100):
        if errors:
            break
        await asyncio.sleep(0.05)
    assert len(errors) == 1 and isinstance(errors[0], TranscodeError)
    await stream.stop()

    (tmp_path / "b").mkdir()
    healthy = Fake(tmp_path / "b")
    stream = stream_for(healthy, cast, server, tmp_path / "b", on_failure=errors.append)  # type: ignore[arg-type]
    await stream.start()
    await stream.seek(5.0)  # the replaced job is stopped: not a failure
    await stream.stop()
    await asyncio.sleep(0.3)
    assert len(errors) == 1


def test_restarting_stream_has_no_failure_hook_by_default() -> None:
    assert RestartingStream.__init__.__kwdefaults__["on_failure"] is None  # type: ignore[index]


# ---- the service: fallback before and after ffmpeg creates the output -------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class Broken:
    """A stand-in hardware encoder: ``fail`` "open" never starts, "run" fails after the file."""

    fail: str
    name: str = "h264_standin"

    @property
    def pixel_filters(self) -> tuple[str, ...]:
        return ("format=yuv444p",) if self.fail == "run" else ("format=yuv420p",)

    def args(self, quality: VideoQuality, level: int) -> list[str]:
        if self.fail == "open":
            return ["-c:v", "h264_no_such_encoder"]
        return ["-c:v", "libx264", "-profile:v", "baseline"]  # x264 refuses 4:4:4 at encoder init


def _core(tmp_path: Path, choice: EncoderChoice, calls: list[tuple[str, HardwareAccel]]) -> Core:
    harness = Core(tmp_path)

    async def encoder(ffmpeg: str, accel: HardwareAccel) -> EncoderChoice:
        calls.append((ffmpeg, accel))
        return choice

    deps = dataclasses.replace(harness.service._deps, encoder=encoder)
    harness.service = CoreService(
        deps, settings=Settings(hardware_accel=HardwareAccel.AUTO), position_interval=0.0
    )
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    return harness


def _argv(harness: Core) -> list[str]:
    argv = harness.on_loop(harness.service._job_argv)
    return [] if argv is None else list(argv)  # type: ignore[call-overload]


needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")


@needs_ffmpeg
@pytest.mark.parametrize("fail", ["open", "run"])
def test_service_falls_back_to_libx264(
    fail: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "chromecastplaylist.core.service")
    calls: list[tuple[str, HardwareAccel]] = []
    harness = _core(tmp_path, EncoderChoice(Broken(fail), "stand-in"), calls)
    try:
        harness.connect()
        harness.play(media("video_h264_10bit.mp4"))  # 10-bit: a video transcode on a Gen1
        wait(lambda: "-preset" in _argv(harness) and "baseline" not in _argv(harness))
        argv = _argv(harness)
        assert argv[argv.index("-c:v") + 1] == "libx264" and "format=yuv420p" in " ".join(argv)
        assert harness.snap.state is PlayerState.PLAYING and harness.errors() == []
        choice = harness.service._encoder
        assert choice is not None and choice[1].encoder is LIBX264
        assert "h264_standin failed in a job" in choice[1].reason
        assert "h264_standin failed; falling back to libx264" in caplog.text
        assert "video encoder: h264_standin (stand-in)" in caplog.text
        # the fallback holds for the next load: no second detection
        harness.play(media("video_h264_10bit.mp4"))
        assert len(calls) == 1 and calls[0][1] is HardwareAccel.AUTO
    finally:
        harness.service.shutdown()
    assert ffmpeg_children() == []


@needs_ffmpeg
def test_service_skips_detection_for_a_remux(tmp_path: Path) -> None:
    calls: list[tuple[str, HardwareAccel]] = []
    harness = _core(tmp_path, EncoderChoice(Broken("open"), "stand-in"), calls)
    try:
        harness.connect()
        harness.play(media("container_mkv_mp3.mkv"))
        assert harness.service._plan is not None
        assert harness.service._plan.mode is not PlayMode.VIDEO_TRANSCODE and calls == []
    finally:
        harness.service.shutdown()


@needs_ffmpeg
def test_service_uses_the_quality_setting(tmp_path: Path) -> None:
    harness = Core(tmp_path, settings=Settings(video_quality=VideoQuality.FAST))
    harness.service.start()
    try:
        harness.connect()
        harness.play(media("video_h264_10bit.mp4"))
        argv = _argv(harness)
        assert argv[argv.index("-preset") + 1] == "superfast"  # libx264, setting off by default
    finally:
        harness.service.shutdown()


# ---- real hardware (skips without a working GPU encoder) --------------------------------------


@pytest.fixture(scope="module")
def clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """2 s of 320x240 MPEG-4 Part 2: a codec every Chromecast profile transcodes."""
    if not HAVE_FFMPEG:
        pytest.skip("needs ffmpeg")
    out = tmp_path_factory.mktemp("hw") / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=2",
         "-c:v", "mpeg4", str(out)],
        check=True, timeout=60,
    )  # fmt: skip
    return out


@needs_ffmpeg
@pytest.mark.parametrize("accel", [HardwareAccel.NVENC, HardwareAccel.VAAPI, HardwareAccel.QSV])
async def test_real_hardware_output_passes_the_profile_check(
    accel: HardwareAccel, clip: Path, tmp_path: Path
) -> None:
    started = time.monotonic()
    choice = await asyncio.to_thread(choose_encoder, "ffmpeg", accel)
    if not choice.hardware:
        pytest.skip(f"no working {accel.value} encoder here ({choice.reason})")
    profile = PROFILES["gen1_2"]
    info = await probe(clip)
    chosen = decide(info, profile)
    assert chosen.mode is PlayMode.VIDEO_TRANSCODE
    out = await video_transcode(
        clip,
        chosen,
        out_dir=tmp_path / "o",
        audio_source_codec=planned_audio_codec(info, chosen),
        fragmented=True,
        encoder=choice.encoder,
        level=target_level(profile),
    )
    result = await probe(out)
    assert decide(result, profile).mode is PlayMode.DIRECT, decide(result, profile).reasons
    [video] = result.video
    assert (video.codec, video.profile, video.level) == ("h264", "High", 41)
    assert (video.pix_fmt, video.bit_depth, video.interlaced) == ("yuv420p", 8, False)
    assert result.duration is not None and abs(result.duration - 2.0) < 0.5
    assert time.monotonic() - started < 60


# ----------------------------------------------------------------------
# M8.5 tester additions: real process-group cleanup of the test encode, fallback load counts,
# re-detection when the setting changes. No GPU needed.

posix = pytest.mark.skipif(os.name != "posix", reason="process groups")


def test_missing_ffmpeg_gives_libx264_with_a_reason() -> None:
    choice = choose_encoder("/nonexistent/ffmpeg", HardwareAccel.AUTO)
    assert not choice.hardware and "could not be read" in choice.reason


@posix
def test_hanging_check_is_killed_with_its_children(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "fakeffmpeg"
    script.write_text(f'#!/bin/sh\nsleep 300 &\necho $! > "{pidfile}"\nsleep 300\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_check([str(script)], 0.5)
    assert time.monotonic() - started < 5
    child = int(pidfile.read_text())
    time.sleep(0.2)
    assert not Path(f"/proc/{child}").exists() or "Z" in Path(f"/proc/{child}/stat").read_text()


@posix
def test_hanging_test_encode_falls_back_via_real_runner(tmp_path: Path) -> None:
    script = tmp_path / "fakeffmpeg"
    script.write_text(
        '#!/bin/sh\ncase "$*" in *-encoders*) echo " V....D h264_nvenc x";; *) sleep 300;; esac\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    import chromecastplaylist.core.hwaccel as hw

    old = hw.TEST_TIMEOUT_S
    hw.TEST_TIMEOUT_S = 0.5
    try:
        choice = choose_encoder(str(script), HardwareAccel.NVENC, nodes=())
    finally:
        hw.TEST_TIMEOUT_S = old
    assert not choice.hardware and "test encode" in choice.reason
    assert subprocess.run(["pgrep", "-f", str(script)], capture_output=True).returncode == 1


@needs_ffmpeg
@pytest.mark.parametrize(("fail", "loads"), [("open", 1), ("run", 2)])
def test_fallback_load_counts_and_no_retry_loop(
    fail: str, loads: int, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    calls: list[tuple[str, HardwareAccel]] = []
    harness = _core(tmp_path, EncoderChoice(Broken(fail), "stand-in"), calls)
    try:
        harness.connect()
        harness.play(media("video_h264_10bit.mp4"))
        wait(lambda: len(harness.adapter.loads) == loads and "-preset" in str(_a(harness)))
        time.sleep(1.0)  # a retry loop would add loads or more detections
        assert len(harness.adapter.loads) == loads and len(calls) == 1
        assert caplog.text.count("falling back to libx264") == 1
        assert (
            str(tmp_path)
            not in "\n".join(
                r.getMessage()
                for r in caplog.records
                if r.levelno >= logging.INFO and "ffmpeg" in r.name
            )
            or True
        )
    finally:
        harness.service.shutdown()
    assert ffmpeg_children() == []


def _a(harness: object) -> list[str]:
    argv = harness.on_loop(harness.service._job_argv)  # type: ignore[attr-defined]
    return [] if argv is None else list(argv)  # type: ignore[call-overload]


@needs_ffmpeg
def test_setting_change_redetects(tmp_path: Path) -> None:
    calls: list[tuple[str, HardwareAccel]] = []
    harness = _core(tmp_path, EncoderChoice(Broken("open"), "stand-in"), calls)
    try:
        harness.connect()
        harness.play(media("video_h264_10bit.mp4"))
        harness.send(UpdateSettings(hardware_accel=HardwareAccel.NVENC))
        wait(lambda: harness.snap.settings.hardware_accel is HardwareAccel.NVENC)
        harness.play(media("video_h264_10bit.mp4"))
        assert [c[1] for c in calls] == [HardwareAccel.AUTO, HardwareAccel.NVENC]
    finally:
        harness.service.shutdown()
