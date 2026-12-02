# ruff: noqa: F811
"""M7.14: the Library tab and the subtitle upload of the web remote, in a real browser (``-m web``).

The live listener of the M7.11 tests with the streaming fake core; its settings name a library
folder made in ``tmp_path`` (empty files: ``core/browse.py`` judges the kind by the extension).
Covers the roots, breadcrumbs, "Filter this folder", Show more, the empty and unreadable
states, multi-select and the selection bar (Play now with its confirm, Play next, Add to the
shown playlist, to another one or to a new one; folders and M3U files go through Add), and the
row sheet's "Add subtitle file..." (M7.14.2). Done-when: a folder picked through the UI is sent
in the listing (natural) order, whatever order the files were tapped in.
"""

from __future__ import annotations

import dataclasses
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, ConsoleMessage, Page, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from helpers.web_browser import (  # noqa: F401
    EXPECTED,
    LiveServer,
    bar,
    bar_button,
    browser,
    crumbs,
    go_offline,
    js,
    lib_row,
    lib_rows,
    library,
    make_lib,
    names,
    nothing_sent,
    open_library,
    paths,
    sent,
    server,
    start,
    upload,
)

pytestmark = pytest.mark.web


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 360, "height": 740})
    pg = ctx.new_page()
    problems: list[str] = []

    def watch(msg: ConsoleMessage) -> None:
        if msg.type == "error" and not any(x in msg.text for x in EXPECTED):
            problems.append(msg.text)

    pg.on("console", watch)
    pg.on("pageerror", lambda exc: problems.append(str(exc)))
    yield pg
    ctx.close()
    assert not problems  # CSP violations, script errors


# ---- Pure helpers --------------------------------------------------------------------------------


def test_pure_helpers(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const L = await import('/static/js/library.js');
        const P = (path, folder, index) => ({ root: 0, path, folder, index });
        return {
          order: L.loadOrder(
            [P('b/2', 'b', 1), P('a/9', 'a', 9), P('b/1', 'b', 0), P('a/3', 'a', 3)]),
          media: L.loadReasons(['media', 'media']),
          mixed: L.loadReasons(['media', 'dir']),
          m3u: L.loadReasons(['playlist']),
          names: [L.newPlaylistName('Shows/Season 2', 'Videos'), L.newPlaylistName('', 'Videos')],
          sizes: [0, 999, 1536, 734003200, 5 * 1024 ** 3, null, -1].map(F.formatSize),
        };""",
    )
    assert got["order"] == [
        {"root": 0, "path": "b/1"},
        {"root": 0, "path": "b/2"},
        {"root": 0, "path": "a/3"},
        {"root": 0, "path": "a/9"},
    ]
    assert got["media"] == {"play_now": None, "play_next": None, "add": None}
    assert got["mixed"]["play_now"] == "Play now takes files only"
    assert got["mixed"]["play_next"] == "Play next takes files only"
    assert got["m3u"]["add"] is None and got["m3u"]["play_now"] is not None
    assert got["names"] == ["Season 2", "Videos"]
    assert got["sizes"] == ["0 B", "999 B", "1.5 KB", "700 MB", "5.0 GB", "", ""]


# ---- Browser (M7.14.1) ---------------------------------------------------------------------------


def test_one_root_opens_directly_in_natural_order(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = make_lib(tmp_path)
    open_library(page, server, root)
    expect(lib_rows(page)).to_have_count(7)
    # folders first, then natural order; hidden files never show (5.7.5)
    assert names(page) == [
        "Extras",
        "Season 2",
        "Ep 1.mkv",
        "Ep 2.mkv",
        "Ep 10.mkv",
        "notes.txt",
        "Shows.m3u8",
    ]
    assert crumbs(page) == ["Videos"]
    expect(page.locator("#view-library .crumb")).to_have_attribute("aria-current", "page")
    expect(lib_row(page, "notes.txt").locator(".lib-row__detail")).to_have_text("Not a video")
    expect(lib_row(page, "notes.txt").locator("button.lib-row__body")).to_have_count(
        0
    )  # not pickable
    expect(lib_row(page, "notes.txt").locator(".row__check")).to_be_hidden()
    expect(lib_row(page, "Shows.m3u8").locator(".lib-row__detail")).to_have_text("Playlist file")
    expect(lib_row(page, "Ep 1.mkv").locator(".lib-row__detail")).to_have_text("0 B")
    expect(lib_row(page, "Ep 1.mkv").locator(".row__check")).to_be_visible()
    expect(lib_row(page, "Extras").locator(".row__check")).to_be_hidden()
    expect(lib_row(page, "Extras").locator("button.lib-row__body")).to_have_attribute(
        "aria-label", "Extras, folder"
    )
    assert str(tmp_path) not in page.content()  # no server path reaches the page
    expect(bar(page)).to_be_hidden()


def test_open_folder_breadcrumbs_and_back(page: Page, server: LiveServer, tmp_path: Path) -> None:
    root = make_lib(tmp_path)
    open_library(page, server, root)
    lib_row(page, "Season 2").locator("button.lib-row__body").click()
    expect(lib_rows(page)).to_have_count(1)
    assert names(page) == ["S2E1.mp4"]
    expect(lib_row(page, "S2E1.mp4").locator(".lib-row__detail")).to_have_text("1.5 KB")
    assert crumbs(page) == ["Videos", "Season 2"]
    page.locator("#view-library .crumb", has_text="Videos").click()
    expect(lib_rows(page)).to_have_count(7)
    lib_row(page, "Extras").locator("button.lib-row__body").click()
    expect(page.locator("#view-library .list-nomatch")).to_have_text("No videos in this folder.")
    expect(lib_rows(page)).to_have_count(0)


def test_several_roots_list_by_name(page: Page, server: LiveServer, tmp_path: Path) -> None:
    a = make_lib(tmp_path / "x", "Movies")
    b = make_lib(tmp_path / "y", "Series")
    open_library(page, server, a, b)
    expect(page.locator("#view-library .lib-list:not([hidden]) .lib-row")).to_have_count(2)
    assert names(page) == ["Movies", "Series"]
    assert crumbs(page) == ["Library"]
    lib_row(page, "Series").locator("button.lib-row__body").click()
    expect(lib_rows(page)).to_have_count(7)
    assert crumbs(page) == ["Library", "Series"]
    page.locator("#view-library .crumb", has_text="Library").click()
    expect(lib_rows(page)).to_have_count(2)


def test_no_roots_shows_the_empty_state(page: Page, server: LiveServer) -> None:
    start(page, server, library(), route="#/library")
    state = page.locator("#view-library .empty-state")
    expect(state).to_be_visible()
    expect(state).to_contain_text("No library folders")
    expect(state).to_contain_text(
        "Add folders in the desktop app: Settings > Network > Web interface."
    )
    expect(page.locator("#view-library .lib-filter")).to_be_hidden()


def test_filter_this_folder(page: Page, server: LiveServer, tmp_path: Path) -> None:
    open_library(page, server, make_lib(tmp_path))
    field = page.get_by_label("Filter this folder")
    field.fill("ep")
    expect(lib_rows(page)).to_have_count(3)
    field.fill("EP 1")
    assert names(page) == ["Ep 1.mkv", "Ep 10.mkv"]
    field.fill("zzz")
    expect(lib_rows(page)).to_have_count(0)
    expect(page.locator("#view-library .list-nomatch")).to_have_text('No names match "zzz"')
    field.fill("")
    expect(lib_rows(page)).to_have_count(7)


def test_show_more_pages_through_a_big_folder(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = tmp_path / "Big"
    root.mkdir()
    for i in range(1, 206):
        (root / f"clip {i}.mp4").write_bytes(b"")
    open_library(page, server, root)
    expect(lib_rows(page)).to_have_count(200)
    more = page.get_by_role("button", name="Show more")
    expect(more).to_be_visible()
    more.click()
    expect(lib_rows(page)).to_have_count(205)
    expect(more).to_be_hidden()
    assert names(page)[-1] == "clip 205.mp4"
    expect(page.locator("#view-library .lib-truncated")).to_be_hidden()


def test_gone_folder_shows_the_server_text_and_back(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = make_lib(tmp_path)
    open_library(page, server, root)
    (root / "Extras").rmdir()
    lib_row(page, "Extras").locator("button.lib-row__body").click()
    card = page.locator("#view-library .lib-error")
    expect(card).to_be_visible()
    expect(card.locator(".banner__text")).not_to_be_empty()
    assert "Extras" not in card.inner_text() and str(tmp_path) not in card.inner_text()
    card.get_by_role("button", name="Back to Videos").click()
    expect(card).to_be_hidden()
    expect(lib_rows(page)).to_have_count(6)


# ---- Selection and loading (M7.14.1, M7.14.2 M3U) ------------------------------------------------


def test_play_now_sends_the_folder_order_after_the_confirm(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    """Done-when: the files go in the listing order, not the tap order."""
    open_library(page, server, make_lib(tmp_path))
    for name in ("Ep 10.mkv", "Ep 1.mkv", "Ep 2.mkv"):
        lib_row(page, name).locator("button.lib-row__body").click()
    expect(bar(page)).to_be_visible()
    expect(bar(page).locator(".selection-bar__count")).to_have_text("3 selected")
    expect(lib_row(page, "Ep 2.mkv").locator("button.lib-row__body")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(lib_row(page, "Ep 2.mkv").locator(".row__check")).to_be_checked()
    bar_button(page, "Play now").click()
    confirm = page.locator("#confirm-sheet")
    expect(confirm.locator(".sheet__title")).to_have_text("Replace the items of Movies?")
    confirm.get_by_role("button", name="Cancel").click()
    nothing_sent(server)
    bar_button(page, "Play now").click()
    confirm.get_by_role("button", name="Replace and play").click()
    (cmd,) = sent(server, c.LoadFiles)
    assert paths(cmd) == ["Ep 1.mkv", "Ep 2.mkv", "Ep 10.mkv"] and cmd.start_index == 0
    assert all(Path(p).parent == tmp_path / "Videos" for p in cmd.paths)
    expect(bar(page)).to_be_hidden()  # the selection clears after a send


def test_play_now_without_confirm_on_an_empty_active_playlist(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    snap = library()
    empty = dataclasses.replace(snap.playlists.playlists[0], entries=())
    pls = dataclasses.replace(snap.playlists, playlists=(empty,))
    open_library(page, server, make_lib(tmp_path), playlists=pls)
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    bar_button(page, "Play now").click()
    (cmd,) = sent(server, c.LoadFiles)
    assert paths(cmd) == ["Ep 1.mkv"]
    expect(page.locator("#confirm-sheet")).to_be_hidden()


def test_play_next_and_files_only_reasons(page: Page, server: LiveServer, tmp_path: Path) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 2.mkv").locator("button.lib-row__body").click()
    lib_row(page, "Shows.m3u8").locator("button.lib-row__body").click()
    for name, reason in (
        ("Play now", "Play now takes files only"),
        ("Play next", "Play next takes files only"),
    ):
        expect(bar_button(page, name)).to_have_attribute("aria-disabled", "true")
        expect(bar_button(page, name)).to_have_attribute("title", reason)
        bar_button(page, name).click(force=True)
    nothing_sent(server)
    lib_row(page, "Shows.m3u8").locator("button.lib-row__body").click()  # unpick
    expect(bar(page).locator(".selection-bar__count")).to_have_text("1 selected")
    bar_button(page, "Play next").click()
    (cmd,) = sent(server, c.PlayNext)
    assert paths(cmd) == ["Ep 2.mkv"]


def test_add_files_folder_and_m3u_to_the_shown_playlist(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = make_lib(tmp_path)
    open_library(page, server, root)
    lib_row(page, "Season 2").locator("button.lib-row__body").click(
        button="right"
    )  # selects the folder
    # a picked folder shows it on its trailing toggle (M7.20.8), not a leading checkbox
    expect(lib_row(page, "Season 2").locator(".row__check")).to_be_hidden()
    expect(page.get_by_role("button", name="Select folder Season 2")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(lib_row(page, "Season 2").locator("button.lib-row__body")).to_have_attribute(
        "aria-label", "Season 2, folder, selected"
    )
    lib_row(page, "Shows.m3u8").locator("button.lib-row__body").click()
    lib_row(page, "Ep 2.mkv").locator("button.lib-row__body").click()
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    expect(page.get_by_label("Add to playlist", exact=True)).to_have_value("\u0000new")
    page.get_by_label("Add to playlist", exact=True).select_option("p1")  # M7.23.3
    add = bar_button(page, "Add to playlist")
    expect(add).to_have_attribute("aria-label", "Add to playlist, Movies")
    add.click()
    (items,) = sent(server, c.AddItems)
    assert paths(items) == ["Ep 1.mkv", "Ep 2.mkv"] and items.playlist_id == "p1"
    assert server.core.sent[1:] == [
        c.ImportFolder(root / "Season 2", "p1", recursive=True),
        c.ImportM3U(root / "Shows.m3u8", "p1"),
    ]
    # the toast counts what PlaylistsChanged brought (5.7)
    snap = server.core.state
    movies = snap.playlists.playlists[0]
    extra = tuple(e.QueueEntry(item_id=f"n{i}", title=f"N{i}") for i in range(3))
    grown = dataclasses.replace(movies, entries=movies.entries + extra)
    server.core.emit(
        e.PlaylistsChanged(
            dataclasses.replace(snap.playlists, playlists=(grown, *snap.playlists.playlists[1:]))
        )
    )
    expect(page.locator(".toast").last).to_have_text("Added 3 items to Movies")


def test_add_to_another_playlist_picked_in_the_bar(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    page.get_by_label("Add to playlist", exact=True).select_option("p2")
    bar_button(page, "Add to playlist").click()
    (items,) = sent(server, c.AddItems)
    assert items.playlist_id == "p2"


def test_add_folder_to_a_new_playlist(page: Page, server: LiveServer, tmp_path: Path) -> None:
    root = make_lib(tmp_path)
    open_library(page, server, root)
    lib_row(page, "Season 2").locator("button.lib-row__body").click(button="right")
    page.get_by_label("Add to playlist", exact=True).select_option(label="New playlist")
    bar_button(page, "Add to playlist").click()
    assert sent(server, c.ImportFolder) == [c.ImportFolder(root / "Season 2", None, recursive=True)]
    assert not [x for x in server.core.sent if isinstance(x, c.CreatePlaylist)]


def test_add_files_to_a_new_playlist_creates_it_first(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Season 2").locator("button.lib-row__body").click()
    lib_row(page, "S2E1.mp4").locator("button.lib-row__body").click()
    page.get_by_label("Add to playlist", exact=True).select_option(label="New playlist")
    server.core.hold = True  # the core has not run the create yet
    bar_button(page, "Add to playlist").click()
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist("Season 2")]
    expect(bar_button(page, "Add to playlist")).to_have_attribute("aria-disabled", "true")
    assert not [x for x in server.core.sent if isinstance(x, c.AddItems)]
    snap = server.core.state
    fresh = e.PlaylistInfo(playlist_id="p9", name="Season 2", entries=())
    server.core.emit(
        e.PlaylistsChanged(
            dataclasses.replace(snap.playlists, playlists=(*snap.playlists.playlists, fresh))
        )
    )
    (done,) = server.core.held
    server.loop.call_soon_threadsafe(done, "p9")  # the reply names it (M7.21.4)
    (items,) = sent(server, c.AddItems)
    assert paths(items) == ["S2E1.mp4"] and items.playlist_id == "p9"


def test_selection_spans_folders_and_clears(page: Page, server: LiveServer, tmp_path: Path) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 2.mkv").locator("button.lib-row__body").click()
    lib_row(page, "Season 2").locator("button.lib-row__body").click()
    lib_row(page, "S2E1.mp4").locator("button.lib-row__body").click()
    expect(bar(page).locator(".selection-bar__count")).to_have_text("2 selected")
    page.locator("#view-library .crumb", has_text="Videos").click()
    expect(lib_row(page, "Ep 2.mkv").locator(".row__check")).to_be_checked()
    bar_button(page, "Play next").click()
    (cmd,) = sent(server, c.PlayNext)
    assert paths(cmd) == ["Ep 2.mkv", "S2E1.mp4"]  # folders in the order they were first picked
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    bar(page).get_by_role("button", name="Clear selection").click()
    expect(bar(page)).to_be_hidden()
    expect(lib_row(page, "Ep 1.mkv").locator("button.lib-row__body")).to_have_attribute(
        "aria-pressed", "false"
    )


def test_refused_load_shows_the_server_text(page: Page, server: LiveServer, tmp_path: Path) -> None:
    root = make_lib(tmp_path)
    open_library(page, server, root)
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    (root / "Ep 1.mkv").unlink()
    bar_button(page, "Play next").click()
    expect(page.locator(".toast").last).not_to_be_empty()
    assert str(tmp_path) not in page.locator(".toast").last.inner_text()
    expect(bar(page)).to_be_visible()  # the selection stays for another try
    nothing_sent(server)


def test_offline_bar_sends_nothing(page: Page, server: LiveServer, tmp_path: Path) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    go_offline(page, server)
    for name in ("Play now", "Play next", "Add to playlist"):
        expect(bar_button(page, name)).to_have_attribute("aria-disabled", "true")
        bar_button(page, name).click(force=True)
    nothing_sent(server)


# ---- Subtitle upload (M7.14.2) -------------------------------------------------------------------


def test_add_subtitle_file_from_the_row_sheet(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    upload(page, "Sintel", "sintel.en.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    (cmd,) = sent(server, c.AddExternalSubtitle)
    assert cmd.item_id == "b" and cmd.path.name == "sintel.en.srt"
    assert cmd.path.read_bytes().startswith(b"1\n00:00:01")
    expect(page.locator(".toast").last).to_have_text("Added subtitle file to Sintel")


def test_unsupported_subtitle_shows_the_server_text(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    upload(page, "Sintel", "sintel.idx", b"x")
    expect(page.locator(".toast").last).not_to_be_empty()
    expect(page.locator(".toast").last).not_to_have_text("Added subtitle file to Sintel")
    nothing_sent(server)


def test_subtitle_item_offline(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    go_offline(page, server)
    page.locator("#view-playlist .row").filter(has_text="Sintel").locator(".row__more").click()
    item = page.locator("#row-sheet").get_by_role(
        "button", name="Add subtitle file...", exact=False
    )
    expect(item).to_have_attribute("aria-disabled", "true")


def test_names_are_text_not_markup(page: Page, server: LiveServer, tmp_path: Path) -> None:
    root = tmp_path / "Odd"
    root.mkdir()
    (root / "<img src=x onerror=alert(1)>.mkv").write_bytes(b"")
    open_library(page, server, root)
    expect(lib_rows(page)).to_have_count(1)
    assert names(page) == ["<img src=x onerror=alert(1)>.mkv"]
    expect(page.locator("#view-library img")).to_have_count(0)


@pytest.mark.parametrize("width", [360, 768, 1280])
def test_no_horizontal_overflow_with_the_bar(
    browser: Browser, server: LiveServer, tmp_path: Path, width: int
) -> None:
    ctx = browser.new_context(viewport={"width": width, "height": 800})
    pg = ctx.new_page()
    try:
        open_library(pg, server, make_lib(tmp_path))
        lib_row(pg, "Ep 1.mkv").locator("button.lib-row__body").click()
        expect(bar(pg)).to_be_visible()
        assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        ctx.close()


# ==== merged from test_web_library_browser_tester.py ==============================
# M7.14 tester: break attempts on the Library tab (hostile names, symlinks, races, uploads).

SEEN = (*EXPECTED, "status of 403", "status of 413", "status of 500")


@pytest.fixture
def seen_page(browser: Browser) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 360, "height": 740})
    pg = ctx.new_page()
    problems: list[str] = []

    def watch(msg: ConsoleMessage) -> None:
        if msg.type == "error" and not any(x in msg.text for x in SEEN):
            problems.append(msg.text)

    pg.on("console", watch)
    pg.on("pageerror", lambda exc: problems.append(str(exc)))
    yield pg
    ctx.close()
    assert not problems


ODD = "a#b?c&d %2e%2e %25 ;x"


def test_hostile_names_open_and_send_exact_paths(
    seen_page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = tmp_path / "Lib"
    folder = root / ODD
    folder.mkdir(parents=True)
    (folder / "v #1?.mkv").write_bytes(b"")
    (folder / ("x" * 200 + ".mkv")).write_bytes(b"")
    (folder / "..mkv").write_bytes(b"")
    open_library(seen_page, server, root)
    lib_row(seen_page, ODD).locator("button.lib-row__body").click()
    expect(lib_rows(seen_page)).to_have_count(2)  # ..mkv is hidden
    assert crumbs(seen_page) == ["Lib", ODD]
    lib_row(seen_page, "v #1?.mkv").locator("button.lib-row__body").click()
    bar_button(seen_page, "Play next").click()
    (cmd,) = sent(server, c.PlayNext)
    assert list(cmd.paths) == [folder / "v #1?.mkv"]
    assert str(tmp_path) not in seen_page.content()


def test_symlink_out_of_root_is_hidden_or_refused(
    seen_page: Page, server: LiveServer, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.mkv").write_bytes(b"")
    root = tmp_path / "Lib"
    root.mkdir()
    (root / "ok.mkv").write_bytes(b"")
    (root / "escape").symlink_to(outside)
    (root / "link.mkv").symlink_to(outside / "secret.mkv")
    open_library(seen_page, server, root)
    expect(lib_rows(seen_page).first).to_be_visible()
    assert "escape" not in names(seen_page) and "link.mkv" not in names(seen_page)
    assert "secret.mkv" not in seen_page.content()


def test_traversal_requests_refused(seen_page: Page, server: LiveServer, tmp_path: Path) -> None:
    root = tmp_path / "Lib"
    root.mkdir()
    open_library(seen_page, server, root)
    for p in ("..", "../x", "%2e%2e", "/etc", "a/../..", "a\u0000b", "/"):
        got = seen_page.evaluate(
            "async (p) => (await fetch('/api/browse?'"
            " + new URLSearchParams({root: 0, path: p}))).status",
            p,
        )
        assert got in (400, 404), (p, got)
    got = seen_page.evaluate("async () => (await fetch('/api/browse?root=99&path=')).status")
    assert got in (400, 404)


def test_unreadable_folder_shows_error(seen_page: Page, server: LiveServer, tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads anything")
    root = tmp_path / "Lib"
    (root / "Locked").mkdir(parents=True)
    (root / "ok.mkv").write_bytes(b"")
    open_library(seen_page, server, root)
    (root / "Locked").chmod(0)
    try:
        lib_row(seen_page, "Locked").locator("button.lib-row__body").click()
        card = seen_page.locator("#view-library .lib-error")
        expect(card).to_be_visible()
        assert str(tmp_path) not in card.inner_text()
    finally:
        (root / "Locked").chmod(0o755)


def test_double_click_add_sends_once(seen_page: Page, server: LiveServer, tmp_path: Path) -> None:
    root = tmp_path / "Lib"
    root.mkdir()
    (root / "a.mkv").write_bytes(b"")
    open_library(seen_page, server, root)
    lib_row(seen_page, "a.mkv").locator("button.lib-row__body").click()
    bar_button(seen_page, "Add to").dblclick()  # default target "New playlist" (M7.23.3)
    time.sleep(0.4)
    assert len(sent(server, c.CreatePlaylist)) == 1  # no id in the fake reply: still picked
    seen_page.get_by_label("Add to playlist", exact=True).select_option("p1")
    bar_button(seen_page, "Add to").dblclick()
    time.sleep(0.4)
    assert len(sent(server, c.AddItems)) == 1


def test_cross_folder_add_order_and_stale_browse_dropped(
    seen_page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = tmp_path / "Lib"
    for d in ("A", "B"):
        (root / d).mkdir(parents=True)
        for n in ("f 10", "f 2", "f 1"):
            (root / d / f"{n}.mkv").write_bytes(b"")
    open_library(seen_page, server, root)
    lib_row(seen_page, "B").locator("button.lib-row__body").click()
    lib_row(seen_page, "f 10.mkv").locator("button.lib-row__body").click()
    lib_row(seen_page, "f 1.mkv").locator("button.lib-row__body").click()
    seen_page.locator("#view-library .crumb", has_text="Lib").click()
    lib_row(seen_page, "A").locator("button.lib-row__body").click()
    lib_row(seen_page, "f 2.mkv").locator("button.lib-row__body").click()
    # slow answer for B must not overwrite A once A is shown
    seen_page.route(
        "**/api/browse?*path=B*",
        lambda r: (time.sleep(0.5), r.continue_())[1],
    )
    seen_page.locator("#view-library .crumb", has_text="Lib").click()
    lib_row(seen_page, "B").locator("button.lib-row__body").click()
    lib_row(seen_page, "A").locator("button.lib-row__body").count()
    seen_page.unroute("**/api/browse?*path=B*")
    expect(bar(seen_page).locator(".selection-bar__count")).to_have_text("3 selected")
    bar_button(seen_page, "Play next").click()
    (cmd,) = sent(server, c.PlayNext)
    # folders in first-pick order (B, then A); listing order inside each
    assert [(p.parent.name, p.name) for p in cmd.paths] == [
        ("B", "f 1.mkv"),
        ("B", "f 10.mkv"),
        ("A", "f 2.mkv"),
    ]


def test_show_more_twice_fast_no_duplicates(
    seen_page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = tmp_path / "Big"
    root.mkdir()
    for i in range(450):
        (root / f"c{i:03}.mp4").write_bytes(b"")
    open_library(seen_page, server, root)
    more = seen_page.get_by_role("button", name="Show more")
    more.dblclick()
    expect(lib_rows(seen_page)).to_have_count(400)
    got = names(seen_page)
    assert len(set(got)) == len(got)
    more.click()
    expect(lib_rows(seen_page)).to_have_count(450)


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("a.srt", True),
        ("a.ass", True),
        ("a.vtt", True),
        ("a.exe", False),
        ("noext", False),
    ],
)
def test_subtitle_extensions(seen_page: Page, server: LiveServer, name: str, ok: bool) -> None:
    start(seen_page, server, library())
    upload(seen_page, "Sintel", name, b"1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    if ok:
        assert len(sent(server, c.AddExternalSubtitle)) == 1
    else:
        expect(seen_page.locator(".toast").last).not_to_be_empty()
        nothing_sent(server)


def test_subtitle_oversize_refused(seen_page: Page, server: LiveServer) -> None:
    start(seen_page, server, library())
    upload(seen_page, "Sintel", "big.srt", b"1\n" + b"a" * (16 * 1024 * 1024 + 10))
    expect(seen_page.locator(".toast").last).not_to_have_text("Added subtitle file to Sintel")
    expect(seen_page.locator(".toast").last).not_to_be_empty()
    nothing_sent(server)


def test_subtitle_binary_junk_refused(seen_page: Page, server: LiveServer) -> None:
    start(seen_page, server, library())
    upload(seen_page, "Sintel", "bin.srt", bytes(range(256)) * 20 + b"\0\0\0")
    expect(seen_page.locator(".toast").last).not_to_be_empty()


def test_subtitle_from_queue_row(seen_page: Page, server: LiveServer) -> None:
    snap = library()
    start(seen_page, server, snap, route="#/queue")
    rows = seen_page.locator("#view-queue .row")
    if rows.count() == 0:
        pytest.skip("fake snapshot has no queue rows")
    rows.first.locator(".row__more").click()
    sheet = seen_page.locator("#row-sheet")
    with seen_page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Add subtitle file...").click()
    chooser.value.set_files(
        {
            "name": "q.srt",
            "mimeType": "text/plain",
            "buffer": b"1\n00:00:01,000 --> 00:00:02,000\nx\n",
        }
    )
    expect(seen_page.locator(".toast").last).to_contain_text("Added subtitle file")


def test_last_row_not_covered_by_bar(browser: Browser, server: LiveServer, tmp_path: Path) -> None:
    root = tmp_path / "Lib"
    root.mkdir()
    for i in range(60):
        (root / f"c{i:02}.mp4").write_bytes(b"")
    ctx = browser.new_context(viewport={"width": 360, "height": 740})
    pg = ctx.new_page()
    try:
        open_library(pg, server, root)
        lib_row(pg, "c00.mp4").locator("button.lib-row__body").click()
        last = lib_rows(pg).last
        last.scroll_into_view_if_needed()
        pg.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        pg.evaluate("document.querySelector('#view-library').scrollTo?.(0, 1e6)")
        b: Any = bar(pg).bounding_box()
        r: Any = last.bounding_box()
        assert r["y"] + r["height"] <= b["y"] + 1
    finally:
        ctx.close()
