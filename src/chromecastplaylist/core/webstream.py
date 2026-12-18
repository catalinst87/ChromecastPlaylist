"""Captured web stream models and trust-boundary validation (FT2.4).

Pure ``core/`` module: no Qt, no aiohttp, no network I/O. Every field that can carry a signed
URL, cookie, header or raw image byte is marked ``repr=False`` so logs never leak secrets.
"""

import base64
import binascii
import enum
import hashlib
import logging
import math
import re
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final
from urllib.parse import parse_qsl, urlencode, urlsplit

from chromecastplaylist.core.errors import WebStreamMessageInvalidError, WebStreamProtectedError

log = logging.getLogger(__name__)

MAX_URL_CHARS: Final = 4096
MAX_HEADERS: Final = 16
MAX_HEADER_VALUE_CHARS: Final = 4096
MAX_VARIANTS: Final = 64
MAX_AUDIO_RENDITIONS: Final = 64
MAX_SUBTITLES: Final = 128
MAX_EPISODES: Final = 500
MAX_POSTER_BYTES: Final = 64 * 1024
MAX_FAVICON_BYTES: Final = 8 * 1024
POSTER_MIN_PX: Final = 32
POSTER_MAX_PX: Final = 480
FAVICON_MIN_PX: Final = 16
FAVICON_MAX_PX: Final = 256
POSTER_SOURCES: Final = frozenset({"jsonld", "img", "og"})
IMAGE_TYPES: Final = frozenset({"image/webp", "image/jpeg", "image/png"})
SUBTITLE_FORMATS: Final = frozenset({"vtt", "srt", "ass"})

# Canonical casing for the only request headers the extension may forward (L4, FT2.11).
ALLOWED_HEADERS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "referer": "Referer",
        "origin": "Origin",
        "user-agent": "User-Agent",
        "cookie": "Cookie",
        "accept": "Accept",
        "accept-language": "Accept-Language",
    }
)

_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE: Final = re.compile(r"\s+")
_TRACKING_PARAM_RE: Final = re.compile(r"^(?:utm_|fbclid$|gclid$|ref$|si$)", re.IGNORECASE)
_VIDEO_CODEC_PREFIXES: Final = ("avc1.", "avc3.", "hvc1.", "hev1.", "vp09.", "vp08.", "av01.")
_VIDEO_CODEC_EXACT: Final = frozenset({"vp8", "vp9", "h264", "hevc", "av1"})

LOCAL_PROTOCOL_WHITELIST: Final = "file"
RELAY_PROTOCOL_WHITELIST: Final = "file,http,tcp"
RELAY_PATH_PREFIX: Final = "/r/"


def is_relay_url(url: str) -> bool:
    """True only for an ``http://127.0.0.1:<port>/r/...`` loopback relay URL (FT2.5)."""
    if not url or len(url) > MAX_URL_CHARS or _CONTROL_RE.search(url) or _WHITESPACE_RE.search(url):
        return False
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.username is not None or parts.password is not None:
        return False
    if parts.hostname != "127.0.0.1":
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port is None or not (1 <= port <= 65535):
        return False
    return parts.path.startswith(RELAY_PATH_PREFIX)


class StreamKind(enum.StrEnum):
    """How the captured stream is delivered by the upstream host."""

    HLS = "hls"
    HLS_MEDIA = "hls_media"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class StreamVariant:
    """One video variant listed in an HLS master playlist."""

    url: str = field(repr=False)
    bandwidth: int | None = None
    width: int | None = None
    height: int | None = None
    codecs: str | None = None
    frame_rate: float | None = None
    audio_group: str | None = None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class AudioRendition:
    """One ``#EXT-X-MEDIA:TYPE=AUDIO`` rendition in an HLS master playlist."""

    group_id: str
    name: str
    language: str | None = None
    url: str | None = field(default=None, repr=False)
    default: bool = False
    autoselect: bool = False
    channels: str | None = None
    active: bool = False  # the page's player plays this rendition (BF7.5)


@dataclass(frozen=True, slots=True)
class CapturedSubtitle:
    """One text subtitle track found in the player frame (never a ``#xywh=`` thumbnail VTT)."""

    url: str = field(repr=False)
    label: str
    language: str | None = None
    format: str = "vtt"
    default: bool = False
    active: bool = False  # the page's player shows this track (BF7.5)


@dataclass(frozen=True, slots=True)
class CapturedEpisode:
    """One entry of the page's episode list, in page order, with its browser-history mark."""

    number: int | None
    label: str
    title: str | None = None
    url: str | None = field(default=None, repr=False)
    current: bool = False
    opened: bool = False


@dataclass(frozen=True, slots=True)
class StreamMetadata:
    """Page metadata collected in lesson L10 order."""

    title: str
    season: int | None = None
    episode: int | None = None
    episode_title: str | None = None
    audio_label: str | None = None
    duration_s: float | None = None


@dataclass(frozen=True, slots=True)
class CapturedImage:
    """A decoded-and-checked poster or favicon kept in memory only (design 4.3a, 10.7)."""

    content_type: str
    data: bytes = field(repr=False)
    width: int
    height: int
    source: str | None = None


@dataclass(frozen=True, slots=True)
class CapturedStream:
    """One stream capture message sent by the paired browser extension (kept in memory only)."""

    tab_id: int
    page_url: str = field(repr=False)
    domain: str
    kind: StreamKind
    master_url: str = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    variants: tuple[StreamVariant, ...]
    audio_renditions: tuple[AudioRendition, ...]
    subtitles: tuple[CapturedSubtitle, ...]
    server_label: str | None
    metadata: StreamMetadata
    episodes: tuple[CapturedEpisode, ...]
    poster: CapturedImage | None = None
    favicon: CapturedImage | None = None
    received_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def fnv1a_32(title: str) -> int:
    """FNV-1a 32-bit hash of the normalised show title (design 4.3a)."""
    normalised = _WHITESPACE_RE.sub(" ", title.strip().lower()).encode("utf-8")
    h = 0x811C9DC5
    for byte in normalised:
        h ^= byte
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h


def poster_shift(title: str) -> int:
    """Default-poster hue shift (0..11) shared by desktop, phone and extension (design 4.3a)."""
    return fnv1a_32(title) % 12


def constant_query_params(urls: Iterable[str]) -> frozenset[str]:
    """Query parameter names whose value is identical across every URL in ``urls`` (FT2.11)."""
    parsed: list[dict[str, str]] = []
    for raw in urls:
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return frozenset()
        first_seen: dict[str, str] = {}
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            first_seen.setdefault(k, v)
        parsed.append(first_seen)
    if len(parsed) < 2:
        return frozenset()
    head = parsed[0]
    return frozenset(k.lower() for k, v in head.items() if all(p.get(k) == v for p in parsed[1:]))


def normalise_page_url(url: str, ignore_params: Iterable[str] = ()) -> str:
    """Normalise a web page URL identically to ``extension/capture.js:normaliseUrl`` (FT2.6)."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return url
    if host.startswith("www."):
        host = host[4:]
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        return url
    default_port = 80 if scheme == "http" else 443 if scheme == "https" else None
    netloc = host if port is None or port == default_port else f"{host}:{port}"
    path = parts.path.rstrip("/").lower()
    ignored = {p.lower() for p in ignore_params}
    params = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _TRACKING_PARAM_RE.match(k) and k.lower() not in ignored
    )
    query = urlencode(params)
    return f"{scheme}://{netloc}{path}" + (f"?{query}" if query else "")


def page_key(url: str, ignore_params: Iterable[str] = ()) -> str:
    """Opaque 32-hex key for a normalised page URL (never leaks the URL in snapshots or SQLite)."""
    return hashlib.sha256(normalise_page_url(url, ignore_params).encode("utf-8")).hexdigest()[:32]


def web_stream_fingerprint(key: str) -> str:
    """``media.fingerprint`` key for a web stream's persisted resume and watched record."""
    return f"web:{key}"


def variant_lists_video(variant: StreamVariant) -> bool:
    """True when an HLS variant advertises video (resolution or a video codec tag, lesson L7)."""
    if variant.width is not None or variant.height is not None:
        return True
    if not variant.codecs:
        return False
    for part in variant.codecs.split(","):
        tag = part.strip().lower()
        if tag in _VIDEO_CODEC_EXACT or tag.startswith(_VIDEO_CODEC_PREFIXES):
            return True
    return False


def parse_image_dimensions(content_type: str, data: bytes) -> tuple[int, int] | None:
    """Check the magic bytes of ``data`` for ``content_type`` and read ``(width, height)``.

    Returns ``None`` if the magic bytes do not match or the header cannot be decoded cleanly.
    """
    if content_type == "image/png":
        return _png_dimensions(data)
    if content_type == "image/jpeg":
        return _jpeg_dimensions(data)
    if content_type == "image/webp":
        return _webp_dimensions(data)
    return None


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    length, chunk = struct.unpack(">I4s", data[8:16])
    if length != 13 or chunk != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    return (width, height) if width > 0 and height > 0 else None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    pos = 2
    size = len(data)
    while pos + 2 <= size:
        if data[pos] != 0xFF:
            return None
        while pos < size and data[pos] == 0xFF:
            pos += 1
        if pos >= size:
            return None
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:  # start of scan: no SOF found before compressed data
            return None
        if pos + 2 > size:
            return None
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > size:
            return None
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if seg_len < 7:
                return None
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            return (width, height) if width > 0 and height > 0 else None
        pos += seg_len
    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    riff_size = struct.unpack("<I", data[4:8])[0]
    if riff_size + 8 > len(data) + 1:
        return None
    chunk = data[12:16]
    if chunk == b"VP8 ":
        # Keyframe tag at offset 20 (3 bytes frame tag + 3 bytes start code 9d 01 2a)
        if data[23:26] != b"\x9d\x01\x2a":
            return None
        raw_w, raw_h = struct.unpack("<HH", data[26:30])
        width, height = raw_w & 0x3FFF, raw_h & 0x3FFF
        return (width, height) if width > 0 and height > 0 else None
    if chunk == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            return None
        bits = struct.unpack("<I", data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return width, height
    if chunk == b"VP8X":
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    return None


# ---- trust-boundary stream parser -----------------------------------------------------------


def _invalid(field_name: str) -> WebStreamMessageInvalidError:
    return WebStreamMessageInvalidError(f"stream.{field_name}")


def _req_str(obj: Mapping[str, object], key: str, max_len: int, path: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value or len(value) > max_len or _CONTROL_RE.search(value):
        raise _invalid(path)
    return value


def _opt_str(obj: Mapping[str, object], key: str, max_len: int, path: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_len or _CONTROL_RE.search(value):
        raise _invalid(path)
    stripped = value.strip()
    return stripped or None


def _req_int(obj: Mapping[str, object], key: str, lo: int, hi: int, path: str) -> int:
    value = obj.get(key)
    if type(value) is not int or not (lo <= value <= hi):
        raise _invalid(path)
    return value


def _opt_int(obj: Mapping[str, object], key: str, lo: int, hi: int, path: str) -> int | None:
    value = obj.get(key)
    if value is None:
        return None
    if type(value) is not int or not (lo <= value <= hi):
        raise _invalid(path)
    return value


def _opt_bool(obj: Mapping[str, object], key: str, path: str) -> bool:
    value = obj.get(key)
    if value is None:
        return False
    if type(value) is not bool:
        raise _invalid(path)
    return value


def _opt_float(
    obj: Mapping[str, object], key: str, lo: float, hi: float, path: str
) -> float | None:
    value = obj.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(path)
    num = float(value)
    if not math.isfinite(num) or not (lo <= num <= hi):
        raise _invalid(path)
    return num


def _check_url(value: object, path: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_URL_CHARS
        or _CONTROL_RE.search(value)
        or any(ch.isspace() for ch in value)
    ):
        raise _invalid(path)
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise _invalid(path)
    return value


def _parse_headers(raw: object) -> Mapping[str, str]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, dict) or len(raw) > MAX_HEADERS:
        raise _invalid("headers")
    out: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise _invalid("headers")
        if _CONTROL_RE.search(key) or _CONTROL_RE.search(value):
            raise _invalid("headers")
        canonical = ALLOWED_HEADERS.get(key.lower())
        if canonical is None or len(value) > MAX_HEADER_VALUE_CHARS:
            raise _invalid("headers")
        out[canonical] = value
    return MappingProxyType(out)


def _parse_variants(raw: object) -> tuple[StreamVariant, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_VARIANTS:
        raise _invalid("variants")
    items: list[StreamVariant] = []
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid("variants")
        items.append(
            StreamVariant(
                url=_check_url(item.get("url"), "variants.url"),
                bandwidth=_opt_int(item, "bandwidth", 0, 10**9, "variants.bandwidth"),
                width=_opt_int(item, "width", 1, 16384, "variants.width"),
                height=_opt_int(item, "height", 1, 16384, "variants.height"),
                codecs=_opt_str(item, "codecs", 128, "variants.codecs"),
                frame_rate=_opt_float(item, "frame_rate", 0.1, 240.0, "variants.frame_rate"),
                audio_group=_opt_str(item, "audio_group", 128, "variants.audio_group"),
                name=_opt_str(item, "name", 128, "variants.name"),
            )
        )
    return tuple(items)


def _parse_audio(raw: object) -> tuple[AudioRendition, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_AUDIO_RENDITIONS:
        raise _invalid("audio_renditions")
    items: list[AudioRendition] = []
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid("audio_renditions")
        raw_url = item.get("url")
        url = None if raw_url is None else _check_url(raw_url, "audio_renditions.url")
        items.append(
            AudioRendition(
                group_id=_req_str(item, "group_id", 128, "audio_renditions.group_id"),
                name=_req_str(item, "name", 128, "audio_renditions.name"),
                language=_opt_str(item, "language", 32, "audio_renditions.language"),
                url=url,
                default=_opt_bool(item, "default", "audio_renditions.default"),
                autoselect=_opt_bool(item, "autoselect", "audio_renditions.autoselect"),
                channels=_opt_str(item, "channels", 32, "audio_renditions.channels"),
                active=_opt_bool(item, "active", "audio_renditions.active"),
            )
        )
    if sum(r.active for r in items) > 1:
        raise _invalid("audio_renditions.active")
    return tuple(items)


def _parse_subtitles(raw: object) -> tuple[CapturedSubtitle, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_SUBTITLES:
        raise _invalid("subtitles")
    items: list[CapturedSubtitle] = []
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid("subtitles")
        fmt = item.get("format", "vtt")
        if not isinstance(fmt, str) or fmt not in SUBTITLE_FORMATS:
            raise _invalid("subtitles.format")
        items.append(
            CapturedSubtitle(
                url=_check_url(item.get("url"), "subtitles.url"),
                label=_req_str(item, "label", 128, "subtitles.label").strip() or "Subtitles",
                language=_opt_str(item, "language", 32, "subtitles.language"),
                format=fmt,
                default=_opt_bool(item, "default", "subtitles.default"),
                active=_opt_bool(item, "active", "subtitles.active"),
            )
        )
    if sum(s.active for s in items) > 1:
        raise _invalid("subtitles.active")
    return tuple(items)


def _parse_metadata(raw: object) -> StreamMetadata:
    if not isinstance(raw, dict):
        raise _invalid("metadata")
    title = raw.get("title")
    if not isinstance(title, str) or len(title) > 300 or _CONTROL_RE.search(title):
        raise _invalid("metadata.title")
    return StreamMetadata(
        title=title.strip(),
        season=_opt_int(raw, "season", 1, 999, "metadata.season"),
        episode=_opt_int(raw, "episode", 1, 9999, "metadata.episode"),
        episode_title=_opt_str(raw, "episode_title", 300, "metadata.episode_title"),
        audio_label=_opt_str(raw, "audio_label", 32, "metadata.audio_label"),
        duration_s=_opt_float(raw, "duration_s", 0.0, 86400.0, "metadata.duration_s"),
    )


def _parse_episodes(raw: object) -> tuple[CapturedEpisode, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_EPISODES:
        raise _invalid("episodes")
    items: list[CapturedEpisode] = []
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid("episodes")
        raw_url = item.get("url")
        url = None if raw_url is None else _check_url(raw_url, "episodes.url")
        label = _req_str(item, "label", 128, "episodes.label").strip()
        if not label:
            raise _invalid("episodes.label")
        items.append(
            CapturedEpisode(
                number=_opt_int(item, "number", 0, 9999, "episodes.number"),
                label=label,
                title=_opt_str(item, "title", 300, "episodes.title"),
                url=url,
                current=_opt_bool(item, "current", "episodes.current"),
                opened=_opt_bool(item, "opened", "episodes.opened"),
            )
        )
    return tuple(items)


def _parse_image(
    raw: object,
    *,
    role: str,
    max_bytes: int,
    min_px: int,
    max_px: int,
    allow_source: bool,
) -> CapturedImage | None:
    """Validate an optional poster or favicon at the trust boundary (design 10.7).

    Any failure drops only the image (logged at DEBUG with reason and source, never URL or bytes).
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        log.debug("dropped webstream %s (source=none, reason=not_object)", role)
        return None
    source: str | None = None
    if allow_source:
        raw_src = raw.get("source")
        if raw_src is not None:
            if not isinstance(raw_src, str) or raw_src not in POSTER_SOURCES:
                log.debug("dropped webstream %s (source=unknown, reason=bad_source)", role)
                return None
            source = raw_src
    ctype = raw.get("type")
    if not isinstance(ctype, str) or ctype not in IMAGE_TYPES:
        log.debug("dropped webstream %s (source=%s, reason=bad_type)", role, source or "none")
        return None
    encoded = raw.get("data")
    if not isinstance(encoded, str) or not encoded or len(encoded) > (max_bytes * 4) // 3 + 8:
        log.debug("dropped webstream %s (source=%s, reason=bad_size)", role, source or "none")
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        log.debug("dropped webstream %s (source=%s, reason=bad_base64)", role, source or "none")
        return None
    if not data or len(data) > max_bytes:
        log.debug("dropped webstream %s (source=%s, reason=too_large)", role, source or "none")
        return None
    dims = parse_image_dimensions(ctype, data)
    if dims is None:
        log.debug("dropped webstream %s (source=%s, reason=bad_magic)", role, source or "none")
        return None
    width, height = dims
    if not (min_px <= width <= max_px and min_px <= height <= max_px):
        log.debug("dropped webstream %s (source=%s, reason=bad_dimensions)", role, source or "none")
        return None
    return CapturedImage(content_type=ctype, data=data, width=width, height=height, source=source)


def parse_stream_message(msg: Mapping[str, object]) -> tuple[str, CapturedStream]:
    """Validate one ``stream`` message from the paired extension.

    Returns ``(request_id, CapturedStream)``. Raises ``WebStreamProtectedError`` when DRM is
    flagged (lesson L9) and ``WebStreamMessageInvalidError`` on any schema violation.
    """
    req_id = _req_str(msg, "id", 64, "id")
    drm = msg.get("drm", False)
    if type(drm) is not bool:
        raise _invalid("drm")
    if drm:
        raise WebStreamProtectedError("DRM stream refused")
    tab_id = _req_int(msg, "tab_id", 0, 2**31 - 1, "tab_id")
    page_url = _check_url(msg.get("page_url"), "page_url")
    domain = _req_str(msg, "domain", 253, "domain").lower()
    expected_host = (urlsplit(page_url).hostname or "").lower()
    if domain != expected_host:
        raise _invalid("domain")
    raw_kind = msg.get("kind")
    if not isinstance(raw_kind, str) or raw_kind not in StreamKind._value2member_map_:
        raise _invalid("kind")
    kind = StreamKind(raw_kind)
    master_url = _check_url(msg.get("master_url"), "master_url")
    headers = _parse_headers(msg.get("headers"))
    variants = _parse_variants(msg.get("variants"))
    audio_renditions = _parse_audio(msg.get("audio_renditions"))
    subtitles = _parse_subtitles(msg.get("subtitles"))
    server_label = _opt_str(msg, "server_label", 64, "server_label")
    metadata = _parse_metadata(msg.get("metadata"))
    episodes = _parse_episodes(msg.get("episodes"))
    poster = _parse_image(
        msg.get("poster"),
        role="poster",
        max_bytes=MAX_POSTER_BYTES,
        min_px=POSTER_MIN_PX,
        max_px=POSTER_MAX_PX,
        allow_source=True,
    )
    favicon = _parse_image(
        msg.get("favicon"),
        role="favicon",
        max_bytes=MAX_FAVICON_BYTES,
        min_px=FAVICON_MIN_PX,
        max_px=FAVICON_MAX_PX,
        allow_source=False,
    )
    return req_id, CapturedStream(
        tab_id=tab_id,
        page_url=page_url,
        domain=domain,
        kind=kind,
        master_url=master_url,
        headers=headers,
        variants=variants,
        audio_renditions=audio_renditions,
        subtitles=subtitles,
        server_label=server_label,
        metadata=metadata,
        episodes=episodes,
        poster=poster,
        favicon=favicon,
    )
