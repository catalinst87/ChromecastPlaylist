#!/bin/sh
# Delete the parts of the PySide6-Essentials wheel that Qt 6.12 licenses only as commercial or
# GPL-3 (BF12; https://doc.qt.io/qt-6/licensing.html and the SPDX headers of the Qt sources):
# - the GPL-3 modules Qt Virtual Keyboard, Qt Wayland Compositor, Qt Lottie Animation, Qt Quick
#   Timeline and Qt QML Compiler, with their plugins, QML folders and metatypes;
# - the Qt tools (GPL-3 with the Qt GPL exception 1.0): designer, assistant, linguist, lrelease,
#   lupdate, svgtoqml, qmllint, qmlformat, qmlls and libexec/{rcc,uic,qmltyperegistrar,
#   qmlcachegen,qmlimportscanner}, plus Qt Designer's own libraries (libQt6Designer*, same
#   licence) with the QtDesigner binding, the Designer plugins and the tools' translations.
# The app uses only QtCore, QtGui, QtWidgets, QtSvg and QtNetwork and never runs a Qt tool. The
# client-side Wayland (QtWaylandClient, wayland-shell-integration,
# wayland-graphics-integration-client, QtWayland/Client) and xcb parts are LGPL and stay.
# With BIN_DIR, the wheel's pyside6-* launcher scripts there are deleted too (developer tools;
# most would start a deleted program).
# Used by the AppImage and Flatpak recipes:
#   packaging/linux/drop-gpl-qt.sh SITE_PACKAGES/PySide6 [BIN_DIR]
set -eu

pyside=${1:?usage: drop-gpl-qt.sh PYSIDE6_DIR [BIN_DIR]}
[ -f "$pyside/Qt/lib/libQt6Core.so.6" ] || {
    echo "drop-gpl-qt.sh: not a PySide6 folder: $pyside" >&2
    exit 1
}
if [ -n "${2:-}" ]; then
    rm -f "$2"/pyside6-*
fi
cd "$pyside"
rm -rf \
    Qt/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.so \
    Qt/qml/QtQuick/VirtualKeyboard \
    Qt/lib/libQt6WaylandCompositor.so.6 \
    Qt/lib/libQt6WaylandEglCompositorHwIntegration.so.6 \
    Qt/plugins/wayland-graphics-integration-server \
    Qt/qml/QtWayland/Compositor \
    Qt/lib/libQt6Lottie*.so.6 \
    Qt/plugins/vectorimageformats/libqlottievectorimage.so \
    Qt/metatypes/qt6lottie*_metatypes.json \
    Qt/lib/libQt6QuickTimeline*.so.6 \
    Qt/qml/QtQuick/Timeline \
    Qt/metatypes/qt6quicktimeline*_metatypes.json \
    Qt/lib/libQt6QmlCompiler.so.6 \
    qmllint qmlformat qmlls Qt/libexec/qmlcachegen Qt/libexec/qmlimportscanner \
    designer assistant linguist lrelease lupdate svgtoqml \
    Qt/libexec/rcc Qt/libexec/uic Qt/libexec/qmltyperegistrar \
    Qt/lib/libQt6Designer*.so.6 Qt/metatypes/qt6designer*_metatypes.json \
    QtDesigner.abi3.so QtDesigner.pyi Qt/plugins/designer \
    Qt/translations/designer_*.qm Qt/translations/assistant_*.qm \
    Qt/translations/linguist_*.qm

# A newer wheel may add files of these modules under other names, or a new tool: stop the build
# instead of shipping them silently.
left=$(find . -iname '*virtualkeyboard*' -o -iname '*compositor*' -o -iname '*lottie*' \
    -o -iname '*timeline*' -o -iname '*qmlcompiler*' -o -name 'libQt6Designer*' \
    -o -name 'QtDesigner.*.so')
# every program left in the wheel (ELF file that is not a shared library or object) is a Qt tool
elf=$(printf '\177ELF')
tools=$(find . -type f ! -name '*.so' ! -name '*.so.*' ! -name '*.o' -exec sh -c '
    for f; do [ "$(head -c 4 "$f")" = "$0" ] && echo "$f"; done; true' "$elf" {} +)
if [ -n "$left$tools" ]; then
    echo "drop-gpl-qt.sh: GPL-only Qt files left, update the list:" >&2
    printf '%s\n' "$left" "$tools" >&2
    exit 1
fi
