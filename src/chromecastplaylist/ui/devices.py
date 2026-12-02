"""Device pill, device popup and Devices view (desktop spec 5.2).

Widgets render a :class:`Snapshot` and emit intents (``intentTriggered``: a :class:`Command` or a
:class:`Target`); the main window dispatches them. Nothing here reads core internals.
"""

from PySide6.QtCore import QCoreApplication, Qt, Signal
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.commands import (
    AddManualDevice,
    RemoveManualDevice,
    SelectDevice,
    SetProfileOverride,
)
from chromecastplaylist.core.device_manager import normalize_manual_host
from chromecastplaylist.core.errors import ManualHostError, user_text
from chromecastplaylist.core.events import DeviceSummary, Snapshot
from chromecastplaylist.ui.derived import DeviceStatus, UiMemory, device_status, shown_status
from chromecastplaylist.ui.icons import set_action_icon, set_icon
from chromecastplaylist.ui.notices import Target
from chromecastplaylist.ui.theme.glass import apply_glass_menu, install_combo_dropdown_style
from chromecastplaylist.ui.theme.tokens import ICON, SPACING

PILL_HEIGHT = 56
PILL_MAX_WIDTH = 400
MENU_WIDTH = 320


def _tr(text: str) -> str:
    return QCoreApplication.translate("devices", text)


def _repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def selected_device(s: Snapshot) -> DeviceSummary | None:
    return next((d for d in s.devices.available if d.uuid == s.devices.selected), None)


def device_icon(cast_type: str) -> str:
    """``monitor`` for video devices, ``speaker`` for audio devices and groups."""
    return "speaker" if cast_type in ("audio", "group") else "monitor"


def status_text(status: DeviceStatus, s: Snapshot) -> str:
    """The status line of a selected device (pill, Devices view card)."""
    if status is DeviceStatus.CONNECTING:
        return _tr("Connecting...")
    if status is DeviceStatus.RECONNECTING:
        return _tr("Reconnecting...")
    if status is DeviceStatus.UNREACHABLE:
        return _tr("Not reachable")
    device = selected_device(s)
    model = device.model_name if device is not None and device.model_name else "Chromecast"
    return _tr("{model} - Connected").format(model=model)


_DOT_ROLE = {
    DeviceStatus.CONNECTED: "ok",
    DeviceStatus.CONNECTING: "accent-text",
    DeviceStatus.NONE: "text-muted",
    DeviceStatus.RECONNECTING: "warn",
    DeviceStatus.UNREACHABLE: "danger",
}


class DevicePill(QFrame):
    """The header card showing the selected device; one focusable button (spec 5.2)."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("card", "true")
        self.setFixedHeight(PILL_HEIGHT)
        self.setMaximumWidth(PILL_MAX_WIDTH)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.icon = QLabel()
        self.name = QLabel()
        self.name.setProperty("role", "card-title")
        self.dot = QLabel()
        self.status = QLabel()
        self.status.setProperty("role", "secondary")
        self.chevron = QLabel()
        set_icon(self.chevron, "chevron-down", "text-secondary")
        status_row = QHBoxLayout()
        status_row.setSpacing(SPACING["s2"])
        status_row.addWidget(self.dot)
        status_row.addWidget(self.status, 1)
        middle = QVBoxLayout()
        middle.setSpacing(0)
        middle.addWidget(self.name)
        middle.addLayout(status_row)
        row = QHBoxLayout(self)
        row.setContentsMargins(SPACING["s4"], 0, SPACING["s4"], 0)
        row.setSpacing(SPACING["s3"])
        row.addWidget(self.icon)
        row.addLayout(middle, 1)
        row.addWidget(self.chevron)

    def show_snapshot(self, s: Snapshot, searching: bool, memory: UiMemory | None = None) -> None:
        status = device_status(s) if memory is None else shown_status(s, memory)
        device = selected_device(s)
        set_icon(
            self.icon,
            device_icon(device.cast_type if device else "cast"),
            "accent-text",
            ICON["xl"],
        )
        set_icon(
            self.dot, "dot-hollow" if status is DeviceStatus.NONE else "dot", _DOT_ROLE[status], 8
        )
        if status is DeviceStatus.NONE:
            name = _tr("Choose a device")
            text = (
                _tr("Searching...")
                if searching
                else _tr("{n} found").format(n=len(s.devices.available))
            )
        else:
            name = device.name if device is not None else _tr("Chromecast")
            text = status_text(status, s)
        self.name.setText(name)
        self.status.setText(text)
        self.setAccessibleName(_tr("Device: {name}, {status}").format(name=name, status=text))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
        else:
            super().keyPressEvent(event)


class DeviceMenu(QMenu):
    """The pill's popup; :meth:`fill` again while open keeps it live.

    shortcut: a QMenu, so it does not cap at 6 rows with its own scroll (it scrolls at the screen
    edge); upgrade to a custom popup frame if long device lists turn up."""

    intentTriggered = Signal(object)  # Command | Target

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        apply_glass_menu(self)
        self.setMinimumWidth(MENU_WIDTH)

    def fill(self, s: Snapshot, searching: bool) -> None:
        self.clear()
        selected = s.devices.selected
        for device in s.devices.available:
            label = device.name if not device.model_name else f"{device.name}\t{device.model_name}"
            action = self.addAction(label)
            action.setCheckable(True)
            action.setChecked(device.uuid == selected)
            set_action_icon(action, device_icon(device.cast_type), checkable=True)
            if device.uuid != selected:
                command = SelectDevice(device.uuid)
                action.triggered.connect(lambda _=False, c=command: self.intentTriggered.emit(c))
        if searching:
            searching_action = self.addAction(_tr("Searching..."))
            set_action_icon(searching_action, "loader")
            searching_action.setEnabled(False)
        self.addSeparator()
        if selected is not None:
            disconnect = self.addAction(_tr("Disconnect"))
            set_action_icon(disconnect, "wifi-off")
            disconnect.triggered.connect(lambda: self.intentTriggered.emit(SelectDevice(None)))
        enter_ip = self.addAction(_tr("Enter IP address..."))
        set_action_icon(enter_ip, "plus")
        enter_ip.triggered.connect(lambda: self.intentTriggered.emit(Target.ENTER_IP))
        manage = self.addAction(_tr("Manage devices"))
        set_action_icon(manage, "settings")
        manage.triggered.connect(lambda: self.intentTriggered.emit(Target.DEVICES))


class DevicesView(QWidget):
    """Device cards with "Use this device" and a profile choice, manual address entry and the
    list of entered addresses (spec 5.2, 4)."""

    intentTriggered = Signal(object)  # Command

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        title = QLabel(_tr("Devices"))
        title.setProperty("role", "page-title")
        self.cards: dict[str, QFrame] = {}
        self.empty = QLabel()
        self.empty.setProperty("role", "secondary")
        self.ip_field = QLineEdit()
        self.ip_field.setPlaceholderText("192.0.2.10")
        self.ip_field.setAccessibleName(_tr("IP address"))
        self.ip_field.textEdited.connect(lambda _: self._set_field_error(None))
        self.ip_field.returnPressed.connect(self.add_manual)
        self.add_button = QPushButton(_tr("Add"))
        self.add_button.clicked.connect(self.add_manual)
        self.ip_error = QLabel(wordWrap=True)
        self.ip_error.setProperty("role", "danger")
        self.ip_error.hide()
        self.manual_rows: dict[str, QWidget] = {}
        self.manual_title = QLabel(_tr("Added addresses"))
        self.manual_title.setProperty("role", "secondary")
        self.manual_title.hide()
        self._list = QVBoxLayout()
        self._list.setSpacing(SPACING["s2"])
        self._manual = QVBoxLayout()
        self._manual.setSpacing(SPACING["s2"])
        entry_label = QLabel(_tr("Add a device by IP address"))
        entry_label.setProperty("role", "card-title")
        entry = QHBoxLayout()
        entry.addWidget(self.ip_field, 1)
        entry.addWidget(self.add_button)
        body = QWidget()
        column = QVBoxLayout(body)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(SPACING["s3"])
        column.addWidget(title)
        column.addWidget(self.empty)
        column.addLayout(self._list)
        column.addSpacing(SPACING["s4"])
        column.addWidget(entry_label)
        column.addLayout(entry)
        column.addWidget(self.ip_error)
        column.addSpacing(SPACING["s2"])
        column.addWidget(self.manual_title)
        column.addLayout(self._manual)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setObjectName("GlassViewport")
        scroll.setAutoFillBackground(False)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)  # cards shrink
        scroll.viewport().setObjectName("GlassViewport")
        scroll.viewport().setAutoFillBackground(False)
        scroll.setWidget(body)
        body.setObjectName("GlassViewport")
        body.setAutoFillBackground(False)
        self.scroll_area = scroll
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

    def show_snapshot(self, s: Snapshot, searching: bool, memory: UiMemory | None = None) -> None:
        _clear(self._list)
        self.cards = {}
        status = device_status(s) if memory is None else shown_status(s, memory)  # as the pill
        for device in s.devices.available:
            card = self._card(s, device, status)
            self.cards[device.uuid] = card
            self._list.addWidget(card)
        self.empty.setVisible(not s.devices.available)
        self.empty.setText(_tr("Searching...") if searching else _tr("No devices found"))
        _clear(self._manual)
        self.manual_rows = {}
        self.manual_title.setVisible(bool(s.devices.manual))
        names = {d.uuid: d.name for d in s.devices.available}
        for manual in s.devices.manual:
            row = self._manual_row(manual.host, names.get(manual.uuid or ""))
            self.manual_rows[manual.host] = row
            self._manual.addWidget(row)

    def _card(self, s: Snapshot, device: DeviceSummary, status: DeviceStatus) -> QFrame:
        card = QFrame()
        card.setProperty("card", "true")
        in_use = device.uuid == s.devices.selected
        name = QLabel(device.name, wordWrap=True)  # wraps instead of widening the card (Beside)
        name.setProperty("role", "card-title")
        model = device.model_name or "Chromecast"
        if not in_use:
            meta_text = _tr("{model} - Available").format(model=model)
        elif status is DeviceStatus.CONNECTED:
            meta_text = status_text(status, s)  # already "{model} - Connected"
        else:
            meta_text = _tr("{model} - {state}").format(model=model, state=status_text(status, s))
        meta = QLabel(meta_text, wordWrap=True)
        meta.setProperty("role", "secondary")
        text = QVBoxLayout()
        text.addWidget(name)
        text.addWidget(meta)
        profile = QComboBox()
        install_combo_dropdown_style(profile)
        profile.setAccessibleName(_tr("Profile for {name}").format(name=device.name))
        profile.setMinimumContentsLength(8)  # shrinks in the Beside layout instead of overflowing
        profile.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        profile.addItem(_tr("Auto"), None)
        for option in s.devices.profiles:
            profile.addItem(option.name, option.id)
        profile.setCurrentIndex(max(0, profile.findData(device.profile_override)))
        profile.activated.connect(
            lambda index, uuid=device.uuid, box=profile: self.intentTriggered.emit(
                SetProfileOverride(uuid, box.itemData(index))
            )
        )
        profile_label = QLabel(_tr("Profile"))
        profile_label.setProperty("role", "secondary")
        profile_label.setBuddy(profile)
        icon = QLabel()
        set_icon(icon, device_icon(device.cast_type), "accent-text", ICON["xl"])
        if in_use:
            use: QWidget = QLabel(_tr("In use"))
            use.setProperty("role", "accent")
        else:
            button = QPushButton(_tr("Use this device"))
            button.setProperty("variant", "primary")
            command = SelectDevice(device.uuid)
            button.clicked.connect(lambda _=False, c=command: self.intentTriggered.emit(c))
            use = button
        use.setObjectName("use")
        top = QHBoxLayout()
        top.setSpacing(SPACING["s3"])
        top.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        top.addLayout(text, 1)
        top.addWidget(use)
        bottom = QHBoxLayout()  # own line, so the card fits the Beside layout
        bottom.setContentsMargins(ICON["xl"] + SPACING["s3"], 0, 0, 0)  # under the name
        bottom.addWidget(profile_label)
        bottom.addWidget(profile)
        bottom.addStretch(1)
        rows = QVBoxLayout(card)
        rows.setContentsMargins(SPACING["s4"], SPACING["s3"], SPACING["s4"], SPACING["s3"])
        rows.addLayout(top)
        rows.addLayout(bottom)
        return card

    def _manual_row(self, host: str, found: str | None) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        address = QLabel(host)
        address.setProperty("mono", "true")
        state = QLabel(_tr("Found: {name}").format(name=found) if found else _tr("Not answering"))
        state.setObjectName("state")
        state.setProperty("role", "secondary")
        remove = QPushButton(_tr("Remove"))
        remove.setAccessibleName(_tr("Remove {host}").format(host=host))
        remove.clicked.connect(lambda: self.intentTriggered.emit(RemoveManualDevice(host)))
        layout.addWidget(address)
        layout.addWidget(state, 1)
        layout.addWidget(remove)
        return row

    def add_manual(self) -> None:
        """Check the address locally (same rule as the core), then send ``AddManualDevice``."""
        text = self.ip_field.text()
        try:
            normalize_manual_host(text)
        except ManualHostError:
            self.show_field_error("manual_host_invalid")
            return
        self.ip_field.clear()
        self.intentTriggered.emit(AddManualDevice(text.strip()))

    def show_field_error(self, code: str) -> None:
        """A rejected address (local check or ``manual_host_invalid`` from the core)."""
        self._set_field_error(user_text(code))

    def _set_field_error(self, text: str | None) -> None:
        self.ip_field.setProperty("invalid", "true" if text else "false")
        _repolish(self.ip_field)
        self.ip_error.setText(text or "")
        self.ip_error.setVisible(text is not None)

    def focus_ip(self) -> None:
        self.ip_field.setFocus(Qt.FocusReason.OtherFocusReason)


def _clear(layout: QVBoxLayout) -> None:
    while (item := layout.takeAt(0)) is not None:
        if (widget := item.widget()) is not None:
            widget.hide()  # deleteLater runs later; it must not show meanwhile
            widget.deleteLater()
