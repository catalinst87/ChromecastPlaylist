# ruff: noqa: E501, F811
"""M7.13: the Playlist and Queue views in a real browser (``-m web``).

Reuses the live listener of the M7.11 tests (a real web app over a streaming fake core that
records commands and changes nothing on its own). Covers the rows in every played state of
5.5, the Queue tab and its count, Shuffle/Repeat for the shown playlist, the playlist switcher,
the row action sheet (play, play next, move, remove, the disabled reasons), reorder by Alt+Up/
Down with focus kept, by mouse on the grip, and by touch long-press on a 360 px viewport (real
touch input through CDP). The pure helpers of derived.js are table-tested through the page.
"""

from __future__ import annotations

import dataclasses
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, WebSocketRoute, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from helpers.web_auth import PIN
from helpers.web_browser import (  # noqa: F401  # noqa: F401
    DEVICE,
    ITEMS,
    LONG,
    LiveServer,
    bar,
    bar_button,
    browser,
    center,
    geometry,
    js,
    lib_row,
    lib_rows,
    library,
    make_lib,
    moves,
    nothing_sent,
    open_library,
    open_sheet,
    open_with_long_name,
    page,
    paths,
    playing,
    reordered,
    row,
    sent,
    server,
    sign_in,
    snap_with,
    start,
    titles,
    view,
)

pytestmark = pytest.mark.web

# ---- Pure helpers --------------------------------------------------------------------------------


def test_derived_meta_up_next_and_moves(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const E = (id, o = {}) => ({ item_id: id, title: id.toUpperCase(), duration: 600, ...o });
        const es = [E('a'), E('b', { missing: true }), E('c')];
        const order = ['a', 'b', 'c', 'd'];
        const mv = (ids, w) => D.moveCommand(order, ids, w, 'p');
        const before = (x) => (x === null ? 'none' : x.before);
        const snap = { queue: { current_item_id: 'b' }, playlists: { active_id: 'p', playlists: [
          { playlist_id: 'p', shuffle: false, entries: order.map((i) => E(i)) },
          { playlist_id: 'q', shuffle: false, entries: [] }] } };
        const shuf = { ...snap, playlists: { ...snap.playlists, playlists: [
          { ...snap.playlists.playlists[0], shuffle: true }] } };
        const pn = (s, pid, ids) => { const r = D.playNextCommand(s, pid, ids);
          return [r.command && r.command.before, r.command && r.command.item_ids, r.reason]; };
        return {
          total: [D.totalText([]), D.totalText([E('a', { duration: 1570 })]),
                  D.totalText([E('a', { duration: 16000 }), E('b', { duration: null })])],
          meta: [D.metaText([]), D.metaText([E('a')]), D.metaText(es, true)],
          up: [D.upNext(es, null, 'off').item_id, D.upNext(es, 'a', 'off').item_id,
               D.upNext(es, 'c', 'off'), D.upNext(es, 'c', 'all').item_id,
               D.upNext(es, 'c', 'one').item_id,
               D.upNext([E('a', { missing: true })], null, 'off')],
          moves: [before(mv(['b'], 'up')), before(mv(['a'], 'up')), before(mv(['b'], 'down')),
                  before(mv(['c'], 'down')), before(mv(['d'], 'down')), before(mv(['c'], 'top')),
                  before(mv(['a'], 'top')), before(mv(['b'], 'bottom')),
                  before(mv(['d'], 'bottom')),
                  before(mv(['b', 'c'], 'up')), before(mv(['zz'], 'up'))],
          drop: [before(D.dropCommand(order, ['a'], 3, 'p')),
                 before(D.dropCommand(order, ['a'], 1, 'p')),
                 before(D.dropCommand(order, ['a'], 4, 'p')),
                 D.dropCommand(order, ['a'], 2, 'p').item_ids],
          next: [pn(snap, 'p', ['d']), pn(snap, 'p', ['a']), pn(snap, 'p', ['b']),
                 pn(snap, 'p', ['c']),
                 pn(snap, 'q', ['x']), pn(shuf, 'p', ['d']),
                 pn({ ...snap, queue: { current_item_id: null } }, 'p', ['c'])],
        };""",
    )
    assert got["total"] == ["", "26m 10s", "4h 26m+"]
    assert got["meta"] == ["0 items", "1 item - 10m 00s", "3 items - 30m 00s - shuffled"]
    # nothing current: the first present file; missing files are passed over; wraps on all
    assert got["up"] == ["a", "c", None, "a", "c", None]
    # (None: to the end; "none": not possible)
    assert got["moves"] == ["a", "none", "d", None, "none", "a", "none", None, "none", "a", "none"]
    assert got["drop"] == ["d", "none", None, ["a"]]
    shuffle_off = "Turn shuffle off to choose what plays next"
    assert got["next"] == [
        ["c", ["d"], None],
        ["c", ["a"], None],
        [None, None, "This item is playing"],
        [None, None, "Already plays next"],  # M7.18.5 (designer D6)
        [None, None, "Only in the playlist that is playing"],
        [None, None, shuffle_off],
        ["a", ["c"], None],  # nothing current: to the top
    ]


def test_derived_row_state_and_name(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const pl = { playlist_id: 'p', remembered_item_id: 'b', stopped_at: 300, entries: [] };
        const snap = (state) => ({ state, plan: { plan: { mode: 'video_transcode' } },
          queue: { current_item_id: 'b' }, playlists: { active_id: 'p', playlists: [pl] } });
        const b = { item_id: 'b', title: 'Sintel', duration: 600, resume_position: 150,
                    mode: 'direct', audio_language: 'fre', subtitle_language: 'en' };
        const w = { item_id: 'w', title: 'Old', duration: 61, watched: true, resume_position: 30 };
        const m = { item_id: 'm', title: 'Gone', duration: null, missing: true };
        const out = {};
        for (const s of ['playing', 'paused', 'loading', 'idle', 'finished']) {
          const st = D.rowState(snap(s), b, pl);
          out[s] = [st.current, st.playing, st.loading, st.mode, st.lastPlayed, st.stoppedAt,
                    st.fraction];
        }
        out.otherPlaylist = D.rowState(snap('playing'), b, { ...pl, playlist_id: 'q' }).current;
        out.queueView = D.rowState(snap('playing'), b, null).current;
        out.nameIdle = D.rowName(b, D.rowState(snap('idle'), b, pl));
        out.nameWatched = D.rowName(w, D.rowState(snap('idle'), w, pl));
        out.nameMissing = D.rowName(m, D.rowState(snap('idle'), m, pl, 'Boom.'));
        out.bareLast = D.rowName({ item_id: 'b', title: 'S', duration: 5 },
          D.rowState({ ...snap('idle'),
                       playlists: { active_id: 'p', playlists: [{ ...pl, stopped_at: null }] } },
                     { item_id: 'b', title: 'S', duration: 5 }, { ...pl, stopped_at: null }));
        out.error = D.rowState(snap('idle'), b, pl, 'Boom.').alert;
        return out;""",
    )
    # the current row of the active playlist takes the live plan's mode; the mark hides while live
    assert got["playing"] == [True, True, False, "video_transcode", False, None, 0.25]
    assert got["paused"][4] is False and got["loading"][2] is True
    assert got["idle"] == [True, False, False, "video_transcode", True, 300, 0.25]
    assert got["finished"][4] is True
    assert got["otherPlaylist"] is False and got["queueView"] is True
    assert got["nameIdle"] == (
        "Sintel, 25 percent watched, Transcode, audio FRE, subtitles EN, 10:00, playing,"
        " last played, stopped at 5:00"
    )
    assert got["nameWatched"] == "Old, watched, 1:01"  # watched: no progress
    assert got["nameMissing"] == "Gone, --:--, file not found"
    assert got["bareLast"] == "S, Transcode, 0:05, playing, last played"
    assert got["error"] == "Boom."


# ---- Rows (5.5) ----------------------------------------------------------------------------------


def test_rows_show_every_played_state(page: Page, server: LiveServer) -> None:
    start(page, server, library(state=e.PlayerState.IDLE))
    expect(page.locator("#view-playlist .row")).to_have_count(4)
    assert titles(page) == ["Big Buck Bunny", "Sintel", "Tears of Steel", "Cosmos Laundromat"]
    expect(page.locator("#view-playlist .list-title")).to_have_text("Movies")
    expect(page.locator("#view-playlist .list-meta").first).to_have_text("4 items - 37m 36s+")
    bunny, sintel, tears, cosmos = (row(page, t) for t in ("Bunny", "Sintel", "Tears", "Cosmos"))
    # watched: check disc on the meta line (M7.22.2), secondary title, no progress line
    expect(bunny).to_have_class(lambda_cls("row--watched"))
    expect(bunny.locator(".row__meta .row__watched")).to_be_visible()
    expect(sintel.locator(".row__watched")).to_be_hidden()
    expect(bunny.locator(".row-progress")).to_be_hidden()
    expect(bunny.locator(".badge")).to_have_class(lambda_cls("badge--direct"))
    # in progress + last played (idle, so the mark shows)
    expect(sintel.locator(".row-progress")).to_be_visible()
    assert (
        sintel.locator(".row-progress").evaluate("n => n.style.getPropertyValue('--progress')")
        == "0.5"
    )
    expect(sintel.locator(".play-chip__mark")).to_be_visible()
    expect(sintel.locator(".play-chip")).to_have_attribute("title", "Last played - stopped at 7:24")
    expect(bunny.locator(".play-chip__mark")).to_be_hidden()
    # current: accent chip, transcode badge from the live plan, accent duration
    expect(tears).to_have_class(lambda_cls("card--current"))
    expect(tears.locator(".play-chip")).to_have_attribute("data-current", "")
    expect(tears.locator(".badge")).to_have_class(lambda_cls("badge--transcode"))
    expect(tears.locator(".row__body")).to_have_attribute(
        "aria-label", "Tears of Steel, Transcode, audio FRE, 12:14, playing"
    )
    # missing: alert in the check's place, unknown duration
    expect(cosmos.locator(".row__alert")).to_be_visible()
    expect(cosmos.locator(".row__dur")).to_have_text("--:--")
    expect(cosmos.locator(".row__body")).to_have_attribute(
        "aria-label", "Cosmos Laundromat, --:--, file not found"
    )
    # track chips only from md
    expect(tears.locator(".row__chip").first).to_be_hidden()
    # the grip is gone below 400 px (phones reorder by long-press)
    expect(tears.locator(".row__grip")).to_be_hidden()
    # icon-only badges on a phone: the label is clipped but still in the tree
    width = bunny.locator(".badge").evaluate("n => n.getBoundingClientRect().width")
    assert width <= 26


def lambda_cls(name: str) -> Any:
    import re

    return re.compile(rf"(^|\s){re.escape(name)}(\s|$)")


def test_row_buttons_play_and_pause(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    tears = row(page, "Tears")
    expect(tears.locator(".play-chip")).to_have_attribute("aria-label", "Pause Tears of Steel")
    tears.locator(".play-chip").click()
    assert sent(server, c.Pause)
    server.core.sent.clear()
    row(page, "Bunny").locator(".play-chip").click()
    assert sent(server, c.PlayItem) == [c.PlayItem("a")]
    expect(row(page, "Bunny").locator(".play-chip")).to_have_attribute(
        "aria-label", "Play Big Buck Bunny, watched"
    )
    server.core.sent.clear()
    row(page, "Sintel").locator(".row__dur").click(force=True)  # under the stretched row body
    assert sent(server, c.PlayItem) == [c.PlayItem("b")]
    server.core.sent.clear()
    server.core.emit(e.StateChanged(e.PlayerState.PAUSED))
    expect(tears.locator(".play-chip")).to_have_attribute("aria-label", "Play Tears of Steel")
    expect(row(page, "Sintel").locator(".play-chip__mark")).to_be_visible()
    tears.locator(".play-chip").click()
    assert sent(server, c.Play)
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(tears.locator(".play-chip__ring")).to_be_visible()


def test_error_frame_marks_the_row(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    server.core.emit(e.ErrorOccurred("media_unreadable", item_id="a"))
    expect(row(page, "Bunny").locator(".row__alert")).to_be_visible()
    label = row(page, "Bunny").locator(".row__body").get_attribute("aria-label") or ""
    assert label.endswith("The file could not be read.") or "file" in label.lower()


def test_queue_tab_count_up_next_and_shuffle(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    expect(page.get_by_role("tab", name="Queue 4")).to_be_visible()
    expect(page.locator("#tab-queue-count")).to_have_text("4")
    page.click("#tab-queue")
    expect(page.locator("#view-queue .list-title")).to_have_text("Queue")
    assert titles(page, "queue") == [
        "Big Buck Bunny",
        "Sintel",
        "Tears of Steel",
        "Cosmos Laundromat",
    ]
    metas = page.locator("#view-queue .list-meta")
    expect(metas.nth(1)).to_be_hidden()  # Cosmos is missing, nothing else follows
    shuffled = (ITEMS[2], ITEMS[0], ITEMS[1], ITEMS[3])
    movies = dataclasses.replace(library().playlists.playlists[0], shuffle=True)
    server.core.emit(
        e.PlaylistsChanged(dataclasses.replace(library().playlists, playlists=(movies,)))
    )
    server.core.emit(e.QueueChanged(e.QueueState(entries=shuffled, current_item_id="c")))
    expect(metas.nth(0)).to_have_text("4 items - 37m 36s+ - shuffled")
    expect(metas.nth(1)).to_have_text("Up next: Big Buck Bunny")
    assert titles(page, "queue") == [
        "Tears of Steel",
        "Big Buck Bunny",
        "Sintel",
        "Cosmos Laundromat",
    ]
    expect(page.locator("#view-queue .row").first).to_have_class(lambda_cls("row--fixed"))
    # reorder is off while shuffled: Alt+Down sends nothing, the sheet says why
    page.locator("#view-queue .row__body").nth(1).focus()
    page.keyboard.press("Alt+ArrowDown")
    nothing_sent(server)
    page.locator("#view-queue .row__more").nth(1).click()
    up = page.locator("#row-sheet .menu__item").filter(has_text="Move up")
    expect(up).to_be_disabled()
    expect(up).to_contain_text("Turn shuffle off to change the order")
    nxt = page.locator("#row-sheet .menu__item").filter(has_text="Play next")
    expect(nxt).to_contain_text("Turn shuffle off to choose what plays next")


def test_title_row_shuffle_and_repeat_for_the_shown_playlist(
    page: Page, server: LiveServer
) -> None:
    start(page, server, library())
    actions = page.locator("#view-playlist .list-actions")
    actions.get_by_role("button", name="Shuffle").click()
    assert sent(server, c.SetShuffle) == [c.SetShuffle(True, "p1")]
    actions.get_by_role("button", name="Repeat off").click()
    assert sent(server, c.SetRepeat) == [c.SetRepeat(e.RepeatMode.ALL, "p1")]
    # the switcher: Series is shown, its own id goes out; Movies is marked Playing
    page.locator(".list-title__btn").click()
    sheet = page.locator("#playlist-sheet")
    expect(sheet).to_be_visible()
    expect(sheet.locator(".playlist-choice").first).to_contain_text("Playing")
    expect(sheet.locator(".playlist-choice").first).to_have_attribute("aria-pressed", "true")
    sheet.locator(".playlist-choice").filter(has_text="Series").click()
    expect(sheet).to_be_hidden()
    assert titles(page) == ["Elephants Dream"]
    expect(page.locator("#view-playlist .list-title")).to_have_text("Series")
    server.core.sent.clear()
    actions.get_by_role("button", name="Shuffle").click()
    assert sent(server, c.SetShuffle) == [c.SetShuffle(True, "p2")]
    # play next is only for the playing playlist
    page.locator("#view-playlist .row__more").first.click()
    nxt = page.locator("#row-sheet .menu__item").filter(has_text="Play next")
    expect(nxt).to_be_disabled()
    expect(nxt).to_contain_text("Only in the playlist that is playing")


def test_empty_playlist_and_no_playlists(page: Page, server: LiveServer) -> None:
    empty = e.PlaylistsState(playlists=(e.PlaylistInfo("p1", "Movies"),), active_id="p1")
    start(page, server, library(playlists=empty, queue=e.QueueState()))
    view = page.locator("#view-playlist")
    expect(view.locator(".empty-state")).to_contain_text("This playlist is empty")
    expect(view.get_by_role("button", name="Shuffle")).to_be_disabled()
    view.get_by_role("button", name="Open library").click()
    page.wait_for_function("location.hash === '#/library'")
    page.click("#tab-queue")
    expect(page.locator("#view-queue .empty-state")).to_contain_text("Nothing to play")
    expect(page.locator("#tab-queue-count")).to_have_text("")
    server.core.emit(e.PlaylistsChanged(e.PlaylistsState()))
    page.click("#tab-playlist")
    expect(view.locator(".empty-state")).to_be_visible()
    # the switcher stays usable: its sheet holds New playlist (M7.18.4)
    expect(view.locator(".list-title__btn")).to_be_enabled()


# ---- Action sheet (M7.13.3) ----------------------------------------------------------------------


def test_action_sheet_play_play_next_remove(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    more = row(page, "Bunny").locator(".row__more")
    expect(more).to_have_attribute("aria-label", "More actions for Big Buck Bunny")
    more.click()
    sheet = page.locator("#row-sheet")
    expect(sheet).to_be_visible()
    expect(sheet.locator(".sheet__title")).to_be_focused()
    expect(sheet.locator(".sheet__title")).to_have_text("Big Buck Bunny")
    expect(sheet.locator(".sheet__meta")).to_contain_text("10:34")
    expect(sheet.locator(".sheet__meta .badge__label")).to_have_text("Direct")
    item = lambda name: sheet.locator(".menu__item").filter(has_text=name)  # noqa: E731
    expect(item("Move up")).to_be_disabled()
    expect(item("Move up")).to_contain_text("Already first")
    item("Play next").click()
    expect(sheet).to_be_hidden()
    expect(more).to_be_focused()  # back to the trigger
    assert moves(server) == [c.MoveItems(("a",), "d", "p1")]
    server.core.sent.clear()
    more.click()
    item("Move to bottom").click()
    assert moves(server) == [c.MoveItems(("a",), None, "p1")]
    server.core.sent.clear()
    row(page, "Sintel").locator(".row__more").click()
    item("Play").first.click()
    assert sent(server, c.PlayItem) == [c.PlayItem("b")]
    server.core.sent.clear()
    row(page, "Sintel").locator(".row__more").click()
    item("Remove").click()
    assert sent(server, c.RemoveItems) == [c.RemoveItems(("b",), "p1")]
    expect(page.locator(".toast").last).to_have_text("Removed Sintel")
    # the current row cannot be played next; the last one cannot move down
    row(page, "Tears").locator(".row__more").click()
    expect(item("Play next")).to_contain_text("This item is playing")
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    row(page, "Cosmos").locator(".row__more").click()
    expect(item("Move down")).to_contain_text("Already last")
    expect(item("Move to bottom")).to_be_disabled()


def test_action_sheet_closes_on_back_and_when_the_item_goes(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    row(page, "Sintel").locator(".row__more").click()
    sheet = page.locator("#row-sheet")
    expect(sheet).to_be_visible()
    page.go_back()
    expect(sheet).to_be_hidden()
    assert page.evaluate("location.hash") == "#/"
    row(page, "Sintel").locator(".row__more").click()
    snap = library()
    gone = [x.item_id for x in ITEMS if x.item_id != "b"]
    server.core.emit(e.PlaylistsChanged(reordered(snap, gone)))
    expect(sheet).to_be_hidden()


def test_right_click_opens_the_sheet(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    row(page, "Sintel").locator(".row__title").click(button="right")
    expect(page.locator("#row-sheet .sheet__title")).to_have_text("Sintel")
    nothing_sent(server)


def test_offline_rows_send_nothing(page: Page, server: LiveServer) -> None:
    from aiohttp import WSCloseCode

    start(page, server, library())
    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    body = row(page, "Sintel").locator(".row__body")
    expect(body).to_have_attribute("aria-disabled", "true")
    # M7.22: rows are 64 px; keep the row clear of the peek player sheet before a forced click
    body.evaluate("n => n.scrollIntoView({block: 'center'})")
    body.click(force=True)
    body.focus()
    page.keyboard.press("Alt+ArrowUp")
    row(page, "Sintel").locator(".row__more").click()
    page.locator("#row-sheet .menu__item").filter(has_text="Remove").click(force=True)
    nothing_sent(server)


# ---- Reorder (M7.13.2) ---------------------------------------------------------------------------


def test_keyboard_reorder_keeps_focus_on_the_moved_row(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    row(page, "Sintel").locator(".row__body").focus()
    page.keyboard.press("Alt+ArrowDown")
    assert moves(server) == [c.MoveItems(("b",), "d", "p1")]
    server.core.emit(e.PlaylistsChanged(reordered(library(), ["a", "c", "b", "d"])))
    expect(page.locator("#view-playlist .row__title").nth(2)).to_have_text("Sintel")
    expect(row(page, "Sintel").locator(".row__body")).to_be_focused()
    server.core.sent.clear()
    page.keyboard.press("Alt+ArrowUp")
    assert moves(server) == [c.MoveItems(("b",), "c", "p1")]
    server.core.sent.clear()
    # the first row cannot move up
    row(page, "Bunny").locator(".row__body").focus()
    page.keyboard.press("Alt+ArrowUp")
    nothing_sent(server)


@pytest.fixture
def wide(browser: Browser, server: LiveServer) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 768, "height": 1024})
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    yield pg
    ctx.close()
    assert not errors


def test_mouse_drag_on_the_grip(wide: Page, server: LiveServer) -> None:
    start(wide, server, library())
    grip = row(wide, "Bunny").locator(".row__grip")
    expect(grip).to_be_visible()
    # md: the list column is under 30rem, so no track chips (M7.18.5, designer D7)
    expect(row(wide, "Tears").locator(".row__chip").first).to_be_hidden()
    x, y = center(wide, grip)
    _, ty = center(wide, row(wide, "Cosmos"))
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x, y + 3)  # under the 6 px threshold: not lifted yet
    expect(row(wide, "Bunny")).not_to_have_attribute("data-lifted", "")
    wide.mouse.move(x, ty - 5, steps=8)
    expect(row(wide, "Bunny")).to_have_attribute("data-lifted", "")
    expect(row(wide, "Cosmos")).to_have_attribute("data-drop", "before")
    wide.mouse.up()
    assert moves(server) == [c.MoveItems(("a",), "d", "p1")]
    expect(row(wide, "Bunny")).not_to_have_attribute("data-lifted", "")
    expect(wide.locator("[data-drop]")).to_have_count(0)
    server.core.sent.clear()
    # to the end
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x, ty + 40, steps=8)
    expect(row(wide, "Cosmos")).to_have_attribute("data-drop", "after")
    wide.mouse.up()
    assert moves(server) == [c.MoveItems(("a",), None, "p1")]
    server.core.sent.clear()
    # Esc cancels; dropping far outside the list cancels; dropping in place sends nothing
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x, ty, steps=6)
    wide.keyboard.press("Escape")
    expect(row(wide, "Bunny")).not_to_have_attribute("data-lifted", "")
    wide.mouse.up()
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x + 600, y, steps=6)
    wide.mouse.up()
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x, y + 12, steps=4)
    wide.mouse.up()
    nothing_sent(server)
    assert wide.locator("#row-sheet").is_hidden()


def test_drag_survives_updates_and_renders_after(wide: Page, server: LiveServer) -> None:
    start(wide, server, library())
    x, y = center(wide, row(wide, "Bunny").locator(".row__grip"))
    _, ty = center(wide, row(wide, "Cosmos"))
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x, ty - 5, steps=8)
    server.core.emit(e.PlaylistsChanged(reordered(library(), ["b", "a", "c", "d"])))
    time.sleep(0.3)
    expect(row(wide, "Bunny")).to_have_attribute("data-lifted", "")
    assert titles(wide)[0] == "Big Buck Bunny"  # not re-rendered under the finger
    wide.mouse.up()
    expect(wide.locator("#view-playlist .row__title").first).to_have_text("Sintel")
    # the drop used the order the user saw
    assert moves(server) == [c.MoveItems(("a",), "d", "p1")]


# Real touch input (CDP Input.dispatchTouchEvent): the browser's own pointer and scroll logic.


@pytest.fixture
def phone(browser: Browser, server: LiveServer) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 360, "height": 740}, has_touch=True)
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    yield pg
    ctx.close()
    assert not errors


def touch(page: Page, cdp: Any, kind: str, x: float = 0, y: float = 0) -> None:
    points = [] if kind == "touchEnd" else [{"x": x, "y": y}]
    cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})


def test_touch_long_press_drag_on_a_phone(phone: Page, server: LiveServer) -> None:
    start(phone, server, library())
    cdp = phone.context.new_cdp_session(phone)
    # M7.22: rows are 64 px; bring the list up so the drop stays clear of the auto-scroll zone
    phone.evaluate(
        "window.scrollBy(0, document.querySelector('#view-playlist .row')"
        ".getBoundingClientRect().top - 200)"
    )
    x, y = center(phone, row(phone, "Bunny").locator(".row__title"))
    _, ty = center(phone, row(phone, "Sintel"))  # clear of the auto-scroll zone over the sheet
    touch(phone, cdp, "touchStart", x, y)
    time.sleep(0.6)  # long-press: 400 ms
    expect(row(phone, "Bunny")).to_have_attribute("data-lifted", "")
    for i in range(1, 9):
        touch(phone, cdp, "touchMove", x, y + (ty + 10 - y) * i / 8)
    expect(row(phone, "Tears")).to_have_attribute("data-drop", "before")
    scroll = phone.evaluate("document.scrollingElement.scrollTop")
    touch(phone, cdp, "touchEnd")
    assert moves(server) == [c.MoveItems(("a",), "c", "p1")]
    assert phone.evaluate("document.scrollingElement.scrollTop") == scroll
    nothing = [x for x in server.core.sent if isinstance(x, c.PlayItem)]
    assert nothing == []  # the release is not a tap


def test_touch_long_press_without_moving_opens_the_sheet(phone: Page, server: LiveServer) -> None:
    start(phone, server, library())
    cdp = phone.context.new_cdp_session(phone)
    x, y = center(phone, row(phone, "Sintel").locator(".row__title"))
    touch(phone, cdp, "touchStart", x, y)
    time.sleep(0.6)
    touch(phone, cdp, "touchEnd")
    expect(phone.locator("#row-sheet .sheet__title")).to_have_text("Sintel")
    nothing_sent(server)  # the click after the release does not reach the sheet under the finger
    phone.keyboard.press("Escape")
    # a short tap plays; a quick swipe scrolls and does not lift
    touch(phone, cdp, "touchStart", x, y)
    touch(phone, cdp, "touchEnd")
    assert sent(server, c.PlayItem) == [c.PlayItem("b")]
    server.core.sent.clear()
    touch(phone, cdp, "touchStart", x, y)
    touch(phone, cdp, "touchMove", x, y - 60)
    time.sleep(0.6)
    expect(row(phone, "Sintel")).not_to_have_attribute("data-lifted", "")
    touch(phone, cdp, "touchEnd")
    nothing_sent(server)


def test_touch_long_press_in_shuffled_queue_opens_the_sheet(
    phone: Page, server: LiveServer
) -> None:
    movies = dataclasses.replace(library().playlists.playlists[0], shuffle=True)
    snap = library(playlists=dataclasses.replace(library().playlists, playlists=(movies,)))
    start(phone, server, snap, "#/queue")
    cdp = phone.context.new_cdp_session(phone)
    x, y = center(phone, phone.locator("#view-queue .row__title").nth(1))
    touch(phone, cdp, "touchStart", x, y)
    time.sleep(0.6)
    expect(phone.locator("#view-queue .row").nth(1)).not_to_have_attribute("data-lifted", "")
    touch(phone, cdp, "touchEnd")
    expect(phone.locator("#row-sheet")).to_be_visible()
    nothing_sent(server)


def test_second_finger_cancels_the_drag(phone: Page, server: LiveServer) -> None:
    start(phone, server, library())
    cdp = phone.context.new_cdp_session(phone)
    x, y = center(phone, row(phone, "Bunny").locator(".row__title"))
    touch(phone, cdp, "touchStart", x, y)
    time.sleep(0.6)
    touch(phone, cdp, "touchMove", x, y + 70)
    cdp.send(
        "Input.dispatchTouchEvent",
        {
            "type": "touchStart",
            "touchPoints": [{"x": x, "y": y + 70, "id": 0}, {"x": 40, "y": 400, "id": 1}],
        },
    )
    expect(row(phone, "Bunny")).not_to_have_attribute("data-lifted", "")
    touch(phone, cdp, "touchEnd")
    nothing_sent(server)


@pytest.mark.parametrize(("width", "text"), [(320, "100%"), (360, "200%")])
def test_no_horizontal_scroll_at_320_and_200_percent_text(
    browser: Browser, server: LiveServer, width: int, text: str
) -> None:
    """Designer D7: at 200 % text the rows wrap and the view tabs stack (rem container queries)."""
    ctx = browser.new_context(viewport={"width": width, "height": 740})
    pg = ctx.new_page()
    start(pg, server, library())
    pg.evaluate(f"document.documentElement.style.setProperty('font-size', '{text}')")
    pg.wait_for_timeout(200)
    assert pg.evaluate("document.scrollingElement.scrollWidth") <= width
    stacked = pg.evaluate(
        "getComputedStyle(document.querySelector('.app-nav .segmented')).gridAutoFlow"
    )
    assert stacked == ("row" if text == "200%" else "column")
    ctx.close()


# ---- Tester additions (M7.13) --------------------------------------------------------------------


def test_odd_titles_are_text_not_html(page: Page, server: LiveServer) -> None:
    odd = (
        e.QueueEntry(item_id="h", title="<img src=x onerror=window.__x=1>&amp;", duration=0.0),
        e.QueueEntry(item_id="r", title="שלום عربي", duration=10.0, resume_position=99.0),
        e.QueueEntry(item_id="l", title="L" * 400, duration=None),
        e.QueueEntry(item_id="q", title="a\"b'c]#x", duration=5.0),
    )
    pl = e.PlaylistInfo(playlist_id='p"1', name="Odd", entries=odd)
    snap = library(
        playlists=e.PlaylistsState(playlists=(pl,), active_id='p"1'),
        queue=e.QueueState(entries=odd, current_item_id="q"),
    )
    start(page, server, snap)
    assert page.evaluate("window.__x") is None
    assert page.locator("#view-playlist .row").count() == 4
    assert "<img" in titles(page)[0]
    assert page.evaluate("document.scrollingElement.scrollWidth") <= page.viewport_size["width"]
    page.locator("#view-playlist .row__more").nth(3).click()
    expect(page.locator("#row-sheet")).to_be_visible()


def test_ctrl_alt_arrow_does_not_reorder(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    row(page, "Sintel").locator(".row__body").focus()
    page.keyboard.press("Control+Alt+ArrowDown")
    page.keyboard.press("Alt+ArrowDown")
    assert len(moves(server)) == 1


def test_alt_arrow_offline_sends_nothing(page: Page, server: LiveServer) -> None:
    from aiohttp import WSCloseCode

    start(page, server, library())
    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    server.core.sent.clear()
    row(page, "Sintel").locator(".row__body").focus()
    page.keyboard.press("Alt+ArrowDown")
    nothing_sent(server)


@pytest.mark.parametrize("width", [320, 360, 399, 400, 699, 700, 1024])
def test_list_never_overflows_at_breakpoints(
    browser: Browser, server: LiveServer, width: int
) -> None:
    """The list views stay inside the viewport. Header, player bar and device card overflow at
    150 %/200 % text (M7.12 / M7.17.3 scope) and are deliberately not asserted here."""
    ctx = browser.new_context(viewport={"width": width, "height": 800})
    pg = ctx.new_page()
    start(pg, server, library())
    for text in ("100%", "150%", "200%"):
        pg.evaluate(f"document.documentElement.style.setProperty('font-size', '{text}')")
        pg.wait_for_timeout(100)
        over = pg.evaluate(
            "[...document.querySelectorAll('#view-playlist *')].filter(el => "
            "el.getBoundingClientRect().right > innerWidth + 1).length"
        )
        assert over == 0, (width, text)
    ctx.close()


def test_drag_outside_and_pointercancel_send_nothing(wide: Page, server: LiveServer) -> None:
    start(wide, server, library())
    x, y = center(wide, row(wide, "Bunny").locator(".row__grip"))
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x, y + 80, steps=4)
    wide.mouse.move(760, y + 80, steps=3)
    wide.mouse.up()
    wide.wait_for_timeout(100)
    for sent_cmd in server.core.sent:
        assert not isinstance(sent_cmd, c.PlayItem)
    server.core.sent.clear()
    wide.mouse.move(x, y)
    wide.mouse.down()
    wide.mouse.move(x, y + 80, steps=4)
    wide.evaluate(
        "document.querySelector('[data-lifted]')?.dispatchEvent("
        "new PointerEvent('pointercancel',{bubbles:true,pointerId:1}))"
    )
    wide.mouse.up()
    expect(wide.locator("[data-lifted]")).to_have_count(0)
    assert not [x for x in server.core.sent if isinstance(x, c.PlayItem)]


def test_shown_playlist_deleted_falls_back_to_active(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    snap = library()
    only = dataclasses.replace(snap.playlists, playlists=snap.playlists.playlists[:1])
    server.core.emit(e.PlaylistsChanged(only))
    expect(page.locator("#view-playlist .row")).to_have_count(4)


# ==== merged from test_web_m720_browser.py ==============================
# M7.20: open points from M7 in a real browser (``-m web``).
#
# 200 % text without horizontal overflow (M7.20.2), the lg tab menu by keyboard (M7.20.3), the
# filtered meta line and match count (M7.20.4), Mini while connecting and the device card before
# the first snapshot (M7.20.5), and the Library: the player squeeze under the selection bar
# (M7.20.7), the folder toggle (M7.20.8), "Select all files" (M7.20.9), the Continue card
# (M7.20.10), "New playlist" adoption and Show more across a snapshot (M7.20.11); the tracks
# sheet's delay guard and polish (M7.20.12). Same live listener and streaming fake core as M7.13+.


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


LG = pytest.mark.parametrize("sized", [(1280, 800)], indirect=True)
PHONE = pytest.mark.parametrize("sized", [(360, 740)], indirect=True)


# ---- M7.20.2: 200 % text ---------------------------------------------------------------------


@pytest.mark.parametrize("width", [320, 360, 400, 700, 768, 1024, 1280])
def test_no_page_overflow_with_200_percent_text(
    browser: Browser, server: LiveServer, width: int
) -> None:
    ctx = browser.new_context(viewport={"width": width, "height": 800}, bypass_csp=True)
    pg = ctx.new_page()
    try:
        start(pg, server, library())
        pg.add_style_tag(content="html{font-size:200% !important}")
        pg.wait_for_timeout(200)
        over = pg.evaluate(
            """() => [...document.querySelectorAll('#shell *')]
                .filter((n) => n.checkVisibility() && n.getBoundingClientRect().right > innerWidth + 1)
                .map((n) => n.id || n.getAttribute('class'))"""
        )
        assert over == []
        assert pg.evaluate("document.documentElement.scrollWidth") <= width
        if 700 <= width < 1024:  # md: the list column keeps a usable width beside the card
            box = pg.locator("#view-playlist").bounding_box()
            assert box is not None and box["width"] >= 240
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [700, 768, 1024, 1280])
def test_100_percent_text_keeps_the_md_and_lg_sizes(
    browser: Browser, server: LiveServer, width: int
) -> None:
    ctx = browser.new_context(viewport={"width": width, "height": 800})
    pg = ctx.new_page()
    try:
        start(pg, server, library())
        box = pg.locator("#player").bounding_box()
        assert box is not None
        if width < 1024:
            assert box["width"] == 320  # --np-card-w
        else:
            secondary = pg.locator(".player__secondary").bounding_box()
            assert secondary is not None and secondary["height"] <= 48  # one row of buttons
    finally:
        ctx.close()


# ---- M7.20.4: search count -------------------------------------------------------------------


def test_meta_text_pure(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """const E = (id, d) => ({item_id: id, title: id, duration: d});
           const es = [E('a', 600), E('b', 600), E('c', 600)];
           return [D.metaText(es), D.metaText(es, false, 2), D.metaText(es, true, 0),
                   D.metaText([E('a', 1)], false, 1)];""",
    )
    assert got == ["3 items - 30m 00s", "2 of 3 items", "0 of 3 items - shuffled", "1 of 1 item"]


def test_filtered_meta_and_match_count(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    meta = page.locator("#view-playlist .list-meta").first
    found = page.locator("#view-playlist .sr-only[role=status]")
    expect(meta).to_have_text("4 items - 37m 36s+")
    expect(found).to_have_text("")
    page.click("#more-btn")
    page.click("#search-item")
    page.fill("#search", "s")  # Sintel, Tears of Steel, Cosmos Laundromat (case-insensitive)
    expect(meta).to_have_text("3 of 4 items")
    expect(found).to_have_text("3 of 4 items")
    page.fill("#search", "tears")
    expect(meta).to_have_text("1 of 4 items")
    expect(found).to_have_text("1 of 4 items")
    page.fill("#search", "zzz")
    expect(meta).to_have_text("0 of 4 items")
    expect(found).to_have_text("")  # the no-match card speaks instead
    expect(page.locator("#view-playlist .list-nomatch")).to_have_text('No titles match "zzz"')
    page.locator("#search").press("Escape")
    expect(meta).to_have_text("4 items - 37m 36s+")
    expect(found).to_have_text("")


# ---- M7.20.5: connecting ---------------------------------------------------------------------


@pytest.fixture
def held(browser: Browser) -> Iterator[tuple[Page, list[WebSocketRoute]]]:
    """A 360 x 740 page whose socket is held open by the test until it connects it."""
    ctx = browser.new_context(viewport={"width": 360, "height": 740})
    pg = ctx.new_page()
    routes: list[WebSocketRoute] = []
    pg.route_web_socket("**/api/ws", lambda ws: routes.append(ws))
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    yield pg, routes
    ctx.close()
    assert not errors


def test_player_is_mini_and_card_connecting_until_the_snapshot(
    held: tuple[Page, list[WebSocketRoute]], server: LiveServer
) -> None:
    page, routes = held
    server.core.state = library()
    page.goto(server.url)
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#shell")).to_be_visible()
    expect(page.locator("#shell")).to_have_attribute("data-link", "connecting")
    expect(page.locator("#player")).to_have_attribute("data-detent", "mini")
    card = page.locator("#device-card")
    expect(card).to_have_attribute("aria-label", "Device: Choose a device, Connecting...")
    expect(card.locator(".device-card__status-text")).to_have_text("Connecting...")
    assert page.evaluate("localStorage.getItem('cp.detent')") != "mini"  # not saved
    routes[0].connect_to_server()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    expect(page.locator("#player")).to_have_attribute("data-detent", "peek")  # 740 px tall
    expect(card).to_have_attribute(
        "aria-label", "Device: Living Room TV, Chromecast Ultra - Connected"
    )


def test_user_choice_while_connecting_is_kept(
    held: tuple[Page, list[WebSocketRoute]], server: LiveServer
) -> None:
    page, routes = held
    server.core.state = library()
    page.goto(server.url)
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#player")).to_have_attribute("data-detent", "mini")
    page.click("#player-handle")  # Mini -> Peek: the user's choice ends the squeeze
    expect(page.locator("#player")).to_have_attribute("data-detent", "peek")
    page.click("#player-handle")
    expect(page.locator("#player")).to_have_attribute("data-detent", "expanded")
    routes[0].connect_to_server()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    expect(page.locator("#player")).to_have_attribute("data-detent", "expanded")


# ---- M7.20.7: the player squeeze under the Library bar ----------------------------------------


def detent(page: Page) -> Any:
    return page.locator("#player")


def test_library_bar_drops_the_player_to_mini_without_saving(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    expect(detent(page)).to_have_attribute("data-detent", "peek")
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    expect(bar(page)).to_be_visible()
    expect(detent(page)).to_have_attribute("data-detent", "mini")
    assert page.evaluate("localStorage.getItem('cp.detent')") == "peek"
    # another tab: the bar is not on screen, the player comes back
    page.locator("#tab-playlist").click()
    expect(detent(page)).to_have_attribute("data-detent", "peek")
    page.locator("#tab-library").click()
    expect(detent(page)).to_have_attribute("data-detent", "mini")
    page.get_by_role("button", name="Clear selection").click()
    expect(detent(page)).to_have_attribute("data-detent", "peek")


def test_handle_during_the_squeeze_wins_until_the_bar_goes(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    expect(detent(page)).to_have_attribute("data-detent", "mini")
    page.click("#player-handle")
    expect(detent(page)).to_have_attribute("data-detent", "peek")
    lib_row(page, "Ep 2.mkv").locator("button.lib-row__body").click()  # still the same squeeze
    expect(detent(page)).to_have_attribute("data-detent", "peek")
    page.get_by_role("button", name="Clear selection").click()
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()  # a new one
    expect(detent(page)).to_have_attribute("data-detent", "mini")


# ---- M7.20.8: the folder toggle --------------------------------------------------------------


def test_folder_toggle_selects_without_opening(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = make_lib(tmp_path)
    open_library(page, server, root)
    toggle = page.get_by_role("button", name="Select folder Season 2")
    expect(toggle).to_have_attribute("aria-pressed", "false")
    box = toggle.bounding_box()
    assert box is not None and box["width"] >= 44 and box["height"] >= 44
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    expect(bar(page).locator(".selection-bar__count")).to_have_text("1 selected")
    expect(lib_row(page, "Season 2").locator("button.lib-row__body")).to_have_attribute(
        "aria-label", "Season 2, folder, selected"
    )
    expect(lib_row(page, "Ep 1.mkv")).to_be_visible()  # still in the root: not opened
    toggle.press("Space")  # keyboard: a native button
    expect(toggle).to_have_attribute("aria-pressed", "false")
    expect(bar(page)).to_be_hidden()
    toggle.press("Enter")
    page.get_by_label("Add to playlist", exact=True).select_option("p1")
    bar_button(page, "Add to playlist").click()
    assert sent(server, c.ImportFolder) == [c.ImportFolder(root / "Season 2", "p1", recursive=True)]
    # the name still opens the folder
    lib_row(page, "Season 2").locator("button.lib-row__body").click()
    expect(lib_row(page, "S2E1.mp4")).to_be_visible()
    assert page.get_by_role("button", name="Select folder Extras").count() == 0  # not in here


# ---- M7.20.9: Select all files ---------------------------------------------------------------


def test_select_all_files_of_the_filtered_page(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    all_files = page.get_by_role("button", name="Select all files")
    page.get_by_label("Filter this folder").fill("ep 1")
    all_files.click()
    expect(bar(page).locator(".selection-bar__count")).to_have_text("2 selected")
    expect(all_files).to_have_attribute("aria-disabled", "true")
    expect(all_files).to_have_attribute("title", "Every file here is selected")
    page.get_by_label("Filter this folder").fill("")
    expect(all_files).not_to_have_attribute("aria-disabled", "true")
    all_files.click()  # media files only: not the folders, the M3U or notes.txt
    expect(bar(page).locator(".selection-bar__count")).to_have_text("3 selected")
    expect(lib_row(page, "Shows.m3u8").locator("button.lib-row__body")).to_have_attribute(
        "aria-pressed", "false"
    )
    bar_button(page, "Play next").click()
    (cmd,) = sent(server, c.PlayNext)
    assert paths(cmd) == ["Ep 1.mkv", "Ep 2.mkv", "Ep 10.mkv"]
    # a folder without videos has no button
    lib_row(page, "Extras").locator("button.lib-row__body").click()
    expect(page.locator("#view-library .list-nomatch")).to_have_text("No videos in this folder.")
    expect(all_files).to_be_hidden()


# ---- M7.20.10: the Continue card -------------------------------------------------------------


def test_continue_candidate_pure(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """const P = (id, rem, at, entries) => ({playlist_id: id, name: id, remembered_item_id: rem,
                                                 stopped_at: at, entries});
           const E = (id) => ({item_id: id, title: id});
           const S = (active, lists, state = 'idle', current = null) => ({
             playlists: {active_id: active, playlists: lists}, state,
             queue: {current_item_id: current, entries: []}});
           const id = (s) => { const c = D.continueCandidate(s); return c && [c.playlist.playlist_id, c.entry.item_id, c.stoppedAt]; };
           const a = P('a', 'x', 5, [E('x')]), b = P('b', 'y', null, [E('y')]);
           return [
             id(S('b', [a, b])),                     // the active playlist first
             id(S('z', [a, b])),                     // else list order
             id(S('a', [P('a', 'gone', 1, [E('x')]), b])),  // a remembered item no longer there
             id(S('a', [a], 'playing', 'x')),        // on now: hidden
             id(S('a', [a], 'stopped', 'x')),        // stopped: shown
             id(S('a', [P('a', null, 3, [E('x')])])),
             id({playlists: {active_id: null, playlists: []}, state: 'idle', queue: {}}),
           ];""",
    )
    assert got == [["b", "y", 0], ["a", "x", 5], ["b", "y", 0], None, ["a", "x", 5], None, None]


def test_continue_card_resumes_and_hides(page: Page, server: LiveServer, tmp_path: Path) -> None:
    open_library(page, server, make_lib(tmp_path))
    card = page.locator("#view-library .continue-card")
    expect(card).to_be_visible()
    expect(card).to_have_attribute("aria-label", "Continue: Sintel")
    expect(card.locator(".continue-card__title")).to_have_text("Sintel")
    expect(card.locator(".continue-card__detail")).to_have_text("Stopped at 7:24 of 14:48 - Movies")
    progress = card.locator(".continue-card__progress")
    assert progress.evaluate("n => n.style.getPropertyValue('--progress')") == "0.5"
    resume = card.get_by_role("button", name="Resume Sintel")
    resume.click()
    assert sent(server, c.PlayItem) == [c.PlayItem("b", resume=True)]
    # Sintel loads: the player has it now
    server.core.emit(
        e.QueueChanged(dataclasses.replace(server.core.state.queue, current_item_id="b"))
    )
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(card).to_be_hidden()
    server.core.emit(e.StateChanged(e.PlayerState.IDLE))
    expect(card).to_be_visible()


def test_continue_card_resume_off_and_missing(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = make_lib(tmp_path)
    snap = snap_with(root)
    off = dataclasses.replace(snap.settings, resume_on_play=False)
    start(page, server, dataclasses.replace(snap, settings=off), route="#/library")
    card = page.locator("#view-library .continue-card")
    detail = card.locator(".continue-card__detail")
    expect(detail).to_have_text("Starts from the beginning (resume is off in Settings)")
    progress = card.locator(".continue-card__progress")
    assert progress.evaluate("n => n.style.getPropertyValue('--progress')") == "0"
    # the remembered file is gone
    movies = snap.playlists.playlists[0]
    gone = tuple(
        dataclasses.replace(x, missing=True) if x.item_id == "b" else x for x in movies.entries
    )
    pls = dataclasses.replace(
        snap.playlists,
        playlists=(dataclasses.replace(movies, entries=gone), *snap.playlists.playlists[1:]),
    )
    server.core.emit(e.PlaylistsChanged(pls))
    expect(detail).to_have_text("The file was not found.")
    resume = card.get_by_role("button", name="Resume Sintel")
    expect(resume).to_have_attribute("aria-disabled", "true")
    expect(resume).to_have_attribute("title", "The file was not found.")
    resume.click(force=True)
    nothing_sent(server)


def test_no_continue_card_without_a_remembered_item(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    root = make_lib(tmp_path)
    snap = snap_with(root)
    plain = tuple(dataclasses.replace(p, remembered_item_id=None) for p in snap.playlists.playlists)
    open_library(page, server, root, playlists=dataclasses.replace(snap.playlists, playlists=plain))
    expect(lib_rows(page).first).to_be_visible()
    expect(page.locator("#view-library .continue-card")).to_be_hidden()


# ---- M7.20.11: New playlist adoption, Show more across a snapshot ------------------------------


def test_new_playlist_ignores_another_clients_playlist(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    page.get_by_label("Add to playlist", exact=True).select_option(label="New playlist")
    server.core.hold = True
    bar_button(page, "Add to playlist").click()
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist("Videos")]
    snap = server.core.state
    theirs = e.PlaylistInfo(playlist_id="p8", name="Kids", entries=())
    with_theirs = (*snap.playlists.playlists, theirs)
    server.core.emit(e.PlaylistsChanged(dataclasses.replace(snap.playlists, playlists=with_theirs)))
    page.wait_for_timeout(300)
    assert not [x for x in server.core.sent if isinstance(x, c.AddItems)]
    ours = e.PlaylistInfo(playlist_id="p9", name="Videos", entries=())
    server.core.emit(
        e.PlaylistsChanged(dataclasses.replace(snap.playlists, playlists=(*with_theirs, ours)))
    )
    (done,) = server.core.held
    server.loop.call_soon_threadsafe(done, "p9")  # M7.21.4: the reply names it
    (items,) = sent(server, c.AddItems)
    assert paths(items) == ["Ep 1.mkv"] and items.playlist_id == "p9"


def test_show_more_survives_a_snapshot(page: Page, server: LiveServer, tmp_path: Path) -> None:
    root = tmp_path / "Big"
    root.mkdir()
    for i in range(1, 206):
        (root / f"clip {i}.mp4").write_bytes(b"")
    open_library(page, server, root)
    page.get_by_role("button", name="Show more").click()
    expect(lib_rows(page)).to_have_count(205)
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if "/api/browse" in r.url else None)
    server.close_sockets(1011)  # the reconnect brings a fresh snapshot, which refreshes the folder
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online", timeout=15000)
    expect(page.locator("#view-library .lib-list:not([hidden]) .lib-row").last).to_contain_text(
        "clip 205.mp4"
    )
    expect(lib_rows(page)).to_have_count(205)
    assert any("limit=205" in u for u in requests)


# ---- M7.20.12: the tracks sheet --------------------------------------------------------------


def test_delay_values_never_land_while_switching(page: Page, server: LiveServer) -> None:
    from helpers.web_browser import start_tracks

    start_tracks(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    page.locator("#tracks-sheet [role=radio]", has_text="German").click()
    sent(server, c.SelectSubtitle)
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(page.locator("#player-status")).to_have_text("Switching subtitles...")
    server.core.sent.clear()
    field = page.locator("#delay-input")
    expect(field).to_have_attribute("aria-disabled", "true")
    page.fill("#delay-input", "3", force=True)  # fill() skips beforeinput
    field.press("Enter")
    field.evaluate("n => { n.value = '5'; n.dispatchEvent(new Event('change')); }")
    page.get_by_role("button", name="Delay +1 s").click(force=True)
    page.get_by_role("button", name="Reset").click(force=True)
    nothing_sent(server, 0.8)  # longer than the 400 ms debounce
    expect(field).to_have_value("+0.0 s")
    expect(page.locator("#player-status")).to_have_text("Switching subtitles...")


@LG
def test_reset_stays_on_the_delay_row_in_the_lg_panel(sized: Page, server: LiveServer) -> None:
    from helpers.web_browser import start_tracks

    start_tracks(sized, server)
    sized.click("#p-subtitles")
    row = sized.locator(".tracks__delay")
    expect(row).to_be_visible()
    tops = row.evaluate(
        "n => [...n.children].map((c) => Math.round(c.getBoundingClientRect().top))"
    )
    assert len(set(tops)) == 1, tops
    border = sized.locator(".tracks__radio[aria-checked=false]").first.evaluate(
        "n => getComputedStyle(n).borderTopColor"
    )
    assert border != "rgba(0, 0, 0, 0)"  # unselected rows have an edge (polish 6)


# ==== merged from test_web_m721_browser.py ==============================
# M7.21 in the browser: 200 % text polish of the lg bar and the device card (M7.21.2), the
# delay row at 360 px (M7.21.3), "New playlist" adopting only the id its reply names (M7.21.4).
# M7.21.5's sentence is checked by the Continue card tests above (merged from the M7.20 file).

BOX = "n => { const r = n.getBoundingClientRect(); return [r.left, r.right, r.width]; }"

# Every word of the status text sits on one line: a word split by a line break has two boxes.
WORDS_WHOLE = """n => {
  const text = n.firstChild && n.firstChild.nodeType === 3 ? n.firstChild : n;
  const node = text.nodeType === 3 ? text : n.childNodes[0];
  const out = [];
  for (const m of node.textContent.matchAll(/\\S+/g)) {
    const r = document.createRange();
    r.setStart(node, m.index);
    r.setEnd(node, m.index + m[0].length);
    if (r.getClientRects().length !== 1) out.push(m[0]);
  }
  return out;
}"""


@pytest.fixture
def big(browser: Browser, request: pytest.FixtureRequest) -> Iterator[Page]:
    """A page at ``(width, text %)``; 200 % sets the root font size like the M7.20.2 tests."""
    width, pct = request.param
    ctx = browser.new_context(viewport={"width": width, "height": 800}, bypass_csp=True)
    pg = ctx.new_page()
    pg.pct = pct  # type: ignore[attr-defined]
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    yield pg
    ctx.close()
    assert not errors


def _text(pg: Page) -> None:
    pg.add_style_tag(content=f"html{{font-size:{pg.pct}% !important}}")  # type: ignore[attr-defined]
    pg.wait_for_timeout(200)


# ---- M7.21.2 --------------------------------------------------------------------------------


@pytest.mark.parametrize("big", [(1024, 200), (1280, 200), (1024, 100), (1280, 100)], indirect=True)
@pytest.mark.parametrize("value", [0.0, 1.0, 0.4])
def test_lg_bar_seek_thumb_clear_of_the_badge_and_volume_usable(
    big: Page, server: LiveServer, value: float
) -> None:
    snap = playing()
    snap = dataclasses.replace(
        snap, progress=dataclasses.replace(snap.progress, position=snap.progress.duration * value)
    )
    start(big, server, snap)
    _text(big)
    badge = big.locator("#player-badge")
    expect(badge).to_be_visible()
    seek = big.locator("#seek")
    thumb = seek.locator(".slider__thumb")
    _left, badge_right, _w = badge.evaluate(BOX)
    t_left, _r, t_width = thumb.evaluate(BOX)
    grown = (t_width * 1.17 - t_width) / 2  # dragged: scale(1.17)
    assert t_left - grown >= badge_right, (t_left, badge_right)
    s_left, s_right, _sw = seek.evaluate(BOX)
    assert s_left < s_right
    *_x, vol = big.locator("#volume").evaluate(BOX)
    assert vol >= 96  # the slider is more than its thumb


@pytest.mark.parametrize(
    "big", [(768, 200), (1024, 200), (1280, 200), (768, 100), (1024, 100)], indirect=True
)
@pytest.mark.parametrize(
    "status", [e.PlayerState.PLAYING, e.PlayerState.DISCONNECTED, e.PlayerState.IDLE]
)
def test_device_card_status_keeps_whole_words(
    big: Page, server: LiveServer, status: e.PlayerState
) -> None:
    start(big, server, dataclasses.replace(playing(), state=status))
    _text(big)
    text = big.locator(".device-card__status-text").first
    expect(text).to_be_visible()
    assert text.evaluate(WORDS_WHOLE) == []
    assert big.evaluate("document.documentElement.scrollWidth") <= big.viewport_size["width"]  # type: ignore[index]


@pytest.mark.parametrize("big", [(1024, 100), (1280, 100), (768, 100), (360, 100)], indirect=True)
def test_device_icon_shows_at_100_percent_text(big: Page, server: LiveServer) -> None:
    start(big, server, playing())
    expect(big.locator(".device-card__icon").first).to_be_visible()


# ---- M7.21.3 --------------------------------------------------------------------------------


@pytest.mark.parametrize("big", [(360, 100), (400, 100), (1280, 100)], indirect=True)
def test_reset_stays_on_the_delay_row(big: Page, server: LiveServer) -> None:
    from helpers.web_browser import start_tracks

    start_tracks(big, server)
    if big.viewport_size["width"] < 1024:  # type: ignore[index]
        big.click("#player-handle")
    big.click("#p-subtitles")
    row = big.locator(".tracks__delay")
    expect(row).to_be_visible()
    boxes = row.evaluate(
        "n => [...n.children].map((c) => { const r = c.getBoundingClientRect();"
        " return [Math.round(r.top), r.width, r.height]; })"
    )
    assert len({top for top, _w, _h in boxes}) == 1, boxes
    assert all(w >= 44 and h >= 44 for _t, w, h in boxes), boxes  # targets stay 44
    field = big.locator("#delay-input")
    assert field.evaluate("n => n.scrollWidth <= n.clientWidth")  # "+0.0" is not clipped


# ---- M7.21.4: the playlist sheet --------------------------------------------------------------


def _with(snap: e.Snapshot, *extra: e.PlaylistInfo) -> e.PlaylistsChanged:
    return e.PlaylistsChanged(
        dataclasses.replace(snap.playlists, playlists=(*snap.playlists.playlists, *extra))
    )


def _create(page: Page, server: LiveServer, name: str) -> Any:
    sheet = open_sheet(page)
    sheet.get_by_role("button", name="New playlist").click()
    sheet.get_by_label("Playlist name").fill(name)
    sheet.get_by_label("Playlist name").press("Enter")
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist(name)]
    return sheet


def test_sheet_adopts_only_the_id_of_its_reply(page: Page, server: LiveServer) -> None:
    """Same name, same moment: another client's "Kids" arrives first and is not taken."""
    start(page, server, library())
    server.core.hold = True
    sheet = _create(page, server, "Kids")
    snap = library()
    theirs = e.PlaylistInfo(playlist_id="p7", name="Kids")
    ours = e.PlaylistInfo(playlist_id="p8", name="Kids")
    server.core.emit(_with(snap, theirs, ours))  # both before our reply (the core order)
    page.wait_for_timeout(300)
    pressed = sheet.locator(".playlist-choice[aria-pressed=true]")
    expect(pressed).not_to_contain_text("Kids")
    (done,) = server.core.held
    server.loop.call_soon_threadsafe(done, "p8")
    expect(pressed).to_have_count(1)
    expect(pressed).to_contain_text("Kids")
    expect(sheet.locator(".playlist-choice").nth(3)).to_have_attribute("aria-pressed", "true")


def test_sheet_reply_before_the_snapshot_adopts_when_it_arrives(
    page: Page, server: LiveServer
) -> None:
    start(page, server, library())
    server.core.created_id = "p8"
    _create(page, server, "Kids")
    page.wait_for_timeout(200)
    snap = library()
    server.core.emit(_with(snap, e.PlaylistInfo(playlist_id="p7", name="Kids")))
    page.wait_for_timeout(200)
    page.keyboard.press("Escape")
    expect(view(page).locator(".list-title")).not_to_have_text("Kids")
    server.core.emit(
        _with(
            snap,
            e.PlaylistInfo(playlist_id="p7", name="Kids"),
            e.PlaylistInfo(playlist_id="p8", name="Kids"),
        )
    )
    expect(view(page).locator(".list-title")).to_have_text("Kids")
    view(page).locator(".list-title__btn").click()
    titles = page.evaluate(
        """() => [...document.querySelectorAll('#playlist-sheet .playlist-choice')]
             .map((n) => n.getAttribute('aria-pressed'))"""
    )
    assert titles.count("true") <= 1


def test_sheet_null_id_adopts_nothing(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    before = view(page).locator(".list-title").inner_text()
    _create(page, server, "Kids")  # created_id None: the core did not create it
    server.core.emit(_with(library(), e.PlaylistInfo(playlist_id="p7", name="Kids")))
    page.wait_for_timeout(300)
    page.keyboard.press("Escape")
    expect(view(page).locator(".list-title")).to_have_text(before)


# ---- M7.21.4: the Library ---------------------------------------------------------------------


def test_library_adds_to_its_own_same_name_playlist(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    page.get_by_label("Add to playlist", exact=True).select_option(label="New playlist")
    server.core.hold = True
    bar_button(page, "Add to playlist").click()
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist("Videos")]
    snap = server.core.state
    theirs = e.PlaylistInfo(playlist_id="p8", name="Videos", entries=())
    server.core.emit(_with(snap, theirs))  # same name, another client's
    page.wait_for_timeout(400)
    assert not [x for x in server.core.sent if isinstance(x, c.AddItems)]
    ours = e.PlaylistInfo(playlist_id="p9", name="Videos", entries=())
    server.core.emit(_with(snap, theirs, ours))
    (done,) = server.core.held
    server.loop.call_soon_threadsafe(done, "p9")
    (items,) = sent(server, c.AddItems)
    assert paths(items) == ["Ep 1.mkv"] and items.playlist_id == "p9"


def test_library_null_id_sends_no_add_and_frees_the_bar(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    page.get_by_label("Add to playlist", exact=True).select_option(label="New playlist")
    bar_button(page, "Add to playlist").click()  # created_id None
    sent(server, c.CreatePlaylist)
    snap = server.core.state
    server.core.emit(_with(snap, e.PlaylistInfo(playlist_id="p9", name="Videos", entries=())))
    page.wait_for_timeout(400)
    assert not [x for x in server.core.sent if isinstance(x, c.AddItems)]
    expect(bar_button(page, "Add to playlist")).not_to_have_attribute("aria-disabled", "true")


def test_library_reconnect_frees_a_bar_whose_reply_was_lost(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    page.get_by_label("Add to playlist", exact=True).select_option(label="New playlist")
    server.core.hold = True
    button = bar_button(page, "Add to playlist")
    button.click()
    sent(server, c.CreatePlaylist)
    expect(button).to_have_attribute("aria-disabled", "true")
    server.close_sockets(1011)
    expect(page.locator("#shell")).to_have_attribute("data-link", "online", timeout=15000)
    expect(button).not_to_have_attribute("aria-disabled", "true")
    assert not [x for x in server.core.sent if isinstance(x, c.AddItems)]


# ==== merged from test_web_m723_browser.py ==============================
# M7.23.2-3: the Library selection bar on a phone. The Add button always reads "Add to playlist"
# (its accessible name names the target), the target select truncates a long name with an
# ellipsis, nothing overflows at 360 px with 100 % or 200 % text, and the default target is a new
# playlist, made only when Add is pressed.

SHOTS = os.environ.get("M723_SHOTS")  # a folder: save screenshots for a visual check


@pytest.mark.parametrize("text", ["100%", "200%"])
def test_bar_fits_a_phone_with_a_long_target(
    page: Page, server: LiveServer, tmp_path: Path, text: str
) -> None:
    open_with_long_name(page, server, tmp_path)
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    if text == "200%":  # after the pick: the bigger player covers the rows
        page.evaluate("document.documentElement.style.fontSize = '200%'")
    target = page.get_by_label("Add to playlist", exact=True)
    target.select_option("p1")
    add = bar_button(page, "Add to playlist")
    expect(add).to_have_text("Add to playlist")
    expect(add).to_have_attribute("aria-label", f"Add to playlist, {LONG}")
    got = geometry(page)
    if SHOTS:
        bar(page).screenshot(path=f"{SHOTS}/bar-{text[:-1]}.png")
    assert got["page"] and got["bar"], got
    assert got["overflow"] == "ellipsis"
    for part in got["parts"]:
        assert part["inside"] and not part["clipped"], part
        assert part["w"] >= 44 and part["h"] >= 44, part


def test_default_target_is_a_new_playlist_made_only_on_add(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    open_library(page, server, make_lib(tmp_path))  # the Playlist tab shows Movies
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    target = page.get_by_label("Add to playlist", exact=True)
    expect(target).to_have_value("\u0000new")
    expect(target.locator("option:checked")).to_have_text("New playlist")
    add = bar_button(page, "Add to playlist")
    expect(add).to_have_attribute("aria-label", "Add to playlist, new playlist")
    lib_row(page, "Ep 2.mkv").locator("button.lib-row__body").click()
    time.sleep(0.3)
    assert not [x for x in server.core.sent if isinstance(x, c.CreatePlaylist)]
    add.click()
    assert sent(server, c.CreatePlaylist) == [c.CreatePlaylist("Videos")]
    # a cleared selection forgets a picked target: the next one starts at "New playlist" again
    page.reload()
    expect(page.locator("#view-library .lib-view")).to_be_visible()
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    target.select_option("p2")
    bar(page).get_by_role("button", name="Clear selection").click()
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    expect(target).to_have_value("\u0000new")


# ---- M7.23.4: durations in the Library file rows ------------------------------------------------


def detail(page: Page, name: str) -> Any:
    return lib_row(page, name).locator(".lib-row__detail")


@pytest.mark.parametrize("text", ["100%", "200%"])
def test_library_rows_fill_in_durations_without_a_refresh(
    page: Page, server: LiveServer, tmp_path: Path, text: str
) -> None:
    root = make_lib(tmp_path)
    real = Path(os.path.realpath(root))
    long_name = real / f"{LONG}.mkv"
    long_name.write_bytes(b"")
    server.core.durations = {real / "Ep 1.mkv": 754.0}
    server.core.pending = True
    open_library(page, server, root)
    if text == "200%":
        page.evaluate("document.documentElement.style.fontSize = '200%'")
    expect(detail(page, "Ep 1.mkv")).to_have_text("12:34 - 0 B")
    expect(lib_row(page, "Ep 1.mkv").locator("button.lib-row__body")).to_have_attribute(
        "aria-label", "Ep 1.mkv, 12:34 - 0 B"
    )
    expect(detail(page, "Ep 2.mkv")).to_have_text("0 B")
    expect(lib_row(page, "Season 2").locator(".lib-row__detail")).to_be_hidden()
    # the core finds the others in the background: the rows follow, no reload, no tap
    server.core.durations.update(
        {real / "Ep 2.mkv": 3723.0, real / "Ep 10.mkv": 5.0, long_name: 7322.0}
    )
    expect(detail(page, "Ep 2.mkv")).to_have_text("1:02:03 - 0 B", timeout=8000)
    expect(detail(page, f"{LONG}.mkv")).to_have_text("2:02:02 - 0 B")
    asks = len(server.core.duration_asks)
    time.sleep(2.5)
    assert len(server.core.duration_asks) == asks  # nothing pending: no more fetches
    fits = page.evaluate(
        """() => [...document.querySelectorAll('#view-library .lib-row')].every((row) => {
          const r = row.getBoundingClientRect();
          return r.right <= document.documentElement.clientWidth + 0.5
            && [...row.querySelectorAll('.lib-row__detail')].every(
              (d) => d.scrollWidth <= d.clientWidth + 1);
        }) && document.documentElement.scrollWidth <= document.documentElement.clientWidth"""
    )
    if SHOTS:
        rows = page.locator("#view-library .lib-list:not([hidden])")
        rows.screenshot(path=f"{SHOTS}/lib-rows-{text[:-1]}.png")
    assert fits


def test_polling_stops_when_the_roots_are_shown(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    server.core.pending = True  # never resolves
    open_library(page, server, make_lib(tmp_path), make_lib(tmp_path, "Other"))
    lib_row(page, "Videos").locator(".lib-row__body").click()
    expect(lib_row(page, "Ep 1.mkv")).to_be_visible()
    page.locator("#view-library .crumb", has_text="Library").click()
    expect(lib_row(page, "Ep 1.mkv")).to_be_hidden()
    asks = len(server.core.duration_asks)
    time.sleep(2.5)
    assert len(server.core.duration_asks) == asks


# ---- the list menus stay open after a stray scroll event (root cause of the flaky
# test_more_menu_at_base_sorts_dedupes_and_removes) ----------------------------------------------


def test_menu_ignores_a_scroll_event_that_did_not_move_the_page(
    page: Page, server: LiveServer
) -> None:
    start(page, server, library())
    page.evaluate("document.body.style.paddingBottom = '2000px'")
    more = page.locator("#view-playlist .list-actions").get_by_role(
        "button", name="More", exact=True
    )
    menu = page.locator('.list-menu[aria-label="More"]')
    more.click()
    expect(menu).to_be_visible()
    page.evaluate("document.dispatchEvent(new Event('scroll'))")  # late event, page did not move
    page.wait_for_timeout(100)
    expect(menu).to_be_visible()
    page.evaluate("window.scrollBy(0, 40)")  # a real scroll still closes it
    expect(menu).to_be_hidden()


# ==== merged from test_web_m723_tester_browser.py ==============================
# M7.23 tester additions: bar at 320 px, poll cap of 30, menus close on real scroll / Esc.


@pytest.mark.parametrize("text", ["100%", "200%"])
def test_bar_fits_320px(page: Page, server: LiveServer, tmp_path, text: str) -> None:  # type: ignore[no-untyped-def]
    page.set_viewport_size({"width": 320, "height": 700})
    open_with_long_name(page, server, tmp_path)
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    if text == "200%":
        page.evaluate("document.documentElement.style.fontSize = '200%'")
    page.get_by_label("Add to playlist", exact=True).select_option("p1")
    expect(bar_button(page, "Add to playlist")).to_have_attribute(
        "aria-label", f"Add to playlist, {LONG}"
    )
    got = geometry(page)
    assert got["page"] and got["bar"], got
    for part in got["parts"]:
        assert part["inside"] and not part["clipped"], part
        assert part["w"] >= 44 and part["h"] >= 44, part


def test_polling_is_capped_at_30_per_folder(page: Page, server: LiveServer, tmp_path) -> None:  # type: ignore[no-untyped-def]
    server.core.pending = True  # never resolves
    page.clock.install()
    open_library(page, server, make_lib(tmp_path))
    expect(lib_row(page, "Ep 1.mkv")).to_be_visible()
    for _ in range(40):
        page.clock.run_for(2100)
        page.wait_for_timeout(30)
    page.wait_for_timeout(300)
    asks = len(server.core.duration_asks)
    assert 30 <= asks <= 33, asks  # 1 open + 30 polls (+ the roots/enter fetch), never more
    page.clock.run_for(20000)
    page.wait_for_timeout(300)
    assert len(server.core.duration_asks) == asks


@pytest.mark.parametrize("how", ["scroll", "escape", "press"])
def test_more_menu_closes_on_real_dismissals(page: Page, server: LiveServer, how: str) -> None:
    start(page, server, library())
    page.evaluate("document.body.style.paddingBottom = '2000px'")
    more = page.locator("#view-playlist .list-actions").get_by_role(
        "button", name="More", exact=True
    )
    menu = page.locator('.list-menu[aria-label="More"]')
    more.click()
    expect(menu).to_be_visible()
    if how == "scroll":
        page.evaluate("window.scrollBy(0, 40)")
    elif how == "escape":
        page.keyboard.press("Escape")
    else:
        page.mouse.click(5, 300)
    expect(menu).to_be_hidden()


# ---- M11.26.1: season/episode pill on phone rows (web-ui.md 5.5.1) -------------------------------

SE_MATCH = [
    ("Show.S01E02", "S01 - E02"),
    ("show s1e2", "S01 - E02"),
    ("Show S01.E02", "S01 - E02"),
    ("Show_S01-E02", "S01 - E02"),
    ("Show S01_E02", "S01 - E02"),
    ("Show S01 E02", "S01 - E02"),
    ("Show S01 - E02", "S01 - E02"),
    ("show.s01ep02", "S01 - E02"),
    ("Show Season 1 Episode 2", "S01 - E02"),
    ("Show.Season.01.Episode.02", "S01 - E02"),
    ("[Group] Show - S03E11 [1080p]", "S03 - E11"),
    ("Show S01E02E03", "S01 - E02"),
    ("Show S01E02-E03", "S01 - E02"),
    ("Show S00E05", "S00 - E05"),
    ("Show S02E100", "S02 - E100"),
    ("Season 2 Episode 3 then S05E06", "S02 - E03"),  # left-most of the two forms wins
    ("S05E06 then Season 2 Episode 3", "S05 - E06"),
]
SE_NO_MATCH = [
    "Movie 2019 1080p x264",
    "Movie.1920x1080",
    "Movie H.265 10bit",
    "Episode 5",
    "Show 1x02",
    "Mass1e2",
    "class1e2",
    "S01E1080p",
    "S2024E01",
    "",
]


def test_derived_season_episode(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    titles_in = [t for t, _ in SE_MATCH] + SE_NO_MATCH
    got = js(
        page,
        f"""
        const S = (await import('/static/js/strings.js')).S;
        return {titles_in!r}.map((t) => {{
          const se = D.seasonEpisode(t);
          return se === null ? null : S.seasonEpisode(se.season, se.episode);
        }});
        """,
    )
    assert got == [want for _, want in SE_MATCH] + [None] * len(SE_NO_MATCH)


SE_ENTRIES = (
    e.QueueEntry(item_id="i1", title="The Long Series Name S01E02 1080p WEB-DL", duration=2530.0),
    e.QueueEntry(item_id="i2", title="Plain Movie 2019", duration=888.0),
)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [360, 768, 1280])
def test_season_episode_pill_on_phone_rows_only(
    page: Page, server: LiveServer, width: int, scheme: str
) -> None:
    page.set_viewport_size({"width": width, "height": 800})
    page.emulate_media(color_scheme=scheme)
    lists = e.PlaylistsState(
        playlists=(e.PlaylistInfo(playlist_id="p1", name="Shows", entries=SE_ENTRIES),),
        active_id="p1",
    )
    start(page, server, playing(queue=e.QueueState(entries=SE_ENTRIES), playlists=lists))
    episode = row(page, "S01E02")
    expect(episode).to_be_visible()
    pill = episode.locator(".row__ep")
    plain = row(page, "Plain Movie").locator(".row__ep")
    expect(pill).to_have_text("S01 - E02")
    expect(pill).to_have_attribute("aria-hidden", "true")
    expect(plain).to_be_hidden()
    if width != 360:
        expect(pill).to_be_hidden()
        return
    expect(pill).to_be_visible()
    pill_box, dur_box = pill.bounding_box(), episode.locator(".row__dur").bounding_box()
    assert pill_box is not None and dur_box is not None
    assert pill_box["x"] > dur_box["x"] + dur_box["width"]  # after the duration on line 2
    assert abs(pill_box["y"] - dur_box["y"]) < dur_box["height"]  # same line at 360 px
    radius = pill.evaluate("(n) => getComputedStyle(n).borderTopLeftRadius")
    assert float(radius.removesuffix("px")) >= pill_box["height"] / 2  # pill shape
    name = episode.locator(".row__body").get_attribute("aria-label") or ""
    assert "S01 - E02" not in name  # not in the accessible name (5.5.1)


# ---- Tester additions (M11.26.1) -----------------------------------------------------------------

SE_MORE_MATCH = [
    ("Show S01 . E02", "S01 - E02"),  # three separators
    ("Show S01._-E02", "S01 - E02"),
    ("Show S01\tE02", "S01 - E02"),
    ("Show S01" + chr(0xA0) + "E02", "S01 - E02"),  # no-break space is \s
    ("Show (S1E2)", "S01 - E02"),
    ("[s01e02] Show", "S01 - E02"),
    ("Show_S01E02", "S01 - E02"),  # underscore is not a letter or digit
    ("x264.S01E02", "S01 - E02"),
    ("Show S01EP02", "S01 - E02"),
    ("show s01Ep002", "S01 - E02"),
    ("Show S01E999", "S01 - E999"),
    ("Show.S01E02.2160p.H.265", "S01 - E02"),
    ("Season1Episode2", "S01 - E02"),
    ("season 01 ep 02", "S01 - E02"),
    ("SEASON_1_EPISODE_2", "S01 - E02"),
    ("S01 E02 S03E04", "S01 - E02"),
    ("A" * 5000 + " S03E04", "S03 - E04"),
]
SE_MORE_NO_MATCH = [
    "Show S01 . _E02",  # four separators
    "ÉS01E02",  # a letter before the s
    "Show S01E1000",  # four episode digits
    "Show 2019 1920x1080 H.265 x264 x265 HEVC AAC5.1 DTS-HD DDP5.1 Atmos 10bit",
    "Les 2 enfants",
    "Ep 5",
    "1080p.S01",
    "Season 2",
    "Show S1 2E3",
]


def test_derived_season_episode_more_formats(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    titles_in = [t for t, _ in SE_MORE_MATCH] + SE_MORE_NO_MATCH
    got = js(
        page,
        f"""
        const S = (await import('/static/js/strings.js')).S;
        const out = {titles_in!r}.map((t) => {{
          const se = D.seasonEpisode(t);
          return se === null ? null : S.seasonEpisode(se.season, se.episode);
        }});
        return [out, D.seasonEpisode(null), D.seasonEpisode(undefined)];
        """,
    )
    assert got[0] == [want for _, want in SE_MORE_MATCH] + [None] * len(SE_MORE_NO_MATCH)
    assert got[1] is None and got[2] is None


SE_EPISODES = (
    e.QueueEntry(item_id="i1", title="Series Name S01E02 1080p", duration=2530.0, watched=True),
    e.QueueEntry(item_id="i2", title="Series Name S01E03 1080p", duration=5025.0),
    e.QueueEntry(item_id="i3", title="Series Name S02E100", duration=5025.0, watched=True),
)


def _episodes() -> e.Snapshot:
    lists = e.PlaylistsState(
        playlists=(e.PlaylistInfo(playlist_id="p1", name="Shows", entries=SE_EPISODES),),
        active_id="p1",
    )
    return playing(queue=e.QueueState(entries=SE_EPISODES, current_item_id="i2"), playlists=lists)


@pytest.mark.parametrize(
    ("width", "height", "shown"),
    [(500, 800, True), (699, 800, False), (700, 800, False), (740, 360, False)],
)
def test_season_episode_pill_breakpoint_and_landscape(
    browser: Browser, server: LiveServer, width: int, height: int, shown: bool
) -> None:
    """Only with the two-line row (list under 30rem, so up to about 510 px) below 700 px; at
    699 px the row is one line, and a landscape phone at 740 x 360 gets md: no pill."""
    ctx = browser.new_context(viewport={"width": width, "height": height})
    pg = ctx.new_page()
    try:
        start(pg, server, _episodes())
        pill = row(pg, "S01E03").locator(".row__ep")
        expect(pill).to_have_text("S01 - E03")
        if shown:
            expect(pill).to_be_visible()
        else:
            expect(pill).to_be_hidden()
    finally:
        ctx.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_season_episode_pill_on_queue_rows_and_states(
    phone: Page, server: LiveServer, scheme: str
) -> None:
    """Queue tab shows the pill too; current and watched rows keep the secondary colour."""
    phone.emulate_media(color_scheme=scheme)
    start(phone, server, _episodes())
    pills = phone.locator("#view-playlist .row__ep")
    expect(pills).to_have_text(["S01 - E02", "S01 - E03", "S02 - E100"])
    colours = {p.evaluate("(n) => getComputedStyle(n).color") for p in pills.all()}
    assert len(colours) == 1  # current (i2) and watched (i1, i3) rows alike
    phone.click("#tab-queue")
    queue = phone.locator("#view-queue .row__ep")
    expect(queue).to_have_text(["S01 - E02", "S01 - E03", "S02 - E100"])
    expect(queue.first).to_be_visible()
    for p in queue.all():
        assert p.evaluate("(n) => n.tabIndex") == -1
        assert p.evaluate("(n) => getComputedStyle(n).pointerEvents") == "none"


def test_season_episode_pill_tap_plays_the_row_and_follows_renames(
    phone: Page, server: LiveServer
) -> None:
    start(phone, server, _episodes())
    pill = row(phone, "S01E02").locator(".row__ep")
    expect(pill).to_be_visible()
    box = pill.bounding_box()
    assert box is not None
    phone.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    assert sent(server, c.PlayItem) == [c.PlayItem("i1")]
    renamed = (dataclasses.replace(SE_EPISODES[0], title="Plain title"), *SE_EPISODES[1:])
    server.core.emit(
        e.PlaylistsChanged(
            e.PlaylistsState(
                playlists=(e.PlaylistInfo(playlist_id="p1", name="Shows", entries=renamed),),
                active_id="p1",
            )
        )
    )
    expect(row(phone, "Plain title").locator(".row__ep")).to_be_hidden()
    expect(row(phone, "Plain title").locator(".row__ep")).to_have_text("")


def test_season_episode_pill_at_200_percent_text_wraps_whole_clear_of_more(
    browser: Browser, server: LiveServer
) -> None:
    ctx = browser.new_context(viewport={"width": 360, "height": 800}, bypass_csp=True)
    pg = ctx.new_page()
    try:
        start(pg, server, _episodes())
        pg.add_style_tag(content="html{font-size:200% !important}")
        pg.wait_for_timeout(200)
        for title in ("S01E02", "S02E100"):
            r = row(pg, title)
            pill, more = r.locator(".row__ep"), r.locator(".row__more")
            expect(pill).to_be_visible()
            pb, mb, rb = pill.bounding_box(), more.bounding_box(), r.bounding_box()
            assert pb is not None and mb is not None and rb is not None
            # one line inside the pill (never breaks), inside the row, not under More
            assert pill.evaluate("(n) => n.getClientRects().length") == 1
            assert (
                pb["height"]
                < 2
                * pg.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)")
                * 1.0
                + 4
            )
            assert pb["x"] + pb["width"] <= rb["x"] + rb["width"] + 1
            overlap_x = pb["x"] < mb["x"] + mb["width"] and mb["x"] < pb["x"] + pb["width"]
            overlap_y = pb["y"] < mb["y"] + mb["height"] and mb["y"] < pb["y"] + pb["height"]
            assert not (overlap_x and overlap_y)
        assert pg.evaluate("document.documentElement.scrollWidth") <= 360
    finally:
        ctx.close()
