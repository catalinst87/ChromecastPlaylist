"""M1.4.1 and M1.4.2: local address selection and port selection (faked routing table)."""

# ruff: noqa: S104 - the wildcard address appears as test data

import contextlib
import ipaddress
import socket
import sys

import pytest

from chromecastplaylist.core import net
from chromecastplaylist.core.errors import (
    InterfaceOverrideError,
    NoFreePortError,
    NoRouteError,
    PortRangeError,
)
from chromecastplaylist.core.net import PortRange, local_address_for, pick_port

# A laptop on Wi-Fi + wired + VPN + Docker: (network, source address), most specific wins.
ROUTES = [
    ("192.168.7.0/24", "192.168.7.20"),
    ("198.51.100.0/24", "198.51.100.6"),  # VPN
    ("198.18.0.0/16", "198.18.0.1"),  # Docker
    ("fd00:1::/64", "fd00:1::20"),
    ("0.0.0.0/0", "203.0.113.5"),  # default route (wired)
]


def fake_probe(routes: list[tuple[str, str]] = ROUTES):
    table = [(ipaddress.ip_network(n), src) for n, src in routes]

    def probe(device_ip: str) -> str:
        address = ipaddress.ip_address(device_ip)
        matches = [(n, s) for n, s in table if address.version == n.version and address in n]
        if not matches:
            raise OSError("Network is unreachable")
        return max(matches, key=lambda m: m[0].prefixlen)[1]

    return probe


def always(value: bool):
    return lambda *_: value


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        ("192.168.7.77", "192.168.7.20"),  # same LAN, more specific than the default route
        ("198.51.100.4", "198.51.100.6"),  # device behind the VPN
        ("198.18.0.9", "198.18.0.1"),
        ("8.8.8.8", "203.0.113.5"),  # default route
    ],
)
def test_picks_the_interface_that_routes_to_the_device(device: str, expected: str) -> None:
    assert local_address_for([device], probe=fake_probe()) == expected


def test_ipv4_is_tried_before_ipv6_whatever_the_order() -> None:
    result = local_address_for(["fd00:1::77", "192.168.7.77"], probe=fake_probe())
    assert result == "192.168.7.20"


def test_falls_back_to_ipv6_when_ipv4_has_no_route() -> None:
    routes = [("fd00:1::/64", "fd00:1::20")]
    assert (
        local_address_for(["192.168.7.77", "fd00:1::77"], probe=fake_probe(routes)) == "fd00:1::20"
    )


def test_next_address_is_tried_when_the_first_has_no_route() -> None:
    routes = [("192.168.7.0/24", "192.168.7.20")]
    result = local_address_for(["203.0.113.1", "192.168.7.77"], probe=fake_probe(routes))
    assert result == "192.168.7.20"


def test_no_route_raises_without_the_address_in_the_message() -> None:
    with pytest.raises(NoRouteError) as info:
        local_address_for(["203.0.113.9"], probe=fake_probe([("192.168.7.0/24", "192.168.7.20")]))
    assert "203.0.113.9" not in str(info.value)
    assert info.value.code == "no_route_to_device"


@pytest.mark.parametrize("hosts", [[], ["not-an-ip"], ["livingroom.local"]])
def test_bad_or_missing_device_hosts_are_no_route(hosts: list[str]) -> None:
    with pytest.raises(NoRouteError):
        local_address_for(hosts, probe=fake_probe())


def test_a_probe_answering_with_the_wildcard_address_is_rejected() -> None:
    with pytest.raises(NoRouteError):
        local_address_for(["192.168.7.77"], probe=lambda _: "0.0.0.0")


def test_override_wins_over_routing() -> None:
    result = local_address_for(
        ["192.168.7.77"], override="198.51.100.6", probe=fake_probe(), can_bind=always(True)
    )
    assert result == "198.51.100.6"


def test_override_is_normalised_and_blank_means_none() -> None:
    assert (
        local_address_for(
            ["192.168.7.77"], override=" 198.51.100.6 ", probe=fake_probe(), can_bind=always(True)
        )
        == "198.51.100.6"
    )
    assert local_address_for(["192.168.7.77"], override="  ", probe=fake_probe()) == "192.168.7.20"


@pytest.mark.parametrize("override", ["eth0", "0.0.0.0", "::", "300.1.1.1", "1.2.3"])
def test_unusable_override_is_an_error(override: str) -> None:
    with pytest.raises(InterfaceOverrideError) as info:
        local_address_for(
            ["192.168.7.77"], override=override, probe=fake_probe(), can_bind=always(True)
        )
    assert override not in str(info.value)


def test_override_that_is_not_a_local_address_is_an_error() -> None:
    # A wrong override must not quietly route elsewhere: the user would never learn why.
    with pytest.raises(InterfaceOverrideError):
        local_address_for(
            ["192.168.7.77"], override="8.8.8.8", probe=fake_probe(), can_bind=always(False)
        )


# --- the real OS calls (loopback only; no network needed) ---------------------------------------


def test_real_udp_probe_to_loopback_returns_loopback() -> None:
    assert local_address_for(["127.0.0.1"]) == "127.0.0.1"


def test_real_override_accepts_loopback_and_rejects_a_foreign_address() -> None:
    assert local_address_for(["127.0.0.1"], override="127.0.0.1") == "127.0.0.1"
    with pytest.raises(InterfaceOverrideError):
        local_address_for(["127.0.0.1"], override="203.0.113.77")  # TEST-NET-3, never local


# --- ports ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "last"), [(0, 0), (80, 80), (1023, 2000), (9000, 8000), (1024, 65536), (-1, 5000)]
)
def test_invalid_port_range_is_rejected(first: int, last: int) -> None:
    with pytest.raises(PortRangeError):
        PortRange(first, last)


def test_port_range_edges_are_valid() -> None:
    assert list(PortRange(1024, 1024)) == [1024]
    assert list(PortRange(65534, 65535)) == [65534, 65535]


def test_default_range_is_the_documented_port() -> None:
    assert list(net.DEFAULT_PORT_RANGE) == [8010]


def test_pick_port_returns_the_first_free_port_in_order() -> None:
    busy = {8010, 8011}
    seen: list[tuple[str, int]] = []

    def is_free(ip: str, port: int) -> bool:
        seen.append((ip, port))
        return port not in busy

    assert pick_port("192.168.7.20", PortRange(8010, 8015), is_free=is_free) == 8012
    assert seen == [("192.168.7.20", 8010), ("192.168.7.20", 8011), ("192.168.7.20", 8012)]


def test_pick_port_never_leaves_the_range() -> None:
    with pytest.raises(NoFreePortError) as info:
        pick_port("192.168.7.20", PortRange(8010, 8012), is_free=lambda _ip, port: port > 8012)
    assert info.value.code == "no_free_port"


def test_exhausted_range_error_names_no_port_or_address() -> None:
    with pytest.raises(NoFreePortError) as info:
        pick_port("192.168.7.20", PortRange(8010, 8010), is_free=lambda *_: False)
    assert "8010" not in str(info.value) and "192.168" not in str(info.value)


def test_real_port_check_skips_a_port_in_use() -> None:
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        busy = holder.getsockname()[1]
        if not 1024 <= busy < 65535:
            pytest.skip("ephemeral port at the edge of the range")
        assert pick_port("127.0.0.1", PortRange(busy, busy + 1)) == busy + 1
        with pytest.raises(NoFreePortError):
            pick_port("127.0.0.1", PortRange(busy, busy))


# ----------------------------------------------------------------------
# Tester additions for M1.4: real-socket checks for core/net.py.

ANY4 = "0.0.0" + ".0"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX socket semantics")


def _listener(host: str = "127.0.0.1", *, reuse: bool = True) -> socket.socket:
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    if reuse:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, 0))
    sock.listen()
    return sock


# --- local_address_for: odd hosts -------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "",
        " ",
        "localhost",
        "127.0.0.1:80",
        "\u0661\u0662\u0667.\u0660.\u0660.\u0661",
        "0.0.0.0",
        "::",
    ],
)
def test_unusable_device_host_is_no_route_not_a_crash(host: str) -> None:
    with pytest.raises(NoRouteError):
        local_address_for([host], probe=lambda _ip: pytest.fail("must not probe"))


def test_empty_device_list_is_no_route() -> None:
    with pytest.raises(NoRouteError):
        local_address_for([])


def test_generator_and_padded_hosts_are_accepted() -> None:
    assert local_address_for((h for h in [" 192.168.7.5 "]), probe=lambda _ip: "192.168.7.9") == (
        "192.168.7.9"
    )


def test_error_messages_never_contain_the_input() -> None:
    address = "203.0.113.77"
    with pytest.raises(InterfaceOverrideError) as bad:
        local_address_for(["198.18.0.1"], override=address + "x")
    with pytest.raises(NoRouteError) as none:
        local_address_for([address], probe=lambda _ip: (_ for _ in ()).throw(OSError(address)))
    assert address not in str(bad.value) and address not in str(none.value)


def test_probe_oserror_on_one_family_falls_through_to_the_next() -> None:
    def fake(ip: str) -> str:
        if ip == "192.168.7.5":
            raise OSError("unreachable")
        return "2001:db8::2"

    assert local_address_for(["192.168.7.5", "2001:db8::9"], probe=fake) == "2001:db8::2"


def test_real_probe_loopback_and_ipv4_first() -> None:
    assert local_address_for(["127.0.0.1"]) == "127.0.0.1"
    # a real connect() to a routable address sends nothing; result must be one of our addresses
    with contextlib.suppress(NoRouteError):
        found = local_address_for(["198.51.100.9"])
        assert net._can_bind(found)


def test_real_probe_never_hangs_on_unroutable_documentation_address() -> None:
    with contextlib.suppress(NoRouteError):
        local_address_for(["203.0.113.1"])


def test_override_with_own_routed_address_passes_and_foreign_one_fails() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("198.51.100.9", 9))
        except OSError:
            pytest.skip("host has no default route")
        mine = sock.getsockname()[0]
    assert local_address_for(["127.0.0.1"], override=mine) == mine
    with pytest.raises(InterfaceOverrideError):
        local_address_for(["127.0.0.1"], override="198.51.100.9")


@pytest.mark.parametrize(
    "bad",
    ["x" * 100_000, "127.0.0.1%lo", "\u0661\u0662\u0667.\u0660.\u0660.\u0661", ANY4, "::"],
)
def test_override_garbage_raises_and_never_falls_back(bad: str) -> None:
    with pytest.raises(InterfaceOverrideError):
        local_address_for(["127.0.0.1"], override=bad)


# --- ports ------------------------------------------------------------------------------------


@pytest.mark.parametrize("first,last", [(0, 5), (5000, 4999), (-1, 5), (True, True)])
def test_port_range_bounds(first: int, last: int) -> None:
    with pytest.raises(PortRangeError):
        PortRange(first, last)


def test_port_range_extremes_are_valid() -> None:
    assert list(PortRange(65535, 65535)) == [65535]
    assert len(list(PortRange(1024, 65535))) == 65535 - 1024 + 1


def test_pick_port_skips_a_real_listener_and_reports_exhaustion() -> None:
    with _listener() as held:
        port = held.getsockname()[1]
        free = pick_port("127.0.0.1", PortRange(port, min(port + 1, 65535)))
        assert free == port + 1 or port == 65535
        with pytest.raises(NoFreePortError):
            pick_port("127.0.0.1", PortRange(port, port))


def test_wildcard_listener_blocks_the_specific_address() -> None:
    with _listener("0.0.0.0") as held:
        port = held.getsockname()[1]
        with pytest.raises(NoFreePortError):
            pick_port("127.0.0.1", PortRange(port, port))


def test_udp_only_holder_does_not_block_tcp() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", 0))
        port = udp.getsockname()[1]
        assert pick_port("127.0.0.1", PortRange(port, port)) == port


@posix_only
def test_time_wait_port_counts_as_free_for_a_reuseaddr_server() -> None:
    server = _listener()
    port = server.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    accepted, _ = server.accept()
    accepted.close()  # server side closes first -> TIME_WAIT on `port`
    client.close()
    server.close()
    assert pick_port("127.0.0.1", PortRange(port, port)) == port


def test_ipv6_local_ip_is_checked_on_ipv6() -> None:
    try:
        held = _listener("::1")
    except OSError:
        pytest.skip("no IPv6 loopback")
    with held:
        port = held.getsockname()[1]
        with pytest.raises(NoFreePortError):
            pick_port("::1", PortRange(port, port))


def test_exhausting_the_whole_range_is_fast() -> None:
    with pytest.raises(NoFreePortError):
        pick_port("127.0.0.1", PortRange(1024, 65535), is_free=lambda _ip, _p: False)
