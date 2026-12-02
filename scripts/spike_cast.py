#!/usr/bin/env python3
"""Chromecast feasibility spike (plan step M0.3). Spike quality: findings, not product code.

Serves local media to a real Chromecast with a small aiohttp server (Range, CORS, token and
device-IP allow-list), drives it with pychromecast and logs everything the Cast protocol
exposes. Anything that needs eyes or ears is announced with a ``LOOK:`` / ``LISTEN:`` banner.

Usage:
  spike_cast.py discover                 list devices found by mDNS
  spike_cast.py prepare                  generate the spike media in tests/media/spike/
  spike_cast.py info                     model, versions, receiver status
  spike_cast.py basic                    play, pause, resume, seek, stop (M0.3.1)
  spike_cast.py subs                     subtitle variants a..e (M0.3.2)
  spike_cast.py idle                     spurious IDLE, idle reasons, errors (M0.3.3)
  spike_cast.py takeover                 another sender takes the receiver (M0.3.3)
  spike_cast.py watch --seconds 120      play and log every event (use with a phone/remote)
  spike_cast.py ac3 | mkv | growing      probes (M0.3.4)
  spike_cast.py growing2 --source S --mode M --producer P   M2.1 growing-file trial (see
                                         docs/spikes/m2-growing-file-findings.md)
  spike_cast.py growing5 --case start|abort|live   M2.5: the product growing server and
                                         start_growing on the device
  spike_cast.py seek6 --case seek|rapid  M2.6: the product RestartingStream (seek by restart)
                                         on the device
  spike_cast.py limits                   codec/profile/level matrix against the device
  spike_cast.py vtranscode --case C --quality Q   M2.4: product video transcode played on
                                         the device (--matrix lists the runs, --prepare and
                                         --offline need no device)
  spike_cast.py sanitize-logs [FILES]    strip device name, IPs, uuids from logs

Common options: --device NAME-or-IP, --log-dir DIR, -v (DEBUG: logs full ffmpeg paths).
The device is always stopped and the app quit at the end of a run (also on Ctrl+C).
The media server binds only to the LAN address that routes to the device and answers only
that device's IP. Logs mask the URL token; ffmpeg commands show basenames at INFO.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
SPIKE_MEDIA = ROOT / "tests" / "media" / "spike"
FIXTURES = ROOT / "tests" / "media"
DEFAULT_PORT = 8010  # fixed and configurable; random ephemeral ports are dropped by ufw
DEFAULT_LOG_DIR = ROOT / "docs" / "spikes" / "logs"
DMR_APP_ID = "CC1AD845"  # Default Media Receiver
YOUTUBE_APP_ID = "233637DE"  # used to simulate another sender taking over
CHUNK = 256 * 1024
EXIT_INTERRUPTED = 130
FAKE_GROWING_SIZE = 2 * 1024**3  # declared Content-Length for the "fakelen" growing mode

log = logging.getLogger("spike")


# --------------------------------------------------------------------------------------
# Pure helpers (unit tested in tests/test_spike_cast.py)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ByteRange:
    """Inclusive byte range, as in a Content-Range header."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


class RangeNotSatisfiable(Exception):
    """The Range header cannot be served: answer 416 with ``Content-Range: bytes */size``."""


_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def parse_range(header: str | None, size: int) -> ByteRange | None:
    """Parse a single HTTP byte range against a resource of ``size`` bytes.

    Returns ``None`` when there is no usable header (serve 200 with the full body: a missing,
    non-``bytes`` or malformed header is ignored as RFC 9110 allows). Raises
    ``RangeNotSatisfiable`` for a start at or beyond EOF, an empty suffix (``bytes=-0``), an
    inverted range, an empty resource, or several ranges (we do not serve multipart).
    An end beyond EOF is clamped.
    """
    if header is None:
        return None
    spec = header.strip()
    if not spec.lower().startswith("bytes="):
        return None
    if "," in spec:
        raise RangeNotSatisfiable("multiple ranges")
    match = _RANGE_RE.match(spec.lower())
    if match is None:
        return None
    first, last = match.groups()
    if first == "" and last == "":
        return None
    if size <= 0:
        raise RangeNotSatisfiable("empty resource")
    if first == "":  # suffix: the last N bytes
        count = int(last)
        if count == 0:
            raise RangeNotSatisfiable("empty suffix")
        return ByteRange(max(size - count, 0), size - 1)
    start = int(first)
    if start >= size:
        raise RangeNotSatisfiable("start beyond EOF")
    end = size - 1 if last == "" else min(int(last), size - 1)
    if end < start:
        raise RangeNotSatisfiable("inverted range")
    return ByteRange(start, end)


def vtt_timestamp(seconds: float) -> str:
    """``HH:MM:SS.mmm`` as WebVTT wants it (milliseconds rounded, never negative)."""
    total_ms = max(0, round(seconds * 1000))
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def format_vtt(cues: Iterable[tuple[float, float, str]]) -> str:
    """Build a WebVTT document from ``(start, end, text)`` cues. Text may hold newlines."""
    parts = ["WEBVTT", ""]
    for index, (start, end, text) in enumerate(cues, start=1):
        if end <= start:
            raise ValueError(f"cue {index}: end must be after start")
        safe = text.replace("-->", "->").replace("&", "&amp;").replace("<", "&lt;")
        parts += [str(index), f"{vtt_timestamp(start)} --> {vtt_timestamp(end)}", safe, ""]
    return "\n".join(parts)


def spike_cues(
    label: str, total: float = 60.0, step: float = 3.0
) -> list[tuple[float, float, str]]:
    """Cues every ``step`` seconds that say which variant is showing (for a human to read)."""
    cues = []
    t = 1.0
    n = 1
    while t + 2.0 <= total:
        cues.append((t, t + 2.0, f"[{label}] cue {n} at {int(t)} s"))
        t += step
        n += 1
    return cues


_PRIVATE_IPV4_RE = re.compile(
    r"(?<![\d.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])"
)
_IPV6_RE = re.compile(  # full eight-group form and link-local fe80:: only; see the docstring
    r"(?<![\w:])(?:(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}"
    r"|fe80:(?::[0-9a-fA-F]{0,4}){1,7}(?:%\w+)?)(?![\w:])",
    re.IGNORECASE,
)
_MAC_RE = re.compile(r"(?<![\w:])(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}(?![\w:])")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_JSON_STR = r'(?:[^"\\]|\\.)*'  # the inside of a JSON string, escapes included
_FRIENDLY_NAME_RE = re.compile(r'("(?:friendly_name|fn)"\s*:\s*")(' + _JSON_STR + r')(")')
_DEVICE_HOST_RE = re.compile(r'"host"\s*:\s*"(\d{1,3}(?:\.\d{1,3}){3})"')
_BIND_RE = re.compile(r'"bind"\s*:\s*"(\d{1,3}(?:\.\d{1,3}){3})"')
_FREE_TEXT_MIN_NAME = 6  # shorter single-word names are replaced only in structured fields


def _replace_ip(text: str, ip: str, placeholder: str) -> str:
    return re.sub(rf"(?<![\d.]){re.escape(ip)}(?![\d.])", placeholder, text)


def _replace_device_name(text: str, raw_name: str) -> str:
    """Replace the learned name: in structured fields always, in free text only if distinctive.

    ``raw_name`` is the JSON-escaped form found in the log. Structured fields are the values of
    ``friendly_name``/``fn``/``name`` that equal the name; free text is replaced on word
    boundaries and only for names of at least six characters or with a space, so that a name
    such as ``TV`` or ``Cast`` cannot rewrite ``Casting`` or ``video/mp4``.
    """
    forms = {raw_name}
    with contextlib.suppress(ValueError):
        forms.add(json.loads(f'"{raw_name}"'))
    for form in sorted(forms, key=len, reverse=True):
        if not form:
            continue
        structured = re.compile(r'("(?:friendly_name|fn|name)"\s*:\s*")' + re.escape(form) + '(")')
        text = structured.sub(r"\1<device-name>\2", text)
        if len(form) >= _FREE_TEXT_MIN_NAME or any(ch.isspace() for ch in form):
            text = re.sub(rf"(?<!\w){re.escape(form)}(?!\w)", "<device-name>", text)
    return text


def sanitize_log_text(text: str) -> str:
    """Replace device and host identifiers in a spike log by placeholders.

    The device name, device IP and our LAN IP are learned from the log's own ``device`` and
    ``server`` records (``friendly_name``, ``host``, ``bind``). IPs, MAC addresses and uuids
    are replaced first and the name last, so a numeric or tiny name cannot damage addresses.
    Every other private IPv4 address becomes ``<private-ip>`` and every UUID ``<uuid>``.
    Idempotent. Limits: IPv6 is handled only in the full eight-group and ``fe80::`` forms
    (compressed global addresses are not recognised; the spike never logs any), a uuid without
    hyphens is not recognised, and a short single-word device name is replaced only in
    ``friendly_name``/``fn``/``name`` fields, not in free text.
    """
    names = {m.group(2) for m in _FRIENDLY_NAME_RE.finditer(text)}
    device_ip = _DEVICE_HOST_RE.search(text)
    host_ip = _BIND_RE.search(text)
    if device_ip is not None:
        text = _replace_ip(text, device_ip.group(1), "<device-ip>")
    if host_ip is not None:
        text = _replace_ip(text, host_ip.group(1), "<host-ip>")
    text = _PRIVATE_IPV4_RE.sub("<private-ip>", text)
    text = _IPV6_RE.sub("<private-ip>", text)
    text = _MAC_RE.sub("<mac>", text)
    text = _UUID_RE.sub("<uuid>", text)
    for raw_name in sorted(names, key=len, reverse=True):
        if raw_name != "<device-name>":
            text = _replace_device_name(text, raw_name)
    return _FRIENDLY_NAME_RE.sub(r"\1<device-name>\3", text)


def sanitize_log_files(paths: Iterable[Path]) -> list[Path]:
    """Rewrite the given log files in place; returns the files that changed."""
    changed = []
    for path in paths:
        original = path.read_text(encoding="utf-8")
        cleaned = sanitize_log_text(original)
        if cleaned != original:
            path.write_text(cleaned, encoding="utf-8")
            changed.append(path)
    return changed


def mask_secrets(text: str, secret_values: Iterable[str]) -> str:
    """Replace every secret (URL tokens) in ``text`` by ``<token>``."""
    for value in secret_values:
        if value:
            text = text.replace(value, "<token>")
    return text


def text_track_style(
    *,
    foreground: str = "#FFFF00FF",
    background: str = "#00000099",
    edge_type: str = "OUTLINE",
    edge_color: str = "#000000FF",
    font_scale: float = 1.8,
) -> dict[str, Any]:
    """A ``textTrackStyle`` object (Cast TextTrackStyle); colours are #RRGGBBAA."""
    return {
        "foregroundColor": foreground,
        "backgroundColor": background,
        "edgeType": edge_type,
        "edgeColor": edge_color,
        "fontScale": font_scale,
        "fontGenericFamily": "SANS_SERIF",
    }


def edit_tracks_message(
    media_session_id: int,
    *,
    active_track_ids: Sequence[int] | None = None,
    style: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Raw ``EDIT_TRACKS_INFO`` payload (without requestId; pychromecast adds it)."""
    msg: dict[str, Any] = {"type": "EDIT_TRACKS_INFO", "mediaSessionId": media_session_id}
    if active_track_ids is not None:
        msg["activeTrackIds"] = list(active_track_ids)
    if style is not None:
        msg["textTrackStyle"] = style
    return msg


@dataclass(frozen=True, slots=True)
class Transition:
    """A run of equal consecutive ``(player_state, idle_reason, content_id)`` statuses."""

    first_t: float
    last_t: float
    state: str | None
    idle_reason: str | None
    content: str | None
    count: int


def summarize_transitions(statuses: Iterable[dict[str, Any]]) -> list[Transition]:
    """Collapse status records (dicts with t/state/idle/cid) into transitions."""
    out: list[Transition] = []
    for rec in statuses:
        key = (rec.get("state"), rec.get("idle"), rec.get("cid"))
        t = float(rec["t"])
        if out and (out[-1].state, out[-1].idle_reason, out[-1].content) == key:
            last = out[-1]
            out[-1] = Transition(last.first_t, t, *key, last.count + 1)
        else:
            out.append(Transition(t, t, *key, 1))
    return out


def basename_of_url(url: str | None) -> str | None:
    """Last path segment of a URL (the token is a path segment before it, never shown)."""
    if not url:
        return None
    return url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def verdict(
    *,
    reached_playing: bool,
    advanced: bool,
    load_failed: int | None,
    idle_reason: str | None,
) -> str:
    """One-word judgement of an observation window (see ``observe``)."""
    if load_failed is not None:
        return f"LOAD_FAILED({load_failed})"
    if idle_reason == "ERROR":  # the device can report PLAYING briefly before it gives up
        return "IDLE(ERROR)"
    if reached_playing and advanced:
        return "PLAYING"
    if reached_playing:
        return "PLAYING_NOT_ADVANCING"
    if idle_reason:
        return f"IDLE({idle_reason})"
    return "NO_PLAYBACK"


# --------------------------------------------------------------------------------------
# Recorder: a timeline of everything that happened, shared by all threads
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Record:
    t: float
    kind: str
    data: dict[str, Any]


class Recorder:
    """Thread-safe event timeline that also writes a log line per record."""

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        self.t0 = time.monotonic()
        self.records: list[Record] = []
        self.cond = threading.Condition()
        self.secrets = list(secret_values)

    def add_secret(self, value: str) -> None:
        self.secrets.append(value)

    def add(self, kind: str, **data: Any) -> Record:
        rec = Record(round(time.monotonic() - self.t0, 3), kind, data)
        with self.cond:
            self.records.append(rec)
            self.cond.notify_all()
        text = json.dumps(data, default=str, separators=(",", ":"))
        if len(text) > 1800:
            text = text[:1800] + "...(truncated)"
        log.info("+%8.3fs %-11s %s", rec.t, kind, mask_secrets(text, self.secrets))
        return rec

    def mark(self) -> int:
        with self.cond:
            return len(self.records)

    def since(self, mark: int, kind: str | None = None) -> list[Record]:
        with self.cond:
            recs = self.records[mark:]
        return [r for r in recs if kind is None or r.kind == kind]

    def wait_for(
        self,
        predicate: Callable[[Record], bool],
        timeout: float,
        *,
        mark: int = 0,
    ) -> Record | None:
        """Block until a record at or after ``mark`` satisfies ``predicate``."""
        deadline = time.monotonic() + timeout
        index = mark
        with self.cond:
            while True:
                while index < len(self.records):
                    rec = self.records[index]
                    index += 1
                    if predicate(rec):
                        return rec
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(remaining)


# --------------------------------------------------------------------------------------
# Media server (Chromecast-facing)
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class GrowingSource:
    """A file that an ffmpeg process is still writing."""

    path: Path
    proc: subprocess.Popen[bytes]
    # "chunked" (no Content-Length, no ranges), "fakelen"/"estlen" (declared length + ranges,
    # blocking reads), "clamp"/"clampstar" (206 only for written bytes, total = estimate / "*")
    mode: str
    declared: int = 0  # declared total size for estlen/clamp (0 = FAKE_GROWING_SIZE)
    wait: float = 2.0  # clamp: seconds to wait for bytes past the written edge

    def finished(self) -> bool:
        return self.proc.poll() is not None


@dataclass(slots=True)
class Entry:
    content_type: str
    path: Path | None = None
    data: bytes | None = None
    growing: GrowingSource | None = None
    cors: bool = True


SERVER_KEY: web.AppKey[MediaServer] = web.AppKey("spike_media_server")


def _cors_headers(entry: Entry) -> dict[str, str]:
    if not entry.cors:
        return {}
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
    }


async def _read_chunk(handle: Any, size: int) -> bytes:
    data = await asyncio.to_thread(handle.read, size)
    return bytes(data)


async def _send_file_range(
    request: web.Request,
    entry: Entry,
    resp: web.StreamResponse,
    rng: ByteRange | None,
    size: int,
    counter: list[int],
) -> int:
    if entry.path is None:
        raise RuntimeError("entry has no file")
    start, length = (0, size) if rng is None else (rng.start, rng.length)
    if request.method == "HEAD":
        return 0
    with entry.path.open("rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = await _read_chunk(handle, min(CHUNK, remaining))
            if not chunk:
                break
            await resp.write(chunk)
            counter[0] += len(chunk)
            remaining -= len(chunk)
    return counter[0]


async def _send_growing(
    source: GrowingSource,
    resp: web.StreamResponse,
    start: int,
    end: int,
    counter: list[int],
) -> int:
    """Tail a growing file from ``start`` up to ``end`` (inclusive) or until ffmpeg is done."""
    deadline = time.monotonic() + 15
    while not source.path.exists():
        if time.monotonic() > deadline or source.finished():
            return 0
        await asyncio.sleep(0.05)
    with source.path.open("rb") as handle:
        handle.seek(start)
        pos = start
        idle_since = time.monotonic()
        while pos <= end:
            chunk = await _read_chunk(handle, min(CHUNK, end - pos + 1))
            if chunk:
                await resp.write(chunk)
                pos += len(chunk)
                counter[0] += len(chunk)
                idle_since = time.monotonic()
                continue
            if source.finished():
                # one more read after exit, then give up: the real file is shorter than declared
                tail = await _read_chunk(handle, min(CHUNK, end - pos + 1))
                if not tail:
                    break
                await resp.write(tail)
                pos += len(tail)
                counter[0] += len(tail)
                continue
            if time.monotonic() - idle_since > 30:
                break
            await asyncio.sleep(0.1)
    return counter[0]


async def _handle_media(request: web.Request) -> web.StreamResponse:
    server = request.app[SERVER_KEY]
    remote = request.remote or "?"
    name = request.match_info["name"]
    started = time.monotonic()
    range_header = request.headers.get("Range")
    request_id = server.next_request_id()
    server.rec.add(
        "http_in", id=request_id, ip=remote, method=request.method, name=name, range=range_header
    )

    def note(status: int, **extra: Any) -> None:
        server.rec.add(
            "http",
            id=request_id,
            ip=remote,
            method=request.method,
            name=name,
            range=range_header,
            status=status,
            ms=round((time.monotonic() - started) * 1000),
            ua=request.headers.get("User-Agent", "")[:60],
            **extra,
        )

    if remote not in server.allowed_ips:
        note(403)
        return web.Response(status=403)
    if not secrets.compare_digest(request.match_info["token"], server.token):
        note(404, why="bad token")
        return web.Response(status=404)
    entry = server.entries.get(name)
    if entry is None:
        note(404, why="unknown name")
        return web.Response(status=404)

    base = _cors_headers(entry)
    if request.method == "OPTIONS":
        headers = {
            **base,
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "Range, Content-Type",
            "Access-Control-Max-Age": "600",
        }
        note(204)
        return web.Response(status=204, headers=headers)

    headers = {**base, "Content-Type": entry.content_type, "Cache-Control": "no-store"}
    sent = 0
    sent_box = [0]  # bytes written so far, readable when the device aborts the transfer
    try:
        if entry.growing is not None:
            return await _serve_growing(request, entry.growing, headers, note, sent_box)
        size = len(entry.data) if entry.data is not None else _file_size(entry)
        try:
            rng = parse_range(range_header, size)
        except RangeNotSatisfiable:
            headers["Content-Range"] = f"bytes */{size}"
            note(416, size=size)
            return web.Response(status=416, headers=headers)
        resp = web.StreamResponse(status=200 if rng is None else 206, headers=headers)
        headers_extra: dict[str, str] = {"Accept-Ranges": "bytes"}
        if rng is not None:
            headers_extra["Content-Range"] = f"bytes {rng.start}-{rng.end}/{size}"
        resp.headers.update(headers_extra)
        resp.content_length = size if rng is None else rng.length
        await resp.prepare(request)
        if entry.data is not None:
            part = entry.data if rng is None else entry.data[rng.start : rng.end + 1]
            if request.method != "HEAD":
                await resp.write(part)
                sent = len(part)
        else:
            sent = await _send_file_range(request, entry, resp, rng, size, sent_box)
        await resp.write_eof()
        note(resp.status, size=size, sent=sent, content_range=headers_extra.get("Content-Range"))
        return resp
    except ConnectionError:  # includes ConnectionResetError: the device closed the socket
        note(0, aborted_by_client=True, sent=sent_box[0])
        return web.Response(status=499)
    except asyncio.CancelledError:
        note(0, cancelled=True, sent=sent_box[0])
        raise


def _file_size(entry: Entry) -> int:
    if entry.path is None:
        raise RuntimeError("entry has no file")
    return entry.path.stat().st_size


async def _serve_growing(
    request: web.Request,
    source: GrowingSource,
    headers: dict[str, str],
    note: Callable[..., None],
    sent_box: list[int],
) -> web.StreamResponse:
    range_header = request.headers.get("Range")
    if source.mode in ("clamp", "clampstar"):
        return await _serve_clamped(request, source, headers, note, sent_box)
    total = source.declared or FAKE_GROWING_SIZE
    if source.mode == "chunked":
        # No Content-Length, no Accept-Ranges: the body is whatever ffmpeg has written so far
        # plus whatever it writes next. A Range header is deliberately ignored.
        resp = web.StreamResponse(status=200, headers={**headers, "Accept-Ranges": "none"})
        resp.enable_chunked_encoding()
        await resp.prepare(request)
        sent = 0
        if request.method != "HEAD":
            sent = await _send_growing(source, resp, 0, FAKE_GROWING_SIZE, sent_box)
        await resp.write_eof()
        note(200, mode="chunked", sent=sent, range_ignored=range_header is not None)
        return resp
    try:
        rng = parse_range(range_header, total)
    except RangeNotSatisfiable:
        note(416, mode=source.mode, total=total)
        return web.Response(status=416, headers={**headers, "Content-Range": f"bytes */{total}"})
    start, end = (0, total - 1) if rng is None else (rng.start, rng.end)
    out_headers = {**headers, "Accept-Ranges": "bytes"}
    if rng is not None:
        out_headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    resp = web.StreamResponse(status=200 if rng is None else 206, headers=out_headers)
    resp.content_length = end - start + 1
    await resp.prepare(request)
    sent = 0
    if request.method != "HEAD":
        sent = await _send_growing(source, resp, start, end, sent_box)
    with contextlib.suppress(Exception):
        await resp.write_eof()
    note(resp.status, mode=source.mode, sent=sent, declared=end - start + 1)
    return resp


async def _serve_clamped(
    request: web.Request,
    source: GrowingSource,
    headers: dict[str, str],
    note: Callable[..., None],
    sent_box: list[int],
) -> web.StreamResponse:
    """206 for bytes already written only; wait briefly when the range starts past the edge."""
    range_header = request.headers.get("Range")
    declared = source.declared if source.mode == "clamp" else 0
    try:
        rng = parse_range(range_header, declared or 1 << 40)
    except RangeNotSatisfiable:
        rng = ByteRange(1 << 41, 1 << 41)  # forces the 416 branch below
    if rng is None:  # no Range: behave like chunked (device asked for the whole thing)
        resp = web.StreamResponse(status=200, headers={**headers, "Accept-Ranges": "bytes"})
        resp.enable_chunked_encoding()
        await resp.prepare(request)
        sent = 0
        if request.method != "HEAD":
            sent = await _send_growing(source, resp, 0, 1 << 40, sent_box)
        await resp.write_eof()
        note(200, mode=source.mode, sent=sent, no_range=True)
        return resp

    def written() -> int:
        return source.path.stat().st_size if source.path.exists() else 0

    deadline = time.monotonic() + source.wait
    while written() <= rng.start and not source.finished() and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.05)
    have = written()
    done = source.finished()
    total = str(have) if done else (str(declared) if declared else "*")
    if have <= rng.start:
        extra = {} if total == "*" else {"Content-Range": f"bytes */{total}"}
        resp416 = web.Response(status=416, headers={**headers, **extra})
        note(416, mode=source.mode, start=rng.start, written=have, finished=done)
        return resp416
    end = min(rng.end, have - 1)
    out = {
        **headers,
        "Accept-Ranges": "bytes",
        "Content-Range": f"bytes {rng.start}-{end}/{total}",
    }
    resp = web.StreamResponse(status=206, headers=out)
    resp.content_length = end - rng.start + 1
    await resp.prepare(request)
    sent = 0
    if request.method != "HEAD":
        sent = await _send_growing(source, resp, rng.start, end, sent_box)
    with contextlib.suppress(Exception):
        await resp.write_eof()
    note(
        206,
        mode=source.mode,
        start=rng.start,
        end=end,
        written=have,
        total=total,
        sent=sent,
        content_range=out["Content-Range"],
    )
    return resp


class MediaServer:
    """aiohttp server in a background thread, bound to one address, serving tokenised names."""

    def __init__(self, rec: Recorder, bind_ip: str, allowed_ips: Iterable[str], port: int = 0):
        self.rec = rec
        self.bind_ip = bind_ip
        self.allowed_ips = frozenset(allowed_ips)
        self.port = port
        self.token = secrets.token_urlsafe(12)
        rec.add_secret(self.token)
        self.entries: dict[str, Entry] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._id_lock = threading.Lock()
        self._next_id = 0
        self._error: BaseException | None = None

    def url(self, name: str) -> str:
        return f"http://{self.bind_ip}:{self.port}/{self.token}/{name}"

    def add_file(self, name: str, path: Path, content_type: str, *, cors: bool = True) -> str:
        self.entries[name] = Entry(content_type, path=path, cors=cors)
        return self.url(name)

    def add_text(self, name: str, text: str, content_type: str, *, cors: bool = True) -> str:
        self.entries[name] = Entry(content_type, data=text.encode("utf-8"), cors=cors)
        return self.url(name)

    def add_growing(self, name: str, source: GrowingSource, content_type: str) -> str:
        self.entries[name] = Entry(content_type, growing=source)
        return self.url(name)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="media-server", daemon=True)
        self._thread.start()
        if not self._ready.wait(10) or self._error is not None:
            raise RuntimeError(f"media server did not start: {self._error!r}")

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            app = web.Application()
            app[SERVER_KEY] = self
            app.router.add_route("*", "/{token}/{name}", _handle_media)
            runner = web.AppRunner(app, access_log=None)
            loop.run_until_complete(runner.setup())
            site = web.TCPSite(runner, self.bind_ip, self.port)
            loop.run_until_complete(site.start())
            self._runner = runner
            self.port = runner.addresses[0][1]
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        loop.run_forever()
        loop.run_until_complete(runner.cleanup())
        loop.close()

    def stop(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=10)

    def next_request_id(self) -> int:
        with self._id_lock:
            self._next_id += 1
            return self._next_id

    def requests_for(self, name: str, mark: int = 0) -> list[Record]:
        """Requests for ``name`` (started or finished), start and end merged by request id.

        ``status``/``sent`` are ``None`` while a request is still being served (a Range GET
        that the device keeps open can run for many seconds).
        """
        merged: dict[int, Record] = {}
        for rec in self.rec.since(mark):
            if rec.kind == "http_in" and rec.data.get("name") == name:
                merged[rec.data["id"]] = Record(
                    rec.t, "http", {**rec.data, "status": None, "sent": None}
                )
            elif rec.kind == "http" and rec.data.get("id") in merged:
                first = merged[rec.data["id"]]
                merged[rec.data["id"]] = Record(first.t, "http", {**first.data, **rec.data})
        return list(merged.values())


def lan_address_towards(host: str) -> str:
    """The local address the OS would use to reach ``host`` (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((host, 9))
        return str(sock.getsockname()[0])


# --------------------------------------------------------------------------------------
# Spike media (ffmpeg, argument lists only)
# --------------------------------------------------------------------------------------


def _lavfi_video(size: str, rate: int, seconds: int) -> list[str]:
    return ["-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={seconds}"]


def _lavfi_audio(seconds: int, freq: int = 440) -> list[str]:
    return ["-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}"]


_X264 = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "60"]


def media_commands(ffmpeg: str, out: Path) -> dict[str, list[str]]:
    """The ffmpeg command for every generated spike file (name -> argv)."""
    base = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]

    def cmd(
        name: str,
        size: str,
        rate: int,
        seconds: int,
        video: list[str],
        audio: list[str],
        *extra: str,
    ) -> list[str]:
        return [
            *base,
            *_lavfi_video(size, rate, seconds),
            *_lavfi_audio(seconds),
            *video,
            *audio,
            *extra,
            "-t",
            str(seconds),
            "--",
            str(out / name),
        ]

    aac = ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    fast = ["-movflags", "+faststart"]
    h264_high = [*_X264, "-profile:v", "high"]
    cmds = {
        "s720.mp4": cmd(
            "s720.mp4", "1280x720", 30, 90, [*h264_high, "-level:v", "4.0"], aac, *fast
        ),
        "s1080p30.mp4": cmd(
            "s1080p30.mp4", "1920x1080", 30, 20, [*h264_high, "-level:v", "4.1"], aac, *fast
        ),
        "s1080p60.mp4": cmd(
            "s1080p60.mp4",
            "1920x1080",
            60,
            20,
            [*h264_high, "-level:v", "4.2", "-b:v", "8M", "-maxrate", "8M", "-bufsize", "16M"],
            aac,
            *fast,
        ),
        "short_a.mp4": cmd("short_a.mp4", "640x360", 24, 8, [*h264_high], aac, *fast),
        "short_b.mp4": cmd("short_b.mp4", "640x360", 24, 8, [*h264_high], aac, *fast),
        "ac3_stereo.mp4": cmd(
            "ac3_stereo.mp4",
            "1280x720",
            30,
            20,
            h264_high,
            ["-c:a", "ac3", "-b:a", "192k", "-ac", "2"],
            *fast,
        ),
        "ac3_51.mp4": cmd(
            "ac3_51.mp4",
            "1280x720",
            30,
            20,
            h264_high,
            ["-c:a", "ac3", "-b:a", "448k", "-ac", "6"],
            *fast,
        ),
        "mkv_h264_aac.mkv": cmd(
            "mkv_h264_aac.mkv", "1280x720", 30, 30, h264_high, aac, "-f", "matroska"
        ),
    }
    cmds["mkv_remux.mp4"] = [
        *base,
        "-i",
        str(out / "mkv_h264_aac.mkv"),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        "--",
        str(out / "mkv_remux.mp4"),
    ]
    return cmds


def growing_command(ffmpeg: str, source: Path, out: Path, seconds: int = 40) -> list[str]:
    """Remux ``source`` at real-time speed (-re) into a fragmented MP4: a file that grows."""
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-re",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-t",
        str(seconds),
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        "--",
        str(out),
    ]


def need_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        sys.exit(f"{name} not found on PATH")
    return path


def run_logged(argv: list[str], *, timeout: float = 300) -> None:
    from chromecastplaylist.core.logging import log_ffmpeg_command

    log_ffmpeg_command(log, argv)
    subprocess.run(argv, check=True, timeout=timeout, stdin=subprocess.DEVNULL)


def prepare_media(force: bool = False) -> None:
    ffmpeg = need_tool("ffmpeg")
    SPIKE_MEDIA.mkdir(parents=True, exist_ok=True)
    for name, argv in media_commands(ffmpeg, SPIKE_MEDIA).items():
        target = SPIKE_MEDIA / name
        if target.exists() and not force:
            log.info("have %s", name)
            continue
        run_logged(argv)
        log.info("made %s (%d bytes)", name, target.stat().st_size)


def start_growing(ffmpeg: str, source: Path, out: Path, mode: str) -> GrowingSource:
    out.unlink(missing_ok=True)
    argv = growing_command(ffmpeg, source, out)
    from chromecastplaylist.core.logging import log_ffmpeg_command

    log_ffmpeg_command(log, argv)
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True)
    return GrowingSource(out, proc, mode)


def kill_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


# --------------------------------------------------------------------------------------
# Cast session (pychromecast)
# --------------------------------------------------------------------------------------


def start_browser(zconf: Any, on_change: Callable[[Any], None] | None = None) -> Any:
    """Start a CastBrowser on ``zconf`` and return it (call ``browser.stop_discovery()``).

    Finding (pychromecast 14.1.1): ``stop_discovery()`` also closes the Zeroconf instance it was
    given, and a Chromecast created from that instance cannot resolve its host afterwards. The
    browser therefore has to stay alive for as long as casts created from its zconf are used.
    """
    import pychromecast

    class Listener(pychromecast.SimpleCastListener):
        def add_cast(self, uuid: Any, service: str) -> None:
            if on_change is not None:
                on_change(uuid)

        def update_cast(self, uuid: Any, service: str) -> None:
            if on_change is not None:
                on_change(uuid)

    browser = pychromecast.CastBrowser(Listener(), zconf)
    browser.start_discovery()
    return browser


def wait_for_devices(browser: Any, seconds: float, want: str | None) -> list[Any]:
    """CastInfo objects found within ``seconds`` (returns at once when ``want`` matches)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        infos = list(browser.devices.values())
        if want is not None and any(want in (i.friendly_name, i.host) for i in infos):
            break
        time.sleep(0.25)
    return list(browser.devices.values())


def pick_device(infos: list[Any], want: str | None) -> Any:
    if want is not None:
        infos = [i for i in infos if want in (i.friendly_name, i.host)]
    if not infos:
        sys.exit("no Chromecast found (is it on this network? try --device IP)")
    if len(infos) > 1:
        names = ", ".join(f"{i.friendly_name} ({i.host})" for i in infos)
        sys.exit(f"several devices found, choose one with --device: {names}")
    return infos[0]


def device_extra_info(host: str) -> dict[str, Any]:
    """Read /setup/eureka_info from the device (unauthenticated on Gen1; may be refused)."""
    url = f"http://{host}:8008/setup/eureka_info?options=detail,version,device_info,name"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:  # spike: report whatever went wrong
        return {"error": type(exc).__name__, "detail": str(exc)[:120]}
    keep = (
        "name",
        "build_version",
        "cast_build_revision",
        "system_build_number",
        "version",
        "setup_state",
        "uptime",
    )
    result = {k: data[k] for k in keep if k in data}
    for nested in ("device_info", "detail"):
        if isinstance(data.get(nested), dict):
            result[nested] = {
                k: v
                for k, v in data[nested].items()
                if k in ("manufacturer", "model_name", "product_name", "capabilities")
                or "version" in k
            }
    for secret_key in ("mac_address", "ip_address", "wpa_configured", "public_key"):
        result.pop(secret_key, None)
    return result


class Session:
    """A connection to one device plus the media server and the recorder."""

    def __init__(self, want: str | None, log_dir: Path, port: int = DEFAULT_PORT) -> None:
        self.want = want
        self.port = port
        self.log_dir = log_dir
        self.rec = Recorder()
        self.server: MediaServer | None = None
        self.cast: Any = None
        self.zconf: Any = None
        self.browser: Any = None
        self.info: Any = None
        self.growing: list[GrowingSource] = []
        self._status_counter = 0
        self._last_video_info: dict[str, Any] = {}

    # -- setup / teardown --------------------------------------------------------------

    def open(self, *, serve: bool = True) -> None:
        import pychromecast
        import zeroconf
        from pychromecast.controllers.media import MediaStatusListener
        from pychromecast.controllers.receiver import CastStatusListener, LaunchErrorListener
        from pychromecast.socket_client import ConnectionStatusListener

        self.zconf = zeroconf.Zeroconf()
        self.browser = start_browser(self.zconf)
        self.info = pick_device(wait_for_devices(self.browser, 8.0, self.want), self.want)
        rec = self.rec
        rec.add(
            "device",
            friendly_name=self.info.friendly_name,
            host=self.info.host,
            port=self.info.port,
            model=self.info.model_name,
            cast_type=self.info.cast_type,
            manufacturer=self.info.manufacturer,
            uuid=str(self.info.uuid),
        )
        if serve:
            bind = lan_address_towards(self.info.host)
            self.server = MediaServer(rec, bind, [self.info.host], self.port)
            self.server.start()
            rec.add("server", bind=bind, port=self.server.port, allowed=[self.info.host])
        cast = pychromecast.get_chromecast_from_cast_info(self.info, self.zconf)
        self.cast = cast
        session = self

        class Media(MediaStatusListener):
            def new_media_status(self, status: Any) -> None:
                session._status_counter += 1
                rec.add(
                    "status",
                    state=status.player_state,
                    idle=status.idle_reason,
                    ct=status.current_time,
                    dur=status.duration,
                    msid=status.media_session_id,
                    cid=basename_of_url(status.content_id),
                    ctype=status.content_type,
                    stream=status.stream_type,
                    active=list(status.current_subtitle_tracks or []),
                    tracks=[
                        (t.get("trackId"), t.get("type")) for t in (status.subtitle_tracks or [])
                    ],
                    cmds=status.supported_media_commands,
                    rate=status.playback_rate,
                    t_wall=time.time(),
                )

            def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
                from pychromecast.controllers.media import MEDIA_PLAYER_ERROR_CODES

                rec.add(
                    "load_failed",
                    item=queue_item_id,
                    code=error_code,
                    meaning=MEDIA_PLAYER_ERROR_CODES.get(error_code, "unknown"),
                )

        class Receiver(CastStatusListener):
            def new_cast_status(self, status: Any) -> None:
                rec.add(
                    "cast_status",
                    app_id=status.app_id,
                    app=status.display_name,
                    text=status.status_text,
                    session=bool(status.session_id),
                    standby=status.is_stand_by,
                    active_input=status.is_active_input,
                    volume=round(status.volume_level, 2),
                    muted=status.volume_muted,
                )

        class Launch(LaunchErrorListener):
            def new_launch_error(self, status: Any) -> None:
                rec.add("launch_error", reason=status.reason, app_id=status.app_id)

        class Conn(ConnectionStatusListener):
            def new_connection_status(self, status: Any) -> None:
                rec.add("connection", status=status.status)

        self._listeners = (Media(), Receiver(), Launch(), Conn())  # keep references
        cast.register_connection_listener(self._listeners[3])
        cast.register_status_listener(self._listeners[1])
        cast.register_launch_error_listener(self._listeners[2])
        mc = cast.media_controller
        mc.register_status_listener(self._listeners[0])
        self._wrap_raw_messages(mc)
        cast.wait(timeout=20)
        rec.add("connected", app_id=cast.app_id, app=cast.app_display_name)

    def _wrap_raw_messages(self, mc: Any) -> None:
        rec = self.rec
        orig_receive = mc.receive_message
        orig_send = mc.send_message
        last_video_info = self._last_video_info

        def receive(message: Any, data: dict[str, Any]) -> bool:
            if data.get("type") != "MEDIA_STATUS":  # statuses are logged parsed
                rec.add("raw_in", type=data.get("type"), data=data)
            else:
                for item in data.get("status", []):
                    info = item.get("videoInfo")
                    if info is not None and info != last_video_info.get("v"):
                        last_video_info["v"] = info
                        rec.add("video_info", **info)
            return bool(orig_receive(message, data))

        def send(data: Any, **kwargs: Any) -> None:
            rec.add("raw_out", data=data)
            orig_send(data, **kwargs)

        mc.receive_message = receive
        mc.send_message = send

    def close(self) -> None:
        cast, mc = self.cast, None
        if cast is not None:
            mc = cast.media_controller
            with contextlib.suppress(Exception):
                if mc.status is not None and mc.status.media_session_id is not None:
                    mc.stop(timeout=5)
            with contextlib.suppress(Exception):
                cast.quit_app(timeout=8)
            with contextlib.suppress(Exception):
                cast.disconnect(timeout=8)
        for source in self.growing:
            kill_group(source.proc)
        if self.server is not None:
            self.server.stop()
        if self.browser is not None:
            with contextlib.suppress(Exception):
                self.browser.stop_discovery()  # also closes self.zconf
        elif self.zconf is not None:
            with contextlib.suppress(Exception):
                self.zconf.close()
        self.rec.add("closed", app_quit=cast is not None)

    # -- helpers -----------------------------------------------------------------------

    @property
    def srv(self) -> MediaServer:
        if self.server is None:
            raise RuntimeError("this scenario needs the media server")
        return self.server

    @property
    def mc(self) -> Any:
        return self.cast.media_controller

    def load(self, name: str, path: Path, content_type: str, **kwargs: Any) -> tuple[int, str]:
        """Serve ``path`` as ``name`` and send play_media. Returns (record mark, url)."""
        url = self.srv.add_file(name, path, content_type)
        return self.play(url, content_type, name=name, **kwargs)

    def play(self, url: str, content_type: str, *, name: str, **kwargs: Any) -> tuple[int, str]:
        self._last_video_info.clear()  # report videoInfo again for the new item
        mark = self.rec.mark()
        kwargs.setdefault("stream_type", "BUFFERED")
        kwargs.setdefault("title", name)
        self.rec.add(
            "load",
            name=name,
            ctype=content_type,
            **{
                k: (mask_secrets(str(v), self.rec.secrets) if k == "subtitles" else v)
                for k, v in kwargs.items()
            },
        )
        self.mc.play_media(url, content_type, **kwargs)
        return mark, url

    def poll_time(self, timeout: float = 3.0) -> float | None:
        """Ask the receiver for a fresh status and return its ``currentTime``."""
        before = self._status_counter
        self.mc.update_status()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._status_counter > before:
                break
            time.sleep(0.05)
        status = self.mc.status
        return None if status is None else status.current_time

    def observe(
        self,
        name: str,
        mark: int,
        seconds: float,
        *,
        sample_every: float = 2.0,
        ready_timeout: float = 25.0,
    ) -> dict[str, Any]:
        """Watch a load for ``seconds``: time to PLAYING, current_time progress, failures."""
        rec = self.rec
        # Wait for PLAYING, but give up early on a failure signal (LOAD_FAILED or IDLE/ERROR).
        first = rec.wait_for(
            lambda r: (
                r.kind == "load_failed"
                or (
                    r.kind == "status"
                    and (r.data.get("state") == "PLAYING" or r.data.get("idle") == "ERROR")
                )
            ),
            ready_timeout,
            mark=mark,
        )
        playing = first if first is not None and first.data.get("state") == "PLAYING" else None
        start = time.monotonic()
        t_playing = None
        if playing is not None and mark < len(rec.records):
            t_playing = round(playing.t - rec.records[mark].t, 3)  # records[mark] is the load
        times: list[float] = []
        while time.monotonic() - start < seconds:
            time.sleep(sample_every)
            value = self.poll_time()
            if value is not None:
                times.append(round(value, 2))
        recs = rec.since(mark)
        if self.server is not None and playing is None and not self.server.requests_for(name, mark):
            rec.add(
                "NO_DEVICE_REQUEST",
                hint=f"the device never fetched {name}: a host firewall probably drops TCP "
                f"{self.server.port} from {self.info.host} (ufw: sudo ufw allow from "
                f"{self.info.host} to any port {self.server.port} proto tcp)",
            )
        failed = [r for r in recs if r.kind == "load_failed"]
        statuses = [r for r in recs if r.kind == "status"]
        last = statuses[-1].data if statuses else {}
        # Only the final status decides; earlier IDLE reasons belong to the replaced item.
        idle = last.get("idle") if last.get("state") == "IDLE" else None
        earlier_idle = sorted({r.data["idle"] for r in statuses if r.data.get("idle")})
        advanced = len(times) >= 2 and times[-1] - times[0] >= 0.5 * (len(times) - 1) * sample_every
        reqs = self.server.requests_for(name, mark) if self.server else []
        out = {
            "name": name,
            "reached_playing": playing is not None,
            "t_to_playing": t_playing,
            "times": times,
            "advanced": advanced,
            "last_state": last.get("state"),
            "duration": last.get("dur"),
            "idle_reason": idle,
            "idle_reasons_seen": earlier_idle,
            "load_failed": failed[-1].data["code"] if failed else None,
            "error_codes": sorted(
                {
                    r.data["data"].get("detailedErrorCode")
                    for r in recs
                    if r.kind == "raw_in" and r.data.get("type") == "ERROR"
                }
                - {None}
            ),
            "device_http_requests": len(reqs),
            "device_bytes": sum(int(r.data.get("sent") or 0) for r in reqs),
        }
        out["verdict"] = verdict(
            reached_playing=out["reached_playing"],
            advanced=advanced,
            load_failed=out["load_failed"],
            idle_reason=idle,
        )
        rec.add("observed", **out)
        return out

    def settle(self, seconds: float = 2.0) -> None:
        time.sleep(seconds)


def banner(kind: str, text: str) -> None:
    log.info("=" * 8 + " %s: %s", kind, text)


# --------------------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------------------


def need(name: str) -> Path:
    path = SPIKE_MEDIA / name
    if not path.exists():
        sys.exit(f"{path.name} missing: run 'spike_cast.py prepare' first")
    return path


def scenario_info(s: Session, args: argparse.Namespace) -> None:
    host = s.info.host
    s.rec.add("eureka_info", **device_extra_info(host))
    with contextlib.suppress(Exception):
        zc = s.zconf
        for service in s.info.services:
            svc_name = getattr(service, "name", None)
            if svc_name:
                info = zc.get_service_info("_googlecast._tcp.local.", svc_name, 3000)
                if info is not None:
                    props = {
                        (k.decode() if isinstance(k, bytes) else k): (
                            v.decode("utf-8", "replace") if isinstance(v, bytes) else v
                        )
                        for k, v in info.properties.items()
                    }
                    for hidden in ("bs", "id", "cd"):  # BSSID/ids: not needed
                        props.pop(hidden, None)
                    s.rec.add("mdns_txt", **props)
    status = s.cast.status
    s.rec.add(
        "receiver_status",
        app_id=status.app_id,
        app=status.display_name,
        standby=status.is_stand_by,
        volume=status.volume_level,
        volume_type=status.volume_control_type,
        namespaces=status.namespaces,
    )


def scenario_basic(s: Session, args: argparse.Namespace) -> None:
    banner(
        "LOOK",
        "720p test pattern with a running clock and a 440 Hz tone; then pause, "
        "resume, seek to ~40 s, stop",
    )
    mark, _ = s.load("s720.mp4", need("s720.mp4"), "video/mp4")
    result = s.observe("s720.mp4", mark, 8)
    mc = s.mc
    st = mc.status
    s.rec.add(
        "supports",
        pause=st.supports_pause,
        seek=st.supports_seek,
        skip_fwd=st.supports_skip_forward,
        skip_back=st.supports_skip_backward,
        volume=st.supports_stream_volume,
        mute=st.supports_stream_mute,
        queue_next=st.supports_queue_next,
        raw=st.supported_media_commands,
    )
    if not result["reached_playing"]:
        return
    t0 = s.rec.mark()
    t_cmd = time.monotonic()
    mc.pause()
    paused = s.rec.wait_for(
        lambda r: r.kind == "status" and r.data["state"] == "PAUSED", 8, mark=t0
    )
    s.rec.add(
        "step", name="pause", ok=paused is not None, ms=round((time.monotonic() - t_cmd) * 1000)
    )
    time.sleep(2)
    frozen_a = s.poll_time()
    time.sleep(2)
    frozen_b = s.poll_time()
    s.rec.add(
        "step",
        name="paused_time_frozen",
        a=frozen_a,
        b=frozen_b,
        ok=frozen_a is not None and frozen_b is not None and abs(frozen_b - frozen_a) < 0.2,
    )
    t0 = s.rec.mark()
    t_cmd = time.monotonic()
    mc.play()
    playing = s.rec.wait_for(
        lambda r: r.kind == "status" and r.data["state"] == "PLAYING", 8, mark=t0
    )
    s.rec.add(
        "step", name="resume", ok=playing is not None, ms=round((time.monotonic() - t_cmd) * 1000)
    )
    time.sleep(2)
    before = s.rec.mark()
    t_cmd = time.monotonic()
    mc.seek(40)
    seeked = s.rec.wait_for(
        lambda r: r.kind == "status" and r.data["state"] == "PLAYING" and (r.data["ct"] or 0) >= 39,
        12,
        mark=before,
    )
    s.rec.add(
        "step",
        name="seek_to_40",
        ok=seeked is not None,
        ms=round((time.monotonic() - t_cmd) * 1000),
        states=[(r.data["state"], r.data["ct"]) for r in s.rec.since(before, "status")],
    )
    time.sleep(3)
    s.rec.add("step", name="time_after_seek", ct=s.poll_time())
    reqs = s.srv.requests_for("s720.mp4") if s.srv else []
    s.rec.add(
        "range_pattern",
        ranges=[(r.data["method"], r.data["range"], r.data["status"]) for r in reqs],
    )
    before = s.rec.mark()
    mc.seek(85)  # near the end of the 90 s clip, to see FINISHED after the last seconds
    banner("INFO", "seeked to 85 s of 90; waiting for end of media (idle reason)")
    s.rec.wait_for(lambda r: r.kind == "status" and r.data["state"] == "IDLE", 20, mark=before)
    s.rec.add(
        "step",
        name="end_of_media",
        states=[
            (r.data["state"], r.data["idle"], r.data["ct"]) for r in s.rec.since(before, "status")
        ],
    )


SUB_VARIANTS = ("a", "b", "c", "d", "e")


def scenario_subs(s: Session, args: argparse.Namespace) -> None:
    media = need("s720.mp4")
    variants = [v for v in SUB_VARIANTS if args.variant in ("all", v)]
    hold = args.hold
    descr = {
        "a": "play_media(subtitles=...) only; no extra command. Do subtitles '[A] ...' appear?",
        "b": "play_media(subtitles=) then update_status() + enable_subtitle(1); '[B] ...' shown?",
        "c": "variant A load, then EDIT_TRACKS_INFO with textTrackStyle: big yellow text, black "
        "outline, translucent box. Does '[C] ...' change style?",
        "d": "raw LOAD with textTrackStyle in the load payload (big yellow) and activeTrackIds. "
        "Does '[D] ...' appear in the custom style?",
        "e": "like A but the VTT is served WITHOUT CORS headers. Do '[E] ...' appear?",
    }
    for v in variants:
        name_vtt = f"sub_{v}.vtt"
        cors = v != "e"
        s.srv.add_text(
            name_vtt, format_vtt(spike_cues(v.upper(), 60)), "text/vtt; charset=utf-8", cors=cors
        )
        vtt_url = s.srv.url(name_vtt)
        banner("LOOK", f"variant {v}: {descr[v]}")
        s.rec.add("variant", v=v, what=descr[v])
        mc = s.mc
        if v in ("a", "b", "c", "e"):
            mark, _ = s.load(
                "s720.mp4",
                media,
                "video/mp4",
                subtitles=vtt_url,
                subtitles_lang="en-US",
                subtitles_mime="text/vtt",
                subtitle_id=1,
            )
        else:  # d: raw load
            name = "s720.mp4"
            url = s.srv.url(name)
            mark = s.rec.mark()
            msg = {
                "type": "LOAD",
                "media": {
                    "contentId": url,
                    "streamType": "BUFFERED",
                    "contentType": "video/mp4",
                    "metadata": {"metadataType": 0, "title": "variant d"},
                    "tracks": [
                        {
                            "trackId": 1,
                            "trackContentId": vtt_url,
                            "type": "TEXT",
                            "subtype": "SUBTITLES",
                            "language": "en-US",
                            "name": "English",
                            "trackContentType": "text/vtt",
                        }
                    ],
                    "textTrackStyle": text_track_style(),
                },
                "autoplay": True,
                "currentTime": 0,
                "activeTrackIds": [1],
            }
            mc.send_message(msg, inc_session_id=True)
        reached = s.rec.wait_for(
            lambda r: r.kind == "status" and r.data["state"] == "PLAYING", 30, mark=mark
        )
        time.sleep(3)
        after_load = mc.status
        s.rec.add(
            "subs_after_load",
            v=v,
            playing=reached is not None,
            active=list(after_load.current_subtitle_tracks or []),
            tracks=[
                (t.get("trackId"), t.get("trackContentType"))
                for t in (after_load.subtitle_tracks or [])
            ],
            vtt_fetched=len(s.srv.requests_for(name_vtt, mark)),
            vtt_requests=[
                (r.data["method"], r.data["status"]) for r in s.srv.requests_for(name_vtt, mark)
            ],
        )
        if v == "b":
            mc.update_status()
            time.sleep(1.5)
            s.rec.add(
                "subs_after_update_status", active=list(mc.status.current_subtitle_tracks or [])
            )
            done = threading.Event()
            result: dict[str, Any] = {}

            def cb(
                ok: bool,
                response: Any,
                done: threading.Event = done,
                result: dict[str, Any] = result,
            ) -> None:
                result.update(ok=ok, response=response)
                done.set()

            mc.send_message(
                edit_tracks_message(mc.status.media_session_id, active_track_ids=[1]),
                inc_session_id=True,
                callback_function=cb,
            )
            done.wait(8)
            s.rec.add("enable_subtitle_result", **result)
            time.sleep(2)
            s.rec.add(
                "subs_after_enable",
                active=list(mc.status.current_subtitle_tracks or []),
                vtt_requests=[
                    (r.data["method"], r.data["status"]) for r in s.srv.requests_for(name_vtt, mark)
                ],
            )
        if v == "c":
            done = threading.Event()
            result = {}

            def cb_c(
                ok: bool,
                response: Any,
                done: threading.Event = done,
                result: dict[str, Any] = result,
            ) -> None:
                result.update(ok=ok, response=response)
                done.set()

            mc.send_message(
                edit_tracks_message(mc.status.media_session_id, style=text_track_style()),
                inc_session_id=True,
                callback_function=cb_c,
            )
            done.wait(8)
            s.rec.add("style_edit_result", **result)
        banner("LOOK", f"variant {v} now showing for {hold:.0f} s: {descr[v]}")
        time.sleep(hold)
        s.rec.add("variant_end", v=v, active=list(mc.status.current_subtitle_tracks or []))


def _statuses(s: Session, mark: int) -> list[dict[str, Any]]:
    return [{"t": r.t, **r.data} for r in s.rec.since(mark, "status")]


def _report_transitions(s: Session, label: str, mark: int) -> None:
    trs = summarize_transitions(_statuses(s, mark))
    s.rec.add(
        "transitions",
        label=label,
        seq=[(t.state, t.idle_reason, t.content, t.count, t.first_t) for t in trs],
    )


def scenario_idle(s: Session, args: argparse.Namespace) -> None:
    a, b = need("short_a.mp4"), need("short_b.mp4")
    mc = s.mc

    banner("INFO", "1. load A, wait until PLAYING, then load B over it (spurious IDLE?)")
    mark_a, _ = s.load("short_a.mp4", a, "video/mp4")
    s.rec.wait_for(lambda r: r.kind == "status" and r.data["state"] == "PLAYING", 30, mark=mark_a)
    time.sleep(2)
    mark_b, _ = s.load("short_b.mp4", b, "video/mp4")
    s.rec.wait_for(
        lambda r: (
            r.kind == "status" and r.data["state"] == "PLAYING" and r.data["cid"] == "short_b.mp4"
        ),
        30,
        mark=mark_b,
    )
    _report_transitions(s, "load_B_over_A", mark_b)

    banner("INFO", "2. let B play to the end of the 8 s clip: idle reason?")
    mark_end = s.rec.mark()
    end = s.rec.wait_for(
        lambda r: r.kind == "status" and r.data["state"] == "IDLE", 20, mark=mark_end
    )
    s.rec.add(
        "end_of_media",
        idle=None if end is None else end.data["idle"],
        ct=None if end is None else end.data["ct"],
        msid=None if end is None else end.data["msid"],
    )
    time.sleep(2)
    _report_transitions(s, "end_of_B", mark_end)

    banner("INFO", "3. load A again then stop(): idle reason?")
    mark3, _ = s.load("short_a.mp4", a, "video/mp4")
    s.rec.wait_for(lambda r: r.kind == "status" and r.data["state"] == "PLAYING", 30, mark=mark3)
    time.sleep(2)
    mark_stop = s.rec.mark()
    mc.stop()
    time.sleep(3)
    _report_transitions(s, "after_stop", mark_stop)
    s.rec.add(
        "after_stop_status",
        state=mc.status.player_state,
        idle=mc.status.idle_reason,
        msid=mc.status.media_session_id,
    )

    banner("INFO", "4. load A, then load a URL that returns 404: error reporting")
    mark4, _ = s.load("short_a.mp4", a, "video/mp4")
    s.rec.wait_for(lambda r: r.kind == "status" and r.data["state"] == "PLAYING", 30, mark=mark4)
    bad_mark = s.rec.mark()
    s.play(s.srv.url("does_not_exist.mp4"), "video/mp4", name="does_not_exist.mp4")
    time.sleep(10)
    _report_transitions(s, "load_404", bad_mark)
    s.rec.add("load_404_result", load_failed=[r.data for r in s.rec.since(bad_mark, "load_failed")])

    banner("INFO", "5. HEVC file (unsupported on Gen1?): error reporting")
    hevc = FIXTURES / "video_hevc_8bit.mp4"
    if hevc.exists():
        mark5, _ = s.load("hevc.mp4", hevc, "video/mp4")
        time.sleep(10)
        _report_transitions(s, "load_hevc", mark5)
        s.rec.add(
            "load_hevc_result", load_failed=[r.data for r in s.rec.since(mark5, "load_failed")]
        )


def scenario_takeover(s: Session, args: argparse.Namespace) -> None:
    import pychromecast

    mc = s.mc
    banner(
        "LOOK",
        "720p pattern plays, then a second sender launches the YouTube receiver on "
        "the TV (the picture changes to the YouTube splash)",
    )
    mark, _ = s.load("s720.mp4", need("s720.mp4"), "video/mp4")
    s.observe("s720.mp4", mark, 6)
    other = pychromecast.get_chromecast_from_cast_info(s.info, s.zconf)
    if args.same_sender_id:
        banner("INFO", "second client keeps pychromecast's default sender id 'sender-0'")
    else:
        # pychromecast always connects as 'sender-0'; two clients with the same id evict each
        # other, so give the simulated second sender (a phone) its own id.
        other.socket_client.source_id = "sender-spike2"
    try:
        other.wait(timeout=15)
        s.rec.add("other_sender", action="connected", app_id=other.app_id)
        take = s.rec.mark()
        s.rec.add("other_sender", action="start_app_requested", app_id=YOUTUBE_APP_ID)
        other.start_app(YOUTUBE_APP_ID)
        s.rec.add("other_sender", action="start_app_returned", app_id=YOUTUBE_APP_ID)
        time.sleep(8)
        s.rec.add(
            "after_takeover",
            app_id=s.cast.app_id,
            app=s.cast.app_display_name,
            media_session=mc.status.media_session_id,
            state=mc.status.player_state,
            idle=mc.status.idle_reason,
        )
        _report_transitions(s, "takeover", take)
        # old controller: what happens when we still send commands?
        t_cmd = time.monotonic()
        try:
            mc.pause(timeout=5)
            s.rec.add("old_controller_pause", ok=True, ms=round((time.monotonic() - t_cmd) * 1000))
        except Exception as exc:
            s.rec.add(
                "old_controller_pause",
                ok=False,
                error=type(exc).__name__,
                ms=round((time.monotonic() - t_cmd) * 1000),
            )
        # 1. plain play_media while the other app is in front
        back = s.rec.mark()
        mark2, _ = s.load("s720.mp4", need("s720.mp4"), "video/mp4")
        again = s.observe("s720.mp4", mark2, 4, ready_timeout=12)
        s.rec.add("take_back_plain_load", verdict=again["verdict"], app_id=s.cast.app_id)
        _report_transitions(s, "take_back_plain_load", back)
        # 2. launch our receiver explicitly, then load
        back = s.rec.mark()
        t_cmd = time.monotonic()
        s.cast.start_app(DMR_APP_ID)
        s.rec.add(
            "start_app_dmr", app_id=s.cast.app_id, ms=round((time.monotonic() - t_cmd) * 1000)
        )
        mark3, _ = s.load("s720.mp4", need("s720.mp4"), "video/mp4")
        again = s.observe("s720.mp4", mark3, 6, ready_timeout=20)
        s.rec.add("take_back_start_app_then_load", verdict=again["verdict"], app_id=s.cast.app_id)
        _report_transitions(s, "take_back_start_app_then_load", back)
    finally:
        with contextlib.suppress(Exception):
            other.disconnect(timeout=5)


def scenario_watch(s: Session, args: argparse.Namespace) -> None:
    mark, _ = s.load("s720.mp4", need("s720.mp4"), "video/mp4")
    banner(
        "DO",
        f"watching for {args.seconds} s: use another sender (phone Cast button / "
        "YouTube), the TV remote (HDMI-CEC pause) etc. and note what you did and when",
    )
    end = time.monotonic() + args.seconds
    while time.monotonic() < end:
        time.sleep(5)
        s.poll_time()
    _report_transitions(s, "watch", mark)


def _play_probe(
    s: Session, name: str, path: Path, ctype: str, seconds: float = 10
) -> dict[str, Any]:
    mark, _ = s.load(name, path, ctype)
    result = s.observe(name, mark, seconds)
    reqs = s.srv.requests_for(name, mark) if s.srv else []
    s.rec.add(
        "probe_requests",
        name=name,
        requests=[
            (r.data["method"], r.data["range"], r.data["status"], r.data.get("sent")) for r in reqs
        ][:12],
    )
    return result


def scenario_ac3(s: Session, args: argparse.Namespace) -> None:
    banner(
        "LISTEN",
        "ac3_stereo.mp4 then ac3_51.mp4: 720p pattern + 440 Hz tone. Is the audio "
        "audible, is the picture shown?",
    )
    for name in ("ac3_stereo.mp4", "ac3_51.mp4"):
        banner("LISTEN", f"now playing {name}")
        _play_probe(s, name, need(name), "video/mp4", 10)


def scenario_mkv(s: Session, args: argparse.Namespace) -> None:
    banner(
        "LOOK",
        "mkv_h264_aac.mkv (H.264+AAC in Matroska, served as video/x-matroska), then "
        "the same streams remuxed to MP4. Is a picture shown for each?",
    )
    _play_probe(s, "mkv_h264_aac.mkv", need("mkv_h264_aac.mkv"), "video/x-matroska", 10)
    _play_probe(s, "mkv_remux.mp4", need("mkv_remux.mp4"), "video/mp4", 10)


def scenario_growing(s: Session, args: argparse.Namespace) -> None:
    ffmpeg = need_tool("ffmpeg")
    banner(
        "LOOK",
        "fragmented MP4 produced live by ffmpeg -re (40 s): chunked (no length) then "
        "fake Content-Length with ranges. Does it play? Can it seek?",
    )
    for mode in ("chunked", "fakelen"):
        out = SPIKE_MEDIA / f"growing_{mode}.mp4"
        source = start_growing(ffmpeg, need("s720.mp4"), out, mode)
        s.growing.append(source)
        name = f"growing_{mode}.mp4"
        url = s.srv.add_growing(name, source, "video/mp4")
        time.sleep(1.5)  # let ffmpeg write the init segment
        mark, _ = s.play(url, "video/mp4", name=name)
        result = s.observe(name, mark, 14)
        st = s.mc.status
        s.rec.add(
            "growing_status",
            mode=mode,
            duration=st.duration,
            supports_seek=st.supports_seek,
            supports_pause=st.supports_pause,
            ffmpeg_running=not source.finished(),
            file_bytes=out.stat().st_size if out.exists() else None,
            verdict=result["verdict"],
        )
        if result["reached_playing"]:
            before = s.rec.mark()
            try:
                s.mc.seek(8, timeout=8)
            except Exception as exc:
                s.rec.add("growing_seek", ok=False, error=type(exc).__name__)
            time.sleep(5)
            s.rec.add(
                "growing_seek",
                states=[
                    (r.data["state"], r.data["ct"], r.data["idle"])
                    for r in s.rec.since(before, "status")
                ][:8],
            )
        s.rec.add(
            "growing_requests",
            mode=mode,
            requests=[
                (
                    r.data["method"],
                    r.data["range"],
                    r.data["status"],
                    r.data.get("sent"),
                    r.data.get("declared"),
                    r.data.get("aborted_by_client"),
                )
                for r in s.srv.requests_for(name, mark)
            ][:16],
        )
        with contextlib.suppress(Exception):
            s.mc.stop(timeout=5)
        kill_group(source.proc)
        time.sleep(2)


M21_AUDIO: dict[str, tuple[str, list[str]]] = {
    # key -> (file name, ffmpeg audio args); the container follows the suffix
    "aac": ("m21_aac.mp4", ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]),
    "tsaac": ("m21_tsaac.ts", ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]),
    "ac3": ("m21_ac3.mkv", ["-c:a", "ac3", "-b:a", "192k", "-ac", "2"]),
    "eac3": ("m21_eac3.mkv", ["-c:a", "eac3", "-b:a", "192k", "-ac", "2"]),
}
M21_SECONDS = 60
M21_PRODUCER_ARGS: dict[str, list[str]] = {"re": ["-re"], "x3": ["-readrate", "3"], "fast": []}


def m21_source_command(ffmpeg: str, key: str, out: Path) -> list[str]:
    """A 60 s 720p30 H.264 source with the audio codec / container under test (M2.1)."""
    name, audio = M21_AUDIO[key]
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        *_lavfi_video("1280x720", 30, M21_SECONDS),
        *_lavfi_audio(M21_SECONDS),
        *_X264, "-profile:v", "high", "-level:v", "4.0", *audio,
        "-t", str(M21_SECONDS), "--", str(out / name),
    ]  # fmt: skip


def m21_remux_command(
    ffmpeg: str, key: str, source: Path, output: Path, producer: str
) -> list[str]:
    """The product remux command (fragmented, as M2.5 will run it) plus a producer speed."""
    from chromecastplaylist.core.models import PlayMode, PlayPlan
    from chromecastplaylist.core.transcode import build_remux_command

    plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    codec = {"aac": "aac", "tsaac": "aac", "ac3": "ac3", "eac3": "eac3"}[key]
    argv = build_remux_command(
        ffmpeg, source, output, plan, audio_source_codec=codec, fragmented=True
    )
    at = argv.index("-protocol_whitelist")
    return [*argv[:at], *M21_PRODUCER_ARGS[producer], *argv[at:]]


def scenario_growing2(s: Session, args: argparse.Namespace) -> None:
    """M2.1: one growing-file trial: source x serving mode x producer speed, then seeks."""
    ffmpeg = need_tool("ffmpeg")
    SPIKE_MEDIA.mkdir(parents=True, exist_ok=True)
    name_src, _ = M21_AUDIO[args.source]
    src = SPIKE_MEDIA / name_src
    if not src.exists():
        run_logged(m21_source_command(ffmpeg, args.source, SPIKE_MEDIA))
    out = SPIKE_MEDIA / f"m21_{args.source}_{args.mode}_{args.producer}.mp4"
    out.unlink(missing_ok=True)
    declared = args.declared or int(src.stat().st_size * args.est_factor)
    argv = m21_remux_command(ffmpeg, args.source, src, out, args.producer)
    if args.force_delay_moov and "delay_moov" not in " ".join(argv):
        at = argv.index("-movflags") + 1
        argv[at] += "+delay_moov"
    banner("LOOK", f"M2.1 trial {args.source}/{args.mode}/{args.producer}: does it play, seek?")
    s.rec.add(
        "trial",
        source=args.source,
        mode=args.mode,
        producer=args.producer,
        source_bytes=src.stat().st_size,
        declared=declared,
        est_factor=args.est_factor,
        wait=args.wait,
        delay_moov="delay_moov" in " ".join(argv),
        movflags=argv[argv.index("-movflags") + 1],
    )
    from chromecastplaylist.core.logging import log_ffmpeg_command

    log_ffmpeg_command(log, argv)
    t_spawn = time.monotonic()
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True)
    source = GrowingSource(out, proc, args.mode, declared, args.wait)
    s.growing.append(source)
    name = out.name
    first_bytes = None
    while not args.early_load and time.monotonic() - t_spawn < 30 and not source.finished():
        if out.exists() and out.stat().st_size > 0:
            first_bytes = round(time.monotonic() - t_spawn, 3)
            break
        time.sleep(0.02)
    s.rec.add(
        "first_bytes",
        after_spawn_s=first_bytes,
        file_bytes=out.stat().st_size if out.exists() else None,
        ffmpeg_running=not source.finished(),
    )
    if args.mode == "static":  # control: complete fragmented file, Content-Length + Range
        kill_group_wait = proc.wait(120)
        s.rec.add("static_ready", ffmpeg_rc=kill_group_wait, bytes=out.stat().st_size)
        url = s.srv.add_file(name, out, "video/mp4")
    else:
        url = s.srv.add_growing(name, source, "video/mp4")
    mark, _ = s.play(url, "video/mp4", name=name)
    s.rec.add(
        "at_load",
        t_since_spawn=round(time.monotonic() - t_spawn, 3),
        file_bytes=out.stat().st_size if out.exists() else None,
    )
    result = s.observe(name, mark, args.seconds)
    st = s.mc.status
    s.rec.add(
        "growing_status",
        duration=st.duration if st else None,
        supports_seek=st.supports_seek if st else None,
        file_bytes=out.stat().st_size if out.exists() else None,
        ffmpeg_running=not source.finished(),
        verdict=result["verdict"],
    )
    for target in args.seek_to if result["reached_playing"] else []:
        before = s.rec.mark()
        written_now = out.stat().st_size
        try:
            s.mc.seek(target, timeout=8)
            err = None
        except Exception as exc:
            err = type(exc).__name__
        s.rec.add(
            "seek",
            target=target,
            error=err,
            file_bytes=written_now,
            ffmpeg_running=not source.finished(),
        )
        time.sleep(args.seek_window)
        s.poll_time()
        s.rec.add(
            "seek_result",
            target=target,
            states=[
                (r.data["state"], r.data["ct"], r.data["idle"])
                for r in s.rec.since(before, "status")
            ][:14],
            requests=[
                (
                    r.data["method"],
                    r.data["range"],
                    r.data["status"],
                    r.data.get("sent"),
                    r.data.get("content_range") or r.data.get("declared"),
                    r.data.get("aborted_by_client"),
                )
                for r in s.srv.requests_for(name, before)
            ][:16],
        )
    for target in args.restart_to if result["reached_playing"] else []:
        # seek by restart: kill the job, start a new one at -ss, load a new URL on the device
        kill_group(source.proc)
        out2 = SPIKE_MEDIA / f"{out.stem}_ss{int(target)}.mp4"
        out2.unlink(missing_ok=True)
        argv2 = m21_remux_command(ffmpeg, args.source, src, out2, args.producer)
        argv2[argv2.index("-protocol_whitelist") : argv2.index("-protocol_whitelist")] = [
            "-ss",
            str(target),
        ]
        if args.force_delay_moov and "delay_moov" not in " ".join(argv2):
            argv2[argv2.index("-movflags") + 1] += "+delay_moov"
        t0 = time.monotonic()
        proc2 = subprocess.Popen(argv2, stdin=subprocess.DEVNULL, start_new_session=True)
        source = GrowingSource(out2, proc2, args.mode, declared, args.wait)
        s.growing.append(source)
        while time.monotonic() - t0 < 30 and not source.finished():
            if out2.exists() and out2.stat().st_size > 0:
                break
            time.sleep(0.02)
        first2 = round(time.monotonic() - t0, 3)
        url2 = s.srv.add_growing(out2.name, source, "video/mp4")
        mark2, _ = s.play(url2, "video/mp4", name=out2.name)
        load_at = round(time.monotonic() - t0, 3)
        res2 = s.observe(out2.name, mark2, args.seek_window)
        total = None if res2["t_to_playing"] is None else round(load_at + res2["t_to_playing"], 3)
        s.rec.add(
            "restart_result",
            target=target,
            first_bytes_s=first2,
            load_at_s=load_at,
            t_to_playing=res2["t_to_playing"],
            decision_to_playing_s=total,
            times=res2["times"],
            duration=res2["duration"],
            verdict=res2["verdict"],
        )
        name = out2.name
    s.rec.add(
        "trial_requests",
        requests=[
            (
                r.data["method"],
                r.data["range"],
                r.data["status"],
                r.data.get("sent"),
                r.data.get("content_range") or r.data.get("declared"),
                r.data.get("aborted_by_client"),
                round(r.t, 1),
            )
            for r in s.srv.requests_for(name, mark)
        ][:40],
        final_file_bytes=out.stat().st_size,
        ffmpeg_done=source.finished(),
    )
    with contextlib.suppress(Exception):
        s.mc.stop(timeout=5)
    kill_group(source.proc)
    time.sleep(2)


# --------------------------------------------------------------------------------------
# M2.5 device round: the product growing-file server and start_growing (growing5)
# --------------------------------------------------------------------------------------

M25_OUT = SPIKE_MEDIA / "m25"
M25_CASES = ("start", "abort", "live")


class LoopThread:
    """An asyncio loop in a background thread; ``run`` blocks the caller until a coroutine ends."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="m25-loop", daemon=True)
        self._thread.start()

    def run(self, coro: Any, timeout: float = 60.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=10)
        if not self._thread.is_alive():
            self.loop.close()


def product_media_server(rec: Recorder, bind_ip: str, device_ip: str, port: int) -> Any:
    """The product ``core.server.MediaServer`` with a request log in the spike's record format."""
    from chromecastplaylist.core.net import PortRange
    from chromecastplaylist.core.server import MediaServer as ProductServer

    ids = iter(range(1, 1_000_000))

    class LoggedServer(ProductServer):
        def __init__(self) -> None:
            super().__init__(bind_ip, PortRange(port, port), allowed_ips=[device_ip])
            self.rec = rec
            self.names: dict[str, str] = {}

        requests_for = MediaServer.requests_for  # merges the http_in/http records by id

        def register(self, url: str, name: str) -> str:
            token = url.rsplit("/", 1)[-1]
            rec.add_secret(token)
            self.names[token] = name
            return url

        def drop_streams(self) -> None:
            """Abort every running body's connection; the tokens stay registered."""
            for request, _token in list(self._streaming.values()):
                if request.transport is not None:
                    request.transport.abort()

        async def _serve(self, request: web.Request) -> web.StreamResponse:
            name = self.names.get(request.match_info["token"], "?")
            rid = next(ids)
            rec.add(
                "http_in", id=rid, name=name, method=request.method,
                range=request.headers.get("Range"),
            )  # fmt: skip
            t0 = time.monotonic()
            resp: web.StreamResponse | None = None
            cancelled = False
            try:
                resp = await super()._serve(request)
                return resp
            except asyncio.CancelledError:
                cancelled = True  # the device closed the connection (handler_cancellation)
                raise
            finally:
                transport = request.transport
                writer = getattr(resp, "_payload_writer", None)
                rec.add(
                    "http",
                    id=rid,
                    name=name,
                    status=resp.status if resp is not None else None,
                    sent=getattr(writer, "output_size", None),  # wire bytes, chunk framing incl.
                    secs=round(time.monotonic() - t0, 3),
                    length=resp.headers.get("Content-Length") if resp is not None else None,
                    closed=transport is None or transport.is_closing(),
                    aborted_by_client=cancelled,
                )

    return LoggedServer()


def m25_build(
    ffmpeg: str, job: str, key: str, source: Path, producer: str
) -> tuple[Any, Callable[[Path | None], list[str]]]:
    """(plan, build) for ``start_growing``: the product fragmented command plus a producer speed."""
    from chromecastplaylist.core.models import PlayMode, PlayPlan
    from chromecastplaylist.core.transcode import (
        build_remux_command,
        build_video_transcode_command,
    )

    codec = {"aac": "aac", "tsaac": "aac", "ac3": "ac3", "eac3": "eac3", "mp3": "mp3"}[key]
    if job == "video":
        plan = PlayPlan(
            mode=PlayMode.VIDEO_TRANSCODE, container="mp4", video_index=0, audio_index=1,
            video_codec="h264", reasons=("spike_forced",),
        )  # fmt: skip
    else:
        plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)

    def build(output: Path | None) -> list[str]:
        if job == "video":
            argv = build_video_transcode_command(
                ffmpeg, source, output, plan, audio_source_codec=codec, fragmented=True
            )
        else:
            argv = build_remux_command(
                ffmpeg, source, output, plan, audio_source_codec=codec, fragmented=True
            )
        at = argv.index("-protocol_whitelist")
        return [*argv[:at], *M21_PRODUCER_ARGS[producer], *argv[at:]]

    return plan, build


def _m25_watch_file(rec: Recorder, path: Path, t_spawn: float, limit: float = 30.0) -> None:
    """Record when the growing file first holds more than its 28-byte ``ftyp``."""
    while time.monotonic() - t_spawn < limit:
        size = path.stat().st_size if path.exists() else 0
        if size > 28:
            rec.add("first_bytes", after_spawn_s=round(time.monotonic() - t_spawn, 3), bytes=size)
            return
        time.sleep(0.02)
    rec.add("first_bytes", after_spawn_s=None, bytes=None)


def clock_rate(times: list[float], sample_every: float = 2.0) -> float | None:
    """Receiver seconds per wall second over the samples of ``Session.observe``."""
    if len(times) < 2:
        return None
    return round((times[-1] - times[0]) / ((len(times) - 1) * sample_every), 2)


def m25_requests(srv: Any, name: str, mark: int) -> list[tuple[Any, ...]]:
    return [
        (
            r.data["method"],
            r.data["range"],
            r.data["status"],
            r.data.get("sent"),
            r.data.get("closed"),
            r.data.get("aborted_by_client"),
            round(r.t, 1),
        )
        for r in srv.requests_for(name, mark)
    ][:30]


def scenario_growing5(s: Session, args: argparse.Namespace) -> None:
    """M2.5: the product server (add_growing/add_live) and start_growing on the device."""
    from chromecastplaylist.core.transcode import start_growing

    ffmpeg = need_tool("ffmpeg")
    SPIKE_MEDIA.mkdir(parents=True, exist_ok=True)
    M25_OUT.mkdir(parents=True, exist_ok=True)
    name_src, _ = M21_AUDIO[args.source]
    src = SPIKE_MEDIA / name_src
    if not src.exists():
        run_logged(m21_source_command(ffmpeg, args.source, SPIKE_MEDIA))
    runner = LoopThread()
    srv = product_media_server(s.rec, lan_address_towards(s.info.host), s.info.host, s.port)
    outs: list[Any] = []
    try:
        runner.run(srv.start())
        s.rec.add("server", product=True, port=srv.port, allowed=[s.info.host])

        def begin(label: str) -> tuple[Any, str, int, float]:
            plan, build = m25_build(ffmpeg, args.job, args.source, src, args.producer)
            out_dir = M25_OUT
            if args.case == "live":  # the product fallback: the temp output cannot be created
                blocker = M25_OUT / "not-a-dir"
                blocker.write_text("blocks the output directory\n")
                out_dir = blocker / "sub"
            t_spawn = time.monotonic()
            out = runner.run(start_growing(plan, build, out_dir=out_dir))
            outs.append(out)
            started = round(time.monotonic() - t_spawn, 3)
            name = f"m25_{label}_{args.source}_{args.job}_{'live' if out.live else 'file'}.mp4"
            if out.live:
                url = srv.register(srv.add_live(out.job.chunks(), "video/mp4", out.done), name)
            else:
                url = srv.register(srv.add_growing(out.job.output, "video/mp4", out.done), name)
                threading.Thread(
                    target=_m25_watch_file, args=(s.rec, out.job.output, t_spawn), daemon=True
                ).start()
            movflags = out.job.argv[out.job.argv.index("-movflags") + 1]
            s.rec.add(
                "growing_started", label=label, live=out.live, start_growing_s=started,
                movflags=movflags, delay_moov="delay_moov" in movflags,
            )  # fmt: skip
            mark, _ = s.play(url, "video/mp4", name=name)
            load_at = round(time.monotonic() - t_spawn, 3)
            s.rec.add("at_load", t_since_spawn=load_at)
            return out, name, mark, load_at

        def result(label: str, out: Any, name: str, mark: int, load_at: float) -> dict[str, Any]:
            res = s.observe(name, mark, args.seconds)
            spawn_to = (
                None if res["t_to_playing"] is None else round(load_at + res["t_to_playing"], 3)
            )
            summary = {
                "label": label,
                "live": out.live,
                "spawn_to_playing_s": spawn_to,
                "times": res["times"],
                "clock_rate": clock_rate(res["times"]),
                "verdict": res["verdict"],
                "duration": res["duration"],
                "idle_reasons_seen": res["idle_reasons_seen"],
                "error_codes": res["error_codes"],
                "job_running": out.job.running,
                "requests": m25_requests(srv, name, mark),
            }
            s.rec.add("m25_result", **summary)
            return summary

        banner("LOOK", f"M2.5 {args.case}: {args.source}/{args.job}/{args.producer}")
        out, name, mark, load_at = begin(args.case)
        first = result(args.case, out, name, mark, load_at)
        if (args.case == "live" or (args.case == "start" and args.drop)) and first[
            "verdict"
        ] == "PLAYING":
            before = s.rec.mark()
            if args.drop:  # a network blip: cut the TCP connection, the job keeps running
                runner.loop.call_soon_threadsafe(srv.drop_streams)
                s.rec.add("dropped", job_running=out.job.running)
            else:  # a seek, which may make the device re-request (the pipe then gives 410)
                try:
                    s.mc.seek(args.seek_to, timeout=8)
                    err = None
                except Exception as exc:
                    err = type(exc).__name__
                s.rec.add("seek", target=args.seek_to, error=err)
            after = s.observe(name, before, args.after)
            s.rec.add(
                "live_second_request",
                requests=m25_requests(srv, name, before),
                statuses=[
                    (r.data["state"], r.data["ct"], r.data["idle"])
                    for r in s.rec.since(before, "status")
                ][:20],
                times=after["times"],
                clock_rate=clock_rate(after["times"]),
                verdict=after["verdict"],
                error_codes=after["error_codes"],
            )
        if args.case == "abort" and first["verdict"] == "PLAYING":
            before = s.rec.mark()
            if args.how == "kill":  # ffmpeg dies: done raises TranscodeError
                os.killpg(out.job.pid, signal.SIGKILL)
            else:  # the controller stops the job
                runner.run(out.job.stop())
            s.rec.add(
                "aborted",
                how=args.how,
                file_exists=bool(out.job.output and out.job.output.exists()),
            )
            times: list[float] = []
            end = time.monotonic() + args.after
            while time.monotonic() < end:
                time.sleep(2.0)
                value = s.poll_time()
                times.append(round(value, 2) if value is not None else -1.0)
            recs = s.rec.since(before)
            s.rec.add(
                "abort_result",
                how=args.how,
                done_error=type(out.done.exception()).__name__ if out.done.done() else None,
                times=times,
                transitions=[
                    (t.state, t.idle_reason, t.first_t, t.last_t, t.count)
                    for t in summarize_transitions(
                        r.data | {"t": r.t} for r in recs if r.kind == "status"
                    )
                ][:20],
                statuses=[
                    (r.data["state"], r.data["ct"], r.data["idle"], round(r.t, 1))
                    for r in recs if r.kind == "status"
                ][:30],
                errors=[
                    r.data["data"] for r in recs
                    if r.kind == "raw_in" and r.data.get("type") == "ERROR"
                ][:5],
                load_failed=[r.data for r in recs if r.kind == "load_failed"],
                requests=m25_requests(srv, name, before),
            )  # fmt: skip
            if args.reload:
                out2, name2, mark2, load2 = begin("reload")
                result("reload", out2, name2, mark2, load2)
        with contextlib.suppress(Exception):
            s.mc.stop(timeout=5)
        time.sleep(2)
    finally:
        for out in outs:
            with contextlib.suppress(Exception):
                runner.run(out.job.stop(), timeout=15)
        with contextlib.suppress(Exception):
            runner.run(srv.stop(), timeout=15)
        runner.close()


# --------------------------------------------------------------------------------------
# M2.6 device round: the product RestartingStream (seek by restart) on the device (seek6)
# --------------------------------------------------------------------------------------

M26_OUT = SPIKE_MEDIA / "m26"
M26_CASES = ("seek", "rapid")
# key -> (file name, ffmpeg audio args, GOP in frames at 30 fps, audio codec for the builder)
M26_SOURCES: dict[str, tuple[str, list[str], int, str]] = {
    "aac": ("m21_aac.mp4", M21_AUDIO["aac"][1], 60, "aac"),  # the M2.1/M2.5 source, 2 s GOP
    "aacg10": ("m26_aac_g10.mp4", M21_AUDIO["aac"][1], 300, "aac"),  # 10 s GOP: long pre-roll
    "avimp3": ("m26_mp3_g10.avi", ["-c:a", "libmp3lame", "-b:a", "128k", "-ac", "2"], 300, "mp3"),
}


def m26_source_command(ffmpeg: str, key: str, out: Path) -> list[str]:
    """A 60 s 720p30 H.264 source with a fixed GOP (keyframes at multiples of GOP/30 s)."""
    name, audio, gop, _codec = M26_SOURCES[key]
    x264 = [a for a in _X264 if a not in ("-g", "60")]
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        *_lavfi_video("1280x720", 30, M21_SECONDS),
        *_lavfi_audio(M21_SECONDS),
        *x264, "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        "-profile:v", "high", "-level:v", "4.0", *audio,
        "-t", str(M21_SECONDS), "--", str(out / name),
    ]  # fmt: skip


class SpikeLoader:
    """The one ``CastAdapter`` method ``RestartingStream`` calls, sent through the session.

    Not a second adapter: the session's ``play`` (pychromecast ``play_media``, logged) runs in
    a worker thread, as the product adapter runs its commands in the default executor.
    """

    def __init__(self, s: Any, srv: Any, prefix: str) -> None:
        self.s, self.srv, self.prefix = s, srv, prefix
        self.loads: list[tuple[str, int, float]] = []  # (name, record mark, monotonic time)

    async def load(self, request: Any) -> None:
        name = f"{self.prefix}_{len(self.loads) + 1}.mp4"
        self.srv.register(request.url, name)
        mark, _ = await asyncio.to_thread(self.s.play, request.url, request.content_type, name=name)
        self.loads.append((name, mark, time.monotonic()))


def m26_ffmpeg_alive(out_dir: Path) -> int:
    """ffmpeg processes whose command line holds ``out_dir`` (the stream's jobs)."""
    proc = subprocess.run(
        [need_tool("pgrep"), "-f", "--", str(out_dir)], capture_output=True, text=True, check=False
    )
    return len(proc.stdout.split())


def m26_statuses(s: Any, mark: int) -> list[tuple[Any, ...]]:
    return [
        (
            r.data.get("state"),
            r.data.get("ct"),
            r.data.get("dur"),
            r.data.get("idle"),
            round(r.t, 2),
        )
        for r in s.rec.since(mark, "status")
    ]


def m26_new_item(statuses: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """The statuses of the new load: those after the old item's IDLE (INTERRUPTED), if any."""
    idle = next((i for i, st in enumerate(statuses) if st[0] == "IDLE"), None)
    return statuses if idle is None else statuses[idle + 1 :]


def m26_seeks_sent(s: Any) -> int:
    """Cast ``SEEK`` messages sent in this run (every outgoing media message is logged)."""
    return sum(
        1
        for r in s.rec.since(0, "raw_out")
        if isinstance(r.data.get("data"), dict) and r.data["data"].get("type") == "SEEK"
    )


def m26_wait_end(s: Any, mark: int, limit: float) -> list[float]:
    """Poll ``currentTime`` each 0.5 s until the load is IDLE (FINISHED/ERROR) or ``limit`` s.

    The last value before FINISHED is the output's length as the receiver plays it: it tells
    whether a copy's pre-roll (negative timestamps) is played or hidden.
    """
    times: list[float] = []
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if any(r.data.get("state") == "IDLE" for r in s.rec.since(mark, "status")):
            break
        value = s.poll_time()
        if value is not None and value > 0:
            times.append(round(value, 2))
        time.sleep(0.5)
    return times


def scenario_seek6(s: Session, args: argparse.Namespace) -> None:
    """M2.6: the product ``RestartingStream`` (seek = new job with -ss, new URL, new LOAD)."""
    from chromecastplaylist.core.seek import RestartingStream

    ffmpeg = need_tool("ffmpeg")
    SPIKE_MEDIA.mkdir(parents=True, exist_ok=True)
    M26_OUT.mkdir(parents=True, exist_ok=True)
    name_src, _audio, gop, codec = M26_SOURCES[args.source]
    src = SPIKE_MEDIA / name_src
    if not src.exists():
        run_logged(m26_source_command(ffmpeg, args.source, SPIKE_MEDIA))
    runner = LoopThread()
    srv = product_media_server(s.rec, lan_address_towards(s.info.host), s.info.host, s.port)
    loader = SpikeLoader(s, srv, f"m26_{args.case}_{args.source}_{args.job}")
    plan, build = m25_build(ffmpeg, args.job, codec, src, args.producer)
    stream = RestartingStream(
        loader,  # type: ignore[arg-type]  # only load() is used
        srv, plan, build, content_type="video/mp4", duration=float(M21_SECONDS), out_dir=M26_OUT,
    )  # fmt: skip
    try:
        runner.run(srv.start())
        s.rec.add("server", product=True, port=srv.port, allowed=[s.info.host])
        banner("LOOK", f"M2.6 {args.case}: {args.source}/{args.job}/{args.producer}")
        runner.run(stream.start())
        name, mark, _ = loader.loads[-1]
        first_out = stream.output
        first = s.observe(name, mark, args.seconds)
        s.rec.add("m26_first", verdict=first["verdict"], times=first["times"])
        targets = [args.target] if args.case == "seek" else list(args.targets)
        loads_before = len(loader.loads)
        t_seek = time.monotonic()
        seek_rec_t = s.rec.add("m26_seek_called", targets=targets).t
        if args.case == "seek":
            runner.run(stream.seek(args.target))
        else:  # all at once, as a user dragging the slider

            async def all_at_once() -> None:
                await asyncio.gather(*(stream.seek(t) for t in targets))

            runner.run(all_at_once())
        restart_s = round(time.monotonic() - t_seek, 3)
        name, mark, load_t = loader.loads[-1]
        alive = m26_ffmpeg_alive(M26_OUT)
        files = sorted(p.name for p in M26_OUT.glob("*.mp4"))
        keyframe = (targets[-1] * 30 // gop) * gop / 30  # where a copy remux really starts
        s.rec.add(
            "m26_restarted", targets=targets, restart_call_s=restart_s,
            load_after_seek_s=round(load_t - t_seek, 3), offset=stream.mapper.offset,
            keyframe_before_target=keyframe, preroll_s=round(targets[-1] - keyframe, 3),
            loads_for_the_seeks=len(loader.loads) - loads_before,
            first_job_stopped=bool(first_out and first_out.job.stopped),
            first_job_running=bool(first_out and first_out.job.running),
            ffmpeg_alive=alive, out_files=len(files),
            movflags=stream.output.job.argv[stream.output.job.argv.index("-movflags") + 1]
            if stream.output else None,
        )  # fmt: skip
        after = s.observe(name, mark, args.after)
        new = m26_new_item(m26_statuses(s, mark))
        playing = next((st for st in new if st[0] == "PLAYING"), None)
        ct_first = None if playing is None else playing[1]
        end_times: list[float] = []
        if args.case == "seek" and args.to_end and after["verdict"] == "PLAYING":
            end_times = m26_wait_end(s, s.rec.mark(), args.end_limit)  # not the old INTERRUPTED
        statuses = m26_statuses(s, mark)
        playing_ct = [st[1] for st in statuses if st[0] == "PLAYING" and st[1] is not None]
        last_ct = max(playing_ct) if playing_ct else None
        s.rec.add("m26_statuses", statuses=statuses[:30])  # own record: lines are cut at 1800
        s.rec.add(
            "m26_result",
            case=args.case,
            verdict=after["verdict"],
            seek_to_playing_s=None if playing is None else round(playing[4] - seek_rec_t, 3),
            offset_measured=stream.mapper.offset,
            first_playing_ct=ct_first,
            mapped_first=None if ct_first is None else stream.mapper.to_media(ct_first),
            times=after["times"],
            mapped_times=[stream.mapper.to_media(t) for t in after["times"]],
            clock_rate=clock_rate(after["times"]),
            last_playing_ct=last_ct,
            last_polled_ct_before_end=end_times[-1] if end_times else None,
            polled_to_end=end_times[-6:],
            output_length_if_preroll_hidden=round(M21_SECONDS - targets[-1], 3),
            output_length_if_preroll_shown=round(M21_SECONDS - keyframe, 3),
            final_state=statuses[-1][:4] if statuses else None,
            error_codes=after["error_codes"],
            requested=sorted({r.data["name"] for r in s.rec.since(0, "http_in")}),
            seek_messages_sent=m26_seeks_sent(s),
        )
        with contextlib.suppress(Exception):
            s.mc.stop(timeout=5)
        time.sleep(1)
    finally:
        with contextlib.suppress(Exception):
            runner.run(stream.stop(), timeout=15)
        s.rec.add(
            "m26_cleanup",
            ffmpeg_alive=m26_ffmpeg_alive(M26_OUT),
            out_files=len(list(M26_OUT.glob("*.mp4"))),
        )
        with contextlib.suppress(Exception):
            runner.run(srv.stop(), timeout=15)
        runner.close()


# --------------------------------------------------------------------------------------
# M2.4 device round: the product video transcode played on the device (vtranscode)
# --------------------------------------------------------------------------------------

VT_SECONDS = 60
VT_PROFILE = "gen1_2"
VT_OUT = SPIKE_MEDIA / "vt"
# same values as make_fixtures.py (video_hdr10.mkv), copied so this script stays standalone
_VT_HDR10_X265 = (
    "hdr10=1:hdr10-opt=1:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:"
    "colormatrix=bt2020nc:"
    "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):"
    "max-cll=1000,400:log-level=error"
)
_VT_X265_10 = ["-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
               "-tag:v", "hvc1"]  # fmt: skip


@dataclass(frozen=True, slots=True)
class VtCase:
    """A 60 s 1080p source for the M2.4 device round and what a human must check."""

    source: str  # file name in SPIKE_MEDIA (generated on first use)
    what: str
    look: str
    graph: str  # lavfi video graph (the length is cut with -t)
    codec: tuple[str, ...]  # source encoder arguments


VT_CASES: dict[str, VtCase] = {
    "motion": VtCase(
        "vt_motion_1080p30.mp4",
        "1080p30 H.264 high motion (zooming fractal + film grain); the engine would play it "
        "DIRECT, so the plan is forced to VIDEO_TRANSCODE",
        "smooth motion? blocking or smearing in the fractal detail? any stall or freeze?",
        "mandelbrot=size=1920x1080:rate=30:maxiter=256,noise=alls=12:allf=t",
        (*_X264, "-profile:v", "high", "-level:v", "4.1", "-crf", "16"),
    ),
    "hdr10": VtCase(
        "vt_hdr10_1080p24.mkv",
        "1080p24 HEVC Main 10 HDR10 (PQ, BT.2020), tone-mapped to SDR",
        "colours: washed out (grey, flat), too dark, or clipped bright areas? compare with "
        "the hevc10 run (same pattern in SDR)",
        "testsrc2=size=1920x1080:rate=24",
        (
            *_VT_X265_10,
            "-color_primaries",
            "bt2020",
            "-color_trc",
            "smpte2084",
            "-colorspace",
            "bt2020nc",
            "-x265-params",
            _VT_HDR10_X265,
        ),
    ),
    "hevc10": VtCase(
        "vt_hevc10_1080p30.mp4",
        "1080p30 HEVC Main 10 SDR (10-bit to 8-bit)",
        "picture correct? colours as expected (the reference for the hdr10 run)? banding?",
        "testsrc2=size=1920x1080:rate=30",
        (*_VT_X265_10, "-x265-params", "log-level=error"),
    ),
    "interlaced": VtCase(
        "vt_interlaced_1080i30.mp4",
        "1080i (30 frames/s, top field first) H.264, deinterlaced with bwdif",
        "combing (comb-shaped teeth) on moving edges and the moving text? judder?",
        "testsrc2=size=1920x1080:rate=60",
        (
            "-vf",
            "interlace=scan=tff",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-flags",
            "+ilme+ildct",
            "-x264opts",
            "tff=1:pic-struct=1",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "60",
        ),
    ),
    "p60": VtCase(
        "vt_1080p60.mp4",
        "1080p60 H.264 High L4.2, capped to 30 fps",
        "smooth at 30 fps (no stutter, no repeated jumps)? the device reports 30 fps?",
        "testsrc2=size=1920x1080:rate=60",
        (
            *_X264,
            "-profile:v",
            "high",
            "-level:v",
            "4.2",
            "-b:v",
            "8M",
            "-maxrate",
            "8M",
            "-bufsize",
            "16M",
        ),
    ),
}


def vt_source_command(ffmpeg: str, case: VtCase, out_dir: Path) -> list[str]:
    """The ffmpeg command that generates ``case.source`` (60 s, AAC stereo tone)."""
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", case.graph, *_lavfi_audio(VT_SECONDS),
        "-map", "0:v", "-map", "1:a", *case.codec, "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-t", str(VT_SECONDS), "--", str(out_dir / case.source),
    ]  # fmt: skip


def vt_source(ffmpeg: str, key: str) -> Path:
    """The source of case ``key``, generated in SPIKE_MEDIA on first use."""
    case = VT_CASES[key]
    path = SPIKE_MEDIA / case.source
    if not path.exists():
        SPIKE_MEDIA.mkdir(parents=True, exist_ok=True)
        log.info("generating %s (one time, can take a minute)", case.source)
        run_logged(vt_source_command(ffmpeg, case, SPIKE_MEDIA), timeout=900)
    return path


def force_video_transcode(plan: Any) -> Any:
    """``plan`` as a VIDEO_TRANSCODE to H.264 in MP4 (the motion case plays DIRECT otherwise)."""
    from dataclasses import replace

    from chromecastplaylist.core.models import PlayMode

    if plan.mode is PlayMode.VIDEO_TRANSCODE:
        return plan
    return replace(
        plan,
        mode=PlayMode.VIDEO_TRANSCODE,
        container="mp4",
        video_codec="h264",
        reasons=(*plan.reasons, "spike_forced"),
    )


@dataclass(frozen=True, slots=True)
class MaxrateX264:
    """libx264 with a different VBV cap (spike override; the product presets are unchanged)."""

    maxrate_mbit: float
    name: str = "libx264"
    pixel_filters: tuple[str, ...] = ("format=yuv420p",)

    def args(self, quality: Any, level: int) -> list[str]:
        from chromecastplaylist.core.encoders import LIBX264

        argv = LIBX264.args(quality, level)
        argv[argv.index("-maxrate") + 1] = f"{self.maxrate_mbit:g}M"
        argv[argv.index("-bufsize") + 1] = f"{2 * self.maxrate_mbit:g}M"
        return argv


def vt_output_name(args: argparse.Namespace) -> str:
    parts = ["vt", args.case, args.quality]
    if args.keyframe_seconds is not None:
        parts.append(f"k{args.keyframe_seconds:g}")
    if args.maxrate is not None:
        parts.append(f"m{args.maxrate:g}")
    if args.growing:
        parts.append("grow")
    return "_".join(parts) + ".mp4"


def last_progress(text: str) -> Any:
    """The last ``-progress`` block in ``text`` that has a speed (None if there is none)."""
    from chromecastplaylist.core.transcode import ProgressParser

    parser, last = ProgressParser(), None
    for line in text.splitlines():
        block = parser.feed(line)
        if block is not None and block.speed is not None:
            last = block
    return last


def seek_outcome(
    statuses: Sequence[dict[str, Any]], t_seek: float, target: float
) -> dict[str, Any]:
    """How a seek went: first PLAYING status after ``t_seek`` (records ``t``/``state``/``ct``).

    ``on_target``: that status's clock is within 3 s of ``target`` (the receiver may report the
    keyframe it landed on, or a status of the old position just before the jump).
    """
    after = [r for r in statuses if r["t"] >= t_seek]
    playing = next((r for r in after if r.get("state") == "PLAYING" and r.get("ct") is not None
                    and abs(r["ct"] - target) <= 3), None)  # fmt: skip
    return {
        "target": round(target, 2),
        "to_playing_s": None if playing is None else round(playing["t"] - t_seek, 3),
        "landed_ct": None if playing is None else playing["ct"],
        "on_target": playing is not None,
        "buffering_statuses": sum(1 for r in after if r.get("state") == "BUFFERING"),
        "idle": sorted({r["idle"] for r in after if r.get("idle")}),
    }


def vt_transcode(args: argparse.Namespace, rec: Recorder) -> tuple[Path, dict[str, Any]]:
    """Run the product ``video_transcode()`` for the case; returns the output and its numbers."""
    from unittest import mock

    from chromecastplaylist.core import transcode
    from chromecastplaylist.core.decision import plan as decide
    from chromecastplaylist.core.devices import PROFILES
    from chromecastplaylist.core.encoders import LIBX264, VideoQuality, target_level
    from chromecastplaylist.core.probe import probe

    ffmpeg = need_tool("ffmpeg")
    src = vt_source(ffmpeg, args.case)
    profile = PROFILES[VT_PROFILE]
    info = asyncio.run(probe(src))
    engine_plan = decide(info, profile)
    chosen = force_video_transcode(engine_plan)
    encoder = LIBX264 if args.maxrate is None else MaxrateX264(args.maxrate)
    keyframes = args.keyframe_seconds or transcode.KEYFRAME_SECONDS
    rec.add(
        "vt_plan",
        case=args.case,
        source=src.name,
        engine_mode=str(engine_plan.mode),
        forced=chosen is not engine_plan,
        plan=chosen.to_dict(),
        quality=args.quality,
        level=target_level(profile),
        keyframe_seconds=keyframes,
        maxrate=args.maxrate,
        growing=args.growing,
    )
    VT_OUT.mkdir(parents=True, exist_ok=True)
    blocks: list[Any] = []

    class Monitor(transcode.SpeedMonitor):
        def __call__(self, progress: Any) -> None:
            super().__call__(progress)
            blocks.append(progress)

    t0 = time.monotonic()
    with (
        mock.patch.object(transcode, "KEYFRAME_SECONDS", keyframes),
        mock.patch.object(transcode, "SpeedMonitor", Monitor),
    ):
        produced = asyncio.run(
            transcode.video_transcode(
                src,
                chosen,
                out_dir=VT_OUT,
                audio_source_codec=transcode.planned_audio_codec(info, chosen),
                encoder=encoder,
                quality=VideoQuality(args.quality),
                level=target_level(profile),
            )
        )
    wall = time.monotonic() - t0
    out = VT_OUT / vt_output_name(args)
    produced.replace(out)
    facts = vt_output_facts(out, profile)
    speeds = [b.speed for b in blocks if b.speed is not None]
    facts.update(
        wall_s=round(wall, 2),
        speed_final=speeds[-1] if speeds else None,
        speed_min=min(speeds) if speeds else None,
        realtime_factor=round(VT_SECONDS / wall, 2),
    )
    rec.add("vt_transcoded", **facts)
    return out, facts


def vt_output_facts(out: Path, profile: Any) -> dict[str, Any]:
    """Probe the output: size, bitrate, the video stream and the engine's plan for it."""
    from chromecastplaylist.core.decision import plan as decide
    from chromecastplaylist.core.probe import probe

    info = asyncio.run(probe(out))
    video = info.video[0].to_dict() if info.video else {}
    duration = info.duration or 0.0
    return {
        "output": out.name,
        "bytes": info.size,
        "duration_s": duration,
        "avg_kbit_s": round(info.size * 8 / duration / 1000) if duration else None,
        "video": {k: video.get(k) for k in ("codec", "profile", "level", "width", "height",
                                            "fps", "pix_fmt", "interlaced", "hdr")},
        "replan_mode": str(decide(info, profile).mode),
    }  # fmt: skip


def vt_seeks(s: Session, name: str, window: float) -> list[dict[str, Any]]:
    """Seek +30 s then -10 s from the current clock (complete file: native seek)."""
    results = []
    for delta in (30.0, -10.0):
        ct = s.poll_time() or 0.0
        target = max(0.0, ct + delta)
        before = s.rec.mark()
        t_seek = s.rec.add("seek", delta=delta, from_ct=ct, target=target).t
        try:
            s.mc.seek(target, timeout=8)
            err = None
        except Exception as exc:  # spike: record what went wrong and carry on
            err = type(exc).__name__
        time.sleep(window)
        s.poll_time()
        statuses = [{"t": r.t, **r.data} for r in s.rec.since(before, "status")]
        outcome = {"delta": delta, "error": err, **seek_outcome(statuses, t_seek, target)}
        outcome["requests"] = len(s.srv.requests_for(name, before))
        s.rec.add("vt_seek_result", **outcome)
        results.append(outcome)
    return results


def _vt_events(s: Session, mark: int) -> dict[str, Any]:
    statuses = [r.data for r in s.rec.since(mark, "status")]
    return {
        "buffering_statuses": sum(1 for r in statuses if r.get("state") == "BUFFERING"),
        "idle_reasons": sorted({r["idle"] for r in statuses if r.get("idle")}),
        "transitions": [
            (t.state, t.idle_reason, t.count)
            for t in summarize_transitions(
                {"t": r.t, **r.data} for r in s.rec.since(mark, "status")
            )
        ][:20],
    }


def scenario_vtranscode(s: Session, args: argparse.Namespace) -> None:
    """M2.4 device round: transcode one case with the product code and play it."""
    case = VT_CASES[args.case]
    banner("LOOK", f"M2.4 {args.case}/{args.quality}: {case.what}. Check: {case.look}")
    if args.growing:
        vt_play_growing(s, args)
        return
    banner("LOOK", "transcoding first (the TV stays idle until it is done)")
    out, facts = vt_transcode(args, s.rec)
    mark, _ = s.load(out.name, out, "video/mp4")
    result = s.observe(out.name, mark, args.seconds)
    seeks = vt_seeks(s, out.name, args.seek_window) if result["reached_playing"] else []
    s.rec.add(
        "vt_result",
        case=args.case,
        quality=args.quality,
        speed=facts["speed_final"],
        wall_s=facts["wall_s"],
        avg_kbit_s=facts["avg_kbit_s"],
        bytes=facts["bytes"],
        t_to_playing=result["t_to_playing"],
        verdict=result["verdict"],
        error_codes=result["error_codes"],
        seeks=[(r["delta"], r["to_playing_s"], r["landed_ct"], r["on_target"]) for r in seeks],
        **_vt_events(s, mark),
    )
    with contextlib.suppress(Exception):
        s.mc.stop(timeout=5)


def vt_growing_command(
    args: argparse.Namespace, ffmpeg: str, src: Path, out: Path
) -> tuple[list[str], Any, float]:
    """The product command for ``src``, fragmented, with ``-progress``: (argv, plan, keyframes)."""
    from chromecastplaylist.core.decision import plan as decide
    from chromecastplaylist.core.devices import PROFILES
    from chromecastplaylist.core.encoders import LIBX264, VideoQuality, target_level
    from chromecastplaylist.core.probe import probe
    from chromecastplaylist.core.transcode import (
        KEYFRAME_SECONDS,
        build_video_transcode_command,
        planned_audio_codec,
        with_progress,
    )

    profile = PROFILES[VT_PROFILE]
    info = asyncio.run(probe(src))
    chosen = force_video_transcode(decide(info, profile))
    keyframes = args.keyframe_seconds or KEYFRAME_SECONDS
    argv = build_video_transcode_command(
        ffmpeg,
        src,
        out,
        chosen,
        audio_source_codec=planned_audio_codec(info, chosen),
        fragmented=True,
        encoder=LIBX264 if args.maxrate is None else MaxrateX264(args.maxrate),
        quality=VideoQuality(args.quality),
        level=target_level(profile),
    )
    at = argv.index("-force_key_frames") + 1
    argv[at] = f"expr:gte(t,n_forced*{keyframes:g})"
    return with_progress(argv), chosen, keyframes


def vt_play_growing(s: Session, args: argparse.Namespace) -> None:
    """The same product command, fragmented, served chunked while ffmpeg writes it (M2.1 (a))."""
    from chromecastplaylist.core.logging import log_ffmpeg_command

    ffmpeg = need_tool("ffmpeg")
    src = vt_source(ffmpeg, args.case)
    VT_OUT.mkdir(parents=True, exist_ok=True)
    out = VT_OUT / vt_output_name(args)
    out.unlink(missing_ok=True)
    argv, chosen, keyframes = vt_growing_command(args, ffmpeg, src, out)
    s.rec.add("vt_plan", case=args.case, plan=chosen.to_dict(), quality=args.quality,
              keyframe_seconds=keyframes, maxrate=args.maxrate, growing=True)  # fmt: skip
    log_ffmpeg_command(log, argv)
    progress_file = VT_OUT / f"{out.stem}.progress"
    t_spawn = time.monotonic()
    with progress_file.open("wb") as sink:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=sink, start_new_session=True)
    source = GrowingSource(out, proc, "chunked")
    s.growing.append(source)
    first_bytes = None
    while time.monotonic() - t_spawn < 30 and not source.finished():
        if out.exists() and out.stat().st_size > 1024:  # past ftyp/moov: a fragment exists
            first_bytes = round(time.monotonic() - t_spawn, 3)
            break
        time.sleep(0.02)
    s.rec.add("first_bytes", after_spawn_s=first_bytes, ffmpeg_running=not source.finished())
    url = s.srv.add_growing(out.name, source, "video/mp4")
    mark, _ = s.play(url, "video/mp4", name=out.name)
    load_at = round(time.monotonic() - t_spawn, 3)
    result = s.observe(out.name, mark, args.seconds)
    deadline = time.monotonic() + 120
    while not source.finished() and time.monotonic() < deadline:
        time.sleep(1)
    wall = round(time.monotonic() - t_spawn, 2) if source.finished() else None
    ct_after = s.poll_time()
    last = last_progress(progress_file.read_text(encoding="utf-8", errors="replace"))
    s.rec.add(
        "vt_result",
        case=args.case,
        quality=args.quality,
        growing=True,
        keyframe_seconds=keyframes,
        first_bytes_s=first_bytes,
        load_at_s=load_at,
        t_to_playing=result["t_to_playing"],
        spawn_to_playing_s=None
        if result["t_to_playing"] is None
        else round(load_at + result["t_to_playing"], 3),
        verdict=result["verdict"],
        times=result["times"],
        error_codes=result["error_codes"],
        ffmpeg_rc=proc.poll(),
        wall_s=wall,
        speed=None if last is None else last.speed,
        bytes=out.stat().st_size if out.exists() else None,
        ct_after_job=ct_after,
        **_vt_events(s, mark),
    )
    with contextlib.suppress(Exception):
        s.mc.stop(timeout=5)
    kill_group(proc)


def vt_matrix() -> list[tuple[str, str]]:
    """The M2.4 device runs in order: (arguments after ``spike_cast.py``, LOOK prompt)."""
    runs: list[tuple[str, str, str]] = [
        ("motion", "--quality fast", ""),
        ("motion", "--quality balanced", ""),
        ("motion", "--quality quality", ""),
        ("hevc10", "--quality balanced", ""),
        ("hdr10", "--quality balanced", ""),
        ("interlaced", "--quality balanced", ""),
        ("p60", "--quality balanced", ""),
        ("motion", "--quality balanced --keyframe-seconds 8",
         "compare seek times with run 2 (2 s keyframes): do 2 s keyframes help?"),
        ("motion", "--quality balanced --growing",
         "growing output, 2 s fragments: start-up time, smooth to the end of the window?"),
        ("motion", "--quality balanced --growing --keyframe-seconds 8",
         "growing output, 8 s fragments: start-up time compared with the previous run"),
        ("motion", "--quality quality --maxrate 20",
         "optional: 20 Mbit/s cap: does the Gen1 Wi-Fi keep up (buffering)?"),
    ]  # fmt: skip
    out = []
    for key, extra, note in runs:
        log_name = "m24_vt_" + "_".join(
            [key, *(w.lstrip("-") for w in extra.split() if w != "--quality")]
        ).replace("keyframe-seconds_", "k")
        look = note or VT_CASES[key].look
        out.append((f"--log-name {log_name} vtranscode --case {key} {extra}", look))
    return out


def print_vt_matrix() -> None:
    print("M2.4 device round (Gen1). Generate the sources first (no device needed):")
    print("  uv run python scripts/spike_cast.py vtranscode --prepare")
    print("Then run each line with the TV in view; stop with Ctrl+C (the device is stopped).")
    for index, (cmd, look) in enumerate(vt_matrix(), start=1):
        print(f"\n[{index}] uv run python scripts/spike_cast.py {cmd}")
        print(f"    LOOK: {look}")


def vt_offline(args: argparse.Namespace) -> None:
    """``--prepare``: generate the sources; ``--offline``: also transcode and report, no device."""
    ffmpeg = need_tool("ffmpeg")
    keys = [args.case] if args.offline else list(VT_CASES)
    for key in keys:
        vt_source(ffmpeg, key)
    if args.offline:
        vt_transcode(args, Recorder())


LIMIT_FILES: list[tuple[str, str]] = [
    ("spike/s720.mp4", "720p30 H.264 High L4.0 AAC"),
    ("spike/s1080p30.mp4", "1080p30 H.264 High L4.1 AAC"),
    ("spike/s1080p60.mp4", "1080p60 H.264 High L4.2 AAC"),
    ("video_h264_8bit_l51.mp4", "640x360 H.264 High L5.1 flag"),
    ("video_h264_10bit.mp4", "H.264 High10 10-bit"),
    ("video_hevc_8bit.mp4", "HEVC Main 8-bit in MP4"),
    ("video_vp9.webm", "VP9 + Opus in WebM"),
    ("video_h264_interlaced.mp4", "H.264 interlaced"),
    ("audio_mp3_stereo.mp4", "H.264 + MP3 audio in MP4"),
    ("audio_ac3_stereo.mkv", "AC-3 stereo in MKV"),
    ("container_mkv_mp3.mkv", "H.264 + MP3 audio in MKV"),
    ("container_ts.ts", "H.264 in MPEG-TS"),
]


def scenario_limits(s: Session, args: argparse.Namespace) -> None:
    banner(
        "LOOK",
        "a series of 8 s clips (test pattern + tone). For each: is a picture "
        "shown, does the clock count, is the tone audible? Order is in the log",
    )
    results = []
    for index, (rel, what) in enumerate(LIMIT_FILES, start=1):
        if args.only and not any(word in rel for word in args.only):
            continue
        path = FIXTURES / rel
        if not path.exists():
            s.rec.add("limit_skip", file=rel, why="file missing")
            continue
        ctype = {
            ".mp4": "video/mp4",
            ".webm": "video/webm",
            ".mkv": "video/x-matroska",
            ".ts": "video/mp2t",
        }.get(path.suffix, "video/mp4")
        banner("LOOK", f"[{index}/{len(LIMIT_FILES)}] now playing {path.name}: {what}")
        mark, _ = s.load(path.name, path, ctype)
        res = s.observe(path.name, mark, args.seconds)
        results.append((path.name, what, res["verdict"], res["t_to_playing"]))
    s.rec.add("limits_table", rows=results)


SCENARIOS: dict[str, Callable[[Session, argparse.Namespace], None]] = {
    "info": scenario_info,
    "basic": scenario_basic,
    "subs": scenario_subs,
    "idle": scenario_idle,
    "takeover": scenario_takeover,
    "watch": scenario_watch,
    "ac3": scenario_ac3,
    "mkv": scenario_mkv,
    "growing": scenario_growing,
    "growing2": scenario_growing2,
    "limits": scenario_limits,
    "vtranscode": scenario_vtranscode,
    "growing5": scenario_growing5,
    "seek6": scenario_seek6,
}


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def setup_logging(log_dir: Path | None, name: str, verbose: bool) -> Path | None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(name)s: %(message)s", "%H:%M:%S")
    log.setLevel(level)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    log.addHandler(stream)
    logging.getLogger("chromecastplaylist").setLevel(level)
    logging.getLogger("chromecastplaylist").addHandler(stream)
    logging.getLogger("pychromecast").setLevel(logging.DEBUG if verbose else logging.WARNING)
    if verbose:
        logging.getLogger("pychromecast").addHandler(stream)
    path = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"{name}.log"
        handler = logging.FileHandler(path, mode="w", encoding="utf-8")
        handler.setFormatter(fmt)
        log.addHandler(handler)
        logging.getLogger("chromecastplaylist").addHandler(handler)
    return path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spike_cast.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--device", help="friendly name or IP of the Chromecast")
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="media server port (0 = random; the host firewall must allow it from the device)",
    )
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    parser.add_argument("--no-log-file", action="store_true")
    parser.add_argument("--log-name", help="log file name (default: the command)")
    parser.add_argument(
        "--raw-logs",
        action="store_true",
        help="keep device name, IPs and uuids in the log file (default: replaced by placeholders)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="DEBUG logging (includes full ffmpeg paths)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("discover")
    san = sub.add_parser("sanitize-logs", help="strip device name/IPs/uuids from the logs")
    san.add_argument("files", nargs="*", type=Path, help="default: all *.log in --log-dir")
    prep = sub.add_parser("prepare")
    prep.add_argument("--force", action="store_true")
    for name in SCENARIOS:
        p = sub.add_parser(name)
        if name == "subs":
            p.add_argument("--variant", choices=[*SUB_VARIANTS, "all"], default="all")
            p.add_argument(
                "--hold",
                type=float,
                default=15.0,
                help="seconds each variant stays up for a human to look",
            )
        if name == "takeover":
            p.add_argument("--same-sender-id", action="store_true")
        if name == "limits":
            p.add_argument("--only", nargs="+", help="play only files whose path contains a word")
            p.add_argument("--seconds", type=float, default=8.0, help="observation window per file")
        if name == "watch":
            p.add_argument("--seconds", type=float, default=120.0)
        if name == "growing2":
            p.add_argument("--source", choices=list(M21_AUDIO), default="aac")
            p.add_argument(
                "--mode",
                choices=["chunked", "estlen", "clamp", "clampstar", "static"],
                default="chunked",
            )
            p.add_argument("--producer", choices=list(M21_PRODUCER_ARGS), default="re")
            p.add_argument("--est-factor", type=float, default=1.05)
            p.add_argument("--declared", type=int, default=0, help="declared size (bytes)")
            p.add_argument("--wait", type=float, default=2.0, help="clamp: wait for new bytes")
            p.add_argument("--seconds", type=float, default=12.0, help="observation window")
            p.add_argument("--seek-to", type=float, nargs="*", default=[3.0, 45.0])
            p.add_argument("--seek-window", type=float, default=8.0)
            p.add_argument("--early-load", action="store_true")
            p.add_argument("--force-delay-moov", action="store_true")
            p.add_argument(
                "--restart-to", type=float, nargs="*", default=[], help="seek by restart (-ss)"
            )
        if name == "growing5":
            p.add_argument("--case", choices=list(M25_CASES), default="start")
            p.add_argument("--source", choices=list(M21_AUDIO), default="aac")
            p.add_argument("--job", choices=["remux", "video"], default="remux")
            p.add_argument("--producer", choices=list(M21_PRODUCER_ARGS), default="re")
            p.add_argument("--seconds", type=float, default=12.0, help="observation window")
            p.add_argument("--how", choices=["stop", "kill"], default="stop", help="abort: how")
            p.add_argument("--after", type=float, default=24.0, help="watch after abort/seek")
            p.add_argument("--reload", action="store_true", help="abort: load a new job after")
            p.add_argument("--seek-to", type=float, default=3.0, help="live: provoke a 2nd GET")
            p.add_argument("--drop", action="store_true", help="start/live: cut the TCP connection")
        if name == "seek6":
            p.add_argument("--case", choices=list(M26_CASES), default="seek")
            p.add_argument("--source", choices=list(M26_SOURCES), default="aac")
            p.add_argument("--job", choices=["remux", "video"], default="remux")
            p.add_argument("--producer", choices=list(M21_PRODUCER_ARGS), default="re")
            p.add_argument("--seconds", type=float, default=8.0, help="watch before the seek")
            p.add_argument("--after", type=float, default=10.0, help="watch after the seek")
            p.add_argument("--target", type=float, default=45.0, help="seek: the target (s)")
            p.add_argument(
                "--targets", type=float, nargs="+", default=[10.0, 20.0, 30.0, 40.0],
                help="rapid: seeks sent at once (the last one must win)",
            )  # fmt: skip
            p.add_argument("--to-end", action="store_true", help="seek: watch until IDLE")
            p.add_argument("--end-limit", type=float, default=40.0, help="--to-end: give up after")
        if name == "vtranscode":
            p.add_argument("--case", choices=list(VT_CASES), default="motion")
            p.add_argument("--quality", choices=["fast", "balanced", "quality"], default="balanced")
            p.add_argument("--keyframe-seconds", type=float, help="override the 2 s keyframes")
            p.add_argument("--maxrate", type=float, help="override the preset cap (Mbit/s)")
            p.add_argument("--growing", action="store_true", help="fragmented, served chunked")
            p.add_argument("--seconds", type=float, default=15.0, help="observation window")
            p.add_argument("--seek-window", type=float, default=8.0)
            p.add_argument("--matrix", action="store_true", help="list the device runs; no device")
            p.add_argument("--prepare", action="store_true", help="generate sources; no device")
            p.add_argument(
                "--offline", action="store_true", help="transcode and report only; no device"
            )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "vtranscode" and args.matrix:
        print_vt_matrix()
        return 0
    no_file_commands = {"discover", "prepare", "sanitize-logs"}
    vt_local = args.command == "vtranscode" and (args.prepare or args.offline)
    no_file = args.no_log_file or args.command in no_file_commands or vt_local
    log_dir = None if no_file else args.log_dir
    log_name = args.log_name or args.command
    setup_logging(log_dir, log_name, args.verbose)
    if args.command == "discover":
        import zeroconf

        zc = zeroconf.Zeroconf()
        browser = start_browser(zc)
        try:
            found = wait_for_devices(browser, 8.0, None)
        finally:
            browser.stop_discovery()
        for info in found:
            print(
                f"{info.friendly_name}\t{info.host}:{info.port}\t{info.model_name}\t{info.cast_type}"
            )
        return 0
    if args.command == "prepare":
        prepare_media(args.force)
        return 0
    if vt_local:
        vt_offline(args)
        return 0
    if args.command == "sanitize-logs":
        files = args.files or sorted(args.log_dir.glob("*.log"))
        for path in sanitize_log_files(files):
            print(f"sanitized {path.name}")
        return 0
    session = Session(args.device, args.log_dir, args.port)
    try:
        session.open(serve=args.command not in ("info", "growing5", "seek6"))  # product server
        SCENARIOS[args.command](session, args)
    except KeyboardInterrupt:
        log.warning("interrupted")
        return EXIT_INTERRUPTED
    finally:
        session.close()
        if log_dir is not None and not args.raw_logs:
            for handler in log.handlers:
                handler.flush()
            sanitize_log_files([log_dir / f"{log_name}.log"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
