# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""Computer shutdown web UI and complete web menu icons (M11.21.4, ``-m web``).

Covers ``docs/design/shutdown-m11.21-final.md`` sections 3, 4.1, 4.3, 5, 6:
header ``#power-btn``, ``#power-popover``, synced ``#more-menu`` Computer section,
``#power-armed-banner``, ``#power-countdown-dialog`` safety and milestone live announcements,
``#power-confirm-dialog``, unavailable and offline states, responsive / 200% text / dark & light
contrast, and Lucide icons across all web menus.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Browser, ConsoleMessage, Page, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.core import tempspace
from chromecastplaylist.core.power import FakePowerAdapter
from helpers.service import Core, media, wait
from helpers.web_browser import (  # noqa: F401
    LG,
    LiveServer,
    RealCoreServer,
    big_text,
    box,
    browser,
    go_offline,
    library,
    nothing_sent,
    page,
    playing,
    sent,
    server,
    sign_in,
    sized,
    start,
)
from test_web_shell_browser import CONTRAST_JS, RULES_JS

pytestmark = pytest.mark.web

POWER_ON = e.PowerState(can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=None)
POWER_ARMED = e.PowerState(
    can_shutdown=True, shutdown_after_current=True, countdown_remaining_s=None
)
POWER_OFF = e.PowerState(
    can_shutdown=False, shutdown_after_current=False, countdown_remaining_s=None
)


def _snap_power(power: e.PowerState = POWER_ON) -> e.Snapshot:
    return library(power=power)


def _icon_hrefs(page: Page, selector: str) -> list[str]:
    result: list[str] = page.evaluate(
        "(sel) => [...document.querySelectorAll(sel + ' use')].map((u) => u.getAttribute('href'))",
        selector,
    )
    return result


# ---- Responsive header placement, dark/light contrast, no nested blur -------------------------


@pytest.mark.parametrize(
    ("width", "height", "scheme"),
    [
        (360, 800, "dark"),
        (360, 800, "light"),
        (768, 1024, "dark"),
        (768, 1024, "light"),
        (1280, 800, "dark"),
        (1280, 800, "light"),
    ],
)
def test_power_button_popover_armed_and_modals_across_viewports_and_themes(
    browser: Browser, server: LiveServer, width: int, height: int, scheme: str
) -> None:
    ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)  # type: ignore[arg-type]
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        start(pg, server, _snap_power(POWER_ON))
        # Power button directly before More button, >= 44x44 touch target, no horizontal overflow
        order = pg.evaluate(
            "() => [...document.querySelectorAll('.app-header__actions > button')].map(b => b.id)"
        )
        assert order.index("power-btn") == order.index("more-btn") - 1
        pb = box(pg, "#power-btn")
        assert pb["width"] >= 44 and pb["height"] >= 44
        assert pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if width >= 1024:
            card = box(pg, "#device-card")
            assert card["right"] <= box(pg, "#search-btn")["left"] + 1

        # Popover sits outside blurred ancestors and passes a11y + contrast checks
        pg.click("#power-btn")
        expect(pg.locator("#power-popover")).to_be_visible()
        nested = pg.evaluate(
            """() => { let n = document.getElementById('power-popover').parentElement;
            for (; n; n = n.parentElement) { const cs = getComputedStyle(n);
              if (cs.backdropFilter !== 'none' || cs.filter !== 'none' || Number(cs.opacity) < 1)
                return n.className; } return null; }"""
        )
        assert nested is None
        assert pg.evaluate(RULES_JS) == []
        assert pg.evaluate(CONTRAST_JS) == []
        pg.keyboard.press("Escape")
        expect(pg.locator("#power-popover")).to_be_hidden()

        # Armed state: slim bar + contrast + a11y
        server.core.emit(e.PowerChanged(POWER_ARMED))
        expect(pg.locator("#power-armed-banner")).to_be_visible()
        assert pg.evaluate(RULES_JS) == []
        assert pg.evaluate(CONTRAST_JS) == []

        # Countdown modal: contrast + a11y
        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=24
                )
            )
        )
        expect(pg.locator("#power-countdown-dialog")).to_be_visible()
        assert pg.evaluate(RULES_JS) == []
        assert pg.evaluate(CONTRAST_JS) == []
        server.core.emit(e.PowerChanged(POWER_ON))
        expect(pg.locator("#power-countdown-dialog")).to_be_hidden()

        # Confirm modal: contrast + a11y
        pg.click("#power-btn")
        pg.click("#power-now-btn")
        expect(pg.locator("#power-confirm-dialog")).to_be_visible()
        assert pg.evaluate(RULES_JS) == []
        assert pg.evaluate(CONTRAST_JS) == []
        pg.keyboard.press("Escape")
        expect(pg.locator("#power-confirm-dialog")).to_be_hidden()
        assert not errors
    finally:
        ctx.close()


# ---- Popover, More menu sync, armed bar & disarm ----------------------------------------------


def test_popover_toggle_armed_bar_and_more_menu_stay_in_sync(
    page: Page, server: LiveServer
) -> None:
    start(page, server, _snap_power(POWER_ON))
    btn = page.locator("#power-btn")
    expect(btn).to_have_attribute("aria-label", "Computer power")
    expect(btn).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#power-armed-banner")).to_be_hidden()

    # Open popover: initial focus on switch, never on Shut down computer now...
    btn.click()
    expect(page.locator("#power-popover")).to_be_visible()
    expect(btn).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#power-after-switch")).to_be_focused()

    # Toggle switch -> dispatches SetShutdownAfterCurrent(True)
    page.locator("#power-after-switch").click()
    assert sent(server, c.SetShutdownAfterCurrent) == [c.SetShutdownAfterCurrent(True)]

    # Escape closes popover and returns focus to #power-btn
    page.keyboard.press("Escape")
    expect(page.locator("#power-popover")).to_be_hidden()
    expect(btn).to_be_focused()

    # Core broadcasts PowerChanged(armed) -> header, popover, More menu, and armed bar update
    server.core.emit(e.PowerChanged(POWER_ARMED))
    expect(btn).to_have_attribute("data-armed", "true")
    expect(btn).to_have_attribute("aria-label", "Computer power, shutdown armed")
    expect(page.locator("#power-armed-banner")).to_be_visible()
    expect(page.locator("#power-armed-banner")).to_contain_text("Shut down after current file")
    expect(page.locator("#power-disarm")).to_have_attribute(
        "aria-label", "Cancel shutdown after current file"
    )

    # More menu is 100% synced and toggling it dispatches SetShutdownAfterCurrent(False)
    server.core.sent.clear()
    page.click("#more-btn")
    expect(page.locator("#more-menu")).to_be_visible()
    more_after = page.locator("#more-power-after")
    expect(more_after).to_have_attribute("role", "menuitemcheckbox")
    expect(more_after).to_have_attribute("aria-checked", "true")
    more_after.click()
    assert sent(server, c.SetShutdownAfterCurrent) == [c.SetShutdownAfterCurrent(False)]

    # Disarm button in slim bar also sends SetShutdownAfterCurrent(False)
    server.core.sent.clear()
    page.click("#power-disarm")
    assert sent(server, c.SetShutdownAfterCurrent) == [c.SetShutdownAfterCurrent(False)]
    server.core.emit(e.PowerChanged(POWER_ON))
    expect(page.locator("#power-armed-banner")).to_be_hidden()
    expect(btn).to_have_attribute("aria-label", "Computer power")


def test_armed_bar_stays_visible_above_error_banner_and_wraps_at_200_percent(
    page: Page, server: LiveServer
) -> None:
    start(page, server, _snap_power(POWER_ARMED))
    expect(page.locator("#power-armed-banner")).to_be_visible()
    # Playback error appears in #banner-slot below #power-armed-banner without hiding it
    server.core.emit(e.ErrorOccurred("cast_playback_failed"))
    expect(page.locator("#banner-slot .banner")).to_be_visible()
    expect(page.locator("#power-armed-banner")).to_be_visible()
    assert box(page, "#power-armed-banner")["bottom"] <= box(page, "#banner-slot .banner")["top"]

    # At 200% text on 360px phone, [Turn off] wraps onto line 2 with zero horizontal overflow
    big_text(page)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    text_box = box(page, ".power-armed__text")
    btn_box = box(page, "#power-disarm")
    assert btn_box["top"] >= text_box["bottom"] - 2


# ---- 30 s countdown modal safety & milestone screen-reader announcements ----------------------


def test_countdown_modal_safety_focus_esc_and_milestones(page: Page, server: LiveServer) -> None:
    start(page, server, _snap_power(POWER_ARMED))
    page.click("#power-btn")
    expect(page.locator("#power-popover")).to_be_visible()

    # Countdown starts at 30 s: popover closes, modal opens, Cancel shutdown focused
    server.core.emit(
        e.PowerChanged(
            e.PowerState(can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=30)
        )
    )
    dialog = page.locator("#power-countdown-dialog")
    expect(dialog).to_be_visible()
    expect(page.locator("#power-popover")).to_be_hidden()
    expect(page.locator("#power-armed-banner")).to_be_hidden()
    expect(dialog).to_have_attribute("role", "alertdialog")
    expect(dialog).to_have_attribute("aria-modal", "true")
    expect(page.locator("#power-countdown-title")).to_have_text("Shutting down computer")
    expect(page.locator("#power-countdown-num")).to_have_text("30 s")
    expect(page.locator("#power-countdown-body")).to_have_text(
        "The current file finished. Playback has stopped."
    )
    expect(page.locator("#power-countdown-cancel")).to_be_focused()
    # Safety: no close (x) button and no secondary "Shut down now" button
    expect(dialog.locator("button")).to_have_count(1)
    expect(dialog.locator("button")).to_have_text("Cancel shutdown")

    # Initial live announcement
    live = page.locator("#power-live")
    expect(live).to_have_text(
        "Shutting down computer in 30 seconds. Press Cancel shutdown to stop."
    )

    # Backdrop click must NOT dismiss countdown
    page.mouse.click(5, 5)
    expect(dialog).to_be_visible()
    nothing_sent(server, 0.15)

    # Non-milestone ticks update readout & progress bar without changing live region
    server.core.emit(
        e.PowerChanged(
            e.PowerState(can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=29)
        )
    )
    expect(page.locator("#power-countdown-num")).to_have_text("29 s")
    expect(live).to_have_text(
        "Shutting down computer in 30 seconds. Press Cancel shutdown to stop."
    )

    # Milestone announcements at 20, 10, 5 s only
    for sec in (20, 10, 5):
        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=sec
                )
            )
        )
        expect(page.locator("#power-countdown-num")).to_have_text(f"{sec} s")
        expect(live).to_have_text(f"Shutting down computer in {sec} seconds.")
        # Next non-milestone tick leaves live region untouched
        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=sec - 1
                )
            )
        )
        expect(page.locator("#power-countdown-num")).to_have_text(f"{sec - 1} s")
        expect(live).to_have_text(f"Shutting down computer in {sec} seconds.")

    # Escape dispatches CancelPendingShutdown instead of passively hiding the dialog
    server.core.sent.clear()
    page.keyboard.press("Escape")
    assert sent(server, c.CancelPendingShutdown) == [c.CancelPendingShutdown()]
    expect(dialog).to_be_visible()  # stays open until core confirms cancellation

    # Core clears countdown -> dialog closes and announces cancellation
    server.core.emit(e.PowerChanged(POWER_ON))
    expect(dialog).to_be_hidden()
    expect(live).to_have_text("Shutdown cancelled.")


def test_countdown_cancel_button_dispatches_cancel(page: Page, server: LiveServer) -> None:
    start(page, server, _snap_power(POWER_ON))
    server.core.emit(
        e.PowerChanged(
            e.PowerState(can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=15)
        )
    )
    expect(page.locator("#power-countdown-dialog")).to_be_visible()
    page.click("#power-countdown-cancel")
    assert sent(server, c.CancelPendingShutdown) == [c.CancelPendingShutdown()]


# ---- Immediate shutdown confirmation modal ----------------------------------------------------


def test_confirm_dialog_from_popover_and_more_menu(page: Page, server: LiveServer) -> None:
    start(page, server, _snap_power(POWER_ON))
    # Open from popover: initial focus on Cancel (never Shut down now)
    page.click("#power-btn")
    page.click("#power-now-btn")
    dialog = page.locator("#power-confirm-dialog")
    expect(dialog).to_be_visible()
    expect(page.locator("#power-confirm-title")).to_have_text("Shut down computer?")
    expect(page.locator("#power-confirm-body")).to_have_text(
        "Playback will stop and this computer will turn off right away. "
        "Any unsaved work in other apps may be lost."
    )
    expect(page.locator("#power-confirm-cancel")).to_be_focused()

    # Cancel sends nothing and returns focus to #power-btn
    page.click("#power-confirm-cancel")
    expect(dialog).to_be_hidden()
    expect(page.locator("#power-btn")).to_be_focused()
    nothing_sent(server, 0.15)

    # Open from More menu, Escape cancels safely
    page.click("#more-btn")
    page.click("#more-power-now")
    expect(dialog).to_be_visible()
    expect(page.locator("#power-confirm-cancel")).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.locator("#more-btn")).to_be_focused()
    nothing_sent(server, 0.15)

    # Confirm sends PowerOffNow and closes
    page.click("#power-btn")
    page.click("#power-now-btn")
    page.click("#power-confirm-ok")
    expect(dialog).to_be_hidden()
    assert sent(server, c.PowerOffNow) == [c.PowerOffNow()]


# ---- Unavailable and offline states -----------------------------------------------------------


def test_unavailable_state_in_header_popover_and_more_menu(page: Page, server: LiveServer) -> None:
    start(page, server, _snap_power(POWER_OFF))
    btn = page.locator("#power-btn")
    expect(btn).to_have_attribute("data-unavailable", "true")
    expect(btn).to_have_attribute("aria-label", "Computer power, unavailable")
    expect(btn).to_be_enabled()  # remains clickable/focusable

    # Popover shows unavailable explanation above disabled controls (button keeps power icon)
    btn.click()
    expect(page.locator("#power-popover")).to_be_visible()
    expect(page.locator("#power-popover-unavailable")).to_be_visible()
    expect(page.locator("#power-popover-unavailable")).to_contain_text(
        "Computer shutdown isn't available on this system."
    )
    expect(page.locator("#power-after-switch")).to_be_disabled()
    expect(page.locator("#power-now-btn")).to_be_disabled()
    assert _icon_hrefs(page, "#power-now-btn") == ["/static/icons.svg#i-power"]
    assert page.evaluate(RULES_JS) == []
    assert page.evaluate(CONTRAST_JS) == []
    page.keyboard.press("Escape")

    # More menu shows hint and disables both Computer items
    page.click("#more-btn")
    expect(page.locator("#more-power-hint")).to_be_visible()
    expect(page.locator("#more-power-hint")).to_have_text(
        "Computer shutdown isn't available on this system."
    )
    expect(page.locator("#more-power-after")).to_be_disabled()
    expect(page.locator("#more-power-now")).to_be_disabled()
    nothing_sent(server, 0.15)


def test_offline_disables_power_writes_while_keeping_button_clickable(
    page: Page, server: LiveServer
) -> None:
    start(page, server, _snap_power(POWER_ARMED))
    go_offline(page, server)
    # Header power button stays clickable to inspect state
    page.click("#power-btn")
    expect(page.locator("#power-popover")).to_be_visible()
    for sel in ("#power-after-switch", "#power-now-btn", "#power-disarm"):
        loc = page.locator(sel)
        expect(loc).to_have_attribute("aria-disabled", "true")
        label = loc.get_attribute("aria-label") or ""
        assert label.endswith(", unavailable while offline"), (sel, label)
    page.locator("#power-now-btn").click(force=True)
    expect(page.locator("#power-confirm-dialog")).to_be_hidden()
    page.locator("#power-disarm").click(force=True)
    page.keyboard.press("Escape")

    page.click("#more-btn")
    for sel in ("#more-power-after", "#more-power-now"):
        loc = page.locator(sel)
        expect(loc).to_have_attribute("aria-disabled", "true")
        label = loc.get_attribute("aria-label") or ""
        assert label.endswith(", unavailable while offline"), (sel, label)
    page.locator("#more-power-after").click(force=True)
    page.locator("#more-power-now").click(force=True)
    expect(page.locator("#power-confirm-dialog")).to_be_hidden()
    nothing_sent(server, 0.15)


# ---- Complete Web Menu Icons audit (shutdown-m11.21-final.md section 4.3) --------------------


def test_all_web_menu_icons_narrow_and_wide(browser: Browser, server: LiveServer) -> None:
    # Narrow (360): Header More menu, Playlist More menu, Switcher sheet, Row action sheet
    ctx = browser.new_context(viewport={"width": 360, "height": 800})
    pg = ctx.new_page()
    try:
        start(pg, server, _snap_power(POWER_ON))
        pg.click("#more-btn")
        assert set(_icon_hrefs(pg, "#more-menu")) >= {
            "/static/icons.svg#i-search",
            "/static/icons.svg#i-settings",
            "/static/icons.svg#i-cpu",
            "/static/icons.svg#i-monitor-smartphone",
            "/static/icons.svg#i-sun",
            "/static/icons.svg#i-moon",
            "/static/icons.svg#i-check",
            "/static/icons.svg#i-timer",
            "/static/icons.svg#i-power",
            "/static/icons.svg#i-log-out",
        }
        pg.keyboard.press("Escape")

        # Playlist More menu (Sort + Remove combined on base)
        pg.locator("#view-playlist .list-actions button[aria-label='More']").click()
        assert _icon_hrefs(pg, '.list-menu[aria-label="More"]') == [
            "/static/icons.svg#i-arrow-down-a-z",
            "/static/icons.svg#i-folder",
            "/static/icons.svg#i-timer",
            "/static/icons.svg#i-list-checks",
            "/static/icons.svg#i-check",
            "/static/icons.svg#i-trash-2",
        ]
        pg.keyboard.press("Escape")

        # Playlist switcher sheet
        pg.locator(".list-title__btn").click()
        expect(pg.locator("#playlist-sheet")).to_be_visible()
        assert "/static/icons.svg#i-list-music" in _icon_hrefs(
            pg, "#playlist-sheet .playlist-choice"
        )
        assert _icon_hrefs(pg, "#playlist-sheet .playlist-manage") == [
            "/static/icons.svg#i-plus",
            "/static/icons.svg#i-pencil",
            "/static/icons.svg#i-download",
            "/static/icons.svg#i-trash-2",
        ]
        pg.keyboard.press("Escape")

        # Row action sheet on currently playing item ("Tears of Steel") so Why transcoding? shows
        pg.locator("#view-playlist .row").filter(has_text="Tears of Steel").locator(
            ".row__more"
        ).click()
        expect(pg.locator("#row-sheet")).to_be_visible()
        assert _icon_hrefs(pg, "#row-sheet .row-sheet__items") == [
            "/static/icons.svg#i-play",
            "/static/icons.svg#i-list-plus",
            "/static/icons.svg#i-arrow-up",
            "/static/icons.svg#i-arrow-down",
            "/static/icons.svg#i-arrow-up-to-line",
            "/static/icons.svg#i-arrow-down-to-line",
            "/static/icons.svg#i-captions",
            "/static/icons.svg#i-trash-2",
            "/static/icons.svg#i-cpu",
        ]
        # Horizontal flex layout with .menu__text wrapper
        assert pg.locator("#row-sheet .menu__text").count() == 9
        pg.keyboard.press("Escape")
    finally:
        ctx.close()

    # Wide (1280): Keyboard shortcuts icon, Sort/Remove menus, the title switcher's sheet (M11.27)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    try:
        start(pg, server, _snap_power(POWER_ON))
        pg.click("#more-btn")
        assert "/static/icons.svg#i-keyboard" in _icon_hrefs(pg, "#more-menu")
        pg.keyboard.press("Escape")

        pg.locator("#view-playlist .list-actions button[aria-label='Sort']").click()
        assert _icon_hrefs(pg, '.list-menu[aria-label="Sort"]') == [
            "/static/icons.svg#i-arrow-down-a-z",
            "/static/icons.svg#i-folder",
            "/static/icons.svg#i-timer",
            "/static/icons.svg#i-list-checks",
        ]
        pg.keyboard.press("Escape")

        pg.locator("#view-playlist .list-actions button[aria-label='Remove']").click()
        assert _icon_hrefs(pg, '.list-menu[aria-label="Remove"]') == [
            "/static/icons.svg#i-check",
            "/static/icons.svg#i-trash-2",
        ]
        pg.keyboard.press("Escape")

        # The title switcher opens the playlist sheet at lg too (no tab context menu)
        pg.locator("#view-playlist .list-title__btn").click()
        assert _icon_hrefs(pg, "#playlist-sheet .playlist-manage") == [
            "/static/icons.svg#i-plus",
            "/static/icons.svg#i-pencil",
            "/static/icons.svg#i-download",
            "/static/icons.svg#i-trash-2",
        ]
        pg.keyboard.press("Escape")
    finally:
        ctx.close()


# ---- Break-it: countdown panic safety, real-core multi-client sync, glass/CSP, 200% & copy ----


def test_countdown_panic_safety_shortcuts_back_ws_reconnect_and_expiry(
    browser: Browser, server: LiveServer
) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    try:
        start(pg, server, _snap_power(POWER_ON))
        # Seed history so browser Back has an entry to pop
        pg.evaluate('location.hash = "#/queue"')
        expect(pg.locator("#view-queue")).to_be_visible()
        pg.evaluate('location.hash = "#/"')
        expect(pg.locator("#view-playlist")).to_be_visible()

        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=30
                )
            )
        )
        dialog = pg.locator("#power-countdown-dialog")
        live = pg.locator("#power-live")
        expect(dialog).to_be_visible()
        expect(live).to_have_text(
            "Shutting down computer in 30 seconds. Press Cancel shutdown to stop."
        )
        server.core.sent.clear()

        # Global shortcuts are suppressed while countdown modal is open
        pg.evaluate("document.activeElement?.blur()")
        for key in ("Space", "x", "/", "1", "2", "3", "d", "?"):
            pg.keyboard.press(key)
        nothing_sent(server, 0.15)
        expect(dialog).to_be_visible()
        assert pg.evaluate("location.hash") == "#/"
        expect(pg.locator("#search-row")).to_be_hidden()

        # Browser Back never passively dismisses countdown
        pg.go_back()
        pg.wait_for_timeout(150)
        expect(dialog).to_be_visible()

        # WS disconnect mid-countdown: modal stays open, Esc does NOT close or send
        server.core.state = _snap_power(
            e.PowerState(can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=12)
        )
        go_offline(pg, server)
        expect(dialog).to_be_visible()
        cancel_btn = pg.locator("#power-countdown-cancel")
        expect(cancel_btn).to_have_attribute("aria-disabled", "true")
        label = cancel_btn.get_attribute("aria-label") or ""
        assert label.endswith(", unavailable while offline")
        pg.keyboard.press("Escape")
        nothing_sent(server, 0.15)
        expect(dialog).to_be_visible()

        # WS reconnect mid-countdown: modal stays open with fresh seconds and re-enabled Cancel
        server.core.refuse = False
        pg.evaluate("window.dispatchEvent(new Event('online'))")
        expect(pg.locator("#shell")).to_have_attribute("data-link", "online")
        expect(dialog).to_be_visible()
        expect(pg.locator("#power-countdown-num")).to_have_text("12 s")
        assert cancel_btn.get_attribute("aria-disabled") is None

        # Natural expiry (12 -> 0 -> None): closes without spurious "Shutdown cancelled."
        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=0
                )
            )
        )
        expect(pg.locator("#power-countdown-num")).to_have_text("0 s")
        server.core.emit(e.PowerChanged(POWER_ON))
        expect(dialog).to_be_hidden()
        assert live.inner_text() != "Shutdown cancelled."

        # Remote cancel (10 -> None without clicking Web button): announces once
        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=10
                )
            )
        )
        expect(dialog).to_be_visible()
        server.core.emit(e.PowerChanged(POWER_ON))
        expect(dialog).to_be_hidden()
        expect(live).to_have_text("Shutdown cancelled.")
    finally:
        ctx.close()


def test_multi_client_sync_and_natural_finish_countdown_on_real_core(
    browser: Browser, tmp_path: Path
) -> None:
    tempspace.configure(tmp_path / "temp")
    power_adapter = FakePowerAdapter(can_shutdown_value=True)
    core = Core(tmp_path, power=power_adapter, shutdown_countdown_s=5)
    core.service.start()
    srv = RealCoreServer(core)
    ctx1 = browser.new_context(viewport={"width": 360, "height": 800})
    ctx2 = browser.new_context(viewport={"width": 1280, "height": 800})
    pg1 = ctx1.new_page()
    pg2 = ctx2.new_page()
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        sign_in(pg1, srv)  # type: ignore[arg-type]
        sign_in(pg2, srv)  # type: ignore[arg-type]

        # Arm from client 1 popover -> both clients sync header, armed banner, and More checkbox
        pg1.click("#power-btn")
        pg1.click("#power-after-switch")
        pg1.keyboard.press("Escape")
        for pg in (pg1, pg2):
            expect(pg.locator("#power-btn")).to_have_attribute("data-armed", "true")
            expect(pg.locator("#power-armed-banner")).to_be_visible()
            expect(pg.locator("#more-power-after")).to_have_attribute("aria-checked", "true")

        # Disarm from client 2 More menu -> both disarm
        pg2.click("#more-btn")
        pg2.click("#more-power-after")
        for pg in (pg1, pg2):
            expect(pg.locator("#power-armed-banner")).to_be_hidden()
            expect(pg.locator("#more-power-after")).to_have_attribute("aria-checked", "false")

        # Re-arm from client 2 More menu, disarm from client 1 armed banner
        pg2.click("#more-btn")
        pg2.click("#more-power-after")
        expect(pg1.locator("#power-armed-banner")).to_be_visible()
        pg1.click("#power-disarm")
        for pg in (pg1, pg2):
            expect(pg.locator("#power-armed-banner")).to_be_hidden()

        # Re-arm from client 1 popover, then natural FINISHED starts synced ticking countdown
        pg1.click("#power-btn")
        pg1.click("#power-after-switch")
        expect(pg2.locator("#power-armed-banner")).to_be_visible()
        pg1.keyboard.press("Escape")

        core.on_loop(core.adapter.simulate_end_of_media)
        for pg in (pg1, pg2):
            expect(pg.locator("#power-countdown-dialog")).to_be_visible(timeout=5000)
            expect(pg.locator("#power-armed-banner")).to_be_hidden()

        # Wait for at least one real tick down, then cancel from client 2
        wait(
            lambda: (
                core.snap.power.countdown_remaining_s is not None
                and core.snap.power.countdown_remaining_s <= 4
            ),
            seconds=4.0,
        )
        pg2.click("#power-countdown-cancel")
        for pg in (pg1, pg2):
            expect(pg.locator("#power-countdown-dialog")).to_be_hidden(timeout=5000)
            expect(pg.locator("#power-live")).to_have_text("Shutdown cancelled.")
        assert power_adapter.power_off_calls == 0
    finally:
        ctx1.close()
        ctx2.close()
        srv.stop()
        core.service.shutdown()


def test_glass_blur_cap_reduced_motion_and_strict_csp(browser: Browser, server: LiveServer) -> None:
    # 1. Selection bar + #power-popover: <= 3 blurred layers, zero nested blur, zero CSP errors
    ctx = browser.new_context(viewport={"width": 360, "height": 800})
    pg = ctx.new_page()
    problems: list[str] = []
    pg.add_init_script(
        "window.__csp = [];"
        "document.addEventListener('securitypolicyviolation', "
        "(ev) => window.__csp.push(ev.violatedDirective));"
    )

    def watch(msg: ConsoleMessage) -> None:
        expected = ("status of 401", "WebSocket", "net::ERR_")
        if msg.type == "error" and not any(tok in msg.text for tok in expected):
            problems.append(msg.text)

    pg.on("console", watch)
    pg.on("pageerror", lambda exc: problems.append(str(exc)))
    try:
        start(pg, server, _snap_power(POWER_ON))
        pg.locator('#view-playlist .list-actions button[aria-label="Select"]').click()
        expect(pg.locator("#view-playlist .selection-bar")).to_be_visible()
        pg.click("#power-btn")
        expect(pg.locator("#power-popover")).to_be_visible()
        blur_info = pg.evaluate(
            """() => {
            const visible = [...document.querySelectorAll("*")].filter((el) => {
              const cs = getComputedStyle(el);
              if (!cs.backdropFilter || cs.backdropFilter === "none") return false;
              const r = el.getBoundingClientRect();
              return r.width > 0 && r.height > 0 && cs.display !== "none"
                && cs.visibility !== "hidden";
            });
            const nested = visible.filter((el) => {
              for (let p = el.parentElement; p; p = p.parentElement) {
                const cs = getComputedStyle(p);
                if ((cs.backdropFilter && cs.backdropFilter !== "none")
                    || cs.filter !== "none" || Number(cs.opacity) < 1) return true;
              }
              return false;
            });
            return {
              count: visible.length,
              nested: nested.length,
              selBarBlur: getComputedStyle(
                document.querySelector("#view-playlist .selection-bar")
              ).backdropFilter,
            };
            }"""
        )
        assert blur_info["selBarBlur"] == "none"
        assert blur_info["count"] <= 3
        assert blur_info["nested"] == 0

        # Exercise every power state under strict CSP (popover, confirm, armed, countdown, unavail)
        pg.click("#power-now-btn")
        expect(pg.locator("#power-confirm-dialog")).to_be_visible()
        # Pressing Enter immediately triggers Cancel (initial focus), never PowerOffNow
        pg.keyboard.press("Enter")
        expect(pg.locator("#power-confirm-dialog")).to_be_hidden()
        nothing_sent(server, 0.1)

        server.core.emit(e.PowerChanged(POWER_ARMED))
        expect(pg.locator("#power-armed-banner")).to_be_visible()
        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=20
                )
            )
        )
        expect(pg.locator("#power-countdown-dialog")).to_be_visible()
        server.core.emit(e.PowerChanged(POWER_OFF))
        expect(pg.locator("#power-countdown-dialog")).to_be_hidden()
        pg.click("#power-btn")
        expect(pg.locator("#power-popover-unavailable")).to_be_visible()
        pg.keyboard.press("Escape")
        assert pg.evaluate("window.__csp") == []
        assert not problems
    finally:
        ctx.close()

    # 2. prefers-reduced-motion: reduce -> countdown progress fill has transition-property: none
    ctx_rm = browser.new_context(viewport={"width": 360, "height": 800}, reduced_motion="reduce")
    pg_rm = ctx_rm.new_page()
    try:
        start(pg_rm, server, _snap_power(POWER_ON))
        server.core.emit(
            e.PowerChanged(
                e.PowerState(
                    can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=25
                )
            )
        )
        expect(pg_rm.locator("#power-countdown-dialog")).to_be_visible()
        prop = pg_rm.evaluate(
            'getComputedStyle(document.querySelector(".power-progress__fill")).transitionProperty'
        )
        assert prop == "none"
    finally:
        ctx_rm.close()


@pytest.mark.parametrize(
    ("width", "height", "scheme"),
    [
        (360, 800, "dark"),
        (360, 800, "light"),
        (768, 1024, "dark"),
        (768, 1024, "light"),
        (1024, 800, "dark"),
        (1024, 800, "light"),
        (1280, 800, "dark"),
        (1280, 800, "light"),
    ],
)
def test_responsive_200_percent_text_and_popover_menu_clamping(
    browser: Browser, server: LiveServer, width: int, height: int, scheme: str
) -> None:
    ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)  # type: ignore[arg-type]
    pg = ctx.new_page()
    try:
        start(
            pg,
            server,
            _snap_power(POWER_ARMED)
            if width >= 768
            else library(power=POWER_ARMED, state=e.PlayerState.IDLE, plan=None),
        )
        if width < 768:
            pg.evaluate('document.getElementById("player").dataset.detent = "mini"')
        big_text(pg)
        assert pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        pb = box(pg, "#power-btn")
        mb = box(pg, "#more-btn")
        assert pb["width"] >= 44 and pb["height"] >= 44
        assert pb["right"] <= mb["left"] + 1
        if width < 1024:
            assert box(pg, ".brand")["right"] <= pb["left"] + 1
        else:
            assert box(pg, "#device-card")["right"] <= box(pg, "#search-btn")["left"] + 1

        # Popover clamps within viewport width (<= 312px and within 0..width)
        pg.click("#power-btn")
        expect(pg.locator("#power-popover")).to_be_visible()
        pop = box(pg, "#power-popover")
        assert pop["width"] <= 312.5
        assert pop["left"] >= -0.5 and pop["right"] <= width + 0.5
        pg.keyboard.press("Escape")

        # More menu scrolls vertically instead of clipping past viewport bottom
        pg.click("#more-btn")
        expect(pg.locator("#more-menu")).to_be_visible()
        mm = box(pg, "#more-menu")
        assert mm["bottom"] <= height + 1
        assert pg.evaluate('getComputedStyle(document.getElementById("more-menu")).overflowY') in (
            "auto",
            "scroll",
        )
        pg.keyboard.press("Escape")
    finally:
        ctx.close()


def test_exact_copy_table_and_danger_classes_match_spec(page: Page, server: LiveServer) -> None:
    start(page, server, _snap_power(POWER_ON))
    # Popover & More menu exact copy (section 5)
    page.click("#more-btn")
    expect(page.locator("#computer-label")).to_have_text("Computer")
    expect(page.locator("#more-power-after .menu__item-label")).to_have_text(
        "Shut down after current file"
    )
    expect(page.locator("#more-power-now")).to_have_text("Shut down computer now...")
    expect(page.locator("#more-power-now")).to_have_class("menu__item menu__item--danger")
    page.keyboard.press("Escape")

    page.click("#power-btn")
    expect(page.locator("#power-popover-title")).to_have_text("Computer power")
    expect(page.locator(".power-popover__toggle-label")).to_have_text(
        "Shut down after current file"
    )
    expect(page.locator("#power-after-cap")).to_have_text(
        "Turns off this computer when the current file finishes."
    )
    expect(page.locator("#power-now-btn")).to_have_text("Shut down computer now...")
    page.keyboard.press("Escape")

    # Armed slim bar exact copy
    server.core.emit(e.PowerChanged(POWER_ARMED))
    expect(page.locator(".power-armed__text")).to_have_text("Shut down after current file")
    expect(page.locator("#power-disarm")).to_have_text("Turn off")
    expect(page.locator("#power-disarm")).to_have_attribute(
        "aria-label", "Cancel shutdown after current file"
    )

    # Popover width clamps to 100vw - 32px on 320px viewport
    page.set_viewport_size({"width": 320, "height": 800})
    page.click("#power-btn")
    pop320 = box(page, "#power-popover")
    assert pop320["width"] <= 289.0
    assert pop320["left"] >= 0 and pop320["right"] <= 320.5
    page.keyboard.press("Escape")

    # Danger classes on Playlist More menu Clear playlist and Row sheet Remove
    page.locator("#view-playlist .list-actions button[aria-label='More']").click()
    clear_item = page.locator('.list-menu[aria-label="More"] button', has_text="Clear playlist")
    expect(clear_item).to_have_class("menu__item menu__item--danger")
    page.keyboard.press("Escape")

    page.locator("#view-playlist .row").first.locator(".row__more").click()
    remove_item = page.locator("#row-sheet button", has_text="Remove")
    expect(remove_item).to_have_class("menu__item menu__item--danger")
    page.keyboard.press("Escape")
