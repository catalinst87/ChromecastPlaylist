"""The Chromecast-facing media server: serves registered files by random token, to allowed IPs only.

This listener is separate from the web UI (architecture rule 7): it has one route,
``/media/<token>``, and a path is never taken from a request, only looked up from a token the
application registered.
Anyone who is not an allowed device address gets 403, whatever token they send. Tokens live until
they are revoked, ``clear()`` is called (item replaced or stopped) or the server stops.

Three kinds of item (M2.5, decision 2026-11-16 "How M2.5 serves growing files"):

- ``add``: a complete file, with ``Content-Length`` and single ranges.
- ``add_growing``: a file ffmpeg is still writing. ``200``, chunked, no ``Content-Length``,
  ``Accept-Ranges: none``, any ``Range`` ignored; the request is held until the file exists, then
  the file is tailed from byte 0 until the writer is done. Once the writer has finished, a request
  from byte 0 (no ``Range``, or ``bytes=0-...``) still gets the chunked contract, and only a range
  that starts later gets the complete file with ranges (M6.19.1: a ranged answer from byte 0 makes
  the Gen1 scan every fragment of the file before it plays). A writer that fails (or is stopped)
  aborts the connection, so the device never sees a clean end of a cut file.
- ``add_live``: the live-pipe fallback, ffmpeg's stdout. Same contract as growing, but the body
  can be read once (a second request gets ``410``).

Subtitles (M3.3): ``add_subtitle`` attaches WebVTT tracks to a registered media token, served at
``/sub/<token>/<track>.vtt`` as ``text/vtt`` with CORS (the Gen1 shows nothing without it). The
source is a ``.vtt`` path or an async provider (``EmbeddedSubtitleWorker.get``), awaited on the
device's request. Tracks expire with their media token.
"""

import asyncio
import ipaddress
import logging
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from aiohttp import web

from chromecastplaylist.core import paths
from chromecastplaylist.core.errors import ChromecastPlaylistError, NoFreePortError
from chromecastplaylist.core.net import (
    DEFAULT_PORT_RANGE,
    PortCheck,
    PortRange,
    _port_is_free,
    pick_port,
)

_log = logging.getLogger(__name__)

CHUNK_SIZE = 256 * 1024
GROWING_POLL_SECONDS = 0.1  # how often a growing file is checked for new bytes
LIVE_EXIT_WAIT_SECONDS = 5.0  # after a live pipe's EOF: how long to wait for the writer's result
_SHUTDOWN_TIMEOUT = 1.0  # seconds a handler may take to finish on stop(); streams are cut first
_RANGE_RE = re.compile(r"bytes=([0-9]*)-([0-9]*)")  # one range only; anything else does not match
VTT_CONTENT_TYPE = "text/vtt; charset=utf-8"

# A ready ``.vtt`` file, or a coroutine function that produces one (extraction on demand).
SubtitleSource = Path | Callable[[], Awaitable[Path]]


# Container name (``PlayPlan.container``) -> (video MIME type, audio-only MIME type).
_CONTENT_TYPES = {
    "mp4": ("video/mp4", "audio/mp4"),
    "mov": ("video/quicktime", "audio/mp4"),
    "matroska": ("video/x-matroska", "audio/x-matroska"),
    "webm": ("video/webm", "audio/webm"),
    "mpegts": ("video/mp2t", "video/mp2t"),
    "avi": ("video/x-msvideo", "video/x-msvideo"),
    "mp3": ("audio/mpeg", "audio/mpeg"),
    "ogg": ("audio/ogg", "audio/ogg"),
    "flac": ("audio/flac", "audio/flac"),
    "wav": ("audio/wav", "audio/wav"),
}


def content_type_for(container: str, *, has_video: bool) -> str:
    """The ``Content-Type`` to serve a file of this container with (never empty)."""
    video, audio = _CONTENT_TYPES.get(container.lower(), ("application/octet-stream",) * 2)
    return video if has_video else audio


@dataclass(frozen=True, slots=True)
class _Item:
    path: Path
    content_type: str
    writer: "asyncio.Future[None] | None" = None  # growing or live: done when the job is


@dataclass(frozen=True, slots=True)
class _LiveItem:
    chunks: AsyncIterator[bytes]
    content_type: str
    writer: "asyncio.Future[None]"


def _failed(writer: "asyncio.Future[None]") -> bool:
    """A done writer that did not finish cleanly (also retrieves the exception: no warning)."""
    return writer.cancelled() or writer.exception() is not None


@dataclass(frozen=True, slots=True)
class _Span:
    """An inclusive byte range, already clipped to the file size."""

    first: int
    last: int


class _Unsatisfiable(Exception):
    """The Range header cannot be served: answer 416."""


def _parse_range(header: str, size: int) -> _Span | None:
    """The span a ``Range`` header asks for, ``None`` for "send everything".

    Raises ``_Unsatisfiable`` for multi-range, malformed, reversed or out-of-file ranges.
    A unit other than ``bytes`` is ignored, as RFC 9110 allows.
    """
    if not header.strip().lower().startswith("bytes="):
        return None
    match = _RANGE_RE.fullmatch(header.strip().lower())
    if match is None:
        raise _Unsatisfiable
    start, end = match.groups()
    if not start and not end:
        raise _Unsatisfiable
    if not start:  # suffix: the last N bytes
        count = int(end)
        if count == 0 or size == 0:
            raise _Unsatisfiable
        return _Span(max(size - count, 0), size - 1)
    first = int(start)
    last = int(end) if end else size - 1
    if first >= size or last < first:
        raise _Unsatisfiable
    return _Span(first, min(last, size - 1))


def _from_start(request: web.BaseRequest) -> bool:
    """True when the request wants the body from byte 0: no ``Range`` (or one an ``If-Range``
    voids), or a single ``bytes=0-...`` range."""
    header = request.headers.get("Range")
    if header is None or "If-Range" in request.headers:
        return True
    header = header.strip().lower()
    if not header.startswith("bytes="):
        return True  # another unit is ignored (``_parse_range``): the whole body
    match = _RANGE_RE.fullmatch(header)
    return match is not None and match.group(1) != "" and int(match.group(1)) == 0


def _normalize(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An IP literal without scope id, IPv4-mapped IPv6 unmapped (so it compares equal)."""
    if not text:
        return None
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def url_host(address: str) -> str:
    """``address`` as the host part of a URL (IPv6 in brackets)."""
    return f"[{address}]" if ipaddress.ip_address(address).version == 6 else address


def _read(handle: BinaryIO, count: int) -> bytes:
    return handle.read(count)


class MediaServer:
    """Serves files to the target device: ``await start()``, ``add()`` items, ``await stop()``."""

    def __init__(
        self,
        local_ip: str,
        port_range: PortRange = DEFAULT_PORT_RANGE,
        *,
        allowed_ips: Iterable[str] = (),
        allow_loopback: bool = False,
        is_free: PortCheck = _port_is_free,
    ) -> None:
        self._local_ip = local_ip
        self._port_range = port_range
        self._is_free = is_free
        self._allow_loopback = allow_loopback  # tests only: production passes the device IPs
        self._allowed: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset()
        self.set_allowed_ips(allowed_ips)
        self._items: dict[str, _Item | _LiveItem] = {}
        self._live_taken: set[str] = set()
        self._subs: dict[tuple[str, int], SubtitleSource] = {}  # (media token, track id)
        self._streaming: dict[
            int, tuple[web.BaseRequest, str]
        ] = {}  # id(request) -> sending a body
        self._runner: web.AppRunner | None = None
        self.port: int | None = None

    def set_allowed_ips(self, ips: Iterable[str]) -> None:
        """Replace the addresses that may fetch media (the target device's addresses)."""
        parsed = (_normalize(ip) for ip in ips)
        self._allowed = frozenset(a for a in parsed if a is not None)

    def add(self, path: Path, content_type: str) -> str:
        """Register a file and return its URL. The server must be started."""
        return self._register(_Item(path, content_type))

    def add_growing(self, path: Path, content_type: str, writer: "asyncio.Future[None]") -> str:
        """Register a file that is still being written; ``writer`` is done when the job is.

        ``writer`` finishes normally when the file is complete and raises (or is cancelled) when
        the job failed or was stopped (``GrowingOutput.done``). Returns the URL.
        """
        return self._register(_Item(path, content_type, writer))

    def add_live(
        self, chunks: AsyncIterator[bytes], content_type: str, writer: "asyncio.Future[None]"
    ) -> str:
        """Register a live pipe (``TranscodeJob.chunks()``): one reader, no ranges, no seeking."""
        return self._register(_LiveItem(chunks, content_type, writer))

    def _register(self, item: _Item | _LiveItem) -> str:
        if self.port is None:
            raise RuntimeError("the media server is not started")
        token = secrets.token_urlsafe(24)
        self._items[token] = item
        return f"{self._base()}/media/{token}"

    def _base(self) -> str:
        return f"http://{url_host(self._local_ip)}:{self.port}"

    def add_subtitle(self, media_url: str, track_id: int, source: SubtitleSource) -> str:
        """Attach a WebVTT track to the registered media at ``media_url``; returns the track URL.

        ``track_id`` is the Cast track id (positive int). Registering the same id again replaces
        the source. Raises ``ValueError`` for an unknown media URL or a bad id.
        """
        token = media_url.rsplit("/", 1)[-1]
        if self.port is None or token not in self._items:
            raise ValueError("add_subtitle: the media URL is not registered")
        if isinstance(track_id, bool) or not isinstance(track_id, int) or track_id < 1:
            raise ValueError("add_subtitle: track_id must be a positive int")
        self._subs[(token, track_id)] = source
        return f"{self._base()}/sub/{token}/{track_id}.vtt"

    def subtitle_source(self, media_url: str, track_id: int) -> SubtitleSource | None:
        """The source served for track ``track_id`` of ``media_url`` (None: not registered)."""
        return self._subs.get((media_url.rsplit("/", 1)[-1], track_id))

    def revoke(self, url: str) -> None:
        """Expire the token in ``url`` and its subtitle tracks (an unknown URL is ignored)."""
        token = url.rsplit("/", 1)[-1]
        self._items.pop(token, None)
        for key in [k for k in self._subs if k[0] == token]:
            del self._subs[key]
        self._cut(lambda t: t == token)

    def clear(self) -> None:
        """Expire every token (item replaced or playback stopped)."""
        self._items.clear()
        self._subs.clear()
        self._live_taken.clear()
        self._cut(lambda _t: True)

    def _cut(self, match: Callable[[str], bool]) -> None:
        """Close the connections of running streams whose token matches.

        A client that stopped reading (a paused cast) leaves its handler waiting in a write that
        never completes, so the per-chunk token check alone would never release it.
        """
        for request, token in list(self._streaming.values()):
            if match(token):
                _drop(request)

    async def start(self) -> int:
        """Bind to the first free port of the range; returns the port.

        ``pick_port`` is a check, not a reservation: when the bind itself fails (another process
        took the port in between) the next free port is tried. Raises ``NoFreePortError``.
        """
        if self._runner is not None:
            raise RuntimeError("the media server is already started")
        app = web.Application()
        app.router.add_get("/media/{token}", self._serve)  # also answers HEAD
        app.router.add_route("OPTIONS", "/media/{token}", self._preflight)
        app.router.add_get(r"/sub/{token}/{track:[0-9]{1,9}}.vtt", self._serve_subtitle)
        app.router.add_route("OPTIONS", r"/sub/{token}/{track:[0-9]{1,9}}.vtt", self._preflight)
        app.on_response_prepare.append(self._add_cors)
        runner = web.AppRunner(
            app, access_log=None, handler_cancellation=True, shutdown_timeout=_SHUTDOWN_TIMEOUT
        )
        await runner.setup()
        first = self._port_range.first
        try:
            while first <= self._port_range.last:
                port = pick_port(
                    self._local_ip, PortRange(first, self._port_range.last), is_free=self._is_free
                )
                try:
                    await web.TCPSite(runner, self._local_ip, port).start()
                except OSError:
                    _log.info("media port %d was taken before the bind, trying the next one", port)
                    first = port + 1
                    continue
                self._runner, self.port = runner, port
                _log.info("media server listening on port %d", port)
                return port
            raise NoFreePortError("every port in the configured range is in use")
        except BaseException:
            await runner.cleanup()
            raise

    async def stop(self) -> None:
        self.clear()
        runner, self._runner, self.port = self._runner, None, None
        if runner is not None:
            await runner.cleanup()

    async def _add_cors(self, request: web.Request, response: web.StreamResponse) -> None:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Expose-Headers"] = (
            "Content-Range, Content-Length, Accept-Ranges"
        )
        if _log.isEnabledFor(logging.DEBUG):  # request log: no client address, no token
            _log.debug(
                "request %s %s range=%s -> %d",
                request.method,
                self._describe(request),
                request.headers.get("Range", "-")[:40],
                response.status,
            )

    def _describe(self, request: web.Request) -> str:
        """``media <file name>``, ``media live``, ``sub <track id>`` or ``unknown``."""
        track = request.match_info.get("track")
        if track is not None:
            return f"sub {track}"
        item = self._items.get(request.match_info.get("token", ""))
        if isinstance(item, _Item):
            return f"media {item.path.name}"
        return "media live" if isinstance(item, _LiveItem) else "unknown"

    def _client_allowed(self, request: web.Request) -> bool:
        client = _normalize(request.remote)
        if client is None:
            return False
        return client in self._allowed or (self._allow_loopback and client.is_loopback)

    async def _preflight(self, request: web.Request) -> web.Response:
        if not self._client_allowed(request):
            return web.Response(status=403)
        return web.Response(
            status=204,
            headers={
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type",
                "Access-Control-Max-Age": "600",
            },
        )

    async def _serve_subtitle(self, request: web.Request) -> web.Response:
        """The whole ``.vtt`` (small; ``Range`` ignored, as RFC 9110 allows). 404 when unknown."""
        if not self._client_allowed(request):
            return web.Response(status=403)
        key = (request.match_info["token"], int(request.match_info["track"]))
        source = self._subs.get(key)
        if source is None:
            return web.Response(status=404)
        loop = asyncio.get_running_loop()
        try:
            path = source if isinstance(source, Path) else await source()
            body = await loop.run_in_executor(None, path.read_bytes)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise  # this request itself is cancelled (client gone, server stopping)
            # The provider was closed under us (EmbeddedSubtitleWorker.close()): not our cancel.
            _log.info("subtitle track %d is no longer being prepared", key[1])
            return web.Response(status=503)
        except ChromecastPlaylistError as exc:
            _log.warning("subtitle track %d cannot be served: %s", key[1], exc.code)
            return web.Response(status=404)
        except Exception as exc:
            _log.warning("subtitle track %d cannot be served: %s", key[1], type(exc).__name__)
            return web.Response(status=404)
        if self._subs.get(key) is not source:  # revoked or replaced while it was prepared
            return web.Response(status=404)
        return web.Response(
            body=body,
            headers={"Content-Type": VTT_CONTENT_TYPE, "Cache-Control": "no-store"},
        )

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        if not self._client_allowed(request):  # before the token lookup: no oracle for strangers
            return web.Response(status=403)
        token = request.match_info["token"]
        item = self._items.get(token)
        if item is None:
            return web.Response(status=404)
        if isinstance(item, _LiveItem):
            return await self._serve_live(request, token, item)
        writer = item.writer
        if writer is not None:
            if writer.done() and _failed(writer):
                return web.Response(status=404)  # the job died: its partial file is gone
            # M6.19.1: a finished job is still served chunked from byte 0. With a length and
            # ranges, the Gen1 reads every fragment's header (one request each) before it plays:
            # about 45 s for a 25 min remainder (spike m619-slow-resume-findings.md).
            if not writer.done() or _from_start(request):
                return await self._serve_growing(request, token, item, writer)
        loop = asyncio.get_running_loop()
        try:
            handle = await loop.run_in_executor(None, _open, item.path)
        except OSError:
            _log.warning("registered media file cannot be opened")
            return web.Response(status=404)
        try:
            return await self._stream(request, token, item, handle)
        finally:
            handle.close()

    def _streaming_headers(self, content_type: str) -> dict[str, str]:
        return {"Accept-Ranges": "none", "Content-Type": content_type}

    async def _serve_growing(
        self, request: web.Request, token: str, item: _Item, writer: "asyncio.Future[None]"
    ) -> web.StreamResponse:
        """Hold until the file exists, then tail it chunked from byte 0 (``Range`` ignored)."""
        loop = asyncio.get_running_loop()
        self._streaming[id(request)] = (request, token)
        try:
            while True:  # hold the request until ffmpeg has created the file
                if self._items.get(token) is not item:
                    return web.Response(status=404)
                finished = writer.done()  # before the open, so a file made just before is seen
                try:
                    handle = await loop.run_in_executor(None, _open, item.path)
                    break
                except FileNotFoundError:
                    if finished:
                        return web.Response(status=404)
                except OSError:
                    _log.warning("growing media file cannot be opened")
                    return web.Response(status=404)
                await asyncio.sleep(GROWING_POLL_SECONDS)
            try:
                return await self._tail(request, token, item, writer, handle)
            finally:
                handle.close()
        finally:
            self._streaming.pop(id(request), None)

    async def _tail(
        self,
        request: web.Request,
        token: str,
        item: _Item,
        writer: "asyncio.Future[None]",
        handle: BinaryIO,
    ) -> web.StreamResponse:
        loop = asyncio.get_running_loop()
        response = web.StreamResponse(
            status=200, headers=self._streaming_headers(item.content_type)
        )
        await response.prepare(request)
        if request.method == "HEAD":
            return response
        try:
            while self._items.get(token) is item:
                finished = writer.done()  # before the read: bytes written before the exit count
                chunk = await loop.run_in_executor(None, _read, handle, CHUNK_SIZE)
                if chunk:
                    await response.write(chunk)
                elif not finished:
                    await asyncio.sleep(GROWING_POLL_SECONDS)  # at the written edge: wait
                elif _failed(writer):
                    break
                else:
                    await response.write_eof()
                    return response
            _drop(request)  # revoked or the job died: never end the body cleanly
        except ConnectionResetError:
            _log.debug("media client disconnected mid-body")
        return response

    async def _serve_live(
        self, request: web.Request, token: str, item: _LiveItem
    ) -> web.StreamResponse:
        """Stream the pipe to the first GET; the first chunk is awaited before the headers."""
        headers = self._streaming_headers(item.content_type)
        if request.method == "HEAD":
            return web.Response(status=200, headers=headers)
        if token in self._live_taken:
            return web.Response(status=410)  # a pipe cannot be read twice
        self._live_taken.add(token)
        response = web.StreamResponse(status=200, headers=headers)
        self._streaming[id(request)] = (request, token)
        try:
            async for chunk in item.chunks:
                if self._items.get(token) is not item:
                    break
                if not response.prepared:
                    await response.prepare(request)
                await response.write(chunk)
            else:
                await asyncio.wait({item.writer}, timeout=LIVE_EXIT_WAIT_SECONDS)
                if item.writer.done() and not _failed(item.writer):
                    if not response.prepared:
                        await response.prepare(request)
                    await response.write_eof()
                    return response
            if not response.prepared:
                return web.Response(status=404)  # the job died before any byte
            _drop(request)
        except ConnectionResetError:
            _log.debug("media client disconnected mid-body")
        finally:
            self._streaming.pop(id(request), None)
        return response

    async def _stream(
        self, request: web.Request, token: str, item: _Item, handle: BinaryIO
    ) -> web.StreamResponse:
        loop = asyncio.get_running_loop()
        size = await loop.run_in_executor(None, _size, handle)
        headers = {"Accept-Ranges": "bytes", "Content-Type": item.content_type}
        span: _Span | None = None
        status = 200
        # No validators are sent, so an If-Range can never match: RFC 9110 then says to ignore
        # the Range and send the whole representation, which is always correct.
        range_header = request.headers.get("Range")
        if range_header is not None and "If-Range" not in request.headers:
            try:
                span = _parse_range(range_header, size)
            except _Unsatisfiable:
                headers["Content-Range"] = f"bytes */{size}"
                return web.Response(status=416, headers=headers)
        if span is not None:
            status = 206
            headers["Content-Range"] = f"bytes {span.first}-{span.last}/{size}"
        first, last = (span.first, span.last) if span else (0, size - 1)
        length = last - first + 1 if size else 0
        response = web.StreamResponse(status=status, headers=headers)
        response.content_length = length
        await response.prepare(request)
        if request.method == "HEAD" or length == 0:
            return response
        handle.seek(first)
        remaining = length
        self._streaming[id(request)] = (request, token)
        try:
            while remaining > 0:
                if self._items.get(token) is not item:  # revoked while streaming
                    _drop(request)
                    break
                chunk = await loop.run_in_executor(None, _read, handle, min(CHUNK_SIZE, remaining))
                if not chunk:  # file shrank under us: end the connection, do not hang
                    _drop(request)
                    break
                await response.write(chunk)
                remaining -= len(chunk)
        except ConnectionResetError:
            _log.debug("media client disconnected mid-body")
        finally:
            self._streaming.pop(id(request), None)
        return response


def _drop(request: web.BaseRequest) -> None:
    """Cut the connection now: the body is shorter than the Content-Length we promised.

    ``abort`` and not ``close``: close waits for the write buffer to flush, which never happens
    when the client stopped reading.
    """
    if request.transport is not None:
        request.transport.abort()


def _open(path: Path) -> BinaryIO:
    return open(paths.tool_arg(path), "rb")  # noqa: PTH123 - a long Windows path needs the prefix


def _size(handle: BinaryIO) -> int:
    return handle.seek(0, 2)  # end of the open file; no second stat that could race


__all__ = ["VTT_CONTENT_TYPE", "MediaServer", "SubtitleSource", "url_host"]
