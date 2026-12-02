"""An info callout with a command and a Copy button (M11.20, docs/design/portal-info-box-m11.20.md).

Icon, title, one-line body, the command in a mono code block, a note, and **Copy command**. The
placeholder (for example ``<folder>``) is drawn bold in ``accent-text`` in the command and the
note; the clipboard always gets the exact plain command.
"""

import html
import math

from PySide6.QtCore import QCoreApplication, QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QTextOption
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
)

from chromecastplaylist.ui.icons import current_scheme, set_icon
from chromecastplaylist.ui.theme import color
from chromecastplaylist.ui.theme.tokens import CALLOUT_MAX_WIDTH, COPIED_MS, ICON, SPACING


def _tr(text: str) -> str:
    return QCoreApplication.translate("settings", text)


def _label(role: str | None = None) -> QLabel:
    label = QLabel(wordWrap=True)
    if role:
        label.setProperty("role", role)
    return label


class CodeBlock(QTextEdit):
    """Read-only mono block that wraps at spaces, and inside a word only when the word does not
    fit. A word-wrapped QLabel cannot break the long app id, so its minimum width pushed the
    Settings page past the viewport at the 800 px window (portal spec 9.4). Height follows the
    width like a word-wrapped label; mouse selection copies the real text."""

    def __init__(self) -> None:
        super().__init__(readOnly=True)
        self.setProperty("mono", "true")
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # not a Tab stop (portal spec 7)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        self.ensurePolished()  # the QSS border and padding set the contents margins
        m, v = self.contentsMargins(), self.viewportMargins()
        frame_w = m.left() + m.right() + v.left() + v.right()
        frame_h = m.top() + m.bottom() + v.top() + v.bottom()
        doc = self.document().clone(self)
        doc.setTextWidth(max(width - frame_w, 1))
        height = math.ceil(doc.size().height()) + frame_h
        doc.deleteLater()
        return height

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(hint.width(), self.heightForWidth(hint.width()))


class CommandCallout(QFrame):
    """A ``QFrame[callout="info"]``. ``note`` is translated text with a ``{slot}`` slot, where
    ``slot`` is the placeholder without its angle brackets."""

    def __init__(self, title: str, body: str, command: str, note: str, placeholder: str) -> None:
        super().__init__()
        self.setProperty("callout", "info")
        self.setMaximumWidth(CALLOUT_MAX_WIDTH)
        self.setAccessibleName(title)
        self._note_text, self._placeholder = note, placeholder

        self.icon = QLabel()
        self.icon.setFixedSize(ICON["md"], ICON["md"])
        self.icon.setAccessibleName("")  # decorative; the title says the same
        set_icon(self.icon, "info", "accent-text", ICON["md"])
        self.title = _label("callout-title")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setText(title)
        self.body = _label("callout-body")
        self.body.setTextFormat(Qt.TextFormat.PlainText)
        self.body.setText(body)
        self.command_label = CodeBlock()
        self.command_label.setAccessibleName(_tr("Command"))
        self.note = _label("callout-body")
        self.note.setTextFormat(Qt.TextFormat.RichText)
        self.copy_button = QPushButton()
        self.copy_button.setAccessibleDescription(
            _tr("Copies the command to the clipboard. Replace <folder> before you run it.")
        )
        self.copy_button.setAutoDefault(True)  # Enter copies too (spec 4.3); off outside dialogs
        self.copy_button.clicked.connect(self.copy)
        self._timer = QTimer(self, singleShot=True, interval=COPIED_MS)
        self._timer.timeout.connect(self._show_copy)

        heading = QVBoxLayout()
        heading.setSpacing(SPACING["s1"])
        heading.addWidget(self.title)
        heading.addWidget(self.body)
        footer = QHBoxLayout()
        footer.setSpacing(SPACING["s3"])
        footer.addWidget(self.note, 1)
        footer.addWidget(self.copy_button, 0, Qt.AlignmentFlag.AlignTop)
        column = QVBoxLayout()
        column.setSpacing(SPACING["s2"])
        column.addLayout(heading)
        column.addWidget(self.command_label)
        column.addLayout(footer)
        grid = QGridLayout(self)
        margin = SPACING["s3"]
        grid.setContentsMargins(margin, margin, margin, margin)
        grid.setHorizontalSpacing(SPACING["s2"])
        grid.addWidget(self.icon, 0, 0, Qt.AlignmentFlag.AlignTop)
        grid.addLayout(column, 0, 1)
        grid.setColumnStretch(1, 1)

        self.command = ""
        self.set_command(command)
        self._show_copy()
        self._fix_button_width()

    def set_command(self, command: str) -> None:
        """Show ``command`` (plain, exact); the Copy button copies this text."""
        self.command = command
        self.command_label.setAccessibleDescription(command)
        self._render()

    def copy(self) -> None:
        """Put the exact command on the clipboard and show "Copied" for ``COPIED_MS``."""
        QGuiApplication.clipboard().setText(self.command)
        self.copy_button.setText(_tr("Copied"))
        set_icon(self.copy_button, "check", "ok", ICON["sm"])
        self._timer.start()  # a click while "Copied" restarts the 2 s

    def _show_copy(self) -> None:
        self.copy_button.setText(_tr("Copy command"))
        set_icon(self.copy_button, "copy", "text", ICON["sm"])

    def _fix_button_width(self) -> None:
        """Minimum width = the wider of the two states, so the button never changes width."""
        button = self.copy_button
        button.ensurePolished()
        shown, widths = button.text(), []
        for text in (_tr("Copy command"), _tr("Copied")):  # both icons are 16 px
            button.setText(text)
            widths.append(button.sizeHint().width())
        button.setMinimumWidth(max(widths))
        button.setText(shown)

    def _render(self) -> None:
        accent = color(current_scheme(), "accent-text").name()
        escaped = html.escape(self._placeholder)
        span = f'<b style="color:{accent}">{escaped}</b>'
        self.command_label.setHtml(html.escape(self.command).replace(escaped, span))
        slot = self._placeholder.strip("<>")
        self.note.setText(html.escape(self._note_text).format(**{slot: span}))

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            self._render()  # recolour the placeholder after a theme switch
        elif event.type() is QEvent.Type.StyleChange:
            self._fix_button_width()
        super().changeEvent(event)
