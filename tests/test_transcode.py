"""M1.7: ``core/transcode.py`` (remux job: command building, running, stale-file cleanup)."""

import asyncio
import contextlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from chromecastplaylist.core import devices, paths, tempspace, transcode
from chromecastplaylist.core.decision import plan
from chromecastplaylist.core.errors import (
    BadInputError,
    DiskFullError,
    FfmpegNotFoundError,
    InvalidDataError,
    PlanError,
    TranscodeError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.models import (
    AudioStream,
    MediaInfo,
    PlayMode,
    PlayPlan,
    VideoStream,
)
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.transcode import (
    OUTPUT_PREFIX,
    build_remux_command,
    cleanup_stale,
    planned_audio_codec,
    remux,
)

ROOT = Path(__file__).resolve().parent.parent
MKV = ROOT / "tests" / "media" / "container_mkv.mkv"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
HOLDERS = "sleep 300 & sleep 300 >&2 & "  # children that hold ffmpeg's stdout and stderr
needs_media = pytest.mark.skipif(
    not (HAVE_FFMPEG and MKV.is_file()), reason="needs ffmpeg and the generated tests/media"
)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="shell-script fake ffmpeg")


def remux_plan(container: str = "mp4", video: int | None = 0, audio: int | None = 1) -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container=container, video_index=video, audio_index=audio)


# ---- command building (golden) ---------------------------------------------------------------

COMMON = ["-hide_banner", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file"]


def test_golden_mp4() -> None:
    """Default (a complete file): plain faststart MP4, no fragments (Gen1 device run)."""
    argv = build_remux_command(
        "ffmpeg", Path("/m/in.mkv"), Path("/t/out.mp4"), remux_plan(), audio_source_codec="mp3"
    )
    assert argv == [
        "ffmpeg", *COMMON, "-i", "/m/in.mkv",
        "-map", "0:0", "-map", "0:1",
        "-c", "copy", "-sn",
        "-movflags", "+faststart",
        "-f", "mp4", "/t/out.mp4",
    ]  # fmt: skip


def test_golden_mp4_fragmented_for_a_growing_file() -> None:
    argv = build_remux_command(
        "ffmpeg",
        Path("/m/in.mkv"),
        Path("/t/out.mp4"),
        remux_plan(),
        audio_source_codec="mp3",
        fragmented=True,
    )
    assert argv == [
        "ffmpeg", *COMMON, "-i", "/m/in.mkv",
        "-map", "0:0", "-map", "0:1",
        "-c", "copy", "-sn",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4", "/t/out.mp4",
    ]  # fmt: skip


def test_golden_uses_the_plan_indexes_not_positions() -> None:
    argv = build_remux_command(
        "ff", Path("/a.mkv"), Path("/o.ts"), remux_plan("mpegts", 2, 5), audio_source_codec="aac"
    )
    assert argv == [
        "ff", *COMMON, "-i", "/a.mkv", "-map", "0:2", "-map", "0:5",
        "-c", "copy", "-sn", "-f", "mpegts", "/o.ts",
    ]  # fmt: skip


MP4_TAIL = ["-f", "mp4", "/t/o.mp4"]
FRAG = "frag_keyframe+empty_moov+default_base_moof"


@pytest.mark.parametrize("codec", ["ac3", "eac3", "AC3"])
def test_golden_mp4_with_ac3_delays_the_moov_when_fragmented(codec: str) -> None:
    argv = build_remux_command(
        "ff",
        Path("/a.mkv"),
        Path("/t/o.mp4"),
        remux_plan(),
        audio_source_codec=codec,
        fragmented=True,
    )
    assert argv == [
        "ff", *COMMON, "-i", "/a.mkv", "-map", "0:0", "-map", "0:1",
        "-c", "copy", "-sn", "-movflags", FRAG + "+delay_moov", *MP4_TAIL,
    ]  # fmt: skip


@pytest.mark.parametrize("codec", ["ac3", "eac3", "AC3"])
def test_golden_mp4_with_ac3_complete_file_is_plain_faststart(codec: str) -> None:
    argv = build_remux_command(
        "ff", Path("/a.mkv"), Path("/t/o.mp4"), remux_plan(), audio_source_codec=codec
    )
    assert argv == [
        "ff", *COMMON, "-i", "/a.mkv", "-map", "0:0", "-map", "0:1",
        "-c", "copy", "-sn", "-movflags", "+faststart", *MP4_TAIL,
    ]  # fmt: skip


def test_golden_mp4_with_aac_adds_adtstoasc() -> None:
    argv = build_remux_command(
        "ff", Path("/a.ts"), Path("/t/o.mp4"), remux_plan(), audio_source_codec="aac"
    )
    assert argv == [
        "ff", *COMMON, "-i", "/a.ts", "-map", "0:0", "-map", "0:1",
        "-c", "copy", "-bsf:a", "aac_adtstoasc", "-sn", "-movflags", "+faststart", *MP4_TAIL,
    ]  # fmt: skip


def test_golden_mp4_with_aac_fragmented_keeps_adtstoasc_and_delays_the_moov() -> None:
    argv = build_remux_command(
        "ff",
        Path("/a.ts"),
        Path("/t/o.mp4"),
        remux_plan(),
        audio_source_codec="aac",
        fragmented=True,
    )
    assert argv == [
        "ff", *COMMON, "-i", "/a.ts", "-map", "0:0", "-map", "0:1",
        "-c", "copy", "-bsf:a", "aac_adtstoasc", "-sn", "-movflags", FRAG + "+delay_moov",
        *MP4_TAIL,
    ]  # fmt: skip


@pytest.mark.parametrize("fragmented", [False, True])
@pytest.mark.parametrize("codec", ["mp3", "opus", "dts", "weird"])
def test_other_audio_codecs_add_nothing(codec: str, fragmented: bool) -> None:
    argv = build_remux_command(
        "ff",
        Path("/a"),
        Path("/t/o.mp4"),
        remux_plan(),
        audio_source_codec=codec,
        fragmented=fragmented,
    )
    flags = argv[argv.index("-movflags") + 1]
    assert "-bsf:a" not in argv and flags == (FRAG if fragmented else "+faststart")


@pytest.mark.parametrize("codec", [None, "", "  "])
def test_audio_plan_without_a_codec_is_rejected(codec: str | None) -> None:
    with pytest.raises(UnsupportedPlanError) as info:
        build_remux_command("ff", Path("/a"), Path("/o"), remux_plan(), audio_source_codec=codec)
    assert info.value.code == "transcode_plan_unsupported"


def test_plan_without_audio_needs_no_codec() -> None:
    argv = build_remux_command("ff", Path("/a"), Path("/o"), remux_plan("mp4", 0, None))
    assert argv.count("-map") == 1 and "-bsf:a" not in argv


async def test_remux_rejects_a_missing_codec_before_touching_the_disk(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedPlanError):
        await remux(Path("/m/in.mkv"), remux_plan(), ffmpeg="/nonexistent", out_dir=tmp_path / "o")
    assert not (tmp_path / "o").exists()


def _info(*codecs: tuple[int, str]) -> MediaInfo:
    return MediaInfo(
        path=Path("/a.mkv"),
        format_name="matroska,webm",
        size=1,
        audio=tuple(AudioStream(index=i, codec=c, channels=2) for i, c in codecs),
    )


def test_planned_audio_codec_follows_the_plan_index_not_the_position() -> None:
    info = _info((1, "aac"), (4, "ac3"))
    assert planned_audio_codec(info, remux_plan("mp4", 0, 4)) == "ac3"
    assert planned_audio_codec(info, remux_plan("mp4", 0, 1)) == "aac"


def test_planned_audio_codec_none_without_audio_or_for_a_stale_index() -> None:
    info = _info((1, "aac"))
    assert planned_audio_codec(info, remux_plan("mp4", 0, None)) is None
    assert planned_audio_codec(info, remux_plan("mp4", 0, 7)) is None
    assert planned_audio_codec(_info(), remux_plan()) is None


def test_codec_fixes_apply_to_mp4_with_audio_only() -> None:
    for container, codec in (("mpegts", "aac"), ("matroska", "ac3"), ("mp3", "aac")):
        argv = build_remux_command(
            "ff", Path("/a"), Path("/o"), remux_plan(container), audio_source_codec=codec
        )
        assert "-bsf:a" not in argv and "-movflags" not in argv, container
    argv = build_remux_command(
        "ff",
        Path("/a"),
        Path("/t/o.mp4"),
        remux_plan("mp4", 0, None),
        audio_source_codec="ac3",
        fragmented=True,
    )
    assert argv[argv.index("-movflags") + 1] == FRAG


@pytest.mark.parametrize("fragmented", [False, True])
def test_only_mp4_gets_movflags(fragmented: bool) -> None:
    for container in ("mpegts", "matroska", "webm", "mp3", "ogg"):
        argv = build_remux_command(
            "ff",
            Path("/a"),
            Path("/o"),
            remux_plan(container),
            audio_source_codec="aac",
            fragmented=fragmented,
        )
        assert "-movflags" not in argv, container
        assert argv[-3:] == ["-f", container, "/o"]


def test_audio_only_and_video_only_map_one_stream() -> None:
    audio_only = build_remux_command(
        "ff", Path("/a"), Path("/o"), remux_plan("mp3", None, 3), audio_source_codec="aac"
    )
    assert audio_only.count("-map") == 1 and "0:3" in audio_only
    video_only = build_remux_command(
        "ff", Path("/a"), Path("/o"), remux_plan("mp4", 4, None), audio_source_codec="aac"
    )
    assert video_only.count("-map") == 1 and "0:4" in video_only


def test_paths_become_absolute_so_a_dash_name_is_not_an_option(tmp_path: Path) -> None:
    argv = build_remux_command(
        "ff", Path("-evil.mkv"), Path("out.mp4"), remux_plan(), audio_source_codec="aac"
    )
    assert argv[argv.index("-i") + 1] == str(Path("-evil.mkv").absolute())
    assert argv[argv.index("-i") + 1].startswith("/")
    assert argv[-1] == str(Path("out.mp4").absolute())


def test_spaces_and_quotes_stay_one_argument() -> None:
    src = Path("/m/it's a film; rm -rf $HOME.mkv")
    argv = build_remux_command("ff", src, Path("/t/o.mp4"), remux_plan(), audio_source_codec="aac")
    assert str(src) in argv


@pytest.mark.parametrize(
    "bad",
    [
        PlayPlan(mode=PlayMode.DIRECT, container="mp4", video_index=0, audio_index=1),
        PlayPlan(
            mode=PlayMode.AUDIO_TRANSCODE,
            container="mp4",
            video_index=0,
            audio_index=1,
            audio_codec="aac",
        ),
        remux_plan(video=None, audio=None),
        remux_plan("avi"),
        remux_plan("flac"),
        remux_plan(""),
    ],
)
def test_unsupported_plans_are_rejected(bad: PlayPlan) -> None:
    with pytest.raises(UnsupportedPlanError) as info:
        build_remux_command("ff", Path("/a"), Path("/o"), bad, audio_source_codec="aac")
    assert info.value.code == "transcode_plan_unsupported"
    assert isinstance(info.value, TranscodeError)


def test_container_name_is_case_insensitive() -> None:
    assert build_remux_command(
        "ff", Path("/a"), Path("/o"), remux_plan("MP4"), audio_source_codec="aac"
    )[-3:-1] == [
        "-f",
        "mp4",
    ]


# ---- stale-file cleanup ----------------------------------------------------------------------


def test_cleanup_removes_only_our_files(tmp_path: Path) -> None:
    (tmp_path / f"{OUTPUT_PREFIX}a.mp4").write_bytes(b"x")
    (tmp_path / f"{OUTPUT_PREFIX}b.ts").write_bytes(b"x")
    (tmp_path / "keep.mp4").write_bytes(b"x")
    sub = tmp_path / f"{OUTPUT_PREFIX}dir"
    sub.mkdir()
    (sub / "inner").write_bytes(b"x")
    assert cleanup_stale(tmp_path) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{OUTPUT_PREFIX}dir", "keep.mp4"]
    assert (sub / "inner").exists()
    assert cleanup_stale(tmp_path) == 0


def test_cleanup_unlinks_a_symlink_without_following_it(tmp_path: Path) -> None:
    precious = tmp_path / "precious.txt"
    precious.write_text("data")
    work = tmp_path / "work"
    work.mkdir()
    (work / f"{OUTPUT_PREFIX}link.mp4").symlink_to(precious)
    (work / f"{OUTPUT_PREFIX}dirlink").symlink_to(tmp_path, target_is_directory=True)
    assert cleanup_stale(work) == 2
    assert precious.read_text() == "data"
    assert list(work.iterdir()) == []


def test_cleanup_missing_directory_is_fine(tmp_path: Path) -> None:
    assert cleanup_stale(tmp_path / "nope") == 0


def test_cleanup_defaults_to_the_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    stale = paths.ensure_dir(paths.temp_dir()) / f"{OUTPUT_PREFIX}old.mp4"
    stale.write_bytes(b"x")
    assert cleanup_stale() == 1
    assert not stale.exists()


@posix_only
def test_cleanup_skips_what_it_cannot_delete(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / f"{OUTPUT_PREFIX}x").write_bytes(b"x")
    locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running as a user that ignores directory permissions")
        assert cleanup_stale(locked) == 0
    finally:
        locked.chmod(stat.S_IRWXU)


# ---- running (fake ffmpeg scripts) -----------------------------------------------------------


def fake_ffmpeg(tmp_path: Path, body: str, name: str = "fake-ffmpeg") -> str:
    script = tmp_path / name
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


@posix_only
async def test_remux_success_returns_a_file_in_the_dir(tmp_path: Path) -> None:
    # the last argument is the output path
    fake = fake_ffmpeg(tmp_path, 'for a; do last="$a"; done; echo data > "$last"')
    out_dir = tmp_path / "tmp"
    result = await remux(
        Path("/m/in.mkv"), remux_plan(), ffmpeg=fake, out_dir=out_dir, audio_source_codec="aac"
    )
    assert result.parent == out_dir
    assert result.name.startswith(OUTPUT_PREFIX) and result.suffix == ".mp4"
    assert result.read_text() == "data\n"
    assert oct(out_dir.stat().st_mode & 0o777) == "0o700"


@posix_only
async def test_remux_uses_the_default_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    fake = fake_ffmpeg(tmp_path, 'for a; do last="$a"; done; : > "$last"')
    result = await remux(
        Path("/m/in.mkv"), remux_plan("mpegts"), ffmpeg=fake, audio_source_codec="aac"
    )
    # M2.2: outputs go to this process's own sub-directory of the temp dir
    assert result.parent.parent == paths.temp_dir() and result.suffix == ".ts"
    assert result.parent.name.startswith("inst-")


@posix_only
async def test_remux_failure_raises_and_deletes_the_partial_file(tmp_path: Path) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        'for a; do last="$a"; done; echo partial > "$last"; echo "boom /secret/x" >&2; exit 1',
    )
    out_dir = tmp_path / "tmp"
    with pytest.raises(TranscodeError) as info:
        await remux(
            Path("/m/in.mkv"), remux_plan(), ffmpeg=fake, out_dir=out_dir, audio_source_codec="aac"
        )
    assert info.value.code == "transcode_failed"
    assert "secret" not in str(info.value)
    assert list(out_dir.iterdir()) == []


async def test_remux_missing_ffmpeg(tmp_path: Path) -> None:
    with pytest.raises(FfmpegNotFoundError):
        await remux(
            Path("/m/in.mkv"),
            remux_plan(),
            ffmpeg=str(tmp_path / "nope"),
            out_dir=tmp_path,
            audio_source_codec="aac",
        )


async def test_remux_bad_plan_touches_nothing(tmp_path: Path) -> None:
    out_dir = tmp_path / "tmp"
    with pytest.raises(UnsupportedPlanError):
        await remux(Path("/m/in.mkv"), remux_plan("avi"), out_dir=out_dir, audio_source_codec="aac")
    assert not out_dir.exists()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers kill(0)
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except OSError:
        return False


@posix_only
async def test_cancel_kills_the_whole_process_group_and_deletes_the_file(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    fake = fake_ffmpeg(
        tmp_path,
        f'for a; do last="$a"; done; echo partial > "$last"; sleep 300 & echo $! > {pidfile}; wait',
    )
    out_dir = tmp_path / "tmp"
    task = asyncio.create_task(
        remux(
            Path("/m/in.mkv"), remux_plan(), ffmpeg=fake, out_dir=out_dir, audio_source_codec="aac"
        )
    )
    deadline = time.monotonic() + 5
    while not pidfile.exists() or not pidfile.read_text().strip():
        assert time.monotonic() < deadline, "fake ffmpeg did not start"
        await asyncio.sleep(0.02)
    child = int(pidfile.read_text())
    assert _alive(child)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    deadline = time.monotonic() + 5
    while _alive(child):
        assert time.monotonic() < deadline, "child of ffmpeg survived the cancel"
        await asyncio.sleep(0.02)
    assert list(out_dir.iterdir()) == []


@posix_only
async def test_child_left_holding_the_pipe_is_killed_after_a_normal_exit(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    fake = fake_ffmpeg(
        tmp_path,
        f'for a; do last="$a"; done; echo ok > "$last"; '
        f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}",
    )
    result = await remux(
        Path("/m/in.mkv"),
        remux_plan(),
        ffmpeg=fake,
        out_dir=tmp_path / "tmp",
        audio_source_codec="aac",
    )
    assert result.exists()
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while _alive(child):
        assert time.monotonic() < deadline, "leftover child survived"
        await asyncio.sleep(0.02)


@posix_only
async def test_info_log_has_no_directories(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = fake_ffmpeg(tmp_path, 'for a; do last="$a"; done; : > "$last"')
    with caplog.at_level("INFO", logger=transcode.log.name):
        await remux(
            Path("/very/private/dir/in.mkv"),
            remux_plan(),
            ffmpeg=fake,
            out_dir=tmp_path / "t",
            audio_source_codec="aac",
        )
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "in.mkv" in text and "/very/private" not in text


# ---- integration: real ffmpeg ----------------------------------------------------------------


@needs_media
async def test_remux_mkv_h264_aac_to_mp4(tmp_path: Path) -> None:
    source = await probe(MKV)
    chosen = remux_plan("mp4", source.video[0].index, source.audio[0].index)
    out = await remux(
        MKV, chosen, out_dir=tmp_path / "tmp", audio_source_codec=source.audio[0].codec
    )
    try:
        result = await probe(out)
    finally:
        out.unlink()
    assert result.container == "mp4"
    assert [(v.codec, v.profile, v.width, v.height) for v in result.video] == [
        (v.codec, v.profile, v.width, v.height) for v in source.video
    ]
    assert [(a.codec, a.channels) for a in result.audio] == [
        (a.codec, a.channels) for a in source.audio
    ]
    assert result.subtitles == ()
    assert list(out.parent.iterdir()) == []


def _top_level_boxes(data: bytes) -> list[bytes]:
    boxes, pos = [], 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos : pos + 4], "big")
        boxes.append(data[pos + 4 : pos + 8])
        pos += size or len(data)
    return boxes


@needs_media
async def test_remux_output_is_fragmented_when_asked(tmp_path: Path) -> None:
    out = await remux(
        MKV, remux_plan("mp4", 0, 1), out_dir=tmp_path, audio_source_codec="aac", fragmented=True
    )
    data = out.read_bytes()
    assert b"moof" in data and b"mvex" in data  # fragments, empty moov with mvex


@needs_media
async def test_remux_output_default_is_plain_faststart_mp4(tmp_path: Path) -> None:
    """A complete file: moov before mdat, no fragments (the layout a Gen1 played)."""
    out = await remux(MKV, remux_plan("mp4", 0, 1), out_dir=tmp_path, audio_source_codec="aac")
    boxes = _top_level_boxes(out.read_bytes())
    assert b"moof" not in boxes and b"mvex" not in out.read_bytes()
    assert boxes.index(b"moov") < boxes.index(b"mdat")


@needs_media
async def test_remux_keeps_only_the_planned_streams(tmp_path: Path) -> None:
    out = await remux(MKV, remux_plan("mp4", 0, None), out_dir=tmp_path, audio_source_codec="aac")
    result = await probe(out)
    assert len(result.video) == 1 and result.audio == ()


@needs_media
async def test_remux_of_a_garbage_file_fails_cleanly(tmp_path: Path) -> None:
    junk = tmp_path / "junk.mkv"
    junk.write_bytes(os.urandom(4096))
    with pytest.raises(TranscodeError):
        await remux(junk, remux_plan(), out_dir=tmp_path / "tmp", audio_source_codec="aac")
    assert list((tmp_path / "tmp").iterdir()) == []


# ----------------------------------------------------------------------
# M11.3 round 2 tester attacks: remux on top of TranscodeJob, cancel-safe start(), hostile config
# files and environment, temp space error paths, hostile ffmpeg output.

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="PR_SET_PDEATHSIG and /proc")

LAST = 'for a; do last="$a"; done; '


def rplan_video_only(container: str = "mp4") -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container=container, video_index=0, audio_index=None)


def fake(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake-ffmpeg"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


def group_gone(pgid: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return True  # the id now belongs to somebody else's group
        time.sleep(0.02)
    return False


def pid_gone(pid: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return True
        if state == "Z":
            return True
        time.sleep(0.02)
    return False


# ---- remux on top of TranscodeJob ------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("delay", [0, 0.001, 0.004, 0.01, 0.03, 0.08, 0.2])
async def test_remux_cancel_leaves_no_group_no_file_no_pid(tmp_path: Path, delay: float) -> None:
    pidfile = tmp_path / "pid"
    exe = fake(
        tmp_path,
        f'{LAST}{HOLDERS}echo p > "$last"; '
        f"echo $$ > {pidfile}.tmp; mv {pidfile}.tmp {pidfile}; wait",
    )
    out_dir = tmp_path / "o"
    task = asyncio.create_task(
        remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg=exe, out_dir=out_dir)
    )
    await asyncio.sleep(delay)
    task.cancel()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    await asyncio.sleep(0.3)
    if pidfile.exists():
        assert await asyncio.to_thread(group_gone, int(pidfile.read_text()))
    assert not out_dir.exists() or list(out_dir.iterdir()) == []
    assert not transcode._live_groups


@posix_only
async def test_remux_timeout_holds_for_a_grandchild_holding_the_pipes(tmp_path: Path) -> None:
    exe = fake(tmp_path, f"{HOLDERS}wait")
    t0 = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg=exe, out_dir=tmp_path / "o"), 0.6
        )
    assert time.monotonic() - t0 < 5
    assert list((tmp_path / "o").iterdir()) == []
    assert not transcode._live_groups


@posix_only
async def test_remux_parallel_cancel_storm(tmp_path: Path) -> None:
    exe = fake(tmp_path, f'{LAST}{HOLDERS}echo p > "$last"; wait')
    out_dir = tmp_path / "o"
    tasks = [
        asyncio.create_task(
            remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg=exe, out_dir=out_dir)
        )
        for _ in range(12)
    ]
    await asyncio.sleep(0.15)
    for t in tasks[::2]:
        t.cancel()
    await asyncio.sleep(0.15)
    for t in tasks[1::2]:
        t.cancel()
    results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 15)
    assert all(isinstance(r, asyncio.CancelledError) for r in results), results
    await asyncio.sleep(0.3)
    assert list(out_dir.iterdir()) == []
    assert not transcode._live_groups


@posix_only
@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("echo 'No space left on device' >&2; exit 1", DiskFullError),
        ("echo 'moov atom not found' >&2; exit 1", BadInputError),
        ("exit 3", TranscodeError),
        (f'{LAST}echo p > "$last"; exit 0', None),
        ("exit 0", TranscodeError),  # success without an output file
        (f'{LAST}echo p > "$last"; echo "Disk quota exceeded" >&2; exit 1', DiskFullError),
        (f'{LAST}echo p > "$last"; kill -9 $$', TranscodeError),  # killed by a signal
    ],
)
async def test_remux_failure_classification_and_cleanup(
    tmp_path: Path, body: str, error: type[TranscodeError] | None
) -> None:
    exe = fake(tmp_path, body)
    out_dir = tmp_path / "o"
    if error is None:
        result = await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg=exe, out_dir=out_dir)
        assert result.is_file() and result.parent == out_dir
        assert len(list(out_dir.iterdir())) == 1  # the caller owns it
    else:
        with pytest.raises(TranscodeError) as info:
            await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg=exe, out_dir=out_dir)
        assert type(info.value) is error
        assert str(info.value) == "ffmpeg failed"
        assert list(out_dir.iterdir()) == []
    assert not transcode._live_groups


async def test_remux_missing_ffmpeg_and_nul_in_executable(tmp_path: Path) -> None:
    with pytest.raises(FfmpegNotFoundError):
        await remux(
            Path("/m/in.mkv"), rplan_video_only(), ffmpeg=str(tmp_path / "nope"), out_dir=tmp_path
        )
    with pytest.raises(TranscodeError):
        await remux(Path("/m/in\0.mkv"), rplan_video_only(), ffmpeg="true", out_dir=tmp_path)
    with pytest.raises(TranscodeError):
        await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg="tr\0ue", out_dir=tmp_path)
    not_exec = tmp_path / "plain"
    await asyncio.to_thread(not_exec.write_text, "x")
    with pytest.raises(TranscodeError):  # PermissionError: typed, not a raw OSError
        await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg=str(not_exec), out_dir=tmp_path)
    assert await asyncio.to_thread(lambda: list(tmp_path.glob("job-*"))) == []


@posix_only
async def test_remux_floods_do_not_hang_or_grow(tmp_path: Path) -> None:
    exe = fake(
        tmp_path,
        f'{LAST}head -c 30000000 /dev/zero | tr "\\0" "a" >&2 & '
        'head -c 30000000 /dev/zero | tr "\\0" "b" & '
        f'wait; echo >&2; echo "No space left on device" >&2; exit 1',
    )
    with pytest.raises(DiskFullError):
        await asyncio.wait_for(
            remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg=exe, out_dir=tmp_path / "o"), 30
        )
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_remux_unusable_out_dir_is_typed(tmp_path: Path) -> None:
    afile = tmp_path / "file"
    afile.write_text("x")
    with pytest.raises(TranscodeError):
        await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg="true", out_dir=afile)
    with pytest.raises(TranscodeError):
        await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg="true", out_dir=afile / "sub")
    with pytest.raises(TranscodeError):
        await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg="true", out_dir=Path("a\0b"))


@posix_only
async def test_remux_default_dir_unusable_configured_root_is_typed(tmp_path: Path) -> None:
    ro = tmp_path / "ro"
    ro.mkdir(mode=0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as a user that ignores permissions")
        tempspace.configure(ro / "chromecastplaylist-tmp")
        with pytest.raises(TranscodeError):
            await remux(Path("/m/in.mkv"), rplan_video_only(), ffmpeg="true")
    finally:
        tempspace.configure(None)
        ro.chmod(0o700)


# ---- parent death while remux runs (own processes) ----------------------------------------------

REMUX_PARENT = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from chromecastplaylist.core.models import PlayMode, PlayPlan
    from chromecastplaylist.core.transcode import remux

    plan = PlayPlan(mode=PlayMode.REMUX, container="matroska", video_index=0, audio_index=None)
    asyncio.run(remux(Path(sys.argv[3]), plan, ffmpeg=sys.argv[1], out_dir=Path(sys.argv[2])))
    """
)


def _wait_for_file(path: Path, timeout: float = 10.0) -> str:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.02)
    raise AssertionError(f"{path.name} never appeared")


@linux_only
@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_to_the_parent_of_a_fake_remux_kills_its_whole_group(
    tmp_path: Path, sig: signal.Signals
) -> None:
    pidfile = tmp_path / "pid"
    childfile = tmp_path / "child"
    exe = fake(
        tmp_path,
        f"sleep 300 & echo $! > {childfile}.tmp; mv {childfile}.tmp {childfile}; "
        f"echo $$ > {pidfile}.tmp; mv {pidfile}.tmp {pidfile}; wait",
    )
    parent = subprocess.Popen(
        [sys.executable, "-I", "-c", REMUX_PARENT, exe, str(tmp_path / "o"), "in.mkv"],
        cwd=tmp_path,
        stderr=subprocess.DEVNULL,
        # A bg job (SIGINT) or nohup (SIGHUP) passes SIG_IGN down; the parent would ignore sig.
        preexec_fn=lambda: [
            signal.signal(s, signal.SIG_DFL) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        ],
    )
    try:
        ffmpeg_pid = int(_wait_for_file(pidfile))
        child = int(_wait_for_file(childfile))
        parent.send_signal(sig)
        parent.wait(15)
        assert pid_gone(ffmpeg_pid), f"ffmpeg survived {sig.name} of its parent"
        # SIGKILL/SIGTERM run no Python code: only PDEATHSIG (ffmpeg itself) is guaranteed there;
        # the child of the shell is reported, not required, for those two.
        if sig is signal.SIGINT:
            assert pid_gone(child), f"child of ffmpeg survived {sig.name} (atexit kill)"
    finally:
        parent.kill()
        parent.wait()
        for p in (pidfile, childfile):
            if p.exists():
                with contextlib.suppress(ProcessLookupError, ValueError):
                    os.kill(int(p.read_text()), signal.SIGKILL)


# ----------------------------------------------------------------------
# M1.7 tester attacks on ``core/transcode.py``: real-ffmpeg matrix, hostile names, cancel races,
# fault-injecting fake ffmpeg scripts, cleanup edge cases.

MEDIA = ROOT / "tests" / "media"
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")
needs_mkv = pytest.mark.skipif(
    not (HAVE_FFMPEG and MKV.is_file()), reason="needs ffmpeg and the generated tests/media"
)


def rplan(container: str = "mp4", video: int | None = 0, audio: int | None = 1) -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container=container, video_index=video, audio_index=audio)


async def _wait_gone(pid: int) -> None:
    deadline = time.monotonic() + 5
    while _alive(pid):
        assert time.monotonic() < deadline, "process survived"
        await asyncio.sleep(0.02)


# ---- real ffmpeg: streams survive, subtitles dropped -----------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize(
    "name", ["sub_srt.mkv", "sub_pgs.mkv", "sub_ass.mkv", "sub_multi_lang.mkv"]
)
async def test_subtitle_sources_remux_without_subtitle_streams(tmp_path: Path, name: str) -> None:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip("fixture not generated")
    s = await probe(src)
    out = await remux(
        src,
        rplan("mp4", s.video[0].index, s.audio[0].index),
        out_dir=tmp_path,
        audio_source_codec=s.audio[0].codec,
    )
    r = await probe(out)
    assert r.container == "mp4" and r.subtitles == ()
    assert [(v.codec, v.profile, v.level, v.width, v.height) for v in r.video] == [
        (v.codec, v.profile, v.level, v.width, v.height) for v in s.video
    ]
    assert [(a.codec, a.channels) for a in r.audio] == [(a.codec, a.channels) for a in s.audio]


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "container"),
    [
        ("container_mkv.mkv", "matroska"),
        ("container_mkv.mkv", "mpegts"),
        ("container_ts.ts", "mpegts"),
        ("container_webm.webm", "webm"),
        ("container_mkv.mkv", "mp4"),
    ],
)
async def test_every_writable_container_probes_back(
    tmp_path: Path, name: str, container: str
) -> None:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip("fixture not generated")
    s = await probe(src)
    out = await remux(
        src,
        rplan(container, s.video[0].index, s.audio[0].index),
        out_dir=tmp_path,
        audio_source_codec=s.audio[0].codec,
    )
    r = await probe(out)
    assert r.container == container
    assert [v.codec for v in r.video] == [v.codec for v in s.video]
    assert [a.codec for a in r.audio] == [a.codec for a in s.audio]


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "container"),
    [
        ("audio_mp3_stereo.mp4", "mp3"),
        ("audio_opus_stereo.mkv", "ogg"),
        ("audio_opus_stereo.mkv", "webm"),
        ("audio_flac_stereo.mkv", "ogg"),
    ],
)
async def test_audio_only_plans_drop_the_cover_video(
    tmp_path: Path, name: str, container: str
) -> None:
    src = MEDIA / name
    if not src.is_file():
        pytest.skip("fixture not generated")
    s = await probe(src)
    out = await remux(
        src,
        rplan(container, None, s.audio[0].index),
        out_dir=tmp_path,
        audio_source_codec=s.audio[0].codec,
    )
    r = await probe(out)
    assert r.video == () and [a.codec for a in r.audio] == [s.audio[0].codec]


@needs_ffmpeg
async def test_wrong_codec_for_container_is_a_clean_failure(tmp_path: Path) -> None:
    """AAC cannot go into an mp3 file: ffmpeg refuses, we raise and leave nothing behind."""
    src = MEDIA / "audio_aac_stereo.mp4"
    if not src.is_file():
        pytest.skip("fixture not generated")
    with pytest.raises(TranscodeError):
        await remux(src, rplan("mp3", None, 1), out_dir=tmp_path / "t", audio_source_codec="aac")
    assert list((tmp_path / "t").iterdir()) == []


@needs_ffmpeg
async def test_missing_stream_index_is_a_clean_failure(tmp_path: Path) -> None:
    if not MKV.is_file():
        pytest.skip("fixture not generated")
    with pytest.raises(TranscodeError):
        await remux(MKV, rplan("mp4", 99, None), out_dir=tmp_path / "t", audio_source_codec="aac")
    assert list((tmp_path / "t").iterdir()) == []


async def _engine_remux_runs(tmp_path: Path) -> tuple[int, list[str]]:
    ran, failures = 0, []
    for src in sorted(MEDIA.iterdir()):
        if not src.is_file() or src.suffix == ".srt":
            continue
        media = await probe(src)
        for name, profile in devices.PROFILES.items():
            try:
                p = plan(media, profile)
            except PlanError:
                continue
            if p.mode is not PlayMode.REMUX:
                continue
            try:
                codec = next((a.codec for a in media.audio if a.index == p.audio_index), None)
                out = await remux(src, p, out_dir=tmp_path, audio_source_codec=codec)
            except TranscodeError:
                failures.append(f"{src.name}/{name}/{p.container}")
                continue
            r = await probe(out)
            out.unlink()
            ran += 1
            assert r.container == p.container, (src.name, name)
            assert r.subtitles == ()
            assert len(r.video) == (p.video_index is not None), (src.name, name)
            assert len(r.audio) == (p.audio_index is not None), (src.name, name)
    return ran, failures


@needs_mkv
async def test_decision_engine_remux_plans_run_end_to_end(tmp_path: Path) -> None:
    """Every REMUX plan the engine makes for a fixture (all profiles) runs and probes back."""
    ran, failures = await _engine_remux_runs(tmp_path)
    assert failures == []
    assert ran >= 20  # guards against the loop silently doing nothing


# ---- hostile names ---------------------------------------------------------------------------

HOSTILE = [
    "-evil.mkv",
    "-i.mkv",
    "a b.mkv",
    'it\'s "q".mkv',
    "new\nline.mkv",
    "ünï\U0001f600.mkv",
    "concat:x|y.mkv",
    "http:z.mkv",
    "file:foo.mkv",
    "pipe:1.mkv",
    "a;b$(touch pwned).mkv",
]


@needs_mkv
@pytest.mark.parametrize("name", HOSTILE)
async def test_hostile_source_names_are_plain_files(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    src = tmp_path / name
    shutil.copy(MKV, src)
    out = await remux(src, rplan(), out_dir=tmp_path / "o", audio_source_codec="aac")
    assert (await probe(out)).container == "mp4"
    assert not (tmp_path / "pwned").exists()


@needs_mkv
async def test_relative_dash_source_and_symlink_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    shutil.copy(MKV, tmp_path / "-rel.mkv")
    (tmp_path / "link.mkv").symlink_to(MKV)
    for src in (Path("-rel.mkv"), tmp_path / "link.mkv"):
        out = await remux(src, rplan(), out_dir=tmp_path / "o", audio_source_codec="aac")
        assert (await probe(out)).container == "mp4"


@needs_ffmpeg
async def test_missing_or_directory_source_fails_cleanly(tmp_path: Path) -> None:
    for src in (tmp_path / "nope.mkv", tmp_path):
        with pytest.raises(TranscodeError) as info:
            await remux(src, rplan(), out_dir=tmp_path / "o", audio_source_codec="aac")
        assert str(tmp_path) not in str(info.value)
    assert list((tmp_path / "o").iterdir()) == []


# ---- output directory problems ---------------------------------------------------------------


async def test_output_dir_that_is_a_file_raises_transcode_error(tmp_path: Path) -> None:
    f = tmp_path / "afile"
    f.write_text("x")
    for d in (f, f / "sub"):
        with pytest.raises(TranscodeError) as info:
            await remux(Path("/m/in.mkv"), rplan(), out_dir=d, audio_source_codec="aac")
        assert str(tmp_path) not in str(info.value)


@posix_only
async def test_unwritable_output_dir_raises_transcode_error_and_leaves_nothing(
    tmp_path: Path,
) -> None:
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("user ignores directory permissions")
        # real ffmpeg is not needed: any exit != 0 or a missing file must surface as an error
        fake = fake_ffmpeg(tmp_path, LAST + 'echo x > "$last"; exit $?')
        with pytest.raises(TranscodeError):
            await remux(
                Path("/m/in.mkv"), rplan(), ffmpeg=fake, out_dir=ro, audio_source_codec="aac"
            )
        assert list(ro.iterdir()) == []
    finally:
        ro.chmod(stat.S_IRWXU)


# ---- fault injection with fake ffmpeg --------------------------------------------------------


@posix_only
async def test_stderr_flood_does_not_deadlock(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, LAST + ': > "$last"; head -c 20000000 /dev/zero | tr "\\0" e >&2')
    out = await asyncio.wait_for(
        remux(
            Path("/m/in.mkv"),
            rplan(),
            ffmpeg=fake,
            out_dir=tmp_path / "o",
            audio_source_codec="aac",
        ),
        20,
    )
    assert out.exists()


@posix_only
async def test_stderr_flood_with_failure_does_not_leak_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        LAST + 'echo "/very/secret/path leaked" >&2; head -c 3000000 /dev/zero >&2; exit 3',
    )
    with caplog.at_level("INFO"), pytest.raises(TranscodeError) as info:
        await remux(
            Path("/m/in.mkv"),
            rplan(),
            ffmpeg=fake,
            out_dir=tmp_path / "o",
            audio_source_codec="aac",
        )
    assert "secret" not in str(info.value)
    assert "secret" not in "\n".join(r.getMessage() for r in caplog.records)


@posix_only
async def test_nonzero_exit_after_a_complete_looking_file_deletes_it(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, LAST + 'echo complete > "$last"; exit 1')
    with pytest.raises(TranscodeError):
        await remux(
            Path("/m/in.mkv"),
            rplan(),
            ffmpeg=fake,
            out_dir=tmp_path / "o",
            audio_source_codec="aac",
        )
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_exit_zero_without_output_file_is_an_error(tmp_path: Path) -> None:
    """Contract: a returned path exists (T-M17-1)."""
    fake = fake_ffmpeg(tmp_path, "exit 0")
    try:
        out = await remux(
            Path("/m/in.mkv"),
            rplan(),
            ffmpeg=fake,
            out_dir=tmp_path / "o",
            audio_source_codec="aac",
        )
    except TranscodeError:
        return
    assert out.exists(), "remux returned a path to a file that does not exist"


@posix_only
async def test_term_ignoring_ffmpeg_is_killed_on_double_cancel(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    fake = fake_ffmpeg(
        tmp_path,
        f'trap "" TERM INT HUP; {LAST}echo p > "$last"; echo $$ > {pidfile}; sleep 300 & wait',
    )
    out_dir = tmp_path / "o"
    task = asyncio.create_task(
        remux(Path("/m/in.mkv"), rplan(), ffmpeg=fake, out_dir=out_dir, audio_source_codec="aac")
    )
    deadline = time.monotonic() + 5
    while not pidfile.exists() or not pidfile.read_text().strip():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    pid = int(pidfile.read_text())
    task.cancel()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _wait_gone(pid)
    assert list(out_dir.iterdir()) == []


@posix_only
@pytest.mark.parametrize("delay", [0, 0.0005, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1])
async def test_cancel_at_every_phase_leaves_no_file_and_no_process(
    tmp_path: Path, delay: float
) -> None:
    pidfile = tmp_path / f"pid-{delay}"
    fake = fake_ffmpeg(tmp_path, f'{LAST}echo p > "$last"; echo $$ > {pidfile}; sleep 300')
    out_dir = tmp_path / "o"
    task = asyncio.create_task(
        remux(Path("/m/in.mkv"), rplan(), ffmpeg=fake, out_dir=out_dir, audio_source_codec="aac")
    )
    await asyncio.sleep(delay)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    if pidfile.exists() and pidfile.read_text().strip():
        await _wait_gone(int(pidfile.read_text()))
    else:
        # cancelled before the script wrote its pid: give a started shell time, then check files
        await asyncio.sleep(0.3)
        if pidfile.exists() and pidfile.read_text().strip():
            await _wait_gone(int(pidfile.read_text()))
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


@posix_only
async def test_wait_for_timeout_kills_the_job(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    fake = fake_ffmpeg(tmp_path, f"echo $$ > {pidfile}; sleep 300")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            remux(
                Path("/m/in.mkv"),
                rplan(),
                ffmpeg=fake,
                out_dir=tmp_path / "o",
                audio_source_codec="aac",
            ),
            0.5,
        )
    await _wait_gone(int(pidfile.read_text()))
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_cancel_right_after_completion_is_consistent(tmp_path: Path) -> None:
    """Either the task finished (file exists, caller owns it) or it was cancelled (no file)."""
    fake = fake_ffmpeg(tmp_path, LAST + ': > "$last"')
    out_dir = tmp_path / "o"
    task = asyncio.create_task(
        remux(Path("/m/in.mkv"), rplan(), ffmpeg=fake, out_dir=out_dir, audio_source_codec="aac")
    )
    await asyncio.sleep(0.12)
    task.cancel()
    try:
        out = await task
    except asyncio.CancelledError:
        assert not out_dir.exists() or list(out_dir.iterdir()) == []
    else:
        assert out.exists()


@posix_only
async def test_concurrent_jobs_get_distinct_files(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, LAST + 'echo x > "$last"')
    outs = await asyncio.gather(
        *(
            remux(
                Path("/m/in.mkv"),
                rplan(),
                ffmpeg=fake,
                out_dir=tmp_path / "o",
                audio_source_codec="aac",
            )
            for _ in range(20)
        )
    )
    assert len({o.name for o in outs}) == 20 and all(o.exists() for o in outs)


# ---- cleanup_stale edge cases ----------------------------------------------------------------


def test_cleanup_when_directory_is_a_file(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_text("x")
    assert cleanup_stale(f) == 0
    assert f.exists()


def test_cleanup_through_a_symlinked_temp_dir_and_broken_links(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / f"{OUTPUT_PREFIX}a.mp4").write_bytes(b"x")
    (real / f"{OUTPUT_PREFIX}broken").symlink_to(tmp_path / "gone")
    (real / "other").write_bytes(b"x")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    assert cleanup_stale(link) == 2
    assert [p.name for p in real.iterdir()] == ["other"]


def test_cleanup_only_prefix_at_start_of_name(tmp_path: Path) -> None:
    for n in ("xjob-1", "Job-1", "myjob-", "job", "job-"):
        (tmp_path / n).write_bytes(b"x")
    assert cleanup_stale(tmp_path) == 1  # only "job-" (prefix alone) matches
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Job-1", "job", "myjob-", "xjob-1"]


def test_cleanup_race_with_a_vanishing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(5):
        (tmp_path / f"{OUTPUT_PREFIX}{i}").write_bytes(b"x")
    real_unlink = Path.unlink

    def racy(self: Path, missing_ok: bool = False) -> None:
        real_unlink(self)
        raise FileNotFoundError  # another process removed it first

    monkeypatch.setattr(Path, "unlink", racy)
    assert cleanup_stale(tmp_path) == 0  # all raced: none counted, none raised
    monkeypatch.undo()
    assert list(tmp_path.iterdir()) == []


def test_cleanup_default_dir_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "never-made"))
    assert cleanup_stale() == 0
    assert not paths.temp_dir().exists()


# ---- round 2: codec-conditional fixes (T-M17-2 re-check) ---------------------------------------


def _gen(tmp_path: Path, name: str, *args: str, inputs: tuple[str, ...] = ()) -> Path:
    """Make a tiny source with ffmpeg lavfi (2 s)."""
    import subprocess

    out = tmp_path / name
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25"]
    cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", *inputs]
    cmd += ["-t", "2", *args, str(out)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)
    return out


async def _remux_probe(src: Path, tmp_path: Path, p: PlayPlan, codec: str | None):  # type: ignore[no-untyped-def]
    media = await probe(src)
    out = await remux(src, p, out_dir=tmp_path / "o", audio_source_codec=codec)
    try:
        return media, await probe(out)
    finally:
        out.unlink()


AAC_CASES = {
    "aac_lc_stereo_ts": ("a.ts", ["-ac", "2", "-c:v", "libx264", "-c:a", "aac"]),
    "aac_lc_51_ts": ("a51.ts", ["-ac", "6", "-c:v", "libx264", "-c:a", "aac"]),
    "aac_he_ts": ("he.ts", ["-c:v", "libx264", "-c:a", "libfdk_aac", "-profile:a", "aac_he"]),
    "aac_lc_mkv": ("a.mkv", ["-c:v", "libx264", "-c:a", "aac"]),
    "aac_lc_mp4": ("a.mp4", ["-c:v", "libx264", "-c:a", "aac"]),
}


@needs_ffmpeg
@pytest.mark.parametrize("case", sorted(AAC_CASES))
async def test_aac_sources_into_mp4_keep_codec_and_channels(tmp_path: Path, case: str) -> None:
    name, args = AAC_CASES[case]
    try:
        src = _gen(tmp_path, name, *args)
    except Exception:
        pytest.skip("local ffmpeg cannot build this source")
    for codec in ("aac", "AAC"):  # odd case must work too
        a, b = await _remux_probe(src, tmp_path, rplan("mp4", 0, 1), codec)
        assert b.container == "mp4"
        assert (b.audio[0].codec, b.audio[0].channels) == (a.audio[0].codec, a.audio[0].channels)
        assert b.video[0].codec == a.video[0].codec


@needs_ffmpeg
@pytest.mark.parametrize("codec", ["ac3", "eac3"])
@pytest.mark.parametrize("channels", [2, 6])
async def test_ac3_family_into_mp4_keeps_channels(
    tmp_path: Path, codec: str, channels: int
) -> None:
    src = _gen(tmp_path, "x.mkv", "-ac", str(channels), "-c:v", "libx264", "-c:a", codec)
    for spelled in (codec, codec.upper()):
        a, b = await _remux_probe(src, tmp_path, rplan("mp4", 0, 1), spelled)
        assert (b.audio[0].codec, b.audio[0].channels) == (codec, channels)
        assert b.video[0].codec == a.video[0].codec


@needs_ffmpeg
async def test_ac3_with_late_first_keyframe_and_audio_only(tmp_path: Path) -> None:
    # keyframe only every 50 frames (2 s): the delayed moov must still work
    src = _gen(tmp_path, "late.mkv", "-c:v", "libx264", "-g", "500", "-c:a", "ac3")
    _, b = await _remux_probe(src, tmp_path, rplan("mp4", 0, 1), "ac3")
    assert b.audio[0].codec == "ac3"
    _, b = await _remux_probe(src, tmp_path, rplan("mp4", None, 1), "ac3")
    assert b.audio[0].codec == "ac3" and b.video == ()


@needs_ffmpeg
async def test_codec_of_the_planned_stream_not_the_first_one(tmp_path: Path) -> None:
    """Two audio streams: AAC first, AC-3 second; the plan picks the AC-3 one (index 2)."""
    src = _gen(
        tmp_path,
        "two.mkv",
        *[
            "-map",
            "0",
            "-map",
            "1",
            "-map",
            "2",
            "-c:v",
            "libx264",
            "-c:a:0",
            "aac",
            "-c:a:1",
            "ac3",
        ],
        inputs=("-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000"),
    )
    media = await probe(src)
    assert [x.codec for x in media.audio] == ["aac", "ac3"]
    ac3 = media.audio[1]
    _, b = await _remux_probe(src, tmp_path, rplan("mp4", 0, ac3.index), ac3.codec)
    assert b.audio[0].codec == "ac3"
    first = media.audio[0]
    _, b = await _remux_probe(src, tmp_path, rplan("mp4", 0, first.index), first.codec)
    assert b.audio[0].codec == "aac"


@needs_ffmpeg
@pytest.mark.parametrize("wrong", [None, "aac", "mp3", "", "weird"])
async def test_wrong_or_missing_codec_hint_never_hangs_or_leaks(
    tmp_path: Path, wrong: str | None
) -> None:
    """A bad hint on AC-3 (aac_adtstoasc rejects AC-3) fails cleanly or works; never raises raw."""
    src = _gen(tmp_path, "x.mkv", "-c:v", "libx264", "-c:a", "ac3")
    out_dir = tmp_path / "o"
    try:
        out = await remux(src, rplan("mp4", 0, 1), out_dir=out_dir, audio_source_codec=wrong)
    except TranscodeError as exc:
        assert str(src) not in str(exc)
        assert not out_dir.exists() or list(out_dir.iterdir()) == []  # missing codec: before disk
    else:
        out.unlink()


@needs_ffmpeg
async def test_delay_moov_hint_on_aac_source_is_harmless(tmp_path: Path) -> None:
    src = _gen(tmp_path, "x.mkv", "-c:v", "libx264", "-c:a", "aac")
    _, b = await _remux_probe(src, tmp_path, rplan("mp4", 0, 1), "ac3")
    assert b.audio[0].codec == "aac"


@needs_ffmpeg
@pytest.mark.parametrize("target", ["matroska", "webm"])
async def test_codec_hint_does_not_touch_other_containers(tmp_path: Path, target: str) -> None:
    src = _gen(tmp_path, "x.mkv", "-c:v", "libvpx-vp9", "-c:a", "libopus")
    p = rplan(target, 0, 1)
    _, b = await _remux_probe(src, tmp_path, p, "aac")
    assert b.audio[0].codec == "opus"


@posix_only
async def test_zero_byte_output_is_accepted_and_returned(tmp_path: Path) -> None:
    """Documented decision: exit 0 plus an existing (even empty) file counts as success."""
    fake = fake_ffmpeg(tmp_path, LAST + ': > "$last"')
    out = await remux(
        Path("/m/in.mkv"), rplan(), ffmpeg=fake, out_dir=tmp_path / "o", audio_source_codec="aac"
    )
    assert out.is_file() and out.stat().st_size == 0
    out.unlink()


@posix_only
async def test_exit_zero_with_directory_at_output_is_an_error(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, LAST + 'mkdir "$last"')
    with pytest.raises(TranscodeError):
        await remux(
            Path("/m/in.mkv"),
            rplan(),
            ffmpeg=fake,
            out_dir=tmp_path / "o",
            audio_source_codec="aac",
        )


# ----------------------------------------------------------------------
# M1.7.4 tester: remux needs the audio codec; planned_audio_codec; SIGINT tests under a bg job.


def plan_va(video: int | None = 0, audio: int | None = 1, container: str = "mp4") -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container=container, video_index=video, audio_index=audio)


def _names(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir())


def cmd(p: PlayPlan, codec: str | None) -> list[str]:
    return build_remux_command(
        "ff", Path("/a.mkv"), Path("/t/o.mp4"), p, audio_source_codec=codec, fragmented=True
    )


# ---- codec spelling ------------------------------------------------------------------------


@pytest.mark.parametrize("codec", ["AAC", "Aac", " aac ", "\taac\n"])
def test_aac_spellings_all_get_adtstoasc(codec: str) -> None:
    assert "aac_adtstoasc" in cmd(plan_va(), codec)


@pytest.mark.parametrize("codec", ["Ac3", "AC-3".replace("-", ""), "EAC3", " eac3 ", "E-AC3"])
def test_ac3_family_spellings_delay_the_moov_or_add_nothing(codec: str) -> None:
    argv = cmd(plan_va(), codec)
    flags = argv[argv.index("-movflags") + 1]
    if codec.strip().lower() in ("ac3", "eac3"):
        assert flags == FRAG + "+delay_moov"
    else:  # not a known name: never rejected, adds nothing
        assert flags == FRAG


@pytest.mark.parametrize("codec", [None, "", " ", "\t\n", "   \t"])
@pytest.mark.parametrize("container", ["mp4", "matroska", "webm", "mpegts", "mp3"])
def test_missing_codec_rejected_for_every_container_when_audio_is_planned(
    codec: str | None, container: str
) -> None:
    with pytest.raises(UnsupportedPlanError) as info:
        cmd(plan_va(0, 1, container), codec)
    assert info.value.code == "transcode_plan_unsupported"
    assert "/a.mkv" not in str(info.value)


@pytest.mark.parametrize("codec", [None, "", "aac", "AC3"])
def test_no_audio_plan_ignores_any_codec(codec: str | None) -> None:
    argv = cmd(plan_va(0, None), codec)
    assert argv.count("-map") == 1 and "-bsf:a" not in argv
    assert argv[argv.index("-movflags") + 1] == FRAG  # a codec hint never adds delay_moov


def test_audio_index_zero_counts_as_audio() -> None:
    with pytest.raises(UnsupportedPlanError):
        cmd(plan_va(None, 0), None)
    assert cmd(plan_va(None, 0), "mp3").count("-map") == 1


def test_unsupported_plan_error_is_a_transcode_error() -> None:
    assert issubclass(UnsupportedPlanError, TranscodeError)


# ---- remux: fails before any disk work -------------------------------------------------------


@pytest.mark.parametrize("codec", [None, "", "  "])
async def test_missing_codec_beats_every_disk_problem(tmp_path: Path, codec: str | None) -> None:
    f = tmp_path / "file"
    f.write_text("x")
    for d in (tmp_path / "new", f, f / "sub", tmp_path / "a" / "b" / "c"):
        with pytest.raises(UnsupportedPlanError):
            await remux(Path("/m/in.mkv"), plan_va(), ffmpeg="/nonexistent", out_dir=d,
                        audio_source_codec=codec)  # fmt: skip
    assert _names(tmp_path) == ["file"]


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a non-root POSIX user")
async def test_missing_codec_in_a_readonly_dir_is_a_plan_error(tmp_path: Path) -> None:
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        with pytest.raises(UnsupportedPlanError):
            await remux(Path("/m/in.mkv"), plan_va(), ffmpeg="/nonexistent", out_dir=ro)
        assert list(ro.iterdir()) == []
    finally:
        ro.chmod(stat.S_IRWXU)


async def test_missing_codec_leaves_the_default_temp_dir_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import paths

    monkeypatch.setattr(paths, "temp_dir", lambda: tmp_path / "td")
    with pytest.raises(UnsupportedPlanError):
        await remux(Path("/m/in.mkv"), plan_va(), ffmpeg="/nonexistent")
    assert not (tmp_path / "td").exists()


# ---- planned_audio_codec ---------------------------------------------------------------------


def info(*audio: tuple[int, str], video: tuple[int, ...] = ()) -> MediaInfo:
    return MediaInfo(
        path=Path("/a.mkv"),
        format_name="matroska,webm",
        size=1,
        video=tuple(VideoStream(index=i, codec="h264", width=16, height=16) for i in video),
        audio=tuple(AudioStream(index=i, codec=c, channels=2) for i, c in audio),
    )


def test_helper_index_zero() -> None:
    assert planned_audio_codec(info((0, "aac")), plan_va(None, 0)) == "aac"


def test_helper_ignores_the_video_stream_with_the_same_index() -> None:
    i = info((2, "ac3"), video=(0, 1))
    assert planned_audio_codec(i, plan_va(0, 1)) is None  # 1 is a video index, no audio there
    assert planned_audio_codec(i, plan_va(0, 0)) is None
    assert planned_audio_codec(i, plan_va(0, 2)) == "ac3"


def test_negative_index_cannot_reach_the_helper() -> None:
    with pytest.raises(InvalidDataError):  # PlayPlan itself refuses it
        plan_va(0, -1)


def test_helper_duplicate_indexes_first_wins_and_does_not_crash() -> None:
    assert planned_audio_codec(info((3, "aac"), (3, "ac3")), plan_va(0, 3)) == "aac"


def test_helper_no_audio_in_plan_even_with_audio_in_file() -> None:
    assert planned_audio_codec(info((1, "aac")), plan_va(0, None)) is None


def test_helper_result_feeds_the_builder_or_the_rejection() -> None:
    i = info((1, "ac3"))
    argv = cmd(plan_va(), planned_audio_codec(i, plan_va()))
    assert argv[argv.index("-movflags") + 1].endswith("delay_moov")
    with pytest.raises(UnsupportedPlanError):  # stale index -> None -> rejected, not a bad command
        cmd(plan_va(0, 9), planned_audio_codec(i, plan_va(0, 9)))


# ---- real ffmpeg: helper -> remux end to end, and the formerly-hint test made strict ---------


def _gen_clip(tmp_path: Path, name: str, *args: str) -> Path:
    out = tmp_path / name
    c = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25"]
    c += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "2", *args, str(out)]
    subprocess.run(c, check=True, capture_output=True, timeout=60)
    return out


@needs_ffmpeg
@pytest.mark.parametrize("acodec", ["ac3", "eac3", "aac"])
async def test_probe_helper_remux_end_to_end(tmp_path: Path, acodec: str) -> None:
    src = _gen_clip(tmp_path, "x.mkv", "-c:v", "libx264", "-c:a", acodec)
    media = await probe(src)
    p = plan_va(media.video[0].index, media.audio[0].index)
    out = await remux(
        src, p, out_dir=tmp_path / "o", audio_source_codec=planned_audio_codec(media, p)
    )
    r = await probe(out)
    assert r.container == "mp4" and [a.codec for a in r.audio] == [acodec]


@needs_ffmpeg
@pytest.mark.parametrize("wrong", [None, "", "  "])
async def test_missing_codec_on_a_real_ac3_source_is_a_plan_error_not_a_failed_run(
    tmp_path: Path, wrong: str | None
) -> None:
    """The developer relaxed the M1.7 'bad hint' test; here the missing cases are exact."""
    src = _gen_clip(tmp_path, "x.mkv", "-c:v", "libx264", "-c:a", "ac3")
    with pytest.raises(UnsupportedPlanError):
        await remux(src, plan_va(), out_dir=tmp_path / "o", audio_source_codec=wrong)
    assert not (tmp_path / "o").exists()


@needs_ffmpeg
@pytest.mark.parametrize("wrong", ["aac", "mp3", "weird", "AAC"])
async def test_wrong_but_present_codec_runs_ffmpeg_and_leaves_no_file_on_failure(
    tmp_path: Path, wrong: str
) -> None:
    src = _gen_clip(tmp_path, "x.mkv", "-c:v", "libx264", "-c:a", "ac3")
    out_dir = tmp_path / "o"
    try:
        out = await remux(src, plan_va(), out_dir=out_dir, audio_source_codec=wrong)
    except UnsupportedPlanError:
        pytest.fail("a present codec must not be a plan error")
    except TranscodeError as exc:
        assert str(src) not in str(exc)
        assert out_dir.is_dir() and list(out_dir.iterdir()) == []  # ran, failed, cleaned up
    else:
        out.unlink()


# ---- SIGINT tests must run (not skip, not fail) when pytest is a background job -------------


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_sigint_tests_pass_when_pytest_inherits_sig_ign(tmp_path: Path) -> None:
    """Regression guard: a parent with SIGINT ignored (bg job) must not skip or fail them."""
    files = ["tests/test_make_fixtures.py"]  # the fix-round SIGINT tests moved here (M9.5.2)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", "-k", "sigint",
         *files],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
    )  # fmt: skip
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-3000:]
    assert "SKIPPED" not in out and "passed" in out, out[-3000:]
