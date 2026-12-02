"""The web interface listener (M7.3): a separate aiohttp app, port and route table from the
media server (``core/server.py``), started and stopped by the core from the settings
(``CoreDeps.web``, ``web_interface_enabled``) on the core loop.

Routes are those of ``assets/docs/api.md`` section 5 that are built so far;
``tests/test_api_contract.py`` compares them. Every response carries the security headers of
``assets/docs/api.md`` section 3. The ``/api/`` routes are guarded by ``web/auth.py`` (M7.4):
Origin, session cookie, CSRF token.
"""

import asyncio
import errno
import logging
import weakref
from pathlib import Path
from typing import Final

from aiohttp import WSCloseCode, web

from chromecastplaylist.core.errors import WebListenError, WebPortInUseError
from chromecastplaylist.web import api, auth, library, ws

log = logging.getLogger(__name__)

STATIC_DIR: Final = Path(__file__).parent / "static"
SOCKETS: Final = ws.SOCKETS
"""Every open WebSocket of the app; closed on shutdown (M7.3.4). ``web/ws.py`` adds them."""

CSP: Final = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
_SHUTDOWN_TIMEOUT_S: Final = 5.0  # handlers still running after this are cancelled
_IN_USE: Final = frozenset(
    {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE)}  # Windows
)


async def _index(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def _security_headers(request: web.Request, response: web.StreamResponse) -> None:
    headers = response.headers
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Referrer-Policy"] = "no-referrer"
    headers["Content-Security-Policy"] = CSP  # also on non-HTML: harmless, and nothing slips
    # no-cache: assets have no hashed names (no build step), so an upgrade must revalidate
    if not (request.path.startswith(api.SHEET_PREFIX) and response.status == 200):
        headers["Cache-Control"] = "no-store" if request.path.startswith("/api/") else "no-cache"


async def _close_sockets(app: web.Application) -> None:
    open_sockets = app[SOCKETS]
    sockets = list(open_sockets)  # a copy: closing removes them from the weak set
    await asyncio.gather(
        *(s.close(code=WSCloseCode.GOING_AWAY, message=b"server shutdown") for s in sockets),
        return_exceptions=True,
    )


def create_app(guard: auth.Auth | None = None, core: api.WebCore | None = None) -> web.Application:
    """The web app with every route, not started (``WebListener.start`` runs it). ``guard``:
    the PIN and sessions (default: a new ``Auth`` without a PIN, so nobody can sign in).
    ``core``: where commands go (default: a core that refuses them, ``500 internal_error``)."""
    app = web.Application()  # client_max_size: aiohttp's 1 MiB, the api.md 4 body limit
    app[SOCKETS] = weakref.WeakSet()
    app[auth.AUTH] = guard or auth.Auth()
    auth.add_routes(app)
    api.add_routes(app, core)
    library.add_routes(app)
    ws.add_routes(app)
    app.router.add_get("/", _index)
    app.router.add_static("/static", STATIC_DIR, follow_symlinks=False)
    app.on_response_prepare.append(_security_headers)
    app.on_shutdown.append(_close_sockets)
    return app


class WebListener:
    """Runs :func:`create_app` at an address: ``await start(host, port)``, ``await stop()``.
    Implements ``core.service.WebListener``; can be started again after a stop. The PIN and the
    signing key live as long as this object; a stop ends every session. ``core``: where the
    routes send commands; set it before ``start`` (the core makes this object before it exists
    itself, so the app sets it afterwards)."""

    def __init__(self, core: api.WebCore | None = None) -> None:
        self._runner: web.AppRunner | None = None
        self._auth = auth.Auth()
        self.core = core

    async def set_pin(self, pin: str) -> None:
        """Sign in with ``pin`` from now on (``""``: nobody); a new PIN ends every session."""
        await self._auth.set_pin(pin)

    @property
    def port(self) -> int | None:
        """The port listened on (useful after ``start(host, 0)``); None when stopped."""
        if self._runner is None:
            return None
        port: int = self._runner.addresses[0][1]
        return port

    async def start(self, host: str, port: int) -> None:
        """Listen at ``host:port``. Raises ``WebPortInUseError`` when another program has the
        port, ``WebListenError`` for any other bind failure (an address of another machine)."""
        if self._runner is not None:
            raise RuntimeError("the web interface is already listening")
        app = create_app()
        app[auth.AUTH] = self._auth  # set here, not passed: tests replace create_app
        if self.core is not None:
            app[api.CORE] = self.core
        runner = web.AppRunner(
            app,
            access_log=None,
            handler_cancellation=True,
            shutdown_timeout=_SHUTDOWN_TIMEOUT_S,
        )
        await runner.setup()
        try:
            await web.TCPSite(runner, host, port).start()
        except OSError as exc:
            await runner.cleanup()
            log.warning("the web interface cannot listen on port %d: errno %s", port, exc.errno)
            if exc.errno in _IN_USE:
                raise WebPortInUseError("the web port is in use") from None
            raise WebListenError("the web interface cannot listen") from None
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        log.info("web interface listening on port %d", self.port)

    async def stop(self) -> None:
        """Close every WebSocket and connection, stop listening. A no-op when stopped."""
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()
            await self._auth.end_all()  # its sockets are closed already (1001)
            log.info("web interface stopped")
