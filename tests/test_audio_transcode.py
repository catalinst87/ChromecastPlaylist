"""M2.3: audio transcode path (``-c:v copy`` + AAC stereo / AC-3 5.1), golden and real ffmpeg."""

import asyncio
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from chromecastplaylist.core.decision import PlanChoices, SurroundMode, plan
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.errors import TranscodeError, UnsupportedPlanError
from chromecastplaylist.core.models import MediaInfo, PlayMode, PlayPlan
from chromecastplaylist.core.probe import parse_probe, probe
from chromecastplaylist.core.transcode import (
    OUTPUT_PREFIX,
    audio_transcode,
    build_audio_transcode_command,
    build_remux_command,
    output_suffix,
    remux,
)

ROOT = Path(__file__).resolve().parent.parent
MEDIA = ROOT / "tests" / "media"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
COMMON = ["-hide_banner", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file"]
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="shell-script fake ffmpeg")


def audio_plan(
    codec: str = "aac",
    channels: int | None = 2,
    container: str = "mp4",
    video: int | None = 0,
    audio: int = 1,
) -> PlayPlan:
    return PlayPlan(
        mode=PlayMode.AUDIO_TRANSCODE,
        container=container,
        video_index=video,
        audio_index=audio,
        audio_codec=codec,
        audio_channels=channels,
    )


def build(p: PlayPlan, *, fragmented: bool = False) -> list[str]:
    return build_audio_transcode_command(
        "ffmpeg", Path("/m/in.mkv"), Path("/t/out.mp4"), p, fragmented=fragmented
    )


# ---- command building (golden) ---------------------------------------------------------------


def test_golden_aac_stereo_default() -> None:
    assert build(audio_plan()) == [
        "ffmpeg", *COMMON, "-i", "/m/in.mkv",
        "-map", "0:0", "-map", "0:1",
        "-c:v", "copy",
        "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "192k",
        "-sn", "-movflags", "+faststart",
        "-f", "mp4", "/t/out.mp4",
    ]  # fmt: skip


def test_golden_ac3_51() -> None:
    assert build(audio_plan("ac3", 6)) == [
        "ffmpeg", *COMMON, "-i", "/m/in.mkv",
        "-map", "0:0", "-map", "0:1",
        "-c:v", "copy",
        "-c:a", "ac3", "-ac", "6", "-ar", "48000", "-b:a", "448k",
        "-sn", "-movflags", "+faststart",
        "-f", "mp4", "/t/out.mp4",
    ]  # fmt: skip


def test_golden_fragmented_ac3_and_aac_delay_the_moov() -> None:
    """M2.5.2: AAC joined AC-3/E-AC-3 in ``DELAYED_MOOV_AUDIO`` (TS-AAC defect found in M2.1)."""
    assert "frag_keyframe+empty_moov+default_base_moof+delay_moov" in build(
        audio_plan("ac3", 6), fragmented=True
    )
    assert "frag_keyframe+empty_moov+default_base_moof+delay_moov" in build(
        audio_plan(), fragmented=True
    )


@pytest.mark.parametrize(
    ("codec", "channels", "expect"),
    [
        ("aac", None, ["-ac", "2", "-ar", "48000", "-b:a", "192k"]),  # stereo by default
        ("aac", 1, ["-ac", "1", "-ar", "48000", "-b:a", "96k"]),  # mono stays mono
        ("AAC", 2, ["-ac", "2", "-ar", "48000", "-b:a", "192k"]),
        ("ac3", None, ["-ac", "6", "-ar", "48000", "-b:a", "448k"]),  # 5.1 by default
    ],
)
def test_channels_and_bitrate(codec: str, channels: int | None, expect: list[str]) -> None:
    argv = build(audio_plan(codec, channels))
    i = argv.index("-ac")
    assert argv[i : i + 6] == expect


def test_maps_use_the_plan_indexes_exactly_once() -> None:
    argv = build(audio_plan(video=3, audio=7))
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-map"] == ["0:3", "0:7"]


def test_audio_only_plan_maps_one_stream() -> None:
    argv = build(audio_plan(video=None, audio=0))
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-map"] == ["0:0"]


def test_matroska_target_has_no_movflags() -> None:
    argv = build_audio_transcode_command(
        "ff", Path("/a.mkv"), Path("/o.mkv"), audio_plan(container="matroska")
    )
    assert "-movflags" not in argv and argv[-3:] == ["-f", "matroska", "/o.mkv"]


def test_paths_are_absolute_and_one_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    argv = build_audio_transcode_command(
        "ff", Path("-x; rm -rf ~.mkv"), Path("o.mp4"), audio_plan()
    )
    assert str(tmp_path / "-x; rm -rf ~.mkv") in argv
    assert argv[-1] == str(tmp_path / "o.mp4")


@pytest.mark.parametrize(
    "bad",
    [
        PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1),
        PlayPlan(mode=PlayMode.DIRECT, container="mp4", video_index=0, audio_index=1),
        audio_plan("opus"),
        audio_plan("flac"),
        audio_plan("ac3", 8),  # AC-3 has at most 6 channels
        audio_plan("aac", 9),
        audio_plan(container="avi"),
    ],
)
def test_unsupported_plans_are_rejected(bad: PlayPlan) -> None:
    with pytest.raises(UnsupportedPlanError) as info:
        build(bad)
    assert info.value.code == "transcode_plan_unsupported"


def test_output_suffix_accepts_audio_transcode_plans() -> None:
    assert output_suffix(audio_plan()) == ".mp4"
    assert output_suffix(audio_plan(container="matroska")) == ".mkv"


@pytest.mark.parametrize(
    ("surround", "codec", "channels"),
    [(SurroundMode.STEREO, "aac", 2), (SurroundMode.AC3, "ac3", 6)],
)
def test_engine_plans_build(surround: SurroundMode, codec: str, channels: int) -> None:
    """The decision engine's own AUDIO_TRANSCODE plan for a 5.1 DTS file builds as expected."""
    info = _fixture_info("audio_dts_51")
    chosen = plan(info, PROFILES["gen1_2"], PlanChoices(surround=surround))
    assert chosen.mode is PlayMode.AUDIO_TRANSCODE
    argv = build(chosen)
    i = argv.index("-c:a")
    assert argv[i : i + 5] == ["-c:a", codec, "-ac", str(channels), "-ar"]


def _fixture_info(name: str) -> MediaInfo:
    doc = json.loads((ROOT / "tests/fixtures/ffprobe" / f"{name}.json").read_text("utf-8"))
    return parse_probe(doc, Path("/library") / doc["format"]["filename"])


# ---- runner (fake ffmpeg) --------------------------------------------------------------------


def fake_ffmpeg(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake-ffmpeg"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


@posix_only
async def test_runner_returns_the_file(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, 'for a; do last="$a"; done; echo data > "$last"')
    out = await audio_transcode(
        Path("/m/in.mkv"), audio_plan(), ffmpeg=fake, out_dir=tmp_path / "o"
    )
    assert out.parent == tmp_path / "o" and out.name.startswith(OUTPUT_PREFIX)
    assert out.suffix == ".mp4" and out.read_text() == "data\n"


@posix_only
async def test_runner_failure_is_typed_and_leaves_nothing(tmp_path: Path) -> None:
    fake = fake_ffmpeg(
        tmp_path, 'for a; do last="$a"; done; echo x > "$last"; echo "Unknown encoder" >&2; exit 1'
    )
    out_dir = tmp_path / "o"
    with pytest.raises(TranscodeError) as info:
        await audio_transcode(Path("/m/in.mkv"), audio_plan(), ffmpeg=fake, out_dir=out_dir)
    assert info.value.code == "transcode_encoder_missing"
    assert list(out_dir.iterdir()) == []


async def test_runner_bad_plan_touches_nothing(tmp_path: Path) -> None:
    out_dir = tmp_path / "o"
    with pytest.raises(UnsupportedPlanError):
        await audio_transcode(Path("/m/in.mkv"), audio_plan("opus"), out_dir=out_dir)
    assert not out_dir.exists()


@posix_only
async def test_runner_logs_basenames_at_info(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = fake_ffmpeg(tmp_path, 'for a; do last="$a"; done; : > "$last"')
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.core.transcode"):
        await audio_transcode(
            Path("/secret/dir/in.mkv"), audio_plan(), ffmpeg=fake, out_dir=tmp_path / "o"
        )
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("audio_transcode plan" in m for m in info)
    assert any("in.mkv" in m for m in info)
    assert not any("/secret/dir" in m for m in info)


# ---- integration: real ffmpeg (M2.3.2) -------------------------------------------------------


def _video_hash(path: Path) -> str:
    """MD5 of the video packets: equal hashes mean the video was copied bit for bit."""
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy",
         "-f", "streamhash", "-hash", "md5", "-"],
        capture_output=True, text=True, check=True, timeout=60,
    )  # fmt: skip
    return result.stdout.strip()


SOURCES = [
    "audio_dts_51.mkv",
    "audio_dts_stereo.mkv",
    "audio_truehd_51.mkv",
    "audio_flac_51.mkv",
    "audio_flac_stereo.mkv",
    "audio_flac_mono.mkv",
]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("surround", [SurroundMode.STEREO, SurroundMode.AC3])
@pytest.mark.parametrize("name", SOURCES)
async def test_real_audio_transcode(name: str, surround: SurroundMode, tmp_path: Path) -> None:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip(f"{name} not generated (scripts/make_fixtures.py)")
    info = await probe(src)
    chosen = plan(info, PROFILES["gen1_2"], PlanChoices(surround=surround))
    assert chosen.mode is PlayMode.AUDIO_TRANSCODE
    out = await audio_transcode(src, chosen, out_dir=tmp_path / "o")
    result = await probe(out)

    source_channels = info.audio[0].channels
    surround_out = surround is SurroundMode.AC3 and source_channels >= 5
    expect_codec = "ac3" if surround_out else "aac"
    expect_channels = 6 if surround_out else min(source_channels, 2)
    assert result.container == "mp4"
    assert [(a.codec, a.channels) for a in result.audio] == [(expect_codec, expect_channels)]
    assert result.subtitles == ()
    keep = [(v.codec, v.profile, v.width, v.height, v.pix_fmt) for v in info.video]
    assert [(v.codec, v.profile, v.width, v.height, v.pix_fmt) for v in result.video] == keep
    hashes = await asyncio.gather(*(asyncio.to_thread(_video_hash, p) for p in (src, out)))
    assert hashes[0] == hashes[1]
    assert result.duration is not None and info.duration is not None
    assert abs(result.duration - info.duration) < 0.5


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_real_fragmented_ac3_output(tmp_path: Path) -> None:
    src = MEDIA / "audio_dts_51.mkv"
    if not src.is_file():
        pytest.skip("fixture not generated")
    chosen = audio_plan("ac3", 6)
    out = await audio_transcode(src, chosen, out_dir=tmp_path, fragmented=True)
    data = out.read_bytes()
    assert b"moof" in data and b"mvex" in data
    assert [(a.codec, a.channels) for a in (await probe(out)).audio] == [("ac3", 6)]


# ----------------------------------------------------------------------
# M2.3 tester attacks: hand-built plans, odd sources, cancellation, remux unchanged.

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")


def aplan(
    codec: str = "aac",
    channels: int | None = None,
    container: str = "mp4",
    video: int | None = 0,
    audio: int = 1,
) -> PlayPlan:
    return PlayPlan(
        mode=PlayMode.AUDIO_TRANSCODE,
        container=container,
        video_index=video,
        audio_index=audio,
        audio_codec=codec,
        audio_channels=channels,
    )


def cmd(p: PlayPlan, **kw: bool) -> list[str]:
    return build_audio_transcode_command("ffmpeg", Path("/i.mkv"), Path("/o.mp4"), p, **kw)


# ---- hand-built plans ------------------------------------------------------------------------


@pytest.mark.parametrize("codec", [" aac", "aac ", "copy", "eac3", "opus", "", "mp3", "AC-3"])
def test_bad_codec_names_rejected(codec: str) -> None:
    # "copy" is refused by PlayPlan itself (audio transcode must re-encode); the rest by the builder
    with pytest.raises((UnsupportedPlanError, Exception)) as info:
        cmd(aplan(codec))
    assert getattr(info.value, "code", None) in {"transcode_plan_unsupported", "invalid_data"}


@pytest.mark.parametrize(("codec", "channels", "ok"), [
    ("aac", 7, True), ("aac", 8, True), ("aac", 9, False),
    ("ac3", 5, True), ("ac3", 6, True), ("ac3", 7, False), ("ac3", 8, False),
])  # fmt: skip
def test_channel_limits(codec: str, channels: int, ok: bool) -> None:
    if ok:
        argv = cmd(aplan(codec, channels))
        assert argv[argv.index("-ac") + 1] == str(channels)
    else:
        with pytest.raises(UnsupportedPlanError):
            cmd(aplan(codec, channels))


def test_aac_bitrate_scales_with_channels() -> None:
    argv = cmd(aplan("aac", 8))
    assert argv[argv.index("-b:a") + 1] == "768k"


def test_zero_channels_refused_by_the_model() -> None:
    with pytest.raises(Exception, match="positive"):
        aplan("aac", 0)


def test_audio_only_plan_without_audio_stream_is_refused_by_the_model() -> None:
    with pytest.raises(Exception, match="audio stream"):
        PlayPlan(
            mode=PlayMode.AUDIO_TRANSCODE,
            container="mp4",
            video_index=None,
            audio_index=None,
            audio_codec="aac",
        )


@pytest.mark.parametrize("container", ["MP4", "Matroska"])
def test_container_name_is_case_insensitive(container: str) -> None:
    assert cmd(aplan(container=container))[-2] in {"mp4", "matroska"}


def test_exactly_one_audio_and_one_video_map_even_for_odd_indexes() -> None:
    argv = cmd(aplan(video=0, audio=0))  # same index twice is the caller's problem, still 2 maps
    assert argv.count("-map") == 2
    argv = cmd(aplan(video=12, audio=34))
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-map"] == ["0:12", "0:34"]


def test_no_subtitle_or_data_streams_are_mapped() -> None:
    argv = cmd(aplan())
    assert "-sn" in argv and "-dn" not in argv  # -map is explicit so nothing else is selected
    assert "0" not in [argv[i + 1] for i, a in enumerate(argv) if a == "-map"]


def test_remux_golden_unchanged_after_refactor() -> None:
    plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    assert build_remux_command(
        "ffmpeg", Path("/i.mkv"), Path("/o.mp4"), plan, audio_source_codec="aac"
    ) == [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file",
        "-i", "/i.mkv", "-map", "0:0", "-map", "0:1", "-c", "copy", "-bsf:a", "aac_adtstoasc",
        "-sn", "-movflags", "+faststart", "-f", "mp4", "/o.mp4",
    ]  # fmt: skip
    ts = PlayPlan(mode=PlayMode.REMUX, container="mpegts", video_index=0, audio_index=1)
    argv = build_remux_command(
        "ffmpeg", Path("/i.mkv"), Path("/o.ts"), ts, audio_source_codec="ac3", fragmented=True
    )
    assert argv[-5:] == ["-sn", "-f", "mpegts", "/o.ts"][-4:] or argv[-4:] == [
        "-sn",
        "-f",
        "mpegts",
        "/o.ts",
    ]
    mp4 = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    frag = build_remux_command(
        "ffmpeg", Path("/i.mkv"), Path("/o.mp4"), mp4, audio_source_codec="ac3", fragmented=True
    )
    assert "frag_keyframe+empty_moov+default_base_moof+delay_moov" in frag


async def test_audio_transcode_refuses_a_remux_plan_before_touching_disk(tmp_path: Path) -> None:
    remux_plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    with pytest.raises(UnsupportedPlanError):
        await audio_transcode(Path("/i.mkv"), remux_plan, out_dir=tmp_path / "o")
    assert not (tmp_path / "o").exists()


async def test_remux_refuses_an_audio_transcode_plan_before_touching_disk(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedPlanError):
        await remux(Path("/i.mkv"), aplan(), audio_source_codec="dts", out_dir=tmp_path / "o")
    assert not (tmp_path / "o").exists()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_remux_info_line_still_says_remux(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src = Path(__file__).parent / "media" / "container_mp4_moov_end.mp4"
    if not src.is_file():
        pytest.skip("fixture not generated")
    info = await probe(src)
    from chromecastplaylist.core.decision import plan
    from chromecastplaylist.core.devices import PROFILES

    chosen = plan(info, PROFILES["gen1_2"])
    if chosen.mode is not PlayMode.REMUX:
        pytest.skip("fixture does not remux")
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.core.transcode"):
        out = await remux(src, chosen, audio_source_codec="aac", out_dir=tmp_path / "o")
    assert out.is_file()
    assert any(r.getMessage().startswith("remux plan:") for r in caplog.records)


# ---- real ffmpeg, odd sources ----------------------------------------------------------------


def _gen(path: Path, *args: str) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args, str(path)], check=True, timeout=60
    )  # fmt: skip
    return path


def _video_in() -> list[str]:
    return ["-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=2"]


@needs_ffmpeg
async def test_71_flac_to_ac3_downmixes_to_6(tmp_path: Path) -> None:
    src = _gen(
        tmp_path / "s71.mkv",
        *_video_in(),
        "-f", "lavfi", "-i", "sine=duration=2:sample_rate=48000",
        "-af", "pan=7.1|c0=c0|c1=c0|c2=c0|c3=c0|c4=c0|c5=c0|c6=c0|c7=c0",
        "-c:v", "libx264", "-c:a", "flac",
    )  # fmt: skip
    info = await probe(src)
    assert info.audio[0].channels == 8
    out = await audio_transcode(src, aplan("ac3", 6), out_dir=tmp_path / "o")
    got = await probe(out)
    assert [(a.codec, a.channels) for a in got.audio] == [("ac3", 6)]


@needs_ffmpeg
async def test_96k_24bit_flac_becomes_48k(tmp_path: Path) -> None:
    src = _gen(
        tmp_path / "hi.mkv",
        *_video_in(),
        "-f", "lavfi", "-i", "sine=duration=2:sample_rate=96000",
        "-c:v", "libx264", "-c:a", "flac", "-sample_fmt", "s32",
    )  # fmt: skip
    for codec in ("aac", "ac3"):
        out = await audio_transcode(src, aplan(codec, 2), out_dir=tmp_path / codec)
        r = subprocess.run(  # noqa: ASYNC221
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=sample_rate,codec_name", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        assert r.stdout.strip().strip(",") == f"{codec},48000"


@needs_ffmpeg
async def test_mono_stays_mono_in_ac3_mode_as_aac(tmp_path: Path) -> None:
    src = Path(__file__).parent / "media" / "audio_flac_mono.mkv"
    if not src.is_file():
        pytest.skip("fixture not generated")
    out = await audio_transcode(src, aplan("aac", 1), out_dir=tmp_path / "o")
    assert [(a.codec, a.channels) for a in (await probe(out)).audio] == [("aac", 1)]


@needs_ffmpeg
async def test_picks_the_planned_audio_stream_of_several(tmp_path: Path) -> None:
    src = _gen(
        tmp_path / "multi.mkv",
        *_video_in(),
        "-f", "lavfi", "-i", "sine=f=220:duration=2",
        "-f", "lavfi", "-i", "sine=f=440:duration=2",
        "-f", "lavfi", "-i", "sine=f=880:duration=2",
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a",
        "-c:v", "libx264", "-c:a", "flac",
        "-metadata:s:a:2", "language=ger",
    )  # fmt: skip
    info = await probe(src)
    assert len(info.audio) == 3
    pick = info.audio[2]
    out = await audio_transcode(src, aplan("aac", 2, audio=pick.index), out_dir=tmp_path / "o")
    got = await probe(out)
    assert len(got.audio) == 1 and len(got.video) == 1
    assert got.audio[0].language == "ger"


@needs_ffmpeg
async def test_audio_only_source_to_mp4(tmp_path: Path) -> None:
    src = _gen(tmp_path / "a.flac", "-f", "lavfi", "-i", "sine=duration=2", "-c:a", "flac")
    out = await audio_transcode(src, aplan("aac", 2, video=None, audio=0), out_dir=tmp_path / "o")
    got = await probe(out)
    assert [(a.codec, a.channels) for a in got.audio] == [("aac", 2)] and got.video == ()


@needs_ffmpeg
@pytest.mark.parametrize("container", ["webm", "ogg", "mp3"])
async def test_invalid_container_codec_pairs_fail_typed_and_clean(
    container: str, tmp_path: Path
) -> None:
    """AAC cannot go in webm/ogg/mp3: ffmpeg fails, the error is typed, no file is left."""
    src = Path(__file__).parent / "media" / "audio_dts_51.mkv"
    if not src.is_file():
        pytest.skip("fixture not generated")
    out_dir = tmp_path / "o"
    with pytest.raises(TranscodeError) as info:
        await audio_transcode(src, aplan("aac", 2, container=container), out_dir=out_dir)
    assert info.value.code.startswith("transcode_")
    assert list(out_dir.iterdir()) == []


@needs_ffmpeg
async def test_missing_source_is_a_typed_error_with_no_leftover(tmp_path: Path) -> None:
    out_dir = tmp_path / "o"
    with pytest.raises(TranscodeError) as info:
        await audio_transcode(tmp_path / "nope.mkv", aplan(), out_dir=out_dir)
    assert info.value.code.startswith("transcode_")
    assert list(out_dir.iterdir()) == []


@needs_ffmpeg
async def test_unicode_and_odd_source_names(tmp_path: Path) -> None:
    src0 = Path(__file__).parent / "media" / "audio_dts_stereo.mkv"
    if not src0.is_file():
        pytest.skip("fixture not generated")
    src = tmp_path / "-fi 'l;m é中 $(x).mkv"
    shutil.copy(src0, src)
    info = await probe(src)
    out = await audio_transcode(src, aplan("aac", 2, audio=info.audio[0].index), out_dir=tmp_path)
    assert out.is_file() and [a.codec for a in (await probe(out)).audio] == ["aac"]


@needs_ffmpeg
@pytest.mark.skipif(not Path("/proc").is_dir(), reason="needs /proc to look for leftover processes")
async def test_cancel_mid_run_leaves_no_ffmpeg_and_no_file(tmp_path: Path) -> None:
    src = tmp_path / "long.mkv"
    subprocess.run(  # noqa: ASYNC221
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x48:r=5:d=3000",
         "-f", "lavfi", "-i", "anoisesrc=d=3000:r=48000", "-c:v", "libx264", "-preset",
         "ultrafast", "-c:a", "flac", "-t", "3000", str(src)],
        check=True, timeout=120,
    )  # fmt: skip
    out_dir = tmp_path / "o"
    task = asyncio.create_task(
        audio_transcode(src, aplan("aac", 2), out_dir=out_dir, fragmented=True)
    )
    for _ in range(100):
        await asyncio.sleep(0.05)
        if out_dir.is_dir() and any(out_dir.iterdir()):
            break
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(out_dir.iterdir()) == []
    await asyncio.sleep(0.2)
    leftover = subprocess.run(  # noqa: ASYNC221
        ["pgrep", "-af", str(src)], capture_output=True, text=True
    ).stdout  # fmt: skip
    assert leftover.strip() == ""


@needs_ffmpeg
async def test_debug_log_has_full_paths_info_has_basenames(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src0 = Path(__file__).parent / "media" / "audio_dts_stereo.mkv"
    if not src0.is_file():
        pytest.skip("fixture not generated")
    d = tmp_path / "secretdir"
    d.mkdir()
    src = d / "movie.mkv"
    shutil.copy(src0, src)
    info = await probe(src)
    with caplog.at_level(logging.DEBUG, logger="chromecastplaylist.core.transcode"):
        await audio_transcode(
            src, aplan("aac", 2, audio=info.audio[0].index), out_dir=tmp_path / "o"
        )
    by_level = {
        lvl: " ".join(r.getMessage() for r in caplog.records if r.levelno == lvl)
        for lvl in (logging.INFO, logging.DEBUG)
    }
    assert "secretdir" not in by_level[logging.INFO] and "movie.mkv" in by_level[logging.INFO]
    assert "secretdir" in by_level[logging.DEBUG]


def _bad_plans() -> list[PlayPlan]:
    base = {"container": "mp4", "video_index": 0, "audio_index": 1}
    return [
        PlayPlan(mode=PlayMode.DIRECT, **base),
        PlayPlan(mode=PlayMode.REMUX, **base),
        PlayPlan(mode=PlayMode.VIDEO_TRANSCODE, **base, video_codec="h264"),
        # audio re-encode fields set, but the mode says video transcode
        PlayPlan(mode=PlayMode.VIDEO_TRANSCODE, **base, video_codec="h264", audio_codec="aac"),
    ]


@pytest.mark.parametrize("bad", _bad_plans())
async def test_audio_transcode_wrong_mode_never_touches_disk(tmp_path: Path, bad: PlayPlan) -> None:
    with pytest.raises(UnsupportedPlanError):
        await audio_transcode(Path("/i.mkv"), bad, out_dir=tmp_path / "o")
    assert not (tmp_path / "o").exists()


@pytest.mark.parametrize(
    "bad",
    [
        *_bad_plans(),
        PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=None, audio_index=None),
        PlayPlan(mode=PlayMode.REMUX, container="nope", video_index=0, audio_index=1),
        aplan(),
    ],
)
async def test_remux_bad_plans_never_touch_disk(tmp_path: Path, bad: PlayPlan) -> None:
    with pytest.raises(UnsupportedPlanError):
        await remux(Path("/i.mkv"), bad, audio_source_codec=None, out_dir=tmp_path / "o")
    assert not (tmp_path / "o").exists()


@pytest.mark.parametrize(
    "bad",
    [
        aplan(container="nope"),
        aplan(codec="opus"),
        aplan(codec="ac3", channels=8),
        aplan(channels=9),
    ],
)
async def test_audio_transcode_bad_audio_plans_never_touch_disk(
    tmp_path: Path, bad: PlayPlan
) -> None:
    with pytest.raises(UnsupportedPlanError):
        await audio_transcode(Path("/i.mkv"), bad, out_dir=tmp_path / "o")
    assert not (tmp_path / "o").exists()
