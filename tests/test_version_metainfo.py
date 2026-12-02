"""App version matches the AppStream release entry and README badge; bump script tests."""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import chromecastplaylist
from script_modules import load_script

bump_version = load_script("bump_version")


def test_version_is_semver() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", chromecastplaylist.__version__)


def test_metainfo_matches_version_and_parses() -> None:
    f = Path("data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml")
    root = ET.parse(f).getroot()  # noqa: S314 - repo file
    versions = [r.get("version") for r in root.iter("release")]
    assert versions[0] == chromecastplaylist.__version__ and "0.1.0" in versions


def test_readme_badge_matches_version() -> None:
    readme = Path("README.md").read_text(encoding="utf-8")
    assert f"[![Version {chromecastplaylist.__version__}](assets/badges/version.png)]" in readme


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("patch", "1.0.6"),
        ("minor", "1.1.0"),
        ("major", "2.0.0"),
        ("3.4.5", "3.4.5"),
    ],
)
def test_resolve_version(spec: str, expected: str) -> None:
    assert bump_version.resolve_version(spec, "1.0.5") == expected


@pytest.mark.parametrize("bad", ["", "1.0", "v1.0.6", "1.0.6-rc1", "bogus"])
def test_resolve_version_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError, match=r"MAJOR\.MINOR\.PATCH"):
        bump_version.resolve_version(bad, "1.0.5")


def _seed_repo(root: Path) -> None:
    (root / "src/chromecastplaylist").mkdir(parents=True)
    (root / "src/chromecastplaylist/__init__.py").write_text(
        '"""ChromecastPlaylist."""\n\n__version__ = "1.0.5"\n', encoding="utf-8"
    )
    (root / "data/linux").mkdir(parents=True)
    (root / "data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<component>\n"
        "  <releases>\n"
        '    <release version="1.0.5" date="2026-12-01"/>\n'
        "  </releases>\n"
        "</component>\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        "[![Version 1.0.5](assets/badges/version.png)](src/chromecastplaylist/__init__.py)\n",
        encoding="utf-8",
    )
    (root / "assets/docs").mkdir(parents=True)
    (root / "assets/docs/api.md").write_text('`{"version": "1.0.5"}`\n', encoding="utf-8")
    (root / "packaging/docs").mkdir(parents=True)
    (root / "packaging/docs/linux.md").write_text(
        'app_image="./dist/ChromecastPlaylist-1.0.5-x86_64.AppImage"\n', encoding="utf-8"
    )
    (root / "packaging/windows").mkdir(parents=True)
    (root / "packaging/windows/chromecastplaylist.iss").write_text(
        ";   iscc /DAppVersion=1.0.5 packaging\\windows\\chromecastplaylist.iss\n",
        encoding="utf-8",
    )


def test_bump_updates_all_files_and_is_idempotent_on_metainfo(tmp_path: Path) -> None:
    _seed_repo(tmp_path)
    version, touched = bump_version.bump(
        "patch", root=tmp_path, release_date="2026-12-02", update_badge=False
    )
    assert version == "1.0.6"
    assert Path("src/chromecastplaylist/__init__.py") in touched
    assert Path("README.md") in touched
    assert 'version="1.0.6" date="2026-12-02"' in (
        tmp_path / "data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml"
    ).read_text(encoding="utf-8")
    assert 'version="1.0.5" date="2026-12-01"' in (
        tmp_path / "data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml"
    ).read_text(encoding="utf-8")
    assert "[![Version 1.0.6](assets/badges/version.png)]" in (tmp_path / "README.md").read_text(
        encoding="utf-8"
    )
    assert '"version": "1.0.6"' in (tmp_path / "assets/docs/api.md").read_text(encoding="utf-8")
    assert "ChromecastPlaylist-1.0.6-x86_64.AppImage" in (
        tmp_path / "packaging/docs/linux.md"
    ).read_text(encoding="utf-8")
    assert "/DAppVersion=1.0.6 " in (
        tmp_path / "packaging/windows/chromecastplaylist.iss"
    ).read_text(encoding="utf-8")

    # Re-running with the same version updates the date without duplicating the <release> entry.
    bump_version.bump("1.0.6", root=tmp_path, release_date="2026-12-03", update_badge=False)
    metainfo = tmp_path / "data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml"
    root_el = ET.parse(metainfo).getroot()  # noqa: S314 - temp test file
    releases = [(r.get("version"), r.get("date")) for r in root_el.iter("release")]
    assert releases == [("1.0.6", "2026-12-03"), ("1.0.5", "2026-12-01")]


def test_bump_renders_valid_png_badge(tmp_path: Path) -> None:
    _seed_repo(tmp_path)
    version, touched = bump_version.bump(
        "1.12.3", root=tmp_path, release_date="2026-12-02", update_badge=True
    )
    assert version == "1.12.3"
    badge = tmp_path / "assets/badges/version.png"
    assert Path("assets/badges/version.png") in touched
    assert badge.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
