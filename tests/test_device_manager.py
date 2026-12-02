"""M1.6.4 and M1.6.5: ``DeviceManager``, the discovery adapter and the thread hand-off."""

import asyncio
import contextlib
import gc
import random
import threading
import time
import uuid
from typing import Any, ClassVar

import pytest
from pychromecast.models import CastInfo, HostServiceInfo

from chromecastplaylist.core import cast_adapter
from chromecastplaylist.core.cast_adapter import (
    DeviceInfo,
    DiscoveryKind,
    PyChromecastDiscovery,
    device_info_from,
)
from chromecastplaylist.core.device_manager import (
    MAX_MANUAL_HOSTS,
    DeviceEvent,
    DeviceEventKind,
    DeviceManager,
    normalize_manual_host,
)
from chromecastplaylist.core.devices import SelectionSource
from chromecastplaylist.core.errors import ManualHostError, UnknownProfileError
from chromecastplaylist.core.loop_bridge import post_to_loop
from fake_cast import FakeDiscovery, wait_until


def info(name: str = "Living room", model: str | None = "Chromecast", **kw: Any) -> DeviceInfo:
    fields: dict[str, Any] = {
        "uuid": str(uuid.uuid4()),
        "name": name,
        "host": "192.0.2.10",
        "port": 8009,
        "model": model,
        "cast_type": "cast",
    }
    return DeviceInfo(**(fields | kw))


class Rig:
    def __init__(self, **kwargs: Any) -> None:
        self.discovery = FakeDiscovery()
        self.manager = DeviceManager(self.discovery, **kwargs)
        self.events: list[DeviceEvent] = []
        self.threads: set[int] = set()

    def on_event(self, event: DeviceEvent) -> None:
        self.threads.add(threading.get_ident())
        self.events.append(event)

    async def start(self) -> None:
        await self.manager.start(self.on_event)

    async def announce(
        self, kind: DiscoveryKind, device: DeviceInfo, count: int | None = None
    ) -> None:
        """Announce from another thread, like zeroconf, and wait for the loop to apply it."""
        before = len(self.events)
        worker = threading.Thread(target=self.discovery.announce, args=(kind, device))
        worker.start()
        worker.join()
        if count is None:
            await asyncio.sleep(0.05)  # nothing is expected
        else:
            await wait_until(lambda: len(self.events) == before + count)

    def kinds(self) -> list[DeviceEventKind]:
        return [e.kind for e in self.events]


@pytest.fixture
async def rig() -> Any:
    r = Rig()
    await r.start()
    yield r
    await r.manager.stop()


# -- discovery events --------------------------------------------------------------------


async def test_start_runs_discovery_off_the_loop_and_twice_is_one_start() -> None:
    discovery = FakeDiscovery()
    where: list[int] = []
    original = discovery.start

    def start(callback: Any) -> None:
        where.append(threading.get_ident())
        original(callback)

    discovery.start = start  # type: ignore[method-assign]
    manager = DeviceManager(discovery)
    await manager.start()
    await manager.start()
    assert len(where) == 1 and where[0] != threading.get_ident()
    await manager.stop()


async def test_device_appears_with_its_profile_on_the_loop_thread(rig: Rig) -> None:
    await rig.announce(DiscoveryKind.ADDED, info(), 1)
    (event,) = rig.events
    assert event.kind is DeviceEventKind.ADDED
    assert event.device.profile.id == "gen1_2"
    assert event.device.profile_source is SelectionSource.MODEL
    assert rig.threads == {threading.get_ident()}
    assert rig.manager.devices == (event.device,)
    assert rig.manager.get(event.device.uuid) == event.device


@pytest.mark.parametrize(
    ("model", "cast_type", "profile", "source"),
    [
        ("Chromecast Ultra", "cast", "ultra", SelectionSource.MODEL),
        ("Chromecast", "cast", "gen1_2", SelectionSource.MODEL),
        ("Google Home Mini", "audio", "audio_only", SelectionSource.CAST_TYPE),
        ("Google Cast Group", "group", "group", SelectionSource.CAST_TYPE),
        ("Brand New Model", "cast", "gen1_2", SelectionSource.DEFAULT),
        (None, None, "gen1_2", SelectionSource.DEFAULT),
    ],
)
async def test_model_picks_the_profile(
    rig: Rig, model: str | None, cast_type: str | None, profile: str, source: SelectionSource
) -> None:
    await rig.announce(DiscoveryKind.ADDED, info(model=model, cast_type=cast_type), 1)
    assert (rig.events[0].device.profile.id, rig.events[0].device.profile_source) == (
        profile,
        source,
    )


async def test_update_changes_the_device_and_an_identical_report_is_silent(rig: Rig) -> None:
    device = info()
    await rig.announce(DiscoveryKind.ADDED, device, 1)
    await rig.announce(DiscoveryKind.UPDATED, device)  # nothing new
    await rig.announce(DiscoveryKind.ADDED, device)  # reported twice by zeroconf
    renamed = info("Bedroom", uuid=device.uuid)
    await rig.announce(DiscoveryKind.UPDATED, renamed, 1)
    assert rig.kinds() == [DeviceEventKind.ADDED, DeviceEventKind.UPDATED]
    assert [d.name for d in rig.manager.devices] == ["Bedroom"]


async def test_update_for_an_unknown_device_is_an_add(rig: Rig) -> None:
    await rig.announce(DiscoveryKind.UPDATED, info(), 1)
    assert rig.kinds() == [DeviceEventKind.ADDED]


async def test_removal_and_comeback(rig: Rig) -> None:
    device = info()
    await rig.announce(DiscoveryKind.ADDED, device, 1)
    await rig.announce(DiscoveryKind.REMOVED, device, 1)
    assert rig.manager.devices == () and rig.manager.get(device.uuid) is None
    await rig.announce(DiscoveryKind.REMOVED, device)  # twice: silent
    await rig.announce(DiscoveryKind.ADDED, device, 1)
    assert rig.kinds() == [DeviceEventKind.ADDED, DeviceEventKind.REMOVED, DeviceEventKind.ADDED]


async def test_devices_are_sorted_by_name(rig: Rig) -> None:
    for name in ("b room", "A room", "c room"):
        await rig.announce(DiscoveryKind.ADDED, info(name), 1)
    assert [d.name for d in rig.manager.devices] == ["A room", "b room", "c room"]


async def test_reports_after_stop_are_ignored() -> None:
    r = Rig()
    await r.start()
    r.discovery.announce(DiscoveryKind.ADDED, info())  # queued on the loop, not yet run
    await r.manager.stop()
    await asyncio.sleep(0.05)
    assert r.events == [] and r.discovery.stopped
    await r.manager.stop()  # idempotent


async def test_start_failure_is_raised_and_start_can_be_retried() -> None:
    discovery = FakeDiscovery(start_error=OSError("no network"))
    manager = DeviceManager(discovery)
    with pytest.raises(OSError, match="no network"):
        await manager.start()
    discovery.start_error = None
    await manager.start()
    assert discovery.started
    await manager.stop()


async def test_listener_exception_does_not_stop_the_manager() -> None:
    discovery = FakeDiscovery()
    manager = DeviceManager(discovery)
    calls: list[DeviceEvent] = []

    def bad(event: DeviceEvent) -> None:
        calls.append(event)
        raise RuntimeError("boom")

    await manager.start(bad)
    discovery.announce(DiscoveryKind.ADDED, info("one"))
    discovery.announce(DiscoveryKind.ADDED, info("two"))
    await wait_until(lambda: len(calls) == 2)
    assert len(manager.devices) == 2
    await manager.stop()


async def test_many_threads_reporting_at_once_leave_a_consistent_table(rig: Rig) -> None:
    devices = [info(f"room {n}") for n in range(40)]
    workers = [
        threading.Thread(target=rig.discovery.announce, args=(DiscoveryKind.ADDED, d))
        for d in devices
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    await wait_until(lambda: len(rig.events) == 40)
    assert {d.uuid for d in rig.manager.devices} == {d.uuid for d in devices}
    assert rig.threads == {threading.get_ident()}


# -- manual hosts ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("192.0.2.77", "192.0.2.77"),
        ("  192.0.2.77 \n", "192.0.2.77"),
        ("2001:db8::1", "2001:db8::1"),
        ("2001:DB8:0:0:0:0:0:1", "2001:db8::1"),
        ("::ffff:192.0.2.77", "192.0.2.77"),
        ("127.0.0.1", "127.0.0.1"),
    ],
)
def test_manual_host_is_normalised(text: str, expected: str) -> None:
    assert normalize_manual_host(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "example.com",
        "192.0.2.77:8009",
        "http://192.0.2.77",
        "192.0.2.77/24",
        "192.0.2.256",
        "0.0.0.0",  # noqa: S104 - rejected input, not a bind
        "::",
        "224.0.0.251",
        "ff02::fb",
        "fe80::1%eth0",
        "fe80::1%1",
        "../etc/passwd",
        "192.0.2.77\n192.0.2.78",
        "\uff11\uff19\uff12.0.2.77",  # full-width digits
        None,
        5,
        b"192.0.2.77",
    ],
)
def test_manual_host_rejects_everything_else(text: Any) -> None:
    with pytest.raises(ManualHostError) as caught:
        normalize_manual_host(text)
    assert caught.value.code == "manual_host_invalid"


async def test_manual_hosts_before_start_are_given_to_discovery_at_start() -> None:
    discovery = FakeDiscovery()
    manager = DeviceManager(discovery, manual_hosts=["192.0.2.50", "192.0.2.50"])
    assert manager.add_manual_host("192.0.2.51") == "192.0.2.51"
    assert discovery.hosts == []
    await manager.start()
    assert discovery.hosts == ["192.0.2.50", "192.0.2.51"]
    await manager.stop()


async def test_manual_host_after_start_goes_to_discovery_once(rig: Rig) -> None:
    rig.manager.add_manual_host("192.0.2.60")
    rig.manager.add_manual_host(" 192.0.2.60 ")
    assert rig.discovery.hosts == ["192.0.2.60"]
    assert rig.manager.manual_hosts == ("192.0.2.60",)


async def test_bad_manual_host_changes_nothing(rig: Rig) -> None:
    with pytest.raises(ManualHostError):
        rig.manager.add_manual_host("not an ip")
    assert rig.discovery.hosts == [] and rig.manager.manual_hosts == ()


def test_bad_stored_manual_host_is_refused_at_construction() -> None:
    with pytest.raises(ManualHostError):
        DeviceManager(FakeDiscovery(), manual_hosts=["nope"])


async def test_remove_manual_host_stops_polling_it(rig: Rig) -> None:  # M6.8.3
    rig.manager.add_manual_host("192.0.2.60")
    rig.manager.add_manual_host("192.0.2.61")
    assert rig.manager.remove_manual_host(" ::ffff:192.0.2.60 ") == "192.0.2.60"
    assert rig.manager.remove_manual_host("192.0.2.99") == "192.0.2.99"  # unknown: no-op
    assert rig.discovery.hosts == ["192.0.2.61"]
    assert rig.manager.manual_hosts == ("192.0.2.61",)
    with pytest.raises(ManualHostError):
        rig.manager.remove_manual_host("nope")


def test_manual_host_list_is_bounded() -> None:
    manager = DeviceManager(FakeDiscovery())
    for n in range(MAX_MANUAL_HOSTS):
        manager.add_manual_host(f"192.0.2.{n + 1}")
    manager.add_manual_host("192.0.2.1")  # known: fine
    with pytest.raises(ManualHostError):
        manager.add_manual_host("192.0.2.250")
    assert len(manager.manual_hosts) == MAX_MANUAL_HOSTS


def test_restore_skips_unusable_values() -> None:
    manager = DeviceManager(FakeDiscovery())
    manager.restore(
        ["192.0.2.5", "nope", 3, None, "192.0.2.5"],
        [("u-1", "GEN3"), ("u-2", "no_such"), ("", "gen3"), ("u-3", None), (4, "gen3")],
    )
    assert manager.manual_hosts == ("192.0.2.5",)
    assert manager.override("u-1") == "gen3"
    assert [manager.override(u) for u in ("u-2", "u-3", "")] == [None, None, None]


# -- profile overrides -------------------------------------------------------------------


async def test_override_replaces_the_model_profile_and_can_be_cleared(rig: Rig) -> None:
    device = info()
    await rig.announce(DiscoveryKind.ADDED, device, 1)
    rig.manager.set_profile_override(device.uuid, "gen3")
    assert rig.kinds() == [DeviceEventKind.ADDED, DeviceEventKind.UPDATED]
    changed = rig.events[-1].device
    assert (changed.profile.id, changed.profile_source) == ("gen3", SelectionSource.OVERRIDE)
    rig.manager.set_profile_override(device.uuid, None)
    assert rig.manager.get(device.uuid).profile.id == "gen1_2"  # type: ignore[union-attr]
    rig.manager.set_profile_override(device.uuid, "")  # already clear: no event
    assert len(rig.events) == 3


async def test_override_survives_an_update_and_works_before_the_device_exists(rig: Rig) -> None:
    device = info()
    rig.manager.set_profile_override(device.uuid, "ultra")
    await rig.announce(DiscoveryKind.ADDED, device, 1)
    assert rig.events[0].device.profile.id == "ultra"


async def test_unknown_override_is_refused_and_changes_nothing(rig: Rig) -> None:
    device = info()
    await rig.announce(DiscoveryKind.ADDED, device, 1)
    with pytest.raises(UnknownProfileError):
        rig.manager.set_profile_override(device.uuid, "gen99")
    assert len(rig.events) == 1 and rig.manager.get(device.uuid).profile.id == "gen1_2"  # type: ignore[union-attr]


async def test_stale_stored_override_does_not_hide_the_device() -> None:
    r = Rig(profile_overrides={"abc": "gen99"})
    await r.start()
    await r.announce(DiscoveryKind.ADDED, info(uuid="abc"), 1)
    assert r.events[0].device.profile_source is SelectionSource.MODEL
    await r.manager.stop()


# -- thread hand-off ---------------------------------------------------------------------


async def test_post_to_loop_runs_on_the_loop_in_order() -> None:
    loop = asyncio.get_running_loop()
    got: list[tuple[int, int]] = []

    def produce() -> None:
        for n in range(200):
            assert post_to_loop(loop, lambda n=n: got.append((threading.get_ident(), n)))

    worker = threading.Thread(target=produce)
    worker.start()
    worker.join()
    await wait_until(lambda: len(got) == 200)
    assert [n for _, n in got] == list(range(200))
    assert {t for t, _ in got} == {threading.get_ident()}


def test_post_to_loop_on_a_closed_loop_returns_false() -> None:
    loop = asyncio.new_event_loop()
    loop.close()
    assert post_to_loop(loop, lambda: None) is False


# -- pychromecast discovery adapter ------------------------------------------------------


def cast_info(**kw: Any) -> CastInfo:
    fields: dict[str, Any] = {
        "services": {HostServiceInfo("192.0.2.10", 8009)},
        "uuid": uuid.uuid4(),
        "model_name": "Chromecast",
        "friendly_name": "Living room",
        "host": "192.0.2.10",
        "port": 8009,
        "cast_type": "cast",
        "manufacturer": "Google Inc.",
    }
    return CastInfo(**(fields | kw))


def test_device_info_from_cast_info() -> None:
    raw = cast_info()
    assert device_info_from(raw) == DeviceInfo(
        str(raw.uuid), "Living room", "192.0.2.10", 8009, "Chromecast", "cast", "Google Inc."
    )
    assert device_info_from(cast_info(friendly_name=None)).name == "Chromecast"  # type: ignore[union-attr]
    assert device_info_from(cast_info(friendly_name=None, model_name=None)).name == "192.0.2.10"  # type: ignore[union-attr]
    assert device_info_from(cast_info(host="")) is None


class StubBrowser:
    instances: ClassVar[list["StubBrowser"]] = []

    def __init__(self, listener: Any, zconf: Any, known_hosts: Any = None) -> None:
        self.listener, self.zconf, self.known_hosts = listener, zconf, known_hosts
        self.devices: dict[uuid.UUID, CastInfo] = {}
        self.started = self.stopped = False
        self.added: list[list[str]] = []
        self.updated: list[list[str]] = []
        self.host_browser = self
        StubBrowser.instances.append(self)

    def add_hosts(self, hosts: list[str]) -> None:
        self.added.append(hosts)

    def update_hosts(self, hosts: list[str]) -> None:
        self.updated.append(hosts)

    def start_discovery(self) -> None:
        self.started = True

    def stop_discovery(self) -> None:
        self.stopped = True


class StubZeroconf:
    closed = 0

    def close(self) -> None:
        StubZeroconf.closed += 1


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    StubBrowser.instances = []
    StubZeroconf.closed = 0
    monkeypatch.setattr(cast_adapter, "CastBrowser", StubBrowser)
    monkeypatch.setattr(cast_adapter.zeroconf, "Zeroconf", StubZeroconf)


def test_discovery_forwards_add_update_remove(stubbed: None) -> None:
    got: list[tuple[DiscoveryKind, DeviceInfo]] = []
    discovery = PyChromecastDiscovery(known_hosts=["192.0.2.50"])
    discovery.start(lambda kind, device: got.append((kind, device)))
    (browser,) = StubBrowser.instances
    assert browser.started and browser.known_hosts == ["192.0.2.50"]
    raw = cast_info()
    browser.devices[raw.uuid] = raw
    browser.listener.add_cast(raw.uuid, "svc")
    browser.listener.update_cast(raw.uuid, "svc")
    del browser.devices[raw.uuid]
    browser.listener.remove_cast(raw.uuid, "svc", raw)
    browser.listener.add_cast(raw.uuid, "svc")  # vanished meanwhile: nothing to report
    assert [k for k, _ in got] == [
        DiscoveryKind.ADDED,
        DiscoveryKind.UPDATED,
        DiscoveryKind.REMOVED,
    ]
    assert got[0][1].uuid == str(raw.uuid)


def test_discovery_callback_failure_does_not_reach_the_library_thread(stubbed: None) -> None:
    def explode(kind: DiscoveryKind, device: DeviceInfo) -> None:
        raise RuntimeError("boom")

    discovery = PyChromecastDiscovery()
    discovery.start(explode)
    (browser,) = StubBrowser.instances
    raw = cast_info()
    browser.devices[raw.uuid] = raw
    browser.listener.add_cast(raw.uuid, "svc")  # must not raise


def test_discovery_add_host_and_stop(stubbed: None) -> None:
    discovery = PyChromecastDiscovery()
    discovery.add_host("192.0.2.1")  # before start: remembered
    discovery.start(lambda kind, device: None)
    (browser,) = StubBrowser.instances
    assert browser.known_hosts == ["192.0.2.1"]
    discovery.add_host("192.0.2.2")
    discovery.add_host("192.0.2.2")
    assert browser.added == [["192.0.2.2"], ["192.0.2.2"]]  # pychromecast ignores duplicates
    discovery.start(lambda kind, device: None)  # second start: no second browser
    assert len(StubBrowser.instances) == 1
    discovery.stop()
    discovery.stop()
    assert browser.stopped and StubZeroconf.closed == 1


def test_discovery_remove_host(stubbed: None) -> None:  # M6.8.3
    discovery = PyChromecastDiscovery(known_hosts=["192.0.2.1", "192.0.2.2"])
    discovery.remove_host("192.0.2.1")  # before start: forgotten
    discovery.start(lambda kind, device: None)
    (browser,) = StubBrowser.instances
    assert browser.known_hosts == ["192.0.2.2"]
    discovery.remove_host("192.0.2.2")
    discovery.remove_host("192.0.2.9")  # unknown: harmless
    assert browser.updated == [[], []]
    discovery.stop()


# ----------------------------------------------------------------------
# M1.6 tester, fix round 3: attacks on DeviceManager's shielded executor wait and cleanup.


def dev(name: str = "A") -> DeviceInfo:
    return DeviceInfo(str(uuid.uuid4()), name, "192.0.2.10", 8009, "Chromecast", "cast")


class Logged(FakeDiscovery):
    """Records begin/end of each call; optional gate that holds start and/or stop."""

    def __init__(self, *, hold_start: bool = False, hold_stop: bool = False) -> None:
        super().__init__()
        self.log: list[str] = []
        self.gate = threading.Event()
        self.hold_start, self.hold_stop = hold_start, hold_stop
        self.stop_error: Exception | None = None

    def start(self, on_change: Any) -> None:
        self.log.append("start-begin")
        if self.hold_start:
            self.gate.wait(5)
        super().start(on_change)
        self.log.append("start-end")

    def stop(self) -> None:
        self.log.append("stop-begin")
        if self.hold_stop:
            self.gate.wait(5)
        if self.stop_error is not None:
            self.log.append("stop-raise")
            raise self.stop_error
        super().stop()
        self.log.append("stop-end")


def _balanced(log: list[str]) -> bool:
    """Calls never overlap and the last completed call decides the state."""
    depth = 0
    for entry in log:
        if entry.endswith("-begin"):
            depth += 1
            if depth > 1:
                return False
        else:
            depth -= 1
    return depth == 0


async def test_cancel_start_at_many_delays_never_leaks_discovery() -> None:
    for i in range(25):

        class Sleepy(Logged):
            def start(self, on_change: Any) -> None:
                self.log.append("start-begin")
                time.sleep(0.03)
                FakeDiscovery.start(self, on_change)
                self.log.append("start-end")

        disc = Sleepy()
        mgr = DeviceManager(disc)
        task = asyncio.create_task(mgr.start())
        await asyncio.sleep(i * 0.002)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await mgr.stop()  # no-op or real; either way afterwards nothing is running
        starts, stops = disc.log.count("start-end"), disc.log.count("stop-end")
        assert starts == 0 or stops >= 1, (i, disc.log)
        assert _balanced(disc.log), (i, disc.log)


async def test_cancel_then_immediate_start_waits_then_works() -> None:
    disc = Logged(hold_start=True)
    mgr = DeviceManager(disc)
    t1 = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    t1.cancel()
    t2 = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    assert not t1.done() and not t2.done()
    disc.hold_start = False
    disc.gate.set()
    await asyncio.gather(t1, return_exceptions=True)
    await asyncio.wait_for(t2, 2)
    assert _balanced(disc.log), disc.log
    assert disc.log[-2:] == ["start-begin", "start-end"], disc.log
    disc.announce(DiscoveryKind.ADDED, dev())
    await wait_until(lambda: len(mgr.devices) == 1)
    await mgr.stop()
    assert disc.log[-1] == "stop-end"


async def test_stop_error_during_failed_start_cleanup_surfaces_the_original() -> None:
    disc = Logged()
    disc.start_error = ValueError("boom")
    disc.stop_error = RuntimeError("cleanup failed")
    mgr = DeviceManager(disc)
    with pytest.raises(ValueError, match="boom"):
        await mgr.start()
    assert "stop-raise" in disc.log
    disc.start_error = None
    disc.stop_error = None
    await mgr.start()  # lock free, state ok
    await mgr.stop()


async def test_stop_error_on_cancelled_start_cleanup_surfaces_cancellation() -> None:
    disc = Logged(hold_start=True)
    disc.stop_error = RuntimeError("cleanup failed")
    mgr = DeviceManager(disc)
    task = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    task.cancel()
    disc.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancelled_stop_with_devices_and_listener_emits_removed_once_each() -> None:
    disc = Logged(hold_stop=True)
    mgr = DeviceManager(disc)
    events: list[DeviceEvent] = []
    await mgr.start(events.append)
    for n in "ABC":
        disc.announce(DiscoveryKind.ADDED, dev(n))
    await wait_until(lambda: len(mgr.devices) == 3)
    task = asyncio.create_task(mgr.stop())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    disc.gate.set()
    await asyncio.gather(task, return_exceptions=True)
    removed = [e for e in events if e.kind is DeviceEventKind.REMOVED]
    assert sorted(e.device.name for e in removed) == ["A", "B", "C"]
    assert mgr.devices == ()
    n_before = len(events)
    await mgr.stop()  # no double REMOVED
    assert len(events) == n_before


async def test_wait_for_tiny_timeouts_balance_started_and_stopped() -> None:
    rng = random.Random(7)  # noqa: S311
    for _ in range(60):
        disc = Logged()

        class Slow(Logged):
            def start(self, on_change: Any) -> None:
                time.sleep(0.01)
                super().start(on_change)

        disc = Slow()
        mgr = DeviceManager(disc)
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(mgr.start(), rng.uniform(0.0, 0.02))
        await mgr.stop()
        assert disc.log.count("start-end") == 0 or disc.log.count("stop-end") >= 1, disc.log
        assert _balanced(disc.log), disc.log


async def test_real_discovery_stop_raising_after_failed_start_discovery_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    class FakeZconf:
        def close(self) -> None:
            raise OSError("close failed too")

    class FakeBrowser:
        def __init__(self, *a: Any) -> None:
            pass

        def start_discovery(self) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("interface vanished")

        def stop_discovery(self) -> None:
            raise RuntimeError("stop_discovery failed")

    monkeypatch.setattr(cast_adapter.zeroconf, "Zeroconf", FakeZconf)
    monkeypatch.setattr(cast_adapter, "CastBrowser", FakeBrowser)
    mgr = DeviceManager(PyChromecastDiscovery())
    with pytest.raises(OSError, match="interface vanished"):
        await mgr.start()
    await mgr.start()
    assert calls["n"] == 2
    await mgr.stop()


# -- the developer's known gap: a second cancel while _blocking waits ----------------------------


async def test_second_cancel_during_start_wait_keeps_calls_serialised() -> None:
    disc = Logged(hold_start=True)
    mgr = DeviceManager(disc)
    task = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    disc.gate.set()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.1)
    await mgr.stop()
    assert _balanced(disc.log), disc.log  # stop must not run while start is still in the executor
    assert disc.log.count("start-end") == 0 or disc.log[-1] == "stop-end", disc.log


async def test_second_cancel_during_stop_wait_does_not_let_a_new_start_overlap() -> None:
    disc = Logged(hold_stop=True)
    mgr = DeviceManager(disc)
    await mgr.start()
    task = asyncio.create_task(mgr.stop())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    t2 = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.1)
    assert disc.log.count("start-begin") == 1, disc.log  # new start waits for the old stop
    disc.gate.set()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.wait_for(t2, 2)
    assert _balanced(disc.log), disc.log
    await mgr.stop()


async def test_loop_shutdown_while_blocked_does_not_hang() -> None:
    """asyncio.run cancels the pending task; the loop must finish once the executor call ends."""
    disc = Logged(hold_start=True)

    async def main() -> None:
        mgr = DeviceManager(disc)
        asyncio.get_running_loop().call_later(0.1, disc.gate.set)
        await mgr.start()
        raise AssertionError("unreachable")

    async def runner() -> None:
        t = asyncio.create_task(main())
        await asyncio.sleep(0.03)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)

    await asyncio.wait_for(runner(), 3)
    assert _balanced(disc.log), disc.log


# ----------------------------------------------------------------------
# M1.6 tester, fix round 4: attacks on DeviceManager._blocking's repeated-cancel loop.


async def _cancel_storm(task: "asyncio.Task[None]", n: int, gap: float = 0.005) -> int:
    sent = 0
    for _ in range(n):
        if task.done():
            break
        task.cancel()
        sent += 1
        await asyncio.sleep(gap)
    return sent


@pytest.mark.parametrize("cancels", [2, 3, 4, 10])
async def test_n_cancels_during_start_hold_the_lock_until_the_call_ends(cancels: int) -> None:
    disc = Logged(hold_start=True)
    mgr = DeviceManager(disc)
    task = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.03)
    assert await _cancel_storm(task, cancels) == cancels
    assert not task.done()
    assert mgr._lifecycle.locked()
    assert disc.log == ["start-begin"]  # no cleanup stop while start is still running
    disc.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _balanced(disc.log), disc.log
    assert disc.log == ["start-begin", "start-end", "stop-begin", "stop-end"], disc.log
    assert not mgr._lifecycle.locked()
    # state consistent: restartable, devices flow, stop is clean
    disc.hold_start = False
    await mgr.start()
    disc.announce(DiscoveryKind.ADDED, dev())
    await wait_until(lambda: len(mgr.devices) == 1)
    await mgr.stop()
    assert mgr.devices == () and _balanced(disc.log)


@pytest.mark.parametrize("cancels", [2, 3, 4, 10])
async def test_n_cancels_during_stop_hold_the_lock_until_the_call_ends(cancels: int) -> None:
    disc = Logged(hold_stop=True)
    mgr = DeviceManager(disc)
    events: list[DeviceEvent] = []
    await mgr.start(events.append)
    disc.announce(DiscoveryKind.ADDED, dev())
    await wait_until(lambda: len(mgr.devices) == 1)
    task = asyncio.create_task(mgr.stop())
    await asyncio.sleep(0.03)
    await _cancel_storm(task, cancels)
    t2 = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    assert disc.log.count("start-begin") == 1 and not task.done()
    disc.hold_stop = False
    disc.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(t2, 2)
    assert _balanced(disc.log), disc.log
    assert disc.log == [
        "start-begin",
        "start-end",
        "stop-begin",
        "stop-end",
        "start-begin",
        "start-end",
    ]
    assert [e.kind for e in events].count(DeviceEventKind.REMOVED) == 1
    assert mgr.devices == ()
    await mgr.stop()
    assert disc.log[-1] == "stop-end" and not mgr._lifecycle.locked()


async def test_continuous_cancel_storm_until_done_never_overlaps() -> None:
    class Sleepy(Logged):
        def start(self, on_change: Any) -> None:
            self.log.append("start-begin")
            time.sleep(0.15)
            self.log.append("start-end")

        def stop(self) -> None:
            self.log.append("stop-begin")
            time.sleep(0.05)
            self.log.append("stop-end")

    disc = Sleepy()
    mgr = DeviceManager(disc)
    task = asyncio.create_task(mgr.start())
    await wait_until(
        lambda: disc.log == ["start-begin"]
    )  # a cancel before the first step never runs it
    sent = 0
    while not task.done():
        task.cancel()
        sent += 1
        await asyncio.sleep(0.001)
    assert sent > 20
    assert task.cancelled()
    assert _balanced(disc.log) and disc.log == [
        "start-begin",
        "start-end",
        "stop-begin",
        "stop-end",
    ], disc.log
    # storm during stop
    await mgr.start()
    task = asyncio.create_task(mgr.stop())
    await wait_until(lambda: disc.log[-1] == "stop-begin")
    while not task.done():
        task.cancel()
        await asyncio.sleep(0.001)
    assert _balanced(disc.log) and disc.log[-2:] == ["stop-begin", "stop-end"]
    assert mgr.devices == () and not mgr._lifecycle.locked()


async def test_cancel_during_cleanup_stop_of_a_cancelled_start_still_serialises() -> None:
    stop_gate = threading.Event()

    class StopHeld(Logged):
        def stop(self) -> None:
            self.log.append("stop-begin")
            stop_gate.wait(5)
            FakeDisc.stop(self)
            self.log.append("stop-end")

    from fake_cast import FakeDiscovery as FakeDisc

    disc = StopHeld(hold_start=True)
    mgr = DeviceManager(disc)
    task = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.03)
    task.cancel()
    disc.gate.set()  # start finishes, cleanup stop begins and is held
    await wait_until(lambda: "stop-begin" in disc.log)
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0.01)
    disc.hold_start = False
    t2 = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.05)
    assert not task.done() and disc.log.count("start-begin") == 1, disc.log
    stop_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(t2, 2)
    assert _balanced(disc.log), disc.log
    await mgr.stop()
    assert _balanced(disc.log) and disc.log[-1] == "stop-end"


@pytest.mark.parametrize("where", ["start", "stop"])
async def test_call_that_raises_after_repeated_cancels_is_not_lost_as_unretrieved(
    where: str, recwarn: pytest.WarningsRecorder
) -> None:
    loop_errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _l, ctx: loop_errors.append(ctx))
    disc = Logged(hold_start=where == "start", hold_stop=where == "stop")
    mgr = DeviceManager(disc)
    if where == "stop":
        await mgr.start()
        disc.stop_error = RuntimeError("stop blew up")
        task = asyncio.create_task(mgr.stop())
    else:
        disc.start_error = RuntimeError("start blew up")
        task = asyncio.create_task(mgr.start())
    await asyncio.sleep(0.03)
    await _cancel_storm(task, 4)
    disc.gate.set()
    with pytest.raises(asyncio.CancelledError):  # cancellation wins; the error is dropped quietly
        await task
    del task
    gc.collect()
    await asyncio.sleep(0.05)
    gc.collect()
    assert loop_errors == []
    assert not [w for w in recwarn if "never retrieved" in str(w.message)]
    assert not mgr._lifecycle.locked()
    assert mgr.devices == ()
    # recoverable
    disc.start_error = disc.stop_error = None
    disc.hold_start = disc.hold_stop = False
    await mgr.start()
    await mgr.stop()


async def test_wait_for_timeout_then_outer_cancel_keeps_cancellation() -> None:
    # only the timeout cancels: wait_for converts to TimeoutError (task.uncancel bookkeeping intact)
    disc = Logged(hold_start=True)
    mgr = DeviceManager(disc)
    threading.Timer(0.2, disc.gate.set).start()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(mgr.start(), 0.05)
    assert _balanced(disc.log) and not mgr._lifecycle.locked()
    await mgr.stop()

    # timeout, then an outer cancel while blocked: CancelledError must win (shutdown not swallowed)
    disc2 = Logged(hold_start=True)
    mgr2 = DeviceManager(disc2)

    async def owner() -> None:
        await asyncio.wait_for(mgr2.start(), 0.05)

    t = asyncio.create_task(owner())
    await asyncio.sleep(0.15)  # timeout fired, still blocked
    assert not t.done()
    t.cancel()
    threading.Timer(0.1, disc2.gate.set).start()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert _balanced(disc2.log), disc2.log
    assert disc2.log[-1] == "stop-end" and not mgr2._lifecycle.locked()


async def test_cancel_after_call_finished_but_before_resume_is_clean() -> None:
    """Cancel lands in the same loop iteration the executor future completes."""
    for i in range(40):
        disc = Logged()
        mgr = DeviceManager(disc)
        task = asyncio.create_task(mgr.start())
        for _ in range(i % 5):
            await asyncio.sleep(0)
        task.cancel()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(mgr.stop(), 2)
        assert _balanced(disc.log), (i, disc.log)
        assert disc.log.count("start-end") == 0 or disc.log[-1] == "stop-end", (i, disc.log)
        assert not mgr._lifecycle.locked()


def test_asyncio_run_shutdown_while_blocked_ends_balanced() -> None:
    """Real asyncio.run teardown (cancel all tasks, shutdown_default_executor) with a held call."""
    disc = Logged(hold_start=True)
    threading.Timer(0.3, disc.gate.set).start()

    async def main() -> None:
        mgr = DeviceManager(disc)
        starter = asyncio.create_task(mgr.start())
        await asyncio.sleep(0.05)
        starter.cancel()  # one cancel by the app, then main returns: run() cancels leftovers
        raise KeyboardInterrupt

    t0 = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(main())
    assert time.monotonic() - t0 < 3
    assert _balanced(disc.log), disc.log
    assert disc.log[-1] == "stop-end", disc.log
