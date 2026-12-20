#!/bin/sh
# Build dist/ChromecastPlaylist-<version>-x86_64.AppImage (M9.4.1). Run from anywhere:
#   packaging/appimage/build-appimage.sh
# Needs: uv, curl, sha256sum, network. ffmpeg is NOT bundled; the AppImage runs the host ffmpeg
# (packaging/docs/linux.md).
#
# Steps: build the wheel; unpack a relocatable CPython AppImage (python-appimage project,
# manylinux_2_28, the glibc floor of the PySide6 wheels); pip-install the wheel into it; add the
# desktop file, icon and metainfo; pack with appimagetool. Downloads are pinned by sha256.
set -eu

PY_VERSION=3.12
PY_URL=https://github.com/niess/python-appimage/releases/download/python3.12/python3.12.15-cp312-cp312-manylinux_2_28_x86_64.AppImage
PY_SHA256=929ce69b45955bfc74af81fd65a65c3ad240593c99b3574466a94ebf0f987ebf
TOOL_URL=https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage
TOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
# xcb-util libraries for Qt's X11 plugin (BF13): Qt 6.5+ needs libxcb-cursor.so.0, which many X11
# desktops lack; it needs libxcb-image (-> libxcb-util) and libxcb-render-util, and Qt also links
# libxcb-icccm and libxcb-keysyms (minimal X11 systems may lack them). Core libxcb* and libX11 are
# left to the host. EL8 builds (glibc 2.28 baseline, MIT/X11 licences), from EPEL 8 (Fedora Koji)
# and AlmaLinux 8.10 AppStream.
EL8=https://repo.almalinux.org/almalinux/8.10/AppStream/x86_64/os/Packages
XCB_CURSOR_URL=https://kojipkgs.fedoraproject.org/packages/xcb-util-cursor/0.1.3/9.el8/x86_64/xcb-util-cursor-0.1.3-9.el8.x86_64.rpm
XCB_CURSOR_SHA256=06d7e9c530af88edf46bb2722fb8f4041f66f6498c68c9f3b0f151fe8b1e9f3e
XCB_IMAGE_URL=$EL8/xcb-util-image-0.4.0-9.el8.x86_64.rpm
XCB_IMAGE_SHA256=0ee8a2adaa5057990c1a5cea97e21c5adcb8c8a67a6316ebfc0c971bcb844fdf
XCB_RENDERUTIL_URL=$EL8/xcb-util-renderutil-0.3.9-10.el8.x86_64.rpm
XCB_RENDERUTIL_SHA256=7bcadad6a9f283bd3ada3536dd1d8dfc8532087e166a163ebec8fb0f6fe95f5d
XCB_UTIL_URL=$EL8/xcb-util-0.4.0-10.el8.x86_64.rpm
XCB_UTIL_SHA256=08501a7e389859410389963b625cc51290170ead96010d457f5437ba377c58da
XCB_WM_URL=$EL8/xcb-util-wm-0.4.1-12.el8.x86_64.rpm
XCB_WM_SHA256=11e8dd154a157989c73e1bf95684ca95cace2a28af19eb30e5d6a76fdacfc7f4
XCB_KEYSYMS_URL=$EL8/xcb-util-keysyms-0.4.0-7.el8.x86_64.rpm
XCB_KEYSYMS_SHA256=0802b811b584086301b94cc908e39adc08e09f86cef00e1326ac6000d80368a2

root=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
work=${WORK_DIR:-$root/build/appimage}
dist="$root/dist"
rm -rf "$work"
mkdir -p "$work" "$dist"

fetch() {  # url sha256 dest
    [ -f "$3" ] || curl -fsSL -o "$3" "$1"
    echo "$2  $3" | sha256sum -c --quiet -
    chmod +x "$3"
}
cache=${CACHE_DIR:-$root/build/appimage-cache}
mkdir -p "$cache"
fetch "$PY_URL" "$PY_SHA256" "$cache/python.AppImage"
fetch "$TOOL_URL" "$TOOL_SHA256" "$cache/appimagetool.AppImage"
fetch "$XCB_CURSOR_URL" "$XCB_CURSOR_SHA256" "$cache/xcb-util-cursor.rpm"
fetch "$XCB_IMAGE_URL" "$XCB_IMAGE_SHA256" "$cache/xcb-util-image.rpm"
fetch "$XCB_RENDERUTIL_URL" "$XCB_RENDERUTIL_SHA256" "$cache/xcb-util-renderutil.rpm"
fetch "$XCB_UTIL_URL" "$XCB_UTIL_SHA256" "$cache/xcb-util.rpm"
fetch "$XCB_WM_URL" "$XCB_WM_SHA256" "$cache/xcb-util-wm.rpm"
fetch "$XCB_KEYSYMS_URL" "$XCB_KEYSYMS_SHA256" "$cache/xcb-util-keysyms.rpm"

version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$root/src/chromecastplaylist/__init__.py")
(cd "$root" && uv build --wheel --out-dir "$work/wheel")

# Unpack the Python AppImage (no FUSE needed) and install the app into its interpreter.
(cd "$work" && "$cache/python.AppImage" --appimage-extract >/dev/null)
appdir="$work/squashfs-root"
python="$appdir/opt/python$PY_VERSION/bin/python$PY_VERSION"
"$python" -s -m pip install --no-cache-dir --no-warn-script-location "$work"/wheel/*.whl

# Drop the runtime's GPL-3 libraries (readline, gdbm) and the extension modules that load them
# (BF12): the app never imports them; dbm falls back to dbm.dumb, the REPL works without readline.
rm -f "$appdir/usr/lib/libreadline.so.7" "$appdir/usr/lib/libgdbm.so.6" \
    "$appdir/usr/lib/libgdbm_compat.so.4" \
    "$appdir/opt/python$PY_VERSION/lib/python$PY_VERSION/lib-dynload/readline.cpython-"*.so \
    "$appdir/opt/python$PY_VERSION/lib/python$PY_VERSION/lib-dynload/_gdbm.cpython-"*.so \
    "$appdir/opt/python$PY_VERSION/lib/python$PY_VERSION/lib-dynload/_dbm.cpython-"*.so
# ... and the GPL-3 Qt modules and Qt tools of the PySide6 wheel (shared with the Flatpak).
"$root/packaging/linux/drop-gpl-qt.sh" \
    "$appdir/opt/python$PY_VERSION/lib/python$PY_VERSION/site-packages/PySide6" \
    "$appdir/opt/python$PY_VERSION/bin"

# Put the xcb-util libraries next to libQt6XcbQpa (its RUNPATH is $ORIGIN, so they win over the
# host's copies and need no LD_LIBRARY_PATH that ffmpeg would inherit); their notices go with ours.
qtlib="$appdir/opt/python$PY_VERSION/lib/python$PY_VERSION/site-packages/PySide6/Qt/lib"
licences="$appdir/usr/share/licenses/chromecastplaylist"
for pkg in xcb-util-cursor:libxcb-cursor.so.0 xcb-util-image:libxcb-image.so.0 \
    xcb-util-renderutil:libxcb-render-util.so.0 xcb-util:libxcb-util.so.1 \
    xcb-util-wm:libxcb-icccm.so.4 xcb-util-keysyms:libxcb-keysyms.so.1; do
    name=${pkg%%:*} lib=${pkg#*:}
    notice="./usr/share/licenses/$name/COPYING=$licences/$name-COPYING.txt"
    [ "$name" = xcb-util-keysyms ] && notice=  # the RPM ships no COPYING; copied from the repo below
    "$python" -I "$root/packaging/appimage/extract-rpm.py" "$cache/$name.rpm" \
        "./usr/lib64/$lib.0.0=$qtlib/$lib" ${notice:+"$notice"}
done
cp "$root/packaging/appimage/licenses/xcb-util-keysyms-COPYING.txt" "$licences/"
chmod 644 "$qtlib"/libxcb-*.so.* "$licences"/xcb-util*-COPYING.txt

# Replace the Python AppImage's own metadata with ours.
rm -f "$appdir"/*.desktop "$appdir"/*.png "$appdir"/*.svg "$appdir/.DirIcon" "$appdir/AppRun"
rm -rf "$appdir/usr/share/metainfo" "$appdir/usr/share/applications" "$appdir/usr/share/icons"
"$root/packaging/linux/install-data.sh" "$appdir/usr"
# TryExec would hide the entry once integrated: the command is not on the host PATH.
grep -v '^TryExec=' "$root/data/linux/chromecastplaylist.desktop" > "$appdir/chromecastplaylist.desktop"
cp "$root/src/chromecastplaylist/ui/theme/app-icon/app-256.png" "$appdir/chromecastplaylist.png"
ln -s chromecastplaylist.png "$appdir/.DirIcon"
install -m755 "$root/packaging/appimage/AppRun" "$appdir/AppRun"

out="$dist/ChromecastPlaylist-$version-x86_64.AppImage"
ARCH=x86_64 "$cache/appimagetool.AppImage" --appimage-extract-and-run --no-appstream "$appdir" "$out"
echo "built $out"
