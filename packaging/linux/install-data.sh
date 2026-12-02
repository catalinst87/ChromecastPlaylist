#!/bin/sh
# Install the Linux desktop integration files under PREFIX/share (M9.4.1):
#   applications/chromecastplaylist.desktop
#   metainfo/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml
#   icons/hicolor/{16..512}x{16..512}/apps/chromecastplaylist.png, scalable/apps/chromecastplaylist.svg
# Used by the AppImage and Flatpak recipes; distro packagers and pipx users can run it too:
#   packaging/linux/install-data.sh ~/.local      (then: update-desktop-database ~/.local/share/applications)
set -eu

prefix=${1:?usage: install-data.sh PREFIX}
root=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
share="$prefix/share"
icons="$root/src/chromecastplaylist/ui/theme/app-icon"

install -Dm644 "$root/data/linux/chromecastplaylist.desktop" \
    "$share/applications/chromecastplaylist.desktop"
install -Dm644 "$root/data/linux/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml" \
    "$share/metainfo/io.github.chromecastplaylist.ChromecastPlaylist.metainfo.xml"
# 1024 is left out: hicolor (and Flatpak's icon export) stop at 512.
for size in 16 24 32 48 64 128 256 512; do
    install -Dm644 "$icons/app-$size.png" \
        "$share/icons/hicolor/${size}x${size}/apps/chromecastplaylist.png"
done
install -Dm644 "$root/assets/icon/app-icon.svg" \
    "$share/icons/hicolor/scalable/apps/chromecastplaylist.svg"
