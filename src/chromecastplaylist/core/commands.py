"""Commands: the only way a front end (Qt, web, CLI, media keys) asks the core to act (M4.1).

Every command is a frozen dataclass with a ``TYPE`` tag and serialises to JSON through
``core/messages.py`` (``cmd.to_dict()`` / ``cmd.to_json()``; ``decode_command`` /
``command_from_json`` back). Constructing a command checks its ranges, so an invalid command can
not exist. Whether a command makes sense now (seek with nothing loaded) is the controller's
decision (M4.2/M4.3), not this module's.

Track ids are the ones in ``events.Track`` (``a:<index>``, ``s:<index>``, ``x:<n>``).

Playlist commands (M5.2.3): ``playlist_id`` None means the active playlist (the one the queue
plays); commands that add items create a playlist named "Queue" when there is none. Items are
named by ``item_id`` (unique across all playlists) and positions by the item to insert before
(None: the end), so two front ends editing at once never hit a shifted index. Paths are not
checked here (see ``LoadFiles``).

Import and export (M5.5.3): ``ImportFolder`` and ``ImportM3U`` append to ``playlist_id`` or,
when it is None, create a new playlist named after the folder or file (not the active one, unlike
the edit commands). ``ExportM3U`` writes a playlist's items, in their manual order, as UTF-8 M3U.
The core checks no path: a web request must pass the ``core/browse.py`` allow-list first (M7.8.4).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from chromecastplaylist.core.encoders import VideoQuality
from chromecastplaylist.core.errors import InvalidDataError
from chromecastplaylist.core.messages import (
    Message,
    build_registry,
    check_id,
    check_number,
    decode,
    loads,
)
from chromecastplaylist.core.playlists import RepeatMode, SortKey, check_name
from chromecastplaylist.core.settings import HardwareAccel, OnQuit, Theme, UiStyle
from chromecastplaylist.core.subtitle_style import SubtitleStyle

# Same limit as ``subtitle_delay.MAX_DELAY_MS`` (a test keeps them equal). Not imported: that
# module pulls in the cast adapter and the media server, which a front end does not need.
MAX_SUBTITLE_DELAY_MS = 600_000


@dataclass(frozen=True, slots=True)
class Command(Message):
    """Base of every command."""


@dataclass(frozen=True, slots=True)
class Play(Command):
    """Resume playback (or start the current queue item)."""

    TYPE: ClassVar[str] = "play"


@dataclass(frozen=True, slots=True)
class Pause(Command):
    TYPE: ClassVar[str] = "pause"


@dataclass(frozen=True, slots=True)
class Stop(Command):
    TYPE: ClassVar[str] = "stop"


@dataclass(frozen=True, slots=True)
class Seek(Command):
    """Go to ``position`` seconds of the media (not of the receiver clock)."""

    TYPE: ClassVar[str] = "seek"
    position: float

    def __post_init__(self) -> None:
        check_number("seek.position", self.position)


@dataclass(frozen=True, slots=True)
class Next(Command):
    TYPE: ClassVar[str] = "next"


@dataclass(frozen=True, slots=True)
class Previous(Command):
    TYPE: ClassVar[str] = "previous"


@dataclass(frozen=True, slots=True)
class SetVolume(Command):
    """Device volume, 0.0 to 1.0."""

    TYPE: ClassVar[str] = "set_volume"
    level: float

    def __post_init__(self) -> None:
        check_number("set_volume.level", self.level, maximum=1.0)


@dataclass(frozen=True, slots=True)
class SetMuted(Command):
    TYPE: ClassVar[str] = "set_muted"
    muted: bool


@dataclass(frozen=True, slots=True)
class SelectDevice(Command):
    """Cast to the device with this uuid; ``None`` disconnects."""

    TYPE: ClassVar[str] = "select_device"
    uuid: str | None

    def __post_init__(self) -> None:
        if self.uuid is not None:
            check_id("select_device.uuid", self.uuid)


@dataclass(frozen=True, slots=True)
class AddManualDevice(Command):
    """Also look for a device at this IP address (no DNS names, no port). The core checks it
    (``manual_host_invalid``); the device appears in ``devices`` when it answers, which can take
    up to 30 s."""

    TYPE: ClassVar[str] = "add_manual_device"
    host: str


@dataclass(frozen=True, slots=True)
class RemoveManualDevice(Command):
    """Stop looking for a device at this address and forget it (stored list too). An address
    that is not in the list is a no-op; one that is not an IP address is ``manual_host_invalid``.
    """

    TYPE: ClassVar[str] = "remove_manual_device"
    host: str


@dataclass(frozen=True, slots=True)
class SetProfileOverride(Command):
    """Pin the capability profile ``profile_id`` (an id of ``DeviceState.profiles``) to a known
    device; ``None`` goes back to the automatic choice. Unknown id: ``unknown_profile``; unknown
    device: ``device_not_found``. The next load uses it; what plays now is not reloaded."""

    TYPE: ClassVar[str] = "set_profile_override"
    uuid: str
    profile_id: str | None

    def __post_init__(self) -> None:
        check_id("set_profile_override.uuid", self.uuid)
        if self.profile_id is not None:
            check_id("set_profile_override.profile_id", self.profile_id)


@dataclass(frozen=True, slots=True)
class LoadFiles(Command):
    """Replace the items of the active playlist with ``paths`` and play ``paths[start_index]``.

    The paths are not checked here; a web request must pass the ``core/browse.py`` allow-list
    before it becomes this command (M5.7, M7).
    """

    TYPE: ClassVar[str] = "load_files"
    paths: tuple[Path, ...]
    start_index: int = 0

    def __post_init__(self) -> None:
        if not self.paths:
            raise InvalidDataError("load_files.paths: expected at least one path")
        if not 0 <= self.start_index < len(self.paths):
            raise InvalidDataError("load_files.start_index: expected an index into paths")


@dataclass(frozen=True, slots=True)
class PlayItem(Command):
    """Play the item with this id; its playlist becomes the active one (the queue).

    ``resume`` (the Continue card, M6.7.2): when the item is its playlist's remembered item and
    ``resume_on_play`` is on, start where ``Play`` would (stored position, resume rule); with the
    setting off it starts at 0 and the stored position is kept. Otherwise it starts at 0.
    """

    TYPE: ClassVar[str] = "play_item"
    item_id: str
    resume: bool = False

    def __post_init__(self) -> None:
        check_id("play_item.item_id", self.item_id)


@dataclass(frozen=True, slots=True)
class SelectAudio(Command):
    TYPE: ClassVar[str] = "select_audio"
    track_id: str

    def __post_init__(self) -> None:
        check_id("select_audio.track_id", self.track_id)


@dataclass(frozen=True, slots=True)
class SelectSubtitle(Command):
    """Show this subtitle track; ``None`` turns subtitles off."""

    TYPE: ClassVar[str] = "select_subtitle"
    track_id: str | None

    def __post_init__(self) -> None:
        if self.track_id is not None:
            check_id("select_subtitle.track_id", self.track_id)


@dataclass(frozen=True, slots=True)
class AddExternalSubtitle(Command):
    """Add the subtitle file ``path`` to the item ``item_id`` as an external track (``x:<n>``,
    after the files found next to the media). For the current item it is also selected and,
    while casting, loaded at once. Kept in memory until the app quits (desktop N5, web W2).

    The path is not checked for containment here; the web sends only files it wrote itself
    (``POST /api/items/{item_id}/subtitles``, M7.8.2).
    """

    TYPE: ClassVar[str] = "add_external_subtitle"
    item_id: str
    path: Path

    def __post_init__(self) -> None:
        check_id("add_external_subtitle.item_id", self.item_id)


@dataclass(frozen=True, slots=True)
class SetSubtitleDelay(Command):
    """Subtitle delay in whole milliseconds (positive shows them later)."""

    TYPE: ClassVar[str] = "set_subtitle_delay"
    delay_ms: int

    def __post_init__(self) -> None:
        if abs(self.delay_ms) > MAX_SUBTITLE_DELAY_MS:
            raise InvalidDataError("set_subtitle_delay.delay_ms: expected an integer in range")


@dataclass(frozen=True, slots=True)
class Reload(Command):
    """Load the current item again at the current position (recovery, changed settings)."""

    TYPE: ClassVar[str] = "reload"


def _check_ids(owner: str, item_ids: tuple[str, ...]) -> None:
    if not item_ids:
        raise InvalidDataError(f"{owner}: expected at least one item id")
    for item_id in item_ids:
        check_id(owner, item_id)
    if len(set(item_ids)) != len(item_ids):
        raise InvalidDataError(f"{owner}: expected distinct item ids")


def _check_optional_id(owner: str, value: str | None) -> None:
    if value is not None:
        check_id(owner, value)


@dataclass(frozen=True, slots=True)
class CreatePlaylist(Command):
    TYPE: ClassVar[str] = "create_playlist"
    name: str

    def __post_init__(self) -> None:
        check_name("create_playlist.name", self.name)


@dataclass(frozen=True, slots=True)
class RenamePlaylist(Command):
    TYPE: ClassVar[str] = "rename_playlist"
    playlist_id: str
    name: str

    def __post_init__(self) -> None:
        check_id("rename_playlist.playlist_id", self.playlist_id)
        check_name("rename_playlist.name", self.name)


@dataclass(frozen=True, slots=True)
class DeletePlaylist(Command):
    """Delete a playlist; deleting the active one stops its item and activates the first left."""

    TYPE: ClassVar[str] = "delete_playlist"
    playlist_id: str

    def __post_init__(self) -> None:
        check_id("delete_playlist.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class AddItems(Command):
    """Add files before the item ``before`` (None: at the end). "Add to queue" is this command
    with no playlist and no ``before``."""

    TYPE: ClassVar[str] = "add_items"
    paths: tuple[Path, ...]
    playlist_id: str | None = None
    before: str | None = None

    def __post_init__(self) -> None:
        if not self.paths:
            raise InvalidDataError("add_items.paths: expected at least one path")
        _check_optional_id("add_items.playlist_id", self.playlist_id)
        _check_optional_id("add_items.before", self.before)


@dataclass(frozen=True, slots=True)
class PlayNext(Command):
    """Add files to the active playlist right after the current item (front without one)."""

    TYPE: ClassVar[str] = "play_next"
    paths: tuple[Path, ...]

    def __post_init__(self) -> None:
        if not self.paths:
            raise InvalidDataError("play_next.paths: expected at least one path")


@dataclass(frozen=True, slots=True)
class RemoveItems(Command):
    """Removing the current item stops it; the item after it becomes current (not played)."""

    TYPE: ClassVar[str] = "remove_items"
    item_ids: tuple[str, ...]
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_ids("remove_items.item_ids", self.item_ids)
        _check_optional_id("remove_items.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class MoveItems(Command):
    """Move items (kept in their order) before the item ``before`` (None: to the end). Edits the
    manual order; a shuffled play order does not change."""

    TYPE: ClassVar[str] = "move_items"
    item_ids: tuple[str, ...]
    before: str | None = None
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_ids("move_items.item_ids", self.item_ids)
        _check_optional_id("move_items.before", self.before)
        _check_optional_id("move_items.playlist_id", self.playlist_id)
        if self.before is not None and self.before in self.item_ids:
            raise InvalidDataError("move_items.before: expected an item that is not moved")


@dataclass(frozen=True, slots=True)
class SortPlaylist(Command):
    TYPE: ClassVar[str] = "sort_playlist"
    key: SortKey
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_optional_id("sort_playlist.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class DedupePlaylist(Command):
    """Remove later copies of the same file (same path, or same fingerprint when known)."""

    TYPE: ClassVar[str] = "dedupe_playlist"
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_optional_id("dedupe_playlist.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class RemoveWatched(Command):
    """Remove items whose file is marked watched in the library."""

    TYPE: ClassVar[str] = "remove_watched"
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_optional_id("remove_watched.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class SetShuffle(Command):
    """On: a new random play order, the current item first. Off: the manual order again."""

    TYPE: ClassVar[str] = "set_shuffle"
    enabled: bool
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_optional_id("set_shuffle.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class SetRepeat(Command):
    TYPE: ClassVar[str] = "set_repeat"
    mode: RepeatMode
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_optional_id("set_repeat.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class ImportFolder(Command):
    """Add the media files below the folder ``path`` (natural order) to ``playlist_id``; None:
    to a new playlist named after the folder."""

    TYPE: ClassVar[str] = "import_folder"
    path: Path
    playlist_id: str | None = None
    recursive: bool = True

    def __post_init__(self) -> None:
        _check_optional_id("import_folder.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class ImportM3U(Command):
    """Add the entries of the M3U/M3U8 file ``path`` (file order) to ``playlist_id``; None: to a
    new playlist named after the file."""

    TYPE: ClassVar[str] = "import_m3u"
    path: Path
    playlist_id: str | None = None

    def __post_init__(self) -> None:
        _check_optional_id("import_m3u.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class ExportM3U(Command):
    """Save the playlist as an M3U8 file at ``path`` (replaced if it exists)."""

    TYPE: ClassVar[str] = "export_m3u"
    playlist_id: str
    path: Path

    def __post_init__(self) -> None:
        check_id("export_m3u.playlist_id", self.playlist_id)


@dataclass(frozen=True, slots=True)
class UpdateSettings(Command):
    """Change the settings named; None leaves one as it is (M5.6.2). Field names are those of
    ``settings.Settings``, plus ``web_pin`` (``""`` removes the PIN; never in a snapshot or repr).

    The core checks the new values together (a failure changes nothing and gives an error event
    with the check's code), saves the file, then sends ``SettingsChanged``.
    """

    TYPE: ClassVar[str] = "update_settings"
    audio_languages: tuple[str, ...] | None = None
    subtitle_languages: tuple[str, ...] | None = None
    subtitles_enabled: bool | None = None
    web_interface_enabled: bool | None = None
    resume_on_play: bool | None = None
    connect_last_device: bool | None = None
    on_quit: OnQuit | None = None
    theme: Theme | None = None
    ui_style: UiStyle | None = None
    video_quality: VideoQuality | None = None
    hardware_accel: HardwareAccel | None = None
    ffmpeg_path: str | None = None
    server_port_first: int | None = None
    server_port_last: int | None = None
    temp_dir: str | None = None
    temp_cap_gib: float | None = None
    web_port: int | None = None
    web_bind: str | None = None
    web_roots: tuple[str, ...] | None = None
    web_pin: str | None = field(default=None, repr=False)
    subtitle_style: SubtitleStyle | None = None  # the whole style (M5.6.6)
    web_stream_autostart: bool | None = None
    web_stream_auto_next: bool | None = None
    web_stream_show_tab: bool | None = None


@dataclass(frozen=True, slots=True)
class PowerOffNow(Command):
    """Stop playback, flush state and power off the host computer immediately (M11.21.3)."""

    TYPE: ClassVar[str] = "power_off_now"


@dataclass(frozen=True, slots=True)
class SetShutdownAfterCurrent(Command):
    """Arm or disarm powering off the host computer after the current file finishes (M11.21.3)."""

    TYPE: ClassVar[str] = "set_shutdown_after_current"
    enabled: bool

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise InvalidDataError("set_shutdown_after_current.enabled: expected a boolean")


@dataclass(frozen=True, slots=True)
class CancelPendingShutdown(Command):
    """Cancel an active post-file shutdown countdown (M11.21.3)."""

    TYPE: ClassVar[str] = "cancel_pending_shutdown"


@dataclass(frozen=True, slots=True)
class PlayWebStream(Command):
    """Start casting the current captured web stream (FT2.6).

    ``resume`` True resumes at the stored position (after ``ResumeRule``); False starts at 0.
    """

    TYPE: ClassVar[str] = "play_web_stream"
    resume: bool = True


@dataclass(frozen=True, slots=True)
class ClearWebStream(Command):
    """Clear the captured web stream and episode list from memory (FT2.6)."""

    TYPE: ClassVar[str] = "clear_web_stream"


@dataclass(frozen=True, slots=True)
class CancelWebStreamWait(Command):
    """Cancel a pending web-stream refresh or browser wait (FT2.6/FT2.7)."""

    TYPE: ClassVar[str] = "cancel_web_stream_wait"


@dataclass(frozen=True, slots=True)
class PlayWebEpisode(Command):
    """Switch to episode ``index`` (0-based in ``WebStreamState.episodes``) (FT2.7)."""

    TYPE: ClassVar[str] = "play_web_episode"
    index: int

    def __post_init__(self) -> None:
        if isinstance(self.index, bool) or not isinstance(self.index, int) or self.index < 0:
            raise InvalidDataError("play_web_episode.index: expected a non-negative integer")


@dataclass(frozen=True, slots=True)
class ShowEpisodeTab(Command):
    """Ask the browser extension to bring the series tab to the front (FT2.7, desktop W5/W6b)."""

    TYPE: ClassVar[str] = "show_episode_tab"


COMMAND_TYPES: tuple[type[Command], ...] = (
    Play,
    Pause,
    Stop,
    Seek,
    Next,
    Previous,
    SetVolume,
    SetMuted,
    SelectDevice,
    AddManualDevice,
    RemoveManualDevice,
    SetProfileOverride,
    LoadFiles,
    PlayItem,
    SelectAudio,
    SelectSubtitle,
    AddExternalSubtitle,
    SetSubtitleDelay,
    Reload,
    CreatePlaylist,
    RenamePlaylist,
    DeletePlaylist,
    AddItems,
    PlayNext,
    RemoveItems,
    MoveItems,
    SortPlaylist,
    DedupePlaylist,
    RemoveWatched,
    SetShuffle,
    SetRepeat,
    ImportFolder,
    ImportM3U,
    ExportM3U,
    UpdateSettings,
    PowerOffNow,
    SetShutdownAfterCurrent,
    CancelPendingShutdown,
    PlayWebStream,
    ClearWebStream,
    CancelWebStreamWait,
    PlayWebEpisode,
    ShowEpisodeTab,
)
COMMANDS: dict[str, type[Command]] = build_registry(COMMAND_TYPES)


def decode_command(data: object) -> Command:
    """The command a JSON-compatible dictionary describes (``InvalidDataError`` if none)."""
    return decode(data, COMMANDS)


def command_from_json(text: str | bytes) -> Command:
    return decode_command(loads(text))
