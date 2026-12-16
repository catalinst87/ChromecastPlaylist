"""Playback, device, playlist, track, plan, settings and state routes of the web interface (M7.5
to M7.7, M7.9, M7.10; ``assets/docs/api.md`` 4 to 7).

Each command route decodes its JSON body into one core ``Command`` with the core codec
(``messages.decode_fields``, so REST and WebSocket apply the same checks), hands it to the core
with ``WebCore.dispatch`` and answers ``202 {"ok": true}``; what the core does with it arrives as
events. Only the web layer's own checks fail the request: body shape, content type, size, and
the manual device address (``manual_host_invalid``, checked here for a direct answer). The
WebSocket (``web/ws.py``) uses the same checks (:func:`check_command`, :func:`field_of`) and the
same web view of events (:func:`web_event`).
"""

import asyncio
import dataclasses
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Final, Protocol

from aiohttp import web

from chromecastplaylist import __version__
from chromecastplaylist.core import commands as c
from chromecastplaylist.core import thumbnails
from chromecastplaylist.core.device_manager import normalize_manual_host
from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    InvalidDataError,
    ManualHostError,
    SettingNotAllowedError,
    ThumbnailNotFoundError,
    WebStreamImageNotFoundError,
    user_text,
)
from chromecastplaylist.core.events import (
    THUMB_KEY,
    DevicesChanged,
    ErrorOccurred,
    Event,
    PlanChanged,
    PlaylistsChanged,
    SettingsChanged,
    Snapshot,
    ThumbnailsChanged,
    ThumbnailStatus,
    TracksChanged,
)
from chromecastplaylist.core.messages import decode_fields, loads
from chromecastplaylist.core.settings import Settings, validate
from chromecastplaylist.core.webstream import CapturedImage
from chromecastplaylist.web import wire
from chromecastplaylist.web.auth import error_response


class WebCore(Protocol):
    """What the web routes use of ``core.service.CoreService`` (tests pass a fake)."""

    def dispatch(
        self, command: c.Command, done: Callable[[str | None], None] | None = None
    ) -> bool:
        """Queue ``command``; False: the core is not running. ``done`` (core thread) gets the id
        of the playlist the command created, or None (``CoreService.dispatch``)."""

    def snapshot(self) -> Snapshot:
        """The latest snapshot."""

    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]:
        """Call ``callback`` (on the core thread) with the snapshot, then every event; returns
        ``unsubscribe``. Raises ``RuntimeError`` when the core is not running."""

    def playlist_export(self, playlist_id: str) -> tuple[str, str] | None:
        """``(name, M3U8 text with file names only)`` of a playlist; None: unknown id."""

    def media_durations(self, paths: Sequence[Path]) -> tuple[dict[Path, float], bool]:
        """Known durations of library files, and True while others still wait for a background
        probe (``CoreService.media_durations``, M7.23.4)."""

    def web_stream_poster(self) -> CapturedImage | None:
        """The current web stream's poster bytes, checked at the extension boundary (FT2.8)."""

    def web_stream_favicon(self) -> CapturedImage | None:
        """The current web stream's site icon bytes, checked at the extension boundary (FT2.8)."""


CORE: Final = web.AppKey("core", WebCore)

COMMAND_ROUTES: Final[dict[str, type[c.Command]]] = {
    "/api/playback/play": c.Play,
    "/api/playback/pause": c.Pause,
    "/api/playback/stop": c.Stop,
    "/api/playback/next": c.Next,
    "/api/playback/previous": c.Previous,
    "/api/playback/seek": c.Seek,
    "/api/playback/volume": c.SetVolume,
    "/api/playback/mute": c.SetMuted,
    "/api/playback/reload": c.Reload,
    "/api/devices/select": c.SelectDevice,
    "/api/devices/manual": c.AddManualDevice,
    "/api/devices/manual/remove": c.RemoveManualDevice,
    "/api/devices/profile": c.SetProfileOverride,
    "/api/playlists": c.CreatePlaylist,
    "/api/playlists/{playlist_id}/items/move": c.MoveItems,
    "/api/playlists/{playlist_id}/items/remove": c.RemoveItems,
    "/api/playlists/{playlist_id}/sort": c.SortPlaylist,
    "/api/playlists/{playlist_id}/dedupe": c.DedupePlaylist,
    "/api/playlists/{playlist_id}/remove-watched": c.RemoveWatched,
    "/api/playlists/{playlist_id}/shuffle": c.SetShuffle,
    "/api/playlists/{playlist_id}/repeat": c.SetRepeat,
    "/api/items/{item_id}/play": c.PlayItem,
    "/api/tracks/audio": c.SelectAudio,
    "/api/tracks/subtitle": c.SelectSubtitle,
    "/api/tracks/subtitle-delay": c.SetSubtitleDelay,
    "/api/power/off": c.PowerOffNow,
    "/api/power/after-current": c.SetShutdownAfterCurrent,
    "/api/power/cancel": c.CancelPendingShutdown,
    "/api/web-stream/play": c.PlayWebStream,
    "/api/web-stream/episode": c.PlayWebEpisode,
    "/api/web-stream/cancel": c.CancelWebStreamWait,
    "/api/web-stream/clear": c.ClearWebStream,
}
"""``POST`` routes; a ``{name}`` path parameter fills the command field of that name."""

OTHER_COMMAND_ROUTES: Final[dict[tuple[str, str], type[c.Command]]] = {
    ("PATCH", "/api/playlists/{playlist_id}"): c.RenamePlaylist,
    ("DELETE", "/api/playlists/{playlist_id}"): c.DeletePlaylist,
}


HIDDEN_SETTINGS: Final = frozenset({"ffmpeg_path", "temp_dir", "web_roots", "web_bind", "web_port"})
"""Settings left out of the web view (api.md 7.1): server paths and listener details."""

EDITABLE: Final = (
    "resume_on_play",
    "connect_last_device",
    "on_quit",
    "video_quality",
    "subtitles_enabled",
    "audio_languages",
    "subtitle_languages",
    "subtitle_style",
    "web_stream_auto_next",
)
"""The settings a web client may change (api.md 7.7); every other key is ``setting_not_allowed``."""

RESTART_REQUIRED: Final[frozenset[str]] = frozenset()
"""Editable settings that apply only after a restart (``restart_required``); none today."""


class Refused(Exception):
    """A web request or frame refused with ``error`` naming ``field``."""

    def __init__(self, error: ChromecastPlaylistError, field: str | None) -> None:
        super().__init__(error.code)
        self.error = error
        self.field = field


def settings_command(fields: dict[str, Any], current: Settings) -> c.UpdateSettings:
    """The ``update_settings`` of a web change (REST and WebSocket, api.md 7.7): the allow-list,
    the codec, then ``settings.validate`` on the current values with each changed one. Raises
    :class:`Refused`; nothing is sent then."""
    for key in fields:
        if key not in EDITABLE:
            raise Refused(SettingNotAllowedError("setting not allowed from the web"), key)
    owner = c.UpdateSettings.TYPE
    try:
        command = decode_fields(c.UpdateSettings, fields, owner)
    except InvalidDataError as exc:
        raise Refused(exc, field_of(exc, owner)) from None
    # one changed value at a time, so the error names its field; the editable settings have no
    # check that spans two of them, so this equals checking the merged values
    for key in EDITABLE:
        if (value := getattr(command, key)) is not None:
            try:
                validate(dataclasses.replace(current, **{key: value}))
            except ChromecastPlaylistError as exc:
                raise Refused(exc, key) from None
    return command


def field_of(exc: InvalidDataError, owner: str) -> str | None:
    """The field an ``InvalidDataError`` of message ``owner`` names, if any."""
    # codec and __post_init__ messages start with "<type>.<field>:" (core/messages.py)
    head = str(exc).partition(":")[0]
    return head.removeprefix(owner + ".") if head.startswith(owner + ".") else None


def check_command(command: c.Command) -> None:
    """The web layer's own checks of a decoded command (REST and WebSocket): a manual device
    address must be an IP literal. Raises ``ManualHostError``."""
    if isinstance(command, c.AddManualDevice | c.RemoveManualDevice):
        normalize_manual_host(command.host)


def web_event(event: Event) -> dict[str, Any]:
    """The web view of ``event`` (api.md 7.1, 8.2): settings without ``HIDDEN_SETTINGS``, an
    ``error`` with its ``message``."""
    data = event.to_dict()
    settings = data.get("settings")
    if isinstance(settings, dict):
        data["settings"] = {k: v for k, v in settings.items() if k not in HIDDEN_SETTINGS}
    if isinstance(event, ErrorOccurred):
        data["message"] = user_text(event.code, event.detail)
    return data


class ContentTypeError(Exception):
    """A request body that is not ``application/json`` (``415 invalid_data``)."""


async def json_body(request: web.Request) -> dict[str, Any]:
    """The JSON object of the body; ``{}`` when there is none. Too large: aiohttp raises
    ``HTTPRequestEntityTooLarge`` (``client_max_size``), turned into ``request_too_large``."""
    raw = await request.read()
    if not raw:
        return {}
    if request.content_type != "application/json":
        raise ContentTypeError
    data = loads(raw)
    if not isinstance(data, dict):
        raise InvalidDataError("body: expected an object")
    return data


def _command_handler(cls: type[c.Command]) -> Callable[[web.Request], Awaitable[web.Response]]:
    async def handle(request: web.Request) -> web.Response:
        try:
            data = await json_body(request)
        except ContentTypeError:
            return error_response(InvalidDataError("not JSON"), status=415)
        except InvalidDataError as exc:
            return error_response(exc)
        for name, value in request.match_info.items():
            if name in data:  # api.md 4: a path parameter's field cannot also come in the body
                return error_response(InvalidDataError(f"{name}: set by the path"), name)
            data[name] = value
        if cls is c.SetProfileOverride and data.get("profile_id") == "":
            data["profile_id"] = None  # REST only: "" clears the override (api.md 6)
        try:
            command = decode_fields(cls, data, cls.TYPE)
        except InvalidDataError as exc:
            return error_response(exc, field_of(exc, cls.TYPE))
        try:
            check_command(command)
        except ManualHostError as exc:
            return error_response(exc, "host")
        if not request.app[CORE].dispatch(command):
            return error_response(ChromecastPlaylistError("the core is not running"))
        return wire.json_response({"ok": True}, status=202)

    return handle


async def _devices(request: web.Request) -> web.Response:
    devices = request.app[CORE].snapshot().devices
    return wire.json_response(DevicesChanged(devices).to_dict()["devices"])


async def _playlists(request: web.Request) -> web.Response:
    playlists = request.app[CORE].snapshot().playlists
    return wire.json_response(PlaylistsChanged(playlists).to_dict()["playlists"])


async def _tracks(request: web.Request) -> web.Response:
    tracks = request.app[CORE].snapshot().tracks
    return wire.json_response(TracksChanged(tracks).to_dict()["tracks"])


async def _plan(request: web.Request) -> web.Response:
    plan = request.app[CORE].snapshot().plan
    return wire.json_response(PlanChanged(plan).to_dict()["plan"])


async def _thumbnails(request: web.Request) -> web.Response:
    info = request.app[CORE].snapshot().thumbnails
    return wire.json_response(ThumbnailsChanged(info).to_dict()["thumbnails"])


SHEET_PREFIX: Final = "/api/thumbnails/"
SHEET_CACHE: Final = "private, max-age=86400, immutable"
"""The one ``/api/`` exception to ``no-store`` (api.md 3): the key names the content."""
_SHEET_N: Final = re.compile(r"[0-9]{1,3}")


async def _thumbnail_sheet(request: web.Request) -> web.Response:
    """``GET /api/thumbnails/{key}/{n}.jpg``: sheet ``n`` of the current item's ready sprite.
    Anything else is ``404 thumbnail_not_found`` (one code, so nothing can be probed). The file
    comes from ``thumbnails.sheet_path`` (checked key and number), never from the URL."""
    key, n = request.match_info["key"], request.match_info["n"]
    info = request.app[CORE].snapshot().thumbnails
    missing = ThumbnailNotFoundError("no such preview sheet")
    ready = info is not None and info.status is ThumbnailStatus.READY
    if not THUMB_KEY.fullmatch(key) or not ready or info is None or info.key != key:
        return error_response(missing, "key")
    if not _SHEET_N.fullmatch(n) or int(n) >= info.sheets:
        return error_response(missing, "n")
    path = await asyncio.to_thread(thumbnails.sheet_path, key, int(n))
    try:
        body = None if path is None else await asyncio.to_thread(path.read_bytes)
    except OSError:
        body = None
    if body is None:
        return error_response(missing, "n")
    headers = {"Cache-Control": SHEET_CACHE, "ETag": f'"{key}-{int(n)}"'}
    return web.Response(body=body, content_type="image/jpeg", headers=headers)


def _web_stream_image(
    read: Callable[[WebCore], CapturedImage | None],
) -> Callable[[web.Request], Awaitable[web.Response]]:
    """``GET /api/web-stream/poster`` and ``/favicon`` (api.md 7.10): the image bytes the
    extension sent (type, magic bytes, size and dimensions checked in ``core/webstream.py``),
    never its address. None held: ``404 webstream_image_not_found``. ``no-store`` like every
    ``/api/`` answer; the page adds ``?v=`` per stream so a new picture is fetched."""

    async def handle(request: web.Request) -> web.Response:
        image = read(request.app[CORE])
        if image is None:
            return error_response(WebStreamImageNotFoundError("no web stream image"))
        return web.Response(body=image.data, content_type=image.content_type)

    return handle


async def _subtitle_style(request: web.Request) -> web.Response:
    """``POST /api/tracks/subtitle-style``: ``{"subtitle_style": SubtitleStyle}`` -> an
    ``update_settings`` with that one field; no other setting can come through this route."""
    try:
        data = await json_body(request)
    except ContentTypeError:
        return error_response(InvalidDataError("not JSON"), status=415)
    except InvalidDataError as exc:
        return error_response(exc)
    if data.get("subtitle_style") is None:
        return error_response(InvalidDataError("subtitle_style: required"), "subtitle_style")
    owner = c.UpdateSettings.TYPE
    try:
        command = decode_fields(c.UpdateSettings, {"subtitle_style": data["subtitle_style"]}, owner)
    except InvalidDataError as exc:
        return error_response(exc, "subtitle_style")
    if not request.app[CORE].dispatch(command):
        return error_response(ChromecastPlaylistError("the core is not running"))
    return wire.json_response({"ok": True}, status=202)


async def _settings(request: web.Request) -> web.Response:
    settings = web_event(SettingsChanged(request.app[CORE].snapshot().settings))["settings"]
    return wire.json_response(
        {"settings": settings, "editable": list(EDITABLE), "version": __version__}
    )


async def _patch_settings(request: web.Request) -> web.Response:
    """``PATCH /api/settings``: some editable fields -> one checked ``update_settings``."""
    try:
        data = await json_body(request)
    except ContentTypeError:
        return error_response(InvalidDataError("not JSON"), status=415)
    except InvalidDataError as exc:
        return error_response(exc)
    core = request.app[CORE]
    try:
        command = settings_command(data, core.snapshot().settings)
    except Refused as refused:
        return error_response(refused.error, refused.field)
    if not core.dispatch(command):
        return error_response(ChromecastPlaylistError("the core is not running"))
    changed = {k for k in EDITABLE if getattr(command, k) is not None}
    body = {"ok": True, "restart_required": sorted(changed & RESTART_REQUIRED)}
    return wire.json_response(body, status=202)


async def _state(request: web.Request) -> web.Response:
    return wire.json_response(web_event(request.app[CORE].snapshot()))


class _NoCore:
    """The core of an app built without one (``create_app()`` in tests): refuses commands."""

    def dispatch(
        self, command: c.Command, done: Callable[[str | None], None] | None = None
    ) -> bool:
        return False

    def snapshot(self) -> Snapshot:
        return Snapshot()

    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]:
        callback(Snapshot())
        return lambda: None

    def playlist_export(self, playlist_id: str) -> tuple[str, str] | None:
        return None

    def media_durations(self, paths: Sequence[Path]) -> tuple[dict[Path, float], bool]:
        return {}, False

    def web_stream_poster(self) -> CapturedImage | None:
        return None

    def web_stream_favicon(self) -> CapturedImage | None:
        return None


def add_routes(app: web.Application, core: WebCore | None) -> None:
    """The M7.5, M7.7, M7.9 and M7.10 routes and ``GET /api/state``, sending to ``core`` (None: a
    core that refuses every command)."""
    app[CORE] = core or _NoCore()
    for path, cls in COMMAND_ROUTES.items():
        app.router.add_post(path, _command_handler(cls))
    for (method, path), cls in OTHER_COMMAND_ROUTES.items():
        app.router.add_route(method, path, _command_handler(cls))
    app.router.add_get("/api/devices", _devices)
    app.router.add_get("/api/playlists", _playlists)
    app.router.add_get("/api/tracks", _tracks)
    app.router.add_get("/api/plan", _plan)
    app.router.add_get("/api/thumbnails", _thumbnails)
    app.router.add_get(SHEET_PREFIX + "{key}/{n}.jpg", _thumbnail_sheet)
    app.router.add_post("/api/tracks/subtitle-style", _subtitle_style)
    app.router.add_get("/api/settings", _settings)
    app.router.add_patch("/api/settings", _patch_settings)
    app.router.add_get("/api/state", _state)
    app.router.add_get("/api/web-stream/poster", _web_stream_image(lambda c: c.web_stream_poster()))
    app.router.add_get(
        "/api/web-stream/favicon", _web_stream_image(lambda c: c.web_stream_favicon())
    )
