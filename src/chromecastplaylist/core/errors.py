"""Typed errors with stable codes.

Every error the core raises on purpose derives from :class:`ChromecastPlaylistError` and carries a
``code`` that front ends can map to a message. The message text is for logs and developers; it never
contains user data (paths, tokens, device addresses).
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import ClassVar, Final

from chromecastplaylist.core.packaging import Packaging, detect_packaging


class ChromecastPlaylistError(Exception):
    """Base class: ``code`` is stable and safe to show or send over the API."""

    code: ClassVar[str] = "internal_error"
    # A stable token that picks a more precise user text (``user_text(code, detail)``), for
    # example the missing filter's name. Never raw exception or tool output.
    detail: str | None = None


class InvalidDataError(ChromecastPlaylistError):
    """Stored or received data does not match the model it should become (``from_dict``)."""

    code: ClassVar[str] = "invalid_data"


class PlaylistNameError(InvalidDataError):
    """A playlist name that is blank or longer than 200 characters (create or rename)."""

    code: ClassVar[str] = "playlist_name_invalid"


class ProtocolVersionError(InvalidDataError):
    """A command or event names a protocol version this build does not speak (``core/messages``)."""

    code: ClassVar[str] = "protocol_version"


class ProfileError(ChromecastPlaylistError):
    """A capability profile cannot be built (for example a group with no members)."""

    code: ClassVar[str] = "profile_invalid"


class UnknownProfileError(ChromecastPlaylistError):
    """A profile id (for example a user override) does not name a known profile."""

    code: ClassVar[str] = "unknown_profile"


class MediaNotFoundError(ChromecastPlaylistError):
    """A media file does not exist (any more)."""

    code: ClassVar[str] = "media_not_found"


class MediaReadError(ChromecastPlaylistError):
    """A media file exists but cannot be read (permissions, a directory, an I/O error)."""

    code: ClassVar[str] = "media_unreadable"


class ProbeError(ChromecastPlaylistError):
    """ffprobe could not describe a file (not media, corrupt, or output we cannot read)."""

    code: ClassVar[str] = "probe_failed"


class NoMediaStreamsError(ProbeError):
    """The file has neither a video nor an audio stream, so there is nothing to cast."""

    code: ClassVar[str] = "no_media_streams"


class ProbeTimeoutError(ProbeError):
    """ffprobe did not finish in time (a hung network share, a damaged file)."""

    code: ClassVar[str] = "probe_timeout"


class FfmpegError(ChromecastPlaylistError):
    """ffmpeg or ffprobe is not usable. ``str(error)`` is a complete, human-readable message.

    The message never contains a path from the user's machine; it names the tool, the version that
    was found and the version that is required, and says what to do.
    """

    code: ClassVar[str] = "ffmpeg_unavailable"

    def __init__(self, message: str, *, tool: str) -> None:
        super().__init__(message)
        self.tool = tool


class FfmpegNotFoundError(FfmpegError):
    """The executable is not installed or not on the path."""

    code: ClassVar[str] = "ffmpeg_missing"


class FfmpegPathMissingError(FfmpegNotFoundError):
    """The ffmpeg file named by the ``ffmpeg_path`` setting does not exist, and ffmpeg is not on
    the PATH either (BF11): the user must choose it again or clear the setting."""

    code: ClassVar[str] = "ffmpeg_path_missing"


class FfmpegUnusableError(FfmpegError):
    """The executable exists but does not behave like ffmpeg (not executable, hangs, other tool)."""

    code: ClassVar[str] = "ffmpeg_unusable"


class FfmpegTooOldError(FfmpegError):
    """The installed version is older than the minimum this application supports."""

    code: ClassVar[str] = "ffmpeg_too_old"


FFMPEG_CODES: Final = frozenset(
    {
        FfmpegError.code,
        FfmpegNotFoundError.code,
        FfmpegPathMissingError.code,
        FfmpegUnusableError.code,
        FfmpegTooOldError.code,
    }
)  # ffmpeg/ffprobe cannot be used; the desktop answers with the "ffmpeg is needed" modal


class PlanError(ChromecastPlaylistError):
    """The decision engine has nothing it can play (no usable stream for this device)."""

    code: ClassVar[str] = "plan_not_playable"


class AudioTrackError(PlanError):
    """A requested audio switch names a stream index that is not an audio stream of the file."""

    code: ClassVar[str] = "audio_track_invalid"


class SubtitleTrackError(PlanError):
    """A requested burn-in names no subtitle stream of the file, or the file has no video."""

    code: ClassVar[str] = "subtitle_track_invalid"


class TranscodeError(ChromecastPlaylistError):
    """An ffmpeg job (remux or transcode) did not produce its output. Messages carry no paths."""

    code: ClassVar[str] = "transcode_failed"


class UnsupportedPlanError(TranscodeError):
    """The job cannot build this plan (wrong mode, no stream selected, unknown container)."""

    code: ClassVar[str] = "transcode_plan_unsupported"


class DiskFullError(TranscodeError):
    """ffmpeg could not write its output: the disk (or the user's quota) is full."""

    code: ClassVar[str] = "transcode_disk_full"


class MissingEncoderError(TranscodeError):
    """This ffmpeg build lacks an encoder the job needs (for example libx264 or aac)."""

    code: ClassVar[str] = "transcode_encoder_missing"


# The filters whose absence has its own user text (``MissingFilterError.detail``, M9.4.5).
MISSING_FILTERS: Final = frozenset({"subtitles", "zscale"})


class MissingFilterError(TranscodeError):
    """This ffmpeg build lacks a filter the job needs: ``subtitles`` (libass, text burn-in),
    ``zscale`` (libzimg, HDR tone mapping) or another one. ``detail`` names the filter when it is
    one of :data:`MISSING_FILTERS`, else it is ``None``."""

    code: ClassVar[str] = "transcode_filter_missing"

    def __init__(self, message: str, *, filter_name: str | None = None) -> None:
        super().__init__(message)
        self.detail = filter_name if filter_name in MISSING_FILTERS else None


class BadInputError(TranscodeError):
    """ffmpeg could not read the source (damaged, truncated, unreadable or not media)."""

    code: ClassVar[str] = "transcode_bad_input"


class NetworkError(ChromecastPlaylistError):
    """Base of the network helper errors; messages never contain addresses."""

    code: ClassVar[str] = "network_error"


class NoRouteError(NetworkError):
    """No local address routes to the device (no network, wrong address, or a bad device host)."""

    code: ClassVar[str] = "no_route_to_device"


class InterfaceOverrideError(NetworkError):
    """The configured interface address is not an IP address of this machine."""

    code: ClassVar[str] = "interface_override_invalid"


class PortRangeError(NetworkError):
    """The configured media-server port range is not usable (reversed, privileged, out of range)."""

    code: ClassVar[str] = "port_range_invalid"


class NoFreePortError(NetworkError):
    """Every port in the configured range is in use."""

    code: ClassVar[str] = "no_free_port"


class LocalAddressError(NetworkError):
    """A local address given to the port helpers is not an IP literal or not ours."""

    code: ClassVar[str] = "local_address_invalid"


class WebPortInUseError(NetworkError):
    """The web interface port is taken by another program (the bind failed with EADDRINUSE)."""

    code: ClassVar[str] = "web_port_in_use"


class WebListenError(NetworkError):
    """The web interface cannot listen on its address (not an address of this machine, no
    permission)."""

    code: ClassVar[str] = "web_listen_failed"


class CastError(ChromecastPlaylistError):
    """Base of the errors raised by a cast adapter; messages never contain addresses or URLs."""

    code: ClassVar[str] = "cast_error"


class CastConnectError(CastError):
    """The device could not be reached, or did not answer in time."""

    code: ClassVar[str] = "cast_connect_failed"


class NotConnectedError(CastError):
    """A command was sent while there is no connection to the device (never made, lost, closed)."""

    code: ClassVar[str] = "cast_not_connected"


class NoDeviceError(NotConnectedError):
    """Play with no device connected and none to connect to: no last used device in sight and
    not exactly one device found (M6.15.3)."""

    code: ClassVar[str] = "cast_no_device"


class CastCommandError(CastError):
    """The device did not accept a command, or the command arguments are invalid."""

    code: ClassVar[str] = "cast_command_failed"


class CastTimeoutError(CastCommandError):
    """The device did not answer a command in time."""

    code: ClassVar[str] = "cast_timeout"


class CastPlaybackError(CastError):
    """The device accepted the media but could not play it (IDLE/ERROR, a raw ERROR/LOAD_FAILED)."""

    code: ClassVar[str] = "cast_playback_failed"


class CastTakenOverError(CastError):
    """Another app or sender took the receiver; our playback stopped there (position kept)."""

    code: ClassVar[str] = "cast_taken_over"


class DeviceLostError(CastError):
    """The connection did not come back in time; playback was released (position kept)."""

    code: ClassVar[str] = "cast_device_lost"


class DeviceNotFoundError(CastError):
    """A command names a device that discovery does not know (or no longer sees)."""

    code: ClassVar[str] = "device_not_found"


class ProfileProbeError(CastError):
    """The device profile probe (M9.6) cannot go on: the reference clip did not play, so every
    other result would be meaningless (firewall, network, or no H.264 encoder)."""

    code: ClassVar[str] = "profile_probe_failed"


class NothingLoadedError(ChromecastPlaylistError):
    """A command needs a current item (seek, track switch, next) and the queue has none."""

    code: ClassVar[str] = "nothing_loaded"


class ManualHostError(ChromecastPlaylistError):
    """A manually entered device address is not usable (not an IP address, or a special one)."""

    code: ClassVar[str] = "manual_host_invalid"


class ConfigError(ChromecastPlaylistError):
    """A setting (config file, environment variable or command-line option) is not usable.

    Messages carry no paths or values; the front end maps the ``code`` to its own text.
    """

    code: ClassVar[str] = "config_invalid"


class ConfigUnparsableError(ConfigError):
    """The config file cannot be read, is not valid TOML, or a key has the wrong type."""

    code: ClassVar[str] = "config_unparsable"


class TempDirNotDirectoryError(ConfigError):
    """The temp folder is empty, or names something that is not a directory."""

    code: ClassVar[str] = "temp_dir_not_directory"


class TempDirNotWritableError(ConfigError):
    """The temp folder does not exist and cannot be created, or cannot be written to."""

    code: ClassVar[str] = "temp_dir_not_writable"


class TempCapInvalidError(ConfigError):
    """The temp cap is not a finite number in the allowed range."""

    code: ClassVar[str] = "temp_cap_invalid"


class TempCapTooSmallError(TempCapInvalidError):
    """The temp cap is below the minimum (one converted file would not fit)."""

    code: ClassVar[str] = "temp_cap_too_small"


class SettingsUnwritableError(ConfigError):
    """The settings file cannot be written (the change was not applied)."""

    code: ClassVar[str] = "settings_unwritable"


class LanguageInvalidError(ConfigError):
    """A preferred language is not a language code (``en``, ``fre``, ``pt-BR``), or too many."""

    code: ClassVar[str] = "language_invalid"


class FfmpegPathInvalidError(ConfigError):
    """The ffmpeg path is not absolute, or names no executable file."""

    code: ClassVar[str] = "ffmpeg_path_invalid"


class WebPortInvalidError(ConfigError):
    """The web interface port is out of range or inside the media server's port range."""

    code: ClassVar[str] = "web_port_invalid"


class WebBindInvalidError(ConfigError):
    """The web interface bind address is not an IP address."""

    code: ClassVar[str] = "web_bind_invalid"


class WebPinInvalidError(ConfigError):
    """The web interface PIN is not 4 to 12 digits."""

    code: ClassVar[str] = "web_pin_invalid"


class WebRootInvalidError(ConfigError):
    """A web library folder is not an absolute path to a folder, or there are too many."""

    code: ClassVar[str] = "web_root_invalid"


class SubtitleError(ChromecastPlaylistError):
    """Base of the external-subtitle errors (M3.1); messages never contain paths."""

    code: ClassVar[str] = "subtitle_error"


class SubtitleNotFoundError(SubtitleError):
    """A subtitle file does not exist (any more)."""

    code: ClassVar[str] = "subtitle_not_found"


class SubtitleReadError(SubtitleError):
    """A subtitle file exists but cannot be read (permissions, a directory, an I/O error)."""

    code: ClassVar[str] = "subtitle_unreadable"


class SubtitleUnsupportedError(SubtitleError):
    """The file is not a supported text subtitle (extension, or a VobSub ``.sub`` with ``.idx``)."""

    code: ClassVar[str] = "subtitle_unsupported"


class SubtitleTooLargeError(SubtitleError):
    """The subtitle file is larger than any real text subtitle (see ``subtitles.MAX_BYTES``)."""

    code: ClassVar[str] = "subtitle_too_large"


class SubtitleEncodingError(SubtitleError):
    """The text encoding of the subtitle file cannot be determined."""

    code: ClassVar[str] = "subtitle_encoding_unknown"


class SubtitleParseError(SubtitleError):
    """The decoded text is not a subtitle format we can read, or it has no cues."""

    code: ClassVar[str] = "subtitle_invalid"


class SubtitleCacheError(SubtitleError):
    """The converted WebVTT file cannot be written to the cache directory."""

    code: ClassVar[str] = "subtitle_cache_failed"


class SubtitleExtractError(SubtitleError):
    """ffmpeg could not extract an embedded subtitle track (M3.2)."""

    code: ClassVar[str] = "subtitle_extract_failed"


class SubtitleExtractTimeoutError(SubtitleExtractError):
    """Extracting an embedded subtitle track took longer than the time limit."""

    code: ClassVar[str] = "subtitle_extract_timeout"


class StoreError(ChromecastPlaylistError):
    """The library database (playlists, resume, settings) failed a read or a write."""

    code: ClassVar[str] = "store_error"


class StoreOpenError(StoreError):
    """The database file cannot be created or opened (permissions, locked by another process)."""

    code: ClassVar[str] = "store_open_failed"


class StoreMigrationError(StoreError):
    """A schema upgrade failed; it was rolled back and the file keeps its previous version."""

    code: ClassVar[str] = "store_migration_failed"


class StoreTooNewError(StoreError):
    """The database was written by a newer build (higher schema version); it is left untouched."""

    code: ClassVar[str] = "store_too_new"


class PlaylistNotFoundError(ChromecastPlaylistError):
    """No playlist has this id (another front end may have deleted it)."""

    code: ClassVar[str] = "playlist_not_found"


class PlaylistItemNotFoundError(ChromecastPlaylistError):
    """No item of the playlist has this id (another front end may have removed it)."""

    code: ClassVar[str] = "playlist_item_not_found"


class FolderReadError(ChromecastPlaylistError):
    """A folder to import does not exist, is not a folder, or cannot be listed."""

    code: ClassVar[str] = "folder_unreadable"


class FolderTooLargeError(FolderReadError):
    """A folder to import holds too many entries (a link to ``/`` inside it, a whole disk)."""

    code: ClassVar[str] = "folder_too_large"


class ImportEmptyError(ChromecastPlaylistError):
    """A folder or playlist file to import holds no media file."""

    code: ClassVar[str] = "import_empty"


class PlaylistFileError(ChromecastPlaylistError):
    """An M3U/M3U8 playlist file cannot be read (missing, not a regular file, too large, I/O)."""

    code: ClassVar[str] = "playlist_file_unreadable"


class PlaylistFileEncodingError(PlaylistFileError):
    """The text encoding of an M3U file cannot be determined."""

    code: ClassVar[str] = "playlist_file_encoding_unknown"


class PlaylistFileWriteError(PlaylistFileError):
    """An M3U8 export cannot be written (permissions, missing folder, disk full)."""

    code: ClassVar[str] = "playlist_file_unwritable"


class BrowseError(ChromecastPlaylistError):
    """A library browse request (``core/browse.py``) cannot be served."""

    code: ClassVar[str] = "browse_error"


class BrowsePathInvalidError(BrowseError):
    """A browse path is malformed: ``..``, absolute, NUL, too long, or not text."""

    code: ClassVar[str] = "browse_path_invalid"


class BrowseNotFoundError(BrowseError):
    """Unknown root, missing or hidden entry, or a path whose real location leaves its root."""

    code: ClassVar[str] = "browse_not_found"


class BrowseUnreadableError(BrowseError):
    """A library folder or file exists but cannot be read (permissions, I/O)."""

    code: ClassVar[str] = "browse_unreadable"


class BrowseNotLoadableError(BrowseError):
    """A library entry is not of a kind the caller can load (not media, not a playlist file)."""

    code: ClassVar[str] = "browse_not_loadable"


class NotSignedInError(ChromecastPlaylistError):
    """A web API request without a session cookie, or with one this listener never signed."""

    code: ClassVar[str] = "not_signed_in"


class SessionExpiredError(ChromecastPlaylistError):
    """A web session cookie that was valid but has ended (logout, new PIN, restart, age)."""

    code: ClassVar[str] = "session_expired"


class PinWrongError(ChromecastPlaylistError):
    """A web login with a PIN that is not the PIN."""

    code: ClassVar[str] = "pin_wrong"


class LoginThrottledError(ChromecastPlaylistError):
    """Too many failed web logins from one address; ``retry_after_s`` whole seconds to wait."""

    code: ClassVar[str] = "login_throttled"

    def __init__(self, retry_after_s: int) -> None:
        super().__init__("login throttled")
        self.retry_after_s = retry_after_s


class OriginRejectedError(ChromecastPlaylistError):
    """A web request whose ``Origin`` does not match its ``Host``, or a write without one."""

    code: ClassVar[str] = "origin_rejected"


class CsrfInvalidError(ChromecastPlaylistError):
    """A web write without the ``X-CSRF-Token`` of its session."""

    code: ClassVar[str] = "csrf_invalid"


class RouteNotFoundError(ChromecastPlaylistError):
    """A web API request to a path under ``/api/`` that names no route."""

    code: ClassVar[str] = "route_not_found"


class ThumbnailNotFoundError(ChromecastPlaylistError):
    """A web request for a seek-preview sheet that is not the current item's ready sprite."""

    code: ClassVar[str] = "thumbnail_not_found"


class MethodNotAllowedError(ChromecastPlaylistError):
    """A web API request with a method the route does not take."""

    code: ClassVar[str] = "method_not_allowed"


class RequestTooLargeError(ChromecastPlaylistError):
    """A web API request body over the size limit (1 MiB)."""

    code: ClassVar[str] = "request_too_large"


class CommandNotAllowedError(ChromecastPlaylistError):
    """A WebSocket frame with a command the web interface may not send (one naming a path)."""

    code: ClassVar[str] = "command_not_allowed"


class SettingNotAllowedError(ChromecastPlaylistError):
    """A web request or frame that changes a setting outside the web allow-list (api.md 7.7)."""

    code: ClassVar[str] = "setting_not_allowed"


class PowerError(ChromecastPlaylistError):
    """Host computer shutdown failed (M11.21); messages never carry D-Bus or command output."""

    code: ClassVar[str] = "power_off_failed"


PowerOffFailedError = PowerError


class PowerUnavailableError(PowerError):
    """Host computer shutdown is not available on this system or environment."""

    code: ClassVar[str] = "power_unavailable"


class PowerPermissionDeniedError(PowerError):
    """The host OS or D-Bus policy refused the computer shutdown request."""

    code: ClassVar[str] = "power_permission_denied"


class WebStreamNotConnectedError(ChromecastPlaylistError):
    """No browser extension is paired, or its token is not the paired one (revoked, replaced)."""

    code: ClassVar[str] = "webstream_not_connected"


class WebStreamPairDeniedError(ChromecastPlaylistError):
    """The user clicked Don't allow for a browser extension pairing request (or it was
    cancelled)."""

    code: ClassVar[str] = "webstream_pair_denied"


class WebStreamPairExpiredError(ChromecastPlaylistError):
    """A browser extension pairing request got no answer within its time limit."""

    code: ClassVar[str] = "webstream_pair_expired"


class WebStreamPairBusyError(ChromecastPlaylistError):
    """Another browser extension pairing request is waiting for the user."""

    code: ClassVar[str] = "webstream_pair_busy"


class WebStreamPairBlockedError(ChromecastPlaylistError):
    """Too many browser extension pairing requests were not allowed; new ones wait a while."""

    code: ClassVar[str] = "webstream_pair_blocked"


class WebStreamListenError(ChromecastPlaylistError):
    """The browser extension listener cannot listen on its loopback port (taken)."""

    code: ClassVar[str] = "webstream_listen_failed"


class WebStreamMessageInvalidError(InvalidDataError):
    """The browser extension sent a message that is not in its schema (or too many, too big)."""

    code: ClassVar[str] = "webstream_message_invalid"


class WebStreamExtensionOutdatedError(ChromecastPlaylistError):
    """The browser extension speaks another protocol version than this app."""

    code: ClassVar[str] = "webstream_extension_outdated"


class WebStreamNoStreamError(ChromecastPlaylistError):
    """The browser extension found no playable video stream in the frame."""

    code: ClassVar[str] = "webstream_no_stream"


class WebStreamProtectedError(ChromecastPlaylistError):
    """The video uses copy protection (DRM) and cannot be cast (lesson L9)."""

    code: ClassVar[str] = "webstream_protected"


class WebStreamBrowserOnlyError(ChromecastPlaylistError):
    """The stream host answers only inside the browser and cannot be relayed (lesson L9)."""

    code: ClassVar[str] = "webstream_browser_only"


class WebStreamExpiredError(ChromecastPlaylistError):
    """The upstream stream URL expired (HTTP 403/410) and must be captured again (lesson L7)."""

    code: ClassVar[str] = "webstream_expired"


class WebStreamRelayError(ChromecastPlaylistError):
    """The loopback relay could not fetch or serve the upstream stream (lesson L7)."""

    code: ClassVar[str] = "webstream_relay_failed"


class WebStreamNoVideoError(ChromecastPlaylistError):
    """A web stream whose variants list video probed with no video stream (lesson L7)."""

    code: ClassVar[str] = "webstream_no_video"


class WebStreamNotReadyError(ChromecastPlaylistError):
    """Playback was requested for a web stream when no stream has been sent."""

    code: ClassVar[str] = "webstream_not_ready"


class WebStreamExtensionOffError(ChromecastPlaylistError):
    """An episode switch was requested while Send to app is turned off in the extension (FT2.7)."""

    code: ClassVar[str] = "webstream_extension_off"


class WebStreamBrowserClosedError(ChromecastPlaylistError):
    """The browser or extension is offline while waiting to load an episode (FT2.7)."""

    code: ClassVar[str] = "webstream_browser_closed"


class WebStreamNeedsClickError(ChromecastPlaylistError):
    """The episode player requires a real click in the browser (FT2.7)."""

    code: ClassVar[str] = "webstream_needs_click"


class WebStreamEpisodeTimeoutError(ChromecastPlaylistError):
    """Waiting for the browser to start the next episode timed out (FT2.7)."""

    code: ClassVar[str] = "webstream_episode_timeout"


class WebStreamNoNextError(ChromecastPlaylistError):
    """No next episode exists in the current web stream episode list (FT2.7)."""

    code: ClassVar[str] = "webstream_no_next"


class WebStreamImageNotFoundError(ChromecastPlaylistError):
    """A web request for the web stream's poster or favicon when none is held (FT2.8)."""

    code: ClassVar[str] = "webstream_image_not_found"


# ---------------------------------------------------------------------------------------------
# User text (M4.6.3)
# ---------------------------------------------------------------------------------------------

GENERIC_TEXT: Final = "Something went wrong."

# Stable code -> the sentence every front end shows (CLI, Qt, web): one table, no copies. A text
# never holds raw exception or ffmpeg output, a path or an address; front ends show the code next
# to it ("Details"), so related codes may share a sentence. Plain sentences, no placeholders.
USER_TEXT: Final[Mapping[str, str]] = MappingProxyType(
    {
        "internal_error": GENERIC_TEXT,
        "invalid_data": "The app received data it cannot read.",
        "protocol_version": "This remote and the app speak different versions. Reload the page.",
        "profile_invalid": "No capability profile can be built for this device.",
        "unknown_profile": "Unknown capability profile.",
        "media_not_found": "The file was not found.",
        "media_unreadable": "The file cannot be read.",
        "probe_failed": "ffprobe could not read the file. Is it a video or audio file?",
        "no_media_streams": "The file has no video or audio stream.",
        "probe_timeout": "ffprobe took too long to read the file.",
        "ffmpeg_unavailable": "ffmpeg cannot be used. Install ffmpeg, then try again.",
        "ffmpeg_missing": "ffmpeg is not installed. Install it, then try again.",
        "ffmpeg_path_missing": "The ffmpeg file you chose no longer exists, and ffmpeg is not "
        "installed. Choose the ffmpeg file again, or install ffmpeg, then try again.",
        "ffmpeg_unusable": "The ffmpeg that was found does not work. Install ffmpeg again.",
        "ffmpeg_too_old": "The installed ffmpeg is too old. Install a newer version.",
        "plan_not_playable": "This device cannot play any stream of the file.",
        "audio_track_invalid": "That audio track is not in this file.",
        "subtitle_track_invalid": "That subtitle track cannot be shown for this file.",
        "transcode_failed": "ffmpeg could not convert the file.",
        "transcode_plan_unsupported": "The file cannot be converted with the chosen plan.",
        "transcode_disk_full": "The disk is full: ffmpeg could not write the converted file.",
        "transcode_encoder_missing": "The ffmpeg build lacks an encoder needed for the file.",
        "transcode_filter_missing": (
            "The ffmpeg build lacks a filter needed for the file. Install a full ffmpeg build."
        ),
        "transcode_bad_input": "ffmpeg could not read the file. It may be damaged or incomplete.",
        "network_error": "Network problem. Check that this computer and the device are on the "
        "same network.",
        "no_route_to_device": "No network address of this computer routes to the device.",
        "interface_override_invalid": "The network interface in the settings is not an address "
        "of this computer.",
        "port_range_invalid": "The media server port range in the settings is not usable.",
        "no_free_port": "No free port for the media server. Check the port range in the settings.",
        "local_address_invalid": "The local network address is not usable.",
        "web_port_in_use": "The web interface port is used by another program. Choose another "
        "port in the settings.",
        "web_listen_failed": "The web interface cannot start on the address and port in the "
        "settings.",
        "cast_error": "The device reported a problem.",
        "cast_connect_failed": "Could not connect to the device.",
        "cast_not_connected": "Not connected to the device.",
        "cast_no_device": "No device is connected. Choose a device, then press Play again.",
        "cast_command_failed": "The device did not accept the command.",
        "cast_timeout": "The device did not answer in time.",
        "cast_playback_failed": "The device could not play the file.",
        # Not only "another app": the code also fires when our receiver app just ends (TV Back).
        "cast_taken_over": (
            "Playback ended on the device: the receiver app was closed or another app took over."
        ),
        "cast_device_lost": "Lost the device: the connection did not come back.",
        "device_not_found": "The device is no longer on the network.",
        "profile_probe_failed": "The first test clip did not play, so the device cannot be "
        "profiled. Check that the firewall lets the device fetch media from this computer.",
        "nothing_loaded": "Nothing is loaded yet.",
        "manual_host_invalid": "The device address is not a valid IP address.",
        "config_invalid": "A setting is not valid.",
        "config_unparsable": "The config file cannot be read.",
        "temp_dir_not_directory": "The temp folder is not a directory.",
        "temp_dir_not_writable": "The temp folder cannot be created or written to.",
        "temp_cap_invalid": "The temp cap must be a number of GiB.",
        "temp_cap_too_small": "The temp cap is too small (the minimum is 1 GiB).",
        "settings_unwritable": "The settings cannot be saved. The change was not applied.",
        "language_invalid": "A preferred language is not a language code such as en or fre.",
        "ffmpeg_path_invalid": "The ffmpeg path does not name a program file.",
        "web_port_invalid": "The web interface port must be 1024 to 65535 and differ from the "
        "media server port.",
        "web_bind_invalid": "The web interface address is not an IP address.",
        "web_pin_invalid": "The PIN must be 4 to 12 digits.",
        "web_root_invalid": "A library folder for the web interface is not a folder.",
        "subtitle_error": "The subtitle file cannot be used.",
        "subtitle_not_found": "The subtitle file was not found.",
        "subtitle_unreadable": "The subtitle file cannot be read.",
        "subtitle_unsupported": "This subtitle format is not supported; only text subtitles can "
        "be added.",
        "subtitle_too_large": "The subtitle file is too large.",
        "subtitle_encoding_unknown": "The text encoding of the subtitle file is not recognised.",
        "subtitle_invalid": "The subtitle file has no cues that can be read.",
        "subtitle_cache_failed": "The converted subtitles cannot be saved in the cache folder.",
        "subtitle_extract_failed": "The subtitle track cannot be read from the file.",
        "subtitle_extract_timeout": "Reading the subtitle track from the file took too long.",
        "store_error": "The library database cannot be read or written.",
        "store_open_failed": "The library database cannot be opened. Is another copy of the app "
        "running?",
        "store_migration_failed": "The library database could not be upgraded. It was left as "
        "it was.",
        "store_too_new": "The library database was saved by a newer version of the app.",
        "playlist_not_found": "That playlist no longer exists.",
        "playlist_item_not_found": "That item is no longer in the playlist.",
        "playlist_name_invalid": "Use a playlist name of 1 to 200 characters.",
        "folder_unreadable": "The folder was not found or cannot be read.",
        "folder_too_large": "The folder holds too many files to import. Pick a smaller folder.",
        "import_empty": "No media files were found to import.",
        "playlist_file_unreadable": "The playlist file was not found or cannot be read.",
        "playlist_file_encoding_unknown": "The text encoding of the playlist file is not known.",
        "playlist_file_unwritable": "The playlist file cannot be saved there.",
        "browse_error": "The library folder cannot be shown.",
        "browse_path_invalid": "That library path is not valid.",
        "browse_not_found": "That file or folder is not in the library.",
        "browse_unreadable": "That library file or folder cannot be read.",
        "browse_not_loadable": "That file is not a video, audio or playlist file.",
        "not_signed_in": "Sign in with the PIN shown in the desktop app.",
        "session_expired": "You were signed out. Enter the PIN again.",
        "pin_wrong": "That PIN isn't right.",
        "login_throttled": "Too many attempts. Wait a moment, then try again.",
        "origin_rejected": "The request came from another site and was refused.",
        "csrf_invalid": "The page is out of date. Reload it, then try again.",
        "route_not_found": "That action does not exist.",
        "thumbnail_not_found": "This preview is not available.",
        "method_not_allowed": "That action is not allowed here.",
        "request_too_large": "The request is too large.",
        "command_not_allowed": "This action is not available from the web interface.",
        "setting_not_allowed": "This setting can only be changed in the desktop app.",
        "power_off_failed": "The computer could not be shut down.",
        "power_unavailable": "Computer shutdown isn't available on this system.",
        "power_permission_denied": "This computer didn't allow ChromecastPlaylist to shut it down.",
        "webstream_not_connected": "No browser is connected for web streams. Click Connect in "
        "the ChromecastPlaylist extension's panel.",
        "webstream_pair_denied": "The app did not allow this browser.",
        "webstream_pair_expired": "The request expired. Try again.",
        "webstream_pair_busy": "Another browser is asking to connect. Try again in a moment.",
        "webstream_pair_blocked": "Too many requests. Try again in 10 minutes.",
        "webstream_listen_failed": "The connection for the browser extension cannot start. "
        "Restart the app; if it keeps failing, another program may be using its port.",
        "webstream_message_invalid": "The browser extension sent data the app cannot read. "
        "Reload the extension from the folder shown in Settings > Web stream.",
        "webstream_extension_outdated": "The browser extension does not match this version of "
        "the app. Reload it from the folder shown in Settings > Web stream.",
        "webstream_no_stream": "No video stream was found. Play the video in your browser first, "
        "then press Send to app again.",
        "webstream_protected": "This video uses copy protection (DRM), so it can't be cast.",
        "webstream_browser_only": "This video's server only answers inside the browser, so it "
        "can't be cast.",
        "webstream_expired": "The web stream expired and could not be refreshed. Send it again "
        "from your browser.",
        "webstream_relay_failed": "The web stream stopped answering. Try again, or send it again "
        "from your browser.",
        "webstream_no_video": "The web stream sent no picture. Send it again from your browser.",
        "webstream_not_ready": "There is no web stream to play. Send one from your browser.",
        "webstream_extension_off": "Send to app is off in your browser. Turn it on in the "
        "extension's panel to load episodes.",
        "webstream_browser_closed": "Open your browser to continue. The episode loads when the "
        "extension connects.",
        "webstream_needs_click": "Press play in your browser. Casting continues when the video "
        "starts.",
        "webstream_episode_timeout": "The next episode did not start in your browser in time. "
        "Start it on the page and press Send to app.",
        "webstream_no_next": "This was the last episode in the list.",
        "webstream_image_not_found": "This picture is not available.",
    }
)


# (missing filter or None, runs in the Flatpak) -> the transcode_filter_missing text (M9.4.5).
# The Flatpak runtime's ffmpeg has neither filter, and a host ffmpeg cannot run in the sandbox.
_FILTER_TEXT: Final[Mapping[tuple[str | None, bool], str]] = MappingProxyType(
    {
        ("subtitles", False): "The ffmpeg build has no subtitles filter (libass), so text "
        "subtitles cannot be burned into the video. Install an ffmpeg built with libass, or "
        "choose another subtitle track or Off.",
        ("subtitles", True): "The Flatpak's ffmpeg has no subtitles filter (libass), so text "
        "subtitles cannot be burned into the video. Turn subtitles off or add them as a subtitle "
        "file, or use the pipx or AppImage install with a system ffmpeg built with libass.",
        ("zscale", False): "The ffmpeg build has no zscale filter (libzimg), so HDR video "
        "cannot be converted for the device. Install an ffmpeg built with libzimg.",
        ("zscale", True): "The Flatpak's ffmpeg has no zscale filter (libzimg), so HDR video "
        "cannot be converted for the device. Use the pipx or AppImage install with a system "
        "ffmpeg built with libzimg.",
        (None, False): USER_TEXT[MissingFilterError.code],
        (None, True): "The Flatpak's ffmpeg lacks a filter needed for the file. Use the pipx or "
        "AppImage install with a full system ffmpeg.",
    }
)


def user_text(code: str, detail: str | None = None, packaging: Packaging | None = None) -> str:
    """The sentence for ``code``; :data:`GENERIC_TEXT` for a code this build does not know.

    ``detail`` (``ErrorOccurred.detail``, ``ChromecastPlaylistError.detail``) refines the text of
    ``transcode_filter_missing``, which also depends on ``packaging`` (detected when ``None``).
    """
    if code == MissingFilterError.code:
        name = detail if detail in MISSING_FILTERS else None
        flatpak = (packaging or detect_packaging()) is Packaging.FLATPAK
        return _FILTER_TEXT[name, flatpak]
    return USER_TEXT.get(code, GENERIC_TEXT)
