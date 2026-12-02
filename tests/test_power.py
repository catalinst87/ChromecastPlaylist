"""M11.21.2: host power adapter tests (Linux login1 D-Bus + systemctl fallback, Windows, Fake).

Never invokes real OS power-off or touches the host's real system D-Bus. Real dbus-fast
round-trip tests run against a private ``dbus-daemon`` on a temporary UNIX socket.
"""

import asyncio
import logging
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import power
from chromecastplaylist.core.errors import (
    USER_TEXT,
    ChromecastPlaylistError,
    PowerError,
    PowerOffFailedError,
    PowerPermissionDeniedError,
    PowerUnavailableError,
    user_text,
)
from chromecastplaylist.core.power import (
    LOGIN1_BUS_NAME,
    LOGIN1_MANAGER_INTERFACE,
    LOGIN1_OBJECT_PATH,
    FakePowerAdapter,
    LinuxPowerAdapter,
    PowerAdapter,
    UnsupportedPowerAdapter,
    WindowsPowerAdapter,
    _DbusReply,
    default_power_adapter,
)

# ---------------------------------------------------------------------------------------------
# Fake subprocess helper (never runs real shutdown / systemctl)
# ---------------------------------------------------------------------------------------------


class _FakeProcess:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        hang: bool = False,
    ) -> None:
        self.returncode: int | None = None if hang else returncode
        self._final_rc = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._hang = hang
        self.killed = False
        self.waited = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            await asyncio.sleep(60)
        self.returncode = self._final_rc
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        self.waited = True
        return -9 if self.returncode is None else self.returncode


def _install_fake_exec(
    monkeypatch: pytest.MonkeyPatch,
    proc: _FakeProcess | BaseException,
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_exec(*args: Any, **kwargs: Any) -> _FakeProcess:
        calls.append((args, kwargs))
        if isinstance(proc, BaseException):
            raise proc
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls


# ---------------------------------------------------------------------------------------------
# Error codes, FakePowerAdapter, UnsupportedPowerAdapter, default_power_adapter
# ---------------------------------------------------------------------------------------------


def test_power_error_hierarchy_and_user_text() -> None:
    assert issubclass(PowerError, ChromecastPlaylistError)
    assert issubclass(PowerOffFailedError, PowerError)
    assert issubclass(PowerUnavailableError, PowerError)
    assert issubclass(PowerPermissionDeniedError, PowerError)

    assert PowerUnavailableError.code == "power_unavailable"
    assert PowerPermissionDeniedError.code == "power_permission_denied"
    assert PowerOffFailedError.code == "power_off_failed"

    assert (
        user_text("power_unavailable")
        == USER_TEXT["power_unavailable"]
        == "Computer shutdown isn't available on this system."
    )
    assert (
        user_text("power_permission_denied")
        == USER_TEXT["power_permission_denied"]
        == "This computer didn't allow ChromecastPlaylist to shut it down."
    )
    assert (
        user_text("power_off_failed")
        == USER_TEXT["power_off_failed"]
        == "The computer could not be shut down."
    )


async def test_fake_power_adapter_records_calls_hooks_and_failures() -> None:
    fired = asyncio.Event()
    hook_calls: list[str] = []

    async def hook() -> None:
        hook_calls.append("called")

    adapter: PowerAdapter = FakePowerAdapter(
        can_shutdown_value=True,
        on_power_off=hook,
        power_off_event=fired,
    )
    assert isinstance(adapter, FakePowerAdapter)
    assert await adapter.can_shutdown() is True
    assert adapter.can_shutdown_calls == 1
    assert not fired.is_set()

    await adapter.power_off()
    assert adapter.power_off_calls == 1
    assert fired.is_set()
    assert hook_calls == ["called"]

    failing = FakePowerAdapter(
        can_shutdown_value=False,
        fail_with=PowerPermissionDeniedError("denied"),
    )
    assert await failing.can_shutdown() is False
    with pytest.raises(PowerPermissionDeniedError):
        await failing.power_off()
    assert failing.power_off_calls == 1


async def test_unsupported_power_adapter() -> None:
    adapter = UnsupportedPowerAdapter()
    assert await adapter.can_shutdown() is False
    with pytest.raises(PowerUnavailableError) as exc_info:
        await adapter.power_off()
    assert exc_info.value.code == "power_unavailable"


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("linux", LinuxPowerAdapter),
        ("linux2", LinuxPowerAdapter),
        ("win32", WindowsPowerAdapter),
        ("darwin", UnsupportedPowerAdapter),
        ("freebsd14", UnsupportedPowerAdapter),
    ],
)
def test_default_power_adapter_selects_by_platform(platform: str, expected: type[object]) -> None:
    assert isinstance(default_power_adapter(platform), expected)


# ---------------------------------------------------------------------------------------------
# LinuxPowerAdapter: unit tests (mocked D-Bus & subprocess)
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_DbusReply(ok=True, body=("yes",)), True),
        (_DbusReply(ok=True, body=("no",)), False),
        (_DbusReply(ok=True, body=("challenge",)), False),
        (_DbusReply(ok=True, body=("na",)), False),
        (_DbusReply(ok=True, body=()), False),
        (_DbusReply(ok=True, body=(123,)), False),
        (_DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.AccessDenied"), False),
        (_DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.AuthFailed"), False),
        (
            _DbusReply(
                ok=False,
                error_name="org.freedesktop.DBus.Error.InteractiveAuthorizationRequired",
            ),
            False,
        ),
        (_DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.Failed"), False),
        (_DbusReply(ok=False, timed_out=True), False),
    ],
)
async def test_linux_can_shutdown_uses_login1_without_systemctl_fallback(
    monkeypatch: pytest.MonkeyPatch, reply: _DbusReply, expected: bool
) -> None:
    which_calls: list[str] = []

    def fake_which(name: str) -> str | None:
        which_calls.append(name)
        return "/usr/bin/systemctl"

    adapter = LinuxPowerAdapter(is_flatpak=lambda: False, which=fake_which)

    async def fake_dbus_call(
        member: str, *, signature: str, body: list[object], timeout_s: float
    ) -> _DbusReply:
        assert member == "CanPowerOff"
        assert signature == ""
        assert body == []
        return reply

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    assert await adapter.can_shutdown() is expected
    assert which_calls == []


@pytest.mark.parametrize(
    ("reply", "flatpak", "systemctl_path", "expected"),
    [
        (_DbusReply(ok=False, unavailable=True), False, "/usr/bin/systemctl", True),
        (_DbusReply(ok=False, unavailable=True), False, None, False),
        (_DbusReply(ok=False, unavailable=True), True, "/usr/bin/systemctl", False),
        (
            _DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.ServiceUnknown"),
            False,
            "/usr/bin/systemctl",
            True,
        ),
        (
            _DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.NameHasNoOwner"),
            True,
            "/usr/bin/systemctl",
            False,
        ),
    ],
)
async def test_linux_can_shutdown_fallback_respects_flatpak(
    monkeypatch: pytest.MonkeyPatch,
    reply: _DbusReply,
    flatpak: bool,
    systemctl_path: str | None,
    expected: bool,
) -> None:
    which_calls: list[str] = []

    def fake_which(name: str) -> str | None:
        which_calls.append(name)
        return systemctl_path if name == "systemctl" else None

    adapter = LinuxPowerAdapter(is_flatpak=lambda: flatpak, which=fake_which)

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return reply

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    assert await adapter.can_shutdown() is expected
    assert which_calls == ([] if flatpak else ["systemctl"])


async def test_linux_power_off_login1_success(monkeypatch: pytest.MonkeyPatch) -> None:
    exec_calls = _install_fake_exec(monkeypatch, AssertionError("must not invoke subprocess"))
    seen: list[tuple[str, str, list[object]]] = []
    adapter = LinuxPowerAdapter(is_flatpak=lambda: False)

    async def fake_dbus_call(
        member: str, *, signature: str, body: list[object], timeout_s: float
    ) -> _DbusReply:
        seen.append((member, signature, body))
        return _DbusReply(ok=True)

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    await adapter.power_off()
    assert seen == [("PowerOff", "b", [False])]
    assert exec_calls == []


@pytest.mark.parametrize(
    "error_name",
    [
        "org.freedesktop.DBus.Error.AccessDenied",
        "org.freedesktop.DBus.Error.AuthFailed",
        "org.freedesktop.DBus.Error.InteractiveAuthorizationRequired",
        "org.freedesktop.PolicyKit1.Error.NotAuthorized",
    ],
)
async def test_linux_power_off_login1_permission_denied(
    monkeypatch: pytest.MonkeyPatch, error_name: str
) -> None:
    exec_calls = _install_fake_exec(monkeypatch, AssertionError("must not fall back"))
    adapter = LinuxPowerAdapter(is_flatpak=lambda: False, which=lambda _: "/usr/bin/systemctl")

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return _DbusReply(ok=False, error_name=error_name)

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    with pytest.raises(PowerPermissionDeniedError) as exc_info:
        await adapter.power_off()
    assert exc_info.value.code == "power_permission_denied"
    assert error_name not in str(exc_info.value)
    assert exec_calls == []


@pytest.mark.parametrize(
    "reply",
    [
        _DbusReply(ok=False, timed_out=True),
        _DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.Failed"),
        _DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.IOError"),
        _DbusReply(ok=False),
    ],
)
async def test_linux_power_off_login1_failure_and_timeout(
    monkeypatch: pytest.MonkeyPatch, reply: _DbusReply
) -> None:
    exec_calls = _install_fake_exec(monkeypatch, AssertionError("must not fall back"))
    adapter = LinuxPowerAdapter(is_flatpak=lambda: False, which=lambda _: "/usr/bin/systemctl")

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return reply

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    with pytest.raises(PowerOffFailedError) as exc_info:
        await adapter.power_off()
    assert type(exc_info.value) is PowerOffFailedError
    assert exc_info.value.code == "power_off_failed"
    assert exec_calls == []


async def test_linux_power_off_flatpak_never_falls_back_to_systemctl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exec_calls = _install_fake_exec(monkeypatch, AssertionError("must not invoke systemctl"))
    which_calls: list[str] = []

    def fake_which(name: str) -> str | None:
        which_calls.append(name)
        return "/usr/bin/systemctl"

    adapter = LinuxPowerAdapter(is_flatpak=lambda: True, which=fake_which)

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return _DbusReply(ok=False, unavailable=True)

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    with pytest.raises(PowerUnavailableError) as exc_info:
        await adapter.power_off()
    assert exc_info.value.code == "power_unavailable"
    assert which_calls == []
    assert exec_calls == []


async def test_linux_power_off_systemctl_fallback_success(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProcess(returncode=0)
    exec_calls = _install_fake_exec(monkeypatch, proc)
    adapter = LinuxPowerAdapter(
        is_flatpak=lambda: False,
        which=lambda name: "/usr/bin/systemctl" if name == "systemctl" else None,
    )

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return _DbusReply(ok=False, error_name="org.freedesktop.DBus.Error.ServiceUnknown")

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    await adapter.power_off()
    assert len(exec_calls) == 1
    argv, kwargs = exec_calls[0]
    assert argv == ("/usr/bin/systemctl", "poweroff")
    assert "shell" not in kwargs


async def test_linux_power_off_systemctl_missing_raises_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exec_calls = _install_fake_exec(monkeypatch, AssertionError("should not run"))
    adapter = LinuxPowerAdapter(is_flatpak=lambda: False, which=lambda _: None)

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return _DbusReply(ok=False, unavailable=True)

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    with pytest.raises(PowerUnavailableError):
        await adapter.power_off()
    assert exec_calls == []


@pytest.mark.parametrize(
    ("stderr", "expected_cls", "expected_code"),
    [
        (
            b"Failed to power off system via logind: Interactive authentication required.\n",
            PowerPermissionDeniedError,
            "power_permission_denied",
        ),
        (
            b"Access denied by /etc/polkit-1/rules.d/secret.rules\n",
            PowerPermissionDeniedError,
            "power_permission_denied",
        ),
        (
            b"Must be root to run systemctl poweroff\n",
            PowerPermissionDeniedError,
            "power_permission_denied",
        ),
        (
            b"Failed to connect to bus: /run/systemd/private broken\n",
            PowerOffFailedError,
            "power_off_failed",
        ),
    ],
)
async def test_linux_power_off_systemctl_classifies_failures_without_leaking_stderr(
    monkeypatch: pytest.MonkeyPatch,
    stderr: bytes,
    expected_cls: type[PowerError],
    expected_code: str,
) -> None:
    _install_fake_exec(monkeypatch, _FakeProcess(returncode=1, stderr=stderr))
    adapter = LinuxPowerAdapter(is_flatpak=lambda: False, which=lambda _: "/usr/bin/systemctl")

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return _DbusReply(ok=False, unavailable=True)

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    with pytest.raises(expected_cls) as exc_info:
        await adapter.power_off()
    assert exc_info.value.code == expected_code
    decoded = stderr.decode("utf-8")
    assert decoded.strip() not in str(exc_info.value)
    assert "/etc/" not in str(exc_info.value)
    assert "/run/" not in str(exc_info.value)


async def test_linux_power_off_systemctl_timeout_kills_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = _FakeProcess(hang=True)
    _install_fake_exec(monkeypatch, proc)
    adapter = LinuxPowerAdapter(
        is_flatpak=lambda: False,
        which=lambda _: "/usr/bin/systemctl",
        power_off_timeout_s=0.05,
    )

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return _DbusReply(ok=False, unavailable=True)

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    with pytest.raises(PowerOffFailedError) as exc_info:
        await adapter.power_off()
    assert exc_info.value.code == "power_off_failed"
    assert proc.killed is True
    assert proc.waited is True


@pytest.mark.parametrize(
    ("exc", "expected_cls"),
    [
        (PermissionError("denied"), PowerPermissionDeniedError),
        (FileNotFoundError("gone"), PowerUnavailableError),
        (OSError("io error"), PowerOffFailedError),
    ],
)
async def test_linux_power_off_systemctl_spawn_errors(
    monkeypatch: pytest.MonkeyPatch, exc: OSError, expected_cls: type[PowerError]
) -> None:
    _install_fake_exec(monkeypatch, exc)
    adapter = LinuxPowerAdapter(is_flatpak=lambda: False, which=lambda _: "/usr/bin/systemctl")

    async def fake_dbus_call(*_args: Any, **_kwargs: Any) -> _DbusReply:
        return _DbusReply(ok=False, unavailable=True)

    monkeypatch.setattr(adapter, "_dbus_call", fake_dbus_call)
    with pytest.raises(expected_cls):
        await adapter.power_off()


async def test_linux_handles_missing_dbus_fast_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "dbus_fast", None)
    adapter_host = LinuxPowerAdapter(is_flatpak=lambda: False, which=lambda _: "/usr/bin/systemctl")
    assert await adapter_host.can_shutdown() is True

    adapter_flatpak = LinuxPowerAdapter(
        is_flatpak=lambda: True, which=lambda _: "/usr/bin/systemctl"
    )
    assert await adapter_flatpak.can_shutdown() is False
    with pytest.raises(PowerUnavailableError):
        await adapter_flatpak.power_off()


# ---------------------------------------------------------------------------------------------
# LinuxPowerAdapter: real dbus-fast round-trip against a private dbus-daemon
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def private_bus_address(tmp_path: Path) -> Iterator[str]:
    if sys.platform != "linux":
        pytest.skip("D-Bus private bus test is Linux only")
    daemon = shutil.which("dbus-daemon")
    if daemon is None:
        pytest.skip("no dbus-daemon")
    address = f"unix:path={tmp_path / 'power-bus'}"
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
        proc.stdout.readline()
        yield address
    finally:
        proc.terminate()
        proc.wait(5)


async def test_linux_real_dbus_round_trip_on_private_bus(private_bus_address: str) -> None:
    from dbus_fast import DBusError, NameFlag
    from dbus_fast.aio import MessageBus
    from dbus_fast.annotations import DBusBool, DBusStr
    from dbus_fast.service import ServiceInterface, dbus_method

    class _FakeLogin1Manager(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(LOGIN1_MANAGER_INTERFACE)
            self.can_reply = "yes"
            self.power_off_error: str | None = None
            self.power_off_args: list[bool] = []
            self.delay_s: float = 0.0

        @dbus_method()
        async def CanPowerOff(self) -> DBusStr:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            return self.can_reply

        @dbus_method()
        async def PowerOff(self, interactive: DBusBool) -> None:
            self.power_off_args.append(bool(interactive))
            if self.power_off_error is not None:
                raise DBusError(self.power_off_error, "simulated refusal")

    fake_mgr = _FakeLogin1Manager()
    server = await MessageBus(bus_address=private_bus_address).connect()
    try:
        server.export(LOGIN1_OBJECT_PATH, fake_mgr)
        await server.request_name(LOGIN1_BUS_NAME, NameFlag.DO_NOT_QUEUE)

        adapter = LinuxPowerAdapter(
            bus_address=private_bus_address,
            is_flatpak=lambda: True,  # verify login1 works directly inside Flatpak
            probe_timeout_s=0.3,
            power_off_timeout_s=1.0,
        )

        # CanPowerOff replies
        assert await adapter.can_shutdown() is True
        fake_mgr.can_reply = "challenge"
        assert await adapter.can_shutdown() is False
        fake_mgr.can_reply = "no"
        assert await adapter.can_shutdown() is False
        fake_mgr.can_reply = "na"
        assert await adapter.can_shutdown() is False

        # PowerOff(False) success
        await adapter.power_off()
        assert fake_mgr.power_off_args == [False]

        # PowerOff(False) permission denied
        fake_mgr.power_off_error = "org.freedesktop.DBus.Error.InteractiveAuthorizationRequired"
        with pytest.raises(PowerPermissionDeniedError) as denied:
            await adapter.power_off()
        assert "simulated refusal" not in str(denied.value)

        fake_mgr.power_off_error = "org.freedesktop.DBus.Error.AccessDenied"
        with pytest.raises(PowerPermissionDeniedError):
            await adapter.power_off()

        # PowerOff(False) generic failure
        fake_mgr.power_off_error = "org.freedesktop.DBus.Error.Failed"
        with pytest.raises(PowerOffFailedError) as failed:
            await adapter.power_off()
        assert "simulated refusal" not in str(failed.value)

        # Slow CanPowerOff times out cleanly without hanging
        fake_mgr.can_reply = "yes"
        fake_mgr.delay_s = 1.0
        assert await adapter.can_shutdown() is False
    finally:
        server.disconnect()


async def test_linux_real_dbus_service_missing_and_bad_socket(
    private_bus_address: str, tmp_path: Path
) -> None:
    # Private bus with NO org.freedesktop.login1 owner
    adapter_flatpak = LinuxPowerAdapter(
        bus_address=private_bus_address,
        is_flatpak=lambda: True,
        which=lambda _: "/usr/bin/systemctl",
    )
    assert await adapter_flatpak.can_shutdown() is False
    with pytest.raises(PowerUnavailableError):
        await adapter_flatpak.power_off()

    adapter_host = LinuxPowerAdapter(
        bus_address=private_bus_address,
        is_flatpak=lambda: False,
        which=lambda name: "/usr/bin/systemctl" if name == "systemctl" else None,
    )
    assert await adapter_host.can_shutdown() is True

    # Non-existent socket address
    missing_addr = f"unix:path={tmp_path / 'does-not-exist'}"
    adapter_nobus = LinuxPowerAdapter(
        bus_address=missing_addr,
        is_flatpak=lambda: True,
    )
    assert await adapter_nobus.can_shutdown() is False
    with pytest.raises(PowerUnavailableError):
        await adapter_nobus.power_off()


# ---------------------------------------------------------------------------------------------
# WindowsPowerAdapter (advisory, mocked)
# ---------------------------------------------------------------------------------------------


async def test_windows_can_shutdown_and_power_off(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProcess(returncode=0)
    exec_calls = _install_fake_exec(monkeypatch, proc)

    adapter = WindowsPowerAdapter(
        which=lambda name: r"C:\Windows\System32\shutdown.exe" if name == "shutdown.exe" else None
    )
    assert await adapter.can_shutdown() is True
    await adapter.power_off()
    assert len(exec_calls) == 1
    argv, kwargs = exec_calls[0]
    assert argv == (r"C:\Windows\System32\shutdown.exe", "/s", "/t", "0")
    assert "shell" not in kwargs


async def test_windows_falls_back_to_shutdown_name_and_handles_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_exec(monkeypatch, _FakeProcess(returncode=0))
    adapter_fallback = WindowsPowerAdapter(
        which=lambda name: r"C:\Windows\System32\shutdown" if name == "shutdown" else None
    )
    assert await adapter_fallback.can_shutdown() is True
    await adapter_fallback.power_off()

    adapter_missing = WindowsPowerAdapter(which=lambda _: None)
    assert await adapter_missing.can_shutdown() is False
    with pytest.raises(PowerUnavailableError):
        await adapter_missing.power_off()


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected_cls"),
    [
        (5, b"", PowerPermissionDeniedError),
        (1, b"Access is denied. (5)\r\n", PowerPermissionDeniedError),
        (1, b"A required privilege is not held by the client.\r\n", PowerPermissionDeniedError),
        (1190, b"A system shutdown has already been scheduled.\r\n", PowerOffFailedError),
    ],
)
async def test_windows_power_off_error_classification(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stderr: bytes,
    expected_cls: type[PowerError],
) -> None:
    _install_fake_exec(monkeypatch, _FakeProcess(returncode=returncode, stderr=stderr))
    adapter = WindowsPowerAdapter(which=lambda _: "shutdown.exe")
    with pytest.raises(expected_cls) as exc_info:
        await adapter.power_off()
    if stderr:
        assert stderr.decode("utf-8").strip() not in str(exc_info.value)


async def test_windows_power_off_timeout_kills_process(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProcess(hang=True)
    _install_fake_exec(monkeypatch, proc)
    adapter = WindowsPowerAdapter(which=lambda _: "shutdown.exe", power_off_timeout_s=0.05)
    with pytest.raises(PowerOffFailedError):
        await adapter.power_off()
    assert proc.killed is True
    assert proc.waited is True


# ---------------------------------------------------------------------------------------------
# Architecture rule check
# ---------------------------------------------------------------------------------------------


def test_core_power_module_is_ui_free_and_shell_free() -> None:
    source = Path(power.__file__).read_text(encoding="utf-8")
    assert "PySide6" not in source
    assert "chromecastplaylist.ui" not in source
    assert "chromecastplaylist.web" not in source
    assert "shell=True" not in source


# ---------------------------------------------------------------------------------------------
# CoreService power commands, countdown, teardown and edge cases (M11.21.3)
# ---------------------------------------------------------------------------------------------


def _make_power_core(
    tmp_path: Path,
    *,
    db: Path | None = None,
    power_adapter: power.PowerAdapter | None = None,
    shutdown_countdown_s: int = 3,
    shutdown_tick_s: float = 0.03,
    settings: Any = None,
) -> Any:
    from chromecastplaylist.core import tempspace
    from helpers.service import start

    tempspace.configure(tmp_path / "temp")
    options: dict[str, Any] = {
        "power": power_adapter if power_adapter is not None else FakePowerAdapter(),
        "shutdown_countdown_s": shutdown_countdown_s,
        "shutdown_tick_s": shutdown_tick_s,
    }
    if settings is not None:
        options["settings"] = settings
    return start(tmp_path, db, **options)


def test_core_service_validates_countdown_timing_options() -> None:
    from chromecastplaylist.core.service import CoreService

    for bad_s in (-1, True):
        with pytest.raises(ValueError, match="shutdown_countdown_s"):
            CoreService(power=FakePowerAdapter(), shutdown_countdown_s=bad_s)
    for bad_tick in (-0.1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="shutdown_tick_s"):
            CoreService(power=FakePowerAdapter(), shutdown_tick_s=bad_tick)


def test_core_service_probes_power_capability_at_start(tmp_path: Path) -> None:
    class ExplodingPowerAdapter:
        async def can_shutdown(self) -> bool:
            raise RuntimeError("boom on probe")

        async def power_off(self) -> None:
            raise PowerOffFailedError("unreachable")

    ok_adapter = FakePowerAdapter(can_shutdown_value=True)
    core_ok = _make_power_core(tmp_path / "ok", power_adapter=ok_adapter)
    try:
        assert ok_adapter.can_shutdown_calls == 1
        assert core_ok.snap.power == power_state(can_shutdown=True)
    finally:
        core_ok.service.shutdown()

    no_adapter = FakePowerAdapter(can_shutdown_value=False)
    core_no = _make_power_core(tmp_path / "no", power_adapter=no_adapter)
    try:
        assert no_adapter.can_shutdown_calls == 1
        assert core_no.snap.power == power_state(can_shutdown=False)
    finally:
        core_no.service.shutdown()

    core_err = _make_power_core(tmp_path / "err", power_adapter=ExplodingPowerAdapter())
    try:
        assert core_err.snap.power == power_state(can_shutdown=False)
    finally:
        core_err.service.shutdown()


def power_state(
    *,
    can_shutdown: bool = False,
    shutdown_after_current: bool = False,
    countdown_remaining_s: int | None = None,
) -> Any:
    from chromecastplaylist.core.events import PowerState

    return PowerState(
        can_shutdown=can_shutdown,
        shutdown_after_current=shutdown_after_current,
        countdown_remaining_s=countdown_remaining_s,
    )


def test_set_shutdown_after_current_available_and_unavailable(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import SetShutdownAfterCurrent
    from chromecastplaylist.core.events import PowerChanged

    # Unavailable: arming emits power_unavailable; disarming is a safe no-op.
    core_no = _make_power_core(
        tmp_path / "no", power_adapter=FakePowerAdapter(can_shutdown_value=False)
    )
    try:
        core_no.send(SetShutdownAfterCurrent(True))
        core_no.done()
        assert core_no.errors() == ["power_unavailable"]
        assert core_no.snap.power == power_state(can_shutdown=False, shutdown_after_current=False)

        core_no.send(SetShutdownAfterCurrent(False))
        core_no.done()
        assert core_no.errors() == ["power_unavailable"]
    finally:
        core_no.service.shutdown()

    # Available: arming is allowed even when disconnected / nothing playing.
    core_ok = _make_power_core(
        tmp_path / "ok", power_adapter=FakePowerAdapter(can_shutdown_value=True)
    )
    try:
        core_ok.send(SetShutdownAfterCurrent(True))
        core_ok.done()
        assert core_ok.errors() == []
        assert core_ok.snap.power == power_state(can_shutdown=True, shutdown_after_current=True)
        assert any(
            isinstance(ev, PowerChanged) and ev.power.shutdown_after_current
            for ev in core_ok.events
        )

        core_ok.send(SetShutdownAfterCurrent(False))
        core_ok.done()
        assert core_ok.snap.power == power_state(can_shutdown=True, shutdown_after_current=False)
    finally:
        core_ok.service.shutdown()


def test_finished_when_armed_marks_watched_suppresses_advance_runs_countdown_and_powers_off(
    tmp_path: Path,
) -> None:
    from chromecastplaylist.core.commands import SetRepeat, SetShutdownAfterCurrent
    from chromecastplaylist.core.events import PowerChanged
    from chromecastplaylist.core.playlists import RepeatMode
    from helpers.service import clips, finish, media_rows, stopped_at, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    db = tmp_path / "lib.sqlite3"
    observed: dict[str, Any] = {}

    async def on_power_off() -> None:
        observed["output"] = core.service._output
        observed["preload"] = core.service._preload
        observed["countdown_at_call"] = core.snap.power.countdown_remaining_s
        observed["armed_at_call"] = core.snap.power.shutdown_after_current
        wal = db.with_name(db.name + "-wal")
        observed["wal_size"] = wal.stat().st_size if wal.exists() else 0

    adapter = FakePowerAdapter(can_shutdown_value=True, on_power_off=on_power_off)
    core = _make_power_core(
        tmp_path, db=db, power_adapter=adapter, shutdown_countdown_s=3, shutdown_tick_s=0.03
    )
    try:
        core.connect()
        c0, c1 = clips(tmp_path, 2)
        core.play(c0, c1)
        core.send(SetRepeat(RepeatMode.ALL), SetShutdownAfterCurrent(True))
        core.done()
        assert core.snap.power.shutdown_after_current is True
        loads_before = len(core.adapter.loads)

        finish(core)
        wait(lambda: adapter.power_off_calls == 1, seconds=5.0)
        wait(lambda: core.snap.power.countdown_remaining_s is None, seconds=5.0)

        # Auto-advance and repeat were suppressed (no second LOAD).
        assert len(core.adapter.loads) == loads_before
        # Countdown ticked 3 -> 2 -> 1 -> 0 -> None.
        ticks = [
            ev.power.countdown_remaining_s
            for ev in core.events
            if isinstance(ev, PowerChanged) and ev.power.countdown_remaining_s is not None
        ]
        assert ticks == [3, 2, 1, 0]
        assert core.snap.power == power_state(
            can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=None
        )
        # Clean teardown happened before power_off().
        assert observed["output"] is None
        assert observed["preload"] is None
        assert observed["armed_at_call"] is False
        assert observed["countdown_at_call"] == 0
        assert observed["wal_size"] == 0
        # Natural-finish bookkeeping ran: watched=1 and resume reset to 0.0.
        assert stopped_at(tmp_path) == 0.0
        assert any(row[4] == 1 for row in media_rows(tmp_path))
    finally:
        core.service.shutdown()


def test_finished_with_repeat_one_also_suppresses_repeat_when_armed(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import SetRepeat, SetShutdownAfterCurrent
    from chromecastplaylist.core.playlists import RepeatMode
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=1, shutdown_tick_s=0.02
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetRepeat(RepeatMode.ONE), SetShutdownAfterCurrent(True))
        core.done()
        loads_before = len(core.adapter.loads)

        finish(core)
        wait(lambda: adapter.power_off_calls == 1, seconds=5.0)
        assert len(core.adapter.loads) == loads_before
    finally:
        core.service.shutdown()


@pytest.mark.parametrize("reason", ["CANCELLED", "ERROR", "INTERRUPTED"])
def test_non_finished_end_reasons_do_not_trigger_shutdown(tmp_path: Path, reason: str) -> None:
    import time

    from chromecastplaylist.core.cast_adapter import CastState, IdleReason
    from chromecastplaylist.core.commands import SetShutdownAfterCurrent
    from helpers.service import clips

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=2, shutdown_tick_s=0.02
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        idle_reason = getattr(IdleReason, reason)

        def emit_end() -> None:
            core.adapter.state = CastState.IDLE
            core.adapter.idle_reason = idle_reason
            core.adapter.emit(core.adapter._media())

        core.on_loop(emit_end)
        core.done()
        time.sleep(0.1)
        core.done()

        assert adapter.power_off_calls == 0
        assert core.snap.power.countdown_remaining_s is None
        assert core.snap.power.shutdown_after_current is True
    finally:
        core.service.shutdown()


def test_cancel_pending_shutdown_aborts_countdown_and_is_noop_when_idle(tmp_path: Path) -> None:
    import time

    from chromecastplaylist.core.commands import CancelPendingShutdown, SetShutdownAfterCurrent
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=5, shutdown_tick_s=0.04
    )
    try:
        # No-op when no countdown is active.
        core.send(CancelPendingShutdown())
        core.done()
        assert core.errors() == []
        assert core.snap.power.countdown_remaining_s is None

        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        finish(core)
        wait(lambda: core.snap.power.countdown_remaining_s is not None, seconds=5.0)
        core.send(CancelPendingShutdown())
        core.done()

        assert core.snap.power == power_state(
            can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=None
        )
        time.sleep(0.3)
        core.done()
        assert adapter.power_off_calls == 0
    finally:
        core.service.shutdown()


@pytest.mark.parametrize("trigger", ["play", "play_item", "next", "previous", "load_files"])
def test_explicit_playback_commands_cancel_active_countdown(tmp_path: Path, trigger: str) -> None:
    import time

    from chromecastplaylist.core.commands import (
        LoadFiles,
        Next,
        Play,
        PlayItem,
        Previous,
        SetShutdownAfterCurrent,
    )
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=5, shutdown_tick_s=0.05
    )
    try:
        core.connect()
        c0, c1 = clips(tmp_path, 2)
        core.play(c0, c1)
        item_id = core.snap.queue.entries[0].item_id
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        finish(core)
        wait(lambda: core.snap.power.countdown_remaining_s is not None, seconds=5.0)

        if trigger == "play":
            core.send(Play())
        elif trigger == "play_item":
            core.send(PlayItem(item_id))
        elif trigger == "next":
            core.send(Next())
        elif trigger == "previous":
            core.send(Previous())
        else:
            core.send(LoadFiles((c1,)))
        core.done()

        assert core.snap.power.countdown_remaining_s is None
        time.sleep(0.35)
        core.done()
        assert adapter.power_off_calls == 0
    finally:
        core.service.shutdown()


def test_core_service_shutdown_cancels_countdown_without_leaked_tasks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from chromecastplaylist.core.commands import SetShutdownAfterCurrent
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    caplog.set_level(logging.WARNING, logger="chromecastplaylist.core.service")
    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=30, shutdown_tick_s=1.0
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        finish(core)
        wait(lambda: core.snap.power.countdown_remaining_s == 30, seconds=5.0)
    finally:
        core.service.shutdown()

    assert adapter.power_off_calls == 0
    assert not any("tasks still running" in r.getMessage() for r in caplog.records)


def test_power_off_now_unavailable_emits_error_and_keeps_playing(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import PowerOffNow
    from chromecastplaylist.core.events import PlayerState
    from helpers.service import clips

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=False)
    core = _make_power_core(tmp_path, power_adapter=adapter)
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)

        core.send(PowerOffNow())
        core.done()

        assert core.errors() == ["power_unavailable"]
        assert adapter.power_off_calls == 0
        assert core.snap.state is PlayerState.PLAYING
    finally:
        core.service.shutdown()


def test_power_off_now_stops_playback_and_ffmpeg_checkpoints_db_and_is_idempotent(
    tmp_path: Path,
) -> None:
    from chromecastplaylist.core.commands import PowerOffNow, SetShutdownAfterCurrent
    from chromecastplaylist.core.events import PlayerState
    from chromecastplaylist.core.settings import OnQuit, Settings
    from helpers.service import media, position_at, stopped_at

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    db = tmp_path / "lib.sqlite3"
    observed: dict[str, Any] = {}

    async def on_power_off() -> None:
        observed["stops"] = len(core.calls("stop"))
        observed["output"] = core.service._output
        observed["state"] = core.snap.state
        observed["armed"] = core.snap.power.shutdown_after_current
        wal = db.with_name(db.name + "-wal")
        observed["wal_size"] = wal.stat().st_size if wal.exists() else 0

    adapter = FakePowerAdapter(can_shutdown_value=True, on_power_off=on_power_off)
    core = _make_power_core(
        tmp_path,
        db=db,
        power_adapter=adapter,
        # Even with LEAVE_PLAYING on quit, computer power-off always stops cast playback.
        settings=Settings(on_quit=OnQuit.LEAVE_PLAYING),
    )
    try:
        core.connect()
        # MKV triggers a real ffmpeg remux job.
        core.play(media("audio_two_lang.mkv"))
        assert core.service._output is not None and core.service._output.stream is not None
        position_at(core, 4.0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        # Duplicate PowerOffNow back-to-back must only invoke power_off once.
        core.send(PowerOffNow(), PowerOffNow())
        core.done()

        assert adapter.power_off_calls == 1
        assert observed["stops"] == 1
        assert observed["output"] is None
        assert observed["state"] is PlayerState.IDLE
        assert observed["armed"] is False
        assert observed["wal_size"] == 0
        saved = stopped_at(tmp_path)
        assert saved is not None and saved >= 4.0
    finally:
        core.service.shutdown()


def test_power_off_error_leaves_service_and_store_alive_and_usable(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import (
        CreatePlaylist,
        PowerOffNow,
        SetShutdownAfterCurrent,
    )
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    db = tmp_path / "lib.sqlite3"
    adapter = FakePowerAdapter(
        can_shutdown_value=True,
        fail_with=PowerPermissionDeniedError("denied"),
    )
    core = _make_power_core(
        tmp_path, db=db, power_adapter=adapter, shutdown_countdown_s=2, shutdown_tick_s=0.02
    )
    try:
        # Failure from direct PowerOffNow: emits typed error, service & SQLite remain usable.
        core.send(PowerOffNow())
        core.done()
        assert core.errors() == ["power_permission_denied"]
        assert core.snap.power.countdown_remaining_s is None

        core.send(CreatePlaylist("Still Alive"))
        core.done()
        assert any(p.name == "Still Alive" for p in core.snap.playlists.playlists)

        # Failure on countdown expiry: emits typed error, clears countdown, allows retry.
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()
        finish(core)
        wait(lambda: len(core.errors()) == 2, seconds=5.0)
        wait(lambda: core.snap.power.countdown_remaining_s is None, seconds=5.0)
        assert core.errors()[-1] == "power_permission_denied"

        # Retry after clearing the failure succeeds.
        adapter.fail_with = None
        core.send(PowerOffNow())
        core.done()
        assert adapter.power_off_calls == 3
    finally:
        core.service.shutdown()


# ---------------------------------------------------------------------------------------------
# Independent tester break-it & fault-injection tests (M11.21.2 & M11.21.3)
# ---------------------------------------------------------------------------------------------


def _pid_alive_or_zombie(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_real_subprocess_timeout_and_cancel_reap_child_without_zombie(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = (
        "import os, pathlib, sys, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
        "sys.stderr.write('SECRET_STDERR_LEAK\\n'); sys.stderr.flush(); "
        "time.sleep(60)"
    )

    # 1. Timeout kills and reaps the real child process, with zero stderr leak.
    with pytest.raises(PowerOffFailedError) as exc_info:
        await power._run_power_command((sys.executable, "-c", script), timeout_s=0.15)
    assert exc_info.value.code == "power_off_failed"
    assert "SECRET_STDERR_LEAK" not in str(exc_info.value)
    assert "SECRET_STDERR_LEAK" not in user_text(exc_info.value.code)
    if pid_file.exists():
        child_pid = int(pid_file.read_text(encoding="utf-8"))
        assert not _pid_alive_or_zombie(child_pid)

    # 2. Task cancellation mid-command also kills and reaps the real child process.
    pid_file.unlink(missing_ok=True)
    task = asyncio.create_task(
        power._run_power_command((sys.executable, "-c", script), timeout_s=30.0)
    )
    deadline = asyncio.get_running_loop().time() + 5.0
    while not pid_file.exists():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    cancel_pid = int(pid_file.read_text(encoding="utf-8"))
    assert _pid_alive_or_zombie(cancel_pid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _pid_alive_or_zombie(cancel_pid)


async def test_linux_real_dbus_permission_variants_and_power_off_timeout(
    private_bus_address: str,
) -> None:
    from dbus_fast import DBusError, NameFlag
    from dbus_fast.aio import MessageBus
    from dbus_fast.annotations import DBusBool, DBusStr
    from dbus_fast.service import ServiceInterface, dbus_method

    class _FaultyLogin1(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(LOGIN1_MANAGER_INTERFACE)
            self.can_error: str | None = None
            self.power_off_error: str | None = None
            self.power_off_delay_s = 0.0

        @dbus_method()
        async def CanPowerOff(self) -> DBusStr:
            if self.can_error is not None:
                raise DBusError(self.can_error, "raw-can-secret-detail")
            return "yes"

        @dbus_method()
        async def PowerOff(self, interactive: DBusBool) -> None:
            assert interactive is False
            if self.power_off_delay_s:
                await asyncio.sleep(self.power_off_delay_s)
            if self.power_off_error is not None:
                raise DBusError(self.power_off_error, "raw-poweroff-secret-detail")

    fake_mgr = _FaultyLogin1()
    which_calls: list[str] = []

    def tracking_which(name: str) -> str | None:
        which_calls.append(name)
        return "/usr/bin/systemctl"

    server = await MessageBus(bus_address=private_bus_address).connect()
    try:
        server.export(LOGIN1_OBJECT_PATH, fake_mgr)
        await server.request_name(LOGIN1_BUS_NAME, NameFlag.DO_NOT_QUEUE)

        adapter = LinuxPowerAdapter(
            bus_address=private_bus_address,
            is_flatpak=lambda: False,
            which=tracking_which,
            probe_timeout_s=0.25,
            power_off_timeout_s=0.2,
        )

        for err_name in (
            "org.freedesktop.DBus.Error.AccessDenied",
            "org.freedesktop.PolicyKit1.Error.NotAuthorized",
        ):
            fake_mgr.can_error = err_name
            assert await adapter.can_shutdown() is False
        assert which_calls == []

        fake_mgr.can_error = None
        for err_name in (
            "org.freedesktop.DBus.Error.AuthFailed",
            "org.freedesktop.PolicyKit1.Error.NotAuthorized",
        ):
            fake_mgr.power_off_error = err_name
            with pytest.raises(PowerPermissionDeniedError) as denied:
                await adapter.power_off()
            assert denied.value.code == "power_permission_denied"
            assert "raw-poweroff-secret-detail" not in str(denied.value)
            assert err_name not in str(denied.value)
        assert which_calls == []

        # Hung PowerOff on login1 times out cleanly without falling back to systemctl.
        fake_mgr.power_off_error = None
        fake_mgr.power_off_delay_s = 1.0
        with pytest.raises(PowerOffFailedError) as timed_out:
            await adapter.power_off()
        assert timed_out.value.code == "power_off_failed"
        assert which_calls == []
    finally:
        server.disconnect()


@pytest.mark.parametrize("trigger", ["cancel", "play"])
def test_countdown_expiry_race_drops_stale_token_on_cancel_or_play(
    tmp_path: Path, trigger: str
) -> None:
    import time

    from chromecastplaylist.core.commands import (
        CancelPendingShutdown,
        Play,
        SetShutdownAfterCurrent,
    )
    from chromecastplaylist.core.service import _CountdownExpired
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=1, shutdown_tick_s=0.04
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        finish(core)
        wait(lambda: core.snap.power.countdown_remaining_s == 1, seconds=5.0)

        # Simulate the exact expiry race: cancel/play runs right as _CountdownExpired(stale_token)
        # enters the command queue for the expiring tick.
        def race() -> None:
            stale_token = core.service._countdown_token
            cmd = CancelPendingShutdown() if trigger == "cancel" else Play()
            core.service._commands.put_nowait(cmd)
            core.service._commands.put_nowait(_CountdownExpired(stale_token))

        core.on_loop(race)
        core.done()
        time.sleep(0.15)
        core.done()

        assert adapter.power_off_calls == 0
        assert core.snap.power.countdown_remaining_s is None
    finally:
        core.service.shutdown()


def test_shutdown_countdown_zero_emits_zero_and_powers_off_immediately(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import SetShutdownAfterCurrent
    from chromecastplaylist.core.events import PowerChanged
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=0, shutdown_tick_s=1.0
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        finish(core)
        wait(lambda: adapter.power_off_calls == 1, seconds=2.0)
        wait(lambda: core.snap.power.countdown_remaining_s is None, seconds=2.0)

        ticks = [
            ev.power.countdown_remaining_s
            for ev in core.events
            if isinstance(ev, PowerChanged) and ev.power.countdown_remaining_s is not None
        ]
        assert ticks == [0]
    finally:
        core.service.shutdown()


def test_finished_when_armed_cancels_in_flight_preload_before_power_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.core import service as service_module
    from chromecastplaylist.core.commands import SetRepeat, SetShutdownAfterCurrent
    from chromecastplaylist.core.playlists import RepeatMode
    from helpers.service import (
        SlowProbe,
        clips,
        finish,
        media_rows,
        position_at,
        stopped_at,
        wait,
    )

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    slow = SlowProbe("c1")
    monkeypatch.setattr(service_module, "probe", slow)

    db = tmp_path / "lib.sqlite3"
    observed: dict[str, Any] = {}

    async def on_power_off() -> None:
        observed["preload_at_call"] = core.service._preload
        observed["cancelled_at_call"] = list(slow.cancelled)
        wal = db.with_name(db.name + "-wal")
        observed["wal_size"] = wal.stat().st_size if wal.exists() else 0

    adapter = FakePowerAdapter(can_shutdown_value=True, on_power_off=on_power_off)
    core = _make_power_core(
        tmp_path, db=db, power_adapter=adapter, shutdown_countdown_s=1, shutdown_tick_s=0.02
    )
    try:
        core.connect()
        c0, c1 = clips(tmp_path, 2)
        core.play(c0, c1)
        core.send(SetRepeat(RepeatMode.ALL))
        core.done()

        # Advance near the end of c0 to trigger background preload of c1 (stuck in SlowProbe).
        dur = core.snap.progress.duration
        assert dur is not None and dur > 0
        position_at(core, max(0.0, dur - 1.0))
        wait(lambda: "c1" in slow.started and core.service._preload is not None, seconds=5.0)

        core.send(SetShutdownAfterCurrent(True))
        core.done()
        loads_before = len(core.adapter.loads)

        finish(core)
        wait(lambda: adapter.power_off_calls == 1, seconds=5.0)

        assert "c1" in observed["cancelled_at_call"]
        assert observed["preload_at_call"] is None
        assert observed["wal_size"] == 0
        assert len(core.adapter.loads) == loads_before
        assert stopped_at(tmp_path) == 0.0
        assert any(row[4] == 1 for row in media_rows(tmp_path))
    finally:
        core.service.shutdown()


@pytest.mark.parametrize("fault", ["takeover", "disconnect"])
def test_takeover_and_disconnect_while_armed_do_not_trigger_shutdown(
    tmp_path: Path, fault: str
) -> None:
    import time

    from chromecastplaylist.core.cast_adapter import ConnectionEvent, ConnectionState
    from chromecastplaylist.core.commands import SetShutdownAfterCurrent
    from helpers.service import clips, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=1, shutdown_tick_s=0.02
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        if fault == "takeover":
            core.on_loop(core.adapter.simulate_takeover)
            wait(lambda: "cast_taken_over" in core.errors(), seconds=5.0)
        else:
            core.on_loop(lambda: core.adapter.emit(ConnectionEvent(ConnectionState.DISCONNECTED)))
            wait(lambda: "cast_device_lost" in core.errors(), seconds=5.0)

        time.sleep(0.15)
        core.done()
        assert adapter.power_off_calls == 0
        assert core.snap.power.countdown_remaining_s is None
        assert core.snap.power.shutdown_after_current is True
    finally:
        core.service.shutdown()


@pytest.mark.parametrize("stop_fault", ["timeout", "command_error"])
def test_power_off_now_kills_live_ffmpeg_group_even_when_cast_stop_fails(
    tmp_path: Path, stop_fault: str
) -> None:
    import os

    from chromecastplaylist.core import transcode
    from chromecastplaylist.core.commands import PowerOffNow
    from chromecastplaylist.core.errors import CastCommandError, CastTimeoutError
    from chromecastplaylist.core.settings import OnQuit, Settings
    from helpers.service import ffmpeg_jobs, wait

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    # Generate a 25 s MPEG-2 clip so Chromecast forces real video transcode and ffmpeg stays live.
    long_mpg = tmp_path / "slow_transcode.mpg"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=25:duration=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=25",
            "-c:v",
            "mpeg2video",
            "-c:a",
            "mp2",
            str(long_mpg),
        ],
        check=True,
    )

    db = tmp_path / "lib.sqlite3"
    observed: dict[str, Any] = {}
    ffmpeg_pid_box: list[int] = []

    async def on_power_off() -> None:
        pid = ffmpeg_pid_box[0]
        observed["proc_exists"] = _pid_alive_or_zombie(pid)
        try:
            os.killpg(pid, 0)
            observed["pgroup_alive"] = True
        except ProcessLookupError:
            observed["pgroup_alive"] = False
        observed["in_live_groups"] = pid in transcode._live_groups
        observed["ffmpeg_jobs"] = ffmpeg_jobs() if sys.platform == "linux" else []
        wal = db.with_name(db.name + "-wal")
        observed["wal_size"] = wal.stat().st_size if wal.exists() else 0

    adapter = FakePowerAdapter(can_shutdown_value=True, on_power_off=on_power_off)
    core = _make_power_core(
        tmp_path,
        db=db,
        power_adapter=adapter,
        settings=Settings(on_quit=OnQuit.LEAVE_PLAYING),
    )
    try:
        core.connect()
        core.play(long_mpg)
        wait(lambda: core.job_pid() is not None, seconds=5.0)
        pid = core.job_pid()
        assert pid is not None
        ffmpeg_pid_box.append(pid)
        if sys.platform == "linux":
            assert Path(f"/proc/{pid}").exists()

        # Make cast stop() fail with CastTimeoutError or CastCommandError.
        real_stop = core.adapter.stop

        async def failing_stop() -> None:
            core.adapter.calls.append(("stop",))
            if stop_fault == "timeout":
                raise CastTimeoutError("device stop timed out")
            raise CastCommandError("device refused stop")

        assert real_stop is not None
        core.adapter.stop = failing_stop  # type: ignore[method-assign]

        core.send(PowerOffNow())
        core.done()

        assert adapter.power_off_calls == 1
        assert len(core.calls("stop")) == 1
        assert observed["proc_exists"] is False
        assert observed["pgroup_alive"] is False
        assert observed["in_live_groups"] is False
        assert observed["ffmpeg_jobs"] == []
        assert observed["wal_size"] == 0
    finally:
        core.service.shutdown()


def test_power_off_now_while_paused_and_while_offline(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import CreatePlaylist, Pause, PowerOffNow
    from chromecastplaylist.core.events import PlayerState
    from helpers.service import clips, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    # 1. While PAUSED: cast stop() is called before power_off().
    paused_dir = tmp_path / "paused"
    paused_dir.mkdir()
    adapter_paused = FakePowerAdapter(can_shutdown_value=True)
    core_paused = _make_power_core(paused_dir, power_adapter=adapter_paused)
    try:
        core_paused.connect()
        (c0,) = clips(paused_dir, 1)
        core_paused.play(c0)
        core_paused.send(Pause())
        wait(lambda: core_paused.snap.state is PlayerState.PAUSED, seconds=5.0)

        core_paused.send(PowerOffNow())
        core_paused.done()
        assert adapter_paused.power_off_calls == 1
        assert len(core_paused.calls("stop")) == 1
    finally:
        core_paused.service.shutdown()

    # 2. While offline (DISCONNECTED): no cast stop(), WAL checkpointed, power_off() called.
    db = tmp_path / "offline" / "lib.sqlite3"
    observed: dict[str, int] = {}

    async def on_offline_power_off() -> None:
        wal = db.with_name(db.name + "-wal")
        observed["wal_size"] = wal.stat().st_size if wal.exists() else 0

    adapter_offline = FakePowerAdapter(can_shutdown_value=True, on_power_off=on_offline_power_off)
    core_offline = _make_power_core(tmp_path / "offline", db=db, power_adapter=adapter_offline)
    try:
        assert core_offline.snap.state is PlayerState.DISCONNECTED
        core_offline.send(CreatePlaylist("Before Shutdown"), PowerOffNow())
        core_offline.done()
        assert adapter_offline.power_off_calls == 1
        assert core_offline.calls("stop") == []
        assert observed["wal_size"] == 0
    finally:
        core_offline.service.shutdown()


def test_power_off_now_during_countdown_and_power_off_failed_recovery(tmp_path: Path) -> None:
    from chromecastplaylist.core.commands import (
        CreatePlaylist,
        PowerOffNow,
        SetShutdownAfterCurrent,
    )
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    db = tmp_path / "lib.sqlite3"
    adapter = FakePowerAdapter(
        can_shutdown_value=True,
        fail_with=PowerOffFailedError("host poweroff failed"),
    )
    core = _make_power_core(
        tmp_path, db=db, power_adapter=adapter, shutdown_countdown_s=10, shutdown_tick_s=0.1
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()
        finish(core)
        wait(lambda: core.snap.power.countdown_remaining_s == 10, seconds=5.0)

        # Direct PowerOffNow during active countdown fails with PowerOffFailedError ->
        # emits exact code, clears countdown, keeps SQLite writable, allows retry.
        core.send(PowerOffNow())
        core.done()
        assert core.errors() == ["power_off_failed"]
        assert core.snap.power.countdown_remaining_s is None
        assert adapter.power_off_calls == 1

        core.send(CreatePlaylist("Writable After PowerOffFailed"))
        core.done()
        assert any(p.name == "Writable After PowerOffFailed" for p in core.snap.playlists.playlists)

        adapter.fail_with = None
        core.send(PowerOffNow())
        core.done()
        assert adapter.power_off_calls == 2
    finally:
        core.service.shutdown()


def test_reload_cancels_active_countdown(tmp_path: Path) -> None:
    import time

    from chromecastplaylist.core.commands import Reload, SetShutdownAfterCurrent
    from helpers.service import clips, finish, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    adapter = FakePowerAdapter(can_shutdown_value=True)
    core = _make_power_core(
        tmp_path, power_adapter=adapter, shutdown_countdown_s=3, shutdown_tick_s=0.05
    )
    try:
        core.connect()
        (c0,) = clips(tmp_path, 1)
        core.play(c0)
        core.send(SetShutdownAfterCurrent(True))
        core.done()

        finish(core)
        wait(lambda: core.snap.power.countdown_remaining_s is not None, seconds=5.0)
        core.send(Reload())
        core.done()
        assert core.snap.power.countdown_remaining_s is None
        time.sleep(0.25)
        core.done()
        assert adapter.power_off_calls == 0
    finally:
        core.service.shutdown()
