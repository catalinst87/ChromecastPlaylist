"""Find ffmpeg and ffprobe and check that they are new enough.

``find_tools`` runs ``<tool> -version`` (a short, blocking call: use :func:`find_tools_async` from
the actor loop) and returns an :class:`FfmpegTools` or raises a subclass of
:class:`~chromecastplaylist.core.errors.FfmpegError` whose text is meant to be shown to the user.
The messages contain no paths from the user's machine.

Version policy: ``MIN_FFMPEG_VERSION`` is the oldest release the code is written for (Ubuntu 22.04
ships 4.4). Builds that carry no release number (git snapshots such as ``N-113456-gabcdef`` and
date-named Windows builds) cannot be compared: they are accepted, with ``version_known`` False.
"""

import asyncio
import atexit
import logging
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

from chromecastplaylist.core import winjob
from chromecastplaylist.core.errors import (
    FfmpegNotFoundError,
    FfmpegPathMissingError,
    FfmpegTooOldError,
    FfmpegUnusableError,
)
from chromecastplaylist.core.packaging import detect_packaging, ffmpeg_guidance

log = logging.getLogger(__name__)

MIN_FFMPEG_VERSION = (4, 4)
VERSION_TIMEOUT_S = 10.0
_MAX_VERSION_OUTPUT = 64 * 1024

_VERSION_LINE = re.compile(r"^(?P<tool>ffmpeg|ffprobe) version (?P<text>\S+)", re.MULTILINE)
_RELEASE = re.compile(r"^[nN]?(?P<major>\d{1,3})\.(?P<minor>\d{1,3})(?:\.(?P<patch>\d{1,3}))?")


def install_hint() -> str:
    """How to get ffmpeg, for the packaging type this copy runs from (M9.4.3)."""
    return ffmpeg_guidance(detect_packaging()).text()


@dataclass(frozen=True, slots=True)
class FfmpegTools:
    """The executables to run and the version that was found.

    ``version`` is the text after "version" in the banner (for display and logs).
    ``release`` is ``(major, minor)`` or None for builds without a release number.
    """

    ffmpeg: str
    ffprobe: str
    version: str
    release: tuple[int, int] | None

    @property
    def version_known(self) -> bool:
        return self.release is not None


def parse_version(output: str) -> tuple[str, tuple[int, int] | None] | None:
    """``(banner version text, (major, minor) or None)`` from ``-version`` output.

    None if the output has no ``ffmpeg version`` / ``ffprobe version`` line at all (not ffmpeg).
    """
    match = _VERSION_LINE.search(output[:_MAX_VERSION_OUTPUT])
    if match is None:
        return None
    text = match.group("text")
    release = _RELEASE.match(text)
    if release is None:
        return text, None
    return text, (int(release.group("major")), int(release.group("minor")))


def _format_release(release: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in release)


def _kill_group(proc: subprocess.Popen[str]) -> None:
    """Kill the tool and everything it started (its own session; its job object on Windows)."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        elif not winjob.kill(proc.pid):
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


_running: set[subprocess.Popen[str]] = set()  # live `-version` checks, killed at exit


@atexit.register
def kill_running_checks() -> None:
    """Kill every `-version` check still running (its whole group).

    Checks run on daemon or executor threads; on quit (window close, SIGINT, SIGTERM) such a
    thread dies with the interpreter while the check, in its own session, would live on.
    Registered with ``atexit``, which runs while daemon threads still exist.
    """
    for proc in list(_running):
        _kill_group(proc)


def _run_version(executable: str) -> tuple[int, str]:
    """Run ``<executable> -version`` (:func:`run_check`)."""
    return run_check([executable, "-version"], VERSION_TIMEOUT_S)


def run_check(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run a short check in its own process group; return ``(exit code, stdout)``. Blocking.

    On timeout the whole group is killed (a wrapper script that forked a child must not leave it
    behind) and ``subprocess.TimeoutExpired`` is raised. The group is also signalled after a normal
    exit, to catch a child the tool left holding the pipes.
    """
    with subprocess.Popen(  # noqa: S603 - argument list, no shell
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=os.name == "posix",
        creationflags=winjob.creationflags(),
    ) as proc:
        winjob.adopt(proc.pid)
        _running.add(proc)
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except BaseException:
            _kill_group(proc)
            proc.communicate()
            raise
        finally:
            _kill_group(proc)
            _running.discard(proc)
        return proc.returncode, stdout


def _check_one(tool: str, executable: str) -> tuple[str, str, tuple[int, int] | None]:
    """Resolve and run one tool. Returns ``(resolved path, version text, release)``."""
    resolved = shutil.which(executable)
    if resolved is None:
        raise FfmpegNotFoundError(f"{tool} was not found. {install_hint()}", tool=tool)
    try:
        returncode, stdout = _run_version(resolved)
    except subprocess.TimeoutExpired:
        raise FfmpegUnusableError(
            f"{tool} did not answer `-version` within {VERSION_TIMEOUT_S:.0f} seconds. "
            f"Check the {tool} installation.",
            tool=tool,
        ) from None
    except OSError:
        raise FfmpegUnusableError(
            f"{tool} could not be started (is the file executable?). {install_hint()}", tool=tool
        ) from None
    parsed = parse_version(stdout) if returncode == 0 else None
    if parsed is None:
        log.warning("%s -version gave no version line (exit code %s)", tool, returncode)
        raise FfmpegUnusableError(
            f"The program configured as {tool} does not look like {tool}. {install_hint()}",
            tool=tool,
        )
    text, release = parsed
    if release is not None and release < MIN_FFMPEG_VERSION:
        raise FfmpegTooOldError(
            f"{tool} {_format_release(release)} is too old; version "
            f"{_format_release(MIN_FFMPEG_VERSION)} or newer is required. Update ffmpeg "
            "(for example from your distribution's newer repository or from ffmpeg.org).",
            tool=tool,
        )
    return resolved, text, release


def find_tools(ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> FfmpegTools:
    """Locate and check both tools. Blocking (two short subprocess calls).

    ``ffmpeg`` and ``ffprobe`` are command names or paths. Raises
    :class:`~chromecastplaylist.core.errors.FfmpegNotFoundError`,
    :class:`~chromecastplaylist.core.errors.FfmpegUnusableError` or
    :class:`~chromecastplaylist.core.errors.FfmpegTooOldError`; ffmpeg is checked first.
    """
    ffmpeg_path, version, release = _check_one("ffmpeg", ffmpeg)
    ffprobe_path, _, probe_release = _check_one("ffprobe", ffprobe)
    if release is None:
        release = probe_release  # the ffmpeg banner had no release number; maybe ffprobe's has
    if release is None:
        log.warning(
            "ffmpeg version %s has no release number; assuming it is recent enough", version
        )
    else:
        log.info("using ffmpeg %s", version)
    return FfmpegTools(ffmpeg=ffmpeg_path, ffprobe=ffprobe_path, version=version, release=release)


def tool_names(ffmpeg_path: str) -> tuple[str, str]:
    """ffmpeg and ffprobe for the ``ffmpeg_path`` setting: "" = both on PATH, else ffprobe is
    the file next to the chosen ffmpeg."""
    if not ffmpeg_path:
        return "ffmpeg", "ffprobe"
    path = Path(ffmpeg_path)
    return str(path), str(path.with_name("ffprobe" + path.suffix))


def find_configured_tools(ffmpeg_path: str) -> FfmpegTools:
    """:func:`find_tools` for the ``ffmpeg_path`` setting. Blocking.

    A configured file that no longer exists falls back to ffmpeg/ffprobe on the PATH (BF11; the
    setting is left as it is); with none there either,
    :class:`~chromecastplaylist.core.errors.FfmpegPathMissingError` names the stale setting. A
    configured file that exists but does not work keeps its own error (no fallback).
    """
    # os.path.exists never raises (Path.exists does on, for example, a too-long name)
    if not ffmpeg_path or os.path.exists(ffmpeg_path):  # noqa: PTH110
        return find_tools(*tool_names(ffmpeg_path))
    name = Path(ffmpeg_path).name
    log.warning("the configured ffmpeg %s does not exist; using ffmpeg from the PATH", name)
    log.debug("configured ffmpeg not found: %s", ffmpeg_path)
    try:
        return find_tools()
    except FfmpegNotFoundError as exc:
        raise FfmpegPathMissingError(
            "The ffmpeg file chosen in the settings was not found, and there is no "
            f"{exc.tool} on the PATH either. Choose ffmpeg again in the settings, or clear the "
            f"field and install ffmpeg. {install_hint()}",
            tool=exc.tool,
        ) from None


async def find_configured_tools_async(ffmpeg_path: str) -> FfmpegTools:
    """:func:`find_configured_tools` on the default executor, for use from the actor loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, find_configured_tools, ffmpeg_path)


async def find_tools_async(ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> FfmpegTools:
    """:func:`find_tools` on the default executor, for use from the actor loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, find_tools, ffmpeg, ffprobe)
