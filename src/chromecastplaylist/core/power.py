"""Host computer power-off adapter (M11.21.2).

UI-free port for checking whether this machine can be shut down and requesting an immediate
power-off:

- Linux: system D-Bus ``org.freedesktop.login1`` (``CanPowerOff`` / ``PowerOff(False)``) via
  ``dbus-fast``. Outside Flatpak, falls back to ``systemctl poweroff`` (``shell=False``) only when
  ``login1`` / the system D-Bus is unavailable. Inside Flatpak, never falls back to ``systemctl``.
- Windows (advisory): ``shutdown.exe /s /t 0`` (``shell=False``).
- Other platforms: unsupported (``can_shutdown() -> False``, ``power_off()`` raises
  :class:`PowerUnavailableError`).

No raw D-Bus error messages, command output, or local paths are ever placed in raised errors.
"""

import asyncio
import contextlib
import logging
import shutil
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Protocol

from chromecastplaylist.core import winjob
from chromecastplaylist.core.errors import (
    PowerError,
    PowerOffFailedError,
    PowerPermissionDeniedError,
    PowerUnavailableError,
)
from chromecastplaylist.core.packaging import Packaging, detect_packaging

log = logging.getLogger(__name__)

LOGIN1_BUS_NAME: Final = "org.freedesktop.login1"
LOGIN1_OBJECT_PATH: Final = "/org/freedesktop/login1"
LOGIN1_MANAGER_INTERFACE: Final = "org.freedesktop.login1.Manager"

PROBE_TIMEOUT_S: Final = 2.0
POWER_OFF_TIMEOUT_S: Final = 10.0

_PERMISSION_DENIED_DBUS_ERRORS: Final = frozenset(
    {
        "org.freedesktop.DBus.Error.AccessDenied",
        "org.freedesktop.DBus.Error.AuthFailed",
        "org.freedesktop.DBus.Error.InteractiveAuthorizationRequired",
        "org.freedesktop.PolicyKit1.Error.NotAuthorized",
    }
)

_UNAVAILABLE_DBUS_ERRORS: Final = frozenset(
    {
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
        "org.freedesktop.DBus.Error.UnknownObject",
        "org.freedesktop.DBus.Error.UnknownInterface",
        "org.freedesktop.DBus.Error.UnknownMethod",
        "org.freedesktop.DBus.Error.NotSupported",
        "org.freedesktop.DBus.Error.FileNotFound",
        "org.freedesktop.DBus.Error.NoServer",
    }
)

_PERMISSION_STDERR_MARKERS: Final = (
    "access denied",
    "access is denied",
    "permission denied",
    "not authorized",
    "authorization",
    "interactive authentication required",
    "polkit",
    "must be root",
    "operation not permitted",
    "privilege",
)


class PowerAdapter(Protocol):
    """Port for querying shutdown capability and powering off the host computer."""

    async def can_shutdown(self) -> bool:
        """Return whether host shutdown is available on this system."""
        ...

    async def power_off(self) -> None:
        """Power off the host computer immediately, or raise a :class:`PowerError`."""
        ...


@dataclass(frozen=True, slots=True)
class _DbusReply:
    ok: bool
    body: tuple[object, ...] = ()
    error_name: str | None = None
    unavailable: bool = False
    timed_out: bool = False


def _is_flatpak() -> bool:
    return detect_packaging() is Packaging.FLATPAK


def _stderr_is_permission_denied(stderr: bytes) -> bool:
    text = stderr.decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _PERMISSION_STDERR_MARKERS)


async def _run_power_command(
    argv: tuple[str, ...],
    *,
    timeout_s: float,
    denied_exit_codes: frozenset[int] = frozenset(),
) -> None:
    """Execute a shutdown command without a shell and classify failures into :class:`PowerError`."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=winjob.creationflags(),
        )
    except PermissionError as exc:
        log.warning("power-off command permission denied (%s)", argv[0])
        raise PowerPermissionDeniedError("power off permission denied") from exc
    except FileNotFoundError as exc:
        log.warning("power-off command not found (%s)", argv[0])
        raise PowerUnavailableError("power off command unavailable") from exc
    except OSError as exc:
        log.warning("power-off command failed to start (%s)", type(exc).__name__)
        raise PowerOffFailedError("power off command failed") from exc

    try:
        async with asyncio.timeout(timeout_s):
            _stdout, stderr = await proc.communicate()
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(OSError):
            await proc.wait()
        log.warning("power-off command timed out")
        raise PowerOffFailedError("power off command timed out") from exc
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(OSError):
            await proc.wait()
        raise

    code = proc.returncode
    if code == 0:
        return
    if (code is not None and code in denied_exit_codes) or _stderr_is_permission_denied(stderr):
        log.warning("power-off command refused (exit %s)", code)
        raise PowerPermissionDeniedError("power off permission denied")
    log.warning("power-off command failed (exit %s)", code)
    raise PowerOffFailedError("power off command failed")


class LinuxPowerAdapter:
    """Linux power adapter: system D-Bus ``org.freedesktop.login1`` with ``systemctl`` fallback."""

    def __init__(
        self,
        *,
        bus_address: str | None = None,
        is_flatpak: Callable[[], bool] = _is_flatpak,
        which: Callable[[str], str | None] = shutil.which,
        probe_timeout_s: float = PROBE_TIMEOUT_S,
        power_off_timeout_s: float = POWER_OFF_TIMEOUT_S,
    ) -> None:
        self._bus_address = bus_address
        self._is_flatpak = is_flatpak
        self._which = which
        self._probe_timeout_s = probe_timeout_s
        self._power_off_timeout_s = power_off_timeout_s

    async def can_shutdown(self) -> bool:
        reply = await self._dbus_call(
            "CanPowerOff",
            signature="",
            body=[],
            timeout_s=self._probe_timeout_s,
        )
        if reply.ok:
            return bool(reply.body) and reply.body[0] == "yes"
        if reply.error_name in _PERMISSION_DENIED_DBUS_ERRORS:
            return False
        if reply.unavailable or reply.error_name in _UNAVAILABLE_DBUS_ERRORS:
            if self._is_flatpak():
                return False
            return self._which("systemctl") is not None
        return False

    async def power_off(self) -> None:
        reply = await self._dbus_call(
            "PowerOff",
            signature="b",
            body=[False],
            timeout_s=self._power_off_timeout_s,
        )
        if reply.ok:
            return
        if reply.timed_out:
            log.warning("login1 PowerOff timed out")
            raise PowerOffFailedError("power off timed out")
        if reply.error_name in _PERMISSION_DENIED_DBUS_ERRORS:
            log.warning("login1 PowerOff refused (%s)", reply.error_name)
            raise PowerPermissionDeniedError("host refused power off")
        if reply.unavailable or reply.error_name in _UNAVAILABLE_DBUS_ERRORS:
            if self._is_flatpak():
                log.warning("login1 unavailable inside flatpak")
                raise PowerUnavailableError("computer shutdown unavailable")
            systemctl = self._which("systemctl")
            if systemctl is None:
                log.warning("login1 unavailable and systemctl not found")
                raise PowerUnavailableError("computer shutdown unavailable")
            await _run_power_command(
                (systemctl, "poweroff"),
                timeout_s=self._power_off_timeout_s,
            )
            return
        log.warning("login1 PowerOff failed (%s)", reply.error_name or "unknown")
        raise PowerOffFailedError("power off failed")

    async def _dbus_call(
        self,
        member: str,
        *,
        signature: str,
        body: list[object],
        timeout_s: float,
    ) -> _DbusReply:
        try:
            from dbus_fast import BusType, DBusError, DBusFastError, Message, MessageType
            from dbus_fast.aio import MessageBus
        except ImportError:
            log.debug("dbus_fast not installed; login1 unavailable")
            return _DbusReply(ok=False, unavailable=True)

        bus: MessageBus | None = None
        try:
            async with asyncio.timeout(timeout_s):
                try:
                    bus = await MessageBus(
                        bus_address=self._bus_address,
                        bus_type=BusType.SYSTEM,
                    ).connect()
                except (OSError, EOFError, DBusFastError) as exc:
                    log.debug("system D-Bus connect unavailable (%s)", type(exc).__name__)
                    return _DbusReply(ok=False, unavailable=True)

                msg = Message(
                    destination=LOGIN1_BUS_NAME,
                    path=LOGIN1_OBJECT_PATH,
                    interface=LOGIN1_MANAGER_INTERFACE,
                    member=member,
                    signature=signature,
                    body=body,
                )
                try:
                    reply = await bus.call(msg)
                except DBusError as exc:
                    return _DbusReply(ok=False, error_name=exc.type)
                except (OSError, EOFError, DBusFastError) as exc:
                    log.debug("login1 %s call failed (%s)", member, type(exc).__name__)
                    return _DbusReply(ok=False)

                if reply is None:
                    return _DbusReply(ok=False)
                if reply.message_type is MessageType.METHOD_RETURN:
                    return _DbusReply(ok=True, body=tuple(reply.body))
                if reply.message_type is MessageType.ERROR:
                    return _DbusReply(ok=False, error_name=reply.error_name)
                return _DbusReply(ok=False)
        except TimeoutError:
            log.debug("login1 %s timed out after %.1fs", member, timeout_s)
            return _DbusReply(ok=False, timed_out=True)
        finally:
            if bus is not None:
                with contextlib.suppress(Exception):
                    bus.disconnect()


class WindowsPowerAdapter:
    """Advisory Windows power adapter using ``shutdown.exe /s /t 0`` (``shell=False``)."""

    _ERROR_ACCESS_DENIED: Final = frozenset({5})

    def __init__(
        self,
        *,
        which: Callable[[str], str | None] = shutil.which,
        power_off_timeout_s: float = POWER_OFF_TIMEOUT_S,
    ) -> None:
        self._which = which
        self._power_off_timeout_s = power_off_timeout_s

    def _find_shutdown(self) -> str | None:
        return self._which("shutdown.exe") or self._which("shutdown")

    async def can_shutdown(self) -> bool:
        return self._find_shutdown() is not None

    async def power_off(self) -> None:
        exe = self._find_shutdown()
        if exe is None:
            raise PowerUnavailableError("shutdown command unavailable")
        await _run_power_command(
            (exe, "/s", "/t", "0"),
            timeout_s=self._power_off_timeout_s,
            denied_exit_codes=self._ERROR_ACCESS_DENIED,
        )


class UnsupportedPowerAdapter:
    """Fallback power adapter for platforms without shutdown support."""

    async def can_shutdown(self) -> bool:
        return False

    async def power_off(self) -> None:
        raise PowerUnavailableError("computer shutdown unsupported on this platform")


def default_power_adapter(platform: str | None = None) -> PowerAdapter:
    """Select the platform's default :class:`PowerAdapter`."""
    target = sys.platform if platform is None else platform
    if target.startswith("linux"):
        return LinuxPowerAdapter()
    if target == "win32":
        return WindowsPowerAdapter()
    return UnsupportedPowerAdapter()


class FakePowerAdapter:
    """In-memory :class:`PowerAdapter` for tests; never touches the host OS."""

    def __init__(
        self,
        *,
        can_shutdown_value: bool = True,
        fail_with: PowerError | None = None,
        on_power_off: Callable[[], Awaitable[None]] | None = None,
        power_off_event: asyncio.Event | None = None,
    ) -> None:
        self.can_shutdown_value = can_shutdown_value
        self.fail_with = fail_with
        self.on_power_off = on_power_off
        self.power_off_event = power_off_event
        self.can_shutdown_calls = 0
        self.power_off_calls = 0

    async def can_shutdown(self) -> bool:
        self.can_shutdown_calls += 1
        return self.can_shutdown_value

    async def power_off(self) -> None:
        self.power_off_calls += 1
        if self.power_off_event is not None:
            self.power_off_event.set()
        if self.on_power_off is not None:
            await self.on_power_off()
        if self.fail_with is not None:
            raise self.fail_with
