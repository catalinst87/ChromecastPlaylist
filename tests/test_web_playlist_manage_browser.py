# ruff: noqa: F811
"""M7.18: playlist management in the web remote, in a real browser (``-m web``).

Select mode and its selection bar, the Sort and Remove menus (buttons from md, the More menu
below), Remove watched and Clear playlist with its confirm, the playlist sheet's New / Rename /
Download M3U / Delete, the lg ``[+]`` tab and tab context menu, and the M7.13 leftovers ("Already
plays next", track chips only on a list of at least 30rem). Same live listener and streaming
fake core as the M7.13 tests.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.playlists import SortKey
from helpers.web_browser import (  # noqa: F401
    ITEMS,
    LiveServer,
    browser,
    go_offline,
    js,
    library,
    nothing_sent,
    open_sheet,
    page,
    row,
    sent,
    server,
    start,
    view,
)

pytestmark = pytest.mark.web


def bar(page: Page) -> Any:
    return view(page).locator(".selection-bar")


def bar_button(page: Page, name: str) -> Any:
    return bar(page).locator(".selection-bar__actions .btn").filter(has_text=name)


def menu_item(page: Page, menu: str, name: str) -> Any:
    return page.locator(f'.list-menu[aria-label="{menu}"]:not([hidden]) .menu__item').filter(
        has_text=name
    )


@pytest.fixture
def sized(browser: Browser, request: pytest.FixtureRequest) -> Iterator[Page]:
    width, height = request.param
    ctx = browser.new_context(viewport={"width": width, "height": height})
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    yield pg
    ctx.close()
    assert not errors


MD = pytest.mark.parametrize("sized", [(768, 1024)], indirect=True)
LG = pytest.mark.parametrize("sized", [(1280, 800)], indirect=True)


# ---- Pure helper ---------------------------------------------------------------------------------


def test_derived_selection_actions(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const E = (id) => ({ item_id: id, title: id, duration: 60 });
        const es = ['a', 'b', 'c', 'd'].map(E);
        const snap = { queue: { current_item_id: 'c' }, playlists: { active_id: 'p', playlists: [
          { playlist_id: 'p', shuffle: false, entries: es },
          { playlist_id: 'q', shuffle: false, entries: es }] } };
        const pick = (ids, pid = 'p') => {
          const r = D.selectionActions(snap, es, pid, ids);
          return Object.fromEntries(Object.entries(r).map(([k, v]) =>
            [k, v.command ? [v.command.type, v.command.item_ids, v.command.before ?? null]
                          : v.reason]));
        };
        return { none: pick([]), ab: pick(['b', 'a']), d: pick(['d']), cd: pick(['d', 'c']),
                 other: pick(['a'], 'q'), gone: pick(['zz']) };""",
    )
    off = {"next": "", "up": "", "down": "", "remove": ""}
    assert got["none"] == off and got["gone"] == off
    # selection order does not matter: the commands use the playlist's order
    assert got["ab"] == {
        "next": ["move_items", ["a", "b"], "d"],
        "up": "Already first",
        "down": ["move_items", ["a", "b"], "d"],
        "remove": ["remove_items", ["a", "b"], None],
    }
    assert got["d"]["next"] == "Already plays next"
    assert got["d"]["down"] == "Already last" and got["d"]["up"] == ["move_items", ["d"], "c"]
    assert got["cd"]["next"] == "Already plays next"  # only d moves: it already follows c
    assert got["other"]["next"] == "Only in the playlist that is playing"


# ---- Select mode (M7.18.1) -----------------------------------------------------------------------


def test_select_mode_toggles_rows_and_runs_the_bar(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    select = view(page).get_by_role("button", name="Select")
    select.click()
    expect(bar(page)).to_be_visible()
    expect(view(page).locator(".list-head")).to_be_hidden()
    expect(bar(page).locator(".selection-bar__count")).to_have_text("0 selected")
    expect(bar(page).get_by_role("button", name="Done")).to_be_focused()
    expect(row(page, "Bunny").locator(".row__check")).to_be_visible()
    for name in ("Play next", "Move up", "Move down", "Remove"):
        expect(bar_button(page, name)).to_have_attribute("aria-disabled", "true")
    # tapping a row body toggles it; nothing plays
    row(page, "Sintel").locator(".row__title").click()
    row(page, "Bunny").locator(".row__title").click()
    expect(bar(page).locator(".selection-bar__count")).to_have_text("2 selected")
    expect(row(page, "Bunny")).to_have_class(lambda_cls("row--selected"))
    expect(row(page, "Bunny").locator(".row__body")).to_have_attribute("aria-pressed", "true")
    expect(row(page, "Tears").locator(".row__body")).to_have_attribute("aria-pressed", "false")
    expect(row(page, "Bunny").locator(".row__check")).to_be_checked()
    assert not [x for x in server.core.sent if isinstance(x, c.PlayItem)]
    expect(bar_button(page, "Move up")).to_have_attribute("title", "Already first")
    bar_button(page, "Move up").click(force=True)
    nothing_sent(server)
    bar_button(page, "Play next").click()
    assert sent(server, c.MoveItems) == [c.MoveItems(("a", "b"), "d", "p1")]
    server.core.sent.clear()
    bar_button(page, "Move down").click()
    assert sent(server, c.MoveItems) == [c.MoveItems(("a", "b"), "d", "p1")]
    server.core.sent.clear()
    row(page, "Sintel").locator(".row__title").click()  # off again
    expect(bar(page).locator(".selection-bar__count")).to_have_text("1 selected")
    bar_button(page, "Remove").click()
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("a",), "p1")]
    expect(bar(page).locator(".selection-bar__count")).to_have_text("0 selected")
    bar(page).get_by_role("button", name="Done").click()
    expect(bar(page)).to_be_hidden()
    expect(select).to_be_focused()
    expect(row(page, "Bunny").locator(".row__check")).to_be_hidden()
    expect(row(page, "Bunny").locator(".row__body")).not_to_have_attribute("aria-pressed", "true")
    server.core.sent.clear()
    row(page, "Sintel").locator(".row__title").click()  # plays again
    assert sent(server, c.PlayItem) == [c.PlayItem("b")]


def lambda_cls(name: str) -> Any:
    import re

    return re.compile(rf"(^|\s){re.escape(name)}(\s|$)")


def test_select_mode_prunes_gone_items_and_leaves_when_empty(
    page: Page, server: LiveServer
) -> None:
    start(page, server, library())
    view(page).get_by_role("button", name="Select").click()
    row(page, "Sintel").locator(".row__title").click()
    row(page, "Tears").locator(".row__title").click()
    movies = library().playlists.playlists[0]
    without_b = dataclasses.replace(movies, entries=tuple(x for x in ITEMS if x.item_id != "b"))
    server.core.emit(
        e.PlaylistsChanged(dataclasses.replace(library().playlists, playlists=(without_b,)))
    )
    expect(bar(page).locator(".selection-bar__count")).to_have_text("1 selected")
    page.keyboard.press("Escape")  # Esc leaves select mode
    expect(bar(page)).to_be_hidden()
    view(page).get_by_role("button", name="Select").click()
    empty = dataclasses.replace(movies, entries=())
    server.core.emit(
        e.PlaylistsChanged(dataclasses.replace(library().playlists, playlists=(empty,)))
    )
    expect(bar(page)).to_be_hidden()
    expect(view(page).get_by_role("button", name="Select")).to_be_disabled()


def test_select_mode_in_another_playlist_and_on_switch(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    view(page).get_by_role("button", name="Select").click()
    page.keyboard.press("Escape")
    page.locator(".list-title__btn").click()
    page.locator("#playlist-sheet .playlist-choice").filter(has_text="Series").click()
    view(page).get_by_role("button", name="Select").click()
    row(page, "Elephants").locator(".row__title").click()
    expect(bar_button(page, "Play next")).to_have_attribute(
        "title", "Only in the playlist that is playing"
    )
    bar_button(page, "Remove").click()
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("x",), "p2")]
    # choosing another playlist leaves select mode
    bar(page).get_by_role("button", name="Done").click()
    view(page).get_by_role("button", name="Select").click()
    page.evaluate("document.querySelector('.list-title__btn').click()")
    page.locator("#playlist-sheet .playlist-choice").filter(has_text="Movies").click()
    expect(bar(page)).to_be_hidden()


def test_select_mode_offline_sends_nothing(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    view(page).get_by_role("button", name="Select").click()
    row(page, "Sintel").locator(".row__title").click()
    go_offline(page, server)
    expect(bar_button(page, "Remove")).to_have_attribute("aria-disabled", "true")
    bar_button(page, "Remove").click(force=True)
    bar_button(page, "Play next").click(force=True)
    nothing_sent(server)


# ---- Sort, dedupe, remove watched, clear (M7.18.2, M7.18.3) -------------------------------------


def test_more_menu_at_base_sorts_dedupes_and_removes(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    actions = view(page).locator(".list-actions")
    expect(actions.get_by_role("button", name="Sort")).to_be_hidden()
    expect(actions.get_by_role("button", name="Remove")).to_be_hidden()
    more = actions.get_by_role("button", name="More", exact=True)
    more.click()
    expect(more).to_have_attribute("aria-expanded", "true")
    expect(menu_item(page, "More", "By title")).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(menu_item(page, "More", "By file path")).to_be_focused()
    page.keyboard.press("Enter")
    assert sent(server, c.SortPlaylist) == [c.SortPlaylist(SortKey.PATH, "p1")]
    expect(more).to_be_focused()
    expect(more).to_have_attribute("aria-expanded", "false")
    server.core.sent.clear()
    for name, kind, want in [
        ("By title", c.SortPlaylist, c.SortPlaylist(SortKey.TITLE, "p1")),
        ("By duration", c.SortPlaylist, c.SortPlaylist(SortKey.DURATION, "p1")),
        ("Remove duplicates", c.DedupePlaylist, c.DedupePlaylist("p1")),
        ("Remove watched", c.RemoveWatched, c.RemoveWatched("p1")),
    ]:
        more.click()
        menu_item(page, "More", name).click()
        assert sent(server, kind) == [want]
        server.core.sent.clear()
    # Esc and a press outside close the menu without sending
    more.click()
    page.keyboard.press("Escape")
    expect(page.locator('.list-menu[aria-label="More"]')).to_be_hidden()
    expect(more).to_be_focused()
    more.click()
    page.mouse.click(10, 300)
    expect(page.locator('.list-menu[aria-label="More"]')).to_be_hidden()
    nothing_sent(server)


def test_clear_playlist_confirms_first(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    more = view(page).get_by_role("button", name="More", exact=True)
    more.click()
    menu_item(page, "More", "Clear playlist").click()
    confirm = page.locator("#confirm-sheet")
    expect(confirm).to_be_visible()
    expect(confirm).to_have_attribute("role", "alertdialog")
    expect(confirm.locator(".sheet__title")).to_have_text("Remove all 4 items from Movies?")
    expect(confirm.locator(".sheet__title")).to_be_focused()
    confirm.get_by_role("button", name="Cancel").click()
    expect(confirm).to_be_hidden()
    expect(more).to_be_focused()
    nothing_sent(server)
    more.click()
    menu_item(page, "More", "Clear playlist").click()
    page.go_back()  # Back closes the confirm
    expect(confirm).to_be_hidden()
    nothing_sent(server)
    more.click()
    menu_item(page, "More", "Clear playlist").click()
    confirm.get_by_role("button", name="Remove all").click()
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("a", "b", "c", "d"), "p1")]
    expect(confirm).to_be_hidden()


def test_clear_sends_only_the_counted_items_still_there(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    view(page).get_by_role("button", name="More", exact=True).click()
    menu_item(page, "More", "Clear playlist").click()
    movies = library().playlists.playlists[0]
    extra = e.QueueEntry(item_id="n", title="New one", duration=1.0)
    changed = dataclasses.replace(movies, entries=(ITEMS[0], ITEMS[2], extra))
    server.core.emit(
        e.PlaylistsChanged(dataclasses.replace(library().playlists, playlists=(changed,)))
    )
    page.locator("#confirm-sheet").get_by_role("button", name="Remove all").click()
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("a", "c"), "p1")]


@MD
def test_sort_and_remove_buttons_from_md(sized: Page, server: LiveServer) -> None:
    start(sized, server, library())
    actions = view(sized).locator(".list-actions")
    expect(actions.get_by_role("button", name="More", exact=True)).to_be_hidden()
    sort = actions.get_by_role("button", name="Sort")
    sort.click()
    items = sized.locator('.list-menu[aria-label="Sort"] .menu__item')
    expect(items).to_have_text(["By title", "By file path", "By duration", "Remove duplicates"])
    # the menu opens under its button, inside the viewport
    box, button = items.first.bounding_box(), sort.bounding_box()
    assert box is not None and button is not None and box["y"] > button["y"]
    menu_item(sized, "Sort", "Remove duplicates").click()
    assert sent(server, c.DedupePlaylist) == [c.DedupePlaylist("p1")]
    actions.get_by_role("button", name="Remove").click()
    items = sized.locator('.list-menu[aria-label="Remove"] .menu__item')
    expect(items).to_have_text(["Remove watched", "Clear playlist"])
    menu_item(sized, "Remove", "Clear playlist").click()
    expect(sized.locator("#confirm-sheet .sheet__title")).to_have_text(
        "Remove all 4 items from Movies?"
    )


def test_empty_playlist_disables_the_list_tools(page: Page, server: LiveServer) -> None:
    empty = e.PlaylistsState(playlists=(e.PlaylistInfo("p1", "Movies"),), active_id="p1")
    start(page, server, library(playlists=empty, queue=e.QueueState()))
    for name in ("Shuffle", "Select", "More"):
        expect(
            view(page).locator(".list-actions").get_by_role("button", name=name, exact=True)
        ).to_be_disabled()


def test_menus_offline_send_nothing(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    go_offline(page, server)
    view(page).get_by_role("button", name="More", exact=True).click()
    item = menu_item(page, "More", "Remove watched")
    expect(item).to_have_attribute("aria-disabled", "true")
    item.click(force=True)  # does nothing; the menu stays open
    menu_item(page, "More", "Clear playlist").click(force=True)
    expect(page.locator("#confirm-sheet")).to_be_hidden()
    nothing_sent(server)


# ---- Playlist sheet (M7.18.4) --------------------------------------------------------------------


def test_new_playlist_is_created_and_shown(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    sheet = open_sheet(page)
    field = sheet.get_by_label("Playlist name")
    expect(field).to_be_hidden()
    sheet.get_by_role("button", name="New playlist").click()
    expect(field).to_be_focused()
    expect(sheet.get_by_role("button", name="Save")).to_be_disabled()  # blank
    field.fill("   ")
    expect(sheet.get_by_role("button", name="Save")).to_be_disabled()
    field.fill("  Kids  ")
    server.core.created_id = "p3"  # the create reply names it (M7.21.4)
    field.press("Enter")
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist("Kids")]
    expect(field).to_be_hidden()  # the reply said ok
    expect(sheet.get_by_role("button", name="New playlist")).to_be_focused()
    kids = e.PlaylistInfo(playlist_id="p3", name="Kids")
    snap = library()
    server.core.emit(
        e.PlaylistsChanged(
            dataclasses.replace(snap.playlists, playlists=(*snap.playlists.playlists, kids))
        )
    )
    expect(sheet.locator(".playlist-choice").filter(has_text="Kids")).to_have_attribute(
        "aria-pressed", "true"
    )
    page.keyboard.press("Escape")
    expect(view(page).locator(".list-title")).to_have_text("Kids")
    expect(view(page).locator(".empty-state")).to_be_visible()


def test_rename_refused_keeps_the_field_open(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    sheet = open_sheet(page)
    rename = sheet.get_by_role("button", name="Rename Movies")
    rename.click()
    field = sheet.get_by_label("Playlist name")
    expect(field).to_have_value("Movies")
    expect(field).to_have_attribute("maxlength", "200")
    # past maxlength (set by script): the server refuses the name, the field stays open
    page.evaluate("document.getElementById('playlist-name').value = 'x'.repeat(201)")
    field.press("Enter")
    error = sheet.locator("#playlist-name-error")
    expect(error).to_have_text(user_text("playlist_name_invalid"))  # its own code (M7.20.1)
    expect(field).to_be_visible()
    expect(field).to_have_attribute("aria-invalid", "true")
    field.fill("Films")
    expect(field).not_to_have_attribute("aria-invalid", "true")
    expect(error).to_have_text("")
    sheet.get_by_role("button", name="Save").click()
    assert sent(server, c.RenamePlaylist) == [c.RenamePlaylist("p1", "Films")]
    expect(field).to_be_hidden()
    expect(rename).to_be_focused()
    # Cancel closes the field and sends nothing
    server.core.sent.clear()
    rename.click()
    sheet.get_by_role("button", name="Cancel").click()
    expect(field).to_be_hidden()
    nothing_sent(server)


def test_core_failure_on_create_shows_the_error(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    sheet = open_sheet(page)
    sheet.get_by_role("button", name="New playlist").click()
    server.core.running = False  # the core refuses: the reply carries the error
    sheet.get_by_label("Playlist name").fill("Kids")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet.locator("#playlist-name-error")).to_have_text("Something went wrong.")
    expect(sheet.get_by_label("Playlist name")).to_be_visible()


def test_download_link_and_delete_with_confirm(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    sheet = open_sheet(page)
    link = sheet.get_by_role("link", name="Download M3U Movies")
    expect(link).to_have_attribute("href", "/api/playlists/p1/export.m3u")
    expect(link).to_have_attribute("download", "")
    delete = sheet.get_by_role("button", name="Delete Movies")
    delete.click()
    confirm = page.locator("#confirm-sheet")
    expect(confirm.locator(".sheet__title")).to_have_text(
        "Delete playlist Movies? The files stay on disk."
    )
    page.go_back()  # closes the confirm only
    expect(confirm).to_be_hidden()
    expect(sheet).to_be_visible()
    delete.click()
    confirm.get_by_role("button", name="Delete").click()
    assert sent(server, c.DeletePlaylist) == [c.DeletePlaylist("p1")]
    expect(confirm).to_be_hidden()
    expect(sheet).to_be_visible()
    expect(delete).to_be_focused()
    # the deleted playlist goes: the shown one falls back and the sheet follows
    snap = library()
    server.core.emit(
        e.PlaylistsChanged(e.PlaylistsState(playlists=snap.playlists.playlists[1:], active_id="p2"))
    )
    expect(sheet.get_by_role("link", name="Download M3U Series")).to_have_attribute(
        "href", "/api/playlists/p2/export.m3u"
    )
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    assert page.evaluate("location.hash") == "#/"


def test_odd_playlist_id_is_encoded_in_the_link(page: Page, server: LiveServer) -> None:
    pl = e.PlaylistInfo(playlist_id="a/b?c#d", name="<b>Odd</b>", entries=ITEMS)
    start(page, server, library(playlists=e.PlaylistsState(playlists=(pl,), active_id="a/b?c#d")))
    sheet = open_sheet(page)
    link = sheet.get_by_role("link", name="Download M3U <b>Odd</b>")
    expect(link).to_have_attribute("href", "/api/playlists/a%2Fb%3Fc%23d/export.m3u")


def test_no_playlists_still_offers_new(page: Page, server: LiveServer) -> None:
    start(page, server, library(playlists=e.PlaylistsState(), queue=e.QueueState()))
    sheet = open_sheet(page)
    expect(sheet.get_by_role("button", name="Rename")).to_be_disabled()
    expect(sheet.get_by_role("button", name="Delete")).to_be_disabled()
    expect(sheet.locator(".playlist-manage a")).to_have_attribute("aria-disabled", "true")
    expect(sheet.locator(".playlist-manage a")).not_to_have_attribute("href", "")
    sheet.get_by_role("button", name="New playlist").click()
    sheet.get_by_label("Playlist name").fill("First")
    sheet.get_by_label("Playlist name").press("Enter")
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist("First")]


@LG
def test_lg_title_switcher_replaces_the_tabs(sized: Page, server: LiveServer) -> None:
    """M11.27.2: no tab strip at lg; the title (with its chevron) opens the playlist sheet."""
    start(sized, server, library())
    expect(view(sized).locator(".playlist-tabbar, .playlist-tabs")).to_have_count(0)
    title = view(sized).locator(".list-title__btn")
    expect(title.locator(".icon")).to_be_visible()
    expect(title).to_have_attribute("title", "Movies")
    expect(title).to_have_attribute("aria-label", "Playlist: Movies, choose another")
    title.focus()
    sized.keyboard.press("Enter")
    sheet = sized.locator("#playlist-sheet")
    expect(sheet.locator(".sheet__title")).to_be_focused()
    sheet.get_by_role("button", name="New playlist").click()
    expect(sheet.get_by_label("Playlist name")).to_be_focused()
    sized.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(title).to_be_focused()
    title.click()
    sheet.locator(".playlist-choice").filter(has_text="Series").click()
    expect(title).to_have_attribute("title", "Series")
    title.click()
    expect(sheet.get_by_role("link", name="Download M3U Series")).to_have_attribute(
        "href", "/api/playlists/p2/export.m3u"
    )
    sheet.get_by_role("button", name="Delete Series").click()
    confirm = sized.locator("#confirm-sheet")
    expect(confirm.locator(".sheet__title")).to_have_text(
        "Delete playlist Series? The files stay on disk."
    )
    confirm.get_by_role("button", name="Delete").click()
    assert sent(server, c.DeletePlaylist) == [c.DeletePlaylist("p2")]
    sheet.get_by_role("button", name="Rename Series").click()
    expect(sheet.get_by_label("Playlist name")).to_have_value("Series")
    sheet.get_by_label("Playlist name").fill("Shows")
    sheet.get_by_label("Playlist name").press("Enter")
    assert sent(server, c.RenamePlaylist) == [c.RenamePlaylist("p2", "Shows")]


@pytest.mark.parametrize("sized", [(360, 740), (768, 1024), (1280, 800)], indirect=True)
def test_title_switcher_at_every_width(sized: Page, server: LiveServer) -> None:
    """M11.27.2: one title switcher at every width; a long name truncates and the title
    attribute follows a rename that arrives from the core."""
    long = ("Supergirl.2026.720p.WEBRip.DD+5.1.x264-playHD." * 5)[:200]
    snap = library()
    movies, series = snap.playlists.playlists
    start(sized, server, snap)
    expect(
        view(sized).locator(".playlist-tabbar, .playlist-tabs, .playlist-tabs__add")
    ).to_have_count(0)
    title = view(sized).locator(".list-title__btn")
    expect(title.locator(".icon")).to_be_visible()
    renamed = dataclasses.replace(movies, name=long)
    server.core.emit(
        e.PlaylistsChanged(dataclasses.replace(snap.playlists, playlists=(renamed, series)))
    )
    expect(title).to_have_attribute("title", long)
    expect(title.locator(".icon")).to_be_visible()  # the chevron survives truncation
    box = title.bounding_box()
    width = sized.viewport_size["width"] if sized.viewport_size else 0
    assert box is not None and box["x"] + box["width"] <= width
    assert sized.evaluate("document.documentElement.scrollWidth") <= width
    title.focus()
    sized.keyboard.press("Space")
    sheet = sized.locator("#playlist-sheet")
    expect(sheet.locator(".sheet__title")).to_be_focused()
    expect(sheet.locator(".playlist-choice")).to_have_count(2)
    for name in ("New playlist", f"Rename {long}", f"Delete {long}"):
        expect(sheet.get_by_role("button", name=name)).to_be_visible()
    expect(sheet.get_by_role("link", name=f"Download M3U {long}")).to_be_visible()
    sized.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(title).to_be_focused()


# ---- M7.13 leftovers (M7.18.5) -------------------------------------------------------------------


def test_play_next_on_the_row_that_plays_next(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    row(page, "Cosmos").locator(".row__more").click()
    item = page.locator("#row-sheet .menu__item").filter(has_text="Play next")
    expect(item).to_be_disabled()
    expect(item).to_contain_text("Already plays next")


@LG
def test_track_chips_on_a_wide_list(sized: Page, server: LiveServer) -> None:
    start(sized, server, library())
    expect(row(sized, "Tears").locator(".row__chip").first).to_be_visible()
    expect(row(sized, "Tears").locator(".row__chip").first).to_have_text("A FRE")


# ---- Tester additions (break attempts) -----------------------------------------------------------


def test_confirm_double_click_sends_one_command_and_esc_cancels(
    page: Page, server: LiveServer
) -> None:
    start(page, server, library())
    more = view(page).get_by_role("button", name="More", exact=True)
    confirm = page.locator("#confirm-sheet")
    more.click()
    menu_item(page, "More", "Clear playlist").click()
    page.keyboard.press("Escape")
    expect(confirm).to_be_hidden()
    nothing_sent(server)
    more.click()
    menu_item(page, "More", "Clear playlist").click()
    confirm.get_by_role("button", name="Remove all").dblclick(force=True)
    assert len(sent(server, c.RemoveItems)) == 1


def test_menu_tab_out_and_second_menu_closes_first(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    more = view(page).get_by_role("button", name="More", exact=True)
    more.click()
    page.keyboard.press("Tab")
    expect(page.locator('.list-menu[aria-label="More"]:not([hidden])')).to_have_count(0)
    page.set_viewport_size({"width": 800, "height": 900})
    view(page).get_by_role("button", name="Sort").click()
    view(page).get_by_role("button", name="Remove", exact=True).click()
    expect(page.locator(".list-menu:not([hidden])")).to_have_count(1)
    nothing_sent(server)


def test_name_is_text_and_length_capped(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    sheet = open_sheet(page)
    sheet.get_by_role("button", name="New playlist").click()
    field = sheet.get_by_label("Playlist name")
    field.fill("x" * 300)
    assert len(field.input_value()) <= 200
    field.fill("<script>window.__x=1</script>")
    field.press("Enter")
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist("<script>window.__x=1</script>")]
    kids = e.PlaylistInfo(playlist_id="p3", name="<script>window.__x=1</script>")
    snap = library()
    server.core.emit(
        e.PlaylistsChanged(
            dataclasses.replace(snap.playlists, playlists=(*snap.playlists.playlists, kids))
        )
    )
    expect(sheet.locator(".playlist-choice").filter(has_text="<script>")).to_have_count(1)
    assert page.evaluate("window.__x") is None


@pytest.mark.parametrize("width", [320, 360, 399, 400, 699, 700, 1024])
def test_no_horizontal_overflow_with_big_text(
    browser: Browser, server: LiveServer, width: int
) -> None:
    ctx = browser.new_context(viewport={"width": width, "height": 800}, bypass_csp=True)
    pg = ctx.new_page()
    try:
        start(pg, server, library())
        pg.add_style_tag(content="html{font-size:200% !important}")
        pg.wait_for_timeout(200)
        # page-level overflow at 200% text comes from the header and player (M7.12), not M7.18
        assert pg.evaluate(
            "[...document.querySelectorAll('#view-playlist *')]"
            ".every(e => e.getBoundingClientRect().right <= innerWidth + 1)"
        )
    finally:
        ctx.close()
