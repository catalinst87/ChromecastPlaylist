"""Device profile export (M9.6): the probe clip catalogue, the export file and its loader.

The profile probe (``core/profile_probe.py``) casts each :data:`CLIPS` entry and records a
:class:`ClipResult`. :func:`build_export` turns the results into one JSON document that holds no
IP address, path, device name, uuid or user identifier: only the model, manufacturer, cast type,
firmware, the built-in profile the app chose, the app version, the date and the results.

An export dropped into ``paths.profiles_dir()`` is loaded at start (:func:`load_profiles`) and
turned into a :class:`~chromecastplaylist.core.devices.CapabilityProfile` by
:func:`profile_from_export`: the built-in base profile, changed only where the person who ran the
probe confirmed a result. A protocol-level "it played" alone changes nothing (decisions.md,
M1.1: Gen1 reported PLAYING for clips that were unusable); a rejection or a "no" removes or caps
the capability; a confirmed "yes" adds it with ``HARDWARE`` evidence. :func:`matrix_row` gives the
row for ``assets/docs/device-matrix.md``.

Nothing here does I/O except :func:`load_profiles` (blocking: run it before the core starts or
in an executor).
"""

import datetime
import enum
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from chromecastplaylist.core.devices import (
    PROFILES,
    AudioLimit,
    CapabilityProfile,
    ContainerLimit,
    Evidence,
    ResolutionLimit,
    VideoLimit,
)
from chromecastplaylist.core.errors import ProfileError

log = logging.getLogger(__name__)

FORMAT: Final = "chromecastplaylist-device-profile"
FORMAT_VERSION: Final = 1
MAX_FILE_BYTES: Final = 256 * 1024
MAX_PROFILES: Final = 64
MAX_TEXT: Final = 64
USER_PREFIX: Final = "user_"
CLIP_SECONDS: Final = 10


class ClipKind(enum.StrEnum):
    VIDEO = "video"  # a video codec, profile, bit depth or frame rate
    AUDIO = "audio"  # an audio codec or channel count (with a plain H.264 picture, or alone)
    CONTAINER = "container"
    SUBTITLE = "subtitle"  # a WebVTT side track; information only, no profile change


class Role(enum.StrEnum):
    PROFILE = "profile"  # a failure removes the codec profile (and caps the bit depth)
    TIER = "tier"  # a failure caps the frame rate of the tiers the clip fits


@dataclass(frozen=True, slots=True)
class ProbeClip:
    """One generated test clip. ``video``/``audio`` are the ffmpeg encoder arguments; ``video``
    empty means an audio-only file. ``codec``/``profile``/``bit_depth`` use ffprobe names."""

    id: str
    kind: ClipKind
    container: str  # container_kind name: mp4, matroska, webm
    question: str  # asked after the clip played for a while
    video: tuple[str, ...]
    audio: tuple[str, ...]
    width: int = 1280
    height: int = 720
    fps: int = 30
    codec: str = ""
    profile: str | None = None
    bit_depth: int = 8
    channels: int = 2
    role: Role = Role.PROFILE

    @property
    def has_video(self) -> bool:
        return bool(self.video)

    @property
    def extension(self) -> str:
        return {"mp4": ".mp4", "matroska": ".mkv", "webm": ".webm"}[self.container]


_LOOK = "Did the picture move smoothly, with correct colours and a steady tone?"
_HEAR = "Did you hear the tone (a steady beep) with the moving picture?"
_X264 = ("-c:v", "libx264", "-preset", "veryfast", "-g", "60")
_X265 = ("-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1", "-x265-params", "log-level=1")
_VP9 = ("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "2M", "-g", "60")
_AAC = ("-c:a", "aac", "-b:a", "128k")
_OPUS = ("-c:a", "libopus", "-b:a", "96k")
_HIGH_360 = (*_X264, "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "3.0")


def _h264(profile: str, level: str, pix_fmt: str = "yuv420p") -> tuple[str, ...]:
    return (*_X264, "-pix_fmt", pix_fmt, "-profile:v", profile, "-level:v", level)


CLIPS: Final[tuple[ProbeClip, ...]] = (
    # The reference: what every Cast device documents. If it does not play, the probe stops.
    ProbeClip(
        "h264_high_1080p30", ClipKind.VIDEO, "mp4", _LOOK, _h264("high", "4.1"), _AAC,
        1920, 1080, 30, "h264", "high",
    ),
    ProbeClip(
        "h264_main_720p30", ClipKind.VIDEO, "mp4", _LOOK, _h264("main", "3.1"), _AAC,
        codec="h264", profile="main",
    ),
    ProbeClip(
        "h264_baseline_720p30", ClipKind.VIDEO, "mp4", _LOOK, _h264("baseline", "3.1"), _AAC,
        codec="h264", profile="constrained baseline",
    ),
    ProbeClip(
        "h264_high_1080p60", ClipKind.VIDEO, "mp4", _LOOK,
        (*_h264("high", "4.2"), "-b:v", "8M", "-maxrate", "8M", "-bufsize", "16M"), _AAC,
        1920, 1080, 60, "h264", "high", role=Role.TIER,
    ),
    ProbeClip(
        "h264_high10_720p30", ClipKind.VIDEO, "mp4", _LOOK,
        _h264("high10", "3.1", "yuv420p10le"), _AAC, codec="h264", profile="high 10", bit_depth=10,
    ),
    ProbeClip(
        "hevc_main_1080p30", ClipKind.VIDEO, "mp4", _LOOK,
        (*_X265, "-pix_fmt", "yuv420p", "-profile:v", "main"), _AAC,
        1920, 1080, 30, "hevc", "main",
    ),
    ProbeClip(
        "hevc_main10_1080p30", ClipKind.VIDEO, "mp4", _LOOK,
        (*_X265, "-pix_fmt", "yuv420p10le", "-profile:v", "main10"), _AAC,
        1920, 1080, 30, "hevc", "main 10", 10,
    ),
    ProbeClip(
        "vp9_p0_1080p30", ClipKind.VIDEO, "webm", _LOOK, (*_VP9, "-pix_fmt", "yuv420p"), _OPUS,
        1920, 1080, 30, "vp9", "profile 0",
    ),
    ProbeClip(
        "vp9_p2_1080p30", ClipKind.VIDEO, "webm", _LOOK, (*_VP9, "-pix_fmt", "yuv420p10le"),
        _OPUS, 1920, 1080, 30, "vp9", "profile 2", 10,
    ),
    ProbeClip(
        "aac_51", ClipKind.AUDIO, "mp4", _HEAR, _HIGH_360, ("-c:a", "aac", "-b:a", "384k"),
        640, 360, 30, "aac", channels=6,
    ),
    ProbeClip(
        "ac3_51", ClipKind.AUDIO, "mp4", _HEAR, _HIGH_360, ("-c:a", "ac3", "-b:a", "448k"),
        640, 360, 30, "ac3", channels=6,
    ),
    ProbeClip(
        "eac3_51", ClipKind.AUDIO, "mp4", _HEAR, _HIGH_360, ("-c:a", "eac3", "-b:a", "448k"),
        640, 360, 30, "eac3", channels=6,
    ),
    ProbeClip(
        "opus_stereo", ClipKind.AUDIO, "webm", "Did you hear a steady tone (no picture)?", (),
        _OPUS, codec="opus",
    ),
    ProbeClip(
        "mkv_h264_aac", ClipKind.CONTAINER, "matroska", _LOOK, _h264("high", "3.1"), _AAC,
        codec="h264", profile="high",
    ),
    ProbeClip(
        "vtt_subtitle", ClipKind.SUBTITLE, "mp4",
        "Did you see the line 'ChromecastPlaylist subtitle test' at the bottom?",
        _h264("high", "3.1"), _AAC, codec="h264", profile="high",
    ),
)  # fmt: skip
CLIP_IDS: Final[tuple[str, ...]] = tuple(c.id for c in CLIPS)
_BY_ID: Final[Mapping[str, ProbeClip]] = {c.id: c for c in CLIPS}
REFERENCE_CLIP: Final = CLIPS[0]


def clip_by_id(clip_id: str) -> ProbeClip | None:
    return _BY_ID.get(clip_id)


class Outcome(enum.StrEnum):
    PLAYED = "played"  # PLAYING and no error for the watch time (protocol level only)
    REJECTED = "rejected"  # LOAD_FAILED, a raw ERROR or IDLE/ERROR
    NO_START = "no_start"  # never reached PLAYING within the load timeout
    SKIPPED = "skipped"  # the clip could not be made (this ffmpeg lacks the encoder)


@dataclass(frozen=True, slots=True)
class ClipResult:
    """``confirmed``: the person's answer after a ``PLAYED`` clip (None: not asked, not sure)."""

    clip: str
    outcome: Outcome
    error_code: int | None = None
    confirmed: bool | None = None

    @property
    def verdict(self) -> bool | None:
        """True: works (played and confirmed); False: does not; None: unknown."""
        if self.outcome is Outcome.REJECTED or self.confirmed is False:
            return False
        if self.outcome is Outcome.PLAYED and self.confirmed is True:
            return True
        return None


@dataclass(frozen=True, slots=True)
class ProfileExport:
    model: str
    manufacturer: str | None
    cast_type: str | None
    firmware: str | None
    base_profile: str
    app_version: str
    created: str  # ISO date (UTC), no time of day
    results: tuple[ClipResult, ...]


# ---------------------------------------------------------------------------------------------
# Building and writing an export
# ---------------------------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
# One word of a device string: ASCII letters, digits and ``_ + - ( )``; a dot only between digits
# ("2.0") or at the end ("Inc."), so a host name such as ``alice-laptop.local`` is not a word.
_DEVICE_WORD = re.compile(r"[A-Za-z0-9()](?:[A-Za-z0-9_+()-]|(?<=[0-9])\.(?=[0-9])){0,23}\.?")
_FIRMWARE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,39}")
_UNKNOWN: Final = "unknown"


def clean_text(value: object, *, default: str | None = None) -> str | None:
    """A short single-line device string made of allow-listed words (:data:`_DEVICE_WORD`, at
    most :data:`MAX_TEXT` characters), or ``default``. Anything else (an address, a path, a host
    name, ``%``-encoding, an apostrophe, non-ASCII text, an over-long string) is dropped whole: an
    export must never carry it, whatever the device reports (M11.15.4)."""
    if not isinstance(value, str):
        return default
    text = " ".join(_CONTROL.sub(" ", value).split())
    if (
        not text
        or len(text) > MAX_TEXT
        or _IPV4.search(text)
        or not all(_DEVICE_WORD.fullmatch(word) for word in text.split(" "))
    ):
        return default
    return text


def clean_firmware(value: object) -> str | None:
    """A firmware/build string (letters, digits, ``._+-``), else None."""
    if not isinstance(value, str) or not _FIRMWARE.fullmatch(value) or _IPV4.search(value):
        return None
    return value


def build_export(
    *,
    model: str | None,
    manufacturer: str | None,
    cast_type: str | None,
    firmware: str | None,
    base_profile: str,
    app_version: str,
    created: datetime.date,
    results: Sequence[ClipResult],
) -> ProfileExport:
    """The export; device strings are cleaned (:func:`clean_text`). Takes no name, uuid or
    address, so none can end up in it."""
    if base_profile not in PROFILES:
        raise ProfileError("the base profile must be a built-in profile")
    return ProfileExport(
        model=clean_text(model, default=_UNKNOWN) or _UNKNOWN,
        manufacturer=clean_text(manufacturer),
        cast_type=clean_text(cast_type),
        firmware=clean_firmware(firmware),
        base_profile=base_profile,
        app_version=clean_firmware(app_version) or _UNKNOWN,
        created=created.isoformat(),
        results=tuple(results),
    )


def to_document(export: ProfileExport) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "app_version": export.app_version,
        "created": export.created,
        "device": {
            "model": export.model,
            "manufacturer": export.manufacturer,
            "cast_type": export.cast_type,
            "firmware": export.firmware,
        },
        "base_profile": export.base_profile,
        "results": [
            {
                "clip": r.clip,
                "outcome": r.outcome.value,
                "error_code": r.error_code,
                "confirmed": r.confirmed,
            }
            for r in export.results
        ],
    }


def to_json(export: ProfileExport) -> str:
    return json.dumps(to_document(export), indent=2, ensure_ascii=True) + "\n"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")[:40] or _UNKNOWN


def file_name(export: ProfileExport) -> str:
    """``device-profile-<model>-<date>.json``."""
    return f"device-profile-{_slug(export.model).replace('_', '-')}-{export.created}.json"


def _cell(result: ClipResult | None) -> str:
    if result is None or result.outcome is Outcome.SKIPPED:
        return "-"
    if result.verdict is True:
        return "yes"
    if result.verdict is False:
        return "no"
    return "no start" if result.outcome is Outcome.NO_START else "plays?"


def summary_line(export: ProfileExport) -> str:
    """One line to paste into an issue."""
    groups: dict[str, list[str]] = {}
    for r in export.results:
        groups.setdefault(_cell(r).replace(" ", "_").replace("-", "skipped"), []).append(r.clip)
    parts = [f"{key}={','.join(ids)}" for key, ids in groups.items()]
    return (
        f"chromecastplaylist {export.app_version} device-profile: model={_slug(export.model)} "
        f"fw={export.firmware or '?'} base={export.base_profile} " + " ".join(parts)
    ).rstrip()


MATRIX_COLUMNS: Final[tuple[str, ...]] = ("Model", "Firmware", "App", "Base", *CLIP_IDS)


def matrix_header() -> str:
    """The table header of ``assets/docs/device-matrix.md`` (two lines)."""
    return "| " + " | ".join(MATRIX_COLUMNS) + " |\n|" + "---|" * len(MATRIX_COLUMNS)


def matrix_row(export: ProfileExport) -> str:
    """The export as one row of the ``assets/docs/device-matrix.md`` table: ``yes`` (played and
    confirmed), ``no`` (rejected or confirmed not), ``plays?`` (played, not confirmed),
    ``no start``, ``-`` (not run)."""
    by_clip = {r.clip: r for r in export.results}
    cells = [
        export.model.replace("|", " "),
        export.firmware or "?",
        export.app_version,
        export.base_profile,
        *(_cell(by_clip.get(clip_id)) for clip_id in CLIP_IDS),
    ]
    return "| " + " | ".join(cells) + " |"


# ---------------------------------------------------------------------------------------------
# Reading an export
# ---------------------------------------------------------------------------------------------


def _text(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProfileError(f"{key} is not text")
    return value


def parse_export(data: object) -> ProfileExport:
    """Validate a decoded export document. ``ProfileError`` for anything unexpected; results for
    clips this version does not know are ignored (a newer app may probe more)."""
    if not isinstance(data, dict):
        raise ProfileError("the export is not an object")
    if data.get("format") != FORMAT or data.get("format_version") != FORMAT_VERSION:
        raise ProfileError("not a device profile export of a known version")
    device = data.get("device")
    results = data.get("results")
    if not isinstance(device, dict) or not isinstance(results, list):
        raise ProfileError("device or results missing")
    base = _text(data, "base_profile")
    if base is None or base not in PROFILES:
        raise ProfileError("unknown base profile")
    created = _text(data, "created") or ""
    try:
        day = datetime.date.fromisoformat(created)
    except ValueError:
        raise ProfileError("created is not a date") from None
    parsed: dict[str, ClipResult] = {}
    for item in results:
        if not isinstance(item, dict):
            raise ProfileError("a result is not an object")
        clip = item.get("clip")
        if not isinstance(clip, str):
            raise ProfileError("a result has no clip id")
        try:
            outcome = Outcome(str(item.get("outcome")))
        except ValueError:
            raise ProfileError("a result has an unknown outcome") from None
        code, confirmed = item.get("error_code"), item.get("confirmed")
        if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
            raise ProfileError("error_code is not an integer")
        if confirmed is not None and not isinstance(confirmed, bool):
            raise ProfileError("confirmed is not a boolean")
        if confirmed is not None and outcome is not Outcome.PLAYED:
            raise ProfileError("only a played clip can be confirmed")
        if clip in _BY_ID:
            if clip in parsed:
                raise ProfileError("a clip is listed twice")
            parsed[clip] = ClipResult(clip, outcome, code, confirmed)
    return build_export(
        model=_text(device, "model"),
        manufacturer=_text(device, "manufacturer"),
        cast_type=_text(device, "cast_type"),
        firmware=_text(device, "firmware"),
        base_profile=base,
        app_version=_text(data, "app_version") or _UNKNOWN,
        created=day,
        results=tuple(parsed.values()),
    )


# ---------------------------------------------------------------------------------------------
# Export -> capability profile
# ---------------------------------------------------------------------------------------------

_HW = Evidence.HARDWARE
_PASSTHROUGH = frozenset({"ac3", "eac3"})


def _video_works(limit: VideoLimit | None, clip: ProbeClip) -> VideoLimit:
    tier = ResolutionLimit(clip.width, clip.height, clip.fps, _HW)
    profile = frozenset({clip.profile}) if clip.profile else frozenset()
    if limit is None:
        return VideoLimit(
            clip.codec,
            (tier,),
            _HW,
            profiles=profile,
            max_bit_depth=clip.bit_depth,
            containers=frozenset({clip.container}),
        )
    same_box = (clip.width, clip.height, float(clip.fps))
    tiers = tuple(t for t in limit.tiers if (t.width, t.height, t.fps) != same_box)
    return replace(
        limit,
        tiers=(*tiers, tier),
        evidence=_HW,
        profiles=limit.profiles | profile if limit.profiles else limit.profiles,
        max_bit_depth=max(limit.max_bit_depth, clip.bit_depth),
        containers=limit.containers | {clip.container} if limit.containers else limit.containers,
    )


def _video_fails(limit: VideoLimit, clip: ProbeClip) -> VideoLimit | None:
    if clip.role is Role.TIER:
        cap = clip.fps / 2
        return replace(
            limit,
            tiers=tuple(
                replace(t, fps=min(t.fps, cap)) if t.fits(clip.width, clip.height, clip.fps) else t
                for t in limit.tiers
            ),
        )
    if not limit.profiles or clip.profile is None:
        return None  # nothing narrower to take away: the codec goes
    profiles = limit.profiles - {clip.profile}
    if not profiles:
        return None
    depth = min(limit.max_bit_depth, 8) if clip.bit_depth > 8 else limit.max_bit_depth
    return replace(limit, profiles=profiles, max_bit_depth=depth)


def _apply_video(video: list[VideoLimit], clip: ProbeClip, works: bool) -> list[VideoLimit]:
    limit = next((v for v in video if v.codec == clip.codec), None)
    if works:
        new: VideoLimit | None = _video_works(limit, clip)
    elif limit is None:
        return video
    else:
        new = _video_fails(limit, clip)
    if new is None:
        return [v for v in video if v.codec != clip.codec]
    if limit is None:
        return [*video, new]
    return [new if v.codec == clip.codec else v for v in video]


def _apply_audio(audio: list[AudioLimit], clip: ProbeClip, works: bool) -> list[AudioLimit]:
    limit = next((a for a in audio if a.codec == clip.codec), None)
    if works:
        if limit is None:
            return [*audio, AudioLimit(clip.codec, clip.channels, _HW, clip.codec in _PASSTHROUGH)]
        new = replace(limit, evidence=_HW, max_channels=max(limit.max_channels, clip.channels))
    elif limit is None:
        return audio
    elif clip.channels > 2 and clip.codec not in _PASSTHROUGH:
        new = replace(limit, max_channels=min(limit.max_channels, 2))
    else:
        return [a for a in audio if a.codec != clip.codec]
    return [new if a.codec == clip.codec else a for a in audio]


def _apply_container(
    containers: list[ContainerLimit], clip: ProbeClip, works: bool
) -> list[ContainerLimit]:
    rest = [c for c in containers if c.name != clip.container]
    if not works:
        return rest
    if len(rest) == len(containers):
        return [*containers, ContainerLimit(clip.container, _HW)]
    return [replace(c, evidence=_HW) if c.name == clip.container else c for c in containers]


def profile_from_export(export: ProfileExport, profile_id: str) -> CapabilityProfile:
    """The base profile with every confirmed result applied (module docstring)."""
    base = PROFILES[export.base_profile]
    video, audio, containers = list(base.video), list(base.audio), list(base.containers)
    confirmed = False
    for result in export.results:
        clip = _BY_ID.get(result.clip)
        works = result.verdict
        if clip is None or works is None:
            continue
        confirmed = confirmed or works
        if clip.kind is ClipKind.VIDEO and base.supports_video:
            video = _apply_video(video, clip, works)
        elif clip.kind is ClipKind.AUDIO:
            audio = _apply_audio(audio, clip, works)
        elif clip.kind is ClipKind.CONTAINER:
            containers = _apply_container(containers, clip, works)
    where = f"{export.model}, firmware {export.firmware or 'unknown'}, {export.created}"
    return replace(
        base,
        id=profile_id,
        display_name=f"{export.model} (exported profile)",
        video=tuple(video),
        audio=tuple(audio),
        containers=tuple(containers),
        measured_on=f"exported profile: {where}" if confirmed else base.measured_on,
        verify=(
            f"exported profile ({where}): only the probe clips were run, by the person who "
            f"exported it; everything else is the {base.id} profile",
            *base.verify,
        ),
    )


def profile_id_for(path: Path) -> str:
    """``user_<file name stem>`` (lower case, letters, digits, ``_``)."""
    return USER_PREFIX + _slug(path.stem)


def load_profiles(directory: Path) -> list[tuple[CapabilityProfile, str]]:
    """Every ``*.json`` export in ``directory`` as ``(profile, model)``, in name order. Blocking.

    A missing folder gives none. A file that is too large, unreadable or not a valid export is
    skipped with one WARNING naming only its file name; so is a second file with the same id.
    At most :data:`MAX_PROFILES` files are read.
    """
    try:
        files = sorted(p for p in directory.iterdir() if p.suffix.lower() == ".json")
    except OSError:
        return []
    loaded: list[tuple[CapabilityProfile, str]] = []
    seen: set[str] = set()
    for path in files[:MAX_PROFILES]:
        profile_id = profile_id_for(path)
        try:
            if profile_id in seen:
                raise ProfileError("another file has the same id")
            if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
                raise ProfileError("not a file or too large")
            export = parse_export(json.loads(path.read_text(encoding="utf-8-sig")))  # Notepad BOM
        except (OSError, ValueError, RecursionError, ProfileError):
            log.warning("ignoring device profile %s: not a usable export", path.name)
            continue
        seen.add(profile_id)
        loaded.append((profile_from_export(export, profile_id), export.model))
        log.info("loaded device profile %s as %s", path.name, profile_id)
    return loaded
