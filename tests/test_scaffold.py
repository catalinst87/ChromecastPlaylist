"""Tester-added scaffold checks for M0.1 / M11.1 (config scoping, naming, log location)."""

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import chromecastplaylist
from repo_files import ROOT, repo_files

SKILL_IDENT = re.compile(r"chromecaster-(developer|designer|tester)\b", re.IGNORECASE)


def _run(
    args: list[str], cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


# --- M0.1.3: mypy strict for core/ only ---------------------------------------------------


def _mypy_project(tmp_path: Path, subpackage: str) -> Path:
    proj = tmp_path / "proj"
    pkg = proj / "src" / "chromecastplaylist"
    (pkg / subpackage).mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / subpackage / "__init__.py").write_text("")
    (pkg / subpackage / "mod.py").write_text("def f(x):\n    return x\n")
    shutil.copy(ROOT / "pyproject.toml", proj / "pyproject.toml")
    return proj


@pytest.mark.slow
def test_mypy_is_strict_in_core(tmp_path: Path) -> None:
    proj = _mypy_project(tmp_path, "core")
    result = _run(["-m", "mypy", "--no-incremental", "--cache-dir", str(tmp_path / "c")], proj)
    assert result.returncode == 1, result.stdout
    assert "no-untyped-def" in result.stdout


@pytest.mark.slow
@pytest.mark.parametrize("subpackage", ["ui", "web"])
def test_mypy_is_not_strict_outside_core(tmp_path: Path, subpackage: str) -> None:
    proj = _mypy_project(tmp_path, subpackage)
    result = _run(["-m", "mypy", "--no-incremental", "--cache-dir", str(tmp_path / "c")], proj)
    assert result.returncode == 0, result.stdout


# Each probe: (name, source, error code expected in core/ only or None if expected everywhere).
# `helpers.py` (package root, non-strict) provides untyped objects for the call/decorator probes.
_HELPERS = "def untyped(x):\n    return x\n\n\ndef deco(f):\n    return f\n"
_PROBES: dict[str, tuple[str, str, bool]] = {
    # name: (source, error code, only_in_core)
    "untyped_def": ("def f(x):\n    return x\n", "no-untyped-def", True),
    "bare_generic": ("def f(x: list) -> list:\n    return x\n", "type-arg", True),
    "return_any": (
        "from typing import Any\n\n\ndef f(x: Any) -> int:\n    return x\n",
        "no-any-return",
        True,
    ),
    "untyped_call": (
        "from chromecastplaylist.helpers import untyped\n\n\ndef f() -> None:\n    untyped(1)\n",
        "no-untyped-call",
        True,
    ),
    "untyped_decorator": (
        "from chromecastplaylist.helpers import deco\n\n\n@deco\ndef f() -> None:\n    pass\n",
        "untyped-decorator",
        True,
    ),
    "subclass_any": (
        "from typing import Any\n\nB: Any = object\n\n\nclass C(B):\n    pass\n",
        "misc",
        True,
    ),
    "strict_equality": (
        "def f(a: int, b: str) -> bool:\n    return a == b\n",
        "comparison-overlap",
        True,
    ),
    # Global (not core-only) settings: must fail everywhere.
    "unused_ignore": ("x: int = 1  # type: ignore\n", "unused-ignore", False),
    "redundant_cast": (
        "from typing import cast\n\nx: int = cast(int, 1)\n",
        "redundant-cast",
        False,
    ),
}
_LOCATIONS = {
    "core": "core/probe_{n}.py",
    "core_deep": "core/sub/deep/probe_{n}.py",
    "ui": "ui/probe_{n}.py",
    "web": "web/probe_{n}.py",
    "root": "probe_{n}.py",
}


@pytest.mark.slow
def test_mypy_strict_scoping_matrix(tmp_path: Path) -> None:
    """Every strict-only probe errors in core (any depth, incl. core/__init__.py), nowhere else."""
    proj = tmp_path / "proj"
    pkg = proj / "src" / "chromecastplaylist"
    for sub in ("core", "core/sub", "core/sub/deep", "ui", "web"):
        (pkg / sub).mkdir(parents=True, exist_ok=True)
        (pkg / sub / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "helpers.py").write_text(_HELPERS)
    # core/__init__.py itself must be strict
    (pkg / "core" / "__init__.py").write_text("def g(x):\n    return x\n")
    for name, (src, _code, _only) in _PROBES.items():
        for loc in _LOCATIONS.values():
            (pkg / loc.format(n=name)).write_text(src)
    shutil.copy(ROOT / "pyproject.toml", proj / "pyproject.toml")
    result = _run(
        ["-m", "mypy", "--no-incremental", "--cache-dir", str(tmp_path / "c"), "--no-pretty"],
        proj,
    )
    errors: dict[str, set[str]] = {}
    for line in result.stdout.splitlines():
        m = re.match(r"(?P<file>[^:]+):\d+: error: .*\[(?P<code>[\w-]+)\]$", line)
        if m:
            errors.setdefault(m["file"].replace("\\", "/"), set()).add(m["code"])
    base = "src/chromecastplaylist/"
    assert "no-untyped-def" in errors.get(base + "core/__init__.py", set()), result.stdout
    problems: list[str] = []
    for name, (_src, code, only_core) in _PROBES.items():
        for key, loc in _LOCATIONS.items():
            got = errors.get(base + loc.format(n=name), set())
            expect_error = key.startswith("core") or not only_core
            if expect_error != (code in got):
                problems.append(f"{name}@{key}: expected_error={expect_error} got={sorted(got)}")
    # nothing outside core (other than the global-setting probes) may report errors
    for f, codes in errors.items():
        if "/core/" not in f and "probe_unused_ignore" not in f and "probe_redundant_cast" not in f:
            problems.append(f"unexpected errors outside core: {f} {sorted(codes)}")
    assert not problems, "\n".join(problems) + "\n" + result.stdout


@pytest.mark.slow
def test_mypy_no_implicit_reexport_applies_to_core_exporters_only(tmp_path: Path) -> None:
    """`no_implicit_reexport` is decided by the exporting module: core strict, ui normal."""
    proj = tmp_path / "proj"
    pkg = proj / "src" / "chromecastplaylist"
    for sub in ("core", "ui"):
        (pkg / sub).mkdir(parents=True)
        (pkg / sub / "__init__.py").write_text("")
        (pkg / sub / "exporter.py").write_text("import os\n")
    (pkg / "__init__.py").write_text("")
    (pkg / "consumer.py").write_text(
        "from chromecastplaylist.core.exporter import os as a\n"
        "from chromecastplaylist.ui.exporter import os as b\n"
        "print(a, b)\n"
    )
    shutil.copy(ROOT / "pyproject.toml", proj / "pyproject.toml")
    result = _run(["-m", "mypy", "--no-incremental", "--cache-dir", str(tmp_path / "c")], proj)
    lines = [ln for ln in result.stdout.splitlines() if "error:" in ln]
    assert len(lines) == 1, result.stdout
    assert "consumer.py:1" in lines[0] and "attr-defined" in lines[0], result.stdout


@pytest.mark.slow
def test_core_override_matches_installed_mypy_strict_flags(tmp_path: Path) -> None:
    """The explicit flag list in pyproject must equal what `mypy --strict` enables (drift guard)."""
    import tomllib

    helptext = _run(["-m", "mypy", "--help"], ROOT).stdout
    m = re.search(
        r"--strict\s+Strict mode; enables the following flags:(.*?)--disable-error-code",
        helptext,
        re.S,
    )
    assert m, "could not find the --strict section in `mypy --help`"
    strict_flags = {
        f.replace("-", "_")
        for f in re.findall(
            r"--([a-z][a-z\- ]*?)(?:,|\s*$)", re.sub(r"\s+", " ", m[1]).replace("- ", "-")
        )
    }
    strict_flags = {f.strip() for f in strict_flags if f.strip()}
    assert len(strict_flags) >= 13, strict_flags
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]
    core = next(o for o in cfg["overrides"] if "chromecastplaylist.core.*" in o["module"])
    configured = {k for k, v in core.items() if v is True} | {
        k for k, v in cfg.items() if v is True
    }
    assert not (strict_flags - configured), (
        f"strict flags missing from config: {strict_flags - configured}"
    )
    assert "strict" not in core, "per-module `strict` leaks to the whole project (T-001)"


# --- M0.1.4: pytest configuration ---------------------------------------------------------


def _pytest_in_tmp(tmp_path: Path, body: str, *extra: str) -> subprocess.CompletedProcess[str]:
    tests = tmp_path / "t"
    tests.mkdir(exist_ok=True)
    (tests / "test_x.py").write_text(body)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    return _run(
        [
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(tmp_path),
            *extra,
            str(tests),
        ],
        tmp_path,
        env,
    )


def test_default_run_deselects_device_and_runs_async_tests(tmp_path: Path) -> None:
    body = (
        "import pytest\n"
        "@pytest.mark.device\n"
        "def test_dev():\n    assert False\n"
        "@pytest.mark.slow\n@pytest.mark.gui\n@pytest.mark.web\n"
        "async def test_async():\n    assert True\n"
    )
    result = _pytest_in_tmp(tmp_path, body, "-m", "not device")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 deselected" in result.stdout


def test_default_addopts_exclude_device(tmp_path: Path) -> None:
    body = "import pytest\n@pytest.mark.device\ndef test_dev():\n    assert False\n"
    result = _pytest_in_tmp(tmp_path, body)
    assert result.returncode == 5, result.stdout  # nothing selected, so the failing test never ran
    assert "deselected" in result.stdout


def test_unknown_marker_is_an_error(tmp_path: Path) -> None:
    body = "import pytest\n@pytest.mark.bogus\ndef test_b():\n    pass\n"
    result = _pytest_in_tmp(tmp_path, body)
    assert result.returncode != 0
    assert "bogus" in result.stdout + result.stderr


# --- M0.1.5 / M11.1.2: log file location and name -----------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="XDG paths are Linux-specific")
def test_cli_writes_log_under_xdg_state_dir(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
    env["HOME"] = str(tmp_path / "home")
    env["XDG_STATE_HOME"] = str(tmp_path / "state")
    # M6.2: the window itself is not started (it would run until closed)
    start = (
        "import sys, chromecastplaylist.app as a; a._run_ui = lambda: 0; "
        "from chromecastplaylist.cli import main; sys.exit(main([]))"
    )
    result = _run(["-c", start], tmp_path, env)
    assert result.returncode == 0, result.stderr
    log = tmp_path / "state" / "chromecastplaylist" / "log" / "chromecastplaylist.log"
    assert "ChromecastPlaylist started" in log.read_text(encoding="utf-8")
    assert "ChromecastPlaylist started" in result.stderr


# --- M11.1: naming ------------------------------------------------------------------------


def _text_files(root: Path = ROOT) -> list[Path]:
    return [p for p in repo_files(root) if p.suffix not in {".pyc", ".lock"}]


_OLD_NAME_ALLOWED = (
    "docs/chromecast-player-build-plan.md",
    "docs/handoffs/",
    "docs/implementation-plan.md",  # M11.1 task text describes the rename
    "docs/decisions.md",  # rename decision entry
    "tests/test_scaffold.py",  # this file names the old name on purpose
)


def _old_name_offenders(root: Path = ROOT) -> list[str]:
    offenders: list[str] = []
    for path in _text_files(root):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(_OLD_NAME_ALLOWED):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if "chromecaster" in SKILL_IDENT.sub("", line).lower():
                offenders.append(f"{rel}:{lineno}: {line.strip()[:80]}")
    return offenders


def test_no_old_project_name_outside_documented_exclusions() -> None:
    assert _old_name_offenders() == []


def test_old_name_scan_skips_packaging_output_but_not_sources(tmp_path: Path) -> None:
    """M11.15.2: a leftover local build holding the old name does not fail the scan."""
    old = "chromecaster"
    for decoy in ("build-flatpak/files/app.py", "build/lib/x.py", ".flatpak-builder/c/y.txt"):
        (tmp_path / decoy).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / decoy).write_text(f"{old}\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ok.py").write_text("chromecastplaylist\n", encoding="utf-8")
    assert _old_name_offenders(tmp_path) == []
    # a folder named build below the root is source, not output: still scanned
    (tmp_path / "src" / "build").mkdir()
    (tmp_path / "src" / "build" / "bad.py").write_text(f"{old}\n", encoding="utf-8")
    assert _old_name_offenders(tmp_path) == [f"src/build/bad.py:1: {old}"]


def test_uv_lock_has_new_name_only() -> None:
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8").lower()
    assert 'name = "chromecastplaylist"' in lock
    assert "chromecaster" not in lock.replace("pychromecast", "").replace("chromecastplaylist", "")


def test_no_stale_old_package_dir_or_half_renamed_words() -> None:
    assert not (ROOT / "src" / "chromecaster").exists()
    assert (ROOT / "src" / "chromecastplaylist" / "__init__.py").is_file()
    for path in _text_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in {"tests/test_scaffold.py"} or rel.startswith("docs/handoffs/"):
            continue
        try:
            text = path.read_text(encoding="utf-8").lower()
        except UnicodeDecodeError:
            continue
        assert "playlistplaylist" not in text, rel


def test_agent_skills_resolve_to_existing_skill_dirs() -> None:
    agents = ROOT / ".claude" / "agents"
    if not agents.is_dir():
        pytest.skip("no .claude/agents")
    skills_root = ROOT / ".claude" / "skills"
    checked = 0
    for agent in sorted(agents.glob("*.md")):
        text = agent.read_text(encoding="utf-8")
        frontmatter = text.split("---")[1]
        match = re.search(r"^skills:\s*\n((?:\s+-\s+\S+\n?)+)", frontmatter, re.MULTILINE)
        assert match, f"{agent.name} has no skills list"
        for skill in re.findall(r"-\s+(\S+)", match.group(1)):
            if ":" in skill:  # plugin skill (plugin:skill), not a folder in this repo
                continue
            skill_md = skills_root / skill / "SKILL.md"
            assert skill_md.is_file(), f"{agent.name}: skill {skill} missing"
            assert re.search(rf"^name:\s*{re.escape(skill)}\s*$", skill_md.read_text("utf-8"), re.M)
            checked += 1
    assert checked >= 3


# ----------------------------------------------------------------------
# M11.15 tester: allow-list edges, BOM variants, logger fixture side effects, scan helper.


def test_repo_files_skips_root_build_only(tmp_path: Path) -> None:
    for d in ("build-flatpak", "build", "dist", "src/pkg/build", "src/dist", "x/.git"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "f.txt").write_text("x")
    got = {p.relative_to(tmp_path).as_posix() for p in repo_files(tmp_path)}
    assert got == {"src/pkg/build/f.txt", "src/dist/f.txt"}


# ============================================================================================
# From test_package.py
# ============================================================================================


SRC = Path(chromecastplaylist.__file__).parent


def test_py_typed_present() -> None:
    assert (SRC / "py.typed").is_file()


def test_skeleton_packages_exist() -> None:
    for name in ("core", "ui", "web"):
        assert (SRC / name / "__init__.py").is_file()
    assert (SRC / "web" / "static").is_dir()


def test_qpa_platform_is_offscreen() -> None:
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"


def test_core_does_not_import_qt_ui_or_web() -> None:
    offenders: list[str] = []
    for path in (SRC / "core").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                if n.split(".")[0] in {"PySide6", "PyQt5", "PyQt6", "shiboken6"} or n.startswith(
                    ("chromecastplaylist.ui", "chromecastplaylist.web")
                ):
                    offenders.append(f"{path.name}: {n}")
    assert offenders == []
