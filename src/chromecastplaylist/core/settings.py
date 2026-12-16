"""The settings service (M5.6): typed settings with defaults, validation and a TOML file.

:class:`Settings` holds every setting except the web interface PIN. It is the ``settings``
section of the snapshot (``events.SettingsSubset`` is this class), so the PIN, a secret, is
never in a snapshot, an event or a log: it is kept apart (:class:`StoredSettings`) and only
written to the file.

:func:`validate` runs every check that needs no I/O (a typed
:class:`~chromecastplaylist.core.errors.ConfigError` subclass, or ``PortRangeError``);
:func:`check_paths` adds the checks that touch the disk (a patch only). A ``Settings`` value is
not checked when built, so the wire codec decodes any well-typed settings section; the core
validates what it accepts (the file, the constructor argument, ``UpdateSettings``).

File: ``config_dir()/config.toml``, the file ``core/tempconfig.py`` already reads (``[temp] dir``
and ``cap_gib`` keep their names, M11.3). :data:`TOML_KEYS` maps each setting to its table and
key. Only values that differ from the default are written, so a later version can change a
default. Unknown tables and keys are ignored when read. A value with the wrong type is
``config_unparsable``; a value of the right type that fails a check raises that check's error.

The subtitle style (M5.6.6) is the ``[subtitles] style`` inline table, with the field names of
:class:`~chromecastplaylist.core.subtitle_style.SubtitleStyle`; only its non-default fields are
written. A ``subtitle_style.json`` left by M3.4 next to the file is migrated once by
:func:`load_settings` and renamed to ``subtitle_style.json.migrated`` (kept, never read again).

Which settings act at once: the preferred languages and ``subtitles_enabled`` (next load),
``resume_on_play`` (next ``Play``), ``connect_last_device`` (the next start, until a device is
chosen), the subtitle style (on the device at once, and in every
LOAD). The others are stored for the parts that use them: the temp folder and cap, the server
port range and the ffmpeg path at the next start; theme (M6), on-quit (M8.3.2), hardware
acceleration (M8.5), the web interface (M7).
"""

import dataclasses
import ipaddress
import logging
import os
import re
import secrets
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from chromecastplaylist.core import paths, tempconfig, tempspace
from chromecastplaylist.core.encoders import VideoQuality
from chromecastplaylist.core.errors import (
    ConfigUnparsableError,
    FfmpegPathInvalidError,
    InvalidDataError,
    LanguageInvalidError,
    SettingsUnwritableError,
    TempDirNotDirectoryError,
    WebBindInvalidError,
    WebPinInvalidError,
    WebPortInvalidError,
    WebRootInvalidError,
)
from chromecastplaylist.core.messages import decode_fields
from chromecastplaylist.core.net import DEFAULT_PORT_RANGE, MAX_PORT, MIN_PORT, PortRange
from chromecastplaylist.core.subtitle_style import STYLE_FILE, SubtitleStyle, load_style

log = logging.getLogger(__name__)

MAX_LANGUAGES = 32
MAX_WEB_ROOTS = 64
MAX_PATH_CHARS = 4096
DEFAULT_WEB_PORT = 8765
_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{1,8})*")
_PIN = re.compile(r"[0-9]{4,12}")


class Theme(StrEnum):
    SYSTEM = "system"
    LIGHT = "light"
    DARK = "dark"


class UiStyle(StrEnum):
    """Desktop visual theme (M11.25): flat Default or frosted Glass."""

    DEFAULT = "default"
    GLASS = "glass"


class OnQuit(StrEnum):
    """What happens to the device when the app quits (applied in M8.3.2)."""

    STOP = "stop"
    LEAVE_PLAYING = "leave_playing"


class HardwareAccel(StrEnum):
    """Video encoder choice (M8.5): off is libx264; the others fall back to it."""

    OFF = "off"
    AUTO = "auto"
    VAAPI = "vaapi"
    NVENC = "nvenc"
    QSV = "qsv"


def _text_path(value: object) -> bool:
    """Text that can be a path and can be written to the UTF-8 file (no NUL, no surrogate)."""
    if not isinstance(value, str) or "\x00" in value or len(value) > MAX_PATH_CHARS:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a non-UTF-8 file name (surrogate escape)
        return False
    return True


def _absolute_path(value: object) -> bool:
    return _text_path(value) and Path(str(value)).is_absolute()


def check_pin(pin: object) -> str:
    """``""`` (no PIN) or 4 to 12 ASCII digits; else ``WebPinInvalidError``."""
    if not isinstance(pin, str) or (pin and not _PIN.fullmatch(pin)):
        raise WebPinInvalidError("the PIN is not 4 to 12 digits")
    return pin


def generate_pin() -> str:
    """A new random 6-digit PIN (M7.4.1): made when the web interface is turned on without one,
    and by a front end's "New PIN" (sent as ``UpdateSettings(web_pin=...)``)."""
    return f"{secrets.randbelow(10**6):06d}"


@dataclass(frozen=True, slots=True)
class Settings:
    """Every setting except the PIN; also the snapshot's ``settings`` section.

    ``""`` in a path setting means the default (ffmpeg found on ``PATH``, the default temp
    folder). ``temp_dir`` may be relative (to the config folder, as in M11.3) or start with ``~``.
    """

    audio_languages: tuple[str, ...] = ()
    subtitle_languages: tuple[str, ...] = ()
    subtitles_enabled: bool = True  # global on/off (user decision 2026-11-18, M3.6)
    web_interface_enabled: bool = False
    resume_on_play: bool = True  # M5.6.3
    connect_last_device: bool = True  # M6.15.2: connect to the last used device at start-up
    on_quit: OnQuit = OnQuit.STOP
    theme: Theme = Theme.SYSTEM
    ui_style: UiStyle = UiStyle.DEFAULT
    video_quality: VideoQuality = VideoQuality.BALANCED
    hardware_accel: HardwareAccel = HardwareAccel.OFF
    ffmpeg_path: str = ""
    server_port_first: int = DEFAULT_PORT_RANGE.first
    server_port_last: int = DEFAULT_PORT_RANGE.last
    temp_dir: str = ""
    temp_cap_gib: float = tempspace.DEFAULT_TEMP_CAP_BYTES / tempconfig.GIB
    web_port: int = DEFAULT_WEB_PORT
    web_bind: str = "0.0.0.0"  # noqa: S104  # phones are on the LAN; off by default, PIN
    web_roots: tuple[str, ...] = ()
    subtitle_style: SubtitleStyle = field(default_factory=SubtitleStyle)  # M5.6.6, M3.4.2
    web_stream_autostart: bool = True  # FT2.6 (decision 5): play sent stream when TV is idle
    web_stream_auto_next: bool = True  # FT2.6/FT2.7 (decision 6): Autoplay switch in the card
    web_stream_show_tab: bool = True  # FT2.7 (decision 2): briefly show episode tab on switch


def validate(s: Settings) -> Settings:
    """``settings`` when every value passes the checks that need no I/O; else the typed error
    of the first failed check (a ``ConfigError`` subclass, or ``PortRangeError``)."""
    for languages in (s.audio_languages, s.subtitle_languages):
        if len(languages) > MAX_LANGUAGES or not all(
            isinstance(x, str) and _LANGUAGE.fullmatch(x) for x in languages
        ):
            raise LanguageInvalidError("a preferred language is not a language code")
    server = PortRange(s.server_port_first, s.server_port_last)  # PortRangeError
    port = s.web_port
    if isinstance(port, bool) or not isinstance(port, int) or not MIN_PORT <= port <= MAX_PORT:
        raise WebPortInvalidError("the web port is out of range")
    if server.first <= port <= server.last:
        raise WebPortInvalidError("the web port is a media server port")
    try:
        if not isinstance(s.web_bind, str):
            raise ValueError("not text")
        ipaddress.ip_address(s.web_bind)
    except ValueError:
        raise WebBindInvalidError("the web bind address is not an IP address") from None
    tempconfig.parse_cap_gib(s.temp_cap_gib)
    if not _text_path(s.temp_dir):
        raise TempDirNotDirectoryError("the temp folder is not a usable path")
    if s.ffmpeg_path and not _absolute_path(s.ffmpeg_path):
        raise FfmpegPathInvalidError("the ffmpeg path is not absolute")
    if len(s.web_roots) > MAX_WEB_ROOTS or not all(map(_absolute_path, s.web_roots)):
        raise WebRootInvalidError("a web library folder is not an absolute path")
    return s


@dataclass(frozen=True, slots=True)
class StoredSettings:
    """What the file holds: the settings and the PIN (``""``: none)."""

    settings: Settings = Settings()
    web_pin: str = field(default="", repr=False)


TOML_KEYS: dict[str, tuple[str, str]] = {
    "audio_languages": ("languages", "audio"),
    "subtitle_languages": ("languages", "subtitles"),
    "subtitles_enabled": ("subtitles", "enabled"),
    "resume_on_play": ("playback", "resume_on_play"),
    "connect_last_device": ("playback", "connect_last_device"),
    "on_quit": ("playback", "on_quit"),
    "theme": ("ui", "theme"),
    "ui_style": ("ui", "style"),
    "video_quality": ("ffmpeg", "quality"),
    "hardware_accel": ("ffmpeg", "hardware_accel"),
    "ffmpeg_path": ("ffmpeg", "path"),
    "server_port_first": ("server", "port_first"),
    "server_port_last": ("server", "port_last"),
    "temp_dir": ("temp", "dir"),
    "temp_cap_gib": ("temp", "cap_gib"),
    "web_interface_enabled": ("web", "enabled"),
    "web_port": ("web", "port"),
    "web_bind": ("web", "bind"),
    "web_roots": ("web", "roots"),
    "web_pin": ("web", "pin"),
    "subtitle_style": ("subtitles", "style"),
    "web_stream_autostart": ("web_stream", "autostart"),
    "web_stream_auto_next": ("web_stream", "auto_next"),
    "web_stream_show_tab": ("web_stream", "show_tab"),
}
"""Setting name -> (TOML table, key). ``web_pin`` is the PIN of :class:`StoredSettings`."""


def settings_path() -> Path:
    return paths.config_dir() / tempconfig.CONFIG_NAME


def load_settings(path: Path) -> StoredSettings:
    """Read the file (missing: the defaults) and migrate a ``subtitle_style.json`` next to it
    (:func:`migrate_style`). Raises a ``ConfigError`` subclass or ``PortRangeError``. Blocking."""
    doc = tempconfig.read_config(path)
    stored = _decode_settings(doc)
    has_style = isinstance(subtitles := doc.get("subtitles"), dict) and "style" in subtitles
    return migrate_style(path, stored, has_style=has_style)


def migrate_style(path: Path, stored: StoredSettings, *, has_style: bool) -> StoredSettings:
    """Absorb the M3.4 ``subtitle_style.json`` next to ``path`` once (M5.6.6). Blocking.

    Runs only while the file exists and no ``subtitle_style.json.migrated`` does. The old style
    is taken (as M3.4: an unusable file gives the default) unless the settings file already has
    one, saved, then the old file is renamed to ``.migrated`` (kept for the user, never read
    again). A failed save or rename is logged and leaves the old file, so the next start tries
    again; the old style is used for this run either way.
    """
    legacy = path.parent / STYLE_FILE
    done = path.parent / (STYLE_FILE + ".migrated")
    if not os.path.lexists(legacy) or os.path.lexists(done):
        return stored
    if not has_style:
        stored = StoredSettings(
            dataclasses.replace(stored.settings, subtitle_style=load_style(legacy)),
            stored.web_pin,
        )
        try:
            save_settings(path, stored)
        except SettingsUnwritableError:
            log.warning("the subtitle style could not be moved into the settings file")
            return stored
    try:
        legacy.rename(done)
    except OSError:
        log.warning("%s could not be renamed after the migration", STYLE_FILE)
        return stored
    log.info("subtitle style moved from %s into the settings file", STYLE_FILE)
    return stored


def _decode_settings(doc: Mapping[str, object]) -> StoredSettings:
    values: dict[str, object] = {}
    for name, (table, key) in TOML_KEYS.items():
        section = doc.get(table, {})
        if not isinstance(section, dict):
            raise ConfigUnparsableError("a table in the config file is not a table")
        if key in section:
            values[name] = section[key]
    pin = check_pin(values.pop("web_pin", ""))
    if "temp_cap_gib" in values:  # as M11.3: numeric text is accepted
        values["temp_cap_gib"] = tempconfig.parse_cap_gib(values["temp_cap_gib"])
    if "temp_dir" in values and (not isinstance(values["temp_dir"], str) or not values["temp_dir"]):
        raise TempDirNotDirectoryError("the temp folder is empty or not text")  # as M11.3
    try:
        settings = decode_fields(Settings, values, "settings")
    except InvalidDataError:
        raise ConfigUnparsableError("a key in the config file has the wrong type") from None
    return StoredSettings(validate(settings), pin)


def _toml(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)  # finite (checked); repr of a float is valid TOML
    if isinstance(value, str):  # StrEnum too; validated text is UTF-8 encodable
        return '"' + "".join(_toml_char(c) for c in value) + '"'
    if isinstance(value, tuple):
        return "[" + ", ".join(map(_toml, value)) + "]"
    if isinstance(value, SubtitleStyle):  # an inline table of the non-default fields
        default = SubtitleStyle().to_dict()
        items = [f"{k} = {_toml(v)}" for k, v in value.to_dict().items() if v != default[k]]
        return "{ " + ", ".join(items) + " }"
    raise TypeError("unsupported setting type")


def _toml_char(char: str) -> str:
    return f"\\u{ord(char):04X}" if char in '"\\\x7f' or ord(char) < 0x20 else char


def save_settings(path: Path, stored: StoredSettings) -> None:
    """Write the non-default values atomically, mode 0600 (the file holds the PIN). Blocking.

    shortcut: comments and unknown keys in the file are not kept; keep them (a TOML editing
    library) if users start editing the file by hand.
    """
    default = StoredSettings()
    tables: dict[str, list[str]] = {}
    for name, (table, key) in TOML_KEYS.items():
        if name == "web_pin":
            value, default_value = stored.web_pin, default.web_pin
        else:
            value, default_value = getattr(stored.settings, name), getattr(default.settings, name)
        if value != default_value:
            tables.setdefault(table, []).append(f"{key} = {_toml(value)}")
    text = "# ChromecastPlaylist settings, written by the app.\n" + "".join(
        f"\n[{table}]\n" + "".join(f"{line}\n" for line in lines) for table, lines in tables.items()
    )
    try:
        paths.ensure_dir(path.parent)
        fd, temp = tempfile.mkstemp(dir=path.parent, suffix=".partial")  # mode 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            Path(temp).replace(path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
    except OSError:
        raise SettingsUnwritableError("the settings file cannot be written") from None


def check_paths(old: Settings, new: Settings, base: Path) -> None:
    """The disk checks of a patch, for the path settings it changes. Blocking.

    A new temp folder must be usable (created if missing, as M11.3; relative to ``base``, the
    config folder); a new ffmpeg path must name an executable file; each added web library
    folder must be an existing folder. A folder that went missing since it was stored is not
    checked again (a removable drive).
    """
    if new.temp_dir and new.temp_dir != old.temp_dir:
        tempconfig.validate_dir(new.temp_dir, base)
    if new.ffmpeg_path and new.ffmpeg_path != old.ffmpeg_path:
        ffmpeg = Path(new.ffmpeg_path)
        if not (ffmpeg.is_file() and os.access(ffmpeg, os.X_OK)):
            raise FfmpegPathInvalidError("the ffmpeg path names no executable file")
    for root in set(new.web_roots) - set(old.web_roots):
        if not Path(root).is_dir():
            raise WebRootInvalidError("a web library folder is not a folder")
