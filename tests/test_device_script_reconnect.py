# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M4.4 device script: its findings from recorded logs, and a full run against FakeCastAdapter
with the user's actions (takeover, unplug, replug) scripted on the fake."""

import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    CastState,
    ConnectionEvent,
    ConnectionState,
    LoadRequest,
    MediaStatus,
)
from chromecastplaylist.core.events import DeviceSummary, ErrorOccurred, PlayerState, StateChanged
from chromecastplaylist.core.service import ReconnectPolicy
from fake_cast import FOREIGN_APP_ID, FakeCastAdapter
from helpers.device_scripts import (  # noqa: F401
    FAST,
    URL,
    Device,
    Rec,
    call,
    clip,
    deps,
    ev,
    media,
    receiver,
)
from helpers.device_scripts import (
    reconnect_script as script,
)


def test_pick_device_by_name_or_the_only_one() -> None:
    a, b = DeviceSummary("1", "Living Room"), DeviceSummary("2", "Kitchen")
    assert script.pick_device([a, b], "living room") is a
    assert script.pick_device([a, b], "Bedroom") is None
    assert script.pick_device([a, b], None) is None  # ambiguous
    assert script.pick_device([b], None) is b
    assert script.pick_device([], None) is None


def test_describe_never_shows_a_url_or_address() -> None:
    lines = [
        script.describe(ev(0, media()), {URL}),
        script.describe(ev(0, media(content_id="http://192.0.2.9/x")), {URL}),
        script.describe(ev(0, receiver(None)), ()),
        script.describe(ev(0, receiver(DMR_APP_ID)), ()),
    ]
    assert "content=ours" in lines[0] and "content=foreign" in lines[1]
    assert lines[2] == "receiver app=null" and lines[3] == "receiver app=ours"
    assert not any("192.0.2" in line or "http" in line for line in lines)


def test_drift_uses_the_core_formula_on_playing_pairs_of_one_session() -> None:
    statuses = [
        media(t=10.0, at=100.0),
        media(t=15.2, at=105.0),  # +0.2 against 15.0
        media(t=19.9, at=110.0),  # -0.3 against 20.2
        media(t=25.0, at=115.0, state=CastState.PAUSED),  # pair PLAYING->PAUSED: not counted
        media(session=2, t=0.0, at=116.0),  # new session: not counted
    ]
    found = script.drift_findings(statuses)
    assert found["samples"] == 2
    assert found["max_abs_error_s"] == pytest.approx(0.3)
    assert found["mean_error_s"] == pytest.approx(-0.05)
    assert script.drift_findings([media()]) == {"samples": 0}


def test_reconnect_first_status_is_the_answer_when_it_follows_the_request() -> None:
    log = [
        Rec(0.0, "probe", "disconnect", "start"),
        ev(0.5, ConnectionEvent(ConnectionState.CONNECTING)),
        ev(1.0, ConnectionEvent(ConnectionState.CONNECTED)),
        ev(1.1, receiver(DMR_APP_ID)),
        call(1.2, "request_status"),
        ev(1.4, media(session=7, t=30.0)),
    ]
    found = script.reconnect_findings(log, {URL}, 7)
    assert found["first_status_after_request"] is True
    assert found["session_same"] is True and found["loads_sent"] == 0
    assert found["media_statuses_before_request"] == 0
    assert found["first_media_after_connected_s"] == pytest.approx(0.4)

    early = [*log[:4], ev(1.15, media(session=None, state=CastState.UNKNOWN)), *log[4:]]
    found = script.reconnect_findings(early, {URL}, 7)
    assert found["first_status_after_request"] is False
    assert found["session_same"] is False and found["media_statuses_before_request"] == 1


def test_takeover_order_and_no_stop() -> None:
    log = [
        ev(0.0, media(session=3)),
        ev(1.0, receiver(None)),
        ev(1.1, media(session=None, state=CastState.UNKNOWN, content_id=None)),
        ev(1.5, receiver("233637DE")),
        Rec(1.6, "core", ErrorOccurred("cast_taken_over")),
        ev(1.7, media(session=9000, state=CastState.IDLE, content_id="foreign")),
    ]
    found = script.takeover_findings(log, {URL})
    assert found["receiver_not_ours_first"] is True and found["app_null_seen"] is True
    assert found["first_receiver_app"] == "receiver app=null"
    assert found["taken_over_reported"] == 1 and found["report_after_s"] == pytest.approx(0.6)
    assert found["stops_sent"] == 0 and found["timeline"][0].startswith("+0ms receiver")

    media_first = [log[0], ev(0.9, media(session=9000, content_id="foreign")), *log[1:]]
    assert script.takeover_findings(media_first, {URL})["receiver_not_ours_first"] is False


def test_vanish_times_and_attempts() -> None:
    log = [
        ev(0.0, media(session=3)),
        ev(2.0, media(session=3)),  # last probe answer
        ev(12.0, ConnectionEvent(ConnectionState.LOST)),
        ev(12.1, ConnectionEvent(ConnectionState.CONNECTING)),
        call(13.0, "disconnect"),
        call(13.0, "disconnect", "ok"),
        call(13.0, "connect"),
        ev(14.0, ConnectionEvent(ConnectionState.FAILED)),
        call(33.0, "connect", "cast_connect_failed"),
        Rec(95.0, "core", ErrorOccurred("cast_device_lost")),
        call(120.0, "connect"),
        ev(125.0, ConnectionEvent(ConnectionState.CONNECTED)),
        call(125.5, "connect", "ok"),
    ]
    found = script.vanish_findings(log, replug_at=110.0)
    assert found["first_loss_event"] == "LOST"
    assert found["detect_after_last_answer_s"] == pytest.approx(10.0)
    assert found["device_lost_after_loss_s"] == pytest.approx(83.0)
    assert found["connected_after_replug_s"] == pytest.approx(15.0)
    assert found["connection_events"] == {"LOST": 1, "CONNECTING": 1, "FAILED": 1, "CONNECTED": 1}
    assert found["core_connect_attempts"] == [
        {"at_s": 1.0, "result": "cast_connect_failed", "took_s": 20.0},
        {"at_s": 108.0, "result": "ok", "took_s": 5.5},
    ]
    assert found["loads_sent"] == 0
    assert script.vanish_findings(log[:2], None) == {"loss_seen": False}


# ---- full run with the fake -----------------------------------------------------------------


def fake_drop(adapter: object) -> None:
    """The ``reconnect`` step's socket loss on the fake: LOST, then pychromecast's own reconnect
    (CONNECTING, CONNECTED, receiver status) on the same object. Runs on a worker thread."""
    assert isinstance(adapter, Device)
    adapter.act(adapter.simulate_socket_loss)
    adapter.act(adapter.simulate_reconnect)


def test_full_run_with_the_user_actions_scripted(tmp_path: Path, clip: Path) -> None:
    device = Device()
    prompts: list[str] = []

    def user(step: str, text: str) -> None:
        prompts.append(f"{step}: {text}")
        if "cast something else" in text:
            device.act(device.simulate_takeover)
        elif "unplug" in text:
            device.act(device.unplug)
        elif "plug the Chromecast back" in text:
            device.act(device.replug)

    found = script.run(
        deps(tmp_path, device),
        "living room",
        clip,
        reconnect=ReconnectPolicy(first=0.05, maximum=0.2, keep_load=0.3),
        timeouts=FAST,
        prompt=user,
        drop=fake_drop,
    )
    assert found["drift"]["samples"] >= 3 and found["drift"]["max_abs_error_s"] < 0.2

    reconnect = found["reconnect"]
    assert reconnect["connected"] and reconnect["request_status_sent"]
    assert reconnect["first_status_after_request"] is True and reconnect["session_same"] is True
    assert reconnect["loads_sent"] == 0 and reconnect["core_state_after"] == "playing"
    assert "probe drop_socket start" in reconnect["timeline"][0]
    assert "connection LOST" in reconnect["timeline"][1]
    assert not any("disconnect" in line for line in reconnect["timeline"])

    takeover = found["takeover"]
    assert takeover["taken_over_reported"] == 1 and takeover["stops_sent"] == 0
    assert takeover["receiver_not_ours_first"] is True and takeover["resumed"] is True

    vanish = found["vanish"]
    assert vanish["loss_seen"] and vanish["first_loss_event"] == "LOST"
    assert vanish["device_lost_after_loss_s"] is not None
    assert vanish["connected_after_replug_s"] is not None and vanish["loads_sent"] == 0
    assert any(a["result"] == "cast_connect_failed" for a in vanish["core_connect_attempts"])

    # the end: our clip still ran on the device after the release, so the script stopped it
    assert device.calls[-2:] == [("stop",), ("disconnect",)]
    assert len(prompts) == 4  # takeover: act + resume note; vanish: unplug + replug
    assert "127.0.0.1" not in str(found) and "http" not in str(found)


def test_a_user_action_that_never_comes_is_skipped(tmp_path: Path, clip: Path) -> None:
    device = Device()
    found = script.run(
        deps(tmp_path, device),
        None,
        clip,
        ["takeover", "vanish"],
        timeouts=script.Timeouts(action=0.5, play=30, settle=0.1, probe=0.1),
        prompt=lambda _s, _t: None,
    )
    assert found["takeover"]["skipped"] and found["vanish"]["skipped"]
    assert ("stop",) in device.calls  # the core's Stop of our clip


# ---- fix round: the stuck LOAD of the first device run (handoff 147, D1 and O1) ------------


def plain_idle(session: int, url: str) -> MediaStatus:
    """The Gen1's first status of a LOAD that starts the receiver app (spike subs.log)."""
    return media(session, state=CastState.IDLE, content_id=url, at=time.monotonic())


class FreshReceiver(Device):
    """Sends the plain IDLE of the new session before BUFFERING, as the Gen1 did."""

    async def load(self, request: LoadRequest) -> None:
        self.emit(plain_idle(self._next_session, request.url))
        await super().load(request)


class NeverPlays(Device):
    """Takes the LOAD and answers with the plain IDLE only (the device never starts)."""

    async def load(self, request: LoadRequest) -> None:
        self.calls.append(("load", request.url))
        self.loads.append(request)
        self.emit(plain_idle(self._next_session, request.url))


def test_a_plain_idle_before_buffering_does_not_keep_the_core_loading(
    tmp_path: Path, clip: Path
) -> None:
    device = FreshReceiver()
    found = script.run(
        deps(tmp_path, device),
        None,
        clip,
        ["drift"],
        timeouts=script.Timeouts(drift=0.5, poll=0.1, play=10, settle=0.1),
    )
    assert found["drift"]["samples"] >= 1  # the clip reached playing


def test_a_start_that_never_plays_prints_the_timeline_without_addresses(
    tmp_path: Path, clip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    device = NeverPlays()
    with pytest.raises(SystemExit, match="did not start playing"):
        script.run(deps(tmp_path, device), None, clip, ["drift"], timeouts=script.Timeouts(play=1))
    err = capsys.readouterr().err
    assert "timeline (first entries):" in err and "last cast events" in err
    assert "call load start" in err and "media IDLE session=1 content=ours" in err
    assert "core state loading" in err
    assert "127.0.0.1" not in err and "http" not in err


# ---- fix round 2: the reconnect step loses the socket instead of closing it (handoff 149, D2) ---


class StubSocket:
    def __init__(self, lock: threading.RLock, calls: list[str]) -> None:
        self._lock, self.calls = lock, calls

    def shutdown(self, how: int) -> None:
        assert self._lock._is_owned()  # type: ignore[attr-defined]  # under pychromecast's lock
        self.calls.append(f"shutdown {how}")

    def close(self) -> None:
        self.calls.append("close")

    def sendall(self, data: bytes) -> None:
        self.calls.append("sendall")


class StubCast:
    """The parts of a connected ``pychromecast.Chromecast`` the drop touches."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        lock = threading.RLock()
        self.socket_client = SimpleNamespace(_socket_lock=lock, socket=StubSocket(lock, self.calls))

    def disconnect(self, timeout: float | None = None) -> None:
        self.calls.append("disconnect")


def test_drop_socket_shuts_the_tcp_socket_down_and_nothing_else() -> None:
    cast = StubCast()
    adapter = SimpleNamespace(_session=SimpleNamespace(cast=cast))
    script.drop_socket(adapter)
    assert cast.calls == [f"shutdown {socket.SHUT_RDWR}"]  # no close, no CLOSE message, no STOP


@pytest.mark.parametrize(
    "adapter",
    [
        FakeCastAdapter(),
        SimpleNamespace(_session=None),
        SimpleNamespace(_session=SimpleNamespace(cast=None)),
        SimpleNamespace(_session=SimpleNamespace(cast=SimpleNamespace(socket_client=None))),
        SimpleNamespace(
            _session=SimpleNamespace(
                cast=SimpleNamespace(socket_client=SimpleNamespace(socket=None))
            )
        ),
    ],
)
def test_drop_socket_refuses_when_there_is_no_connected_socket(adapter: object) -> None:
    with pytest.raises(RuntimeError, match="no connected pychromecast socket"):
        script.drop_socket(adapter)


async def test_bounce_runs_the_drop_off_the_loop_and_records_it() -> None:
    log: list[object] = []
    threads: list[int] = []
    rec = script.Recorder(FakeCastAdapter(), log, lambda _a: threads.append(threading.get_ident()))
    await rec.bounce()
    assert threads and threads[0] != threading.get_ident()
    assert [(r.kind, r.what, r.note) for r in log] == [
        ("probe", "drop_socket", "start"),
        ("probe", "drop_socket", "ok"),
    ]
    assert script.Recorder(FakeCastAdapter(), []).drop is script.drop_socket


# ============================================================================================
# From test_m44_device_script_tester.py
# Tester break-it checks for the pure analysis helpers of scripts/device_reconnect.py.
# ============================================================================================


CONN = ConnectionState


def test_empty_logs_do_not_crash() -> None:
    assert script.reconnect_findings([], {URL}, None)["connected"] is False
    assert script.takeover_findings([], {URL})["seen"] is False
    assert script.vanish_findings([], None) == {"loss_seen": False}
    assert script.drift_findings([]) == {"samples": 0}
    assert script.timeline([], 0.0, {URL}) == []


def test_reconnect_without_connected_or_request() -> None:
    log = [ev(1.0, media(session=7))]
    found = script.reconnect_findings(log, {URL}, 7)
    assert found["connected"] is False and found["first_status_after_request"] is None
    only_connected = [ev(1.0, ConnectionEvent(CONN.CONNECTED))]
    found = script.reconnect_findings(only_connected, {URL}, 7)
    assert found["request_status_sent"] is False
    assert found["session_same"] is None and found["first_media_status"] is None


def test_reconnect_a_load_is_counted() -> None:
    log = [ev(0.0, ConnectionEvent(CONN.CONNECTED)), call(0.1, "load"), call(0.2, "load")]
    assert script.reconnect_findings(log, {URL}, 1)["loads_sent"] == 2


def test_takeover_twice_counts_both_and_first_report_time() -> None:
    log = [
        ev(1.0, receiver(None)),
        Rec(1.2, "core", ErrorOccurred("cast_taken_over")),
        ev(2.0, receiver("233637DE")),
        Rec(2.2, "core", ErrorOccurred("cast_taken_over")),
    ]
    found = script.takeover_findings(log, {URL})
    assert found["taken_over_reported"] == 2
    assert found["report_after_s"] == pytest.approx(0.2)


def test_vanish_failed_before_lost_and_connect_that_never_ends() -> None:
    log = [
        ev(0.0, media()),
        ev(5.0, ConnectionEvent(CONN.FAILED)),
        ev(6.0, ConnectionEvent(CONN.LOST)),
        Rec(7.0, "call", "connect", "start"),  # never completes
    ]
    found = script.vanish_findings(log, None)
    assert found["first_loss_event"] == str(CONN.FAILED)
    assert found["detect_after_last_answer_s"] == pytest.approx(5.0)
    assert found["core_connect_attempts"] == []
    assert found["connected_after_replug_s"] is None
    assert found["device_lost_after_loss_s"] is None


def test_vanish_loss_without_any_answer() -> None:
    found = script.vanish_findings([ev(1.0, ConnectionEvent(CONN.LOST))], 2.0)
    assert found["detect_after_last_answer_s"] is None and found["replugged"] is True


def test_drift_mixed_sessions_and_paused_are_skipped_and_zero_span() -> None:
    a = media(session=1, t=0.0, at=0.0)
    b = media(session=2, t=5.0, at=5.0)
    c = media(session=2, t=9.0, at=10.0, state=CastState.PAUSED)
    assert script.drift_findings([a, b, c]) == {"samples": 0}
    same = [media(t=1.0, at=3.0), media(t=1.0, at=3.0)]
    assert script.drift_findings(same)["measured_rate"] is None


def test_description_has_no_url_for_foreign_or_ours() -> None:
    for status in (media(), media(content_id="http://192.0.2.77:8000/x"), media(content_id=None)):
        text = script.describe(ev(0.0, status), {URL})
        assert "http" not in text and "192.0.2.77" not in text and "192.0.2.1" not in text


def test_timeline_is_capped() -> None:
    log = [ev(float(i), receiver(None)) for i in range(100)]
    assert len(script.timeline(log, 0.0, {URL})) == script.TIMELINE_MAX


# ---- D2 break-it: drop_socket on a dead socket and under a busy lock ----------------------------


def test_drop_socket_on_a_closed_socket_raises_oserror_and_does_not_hide_it() -> None:
    import socket as _socket
    import threading
    from types import SimpleNamespace

    class Dead:
        def shutdown(self, how: int) -> None:
            raise OSError(107, "Transport endpoint is not connected")

    lock = threading.RLock()
    cast = SimpleNamespace(socket_client=SimpleNamespace(_socket_lock=lock, socket=Dead()))
    adapter = SimpleNamespace(_session=SimpleNamespace(cast=cast))
    with pytest.raises(OSError):
        script.drop_socket(adapter)
    assert lock.acquire(blocking=False)  # the lock was released on the error path
    lock.release()
    assert _socket.SHUT_RDWR == 2


async def test_drop_socket_waits_for_the_socket_lock_without_blocking_the_loop() -> None:
    import asyncio
    import threading
    from types import SimpleNamespace

    calls: list[str] = []

    class Sock:
        def shutdown(self, how: int) -> None:
            calls.append("shutdown")

    lock = threading.RLock()
    cast = SimpleNamespace(socket_client=SimpleNamespace(_socket_lock=lock, socket=Sock()))
    adapter = SimpleNamespace(_session=SimpleNamespace(cast=cast))
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    drop = asyncio.get_running_loop().run_in_executor(None, script.drop_socket, adapter)
    ticks = 0
    for _ in range(5):  # the loop stays responsive while the drop waits
        await asyncio.sleep(0.02)
        ticks += 1
    assert calls == [] and not drop.done() and ticks == 5
    release.set()
    await drop
    t.join()
    assert calls == ["shutdown"]


# ============================================================================================
# From test_m48_device_script.py
# M4.8.2: the M4.4 device script's fixes D3 (blank status is no answer) and D4 (the takeover
# resume is recorded), and its ``phone-stopped`` resume mode, with the fake device.
# ============================================================================================


def test_vanish_ignores_the_blank_status_at_the_loss() -> None:
    blank = media(session=None, state=CastState.UNKNOWN, content_id=None)
    log = [
        ev(2.0, media(session=3)),  # last real answer (a probe)
        ev(11.999, blank),  # pychromecast's own status at the loss
        ev(12.0, ConnectionEvent(ConnectionState.LOST)),
    ]
    assert script.vanish_findings(log, None)["detect_after_last_answer_s"] == pytest.approx(10.0)
    assert script.is_blank(blank) and not script.is_blank(media(session=3))
    only_blank = [ev(11.999, blank), ev(12.0, ConnectionEvent(ConnectionState.LOST))]
    assert script.vanish_findings(only_blank, None)["detect_after_last_answer_s"] is None


def test_resume_findings_name_what_ended_our_app() -> None:
    log = [
        Rec(0.0, "core", "Play"),
        call(0.1, "load"),
        Rec(0.2, "raw", "launch_app", DMR_APP_ID),
        ev(0.5, receiver(None)),
        ev(0.9, receiver(DMR_APP_ID)),
        call(1.0, "load", "ok"),
        ev(1.5, media(session=4, state=CastState.BUFFERING)),
        ev(2.5, receiver(FOREIGN_APP_ID)),
        Rec(2.6, "core", ErrorOccurred("cast_taken_over")),
    ]
    found = script.resume_findings(log, {URL})
    assert found["receiver_apps"] == [
        "receiver app=null",
        "receiver app=ours",
        f"receiver app={FOREIGN_APP_ID}",
    ]
    assert found["ours_after_s"] == pytest.approx(0.9)
    assert found["left_ours_after_s"] == pytest.approx(2.5)
    assert found["left_ours_to"] == f"receiver app={FOREIGN_APP_ID}"
    assert found["left_ours_after_load_s"] == pytest.approx(2.4)
    assert found["taken_over_again"] == 1 and found["playing_after_s"] is None
    assert found["launches"] == [DMR_APP_ID] and found["loads_sent"] == 1
    assert found["timeline"][0].startswith("+0ms core Play")

    played = [*log[:7], Rec(2.0, "core", StateChanged(PlayerState.PLAYING))]
    found = script.resume_findings(played, {URL})
    assert found["left_ours_after_s"] is None and found["playing_after_s"] == pytest.approx(2.0)
    assert script.resume_findings([], {URL})["receiver_apps"] == []


def test_other_app_ended() -> None:
    assert not script.other_app_ended([])
    assert not script.other_app_ended([ev(1.0, receiver(FOREIGN_APP_ID))])
    assert script.other_app_ended([ev(1.0, receiver(FOREIGN_APP_ID)), ev(2.0, receiver(None))])
    assert script.other_app_ended([ev(1.0, receiver(script.BACKDROP_APP_ID))])


def test_watch_receiver_records_launches_and_session_ids() -> None:
    log: list[Any] = []
    launched: list[str] = []
    listeners: list[Any] = []
    receiver_ctrl = SimpleNamespace(
        launch_app=lambda app_id, **_kw: launched.append(app_id),
        register_status_listener=listeners.append,
    )
    adapter = SimpleNamespace(
        _session=SimpleNamespace(
            cast=SimpleNamespace(socket_client=SimpleNamespace(receiver_controller=receiver_ctrl))
        )
    )
    script.watch_receiver(adapter, log)
    receiver_ctrl.launch_app(DMR_APP_ID, force_launch=False, callback_function=None)
    listeners[0].new_cast_status(SimpleNamespace(app_id=None, session_id=None))
    listeners[0].new_cast_status(
        SimpleNamespace(app_id=DMR_APP_ID, session_id="0123456789abcdef-long")
    )
    assert launched == [DMR_APP_ID]
    assert [(r.kind, r.what, r.note) for r in log] == [
        ("raw", "launch_app", DMR_APP_ID),
        ("raw", "receiver", "app=null session=none"),
        ("raw", "receiver", f"app={DMR_APP_ID} session=01234567"),
    ]
    script.watch_receiver(SimpleNamespace(), log)  # the fake: nothing to hook, no error


def _takeover_run(tmp_path: Path, clip_path: Path, device: Device, resume: str) -> dict[str, Any]:
    def user(_step: str, text: str) -> None:
        if "cast something else" in text:
            device.act(device.simulate_takeover)
        elif "stop the cast on the phone" in text:

            def phone_stops() -> None:
                device.app_id = None
                device.state = CastState.UNKNOWN
                device.emit(device._receiver())

            device.act(phone_stops)

    found: dict[str, Any] = script.run(
        deps(tmp_path, device),
        "living room",
        clip_path,
        ["takeover"],
        reconnect=ReconnectPolicy(first=0.05, maximum=0.2, keep_load=0.3),
        timeouts=FAST,
        prompt=user,
        resume=resume,
    )
    return found["takeover"]


@pytest.mark.parametrize("resume", script.RESUME_MODES)
def test_takeover_resume_is_recorded(tmp_path: Path, clip: Path, resume: str) -> None:
    takeover = _takeover_run(tmp_path, clip, Device(), resume)
    assert takeover["resume_mode"] == resume
    assert takeover["resumed"] is True
    if resume == "phone-stopped":
        assert takeover["other_app_ended"] is True
    found = takeover["resume"]
    assert found["receiver_apps"][-1] == "receiver app=ours"
    assert found["taken_over_again"] == 0 and found["left_ours_after_s"] is None
    assert found["loads_sent"] == 1 and found["stops_sent"] == 0
    assert found["playing_after_s"] is not None
    assert "127.0.0.1" not in str(takeover) and "http" not in str(takeover)


class PhoneTakesItBack(Device):
    """The phone's sender relaunches its app right after our LOAD (one O3 candidate)."""

    async def load(self, request: Any) -> None:
        resuming = self.app_id != DMR_APP_ID and bool(self.loads)
        await super().load(request)
        if resuming:
            self.simulate_takeover()


def test_a_second_release_during_the_resume_is_recorded(tmp_path: Path, clip: Path) -> None:
    takeover = _takeover_run(tmp_path, clip, PhoneTakesItBack(), "now")
    assert takeover["resumed"] is False
    found = takeover["resume"]
    assert found["taken_over_again"] == 1
    assert found["left_ours_to"] == "receiver app=null"
    assert found["left_ours_after_load_s"] is not None and found["playing_after_s"] is not None
    assert any("core error cast_taken_over" in line for line in found["timeline"])


def test_bad_resume_mode_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        script.Run(deps(tmp_path, Device()), resume="later")


# ---- tester break-it ----------------------------------------------------------------------


def test_resume_findings_on_odd_logs() -> None:
    # no status of ours at all: nothing "left" ours; two takeovers are both counted
    foreign_only = [
        Rec(0.0, "core", "Play"),
        ev(0.5, receiver(FOREIGN_APP_ID)),
        Rec(0.6, "core", ErrorOccurred("cast_taken_over")),
        Rec(0.9, "core", ErrorOccurred("cast_taken_over")),
    ]
    found = script.resume_findings(foreign_only, {URL})
    assert found["ours_after_s"] is None and found["left_ours_to"] is None
    assert found["left_ours_after_load_s"] is None  # no load call either
    assert found["taken_over_again"] == 2 and found["launches"] == []
    # ours, foreign, ours again, null: the first departure is the one reported
    flip = [
        ev(0.1, receiver(DMR_APP_ID)),
        ev(0.2, receiver(FOREIGN_APP_ID)),
        ev(0.3, receiver(DMR_APP_ID)),
        ev(0.4, receiver(None)),
    ]
    assert script.resume_findings(flip, {URL})["left_ours_to"] == f"receiver app={FOREIGN_APP_ID}"
    # a long log is capped
    many = [ev(i / 100, receiver(DMR_APP_ID)) for i in range(300)]
    found = script.resume_findings(many, {URL})
    assert len(found["receiver_apps"]) <= script.TIMELINE_MAX
    assert len(found["timeline"]) <= script.RESUME_TIMELINE_MAX + 1


def test_other_app_ended_stays_false_when_one_foreign_app_replaces_another() -> None:
    log = [ev(1.0, receiver(FOREIGN_APP_ID)), ev(2.0, receiver("AAAAAAAA"))]
    assert not script.other_app_ended(log)
    # the null of the app switch comes first, a foreign app last: still not ended
    assert not script.other_app_ended([ev(1.0, receiver(None)), ev(2.0, receiver("AAAAAAAA"))])


def test_the_resume_findings_leak_no_address_url_or_full_session_id() -> None:
    log: list[Any] = []
    listeners: list[Any] = []
    ctrl = SimpleNamespace(
        launch_app=lambda *_a, **_k: None, register_status_listener=listeners.append
    )
    adapter = SimpleNamespace(
        _session=SimpleNamespace(
            cast=SimpleNamespace(socket_client=SimpleNamespace(receiver_controller=ctrl))
        )
    )
    script.watch_receiver(adapter, log)
    full_id = "-".join(["deadbeef", "0123", "4567", "89ab", "cdef01234567"])  # not a UUID literal
    listeners[0].new_cast_status(SimpleNamespace(app_id=DMR_APP_ID, session_id=full_id))
    recs = [*log, ev(0.5, media(content_id=URL))]
    text = str(script.resume_findings(recs, {URL}))
    assert full_id not in text and full_id[:9] not in text and "192.0.2" not in text
    assert "http" not in text
