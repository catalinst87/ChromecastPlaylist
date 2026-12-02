"""M9.4: packaging detection, missing-ffmpeg guidance, and the static packaging files."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core.errors import FfmpegNotFoundError
from chromecastplaylist.core.ffmpeg import find_tools
from chromecastplaylist.core.packaging import (
    DESKTOP_ID,
    FLATPAK_APP_ID,
    Packaging,
    desktop_id,
    detect_packaging,
    ffmpeg_guidance,
)

ROOT = Path(__file__).parents[1]
MANIFEST = ROOT / "packaging" / "flatpak" / f"{FLATPAK_APP_ID}.json"
METAINFO = ROOT / "data" / "linux" / f"{FLATPAK_APP_ID}.metainfo.xml"
INSTALL_DATA = ROOT / "packaging" / "linux" / "install-data.sh"
FLATPAK = {"FLATPAK_ID": FLATPAK_APP_ID}


@pytest.mark.parametrize(
    ("environ", "prefix", "expected"),
    [
        (FLATPAK, "/usr", Packaging.FLATPAK),
        (FLATPAK | {"APPIMAGE": "/a.AppImage"}, "/usr", Packaging.FLATPAK),
        ({"APPIMAGE": "/home/u/App.AppImage"}, "/run/.mount_x/opt", Packaging.APPIMAGE),
        ({}, "/home/u/.local/share/pipx/venvs/chromecastplaylist", Packaging.PIPX),
        ({}, "/opt/pipx/venvs/chromecastplaylist", Packaging.PIPX),
        ({}, "/home/u/.local/share/uv/tools/chromecastplaylist", Packaging.PIPX),
        ({}, "/usr", Packaging.SYSTEM),
        ({}, "/home/u/src/chromecastplaylist/.venv", Packaging.SYSTEM),
        ({}, "/home/u/pipx-notes/venvs/x", Packaging.SYSTEM),  # needs the exact pair
        ({"FLATPAK_ID": "", "APPIMAGE": ""}, "/usr", Packaging.SYSTEM),  # empty = unset
    ],
)
def test_detect_packaging(environ: dict[str, str], prefix: str, expected: Packaging) -> None:
    assert detect_packaging(environ, prefix) is expected


def test_desktop_id_is_the_flatpak_id_inside_flatpak() -> None:
    assert desktop_id({}) == DESKTOP_ID == "chromecastplaylist"
    assert desktop_id(FLATPAK) == FLATPAK_APP_ID


@pytest.mark.parametrize("packaging", list(Packaging))
def test_every_packaging_has_guidance(packaging: Packaging) -> None:
    guidance = ffmpeg_guidance(packaging)
    assert guidance.intro and guidance.commands
    text = guidance.text()
    assert all(command in text for command in guidance.commands)
    assert ("settings" in text) is guidance.can_choose_path


def test_guidance_names_the_packaging() -> None:
    assert "sudo apt install ffmpeg" in ffmpeg_guidance(Packaging.SYSTEM).commands
    assert "AppImage does not include ffmpeg" in ffmpeg_guidance(Packaging.APPIMAGE).intro
    assert "pipx" in ffmpeg_guidance(Packaging.PIPX).intro
    flatpak = ffmpeg_guidance(Packaging.FLATPAK)
    assert not flatpak.can_choose_path  # a host ffmpeg cannot run in the sandbox
    assert not any("apt" in command for command in flatpak.commands)
    assert any("codecs-extra" in command for command in flatpak.commands)


@pytest.mark.parametrize(
    ("environ", "needle"),
    [({"APPIMAGE": "/x.AppImage"}, "AppImage"), (FLATPAK, "flatpak repair"), ({}, "apt install")],
)
def test_missing_ffmpeg_error_carries_the_guidance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, environ: dict[str, str], needle: str
) -> None:
    for name in ("FLATPAK_ID", "APPIMAGE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(FfmpegNotFoundError) as caught:
        find_tools(str(tmp_path / "no-such-ffmpeg"), "ffprobe")
    assert needle in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


def test_dialog_shows_the_guidance_and_hides_choose_in_flatpak(qtbot: Any) -> None:
    from chromecastplaylist.ui.ffmpeg_dialog import FfmpegDialog

    flatpak = ffmpeg_guidance(Packaging.FLATPAK)
    dialog = FfmpegDialog("ffmpeg_missing", check=lambda _p: None, guidance=flatpak)
    qtbot.addWidget(dialog)
    assert dialog.install.text() == flatpak.intro
    assert dialog.choose_button.isHidden()

    system = FfmpegDialog(
        "ffmpeg_missing", check=lambda _p: None, guidance=ffmpeg_guidance(Packaging.SYSTEM)
    )
    qtbot.addWidget(system)
    assert not system.choose_button.isHidden()


def test_flatpak_manifest() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["id"] == FLATPAK_APP_ID
    assert manifest["command"] == "chromecastplaylist"
    assert manifest["rename-desktop-file"] == f"{DESKTOP_ID}.desktop"
    assert manifest["rename-icon"] == DESKTOP_ID
    args = manifest["finish-args"]
    assert "--share=network" in args
    filesystems = {a.split("=", 1)[1] for a in args if a.startswith("--filesystem=")}
    assert filesystems == {"xdg-videos:ro"}  # read-only, no host/home; the rest via portals
    assert "--own-name=org.mpris.MediaPlayer2.chromecastplaylist" in args  # mpris.BUS_NAME
    assert "--system-talk-name=org.freedesktop.login1" in args  # power.LOGIN1_BUS_NAME
    assert "--socket=system-bus" not in args  # least privilege: only login1, not full system bus
    krb5, module = manifest["modules"]
    # PySide6's QtNetwork (QLocalServer, single instance) links libgssapi_krb5, not in the runtime
    assert krb5["name"] == "krb5"
    assert all(len(source["sha256"]) == 64 for source in krb5["sources"])
    assert any("install-data.sh" in command for command in module["build-commands"])
    # the guidance names the codecs-extra branch of this runtime (unbranched, flatpak asks)
    extra = f"org.freedesktop.Platform.codecs-extra//{manifest['runtime-version']}-extra"
    assert any(extra in command for command in ffmpeg_guidance(Packaging.FLATPAK).commands)


def test_install_data_puts_files_where_desktops_look(tmp_path: Path) -> None:
    subprocess.run([str(INSTALL_DATA), str(tmp_path)], check=True)
    share = tmp_path / "share"
    assert (share / "applications" / f"{DESKTOP_ID}.desktop").is_file()
    assert (share / "metainfo" / METAINFO.name).is_file()
    assert (share / "icons/hicolor/scalable/apps" / f"{DESKTOP_ID}.svg").is_file()
    for size in (16, 24, 32, 48, 64, 128, 256, 512):
        icon = share / f"icons/hicolor/{size}x{size}/apps/{DESKTOP_ID}.png"
        assert icon.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.skipif(shutil.which("appstreamcli") is None, reason="no appstreamcli")
def test_metainfo_validates() -> None:
    done = subprocess.run(
        ["appstreamcli", "validate", "--no-net", "--format=yaml", str(METAINFO)],
        capture_output=True,
        text=True,
        check=False,
    )
    tags = {line.split(":", 1)[1].strip() for line in done.stdout.splitlines() if "tag:" in line}
    # The only allowed findings: no homepage yet (the repo is not published) and the
    # mixed-case ID (pedantic; Flathub IDs are mixed case).
    assert tags <= {"url-homepage-missing", "cid-contains-uppercase-letter"}, done.stdout


def test_flatpak_krb5_pin_and_docs() -> None:
    # the pin is hex, the https URL names the version the docs state, no shell fetch
    manifest = json.loads(MANIFEST.read_text())
    (source,) = manifest["modules"][0]["sources"]
    assert len(source["sha256"]) == 64 and int(source["sha256"], 16) >= 0
    assert source["url"].startswith("https://")
    version = source["url"].rsplit("krb5-", 1)[1].removesuffix(".tar.gz")
    assert f"MIT krb5 {version}" in (ROOT / "packaging" / "docs" / "linux.md").read_text()


# ============================================================================================
# From test_packaging_tester.py
# M9.4 tester additions: detection edges, recipe sanity (static; nothing is built here).
# ============================================================================================


BUILD = ROOT / "packaging/appimage/build-appimage.sh"


@pytest.mark.parametrize(
    ("environ", "prefix", "expected"),
    [
        ({"FLATPAK_ID": "a", "APPIMAGE": "b"}, "/usr", Packaging.FLATPAK),
        ({}, "/home/u/.local/share/uv/tools/x/", Packaging.PIPX),  # trailing slash
        ({}, "", Packaging.SYSTEM),
        ({}, "/x/pipx/other/venvs", Packaging.SYSTEM),  # must be adjacent parts
    ],
)
def test_detect_edges(environ: dict[str, str], prefix: str, expected: Packaging) -> None:
    assert detect_packaging(environ, prefix) is expected


@pytest.mark.parametrize("kind", list(Packaging))
def test_guidance_text_has_no_paths_or_home(kind: Packaging) -> None:
    text = ffmpeg_guidance(kind).text()
    assert "/home" not in text
    assert text.count("ffmpeg") >= 1


def test_appimage_recipe_pins_and_scripts_parse() -> None:
    src = BUILD.read_text(encoding="utf-8")
    for var in ("PY_SHA256", "TOOL_SHA256"):
        assert re.search(rf"^{var}=[0-9a-f]{{64}}$", src, re.M)
    assert "shell=True" not in src
    for script in (
        BUILD,
        ROOT / "packaging/appimage/AppRun",
        ROOT / "packaging/linux/install-data.sh",
    ):
        subprocess.run(["sh", "-n", str(script)], check=True)
