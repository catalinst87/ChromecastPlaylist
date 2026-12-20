# PyInstaller spec for the Windows build (M9.2.2). Build with packaging/windows/build-windows.ps1,
# or by hand from the repository root:
#   uv run --with pyinstaller pyinstaller --noconfirm packaging/windows/chromecastplaylist.spec
#
# One-folder build, never one-file: the Qt/PySide6 DLLs stay separate, replaceable files (LGPL:
# users can swap them). Output: dist/ChromecastPlaylist/ with two programs sharing one bundle:
#   ChromecastPlaylist.exe      the desktop app (no console window)
#   chromecastplaylist-cli.exe  the command line (cast, serve, probe, ...), with a console
# ffmpeg is not bundled (BF8): users install it themselves (winget install Gyan.FFmpeg) or set its
# path in the settings, like the AppImage.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parents[1]  # noqa: F821 - SPECPATH is set by PyInstaller
HERE = ROOT / "packaging" / "windows"
extension = ROOT / "extension"  # the browser extension, where core/packaging.py looks (FT2.9)
datas = [
    *collect_data_files("chromecastplaylist"),  # web UI, Qt theme, icons, py.typed
    *(
        (str(p), (Path("chromecastplaylist/extension") / p.parent.relative_to(extension)).as_posix())
        for p in sorted(extension.rglob("*"))
        if p.is_file()
    ),
    # Licence texts of every bundled Python package (their dist-info folders).
    *copy_metadata("chromecastplaylist", recursive=True),
    (str(ROOT / "LICENSE"), "licenses"),
    (str(ROOT / "THIRD_PARTY.md"), "licenses"),
    (str(HERE / "NOTICE.txt"), "licenses"),
    (str(HERE / "licenses" / "LGPL-3.0.txt"), "licenses"),
    (str(HERE / "licenses" / "GPL-3.0.txt"), "licenses"),
]

a = Analysis(  # noqa: F821
    [str(HERE / "launcher.py")],
    pathex=[str(ROOT / "src")],
    datas=datas,
    # The app imports its UI and command modules lazily; collect all of them except the
    # Linux-only MPRIS service (dbus-fast is not installed on Windows; app.py skips it there).
    # The SMTC binding (the `windows` extra) is imported by name in smtc.py, so list it too.
    hiddenimports=collect_submodules(
        "chromecastplaylist", filter=lambda name: name != "chromecastplaylist.mpris"
    )
    + collect_submodules("winrt"),
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821

icon = str(ROOT / "src" / "chromecastplaylist" / "ui" / "theme" / "app-icon" / "app-icon.ico")
gui = EXE(  # noqa: F821
    pyz,
    a.scripts,
    exclude_binaries=True,
    name="ChromecastPlaylist",
    console=False,
    icon=icon,
    upx=False,
)
cli = EXE(  # noqa: F821
    pyz,
    a.scripts,
    exclude_binaries=True,
    name="chromecastplaylist-cli",
    console=True,
    icon=icon,
    upx=False,
)
COLLECT(  # noqa: F821
    gui,
    cli,
    a.binaries,
    a.datas,
    name="ChromecastPlaylist",
    upx=False,
)
