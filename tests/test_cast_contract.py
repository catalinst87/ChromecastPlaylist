"""M1.6 contract: the behaviour every ``CastAdapter`` must have.

The same tests run against ``FakeCastAdapter`` (always) and ``PyChromecastAdapter`` (marked
``device``; never run by default). To run the real one on a Chromecast you own:

    CHROMECAST_TEST_HOST=<ip> CHROMECAST_TEST_MEDIA_URL=<url of a >60 s video> \
        uv run pytest -m device tests/test_cast_contract.py
"""

import asyncio
import math
import os
import threading
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from chromecastplaylist.core.cast_adapter import (
    CastAdapter,
    CastEvent,
    CastState,
    ConnectionEvent,
    ConnectionState,
    DeviceInfo,
    IdleReason,
    LoadRequest,
    MediaStatus,
    PyChromecastAdapter,
    ReceiverStatus,
)
from chromecastplaylist.core.errors import (
    CastCommandError,
    CastConnectError,
    NotConnectedError,
)
from fake_cast import FakeCastAdapter, wait_until

FAKE_URL = "http://127.0.0.1:8010/media/token"


class Harness:
    def __init__(self, adapter: CastAdapter, device: DeviceInfo, url: str) -> None:
        self.adapter = adapter
        self.device = device
        self.url = url
        self.events: list[CastEvent] = []
        self.threads: set[int] = set()
        adapter.set_listener(self._on_event)

    def _on_event(self, event: CastEvent) -> None:
        self.threads.add(threading.get_ident())
        self.events.append(event)

    def statuses(self) -> list[MediaStatus]:
        return [e for e in self.events if isinstance(e, MediaStatus)]

    async def eventually(self, predicate: Callable[[], bool]) -> None:
        await wait_until(predicate)

    async def wait_state(self, state: CastState, after: int = 0) -> MediaStatus:
        def found() -> bool:
            return any(s.state is state for s in self.statuses()[after:])

        await self.eventually(found)
        return next(s for s in self.statuses()[after:] if s.state is state)


@pytest.fixture(params=["fake", pytest.param("real", marks=pytest.mark.device)])
async def harness(request: pytest.FixtureRequest) -> Any:
    if request.param == "fake":
        device = DeviceInfo(str(uuid.uuid4()), "Fake", "192.0.2.10", 8009, model="Chromecast")
        h = Harness(FakeCastAdapter(), device, FAKE_URL)
    else:
        host, url = (
            os.environ.get("CHROMECAST_TEST_HOST"),
            os.environ.get("CHROMECAST_TEST_MEDIA_URL"),
        )
        if not host or not url:
            pytest.skip("set CHROMECAST_TEST_HOST and CHROMECAST_TEST_MEDIA_URL")
        device = DeviceInfo(str(uuid.uuid4()), "Test device", host, 8009)
        h = Harness(PyChromecastAdapter(), device, url)
    yield h
    await h.adapter.disconnect()


def request_for(h: Harness, **kwargs: Any) -> LoadRequest:
    return LoadRequest(h.url, "video/mp4", **kwargs)


async def test_commands_before_connect_raise_not_connected(harness: Harness) -> None:
    a = harness.adapter
    for call in (
        a.play(),
        a.pause(),
        a.seek(1.0),
        a.stop(),
        a.set_volume(0.5),
        a.set_muted(True),
        a.set_active_tracks([]),
        a.request_status(),
        a.load(request_for(harness)),
    ):
        with pytest.raises(NotConnectedError):
            await call


async def test_connect_reports_connected_and_receiver_status(harness: Harness) -> None:
    await harness.adapter.connect(harness.device)
    await harness.eventually(
        lambda: (
            ConnectionEvent(ConnectionState.CONNECTED) in harness.events
            and any(isinstance(e, ReceiverStatus) for e in harness.events)
        )
    )


async def test_a_command_from_the_listener_on_connected_works(harness: Harness) -> None:
    """The core's resync asks for a status as soon as CONNECTED arrives (M4.4 D3)."""
    asked: list[asyncio.Future[None]] = []

    def on_event(event: CastEvent) -> None:
        harness.events.append(event)
        if event == ConnectionEvent(ConnectionState.CONNECTED):
            asked.append(asyncio.ensure_future(harness.adapter.request_status()))

    harness.adapter.set_listener(on_event)
    await harness.adapter.connect(harness.device)
    await harness.eventually(lambda: bool(asked))
    await asyncio.gather(*asked)


async def test_connect_twice_is_refused(harness: Harness) -> None:
    await harness.adapter.connect(harness.device)
    with pytest.raises(CastConnectError):
        await harness.adapter.connect(harness.device)


async def test_load_reaches_playing_with_a_session_id_on_the_loop_thread(harness: Harness) -> None:
    await harness.adapter.connect(harness.device)
    await harness.adapter.load(request_for(harness))
    playing = await harness.wait_state(CastState.PLAYING)
    assert playing.media_session_id is not None
    assert harness.threads == {threading.get_ident()}


async def test_second_load_gets_a_new_session_and_old_idle_keeps_the_old_id(
    harness: Harness,
) -> None:
    await harness.adapter.connect(harness.device)
    await harness.adapter.load(request_for(harness))
    first = (await harness.wait_state(CastState.PLAYING)).media_session_id
    seen = len(harness.statuses())
    await harness.adapter.load(request_for(harness))
    await harness.eventually(
        lambda: any(
            s.state is CastState.PLAYING and s.media_session_id != first
            for s in harness.statuses()[seen:]
        )
    )
    for status in harness.statuses()[seen:]:
        if status.state is CastState.IDLE and status.idle_reason is IdleReason.INTERRUPTED:
            assert status.media_session_id == first  # the spurious IDLE belongs to the old item


async def test_pause_play_seek_stop(harness: Harness) -> None:
    a = harness.adapter
    await a.connect(harness.device)
    await a.load(request_for(harness))
    await harness.wait_state(CastState.PLAYING)
    mark = len(harness.statuses())
    await a.pause()
    await harness.wait_state(CastState.PAUSED, mark)
    mark = len(harness.statuses())
    await a.play()
    await harness.wait_state(CastState.PLAYING, mark)
    mark = len(harness.statuses())
    await a.seek(30.0)
    await harness.eventually(
        lambda: any(abs(s.current_time - 30.0) < 5 for s in harness.statuses()[mark:])
    )
    mark = len(harness.statuses())
    await a.stop()
    await harness.wait_state(CastState.IDLE, mark)


async def test_stop_with_nothing_playing_is_quiet(harness: Harness) -> None:
    await harness.adapter.connect(harness.device)
    await harness.adapter.stop()


async def test_volume_is_reported(harness: Harness) -> None:
    await harness.adapter.connect(harness.device)
    await harness.adapter.set_volume(0.25)
    await harness.eventually(
        lambda: any(
            isinstance(e, ReceiverStatus) and math.isclose(e.volume_level, 0.25, abs_tol=0.02)
            for e in harness.events
        )
    )


@pytest.mark.parametrize("bad", [-1.0, math.nan, math.inf])
async def test_bad_seek_is_refused(harness: Harness, bad: float) -> None:
    await harness.adapter.connect(harness.device)
    with pytest.raises(CastCommandError):
        await harness.adapter.seek(bad)


@pytest.mark.parametrize("bad", [-0.1, 1.1, math.nan])
async def test_bad_volume_is_refused(harness: Harness, bad: float) -> None:
    await harness.adapter.connect(harness.device)
    with pytest.raises(CastCommandError):
        await harness.adapter.set_volume(bad)


async def test_more_than_one_active_track_is_refused(harness: Harness) -> None:
    await harness.adapter.connect(harness.device)
    with pytest.raises(CastCommandError):
        await harness.adapter.set_active_tracks([100, 101])


async def test_disconnect_is_idempotent_and_ends_commands_and_events(harness: Harness) -> None:
    a = harness.adapter
    await a.connect(harness.device)
    await a.disconnect()
    await a.disconnect()
    seen = len(harness.events)
    with pytest.raises(NotConnectedError):
        await a.pause()
    await asyncio.sleep(0.05)
    assert len(harness.events) == seen


async def test_reconnect_after_disconnect(harness: Harness) -> None:
    a = harness.adapter
    await a.connect(harness.device)
    await a.disconnect()
    await a.connect(harness.device)
    await a.request_status()
