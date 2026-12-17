"""M9.2: Windows bundle recipe (PyInstaller spec, Inno Setup script) and the ffmpeg build check.

Nothing is built here (no Windows): the spec runs against a fake PyInstaller, the installer script
is checked as text, and the ffmpeg check runs against canned output and the local ffmpeg.
"""

import os
import re
import runpy
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core.net import DEFAULT_PORT_RANGE
from chromecastplaylist.core.settings import DEFAULT_WEB_PORT
from script_modules import load_script

ROOT = Path(__file__).resolve().parent.parent
WIN = ROOT / "packaging" / "windows"
ISS = WIN / "chromecastplaylist.iss"
SPEC = WIN / "chromecastplaylist.spec"

check = load_script("check_ffmpeg_build")

GOOD_VERSION = "ffmpeg version 7.1 Copyright\nconfiguration: --enable-gpl --enable-version3 --enable-libass --enable-libzimg --enable-libx264\n"  # noqa: E501
PROBE_VERSION = "ffprobe version 7.1 Copyright\n"
FILTERS = """Filters:
  T.. = Timeline support
  ... = Source or sink filter
 ... ass               V->V       Render ASS subtitles onto input video using the libass library.
 ... subtitles         V->V       Render text subtitles onto input video using the libass library.
 .SC zscale            V->V       Apply resizing, colorspace and bit depth conversion.
"""
ENCODERS = """Encoders:
 V..... = Video
 ------
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
"""


# --- ffmpeg build check ---------------------------------------------------------------------


def test_good_build_has_no_problems() -> None:
    assert check.problems(GOOD_VERSION, PROBE_VERSION, FILTERS, ENCODERS) == []


@pytest.mark.parametrize(
    ("version", "probe", "filters", "encoders", "expected"),
    [
        (
            GOOD_VERSION,
            PROBE_VERSION,
            FILTERS.replace(" subtitles ", " other "),
            ENCODERS,
            ["filter subtitles missing (needs libass)"],
        ),
        (
            GOOD_VERSION,
            PROBE_VERSION,
            FILTERS.replace("zscale", "scale"),
            ENCODERS,
            ["filter zscale missing (needs libzimg)"],
        ),
        (
            GOOD_VERSION,
            PROBE_VERSION,
            FILTERS,
            ENCODERS.replace("libx264 ", "libopenh264 "),
            ["encoder libx264 missing (needs libx264)"],
        ),
        ("", PROBE_VERSION, FILTERS, ENCODERS, ["ffmpeg: no version banner (not ffmpeg?)"]),
        (
            GOOD_VERSION,
            "ffprobe version 4.3.1\n",
            FILTERS,
            ENCODERS,
            ["ffprobe: version 4.3.1 is older than (4, 4)"],
        ),
        (
            "ffmpeg version 7.1\nconfiguration: --enable-gpl --enable-nonfree\n",
            PROBE_VERSION,
            FILTERS,
            ENCODERS,
            ["build uses --enable-nonfree: it may not be redistributed"],
        ),
    ],
)
def test_problems(
    version: str, probe: str, filters: str, encoders: str, expected: list[str]
) -> None:
    assert check.problems(version, probe, filters, encoders) == expected


def test_legend_rows_and_names_in_descriptions_are_not_filters() -> None:
    # "libass" appears in a description and "=" rows are the legend: neither is a filter name.
    assert check.listed_names(FILTERS) == {"ass", "subtitles", "zscale"}
    assert check.listed_names("Filters:\n  T.. = Timeline support\n") == set()


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (["--enable-gpl", "--enable-version3"], "GPL v3"),
        (["--enable-gpl"], "GPL v2+"),
        (["--enable-version3"], "LGPL v3"),
        ([], "LGPL v2.1+"),
        (["--enable-gpl", "--enable-nonfree"], "nonfree (not redistributable)"),
    ],
)
def test_licence(flags: list[str], expected: str) -> None:
    assert check.licence(flags) == expected


def test_configuration_line() -> None:
    assert check.configuration(GOOD_VERSION)[:2] == ["--enable-gpl", "--enable-version3"]
    assert check.configuration("ffmpeg version 7.1\n") == []


def test_missing_tool_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    missing = str(tmp_path / "nope")
    assert check.main(["--ffmpeg", missing, "--ffprobe", missing]) == 1
    out = capsys.readouterr().out
    assert "licence: unknown" in out and "not ok" in out and str(tmp_path) not in out


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no local ffmpeg")
def test_local_ffmpeg_runs_through_the_check(capsys: pytest.CaptureFixture[str]) -> None:
    code = check.main([])
    out = capsys.readouterr().out
    assert "ffmpeg version:" in out and "licence:" in out
    assert code == (0 if out.rstrip().endswith("ok: build has everything the app needs") else 1)


# --- Inno Setup script ----------------------------------------------------------------------


def iss_text() -> str:
    return ISS.read_text(encoding="utf-8")


def iss_define(name: str) -> str:
    match = re.search(rf"^#define {name} (.+)$", iss_text(), re.MULTILINE)
    assert match, name
    return match.group(1).strip()


def iss_section(name: str) -> list[str]:
    match = re.search(rf"^\[{name}\]\n(.*?)(?=^\[|\Z)", iss_text(), re.MULTILINE | re.DOTALL)
    assert match, name
    return [ln for ln in match.group(1).splitlines() if ln.strip() and not ln.startswith(";")]


def test_installer_ports_match_the_code_defaults() -> None:
    assert int(iss_define("MediaPortFirst")) == DEFAULT_PORT_RANGE.first
    assert int(iss_define("MediaPortLast")) == DEFAULT_PORT_RANGE.last
    assert int(iss_define("WebPort")) == DEFAULT_WEB_PORT


def test_firewall_rules_use_the_port_defines_and_lan_scope() -> None:
    run = iss_section("Run")
    adds = [ln for ln in run if "add rule" in ln]
    assert len(adds) == 2
    media, web = adds
    assert "{#MediaRule}" in media and "localport={#MediaPorts}" in media
    assert "{#WebRule}" in web and "localport={#WebPort}" in web
    for line in adds:
        assert "dir=in action=allow protocol=TCP" in line and "{#RuleScope}" in line
        assert "Tasks: firewall" in line and "runhidden" in line
    assert iss_define("RuleScope") == '"profile=private,domain remoteip=localsubnet"'
    assert "public" not in iss_define("RuleScope")
    # Each add follows a delete of the same rule (reinstall does not duplicate).
    for rule in ("{#MediaRule}", "{#WebRule}"):
        index = next(i for i, ln in enumerate(run) if "add rule" in ln and rule in ln)
        assert "delete rule" in run[index - 1] and rule in run[index - 1]
    uninstall = iss_section("UninstallRun")
    for rule in ("{#MediaRule}", "{#WebRule}"):
        assert any("delete rule" in ln and rule in ln for ln in uninstall)
    assert all(
        "{sys}\\netsh.exe" in ln for ln in [*uninstall, *(ln for ln in run if "netsh" in ln)]
    )


def test_media_port_define_is_a_single_port_or_range() -> None:
    text = iss_text()
    assert "#if MediaPortFirst == MediaPortLast" in text
    assert '#define MediaPorts Str(MediaPortFirst) + "-" + Str(MediaPortLast)' in text


def test_longpaths_task_is_optional_unticked_and_explained() -> None:
    tasks = [ln for ln in iss_section("Tasks") if ln.startswith('Name: "longpaths"')]
    assert len(tasks) == 1
    task = tasks[0]
    assert task.rstrip().endswith("Flags: unchecked")
    assert "LongPathsEnabled" in task and "260 characters" in task
    # The task is the only way the value is written, and uninstall leaves it alone.
    registry = iss_section("Registry")
    assert registry == [
        'Root: HKLM; Subkey: "SYSTEM\\CurrentControlSet\\Control\\FileSystem"; ValueType: dword; '
        'ValueName: "LongPathsEnabled"; ValueData: 1; Tasks: longpaths'
    ]
    for section in ("Run", "UninstallRun", "Files"):
        assert "LongPathsEnabled" not in "\n".join(iss_section(section))


def test_firewall_task_is_ticked_by_default() -> None:
    task = next(ln for ln in iss_section("Tasks") if ln.startswith('Name: "firewall"'))
    assert "Flags:" not in task


def test_installer_settings_and_source_paths() -> None:
    setup = iss_section("Setup")
    assert "PrivilegesRequired=admin" in setup
    assert "ArchitecturesInstallIn64BitMode=x64compatible" in setup
    for line in setup:
        key, _, value = line.partition("=")
        if key in ("LicenseFile", "SetupIconFile"):
            assert (WIN / value.replace("\\", "/")).resolve().is_file(), line
    assert iss_define("BuildDir") == '"..\\..\\dist\\ChromecastPlaylist"'


# --- PyInstaller spec (run against a fake PyInstaller) -------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.calls: dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]] = {}

    def factory(self, name: str) -> Any:
        def make(*args: Any, **kwargs: Any) -> Any:
            self.calls.setdefault(name, []).append((args, kwargs))
            return types.SimpleNamespace(
                pure=[],
                scripts=[],
                binaries=kwargs.get("binaries", []),
                datas=kwargs.get("datas", []),
                args=args,
                kwargs=kwargs,
            )

        return make


SUBMODULES = [
    "chromecastplaylist.cli",
    "chromecastplaylist.mpris",
    "chromecastplaylist.app",
    "winrt.windows.media",
]


def run_spec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ffmpeg_dir: Path | None) -> _Recorder:
    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_data_files = lambda package: []  # type: ignore[attr-defined]
    hooks.copy_metadata = lambda package, recursive=False: []  # type: ignore[attr-defined]
    hooks.collect_submodules = (  # type: ignore[attr-defined]
        lambda package, filter=None: [
            m for m in SUBMODULES if m.startswith(package + ".") and (filter is None or filter(m))
        ]
    )
    for name in ("PyInstaller", "PyInstaller.utils"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", hooks)
    if ffmpeg_dir is None:
        monkeypatch.delenv("FFMPEG_DIR", raising=False)
    else:
        monkeypatch.setenv("FFMPEG_DIR", str(ffmpeg_dir))
    rec = _Recorder()
    namespace = {n: rec.factory(n) for n in ("Analysis", "PYZ", "EXE", "COLLECT")}
    namespace |= {"SPECPATH": str(WIN), "workpath": str(tmp_path / "work")}
    runpy.run_path(str(SPEC), init_globals=namespace)
    return rec


def fake_ffmpeg(folder: Path, *, licence: bool = True) -> Path:
    folder.mkdir(parents=True)
    for tool in ("ffmpeg.exe", "ffprobe.exe"):
        exe = folder / tool
        exe.write_text("#!/bin/sh\necho 'ffmpeg version 7.1'\necho 'configuration: --enable-gpl'\n")
        exe.chmod(0o755)
    if licence:
        (folder.parent / "LICENSE.txt").write_text("GPL\n")
    return folder


@pytest.mark.skipif(os.name != "posix", reason="the fake ffmpeg.exe is a shell script")
def test_spec_bundles_ffmpeg_licences_and_two_programs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ffmpeg_dir = fake_ffmpeg(tmp_path / "ffmpeg" / "bin")
    rec = run_spec(monkeypatch, tmp_path, ffmpeg_dir)
    ((analysis_args, analysis),) = rec.calls["Analysis"]
    assert analysis["binaries"] == [
        (str(ffmpeg_dir / "ffmpeg.exe"), "ffmpeg"),
        (str(ffmpeg_dir / "ffprobe.exe"), "ffmpeg"),
    ]
    datas = analysis["datas"]
    for source, _dest in datas:
        assert Path(source).is_file(), source
    by_dest = {(Path(s).name, d) for s, d in datas}
    for name in ("LICENSE", "THIRD_PARTY.md", "NOTICE.txt", "LGPL-3.0.txt", "GPL-3.0.txt"):
        assert (name, "licenses") in by_dest
    assert ("LICENSE.txt", "licenses/ffmpeg") in by_dest
    assert ("ffmpeg-version.txt", "licenses/ffmpeg") in by_dest
    # the browser extension sits where core/packaging.shipped_extension_dir looks (FT2.9)
    assert ("manifest.json", "chromecastplaylist/extension") in by_dest
    assert ("app-16.png", "chromecastplaylist/extension/icons") in by_dest
    version = (tmp_path / "work" / "ffmpeg-version.txt").read_text(encoding="utf-8")
    assert "ffmpeg version 7.1" in version and "--enable-gpl" in version
    assert "chromecastplaylist.mpris" not in analysis["hiddenimports"]
    assert "chromecastplaylist.cli" in analysis["hiddenimports"]
    assert "winrt.windows.media" in analysis["hiddenimports"]  # SMTC binding, imported by name
    assert [Path(h).name for h in analysis["runtime_hooks"]] == ["rth_bundled_ffmpeg.py"]
    for script in [*analysis["runtime_hooks"], *analysis_args[0]]:
        assert Path(script).is_file()
    # One-folder build: both programs leave the DLLs to COLLECT (replaceable Qt libraries).
    exes = [kwargs for _, kwargs in rec.calls["EXE"]]
    assert {(e["name"], e["console"]) for e in exes} == {
        ("ChromecastPlaylist", False),
        ("chromecastplaylist-cli", True),
    }
    for exe in exes:
        assert exe["exclude_binaries"] is True and exe["upx"] is False
        assert Path(exe["icon"]).is_file()
    assert len(rec.calls["COLLECT"]) == 1


@pytest.mark.parametrize("case", ["no_env", "no_ffprobe", "no_licence"])
def test_spec_refuses_an_incomplete_ffmpeg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    ffmpeg_dir = fake_ffmpeg(tmp_path / "ffmpeg" / "bin", licence=case != "no_licence")
    if case == "no_ffprobe":
        (ffmpeg_dir / "ffprobe.exe").unlink()
    with pytest.raises(SystemExit):
        run_spec(monkeypatch, tmp_path, None if case == "no_env" else ffmpeg_dir)
    assert not (tmp_path / "work" / "ffmpeg-version.txt").exists() or case == "no_licence"


# --- runtime hook, launcher, licence files --------------------------------------------------


@pytest.mark.parametrize("bundled", [True, False])
def test_runtime_hook_puts_bundled_ffmpeg_first_on_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bundled: bool
) -> None:
    if bundled:
        (tmp_path / "ffmpeg").mkdir()
        (tmp_path / "ffmpeg" / "ffmpeg.exe").write_bytes(b"")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    runpy.run_path(str(WIN / "rth_bundled_ffmpeg.py"))
    expected = [str(tmp_path / "ffmpeg"), "/usr/bin"] if bundled else ["/usr/bin"]
    assert os.environ["PATH"].split(os.pathsep) == expected


def test_launcher_runs_the_cli_main() -> None:
    text = (WIN / "launcher.py").read_text(encoding="utf-8")
    assert "from chromecastplaylist.cli import main" in text and "sys.exit(main())" in text


def test_licence_texts_and_notice() -> None:
    assert (
        (WIN / "licenses" / "LGPL-3.0.txt")
        .read_text()
        .lstrip()
        .startswith("GNU LESSER GENERAL PUBLIC LICENSE")
    )
    assert (
        (WIN / "licenses" / "GPL-3.0.txt")
        .read_text()
        .lstrip()
        .startswith("GNU GENERAL PUBLIC LICENSE")
    )
    notice = (WIN / "NOTICE.txt").read_text(encoding="utf-8")
    assert "Source offer" in notice and "replaceable" in notice and "three years" in notice


def test_build_script_checks_ffmpeg_before_building_and_downloads_nothing() -> None:
    script = (WIN / "build-windows.ps1").read_text(encoding="utf-8")
    assert script.index("check_ffmpeg_build.py") < script.index("pyinstaller")
    assert "chromecastplaylist.spec" in script and "chromecastplaylist.iss" in script
    assert not re.search(r"Invoke-WebRequest|curl|wget|Start-BitsTransfer", script)


# --- tester additions (M9.2): failure paths ---------------------------------------------------


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


@pytest.mark.skipif(os.name != "posix", reason="shell-script fake tools")
def test_check_script_hanging_and_failing_tools_give_exit_1_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(check, "TIMEOUT_S", 0.5)
    hang = _script(tmp_path / "hang", "exec sleep 30")
    assert check.main(["--ffmpeg", hang, "--ffprobe", hang]) == 1
    assert "MISSING" in capsys.readouterr().out
    bad = _script(tmp_path / "bad", "echo 'ffmpeg version 7.1'; exit 3")
    assert check.main(["--ffmpeg", bad, "--ffprobe", bad]) == 1


def test_check_script_old_ffprobe_and_nonfree_fail() -> None:
    old = "ffprobe version 4.3.1 Copyright\n"
    assert any("ffprobe" in p for p in check.problems(GOOD_VERSION, old, FILTERS, ENCODERS))
    nonfree = GOOD_VERSION.replace("--enable-gpl", "--enable-gpl --enable-nonfree")
    assert any("nonfree" in p for p in check.problems(nonfree, PROBE_VERSION, FILTERS, ENCODERS))
    only_ass = FILTERS.replace(" subtitles ", " subtitlesx ")
    assert any(
        "subtitles" in p for p in check.problems(GOOD_VERSION, PROBE_VERSION, only_ass, ENCODERS)
    )


@pytest.mark.skipif(os.name != "posix", reason="the fake ffmpeg.exe is a shell script")
def test_spec_stops_on_failing_ffmpeg_and_accepts_copying_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ffmpeg_dir = fake_ffmpeg(tmp_path / "a" / "bin", licence=False)
    (ffmpeg_dir.parent / "COPYING.LGPLv2.1").write_text("x")
    rec = run_spec(monkeypatch, tmp_path, ffmpeg_dir)
    ((_, analysis),) = rec.calls["Analysis"]
    assert ("COPYING.LGPLv2.1", "licenses/ffmpeg") in {
        (Path(s).name, d) for s, d in analysis["datas"]
    }
    broken = fake_ffmpeg(tmp_path / "b" / "bin")
    _script(broken / "ffmpeg.exe", "exit 1")
    with pytest.raises(subprocess.CalledProcessError):
        run_spec(monkeypatch, tmp_path, broken)


def test_spec_rejects_empty_ffmpeg_dir_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        run_spec(monkeypatch, tmp_path, Path())


def test_runtime_hook_with_unset_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "ffmpeg").mkdir()
    (tmp_path / "ffmpeg" / "ffmpeg.exe").write_bytes(b"")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.delenv("PATH", raising=False)
    runpy.run_path(str(WIN / "rth_bundled_ffmpeg.py"))
    assert os.environ["PATH"].split(os.pathsep)[0] == str(tmp_path / "ffmpeg")


def test_iss_no_public_profile_and_uninstall_removes_both_rules() -> None:
    text = ISS.read_text(encoding="utf-8")
    assert "public" not in text.lower().replace("never public", "")
    assert "profile=private,domain remoteip=localsubnet" in text
    uninstall = "\n".join(iss_section("UninstallRun"))
    assert "{#MediaRule}" in uninstall and "{#WebRule}" in uninstall
    assert text.count("LongPathsEnabled") >= 1
    reg = iss_section("Registry")
    assert len(reg) == 1 and "Tasks: longpaths" in reg[0] and "uninsdeletevalue" not in reg[0]
