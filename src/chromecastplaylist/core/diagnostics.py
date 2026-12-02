"""The diagnostics bundle (M8.4): one zip a user attaches to a bug report.

Contents: ``versions.json`` (app, Python, platform, libraries, ffmpeg), ``state.json`` (the
snapshot, i.e. what the front ends show), ``plan.json`` (the current ``PlanInfo``: plan, reasons,
ffmpeg command with file names only), ``ffprobe.json`` (the ffprobe document of the current item,
``format.filename`` cut to the file name), ``device.json`` (model, cast type and the capability
profile in use; no name, address or uuid) and ``logs/`` (the rotating log files).

Every text goes through :func:`redact_text`: secret query values and media tokens are masked, the
directories of known files (playlist items, settings paths) become ``<dir>``, the home directory
becomes ``~`` and IPv4 addresses (other than loopback and ``0.0.0.0``) become ``<ip>``. Building
the zip reads files: run :func:`build_bundle` off the actor loop.
"""

import dataclasses
import io
import json
import platform
import re
import sys
import zipfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from chromecastplaylist import __version__
from chromecastplaylist.core.devices import CapabilityProfile
from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.core.logging import LOG_FILE_NAME, redact

LIBRARIES = (
    "pychromecast",
    "aiohttp",
    "pyside6-essentials",
    "pysubs2",
    "charset-normalizer",
    "segno",
)
_MEDIA_TOKEN = re.compile(r"/(media|sub)/[A-Za-z0-9_\-]{16,}")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_KEEP_IPS = frozenset({"127.0.0.1", "0.0.0.0"})  # noqa: S104  # not personal


def bundle_name(now: datetime | None = None) -> str:
    """``chromecastplaylist-diagnostics-<UTC time>.zip``."""
    at = (now or datetime.now(UTC)).astimezone(UTC)
    return f"chromecastplaylist-diagnostics-{at:%Y%m%dT%H%M%SZ}.zip"


def _ip(match: re.Match[str]) -> str:
    text = match.group(0)
    if text in _KEEP_IPS or any(int(part) > 255 for part in text.split(".")):
        return text  # loopback, any-address, or not an address (a version, say)
    return "<ip>"


def redact_text(
    text: str, *, home: Path | None, dirs: Iterable[Path] = (), secrets: Iterable[str] = ()
) -> str:
    """``text`` with secrets, media tokens, known directories, home and IPv4 addresses masked.

    ``dirs`` are replaced longest first, before home (a media folder under home becomes
    ``<dir>``, not ``~/...``). ``secrets`` are exact strings (the web PIN) masked as ``***``.
    shortcut: IPv6 addresses and directories not named in ``dirs`` or home stay; add a general
    path pattern if a bundle shows one.
    """
    text = redact(text)
    text = _MEDIA_TOKEN.sub(lambda m: f"/{m.group(1)}/***", text)
    for secret in secrets:
        if len(secret) >= 4:
            text = re.sub(rf"(?<![0-9A-Za-z]){re.escape(secret)}(?![0-9A-Za-z])", "***", text)
    roots = {str(d) for d in dirs if d.is_absolute() and str(d) != d.anchor}
    for root in sorted(roots, key=len, reverse=True):
        text = _whole(root).sub("<dir>", text)
    if home is not None and home.is_absolute() and str(home) != home.anchor:
        text = _whole(str(home)).sub("~", text)
    return _IPV4.sub(_ip, text)


def _whole(directory: str) -> re.Pattern[str]:
    """``directory`` not followed by a name character (``/home/ann`` is not in ``/home/anna``)."""
    return re.compile(re.escape(directory) + r"(?![\w.\-])")


def _version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def versions(ffmpeg: str | None) -> dict[str, Any]:
    """App, Python, platform, library and ffmpeg versions."""
    return {
        "app": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "libraries": {name: _version(name) for name in LIBRARIES},
        "ffmpeg": ffmpeg,
    }


def device_info(
    model: str | None, cast_type: str | None, profile: CapabilityProfile | None, source: str | None
) -> dict[str, Any] | None:
    """The device part of the bundle; None: no device selected."""
    if profile is None:
        return None
    return {
        "model_name": model,
        "cast_type": cast_type,
        "profile_source": source,
        "profile": dataclasses.asdict(profile),
    }


def _log_files(log_dir: Path) -> list[Path]:
    """The current log file and its rotated copies (``.1`` is the newest backup)."""
    found = [p for p in log_dir.glob(LOG_FILE_NAME + "*") if p.is_file()]
    return sorted(found, key=lambda p: (p.name != LOG_FILE_NAME, p.name))


def _json_default(value: object) -> object:
    if isinstance(value, frozenset | set):
        return sorted(value, key=str)
    return str(value)


def build_bundle(
    *,
    snapshot: Snapshot,
    probe: Mapping[str, Any] | str | None,
    device: Mapping[str, Any] | None,
    ffmpeg_version: str | None,
    log_dir: Path,
    home: Path | None,
    dirs: Iterable[Path] = (),
    secrets: Iterable[str] = (),
    now: datetime | None = None,
) -> bytes:
    """The zip bytes. ``probe``: the ffprobe document, an error code (str), or None (no current
    item). Blocking (reads the log files)."""
    dirs, secrets = tuple(dirs), tuple(secrets)

    def clean(text: str) -> str:
        return redact_text(text, home=home, dirs=dirs, secrets=secrets)

    def dump(value: object) -> str:
        return clean(json.dumps(value, indent=2, ensure_ascii=False, default=_json_default))

    if isinstance(probe, Mapping):
        doc = dict(probe)
        fmt = doc.get("format")
        if isinstance(fmt, Mapping) and isinstance(fmt.get("filename"), str):
            doc["format"] = {**fmt, "filename": Path(fmt["filename"]).name}
        probe_part: object = doc
    else:
        probe_part = {"error": probe} if probe else None
    state = snapshot.to_dict()
    at = (now or datetime.now(UTC)).astimezone(UTC)
    readme = (
        "ChromecastPlaylist diagnostics bundle\n"
        f"Made {at:%Y-%m-%d %H:%M:%S} UTC.\n\n"
        "Secrets, media tokens and IPv4 addresses are masked; the home directory reads ~ and\n"
        "the folders of your files read <dir>. Check the files before you share them.\n"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("README.txt", readme)
        bundle.writestr("versions.json", dump(versions(ffmpeg_version)))
        bundle.writestr("state.json", dump(state))
        bundle.writestr("plan.json", dump(state.get("plan")))
        bundle.writestr("ffprobe.json", dump(probe_part))
        bundle.writestr("device.json", dump(device))
        for path in _log_files(log_dir):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue  # rotated away meanwhile
            bundle.writestr(f"logs/{path.name}", clean(text))
    return buffer.getvalue()
