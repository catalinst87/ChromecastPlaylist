"""Error banner and toast (desktop spec 5.10, 9.1).

The message is always ``errors.user_text(code)``, shared with the web UI and the CLI; an unknown
code gives the generic text. The desktop adds a hint line for some codes and the actions of
9.1 (M6.3.3). The banner stays dumb: an action button emits :attr:`ErrorBanner.actionTriggered`
with a :class:`BannerAction` intent (a command, or a place to go); the main window carries it out.
"""

import itertools
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QResizeEvent, QTextLayout
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from chromecastplaylist.core.commands import (
    Command,
    Play,
    PlayWebStream,
    Reload,
    RemoveItems,
    SelectDevice,
)
from chromecastplaylist.core.errors import FFMPEG_CODES, user_text
from chromecastplaylist.ui.icons import set_icon
from chromecastplaylist.ui.theme.glass import FloatingShadowOverlay
from chromecastplaylist.ui.theme.tokens import RADIUS, SPACING

TOAST_CODES: Final = frozenset({"nothing_loaded", "webstream_no_next"})  # toasts, not banners
WARN_CODES: Final = frozenset({"cast_taken_over"})
RECONNECTING: Final = "reconnecting"  # ErrorBanner.code of the Reconnecting banner (not an error)
TOAST_MS: Final = 4000
MESSAGE_LINES: Final = 3  # longer messages end in an ellipsis (spec 5.10: the banner stays small)
HINT_LINES: Final = 2  # the same for the hint line (spec 5.10)

NETWORK_CODES: Final = frozenset(
    {
        "cast_connect_failed",
        "cast_timeout",
        "cast_not_connected",
        "cast_no_device",
        "device_not_found",
        "no_route_to_device",
        "network_error",
    }
)


_MEDIA_CODES: Final = frozenset(
    {"media_not_found", "media_unreadable", "no_media_streams", "transcode_bad_input"}
)
_RELOAD_CODES: Final = frozenset({"cast_command_failed", "cast_error", "cast_playback_failed"})
_NETWORK_SETTINGS_CODES: Final = frozenset(
    {"no_free_port", "port_range_invalid", "interface_override_invalid", "local_address_invalid"}
)


class Target(StrEnum):
    """A place an action goes to instead of sending a command."""

    SETTINGS = "settings"
    CHOOSE_DEVICE = "choose_device"  # open the device popup
    DEVICES = "devices"  # the Devices view
    ENTER_IP = "enter_ip"  # the Devices view, focus in the IP address field
    WHY = "why"  # the "Why transcoding?" panel (M6.6.2)


@dataclass(frozen=True, slots=True)
class BannerAction:
    label: str
    intent: Command | Target


def _tr(text: str) -> str:
    return QCoreApplication.translate("notices", text)


def _media_code(code: str) -> bool:
    return code in _MEDIA_CODES or code.startswith("probe_")


def error_hint(code: str, skipped: bool = False) -> str | None:
    """The hint line under the message (spec 9.1), None for most codes. ``skipped``: the core
    went on to the next item after this one failed (``ErrorOccurred.skipped``)."""
    if skipped and _media_code(code):
        return _tr("The item is skipped.")
    if code == "transcode_disk_full":
        return _tr("Free some space or lower the limit in Settings > Appearance > Advanced.")
    if code in NETWORK_CODES:
        return _tr("Check that the device is on and on the same network.")
    if code.startswith("store_"):
        return _tr("Your playlists may not be saved.")
    return None


def error_actions(code: str, item_id: str | None, selected: str | None) -> tuple[BannerAction, ...]:
    """The action buttons of spec 9.1 / 5.10 for ``code`` (besides Details and Dismiss).

    ``item_id``: the item the error is about; ``selected``: the selected device's uuid, both at
    the moment the error arrived. An action that needs a missing one is left out."""
    if code == "cast_taken_over":
        return (BannerAction(_tr("Take control back"), Play()),)
    if code == "cast_device_lost":
        return (
            BannerAction(_tr("Play again"), Play()),
            BannerAction(_tr("Choose device"), Target.CHOOSE_DEVICE),
        )
    if _media_code(code):
        if item_id is None:
            return ()
        return (BannerAction(_tr("Remove item"), RemoveItems((item_id,))),)
    if code in FFMPEG_CODES or code in _NETWORK_SETTINGS_CODES:
        return (BannerAction(_tr("Open Settings"), Target.SETTINGS),)
    if code == "webstream_not_connected":  # FT2.6 (design 4.7): Settings > Web stream
        return (BannerAction(_tr("Set up..."), Target.SETTINGS),)
    if code == "webstream_listen_failed":  # FT2.3: Settings > Web stream shows the status
        return (BannerAction(_tr("Settings"), Target.SETTINGS),)
    if code in ("webstream_expired", "webstream_relay_failed", "webstream_no_video"):
        return (BannerAction(_tr("Try again"), PlayWebStream()),)
    if code.startswith("transcode_"):
        return (
            BannerAction(_tr("Retry"), Reload()),
            BannerAction(_tr("Settings"), Target.SETTINGS),
        )
    if code in NETWORK_CODES:
        choose = BannerAction(_tr("Choose device"), Target.CHOOSE_DEVICE)
        if selected is None:
            return (choose,)
        return (BannerAction(_tr("Retry"), SelectDevice(selected)), choose)
    if code in _RELOAD_CODES:
        return (BannerAction(_tr("Retry"), Reload()),)
    return ()


def settings_field(code: str) -> str | None:
    """The Settings field that fixes ``code``, for a banner's Settings action (spec 5.13.3);
    keys as in ``SettingsView.fields``. None: open Settings on the tab last shown."""
    if code in FFMPEG_CODES:
        return "ffmpeg_path"
    if code == "transcode_disk_full":
        return "temp_cap_gib"
    if code.startswith("transcode_"):
        return "hardware_accel"
    if code in _NETWORK_SETTINGS_CODES:
        return "server_ports"
    if code in ("webstream_listen_failed", "webstream_not_connected"):
        return "extension_status"
    return None


def _repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class ClampedLabel(QLabel):
    """A word-wrapped label of at most ``lines`` lines; a longer text ends in an ellipsis and the
    full text is the tooltip and the accessible name."""

    def __init__(self, lines: int) -> None:
        super().__init__(wordWrap=True)
        self.lines = lines
        self.full_text = ""

    def set_full_text(self, text: str) -> None:
        self.full_text = text
        self.setAccessibleName(text)
        self._clamp()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._clamp()

    def _clamp(self) -> None:
        width = self.contentsRect().width()
        starts = _line_starts(self.full_text, self, width) if width > 0 else []
        clamped = len(starts) > self.lines
        if clamped:
            keep = starts[: self.lines]
            rows = [self.full_text[a:b].rstrip() for a, b in itertools.pairwise(keep)]
            tail = self.full_text[keep[-1] :]
            last = self.fontMetrics().elidedText(tail, Qt.TextElideMode.ElideRight, width)
            text = "\n".join([*rows, last])
        else:
            text = self.full_text
        self.setToolTip(self.full_text if clamped else "")
        if text != self.text():
            self.setText(text)


def _line_starts(text: str, label: QLabel, width: int) -> list[int]:
    """Where each line starts when ``label`` wraps ``text`` at ``width``."""
    layout = QTextLayout(text, label.font())
    layout.beginLayout()
    starts: list[int] = []
    while (line := layout.createLine()).isValid():
        line.setLineWidth(width)
        starts.append(line.textStart())
    layout.endLayout()
    return starts


class ErrorBanner(QFrame):
    """One banner; a newer error replaces the shown one. Takeover and device lost are banners
    too (warn / danger tone, own icon, no Details)."""

    actionTriggered = Signal(object)  # BannerAction.intent: Command | Target

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAutoFillBackground(False)
        self.setProperty("banner", "danger")
        self.code: str | None = None
        self.banner_actions: tuple[BannerAction, ...] = ()
        self.action_buttons: list[QPushButton] = []
        self.icon = QLabel()
        self.message = ClampedLabel(MESSAGE_LINES)
        self.hint = ClampedLabel(HINT_LINES)
        self.hint.setProperty("role", "secondary")
        self.details = QLabel()
        self.details.setProperty("role", "caption")
        self.copy_button = QPushButton(_tr("Copy"))
        self.copy_button.setProperty("variant", "link")
        self.copy_button.setAccessibleName(_tr("Copy error code"))
        self.copy_button.clicked.connect(self.copy_details)
        self.details_button = QPushButton(_tr("Details"))
        self.details_button.setProperty("variant", "link")
        self.details_button.clicked.connect(lambda: self._show_details(True))
        self.dismiss_button = QPushButton(_tr("Dismiss"))
        self.dismiss_button.setAccessibleName(_tr("Dismiss"))
        self.dismiss_button.clicked.connect(self.dismiss)
        details_row = QHBoxLayout()
        details_row.setSpacing(SPACING["s2"])  # else it inherits the tight text spacing
        details_row.addWidget(self.details)
        details_row.addWidget(self.copy_button)
        details_row.addStretch(1)
        text = QVBoxLayout()
        text.setSpacing(2)  # tight paragraph: a 3-line message + hint + Details fits at 800x560
        text.addWidget(self.message)
        text.addWidget(self.hint)
        text.addLayout(details_row)
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(SPACING["s3"], SPACING["s2"], SPACING["s3"], SPACING["s2"])
        self._row.addWidget(self.icon)
        self._row.addLayout(text, 1)
        self._row.addWidget(self.details_button)
        self._row.addWidget(self.dismiss_button)
        self.hide()

    def show_error(
        self,
        code: str,
        item_id: str | None = None,
        selected: str | None = None,
        *,
        skipped: bool = False,
        detail: str | None = None,
    ) -> None:
        """Show ``code``; ``item_id`` and ``selected`` feed the actions (:func:`error_actions`),
        ``skipped`` the hint (:func:`error_hint`), ``detail`` the text (``user_text``)."""
        self.code = code
        self.setProperty("banner", "warn" if code in WARN_CODES else "danger")
        _repolish(self)
        icon = {"cast_taken_over": "cast", "cast_device_lost": "wifi-off"}.get(code)
        set_icon(self.icon, icon or "triangle-alert", "warn" if code in WARN_CODES else "danger")
        self.message.set_full_text(user_text(code, detail))
        hint = error_hint(code, skipped)
        self.hint.set_full_text(hint or "")
        self.hint.setVisible(hint is not None)
        self.details.setText(_tr("Error code: {code}").format(code=code))
        self._show_details(False)
        self.details_button.setVisible(icon is None)  # takeover / lost: no Details (spec 5.10)
        self.dismiss_button.show()
        self._set_actions(error_actions(code, item_id, selected))
        self.show()

    def show_reconnecting(self, device: str) -> None:
        """The Reconnecting banner (spec 5.10): warn, loader, Disconnect; no Details, no Dismiss.
        Showing it again for the same device changes nothing (keeps the button's focus)."""
        text = _tr("Lost connection to {device}. Reconnecting...").format(device=device)
        if self.code == RECONNECTING and self.message.full_text == text and not self.isHidden():
            return
        self.code = RECONNECTING
        self.setProperty("banner", "warn")
        _repolish(self)
        set_icon(self.icon, "loader", "warn")
        self.message.set_full_text(text)
        self.hint.hide()
        self._show_details(False)
        self.details_button.hide()
        self.dismiss_button.hide()
        self._set_actions((BannerAction(_tr("Disconnect"), SelectDevice(None)),))
        self.show()

    def _set_actions(self, actions: tuple[BannerAction, ...]) -> None:
        for button in self.action_buttons:
            self._row.removeWidget(button)
            button.hide()  # deleteLater runs later; it must not show meanwhile
            button.deleteLater()
        self.banner_actions = actions
        self.action_buttons = []
        for index, action in enumerate(actions):
            button = QPushButton(action.label)
            button.clicked.connect(lambda _=False, a=action: self.actionTriggered.emit(a.intent))
            self._row.insertWidget(2 + index, button)
            self.action_buttons.append(button)

    def _show_details(self, shown: bool) -> None:
        self.details.setVisible(shown)
        self.copy_button.setVisible(shown)

    def copy_details(self) -> None:
        QGuiApplication.clipboard().setText(self.details.text())

    def dismiss(self) -> None:
        self.code = None
        self.hide()


class Toast(QFrame):
    """A short message that hides itself after 4 s.

    It floats bottom-centre over its parent (not in a layout), so showing it never pushes the
    content up (spec 5.10); it follows the parent's resizes.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setAutoFillBackground(False)
        self.label = QLabel()
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 14, 8)
        row.addWidget(self.label)
        self.shadow: FloatingShadowOverlay | None = (
            FloatingShadowOverlay(self, RADIUS["md"], parent) if parent is not None else None
        )
        self._timer = QTimer(self, singleShot=True, interval=TOAST_MS)
        self._timer.timeout.connect(self.hide)
        if parent is not None:
            parent.installEventFilter(self)
        self.hide()

    def refresh_shadow(self) -> None:
        if self.shadow is not None:
            self.shadow.refresh()

    def show_message(self, text: str) -> None:
        self.label.setText(text)
        self._place()
        self.show()
        self.raise_()
        self.refresh_shadow()
        self._timer.start()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() is QEvent.Type.Resize and self.isVisible():
            self._place()
        return False

    def _place(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self.adjustSize()
        width = min(self.width(), parent.width())
        self.setGeometry(
            (parent.width() - width) // 2,
            parent.height() - self.height() - SPACING["s4"],
            width,
            self.height(),
        )
