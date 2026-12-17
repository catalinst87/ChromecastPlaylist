"""The desktop side of browser extension pairing (``ui/extension_dialog.py``, FT2.3): the main
window opens the approval dialog when the extension asks, Allow / Don't allow reach the listener,
an ended request closes the dialog, Settings > Web stream follows, and a listener that cannot
start shows its banner."""

import asyncio
import dataclasses
import json
import socket
import threading
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import QApplication, QLabel

from chromecastplaylist.core import tempspace
from chromecastplaylist.core.extension_listener import ExtensionListener, PairRequest
from chromecastplaylist.core.service import CoreService
from chromecastplaylist.core.settings import Theme, UiStyle
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.extension_dialog import PairDialog, spaced_code
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.ui.theme import apply_theme, current_style, set_current_style
from helpers.ui import Core  # type: ignore[import-not-found]

ORIGIN = "chrome-extension://" + "c" * 32


class Client:
    """An extension stand-in: a WebSocket client on its own loop thread."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.session: aiohttp.ClientSession | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None

    def run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    async def _open(self) -> None:
        self.session = aiohttp.ClientSession()
        self.ws = await self.session.ws_connect(
            f"http://127.0.0.1:{self.port}/ws", headers={"Origin": ORIGIN}
        )

    def ask(self, browser: str = "Brave") -> str:
        """Send pair_request; the code."""
        self.run(self._open())
        assert self.ws is not None
        self.run(self.ws.send_str(json.dumps({"v": 1, "type": "pair_request", "browser": browser})))
        frame = self.receive()
        assert frame["type"] == "pair_code"
        return str(frame["code"])

    def receive(self) -> dict[str, Any]:
        assert self.ws is not None
        msg = self.run(self.ws.receive(timeout=5))
        assert msg.type is aiohttp.WSMsgType.TEXT, msg
        data: dict[str, Any] = json.loads(msg.data)
        return data

    def close(self) -> None:
        async def close() -> None:
            if self.ws is not None:
                await self.ws.close()
            if self.session is not None:
                await self.session.close()

        self.run(close())
        self.ws = self.session = None

    def stop(self) -> None:
        self.close()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


def _service(tmp_path: Path, port: int) -> CoreService:
    tempspace.configure(tmp_path / "temp")
    core = Core(tmp_path)
    deps = dataclasses.replace(core.service._deps, extension=lambda: ExtensionListener(port))
    return CoreService(deps, position_interval=0.0)


@pytest.fixture
def rig(qtbot: Any, tmp_path: Path) -> Iterator[tuple[MainWindow, Client]]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    service = _service(tmp_path, port)
    service.start()
    bridge = CoreBridge(service)
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
        pass
    win = MainWindow(bridge, QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat))
    qtbot.addWidget(win)
    win.show()
    client = Client(port)
    yield win, client
    client.stop()
    bridge.close()
    service.shutdown()


def test_allow_pairs_the_browser_and_says_so(qtbot: Any, rig: tuple[MainWindow, Client]) -> None:
    win, client = rig
    code = client.ask("Brave")
    qtbot.waitUntil(lambda: win.pair_dialog is not None and win.pair_dialog.isVisible())
    dialog = win.pair_dialog
    assert dialog is not None
    assert dialog.code_label.text() == spaced_code(code)
    assert dialog.title_label.text() == "Allow Brave to send videos?"
    assert dialog.allow_button.isDefault() and not dialog.deny_button.isDefault()
    assert dialog.windowTitle() == "Connect a browser"
    dialog.allow_button.click()
    result = client.receive()
    assert result["type"] == "pair_result" and result["token"]
    qtbot.waitUntil(lambda: win.toast.isVisible())
    assert win.toast.label.text() == "Brave connected."
    assert win.pair_dialog is None
    qtbot.waitUntil(lambda: win.settings_view.extension_status.text() == "Connected · Brave")
    # Disconnect from Settings revokes it
    win.settings_view.dialogs.disconnect_browser = lambda _b: True  # type: ignore[method-assign]
    win.settings_view.extension_disconnect.click()
    frame = client.receive()
    assert frame["code"] == "webstream_not_connected"
    qtbot.waitUntil(lambda: win.settings_view.extension_status.text() == "Not connected")


def test_dont_allow_refuses(qtbot: Any, rig: tuple[MainWindow, Client]) -> None:
    win, client = rig
    client.ask("Chrome")
    qtbot.waitUntil(lambda: win.pair_dialog is not None and win.pair_dialog.isVisible())
    assert win.pair_dialog is not None
    win.pair_dialog.deny_button.click()
    assert client.receive()["code"] == "webstream_pair_denied"
    assert win.pair_dialog is None
    assert not win.toast.isVisible()
    assert win.settings_view.extension_status.text() == "Not connected"


def test_a_request_that_ends_closes_the_dialog_without_an_answer(
    qtbot: Any, rig: tuple[MainWindow, Client]
) -> None:
    win, client = rig
    client.ask("Edge")
    qtbot.waitUntil(lambda: win.pair_dialog is not None and win.pair_dialog.isVisible())
    dialog = win.pair_dialog
    client.close()  # Cancel in the panel, or the panel's worker went away
    qtbot.waitUntil(lambda: win.pair_dialog is None)
    state = win.bridge.extension_state()
    assert state is not None and state.browser is None and state.request is None
    # a new request opens a new dialog
    client.ask("Edge")
    qtbot.waitUntil(lambda: win.pair_dialog is not None and win.pair_dialog is not dialog)


def test_the_dialog_names_the_browser_it_replaces(qtbot: Any) -> None:
    request = PairRequest("Chrome", "K7P4QZ", replaces="Brave")
    dialog = PairDialog(request)
    qtbot.addWidget(dialog)
    assert dialog.title_label.text() == (
        "Allow Chrome to send videos? Brave is connected now and will be disconnected."
    )
    assert dialog.code_label.text() == "K7P 4QZ"
    assert dialog.code_label.accessibleName() == "Code K 7 P 4 Q Z"
    same = PairDialog(PairRequest("Brave", "K7P4QZ", replaces="Brave"))
    qtbot.addWidget(same)
    assert same.title_label.text() == "Allow Brave to send videos?"


def test_a_listener_that_cannot_start_shows_its_banner(qtbot: Any, tmp_path: Path) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        service = _service(tmp_path, taken.getsockname()[1])
        service.start()
        try:
            bridge = CoreBridge(service)
            with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
                pass
            win = MainWindow(
                bridge, QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
            )
            qtbot.addWidget(win)
            assert win.banner.code == "webstream_listen_failed"
            assert win.settings_view.extension_status.text() == "Browser connection unavailable"
            bridge.close()
        finally:
            service.shutdown()


def test_without_a_listener_there_is_no_banner(qtbot: Any, tmp_path: Path) -> None:
    core = Core(tmp_path)
    core.service.start()
    try:
        bridge = CoreBridge(core.service)
        with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
            pass
        win = MainWindow(bridge, QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat))
        qtbot.addWidget(win)
        assert win.banner.code is None
        bridge.close()
    finally:
        core.service.shutdown()


def test_escape_in_the_dialog_does_not_allow(qtbot: Any, rig: tuple[MainWindow, Client]) -> None:
    win, client = rig
    client.ask("Chrome")
    qtbot.waitUntil(lambda: win.pair_dialog is not None and win.pair_dialog.isVisible())
    assert win.pair_dialog is not None
    qtbot.keyClick(win.pair_dialog, Qt.Key.Key_Escape)
    assert client.receive()["code"] == "webstream_pair_denied"
    assert win.pair_dialog is None
    state = win.bridge.extension_state()
    assert state is not None and state.browser is None


@pytest.mark.parametrize("style", [UiStyle.DEFAULT, UiStyle.GLASS])
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("point_size", [0, 16])  # 0: the default font; 16: a larger system font
def test_the_code_shows_its_full_height_in_every_theme(
    qtbot: Any, style: UiStyle, theme: Theme, point_size: int
) -> None:
    """BF7.1.1: the word-wrapped labels report a minimum height measured at a wider width, so the
    dialog's minimum was below what it needs and a window manager could squeeze the padded code
    label to a thin band. The dialog now keeps the height it needs at its fixed width."""
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    prev_sheet, prev_palette, prev_font = app.styleSheet(), app.palette(), app.font()
    prev_style = current_style()
    try:
        if point_size:
            font = QFont(app.font())
            font.setPointSize(point_size)
            app.setFont(font)
        apply_theme(app, theme, style)
        dialog = PairDialog(PairRequest("Chrome", "K7P4QZ", replaces="Brave"))
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.waitExposed(dialog)
        dialog.resize(dialog.width(), 120)  # a window manager offering less room
        qtbot.wait(10)
        label = dialog.code_label
        assert label.contentsRect().height() >= QFontMetrics(label.font()).height()
        for child in dialog.findChildren(QLabel):
            if child.text():
                assert child.height() >= child.minimumSizeHint().height()
    finally:
        app.setStyleSheet(prev_sheet)
        app.setPalette(prev_palette)
        app.setFont(prev_font)
        set_current_style(prev_style)
