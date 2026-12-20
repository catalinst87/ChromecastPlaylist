# Linux packaging

Build ChromecastPlaylist from a source checkout and choose how to install or distribute it.

[Project README](../../README.md) · [Wheel](#wheel) · [Flatpak](#flatpak) · [AppImage](#appimage) · [Windows guide](windows.md)

| Format | FFmpeg source | Verification |
| --- | --- | --- |
| Wheel via `uv tool` or pipx | Host system | Wheel and source distribution built |
| Flatpak | Freedesktop 26.08 runtime | Built, installed, and launched offscreen |
| AppImage | Host system | Build recipe available for testing |

Run the build commands from the repository root.

## Wheel

Use [uv](https://docs.astral.sh/uv/getting-started/installation/) to build the wheel and source
distribution. On the machine running the app, install Python 3.12+ and system `ffmpeg` and
`ffprobe` 4.4 or newer. The wheel includes the app, web interface, Qt theme, and icons.

```bash
package_dir=$(mktemp -d)
uv build --out-dir "$package_dir"
uv tool install "$package_dir"/chromecastplaylist-*.whl
chromecastplaylist --version
```

For pipx, use `pipx install "$package_dir"/chromecastplaylist-*.whl` in the same shell in place
of `uv tool install`. The temporary directory keeps the wildcard limited to the newly built wheel.
For a direct install from the checkout, use `uv tool install .` or `pipx install .`.

To add a menu entry and icons after installing the app, run:

```bash
packaging/linux/install-data.sh ~/.local
```

If the terminal or desktop menu cannot find the launcher, run `uv tool update-shell` or
`pipx ensurepath`, then start a new login session.

## Flatpak

Install `flatpak` and `flatpak-builder` through your distribution. The commands below use the
same per-user installation for Flathub, the runtime, and the app.

```bash
flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Sdk//26.08 org.freedesktop.Platform//26.08
flatpak-builder --user --install --force-clean build-flatpak \
    packaging/flatpak/io.github.chromecastplaylist.ChromecastPlaylist.json
flatpak run --user io.github.chromecastplaylist.ChromecastPlaylist
```

Verify the packaged command with:

```bash
flatpak run --user io.github.chromecastplaylist.ChromecastPlaylist --version
```

The build and startup were checked with Flatpak 1.14.6 and Freedesktop SDK 26.08.4, including GUI
startup offscreen, CLI probing, MPRIS, and clean shutdown. Casting from the Flatpak still needs a
real-device check.

### Media and folder access

- The runtime supplies FFmpeg and ffprobe. The related `codecs-extra` extension normally installs
  with it and provides H.264 and HEVC decoding and the `libx264` encoder.
- WebVTT subtitles and bitmap subtitle burn-in work with the runtime. Text subtitle burn-in
  requires `libass`, and HDR-to-SDR tone mapping requires `libzimg`. If you need either feature,
  install the wheel with a system FFmpeg build that includes the required library.
- Your Videos folder is readable by default. The file chooser portal grants access to other
  files and folders that you pick. Portal paths can appear under `/run/user/`. For a library
  folder that needs direct access, grant that specific folder and add it again in Settings.
  The example grants read-only access to a folder named Media in your home directory.

```bash
flatpak override --user --filesystem="$HOME/Media:ro" io.github.chromecastplaylist.ChromecastPlaylist
```

### Manifest notes

The manifest grants local networking, Wayland with X11 fallback, DRI, IPC, and access to the
desktop tray and MPRIS services. It builds pinned MIT krb5 1.22.3 libraries for QtNetwork and
installs PySide6-Essentials. The AppStream metadata and manifest use the provisional app ID
`io.github.chromecastplaylist.ChromecastPlaylist`.

The recipe fetches Python dependencies during the build. For a Flathub submission, replace
that step with pinned build sources. [Flatpak manifest](../flatpak/io.github.chromecastplaylist.ChromecastPlaylist.json)

## AppImage

> **Verification status.** The AppImage recipe is available for testing. A build and cast with
> this package are still to be verified.

### How to build the AppImage

- Use Linux x86_64 with glibc 2.28 or newer, `uv`, `curl`, `sha256sum`, and standard shell
  utilities. Allow about 1 GB of working space.
- The script downloads and checks the SHA-256 digests of two tools and six library packages
  before using them.
  It also needs network access to install the wheel's dependencies and fetch the AppImage
  runtime if required. The build uses extraction mode, which works without FUSE.

| Build input | Pinned version | Purpose |
| --- | --- | --- |
| python-appimage | CPython 3.12.15, manylinux_2_28 x86_64 | Bundled Python |
| appimagetool | 1.9.1, x86_64 | Packs the AppImage |
| xcb-util-cursor (EPEL 8) | 0.1.3-9.el8 | `libxcb-cursor.so.0` for Qt's X11 plugin |
| xcb-util-image, xcb-util-renderutil, xcb-util (AlmaLinux 8.10) | 0.4.0-9, 0.3.9-10, 0.4.0-10 (el8) | Libraries `libxcb-cursor` uses |
| xcb-util-wm, xcb-util-keysyms (AlmaLinux 8.10) | 0.4.1-12, 0.4.0-7 (el8) | `libxcb-icccm.so.4`, `libxcb-keysyms.so.1` for Qt's X11 plugin |

```bash
packaging/appimage/build-appimage.sh
```

Qt 6.5 and newer needs `libxcb-cursor.so.0` to start on X11, and many desktops do not install
it, or the other xcb-util libraries Qt links (icccm, keysyms, image, render-util, util). The
script copies them out of the Enterprise Linux 8 RPMs (glibc 2.28 baseline, so no newer glibc is
needed) into `PySide6/Qt/lib/`, next to Qt's X11 library, with
[extract-rpm.py](../appimage/extract-rpm.py) (no `rpm2cpio` needed). Wayland sessions do not use
them.

The result is `dist/ChromecastPlaylist-<version>-x86_64.AppImage`. `CACHE_DIR` overrides the
download cache (default `build/appimage-cache/`). `WORK_DIR` overrides the scratch directory
(default `build/appimage/`). The script deletes and recreates the scratch directory at the start,
so choose a dedicated directory if you override it.

If a pinned download disappears, update the URL and SHA-256 digest together in the build
script, then clear the corresponding cached download before rebuilding. A checksum mismatch
stops the build. [AppImage build script](../appimage/build-appimage.sh)

### Verify the AppImage

Run the following from the repository root. Set `app_image` to the artifact produced by your
build and change the sample video path to a file you have.

```bash
app_image="./dist/ChromecastPlaylist-1.1.0-x86_64.AppImage"
"$app_image" --version
"$app_image" probe "$HOME/Videos/example.mp4"
"$app_image"
```

- The AppImage uses the host's `ffmpeg` and `ffprobe` from `PATH` or the FFmpeg path in Settings.
- Install FUSE 2 to launch normally, or pass `--appimage-extract-and-run` before the app arguments.
- Check the window and tray icons, confirm a second launch raises the first window, and cast a
  local video to a real Chromecast. For compatibility testing, repeat on an older x86_64 distro.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Wheel or AppImage cannot find FFmpeg | Install system `ffmpeg` and `ffprobe`, or point the app to them in **Settings → Appearance → Advanced**. |
| Flatpak is missing codecs | Install the matching extension shown below. |
| `transcode_filter_missing` | Text burn-in requires `libass`. HDR tone mapping requires `libzimg`. Use a system FFmpeg build with the required filter. |
| Flatpak cannot open a folder | Pick it through the file chooser or grant read-only access to that folder with the override above. |

```bash
flatpak install --user flathub org.freedesktop.Platform.codecs-extra//26.08-extra
```

If the Flatpak runtime installation is damaged, use `flatpak repair --user`.

## Shared desktop files

[install-data.sh](../linux/install-data.sh) installs the
[desktop entry](../../data/linux/chromecastplaylist.desktop),
[AppStream metadata](../../data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml),
and icons under `PREFIX/share`. The raster icons go into the matching hicolor size directories
up to 512 px, and the SVG goes into `hicolor/scalable/apps`. The desktop entry name also
identifies the app for Wayland and MPRIS. The Flatpak build renames it to match the Flatpak app ID.

## Licences

ChromecastPlaylist is MIT-licensed. The AppImage and the Flatpak ship the unmodified, replaceable
PySide6/Qt libraries under LGPL-3.0 and do not include FFmpeg. [install-data.sh](../linux/install-data.sh)
installs the licence material into `PREFIX/share/licenses/NAME/`: the project
[licence](../../LICENSE), [third-party notes](../../THIRD_PARTY.md), the
[Linux notice](../linux/NOTICE.txt) (Qt source location, how to replace the libraries, FFmpeg not
included) and the GPL-3.0 and LGPL-3.0 texts shared with the Windows build
(`packaging/windows/licenses/`). The Flatpak also adds the MIT krb5 notice as `krb5-NOTICE.txt`;
the AppImage adds the MIT/X11 notices of the bundled xcb-util libraries as
`xcb-util-cursor-COPYING.txt`, `xcb-util-image-COPYING.txt`, `xcb-util-renderutil-COPYING.txt`,
`xcb-util-COPYING.txt`, `xcb-util-wm-COPYING.txt` and `xcb-util-keysyms-COPYING.txt`. The
xcb-util-keysyms package ships no licence file, so the notice from its source is kept in
`packaging/appimage/licenses/`.

| Package | Licence folder |
| --- | --- |
| AppImage | `usr/share/licenses/chromecastplaylist/` (unpack with `--appimage-extract`) |
| Flatpak | `/app/share/licenses/io.github.chromecastplaylist.ChromecastPlaylist/` |

Python package licences stay in their `*.dist-info` folders in `site-packages`.

The AppImage build removes the Python runtime's GPL-3 readline and gdbm libraries (the app does not
use them), so the bundled Python has no `readline`, `dbm.gnu` or `dbm.ndbm` modules.

Both Linux recipes also run [drop-gpl-qt.sh](../linux/drop-gpl-qt.sh) on the installed PySide6
right after the pip install. It deletes the parts of the PySide6-Essentials wheel that Qt licenses
only under the GPL-3 (Qt Virtual Keyboard, Qt Wayland Compositor, Qt Lottie Animation, Qt Quick
Timeline, Qt QML Compiler: their libraries, plugins, QML folders and metatypes) and the Qt tools,
which Qt licenses under the GPL-3 with the Qt GPL exception (`designer`, `assistant`, `linguist`,
`lrelease`, `lupdate`, `svgtoqml`, `qmllint`, `qmlformat`, `qmlls`, and `rcc`, `uic`,
`qmltyperegistrar`, `qmlcachegen`, `qmlimportscanner` in `Qt/libexec/`), plus Qt Designer's
libraries (`libQt6Designer*`), the `QtDesigner` binding, the Designer plugins and the tools'
translations. Given a second argument (the `bin` folder), it also deletes the wheel's `pyside6-*`
launcher scripts there. The app uses only QtCore, QtGui, QtWidgets, QtSvg and QtNetwork and runs
no Qt tool; the xcb and Wayland client plugins stay. The script stops the build if a newer wheel
leaves a file named after one of these modules, or any program (an ELF file that is not a `.so`
or `.o`), so update its list when that happens.

## Browser extension

The wheel carries the browser extension (`extension/` in the source tree) inside the package as
`chromecastplaylist/extension`, so the wheel, the Flatpak and the AppImage all ship it without
extra build steps. The desktop app copies it to `extension/` in its data folder
(`~/.local/share/chromecastplaylist/extension`, or
`~/.var/app/io.github.chromecastplaylist.ChromecastPlaylist/data/chromecastplaylist/extension`
for the Flatpak) and shows that folder under **Settings → Web stream → Install**. Load it from
there with **Load unpacked**: a host browser cannot read the Flatpak's `/app`, and an AppImage
mount disappears when the app exits.
