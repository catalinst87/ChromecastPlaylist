"""M9.7.2: the application icon rasters (``scripts/make_icons.py``), the runtime icons and the
web links. Offscreen."""

import json
import re
import struct
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PySide6.QtGui import QImage, QPalette
from PySide6.QtWidgets import QApplication

from chromecastplaylist.core.settings import Theme
from chromecastplaylist.ui.icons import app_icon, tray_icon
from chromecastplaylist.ui.theme import apply_theme
from chromecastplaylist.web.server import STATIC_DIR, create_app
from helpers.app_icon import APP_DIR
from script_modules import load_script

mi = load_script("make_icons")
WEB_DIR = STATIC_DIR / "icons"


def _rgba(image: QImage) -> tuple[int, bytes]:
    img = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return img.width(), bytes(img.constBits())[: img.width() * img.height() * 4]


def _assert_icon_png(path: Path, size: int) -> QImage:
    img = QImage(str(path))
    assert not img.isNull(), path
    assert (img.width(), img.height()) == (size, size), path
    _, data = _rgba(img)
    opaque = sum(1 for a in data[3::4] if a == 255)
    assert opaque >= 0.5 * size * size, f"{path}: mostly transparent"
    colours = {data[i : i + 3] for i in range(0, len(data), 4) if data[i + 3] == 255}
    assert len(colours) >= min(20, size), f"{path}: flat"
    return img


@pytest.mark.parametrize("size", mi.APP_SIZES)
def test_app_png_is_rendered_at_its_size_and_not_blank(size: int) -> None:
    _assert_icon_png(APP_DIR / f"app-{size}.png", size)


def test_small_sizes_use_the_small_variant() -> None:
    assert [s for s in mi.APP_SIZES if mi.source_for(s) == mi.SMALL] == [16, 24, 32]
    assert all(mi.source_for(s) == mi.MASTER for s in mi.APP_SIZES if s >= 48)


@pytest.mark.parametrize(("name", "target"), list(mi.web_targets().items()))
def test_web_icon_is_rendered_and_not_blank(name: str, target: tuple[str, int]) -> None:
    _assert_icon_png(WEB_DIR / name, target[1])


@pytest.mark.parametrize("name", ["app-maskable-512.png", "apple-touch-icon.png"])
def test_maskable_and_apple_touch_are_opaque_squares(name: str) -> None:
    _, data = _rgba(QImage(str(WEB_DIR / name)))
    assert set(data[3::4]) == {255}


def test_maskable_content_stays_inside_the_safe_zone() -> None:
    # outside the central 80 % circle only the smooth background gradient may show: no edges
    n, data = _rgba(QImage(str(WEB_DIR / "app-maskable-512.png")))
    c, safe = n / 2, 0.4 * n
    worst = 0
    for y in range(n - 1):
        for x in range(n - 1):
            if (x - c) ** 2 + (y - c) ** 2 < safe**2:
                continue
            i = (y * n + x) * 4
            for j in (i + 4, i + 4 * n):
                worst = max(worst, sum(abs(data[i + k] - data[j + k]) for k in range(3)))
    assert worst < 24


def test_ico_holds_every_size_as_png() -> None:
    data = (APP_DIR / "app-icon.ico").read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data)
    assert (reserved, kind, count) == (0, 1, len(mi.ICO_SIZES))
    for k, size in enumerate(mi.ICO_SIZES):
        w, h, _, _, planes, bpp, length, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * k)
        assert (w or 256, h or 256, planes, bpp) == (size, size, 1, 32)
        blob = data[offset : offset + length]
        assert len(blob) == length and blob[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", blob[16:24]) == (size, size)


def test_mono_glyph_is_a_copy_of_the_designer_source() -> None:
    assert (APP_DIR / mi.MONO).read_bytes() == (mi.SRC / mi.MONO).read_bytes()


def test_index_links_point_at_existing_icons_of_the_stated_size() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    links = re.findall(
        r'<link rel="(icon|apple-touch-icon)" href="([^"]+)" sizes="(\d+)x\d+"', html
    )
    assert {rel for rel, _, _ in links} == {"icon", "apple-touch-icon"}
    for _, href, size in links:
        path = STATIC_DIR / href.removeprefix("/static/")
        assert QImage(str(path)).width() == int(size), href


def test_app_icon_offers_every_size(qtbot: Any) -> None:
    sizes = {s.width() for s in app_icon().availableSizes()}
    assert set(mi.APP_SIZES) <= sizes


@pytest.mark.parametrize("theme", [Theme.DARK, Theme.LIGHT])
def test_tray_icon_is_the_mono_glyph_in_the_text_colour(qtbot: Any, theme: Theme) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    apply_theme(app, theme)
    ink = app.palette().color(QPalette.ColorRole.WindowText)
    img = tray_icon().pixmap(32, 32).toImage()
    solid = [
        img.pixelColor(x, y)
        for y in range(img.height())
        for x in range(img.width())
        if img.pixelColor(x, y).alpha() == 255
    ]
    assert len(solid) > 32  # the glyph is drawn
    for c in solid:  # premultiplied rounding: +-2 per channel
        assert (
            max(abs(c.red() - ink.red()), abs(c.green() - ink.green()), abs(c.blue() - ink.blue()))
            <= 2
        )


# ============================================================================================
# From test_app_icon_tester.py
# M9.7.3 tester additions: ICO entries decode, every icon reference resolves with 200,
# manifest keeps one maskable icon, committed rasters match a fresh render, dialog inherits icon.
# ============================================================================================


def test_every_ico_entry_decodes_to_its_size() -> None:
    data = (APP_DIR / "app-icon.ico").read_bytes()
    for k, size in enumerate(mi.ICO_SIZES):
        length, offset = struct.unpack_from("<II", data, 6 + 16 * k + 8)
        img = QImage.fromData(data[offset : offset + length], "PNG")
        assert not img.isNull() and img.width() == size == img.height()


@pytest.fixture
async def client() -> AsyncIterator[TestClient]:
    async with TestClient(TestServer(create_app())) as cl:
        yield cl


async def test_all_icon_references_resolve_and_one_maskable(client: TestClient) -> None:
    html = await (await client.get("/")).text()
    hrefs = re.findall(r'<link rel="(?:icon|apple-touch-icon|manifest)" href="([^"]+)"', html)
    manifest_href = next(h for h in hrefs if h.endswith(".webmanifest"))
    manifest = json.loads(await (await client.get(manifest_href)).text())
    srcs = [i["src"] for i in manifest["icons"]]
    assert len(hrefs) >= 4
    for path in [*hrefs, *srcs]:
        r = await client.get(path)
        assert r.status == 200, path
        if path.endswith(".png"):
            assert r.content_type == "image/png", path
            assert not QImage.fromData(await r.read(), "PNG").isNull(), path
    assert [i for i in manifest["icons"] if "maskable" in i.get("purpose", "")] == [
        i for i in manifest["icons"] if i["src"].endswith("maskable-512.png")
    ]
    assert sum("maskable" in i.get("purpose", "") for i in manifest["icons"]) == 1


def test_committed_rasters_match_a_fresh_render_closely() -> None:
    # stale PNG after an SVG edit: compare mean channel difference with a fresh render
    svg = mi.SRC / "app-icon.svg"
    fresh = QImage.fromData(mi.render_png(svg, 256), "PNG")
    old = QImage(str(APP_DIR / "app-256.png")).convertToFormat(QImage.Format.Format_ARGB32)
    fresh = fresh.convertToFormat(QImage.Format.Format_ARGB32)
    a, b = bytes(old.constBits()), bytes(fresh.constBits())
    assert len(a) == len(b)
    assert sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a) < 2
