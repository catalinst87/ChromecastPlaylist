"""Loopback HTTP relay for captured web streams (FT2.5, lessons L4, L5, L6, L7).

Binds only to ``127.0.0.1`` on an ephemeral port and serves registered web-stream sessions to the
app's own ``ffprobe``/``ffmpeg`` (and subtitle loader) behind a per-session random token. Nothing
outside this computer can connect, and the relay is never an open proxy: every upstream URL comes
only from the session's own table (populated from the ``CapturedStream`` and playlists the relay
itself parsed and validated). Private/non-global upstreams are refused at URL validation, DNS
resolution and every redirect hop.

Design choices:

- **One picked master (L5):** for multi-variant HLS, the relay synthesises a single master
  playlist listing only the best video variant within the target device's :class:`CapabilityProfile`
  and the single chosen audio rendition (no subtitle groups, no competing variants). ``ffmpeg``
  opens one input and keeps video and audio in sync across seeks.
- **Honest suffixes & TS prefix stripping (L4, F4, F25):** rewritten playlists name segments
  ``.m4s`` (fMP4) or ``.ts`` (MPEG-TS), regardless of disguised upstream extensions such as
  ``.jpg`` or ``.png``. MPEG-TS segments are cut to the first sync run (``0x47`` every 188 bytes)
  so PNG-prefixed segments decode cleanly.
- **Verbatim subtitles (L6, F18, F19):** subtitle tracks pass through byte for byte without
  decoding, re-encoding or cue editing.
- **Pacing and one failure table (L7):** a per-host token bucket paces upstream fetches and slows
  adaptively on HTTP 429; 429/5xx/network errors retry with bounded exponential back-off; 403/410
  immediately mark the session expired without retrying.
"""

import asyncio
import contextlib
import enum
import hmac
import ipaddress
import logging
import math
import re
import secrets
import socket
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
from aiohttp import abc as aiohttp_abc
from aiohttp import web

from chromecastplaylist.core.devices import DEFAULT_PROFILE, CapabilityProfile, VideoLimit
from chromecastplaylist.core.errors import (
    WebStreamExpiredError,
    WebStreamMessageInvalidError,
    WebStreamProtectedError,
    WebStreamRelayError,
)
from chromecastplaylist.core.track_select import language_key
from chromecastplaylist.core.webstream import (
    ALLOWED_HEADERS,
    MAX_HEADER_VALUE_CHARS,
    MAX_HEADERS,
    MAX_URL_CHARS,
    RELAY_PATH_PREFIX,
    AudioRendition,
    CapturedStream,
    StreamKind,
    StreamVariant,
    is_relay_url,
)

__all__ = [
    "FailureAction",
    "LoopbackRelay",
    "RelayConfig",
    "RelayHostRewrite",
    "RelaySession",
    "TokenBucketPacer",
    "build_picked_master",
    "classify_upstream_error",
    "classify_upstream_status",
    "find_ts_sync",
    "has_drm_key",
    "is_public_ip",
    "is_relay_url",
    "learn_relay_rewrites",
    "parse_hls_master",
    "parse_retry_after",
    "pick_audio_rendition",
    "pick_variant",
    "rewrite_media_playlist",
    "rewrite_relay_url",
    "strip_ts_prefix",
    "validate_headers",
    "validate_upstream_url",
]

log = logging.getLogger(__name__)

RELAY_HOST: Final = "127.0.0.1"
MAX_PLAYLIST_BYTES: Final = 2 * 1024 * 1024
MAX_SEGMENT_BYTES: Final = 64 * 1024 * 1024
MAX_SUBTITLE_BYTES: Final = 16 * 1024 * 1024
MAX_KEY_BYTES: Final = 4096
MAX_FILE_BYTES: Final = 16 * 1024 * 1024 * 1024
MAX_SESSION_ENTRIES: Final = 20_000
MAX_REDIRECTS: Final = 5
STREAM_CHUNK_BYTES: Final = 64 * 1024

TS_PACKET_SIZE: Final = 188
TS_SYNC_BYTE: Final = 0x47
TS_SYNC_RUN: Final = 3
TS_STRICT_RUN: Final = 4
TS_PREFIX_BUFFER_BYTES: Final = 256 * 1024

_SHUTDOWN_TIMEOUT_S: Final = 1.0
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE: Final = re.compile(r"\s")
_RANGE_RE: Final = re.compile(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)")
_HLS_ATTR_RE: Final = re.compile(r'([A-Z0-9-]+)=("(?:[^"\\]|\\.)*"|[^,]*)')
_HLS_URI_ATTR_RE: Final = re.compile(r'(URI=")([^"]*)(")')
_PRIVATE_SUFFIXES: Final = (".localhost", ".local", ".internal", ".home.arpa")
_SAFE_FILE_SUFFIXES: Final = frozenset(
    {".mp4", ".m4v", ".mkv", ".webm", ".ts", ".mov", ".mp3", ".m4a", ".ogg", ".flac", ".wav"}
)
_FMP4_SEG_SUFFIXES: Final = frozenset({".m4s", ".mp4"})
_RAW_AUDIO_SEG_SUFFIXES: Final = frozenset({".aac", ".mp3", ".ac3", ".ec3"})
_SUBTITLE_CONTENT_TYPES: Final[Mapping[str, str]] = MappingProxyType(
    {
        ".vtt": "text/vtt; charset=utf-8",
        ".srt": "text/plain; charset=utf-8",
        ".ass": "text/plain; charset=utf-8",
    }
)
_FILE_CONTENT_TYPES: Final[Mapping[str, str]] = MappingProxyType(
    {
        ".mp4": "video/mp4",
        ".m4v": "video/mp4",
        ".mkv": "video/x-matroska",
        ".webm": "video/webm",
        ".ts": "video/mp2t",
        ".mov": "video/quicktime",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".ogg": "audio/ogg",
        ".flac": "audio/flac",
        ".wav": "audio/wav",
    }
)


class _PrivateUpstreamError(Exception):
    """Internal marker: an upstream URL or resolved address is private or forbidden."""


class _ResponseTooLargeError(Exception):
    """Internal marker: an upstream response exceeded its byte cap."""


class _UpstreamExpiredError(Exception):
    """Internal marker carrying the upstream HTTP status (403 or 410)."""

    def __init__(self, status: int) -> None:
        super().__init__(f"upstream expired (HTTP {status})")
        self.status = status


# ---- configuration & failure table ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RelayConfig:
    """Limits, timeouts and pacing for :class:`LoopbackRelay`."""

    connect_timeout_s: float = 10.0
    read_timeout_s: float = 20.0
    playlist_timeout_s: float = 30.0
    segment_timeout_s: float = 120.0
    max_retries: int = 3
    retry_base_s: float = 0.25
    retry_max_s: float = 4.0
    max_retry_after_s: float = 10.0
    pace_rate_per_s: float = 4.0
    pace_burst: float = 6.0
    pace_min_rate_per_s: float = 0.5
    max_playlist_bytes: int = MAX_PLAYLIST_BYTES
    max_segment_bytes: int = MAX_SEGMENT_BYTES
    max_subtitle_bytes: int = MAX_SUBTITLE_BYTES
    max_key_bytes: int = MAX_KEY_BYTES
    max_file_bytes: int = MAX_FILE_BYTES
    max_entries: int = MAX_SESSION_ENTRIES
    max_redirects: int = MAX_REDIRECTS
    # Tests only: production refuses private/loopback upstreams (SSRF defence).
    allow_private_upstreams: bool = False


class FailureAction(enum.StrEnum):
    """Single failure table action for an upstream status or transport error (L7)."""

    RETRY = "retry"  # 429, 5xx, timeout, connection error: bounded retry with back-off
    EXPIRED = "expired"  # 403, 410: signed URL expired, capture again (no retry)
    FAIL = "fail"  # other 4xx, SSRF, DRM, oversize: fail immediately


def classify_upstream_status(status: int) -> FailureAction:
    """Classify a non-2xx upstream HTTP status using the single failure table (L7)."""
    if status in (403, 410):
        return FailureAction.EXPIRED
    if status == 429 or 500 <= status <= 599:
        return FailureAction.RETRY
    return FailureAction.FAIL


def classify_upstream_error(exc: BaseException) -> FailureAction:
    """Classify an upstream exception using the single failure table (L7)."""
    if isinstance(exc, _UpstreamExpiredError):
        return FailureAction.EXPIRED
    if isinstance(
        exc,
        (
            _PrivateUpstreamError,
            _ResponseTooLargeError,
            WebStreamProtectedError,
            WebStreamMessageInvalidError,
            WebStreamRelayError,
        ),
    ):
        return FailureAction.FAIL
    if isinstance(exc, (TimeoutError, aiohttp.ClientError, OSError)):
        return FailureAction.RETRY
    return FailureAction.FAIL


def parse_retry_after(header: str | None, *, cap_s: float = 10.0) -> float | None:
    """Parse a numeric ``Retry-After`` header (seconds), clamped to ``[0, cap_s]``."""
    if not header:
        return None
    text = header.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return min(value, cap_s)


# ---- SSRF & header validation ---------------------------------------------------------------


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for a globally routable unicast address (refuses loopback, RFC1918, link-local,
    CGNAT, multicast, unspecified, reserved and private-embedded IPv6 forms)."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and not is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None and (
            not is_public_ip(ip.teredo[0]) or not is_public_ip(ip.teredo[1])
        ):
            return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse canonical IPv4/IPv6 as well as legacy integer/hex/octal IPv4 forms (``0x7f000001``)."""
    bare = host.strip("[]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(bare)
    except ValueError:
        pass
    try:
        packed = socket.inet_aton(bare)
    except OSError:
        return None
    return ipaddress.IPv4Address(packed)


def _check_upstream_url(url: str, *, allow_private: bool = False) -> str:
    """Internal URL check raising :class:`_PrivateUpstreamError` (maps to HTTP 403)."""
    if not url or len(url) > MAX_URL_CHARS or _CONTROL_RE.search(url) or _WHITESPACE_RE.search(url):
        raise _PrivateUpstreamError("invalid upstream URL")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise _PrivateUpstreamError("forbidden upstream scheme")
    if parts.username is not None or parts.password is not None:
        raise _PrivateUpstreamError("upstream URL must not contain credentials")
    host = parts.hostname
    if not host:
        raise _PrivateUpstreamError("upstream URL has no host")
    try:
        port = parts.port
    except ValueError:
        raise _PrivateUpstreamError("upstream URL has invalid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise _PrivateUpstreamError("upstream URL port out of range")
    if not allow_private:
        low = host.lower().rstrip(".")
        if not low or low == "localhost" or low.endswith(_PRIVATE_SUFFIXES):
            raise _PrivateUpstreamError("private upstream hostname refused")
        ip = _parse_ip_literal(low)
        if ip is not None and not is_public_ip(ip):
            raise _PrivateUpstreamError("private upstream IP refused")
    return url


def validate_upstream_url(url: str, *, allow_private: bool = False) -> str:
    """Validate an upstream URL for scheme, syntax and SSRF safety.

    Raises :class:`WebStreamRelayError` if the URL uses a forbidden scheme, embeds credentials or
    targets a private/non-global host when ``allow_private`` is False.
    """
    try:
        return _check_upstream_url(url, allow_private=allow_private)
    except _PrivateUpstreamError as exc:
        raise WebStreamRelayError(str(exc)) from None


def validate_headers(headers: Mapping[str, str]) -> Mapping[str, str]:
    """Check and canonicalise captured headers against ``ALLOWED_HEADERS`` (no CRLF injection)."""
    if len(headers) > MAX_HEADERS:
        raise WebStreamMessageInvalidError("relay.headers")
    clean: dict[str, str] = {}
    for key, value in headers.items():
        if _CONTROL_RE.search(key) or _CONTROL_RE.search(value):
            raise WebStreamMessageInvalidError("relay.headers")
        canonical = ALLOWED_HEADERS.get(key.lower())
        if canonical is None or len(value) > MAX_HEADER_VALUE_CHARS:
            raise WebStreamMessageInvalidError("relay.headers")
        clean[canonical] = value
    return MappingProxyType(clean)


class _SafeResolver(aiohttp_abc.AbstractResolver):
    """DNS resolver wrapper that blocks connections to private/non-global IPs (DNS rebinding)."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        inner: aiohttp_abc.AbstractResolver | None = None,
    ) -> None:
        self._allow_private = allow_private
        self._inner = inner or aiohttp.DefaultResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[aiohttp_abc.ResolveResult]:
        addrs = await self._inner.resolve(host, port, family)
        if not self._allow_private:
            if not addrs:
                raise _PrivateUpstreamError("upstream host resolved to no addresses")
            for entry in addrs:
                ip = _parse_ip_literal(entry["host"])
                if ip is None or not is_public_ip(ip):
                    raise _PrivateUpstreamError("upstream resolved to a private address")
        return addrs

    async def close(self) -> None:
        await self._inner.close()


# ---- relay-host rewrites (L4, F20) ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RelayHostRewrite:
    """Rewrite upstream URLs targeting ``source_host`` to ``relay_host`` (F20).

    When ``domain_param`` is set (e.g. ``"domain"``), the original host is appended as a query
    parameter if not already present (``https://<relay_host><path>?domain=<source_host>``).
    """

    source_host: str
    relay_host: str
    scheme: str | None = None
    domain_param: str | None = "domain"
    relay_port: int | None = None


def _format_netloc(host: str, port: int | None) -> str:
    bare = host.strip("[]")
    formatted = f"[{bare}]" if ":" in bare else bare
    return f"{formatted}:{port}" if port is not None else formatted


def rewrite_relay_url(url: str, rewrites: Sequence[RelayHostRewrite]) -> str:
    """Apply the first matching :class:`RelayHostRewrite` to ``url``, or return ``url`` as is."""
    if not rewrites:
        return url
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        return url
    for rule in rewrites:
        if host != rule.source_host.lower():
            continue
        scheme = rule.scheme or parts.scheme
        netloc = _format_netloc(rule.relay_host, rule.relay_port)
        query_items = parse_qsl(parts.query, keep_blank_values=True)
        if rule.domain_param and not any(k == rule.domain_param for k, _ in query_items):
            query_items.append((rule.domain_param, host))
        return urlunsplit((scheme, netloc, parts.path, urlencode(query_items), ""))
    return url


def learn_relay_rewrites(
    playlist_segment_urls: Sequence[str], observed_urls: Sequence[str]
) -> tuple[RelayHostRewrite, ...]:
    """Infer F20 relay-host rewrites by matching identical paths fetched from another host."""
    by_path: dict[str, list[str]] = {}
    for obs in observed_urls:
        p = urlsplit(obs).path
        if p:
            by_path.setdefault(p, []).append(obs)
    rules: dict[str, RelayHostRewrite] = {}
    for seg in playlist_segment_urls:
        seg_parts = urlsplit(seg)
        src_host = (seg_parts.hostname or "").lower()
        if not src_host or src_host in rules:
            continue
        for obs in by_path.get(seg_parts.path, ()):
            obs_parts = urlsplit(obs)
            obs_host = (obs_parts.hostname or "").lower()
            if not obs_host or obs_host == src_host:
                continue
            domain_param: str | None = None
            for key, val in parse_qsl(obs_parts.query, keep_blank_values=True):
                if val.lower() == src_host:
                    domain_param = key
                    break
            rules[src_host] = RelayHostRewrite(
                source_host=src_host,
                relay_host=obs_host,
                scheme=obs_parts.scheme or None,
                domain_param=domain_param,
                relay_port=obs_parts.port,
            )
            break
    return tuple(rules.values())


# ---- TS sync-byte prefix stripping (L4, F25) ------------------------------------------------


def find_ts_sync(data: bytes | bytearray | memoryview, *, min_run: int = TS_SYNC_RUN) -> int | None:
    """Return the first byte offset with ``min_run`` MPEG-TS ``0x47`` sync bytes spaced by 188."""
    if min_run < 1:
        raise ValueError("min_run must be at least 1")
    buf = data if isinstance(data, (bytes, bytearray)) else bytes(data)
    stride_span = (min_run - 1) * TS_PACKET_SIZE
    limit = len(buf) - stride_span
    if limit <= 0:
        return None
    pos = 0
    while pos < limit:
        idx = buf.find(TS_SYNC_BYTE, pos, limit)
        if idx < 0:
            return None
        if all(buf[idx + k * TS_PACKET_SIZE] == TS_SYNC_BYTE for k in range(1, min_run)):
            return idx
        pos = idx + 1
    return None


def strip_ts_prefix(data: bytes) -> bytes:
    """Cut any disguised prefix (such as a PNG header) before the first MPEG-TS sync run.

    Tries a 4-packet sync run first to avoid 3-byte coincidences inside large image prefixes, then
    falls back to a 3-packet run for very short segments. Returns ``data`` unchanged when no sync
    run is found (fail-safe for non-TS payloads).
    """
    offset = find_ts_sync(data, min_run=TS_STRICT_RUN)
    if offset is None:
        offset = find_ts_sync(data, min_run=TS_SYNC_RUN)
    if offset is None or offset == 0:
        return data
    return data[offset:]


# ---- HLS parsing, DRM guard, variant/audio picking, playlist rewriting ----------------------


def _parse_attr_list(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _HLS_ATTR_RE.finditer(raw):
        val = match.group(2).strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        attrs[match.group(1)] = val
    return attrs


def has_drm_key(playlist_text: str) -> bool:
    """True when an HLS playlist declares DRM encryption (``SAMPLE-AES`` or non-identity key)."""
    for raw_line in playlist_text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            continue
        attrs = _parse_attr_list(line.split(":", 1)[1])
        method = attrs.get("METHOD", "").upper()
        if method == "NONE":
            continue
        keyformat = attrs.get("KEYFORMAT", "").lower()
        if method.startswith("SAMPLE-AES"):
            return True
        if keyformat and keyformat != "identity":
            return True
    return False


def _hls_quote(value: str) -> str:
    """Quote an HLS attribute value safely (strips quotes and control characters)."""
    safe = _CONTROL_RE.sub("", value).replace('"', "").replace("\\", "")
    return f'"{safe}"'


def _parse_video_codec(codecs: str | None) -> tuple[str | None, int]:
    """Return ``(ffprobe_codec_name, bit_depth)`` parsed from an RFC 6381 ``CODECS`` string."""
    if not codecs:
        return None, 8
    for part in codecs.split(","):
        tag = part.strip().lower()
        if tag.startswith(("avc1.", "avc3.")):
            # avc1.PPCCLL: PP is hex profile_idc (0x6e = 110 = High 10).
            profile_hex = tag[5:7]
            depth = 10 if profile_hex == "6e" else 8
            return "h264", depth
        if tag.startswith(("hvc1.", "hev1.")):
            # hvc1.<profile>.*: profile 2 is Main 10.
            fields = tag.split(".")
            depth = 10 if len(fields) > 1 and fields[1] == "2" else 8
            return "hevc", depth
        if tag.startswith("vp09.") or tag == "vp9":
            fields = tag.split(".")
            depth = 10 if len(fields) > 3 and fields[3] in ("10", "12") else 8
            return "vp9", depth
        if tag.startswith("vp08.") or tag == "vp8":
            return "vp8", 8
        if tag.startswith("av01."):
            fields = tag.split(".")
            depth = 10 if len(fields) > 3 and fields[3] in ("10", "12") else 8
            return "av1", depth
    return None, 8


_AVC_PROFILES = {
    66: "baseline",
    77: "main",
    88: "extended",
    100: "high",
    110: "high 10",
    122: "high 4:2:2",
    244: "high 4:4:4 predictive",
}
"""H.264 ``profile_idc`` values and their ffprobe profile names (lower case)."""


def _parse_avc_profile_level(codecs: str | None) -> tuple[str | None, int | None]:
    """Return ``(ffprobe_profile_name, level_idc)`` of the first ``avc1.PPCCLL`` tag (else Nones).

    ``level_idc`` is level x 10, the unit ffprobe reports. Legacy decimal tags (``avc1.66.30``) and
    unknown profiles give ``None``: they cannot be judged.
    """
    for part in (codecs or "").split(","):
        tag = part.strip().lower()
        if not tag.startswith(("avc1.", "avc3.")):
            continue
        hexpart = tag[5:]
        if len(hexpart) != 6 or any(c not in "0123456789abcdef" for c in hexpart):
            return None, None
        profile_idc, constraints, level_idc = (int(hexpart[i : i + 2], 16) for i in (0, 2, 4))
        name = _AVC_PROFILES.get(profile_idc)
        if name == "baseline" and constraints & 0x40:
            name = "constrained baseline"
        return name, level_idc or None
    return None, None


def _fits_any_trusted_box(
    width: int | None, height: int | None, fps: float | None, profile: CapabilityProfile
) -> bool:
    if width is None or height is None:
        return True
    return any(limit.fits_trusted(width, height, fps) for limit in profile.video)


def _variant_fits_directly(variant: StreamVariant, profile: CapabilityProfile) -> bool:
    codec, bit_depth = _parse_video_codec(variant.codecs)
    if codec is None:
        return _fits_any_trusted_box(variant.width, variant.height, variant.frame_rate, profile)
    limit: VideoLimit | None = profile.video_limit(codec)
    if limit is None or not limit.evidence.direct_ok:
        return False
    if not limit.bit_depth_ok(bit_depth):
        return False
    if codec == "h264":
        avc_profile, level = _parse_avc_profile_level(variant.codecs)
        if avc_profile is not None and not limit.profile_ok(avc_profile):
            return False
        if not limit.level_ok(level, variant.height):
            return False
    if variant.width is None or variant.height is None:
        return True
    return limit.fits_trusted(variant.width, variant.height, variant.frame_rate)


def pick_variant(
    variants: Sequence[StreamVariant], profile: CapabilityProfile = DEFAULT_PROFILE
) -> StreamVariant | None:
    """Pick the single best HLS video variant within ``profile`` (L5).

    Preference order for video devices:
    1. Highest resolution/bandwidth variant whose codec, bit depth, H.264 profile and level (from
       ``CODECS``), size and fps fit a trusted tier of ``profile`` (can be remuxed without video
       transcoding; for example 720p or 1080p at level 4.1 over 1080p High 5.0 on Gen1).
    2. Highest resolution/bandwidth variant whose size and fps fit a trusted tier of ``profile``
       (avoids downscaling if transcoding is needed, e.g. 1080p HEVC over 4K HEVC on Gen1).
    3. Lowest excess resolution/bandwidth variant when every variant exceeds the device's cap.

    For audio-only devices, picks the lowest bandwidth/resolution variant to minimise waste.
    """
    if not variants:
        return None
    if not profile.supports_video:
        return min(
            variants,
            key=lambda v: (
                v.bandwidth if v.bandwidth is not None else 10**12,
                (v.width or 0) * (v.height or 0),
            ),
        )

    direct = [v for v in variants if _variant_fits_directly(v, profile)]
    if direct:
        return max(
            direct,
            key=lambda v: ((v.width or 0) * (v.height or 0), v.bandwidth or 0, v.frame_rate or 0.0),
        )

    boxed = [v for v in variants if _fits_any_trusted_box(v.width, v.height, v.frame_rate, profile)]
    if boxed:
        return max(
            boxed,
            key=lambda v: ((v.width or 0) * (v.height or 0), v.bandwidth or 0, v.frame_rate or 0.0),
        )

    return min(
        variants,
        key=lambda v: (
            (v.width or 10**6) * (v.height or 10**6),
            v.bandwidth if v.bandwidth is not None else 10**12,
        ),
    )


def pick_audio_rendition(
    variant: StreamVariant | None,
    renditions: Sequence[AudioRendition],
    *,
    preferred_languages: Sequence[str] = (),
    audio_name: str | None = None,
) -> AudioRendition | None:
    """Pick the single audio rendition matching ``variant.audio_group`` (L5).

    Order: the rendition the page's player plays (``active``; in another group, the candidate with
    its name, then its language, BF7.5), ``audio_name``, the preferred languages, DEFAULT,
    AUTOSELECT, the first.
    """
    if variant is None or not variant.audio_group or not renditions:
        return None
    candidates = [r for r in renditions if r.group_id == variant.audio_group]
    if not candidates:
        return None
    page = next((r for r in renditions if r.active), None)
    if page is not None:
        if page in candidates:
            return page
        for r in candidates:
            if r.name.strip().lower() == page.name.strip().lower():
                return r
        page_key = language_key(page.language)
        for r in candidates:
            if page_key is not None and language_key(r.language) == page_key:
                return r
    if audio_name:
        target = audio_name.strip().lower()
        for r in candidates:
            if r.name.strip().lower() == target:
                return r
    pref_keys: list[str] = []
    for lang in preferred_languages:
        key = language_key(lang)
        if key is not None and key not in pref_keys:
            pref_keys.append(key)
    for key in pref_keys:
        matches = [r for r in candidates if language_key(r.language) == key]
        if matches:
            return sorted(matches, key=lambda r: (not r.default, not r.autoselect))[0]
    for r in candidates:
        if r.default:
            return r
    for r in candidates:
        if r.autoselect:
            return r
    return candidates[0]


def build_picked_master(
    variant: StreamVariant,
    variant_relay_url: str,
    *,
    audio: AudioRendition | None = None,
    audio_relay_url: str | None = None,
) -> str:
    """Synthesise a clean single-variant, single-audio HLS master playlist (L5)."""
    lines = ["#EXTM3U", "#EXT-X-VERSION:7"]
    audio_group: str | None = None
    if audio is not None:
        audio_group = "audio"
        media_parts = [
            "TYPE=AUDIO",
            f"GROUP-ID={_hls_quote(audio_group)}",
            f"NAME={_hls_quote(audio.name)}",
        ]
        if audio.language:
            media_parts.append(f"LANGUAGE={_hls_quote(audio.language)}")
        media_parts.append("DEFAULT=YES")
        media_parts.append("AUTOSELECT=YES")
        if audio.channels:
            media_parts.append(f"CHANNELS={_hls_quote(audio.channels)}")
        if audio_relay_url is not None:
            media_parts.append(f"URI={_hls_quote(audio_relay_url)}")
        lines.append("#EXT-X-MEDIA:" + ",".join(media_parts))

    inf_parts = [f"BANDWIDTH={variant.bandwidth if variant.bandwidth is not None else 1_000_000}"]
    if variant.width is not None and variant.height is not None:
        inf_parts.append(f"RESOLUTION={variant.width}x{variant.height}")
    if variant.frame_rate is not None and math.isfinite(variant.frame_rate):
        inf_parts.append(f"FRAME-RATE={variant.frame_rate:.3f}")
    if variant.codecs:
        inf_parts.append(f"CODECS={_hls_quote(variant.codecs)}")
    if audio_group is not None:
        inf_parts.append(f"AUDIO={_hls_quote(audio_group)}")
    lines.append("#EXT-X-STREAM-INF:" + ",".join(inf_parts))
    lines.append(variant_relay_url)
    return "\n".join(lines) + "\n"


def parse_hls_master(
    text: str, base_url: str
) -> tuple[tuple[StreamVariant, ...], tuple[AudioRendition, ...]]:
    """Parse variants and audio renditions from an HLS master playlist."""
    if has_drm_key(text):
        raise WebStreamProtectedError("DRM stream refused")
    variants: list[StreamVariant] = []
    renditions: list[AudioRendition] = []
    pending: dict[str, str] | None = None
    for raw_line in text.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_attr_list(line.split(":", 1)[1])
            is_audio = attrs.get("TYPE", "").upper() == "AUDIO"
            if is_audio and attrs.get("GROUP-ID") and attrs.get("NAME"):
                raw_uri = attrs.get("URI")
                url = urljoin(base_url, raw_uri) if raw_uri else None
                renditions.append(
                    AudioRendition(
                        group_id=attrs["GROUP-ID"],
                        name=attrs["NAME"],
                        language=attrs.get("LANGUAGE") or None,
                        url=url,
                        default=attrs.get("DEFAULT", "").upper() == "YES",
                        autoselect=attrs.get("AUTOSELECT", "").upper() == "YES",
                        channels=attrs.get("CHANNELS") or None,
                    )
                )
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = _parse_attr_list(line.split(":", 1)[1])
            continue
        if line.startswith("#"):
            continue
        if pending is not None:
            resolved = urljoin(base_url, line)
            width: int | None = None
            height: int | None = None
            res = pending.get("RESOLUTION", "")
            if "x" in res.lower():
                w_s, _, h_s = res.lower().partition("x")
                if w_s.isdigit() and h_s.isdigit():
                    width, height = int(w_s), int(h_s)
            bw_raw = pending.get("BANDWIDTH", "")
            bw = int(bw_raw) if bw_raw.isdigit() else None
            fps: float | None = None
            fps_raw = pending.get("FRAME-RATE", "")
            if fps_raw:
                with contextlib.suppress(ValueError):
                    parsed_fps = float(fps_raw)
                    if math.isfinite(parsed_fps) and parsed_fps > 0:
                        fps = parsed_fps
            variants.append(
                StreamVariant(
                    url=resolved,
                    bandwidth=bw,
                    width=width,
                    height=height,
                    codecs=pending.get("CODECS") or None,
                    frame_rate=fps,
                    audio_group=pending.get("AUDIO") or None,
                    name=pending.get("NAME") or None,
                )
            )
            pending = None
    return tuple(variants), tuple(renditions)


class _EntryKind(enum.StrEnum):
    PLAYLIST = "playlist"
    INIT = "init"
    KEY = "key"
    SEGMENT_TS = "segment_ts"
    SEGMENT_FMP4 = "segment_fmp4"
    SEGMENT_RAW = "segment_raw"
    FILE = "file"
    SUBTITLE = "subtitle"


def _url_suffix(url: str) -> str:
    path = urlsplit(url).path
    dot = path.rfind(".")
    slash = path.rfind("/")
    if dot <= slash:
        return ""
    return path[dot:].lower()


def _segment_kind_and_suffix(url: str, *, has_map: bool) -> tuple[_EntryKind, str]:
    """Choose honest suffix and entry kind for an HLS media segment (F4, F25)."""
    if has_map:
        return _EntryKind.SEGMENT_FMP4, ".m4s"
    ext = _url_suffix(url)
    if ext in _FMP4_SEG_SUFFIXES:
        return _EntryKind.SEGMENT_FMP4, ext
    if ext in _RAW_AUDIO_SEG_SUFFIXES:
        return _EntryKind.SEGMENT_RAW, ext
    return _EntryKind.SEGMENT_TS, ".ts"


def _file_suffix(url: str) -> str:
    ext = _url_suffix(url)
    return ext if ext in _SAFE_FILE_SUFFIXES else ".mp4"


def rewrite_media_playlist(
    text: str,
    base_url: str,
    register: Callable[[str, _EntryKind, str], str],
) -> str:
    """Rewrite an HLS media playlist so every URI points through the relay with an honest suffix.

    Raises :class:`WebStreamProtectedError` if DRM tags appear in the playlist.
    """
    cleaned = text.lstrip("\ufeff")
    if has_drm_key(cleaned):
        raise WebStreamProtectedError("DRM stream refused")
    raw_lines = cleaned.splitlines()
    has_map = any(line.strip().startswith("#EXT-X-MAP:") for line in raw_lines)
    out: list[str] = []
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            out.append("")
            continue
        if line.startswith("#EXT-X-I-FRAME-STREAM-INF:"):
            continue
        if line.startswith("#EXT-X-MAP:"):

            def _rewrite_init(match: re.Match[str]) -> str:
                rel = register(urljoin(base_url, match.group(2)), _EntryKind.INIT, ".mp4")
                return f"{match.group(1)}{rel}{match.group(3)}"

            out.append(_HLS_URI_ATTR_RE.sub(_rewrite_init, line))
            continue
        if line.startswith("#EXT-X-KEY:"):

            def _rewrite_key(match: re.Match[str]) -> str:
                rel = register(urljoin(base_url, match.group(2)), _EntryKind.KEY, ".key")
                return f"{match.group(1)}{rel}{match.group(3)}"

            out.append(_HLS_URI_ATTR_RE.sub(_rewrite_key, line))
            continue
        if line.startswith(("#EXT-X-PART:", "#EXT-X-PRELOAD-HINT:")):

            def _rewrite_part(match: re.Match[str]) -> str:
                resolved = urljoin(base_url, match.group(2))
                kind, suffix = _segment_kind_and_suffix(resolved, has_map=has_map)
                return f"{match.group(1)}{register(resolved, kind, suffix)}{match.group(3)}"

            out.append(_HLS_URI_ATTR_RE.sub(_rewrite_part, line))
            continue
        if line.startswith("#"):
            out.append(line)
            continue
        resolved = urljoin(base_url, line)
        kind, suffix = _segment_kind_and_suffix(resolved, has_map=has_map)
        out.append(register(resolved, kind, suffix))
    return "\n".join(out) + "\n"


# ---- token-bucket pacer (L7) ----------------------------------------------------------------


class _HostBucket:
    __slots__ = ("blocked_until", "burst", "max_rate", "min_rate", "rate", "tokens", "updated_at")

    def __init__(self, rate: float, burst: float, min_rate: float, now: float) -> None:
        self.rate = rate
        self.max_rate = rate
        self.min_rate = min(min_rate, rate)
        self.burst = burst
        self.tokens = burst
        self.updated_at = now
        self.blocked_until = 0.0

    def reserve(self, now: float) -> float:
        """Reserve one token; return seconds to wait before issuing the upstream request."""
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        self.updated_at = now
        self.tokens -= 1.0
        wait_token = 0.0 if self.tokens >= 0.0 else (-self.tokens) / self.rate
        wait_block = max(0.0, self.blocked_until - now)
        return max(wait_token, wait_block)

    def on_rate_limited(self, now: float, retry_after_s: float | None) -> None:
        """Halve the refill rate (down to ``min_rate``) and pause until ``retry_after_s``."""
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        self.rate = max(self.min_rate, self.rate * 0.5)
        self.tokens = min(self.tokens, 0.0)
        self.updated_at = now
        if retry_after_s is not None and retry_after_s > 0:
            self.blocked_until = max(self.blocked_until, now + retry_after_s)

    def on_success(self) -> None:
        """Gradually recover the refill rate after successful responses."""
        if self.rate < self.max_rate:
            self.rate = min(self.max_rate, self.rate * 1.1)


class TokenBucketPacer:
    """Per-host token bucket with adaptive slowdown on HTTP 429 (L7)."""

    def __init__(
        self,
        *,
        rate_per_s: float = 4.0,
        burst: float = 6.0,
        min_rate_per_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if rate_per_s <= 0 or burst <= 0 or min_rate_per_s <= 0:
            raise ValueError("pacer rates and burst must be positive")
        self._rate = rate_per_s
        self._burst = burst
        self._min_rate = min(min_rate_per_s, rate_per_s)
        self._clock = clock
        self._sleep = sleeper
        self._buckets: dict[str, _HostBucket] = {}

    def _bucket(self, host: str) -> _HostBucket:
        key = host.lower()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _HostBucket(self._rate, self._burst, self._min_rate, self._clock())
            self._buckets[key] = bucket
        return bucket

    async def acquire(self, host: str) -> float:
        """Wait for the next paced slot for ``host``; return seconds waited."""
        wait = self._bucket(host).reserve(self._clock())
        if wait > 0:
            await self._sleep(wait)
        return wait

    def note_rate_limited(self, host: str, retry_after_s: float | None = None) -> None:
        self._bucket(host).on_rate_limited(self._clock(), retry_after_s)

    def note_success(self, host: str) -> None:
        self._bucket(host).on_success()

    def current_rate(self, host: str) -> float:
        """Current refill rate (req/s) for ``host`` (diagnostics and tests)."""
        return self._bucket(host).rate


# ---- relay session & entries ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _UpstreamEntry:
    entry_id: int
    url: str = field(repr=False)
    kind: _EntryKind
    suffix: str


class _SessionState:
    """Mutable session state owned by :class:`LoopbackRelay` on the actor loop."""

    def __init__(
        self,
        *,
        token: str,
        stream: CapturedStream,
        headers: Mapping[str, str],
        profile: CapabilityProfile,
        audio_languages: tuple[str, ...],
        audio_name: str | None,
        host_rewrites: tuple[RelayHostRewrite, ...],
        allow_private: bool,
        max_entries: int,
        on_expired: Callable[[str, int], None] | None,
    ) -> None:
        self.token = token
        self.stream = stream
        self.headers = headers
        self.profile = profile
        self.audio_languages = audio_languages
        self.audio_name = audio_name
        self.host_rewrites = host_rewrites
        self.allow_private = allow_private
        self.max_entries = max_entries
        self.on_expired = on_expired
        self.picked_variant: StreamVariant | None = None
        self.picked_audio: AudioRendition | None = None
        self.master_body: str | None = None
        self.root_entry: _UpstreamEntry | None = None
        self.subtitle_entries: list[_UpstreamEntry] = []
        self.entries: dict[int, _UpstreamEntry] = {}
        self._url_to_id: dict[tuple[str, _EntryKind], int] = {}
        self._next_id = 1
        self.revoked = False
        self.expired = False
        self.expired_status: int | None = None
        self.last_error: str | None = None

    def register_url(
        self, raw_url: str, kind: _EntryKind, suffix: str, *, strict_marker: bool = False
    ) -> _UpstreamEntry:
        rewritten = rewrite_relay_url(raw_url, self.host_rewrites)
        if strict_marker:
            validated = _check_upstream_url(rewritten, allow_private=self.allow_private)
        else:
            validated = validate_upstream_url(rewritten, allow_private=self.allow_private)
        key = (validated, kind)
        existing_id = self._url_to_id.get(key)
        if existing_id is not None:
            return self.entries[existing_id]
        if len(self.entries) >= self.max_entries:
            raise WebStreamRelayError("session entry table is full")
        entry_id = self._next_id
        self._next_id += 1
        entry = _UpstreamEntry(entry_id=entry_id, url=validated, kind=kind, suffix=suffix)
        self.entries[entry_id] = entry
        self._url_to_id[key] = entry_id
        return entry

    def entry_relay_path(self, entry: _UpstreamEntry) -> str:
        return f"{RELAY_PATH_PREFIX}u/{entry.entry_id}{entry.suffix}?token={self.token}"

    def mark_expired(self, status: int) -> None:
        first = not self.expired
        self.expired = True
        self.expired_status = status
        self.last_error = WebStreamExpiredError.code
        if first:
            log.warning("webstream relay session expired (upstream HTTP %d)", status)
            if self.on_expired is not None:
                try:
                    self.on_expired(self.token, status)
                except Exception:
                    log.exception("relay on_expired callback failed")


@dataclass(frozen=True, slots=True)
class RelaySession:
    """Handle for one registered stream session on :class:`LoopbackRelay`."""

    token: str = field(repr=False)
    media_url: str = field(repr=False)
    subtitle_urls: tuple[str, ...] = field(repr=False)
    _state: _SessionState = field(repr=False)

    @property
    def picked_variant(self) -> StreamVariant | None:
        return self._state.picked_variant

    @property
    def picked_audio(self) -> AudioRendition | None:
        return self._state.picked_audio

    @property
    def expired(self) -> bool:
        return self._state.expired

    @property
    def expired_status(self) -> int | None:
        return self._state.expired_status

    @property
    def last_error(self) -> str | None:
        return self._state.last_error


# ---- loopback relay HTTP server -------------------------------------------------------------


def _peer_is_loopback(request: web.BaseRequest) -> bool:
    peer = request.remote or ""
    return peer == RELAY_HOST


class LoopbackRelay:
    """Loopback-only HTTP relay (``127.0.0.1``) for the app's ``ffprobe``/``ffmpeg`` (FT2.5)."""

    def __init__(
        self,
        config: RelayConfig | None = None,
        *,
        pacer: TokenBucketPacer | None = None,
        resolver: aiohttp_abc.AbstractResolver | None = None,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._config = config or RelayConfig()
        self._sleeper = sleeper
        self._pacer = pacer or TokenBucketPacer(
            rate_per_s=self._config.pace_rate_per_s,
            burst=self._config.pace_burst,
            min_rate_per_s=self._config.pace_min_rate_per_s,
            sleeper=sleeper,
        )
        self._custom_resolver = resolver
        self._sessions: dict[str, _SessionState] = {}
        self._inflight: dict[int, web.BaseRequest] = {}
        self._runner: web.AppRunner | None = None
        self._client: aiohttp.ClientSession | None = None
        self._port: int | None = None

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def running(self) -> bool:
        return self._runner is not None and self._port is not None

    @property
    def pacer(self) -> TokenBucketPacer:
        return self._pacer

    async def start(self) -> int:
        """Bind ``127.0.0.1:0`` and open the upstream client session. Returns the bound port."""
        if self._runner is not None and self._port is not None:
            return self._port
        app = web.Application()
        app.router.add_route("GET", f"{RELAY_PATH_PREFIX}master.m3u8", self._handle_master)
        app.router.add_route("HEAD", f"{RELAY_PATH_PREFIX}master.m3u8", self._handle_master)
        app.router.add_route("GET", f"{RELAY_PATH_PREFIX}media{{suffix:.*}}", self._handle_file)
        app.router.add_route("HEAD", f"{RELAY_PATH_PREFIX}media{{suffix:.*}}", self._handle_file)
        app.router.add_route(
            "GET", f"{RELAY_PATH_PREFIX}u/{{entry_id:[0-9]+}}{{suffix:.*}}", self._handle_entry
        )
        app.router.add_route(
            "HEAD", f"{RELAY_PATH_PREFIX}u/{{entry_id:[0-9]+}}{{suffix:.*}}", self._handle_entry
        )

        connector = aiohttp.TCPConnector(
            resolver=_SafeResolver(
                allow_private=self._config.allow_private_upstreams,
                inner=self._custom_resolver,
            ),
            ttl_dns_cache=0,
            limit=16,
            limit_per_host=8,
        )
        client = aiohttp.ClientSession(
            connector=connector,
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=True,
        )
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=_SHUTDOWN_TIMEOUT_S)
        try:
            sock.bind((RELAY_HOST, 0))
            sock.listen(128)
            port = int(sock.getsockname()[1])
            await runner.setup()
            site = web.SockSite(runner, sock)
            await site.start()
        except BaseException:
            sock.close()
            await client.close()
            await runner.cleanup()
            raise
        self._client = client
        self._runner = runner
        self._port = port
        log.info("loopback relay listening on %s:%d", RELAY_HOST, port)
        return port

    async def stop(self) -> None:
        """Revoke all sessions, abort active streams and shut down the listener. Idempotent."""
        self.clear()
        for req in list(self._inflight.values()):
            if req.transport is not None:
                req.transport.close()
        self._inflight.clear()
        client, self._client = self._client, None
        runner, self._runner = self._runner, None
        self._port = None
        if client is not None:
            await client.close()
        if runner is not None:
            await runner.cleanup()

    def register(
        self,
        stream: CapturedStream,
        *,
        profile: CapabilityProfile = DEFAULT_PROFILE,
        audio_languages: Sequence[str] = (),
        audio_name: str | None = None,
        host_rewrites: Sequence[RelayHostRewrite] = (),
        on_expired: Callable[[str, int], None] | None = None,
    ) -> RelaySession:
        """Register ``stream`` under a fresh random token and return its :class:`RelaySession`."""
        if not self.running or self._port is None:
            raise WebStreamRelayError("loopback relay is not running")
        clean_headers = validate_headers(stream.headers)
        for rule in host_rewrites:
            validate_upstream_url(
                f"{rule.scheme or 'https'}://{_format_netloc(rule.relay_host, rule.relay_port)}/",
                allow_private=self._config.allow_private_upstreams,
            )
        token = secrets.token_urlsafe(24)
        state = _SessionState(
            token=token,
            stream=stream,
            headers=clean_headers,
            profile=profile,
            audio_languages=tuple(audio_languages),
            audio_name=audio_name,
            host_rewrites=tuple(host_rewrites),
            allow_private=self._config.allow_private_upstreams,
            max_entries=self._config.max_entries,
            on_expired=on_expired,
        )

        # Always validate master_url even when a pre-parsed variant will be fetched directly.
        validate_upstream_url(
            rewrite_relay_url(stream.master_url, state.host_rewrites),
            allow_private=state.allow_private,
        )

        origin = f"http://{RELAY_HOST}:{self._port}"
        if stream.kind is StreamKind.HLS:
            variant = pick_variant(stream.variants, profile)
            if variant is not None:
                audio = pick_audio_rendition(
                    variant,
                    stream.audio_renditions,
                    preferred_languages=audio_languages,
                    audio_name=audio_name,
                )
                state.picked_variant = variant
                state.picked_audio = audio
                v_entry = state.register_url(variant.url, _EntryKind.PLAYLIST, ".m3u8")
                audio_path: str | None = None
                if audio is not None and audio.url is not None:
                    a_entry = state.register_url(audio.url, _EntryKind.PLAYLIST, ".m3u8")
                    audio_path = state.entry_relay_path(a_entry)
                state.master_body = build_picked_master(
                    variant,
                    state.entry_relay_path(v_entry),
                    audio=audio,
                    audio_relay_url=audio_path,
                )
            else:
                # No pre-parsed variants: master_url will be fetched and picked on first request.
                state.root_entry = state.register_url(
                    stream.master_url, _EntryKind.PLAYLIST, ".m3u8"
                )
            media_url = f"{origin}{RELAY_PATH_PREFIX}master.m3u8?token={token}"
        elif stream.kind is StreamKind.HLS_MEDIA:
            state.root_entry = state.register_url(stream.master_url, _EntryKind.PLAYLIST, ".m3u8")
            media_url = f"{origin}{RELAY_PATH_PREFIX}master.m3u8?token={token}"
        else:
            suffix = _file_suffix(stream.master_url)
            state.root_entry = state.register_url(stream.master_url, _EntryKind.FILE, suffix)
            media_url = f"{origin}{RELAY_PATH_PREFIX}media{suffix}?token={token}"

        sub_urls: list[str] = []
        for sub in stream.subtitles:
            suffix = f".{sub.format}" if sub.format in ("vtt", "srt", "ass") else ".vtt"
            sub_entry = state.register_url(sub.url, _EntryKind.SUBTITLE, suffix)
            state.subtitle_entries.append(sub_entry)
            sub_urls.append(f"{origin}{state.entry_relay_path(sub_entry)}")

        self._sessions[token] = state
        dim = (
            f"{state.picked_variant.width}x{state.picked_variant.height}"
            if state.picked_variant and state.picked_variant.width and state.picked_variant.height
            else "auto"
        )
        picked = state.picked_audio
        log.info(
            "relay session registered (kind=%s, variant=%s, audio=%s%s, subtitles=%d)",
            stream.kind.value,
            dim,
            (picked.language or picked.name) if picked is not None else "none",
            " (page choice)" if picked is not None and picked.active else "",
            len(sub_urls),
        )
        return RelaySession(
            token=token,
            media_url=media_url,
            subtitle_urls=tuple(sub_urls),
            _state=state,
        )

    def revoke(self, token: str) -> None:
        state = self._sessions.pop(token, None)
        if state is not None:
            state.revoked = True

    def clear(self) -> None:
        for state in self._sessions.values():
            state.revoked = True
        self._sessions.clear()

    async def fetch_subtitle(self, token: str, index: int) -> bytes:
        """Fetch a registered subtitle track byte for byte (L6).

        Raises :class:`WebStreamExpiredError` on upstream 403/410 and :class:`WebStreamRelayError`
        on any other failure.
        """
        state = self._lookup_session(token)
        if state is None or not (0 <= index < len(state.subtitle_entries)):
            raise WebStreamRelayError("unknown relay subtitle track")
        entry = state.subtitle_entries[index]
        try:
            body, _ = await self._fetch_buffered(
                state,
                entry.url,
                max_bytes=self._config.max_subtitle_bytes,
                total_timeout_s=self._config.playlist_timeout_s,
            )
            return body
        except _UpstreamExpiredError as exc:
            raise WebStreamExpiredError(str(exc)) from None
        except (_PrivateUpstreamError, _ResponseTooLargeError) as exc:
            raise WebStreamRelayError(str(exc)) from None

    # ---- request authentication & routing ---------------------------------------------------

    def _lookup_session(self, token: str | None) -> _SessionState | None:
        if not token:
            return None
        matched: _SessionState | None = None
        for key, state in self._sessions.items():
            if hmac.compare_digest(key, token):
                matched = state
        return None if matched is None or matched.revoked else matched

    def _authenticate(self, request: web.Request) -> _SessionState:
        if not _peer_is_loopback(request):
            raise web.HTTPForbidden()
        expected_host = f"{RELAY_HOST}:{self._port}"
        if request.host != expected_host:
            raise web.HTTPForbidden()
        state = self._lookup_session(request.query.get("token"))
        if state is None:
            raise web.HTTPForbidden()
        return state

    async def _handle_master(self, request: web.Request) -> web.StreamResponse:
        state = self._authenticate(request)
        if state.stream.kind is StreamKind.FILE:
            raise web.HTTPNotFound()
        if state.master_body is not None:
            body = state.master_body.encode("utf-8")
            return self._bytes_response(
                request, body, "application/vnd.apple.mpegurl; charset=utf-8"
            )
        if state.root_entry is None:
            raise web.HTTPNotFound()
        return await self._serve_playlist(
            request,
            state,
            state.root_entry,
            allow_master_pick=state.stream.kind is StreamKind.HLS,
        )

    async def _handle_file(self, request: web.Request) -> web.StreamResponse:
        state = self._authenticate(request)
        if state.stream.kind is not StreamKind.FILE or state.root_entry is None:
            raise web.HTTPNotFound()
        if request.match_info.get("suffix", "") != state.root_entry.suffix:
            raise web.HTTPNotFound()
        return await self._serve_file(request, state, state.root_entry)

    async def _handle_entry(self, request: web.Request) -> web.StreamResponse:
        state = self._authenticate(request)
        try:
            entry_id = int(request.match_info["entry_id"])
        except ValueError:
            raise web.HTTPNotFound() from None
        entry = state.entries.get(entry_id)
        if entry is None or request.match_info.get("suffix", "") != entry.suffix:
            raise web.HTTPNotFound()
        if entry.kind is _EntryKind.PLAYLIST:
            return await self._serve_playlist(request, state, entry, allow_master_pick=False)
        if entry.kind is _EntryKind.SUBTITLE:
            return await self._serve_buffered(
                request,
                state,
                entry,
                max_bytes=self._config.max_subtitle_bytes,
                content_type=_SUBTITLE_CONTENT_TYPES.get(entry.suffix, "text/vtt; charset=utf-8"),
            )
        if entry.kind is _EntryKind.KEY:
            return await self._serve_buffered(
                request,
                state,
                entry,
                max_bytes=self._config.max_key_bytes,
                content_type="application/octet-stream",
            )
        if entry.kind is _EntryKind.FILE:
            return await self._serve_file(request, state, entry)
        return await self._serve_segment(request, state, entry)

    def _bytes_response(self, request: web.Request, body: bytes, content_type: str) -> web.Response:
        headers = {"Content-Type": content_type, "Cache-Control": "no-store"}
        if request.method == "HEAD":
            headers["Content-Length"] = str(len(body))
            return web.Response(status=200, headers=headers)
        return web.Response(status=200, body=body, headers=headers)

    async def _serve_playlist(
        self,
        request: web.Request,
        state: _SessionState,
        entry: _UpstreamEntry,
        *,
        allow_master_pick: bool,
    ) -> web.StreamResponse:
        try:
            raw, final_url = await self._fetch_buffered(
                state,
                entry.url,
                max_bytes=self._config.max_playlist_bytes,
                total_timeout_s=self._config.playlist_timeout_s,
            )
            text = raw.decode("utf-8", "replace")
            if allow_master_pick and "#EXT-X-STREAM-INF" in text:
                variants, renditions = parse_hls_master(text, final_url)
                variant = pick_variant(variants, state.profile)
                if variant is None:
                    raise WebStreamRelayError("master playlist lists no playable variant")
                audio = pick_audio_rendition(
                    variant,
                    renditions,
                    preferred_languages=state.audio_languages,
                    audio_name=state.audio_name,
                )
                v_entry = state.register_url(
                    variant.url, _EntryKind.PLAYLIST, ".m3u8", strict_marker=True
                )
                a_path: str | None = None
                if audio is not None and audio.url is not None:
                    a_entry = state.register_url(
                        audio.url, _EntryKind.PLAYLIST, ".m3u8", strict_marker=True
                    )
                    a_path = state.entry_relay_path(a_entry)
                rewritten = build_picked_master(
                    variant,
                    state.entry_relay_path(v_entry),
                    audio=audio,
                    audio_relay_url=a_path,
                )
                state.picked_variant = variant
                state.picked_audio = audio
                state.master_body = rewritten
            else:
                rewritten = rewrite_media_playlist(
                    text,
                    final_url,
                    lambda u, k, s: state.entry_relay_path(
                        state.register_url(u, k, s, strict_marker=True)
                    ),
                )
        except Exception as exc:
            return self._error_response(state, exc)
        return self._bytes_response(
            request,
            rewritten.encode("utf-8"),
            "application/vnd.apple.mpegurl; charset=utf-8",
        )

    async def _serve_buffered(
        self,
        request: web.Request,
        state: _SessionState,
        entry: _UpstreamEntry,
        *,
        max_bytes: int,
        content_type: str,
    ) -> web.StreamResponse:
        try:
            body, _ = await self._fetch_buffered(
                state,
                entry.url,
                max_bytes=max_bytes,
                total_timeout_s=self._config.playlist_timeout_s,
            )
        except Exception as exc:
            return self._error_response(state, exc)
        return self._bytes_response(request, body, content_type)

    async def _serve_segment(
        self, request: web.Request, state: _SessionState, entry: _UpstreamEntry
    ) -> web.StreamResponse:
        content_type = "video/mp2t" if entry.kind is _EntryKind.SEGMENT_TS else "video/mp4"
        if entry.suffix == ".m4s":
            content_type = "video/iso.segment"
        elif entry.kind is _EntryKind.SEGMENT_RAW:
            content_type = "application/octet-stream"
        strip_ts = entry.kind is _EntryKind.SEGMENT_TS

        self._inflight[id(request)] = request
        try:
            return await self._stream_upstream(
                request,
                state,
                entry.url,
                max_bytes=self._config.max_segment_bytes,
                total_timeout_s=self._config.segment_timeout_s,
                content_type=content_type,
                strip_ts=strip_ts,
                forward_range=False,
            )
        except Exception as exc:
            return self._error_response(state, exc)
        finally:
            self._inflight.pop(id(request), None)

    async def _serve_file(
        self, request: web.Request, state: _SessionState, entry: _UpstreamEntry
    ) -> web.StreamResponse:
        content_type = _FILE_CONTENT_TYPES.get(entry.suffix, "application/octet-stream")
        self._inflight[id(request)] = request
        try:
            return await self._stream_upstream(
                request,
                state,
                entry.url,
                max_bytes=self._config.max_file_bytes,
                total_timeout_s=self._config.segment_timeout_s,
                content_type=content_type,
                strip_ts=False,
                forward_range=True,
            )
        except Exception as exc:
            return self._error_response(state, exc)
        finally:
            self._inflight.pop(id(request), None)

    def _error_response(self, state: _SessionState, exc: Exception) -> web.Response:
        if isinstance(exc, _UpstreamExpiredError):
            state.mark_expired(exc.status)
            return web.Response(status=410, headers={"Cache-Control": "no-store"})
        if isinstance(exc, WebStreamProtectedError):
            state.last_error = WebStreamProtectedError.code
            return web.Response(status=403, headers={"Cache-Control": "no-store"})
        if isinstance(exc, _PrivateUpstreamError):
            state.last_error = WebStreamRelayError.code
            return web.Response(status=403, headers={"Cache-Control": "no-store"})
        if isinstance(exc, TimeoutError):
            state.last_error = WebStreamRelayError.code
            return web.Response(status=504, headers={"Cache-Control": "no-store"})
        state.last_error = WebStreamRelayError.code
        return web.Response(status=502, headers={"Cache-Control": "no-store"})

    # ---- upstream HTTP client with pacing, redirects, limits and failure table --------------

    async def _open_once(
        self,
        state: _SessionState,
        url: str,
        *,
        method: str = "GET",
        extra_headers: Mapping[str, str] | None = None,
        total_timeout_s: float,
    ) -> aiohttp.ClientResponse:
        client = self._client
        if client is None:
            raise WebStreamRelayError("loopback relay client is closed")
        current = _check_upstream_url(url, allow_private=state.allow_private)
        req_headers = dict(state.headers)
        if extra_headers:
            req_headers.update(extra_headers)
        skip_auto = {"User-Agent"} if "User-Agent" not in req_headers else set()
        timeout = aiohttp.ClientTimeout(
            total=total_timeout_s,
            connect=self._config.connect_timeout_s,
            sock_read=self._config.read_timeout_s,
        )
        for _ in range(self._config.max_redirects + 1):
            parts = urlsplit(current)
            host = parts.hostname or ""
            await self._pacer.acquire(host)
            resp = await client.request(
                method,
                current,
                headers=req_headers,
                skip_auto_headers=skip_auto,
                allow_redirects=False,
                timeout=timeout,
            )
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                resp.release()
                if not loc:
                    raise WebStreamRelayError("upstream redirect missing Location")
                next_url = _check_upstream_url(
                    urljoin(current, loc), allow_private=state.allow_private
                )
                next_parts = urlsplit(next_url)
                if (next_parts.scheme, next_parts.hostname, next_parts.port) != (
                    parts.scheme,
                    parts.hostname,
                    parts.port,
                ):
                    req_headers.pop("Cookie", None)  # never leak cookies across hosts on redirect
                current = next_url
                continue
            return resp
        raise WebStreamRelayError("too many upstream redirects")

    def _backoff_s(self, attempt: int, retry_after_s: float | None) -> float:
        factor = float(1 << min(attempt, 20))
        base = min(self._config.retry_max_s, self._config.retry_base_s * factor)
        if retry_after_s is not None:
            return max(base, retry_after_s)
        return base

    async def _fetch_buffered(
        self,
        state: _SessionState,
        url: str,
        *,
        max_bytes: int,
        total_timeout_s: float,
    ) -> tuple[bytes, str]:
        last_exc: Exception = WebStreamRelayError("upstream fetch failed")
        for attempt in range(self._config.max_retries + 1):
            if state.revoked:
                raise WebStreamRelayError("session revoked")
            host = urlsplit(url).hostname or ""
            retry_after: float | None = None
            try:
                resp = await self._open_once(state, url, total_timeout_s=total_timeout_s)
                try:
                    final_url = str(resp.url)
                    final_host = resp.url.host or host
                    if resp.status in (200, 206):
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit() and int(cl) > max_bytes:
                            raise _ResponseTooLargeError("upstream body exceeds cap")
                        buf = bytearray()
                        async for chunk in resp.content.iter_chunked(STREAM_CHUNK_BYTES):
                            buf.extend(chunk)
                            if len(buf) > max_bytes:
                                raise _ResponseTooLargeError("upstream body exceeds cap")
                        self._pacer.note_success(final_host)
                        return bytes(buf), final_url
                    action = classify_upstream_status(resp.status)
                    if action is FailureAction.EXPIRED:
                        raise _UpstreamExpiredError(resp.status)
                    if action is FailureAction.RETRY:
                        if resp.status == 429:
                            retry_after = parse_retry_after(
                                resp.headers.get("Retry-After"),
                                cap_s=self._config.max_retry_after_s,
                            )
                            self._pacer.note_rate_limited(final_host, retry_after)
                        last_exc = WebStreamRelayError(f"upstream HTTP {resp.status}")
                    else:
                        raise WebStreamRelayError(f"upstream HTTP {resp.status}")
                finally:
                    resp.release()
            except Exception as exc:
                action = classify_upstream_error(exc)
                if action is FailureAction.EXPIRED:
                    if isinstance(exc, _UpstreamExpiredError):
                        state.mark_expired(exc.status)
                    raise
                if action is FailureAction.FAIL:
                    raise
                last_exc = exc
            if attempt < self._config.max_retries:
                await self._sleeper(self._backoff_s(attempt, retry_after))
        raise last_exc

    async def _stream_upstream(
        self,
        request: web.Request,
        state: _SessionState,
        url: str,
        *,
        max_bytes: int,
        total_timeout_s: float,
        content_type: str,
        strip_ts: bool,
        forward_range: bool,
    ) -> web.StreamResponse:
        extra: dict[str, str] = {}
        if forward_range:
            extra["Accept-Encoding"] = "identity"
            rng = request.headers.get("Range", "").strip()
            if rng and _RANGE_RE.fullmatch(rng.lower()):
                extra["Range"] = rng
        method = "HEAD" if request.method == "HEAD" else "GET"
        last_exc: Exception = WebStreamRelayError("upstream stream failed")

        for attempt in range(self._config.max_retries + 1):
            if state.revoked:
                raise WebStreamRelayError("session revoked")
            host = urlsplit(url).hostname or ""
            retry_after: float | None = None
            prepared = False
            try:
                resp = await self._open_once(
                    state,
                    url,
                    method=method,
                    extra_headers=extra,
                    total_timeout_s=total_timeout_s,
                )
                try:
                    final_host = resp.url.host or host
                    if resp.status not in (200, 206):
                        action = classify_upstream_status(resp.status)
                        if action is FailureAction.EXPIRED:
                            raise _UpstreamExpiredError(resp.status)
                        if action is FailureAction.RETRY:
                            if resp.status == 429:
                                retry_after = parse_retry_after(
                                    resp.headers.get("Retry-After"),
                                    cap_s=self._config.max_retry_after_s,
                                )
                                self._pacer.note_rate_limited(final_host, retry_after)
                            last_exc = WebStreamRelayError(f"upstream HTTP {resp.status}")
                            need_retry = True
                        else:
                            raise WebStreamRelayError(f"upstream HTTP {resp.status}")
                    else:
                        need_retry = False

                    if need_retry:
                        pass
                    else:
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit() and int(cl) > max_bytes:
                            raise _ResponseTooLargeError("upstream body exceeds cap")

                        out_headers: dict[str, str] = {
                            "Content-Type": content_type,
                            "Cache-Control": "no-store",
                        }
                        if forward_range:
                            out_headers["Accept-Ranges"] = "bytes"
                            cr = resp.headers.get("Content-Range")
                            if resp.status == 206 and cr and not _CONTROL_RE.search(cr):
                                out_headers["Content-Range"] = cr
                            if cl and cl.isdigit() and not resp.headers.get("Content-Encoding"):
                                out_headers["Content-Length"] = cl

                        if method == "HEAD":
                            self._pacer.note_success(final_host)
                            return web.Response(status=resp.status, headers=out_headers)

                        stream_resp = web.StreamResponse(status=resp.status, headers=out_headers)
                        total_read = 0

                        if strip_ts:
                            prefix_buf = bytearray()
                            eof = True
                            async for chunk in resp.content.iter_chunked(STREAM_CHUNK_BYTES):
                                total_read += len(chunk)
                                if total_read > max_bytes:
                                    raise _ResponseTooLargeError("upstream body exceeds cap")
                                prefix_buf.extend(chunk)
                                offset = find_ts_sync(prefix_buf, min_run=TS_STRICT_RUN)
                                if offset is not None:
                                    first_payload = bytes(prefix_buf[offset:])
                                    eof = False
                                    break
                                if len(prefix_buf) >= TS_PREFIX_BUFFER_BYTES:
                                    first_payload = strip_ts_prefix(bytes(prefix_buf))
                                    eof = False
                                    break
                            if eof:
                                first_payload = strip_ts_prefix(bytes(prefix_buf))
                            await stream_resp.prepare(request)
                            prepared = True
                            if first_payload:
                                await stream_resp.write(first_payload)
                            if not eof:
                                async for chunk in resp.content.iter_chunked(STREAM_CHUNK_BYTES):
                                    total_read += len(chunk)
                                    if total_read > max_bytes:
                                        if request.transport is not None:
                                            request.transport.close()
                                        raise _ResponseTooLargeError("upstream body exceeds cap")
                                    await stream_resp.write(chunk)
                        else:
                            await stream_resp.prepare(request)
                            prepared = True
                            async for chunk in resp.content.iter_chunked(STREAM_CHUNK_BYTES):
                                total_read += len(chunk)
                                if total_read > max_bytes:
                                    if request.transport is not None:
                                        request.transport.close()
                                    raise _ResponseTooLargeError("upstream body exceeds cap")
                                await stream_resp.write(chunk)

                        self._pacer.note_success(final_host)
                        await stream_resp.write_eof()
                        return stream_resp
                finally:
                    resp.release()
            except Exception as exc:
                if prepared:
                    # Never emit a clean EOF for a truncated body: abort the connection.
                    if request.transport is not None:
                        request.transport.close()
                    raise
                action = classify_upstream_error(exc)
                if action is FailureAction.EXPIRED:
                    if isinstance(exc, _UpstreamExpiredError):
                        state.mark_expired(exc.status)
                    raise
                if action is FailureAction.FAIL:
                    raise
                last_exc = exc
            if attempt < self._config.max_retries:
                await self._sleeper(self._backoff_s(attempt, retry_after))
        raise last_exc
