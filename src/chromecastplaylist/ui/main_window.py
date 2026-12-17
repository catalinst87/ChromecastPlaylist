"""The main window (desktop spec 3, 4, 5.1-5.3, 5.10): sidebar, header with the device pill,
banner, the view stack, the now-playing panel and the player bar frame.

M6.3 builds the shell, M6.4 the player bar and the panel contents (``ui/player.py``), M6.5 the
Playlist view, the Add menu and the File menu (``ui/playlist.py``), M6.12 the Queue and Library
views (``ui/queue.py``, ``ui/library.py``) and the drag-over frame, M6.6 the track menus, the
subtitle Delay and style dialog and the "Why transcoding?" panel (``ui/tracks.py``); M6.7 the
Settings view (``ui/settings_view.py``), the Continue card (``ui/continue_card.py``), the
playback shortcuts and the tray icon (``ui/tray.py``); M7.16 the Tools menu's Web interface
toggle, its dialog (``ui/web_dialog.py``) and the one-time notice before it is first turned on.

Closing the window quits the app (user decision 2026-11-20). The app does not quit on "last
window closed" (``app.py`` turns that off), so hiding the window to the tray (M6.7.3) or closing
a dialog while it is hidden never ends the app; only :meth:`closeEvent` and the tray's Quit do.

The Now playing layout (Overlay / Beside the list / Below the list, spec 3.3), the splitter
sizes, Density and Reduce effects (spec 5.13) are UI-only and live in ``QSettings``, not in the
core settings. Controls with a shortcut show it in their tooltip ("Next (N)", spec 8).
"""

import asyncio
import concurrent.futures
import contextlib
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QObject,
    QPoint,
    QRect,
    QRectF,
    QSettings,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QHelpEvent,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QBoxLayout,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QSystemTrayIcon,
    QTabBar,
    QTextEdit,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core import device_profile, diagnostics
from chromecastplaylist.core.commands import (
    Command,
    PowerOffNow,
    Seek,
    SelectDevice,
    SetMuted,
    SetShutdownAfterCurrent,
    SetVolume,
    UpdateSettings,
)
from chromecastplaylist.core.errors import ChromecastPlaylistError, user_text
from chromecastplaylist.core.events import (
    PlayerState,
    Snapshot,
    TrackKind,
    WebStreamPhase,
    WebStreamState,
)
from chromecastplaylist.core.extension_listener import ExtensionState
from chromecastplaylist.core.packaging import install_extension
from chromecastplaylist.ui import derived
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.continue_card import CARD_HEIGHT
from chromecastplaylist.ui.derived import DeviceStatus
from chromecastplaylist.ui.devices import DeviceMenu, DevicePill, DevicesView
from chromecastplaylist.ui.extension_dialog import PairDialog
from chromecastplaylist.ui.icons import (
    StyledMenu,
    app_icon,
    current_scheme,
    icon,
    refresh_icons,
    set_action_icon,
    set_icon,
)
from chromecastplaylist.ui.library import LibraryAction, LibraryView
from chromecastplaylist.ui.notices import (
    NETWORK_CODES,
    RECONNECTING,
    TOAST_CODES,
    ErrorBanner,
    Target,
    Toast,
    settings_field,
)
from chromecastplaylist.ui.player import (
    SHORTCUT,
    ActionToolButton,
    NowPlayingLayout,
    NowPlayingView,
    PlayerBar,
    controls,
    inspector_empty,
)
from chromecastplaylist.ui.playlist import (
    Density,
    FileDialogs,
    PlaylistView,
    scrolling,
    set_reduce_effects,
)
from chromecastplaylist.ui.power import (
    ConfirmShutdownDialog,
    PowerBanner,
    make_menu_heading,
    make_menu_unavailable_hint,
)
from chromecastplaylist.ui.queue import QueueView
from chromecastplaylist.ui.settings_view import SettingsView
from chromecastplaylist.ui.sidebar import Sidebar, View
from chromecastplaylist.ui.theme import color, glass, tokens
from chromecastplaylist.ui.theme.glass import (
    FloatingShadowOverlay,
    GlassBackdrop,
    apply_glass_menu,
    install_contact_shadow,
    refresh_contact_shadows,
)
from chromecastplaylist.ui.theme.tokens import CONTROL, ICON, RADIUS, SPACING, TYPE
from chromecastplaylist.ui.tracks import PlanDialog, SubtitleDialog, TrackMenus, popup_at
from chromecastplaylist.ui.tray import Tray
from chromecastplaylist.ui.web_dialog import WebDialog
from chromecastplaylist.ui.web_stream import WebStreamView, is_safe_http_url

VIEW_PANE_MIN_W = 360
SPLITTER_HANDLE = SPACING["s2"]  # 8 px (matches gap above PlayerBar)
OVERLAY_HEIGHT = 236
OVERLAY_EMPTY_HEIGHT = 148
PANEL_DEFAULT = {"beside": 288, "below": 196}
PANEL_MIN = {"beside": 256, "below": 176}
_WARN_STATUS = frozenset({DeviceStatus.NONE, DeviceStatus.UNREACHABLE, DeviceStatus.RECONNECTING})
_LATER = "Available in a later version"
_FIT_EVENTS = frozenset(
    {QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.Resize, QEvent.Type.LayoutRequest}
)
SEEK_STEP_S = {False: 10.0, True: 60.0}  # Left / Right, with Shift (spec 8.1)
VOLUME_STEP = 0.05  # Up / Down
_ARROWS = frozenset({Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down})
_LETTERS = frozenset(
    {Qt.Key.Key_A, Qt.Key.Key_M, Qt.Key.Key_N, Qt.Key.Key_P, Qt.Key.Key_S, Qt.Key.Key_X}
)
DENSITY_KEY = "appearance/density"
REDUCE_EFFECTS_KEY = "appearance/reduceEffects"
WEB_NOTICE_KEY = "web/noticeShown"  # the first-enable notice was accepted once (spec 5.11)
WEB_NOTICE = (
    "The web interface lets anyone on your network who knows the PIN control playback and add "
    "files from your library folders. It listens on port {port}. You may need to allow that "
    "port in your firewall."
)
_TYPING = (QLineEdit, QAbstractSpinBox, QComboBox, QTextEdit, QPlainTextEdit)
_ARROW_OWNERS = (QAbstractItemView, QAbstractSlider, QTabBar)


def focus_keeps_key(focus: QWidget, key: Qt.Key, modifiers: Qt.KeyboardModifier) -> bool:
    """True when ``focus`` gets the key instead of a single-key shortcut (spec 8.1): text
    fields, spin boxes and combo boxes keep every single key; lists, sliders and tab bars keep
    the arrows; a focused control (button, check box, the device pill, ...) keeps Space, which
    presses it. Space plays/pauses on a list, a slider or a container."""
    if modifiers & ~Qt.KeyboardModifier.ShiftModifier & ~Qt.KeyboardModifier.KeypadModifier:
        return False  # Ctrl / Alt shortcuts are not single-key ones
    if key not in _ARROWS and key not in _LETTERS and key is not Qt.Key.Key_Space:
        return False
    if isinstance(focus, _TYPING):
        return True
    if key in _ARROWS:
        return isinstance(focus, _ARROW_OWNERS)
    if key is not Qt.Key.Key_Space or isinstance(focus, QAbstractItemView | QAbstractSlider):
        return False
    return bool(focus.focusPolicy() & Qt.FocusPolicy.TabFocus)


def tip_with_key(widget: QWidget) -> str | None:
    """The tooltip of an enabled widget that has a shortcut, with the key: "Next (N)" (spec 8).
    None: the widget's own tooltip stands (no shortcut, disabled, or nothing to show)."""
    key = widget.property(SHORTCUT)
    tip = widget.toolTip() or widget.accessibleName()
    if not key or not tip or not widget.isEnabled():
        return None
    return f"{tip} ({QKeySequence(key).toString(QKeySequence.SequenceFormat.NativeText)})"


class ShortcutGuard(QObject):
    """Application event filter: a key the focused widget keeps (:func:`focus_keeps_key`) is
    claimed in ``ShortcutOverride``, so the widget gets the key press and no shortcut fires.
    A tooltip of a control with a shortcut gets the key added (:func:`tip_with_key`).
    Clicking outside the currently focused widget in the window clears its focus so buttons,
    sidebar items and rows do not keep a focus ring when clicking empty space or tool buttons."""

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        self.window = window

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() is QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and isinstance(watched, QWidget)
            and watched.window() is self.window
        ):
            focused = QApplication.focusWidget()
            if (
                focused is not None
                and focused.window() is self.window
                and watched is not focused
                and not focused.isAncestorOf(watched)
            ):
                focused.clearFocus()
        if (
            event.type() is QEvent.Type.ToolTip
            and isinstance(event, QHelpEvent)
            and isinstance(watched, QWidget)
            and (tip := tip_with_key(watched)) is not None
        ):
            QToolTip.showText(event.globalPos(), tip, watched)
            return True
        if (
            event.type() is QEvent.Type.ShortcutOverride
            and isinstance(event, QKeyEvent)
            and isinstance(watched, QWidget)
            and watched.window() is self.window
            and focus_keeps_key(watched, Qt.Key(event.key()), event.modifiers())
        ):
            event.accept()
            return True
        return False


log = logging.getLogger(__name__)


def _tr(text: str) -> str:
    return QCoreApplication.translate("main_window", text)


def _round_button(name: str, size: int, accessible: str) -> QToolButton:
    button = QToolButton()
    button.setProperty("round", str(size))
    button.setFixedSize(size, size)
    button.setAccessibleName(accessible)
    button.setToolTip(accessible)
    set_icon(button, name)
    return button


def _placeholder(title: str) -> QWidget:
    """A view whose content comes in a later step."""
    page = QWidget()
    column = QVBoxLayout(page)
    column.setContentsMargins(0, 0, 0, 0)
    label = QLabel(title)
    label.setProperty("role", "page-title")
    later = QLabel(_tr(_LATER))
    later.setProperty("role", "secondary")
    column.addWidget(label)
    column.addWidget(later)
    column.addStretch(1)
    return page


class DropFrame(QWidget):
    """Spec 6 "Drag over window": a 2 px dashed ``accent-border`` frame over the views and
    "Drop to add to {playlist}" while files are dragged over the window. It takes no mouse or
    drag events, so the list under it still draws its insertion line and gets the drop."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.text = ""
        self.hide()

    def paintEvent(self, event: QPaintEvent) -> None:
        scheme = current_scheme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(color(scheme, "accent-border"), 2, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        radius = RADIUS["md"]
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), radius, radius)
        font = QFont(self.font())
        size, weight = TYPE["card-title"]
        font.setPixelSize(size)
        font.setWeight(QFont.Weight(weight))
        painter.setFont(font)
        metrics = painter.fontMetrics()
        pad = SPACING["s4"]
        width = min(metrics.horizontalAdvance(self.text) + 2 * pad, self.width() - 2 * pad)
        height = metrics.height() + SPACING["s4"]
        pill = QRect(
            (self.width() - width) // 2, self.height() - height - SPACING["s4"], width, height
        )
        painter.setPen(QPen(color(scheme, "accent-border"), 1))
        painter.setBrush(color(scheme, "surface-raised"))
        painter.drawRoundedRect(QRectF(pill), radius, radius)
        painter.setPen(color(scheme, "accent-text"))
        text = metrics.elidedText(self.text, Qt.TextElideMode.ElideRight, width - 2 * pad)
        painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.end()


class MainWindow(QMainWindow):
    diagnosticsDone = Signal(bool)  # saved; emitted on the diagnostics worker thread (queued)
    profileAsked = Signal(str, object)  # question, Future for the answer; core thread (queued)
    profileDone = Signal(str, object, object)  # uuid, summary or None, error code or None

    def __init__(
        self,
        bridge: CoreBridge,
        ui_settings: QSettings | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self.bridge = bridge
        self.ui_settings = ui_settings or QSettings("ChromecastPlaylist", "ChromecastPlaylist")
        self._clock = clock
        self._since = clock()  # start of "Searching..." (app start or popup opened)
        self.narrow = False
        self.setWindowTitle("ChromecastPlaylist")
        self.setWindowIcon(app_icon())  # dialogs parented to the window inherit it
        self.setMinimumSize(*tokens.MIN_WINDOW)

        self.sidebar = Sidebar()
        self.content = QWidget()
        self.content.setObjectName("Content")
        self.content.setAutoFillBackground(False)
        column = QVBoxLayout(self.content)
        column.setContentsMargins(SPACING["s6"], SPACING["s4"], SPACING["s6"], 0)
        column.setSpacing(SPACING["s2"])

        # Header (spec 3.1, 5.3): pill + stretch + Search, Add, Overflow.
        self.pill = DevicePill()
        self.searching_line = QProgressBar()
        self.searching_line.setRange(0, 0)  # indeterminate
        self.searching_line.setTextVisible(False)
        self.searching_line.setMaximumWidth(self.pill.maximumWidth())
        self.searching_line.setAccessibleName(_tr("Searching for devices"))
        pill_column = QVBoxLayout()
        pill_column.setSpacing(2)
        pill_column.addWidget(self.pill)
        pill_column.addWidget(self.searching_line)
        # Web interface indicator (spec 5.11.3): shown while the interface is on (_render_web);
        # made before Search so the Tab order is pill, indicator, Search.
        self.web_indicator = _round_button("globe", CONTROL["button-md"], "")
        self.web_indicator.hide()
        self.search_button = _round_button("search", CONTROL["button-md"], _tr("Search"))
        self.add_button = QPushButton(_tr("Add"))
        self.add_button.setProperty("variant", "primary")
        self.add_button.setMinimumWidth(84)
        self.add_button.setFixedHeight(CONTROL["button-md"])
        set_icon(self.add_button, "plus")
        self.search_button.setEnabled(False)  # search is not part of M6.5
        self.search_button.setToolTip(_tr(_LATER))
        self.add_menu = QMenu(self)
        apply_glass_menu(self.add_menu)
        self.add_button.setMenu(self.add_menu)
        self.overflow_button = _round_button("ellipsis", CONTROL["button-md"], _tr("More"))
        self.overflow_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.overflow_menu = QMenu(self)
        apply_glass_menu(self.overflow_menu)
        self.overflow_button.setMenu(self.overflow_menu)
        header = QHBoxLayout()
        header.setSpacing(SPACING["s2"])
        header.addLayout(pill_column, 1)
        header.addStretch(1)
        header.addWidget(self.web_indicator)
        header.addWidget(self.search_button)
        header.addWidget(self.add_button)
        header.addWidget(self.overflow_button)
        header_box = QWidget()
        header_box.setAutoFillBackground(False)
        header_box.setFixedHeight(CONTROL["header"] + 4)
        header_box.setLayout(header)
        header.setContentsMargins(0, 0, 0, 0)

        self.power_banner = PowerBanner()
        self.banner = ErrorBanner()
        self.toast = Toast(self.content)  # floats over the content (spec 5.10)
        self.drop_frame = DropFrame(self.content)

        # Views (spec 4) and the now-playing panel (3.3).
        self.stack = QStackedWidget()
        self.stack.setObjectName("MainStack")
        self.stack.setAutoFillBackground(False)
        self.devices_view = DevicesView()
        self.dialogs = FileDialogs(self)
        self.playlist_view = PlaylistView(self.ui_settings, self.dialogs)
        self.queue_view = QueueView()
        self.library_view = LibraryView()
        self.web_stream_view = WebStreamView(
            poster_provider=bridge.web_stream_poster,
            favicon_provider=bridge.web_stream_favicon,
            url_provider=bridge.web_stream_page_url,
        )
        self._last_web_page_key: str | None = None
        self.settings_view = SettingsView()
        built: dict[View, QWidget] = {
            View.PLAYLIST: self.playlist_view,
            View.QUEUE: self.queue_view,
            View.LIBRARY: self.library_view,
            View.WEB_STREAM: self.web_stream_view,
            View.DEVICES: self.devices_view,
            View.SETTINGS: self.settings_view,
        }
        for view in View:
            self.stack.addWidget(built.get(view) or _placeholder(self.sidebar.labels[view]))
        self.panel = QFrame()
        self.panel.setObjectName("NowPlayingPanel")
        self.panel.setAutoFillBackground(False)
        self.now_playing = NowPlayingView()
        self.collapse_button = self.now_playing.collapse_button
        self.panel_title = self.now_playing.title
        self.panel_layout = QVBoxLayout(self.panel)
        self.panel_layout.setContentsMargins(
            SPACING["s3"], SPACING["s3"], SPACING["s3"], SPACING["s3"]
        )
        self.panel_layout.setSpacing(0)
        # The panel body scrolls (vertical only) rather than raise the window minimum on short
        # windows or when banners are shown (spec 3.3).
        self.panel_body = scrolling(self.now_playing)
        self.panel_body.setObjectName("PanelBody")
        self.panel_body.setAutoFillBackground(False)
        self.panel_body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.panel_body.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # no extra Tab stop
        # the panel's fill shows through (QScrollArea.setWidget turns the widget's fill on)
        self.panel_body.viewport().setObjectName("GlassViewport")
        self.panel_body.viewport().setAutoFillBackground(False)
        self.now_playing.setAutoFillBackground(False)
        self.panel_layout.addWidget(self.panel_body, 1)

        # Collapsed accordion floating pill tab (Option B, spec 3.3.3)
        self.accordion_tab_holder = QWidget()
        self.accordion_tab_holder.setObjectName("AccordionTabHolder")
        self.accordion_tab_holder.setAutoFillBackground(False)
        self.accordion_tab = ActionToolButton(self.accordion_tab_holder)
        self.accordion_tab.setObjectName("AccordionTab")
        self.accordion_tab.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.accordion_tab.setAccessibleName(_tr("Show playing file info"))
        self.accordion_tab.setToolTip(_tr("Show file info"))
        self.accordion_tab.setProperty(SHORTCUT, "Ctrl+I")
        install_contact_shadow(self.accordion_tab)
        self._accordion_layout = QBoxLayout(
            QBoxLayout.Direction.TopToBottom, self.accordion_tab_holder
        )
        self._accordion_layout.setSpacing(0)
        self._accordion_layout.addStretch(1)
        self._accordion_layout.addWidget(self.accordion_tab, 0, Qt.AlignmentFlag.AlignCenter)
        self._accordion_layout.addStretch(1)
        self.accordion_tab.clicked.connect(self.expand_docked_panel)
        self.accordion_tab_holder.hide()

        self.splitter = QSplitter()
        self.splitter.setAutoFillBackground(False)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(SPLITTER_HANDLE)
        # The banner borrows its height from this pane, which scrolls instead (_fit_view_pane).
        self.view_pane = scrolling(self.stack)
        self.view_pane.setObjectName("ViewPane")
        self.view_pane.setAutoFillBackground(False)
        self.view_pane.viewport().setObjectName("GlassViewport")
        self.view_pane.viewport().setAutoFillBackground(False)
        self.stack.setAutoFillBackground(False)
        self.view_pane.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view_pane.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # no extra Tab stop
        self.splitter.addWidget(self.view_pane)
        self.splitter.splitterMoved.connect(self._save_splitter)

        column.addWidget(header_box)
        column.addWidget(self.power_banner)  # index 1: above ErrorBanner (spec 5.15)
        column.addWidget(self.banner)
        column.addWidget(self.splitter, 1)
        # Parent panel and accordion tab to content after splitter (and before player_bar) so
        # docked Tab order stays View -> #PanelCollapseButton / #AccordionTab -> PlayerBar.
        self.panel.setParent(self.content)
        self.panel.hide()
        self.accordion_tab_holder.setParent(self.content)
        self.accordion_tab_holder.hide()
        self.panel_shadow = FloatingShadowOverlay(self.panel, RADIUS["player"], self.content)

        # Player bar (spec 5.7).
        self.player_bar = PlayerBar()
        self.expand_button = self.player_bar.expand_button
        self.expand_button.clicked.connect(self.toggle_overlay)
        self.bar_title = self.player_bar.title

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self.sidebar)
        body.addWidget(self.content, 1)
        self.backdrop = GlassBackdrop()
        root_column = QVBoxLayout(self.backdrop)
        root_column.setContentsMargins(0, 0, 0, 0)
        root_column.setSpacing(0)
        root_column.addLayout(body, 1)
        bar_box = QHBoxLayout()
        bar_box.setContentsMargins(SPACING["s4"], SPACING["s2"], SPACING["s4"], SPACING["s4"])
        bar_box.addWidget(self.player_bar)
        root_column.addLayout(bar_box)
        self.backdrop.add_shadow_target(self.pill, RADIUS["lg"])
        self.backdrop.add_shadow_target(self.player_bar, RADIUS["player"])
        self.backdrop.add_shadow_target(
            self.panel, RADIUS["player"], when=lambda: self.panel.parentWidget() is not self.content
        )
        self.setCentralWidget(self.backdrop)

        self.device_menu = DeviceMenu(self)
        self.track_menus = TrackMenus(self)
        for button, kind in (
            (self.player_bar.subtitles_button, TrackKind.SUBTITLE),
            (self.player_bar.audio_button, TrackKind.AUDIO),
        ):
            self.track_menus.attach(button, kind)
        self.subtitle_dialog: SubtitleDialog | None = None  # built on first use
        self.plan_dialog: PlanDialog | None = None
        self.web_dialog: WebDialog | None = None
        self.pair_dialog: PairDialog | None = None  # the browser extension asks to connect
        self._extension: ExtensionState | None = None
        self.web_notice: QMessageBox | None = None  # open while it asks
        self.shutdown_dialog: ConfirmShutdownDialog | None = None
        self._build_actions()
        self._discovery_timer = QTimer(self, singleShot=True)
        self._discovery_timer.timeout.connect(self._render_devices)
        self._discovery_timer.start(int(derived.DISCOVERY_S * 1000))

        self.sidebar.navigated.connect(lambda view: self.stack.setCurrentIndex(int(view)))
        self.stack.currentChanged.connect(lambda _i: self._sync_view_pane_hbar())
        self.pill.clicked.connect(self.open_device_menu)
        self.device_menu.intentTriggered.connect(self.carry_out)
        self.devices_view.intentTriggered.connect(self.carry_out)
        self.power_banner.commandRequested.connect(self.carry_out)
        self.power_banner.installEventFilter(self)
        self.banner.actionTriggered.connect(self.carry_out)
        self.banner.installEventFilter(self)
        self.stack.installEventFilter(self)
        self._fit_view_pane()
        self.player_bar.commandRequested.connect(self.carry_out)
        self.now_playing.whyRequested.connect(self.open_plan_dialog)
        self.now_playing.subtitleDialogRequested.connect(self.open_subtitle_dialog)
        self.now_playing.collapseRequested.connect(self._on_panel_collapse_clicked)
        self.track_menus.commandRequested.connect(self.carry_out)
        self.track_menus.styleRequested.connect(self.open_subtitle_dialog)
        self.playlist_view.commandRequested.connect(self.carry_out)
        self.playlist_view.noticeRequested.connect(self.toast.show_message)
        self.queue_view.commandRequested.connect(self.carry_out)
        self.library_view.actionRequested.connect(self.library_action)
        self.library_view.continue_card.commandRequested.connect(self.carry_out)
        self.web_stream_view.commandRequested.connect(self.carry_out)
        self.web_stream_view.openPageRequested.connect(self._open_web_page)
        self.web_stream_view.copyPageRequested.connect(self._copy_web_page)
        self.web_stream_view.settingsRequested.connect(self._open_web_stream_settings)
        self.playlist_view.continue_card.commandRequested.connect(self.carry_out)
        self.settings_view.commandRequested.connect(self.carry_out)
        self.settings_view.web_access = bridge.web_access  # the card's address and PIN (5.11.2)
        self.settings_view.extension_folder = install_extension  # Install row (FT2.9)
        self.web_indicator.clicked.connect(self._web_indicator_clicked)
        self.settings_view.styleRequested.connect(self.open_subtitle_dialog)
        self.settings_view.extensionDisconnectRequested.connect(bridge.disconnect_extension)
        bridge.extensionChanged.connect(self._render_extension)
        bridge.webStreamChanged.connect(self._on_web_stream_changed)
        self.player_bar.queueRequested.connect(lambda: self.sidebar.select(View.QUEUE))
        for any_signal in (
            bridge.snapshotReplaced,
            bridge.stateChanged,
            bridge.progressChanged,
            bridge.devicesChanged,
            bridge.volumeChanged,
            bridge.queueChanged,
            bridge.playlistsChanged,
            bridge.planChanged,
            bridge.mediaChanged,
            bridge.tracksChanged,
            bridge.settingsChanged,
            bridge.thumbnailsChanged,
        ):
            any_signal.connect(lambda _v: self._render_player())
        bridge.errorOccurred.connect(lambda _c, _i, _s: self._render_player())
        bridge.errorOccurred.connect(self._on_error)
        for rows in (self.playlist_view.model, self.queue_view.model):  # live row bar (M7.23.1)
            bridge.progressChanged.connect(rows.set_progress)
        bridge.settingsChanged.connect(lambda _v: self._render_web())
        bridge.snapshotReplaced.connect(lambda _v: self._render_web())
        bridge.errorOccurred.connect(lambda _c, _i, _s: self._render_web())
        bridge.powerChanged.connect(lambda _p: self._render_power())
        bridge.snapshotReplaced.connect(lambda _s: self._render_all())
        for signal in (bridge.devicesChanged, bridge.stateChanged, bridge.planChanged):
            signal.connect(lambda _v: self._render_devices())
        bridge.errorOccurred.connect(lambda c, _i, _s: self._render_devices(c))  # device lost
        bridge.errorOccurred.connect(lambda _c, _i, _s: self._render_held())  # a release
        bridge.stateChanged.connect(lambda _v: self._clear_released_banner())
        bridge.snapshotReplaced.connect(lambda _v: self._clear_released_banner())
        for signal in (bridge.snapshotReplaced, bridge.stateChanged, bridge.devicesChanged):
            signal.connect(lambda _v: self._render_reconnecting())
        bridge.planChanged.connect(lambda _v: self._render_reconnecting())
        bridge.errorOccurred.connect(lambda _c, _i, _s: self._render_reconnecting())
        self.banner.dismiss_button.clicked.connect(self._render_reconnecting)  # after a lost one
        bridge.queueChanged.connect(lambda q: self.sidebar.set_queue_count(len(q.entries)))
        for signal in (
            bridge.snapshotReplaced,
            bridge.playlistsChanged,
            bridge.queueChanged,
            bridge.stateChanged,
            bridge.planChanged,
            bridge.devicesChanged,
            bridge.settingsChanged,
        ):
            signal.connect(lambda _v: self._render_views())
        self.setAcceptDrops(True)  # a file drop anywhere adds to the selected tab (spec 8)
        # Focused text fields, lists and sliders keep their keys (spec 8.1): ShortcutOverride
        # goes to the receiving widget only, so the filter is on the application.
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(ShortcutGuard(self))
        self.tray: Tray | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = Tray(
                self,
                toggle_window=self.toggle_window,
                play_pause=self.player_bar.play_button.click,
                next_item=self.player_bar.next_button.click,
                previous_item=self.player_bar.previous_button.click,
                quit_app=QCoreApplication.quit,
            )
            self.tray.commandRequested.connect(self.carry_out)
            self.tray.powerOffRequested.connect(self.open_shutdown_confirm)
            self.tray.show()

        for widget, key in (
            (self.player_bar.expand_button, "Ctrl+I"),
            (self.player_bar.play_button, "Space"),
            (self.player_bar.previous_button, "P"),
            (self.player_bar.next_button, "N"),
            (self.player_bar.stop_button, "X"),
            (self.player_bar.volume_button, "M"),
            (self.player_bar.subtitles_button, "S"),
            (self.player_bar.audio_button, "A"),
            (self.pill, "Ctrl+L"),
            (self.sidebar.buttons[View.PLAYLIST], "Ctrl+1"),
            (self.sidebar.buttons[View.QUEUE], "Ctrl+2"),
            (self.sidebar.buttons[View.LIBRARY], "Ctrl+3"),
            (self.sidebar.buttons[View.WEB_STREAM], "Ctrl+4"),
            (self.sidebar.buttons[View.SETTINGS], "Ctrl+,"),
            (self.overflow_button, "F10"),
        ):
            widget.setProperty(SHORTCUT, key)
        stored_density = str(self.ui_settings.value(DENSITY_KEY, Density.STANDARD.value))
        densities = {d.value: d for d in Density}
        self.density = densities.get(stored_density, Density.STANDARD)
        self.reduce_effects = bool(self.ui_settings.value(REDUCE_EFFECTS_KEY, False, type=bool))
        self.set_density(self.density, save=False)
        self.set_reduce_effects(self.reduce_effects, save=False)
        self.settings_view.densityChosen.connect(self.set_density)
        self.settings_view.reduceEffectsToggled.connect(self.set_reduce_effects)

        stored = self.ui_settings.value("nowPlaying/layout", NowPlayingLayout.OVERLAY.value)
        choices = {c.value: c for c in NowPlayingLayout}
        self.layout_choice = choices.get(str(stored), NowPlayingLayout.OVERLAY)
        self.effective_layout: NowPlayingLayout | None = None
        self._collapsed: dict[NowPlayingLayout, bool] = {
            NowPlayingLayout.BESIDE: bool(
                self.ui_settings.value("nowPlaying/collapsed/beside", False, type=bool)
            ),
            NowPlayingLayout.BELOW: bool(
                self.ui_settings.value("nowPlaying/collapsed/below", False, type=bool)
            ),
        }
        self._applied_collapsed = False
        self._beside_added_w = 0
        self.layout_actions[self.layout_choice].setChecked(True)
        self.resize(*tokens.DESIGN_WINDOW)
        self._apply_layout()
        self._render_all()
        extension = bridge.extension_state()
        if extension is not None:
            self._render_extension(extension)
            if not extension.listening:  # the core logged why; the banner says what to do
                self.banner.show_error("webstream_listen_failed")
        # No focus ring on launch (spec 10; Qt has no :focus-visible): start on the content,
        # which draws no ring; Tab then walks the controls as usual.
        self.content.setFocus(Qt.FocusReason.OtherFocusReason)

    # ---- actions and menus -----------------------------------------------------------------

    def _build_actions(self) -> None:
        playlist = self.playlist_view
        file_menu = StyledMenu(_tr("File"), self.overflow_menu)
        self.overflow_menu.addMenu(file_menu)
        set_action_icon(file_menu.menuAction(), "folder")
        self.file_menu = file_menu
        self.file_actions: dict[str, QAction] = {}
        for key, label, keys, slot, icon_name in (
            ("files", "Add files...", "Ctrl+O", playlist.add_files, "file-plus"),
            ("folder", "Add folder...", "Ctrl+Shift+O", playlist.add_folder, "folder-plus"),
            ("m3u", "Open M3U...", "", playlist.open_m3u, "folder-open"),
            ("save", "Save playlist as M3U...", "", lambda: playlist.save_m3u(), "save"),
            ("new", "New playlist", "Ctrl+T", playlist.start_create, "list-plus"),
        ):
            action = QAction(_tr(label), self)
            set_action_icon(action, icon_name)
            if keys:
                action.setShortcut(QKeySequence(keys))
                action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            action.triggered.connect(lambda _=False, f=slot: f())
            self.addAction(action)  # shortcuts work while the menu is closed
            file_menu.addAction(action)
            self.file_actions[key] = action
            if key == "save":
                file_menu.addSeparator()
        file_menu.addSeparator()
        self.power_heading_action = make_menu_heading(file_menu, _tr("Computer"))
        file_menu.addAction(self.power_heading_action)
        self.power_unavailable_action = make_menu_unavailable_hint(file_menu)
        self.power_unavailable_action.setVisible(False)
        file_menu.addAction(self.power_unavailable_action)
        self.shutdown_after_action = QAction(
            _tr("Shut down after current file"), self, checkable=True
        )
        set_action_icon(self.shutdown_after_action, "timer", checkable=True)
        self.shutdown_after_action.toggled.connect(
            lambda on: self.carry_out(SetShutdownAfterCurrent(on))
        )
        file_menu.addAction(self.shutdown_after_action)
        self.shutdown_now_action = QAction(_tr("Shut down computer now..."), self)
        set_action_icon(self.shutdown_now_action, "power", "danger")
        self.shutdown_now_action.triggered.connect(self.open_shutdown_confirm)
        file_menu.addAction(self.shutdown_now_action)
        file_menu.addSeparator()
        quit_action = QAction(_tr("Quit"), self)
        set_action_icon(quit_action, "log-out")
        quit_action.setShortcut(QKeySequence("Ctrl+Q"))
        quit_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        quit_action.triggered.connect(lambda _=False: self.close())
        self.addAction(quit_action)
        file_menu.addAction(quit_action)
        self.file_actions["quit"] = quit_action
        # Add menu (spec 5.3): the same actions under the header's Add button.
        self.add_menu.addAction(self.file_actions["files"])
        self.add_menu.addAction(self.file_actions["folder"])
        add_m3u = self.add_menu.addAction(_tr("M3U playlist..."), playlist.open_m3u)
        set_action_icon(add_m3u, "list-music")
        self.overflow_menu.addMenu(self.track_menus.subtitles)
        set_action_icon(self.track_menus.subtitles.menuAction(), "captions")
        self.overflow_menu.addMenu(self.track_menus.audio)
        set_action_icon(self.track_menus.audio.menuAction(), "languages")
        view_menu = self.overflow_menu.addMenu(_tr("View"))
        apply_glass_menu(view_menu)
        set_action_icon(view_menu.menuAction(), "eye")
        now_playing = view_menu.addMenu(_tr("Now playing"))
        apply_glass_menu(now_playing)
        set_action_icon(now_playing.menuAction(), "film")
        group = QActionGroup(self)
        self.layout_actions: dict[NowPlayingLayout, QAction] = {}
        for choice, label, icon_name in (
            (NowPlayingLayout.OVERLAY, _tr("Overlay"), "layers"),
            (NowPlayingLayout.BESIDE, _tr("Beside the list"), "panel-right"),
            (NowPlayingLayout.BELOW, _tr("Below the list"), "panel-bottom"),
        ):
            action = now_playing.addAction(label)
            action.setCheckable(True)
            set_action_icon(action, icon_name, checkable=True)
            group.addAction(action)
            action.triggered.connect(lambda _=False, c=choice: self.set_now_playing_layout(c))
            self.layout_actions[choice] = action
        tools_menu = self.overflow_menu.addMenu(_tr("Tools"))
        apply_glass_menu(tools_menu)
        set_action_icon(tools_menu.menuAction(), "wrench")
        self.web_action = QAction(_tr("Web interface"), self, checkable=True)
        set_action_icon(self.web_action, "globe", checkable=True)
        self.web_action.toggled.connect(
            lambda on: self.carry_out(UpdateSettings(web_interface_enabled=on))
        )
        tools_menu.addAction(self.web_action)
        self.web_dialog_action = tools_menu.addAction(_tr("Web interface..."))
        set_action_icon(self.web_dialog_action, "qr-code")
        self.web_dialog_action.triggered.connect(self.open_web_dialog)
        tools_menu.addSeparator()
        # spec 5.3: verb first, like "Save playlist as M3U..."; matches the dialog title
        self.diagnostics_action = tools_menu.addAction(_tr("Save diagnostics..."))
        set_action_icon(self.diagnostics_action, "download")
        self.diagnostics_action.triggered.connect(self.save_diagnostics)
        self.diagnosticsDone.connect(self._diagnostics_done, Qt.ConnectionType.QueuedConnection)
        self.profile_action = tools_menu.addAction(_tr("Profile this device..."))
        set_action_icon(self.profile_action, "cast")
        self.profile_action.triggered.connect(self.profile_device)
        self.profileAsked.connect(self._answer_profile, Qt.ConnectionType.QueuedConnection)
        self.profileDone.connect(self._profile_done, Qt.ConnectionType.QueuedConnection)
        shortcuts: list[tuple[str, Callable[[], None]]] = [
            ("Ctrl+1", lambda: self.sidebar.select(View.PLAYLIST)),
            ("Ctrl+2", lambda: self.sidebar.select(View.QUEUE)),
            ("Ctrl+3", lambda: self.sidebar.select(View.LIBRARY)),
            ("Ctrl+4", lambda: self.sidebar.select(View.WEB_STREAM)),
            ("Ctrl+,", lambda: self.sidebar.select(View.SETTINGS)),
            ("Ctrl+L", self.open_device_menu),
            ("Ctrl+I", self.toggle_file_info),
            ("Ctrl+Tab", lambda: self._cycle_tab(1)),
            ("Ctrl+Shift+Tab", lambda: self._cycle_tab(-1)),
            ("Esc", self._escape),
            ("S", lambda: self._track_popup(TrackKind.SUBTITLE)),
            ("A", lambda: self._track_popup(TrackKind.AUDIO)),
            ("Shift+S", lambda: self.track_menus.cycle(TrackKind.SUBTITLE)),
            ("Shift+A", lambda: self.track_menus.cycle(TrackKind.AUDIO)),
            ("Ctrl+Shift+S", self.open_subtitle_dialog),
            # Playback (spec 8.1); a disabled button ignores click(), so the rules stay its own.
            ("Space", self.player_bar.play_button.click),
            ("N", self.player_bar.next_button.click),
            ("P", self.player_bar.previous_button.click),
            ("X", self.player_bar.stop_button.click),
            ("M", self._toggle_mute),
            ("Left", lambda: self._seek_by(-SEEK_STEP_S[False])),
            ("Right", lambda: self._seek_by(SEEK_STEP_S[False])),
            ("Shift+Left", lambda: self._seek_by(-SEEK_STEP_S[True])),
            ("Shift+Right", lambda: self._seek_by(SEEK_STEP_S[True])),
            ("Up", lambda: self._volume_by(VOLUME_STEP)),
            ("Down", lambda: self._volume_by(-VOLUME_STEP)),
        ]
        for keys, slot in shortcuts:
            action = QAction(self)
            action.setShortcut(QKeySequence(keys))
            action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            action.triggered.connect(slot)
            self.addAction(action)
        # F10 is an application shortcut so it still fires while the menu holds the keyboard
        # (a window shortcut does not); toggle_overflow_menu ignores other windows.
        f10 = QAction(self)
        f10.setShortcut(QKeySequence("F10"))
        f10.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        f10.triggered.connect(self.toggle_overflow_menu)
        self.addAction(f10)

    def toggle_overflow_menu(self) -> None:
        """F10 (spec 5.3): open the overflow menu under its button, or close it when open."""
        if self.overflow_menu.isVisible():
            self.overflow_menu.close()
            return
        if QApplication.activeWindow() is not self or QApplication.activePopupWidget() is not None:
            return  # another window or popup has the keyboard (activeWindow stays self under one)
        button = self.overflow_button
        # popup(), not showMenu(): showMenu() runs a nested event loop inside the shortcut slot.
        self.overflow_menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def _cycle_tab(self, step: int) -> None:
        """Ctrl+Tab / Ctrl+Shift+Tab: the settings tabs while Settings is shown (spec 5.13.2),
        else the playlists (M11.27 switcher)."""
        if self.sidebar.current() is View.SETTINGS:
            self.settings_view.cycle_tab(step)
        else:
            self.playlist_view.cycle_tab(step)

    def _seek_by(self, delta: float) -> None:
        s = self.bridge.snapshot
        if controls(s, self.bridge.memory, self._clock()).seek:
            self.carry_out(Seek(max(s.progress.position + delta, 0.0)))  # the core clamps the end

    def _volume_by(self, delta: float) -> None:
        s = self.bridge.snapshot
        level = s.volume.level
        if level is not None and controls(s, self.bridge.memory, self._clock()).volume:
            self.carry_out(SetVolume(round(min(max(level + delta, 0.0), 1.0), 2)))

    def _toggle_mute(self) -> None:
        s = self.bridge.snapshot
        if controls(s, self.bridge.memory, self._clock()).volume:
            self.carry_out(SetMuted(not s.volume.muted))

    def carry_out(self, intent: Command | Target) -> None:
        """Run an intent from the banner, the device popup or the Devices view."""
        if isinstance(intent, UpdateSettings) and self._needs_web_notice(intent):
            self._ask_web_notice(intent)
        elif isinstance(intent, UpdateSettings) and intent.web_pin is not None:
            self.bridge.dispatch_then(intent, self._render_web)  # no event shows a new PIN
        elif isinstance(intent, Command):
            self.bridge.dispatch(intent)
        elif intent is Target.SETTINGS:
            self.sidebar.select(View.SETTINGS)
            key = settings_field(self.banner.code or "")  # the banner is what sends SETTINGS
            if key is not None:
                self.settings_view.show_field(key)
        elif intent is Target.CHOOSE_DEVICE:
            self.open_device_menu()
        elif intent is Target.DEVICES:
            self.sidebar.select(View.DEVICES)
        elif intent is Target.ENTER_IP:
            self.sidebar.select(View.DEVICES)
            self.devices_view.focus_ip()
        elif intent is Target.WHY:
            self.open_plan_dialog()

    # ---- track menus and dialogs (spec 5.8, 5.9; M6.6) -------------------------------------

    def _track_popup(self, kind: TrackKind) -> None:
        """S / A: the popup above the player-bar track button."""
        audio = kind is TrackKind.AUDIO
        menu = self.track_menus.audio if audio else self.track_menus.subtitles
        if not (self.track_menus.audio_enabled() if audio else self.track_menus.enabled):
            return
        button = self.player_bar.audio_button if audio else self.player_bar.subtitles_button
        popup_at(menu, (button,), self.content)

    def open_subtitle_dialog(self) -> None:
        if self.subtitle_dialog is None:
            self.subtitle_dialog = SubtitleDialog(self)
            self.subtitle_dialog.commandRequested.connect(self.carry_out)
            self._render_dialogs()
        self.subtitle_dialog.show()
        self.subtitle_dialog.raise_()
        self.subtitle_dialog.activateWindow()

    def open_plan_dialog(self) -> None:
        if self.plan_dialog is None:
            self.plan_dialog = PlanDialog(self)
        self._render_dialogs()
        self.plan_dialog.show()
        self.plan_dialog.raise_()
        self.plan_dialog.activateWindow()

    def _render_dialogs(self) -> None:
        s = self.bridge.snapshot
        if self.subtitle_dialog is not None:
            memory, now = self.bridge.memory, self._clock()
            self.subtitle_dialog.show_activity(
                controls(s, memory, now).has_device, derived.switching(memory, s, now)
            )
            self.subtitle_dialog.show_tracks(s.tracks)
            self.subtitle_dialog.show_style(s.settings.subtitle_style)
        if self.plan_dialog is not None:
            # full paths through the Qt-only query; s.plan.command has file names only
            self.plan_dialog.show_plan(s.plan, self.bridge.ffmpeg_command())

    # ---- web interface (spec 5.11; M7.16) -------------------------------------------------------

    def _needs_web_notice(self, intent: UpdateSettings) -> bool:
        """Turning the web interface on for the first time asks first (spec 5.11)."""
        return (
            intent.web_interface_enabled is True
            and not self.bridge.snapshot.settings.web_interface_enabled
            and not self.ui_settings.value(WEB_NOTICE_KEY, False, type=bool)
        )

    def _ask_web_notice(self, command: UpdateSettings) -> None:
        """The one-time LAN exposure notice; Turn on sends ``command``, Cancel sends nothing
        and puts every Web interface toggle back. One at a time."""
        if self.web_notice is not None:
            self._render_all()
            return
        port = self.bridge.snapshot.settings.web_port
        box = self.web_notice = QMessageBox(self)
        box.setIconPixmap(icon("info", "accent-text", 26).pixmap(26, 26))
        box.setWindowTitle(_tr("Web interface"))
        box.setText(_tr(WEB_NOTICE).format(port=port))
        turn_on = box.addButton(_tr("Turn on"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(turn_on)
        if (layout := box.layout()) is not None:
            layout.setContentsMargins(22, 22, 22, 20)

        def finished(_result: int) -> None:
            self.web_notice = None
            box.deleteLater()
            if box.clickedButton() is turn_on:
                self.ui_settings.setValue(WEB_NOTICE_KEY, True)
                self.bridge.dispatch(command)
            else:
                self._render_all()  # the toggles show the setting again (still off)

        box.finished.connect(finished)
        box.open()

    def save_diagnostics(self) -> None:
        """Tools > Diagnostics (M8.4): ask where, then build and write the zip on a worker
        thread (ffprobe and the logs take a moment); a toast says how it went."""
        path = self.dialogs.save_diagnostics(diagnostics.bundle_name())
        if path is None:
            return
        self.diagnostics_action.setEnabled(False)  # one bundle at a time
        threading.Thread(
            target=self._write_diagnostics, args=(path,), name="diagnostics", daemon=True
        ).start()

    def _write_diagnostics(self, path: Path) -> None:
        try:
            path.write_bytes(self.bridge.diagnostics_bundle())
        except Exception:  # any failure: say so, never leave the action disabled
            log.exception("the diagnostics bundle could not be saved")
            ok = False
        else:
            ok = True
        with contextlib.suppress(RuntimeError):  # the window was deleted meanwhile
            self.diagnosticsDone.emit(ok)

    def _diagnostics_done(self, ok: bool) -> None:
        self.diagnostics_action.setEnabled(True)
        self.toast.show_message(
            _tr("Diagnostics saved.") if ok else _tr("The diagnostics could not be saved.")
        )

    def profile_device(self) -> None:
        """Tools > Profile this device (M9.6): confirm, ask where to save, then run the probe on
        a worker thread (the core disconnects from the device first). Each clip's question is a
        message box; the summary line goes to the clipboard."""
        uuid = self.bridge.snapshot.devices.selected
        if uuid is None:
            self.toast.show_message(_tr("Choose a device first, then profile it."))
            return
        text = _tr(
            "Playback stops and {count} short test clips are cast to the device (a few "
            "minutes). Watch the TV: after each clip you are asked whether it played correctly. "
            "The saved file holds the device model, firmware and the answers; no names or "
            "addresses."
        ).format(count=len(device_profile.CLIPS))
        if not self.dialogs.confirm(text, _tr("Start")):
            return
        path = self.dialogs.save_device_profile("device-profile.json")
        if path is None:
            return
        self.profile_action.setEnabled(False)  # one probe at a time
        threading.Thread(
            target=self._run_profile, args=(uuid, path), name="device-profile", daemon=True
        ).start()

    def _ask_profile(self, clip: device_profile.ProbeClip) -> Awaitable[bool | None]:
        """The probe's question (on the core thread): answered by a message box on the GUI."""
        future: concurrent.futures.Future[bool | None] = concurrent.futures.Future()
        try:
            self.profileAsked.emit(clip.question, future)
        except RuntimeError:  # the window was deleted meanwhile
            future.set_result(None)
        return asyncio.wrap_future(future)

    def _answer_profile(
        self, question: str, future: "concurrent.futures.Future[bool | None]"
    ) -> None:
        box = QMessageBox(QMessageBox.Icon.Question, "ChromecastPlaylist", question, parent=self)
        box.setIconPixmap(icon("monitor", "accent-text", 26).pixmap(26, 26))
        yes = box.addButton(_tr("Yes"), QMessageBox.ButtonRole.YesRole)
        no = box.addButton(_tr("No"), QMessageBox.ButtonRole.NoRole)
        box.addButton(_tr("Not sure"), QMessageBox.ButtonRole.RejectRole)
        if (layout := box.layout()) is not None:
            layout.setContentsMargins(22, 22, 22, 20)
        box.exec()
        clicked = box.clickedButton()
        if not future.done():  # cancelled when the core shut down meanwhile
            future.set_result(True if clicked is yes else False if clicked is no else None)

    def _run_profile(self, uuid: str, path: Path) -> None:
        summary: str | None = None
        code: str | None = None
        try:
            export = self.bridge.profile_device(uuid, self._ask_profile)
            path.write_text(device_profile.to_json(export), encoding="utf-8")
            summary = device_profile.summary_line(export)
        except ChromecastPlaylistError as exc:
            log.warning("device profile failed: %s", exc.code)
            code = exc.code
        except Exception:  # any failure: say so, never leave the action disabled
            log.exception("the device profile could not be made or saved")
        with contextlib.suppress(RuntimeError):  # the window was deleted meanwhile
            self.profileDone.emit(uuid, summary, code)

    def _profile_done(self, uuid: str, summary: str | None, code: str | None) -> None:
        self.profile_action.setEnabled(True)
        self.bridge.dispatch(SelectDevice(uuid))  # connect again, as before the probe
        if summary is not None:
            QApplication.clipboard().setText(summary)
            self.toast.show_message(
                _tr("Device profile saved. Its summary line is on the clipboard.")
            )
        else:
            self.toast.show_message(
                user_text(code) if code else _tr("The device profile could not be saved.")
            )

    def open_web_dialog(self) -> None:
        if self.web_dialog is None:
            dialog = self.web_dialog = WebDialog(self)
            dialog.commandRequested.connect(
                lambda c: self.bridge.dispatch_then(c, self._render_web)
            )
        self.web_dialog.show()
        self._render_web()  # renders a shown dialog only: the URL lookup is not free
        self.web_dialog.raise_()
        self.web_dialog.activateWindow()

    def _render_web(self) -> None:
        """The Tools menu toggle, the header indicator, the Settings card and the dialog (closed
        when the interface is off)."""
        on = self.bridge.snapshot.settings.web_interface_enabled
        self.web_action.blockSignals(True)
        self.web_action.setChecked(on)
        self.web_action.blockSignals(False)
        self.web_dialog_action.setEnabled(on)
        self._render_web_indicator(on)
        self.settings_view.refresh_web()
        if self.web_dialog is None:
            return
        if not on:
            self.web_dialog.hide()
        elif self.web_dialog.isVisible():
            self.web_dialog.show_access(*self.bridge.web_access())

    def _render_web_indicator(self, on: bool) -> None:
        """Spec 5.11.3: on, failed (the listener does not run) or absent. Never the PIN or URL."""
        button = self.web_indicator
        button.setVisible(on)
        state = "on" if on and self.bridge.web_listening() else "failed"
        if not on or button.property("webstate") == state:
            return
        button.setProperty("webstate", state)
        if state == "on":
            set_icon(button, "globe", "accent-text")
            button.setToolTip(
                _tr("Web interface is on. Click to show the address, PIN and QR code.")
            )
            button.setAccessibleName(_tr("Web interface is on. Show address, PIN and QR code"))
        else:
            set_icon(button, "globe-alert", "warn")
            button.setToolTip(
                f"{user_text('web_listen_failed')} {_tr('Click to open the network settings.')}"
            )
            button.setAccessibleName(_tr("Web interface cannot start. Open network settings"))
        button.style().unpolish(button)
        button.style().polish(button)

    def _render_extension(self, state: ExtensionState) -> None:
        """Settings > Web stream, and the approval dialog while a pairing request waits (FT2.3):
        the window comes to the front for it; the toast says when a browser got connected."""
        before, self._extension = self._extension, state
        self.settings_view.show_extension(state)
        request = state.request
        dialog = self.pair_dialog
        if dialog is not None and dialog.request != request:
            self.pair_dialog = None  # expired, cancelled or answered elsewhere: no answer
            dialog.done(QDialog.DialogCode.Rejected)
            dialog.deleteLater()
        if request is not None and self.pair_dialog is None:
            self.activate()
            dialog = self.pair_dialog = PairDialog(request, self)
            dialog.finished.connect(lambda result, d=dialog: self._answer_pairing(d, result))
            dialog.open()
        new = before is not None and before.request is not None and state.since != before.since
        if new and request is None and state.browser is not None:
            self.toast.show_message(_tr("{browser} connected.").format(browser=state.browser))

    def _answer_pairing(self, dialog: PairDialog, result: int) -> None:
        if self.pair_dialog is not dialog:
            return  # closed because the request ended
        self.pair_dialog = None
        dialog.deleteLater()
        self.bridge.answer_extension_pairing(result == int(QDialog.DialogCode.Accepted))

    def _web_indicator_clicked(self) -> None:
        """On: the dialog. Failed: Settings > Network at the Port field, with focus there."""
        if self.web_indicator.property("webstate") == "on":
            self.open_web_dialog()
            return
        self.sidebar.select(View.SETTINGS)
        self.settings_view.show_field("web_port")
        self.settings_view.web_port.setFocus(Qt.FocusReason.OtherFocusReason)

    def library_action(self, action: LibraryAction, playlist_id: str | None) -> None:
        """A Library card or button: the Playlist view's own action (spec 4)."""
        view = self.playlist_view
        if action is LibraryAction.ADD_FOLDER:
            view.add_folder(new_playlist=True)
        elif action is LibraryAction.OPEN_M3U:
            view.open_m3u()
        elif playlist_id is None:
            return
        elif action is LibraryAction.DELETE:
            view.delete_playlist(playlist_id)
        elif action is LibraryAction.SAVE:
            view.save_m3u(playlist_id)
        else:  # Open, Rename: the playlist's tab, then the inline name editor for Rename
            view.open_playlist(playlist_id)
            self.sidebar.select(View.PLAYLIST)
            if action is LibraryAction.RENAME:
                view.start_rename(playlist_id)

    def open_device_menu(self) -> None:
        """Open the device popup under the pill; restarts the "Searching..." time (spec 5.0)."""
        self._since = self._clock()
        self._discovery_timer.start(int(derived.DISCOVERY_S * 1000))
        self._render_devices()
        self.device_menu.popup(self.pill.mapToGlobal(self.pill.rect().bottomLeft()))

    def _escape(self) -> None:
        if self.playlist_view.cancel_edit():
            return
        if self.overlay_open():
            self.close_overlay()
        elif self.banner.isVisible() and self.banner.code != RECONNECTING:  # no Dismiss (5.10)
            self.banner.dismiss()

    # ---- rendering -------------------------------------------------------------------------

    def searching(self) -> bool:
        return derived.discovering(self.bridge.snapshot, self._clock(), self._since)

    def open_shutdown_confirm(self) -> None:
        """Modal confirmation before immediate host shutdown (spec 5.15)."""
        if not self.bridge.snapshot.power.can_shutdown:
            return
        if self.shutdown_dialog is not None and self.shutdown_dialog.isVisible():
            self.shutdown_dialog.raise_()
            self.shutdown_dialog.activateWindow()
            return
        dialog = self.shutdown_dialog = ConfirmShutdownDialog(self)

        def finished(result: int) -> None:
            self.shutdown_dialog = None
            dialog.deleteLater()
            if result == int(QDialog.DialogCode.Accepted):
                self.carry_out(PowerOffNow())

        dialog.finished.connect(finished)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _render_power(self) -> None:
        """Sync the power banner, File submenu Computer section and System Tray."""
        power = self.bridge.snapshot.power
        self.power_banner.show_power(power)
        self.power_unavailable_action.setVisible(not power.can_shutdown)
        self.shutdown_after_action.setEnabled(power.can_shutdown)
        self.shutdown_after_action.blockSignals(True)
        self.shutdown_after_action.setChecked(power.shutdown_after_current)
        self.shutdown_after_action.blockSignals(False)
        self.shutdown_now_action.setEnabled(power.can_shutdown)
        self._render_tray()

    def _render_all(self) -> None:
        s: Snapshot = self.bridge.snapshot
        self.sidebar.set_queue_count(len(s.queue.entries))
        self._render_devices()
        self._render_player()
        self._render_views()
        self._render_web()
        self._render_power()

    def _on_web_stream_changed(self, ws: WebStreamState) -> None:
        """Render Web stream updates and show W11 toast when a new stream arrives while busy."""
        prev_key = self._last_web_page_key
        new_key = ws.stream.page_key if ws.stream is not None else None
        self._last_web_page_key = new_key
        s = self.bridge.snapshot
        busy = s.state in (
            PlayerState.PLAYING,
            PlayerState.BUFFERING,
            PlayerState.PAUSED,
            PlayerState.LOADING,
        )
        if (
            ws.stream is not None
            and new_key != prev_key
            and ws.phase is WebStreamPhase.READY
            and busy
        ):
            self.toast.show_message(
                _tr("New web stream: {title}").format(title=ws.stream.title or ws.stream.domain)
            )
        self._render_views()
        self._render_player()

    def _open_web_page(self, episode_index: int | None) -> None:
        url = self.bridge.web_stream_page_url(episode_index)
        if is_safe_http_url(url) and url is not None:
            QDesktopServices.openUrl(QUrl(url))

    def _copy_web_page(self, episode_index: int | None) -> None:
        url = self.bridge.web_stream_page_url(episode_index)
        if is_safe_http_url(url) and url is not None:
            QApplication.clipboard().setText(url)
            self.toast.show_message(_tr("Page address copied."))

    def _open_web_stream_settings(self) -> None:
        self.sidebar.select(View.SETTINGS)
        self.settings_view.show_field("extension_status")

    def _render_views(self) -> None:
        s = self.bridge.snapshot
        self.playlist_view.show_state(s)
        self.queue_view.show_state(s)
        self.library_view.show_state(s)
        self.web_stream_view.show_state(s)
        self._render_held()
        self.settings_view.show_settings(s.settings)

    def _render_held(self) -> None:
        """Row play buttons and Resume are off while reconnecting (spec 6, M8.7.2)."""
        held = derived.play_held(self.bridge.snapshot, self.bridge.memory)
        for view in (self.playlist_view, self.queue_view, self.library_view, self.web_stream_view):
            view.set_play_held(held)

    def _render_player(self) -> None:
        s, memory, now = self.bridge.snapshot, self.bridge.memory, self._clock()
        self.player_bar.show_state(s, memory, now)
        self.now_playing.show_state(s, memory, now)
        if self.overlay_open():
            self._place_overlay()
            self.panel_shadow.sync()
        c = controls(s, memory, now)
        idle = derived.switching(memory, s, now) is None
        self.track_menus.fill(s.tracks, c.has_device and idle, c.has_device)
        self._render_dialogs()
        self._render_tray()

    def _render_tray(self) -> None:
        if self.tray is None:
            return
        s = self.bridge.snapshot
        c = controls(s, self.bridge.memory, self._clock())
        playing = s.state in (PlayerState.PLAYING, PlayerState.BUFFERING) and not c.take_back
        shown = self.isVisible() and not self.isMinimized()
        self.tray.show_state(
            s, window_shown=shown, playing=playing, can_play=c.play, transport=c.transport
        )

    def _render_devices(self, error: str | None = None) -> None:
        s = self.bridge.snapshot
        # a connect attempt or its failure ends the start/popup search window (M11.26.1)
        attempt = s.devices.selected is not None or s.state is PlayerState.CONNECTING
        if attempt or error in NETWORK_CODES:
            self._since = -math.inf
        searching = self.searching()
        self.pill.show_snapshot(s, searching, self.bridge.memory)
        self.searching_line.setVisible(searching)
        self.devices_view.show_snapshot(s, searching, self.bridge.memory)
        self.sidebar.set_device_warning(derived.device_status(s) in _WARN_STATUS)
        self.device_menu.fill(s, searching)  # also while open: the list fills live

    def _on_error(self, code: str, item_id: str | None, skipped: bool = False) -> None:
        if self.sidebar.current() is View.SETTINGS and self.settings_view.show_field_error(code):
            return  # under the field, not a banner (spec 5.13, 9.1)
        self.playlist_view.show_error(code, item_id)
        self.queue_view.show_error(code, item_id)
        if code in TOAST_CODES:
            self.toast.show_message(user_text(code))
        elif code == "manual_host_invalid" and self.sidebar.current() is View.DEVICES:
            self.devices_view.show_field_error(code)  # under the field, not a banner (9.1)
        else:
            last = self.bridge.last_error
            self.banner.show_error(
                code,
                item_id,
                self.bridge.snapshot.devices.selected,
                skipped=skipped,
                detail=last.detail if last is not None and last.code == code else None,
            )

    def _clear_released_banner(self) -> None:
        """The takeover / device-lost banner goes once the derived state ends (spec 5.0)."""
        memory = self.bridge.memory
        if self.banner.code in derived.RELEASE_CODES and not (
            derived.takeover(memory) or derived.device_lost(memory)
        ):
            self.banner.dismiss()

    def _render_reconnecting(self) -> None:
        """The Reconnecting banner while ``device_status`` is reconnecting (spec 5.10). Takeover
        and device lost go first; it replaces an error (web 5.11 order) and goes when it ends."""
        s = self.bridge.snapshot
        if derived.device_status(s) is not DeviceStatus.RECONNECTING:
            if self.banner.code == RECONNECTING:
                self.banner.dismiss()
            return
        if self.banner.code in derived.RELEASE_CODES and not self.banner.isHidden():
            return
        name = next(
            (d.name for d in s.devices.available if d.uuid == s.devices.selected),
            _tr("Chromecast"),
        )
        self.banner.show_reconnecting(name)

    # ---- now-playing layout (spec 3.3) -----------------------------------------------------

    def set_density(self, density: Density, *, save: bool = True) -> None:
        """Row height of the Playlist and Queue lists (spec 5.13)."""
        self.density = density
        if save:
            self.ui_settings.setValue(DENSITY_KEY, density.value)
        self.playlist_view.list.set_density(density)
        self.queue_view.list.set_density(density)
        self.web_stream_view.set_density(density)
        self.settings_view.show_appearance(density, self.reduce_effects)

    def set_reduce_effects(self, on: bool, *, save: bool = True) -> None:
        """No glow, no animation (spec 5.13, 7.2); the loading spinner stays still."""
        self.reduce_effects = on
        if save:
            self.ui_settings.setValue(REDUCE_EFFECTS_KEY, on)
        set_reduce_effects(on)
        glass.set_reduce_effects(on)
        self.backdrop.update()
        self.panel_shadow.sync()
        self.toast.refresh_shadow()
        refresh_contact_shadows(self)
        for rows in (self.playlist_view.list, self.queue_view.list):
            rows.update_spinner()
            rows.viewport().update()
        self.web_stream_view.set_reduce_effects(on)
        self.settings_view.show_appearance(self.density, on)

    def set_now_playing_layout(self, choice: NowPlayingLayout) -> None:
        self.layout_choice = choice
        self.layout_actions[choice].setChecked(True)
        self.ui_settings.setValue("nowPlaying/layout", choice.value)
        self._apply_layout()

    def is_docked_collapsed(self, layout: NowPlayingLayout | None = None) -> bool:
        target = self.effective_layout if layout is None else layout
        if target in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW):
            return self._collapsed.get(target, False)
        return False

    def set_docked_collapsed(self, collapsed: bool, *, move_focus: bool = False) -> None:
        effective = self.effective_layout
        if effective not in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW):
            return
        self._collapsed[effective] = collapsed
        self.ui_settings.setValue(f"nowPlaying/collapsed/{effective.value}", collapsed)
        self._apply_layout()
        if move_focus:
            if collapsed:
                self.accordion_tab.setFocus()
            else:
                self.collapse_button.setFocus()

    def collapse_docked_panel(self) -> None:
        self.set_docked_collapsed(True, move_focus=True)

    def expand_docked_panel(self) -> None:
        self.set_docked_collapsed(False, move_focus=True)

    def _on_panel_collapse_clicked(self) -> None:
        if self.effective_layout is NowPlayingLayout.OVERLAY:
            self.close_overlay()
        else:
            self.collapse_docked_panel()

    def toggle_file_info(self) -> None:
        """Ctrl+I (spec 3.3.3, 8.1): toggle Overlay open/close or docked expand/collapse."""
        if self.effective_layout is NowPlayingLayout.OVERLAY:
            self.toggle_overlay()
        elif self.effective_layout in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW):
            self.set_docked_collapsed(
                not self.is_docked_collapsed(self.effective_layout), move_focus=True
            )

    def _available_screen_rect(self) -> QRect | None:
        screen = self.screen() or QApplication.primaryScreen()
        return None if screen is None else screen.availableGeometry()

    def _expand_for_beside(self, panel_w: int) -> None:
        """Widen the window to accommodate expanded Beside without shrinking the list (3.3.2)."""
        if (
            self._beside_added_w != 0
            or self.isMaximized()
            or self.isFullScreen()
            or self.width() < tokens.NARROW_BREAKPOINT
        ):
            return
        avail = self._available_screen_rect()
        if avail is None:
            return
        delta = panel_w + SPLITTER_HANDLE
        new_w = min(self.width() + delta, avail.width())
        added = max(0, new_w - self.width())
        if added <= 0:
            return
        self._beside_added_w = added
        self.resize(new_w, self.height())
        if self.x() + new_w > avail.right() + 1:
            self.move(max(avail.left(), avail.right() + 1 - new_w), self.y())

    def _restore_from_beside(self) -> None:
        """Restore window width added for expanded Beside (spec 3.3.2)."""
        if self._beside_added_w <= 0:
            return
        added = self._beside_added_w
        self._beside_added_w = 0
        if not self.isMaximized() and not self.isFullScreen():
            target_w = max(tokens.MIN_WINDOW[0], self.width() - added)
            self.resize(target_w, self.height())

    def _configure_accordion_tab(self, horizontal: bool) -> None:
        side = "right" if horizontal else "bottom"
        if self.accordion_tab.property("side") != side:
            self.accordion_tab.setProperty("side", side)
            self.accordion_tab.style().unpolish(self.accordion_tab)
            self.accordion_tab.style().polish(self.accordion_tab)
        set_icon(
            self.accordion_tab,
            "chevron-left" if horizontal else "chevron-up",
            "accent-text",
            ICON["sm"],
        )
        if horizontal:
            # the Below pill rotated 90 degrees: same size, radius and gap to the edge
            self.accordion_tab.setFixedSize(24, 48)
            self._accordion_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._accordion_layout.setContentsMargins(4, 0, 0, 0)
            self.accordion_tab_holder.setMinimumSize(28, 0)
            self.accordion_tab_holder.setMaximumSize(28, 16_777_215)
        else:
            self.accordion_tab.setFixedSize(48, 24)
            self._accordion_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._accordion_layout.setContentsMargins(0, 4, 0, 0)
            self.accordion_tab_holder.setMinimumSize(0, 28)
            self.accordion_tab_holder.setMaximumSize(16_777_215, 28)

    def _apply_layout(self) -> None:
        """Place the panel or accordion tab for the choice; Beside falls back to Overlay < 1000."""
        effective = self.layout_choice
        if effective is NowPlayingLayout.BESIDE and self.narrow:
            effective = NowPlayingLayout.OVERLAY
        collapsed = self.is_docked_collapsed(effective)
        if effective is self.effective_layout and collapsed == self._applied_collapsed:
            return
        was_beside_expanded = (
            self.effective_layout is NowPlayingLayout.BESIDE and not self._applied_collapsed
        )
        self.effective_layout = effective
        self._applied_collapsed = collapsed

        if was_beside_expanded and not (effective is NowPlayingLayout.BESIDE and not collapsed):
            self._restore_from_beside()

        overlay = effective is NowPlayingLayout.OVERLAY
        self.expand_button.setVisible(overlay)
        self.now_playing.set_layout_mode(effective)
        if overlay:
            self.accordion_tab_holder.hide()
            self.accordion_tab_holder.setParent(self.content)
            self.panel.setParent(self.content)  # out of the splitter, floats over the content
            self.panel.setMinimumSize(0, 0)
            self.panel_layout.setContentsMargins(
                SPACING["s3"], SPACING["s3"], SPACING["s3"], SPACING["s3"]
            )
            self.panel.hide()
            self.panel_shadow.sync()
            self.backdrop.update()
            return

        horizontal = effective is NowPlayingLayout.BESIDE
        self.splitter.setOrientation(
            Qt.Orientation.Horizontal if horizontal else Qt.Orientation.Vertical
        )
        if collapsed:
            self.panel.hide()
            self.panel.setParent(self.content)  # stops GlassBackdrop painting its shadow
            self.panel.setMinimumSize(0, 0)
            self.panel_shadow.sync()
            self._configure_accordion_tab(horizontal)
            if self.splitter.indexOf(self.accordion_tab_holder) == -1:
                self.splitter.addWidget(self.accordion_tab_holder)
            self.accordion_tab_holder.show()
            self.splitter.setStretchFactor(0, 1)
            self.splitter.setStretchFactor(1, 0)
            if (handle := self.splitter.handle(1)) is not None:
                handle.setEnabled(False)
            self.backdrop.update()
            return

        self.accordion_tab_holder.hide()
        self.accordion_tab_holder.setParent(self.content)
        pad_v = SPACING["s3"] if horizontal else 10
        self.panel_layout.setContentsMargins(SPACING["s3"], pad_v, SPACING["s3"], pad_v)
        if self.splitter.indexOf(self.panel) == -1:
            self.splitter.addWidget(self.panel)
        self.panel.setMinimumSize(
            PANEL_MIN["beside"] if horizontal else 0, 0 if horizontal else PANEL_MIN["below"]
        )
        self.panel.show()
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        if (handle := self.splitter.handle(1)) is not None:
            handle.setEnabled(True)
        self.panel_shadow.sync()
        if horizontal:
            self._expand_for_beside(self._target_panel_size(effective))
        QTimer.singleShot(0, self._restore_sizes)  # after the layout gave the splitter its size
        self.backdrop.update()

    def _target_panel_size(self, effective: NowPlayingLayout) -> int:
        stored = self.ui_settings.value(f"nowPlaying/sizes/{effective.value}")
        if isinstance(stored, list) and len(stored) == 2:
            try:
                first, second = int(stored[0]), int(stored[1])
                if first > 0 and second > 0:
                    return max(second, PANEL_MIN[effective.value])
            except (TypeError, ValueError):
                pass  # a broken stored value falls back to the default
        return PANEL_DEFAULT[effective.value]

    def _restore_sizes(self) -> None:
        effective = self.effective_layout
        if (
            effective is None
            or effective is NowPlayingLayout.OVERLAY
            or self.is_docked_collapsed(effective)
            or self.splitter.indexOf(self.panel) != 1
        ):
            return
        self.splitter.setSizes(self._splitter_sizes(effective))

    def _splitter_sizes(self, effective: NowPlayingLayout) -> list[int]:
        horizontal = effective is NowPlayingLayout.BESIDE
        total = self.splitter.width() if horizontal else self.splitter.height()
        avail = max(total - self.splitter.handleWidth(), 2)
        panel = self._target_panel_size(effective)
        return [max(avail - panel, 1), panel]

    def _save_splitter(self, _pos: int, _index: int) -> None:
        if (
            self.effective_layout in (NowPlayingLayout.BESIDE, NowPlayingLayout.BELOW)
            and not self.is_docked_collapsed(self.effective_layout)
            and self.splitter.indexOf(self.panel) == 1
        ):
            sizes = self.splitter.sizes()
            self.ui_settings.setValue(f"nowPlaying/sizes/{self.effective_layout.value}", sizes)

    def overlay_open(self) -> bool:
        return self.effective_layout is NowPlayingLayout.OVERLAY and self.panel.isVisible()

    def toggle_overlay(self) -> None:
        if self.overlay_open():
            self.close_overlay()
        elif self.effective_layout is NowPlayingLayout.OVERLAY:
            self._place_overlay()
            self.panel.show()
            self.panel.raise_()
            self.panel_shadow.sync()
            self.collapse_button.setFocus()

    def close_overlay(self) -> None:
        if self.effective_layout is NowPlayingLayout.OVERLAY:
            self.panel.hide()
            self.panel_shadow.sync()
            self.expand_button.setFocus()

    def _place_overlay(self) -> None:
        """Over the content, above the player bar, inset 24 px each side (spec 3.3)."""
        rect = self.content.rect()
        margin = SPACING["s6"]
        target_h = OVERLAY_EMPTY_HEIGHT if inspector_empty(self.bridge.snapshot) else OVERLAY_HEIGHT
        height = min(target_h, rect.height())
        self.panel.setGeometry(
            margin, rect.height() - height, max(rect.width() - 2 * margin, 0), height
        )

    # ---- window ----------------------------------------------------------------------------

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None:  # drags arrive at the window first, before any widget sees them
            handle.removeEventFilter(self)
            handle.installEventFilter(self)
        QTimer.singleShot(0, self._restore_sizes)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """The drag-over frame (spec 6): shown while a drag with URLs is over the window, so
        the header, the title row and the list all give the same feedback."""
        if watched is self.windowHandle():
            kind = event.type()
            if kind in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                if isinstance(event, QDropEvent) and event.mimeData().hasUrls():
                    self.show_drop_frame()
            elif kind in (QEvent.Type.DragLeave, QEvent.Type.Drop):
                self.drop_frame.hide()
        elif (
            watched in (self.power_banner, self.banner, self.stack) and event.type() in _FIT_EVENTS
        ):
            self._fit_view_pane()
        return super().eventFilter(watched, event)

    def _sync_view_pane_hbar(self) -> None:
        """Horizontal scrollbar on Settings only; other views elide/reflow cleanly (spec 3.3.2)."""
        policy = (
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if self.stack.currentWidget() is self.settings_view
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.view_pane.setHorizontalScrollBarPolicy(policy)

    def _fit_view_pane(self) -> None:
        """Cap view_pane min width to VIEW_PANE_MIN_W so hidden SettingsView never causes Beside
        splitter overlap, and borrow vertical height for banners and Continue card (spec 3.3.2)."""
        hint = self.stack.minimumSizeHint()
        borrowed = sum(
            banner.height() + SPACING["s2"]
            for banner in (self.power_banner, self.banner)
            if not banner.isHidden()
        )
        # The Continue card borrows too (spec 5.12): it shows on Library whenever it shows at all.
        if not self.library_view.continue_card.isHidden():
            borrowed += CARD_HEIGHT + SPACING["s4"]
        min_w = min(hint.width(), VIEW_PANE_MIN_W)
        self.view_pane.setMinimumSize(min_w, max(1, hint.height() - borrowed))
        self._sync_view_pane_hbar()

    def show_drop_frame(self) -> None:
        info = self.playlist_view.selected()
        name = info.name if info is not None else _tr("Queue")  # the core creates "Queue"
        self.drop_frame.text = _tr("Drop to add to {playlist}").format(playlist=name)
        stack = QRect(self.view_pane.mapTo(self.content, QPoint(0, 0)), self.view_pane.size())
        # Outset so the dashed line clears the tab pill and the page title (spec 6).
        self.drop_frame.setGeometry(stack.adjusted(-8, -4, 8, 4).intersected(self.content.rect()))
        self.drop_frame.show()
        self.drop_frame.raise_()
        self.drop_frame.update()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        narrow = self.width() < tokens.NARROW_BREAKPOINT
        if narrow != self.narrow:
            self.narrow = narrow
            self.sidebar.set_narrow(narrow)
            self.player_bar.set_narrow(narrow)
            self.playlist_view.set_narrow(narrow)
            self.queue_view.set_narrow(narrow)
            self.web_stream_view.set_narrow(narrow)
            self.add_button.setText("" if narrow else _tr("Add"))
            self.add_button.setMinimumWidth(CONTROL["button-md"] if narrow else 84)
            self.add_button.setAccessibleName(_tr("Add"))
            self._apply_layout()
        if self.overlay_open():
            self._place_overlay()

    def _refresh_theme_surfaces(self) -> None:
        if not hasattr(self, "backdrop"):
            return  # StyleChange can arrive during __init__ before child widgets exist
        self.backdrop.refresh()
        self.panel_shadow.refresh()
        self.toast.refresh_shadow()
        refresh_contact_shadows(self)
        self.sidebar.update()
        self.playlist_view.list.viewport().update()
        self.queue_view.list.viewport().update()
        self.web_stream_view.episode_list.viewport().update()
        self.web_stream_view.poster.update()

    def changeEvent(self, event: QEvent) -> None:
        kind = event.type()
        if kind in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            refresh_icons(self)  # theme changed: recolour the SVG icons
            self._refresh_theme_surfaces()
            if (tray := getattr(self, "tray", None)) is not None:
                tray.refresh_icon()
        elif kind is QEvent.Type.StyleChange:
            self._refresh_theme_surfaces()
        elif kind is QEvent.Type.DevicePixelRatioChange:
            if hasattr(self, "backdrop"):
                self.backdrop.refresh()
                self.panel_shadow.refresh()
                self.toast.refresh_shadow()
        elif kind is QEvent.Type.WindowStateChange:
            if self.isMinimized() and self.tray is not None and self.tray.isVisible():
                QTimer.singleShot(0, self.hide)  # minimize to the tray (user decision 2026-11-20)
            self._render_tray()
        super().changeEvent(event)

    def toggle_window(self) -> None:
        """The tray's left click and Show/Hide window."""
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.activate()
        self._render_tray()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.setDropAction(Qt.DropAction.CopyAction)  # never Move: the source keeps its files
            event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.playlist_view.drop_paths(paths)

    def activate(self) -> None:
        """Bring the window to the front (a second launch, the tray)."""
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event: QCloseEvent) -> None:
        event.accept()
        QCoreApplication.quit()  # closing the window quits, also while a tray icon is shown
