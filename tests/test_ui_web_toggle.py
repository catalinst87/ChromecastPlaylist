# ruff: noqa: F401, F811
"""Desktop Tools menu and tray Web interface toggle, first-enable notice, QR code (M7.16)."""

import logging
import re
import socket
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import segno
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QSystemTrayIcon

from chromecastplaylist.core import tempspace
from chromecastplaylist.core.commands import Command, UpdateSettings
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.core.subtitles import SubtitleCache
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.main_window import WEB_NOTICE_KEY, MainWindow
from chromecastplaylist.ui.web_dialog import QR_PX, WebDialog, qr_pixmap
from chromecastplaylist.web.server import WebListener
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.ui import (  # type: ignore[import-not-found]  # type: ignore[import-not-found]
    answer,
    bridge,
    clock,
    free_port,
    make_window,
    notice,
    sent,
    turn_on,
    ui_settings,
    window,
)
from helpers.ui import (
    web_core as core,
)

pytestmark = pytest.mark.gui


# ----------------------------------------------------------------------
# M7.16.1, M7.16.2, M7.16.4: the Tools menu and tray Web interface toggle, the first-enable
# notice and the web interface dialog (URL, PIN, New PIN, QR code, Turn off). Real CoreService
# with FakeDiscovery/FakeCastAdapter and the real web listener on loopback (in-memory settings).


# ---- M7.16.4 first-enable notice --------------------------------------------------------------


def test_first_enable_asks_cancel_sends_nothing_and_unchecks(
    window: MainWindow, sent: list[Command], ui_settings: QSettings
) -> None:
    assert not window.web_action.isChecked() and not window.web_dialog_action.isEnabled()
    window.web_action.trigger()
    box = notice(window)
    port = window.bridge.snapshot.settings.web_port
    assert f"listens on port {port}" in box.text() and "firewall" in box.text()
    assert "anyone on your network who knows the PIN" in box.text()
    answer(box, "Cancel")
    assert sent == [] and window.web_notice is None
    assert not window.web_action.isChecked()
    assert not ui_settings.value(WEB_NOTICE_KEY, False, type=bool)
    window.web_action.trigger()  # asked again: Cancel stores nothing
    answer(notice(window), "Cancel")
    assert sent == []


def test_turn_on_once_then_never_asks_again(
    qtbot: Any, window: MainWindow, sent: list[Command], ui_settings: QSettings
) -> None:
    turn_on(qtbot, window)
    assert sent == [UpdateSettings(web_interface_enabled=True)]
    assert ui_settings.value(WEB_NOTICE_KEY, False, type=bool)
    assert window.web_action.isChecked() and window.web_dialog_action.isEnabled()
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        window.web_action.trigger()  # off: no confirmation
    assert window.web_notice is None and not window.web_dialog_action.isEnabled()
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        window.web_action.trigger()  # on again: no notice
    assert window.web_notice is None
    assert sent[1:] == [
        UpdateSettings(web_interface_enabled=False),
        UpdateSettings(web_interface_enabled=True),
    ]


def test_settings_checkbox_and_tray_go_through_the_notice(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, make_window: Any
) -> None:
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    window: MainWindow = make_window()
    got: list[Command] = []
    monkeypatch.setattr(window.bridge, "dispatch", lambda c: got.append(c) or True)
    window.settings_view.web_enabled.click()
    answer(notice(window), "Cancel")
    assert got == [] and not window.settings_view.web_enabled.isChecked()
    assert window.tray is not None
    window.tray.web_action.trigger()
    box = notice(window)
    window.web_action.trigger()  # a second toggle while it asks: no second box
    assert window.web_notice is box
    answer(box, "Cancel")
    assert got == [] and not window.tray.web_action.isChecked()


# ---- M7.16.1 / M7.16.2 dialog -----------------------------------------------------------------


def test_dialog_shows_url_pin_and_qr_of_the_running_listener(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    turn_on(qtbot, window)
    window.web_dialog_action.trigger()
    dialog = window.web_dialog
    assert dialog is not None and dialog.isVisible() and dialog.width() == 360
    port = window.bridge.snapshot.settings.web_port
    assert core.service.web_address() == ("127.0.0.1", port)
    assert dialog.url_label.text() == f"http://127.0.0.1:{port}/"
    assert re.fullmatch(r"\d{6}", dialog.pin_label.text())
    assert dialog.pin_label.text() == core.service.web_pin()
    assert dialog.qr.isVisible() and not dialog.qr.pixmap().isNull()
    assert not dialog.status.isVisible()
    dialog.copy_url.click()
    assert QGuiApplication.clipboard().text() == dialog.url
    dialog.copy_pin.click()
    assert QGuiApplication.clipboard().text() == core.service.web_pin()


def test_new_pin_shows_the_core_pin_and_turn_off_closes(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    turn_on(qtbot, window)
    window.open_web_dialog()
    dialog = window.web_dialog
    assert dialog is not None
    old = dialog.pin_label.text()
    dialog.new_pin.click()  # no event shows a PIN change: dispatch_then renders it
    qtbot.waitUntil(lambda: core.service.web_pin() != old, timeout=5000)  # 1e-6: same PIN
    qtbot.waitUntil(lambda: dialog.pin_label.text() == core.service.web_pin(), timeout=5000)
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        dialog.turn_off.click()
    assert not dialog.isVisible() and not window.web_action.isChecked()
    assert core.service.web_address() is None


def test_turning_off_elsewhere_hides_the_dialog(qtbot: Any, window: MainWindow) -> None:
    turn_on(qtbot, window)
    window.open_web_dialog()
    assert window.web_dialog is not None
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        window.web_action.trigger()
    assert not window.web_dialog.isVisible()


def test_dialog_without_a_listener_says_it_cannot_start(qtbot: Any) -> None:
    dialog = WebDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.show_access(None, "123456")
    assert dialog.status.isVisible() and "cannot start" in dialog.status.text()
    assert not dialog.qr.isVisible() and not dialog.copy_url.isVisible()
    assert dialog.pin_label.text() == "123456" and dialog.copy_pin.isEnabled()
    dialog.show_access("http://192.0.2.5:8765/", "")
    assert dialog.qr.isVisible() and not dialog.status.isVisible()
    assert not dialog.copy_pin.isEnabled()
    assert dialog.qr.accessibleName() == "QR code of http://192.0.2.5:8765/"
    got: list[Command] = []
    dialog.commandRequested.connect(got.append)
    dialog.new_pin.click()
    dialog.turn_off.click()
    assert isinstance(got[0], UpdateSettings) and re.fullmatch(r"\d{6}", got[0].web_pin or "")
    assert got[1] == UpdateSettings(web_interface_enabled=False)
    assert not dialog.isVisible()


@pytest.mark.parametrize("url", ["http://192.0.2.5:8765/", "http://[2001:db8::1]:65535/" * 4])
def test_qr_fits_and_keeps_a_white_quiet_zone(qtbot: Any, url: str) -> None:
    pixmap = qr_pixmap(url)
    assert pixmap.width() == pixmap.height() <= QR_PX
    image = pixmap.toImage()
    assert image.pixelColor(0, 0).name() == "#ffffff"
    assert image.pixelColor(pixmap.width() - 1, pixmap.height() - 1).name() == "#ffffff"
    dark = {
        image.pixelColor(x, y).name()
        for x in range(0, pixmap.width(), 2)
        for y in range(0, pixmap.height(), 2)
    }
    assert dark == {"#000000", "#ffffff"}  # two colours, no smoothing


# ----------------------------------------------------------------------
# Tester additions for M7.16: notice dismissal, one box for all three toggles, QR matrix,
# port-in-use state in the dialog, rapid New PIN.


@pytest.mark.parametrize("how", ["escape", "close"])
def test_esc_or_close_counts_as_cancel(
    qtbot: Any, window: MainWindow, sent: list[Command], how: str
) -> None:
    window.web_action.trigger()
    box = notice(window)
    if how == "escape":
        QTest.keyClick(box, Qt.Key.Key_Escape)
    else:
        box.close()
    assert window.web_notice is None
    assert sent == [] and not window.web_action.isChecked()


def test_all_three_toggles_one_box_no_leak(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, make_window: Any
) -> None:
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    window: MainWindow = make_window()
    got: list[Command] = []
    monkeypatch.setattr(window.bridge, "dispatch", lambda c: got.append(c) or True)
    assert window.tray is not None
    window.settings_view.web_enabled.click()
    box = notice(window)
    window.tray.web_action.trigger()
    window.web_action.trigger()
    window.settings_view.web_enabled.click()
    assert window.web_notice is box and got == []
    answer(box, "Cancel")
    assert got == []
    assert not window.web_action.isChecked()
    assert not window.tray.web_action.isChecked()
    assert not window.settings_view.web_enabled.isChecked()


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8765/",
        "http://[::1]:8765/",
        "http://[fe80::1%25eth0]:8765/",
        "http://192.0.2.5:65535/",
    ],
)
def test_qr_modules_equal_segno_matrix_of_the_url(qtbot: Any, url: str) -> None:
    """No decoder is installed: sample the pixmap at each module centre and compare."""
    image = qr_pixmap(url).toImage()
    code = segno.make(url, error="m")
    matrix = [list(row) for row in code.matrix]
    n = len(matrix)
    total = code.symbol_size(scale=1, border=4)[0]
    scale = image.width() // total
    assert scale >= 1
    offset = (image.width() - total * scale) // 2  # centred or top-left: probe both
    for off in {0, offset}:
        ok = True
        for r in range(n):
            for c in range(n):
                px = QColor(
                    image.pixel(
                        (c + 4) * scale + scale // 2 + off, (r + 4) * scale + scale // 2 + off
                    )
                )
                if (px.red() < 128) != bool(matrix[r][c]):
                    ok = False
        if ok:
            return
    pytest.fail("QR pixels do not match the segno matrix")


def test_port_in_use_rolls_back_then_fixed_in_the_open_dialog(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    turn_on(qtbot, window)
    window.open_web_dialog()
    dialog = window.web_dialog
    assert dialog is not None and dialog.qr.isVisible()
    good = window.bridge.snapshot.settings.web_port
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        taken = held.getsockname()[1]
        errors: list[str] = []
        window.bridge.errorOccurred.connect(lambda c, _i, _s: errors.append(c))
        window.bridge.dispatch(UpdateSettings(web_port=taken))
        qtbot.waitUntil(lambda: bool(errors), timeout=5000)
        # the core rolls back: it still listens on the old port, the dialog stays truthful
        assert core.service.web_address() == ("127.0.0.1", good)
        assert dialog.url_label.text() == f"http://127.0.0.1:{good}/" and dialog.qr.isVisible()
    fixed = free_port()
    window.bridge.dispatch(UpdateSettings(web_port=fixed))
    qtbot.waitUntil(lambda: dialog.url_label.text() == f"http://127.0.0.1:{fixed}/", timeout=5000)
    assert dialog.qr.isVisible() and not dialog.status.isVisible()


def test_rapid_new_pin_ends_on_core_pin(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    turn_on(qtbot, window)
    window.open_web_dialog()
    dialog = window.web_dialog
    assert dialog is not None
    for _ in range(8):
        dialog.new_pin.click()
    window.bridge.dispatch(UpdateSettings())  # barrier: runs after the PIN commands
    qtbot.waitUntil(lambda: dialog.pin_label.text() == core.service.web_pin(), timeout=5000)
    core.service.flush()
    qtbot.waitUntil(lambda: dialog.pin_label.text() == core.service.web_pin(), timeout=5000)


# ----------------------------------------------------------------------
# M11.22: the Settings > Network access card (shared WebAccessWidget) and the header indicator,
# on the real core with its loopback listener.


def _network(qtbot: Any, window: MainWindow) -> Any:
    from chromecastplaylist.ui.sidebar import View

    window.sidebar.select(View.SETTINGS)  # not Ctrl+,: the web dialog may have the focus
    view = window.settings_view
    view.tabs.setCurrentIndex(2)  # Network
    return view


def test_settings_card_shows_the_same_access_as_the_core(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    view = _network(qtbot, window)
    assert view.web_card.isHidden()
    turn_on(qtbot, window)
    qtbot.waitUntil(view.web_card.isVisible)
    url, pin = window.bridge.web_access()
    access = view.access
    assert url is not None and access.url_label.text() == url and access.pin_label.text() == pin
    assert access.qr.accessibleName() == f"QR code of {url}" and access.qr.isVisible()
    assert not access.status.isVisible()
    access.copy_url.click()
    assert QGuiApplication.clipboard().text() == url
    access.copy_pin.click()
    assert QGuiApplication.clipboard().text() == core.service.web_pin()
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        view.web_enabled.click()  # the switch turns it off: no Turn off button in Settings
    assert view.web_card.isHidden() and core.service.web_address() is None


def test_settings_new_pin_and_change_pin_update_card_and_dialog(
    qtbot: Any, window: MainWindow, core: SimpleNamespace, sent: list[Command]
) -> None:
    turn_on(qtbot, window)
    view = _network(qtbot, window)
    window.open_web_dialog()
    dialog = window.web_dialog
    assert dialog is not None
    old = view.access.pin_label.text()
    view.access.new_pin.click()
    assert isinstance(sent[-1], UpdateSettings) and re.fullmatch(r"\d{6}", sent[-1].web_pin or "")
    qtbot.waitUntil(lambda: core.service.web_pin() != old, timeout=5000)
    for label in (view.access.pin_label, dialog.pin_label):
        qtbot.waitUntil(lambda lb=label: lb.text() == core.service.web_pin(), timeout=5000)
    view.dialogs.pin = lambda: "4321"  # type: ignore[method-assign]
    view.pin_button.click()  # Change PIN...: no event shows it either
    for label in (view.access.pin_label, dialog.pin_label):
        qtbot.waitUntil(lambda lb=label: lb.text() == "4321", timeout=5000)


def test_settings_card_follows_a_port_change(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    turn_on(qtbot, window)
    view = _network(qtbot, window)
    qtbot.waitUntil(view.web_card.isVisible)
    fixed = free_port()
    view.web_port.setValue(fixed)  # sends web_port at once (keyboard tracking is off)
    url = f"http://127.0.0.1:{fixed}/"
    qtbot.waitUntil(lambda: view.access.url_label.text() == url, timeout=5000)
    assert view.access.qr.accessibleName() == f"QR code of {url}"


def test_indicator_absent_off_on_when_listening_and_opens_the_dialog(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    button = window.web_indicator
    assert button.isHidden()
    turn_on(qtbot, window)
    assert button.isVisible() and button.property("webstate") == "on"
    assert button.property("ccIconName") == "globe"
    assert button.property("ccIconRole") == "accent-text"
    assert button.toolTip() == "Web interface is on. Click to show the address, PIN and QR code."
    assert button.accessibleName() == "Web interface is on. Show address, PIN and QR code"
    url, pin = window.bridge.web_access()
    for text in (button.toolTip(), button.accessibleName()):
        assert pin not in text and str(url) not in text and "127.0.0.1" not in text
    header = button.parentWidget().layout()
    assert header.indexOf(button) + 1 == header.indexOf(window.search_button)
    assert button.width() == button.height() == window.search_button.width()
    button.click()
    assert window.web_dialog is not None and window.web_dialog.isVisible()
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        window.web_action.trigger()
    assert button.isHidden()


def test_indicator_tab_order_after_the_pill(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    turn_on(qtbot, window)
    window.activateWindow()
    window.pill.setFocus()
    qtbot.waitUntil(window.pill.hasFocus)
    qtbot.keyClick(window.pill, Qt.Key.Key_Tab)
    assert window.focusWidget() is window.web_indicator  # then Search (disabled), Add
    qtbot.keyClick(window.web_indicator, Qt.Key.Key_Tab)
    assert window.focusWidget() is window.add_button


@pytest.fixture
def failed(qtbot: Any, tmp_path: Path, ui_settings: Any, clock: Any) -> Iterator[SimpleNamespace]:
    """A core started with the interface on and its port taken: it runs, the listener does not."""
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        listener = WebListener()
        deps = CoreDeps(
            discovery=FakeDiscovery,
            adapter=FakeCastAdapter,
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
            web=lambda: listener,
        )
        tempspace.configure(tmp_path / "temp")
        settings = Settings(
            web_interface_enabled=True, web_bind="127.0.0.1", web_port=held.getsockname()[1]
        )
        service = CoreService(deps, settings=settings, position_interval=0.0)
        listener.core = service
        service.start()
        b = CoreBridge(service)
        with qtbot.waitSignal(b.snapshotReplaced, timeout=5000):
            pass
        win = MainWindow(b, ui_settings, clock=clock)
        qtbot.addWidget(win)
        win.show()
        qtbot.waitExposed(win)
        try:
            yield SimpleNamespace(service=service, window=win)
        finally:
            b.close()
            service.shutdown()


def test_failed_listener_indicator_and_card(qtbot: Any, failed: SimpleNamespace) -> None:
    window: MainWindow = failed.window
    assert failed.service.web_address() is None
    button = window.web_indicator
    assert button.isVisible() and button.property("webstate") == "failed"
    assert button.property("ccIconName") == "globe-alert"
    assert button.property("ccIconRole") == "warn"

    assert button.toolTip() == (
        f"{user_text('web_listen_failed')} Click to open the network settings."
    )
    assert button.accessibleName() == "Web interface cannot start. Open network settings"
    pin = failed.service.web_pin()
    assert pin and pin not in button.toolTip() + button.accessibleName()
    button.click()
    view = window.settings_view
    assert window.stack.currentWidget() is view and view.tabs.currentIndex() == 2
    qtbot.waitUntil(view.web_port.hasFocus)
    qtbot.waitUntil(view.web_card.isVisible)
    access = view.access
    assert access.status.isVisible() and access.status.text() == user_text("web_listen_failed")
    for hidden in (access.url_title, access.url_label, access.copy_url, access.qr):
        assert not hidden.isVisible()
    assert access.pin_label.text() == pin and access.new_pin.isVisible()


def test_pin_never_in_the_log(
    qtbot: Any, window: MainWindow, core: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    turn_on(qtbot, window)
    view = _network(qtbot, window)
    qtbot.waitUntil(view.web_card.isVisible)
    view.access.new_pin.click()
    window.bridge.dispatch(UpdateSettings())  # barrier
    qtbot.waitUntil(lambda: view.access.pin_label.text() == core.service.web_pin(), timeout=5000)
    window.web_indicator.click()
    core.service.flush()
    pins = {view.access.pin_label.text(), core.service.web_pin()}
    assert all(p and p not in caplog.text for p in pins)


# ---- M11.22 tester: recovery, rejected changes, invalid PIN, logs, lookups -------------------


def test_failed_indicator_and_card_recover_after_a_good_port(
    qtbot: Any, failed: SimpleNamespace
) -> None:
    window: MainWindow = failed.window
    button = window.web_indicator
    assert button.property("webstate") == "failed"
    button.click()  # Settings > Network, Port focused
    view = window.settings_view
    qtbot.waitUntil(view.web_card.isVisible)
    fixed = free_port()
    view.web_port.setValue(fixed)
    url = f"http://127.0.0.1:{fixed}/"
    qtbot.waitUntil(lambda: view.access.url_label.text() == url, timeout=5000)
    qtbot.waitUntil(lambda: button.property("webstate") == "on", timeout=5000)
    assert (
        button.property("ccIconName") == "globe" and button.property("ccIconRole") == "accent-text"
    )
    assert button.toolTip().startswith("Web interface is on.")
    assert not view.access.status.isVisible() and view.access.qr.isVisible()
    assert view.access.qr.accessibleName() == f"QR code of {url}"


def test_rejected_port_keeps_the_old_address_in_card_and_dialog(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    turn_on(qtbot, window)
    view = _network(qtbot, window)
    qtbot.waitUntil(view.web_card.isVisible)
    window.open_web_dialog()
    dialog = window.web_dialog
    assert dialog is not None
    old = view.access.url_label.text()
    assert old and dialog.url_label.text() == old
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
            view.web_port.setValue(held.getsockname()[1])
        # a Settings change: the error goes under the Port field, not the banner (spec 5.11.2)
        qtbot.waitUntil(lambda: not view.errors["web_port"].isHidden(), timeout=5000)
        assert view.errors["web_port"].text() == user_text("web_port_in_use")
        assert window.banner.code != "web_port_in_use"
        core.service.flush()
        qtbot.wait(50)
        assert view.access.url_label.text() == old and dialog.url_label.text() == old
        assert window.web_indicator.property("webstate") == "on"
        assert core.service.web_address() is not None


def test_invalid_change_pin_keeps_the_pin_and_shows_the_error(
    qtbot: Any, window: MainWindow, core: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    turn_on(qtbot, window)
    view = _network(qtbot, window)
    qtbot.waitUntil(view.web_card.isVisible)
    window.open_web_dialog()
    dialog = window.web_dialog
    assert dialog is not None
    pin = core.service.web_pin()
    view.dialogs.pin = lambda: "12"  # type: ignore[method-assign]
    with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
        view.pin_button.click()
    qtbot.waitUntil(lambda: not view.errors["web_pin"].isHidden(), timeout=5000)
    core.service.flush()
    qtbot.wait(50)
    assert core.service.web_pin() == pin
    assert view.access.pin_label.text() == pin and dialog.pin_label.text() == pin
    assert pin not in caplog.text


def test_address_and_pins_never_in_the_log_at_any_level(
    qtbot: Any, window: MainWindow, core: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    turn_on(qtbot, window)
    view = _network(qtbot, window)
    qtbot.waitUntil(view.web_card.isVisible)
    window.web_indicator.click()  # the dialog
    dialog = window.web_dialog
    assert dialog is not None
    pins = {core.service.web_pin()}
    dialog.new_pin.click()  # the dialog's New PIN
    qtbot.waitUntil(lambda: core.service.web_pin() not in pins, timeout=5000)
    pins.add(core.service.web_pin())
    view.access.new_pin.click()  # the card's New PIN
    qtbot.waitUntil(lambda: core.service.web_pin() not in pins, timeout=5000)
    pins.add(core.service.web_pin())
    view.dialogs.pin = lambda: "975318"  # type: ignore[method-assign]
    view.pin_button.click()  # Change PIN...
    qtbot.waitUntil(lambda: view.access.pin_label.text() == "975318", timeout=5000)
    pins.add("975318")
    qtbot.waitUntil(lambda: dialog.pin_label.text() == "975318", timeout=5000)
    url = view.access.url_label.text()
    assert url
    core.service.flush()
    for text in (*pins, url, url.removeprefix("http://").rstrip("/")):
        assert text not in caplog.text, text


def test_no_lookup_on_events_while_another_view_is_shown(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    from chromecastplaylist.ui.sidebar import View

    turn_on(qtbot, window)
    view = _network(qtbot, window)
    qtbot.waitUntil(view.web_card.isVisible)
    calls: list[int] = []
    real = view.web_access
    assert real is not None

    def counting() -> tuple[str | None, str]:
        calls.append(1)
        return real()

    view.web_access = counting
    window.sidebar.select(View.LIBRARY)
    calls.clear()
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        view.web_port.setValue(free_port())  # a settings event
    view.dialogs.pin = lambda: "12"  # type: ignore[method-assign]
    with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
        window.carry_out(UpdateSettings(web_pin="12"))  # an error event and a dispatch_then
    core.service.flush()
    qtbot.wait(50)
    assert calls == []
    window.sidebar.select(View.SETTINGS)
    qtbot.waitUntil(lambda: bool(calls), timeout=2000)
    assert view.access.url_label.text() == window.bridge.web_access()[0]


@pytest.mark.parametrize("width", [800, 1100])
def test_failed_card_is_not_clipped(qtbot: Any, failed: SimpleNamespace, width: int) -> None:
    window: MainWindow = failed.window
    window.resize(width, 600)
    window.web_indicator.click()  # Settings > Network
    view = window.settings_view
    qtbot.waitUntil(view.web_card.isVisible)
    qtbot.wait(100)
    card, access = view.web_card, view.access
    assert access.status.isVisible()
    status = access.status
    assert status.height() >= status.heightForWidth(status.width()), "failed line cut"
    for part in (access.status, access.pin_label, access.copy_pin, access.new_pin):
        bottom = part.mapTo(card, part.rect().bottomLeft()).y()
        assert bottom < card.height() - 1, part


def test_stacked_card_follows_failed_to_listening(qtbot: Any, failed: SimpleNamespace) -> None:
    """D1 regression: in the stacked layout the card height follows its content (failed line,
    then the QR) and never cuts it."""
    window: MainWindow = failed.window
    window.resize(800, 600)
    window.web_indicator.click()  # Settings > Network
    view = window.settings_view
    qtbot.waitUntil(view.web_card.isVisible)
    assert not view.web_row.is_wide(view.web_row.width())  # stacked
    card, access = view.web_card, view.access

    def inside(*parts: Any) -> bool:
        return all(p.mapTo(card, p.rect().bottomLeft()).y() < card.height() - 1 for p in parts)

    qtbot.waitUntil(lambda: inside(access.status, access.new_pin), timeout=2000)
    failed_height = card.height()
    view.web_port.setValue(free_port())
    qtbot.waitUntil(lambda: access.qr.isVisible() and not access.status.isVisible(), timeout=5000)
    qtbot.waitUntil(lambda: inside(access.qr, access.new_pin), timeout=2000)
    assert card.height() > failed_height  # the QR made it grow
    assert card.height() == card.sizeHint().height()


def _card_cut(view: Any) -> list[str]:
    """Names of the card parts cut by the card's bottom edge, plus a failed line shorter than
    its wrapped height."""
    card, access = view.web_card, view.access
    cut = [
        name
        for name in ("status", "pin_label", "copy_pin", "new_pin", "qr")
        if getattr(access, name).isVisible()
        and getattr(access, name).mapTo(card, getattr(access, name).rect().bottomLeft()).y()
        >= card.height() - 1
    ]
    status = access.status
    if status.isVisible() and status.height() < status.heightForWidth(status.width()):
        cut.append("wrap")
    return cut


def test_failed_card_survives_resizes_across_the_wrap(
    qtbot: Any, failed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1 break-it: resizing across the wrap while failed, and a failed text that wraps to many
    lines (a long translation), never cut the card; its height follows its size hint."""
    window: MainWindow = failed.window
    window.resize(1400, 600)
    window.web_indicator.click()  # Settings > Network
    view = window.settings_view
    qtbot.waitUntil(view.web_card.isVisible)
    long = " ".join(["Die Weboberflaeche kann nicht starten"] * 6)
    for text in (None, long):
        if text is not None:
            monkeypatch.setattr("chromecastplaylist.ui.web_dialog.user_text", lambda _c: long)
            view.access.show_access(None, window.bridge.web_access()[1])
        for width in (1400, 851, 850, 849, 848, 820, 800, 849, 1100, 800):
            window.resize(width, 600)
            qtbot.wait(40)
            assert _card_cut(view) == [], (width, text is not None)
            assert view.web_card.height() == view.web_card.sizeHint().height(), width
    assert view.access.status.height() > 3 * view.access.status.fontMetrics().height()


def test_space_on_the_switch_asks_first_and_turns_on(
    qtbot: Any, window: MainWindow, core: SimpleNamespace
) -> None:
    view = _network(qtbot, window)
    window.activateWindow()
    view.web_enabled.setFocus()
    qtbot.waitUntil(view.web_enabled.hasFocus)
    qtbot.keyClick(view.web_enabled, Qt.Key.Key_Space)
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        answer(notice(window), "Turn on")
    assert view.web_enabled.isChecked() and core.service.web_address() is not None
    qtbot.waitUntil(view.web_card.isVisible)
    assert window.web_indicator.property("webstate") == "on"


def test_failed_indicator_recolours_on_a_theme_change(
    qtbot: Any, qapp: Any, failed: SimpleNamespace
) -> None:
    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.icons import current_scheme
    from chromecastplaylist.ui.theme import apply_theme

    button = failed.window.web_indicator
    before = button.icon().pixmap(20, 20).toImage()
    start = current_scheme()
    try:
        apply_theme(qapp, Theme.LIGHT if start == "dark" else Theme.DARK)
        qtbot.waitUntil(lambda: button.icon().pixmap(20, 20).toImage() != before, timeout=2000)
        assert button.property("webstate") == "failed"
        assert button.property("ccIconName") == "globe-alert" and button.isVisible()
    finally:
        apply_theme(qapp, Theme.DARK if start == "dark" else Theme.LIGHT)
