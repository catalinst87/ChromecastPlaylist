"""The unpacked browser extension (``extension/``, FT2.3) in Chromium against a real listener
(``core/extension_listener.py``): the panel's states, pairing by approval, Don't allow, Cancel,
the on/off switch, revoke from the app, Disconnect from the panel, and reconnecting with the
stored token after the app restarts.

Chromium runs with Playwright's persistent context (extensions need one). The extension is copied
to a temp folder with ``config.js`` pointing at the test listener's port.
"""

import asyncio
import shutil
import socket
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import BrowserContext, Page, Playwright, expect, sync_playwright

from chromecastplaylist.core.errors import USER_TEXT
from chromecastplaylist.core.extension_listener import ExtensionListener, Pairing, token_hash

pytestmark = pytest.mark.web

EXTENSION = Path(__file__).resolve().parent.parent / "extension"


class Listener:
    """The listener on its own loop thread, like the core runs it."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.pairings: list[Pairing | None] = []
        self.listener = ExtensionListener(port)
        self.start(None)

    def call(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    async def _save(self, pairing: Pairing | None) -> None:
        self.pairings.append(pairing)

    def start(self, pairing: Pairing | None) -> None:
        self.call(self.listener.start(pairing, self._save))

    def stop(self) -> None:
        self.call(self.listener.stop())

    @property
    def state(self) -> Any:
        return self.listener.state

    def close(self) -> None:
        self.stop()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _until(predicate: Any, seconds: float = 10.0) -> None:
    for _ in range(int(seconds * 20)):
        if predicate():
            return
        threading.Event().wait(0.05)
    raise AssertionError("condition not reached")


@pytest.fixture
def listener() -> Iterator[Listener]:
    lst = Listener(_free_port())
    yield lst
    lst.close()


@pytest.fixture(scope="module")
def playwright() -> Iterator[Playwright]:
    # Module scope: the driver starts before the autouse fixture moves XDG_CACHE_HOME, so it
    # still finds the installed browsers (like helpers/web_browser.py's module browser).
    with sync_playwright() as p:
        yield p


@pytest.fixture
def browser_context(
    playwright: Playwright, listener: Listener
) -> Iterator[tuple[BrowserContext, str]]:
    with tempfile.TemporaryDirectory() as tmp:
        ext = Path(tmp) / "extension"
        shutil.copytree(EXTENSION, ext)
        config = ext / "config.js"
        config.write_text(
            config.read_text(encoding="utf-8").replace("8766", str(listener.port)),
            encoding="utf-8",
        )
        ctx = playwright.chromium.launch_persistent_context(
            str(Path(tmp) / "profile"),
            channel="chromium",  # the new headless mode: extensions load
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
        )
        try:
            workers = ctx.service_workers
            worker = workers[0] if workers else ctx.wait_for_event("serviceworker")
            yield ctx, worker.url.split("/")[2]
        finally:
            ctx.close()


@pytest.fixture
def panel(browser_context: tuple[BrowserContext, str]) -> Iterator[Page]:
    ctx, extension_id = browser_context
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"chrome-extension://{extension_id}/popup.html")
    yield page
    assert errors == []


def _connect(panel: Page, listener: Listener) -> str:
    """Connect, check the code on both sides, Allow; the code."""
    panel.get_by_role("button", name="Connect").click()
    _until(lambda: listener.state.request is not None)
    code = listener.state.request.code
    expect(panel.locator("#code")).to_have_text(f"{code[:3]} {code[3:]}")
    expect(panel.locator("#status-text")).to_have_text("Waiting for the app")
    expect(panel.locator("#code")).to_have_attribute("aria-label", "Code " + " ".join(code))
    listener.call(listener.listener.answer(True))
    expect(panel.locator("#status-text")).to_have_text("Connected")
    expect(panel.locator("#body")).to_contain_text("Ready")
    return str(code)


def test_unpaired_panel_offers_connect_and_focuses_it(panel: Page) -> None:
    expect(panel.locator("#status-text")).to_have_text("Not connected")
    connect = panel.get_by_role("button", name="Connect")
    expect(connect).to_be_focused()
    expect(panel.locator("#body")).to_contain_text("Nothing leaves this computer.")
    expect(panel.locator("#more")).to_be_hidden()
    expect(panel.get_by_role("switch", name="Send to app on videos")).to_be_checked()


def test_pairing_by_approval_then_revoke(
    panel: Page, listener: Listener, browser_context: tuple[BrowserContext, str]
) -> None:
    _connect(panel, listener)
    _until(lambda: listener.state.online)
    assert listener.state.browser == "Chromium"
    stored = listener.pairings[-1]
    assert stored is not None and stored.origin == f"chrome-extension://{browser_context[1]}"
    expect(panel.locator("#more")).to_be_visible()
    # revoke from the app (Settings > Web stream > Disconnect)
    listener.call(listener.listener.disconnect())
    expect(panel.locator("#status-text")).to_have_text("Not connected")
    expect(panel.locator("#body")).to_contain_text(USER_TEXT["webstream_not_connected"])


def test_dont_allow_and_cancel(panel: Page, listener: Listener) -> None:
    panel.get_by_role("button", name="Connect").click()
    _until(lambda: listener.state.request is not None)
    listener.call(listener.listener.answer(False))
    expect(panel.locator("#body")).to_contain_text(USER_TEXT["webstream_pair_denied"])
    expect(panel.locator("#status-text")).to_have_text("Not connected")
    panel.get_by_role("button", name="Connect").click()
    _until(lambda: listener.state.request is not None)
    panel.get_by_role("button", name="Cancel").click()
    _until(lambda: listener.state.request is None)
    expect(panel.locator("#status-text")).to_have_text("Not connected")
    expect(panel.locator("#body")).not_to_contain_text(USER_TEXT["webstream_pair_denied"])
    assert listener.state.browser is None


def test_switch_off_and_on_reaches_the_app(panel: Page, listener: Listener) -> None:
    _connect(panel, listener)
    _until(lambda: listener.state.online and listener.state.enabled)
    panel.get_by_role("switch", name="Send to app on videos").uncheck()
    expect(panel.locator("#status-text")).to_have_text("Off")
    expect(panel.locator("#body")).to_contain_text("Send to app is off")
    _until(lambda: not listener.state.enabled)
    panel.get_by_role("button", name="Turn on").click()
    expect(panel.locator("#status-text")).to_have_text("Connected")
    _until(lambda: listener.state.enabled)


def test_app_restart_reconnects_with_the_stored_token(panel: Page, listener: Listener) -> None:
    _connect(panel, listener)
    pairing = listener.pairings[-1]
    listener.stop()
    expect(panel.locator("#status-text")).to_have_text("App not running")
    expect(panel.get_by_role("button", name="Try again")).to_be_visible()
    listener.start(pairing)
    panel.get_by_role("button", name="Try again").click()
    expect(panel.locator("#status-text")).to_have_text("Connected")
    _until(lambda: listener.state.online)


def test_disconnect_from_the_panel(panel: Page, listener: Listener) -> None:
    _connect(panel, listener)
    panel.locator("#more").click()
    item = panel.get_by_role("menuitem", name="Disconnect this browser...")
    expect(item).to_be_focused()
    panel.keyboard.press("Escape")
    expect(item).to_be_hidden()
    expect(panel.locator("#more")).to_be_focused()
    panel.locator("#more").click()
    item.click()
    expect(panel.locator("#body")).to_contain_text("Disconnect this browser?")
    panel.get_by_role("button", name="Disconnect", exact=True).click()
    _until(lambda: listener.state.browser is None)
    expect(panel.locator("#status-text")).to_have_text("Not connected")
    expect(panel.locator("#body")).not_to_contain_text(USER_TEXT["webstream_not_connected"])


def _stored_token(ctx: BrowserContext) -> Any:
    """The token in the extension's ``chrome.storage.local`` (None: none)."""
    worker = ctx.service_workers[0]
    return worker.evaluate("chrome.storage.local.get('token').then((r) => r.token ?? null)")


def test_the_stored_token_is_the_paired_one_and_a_revoke_drops_it(
    panel: Page, listener: Listener, browser_context: tuple[BrowserContext, str]
) -> None:
    ctx, _extension_id = browser_context
    _connect(panel, listener)
    _until(lambda: _stored_token(ctx) is not None)
    stored = listener.pairings[-1]
    assert stored is not None and token_hash(_stored_token(ctx)) == stored.token_sha256
    listener.call(listener.listener.disconnect())  # Settings > Web stream > Disconnect
    _until(lambda: _stored_token(ctx) is None)
    expect(panel.locator("#status-text")).to_have_text("Not connected")
