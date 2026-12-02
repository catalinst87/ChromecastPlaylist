"""M2.4: video transcode path (H.264 8-bit SDR), encoder abstraction, speed monitor."""

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from chromecastplaylist.core.decision import plan
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.encoders import (
    LIBX264,
    VideoQuality,
    level_text,
    target_level,
    video_filters,
)
from chromecastplaylist.core.errors import (
    InvalidDataError,
    MissingFilterError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.models import HdrFormat, PlayMode, PlayPlan
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.transcode import (
    OUTPUT_PREFIX,
    Progress,
    SpeedMonitor,
    TranscodeJob,
    classify_failure,
    output_suffix,
    planned_audio_codec,
    video_transcode,
)
from helpers.transcode import build, vplan

ROOT = Path(__file__).resolve().parent.parent
MEDIA = ROOT / "tests" / "media"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
COMMON = ["-hide_banner", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file"]
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", "10M",
        "-bufsize", "20M", "-profile:v", "high"]  # fmt: skip
KEYS = ["-force_key_frames", "expr:gte(t,n_forced*2)"]
TONE = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv"
)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="shell-script fake ffmpeg")
LOG = "chromecastplaylist.core.transcode"


# ---- command building (golden) ---------------------------------------------------------------


def test_golden_plain_reencode_copies_aac() -> None:
    assert build(vplan()) == [
        "ffmpeg", *COMMON, "-i", "/m/in.mkv", "-map", "0:0", "-map", "0:1",
        "-vf", "crop=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
        *X264, "-level:v", "4.1", *KEYS,
        "-c:a", "copy", "-bsf:a", "aac_adtstoasc",
        "-sn", "-movflags", "+faststart", "-f", "mp4", "/t/out.mp4",
    ]  # fmt: skip


def test_golden_full_chain_with_audio_reencode() -> None:
    p = vplan(
        max_width=1920, max_height=1080, max_fps=30.0, deinterlace=True, tone_map=True,
        audio_codec="aac", audio_channels=2,
    )  # fmt: skip
    assert build(p, level=51, quality=VideoQuality.QUALITY) == [
        "ffmpeg", *COMMON, "-i", "/m/in.mkv", "-map", "0:0", "-map", "0:1",
        "-vf",
        "bwdif=mode=send_frame:parity=auto:deint=all,fps=30,"
        "scale=w=1920:h=1080:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"{TONE},format=yuv420p",
        "-c:v", "libx264", "-preset", "fast", "-crf", "19", "-maxrate", "15M", "-bufsize", "30M",
        "-profile:v", "high", "-level:v", "5.1", *KEYS,
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "192k",
        "-sn", "-movflags", "+faststart", "-f", "mp4", "/t/out.mp4",
    ]  # fmt: skip


def test_video_only_plan_has_no_audio_args() -> None:
    argv = build(vplan(audio_index=None), audio_source_codec=None)
    assert "-c:a" not in argv and argv.count("-map") == 1


def test_fragmented_ac3_copy_delays_the_moov() -> None:
    argv = build(vplan(), audio_source_codec="ac3", fragmented=True)
    assert "frag_keyframe+empty_moov+default_base_moof+delay_moov" in argv
    assert "-bsf:a" not in argv


def test_matroska_output_has_no_movflags_and_no_adts_filter() -> None:
    argv = build(vplan(container="matroska"))
    assert "-movflags" not in argv and "-bsf:a" not in argv
    assert argv[-3:] == ["-f", "matroska", "/t/out.mp4"]


@pytest.mark.parametrize(
    ("kw", "chain"),
    [
        ({}, "crop=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"),
        ({"max_fps": 29.97}, "fps=29.97,crop=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"),
        ({"max_fps": 23.976}, "fps=23.976,crop=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"),
        (
            {"max_width": 1280},
            "scale=w=1280:h=ih:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            "format=yuv420p",
        ),
        ({"tone_map": True}, f"crop=trunc(iw/2)*2:trunc(ih/2)*2,{TONE},format=yuv420p"),
    ],
)
def test_filter_chain(kw: dict[str, object], chain: str) -> None:
    assert video_filters(vplan(**kw), LIBX264) == chain


@pytest.mark.parametrize(
    ("quality", "preset", "crf", "maxrate"),
    [
        (VideoQuality.FAST, "superfast", "23", "6M"),
        (VideoQuality.BALANCED, "veryfast", "21", "10M"),
        (VideoQuality.QUALITY, "fast", "19", "15M"),
    ],
)
def test_quality_presets(quality: VideoQuality, preset: str, crf: str, maxrate: str) -> None:
    args = LIBX264.args(quality, 41)
    assert args[args.index("-preset") + 1] == preset != "ultrafast"
    assert args[args.index("-crf") + 1] == crf
    assert args[args.index("-maxrate") + 1] == maxrate


@pytest.mark.parametrize(("level", "text"), [(40, "4.0"), (41, "4.1"), (42, "4.2"), (51, "5.1")])
def test_level_text(level: int, text: str) -> None:
    assert level_text(level) == text


def test_target_level_from_profile() -> None:
    assert target_level(PROFILES["gen1_2"]) == 41
    assert target_level(PROFILES["google_tv_4k"]) == 51
    assert target_level(PROFILES["audio_only"]) == 41  # no H.264 limit: the default


def test_a_plugged_in_encoder_supplies_its_filters_and_args() -> None:
    class Vaapi:
        name = "h264_vaapi"
        pixel_filters = ("format=nv12", "hwupload")

        def args(self, quality: VideoQuality, level: int) -> list[str]:
            return ["-c:v", self.name, "-qp", "22"]

    argv = build(vplan(), encoder=Vaapi())
    assert argv[argv.index("-vf") + 1].endswith(",format=nv12,hwupload")
    assert argv[argv.index("-c:v") + 1] == "h264_vaapi" and "libx264" not in argv


@pytest.mark.parametrize(
    "bad",
    [
        PlayPlan(PlayMode.REMUX, "mp4", 0, 1),
        PlayPlan(PlayMode.AUDIO_TRANSCODE, "mp4", 0, 1, audio_codec="aac"),
        vplan(container="webm"),
        vplan(container="avi"),
        vplan(video_codec="hevc"),
        vplan(burn_subtitle_index=2),
        vplan(audio_codec="opus"),
        vplan(audio_codec="aac", audio_channels=9),
    ],
)
def test_unsupported_plans_are_rejected(bad: PlayPlan) -> None:
    with pytest.raises(UnsupportedPlanError):
        build(bad)


def test_audio_copy_needs_the_source_codec_and_level_must_be_positive() -> None:
    with pytest.raises(UnsupportedPlanError):
        build(vplan(), audio_source_codec=None)
    with pytest.raises(UnsupportedPlanError):
        build(vplan(), level=0)


def test_output_suffix_accepts_video_plans_and_refuses_direct() -> None:
    assert output_suffix(vplan()) == ".mp4"
    assert output_suffix(vplan(container="matroska")) == ".mkv"
    with pytest.raises(UnsupportedPlanError):
        output_suffix(PlayPlan(PlayMode.DIRECT, "mp4", 0, 1))


def test_missing_filter_has_its_own_error() -> None:
    """M11.4: a missing filter (``zscale`` without libzimg) is not an encoder, nor generic."""
    error = classify_failure(["[AVFilterGraph @ 0x1] No such filter: 'zscale'"])
    assert type(error) is MissingFilterError
    assert error.code == "transcode_filter_missing"
    assert "zscale" not in str(error)


def test_cli_message_for_a_missing_filter_names_no_ffmpeg_text() -> None:
    from chromecastplaylist.core.errors import user_text

    text = user_text(MissingFilterError.code)
    assert "lacks a filter" in text
    assert "No such filter" not in text and "zscale" not in text


# ---- speed monitor (M2.4.4) ------------------------------------------------------------------


def _speeds(caplog: pytest.LogCaptureFixture, blocks: list[Progress]) -> SpeedMonitor:
    monitor = SpeedMonitor()
    with caplog.at_level(logging.DEBUG, logger=LOG):
        for block in blocks:
            monitor(block)
    return monitor


def _levels(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_slow_job_warns_once_after_warmup(caplog: pytest.LogCaptureFixture) -> None:
    monitor = _speeds(
        caplog,
        [
            Progress(out_time_us=500_000, speed=0.3),  # warm-up: not judged
            Progress(out_time_us=2_000_000, speed=0.8),
            Progress(out_time_us=4_000_000, speed=0.7),
            Progress(out_time_us=6_000_000, speed=0.9, done=True),
        ],
    )
    assert monitor.slow
    assert _levels(caplog, logging.WARNING) == [
        "transcode is slower than realtime (0.80x): playback may stall"
    ]
    assert "transcode finished at 0.90x" in _levels(caplog, logging.INFO)
    assert len(_levels(caplog, logging.DEBUG)) == 4


def test_fast_job_logs_info(caplog: pytest.LogCaptureFixture) -> None:
    monitor = _speeds(caplog, [Progress(out_time_us=3_000_000, speed=1.0)])
    assert not monitor.slow and monitor.judged
    assert _levels(caplog, logging.INFO) == ["transcode speed 1.00x"]
    assert not _levels(caplog, logging.WARNING)


def test_short_job_is_judged_at_the_end(caplog: pytest.LogCaptureFixture) -> None:
    monitor = _speeds(caplog, [Progress(out_time_us=900_000, speed=0.5, done=True)])
    assert monitor.slow and len(_levels(caplog, logging.WARNING)) == 1


def test_unknown_speed_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    monitor = _speeds(caplog, [Progress(out_time_us=None, speed=None, done=True)])
    assert not monitor.judged and not caplog.records


# ---- runner (fake ffmpeg) --------------------------------------------------------------------


def fake_ffmpeg(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake-ffmpeg"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


@posix_only
async def test_runner_returns_the_file_and_warns_when_slow(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        'for a; do last="$a"; done; echo data > "$last"\n'
        "printf 'out_time_us=3000000\\nspeed=0.42x\\nprogress=continue\\n'\n"
        "printf 'out_time_us=6000000\\nspeed=0.5x\\nprogress=end\\n'",
    )
    with caplog.at_level(logging.INFO, logger=LOG):
        out = await video_transcode(
            Path("/secret/dir/in.mkv"),
            vplan(),
            ffmpeg=fake,
            out_dir=tmp_path / "o",
            audio_source_codec="aac",
        )
    assert out.parent == tmp_path / "o" and out.name.startswith(OUTPUT_PREFIX)
    assert out.read_text() == "data\n"
    assert _levels(caplog, logging.WARNING) == [
        "transcode is slower than realtime (0.42x): playback may stall"
    ]
    info = _levels(caplog, logging.INFO)
    assert any("video_transcode plan" in m for m in info)
    assert any("in.mkv" in m for m in info) and not any("/secret/dir" in m for m in info)


async def test_runner_bad_plan_touches_nothing(tmp_path: Path) -> None:
    out_dir = tmp_path / "o"
    for bad, codec in ((vplan(container="webm"), "aac"), (vplan(), None)):
        with pytest.raises(UnsupportedPlanError):
            await video_transcode(Path("/m/in.mkv"), bad, out_dir=out_dir, audio_source_codec=codec)
    assert not out_dir.exists()


def _read_pid(pidfile: Path, timeout: float = 5.0) -> int:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        time.sleep(0.02)
    raise AssertionError("fake ffmpeg did not start")


def _gone(pid: int, timeout: float = 5.0) -> bool:
    """True once ``pid`` is gone or a zombie (Linux /proc; elsewhere ``os.kill(pid, 0)``)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return True
        time.sleep(0.05)
    return False


@posix_only
async def test_cancel_kills_ffmpeg_and_leaves_nothing(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    fake = fake_ffmpeg(tmp_path, f'echo $$ > "{pidfile}"; exec sleep 300')
    out_dir = tmp_path / "o"
    task = asyncio.create_task(
        video_transcode(
            Path("/m/in.mkv"), vplan(), ffmpeg=fake, out_dir=out_dir, audio_source_codec="aac"
        )
    )
    pid = await asyncio.to_thread(_read_pid, pidfile)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(_gone, pid)
    assert list(out_dir.iterdir()) == []


# ---- integration: real ffmpeg (Done when) ----------------------------------------------------


def _ffprobe_video(path: Path) -> dict[str, object]:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=60,
    )  # fmt: skip
    stream: dict[str, object] = json.loads(result.stdout)["streams"][0]
    return stream


SOURCES = [
    "video_hevc_8bit.mp4",
    "video_hevc_10bit.mp4",
    "video_h264_10bit.mp4",
    "video_vp9.webm",
    "video_av1.mp4",
    "video_mpeg2.mpg",
    "video_h264_interlaced.mp4",
    "video_hdr10.mkv",
]


def _need(name: str) -> Path:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip(f"{name} not generated (scripts/make_fixtures.py)")
    return src


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("name", SOURCES)
async def test_real_transcode_is_accepted_by_gen2(name: str, tmp_path: Path) -> None:
    src = _need(name)
    profile = PROFILES["gen1_2"]
    info = await probe(src)
    chosen = plan(info, profile)
    assert chosen.mode is PlayMode.VIDEO_TRANSCODE
    out = await video_transcode(
        src,
        chosen,
        out_dir=tmp_path / "o",
        audio_source_codec=planned_audio_codec(info, chosen),
        level=target_level(profile),
    )
    result = await probe(out)
    again = plan(result, profile)
    assert again.mode is PlayMode.DIRECT, again.reasons
    [video] = result.video
    assert (video.codec, video.profile, video.level) == ("h264", "High", 41)
    assert (video.pix_fmt, video.bit_depth, video.interlaced) == ("yuv420p", 8, False)
    assert video.hdr is HdrFormat.NONE
    assert (video.width, video.height) == (info.video[0].width, info.video[0].height)
    assert result.duration is not None and info.duration is not None
    assert abs(result.duration - info.duration) < 0.5
    if chosen.tone_map:
        raw = await asyncio.to_thread(_ffprobe_video, out)
        assert (raw["color_transfer"], raw["color_primaries"]) == ("bt709", "bt709")


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize(
    ("box", "fps", "expect"),
    [((320, 240), 12.0, 12.0), ((301, 301), None, 24.0), ((640, 200), None, 24.0)],
)
async def test_real_scale_fits_the_box(
    box: tuple[int, int], fps: float | None, expect: float, tmp_path: Path
) -> None:
    src = _need("video_h264_8bit_l41.mp4")
    chosen = vplan(max_width=box[0], max_height=box[1], max_fps=fps)
    out = await video_transcode(src, chosen, out_dir=tmp_path, audio_source_codec="aac")
    [video] = (await probe(out)).video
    assert video.width <= box[0] and video.height <= box[1] and video.fps == expect
    assert video.width % 2 == 0 and video.height % 2 == 0
    assert max(video.width / box[0], video.height / box[1]) > 0.95  # fills the box
    assert abs(video.width / video.height - 16 / 9) < 0.05  # keeps the aspect ratio


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_real_1080p60_is_capped_to_1080p30_for_gen1(tmp_path: Path) -> None:
    src = tmp_path / "in.mp4"
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=size=1920x1080:rate=60:duration=1", "-c:v", "libx264", "-preset",
         "superfast", "-pix_fmt", "yuv420p", str(src)],
        check=True, timeout=120,
    )  # fmt: skip
    profile = PROFILES["gen1_2"]
    info = await probe(src)
    chosen = plan(info, profile)
    assert chosen.mode is PlayMode.VIDEO_TRANSCODE and chosen.max_fps == 30.0
    out = await video_transcode(src, chosen, out_dir=tmp_path / "o", level=target_level(profile))
    result = await probe(out)
    assert plan(result, profile).mode is PlayMode.DIRECT
    [video] = result.video
    assert (video.width, video.height, video.fps) == (1920, 1080, 30.0)


# ----------------------------------------------------------------------
# M2.4 tester additions: hand-built plans, odd sources, other profiles, SpeedMonitor, cancel.

real = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")


# ---- builder: hand-built plans ---------------------------------------------------------------


@pytest.mark.parametrize("container", ["webm", "mpegts", "mov", "mkv", "ogg", "avi", ""])
def test_containers_that_cannot_carry_h264_are_refused(container: str) -> None:
    with pytest.raises(UnsupportedPlanError):
        build(vplan(container=container))


@pytest.mark.parametrize("codec", ["hevc", "vp9", "copy", "h265", ""])
def test_other_video_codecs_are_refused(codec: str) -> None:
    # "copy" is also refused by PlayPlan itself for a VIDEO_TRANSCODE; either way nothing builds.
    with pytest.raises((UnsupportedPlanError, InvalidDataError)):
        build(vplan(video_codec=codec))


def test_upper_case_h264_and_mp4_are_accepted() -> None:
    argv = build(vplan(video_codec="H264", container="MP4"))
    assert argv[argv.index("-c:v") + 1] == "libx264"
    assert argv[argv.index("-f") + 1] == "mp4"


@pytest.mark.parametrize("level", [0, -1, -41])
def test_non_positive_level_is_refused(level: int) -> None:
    with pytest.raises(UnsupportedPlanError):
        build(vplan(), level=level)


@pytest.mark.parametrize("src", [None, ""])
def test_audio_copy_without_source_codec_is_refused(src: str | None) -> None:
    with pytest.raises(UnsupportedPlanError):
        build(vplan(), audio_source_codec=src)


@pytest.mark.parametrize("codec", ["AAC", "aac"])
def test_aac_copy_in_mp4_gets_adts_filter_even_upper_case(codec: str) -> None:
    assert "aac_adtstoasc" in build(vplan(), audio_source_codec=codec)


@pytest.mark.parametrize("codec", ["ac3", "eac3", "AC3"])
def test_fragmented_ac3_family_copy_delays_moov_but_progressive_does_not(codec: str) -> None:
    frag = build(vplan(), audio_source_codec=codec, fragmented=True)
    assert frag[frag.index("-movflags") + 1].endswith("+delay_moov")
    assert not any("delay_moov" in a for a in build(vplan(), audio_source_codec=codec))


def test_fragmented_aac_copy_delays_the_moov() -> None:
    """Flipped in M2.5.2: TS-AAC needs ``delay_moov`` in a fragmented MP4 (M2.1 device run)."""
    argv = build(vplan(), audio_source_codec="aac", fragmented=True)
    assert argv[argv.index("-movflags") + 1].endswith("+delay_moov")


def test_no_audio_stream_maps_one_stream_and_needs_no_codec() -> None:
    argv = build(vplan(audio_index=None), audio_source_codec=None)
    assert argv.count("-map") == 1 and "-c:a" not in argv and "-bsf:a" not in argv


def test_exactly_one_video_and_one_audio_map() -> None:
    argv = build(vplan(video_index=3, audio_index=5))
    maps = [argv[i + 1] for i, a in enumerate(argv) if a == "-map"]
    assert maps == ["0:3", "0:5"]


@pytest.mark.parametrize(
    ("kw", "scale"),
    [
        ({"max_width": 1279, "max_height": 719}, "w=1279:h=719"),
        ({"max_width": 1280}, "w=1280:h=ih"),
        ({"max_height": 720}, "w=iw:h=720"),
    ],
)
def test_box_variants_always_force_even_sides(kw: dict[str, object], scale: str) -> None:
    chain = video_filters(vplan(**kw), LIBX264)
    assert scale in chain and "force_divisible_by=2" in chain and "decrease" in chain


@pytest.mark.parametrize("fps", [0.5, 23.976, 29.97, 30.0, 60.0, 120.0])
def test_fps_cap_text_is_a_plain_decimal(fps: float) -> None:
    chain = video_filters(vplan(max_fps=fps), LIBX264)
    value = chain.split("fps=")[1].split(",")[0]
    assert float(value) == pytest.approx(fps, abs=1e-3) and "e" not in value.lower()


def test_burn_in_never_builds() -> None:
    with pytest.raises(UnsupportedPlanError):
        build(vplan(burn_subtitle_index=0))


def test_non_video_modes_are_refused() -> None:
    from chromecastplaylist.core.models import COPY

    for p in (
        PlayPlan(PlayMode.REMUX, "mp4", 0, 1),
        PlayPlan(PlayMode.AUDIO_TRANSCODE, "mp4", 0, 1, audio_codec="aac"),
        PlayPlan(PlayMode.DIRECT, "mp4", 0, 1),
    ):
        assert p.video_codec == COPY
        with pytest.raises(UnsupportedPlanError):
            build(p)


def test_builder_is_pure_and_deterministic() -> None:
    p = vplan(deinterlace=True, tone_map=True, max_fps=30.0, max_width=1920, max_height=1080)
    assert build(p) == build(p)


# ---- SpeedMonitor ----------------------------------------------------------------------------


def _feed(blocks: list[Progress]) -> SpeedMonitor:
    monitor = SpeedMonitor()
    for block in blocks:
        monitor(block)
    return monitor


def test_monitor_time_going_backwards_does_not_rejudge(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOG):
        _feed(
            [
                Progress(out_time_us=3_000_000, speed=0.5),
                Progress(out_time_us=1_000_000, speed=2.0),
                Progress(out_time_us=5_000_000, speed=2.0),
            ]
        )
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "0.50x" in warnings[0].getMessage()


def test_monitor_without_done_block_never_crashes(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOG):
        m = _feed(
            [Progress(out_time_us=500_000, speed=0.1), Progress(out_time_us=900_000, speed=0.1)]
        )
    assert not m.judged and not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_monitor_speed_unknown_in_some_blocks(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOG):
        m = _feed(
            [
                Progress(out_time_us=None, speed=None),
                Progress(out_time_us=2_500_000, speed=None),
                Progress(out_time_us=None, speed=1.5),  # time N/A: not warm yet
                Progress(out_time_us=3_000_000, speed=1.5),
            ]
        )
    assert m.judged and not m.slow


@pytest.mark.parametrize(("speed", "slow"), [(0.999, True), (1.0, False), (0.0, True)])
def test_monitor_threshold_boundary(speed: float, slow: bool) -> None:
    assert _feed([Progress(out_time_us=2_000_000, speed=speed)]).slow is slow


def test_monitor_warmup_boundary() -> None:
    assert not _feed([Progress(out_time_us=1_999_999, speed=0.1)]).judged
    assert _feed([Progress(out_time_us=2_000_000, speed=0.1)]).judged


@posix_only
async def test_raising_progress_callback_does_not_kill_the_job(tmp_path: Path) -> None:
    script = tmp_path / "fake"
    script.write_text(
        '#!/bin/sh\nfor a; do last="$a"; done; echo x > "$last"\n'
        "printf 'out_time_us=1\\nspeed=1x\\nprogress=continue\\n'\n"
        "printf 'out_time_us=2\\nspeed=1x\\nprogress=end\\n'\n"
    )
    script.chmod(0o755)
    out = tmp_path / "out.mp4"
    calls: list[Progress] = []

    def boom(p: Progress) -> None:
        calls.append(p)
        raise RuntimeError("callback bug")

    job = TranscodeJob([str(script), "-y", str(out)], out, on_progress=boom)
    await job.start()
    await job.wait()
    assert out.exists() and len(calls) == 2


# ---- runner: logging privacy -----------------------------------------------------------------


@posix_only
async def test_debug_has_full_paths_info_has_basenames(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    script = tmp_path / "fake"
    script.write_text('#!/bin/sh\nfor a; do last="$a"; done; echo x > "$last"\n')
    script.chmod(0o755)
    src = tmp_path / "private_dir" / "movie.mkv"
    with caplog.at_level(logging.DEBUG, logger=LOG):
        await video_transcode(
            src, vplan(), ffmpeg=str(script), out_dir=tmp_path / "o", audio_source_codec="aac"
        )
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("movie.mkv" in m for m in info)
    assert not any("private_dir" in m for m in info)
    assert any("private_dir" in m for m in debug)


# ---- real ffmpeg: odd sources ----------------------------------------------------------------


def _run(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args], check=True, timeout=180, capture_output=True
    )


def _streams(path: Path) -> list[dict[str, object]]:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=60,
    )  # fmt: skip
    return json.loads(r.stdout)["streams"]  # type: ignore[no-any-return]


async def _convert(
    src: Path, tmp_path: Path, profile_name: str = "gen1_2"
) -> tuple[PlayPlan, Path]:
    profile = PROFILES[profile_name]
    info = await probe(src)
    chosen = plan(info, profile)
    assert chosen.mode is PlayMode.VIDEO_TRANSCODE, chosen.reasons
    out = await video_transcode(
        src,
        chosen,
        out_dir=tmp_path / "o",
        audio_source_codec=planned_audio_codec(info, chosen),
        level=target_level(profile),
    )
    return chosen, out


@real
async def test_odd_sized_source_comes_out_even_and_playable(tmp_path: Path) -> None:
    src = tmp_path / "odd.mkv"
    # crop in 4:4:4 first: crop in 4:2:0 rounds an odd size down to even
    _run(["-f", "lavfi", "-i", "testsrc2=size=642x362:rate=24:duration=1",
          "-vf", "format=yuv444p,crop=641:361:0:0,format=yuv420p",
          "-c:v", "ffv1", str(src)])  # fmt: skip
    info = await probe(src)
    assert (info.video[0].width, info.video[0].height) == (641, 361)
    _chosen, out = await _convert(src, tmp_path)
    [v] = (await probe(out)).video
    assert (v.width, v.height) == (640, 360)
    assert plan(await probe(out), PROFILES["gen1_2"]).mode is PlayMode.DIRECT


@real
async def test_anamorphic_sar_keeps_display_aspect(tmp_path: Path) -> None:
    src = tmp_path / "ana.mp4"
    _run(["-f", "lavfi", "-i", "testsrc2=size=720x480:rate=24:duration=1,setsar=32/27",
          "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)])  # fmt: skip
    out = await video_transcode(
        src, vplan(audio_index=None, max_width=640, max_height=360), out_dir=tmp_path / "o"
    )
    [s] = _streams(out)
    w, h = int(s["width"]), int(s["height"])  # type: ignore[call-overload]
    num, den = (int(x) for x in str(s["sample_aspect_ratio"]).split(":"))
    assert w <= 640 and h <= 360 and w % 2 == 0 and h % 2 == 0
    # display aspect of the source: 720/480 * 32/27 = 1.7778
    assert (w / h) * (num / den) == pytest.approx(720 / 480 * 32 / 27, rel=0.02)


@real
async def test_vfr_source_with_fps_cap_gives_cfr_at_or_below_cap(tmp_path: Path) -> None:
    src = tmp_path / "vfr.mkv"
    _run(["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=60:duration=2",
          "-vf", "select='gt(random(0),0.5)',setpts=N/FRAME_RATE/TB",
          "-fps_mode", "passthrough", "-c:v", "libx264", "-pix_fmt", "yuv420p",
          str(src)])  # fmt: skip
    out = await video_transcode(
        src, vplan(audio_index=None, max_fps=30.0, max_width=320, max_height=240),
        out_dir=tmp_path / "o",
    )  # fmt: skip
    [s] = _streams(out)
    num, den = (int(x) for x in str(s["r_frame_rate"]).split("/"))
    assert num / den <= 30.0 + 1e-6


@real
async def test_second_audio_stream_is_the_one_copied(tmp_path: Path) -> None:
    src = tmp_path / "two_audio.mkv"
    _run(["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=1",
          "-f", "lavfi", "-i", "sine=frequency=440:duration=1,pan=stereo|FL=c0|FR=c0",
          "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=1",
          "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
          "-c:a", "aac", str(src)])  # fmt: skip
    info = await probe(src)
    assert [a.channels for a in info.audio] == [2, 1]
    chosen = vplan(
        video_index=0, audio_index=2, container="matroska", max_width=320, max_height=240
    )
    out = await video_transcode(
        src, chosen, out_dir=tmp_path / "o", audio_source_codec=planned_audio_codec(info, chosen)
    )
    streams = _streams(out)
    assert [s["codec_type"] for s in streams] == ["video", "audio"]
    assert streams[1]["channels"] == 1


@real
async def test_4k60_hevc_10bit_hdr_becomes_1080p30_sdr_8bit(tmp_path: Path) -> None:
    src = tmp_path / "uhd.mkv"
    x265 = (
        "hdr10=1:hdr10-opt=1:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:"
        "colormatrix=bt2020nc:log-level=error"
    )
    _run(["-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=60:duration=1",
          "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
          "-x265-params", x265, str(src)])  # fmt: skip
    chosen, out = await _convert(src, tmp_path)
    assert chosen.tone_map and chosen.max_fps == 30.0
    result = await probe(out)
    [v] = result.video
    assert (v.width, v.height, v.fps) == (1920, 1080, 30.0)
    assert (v.pix_fmt, v.bit_depth, v.hdr) == ("yuv420p", 8, HdrFormat.NONE)
    assert plan(result, PROFILES["gen1_2"]).mode is PlayMode.DIRECT
    assert _streams(out)[0]["color_transfer"] == "bt709"


@real
async def test_hlg_source_is_tone_mapped(tmp_path: Path) -> None:
    src = tmp_path / "hlg.mkv"
    x265 = (
        "repeat-headers=1:colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc:"
        "log-level=error"
    )
    _run(["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=1",
          "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
          "-x265-params", x265, str(src)])  # fmt: skip
    chosen, out = await _convert(src, tmp_path)
    assert chosen.tone_map
    result = await probe(out)
    assert result.video[0].hdr is HdrFormat.NONE
    assert _streams(out)[0]["color_transfer"] == "bt709"
    assert plan(result, PROFILES["gen1_2"]).mode is PlayMode.DIRECT


VIDEO_FIXTURES = [
    "video_hevc_8bit.mp4",
    "video_hevc_10bit.mp4",
    "video_h264_10bit.mp4",
    "video_vp9.webm",
    "video_av1.mp4",
    "video_mpeg2.mpg",
    "video_h264_interlaced.mp4",
    "video_hdr10.mkv",
]


@real
@pytest.mark.parametrize("profile_name", ["gen3", "google_tv_hd", "group", "ultra"])
@pytest.mark.parametrize("name", VIDEO_FIXTURES)
async def test_done_when_matrix_on_other_profiles(
    name: str, profile_name: str, tmp_path: Path
) -> None:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip(f"{name} not generated (scripts/make_fixtures.py)")
    profile = PROFILES[profile_name]
    info = await probe(src)
    chosen = plan(info, profile)
    if chosen.mode is not PlayMode.VIDEO_TRANSCODE:
        pytest.skip(f"{profile_name} does not transcode {name} ({chosen.mode})")
    out = await video_transcode(
        src,
        chosen,
        out_dir=tmp_path / "o",
        audio_source_codec=planned_audio_codec(info, chosen),
        level=target_level(profile),
    )
    again = plan(await probe(out), profile)
    assert again.mode is PlayMode.DIRECT, again.reasons


# ---- real ffmpeg: cancel and kill ------------------------------------------------------------


def _pgrep(pattern: str) -> list[int]:
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    return [int(x) for x in r.stdout.split()]


def _wait_no_process(pattern: str, timeout: float = 5.0) -> list[int]:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _pgrep(pattern):
            return []
        time.sleep(0.1)
    return _pgrep(pattern)


@real
@posix_only
async def test_cancel_real_ffmpeg_mid_encode_leaves_nothing(tmp_path: Path) -> None:
    src = tmp_path / "long.mp4"
    # a 4K source at the slowest preset cannot finish in the 1.5 s we wait
    _run(["-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30:duration=20",
          "-c:v", "libx264", "-preset", "ultrafast", "-crf", "35", "-pix_fmt", "yuv420p",
          str(src)])  # fmt: skip
    out_dir = tmp_path / "tester-m24-marker"
    task = asyncio.create_task(
        video_transcode(
            src, vplan(audio_index=None, max_width=3840, max_height=2160), out_dir=out_dir
        )
    )
    await asyncio.sleep(1.5)
    assert not task.done()
    assert any(out_dir.iterdir())  # the job file exists while it runs
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(out_dir.iterdir()) == []
    assert await asyncio.to_thread(_wait_no_process, str(src)) == []


@real
@posix_only
async def test_ffmpeg_killed_from_outside_is_a_typed_error_and_cleans_up(tmp_path: Path) -> None:
    from chromecastplaylist.core.errors import TranscodeError

    src = tmp_path / "long.mp4"
    _run(["-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30:duration=20",
          "-c:v", "libx264", "-preset", "ultrafast", "-crf", "35", "-pix_fmt", "yuv420p",
          str(src)])  # fmt: skip
    out_dir = tmp_path / "o"
    task = asyncio.create_task(
        video_transcode(
            src, vplan(audio_index=None, max_width=3840, max_height=2160), out_dir=out_dir
        )
    )
    await asyncio.sleep(1.5)
    pids = await asyncio.to_thread(_pgrep, str(src))
    assert pids
    for pid in pids:
        os.kill(pid, signal.SIGKILL)
    with pytest.raises(TranscodeError):
        await task
    assert list(out_dir.iterdir()) == []
    assert OUTPUT_PREFIX
