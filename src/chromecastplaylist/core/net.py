"""Which local address a device can reach us on, and which port the media server uses.

The Chromecast pulls media from a URL, so the URL needs the address of *our* interface that routes
to the device (a laptop on Wi-Fi plus a VPN plus Docker has several). We ask the kernel: a UDP
socket "connected" to the device sends nothing, but ``getsockname()`` then returns the source
address the routing table would use. A user can override the choice with an interface address.

The port comes from a fixed, configurable range because a random ephemeral port is dropped silently
by a default-deny firewall (``docs/decisions.md``, 2026-11-15). The OS calls are injectable so tests
use a faked routing table.
"""

import errno
import ipaddress
import logging
import os
import socket
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from chromecastplaylist.core.errors import (
    InterfaceOverrideError,
    LocalAddressError,
    NoFreePortError,
    NoRouteError,
    PortRangeError,
)

_log = logging.getLogger(__name__)

RouteProbe = Callable[[str], str]
"""``probe(device_ip) -> local source ip``; raises ``OSError`` when there is no route."""
BindCheck = Callable[[str], bool]
"""``can_bind(local_ip) -> bool``: whether this machine owns the address."""
PortCheck = Callable[[str, int], bool]
"""``is_free(local_ip, port) -> bool``."""

MIN_PORT = 1024
MAX_PORT = 65535
_DISCARD_PORT = 9  # never contacted: connect() on UDP only selects the route


@dataclass(frozen=True, slots=True)
class PortRange:
    """An inclusive range of unprivileged TCP ports."""

    first: int
    last: int

    def __post_init__(self) -> None:
        # bool is an int subclass; a float would pass the comparison and fail later in socket code
        for bound in (self.first, self.last):
            if not isinstance(bound, int) or isinstance(bound, bool):
                raise PortRangeError("port range bounds must be integers")
        if not (MIN_PORT <= self.first <= self.last <= MAX_PORT):
            raise PortRangeError(
                f"port range must satisfy {MIN_PORT} <= first <= last <= {MAX_PORT}"
            )

    def __iter__(self) -> Iterator[int]:
        return iter(range(self.first, self.last + 1))


# A single port, because the firewall rule the user adds names one port (see the module docstring);
# a wider default would silently pick a closed port. Widen it in settings together with the rule.
DEFAULT_PORT_RANGE = PortRange(8010, 8010)


def _udp_route_probe(device_ip: str) -> str:
    family = socket.AF_INET6 if ipaddress.ip_address(device_ip).version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.connect((device_ip, _DISCARD_PORT))
        return str(sock.getsockname()[0])


def _can_bind(local_ip: str) -> bool:
    family = socket.AF_INET6 if ipaddress.ip_address(local_ip).version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((local_ip, 0))
    except OSError:
        return False
    return True


def _port_is_free(local_ip: str, port: int) -> bool:
    # a scope id ("fe80::1%eth0") is never a usable media-server address and binds with an odd errno
    if not isinstance(local_ip, str) or "%" in local_ip:
        raise LocalAddressError("the local address is not an IP address")
    try:
        family = socket.AF_INET6 if ipaddress.ip_address(local_ip).version == 6 else socket.AF_INET
    except ValueError:
        raise LocalAddressError("the local address is not an IP address") from None
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            if os.name == "posix":  # as asyncio/aiohttp do; on Windows it would allow port theft
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((local_ip, port))
    except OSError as exc:
        if exc.errno == errno.EADDRNOTAVAIL:  # the address is not ours: not a busy port
            raise LocalAddressError("the local address does not belong to this machine") from None
        return False
    return True


def _parse_ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An IP literal, else ``None`` (also for non-strings). IPv4-mapped IPv6 is unmapped."""
    if not isinstance(text, str):
        return None
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    # ::ffff:192.168.7.7 is not a usable URL host or bind address on every system
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def local_address_for(
    device_hosts: Iterable[str],
    *,
    override: str | None = None,
    probe: RouteProbe = _udp_route_probe,
    can_bind: BindCheck = _can_bind,
) -> str:
    """The local IP the media server should use for a device with these addresses.

    ``override`` (an IP address of this machine) wins when it is set; it is checked, not trusted.
    Otherwise the device addresses are tried IPv4 first and the first one with a route decides.
    Raises ``InterfaceOverrideError`` or ``NoRouteError``.
    """
    if override is not None and (not isinstance(override, str) or override.strip()):
        address = _parse_ip(override)
        if address is None or address.is_unspecified or not can_bind(str(address)):
            raise InterfaceOverrideError("the configured interface address is not usable")
        return str(address)

    devices = [a for a in map(_parse_ip, device_hosts) if a is not None and not a.is_unspecified]
    devices.sort(key=lambda a: a.version)  # stable: IPv4 first, order kept within a family
    for device in devices:
        try:
            local = _parse_ip(probe(str(device)))
        except OSError:
            _log.debug("no route to a device address of family IPv%d", device.version)
            continue
        if local is not None and not local.is_unspecified:
            return str(local)
    raise NoRouteError("no local network address routes to the device")


def pick_port(
    local_ip: str,
    port_range: PortRange = DEFAULT_PORT_RANGE,
    *,
    is_free: PortCheck = _port_is_free,
) -> int:
    """The first free port of ``port_range`` on ``local_ip``.

    This is a check, not a reservation: the caller still has to handle a bind failure (another
    process can take the port between this call and the bind). Raises ``NoFreePortError``, or
    ``LocalAddressError`` when ``local_ip`` is not an address of this machine.
    """
    for port in port_range:
        if is_free(local_ip, port):
            return port
    raise NoFreePortError("every port in the configured range is in use")


# TEST-NET addresses (RFC 5737, RFC 3849): never contacted, they only select the default route
_ANY_REMOTE = {4: "192.0.2.1", 6: "2001:db8::1"}


def web_url(bind: str, port: int, *, probe: RouteProbe = _udp_route_probe) -> str:
    """The address a phone on the LAN opens for the web interface listening at ``bind:port``.

    A specific ``bind`` is used as it is. An unspecified one (``0.0.0.0``, ``::``) becomes the
    address of the interface on the default route (IPv4 first), or loopback when there is none.
    Raises ``LocalAddressError`` when ``bind`` is not an IP address.
    """
    address = _parse_ip(bind)
    if address is None:
        raise LocalAddressError("the web interface address is not an IP address")
    if address.is_unspecified:
        found: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        for version in (4, 6) if address.version == 6 else (4,):  # "::" also takes IPv4
            try:
                found = _parse_ip(probe(_ANY_REMOTE[version]))
            except OSError:
                continue
            if found is not None and not found.is_unspecified:
                break
            found = None
        address = found or ipaddress.ip_address("127.0.0.1")
    # a zone id ("fe80::1%eth0") is written %25 in a URL (RFC 6874)
    host = f"[{str(address).replace('%', '%25')}]" if address.version == 6 else str(address)
    return f"http://{host}:{port}/"
