"""Events and the snapshot: everything the core tells a front end (M4.1).

The :class:`Snapshot` is the whole state a front end renders, split into sections (``state``,
``progress``, ``devices``, ``volume``, ``queue``, ``plan``, ``tracks``, ``settings``,
``playlists``, ``thumbnails``, ``power``, ``media``). Each :class:`SectionEvent` carries the new
value of exactly one section, in a field with the section's name, so a front end keeps its copy
current with ``snapshot = snapshot.apply(event)``. A new client (a WebSocket that just connected,
the Qt window at start) gets the snapshot first, then events.
:class:`ErrorOccurred` changes no section.

All of them serialise to JSON through ``core/messages.py`` like the commands do; ``decode_event``
also decodes a snapshot (type ``snapshot``), so one stream carries both.

Privacy: no message holds a file path, a device address, a token or raw exception text. The one
exception is the ``settings`` section: it holds the folders the user chose (temp folder, ffmpeg
path, web library folders) so a settings view can show them; the PIN is never in it. Queue
entries carry a title (the file name without its extension when the item has no title), devices
their uuid and name, the plan's ffmpeg command file names without directories, errors only a
stable code from ``core/errors.py`` (``errors.user_text`` gives the sentence to show).

Throttling (M4.3 applies it, :class:`EventThrottle` decides): ``PositionChanged`` is the only
frequent event and is let through at most once per ``position_interval`` (1 s); any other event is
let through at once and makes the next ``PositionChanged`` pass too, so the first position after a
state change, a seek or a new load is never held back. A dropped position is not sent later; the
next one, at most one interval away while playing, replaces it, and ``Snapshot`` always holds the
latest value.
"""

import dataclasses
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Self

from chromecastplaylist.core.devices import PROFILES, user_profiles
from chromecastplaylist.core.errors import InvalidDataError
from chromecastplaylist.core.logging import format_command, strip_directories
from chromecastplaylist.core.messages import (
    Message,
    build_registry,
    check_id,
    check_number,
    decode,
    decode_fields,
    loads,
)
from chromecastplaylist.core.models import (
    AudioStream,
    Device,
    HdrFormat,
    MediaInfo,
    PlaylistItem,
    PlayMode,
    PlayPlan,
    SubtitleStream,
    VideoStream,
)
from chromecastplaylist.core.playlists import Playlist, RepeatMode, SortKey
from chromecastplaylist.core.settings import Settings

if TYPE_CHECKING:
    from chromecastplaylist.core.subtitles import ExternalSubtitle

_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class PlayerState(StrEnum):
    """Player states (the transitions are M4.2's)."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    IDLE = "idle"
    LOADING = "loading"
    BUFFERING = "buffering"
    PLAYING = "playing"
    PAUSED = "paused"
    FINISHED = "finished"


class TrackKind(StrEnum):
    AUDIO = "audio"
    SUBTITLE = "subtitle"


# ---------------------------------------------------------------------------------------------
# Snapshot sections
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Progress:
    """Media time in seconds (offset already applied). ``buffered_*``: the written part of a
    growing output, both set or both None."""

    position: float = 0.0
    duration: float | None = None
    buffered_start: float | None = None
    buffered_end: float | None = None

    def __post_init__(self) -> None:
        check_number("progress.position", self.position)
        for name in ("duration", "buffered_start", "buffered_end"):
            value = getattr(self, name)
            if value is not None:
                check_number(f"progress.{name}", value)
        start, end = self.buffered_start, self.buffered_end
        if (start is None) != (end is None) or (
            start is not None and end is not None and start > end
        ):
            raise InvalidDataError("progress.buffered: expected start <= end, both or neither set")


@dataclass(frozen=True, slots=True)
class DeviceSummary:
    """What a front end shows of a device: no address. ``profile_override``: the profile id the
    user pinned (``SetProfileOverride``); None: picked automatically."""

    uuid: str
    name: str
    model_name: str | None = None
    cast_type: str = "cast"
    profile_override: str | None = None

    def __post_init__(self) -> None:
        check_id("device.uuid", self.uuid)
        if self.profile_override is not None:
            check_id("device.profile_override", self.profile_override)

    @classmethod
    def from_device(cls, device: Device) -> Self:
        return cls(device.uuid, device.name, device.model_name, device.cast_type)


@dataclass(frozen=True, slots=True)
class ProfileOption:
    """A capability profile a user can pin to a device: ``id`` goes into ``SetProfileOverride``,
    ``name`` is what a front end shows."""

    id: str
    name: str

    def __post_init__(self) -> None:
        check_id("profile.id", self.id)


PROFILE_OPTIONS: tuple[ProfileOption, ...] = tuple(
    ProfileOption(p.id, p.display_name) for p in PROFILES.values()
)
"""Every built-in profile, in the order of ``devices.PROFILES``."""


def profile_options() -> tuple[ProfileOption, ...]:
    """:data:`PROFILE_OPTIONS` plus the exported profiles loaded at start (M9.6.3)."""
    return PROFILE_OPTIONS + tuple(ProfileOption(p.id, p.display_name) for p in user_profiles())


@dataclass(frozen=True, slots=True)
class ManualDevice:
    """An address the user entered (``AddManualDevice``), so it can be shown and removed.
    ``uuid``: the device found at it; None: offline (nothing answers there now)."""

    host: str
    uuid: str | None = None

    def __post_init__(self) -> None:
        check_id("manual.host", self.host)
        if self.uuid is not None:
            check_id("manual.uuid", self.uuid)


@dataclass(frozen=True, slots=True)
class DeviceState:
    """Known devices, the uuid of the selected one (None: not casting), the profiles a device
    can be pinned to, and the manually entered addresses (the only addresses in a snapshot)."""

    available: tuple[DeviceSummary, ...] = ()
    selected: str | None = None
    profiles: tuple[ProfileOption, ...] = PROFILE_OPTIONS
    manual: tuple[ManualDevice, ...] = ()


@dataclass(frozen=True, slots=True)
class VolumeState:
    """Device volume 0.0 to 1.0; ``level`` is None until a device reported it."""

    level: float | None = None
    muted: bool = False

    def __post_init__(self) -> None:
        if self.level is not None:
            check_number("volume.level", self.level, maximum=1.0)


@dataclass(frozen=True, slots=True)
class QueueEntry:
    """One row (M6.9, spec N2). ``duration``: known from the item or the file's last probe.
    ``resume_position``: where ``Play`` resumes the item when ``resume_on_play`` is on (seconds,
    after the resume rule; None: from the start); only a playlist's remembered item has one.
    ``watched``: the library's watched mark of the file. ``missing``: the file was not there at
    the last check (start, add, load). ``audio_language`` / ``subtitle_language``: languages of
    the remembered audio and subtitle choice of the file (None: not chosen, unknown language, or
    subtitles chosen off). ``mode``: the ``PlayMode`` of the last plan made for the file."""

    item_id: str
    title: str
    duration: float | None = None
    resume_position: float | None = None
    watched: bool = False
    missing: bool = False
    audio_language: str | None = None
    subtitle_language: str | None = None
    mode: PlayMode | None = None

    def __post_init__(self) -> None:
        check_id("queue_entry.item_id", self.item_id)
        if self.duration is not None:
            check_number("queue_entry.duration", self.duration)
        if self.resume_position is not None:
            check_number("queue_entry.resume_position", self.resume_position)

    @classmethod
    def from_item(cls, item: PlaylistItem) -> Self:
        return cls(item.item_id, item.display_title, item.duration)


@dataclass(frozen=True, slots=True)
class QueueState:
    """The active playlist in play order (shuffled while shuffle is on) and the current item."""

    entries: tuple[QueueEntry, ...] = ()
    current_item_id: str | None = None


@dataclass(frozen=True, slots=True)
class PlaylistInfo:
    """One named playlist; ``entries`` in manual order (the queue section has the play order).

    The "Continue" candidate (M6.10, spec N9): ``remembered_item_id`` is the item ``Play``
    resumes in this playlist (M5.8) and ``stopped_at`` the raw stored position where it was
    stopped (seconds; None without a remembered item). The entry of that item carries the
    position ``Play`` would really start at (``QueueEntry.resume_position``, after the resume
    rule), its title and duration. ``stopped_at`` follows pause, stop, seek, takeover, device
    loss and exit; the periodic save while playing is not sent until the next of those.
    """

    playlist_id: str
    name: str
    entries: tuple[QueueEntry, ...] = ()
    repeat: RepeatMode = RepeatMode.OFF
    shuffle: bool = False
    sort: SortKey | None = None
    remembered_item_id: str | None = None
    stopped_at: float | None = None

    def __post_init__(self) -> None:
        check_id("playlist.playlist_id", self.playlist_id)
        if self.remembered_item_id is not None:
            check_id("playlist.remembered_item_id", self.remembered_item_id)
        if self.stopped_at is not None:
            check_number("playlist.stopped_at", self.stopped_at)

    @classmethod
    def of(
        cls,
        playlist: Playlist,
        entry: Callable[[PlaylistItem], QueueEntry] = QueueEntry.from_item,
    ) -> Self:
        entries = tuple(entry(item) for item in playlist.items)
        return cls(
            playlist.playlist_id,
            playlist.name,
            entries,
            playlist.repeat,
            playlist.shuffle,
            playlist.sort,
            playlist.remembered,
            None if playlist.remembered is None else playlist.remembered_at,
        )


@dataclass(frozen=True, slots=True)
class PlaylistsState:
    """All playlists (tabs) and the id of the active one, which the queue plays."""

    playlists: tuple[PlaylistInfo, ...] = ()
    active_id: str | None = None


@dataclass(frozen=True, slots=True)
class Track:
    """One audio or subtitle track of the current item.

    ``id`` is what ``SelectAudio`` / ``SelectSubtitle`` send back: ``a:<index>`` for an audio
    stream and ``s:<index>`` for an embedded subtitle stream (ffprobe index), ``x:<n>`` for the
    n-th external subtitle file of the item (discovery order, then manual additions).
    ``needs_burn_in``: a bitmap subtitle, shown only by re-encoding the video.
    """

    id: str
    kind: TrackKind
    codec: str
    language: str | None = None
    title: str | None = None
    channels: int | None = None
    default: bool = False
    forced: bool = False
    hearing_impaired: bool = False
    external: bool = False
    needs_burn_in: bool = False

    def __post_init__(self) -> None:
        check_id("track.id", self.id)

    @classmethod
    def from_audio(cls, stream: AudioStream) -> Self:
        return cls(
            id=f"a:{stream.index}",
            kind=TrackKind.AUDIO,
            codec=stream.codec,
            language=stream.language,
            title=stream.title,
            channels=stream.channels,
            default=stream.default,
        )

    @classmethod
    def from_subtitle(cls, stream: SubtitleStream) -> Self:
        return cls(
            id=f"s:{stream.index}",
            kind=TrackKind.SUBTITLE,
            codec=stream.codec,
            language=stream.language,
            title=stream.title,
            default=stream.default,
            forced=stream.forced,
            hearing_impaired=stream.hearing_impaired,
            needs_burn_in=not stream.is_text,
        )

    @classmethod
    def from_external(cls, subtitle: "ExternalSubtitle", number: int) -> Self:
        """``number``: position in the item's external list. The file name is not exposed."""
        return cls(
            id=f"x:{number}",
            kind=TrackKind.SUBTITLE,
            codec=subtitle.format,
            language=subtitle.language,
            default=subtitle.default,
            forced=subtitle.forced,
            hearing_impaired=subtitle.hearing_impaired,
            external=True,
        )


@dataclass(frozen=True, slots=True)
class PlanInfo:
    """The plan section, for the "Why transcoding?" panel (M4.6.2).

    ``reasons``: the plan's reason codes as sentences (``PlayPlan.explain()``), so a front end
    without the Python table (the web page) shows the same text. ``command``: the exact ffmpeg
    command of the latest job started for this plan (a seek restart replaces it), as one shell
    line with every path cut to its basename and secrets masked: the snapshot reaches the web UI,
    which never shows server directories (user decision 2026-11-15). None while no job started
    yet and for a direct plan (no ffmpeg runs).
    """

    plan: PlayPlan
    reasons: tuple[str, ...] = ()
    command: str | None = None

    @classmethod
    def of(cls, plan: PlayPlan, argv: Sequence[str] | None = None) -> Self:
        command = None if argv is None else format_command(strip_directories(argv))
        return cls(plan, plan.explain(), command)


@dataclass(frozen=True, slots=True)
class TrackState:
    """Tracks of the current item and the selection; ``subtitle_id`` None: subtitles off."""

    available: tuple[Track, ...] = ()
    audio_id: str | None = None
    subtitle_id: str | None = None
    subtitle_delay_ms: int = 0


class ThumbnailStatus(StrEnum):
    """``pending``: a sprite may come for the current item; ``unavailable``: none will (M8.2)."""

    PENDING = "pending"
    READY = "ready"
    UNAVAILABLE = "unavailable"


THUMB_KEY = re.compile(r"[0-9a-f]{32}")
"""A sprite key: blake2b-128 of the file's fingerprint, lower-case hex (``core/thumbnails.py``)."""


@dataclass(frozen=True, slots=True)
class ThumbnailInfo:
    """The seek-preview sprite of the current item (M8.2, seek-preview spec 3.1). ``key`` names
    the cached sheets (only when ``ready``); frame ``i`` shows ``i * interval_s`` and sits in
    sheet ``i // (columns * rows)``. No path or file name: the key is opaque."""

    item_id: str
    status: ThumbnailStatus
    key: str | None = None
    interval_s: float = 0.0
    count: int = 0
    columns: int = 10
    rows: int = 10
    frame_width: int = 160
    frame_height: int = 90
    sheets: int = 0

    def __post_init__(self) -> None:
        check_id("thumbnails.item_id", self.item_id)
        if self.key is not None and not THUMB_KEY.fullmatch(self.key):
            raise InvalidDataError("thumbnails.key: expected 32 lower-case hex digits")
        if self.status is ThumbnailStatus.READY and self.key is None:
            raise InvalidDataError("thumbnails.key: required when ready")
        check_number("thumbnails.interval_s", self.interval_s)


SettingsSubset = Settings
"""The settings section: every setting except the PIN (``core/settings.py``, M5.6)."""


@dataclass(frozen=True, slots=True)
class PowerState:
    """Host computer shutdown capability, armed flag and active countdown (M11.21)."""

    can_shutdown: bool = False
    shutdown_after_current: bool = False
    countdown_remaining_s: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.can_shutdown, bool):
            raise InvalidDataError("power.can_shutdown: expected a boolean")
        if not isinstance(self.shutdown_after_current, bool):
            raise InvalidDataError("power.shutdown_after_current: expected a boolean")
        if self.countdown_remaining_s is not None and (
            isinstance(self.countdown_remaining_s, bool)
            or not isinstance(self.countdown_remaining_s, int)
            or self.countdown_remaining_s < 0
        ):
            raise InvalidDataError("power.countdown_remaining_s: expected a non-negative integer")

    def to_dict(self) -> dict[str, Any]:
        return {
            "can_shutdown": self.can_shutdown,
            "shutdown_after_current": self.shutdown_after_current,
            "countdown_remaining_s": self.countdown_remaining_s,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        return decode_fields(cls, data, "power")


def _check_int(
    owner: str, value: int, *, minimum: int | None = 0, maximum: int | None = None
) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidDataError(f"{owner}: expected an integer")
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise InvalidDataError(f"{owner}: expected an integer in range")


@dataclass(frozen=True, slots=True)
class VideoSummary:
    """Path-free summary of the active video stream (M11.34, desktop spec 13 N14)."""

    codec: str
    width: int
    height: int
    profile: str | None = None
    level: int | None = None
    fps: float | None = None
    bit_depth: int = 8
    interlaced: bool = False
    hdr: HdrFormat = HdrFormat.NONE
    bit_rate: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.codec, str):
            raise InvalidDataError("video_summary.codec: expected a string")
        _check_int("video_summary.width", self.width)
        _check_int("video_summary.height", self.height)
        if self.profile is not None and not isinstance(self.profile, str):
            raise InvalidDataError("video_summary.profile: expected a string")
        if self.level is not None:
            _check_int("video_summary.level", self.level, minimum=None)
        if self.fps is not None:
            check_number("video_summary.fps", self.fps)
        _check_int("video_summary.bit_depth", self.bit_depth, minimum=1, maximum=32)
        if not isinstance(self.interlaced, bool):
            raise InvalidDataError("video_summary.interlaced: expected a boolean")
        if not isinstance(self.hdr, HdrFormat):
            raise InvalidDataError("video_summary.hdr: expected a known value")
        if self.bit_rate is not None:
            _check_int("video_summary.bit_rate", self.bit_rate)

    @classmethod
    def from_stream(cls, stream: VideoStream) -> Self:
        return cls(
            codec=stream.codec,
            width=stream.width,
            height=stream.height,
            profile=stream.profile,
            level=stream.level,
            fps=stream.fps,
            bit_depth=stream.bit_depth,
            interlaced=stream.interlaced,
            hdr=stream.hdr,
            bit_rate=stream.bit_rate,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "codec": self.codec,
            "width": self.width,
            "height": self.height,
            "profile": self.profile,
            "level": self.level,
            "fps": self.fps,
            "bit_depth": self.bit_depth,
            "interlaced": self.interlaced,
            "hdr": self.hdr.value,
            "bit_rate": self.bit_rate,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        return decode_fields(cls, data, "video_summary")


@dataclass(frozen=True, slots=True)
class AudioSummary:
    """Path-free summary of the active audio stream (M11.34, desktop spec 13 N14)."""

    codec: str
    channels: int
    channel_layout: str | None = None
    sample_rate: int | None = None
    bit_rate: int | None = None
    profile: str | None = None
    language: str | None = None
    title: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.codec, str):
            raise InvalidDataError("audio_summary.codec: expected a string")
        _check_int("audio_summary.channels", self.channels)
        for name in ("channel_layout", "profile", "language", "title"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise InvalidDataError(f"audio_summary.{name}: expected a string")
        if self.sample_rate is not None:
            _check_int("audio_summary.sample_rate", self.sample_rate)
        if self.bit_rate is not None:
            _check_int("audio_summary.bit_rate", self.bit_rate)

    @classmethod
    def from_stream(cls, stream: AudioStream) -> Self:
        return cls(
            codec=stream.codec,
            channels=stream.channels,
            channel_layout=stream.channel_layout,
            sample_rate=stream.sample_rate,
            bit_rate=stream.bit_rate,
            profile=stream.profile,
            language=stream.language,
            title=stream.title,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "codec": self.codec,
            "channels": self.channels,
            "channel_layout": self.channel_layout,
            "sample_rate": self.sample_rate,
            "bit_rate": self.bit_rate,
            "profile": self.profile,
            "language": self.language,
            "title": self.title,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        return decode_fields(cls, data, "audio_summary")


def _pick_video(info: MediaInfo, plan: PlayPlan | None) -> VideoStream | None:
    if not info.video:
        return None
    if plan is None:
        return info.video[0]
    if plan.video_index is None:
        return None
    return next((v for v in info.video if v.index == plan.video_index), info.video[0])


def _pick_audio(
    info: MediaInfo, plan: PlayPlan | None, tracks: TrackState | None
) -> AudioStream | None:
    if not info.audio:
        return None
    index: int | None = None
    if plan is not None and plan.audio_index is not None:
        index = plan.audio_index
    elif tracks is not None and tracks.audio_id is not None:
        head, _, tail = tracks.audio_id.partition(":")
        if head == "a" and tail.isdigit():
            index = int(tail)
    elif plan is not None:
        return None
    if index is not None:
        found = next((a for a in info.audio if a.index == index), None)
        if found is not None:
            return found
    return info.audio[0]


@dataclass(frozen=True, slots=True)
class WebSourceSummary:
    """Path- and URL-free source block for Now Playing on web streams (design 4.5, 10.5)."""

    domain: str
    server_label: str | None = None
    browser: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.domain, str) or not self.domain:
            raise InvalidDataError("web_source.domain: expected a non-empty string")
        for name in ("server_label", "browser"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise InvalidDataError(f"web_source.{name}: expected a string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "server_label": self.server_label,
            "browser": self.browser,
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        return decode_fields(cls, data, "web_source")


@dataclass(frozen=True, slots=True)
class MediaSummary:
    """Path-free probed metadata summary of the current item (M11.34, desktop spec 13 N14)."""

    container: str
    size: int
    duration: float | None = None
    bit_rate: int | None = None
    faststart: bool | None = None
    chapter_count: int = 0
    video: VideoSummary | None = None
    audio: AudioSummary | None = None
    source: WebSourceSummary | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.container, str):
            raise InvalidDataError("media_summary.container: expected a string")
        _check_int("media_summary.size", self.size)
        if self.duration is not None:
            check_number("media_summary.duration", self.duration)
        if self.bit_rate is not None:
            _check_int("media_summary.bit_rate", self.bit_rate)
        if self.faststart is not None and not isinstance(self.faststart, bool):
            raise InvalidDataError("media_summary.faststart: expected a boolean")
        _check_int("media_summary.chapter_count", self.chapter_count)
        if self.video is not None and not isinstance(self.video, VideoSummary):
            raise InvalidDataError("media_summary.video: expected an object")
        if self.audio is not None and not isinstance(self.audio, AudioSummary):
            raise InvalidDataError("media_summary.audio: expected an object")
        if self.source is not None and not isinstance(self.source, WebSourceSummary):
            raise InvalidDataError("media_summary.source: expected an object")

    @classmethod
    def from_media(
        cls,
        info: MediaInfo,
        plan: PlayPlan | None,
        tracks: TrackState | None = None,
        *,
        source: WebSourceSummary | None = None,
    ) -> Self:
        video = _pick_video(info, plan)
        audio = _pick_audio(info, plan, tracks)
        return cls(
            container=info.container,
            size=info.size,
            duration=info.duration,
            bit_rate=info.bit_rate,
            faststart=info.faststart,
            chapter_count=len(info.chapters),
            video=None if video is None else VideoSummary.from_stream(video),
            audio=None if audio is None else AudioSummary.from_stream(audio),
            source=source,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "container": self.container,
            "size": self.size,
            "duration": self.duration,
            "bit_rate": self.bit_rate,
            "faststart": self.faststart,
            "chapter_count": self.chapter_count,
            "video": None if self.video is None else self.video.to_dict(),
            "audio": None if self.audio is None else self.audio.to_dict(),
            "source": None if self.source is None else self.source.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        return decode_fields(cls, data, "media_summary")


class ExtensionStatus(StrEnum):
    """Browser extension connection state as shown in the Web stream view (design 4.3, 10.1)."""

    NOT_CONNECTED = "not_connected"
    DISCONNECTED = "disconnected"
    OFF = "off"
    CONNECTED = "connected"
    UNAVAILABLE = "unavailable"


class WebStreamPhase(StrEnum):
    """Lifecycle phase of the Web stream view (design 4.4, 10.1)."""

    IDLE = "idle"
    READY = "ready"
    LOADING = "loading"
    PLAYING = "playing"
    SWITCHING = "switching"
    NEEDS_CLICK = "needs_click"
    NEEDS_BROWSER = "needs_browser"
    NEEDS_TAB = "needs_tab"
    NEEDS_PICK = "needs_pick"
    REFRESHING = "refreshing"


class SwitchStep(StrEnum):
    """Sub-step shown in the 3-step episode switch notice (design 4.3, 10.1)."""

    OPENED = "opened"
    CAPTURING = "capturing"
    STARTING = "starting"


class PlaybackSource(StrEnum):
    """Which source currently owns playback on the Chromecast (design 10.1)."""

    QUEUE = "queue"
    WEB_STREAM = "web_stream"


@dataclass(frozen=True, slots=True)
class WebStreamExtension:
    """Public, secret-free extension status (pairing codes never appear here)."""

    status: ExtensionStatus = ExtensionStatus.NOT_CONNECTED
    browser: str | None = None


@dataclass(frozen=True, slots=True)
class WebStreamSummary:
    """URL-free summary of the latest stream sent by the browser extension (design 10.1)."""

    domain: str
    title: str
    season: int | None = None
    episode: int | None = None
    episode_title: str | None = None
    audio_label: str | None = None
    server_label: str | None = None
    height: int | None = None
    subtitle_languages: tuple[str, ...] = ()
    subtitle_count: int = 0
    sent_at: float = 0.0
    page_key: str = ""
    duration: float | None = None
    resume_position: float | None = None
    watched: bool = False
    has_poster: bool = False
    has_favicon: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.domain, str) or not self.domain:
            raise InvalidDataError("web_stream_summary.domain: expected a non-empty string")
        if not isinstance(self.title, str):
            raise InvalidDataError("web_stream_summary.title: expected a string")
        _check_int("web_stream_summary.subtitle_count", self.subtitle_count)
        check_number("web_stream_summary.sent_at", self.sent_at)
        if self.height is not None:
            _check_int("web_stream_summary.height", self.height, minimum=1)
        if self.duration is not None:
            check_number("web_stream_summary.duration", self.duration)
        if self.resume_position is not None:
            check_number("web_stream_summary.resume_position", self.resume_position)


@dataclass(frozen=True, slots=True)
class WebStreamEpisode:
    """URL-free row in the Web stream episode list (design 4.3, 10.1)."""

    number: int | None = None
    label: str = ""
    title: str | None = None
    current: bool = False
    watched: bool = False
    opened: bool = False
    resume_fraction: float | None = None
    remaining_s: float | None = None

    def __post_init__(self) -> None:
        if self.resume_fraction is not None:
            check_number("web_stream_episode.resume_fraction", self.resume_fraction, maximum=1.0)
        if self.remaining_s is not None:
            check_number("web_stream_episode.remaining_s", self.remaining_s)


@dataclass(frozen=True, slots=True)
class WebStreamState:
    """Snapshot section ``web_stream`` (FT2.6, design 10.1): never holds URLs, headers or tokens."""

    extension: WebStreamExtension = field(default_factory=WebStreamExtension)
    stream: WebStreamSummary | None = None
    episodes: tuple[WebStreamEpisode, ...] = ()
    up_next: int | None = None
    up_next_index: int | None = None
    phase: WebStreamPhase = WebStreamPhase.IDLE
    target_episode: int | None = None
    switch_step: SwitchStep | None = None
    current_source: PlaybackSource = PlaybackSource.QUEUE
    playing_title: str | None = None


# ---------------------------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Event(Message):
    """Base of every event."""


@dataclass(frozen=True, slots=True)
class SectionEvent(Event):
    """An event whose only field is the new value of the snapshot section of the same name."""


@dataclass(frozen=True, slots=True)
class StateChanged(SectionEvent):
    TYPE: ClassVar[str] = "state_changed"
    state: PlayerState


@dataclass(frozen=True, slots=True)
class PositionChanged(SectionEvent):
    """Throttled (see the module docstring)."""

    TYPE: ClassVar[str] = "position_changed"
    progress: Progress


@dataclass(frozen=True, slots=True)
class DevicesChanged(SectionEvent):
    TYPE: ClassVar[str] = "devices_changed"
    devices: DeviceState


@dataclass(frozen=True, slots=True)
class VolumeChanged(SectionEvent):
    TYPE: ClassVar[str] = "volume_changed"
    volume: VolumeState


@dataclass(frozen=True, slots=True)
class QueueChanged(SectionEvent):
    TYPE: ClassVar[str] = "queue_changed"
    queue: QueueState


@dataclass(frozen=True, slots=True)
class PlaylistsChanged(SectionEvent):
    TYPE: ClassVar[str] = "playlists_changed"
    playlists: PlaylistsState


@dataclass(frozen=True, slots=True)
class PlanChanged(SectionEvent):
    """The plan of the current item (None: nothing loaded) with reasons and ffmpeg command."""

    TYPE: ClassVar[str] = "plan_changed"
    plan: PlanInfo | None


@dataclass(frozen=True, slots=True)
class TracksChanged(SectionEvent):
    TYPE: ClassVar[str] = "tracks_changed"
    tracks: TrackState


@dataclass(frozen=True, slots=True)
class SettingsChanged(SectionEvent):
    TYPE: ClassVar[str] = "settings_changed"
    settings: Settings


@dataclass(frozen=True, slots=True)
class ThumbnailsChanged(SectionEvent):
    """The current item's seek-preview sprite (None: nothing loaded, or sprites are off)."""

    TYPE: ClassVar[str] = "thumbnails_changed"
    thumbnails: ThumbnailInfo | None


@dataclass(frozen=True, slots=True)
class PowerChanged(SectionEvent):
    """Host computer shutdown state changed (M11.21; immediate, never throttled)."""

    TYPE: ClassVar[str] = "power_changed"
    power: PowerState


@dataclass(frozen=True, slots=True)
class MediaChanged(SectionEvent):
    """Probed metadata summary of the current item (None: nothing playing/loaded, M11.34)."""

    TYPE: ClassVar[str] = "media_changed"
    media: MediaSummary | None


@dataclass(frozen=True, slots=True)
class WebStreamChanged(SectionEvent):
    """Web stream state changed (FT2.6, design 10.3)."""

    TYPE: ClassVar[str] = "web_stream_changed"
    web_stream: WebStreamState


@dataclass(frozen=True, slots=True)
class ErrorOccurred(Event):
    """Something failed. ``code``: a stable code (``core/errors.py``) a front end maps to text.
    ``skipped``: the item failed during an auto-advance and the core went on to the next one
    (M6.9.3; spec 9.1 "The item is skipped."). ``detail``: a stable token that refines the user
    text (``user_text(code, detail)``), e.g. the missing filter of ``transcode_filter_missing``
    (M9.4.5)."""

    TYPE: ClassVar[str] = "error"
    code: str
    item_id: str | None = None
    skipped: bool = False
    detail: str | None = None

    def __post_init__(self) -> None:
        if not _ERROR_CODE.fullmatch(self.code):
            raise InvalidDataError("error.code: expected a stable error code")
        if self.detail is not None and not _ERROR_CODE.fullmatch(self.detail):
            raise InvalidDataError("error.detail: expected a stable token")


@dataclass(frozen=True, slots=True)
class Snapshot(Event):
    """The full state; ``Snapshot()`` is the state before anything happened."""

    TYPE: ClassVar[str] = "snapshot"
    state: PlayerState = PlayerState.DISCONNECTED
    progress: Progress = Progress()
    devices: DeviceState = DeviceState()
    volume: VolumeState = VolumeState()
    queue: QueueState = QueueState()
    plan: PlanInfo | None = None
    tracks: TrackState = TrackState()
    settings: Settings = Settings()  # noqa: RUF009  # frozen, so a shared default is safe
    playlists: PlaylistsState = PlaylistsState()
    thumbnails: ThumbnailInfo | None = None
    power: PowerState = field(default_factory=PowerState)
    media: MediaSummary | None = None
    web_stream: WebStreamState = field(default_factory=WebStreamState)

    def apply(self, event: Event) -> "Snapshot":
        """The snapshot after ``event``: a section event replaces its section, a snapshot replaces
        everything, any other event changes nothing."""
        if isinstance(event, Snapshot):
            return event
        if isinstance(event, SectionEvent):
            (section,) = dataclasses.fields(event)
            return dataclasses.replace(self, **{section.name: getattr(event, section.name)})
        return self


EVENT_TYPES: tuple[type[Event], ...] = (
    StateChanged,
    PositionChanged,
    DevicesChanged,
    VolumeChanged,
    QueueChanged,
    PlaylistsChanged,
    PlanChanged,
    TracksChanged,
    SettingsChanged,
    ThumbnailsChanged,
    PowerChanged,
    MediaChanged,
    WebStreamChanged,
    ErrorOccurred,
    Snapshot,
)
EVENTS: dict[str, type[Event]] = build_registry(EVENT_TYPES)


def decode_event(data: object) -> Event:
    """The event or snapshot a JSON-compatible dictionary describes (else ``InvalidDataError``)."""
    return decode(data, EVENTS)


def event_from_json(text: str | bytes) -> Event:
    return decode_event(loads(text))


# ---------------------------------------------------------------------------------------------
# Throttling
# ---------------------------------------------------------------------------------------------


class EventThrottle:
    """Decides which events reach front ends; pure apart from its own memory (``now`` is passed in,
    a ``time.monotonic()`` value). One instance per event stream, used on the actor loop only."""

    __slots__ = ("_interval", "_last_position", "_reset")

    def __init__(self, position_interval: float = 1.0) -> None:
        check_number("position_interval", position_interval)
        self._interval = position_interval
        self._last_position: float | None = None
        self._reset = True

    def admit(self, event: Event, now: float) -> bool:
        if not isinstance(event, PositionChanged):
            self._reset = True
            return True
        last = self._last_position
        # now < last: a clock that went back; let it through rather than hold positions for good
        if self._reset or last is None or now - last >= self._interval or now < last:
            self._reset = False
            self._last_position = now
            return True
        return False
