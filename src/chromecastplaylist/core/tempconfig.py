"""Temp folder and temp cap settings, before the full settings store (M5.6.1) exists.

Each key is resolved on its own, first match wins: command-line option, environment variable,
config file, default.

=============  ===================  ===============================  =====================
key            CLI option           environment variable             ``config.toml``
=============  ===================  ===============================  =====================
temp folder    ``--temp-dir PATH``  ``CHROMECASTPLAYLIST_TEMP_DIR``   ``[temp] dir``
temp cap       ``--temp-cap GIB``   ``CHROMECASTPLAYLIST_TEMP_CAP_GIB``  ``[temp] cap_gib``
=============  ===================  ===============================  =====================

The config file is ``config_dir()/config.toml``, the settings file of ``core/settings.py``
(M5.6.1), which owns the same two keys; this module adds the CLI and environment layers.
Defaults: ``paths.temp_dir()`` and 20 GiB. The cap is in GiB (decimals allowed), at least
:data:`MIN_CAP_GIB`.

A chosen folder is never used directly: everything goes into ``<folder>/chromecastplaylist-tmp/``
(:data:`CUSTOM_SUBDIR`), so the sweep and the cap can never touch the user's own files there.
"""

import logging
import math
import os
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from chromecastplaylist.core import paths, tempspace
from chromecastplaylist.core.errors import (
    ConfigUnparsableError,
    TempCapInvalidError,
    TempCapTooSmallError,
    TempDirNotDirectoryError,
    TempDirNotWritableError,
)

ENV_DIR = "CHROMECASTPLAYLIST_TEMP_DIR"
ENV_CAP = "CHROMECASTPLAYLIST_TEMP_CAP_GIB"
CONFIG_NAME = "config.toml"
CUSTOM_SUBDIR = f"{paths.APP_NAME}-tmp"
MIN_CAP_GIB = 1.0
MAX_CAP_GIB = float(1024 * 1024)  # 1 PiB: anything above is a typo
GIB = 1024**3
log = logging.getLogger(__name__)
MAX_CONFIG_BYTES = 64 * 1024 * 1024
"""A larger file is refused, not loaded whole (a sparse or runaway file). Generous on purpose."""


@dataclass(frozen=True, slots=True)
class TempSettings:
    """The effective settings. ``root`` None means the default ``paths.temp_dir()``."""

    root: Path | None
    cap_bytes: int


def parse_cap(value: object) -> int:
    """GiB (number or numeric text) to bytes. Raises TempCapInvalidError / TempCapTooSmallError."""
    return int(parse_cap_gib(value) * GIB)


def parse_cap_gib(value: object) -> float:
    """GiB (number or numeric text) checked and returned as a float GiB value (same errors)."""
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            raise TempCapInvalidError("the temp cap is not a number") from None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TempCapInvalidError("the temp cap is not a number")
    # only floats can be nan/inf; math.isfinite(huge int) would raise OverflowError
    if isinstance(value, float) and not math.isfinite(value):
        raise TempCapInvalidError("the temp cap is not a number")
    if value < MIN_CAP_GIB:
        raise TempCapTooSmallError("the temp cap is below the minimum")
    if value > MAX_CAP_GIB:
        raise TempCapInvalidError("the temp cap is too large")
    return float(value)


def validate_dir(value: object, base: Path | None = None) -> Path:
    """An absolute, existing (made if missing), writable folder.

    A relative path is under ``base``, or under the working directory when ``base`` is None (a
    working directory that was deleted gives ``temp_dir_not_directory``, not a raw error).

    ``~`` is expanded. A folder this call creates gets mode 0700; an existing one keeps its mode
    (the instance directories inside are always 0700).
    """
    if not isinstance(value, str) or not value.strip():
        raise TempDirNotDirectoryError("the temp folder is empty or not text")
    try:
        path = Path(value).expanduser()  # RuntimeError: no home folder to expand "~" with
        if base is not None and not path.is_absolute():
            path = base / path
        path = path.resolve()  # makes a relative path absolute against the working directory
        exists, is_dir = path.exists(), path.is_dir()
    except (RuntimeError, ValueError, OSError):  # ValueError: a NUL byte in the path
        raise TempDirNotDirectoryError("the temp folder is not a usable path") from None
    if exists and not is_dir:
        raise TempDirNotDirectoryError("the temp folder is not a directory")
    try:
        paths.ensure_dir(path)
    except OSError:
        raise TempDirNotWritableError("the temp folder cannot be created") from None
    if not os.access(path, os.W_OK | os.X_OK):
        raise TempDirNotWritableError("the temp folder is not writable")
    return path


def read_config(config_file: Path) -> Mapping[str, object]:
    """The whole config file as TOML data; ``{}`` if there is no file (also read by
    ``core/settings.py``).

    Anything that is not a regular, valid UTF-8 TOML file is ``config_unparsable``: a directory,
    a FIFO (opened non-blocking, so it cannot hang the start), a device such as ``/dev/zero``
    (endless), a file over :data:`MAX_CONFIG_BYTES`, bad TOML, nesting deep enough to exhaust the
    parser's recursion.
    """
    try:
        fd = os.open(config_file, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ConfigUnparsableError("the config file cannot be opened") from None
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ConfigUnparsableError("the config file is not a regular file")
            raw = handle.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigUnparsableError("the config file is too large")
        # TOMLDecodeError and UnicodeDecodeError are ValueErrors; deep nesting is RecursionError
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        raise ConfigUnparsableError("the config file cannot be read") from None
    return data


def _read_file(config_file: Path) -> Mapping[str, object]:
    """The ``[temp]`` table of the config file; ``{}`` if there is no file."""
    section = read_config(config_file).get("temp", {})
    if not isinstance(section, dict):
        raise ConfigUnparsableError("[temp] in the config file is not a table")
    return section


def resolve_temp_settings(
    *,
    cli_dir: str | None = None,
    cli_cap: str | None = None,
    env: Mapping[str, str] | None = None,
    config_file: Path | None = None,
    fallback: bool = False,
) -> TempSettings:
    """Resolve both keys (CLI > environment > config file > default) and validate the winners.

    Creates the chosen folder if it is missing. Raises a :class:`ConfigError` subclass.
    ``fallback``: a stored (environment or config file) folder that is unusable gives the default
    folder and a WARNING instead of an error (start-up, M11.18); the stored value is not changed.
    An explicit ``cli_dir`` is always an error.
    """
    env = os.environ if env is None else env
    config_file = config_file if config_file is not None else paths.config_dir() / CONFIG_NAME
    file = _read_file(config_file)
    # an empty environment variable counts as unset; an empty CLI value is an error
    raw_dir: object
    base: Path | None = None  # the working directory
    if cli_dir is not None:
        raw_dir = cli_dir
    elif env.get(ENV_DIR):
        raw_dir = env[ENV_DIR]
    else:  # a relative folder in the file is relative to the config folder
        raw_dir, base = file.get("dir"), config_file.parent
    raw_cap = cli_cap if cli_cap is not None else env.get(ENV_CAP) or file.get("cap_gib")
    root = None
    if raw_dir is not None:
        try:
            root = validate_dir(raw_dir, base) / CUSTOM_SUBDIR
        except (TempDirNotDirectoryError, TempDirNotWritableError) as exc:
            if not fallback or cli_dir is not None:
                raise
            log.warning("temp folder unusable (%s); using the default temp folder", exc.code)
    cap = parse_cap(raw_cap) if raw_cap is not None else tempspace.DEFAULT_TEMP_CAP_BYTES
    return TempSettings(root, cap)


def apply_temp_settings(
    *, cli_dir: str | None = None, cli_cap: str | None = None, fallback: bool = False
) -> TempSettings:
    """Resolve the settings from the real environment and config file and activate them."""
    settings = resolve_temp_settings(cli_dir=cli_dir, cli_cap=cli_cap, fallback=fallback)
    tempspace.configure(settings.root, settings.cap_bytes)
    return settings
