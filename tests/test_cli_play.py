# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M4.5: ``play`` (CoreService front end with a key loop) and ``serve`` (the core without Qt),
run with ``FakeCastAdapter``, fake discovery, a fake probe and the real loopback media server."""

import asyncio
import os
import pty
import shutil
import signal
import sys
import termios
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist import cli
from chromecastplaylist.core import errors
from chromecastplaylist.core import probe as probe_module
from chromecastplaylist.core.cast_adapter import (
    CastState,
    ConnectionEvent,
    ConnectionState,
    DiscoveryKind,
    IdleReason,
    LoadRequest,
)
from chromecastplaylist.core.commands import SelectDevice, Stop
from chromecastplaylist.core.errors import (
    CastConnectError,
    FfmpegNotFoundError,
    FfmpegPathMissingError,
)
from chromecastplaylist.core.events import Event, PlanChanged, PlanInfo, PlayerState
from chromecastplaylist.core.ffmpeg import FfmpegTools
from chromecastplaylist.core.models import MediaInfo
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.service import CoreDeps, CoreService
from decision_helpers import media
from fake_cast import FakeCastAdapter, FakeDiscovery, wait_until
from helpers.cli import configure_ffmpeg, fake_ffmpeg_dir
from helpers.cli_play import (  # noqa: F401 - isolated is an autouse fixture
    Rig,
    clips,
    core_threads,
    dev,
    finish,
    isolated,
    on_core,
    play,
    playing,
    run,
)
from helpers.service import MEDIA


def test_one_file_plays_to_the_end(capsys: pytest.CaptureFixture[str], clips: list[Path]) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        finish(adapter)
        return
        yield

    rig = Rig(script)
    code, out, err = run(capsys, rig, *play(clips[0]))
    assert code == 0, err
    assert "Casting to Living room." in out
    assert "File 1 of 1: one" in out
    assert "Mode:      direct" in out
    assert out.index("Playing.") < out.index("Finished.")
    assert "stop" not in rig.names()  # nothing of ours plays any more: no STOP
    assert rig.names()[-1] == "disconnect"
    assert all(s.port is None for s in rig.servers)  # media server stopped
    assert rig.discovery.stopped


def test_files_play_one_after_the_other(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter, 1)
        finish(adapter)
        await playing(adapter, 2)
        finish(adapter)
        return
        yield

    rig = Rig(script)
    code, out, _ = run(capsys, rig, *play(*clips))
    assert code == 0
    assert "File 1 of 2: one" in out and "File 2 of 2: two" in out
    assert out.count("Finished.") == 2
    assert [r.title for r in rig.adapter.loads] == ["one", "two"]


def test_three_files_play_each_exactly_once(
    capsys: pytest.CaptureFixture[str], clips: list[Path], tmp_path: Path
) -> None:
    """M5.4.4: the core advances on a finish; the CLI must not send a second Next."""
    third = tmp_path / "three.mp4"
    third.write_bytes(b"0123456789" * 100)

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        for n in (1, 2, 3):
            await playing(adapter, n)
            finish(adapter)
        return
        yield

    rig = Rig(script)
    code, out, _ = run(capsys, rig, *play(*clips, third))
    assert code == 0
    assert out.count("Finished.") == 3
    assert [r.title for r in rig.adapter.loads] == ["one", "two", "three"]
    for n, title in enumerate(("one", "two", "three"), 1):
        assert out.count(f"File {n} of 3: {title}") == 1


def test_a_bad_file_is_reported_and_the_next_one_plays(
    capsys: pytest.CaptureFixture[str], clips: list[Path], tmp_path: Path
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter, 1)
        finish(adapter)
        return
        yield

    rig = Rig(script)
    code, out, err = run(capsys, rig, *play(tmp_path / "gone.mp4", clips[1]))
    assert "The file was not found. (media_not_found)" in err
    assert str(tmp_path) not in err + out  # no directory in the output
    assert "File 2 of 2: two" in out and "Finished." in out
    assert code == cli.EXIT_BAD_FILE  # the session had a failed file


def test_the_only_file_missing_is_exit_4(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rig = Rig()
    code, _, err = run(capsys, rig, *play(tmp_path / "gone.mp4"))
    assert code == cli.EXIT_BAD_FILE
    assert "media_not_found" in err
    assert "load" not in rig.names()


def test_keys_send_commands_and_q_stops_the_device_before_shutdown(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        yield " "
        await wait_until(lambda: adapter.state is CastState.PAUSED)
        yield "p"
        await wait_until(lambda: adapter.state is CastState.PLAYING)
        yield "\x1b[C"
        await wait_until(lambda: any(c[0] == "seek" for c in adapter.calls))
        yield "j"
        await wait_until(lambda: len([c for c in adapter.calls if c[0] == "seek"]) == 2)
        yield "x"  # not a key: ignored
        yield "q"

    rig = Rig(script)
    code, out, _ = run(capsys, rig, *play(clips[0]))
    assert code == 0
    assert "Paused." in out and "Stopped." in out
    names = rig.names()
    assert names[names.index("load") :] == [
        "load",
        "pause",
        "play",
        "seek",
        "seek",
        "stop",
        "disconnect",
    ]
    seeks = [c[1] for c in rig.adapter.calls if c[0] == "seek"]
    assert seeks[0] == pytest.approx(10.0, abs=1.5)
    assert seeks[1] == pytest.approx(0.0, abs=1.5)  # back from about 10 s, never below 0


def test_next_and_previous_keys(capsys: pytest.CaptureFixture[str], clips: list[Path]) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter, 1)
        yield "n"
        await playing(adapter, 2)
        yield "n"  # at the end: nothing
        yield "b"
        await playing(adapter, 3)
        yield "q"

    rig = Rig(script)
    code, _, _ = run(capsys, rig, *play(*clips))
    assert code == 0
    assert [r.title for r in rig.adapter.loads] == ["one", "two", "one"]


def test_takeover_ends_quietly_without_a_stop(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, adapter.simulate_takeover)
        return
        yield

    rig = Rig(script)
    code, out, _ = run(capsys, rig, *play(*clips))
    assert code == 0
    assert "the receiver app was closed or another app took over" in out
    assert "stop" not in rig.names()  # the receiver is not ours: never stop it
    assert len(rig.adapter.loads) == 1  # no next file on someone else's device


def test_our_app_ending_alone_has_the_same_line(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, adapter.simulate_takeover, None)  # app=null, no foreign app (TV Back)
        return
        yield

    code, out, _ = run(capsys, Rig(script), *play(clips[0]))
    assert code == 0
    assert "receiver app was closed" in out


def test_device_lost_is_exit_7(capsys: pytest.CaptureFixture[str], clips: list[Path]) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, adapter.emit, ConnectionEvent(ConnectionState.DISCONNECTED))
        return
        yield

    rig = Rig(script)
    code, _, err = run(capsys, rig, *play(*clips))
    assert code == cli.EXIT_CAST
    assert "Lost the device" in err and "cast_device_lost" in err
    assert len(rig.adapter.loads) == 1


def test_socket_loss_and_reconnect_are_reported_and_play_goes_on(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, adapter.simulate_socket_loss)
        await asyncio.sleep(0.2)
        on_core(adapter, adapter.simulate_reconnect)
        await wait_until(lambda: any(c[0] == "request_status" for c in adapter.calls))
        await asyncio.sleep(0.2)
        finish(adapter)
        return
        yield

    rig = Rig(script)
    code, out, err = run(capsys, rig, *play(clips[0]))
    assert code == 0, err
    assert "Connection lost; reconnecting." in err
    assert "Reconnected." in err
    assert "Finished." in out
    assert len(rig.adapter.loads) == 1  # never a blind reload


def test_a_stop_on_the_device_ends_the_session(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    def tv_stop(adapter: FakeCastAdapter) -> None:
        adapter.state = CastState.IDLE
        adapter.emit(adapter._media(IdleReason.CANCELLED))

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, tv_stop, adapter)
        return
        yield

    rig = Rig(script)
    code, out, _ = run(capsys, rig, *play(*clips))
    assert code == 0
    assert out.rstrip().endswith("Stopped.")
    assert len(rig.adapter.loads) == 1


def test_a_playback_error_is_exit_7_after_the_last_file(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, adapter.simulate_playback_error)
        return
        yield

    code, _, err = run(capsys, Rig(script), *play(clips[0]))
    assert code == cli.EXIT_CAST
    assert "The device could not play the file. (cast_playback_failed)" in err


def test_a_device_that_never_starts_names_the_port(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    class Silent(FakeCastAdapter):
        async def load(self, request: LoadRequest) -> None:  # the firewall case: no status
            self.calls.append(("load", request.url))
            self.loads.append(request)

    rig = Rig(adapter=Silent())
    started = time.monotonic()
    code, _, err = run(capsys, rig, *play(clips[0], extra=["--load-timeout", "0.5"]))
    assert code == cli.EXIT_CAST
    assert "within 0.5 s" in err and "8010" in err
    assert time.monotonic() - started < 15


def test_connect_failure_is_exit_7_and_nothing_loads(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    rig = Rig(adapter=FakeCastAdapter(connect_error=CastConnectError("192.0.2.10")))
    code, out, err = run(capsys, rig, *play(*clips))
    assert code == cli.EXIT_CAST
    assert "Could not connect to the device. (cast_connect_failed)" in err
    assert "192.0.2.10" not in out + err
    assert "load" not in rig.names()


def test_no_matching_device_is_exit_3(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    rig = Rig(devices=[dev("Kitchen")])
    code, _, err = run(capsys, rig, *play(clips[0], extra=["--timeout", "0.3"]))
    assert code == cli.EXIT_NO_DEVICE
    assert "No device named 'living'" in err
    assert "connect" not in rig.names()


def test_missing_ffmpeg_is_exit_5_before_the_core_starts(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def missing() -> FfmpegTools:
        raise FfmpegNotFoundError("ffmpeg was not found. Install it.", tool="ffmpeg")

    rig = Rig(tools=missing)
    code, _, err = run(capsys, rig, *play(clips[0]))
    assert code == cli.EXIT_NO_FFMPEG
    assert "ffmpeg was not found" in err
    assert not rig.discovery.started


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_ctrl_c_stops_the_device_and_exits_130(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        os.kill(os.getpid(), signal.SIGINT)
        return
        yield

    rig = Rig(script)
    code, _, err = run(capsys, rig, *play(clips[0]))
    assert code == cli.EXIT_INTERRUPTED
    assert "Interrupted" in err
    assert rig.names()[-2:] == ["stop", "disconnect"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_stops_the_device_and_exits_143(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        os.kill(os.getpid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGTERM)  # a second one changes nothing
        await asyncio.sleep(3600)  # the keys stay open: only the signal ends the session
        return
        yield

    before = signal.getsignal(signal.SIGTERM)
    rig = Rig(script)
    code, _, err = run(capsys, rig, *play(clips[0]))
    assert code == cli.EXIT_TERMINATED == 143
    assert "Terminated." in err
    assert rig.names()[-2:] == ["stop", "disconnect"]  # Stop, flush, core shutdown
    assert core_threads() == []
    assert signal.getsignal(signal.SIGTERM) == before  # handler given back


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_while_looking_for_the_device_exits_143(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    rig = Rig()
    threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
    t0 = time.monotonic()
    argv = ["play", str(clips[0]), "--device", "Nowhere", "--timeout", "30"]
    code, _, err = run(capsys, rig, *argv)
    assert code == cli.EXIT_TERMINATED and "Terminated." in err
    assert time.monotonic() - t0 < 10  # not after the 30 s search
    assert core_threads() == []


@pytest.mark.parametrize(
    "argv",
    [
        ["play"],
        ["play", "--device", "A"],
        ["play", "x.mkv"],
        ["play", "x.mkv", "--device", "A", "--load-timeout", "-1"],
        ["serve", "extra"],
    ],
)
def test_bad_usage_exits_2(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == cli.EXIT_USAGE
    capsys.readouterr()


def test_every_core_error_code_has_an_exit_code_and_known_codes_a_text() -> None:
    def all_classes(base: type[errors.ChromecastPlaylistError]) -> set[str]:
        return {base.code}.union(*(all_classes(s) for s in base.__subclasses__()))

    assert set(cli._ERROR_CLASSES) == all_classes(errors.ChromecastPlaylistError)
    assert cli._code_failure("cast_taken_over").exit_code == cli.EXIT_CAST
    assert cli._code_failure("media_not_found").exit_code == cli.EXIT_BAD_FILE
    assert cli._code_failure("plan_not_playable").exit_code == cli.EXIT_NOT_PLAYABLE
    assert cli._code_failure("no_such_code").message == "Something went wrong. (no_such_code)"
    for code in ("cast_taken_over", "cast_device_lost", "cast_playback_failed", "nothing_loaded"):
        assert code in errors.USER_TEXT
    assert "closed" in errors.user_text("cast_taken_over")  # not only "another app" (M4.8.3)


# ---- M4.5.2 serve -------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_serve_runs_the_core_until_a_signal(
    signum: int, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = Rig()

    def kill_when_running() -> None:
        deadline = time.monotonic() + 10
        while not (core_threads() and rig.discovery.started) and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.1)
        os.kill(os.getpid(), signum)

    killer = threading.Thread(target=kill_when_running)
    killer.start()
    code, out, _ = run(capsys, rig, "serve", "--host", "192.0.2.20")
    killer.join()
    assert code == 0
    assert "Press Ctrl-C to stop." in out and out.rstrip().endswith("Stopped.")
    assert rig.discovery.hosts == ["192.0.2.20"]
    assert rig.discovery.stopped
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # handler given back


@pytest.mark.skipif(os.name != "posix", reason="fake tools are shell-free scripts")
async def test_serve_core_finds_ffmpeg_from_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # BF11.2: serve's core uses the default CLI lookup: the setting, then the PATH fallback.
    chosen = fake_ffmpeg_dir(tmp_path / "chosen")
    on_path = fake_ffmpeg_dir(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(on_path.parent))
    configure_ffmpeg(chosen)
    service = cli._core(Rig(tools=cli.Services().tools).services, [], web=True)
    assert (await service._get_tools()).ffmpeg == str(chosen)
    shutil.rmtree(chosen.parent)
    service._tools = None  # what an ffmpeg error does: look up again
    assert (await service._get_tools()).ffmpeg == str(on_path)
    service._tools = None
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    with pytest.raises(FfmpegPathMissingError):
        await service._get_tools()


# ---- CoreService.flush (used by play) -----------------------------------------------------


def test_flush_waits_for_earlier_commands_and_refuses_when_not_running() -> None:
    adapter, discovery = FakeCastAdapter(), FakeDiscovery()
    deps = CoreDeps(
        discovery=lambda: discovery,
        adapter=lambda: adapter,
        server=lambda _d: MediaServer("127.0.0.1", PortRange(38300, 38399), allow_loopback=True),
    )
    service = CoreService(deps)
    assert service.flush(0.1) is False  # not started
    service.start()
    try:
        info = dev()
        discovery.announce(DiscoveryKind.ADDED, info)
        deadline = time.monotonic() + 10
        while not service.snapshot().devices.available and time.monotonic() < deadline:
            time.sleep(0.01)
        service.dispatch(SelectDevice(info.uuid))
        service.dispatch(Stop())
        assert service.flush(5) is True
        assert service.snapshot().state is PlayerState.IDLE  # SelectDevice ran before the flush
    finally:
        service.shutdown()
    assert service.flush(0.1) is False  # after shutdown


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize(
    "order", [("TERM", "INT"), ("INT", "TERM")], ids=["term-then-int", "int-then-term"]
)
def test_sigterm_and_sigint_together_still_stop_the_device_and_exit_cleanly(
    order: tuple[str, str], capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    """Tester break-it (M4.8.4): both signals at once. Exit is 130 or 143, never a traceback; the
    Stop runs, the core ends, no handler is left behind."""

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        for name in order:
            os.kill(os.getpid(), getattr(signal, f"SIG{name}"))
        await asyncio.sleep(3600)
        return
        yield

    rig = Rig(script)
    code, _, err = run(capsys, rig, *play(clips[0]))
    assert code in (cli.EXIT_INTERRUPTED, cli.EXIT_TERMINATED)
    assert "Traceback" not in err
    assert rig.names()[-2:] == ["stop", "disconnect"]
    assert core_threads() == []
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_three_signals_in_a_row_exit_cleanly(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    """Tester break-it (M4.8.4): TERM, INT, TERM. Never a traceback; Stop and shutdown run."""

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGTERM):
            os.kill(os.getpid(), signum)
        await asyncio.sleep(3600)
        return
        yield

    rig = Rig(script)
    code, _, err = run(capsys, rig, *play(clips[0]))
    assert code in (cli.EXIT_INTERRUPTED, cli.EXIT_TERMINATED)
    assert "Traceback" not in err
    assert rig.names()[-2:] == ["stop", "disconnect"]
    assert core_threads() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_during_the_final_stop_still_ends_cleanly(
    signum: int, capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    """Tester break-it (M4.8.4): the signal arrives while the Stop of the cleanup runs (after q)."""

    class KillOnStop(FakeCastAdapter):
        async def stop(self) -> None:
            os.kill(os.getpid(), signum)
            await super().stop()

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        yield "q"

    rig = Rig(script, adapter=KillOnStop())
    code, _, err = run(capsys, rig, *play(clips[0]))
    assert code in (0, cli.EXIT_INTERRUPTED, cli.EXIT_TERMINATED)
    assert "Traceback" not in err
    assert rig.names()[-2:] == ["stop", "disconnect"]
    assert core_threads() == []
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.default_int_handler)


# ============================================================================================
# From test_cli_play_m54_tester.py
# M5.4.4 tester: ``play`` with bad files in every position, and a key pressed at a finish.
# Tests only; reuses the rig of ``test_cli_play``.
# ============================================================================================


@pytest.fixture
def good(tmp_path: Path) -> list[Path]:
    paths = []
    for name in ("one.mp4", "two.mp4", "three.mp4"):
        path = tmp_path / name
        path.write_bytes(b"0123456789" * 100)
        paths.append(path)
    return paths


@pytest.mark.parametrize("position", [0, 1, 2])
def test_a_bad_file_in_any_position_skips_only_that_file(
    capsys: pytest.CaptureFixture[str], good: list[Path], tmp_path: Path, position: int
) -> None:
    files = list(good[:2])
    files.insert(position, tmp_path / "gone.mp4")

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        for n in (1, 2):
            await playing(adapter, n)
            finish(adapter)
        return
        yield

    rig = Rig(script)
    code, out, err = run(capsys, rig, *play(*files))
    assert [r.title for r in rig.adapter.loads] == ["one", "two"]  # each good file exactly once
    assert out.count("Finished.") == 2
    assert err.count("media_not_found") == 1
    assert code == cli.EXIT_BAD_FILE


def test_every_file_bad_ends_with_the_last_error_code(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rig = Rig(None)
    code, _out, err = run(capsys, rig, *play(tmp_path / "a.mp4", tmp_path / "b.mp4"))
    assert rig.adapter.loads == []
    assert err.count("media_not_found") == 2
    assert code == cli.EXIT_BAD_FILE


def test_next_key_at_a_finish_never_plays_a_file_twice(
    capsys: pytest.CaptureFixture[str], good: list[Path]
) -> None:
    """``n`` pressed together with the end of file 1. A skip of file 2 is the user's own Next
    (accepted); a repeat of any file, an error, or a hang is not."""

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter, 1)
        finish(adapter)
        yield "n"
        await playing(adapter, 2)
        # whatever is playing now ends; any further item ends too
        for n in (2, 3):
            await playing(adapter, n)
            finish(adapter)

    rig = Rig(script)
    code, _out, err = run(capsys, rig, *play(*good))
    titles = [r.title for r in rig.adapter.loads]
    assert len(titles) == len(set(titles)), titles
    assert titles[0] == "one" and not err
    assert code == 0


# ============================================================================================
# From test_cli_play_tester.py
# M4.5 tester break-it tests: keys in odd states, signals at every phase, failing files,
# device loss, ``CoreService.flush`` edges, a real pty for the key loop.
# ============================================================================================


# ``isolated`` (autouse) and ``clips`` come from helpers.cli_play, imported above

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals / pty")


class Silent(FakeCastAdapter):
    """A device that accepts LOAD and never reports a status (the load never leaves LOADING)."""

    async def load(self, request: LoadRequest) -> None:
        self.calls.append(("load", request.url))
        self.loads.append(request)


def slow_probe(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    async def probe(path: Path, **_: Any) -> MediaInfo:
        await asyncio.sleep(seconds)
        if not path.is_file():  # noqa: ASYNC240
            from chromecastplaylist.core.errors import MediaNotFoundError

            raise MediaNotFoundError("missing")
        return replace(media("mp4"), path=path)

    monkeypatch.setattr("chromecastplaylist.core.service.probe", probe)


def kill_after(delay: float, signum: int = signal.SIGINT) -> threading.Thread:
    thread = threading.Thread(target=lambda: (time.sleep(delay), os.kill(os.getpid(), signum)))
    thread.start()
    return thread


# ---- keys in odd states -------------------------------------------------------------------


def test_keys_during_the_probe_do_not_load_or_end_the_session(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_probe(monkeypatch, 0.8)

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        for key in (" ", "\x1b[C", "\x1b[D", "p", "b"):  # nothing is loaded yet
            yield key
        await playing(adapter)
        assert not [c for c in adapter.calls if c[0] in ("pause", "play", "seek")]
        yield "q"

    rig = Rig(script)
    code, out, err = run(capsys, rig, *play(clips[0]))
    assert code == 0, err
    assert len(rig.adapter.loads) == 1
    assert "Stopped." in out


def test_next_during_the_probe_of_a_two_file_list_still_ends_cleanly(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_probe(monkeypatch, 0.5)

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        yield "n"
        yield "n"
        await wait_until(lambda: len(adapter.loads) >= 1)
        yield "q"

    code, _, err = run(capsys, Rig(script), *play(*clips))
    assert code == 0, err


def test_quit_during_loading_stops_and_exits_0(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await wait_until(lambda: len(adapter.loads) == 1)
        yield "q"

    rig = Rig(script, adapter=Silent())
    started = time.monotonic()
    code, out, _ = run(capsys, rig, *play(clips[0]))
    assert code == 0 and "Stopped." in out
    assert rig.names()[-2:] == ["stop", "disconnect"]
    assert time.monotonic() - started < 10


def test_quit_during_the_probe_leaves_no_load(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_probe(monkeypatch, 3)

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        yield "q"

    rig = Rig(script)
    started = time.monotonic()
    code, _, _ = run(capsys, rig, *play(clips[0]))
    assert code == 0
    assert time.monotonic() - started < 10  # the probe is cancelled, not waited for
    assert not rig.adapter.loads


def test_seek_with_nothing_loaded_prints_and_continues(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_probe(monkeypatch, 0.5)

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        yield "l"
        await playing(adapter)
        finish(adapter)
        return
        yield

    code, out, err = run(capsys, Rig(script), *play(clips[0]))
    assert code == 0, err
    assert "Finished." in out


# ---- signals at every phase ---------------------------------------------------------------


@POSIX
def test_ctrl_c_before_the_device_is_found(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    rig = Rig(devices=[])
    killer = kill_after(0.5)
    code, _, err = run(capsys, rig, *play(clips[0], extra=["--timeout", "30"]))
    killer.join()
    assert code == cli.EXIT_INTERRUPTED and "Interrupted" in err
    assert rig.discovery.stopped
    assert "connect" not in rig.names()


@POSIX
def test_ctrl_c_during_the_probe(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_probe(monkeypatch, 5)
    rig = Rig()
    killer = kill_after(0.8)
    started = time.monotonic()
    code, _, _ = run(capsys, rig, *play(clips[0]))
    killer.join()
    assert code == cli.EXIT_INTERRUPTED
    assert time.monotonic() - started < 10
    assert not rig.adapter.loads
    assert all(s.port is None for s in rig.servers)


@POSIX
def test_ctrl_c_while_loading(capsys: pytest.CaptureFixture[str], clips: list[Path]) -> None:
    rig = Rig(adapter=Silent())
    killer = kill_after(1.0)
    code, _, _ = run(capsys, rig, *play(clips[0]))
    killer.join()
    assert code == cli.EXIT_INTERRUPTED
    assert rig.names()[-2:] == ["stop", "disconnect"]
    assert all(s.port is None for s in rig.servers)


@POSIX
def test_ctrl_c_while_reconnecting(capsys: pytest.CaptureFixture[str], clips: list[Path]) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, adapter.simulate_socket_loss)
        await asyncio.sleep(0.3)
        os.kill(os.getpid(), signal.SIGINT)
        return
        yield

    rig = Rig(script)
    started = time.monotonic()
    code, _, err = run(capsys, rig, *play(clips[0]))
    assert code == cli.EXIT_INTERRUPTED, err
    assert time.monotonic() - started < 15
    assert all(s.port is None for s in rig.servers)


@POSIX
def test_ctrl_c_twice_still_exits_130(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGINT)
        return
        yield

    code, _, _ = run(capsys, Rig(script), *play(clips[0]))
    assert code == cli.EXIT_INTERRUPTED


@POSIX
def test_serve_sigterm_twice_and_a_signal_before_start_finishes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class SlowStart(FakeDiscovery):
        def start(self, on_change: Any) -> None:
            time.sleep(0.5)  # the signal below arrives while the core is still starting
            super().start(on_change)

    rig = Rig()
    rig.discovery = SlowStart()  # type: ignore[assignment]
    killer = threading.Thread(
        target=lambda: (
            time.sleep(0.2),
            os.kill(os.getpid(), signal.SIGTERM),
            os.kill(os.getpid(), signal.SIGTERM),
        )
    )
    killer.start()
    code, out, _ = run(capsys, rig, "serve")
    killer.join()
    assert code == 0 and out.rstrip().endswith("Stopped.")
    assert rig.discovery.stopped


@POSIX
def test_serve_start_failure_is_clean(capsys: pytest.CaptureFixture[str]) -> None:
    rig = Rig()
    rig.discovery = FakeDiscovery(start_error=OSError("no network"))  # type: ignore[assignment]
    code, out, err = run(capsys, rig, "serve")
    assert code != 0
    assert "no network" not in out + err
    assert "Traceback" not in out + err


# ---- failing files ------------------------------------------------------------------------


def test_a_failing_file_in_the_middle_of_three(
    capsys: pytest.CaptureFixture[str], clips: list[Path], tmp_path: Path
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter, 1)
        finish(adapter)
        await playing(adapter, 2)
        finish(adapter)
        return
        yield

    rig = Rig(script)
    code, out, err = run(capsys, rig, *play(clips[0], tmp_path / "gone.mp4", clips[1]))
    assert [r.title for r in rig.adapter.loads] == ["one", "two"]
    assert out.count("Finished.") == 2
    assert "media_not_found" in err
    assert code == cli.EXIT_BAD_FILE
    assert str(tmp_path) not in out + err


def test_all_files_bad_exits_4_without_hanging(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rig = Rig()
    started = time.monotonic()
    code, _, err = run(capsys, rig, *play(tmp_path / "a.mp4", tmp_path / "b.mp4", tmp_path / "c"))
    assert code == cli.EXIT_BAD_FILE
    assert err.count("media_not_found") == 3
    assert time.monotonic() - started < 10
    assert not rig.adapter.loads


def test_last_file_bad_after_a_good_one(
    capsys: pytest.CaptureFixture[str], clips: list[Path], tmp_path: Path
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        finish(adapter)
        return
        yield

    code, _, err = run(capsys, Rig(script), *play(clips[0], tmp_path / "gone.mp4"))
    assert code == cli.EXIT_BAD_FILE and "media_not_found" in err


# ---- device loss and takeover -------------------------------------------------------------


def test_device_lost_while_reconnecting_is_exit_7(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        on_core(adapter, adapter.simulate_socket_loss)
        await asyncio.sleep(0.3)
        on_core(adapter, adapter.emit, ConnectionEvent(ConnectionState.DISCONNECTED))
        return
        yield

    started = time.monotonic()
    code, _, err = run(capsys, Rig(script), *play(clips[0]))
    assert code == cli.EXIT_CAST and "cast_device_lost" in err
    assert time.monotonic() - started < 15


def test_takeover_during_pause_exits_0_without_stop(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        yield " "
        await wait_until(lambda: adapter.state is CastState.PAUSED)
        on_core(adapter, adapter.simulate_takeover)

    rig = Rig(script)
    code, _, _ = run(capsys, rig, *play(*clips))
    assert code == 0
    assert "stop" not in rig.names()


def test_privacy_no_directory_or_address_in_output(
    capsys: pytest.CaptureFixture[str], clips: list[Path]
) -> None:
    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        finish(adapter)
        return
        yield

    code, out, err = run(capsys, Rig(script), *play(clips[0]))
    text = out + err
    assert code == 0
    assert str(clips[0].parent) not in text
    assert "192.0.2" not in text and "127.0.0.1" not in text


# ---- CoreService.flush edges --------------------------------------------------------------


def make_service(adapter: FakeCastAdapter | None = None) -> tuple[CoreService, Any]:
    adapter = adapter or FakeCastAdapter()
    discovery = FakeDiscovery()
    deps = CoreDeps(
        discovery=lambda: discovery,
        adapter=lambda: adapter,
        server=lambda _d: MediaServer("127.0.0.1", PortRange(38400, 38499), allow_loopback=True),
    )
    return CoreService(deps), adapter


def test_flush_from_the_core_thread_raises() -> None:
    service, _ = make_service()
    service.start()
    seen: list[BaseException] = []

    def on_event(_e: object) -> None:  # runs on the core thread
        try:
            service.flush(0.1)
        except RuntimeError as exc:
            seen.append(exc)

    try:
        service.subscribe(on_event)
        service.dispatch(Stop())
        deadline = time.monotonic() + 5
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        service.shutdown()
    assert seen and "core thread" in str(seen[0])


def test_flush_times_out_behind_a_hanging_command_and_shutdown_still_ends(
    clips: list[Path],
) -> None:
    class Hangs(FakeCastAdapter):
        async def stop(self) -> None:  # the device never answers the STOP
            self.calls.append(("stop",))
            await asyncio.Event().wait()

    adapter = Hangs()
    service, _ = make_service(adapter)
    service.start()
    try:
        from chromecastplaylist.core.cast_adapter import DiscoveryKind
        from chromecastplaylist.core.commands import LoadFiles, SelectDevice

        info = dev()
        service._deps.discovery().announce(DiscoveryKind.ADDED, info)  # type: ignore[attr-defined]
        deadline = time.monotonic() + 5
        while not service.snapshot().devices.available and time.monotonic() < deadline:
            time.sleep(0.01)
        service.dispatch(SelectDevice(info.uuid))
        service.dispatch(LoadFiles((clips[0],)))
        deadline = time.monotonic() + 10
        while adapter.state is not CastState.PLAYING and time.monotonic() < deadline:
            time.sleep(0.01)
        assert adapter.state is CastState.PLAYING
        service.dispatch(Stop())
        started = time.monotonic()
        assert service.flush(0.5) is False  # the Stop is stuck in the device call
        assert 0.4 < time.monotonic() - started < 3
    finally:
        started = time.monotonic()
        service.shutdown()
        assert time.monotonic() - started < 20  # the hung call is cancelled
    assert core_threads() == []


def test_flush_during_shutdown_returns_and_never_hangs() -> None:
    class SlowDisconnect(FakeCastAdapter):
        async def disconnect(self) -> None:
            await asyncio.sleep(1.0)
            await super().disconnect()

    service, _ = make_service(SlowDisconnect())
    service.start()
    results: list[bool] = []
    stopper = threading.Thread(target=service.shutdown)
    stopper.start()
    time.sleep(0.2)
    started = time.monotonic()
    results.append(service.flush(2))
    stopper.join(20)
    assert not stopper.is_alive()
    assert time.monotonic() - started < 5
    assert results == [False] or results == [True]  # either is fine; no hang, no raise
    assert core_threads() == []


def test_flush_zero_timeout_does_not_raise() -> None:
    service, _ = make_service()
    service.start()
    try:
        assert service.flush(0) in (True, False)
    finally:
        service.shutdown()


def test_flush_from_many_threads() -> None:
    service, _ = make_service()
    service.start()
    out: list[bool] = []
    threads = [threading.Thread(target=lambda: out.append(service.flush(5))) for _ in range(20)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
    finally:
        service.shutdown()
    assert out == [True] * 20


# ---- a real pty for the key loop ----------------------------------------------------------


@POSIX
def test_keys_through_a_real_pty_and_the_terminal_is_restored(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    master, slave = pty.openpty()
    before = termios.tcgetattr(slave)
    tty_in = os.fdopen(slave, "r", closefd=False)
    monkeypatch.setattr(sys, "stdin", tty_in)
    rig = Rig()
    rig.services = replace(rig.services, keys=cli._terminal_keys)

    def typist() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (
            rig.adapter.loads and rig.adapter.state is CastState.PLAYING
        ):
            time.sleep(0.02)
        for key in (b" ", b"p", b"\x1b[C", b"j", b"q"):
            os.write(master, key)
            time.sleep(0.3)

    thread = threading.Thread(target=typist)
    thread.start()
    try:
        code, out, err = run(capsys, rig, *play(clips[0]))
    finally:
        thread.join(15)
        after = termios.tcgetattr(slave)
        tty_in.close()
        os.close(master)
        os.close(slave)
    assert code == 0, err
    assert "Keys: space pause/resume" in out
    assert [c[0] for c in rig.adapter.calls if c[0] in ("pause", "play", "seek")] == [
        "pause",
        "play",
        "seek",
        "seek",
    ]
    assert rig.names()[-2:] == ["stop", "disconnect"]
    assert after == before  # cbreak undone


@POSIX
def test_ctrl_c_through_a_real_pty_restores_the_terminal(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    master, slave = pty.openpty()
    before = termios.tcgetattr(slave)
    tty_in = os.fdopen(slave, "r", closefd=False)
    monkeypatch.setattr(sys, "stdin", tty_in)

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        os.kill(os.getpid(), signal.SIGINT)
        return
        yield

    rig = Rig(script)
    rig.services = replace(rig.services, keys=cli._terminal_keys)
    asyncio_keys = rig.services.keys

    async def both() -> AsyncIterator[str]:  # real tty keys, plus the SIGINT script
        task = asyncio.create_task(_drain(script(rig.adapter)))
        try:
            async for k in asyncio_keys():
                yield k
        finally:
            task.cancel()

    async def _drain(gen: AsyncIterator[str]) -> None:
        async for _ in gen:
            pass

    rig.services = replace(rig.services, keys=both)
    try:
        code, _, _ = run(capsys, rig, *play(clips[0]))
        after = termios.tcgetattr(slave)
    finally:
        tty_in.close()
        os.close(master)
        os.close(slave)
    assert code == cli.EXIT_INTERRUPTED
    assert after == before


def test_stdin_not_a_tty_yields_no_keys_and_play_still_works(
    capsys: pytest.CaptureFixture[str], clips: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    read, write = os.pipe()
    pipe_in = os.fdopen(read, "r")
    monkeypatch.setattr(sys, "stdin", pipe_in)

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter)
        finish(adapter)
        return
        yield

    rig = Rig(script)
    chain = rig.services.keys

    async def keys() -> AsyncIterator[str]:
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        async for k in chain():
            yield k

    # the real source: no TTY means it must wait forever and not read or crash
    rig.services = replace(rig.services, keys=cli._terminal_keys)
    try:
        # finish the item from a thread, because the real key source gives no script
        def finisher() -> None:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and rig.adapter.state is not CastState.PLAYING:
                time.sleep(0.02)
            on_core(rig.adapter, rig.adapter.simulate_end_of_media)

        t = threading.Thread(target=finisher)
        t.start()
        code, out, err = run(capsys, rig, *play(clips[0]))
        t.join(10)
    finally:
        pipe_in.close()
        os.close(write)
    assert code == 0, err
    assert "Keys:" not in out
    assert PlayerState.PLAYING.value.capitalize() + "." in out


# ============================================================================================
# From test_m46_cli_plan_tester.py
# M4.6 tester: ``play`` prints the plan once per item, even when seeks restart the ffmpeg job.
# ============================================================================================


# was the module mark and an autouse fixture of the M4.6 file: now on its two tests only
needs_ffmpeg_tools = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg"
)

CLIP = MEDIA / "audio_two_lang.mkv"  # MKV: remuxed to a growing MP4 on a Gen1


@pytest.fixture
def real_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    if not CLIP.is_file():
        pytest.skip("audio_two_lang.mkv not generated (scripts/make_fixtures.py)")
    monkeypatch.setattr("chromecastplaylist.core.service.probe", probe_module.probe)


@needs_ffmpeg_tools
def test_plan_is_printed_once_per_item_not_once_per_ffmpeg_restart(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_probe: None,
) -> None:
    received: list[PlanInfo] = []
    original = cli._PlaySession._event

    def spy(self: cli._PlaySession, event: Event) -> int | None:
        if isinstance(event, PlanChanged) and event.plan is not None:
            received.append(event.plan)
        return original(self, event)

    monkeypatch.setattr(cli._PlaySession, "_event", spy)
    second = tmp_path / "again.mkv"
    shutil.copy(CLIP, second)  # same plan as the first file: it prints again, for its own item

    async def script(adapter: FakeCastAdapter) -> AsyncIterator[str]:
        await playing(adapter, 1)
        yield "\x1b[C"  # a seek: restarts the remux with a new command, same plan
        await playing(adapter, 2)
        yield "\x1b[C"
        await playing(adapter, 3)
        finish(adapter)
        await playing(adapter, 4)
        yield "\x1b[C"
        await playing(adapter, 5)
        finish(adapter)

    rig = Rig(script)
    code, out, err = run(capsys, rig, *play(CLIP, second))
    assert code == 0, err
    # the restarts sent the same plan again with a new command: the dedupe was exercised
    assert len({i.command for i in received}) > 2 and len(received) > 2
    assert len(rig.adapter.loads) >= 5  # the seeks really restarted the job
    assert out.count("File 1 of 2") == 1 and out.count("File 2 of 2") == 1
    assert out.count("Mode:      remux") == 2, out
    assert out.index("File 1 of 2") < out.index("Mode:      remux") < out.index("File 2 of 2")
    assert str(tmp_path) not in out + err


@needs_ffmpeg_tools
def test_manual_host_error_still_names_the_option_and_keeps_exit_2(
    capsys: pytest.CaptureFixture[str], real_probe: None
) -> None:
    code = cli.main(["devices", "--host", "999.1.1.1"], Rig().services)
    err = capsys.readouterr().err
    assert code == 2
    assert "--host:" in err and "(manual_host_invalid)" in err
