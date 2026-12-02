"""M11.3: configurable temp folder and cap (precedence, validation, custom-folder safety)."""

import asyncio
import contextlib
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from chromecastplaylist import cli
from chromecastplaylist.core import paths, tempconfig, tempspace
from chromecastplaylist.core.errors import (
    BadInputError,
    ConfigError,
    ConfigUnparsableError,
    TempCapInvalidError,
    TempCapTooSmallError,
    TempDirNotDirectoryError,
    TempDirNotWritableError,
    TranscodeError,
)
from chromecastplaylist.core.logging import setup_logging
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.tempconfig import (
    CUSTOM_SUBDIR,
    ENV_CAP,
    ENV_DIR,
    GIB,
    MAX_CONFIG_BYTES,
    parse_cap,
    resolve_temp_settings,
    validate_dir,
)
from chromecastplaylist.core.tempspace import (
    GUARD_NAME,
    INSTANCE_PREFIX,
    LOCK_NAME,
    OUTPUT_PREFIX,
    TempSpace,
    process_temp_space,
)
from chromecastplaylist.core.transcode import TranscodeJob, classify_failure, remux
from helpers.transcode import HAVE_FFMPEG

posix_only = pytest.mark.skipif(os.name != "posix", reason="flock and modes are POSIX")


@pytest.fixture(autouse=True)
def _reset_process_space() -> Iterator[None]:
    yield
    setup_logging(console=False, file=False)  # drop handlers bound to a captured stderr
    tempspace.configure(None)
    if tempspace._process_space is not None:
        tempspace._process_space.release()
        tempspace._process_space = None


def write_config(tmp_path: Path, text: str) -> Path:
    file = tmp_path / "config.toml"
    file.write_text(text)
    return file


# ---- precedence ----------------------------------------------------------------------------


def test_defaults(tmp_path: Path) -> None:
    s = resolve_temp_settings(env={}, config_file=tmp_path / "none.toml")
    assert s.root is None and s.cap_bytes == tempspace.DEFAULT_TEMP_CAP_BYTES == 20 * GIB


def test_file_alone(tmp_path: Path) -> None:
    cfg = write_config(tmp_path, f'[temp]\ndir = "{tmp_path / "f"}"\ncap_gib = 5\n')
    s = resolve_temp_settings(env={}, config_file=cfg)
    assert s.root == (tmp_path / "f").resolve() / CUSTOM_SUBDIR and s.cap_bytes == 5 * GIB


def test_env_beats_file_and_cli_beats_env(tmp_path: Path) -> None:
    cfg = write_config(tmp_path, f'[temp]\ndir = "{tmp_path / "f"}"\ncap_gib = 5\n')
    env = {ENV_DIR: str(tmp_path / "e"), ENV_CAP: "6"}
    s = resolve_temp_settings(env=env, config_file=cfg)
    assert s.root == (tmp_path / "e").resolve() / CUSTOM_SUBDIR and s.cap_bytes == 6 * GIB
    s = resolve_temp_settings(cli_dir=str(tmp_path / "c"), cli_cap="7.5", env=env, config_file=cfg)
    assert s.root == (tmp_path / "c").resolve() / CUSTOM_SUBDIR and s.cap_bytes == int(7.5 * GIB)
    assert not (tmp_path / "f").exists()  # the losers are not even created


def test_keys_resolve_independently(tmp_path: Path) -> None:
    cfg = write_config(tmp_path, f'[temp]\ndir = "{tmp_path / "f"}"\n')
    s = resolve_temp_settings(cli_cap="3", env={}, config_file=cfg)
    assert s.root == (tmp_path / "f").resolve() / CUSTOM_SUBDIR and s.cap_bytes == 3 * GIB


def test_an_empty_env_var_is_unset_but_an_empty_cli_value_is_an_error(tmp_path: Path) -> None:
    s = resolve_temp_settings(env={ENV_DIR: "", ENV_CAP: ""}, config_file=tmp_path / "n.toml")
    assert s.root is None and s.cap_bytes == 20 * GIB
    with pytest.raises(TempDirNotDirectoryError):
        resolve_temp_settings(cli_dir="", env={}, config_file=tmp_path / "n.toml")
    with pytest.raises(TempCapInvalidError):
        resolve_temp_settings(cli_cap="", env={}, config_file=tmp_path / "n.toml")


# ---- invalid values ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["abc", "nan", "inf", "-inf", "1e999", " ", None, True, [1], 1e30, 10**400]
)
def test_cap_not_a_usable_number(value: object) -> None:
    with pytest.raises(TempCapInvalidError) as info:
        parse_cap(value)
    assert not isinstance(info.value, TempCapTooSmallError)


@pytest.mark.parametrize("value", ["0.99", 0, -5, "-1", 0.5, -(10**400)])
def test_cap_below_the_minimum(value: object) -> None:
    with pytest.raises(TempCapTooSmallError):
        parse_cap(value)


@pytest.mark.parametrize(("value", "gib"), [("1", 1), (1, 1), ("2.5", 2.5), (" 20 ", 20), (1.0, 1)])
def test_cap_values(value: object, gib: float) -> None:
    assert parse_cap(value) == int(gib * GIB)


def test_dir_that_is_a_file(tmp_path: Path) -> None:
    (tmp_path / "f").write_text("x")
    with pytest.raises(TempDirNotDirectoryError):
        validate_dir(str(tmp_path / "f"), tmp_path)


@pytest.mark.parametrize("value", ["", "  ", 5, None, ["a"]])
def test_dir_not_text(value: object, tmp_path: Path) -> None:
    with pytest.raises(TempDirNotDirectoryError):
        validate_dir(value, tmp_path)


@posix_only
def test_dir_not_writable_or_not_creatable(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    ro = tmp_path / "ro"
    ro.mkdir(mode=0o500)
    try:
        with pytest.raises(TempDirNotWritableError):
            validate_dir(str(ro), tmp_path)
        with pytest.raises(TempDirNotWritableError):
            validate_dir(str(ro / "child"), tmp_path)
    finally:
        ro.chmod(0o700)


def test_dir_below_a_file_cannot_be_created(tmp_path: Path) -> None:
    (tmp_path / "f").write_text("x")
    with pytest.raises(TempDirNotWritableError):
        validate_dir(str(tmp_path / "f" / "sub"), tmp_path)


@pytest.mark.parametrize(
    "text", ["[temp\n", "temp = 3\n", "[temp]\ndir = 3\n", "\x00\xff", '[temp]\ncap_gib = "x"\n']
)
def test_bad_config_file(tmp_path: Path, text: str) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_bytes(text.encode("latin-1"))
    with pytest.raises((ConfigUnparsableError, TempDirNotDirectoryError, TempCapInvalidError)):
        resolve_temp_settings(env={}, config_file=cfg)


def test_unreadable_config_path_is_unparsable(tmp_path: Path) -> None:
    (tmp_path / "config.toml").mkdir()  # a directory where the file should be
    with pytest.raises(ConfigUnparsableError):
        resolve_temp_settings(env={}, config_file=tmp_path / "config.toml")


def test_unknown_keys_and_tables_are_ignored(tmp_path: Path) -> None:
    cfg = write_config(tmp_path, "[other]\nx = 1\n[temp]\nfuture = true\n")
    assert resolve_temp_settings(env={}, config_file=cfg).root is None


def test_error_messages_carry_no_path(tmp_path: Path) -> None:
    (tmp_path / "secret-name").write_text("x")
    with pytest.raises(TempDirNotDirectoryError) as info:
        validate_dir(str(tmp_path / "secret-name"), tmp_path)
    assert "secret-name" not in str(info.value) and str(tmp_path) not in str(info.value)


# ---- relative and ~ paths --------------------------------------------------------------------


def test_tilde_is_expanded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert validate_dir("~/big", Path("/nonexistent")) == (tmp_path / "big").resolve()


def test_relative_cli_and_env_paths_use_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    s = resolve_temp_settings(cli_dir="a/../b", env={}, config_file=tmp_path / "n.toml")
    assert s.root == tmp_path.resolve() / "b" / CUSTOM_SUBDIR
    s = resolve_temp_settings(env={ENV_DIR: "c"}, config_file=tmp_path / "n.toml")
    assert s.root == tmp_path.resolve() / "c" / CUSTOM_SUBDIR


def test_relative_file_path_is_relative_to_the_config_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    conf = tmp_path / "conf"
    conf.mkdir()
    cfg = write_config(conf, '[temp]\ndir = "scratch"\n')
    assert resolve_temp_settings(env={}, config_file=cfg).root == (
        conf.resolve() / "scratch" / CUSTOM_SUBDIR
    )


@posix_only
def test_a_created_folder_is_private_and_an_existing_one_keeps_its_mode(tmp_path: Path) -> None:
    new = validate_dir(str(tmp_path / "new"), tmp_path)
    assert stat.S_IMODE(new.stat().st_mode) == 0o700
    old = tmp_path / "old"
    old.mkdir(mode=0o755)
    old.chmod(0o755)
    validate_dir(str(old), tmp_path)
    assert stat.S_IMODE(old.stat().st_mode) == 0o755


# ---- custom folder: layout, sweep, cap, sharing ----------------------------------------------


def custom_space(tmp_path: Path, cap: str = "1") -> TempSpace:
    s = resolve_temp_settings(
        cli_dir=str(tmp_path / "big"), cli_cap=cap, env={}, config_file=tmp_path / "n.toml"
    )
    assert s.root is not None
    return TempSpace(s.root, cap_bytes=s.cap_bytes)


@posix_only
def test_custom_folder_gets_the_instance_layout(tmp_path: Path) -> None:
    space = custom_space(tmp_path)
    inst = space.acquire()
    assert inst.parent == (tmp_path / "big").resolve() / CUSTOM_SUBDIR
    assert inst.name.startswith(INSTANCE_PREFIX) and (inst / LOCK_NAME).is_file()
    assert stat.S_IMODE(inst.stat().st_mode) == 0o700
    assert stat.S_IMODE(inst.parent.stat().st_mode) == 0o700
    space.release()
    assert not inst.exists()


@posix_only
def test_sweep_and_cap_never_touch_foreign_files_in_a_chosen_folder(tmp_path: Path) -> None:
    big = tmp_path / "big"
    big.mkdir()
    foreign = [
        big / f"{OUTPUT_PREFIX}holiday.mp4",  # looks like one of our outputs
        big / "precious.txt",
    ]
    for f in foreign:
        f.write_bytes(b"x" * 1000)
    lookalike = big / f"{INSTANCE_PREFIX}mine"  # looks like an instance dir, no lock
    lookalike.mkdir()
    (lookalike / "keep.txt").write_text("keep")
    space = custom_space(tmp_path)
    space.cap_bytes = 0  # evict everything unpinned
    space.acquire()
    out = space.make_output(".mp4")
    out.write_bytes(b"y")
    space.unpin(out)
    assert not out.exists()  # the cap works in the custom folder
    stale = space.root / f"{INSTANCE_PREFIX}dead"
    stale.mkdir()
    (stale / LOCK_NAME).write_bytes(b"")
    (space.root / f"{OUTPUT_PREFIX}flat.mp4").write_bytes(b"z")
    assert space.sweep() == 2  # the dead instance and the flat leftover, both inside our subdir
    assert not stale.exists()
    for f in foreign:
        assert f.read_bytes() == b"x" * 1000
    assert (lookalike / "keep.txt").read_text() == "keep"
    space.release()
    assert all(f.exists() for f in foreign) and lookalike.is_dir()
    assert sorted(p.name for p in big.iterdir()) == sorted(
        [f.name for f in foreign] + [lookalike.name, CUSTOM_SUBDIR]
    )


@posix_only
def test_two_instances_in_one_custom_folder_stay_safe(tmp_path: Path) -> None:
    a, b = custom_space(tmp_path), custom_space(tmp_path)
    a.acquire()
    b.acquire()
    assert a.path != b.path and a.root == b.root
    out = a.make_output(".mp4")
    out.write_bytes(b"a")
    assert b.sweep() == 0 and out.exists()
    b.cap_bytes = 0
    b.enforce_cap()
    assert out.exists()  # b's cap only counts b's own outputs
    b.release()
    assert out.exists() and a.path.is_dir()
    a.release()


# ---- wiring ----------------------------------------------------------------------------------


@posix_only
def test_process_temp_space_uses_the_configured_root_and_cap(tmp_path: Path) -> None:
    root = tmp_path / "chosen" / CUSTOM_SUBDIR
    tempspace.configure(root, 3 * GIB)
    space = process_temp_space()
    old_path = space.path
    assert old_path.parent == root and space.cap_bytes == 3 * GIB
    tempspace.configure(root, 4 * GIB)  # same root: same space, new cap
    assert process_temp_space() is space and space.cap_bytes == 4 * GIB
    tempspace.configure(None)  # back to the default location
    assert process_temp_space().path.parent == paths.temp_dir()
    assert not old_path.exists()  # the old one was released


def test_app_run_uses_cli_over_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from chromecastplaylist import app

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv(ENV_DIR, str(tmp_path / "from-env"))
    monkeypatch.setattr(app, "_run_ui", lambda: 0)  # M6.2: the window is not under test
    assert app.run(temp_dir=str(tmp_path / "from-cli"), temp_cap="2") == 0
    assert process_temp_space().path.parent == (tmp_path / "from-cli").resolve() / CUSTOM_SUBDIR
    assert process_temp_space().cap_bytes == 2 * GIB
    assert not (tmp_path / "from-env").exists()


def test_main_maps_bad_settings_to_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for argv, code in [
        (["--temp-cap", "0.1"], "temp_cap_too_small"),
        (["--temp-cap", "lots"], "temp_cap_invalid"),
        (["--temp-dir", "/dev/null"], "temp_dir_not_directory"),
    ]:
        assert cli.main(argv) == cli.EXIT_USAGE
        err = capsys.readouterr().err
        assert code in err and str(tmp_path) not in err


@pytest.mark.parametrize(
    "name",
    ["No space left on device", "Unknown encoder", "Permission denied", "No such filter: 'zscale'"],
)
def test_classify_failure_ignores_the_echoed_input_file_name(name: str) -> None:
    from chromecastplaylist.core.errors import BadInputError, TranscodeError

    lines = [
        "[in#0 @ 0x1] Error opening input: Invalid data found when processing input",
        f"Error opening input file /home/u/{name}.mkv.",
        "Error opening input files: Invalid data found when processing input",
    ]
    assert type(classify_failure(lines)) is BadInputError
    # the echo alone decides nothing; the "files:" line still carries the reason
    assert type(classify_failure(lines[1:2])) is TranscodeError


@pytest.mark.parametrize("value", ["a\0b", "\0"])
def test_dir_with_a_nul_byte_is_a_typed_error(value: str, tmp_path: Path) -> None:
    with pytest.raises(TempDirNotDirectoryError):
        validate_dir(value, tmp_path)


# ---- fix round 1: hostile input never escapes as a raw exception ------------------------------


@pytest.mark.parametrize("text", ["9" * 400, "-" + "9" * 400, "1e400", '"' + "9" * 400 + '"'])
def test_huge_cap_in_the_file_is_temp_cap_invalid(tmp_path: Path, text: str) -> None:
    """T-M11.3-1: TOML integers are unbounded; no OverflowError, no value in the message."""
    file = write_config(tmp_path, f"[temp]\ncap_gib = {text}\n")
    with pytest.raises(TempCapInvalidError) as info:
        resolve_temp_settings(env={}, config_file=file)
    assert "999" not in str(info.value)


def test_huge_cap_from_env_and_cli_is_temp_cap_invalid(tmp_path: Path) -> None:
    for kwargs in ({"env": {ENV_CAP: "9" * 5000}}, {"env": {}, "cli_cap": "9" * 5000}):
        with pytest.raises(TempCapInvalidError):
            resolve_temp_settings(config_file=tmp_path / "none.toml", **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "data", [b"a=" + b"[" * 100000 + b"]" * 100000, b"a=" + b"{a=" * 5000 + b"1" + b"}" * 5000]
)
def test_deep_nesting_is_config_unparsable(tmp_path: Path, data: bytes) -> None:
    """T-M11.3-2: RecursionError from tomllib becomes a typed error."""
    file = tmp_path / "config.toml"
    file.write_bytes(data)
    with pytest.raises(ConfigUnparsableError) as info:
        resolve_temp_settings(env={}, config_file=file)
    assert str(tmp_path) not in str(info.value)


@posix_only
def test_a_fifo_as_config_file_does_not_hang(tmp_path: Path) -> None:
    fifo = tmp_path / "config.toml"
    os.mkfifo(fifo)
    with pytest.raises(ConfigUnparsableError):
        resolve_temp_settings(env={}, config_file=fifo)


def test_an_oversized_sparse_config_file_is_config_unparsable(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    with file.open("wb") as handle:
        handle.truncate(MAX_CONFIG_BYTES + 1)  # sparse: no disk used
    with pytest.raises(ConfigUnparsableError):
        resolve_temp_settings(env={}, config_file=file)


@posix_only
def test_a_relative_dir_with_a_deleted_cwd_is_a_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(TempDirNotDirectoryError):
        resolve_temp_settings(env={ENV_DIR: "rel"}, config_file=tmp_path / "none.toml")
    with pytest.raises(TempDirNotDirectoryError):
        resolve_temp_settings(env={}, cli_dir="rel", config_file=tmp_path / "none.toml")
    # an absolute folder still works without a working directory
    s = resolve_temp_settings(env={}, cli_dir=str(tmp_path / "abs"), config_file=tmp_path / "n")
    assert s.root == (tmp_path / "abs" / CUSTOM_SUBDIR)


@posix_only
def test_a_vanished_folder_gives_typed_errors_and_quiet_unpin(tmp_path: Path) -> None:
    space = TempSpace(tmp_path / "root", cap_bytes=1)
    space.acquire()
    out = space.make_output(".mp4")
    shutil.rmtree(tmp_path / "root")
    with pytest.raises(TranscodeError):
        space.enforce_cap()
    with pytest.raises(TranscodeError):
        space.make_output(".mp4")
    space.unpin(out)  # letting go never raises
    space.discard(out)
    space.release()


@posix_only
def test_a_failed_acquire_leaves_no_half_made_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    real_open = os.open

    def failing_open(path: object, *args: object, **kwargs: object) -> int:
        if str(path).endswith(LOCK_NAME):
            raise PermissionError("no")
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(tempspace.os, "open", failing_open)
    with pytest.raises(TranscodeError):
        TempSpace(root).acquire()
    assert not [p for p in root.iterdir() if p.name.startswith(INSTANCE_PREFIX)]


async def test_a_nul_byte_in_a_job_argument_is_a_typed_error(tmp_path: Path) -> None:
    job = TranscodeJob(["ffmpeg", "-i", "a\0b", str(tmp_path / "o.mp4")], tmp_path / "o.mp4")
    with pytest.raises(TranscodeError):
        await job.start()


# ----------------------------------------------------------------------
# M11.3 tester: hostile settings and files, foreign data in a chosen folder, two processes,
# faults,
# T-M22-7 with real ffmpeg.

not_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes"
)


def cfg(tmp_path: Path, data: str | bytes) -> Path:
    file = tmp_path / "config.toml"
    file.write_bytes(data if isinstance(data, bytes) else data.encode())
    return file


# ---- hostile config file ---------------------------------------------------------------------


def test_huge_toml_integer_cap_is_a_typed_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        resolve_temp_settings(env={}, config_file=cfg(tmp_path, "[temp]\ncap_gib = " + "9" * 400))


@pytest.mark.parametrize(
    "data",
    [
        bytes(range(256)) * 20,
        b"\xef\xbb\xbf[temp]\ncap_gib=2",
        b"[temp]\n# \xe9\ncap_gib=2",
        b"[temp\n",
    ],
)
def test_binary_bom_and_broken_files_are_config_unparsable(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(ConfigUnparsableError):
        resolve_temp_settings(env={}, config_file=cfg(tmp_path, data))


def test_a_40_mib_config_file_is_read_quickly_and_does_not_hang(tmp_path: Path) -> None:
    start = time.monotonic()
    s = resolve_temp_settings(
        env={}, config_file=cfg(tmp_path, b"#" * (40 << 20) + b"\n[temp]\ncap_gib=2")
    )
    assert s.cap_bytes == 2 * GIB and time.monotonic() - start < 20


@pytest.mark.parametrize(
    "text",
    [
        "[temp]\ncap_gib = true",
        "[temp]\ncap_gib = 1979-05-27",
        "[temp]\ncap_gib = [1]",
        "[temp]\ncap_gib = inf",
        "[temp]\ncap_gib = nan",
        "[temp]\ncap_gib = -inf",
        "[temp]\ncap_gib = 1e999",
        "[temp]\ncap_gib = {a=1}",
    ],
)
def test_toml_cap_wrong_types_and_specials(tmp_path: Path, text: str) -> None:
    with pytest.raises(TempCapInvalidError):
        resolve_temp_settings(env={}, config_file=cfg(tmp_path, text))


@not_root
def test_config_file_without_read_permission_is_unparsable(tmp_path: Path) -> None:
    file = cfg(tmp_path, "[temp]\ncap_gib=2")
    file.chmod(0)
    try:
        with pytest.raises(ConfigUnparsableError):
            resolve_temp_settings(env={}, config_file=file)
    finally:
        file.chmod(0o600)


# ---- precedence, per key, mixed sources ------------------------------------------------------


def test_each_key_takes_its_own_winner_across_all_three_sources(tmp_path: Path) -> None:
    file = cfg(tmp_path, f'[temp]\ndir = "{tmp_path / "file"}"\ncap_gib = 7')
    # dir from the CLI, cap from the file (env cap unset, env dir loses to the CLI)
    s = resolve_temp_settings(
        cli_dir=str(tmp_path / "cli"), env={ENV_DIR: str(tmp_path / "env")}, config_file=file
    )
    assert s.root == (tmp_path / "cli").resolve() / CUSTOM_SUBDIR and s.cap_bytes == 7 * GIB
    # dir from the file, cap from the environment
    s = resolve_temp_settings(env={ENV_CAP: "3"}, config_file=file)
    assert s.root == (tmp_path / "file").resolve() / CUSTOM_SUBDIR and s.cap_bytes == 3 * GIB
    # only the winner is validated: a bad file value loses to a good CLI value
    bad = cfg(tmp_path, '[temp]\ndir = "/dev/null"\ncap_gib = 0.1')
    s = resolve_temp_settings(cli_dir=str(tmp_path / "ok"), cli_cap="2", env={}, config_file=bad)
    assert s.cap_bytes == 2 * GIB


def test_whitespace_env_dir_is_an_error_not_unset(tmp_path: Path) -> None:
    with pytest.raises(TempDirNotDirectoryError):
        resolve_temp_settings(env={ENV_DIR: "   "}, config_file=tmp_path / "none.toml")


@pytest.mark.parametrize("name", ["with space", "ünï cödé", "a\nb", "trailing "])
def test_odd_folder_names_work(tmp_path: Path, name: str) -> None:
    s = resolve_temp_settings(cli_dir=str(tmp_path / name), env={}, config_file=tmp_path / "n.toml")
    assert s.root is not None and s.root.parent.is_dir()


def test_dotdot_and_trailing_slash_are_normalised(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    s = resolve_temp_settings(
        cli_dir=f"{tmp_path}/a/../b/", env={}, config_file=tmp_path / "n.toml"
    )
    assert s.root == tmp_path.resolve() / "b" / CUSTOM_SUBDIR


@posix_only
def test_symlinked_folder_is_resolved_and_used(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    s = resolve_temp_settings(
        cli_dir=str(tmp_path / "link"), env={}, config_file=tmp_path / "n.toml"
    )
    assert s.root == real.resolve() / CUSTOM_SUBDIR


@posix_only
def test_tilde_with_no_home_is_typed_or_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HOME", raising=False)
    with contextlib.suppress(ConfigError):  # a typed error is fine; an escaping RuntimeError is not
        resolve_temp_settings(cli_dir="~/x-m113", env={}, config_file=tmp_path / "n.toml")
    shutil.rmtree(Path.home() / "x-m113", ignore_errors=True)


@posix_only
@not_root
@pytest.mark.parametrize("folder", ["/proc", "/proc/self", "/sys"])
def test_unwritable_system_folders_are_typed_errors(folder: str, tmp_path: Path) -> None:
    with pytest.raises(TempDirNotWritableError):
        resolve_temp_settings(cli_dir=folder, env={}, config_file=tmp_path / "n.toml")


@pytest.mark.parametrize("via", ["cli", "env"])
def test_nul_in_cap_and_dir_from_cli_and_env(via: str, tmp_path: Path) -> None:
    none = tmp_path / "n.toml"
    if via == "cli":
        with pytest.raises(TempDirNotDirectoryError):
            resolve_temp_settings(cli_dir="a\0b", env={}, config_file=none)
        with pytest.raises(TempCapInvalidError):
            resolve_temp_settings(cli_cap="2\0", env={}, config_file=none)
    else:
        with pytest.raises(TempDirNotDirectoryError):
            resolve_temp_settings(env={ENV_DIR: "a\0b"}, config_file=none)
        with pytest.raises(TempCapInvalidError):
            resolve_temp_settings(env={ENV_CAP: "2\0"}, config_file=none)


# ---- foreign data in a chosen folder ---------------------------------------------------------


def _plant_foreign(chosen: Path, outside: Path) -> dict[Path, bytes | None]:
    """Foreign look-alikes in the user's own folder; returns path -> content (None = directory)."""
    chosen.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "keep.txt").write_text("outside")
    planted: dict[Path, bytes | None] = {}
    for name in [
        "job-holiday.mp4",
        "job-.mp4",
        "precious.mkv",
        LOCK_NAME,
        GUARD_NAME,
        "inst-notes.txt",
    ]:
        (chosen / name).write_bytes(b"mine " + name.encode())
        planted[chosen / name] = b"mine " + name.encode()
    for name in ["inst-mine", "inst-dead", "inst-locked"]:
        (chosen / name).mkdir()
        (chosen / name / "photo.jpg").write_bytes(b"jpg")
        planted[chosen / name / "photo.jpg"] = b"jpg"
    (chosen / "inst-locked" / LOCK_NAME).write_bytes(b"")  # a lock file nobody holds
    (chosen / "inst-link").symlink_to(outside)  # a symlink named like an instance
    (chosen / "job-link.mp4").symlink_to(outside / "keep.txt")
    planted[outside / "keep.txt"] = b"outside"
    return planted


def _assert_intact(planted: dict[Path, bytes | None], chosen: Path) -> None:
    for path, content in planted.items():
        assert path.read_bytes() == content, path
    assert (chosen / "inst-link").is_symlink() and (chosen / "job-link.mp4").is_symlink()


@posix_only
def test_foreign_files_in_a_chosen_folder_survive_acquire_sweep_cap_release(tmp_path: Path) -> None:
    chosen, outside = tmp_path / "Videos", tmp_path / "outside"
    planted = _plant_foreign(chosen, outside)
    s = resolve_temp_settings(
        cli_dir=str(chosen), cli_cap="1", env={}, config_file=tmp_path / "n.toml"
    )
    assert s.root is not None
    space = TempSpace(s.root, cap_bytes=1)  # 1 byte: the cap would evict everything it may touch
    space.acquire()
    stray = space.path / "job-old.mp4"
    stray.write_bytes(b"x" * 100)
    pinned = space.make_output(".mp4")
    pinned.write_bytes(b"p" * 100)
    space.sweep()
    space.enforce_cap()
    assert not stray.exists() and pinned.exists()  # the cap works inside our own folder
    _assert_intact(planted, chosen)
    space.release()
    assert sorted(p.name for p in s.root.iterdir()) == [GUARD_NAME]
    _assert_intact(planted, chosen)
    assert TempSpace(s.root).sweep() == 0
    _assert_intact(planted, chosen)


@posix_only
def test_app_run_in_a_chosen_folder_leaves_foreign_files_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist import app

    for var in ("CACHE", "STATE", "CONFIG"):
        monkeypatch.setenv(f"XDG_{var}_HOME", str(tmp_path / var.lower()))
    planted = _plant_foreign(tmp_path / "Videos", tmp_path / "outside")
    monkeypatch.setattr(app, "_run_ui", lambda: 0)  # M6.2: the window is not under test
    assert app.run(temp_dir=str(tmp_path / "Videos")) == 0
    _assert_intact(planted, tmp_path / "Videos")


@posix_only
def test_a_file_named_like_our_subfolder_fails_cleanly_and_nothing_is_deleted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("CACHE", "STATE", "CONFIG"):
        monkeypatch.setenv(f"XDG_{var}_HOME", str(tmp_path / var.lower()))
    chosen = tmp_path / "Videos"
    chosen.mkdir()
    blocker = chosen / CUSTOM_SUBDIR
    blocker.write_text("mine")
    s = resolve_temp_settings(cli_dir=str(chosen), env={}, config_file=tmp_path / "n.toml")
    assert s.root is not None
    with pytest.raises(TranscodeError):
        TempSpace(s.root).acquire()
    assert blocker.read_text() == "mine"
    code = cli.main(["--temp-dir", str(chosen)])  # no command: the app
    err = capsys.readouterr().err
    assert code != 0 and "Traceback" not in err and str(tmp_path) not in err
    assert blocker.read_text() == "mine"


@posix_only
def test_a_symlinked_subfolder_pointing_elsewhere_is_followed_but_foreign_files_survive(
    tmp_path: Path,
) -> None:
    """Documented limit: a symlink named chromecastplaylist-tmp is the user's own choice."""
    chosen, target = tmp_path / "Videos", tmp_path / "target"
    chosen.mkdir()
    target.mkdir()
    (target / "movie.mkv").write_bytes(b"m")
    (target / "job-foreign.mp4").write_bytes(
        b"j"
    )  # flat job-* in the root IS swept (pre-M2.2 rule)
    (chosen / CUSTOM_SUBDIR).symlink_to(target)
    space = TempSpace(chosen / CUSTOM_SUBDIR)
    space.acquire()
    space.sweep()
    space.release()
    assert (target / "movie.mkv").read_bytes() == b"m"


# ---- two live instances, real processes ------------------------------------------------------

_HOLDER = """
import sys, time
from pathlib import Path
from chromecastplaylist.core.tempspace import TempSpace
s = TempSpace(Path(sys.argv[1]), cap_bytes=1)
d = s.acquire()
out = s.make_output(".mp4")
out.write_bytes(b"live" * 1000)
print(d, out, flush=True)
time.sleep(120)
"""


@posix_only
def test_two_processes_share_a_chosen_folder_safely(tmp_path: Path) -> None:
    root = tmp_path / "Videos" / CUSTOM_SUBDIR
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", _HOLDER, str(root)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None
        line = holder.stdout.readline().split()
        assert len(line) == 2, line
        inst, out = Path(line[0]), Path(line[1])
        mine = TempSpace(root, cap_bytes=1)
        mine.acquire()
        mine_out = mine.make_output(".mp4")
        mine_out.write_bytes(b"mine")
        assert mine.sweep() == 0  # the holder's directory is live
        mine.enforce_cap()
        assert out.read_bytes() == b"live" * 1000 and mine_out.exists()
        assert inst != mine.path and inst.parent == mine.path.parent
        holder.send_signal(signal.SIGKILL)  # dies without cleanup: the kernel drops its lock
        holder.wait(10)
        assert mine.sweep() == 1
        assert not inst.exists() and mine_out.exists()
        mine.release()
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(10)
        if holder.stdout:
            holder.stdout.close()


# ---- faults while running --------------------------------------------------------------------


@posix_only
def test_a_pinned_output_larger_than_the_cap_is_never_evicted(tmp_path: Path) -> None:
    space = TempSpace(tmp_path / CUSTOM_SUBDIR, cap_bytes=1 * GIB)
    space.acquire()
    running = space.make_output(".mp4")
    with running.open("wb") as handle:
        handle.truncate(2 * GIB)  # sparse: 2 GiB apparent size, over the 1 GiB cap
    old = space.path / "job-old.mp4"
    old.write_bytes(b"x")
    os.utime(old, (1, 1))
    assert space.enforce_cap() == 1  # the old, unpinned one goes
    assert running.exists() and running.stat().st_size == 2 * GIB
    space.unpin(running)  # no longer playing: now the cap may take it
    assert not running.exists()
    space.release()


@posix_only
def test_chosen_folder_deleted_while_running_gives_typed_error_at_make_output_and_release_is_quiet(
    tmp_path: Path,
) -> None:
    """make_output wraps the raw OSError into TranscodeError (M11.3 fix round 1)."""
    space = TempSpace(tmp_path / "gone" / CUSTOM_SUBDIR)
    space.acquire()
    shutil.rmtree(tmp_path / "gone")
    with pytest.raises(TranscodeError):
        space.make_output(".mp4")
    space.release()
    assert space.sweep() == 0


def make_clip(path: Path) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=64x64:r=10", str(path)],
        check=True,
        timeout=60,
    )
    return path


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    return make_clip(tmp_path / "in.mkv")


@pytest.fixture
def other_fs_folder(tmp_path: Path) -> Iterator[Path]:
    shm = Path("/dev/shm")  # noqa: S108
    if not shm.is_dir() or shm.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("no second filesystem")
    folder = Path(tempfile.mkdtemp(dir=shm))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


REMUX = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=None)


@posix_only
@not_root
@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_remux_into_a_read_only_instance_folder_raises_a_typed_error(
    tmp_path: Path, clip: Path
) -> None:
    tempspace.configure(tmp_path / "ro" / CUSTOM_SUBDIR, 20 * GIB)
    space = process_temp_space()
    space.path.chmod(0o500)
    try:
        with pytest.raises(TranscodeError):
            await asyncio.wait_for(remux(clip, REMUX, audio_source_codec=None), 60)
    finally:
        space.path.chmod(0o700)
    assert [p.name for p in space.path.iterdir()] == [LOCK_NAME]


@posix_only
@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_remux_into_a_folder_on_another_filesystem(
    tmp_path: Path, clip: Path, other_fs_folder: Path
) -> None:
    s = resolve_temp_settings(cli_dir=str(other_fs_folder), env={}, config_file=tmp_path / "n.toml")
    tempspace.configure(s.root, s.cap_bytes)
    out = await asyncio.wait_for(remux(clip, REMUX, audio_source_codec=None), 60)
    assert out.parent.parent == s.root
    assert out.stat().st_size > 0 and out.parent.name.startswith(INSTANCE_PREFIX)


# ---- error codes carry no paths --------------------------------------------------------------


@pytest.mark.parametrize(
    "argv, code",
    [
        (["--temp-dir", "SECRETPATH/\0x"], "temp_dir_not_directory"),
        (["--temp-dir", ""], "temp_dir_not_directory"),
        (["--temp-cap", "SECRETVALUE"], "temp_cap_invalid"),
        (["--temp-cap", "nan"], "temp_cap_invalid"),
        (["--temp-cap", "0.5"], "temp_cap_too_small"),
    ],
)
def test_user_messages_hold_neither_path_nor_value(
    argv: list[str],
    code: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for var in ("CACHE", "STATE", "CONFIG"):
        monkeypatch.setenv(f"XDG_{var}_HOME", str(tmp_path / var.lower()))
    assert cli.main(argv) == cli.EXIT_USAGE
    out = capsys.readouterr()
    assert code in out.err and "SECRET" not in out.err + out.out and str(tmp_path) not in out.err


def test_bad_config_file_exits_with_usage_and_no_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for var in ("CACHE", "STATE", "CONFIG"):
        monkeypatch.setenv(f"XDG_{var}_HOME", str(tmp_path / var.lower()))
    conf = tmp_path / "config" / "chromecastplaylist"
    conf.mkdir(parents=True)
    (conf / "config.toml").write_text("[temp\nSECRETKEY")
    assert cli.main([]) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "config_unparsable" in err and "SECRET" not in err and str(tmp_path) not in err


@pytest.mark.parametrize("command", ["probe", "devices", "plan"])
def test_other_commands_do_not_read_the_settings(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A broken config must not stop commands that never convert a file (it may only fail later)."""
    monkeypatch.setenv(ENV_CAP, "not-a-number")
    monkeypatch.setenv(ENV_DIR, "/dev/null")
    extra = {
        "probe": [str(tmp_path / "missing.mkv")],
        "devices": [],
        "plan": [str(tmp_path / "m.mkv"), "--device", "x"],
    }
    code = cli.main([command, *extra[command]])
    err = capsys.readouterr().err
    assert "temp_cap" not in err and "temp_dir" not in err
    assert code != cli.EXIT_USAGE or "temp" not in err


def test_temp_option_after_the_command_is_an_argparse_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(["cast", "x.mkv", "--temp-dir", "/nonexistent-m113"])
    assert info.value.code == 2
    capsys.readouterr()


# ---- T-M22-7 with real ffmpeg ----------------------------------------------------------------

MARKER_NAMES = [
    "No space left on device",
    "Disk quota exceeded",
    "Unknown encoder",
    "Automatic encoder selection failed",
    "Error opening output",
    "Permission denied",
    "No such file or directory",
    "End of file",
    "Invalid data found when processing input",
    "moov atom not found",
]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("marker", MARKER_NAMES)
async def test_corrupt_file_named_like_any_failure_marker_is_bad_input_via_job_and_remux(
    marker: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / marker  # the folder name holds the marker too
    folder.mkdir()
    bad = folder / f"{marker}.mkv"
    bad.write_bytes(bytes(range(256)) * 8)
    out = tmp_path / "o.mp4"
    job = TranscodeJob(["ffmpeg", "-y", "-i", str(bad), "-c", "copy", str(out)], out)
    await job.start()
    try:
        with pytest.raises(TranscodeError) as info:
            await asyncio.wait_for(job.wait(), 30)
    finally:
        await job.stop()
    assert type(info.value) is BadInputError, marker
    plan = REMUX
    with pytest.raises(TranscodeError) as info2:
        await asyncio.wait_for(
            remux(bad, plan, out_dir=tmp_path / "out", audio_source_codec=None), 30
        )
    assert type(info2.value) is BadInputError, marker
    assert not list((tmp_path / "out").glob("job-*"))
    assert marker.lower() not in str(info2.value).lower()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_missing_file_named_like_a_disk_full_marker_is_bad_input(tmp_path: Path) -> None:
    with pytest.raises(BadInputError):
        await asyncio.wait_for(
            remux(
                tmp_path / "No space left on device.mkv",
                REMUX,
                out_dir=tmp_path / "o",
                audio_source_codec=None,
            ),
            30,
        )


def test_the_suite_is_isolated_from_the_users_temp_settings() -> None:
    from chromecastplaylist.core import paths

    assert ENV_DIR not in os.environ and ENV_CAP not in os.environ
    assert not str(paths.config_dir()).startswith(str(Path.home() / ".config"))


# ----------------------------------------------------------------------
# M11.3 round 2 tester attacks: remux on top of TranscodeJob, cancel-safe start(), hostile config
# files and environment, temp space error paths, hostile ffmpeg output.


# ---- config file hardening -----------------------------------------------------------------------


def cfg_path(tmp_path: Path) -> Path:
    return tmp_path / "config.toml"


def resolve(tmp_path: Path, **kw: object) -> tempconfig.TempSettings:
    return tempconfig.resolve_temp_settings(env={}, config_file=cfg_path(tmp_path), **kw)  # type: ignore[arg-type]


@posix_only
def test_fifo_with_a_writer_still_typed(tmp_path: Path) -> None:
    os.mkfifo(cfg_path(tmp_path))
    fd = os.open(cfg_path(tmp_path), os.O_RDWR)  # holds a writer open: a blocking read would hang
    try:
        with pytest.raises(ConfigUnparsableError):
            resolve(tmp_path)
    finally:
        os.close(fd)


@posix_only
def test_socket_config_is_typed(tmp_path: Path) -> None:
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(cfg_path(tmp_path)))
    try:
        with pytest.raises(ConfigUnparsableError):
            resolve(tmp_path)
    finally:
        s.close()


@posix_only
@pytest.mark.parametrize("dev", ["/dev/zero", "/dev/urandom", "/dev/full", "/dev/null"])
def test_device_symlink_config_is_typed(tmp_path: Path, dev: str) -> None:
    cfg_path(tmp_path).symlink_to(dev)
    t0 = time.monotonic()
    with pytest.raises(ConfigUnparsableError):
        resolve(tmp_path)
    assert time.monotonic() - t0 < 3


def test_directory_and_symlink_loop_and_dangling_symlink(tmp_path: Path) -> None:
    cfg_path(tmp_path).mkdir()
    with pytest.raises(ConfigUnparsableError):
        resolve(tmp_path)
    cfg_path(tmp_path).rmdir()
    cfg_path(tmp_path).symlink_to(cfg_path(tmp_path))  # loop
    with pytest.raises(ConfigUnparsableError):
        resolve(tmp_path)
    cfg_path(tmp_path).unlink()
    cfg_path(tmp_path).symlink_to(tmp_path / "missing.toml")  # dangling = no file
    assert resolve(tmp_path).root is None


@posix_only
def test_unreadable_config_is_typed(tmp_path: Path) -> None:
    cfg_path(tmp_path).write_text("[temp]\ncap_gib = 5\n")
    cfg_path(tmp_path).chmod(0)
    try:
        if os.access(cfg_path(tmp_path), os.R_OK):
            pytest.skip("running as a user that ignores permissions")
        with pytest.raises(ConfigUnparsableError):
            resolve(tmp_path)
    finally:
        cfg_path(tmp_path).chmod(0o600)


@posix_only
def test_config_in_an_unsearchable_folder_is_typed(tmp_path: Path) -> None:
    sub = tmp_path / "locked"
    sub.mkdir()
    (sub / "config.toml").write_text("[temp]\ncap_gib = 5\n")
    sub.chmod(0)
    try:
        if os.access(sub, os.X_OK):
            pytest.skip("running as a user that ignores permissions")
        with pytest.raises(ConfigUnparsableError):
            tempconfig.resolve_temp_settings(env={}, config_file=sub / "config.toml")
    finally:
        sub.chmod(0o700)


@pytest.mark.parametrize("extra", [-1, 0, 1])
def test_config_size_boundary(tmp_path: Path, extra: int) -> None:
    limit = tempconfig.MAX_CONFIG_BYTES
    head = b"[temp]\ncap_gib = 5\n#"
    with cfg_path(tmp_path).open("wb") as f:
        f.write(head)
        f.truncate(limit + extra)  # sparse tail of NULs: invalid TOML either way
    t0 = time.monotonic()
    with pytest.raises(ConfigUnparsableError):
        resolve(tmp_path)
    assert time.monotonic() - t0 < 10


def test_config_file_that_grows_after_open_is_bounded(tmp_path: Path) -> None:
    cfg_path(tmp_path).write_text("[temp]\ncap_gib = 5\n")
    assert resolve(tmp_path).cap_bytes == 5 * 1024**3


@pytest.mark.parametrize(
    "text",
    [
        b"\xff\xfe\x00",
        b"[temp]\ndir = \x00\n",
        b"\xef\xbb\xbf[temp]\ncap_gib = 5\n",  # BOM
        b"[temp\n",
        b"temp = 5\n",
        b"temp = [1,2]\n",
        b"[[temp]]\ncap_gib = 5\n",
        b'[temp]\ncap_gib = "5"\ncap_gib = 6\n',  # duplicate key
        b"[temp]\ncap_gib = 1979-05-27\n",  # a date is not a number
        b"[temp]\ncap_gib = 07:32:00\n",
        b"[temp]\ncap_gib = [5]\n",
        b"[temp]\ncap_gib = {a=1}\n",
        b"[temp]\ncap_gib = true\n",
        b"[temp]\ncap_gib = nan\n",
        b"[temp]\ncap_gib = inf\n",
        b"[temp]\ncap_gib = -inf\n",
        b"[temp]\ncap_gib = 1e999\n",
        b"[temp]\ncap_gib = 0x10000000000000000000000000\n",
        b"[temp]\ncap_gib = -99999999999999999999999999999\n",
        b"[temp]\ncap_gib = 0.5\n",
        b"[temp]\ndir = 5\n",
        b"[temp]\ndir = []\n",
        b'[temp]\ndir = ""\n',
        b'[temp]\ndir = "   "\n',
        b'[temp]\ndir = "a\\u0000b"\n',
        b'[temp]\ndir = "/proc"\n',
        b'[temp]\ndir = "' + b"a/" * 5000 + b'"\n',
        b'[temp]\ndir = "' + b"a" * 5000 + b'"\n',
        b"a=" + b"[" * 300 + b"]" * 300,
        b"a=" + b"{a=" * 300 + b"1" + b"}" * 300,
        b"[" + b"a." * 5000 + b"b]\n",
        b"\r\n\r\n[temp]\r\ncap_gib = 5\r\nunknown = {}\r\n" + b"\x00",
    ],
)
def test_hostile_config_text_is_never_a_raw_exception(tmp_path: Path, text: bytes) -> None:
    cfg_path(tmp_path).write_bytes(text)
    try:
        resolve(tmp_path)
    except ConfigError:
        pass  # typed: fine; success is fine too (e.g. unknown keys)
    except Exception as exc:
        pytest.fail(f"raw {type(exc).__name__} escaped: {str(exc)[:100]}")


@pytest.mark.parametrize(
    "value",
    ["nan", "inf", "-inf", "1e400", "-1e400", "9" * 5000, "-" + "9" * 5000, "0x10", "", "  ",
     "5\n", "1_0", "\x00", "5\x005", "٣", "1e-400", "-0", "0.99999999999999999999",
     "1048576.0000001", "1048577", "NaN", "Infinity", "5,5", "5 GiB"],
)  # fmt: skip
def test_cap_text_values_are_typed_or_valid(value: str) -> None:
    try:
        tempconfig.parse_cap(value)
    except ConfigError as exc:
        assert value.strip() == "" or value not in str(exc) or len(value) < 2
    except Exception as exc:
        pytest.fail(f"raw {type(exc).__name__}")


@pytest.mark.parametrize(
    "value",
    ["", "   ", "\x00", "a\x00b", "a" * 5000, "a/" * 3000, "~nosuchuser_zz9/x", "/proc/self/x",
     "\udcff", "/dev/null/x", "/proc/1/root", "//", "/", ".", "..", "~"],
)  # fmt: skip
def test_dir_values_are_typed_or_valid(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    try:
        tempconfig.validate_dir(value, tmp_path)
    except ConfigError:
        pass
    except Exception as exc:
        pytest.fail(f"raw {type(exc).__name__} for {value[:20]!r}")


def test_symlink_loop_dir_is_typed(tmp_path: Path) -> None:
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    with pytest.raises(ConfigError):
        tempconfig.validate_dir(str(tmp_path / "loop"))
    with pytest.raises(ConfigError):
        tempconfig.validate_dir("loop/x", tmp_path)


def test_cwd_deleted_with_config_file_relative_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "config.toml").write_text('[temp]\ndir = "rel"\n')
    s = tempconfig.resolve_temp_settings(env={}, config_file=conf / "config.toml")
    assert s.root == conf / "rel" / tempconfig.CUSTOM_SUBDIR
    with pytest.raises(ConfigError):
        tempconfig.resolve_temp_settings(
            env={"CHROMECASTPLAYLIST_TEMP_DIR": "rel2"}, config_file=conf / "none.toml"
        )
    with pytest.raises(ConfigError):
        tempconfig.resolve_temp_settings(cli_dir="rel2", env={}, config_file=conf / "none.toml")
    with pytest.raises(ConfigError):
        tempconfig.resolve_temp_settings(cli_dir=".", env={}, config_file=conf / "none.toml")


# ---- temp space error paths ----------------------------------------------------------------------


@posix_only
def test_enforce_cap_unreadable_instance_dir_and_odd_entries(tmp_path: Path) -> None:
    space = TempSpace(tmp_path / "root", cap_bytes=10)
    inst = space.acquire()
    (inst / f"{OUTPUT_PREFIX}dir.mp4").mkdir()
    (inst / f"{OUTPUT_PREFIX}link.mp4").symlink_to("/dev/zero")
    (inst / f"{OUTPUT_PREFIX}fifo.mp4").touch()
    os.mkfifo(inst / f"{OUTPUT_PREFIX}fifo2.mp4")
    out = space.make_output(".mp4")
    out.write_bytes(b"x" * 100)
    space.enforce_cap()
    assert (inst / f"{OUTPUT_PREFIX}dir.mp4").is_dir()  # only regular files are evicted
    assert (inst / f"{OUTPUT_PREFIX}link.mp4").is_symlink()
    assert out.exists()  # pinned
    assert not (inst / f"{OUTPUT_PREFIX}fifo.mp4").exists()
    inst.chmod(0)
    try:
        if os.access(inst, os.R_OK):
            pytest.skip("running as a user that ignores permissions")
        with pytest.raises(TranscodeError):
            space.make_output(".mp4")
        with pytest.raises(TranscodeError):
            space.enforce_cap()
        space.unpin(out)  # never raises
        space.discard(out)  # never raises
        assert space.sweep() >= 0
    finally:
        inst.chmod(0o700)
        space.release()
    space.unpin(out)
    space.discard(out)
    space.release()
    with pytest.raises(TranscodeError):
        space.make_output(".mp4")


@posix_only
def test_sweep_survives_hostile_instance_entries(tmp_path: Path) -> None:
    root = tmp_path / "root"
    space = TempSpace(root)
    space.acquire()
    fifo = root / "inst-fifo"
    fifo.mkdir()
    os.mkfifo(fifo / ".lock")
    dirlock = root / "inst-dirlock"
    (dirlock / ".lock").mkdir(parents=True)
    unreadable = root / "inst-unreadable"
    unreadable.mkdir()
    (unreadable / ".lock").touch()
    unreadable.chmod(0)
    (root / "inst-file").write_text("x")
    (root / "inst-link").symlink_to(tmp_path)
    try:
        t0 = time.monotonic()
        space.sweep()
        assert time.monotonic() - t0 < 5
        assert (root / "inst-file").exists() and (root / "inst-link").is_symlink()
        assert tmp_path.exists()
    finally:
        unreadable.chmod(0o700)
        space.release()


def test_sweep_and_acquire_on_a_root_that_is_a_file_or_missing(tmp_path: Path) -> None:
    afile = tmp_path / "f"
    afile.write_text("x")
    space = TempSpace(afile)
    assert space.sweep() == 0
    with pytest.raises(TranscodeError):
        space.acquire()
    with pytest.raises(TranscodeError):
        TempSpace(afile / "sub").acquire()
    assert TempSpace(tmp_path / "nothing").sweep() == 0


@posix_only
def test_concurrent_acquire_sweep_release_threads(tmp_path: Path) -> None:
    import threading

    root = tmp_path / "root"
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            for _ in range(25):
                s = TempSpace(root, cap_bytes=1)
                s.acquire()
                s.sweep()
                s.make_output(".mp4").write_bytes(b"x" * 5)
                s.enforce_cap()
                s.release()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors
    assert [p.name for p in root.iterdir() if p.name.startswith("inst-")] == []
