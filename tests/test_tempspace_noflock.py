"""M11.18: the temp space on a file system without ``flock`` (Flatpak portal FUSE: ENOSYS), and a
start-up that never stops because of the temp folder."""

import errno
import logging
import os
import sys
from pathlib import Path

import pytest

from chromecastplaylist.core import paths, tempspace
from chromecastplaylist.core.errors import TranscodeError
from chromecastplaylist.core.tempconfig import CUSTOM_SUBDIR
from chromecastplaylist.core.tempspace import (
    INSTANCE_PREFIX,
    LOCK_NAME,
    OUTPUT_PREFIX,
    TempSpace,
    process_temp_space,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock")


@pytest.fixture(params=[errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP])
def no_flock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> int:
    def flock(fd: int, op: int) -> None:
        raise OSError(request.param, os.strerror(request.param))

    monkeypatch.setattr(tempspace.fcntl, "flock", flock)
    return int(request.param)


def test_instance_is_made_without_a_lock(
    tmp_path: Path, no_flock: int, caplog: pytest.LogCaptureFixture
) -> None:
    space = TempSpace(tmp_path / "tmp")
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.core.tempspace"):
        directory = space.acquire()
    assert directory.is_dir() and directory.name.startswith(INSTANCE_PREFIX)
    assert space._lock_fd is None and not (directory / LOCK_NAME).exists()
    assert sum("locking is unavailable" in r.getMessage() for r in caplog.records) == 1
    assert all(str(tmp_path) not in r.getMessage() for r in caplog.records)
    space.release()
    assert not directory.exists()


def test_sweep_removes_nothing_without_flock(tmp_path: Path, no_flock: int) -> None:
    root = tmp_path / "tmp"
    dead = root / f"{INSTANCE_PREFIX}dead"
    dead.mkdir(parents=True)
    (dead / LOCK_NAME).write_bytes(b"")
    (root / f"{OUTPUT_PREFIX}old.mp4").write_bytes(b"x")
    space = TempSpace(root)
    space.acquire()
    assert space.sweep() == 0
    assert dead.is_dir() and (root / f"{OUTPUT_PREFIX}old.mp4").exists()
    space.release()


def test_second_instance_does_not_touch_the_first(tmp_path: Path, no_flock: int) -> None:
    a, b = TempSpace(tmp_path / "tmp"), TempSpace(tmp_path / "tmp")
    a.acquire(), b.acquire()
    assert a.path != b.path
    out = a.make_output(".mp4")
    out.write_bytes(b"a")
    assert b.sweep() == 0
    b.release()
    assert out.exists() and a.path.is_dir()
    a.release()


def test_cap_eviction_still_works(tmp_path: Path, no_flock: int) -> None:
    space = TempSpace(tmp_path / "tmp", cap_bytes=150)
    space.acquire()
    old, new = space.path / f"{OUTPUT_PREFIX}old", space.path / f"{OUTPUT_PREFIX}new"
    old.write_bytes(b"x" * 100)
    os.utime(old, (1, 1))
    new.write_bytes(b"x" * 100)
    assert space.enforce_cap() == 1
    assert not old.exists() and new.exists()
    space.release()


def test_other_flock_errors_still_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only "cannot lock here" errnos are tolerated; anything else keeps the M2.2 behaviour."""

    def flock(fd: int, op: int) -> None:
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(tempspace.fcntl, "flock", flock)
    with pytest.raises(TranscodeError):
        TempSpace(tmp_path / "tmp").acquire()
    assert not list((tmp_path / "tmp").glob(f"{INSTANCE_PREFIX}*"))


def test_normal_file_system_still_locks_and_sweeps(tmp_path: Path) -> None:
    root = tmp_path / "tmp"
    dead = root / f"{INSTANCE_PREFIX}dead"
    dead.mkdir(parents=True)
    (dead / LOCK_NAME).write_bytes(b"")
    space = TempSpace(root)
    space.acquire()
    assert space._lock_fd is not None and (space.path / LOCK_NAME).exists()
    assert space.sweep() == 1 and not dead.exists()
    space.release()


# ---- start-up never stops because of the temp folder -------------------------------------------


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from chromecastplaylist import app

    for var, sub in [("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state")]:
        monkeypatch.setenv(var, str(tmp_path / sub))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("CHROMECASTPLAYLIST_TEMP_DIR", raising=False)
    monkeypatch.setattr(app, "_run_ui", lambda: 0)  # the window is not under test
    monkeypatch.setattr(app, "setup_logging", lambda **_: None)  # keep caplog on the records
    return tmp_path


def save_temp_dir(tmp_path: Path, folder: Path) -> Path:
    config = paths.ensure_dir(tmp_path / "config" / "chromecastplaylist") / "config.toml"
    config.write_text(f'[temp]\ndir = "{folder}"\n')
    return config


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the read-only mode")
def test_read_only_saved_folder_falls_back_to_the_default(
    env: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from chromecastplaylist import app

    folder = env / "ro"
    folder.mkdir()
    folder.chmod(0o500)
    config = save_temp_dir(env, folder)
    before = config.read_text()
    try:
        with caplog.at_level(logging.WARNING):
            assert app.run() == 0
        assert process_temp_space().path.parent == paths.temp_dir()
        assert any("temp_dir_not_writable" in r.getMessage() for r in caplog.records)
        assert all(str(env) not in r.getMessage() for r in caplog.records)
        assert config.read_text() == before  # the saved setting is kept
    finally:
        process_temp_space().release()
        folder.chmod(0o700)


def test_saved_folder_that_cannot_hold_an_instance_falls_back(
    env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from chromecastplaylist import app

    folder = env / "chosen"
    save_temp_dir(env, folder)
    real = tempspace._create_instance

    def create(root: Path) -> tuple[Path, int | None]:
        if root.name == CUSTOM_SUBDIR:
            raise TranscodeError("the temporary directory cannot be created")
        return real(root)

    monkeypatch.setattr(tempspace, "_create_instance", create)
    with caplog.at_level(logging.WARNING):
        assert app.run() == 0
    assert process_temp_space().path.parent == paths.temp_dir()
    assert any("transcode_failed" in r.getMessage() for r in caplog.records)
    process_temp_space().release()


def test_start_up_continues_when_no_temp_folder_works(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist import app

    def create(root: Path) -> tuple[Path, int | None]:
        raise TranscodeError("the temporary directory cannot be created")

    monkeypatch.setattr(tempspace, "_create_instance", create)
    assert app.run() == 0


def test_portal_like_folder_without_flock_starts(
    env: Path, no_flock: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported bug: a saved folder whose file system has no flock now works as is."""
    from chromecastplaylist import app

    folder = env / "portal"
    save_temp_dir(env, folder)
    assert app.run() == 0
    space = process_temp_space()
    assert space.path.parent == folder / CUSTOM_SUBDIR
    space.release()


# ---- tester additions (M11.18.2) ---------------------------------------------------------------


def _flock_failing_after(monkeypatch: pytest.MonkeyPatch, ok_calls: int) -> None:
    real, calls = tempspace.fcntl.flock, [0]

    def flock(fd: int, op: int) -> None:
        calls[0] += 1
        if calls[0] > ok_calls:
            raise OSError(errno.ENOSYS, "nosys")
        real(fd, op)

    monkeypatch.setattr(tempspace.fcntl, "flock", flock)


def test_lock_only_failure_is_an_error_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard works, instance lock does not: not treated as a no-flock root (documented limit)."""
    _flock_failing_after(monkeypatch, 1)
    with pytest.raises(TranscodeError):
        TempSpace(tmp_path / "tmp").acquire()
    assert not list((tmp_path / "tmp").glob(f"{INSTANCE_PREFIX}*"))


def test_sweep_only_failure_removes_nothing_and_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tmp"
    dead = root / f"{INSTANCE_PREFIX}dead"
    dead.mkdir(parents=True)
    (dead / LOCK_NAME).write_bytes(b"")
    space = TempSpace(root)
    _flock_failing_after(monkeypatch, 2)  # guard + instance lock in acquire, then ENOSYS
    space.acquire()
    assert space.sweep() == 0 and dead.is_dir()
    space.release()


def test_explicit_temp_dir_that_is_unusable_still_errors(env: Path) -> None:
    from chromecastplaylist import app
    from chromecastplaylist.core.errors import ConfigError

    blocker = env / "afile"
    blocker.write_text("x")
    with pytest.raises(ConfigError):
        app.run(temp_dir=str(blocker))


def test_missing_unwritable_env_folder_falls_back_and_keeps_config(
    env: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from chromecastplaylist import app

    blocker = env / "afile"
    blocker.write_text("x")
    monkeypatch.setenv("CHROMECASTPLAYLIST_TEMP_DIR", str(blocker / "sub"))
    with caplog.at_level(logging.WARNING):
        assert app.run() == 0
    assert process_temp_space().path.parent == paths.temp_dir()
    assert all(str(env) not in r.getMessage() for r in caplog.records)
    process_temp_space().release()
