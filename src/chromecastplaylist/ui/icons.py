"""Lucide icons (desktop spec 7.4): local SVG recoloured at load, cached per name, colour, size.

A widget gets its icon with :func:`set_icon`, which also records the icon name and colour role
on the widget, so :func:`refresh_icons` can repaint every icon in a window when the theme
changes (the main window calls it on a palette change).
"""

import functools
import sys
from importlib.resources import files
from typing import Any, overload

from PySide6.QtCore import QByteArray, QObject, QRectF, QSize, Qt
from PySide6.QtGui import QAction, QIcon, QPainter, QPaintEvent, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QLabel,
    QMenu,
    QStyle,
    QStyleOptionMenuItem,
    QWidget,
    QWidgetAction,
)

from chromecastplaylist.ui.theme import Scheme, apply_glass_menu, color
from chromecastplaylist.ui.theme.tokens import DARK, ICON, MENU_ITEM_PAD_LEFT, MENU_ITEM_PAD_RIGHT

_SCALE = 2  # render at 2x so icons stay sharp at 200 % scaling
_APP_ICON_DIR = files("chromecastplaylist.ui.theme") / "app-icon"


def current_scheme() -> Scheme:
    """The scheme ``apply_theme`` set, read back from the application palette."""
    window = QApplication.palette().window().color().name()
    return "dark" if window == DARK["bg"] else "light"


@functools.cache
def _svg(name: str) -> bytes:
    return (files("chromecastplaylist.ui.theme") / "icons" / f"{name}.svg").read_bytes()


def _pixmap(name: str, hex_colour: str, size: int) -> QPixmap:
    data = _svg(name).replace(b"currentColor", hex_colour.encode())
    renderer = QSvgRenderer(QByteArray(data))
    pixmap = QPixmap(size * _SCALE, size * _SCALE)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter, QRectF(0, 0, size * _SCALE, size * _SCALE))
    painter.end()
    pixmap.setDevicePixelRatio(_SCALE)
    return pixmap


@functools.cache
def _icon(name: str, hex_colour: str, size: int, disabled_colour: str) -> QIcon:
    normal = _pixmap(name, hex_colour, size)
    result = QIcon(normal)
    result.addPixmap(normal, QIcon.Mode.Active)
    # Qt's generated disabled pixmap is hardly dimmer on dark surfaces; use the token instead.
    result.addPixmap(_pixmap(name, disabled_colour, size), QIcon.Mode.Disabled)
    return result


@functools.cache
def _checkable_icon(
    name: str, off_colour: str, on_colour: str, size: int, disabled_colour: str
) -> QIcon:
    """Two-state QIcon for checkable QActions (M11.23): semantic glyph when unchecked,
    single accent ``check`` glyph when checked, both in the regular icon column."""
    off = _pixmap(name, off_colour, size)
    on = _pixmap("check", on_colour, size)
    disabled_off = _pixmap(name, disabled_colour, size)
    disabled_on = _pixmap("check", disabled_colour, size)
    result = QIcon()
    for mode in (QIcon.Mode.Normal, QIcon.Mode.Active):
        result.addPixmap(off, mode, QIcon.State.Off)
        result.addPixmap(on, mode, QIcon.State.On)
    result.addPixmap(disabled_off, QIcon.Mode.Disabled, QIcon.State.Off)
    result.addPixmap(disabled_on, QIcon.Mode.Disabled, QIcon.State.On)
    return result


def icon(name: str, role: str = "text", size: int = ICON["md"]) -> QIcon:
    """Icon ``name`` (file stem under ``theme/icons``) in the colour of token ``role``."""
    scheme = current_scheme()
    disabled = color(scheme, "text-disabled").name()
    return _icon(name, color(scheme, role).name(), size, disabled)


def checkable_icon(
    name: str,
    role: str = "text",
    checked_role: str = "accent-text",
    size: int = ICON["sm"],
) -> QIcon:
    """Two-state icon for checkable menu actions: ``State.Off`` in ``role``, ``State.On`` in
    ``checked_role`` (accent-text), ``Disabled`` in ``text-disabled``."""
    scheme = current_scheme()
    return _checkable_icon(
        name,
        color(scheme, role).name(),
        color(scheme, checked_role).name(),
        size,
        color(scheme, "text-disabled").name(),
    )


def app_icon() -> QIcon:
    """The application icon (app-icon.md section 4): every committed size, so the window
    manager picks the hand-tuned small variant at 16-32 px instead of scaling the master."""
    result = QIcon()
    for path in _APP_ICON_DIR.iterdir():
        if path.name.startswith("app-") and path.name.endswith(".png"):
            pixmap = QPixmap()
            pixmap.loadFromData(path.read_bytes(), "PNG")
            result.addPixmap(pixmap)
    return result


def tray_icon() -> QIcon:
    """The mono tray glyph (app-icon.md section 6) in the palette's ``WindowText``, which
    follows the system light/dark scheme; called again when the theme changes."""
    ink = QApplication.palette().color(QPalette.ColorRole.WindowText).name()
    data = (_APP_ICON_DIR / "app-icon-mono.svg").read_bytes()
    renderer = QSvgRenderer(QByteArray(data.replace(b'color="#000000"', f'color="{ink}"'.encode())))
    result = QIcon()
    for size in (16, 22, 24, 32, 48, 64):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(0, 0, size, size))
        painter.end()
        result.addPixmap(pixmap)
    result.setIsMask(sys.platform == "darwin")  # macOS template image
    return result


def set_icon(widget: QWidget, name: str, role: str = "text", size: int = ICON["md"]) -> None:
    """Show icon ``name`` on a button or label and remember it for :func:`refresh_icons`."""
    widget.setProperty("ccIconName", name)
    widget.setProperty("ccIconRole", role)
    widget.setProperty("ccIconSize", size)
    _apply(widget)


def _apply(widget: QWidget) -> None:
    name, role, size = (widget.property(p) for p in ("ccIconName", "ccIconRole", "ccIconSize"))
    image = icon(name, role, size)
    if isinstance(widget, QAbstractButton):
        widget.setIcon(image)
        widget.setIconSize(QSize(size, size))
    elif isinstance(widget, QLabel):
        widget.setPixmap(image.pixmap(size, size))
    else:
        widget.update()


def set_action_icon(
    action: QAction,
    name: str,
    role: str = "text",
    size: int = ICON["sm"],
    *,
    checkable: bool = False,
) -> None:
    """Show icon ``name`` on a ``QAction`` and remember it for :func:`refresh_icons`.

    When ``role == "danger"``, marks ``action.setProperty("danger", True)`` so :class:`StyledMenu`
    also paints its enabled label in the ``danger`` token colour.
    """
    action.setProperty("ccIconName", name)
    action.setProperty("ccIconRole", role)
    action.setProperty("ccIconSize", size)
    action.setProperty("ccIconCheckable", checkable)
    if role == "danger":
        action.setProperty("danger", True)
    _apply_action(action)


def _apply_action(action: QAction) -> None:
    name = action.property("ccIconName")
    role = action.property("ccIconRole")
    size = action.property("ccIconSize")
    is_checkable = bool(action.property("ccIconCheckable"))
    image = checkable_icon(name, role, size=size) if is_checkable else icon(name, role, size)
    action.setIcon(image)


def refresh_icons(root: QObject) -> None:
    """Recolour every widget and action icon under ``root`` (after a theme change)."""
    for widget in root.findChildren(QWidget):
        if widget.property("ccIconName"):
            _apply(widget)
    for action in root.findChildren(QAction):
        if action.property("ccIconName"):
            _apply_action(action)


class StyledMenu(QMenu):
    """``QMenu`` that paints enabled actions with ``property("danger") == True`` in the theme's
    ``danger`` colour (Qt's ``QStyleSheetStyle`` overrides ``opt.palette`` on ``QMenu::item``),
    and configures M11.23 frosted rounded glass rendering."""

    _ITEM_LEFT_PAD = MENU_ITEM_PAD_LEFT  # shared with QMenu::item padding-left in base.qss
    _ITEM_RIGHT_PAD = MENU_ITEM_PAD_RIGHT  # shared with QMenu::item padding-right in base.qss

    @overload
    def __init__(self, parent: QWidget | None = None) -> None: ...

    @overload
    def __init__(self, title: str, parent: QWidget | None = None) -> None: ...

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        apply_glass_menu(self)

    def paintEvent(self, event: QPaintEvent) -> None:
        has_danger = any(
            bool(a.property("danger"))
            and a.isVisible()
            and a.isEnabled()
            and self.actionGeometry(a).intersects(event.rect())
            for a in self.actions()
        )
        if not has_danger:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        panel = QStyleOptionMenuItem()
        panel.initFrom(self)
        panel.rect = self.rect()
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelMenu, panel, painter, self)
        danger = color(current_scheme(), "danger")
        text_flags = int(
            Qt.AlignmentFlag.AlignVCenter
            | Qt.AlignmentFlag.AlignLeft
            | Qt.TextFlag.TextShowMnemonic
        )
        for act in self.actions():
            if not act.isVisible() or (
                isinstance(act, QWidgetAction) and act.defaultWidget() is not None
            ):
                continue
            rect = self.actionGeometry(act)
            if not rect.isValid() or not rect.intersects(event.rect()):
                continue
            opt = QStyleOptionMenuItem()
            self.initStyleOption(opt, act)
            opt.rect = rect
            if bool(act.property("danger")) and act.isEnabled():
                label = opt.text.split("\t", 1)[0]
                opt.text = ""
                self.style().drawControl(QStyle.ControlElement.CE_MenuItem, opt, painter, self)
                painter.setFont(opt.font)
                painter.setPen(danger)
                text_rect = rect.adjusted(
                    self._ITEM_LEFT_PAD + opt.maxIconWidth, 0, -self._ITEM_RIGHT_PAD, 0
                )
                painter.drawText(text_rect, text_flags, label)
            else:
                self.style().drawControl(QStyle.ControlElement.CE_MenuItem, opt, painter, self)
        frame = QStyleOptionMenuItem()
        frame.initFrom(self)
        frame.rect = self.rect()
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_FrameMenu, frame, painter, self)
        painter.end()
