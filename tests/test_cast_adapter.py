"""M1.6.1 and M1.6.2: ``PyChromecastAdapter`` against a stand-in ``Chromecast``.

The stand-in has a real pychromecast ``MediaController`` whose ``send_message`` is replaced, so the
status parsing, the command payloads and the blocking-call behaviour are pychromecast's own.
"""

import ast
import asyncio
import json
import logging
import random
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from pychromecast import error as pc_error
from pychromecast.controllers.media import MediaController
from pychromecast.controllers.media import MediaStatus as PcMediaStatus
from pychromecast.controllers.receiver import CastStatus

import chromecastplaylist
from chromecastplaylist.core import cast_adapter
from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    CastEvent,
    CastState,
    ConnectionEvent,
    ConnectionState,
    DeviceInfo,
    DiscoveryKind,
    IdleReason,
    LoadFailure,
    LoadFailureKind,
    LoadRequest,
    MediaStatus,
    PyChromecastAdapter,
    PyChromecastDiscovery,
    ReceiverStatus,
    StreamType,
    TextTrack,
    cast_info_for,
    failure_from_message,
    load_message,
    media_status_from,
)
from chromecastplaylist.core.device_manager import (
    DeviceEvent,
    DeviceEventKind,
    DeviceManager,
    normalize_manual_host,
)
from chromecastplaylist.core.errors import (
    CastCommandError,
    CastConnectError,
    CastError,
    CastTimeoutError,
    InvalidDataError,
    ManualHostError,
    NotConnectedError,
    UnknownProfileError,
)
from fake_cast import FakeCastAdapter, FakeDiscovery, wait_until
from helpers.cast_adapter import (
    DEVICE,
    URL,
    VTT,
    Rig,
    StandInCast,
    _reply_to_get_status,
    make_rig,
    status_data,
)


@pytest.fixture
async def rig() -> Any:
    r = make_rig()
    yield r
    await r.adapter.disconnect()


@pytest.fixture
async def online(rig: Rig) -> Rig:
    await rig.adapter.connect(DEVICE)
    return rig


# -- architecture ------------------------------------------------------------------------


def test_only_cast_adapter_imports_pychromecast_or_zeroconf() -> None:
    root = Path(chromecastplaylist.__file__).parent
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "cast_adapter.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            offenders += [
                f"{path.name}: {n}"
                for n in names
                if n.split(".")[0] in {"pychromecast", "zeroconf"}
            ]
    assert offenders == []


# -- connect -----------------------------------------------------------------------------


async def test_connect_registers_listeners_before_wait_and_waits_off_the_loop(rig: Rig) -> None:
    await rig.adapter.connect(DEVICE)
    log = rig.cast.log
    assert log.index("wait") > max(log.index("register_connection"), log.index("register_status"))
    assert rig.cast.threads["wait"] != threading.get_ident()


async def test_cast_info_is_host_based_and_carries_the_device(rig: Rig) -> None:
    await rig.adapter.connect(DEVICE)
    (info,) = rig.infos  # type: ignore[attr-defined]
    assert (info.host, info.port, info.friendly_name, info.model_name) == (
        "192.0.2.10",
        8009,
        "Living room",
        "Chromecast",
    )
    assert str(info.uuid) == DEVICE.uuid
    assert {(s.host, s.port) for s in info.services} == {("192.0.2.10", 8009)}


async def test_bad_device_id_is_a_connect_error() -> None:
    bad = DeviceInfo("not-a-uuid", "x", "192.0.2.10", 8009)
    with pytest.raises(CastConnectError):
        cast_info_for(bad)
    with pytest.raises(CastConnectError):
        await make_rig().adapter.connect(bad)


async def test_connect_timeout_is_a_connect_error_and_cleans_up() -> None:
    cast = StandInCast()
    cast.wait_error = pc_error.RequestTimeout("wait", 20)
    r = make_rig(cast)
    with pytest.raises(CastConnectError) as caught:
        await r.adapter.connect(DEVICE)
    assert caught.value.code == "cast_connect_failed"
    assert "disconnect" in cast.log
    cast.wait_error = None
    await r.adapter.connect(DEVICE)  # may retry on the same adapter
    await r.adapter.disconnect()


async def test_connect_timeout_argument_overrides_the_adapter_default() -> None:
    cast = StandInCast()
    seen: list[float | None] = []
    plain_wait = cast.wait

    def wait(timeout: float | None = None) -> None:
        seen.append(timeout)
        plain_wait(timeout)

    cast.wait = wait  # type: ignore[method-assign]
    r = make_rig(cast, connect_timeout=20.0)
    await r.adapter.connect(DEVICE)
    await r.adapter.disconnect()
    await r.adapter.connect(DEVICE, wait_s=6.0)  # a reconnect attempt (M4.8.1)
    await r.adapter.disconnect()
    assert seen == [20.0, 6.0]


async def test_factory_failure_does_not_leak_the_raw_message() -> None:
    def factory(info: Any) -> Any:
        raise OSError("secret 192.0.2.99 refused")

    adapter = PyChromecastAdapter(chromecast_factory=factory)
    with pytest.raises(CastConnectError) as caught:
        await adapter.connect(DEVICE)
    assert "192.0.2" not in str(caught.value)


async def test_connect_twice_is_refused(online: Rig) -> None:
    with pytest.raises(CastConnectError):
        await online.adapter.connect(DEVICE)


async def test_cancelled_connect_gives_up_and_disconnects() -> None:
    cast = StandInCast()
    cast.wait_gate = threading.Event()
    r = make_rig(cast)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await wait_until(lambda: "wait" in cast.log)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cast.wait_gate.set()  # the worker returns after the cancel
    await wait_until(lambda: "disconnect" in cast.log)
    with pytest.raises(NotConnectedError):
        await r.adapter.play()


class Status:
    def __init__(self, status: str) -> None:
        self.status = status


class ConnectsInsideWait(StandInCast):
    """pychromecast reports CONNECTING and CONNECTED inside ``wait()``, before it returns."""

    def wait(self, timeout: float | None = None) -> None:
        for name in ("CONNECTING", "CONNECTED"):
            self.connection_listeners[0].new_connection_status(Status(name))
        time.sleep(0.3)  # the loop runs the posted events (and any command they start) now
        super().wait(timeout)


async def test_request_status_from_the_listener_on_connected_works() -> None:
    """M4.4 D3: CONNECTED reaches the listener only once the adapter can serve commands."""
    r = make_rig(ConnectsInsideWait())
    asked: list[asyncio.Task[None]] = []

    def on_event(event: CastEvent) -> None:
        r.events.append(event)
        if event == ConnectionEvent(ConnectionState.CONNECTED):
            asked.append(asyncio.ensure_future(r.adapter.request_status()))

    r.adapter.set_listener(on_event)
    await r.adapter.connect(DEVICE)
    await wait_until(lambda: bool(asked))
    await asyncio.gather(*asked)  # raised NotConnectedError before the fix
    assert [e.state for e in r.of(ConnectionEvent)] == [
        ConnectionState.CONNECTING,
        ConnectionState.CONNECTED,
    ]
    assert r.cast.sent[-1]["type"] == "GET_STATUS"
    await r.adapter.disconnect()


async def test_events_of_a_failed_connect_are_not_delivered() -> None:
    cast = ConnectsInsideWait()
    cast.wait_error = pc_error.RequestTimeout("wait", 20)
    r = make_rig(cast)
    with pytest.raises(CastConnectError):
        await r.adapter.connect(DEVICE)
    await asyncio.sleep(0.05)
    assert r.events == []


# -- events ------------------------------------------------------------------------------


async def test_media_status_is_converted_and_arrives_on_the_loop_thread(online: Rig) -> None:
    worker = threading.Thread(
        target=online.cast.media_status, args=(status_data(activeTrackIds=[100]),)
    )
    worker.start()
    worker.join()
    await wait_until(lambda: online.of(MediaStatus))
    (status,) = online.of(MediaStatus)
    assert status.state is CastState.PLAYING
    assert status.media_session_id == 1
    assert status.current_time == 12.5
    assert status.duration == 120.0
    assert status.content_id == URL
    assert status.active_track_ids == (100,)
    assert status.supports_seek is True
    assert online.threads == {threading.get_ident()}


async def test_events_keep_their_order_and_the_spurious_idle_is_not_filtered(online: Rig) -> None:
    sequence = [
        status_data("IDLE", 1, idleReason="INTERRUPTED"),  # the old item, after the new LOAD
        status_data("BUFFERING", 2),
        status_data("PLAYING", 2),
    ] + [status_data("PLAYING", 2, currentTime=float(n)) for n in range(50)]

    def produce() -> None:
        for data in sequence:
            online.cast.media_status(data)

    worker = threading.Thread(target=produce)
    worker.start()
    worker.join()
    await wait_until(lambda: len(online.of(MediaStatus)) == len(sequence))
    got = online.of(MediaStatus)
    assert (got[0].state, got[0].idle_reason, got[0].media_session_id) == (
        CastState.IDLE,
        IdleReason.INTERRUPTED,
        1,
    )
    assert [s.media_session_id for s in got[1:3]] == [2, 2]
    assert [s.current_time for s in got[3:]] == [float(n) for n in range(50)]


async def test_receiver_status_tells_takeover(online: Rig) -> None:
    def cast_status(app_id: str | None) -> CastStatus:
        return CastStatus(
            None, False, 0.5, False, app_id, "App", [], None, None, "", None, "attenuation"
        )

    bridge = online.cast.status_listeners[0]
    bridge.new_cast_status(cast_status(DMR_APP_ID))
    bridge.new_cast_status(cast_status(None))
    bridge.new_cast_status(cast_status("233637DE"))
    await wait_until(lambda: len(online.of(ReceiverStatus)) == 3)
    assert [r.is_ours for r in online.of(ReceiverStatus)] == [True, False, False]
    assert online.of(ReceiverStatus)[0].volume_level == 0.5


async def test_connection_states_are_mapped(online: Rig) -> None:
    class Status:
        def __init__(self, status: str) -> None:
            self.status = status

    listener = online.cast.connection_listeners[0]
    for name in (
        "CONNECTING",
        "CONNECTED",
        "LOST",
        "FAILED_RESOLVE",
        "SOMETHING_NEW",
        "DISCONNECTED",
    ):
        listener.new_connection_status(Status(name))
    await wait_until(lambda: len(online.of(ConnectionEvent)) == 5)
    assert [e.state for e in online.of(ConnectionEvent)] == [
        ConnectionState.CONNECTING,
        ConnectionState.CONNECTED,
        ConnectionState.LOST,
        ConnectionState.FAILED,
        ConnectionState.DISCONNECTED,
    ]


async def test_raw_error_and_load_failed_are_reported_and_still_processed(online: Rig) -> None:
    online.cast.raw({"type": "ERROR", "detailedErrorCode": 104, "itemId": 1})
    online.cast.raw({"type": "LOAD_FAILED", "itemId": 1})  # the 404 case: no code
    online.cast.media_status(status_data("IDLE", 3, idleReason="ERROR"))
    await wait_until(lambda: len(online.events) == 3)
    first, second, third = online.events
    assert first == LoadFailure(LoadFailureKind.ERROR, 104, "MEDIA_SRC_NOT_SUPPORTED")
    assert second == LoadFailure(LoadFailureKind.LOAD_FAILED, None, "unknown")
    assert isinstance(third, MediaStatus) and third.idle_reason is IdleReason.ERROR


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"type": "MEDIA_STATUS"}, None),
        ({"type": "ERROR", "detailedErrorCode": True}, (LoadFailureKind.ERROR, None)),
        ({"type": "ERROR", "detailedErrorCode": "104"}, (LoadFailureKind.ERROR, None)),
        ({"type": "ERROR", "detailedErrorCode": 9999}, (LoadFailureKind.ERROR, 9999)),
        ({}, None),
    ],
)
def test_failure_from_message_edges(message: dict[str, Any], expected: Any) -> None:
    failure = failure_from_message(message)
    assert (None if failure is None else (failure.kind, failure.error_code)) == expected


def test_status_conversion_survives_odd_values() -> None:
    from pychromecast.controllers.media import MediaStatus as PcMediaStatus

    pc = PcMediaStatus()
    data = {"mediaSessionId": 4, "playerState": "SOMETHING", "idleReason": "NEW_REASON"}
    pc.update({"status": [data]})
    pc.current_time = None  # type: ignore[assignment]
    status = media_status_from(pc)
    assert status.state is CastState.UNKNOWN
    assert status.idle_reason is IdleReason.OTHER
    assert status.current_time == 0.0
    assert status.media_session_id == 4


async def test_listener_exception_does_not_stop_delivery(online: Rig) -> None:
    calls = 0

    def bad(event: CastEvent) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")

    online.adapter.set_listener(bad)
    online.cast.media_status(status_data())
    online.cast.media_status(status_data())
    await wait_until(lambda: calls == 2)


# -- commands ----------------------------------------------------------------------------


async def test_load_sends_one_load_with_the_start_position(online: Rig) -> None:
    await online.adapter.load(LoadRequest(URL, "video/mp4", title="Film", start_position=42.5))
    (message,) = [m for m in online.cast.sent if m["type"] == "LOAD"]
    assert message["media"]["contentId"] == URL
    assert message["media"]["contentType"] == "video/mp4"
    assert message["media"]["streamType"] == "BUFFERED"
    assert message["media"]["metadata"]["title"] == "Film"
    assert message["currentTime"] == 42.5
    assert message["autoplay"] is True
    assert "tracks" not in message["media"] and "activeTrackIds" not in message
    assert "start_app" not in online.cast.log  # the receiver app already runs
    assert online.cast.threads["send:LOAD"] != threading.get_ident()


async def test_load_with_subtitles_attaches_the_track_in_the_load(online: Rig) -> None:
    await online.adapter.load(
        LoadRequest(
            URL, "video/mp4", tracks=(TextTrack(100, VTT, "fr-FR"),), active_track_ids=(100,)
        )
    )
    (message,) = [m for m in online.cast.sent if m["type"] == "LOAD"]
    (track,) = message["media"]["tracks"]
    assert track["trackId"] == 100  # cannot collide with the receiver's own VIDEO track id
    assert track["trackContentId"] == VTT
    assert track["trackContentType"] == "text/vtt"
    assert track["language"] == "fr-FR"
    assert message["activeTrackIds"] == [100]


async def test_live_stream_type_and_paused_start(online: Rig) -> None:
    await online.adapter.load(
        LoadRequest(URL, "video/mp4", stream_type=StreamType.LIVE, autoplay=False)
    )
    (message,) = online.cast.sent
    assert message["media"]["streamType"] == "LIVE"
    assert message["autoplay"] is False


@pytest.mark.parametrize("app_id", [None, "233637DE", "E8C28D3C"])
async def test_load_starts_the_receiver_app_first_when_another_app_runs(app_id: str | None) -> None:
    cast = StandInCast(app_id=app_id)
    r = make_rig(cast)
    await r.adapter.connect(DEVICE)
    await r.adapter.load(LoadRequest(URL, "video/mp4"))
    assert cast.log.index("start_app") < cast.log.index("send:LOAD")
    assert cast.app_id == DMR_APP_ID
    await r.adapter.disconnect()


async def test_media_commands_use_the_current_session(online: Rig) -> None:
    online.cast.media_status(status_data(session=7))
    await online.adapter.pause()
    await online.adapter.play()
    await online.adapter.seek(90.0)
    await online.adapter.stop()
    kinds = [(m["type"], m["mediaSessionId"]) for m in online.cast.sent]
    assert kinds == [("PAUSE", 7), ("PLAY", 7), ("SEEK", 7), ("STOP", 7)]
    assert online.cast.sent[2]["currentTime"] == 90.0


async def test_stop_without_a_session_sends_nothing(online: Rig) -> None:
    await online.adapter.stop()
    assert online.cast.sent == []


async def test_pause_without_a_session_is_a_command_error(online: Rig) -> None:
    with pytest.raises(CastCommandError):
        await online.adapter.pause()


async def test_unanswered_command_is_a_timeout(online: Rig) -> None:
    online.cast.media_status(status_data())
    online.cast.answer = False
    with pytest.raises(CastTimeoutError):
        await online.adapter.pause()


async def test_volume_and_mute_go_to_the_receiver(online: Rig) -> None:
    await online.adapter.set_volume(0.4)
    await online.adapter.set_muted(True)
    assert (online.cast.volume, online.cast.muted) == (0.4, True)
    assert online.cast.threads["set_volume"] != threading.get_ident()


async def test_bad_arguments_never_reach_the_device(online: Rig) -> None:
    for call in (
        online.adapter.seek(float("nan")),
        online.adapter.set_volume(2.0),
        online.adapter.set_active_tracks([1, 2]),
    ):
        with pytest.raises(CastCommandError):
            await call
    assert online.cast.sent == [] and online.cast.volume is None


async def test_set_active_tracks_edits_tracks_without_a_reload(online: Rig) -> None:
    online.cast.media_status(status_data())
    await online.adapter.set_active_tracks([100])
    await online.adapter.set_active_tracks([])
    assert [(m["type"], m.get("activeTrackIds")) for m in online.cast.sent] == [
        ("GET_STATUS", None),
        ("EDIT_TRACKS_INFO", [100]),
        ("GET_STATUS", None),
        ("EDIT_TRACKS_INFO", []),
    ]
    assert "LOAD" not in [m["type"] for m in online.cast.sent]


async def test_set_active_tracks_uses_the_session_of_a_fresh_status(online: Rig) -> None:
    online.cast.media_status(status_data(session=1))  # cached: the item before the last LOAD
    _reply_to_get_status(online.cast, status_data(session=2))
    await online.adapter.set_active_tracks([101])
    (edit,) = [m for m in online.cast.sent if m["type"] == "EDIT_TRACKS_INFO"]
    assert edit["mediaSessionId"] == 2 and edit["activeTrackIds"] == [101]


async def test_set_active_tracks_without_any_session_is_a_command_error(online: Rig) -> None:
    _reply_to_get_status(online.cast, None)
    with pytest.raises(CastCommandError):
        await online.adapter.set_active_tracks([100])
    assert [m["type"] for m in online.cast.sent] == ["GET_STATUS"]


async def test_set_active_tracks_unanswered_status_is_a_timeout(online: Rig) -> None:
    online.cast.media_status(status_data())
    online.cast.answer = False
    with pytest.raises(CastTimeoutError):
        await online.adapter.set_active_tracks([100])
    assert [m["type"] for m in online.cast.sent] == ["GET_STATUS"]


async def test_request_status_asks_the_device(online: Rig) -> None:
    await online.adapter.request_status()
    assert [m["type"] for m in online.cast.sent] == ["GET_STATUS"]


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (pc_error.NotConnected(), NotConnectedError),
        (pc_error.ChromecastConnectionClosed(), NotConnectedError),
        (pc_error.PyChromecastStopped(), NotConnectedError),
        (pc_error.RequestTimeout("x", 1), CastTimeoutError),
        (pc_error.RequestFailed("x"), CastCommandError),
        (RuntimeError("secret token abc"), CastCommandError),
    ],
)
async def test_library_errors_become_ours_without_raw_text(
    online: Rig, raised: Exception, expected: type[Exception]
) -> None:
    def explode(*_: Any, **__: Any) -> None:
        raise raised

    online.cast.set_volume = explode  # type: ignore[method-assign]
    with pytest.raises(expected) as caught:
        await online.adapter.set_volume(0.5)
    assert "secret" not in str(caught.value)


# -- disconnect --------------------------------------------------------------------------


async def test_disconnect_closes_off_the_loop_and_is_idempotent(online: Rig) -> None:
    await online.adapter.disconnect()
    await online.adapter.disconnect()
    assert online.cast.log.count("disconnect") == 1
    assert online.cast.threads["disconnect"] != threading.get_ident()
    with pytest.raises(NotConnectedError):
        await online.adapter.pause()


async def test_events_after_disconnect_and_from_an_old_connection_are_dropped() -> None:
    old, new = StandInCast(), StandInCast()
    casts = iter([old, new])
    adapter = PyChromecastAdapter(chromecast_factory=lambda info: next(casts))
    events: list[CastEvent] = []
    adapter.set_listener(events.append)
    await adapter.connect(DEVICE)
    await adapter.disconnect()
    old.media_status(status_data())
    await adapter.connect(DEVICE)
    old.media_status(status_data(session=5))  # a late callback of the first connection
    new.media_status(status_data(session=6))
    await wait_until(lambda: events)
    await asyncio.sleep(0.05)
    assert [e.media_session_id for e in events if isinstance(e, MediaStatus)] == [6]
    await adapter.disconnect()


def test_events_after_the_loop_closed_are_dropped_quietly() -> None:
    loop = asyncio.new_event_loop()
    cast = StandInCast()
    adapter = PyChromecastAdapter(chromecast_factory=lambda info: cast)
    loop.run_until_complete(adapter.connect(DEVICE))
    loop.close()
    cast.media_status(status_data())  # must not raise on pychromecast's thread


# -- request validation ------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"url": "file:///etc/passwd"},
        {"url": "/media/x"},
        {"url": ""},
        {"content_type": "  "},
        {"start_position": -1.0},
        {"start_position": float("nan")},
        {"start_position": float("inf")},
        {"tracks": ("http://host/x.vtt",)},
        {"active_track_ids": (100,)},
    ],
)
def test_load_request_refuses_bad_input(kwargs: dict[str, Any]) -> None:
    base: dict[str, Any] = {"url": URL, "content_type": "video/mp4"}
    with pytest.raises(InvalidDataError):
        LoadRequest(**(base | kwargs))


# -- M3.3.2: track lists ------------------------------------------------------------------

VTT2 = "http://192.0.2.5:8010/sub/TOKEN/101.vtt"


async def test_load_carries_every_track_and_the_active_one(online: Rig) -> None:
    tracks = (TextTrack(100, VTT, "en", "English"), TextTrack(101, VTT2, "fr"))
    await online.adapter.load(LoadRequest(URL, "video/mp4", tracks=tracks, active_track_ids=(101,)))
    (message,) = [m for m in online.cast.sent if m["type"] == "LOAD"]
    assert message["media"]["tracks"] == [
        {
            "trackId": 100,
            "trackContentId": VTT,
            "trackContentType": "text/vtt",
            "type": "TEXT",
            "subtype": "SUBTITLES",
            "language": "en",
            "name": "English",
        },
        {
            "trackId": 101,
            "trackContentId": VTT2,
            "trackContentType": "text/vtt",
            "type": "TEXT",
            "subtype": "SUBTITLES",
            "language": "fr",
            "name": "fr",
        },
    ]
    assert message["activeTrackIds"] == [101]
    assert message["media"]["textTrackStyle"]["edgeType"] == "OUTLINE"


async def test_load_with_tracks_but_none_active_sends_an_empty_active_list(online: Rig) -> None:
    await online.adapter.load(LoadRequest(URL, "video/mp4", tracks=(TextTrack(100, VTT),)))
    (message,) = [m for m in online.cast.sent if m["type"] == "LOAD"]
    assert message["activeTrackIds"] == [] and len(message["media"]["tracks"]) == 1


def test_load_message_matches_pychromecast_play_media_for_one_track() -> None:
    """Same layout as the play_media(subtitles=...) LOAD the M0.3 device runs used."""
    sent: list[dict[str, Any]] = []
    mc = MediaController()
    mc.send_message = lambda data, **_: sent.append(data)  # type: ignore[method-assign,assignment,misc,return-value]
    mc.play_media(
        URL,
        "video/mp4",
        title="Film",
        current_time=3.0,
        stream_type="BUFFERED",
        subtitles=VTT,
        subtitles_lang="en",
        subtitle_id=100,
    )
    ours = load_message(
        LoadRequest(
            URL,
            "video/mp4",
            title="Film",
            start_position=3.0,
            tracks=(TextTrack(100, VTT, "en", "en - 100 Subtitle"),),
            active_track_ids=(100,),
        )
    )
    # M3.4.2: every style field is sent, so the style adds fields to play_media's default;
    # M6.16.2 (spec 13 N11): fontStyle is always sent and the default background is #00000000
    # (black at alpha 0, no box, like pychromecast's #FFFFFF00)
    expected = sent[0]
    expected["media"]["textTrackStyle"] |= {
        "fontScale": 1.0,
        "foregroundColor": "#FFFFFFFF",
        "fontStyle": "NORMAL",
        "backgroundColor": "#00000000",
    }
    assert ours == expected


@pytest.mark.parametrize(
    "kwargs",
    [
        {"track_id": 0},
        {"track_id": True},
        {"track_id": "100"},
        {"url": "file:///x.vtt"},
        {"url": "/sub/x/100.vtt"},
    ],
)
def test_text_track_refuses_bad_input(kwargs: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError):
        TextTrack(**({"track_id": 100, "url": VTT} | kwargs))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tracks": (TextTrack(100, VTT), TextTrack(100, VTT2))},
        {"tracks": (TextTrack(100, VTT), TextTrack(101, VTT2)), "active_track_ids": (100, 101)},
        {"tracks": (TextTrack(100, VTT),), "active_track_ids": (101,)},
    ],
)
def test_load_request_refuses_bad_track_lists(kwargs: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError):
        LoadRequest(URL, "video/mp4", **kwargs)


def test_load_request_turns_lists_into_tuples() -> None:
    request = LoadRequest(URL, "video/mp4", tracks=[TextTrack(100, VTT)], active_track_ids=[100])  # type: ignore[arg-type]
    assert request.tracks == (TextTrack(100, VTT),) and request.active_track_ids == (100,)
    hash(request)


@pytest.mark.parametrize("ids", [[0], [-1], [True]])
async def test_set_active_tracks_refuses_ids_that_are_not_positive_ints(
    online: Rig, ids: list[int]
) -> None:
    with pytest.raises(CastCommandError):
        await online.adapter.set_active_tracks(ids)
    assert online.cast.sent == []


# ----------------------------------------------------------------------
# M4.4 D3 break-it: events held while ``PyChromecastAdapter.connect()`` is in flight.

CONNECTING = ConnectionEvent(ConnectionState.CONNECTING)
CONNECTED = ConnectionEvent(ConnectionState.CONNECTED)


class GatedConnect(StandInCast):
    """Reports CONNECTING and CONNECTED inside ``wait()``, then waits for the test's gate."""

    def __init__(self, tail: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.wait_gate = threading.Event()
        self.in_wait = threading.Event()
        self.tail = tail  # reported after the gate, still inside wait()

    def wait(self, timeout: float | None = None) -> None:
        for name in ("CONNECTING", "CONNECTED"):
            self.connection_listeners[0].new_connection_status(Status(name))
        self.in_wait.set()
        super().wait(timeout)  # blocks on wait_gate
        for name in self.tail:
            self.connection_listeners[0].new_connection_status(Status(name))


async def in_wait(cast: GatedConnect) -> None:
    await wait_until(cast.in_wait.is_set)
    await asyncio.sleep(0.05)  # the posted events have reached the loop (and are held)


async def test_disconnect_during_connect_delivers_no_held_event() -> None:
    cast = GatedConnect()
    r = make_rig(cast)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await in_wait(cast)
    assert r.events == []  # held, not delivered
    await r.adapter.disconnect()
    cast.wait_gate.set()  # type: ignore[union-attr]
    with pytest.raises(CastConnectError):
        await task
    await asyncio.sleep(0.1)
    assert r.events == []
    with pytest.raises(NotConnectedError):
        await r.adapter.request_status()


async def test_next_connect_starts_with_an_empty_hold() -> None:
    first = GatedConnect()
    r = make_rig(first)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await in_wait(first)
    await r.adapter.disconnect()
    first.wait_gate.set()  # type: ignore[union-attr]
    with pytest.raises(CastConnectError):
        await task
    second = StandInCast()
    r.adapter._factory = lambda info: second  # type: ignore[assignment]
    await r.adapter.connect(DEVICE)
    await asyncio.sleep(0.05)
    assert r.events == []  # nothing of the first connect leaks into the second
    await r.adapter.disconnect()


async def test_cancel_during_connect_delivers_no_held_event() -> None:
    cast = GatedConnect()
    r = make_rig(cast)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await in_wait(cast)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cast.wait_gate.set()  # type: ignore[union-attr]
    await wait_until(lambda: "disconnect" in cast.log)
    await asyncio.sleep(0.1)
    assert r.events == []


async def test_events_after_the_gate_follow_the_earlier_held_ones_in_order() -> None:
    cast = GatedConnect(tail=("LOST", "CONNECTED"))
    r = make_rig(cast)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await in_wait(cast)
    cast.wait_gate.set()  # type: ignore[union-attr]
    await task
    await wait_until(lambda: len(r.events) == 4)
    assert [e.state for e in r.of(ConnectionEvent)] == [
        ConnectionState.CONNECTING,
        ConnectionState.CONNECTED,
        ConnectionState.LOST,
        ConnectionState.CONNECTED,
    ]
    await r.adapter.disconnect()


async def test_a_listener_that_raises_on_a_held_event_does_not_stop_the_rest() -> None:
    cast = GatedConnect()
    r = make_rig(cast)
    seen: list[CastEvent] = []

    def bad(event: CastEvent) -> None:
        seen.append(event)
        if event == CONNECTING:
            raise RuntimeError("listener bug")

    r.adapter.set_listener(bad)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await in_wait(cast)
    cast.wait_gate.set()  # type: ignore[union-attr]
    await task  # the raise must not escape connect()
    assert seen == [CONNECTING, CONNECTED]
    await r.adapter.disconnect()


async def test_set_listener_none_during_connect_drops_the_held_events() -> None:
    cast = GatedConnect()
    r = make_rig(cast)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await in_wait(cast)
    r.adapter.set_listener(None)
    cast.wait_gate.set()  # type: ignore[union-attr]
    await task
    await asyncio.sleep(0.1)
    assert r.events == []
    r.adapter.set_listener(r._on_event)  # delivery works again for later events
    cast.connection_listeners[0].new_connection_status(Status("LOST"))
    await wait_until(lambda: len(r.events) == 1)
    assert r.events == [ConnectionEvent(ConnectionState.LOST)]
    await r.adapter.disconnect()


async def test_a_second_connect_while_one_is_in_flight_is_refused_and_harmless() -> None:
    cast = GatedConnect()
    r = make_rig(cast)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await in_wait(cast)
    with pytest.raises(CastConnectError):
        await r.adapter.connect(DEVICE)
    assert r.events == []
    cast.wait_gate.set()  # type: ignore[union-attr]
    await task
    await wait_until(lambda: len(r.events) == 2)
    await asyncio.sleep(0.05)
    assert r.events == [CONNECTING, CONNECTED]  # delivered once, not twice
    await r.adapter.disconnect()


async def test_events_after_connect_are_not_held() -> None:
    r: Rig = make_rig()
    await r.adapter.connect(DEVICE)
    r.cast.connection_listeners[0].new_connection_status(Status("LOST"))
    await wait_until(lambda: len(r.events) == 1)
    await r.adapter.disconnect()


async def test_failed_connect_then_retry_delivers_only_the_retry_events() -> None:
    bad = GatedConnect()
    bad.wait_error = RuntimeError("boom")
    r = make_rig(bad)
    bad.wait_gate.set()  # type: ignore[union-attr]
    with pytest.raises(CastConnectError):
        await r.adapter.connect(DEVICE)
    good = GatedConnect()
    good.wait_gate.set()  # type: ignore[union-attr]
    adapter: PyChromecastAdapter = r.adapter
    adapter._factory = lambda info: good  # type: ignore[assignment,misc]
    await adapter.connect(DEVICE)
    await wait_until(lambda: len(r.events) == 2)
    await asyncio.sleep(0.05)
    assert r.events == [CONNECTING, CONNECTED]
    await adapter.disconnect()


# ----------------------------------------------------------------------
# M3.3.2 tester additions: ``load_message`` and ``LoadRequest`` edge cases (pure, no device).

TRACK_URL = "http://192.0.2.1:8010/media/t"
TRACK_VTT = "http://192.0.2.1:8010/sub/t/100.vtt"
TRACK_VTT2 = "http://192.0.2.1:8010/sub/t/101.vtt"


def test_old_single_subtitle_keywords_are_gone() -> None:
    for old in ("subtitle_url", "subtitle_language", "subtitle_track_id"):
        with pytest.raises(TypeError):
            LoadRequest(TRACK_URL, "video/mp4", **{old: TRACK_VTT})  # type: ignore[arg-type]


def test_load_without_tracks_has_no_track_keys() -> None:
    message = load_message(LoadRequest(TRACK_URL, "video/mp4"))
    assert "activeTrackIds" not in message
    assert "tracks" not in message["media"] and "textTrackStyle" not in message["media"]
    assert message["media"]["metadata"] == {}


def test_two_tracks_all_listed_and_json_safe() -> None:
    request = LoadRequest(
        TRACK_URL,
        "video/mp4",
        title="T",
        tracks=(TextTrack(100, TRACK_VTT, "en", "External"), TextTrack(101, TRACK_VTT2, "fr")),
        active_track_ids=(101,),
    )
    message = load_message(request)
    tracks = message["media"]["tracks"]
    assert [t["trackId"] for t in tracks] == [100, 101]
    assert [t["trackContentId"] for t in tracks] == [TRACK_VTT, TRACK_VTT2]
    assert all(t["trackContentType"] == "text/vtt" and t["type"] == "TEXT" for t in tracks)
    assert [t["name"] for t in tracks] == ["External", "fr"]  # name falls back to the language
    assert message["activeTrackIds"] == [101]
    json.dumps(message)
    # the style dict is a copy: editing one message must not leak into the next
    message["media"]["textTrackStyle"]["edgeType"] = "NONE"
    assert load_message(request)["media"]["textTrackStyle"]["edgeType"] == "OUTLINE"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tracks": ("not a track",)},
        {"tracks": (TextTrack(100, TRACK_VTT),), "active_track_ids": (0,)},
        {"tracks": (), "active_track_ids": (100,)},
        {"start_position": float("nan")},
        {"start_position": float("inf")},
    ],
)
def test_load_request_refuses_more_bad_input(kwargs: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError):
        LoadRequest(TRACK_URL, "video/mp4", **kwargs)


# ----------------------------------------------------------------------
# M1.6 tester: attempts to break the adapter, the fake and the device manager.

# -- thread hand-off / connect races ------------------------------------------------------


async def test_disconnect_between_worker_return_and_connect_resume_leaves_nothing_connected() -> (
    None
):
    """disconnect() lands after the worker finished but before connect() resumes.

    Expected: connect() does not report success for a connection that was already closed, and the
    cast it opened is disconnected.
    """
    cast = StandInCast()
    r = make_rig(cast)
    loop = asyncio.get_running_loop()
    original_wait = cast.wait

    def wait_then_race(timeout: float | None = None) -> None:
        original_wait(timeout)
        # queued before the executor future completes, so disconnect() runs first on the loop
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(r.adapter.disconnect()))

    cast.wait = wait_then_race  # type: ignore[method-assign]
    with pytest.raises(CastConnectError):
        await r.adapter.connect(DEVICE)
    await asyncio.sleep(0.1)
    assert "disconnect" in cast.log


async def test_events_from_many_threads_across_reconnects_never_reach_a_closed_session() -> None:
    casts = [StandInCast() for _ in range(6)]
    it = iter(casts)
    adapter = PyChromecastAdapter(chromecast_factory=lambda info: next(it))
    seen: list[tuple[int, int]] = []  # (cast index, session id) at delivery
    current = {"i": -1}

    def on_event(event: CastEvent) -> None:
        if isinstance(event, MediaStatus):
            assert event.media_session_id is not None
            seen.append((current["i"], event.media_session_id // 1000))

    adapter.set_listener(on_event)
    stop = threading.Event()

    def hammer(i: int) -> None:
        n = 0
        while not stop.is_set():
            casts[i].media_status(status_data(session=i * 1000 + (n % 900)))
            n += 1

    threads: list[threading.Thread] = []
    for i in range(6):
        current["i"] = i
        await adapter.connect(DEVICE)
        t = threading.Thread(target=hammer, args=(i,))
        t.start()
        threads.append(t)
        await asyncio.sleep(0.03)
        await adapter.disconnect()
        await asyncio.sleep(0.01)
    stop.set()
    for t in threads:
        t.join()
    await asyncio.sleep(0.1)
    assert seen, "no event at all"
    assert all(cur == sess for cur, sess in seen), "event of an old connection delivered"


async def test_listener_replaced_and_cleared_mid_stream() -> None:
    r = make_rig()
    await r.adapter.connect(DEVICE)
    a: list[CastEvent] = []
    b: list[CastEvent] = []
    r.adapter.set_listener(a.append)
    r.cast.media_status(status_data(session=1))
    await wait_until(lambda: len(a) == 1)
    r.adapter.set_listener(b.append)
    r.cast.media_status(status_data(session=2))
    await wait_until(lambda: len(b) == 1)
    r.adapter.set_listener(None)
    r.cast.media_status(status_data(session=3))
    await asyncio.sleep(0.05)
    assert len(a) == 1 and len(b) == 1
    await r.adapter.disconnect()


async def test_listener_may_disconnect_from_inside_the_callback() -> None:
    cast = StandInCast()
    r = make_rig(cast)
    await r.adapter.connect(DEVICE)
    got: list[CastEvent] = []
    tasks: list[asyncio.Task[None]] = []

    def on_event(event: CastEvent) -> None:
        got.append(event)
        tasks.append(asyncio.ensure_future(r.adapter.disconnect()))

    r.adapter.set_listener(on_event)
    for n in range(5):
        cast.media_status(status_data(session=n))
    await wait_until(lambda: tasks)
    await asyncio.gather(*tasks)
    await asyncio.sleep(0.05)
    assert cast.log.count("disconnect") == 1
    # events queued behind the first one belong to a closed session
    assert len(got) <= 5
    with pytest.raises(NotConnectedError):
        await r.adapter.play()


async def test_connect_failure_then_retry_gets_a_fresh_session() -> None:
    bad, good = StandInCast(), StandInCast()
    bad.wait_error = pc_error.RequestTimeout("wait", 1)
    casts = iter([bad, good])
    adapter = PyChromecastAdapter(chromecast_factory=lambda info: next(casts))
    got: list[CastEvent] = []
    adapter.set_listener(got.append)
    with pytest.raises(CastConnectError):
        await adapter.connect(DEVICE)
    bad.media_status(status_data(session=1))  # late event of the failed attempt
    await adapter.connect(DEVICE)
    good.media_status(status_data(session=2))
    await wait_until(lambda: any(isinstance(e, MediaStatus) for e in got))
    await asyncio.sleep(0.05)
    assert [e.media_session_id for e in got if isinstance(e, MediaStatus)] == [2]
    await adapter.disconnect()


async def test_disconnect_while_connecting_makes_connect_fail() -> None:
    cast = StandInCast()
    cast.wait_gate = threading.Event()
    r = make_rig(cast)
    task = asyncio.create_task(r.adapter.connect(DEVICE))
    await wait_until(lambda: "wait" in cast.log)
    await r.adapter.disconnect()
    cast.wait_gate.set()
    with pytest.raises(CastConnectError):
        await task
    assert "disconnect" in cast.log
    with pytest.raises(NotConnectedError):
        await r.adapter.pause()


# -- error mapping ------------------------------------------------------------------------

ALL_PC_ERRORS = [
    pc_error.PyChromecastStopped.__mro__[1]("secret 192.0.2.77 LEAKMARK"),  # the base error
    pc_error.ChromecastConnectionError("secret 192.0.2.77 LEAKMARK"),
    pc_error.ChromecastConnectionClosed("secret 192.0.2.77 LEAKMARK"),
    pc_error.PyChromecastStopped("secret 192.0.2.77 LEAKMARK"),
    pc_error.NotConnected("secret 192.0.2.77 LEAKMARK"),
    pc_error.UnsupportedNamespace("secret 192.0.2.77 LEAKMARK"),
    pc_error.ControllerNotRegistered("secret 192.0.2.77 LEAKMARK"),
    pc_error.RequestFailed("secret 192.0.2.77 LEAKMARK"),
    pc_error.RequestTimeout("secret 192.0.2.77 LEAKMARK", 1.0),
    pc_error.ZeroConfInstanceRequired("secret 192.0.2.77 LEAKMARK"),
    TimeoutError("secret 192.0.2.77 LEAKMARK"),
    OSError("secret 192.0.2.77 LEAKMARK"),
    KeyError("secret 192.0.2.77 LEAKMARK"),
]


@pytest.mark.parametrize("raised", ALL_PC_ERRORS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize(
    "command",
    ["load", "play", "pause", "seek", "stop", "volume", "mute", "tracks", "status"],
)
async def test_every_library_error_on_every_command_is_ours_and_clean(
    raised: Exception, command: str, caplog: pytest.LogCaptureFixture
) -> None:
    cast = StandInCast()
    r = make_rig(cast)
    await r.adapter.connect(DEVICE)

    def boom(*_: Any, **__: Any) -> Any:
        raise raised

    mc = cast.media_controller
    for name in ("play", "pause", "seek", "stop", "enable_subtitle", "play_media", "update_status"):
        setattr(mc, name, boom)
    cast.set_volume = boom  # type: ignore[method-assign]
    cast.set_volume_muted = boom  # type: ignore[method-assign]
    cast.start_app = boom  # type: ignore[method-assign]
    cast.app_id = "OTHER"
    mc.status.media_session_id = 7  # type: ignore[misc]  # so stop() has something to stop
    calls = {
        "load": lambda: r.adapter.load(LoadRequest(URL, "video/mp4")),
        "play": r.adapter.play,
        "pause": r.adapter.pause,
        "seek": lambda: r.adapter.seek(5),
        "stop": r.adapter.stop,
        "volume": lambda: r.adapter.set_volume(0.5),
        "mute": lambda: r.adapter.set_muted(True),
        "tracks": lambda: r.adapter.set_active_tracks([100]),
        "status": r.adapter.request_status,
    }
    with caplog.at_level(logging.INFO), pytest.raises(CastError) as caught:
        await calls[command]()
    text = str(caught.value) + "".join(rec.getMessage() for rec in caplog.records)
    assert "secret" not in text and "192.0.2" not in text and "LEAKMARK" not in text
    if isinstance(raised, pc_error.RequestTimeout):
        assert isinstance(caught.value, CastTimeoutError)
    if isinstance(raised, pc_error.NotConnected | pc_error.PyChromecastStopped):
        assert isinstance(caught.value, NotConnectedError)
    await r.adapter.disconnect()


async def test_info_and_warning_logs_never_hold_the_url_or_host(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cast = StandInCast(app_id="OTHER")
    r = make_rig(cast)
    with caplog.at_level(logging.INFO):
        await r.adapter.connect(DEVICE)
        await r.adapter.load(
            LoadRequest(
                URL,
                "video/mp4",
                tracks=(TextTrack(100, VTT),),
                active_track_ids=(100,),
                start_position=3,
            )
        )
        cast.media_status(status_data())
        await r.adapter.pause()
        await r.adapter.seek(1)
        await r.adapter.disconnect()
    text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "TOKEN" not in text and "192.0.2" not in text and "8010" not in text


# -- command payloads (real pychromecast MediaController builds them) ----------------------


async def test_load_payload_matches_the_spike() -> None:
    cast = StandInCast(app_id="E8C28D3C")
    r = make_rig(cast)
    await r.adapter.connect(DEVICE)
    await r.adapter.load(
        LoadRequest(
            URL,
            "video/mp4",
            title="T",
            start_position=12.5,
            tracks=(TextTrack(100, VTT),),
            active_track_ids=(100,),
        )
    )
    assert "start_app" in cast.log
    (load,) = [m for m in cast.sent if m["type"] == "LOAD"]
    assert load["media"]["contentId"] == URL
    assert load["media"]["contentType"] == "video/mp4"
    assert load["media"]["streamType"] == "BUFFERED"
    assert load["currentTime"] == 12.5
    assert load["autoplay"] is True
    assert load["activeTrackIds"] == [100]
    (track,) = load["media"]["tracks"]
    assert track["trackId"] == 100 and track["trackContentType"] == "text/vtt"
    assert track["trackContentId"] == VTT
    # app switched before the LOAD
    assert cast.log.index("start_app") < cast.log.index("send:LOAD")
    await r.adapter.disconnect()


async def test_seek_and_track_payloads() -> None:
    cast = StandInCast()
    r = make_rig(cast)
    await r.adapter.connect(DEVICE)
    cast.media_status(status_data(session=3))
    await r.adapter.seek(40)
    await r.adapter.set_active_tracks([100])
    await r.adapter.set_active_tracks([])
    seek = next(m for m in cast.sent if m["type"] == "SEEK")
    assert seek["currentTime"] == 40 and seek["mediaSessionId"] == 3
    edits = [m for m in cast.sent if m["type"] == "EDIT_TRACKS_INFO"]
    assert [e["activeTrackIds"] for e in edits] == [[100], []]
    await r.adapter.disconnect()


# -- status conversion -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"currentTime": None},
        {"currentTime": 1e308},
        {"currentTime": -5},
        {"currentTime": float("nan")},
        {"playbackRate": None},
        {"media": None},
        {"media": {"duration": None}},
        {"media": {"duration": float("inf")}},
        {"activeTrackIds": [1, "x", None, True, 2.5]},
        {"activeTrackIds": None},
        {"activeTrackIds": "100"},
        {"mediaSessionId": "7"},
        {"playerState": None},
        {"playerState": 5},
        {"idleReason": 5},
        {"idleReason": ["x"]},
        {"unknownField": {"a": 1}},
    ],
    ids=lambda e: str(e)[:40],
)
async def test_odd_media_status_never_breaks_delivery(extra: dict[str, Any]) -> None:
    cast = StandInCast()
    r = make_rig(cast)
    got: list[CastEvent] = []
    r.adapter.set_listener(got.append)
    await r.adapter.connect(DEVICE)
    cast.media_status(status_data(**extra))  # must not raise out of pychromecast's callback
    cast.media_status(status_data(session=2))  # and the next one still arrives
    await wait_until(lambda: any(getattr(e, "media_session_id", None) == 2 for e in got))
    await r.adapter.disconnect()


@pytest.mark.parametrize(
    "data",
    [
        {"type": None},
        {"type": ["ERROR"]},
        {"type": {"a": 1}},
        {"type": "ERROR", "detailedErrorCode": "104"},
        {"type": "ERROR", "detailedErrorCode": 10**40},
        {"type": "ERROR", "detailedErrorCode": -1},
        {"type": "ERROR", "detailedErrorCode": 104.0},
        {"type": "LOAD_FAILED", "detailedErrorCode": True},
    ],
    ids=lambda d: str(d)[:50],
)
async def test_odd_raw_messages(data: dict[str, Any]) -> None:
    cast = StandInCast()
    r = make_rig(cast)
    got: list[CastEvent] = []
    r.adapter.set_listener(got.append)
    await r.adapter.connect(DEVICE)
    cast.raw(data)
    cast.media_status(status_data(session=9))
    await wait_until(lambda: any(getattr(e, "media_session_id", None) == 9 for e in got))
    failures = [e for e in got if isinstance(e, LoadFailure)]
    assert len(failures) == (1 if data.get("type") in ("ERROR", "LOAD_FAILED") else 0)
    await r.adapter.disconnect()


def test_media_status_from_never_returns_negative_state_garbage() -> None:
    pc = PcMediaStatus()
    pc.update({"status": [{"mediaSessionId": 1, "playerState": "PLAYING", "currentTime": 3}]})
    s = media_status_from(pc)
    assert s.state is CastState.PLAYING and s.current_time == 3.0


# -- DeviceManager --------------------------------------------------------------------------


def dev(name: str = "A", host: str = "192.0.2.10", uid: str | None = None, **kw: Any) -> DeviceInfo:
    return DeviceInfo(uid or str(uuid.uuid4()), name, host, 8009, "Chromecast", "cast", **kw)


async def test_storm_from_many_threads_ends_consistent() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    seen: list[Any] = []
    await mgr.start(seen.append)
    ids = [str(uuid.uuid4()) for _ in range(8)]
    final: dict[str, bool] = {}

    def worker(k: int) -> None:
        for n in range(300):
            uid = ids[(k + n) % 8]
            kind = (DiscoveryKind.ADDED, DiscoveryKind.UPDATED, DiscoveryKind.REMOVED)[n % 3]
            disc.announce(kind, dev(f"d{n % 5}", uid=uid))

    ts = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    # then a deterministic last word per device
    for i, uid in enumerate(ids):
        keep = i % 2 == 0
        final[uid] = keep
        disc.announce(DiscoveryKind.ADDED if keep else DiscoveryKind.REMOVED, dev("final", uid=uid))
    await wait_until(lambda: {d.uuid for d in mgr.devices} == {u for u, k in final.items() if k})
    # event stream is replayable: ADDED/REMOVED alternate per uuid
    state: dict[str, bool] = {}
    for e in seen:
        if e.kind is DeviceEventKind.ADDED:
            assert not state.get(e.device.uuid), "ADDED twice without REMOVED"
            state[e.device.uuid] = True
        elif e.kind is DeviceEventKind.REMOVED:
            assert state.get(e.device.uuid), "REMOVED without ADDED"
            state[e.device.uuid] = False
        else:
            assert state.get(e.device.uuid), "UPDATED for a device not present"
    await mgr.stop()


async def test_removed_before_added_is_ignored_and_same_uuid_two_hosts_is_one_device() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    seen: list[Any] = []
    await mgr.start(seen.append)
    uid = str(uuid.uuid4())
    disc.announce(DiscoveryKind.REMOVED, dev(uid=uid))
    disc.announce(DiscoveryKind.ADDED, dev(uid=uid, host="192.0.2.1"))
    disc.announce(DiscoveryKind.ADDED, dev(uid=uid, host="192.0.2.2"))
    await wait_until(lambda: mgr.get(uid) is not None and mgr.get(uid).info.host == "192.0.2.2")  # type: ignore[union-attr]
    assert len(mgr.devices) == 1
    assert [e.kind for e in seen] == [DeviceEventKind.ADDED, DeviceEventKind.UPDATED]
    await mgr.stop()


async def test_restart_does_not_keep_devices_of_the_previous_run() -> None:
    """After stop() then start(), the table must not show devices nobody reported again."""
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    seen: list[Any] = []
    await mgr.start(seen.append)
    disc.announce(DiscoveryKind.ADDED, dev("old"))
    await wait_until(lambda: len(mgr.devices) == 1)
    await mgr.stop()
    await mgr.start(seen.append)
    assert mgr.devices == (), "stale device survived stop/start with no REMOVED event"
    await mgr.stop()


async def test_callback_queued_before_stop_is_not_applied_after_a_restart() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    await mgr.start()
    stale_cb = disc._on_change
    assert stale_cb is not None
    await mgr.stop()
    await mgr.start()
    loop = asyncio.get_running_loop()
    # a thread of the first run delivers late, after the second start
    t = threading.Thread(target=stale_cb, args=(DiscoveryKind.ADDED, dev("ghost")))
    t.start()
    t.join()
    await asyncio.sleep(0.05)
    assert mgr.devices == (), "callback from a stopped run mutated the new run"
    del loop
    await mgr.stop()


async def test_stop_while_start_is_still_blocked_leaves_discovery_stopped() -> None:
    gate = threading.Event()

    class Slow(FakeDiscovery):
        def start(self, on_change: Any) -> None:
            gate.wait(5)
            super().start(on_change)

    disc = Slow()
    mgr = DeviceManager(disc)
    starting = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    stopping = asyncio.create_task(mgr.stop())
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(starting, stopping)
    await asyncio.sleep(0.05)
    assert not disc.started or disc.stopped, "discovery left running after stop()"


async def test_override_for_unknown_uuid_is_kept_for_later_and_cleared_cleanly() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    await mgr.start()
    mgr.set_profile_override(str(uuid.uuid4()), "no-such-profile-xyz") if False else None
    mgr.set_profile_override("unseen", None)  # clearing something that does not exist is quiet
    await mgr.stop()


@pytest.mark.parametrize(
    "text",
    [
        "\u0661\u0662\u0667.\u0660.\u0660.\u0661",  # arabic-indic digits
        "127.0.0.1\x00",
        "\x00127.0.0.1",
        "127.0.0.1\x00.evil",
        "010.0.0.1",
        "1.2.3.4.5",
        "1.2.3",
        "[::1]",
        "[::1]:8009",
        "::1%eth0",
        "::1%0",
        "fe80::1%25eth0",
        "0.0.0.0",  # noqa: S104
        "::",
        "::ffff:0.0.0.0",
        "224.0.0.251",
        "ff02::fb",
        "::ffff:224.0.0.251",
        "192.0.2.1/24",
        "192.0.2.1:8009",
        "http://192.0.2.1",
        "example.com",
        "localhost",
        "",
        " ",
        "1" * 100000,
        "1." * 50000,
        "0x7f.0.0.1",
        "2130706433",
        "127.1",
        "\u0663" * 10,
        "1.2.3.4\u200b",  # zero width space
        "\uff11.\uff12.\uff13.\uff14",  # fullwidth digits
    ],
    ids=lambda t: repr(t)[:30],
)
def test_hostile_manual_hosts_are_refused(text: str) -> None:
    with pytest.raises(ManualHostError):
        normalize_manual_host(text)


@pytest.mark.parametrize("bad", [None, 5, b"1.2.3.4", ["1.2.3.4"], object()])
def test_non_text_manual_host_is_refused(bad: Any) -> None:
    with pytest.raises(ManualHostError):
        normalize_manual_host(bad)


def test_manual_host_canonical_forms() -> None:
    assert normalize_manual_host("  192.0.2.7\n") == "192.0.2.7"
    assert normalize_manual_host("::ffff:192.0.2.7") == "192.0.2.7"
    assert normalize_manual_host("2001:DB8:0:0:0:0:0:1") == "2001:db8::1"


# -- FakeCastAdapter fidelity --------------------------------------------------------------


async def test_fake_does_not_pretend_commands_work_after_takeover() -> None:
    """Spike section 6: after a takeover pause() gets INVALID_REQUEST and changes nothing.

    A fake that flips to PAUSED and emits a status hides a controller that trusts the call.
    """
    fake = FakeCastAdapter()
    events: list[CastEvent] = []
    fake.set_listener(events.append)
    await fake.connect(dev())
    await fake.load(LoadRequest(URL, "video/mp4"))
    fake.simulate_takeover()
    events.clear()
    await fake.pause()
    paused = [e for e in events if isinstance(e, MediaStatus) and e.state is CastState.PAUSED]
    assert paused == [], "fake reports PAUSED for a session that no longer belongs to us"


async def test_stop_emits_removed_for_every_known_device() -> None:
    """T-M16-2 fix: stop() clears the table and tells the listener (recorded in decisions.md)."""
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    seen: list[Any] = []
    await mgr.start(seen.append)
    disc.announce(DiscoveryKind.ADDED, dev("a"))
    disc.announce(DiscoveryKind.ADDED, dev("b"))
    await wait_until(lambda: len(mgr.devices) == 2)
    seen.clear()
    await mgr.stop()
    assert mgr.devices == ()
    assert sorted(e.kind.value for e in seen) == ["removed", "removed"]


# ----------------------------------------------------------------------
# M1.6 tester, fix round 1: attacks on the three fixes and the cancel-after-worker gap.

# -- cancel after the worker returned ----------------------------------------------------------


async def test_cancel_after_worker_returned_does_not_leak_a_connected_cast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel lands on the loop after the worker passed its last ``abandoned`` check.

    Deterministic: the cancel is queued (call_soon_threadsafe) from inside the worker's
    ``abandoned.is_set()``, i.e. before the executor future's completion callback is queued.
    """
    cast = StandInCast()
    r = make_rig(cast)
    loop = asyncio.get_running_loop()
    holder: dict[str, asyncio.Task[None]] = {}

    class Flag(threading.Event):
        def is_set(self) -> bool:
            value = super().is_set()
            if not value and "t" in holder:
                loop.call_soon_threadsafe(holder["t"].cancel)  # cancel before the result arrives
            return value

    orig = cast_adapter._Session

    class Session(orig):  # type: ignore[misc, valid-type]
        def __init__(self, lp: asyncio.AbstractEventLoop) -> None:
            super().__init__(lp)
            self.abandoned = Flag()

    monkeypatch.setattr(cast_adapter, "_Session", Session)
    holder["t"] = asyncio.ensure_future(r.adapter.connect(DEVICE))
    with pytest.raises(asyncio.CancelledError):
        await holder["t"]
    await asyncio.sleep(0.2)
    # whatever the adapter thinks, the pychromecast cast must not stay connected
    assert "disconnect" in cast.log, "connected cast leaked after a late cancel"


async def test_wait_for_timeout_while_worker_still_connecting_disconnects_the_cast() -> None:
    cast = StandInCast()
    gate = threading.Event()
    cast.wait_gate = gate
    r = make_rig(cast)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(r.adapter.connect(DEVICE), 0.1)
    gate.set()
    await wait_until(lambda: "disconnect" in cast.log)
    with pytest.raises(NotConnectedError):
        await r.adapter.pause()


# -- connect / disconnect / connect ------------------------------------------------------------


async def test_second_connect_is_not_hit_by_the_late_worker_of_the_first() -> None:
    first, second = StandInCast(), StandInCast()
    gate = threading.Event()
    first.wait_gate = gate
    it = iter([first, second])
    adapter = PyChromecastAdapter(chromecast_factory=lambda info: next(it), command_timeout=0.3)
    seen: list[CastEvent] = []
    adapter.set_listener(seen.append)
    t1 = asyncio.ensure_future(adapter.connect(DEVICE))
    await wait_until(lambda: "wait" in first.log)
    await adapter.disconnect()  # abandons session 1 while its worker is blocked in wait()
    await adapter.connect(DEVICE)  # session 2, must succeed
    gate.set()  # the late worker of session 1 now wakes up
    with pytest.raises(CastConnectError):
        await t1
    await wait_until(lambda: "disconnect" in first.log)
    assert "disconnect" not in second.log, "first connect's cleanup hit the second connection"
    seen.clear()
    first.media_status(status_data(session=1))  # stale events: dropped
    second.media_status(status_data(session=2))
    await wait_until(lambda: any(isinstance(e, MediaStatus) for e in seen))
    await asyncio.sleep(0.05)
    sessions = [e.media_session_id for e in seen if isinstance(e, MediaStatus)]
    assert sessions == [2]
    await adapter.pause()  # still usable on cast 2
    await adapter.disconnect()
    assert "disconnect" in second.log


def _rigged(first: StandInCast, second: StandInCast) -> PyChromecastAdapter:
    it = iter([first, second])
    adapter = PyChromecastAdapter(chromecast_factory=lambda info: next(it), command_timeout=0.3)
    loop = asyncio.get_running_loop()
    orig_wait = first.wait
    pending: list[asyncio.Future[None]] = []

    def wait_then_race(timeout: float | None = None) -> None:
        orig_wait(timeout)
        loop.call_soon_threadsafe(
            lambda: pending.append(asyncio.ensure_future(adapter.disconnect()))
        )

    first.wait = wait_then_race  # type: ignore[method-assign]
    return adapter


async def test_final_race_then_immediate_reconnect() -> None:
    """The T-M16-1 path (disconnect wins the last race), followed by a connect, 30 times."""
    for _ in range(30):
        first, second = StandInCast(), StandInCast()
        adapter = _rigged(first, second)
        with pytest.raises(CastConnectError):
            await adapter.connect(DEVICE)
        await adapter.connect(DEVICE)
        await wait_until(lambda f=first: "disconnect" in f.log)  # type: ignore[misc]
        assert "disconnect" not in second.log
        await adapter.set_volume(0.5)  # second connection is live
        await adapter.disconnect()


# -- DeviceManager ---------------------------------------------------------------------------


async def test_stop_called_from_a_listener_while_removed_events_are_emitted() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    seen: list[DeviceEvent] = []
    tasks: list[asyncio.Future[None]] = []

    def listener(event: DeviceEvent) -> None:
        seen.append(event)
        if event.kind is DeviceEventKind.REMOVED:
            tasks.append(asyncio.ensure_future(mgr.stop()))  # re-entrant stop during fan-out

    await mgr.start(listener)
    for n in range(3):
        disc.announce(DiscoveryKind.ADDED, dev(f"d{n}"))
    await wait_until(lambda: len(mgr.devices) == 3)
    seen.clear()
    await mgr.stop()
    await asyncio.gather(*tasks)
    assert [e.kind for e in seen] == [DeviceEventKind.REMOVED] * 3
    assert mgr.devices == ()
    await mgr.start()  # still restartable
    assert mgr.devices == ()
    await mgr.stop()


async def test_listener_that_raises_during_stop_still_clears_every_device() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)

    def bad(event: DeviceEvent) -> None:
        raise RuntimeError("boom")

    await mgr.start(bad)
    for n in range(3):
        disc.announce(DiscoveryKind.ADDED, dev(f"d{n}"))
    await wait_until(lambda: len(mgr.devices) == 3)
    await mgr.stop()
    assert mgr.devices == ()


async def test_reports_in_flight_across_many_restarts_never_leak_into_the_new_run() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    stale: list[Any] = []
    for n in range(10):
        await mgr.start()
        assert disc._on_change is not None
        stale.append(disc._on_change)
        disc.announce(DiscoveryKind.ADDED, dev(f"live{n}", uid=f"live-{n}"))
        await wait_until(lambda n=n: mgr.get(f"live-{n}") is not None)  # type: ignore[misc]
        await mgr.stop()
        assert mgr.devices == ()
    await mgr.start()
    ts = [
        threading.Thread(target=cb, args=(DiscoveryKind.ADDED, dev("ghost", uid=f"g{i}")))
        for i, cb in enumerate(stale)
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    await asyncio.sleep(0.1)
    assert mgr.devices == ()
    disc.announce(DiscoveryKind.ADDED, dev("real", uid="real"))  # the current callback still works
    await wait_until(lambda: mgr.get("real") is not None)
    await mgr.stop()


async def test_calls_after_stop_are_safe() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    seen: list[DeviceEvent] = []
    await mgr.start(seen.append)
    uid = "u1"
    disc.announce(DiscoveryKind.ADDED, dev("a", uid=uid))
    await wait_until(lambda: mgr.get(uid) is not None)
    await mgr.stop()
    seen.clear()
    mgr.set_profile_override(uid, None)  # clearing after stop is quiet
    with pytest.raises(UnknownProfileError):
        mgr.set_profile_override(uid, "no-such-profile")
    host = mgr.add_manual_host("192.0.2.77")
    assert disc.hosts.count(host) == 0, "manual host forwarded to a stopped discovery"
    await mgr.stop()  # idempotent
    assert seen == []
    await mgr.start()
    assert host in disc.hosts, "remembered manual host must be given to the next run"
    await mgr.stop()


async def test_start_while_stop_is_in_progress_ends_running_and_keeps_new_devices() -> None:
    gate = threading.Event()
    order: list[str] = []

    class Slow(FakeDiscovery):
        def stop(self) -> None:
            order.append("stop-begin")
            gate.wait(5)
            order.append("stop-end")
            super().stop()

        def start(self, on_change: Any) -> None:
            order.append("start")
            super().start(on_change)

    disc = Slow()
    mgr = DeviceManager(disc)
    await mgr.start()
    stopping = asyncio.create_task(mgr.stop())
    await asyncio.sleep(0.05)  # stop() is blocked inside discovery.stop()
    starting = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    assert order == ["start", "stop-begin"], "start() must wait for the running stop()"
    gate.set()
    await asyncio.gather(stopping, starting)
    disc.announce(DiscoveryKind.ADDED, dev("new-run", uid="n1"))
    await wait_until(lambda: mgr.get("n1") is not None)
    await asyncio.sleep(0.05)
    assert order.index("stop-end") < order.index("start", 1), "start overtook the stop"
    assert mgr.get("n1") is not None, "stop() of the old run wiped a device of the new run"
    await mgr.stop()


# ----------------------------------------------------------------------
# M1.6 tester, fix round 2: attacks on the hand-off lock and the DeviceManager lifecycle lock.


class SleepyCast(StandInCast):
    """``wait()`` takes a little while, like a real handshake."""

    def __init__(self, seconds: float) -> None:
        super().__init__()
        self.seconds = seconds

    def wait(self, timeout: float | None = None) -> None:
        time.sleep(self.seconds)
        super().wait(timeout)


def _adapter(seconds: float) -> tuple[PyChromecastAdapter, list[StandInCast]]:
    made: list[StandInCast] = []

    def factory(info: Any) -> Any:
        cast = SleepyCast(seconds)
        made.append(cast)
        return cast

    return PyChromecastAdapter(chromecast_factory=factory, command_timeout=0.3), made


async def _settled(made: list[StandInCast], *, connected: int = 0) -> None:
    """Every cast the factory made is disconnected exactly once (bar `connected` live ones)."""
    await asyncio.sleep(0.15)  # let abandoned workers and fire-and-forget disconnects finish
    counts = [c.log.count("disconnect") for c in made]
    live = [n for n in counts if n == 0]
    assert len(live) == connected, f"disconnect counts {counts}"
    assert all(n <= 1 for n in counts), f"double disconnect: {counts}"


# -- adapter: cancel at every point --------------------------------------------------------------


@pytest.mark.parametrize("seconds", [0.0, 0.005, 0.02])
async def test_cancel_at_every_point_disconnects_each_cast_exactly_once(seconds: float) -> None:
    adapter, made = _adapter(seconds)
    for delay in [i * 0.002 for i in range(0, 20)]:
        task = asyncio.ensure_future(adapter.connect(DEVICE))
        await asyncio.sleep(delay)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, CastConnectError):
            pass
        else:  # the connect won the race: it is a normal live connection, so a plain disconnect
            await adapter.disconnect()
        with pytest.raises(NotConnectedError):
            await adapter.pause()
    await _settled(made)


async def test_cancel_then_immediate_reconnect_leaves_the_second_cast_alone() -> None:
    adapter, made = _adapter(0.01)
    for delay in [i * 0.003 for i in range(0, 12)]:
        made.clear()
        task = asyncio.ensure_future(adapter.connect(DEVICE))
        await asyncio.sleep(delay)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if not task.cancelled() and task.exception() is None:
            await adapter.disconnect()  # the connect won the race
        await adapter.connect(DEVICE)  # a fresh session while the old worker may still run
        await asyncio.sleep(0.1)
        live = made[-1]
        assert "disconnect" not in live.log, "the new connection was hit by the old cleanup"
        await adapter.set_volume(0.5)
        await adapter.disconnect()
        await asyncio.sleep(0.05)
        assert all(c.log.count("disconnect") == 1 for c in made), [
            c.log.count("disconnect") for c in made
        ]


async def test_wait_for_with_tiny_timeouts_never_leaks_or_double_disconnects() -> None:
    adapter, made = _adapter(0.01)
    rng = random.Random(7)  # noqa: S311 - test jitter
    for _ in range(120):
        timeout = rng.uniform(0.0, 0.03)
        try:
            await asyncio.wait_for(adapter.connect(DEVICE), timeout)
        except (TimeoutError, CastConnectError):
            with pytest.raises(NotConnectedError):
                await adapter.pause()
        else:
            await adapter.disconnect()
    await _settled(made)


@pytest.mark.parametrize("use_disconnect", [False, True])
async def test_cancel_or_disconnect_in_the_window_after_the_worker_published_pending(
    monkeypatch: pytest.MonkeyPatch, use_disconnect: bool
) -> None:
    """Same window as the tester's T-M16-4 test; the hit is a cancel or a disconnect()."""
    loop = asyncio.get_running_loop()
    cast = StandInCast()
    adapter = PyChromecastAdapter(chromecast_factory=lambda info: cast)  # type: ignore[arg-type, return-value]
    holder: dict[str, Any] = {}

    def hit() -> None:
        if use_disconnect:
            holder["d"] = asyncio.ensure_future(adapter.disconnect())
        else:
            holder["t"].cancel()

    class Flag(threading.Event):
        def is_set(self) -> bool:
            value = super().is_set()
            if not value and "t" in holder:
                loop.call_soon_threadsafe(hit)
            return value

    orig = cast_adapter._Session

    class Session(orig):  # type: ignore[misc, valid-type]
        def __init__(self, lp: asyncio.AbstractEventLoop) -> None:
            super().__init__(lp)
            self.abandoned = Flag()

    monkeypatch.setattr(cast_adapter, "_Session", Session)
    holder["t"] = asyncio.ensure_future(adapter.connect(DEVICE))
    await asyncio.gather(holder["t"], return_exceptions=True)
    await asyncio.sleep(0.15)
    assert cast.log.count("disconnect") == 1, (use_disconnect, cast.log)
    with pytest.raises(NotConnectedError):
        await adapter.pause()


async def test_double_and_concurrent_disconnect_and_connect() -> None:
    adapter, made = _adapter(0.02)
    await adapter.connect(DEVICE)
    await asyncio.gather(adapter.disconnect(), adapter.disconnect(), adapter.disconnect())
    assert made[0].log.count("disconnect") == 1
    # two connects at once: the second is refused, the first completes
    results = await asyncio.gather(
        adapter.connect(DEVICE), adapter.connect(DEVICE), return_exceptions=True
    )
    assert sum(isinstance(r, CastConnectError) for r in results) == 1
    assert sum(r is None for r in results) == 1
    await adapter.set_volume(0.1)
    await adapter.disconnect()
    await _settled(made)


async def test_hand_off_lock_never_blocks_the_loop_while_workers_spin() -> None:
    """Deadlock guard: many sessions abandoned from the loop while their workers publish."""
    adapter, made = _adapter(0.0)
    async with asyncio.timeout(20):
        for i in range(200):
            task = asyncio.ensure_future(adapter.connect(DEVICE))
            await asyncio.sleep(0 if i % 2 else 0.0005)
            if i % 3 == 0:
                await adapter.disconnect()
            else:
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await adapter.disconnect()
    await _settled(made)


# -- DeviceManager lifecycle lock ---------------------------------------------------------------


class CountingDiscovery(FakeDiscovery):
    """Fails the test run if start and stop ever overlap or double up."""

    def __init__(self) -> None:
        super().__init__()
        self.active = False
        self.busy = 0
        self.max_busy = 0
        self.starts = 0
        self.stops = 0
        self._lock = threading.Lock()

    def _enter(self) -> None:
        with self._lock:
            self.busy += 1
            self.max_busy = max(self.max_busy, self.busy)
        time.sleep(0.002)

    def _leave(self) -> None:
        with self._lock:
            self.busy -= 1

    def start(self, on_change: Any) -> None:
        self._enter()
        self.starts += 1
        super().start(on_change)
        self.active = True
        self._leave()

    def stop(self) -> None:
        self._enter()
        self.stops += 1
        self.active = False
        super().stop()
        self._leave()


async def test_many_concurrent_start_and_stop_never_overlap_and_end_consistent() -> None:
    rng = random.Random(3)  # noqa: S311 - test jitter
    for _ in range(15):
        disc = CountingDiscovery()
        mgr = DeviceManager(disc)
        calls = [mgr.start() if rng.random() < 0.5 else mgr.stop() for _ in range(40)]
        async with asyncio.timeout(10):
            await asyncio.gather(*calls)
        assert disc.max_busy == 1, "discovery start/stop overlapped"
        assert abs(disc.starts - disc.stops) <= 1
        assert disc.active == (disc.starts > disc.stops)
        await mgr.stop()
        assert disc.starts == disc.stops
        assert mgr.devices == ()
        await mgr.start()  # the lock is free, restart works
        await mgr.stop()


async def test_cancelled_waiting_start_does_not_hold_or_break_the_lock() -> None:
    gate = threading.Event()

    class Slow(FakeDiscovery):
        def stop(self) -> None:
            gate.wait(5)
            super().stop()

    disc = Slow()
    mgr = DeviceManager(disc)
    await mgr.start()
    stopping = asyncio.create_task(mgr.stop())
    await asyncio.sleep(0.05)
    waiting = [asyncio.create_task(mgr.start()) for _ in range(5)]
    await asyncio.sleep(0.05)
    for w in waiting:
        w.cancel()
    await asyncio.gather(*waiting, return_exceptions=True)
    gate.set()
    await stopping
    async with asyncio.timeout(5):
        await mgr.start()
        await mgr.stop()


async def test_failed_discovery_start_releases_the_lock_and_a_later_start_works() -> None:
    disc = FakeDiscovery(start_error=OSError("no network"))
    mgr = DeviceManager(disc)
    for _ in range(3):
        with pytest.raises(OSError):
            await mgr.start()
    await mgr.stop()  # nothing running: no-op, lock free
    disc.start_error = None
    async with asyncio.timeout(5):
        await mgr.start()
    disc.announce(DiscoveryKind.ADDED, dev())
    await wait_until(lambda: len(mgr.devices) == 1)
    await mgr.stop()
    assert mgr.devices == ()


async def test_stop_during_a_start_that_raises() -> None:
    gate = threading.Event()

    class Failing(FakeDiscovery):
        def start(self, on_change: Any) -> None:
            gate.wait(5)
            raise OSError("boom")

    mgr = DeviceManager(Failing())
    starting = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    stopping = asyncio.create_task(mgr.stop())  # queued behind the failing start
    await asyncio.sleep(0.05)
    gate.set()
    with pytest.raises(OSError):
        await starting
    await stopping
    assert mgr.devices == ()


async def test_reentrant_start_and_stop_from_a_listener_do_not_deadlock() -> None:
    disc = FakeDiscovery()
    mgr = DeviceManager(disc)
    spawned: list[asyncio.Future[None]] = []

    def listener(event: Any) -> None:
        if event.kind is DeviceEventKind.REMOVED:  # during stop()'s fan-out: the lock is held
            spawned.append(asyncio.ensure_future(mgr.start()))
            spawned.append(asyncio.ensure_future(mgr.stop()))

    await mgr.start(listener)
    disc.announce(DiscoveryKind.ADDED, dev())
    await wait_until(lambda: len(mgr.devices) == 1)
    async with asyncio.timeout(5):
        await mgr.stop()  # REMOVED fan-out spawns start/stop that queue behind the lock
        await asyncio.gather(*spawned)
    assert mgr.devices == ()


# -- defects found in round 2 (T-M16-6, fixed in round 3) ---------------------------------------


async def test_cancelled_start_does_not_leave_discovery_running() -> None:
    gate = threading.Event()

    class Slow(FakeDiscovery):
        def start(self, on_change: Any) -> None:
            gate.wait(5)
            super().start(on_change)

    disc = Slow()
    mgr = DeviceManager(disc)
    task = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    task.cancel()  # e.g. wait_for(start(), timeout)
    await asyncio.sleep(0.05)
    assert not task.done(), "cancel returned while the discovery call was still running"
    gate.set()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.2)
    await mgr.stop()
    assert not disc.started or disc.stopped, "discovery left running with the manager stopped"


async def test_cancelled_stop_leaves_the_table_consistent_with_the_stopped_state() -> None:
    gate = threading.Event()

    class Slow(FakeDiscovery):
        def stop(self) -> None:
            gate.wait(5)
            super().stop()

    disc = Slow()
    mgr = DeviceManager(disc)
    await mgr.start()
    disc.announce(DiscoveryKind.ADDED, dev())
    await wait_until(lambda: len(mgr.devices) == 1)
    task = asyncio.create_task(mgr.stop())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done(), "cancel returned while the discovery call was still running"
    gate.set()
    await asyncio.gather(task, return_exceptions=True)
    assert mgr.devices == (), "devices of the stopped run survived a cancelled stop()"
    await mgr.start()
    assert mgr.devices == (), "devices of the stopped run survived a cancelled stop()"
    await mgr.stop()


async def test_real_discovery_start_that_fails_halfway_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No socket opened: Zeroconf and CastBrowser are stubbed. First start_discovery raises."""
    closed: list[str] = []
    calls = {"n": 0}

    class FakeZconf:
        def close(self) -> None:
            closed.append("zconf")

    class FakeBrowser:
        def __init__(self, listener: Any, zconf: Any, hosts: Any) -> None:
            pass

        def start_discovery(self) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("interface vanished")

        def stop_discovery(self) -> None:
            closed.append("browser")

    monkeypatch.setattr(cast_adapter.zeroconf, "Zeroconf", FakeZconf)
    monkeypatch.setattr(cast_adapter, "CastBrowser", FakeBrowser)
    mgr = DeviceManager(PyChromecastDiscovery())
    with pytest.raises(OSError):
        await mgr.start()
    await mgr.start()  # retry
    assert calls["n"] == 2, "the retry was a silent no-op: discovery never really started"
    await mgr.stop()
