# Third-party material

## Qt for Python (PySide6, shiboken6) and Qt

The desktop interface uses Qt for Python (PySide6-Essentials and shiboken6, https://pyside.org) and the Qt 6 libraries it ships (https://qt.io), under the GNU Lesser General Public License version 3 (LGPL-3.0, which refers to the GPL-3.0). They are used unmodified, as separate shared libraries that can be replaced. The Linux packages leave out the wheel's Qt modules that Qt licenses only under the GPL-3 (Qt Virtual Keyboard, Qt Wayland Compositor, Qt Lottie Animation, Qt Quick Timeline, Qt QML Compiler) and the Qt developer tools, which Qt licenses under the GPL-3 with the Qt GPL exception (Qt Designer and its libraries, Qt Assistant, Qt Linguist, lrelease, lupdate, svgtoqml, rcc, uic, qmltyperegistrar and the QML tools), with their `pyside6-*` launchers (`packaging/linux/drop-gpl-qt.sh`); the Windows build does not collect them. The release packages (AppImage, Flatpak, Windows) carry the LGPL-3.0 and GPL-3.0 texts and a notice with the source location and how to replace the libraries: `packaging/linux/NOTICE.txt` and `packaging/windows/NOTICE.txt`, texts in `packaging/windows/licenses/`. The source is available from https://download.qt.io/official_releases/QtForPython/ and https://download.qt.io/official_releases/qt/.

## XCB utility libraries (AppImage only)

The AppImage bundles `libxcb-cursor.so.0` (needed by Qt's X11 plugin since Qt 6.5) and the other xcb-util libraries Qt's X11 support uses, `libxcb-image.so.0`, `libxcb-render-util.so.0`, `libxcb-util.so.1`, `libxcb-icccm.so.4` and `libxcb-keysyms.so.1` (https://xcb.freedesktop.org), unmodified from the Enterprise Linux 8 packages xcb-util-cursor (EPEL 8), xcb-util-image, xcb-util-renderutil, xcb-util, xcb-util-wm and xcb-util-keysyms, under their MIT/X11-style licences; the package carries each copyright notice as `<package>-COPYING.txt` (`packaging/appimage/build-appimage.sh`).

## MIT Kerberos (Flatpak only)

The Flatpak builds the MIT krb5 libraries (https://kerberos.org) unmodified, under their BSD-style licence; the package carries their `NOTICE` file as `krb5-NOTICE.txt`.

## FFmpeg (not included)

No package includes FFmpeg. The app runs the user's `ffmpeg` and `ffprobe` (or the Flatpak runtime's) as separate programs; FFmpeg comes with its own licence.

## Lucide icons

Files under `src/chromecastplaylist/ui/theme/icons/` except `brand.svg`, `dot.svg` and `dot-hollow.svg` are from Lucide (lucide-static 0.460.0, https://lucide.dev), stroke width changed to 1.75. `globe-alert.svg` is derived from Lucide `globe` (the globe cut back around an added warning badge, M11.22). `tv-minimal-play.svg`, `circle-check.svg`, `shield-alert.svg`, `app-window.svg`, `mouse-pointer-click.svg` and `external-link.svg` are from Lucide 1.61.0 (same ISC licence). The web remote's sprite `src/chromecastplaylist/web/static/icons.svg` is built from the same files; the browser extension (`extension/`) carries a copy of that sprite, of the web UI's `tokens.css` and `base.css`, and of the app icon PNGs.

```
ISC License

Copyright (c) for portions of Lucide are held by Cole Bemis 2013-2022 as part of Feather (MIT). All other copyright (c) for Lucide are held by Lucide Contributors 2022.

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
```
