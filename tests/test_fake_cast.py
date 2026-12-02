"""M1.6.3: the scripted behaviours of ``FakeCastAdapter`` and ``FakeDiscovery``."""

import threading
import uuid

import pytest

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
    ReceiverStatus,
    TextTrack,
)
from chromecastplaylist.core.errors import CastConnectError, NotConnectedError
from fake_cast import FOREIGN_APP_ID, FakeCastAdapter, FakeDiscovery, wait_until

DEVICE = DeviceInfo(str(uuid.uuid4()), "Fake", "192.0.2.10", 8009)
LOAD = LoadRequest("http://127.0.0.1:8010/media/a", "video/mp4")


async def connected() -> tuple[FakeCastAdapter, list[CastEvent]]:
    fake = FakeCastAdapter()
    events: list[CastEvent] = []
    fake.set_listener(events.append)
    await fake.connect(DEVICE)
    events.clear()
    return fake, events


def states(events: list[CastEvent]) -> list[tuple[CastState, IdleReason | None, int | None]]:
    return [
        (e.state, e.idle_reason, e.media_session_id) for e in events if isinstance(e, MediaStatus)
    ]


async def test_first_load_buffers_then_plays_with_session_1() -> None:
    fake, events = await connected()
    await fake.load(LOAD)
    assert states(events) == [
        (CastState.BUFFERING, None, 1),
        (CastState.PLAYING, None, 1),
    ]
    assert fake.app_id == DMR_APP_ID


async def test_second_load_has_the_spurious_idle_for_the_old_session() -> None:
    fake, events = await connected()
    await fake.load(LOAD)
    events.clear()
    await fake.load(LOAD)
    assert states(events) == [
        (CastState.IDLE, IdleReason.INTERRUPTED, 1),
        (CastState.BUFFERING, None, 2),
        (CastState.PLAYING, None, 2),
    ]


async def test_spurious_idle_can_be_switched_off() -> None:
    fake, events = await connected()
    fake.spurious_idle = False
    await fake.load(LOAD)
    events.clear()
    await fake.load(LOAD)
    assert [s[0] for s in states(events)] == [CastState.BUFFERING, CastState.PLAYING]


async def test_end_of_media_error_and_load_failed_scripts() -> None:
    fake, events = await connected()
    await fake.load(LOAD)
    events.clear()
    fake.simulate_end_of_media()
    assert states(events) == [(CastState.IDLE, IdleReason.FINISHED, 1)]
    events.clear()
    fake.simulate_playback_error()
    assert events[0] == LoadFailure(LoadFailureKind.ERROR, 104, "MEDIA_SRC_NOT_SUPPORTED")
    assert states(events) == [(CastState.IDLE, IdleReason.ERROR, 1)]
    events.clear()
    fake.simulate_load_failed()
    assert events[0] == LoadFailure(LoadFailureKind.LOAD_FAILED, None, "unknown")


async def test_takeover_sequence_matches_the_spike() -> None:
    fake, events = await connected()
    await fake.load(LOAD)
    events.clear()
    fake.simulate_takeover()
    receivers = [e for e in events if isinstance(e, ReceiverStatus)]
    assert [r.app_id for r in receivers] == [None, FOREIGN_APP_ID]
    assert not any(r.is_ours for r in receivers)
    media = states(events)
    assert media[0] == (CastState.UNKNOWN, None, None)  # reset, no session, no idle reason
    assert media[1] == (CastState.IDLE, None, 9000)  # foreign session, null idle reason


async def test_load_after_takeover_restarts_the_receiver_app_first() -> None:
    fake, events = await connected()
    fake.simulate_takeover()
    events.clear()
    await fake.load(LOAD)
    assert isinstance(events[0], ReceiverStatus) and events[0].is_ours


async def test_socket_loss_fails_commands_until_reconnect() -> None:
    fake, events = await connected()
    await fake.load(LOAD)
    events.clear()
    fake.simulate_socket_loss()
    assert events == [ConnectionEvent(ConnectionState.LOST)]
    with pytest.raises(NotConnectedError):
        await fake.pause()
    fake.simulate_reconnect()
    await fake.pause()
    assert fake.state is CastState.PAUSED


async def test_connect_error_is_raised_and_leaves_the_fake_disconnected() -> None:
    fake = FakeCastAdapter(connect_error=CastConnectError("down"))
    with pytest.raises(CastConnectError):
        await fake.connect(DEVICE)
    with pytest.raises(NotConnectedError):
        await fake.play()


async def test_no_events_after_disconnect() -> None:
    fake, events = await connected()
    await fake.disconnect()
    fake.simulate_end_of_media()
    assert events == []


async def test_emit_threadsafe_arrives_in_order_on_the_loop_thread() -> None:
    fake = FakeCastAdapter()
    seen: list[tuple[int, int]] = []

    def on_event(event: CastEvent) -> None:
        assert isinstance(event, MediaStatus)
        seen.append((threading.get_ident(), event.media_session_id or 0))

    fake.set_listener(on_event)
    await fake.connect(DEVICE)
    seen.clear()
    fake.set_listener(on_event)

    def producer() -> None:
        for n in range(1, 101):
            fake.emit_threadsafe(
                MediaStatus(CastState.PLAYING, None, n, 0.0, None, None, (), 1.0, True, 0.0)
            )

    thread = threading.Thread(target=producer)
    thread.start()
    thread.join()
    await wait_until(lambda: len(seen) >= 100, 5)
    assert [n for _, n in seen] == list(range(1, 101))
    assert {t for t, _ in seen} == {threading.get_ident()}


def test_fake_discovery_reports_to_the_callback() -> None:
    fake = FakeDiscovery()
    got: list[tuple[DiscoveryKind, DeviceInfo]] = []
    fake.start(lambda kind, info: got.append((kind, info)))
    fake.announce(DiscoveryKind.ADDED, DEVICE)
    assert got == [(DiscoveryKind.ADDED, DEVICE)]


async def test_tracks_in_the_load_are_active_and_switch_without_a_reload() -> None:
    fake, events = await connected()
    tracks = (
        TextTrack(100, "http://127.0.0.1:8010/sub/a/100.vtt"),
        TextTrack(101, "http://127.0.0.1:8010/sub/a/101.vtt"),
    )
    await fake.load(LoadRequest(LOAD.url, "video/mp4", tracks=tracks, active_track_ids=(100,)))
    session = fake.session_id
    assert fake.active_tracks == (100,)
    for ids in ((101,), (), (100,)):
        await fake.set_active_tracks(ids)
        last = [e for e in events if isinstance(e, MediaStatus)][-1]
        assert last.active_track_ids == ids and last.media_session_id == session
    assert len(fake.loads) == 1
