"""M4.2: player state machine, generation tokens and idle reasons (FakeCastAdapter scripts)."""

import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    CastEvent,
    CastState,
    ConnectionEvent,
    ConnectionState,
    DeviceInfo,
    IdleReason,
    LoadFailure,
    LoadFailureKind,
    LoadRequest,
    MediaStatus,
    ReceiverStatus,
)
from chromecastplaylist.core.errors import NotConnectedError
from chromecastplaylist.core.events import PlayerState as S
from chromecastplaylist.core.playback import EndReason, LoadEnded, PlaybackMachine, Step
from fake_cast import FakeCastAdapter

DEVICE = DeviceInfo("uuid-1", "Living room", "192.0.2.10", 8009)
URL_A = "http://192.0.2.1:8010/media/tokenA"
URL_B = "http://192.0.2.1:8010/media/tokenB"
URL_C = "http://192.0.2.1:8010/media/tokenC"


@dataclass
class Rig:
    """A machine fed by a fake adapter, as the controller will wire it (M4.3)."""

    fake: FakeCastAdapter = field(default_factory=FakeCastAdapter)
    machine: PlaybackMachine = field(default_factory=PlaybackMachine)
    steps: list[Step] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.fake.set_listener(lambda event: self.steps.append(self.machine.feed(event)))

    async def load(self, url: str, *, autoplay: bool = True) -> int:
        generation = self.machine.begin_load(url)
        await self.fake.load(LoadRequest(url, "video/mp4", autoplay=autoplay))
        return generation

    def states(self) -> list[S]:
        """States the front end would see (only changes)."""
        return [step.state for step in self.steps if step.changed]

    def ended(self) -> list[LoadEnded]:
        return [step.ended for step in self.steps if step.ended is not None]

    def take(self) -> tuple[list[S], list[LoadEnded]]:
        result = self.states(), self.ended()
        self.steps.clear()
        return result


async def connected_rig() -> Rig:
    rig = Rig()
    await rig.fake.connect(DEVICE)
    rig.steps.clear()
    return rig


def media(
    state: CastState,
    session: int | None,
    url: str | None,
    reason: IdleReason | None = None,
) -> MediaStatus:
    return MediaStatus(
        state=state,
        idle_reason=reason,
        media_session_id=session,
        current_time=0.0,
        duration=None,
        content_id=url,
        active_track_ids=(),
        playback_rate=1.0,
        supports_seek=True,
        received_at=time.monotonic(),
    )


# -- table-driven FakeCastAdapter scripts ---------------------------------------------------

Script = Callable[[Rig], Awaitable[None]]


async def _load_a(rig: Rig) -> None:
    await rig.load(URL_A)


async def _load_a_paused(rig: Rig) -> None:
    await rig.load(URL_A, autoplay=False)


async def _load_b_over_a(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    await rig.load(URL_B)


async def _end_of_media(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.simulate_end_of_media()


async def _double_finish(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.simulate_end_of_media()
    rig.fake.simulate_end_of_media()


async def _finish_then_next(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.fake.simulate_end_of_media()
    rig.steps.clear()
    await rig.load(URL_B)  # the device's FINISHED session gets no spurious IDLE here, still safe
    rig.fake.simulate_end_of_media()


async def _stop(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    await rig.fake.stop()


async def _playback_error(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.simulate_playback_error(104)


async def _load_failed_after_play(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.simulate_load_failed()


async def _remote_pause_play(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.state = CastState.PAUSED  # TV remote (HDMI-CEC): a plain status, no attribution
    rig.fake.emit(rig.fake._media())
    await rig.fake.play()
    await rig.fake.pause()
    await rig.fake.pause()  # same state again: no change


async def _interrupted_by_other_load(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.simulate_spurious_idle()  # INTERRUPTED for our current session: not spurious for us


async def _takeover(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.simulate_takeover()


async def _socket_loss_and_back(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.simulate_socket_loss()
    rig.fake.simulate_reconnect()


async def _disconnect_event(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    rig.fake.emit(ConnectionEvent(ConnectionState.DISCONNECTED))


async def _seek_and_volume(rig: Rig) -> None:
    await rig.load(URL_A)
    rig.steps.clear()
    await rig.fake.seek(30.0)
    await rig.fake.set_volume(0.5)


FIN = EndReason.FINISHED
SCRIPTS: list[tuple[str, Script, list[S], list[tuple[int, EndReason, int | None]]]] = [
    ("load", _load_a, [S.BUFFERING, S.PLAYING], []),
    ("load paused", _load_a_paused, [S.BUFFERING, S.PAUSED], []),
    ("spurious IDLE on load", _load_b_over_a, [S.BUFFERING, S.PLAYING], []),
    ("end of media", _end_of_media, [S.FINISHED], [(1, FIN, None)]),
    ("double finish", _double_finish, [S.FINISHED], [(1, FIN, None)]),
    (
        "finish then next",
        _finish_then_next,
        [S.BUFFERING, S.PLAYING, S.FINISHED],
        [(2, FIN, None)],
    ),
    ("stop", _stop, [S.IDLE], [(1, EndReason.CANCELLED, None)]),
    ("playback error 104", _playback_error, [S.IDLE], [(1, EndReason.ERROR, 104)]),
    ("load failed (404)", _load_failed_after_play, [S.IDLE], [(1, EndReason.ERROR, None)]),
    ("remote pause/play", _remote_pause_play, [S.PAUSED, S.PLAYING, S.PAUSED], []),
    ("interrupted", _interrupted_by_other_load, [S.IDLE], [(1, EndReason.INTERRUPTED, None)]),
    ("takeover statuses dropped", _takeover, [], []),
    ("socket loss and back", _socket_loss_and_back, [S.CONNECTING, S.PLAYING], []),
    ("disconnected", _disconnect_event, [S.DISCONNECTED], [(1, EndReason.INTERRUPTED, None)]),
    ("seek and volume", _seek_and_volume, [], []),
]


@pytest.mark.parametrize(
    ("script", "states", "ended"),
    [pytest.param(s, st_, e, id=name) for name, s, st_, e in SCRIPTS],
)
async def test_scripts(
    script: Script, states: list[S], ended: list[tuple[int, EndReason, int | None]]
) -> None:
    rig = await connected_rig()
    await script(rig)
    assert rig.states() == states
    assert [(e.generation, e.reason, e.error_code) for e in rig.ended()] == ended


async def test_connect_goes_connecting_then_idle() -> None:
    rig = Rig()
    assert rig.machine.state is S.DISCONNECTED
    await rig.fake.connect(DEVICE)
    assert rig.states() == [S.CONNECTING, S.IDLE]


async def test_spurious_idle_is_reported_stale_even_with_the_new_content_id() -> None:
    rig = await connected_rig()
    await rig.load(URL_A)
    rig.steps.clear()
    await rig.load(URL_B)
    spurious = [s for s in rig.steps if s.stale]
    assert len(spurious) == 1  # the fake carries URL_B on the old session's IDLE, as the device
    assert rig.fake.loads[-1].url == URL_B


async def test_only_finished_advances_the_queue() -> None:
    advancing = {reason: LoadEnded(1, reason).advances_queue for reason in EndReason}
    assert advancing == {
        EndReason.FINISHED: True,
        EndReason.CANCELLED: False,
        EndReason.ERROR: False,
        EndReason.INTERRUPTED: False,
    }


async def test_generation_grows_on_every_load() -> None:
    rig = await connected_rig()
    assert rig.machine.begin_load(URL_A) == 1
    assert rig.machine.state is S.LOADING  # set by begin_load itself, not by a device status
    assert [await rig.load(u) for u in (URL_A, URL_B, URL_C)] == [2, 3, 4]
    assert rig.machine.generation == 4


async def test_load_while_disconnected_or_reconnecting_is_refused() -> None:
    machine = PlaybackMachine()
    with pytest.raises(NotConnectedError):
        machine.begin_load(URL_A)
    rig = await connected_rig()
    rig.fake.simulate_socket_loss()
    with pytest.raises(NotConnectedError):
        rig.machine.begin_load(URL_A)
    assert rig.machine.generation == 0


async def test_cancel_ends_now_and_drops_the_late_device_cancel() -> None:
    rig = await connected_rig()
    await rig.load(URL_A)
    step = rig.machine.cancel()
    assert step.state is S.IDLE and step.changed
    assert step.ended == LoadEnded(1, EndReason.CANCELLED)
    assert rig.machine.generation == 2  # an awaiting caller of generation 1 is superseded
    rig.steps.clear()
    await rig.fake.stop()  # IDLE/CANCELLED of the old session
    assert rig.steps and all(s.stale for s in rig.steps)
    assert rig.ended() == []


def test_cancel_with_nothing_loaded() -> None:
    machine = PlaybackMachine()
    assert machine.cancel() == Step(S.DISCONNECTED)
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    assert machine.cancel() == Step(S.IDLE)


async def test_begin_preparing_enters_loading_drops_old_session_and_refuses_offline() -> None:
    machine = PlaybackMachine()
    with pytest.raises(NotConnectedError):
        machine.begin_preparing()
    rig = await connected_rig()
    await rig.load(URL_A)
    assert rig.machine.state is S.PLAYING and rig.machine.has_load
    rig.machine.begin_preparing()
    assert rig.machine.state is S.LOADING and not rig.machine.has_load
    rig.steps.clear()
    await rig.fake.stop()  # late IDLE/CANCELLED from the old session is dropped
    assert rig.steps and all(s.stale for s in rig.steps)
    assert rig.machine.state is S.LOADING
    await rig.load(URL_B)
    assert rig.machine.state is S.PLAYING and rig.machine.has_load


# -- hand-made sequences the fake does not produce --------------------------------------


def online() -> PlaybackMachine:
    machine = PlaybackMachine()
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    return machine


def test_superseded_load_statuses_are_dropped() -> None:
    """Load A then at once B; A's statuses arrive late, A's IDLE even carries B's URL."""
    machine = online()
    machine.begin_load(URL_A)
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.BUFFERING, 1, URL_A)).stale
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).stale
    assert machine.feed(media(CastState.IDLE, 1, URL_B, IdleReason.INTERRUPTED)).stale
    assert machine.state is S.LOADING
    step = machine.feed(media(CastState.BUFFERING, 2, URL_B))
    assert (step.state, step.changed, step.stale) == (S.BUFFERING, True, False)


def test_unknown_session_with_carried_over_url_is_not_adopted_on_idle() -> None:
    """First load ever: the old session (from an earlier run) is unseen; its IDLE is not ours."""
    machine = online()
    machine.begin_load(URL_A)
    assert machine.feed(media(CastState.IDLE, 7, URL_A, IdleReason.INTERRUPTED)).stale
    assert machine.feed(media(CastState.BUFFERING, 7, URL_A)).stale  # 7 is spent
    assert machine.feed(media(CastState.BUFFERING, 8, URL_A)).state is S.BUFFERING


def _receiver(app_id: str | None) -> ReceiverStatus:
    return ReceiverStatus(app_id, None, 1.0, False, False)


@pytest.mark.parametrize(
    ("between", "adopted"),
    [([None], True), (["233637DE"], True), ([None, DMR_APP_ID], True), ([DMR_APP_ID], False)],
    ids=["app-null", "foreign-app", "null-then-ours", "ours-only"],
)
def test_a_relaunched_receiver_app_may_reuse_session_ids(
    between: list[str | None], adopted: bool
) -> None:
    """M4.8.2 device round: the Gen1's Default Media Receiver numbers its media sessions from 1
    on every launch. After our app ended (any status that is not ours), session 1 of the next
    load is a new session; while our app keeps running, a seen id stays spent."""
    machine = online()
    machine.begin_load(URL_A)
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).state is S.PLAYING
    machine.cancel()
    for app in between:
        machine.feed(_receiver(app))
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.IDLE, 1, URL_B)).stale  # plain first status, not adopted
    step = machine.feed(media(CastState.BUFFERING, 1, URL_B))
    assert (step.state is S.BUFFERING, step.stale) == (adopted, not adopted)


def test_ids_seen_while_another_app_ran_are_forgotten_when_our_app_starts() -> None:
    """A status of session 1 seen while the other app owned the receiver (no load) does not
    block session 1 of our relaunched app, even without an ``app=null`` before ours."""
    machine = online()
    machine.feed(_receiver("233637DE"))
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).stale  # no load: id 1 marked seen
    machine.begin_load(URL_B)
    machine.feed(_receiver(DMR_APP_ID))
    assert machine.feed(media(CastState.BUFFERING, 1, URL_B)).state is S.BUFFERING


def test_load_failed_before_any_session_ends_the_load_once() -> None:
    """The 404 sequence: LOAD_FAILED, IDLE/INTERRUPTED (old item), IDLE/ERROR."""
    machine = online()
    machine.begin_load(URL_A)
    step = machine.feed(LoadFailure(LoadFailureKind.LOAD_FAILED, None, "unknown"))
    assert step.ended == LoadEnded(1, EndReason.ERROR) and step.state is S.IDLE
    assert machine.feed(media(CastState.IDLE, 3, URL_A, IdleReason.INTERRUPTED)).stale
    assert machine.feed(media(CastState.IDLE, 4, URL_A, IdleReason.ERROR)).stale


def test_idle_error_can_be_the_first_status_of_a_load() -> None:
    machine = online()
    machine.begin_load(URL_A)
    step = machine.feed(media(CastState.IDLE, 2, URL_A, IdleReason.ERROR))
    assert step.ended == LoadEnded(1, EndReason.ERROR)


def test_double_raw_error_keeps_the_code() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.PLAYING, 1, URL_A))
    for _ in range(2):
        assert machine.feed(LoadFailure(LoadFailureKind.ERROR, 104, "x")).ended is None
    assert machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.ERROR)).ended == LoadEnded(
        1, EndReason.ERROR, 104
    )


def test_idle_without_reason_keeps_loading() -> None:
    """Firewall case: the LOAD is accepted, the device never fetches, IDLE with no reason."""
    machine = online()
    machine.begin_load(URL_A)
    step = machine.feed(media(CastState.IDLE, 1, URL_A))
    assert machine.state is S.LOADING and step.ended is None


def test_unknown_idle_reason_counts_as_interrupted() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.PLAYING, 1, URL_A))
    step = machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.OTHER))
    assert step.ended == LoadEnded(1, EndReason.INTERRUPTED)


def test_failure_and_statuses_with_nothing_loaded_are_stale() -> None:
    machine = online()
    assert machine.feed(LoadFailure(LoadFailureKind.ERROR, 104, "x")).stale
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).stale
    assert machine.feed(media(CastState.UNKNOWN, None, None)).stale
    assert machine.state is S.IDLE


def test_receiver_status_changes_nothing() -> None:
    machine = online()
    machine.begin_load(URL_A)
    step = machine.feed(ReceiverStatus(None, None, 1.0, False, None))
    assert step == Step(S.LOADING)


def test_reconnect_during_loading_returns_to_loading() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(ConnectionEvent(ConnectionState.LOST))
    assert machine.state is S.CONNECTING
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    assert machine.state is S.LOADING


def test_a_failed_attempt_keeps_the_load_while_pychromecast_retries() -> None:
    """M4.4.3: pychromecast reports FAILED for each failed attempt and keeps trying."""
    machine = online()
    machine.begin_load(URL_A)
    step = machine.feed(ConnectionEvent(ConnectionState.FAILED))
    assert step.state is S.CONNECTING
    assert step.ended is None and machine.has_load
    assert machine.generation == 1


def test_disconnected_ends_the_load() -> None:
    machine = online()
    machine.begin_load(URL_A)
    step = machine.feed(ConnectionEvent(ConnectionState.DISCONNECTED))
    assert step.state is S.DISCONNECTED
    assert step.ended == LoadEnded(1, EndReason.INTERRUPTED)
    assert machine.generation == 2 and not machine.has_load


# -- property: whatever the device sends, each generation ends at most once -----------------

_states = st.sampled_from(list(CastState))
_reasons = st.none() | st.sampled_from(list(IdleReason))
_urls = st.sampled_from([URL_A, URL_B, None])
_events: st.SearchStrategy[CastEvent | str] = st.one_of(
    st.builds(media, _states, st.none() | st.integers(1, 4), _urls, _reasons),
    st.builds(
        LoadFailure,
        st.sampled_from(list(LoadFailureKind)),
        st.none() | st.integers(100, 110),
        st.just("x"),
    ),
    st.builds(ConnectionEvent, st.sampled_from(list(ConnectionState))),
    st.sampled_from(["load_a", "load_b", "cancel"]),
)


@settings(max_examples=300)
@given(st.lists(_events, max_size=40))
def test_each_generation_ends_at_most_once_and_stale_never_changes_state(
    script: list[CastEvent | str],
) -> None:
    machine = online()
    ended: list[int] = []
    for item in script:
        before = machine.state
        if item == "cancel":
            step = machine.cancel()
        elif isinstance(item, str):
            try:
                machine.begin_load(URL_A if item == "load_a" else URL_B)
            except NotConnectedError:
                assert before in (S.DISCONNECTED, S.CONNECTING)
            continue
        else:
            step = machine.feed(item)
        if step.stale:
            assert machine.state is before and not step.changed and step.ended is None
        if step.ended is not None:
            ended.append(step.ended.generation)
            assert machine.state in (S.IDLE, S.FINISHED, S.DISCONNECTED, S.CONNECTING)
    assert len(ended) == len(set(ended))


# -- M4.4.3: resync after a reconnect --------------------------------------------------------


def _playing_then_reconnected() -> PlaybackMachine:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.PLAYING, 1, URL_A))
    machine.feed(ConnectionEvent(ConnectionState.LOST))
    machine.feed(ConnectionEvent(ConnectionState.FAILED))
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    assert machine.state is S.PLAYING and machine.has_load
    return machine


def test_resync_with_our_session_continues_the_load() -> None:
    machine = _playing_then_reconnected()
    step = machine.feed(media(CastState.PAUSED, 1, URL_A))
    assert step == Step(S.PAUSED, changed=True)
    assert machine.has_load


@pytest.mark.parametrize(
    "status",
    [
        media(CastState.UNKNOWN, None, None),  # no media on the device any more
        media(CastState.IDLE, None, None),
        media(CastState.PLAYING, 9000, "x-youtube"),  # another app's session
        media(CastState.PLAYING, 2, URL_A),  # a session that is not ours
    ],
    ids=["unknown", "idle-no-session", "foreign", "other-session"],
)
def test_resync_without_our_session_ends_the_load_once(status: MediaStatus) -> None:
    machine = _playing_then_reconnected()
    step = machine.feed(status)
    assert step.state is S.IDLE
    assert step.ended == LoadEnded(1, EndReason.INTERRUPTED)
    assert not machine.has_load
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).stale  # our old session is gone


def test_only_the_first_status_after_a_reconnect_resyncs() -> None:
    machine = _playing_then_reconnected()
    machine.feed(media(CastState.PLAYING, 1, URL_A))
    step = machine.feed(media(CastState.UNKNOWN, None, None))  # ordinary stale status again
    assert step.stale and step.ended is None and machine.state is S.PLAYING


def test_reconnect_while_loading_without_a_session_adopts_as_usual() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(ConnectionEvent(ConnectionState.LOST))
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    assert machine.feed(media(CastState.UNKNOWN, None, None)).ended is None
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).state is S.PLAYING


def test_first_load_into_a_fresh_receiver_app_is_adopted_after_its_plain_idle() -> None:
    """Gen1 sequence of a LOAD that starts the receiver app (spike subs.log, basic.log): UNKNOWN
    with no session, plain IDLE with the new session and our URL, then BUFFERING/PLAYING. The
    plain IDLE must not make the session "seen" (M4.4 device run: the core stayed loading)."""
    machine = online()
    machine.begin_load(URL_A)
    assert machine.feed(media(CastState.UNKNOWN, None, None)).state is S.LOADING
    idle = machine.feed(media(CastState.IDLE, 1, URL_A))
    assert idle.ended is None and machine.state is S.LOADING
    assert machine.feed(media(CastState.BUFFERING, 1, URL_A)).state is S.BUFFERING
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).state is S.PLAYING


@pytest.mark.parametrize("reason", [IdleReason.INTERRUPTED, IdleReason.CANCELLED])
def test_idle_with_a_reason_and_our_url_still_poisons_an_unadopted_session(
    reason: IdleReason,
) -> None:
    """The carried-over spurious IDLE of an old session keeps being dropped for good."""
    machine = online()
    machine.begin_load(URL_A)
    assert machine.feed(media(CastState.IDLE, 7, URL_A, reason)).stale
    assert machine.feed(media(CastState.PLAYING, 7, URL_A)).stale
    assert machine.state is S.LOADING


def test_plain_idle_with_another_url_still_poisons_its_session() -> None:
    machine = online()
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.IDLE, 3, URL_A)).stale
    assert machine.feed(media(CastState.PLAYING, 3, URL_A)).stale
    assert machine.state is S.LOADING


# ----------------------------------------------------------------------
# M4.2 tester: break-it tests for PlaybackMachine (ordering, repeats, foreign sessions, logs).

FOREIGN_URL = "http://other.example/yt"


def playing(url: str = URL_A, session: int = 1) -> PlaybackMachine:
    machine = online()
    machine.begin_load(url)
    machine.feed(media(CastState.BUFFERING, session, url))
    machine.feed(media(CastState.PLAYING, session, url))
    return machine


def test_triple_finished_ends_once() -> None:
    machine = playing()
    ends = [
        machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.FINISHED)).ended for _ in range(3)
    ]
    assert ends == [LoadEnded(1, EndReason.FINISHED), None, None]
    assert machine.state is S.FINISHED


def test_finished_of_superseded_load_does_not_end_the_new_one() -> None:
    machine = playing()
    machine.begin_load(URL_B)
    step = machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.FINISHED))
    assert step.stale and step.ended is None and machine.state is S.LOADING
    assert machine.feed(media(CastState.PLAYING, 2, URL_B)).state is S.PLAYING


def test_finished_after_cancel_is_dropped() -> None:
    machine = playing()
    assert machine.cancel().ended == LoadEnded(1, EndReason.CANCELLED)
    step = machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.FINISHED))
    assert step.stale and step.ended is None and machine.state is S.IDLE


def test_cancel_before_any_status_drops_the_new_session_statuses() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.cancel()
    assert machine.feed(media(CastState.BUFFERING, 5, URL_A)).stale
    assert machine.feed(media(CastState.PLAYING, 5, URL_A)).stale
    assert machine.state is S.IDLE


def test_old_session_idle_after_new_buffering_is_dropped() -> None:
    machine = playing()
    machine.begin_load(URL_B)
    machine.feed(media(CastState.BUFFERING, 2, URL_B))
    step = machine.feed(media(CastState.IDLE, 1, URL_B, IdleReason.INTERRUPTED))  # late, new url
    assert step.stale and machine.state is S.BUFFERING and step.ended is None


def test_old_session_idle_before_new_status_with_new_url_is_dropped() -> None:
    machine = playing()
    machine.begin_load(URL_B)
    step = machine.feed(media(CastState.IDLE, 1, URL_B, IdleReason.INTERRUPTED))
    assert step.stale and machine.state is S.LOADING


def test_rapid_next_next_prev_only_last_load_counts() -> None:
    machine = online()
    gens = [machine.begin_load(u) for u in (URL_A, URL_B, URL_C, URL_B + "x")]
    assert gens == [1, 2, 3, 4]
    for session, url in ((1, URL_A), (2, URL_B), (3, URL_C)):
        assert machine.feed(media(CastState.PLAYING, session, url)).stale
    assert machine.state is S.LOADING
    assert machine.feed(media(CastState.PLAYING, 4, URL_B + "x")).state is S.PLAYING


def test_same_url_loaded_twice_after_adoption() -> None:
    machine = playing()
    machine.begin_load(URL_A)
    # the old session's INTERRUPTED idle carries the (identical) url: session 1 is spent
    assert machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.INTERRUPTED)).stale
    assert machine.state is S.LOADING
    assert machine.feed(media(CastState.PLAYING, 2, URL_A)).state is S.PLAYING
    ended = machine.feed(media(CastState.IDLE, 2, URL_A, IdleReason.FINISHED)).ended
    assert ended == LoadEnded(2, EndReason.FINISHED)


def test_hevc_sequence_ends_exactly_once_with_104() -> None:
    machine = online()
    machine.begin_load(URL_A)
    seq: list[CastEvent] = [
        media(CastState.IDLE, 7, URL_A, IdleReason.INTERRUPTED),  # old session, spurious
        media(CastState.BUFFERING, 8, URL_A),
        media(CastState.PLAYING, 8, URL_A),
        LoadFailure(LoadFailureKind.ERROR, 104, "MEDIA_SRC_NOT_SUPPORTED"),
        LoadFailure(LoadFailureKind.ERROR, 104, "MEDIA_SRC_NOT_SUPPORTED"),
        media(CastState.IDLE, 8, URL_A, IdleReason.ERROR),
        media(CastState.IDLE, 8, URL_A, IdleReason.ERROR),  # duplicate
    ]
    ends = [e for ev in seq if (e := machine.feed(ev).ended) is not None]
    assert ends == [LoadEnded(1, EndReason.ERROR, 104)]
    assert machine.state is S.IDLE


def test_404_sequence_ends_exactly_once_without_code() -> None:
    machine = online()
    machine.begin_load(URL_A)
    seq: list[CastEvent] = [
        LoadFailure(LoadFailureKind.LOAD_FAILED, None, "unknown"),
        media(CastState.IDLE, 7, URL_A, IdleReason.INTERRUPTED),
        media(CastState.IDLE, 8, URL_A, IdleReason.ERROR),
    ]
    ends = [e for ev in seq if (e := machine.feed(ev).ended) is not None]
    assert ends == [LoadEnded(1, EndReason.ERROR, None)]


FOREIGN: list[CastEvent] = [
    media(CastState.IDLE, 9000, None),
    media(CastState.IDLE, 9000, None, IdleReason.FINISHED),
    media(CastState.IDLE, 9000, None, IdleReason.ERROR),
    media(CastState.PLAYING, 9000, FOREIGN_URL),
    media(CastState.PAUSED, 9000, FOREIGN_URL),
    media(CastState.UNKNOWN, None, None),
]


def _prepare(kind: str) -> PlaybackMachine:
    machine = online()
    if kind == "idle":
        return machine
    machine.begin_load(URL_A)
    if kind == "loading":
        return machine
    machine.feed(media(CastState.BUFFERING, 1, URL_A))
    if kind == "buffering":
        return machine
    machine.feed(media(CastState.PLAYING, 1, URL_A))
    if kind == "playing":
        return machine
    if kind == "paused":
        machine.feed(media(CastState.PAUSED, 1, URL_A))
        return machine
    assert kind == "finished"
    machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.FINISHED))
    return machine


@pytest.mark.parametrize("kind", ["idle", "loading", "buffering", "playing", "paused", "finished"])
@pytest.mark.parametrize("event", FOREIGN, ids=lambda e: f"{e.state.name}-{e.idle_reason}")  # type: ignore[attr-defined]
def test_foreign_session_never_changes_state_or_ends_a_load(kind: str, event: CastEvent) -> None:
    machine = _prepare(kind)
    state, generation = machine.state, machine.generation
    step = machine.feed(event)
    assert step.stale and not step.changed and step.ended is None
    assert machine.state is state and machine.generation == generation


@pytest.mark.parametrize("kind", ["idle", "loading", "buffering", "playing", "paused", "finished"])
@pytest.mark.parametrize("bad", [ConnectionState.DISCONNECTED])  # FAILED keeps it (M4.4.3)
def test_disconnect_in_every_state(kind: str, bad: ConnectionState) -> None:
    machine = _prepare(kind)
    active = kind in ("loading", "buffering", "playing", "paused")
    generation = machine.generation
    step = machine.feed(ConnectionEvent(bad))
    assert machine.state is S.DISCONNECTED
    assert machine.generation == generation + 1
    expected = LoadEnded(1, EndReason.INTERRUPTED) if active else None
    assert step.ended == expected
    with pytest.raises(NotConnectedError):
        machine.begin_load(URL_B)
    assert machine.generation == generation + 1
    # back online: a clean idle, a fresh load works
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    assert machine.state is S.IDLE
    assert machine.begin_load(URL_B) == generation + 2


@pytest.mark.parametrize("kind", ["loading", "buffering", "playing", "paused"])
def test_socket_loss_and_reconnect_resumes_same_state_without_ending(kind: str) -> None:
    machine = _prepare(kind)
    state = machine.state
    assert machine.feed(ConnectionEvent(ConnectionState.LOST)).ended is None
    assert machine.state is S.CONNECTING
    assert machine.feed(ConnectionEvent(ConnectionState.CONNECTED)).ended is None
    assert machine.state is state


def test_logs_never_contain_the_url_or_token(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="chromecastplaylist")
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.BUFFERING, 1, URL_A))
    machine.feed(LoadFailure(LoadFailureKind.ERROR, 104, "x"))
    machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.ERROR))
    machine.begin_load(URL_B)
    machine.cancel()
    assert caplog.records  # something was logged
    text = caplog.text
    assert "tokenA" not in text and "tokenB" not in text and "192.0.2.1" not in text


# -- properties -----------------------------------------------------------------------------

_ids = st.none() | st.integers(1, 4)
_load_events: st.SearchStrategy[CastEvent] = st.builds(
    media,
    st.sampled_from(list(CastState)),
    _ids,
    st.sampled_from([None, FOREIGN_URL, URL_B]),  # never the load's own url
    st.none() | st.sampled_from(list(IdleReason)),
)


@settings(max_examples=200)
@given(st.lists(_load_events, max_size=30))
def test_statuses_without_the_loads_url_never_leave_loading(events: list[CastEvent]) -> None:
    machine = online()
    machine.begin_load(URL_A)
    for event in events:
        step = machine.feed(event)
        assert step.stale and step.ended is None
    assert machine.state is S.LOADING


@settings(max_examples=200)
@given(
    st.lists(
        st.one_of(
            st.builds(
                media,
                st.sampled_from(list(CastState)),
                _ids,
                st.sampled_from([None, URL_A, URL_B]),
                st.none() | st.sampled_from(list(IdleReason)),
            ),
            st.builds(ConnectionEvent, st.sampled_from(list(ConnectionState))),
            st.sampled_from(["a", "b", "cancel"]),
        ),
        max_size=40,
    )
)
def test_generation_never_decreases_and_ended_never_exceeds_it(
    events: list[CastEvent | str],
) -> None:
    machine = online()
    last = machine.generation
    for event in events:
        step = None
        if event == "cancel":
            step = machine.cancel()
        elif isinstance(event, str):
            with contextlib.suppress(NotConnectedError):
                machine.begin_load(URL_A if event == "a" else URL_B)
        else:
            step = machine.feed(event)
        assert machine.generation >= last
        last = machine.generation
        if step is not None and step.ended is not None:
            assert 1 <= step.ended.generation <= machine.generation


# ----------------------------------------------------------------------
# M4.4 device round tester: break-it tests for the plain-IDLE rule of PlaybackMachine.


def test_plain_idle_of_an_old_session_with_the_new_url_stays_dropped() -> None:
    machine = playing(URL_A, session=1)
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.IDLE, 1, URL_B)).stale  # old session, carried-over URL
    assert machine.feed(media(CastState.PLAYING, 1, URL_B)).stale
    assert machine.state is S.LOADING
    assert machine.feed(media(CastState.PLAYING, 2, URL_B)).state is S.PLAYING


def test_plain_idle_then_cancelled_idle_of_the_same_session_is_dropped_for_good() -> None:
    machine = online()
    machine.begin_load(URL_A)
    assert machine.feed(media(CastState.IDLE, 1, URL_A)).stale
    step = machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.CANCELLED))
    assert step.stale and step.ended is None and machine.state is S.LOADING
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).stale
    assert machine.state is S.LOADING


def test_plain_idle_then_foreign_buffering_with_another_url_is_not_adopted() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.IDLE, 4, URL_A))
    assert machine.feed(media(CastState.BUFFERING, 4, FOREIGN_URL)).stale
    assert machine.feed(media(CastState.PLAYING, 4, URL_A)).stale  # poisoned by the foreign one
    assert machine.state is S.LOADING


def test_plain_idle_then_playing_with_our_url_is_ours() -> None:
    """Documented limit: a session that reports our URL and then plays is taken as ours."""
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.IDLE, 9, URL_A))
    assert machine.feed(media(CastState.PLAYING, 9, URL_A)).state is S.PLAYING


def test_stale_statuses_after_stop_are_dropped_even_after_a_plain_idle() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.IDLE, 1, URL_A))
    assert machine.cancel().ended == LoadEnded(1, EndReason.CANCELLED)
    for state in (CastState.BUFFERING, CastState.PLAYING):
        assert machine.feed(media(state, 1, URL_A)).stale
    assert machine.state is S.IDLE and not machine.has_load


def test_plain_idle_then_reconnect_then_playing_adopts() -> None:
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.IDLE, 1, URL_A))
    machine.feed(ConnectionEvent(ConnectionState.LOST))
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    assert machine.state is S.LOADING  # no session yet: nothing to resync
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).state is S.PLAYING


def test_plain_idle_of_a_superseded_unadopted_load_is_not_adopted_by_the_next_load() -> None:
    """Load A (plain IDLE seen, never adopted), then load B: A's session must not become B's
    unless it reports B's URL while playing (it cannot, A's URL stays on it)."""
    machine = online()
    machine.begin_load(URL_A)
    machine.feed(media(CastState.IDLE, 1, URL_A))
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.BUFFERING, 1, URL_A)).stale
    assert machine.feed(media(CastState.PLAYING, 2, URL_B)).state is S.PLAYING


def test_takeover_plain_idle_of_foreign_session_while_playing_is_dropped() -> None:
    machine = playing()
    assert machine.feed(media(CastState.IDLE, 8, FOREIGN_URL)).stale
    assert machine.feed(media(CastState.PLAYING, 8, FOREIGN_URL)).stale
    assert machine.state is S.PLAYING


_EVENTS = st.one_of(
    st.tuples(
        st.just("media"),
        st.sampled_from(list(CastState)),
        st.integers(1, 4),
        st.sampled_from([URL_A, URL_B, FOREIGN_URL, None]),
        st.sampled_from([None, *IdleReason]),
    ),
    st.tuples(st.just("load"), st.sampled_from([URL_A, URL_B])),
    st.tuples(st.just("cancel")),
    st.tuples(st.just("conn"), st.sampled_from([ConnectionState.LOST, ConnectionState.CONNECTED])),
)


@settings(max_examples=300, deadline=None)
@given(st.lists(_EVENTS, max_size=40))
def test_property_ended_only_for_the_current_generation_and_once(events: list[tuple]) -> None:  # type: ignore[type-arg]
    machine = online()
    current: int | None = None
    ended: list[int] = []
    for event in events:
        if event[0] == "load":
            if machine.state in (S.DISCONNECTED, S.CONNECTING):
                continue
            current = machine.begin_load(event[1])
            continue
        if event[0] == "cancel":
            step = machine.cancel()
            current = None
        elif event[0] == "conn":
            step = machine.feed(ConnectionEvent(event[1]))
        else:
            step = machine.feed(media(event[1], event[2], event[3], event[4]))
        if step.ended is not None:
            assert step.ended.generation == current or event[0] == "cancel"
            assert step.ended.generation not in ended
            ended.append(step.ended.generation)
            current = None


# ----------------------------------------------------------------------
# M4.8.2 tester break-its: the "forget seen session ids when our app restarts" rule.
#
# The rule must keep the M4.2 guarantee (inside one run of our receiver app a seen session id
# never
# counts again) and only reopen ids when the app really restarted (a receiver status that is not
# ours, then ours).

FOREIGN_APP_ID = "233637DE"


def _app(app_id: str | None) -> ReceiverStatus:
    return ReceiverStatus(app_id, None, 1.0, False, False)


def _ours() -> ReceiverStatus:
    return _app(DMR_APP_ID)


def _adopt(machine: PlaybackMachine, url: str, session: int) -> None:
    machine.begin_load(url)
    step = machine.feed(media(CastState.BUFFERING, session, url))
    assert not step.stale and step.state is S.BUFFERING, f"session {session} not adopted"


# -- within one app run the old session never comes back --------------------------------------


@pytest.mark.parametrize(
    "late",
    [
        pytest.param((CastState.IDLE, IdleReason.INTERRUPTED), id="idle-interrupted"),
        pytest.param((CastState.IDLE, IdleReason.FINISHED), id="idle-finished"),
        pytest.param((CastState.IDLE, IdleReason.CANCELLED), id="idle-cancelled"),
        pytest.param((CastState.IDLE, None), id="idle-plain"),
        pytest.param((CastState.PLAYING, None), id="playing"),
        pytest.param((CastState.UNKNOWN, None), id="unknown"),
    ],
)
def test_old_session_stays_dead_when_ours_receiver_statuses_arrive_between(
    late: tuple[CastState, IdleReason | None],
) -> None:
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.begin_load(URL_B)
    machine.feed(_ours())  # a volume change, a duplicate: our app is still the same run
    state, reason = late
    step = machine.feed(media(state, 1, URL_B, reason))  # pychromecast carries the new url over
    assert step.stale and step.ended is None
    machine.feed(_ours())
    assert machine.feed(media(CastState.PLAYING, 1, URL_B)).stale  # poisoned, never adopted
    assert machine.feed(media(CastState.BUFFERING, 2, URL_B)).state is S.BUFFERING
    assert machine.state is S.BUFFERING


def test_seek_restart_in_the_same_run_ids_keep_growing_and_old_ones_stay_spent() -> None:
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    for session, url in ((2, URL_B), (3, URL_C)):
        machine.feed(_ours())
        _adopt(machine, url, session)
    for old, url in ((1, URL_C), (2, URL_C)):
        assert machine.feed(media(CastState.PLAYING, old, url)).stale
    assert machine.state is S.BUFFERING


def test_our_own_stop_then_play_in_the_same_run_keeps_old_ids_spent() -> None:
    """Stop does not close the app on the Gen1 (no receiver status): session 1 stays spent."""
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.CANCELLED))
    machine.cancel()
    machine.feed(_ours())
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.PLAYING, 1, URL_B)).stale
    assert machine.feed(media(CastState.PLAYING, 2, URL_B)).state is S.PLAYING


def test_another_senders_session_on_our_app_is_dropped_and_ours_still_adopts() -> None:
    """Known limit: the same receiver app id for the other sender cannot be told apart, so the
    seen ids are not forgotten; ids are unique within the run, so it costs nothing."""
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.PLAYING, 7, "http://other/clip.mp4")).stale
    machine.feed(_ours())
    assert machine.feed(media(CastState.PLAYING, 2, URL_B)).state is S.PLAYING


# -- id 1 again after the app really restarted -------------------------------------------------


@pytest.mark.parametrize(
    "switch",
    [
        pytest.param([None, DMR_APP_ID], id="null-ours"),
        pytest.param([FOREIGN_APP_ID, DMR_APP_ID], id="foreign-ours"),
        pytest.param([None, FOREIGN_APP_ID, None, DMR_APP_ID], id="two-quick-switches"),
        pytest.param([FOREIGN_APP_ID, None, FOREIGN_APP_ID, DMR_APP_ID, DMR_APP_ID], id="flapping"),
        pytest.param([None, None, DMR_APP_ID, None, DMR_APP_ID], id="null-twice-then-again"),
    ],
)
def test_session_one_is_adopted_in_every_relaunched_run(switch: list[str | None]) -> None:
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.cancel()  # the service releases the load before the machine sees the status
    for app in switch:
        machine.feed(_app(app))
    # the resume load of the Gen1 order: media without session, plain IDLE of 1, ours, BUFFERING
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.UNKNOWN, None, URL_B)).stale
    assert machine.feed(media(CastState.IDLE, 1, URL_B)).stale
    machine.feed(_ours())
    assert machine.feed(media(CastState.BUFFERING, 1, URL_B)).state is S.BUFFERING
    assert machine.feed(media(CastState.PLAYING, 1, URL_B)).state is S.PLAYING


def test_ours_foreign_ours_foreign_ours_with_session_one_each_time() -> None:
    machine = online()
    machine.feed(_ours())
    for url in (URL_A, URL_B, URL_C, URL_A):
        _adopt(machine, url, 1)
        assert machine.feed(media(CastState.PLAYING, 1, url)).state is S.PLAYING
        machine.cancel()  # the service releases on the takeover
        machine.feed(_app(FOREIGN_APP_ID))
        machine.feed(_ours())


def test_the_old_apps_late_statuses_between_null_and_ours_are_not_adopted() -> None:
    """Old session 1 reports after ``app=null``: its content is the old URL, so the resume load
    does not adopt it; the relaunched app's session 1 (same id) is still adopted after."""
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.cancel()
    machine.feed(_app(None))
    machine.begin_load(URL_B)
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).stale
    assert machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.INTERRUPTED)).stale
    machine.feed(_ours())  # first ours after not-ours: forgets the id the stale status marked
    assert machine.feed(media(CastState.BUFFERING, 1, URL_B)).state is S.BUFFERING


def test_known_limit_a_late_old_status_after_the_new_app_started_poisons_its_id() -> None:
    """Documents a limit, not a wish: a status of the OLD app's session 1 that arrives after our
    relaunched app's first status would be mistaken for a repeat of session 1. The device does
    not do this (the old app is gone), so the rule accepts it."""
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.cancel()
    machine.feed(_app(None))
    machine.feed(_ours())
    machine.begin_load(URL_B)
    machine.feed(media(CastState.PLAYING, 1, URL_A))  # the impossible late status
    assert machine.feed(media(CastState.BUFFERING, 1, URL_B)).stale


def test_first_ever_status_not_ours_then_ours_on_connect() -> None:
    machine = online()  # fresh run with another app on the TV
    machine.feed(_app(FOREIGN_APP_ID))
    assert machine.feed(media(CastState.PLAYING, 1, "http://other/x.mp4")).stale
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)


def test_first_ever_status_ours_then_load_one() -> None:
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)


# -- reconnect resync with receiver statuses between -------------------------------------------


def test_resync_continues_our_session_with_a_receiver_status_between() -> None:
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.feed(ConnectionEvent(ConnectionState.LOST))
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    machine.feed(_ours())
    step = machine.feed(media(CastState.PLAYING, 1, URL_A))
    assert not step.stale and step.ended is None and machine.state is S.PLAYING


def test_resync_after_the_app_died_in_the_outage_ends_the_load_once() -> None:
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.feed(ConnectionEvent(ConnectionState.LOST))
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    machine.feed(_app(None))
    step = machine.feed(media(CastState.UNKNOWN, None, None))
    assert step.ended is not None and machine.state is S.IDLE
    assert machine.feed(media(CastState.IDLE, 1, URL_A, IdleReason.FINISHED)).ended is None


def test_resync_foreign_then_ours_relaunch_does_not_resurrect_the_old_load() -> None:
    """A foreign app ran during the outage; our app came back and reuses id 1 for a NEW session:
    the resync status (id 1) still counts as ours only because no one ended the load. The service
    releases the load at the foreign status, so the machine has none by then."""
    machine = online()
    machine.feed(_ours())
    _adopt(machine, URL_A, 1)
    machine.feed(ConnectionEvent(ConnectionState.LOST))
    machine.feed(ConnectionEvent(ConnectionState.CONNECTED))
    machine.feed(_app(FOREIGN_APP_ID))
    machine.cancel()  # service: takeover release
    assert not machine.has_load
    machine.feed(_ours())
    assert machine.feed(media(CastState.PLAYING, 1, URL_A)).stale  # no load, nothing adopted


# -- property: receiver statuses of our running app never change what the machine does -------

_ours_between = st.lists(st.booleans(), min_size=1, max_size=40)


@settings(max_examples=300)
@given(st.lists(_events, max_size=40), _ours_between)
def test_ours_receiver_statuses_are_invisible_to_the_media_rules(
    script: list[CastEvent | str], insert: list[bool]
) -> None:
    def run(with_receiver: bool) -> list[tuple[object, ...]]:
        machine = online()
        machine.feed(_ours())
        out: list[tuple[object, ...]] = []
        for index, item in enumerate(script):
            if with_receiver and insert[index % len(insert)]:
                machine.feed(_ours())
            if item == "cancel":
                step = machine.cancel()
            elif isinstance(item, str):
                try:
                    machine.begin_load(URL_A if item == "load_a" else URL_B)
                except Exception:  # offline: same outcome in both runs
                    out.append(("offline",))
                continue
            else:
                step = machine.feed(item)
            out.append((step.state, step.changed, step.ended, step.stale))
        return out

    assert run(True) == run(False)
