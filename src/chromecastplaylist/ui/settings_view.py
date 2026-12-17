"""Settings view (desktop spec 5.13; M6.7.1): every core setting, bound to the settings service.

Page title, then five tabs (M6.17, M11.28, FT2.3: Playback, Appearance, Network, Web stream, About),
each tab page its
own scroll area of ``QGroupBox`` sections (or About cards), label column 200 px; only the page
scrolls, so the view's minimum height stays small. Each change sends
``UpdateSettings`` with that one field at once (text fields when editing finishes, the two port
fields together). The view keeps no setting of its own: it renders ``settings`` from the
snapshot. A rejected value (an error event with a settings code while the view is open) shows
``user_text(code)`` under the field that was sent, and every field is set back to the snapshot;
the view shows the tab holding that field (:meth:`SettingsView.show_field`). Ctrl+PageDown /
Ctrl+PageUp cycle the tabs (the main window routes Ctrl+Tab here while Settings is shown); the
tab mnemonics Alt+P / Alt+A / Alt+N / Alt+W / Alt+B also put focus on the tab row.

Web stream > Browser extension (FT2.3, design FT2.2 4.6): the paired browser's status from the
Qt-only ``ExtensionState`` (:meth:`SettingsView.show_extension`), Disconnect... (confirmed, then
``extensionDisconnectRequested``), how to connect one, and Install (FT2.9): the load-unpacked
steps and the extension folder with Copy and Show folder. The folder comes from the
``extension_folder`` callable the main window sets (``core.packaging.install_extension``, which
copies the shipped extension there); it is called each time the Web stream tab is shown.

Density and Reduce effects (M6.13.5) are UI-only: the view shows them and emits
``densityChosen`` / ``reduceEffectsToggled``; the main window keeps them in ``QSettings``.
Not here: the first-enable notice of the web interface (M7.16.4).

Network > Web interface (spec 5.11.2, M11.22): the on/off check box drawn as a switch, then two
columns that wrap below about 850 px (:class:`WrapRow`): the fields, and while the interface is
on a card with the address, PIN and QR code (``WebAccessWidget``, shared with the dialog). The
address and PIN come from the ``web_access`` callable the main window sets (the Qt-only bridge
query, spec 13 N7); it is called only while the card is on screen.
"""

from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import (
    QCoreApplication,
    QDate,
    QEvent,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.encoders import VideoQuality
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.extension_listener import ExtensionState
from chromecastplaylist.core.net import MAX_PORT, MIN_PORT
from chromecastplaylist.core.packaging import portal_override
from chromecastplaylist.core.settings import HardwareAccel, OnQuit, Settings, Theme, UiStyle
from chromecastplaylist.core.tempconfig import MAX_CAP_GIB, MIN_CAP_GIB
from chromecastplaylist.ui.about import GITHUB_URL, AboutHeroCard, AboutSignalCard
from chromecastplaylist.ui.callout import CommandCallout
from chromecastplaylist.ui.icons import icon, set_icon
from chromecastplaylist.ui.playlist import Density, scrolling
from chromecastplaylist.ui.theme.glass import install_combo_dropdown_style
from chromecastplaylist.ui.theme.tokens import CONTROL, COPIED_MS, ICON, SPACING
from chromecastplaylist.ui.web_dialog import WebAccessWidget

LABEL_WIDTH = 200
WebAccess = Callable[[], tuple[str | None, str]]  # CoreBridge.web_access: (URL or None, PIN)
ExtensionFolder = Callable[[], Path | None]  # core.packaging.install_extension; None: not shipped
LABEL_MIN_HEIGHT = 32  # a hinted row's label lines up with its 32 px field (portal spec 3.4)
SETTINGS_CODES: Final = frozenset(
    {
        "language_invalid",
        "port_range_invalid",
        "web_port_invalid",
        "web_port_in_use",  # under the field only for a Settings change; else the banner
        "web_listen_failed",
        "web_bind_invalid",
        "web_pin_invalid",
        "web_root_invalid",
        "ffmpeg_path_invalid",
        "temp_dir_not_directory",
        "temp_dir_not_writable",
        "temp_cap_invalid",
        "temp_cap_too_small",
        "settings_unwritable",
        "config_invalid",
        "config_unparsable",
    }
)
SERVER_PORTS = "server_ports"  # the error row of the two port fields
PLAYBACK_TAB, APPEARANCE_TAB, NETWORK_TAB, WEB_STREAM_TAB, ABOUT_TAB = range(5)
_TAB_ICONS: Final = ("play", "layers", "cast", "tv-minimal-play", "info")
__all__ = [
    "ABOUT_TAB",
    "APPEARANCE_TAB",
    "GITHUB_URL",
    "NETWORK_TAB",
    "PLAYBACK_TAB",
    "SETTINGS_CODES",
    "WEB_STREAM_TAB",
    "SettingsView",
    "parse_languages",
]


def _tr(text: str) -> str:
    return QCoreApplication.translate("settings", text)


def parse_languages(text: str) -> tuple[str, ...]:
    """``"en, fr"`` -> ``("en", "fr")``; blanks dropped. The core checks the codes."""
    return tuple(part.strip() for part in text.replace(";", ",").split(",") if part.strip())


class SettingsDialogs:
    """The dialogs the Settings view opens. Tests replace the methods with stubs."""

    def __init__(self, parent: QWidget) -> None:
        self.parent = parent

    def folder(self, title: str) -> str | None:
        chosen = QFileDialog.getExistingDirectory(self.parent, title)
        return chosen or None

    def program(self) -> str | None:
        chosen, _filter = QFileDialog.getOpenFileName(self.parent, _tr("Choose ffmpeg"))
        return chosen or None

    def pin(self) -> str | None:
        """The new PIN; None: cancelled. An empty entry counts as cancelled (never "no PIN")."""
        text, ok = QInputDialog.getText(
            self.parent,
            _tr("Change PIN"),
            _tr("New PIN (4 to 12 digits):"),
            QLineEdit.EchoMode.Password,
        )
        return text.strip() if ok and text.strip() else None

    def disconnect_browser(self, browser: str) -> bool:
        """Confirm Disconnect for the paired ``browser``; True: disconnect."""
        box = QMessageBox(self.parent)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(_tr("Disconnect"))
        box.setText(
            _tr(
                "Disconnect {browser}? It can no longer send videos or load episodes until you "
                "connect it again."
            ).format(browser=browser)
        )
        disconnect = box.addButton(_tr("Disconnect"), QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(_tr("Cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(QMessageBox.StandardButton.NoButton)
        box.exec()
        return box.clickedButton() is disconnect


def _combo(choices: list[tuple[str, Any]]) -> QComboBox:
    box = QComboBox()
    install_combo_dropdown_style(box)
    for label, value in choices:
        box.addItem(label, value)
    return box


class SettingsView(QWidget):
    """The Settings destination. Emits commands and two intents (subtitle style dialog)."""

    commandRequested = Signal(object)  # UpdateSettings
    styleRequested = Signal()  # "Subtitle style..." (spec 5.8 dialog)
    densityChosen = Signal(object)  # Density (UI-only)
    reduceEffectsToggled = Signal(bool)  # UI-only
    extensionDisconnectRequested = Signal()  # confirmed Disconnect of the paired browser (FT2.3)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dialogs = SettingsDialogs(self)
        self.settings = Settings()
        self._pending: str | None = None  # the field (row) of the last change sent
        self.errors: dict[str, QLabel] = {}
        self.fields: dict[str, QWidget] = {}
        self.tab_of: dict[str, int] = {}  # field key -> tab index, filled by _section
        self.web_access: WebAccess | None = None  # set by the main window (spec 5.11.2)
        self.extension_folder: ExtensionFolder | None = None  # set by the main window (FT2.9)
        self._folder: Path | None = None  # the folder shown under Install

        column = QVBoxLayout(self)
        column.setContentsMargins(0, SPACING["s2"], 0, 0)
        column.setSpacing(SPACING["s4"])
        title = QLabel(_tr("Settings"))
        title.setProperty("role", "page-title")
        column.addWidget(title)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("SettingsTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.setAutoFillBackground(False)
        self.tabs.setIconSize(QSize(ICON["sm"], ICON["sm"]))
        for pane in self.tabs.findChildren(QStackedWidget):
            pane.setAutoFillBackground(False)
        bar = self.tabs.tabBar()
        bar.setDrawBase(False)
        bar.setExpanding(False)
        bar.setUsesScrollButtons(False)
        # five tabs (FT2.3) are wider than a narrow Settings (Now Playing beside): the labels
        # elide there instead of raising the view's minimum width
        bar.setElideMode(Qt.TextElideMode.ElideRight)
        bar.installEventFilter(self)  # Alt+P/A/N/B: focus on the tab row (spec 5.13.2)
        column.addWidget(self.tabs, 1)
        self.pages: list[QScrollArea] = []
        self._columns: list[QVBoxLayout] = []
        names = (_tr("&Playback"), _tr("&Appearance"), _tr("&Network"), _tr("&Web stream"))
        for name in (*names, _tr("A&bout")):
            page = QWidget()
            page_column = QVBoxLayout(page)
            page_column.setContentsMargins(0, SPACING["s4"], SPACING["s2"], SPACING["s4"])
            page_column.setSpacing(SPACING["s4"])
            area = scrolling(page)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            # The title and tab row already cost height: a page may shrink to nothing, so the
            # view never raises the view pane minimum (spec 5.13.1); 0 would mean "use the hint".
            area.setMinimumHeight(1)
            self.tabs.addTab(area, name)
            self.pages.append(area)
            self._columns.append(page_column)
        self._refresh_tab_icons()
        for keys, step in (("Ctrl+PgDown", 1), ("Ctrl+PgUp", -1)):
            action = QAction(self)
            action.setShortcut(QKeySequence(keys))
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.triggered.connect(lambda _=False, s=step: self.cycle_tab(s))
            self.addAction(action)

        # Playback
        self.resume = QCheckBox(_tr("Resume where I stopped"))
        self.connect_last = QCheckBox(_tr("Connect to the last device at start-up"))  # M6.15.2
        self.connect_last.setToolTip(
            _tr("Uses the device you used last, as soon as it is found on the network")
        )
        self.on_quit = _combo(
            [(_tr("Stop casting"), OnQuit.STOP), (_tr("Leave playing"), OnQuit.LEAVE_PLAYING)]
        )
        self.quality = _combo(
            [
                (_tr("Fast"), VideoQuality.FAST),
                (_tr("Balanced"), VideoQuality.BALANCED),
                (_tr("Best quality"), VideoQuality.QUALITY),
            ]
        )
        self.hardware = _combo(
            [
                (_tr("Off"), HardwareAccel.OFF),
                (_tr("Automatic"), HardwareAccel.AUTO),
                (_tr("VA-API"), HardwareAccel.VAAPI),
                (_tr("NVENC"), HardwareAccel.NVENC),
                (_tr("Quick Sync"), HardwareAccel.QSV),
            ]
        )
        self._section(
            PLAYBACK_TAB,
            _tr("Playback"),
            [
                ("resume_on_play", "", self.resume),
                ("connect_last_device", "", self.connect_last),
                ("on_quit", _tr("When the app quits"), self.on_quit),
                ("video_quality", _tr("Video quality"), self.quality),
                ("hardware_accel", _tr("Hardware video encoding"), self.hardware),
            ],
        )

        # Subtitles and audio
        self.subtitles = QCheckBox(_tr("Show subtitles"))
        self.subtitle_languages = QLineEdit()
        self.audio_languages = QLineEdit()
        for edit in (self.subtitle_languages, self.audio_languages):
            edit.setPlaceholderText(_tr("e.g. en, fr"))
        self.style_button = QPushButton(_tr("Subtitle style..."))
        subs = self.subtitle_languages
        self._section(
            PLAYBACK_TAB,
            _tr("Subtitles and audio"),
            [
                ("subtitles_enabled", "", self.subtitles),
                ("subtitle_languages", _tr("Preferred subtitle languages"), subs),
                ("audio_languages", _tr("Preferred audio languages"), self.audio_languages),
                ("subtitle_style", "", self.style_button),
            ],
        )

        # Appearance
        self.ui_style = _combo([(_tr("Default"), UiStyle.DEFAULT), (_tr("Glass"), UiStyle.GLASS)])
        self.theme = _combo(
            [(_tr("System"), Theme.SYSTEM), (_tr("Light"), Theme.LIGHT), (_tr("Dark"), Theme.DARK)]
        )
        self.density = _combo(
            [
                (_tr("Compact"), Density.COMPACT),
                (_tr("Standard"), Density.STANDARD),
                (_tr("Comfortable"), Density.COMFORTABLE),
            ]
        )
        self.reduce_effects = QCheckBox(_tr("Reduce effects"))
        self.reduce_effects.setToolTip(_tr("No glow and no animations"))
        self._section(
            APPEARANCE_TAB,
            _tr("Appearance"),
            [
                ("ui_style", _tr("Theme"), self.ui_style),
                ("theme", _tr("Color scheme"), self.theme),
                ("density", _tr("Density"), self.density),
                ("reduce_effects", "", self.reduce_effects),
            ],
        )

        # Network
        self.port_first, self.port_last = QSpinBox(), QSpinBox()
        ports = QHBoxLayout()
        ports.setContentsMargins(0, 0, 0, 0)
        for spin, name in ((self.port_first, _tr("First")), (self.port_last, _tr("Last"))):
            spin.setRange(MIN_PORT, MAX_PORT)
            spin.setAccessibleName(_tr("Media server ports, {which}").format(which=name.lower()))
            ports.addWidget(spin)
        dash = QLabel("-")
        ports.insertWidget(1, dash)
        ports.addStretch(1)
        self._section(
            NETWORK_TAB,
            _tr("Network"),
            [(SERVER_PORTS, _tr("Media server ports"), _box(ports))],
        )

        # Web interface (spec 5.11.2): switch; fields | access card (wraps); portal callout
        self.web_enabled = QCheckBox(_tr("Web interface"))
        self.web_enabled.setProperty("switch", "true")
        self.web_enabled.setAccessibleName(_tr("Web interface"))
        self.web_port = QSpinBox()
        self.web_port.setRange(MIN_PORT, MAX_PORT)
        self.web_bind = QLineEdit()
        self.pin_button = QPushButton(_tr("Change PIN..."))
        self.roots = QListWidget()
        self.roots.setMaximumHeight(120)
        self.roots.setFixedWidth(CONTROL["web-roots"])
        self.roots.setAccessibleName(_tr("Library folders"))
        self.roots.setIconSize(QSize(ICON["sm"], ICON["sm"]))
        # spec 5.11.2: long paths elide (no sideways scroll); the row tooltip has the full path
        self.roots.setItemDelegate(_ViewportWideDelegate(self.roots))
        self.roots.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.add_root = QPushButton(_tr("Add..."))
        self.remove_root = QPushButton(_tr("Remove"))
        roots_buttons = QHBoxLayout()
        roots_buttons.setContentsMargins(0, 0, 0, 0)
        roots_buttons.addWidget(self.add_root)
        roots_buttons.addWidget(self.remove_root)
        roots_buttons.addStretch(1)
        roots = QVBoxLayout()
        roots.setContentsMargins(0, 0, 0, 0)
        roots.addWidget(self.roots, 0, Qt.AlignmentFlag.AlignLeft)
        roots.addLayout(roots_buttons)
        self.roots_hint = _callout(_tr("Some folders are opened through the Flatpak portal"))
        fields = QWidget()
        fields_grid = QGridLayout(fields)
        fields_grid.setContentsMargins(0, 0, 0, 0)
        self._grid(
            NETWORK_TAB,
            fields_grid,
            [
                ("web_port", _tr("Port"), self.web_port),
                ("web_bind", _tr("Listen on"), self.web_bind),
                ("web_pin", _tr("PIN"), self.pin_button),
                ("web_roots", _tr("Library folders"), _hinted(roots)),
            ],
            label_width=CONTROL["web-label"],
            gap=SPACING["s3"],
        )
        self.access = WebAccessWidget(CONTROL["web-qr"])
        self.access.commandRequested.connect(self.commandRequested)  # New PIN
        self.web_card = _FixedWidthFrame()
        self.web_card.setObjectName("WebAccessCard")
        self.web_card.setFixedWidth(CONTROL["web-card"])
        card_column = QVBoxLayout(self.web_card)
        card_column.setContentsMargins(*[SPACING["s3"]] * 4)
        card_column.addWidget(self.access)
        self.web_card.hide()  # shown while the interface is on (show_settings)
        self.web_row = WrapRow(fields, self.web_card)
        switch_error = self._register(NETWORK_TAB, "web_interface_enabled", self.web_enabled)
        group = QGroupBox(_tr("Web interface"))
        outer = QVBoxLayout(group)
        outer.setSpacing(SPACING["s4"])
        switch = QVBoxLayout()
        switch.setSpacing(SPACING["s1"])
        switch.addWidget(self.web_enabled, 0, Qt.AlignmentFlag.AlignLeft)
        switch.addWidget(switch_error)
        outer.addLayout(switch)
        outer.addWidget(self.web_row)
        outer.addLayout(_capped(self.roots_hint))
        self._columns[NETWORK_TAB].addWidget(group)
        self.tabs.currentChanged.connect(self._on_tab_changed)

        # Web stream > Browser extension (FT2.3, design 4.6)
        self.extension_dot = QLabel()
        self.extension_dot.setFixedSize(10, 10)
        self.extension_status = QLabel()
        self.extension_since = QLabel()
        self.extension_since.setProperty("role", "caption")
        self.extension_disconnect = QPushButton(_tr("Disconnect..."))
        self.extension_disconnect.clicked.connect(self._disconnect_extension)
        self.extension_error = QLabel(wordWrap=True)
        self.extension_error.setProperty("role", "danger")
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(SPACING["s2"])
        status_row.addWidget(self.extension_dot)
        status_row.addWidget(self.extension_status)
        status_row.addWidget(self.extension_since)
        status_row.addSpacing(SPACING["s3"])
        status_row.addWidget(self.extension_disconnect)
        status_row.addStretch(1)
        status = QVBoxLayout()
        status.setContentsMargins(0, 0, 0, 0)
        status.setSpacing(SPACING["s1"])
        status.addLayout(status_row)
        status.addWidget(self.extension_error)
        self.extension_hint = QLabel(wordWrap=True)
        self.extension_hint.setProperty("role", "secondary")
        self.extension_hint.setProperty("hinted", True)
        # Install (FT2.9, design 4.6): load-unpacked steps around the folder row
        install = QVBoxLayout()
        install.setContentsMargins(0, 0, 0, 0)
        install.setSpacing(SPACING["s2"])
        steps = (
            _tr("1. Open brave://extensions (or chrome://extensions, edge://extensions)."),
            _tr("2. Turn on Developer mode."),
            _tr("3. Click Load unpacked and choose this folder:"),
        )
        for text in steps:
            install.addWidget(QLabel(text, wordWrap=True))
        self.extension_path = QLineEdit(readOnly=True)
        self.extension_path.setProperty("mono", "true")
        self.extension_path.setAccessibleName(_tr("Extension folder"))
        self.extension_copy = QPushButton(_tr("Copy"))
        self.extension_copy.setAccessibleName(_tr("Copy the extension folder"))
        self.extension_copy.clicked.connect(self._copy_extension_folder)
        self.extension_show = QPushButton(_tr("Show folder"))
        self.extension_show.clicked.connect(self._show_extension_folder)
        self._copied = QTimer(self, singleShot=True, interval=COPIED_MS)
        self._copied.timeout.connect(lambda: self.extension_copy.setText(_tr("Copy")))
        install.addWidget(_row(self.extension_path, self.extension_copy, self.extension_show))
        install.addWidget(
            QLabel(
                _tr(
                    "4. Pin it: click the puzzle icon in the toolbar, then the pin next to "
                    "ChromecastPlaylist."
                ),
                wordWrap=True,
            )
        )
        self._section(
            WEB_STREAM_TAB,
            _tr("Browser extension"),
            [
                ("extension_status", _tr("Status"), _box(status)),
                ("extension_connect", _tr("Connect a browser"), self.extension_hint),
                ("extension_install", _tr("Install"), _hinted(install)),
            ],
        )
        self.extension: ExtensionState = ExtensionState()

        # Web stream > Playback (FT2.6, FT2.7, design 4.6)
        self.web_autostart = QCheckBox(_tr("Start playing on the TV"))
        autostart_hint = QLabel(
            _tr("Only when nothing else plays. Otherwise it waits in Web stream.")
        )
        autostart_hint.setProperty("role", "caption")
        autostart_hint.setWordWrap(True)
        autostart_box = QVBoxLayout()
        autostart_box.setContentsMargins(0, 0, 0, 0)
        autostart_box.setSpacing(SPACING["s1"])
        autostart_box.addWidget(self.web_autostart)
        autostart_box.addWidget(autostart_hint)

        self.web_auto_next = QCheckBox(_tr("Play next automatically"))
        auto_next_hint = QLabel(_tr("The browser loads the next episode and the TV plays it."))
        auto_next_hint.setProperty("role", "caption")
        auto_next_hint.setWordWrap(True)
        auto_next_box = QVBoxLayout()
        auto_next_box.setContentsMargins(0, 0, 0, 0)
        auto_next_box.setSpacing(SPACING["s1"])
        auto_next_box.addWidget(self.web_auto_next)
        auto_next_box.addWidget(auto_next_hint)

        self.web_show_tab = QCheckBox(_tr("Show the episode tab briefly"))
        show_tab_hint = QLabel(
            _tr(
                "Some players load only while visible. Your browser goes back to your tab after"
                " 2-3 seconds."
            )
        )
        show_tab_hint.setProperty("role", "caption")
        show_tab_hint.setWordWrap(True)
        show_tab_box = QVBoxLayout()
        show_tab_box.setContentsMargins(0, 0, 0, 0)
        show_tab_box.setSpacing(SPACING["s1"])
        show_tab_box.addWidget(self.web_show_tab)
        show_tab_box.addWidget(show_tab_hint)

        self._section(
            WEB_STREAM_TAB,
            _tr("Playback"),
            [
                ("web_stream_autostart", _tr("When you send a video"), _hinted(autostart_box)),
                ("web_stream_auto_next", _tr("When an episode ends"), _hinted(auto_next_box)),
                ("web_stream_show_tab", _tr("Loading the next episode"), _hinted(show_tab_box)),
            ],
        )

        # Advanced
        self.ffmpeg_path = QLineEdit()
        self.ffmpeg_path.setPlaceholderText(_tr("The one on PATH"))
        self.ffmpeg_browse = QPushButton(_tr("Browse..."))
        # "Default" like the temp row: the placeholder says what it means; a long label overflowed
        # the page at the 800 px minimum (M6.17 review)
        self.ffmpeg_default = QPushButton(_tr("Default"))
        self.ffmpeg_default.setToolTip(_tr("Use the one on PATH"))
        self.ffmpeg_default.setAccessibleName(_tr("Use the ffmpeg on PATH"))
        self.temp_dir = QLineEdit()
        self.temp_dir.setPlaceholderText(_tr("Default"))
        self.temp_browse = QPushButton(_tr("Browse..."))
        self.temp_default = QPushButton(_tr("Default"))
        self.temp_default.setAccessibleName(_tr("Use the default temporary folder"))
        self.temp_hint = _callout(_tr("Folder opened through the Flatpak portal"))
        temp = QVBoxLayout()
        temp.setContentsMargins(0, 0, 0, 0)
        temp.addWidget(
            _row(self.temp_dir, self.temp_browse, self.temp_default), 0, Qt.AlignmentFlag.AlignLeft
        )
        temp.addLayout(_capped(self.temp_hint))
        self.temp_cap = QDoubleSpinBox()
        self.temp_cap.setRange(MIN_CAP_GIB, MAX_CAP_GIB)
        self.temp_cap.setDecimals(1)
        self.temp_cap.setSuffix(" GiB")
        self._section(
            APPEARANCE_TAB,
            _tr("Advanced"),
            [
                (
                    "ffmpeg_path",
                    _tr("ffmpeg program"),
                    _row(self.ffmpeg_path, self.ffmpeg_browse, self.ffmpeg_default),
                ),
                ("temp_dir", _tr("Temporary folder"), _hinted(temp)),
                ("temp_cap_gib", _tr("Temporary space limit"), self.temp_cap),
            ],
        )

        # About (spec 5.13.5, M11.28)
        self.about_hero = AboutHeroCard()
        self.about_signal = AboutSignalCard()
        self.about_artwork = self.about_hero.artwork
        self.about_title = self.about_hero.title_label
        self.about_description = self.about_hero.description_label
        self.about_meta = self.about_hero.meta_label
        self.about_github_button = self.about_hero.github_button
        self.signal_diagram = self.about_signal.diagram
        self._columns[ABOUT_TAB].addWidget(self.about_hero)
        self._columns[ABOUT_TAB].addWidget(self.about_signal)

        for page_column in self._columns:
            page_column.addStretch(1)  # a short page leaves space under it, no stretched boxes
        for chain in (  # the Copy button right after the field it explains (portal spec 7)
            (self.temp_dir, self.temp_browse, self.temp_default, self.temp_hint.copy_button),
            (self.temp_hint.copy_button, self.temp_cap),
            (  # spec 5.11.2: reading order, the callout's Copy command last
                self.web_enabled,
                self.web_port,
                self.web_bind,
                self.pin_button,
                self.roots,
                self.add_root,
                self.remove_root,
                self.access.copy_url,
                self.access.copy_pin,
                self.access.new_pin,
                self.roots_hint.copy_button,
            ),
        ):
            for first, second in pairwise(chain):
                QWidget.setTabOrder(first, second)
        self._connect()
        self.show_settings(Settings())
        self.show_extension(ExtensionState())

    # ---- building --------------------------------------------------------------------------

    def _section(self, tab: int, title: str, rows: list[tuple[str, str, QWidget]]) -> None:
        group = QGroupBox(title)
        self._grid(tab, QGridLayout(group), rows)
        self._columns[tab].addWidget(group)

    def _grid(
        self,
        tab: int,
        grid: QGridLayout,
        rows: list[tuple[str, str, QWidget]],
        *,
        label_width: int = LABEL_WIDTH,
        gap: int = SPACING["s4"],
    ) -> None:
        """Label | field rows with an error line under each field."""
        grid.setHorizontalSpacing(gap)
        grid.setVerticalSpacing(SPACING["s1"])
        grid.setColumnStretch(1, 1)
        for i, (key, label_text, widget) in enumerate(rows):
            label = QLabel(label_text)
            label.setFixedWidth(label_width)
            label.setWordWrap(True)
            label.setBuddy(widget)
            if label_text and not widget.accessibleName():
                widget.setAccessibleName(label_text)
            hinted = bool(widget.property("hinted"))
            if hinted:  # top-aligned to the field, not centred on field + callout
                label.setMinimumHeight(LABEL_MIN_HEIGHT)
            label_align = Qt.AlignmentFlag.AlignTop if hinted else Qt.AlignmentFlag.AlignVCenter
            grid.addWidget(label, 2 * i, 0, label_align)
            # a hinted field (_hinted) takes the whole column; the rest keep their own width
            align = Qt.AlignmentFlag(0) if hinted else Qt.AlignmentFlag.AlignLeft
            grid.addWidget(widget, 2 * i, 1, align)
            grid.addWidget(self._register(tab, key, widget), 2 * i + 1, 1)

    def _register(self, tab: int, key: str, widget: QWidget) -> QLabel:
        """Record the field of ``key`` and return its (hidden) error line."""
        error = QLabel(wordWrap=True)
        error.setProperty("role", "danger")
        error.hide()
        self.errors[key] = error
        self.fields[key] = widget
        self.tab_of[key] = tab
        return error

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        bar = self.tabs.tabBar()
        if watched is bar and event.type() is QEvent.Type.Shortcut:
            bar.setFocus(Qt.FocusReason.ShortcutFocusReason)  # then the tab bar switches tab
        elif (
            watched is bar and isinstance(event, QKeyEvent) and event.type() is QEvent.Type.KeyPress
        ):
            ends = {Qt.Key.Key_Home: 0, Qt.Key.Key_End: bar.count() - 1}  # QTabBar has no Home/End
            if event.key() in ends and not event.modifiers():
                self.tabs.setCurrentIndex(ends[Qt.Key(event.key())])
                return True
        return super().eventFilter(watched, event)

    def cycle_tab(self, step: int) -> None:
        """Ctrl+Tab / Ctrl+PageDown (``1``) and the reverse keys (``-1``); wraps."""
        self.tabs.setCurrentIndex((self.tabs.currentIndex() + step) % self.tabs.count())

    def show_field(self, key: str) -> None:
        """Show the tab holding ``key`` and scroll its error line and field into view. Focus is
        not set here (the error text and border carry the message, spec 5.13.3)."""
        tab = self.tab_of[key]
        self.tabs.setCurrentIndex(tab)
        area = self.pages[tab]
        self._columns[tab].activate()  # place a just-shown error label before measuring
        if not self.errors[key].isHidden():
            area.ensureWidgetVisible(self.errors[key])
        area.ensureWidgetVisible(self.fields[key])

    def _connect(self) -> None:
        def check(box: QCheckBox, key: str) -> None:
            box.toggled.connect(lambda on: self._send(key, on))

        def combo(box: QComboBox, key: str) -> None:
            values = [box.itemData(i) for i in range(box.count())]
            kind = type(getattr(self.settings, key))  # the enum (Qt hands back a plain str)
            box.activated.connect(lambda i: self._send(key, kind(values[i])))

        def text(edit: QLineEdit, key: str, value: Callable[[str], object]) -> None:
            edit.editingFinished.connect(lambda: self._send(key, value(edit.text())))

        check(self.resume, "resume_on_play")
        check(self.connect_last, "connect_last_device")
        check(self.subtitles, "subtitles_enabled")
        check(self.web_enabled, "web_interface_enabled")
        check(self.web_autostart, "web_stream_autostart")
        check(self.web_auto_next, "web_stream_auto_next")
        check(self.web_show_tab, "web_stream_show_tab")
        combo(self.on_quit, "on_quit")
        combo(self.quality, "video_quality")
        combo(self.hardware, "hardware_accel")
        combo(self.ui_style, "ui_style")
        combo(self.theme, "theme")
        text(self.subtitle_languages, "subtitle_languages", parse_languages)
        text(self.audio_languages, "audio_languages", parse_languages)
        text(self.web_bind, "web_bind", str.strip)
        text(self.ffmpeg_path, "ffmpeg_path", str.strip)
        text(self.temp_dir, "temp_dir", str.strip)
        for spin in (self.port_first, self.port_last, self.web_port, self.temp_cap):
            spin.setKeyboardTracking(False)  # typing sends once, on Enter or leaving the field
            editor = spin.findChild(QLineEdit)
            if editor is not None:  # the QSS padding does not reach a spin box's inner editor
                editor.setTextMargins(10, 0, 0, 0)
        self.port_first.valueChanged.connect(lambda _v: self._send_ports())
        self.port_last.valueChanged.connect(lambda _v: self._send_ports())
        self.web_port.valueChanged.connect(lambda v: self._send("web_port", v))
        self.temp_cap.valueChanged.connect(lambda v: self._send("temp_cap_gib", float(v)))
        self.density.activated.connect(
            lambda i: self.densityChosen.emit(Density(self.density.itemData(i)))
        )
        self.reduce_effects.toggled.connect(self.reduceEffectsToggled)
        self.style_button.clicked.connect(self.styleRequested)
        self.pin_button.clicked.connect(self._change_pin)
        self.add_root.clicked.connect(self._add_root)
        self.remove_root.clicked.connect(self._remove_root)
        self.roots.currentRowChanged.connect(lambda row: self.remove_root.setEnabled(row >= 0))
        self.ffmpeg_browse.clicked.connect(self._browse_ffmpeg)
        self.ffmpeg_default.clicked.connect(lambda: self._send("ffmpeg_path", ""))
        self.temp_browse.clicked.connect(self._browse_temp)
        self.temp_default.clicked.connect(lambda: self._send("temp_dir", ""))

    # ---- intents ---------------------------------------------------------------------------

    def _send(self, key: str, value: Any) -> None:
        if key != "web_pin" and getattr(self.settings, key) == value:
            return  # unchanged (focus left a field without an edit)
        self._set_error(key, None)
        self._pending = key
        self.commandRequested.emit(UpdateSettings(**{key: value}))

    def _send_ports(self) -> None:
        first, last = self.port_first.value(), self.port_last.value()
        if (first, last) == (self.settings.server_port_first, self.settings.server_port_last):
            return
        self._set_error(SERVER_PORTS, None)
        self._pending = SERVER_PORTS
        self.commandRequested.emit(UpdateSettings(server_port_first=first, server_port_last=last))

    def _change_pin(self) -> None:
        pin = self.dialogs.pin()
        if pin is not None:
            self._send("web_pin", pin)

    def _add_root(self) -> None:
        folder = self.dialogs.folder(_tr("Add a library folder"))
        if folder is not None and folder not in self.settings.web_roots:
            self._send("web_roots", (*self.settings.web_roots, folder))

    def _remove_root(self) -> None:
        row = self.roots.currentRow()
        if 0 <= row < len(self.settings.web_roots):
            roots = self.settings.web_roots
            self._send("web_roots", roots[:row] + roots[row + 1 :])

    def _browse_ffmpeg(self) -> None:
        path = self.dialogs.program()
        if path is not None:
            self._send("ffmpeg_path", path)

    def _browse_temp(self) -> None:
        folder = self.dialogs.folder(_tr("Temporary folder"))
        if folder is not None:
            self._send("temp_dir", folder)

    # ---- rendering -------------------------------------------------------------------------

    def show_settings(self, settings: Settings, *, force: bool = False) -> None:
        """Render ``settings``. A text field being edited keeps its text unless ``force``."""
        if settings != self.settings:
            self._pending = None
            for key in self.errors:
                self._set_error(key, None)
        self.settings = s = settings
        widgets: list[QWidget] = [*self.fields.values(), self.port_first, self.port_last]
        widgets += [self.subtitle_languages, self.audio_languages, self.ffmpeg_path, self.temp_dir]
        widgets += [self.web_bind, self.web_port, self.temp_cap, self.roots, self.web_autostart]
        for w in widgets:
            w.blockSignals(True)
        self.resume.setChecked(s.resume_on_play)
        self.connect_last.setChecked(s.connect_last_device)
        self.subtitles.setChecked(s.subtitles_enabled)
        self.web_enabled.setChecked(s.web_interface_enabled)
        self.web_autostart.setChecked(s.web_stream_autostart)
        self.web_auto_next.setChecked(s.web_stream_auto_next)
        self.web_show_tab.setChecked(s.web_stream_show_tab)
        for box, value in (
            (self.on_quit, s.on_quit),
            (self.quality, s.video_quality),
            (self.hardware, s.hardware_accel),
            (self.ui_style, s.ui_style),
            (self.theme, s.theme),
        ):
            box.setCurrentIndex(max(box.findData(value), 0))
        for edit, text in (
            (self.subtitle_languages, ", ".join(s.subtitle_languages)),
            (self.audio_languages, ", ".join(s.audio_languages)),
            (self.web_bind, s.web_bind),
            (self.ffmpeg_path, s.ffmpeg_path),
            (self.temp_dir, s.temp_dir),
        ):
            if force or not edit.hasFocus():
                edit.setText(text)
        for spin, number in (
            (self.port_first, s.server_port_first),
            (self.port_last, s.server_port_last),
            (self.web_port, s.web_port),
        ):
            if force or not spin.hasFocus():
                spin.setValue(number)
        if force or not self.temp_cap.hasFocus():
            self.temp_cap.setValue(s.temp_cap_gib)
        if list(s.web_roots) != [self.roots.item(i).text() for i in range(self.roots.count())]:
            self.roots.clear()
            self.roots.addItems(list(s.web_roots))
        temp_command = portal_override(s.temp_dir)
        _show_callout(self.temp_hint, temp_command)
        self.temp_dir.setToolTip(_portal_tip() if temp_command else "")
        self._mark_roots()
        self.remove_root.setEnabled(self.roots.currentRow() >= 0)
        for w in widgets:
            w.blockSignals(False)
        shown = not self.web_card.isHidden()
        self.web_card.setVisible(s.web_interface_enabled)  # off: no card and no gap
        if s.web_interface_enabled and not shown:
            self.refresh_web()

    def show_extension(self, state: ExtensionState) -> None:
        """Render the browser extension status (Qt-only state; the code is never shown here)."""
        self.extension = state
        browser = state.browser
        if not state.listening:
            dot, text = "danger", _tr("Browser connection unavailable")
        elif browser is None:
            dot, text = "text-muted", _tr("Not connected")
        elif not state.online:
            dot, text = "warn", _tr("Browser not connected")
        elif not state.enabled:
            dot, text = "warn", _tr("Send to app is off in {browser}").format(browser=browser)
        else:
            dot, text = "ok", _tr("Connected · {browser}").format(browser=browser)
        glyph = "dot" if browser or not state.listening else "dot-hollow"
        set_icon(self.extension_dot, glyph, dot, 10)
        self.extension_status.setText(text)
        since = state.since
        self.extension_since.setVisible(since is not None)
        if since is not None:
            local = since.astimezone()
            day = QDate(local.year, local.month, local.day)
            self.extension_since.setText(
                _tr("since {date}").format(date=self.locale().toString(day, "d MMM yyyy"))
            )
        self.extension_disconnect.setVisible(browser is not None)
        self.extension_error.setVisible(not state.listening)
        failed = "" if state.listening else user_text("webstream_listen_failed")
        self.extension_error.setText(failed)
        hint = _tr("Click Connect in the extension's panel, then allow it here.")
        if browser is not None:
            replaces = _tr("Connecting another browser replaces {browser}.")
            hint += " " + replaces.format(browser=browser)
        self.extension_hint.setText(hint)

    def refresh_extension_folder(self) -> None:
        """Ask for the extension folder (copies the shipped extension there) and show it."""
        if self.extension_folder is None:
            return
        folder = self.extension_folder()
        self.extension_path.setText(
            str(folder) if folder else _tr("Not included in this copy of the app")
        )
        self.extension_path.setToolTip(str(folder) if folder else "")
        self.extension_path.setCursorPosition(0)
        self.extension_copy.setEnabled(folder is not None)
        self.extension_show.setEnabled(folder is not None)
        self._folder = folder

    def _copy_extension_folder(self) -> None:
        if self._folder is not None:
            QGuiApplication.clipboard().setText(str(self._folder))
            self.extension_copy.setText(_tr("Copied"))
            self._copied.start()

    def _show_extension_folder(self) -> None:
        if self._folder is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._folder)))

    def _disconnect_extension(self) -> None:
        browser = self.extension.browser
        if browser is not None and self.dialogs.disconnect_browser(browser):
            self.extensionDisconnectRequested.emit()

    def refresh_web(self) -> None:
        """Show the current address and PIN in the card. The lookup runs only while the card is
        on screen (Settings shown, Network tab current, interface on), as for the dialog."""
        if self.web_access is not None and self.web_card.isVisible():
            self.access.show_access(*self.web_access())

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.refresh_web()  # the address may have changed while another view was shown
        if self.tabs.currentIndex() == WEB_STREAM_TAB:
            self.refresh_extension_folder()

    def _mark_roots(self) -> None:
        """Full-path tooltip on each row, plus the info icon and note on portal rows; one callout
        for the list."""
        commands = [portal_override(r) for r in self.settings.web_roots]
        for i, (root, command) in enumerate(zip(self.settings.web_roots, commands, strict=True)):
            self.roots.item(i).setToolTip(f"{root}\n{_portal_tip()}" if command else root)
        self._root_icons()
        _show_callout(self.roots_hint, next((c for c in commands if c), None))

    def _on_tab_changed(self, index: int) -> None:
        self._refresh_tab_icons()
        self.refresh_web()
        if index == WEB_STREAM_TAB:
            self.refresh_extension_folder()

    def _refresh_tab_icons(self) -> None:
        current = self.tabs.currentIndex()
        for index, glyph in enumerate(_TAB_ICONS):
            role = "text" if index == current else "text-secondary"
            self.tabs.setTabIcon(index, icon(glyph, role, ICON["sm"]))

    def _root_icons(self) -> None:
        mark = icon("info", "text-secondary", ICON["sm"])
        for i in range(self.roots.count()):
            item = self.roots.item(i)
            item.setIcon(mark if portal_override(item.text()) else QIcon())

    def changeEvent(self, event: QEvent) -> None:
        kind = event.type()
        palette = (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange)
        if kind in palette:
            if hasattr(self, "roots"):  # hasattr: not during __init__
                self._root_icons()  # list item icons are not set_icon widgets: recolour them here
            if hasattr(self, "tabs"):
                self._refresh_tab_icons()
        if kind in (*palette, QEvent.Type.StyleChange):
            if hasattr(self, "about_artwork"):
                self.about_artwork.update()
            if hasattr(self, "signal_diagram"):
                self.signal_diagram.update()
        super().changeEvent(event)

    def show_appearance(self, density: Density, reduce_effects: bool) -> None:
        """Render the UI-only Appearance choices (no signal goes out)."""
        for w in (self.density, self.reduce_effects):
            w.blockSignals(True)
        self.density.setCurrentIndex(max(self.density.findData(density), 0))
        self.reduce_effects.setChecked(reduce_effects)
        for w in (self.density, self.reduce_effects):
            w.blockSignals(False)

    def show_field_error(self, code: str) -> bool:
        """A rejected change: the message under the field sent last, every field back to the
        snapshot. False: no change of this view is waiting (the caller shows a banner)."""
        key = self._pending
        if key is None or code not in SETTINGS_CODES:
            return False
        self._pending = None
        self._set_error(key, user_text(code))
        self.show_settings(self.settings, force=True)
        self.show_field(key)
        return True

    def _set_error(self, key: str, text: str | None) -> None:
        error, field = self.errors[key], self.fields[key]
        error.setText(text or "")
        error.setVisible(text is not None)
        for w in [field, *field.findChildren(QWidget)]:
            if isinstance(w, QLineEdit | QAbstractSpinBox):
                w.setProperty("invalid", "true" if text else "false")
                w.style().unpolish(w)
                w.style().polish(w)


def _portal_tip() -> str:
    return _tr("Flatpak portal folder. See the note below.")


def _callout(title: str) -> CommandCallout:
    """The Flatpak portal callout (M11.20); its command is set when it is shown."""
    callout = CommandCallout(
        title,
        _tr(
            "The app gets only a temporary path to it. For direct access, run this command in a"
            " terminal on your computer:"
        ),
        "",
        _tr(
            "Replace {folder} with the real path of the folder, for example ~/Videos. Then restart"
            " the app and choose the folder again."
        ),
        "<folder>",
    )
    callout.hide()
    return callout


def _show_callout(callout: CommandCallout, command: str | None) -> None:
    if command is not None:
        callout.set_command(command)
    callout.setVisible(command is not None)


def _capped(callout: CommandCallout) -> QHBoxLayout:
    """The callout left in a row: a box layout measures its height at the capped width; set
    straight in the column, it was measured at the column width and lost lines (portal spec 9.4)."""
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.addWidget(callout, 1)
    row.addStretch(0)
    return row


def _hinted(layout: QVBoxLayout) -> QWidget:
    """A field with a hint under it, as wide as the column: a word-wrapped hint in a narrower box
    lost its last lines (the grid measures height at the column width)."""
    box = _box(layout)
    box.setProperty("hinted", True)
    return box


def _box(layout: QHBoxLayout | QVBoxLayout) -> QWidget:
    box = QWidget()
    box.setLayout(layout)
    return box


def _row(edit: QLineEdit, *buttons: QPushButton) -> QWidget:
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    edit.setMinimumWidth(200)
    row.addWidget(edit, 1)
    for button in buttons:
        row.addWidget(button)
    return _box(row)


class _ViewportWideDelegate(QStyledItemDelegate):
    """No width wish: a list row is then exactly as wide as the viewport, so long text elides
    instead of widening the row behind a horizontal scroll bar (M11.22 D2)."""

    def sizeHint(
        self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> QSize:
        return QSize(0, super().sizeHint(option, index).height())


class _FixedWidthFrame(QFrame):
    """A fixed-width frame that reports its height at its own width. Without this, a stacked
    box layout asks for the height at the row's full width; a word-wrapped label inside then
    measures as one line and gets cut (M11.22 D1). Qt reads a layout's height-for-width
    directly, so the frame hides it and gives a plain size hint instead."""

    def hasHeightForWidth(self) -> bool:
        return False

    def sizeHint(self) -> QSize:
        layout, width = self.layout(), self.maximumWidth()
        if layout is None or not layout.hasHeightForWidth():
            return super().sizeHint()
        return QSize(width, layout.totalHeightForWidth(width))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()


class WrapRow(QWidget):
    """Two columns in equal halves when both fit, else stacked (spec 5.11.2): one box layout
    whose direction flips with the width. Wide: ``first`` left in its half, ``second`` centred in
    the other; stacked: ``second`` under ``first``, on its left edge. A hidden ``second`` counts as
    wide, so ``first`` does not move when it appears."""

    def __init__(self, first: QWidget, second: QWidget) -> None:
        super().__init__()
        self.first, self.second = first, second
        self.box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(SPACING["s4"])
        top = Qt.AlignmentFlag.AlignTop
        self.box.addWidget(first, 1, top | Qt.AlignmentFlag.AlignLeft)
        self.box.addWidget(second, 1, top | Qt.AlignmentFlag.AlignHCenter)
        second.installEventFilter(self)  # shown or hidden: decide again at the same width

    def is_wide(self, width: int) -> bool:
        """Both halves hold the wider column (live size hint: fonts and translations count)."""
        half = max(self.first.sizeHint().width(), self.second.minimumWidth())
        return self.second.isHidden() or width >= 2 * half + self.box.spacing()

    def _place(self, width: int) -> None:
        wide = self.is_wide(width)
        self.box.setDirection(
            QBoxLayout.Direction.LeftToRight if wide else QBoxLayout.Direction.TopToBottom
        )
        side = Qt.AlignmentFlag.AlignHCenter if wide else Qt.AlignmentFlag.AlignLeft
        self.box.setAlignment(self.second, Qt.AlignmentFlag.AlignTop | side)

    def resizeEvent(self, event: QResizeEvent) -> None:
        self._place(event.size().width())  # flipping keeps the row's width: no oscillation
        super().resizeEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.second and event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            self._place(self.width())
        return super().eventFilter(watched, event)
