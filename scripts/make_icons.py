#!/usr/bin/env python3
"""Render the application icon rasters from the designer's SVGs in ``assets/icon/`` (M9.7).

Sources and size rules: ``docs/design/app-icon.md`` sections 3-6. Writes (all committed):

  src/chromecastplaylist/ui/theme/app-icon/
    app-{16,24,32,48,64,128,256,512,1024}.png   window/taskbar icon (small variant below 48)
    app-icon.ico                                 16-256, PNG-compressed entries (Vista+)
    app-icon-mono.svg                            tray glyph, tinted at runtime (copied as is)
  src/chromecastplaylist/web/static/icons/
    app-192.png, app-512.png                     manifest ``purpose: any`` (master)
    app-maskable-512.png                         manifest ``purpose: maskable`` (maskable SVG)
    favicon-16.png, favicon-32.png               <link rel="icon"> (small variant)
    apple-touch-icon.png                         180 px, opaque (maskable SVG)

Each size is its own render (never resampled from a bigger PNG). Qt only, no extra dependency.
Usage: ``uv run python scripts/make_icons.py``.
"""

import os
import shutil
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "assets" / "icon"
APP_DIR = ROOT / "src" / "chromecastplaylist" / "ui" / "theme" / "app-icon"
WEB_DIR = ROOT / "src" / "chromecastplaylist" / "web" / "static" / "icons"

MASTER = "app-icon.svg"
SMALL = "app-icon-small.svg"
MASKABLE = "app-icon-maskable.svg"
MONO = "app-icon-mono.svg"

APP_SIZES = (16, 24, 32, 48, 64, 128, 256, 512, 1024)
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
SMALL_MAX = 32  # app-icon.md section 4: the small variant up to 32 px, the master from 48


def source_for(size: int) -> str:
    return SMALL if size <= SMALL_MAX else MASTER


def web_targets() -> dict[str, tuple[str, int]]:
    """Web file name -> (source SVG, size)."""
    return {
        "app-192.png": (MASTER, 192),
        "app-512.png": (MASTER, 512),
        "app-maskable-512.png": (MASKABLE, 512),
        "favicon-16.png": (SMALL, 16),
        "favicon-32.png": (SMALL, 32),
        "apple-touch-icon.png": (MASKABLE, 180),
    }


def render_png(svg: Path, size: int) -> bytes:
    """One render of ``svg`` at ``size`` x ``size`` on transparent, as PNG bytes."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(str(svg))
    if not renderer.isValid():
        raise SystemExit(f"cannot render {svg}")
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise SystemExit(f"cannot encode {svg} at {size}")
    buffer.close()
    return bytes(data.data())


def ico_bytes(pngs: dict[int, bytes]) -> bytes:
    """A multi-size .ico whose entries are PNG streams (Qt's ICO writer stores one image only)."""
    sizes = sorted(pngs)
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries, blobs = b"", b""
    for size in sizes:
        blob = pngs[size]
        side = 0 if size >= 256 else size  # 0 means 256 in the directory entry
        entries += struct.pack("<BBBBHHII", side, side, 0, 0, 1, 32, len(blob), offset)
        blobs += blob
        offset += len(blob)
    return header + entries + blobs


def main() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication

    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    APP_DIR.mkdir(parents=True, exist_ok=True)
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    pngs = {size: render_png(SRC / source_for(size), size) for size in APP_SIZES}
    for size, blob in pngs.items():
        (APP_DIR / f"app-{size}.png").write_bytes(blob)
    (APP_DIR / "app-icon.ico").write_bytes(ico_bytes({s: pngs[s] for s in ICO_SIZES}))
    shutil.copyfile(SRC / MONO, APP_DIR / MONO)
    for name, (svg, size) in web_targets().items():
        (WEB_DIR / name).write_bytes(render_png(SRC / svg, size))
    print(f"wrote {len(pngs)} PNGs, app-icon.ico and {MONO} to {APP_DIR.relative_to(ROOT)}")
    print(f"wrote {len(web_targets())} web icons to {WEB_DIR.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
