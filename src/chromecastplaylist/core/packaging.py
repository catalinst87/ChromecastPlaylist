"""How this copy of the app was installed, and what to tell the user when ffmpeg is missing (M9.4).

Detection is pure: it reads only the environment and ``sys.prefix`` it is given.

- Flatpak sets ``FLATPAK_ID`` for the app it runs. ffmpeg comes from the Freedesktop runtime
  (H.264/HEVC from its ``codecs-extra`` extension); the host ffmpeg is not visible in the sandbox.
- The AppImage runtime sets ``APPIMAGE``. The AppImage does not bundle ffmpeg; it runs the host one.
- pipx and ``uv tool`` install into a private venv under ``.../pipx/venvs/`` or ``.../uv/tools/``;
  they install the Python parts only.
- Anything else (distro package, ``uv run`` from a checkout, plain pip) is ``SYSTEM``.
"""

import itertools
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePath

DESKTOP_ID = "chromecastplaylist"  # data/linux/chromecastplaylist.desktop, outside Flatpak
FLATPAK_APP_ID = "io.github.chromecastplaylist.ChromecastPlaylist"  # packaging/flatpak/

DISTRO_COMMANDS = ("sudo apt install ffmpeg", "sudo dnf install ffmpeg", "sudo pacman -S ffmpeg")


class Packaging(StrEnum):
    FLATPAK = "flatpak"
    APPIMAGE = "appimage"
    PIPX = "pipx"
    SYSTEM = "system"


def detect_packaging(
    environ: Mapping[str, str] = os.environ, prefix: str = sys.prefix
) -> Packaging:
    """The packaging type this process runs from (see the module docstring)."""
    if environ.get("FLATPAK_ID"):
        return Packaging.FLATPAK
    if environ.get("APPIMAGE"):
        return Packaging.APPIMAGE
    for parent, child in itertools.pairwise(PurePath(prefix).parts):
        if (parent, child) in {("pipx", "venvs"), ("uv", "tools")}:
            return Packaging.PIPX
    return Packaging.SYSTEM


def desktop_id(environ: Mapping[str, str] = os.environ) -> str:
    """The desktop file name without ``.desktop`` (Wayland app_id, MPRIS ``DesktopEntry``).

    Inside Flatpak the desktop file is renamed to the app ID, so the app must announce that.
    """
    return environ.get("FLATPAK_ID") or DESKTOP_ID


PORTAL_PATH = re.compile(r"/run/user/[0-9]+/doc/")
"""Where the Flatpak document portal mounts folders picked in a portal dialog."""


def portal_override(path: str, environ: Mapping[str, str] = os.environ) -> str | None:
    """The ``flatpak override`` command that gives direct access to a portal folder (M11.19).

    None outside Flatpak or for a path not under the document portal. The host path of a portal
    folder cannot be read from inside the sandbox, so ``<folder>`` stays a placeholder.
    """
    if detect_packaging(environ) is not Packaging.FLATPAK or not PORTAL_PATH.match(path):
        return None
    return f"flatpak override --user --filesystem=<folder> {environ['FLATPAK_ID']}"


@dataclass(frozen=True, slots=True)
class FfmpegGuidance:
    """What to tell the user when ffmpeg is missing: an intro line and commands to run."""

    intro: str
    commands: tuple[str, ...]
    can_choose_path: bool  # False inside Flatpak: a host ffmpeg cannot run in the sandbox

    def text(self) -> str:
        """One paragraph for the terminal (CLI messages)."""
        text = f"{self.intro} {'; '.join(self.commands)}."
        if self.can_choose_path:
            text += " Or set the path to ffmpeg in the settings."
        return text


def ffmpeg_guidance(packaging: Packaging) -> FfmpegGuidance:
    """The missing-ffmpeg advice for ``packaging`` (packaging/docs/linux.md has the same text)."""
    match packaging:
        case Packaging.FLATPAK:
            return FfmpegGuidance(
                "This Flatpak uses the ffmpeg of its runtime, so it should be present. "
                "Update the runtime and its codecs, or repair the installation:",
                (
                    "flatpak update",
                    "flatpak install flathub org.freedesktop.Platform.codecs-extra//26.08-extra",
                    "flatpak repair --user",
                ),
                can_choose_path=False,
            )
        case Packaging.APPIMAGE:
            intro = (
                "The AppImage does not include ffmpeg; it uses the one installed on your system. "
                "Install ffmpeg with your package manager, for example:"
            )
        case Packaging.PIPX:
            intro = (
                "pipx (or uv tool) installs only the Python parts of the app. "
                "Install ffmpeg with your system package manager, for example:"
            )
        case _:
            intro = "Install ffmpeg with your package manager, for example:"
    commands = DISTRO_COMMANDS + (("winget install ffmpeg",) if sys.platform == "win32" else ())
    return FfmpegGuidance(intro, commands, can_choose_path=True)
