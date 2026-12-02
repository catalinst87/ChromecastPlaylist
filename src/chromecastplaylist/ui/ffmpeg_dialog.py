"""The start check for ffmpeg and the "ffmpeg is needed" modal (desktop spec 6, 9.2).

The check runs ``<tool> -version`` (up to its timeout), so it never runs on the GUI thread:
:class:`ToolCheck` runs it on a worker thread and hands the result back as a queued signal.
"""

import contextlib
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.errors import ChromecastPlaylistError, FfmpegError, user_text
from chromecastplaylist.core.ffmpeg import find_tools
from chromecastplaylist.core.packaging import (
    FfmpegGuidance,
    detect_packaging,
    ffmpeg_guidance,
)

log = logging.getLogger(__name__)


def _tr(text: str) -> str:
    return QCoreApplication.translate("FfmpegDialog", text)


def tool_names(ffmpeg_path: str) -> tuple[str, str]:
    """ffmpeg and ffprobe for the ``ffmpeg_path`` setting: "" = both on PATH, else ffprobe is
    the file next to the chosen ffmpeg."""
    if not ffmpeg_path:
        return "ffmpeg", "ffprobe"
    path = Path(ffmpeg_path)
    return str(path), str(path.with_name("ffprobe" + path.suffix))


def check_tools(ffmpeg_path: str) -> str | None:
    """None when ffmpeg and ffprobe are usable, else the error code. Blocking (short)."""
    try:
        find_tools(*tool_names(ffmpeg_path))
    except ChromecastPlaylistError as exc:
        return exc.code
    return None


class ToolCheck(QObject):
    """Runs ``check(ffmpeg_path)`` on a worker thread; :attr:`done` (path, code or None) is
    emitted on the thread this object lives in (the GUI thread). Deleting the object before the
    check ends drops the result."""

    done = Signal(str, object)  # ffmpeg_path, code (str | None)
    _finished = Signal(str, object)  # emitted on the worker thread

    def __init__(self, check: Callable[[str], str | None], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._check = check
        self._finished.connect(self.done.emit, Qt.ConnectionType.QueuedConnection)

    def start(self, ffmpeg_path: str) -> None:
        threading.Thread(
            target=self._run, args=(ffmpeg_path,), name="ffmpeg-check", daemon=True
        ).start()

    def _run(self, ffmpeg_path: str) -> None:
        try:
            code = self._check(ffmpeg_path)
        except Exception:  # a bug in the check must not leave the modal waiting forever
            log.exception("the ffmpeg check failed")
            code = FfmpegError.code
        with contextlib.suppress(RuntimeError):  # the C++ object was deleted meanwhile
            self._finished.emit(ffmpeg_path, code)


class FfmpegDialog(QDialog):
    """Accepted: ffmpeg works now (``ffmpeg_path`` is what to save); rejected: Quit.

    Retry and Choose check off the GUI thread; both are disabled while a check runs, and a result
    that arrives after the dialog closed is ignored."""

    def __init__(
        self,
        code: str,
        ffmpeg_path: str = "",
        check: Callable[[str], str | None] = check_tools,
        parent: QWidget | None = None,
        guidance: FfmpegGuidance | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(_tr("ffmpeg is needed"))
        self.setModal(True)
        self.ffmpeg_path = ffmpeg_path
        self.code = code
        self.checking = False
        self._closed = False
        self._tool_check = ToolCheck(check, self)
        self._tool_check.done.connect(self._on_checked)
        self.message = QLabel(wordWrap=True)
        guidance = guidance or ffmpeg_guidance(detect_packaging())
        self.install = QLabel(_tr(guidance.intro), wordWrap=True)
        lines = QLabel("\n".join(guidance.commands))
        lines.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lines.setProperty("mono", "true")
        self.retry_button = QPushButton(_tr("Retry"))
        self.choose_button = QPushButton(_tr("Choose ffmpeg..."))
        self.quit_button = QPushButton(_tr("Quit"))
        self.retry_button.clicked.connect(lambda: self._try(self.ffmpeg_path))
        self.choose_button.clicked.connect(self._choose)
        self.choose_button.setVisible(guidance.can_choose_path)
        self.quit_button.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        for button in (self.retry_button, self.choose_button, self.quit_button):
            buttons.addWidget(button)
        column = QVBoxLayout(self)
        column.setContentsMargins(18, 15, 18, 16)
        column.setSpacing(10)
        for label in (self.message, self.install, lines):
            column.addWidget(label)
        column.addLayout(buttons)
        self._show(code)

    def _show(self, code: str) -> None:
        self.code = code
        self.message.setText(user_text(code))

    def _try(self, ffmpeg_path: str) -> None:
        if self.checking:
            return
        self._set_checking(True)
        self._tool_check.start(ffmpeg_path)

    def _on_checked(self, ffmpeg_path: str, code: str | None) -> None:
        if self._closed:
            return
        self._set_checking(False)
        if code is None:
            self.ffmpeg_path = ffmpeg_path
            self.accept()
        else:
            self._show(code)

    def _set_checking(self, checking: bool) -> None:
        self.checking = checking
        self.retry_button.setEnabled(not checking)
        self.choose_button.setEnabled(not checking)

    def done(self, result: int) -> None:
        self._closed = True
        super().done(result)

    def _choose(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, _tr("Choose ffmpeg"))
        if path:
            self._try(path)
