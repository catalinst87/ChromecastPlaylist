"""M7.11: the web remote's static shell (``web/static``), checked without a browser.

Served files and their types, CSP-safe markup (no inline script or style), theme script first,
local assets only, components.css uses tokens only, the PWA manifest and icons, no service
worker, and the icon sprite in sync with ``ui/theme/icons`` (``scripts/make_web_assets.py``).
The browser behaviour is in ``test_web_shell_browser.py`` (``-m web``).
"""

import json
import re
import struct
from collections.abc import AsyncIterator
from html.parser import HTMLParser
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.web.server import CSP, STATIC_DIR, create_app
from script_modules import load_script

INDEX = STATIC_DIR / "index.html"
JS = sorted((STATIC_DIR / "js").glob("*.js"))
TEXT_ASSETS = [INDEX, STATIC_DIR / "manifest.webmanifest", *JS, *(STATIC_DIR / "css").glob("*.css")]


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None], bool]] = []  # (tag, attrs, in head)
        self.inline_script = False
        self._head = False
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "head":
            self._head = True
        self.tags.append((tag, dict(attrs), self._head))
        self._in_script = tag == "script"

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._head = False
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline_script = True


def _parsed() -> _Tags:
    p = _Tags()
    p.feed(INDEX.read_text(encoding="utf-8"))
    return p


@pytest.fixture
async def client() -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app())) as cl:
        yield cl


@pytest.mark.parametrize(
    ("path", "ctype"),
    [
        ("/", "text/html"),
        ("/static/js/app.js", "text/javascript"),
        ("/static/js/theme.js", "text/javascript"),
        ("/static/js/store.js", "text/javascript"),
        ("/static/js/ws.js", "text/javascript"),
        ("/static/js/api.js", "text/javascript"),
        ("/static/js/power.js", "text/javascript"),
        ("/static/js/strings.js", "text/javascript"),
        ("/static/css/components.css", "text/css"),
        ("/static/manifest.webmanifest", "application/manifest+json"),
        ("/static/icons.svg", "image/svg+xml"),
        ("/static/icons/app-192.png", "image/png"),
        ("/static/icons/app-512.png", "image/png"),
        ("/static/icons/app-maskable-512.png", "image/png"),
        ("/static/icons/favicon-16.png", "image/png"),
        ("/static/icons/favicon-32.png", "image/png"),
        ("/static/icons/apple-touch-icon.png", "image/png"),
    ],
)
async def test_shell_files_are_served_public_with_their_type(
    client: TestClient, path: str, ctype: str
) -> None:
    r = await client.get(path)  # no session: the login page must load
    assert r.status == 200
    assert r.content_type == ctype
    assert r.headers["Content-Security-Policy"] == CSP
    assert r.headers["Cache-Control"] == "no-cache"
    assert "Access-Control-Allow-Origin" not in r.headers


def test_index_has_no_inline_script_style_or_handlers() -> None:
    text = INDEX.read_text(encoding="utf-8")
    p = _parsed()
    assert not p.inline_script
    assert not re.search(r"<style\b", text)
    for tag, attrs, _ in p.tags:
        assert "style" not in attrs, tag
        assert not any(a.startswith("on") for a in attrs), (tag, attrs)
        if tag == "script":
            assert attrs.get("src", "").startswith("/static/js/")


def test_theme_script_runs_first_and_blocking() -> None:
    """No flash (7): theme.js is a classic script in <head> before every stylesheet."""
    head = [(t, a) for t, a, in_head in _parsed().tags if in_head and t in ("script", "link")]
    first = next(i for i, (t, a) in enumerate(head) if t == "script")
    assert head[first][1]["src"] == "/static/js/theme.js"
    assert "type" not in head[first][1] and "defer" not in head[first][1]
    assert "async" not in head[first][1]
    sheets = [i for i, (t, a) in enumerate(head) if a.get("rel") == "stylesheet"]
    assert sheets and first < min(sheets)
    app = [a for t, a in head if t == "script" and a["src"] == "/static/js/app.js"]
    assert app == [{"type": "module", "src": "/static/js/app.js"}]


def test_assets_are_local_only() -> None:
    url = re.compile(r"(?:https?:)?//[a-z0-9.-]+\.[a-z]{2,}", re.I)
    for path in [*TEXT_ASSETS, STATIC_DIR / "icons.svg"]:
        text = path.read_text(encoding="utf-8").replace("http://www.w3.org/2000/svg", "")
        if path.name == "strings.js":
            # Confirmed About external link (M11.28), not a fetched asset.
            text = text.replace("https://github.com/catalinst87/ChromecastPlaylist", "")
        assert not url.search(text), path
        assert "@import" not in text, path


def test_components_css_uses_tokens_only() -> None:
    css = (STATIC_DIR / "css" / "components.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", css)
    # relative colour from a token (FT2.8 default poster, design 4.3a) is derived, not a literal
    assert not re.search(r"\b(rgb|hsl)a?\((?!from var\(--)", css)
    # ...but only there: the accent token's own hue turned by --ws-h (design 4.3a), so the
    # exception cannot hide a literal colour written as hsl(from var(--x) 0 100% 50%) elsewhere
    relative = [rule for rule in css.split("}") if re.search(r"\b(rgb|hsl)a?\(from", rule)]
    assert relative, "the default poster gradient moved; update this check"
    for rule in relative:
        assert rule.lstrip().startswith(".ws-poster--default {"), rule
        calls = re.findall(r"\b(?:rgb|hsl)a?\(from (var\(--[\w-]+\)) ([^ )]+)", rule)
        assert calls and all(var == "var(--accent)" for var, _ in calls), rule
        assert all("--ws-h" in hue for _, hue in calls), rule
        assert "--ws-h: calc(h + " in rule  # the hue stays the token's
    assert "backdrop-filter" not in css  # 2.4: only the base materials blur


def test_no_service_worker() -> None:
    """M7.11.3: nothing caches API calls; v1 has no service worker at all (web-ui.md 11)."""
    for path in JS:
        assert "serviceWorker" not in path.read_text(encoding="utf-8"), path
    assert not list(STATIC_DIR.rglob("*sw*.js"))


def _png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR"
    w, h = struct.unpack(">II", data[16:24])
    return w, h


def test_manifest_is_installable_and_icons_exist() -> None:
    m = json.loads((STATIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert m["name"] == "ChromecastPlaylist" and m["short_name"] == "Cast Remote"
    assert (m["start_url"], m["scope"], m["display"]) == ("/", "/", "standalone")
    assert m["theme_color"] == m["background_color"] == "#07111c"
    purposes = set()
    for icon in m["icons"]:
        assert icon["src"].startswith("/static/icons/")
        path = STATIC_DIR / icon["src"].removeprefix("/static/")
        w, h = _png_size(path)
        assert icon["sizes"] == f"{w}x{h}" and icon["type"] == "image/png"
        purposes.add((icon["purpose"], w))
    assert {("any", 192), ("any", 512), ("maskable", 512)} <= purposes
    links = {a.get("rel"): a.get("href") for t, a, _ in _parsed().tags if t == "link"}
    assert links["manifest"] == "/static/manifest.webmanifest"


def test_sprite_matches_the_desktop_icons_and_covers_every_use() -> None:
    sprite = (STATIC_DIR / "icons.svg").read_text(encoding="utf-8")
    assert sprite == load_script("make_web_assets").sprite_text(), (
        "run: uv run python scripts/make_web_assets.py"
    )
    ids = set(re.findall(r'<symbol id="([^"]+)"', sprite))
    used = set(re.findall(r"/static/icons\.svg#([\w-]+)", INDEX.read_text(encoding="utf-8")))
    assert used and used <= ids
