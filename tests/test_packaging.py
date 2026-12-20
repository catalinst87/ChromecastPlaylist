"""M9.4: packaging detection, missing-ffmpeg guidance, and the static packaging files."""

import gzip
import json
import lzma
import re
import shutil
import struct
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import packaging
from chromecastplaylist.core.errors import FfmpegNotFoundError
from chromecastplaylist.core.ffmpeg import find_tools
from chromecastplaylist.core.packaging import (
    DESKTOP_ID,
    FLATPAK_APP_ID,
    Packaging,
    desktop_id,
    detect_packaging,
    ffmpeg_guidance,
    install_extension,
    shipped_extension_dir,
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


@pytest.mark.parametrize("packaging", list(Packaging))
def test_windows_guidance_names_winget_and_the_settings(packaging: Packaging) -> None:
    # BF8: the Windows build bundles no ffmpeg; Linux package managers make no sense there.
    guidance = ffmpeg_guidance(packaging, windows=True)
    assert guidance.commands == ("winget install Gyan.FFmpeg",)
    assert guidance.can_choose_path
    text = guidance.text()
    assert "does not include ffmpeg" in text and "restart" in text
    assert text.endswith("Or set the path to ffmpeg in the settings.")
    assert "apt" not in text and "winget install ffmpeg" not in text


def test_linux_guidance_has_no_winget() -> None:
    for kind in Packaging:
        assert not any("winget" in c for c in ffmpeg_guidance(kind, windows=False).commands)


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


def test_missing_ffmpeg_error_on_windows_names_winget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # BF8: the CLI prints this text; the Windows advice applies even inside an AppImage-like env.
    from chromecastplaylist.core import ffmpeg as ffmpeg_module

    monkeypatch.setenv("APPIMAGE", "/x.AppImage")
    monkeypatch.setattr(
        ffmpeg_module, "ffmpeg_guidance", lambda kind: ffmpeg_guidance(kind, windows=True)
    )
    with pytest.raises(FfmpegNotFoundError) as caught:
        find_tools(str(tmp_path / "no-such-ffmpeg.exe"), "ffprobe")
    text = str(caught.value)
    assert "winget install Gyan.FFmpeg" in text and "restart the app" in text
    assert "settings" in text and "AppImage" not in text and "apt" not in text
    assert str(tmp_path) not in text


def test_dialog_shows_the_windows_guidance_with_choose(qtbot: Any) -> None:
    from chromecastplaylist.ui.ffmpeg_dialog import FfmpegDialog

    windows = ffmpeg_guidance(Packaging.SYSTEM, windows=True)
    dialog = FfmpegDialog("ffmpeg_missing", check=lambda _p: None, guidance=windows)
    qtbot.addWidget(dialog)
    assert dialog.install.text() == windows.intro
    assert "does not include ffmpeg" in dialog.install.text()
    labels = [w.text() for w in dialog.findChildren(type(dialog.install))]
    assert "winget install Gyan.FFmpeg" in labels
    assert not dialog.choose_button.isHidden()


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


LICENCE_FILES = ("LICENSE", "THIRD_PARTY.md", "NOTICE.txt", "GPL-3.0.txt", "LGPL-3.0.txt")


@pytest.mark.parametrize("name", [None, FLATPAK_APP_ID])
def test_install_data_installs_the_licence_texts(tmp_path: Path, name: str | None) -> None:
    """BF12: the AppImage (default name) and the Flatpak (app ID) carry the licences."""
    subprocess.run([str(INSTALL_DATA), str(tmp_path), *([name] if name else [])], check=True)
    folder = tmp_path / "share" / "licenses" / (name or DESKTOP_ID)
    assert sorted(p.name for p in folder.iterdir()) == sorted(LICENCE_FILES)
    assert (folder / "NOTICE.txt").read_bytes() == (
        ROOT / "packaging/linux/NOTICE.txt"
    ).read_bytes()
    assert (folder / "LGPL-3.0.txt").read_text().lstrip().startswith("GNU LESSER GENERAL")


def test_flatpak_installs_licences_under_its_app_id() -> None:
    manifest = json.loads(MANIFEST.read_text())
    krb5, module = manifest["modules"]
    licences = f"${{FLATPAK_DEST}}/share/licenses/{manifest['id']}"
    assert (
        f"packaging/linux/install-data.sh ${{FLATPAK_DEST}} {manifest['id']}"
        in (module["build-commands"])
    )
    # krb5's BSD-style licence asks binary copies to carry its NOTICE
    assert any(f"{licences}/krb5-NOTICE.txt" in c for c in krb5["post-install"])
    assert not any("licenses" in path for path in krb5["cleanup"] + manifest.get("cleanup", []))


def test_linux_notice_covers_qt_and_ffmpeg() -> None:
    notice = (ROOT / "packaging/linux/NOTICE.txt").read_text(encoding="utf-8")
    for text in ("LGPL-3.0.txt", "GPL-3.0.txt", "replace", "three years", "download.qt.io"):
        assert text in notice
    assert "Neither package includes FFmpeg" in notice
    assert f"/app/share/licenses/{FLATPAK_APP_ID}/" in notice
    assert "usr/share/licenses/chromecastplaylist/" in notice
    third_party = (ROOT / "THIRD_PARTY.md").read_text(encoding="utf-8")
    assert "PySide6" in third_party and "LGPL-3.0" in third_party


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


def test_appimage_recipe_drops_gpl_runtime_libraries() -> None:
    """BF12: the python-appimage runtime's GPL-3 readline/gdbm libraries and the extension
    modules that load them are deleted after the pip install, before packing."""
    src = BUILD.read_text(encoding="utf-8")
    start = src.index("rm -f", src.index("pip install"))
    removal = src[start : src.index("\n\n", start)]
    assert src.index("pip install") < start < src.index('appimagetool.AppImage" --appimage')
    for name in ("libreadline.so.7", "libgdbm.so.6", "libgdbm_compat.so.4"):
        assert f'"$appdir/usr/lib/{name}"' in removal
    for module in ("readline", "_gdbm", "_dbm"):
        assert f"lib-dynload/{module}.cpython-" in removal


XCB_LIBS = {
    "xcb-util-cursor": "libxcb-cursor.so.0",
    "xcb-util-image": "libxcb-image.so.0",
    "xcb-util-renderutil": "libxcb-render-util.so.0",
    "xcb-util": "libxcb-util.so.1",
    "xcb-util-wm": "libxcb-icccm.so.4",
    "xcb-util-keysyms": "libxcb-keysyms.so.1",
}


def test_appimage_bundles_the_xcb_util_libraries_for_qt() -> None:
    """BF13: Qt 6.5+'s xcb plugin needs libxcb-cursor and the other xcb-util libraries; the
    recipe pins EL8 (glibc 2.28) RPMs, copies the libraries next to libQt6XcbQpa and ships their
    notices (xcb-util-keysyms has none in its RPM: a committed copy)."""
    src = BUILD.read_text(encoding="utf-8")
    for var in ("CURSOR", "IMAGE", "RENDERUTIL", "UTIL", "WM", "KEYSYMS"):
        assert re.search(rf"^XCB_{var}_SHA256=[0-9a-f]{{64}}$", src, re.M)
        assert re.search(rf"^XCB_{var}_URL=\S+\.el8\.x86_64\.rpm$", src, re.M)
        assert f'fetch "$XCB_{var}_URL" "$XCB_{var}_SHA256"' in src
    loop = src.index("for pkg in xcb-util-cursor:")
    assert src.index('drop-gpl-qt.sh"') < loop < src.index('appimagetool.AppImage" --appimage')
    for name, lib in XCB_LIBS.items():
        assert f"{name}:{lib}" in src
    assert re.search(r'^qtlib="\$appdir/opt/\S+/site-packages/PySide6/Qt/lib"$', src, re.M)
    assert '"./usr/share/licenses/$name/COPYING=$licences/$name-COPYING.txt"' in src
    keysyms = ROOT / "packaging/appimage/licenses/xcb-util-keysyms-COPYING.txt"
    assert f'cp "$root/{keysyms.relative_to(ROOT)}" "$licences/"' in src
    assert "Permission is hereby granted" in keysyms.read_text(encoding="utf-8")
    assert "LD_LIBRARY_PATH" not in (ROOT / "packaging/appimage/AppRun").read_text()
    third_party = (ROOT / "THIRD_PARTY.md").read_text(encoding="utf-8")
    notice = (ROOT / "packaging/linux/NOTICE.txt").read_text(encoding="utf-8")
    for name in XCB_LIBS:
        assert f"{name}-COPYING.txt" in notice
        assert name in third_party


def _cpio_entry(name: str, mode: int, data: bytes) -> bytes:
    fields = [0, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name) + 1, 0]
    head = b"070701" + b"".join(b"%08X" % f for f in fields) + name.encode() + b"\0"
    return head + b"\0" * (-len(head) % 4) + data + b"\0" * (-len(data) % 4)


def _rpm(archive: bytes, *, compress: str = "xz", sig_index: int = 1) -> bytes:
    def header(count: int, size: int) -> bytes:
        return (
            b"\x8e\xad\xe8\x01\0\0\0\0"
            + struct.pack(">II", count, size)
            + b"\0" * (16 * count + size)
        )

    signature = header(sig_index, 5)  # 16 + 16 + 5 bytes: needs padding to 8
    body = lzma.compress(archive) if compress == "xz" else gzip.compress(archive)
    lead = b"\xed\xab\xee\xdb" + b"\0" * 92
    return lead + signature + b"\0" * (-len(signature) % 8) + header(2, 9) + body


@pytest.mark.parametrize("compress", ["xz", "gzip"])
def test_extract_rpm_copies_regular_files(tmp_path: Path, compress: str) -> None:
    archive = (
        _cpio_entry("./usr/lib64", 0o040755, b"")
        + _cpio_entry("./usr/lib64/libx.so.0.0.0", 0o100755, b"\x7fELF-odd")
        + _cpio_entry("./usr/lib64/libx.so.0", 0o120777, b"libx.so.0.0.0")
        + _cpio_entry("./usr/share/licenses/x/COPYING", 0o100644, b"MIT text\n")
        + _cpio_entry("TRAILER!!!", 0, b"")
    )
    rpm = tmp_path / "x.rpm"
    rpm.write_bytes(_rpm(archive, compress=compress))
    script = [sys.executable, "-I", str(ROOT / "packaging/appimage/extract-rpm.py"), str(rpm)]
    out = tmp_path / "out dir"
    subprocess.run(
        [
            *script,
            f"./usr/lib64/libx.so.0.0.0={out}/lib/libx.so.0",
            f"./usr/share/licenses/x/COPYING={out}/x-COPYING.txt",
        ],
        check=True,
    )
    assert (out / "lib/libx.so.0").read_bytes() == b"\x7fELF-odd"
    assert (out / "x-COPYING.txt").read_bytes() == b"MIT text\n"
    # a symlink or a missing member fails the build; bad input exits non-zero
    for member in ("./usr/lib64/libx.so.0", "./usr/lib64/nope"):
        run = subprocess.run([*script, f"{member}={out}/y"], capture_output=True, text=True)
        assert run.returncode == 1 and member in run.stderr
    assert not (out / "y").exists()
    assert subprocess.run([*script], capture_output=True).returncode == 2
    rpm.write_bytes(b"not an rpm" * 20)
    assert subprocess.run([*script, f"a={out}/z"], capture_output=True).returncode != 0


def test_extract_rpm_rejects_bad_packages_without_writing(tmp_path: Path) -> None:
    """BF13: a zstd payload (newer RPMs), a truncated download or a directory member fails the
    build instead of writing a broken or empty library."""
    archive = (
        _cpio_entry("./usr/lib64", 0o040755, b"")
        + _cpio_entry("./usr/lib64/libx.so.0.0.0", 0o100755, b"\x7fELF" * 64)
        + _cpio_entry("TRAILER!!!", 0, b"")
    )
    good = _rpm(archive)
    body = lzma.compress(archive)
    zstd = good[: -len(body)] + b"\x28\xb5\x2f\xfd" + body[4:]
    script = [sys.executable, "-I", str(ROOT / "packaging/appimage/extract-rpm.py")]
    dest = tmp_path / "out" / "lib"
    cases = {
        "zstd": (zstd, "./usr/lib64/libx.so.0.0.0"),
        "truncated payload": (good[:-20], "./usr/lib64/libx.so.0.0.0"),
        "truncated header": (good[:120], "./usr/lib64/libx.so.0.0.0"),
        "directory member": (good, "./usr/lib64"),
    }
    for case, (data, member) in cases.items():
        rpm = tmp_path / "x.rpm"
        rpm.write_bytes(data)
        run = subprocess.run([*script, str(rpm), f"{member}={dest}"], capture_output=True)
        assert run.returncode != 0, case
        assert not dest.exists(), case


DROP_GPL_QT = ROOT / "packaging/linux/drop-gpl-qt.sh"
GPL_QT_NAME = re.compile(r"(?i)virtualkeyboard|compositor|lottie|timeline|qmlcompiler")


def test_both_linux_recipes_drop_the_gpl_qt_modules() -> None:
    """BF12: the AppImage and the Flatpak run the shared drop-gpl-qt.sh after the pip install."""
    src = BUILD.read_text(encoding="utf-8")
    call = src.index('"$root/packaging/linux/drop-gpl-qt.sh"')
    assert src.index("pip install") < call < src.index('appimagetool.AppImage" --appimage')
    args = src[call:].split("\n", 3)
    assert args[1].strip().endswith('/site-packages/PySide6" \\')
    assert args[2].strip() == '"$appdir/opt/python$PY_VERSION/bin"'
    commands = json.loads(MANIFEST.read_text(encoding="utf-8"))["modules"][1]["build-commands"]
    drop = (
        "packaging/linux/drop-gpl-qt.sh ${FLATPAK_DEST}/lib/python3*/site-packages/PySide6"
        " ${FLATPAK_DEST}/bin"
    )
    assert commands.index(drop) == 1 and commands[0].startswith("pip3 install")
    subprocess.run(["sh", "-n", str(DROP_GPL_QT)], check=True)


def _mirror(tree: Path, dest: Path) -> set[str]:
    """Copy the file and folder names of an installed PySide6 as empty files."""
    names = set()
    for path in tree.rglob("*"):
        rel = path.relative_to(tree).as_posix()
        if path.is_dir() and not path.is_symlink():
            (dest / rel).mkdir(parents=True, exist_ok=True)
        else:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            (dest / rel).touch()
            names.add(rel)
    return names


QT_TOOLS = {
    *("designer", "assistant", "linguist", "lrelease", "lupdate", "svgtoqml"),
    *("qmllint", "qmlformat", "qmlls"),
    *(f"Qt/libexec/{t}" for t in ("rcc", "uic", "qmltyperegistrar", "qmlcachegen")),
    "Qt/libexec/qmlimportscanner",
}
# Qt Designer's libraries (GPL-3 with the Qt exception), its binding, plugins and tool translations
QT_TOOL_PARTS = re.compile(
    r"^(Qt/lib/libQt6Designer|Qt/metatypes/qt6designer|QtDesigner\.(abi3\.so|pyi)$"
    r"|Qt/plugins/designer/|Qt/translations/(designer|assistant|linguist)_)"
)


def test_drop_gpl_qt_on_the_installed_wheel_layout(tmp_path: Path) -> None:
    """Run on a copy of the installed PySide6-Essentials file names: every file of the five
    GPL-only modules and every Qt tool goes, the modules the app uses and the Wayland client/xcb
    plugins stay, and the pyside6-* launchers go from the given bin folder."""
    import PySide6

    pyside = tmp_path / "PySide6"
    before = _mirror(Path(PySide6.__file__).parent, pyside)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("pyside6-uic", "pyside6-designer", "pyside6-qmllint", "pyside6-qml", "python3"):
        (bin_dir / name).touch()
    subprocess.run([str(DROP_GPL_QT), str(pyside), str(bin_dir)], check=True)
    after = {p.relative_to(pyside).as_posix() for p in pyside.rglob("*") if p.is_file()}
    gone = before - after
    assert not any(GPL_QT_NAME.search(name) for name in after)
    assert gone >= QT_TOOLS
    assert not any(QT_TOOL_PARTS.search(name) for name in after)
    # nothing else goes
    assert all(GPL_QT_NAME.search(n) or n in QT_TOOLS or QT_TOOL_PARTS.search(n) for n in gone)
    assert [p.name for p in bin_dir.iterdir()] == ["python3"]
    for kept in (
        *(f"Qt/lib/libQt6{m}.so.6" for m in ("Core", "Gui", "Widgets", "Svg", "Network")),
        *(f"Qt{m}.abi3.so" for m in ("Core", "Gui", "Widgets", "Svg", "Network")),
        "Qt/lib/libQt6WaylandClient.so.6",
        "Qt/lib/libQt6WlShellIntegration.so.6",  # client-side wl-shell (qtbase, LGPL)
        "Qt/lib/libQt6XcbQpa.so.6",
        "Qt/plugins/platforms/libqwayland.so",
        "Qt/plugins/platforms/libqxcb.so",
        "Qt/plugins/platforms/libqoffscreen.so",
        "Qt/plugins/wayland-shell-integration/libxdg-shell.so",
        "Qt/plugins/platforminputcontexts/libibusplatforminputcontextplugin.so",
        "Qt/plugins/imageformats/libqsvg.so",
        "Qt/plugins/iconengines/libqsvgicon.so",
        "Qt/lib/libQt6UiTools.so.6",  # QtUiTools and QtHelp are LGPL modules
        "Qt/lib/libQt6Help.so.6",
        "Qt/translations/qt_de.qm",
    ):
        assert kept in after, kept


def test_drop_gpl_qt_stops_on_unknown_leftovers_and_on_a_wrong_folder(tmp_path: Path) -> None:
    (tmp_path / "Qt/lib").mkdir(parents=True)
    (tmp_path / "Qt/lib/libQt6Core.so.6").touch()
    (tmp_path / "Qt/plugins/new").mkdir(parents=True)
    (tmp_path / "Qt/plugins/new/libqtvirtualkeyboard2.so").touch()
    done = subprocess.run([str(DROP_GPL_QT), str(tmp_path)], capture_output=True, text=True)
    assert done.returncode == 1 and "libqtvirtualkeyboard2.so" in done.stderr
    (tmp_path / "Qt/plugins/new/libqtvirtualkeyboard2.so").unlink()
    # a new Qt tool (any ELF program) stops the build; object files and shared libraries do not
    (tmp_path / "Qt/libexec").mkdir()
    (tmp_path / "Qt/libexec/qsb").write_bytes(b"\x7fELF\x02\x01")
    (tmp_path / "Qt/lib/libQt6Foo.so.6").write_bytes(b"\x7fELF\x02\x01")
    (tmp_path / "Qt/lib/init.cpp.o").write_bytes(b"\x7fELF\x02\x01")
    done = subprocess.run([str(DROP_GPL_QT), str(tmp_path)], capture_output=True, text=True)
    assert done.returncode == 1 and "./Qt/libexec/qsb" in done.stderr
    (tmp_path / "Qt/libexec/qsb").unlink()
    subprocess.run([str(DROP_GPL_QT), str(tmp_path)], check=True)
    done = subprocess.run([str(DROP_GPL_QT), str(tmp_path / "nope")], capture_output=True)
    assert done.returncode == 1


def test_drop_gpl_qt_paths_with_spaces_stay_inside_the_given_folders(tmp_path: Path) -> None:
    """Folders with spaces work, a second run is a no-op, an empty BIN_DIR skips the launchers,
    only pyside6-* goes from BIN_DIR, nothing outside the two folders is touched, and a
    plain-text executable script (not ELF) does not stop the build."""
    pyside = tmp_path / "site pk" / "PySide6"
    (pyside / "Qt/lib").mkdir(parents=True)
    (pyside / "Qt/lib/libQt6Core.so.6").touch()
    (pyside / "Qt/libexec").mkdir()
    (pyside / "Qt/libexec/rcc").write_bytes(b"\x7fELF\x02\x01")
    (pyside / "Qt/libexec/helper.sh").write_text("#!/bin/sh\necho hi\n")
    (pyside / "Qt/libexec/helper.sh").chmod(0o755)
    bin_dir = tmp_path / "my bin"
    bin_dir.mkdir()
    for name in ("pyside6-uic", "pyside6-odd name", "python3"):
        (bin_dir / name).touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "pyside6-keep").touch()
    (tmp_path / "site pk" / "designer").touch()  # next to PySide6, not inside it

    subprocess.run([str(DROP_GPL_QT), str(pyside), ""], check=True)  # empty BIN_DIR: skipped
    assert sorted(p.name for p in bin_dir.iterdir()) == [
        "pyside6-odd name",
        "pyside6-uic",
        "python3",
    ]
    assert not (pyside / "Qt/libexec/rcc").exists()
    assert (pyside / "Qt/libexec/helper.sh").exists()
    subprocess.run([str(DROP_GPL_QT), str(pyside), str(bin_dir)], check=True)
    subprocess.run([str(DROP_GPL_QT), str(pyside), str(bin_dir)], check=True)  # idempotent
    assert [p.name for p in bin_dir.iterdir()] == ["python3"]
    assert (outside / "pyside6-keep").exists()
    assert (tmp_path / "site pk" / "designer").exists()


def test_linux_notice_paths_match_the_appimage_python() -> None:
    """The AppImage paths the notice names follow the recipe's Python version."""
    version = re.search(r"^PY_VERSION=(\S+)$", BUILD.read_text(encoding="utf-8"), re.M)
    assert version
    v = version.group(1)
    notice = (ROOT / "packaging/linux/NOTICE.txt").read_text(encoding="utf-8")
    assert f"opt/python{v}/lib/python{v}/site-packages/" in notice
    assert f"opt/python{v}/lib/python{v}/LICENSE.txt" in notice
    assert re.findall(r"python3\.\d+", notice) == [f"python{v}"] * len(
        re.findall(r"python3\.\d+", notice)
    )


# --- browser extension shipped with the app (FT2.9) -------------------------------------------


def test_the_extension_ships_inside_the_package() -> None:
    """The wheel puts extension/ into the package (Flatpak and AppImage pip-install that wheel);
    a source checkout finds the repository's folder."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force == {"extension": "chromecastplaylist/extension"}
    assert shipped_extension_dir() == ROOT / "extension"
    module = json.loads(MANIFEST.read_text(encoding="utf-8"))["modules"][-1]
    assert "extension" not in module["sources"][0]["skip"]


def test_install_extension_copies_only_changed_files(tmp_path: Path) -> None:
    source = tmp_path / "src"
    (source / "icons").mkdir(parents=True)
    (source / "manifest.json").write_text("{}")
    (source / "icons" / "a.png").write_bytes(b"png")
    target = tmp_path / "data" / "extension"
    assert install_extension(source, target) == target
    assert (target / "icons" / "a.png").read_bytes() == b"png"
    (target / "old.js").write_text("stays")  # files no longer shipped are left alone
    (source / "icons" / "a.png").write_bytes(b"png2")
    (target / "manifest.json").touch()
    stamp = (target / "manifest.json").stat().st_mtime_ns
    assert install_extension(source, target) == target
    assert (target / "icons" / "a.png").read_bytes() == b"png2"
    assert (target / "manifest.json").stat().st_mtime_ns == stamp  # same bytes: not rewritten
    assert (target / "old.js").read_text() == "stays"


def test_install_extension_defaults_to_the_data_dir() -> None:
    from chromecastplaylist.core import paths

    target = install_extension()
    assert target == paths.data_dir() / "extension"
    for name in ("manifest.json", "popup.html", "help.html", "icons/app-16.png"):
        assert (target / name).read_bytes() == (ROOT / "extension" / name).read_bytes()


def test_install_extension_failures_return_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    assert install_extension(ROOT / "extension", blocker / "extension") is None
    monkeypatch.setattr(packaging, "shipped_extension_dir", lambda: None)
    assert install_extension(target=tmp_path / "x") is None
    assert not (tmp_path / "x").exists()
    assert str(tmp_path) not in caplog.text  # no path in the log


def test_install_extension_keeps_user_files_and_recreates_a_deleted_copy(tmp_path: Path) -> None:
    """The copy never deletes: a user's own file in the folder survives, a changed shipped file
    is put back, and a folder the user removed comes back on the next call."""
    target = tmp_path / "data" / "extension"
    (target / "notes").mkdir(parents=True)
    (target / "notes" / "mine.txt").write_text("keep me")
    (target / "popup.js").write_text("edited by the user")
    assert install_extension(ROOT / "extension", target) == target
    assert (target / "notes" / "mine.txt").read_text() == "keep me"
    assert (target / "popup.js").read_bytes() == (ROOT / "extension" / "popup.js").read_bytes()
    shutil.rmtree(target)
    assert install_extension(ROOT / "extension", target) == target
    assert (target / "manifest.json").is_file()


def test_install_extension_replaces_a_symlinked_file_instead_of_writing_through(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.js"
    outside.write_text("not ours")
    target = tmp_path / "extension"
    target.mkdir()
    (target / "popup.js").symlink_to(outside)
    assert install_extension(ROOT / "extension", target) == target
    assert outside.read_text() == "not ours"
    assert not (target / "popup.js").is_symlink()
    assert (target / "popup.js").read_bytes() == (ROOT / "extension" / "popup.js").read_bytes()


def test_install_extension_heals_an_interrupted_copy_and_survives_a_concurrent_one(
    tmp_path: Path,
) -> None:
    """FT2.9 D1: the start-up copy is a daemon thread that may die mid-copy (quit) and may race
    the Settings tab copy. A truncated file and a file unlinked before its write are both put
    back on the next call, and copies running at once leave the shipped bytes."""
    import threading

    source = ROOT / "extension"
    shipped = {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    target = tmp_path / "extension"
    assert install_extension(source, target) == target
    (target / "popup.js").write_bytes(shipped[Path("popup.js")][:10])  # cut mid-write
    (target / "manifest.json").unlink()  # unlinked, never rewritten
    assert install_extension(source, target) == target
    assert {rel: (target / rel).read_bytes() for rel in shipped} == shipped
    for _ in range(20):  # D4: a race lost 1 call in 5 before the lock
        for rel in shipped:
            (target / rel).write_bytes(b"old")
        results: list[Path | None] = []
        threads = [
            threading.Thread(target=lambda r=results: r.append(install_extension(source, target)))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        # Copies are serialised: every caller gets the folder, none sees a rival's unlink.
        assert results == [target] * 4
        assert {rel: (target / rel).read_bytes() for rel in shipped} == shipped


def test_install_extension_waits_for_a_running_copy_and_releases_the_lock_on_failure(
    tmp_path: Path,
) -> None:
    """FT2.9 D4: a Settings tab copy shown while the start-up copy holds the lock waits and
    then returns the folder; a failed copy releases the lock, so the next call cannot hang."""
    import threading

    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    assert install_extension(ROOT / "extension", blocker / "extension") is None
    assert packaging._install_lock.acquire(timeout=1)  # released by the failed call
    target = tmp_path / "extension"
    results: list[Path | None] = []
    waiter = threading.Thread(target=lambda: results.append(install_extension(target=target)))
    try:
        waiter.start()
        waiter.join(0.2)
        assert waiter.is_alive() and not results  # waits for the holder
    finally:
        packaging._install_lock.release()
    waiter.join(10)
    assert results == [target]
