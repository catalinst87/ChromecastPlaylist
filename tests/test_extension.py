"""The browser extension's files (``extension/``, FT2.3): Manifest V3 with the fewest
permissions, no remote code and no build step, the shared web assets copied in sync, and the
port it calls matching the app's listener."""

import json
import re
from pathlib import Path

import pytest

from chromecastplaylist.core import extension_listener
from chromecastplaylist.core.errors import USER_TEXT
from script_modules import load_script

EXTENSION = Path(__file__).resolve().parent.parent / "extension"
SCRIPTS = sorted(EXTENSION.glob("*.js"))
PAGES = sorted(EXTENSION.glob("*.html"))


def test_manifest_is_mv3_with_only_the_permissions_it_uses() -> None:
    manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert manifest["permissions"] == ["storage", "alarms"]
    for key in (
        "host_permissions",
        "optional_permissions",
        "content_scripts",
        "externally_connectable",
        "web_accessible_resources",
        "content_security_policy",
    ):
        assert key not in manifest, key
    assert manifest["background"] == {"service_worker": "background.js", "type": "module"}
    assert manifest["action"]["default_popup"] == "popup.html"
    for path in [*manifest["icons"].values(), *manifest["action"]["default_icon"].values()]:
        assert (EXTENSION / path).is_file(), path


@pytest.mark.parametrize("path", [*SCRIPTS, *PAGES], ids=lambda p: p.name)
def test_no_remote_code_and_no_inline_script(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"\beval\s*\(|new Function\s*\(|\.innerHTML\b|importScripts", text)
    assert not re.search(r"\b(?:src|href)\s*=\s*[\"']?(?:https?:)?//", text)  # no CDN
    assert not re.search(r"\bimport\b[^;]*[\"']https?:", text)
    if path.suffix == ".html":
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text)  # inline scripts break MV3
        assert "style=" not in text


def test_the_only_address_is_the_loopback_listener() -> None:
    urls = set()
    for path in SCRIPTS:
        urls |= set(re.findall(r"\b(?:wss?|https?)://[^\s\"'`]+", path.read_text(encoding="utf-8")))
    assert urls - {"http://www.w3.org/2000/svg"} == {"ws://127.0.0.1:${APP_PORT}/ws"}


def test_the_port_matches_the_listener() -> None:
    config = (EXTENSION / "config.js").read_text(encoding="utf-8")
    assert f"APP_PORT = {extension_listener.EXTENSION_PORT};" in config
    assert extension_listener.EXTENSION_PORT not in {8765, 8010}  # web UI and media defaults


def test_the_protocol_version_matches() -> None:
    background = (EXTENSION / "background.js").read_text(encoding="utf-8")
    assert f"const PROTOCOL = {extension_listener.PROTOCOL};" in background


def test_codes_the_extension_reads_are_core_codes() -> None:
    for path in SCRIPTS:
        for code in re.findall(r"\bwebstream_[a-z_]+", path.read_text(encoding="utf-8")):
            assert code in USER_TEXT, (path.name, code)


def test_shared_web_assets_are_copied_in_sync() -> None:
    script = load_script("make_web_assets")
    for source, target in script.EXTENSION_COPIES:
        assert target.read_bytes() == source.read_bytes(), (
            f"{target.name}: run uv run python scripts/make_web_assets.py"
        )


def test_the_panel_uses_only_icons_of_the_sprite() -> None:
    sprite = (EXTENSION / "icons.svg").read_text(encoding="utf-8")
    used = set()
    for path in [*SCRIPTS, *PAGES]:
        text = path.read_text(encoding="utf-8")
        used |= set(re.findall(r"icons\.svg#i-([a-z0-9-]+)", text))
        used |= set(re.findall(r"(?:svgIcon|tile)\(\"([a-z0-9-]+)\"", text))
    assert used
    for name in used:
        assert f'id="i-{name}"' in sprite, name
