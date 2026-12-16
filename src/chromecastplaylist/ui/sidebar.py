"""Sidebar (desktop spec 5.1): brand, version caption, navigation, Queue count, Devices dot.

Navigation only: it emits :attr:`Sidebar.navigated` with a :class:`View` and sends no command.
Below the narrow breakpoint it becomes a 64 px icon rail (labels move to tooltips).
"""

from enum import IntEnum

from PySide6.QtCore import QCoreApplication, QEvent, QRectF, Qt, Signal
from PySide6.QtGui import QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist import __version__
from chromecastplaylist.ui.icons import current_scheme, set_icon
from chromecastplaylist.ui.theme.glass import current_style, paint_sidebar_surface
from chromecastplaylist.ui.theme.tokens import CONTROL, SPACING


class View(IntEnum):
    """Sidebar destinations, in stack order (spec 4)."""

    PLAYLIST = 0
    QUEUE = 1
    LIBRARY = 2
    WEB_STREAM = 3
    DEVICES = 4
    SETTINGS = 5


def _tr(text: str) -> str:
    return QCoreApplication.translate("sidebar", text)


_NAV = (
    (View.PLAYLIST, "Playlist", "list"),
    (View.QUEUE, "Queue", "layers"),
    (View.LIBRARY, "Library", "folder"),
    (View.WEB_STREAM, "Web stream", "tv-minimal-play"),
    (View.DEVICES, "Devices", "monitor"),
    (View.SETTINGS, "Settings", "settings"),
)


class Sidebar(QFrame):
    navigated = Signal(object)  # View

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Sidebar")
        self.setAutoFillBackground(False)
        self.narrow = False
        self._warn = False
        self.labels: dict[View, str] = {}
        self.buttons: dict[View, QPushButton] = {}
        self.group = QButtonGroup(self)
        column = QVBoxLayout(self)
        column.setContentsMargins(SPACING["s3"], SPACING["s5"], SPACING["s3"], SPACING["s5"])
        column.setSpacing(SPACING["s1"])
        brand = QHBoxLayout()
        self.glyph = QLabel()
        set_icon(self.glyph, "brand", "accent-text", 36)
        self.brand = QLabel("Chromecast\nPlaylist")
        self.brand.setProperty("role", "brand")
        self.brand.setAccessibleName("ChromecastPlaylist")
        # Version caption under the name (M11.14): small, muted, hidden in the rail.
        self.version = QLabel(f"v{__version__}")
        self.version.setProperty("role", "caption")
        self.version.setAccessibleName(_tr("Version {version}").format(version=__version__))
        name = QVBoxLayout()
        name.setSpacing(0)
        name.addWidget(self.brand)
        name.addWidget(self.version)
        brand.addWidget(self.glyph)
        brand.addLayout(name, 1)
        column.addLayout(brand)
        column.addSpacing(SPACING["s6"])
        for view, label, icon_name in _NAV:
            if view is View.DEVICES:
                divider = QFrame()
                divider.setObjectName("SidebarDivider")
                column.addSpacing(SPACING["s3"])
                column.addWidget(divider)
                column.addSpacing(SPACING["s3"])
            button = QPushButton(_tr(label))
            button.setProperty("nav", "true")
            button.setCheckable(True)
            button.setFixedHeight(CONTROL["nav-item"])
            set_icon(button, icon_name, "text-secondary")
            self.group.addButton(button, view)
            self.buttons[view] = button
            self.labels[view] = _tr(label)
            column.addWidget(button)
        column.addStretch(1)
        # Count and dot sit inside their buttons, right aligned.
        self.queue_count = QLabel()
        self.queue_count.setProperty("role", "secondary")
        self.devices_dot = QLabel()
        set_icon(self.devices_dot, "dot", "warn", 8)
        for view, extra in ((View.QUEUE, self.queue_count), (View.DEVICES, self.devices_dot)):
            inner = QHBoxLayout(self.buttons[view])
            inner.setContentsMargins(0, 0, SPACING["s3"], 0)
            inner.addStretch(1)
            inner.addWidget(extra, 0, Qt.AlignmentFlag.AlignVCenter)
        self.devices_dot.hide()
        self.group.idToggled.connect(self._on_toggled)
        self.buttons[View.PLAYLIST].setChecked(True)
        self.set_narrow(False)

    def _on_toggled(self, view_id: int, checked: bool) -> None:
        for button in self.buttons.values():  # checked nav icon in accent-text (spec 5.1)
            role = "accent-text" if button.isChecked() else "text-secondary"
            set_icon(button, button.property("ccIconName"), role)
        if checked:
            self.navigated.emit(View(view_id))

    def select(self, view: View) -> None:
        self.buttons[view].setChecked(True)

    def current(self) -> View:
        return View(self.group.checkedId())

    def set_queue_count(self, count: int) -> None:
        self.queue_count.setText(str(count) if count else "")
        self._update_names()

    def set_device_warning(self, warn: bool) -> None:
        self.devices_dot.setVisible(warn)
        self._warn = warn
        self._update_names()

    def set_narrow(self, narrow: bool) -> None:
        """Icon rail below the breakpoint: labels become tooltips; brand shows the glyph only."""
        self.narrow = narrow
        self.setFixedWidth(CONTROL["rail"] if narrow else CONTROL["sidebar"])
        self.brand.setVisible(not narrow)
        self.version.setVisible(not narrow)
        self.queue_count.setVisible(not narrow)
        for view, button in self.buttons.items():
            button.setText("" if narrow else self.labels[view])
            button.setToolTip(self.labels[view] if narrow else "")
        self._update_names()

    def _update_names(self) -> None:
        for view, button in self.buttons.items():
            name = self.labels[view]
            if view is View.QUEUE and self.queue_count.text():
                name = f"{name}, {self.queue_count.text()}"
            if view is View.DEVICES and self._warn:
                name = _tr("{name}, no device connected").format(name=name)
            button.setAccessibleName(name)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.update()
        super().changeEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        paint_sidebar_surface(painter, QRectF(self.rect()), current_scheme(), style=current_style())
        painter.end()
