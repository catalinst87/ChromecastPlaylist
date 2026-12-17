# PyInstaller spec for the Windows build (M9.2.2). Build with packaging/windows/build-windows.ps1,
# or by hand from the repository root:
#   $env:FFMPEG_DIR = "C:\path\to\ffmpeg\bin"     # holds ffmpeg.exe, ffprobe.exe and a licence file
#   uv run --with pyinstaller pyinstaller --noconfirm packaging/windows/chromecastplaylist.spec
#
# One-folder build, never one-file: the Qt/PySide6 DLLs stay separate, replaceable files (LGPL:
# users can swap them). Output: dist/ChromecastPlaylist/ with two programs sharing one bundle:
#   ChromecastPlaylist.exe      the desktop app (no console window)
#   chromecastplaylist-cli.exe  the command line (cast, serve, probe, ...), with a console
# ffmpeg.exe and ffprobe.exe go to _internal/ffmpeg/; rth_bundled_ffmpeg.py puts that folder first
# on PATH, so the app finds them (a path set in the settings still wins).
import os
import subprocess
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parents[1]  # noqa: F821 - SPECPATH is set by PyInstaller
HERE = ROOT / "packaging" / "windows"
FFMPEG_TOOLS = ("ffmpeg.exe", "ffprobe.exe")

ffmpeg_dir = Path(os.environ.get("FFMPEG_DIR", ""))
missing = [name for name in FFMPEG_TOOLS if not (ffmpeg_dir / name).is_file()]
if not os.environ.get("FFMPEG_DIR") or missing:
    raise SystemExit(f"Set FFMPEG_DIR to the folder with {' and '.join(FFMPEG_TOOLS)}")
ffmpeg_licences = [
    p for p in [*ffmpeg_dir.iterdir(), *ffmpeg_dir.parent.iterdir()]
    if p.is_file() and p.name.upper().startswith(("LICENSE", "COPYING"))
]
if not ffmpeg_licences:
    raise SystemExit("No LICENSE/COPYING file next to the ffmpeg build: it must be shipped")

# The exact version and configuration line of the shipped build (the GPL source offer names it).
version_file = Path(workpath) / "ffmpeg-version.txt"  # noqa: F821 - set by PyInstaller
version_file.parent.mkdir(parents=True, exist_ok=True)
version_file.write_text(
    subprocess.run(
        [str(ffmpeg_dir / "ffmpeg.exe"), "-hide_banner", "-version"],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout,
    encoding="utf-8",
)

binaries = [(str(ffmpeg_dir / name), "ffmpeg") for name in FFMPEG_TOOLS]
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
    *((str(p), "licenses/ffmpeg") for p in ffmpeg_licences),
    (str(version_file), "licenses/ffmpeg"),
]

a = Analysis(  # noqa: F821
    [str(HERE / "launcher.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    # The app imports its UI and command modules lazily; collect all of them except the
    # Linux-only MPRIS service (dbus-fast is not installed on Windows; app.py skips it there).
    # The SMTC binding (the `windows` extra) is imported by name in smtc.py, so list it too.
    hiddenimports=collect_submodules(
        "chromecastplaylist", filter=lambda name: name != "chromecastplaylist.mpris"
    )
    + collect_submodules("winrt"),
    runtime_hooks=[str(HERE / "rth_bundled_ffmpeg.py")],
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
