"""Live device list on top of a :class:`DeviceDiscovery` (no pychromecast import here).

Discovery calls back on foreign threads; each callback is posted into the loop that ran ``start()``
(:func:`post_to_loop`), so the device table is only ever touched on the actor loop. The listener
is called on that loop too.

Manual addresses and profile overrides are stored by the core (M6.8.3): the SQL helpers below run
on the store thread (``Store.run``); :meth:`DeviceManager.restore` takes what they read and skips,
with a log line, every value that is not usable.
"""

import asyncio
import contextlib
import enum
import ipaddress
import logging
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from chromecastplaylist.core.cast_adapter import (
    DeviceDiscovery,
    DeviceInfo,
    DiscoveryKind,
)
from chromecastplaylist.core.devices import CapabilityProfile, SelectionSource, select_profile
from chromecastplaylist.core.errors import ManualHostError, UnknownProfileError
from chromecastplaylist.core.loop_bridge import post_to_loop

log = logging.getLogger(__name__)

MAX_MANUAL_HOSTS = 32  # a web client must not grow the stored list without bound
MAX_STORED_OVERRIDES = 1024  # rows read at start; more is a hostile file
MAX_UUID_CHARS = 256


@dataclass(frozen=True, slots=True)
class Device:
    """A discovered device with the capability profile chosen for it."""

    info: DeviceInfo
    profile: CapabilityProfile
    profile_source: SelectionSource

    @property
    def uuid(self) -> str:
        return self.info.uuid

    @property
    def name(self) -> str:
        return self.info.name


class DeviceEventKind(enum.StrEnum):
    ADDED = "added"
    UPDATED = "updated"
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class DeviceEvent:
    kind: DeviceEventKind
    device: Device


DeviceListener = Callable[[DeviceEvent], None]


def normalize_manual_host(text: str) -> str:
    """The canonical form of a manually entered device address.

    Only IP literals are accepted (no DNS lookup, nothing that could name a path or a URL).
    Raises :class:`ManualHostError` for anything else, and for unspecified and multicast addresses.
    """
    if not isinstance(text, str):
        raise ManualHostError("the device address must be text")
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError as exc:
        raise ManualHostError("the device address is not an IP address") from exc
    if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
        raise ManualHostError("scoped IPv6 addresses are not supported")
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.is_unspecified or address.is_multicast:
        raise ManualHostError("the device address cannot be used")
    return str(address)


class DeviceManager:
    def __init__(
        self,
        discovery: DeviceDiscovery,
        *,
        manual_hosts: Iterable[str] = (),
        profile_overrides: Mapping[str, str] | None = None,
    ) -> None:
        self._discovery = discovery
        self._manual: list[str] = []
        for host in manual_hosts:
            self._remember(normalize_manual_host(host))
        self._overrides = dict(profile_overrides or {})
        self._devices: dict[str, Device] = {}
        self._listener: DeviceListener | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._lifecycle = asyncio.Lock()  # start() and stop() never overlap
        self._run_id = 0  # bumped per start(); reports of an older run are dropped

    # -- lifecycle ---------------------------------------------------------------------

    async def start(self, listener: DeviceListener | None = None) -> None:
        """Start discovery (blocking work runs in the executor). Call once, from the actor loop."""
        async with self._lifecycle:
            await self._start(listener)

    async def _start(self, listener: DeviceListener | None) -> None:
        if self._running:
            return
        loop = asyncio.get_running_loop()
        self._loop, self._listener, self._running = loop, listener, True
        self._run_id += 1
        run_id = self._run_id
        for host in self._manual:
            self._discovery.add_host(host)

        def callback(kind: DiscoveryKind, info: DeviceInfo) -> None:
            post_to_loop(loop, self._apply, run_id, kind, info)  # foreign thread -> actor loop

        try:
            await self._blocking(self._discovery.start, callback)
        except BaseException:
            # failed or cancelled: the call has finished, so undo whatever it half did
            self._running = False
            try:
                await self._blocking(self._discovery.stop)
            except Exception:
                log.debug("discovery stop after a failed start failed", exc_info=True)
            raise

    async def stop(self) -> None:
        """Stop discovery; callbacks that are already queued are ignored. Idempotent."""
        async with self._lifecycle:
            await self._stop()

    async def _stop(self) -> None:
        if not self._running:
            return
        self._running = False
        try:
            await self._blocking(self._discovery.stop)
        finally:  # also when cancelled or failed: a stopped manager must have an empty table
            for device in self.devices:
                self._devices.pop(device.uuid, None)
                self._emit(DeviceEvent(DeviceEventKind.REMOVED, device))

    async def _blocking(self, fn: Callable[..., None], *args: object) -> None:
        """Run ``fn`` in the executor. If cancelled, wait for it to finish before re-raising.

        An executor call cannot be interrupted; returning early would release the lifecycle lock
        while discovery is still starting or stopping.
        """
        fut = asyncio.get_running_loop().run_in_executor(None, fn, *args)
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())  # mark as retrieved
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            while not fut.done():  # further cancels must not abandon the wait either
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait([fut])
            raise

    # -- state -------------------------------------------------------------------------

    @property
    def devices(self) -> tuple[Device, ...]:
        return tuple(sorted(self._devices.values(), key=lambda d: (d.name.casefold(), d.uuid)))

    def get(self, uuid: str) -> Device | None:
        return self._devices.get(uuid)

    @property
    def manual_hosts(self) -> tuple[str, ...]:
        return tuple(self._manual)

    def add_manual_host(self, host: str) -> str:
        """Also look for a device at this address. Returns the canonical address.

        The device shows up through the normal ADDED event (up to 30 s later, see
        ``PyChromecastDiscovery``). Raises :class:`ManualHostError` for a bad address.
        """
        canonical = self.check_new_host(host)
        if self._remember(canonical) and self._running:
            self._discovery.add_host(canonical)
        return canonical

    def check_new_host(self, host: str) -> str:
        """The canonical address, or :class:`ManualHostError` (bad address, or the list is full)."""
        canonical = normalize_manual_host(host)
        if canonical not in self._manual and len(self._manual) >= MAX_MANUAL_HOSTS:
            raise ManualHostError("too many manual device addresses")
        return canonical

    def remove_manual_host(self, host: str) -> str:
        """Stop looking at this address (unknown: no-op). Returns the canonical address.

        A device found there stays listed until discovery reports it gone (pychromecast does
        not purge a device of a host it stops polling; the next start does not look there).
        """
        canonical = normalize_manual_host(host)
        if canonical in self._manual:
            self._manual.remove(canonical)
            if self._running:
                self._discovery.remove_host(canonical)
        return canonical

    def restore(self, hosts: Iterable[object], overrides: Iterable[tuple[object, object]]) -> None:
        """Take stored addresses and overrides (before ``start``); skip unusable ones with a log
        line (no value is logged: a hostile file must not write into the log)."""
        for host in hosts:
            try:
                if not isinstance(host, str):
                    raise ManualHostError("not text")
                self.add_manual_host(host)
            except ManualHostError:
                log.warning("ignoring a stored manual device address that is not usable")
        for uuid, profile_id in overrides:
            try:
                if not isinstance(uuid, str) or not 0 < len(uuid) <= MAX_UUID_CHARS:
                    raise UnknownProfileError("bad uuid")
                if not isinstance(profile_id, str):
                    raise UnknownProfileError("not text")
                self.set_profile_override(uuid, canonical_profile(profile_id))
            except UnknownProfileError:
                log.warning("ignoring a stored profile override that is not usable")

    def set_profile_override(self, uuid: str, profile_id: str | None) -> None:
        """Pin a capability profile for a device; ``None`` or empty clears it.

        Raises ``UnknownProfileError`` for an unknown id (nothing changes).
        """
        if profile_id is not None and profile_id.strip():
            select_profile(None, override=profile_id)  # validates the id
            self._overrides[uuid] = profile_id
        else:
            self._overrides.pop(uuid, None)
        device = self._devices.get(uuid)
        if device is not None:
            self._set(device.info, DeviceEventKind.UPDATED)

    def override(self, uuid: str) -> str | None:
        return self._overrides.get(uuid)

    # -- internals ---------------------------------------------------------------------

    def _remember(self, host: str) -> bool:
        if host in self._manual:
            return False
        self._manual.append(host)
        return True

    def _apply(self, run_id: int, kind: DiscoveryKind, info: DeviceInfo) -> None:
        """On the loop. Discovery may repeat or reorder reports, so this is idempotent."""
        if not self._running or run_id != self._run_id:
            return
        if kind is DiscoveryKind.REMOVED:
            device = self._devices.pop(info.uuid, None)
            if device is not None:
                log.info("device gone: %s", device.name)
                self._emit(DeviceEvent(DeviceEventKind.REMOVED, device))
            return
        self._set(info, DeviceEventKind.UPDATED)

    def _set(self, info: DeviceInfo, kind: DeviceEventKind) -> None:
        try:
            selection = select_profile(
                info.model, info.cast_type, override=self._overrides.get(info.uuid)
            )
        except UnknownProfileError:  # a stale stored override must not hide the device
            log.warning("ignoring an unknown profile override")
            self._overrides.pop(info.uuid, None)
            selection = select_profile(info.model, info.cast_type)
        device = Device(info, selection.profile, selection.source)
        old = self._devices.get(info.uuid)
        if old == device:
            return
        self._devices[info.uuid] = device
        if old is None:
            kind = DeviceEventKind.ADDED
            log.info("device found: %s (profile %s)", device.name, selection.profile.id)
        self._emit(DeviceEvent(kind, device))

    def _emit(self, event: DeviceEvent) -> None:
        if self._listener is None:
            return
        try:
            self._listener(event)
        except Exception:
            log.exception("device listener failed")


def canonical_profile(profile_id: str | None) -> str | None:
    """The stored form of an override: the profile's id, or None (None or blank: automatic).
    Raises :class:`UnknownProfileError` for an unknown id."""
    if profile_id is None or not profile_id.strip():
        return None
    return select_profile(None, override=profile_id).profile.id


# -- store helpers (run on the store thread through ``Store.run``) -----------------------------


def load_device_memory(
    conn: sqlite3.Connection,
) -> tuple[list[object], list[tuple[object, object]]]:
    """Stored manual addresses (in the order added) and overrides, unchecked (see ``restore``)."""
    hosts = [
        r[0]
        for r in conn.execute(
            "SELECT host FROM manual_device ORDER BY rowid LIMIT ?", (MAX_MANUAL_HOSTS,)
        )
    ]
    overrides = [
        (r[0], r[1])
        for r in conn.execute(
            "SELECT device_uuid, profile FROM device_override LIMIT ?", (MAX_STORED_OVERRIDES,)
        )
    ]
    return hosts, overrides


def save_manual_host(conn: sqlite3.Connection, host: str) -> None:
    conn.execute("INSERT OR IGNORE INTO manual_device (host) VALUES (?)", (host,))


def delete_manual_host(conn: sqlite3.Connection, host: str) -> None:
    conn.execute("DELETE FROM manual_device WHERE host = ?", (host,))


def save_profile_override(conn: sqlite3.Connection, uuid: str, profile_id: str | None) -> None:
    """Store (or, for None, delete) the override of ``uuid``; ``profile_id`` is canonical."""
    if profile_id is None:
        conn.execute("DELETE FROM device_override WHERE device_uuid = ?", (uuid,))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO device_override (device_uuid, profile) VALUES (?, ?)",
            (uuid, profile_id),
        )


LAST_DEVICE_KEY = "last_device"  # row of the store's key/value ``settings`` table (M6.15.2)


def load_last_device(conn: sqlite3.Connection) -> str | None:
    """The uuid of the device last connected to, or None (none stored, or not a usable uuid)."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (LAST_DEVICE_KEY,)).fetchone()
    value = None if row is None else row[0]
    if not isinstance(value, str) or not value or len(value) > MAX_UUID_CHARS:
        return None
    return value


def save_last_device(conn: sqlite3.Connection, uuid: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (LAST_DEVICE_KEY, uuid)
    )
