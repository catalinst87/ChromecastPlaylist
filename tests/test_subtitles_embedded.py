"""M3.2: embedded text subtitle extraction (``core/subtitles.py``) and the background worker."""

import asyncio
import gc
import logging
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pysubs2
import pytest

from chromecastplaylist.core import subtitles as subs
from chromecastplaylist.core.errors import (
    FfmpegNotFoundError,
    SubtitleCacheError,
    SubtitleExtractError,
    SubtitleExtractTimeoutError,
    SubtitleParseError,
    SubtitleTooLargeError,
    SubtitleUnsupportedError,
)
from chromecastplaylist.core.models import SubtitleStream
from chromecastplaylist.core.probe import probe
from helpers.subtitles_embedded import SRT, alive, fake_ffmpeg, media
from script_modules import load_script

fixtures = load_script("make_fixtures")
FP = "1:100:abc:10000"
ASS = SubtitleStream(index=3, codec="ass", is_text=True)
PGS = SubtitleStream(index=4, codec="hdmv_pgs_subtitle", is_text=False)


def wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll ``condition`` (blocking; run it in a thread from async tests)."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    return condition()


# --- M3.2.1 command and extraction -------------------------------------------------------------


def test_command_for_text_track_uses_webvtt_encoder(tmp_path: Path) -> None:
    source = tmp_path / "a b.mkv"
    assert subs.extract_command("ffmpeg", source, SRT) == [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-i", str(source.absolute()), "-map", "0:2", "-c:s", "webvtt", "-f", "webvtt", "pipe:1",
    ]  # fmt: skip


@pytest.mark.parametrize("codec", ["ass", "ssa", "ASS"])
def test_command_for_ass_copies_out_ass(tmp_path: Path, codec: str) -> None:
    stream = SubtitleStream(index=3, codec=codec, is_text=True)
    argv = subs.extract_command("ffmpeg", tmp_path / "x.mkv", stream)
    assert argv[-7:] == ["-map", "0:3", "-c:s", "copy", "-f", "ass", "pipe:1"]


def test_relative_source_is_made_absolute() -> None:
    argv = subs.extract_command("ffmpeg", Path("-rel.mkv"), SRT)
    assert Path(argv[argv.index("-i") + 1]).is_absolute()


def test_bitmap_and_bad_index_are_refused(tmp_path: Path) -> None:
    assert PGS.burn_in_only and not SRT.burn_in_only
    with pytest.raises(SubtitleUnsupportedError):
        subs.extract_command("ffmpeg", tmp_path / "x.mkv", PGS)
    with pytest.raises(SubtitleUnsupportedError):
        subs.extract_command("ffmpeg", tmp_path / "x.mkv", SubtitleStream(-1, "subrip", True))


@pytest.mark.parametrize("name", ["sub_srt.mkv", "sub_ass.mkv", "sub_mov_text.mp4"])
async def test_fixture_tracks_give_valid_vtt_with_matching_cues(name: str) -> None:
    path = media(name)
    info = await probe(path)
    (stream,) = info.subtitles
    vtt = await subs.extract_embedded(path, stream)
    assert vtt.startswith("WEBVTT")
    parsed = pysubs2.SSAFile.from_string(vtt, format_="vtt")
    expected = fixtures.CUES["en"][2]
    assert len(parsed.events) == len(expected)
    assert [e.plaintext.split("\n")[0] for e in parsed.events] == list(expected)
    assert "{\\" not in vtt  # ASS override tags are gone


async def test_multi_language_picks_the_requested_stream() -> None:
    path = media("sub_multi_lang.mkv")
    info = await probe(path)
    french = next(s for s in info.subtitles if s.language == "fre")
    vtt = await subs.extract_embedded(path, french)
    assert fixtures.CUES["fr"][2][1] in vtt
    assert fixtures.CUES["en"][2][1] not in vtt


async def test_mixed_file_flags_pgs_as_burn_in_only() -> None:
    info = await probe(media("sub_mixed_text_bitmap.mkv"))
    assert [s.burn_in_only for s in info.subtitles] == [False, False, True]
    with pytest.raises(SubtitleUnsupportedError):
        await subs.extract_embedded(info.path, info.subtitles[2])


async def test_missing_ffmpeg(tmp_path: Path) -> None:
    with pytest.raises(FfmpegNotFoundError):
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=str(tmp_path / "nope"))


async def test_ffmpeg_failure_is_a_stable_error(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(
        tmp_path, "sys.stderr.write('Stream map matches no streams\\n'); sys.exit(1)"
    )
    with pytest.raises(SubtitleExtractError) as caught:
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg)
    assert caught.value.code == "subtitle_extract_failed"
    assert "map" not in str(caught.value)


async def test_empty_track_is_a_parse_error(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "sys.stdout.write('WEBVTT\\n\\n')")
    with pytest.raises(SubtitleParseError):
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg)


async def test_oversized_output_is_refused_and_ffmpeg_killed(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(
        tmp_path,
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "while True: sys.stdout.buffer.write(b'x' * 65536)",
    )
    with pytest.raises(SubtitleTooLargeError):
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg)
    assert not alive(int(pid_file.read_text()))


async def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(
        tmp_path,
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)",
    )
    with pytest.raises(SubtitleExtractTimeoutError) as caught:
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg, timeout_s=1.0)
    assert caught.value.code == "subtitle_extract_timeout"
    child = int(pid_file.read_text())
    assert await asyncio.to_thread(wait_for, lambda: not alive(child))


async def test_cancel_kills_the_whole_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(
        tmp_path,
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)",
    )
    task = asyncio.create_task(subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg))
    assert await asyncio.to_thread(wait_for, lambda: pid_file.is_file() and pid_file.stat().st_size)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    child = int(pid_file.read_text())
    assert await asyncio.to_thread(wait_for, lambda: not alive(child))


async def test_command_logged_with_basename_at_info(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "sys.stdout.write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\nx\\n')")
    secret_dir = tmp_path / "private-folder"
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.core.subtitles"):
        await subs.extract_embedded(secret_dir / "film.mkv", SRT, ffmpeg=ffmpeg)
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("film.mkv" in m and "-map 0:2" in m for m in info)
    assert not any("private-folder" in m for m in info)


# --- M3.2.2 background worker and cache --------------------------------------------------------


class CountingExtract:
    def __init__(self, fail: BaseException | None = None, delay: float = 0.05) -> None:
        self.calls: list[int] = []
        self.fail = fail
        self.delay = delay
        self.running = 0
        self.peak = 0

    async def __call__(self, source: Path, stream: SubtitleStream, **_: object) -> str:
        self.calls.append(stream.index)
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.delay)
            if self.fail is not None:
                raise self.fail
            return f"WEBVTT\n\n00:00.000 --> 00:01.000\ntrack {stream.index}\n"
        finally:
            self.running -= 1


@pytest.fixture
def counting(monkeypatch: pytest.MonkeyPatch) -> CountingExtract:
    fake = CountingExtract()
    monkeypatch.setattr(subs, "extract_embedded", fake)
    return fake


async def test_concurrent_gets_share_one_job_and_cache(
    tmp_path: Path, counting: CountingExtract
) -> None:
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"))
    first, second = await asyncio.gather(
        worker.get(FP, tmp_path / "x.mkv", SRT), worker.get(FP, tmp_path / "x.mkv", SRT)
    )
    assert first == second and "track 2" in first.read_text("utf-8")
    assert counting.calls == [2]
    again = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"))
    assert await again.get(FP, tmp_path / "x.mkv", SRT) == first
    assert counting.calls == [2]  # served from the cache
    other = await again.get("2:200:def:5000", tmp_path / "x.mkv", SRT)
    assert other != first and counting.calls == [2, 2]


async def test_prefetch_skips_bitmap_and_runs_one_at_a_time(
    tmp_path: Path, counting: CountingExtract
) -> None:
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path))
    worker.prefetch(FP, tmp_path / "x.mkv", [SRT, ASS, PGS])
    assert await worker.get(FP, tmp_path / "x.mkv", ASS)
    await worker.get(FP, tmp_path / "x.mkv", SRT)
    assert sorted(counting.calls) == [2, 3] and counting.peak == 1
    with pytest.raises(SubtitleUnsupportedError):
        await worker.get(FP, tmp_path / "x.mkv", PGS)


async def test_failed_job_is_forgotten_and_prefetch_failure_is_logged(
    tmp_path: Path, counting: CountingExtract, caplog: pytest.LogCaptureFixture
) -> None:
    counting.fail = SubtitleExtractError("x")
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path))
    worker.prefetch(FP, tmp_path / "x.mkv", [SRT])
    with pytest.raises(SubtitleExtractError):
        await worker.get(FP, tmp_path / "x.mkv", SRT)
    await asyncio.sleep(0)
    assert "subtitle_extract_failed" in caplog.text
    counting.fail = None
    assert (await worker.get(FP, tmp_path / "x.mkv", SRT)).is_file()
    assert counting.calls == [2, 2]


async def test_cancelling_a_caller_keeps_the_shared_job(
    tmp_path: Path, counting: CountingExtract
) -> None:
    counting.delay = 0.2
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path))
    impatient = asyncio.create_task(worker.get(FP, tmp_path / "x.mkv", SRT))
    await asyncio.sleep(0.05)
    impatient.cancel()
    assert (await worker.get(FP, tmp_path / "x.mkv", SRT)).is_file()
    assert counting.calls == [2]


async def test_close_cancels_running_jobs(tmp_path: Path, counting: CountingExtract) -> None:
    counting.delay = 30
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path))
    worker.prefetch(FP, tmp_path / "x.mkv", [SRT, ASS])
    await asyncio.sleep(0.05)
    await asyncio.wait_for(worker.close(), 2)
    assert counting.running == 0
    assert not await asyncio.to_thread(lambda: list(tmp_path.glob("*.vtt")))


async def test_worker_on_real_fixture(tmp_path: Path) -> None:
    path = media("sub_mixed_text_bitmap.mkv")
    info = await probe(path)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path))
    worker.prefetch(FP, path, info.subtitles)
    srt, ass = [await worker.get(FP, path, s) for s in info.subtitles[:2]]
    assert srt != ass
    for vtt in (srt, ass):
        events = pysubs2.load(str(vtt), format_="vtt").events
        assert len(events) == len(fixtures.CUES["en"][2])


# ----------------------------------------------------------------------
# M3.2 tester additions: break attempts on extraction, process cleanup and the worker.

GOOD_VTT = "sys.stdout.write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\nx\\n')"


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(20):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


def pid_of(pid_file: Path) -> int:
    return int(pid_file.read_text())


FORK_SLEEPER = (
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open({pid!r}, 'w').write(str(child.pid))\n"
)


# --- process cleanup, pipe draining ------------------------------------------------------------


async def test_stderr_flood_then_failure_does_not_hang(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(
        tmp_path, "for _ in range(400): sys.stderr.write('e' * 4096 + '\\n')\nsys.exit(1)"
    )
    with pytest.raises(SubtitleExtractError):
        await asyncio.wait_for(subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg), 10)


async def test_stderr_flood_then_success(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(
        tmp_path, f"for _ in range(400): sys.stderr.write('e' * 4096 + '\\n')\n{GOOD_VTT}"
    )
    vtt = await asyncio.wait_for(subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg), 10)
    assert "-->" in vtt


async def test_stdout_cap_is_exact_boundary(tmp_path: Path) -> None:
    # exactly MAX_BYTES is accepted by the reader (limit is "greater than")
    body = (
        f"sys.stdout.write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\n')\n"
        f"sys.stdout.write('x' * ({subs.MAX_BYTES} - 36))"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body)
    try:
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg)
    except SubtitleTooLargeError:
        pytest.fail("MAX_BYTES exactly must not be refused")


async def test_oversize_kills_forked_children_and_floods_stderr(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    body = (
        FORK_SLEEPER.format(pid=str(pid_file))
        + "while True:\n"
        + "    sys.stderr.write('e' * 4096)\n"
        + "    sys.stdout.buffer.write(b'x' * 65536)"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body)
    with pytest.raises(SubtitleTooLargeError) as caught:
        await asyncio.wait_for(subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg), 20)
    assert caught.value.code == "subtitle_too_large"
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))


async def test_orphan_holding_stdout_after_leader_exit_is_bounded_and_killed(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "pid"
    # leader exits 0 with valid output while a grandchild still holds the pipe open
    body = (
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdout=sys.stdout)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        f"{GOOD_VTT}\nsys.stdout.flush()"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body)
    started = time.monotonic()
    with pytest.raises(SubtitleExtractTimeoutError):
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg, timeout_s=1.0)
    assert time.monotonic() - started < 6
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))


async def test_child_left_behind_by_successful_run_is_killed(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    # grandchild detached from our pipes, leader finishes normally
    body = (
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n{GOOD_VTT}"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body)
    assert "-->" in await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg)
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))


async def test_sigkilled_ffmpeg_is_a_stable_error(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "os.kill(os.getpid(), 9)")
    with pytest.raises(SubtitleExtractError):
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg)


async def test_exit_zero_with_no_output_is_parse_error(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "pass")
    with pytest.raises(SubtitleParseError):
        await subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg)


async def test_cancel_during_reap_phase_still_kills(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(tmp_path, FORK_SLEEPER.format(pid=str(pid_file)) + "time.sleep(60)")
    task = asyncio.create_task(subs.extract_embedded(tmp_path / "x.mkv", SRT, ffmpeg=ffmpeg))
    assert await asyncio.to_thread(wait_for, lambda: pid_file.is_file() and pid_file.stat().st_size)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # second cancel while the shielded reap runs
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))


# --- real ffmpeg: index mapping, hostile paths, bad input --------------------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_every_track_of_multi_lang_maps_to_its_own_language() -> None:
    path = media("sub_multi_lang.mkv")
    info = await probe(path)
    by_lang = {s.language: s for s in info.subtitles}
    assert set(by_lang) == {"eng", "fre", "spa"}
    texts = {}
    for lang, key in (("eng", "en"), ("fre", "fr"), ("spa", "es")):
        texts[lang] = await subs.extract_embedded(path, by_lang[lang])
        assert fixtures.CUES[key][2][0] in texts[lang]
    for lang, _key in (("eng", "en"), ("fre", "fr"), ("spa", "es")):
        for other, other_key in (("eng", "en"), ("fre", "fr"), ("spa", "es")):
            if other != lang:
                assert fixtures.CUES[other_key][2][0] not in texts[lang]


def build_two_eng_tracks(tmp_path: Path) -> Path:
    """mkv: video, audio, eng 'ALPHA', audio, eng 'BRAVO', fre 'CHARLIE' (non-contiguous idx)."""
    cues = {
        "a": "ALPHA first",
        "b": "BRAVO first",
        "c": "CHARLIE first",
    }
    for key, text in cues.items():
        (tmp_path / f"{key}.srt").write_text(f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n\n")
    out = tmp_path / "two eng.mkv"
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1:r=10",
        "-f", "lavfi", "-i", "sine=d=1",
        "-f", "lavfi", "-i", "sine=f=880:d=1",
        "-i", str(tmp_path / "a.srt"), "-i", str(tmp_path / "b.srt"), "-i", str(tmp_path / "c.srt"),
        "-map", "0:v", "-map", "1:a", "-map", "3:s", "-map", "2:a", "-map", "4:s", "-map", "5:s",
        "-c:v", "libx264", "-c:a", "aac", "-c:s", "srt",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=eng",
        "-metadata:s:s:2", "language=fre",
        str(out),
    ]  # fmt: skip
    subprocess.run(cmd, check=True, capture_output=True)
    return out


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_same_language_tracks_follow_the_index_not_the_language(tmp_path: Path) -> None:
    path = build_two_eng_tracks(tmp_path)
    info = await probe(path)
    assert [s.index for s in info.subtitles] == [2, 4, 5]  # audio streams in between
    got = [await subs.extract_embedded(path, s) for s in info.subtitles]
    assert "ALPHA" in got[0] and "BRAVO" not in got[0]
    assert "BRAVO" in got[1] and "ALPHA" not in got[1]
    assert "CHARLIE" in got[2]
    # worker cache keeps them apart too
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "cache"), max_jobs=3)
    paths = [await worker.get(FP, path, s) for s in info.subtitles]
    assert len(set(paths)) == 3
    assert "BRAVO" in paths[1].read_text("utf-8")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_hostile_path_names_work_and_log_basename_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src = media("sub_srt.mkv")
    folder = tmp_path / "priv dir ünï"
    folder.mkdir()
    target = folder / "-évil 'q' [x] $(id) ;.mkv"
    shutil.copy(src, target)
    info = await probe(target)
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.core.subtitles"):
        vtt = await subs.extract_embedded(target, info.subtitles[0])
    assert "-->" in vtt
    info_text = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.INFO)
    assert "priv dir" not in info_text and "-évil" in info_text


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_missing_source_and_wrong_stream_kind_fail_with_stable_code(tmp_path: Path) -> None:
    with pytest.raises(SubtitleExtractError) as caught:
        await subs.extract_embedded(tmp_path / "gone.mkv", SRT)
    assert caught.value.code == "subtitle_extract_failed"
    assert str(tmp_path) not in str(caught.value)
    audio = SubtitleStream(index=1, codec="subrip", is_text=True)  # index 1 is audio in sub_srt
    with pytest.raises(SubtitleExtractError):
        await subs.extract_embedded(media("sub_srt.mkv"), audio)
    beyond = SubtitleStream(index=99, codec="subrip", is_text=True)
    with pytest.raises(SubtitleExtractError):
        await subs.extract_embedded(media("sub_srt.mkv"), beyond)


# --- ASS edge cases (through a fake ffmpeg that emits ASS) -------------------------------------

ASS_HEAD = (
    "[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
    "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,"
    "2,2,2,10,10,10,1\n\n[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)


def emit_ass(tmp_path: Path, content: str, name: str = "ffmpeg-ass") -> str:
    data = tmp_path / f"{name}.ass"
    data.write_text(content, encoding="utf-8")
    return fake_ffmpeg(
        tmp_path, f"sys.stdout.write(open({str(data)!r}, encoding='utf-8').read())", name
    )


ASS_STREAM = SubtitleStream(index=3, codec="ass", is_text=True)


async def test_ass_with_zero_cues_is_refused(tmp_path: Path) -> None:
    ffmpeg = emit_ass(tmp_path, ASS_HEAD)
    with pytest.raises((SubtitleParseError, SubtitleExtractError)):
        await subs.extract_embedded(tmp_path / "x.mkv", ASS_STREAM, ffmpeg=ffmpeg)


async def test_ass_empty_stdout_is_refused(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "pass")
    with pytest.raises((SubtitleParseError, SubtitleExtractError)):
        await subs.extract_embedded(tmp_path / "x.mkv", ASS_STREAM, ffmpeg=ffmpeg)


async def test_ass_garbage_bytes_do_not_crash(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "sys.stdout.buffer.write(bytes(range(256)) * 50)")
    with pytest.raises((SubtitleParseError, SubtitleExtractError)):
        await subs.extract_embedded(tmp_path / "x.mkv", ASS_STREAM, ffmpeg=ffmpeg)


async def test_ass_drawing_and_override_tags_are_stripped(tmp_path: Path) -> None:
    body = (
        ASS_HEAD
        + "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,"
        + "{\\p1}m 0 0 l 100 0 100 100 0 100{\\p0}\n"
        + "Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,"
        + "{\\b1\\c&H0000FF&}Hello{\\b0} <b>x</b>\n"
    )
    ffmpeg = emit_ass(tmp_path, body)
    vtt = await subs.extract_embedded(tmp_path / "x.mkv", ASS_STREAM, ffmpeg=ffmpeg)
    assert vtt.startswith("WEBVTT")
    assert "m 0 0 l" not in vtt
    assert "{\\" not in vtt
    assert "Hello" in vtt
    # whatever survives is still parseable
    assert pysubs2.SSAFile.from_string(vtt, format_="vtt").events


async def test_ass_many_cues_converts(tmp_path: Path) -> None:
    lines = "".join(
        f"Dialogue: 0,0:00:{i % 60:02d}.00,0:00:{i % 60:02d}.50,Default,,0,0,0,,line {i}\n"
        for i in range(5000)
    )
    ffmpeg = emit_ass(tmp_path, ASS_HEAD + lines)
    vtt = await subs.extract_embedded(tmp_path / "x.mkv", ASS_STREAM, ffmpeg=ffmpeg)
    assert vtt.count("-->") == 5000


# --- worker ------------------------------------------------------------------------------------


async def test_fifty_concurrent_gets_and_prefetch_run_one_ffmpeg(tmp_path: Path) -> None:
    counter = tmp_path / "count"
    ffmpeg = fake_ffmpeg(
        tmp_path, f"open({str(counter)!r}, 'a').write('x')\ntime.sleep(0.3)\n{GOOD_VTT}"
    )
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    worker.prefetch(FP, tmp_path / "x.mkv", [SRT])
    worker.prefetch(FP, tmp_path / "x.mkv", [SRT])
    results = await asyncio.gather(*(worker.get(FP, tmp_path / "x.mkv", SRT) for _ in range(50)))
    assert len(set(results)) == 1
    assert counter.read_text() == "x"
    assert not worker._jobs


async def test_two_slots_run_two_tracks_at_once(tmp_path: Path) -> None:
    log = tmp_path / "spans"
    body = (
        "t0 = time.monotonic()\ntime.sleep(0.6)\n"
        f"open({str(log)!r}, 'a').write(f'{{t0}} {{time.monotonic()}}\\n')\n{GOOD_VTT}"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body)
    cache = subs.SubtitleCache(tmp_path / "c")
    worker = subs.EmbeddedSubtitleWorker(cache, ffmpeg=ffmpeg, max_jobs=2)
    streams = [SubtitleStream(i, "subrip", True) for i in (2, 3)]
    await asyncio.gather(*(worker.get(FP, tmp_path / "x.mkv", s) for s in streams))
    (_s1, e1), (s2, _e2) = sorted(
        tuple(map(float, ln.split())) for ln in log.read_text().split("\n") if ln
    )
    assert s2 < e1  # second started before the first ended: ran in parallel


async def test_close_while_get_waits_kills_ffmpeg_and_does_not_hang(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(tmp_path, FORK_SLEEPER.format(pid=str(pid_file)) + "time.sleep(60)")
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    waiter = asyncio.create_task(worker.get(FP, tmp_path / "x.mkv", SRT))
    assert await asyncio.to_thread(wait_for, lambda: pid_file.is_file() and pid_file.stat().st_size)
    await asyncio.wait_for(worker.close(), 5)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(waiter, 2)
    assert not await asyncio.to_thread(lambda: list((tmp_path / "c").glob("*")))
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))
    assert not worker._jobs


async def test_cancelling_the_only_caller_keeps_job_until_close(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(tmp_path, FORK_SLEEPER.format(pid=str(pid_file)) + "time.sleep(60)")
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    waiter = asyncio.create_task(worker.get(FP, tmp_path / "x.mkv", SRT))
    assert await asyncio.to_thread(wait_for, lambda: pid_file.is_file() and pid_file.stat().st_size)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert alive(pid_of(pid_file))  # documented: shared job survives its caller
    await asyncio.wait_for(worker.close(), 5)
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))


async def test_timeout_through_worker_then_retry_succeeds(tmp_path: Path) -> None:
    flag = tmp_path / "second"
    body = f"if os.path.exists({str(flag)!r}):\n    {GOOD_VTT}\nelse:\n    time.sleep(60)"
    ffmpeg = fake_ffmpeg(tmp_path, body)
    worker = subs.EmbeddedSubtitleWorker(
        subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg, timeout_s=1.0
    )
    with pytest.raises(SubtitleExtractTimeoutError):
        await worker.get(FP, tmp_path / "x.mkv", SRT)
    assert not list((tmp_path / "c").glob("*.vtt"))
    flag.write_text("1")
    assert (await worker.get(FP, tmp_path / "x.mkv", SRT)).is_file()


async def test_failed_slot_is_released_so_next_job_runs(tmp_path: Path) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "sys.exit(1)")
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    for _ in range(3):  # would block forever on the 2nd if the semaphore leaked
        with pytest.raises(SubtitleExtractError):
            await asyncio.wait_for(worker.get(FP, tmp_path / "x.mkv", SRT), 5)


async def test_cache_write_failure_leaves_no_partial_or_vtt_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, GOOD_VTT)
    cache = subs.SubtitleCache(tmp_path / "c")
    worker = subs.EmbeddedSubtitleWorker(cache, ffmpeg=ffmpeg)
    real_replace = Path.replace

    def boom(self: Path, target: object) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", boom)
    with pytest.raises(SubtitleCacheError):
        await worker.get(FP, tmp_path / "x.mkv", SRT)
    assert not list((tmp_path / "c").glob("*"))
    monkeypatch.setattr(Path, "replace", real_replace)
    assert (await worker.get(FP, tmp_path / "x.mkv", SRT)).is_file()


async def test_no_unretrieved_task_exceptions_from_prefetch_failures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    loop = asyncio.get_running_loop()
    seen: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _loop, ctx: seen.append(ctx))
    ffmpeg = fake_ffmpeg(tmp_path, "sys.exit(1)")
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    worker.prefetch(FP, tmp_path / "x.mkv", [SRT])  # nobody calls get
    ass = SubtitleStream(3, "ass", True)
    impatient = asyncio.create_task(worker.get(FP, tmp_path / "x.mkv", ass))
    await asyncio.sleep(0.05)
    impatient.cancel()  # job fails after its only caller left
    await _until(lambda: not worker._jobs)
    await asyncio.sleep(0.1)
    gc.collect()
    await asyncio.sleep(0)
    loop.set_exception_handler(None)
    assert not seen, seen
    assert "subtitle_extract_failed" in caplog.text


async def test_prefetch_failure_log_has_code_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ffmpeg = fake_ffmpeg(tmp_path, "sys.stderr.write('SECRET-/home/u/film.mkv'); sys.exit(1)")
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    with caplog.at_level(logging.INFO):
        worker.prefetch(FP, tmp_path / "private" / "x.mkv", [SRT])
        await _until(lambda: "background subtitle extraction failed" in caplog.text)
    assert "SECRET" not in caplog.text
    assert "private" not in caplog.text


async def test_different_codec_or_index_gets_different_cache_file(tmp_path: Path) -> None:
    cache = subs.SubtitleCache(tmp_path)
    a = cache.path_for(FP, subs.embedded_track_key(SubtitleStream(2, "subrip", True)))
    b = cache.path_for(FP, subs.embedded_track_key(SubtitleStream(3, "subrip", True)))
    c = cache.path_for(FP, subs.embedded_track_key(SubtitleStream(2, "mov_text", True)))
    d = cache.path_for("other", subs.embedded_track_key(SubtitleStream(2, "subrip", True)))
    assert len({a, b, c, d}) == 4


async def test_bitmap_get_and_prefetch_never_spawn(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    ffmpeg = fake_ffmpeg(tmp_path, f"open({str(marker)!r}, 'w').write('1')")
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    pgs = SubtitleStream(4, "hdmv_pgs_subtitle", False)
    worker.prefetch(FP, tmp_path / "x.mkv", [pgs])
    with pytest.raises(SubtitleUnsupportedError) as caught:
        await worker.get(FP, tmp_path / "x.mkv", pgs)
    assert caught.value.code == "subtitle_unsupported"
    await asyncio.sleep(0.1)
    assert not marker.exists()


@pytest.mark.parametrize(
    ("codec", "is_text", "burn"),
    [
        ("subrip", True, False),
        ("ass", True, False),
        ("mov_text", True, False),
        ("webvtt", True, False),
        ("hdmv_pgs_subtitle", False, True),
        ("dvd_subtitle", False, True),
        ("dvb_subtitle", False, True),
    ],
)
def test_burn_in_flag_follows_is_text(codec: str, is_text: bool, burn: bool) -> None:
    assert SubtitleStream(2, codec, is_text).burn_in_only is burn


# --- single-pass batch extraction --------------------------------------------------------------


def test_batch_command_maps_multiple_streams_with_codecs(tmp_path: Path) -> None:
    source = tmp_path / "film.mkv"
    out_srt = tmp_path / "2.vtt"
    out_ass = tmp_path / "3.ass"
    assert subs.extract_batch_command("ffmpeg", source, [(SRT, out_srt), (ASS, out_ass)]) == [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-protocol_whitelist", "file", "-i", str(source.absolute()),
        "-map", "0:2", "-c:s", "webvtt", "-f", "webvtt", str(out_srt.absolute()),
        "-map", "0:3", "-c:s", "copy", "-f", "ass", str(out_ass.absolute()),
    ]  # fmt: skip


def test_batch_command_rejects_empty_bitmap_bad_or_duplicate_index(tmp_path: Path) -> None:
    src = tmp_path / "x.mkv"
    with pytest.raises(SubtitleUnsupportedError):
        subs.extract_batch_command("ffmpeg", src, [])
    with pytest.raises(SubtitleUnsupportedError):
        subs.extract_batch_command("ffmpeg", src, [(PGS, tmp_path / "4.vtt")])
    with pytest.raises(SubtitleUnsupportedError):
        subs.extract_batch_command(
            "ffmpeg", src, [(SubtitleStream(-1, "subrip", True), tmp_path / "x.vtt")]
        )
    with pytest.raises(SubtitleUnsupportedError):
        subs.extract_batch_command(
            "ffmpeg", src, [(SRT, tmp_path / "2a.vtt"), (SRT, tmp_path / "2b.vtt")]
        )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_extract_embedded_batch_on_real_fixtures_and_logs_basenames(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "secret-dir"
    folder.mkdir()
    src = folder / "multi.mkv"
    shutil.copy(media("sub_multi_lang.mkv"), src)
    info = await probe(src)
    work = tmp_path / "private-work"
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.core.subtitles"):
        results = await subs.extract_embedded_batch(src, info.subtitles, work_dir=work)
    assert set(results) == {s.index for s in info.subtitles}
    for stream in info.subtitles:
        text = results[stream.index]
        assert isinstance(text, str) and text.startswith("WEBVTT") and "-->" in text
    assert not list(work.glob(".extract-*"))
    info_text = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.INFO)
    assert "multi.mkv" in info_text
    assert "secret-dir" not in info_text and "private-work" not in info_text

    mixed = media("sub_mixed_text_bitmap.mkv")
    mixed_info = await probe(mixed)
    text_streams = [s for s in mixed_info.subtitles if not s.burn_in_only]
    mixed_res = await subs.extract_embedded_batch(mixed, text_streams, work_dir=work)
    assert len(mixed_res) == 2
    for vtt in mixed_res.values():
        assert isinstance(vtt, str) and "{\\" not in vtt
        assert len(pysubs2.SSAFile.from_string(vtt, format_="vtt").events) == len(
            fixtures.CUES["en"][2]
        )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_worker_batch_extracts_all_tracks_in_one_ffmpeg_pass(tmp_path: Path) -> None:
    real_ffmpeg = shutil.which("ffmpeg")
    assert real_ffmpeg is not None
    counter = tmp_path / "calls"
    wrapper = fake_ffmpeg(
        tmp_path,
        f"open({str(counter)!r}, 'a').write('x')\n"
        f"os.execv({real_ffmpeg!r}, [{real_ffmpeg!r}, *sys.argv[1:]])",
        name="count-ffmpeg",
    )
    path = media("sub_multi_lang.mkv")
    info = await probe(path)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=wrapper)
    got = await asyncio.gather(
        *(worker.get(FP, path, s, batch=info.subtitles) for s in info.subtitles)
    )
    assert len(set(got)) == 3
    assert counter.read_text() == "x"  # one ffmpeg pass for all 3 tracks
    by_lang = {s.language: p.read_text("utf-8") for s, p in zip(info.subtitles, got, strict=True)}
    assert fixtures.CUES["en"][2][0] in by_lang["eng"]
    assert fixtures.CUES["fr"][2][0] in by_lang["fre"]
    assert fixtures.CUES["es"][2][0] in by_lang["spa"]
    assert not list((tmp_path / "c").glob(".extract-*"))


async def test_worker_batch_per_stream_empty_cue_does_not_fail_siblings(tmp_path: Path) -> None:
    body = (
        "args = sys.argv[1:]\n"
        "for i, a in enumerate(args):\n"
        "    if a == '-map':\n"
        "        idx = args[i + 1].split(':')[1]\n"
        "        out = args[i + 6]\n"
        "        content = (\n"
        "            'WEBVTT\\n\\n' if idx == '2'\n"
        "            else f'WEBVTT\\n\\n00:00.000 --> 00:01.000\\nok {idx}\\n'\n"
        "        )\n"
        "        if out == 'pipe:1':\n"
        "            sys.stdout.write(content)\n"
        "        else:\n"
        "            open(out, 'w').write(content)\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="partial-empty")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    res_good = await worker.get(FP, tmp_path / "x.mkv", s3, batch=[SRT, s3])
    assert "ok 3" in res_good.read_text("utf-8")
    with pytest.raises(SubtitleParseError):
        await worker.get(FP, tmp_path / "x.mkv", SRT, batch=[SRT, s3])


async def test_worker_batch_ffmpeg_failure_falls_back_to_single_stream(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    body = (
        f"open({str(calls)!r}, 'a').write(str(sys.argv.count('-map')) + '\\n')\n"
        "if sys.argv.count('-map') > 1:\n"
        "    sys.stderr.write('corrupt sibling stream\\n')\n"
        "    sys.exit(1)\n"
        f"{GOOD_VTT}\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="fallback-ffmpeg")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    p3 = await worker.get(FP, tmp_path / "x.mkv", s3, batch=[SRT, s3])
    assert p3.is_file()
    p2 = await worker.get(FP, tmp_path / "x.mkv", SRT, batch=[SRT, s3])
    assert p2.is_file()
    # first call tried batch (2 maps), fell back to single (1 map), next get went straight to single
    assert calls.read_text().splitlines() == ["2", "1", "1"]


async def test_worker_batch_close_kills_process_group_and_cleans_temp_dir(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(
        tmp_path, FORK_SLEEPER.format(pid=str(pid_file)) + "time.sleep(60)", name="hang-batch"
    )
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    cache_dir = tmp_path / "c"
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(cache_dir), ffmpeg=ffmpeg)
    waiter = asyncio.create_task(worker.get(FP, tmp_path / "x.mkv", s3, batch=[SRT, s3]))
    assert await asyncio.to_thread(wait_for, lambda: pid_file.is_file() and pid_file.stat().st_size)
    await asyncio.wait_for(worker.close(), 5)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(waiter, 2)
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))
    assert not list(cache_dir.glob("*"))
    assert not worker._jobs and not worker._batches
    await asyncio.wait_for(worker.wait_idle(), 1)


async def test_worker_wait_idle_blocks_until_batch_finishes(tmp_path: Path) -> None:
    body = (
        "time.sleep(0.25)\n"
        "args = sys.argv[1:]\n"
        "for i, a in enumerate(args):\n"
        "    if a == '-map':\n"
        "        open(args[i + 6], 'w').write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\nok\\n')\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="slow-batch")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    prep = asyncio.create_task(worker.prepare_batch(FP, tmp_path / "x.mkv", [SRT, s3]))
    await asyncio.sleep(0.05)
    idle_task = asyncio.create_task(worker.wait_idle())
    await asyncio.sleep(0.05)
    assert not idle_task.done()
    await asyncio.wait_for(idle_task, 5)
    await asyncio.wait_for(prep, 5)
    assert not worker._jobs and not worker._batches


async def test_worker_batch_chunks_above_max_batch_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = tmp_path / "chunks"
    body = (
        f"open({str(calls)!r}, 'a').write(str(sys.argv.count('-map')) + '\\n')\n"
        "args = sys.argv[1:]\n"
        "if 'pipe:1' in args:\n"
        f"    {GOOD_VTT}\n"
        "else:\n"
        "    for i, a in enumerate(args):\n"
        "        if a == '-map':\n"
        "            open(args[i + 6], 'w').write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\nok\\n')\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="chunk-ffmpeg")
    monkeypatch.setattr(subs, "MAX_BATCH_STREAMS", 2)
    streams = [SubtitleStream(i, "subrip", True) for i in range(2, 7)]
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    await asyncio.wait_for(worker.prepare_batch(FP, tmp_path / "x.mkv", streams), 5)
    assert calls.read_text().splitlines() == ["2", "2", "1"]
    for stream in streams:
        assert (await worker.get(FP, tmp_path / "x.mkv", stream, batch=streams)).is_file()


async def test_worker_prepare_batch_joins_inflight_batch_and_is_idempotent(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "calls"
    body = (
        f"open({str(calls)!r}, 'a').write('x\\n')\n"
        "time.sleep(0.2)\n"
        "args = sys.argv[1:]\n"
        "for i, a in enumerate(args):\n"
        "    if a == '-map':\n"
        "        open(args[i + 6], 'w').write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\nok\\n')\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="join-batch")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    assert not await worker.all_cached(FP, [SRT, s3])
    first = asyncio.create_task(worker.prepare_batch(FP, tmp_path / "x.mkv", [SRT, s3]))
    await asyncio.sleep(0.05)
    await asyncio.wait_for(worker.prepare_batch(FP, tmp_path / "x.mkv", [SRT, s3]), 5)
    await asyncio.wait_for(first, 5)
    assert await worker.all_cached(FP, [SRT, s3])
    await asyncio.wait_for(worker.prepare_batch(FP, tmp_path / "x.mkv", [SRT, s3]), 5)
    assert len(calls.read_text().splitlines()) == 1


async def test_worker_prepare_batch_falls_back_to_active_stream_on_batch_error(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "calls"
    body = (
        f"open({str(calls)!r}, 'a').write(str(sys.argv.count('-map')) + '\\n')\n"
        "if sys.argv.count('-map') > 1:\n"
        "    sys.stderr.write('corrupt sibling stream\\n')\n"
        "    sys.exit(1)\n"
        f"{GOOD_VTT}\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="prep-fallback")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    await worker.prepare_batch(FP, tmp_path / "x.mkv", [SRT, s3], active=s3)
    assert await worker.all_cached(FP, [s3])
    assert not await worker.all_cached(FP, [SRT])
    assert calls.read_text().splitlines() == ["2", "1"]


async def test_worker_prepare_batch_skips_scans_when_batch_failed_and_active_is_none(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "calls"
    body = (
        f"open({str(calls)!r}, 'a').write(str(sys.argv.count('-map')) + '\\n')\n"
        "sys.stderr.write('corrupt stream\\n')\n"
        "sys.exit(1)\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="prep-skip-failed")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(tmp_path / "c"), ffmpeg=ffmpeg)
    await worker.prepare_batch(FP, tmp_path / "x.mkv", [SRT, s3], active=None)
    assert calls.read_text().splitlines() == ["2"]
    # Second call with active=None must return early instead of launching N single-stream scans.
    await worker.prepare_batch(FP, tmp_path / "x.mkv", [SRT, s3], active=None)
    assert calls.read_text().splitlines() == ["2"]


async def test_worker_cancel_other_preempts_different_file_but_keeps_same_file(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "pid"
    ffmpeg = fake_ffmpeg(
        tmp_path, FORK_SLEEPER.format(pid=str(pid_file)) + "time.sleep(60)", name="preempt-batch"
    )
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    cache_dir = tmp_path / "c"
    worker = subs.EmbeddedSubtitleWorker(subs.SubtitleCache(cache_dir), ffmpeg=ffmpeg)
    file_a = tmp_path / "a.mkv"
    file_b = tmp_path / "b.mkv"
    prep = asyncio.create_task(worker.prepare_batch(FP, file_a, [SRT, s3]))
    assert await asyncio.to_thread(wait_for, lambda: pid_file.is_file() and pid_file.stat().st_size)
    # keeping the same owner leaves the running batch untouched
    await worker.cancel_other((FP, file_a))
    assert alive(pid_of(pid_file))
    # switching to another file kills file A's process group and cleans temp dir
    await asyncio.wait_for(worker.cancel_other(("other-fp", file_b)), 5)
    await asyncio.wait_for(prep, 5)
    assert await asyncio.to_thread(wait_for, lambda: not alive(pid_of(pid_file)))
    assert not list(cache_dir.glob("*"))
    assert not worker._jobs and not worker._batches
    await asyncio.wait_for(worker.wait_idle(), 1)


def test_batch_command_window_adds_copyts_start_at_zero_ss_and_to(tmp_path: Path) -> None:
    source = tmp_path / "film.mkv"
    out_srt = tmp_path / "2.vtt"
    out_ass = tmp_path / "3.ass"
    assert subs.extract_batch_command(
        "ffmpeg", source, [(SRT, out_srt), (ASS, out_ass)], start_s=0.0, end_s=480.0
    ) == [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-protocol_whitelist", "file", "-copyts", "-start_at_zero", "-i", str(source.absolute()),
        "-map", "0:2", "-to", "480.000", "-c:s", "webvtt", "-f", "webvtt", str(out_srt.absolute()),
        "-map", "0:3", "-to", "480.000", "-c:s", "copy", "-f", "ass", str(out_ass.absolute()),
    ]  # fmt: skip
    assert subs.extract_batch_command(
        "ffmpeg", source, [(SRT, out_srt)], start_s=581.0, end_s=1061.0
    ) == [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-protocol_whitelist", "file", "-copyts", "-start_at_zero",
        "-ss", "581.000", "-i", str(source.absolute()),
        "-map", "0:2", "-to", "1061.000", "-c:s", "webvtt", "-f", "webvtt", str(out_srt.absolute()),
    ]  # fmt: skip


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_extract_embedded_window_on_real_fixtures_and_empty_window(tmp_path: Path) -> None:
    work = tmp_path / "work"
    multi = media("sub_multi_lang.mkv")
    info = await probe(multi)
    head = await subs.extract_embedded_window(
        multi, info.subtitles, start_s=0.0, end_s=4.0, work_dir=work
    )
    assert set(head) == {s.index for s in info.subtitles}
    for vtt in head.values():
        assert vtt.startswith("WEBVTT") and "-->" in vtt
        cues = pysubs2.SSAFile.from_string(vtt, format_="vtt").events
        assert cues and all(e.start <= 4000 for e in cues)
    assert not list(work.glob(".window-*"))

    # A window before the first cue (0.5 s) returns valid cue-less WebVTT instead of raising.
    empty = await subs.extract_embedded_window(
        multi, info.subtitles, start_s=0.0, end_s=0.1, work_dir=work
    )
    assert all(v == subs.EMPTY_VTT for v in empty.values())

    # ASS embedded track converts cleanly inside a window too.
    ass_src = media("sub_ass.mkv")
    ass_info = await probe(ass_src)
    ass_head = await subs.extract_embedded_window(
        ass_src, ass_info.subtitles, start_s=0.0, end_s=4.0, work_dir=work
    )
    assert len(ass_head) == 1
    vtt_ass = next(iter(ass_head.values()))
    assert vtt_ass.startswith("WEBVTT") and "{\\" not in vtt_ass


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_extract_embedded_window_bounds_bytes_read_with_late_forced_track(
    tmp_path: Path,
) -> None:
    normal_srt = tmp_path / "normal.srt"
    normal_srt.write_text(
        "\n".join(
            f"{i + 1}\n00:00:{t:02d},000 --> 00:00:{t + 1:02d},000\nLine {t}\n"
            for i, t in enumerate(range(1, 39, 2))
        ),
        encoding="utf-8",
    )
    forced_srt = tmp_path / "forced.srt"
    forced_srt.write_text("1\n00:00:37,000 --> 00:00:39,000\nLate forced cue\n", encoding="utf-8")
    mkv = tmp_path / "late_forced.mkv"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=480x270:rate=25:duration=40",
            "-i",
            str(normal_srt),
            "-i",
            str(forced_srt),
            "-map",
            "0:v",
            "-map",
            "1:0",
            "-map",
            "2:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-g",
            "25",
            "-c:s",
            "srt",
            "-disposition:s:1",
            "forced",
            "-metadata:s:s:1",
            "title=English Forced",
            str(mkv),
        ],
        check=True,
    )
    info = await probe(mkv)
    assert len(info.subtitles) == 2
    assert not info.subtitles[0].forced and info.subtitles[0].title is None
    assert info.subtitles[1].forced
    real_ffmpeg = shutil.which("ffmpeg")
    assert real_ffmpeg is not None
    stats_file = tmp_path / "avio_stats.txt"
    wrapper = fake_ffmpeg(
        tmp_path,
        f"import re, subprocess\n"
        f"argv = [{real_ffmpeg!r}] + sys.argv[1:]\n"
        f"if '-v' in argv:\n"
        f"    argv[argv.index('-v') + 1] = 'verbose'\n"
        f"res = subprocess.run(argv, capture_output=True)\n"
        f"m = re.search(rb'Statistics: ([0-9]+) bytes read', res.stderr)\n"
        f"if m:\n"
        f"    open({str(stats_file)!r}, 'w').write(m.group(1).decode())\n"
        f"sys.exit(res.returncode)\n",
        name="stats-ffmpeg",
    )
    work = tmp_path / "work"
    head = await subs.extract_embedded_window(
        mkv, info.subtitles, start_s=0.0, end_s=5.0, work_dir=work, ffmpeg=wrapper
    )
    bytes_read = int(stats_file.read_text().strip())
    assert bytes_read < mkv.stat().st_size * 0.5
    assert "Line 1" in head[info.subtitles[0].index]
    assert "Line 37" not in head[info.subtitles[0].index]
    assert head[info.subtitles[1].index] == subs.EMPTY_VTT
    # Title-only Forced stream (forced=False) and all-forced input return EMPTY_VTT without ffmpeg.
    title_forced = SubtitleStream(index=9, codec="subrip", is_text=True, title="Spanish (Forced)")
    only_forced = await subs.extract_embedded_window(
        mkv, [title_forced], start_s=0.0, end_s=5.0, work_dir=work, ffmpeg="/nonexistent/ffmpeg"
    )
    assert only_forced == {9: subs.EMPTY_VTT}


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_extract_embedded_window_matches_full_on_nonzero_start_time(tmp_path: Path) -> None:
    srt = tmp_path / "cues.srt"
    srt.write_text(
        "\n".join(
            f"{i + 1}\n00:00:{t:02d},000 --> 00:00:{t + 1:02d},000\nCue {t}\n"
            for i, t in enumerate(range(1, 16, 2))
        ),
        encoding="utf-8",
    )
    mkv = tmp_path / "offset.mkv"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=25:duration=16",
            "-i",
            str(srt),
            "-map",
            "0:v",
            "-map",
            "1:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "25",
            "-c:s",
            "srt",
            "-output_ts_offset",
            "10.0",
            str(mkv),
        ],
        check=True,
    )
    info = await probe(mkv)
    work = tmp_path / "work"
    full = await subs.extract_embedded_batch(mkv, info.subtitles, work_dir=work)
    idx = info.subtitles[0].index
    full_vtt = full[idx]
    assert isinstance(full_vtt, str)
    full_cues = [
        (e.start, e.end, e.text)
        for e in pysubs2.SSAFile.from_string(full_vtt, format_="vtt").events
    ]
    win0 = await subs.extract_embedded_window(
        mkv, info.subtitles, start_s=0.0, end_s=6.0, work_dir=work
    )
    win0_cues = [
        (e.start, e.end, e.text)
        for e in pysubs2.SSAFile.from_string(win0[idx], format_="vtt").events
    ]
    assert win0_cues == [c for c in full_cues if c[0] <= 6000]
    win5 = await subs.extract_embedded_window(
        mkv, info.subtitles, start_s=5.0, end_s=12.0, work_dir=work
    )
    win5_cues = [
        (e.start, e.end, e.text)
        for e in pysubs2.SSAFile.from_string(win5[idx], format_="vtt").events
    ]
    assert win5_cues
    assert all(c in full_cues for c in win5_cues)
    assert any(c[2] == "Cue 7" for c in win5_cues)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_extract_embedded_window_matches_full_on_nonzero_start_time_ass(
    tmp_path: Path,
) -> None:
    ass = tmp_path / "cues.ass"
    header = (
        "[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,"
        "0,0,1,2,2,2,10,10,10,1\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = "\n".join(
        f"Dialogue: 0,0:00:{t:02d}.00,0:00:{t + 1:02d}.00,Default,,0,0,0,,Cue {t}"
        for t in range(1, 16, 2)
    )
    ass.write_text(header + events + "\n", encoding="utf-8")
    mkv = tmp_path / "offset_ass.mkv"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=25:duration=16",
            "-i",
            str(ass),
            "-map",
            "0:v",
            "-map",
            "1:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "25",
            "-c:s",
            "ass",
            "-output_ts_offset",
            "10.0",
            str(mkv),
        ],
        check=True,
    )
    info = await probe(mkv)
    work = tmp_path / "work"
    full = await subs.extract_embedded_batch(mkv, info.subtitles, work_dir=work)
    idx = info.subtitles[0].index
    full_vtt = full[idx]
    assert isinstance(full_vtt, str)
    full_cues = [
        (e.start, e.end, e.text)
        for e in pysubs2.SSAFile.from_string(full_vtt, format_="vtt").events
    ]
    win0 = await subs.extract_embedded_window(
        mkv, info.subtitles, start_s=0.0, end_s=6.0, work_dir=work
    )
    win0_cues = [
        (e.start, e.end, e.text)
        for e in pysubs2.SSAFile.from_string(win0[idx], format_="vtt").events
    ]
    assert win0_cues == [c for c in full_cues if c[0] <= 6000]
    win5 = await subs.extract_embedded_window(
        mkv, info.subtitles, start_s=5.0, end_s=12.0, work_dir=work
    )
    win5_cues = [
        (e.start, e.end, e.text)
        for e in pysubs2.SSAFile.from_string(win5[idx], format_="vtt").events
    ]
    assert win5_cues
    assert all(c in full_cues for c in win5_cues)
    assert any(c[2] == "Cue 7" for c in win5_cues)


async def test_extract_embedded_window_per_stream_error_does_not_abort_siblings(
    tmp_path: Path,
) -> None:
    # Write a valid VTT for stream 2, omit stream 3's output file -> SubtitleNotFoundError on 3.
    body = (
        "args = sys.argv[1:]\n"
        "for i, a in enumerate(args):\n"
        "    if a == '-map' and args[i + 1] == '0:2':\n"
        "        open(args[i + 8], 'w').write('WEBVTT\\n\\n00:01.000 --> 00:02.000\\nsibling\\n')\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="window-partial-err")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    res = await subs.extract_embedded_window(
        tmp_path / "x.mkv",
        [SRT, s3],
        start_s=0.0,
        end_s=5.0,
        work_dir=tmp_path / "w",
        ffmpeg=ffmpeg,
    )
    assert "sibling" in res[2]
    assert res[3] == subs.EMPTY_VTT


async def test_worker_uncached_and_has_job(tmp_path: Path) -> None:
    body = (
        "time.sleep(0.2)\n"
        "args = sys.argv[1:]\n"
        "if 'pipe:1' in args:\n"
        f"    {GOOD_VTT}\n"
        "else:\n"
        "    for i, a in enumerate(args):\n"
        "        if a == '-map':\n"
        "            open(args[i + 6], 'w').write('WEBVTT\\n\\n00:00.000 --> 00:01.000\\nok\\n')\n"
    )
    ffmpeg = fake_ffmpeg(tmp_path, body, name="hasjob-batch")
    s3 = SubtitleStream(index=3, codec="subrip", is_text=True)
    cache = subs.SubtitleCache(tmp_path / "c")
    cache.store(FP, subs.embedded_track_key(SRT), "WEBVTT\n\n00:00.000 --> 00:01.000\ncached\n")
    worker = subs.EmbeddedSubtitleWorker(cache, ffmpeg=ffmpeg)
    src = tmp_path / "x.mkv"
    assert await worker.uncached(FP, [SRT, s3]) == [s3]
    assert not worker.has_job(FP, src)
    prep = asyncio.create_task(worker.prepare_batch(FP, src, [SRT, s3]))
    await asyncio.sleep(0.05)
    assert worker.has_job(FP, src)
    await asyncio.wait_for(prep, 5)
    assert not worker.has_job(FP, src)
    assert await worker.uncached(FP, [SRT, s3]) == []
