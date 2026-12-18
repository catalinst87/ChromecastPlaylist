"""The unpacked browser extension (``extension/``, FT2.3 + FT2.4) in Chromium against a real
listener (``core/extension_listener.py``): pairing, the panel's states, the on-video button,
cross-origin iframe HLS/plain capture, T1 ad-master immunity, subtitles (skipping ``#xywh=``
thumbnails), L10 metadata, episode lists with history marks, posters, fullscreen, and DRM refusal.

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
from chromecastplaylist.core.packaging import install_extension, shipped_extension_dir
from chromecastplaylist.core.webstream import StreamKind
from helpers.webstream_fixtures import MEDIA_DIR, FixtureSite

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
    shortcut_item = panel.get_by_role("menuitem", name="Keyboard shortcut")
    disconnect_item = panel.get_by_role("menuitem", name="Disconnect this browser...")
    expect(shortcut_item).to_be_focused()
    panel.keyboard.press("ArrowDown")
    expect(panel.get_by_role("menuitem", name="Help")).to_be_focused()
    panel.keyboard.press("ArrowDown")
    expect(disconnect_item).to_be_focused()
    panel.keyboard.press("Escape")
    expect(disconnect_item).to_be_hidden()
    expect(panel.locator("#more")).to_be_focused()
    panel.locator("#more").click()
    disconnect_item.click()
    expect(panel.locator("#body")).to_contain_text("Disconnect this browser?")
    panel.get_by_role("button", name="Disconnect", exact=True).click()
    _until(lambda: listener.state.browser is None)
    expect(panel.locator("#status-text")).to_have_text("Not connected")
    expect(panel.locator("#body")).not_to_contain_text(USER_TEXT["webstream_not_connected"])


def test_help_opens_the_offline_help_page(
    panel: Page, listener: Listener, browser_context: tuple[BrowserContext, str]
) -> None:
    ctx, ext_id = browser_context
    _connect(panel, listener)
    panel.locator("#more").click()
    with ctx.expect_page() as opened:
        panel.get_by_role("menuitem", name="Help").click()
    help_page = opened.value
    help_page.wait_for_load_state()
    assert help_page.url == f"chrome-extension://{ext_id}/help.html"
    expect(help_page.get_by_role("heading", level=1)).to_have_text("ChromecastPlaylist extension")
    for text in ("Load unpacked", "The browser must stay open.", "DRM-protected", "Privacy"):
        expect(help_page.locator("main")).to_contain_text(text)
    help_page.close()


def test_the_installed_copy_in_the_data_dir_loads_unpacked_and_pairs(
    playwright: Playwright, listener: Listener, tmp_path: Path
) -> None:
    """FT2.9: the folder Settings > Web stream shows (``install_extension`` into the data dir)
    is a complete extension: Chromium loads it unpacked, it pairs, and Help opens."""
    shipped = shipped_extension_dir()
    assert shipped is not None
    ext = install_extension(target=tmp_path / "data" / "extension")
    assert ext == tmp_path / "data" / "extension"
    config = ext / "config.js"  # the test listener's port instead of 8766
    config.write_text(
        config.read_text(encoding="utf-8").replace("8766", str(listener.port)), encoding="utf-8"
    )
    ctx = playwright.chromium.launch_persistent_context(
        str(tmp_path / "profile"),
        channel="chromium",
        args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
    )
    try:
        workers = ctx.service_workers
        worker = workers[0] if workers else ctx.wait_for_event("serviceworker")
        ext_id = worker.url.split("/")[2]
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"chrome-extension://{ext_id}/popup.html")
        _connect(page, listener)
        _until(lambda: listener.state.online)
        stored = listener.pairings[-1]
        assert stored is not None and stored.origin == f"chrome-extension://{ext_id}"
        page.locator("#more").click()
        with ctx.expect_page() as opened:
            page.get_by_role("menuitem", name="Help").click()
        opened.value.wait_for_load_state()
        expect(opened.value.get_by_role("heading", level=1)).to_be_visible()
        assert errors == []
    finally:
        ctx.close()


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


# ---- FT2.4 capture, player button, DRM refusal, metadata, episodes, posters ----------------


@pytest.fixture(scope="module")
def fixture_site() -> Iterator[FixtureSite]:
    if not (MEDIA_DIR / "main" / "master.m3u8").is_file():
        pytest.skip("tests/media/webstream not built (scripts/make_fixtures.py --only webstream)")
    site = FixtureSite(MEDIA_DIR)
    yield site
    site.close()


def _tab_id_for_url(ctx: BrowserContext, needle: str) -> int:
    worker = ctx.service_workers[0]
    tid: int = worker.evaluate(
        """async (sub) => {
            const tabs = await chrome.tabs.query({});
            const hit = tabs.find((t) => (t.url || "").includes(sub));
            return hit ? hit.id : -1;
        }""",
        needle,
    )
    assert tid >= 0, f"no tab matching {needle!r}"
    return tid


def test_hls_cross_origin_iframe_capture_sends_full_stream_with_history_and_poster(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    # Visit episode 1 first so browser history records a real visit for it (and not episode 8).
    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/1?audio=dub")
    page.wait_for_load_state("domcontentloaded")
    page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/7?audio=dub")

    # Small preview video (160x90 < 200x112) never gets a button; ad decoy (240x135) may.
    player_frame = page.frame_locator("#player")
    btn = player_frame.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    expect(btn).to_have_attribute("data-cp-state", "B1")
    # Confirm preview decoy has no button: only one button in top frame (for the 240x135 ad).
    assert page.locator("cp-send-btn").count() <= 1

    # Click the player iframe's button -> sends the cross-origin iframe's HLS stream.
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    expect(btn).to_have_attribute("data-cp-state", "B3")
    expect(btn).to_have_attribute("data-cp-text", "Sent to the app")

    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.domain == "127.0.0.1"
    assert stream.page_url.endswith("/watch/starfall-academy/7?audio=dub")
    assert stream.kind is StreamKind.HLS
    assert stream.master_url.endswith("/media/main/master.m3u8")
    assert stream.headers.get("Referer", "").startswith(f"{fixture_site.player_origin}/")
    assert "User-Agent" in stream.headers
    assert [(v.width, v.height) for v in stream.variants] == [(640, 360), (320, 180)]
    assert [(a.name, a.language) for a in stream.audio_renditions] == [
        ("English", "en"),
        ("Japanese", "ja"),
    ]
    sub_urls = [s.url for s in stream.subtitles]
    assert any(u.endswith("/media/subs_en.vtt") for u in sub_urls)
    assert any(u.endswith("/media/subs_fr.vtt") for u in sub_urls)
    assert any(u.endswith("/media/subs_es.vtt") for u in sub_urls)
    assert not any("thumbs.vtt" in u for u in sub_urls)
    assert {s.label for s in stream.subtitles} >= {"English", "French", "Spanish"}
    # BF7.5: the native <track default> shows (mode "showing"), so English is the page's choice
    # even though French was fetched later; no audio rendition's playlist was played.
    assert [s.url.rsplit("/", 1)[-1] for s in stream.subtitles if s.active] == ["subs_en.vtt"]
    assert not any(a.active for a in stream.audio_renditions)
    assert stream.server_label == "HD-1"
    assert stream.metadata.title == "Starfall Academy"
    assert stream.metadata.season == 1
    assert stream.metadata.episode == 7
    assert stream.metadata.episode_title == "The Quiet Comet"
    assert stream.metadata.audio_label == "Dub"
    assert [(e.number, e.current, e.opened) for e in stream.episodes] == [
        (1, False, True),
        (7, True, True),
        (8, False, False),
    ]
    assert stream.poster is not None
    assert stream.poster.source == "jsonld"
    assert (stream.poster.width, stream.poster.height) == (200, 300)
    assert stream.favicon is not None
    assert (stream.favicon.width, stream.favicon.height) == (32, 32)

    # Toggle off removes all buttons; toggle back on restores the button.
    panel.get_by_role("switch", name="Send to app on videos").uncheck()
    expect(player_frame.locator("cp-send-btn")).to_have_count(0)
    panel.get_by_role("button", name="Turn on").click()
    expect(player_frame.locator("cp-send-btn")).to_have_count(1)


def test_same_frame_preroll_and_polled_ad_master_picks_main_stream_t1(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/preroll")
    player_frame = page.frame_locator("#player")
    expect(player_frame.locator("body[data-main-ready='1']")).to_be_attached(timeout=10000)
    # Let the ad-master polling run at least twice while main stream plays (T1 attack).
    page.wait_for_timeout(800)

    btn = player_frame.locator("cp-send-btn")
    expect(btn).to_be_visible()
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.master_url.endswith("/media/main/master.m3u8")


def test_plain_mp4_skips_thumbnail_track_rejects_opaque_ep_id_and_uses_og_poster(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/plain?ep=135296")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)

    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.kind is StreamKind.FILE
    assert stream.master_url.endswith("/media/plain.mp4")
    assert stream.headers.get("Referer", "").startswith(fixture_site.site_origin)
    assert [s.label for s in stream.subtitles] == ["English"]
    assert all("thumbs.vtt" not in s.url for s in stream.subtitles)
    assert stream.metadata.title == "Harbor Lights"
    assert stream.metadata.episode is None  # L10: ?ep=135296 is an opaque ID, never an episode
    assert stream.poster is not None
    assert stream.poster.source == "og"
    assert (stream.poster.width, stream.poster.height) == (320, 180)


def test_stream_marks_the_audio_rendition_and_subtitle_the_page_plays(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """BF7.5: network evidence names the page's choice: the non-default rendition whose segments
    the player fetched, and the caption file it fetched (no native track shows)."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/page-choice")
    expect(page.locator("body[data-fetched='1']")).to_be_attached(timeout=10000)
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)

    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.master_url.endswith("/media/main/master.m3u8")
    assert [(a.name, a.default, a.active) for a in stream.audio_renditions] == [
        ("English", True, False),
        ("Japanese", False, True),
    ]
    assert [s.url.rsplit("/", 1)[-1] for s in stream.subtitles if s.active] == ["subs_fr.vtt"]
    assert any(s.url.endswith("/media/subs_es.vtt") and not s.active for s in stream.subtitles)


def test_portrait_img_near_title_is_picked_over_header_image(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/portrait-img")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)

    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.metadata.title == "Clockwork Valley"
    assert stream.metadata.episode == 3
    assert stream.poster is not None
    assert stream.poster.source == "img"
    assert (stream.poster.width, stream.poster.height) == (200, 300)


def test_cover_hints_pick_the_small_cover_over_larger_decoys(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """BF7.1.3: a 68x102 object-cover image with a /cover/ src path (the reported miruro markup)
    wins over a larger portrait near the title, a wide object-cover banner and og:image."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/cover-hint")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)

    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.metadata.title == "Harbor Lights"
    assert stream.poster is not None
    assert stream.poster.source == "img"
    assert (stream.poster.width, stream.poster.height) == (230, 326)


@pytest.mark.parametrize(
    ("case", "source", "size"),
    [
        ("wide-class", "img", (210, 315)),
        ("tiny-natural", "img", (210, 315)),
        ("nearest", "img", (220, 330)),
        ("regions", "img", (210, 315)),
        ("no-segment", "og", None),
        ("path-only", "img", (248, 372)),
        ("jsonld", "jsonld", None),
        ("jsonld-banner", "img", (230, 326)),
        ("jsonld-square", "jsonld", (300, 300)),
        ("jsonld-part-banner", "img", (220, 330)),
        ("jsonld-banner-only", "og", None),
        ("hidden", "img", (210, 315)),
    ],
)
def test_cover_hint_decoys_do_not_win(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
    case: str,
    source: str,
    size: tuple[int, int] | None,
) -> None:
    """BF7.1.3 boundaries: a hint never bypasses the portrait, natural-size, visibility and
    region checks; the class tier comes before the path tier and the nearest image wins in a
    tier; only a real ``cover``/``covers`` path segment counts; JSON-LD stays first unless its
    image is wider than tall (BF7.3.2: miruro's JSON-LD image is the show's banner)."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/cover-decoys/{case}")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)

    stream = listener.listener.last_stream
    assert stream is not None and stream.poster is not None
    assert stream.poster.source == source
    if size is not None:
        assert (stream.poster.width, stream.poster.height) == size


def test_drm_hls_and_encrypted_video_are_refused_and_never_sent(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, ext_id = browser_context
    _connect(panel, listener)

    # Case 1: SAMPLE-AES Widevine HLS playlist refused on send -> B5, nothing sent to listener
    page_hls = ctx.new_page()
    page_hls.goto(f"{fixture_site.site_origin}/watch/drm-hls")
    player_frame = page_hls.frame_locator("#player")
    btn_hls = player_frame.locator("cp-send-btn")
    expect(btn_hls).to_be_visible(timeout=10000)
    btn_hls.click()
    expect(btn_hls).to_have_attribute("data-cp-state", "B5", timeout=10000)
    expect(btn_hls).to_have_attribute("data-cp-text", "Protected, can't send")
    assert listener.listener.last_stream is None

    # Case 2: encrypted media event -> B5 immediately without pressing, panel shows A3
    page_eme = ctx.new_page()
    page_eme.goto(f"{fixture_site.site_origin}/watch/drm-eme")
    btn_eme = page_eme.locator("cp-send-btn")
    expect(btn_eme).to_have_attribute("data-cp-state", "B5", timeout=10000)
    assert listener.listener.last_stream is None

    eme_tab_id = _tab_id_for_url(ctx, "/watch/drm-eme")
    drm_panel = ctx.new_page()
    drm_panel.goto(f"chrome-extension://{ext_id}/popup.html?tab={eme_tab_id}")
    expect(drm_panel.locator("#body")).to_contain_text("Protected video")
    expect(drm_panel.locator("#body")).to_contain_text(USER_TEXT["webstream_protected"])
    expect(drm_panel.get_by_role("button", name="Send to app")).to_have_count(0)


def test_panel_e1_send_e2_e3_tv_strip_and_browser_only_refusal(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, ext_id = browser_context
    _connect(panel, listener)

    ep_page = ctx.new_page()
    ep_page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/7?audio=dub")
    expect(ep_page.frame_locator("#player").locator("cp-send-btn")).to_be_visible(timeout=10000)
    ep_tab_id = _tab_id_for_url(ctx, "/watch/starfall-academy/7")

    # E1: This tab plays a video -> Send to app focused, click sends -> transitions to E2
    ep_panel = ctx.new_page()
    ep_panel.goto(f"chrome-extension://{ext_id}/popup.html?tab={ep_tab_id}")
    send_btn = ep_panel.get_by_role("button", name="Send to app")
    expect(send_btn).to_be_visible(timeout=10000)
    expect(send_btn).to_be_focused()
    expect(ep_panel.locator("#body")).to_contain_text("Starfall Academy")
    send_btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    expect(ep_panel.locator("#body")).to_contain_text("Waiting in the app")
    expect(ep_panel.get_by_role("button", name="Send this tab again")).to_be_visible()

    # E3: Another tab with no video shows "No video in this tab" + TV strip
    other = ctx.new_page()
    other.goto(f"{fixture_site.site_origin}/no-video")
    other_tab_id = _tab_id_for_url(ctx, "/no-video")
    other_panel = ctx.new_page()
    other_panel.goto(f"chrome-extension://{ext_id}/popup.html?tab={other_tab_id}")
    expect(other_panel.locator("#body")).to_contain_text("No video in this tab")
    expect(other_panel.locator(".tv")).to_contain_text("Starfall Academy · S1 E7")
    expect(other_panel.get_by_role("button", name="Go to the episode tab")).to_be_visible()

    # Browser-only refusal from listener -> button B6 and panel A3
    listener.listener.on_stream = lambda _s: "webstream_browser_only"
    plain_page = ctx.new_page()
    plain_page.goto(f"{fixture_site.site_origin}/watch/plain")
    btn_plain = plain_page.locator("cp-send-btn")
    expect(btn_plain).to_be_visible(timeout=10000)
    btn_plain.click()
    expect(btn_plain).to_have_attribute("data-cp-state", "B6", timeout=10000)
    plain_tab_id = _tab_id_for_url(ctx, "/watch/plain")
    bo_panel = ctx.new_page()
    bo_panel.goto(f"chrome-extension://{ext_id}/popup.html?tab={plain_tab_id}")
    expect(bo_panel.locator("#body")).to_contain_text("Plays only in the browser")
    expect(bo_panel.locator("#body")).to_contain_text(USER_TEXT["webstream_browser_only"])


def test_fullscreen_container_keeps_button_clickable_and_video_fullscreen_hides_it(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/fullscreen")
    expect(page.locator("cp-send-btn")).to_be_visible(timeout=10000)

    # Container fullscreen: button moves inside #box and stays clickable
    page.locator("#fs-box").click()
    expect(page.locator("#box cp-send-btn")).to_be_visible(timeout=5000)
    page.locator("#box cp-send-btn").click()
    _until(lambda: listener.listener.last_stream is not None)
    assert listener.listener.last_stream is not None

    page.evaluate("document.exitFullscreen()")
    expect(page.locator("cp-send-btn")).to_be_visible(timeout=5000)

    # <video> element fullscreen: button is hidden (shortcut fallback per Q1 / design 3.5)
    page.locator("#fs-vid").click()
    expect(page.locator("cp-send-btn")).to_be_hidden(timeout=5000)


def test_capture_js_helpers_and_fnv1a_vectors_match_python(
    panel: Page, browser_context: tuple[BrowserContext, str]
) -> None:
    _ctx, ext_id = browser_context
    result = panel.evaluate(
        """async (base) => {
            const mod = await import(`${base}/capture.js`);
            return {
                v1: [mod.fnv1a32("Starfall Academy"), mod.posterShift("Starfall Academy")],
                v2: [mod.fnv1a32("Harbor Lights"), mod.posterShift("Harbor Lights")],
                v3: [
                    mod.fnv1a32("The Clockmaker's Daughter"),
                    mod.posterShift("The Clockmaker's Daughter"),
                ],
                drmClear: mod.hasDrmKey('#EXTM3U\\n#EXT-X-KEY:METHOD=AES-128,URI="k"'),
                drmNone: mod.hasDrmKey('#EXTM3U\\n#EXT-X-KEY:METHOD=NONE,KEYFORMAT="urn:uuid:x"'),
                drmSample: mod.hasDrmKey('#EXTM3U\\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"'),
                drmKeyfmt: mod.hasDrmKey(
                    '#EXTM3U\\n#EXT-X-KEY:METHOD=AES-128,KEYFORMAT="urn:uuid:edef"'
                ),
                clsThumb: mod.classifyText(
                    'WEBVTT\\n\\n00:00:00.000 --> 00:00:02.000\\nsprite.jpg#xywh=0,0,80,45'
                ),
                clsVtt: mod.classifyText('WEBVTT\\n\\n00:00:00.000 --> 00:00:02.000\\nHello'),
                norm: mod.normaliseUrl(
                    'https://www.Example.org/watch/1/?b=2&utm_source=x&audio=dub&a=1#frag',
                    mod.constantParams([
                        'https://example.org/watch/1?audio=dub&ep=1',
                        'https://example.org/watch/2?audio=dub&ep=2',
                    ]),
                ),
            };
        }""",
        f"chrome-extension://{ext_id}",
    )
    assert result["v1"] == [0xD6AEF516, 10]
    assert result["v2"] == [0x887ED1B8, 4]
    assert result["v3"] == [0x930B208C, 0]
    assert result["drmClear"] is False
    assert result["drmNone"] is False
    assert result["drmSample"] is True
    assert result["drmKeyfmt"] is True
    assert result["clsThumb"] == "thumbnail_vtt"
    assert result["clsVtt"] == "sub_vtt"
    assert result["norm"] == "https://example.org/watch/1?a=1&b=2"


def test_polled_ad_master_flood_over_40_unique_urls_still_picks_main_stream(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/polled-ad-flood")
    player_frame = page.frame_locator("#player")
    expect(player_frame.locator("body[data-flood-done='1']")).to_be_attached(timeout=15000)

    btn = player_frame.locator("cp-send-btn")
    expect(btn).to_be_visible()
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.master_url.endswith("/media/main/master.m3u8"), stream.master_url


def test_page_audio_and_subtitle_choice_helpers(
    panel: Page, browser_context: tuple[BrowserContext, str]
) -> None:
    """BF7.5: shapes seen on a real page: the player loads the DEFAULT (Japanese) rendition's
    playlist first, switches to English and fetches only English segments (opaque URLs); captions
    are drawn by the page with every native track "disabled"."""
    _ctx, ext_id = browser_context
    result = panel.evaluate(
        """async (base) => {
            const mod = await import(`${base}/capture.js`);
            const c = "https://cdn.example/";
            const req = (url, t) => ({ url, t });
            const ja = { url: c + "a1", name: "Japanese", default: true };
            const en = { url: c + "a2", name: "English" };
            const texts = {
                [c + "a1"]: "#EXTM3U\\n#EXTINF:6,\\n" + c + "s/j1\\n#EXTINF:6,\\n" + c + "s/j2\\n",
                [c + "a2"]: "#EXTM3U\\n#EXTINF:6,\\n" + c + "s/e1\\n#EXTINF:6,\\n" + c + "s/e2\\n",
            };
            const media = [c + "a1", c + "a2"];
            const switched = [
                req(c + "a1", 1), req(c + "a2", 2), req(c + "s/e1", 3), req(c + "s/e2", 4),
            ];
            const sub = (u, label, language) => ({ url: c + u, label, language });
            const subs = [sub("en.vtt", "English", "en"), sub("fr.vtt", "French", "fr")];
            const off = [{ label: "English", language: "en", mode: "disabled" }];
            return {
                switched: mod.pageAudioChoice([ja, en], media, texts, switched),
                // Japanese segments after English: the user switched back on the page.
                back: mod.pageAudioChoice(
                    [ja, en], media, texts, [...switched, req(c + "s/j2", 9)]
                ),
                onlyPlaylist: mod.pageAudioChoice([ja, en], [c + "a2"], texts, [req(c + "a2", 2)]),
                bothNoSegs: mod.pageAudioChoice([ja, en], media, texts, switched.slice(0, 2)),
                noUrl: mod.pageAudioChoice([{ name: "Muxed", url: null }], [], {}, []),
                subFetched: mod.pageSubtitleChoice(subs, [req(c + "fr.vtt", 5)], off),
                subLatest: mod.pageSubtitleChoice(
                    [...subs, sub("de.vtt", "German", "de")],
                    [req(c + "fr.vtt", 5), req(c + "en.vtt", 7)],
                    off,
                ),
                subPreloaded: mod.pageSubtitleChoice(
                    subs, [req(c + "fr.vtt", 5), req(c + "en.vtt", 5)]
                ),
                subNone: mod.pageSubtitleChoice(subs, [], off),
                subShowing: mod.pageSubtitleChoice(subs, [req(c + "fr.vtt", 5)], [
                    { label: "english", language: "", mode: "showing" },
                ]),
                subShowingLang: mod.pageSubtitleChoice(subs, [], [
                    { label: "Native FR", language: "FR", mode: "showing" },
                ]),
                subShowingUnknown: mod.pageSubtitleChoice(subs, [req(c + "fr.vtt", 5)], [
                    { label: "Other", language: "xx", mode: "showing" },
                ]),
            };
        }""",
        f"chrome-extension://{ext_id}",
    )
    c = "https://cdn.example/"
    assert result == {
        "switched": c + "a2",
        "back": c + "a1",
        "onlyPlaylist": c + "a2",
        "bothNoSegs": None,
        "noUrl": None,
        "subFetched": c + "fr.vtt",
        "subLatest": c + "en.vtt",
        "subPreloaded": None,
        "subNone": None,
        "subShowing": c + "en.vtt",
        "subShowingLang": c + "fr.vtt",
        "subShowingUnknown": c + "fr.vtt",
    }


def test_page_audio_choice_is_unknown_when_urls_differ_only_by_query(
    panel: Page, browser_context: tuple[BrowserContext, str]
) -> None:
    """BF7.5: a proxy routes every playlist and segment through one path (the URL differs only by
    query). Segment evidence then matches every rendition alike, so the choice is unknown (null),
    never simply the first-listed rendition: a false page choice beats the preferred audio
    languages and DEFAULT in the relay. Two renditions sharing one segment are a tie, too."""
    _ctx, ext_id = browser_context
    result = panel.evaluate(
        """async (base) => {
            const mod = await import(`${base}/capture.js`);
            const p = "https://proxy.example/m3u8-proxy?u=";
            const en = { url: p + "a-en", name: "English" };
            const ja = { url: p + "a-ja", name: "Japanese", default: true };
            const pl = (seg) => "#EXTM3U\\n#EXTINF:6,\\n" + p + seg + "\\n";
            const texts = { [p + "v"]: pl("sv1"), [en.url]: pl("se1"), [ja.url]: pl("sj1") };
            const media = [p + "v", ja.url, en.url];
            const reqs = [p + "v", ja.url, en.url, p + "sv1", p + "sj1"].map((url, i) => ({
                url, t: i + 1,
            }));
            const c = "https://cdn.example/";
            const shared = "#EXTM3U\\n#EXTINF:6,\\n" + c + "s/shared\\n";
            return {
                proxied: mod.pageAudioChoice([en, ja], media, texts, reqs),
                tie: mod.pageAudioChoice(
                    [{ url: c + "a1" }, { url: c + "a2" }],
                    [c + "a1", c + "a2"],
                    { [c + "a1"]: shared, [c + "a2"]: shared },
                    [{ url: c + "s/shared", t: 5 }],
                ),
            };
        }""",
        f"chrome-extension://{ext_id}",
    )
    # The page plays Japanese (only its segment was fetched); English must not be reported.
    assert result["proxied"] in (None, "https://proxy.example/m3u8-proxy?u=a-ja")
    assert result["tie"] is None


def test_page_audio_choice_ties_are_unknown_and_unique_paths_still_match(
    panel: Page, browser_context: tuple[BrowserContext, str]
) -> None:
    """BF7.5 D1 regression: a shared segment fetched last is a tie (null); a later segment unique
    to one rendition decides; on a proxy path a later video segment does not erase the choice; a
    query that differs from the playlist (cache-buster, LL-HLS) still matches when the path points
    to one rendition only."""
    _ctx, ext_id = browser_context
    result = panel.evaluate(
        """async (base) => {
            const mod = await import(`${base}/capture.js`);
            const c = "https://cdn.example/";
            const a1 = { url: c + "a1" };
            const a2 = { url: c + "a2" };
            const pl = (...segs) => "#EXTM3U\\n" + segs.map((s) => "#EXTINF:6,\\n" + s).join("\\n");
            const shared = {
                [c + "a1"]: pl(c + "init", c + "s1"),
                [c + "a2"]: pl(c + "init", c + "s2"),
            };
            const media = [c + "a1", c + "a2"];
            const r = (url, t) => ({ url, t });
            const p = "https://proxy.example/m3u8-proxy?u=";
            const en = { url: p + "a-en" };
            const ja = { url: p + "a-ja" };
            const ptexts = {
                [p + "v"]: pl(p + "sv1", p + "sv2"),
                [en.url]: pl(p + "se1"),
                [ja.url]: pl(p + "sj1"),
            };
            return {
                sharedLast: mod.pageAudioChoice([a1, a2], media, shared,
                    [r(c + "s2", 3), r(c + "init", 4)]),
                uniqueAfterShared: mod.pageAudioChoice([a1, a2], media, shared,
                    [r(c + "init", 3), r(c + "s2", 4)]),
                proxyVideoLast: mod.pageAudioChoice([en, ja], [p + "v", en.url, ja.url], ptexts,
                    [r(p + "sj1", 5), r(p + "sv2", 6)]),
                queryFallback: mod.pageAudioChoice([a1, a2], [c + "a1", c + "a2?_HLS_msn=4"],
                    { [c + "a1"]: pl(c + "s1"), [c + "a2?_HLS_msn=4"]: pl(c + "s2") },
                    [r(c + "s1", 3), r(c + "s2?cb=9", 4)]),
            };
        }""",
        f"chrome-extension://{ext_id}",
    )
    assert result["sharedLast"] is None
    assert result["uniqueAfterShared"] == "https://cdn.example/a2"
    assert result["proxyVideoLast"] == "https://proxy.example/m3u8-proxy?u=a-ja"
    assert result["queryFallback"] == "https://cdn.example/a2"


def test_page_audio_choice_exact_urls_survive_proxies_switches_and_live_queries(
    panel: Page, browser_context: tuple[BrowserContext, str]
) -> None:
    """BF7.5 D1 break-it: on one proxy path, unique queries still identify the rendition across a
    switch with interleaved video segments, whatever the listing order; a cache-busted segment on
    the shared path is no evidence; LL-HLS `_HLS_msn` playlists and fragments still match; identical
    URIs, byte ranges of one file and same-time requests are ties (null)."""
    _ctx, ext_id = browser_context
    result = panel.evaluate(
        """async (base) => {
            const mod = await import(`${base}/capture.js`);
            const pl = (...segs) => "#EXTM3U\\n" + segs.map((s) => "#EXTINF:6,\\n" + s).join("\\n");
            const r = (url, t) => ({ url, t });
            const c = "https://cdn.example/";
            const a1 = { url: c + "a1" };
            const a2 = { url: c + "a2" };
            const p = "https://proxy.example/m3u8-proxy?u=";
            const en = { url: p + "a-en", name: "English" };
            const ja = { url: p + "a-ja", name: "Japanese", default: true };
            const pt = {
                [p + "v"]: pl(p + "sv1", p + "sv2", p + "sv3"),
                [en.url]: pl(p + "se1", p + "se2"),
                [ja.url]: pl(p + "sj1", p + "sj2"),
            };
            const pm = [p + "v", ja.url, en.url];
            const msn = "?_HLS_msn=5&_HLS_part=0";
            const enc = (s) => p + encodeURIComponent("https://o.example/" + s);
            const br = (o) =>
                "#EXTM3U\\n#EXTINF:6,\\n#EXT-X-BYTERANGE:100@" + o + "\\n" + c + "all.mp4";
            return {
                proxySwitch: mod.pageAudioChoice([ja, en], pm, pt, [
                    r(p + "v", 1), r(ja.url, 2), r(p + "sj1", 3), r(p + "sv1", 4), r(en.url, 5),
                    r(p + "se1", 6), r(p + "sv2", 7), r(p + "se2", 8), r(p + "sv3", 9),
                ]),
                proxyBackEnListedFirst: mod.pageAudioChoice([en, ja], pm, pt, [
                    r(ja.url, 2), r(p + "sj1", 3), r(en.url, 5), r(p + "se1", 6),
                    r(p + "sj2", 7), r(p + "sv2", 8),
                ]),
                proxyCacheBuster: mod.pageAudioChoice([en, ja], pm, pt,
                    [r(p + "sj1", 3), r(p + "se1&cb=9", 6)]),
                proxyOnlyBusted: mod.pageAudioChoice([en, ja], pm, pt, [r(p + "se1&cb=9", 6)]),
                proxyOneFetched: mod.pageAudioChoice([en, ja], [p + "v", ja.url], pt,
                    [r(p + "sj1", 3), r(p + "sv1", 4)]),
                live: mod.pageAudioChoice([a1, a2], [c + "a1" + msn, c + "a2" + msn], {
                    [c + "a1" + msn]: pl(c + "j/101.m4s"),
                    [c + "a2" + msn]: pl(c + "e/101.m4s"),
                }, [
                    r(c + "j/101.m4s", 3), r(c + "e/101.m4s", 4),
                    r(c + "e/101.m4s?_HLS_part=1", 5),
                ]),
                frag: mod.pageAudioChoice([{ url: c + "a1#x" }, { url: c + "a2#y" }],
                    [c + "a1", c + "a2"],
                    { [c + "a1"]: pl(c + "s1#t=0"), [c + "a2"]: pl(c + "s2") },
                    [r(c + "s1", 2), r(c + "s2#z", 3)]),
                encoded: mod.pageAudioChoice([{ url: enc("en.m3u8") }, { url: enc("ja.m3u8") }],
                    [enc("ja.m3u8"), enc("en.m3u8")],
                    { [enc("ja.m3u8")]: pl(enc("j1.ts")), [enc("en.m3u8")]: pl(enc("e1.ts")) },
                    [r(enc("j1.ts"), 3), r(enc("e1.ts"), 4)]),
                identical: mod.pageAudioChoice(
                    [{ url: c + "a1", name: "A" }, { url: c + "a1", name: "B" }], [c + "a1"],
                    { [c + "a1"]: pl(c + "s1") }, [r(c + "s1", 3)]),
                byteRange: mod.pageAudioChoice([a1, a2], [c + "a1", c + "a2"],
                    { [c + "a1"]: br(0), [c + "a2"]: br(100) }, [r(c + "all.mp4", 3)]),
                sameTime: mod.pageAudioChoice([a1, a2], [c + "a1", c + "a2"],
                    { [c + "a1"]: pl(c + "s1"), [c + "a2"]: pl(c + "s2") },
                    [r(c + "s1", 3), r(c + "s2", 3)]),
            };
        }""",
        f"chrome-extension://{ext_id}",
    )
    p = "https://proxy.example/m3u8-proxy?u="
    c = "https://cdn.example/"
    assert result == {
        "proxySwitch": p + "a-en",
        "proxyBackEnListedFirst": p + "a-ja",
        "proxyCacheBuster": p + "a-ja",
        "proxyOnlyBusted": None,
        "proxyOneFetched": p + "a-ja",
        "live": c + "a2",
        "frag": c + "a2#y",
        "encoded": p + "https%3A%2F%2Fo.example%2Fen.m3u8",
        "identical": None,
        "byteRange": None,
        "sameTime": None,
    }


def test_candidate_selection_and_req_trim_survive_polling_and_same_path_queries(
    panel: Page, browser_context: tuple[BrowserContext, str]
) -> None:
    _ctx, ext_id = browser_context
    result = panel.evaluate(
        """async (base) => {
            const mod = await import(`${base}/capture.js`);
            const req = (url, opts = {}) => ({
                url,
                tabId: opts.tabId ?? 1,
                frameId: opts.frameId ?? 0,
                documentId: opts.documentId ?? "doc1",
                ctype: opts.ctype ?? "",
                t: opts.t ?? 1,
            });

            // 1. Different-path polled ad master (> 40 polls) keeps main + collapses polls
            const flood = [
                req("https://cdn.example/main/master.m3u8"),
                req("https://cdn.example/main/v_high.m3u8"),
                ...Array.from({ length: 45 }, (_, i) =>
                    req(`https://cdn.example/ad/master.m3u8?poll=${i + 1}`)
                ),
            ];
            const floodOut = mod.selectCandidateUrls(flood, [], 40);

            // 2. Same-path different-query: pair, stable+volatile, rotating single param, bare ts
            const samePair = mod.selectCandidateUrls([
                req("https://cdn.example/stream.m3u8?id=main"),
                req("https://cdn.example/stream.m3u8?id=ad"),
            ]);
            const samePolled = mod.selectCandidateUrls([
                req("https://cdn.example/stream.m3u8?id=preroll"),
                req("https://cdn.example/stream.m3u8?id=main"),
                ...Array.from({ length: 45 }, (_, i) =>
                    req(`https://cdn.example/stream.m3u8?id=ad&poll=${i + 1}`)
                ),
            ]);
            const sameRotating = mod.selectCandidateUrls([
                req("https://cdn.example/stream.m3u8?id=main"),
                ...Array.from({ length: 45 }, (_, i) =>
                    req(`https://cdn.example/stream.m3u8?id=ad${i + 1}`)
                ),
            ]);
            const bareTs = mod.selectCandidateUrls([
                req("https://cdn.example/main/master.m3u8"),
                ...Array.from({ length: 45 }, (_, i) =>
                    req(`https://cdn.example/ad/master.m3u8?${1001 + i}`)
                ),
            ]);
            const samePathSubs = mod.selectCandidateUrls(
                [
                    req("https://cdn.example/subs?lang=en", { ctype: "text/vtt" }),
                    req("https://cdn.example/subs?lang=fr", { ctype: "text/vtt" }),
                    req("https://cdn.example/subs?lang=es", { ctype: "text/vtt" }),
                ],
                ["https://cdn.example/track?lang=de"],
            );

            // 3. trimReqs under > 2500 polled ad masters preserves main playlists & segment
            const hugePoll = [
                req("https://cdn.example/main/master.m3u8"),
                req("https://cdn.example/main/v_high.m3u8"),
                req("https://cdn.example/main/seg_000.m4s"),
                ...Array.from({ length: 2600 }, (_, i) =>
                    req(`https://cdn.example/ad/master.m3u8?poll=${i + 1}`)
                ),
            ];
            const trimmedPoll = mod.trimReqs(hugePoll, 1500).map((r) => r.url);

            // 4. trimReqs under 3000 segments/beacons preserves early playlists + recent segments
            const hugeSegs = [
                req("https://cdn.example/main/master.m3u8"),
                req("https://cdn.example/main/v_high.m3u8"),
                req("https://cdn.example/subs_en.vtt"),
                ...Array.from({ length: 3000 }, (_, i) =>
                    req(`https://cdn.example/main/seg_${i}.m4s`)
                ),
            ];
            const trimmedSegs = mod.trimReqs(hugeSegs, 1500).map((r) => r.url);

            // 5. trimReqs under 2600 same-path polled ad masters preserves ?id=main
            const hugeSamePath = [
                req("https://cdn.example/stream.m3u8?id=main"),
                ...Array.from({ length: 2600 }, (_, i) =>
                    req(`https://cdn.example/stream.m3u8?id=ad&poll=${i + 1}`)
                ),
            ];
            const trimmedSamePath = mod.trimReqs(hugeSamePath, 1500).map((r) => r.url);

            // 6. Multi-frame trimReqs: frame 2 polling flood preserves frame 1 playlists
            const multiFrame = [
                req("https://cdn.example/main/master.m3u8", { frameId: 1, documentId: "d1" }),
                req("https://cdn.example/no-ext-play", {
                    frameId: 1,
                    documentId: "d1",
                    ctype: "application/vnd.apple.mpegurl",
                }),
                ...Array.from({ length: 2600 }, (_, i) =>
                    req(`https://cdn.example/ad/master.m3u8?poll=${i + 1}`, {
                        frameId: 2,
                        documentId: "d2",
                    })
                ),
            ];
            const trimmedMulti = mod.trimReqs(multiFrame, 1500).map((r) => r.url);

            // 7. rankMasters with same-path different-query masters picks ?id=main with segments
            const mainMaster = "https://cdn.example/stream.m3u8?id=main";
            const adMaster = "https://cdn.example/stream.m3u8?id=ad&poll=45";
            const mainMedia = "https://cdn.example/main/v_high.m3u8";
            const ranked = mod.rankMasters({
                masters: [mainMaster, adMaster],
                mediaUrls: [mainMedia],
                texts: {
                    [mainMaster]:
                        '#EXTM3U\\n#EXT-X-STREAM-INF:BANDWIDTH=600000,RESOLUTION=640x360\\n' +
                        'main/v_high.m3u8\\n',
                    [adMaster]:
                        '#EXTM3U\\n#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180\\n' +
                        'ad/v_low.m3u8\\n',
                    [mainMedia]:
                        '#EXTM3U\\n#EXTINF:5.0,\\nseg_000.m4s\\n#EXTINF:5.0,\\nseg_001.m4s\\n',
                },
                inFrame: [
                    req(mainMaster, { t: 100 }),
                    req(mainMedia, { t: 110 }),
                    req("https://cdn.example/main/seg_000.m4s", { t: 120 }),
                    req(adMaster, { t: 5000 }),
                ],
                videoDuration: 10,
                now: 5000,
            });

            return {
                floodOut,
                samePair,
                samePolled,
                sameRotating,
                bareTs,
                samePathSubs,
                trimmedPoll,
                trimmedSegsLen: trimmedSegs.length,
                trimmedSegsHead: trimmedSegs.slice(0, 4),
                trimmedSegsTail: trimmedSegs.slice(-2),
                trimmedSamePath,
                trimmedMulti,
                rankedTop: ranked[0]?.url,
            };
        }""",
        f"chrome-extension://{ext_id}",
    )
    assert result["floodOut"] == [
        "https://cdn.example/main/master.m3u8",
        "https://cdn.example/main/v_high.m3u8",
        "https://cdn.example/ad/master.m3u8?poll=1",
        "https://cdn.example/ad/master.m3u8?poll=45",
    ]
    assert result["samePair"] == [
        "https://cdn.example/stream.m3u8?id=main",
        "https://cdn.example/stream.m3u8?id=ad",
    ]
    assert result["samePolled"] == [
        "https://cdn.example/stream.m3u8?id=preroll",
        "https://cdn.example/stream.m3u8?id=main",
        "https://cdn.example/stream.m3u8?id=ad&poll=1",
        "https://cdn.example/stream.m3u8?id=ad&poll=45",
    ]
    assert result["sameRotating"] == [
        "https://cdn.example/stream.m3u8?id=main",
        "https://cdn.example/stream.m3u8?id=ad45",
    ]
    assert result["bareTs"] == [
        "https://cdn.example/main/master.m3u8",
        "https://cdn.example/ad/master.m3u8?1001",
        "https://cdn.example/ad/master.m3u8?1045",
    ]
    assert result["samePathSubs"] == [
        "https://cdn.example/subs?lang=en",
        "https://cdn.example/subs?lang=fr",
        "https://cdn.example/subs?lang=es",
        "https://cdn.example/track?lang=de",
    ]
    assert result["trimmedPoll"] == [
        "https://cdn.example/main/master.m3u8",
        "https://cdn.example/main/v_high.m3u8",
        "https://cdn.example/main/seg_000.m4s",
        "https://cdn.example/ad/master.m3u8?poll=1",
        "https://cdn.example/ad/master.m3u8?poll=2600",
    ]
    assert result["trimmedSegsLen"] == 1500
    assert result["trimmedSegsHead"][:3] == [
        "https://cdn.example/main/master.m3u8",
        "https://cdn.example/main/v_high.m3u8",
        "https://cdn.example/subs_en.vtt",
    ]
    assert result["trimmedSegsTail"] == [
        "https://cdn.example/main/seg_2998.m4s",
        "https://cdn.example/main/seg_2999.m4s",
    ]
    assert result["trimmedSamePath"] == [
        "https://cdn.example/stream.m3u8?id=main",
        "https://cdn.example/stream.m3u8?id=ad&poll=1",
        "https://cdn.example/stream.m3u8?id=ad&poll=2600",
    ]
    assert result["trimmedMulti"] == [
        "https://cdn.example/main/master.m3u8",
        "https://cdn.example/no-ext-play",
        "https://cdn.example/ad/master.m3u8?poll=1",
        "https://cdn.example/ad/master.m3u8?poll=2600",
    ]
    assert result["rankedTop"] == "https://cdn.example/stream.m3u8?id=main"


def test_iframe_navigation_pins_document_id_and_ignores_previous_hls(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/iframe-nav")
    player_frame = page.frame_locator("#player")
    expect(player_frame.locator("cp-send-btn")).to_be_visible(timeout=10000)

    # Navigate the same iframe (same frameId, new documentId) to a plain MP4 page.
    page.locator("#switch").click()
    expect(player_frame.locator("video[src='/media/plain.mp4']")).to_be_visible(timeout=10000)
    btn = player_frame.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)

    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.kind is StreamKind.FILE
    assert stream.master_url.endswith("/media/plain.mp4")


def test_edge_cases_episodes_bom_subs_select_server_poster_compact_button_and_propagation(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.set_viewport_size({"width": 1280, "height": 800})
    # Record a visit for ep 1 with a rewritten constant param (?audio=sub), tracking param and hash
    page.goto(f"{fixture_site.site_origin}/watch/edge-cases?ep=1&audio=sub&utm_source=x#t=30")
    page.wait_for_load_state("domcontentloaded")
    page.goto(f"{fixture_site.site_origin}/watch/edge-cases?ep=7&audio=dub")

    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    # 199x112 and 200x111 videos are below 200x112 and must get no button
    expect(btn).to_have_count(1)
    # 320x180 video (< 400 px wide) gets the compact 36x36 icon-only button
    box = btn.bounding_box()
    assert box is not None and 32 <= box["width"] <= 42 and 32 <= box["height"] <= 42, box

    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    assert page.evaluate("window.__parentClicks") == 0

    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.server_label == "Mirror-B"
    assert [(e.number, e.title, e.current, e.opened) for e in stream.episodes] == [
        (12, None, False, False),
        (11, None, False, False),
        (1, "Arrival", False, True),
        (7, "The Quiet Comet", True, True),
    ]
    assert stream.metadata.title == "Nebula Drift"
    assert stream.metadata.episode == 7
    assert stream.metadata.episode_title == "The Quiet Comet"
    # Duplicate subs_en.vtt appears once; BOM-prefixed SRT and ASS are both classified & captured
    en_subs = [s for s in stream.subtitles if s.url.endswith("/media/subs_en.vtt")]
    assert len(en_subs) == 1 and en_subs[0].label == "English"
    fmts = {s.format for s in stream.subtitles}
    assert {"vtt", "srt", "ass"} <= fmts
    # Broken SVG JSON-LD falls back to portrait <img> near full-width <h1>, ignoring larger
    # 260x390 portraits in <nav>, <aside> and overlapping <video>
    assert stream.poster is not None and stream.poster.source == "img"
    assert (stream.poster.width, stream.poster.height) == (200, 300)


def test_episode_title_is_the_card_title_line_not_the_description(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """Episode cards with number, title and description blocks: the title is the title line."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)
    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/card-titles?ep=17")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert [(e.number, e.title) for e in stream.episodes] == [
        (17, "The Black Dragon Descends -Pen Draig-"),
        (18, "The Will of the People Shines Bright -Resistance-"),
    ]


def test_episode_urls_keep_the_page_choices_the_links_lack(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """BF7.4: an episode switch loads the link plus the page's audio=dub (dub stays dub)."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    origin = fixture_site.site_origin
    # A visit to ep 1 without the audio choice still counts as opened
    page.goto(f"{origin}/watch/carry-params?ep=1&server=2")
    page.wait_for_load_state("domcontentloaded")
    page.goto(f"{origin}/watch/carry-params?ep=11&audio=dub&server=1")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)

    stream = listener.listener.last_stream
    assert stream is not None
    # audio=dub carried over; ep never; the link's own server=2 wins over the page's server=1
    assert [(e.number, e.url, e.current, e.opened) for e in stream.episodes] == [
        (1, f"{origin}/watch/carry-params?ep=1&server=2&audio=dub", False, True),
        (11, f"{origin}/watch/carry-params?ep=11&server=2&audio=dub", True, True),
        (12, f"{origin}/watch/carry-params?ep=12&server=2&audio=dub", False, False),
    ]

    # The app loads episode 12 from that list: the tab opens the dub version
    ep12 = stream.episodes[2]
    listener.listener.last_stream = None
    ok = listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-carry-1",
                "tab_id": stream.tab_id,
                "url": ep12.url,
                "episode_number": 12,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    assert ok is True
    _until(lambda: listener.listener.last_stream is not None, seconds=15.0)
    loaded = listener.listener.last_stream
    assert loaded is not None
    assert loaded.page_url == f"{origin}/watch/carry-params?ep=12&server=2&audio=dub"


_CW = "/watch/carry"


@pytest.mark.parametrize(
    ("case", "page_query", "expected", "current"),
    [
        # The link's own audio=sub wins over the page's audio=dub
        (
            "link-sets-audio",
            "?ep=1&audio=dub",
            [f"{_CW}/link-sets-audio?ep=1&audio=sub", f"{_CW}/link-sets-audio?ep=2&audio=sub"],
            None,
        ),
        # Query-only, root-relative and absolute links all get the choice; the exact match
        # still marks the current episode
        (
            "relative-absolute",
            "?ep=1&audio=dub",
            [
                f"{_CW}/relative-absolute?ep=1&audio=dub",
                f"{_CW}/relative-absolute?ep=2&audio=dub",
                f"{_CW}/x?ep=3&audio=dub",
            ],
            0,
        ),
        # Same origin, another path: carried (only same-origin links are episodes at all)
        (
            "other-path",
            "?ep=1&audio=dub",
            ["/watch/other-show?ep=1&audio=dub", "/watch/other-show?ep=2&audio=dub"],
            None,
        ),
        # Links to another origin are never episodes, so nothing of the page leaves the site
        (
            "other-host",
            "?ep=3&audio=dub&k=s3cret",
            [
                f"{_CW}/other-host?ep=3&audio=dub&k=s3cret",
                f"{_CW}/other-host?ep=4&audio=dub&k=s3cret",
            ],
            0,
        ),
        # The link's encoded query is kept byte for byte; a page value it sets is not carried;
        # carried values are re-encoded form-style
        (
            "encoded",
            "?ep=1&q=a%20b&x=%2B&name=other",
            [
                f"{_CW}/encoded?ep=1&name=caf%C3%A9+x%20y&q=a+b&x=%2B",
                f"{_CW}/encoded?ep=2&name=caf%C3%A9+x%20y&q=a+b&x=%2B",
            ],
            None,
        ),
        # Repeated page keys are carried in order; the page fragment is ignored; link fragments
        # are dropped
        (
            "fragment",
            "?ep=1&a=1&a=2#top",
            [f"{_CW}/fragment?ep=1&a=1&a=2", f"{_CW}/fragment?ep=2&a=1&a=2"],
            0,
        ),
        (
            "episode-param",
            "?episode=1&audio=dub",
            [
                f"{_CW}/episode-param?episode=1&audio=dub",
                f"{_CW}/episode-param?episode=2&audio=dub",
            ],
            0,
        ),
        # Path episodes: the page's episode parameter in any case is never carried
        (
            "path",
            "?EP=5&Episode=5&audio=dub",
            ["/watch/show/1?audio=dub", "/watch/show/2?audio=dub"],
            None,
        ),
        # A page with no query leaves the links unchanged
        ("path", "", ["/watch/show/1", "/watch/show/2"], None),
        # A time parameter is carried like any other (judged harmless, see the BF7.4 handoff)
        (
            "episode-param",
            "?episode=1&t=90",
            [f"{_CW}/episode-param?episode=1&t=90", f"{_CW}/episode-param?episode=2&t=90"],
            0,
        ),
    ],
)
def test_episode_url_carry_boundaries(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
    case: str,
    page_query: str,
    expected: list[str],
    current: int | None,
) -> None:
    """BF7.4 boundaries of carrying the page's query parameters onto episode links."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)
    origin = fixture_site.site_origin

    page = ctx.new_page()
    page.goto(f"{origin}{_CW}/{case}{page_query}")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert [e.url for e in stream.episodes] == [origin + u for u in expected]
    assert [i for i, e in enumerate(stream.episodes) if e.current] == (
        [] if current is None else [current]
    )
    page.close()


def test_clear_aes128_and_buttons_only_accepted_while_dash_and_unfetched_child_drm_refused(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    # Clear AES-128 HLS (KEYFORMAT="identity") must NOT be refused as DRM; buttons-only => no eps
    page_clear = ctx.new_page()
    page_clear.goto(f"{fixture_site.site_origin}/watch/buttons-only")
    btn_clear = page_clear.locator("cp-send-btn")
    expect(btn_clear).to_be_visible(timeout=10000)
    btn_clear.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.master_url.endswith("/media/clear_aes/master.m3u8")
    assert stream.episodes == ()

    listener.listener.last_stream = None

    # DASH <ContentProtection> refused -> B5, nothing sent
    page_dash = ctx.new_page()
    page_dash.goto(f"{fixture_site.site_origin}/watch/dash-drm")
    btn_dash = page_dash.locator("cp-send-btn")
    expect(btn_dash).to_be_visible(timeout=10000)
    btn_dash.click()
    expect(btn_dash).to_have_attribute("data-cp-state", "B5", timeout=10000)
    assert listener.listener.last_stream is None

    # Unfetched child DRM variant playlist probed & refused -> B5, nothing sent
    page_child = ctx.new_page()
    page_child.goto(f"{fixture_site.site_origin}/watch/unfetched-child-drm")
    btn_child = page_child.locator("cp-send-btn")
    expect(btn_child).to_be_visible(timeout=10000)
    btn_child.click()
    expect(btn_child).to_have_attribute("data-cp-state", "B5", timeout=10000)
    assert listener.listener.last_stream is None


def test_toggle_off_detaches_webrequest_clears_buffer_and_plain_fallback_works(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    worker = ctx.service_workers[0]
    _connect(panel, listener)

    # Send twice to check T3 self-refetch exclusion doesn't inflate stored requests
    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/7?audio=dub")
    btn = page.frame_locator("#player").locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    page.wait_for_timeout(1200)
    count_after_first = worker.evaluate(
        "chrome.storage.session.get('reqs').then((s) => (s.reqs || []).length)"
    )
    listener.listener.last_stream = None
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    page.wait_for_timeout(1200)
    count_after_second = worker.evaluate(
        "chrome.storage.session.get('reqs').then((s) => (s.reqs || []).length)"
    )
    assert count_after_second == count_after_first

    # Toggle off -> webRequest listeners detached, session buffer cleared, no buttons
    panel.get_by_role("switch", name="Send to app on videos").uncheck()
    expect(page.frame_locator("#player").locator("cp-send-btn")).to_have_count(0)
    _until(lambda: not worker.evaluate("chrome.webRequest.onBeforeSendHeaders.hasListeners()"))
    assert worker.evaluate("chrome.webRequest.onCompleted.hasListeners()") is False
    assert worker.evaluate("chrome.storage.session.get('reqs').then((s) => s.reqs ?? null)") is None

    # Open plain MP4 while toggled off -> no buttons, no requests recorded
    plain = ctx.new_page()
    plain.goto(f"{fixture_site.site_origin}/watch/plain")
    plain.wait_for_timeout(400)
    expect(plain.locator("cp-send-btn")).to_have_count(0)
    assert worker.evaluate("chrome.storage.session.get('reqs').then((s) => s.reqs ?? null)") is None

    # Toggle back on -> button appears; plain <video src> works with frame-URL Referer fallback
    listener.listener.last_stream = None
    panel.get_by_role("button", name="Turn on").click()
    plain_btn = plain.locator("cp-send-btn")
    expect(plain_btn).to_be_visible(timeout=10000)
    plain_btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.kind is StreamKind.FILE
    assert stream.master_url.endswith("/media/plain.mp4")
    assert stream.headers.get("Referer", "").startswith(fixture_site.site_origin)


def test_unpaired_and_app_down_button_clicks_show_b7_states(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    expect(panel.locator("#status-text")).to_have_text("Not connected")

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/plain")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    expect(btn).to_have_attribute("data-cp-state", "B7", timeout=5000)
    expect(btn).to_have_attribute("data-cp-text", "Connect the extension first")

    panel.get_by_role("button", name="Connect").click()
    _until(lambda: listener.state.request is not None)
    listener.call(listener.listener.answer(True))
    expect(panel.locator("#status-text")).to_have_text("Connected")
    listener.stop()
    expect(panel.locator("#status-text")).to_have_text("App not running")
    btn.click()
    expect(btn).to_have_attribute("data-cp-state", "B7", timeout=5000)
    expect(btn).to_have_attribute("data-cp-text", "App not running")


def test_iframe_fullscreen_hides_top_frame_buttons_and_no_stream_shows_b4(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    # Cross-origin iframe fullscreen: top-frame ad decoy button must hide while iframe is FS
    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/7?audio=dub")
    top_btn = page.locator("cp-send-btn")
    iframe_btn = page.frame_locator("#player").locator("cp-send-btn")
    expect(top_btn).to_be_visible(timeout=10000)
    expect(iframe_btn).to_be_visible(timeout=10000)
    page.evaluate("document.getElementById('player').requestFullscreen()")
    expect(top_btn).to_be_hidden(timeout=5000)
    expect(iframe_btn).to_be_visible(timeout=5000)
    page.evaluate("document.exitFullscreen()")
    expect(top_btn).to_be_visible(timeout=5000)

    # Playing video with no HTTP stream polls 3 s then transitions to B4 "Play the video first"
    ns_page = ctx.new_page()
    ns_page.goto(f"{fixture_site.site_origin}/watch/no-stream-video")
    ns_btn = ns_page.locator("cp-send-btn")
    expect(ns_btn).to_be_visible(timeout=10000)
    ns_btn.click()
    expect(ns_btn).to_have_attribute("data-cp-state", "B4", timeout=8000)
    expect(ns_btn).to_have_attribute("data-cp-text", "Play the video first")
    assert listener.listener.last_stream is None


def test_same_path_different_query_and_rotating_keys_end_to_end_with_t3(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    worker = ctx.service_workers[0]
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/same-path-flood")
    player_frame = page.frame_locator("#player")
    expect(player_frame.locator("body[data-flood-done='1']")).to_be_attached(timeout=15000)

    btn = player_frame.locator("cp-send-btn")
    expect(btn).to_be_visible()
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.master_url.endswith("/media/same-path.m3u8?id=main"), stream.master_url
    assert stream.kind is StreamKind.HLS
    assert len(stream.variants) == 2

    # Wait for scheduleFlush to persist to storage.session, then re-send to check T3 exclusion.
    page.wait_for_timeout(1200)
    persisted: list[str] = worker.evaluate(
        "chrome.storage.session.get('reqs').then((s) => (s.reqs || []).map((r) => r.url))"
    )
    assert any(u.endswith("/media/same-path.m3u8?id=main") for u in persisted)
    count_after_first = len(persisted)

    listener.listener.last_stream = None
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    page.wait_for_timeout(1200)
    count_after_second = worker.evaluate(
        "chrome.storage.session.get('reqs').then((s) => (s.reqs || []).length)"
    )
    assert count_after_second == count_after_first


def test_content_type_only_playlist_survives_max_reqs_trim_and_flush(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    worker = ctx.service_workers[0]
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/ct-only-near-max")
    expect(page.locator("body[data-ready='1']")).to_be_attached(timeout=20000)

    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.kind is StreamKind.HLS
    assert stream.master_url.endswith("/stream/no-ext-master"), stream.master_url
    assert [(v.width, v.height) for v in stream.variants] == [(640, 360)]

    page.wait_for_timeout(1200)
    persisted: list[str] = worker.evaluate(
        "chrome.storage.session.get('reqs').then((s) => (s.reqs || []).map((r) => r.url))"
    )
    assert len(persisted) <= 1500
    assert any(u.endswith("/stream/no-ext-master") for u in persisted)


def test_many_track_elements_do_not_evict_hls_master_from_candidates(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/many-tracks")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None, seconds=6.0)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.kind is StreamKind.HLS
    assert stream.master_url.endswith("/media/main/master.m3u8"), stream.master_url
    # 40 <track> elements plus the 1 #EXT-X-MEDIA:TYPE=SUBTITLES ("Spanish") in master.m3u8.
    assert len(stream.subtitles) == 41
    labels = {s.label for s in stream.subtitles}
    assert labels == {f"Track {i:02d}" for i in range(1, 41)} | {"Spanish"}


def test_track_and_xhr_subtitle_bursts_preserve_playlists_thumbs_and_trim_limits(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    ctx, ext_id = browser_context
    result = panel.evaluate(
        """async (base) => {
            const mod = await import(`${base}/capture.js`);
            const req = (url, opts = {}) => ({
                url,
                tabId: opts.tabId ?? 1,
                frameId: opts.frameId ?? 0,
                documentId: opts.documentId ?? "doc1",
                ctype: opts.ctype ?? "",
                t: opts.t ?? 1,
            });
            const playlists = [
                req("https://cdn.example/main/master.m3u8"),
                req("https://cdn.example/main/v_high.m3u8"),
            ];

            // 1. 45 same-path <track> URLs + #xywh= track at start/middle/end
            const sameTracks = Array.from(
                { length: 45 },
                (_, i) => `https://cdn.example/subs.vtt?lang=${i + 1}`,
            );
            const thumb = "https://cdn.example/thumbs.vtt";
            const trackThumbStart = mod.selectCandidateUrls(playlists, [thumb, ...sameTracks], 40);
            const trackThumbMid = mod.selectCandidateUrls(
                playlists,
                [...sameTracks.slice(0, 20), thumb, ...sameTracks.slice(20)],
                40,
            );
            const trackThumbEnd = mod.selectCandidateUrls(playlists, [...sameTracks, thumb], 40);

            // 2. 45 distinct-path <track> URLs + #xywh= track at end
            const distinctTracks = [
                ...Array.from({ length: 45 }, (_, i) => `https://cdn.example/t/${i + 1}.vtt`),
                thumb,
            ];
            const trackDistinct = mod.selectCandidateUrls(playlists, distinctTracks, 40);

            // 3. 10 same-path <track> URLs (within remaining budget) stay uncollapsed
            const tenTracks = Array.from(
                { length: 10 },
                (_, i) => `https://cdn.example/vtt?id=${i + 1}`,
            );
            const tenOut = mod.selectCandidateUrls(playlists, tenTracks, 40);

            // 4. 45 distinct-path XHR subtitle burst never evicts HLS or DASH playlists
            const xhrBurst = [
                req("https://cdn.example/main/master.m3u8"),
                req("https://cdn.example/dash/manifest.mpd"),
                ...Array.from({ length: 45 }, (_, i) =>
                    req(`https://cdn.example/xhr_sub_${i + 1}.vtt`, { ctype: "text/vtt" }),
                ),
            ];
            const xhrBurstOut = mod.selectCandidateUrls(xhrBurst, [], 40);

            // 4b. Content-Type-only playlist survives Content-Type-only XHR sub burst + <track>s;
            // limit=0/1 boundaries and XHR/<track> dedup do not drop playlists or duplicate slots.
            const ctOnlyBurst = [
                req("https://cdn.example/stream/no-ext-master", {
                    ctype: "application/vnd.apple.mpegurl",
                }),
                ...Array.from({ length: 45 }, (_, i) =>
                    req(`https://cdn.example/sub_blob_${i + 1}`, { ctype: "text/vtt" }),
                ),
            ];
            const ctOnlyBurstOut = mod.selectCandidateUrls(ctOnlyBurst, sameTracks, 40);
            const selZero = mod.selectCandidateUrls(playlists, sameTracks, 0);
            const selOne = mod.selectCandidateUrls(playlists, sameTracks, 1);
            const dupSubUrl = "https://cdn.example/shared.vtt";
            const dedupOut = mod.selectCandidateUrls(
                [...playlists, req(dupSubUrl, { ctype: "text/vtt" })],
                [dupSubUrl, thumb],
                40,
            );

            // 5. trimReqs boundary limits (<= 1, == length), XHR burst, multi-frame XHR flood,
            // and HLS segmented-WebVTT flood
            const small = [
                req("https://cdn.example/main/master.m3u8"),
                req("https://cdn.example/main/v_high.m3u8"),
                req("https://cdn.example/seg_0.m4s"),
            ];
            const trimZero = mod.trimReqs(small, 0);
            const trimNeg = mod.trimReqs(small, -3);
            const trimExact = mod.trimReqs(small, small.length);
            const trimOneMixed = mod.trimReqs(small, 1);
            const trimOneOther = mod.trimReqs(
                [req("https://cdn.example/a.m4s"), req("https://cdn.example/b.m4s")],
                1,
            );
            const trimXhrBurst = mod.trimReqs(
                [
                    ...xhrBurst,
                    ...Array.from({ length: 2600 }, (_, i) => req(`https://cdn.example/s${i}.m4s`)),
                ],
                1500,
            ).map((r) => r.url);
            const trimMultiFrameXhr = mod.trimReqs(
                [
                    req("https://cdn.example/main/master.m3u8", { frameId: 1, documentId: "d1" }),
                    req("https://cdn.example/stream/no-ext-master", {
                        frameId: 1,
                        documentId: "d1",
                        ctype: "application/vnd.apple.mpegurl",
                    }),
                    ...Array.from({ length: 200 }, (_, i) =>
                        req(`https://cdn.example/f2_sub_${i + 1}.vtt`, {
                            frameId: 2,
                            documentId: "d2",
                            ctype: "text/vtt",
                        }),
                    ),
                    ...Array.from({ length: 2600 }, (_, i) =>
                        req(`https://cdn.example/f2_seg_${i}.m4s`, {
                            frameId: 2,
                            documentId: "d2",
                        }),
                    ),
                ],
                1500,
            ).map((r) => r.url);
            const trimSegmentedVtt = mod.trimReqs(
                [
                    req("https://cdn.example/main/master.m3u8"),
                    req("https://cdn.example/main/v_high.m3u8"),
                    req("https://cdn.example/main/subs_en.m3u8"),
                    ...Array.from({ length: 2600 }, (_, i) =>
                        req(`https://cdn.example/main/sub_${i}.vtt`, { ctype: "text/vtt" }),
                    ),
                    ...Array.from({ length: 1000 }, (_, i) =>
                        req(`https://cdn.example/main/seg_${i}.m4s`),
                    ),
                ],
                1500,
            ).map((r) => r.url);

            return {
                trackThumbStart,
                trackThumbMid,
                trackThumbEnd,
                trackDistinct,
                tenOut,
                xhrBurstOut,
                ctOnlyBurstOut,
                selZeroLen: selZero.length,
                selOne,
                dedupOut,
                trimZeroLen: trimZero.length,
                trimNegLen: trimNeg.length,
                trimExactUrls: trimExact.map((r) => r.url),
                trimOneMixedLen: trimOneMixed.length,
                trimOneOtherUrls: trimOneOther.map((r) => r.url),
                trimXhrHasMaster: trimXhrBurst.includes("https://cdn.example/main/master.m3u8"),
                trimXhrHasDash: trimXhrBurst.includes("https://cdn.example/dash/manifest.mpd"),
                trimXhrLen: trimXhrBurst.length,
                trimMultiHasMaster: trimMultiFrameXhr.includes(
                    "https://cdn.example/main/master.m3u8",
                ),
                trimMultiHasCtOnly: trimMultiFrameXhr.includes(
                    "https://cdn.example/stream/no-ext-master",
                ),
                trimMultiLen: trimMultiFrameXhr.length,
                trimSegVttHasMaster: trimSegmentedVtt.includes(
                    "https://cdn.example/main/master.m3u8",
                ),
                trimSegVttHasMedia: trimSegmentedVtt.includes(
                    "https://cdn.example/main/v_high.m3u8",
                ),
                trimSegVttHasSubPl: trimSegmentedVtt.includes(
                    "https://cdn.example/main/subs_en.m3u8",
                ),
                trimSegVttLen: trimSegmentedVtt.length,
            };
        }""",
        f"chrome-extension://{ext_id}",
    )
    for key in ("trackThumbStart", "trackThumbMid", "trackThumbEnd", "trackDistinct"):
        urls = result[key]
        assert len(urls) <= 40, key
        assert "https://cdn.example/main/master.m3u8" in urls, key
        assert "https://cdn.example/main/v_high.m3u8" in urls, key
        assert "https://cdn.example/thumbs.vtt" in urls, key
    assert len(result["tenOut"]) == 12
    assert "https://cdn.example/vtt?id=5" in result["tenOut"]
    assert len(result["xhrBurstOut"]) == 40
    assert "https://cdn.example/main/master.m3u8" in result["xhrBurstOut"]
    assert "https://cdn.example/dash/manifest.mpd" in result["xhrBurstOut"]
    assert len(result["ctOnlyBurstOut"]) == 40
    assert "https://cdn.example/stream/no-ext-master" in result["ctOnlyBurstOut"]
    assert result["selZeroLen"] == 0
    assert result["selOne"] == ["https://cdn.example/main/v_high.m3u8"]
    assert result["dedupOut"] == [
        "https://cdn.example/main/master.m3u8",
        "https://cdn.example/main/v_high.m3u8",
        "https://cdn.example/shared.vtt",
        "https://cdn.example/thumbs.vtt",
    ]
    assert result["trimZeroLen"] == 0
    assert result["trimNegLen"] == 0
    assert result["trimExactUrls"] == [
        "https://cdn.example/main/master.m3u8",
        "https://cdn.example/main/v_high.m3u8",
        "https://cdn.example/seg_0.m4s",
    ]
    assert result["trimOneMixedLen"] == 1
    assert result["trimOneOtherUrls"] == ["https://cdn.example/b.m4s"]
    assert result["trimXhrHasMaster"] is True
    assert result["trimXhrHasDash"] is True
    assert result["trimXhrLen"] == 1500
    assert result["trimMultiHasMaster"] is True
    assert result["trimMultiHasCtOnly"] is True
    assert result["trimMultiLen"] == 1500
    assert result["trimSegVttHasMaster"] is True
    assert result["trimSegVttHasMedia"] is True
    assert result["trimSegVttHasSubPl"] is True
    assert result["trimSegVttLen"] <= 1500

    # End-to-end: 40 <track> subtitles + 1 #xywh= thumbnail <track> keeps master and skips thumbs.
    _connect(panel, listener)
    page = ctx.new_page()
    page.goto(f"{fixture_site.site_origin}/watch/many-tracks?thumb=1")
    btn = page.locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None, seconds=6.0)
    stream = listener.listener.last_stream
    assert stream is not None
    assert stream.kind is StreamKind.HLS
    assert stream.master_url.endswith("/media/main/master.m3u8"), stream.master_url
    assert len(stream.subtitles) == 41
    assert all("thumbs.vtt" not in s.url for s in stream.subtitles)


def test_load_episode_navigates_fronts_pauses_restores_and_excludes_own_history(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """FT2.7: load_episode navigates series tab, captures, pauses browser copy, restores focus."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    events: list[tuple[str, dict[str, Any]]] = []
    listener.listener.on_event = lambda k, d: events.append((k, dict(d)))

    ep_page = ctx.new_page()
    ep_page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/1?audio=dub")
    btn = ep_page.frame_locator("#player").locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    ep1 = listener.listener.last_stream
    assert ep1 is not None and ep1.metadata.episode == 1

    # Switch to another tab so the series tab is in the background
    other_page = ctx.new_page()
    other_page.goto(f"{fixture_site.site_origin}/no-video")
    other_page.bring_to_front()
    other_tab_id = _tab_id_for_url(ctx, "/no-video")

    listener.listener.last_stream = None
    ep8_url = f"{fixture_site.site_origin}/watch/starfall-academy/8?audio=dub"
    ok = listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-nav-1",
                "tab_id": ep1.tab_id,
                "url": ep8_url,
                "episode_number": 8,
                "episode_title": "Eclipse Drill",
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    assert ok is True

    _until(lambda: listener.listener.last_stream is not None, seconds=15.0)
    ep8 = listener.listener.last_stream
    assert ep8 is not None
    assert ep8.metadata.episode == 8
    assert ep8.master_url.endswith("/media/main/master.m3u8")

    steps = [
        d.get("step") for k, d in events if k == "switch_progress" and d.get("id") == "sw-nav-1"
    ]
    assert "opened" in steps and "capturing" in steps and "starting" in steps

    # Browser video in the episode tab is paused and muted after capture (FT2.11 finding 3)
    vid_state = (
        ep_page.frame_locator("#player")
        .locator("#v")
        .evaluate("v => ({ paused: v.paused, muted: v.muted })")
    )
    assert vid_state["paused"] is True and vid_state["muted"] is True

    # Previous tab was restored after bringing the episode tab to the front
    worker = ctx.service_workers[0]
    _until(
        lambda: (
            worker.evaluate(
                "() => chrome.tabs.query({ active: true, lastFocusedWindow: true })"
                ".then(ts => ts[0]?.id)"
            )
            == other_tab_id
        ),
        seconds=5.0,
    )

    # Extension's own navigation for Ep 8 must not count as a user "Opened" visit (design 4.3)
    ep8_row = next(e for e in ep8.episodes if e.number == 8)
    assert ep8_row.opened is False
    ep1_row = next(e for e in ep8.episodes if e.number == 1)
    assert ep1_row.opened is True


def test_load_episode_needs_click_shows_notice_panel_a2_and_continues_on_real_click(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """FT2.7: player ignoring synthetic clicks hits needs_click, notice, A2, then resumes."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)
    worker = ctx.service_workers[0]
    worker.evaluate("() => chrome.storage.session.set({ testLoadLimitMs: 1200 })")

    events: list[tuple[str, dict[str, Any]]] = []
    listener.listener.on_event = lambda k, d: events.append((k, dict(d)))

    ep_page = ctx.new_page()
    ep_page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/7?audio=dub")
    btn = ep_page.frame_locator("#player").locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    ep7 = listener.listener.last_stream
    assert ep7 is not None

    listener.listener.last_stream = None
    trusted_url = f"{fixture_site.site_origin}/watch/trusted-click"
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-click-1",
                "tab_id": ep7.tab_id,
                "url": trusted_url,
                "episode_number": 8,
                "show_tab": True,
                "refresh": False,
            }
        )
    )

    _until(
        lambda: any(
            k == "switch_status"
            and d.get("id") == "sw-click-1"
            and d.get("status") == "needs_click"
            for k, d in events
        ),
        seconds=12.0,
    )

    # In-page warn notice visible in the series tab
    notice = ep_page.locator("cp-notice")
    expect(notice).to_be_visible(timeout=5000)
    expect(notice).to_have_attribute("data-cp-tone", "warn")
    assert "Press play to continue episode 8" in (notice.get_attribute("data-cp-text") or "")

    # Panel renders A2 "Needs you" with "Go to the episode tab"
    expect(panel.locator("#status-text")).to_have_text("Needs you", timeout=5000)
    expect(panel.locator(".hero__title")).to_have_text("Press play on episode 8")
    expect(panel.locator("#primary")).to_have_text("Go to the episode tab")

    # Real (trusted) click on the player overlay captures & sends the stream automatically
    ep_page.frame_locator("#player").locator("#play-overlay").click()
    _until(lambda: listener.listener.last_stream is not None, seconds=12.0)
    captured = listener.listener.last_stream
    assert captured is not None
    assert captured.master_url.endswith("/media/main/master.m3u8")
    expect(ep_page.locator("cp-notice")).to_have_count(0, timeout=5000)
    vid_paused = ep_page.frame_locator("#player").locator("#v").evaluate("v => v.paused")
    assert vid_paused is True


def test_load_episode_next_control_and_follow_tab_needs_pick(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """FT2.7: URL-less pages use generic Next control if found, else needs_pick + follow-tab."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)

    events: list[tuple[str, dict[str, Any]]] = []
    listener.listener.on_event = lambda k, d: events.append((k, dict(d)))

    # Part A: page with "Next episode" button + "U-NEXT" decoy -> clicks real Next episode
    page_next = ctx.new_page()
    page_next.goto(f"{fixture_site.site_origin}/watch/next-control")
    btn1 = page_next.frame_locator("#player").locator("cp-send-btn")
    expect(btn1).to_be_visible(timeout=10000)
    btn1.click()
    _until(lambda: listener.listener.last_stream is not None)
    s1 = listener.listener.last_stream
    assert s1 is not None and s1.metadata.episode == 1

    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-next-btn",
                "tab_id": s1.tab_id,
                "next_control": True,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    _until(lambda: listener.listener.last_stream is not None, seconds=12.0)
    s2 = listener.listener.last_stream
    assert s2 is not None
    assert s2.metadata.episode == 2
    assert s2.master_url.endswith("/media/plain.mp4")
    # Must NOT have clicked the U-NEXT brand decoy link
    assert "/no-video" not in page_next.url

    # Part B: page with NO Next control -> needs_pick, then user starts Ep 2 -> auto-sent (W7)
    listener.listener.last_stream = None
    page_pick = ctx.new_page()
    page_pick.goto(f"{fixture_site.site_origin}/watch/no-next-control")
    btn_pick = page_pick.frame_locator("#player").locator("cp-send-btn")
    expect(btn_pick).to_be_visible(timeout=10000)
    btn_pick.click()
    _until(lambda: listener.listener.last_stream is not None)
    p1 = listener.listener.last_stream
    assert p1 is not None and p1.metadata.episode == 1

    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-pick-1",
                "tab_id": p1.tab_id,
                "next_control": True,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    _until(
        lambda: any(
            k == "switch_status" and d.get("id") == "sw-pick-1" and d.get("status") == "needs_pick"
            for k, d in events
        ),
        seconds=8.0,
    )

    # User picks Episode 2 on the page without pressing Send to app -> follow-tab sends it!
    page_pick.locator("#manual-ep2").click()
    _until(lambda: listener.listener.last_stream is not None, seconds=12.0)
    p2 = listener.listener.last_stream
    assert p2 is not None
    assert p2.metadata.episode == 2
    assert p2.master_url.endswith("/media/plain.mp4")


def test_load_episode_closed_tab_reopens_and_show_tab_false_needs_tab_and_user_acted(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """FT2.7 edge cases: closed series tab reopens & restores focus, show_tab=False emits
    needs_tab without fronting, and user tab switch during bring-to-front is respected."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)
    worker = ctx.service_workers[0]

    events: list[tuple[str, dict[str, Any]]] = []
    listener.listener.on_event = lambda k, d: events.append((k, dict(d)))

    # 1) Series tab closed before load_episode -> opens new background tab, captures, pauses,
    #    and keeps/restores focus on the user's other tab.
    ep_page = ctx.new_page()
    ep_page.goto(f"{fixture_site.site_origin}/watch/starfall-academy/1?audio=dub")
    btn = ep_page.frame_locator("#player").locator("cp-send-btn")
    expect(btn).to_be_visible(timeout=10000)
    btn.click()
    _until(lambda: listener.listener.last_stream is not None)
    ep1 = listener.listener.last_stream
    assert ep1 is not None

    other_page = ctx.new_page()
    other_page.goto(f"{fixture_site.site_origin}/no-video")
    other_page.bring_to_front()
    other_tab_id = _tab_id_for_url(ctx, "/no-video")
    ep_page.close()

    listener.listener.last_stream = None
    ep8_url = f"{fixture_site.site_origin}/watch/starfall-academy/8?audio=dub"
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-closed-tab",
                "tab_id": ep1.tab_id,
                "url": ep8_url,
                "episode_number": 8,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    _until(lambda: listener.listener.last_stream is not None, seconds=15.0)
    ep8 = listener.listener.last_stream
    assert ep8 is not None and ep8.metadata.episode == 8 and ep8.tab_id != ep1.tab_id
    active_after = worker.evaluate(
        "() => chrome.tabs.query({ active: true, lastFocusedWindow: true }).then(ts => ts[0]?.id)"
    )
    assert active_after == other_tab_id

    # 2) show_tab=False on a hidden tab whose player requires interaction -> needs_tab (W6b),
    #    tab stays in the background, panel shows "Needs you" / "Show the episode tab".
    worker.evaluate("() => chrome.storage.session.set({ testLoadLimitMs: 1000 })")
    hidden_ep = ctx.new_page()
    hidden_ep.goto(f"{fixture_site.site_origin}/watch/starfall-academy/7?audio=dub")
    btn_h = hidden_ep.frame_locator("#player").locator("cp-send-btn")
    expect(btn_h).to_be_visible(timeout=10000)
    listener.listener.last_stream = None
    btn_h.click()
    _until(lambda: listener.listener.last_stream is not None)
    s_hidden = listener.listener.last_stream
    assert s_hidden is not None

    other_page.bring_to_front()
    events.clear()
    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-w6b-hidden",
                "tab_id": s_hidden.tab_id,
                "url": f"{fixture_site.site_origin}/watch/trusted-click",
                "episode_number": 8,
                "show_tab": False,
                "refresh": False,
            }
        )
    )
    _until(
        lambda: any(
            k == "switch_status"
            and d.get("id") == "sw-w6b-hidden"
            and d.get("status") == "needs_tab"
            for k, d in events
        ),
        seconds=10.0,
    )
    active_w6b = worker.evaluate(
        "() => chrome.tabs.query({ active: true, lastFocusedWindow: true }).then(ts => ts[0]?.id)"
    )
    assert active_w6b == other_tab_id
    expect(panel.locator("#status-text")).to_have_text("Needs you", timeout=5000)
    expect(panel.locator(".hero__title")).to_have_text("Show the episode tab")

    # Cancel W6b cleanly
    assert listener.call(
        listener.listener.send_command({"type": "cancel_load", "id": "sw-w6b-hidden"})
    )
    expect(panel.locator("#status-text")).to_have_text("Connected", timeout=5000)

    # 3) User switches to a third tab during bring-to-front -> extension does NOT steal focus back.
    worker.evaluate("() => chrome.storage.session.set({ testLoadLimitMs: 4000 })")
    third_page = ctx.new_page()
    third_page.goto(f"{fixture_site.site_origin}/no-video?third=1")
    third_tab_id = _tab_id_for_url(ctx, "/no-video?third=1")
    other_page.bring_to_front()
    events.clear()
    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-user-act",
                "tab_id": s_hidden.tab_id,
                "url": f"{fixture_site.site_origin}/watch/trusted-click",
                "episode_number": 8,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    # Wait until the episode tab is brought to the front with its progress notice
    expect(hidden_ep.locator("cp-notice")).to_be_visible(timeout=8000)
    # User switches to third_page while bring-to-front is active -> marks userActed=true
    third_page.bring_to_front()
    _until(
        lambda: (
            worker.evaluate(
                "() => chrome.tabs.query({ active: true, lastFocusedWindow: true })"
                ".then(ts => ts[0]?.id)"
            )
            == third_tab_id
        ),
        seconds=5.0,
    )
    # Now trigger the player in hidden_ep so capture completes -> focus must stay on third_page!
    hidden_ep.frame_locator("#player").locator("#play-overlay").click()
    _until(lambda: listener.listener.last_stream is not None, seconds=12.0)
    active_final = worker.evaluate(
        "() => chrome.tabs.query({ active: true, lastFocusedWindow: true }).then(ts => ts[0]?.id)"
    )
    assert active_final != other_tab_id


def test_manual_send_clears_needs_click_and_urlless_non_next_arms_follow_tab(
    panel: Page,
    listener: Listener,
    browser_context: tuple[BrowserContext, str],
    fixture_site: FixtureSite,
) -> None:
    """FT2.7 regressions (D3, D4) in real Chromium: manual Send from Tab B clears Tab A's
    needs_click/notice/A2 and prevents late hijack; URL-less non-next load_episode arms
    followTabState without clicking generic Next."""
    ctx, _ext_id = browser_context
    _connect(panel, listener)
    worker = ctx.service_workers[0]
    worker.evaluate("() => chrome.storage.session.set({ testLoadLimitMs: 1000 })")

    events: list[tuple[str, dict[str, Any]]] = []
    listener.listener.on_event = lambda k, d: events.append((k, dict(d)))

    # D3: Tab A enters needs_click (A2 + warn <cp-notice>), then Tab B manually sends a stream.
    tab_a = ctx.new_page()
    tab_a.goto(f"{fixture_site.site_origin}/watch/starfall-academy/7?audio=dub")
    btn_a = tab_a.frame_locator("#player").locator("cp-send-btn")
    expect(btn_a).to_be_visible(timeout=10000)
    btn_a.click()
    _until(lambda: listener.listener.last_stream is not None)
    stream_a = listener.listener.last_stream
    assert stream_a is not None

    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-d3-click",
                "tab_id": stream_a.tab_id,
                "url": f"{fixture_site.site_origin}/watch/trusted-click",
                "episode_number": 8,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    _until(
        lambda: any(
            k == "switch_status"
            and d.get("id") == "sw-d3-click"
            and d.get("status") == "needs_click"
            for k, d in events
        ),
        seconds=10.0,
    )
    expect(tab_a.locator("cp-notice")).to_be_visible(timeout=5000)
    expect(panel.locator("#status-text")).to_have_text("Needs you", timeout=5000)

    tab_b = ctx.new_page()
    tab_b.goto(f"{fixture_site.site_origin}/watch/plain")
    btn_b = tab_b.locator("cp-send-btn")
    expect(btn_b).to_be_visible(timeout=10000)
    btn_b.click()
    _until(lambda: listener.listener.last_stream is not None, seconds=10.0)
    stream_b = listener.listener.last_stream
    assert stream_b is not None and stream_b.master_url.endswith("/media/plain.mp4")

    # Panel must leave A2 ("Needs you"), badge must clear "!", and Tab A's <cp-notice> removed.
    expect(panel.locator("#status-text")).to_have_text("Connected", timeout=5000)
    expect(tab_a.locator("cp-notice")).to_have_count(0, timeout=5000)
    badge_after = worker.evaluate("() => chrome.action.getBadgeText({})")
    assert badge_after != "!", f"unexpected warn badge after manual send: {badge_after!r}"

    # A later click in Tab A must NOT hijack Tab B's stream.
    tab_a.frame_locator("#player").locator("#play-overlay").click()
    tab_a.wait_for_timeout(1200)
    assert listener.listener.last_stream is not None
    assert listener.listener.last_stream.master_url.endswith("/media/plain.mp4")

    # D4a: URL-less non-next load_episode (no url, no next_control) on /watch/no-next-control
    # emits needs_pick AND arms followTabState so manual start auto-sends.
    events.clear()
    listener.listener.last_stream = None
    page_pick = ctx.new_page()
    page_pick.goto(f"{fixture_site.site_origin}/watch/no-next-control")
    btn_pick = page_pick.frame_locator("#player").locator("cp-send-btn")
    expect(btn_pick).to_be_visible(timeout=10000)
    btn_pick.click()
    _until(lambda: listener.listener.last_stream is not None)
    p1 = listener.listener.last_stream
    assert p1 is not None

    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-d4-non-next",
                "tab_id": p1.tab_id,
                "episode_number": 3,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    _until(
        lambda: any(
            k == "switch_status"
            and d.get("id") == "sw-d4-non-next"
            and d.get("status") == "needs_pick"
            for k, d in events
        ),
        seconds=8.0,
    )
    page_pick.locator("#manual-ep2").click()
    _until(lambda: listener.listener.last_stream is not None, seconds=12.0)
    p2 = listener.listener.last_stream
    assert p2 is not None and p2.master_url.endswith("/media/plain.mp4")

    # D4b: On /watch/next-control, non-next load_episode (next_control omitted) for episode 3
    # must NOT click generic "Next episode"; it must emit needs_pick and arm followTabState.
    events.clear()
    listener.listener.last_stream = None
    page_next = ctx.new_page()
    page_next.goto(f"{fixture_site.site_origin}/watch/next-control")
    btn_next = page_next.frame_locator("#player").locator("cp-send-btn")
    expect(btn_next).to_be_visible(timeout=10000)
    btn_next.click()
    _until(lambda: listener.listener.last_stream is not None)
    n1 = listener.listener.last_stream
    assert n1 is not None

    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-d4-no-generic-next",
                "tab_id": n1.tab_id,
                "episode_number": 3,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    _until(
        lambda: any(
            k == "switch_status"
            and d.get("id") == "sw-d4-no-generic-next"
            and d.get("status") == "needs_pick"
            for k, d in events
        ),
        seconds=8.0,
    )
    assert listener.listener.last_stream is None
    # Clicking #next-ep manually now auto-sends via armed followTabState
    page_next.locator("#next-ep").click()
    _until(lambda: listener.listener.last_stream is not None, seconds=12.0)
    n2 = listener.listener.last_stream
    assert n2 is not None and n2.master_url.endswith("/media/plain.mp4")

    # D4c: Bare load_episode (no url, no next_control, no episode_number/episode_label) also
    # emits needs_pick and arms followTabState on the existing tab.
    events.clear()
    listener.listener.last_stream = None
    page_bare = ctx.new_page()
    page_bare.goto(f"{fixture_site.site_origin}/watch/no-next-control")
    btn_bare = page_bare.frame_locator("#player").locator("cp-send-btn")
    expect(btn_bare).to_be_visible(timeout=10000)
    btn_bare.click()
    _until(lambda: listener.listener.last_stream is not None)
    b1 = listener.listener.last_stream
    assert b1 is not None

    listener.listener.last_stream = None
    assert listener.call(
        listener.listener.send_command(
            {
                "type": "load_episode",
                "id": "sw-d4-bare",
                "tab_id": b1.tab_id,
                "show_tab": True,
                "refresh": False,
            }
        )
    )
    _until(
        lambda: any(
            k == "switch_status" and d.get("id") == "sw-d4-bare" and d.get("status") == "needs_pick"
            for k, d in events
        ),
        seconds=8.0,
    )
    page_bare.locator("#manual-ep2").click()
    _until(lambda: listener.listener.last_stream is not None, seconds=12.0)
    b2 = listener.listener.last_stream
    assert b2 is not None and b2.master_url.endswith("/media/plain.mp4")
