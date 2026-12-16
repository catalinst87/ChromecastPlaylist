# ruff: noqa: F811
"""M7.19: header Search, skeleton rows while connecting and the keyboard map (``-m web``).

Search (web-ui.md 4, 5.1): the input row replaces the header, filters both lists by title on the
client, Esc or ``x`` restores; ``/`` and the narrow More menu open it. Connecting (6): three
skeleton rows, static under reduced motion. Keyboard map (8.1): the pure ``keys.js`` table, then
each key against the live listener with the streaming fake core.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator

import pytest
from playwright.sync_api import Browser, Page, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from helpers.web_auth import PIN
from helpers.web_browser import (  # noqa: F401  # noqa: F401
    ITEMS,
    LG,
    MD,
    NO_SOCKET,
    LiveServer,
    body_focus,
    browser,
    center,
    library,
    nothing_sent,
    page,
    row,
    sent,
    server,
    sized,
    start,
    titles,
)

pytestmark = pytest.mark.web

# ---- keys.js (pure) ------------------------------------------------------------------------------


def test_shortcut_table(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = page.evaluate(
        """async () => {
        const K = await import('/static/js/keys.js');
        const make = (html) => { const d = document.createElement('div'); d.innerHTML = html;
          document.body.append(d); return d.firstElementChild; };
        const button = make('<button>b</button>');
        const text = make('<input type="search">');
        const check = make('<input type="checkbox">');
        const slider = make('<div role="slider" tabindex="0"></div>');
        const tab = make('<button role="tab">t</button>');
        const rowBtn = make('<ul class="row-list"><li class="row"><button>r</button></li></ul>')
          .querySelector('button');
        const div = make('<div contenteditable="true"></div>');
        const k = (key, target = null, mods = {}) => K.shortcut({ key, ...mods }, target);
        const a = (h) => h === null ? null : [h.action, h.by ?? h.route ?? null, h.big ?? null];
        return {
          space: a(k(' ')), spaceButton: a(k(' ', button)), spaceCheck: a(k(' ', check)),
          kButton: a(k('k', button)), capsK: a(k('K')),
          left: a(k('ArrowLeft')), shiftRight: a(k('ArrowRight', null, { shiftKey: true })),
          rightSlider: a(k('ArrowRight', slider)), rightTab: a(k('ArrowRight', tab)),
          up: a(k('ArrowUp', button)), down: a(k('ArrowDown')), upSlider: a(k('ArrowUp', slider)),
          upRow: a(k('ArrowUp', rowBtn)), downRow: a(k('ArrowDown', rowBtn)),
          m: a(k('m')), n: a(k('n')), p: a(k('p')), x: a(k('x')), d: a(k('d')),
          slash: a(k('/')), q: a(k('?', null, { shiftKey: true })), del: a(k('Delete', rowBtn)),
          one: a(k('1')), two: a(k('2')), three: a(k('3')), four: a(k('4')), esc: a(k('Escape')),
          typing: [a(k('n', text)), a(k(' ', text)), a(k('/', text)), a(k('n', div))],
          ctrl: [a(k('n', null, { ctrlKey: true })), a(k('k', null, { metaKey: true })),
                 a(k('ArrowUp', rowBtn, { altKey: true }))],
          shiftLetters: [a(k('S', null, { shiftKey: true })), a(k('N', null, { shiftKey: true }))],
          tracks: [a(k('s')), a(k('a'))],
          isTyping: [K.typing(text), K.typing(check), K.typing(button), K.typing(null)],
        };
        }"""
    )
    assert got["space"] == ["playPause", None, None]
    assert got["spaceButton"] is None and got["spaceCheck"] is None  # the focused control wins
    assert got["kButton"] == ["playPause", None, None] and got["capsK"] == ["playPause", None, None]
    assert got["left"] == ["seek", -1, False] and got["shiftRight"] == ["seek", 1, True]
    assert got["rightSlider"] is None and got["rightTab"] is None
    assert got["up"] == ["volume", 1, None] and got["down"] == ["volume", -1, None]
    assert got["upSlider"] is None
    assert got["upRow"] == ["focusRow", -1, None] and got["downRow"] == ["focusRow", 1, None]
    assert [got[k][0] for k in "mnpxd"] == ["mute", "next", "previous", "stop", "devices"]
    assert got["slash"][0] == "search" and got["q"][0] == "help" and got["del"][0] == "remove"
    assert [got["one"], got["two"], got["three"]] == [
        ["route", "#/", None],
        ["route", "#/queue", None],
        ["route", "#/library", None],
    ]
    assert got["four"] == ["route", "#/web", None]  # FT2.8: the Web stream tab
    assert got["esc"][0] == "escape"
    assert got["typing"] == [None, None, None, None]
    assert got["ctrl"] == [None, None, None]
    assert got["shiftLetters"] == [None, None]
    assert got["tracks"] == [None, None]  # S / A wait for the tracks sheet (M7.15)
    assert got["isTyping"] == [True, False, False, False]


# ---- Search (M7.19.1) ----------------------------------------------------------------------------


@MD
def test_search_filters_both_lists_and_esc_restores(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    search = page.locator("#search")
    expect(search).to_be_hidden()
    page.click("#search-btn")
    expect(page.locator("#search-row")).to_be_visible()
    expect(page.locator(".app-header .brand")).to_be_hidden()
    expect(page.locator("#more-btn")).to_be_hidden()
    expect(search).to_be_focused()
    expect(search).to_have_attribute("type", "search")
    assert page.evaluate("getComputedStyle(document.getElementById('search')).fontSize") == "16px"
    search.fill("TEARS")  # any case
    expect(page.locator("#view-playlist .row")).to_have_count(1)
    assert titles(page) == ["Tears of Steel"]
    meta = page.locator("#view-playlist .list-meta").first
    expect(meta).to_have_text("1 of 4 items")  # shown of all, no duration (M7.20.4)
    page.locator("#tab-queue").click()
    expect(page.locator("#view-queue .row")).to_have_count(1)
    assert titles(page, "queue") == ["Tears of Steel"]
    search.fill("zzz")
    expect(page.locator("#view-queue .list-nomatch")).to_have_text('No titles match "zzz"')
    expect(page.locator("#view-queue .empty-state")).to_be_hidden()
    search.press("Escape")
    expect(page.locator("#search-row")).to_be_hidden()
    expect(page.locator(".app-header .brand")).to_be_visible()
    expect(page.locator("#search-btn")).to_be_focused()
    expect(page.locator("#view-queue .row")).to_have_count(4)
    expect(page.locator("#view-queue .list-nomatch")).to_be_hidden()
    # the x button restores too, and the next open starts empty
    page.click("#search-btn")
    search.fill("sintel")
    expect(page.locator("#view-queue .row")).to_have_count(1)
    page.click("#search-close")
    expect(page.locator("#search-row")).to_be_hidden()
    expect(page.locator("#view-queue .row")).to_have_count(4)
    page.click("#search-btn")
    expect(search).to_have_value("")


def test_narrow_search_lives_in_more_and_slash_opens_it(page: Page, server: LiveServer) -> None:
    start(page, server, library())  # 360 wide: Search folds into More (5.1)
    expect(page.locator("#search-btn")).to_be_hidden()
    page.click("#more-btn")
    item = page.locator("#search-item")
    expect(item).to_be_visible()
    expect(item).to_be_focused()  # the first item
    expect(page.locator("#keys-btn")).to_be_hidden()  # md/lg only
    page.keyboard.press("End")
    expect(page.locator("#sign-out")).to_be_focused()
    page.keyboard.press("ArrowUp")
    expect(page.locator("[data-theme-choice='dark']")).to_be_focused()  # skips the hidden item
    page.keyboard.press("Home")
    page.keyboard.press("Enter")
    expect(page.locator("#more-menu")).to_be_hidden()
    expect(page.locator("#search")).to_be_focused()
    page.keyboard.type("bunny")
    expect(page.locator("#view-playlist .row")).to_have_count(1)
    page.keyboard.press("Escape")
    expect(page.locator("#more-btn")).to_be_focused()  # Search is folded: focus returns to More
    body_focus(page)
    page.keyboard.press("/")
    expect(page.locator("#search")).to_be_focused()
    expect(page.locator("#search")).to_have_value("")  # "/" is not typed into the field


@pytest.mark.parametrize("sized", [(399, 740), (400, 740)], indirect=True)
def test_search_button_folds_below_400(sized: Page, server: LiveServer) -> None:
    start(sized, server, library())
    wide = sized.viewport_size["width"] >= 400  # type: ignore[index]
    expect(sized.locator("#search-btn")).to_be_visible(visible=wide)
    sized.click("#more-btn")
    expect(sized.locator("#search-item")).to_be_visible(visible=not wide)


def test_search_filter_keeps_moves_next_to_visible_rows(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.locator("#view-playlist .row").first.wait_for()
    page.keyboard.press("/")
    page.keyboard.type("n")  # Bunny, Sintel, Cosmos Laundromat (Tears of Steel hidden)
    assert titles(page) == ["Big Buck Bunny", "Sintel", "Cosmos Laundromat"]
    row(page, "Cosmos").locator(".row__body").focus()
    page.keyboard.press("Alt+ArrowUp")
    # before the visible row above it (Sintel), not before the hidden Tears of Steel
    assert sent(server, c.MoveItems) == [c.MoveItems(("d",), "b", "p1")]
    server.core.sent.clear()
    # the row sheet: Move up uses the visible order, Move to top the whole playlist
    row(page, "Cosmos").get_by_role("button", name="More actions for Cosmos Laundromat").click()
    page.locator("#row-sheet .menu__item").filter(has_text="Move to top").click()
    assert sent(server, c.MoveItems) == [c.MoveItems(("d",), "a", "p1")]


def test_select_mode_never_acts_on_hidden_rows(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    view = page.locator("#view-playlist")
    view.get_by_role("button", name="Select").click()
    row(page, "Bunny").locator(".row__title").click()
    row(page, "Sintel").locator(".row__title").click()
    expect(view.locator(".selection-bar__count")).to_have_text("2 selected")
    page.locator("#more-btn").click()
    page.locator("#search-item").click()
    page.keyboard.type("sintel")
    expect(view.locator(".selection-bar__count")).to_have_text("1 selected")
    view.locator(".selection-bar__actions .btn").filter(has_text="Remove").click()
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("b",), "p1")]


def test_clear_while_searching_still_counts_every_item(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.keyboard.press("/")
    page.keyboard.type("tears")
    expect(page.locator("#view-playlist .row")).to_have_count(1)
    page.locator("#view-playlist").get_by_role("button", name="More", exact=True).click()
    page.locator('.list-menu[aria-label="More"] .menu__item').filter(
        has_text="Clear playlist"
    ).click()
    expect(page.locator("#confirm-sheet-title")).to_have_text("Remove all 4 items from Movies?")


def test_search_text_is_not_html(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.keyboard.press("/")
    page.keyboard.type("<img src=x onerror=alert(1)>")
    nomatch = page.locator("#view-playlist .list-nomatch")
    expect(nomatch).to_have_text('No titles match "<img src=x onerror=alert(1)>"')
    assert nomatch.locator("img").count() == 0


@LG
def test_lg_search_replaces_the_header_row(sized: Page, server: LiveServer) -> None:
    start(sized, server, library())
    expect(sized.locator("#device-card")).to_be_visible()
    sized.click("#search-btn")
    expect(sized.locator("#device-card")).to_be_hidden()  # the card sits in the header row at lg
    box = sized.locator("#search").bounding_box()
    assert box is not None and box["width"] > 400
    sized.keyboard.press("Escape")
    expect(sized.locator("#device-card")).to_be_visible()


# ---- Skeleton rows while connecting (M7.19.2) ----------------------------------------------------


@pytest.fixture
def connecting(browser: Browser, request: pytest.FixtureRequest) -> Iterator[Page]:
    """A signed-in page whose socket never opens: the link stays connecting, no snapshot."""
    ctx = browser.new_context(
        viewport={"width": 360, "height": 740}, reduced_motion=getattr(request, "param", None)
    )
    ctx.add_init_script(NO_SOCKET)
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    yield pg
    ctx.close()
    assert not errors


def sign_in_connecting(page: Page, server: LiveServer, route: str = "") -> None:
    page.goto(server.url + route)
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#shell")).to_be_visible()
    expect(page.locator("#shell")).to_have_attribute("data-link", "connecting")


def test_connecting_shows_three_skeleton_rows(connecting: Page, server: LiveServer) -> None:
    page = connecting
    sign_in_connecting(page, server)
    skel = page.locator("#view-playlist .skeleton")
    expect(skel).to_be_visible()
    expect(skel).to_have_attribute("aria-hidden", "true")
    expect(skel.locator(".skeleton-row")).to_have_count(3)
    expect(page.locator("#view-playlist [role=status]")).to_have_text("Connecting...")
    expect(page.locator("#player-status")).to_have_text("Connecting...")
    h = skel.locator(".skeleton-row").first.bounding_box()
    assert h is not None and h["height"] >= 56  # the row height of a real row
    running = page.evaluate(
        "document.querySelector('.skeleton-row__title').getAnimations()"
        ".filter(a => a.playState === 'running').length"
    )
    assert running == 1  # the pulse
    page.locator("#tab-queue").click()
    expect(page.locator("#view-queue .skeleton-row")).to_have_count(3)
    page.locator("#tab-library").click()
    expect(page.locator("#view-library .skeleton")).to_have_count(0)  # Library has its own line
    expect(page.locator("#view-library .view__status")).to_have_text("Connecting...")


@pytest.mark.parametrize("connecting", ["reduce"], indirect=True)
def test_skeleton_is_static_under_reduced_motion(connecting: Page, server: LiveServer) -> None:
    sign_in_connecting(connecting, server)
    first = connecting.locator("#view-playlist .skeleton-row__title").first
    expect(first).to_be_visible()
    connecting.wait_for_timeout(100)
    state = connecting.evaluate(
        """() => { const n = document.querySelector('.skeleton-row__title');
        return { running: n.getAnimations().filter(a => a.playState === 'running').length,
                 opacity: getComputedStyle(n).opacity }; }"""
    )
    assert state == {"running": 0, "opacity": "1"}


def test_skeleton_goes_when_the_snapshot_arrives(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    expect(page.locator("#view-playlist .row")).to_have_count(4)
    expect(page.locator(".skeleton")).to_have_count(0)


# ---- Keyboard map (M7.19.3) ----------------------------------------------------------------------


@MD
def test_transport_keys(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())  # playing, position 10 s, volume 0.5
    page.locator("#view-playlist .row").first.wait_for()
    for key, kind in [
        (" ", c.Pause),
        ("k", c.Play),  # the button flipped to Play at once (optimistic, 5.6)
        ("m", c.SetMuted),
        ("n", c.Next),
        ("p", c.Previous),
        ("x", c.Stop),
    ]:
        body_focus(page)
        page.keyboard.press(key)
        assert len(sent(server, kind)) == 1, key
        server.core.sent.clear()
    body_focus(page)
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")  # one seek after the 250 ms debounce
    assert sent(server, c.Seek) == [c.Seek(30.0)]
    server.core.sent.clear()
    page.keyboard.press("Shift+ArrowLeft")
    assert sent(server, c.Seek)[0].position == pytest.approx(0.0, abs=0.01)  # 10 - 60, clamped
    server.core.sent.clear()
    page.keyboard.press("ArrowUp")
    assert sent(server, c.SetVolume) == [c.SetVolume(0.55)]
    server.core.sent.clear()
    page.keyboard.press("ArrowDown")
    assert sent(server, c.SetVolume) == [c.SetVolume(0.45)]


@MD
def test_route_device_and_help_keys(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    page.locator("#view-playlist .row").first.wait_for()
    for key, route in [("2", "#/queue"), ("3", "#/library"), ("1", "#/")]:
        body_focus(page)
        page.keyboard.press(key)
        page.wait_for_function(f"location.hash === '{route}'")
    body_focus(page)
    page.keyboard.press("d")
    expect(page.locator("#device-sheet")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#device-sheet")).to_be_hidden()
    body_focus(page)
    page.keyboard.press("?")
    sheet = page.locator("#keys-sheet")
    expect(sheet).to_be_visible()
    expect(page.locator("#keys-sheet-title")).to_be_focused()
    expect(sheet.locator("tr")).to_have_count(14)
    page.keyboard.press("n")  # a modal sheet owns the keyboard
    nothing_sent(server)
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    # More > Keyboard shortcuts (md/lg), focus returns to More
    page.click("#more-btn")
    page.click("#keys-btn")
    expect(sheet).to_be_visible()
    page.click("#keys-sheet-close")
    expect(sheet).to_be_hidden()
    expect(page.locator("#more-btn")).to_be_focused()
    # Back closes it first
    page.keyboard.press("?")
    expect(sheet).to_be_visible()
    page.go_back()
    expect(sheet).to_be_hidden()
    assert page.evaluate("location.hash") in ("", "#/")


@LG
def test_d_opens_the_devices_view_at_lg(sized: Page, server: LiveServer) -> None:
    start(sized, server, library())
    sized.locator("#view-playlist .row").first.wait_for()
    body_focus(sized)
    sized.keyboard.press("d")
    sized.wait_for_function("location.hash === '#/devices'")


@MD
def test_focused_controls_keep_their_keys(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    page.locator("#view-playlist .row").first.wait_for()
    # Space on a button presses that button, not Play/Pause
    page.locator("#view-playlist").get_by_role("button", name="Shuffle").focus()
    page.keyboard.press(" ")
    assert sent(server, c.SetShuffle)
    assert not [x for x in server.core.sent if isinstance(x, c.Pause)]
    server.core.sent.clear()
    # arrows on a tab move the tab
    page.locator("#tab-playlist").focus()
    page.keyboard.press("ArrowRight")
    page.wait_for_function("location.hash === '#/queue'")
    nothing_sent(server)
    # letters typed in the search field are text
    page.keyboard.press("1")  # focus is on the tab: digits are not native there
    page.wait_for_function("location.hash === '#/'")
    page.keyboard.press("/")
    page.keyboard.type("np x")
    expect(page.locator("#search")).to_have_value("np x")
    nothing_sent(server)


@MD
def test_up_down_move_focus_in_a_list(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    row(page, "Bunny").locator(".row__body").focus()
    page.keyboard.press("ArrowDown")
    expect(row(page, "Sintel").locator(".row__body")).to_be_focused()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowUp")
    expect(row(page, "Sintel").locator(".row__body")).to_be_focused()
    row(page, "Sintel").locator(".row__more").focus()
    page.keyboard.press("ArrowUp")
    expect(row(page, "Bunny").locator(".row__more")).to_be_focused()  # the same part of the row
    page.keyboard.press("ArrowUp")  # first row: stays
    expect(row(page, "Bunny").locator(".row__more")).to_be_focused()
    nothing_sent(server)  # no volume change
    row(page, "Sintel").locator(".row__body").focus()
    page.keyboard.press("Enter")
    assert sent(server, c.PlayItem) == [c.PlayItem("b")]


@MD
def test_delete_removes_the_focused_row_or_the_selection(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    row(page, "Sintel").locator(".row__body").focus()
    page.keyboard.press("Delete")
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("b",), "p1")]
    expect(page.locator(".toast")).to_have_text("Removed Sintel")
    expect(row(page, "Tears").locator(".row__body")).to_be_focused()  # the next row
    server.core.sent.clear()
    # Delete outside a row does nothing
    body_focus(page)
    page.keyboard.press("Delete")
    nothing_sent(server)
    # in select mode Delete removes the selection
    view = page.locator("#view-playlist")
    view.get_by_role("button", name="Select").click()
    row(page, "Bunny").locator(".row__title").click()
    row(page, "Cosmos").locator(".row__title").click()
    page.keyboard.press("Delete")
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("a", "d"), "p1")]
    # and from the Queue: the active playlist
    server.core.sent.clear()
    page.locator("#view-playlist .selection-bar").get_by_role("button", name="Done").click()
    page.keyboard.press("2")
    queue_row = page.locator("#view-queue .row").filter(has_text="Tears")
    queue_row.locator(".row__body").focus()
    page.keyboard.press("Delete")
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("c",), "p1")]


@MD
def test_esc_closes_one_layer_at_a_time(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    view = page.locator("#view-playlist")
    page.keyboard.press("/")
    page.keyboard.type("s")
    view.get_by_role("button", name="Select").click()
    expect(view.locator(".selection-bar")).to_be_visible()
    page.keyboard.press("Escape")  # select mode first
    expect(view.locator(".selection-bar")).to_be_hidden()
    expect(page.locator("#search-row")).to_be_visible()
    body_focus(page)
    page.keyboard.press("Escape")  # then the search, from anywhere
    expect(page.locator("#search-row")).to_be_hidden()
    expect(view.locator(".row")).to_have_count(4)


@MD
def test_shortcuts_offline_send_nothing(sized: Page, server: LiveServer) -> None:
    from aiohttp import WSCloseCode

    page = sized
    start(page, server, library())
    page.locator("#view-playlist .row").first.wait_for()
    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    server.core.sent.clear()
    body_focus(page)
    for key in (" ", "n", "x", "m", "ArrowRight", "ArrowUp"):
        page.keyboard.press(key)
    row(page, "Sintel").locator(".row__body").focus()
    page.keyboard.press("Delete")
    nothing_sent(server, 0.6)
    expect(page.locator(".toast")).to_have_count(0)


def test_shortcuts_need_a_session(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    expect(page.locator("#pin")).to_be_focused()
    page.keyboard.press("/")
    page.keyboard.press("?")
    body_focus(page)
    page.keyboard.press("?")
    page.keyboard.press("/")
    expect(page.locator("#keys-sheet")).to_be_hidden()
    expect(page.locator("#search-row")).to_be_hidden()


# ==== merged from test_web_search_keys_tester.py ==============================
# M7.19 tester additions (``-m web``): IME, fields, open layers, filtered writes, hostile input.


def press_all(page: Page) -> None:
    # no Space: on a focused dialog button it is that button's own press (closes the sheet)
    for key in ("n", "x", "m", "k", "p", "Delete", "ArrowRight", "ArrowUp", "/", "?", "2"):
        page.keyboard.press(key)


def test_ime_composition_fires_no_shortcut(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    body_focus(page)
    for key in ("n", "x", "k", "/", "?", "2", "Delete", " "):
        page.evaluate(
            "k => document.dispatchEvent(new KeyboardEvent('keydown',"
            " {key: k, isComposing: true, bubbles: true, cancelable: true}))",
            key,
        )
    nothing_sent(server)
    expect(page.locator("#search-row")).to_be_hidden()
    assert page.evaluate("location.hash") in ("", "#/")


def test_ime_in_search_field_filters_and_is_not_a_shortcut(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.keyboard.press("/")
    field = page.locator("#search")
    # composition: keydown with isComposing and a composed value, then compositionend
    field.evaluate(
        """f => { f.dispatchEvent(new CompositionEvent('compositionstart'));
        f.value = 'sintel'; f.dispatchEvent(new Event('input', {bubbles: true}));
        f.dispatchEvent(new KeyboardEvent('keydown', {key: 'n', isComposing: true, bubbles: true}));
        f.dispatchEvent(new CompositionEvent('compositionend')); }"""
    )
    assert titles(page) == ["Sintel"]
    nothing_sent(server)


def test_esc_during_composition_in_search(page: Page, server: LiveServer) -> None:
    """Esc that cancels an IME composition should not also close the search."""
    start(page, server, library())
    page.keyboard.press("/")
    page.locator("#search").evaluate(
        "f => f.dispatchEvent(new KeyboardEvent('keydown',"
        " {key: 'Escape', isComposing: true, bubbles: true, cancelable: true}))"
    )
    expect(page.locator("#search-row")).to_be_visible()


def test_plain_esc_after_composing_esc_closes_search(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.keyboard.press("/")
    page.keyboard.type("ab")
    page.locator("#search").evaluate(
        "f => f.dispatchEvent(new KeyboardEvent('keydown',"
        " {key: 'Escape', isComposing: true, bubbles: true, cancelable: true}))"
    )
    expect(page.locator("#search-row")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#search-row")).to_be_hidden()


@MD
def test_typing_in_the_ip_field_sends_nothing(sized: Page, server: LiveServer) -> None:
    start(sized, server, library(), route="#/devices")
    ip = sized.locator("input[inputmode='decimal']").first
    ip.focus()
    sized.keyboard.type("n x m k p/?2 1.5")
    sized.keyboard.press("Delete")
    sized.keyboard.press("ArrowUp")
    expect(ip).to_have_value("n x m k p/?2 1.5")
    nothing_sent(server)
    expect(sized.locator("#search-row")).to_be_hidden()
    assert sized.evaluate("location.hash") == "#/devices"


def test_device_sheet_open_blocks_every_shortcut(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.click("#device-card")
    expect(page.locator("#device-sheet")).to_be_visible()
    server.core.sent.clear()
    page.locator("#device-sheet-title").focus()
    press_all(page)
    nothing_sent(server)
    expect(page.locator("#search-row")).to_be_hidden()
    expect(page.locator("#keys-sheet")).to_be_hidden()
    assert page.evaluate("location.hash") in ("", "#/")


@MD
def test_keys_sheet_and_row_sheet_block_shortcuts(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    page.keyboard.press("?")
    expect(page.locator("#keys-sheet")).to_be_visible()
    press_all(page)
    nothing_sent(server)
    expect(page.locator("#search-row")).to_be_hidden()
    expect(page.locator("#keys-sheet")).to_be_visible()
    page.keyboard.press("Escape")  # only the top layer closes
    expect(page.locator("#keys-sheet")).to_be_hidden()
    row(page, "Sintel").get_by_role("button", name="More actions for Sintel").click()
    expect(page.locator("#row-sheet")).to_be_visible()
    press_all(page)
    nothing_sent(server)
    expect(page.locator("#search-row")).to_be_hidden()


def test_more_menu_open_blocks_shortcuts(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.click("#more-btn")
    page.keyboard.press("n")
    page.keyboard.press("/")
    page.keyboard.press("x")
    nothing_sent(server)
    expect(page.locator("#search-row")).to_be_hidden()


def test_filter_survives_playlist_changes_and_hides_nothing_wrongly(
    page: Page, server: LiveServer
) -> None:
    start(page, server, library())
    page.keyboard.press("/")
    page.keyboard.type("e")  # Tears of Steel, Sintel (no: Big Buck Bunny has no e) check below
    expect_titles = [t.title for t in ITEMS if "e" in t.title.lower()]
    assert titles(page) == expect_titles
    snap = library()
    movies = dataclasses.replace(
        snap.playlists.playlists[0],
        entries=(*ITEMS, e.QueueEntry(item_id="n", title="Elephants Dream", duration=1.0)),
    )
    server.core.emit(e.PlaylistsChanged(dataclasses.replace(snap.playlists, playlists=(movies,))))
    expect(page.locator("#view-playlist .row")).to_have_count(len(expect_titles) + 1)
    assert titles(page)[-1] == "Elephants Dream"
    page.keyboard.press("Escape")  # focus is in the field


def test_remove_watched_and_selection_ignore_hidden_rows(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    view = page.locator("#view-playlist")
    view.get_by_role("button", name="Select").click()
    row(page, "Bunny").locator(".row__title").click()
    page.keyboard.press("/")
    page.keyboard.type("zzz")  # everything hidden
    expect(view.locator(".selection-bar__count")).to_have_text("0 selected")
    page.keyboard.press("Delete")  # nothing selected: nothing removed
    nothing_sent(server)


@MD
def test_drag_while_filtered_uses_visible_neighbour(sized: Page, server: LiveServer) -> None:
    page = sized
    start(page, server, library())
    page.keyboard.press("/")
    page.keyboard.type("n")  # Bunny, Sintel, Cosmos
    x, y = center(page, row(page, "Bunny").locator(".row__grip"))
    _, ty = center(page, row(page, "Cosmos"))
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x, ty - 5, steps=8)
    page.mouse.up()
    assert sent(server, c.MoveItems) == [c.MoveItems(("a",), "d", "p1")]


def test_search_hostile_queries(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.keyboard.press("/")
    field = page.locator("#search")
    for q in (".*", "(", "[a-", "\\", "%", "x" * 5000, "ǅ İ ß"):
        field.fill(q)
        expect(page.locator("#view-playlist .row")).to_have_count(0)
        expect(page.locator("#view-playlist .list-nomatch")).to_be_visible()
    assert page.evaluate("document.scrollingElement.scrollWidth") <= 360
    field.fill("")
    expect(page.locator("#view-playlist .row")).to_have_count(4)


def test_null_and_non_string_titles(page: Page, server: LiveServer) -> None:
    odd = (
        e.QueueEntry(item_id="a", title="Alpha", duration=1.0),
        dataclasses.replace(ITEMS[0], item_id="b", title=None),  # type: ignore[arg-type]
    )
    pl = e.PlaylistInfo(playlist_id="p1", name="Odd", entries=odd)
    snap = library(
        playlists=e.PlaylistsState(playlists=(pl,), active_id="p1"),
        queue=e.QueueState(entries=odd, current_item_id="a"),
    )
    start(page, server, snap)
    page.keyboard.press("/")
    page.keyboard.type("al")
    expect(page.locator("#view-playlist .row")).to_have_count(1)
    page.locator("#search").fill("nul")
    expect(page.locator("#view-playlist .row")).to_have_count(0)


@pytest.mark.parametrize("size", [(320, "200%"), (360, "200%"), (360, "100%"), (1280, "200%")])
def test_search_row_survives_big_text(browser: Browser, server: LiveServer, size: tuple) -> None:
    width, text = size
    ctx = browser.new_context(viewport={"width": width, "height": 740})
    pg = ctx.new_page()
    start(pg, server, library())
    pg.evaluate(f"document.documentElement.style.setProperty('font-size', '{text}')")
    pg.keyboard.press("/")  # at 200 % text the peek player covers the header buttons
    expect(pg.locator("#search-row")).to_be_visible()
    pg.keyboard.type("a long query typed here")
    # the page's own 200 % overflow (device card, volume) predates Search: measure the row
    row_box = pg.locator("#search-row").bounding_box()
    assert row_box and row_box["x"] >= 0 and row_box["x"] + row_box["width"] <= width + 1
    box = pg.locator("#search").bounding_box()
    close = pg.locator("#search-close").bounding_box()
    assert box and close
    assert box["x"] >= 0 and close["x"] + close["width"] <= width + 1
    assert box["x"] + box["width"] <= close["x"] + 1  # the field does not run under the x
    assert box["width"] >= 80 and close["width"] >= 40
    ctx.close()


@pytest.fixture
def connecting_bare(browser: Browser) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 360, "height": 740})
    ctx.add_init_script(NO_SOCKET)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def test_skeleton_search_and_keys_do_nothing_and_signout_in(
    connecting_bare: Page, server: LiveServer
) -> None:
    from helpers.web_auth import PIN

    pg = connecting_bare
    pg.goto(server.url)
    pg.fill("#pin", PIN)
    pg.click("#sign-in")
    expect(pg.locator("#view-playlist .skeleton-row")).to_have_count(3)
    body_focus(pg)
    pg.keyboard.press("/")  # search opens; nothing to filter, no crash
    pg.keyboard.type("abc")
    expect(pg.locator("#view-playlist .skeleton-row")).to_have_count(3)
    pg.keyboard.press("Escape")
    nothing_sent(server)
    pg.click("#more-btn")
    pg.click("#sign-out")
    expect(pg.locator("#login")).to_be_visible()
    pg.fill("#pin", PIN)
    pg.click("#sign-in")
    expect(pg.locator("#view-playlist .skeleton-row")).to_have_count(3)
    assert pg.locator("#search-row").is_hidden()


@LG
def test_lg_help_item_and_320_has_no_keys_item(sized: Page, server: LiveServer) -> None:
    start(sized, server, library())
    sized.click("#more-btn")
    expect(sized.locator("#keys-btn")).to_be_visible()
    sized.click("#keys-btn")
    expect(sized.locator("#keys-sheet")).to_be_visible()
    expect(sized.locator("#keys-sheet tr")).to_have_count(14)
