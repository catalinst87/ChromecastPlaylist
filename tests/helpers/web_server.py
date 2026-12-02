"""Web listener helpers (``web/server.py``): ports, a running harness and security headers."""

import contextlib
import socket
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.events import ErrorOccurred, Event
from chromecastplaylist.core.power import FakePowerAdapter
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web.server import CSP, WebListener
from fake_cast import FakeCastAdapter, FakeDiscovery

LOCAL = "127.0.0.1"


NOT_OURS = "192.0.2.1"  # TEST-NET-1 (RFC 5737): never an address of this machine


def free_port() -> int:
    with socket.socket() as s:
        s.bind((LOCAL, 0))
        port: int = s.getsockname()[1]
        return port


@contextlib.contextmanager
def taken_port() -> Iterator[int]:
    """A port another program listens on."""
    with socket.socket() as s:
        s.bind((LOCAL, 0))
        s.listen()
        yield s.getsockname()[1]


def accepts(port: int) -> bool:
    try:
        socket.create_connection((LOCAL, port), timeout=2).close()
    except OSError:
        return False
    return True


def open_fds() -> int:
    return len(list(Path("/proc/self/fd").iterdir()))


def check_security_headers(h: Mapping[str, str], cache: str) -> None:
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["Referrer-Policy"] == "no-referrer"
    assert h["Content-Security-Policy"] == CSP
    assert h["Cache-Control"] == cache
    assert "Access-Control-Allow-Origin" not in h


class Harness:
    def __init__(self, settings: Settings) -> None:
        self.events: list[Event] = []
        self.listeners: list[WebListener] = []

        def web_listener() -> WebListener:
            self.listeners.append(WebListener())
            return self.listeners[-1]

        deps = CoreDeps(
            discovery=FakeDiscovery,
            adapter=FakeCastAdapter,
            web=web_listener,
            power=FakePowerAdapter,
        )
        self.service = CoreService(deps, settings=settings)
        self.service.start()
        self.service.subscribe(self.events.append)

    def send(self, command: UpdateSettings) -> None:
        assert self.service.dispatch(command)
        assert self.service.flush()

    def errors(self) -> list[str]:
        return [e.code for e in self.events if isinstance(e, ErrorOccurred)]

    @property
    def settings(self) -> Settings:
        return self.service.snapshot().settings


@pytest.fixture
def core() -> Iterator[Callable[..., Harness]]:
    made: list[Harness] = []

    def make(**settings: object) -> Harness:
        made.append(Harness(Settings(web_bind=LOCAL, **settings)))  # type: ignore[arg-type]
        return made[-1]

    yield make
    for harness in made:
        harness.service.shutdown()
