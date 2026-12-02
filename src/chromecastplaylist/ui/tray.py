"""Tray icon (desktop spec 5.14, 5.15; M6.7.3, M11.21).

Menu: Show/Hide window, Play/Pause, Next, Previous, Web interface (checkable), Computer
(Shut down after current file, Shut down computer now...), Quit. Left click toggles the
window. The main window builds it only when the desktop has a tray; minimizing then hides the
window to the tray. Playback goes on while the window is hidden.
"""

from collections.abc import Callable

from PySide6.QtCore import QCoreApplication, QObject, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QSystemTrayIcon

from chromecastplaylist.core.commands import SetShutdownAfterCurrent, UpdateSettings
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.ui.devices import selected_device
from chromecastplaylist.ui.icons import StyledMenu, refresh_icons, set_action_icon, tray_icon
from chromecastplaylist.ui.player import current_entry

APP_NAME = "ChromecastPlaylist"


def _tr(text: str) -> str:
    return QCoreApplication.translate("tray", text)


def tooltip(s: Snapshot) -> str:
    """``{title} - {device}`` while something is loaded on a device, else the app name."""
    entry, device = current_entry(s), selected_device(s)
    if s.plan is None or entry is None or device is None:
        return APP_NAME
    return f"{entry.title} - {device.name}"


class Tray(QSystemTrayIcon):
    """The tray icon and its menu. Actions call back into the main window."""

    commandRequested = Signal(object)  # UpdateSettings | SetShutdownAfterCurrent
    powerOffRequested = Signal()  # opens the shutdown confirmation dialog

    def __init__(
        self,
        parent: QObject,
        *,
        toggle_window: Callable[[], None],
        play_pause: Callable[[], None],
        next_item: Callable[[], None],
        previous_item: Callable[[], None],
        quit_app: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self.setToolTip(APP_NAME)
        self.menu = StyledMenu()
        self.show_action = self.menu.addAction(_tr("Show window"), toggle_window)
        set_action_icon(self.show_action, "eye")
        self.play_action = self.menu.addAction(_tr("Play"), play_pause)
        set_action_icon(self.play_action, "play")
        self.next_action = self.menu.addAction(_tr("Next"), next_item)
        set_action_icon(self.next_action, "skip-forward")
        self.previous_action = self.menu.addAction(_tr("Previous"), previous_item)
        set_action_icon(self.previous_action, "skip-back")
        self.menu.addSeparator()
        self.web_action = QAction(_tr("Web interface"), self.menu, checkable=True)
        set_action_icon(self.web_action, "globe", checkable=True)
        self.web_action.toggled.connect(
            lambda on: self.commandRequested.emit(UpdateSettings(web_interface_enabled=on))
        )
        self.menu.addAction(self.web_action)
        self.menu.addSeparator()
        self.power_unavailable_action = self.menu.addAction(user_text("power_unavailable"))
        self.power_unavailable_action.setEnabled(False)
        set_action_icon(self.power_unavailable_action, "info", "text-secondary")
        self.power_unavailable_action.setVisible(False)
        self.shutdown_after_action = QAction(
            _tr("Shut down after current file"), self.menu, checkable=True
        )
        set_action_icon(self.shutdown_after_action, "timer", checkable=True)
        self.shutdown_after_action.toggled.connect(
            lambda on: self.commandRequested.emit(SetShutdownAfterCurrent(on))
        )
        self.menu.addAction(self.shutdown_after_action)
        self.shutdown_now_action = self.menu.addAction(
            _tr("Shut down computer now..."), self.powerOffRequested.emit
        )
        set_action_icon(self.shutdown_now_action, "power", "danger")
        self.menu.addSeparator()
        self.quit_action = self.menu.addAction(_tr("Quit"), quit_app)
        set_action_icon(self.quit_action, "log-out")
        self.refresh_icon()
        self.setContextMenu(self.menu)
        self.activated.connect(
            lambda reason: toggle_window() if reason is self.ActivationReason.Trigger else None
        )

    def refresh_icon(self) -> None:
        """Recolour the mono app glyph and tray menu icons when the theme changes."""
        self.setIcon(tray_icon())
        refresh_icons(self.menu)

    def show_state(
        self, s: Snapshot, *, window_shown: bool, playing: bool, can_play: bool, transport: bool
    ) -> None:
        self.setToolTip(tooltip(s))
        self.show_action.setText(_tr("Hide window") if window_shown else _tr("Show window"))
        set_action_icon(self.show_action, "eye-off" if window_shown else "eye")
        self.play_action.setText(_tr("Pause") if playing else _tr("Play"))
        set_action_icon(self.play_action, "pause" if playing else "play")
        self.play_action.setEnabled(can_play)
        self.next_action.setEnabled(transport)
        self.previous_action.setEnabled(transport)
        self.web_action.blockSignals(True)
        self.web_action.setChecked(s.settings.web_interface_enabled)
        self.web_action.blockSignals(False)
        power = s.power
        self.power_unavailable_action.setVisible(not power.can_shutdown)
        self.shutdown_after_action.setEnabled(power.can_shutdown)
        self.shutdown_after_action.blockSignals(True)
        self.shutdown_after_action.setChecked(power.shutdown_after_current)
        self.shutdown_after_action.blockSignals(False)
        self.shutdown_now_action.setEnabled(power.can_shutdown)
