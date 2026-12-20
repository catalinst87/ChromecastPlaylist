"""M1.2.5: finding ffmpeg/ffprobe and refusing missing, broken or old installs."""

import asyncio
import contextlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from chromecastplaylist.core import ffmpeg as ffmpeg_module
from chromecastplaylist.core.errors import (
    FfmpegError,
    FfmpegNotFoundError,
    FfmpegPathMissingError,
    FfmpegTooOldError,
    FfmpegUnusableError,
)
from chromecastplaylist.core.ffmpeg import (
    MIN_FFMPEG_VERSION,
    find_configured_tools,
    find_configured_tools_async,
    find_tools,
    find_tools_async,
    parse_version,
)

posix_fakes = pytest.mark.skipif(os.name != "posix", reason="fake tools are shell-free scripts")


def fake_tool(
    directory: Path, name: str, stdout: str, *, exit_code: int = 0, sleep: float = 0
) -> str:
    script = directory / name
    script.write_text(
        f"#!{sys.executable}\nimport sys, time\ntime.sleep({sleep})\n"
        f"sys.stdout.write({stdout!r})\nsys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def banner(tool: str, version: str) -> str:
    return (
        f"{tool} version {version} Copyright (c) 2000-2023 the FFmpeg developers\nbuilt with gcc\n"
    )


@posix_fakes
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright", ("6.1.1-3ubuntu5", (6, 1))),
        ("ffmpeg version 7.0 Copyright", ("7.0", (7, 0))),
        ("ffmpeg version n7.1.2 Copyright", ("n7.1.2", (7, 1))),
        ("ffmpeg version 4.4.2-0ubuntu0.22.04.1 Copyright", ("4.4.2-0ubuntu0.22.04.1", (4, 4))),
        ("ffmpeg version 5.1.6-0+deb12u1 Copyright", ("5.1.6-0+deb12u1", (5, 1))),
        ("ffprobe version 3.4.8 Copyright", ("3.4.8", (3, 4))),
        ("ffmpeg version 10.2 Copyright", ("10.2", (10, 2))),
        ("ffmpeg version N-113456-gabcdef123 Copyright", ("N-113456-gabcdef123", None)),
        (
            "ffmpeg version 2023-11-13-git-abc-essentials_build Copyright",
            ("2023-11-13-git-abc-essentials_build", None),
        ),
        ("ffmpeg version 2023.11 Copyright", ("2023.11", None)),
        ("ffmpeg version git-2020-05-01-abc Copyright", ("git-2020-05-01-abc", None)),
        ("some banner\nffmpeg version 6.0 Copyright\n", ("6.0", (6, 0))),
    ],
)
def test_parse_version(text: str, expected: tuple[str, tuple[int, int] | None]) -> None:
    assert parse_version(text) == expected


@posix_fakes
@pytest.mark.parametrize(
    "text",
    [
        "",
        "hello",
        "ffmpeg",
        "ffmpeg version",
        "version 6.1",
        "mplayer version 1.5",
        "\x00\xff",
        "ffmpeg version ",
    ],
)
def test_parse_version_rejects_other_programs(text: str) -> None:
    assert parse_version(text) is None


@posix_fakes
def test_parse_version_handles_huge_output() -> None:
    assert parse_version("x" * 10_000_000 + "\nffmpeg version 6.0") is None  # beyond the cap
    assert parse_version("ffmpeg version 6.0\n" + "x" * 10_000_000) == ("6.0", (6, 0))


@posix_fakes
def test_finds_the_tools_on_this_machine_or_skips() -> None:
    try:
        tools = find_tools()
    except FfmpegError as error:  # pragma: no cover - depends on the machine
        pytest.skip(str(error))
    assert Path(tools.ffmpeg).is_absolute() and Path(tools.ffprobe).is_absolute()
    assert tools.version


@posix_fakes
def test_good_tools(tmp_path: Path) -> None:
    ffmpeg = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "6.1.1-3ubuntu5"))
    ffprobe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "6.1.1-3ubuntu5"))
    tools = find_tools(ffmpeg, ffprobe)
    assert tools.ffmpeg == ffmpeg and tools.ffprobe == ffprobe
    assert tools.release == (6, 1) and tools.version == "6.1.1-3ubuntu5"
    assert tools.version_known


@posix_fakes
def test_minimum_version_is_accepted_and_one_below_is_not(tmp_path: Path) -> None:
    major, minor = MIN_FFMPEG_VERSION
    ok = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", f"{major}.{minor}.0"))
    probe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", f"{major}.{minor}.0"))
    assert find_tools(ok, probe).release == MIN_FFMPEG_VERSION
    old = fake_tool(tmp_path, "old", banner("ffmpeg", f"{major}.{minor - 1}.9"))
    with pytest.raises(FfmpegTooOldError):
        find_tools(old, probe)


@posix_fakes
def test_old_ffmpeg_message_names_both_versions_and_no_paths(tmp_path: Path) -> None:
    old = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "3.4.8"))
    probe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "6.1"))
    with pytest.raises(FfmpegTooOldError) as caught:
        find_tools(old, probe)
    error = caught.value
    assert error.code == "ffmpeg_too_old" and error.tool == "ffmpeg"
    text = str(error)
    assert "3.4" in text and "4.4" in text and "too old" in text
    assert str(tmp_path) not in text


@posix_fakes
def test_old_ffprobe_alone_is_reported(tmp_path: Path) -> None:
    good = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "6.1"))
    old = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "2.8.1"))
    with pytest.raises(FfmpegTooOldError) as caught:
        find_tools(good, old)
    assert caught.value.tool == "ffprobe"


@posix_fakes
def test_missing_ffmpeg_message_says_what_to_do(tmp_path: Path) -> None:
    with pytest.raises(FfmpegNotFoundError) as caught:
        find_tools(str(tmp_path / "no-such-ffmpeg"), "ffprobe")
    error = caught.value
    assert error.code == "ffmpeg_missing" and error.tool == "ffmpeg"
    assert "not found" in str(error) and "apt install ffmpeg" in str(error)
    assert str(tmp_path) not in str(error)


@posix_fakes
def test_missing_ffprobe_is_reported_as_ffprobe(tmp_path: Path) -> None:
    good = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "6.1"))
    with pytest.raises(FfmpegNotFoundError) as caught:
        find_tools(good, "definitely-not-installed-ffprobe")
    assert caught.value.tool == "ffprobe" and "ffprobe was not found" in str(caught.value)


@posix_fakes
def test_not_on_the_path_at_all(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(FfmpegNotFoundError):
        find_tools()


@posix_fakes
def test_a_different_program_is_unusable(tmp_path: Path) -> None:
    impostor = fake_tool(tmp_path, "ffmpeg", "hello world\n")
    probe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "6.1"))
    with pytest.raises(FfmpegUnusableError) as caught:
        find_tools(impostor, probe)
    assert caught.value.code == "ffmpeg_unusable"
    assert "does not look like ffmpeg" in str(caught.value)


@posix_fakes
def test_failing_program_is_unusable_even_with_a_banner(tmp_path: Path) -> None:
    broken = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "6.1"), exit_code=1)
    probe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "6.1"))
    with pytest.raises(FfmpegUnusableError):
        find_tools(broken, probe)


@posix_fakes
def test_not_executable_file_is_unusable(tmp_path: Path) -> None:
    script = tmp_path / "ffmpeg"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o644)
    probe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "6.1"))
    with pytest.raises((FfmpegUnusableError, FfmpegNotFoundError)):
        find_tools(str(script), probe)


@posix_fakes
def test_a_hanging_tool_is_unusable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("chromecastplaylist.core.ffmpeg.VERSION_TIMEOUT_S", 0.3)
    slow = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "6.1"), sleep=5)
    probe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "6.1"))
    with pytest.raises(FfmpegUnusableError) as caught:
        find_tools(slow, probe)
    assert "did not answer" in str(caught.value)


@posix_fakes
def test_git_builds_without_a_release_number_are_accepted(tmp_path: Path) -> None:
    ffmpeg = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "N-113456-gabcdef"))
    ffprobe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "N-113456-gabcdef"))
    tools = find_tools(ffmpeg, ffprobe)
    assert tools.release is None and not tools.version_known
    assert tools.version == "N-113456-gabcdef"


@posix_fakes
def test_all_errors_share_the_ffmpeg_base_and_have_distinct_codes() -> None:
    codes = {c.code for c in (FfmpegNotFoundError, FfmpegUnusableError, FfmpegTooOldError)}
    assert len(codes) == 3
    for cls in (FfmpegNotFoundError, FfmpegUnusableError, FfmpegTooOldError):
        assert issubclass(cls, FfmpegError)


@posix_fakes
async def test_async_variant(tmp_path: Path) -> None:
    ffmpeg = fake_tool(tmp_path, "ffmpeg", banner("ffmpeg", "6.1"))
    ffprobe = fake_tool(tmp_path, "ffprobe", banner("ffprobe", "6.1"))
    tools = await find_tools_async(ffmpeg, ffprobe)
    assert tools.release == (6, 1)
    with pytest.raises(FfmpegNotFoundError):
        await find_tools_async(str(tmp_path / "nope"), ffprobe)
    assert asyncio.get_running_loop().is_running()


QUIT_DURING_CHECK = """
import signal, sys, threading, time
from chromecastplaylist.core.ffmpeg import find_tools
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # the app's SIGTERM path ends in sys.exit
threading.Thread(target=find_tools, args=(sys.argv[1], "ffprobe"), daemon=True).start()
time.sleep(60)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@posix_fakes
def test_quit_during_a_slow_check_leaves_no_process(tmp_path: Path) -> None:
    """D1 (M6.11): SIGTERM while `-version` hangs kills the check and what it started."""
    pids = tmp_path / "pids"
    slow = tmp_path / "ffmpeg"
    slow.write_text(f"#!/bin/sh\nsleep 300 &\necho $$ $! > {pids}\nwait\n")
    slow.chmod(slow.stat().st_mode | stat.S_IXUSR)
    app = subprocess.Popen([sys.executable, "-c", QUIT_DURING_CHECK, str(slow)])
    try:
        deadline = time.monotonic() + 10
        while not (pids.exists() and pids.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.05)
        tool, child = (int(pid) for pid in pids.read_text().split())
        assert _alive(tool) and _alive(child)
        app.send_signal(signal.SIGTERM)
        assert app.wait(timeout=10) == 0
        deadline = time.monotonic() + 5
        while (_alive(tool) or _alive(child)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(tool) and not _alive(child)
    finally:
        app.kill()
        app.wait()
        if pids.exists() and pids.read_text().strip():
            for pid in pids.read_text().split():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid), signal.SIGKILL)


# ----------------------------------------------------------------------
# M1.2 tester round: independent expectations and attempts to break M1.2.
#
# Expectations here are written from the raw ffprobe JSON and from first principles, not from the
# developer's tables or helpers.

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX scripts / process groups")


# ---------------------------------------------------------------------------------------------
# M1.2.5: ffmpeg detection with odd fake tools
# ---------------------------------------------------------------------------------------------


def _fake(directory: Path, tool: str, shell_body: str) -> None:
    script = directory / tool
    script.write_text("#!/bin/sh\n" + shell_body.replace("TOOL", tool))
    script.chmod(0o755)


def _pair(tmp_path: Path, body: str) -> tuple[str, str]:
    for tool in ("ffmpeg", "ffprobe"):
        _fake(tmp_path, tool, body)
    return str(tmp_path / "ffmpeg"), str(tmp_path / "ffprobe")


@posix_only
@pytest.mark.parametrize(
    ("body", "release"),
    [
        ("echo 'TOOL version 4.4'", (4, 4)),
        ("printf 'TOOL version 6.0\\r\\nbuilt with gcc\\r\\n'", (6, 0)),
        ("echo 'TOOL version 4.4.2-0ubuntu0.22.04.1 Copyright'", (4, 4)),
        ("echo 'TOOL version n6.1.1'", (6, 1)),
        ("echo 'TOOL version 10.1'", (10, 1)),
        ("echo 'TOOL version 7.0-static'", (7, 0)),
        ("echo 'TOOL version N-113456-gabcdef-20231225'", None),
        ("echo 'TOOL version 2023-12-25-git-abcdef-essentials_build'", None),
    ],
)
def test_accepted_banners(tmp_path: Path, body: str, release: tuple[int, int] | None) -> None:
    tools = find_tools(*_pair(tmp_path, body))
    assert tools.release == release
    assert tools.version_known == (release is not None)


@posix_only
@pytest.mark.parametrize(
    "body",
    ["echo 'TOOL version 4.3.9999'", "echo 'TOOL version 3.4.8'", "echo 'TOOL version 4.3'"],
)
def test_old_versions_are_refused_without_leaking_paths(tmp_path: Path, body: str) -> None:
    with pytest.raises(FfmpegTooOldError) as caught:
        find_tools(*_pair(tmp_path, body))
    assert str(tmp_path) not in str(caught.value)
    assert caught.value.code == "ffmpeg_too_old"
    assert "4.4" in str(caught.value)


@posix_only
@pytest.mark.parametrize(
    "body",
    [
        "echo hello",
        "exit 0",
        "echo 'TOOL version 6.0'; exit 1",
        "echo 'TOOL version 6.0' >&2",
        "printf '\\377\\376\\000ffmpeg version 6.0\\n'",
        "echo 'FFMPEG VERSION 6.0'",
    ],
)
def test_unusable_tools_are_refused_without_leaking_paths(tmp_path: Path, body: str) -> None:
    with pytest.raises(FfmpegUnusableError) as caught:
        find_tools(*_pair(tmp_path, body))
    assert str(tmp_path) not in str(caught.value)
    assert caught.value.code == "ffmpeg_unusable"


@posix_only
def test_missing_directory_and_non_executable_are_refused_without_paths(tmp_path: Path) -> None:
    _fake(tmp_path, "ffprobe", "echo 'ffprobe version 6.0'")
    for ffmpeg in (str(tmp_path / "absent"), str(tmp_path)):
        with pytest.raises(FfmpegNotFoundError) as caught:
            find_tools(ffmpeg, str(tmp_path / "ffprobe"))
        assert str(tmp_path) not in str(caught.value)
    _fake(tmp_path, "ffmpeg", "echo 'ffmpeg version 6.0'")
    with pytest.raises(FfmpegNotFoundError) as missing:
        find_tools(str(tmp_path / "ffmpeg"), str(tmp_path / "absent"))
    assert missing.value.tool == "ffprobe"


def test_real_installation_passes() -> None:
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not installed")
    tools = find_tools()
    assert Path(tools.ffmpeg).is_absolute() and Path(tools.ffprobe).is_absolute()
    assert tools.release is not None and tools.release >= (4, 4)


# ----------------------------------------------------------------------
# M1.3.6 to M1.3.8: the three M1.2 follow-ups (tester handoff 032: T-1, O-1, O-2).


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _alive_not_zombie(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers signal 0; read the state
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def _wait_dead(pid: int, seconds: float = 3.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not _alive_not_zombie(pid):
            return True
        time.sleep(0.02)
    return not _alive_not_zombie(pid)


# --- M1.3.8 (O-2) ----------------------------------------------------------------------------

_FORKING_WRAPPER = """
import subprocess, sys, time
child = subprocess.Popen(["sleep", "60"])
open({pidfile!r}, "w").write(str(child.pid))
{tail}
"""


@posix_only
def test_find_tools_timeout_kills_the_whole_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ffmpeg_module, "VERSION_TIMEOUT_S", 0.5)
    pidfile = tmp_path / "child.pid"
    wrapper = _script(
        tmp_path / "ffmpeg", _FORKING_WRAPPER.format(pidfile=str(pidfile), tail="time.sleep(60)")
    )
    start = time.monotonic()
    with pytest.raises(FfmpegUnusableError) as raised:
        find_tools(ffmpeg=wrapper, ffprobe=wrapper)
    assert time.monotonic() - start < 5
    assert raised.value.code == "ffmpeg_unusable"
    assert str(tmp_path) not in str(raised.value)
    pid = int(pidfile.read_text())
    try:
        assert _wait_dead(pid), "the forked child survived the timeout"
    finally:
        if _alive_not_zombie(pid):
            os.kill(pid, signal.SIGKILL)


@posix_only
def test_find_tools_kills_a_child_left_holding_the_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool exits, a forked child keeps stdout open: no leftovers after the call."""
    monkeypatch.setattr(ffmpeg_module, "VERSION_TIMEOUT_S", 0.5)
    pidfile = tmp_path / "child.pid"
    wrapper = _script(
        tmp_path / "ffmpeg",
        _FORKING_WRAPPER.format(
            pidfile=str(pidfile), tail="print('ffmpeg version 6.1.1 Copyright')"
        ),
    )
    with pytest.raises(FfmpegUnusableError):
        find_tools(ffmpeg=wrapper, ffprobe=wrapper)
    pid = int(pidfile.read_text())
    try:
        assert _wait_dead(pid), "the forked child survived"
    finally:
        if _alive_not_zombie(pid):
            os.kill(pid, signal.SIGKILL)


@posix_only
def test_find_tools_still_accepts_a_normal_tool(tmp_path: Path) -> None:
    banner = "print('ffmpeg version 6.1.1 Copyright'); print('ffprobe version 6.1.1')\n"
    wrapper = _script(tmp_path / "ffmpeg", banner)
    tools = find_tools(ffmpeg=wrapper, ffprobe=wrapper)
    assert tools.release == (6, 1)


# ----------------------------------------------------------------------
# BF11: the ffmpeg_path setting, and a configured file that no longer exists.


def test_tool_names() -> None:
    assert ffmpeg_module.tool_names("") == ("ffmpeg", "ffprobe")
    assert ffmpeg_module.tool_names("/opt/ff/bin/ffmpeg") == (
        "/opt/ff/bin/ffmpeg",
        "/opt/ff/bin/ffprobe",
    )
    assert ffmpeg_module.tool_names("C:/ff/ffmpeg.exe")[1].endswith("ffprobe.exe")


def _path_tools(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Good ffmpeg and ffprobe as the only tools on the PATH."""
    directory.mkdir()
    fake_tool(directory, "ffmpeg", banner("ffmpeg", "6.1"))
    fake_tool(directory, "ffprobe", banner("ffprobe", "6.1"))
    monkeypatch.setenv("PATH", str(directory))


@posix_fakes
def test_missing_configured_ffmpeg_falls_back_to_the_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _path_tools(monkeypatch, tmp_path / "bin")
    stale = tmp_path / "gone" / "ffmpeg"
    with caplog.at_level("DEBUG", logger="chromecastplaylist.core.ffmpeg"):
        tools = find_configured_tools(str(stale))
    assert tools.ffmpeg == str(tmp_path / "bin" / "ffmpeg")
    assert tools.ffprobe == str(tmp_path / "bin" / "ffprobe")
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "ffmpeg" in warnings[0].getMessage()
    assert str(tmp_path) not in warnings[0].getMessage()  # basename only above DEBUG
    for record in caplog.records:
        if record.levelno > 10:
            assert str(tmp_path) not in record.getMessage()
    assert any(str(stale) in r.getMessage() for r in caplog.records if r.levelname == "DEBUG")


@posix_fakes
async def test_missing_configured_ffmpeg_falls_back_async(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _path_tools(monkeypatch, tmp_path / "bin")
    tools = await find_configured_tools_async(str(tmp_path / "gone" / "ffmpeg"))
    assert tools.ffmpeg == str(tmp_path / "bin" / "ffmpeg")


@posix_fakes
@pytest.mark.parametrize("on_path", [(), ("ffmpeg",)])
def test_missing_configured_ffmpeg_and_nothing_on_the_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, on_path: tuple[str, ...]
) -> None:
    empty = tmp_path / "bin"
    empty.mkdir()
    for tool in on_path:  # ffmpeg alone: ffprobe is still missing
        fake_tool(empty, tool, banner(tool, "6.1"))
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(FfmpegPathMissingError) as caught:
        find_configured_tools(str(tmp_path / "gone" / "ffmpeg"))
    error = caught.value
    assert isinstance(error, FfmpegNotFoundError)  # callers catching "not found" still do
    assert error.code == "ffmpeg_path_missing"
    assert error.tool == ("ffprobe" if on_path else "ffmpeg")
    assert "settings" in str(error) and str(tmp_path) not in str(error)


@posix_fakes
def test_existing_configured_ffmpeg_is_used_not_the_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _path_tools(monkeypatch, tmp_path / "bin")
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    ffmpeg = fake_tool(chosen, "ffmpeg", banner("ffmpeg", "7.0"))
    fake_tool(chosen, "ffprobe", banner("ffprobe", "7.0"))
    tools = find_configured_tools(ffmpeg)
    assert tools.ffmpeg == ffmpeg and tools.ffprobe == str(chosen / "ffprobe")


@posix_fakes
@pytest.mark.parametrize(
    ("version", "executable", "error"),
    [
        ("3.4", True, FfmpegTooOldError),  # too old: the user's choice, no fallback
        (None, True, FfmpegUnusableError),  # another program
        ("6.1", False, FfmpegNotFoundError),  # not executable: today's error, no fallback
    ],
)
def test_existing_but_bad_configured_ffmpeg_keeps_its_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    version: str | None,
    executable: bool,
    error: type[Exception],
) -> None:
    _path_tools(monkeypatch, tmp_path / "bin")
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    ffmpeg = fake_tool(chosen, "ffmpeg", banner("ffmpeg", version) if version else "hello\n")
    fake_tool(chosen, "ffprobe", banner("ffprobe", "6.1"))
    if not executable:
        Path(ffmpeg).chmod(0o644)
    with pytest.raises(error) as caught:
        find_configured_tools(ffmpeg)
    assert not isinstance(caught.value, FfmpegPathMissingError)


@posix_fakes
def test_empty_setting_uses_the_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _path_tools(monkeypatch, tmp_path / "bin")
    assert find_configured_tools("").ffmpeg == str(tmp_path / "bin" / "ffmpeg")
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    with pytest.raises(FfmpegNotFoundError) as caught:
        find_configured_tools("")
    assert type(caught.value) is FfmpegNotFoundError  # no stale-setting text without a setting


@posix_fakes
@pytest.mark.parametrize(
    "setting",
    [
        "dangling",  # a symlink whose target is gone counts as gone
        "trailing/",  # a missing folder path with a trailing separator
        "n" * 5000,  # name too long for the file system: os.path.exists is False, no OSError
        "bad\x00name",  # a NUL byte: os.path.exists is False, no ValueError
    ],
)
def test_odd_missing_configured_paths_fall_back_to_the_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setting: str
) -> None:
    _path_tools(monkeypatch, tmp_path / "bin")
    if setting == "dangling":
        (tmp_path / "ffmpeg").symlink_to(tmp_path / "deleted-ffmpeg")
        setting = str(tmp_path / "ffmpeg")
    elif setting == "trailing/":
        setting = str(tmp_path / "gone") + os.sep
    assert find_configured_tools(setting).ffmpeg == str(tmp_path / "bin" / "ffmpeg")


@posix_fakes
def test_configured_ffmpeg_without_its_ffprobe_keeps_ffmpeg_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Only a missing configured ffmpeg falls back: a missing sibling ffprobe stays today's error.
    _path_tools(monkeypatch, tmp_path / "bin")
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    ffmpeg = fake_tool(chosen, "ffmpeg", banner("ffmpeg", "6.1"))
    with pytest.raises(FfmpegNotFoundError) as caught:
        find_configured_tools(ffmpeg)
    assert type(caught.value) is FfmpegNotFoundError and caught.value.tool == "ffprobe"
