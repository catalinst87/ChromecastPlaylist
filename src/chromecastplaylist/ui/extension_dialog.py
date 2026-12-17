"""The browser extension's approval dialog (FT2.3, design FT2.2 section 3.6).

The extension's panel asks to connect; the core holds the request with a one-time code
(``ExtensionState.request``) and the main window opens this window-modal dialog over itself. The
user compares the code with the one the panel shows and clicks Allow (the default) or Don't allow.
The code exists only here and in the panel: never in an event, the snapshot, a log or the web.
"""

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QFont, QShowEvent
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from chromecastplaylist.core.extension_listener import PairRequest
from chromecastplaylist.ui.icons import refresh_icons, set_icon
from chromecastplaylist.ui.theme.tokens import SPACING

DIALOG_WIDTH = 420
ICON_PX = 28


def _tr(text: str) -> str:
    return QCoreApplication.translate("extension", text)


def spaced_code(code: str) -> str:
    """``K7P4QZ`` -> ``K7P 4QZ`` (read in two halves, like the panel)."""
    return f"{code[:3]} {code[3:]}"


class PairDialog(QDialog):
    """ "Allow {browser} to send videos?" with the code. ``accepted`` = Allow."""

    def __init__(self, request: PairRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.request = request
        browser = request.browser
        self.setObjectName("PairDialog")
        self.setWindowTitle(_tr("Connect a browser"))
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setFixedWidth(DIALOG_WIDTH)

        icon = QLabel()
        icon.setFixedSize(ICON_PX + 2, ICON_PX + 2)
        set_icon(icon, "cast", "accent-text", ICON_PX)
        if request.replaces is not None and request.replaces != browser:
            title = _tr(
                "Allow {browser} to send videos? {other} is connected now and will be disconnected."
            ).format(browser=browser, other=request.replaces)
        else:
            title = _tr("Allow {browser} to send videos?").format(browser=browser)
        self.title_label = QLabel(title, wordWrap=True)
        self.title_label.setProperty("role", "dialog-title")
        body = QLabel(
            _tr(
                "The ChromecastPlaylist extension in {browser} asks to connect. Allow it only if "
                "its panel shows the same code:"
            ).format(browser=browser),
            wordWrap=True,
        )
        body.setProperty("role", "secondary")
        self.code_label = QLabel(spaced_code(request.code))
        self.code_label.setObjectName("PairCode")
        self.code_label.setProperty("role", "pin")
        self.code_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.code_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        font = QFont(self.code_label.font())
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 4)
        self.code_label.setFont(font)
        letters = " ".join(request.code)  # read out one by one
        self.code_label.setAccessibleName(_tr("Code {letters}").format(letters=letters))
        caption = QLabel(
            _tr(
                "Once allowed, {browser} can send videos and load the next episode. You can "
                "disconnect it in Settings > Web stream."
            ).format(browser=browser),
            wordWrap=True,
        )
        caption.setProperty("role", "caption")

        self.deny_button = QPushButton(_tr("Don't allow"))
        self.deny_button.setAutoDefault(False)
        self.deny_button.clicked.connect(self.reject)
        self.allow_button = QPushButton(_tr("Allow"))
        self.allow_button.setProperty("variant", "accent")
        self.allow_button.setDefault(True)
        self.allow_button.clicked.connect(self.accept)

        head = QHBoxLayout()
        head.setSpacing(SPACING["s3"])
        head.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.title_label, 1)
        buttons = QHBoxLayout()
        buttons.setSpacing(SPACING["s2"])
        buttons.addStretch(1)
        buttons.addWidget(self.deny_button)
        buttons.addWidget(self.allow_button)
        column = QVBoxLayout(self)
        column.setContentsMargins(SPACING["s5"], SPACING["s5"], SPACING["s5"], SPACING["s4"])
        column.setSpacing(SPACING["s3"])
        column.addLayout(head)
        column.addWidget(body)
        column.addWidget(self.code_label)
        column.addWidget(caption)
        column.addSpacing(SPACING["s2"])
        column.addLayout(buttons)

    def showEvent(self, event: QShowEvent) -> None:
        # The word-wrapped labels report their minimum at a wider width than the dialog's, so the
        # layout minimum is too small and a window manager could squeeze the padded code label to
        # a thin band (BF7.1.1). Pin the height the layout needs at the fixed width.
        self.ensurePolished()
        self.setFixedHeight(self.heightForWidth(DIALOG_WIDTH))
        super().showEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            refresh_icons(self)
        super().changeEvent(event)
