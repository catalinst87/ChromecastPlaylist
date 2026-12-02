"""Computer shutdown banner and confirmation dialog (desktop spec 5.15; M11.21 Option A).

Widgets render :class:`PowerState` and emit commands (:class:`SetShutdownAfterCurrent`,
:class:`CancelPendingShutdown`, :class:`PowerOffNow`); the main window dispatches them.
"""

import contextlib
from typing import Final

from PySide6.QtCore import QCoreApplication, QEvent, Qt, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleAnnouncementEvent,
    QFont,
    QPainter,
    QPaintEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from chromecastplaylist.core.commands import (
    CancelPendingShutdown,
    SetShutdownAfterCurrent,
)
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.events import PowerState
from chromecastplaylist.ui.icons import icon, refresh_icons, set_icon
from chromecastplaylist.ui.theme.tokens import ICON, MENU_ICON_LEFT, SPACING

COUNTDOWN_TOTAL_S: Final = 30
ANNOUNCE_MILESTONES: Final = frozenset({20, 10, 5})
CONFIRM_DIALOG_WIDTH: Final = 430
CONFIRM_ICON_PX: Final = 22
HINT_ICON_PX: Final = ICON["sm"]


def _tr(text: str) -> str:
    return QCoreApplication.translate("power", text)


def _repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def _set_tabular(widget: QWidget) -> None:
    font = QFont(widget.font())
    if hasattr(font, "setFeature"):
        with contextlib.suppress(TypeError):
            font.setFeature(QFont.Tag("tnum"), 1)
    widget.setFont(font)


def _sync_widget_action_visibility(action: QWidgetAction, widget: QWidget) -> None:
    """Keep a ``QWidgetAction`` default widget hidden whenever the action is hidden.

    In Qt 6, ``QWidgetAction.setVisible(False)`` removes the action from ``QMenu``
    layout without hiding a previously shown ``defaultWidget()``, leaving it painted
    over the following menu item.
    """

    def _sync() -> None:
        if widget.parentWidget() is not None:
            widget.setVisible(action.isVisible())
        elif not action.isVisible():
            widget.hide()

    action.changed.connect(_sync)


def make_menu_heading(parent: QWidget, text: str) -> QWidgetAction:
    """Non-interactive section heading inside a QMenu (never ``addSection``, which collapses
    to 1 px under ``QMenu::separator { height: 1px }``)."""
    action = QWidgetAction(parent)
    label = QLabel(text)
    label.setProperty("role", "caption")
    label.setProperty("menuHeading", True)
    action.setDefaultWidget(label)
    action.setEnabled(False)
    _sync_widget_action_visibility(action, label)
    return action


class _MenuHintIcon(QWidget):
    """Paints an icon in Normal mode even when its parent ``QWidgetAction`` is disabled."""

    def __init__(self, glyph: str, role: str, size: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._glyph = glyph
        self._role = role
        self._size = size
        self.setFixedSize(size, size)
        self.setProperty("ccIconName", glyph)
        self.setProperty("ccIconRole", role)
        self.setProperty("ccIconSize", size)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            self.update()
        super().changeEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        pixmap = icon(self._glyph, self._role, self._size).pixmap(self._size, self._size)
        painter.drawPixmap(0, 0, pixmap)
        painter.end()


def make_menu_unavailable_hint(parent: QWidget) -> QWidgetAction:
    """Non-interactive hint row for ``power_unavailable`` inside the File submenu."""
    action = QWidgetAction(parent)
    outer = QWidget()
    outer.setObjectName("GlassViewport")
    outer.setAutoFillBackground(False)
    outer_layout = QVBoxLayout(outer)
    outer_layout.setContentsMargins(0, 3, 0, 5)
    outer_layout.setSpacing(0)

    box = QFrame(outer)
    box.setProperty("menuHintBox", True)
    row = QHBoxLayout(box)
    row.setContentsMargins(MENU_ICON_LEFT, 7, 12, 7)
    row.setSpacing(8)
    icon_widget = _MenuHintIcon("info", "warn", HINT_ICON_PX, box)
    text_label = QLabel(user_text("power_unavailable"), box)
    text_label.setWordWrap(True)
    text_label.setProperty("role", "caption")
    text_label.setProperty("menuHint", True)
    row.addWidget(icon_widget, 0, Qt.AlignmentFlag.AlignVCenter)
    row.addWidget(text_label, 1, Qt.AlignmentFlag.AlignVCenter)
    outer_layout.addWidget(box)

    action.setDefaultWidget(outer)
    action.setEnabled(False)
    _sync_widget_action_visibility(action, outer)
    return action


class PowerBanner(QFrame):
    """Top inline banner for shutdown-after-current (``warn``) and the 30 s post-file
    countdown (``danger``). Sits in its own slot above :class:`ErrorBanner` so playback
    errors never displace it; has no passive dismiss button and ignores ``Esc``."""

    commandRequested = Signal(object)  # SetShutdownAfterCurrent | CancelPendingShutdown
    announced = Signal(str)  # screen-reader live announcement text

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PowerBanner")
        self.setProperty("banner", "warn")
        self._state = PowerState()
        self._in_countdown = False
        self._last_countdown: int | None = None
        self._announced_milestones: set[int] = set()
        self._cancel_requested = False

        self.icon = QLabel()
        self.icon.setFixedSize(ICON["md"], ICON["md"])
        set_icon(self.icon, "power", "warn", ICON["md"])

        self.message = QLabel(wordWrap=True)
        _set_tabular(self.message)

        self.action_button = QPushButton(_tr("Turn off"))
        self.action_button.setAutoDefault(True)
        self.action_button.clicked.connect(self._on_action)

        self.progress = QProgressBar()
        self.progress.setObjectName("PowerCountdownBar")
        self.progress.setRange(0, COUNTDOWN_TOTAL_S)
        self.progress.setValue(COUNTDOWN_TOTAL_S)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setAccessibleName(_tr("Shutdown countdown"))
        self.progress.hide()

        top = QHBoxLayout()
        top.setSpacing(SPACING["s3"])
        top.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.message, 1, Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.action_button, 0, Qt.AlignmentFlag.AlignVCenter)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SPACING["s3"], SPACING["s2"], SPACING["s3"], SPACING["s2"])
        outer.setSpacing(SPACING["s2"])
        outer.addLayout(top)
        outer.addWidget(self.progress)
        self.hide()

    def show_power(self, state: PowerState) -> None:
        """Render ``state`` (idle -> hidden, armed -> warn, countdown -> danger)."""
        self._state = state
        remaining = state.countdown_remaining_s
        if remaining is not None:
            started = not self._in_countdown
            self._in_countdown = True
            self._last_countdown = remaining
            if started:
                self._announced_milestones.clear()
                self._cancel_requested = False
                self._apply_tone("danger")
                self.action_button.setText(_tr("Cancel shutdown"))
                self.action_button.setAccessibleName(_tr("Cancel shutdown"))
                self.action_button.setProperty("variant", "accent")
                _repolish(self.action_button)
                self.progress.setRange(0, max(COUNTDOWN_TOTAL_S, remaining))
                self.progress.show()
            self.message.setText(
                _tr("Shutting down computer in {n} s. The current file finished.").format(
                    n=remaining
                )
            )
            self.progress.setValue(min(remaining, self.progress.maximum()))
            self.show()
            if started:
                self.action_button.setFocus(Qt.FocusReason.OtherFocusReason)
                self._announced_milestones.add(remaining)
                self._announce(
                    _tr(
                        "Shutting down computer in {n} seconds. Press Cancel shutdown to stop."
                    ).format(n=remaining),
                    assertive=True,
                )
            elif remaining in ANNOUNCE_MILESTONES and remaining not in self._announced_milestones:
                self._announced_milestones.add(remaining)
                self._announce(
                    _tr("Shutting down computer in {n} seconds.").format(n=remaining),
                    assertive=True,
                )
            return

        if self._in_countdown:
            cancelled = self._cancel_requested or (
                self._last_countdown is not None and self._last_countdown > 0
            )
            self._in_countdown = False
            self._last_countdown = None
            self._cancel_requested = False
            self._announced_milestones.clear()
            if cancelled:
                self._announce(_tr("Shutdown cancelled."), assertive=False)

        if state.shutdown_after_current:
            self._apply_tone("warn")
            self.message.setText(
                _tr("This computer will shut down after the current file finishes.")
            )
            self.action_button.setText(_tr("Turn off"))
            self.action_button.setAccessibleName(_tr("Cancel shutdown after current file"))
            self.action_button.setProperty("variant", "")
            _repolish(self.action_button)
            self.progress.hide()
            self.show()
        else:
            self.progress.hide()
            self.hide()

    def _apply_tone(self, tone: str) -> None:
        if self.property("banner") != tone:
            self.setProperty("banner", tone)
            _repolish(self)
        set_icon(self.icon, "power", tone, ICON["md"])

    def _on_action(self) -> None:
        if self._in_countdown:
            self._cancel_requested = True
            self.commandRequested.emit(CancelPendingShutdown())
        else:
            self.commandRequested.emit(SetShutdownAfterCurrent(False))

    def _announce(self, message: str, *, assertive: bool) -> None:
        event = QAccessibleAnnouncementEvent(self, message)
        event.setPoliteness(
            QAccessible.AnnouncementPoliteness.Assertive
            if assertive
            else QAccessible.AnnouncementPoliteness.Polite
        )
        QAccessible.updateAccessibility(event)
        self.announced.emit(message)


class ConfirmShutdownDialog(QDialog):
    """Modal confirmation for immediate host shutdown (spec 5.15).

    ``Cancel`` receives initial focus and is the default/Enter button; ``Shut down now`` is
    never pre-focused. ``Esc`` or closing the window cancels safely.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConfirmShutdownDialog")
        self.setWindowTitle(_tr("Shut down computer?"))
        self.setModal(True)
        self.setFixedWidth(CONFIRM_DIALOG_WIDTH)

        self.icon = QLabel()
        self.icon.setFixedSize(CONFIRM_ICON_PX + 2, CONFIRM_ICON_PX + 2)
        set_icon(self.icon, "power", "danger", CONFIRM_ICON_PX)

        self.title_label = QLabel(_tr("Shut down computer?"))
        self.title_label.setProperty("role", "card-title")

        self.body_label = QLabel(
            _tr(
                "Playback will stop and this computer will turn off right away. "
                "Any unsaved work in other apps may be lost."
            ),
            wordWrap=True,
        )
        self.body_label.setProperty("role", "secondary")

        self.cancel_button = QPushButton(_tr("Cancel"))
        self.cancel_button.setAutoDefault(True)
        self.cancel_button.setDefault(True)
        self.cancel_button.clicked.connect(self.reject)

        self.confirm_button = QPushButton(_tr("Shut down now"))
        self.confirm_button.setProperty("variant", "danger")
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.setDefault(False)
        self.confirm_button.clicked.connect(self.accept)

        header = QHBoxLayout()
        header.setSpacing(SPACING["s3"])
        header.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.title_label, 1, Qt.AlignmentFlag.AlignVCenter)

        buttons = QHBoxLayout()
        buttons.setSpacing(SPACING["s2"])
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.confirm_button)

        column = QVBoxLayout(self)
        column.setContentsMargins(22, 22, 22, 20)
        column.setSpacing(SPACING["s3"])
        column.addLayout(header)
        column.addWidget(self.body_label)
        column.addSpacing(SPACING["s1"])
        column.addLayout(buttons)
        self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            refresh_icons(self)
        super().changeEvent(event)
