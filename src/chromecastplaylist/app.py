"""The desktop app: QApplication, single-instance guard, core start and stop, main window.

Order at start: logging and temp settings, temp space sweep, QApplication, single-instance
lock (a second launch raises the first window and exits 0), core (settings file, store), media
keys (MPRIS on Linux, SMTC on Windows), bridge, theme, main window, then the ffmpeg check on a
worker thread (the modal opens over the window when it fails). At exit, in reverse: the bridge
stops listening, media keys stop, the core shuts down (jobs, servers, device, store), the lock is
released.

The "ffmpeg is needed" modal (spec 9.2) also opens for an ``ffmpeg_*`` error at run time (M6.11.1);
its Quit quits the app. SIGINT (Ctrl-C) and SIGTERM quit the same way as closing the window
(M6.11.3), unless the signal was ignored when the app started (a background job).

Closing the main window quits (user decision 2026-11-20); "quit on last window closed" is off so
that a window hidden to the tray (M6.7.3) or a closed dialog never ends the app.
"""

import contextlib
import logging
import signal
import socket
import sys
import threading
from collections.abc import Callable
from types import FrameType
from typing import TYPE_CHECKING

from PySide6.QtCore import QSocketNotifier, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QMessageBox

from chromecastplaylist.core import tempspace
from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.errors import (
    FFMPEG_CODES,
    ChromecastPlaylistError,
    TranscodeError,
    user_text,
)
from chromecastplaylist.core.extension_listener import ExtensionListener
from chromecastplaylist.core.ffmpeg import FfmpegTools, find_tools_async
from chromecastplaylist.core.logging import setup_logging
from chromecastplaylist.core.packaging import desktop_id, install_extension
from chromecastplaylist.core.paths import data_dir, ensure_dir
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings, Theme, UiStyle, settings_path
from chromecastplaylist.core.store import Store, default_db_path
from chromecastplaylist.core.tempconfig import apply_temp_settings
from chromecastplaylist.core.tempspace import process_temp_space
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.ffmpeg_dialog import FfmpegDialog, ToolCheck, check_tools, tool_names
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.ui.single_instance import SingleInstance
from chromecastplaylist.ui.theme import Scheme, apply_theme
from chromecastplaylist.web.server import WebListener

if TYPE_CHECKING:
    from chromecastplaylist.mpris import MprisService
    from chromecastplaylist.smtc import SmtcService

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
DESKTOP_FILE_NAME = desktop_id()  # data/linux/chromecastplaylist.desktop; the app ID in Flatpak


def run(*, verbose: bool = False, temp_dir: str | None = None, temp_cap: str | None = None) -> int:
    """Start the application. Returns the process exit code.

    ``temp_dir`` / ``temp_cap`` are the command-line values (override environment and config
    file). Raises a ``ConfigError`` subclass for an unusable cap or ``--temp-dir`` (TranscodeError
    when no instance can be made in ``--temp-dir``); a stored temp
    folder that cannot be used falls back to the default one (M11.18), so it never stops start-up.
    """
    setup_logging(level=logging.DEBUG if verbose else logging.INFO)
    settings = apply_temp_settings(cli_dir=temp_dir, cli_cap=temp_cap, fallback=True)
    log.info("temp cap %.1f GiB", settings.cap_bytes / 1024**3)
    try:
        space = process_temp_space()  # locks this instance's temp directory (released at exit)
    except TranscodeError as exc:
        if temp_dir is not None:  # an explicit --temp-dir is the user's order: report it
            raise
        log.warning("temp folder unusable (%s); using the default temp folder", exc.code)
        tempspace.configure(None, settings.cap_bytes)  # the saved setting stays as it is
        try:
            space = process_temp_space()
        except TranscodeError as exc2:  # the jobs report it again when they need the folder
            log.warning("default temp folder unusable (%s)", exc2.code)
            space = None
    if space is not None:
        space.sweep()  # what dead instances left behind, incl. orphaned ffmpeg
    log.info("ChromecastPlaylist started")
    return _run_ui()


def _run_ui() -> int:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(sys.argv[:1])  # our options are not Qt's
    app.setApplicationName("ChromecastPlaylist")
    app.setDesktopFileName(DESKTOP_FILE_NAME)  # Wayland app_id: ties windows to the .desktop file
    app.setQuitOnLastWindowClosed(False)
    instance = SingleInstance(ensure_dir(data_dir()))
    if not instance.acquire():
        log.info("already running; asked that instance to show its window")
        return EXIT_OK
    try:
        with QuitOnSignals(app):  # from here a SIGTERM during start also ends in release()
            desktop = DesktopApp(app, make_service(), media_keys=sys.platform in ("linux", "win32"))
            try:
                desktop.start()
                instance.activated.connect(desktop.activate)
                log.info("main window shown")
                return app.exec()
            finally:
                desktop.stop()
    except ChromecastPlaylistError as exc:
        log.error("start failed: %s", exc.code)
        QMessageBox.critical(None, "ChromecastPlaylist", user_text(exc.code))
        return EXIT_ERROR
    finally:
        instance.release()


def make_service() -> CoreService:
    """The real core: settings file, SQLite store, ffmpeg from the ``ffmpeg_path`` setting, the
    web interface listener (M7.16; it runs while ``web_interface_enabled`` is on) and the browser
    extension listener (FT2.3; always, on 127.0.0.1)."""

    async def tools() -> FfmpegTools:  # read at each lookup: a path chosen in the modal applies
        return await find_tools_async(*tool_names(service.snapshot().settings.ffmpeg_path))

    listener = WebListener()  # the core makes it before it exists itself: core set below
    service = CoreService(
        CoreDeps(
            tools=tools,
            store=lambda: Store(default_db_path()),
            web=lambda: listener,
            extension=ExtensionListener,  # the browser extension's loopback listener (FT2.3)
            durations=True,
            thumbnails=True,
            prefetch_subtitles=True,
        ),
        settings_file=settings_path(),
    )
    listener.core = service
    return service


class DesktopApp:
    """Core, bridge, theme and window of one run; :meth:`stop` undoes :meth:`start`."""

    def __init__(
        self,
        app: QApplication,
        service: CoreService,
        check: Callable[[str], str | None] = check_tools,
        *,
        media_keys: bool = False,
    ) -> None:
        self.app = app
        self.service = service
        self._check = check
        self._media_keys = media_keys  # MPRIS (Linux) or SMTC (Windows); off in tests
        self.mpris: MprisService | None = None
        self.smtc: SmtcService | None = None
        self.bridge: CoreBridge | None = None
        self.window: MainWindow | None = None
        self.scheme: Scheme | None = None
        self._theme: Theme | None = None
        self._ui_style: UiStyle = UiStyle.DEFAULT
        self.modal: FfmpegDialog | None = None
        self._start_check: ToolCheck | None = None

    def start(self) -> None:
        """Start everything, show the window and start the ffmpeg check (its modal comes later,
        from the event loop). Raises ``ChromecastPlaylistError`` when the core cannot start."""
        self.service.start()
        # Refresh the data-dir extension copy after an app update (README: "keeps that folder up
        # to date"); file I/O, so off the GUI thread. The Settings tab copies again on show.
        threading.Thread(target=install_extension, name="extension-copy", daemon=True).start()
        if self._media_keys and sys.platform == "win32":
            from chromecastplaylist.smtc import SmtcService

            self.smtc = SmtcService(self.service)
            self.smtc.start()  # False (logged) without the winrt binding; the app runs on
        elif self._media_keys:
            from chromecastplaylist.mpris import MprisService  # dbus-fast: Linux only

            self.mpris = MprisService(self.service)
            self.mpris.start()  # False (logged) without a session bus; the app runs on
        bridge = self.bridge = CoreBridge(self.service)
        self._apply_theme(bridge.snapshot.settings.theme, bridge.snapshot.settings.ui_style)
        bridge.settingsChanged.connect(self._on_settings)
        bridge.errorOccurred.connect(self._on_error)
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_system_scheme)
        self.window = MainWindow(bridge)
        self.window.show()
        self._start_check = ToolCheck(self._check, self.window)
        self._start_check.done.connect(self._on_start_check)
        self._start_check.start(bridge.snapshot.settings.ffmpeg_path)

    def activate(self) -> None:
        if self.window is not None:
            self.window.activate()

    def stop(self) -> None:
        """Bridge first (no events into dying widgets), media keys, then the core. Idempotent."""
        if self.modal is not None:
            self.modal.deleteLater()
        if self.bridge is not None:
            QGuiApplication.styleHints().colorSchemeChanged.disconnect(self._on_system_scheme)
            self.bridge.close()
        if self.mpris is not None:
            self.mpris.stop()
            self.mpris = None
        if self.smtc is not None:
            self.smtc.stop()
            self.smtc = None
        try:
            self.service.shutdown()
        except TimeoutError:
            log.warning("the core did not stop in time")
        if self.window is not None:
            self.window.deleteLater()
        self.bridge = self.window = self.modal = self._start_check = None

    def _on_start_check(self, _path: str, code: str | None) -> None:
        if code is not None:
            log.warning("ffmpeg check at start: %s", code)
            self._open_modal(code)

    def _on_error(self, code: str, _item_id: str | None, _skipped: bool) -> None:
        if code in FFMPEG_CODES:
            log.warning("ffmpeg error at run time: %s", code)
            self._open_modal(code)  # the window shows its banner too

    def _open_modal(self, code: str) -> None:
        """One modal at a time over the window; a later code while it is open is ignored."""
        if self.modal is not None or self.bridge is None or self.window is None:
            return
        path = self.bridge.snapshot.settings.ffmpeg_path
        dialog = self.modal = FfmpegDialog(code, path, check=self._check, parent=self.window)
        dialog.finished.connect(lambda result: self._on_modal_finished(dialog, path, result))
        dialog.open()

    def _on_modal_finished(self, dialog: FfmpegDialog, path: str, result: int) -> None:
        if self.modal is dialog:
            self.modal = None
        dialog.deleteLater()
        if result != FfmpegDialog.DialogCode.Accepted:
            log.info("quit from the ffmpeg modal")
            self.app.quit()
            return
        if self.window is not None and self.window.banner.code in FFMPEG_CODES:
            self.window.banner.dismiss()  # ffmpeg works now
        if self.bridge is not None and dialog.ffmpeg_path != path:
            self.bridge.dispatch(UpdateSettings(ffmpeg_path=dialog.ffmpeg_path))

    def _apply_theme(self, theme: Theme, ui_style: UiStyle) -> None:
        self._theme = theme
        self._ui_style = ui_style
        self.scheme = apply_theme(self.app, theme, ui_style)

    def _on_settings(self, settings: Settings) -> None:
        if settings.theme != self._theme or settings.ui_style != self._ui_style:
            self._apply_theme(settings.theme, settings.ui_style)

    def _on_system_scheme(self, _scheme: Qt.ColorScheme) -> None:
        if self._theme is Theme.SYSTEM:
            self._apply_theme(Theme.SYSTEM, self._ui_style)


class QuitOnSignals:
    """While active, SIGINT and SIGTERM call ``app.quit()`` (the path of closing the window); a
    signal that arrives before ``app.exec()`` quits the loop as soon as it starts.

    Qt's event loop runs no Python code while idle, so a Python signal handler would wait for the
    next event: ``signal.set_wakeup_fd`` writes a byte to a socket that a ``QSocketNotifier``
    watches, which wakes the loop and lets the handler run. A signal that was ignored when the app
    started (``SIG_IGN``, a background job) stays ignored. Main thread only.
    """

    SIGNALS = (signal.SIGINT, signal.SIGTERM)

    def __init__(self, app: QApplication) -> None:
        self._app = app
        self._previous: dict[int, Callable[[int, FrameType | None], object] | int | None] = {}
        self._sockets: tuple[socket.socket, socket.socket] | None = None
        self._notifier: QSocketNotifier | None = None
        self._old_fd = -1

    def __enter__(self) -> "QuitOnSignals":
        read, write = self._sockets = socket.socketpair()
        read.setblocking(False)
        write.setblocking(False)
        self._notifier = QSocketNotifier(read.fileno(), QSocketNotifier.Type.Read)
        self._notifier.activated.connect(self._drain)
        self._old_fd = signal.set_wakeup_fd(write.fileno())
        for sig in self.SIGNALS:
            if signal.getsignal(sig) is not signal.SIG_IGN:
                self._previous[sig] = signal.signal(sig, self._on_signal)
        return self

    def __exit__(self, *_exc: object) -> None:
        for sig, handler in self._previous.items():
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)  # None: set in C
        self._previous.clear()
        signal.set_wakeup_fd(self._old_fd)
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._sockets is not None:
            for sock in self._sockets:
                sock.close()
            self._sockets = None

    def _on_signal(self, signum: int, _frame: FrameType | None) -> None:
        log.info("%s received, quitting", signal.Signals(signum).name)
        QTimer.singleShot(0, self._app.quit)  # posted: quit() before exec() would be ignored

    def _drain(self) -> None:
        """Empty the socket; the Python handler runs when control comes back to Python."""
        if self._sockets is not None:
            with contextlib.suppress(OSError):  # BlockingIOError: nothing left
                self._sockets[0].recv(64)
