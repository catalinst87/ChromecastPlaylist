"""One app per user: a lock file decides, a local socket asks the running app to show itself.

The lock (``QLockFile``) is race-free and goes stale when its process died, so a crash never
blocks the next start. The socket only carries "a second launch happened"; no data is read.
"""

import hashlib
import logging
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

log = logging.getLogger(__name__)

CONNECT_MS = 1000


class SingleInstance(QObject):
    activated = Signal()  # another launch asked this instance to show its window

    def __init__(self, folder: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = QLockFile(str(folder / "instance.lock"))
        self._lock.setStaleLockTime(0)  # stale only when the holder's process is gone
        digest = hashlib.sha256(str(folder.resolve()).encode()).hexdigest()[:16]
        self.name = f"chromecastplaylist-{digest}"  # no user name or path in /tmp
        self._server: QLocalServer | None = None

    def acquire(self) -> bool:
        """True: this is the only instance. False: another one runs (it was asked to show)."""
        if not self._lock.tryLock(0):
            self._notify()
            return False
        QLocalServer.removeServer(self.name)  # a socket left by a crashed instance
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        server.newConnection.connect(self._on_connection)
        if not server.listen(self.name):
            log.warning("single-instance socket not available; a second launch cannot raise us")
        self._server = server
        return True

    def release(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        self._lock.unlock()

    def _notify(self) -> None:
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        if socket.waitForConnected(CONNECT_MS):
            socket.disconnectFromServer()
        else:
            log.warning("another instance holds the lock but did not answer")

    def _on_connection(self) -> None:
        server = self._server
        if server is None:
            return
        while (connection := server.nextPendingConnection()) is not None:
            connection.close()
            connection.deleteLater()
        self.activated.emit()
