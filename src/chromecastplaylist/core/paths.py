"""Per-user directories for configuration, data, cache, logs and temporary files.

All locations come from ``platformdirs`` (XDG on Linux, ``%APPDATA%`` and friends on Windows,
``~/Library`` on macOS), so nothing else in the code base hard-codes ``~/.config`` or ``/tmp``.
The functions only compute a path; :func:`ensure_dir` creates it. On Linux the XDG environment
variables (``XDG_CONFIG_HOME`` and the others) are honoured, which is how tests redirect them.

``temp_dir()`` is a sub-directory of the cache directory, not the system temp directory: the
transcoder writes growing files that can be several gigabytes, and ``/tmp`` is often a small RAM
disk. It is private to the user and may be emptied at start-up (M1.7.2).
"""

import ntpath
import os
import re
from pathlib import Path

import platformdirs

APP_NAME = "chromecastplaylist"
"""Directory and logger name; the display name is ChromecastPlaylist."""

TEMP_SUBDIR = "tmp"
PRIVATE_MODE = 0o700


def config_dir() -> Path:
    """Settings and per-device overrides."""
    return Path(platformdirs.user_config_dir(APP_NAME, appauthor=False))


def profiles_dir() -> Path:
    """Exported device profiles the user dropped in (M9.6.3), loaded at start."""
    return config_dir() / "profiles"


def data_dir() -> Path:
    """Durable state that is not configuration: the SQLite database (playlists, resume)."""
    return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))


def cache_dir() -> Path:
    """Disposable files (thumbnails, converted subtitles)."""
    return Path(platformdirs.user_cache_dir(APP_NAME, appauthor=False))


def log_dir() -> Path:
    """Rotating log files."""
    return Path(platformdirs.user_log_dir(APP_NAME, appauthor=False))


def temp_dir() -> Path:
    """Working files of transcodes; safe to delete when no job is running."""
    return cache_dir() / TEMP_SUBDIR


def ensure_dir(path: Path) -> Path:
    """Create ``path`` (and parents) if missing and return it.

    The directory itself is made private (mode 0700) when this call creates it, because it can
    hold converted copies of the user's media. An existing directory keeps its permissions.
    Raises ``OSError`` if the directory cannot be created.
    """
    existed = path.is_dir()
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_MODE)
    if not existed and os.name == "posix":
        path.chmod(PRIVATE_MODE)  # mkdir's mode is masked by the umask; parents keep the default
    return path


WINDOWS = os.name == "nt"
LONG_PATH_CHARS = 248
"""From this length on, a Windows path gets the ``\\\\?\\`` prefix (``MAX_PATH`` is 260 with the
NUL; folders stop at 248). Shorter paths stay as they are."""


def long_path(text: str, *, windows: bool = WINDOWS) -> str:
    """``text`` (an absolute path) in the form a non-long-path-aware Windows tool can open.

    For paths handed to ffmpeg/ffprobe (4.4 to 5.0 open only up to ``MAX_PATH``) and to file
    opens. On Windows an absolute drive path (``C:\\...``) or UNC path (``\\\\server\\share``) of
    ``LONG_PATH_CHARS`` or more gets the extended-length prefix (``\\\\?\\C:\\...``,
    ``\\\\?\\UNC\\server\\share\\...``), normalised first because the prefix turns off ``/`` and
    ``..`` handling. Anything else, and every path off Windows, is returned unchanged.
    """
    if not windows or len(text) < LONG_PATH_CHARS or text.startswith(("\\\\?\\", "//?/")):
        return text
    norm = ntpath.normpath(text)
    if norm.startswith("\\\\"):
        return "\\\\?\\UNC\\" + norm[2:]
    if re.match(r"[A-Za-z]:\\", norm):
        return "\\\\?\\" + norm
    return text


def tool_arg(path: Path) -> str:
    """``path`` made absolute, as an argument for ffmpeg/ffprobe (see :func:`long_path`)."""
    return long_path(str(path.absolute()))
