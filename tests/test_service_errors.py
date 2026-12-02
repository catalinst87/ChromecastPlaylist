"""M4.6: error taxonomy and shared user text, the plan section's ffmpeg command, stop owed.

M9.5.2 merged into this file: ``test_m46_service_tester.py``, ``test_m945_filter_text.py``,
``test_m945_tester.py``.
"""

import asyncio
import json
import re
import shlex
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist import cli
from chromecastplaylist.core import errors, tempspace
from chromecastplaylist.core.cast_adapter import ConnectionEvent, ConnectionState, DiscoveryKind
from chromecastplaylist.core.commands import (
    LoadFiles,
    Next,
    Play,
    Reload,
    Seek,
    SelectAudio,
    SelectDevice,
    SelectSubtitle,
    Stop,
)
from chromecastplaylist.core.errors import (
    CastCommandError,
    ChromecastPlaylistError,
    InvalidDataError,
    MissingFilterError,
    user_text,
)
from chromecastplaylist.core.events import (
    ErrorOccurred,
    Event,
    PlanChanged,
    PlayerState,
    event_from_json,
)
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.core.packaging import Packaging
from chromecastplaylist.core.service import CoreService
from chromecastplaylist.core.transcode import _FAILURES, classify_failure
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.web.api import web_event
from fake_cast import FOREIGN_APP_ID, FakeCastAdapter
from helpers.service import (
    MEDIA,
    RAW_MARKERS,
    SLOW,
    Core,
    _hidden_copy,
    _job_command,
    _plan,
    _start,
    _stops,
    device,
    ffmpeg_jobs,
    media,
    wait,
)
from helpers.ui import (
    app_window as window,  # noqa: F401
)
from helpers.ui import (
    core_error,
    service,  # noqa: F401
)

SRC = Path(__file__).parents[1] / "src" / "chromecastplaylist"


HIDDEN = "s3cr3t-dir"


def _codes(base: type[ChromecastPlaylistError] = ChromecastPlaylistError) -> list[str]:
    return [base.code, *(c for sub in base.__subclasses__() for c in _codes(sub))]


def test_codes_are_unique_and_fit_the_error_event() -> None:
    codes = _codes()
    assert len(codes) == len(set(codes))
    for code in codes:
        assert ErrorOccurred(code).code == code  # the event's own format check accepts it


def test_every_code_has_a_text_and_the_table_names_only_real_codes() -> None:
    assert set(errors.USER_TEXT) == set(_codes())
    for code in _codes():
        assert errors.user_text(code) == errors.USER_TEXT[code]
        assert errors.user_text(code).strip()


def test_unknown_code_gets_the_generic_text() -> None:
    assert errors.user_text("no_such_code") == errors.GENERIC_TEXT
    assert errors.user_text("") == errors.GENERIC_TEXT


def test_the_table_cannot_be_changed_by_a_front_end() -> None:
    with pytest.raises(TypeError):
        errors.USER_TEXT["media_not_found"] = "x"  # type: ignore[index]


def test_filter_missing_text() -> None:
    text = errors.user_text("transcode_filter_missing").lower()
    assert "the ffmpeg build lacks a filter" in text
    assert text != errors.user_text("transcode_failed").lower()


@pytest.mark.parametrize("code", sorted(errors.USER_TEXT))
def test_no_text_holds_raw_exception_or_ffmpeg_text(code: str) -> None:
    text = errors.USER_TEXT[code]
    low = text.lower()
    for marker in RAW_MARKERS:
        assert marker not in low, (code, marker)
    for markers, _kind in _FAILURES:  # what ffmpeg's stderr says, e.g. "no such filter"
        for marker in markers:
            assert marker.lower() not in low, (code, marker)
    assert re.fullmatch(r"[A-Za-z].*[.?)]", text), code  # a sentence, not a message fragment


# The only front-end copies of table sentences (user decision 2026-11-22, M7.21.1 / M7.21.5;
# M11.21.4). The web page is static and cannot read the table before a session exists: the login
# notice shows session_expired without a socket, the Continue card's missing-file line is drawn
# from the snapshot alone (no error event comes), and the web shutdown controls draw the
# unavailable hint directly from snapshot.power.can_shutdown === false (no error event comes).
# Every other file and code stays strict, and each pair below must still hold its sentence, so a
# stale entry fails too.
COPY_ALLOWED: dict[str, set[str]] = {
    "session_expired": {"web/static/index.html", "web/static/js/strings.js"},
    "media_not_found": {"web/static/js/strings.js"},
    "power_unavailable": {"web/static/js/strings.js"},
}


def test_no_front_end_keeps_its_own_copy() -> None:
    """No file outside core/ (CLI, Qt, web assets) holds a sentence of the table: all read it."""
    front_ends = [p for p in SRC.rglob("*") if p.is_file() and "core" not in p.parts]
    sources = {p: p.read_text(encoding="utf-8", errors="replace") for p in front_ends}
    assert any(p.name == "cli.py" for p in sources)
    assert set(COPY_ALLOWED) <= set(errors.USER_TEXT)
    for code, text in errors.USER_TEXT.items():
        if text == errors.GENERIC_TEXT:
            continue
        holders = {p.relative_to(SRC).as_posix() for p, b in sources.items() if text[:30] in b}
        assert holders == COPY_ALLOWED.get(code, set()), (code, holders)


class _RaisingAdapter(FakeCastAdapter):
    """``load`` fails with ``self.error`` once."""

    error: Exception | None = None

    async def load(self, request: object) -> None:  # type: ignore[override]
        error, self.error = self.error, None
        if error is not None:
            raise error
        await super().load(request)  # type: ignore[arg-type]


@pytest.fixture
def raising(tmp_path: Path) -> Iterator[Core]:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path, tick_interval=0.05)
    harness.adapter = _RaisingAdapter()
    harness.service._adapter = harness.adapter
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    yield harness
    harness.service.shutdown()


def _all_json(core: Core) -> str:
    return "\n".join(e.to_json() for e in [*core.events, core.snap])


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (RuntimeError(f"boom /home/u/{HIDDEN}/clip.mp4 192.0.2.7"), "internal_error"),
        (ValueError(f"{HIDDEN} token=abcdef"), "internal_error"),
        (CastCommandError(f"device said no for /home/u/{HIDDEN}"), "cast_command_failed"),
        (KeyError(HIDDEN), "internal_error"),
    ],
)
def test_raw_exception_text_never_reaches_an_event(
    raising: Core, error: Exception, code: str
) -> None:
    raising.connect()
    assert isinstance(raising.adapter, _RaisingAdapter)
    raising.adapter.error = error
    raising.send(LoadFiles((media("ext_sub.mp4"),)))
    wait(lambda: code in raising.errors())
    text = _all_json(raising)
    for leak in (HIDDEN, "boom", "192.0.2.7", "abcdef", "/home/u"):
        assert leak not in text
    assert all(c in errors.USER_TEXT for c in raising.errors())


def test_a_missing_file_reports_a_code_and_no_directory(raising: Core) -> None:
    raising.connect()
    raising.send(LoadFiles((Path(f"/nonexistent/{HIDDEN}/film.mkv"),)))
    wait(lambda: "media_not_found" in raising.errors())
    assert HIDDEN not in _all_json(raising)


@pytest.fixture
def slow(tmp_path: Path) -> Iterator[Core]:
    harness = _start(tmp_path, tick_interval=0.05, reconnect=SLOW)
    yield harness
    harness.service.shutdown()


def test_direct_plan_has_reasons_and_no_command(slow: Core) -> None:
    slow.connect()
    slow.play(media("ext_sub.mp4"))
    info = _plan(slow.snap)
    assert info.plan.mode is PlayMode.DIRECT
    assert info.reasons == info.plan.explain() and info.reasons
    assert info.command is None


def test_ffmpeg_plan_carries_the_running_command_without_directories(slow: Core) -> None:
    slow.connect()
    slow.play(media("audio_two_lang.mkv"))  # remux
    info = _plan(slow.snap)
    assert info.plan.mode is PlayMode.REMUX
    assert info.reasons == info.plan.explain()
    command = info.command
    assert command is not None
    job = slow.service._output.stream.output.job  # type: ignore[union-attr]
    assert job.command[1:] != [] and "-progress" in command
    assert "audio_two_lang.mkv" in command
    assert str(MEDIA) not in command and "/" not in command.split(" ", 1)[0]
    for arg in job.command:  # the exact argv, each part reduced to its basename at most
        assert Path(arg).name in command
    assert slow.snap.to_json().count(str(MEDIA)) == 0

    slow.send(Seek(6.0))  # a restart: a new job with a new command
    wait(lambda: len(slow.adapter.loads) == 2 and slow.snap.state is PlayerState.PLAYING)
    after = _plan(slow.snap).command
    assert after is not None and after != command and "-ss" in after


def test_stop_owed_is_sent_once_after_the_reconnect(slow: Core) -> None:
    slow.connect()
    slow.play(media("ext_sub.mp4"))
    slow.on_loop(slow.adapter.simulate_socket_loss)
    wait(lambda: slow.snap.state is PlayerState.CONNECTING)
    slow.send(Stop())
    time.sleep(0.3)
    assert _stops(slow) == 0  # offline: nothing can be sent
    slow.on_loop(slow.adapter.simulate_reconnect)
    wait(lambda: _stops(slow) == 1)
    slow.on_loop(lambda: slow.adapter.emit(slow.adapter._receiver()))  # another status: no more
    time.sleep(0.3)
    assert _stops(slow) == 1
    assert len(slow.adapter.loads) == 1  # never a LOAD of its own
    assert slow.snap.state is PlayerState.IDLE


def test_stop_owed_never_stops_a_foreign_app(slow: Core) -> None:
    slow.connect()
    slow.play(media("ext_sub.mp4"))
    slow.on_loop(slow.adapter.simulate_socket_loss)
    wait(lambda: slow.snap.state is PlayerState.CONNECTING)
    slow.send(Stop())
    time.sleep(0.2)

    def foreign_reconnect() -> None:
        slow.adapter.app_id, slow.adapter.taken_over = FOREIGN_APP_ID, True
        slow.adapter.simulate_reconnect()

    slow.on_loop(foreign_reconnect)
    time.sleep(0.4)
    slow.adapter.app_id = None
    slow.on_loop(lambda: slow.adapter.emit(slow.adapter._receiver()))
    time.sleep(0.3)
    assert _stops(slow) == 0
    assert "cast_taken_over" not in slow.errors()  # nothing of ours was playing any more


def test_stop_while_online_owes_nothing(slow: Core) -> None:
    slow.connect()
    slow.play(media("ext_sub.mp4"))
    slow.send(Stop())
    wait(lambda: _stops(slow) == 1)
    slow.on_loop(slow.adapter.simulate_socket_loss)
    slow.on_loop(slow.adapter.simulate_reconnect)
    time.sleep(0.4)
    assert _stops(slow) == 1


def test_a_load_after_the_reconnect_cancels_the_owed_stop(slow: Core) -> None:
    slow.connect()
    slow.play(media("ext_sub.mp4"))
    slow.on_loop(slow.adapter.simulate_socket_loss)
    wait(lambda: slow.snap.state is PlayerState.CONNECTING)
    slow.send(Stop())
    time.sleep(0.2)

    def reconnect_without_receiver_status() -> None:
        slow.adapter._lost = False
        slow.adapter.emit(ConnectionEvent(ConnectionState.CONNECTED))

    slow.on_loop(reconnect_without_receiver_status)
    wait(lambda: slow.snap.state is PlayerState.IDLE)
    slow.play(media("ext_sub.mp4"))  # a new load before any receiver status
    stops = _stops(slow)
    slow.on_loop(lambda: slow.adapter.emit(slow.adapter._receiver()))
    time.sleep(0.4)
    assert _stops(slow) == stops
    assert slow.snap.state is PlayerState.PLAYING


# ---- from test_m46_service_tester.py -----------------------------------------------
# M4.6 tester: break-it tests for the plan command (privacy, freshness) and the stop owed.


@pytest.fixture
def core(tmp_path: Path) -> Iterator[Core]:
    harness = _start(tmp_path, tick_interval=0.05, reconnect=SLOW)
    yield harness
    harness.service.shutdown()


def _no_directory(text: str, tmp_path: Path) -> None:
    assert "t0p-s3cret" not in text and str(tmp_path) not in text
    assert str(Path(__file__).parent / "media") not in text


@pytest.mark.parametrize("name", ["audio_two_lang.mkv", "sub_pgs.mkv"])
def test_command_of_a_hostile_path_has_no_directory_and_matches_the_job(
    core: Core, tmp_path: Path, name: str
) -> None:
    path = _hidden_copy(tmp_path, name)
    core.connect()
    core.play(path)
    if name == "sub_pgs.mkv":  # burn-in: a video transcode with an overlay filter
        core.send(SelectSubtitle("s:2"))
        wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    info = _plan(core.snap)
    assert info.command is not None
    _no_directory(core.snap.to_json() + "".join(e.to_json() for e in core.events), tmp_path)
    parts = shlex.split(info.command)  # still one valid shell line after quoting
    job = _job_command(core)
    assert len(parts) == len(job)
    for shown, real in zip(parts, job, strict=True):
        # each argument equals the real one, or is the real one reduced to its basename
        assert shown == real or shown == Path(real).name or Path(real).name in shown
    assert path.name in parts


def test_command_is_replaced_on_audio_switch_and_dropped_for_a_direct_next(
    core: Core, tmp_path: Path
) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"), media("ext_sub.mp4"))
    first = _plan(core.snap).command
    assert first is not None
    core.send(SelectAudio("a:2"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    second = _plan(core.snap).command
    assert second is not None and second != first
    core.send(Next())  # a direct file: no ffmpeg runs, the old command must not linger
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    info = _plan(core.snap)
    assert info.plan.mode is PlayMode.DIRECT and info.command is None
    # the stream of events replays to the same snapshot
    copy = type(core.snap)()
    for event in core.events:
        copy = copy.apply(event)
    assert copy.plan == core.snap.plan


def test_burn_in_off_clears_the_command(core: Core) -> None:
    core.connect()
    core.play(media("sub_pgs.mkv"))
    assert _plan(core.snap).command is None  # direct
    core.send(SelectSubtitle("s:2"))
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING)
    assert _plan(core.snap).command is not None
    core.send(SelectSubtitle(None))
    wait(lambda: len(core.adapter.loads) == 3 and core.snap.state is PlayerState.PLAYING)
    assert _plan(core.snap).command is None


def test_a_failed_open_clears_the_plan(core: Core, tmp_path: Path) -> None:
    core.connect()
    core.play(media("audio_two_lang.mkv"))
    assert _plan(core.snap).command is not None
    bad = tmp_path / "broken.mkv"
    bad.write_bytes(b"not media at all")
    core.send(LoadFiles((bad,)))
    wait(lambda: core.errors())
    wait(lambda: core.snap.plan is None)
    assert core.snap.plan is None
    assert any(isinstance(e, PlanChanged) and e.plan is None for e in core.events)
    assert all(c in errors.USER_TEXT for c in core.errors())


def test_every_error_code_is_in_the_table_over_many_commands(core: Core, tmp_path: Path) -> None:
    unreachable = device("Gone")
    core.discovery.announce(
        DiscoveryKind.ADDED,
        unreachable,
    )
    for command in (
        Seek(5.0),
        SelectAudio("a:1"),
        SelectSubtitle("s:0"),
        Reload(),
        Play(),
        Stop(),
        SelectDevice("not-a-uuid"),
        LoadFiles((tmp_path / "nope\udcff.mkv",)),
    ):
        core.send(command)
    time.sleep(0.5)
    core.on_loop(lambda: None)
    assert core.errors()
    assert all(c in errors.USER_TEXT for c in core.errors())
    assert str(tmp_path) not in "".join(e.to_json() for e in core.events)
    assert not ffmpeg_jobs()


def _outage_with_stop(core: Core) -> None:
    core.connect()
    core.play(media("ext_sub.mp4"))
    core.on_loop(core.adapter.simulate_socket_loss)
    wait(lambda: core.snap.state is PlayerState.CONNECTING)
    core.send(Stop())
    time.sleep(0.3)  # the state stays CONNECTING while offline
    core.on_loop(lambda: None)
    assert core.service._stop_owed  # type: ignore[attr-defined]


def test_two_stops_in_the_outage_send_one_device_stop(core: Core) -> None:
    _outage_with_stop(core)
    core.send(Stop(), Stop())
    time.sleep(0.2)
    core.on_loop(core.adapter.simulate_reconnect)
    wait(lambda: _stops(core) >= 1)
    core.on_loop(lambda: core.adapter.emit(core.adapter._receiver()))
    time.sleep(0.4)
    assert _stops(core) == 1
    assert len(core.adapter.loads) == 1


def test_deselecting_the_device_drops_the_owed_stop(core: Core) -> None:
    _outage_with_stop(core)
    core.send(SelectDevice(None))
    wait(lambda: core.snap.devices.selected is None)
    stops = _stops(core)
    core.on_loop(core.adapter.simulate_reconnect)
    time.sleep(0.4)
    assert _stops(core) == stops
    assert not core.service._stop_owed  # type: ignore[attr-defined]


def test_selecting_another_device_drops_the_owed_stop(core: Core) -> None:
    _outage_with_stop(core)
    other = device("Other")
    core.discovery.announce(
        DiscoveryKind.ADDED,
        other,
    )
    wait(lambda: any(d.uuid == other.uuid for d in core.snap.devices.available))
    core.send(SelectDevice(other.uuid))
    wait(lambda: core.snap.devices.selected == other.uuid)
    stops = _stops(core)
    core.on_loop(lambda: core.adapter.emit(core.adapter._receiver()))
    time.sleep(0.3)
    assert _stops(core) == stops
    assert not core.service._stop_owed  # type: ignore[attr-defined]


def test_play_at_the_reconnect_never_loads_twice_or_stops_the_new_load(core: Core) -> None:
    _outage_with_stop(core)
    core.send(Play())  # nothing loaded after the stop: refused, the owed stop is untouched
    time.sleep(0.2)
    core.on_loop(core.adapter.simulate_reconnect)
    wait(lambda: _stops(core) == 1)
    time.sleep(0.3)
    assert len(core.adapter.loads) == 1  # the core never loads on its own
    assert core.snap.state is PlayerState.IDLE


def test_load_files_racing_the_reconnect_is_not_stopped_afterwards(core: Core) -> None:
    _outage_with_stop(core)
    path = media("ext_sub.mp4")

    def reconnect_then_load() -> None:
        core.adapter.simulate_reconnect()  # queues the owed stop
        core.service.dispatch(LoadFiles((path,)))  # right behind it

    core.on_loop(reconnect_then_load)
    wait(lambda: len(core.adapter.loads) == 2 and core.snap.state is PlayerState.PLAYING, 20)
    time.sleep(0.5)
    assert core.snap.state is PlayerState.PLAYING  # a stop after the load would end it
    names = [c[0] for c in core.adapter.calls]
    assert names.count("stop") <= 1
    if "stop" in names:  # a stop is harmless only when it comes before the new load
        assert names.index("stop") < len(names) - 1 - names[::-1].index("load")


def test_foreign_app_then_ours_again_is_never_stopped(core: Core) -> None:
    _outage_with_stop(core)

    def foreign() -> None:
        core.adapter.app_id, core.adapter.taken_over = FOREIGN_APP_ID, True
        core.adapter._lost = False
        core.adapter.emit(ConnectionEvent(ConnectionState.CONNECTED))
        core.adapter.emit(core.adapter._receiver())

    core.on_loop(foreign)
    time.sleep(0.3)
    core.on_loop(lambda: core.adapter.emit(core.adapter._receiver()))  # still foreign
    core.adapter.app_id = None
    core.on_loop(lambda: core.adapter.emit(core.adapter._receiver()))
    time.sleep(0.3)
    assert _stops(core) == 0


def test_shutdown_while_owed_is_clean(tmp_path: Path) -> None:
    harness = _start(tmp_path, tick_interval=0.05, reconnect=SLOW)
    _outage_with_stop(harness)
    harness.service.shutdown()
    assert _stops(harness) == 0
    assert not ffmpeg_jobs()


# ---- from test_m945_filter_text.py -------------------------------------------------
# M9.4.5: the transcode_filter_missing text names the missing filter and the packaging type.

CODE = MissingFilterError.code


OTHERS = [p for p in Packaging if p is not Packaging.FLATPAK]


# Was autouse in test_m945_filter_text.py; each of those tests now asks for it with usefixtures.
@pytest.fixture
def _not_in_flatpak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLATPAK_ID", raising=False)  # a test run inside a sandbox stays exact


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize(
    ("lines", "detail"),
    [
        (["[AVFilterGraph @ 0x1] No such filter: 'zscale'"], "zscale"),
        (["[AVFilterGraph @ 0x1] No such filter: 'subtitles'"], "subtitles"),
        (
            [
                "[AVFilterGraph @ 0x1] No such filter: 'subtitles'",
                "Error opening output files: Filter not found",
            ],
            "subtitles",
        ),
        (["NO SUCH FILTER: 'ZSCALE'"], "zscale"),
        (["[AVFilterGraph @ 0x1] No such filter: 'drawtext'"], None),  # not one we explain
        (["Error opening output files: Filter not found"], None),  # no name given
        (["No such filter: 'zscale; rm -rf'"], None),  # not a filter name
    ],
)
def test_classify_names_the_missing_filter(lines: list[str], detail: str | None) -> None:
    error = classify_failure(lines)
    assert type(error) is MissingFilterError
    assert error.detail == detail
    assert str(error) == "ffmpeg failed"


@pytest.mark.usefixtures("_not_in_flatpak")
def test_a_burn_in_path_echo_cannot_name_the_filter() -> None:
    """The subtitles filter echoes its source path; a name in that path is not the missing one."""
    echo = "[Parsed_subtitles_0 @ 0x58d824] Unable to open /m/No such filter: 'zscale'.mkv"
    error = classify_failure([echo, "[AVFilterGraph @ 0x1] No such filter: 'subtitles'"])
    assert error.detail == "subtitles"
    assert type(classify_failure([echo])) is not MissingFilterError


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize("name", ["subtitles", "zscale"])
def test_the_error_keeps_only_known_filter_names(name: str) -> None:
    assert MissingFilterError("x", filter_name=name).detail == name
    assert MissingFilterError("x", filter_name=f"{name} /home/u/a.mkv").detail is None
    assert MissingFilterError("x").detail is None
    assert errors.TranscodeError("x").detail is None  # the base default


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize("packaging", OTHERS)
def test_subtitles_text_outside_flatpak(packaging: Packaging) -> None:
    text = user_text(CODE, "subtitles", packaging)
    assert "subtitles filter (libass)" in text and "burned into the video" in text
    assert "Install an ffmpeg built with libass" in text
    assert "another subtitle track or Off" in text
    assert "HDR" not in text and "libzimg" not in text and "Flatpak" not in text


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize("packaging", OTHERS)
def test_zscale_text_outside_flatpak(packaging: Packaging) -> None:
    text = user_text(CODE, "zscale", packaging)
    assert "zscale filter (libzimg)" in text and "HDR" in text
    assert "Install an ffmpeg built with libzimg" in text
    assert "libass" not in text and "Flatpak" not in text


@pytest.mark.usefixtures("_not_in_flatpak")
def test_subtitles_text_in_flatpak() -> None:
    text = user_text(CODE, "subtitles", Packaging.FLATPAK)
    assert text.startswith("The Flatpak's ffmpeg has no subtitles filter (libass)")
    assert "Turn subtitles off or add them as a subtitle file" in text
    assert "pipx or AppImage install with a system ffmpeg built with libass" in text
    assert "HDR" not in text and "Install an ffmpeg" not in text


@pytest.mark.usefixtures("_not_in_flatpak")
def test_zscale_text_in_flatpak() -> None:
    text = user_text(CODE, "zscale", Packaging.FLATPAK)
    assert text.startswith("The Flatpak's ffmpeg has no zscale filter (libzimg)")
    assert "pipx or AppImage install with a system ffmpeg built with libzimg" in text
    assert "libass" not in text and "subtitle" not in text


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize("detail", [None, "drawtext", "", "../x"])
def test_unknown_filter_gets_the_generic_text(detail: str | None) -> None:
    for packaging in OTHERS:
        assert user_text(CODE, detail, packaging) == errors.USER_TEXT[CODE]
    flatpak = user_text(CODE, detail, Packaging.FLATPAK)
    assert flatpak.startswith("The Flatpak's ffmpeg lacks a filter")
    assert "libass" not in flatpak and "libzimg" not in flatpak


@pytest.mark.usefixtures("_not_in_flatpak")
def test_generic_table_text_no_longer_assumes_hdr() -> None:
    assert "HDR" not in errors.USER_TEXT[CODE] and "libzimg" not in errors.USER_TEXT[CODE]


@pytest.mark.usefixtures("_not_in_flatpak")
def test_packaging_is_detected_when_not_given(monkeypatch: pytest.MonkeyPatch) -> None:
    assert user_text(CODE, "zscale") == user_text(CODE, "zscale", Packaging.SYSTEM)
    monkeypatch.setenv("FLATPAK_ID", "io.github.chromecastplaylist.ChromecastPlaylist")
    assert user_text(CODE, "zscale") == user_text(CODE, "zscale", Packaging.FLATPAK)
    assert user_text("media_not_found", "zscale") == errors.USER_TEXT["media_not_found"]


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize("packaging", list(Packaging))
@pytest.mark.parametrize("detail", [None, "subtitles", "zscale"])
def test_every_variant_is_a_clean_sentence(packaging: Packaging, detail: str | None) -> None:
    text = user_text(CODE, detail, packaging)
    low = text.lower()
    for marker in RAW_MARKERS:
        assert marker not in low, marker
    assert "no such filter" not in low and "filter not found" not in low
    assert text.endswith(".") and text[0].isupper()


@pytest.mark.usefixtures("_not_in_flatpak")
def test_error_event_carries_the_detail() -> None:
    event = ErrorOccurred(CODE, "3f2a", False, "subtitles")
    data = event.to_dict()
    assert data["detail"] == "subtitles"
    assert event_from_json(event.to_json()) == event
    assert ErrorOccurred(CODE).detail is None
    old_peer = '{"v": 1, "type": "error", "code": "transcode_filter_missing"}'
    assert event_from_json(old_peer) == ErrorOccurred(CODE)


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize("detail", ["", "Zscale", "a b", "/home/x", "x" * 65])
def test_error_event_refuses_a_detail_that_is_not_a_token(detail: str) -> None:
    with pytest.raises(InvalidDataError):
        ErrorOccurred(CODE, detail=detail)


@pytest.mark.usefixtures("_not_in_flatpak")
def test_web_error_frame_message_uses_the_detail() -> None:
    frame = web_event(ErrorOccurred(CODE, None, False, "subtitles"))
    assert frame["detail"] == "subtitles"
    assert frame["message"] == user_text(CODE, "subtitles", Packaging.SYSTEM)


@pytest.mark.usefixtures("_not_in_flatpak")
def test_cli_failure_uses_the_detail() -> None:
    failure = cli._failure(MissingFilterError("ffmpeg failed", filter_name="zscale"))
    assert failure.message == f"{user_text(CODE, 'zscale')} ({CODE})"
    assert cli._code_failure(CODE, "subtitles").message.startswith(user_text(CODE, "subtitles"))


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.parametrize("name", ["subtitles", "zscale", None])
def test_service_reports_the_filter_in_the_error_event(
    service: CoreService,  # noqa: F811
    name: str | None,
) -> None:
    seen: list[Event] = []
    unsubscribe = service.subscribe(seen.append)

    async def fail() -> None:
        raise MissingFilterError("ffmpeg failed", filter_name=name)

    loop = service._loop
    assert loop is not None
    asyncio.run_coroutine_threadsafe(service._guarded(fail, "Play"), loop).result(5)
    service.flush()
    unsubscribe()
    found = [e for e in seen if isinstance(e, ErrorOccurred)]
    assert found == [ErrorOccurred(CODE, None, False, name)]


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.gui
@pytest.mark.parametrize("name", ["subtitles", "zscale"])
def test_desktop_banner_names_the_filter(
    qtbot: Any,
    service: CoreService,  # noqa: F811
    window: MainWindow,  # noqa: F811
    name: str,
) -> None:
    loop = service._loop
    assert loop is not None
    with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
        loop.call_soon_threadsafe(lambda: service._error(CODE, detail=name))
    assert window.banner.code == CODE
    assert window.banner.message.text() == user_text(CODE, name)
    assert window.banner.details.text() == f"Error code: {CODE}"


@pytest.mark.usefixtures("_not_in_flatpak")
@pytest.mark.gui
def test_desktop_banner_ignores_the_detail_of_an_older_error(
    qtbot: Any,
    service: CoreService,  # noqa: F811
    window: MainWindow,  # noqa: F811
) -> None:
    """A banner shown from the signal alone (no matching last event) gets the generic text."""
    with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
        core_error(service, "transcode_failed")
    window._on_error(CODE, None)
    assert window.banner.message.text() == errors.USER_TEXT[CODE]


# ---- from test_m945_tester.py ------------------------------------------------------
# M9.4.5 tester: detail never leaks raw text; old frames decode; texts are env-independent.


def test_old_frame_without_detail_decodes() -> None:
    frame = ErrorOccurred(CODE).to_dict()
    frame.pop("detail", None)  # what a client of the previous build sends
    event = event_from_json(json.dumps(frame))
    assert isinstance(event, ErrorOccurred) and event.detail is None


@pytest.mark.parametrize("detail", [5, ["zscale"], {"a": 1}, True, "", "Zscale", "a" * 65])
def test_decode_refuses_bad_detail(detail: object) -> None:
    raw = json.dumps({**ErrorOccurred(CODE).to_dict(), "detail": detail})
    with pytest.raises((InvalidDataError, TypeError, ValueError)):
        event_from_json(raw)


@pytest.mark.parametrize(
    "lines",
    [
        ["No such filter: 'zscale'", "No such filter: 'subtitles'"],  # first wins, both allowed
        ["no such filter: 'subtitles_x'"],
        ["No such filter: 'zscale' /home/u/secret token=abc.mkv"],
    ],
)
def test_detail_is_only_allow_listed(lines: list[str]) -> None:
    error = classify_failure(lines)
    assert error.detail in (None, "subtitles", "zscale")


def test_web_frame_has_no_raw_text_for_any_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    for detail in (None, "subtitles", "zscale"):
        frame = web_event(ErrorOccurred(CODE, detail=detail))
        blob = json.dumps(frame)
        assert "No such filter" not in blob and "/" not in blob.replace("\\/", "")
        assert frame.get("detail") == detail


def test_old_client_ignoring_detail_still_gets_a_full_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    frame = web_event(ErrorOccurred(CODE, detail="zscale"))
    assert frame["code"] == CODE and frame["message"] == user_text(CODE, "zscale")


@pytest.mark.parametrize("env", [{"FLATPAK_ID": "x.y.Z"}, {"APPIMAGE": "/a/b.AppImage"}])
def test_table_text_is_exact_without_detail_outside_flatpak_only(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    """Documents the env dependence: user_text(CODE) with FLATPAK_ID differs from the table."""
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.delenv("APPIMAGE", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    same = user_text(CODE) == errors.USER_TEXT[CODE]
    assert same is ("FLATPAK_ID" not in env)
