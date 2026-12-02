"""M8.1.1: MPRIS media keys. Pure view tests, then a real dbus-daemon on a private bus."""

import asyncio
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from dbus_fast import Message, MessageType, Variant
from dbus_fast.aio import MessageBus

from chromecastplaylist import mpris
from chromecastplaylist.core import commands as cmd
from chromecastplaylist.core.events import (
    DeviceState,
    DeviceSummary,
    Event,
    PlanInfo,
    PlayerState,
    PositionChanged,
    Progress,
    QueueEntry,
    QueueState,
    Snapshot,
    StateChanged,
    VolumeState,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan

if sys.platform != "linux":
    pytest.skip("MPRIS is Linux only", allow_module_level=True)


ITEM = "item-1"
PLAN = PlanInfo(PlayPlan(PlayMode.REMUX, "mp4", 0, 1, video_codec="copy", audio_codec="copy"))


def snap(
    state: PlayerState = PlayerState.PLAYING,
    *,
    position: float = 10.0,
    duration: float | None = 600.0,
    loaded: bool = True,
    device: bool = True,
    entries: bool = True,
    volume: float | None = 0.5,
) -> Snapshot:
    return Snapshot(
        state=state,
        progress=Progress(position=position, duration=duration),
        devices=DeviceState(
            available=(DeviceSummary("dev-1", "Living room"),), selected="dev-1" if device else None
        ),
        volume=VolumeState(level=volume),
        queue=QueueState(
            entries=(QueueEntry(ITEM, "Episode 1", duration=duration),) if entries else (),
            current_item_id=ITEM if entries else None,
        ),
        plan=PLAN if loaded else None,
    )


class FakeCore:
    """Records commands; ``emit`` delivers an event as the core thread would."""

    def __init__(self, first: Snapshot) -> None:
        self.first = first
        self.commands: list[cmd.Command] = []
        self.callback: Callable[[Event], None] | None = None
        self.unsubscribed = threading.Event()

    def dispatch(self, command: cmd.Command, done: Any = None) -> bool:
        self.commands.append(command)
        return True

    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]:
        self.callback = callback
        callback(self.first)
        return self.unsubscribed.set

    def emit(self, event: Event) -> None:
        assert self.callback is not None
        self.callback(event)


# ---------------------------------------------------------------------------------------------
# Pure view
# ---------------------------------------------------------------------------------------------


def test_track_id_is_a_valid_object_path_for_any_item_id() -> None:
    assert mpris.track_id(None) == mpris.NO_TRACK
    path = mpris.track_id("a/b c-é")
    assert path.startswith(mpris.TRACK_PREFIX)
    assert path[len(mpris.TRACK_PREFIX) :].isalnum()
    assert mpris.track_id("x") != mpris.track_id("y")


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (PlayerState.PLAYING, "Playing"),
        (PlayerState.BUFFERING, "Playing"),
        (PlayerState.PAUSED, "Paused"),
        (PlayerState.IDLE, "Stopped"),
        (PlayerState.LOADING, "Stopped"),
        (PlayerState.FINISHED, "Stopped"),
        (PlayerState.DISCONNECTED, "Stopped"),
        (PlayerState.CONNECTING, "Stopped"),
    ],
)
def test_playback_status(state: PlayerState, status: str) -> None:
    assert mpris.playback_status(snap(state)) == status


def test_metadata_length_is_int64_even_for_a_short_file() -> None:
    meta = mpris.metadata(snap(duration=12.5))
    assert meta["mpris:length"] == Variant("x", 12_500_000)
    assert meta["xesam:title"] == Variant("s", "Episode 1")
    assert meta["mpris:trackid"] == Variant("o", mpris.track_id(ITEM))


def test_metadata_without_a_loaded_item_is_no_track_only() -> None:
    assert mpris.metadata(snap(loaded=False)) == {"mpris:trackid": Variant("o", mpris.NO_TRACK)}
    assert mpris.metadata(snap(entries=False)) == {"mpris:trackid": Variant("o", mpris.NO_TRACK)}


def test_metadata_without_duration_has_no_length() -> None:
    assert "mpris:length" not in mpris.metadata(snap(duration=None))


@pytest.mark.parametrize(
    ("s", "play", "seek"),
    [
        (snap(), True, True),
        (snap(device=False), False, False),
        (snap(PlayerState.DISCONNECTED), False, False),
        (snap(PlayerState.CONNECTING), False, False),
        (snap(entries=False), False, False),
        (snap(loaded=False), True, False),
        (snap(duration=None), True, False),
        (snap(PlayerState.LOADING), True, False),
        (snap(PlayerState.PAUSED), True, True),
    ],
)
def test_can_play_and_can_seek(s: Snapshot, play: bool, seek: bool) -> None:
    assert mpris.can_play(s) is play
    assert mpris.can_seek(s) is seek


# ---------------------------------------------------------------------------------------------
# Player without a bus (methods are plain Python calls)
# ---------------------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def player(s: Snapshot) -> tuple[mpris.Player, FakeCore, Clock]:
    core, clock = FakeCore(s), Clock()
    p = mpris.Player(core, clock)
    p.on_event(s)
    return p, core, clock


def test_play_pause_toggles_from_the_state() -> None:
    p, core, _ = player(snap(PlayerState.PLAYING))
    p.PlayPause()
    p.on_event(StateChanged(PlayerState.PAUSED))
    p.PlayPause()
    assert core.commands == [cmd.Pause(), cmd.Play()]


def test_play_and_pause_have_no_effect_when_already_there() -> None:
    p, core, _ = player(snap(PlayerState.PLAYING))
    p.Play()
    p.on_event(StateChanged(PlayerState.PAUSED))
    p.Pause()
    assert core.commands == []


@pytest.mark.parametrize(
    "s", [snap(device=False), snap(entries=False), snap(PlayerState.CONNECTING)]
)
def test_nothing_is_sent_when_controls_are_off(s: Snapshot) -> None:
    p, core, _ = player(s)
    p.PlayPause()
    p.Play()
    p.Next()
    p.Previous()
    p.Stop()
    p.Seek(5 * 1_000_000)
    p.SetPosition(mpris.track_id(ITEM), 1)
    assert core.commands == []


def test_next_previous_stop() -> None:
    p, core, _ = player(snap())
    p.Next()
    p.Previous()
    p.Stop()
    assert core.commands == [cmd.Next(), cmd.Previous(), cmd.Stop()]


def test_position_extrapolates_while_playing_and_is_clamped() -> None:
    p, _, clock = player(snap(position=10.0, duration=600.0))
    clock.now += 2.5
    assert p.Position == 12_500_000
    clock.now += 10_000
    assert p.Position == 600_000_000
    p.on_event(StateChanged(PlayerState.PAUSED))
    p.on_event(PositionChanged(Progress(30.0, 600.0)))
    clock.now += 5
    assert p.Position == 30_000_000


def test_seek_is_relative_clamped_at_zero_and_past_the_end_is_next() -> None:
    p, core, _ = player(snap(position=10.0, duration=600.0))
    p.Seek(5_000_000)
    p.Seek(-60_000_000)
    p.Seek(700_000_000)
    assert core.commands == [cmd.Seek(15.0), cmd.Seek(0.0), cmd.Next()]


def test_set_position_checks_track_and_range() -> None:
    p, core, _ = player(snap(duration=600.0))
    p.SetPosition(mpris.track_id("other"), 1_000_000)
    p.SetPosition(mpris.track_id(ITEM), -1)
    p.SetPosition(mpris.track_id(ITEM), 601_000_000)
    p.SetPosition(mpris.track_id(ITEM), 42_000_000)
    assert core.commands == [cmd.Seek(42.0)]


def test_volume_set_is_clamped_and_needs_a_known_level() -> None:
    p, core, _ = player(snap())
    p.Volume = 1.7
    p.Volume = -1.0
    p.Volume = float("nan")
    p.Volume = float("inf")
    assert core.commands == [cmd.SetVolume(1.0), cmd.SetVolume(0.0)]
    q, core2, _ = player(snap(volume=None))
    q.Volume = 0.5
    assert core2.commands == []
    assert q.Volume == 0.0
    r, core3, _ = player(snap(device=False))
    r.Volume = 0.5
    assert core3.commands == []


def test_seeked_only_on_a_jump_within_one_item(monkeypatch: pytest.MonkeyPatch) -> None:
    p, _, clock = player(snap(position=10.0))
    sent: list[int] = []
    monkeypatch.setattr(p, "Seeked", sent.append)
    clock.now += 1.0
    p.on_event(PositionChanged(Progress(11.0, 600.0)))  # normal playback
    clock.now += 1.0
    p.on_event(PositionChanged(Progress(300.0, 600.0)))  # a seek
    assert sent == [300_000_000]
    p.on_event(snap(position=0.0, loaded=False))  # new snapshot, nothing loaded
    p.on_event(PositionChanged(Progress(200.0, 600.0)))
    assert sent == [300_000_000]


def test_properties_changed_carries_only_what_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    p, _, _ = player(snap(PlayerState.PLAYING))
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(p, "emit_properties_changed", emitted.append)
    p.on_event(StateChanged(PlayerState.PAUSED))
    p.on_event(PositionChanged(Progress(11.0, 600.0)))  # position does not emit
    assert emitted == [{"PlaybackStatus": "Paused"}]


# ---------------------------------------------------------------------------------------------
# Real bus (private dbus-daemon; never the user's session bus)
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def bus_address(tmp_path: Path) -> Iterator[str]:
    daemon = shutil.which("dbus-daemon")
    if daemon is None:
        pytest.skip("no dbus-daemon")
    address = f"unix:path={tmp_path / 'bus'}"
    proc = subprocess.Popen(
        [
            daemon,
            "--session",
            "--nofork",
            "--nopidfile",
            f"--address={address}",
            "--print-address=1",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        proc.stdout.readline()  # printed once it listens
        yield address
    finally:
        proc.terminate()
        proc.wait(5)


@pytest.fixture
def service(bus_address: str) -> Iterator[tuple[mpris.MprisService, FakeCore]]:
    core = FakeCore(snap(duration=12.5))
    svc = mpris.MprisService(core, bus_address=bus_address)
    assert svc.start()
    yield svc, core
    svc.stop()


async def _client(address: str) -> MessageBus:
    return await MessageBus(bus_address=address).connect()


async def _get(bus: MessageBus, name: str, iface: str, prop: str) -> Variant:
    reply = await bus.call(
        Message(
            destination=name,
            path=mpris.OBJECT_PATH,
            interface="org.freedesktop.DBus.Properties",
            member="Get",
            signature="ss",
            body=[iface, prop],
        )
    )
    assert reply is not None
    assert reply.message_type is MessageType.METHOD_RETURN, reply.body
    value = reply.body[0]
    assert isinstance(value, Variant)
    return value


async def _call(
    bus: MessageBus, member: str, signature: str = "", body: list[Any] | None = None
) -> None:
    reply = await bus.call(
        Message(
            destination=mpris.BUS_NAME,
            path=mpris.OBJECT_PATH,
            interface="org.mpris.MediaPlayer2.Player",
            member=member,
            signature=signature,
            body=body or [],
        )
    )
    assert reply is not None
    assert reply.message_type is MessageType.METHOD_RETURN, reply.body


async def _eventually(check: Callable[[], bool], within: float = 3.0) -> None:
    end = time.monotonic() + within
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.02)


PLAYER = "org.mpris.MediaPlayer2.Player"


async def test_bus_properties_have_the_spec_types(
    service: tuple[mpris.MprisService, FakeCore], bus_address: str
) -> None:
    svc, _ = service
    assert svc.bus_name == mpris.BUS_NAME
    bus = await _client(bus_address)
    try:
        meta = await _get(bus, mpris.BUS_NAME, PLAYER, "Metadata")
        assert meta.signature == "a{sv}"
        assert meta.value["mpris:length"] == Variant("x", 12_500_000)
        assert meta.value["mpris:trackid"].signature == "o"
        assert (await _get(bus, mpris.BUS_NAME, PLAYER, "Position")).signature == "x"
        assert (await _get(bus, mpris.BUS_NAME, PLAYER, "PlaybackStatus")).value == "Playing"
        assert (await _get(bus, mpris.BUS_NAME, PLAYER, "CanControl")).value is True
        root = "org.mpris.MediaPlayer2"
        assert (await _get(bus, mpris.BUS_NAME, root, "Identity")).value == "ChromecastPlaylist"
        assert (await _get(bus, mpris.BUS_NAME, root, "DesktopEntry")).value == "chromecastplaylist"
        assert (await _get(bus, mpris.BUS_NAME, root, "SupportedUriSchemes")).signature == "as"
    finally:
        bus.disconnect()


async def test_bus_methods_dispatch_commands(
    service: tuple[mpris.MprisService, FakeCore], bus_address: str
) -> None:
    _, core = service
    bus = await _client(bus_address)
    try:
        await _call(bus, "PlayPause")
        await _call(bus, "Next")
        await _call(bus, "Seek", "x", [2_000_000])
        await _call(bus, "SetPosition", "ox", [mpris.track_id(ITEM), 1_000_000])
        await _eventually(lambda: len(core.commands) == 4)
        assert core.commands[:2] == [cmd.Pause(), cmd.Next()]
        assert isinstance(core.commands[2], cmd.Seek)
        assert core.commands[3] == cmd.Seek(1.0)
    finally:
        bus.disconnect()


async def test_bus_emits_properties_changed_on_core_events(
    service: tuple[mpris.MprisService, FakeCore], bus_address: str
) -> None:
    _, core = service
    bus = await _client(bus_address)
    seen: list[Message] = []
    try:
        await bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=["type='signal',interface='org.freedesktop.DBus.Properties'"],
            )
        )
        bus.add_message_handler(
            lambda m: seen.append(m) if m.member == "PropertiesChanged" else None
        )
        core.emit(StateChanged(PlayerState.PAUSED))
        await _eventually(lambda: bool(seen))
        iface, changed, _invalid = seen[0].body
        assert iface == PLAYER
        assert changed == {"PlaybackStatus": Variant("s", "Paused")}
    finally:
        bus.disconnect()


async def test_second_instance_takes_the_per_instance_name(
    service: tuple[mpris.MprisService, FakeCore], bus_address: str
) -> None:
    other = mpris.MprisService(FakeCore(snap()), bus_address=bus_address)
    try:
        assert other.start()
        assert other.bus_name is not None
        assert other.bus_name.startswith(mpris.BUS_NAME + ".instance")
    finally:
        other.stop()


def test_stop_unsubscribes_and_ends_the_thread(bus_address: str) -> None:
    core = FakeCore(snap())
    svc = mpris.MprisService(core, bus_address=bus_address)
    assert svc.start()
    svc.stop()
    assert core.unsubscribed.is_set()
    assert not any(t.name == "mpris" for t in threading.enumerate())
    svc.stop()  # idempotent


def test_no_bus_means_off_not_a_crash(tmp_path: Path) -> None:
    core = FakeCore(snap())
    svc = mpris.MprisService(core, bus_address=f"unix:path={tmp_path / 'none'}")
    assert svc.start() is False
    assert core.callback is None
    svc.stop()


@pytest.mark.gui
def test_desktop_app_runs_media_keys_on_the_real_core(
    qapp: Any, monkeypatch: pytest.MonkeyPatch, bus_address: str, tmp_path: Path
) -> None:
    from chromecastplaylist import app as app_mod
    from helpers.ui import make_service

    monkeypatch.setattr(mpris, "MprisService", partial(mpris.MprisService, bus_address=bus_address))
    desktop = app_mod.DesktopApp(
        qapp, make_service(tmp_path), check=lambda _p: None, media_keys=True
    )
    desktop.start()
    try:
        assert desktop.mpris is not None
        assert desktop.mpris.bus_name == mpris.BUS_NAME
        assert desktop.mpris.player is not None
    finally:
        desktop.stop()
    assert desktop.mpris is None
    assert not any(t.name == "mpris" for t in threading.enumerate())


def test_desktop_app_has_media_keys_off_by_default() -> None:
    from chromecastplaylist import app as app_mod

    assert app_mod.DesktopApp.__init__.__kwdefaults__ == {"media_keys": False}


# ----------------------------------------------------------------------
# M8.1.1 tester: break MPRIS on a private bus (bad input, extremes, read-only, bus death).

if sys.platform != "linux":
    pytest.skip("MPRIS is Linux only", allow_module_level=True)


I64 = 2**63


async def _raw(bus: MessageBus, member: str, sig: str, body: list[Any], iface: str = PLAYER) -> Any:
    return await bus.call(
        Message(
            destination=mpris.BUS_NAME,
            path=mpris.OBJECT_PATH,
            interface=iface,
            member=member,
            signature=sig,
            body=body,
        )
    )


async def _set(bus: MessageBus, prop: str, sig: str, value: Any) -> Any:
    return await _raw(
        bus, "Set", "ssv", [PLAYER, prop, Variant(sig, value)], "org.freedesktop.DBus.Properties"
    )


async def test_bad_calls_error_and_the_service_survives(service: Any, bus_address: str) -> None:
    _svc, core = service
    bus = await _client(bus_address)
    try:
        for member, sig, body in [
            ("Seek", "s", ["x"]),
            ("Seek", "", []),
            ("SetPosition", "sx", ["not a path", 5]),
            ("NoSuchMethod", "", []),
        ]:
            reply = await _raw(bus, member, sig, body)
            assert reply.message_type is MessageType.ERROR, member
        assert core.commands == []
        # extremes: no crash, a command or nothing
        for off in (-I64, I64 - 1):
            reply = await _raw(bus, "Seek", "x", [off])
            assert reply.message_type is MessageType.METHOD_RETURN
        assert core.commands[0] == cmd.Seek(0.0)
        assert core.commands[1] == cmd.Next()
        for pos in (-1, I64 - 1):
            await _raw(bus, "SetPosition", "ox", [mpris.track_id("item-1"), pos])
        assert len(core.commands) == 2
        await _call(bus, "PlayPause")  # still alive
        assert isinstance(core.commands[-1], cmd.Pause)
    finally:
        bus.disconnect()


async def test_read_only_and_non_finite_writes(service: Any, bus_address: str) -> None:
    _svc, core = service
    bus = await _client(bus_address)
    try:
        for prop, sig, val in [("PlaybackStatus", "s", "Playing"), ("Rate", "d", 2.0)]:
            assert (await _set(bus, prop, sig, val)).message_type is MessageType.ERROR
        for v in (float("nan"), float("inf"), float("-inf")):
            await _set(bus, "Volume", "d", v)
        assert core.commands == []
        await _set(bus, "Volume", "d", -3.0)
        await _set(bus, "Volume", "d", 9.0)
        assert core.commands == [cmd.SetVolume(0.0), cmd.SetVolume(1.0)]
    finally:
        bus.disconnect()


async def test_length_is_int64_and_no_path_on_bus(service: Any, bus_address: str) -> None:
    bus = await _client(bus_address)
    try:
        meta = (await _get(bus, mpris.BUS_NAME, PLAYER, "Metadata")).value
        assert meta["mpris:length"].signature == "x"
        assert meta["mpris:trackid"].signature == "o"
        assert not any("url" in k for k in meta)
    finally:
        bus.disconnect()


async def test_pause_burst(service: Any, bus_address: str) -> None:
    _svc, core = service
    bus = await _client(bus_address)
    try:
        await asyncio.gather(*(_call(bus, "PlayPause") for _ in range(200)))
        assert len(core.commands) == 200
    finally:
        bus.disconnect()


def test_daemon_death_does_not_crash_and_stop_still_works(bus_address: str) -> None:
    import subprocess

    core = FakeCore(snap())
    svc = mpris.MprisService(core, bus_address=bus_address)
    assert svc.start()
    subprocess.run(["pkill", "-x", "-f", f"dbus-daemon.*{bus_address[10:]}"], check=False)
    svc.stop()
    svc.stop()
    assert not any(t.name == "mpris" for t in threading.enumerate())
