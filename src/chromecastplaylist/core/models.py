"""Frozen data models shared by the core and the front ends.

Every model has ``to_dict()`` (JSON-compatible: str, int, float, bool, None, list, dict) and
``from_dict()`` (strict about types, ignores unknown keys so newer data still loads, raises
:class:`~chromecastplaylist.core.errors.InvalidDataError` on anything else). ``from_dict`` error
messages name the field and the expected type, never the offending value (it may be a path).

Units: durations are seconds (float), sizes are bytes, bit rates are bits per second, frame rates
are frames per second. ``VideoStream.level`` is the raw ffprobe integer: H.264 level times 10
(4.1 is 41), HEVC level times 30 (5.1 is 153), and a negative or zero value means "unknown".
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Self

from chromecastplaylist.core.errors import InvalidDataError
from chromecastplaylist.core.reasons import explain_reasons

COPY = "copy"
"""``PlayPlan.video_codec`` / ``audio_codec`` value meaning "stream copy, no re-encode"."""


class PlayMode(StrEnum):
    """How a file reaches the device, cheapest first."""

    DIRECT = "direct"
    REMUX = "remux"
    AUDIO_TRANSCODE = "audio_transcode"
    VIDEO_TRANSCODE = "video_transcode"


class HdrFormat(StrEnum):
    """Dynamic range of a video stream."""

    NONE = "none"
    HDR10 = "hdr10"
    HLG = "hlg"
    DOLBY_VISION = "dolby_vision"


# ---------------------------------------------------------------------------------------------
# Strict reading of dictionaries
# ---------------------------------------------------------------------------------------------


class _Reader:
    """Typed access to one dictionary; every failure becomes an ``InvalidDataError``."""

    __slots__ = ("_data", "_owner")

    def __init__(self, owner: str, data: object) -> None:
        if not isinstance(data, Mapping):
            raise InvalidDataError(f"{owner}: expected an object")
        self._owner = owner
        self._data: Mapping[str, Any] = data

    def _fail(self, key: str, expected: str) -> InvalidDataError:
        return InvalidDataError(f"{self._owner}.{key}: expected {expected}")

    def _get(self, key: str) -> object:
        return self._data.get(key)

    # strings -------------------------------------------------------------------------------
    def text(self, key: str) -> str:
        value = self._get(key)
        if not isinstance(value, str):
            raise self._fail(key, "a string")
        return value

    def text_or(self, key: str, default: str) -> str:
        return default if self._get(key) is None else self.text(key)

    def opt_text(self, key: str) -> str | None:
        return None if self._get(key) is None else self.text(key)

    # integers ------------------------------------------------------------------------------
    def integer(self, key: str, *, minimum: int | None = 0, maximum: int | None = None) -> int:
        value = self._get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise self._fail(key, "an integer")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise self._fail(key, "an integer in range")
        return value

    def integer_or(
        self, key: str, default: int, *, minimum: int | None = 0, maximum: int | None = None
    ) -> int:
        if self._get(key) is None:
            return default
        return self.integer(key, minimum=minimum, maximum=maximum)

    def opt_integer(self, key: str, *, minimum: int | None = 0) -> int | None:
        return None if self._get(key) is None else self.integer(key, minimum=minimum)

    # floats --------------------------------------------------------------------------------
    def number(self, key: str, *, minimum: float | None = 0.0) -> float:
        value = self._get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise self._fail(key, "a number")
        try:
            number = float(value)
        except OverflowError:  # an integer too large for a float (JSON allows any length)
            raise self._fail(key, "a finite number in range") from None
        if not math.isfinite(number) or (minimum is not None and number < minimum):
            raise self._fail(key, "a finite number in range")
        return number

    def opt_number(self, key: str, *, minimum: float | None = 0.0) -> float | None:
        return None if self._get(key) is None else self.number(key, minimum=minimum)

    # booleans ------------------------------------------------------------------------------
    def boolean_or(self, key: str, default: bool) -> bool:
        value = self._get(key)
        if value is None:
            return default
        if not isinstance(value, bool):
            raise self._fail(key, "a boolean")
        return value

    def opt_boolean(self, key: str) -> bool | None:
        value = self._get(key)
        if value is None:
            return None
        if not isinstance(value, bool):
            raise self._fail(key, "a boolean")
        return value

    # enums and lists -----------------------------------------------------------------------
    def choice[E: StrEnum](self, key: str, kind: type[E], default: E | None = None) -> E:
        value = self._get(key)
        if value is None and default is not None:
            return default
        if isinstance(value, str):
            try:
                return kind(value)
            except ValueError:
                pass
        raise self._fail(key, "a known value")

    def sequence(self, key: str) -> list[object]:
        value = self._get(key)
        if value is None:
            return []
        if not isinstance(value, list | tuple):
            raise self._fail(key, "a list")
        return list(value)


# ---------------------------------------------------------------------------------------------
# Streams and media
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VideoStream:
    """One video stream as probed. ``index`` is the ffprobe stream index (for ``-map 0:N``)."""

    index: int
    codec: str
    width: int
    height: int
    profile: str | None = None
    level: int | None = None
    fps: float | None = None
    pix_fmt: str | None = None
    bit_depth: int = 8
    interlaced: bool = False
    hdr: HdrFormat = HdrFormat.NONE
    bit_rate: int | None = None
    default: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "codec": self.codec,
            "width": self.width,
            "height": self.height,
            "profile": self.profile,
            "level": self.level,
            "fps": self.fps,
            "pix_fmt": self.pix_fmt,
            "bit_depth": self.bit_depth,
            "interlaced": self.interlaced,
            "hdr": self.hdr.value,
            "bit_rate": self.bit_rate,
            "default": self.default,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("VideoStream", data)
        return cls(
            index=r.integer("index"),
            codec=r.text("codec"),
            width=r.integer("width"),
            height=r.integer("height"),
            profile=r.opt_text("profile"),
            level=r.opt_integer("level", minimum=None),
            fps=r.opt_number("fps"),
            pix_fmt=r.opt_text("pix_fmt"),
            bit_depth=r.integer_or("bit_depth", 8, minimum=1, maximum=32),
            interlaced=r.boolean_or("interlaced", False),
            hdr=r.choice("hdr", HdrFormat, HdrFormat.NONE),
            bit_rate=r.opt_integer("bit_rate"),
            default=r.boolean_or("default", False),
        )


@dataclass(frozen=True, slots=True)
class AudioStream:
    """One audio stream as probed."""

    index: int
    codec: str
    channels: int
    channel_layout: str | None = None
    sample_rate: int | None = None
    profile: str | None = None
    language: str | None = None
    title: str | None = None
    default: bool = False
    bit_rate: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "codec": self.codec,
            "channels": self.channels,
            "channel_layout": self.channel_layout,
            "sample_rate": self.sample_rate,
            "profile": self.profile,
            "language": self.language,
            "title": self.title,
            "default": self.default,
            "bit_rate": self.bit_rate,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("AudioStream", data)
        return cls(
            index=r.integer("index"),
            codec=r.text("codec"),
            channels=r.integer("channels"),
            channel_layout=r.opt_text("channel_layout"),
            sample_rate=r.opt_integer("sample_rate"),
            profile=r.opt_text("profile"),
            language=r.opt_text("language"),
            title=r.opt_text("title"),
            default=r.boolean_or("default", False),
            bit_rate=r.opt_integer("bit_rate"),
        )


@dataclass(frozen=True, slots=True)
class SubtitleStream:
    """One embedded subtitle stream. ``is_text`` is False for bitmap formats (PGS, VobSub, DVB)."""

    index: int
    codec: str
    is_text: bool
    language: str | None = None
    title: str | None = None
    default: bool = False
    forced: bool = False
    hearing_impaired: bool = False

    @property
    def burn_in_only(self) -> bool:
        """Bitmap (and unknown) tracks cannot become WebVTT; they can only be burned in (M3.5)."""
        return not self.is_text

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "codec": self.codec,
            "is_text": self.is_text,
            "language": self.language,
            "title": self.title,
            "default": self.default,
            "forced": self.forced,
            "hearing_impaired": self.hearing_impaired,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("SubtitleStream", data)
        is_text = r.opt_boolean("is_text")
        if is_text is None:
            raise InvalidDataError("SubtitleStream.is_text: expected a boolean")
        return cls(
            index=r.integer("index"),
            codec=r.text("codec"),
            is_text=is_text,
            language=r.opt_text("language"),
            title=r.opt_text("title"),
            default=r.boolean_or("default", False),
            forced=r.boolean_or("forced", False),
            hearing_impaired=r.boolean_or("hearing_impaired", False),
        )


@dataclass(frozen=True, slots=True)
class Chapter:
    """A chapter marker; ``start`` and ``end`` are seconds from the start of the file."""

    start: float
    end: float
    title: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end, "title": self.title}

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("Chapter", data)
        return cls(start=r.number("start"), end=r.number("end"), title=r.opt_text("title"))


def container_kind(format_name: str, suffix: str = "") -> str:
    """Canonical container name from an ffprobe ``format_name`` and the file suffix.

    ffprobe reports ``matroska,webm`` for both Matroska and WebM and ``mov,mp4,m4a,3gp,3g2,mj2`` for
    the whole MP4 family, so the suffix decides: ``.webm`` -> ``webm`` (any other Matroska file is
    ``matroska``), ``.mov`` -> ``mov``, anything else in the MP4 family -> ``mp4``. Other formats
    keep their first ffprobe name (``mpegts``, ``avi``, ``mp3``, ``ogg``, ``wav``, ``flac``,
    ``mpeg``). Capability profiles use these names.
    """
    names = [part.strip().lower() for part in format_name.split(",") if part.strip()]
    suffix = suffix.lower()
    if "matroska" in names:
        return "webm" if suffix == ".webm" else "matroska"
    if "mp4" in names or "mov" in names:
        return "mov" if suffix == ".mov" else "mp4"
    return names[0] if names else "unknown"


@dataclass(frozen=True, slots=True)
class MediaInfo:
    """Everything the decision engine and the UI need to know about one file."""

    path: Path
    format_name: str
    size: int
    duration: float | None = None
    bit_rate: int | None = None
    video: tuple[VideoStream, ...] = ()
    audio: tuple[AudioStream, ...] = ()
    subtitles: tuple[SubtitleStream, ...] = ()
    chapters: tuple[Chapter, ...] = ()
    faststart: bool | None = None
    """MP4 only: True when ``moov`` precedes ``mdat``, False when it is at the end, None unknown."""

    @property
    def container(self) -> str:
        """Canonical container name (see :func:`container_kind`)."""
        return container_kind(self.format_name, self.path.suffix)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "format_name": self.format_name,
            "size": self.size,
            "duration": self.duration,
            "bit_rate": self.bit_rate,
            "video": [item.to_dict() for item in self.video],
            "audio": [item.to_dict() for item in self.audio],
            "subtitles": [item.to_dict() for item in self.subtitles],
            "chapters": [item.to_dict() for item in self.chapters],
            "faststart": self.faststart,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("MediaInfo", data)
        return cls(
            path=Path(r.text("path")),
            format_name=r.text("format_name"),
            size=r.integer("size"),
            duration=r.opt_number("duration"),
            bit_rate=r.opt_integer("bit_rate"),
            video=tuple(VideoStream.from_dict(v) for v in r.sequence("video")),
            audio=tuple(AudioStream.from_dict(a) for a in r.sequence("audio")),
            subtitles=tuple(SubtitleStream.from_dict(s) for s in r.sequence("subtitles")),
            chapters=tuple(Chapter.from_dict(c) for c in r.sequence("chapters")),
            faststart=r.opt_boolean("faststart"),
        )


# ---------------------------------------------------------------------------------------------
# Play plan
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlayPlan:
    """What to do with one file for one device. Produced by ``core/decision.py`` (M1.3).

    ``video_codec`` and ``audio_codec`` are ``"copy"`` or the target codec family (``"h264"``,
    ``"aac"``, ``"ac3"``). ``container`` is the container the device receives. ``reasons`` are
    stable reason codes, ordered as the decision engine met them. The constructor refuses plans that
    contradict their mode, so a ``DIRECT`` plan can never carry a re-encode.
    """

    mode: PlayMode
    container: str
    video_index: int | None
    audio_index: int | None
    video_codec: str = COPY
    audio_codec: str = COPY
    audio_channels: int | None = None
    max_width: int | None = None
    max_height: int | None = None
    max_fps: float | None = None
    deinterlace: bool = False
    tone_map: bool = False
    burn_subtitle_index: int | None = None
    reasons: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        video_copy = self.video_codec == COPY
        audio_copy = self.audio_codec == COPY
        video_work = (
            self.max_width is not None
            or self.max_height is not None
            or self.max_fps is not None
            or self.deinterlace
            or self.tone_map
            or self.burn_subtitle_index is not None
        )
        problem: str | None = None
        match self.mode:
            case PlayMode.DIRECT | PlayMode.REMUX:
                if not (video_copy and audio_copy):
                    problem = "direct and remux plans copy both streams"
            case PlayMode.AUDIO_TRANSCODE:
                if not video_copy or audio_copy:
                    problem = "an audio transcode copies video and re-encodes audio"
            case PlayMode.VIDEO_TRANSCODE:
                if video_copy:
                    problem = "a video transcode re-encodes video"
        if problem is None and video_work and (video_copy or self.video_index is None):
            problem = "scaling, fps, deinterlace, tone-map and burn-in need a re-encoded video"
        if problem is None and not audio_copy and self.audio_index is None:
            problem = "an audio re-encode needs an audio stream"
        if problem is None and not video_copy and self.video_index is None:
            problem = "a video re-encode needs a video stream"
        if problem is None and self.audio_channels is not None and audio_copy:
            problem = "audio_channels applies to a re-encoded audio stream"
        if problem is None:
            problem = self._bad_number()
        if problem is not None:
            raise InvalidDataError(f"PlayPlan: {problem}")

    def _bad_number(self) -> str | None:
        for value in (self.video_index, self.audio_index, self.burn_subtitle_index):
            if value is not None and value < 0:
                return "stream indexes cannot be negative"
        for count in (self.audio_channels, self.max_width, self.max_height):
            if count is not None and count < 1:
                return "channels and sizes must be positive"
        if self.max_fps is not None and not (math.isfinite(self.max_fps) and self.max_fps > 0):
            return "max_fps must be positive and finite"
        return None

    def explain(self) -> tuple[str, ...]:
        """The reasons as plain sentences, in the order the engine met them ("Why transcoding?")."""
        return explain_reasons(self.reasons)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "container": self.container,
            "video_index": self.video_index,
            "audio_index": self.audio_index,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "audio_channels": self.audio_channels,
            "max_width": self.max_width,
            "max_height": self.max_height,
            "max_fps": self.max_fps,
            "deinterlace": self.deinterlace,
            "tone_map": self.tone_map,
            "burn_subtitle_index": self.burn_subtitle_index,
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("PlayPlan", data)
        reasons = r.sequence("reasons")
        if not all(isinstance(item, str) for item in reasons):
            raise InvalidDataError("PlayPlan.reasons: expected a list of strings")
        return cls(
            mode=r.choice("mode", PlayMode),
            container=r.text("container"),
            video_index=r.opt_integer("video_index"),
            audio_index=r.opt_integer("audio_index"),
            video_codec=r.text_or("video_codec", COPY),
            audio_codec=r.text_or("audio_codec", COPY),
            audio_channels=r.opt_integer("audio_channels", minimum=1),
            max_width=r.opt_integer("max_width", minimum=1),
            max_height=r.opt_integer("max_height", minimum=1),
            max_fps=r.opt_number("max_fps"),
            deinterlace=r.boolean_or("deinterlace", False),
            tone_map=r.boolean_or("tone_map", False),
            burn_subtitle_index=r.opt_integer("burn_subtitle_index"),
            reasons=tuple(str(item) for item in reasons),
        )


# ---------------------------------------------------------------------------------------------
# Device and playlist item
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Device:
    """A Cast device as discovered or entered by hand.

    ``cast_type`` is pychromecast's ``cast`` / ``audio`` / ``group``. ``profile_override`` is a
    capability profile id chosen by the user (see ``core/devices.py``), or None.
    """

    uuid: str
    name: str
    host: str
    port: int = 8009
    model_name: str | None = None
    cast_type: str = "cast"
    profile_override: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "name": self.name,
            "host": self.host,
            "port": self.port,
            "model_name": self.model_name,
            "cast_type": self.cast_type,
            "profile_override": self.profile_override,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("Device", data)
        return cls(
            uuid=r.text("uuid"),
            name=r.text("name"),
            host=r.text("host"),
            port=r.integer_or("port", 8009, minimum=1, maximum=65535),
            model_name=r.opt_text("model_name"),
            cast_type=r.text_or("cast_type", "cast"),
            profile_override=r.opt_text("profile_override"),
        )


@dataclass(frozen=True, slots=True)
class PlaylistItem:
    """One playlist entry. ``item_id`` is unique inside the playlist (a file can appear twice)."""

    item_id: str
    path: Path
    title: str | None = None
    fingerprint: str | None = None
    duration: float | None = None

    @property
    def display_title(self) -> str:
        """The title, or the file name without its extension."""
        return self.title if self.title else self.path.stem

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "path": str(self.path),
            "title": self.title,
            "fingerprint": self.fingerprint,
            "duration": self.duration,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        r = _Reader("PlaylistItem", data)
        return cls(
            item_id=r.text("item_id"),
            path=Path(r.text("path")),
            title=r.opt_text("title"),
            fingerprint=r.opt_text("fingerprint"),
            duration=r.opt_number("duration"),
        )
