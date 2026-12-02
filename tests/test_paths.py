"""M1.2.4: ``core/paths.py``."""

import os
import stat
import sys
from pathlib import Path

import pytest

from chromecastplaylist.core import paths
from chromecastplaylist.core.logging import default_log_dir
from chromecastplaylist.core.paths import (
    cache_dir,
    config_dir,
    data_dir,
    ensure_dir,
    log_dir,
    temp_dir,
)


@pytest.fixture
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("CONFIG", "DATA", "CACHE", "STATE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))
    return tmp_path


@pytest.mark.skipif(sys.platform != "linux", reason="XDG variables are Linux-only")
def test_locations_follow_xdg_and_the_app_name(xdg: Path) -> None:
    assert paths.config_dir() == xdg / "config" / "chromecastplaylist"
    assert paths.data_dir() == xdg / "data" / "chromecastplaylist"
    assert paths.cache_dir() == xdg / "cache" / "chromecastplaylist"
    assert paths.temp_dir() == xdg / "cache" / "chromecastplaylist" / "tmp"
    assert paths.log_dir().is_relative_to(xdg)
    assert paths.log_dir().parts[-2:] == ("chromecastplaylist", "log")


def test_every_location_is_absolute_and_mentions_the_app() -> None:
    for func in (paths.config_dir, paths.data_dir, paths.cache_dir, paths.log_dir, paths.temp_dir):
        value = func()
        assert isinstance(value, Path)
        assert value.is_absolute()
        assert "chromecastplaylist" in value.parts


def test_temp_dir_is_inside_the_cache_dir_and_the_locations_differ() -> None:
    assert paths.temp_dir().parent == paths.cache_dir()
    locations = {paths.config_dir(), paths.data_dir(), paths.cache_dir(), paths.log_dir()}
    assert len(locations) == 4


def test_logging_uses_the_same_log_directory() -> None:
    assert default_log_dir() == paths.log_dir()


def test_functions_do_not_create_directories(xdg: Path) -> None:
    paths.config_dir()
    paths.temp_dir()
    assert not any(xdg.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_ensure_dir_creates_a_private_directory(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "tmp"
    assert paths.ensure_dir(target) == target
    assert target.is_dir()
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_ensure_dir_leaves_an_existing_directory_alone(tmp_path: Path) -> None:
    target = tmp_path / "shared"
    target.mkdir()
    target.chmod(0o755)
    paths.ensure_dir(target)
    paths.ensure_dir(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_ensure_dir_raises_oserror_when_a_file_is_in_the_way(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(OSError):
        paths.ensure_dir(blocker / "sub")
    with pytest.raises(OSError):
        paths.ensure_dir(blocker)


# ----------------------------------------------------------------------
# M1.2 tester round: independent expectations and attempts to break M1.2.
#
# Expectations here are written from the raw ffprobe JSON and from first principles, not from the
# developer's tables or helpers.

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX scripts / process groups")


# ---------------------------------------------------------------------------------------------
# M1.2.4: paths
# ---------------------------------------------------------------------------------------------

_ALL = (config_dir, data_dir, cache_dir, log_dir, temp_dir)


@posix_only
def test_xdg_variables_are_honoured_and_nothing_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var, sub in [
        ("XDG_CONFIG_HOME", "c"),
        ("XDG_DATA_HOME", "d"),
        ("XDG_CACHE_HOME", "ca"),
        ("XDG_STATE_HOME", "s"),
    ]:
        monkeypatch.setenv(var, str(tmp_path / sub))
    assert config_dir() == tmp_path / "c" / "chromecastplaylist"
    assert data_dir() == tmp_path / "d" / "chromecastplaylist"
    assert cache_dir() == tmp_path / "ca" / "chromecastplaylist"
    assert temp_dir() == cache_dir() / "tmp"
    assert log_dir().is_relative_to(tmp_path / "s")
    assert list(tmp_path.iterdir()) == []


@posix_only
def test_relative_and_empty_xdg_values_are_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, "relative/dir")
    for fn in _ALL:
        assert fn().is_absolute(), fn
        assert str(tmp_path / "home") in str(fn())
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, "")
    for fn in _ALL:
        assert str(tmp_path / "home") in str(fn())


@posix_only
@pytest.mark.parametrize("umask", [0o000, 0o077, 0o022])
def test_ensure_dir_leaf_is_private_for_any_umask(tmp_path: Path, umask: int) -> None:
    old = os.umask(umask)
    try:
        leaf = ensure_dir(tmp_path / "a" / "b" / "leaf")
    finally:
        os.umask(old)
    assert stat.S_IMODE(leaf.stat().st_mode) == 0o700


@posix_only
def test_ensure_dir_keeps_existing_permissions_and_rejects_a_file(tmp_path: Path) -> None:
    existing = tmp_path / "e"
    existing.mkdir()
    existing.chmod(0o755)
    assert ensure_dir(existing) == existing
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755
    (tmp_path / "f").write_text("x")
    with pytest.raises(OSError):
        ensure_dir(tmp_path / "f")
