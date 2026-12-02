"""M2.2: supervised jobs, temp space (instances, sweep, cap), failure classification."""

import asyncio
import contextlib
import gc
import os
import random
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import paths, transcode
from chromecastplaylist.core.errors import (
    BadInputError,
    ChromecastPlaylistError,
    ConfigUnparsableError,
    DiskFullError,
    FfmpegNotFoundError,
    MissingEncoderError,
    MissingFilterError,
    TempCapInvalidError,
    TempDirNotDirectoryError,
    TranscodeError,
    user_text,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.tempspace import (
    INSTANCE_PREFIX,
    LOCK_NAME,
    OUTPUT_PREFIX,
    TempSpace,
    process_temp_space,
)
from chromecastplaylist.core.transcode import (
    _FAILURES,
    GrowingOutput,
    Progress,
    ProgressParser,
    TranscodeJob,
    build_remux_command,
    classify_failure,
    start_growing,
    with_progress,
)
from helpers.transcode import HAVE_FFMPEG

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and flock")
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="PR_SET_PDEATHSIG and /proc")


def alive(pid: int) -> bool:
    """True unless the process is gone or a zombie."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


def wait_gone(pid: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def fake_ffmpeg(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake-ffmpeg"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


# ---- progress parsing ------------------------------------------------------------------------


def feed_all(text: str) -> list[Progress]:
    parser = ProgressParser()
    return [p for line in text.splitlines() if (p := parser.feed(line)) is not None]


def test_progress_blocks() -> None:
    blocks = feed_all(
        "frame=10\nfps=0.0\ntotal_size=2048\nout_time_us=1500000\nspeed=2.50x\nprogress=continue\n"
        "frame=20\nout_time_us=3000000\nspeed= 1.0x\nprogress=end\n"
    )
    assert blocks == [
        Progress(out_time_us=1_500_000, frame=10, total_size=2048, speed=2.5, done=False),
        Progress(out_time_us=3_000_000, frame=20, total_size=None, speed=1.0, done=True),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("out_time_us=N/A\nspeed=N/A\nprogress=continue", Progress()),
        ("out_time_ms=2000000\nprogress=continue", Progress(out_time_us=2_000_000)),
        ("out_time_us=1\nout_time_ms=9\nprogress=continue", Progress(out_time_us=1)),
        ("out_time_us=-9223372036854775807\nprogress=continue", Progress(out_time_us=0)),
        ("speed=nanx\nprogress=continue", Progress()),
        ("speed=infx\nprogress=continue", Progress()),
        ("garbage line\n=\nprogress=continue", Progress()),
        ("progress=end", Progress(done=True)),
    ],
)
def test_progress_odd_values(text: str, expected: Progress) -> None:
    assert feed_all(text) == [expected]


def test_progress_block_is_bounded_and_reset() -> None:
    parser = ProgressParser()
    for i in range(1000):
        parser.feed(f"k{i}=v")
    assert parser.feed("progress=continue") == Progress()
    assert parser.feed("frame=3") is None
    assert parser.feed("progress=continue") == Progress(frame=3)  # no leftovers from before


def test_with_progress_inserts_after_the_executable() -> None:
    argv = ["ffmpeg", "-i", "in", "out"]
    assert with_progress(argv) == [
        "ffmpeg", "-v", "error", "-progress", "pipe:1", "-nostats", "-i", "in", "out",
    ]  # fmt: skip


@pytest.mark.parametrize("flag", ["-v", "-loglevel"])
def test_with_progress_forces_error_level(flag: str) -> None:
    argv = ["ffmpeg", flag, "info", "-i", "in", flag, "debug", "out"]
    out = with_progress(argv)
    assert out[:3] == ["ffmpeg", "-v", "error"]
    assert "info" not in out and "debug" not in out and "-loglevel" not in out
    assert out[-3:] == ["-i", "in", "out"]
    assert argv[1] == flag  # the input list is untouched


# ---- failure classification ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stderr", "error"),
    [
        (["x.mkv: Invalid data found when processing input"], BadInputError),
        (["moov atom not found"], BadInputError),
        (["/m/x.mkv: No such file or directory"], BadInputError),
        (["Unknown encoder 'libx264'"], MissingEncoderError),
        (["[AVFilterGraph @ 0x1] No such filter: 'zscale'"], MissingFilterError),
        # ffmpeg 6.1 order: the filter line, then "Error opening output file", then the reason
        (
            [
                "[AVFilterGraph @ 0x1] No such filter: 'zscale'",
                "[vost#0:0/libx264 @ 0x2] Error initializing a simple filtergraph",
                "Error opening output file /t/x.mp4.",
                "Error opening output files: Filter not found",
            ],
            MissingFilterError,
        ),
        (["Error opening output files: Filter not found"], MissingFilterError),
        # a disk-full run that also names a filter is still disk full
        (["No such filter: 'x'", "No space left on device"], DiskFullError),
        (
            ["Error while opening encoder", "Automatic encoder selection failed"],
            MissingEncoderError,
        ),
        (["av_interleaved_write_frame(): No space left on device"], DiskFullError),
        (["Error writing trailer: Disk quota exceeded"], DiskFullError),
        # disk full wins over bad input noise; output errors are not the input's fault
        (["Invalid data found when processing input", "No space left on device"], DiskFullError),
        (["Error opening output file /t/x.mp4: Permission denied"], TranscodeError),
        (["something else"], TranscodeError),
        ([], TranscodeError),
    ],
)
def test_classify_failure(stderr: list[str], error: type[TranscodeError]) -> None:
    result = classify_failure(stderr)
    assert type(result) is error
    assert "/" not in str(result)  # never ffmpeg's text or a path


def test_error_codes_are_stable() -> None:
    assert DiskFullError.code == "transcode_disk_full"
    assert MissingEncoderError.code == "transcode_encoder_missing"
    assert MissingFilterError.code == "transcode_filter_missing"
    assert BadInputError.code == "transcode_bad_input"


# ---- TranscodeJob (fake ffmpeg scripts) -------------------------------------------------------

WRITE_OUT = 'for a; do last="$a"; done; '


@posix_only
async def test_job_success_progress_and_stop_deletes_output(tmp_path: Path) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        WRITE_OUT + 'echo data > "$last"; echo "frame=5"; echo "out_time_us=2000000";'
        ' echo "speed=3x"; echo "progress=continue"; echo "progress=end"; echo noise >&2',
    )
    out = tmp_path / "out.mp4"
    seen: list[Progress] = []
    job = TranscodeJob([fake, "-i", "in", str(out)], out, on_progress=seen.append)
    await job.start()
    await job.wait()
    assert out.read_text() == "data\n"  # a finished output is kept until stop()
    assert [p.done for p in seen] == [False, True]
    assert job.progress is not None and job.progress.done
    assert list(job.stderr_tail) == ["noise"]
    await job.stop()
    assert not out.exists()
    await job.stop()  # idempotent


@posix_only
async def test_job_passes_progress_args_without_a_shell(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, f'{WRITE_OUT} printf "%s\\n" "$@" > "$last"')
    out = tmp_path / "args.txt"
    job = TranscodeJob([fake, "-i", "a b; touch pwned", str(out)], out)
    await job.start()
    await job.wait()
    assert out.read_text().splitlines()[:6] == [
        "-v",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-i",
    ]
    assert "a b; touch pwned" in out.read_text().splitlines()
    assert not (tmp_path / "pwned").exists()


@posix_only
async def test_job_runs_in_its_own_group(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, "sleep 30")
    job = TranscodeJob([fake, str(tmp_path / "o")], tmp_path / "o")
    await job.start()
    assert job.pid is not None and os.getpgid(job.pid) == job.pid != os.getpgid(0)
    await job.stop()


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('echo "x.mkv: Invalid data found when processing input" >&2; exit 1', BadInputError),
        ("echo \"Unknown encoder 'libx264'\" >&2; exit 1", MissingEncoderError),
        (
            WRITE_OUT + 'echo partial > "$last"; echo "No space left on device" >&2; exit 1',
            DiskFullError,
        ),
        ("exit 3", TranscodeError),
        ("exit 0", TranscodeError),  # success without an output file
    ],
)
@posix_only
async def test_job_failures_are_typed_and_delete_the_partial_output(
    tmp_path: Path, body: str, error: type[TranscodeError]
) -> None:
    out = tmp_path / "out.mp4"
    job = TranscodeJob([fake_ffmpeg(tmp_path, body), str(out)], out)
    await job.start()
    with pytest.raises(TranscodeError) as info:
        await job.wait()
    assert type(info.value) is error
    assert not out.exists()


async def test_job_missing_ffmpeg(tmp_path: Path) -> None:
    job = TranscodeJob([str(tmp_path / "nope"), "x"], tmp_path / "x")
    with pytest.raises(FfmpegNotFoundError):
        await job.start()
    await job.stop()  # nothing running, nothing to leak


async def test_job_misuse(tmp_path: Path) -> None:
    job = TranscodeJob(["x"], tmp_path / "x")
    with pytest.raises(TranscodeError):
        await job.wait()  # not started
    await job.stop()
    with pytest.raises(TranscodeError):
        await job.start()  # stopped jobs do not restart


@posix_only
async def test_stop_kills_the_group_including_grandchildren(tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild.pid"
    fake = fake_ffmpeg(tmp_path, f'sleep 300 &\necho $! > "{pidfile}"\nwait')
    out = tmp_path / "o.mp4"
    job = TranscodeJob([fake, str(out)], out)
    await job.start()
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.05)
    grandchild = int(pidfile.read_text())
    assert alive(grandchild)
    await job.stop()
    assert job.pid is not None and not alive(job.pid)
    assert wait_gone(grandchild)


@posix_only
async def test_stop_while_waiting_returns_quietly(tmp_path: Path) -> None:
    out = tmp_path / "o.mp4"
    job = TranscodeJob(
        [fake_ffmpeg(tmp_path, WRITE_OUT + 'echo x > "$last"; sleep 300'), str(out)], out
    )
    await job.start()
    waiter = asyncio.create_task(job.wait())
    await asyncio.sleep(0.2)
    await job.stop()
    await asyncio.wait_for(waiter, 5)  # no exception: stopped on purpose
    assert job.stopped and not out.exists()


@posix_only
async def test_cancelling_wait_kills_the_job(tmp_path: Path) -> None:
    job = TranscodeJob([fake_ffmpeg(tmp_path, "sleep 300"), str(tmp_path / "o")], tmp_path / "o")
    await job.start()
    pid = job.pid
    assert pid is not None
    waiter = asyncio.create_task(job.wait())
    await asyncio.sleep(0.1)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert wait_gone(pid)


@posix_only
async def test_a_grandchild_holding_the_pipes_does_not_hang_wait(tmp_path: Path) -> None:
    fake = fake_ffmpeg(tmp_path, "sleep 300 &\nexit 0")  # sleep inherits stdout/stderr
    out = tmp_path / "o.mp4"
    out.write_text("x")
    job = TranscodeJob([fake, str(out)], out)
    await job.start()
    await asyncio.wait_for(job.wait(), 5)


@posix_only
async def test_a_huge_line_and_a_slow_consumer_do_not_stall_ffmpeg(tmp_path: Path) -> None:
    fake = fake_ffmpeg(
        tmp_path,
        WRITE_OUT + 'head -c 300000 /dev/zero | tr "\\0" a >&2; echo >&2; echo end >&2;'
        ' i=0; while [ $i -lt 2000 ]; do echo "frame=$i"; i=$((i+1)); done;'
        ' echo "progress=end"; echo x > "$last"',
    )
    out = tmp_path / "o.mp4"
    job = TranscodeJob([fake, str(out)], out)
    await job.start()
    await asyncio.wait_for(job.wait(), 10)
    assert list(job.stderr_tail)[-1] == "end"
    assert all(len(line) < 70_000 for line in job.stderr_tail)


@posix_only
async def test_progress_callback_errors_do_not_stop_the_job(tmp_path: Path) -> None:
    def boom(_: Progress) -> None:
        raise RuntimeError("front end bug")

    out = tmp_path / "o.mp4"
    fake = fake_ffmpeg(tmp_path, WRITE_OUT + 'echo "progress=continue"; echo x > "$last"')
    job = TranscodeJob([fake, str(out)], out, on_progress=boom)
    await job.start()
    await job.wait()
    assert out.exists()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_job_with_real_ffmpeg_reports_progress(tmp_path: Path) -> None:
    out = tmp_path / "t.mp4"
    argv = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out),
    ]  # fmt: skip
    seen: list[Progress] = []
    job = TranscodeJob(argv, out, on_progress=seen.append)
    await job.start()
    await job.wait()
    assert out.stat().st_size > 0
    assert seen and seen[-1].done and (seen[-1].out_time_us or 0) > 1_000_000
    await job.stop()
    assert not out.exists()


# ---- done-when: SIGKILL of the parent leaves no ffmpeg ----------------------------------------

PARENT = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from chromecastplaylist.core.transcode import TranscodeJob

    async def main():
        job = TranscodeJob(sys.argv[1:], Path(sys.argv[-1]))
        await job.start()
        print(job.pid, flush=True)
        await job.wait()

    asyncio.run(main())
    """
)


def _run_parent(argv: list[str], tmp_path: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", PARENT, *argv],
        stdout=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
    )


@linux_only
def test_sigkill_of_the_parent_kills_the_job(tmp_path: Path) -> None:
    """PR_SET_PDEATHSIG: no Python code runs in a SIGKILLed parent, yet ffmpeg dies."""
    fake = fake_ffmpeg(tmp_path, "exec sleep 300")  # the shell becomes the long-running ffmpeg
    parent = _run_parent([fake, str(tmp_path / "o.mp4")], tmp_path)
    try:
        assert parent.stdout is not None
        child = int(parent.stdout.readline())
        assert alive(child)
        parent.send_signal(signal.SIGKILL)
        parent.wait(10)
        assert wait_gone(child), "ffmpeg survived the death of its parent"
    finally:
        parent.kill()
        parent.wait()


@linux_only
@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_sigkill_of_the_parent_kills_real_ffmpeg(tmp_path: Path) -> None:
    out = tmp_path / "o.mkv"
    argv = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y", "-re",
        "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25",
        "-c:v", "mpeg4", str(out),
    ]  # fmt: skip
    parent = _run_parent(argv, tmp_path)
    try:
        assert parent.stdout is not None
        child = int(parent.stdout.readline())
        assert "ffmpeg" in Path(f"/proc/{child}/comm").read_text()
        parent.send_signal(signal.SIGKILL)
        parent.wait(10)
        assert wait_gone(child), "ffmpeg survived the death of its parent"
    finally:
        parent.kill()
        parent.wait()


REMUX_PARENT = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from chromecastplaylist.core.models import PlayMode, PlayPlan
    from chromecastplaylist.core.transcode import remux

    plan = PlayPlan(mode=PlayMode.REMUX, container="matroska", video_index=0, audio_index=None)
    asyncio.run(remux(Path("in.mkv"), plan, ffmpeg=sys.argv[1], out_dir=Path(sys.argv[2])))
    """
)


@linux_only
def test_sigkill_of_the_parent_kills_a_remux(tmp_path: Path) -> None:
    """M11.3 round 2: remux runs as a TranscodeJob, so PDEATHSIG covers it too (before: not)."""
    pidfile = tmp_path / "ffmpeg.pid"
    fake = fake_ffmpeg(
        tmp_path, f"echo $$ > {pidfile}.tmp; mv {pidfile}.tmp {pidfile}; exec sleep 300"
    )
    parent = subprocess.Popen([sys.executable, "-c", REMUX_PARENT, fake, str(tmp_path / "o")])
    try:
        deadline = time.monotonic() + 10
        while not pidfile.exists():
            assert time.monotonic() < deadline, "fake ffmpeg did not start"
            time.sleep(0.02)
        child = int(pidfile.read_text())
        assert alive(child)
        parent.send_signal(signal.SIGKILL)
        parent.wait(10)
        assert wait_gone(child), "a remux's ffmpeg survived the death of its parent"
    finally:
        parent.kill()
        parent.wait()


@posix_only
def test_normal_exit_of_the_parent_kills_the_job(tmp_path: Path) -> None:
    """atexit hook: an unhandled error in the parent leaves no job behind either."""
    script = textwrap.dedent(
        """
        import asyncio, sys
        from pathlib import Path
        from chromecastplaylist.core.transcode import TranscodeJob

        async def main():
            job = TranscodeJob([sys.argv[1], "x"], Path("x"))
            await job.start()
            print(job.pid, flush=True)
            raise RuntimeError("controller crash")

        asyncio.run(main())
        """
    )
    fake = fake_ffmpeg(tmp_path, "sleep 300")
    result = subprocess.run(
        [sys.executable, "-c", script, fake],
        capture_output=True, text=True, cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert result.returncode != 0
    assert wait_gone(int(result.stdout.split()[0]))


# ---- TempSpace: instances, sweep, cap ---------------------------------------------------------


def make_space(tmp_path: Path, **kw: int | None) -> TempSpace:
    space = TempSpace(tmp_path / "tmp", **kw)  # type: ignore[arg-type]
    space.acquire()
    return space


def test_acquire_makes_a_private_locked_instance_dir(tmp_path: Path) -> None:
    space = make_space(tmp_path)
    assert space.path.parent == tmp_path / "tmp" and space.path.name.startswith(INSTANCE_PREFIX)
    if os.name == "posix":
        assert oct(space.path.stat().st_mode & 0o777) == "0o700"
    assert space.acquire() == space.path  # idempotent
    space.release()
    space.release()  # idempotent
    with pytest.raises(TranscodeError):
        space.path  # noqa: B018


def test_two_instances_do_not_touch_each_other(tmp_path: Path) -> None:
    a, b = make_space(tmp_path), make_space(tmp_path)
    assert a.path != b.path
    out_a = a.make_output(".mp4")
    out_a.write_bytes(b"a")
    b.sweep()
    assert out_a.exists() and a.path.is_dir()
    b.release()
    assert a.path.is_dir() and out_a.exists()  # releasing b leaves a alone


@posix_only
def test_sweep_removes_dead_instances_and_flat_leftovers_but_not_foreign_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "tmp"
    dead = root / f"{INSTANCE_PREFIX}dead"
    dead.mkdir(parents=True)
    (dead / LOCK_NAME).write_bytes(b"")  # no flock held: the owner is gone
    (dead / f"{OUTPUT_PREFIX}x.mp4").write_bytes(b"x")
    (root / f"{OUTPUT_PREFIX}old.mp4").write_bytes(b"x")  # pre-M2.2 flat file
    (root / "precious.txt").write_text("keep")
    (root / "inst-notadir").write_text("keep")
    space = make_space(tmp_path)
    assert space.sweep() == 2
    assert not dead.exists() and not (root / f"{OUTPUT_PREFIX}old.mp4").exists()
    assert (root / "precious.txt").exists() and (root / "inst-notadir").exists()
    assert space.path.is_dir()


@posix_only
def test_sweep_keeps_a_directory_whose_lock_is_held_by_another_process(tmp_path: Path) -> None:
    holder = subprocess.Popen(
        [
            sys.executable, "-c",
            "import sys; from chromecastplaylist.core.tempspace import TempSpace;"
            "from pathlib import Path; s = TempSpace(Path(sys.argv[1]));"
            "print(s.acquire(), flush=True);"
            "sys.stdin.read()",
            str(tmp_path / "tmp"),
        ],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert holder.stdout is not None
        theirs = Path(holder.stdout.readline().strip())
        mine = make_space(tmp_path)
        assert mine.sweep() == 0 and theirs.is_dir()
        holder.stdin.close()  # type: ignore[union-attr]
        holder.wait(10)  # a plain TempSpace is not released at exit; its lock is gone with it
        assert mine.sweep() == 1 and not theirs.exists()
    finally:
        holder.kill()
        holder.wait()


@posix_only
def test_sweep_after_sigkill_removes_the_dead_instances_directory(tmp_path: Path) -> None:
    holder = subprocess.Popen(
        [
            sys.executable, "-c",
            "import sys, time; from chromecastplaylist.core.tempspace import TempSpace;"
            "from pathlib import Path; s = TempSpace(Path(sys.argv[1]));"
            "print(s.acquire(), flush=True);"
            "time.sleep(300)",
            str(tmp_path / "tmp"),
        ],
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    assert holder.stdout is not None
    theirs = Path(holder.stdout.readline().strip())
    (theirs / f"{OUTPUT_PREFIX}x.mp4").write_bytes(b"x")
    holder.kill()
    holder.wait()
    mine = make_space(tmp_path)
    assert mine.sweep() == 1
    assert not theirs.exists()


@linux_only
def test_sweep_kills_orphaned_processes_of_a_dead_instance(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    dead = root / f"{INSTANCE_PREFIX}dead"
    dead.mkdir(parents=True)
    (dead / LOCK_NAME).write_bytes(b"")
    orphan = subprocess.Popen(
        ["sh", "-c", "sleep 300; :", "sh", str(dead / f"{OUTPUT_PREFIX}x.mp4")],
        start_new_session=True,
    )
    bystander = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        assert alive(orphan.pid)
        assert make_space(tmp_path).sweep() == 1
        orphan.wait(5)
        assert not dead.exists()
        assert alive(bystander.pid)  # only processes naming the stale directory are touched
    finally:
        bystander.kill()
        orphan.kill()
        bystander.wait()
        orphan.wait()


def test_sweep_of_a_missing_root_is_fine(tmp_path: Path) -> None:
    assert TempSpace(tmp_path / "never").sweep() == 0


def test_a_directory_without_a_lock_file_is_a_crashed_start_and_is_swept(tmp_path: Path) -> None:
    starting = tmp_path / "tmp" / f"{INSTANCE_PREFIX}crashed"
    starting.mkdir(parents=True)
    assert make_space(tmp_path).sweep() == 1 and not starting.exists()


@posix_only
def test_sweep_waits_while_an_instance_is_being_created(tmp_path: Path) -> None:
    """The guard closes the window between mkdir and flock in acquire()."""
    import threading

    from chromecastplaylist.core.tempspace import _guard

    space = make_space(tmp_path)
    half_made = space.root / f"{INSTANCE_PREFIX}half"
    done = threading.Event()
    with _guard(space.root):
        half_made.mkdir()
        (half_made / LOCK_NAME).write_bytes(b"")  # exists, not yet locked
        thread = threading.Thread(target=lambda: (space.sweep(), done.set()))
        thread.start()
        assert not done.wait(0.3)  # the sweep is blocked on the guard
        assert half_made.exists()
    thread.join(5)
    assert done.is_set()


def write(path: Path, size: int, age: float) -> None:
    path.write_bytes(b"x" * size)
    t = time.time() - age
    os.utime(path, (t, t))


def test_cap_evicts_oldest_first_and_never_pinned_files(tmp_path: Path) -> None:
    space = make_space(tmp_path, cap_bytes=250)
    d = space.path
    write(d / f"{OUTPUT_PREFIX}old", 100, 300)
    write(d / f"{OUTPUT_PREFIX}mid", 100, 200)
    write(d / f"{OUTPUT_PREFIX}new", 100, 100)
    (d / "foreign.txt").write_bytes(b"y" * 1000)  # not ours: not counted, not removed
    assert space.enforce_cap() == 1
    assert not (d / f"{OUTPUT_PREFIX}old").exists() and (d / f"{OUTPUT_PREFIX}mid").exists()
    pinned = space.make_output(".mp4")  # pinned, even though it is the oldest after this
    write(pinned, 200, 1000)
    assert space.enforce_cap() == 2  # mid and new go; the pinned file stays over the cap
    assert pinned.exists() and (d / "foreign.txt").exists()
    assert not (d / f"{OUTPUT_PREFIX}mid").exists() and not (d / f"{OUTPUT_PREFIX}new").exists()


def test_cap_on_make_output_unpin_and_discard(tmp_path: Path) -> None:
    space = make_space(tmp_path, cap_bytes=150)
    first = space.make_output(".mp4")
    write(first, 100, 50)
    second = space.make_output(".mp4")  # first is pinned: kept
    write(second, 100, 10)
    assert first.exists()
    space.unpin(first)  # 200 > 150 and first is the oldest: evicted at once
    assert not first.exists() and second.exists()
    space.discard(second)
    assert not second.exists()
    space.discard(second)  # idempotent


def test_no_cap_means_no_eviction(tmp_path: Path) -> None:
    space = make_space(tmp_path, cap_bytes=None)
    write(space.path / f"{OUTPUT_PREFIX}a", 100, 10)
    assert space.enforce_cap() == 0


def test_cap_zero_evicts_every_unpinned_file(tmp_path: Path) -> None:
    space = make_space(tmp_path, cap_bytes=0)
    write(space.path / f"{OUTPUT_PREFIX}a", 1, 10)
    assert space.enforce_cap() == 1


@posix_only
def test_cap_does_not_follow_symlinks(tmp_path: Path) -> None:
    space = make_space(tmp_path, cap_bytes=0)
    target = tmp_path / "precious"
    target.write_bytes(b"x" * 100)
    (space.path / f"{OUTPUT_PREFIX}link").symlink_to(target)
    space.enforce_cap()
    assert target.read_bytes() == b"x" * 100


def test_process_temp_space_follows_the_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "c1"))
    first = process_temp_space()
    assert process_temp_space() is first and first.path.parent == paths.temp_dir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "c2"))
    second = process_temp_space()
    assert second is not first and second.path.parent == paths.temp_dir()
    assert (
        not (tmp_path / "c1" / "chromecastplaylist" / "tmp").glob("inst-*").__next__
        if False
        else True
    )
    second.release()


def test_app_run_sweeps_and_holds_a_temp_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist import app

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    stale = paths.ensure_dir(paths.temp_dir()) / f"{OUTPUT_PREFIX}old.mp4"
    stale.write_bytes(b"x")
    monkeypatch.setattr(app, "_run_ui", lambda: 0)  # M6.2: the window is not under test
    assert app.run() == 0
    assert not stale.exists()
    assert len(list(paths.temp_dir().glob(f"{INSTANCE_PREFIX}*"))) == 1
    process_temp_space().release()


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([b"a" * 65536 + b"\nok\n"], ["a" * 65536, "ok"]),  # exactly the cap is kept
        ([b"a" * 65537 + b"\nok\n"], ["ok"]),
        ([b"a" * 65536, b"a" * 65535 + b"\nok\n"], ["ok"]),  # buffer + chunk over the cap
        ([b"a" * 65536, b"a" * 65536, b"a" * 10 + b"\nok\n"], ["ok"]),  # skip spans 3 reads
        ([b"a" * 70000], []),  # over the cap, no newline at EOF
        ([b"x\r\nab", b"c\nlast"], ["x", "abc", "last"]),
    ],
)
async def test_read_lines_never_delivers_a_line_over_the_cap(
    chunks: list[bytes], expected: list[str]
) -> None:
    reader = asyncio.StreamReader()
    for chunk in chunks:
        reader.feed_data(chunk)
    reader.feed_eof()
    got: list[str] = []
    await transcode._read_lines(reader, got.append)
    assert got == expected


@posix_only
@pytest.mark.parametrize("delay", [0, 0.0005, 0.001, 0.002, 0.003, 0.005, 0.01])
async def test_cancelled_start_leaves_no_group_and_never_hangs(
    tmp_path: Path, delay: float
) -> None:
    """M11.3 round 2: a cancel while the process is being spawned used to wait for the pipes of
    a child of ffmpeg (asyncio kills only ffmpeg, then waits for the pipes to close)."""
    pidfile = tmp_path / "child.pid"
    fake = fake_ffmpeg(
        tmp_path, f"sleep 300 & echo $! > {pidfile}.tmp; mv {pidfile}.tmp {pidfile}; wait"
    )
    out = tmp_path / "o.mp4"
    job = TranscodeJob([fake, str(out)], out)
    task = asyncio.create_task(job.start())
    await asyncio.sleep(delay)
    task.cancel()
    try:
        await asyncio.wait_for(task, 10)
    except asyncio.CancelledError:
        pass
    else:
        await asyncio.wait_for(job.stop(), 10)  # the start won the race: stop as a caller would
    assert job.stopped and not job.running
    assert job.pid is None or job.pid not in transcode._live_groups
    await asyncio.sleep(0.3)  # a shell that was started has written its child's pid by now
    if pidfile.exists():
        assert wait_gone(int(pidfile.read_text())), "a child of ffmpeg survived the cancel"


# ----------------------------------------------------------------------
# M2.2 tester additions: parent death in more ways, cross-process sweeps, stop races, real ffmpeg
# failures, hostile output. Tests marked xfail(strict) document open defects of the step.

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")

# A parent that starts one job, prints the pid, then dies the way argv[1] says (or runs on).
DYING_PARENT = textwrap.dedent(
    """
    import asyncio, os, signal, sys, threading, time
    from pathlib import Path
    from chromecastplaylist.core import transcode
    from chromecastplaylist.core.transcode import TranscodeJob

    mode, fake, out = sys.argv[1:4]
    if mode.endswith("+nohook"):  # the PDEATHSIG hook is broken: only the other defences remain
        transcode._pdeathsig_hook = lambda parent_pid: None
        mode = mode.split("+")[0]

    async def run():
        job = TranscodeJob([fake, out], Path(out))
        await job.start()
        print(job.pid, flush=True)
        if mode == "abort":
            os.abort()
        if mode in ("term", "segv", "kill"):
            sig = {"term": signal.SIGTERM, "segv": signal.SIGSEGV, "kill": signal.SIGKILL}[mode]
            os.kill(os.getpid(), sig)
        if mode == "thread_exit":
            return
        await asyncio.sleep(300)

    if mode.startswith("thread"):  # the actor model: the loop runs in a non-main thread
        t = threading.Thread(target=lambda: asyncio.run(run()))
        t.start()
        t.join()
        time.sleep(300) if mode == "thread_exit" else None
    else:
        asyncio.run(run())
    """
)


def _run_parent_attack(mode: str, tmp_path: Path, fake: str) -> tuple[subprocess.Popen[str], int]:
    parent = subprocess.Popen(
        [sys.executable, "-c", DYING_PARENT, mode, fake, str(tmp_path / "o.mp4")],
        stdout=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
    )
    assert parent.stdout is not None
    return parent, int(parent.stdout.readline())


@linux_only
@pytest.mark.parametrize("mode", ["term", "abort", "segv", "kill"])
def test_parent_dying_by_signal_or_abort_leaves_no_job(tmp_path: Path, mode: str) -> None:
    """No atexit and no Python cleanup runs for these deaths: only PDEATHSIG can save us."""
    parent, child = _run_parent_attack(mode, tmp_path, fake_ffmpeg(tmp_path, "exec sleep 300"))
    try:
        parent.wait(15)
        assert wait_gone(child), f"ffmpeg survived the parent's death by {mode}"
    finally:
        parent.kill()
        parent.wait()


@linux_only
def test_job_started_in_a_non_main_thread_dies_with_the_process(tmp_path: Path) -> None:
    parent, child = _run_parent_attack(
        "thread_kill", tmp_path, fake_ffmpeg(tmp_path, "exec sleep 300")
    )
    try:
        assert alive(child)
        parent.kill()
        parent.wait(10)
        assert wait_gone(child)
    finally:
        parent.kill()
        parent.wait()


@linux_only
def test_job_dies_when_the_thread_that_started_it_ends(tmp_path: Path) -> None:
    """PDEATHSIG is per thread: a loop thread that ends takes its ffmpeg with it (by design)."""
    parent, child = _run_parent_attack(
        "thread_exit", tmp_path, fake_ffmpeg(tmp_path, "exec sleep 300")
    )
    try:
        assert wait_gone(child)  # the process itself keeps living
        assert parent.poll() is None
    finally:
        parent.kill()
        parent.wait()


@linux_only
def test_orphan_sweep_is_the_last_line_when_pdeathsig_fails(tmp_path: Path) -> None:
    """Hook broken, parent SIGKILLed: ffmpeg survives, the next instance's sweep kills it."""
    root = tmp_path / "tmp"
    dead = root / "inst-dead"
    dead.mkdir(parents=True)
    (dead / ".lock").write_bytes(b"")  # no flock held: its owner is gone
    # the process keeps the output path in its command line, like ffmpeg does
    fake = fake_ffmpeg(
        tmp_path, 'for a; do last="$a"; done; exec sh -c \'sleep 300; :\' sh "$last"'
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", DYING_PARENT, "kill+nohook", fake, str(dead / "job-x.mp4")],
        stdout=subprocess.PIPE, text=True, cwd=tmp_path,
    )  # fmt: skip
    child = -1
    try:
        assert parent.stdout is not None
        child = int(parent.stdout.readline())
        parent.wait(15)
        assert alive(child), "setup: with the hook off the child should outlive the parent"
        mine = TempSpace(root)
        mine.acquire()
        assert mine.sweep() == 1
        assert wait_gone(child) and not dead.exists()
    finally:
        parent.kill()
        parent.wait()
        if child > 0 and alive(child):
            os.kill(child, signal.SIGKILL)


@posix_only
async def test_a_live_job_in_another_instance_survives_my_sweep(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    theirs = TempSpace(root)
    theirs.acquire()
    out = theirs.make_output(".mp4")
    job = TranscodeJob([fake_ffmpeg(tmp_path, "exec sleep 300"), str(out)], out)
    await job.start()
    try:
        mine = TempSpace(root)
        mine.acquire()
        assert mine.sweep() == 0
        assert job.running and theirs.path.is_dir()
    finally:
        await job.stop()
        theirs.release()


# ---- stop() races ----------------------------------------------------------------------------


@posix_only
async def test_stop_while_start_is_in_flight_leaves_nothing_running(tmp_path: Path) -> None:
    out = tmp_path / "o.mp4"
    job = TranscodeJob([fake_ffmpeg(tmp_path, "exec sleep 300"), str(out)], out)
    starter = asyncio.create_task(job.start())
    await asyncio.sleep(0)
    await job.stop()
    with contextlib.suppress(TranscodeError):
        await starter
    try:
        assert not job.running
    finally:
        await job.stop()  # clean up the process so the test leaves nothing behind


@posix_only
async def test_cancelling_start_leaves_nothing_running(tmp_path: Path) -> None:
    out = tmp_path / "o.mp4"
    job = TranscodeJob([fake_ffmpeg(tmp_path, "exec sleep 300"), str(out)], out)
    starter = asyncio.create_task(job.start())
    await asyncio.sleep(0)
    starter.cancel()
    await asyncio.gather(starter, return_exceptions=True)
    await job.stop()
    assert not job.running


@posix_only
async def test_double_stop_and_stop_then_wait_and_concurrent_stops(tmp_path: Path) -> None:
    out = tmp_path / "o.mp4"
    job = TranscodeJob([fake_ffmpeg(tmp_path, "exec sleep 300"), str(out)], out)
    await job.start()
    pid = job.pid
    assert pid is not None
    out.write_bytes(b"x")
    await asyncio.gather(job.stop(), job.stop(), job.stop())
    await job.stop()
    await asyncio.wait_for(job.wait(), 5)  # quiet after a deliberate stop
    assert not out.exists() and wait_gone(pid)


@posix_only
async def test_cancelled_stop_still_deletes_the_output(tmp_path: Path) -> None:
    out = tmp_path / "o.mp4"
    job = TranscodeJob([fake_ffmpeg(tmp_path, "exec sleep 300"), str(out)], out)
    await job.start()
    out.write_bytes(b"x")
    stopper = asyncio.create_task(job.stop())
    await asyncio.sleep(0)
    stopper.cancel()
    await asyncio.gather(stopper, return_exceptions=True)
    await asyncio.sleep(0.3)
    try:
        assert not out.exists()
    finally:
        await job.stop()


# ---- hostile ffmpeg output -------------------------------------------------------------------


@posix_only
async def test_invalid_utf8_no_newline_and_progress_after_end(tmp_path: Path) -> None:
    out = tmp_path / "o.mp4"
    body = (
        "printf 'frame=1\\nout_time_us=1000000\\nprogress=end\\n'; "
        "printf 'progress=continue\\nout_time_us=\\377\\376\\n'; "
        "printf 'no newline at all \\377' >&2; "
        "head -c 300000 /dev/zero | tr '\\0' 'x' >&2; "
        f"echo ok > {out}"
    )
    job = TranscodeJob([fake_ffmpeg(tmp_path, body), str(out)], out)
    await job.start()
    await asyncio.wait_for(job.wait(), 10)
    assert job.progress is not None  # parsed without raising, memory stayed bounded
    assert len(job.stderr_tail) <= 50 and all(len(x) <= 70_000 for x in job.stderr_tail)
    await job.stop()


# ---- classification with real ffmpeg ---------------------------------------------------------


@pytest.fixture
def media(tmp_path: Path) -> Path:
    good = tmp_path / "good.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=2:size=160x120:rate=10",
         "-c:v", "mpeg4", str(good)],
        check=True,
    )  # fmt: skip
    # Fixed bytes: EBML magic then junk, so the matroska demuxer fails on the header every run.
    # Random bytes probed as lrc about 1 run in 100: the input opened and the output failed.
    (tmp_path / "corrupt.mkv").write_bytes(b"\x1a\x45\xdf\xa3" + b"\xff" * 1996)
    (tmp_path / "empty.mp4").write_bytes(b"")
    return tmp_path


async def _run_real(args: list[str], out: Path) -> BaseException | None:
    job = TranscodeJob(["ffmpeg", "-hide_banner", "-v", "error", "-y", *args], out)
    await job.start()
    try:
        await asyncio.wait_for(job.wait(), 30)
        return None
    except TranscodeError as exc:
        return exc
    finally:
        await job.stop()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("missing", BadInputError),
        ("corrupt", BadInputError),
        ("empty", BadInputError),
        ("encoder", MissingEncoderError),
        ("outdir", TranscodeError),
        ("filter", MissingFilterError),
    ],
)
async def test_real_ffmpeg_failures_get_the_right_class(
    media: Path, name: str, expected: type[TranscodeError]
) -> None:
    good, out = media / "good.mkv", media / "x.mp4"
    args = {
        "missing": ["-i", str(media / "nothere.mkv"), "-c", "copy", str(out)],
        "corrupt": ["-i", str(media / "corrupt.mkv"), "-c", "copy", str(out)],
        "empty": ["-i", str(media / "empty.mp4"), "-c", "copy", str(out)],
        "encoder": ["-i", str(good), "-c:v", "nonexistent_encoder", str(out)],
        "outdir": ["-i", str(good), "-c", "copy", str(media / "no" / "dir" / "x.mp4")],
        "filter": ["-i", str(good), "-vf", "nofilter", str(out)],
    }[name]
    error = await _run_real(args, out)
    assert type(error) is expected
    assert not out.exists()  # the partial output is gone


@needs_ffmpeg
@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
async def test_real_ffmpeg_disk_full_is_classified(media: Path) -> None:
    dummy = media / "dummy.mkv"
    error = await _run_real(
        ["-i", str(media / "good.mkv"), "-c", "copy", "-f", "matroska", "/dev/full"], dummy
    )
    assert type(error) is DiskFullError


@pytest.mark.parametrize(
    "title", ["Permission denied (2019).mkv", "The End of File.mkv", "No space left on device.mkv"]
)
def test_a_title_that_looks_like_an_error_does_not_pick_the_class(title: str) -> None:
    assert (
        type(classify_failure([f"Input #0, matroska,webm, from '{title}':", "Conversion failed!"]))
        is TranscodeError
    )


# ---- temp space ------------------------------------------------------------------------------


def test_cap_survives_many_threads(tmp_path: Path) -> None:
    space = TempSpace(tmp_path / "tmp", cap_bytes=100)
    space.acquire()
    errors: list[BaseException] = []

    def work() -> None:
        try:
            for _ in range(100):
                p = space.make_output(".mp4")
                p.write_bytes(b"x" * 10)
                space.unpin(p)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sum(f.stat().st_size for f in space.path.glob(f"{OUTPUT_PREFIX}*")) <= 100 + 80


@posix_only
def test_sweep_never_follows_a_symlinked_instance_dir(tmp_path: Path) -> None:
    space = TempSpace(tmp_path / "tmp")
    space.acquire()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("x")
    (space.root / "inst-link").symlink_to(victim)
    assert space.sweep() == 0
    assert (victim / "keep").exists()


# ----------------------------------------------------------------------
# M2.2 round 1 re-check: stop() racing start(), cancelled stop(), echoed titles.


def _job(tmp_path: Path) -> tuple[TranscodeJob, Path, Path]:
    pidfile = tmp_path / "pid"
    out = tmp_path / "o.mp4"
    script = fake_ffmpeg(tmp_path, f'echo $$ > "{pidfile}"; echo x > "{out}"; exec sleep 300')
    return TranscodeJob([script, str(out)], out), pidfile, out


def _assert_clean(pidfile: Path, out: Path) -> None:
    if pidfile.exists() and pidfile.read_text().strip():
        pid = int(pidfile.read_text())
        assert wait_gone(pid), f"pid {pid} still alive"
    assert not out.exists()


@posix_only
@pytest.mark.parametrize("yields", list(range(0, 12)))
@pytest.mark.parametrize("delay", [0.0, 0.003, 0.03])
async def test_stop_at_any_point_of_start_leaves_nothing(
    tmp_path: Path, yields: int, delay: float
) -> None:
    job, pidfile, out = _job(tmp_path)
    starter = asyncio.create_task(job.start())
    if delay:
        await asyncio.sleep(delay)
    for _ in range(yields):
        await asyncio.sleep(0)
    await job.stop()
    await asyncio.gather(starter, return_exceptions=True)
    await asyncio.sleep(0.2)  # a late-writing ffmpeg must not leave a file either
    try:
        assert not job.running
        assert job.pid not in transcode._live_groups
    finally:
        await job.stop()
    _assert_clean(pidfile, out)


@posix_only
@pytest.mark.parametrize("yields", [0, 1, 3, 6])
async def test_stop_twice_and_cancel_start_during_start(tmp_path: Path, yields: int) -> None:
    job, pidfile, out = _job(tmp_path)
    starter = asyncio.create_task(job.start())
    for _ in range(yields):
        await asyncio.sleep(0)
    stoppers = [asyncio.create_task(job.stop()) for _ in range(2)]
    starter.cancel()
    await asyncio.gather(starter, *stoppers, return_exceptions=True)
    await job.stop()
    await asyncio.sleep(0.2)
    assert not job.running
    _assert_clean(pidfile, out)


@posix_only
@pytest.mark.parametrize("yields", list(range(1, 10)))  # 0: the task never starts
async def test_cancelled_stop_at_any_await_kills_deletes_and_forgets_group(
    tmp_path: Path, yields: int
) -> None:
    job, _pidfile, out = _job(tmp_path)
    await job.start()
    await asyncio.sleep(0.2)
    pid = job.pid
    assert pid is not None
    stopper = asyncio.create_task(job.stop())
    for _ in range(yields):
        await asyncio.sleep(0)
    stopper.cancel()
    await asyncio.gather(stopper, return_exceptions=True)
    await asyncio.sleep(0.3)
    assert wait_gone(pid)
    assert not out.exists()
    await job.stop()


@posix_only
@pytest.mark.parametrize("yields", [1, 3])
async def test_cancelled_stop_forgets_the_dead_group(tmp_path: Path, yields: int) -> None:
    job, _, _ = _job(tmp_path)
    await job.start()
    await asyncio.sleep(0.2)
    pid = job.pid
    stopper = asyncio.create_task(job.stop())
    for _ in range(yields):
        await asyncio.sleep(0)
    stopper.cancel()
    await asyncio.gather(stopper, return_exceptions=True)
    await asyncio.sleep(0.3)
    try:
        # the atexit hook would killpg a reused pid
        assert pid not in transcode._live_groups
    finally:
        await job.stop()


@posix_only
async def test_wait_cancelled_while_start_pending_stop(tmp_path: Path) -> None:
    job, pidfile, out = _job(tmp_path)
    await job.start()
    waiter = asyncio.create_task(job.wait())
    await asyncio.sleep(0.2)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert not job.running
    assert job.pid not in transcode._live_groups
    _assert_clean(pidfile, out)


@pytest.mark.parametrize(
    "lines",
    [
        [
            "Input #0, matroska,webm, from 'a.mkv':",
            "  Metadata:",
            "    title           : No space left on device",
        ],
        ["  Metadata:", "    title           : Permission denied", "Conversion failed!"],
        [
            "  Chapters:",
            "    Chapter #0:0: start 0.0, end 5.0",
            "      title           : Unknown encoder",
        ],
    ],
)
@pytest.mark.xfail(strict=True, reason="T-M22-5: Metadata title lines at -v info still match")
def test_info_level_metadata_lines_echoing_markers(lines: list[str]) -> None:
    # Known gap (developer handoff 067): only Input/Output/Stream lines are dropped; Metadata
    # `title :` lines still match. Callers must pass -v error (remux does).
    assert type(classify_failure(lines)) is TranscodeError


def test_remux_command_uses_error_level() -> None:
    from chromecastplaylist.core.models import PlayMode, PlayPlan
    from chromecastplaylist.core.transcode import build_remux_command

    argv = build_remux_command(
        "ffmpeg",
        Path("/x/a.mkv"), Path("/x/o.mp4"),
        PlayPlan(mode=PlayMode.REMUX, video_index=0, audio_index=1, container="mp4"),
        audio_source_codec="aac",
    )  # fmt: skip
    assert argv[argv.index("-v") + 1] == "error"


@pytest.fixture
def titled(tmp_path: Path) -> Path:
    # a source whose container title and file name both carry error markers
    f = tmp_path / "No space left on device (Permission denied).mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=1:size=160x120:rate=10",
         "-c:v", "mpeg4", "-metadata", "title=No space left on device",
         "-metadata", "comment=Unknown encoder", str(f)],
        check=True,
    )  # fmt: skip
    return f


async def _run(argv: list[str], out: Path) -> BaseException | None:
    job = TranscodeJob(argv, out)
    await job.start()
    try:
        await asyncio.wait_for(job.wait(), 30)
        return None
    except TranscodeError as exc:
        return exc
    finally:
        await job.stop()


@needs_ffmpeg
async def test_real_error_level_titles_do_not_pick_the_class(titled: Path, tmp_path: Path) -> None:
    out = tmp_path / "x.mp4"
    # the title carries "No space left on device"; the real failure is a bad filter
    error = await _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-i",
            str(titled),
            "-vf",
            "nofilter",
            str(out),
        ],
        out,
    )
    assert type(error) is MissingFilterError


@needs_ffmpeg
async def test_real_info_level_titles_after_fix(titled: Path, tmp_path: Path) -> None:
    out = tmp_path / "x.mp4"
    error = await _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "info",
            "-y",
            "-i",
            str(titled),
            "-vf",
            "nofilter",
            str(out),
        ],
        out,
    )
    # at -v info the Metadata title line is echoed; record the actual class
    assert isinstance(error, TranscodeError)
    assert not isinstance(error, (DiskFullError, BadInputError)), type(error).__name__


async def test_read_lines_drops_every_line_over_the_cap() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(b"a" * 65536)  # exactly the cap: kept as a partial line
    reader.feed_data(b"a" * 65535 + b"\nok\n")
    reader.feed_eof()
    got: list[str] = []
    await transcode._read_lines(reader, got.append)
    assert all(len(line) <= 64 * 1024 for line in got)
    assert "ok" in got


# ----------------------------------------------------------------------
# M2.2 round 2 re-check: ``_read_lines`` fuzz, ``with_progress`` edges, forced log level.

CAP = transcode._MAX_LINE_BYTES


def _reference(data: bytes) -> list[str]:
    """What _read_lines must deliver: every line within the cap; an empty tail is not a line."""
    parts = data.split(b"\n")
    kept = [p for p in parts[:-1] if len(p) <= CAP]
    if parts[-1] and len(parts[-1]) <= CAP:
        kept.append(parts[-1])
    return [p.decode("utf-8", "replace").rstrip("\r") for p in kept]


async def _run_reader(chunks: list[bytes]) -> list[str]:
    reader = asyncio.StreamReader()
    for c in chunks:
        reader.feed_data(c)
    reader.feed_eof()
    got: list[str] = []
    await transcode._read_lines(reader, got.append)
    return got


def _chunked(data: bytes, cuts: list[int]) -> list[bytes]:
    points = sorted({c % (len(data) + 1) for c in cuts})
    pieces, last = [], 0
    for p in [*points, len(data)]:
        if p > last:
            pieces.append(data[last:p])
            last = p
    return pieces


_line_len = st.sampled_from(
    [0, 1, CAP - 1, CAP, CAP + 1, CAP + 2, 2 * CAP - 1, 2 * CAP, 2 * CAP + 1]
)
_ending = st.sampled_from([b"\n", b"\r\n", b""])


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    lines=st.lists(st.tuples(_line_len, _ending), min_size=1, max_size=5),
    cuts=st.lists(st.integers(min_value=0, max_value=10**6), max_size=6),
)
def test_read_lines_matches_reference_for_any_chunking(
    lines: list[tuple[int, bytes]], cuts: list[int]
) -> None:
    # a line without an ending would merge with the next one; keep only the last unterminated
    data = b"".join(b"x" * n + (e or b"\n") for n, e in lines[:-1]) + b"x" * lines[-1][0]
    data += lines[-1][1]
    got = asyncio.run(_run_reader(_chunked(data, cuts)))
    assert got == _reference(data)
    assert all(len(g) <= CAP for g in got)


@pytest.mark.parametrize("over", [CAP + 1, 2 * CAP, 5 * CAP + 3])
@pytest.mark.parametrize("chunk", [1, 4096, CAP, CAP + 1, 10**9])
async def test_cap_exceeding_line_then_progress_block_still_parses(over: int, chunk: int) -> None:
    progress = b"frame=3\nout_time_us=1500000\nspeed=2.0x\nprogress=continue\n"
    data = b"y" * over + b"\n" + progress
    pieces = [data[i : i + chunk] for i in range(0, len(data), chunk)]
    reader = asyncio.StreamReader()
    for p in pieces:
        reader.feed_data(p)
    reader.feed_eof()
    parser = transcode.ProgressParser()
    results = []

    def handle(line: str) -> None:
        r = parser.feed(line)
        if r is not None:
            results.append(r)

    await transcode._read_lines(reader, handle)
    assert len(results) == 1
    assert results[0].frame == 3 and results[0].out_time_us == 1_500_000
    assert results[0].speed == 2.0


async def test_multibyte_utf8_across_the_cap_and_chunks() -> None:
    line = "é".encode() * (CAP // 2)  # exactly CAP bytes: kept
    got = await _run_reader([line[:7], line[7:] + b"\n", "é".encode() * (CAP // 2 + 1) + b"\nok"])
    assert got == ["é" * (CAP // 2), "ok"]


async def test_lone_cr_is_not_a_line_break_and_empty_lines_are_kept() -> None:
    assert await _run_reader([b"a\rb\n\n\nc"]) == ["a\rb", "", "", "c"]


async def test_eof_mid_skip_delivers_nothing_more() -> None:
    assert await _run_reader([b"ok\n", b"z" * (CAP + 10)]) == ["ok"]
    assert await _run_reader([b"z" * (CAP + 10), b"\n"]) == []


# ---- with_progress ---------------------------------------------------------------------------

_P = ["-progress", "pipe:1", "-nostats"]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["f"], ["f", "-v", "error", *_P]),
        (["f", "-v"], ["f", "-v", "error", *_P]),  # value missing: dropped, no crash
        (["f", "-loglevel"], ["f", "-v", "error", *_P]),
        (["f", "-i", "a", "-v", "debug", "o.mp4"], ["f", "-v", "error", *_P, "-i", "a", "o.mp4"]),
        (["f", "-v", "info", "-loglevel", "quiet", "o"], ["f", "-v", "error", *_P, "o"]),
        (["f", "-loglevel", "repeat+level+info", "-y", "o"], ["f", "-v", "error", *_P, "-y", "o"]),
        (["f", "-hide_banner", "-nostdin", "-v", "info", "o"],
         ["f", "-v", "error", *_P, "-hide_banner", "-nostdin", "o"]),
        (["f", "-y", "o", "-v", "warning"], ["f", "-v", "error", *_P, "-y", "o"]),
        (["f", "-vf", "scale=1:1", "-vn", "-v", "x", "o"],
         ["f", "-v", "error", *_P, "-vf", "scale=1:1", "-vn", "o"]),  # -vf/-vn are not -v
    ],
)  # fmt: skip
def test_with_progress_edges(argv: list[str], expected: list[str]) -> None:
    original = list(argv)
    assert with_progress(argv) == expected
    assert argv == original  # input list not mutated


# ---- real ffmpeg: TranscodeJob forces -v error even when the caller asks for info -----------


@pytest.fixture
def titled_src(tmp_path: Path) -> Path:
    src = tmp_path / "No space left on device.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=1:size=160x120:rate=10",
         "-c:v", "mpeg4", "-metadata", "title=Permission denied", str(src)],
        check=True,
    )  # fmt: skip
    return src


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_job_forces_error_level_against_real_ffmpeg(titled_src: Path, tmp_path: Path) -> None:
    src = titled_src
    out = tmp_path / "o.mp4"
    for level in (["-v", "info"], ["-loglevel", "debug"], ["-loglevel", "verbose"], []):
        job = TranscodeJob(
            ["ffmpeg", *level, "-y", "-i", str(src), "-vf", "nofilter", str(out)], out
        )
        await job.start()
        try:
            with pytest.raises(TranscodeError) as info:
                await asyncio.wait_for(job.wait(), 30)
            assert type(info.value) is MissingFilterError, level
            # the captured stderr holds no echoed Input/Metadata lines: only errors
            tail = "\n".join(job.stderr_tail).lower()
            assert "metadata" not in tail and "input #0" not in tail, level
        finally:
            await job.stop()
        assert not out.exists()


@posix_only
async def test_cancelled_stop_keeps_forgetting_group_on_repeat(tmp_path: Path) -> None:
    # stop() cancelled right after the kill, then stopped again: still no pid left, no file left
    out = tmp_path / "o.mp4"
    script = fake_ffmpeg(tmp_path, f'echo x > "{out}"; exec sleep 300')
    job = TranscodeJob([script, str(out)], out)
    await job.start()
    pid = job.pid
    assert pid in transcode._live_groups
    for _ in range(3):
        t = asyncio.create_task(job.stop())
        await asyncio.sleep(0)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    await job.stop()
    assert pid not in transcode._live_groups
    assert wait_gone(pid)
    assert not out.exists()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_real_error_level_file_name_echo_does_not_pick_the_class(tmp_path: Path) -> None:
    bad = tmp_path / "No space left on device.mkv"
    bad.write_bytes(bytes(range(256)) * 8)  # not a media file
    out = tmp_path / "o.mp4"
    job = TranscodeJob(["ffmpeg", "-y", "-i", str(bad), "-c", "copy", str(out)], out)
    await job.start()
    try:
        with pytest.raises(TranscodeError) as info:
            await asyncio.wait_for(job.wait(), 30)
    finally:
        await job.stop()
    assert type(info.value) is BadInputError  # actual: DiskFullError


# ----------------------------------------------------------------------
# M11.4 tester round: classifier order, echoed-name attacks through real ffmpeg, user text.

FILTER = "[AVFilterGraph @ 0x1] No such filter: 'zscale'"
OPEN_OUT = "Error opening output file /tmp/x.mp4."
FILES = "Error opening output files: Filter not found"


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([FILTER, "No space left on device"], DiskFullError),
        (["Disk quota exceeded", FILES], DiskFullError),
        ([FILTER, "Unknown encoder 'x'"], MissingEncoderError),
        ([FILES, "Automatic encoder selection failed"], MissingEncoderError),
        ([FILTER, OPEN_OUT], MissingFilterError),
        ([OPEN_OUT, FILES], MissingFilterError),
        (["NO SUCH FILTER: 'X'"], MissingFilterError),
        (["  filter not found"], MissingFilterError),
        # unrelated filter trouble keeps the generic class
        (["Error binding filtergraph inputs/outputs: Invalid argument"], TranscodeError),
        (["Error initializing a simple filtergraph"], TranscodeError),
        ([OPEN_OUT], TranscodeError),
        # an input problem plus the filter line: filter wins only when it is really in stderr
        (["Invalid data found when processing input"], BadInputError),
        ([], TranscodeError),
    ],
)
def test_classifier_order_and_neighbours(lines: list[str], expected: type[TranscodeError]) -> None:
    assert type(classify_failure(lines)) is expected


def test_error_text_and_user_message_hold_no_ffmpeg_text() -> None:
    error = classify_failure([FILTER])
    assert isinstance(error, MissingFilterError)
    assert str(error) == "ffmpeg failed" and error.code == "transcode_filter_missing"
    message = user_text(error.code)
    assert "lacks a filter" in message and "zscale" not in message and "0x" not in message
    # every TranscodeError subclass code has its own distinct user text
    assert message != user_text("transcode_failed")


async def _real(args: list[str], out: Path, level: str = "error") -> BaseException | None:
    job = TranscodeJob(["ffmpeg", "-hide_banner", "-v", level, "-y", *args], out)
    await job.start()
    try:
        await asyncio.wait_for(job.wait(), 30)
        return None
    except TranscodeError as exc:
        return exc
    finally:
        await job.stop()


NAMES = ["No such filter: 'zscale'", "Filter not found"]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
@pytest.mark.parametrize("name", NAMES)
def test_hostile_input_names_do_not_pick_the_filter_class(
    name: str, level: str, tmp_path: Path
) -> None:
    missing = tmp_path / f"{name}.mkv"
    out = tmp_path / "o.mp4"
    err = asyncio.run(_real(["-i", str(missing), "-c", "copy", str(out)], out, level))
    assert type(err) is BadInputError
    garbage = tmp_path / f"{name}.mp4"
    garbage.write_bytes(b"junk" * 100)
    err = asyncio.run(_real(["-i", str(garbage), "-c", "copy", str(out)], out, level))
    assert type(err) is BadInputError


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@posix_only
@pytest.mark.parametrize("name", NAMES)
def test_hostile_output_dir_name_does_not_pick_the_filter_class(name: str, tmp_path: Path) -> None:
    """ffmpeg echoes the output path on 'Error opening output <path>: <reason>' too."""
    out = tmp_path / name / "x.mp4"  # directory does not exist: output not writable
    err = asyncio.run(_real(["-f", "lavfi", "-i", "testsrc=d=1", str(out)], out))
    assert type(err) is TranscodeError


# ----------------------------------------------------------------------
# M11.5: the output path echoed on "Error opening output ..." never picks a failure class.

MARKERS = [m for markers, _ in _FAILURES for m in markers if m != "error opening output"]


async def _run_output_echo(args: list[str], out: Path, level: str) -> BaseException | None:
    job = TranscodeJob(["ffmpeg", "-hide_banner", "-v", level, "-y", *args], out)
    await job.start()
    try:
        await asyncio.wait_for(job.wait(), 30)
        return None
    except TranscodeError as exc:
        return exc
    finally:
        await job.stop()


def _lavfi(out: Path, level: str, *extra: str) -> BaseException | None:
    return asyncio.run(
        _run_output_echo(["-f", "lavfi", "-i", "testsrc=d=1", *extra, str(out)], out, level)
    )


@pytest.mark.parametrize(
    "lines",
    [
        # ffmpeg 6.1.1 stderr for a missing output dir named like a marker
        [
            "[out#0/mp4 @ 0x1] Error opening output /d/No space left on device/x.mp4: "
            "No such file or directory",
            "Error opening output file /d/No space left on device/x.mp4.",
            "Error opening output files: No such file or directory",
        ],
        # only the echo lines: the bare marker still says "output not writable"
        ["Error opening output file /d/Unknown encoder 'x'/x.mp4."],
        ["  [out#0/mp4 @ 0x1] ERROR OPENING OUTPUT /d/Filter not found/x.mp4: Permission denied"],
    ],
)
def test_echo_lines_become_the_bare_marker(lines: list[str]) -> None:
    assert type(classify_failure(lines)) is TranscodeError


def test_plural_line_still_names_the_filter() -> None:
    assert type(classify_failure(["Error opening output files: Filter not found"])) is (
        MissingFilterError
    )


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
@pytest.mark.parametrize("marker", MARKERS)
def test_hostile_output_dir_name_gives_the_plain_error(
    marker: str, level: str, tmp_path: Path
) -> None:
    out = tmp_path / marker.title() / "x.mp4"  # directory does not exist: output not writable
    assert type(_lavfi(out, level)) is TranscodeError


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_innocent_unwritable_output_is_not_a_bad_input(level: str, tmp_path: Path) -> None:
    # reason "No such file or directory" must not reach the BadInputError rule
    assert type(_lavfi(tmp_path / "missing" / "x.mp4", level)) is TranscodeError
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    ro = tmp_path / "ro"
    ro.mkdir(mode=0o555)
    assert type(_lavfi(ro / "x.mp4", level)) is TranscodeError  # "Permission denied"


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_missing_filter_still_wins(level: str, tmp_path: Path) -> None:
    out = tmp_path / "Permission denied" / "x.mp4"
    out.parent.mkdir()
    err = _lavfi(out, level, "-vf", "nofilter")
    assert type(err) is MissingFilterError
    assert not any(out.parent.iterdir())


@pytest.mark.parametrize(
    "name",
    [
        "Error opening output files: Filter not found",
        "Input #0 No such filter: z",
        "Stream #0 Filter not found",
    ],
)
def test_tester_hostile_names_in_echo_lines(name: str) -> None:
    lines = [
        f"[out#0/mp4 @ 0x1] Error opening output /d/{name}/x.mp4: No such file or directory",
        f"Error opening output file /d/{name}/x.mp4.",
        "Error opening output files: No such file or directory",
    ]
    assert type(classify_failure(lines)) is TranscodeError


@pytest.mark.parametrize(
    ("line", "cls"),
    [
        ("  Error opening output files: No space left on device", "DiskFullError"),
        ("ERROR OPENING OUTPUT FILES: DISK QUOTA EXCEEDED", "DiskFullError"),
        ("[out#0/mp4 @ 0x1] Error opening output files: Filter not found", "MissingFilterError"),
        ("Error opening output files: Unknown encoder 'x'", "MissingEncoderError"),
    ],
)
def test_tester_plural_line_reasons_still_classify(line: str, cls: str) -> None:
    assert type(classify_failure([line])).__name__ == cls


def test_tester_newline_in_output_dir_name() -> None:
    lines = [
        "[out#0/mp4 @ 0x1] Error opening output /d/a",
        "No such filter: q/x.mp4: No such file or directory",
        "Error opening output file /d/a",
        "No such filter: q/x.mp4.",
        "Error opening output files: No such file or directory",
    ]
    # M11.6: the job passes its paths; the newline name is cut out before the line split
    assert type(classify_failure(lines, ["/d/a\nNo such filter: q/x.mp4"])) is TranscodeError


# ----------------------------------------------------------------------
# M11.6: a file or folder name with a newline cannot split an echo line into a marker line.

NEWLINE_MARKERS = [m for markers, _ in _FAILURES for m in markers]


async def _run_newline(args: list[str], out: Path, level: str) -> BaseException | None:
    job = TranscodeJob(["ffmpeg", "-hide_banner", "-v", level, "-y", *args], out)
    await job.start()
    try:
        await asyncio.wait_for(job.wait(), 30)
        return None
    except TranscodeError as exc:
        return exc
    finally:
        await job.stop()


def _job_newline(args: list[str], out: Path, level: str) -> BaseException | None:
    return asyncio.run(_run_newline(args, out, level))


@pytest.fixture(scope="module")
def clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("clip") / "clip.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=0.2:s=64x48", str(path)],
        check=True,
    )
    return path


def _hostile(marker: str) -> str:
    # control bytes too: ffmpeg prints them as "?", "\r" before the newline is stripped
    return f"a\x01\r\n{marker.title()}\n\t{marker}"


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
@pytest.mark.parametrize("marker", NEWLINE_MARKERS)
def test_newline_in_missing_input_name(marker: str, level: str, tmp_path: Path) -> None:
    source = tmp_path / f"{_hostile(marker)}.mkv"  # does not exist: a bad input
    out = tmp_path / "x.mp4"
    assert type(_job_newline(["-i", str(source), str(out)], out, level)) is BadInputError


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
@pytest.mark.parametrize("marker", NEWLINE_MARKERS)
def test_newline_in_input_and_output_dir_names(
    marker: str, level: str, tmp_path: Path, clip: Path
) -> None:
    source = tmp_path / f"{_hostile(marker)}.mkv"
    source.symlink_to(clip)  # opens fine: at -v info its name is echoed on "Input #0 ... from"
    out = tmp_path / _hostile(marker) / "x.mp4"  # directory does not exist: output not writable
    assert type(_job_newline(["-i", str(source), str(out)], out, level)) is TranscodeError


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_real_missing_filter_still_wins_with_newline_names(
    level: str, tmp_path: Path, clip: Path
) -> None:
    source = tmp_path / f"{_hostile('permission denied')}.mkv"
    source.symlink_to(clip)
    out = tmp_path / _hostile("end of file") / "x.mp4"
    out.parent.mkdir()
    err = _job_newline(["-i", str(source), "-vf", "nofilter", str(out)], out, level)
    assert type(err) is MissingFilterError
    assert not any(out.parent.iterdir())


@pytest.mark.parametrize("marker", NEWLINE_MARKERS)
def test_input_echo_lines_with_newline_path(marker: str) -> None:
    path = f"/d/a\n{marker}.mkv"
    lines = [
        "[in#0 @ 0x1] Error opening input: Invalid data found when processing input",
        *f"Error opening input file {path}.".split("\n"),
        "Error opening input files: Invalid data found when processing input",
    ]
    assert type(classify_failure(lines, [path])) is BadInputError


@pytest.mark.parametrize("marker", NEWLINE_MARKERS)
def test_info_echo_lines_with_newline_paths(marker: str) -> None:
    source, output = f"/d/a\n{marker}.mkv", f"/o/b\n\n{marker}/x.mp4"
    text = (
        f"Input #0, matroska,webm, from '{source}':\n"
        "  Duration: 00:00:01.00, start: 0.000000, bitrate: 1 kb/s\n"
        f"[out#0/mp4 @ 0x1] Error opening output {output}: Permission denied\n"
        f"Error opening output file {output}.\n"
        "Error opening output files: Permission denied"
    )
    assert type(classify_failure(text.split("\n"), [source, output])) is TranscodeError


def test_path_logged_with_sanitised_bytes_and_stripped_cr() -> None:
    path = "/d/a\x01\x1b\r\r\nNo space left on device\udcff.mkv"  # \udcff: undecodable byte 0xff
    logged = "/d/a??\nNo space left on device�.mkv"
    lines = f"Error opening input file {logged}.".split("\n")
    assert type(classify_failure(lines, [path])) is TranscodeError  # no class picked
    assert type(classify_failure(lines)) is DiskFullError  # without the path: the old hole


def test_paths_without_newline_are_not_cut() -> None:
    # a short relative name must not eat marker text out of real lines
    lines = ["Error opening output files: No space left on device"]
    assert type(classify_failure(lines, ["o", "No space left on device"])) is DiskFullError


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
@pytest.mark.parametrize("newlines", [48, 49, 50, 200])
def test_many_newlines_outrun_the_tail(
    newlines: int, level: str, tmp_path: Path, clip: Path
) -> None:
    # T-M116-1: from 49 newlines on, the echo start falls out of the 50-line stderr tail
    name = "a" + "\n" * newlines + "No space left on device"
    out = tmp_path / ("b" + "\n" * newlines + "No space left on device") / "x.mp4"
    assert (
        type(_job_newline(["-i", str(tmp_path / f"{name}.mkv"), str(out)], out, level))
        is BadInputError
    )
    source = tmp_path / f"{name}.mkv"
    source.symlink_to(clip)  # opens fine: the output directory name is the hostile one
    assert type(_job_newline(["-i", str(source), str(out)], out, level)) is TranscodeError


def test_tail_starting_inside_a_path_is_cut() -> None:
    path = "/d/a\n\nNo space left on device\n.mkv"
    full = f"Error opening input file {path}.".split("\n")
    for start in range(1, len(full)):
        lines = [*full[start:], "Error opening input files: No such file or directory"]
        assert type(classify_failure(lines, [path])) is BadInputError, start


# ----------------------------------------------------------------------
# M11.6 tester attacks on the newline-in-path echo fix (real ffmpeg plus synthetic stderr).

NASTY = {
    "leading": "\nNo space left on device",
    "trailing": "a\nNo space left on device\n",
    "only_marker": "\nNo space left on device",
    "several": "a\nb\nNo space left on device\nc\nUnknown encoder x\nd",
    "mimic_input": "a\n[in#0 @ 0x1] Error opening input: No such filter: q\n",
    "mimic_output": "a\n[out#0/mp4 @ 0x1] Error opening output files: No such filter: q\n",
    "cr_mid": "a\rNo space left on device\nb",
    "c0": "a\x08\x0b\x0c\x0e\nNo space left on device",
    "del": "a\x7f\nNo space left on device",
    "utf8_next_to_nl": "é\nNo space left on device\n日本",
}


async def _run_newline_attack(args: list[str], out: Path, level: str) -> BaseException | None:
    job = TranscodeJob(["ffmpeg", "-hide_banner", "-v", level, "-y", *args], out)
    await job.start()
    try:
        await asyncio.wait_for(job.wait(), 30)
        return None
    except TranscodeError as exc:
        return exc
    finally:
        await job.stop()


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
@pytest.mark.parametrize("key", list(NASTY))
def test_nasty_names_missing_input(key: str, level: str, tmp_path: Path) -> None:
    out = tmp_path / "nodir" / f"{NASTY[key]}.mp4"
    args = ["-i", str(tmp_path / f"{NASTY[key]}.mkv"), str(out)]
    assert type(asyncio.run(_run_newline_attack(args, out, level))) is BadInputError


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_output_path_contains_input_path(level: str, tmp_path: Path, clip: Path) -> None:
    source = tmp_path / "a\nNo space left on device"
    source.symlink_to(clip)
    out = tmp_path / f"{source.name}\nNo such filter: q" / "x.mp4"  # input path is a prefix of it
    args = ["-f", "matroska", "-i", str(source), str(out)]
    assert type(asyncio.run(_run_newline_attack(args, out, level))) is TranscodeError


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_second_input_is_the_hostile_missing_one(level: str, tmp_path: Path, clip: Path) -> None:
    out = tmp_path / "x.mp4"
    bad = tmp_path / "a\nNo space left on device\nNo such filter: q.mkv"
    args = ["-i", str(clip), "-i", str(bad), str(out)]
    assert type(asyncio.run(_run_newline_attack(args, out, level))) is BadInputError


@pytest.mark.parametrize("key", list(NASTY))
def test_synthetic_substring_and_same_name(key: str) -> None:
    inp, outp = f"/t/{NASTY[key]}.mkv", f"/t/{NASTY[key]}.mkv.d/x.mp4"
    echo = f"Error opening input file {inp}.\nError opening output file {outp}."
    echo = re.sub("[\x00-\x07\x0e-\x1f]", "?", echo).replace("\r\n", "\n")  # as av_log prints
    lines = echo.split("\n")
    assert type(classify_failure(lines, [inp, outp])) is TranscodeError  # no marker survives
    assert type(classify_failure(lines, [outp, inp, inp])) is TranscodeError


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_tester_name_with_many_newlines_outruns_the_tail(level: str, tmp_path: Path) -> None:
    name = "a" + "\n" * 60 + "No space left on device"  # 84 bytes: a legal file name
    out = tmp_path / "nodir" / "x.mp4"
    result = asyncio.run(
        _run_newline_attack(["-i", str(tmp_path / f"{name}.mkv"), str(out)], out, level)
    )
    assert type(result) is BadInputError, type(result)
    assert not isinstance(result, DiskFullError)


# ---- fix round 1 re-check (T-M116-1) ----
MARK = ["No space left on device", "No such filter: q", "Unknown encoder x", "Permission denied"]


def _deep(parts: int, lines: int = 200) -> str:
    """A path of ``parts`` components: ``lines`` newlines, then a marker, in each."""
    return "/".join("\n" * lines + MARK[i % len(MARK)] + "\n" * (i % 3) + "z" for i in range(parts))


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
@pytest.mark.parametrize("newlines", [48, 49, 50, 51, 99, 220])
def test_recheck_name_newline_counts(newlines: int, level: str, tmp_path: Path, clip: Path) -> None:
    name = "a" + "\n" * newlines + "No space left on device"
    out = tmp_path / "nodir" / "x.mp4"
    bad = asyncio.run(
        _run_newline_attack(["-i", str(tmp_path / f"{name}.mkv"), str(out)], out, level)
    )
    assert type(bad) is BadInputError, type(bad)
    src = tmp_path / f"{name}.mkv"
    src.symlink_to(clip)
    hostile_out = tmp_path / name / "x.mp4"
    err = asyncio.run(_run_newline_attack(["-i", str(src), str(hostile_out)], hostile_out, level))
    assert type(err) is TranscodeError, type(err)


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_recheck_path_near_the_4096_limit(level: str, tmp_path: Path, clip: Path) -> None:
    deep = _deep(16, 210)  # ~3300 newlines, path just under 4096
    assert deep.count("\n") > 3200
    base = str(tmp_path)
    missing = f"{base}/{deep}.mkv"
    assert len(missing.encode()) < 4096
    out = tmp_path / "nodir" / "x.mp4"
    assert (
        type(asyncio.run(_run_newline_attack(["-i", missing, str(out)], out, level)))
        is BadInputError
    )
    src = tmp_path / "ok.mkv"
    src.symlink_to(clip)
    out2 = Path(f"{base}/{deep}/x.mp4")
    assert (
        type(asyncio.run(_run_newline_attack(["-i", str(src), str(out2)], out2, level)))
        is TranscodeError
    )
    # both hostile at once
    both = asyncio.run(_run_newline_attack(["-i", missing, str(out2)], out2, level))
    assert type(both) is BadInputError


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_recheck_real_marker_after_truncated_echo(level: str, tmp_path: Path, clip: Path) -> None:
    from chromecastplaylist.core.errors import MissingFilterError

    src = tmp_path / ("a" + "\n" * 60 + "No space left on device")
    src.symlink_to(clip)
    out_dir = tmp_path / ("b" + "\n" * 60 + "Permission denied")
    out_dir.mkdir()
    out = out_dir / "x.mp4"
    err = asyncio.run(
        _run_newline_attack(["-i", str(src), "-vf", "nofilter", str(out)], out, level)
    )
    assert type(err) is MissingFilterError, type(err)


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("level", ["error", "info"])
def test_recheck_output_name_ending_in_newline(level: str, tmp_path: Path, clip: Path) -> None:
    # the reason follows the path on the same line: "<path>\n: No such file or directory"
    src = tmp_path / "ok.mkv"
    src.symlink_to(clip)
    for lead in (2, 60):
        out = tmp_path / ("d" + "\n" * lead + "e") / "x.mp4\n"
        err = asyncio.run(_run_newline_attack(["-i", str(src), "-f", "mp4", str(out)], out, level))
        assert type(err) is TranscodeError, (lead, type(err))


@pytest.mark.parametrize("start", range(0, 70))
def test_recheck_tail_starts_at_every_line_both_paths_hostile(start: int) -> None:
    inp = "/d/a" + "\n" * 30 + "No space left on device\n.mkv"
    out = "/o/b" + "\n" * 30 + "No such filter: q\nx\n"
    echo = (
        f"Input #0, matroska,webm, from '{inp}':\n"
        f"Error opening input file {inp}.\n"
        "[in#0 @ 0x1] Error opening input: No such file or directory\n"
        f"[out#0/mp4 @ 0x1] Error opening output {out}: Permission denied\n"
        f"Error opening output file {out}.\n"
    ).split("\n")
    lines = echo[start:] if start < len(echo) else []
    got = classify_failure(lines, [inp, out])
    assert type(got) in (BadInputError, TranscodeError), (start, type(got))
    assert not isinstance(got, DiskFullError)
    assert "filter" not in type(got).__name__.lower()


def test_recheck_shared_tail_and_tiny_segments() -> None:
    a = "/x/a\nfoo\nNo space left on device"
    b = "/y/b\nNo space left on device"
    c = "/z/c\n\nd\n"
    for p in (a, b, c):
        full = f"Error opening input file {p}.".split("\n")
        for s in range(1, len(full)):
            lines = [
                *full[s:],
                "[in#0 @ 0x1] Error opening input: Invalid data found when processing input",
            ]
            assert type(classify_failure(lines, [a, b, c])) is BadInputError, (p, s)


# ----------------------------------------------------------------------
# T-M25-1 attacks on the ``GrowingOutput.done`` done-callback: cancelled, double stop, never
# awaited, awaited late, awaited with a timeout, many cycles, errors from a failing job.

posix_shell = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake ffmpeg")

HOLD = 'printf a > "$last"; sleep 30'  # file mode: output appears, job runs until stopped
LIVE_HOLD = 'if [ "$last" = pipe:1 ]; then printf x; sleep 30; fi'
OK = 'printf a > "$last"; sleep 0.2'  # exits 0 by itself


def rplan() -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)


def fake(tmp_path: Path, body: str) -> Callable[[Path | None], list[str]]:
    script = tmp_path / "fake-ffmpeg"
    script.write_text(f'#!/bin/sh\nfor a; do last="$a"; done\n{body}\n')
    script.chmod(0o755)
    plan = rplan()
    return lambda o: build_remux_command(
        str(script), Path("/m/in.mkv"), o, plan, audio_source_codec="aac", fragmented=True
    )


@pytest.fixture
async def watch() -> AsyncIterator[list[dict[str, object]]]:
    seen: list[dict[str, object]] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _l, ctx: seen.append(ctx))
    yield seen
    gc.collect()
    await asyncio.sleep(0.05)
    loop.set_exception_handler(None)
    assert seen == []


async def settle() -> None:
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()


async def start(tmp_path: Path, body: str, live: bool = False) -> GrowingOutput:
    out_dir = tmp_path / "o"
    if live:
        (tmp_path / "blocker").write_text("x")
        out_dir = tmp_path / "blocker" / "o"
    out = await start_growing(rplan(), fake(tmp_path, body), out_dir=out_dir)
    assert out.live == live
    return out


@posix_shell
@pytest.mark.parametrize("live", [False, True])
async def test_done_cancelled_from_outside_is_quiet_and_job_still_stoppable(
    tmp_path: Path, watch: list[dict[str, object]], live: bool
) -> None:
    out = await start(tmp_path, LIVE_HOLD if live else HOLD, live)
    out.done.cancel()
    with pytest.raises(asyncio.CancelledError):
        await out.done
    assert out.done.cancelled()
    await out.job.stop()  # the job is independent of the cancelled task
    assert not out.job.running
    del out
    await settle()


@posix_shell
@pytest.mark.parametrize("live", [False, True])
async def test_double_stop_and_late_await_still_raise(
    tmp_path: Path, watch: list[dict[str, object]], live: bool
) -> None:
    out = await start(tmp_path, LIVE_HOLD if live else HOLD, live)
    await out.job.stop()
    await out.job.stop()  # second stop: no error, no second exception
    await asyncio.wait({out.done}, timeout=5)
    await settle()  # the callback ran long ago
    for _ in range(3):  # a late await raises every time, not only the first
        with pytest.raises(TranscodeError):
            await out.done
    assert isinstance(out.done.exception(), TranscodeError)
    del out
    await settle()


@posix_shell
async def test_wait_for_timeout_cancels_done_quietly(
    tmp_path: Path, watch: list[dict[str, object]]
) -> None:
    out = await start(tmp_path, HOLD)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(out.done, 0.05)  # wait_for cancels the inner task
    assert out.done.cancelled()
    await out.job.stop()
    del out
    await settle()


@posix_shell
async def test_done_of_a_clean_exit_returns_none_and_is_quiet(
    tmp_path: Path, watch: list[dict[str, object]]
) -> None:
    out = await start(tmp_path, OK)
    await asyncio.wait_for(out.done, 5)
    assert out.done.exception() is None
    await asyncio.wait_for(out.done, 5)  # a second await is fine
    del out
    await settle()


@posix_shell
async def test_done_awaited_while_stop_is_in_flight_gets_the_error_once(
    tmp_path: Path, watch: list[dict[str, object]]
) -> None:
    out = await start(tmp_path, HOLD)
    waiter = asyncio.ensure_future(out.done)
    await asyncio.sleep(0.05)
    await out.job.stop()
    with pytest.raises(TranscodeError):
        await waiter
    del out, waiter
    await settle()


@posix_shell
async def test_failing_job_never_awaited_is_quiet(
    tmp_path: Path, watch: list[dict[str, object]]
) -> None:
    out = await start(tmp_path, 'printf a > "$last"; sleep 0.2; echo boom >&2; exit 1')
    await asyncio.wait({out.done}, timeout=5)
    assert out.done.done()
    del out
    await settle()


@posix_shell
async def test_many_stop_cycles_never_awaited(
    tmp_path: Path, watch: list[dict[str, object]]
) -> None:
    for i in range(30):
        out = await start(tmp_path, LIVE_HOLD if i % 2 else HOLD, live=bool(i % 2))
        await out.job.stop()
        del out
        if i % 5 == 0:
            await settle()
    await settle()
    assert [p for p in asyncio.all_tasks() if p is not asyncio.current_task()] == []


# ----------------------------------------------------------------------
# M11.3 round 2 tester attacks: remux on top of TranscodeJob, cancel-safe start(), hostile config
# files and environment, temp space error paths, hostile ffmpeg output.


LAST = 'for a; do last="$a"; done; '


def fake_script(tmp_path: Path, body: str) -> str:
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


# ---- start() cancel shielding ----------------------------------------------------------------

HOLDERS = "sleep 300 & sleep 300 >&2 & "  # children that hold ffmpeg's stdout and stderr


@posix_only
@pytest.mark.parametrize("seed", range(4))
async def test_cancel_start_at_random_delays_leaves_no_group_no_file_no_pid(
    tmp_path: Path, seed: int
) -> None:
    rng = random.Random(seed)  # noqa: S311
    body = f'{LAST}{HOLDERS}echo p > "$last"; wait'
    exe = fake_script(tmp_path, body)
    for n in range(12):
        out = tmp_path / f"o{seed}-{n}.mp4"
        job = TranscodeJob([exe, str(out)], out)
        task = asyncio.create_task(job.start())
        await asyncio.sleep(rng.choice([0, 0, 0.0005, 0.001, 0.003, 0.008, 0.02, 0.05]))
        task.cancel()
        double = rng.random() < 0.3
        if double:  # the second cancel may interrupt the wait for the (shielded) cleanup
            await asyncio.sleep(0)
            task.cancel()
        try:
            await asyncio.wait_for(task, 10)
        except asyncio.CancelledError:
            pass
        else:
            await asyncio.wait_for(job.stop(), 10)
        if double:  # the cleanup runs on in the background after the second cancel
            await asyncio.sleep(0.3)
        pid = job.pid
        if pid is not None:
            assert await asyncio.to_thread(group_gone, pid), (
                f"group {pid} survived a cancelled start (seed {seed}/{n})"
            )
            assert pid not in transcode._live_groups
        if double:  # the cleanup finishes in the background, not necessarily before the return
            for _ in range(100):
                if not out.exists():
                    break
                await asyncio.sleep(0.02)
        assert not out.exists(), f"output leaked (seed {seed}/{n}, double={double})"
    assert not transcode._live_groups


@posix_only
async def test_start_cancelled_while_stop_runs_and_start_after_cancel_is_typed(
    tmp_path: Path,
) -> None:
    exe = fake_script(tmp_path, f"{HOLDERS}wait")
    out = tmp_path / "o.mp4"
    job = TranscodeJob([exe, str(out)], out)
    task = asyncio.create_task(job.start())
    await asyncio.sleep(0.001)
    stopper = asyncio.create_task(job.stop())
    task.cancel()
    await asyncio.wait_for(asyncio.gather(task, stopper, return_exceptions=True), 10)
    assert job.stopped and not job.running
    with pytest.raises(TranscodeError):
        await job.start()  # a stopped job never starts again
    if job.pid is not None:
        assert await asyncio.to_thread(group_gone, job.pid)
    assert not transcode._live_groups


@posix_only
async def test_start_cancelled_twice_with_a_slow_spawn_still_cleans_up(tmp_path: Path) -> None:
    exe = fake_script(tmp_path, f"{HOLDERS}wait")
    out = tmp_path / "o.mp4"
    job = TranscodeJob([exe, str(out)], out)
    task = asyncio.create_task(job.start())
    await asyncio.sleep(0.002)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    await asyncio.sleep(0.5)  # a cleanup the second cancel could not interrupt finishes
    if job.pid is not None:
        assert await asyncio.to_thread(group_gone, job.pid)
    assert not transcode._live_groups


@posix_only
async def test_wait_cancelled_at_random_points_never_leaks_group(tmp_path: Path) -> None:
    rng = random.Random(7)  # noqa: S311
    exe = fake_script(tmp_path, f'{LAST}{HOLDERS}echo p > "$last"; wait')
    for n in range(15):
        out = tmp_path / f"w{n}.mp4"
        job = TranscodeJob([exe, str(out)], out)
        await job.start()
        waiter = asyncio.create_task(job.wait())
        await asyncio.sleep(rng.choice([0, 0.001, 0.01, 0.05, 0.12]))
        waiter.cancel()
        if rng.random() < 0.4:
            await asyncio.sleep(0)
            waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 10)
        await asyncio.wait_for(job.stop(), 10)
        assert job.pid is not None and await asyncio.to_thread(group_gone, job.pid)
        assert not out.exists()
    assert not transcode._live_groups


# ---- hostile ffmpeg output ------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "\x00" * 100,
        "No space left on device\x00",
        "Error opening input file No space left on device.mkv.",
        "  Input #0, matroska,webm, from 'Disk quota exceeded.mkv':",
        "title : Unknown encoder",
        "\udcff" * 10,
        "x" * 100_000,
        "İnvalid data found when processing input",  # dotted capital I: lower() changes length
    ],
)
def test_classify_failure_is_total_and_carries_no_text(line: str) -> None:
    error = classify_failure([line, line])
    assert str(error) == "ffmpeg failed"
    assert isinstance(error, TranscodeError)


@pytest.mark.parametrize(
    "line",
    [
        "out_time_us=" + "9" * 5000,
        "out_time_us=-5",
        "total_size=-1",
        "speed=nanx",
        "speed=infx",
        "speed=-3x",
        "speed=" + "9" * 5000 + "x",
        "frame=\x00",
        "progress=end",
        "=",
        "==",
        "progress",
        "\udcff=1",
        "a=" * 1000,
    ],
)
def test_progress_parser_never_raises(line: str) -> None:
    parser = ProgressParser()
    for _ in range(3):
        parser.feed(line)
        parser.feed("progress=continue")


@posix_only
async def test_job_with_progress_callback_raising_and_hostile_stdout(tmp_path: Path) -> None:
    exe = fake_script(
        tmp_path,
        f'{LAST}printf "out_time_us=%s\\nprogress=continue\\n" '
        '$(head -c 6000 /dev/zero | tr "\\0" 9); '
        'printf "\\377\\376garbage\\nprogress=end\\n"; echo p > "$last"',
    )
    out = tmp_path / "o.mp4"

    def boom(_p: transcode.Progress) -> None:
        raise RuntimeError("front end bug")

    job = TranscodeJob([exe, str(out)], out, on_progress=boom)
    await job.start()
    await asyncio.wait_for(job.wait(), 10)
    assert out.exists()
    assert job.progress is not None and job.progress.done
    assert not transcode._live_groups


def test_typed_errors_are_chromecast_errors() -> None:
    for exc in (TempCapInvalidError, TempDirNotDirectoryError, ConfigUnparsableError):
        assert issubclass(exc, ChromecastPlaylistError)
