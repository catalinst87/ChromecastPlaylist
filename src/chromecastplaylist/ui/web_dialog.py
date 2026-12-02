"""Web interface dialog (desktop spec 5.11, M7.16.1-2): the URL with Copy, the PIN with Copy and
New PIN, a QR code of the URL (segno) and Turn off. The access part is :class:`WebAccessWidget`,
shared with the Settings > Network card (spec 5.11.1, M11.22). URL and PIN come from the Qt-only
query ``CoreBridge.web_access`` (spec 13 N7), never from the snapshot.
"""

import io

import segno
from PySide6.QtCore import QCoreApplication, Qt, Signal
from PySide6.QtGui import QFont, QGuiApplication, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.settings import generate_pin

WIDTH = 360
QR_PX = 180
_QUIET_ZONE = 4  # modules: the QR standard's minimum, white in both themes


def _tr(text: str) -> str:
    return QCoreApplication.translate("web_dialog", text)


def qr_pixmap(text: str, size: int = QR_PX) -> QPixmap:
    """The QR code of ``text``: black modules on white with the quiet zone, at the largest
    whole number of pixels per module that fits ``size`` (no smoothing, so it scans)."""
    code = segno.make(text, error="m")
    modules = code.symbol_size(scale=1, border=_QUIET_ZONE)[0]
    buffer = io.BytesIO()
    code.save(
        buffer,
        kind="png",
        scale=max(1, size // modules),
        border=_QUIET_ZONE,
        dark="#000000",
        light="#ffffff",
    )
    pixmap = QPixmap()
    pixmap.loadFromData(buffer.getvalue(), "PNG")
    return pixmap


class WebAccessWidget(QWidget):
    """The address with Copy, the PIN with Copy and New PIN, and the QR code of the address
    (spec 5.11.1): the content of the dialog and of the Settings > Network card. Emits New PIN as
    a command; the owner sends it and calls :meth:`show_access` again (no event shows a PIN)."""

    commandRequested = Signal(object)  # UpdateSettings (New PIN)

    def __init__(self, qr_size: int = QR_PX, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GlassViewport")
        self.setAutoFillBackground(False)
        self.qr_size = qr_size
        self.url = ""
        self.pin = ""
        self.status = QLabel(wordWrap=True)
        self.status.setProperty("role", "secondary")
        self.url_title = QLabel(_tr("Address"))
        self.url_label = QLabel()
        self.url_label.setProperty("mono", "true")
        self.url_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.copy_url = QPushButton(_tr("Copy"))
        self.copy_url.setAccessibleName(_tr("Copy address"))
        self.copy_url.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.url))
        pin_title = QLabel(_tr("PIN"))
        for caption in (self.url_title, pin_title):
            caption.setProperty("role", "secondary")
        self.pin_label = QLabel()
        self.pin_label.setProperty("role", "pin")  # 24/600 from the style sheet
        font = QFont(self.pin_label.font())
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
        self.pin_label.setFont(font)
        self.pin_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.copy_pin = QPushButton(_tr("Copy"))
        self.copy_pin.setAccessibleName(_tr("Copy PIN"))
        self.copy_pin.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.pin))
        self.new_pin = QPushButton(_tr("New PIN"))
        self.new_pin.clicked.connect(
            lambda: self.commandRequested.emit(UpdateSettings(web_pin=generate_pin()))
        )
        self.qr = QLabel()
        self.qr.setFixedSize(qr_size, qr_size)
        self.qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr.setStyleSheet("background: #ffffff;")  # the quiet zone stays white in dark mode

        # One row per value: the URL gets the whole width left of its Copy button (a shared
        # grid column sized for Copy + New PIN cut a LAN address short).
        url_row = QHBoxLayout()
        url_row.addWidget(self.url_label, 1)
        url_row.addWidget(self.copy_url)
        pin_row = QHBoxLayout()
        pin_row.addWidget(self.pin_label, 1)
        pin_row.addWidget(self.copy_pin)
        pin_row.addWidget(self.new_pin)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)  # the owner's margins (dialog, card) frame it
        column.addWidget(self.status)
        column.addWidget(self.url_title)
        column.addLayout(url_row)
        column.addSpacing(8)
        column.addWidget(pin_title)
        column.addLayout(pin_row)
        column.addWidget(self.qr, 0, Qt.AlignmentFlag.AlignHCenter)
        self.show_access(None, "")

    def show_access(self, url: str | None, pin: str) -> None:
        """``url`` None: the listener does not run (the port is taken, or a bad address)."""
        self.status.setText("" if url is not None else user_text("web_listen_failed"))
        self.status.setVisible(url is None)
        if url is not None and url != self.url:
            self.qr.setPixmap(qr_pixmap(url, self.qr_size))
            self.qr.setAccessibleName(_tr("QR code of {url}").format(url=url))
        self.url = url or ""
        self.url_label.setText(self.url)
        self.url_label.setToolTip(self.url)  # a long IPv6 address may not fit
        for widget in (self.url_title, self.url_label, self.copy_url, self.qr):
            widget.setVisible(url is not None)
        self.pin = pin
        self.pin_label.setText(pin)
        self.copy_pin.setEnabled(bool(pin))


class WebDialog(QDialog):
    """Shows the web address and PIN (:class:`WebAccessWidget`) and Turn off. Emits commands;
    the main window sends them and calls :meth:`show_access` again (also after a new PIN, which
    no event shows)."""

    commandRequested = Signal(object)  # UpdateSettings (New PIN, Turn off)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(_tr("Web interface"))
        self.setModal(False)
        self.setFixedWidth(WIDTH)
        self.access = access = WebAccessWidget(QR_PX)
        access.commandRequested.connect(self.commandRequested)
        # the widget's parts under the dialog's names (tests and callers use them)
        self.status, self.url_title, self.url_label = (
            access.status,
            access.url_title,
            access.url_label,
        )
        self.copy_url, self.pin_label, self.copy_pin = (
            access.copy_url,
            access.pin_label,
            access.copy_pin,
        )
        self.new_pin, self.qr = access.new_pin, access.qr
        self.turn_off = QPushButton(_tr("Turn off"))
        self.turn_off.clicked.connect(self._turn_off)
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        bottom.addWidget(self.turn_off)
        column = QVBoxLayout(self)
        column.setContentsMargins(18, 15, 18, 16)
        column.setSpacing(10)
        column.addWidget(access)
        column.addLayout(bottom)
        self.show_access(None, "")

    @property
    def url(self) -> str:
        return self.access.url

    @property
    def pin(self) -> str:
        return self.access.pin

    def show_access(self, url: str | None, pin: str) -> None:
        """``url`` None: the listener does not run (the port is taken, or a bad address)."""
        self.access.show_access(url, pin)
        self.adjustSize()  # the height follows the hidden/shown rows (no gaps when failed)

    def _turn_off(self) -> None:
        self.commandRequested.emit(UpdateSettings(web_interface_enabled=False))
        self.close()
