# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""FT2.8: the Web stream view of the phone web UI in a real browser (``-m web``).

A live web app over a streaming fake core (``LiveServer``) shows ``snapshot.web_stream`` in every
design state (W0-W10, design.md 4.4 and 5): empty, ready, playing, switching, press play, open
your browser, show the tab, no episode list. Every control sends one command (play, episode by
index, cancel, clear, Autoplay); the poster and favicon come from ``/api/web-stream/...``; the
pure helpers of ``webstream.js`` are table-tested through the page against the Python ones.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.webstream import CapturedImage, poster_shift
from helpers.web_browser import (  # noqa: F401
    DEVICE,
    LG,
    LiveServer,
    big_text,
    browser,
    go_offline,
    nothing_sent,
    page,
    playing,
    sent,
    server,
    sign_in,
    sized,
    start,
)
from script_modules import load_script

pytestmark = pytest.mark.web

TITLES = (
    "Arrival",
    "The Bell Tower",
    "Night Lessons",
    "Ink and Ash",
    "Lanterns",
    "The Quiet Comet",
)


def episodes(current: int = 5) -> tuple[e.WebStreamEpisode, ...]:
    """Six episodes 2..7 (index 0..5): 2-3 watched, 4 in progress, 5 opened, `current` current."""
    rows = []
    for i, title in enumerate(TITLES):
        rows.append(
            e.WebStreamEpisode(
                number=i + 2,
                label=str(i + 2),
                title=title,
                current=i == current,
                watched=i < 2,
                opened=i == 3,
                resume_fraction=0.65 if i == 2 else None,
                remaining_s=480.0 if i == 2 else None,
            )
        )
    return tuple(rows)


STREAM = e.WebStreamSummary(
    domain="streamsite.example",
    title="Starfall Academy",
    season=1,
    episode=7,
    episode_title="The Quiet Comet",
    server_label="HD-1",
    height=1080,
    subtitle_languages=("en", "fr"),
    subtitle_count=18,
    sent_at=1_000.0,
    page_key="k1",
    duration=1420.0,
    resume_position=751.0,
)
CONNECTED = e.WebStreamExtension(e.ExtensionStatus.CONNECTED, "Brave")


def web(phase: e.WebStreamPhase = e.WebStreamPhase.READY, **changes: Any) -> e.WebStreamState:
    state = e.WebStreamState(
        extension=CONNECTED,
        stream=STREAM,
        episodes=episodes(),
        up_next=None,
        up_next_index=None,
        phase=phase,
    )
    return dataclasses.replace(state, **changes)


def snap(ws: e.WebStreamState, **changes: Any) -> e.Snapshot:
    """A connected device, nothing of the queue playing, `ws` as the web stream."""
    base = playing(state=e.PlayerState.IDLE, plan=None, queue=e.QueueState())
    return dataclasses.replace(base, web_stream=ws, **changes)


def playing_web(ws: e.WebStreamState | None = None, **changes: Any) -> e.Snapshot:
    """Episode 7 of Starfall Academy playing on the TV (the web stream owns playback)."""
    ws = ws or web(
        e.WebStreamPhase.PLAYING,
        current_source=e.PlaybackSource.WEB_STREAM,
        playing_title="Starfall Academy · S1 E7",
    )
    return dataclasses.replace(playing(queue=e.QueueState()), web_stream=ws, **changes)


def open_view(page: Page, server: LiveServer, state: e.Snapshot) -> Any:
    start(page, server, state, "#/web")
    view = page.locator("#view-webstream")
    expect(view).to_be_visible()
    return view


# ---- navigation --------------------------------------------------------------------------------


def test_tab_after_library_key_4_and_route(page: Page, server: LiveServer) -> None:
    start(page, server, snap(e.WebStreamState()))
    tabs = page.locator(".app-nav [role=tab]")
    expect(tabs).to_have_text(["Playlist", "Queue", "Library", "Web stream"])
    page.evaluate("document.activeElement?.blur()")
    page.keyboard.press("4")
    expect(page).to_have_url(server.url + "#/web")
    expect(page.locator("#tab-webstream")).to_have_attribute("aria-selected", "true")
    expect(page.locator("#view-webstream h2")).to_have_text("Web stream")
    # the label stays on one line at 360 px (design 5.1, decision 11)
    h = page.evaluate("document.querySelector('#tab-webstream').getBoundingClientRect().height")
    assert h < 60


@LG
def test_sidebar_item_at_lg(sized: Page, server: LiveServer) -> None:
    server.core.state = snap(e.WebStreamState())
    sign_in(sized, server, "#/web")
    item = sized.locator('.sidebar__item[href="#/web"]')
    expect(item).to_be_visible()
    expect(item).to_have_attribute("aria-current", "page")
    expect(sized.locator("#view-webstream .empty-state__title")).to_have_text(
        "No web stream to play"
    )


# ---- W0: empty -----------------------------------------------------------------------------------


def test_empty_not_connected_then_connected(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(e.WebStreamState()))
    expect(view.locator(".ws-ext")).to_have_text("No browser connected")
    expect(view.locator(".ws-ext .dot")).to_have_class("dot dot--hollow")
    expect(view.locator(".empty-state__title")).to_have_text("No web stream to play")
    steps = view.locator(".ws-step__title")
    expect(steps).to_have_text(["Connect your browser", "Play a video", "Press Send to app"])
    expect(view.locator(".ws-card")).to_be_hidden()
    expect(view.locator('button[aria-label="More"]')).to_be_hidden()
    server.core.emit(e.WebStreamChanged(e.WebStreamState(extension=CONNECTED)))
    expect(view.locator(".ws-ext")).to_have_text("Brave connected")
    expect(steps.first).to_have_text("Browser connected")
    expect(view.locator(".ws-step").first).to_contain_text("Brave can send videos.")
    expect(view.locator(".ws-step--done")).to_have_count(1)


@pytest.mark.parametrize(
    ("status", "text", "tone"),
    [
        (e.ExtensionStatus.OFF, "Send to app is off in Brave", "warn"),
        (e.ExtensionStatus.DISCONNECTED, "Browser not connected", "warn"),
        (e.ExtensionStatus.UNAVAILABLE, "Browser connection unavailable", "danger"),
    ],
)
def test_extension_status_line(
    page: Page, server: LiveServer, status: e.ExtensionStatus, text: str, tone: str
) -> None:
    ws = e.WebStreamState(extension=e.WebStreamExtension(status, "Brave"))
    view = open_view(page, server, snap(ws))
    expect(view.locator(".ws-ext")).to_have_text(text)
    expect(view.locator(".ws-ext .dot")).to_have_class(f"dot dot--{tone}")


# ---- W1: ready -----------------------------------------------------------------------------------


def test_ready_card_resume_and_list(page: Page, server: LiveServer) -> None:
    ws = web(up_next=7, up_next_index=5, episodes=episodes(current=4))
    view = open_view(page, server, snap(ws))
    card = view.locator(".ws-card")
    expect(card).to_have_attribute("aria-label", "Web stream: Starfall Academy, season 1 episode 7")
    expect(card.locator(".ws-card__host")).to_contain_text("streamsite.example")
    expect(card.locator(".ws-card__host .ws-age")).to_contain_text("· sent")
    expect(card.locator(".ws-card__title")).to_have_text("Starfall Academy")
    expect(card.locator(".ws-card__ep")).to_have_text("Season 1 · Episode 7 · The Quiet Comet")
    expect(card.locator(".ws-facts .chip")).to_have_text(
        ["Server HD-1", "1080p", "Subtitles: English +17"]
    )
    expect(card.locator(".ws-resume .caption")).to_have_text("Stopped at 12:31 of 23:40")
    expect(card.locator(".ws-play")).to_have_text("Resume from 12:31")
    expect(card.locator(".ws-next")).to_contain_text("Up next")
    expect(card.locator(".ws-next b")).to_have_text("Episode 7 · The Quiet Comet")
    expect(card.locator(".ws-auto input")).to_be_checked()
    expect(view.locator(".ws-eps-head")).to_have_text("Episodes6 · 2 watched")
    marks = view.locator(".ws-ep .ws-ep__end")
    expect(marks).to_have_text(["Watched", "Watched", "8 min left", "Opened", "", "Up next"])
    expect(view.locator(".ws-ep").nth(4)).to_have_class("card card--row ws-ep card--current")
    expect(view.locator(".ws-ep .row__body").nth(0)).to_have_attribute(
        "aria-label", "Episode 2, Arrival, Watched"
    )
    expect(view.locator(".ws-ep .row-progress:not([hidden])")).to_have_count(1)
    card.locator(".ws-play").click()
    assert sent(server, c.PlayWebStream) == [c.PlayWebStream(resume=True)]


def test_ready_play_without_resume_and_play_again(page: Page, server: LiveServer) -> None:
    fresh = dataclasses.replace(STREAM, resume_position=None)
    view = open_view(page, server, snap(web(stream=fresh)))
    play = view.locator(".ws-play")
    expect(play).to_have_text("Play")
    expect(view.locator(".ws-resume")).to_be_hidden()
    server.core.emit(e.WebStreamChanged(web(stream=dataclasses.replace(fresh, watched=True))))
    expect(play).to_have_text("Play again")
    play.click()
    assert sent(server, c.PlayWebStream) == [c.PlayWebStream(resume=False)]


def test_resume_off_setting_plays_from_the_start(page: Page, server: LiveServer) -> None:
    from chromecastplaylist.core.settings import Settings

    view = open_view(page, server, snap(web(), settings=Settings(resume_on_play=False)))
    expect(view.locator(".ws-play")).to_have_text("Play")
    expect(view.locator(".ws-resume")).to_be_hidden()


def test_row_tap_sends_the_index_not_the_number(page: Page, server: LiveServer) -> None:
    # missing and repeated numbers stay addressable by index (FT2.7 decision)
    eps = (
        e.WebStreamEpisode(number=None, label="OVA", title=None),
        e.WebStreamEpisode(number=3, label="3", title="Dup A"),
        e.WebStreamEpisode(number=3, label="3", title="Dup B"),
    )
    view = open_view(page, server, snap(web(episodes=eps)))
    rows = view.locator(".ws-ep .row__body")
    expect(rows.nth(0)).to_have_attribute("aria-label", "OVA")
    expect(view.locator(".ws-ep__num").nth(0)).to_have_text("OVA")
    rows.nth(2).click()
    assert sent(server, c.PlayWebEpisode) == [c.PlayWebEpisode(2)]


def test_autoplay_switch_sends_the_setting(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web(up_next=7, up_next_index=5)))
    view.locator(".ws-auto input").click()
    assert sent(server, c.UpdateSettings) == [c.UpdateSettings(web_stream_auto_next=False)]


def test_menu_play_from_start_and_clear(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web()))
    more = view.locator('button[aria-label="More"]')
    more.click()
    page.get_by_role("menuitem", name="Play from the beginning").click()
    assert sent(server, c.PlayWebStream) == [c.PlayWebStream(resume=False)]
    more.click()
    page.get_by_role("menuitem", name="Clear web stream").click()
    assert sent(server, c.ClearWebStream) == [c.ClearWebStream()]


def test_no_device_holds_play(page: Page, server: LiveServer) -> None:
    state = snap(web(), devices=e.DeviceState(available=(DEVICE,), selected=None))
    view = open_view(page, server, state)
    play = view.locator(".ws-play")
    expect(play).to_have_attribute("aria-disabled", "true")
    expect(play).to_have_attribute("title", "Choose a device first")
    play.dispatch_event("click")
    view.locator('button[aria-label="More"]').click()
    expect(page.get_by_role("menuitem", name="Play from the beginning")).to_have_attribute(
        "aria-disabled", "true"
    )
    nothing_sent(server)


# ---- W3: playing -------------------------------------------------------------------------------


def test_playing_status_rows_and_player(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, playing_web())
    status = view.locator(".ws-status")
    expect(status).to_contain_text("Playing on Living Room TV")
    expect(status.locator(".badge")).to_contain_text("Audio")
    expect(view.locator(".ws-play")).to_be_hidden()
    expect(view.locator(".ws-ep .ws-ep__end").nth(5)).to_have_text("Playing")
    # the playing episode does nothing when tapped
    view.locator(".ws-ep .row__body").nth(5).click()
    # clear is off while it plays
    view.locator('button[aria-label="More"]').click()
    expect(page.get_by_role("menuitem", name="Clear web stream")).to_have_attribute(
        "aria-disabled", "true"
    )
    page.keyboard.press("Escape")
    nothing_sent(server)
    # the player bar: the web stream's title, Next/Previous switch episodes, no shuffle/repeat
    expect(page.locator("#player-title")).to_have_text("Starfall Academy · S1 E7")
    expect(page.locator("#p-next")).to_be_enabled()
    expect(page.locator("#p-shuffle")).to_be_disabled()
    expect(page.locator("#p-shuffle")).to_have_attribute("title", "Not used for web streams")
    expect(page.locator("#p-repeat")).to_be_disabled()
    server.core.emit(e.StateChanged(e.PlayerState.PAUSED))
    expect(status).to_contain_text("Paused on Living Room TV")
    expect(view.locator(".ws-ep .ws-ep__end").nth(5)).to_have_text("Paused")


def test_web_stream_without_list_disables_next_previous(page: Page, server: LiveServer) -> None:
    ws = web(
        e.WebStreamPhase.PLAYING,
        episodes=(),
        current_source=e.PlaybackSource.WEB_STREAM,
        playing_title="Starfall Academy",
    )
    view = open_view(page, server, playing_web(ws))
    expect(view.locator(".ws-next__text > span:not(.caption)")).to_have_text(
        "No episode list on this page. Start the next episode there: it is sent here automatically."
    )
    expect(view.locator(".ws-next .caption")).to_be_hidden()
    expect(view.locator(".ws-auto")).to_be_hidden()
    expect(view.locator(".ws-eps")).to_be_hidden()
    expect(view.locator(".ws-eps-head")).to_be_hidden()
    expect(page.locator("#p-next")).to_be_disabled()
    expect(page.locator("#p-prev")).to_be_disabled()


# ---- W4-W8: switching and waiting ---------------------------------------------------------------


def _waiting(phase: e.WebStreamPhase, **changes: Any) -> e.Snapshot:
    ws = web(
        phase,
        episodes=episodes(current=5),
        target_episode=7,
        current_source=e.PlaybackSource.WEB_STREAM,
        playing_title="Starfall Academy · S1 E6",
        **changes,
    )
    return playing_web(ws, state=e.PlayerState.IDLE, plan=None)


def test_switching_notice_steps_and_cancel(page: Page, server: LiveServer) -> None:
    view = open_view(
        page, server, _waiting(e.WebStreamPhase.SWITCHING, switch_step=e.SwitchStep.CAPTURING)
    )
    notice = view.locator(".ws-notice")
    expect(notice).to_have_attribute("role", "status")
    expect(notice.locator(".ws-notice__title")).to_have_text("Loading episode 7")
    expect(notice.locator(".ws-steps li")).to_have_text(["Open page", "Get stream", "Start on TV"])
    expect(notice.locator(".ws-steps li").nth(1)).to_have_attribute("aria-current", "step")
    expect(notice.locator('.ws-steps li[data-s="done"]')).to_have_count(1)
    expect(view.locator(".ws-card__ep")).to_have_text("Season 1 · Episode 7 · The Quiet Comet")
    expect(view.locator(".ws-ep .ws-ep__end").nth(5)).to_have_text("Loading...")
    expect(page.locator("#player-status")).to_have_text("Loading episode 7...")
    expect(page.locator("#player-title")).to_have_text("Starfall Academy · S1 E6")
    notice.get_by_role("button", name="Cancel").click()
    assert sent(server, c.CancelWebStreamWait) == [c.CancelWebStreamWait()]


@pytest.mark.parametrize(
    ("phase", "title", "body"),
    [
        (
            e.WebStreamPhase.NEEDS_CLICK,
            "Press play in your browser",
            "The player for episode 7 waits for a click.",
        ),
        (e.WebStreamPhase.NEEDS_BROWSER, "Open your browser", "The video loads when Brave is open"),
        (e.WebStreamPhase.NEEDS_TAB, "Show the episode tab in your browser", "background tab"),
        (
            e.WebStreamPhase.NEEDS_PICK,
            "Pick the next episode in your browser",
            "Start it on the page.",
        ),
    ],
)
def test_waiting_notices_and_no_browser_controls(
    page: Page, server: LiveServer, phase: e.WebStreamPhase, title: str, body: str
) -> None:
    view = open_view(page, server, _waiting(phase))
    notice = view.locator(".ws-notice")
    expect(notice).to_have_attribute("role", "alert")
    expect(notice).to_have_class("ws-notice ws-notice--warn")
    expect(notice.locator(".ws-notice__title")).to_have_text(title)
    expect(notice.locator(".ws-notice__body")).to_contain_text(body)
    expect(notice.locator(".ws-steps")).to_be_hidden()
    expect(page.locator("#player-status")).to_have_text("Waiting for your browser")
    # the phone cannot reach the browser: no "Show the episode tab" button (design 5.3)
    expect(view.get_by_role("button", name="Show the episode tab")).to_have_count(0)
    expect(notice.get_by_role("button")).to_have_text(["Cancel"])
    if phase is not e.WebStreamPhase.NEEDS_PICK:
        expect(view.locator(".ws-ep .ws-ep__end").nth(5)).to_have_text("Waiting for your browser")


def test_refreshing_status_and_cancel(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, _waiting(e.WebStreamPhase.REFRESHING))
    status = view.locator(".ws-status")
    expect(status).to_contain_text("Refreshing the stream...")
    expect(page.locator("#player-status")).to_have_text("Switching...")
    status.get_by_role("button", name="Cancel").click()
    assert sent(server, c.CancelWebStreamWait) == [c.CancelWebStreamWait()]


def test_snapshot_changes_move_between_states(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web()))
    expect(view.locator(".ws-play")).to_be_visible()
    server.core.emit(e.WebStreamChanged(_waiting(e.WebStreamPhase.SWITCHING).web_stream))
    expect(view.locator(".ws-notice__title")).to_have_text("Loading episode 7")
    expect(view.locator(".ws-play")).to_be_hidden()
    server.core.emit(e.WebStreamChanged(e.WebStreamState(extension=CONNECTED)))
    expect(view.locator(".empty-state__title")).to_have_text("No web stream to play")
    expect(view.locator(".ws-ep")).to_have_count(0)


# ---- offline, errors ---------------------------------------------------------------------------


def test_offline_controls_send_nothing(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web(up_next=7, up_next_index=5)))
    go_offline(page, server)
    play = view.locator(".ws-play")
    expect(play).to_have_attribute("aria-disabled", "true")
    expect(play).to_have_attribute("aria-label", "Resume from 12:31, unavailable while offline")
    play.dispatch_event("click")
    view.locator(".ws-ep .row__body").first.dispatch_event("click")
    auto = view.locator(".ws-auto input")
    auto.dispatch_event("click")
    expect(auto).to_be_checked()  # back as it was
    nothing_sent(server)


def test_error_codes_no_next_toast_and_expired_try_again(page: Page, server: LiveServer) -> None:
    open_view(page, server, snap(web()))
    server.core.emit(e.ErrorOccurred(code="webstream_no_next"))
    expect(page.locator(".toast")).to_have_text(user_text("webstream_no_next"))
    expect(page.locator("#banner-slot .app-banner")).to_have_count(0)
    server.core.emit(e.ErrorOccurred(code="webstream_expired"))
    banner = page.locator("#banner-slot .app-banner")
    expect(banner).to_contain_text(user_text("webstream_expired"))
    banner.get_by_role("button", name="Try again").click()
    assert sent(server, c.PlayWebStream) == [c.PlayWebStream(resume=True)]


# ---- pictures (design 4.3a) ----------------------------------------------------------------------


def _png(width: int, height: int) -> CapturedImage:
    data = load_script("make_fixtures").png_bytes(width, height, (40, 90, 160))
    return CapturedImage("image/png", data, width, height)


def test_default_poster_has_the_title_hue(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web()))
    poster = view.locator(".ws-poster")
    expect(poster).to_have_class("ws-poster ws-poster--default")
    shift = page.evaluate(
        "getComputedStyle(document.querySelector('.ws-poster')).getPropertyValue('--ws-shift')"
    )
    assert int(shift) == poster_shift("Starfall Academy")
    expect(view.locator(".ws-poster__initials")).to_have_text("SA")
    expect(view.locator(".ws-card__host .ws-globe")).to_be_visible()


@pytest.mark.parametrize(("size", "fit"), [((120, 180), False), ((320, 180), True)])
def test_poster_and_favicon_from_the_api(
    page: Page, server: LiveServer, size: tuple[int, int], fit: bool
) -> None:
    server.core.poster = _png(*size)
    server.core.favicon = _png(32, 32)
    stream = dataclasses.replace(STREAM, has_poster=True, has_favicon=True)
    view = open_view(page, server, snap(web(stream=stream)))
    img = view.locator(".ws-poster__img")
    expect(img).to_be_visible()
    expect(img).to_have_attribute("src", "/api/web-stream/poster?v=k1-1000")
    poster = view.locator(".ws-poster")
    expect(poster).not_to_have_class("ws-poster ws-poster--default")
    if fit:
        expect(poster).to_have_class("ws-poster ws-poster--fit")
        expect(view.locator(".ws-poster__bg")).to_be_attached()
    else:
        expect(view.locator(".ws-poster__bg")).to_be_hidden()
    expect(view.locator(".ws-fav")).to_be_visible()
    expect(view.locator(".ws-card__host .ws-globe")).to_be_hidden()


def test_missing_poster_bytes_fall_back_to_the_default(
    browser: Browser, server: LiveServer
) -> None:
    # the snapshot says there is one, the route answers 404 (a race): the default poster stays
    ctx = browser.new_context(viewport={"width": 360, "height": 740})
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        stream = dataclasses.replace(STREAM, has_poster=True, has_favicon=True)
        view = open_view(pg, server, snap(web(stream=stream)))
        expect(view.locator(".ws-poster")).to_have_class("ws-poster ws-poster--default")
        expect(view.locator(".ws-poster__img")).to_be_hidden()
        expect(view.locator(".ws-card__host .ws-globe")).to_be_visible()
    finally:
        ctx.close()
    assert not errors


# ---- pure helpers ------------------------------------------------------------------------------


def _w(page: Page, body: str) -> Any:
    return page.evaluate(
        f"""async () => {{
        const W = await import('/static/js/webstream.js');
        {body}
        }}"""
    )


def test_poster_shift_matches_python(page: Page, server: LiveServer) -> None:
    start(page, server, snap(e.WebStreamState()))
    titles = [
        "Starfall Academy",
        "Harbor Lights",
        "The Clockmaker's Daughter",
        "  A  b\tC ",
        "Ünïcødé 漢字",
        "",
    ]
    got = _w(page, f"return {titles!r}.map((t) => W.posterShift(t));")
    assert got == [poster_shift(t) for t in titles]
    assert got[:3] == [10, 4, 0]  # design 4.3a test vectors


def test_sent_age_and_row_marks(page: Page, server: LiveServer) -> None:
    start(page, server, snap(e.WebStreamState()))
    ages = _w(
        page,
        "return [0, 59, 60, 3599, 3600, 86399, 86400, -5].map((d) => W.sentAge(1000, 1000 + d));",
    )
    assert ages == [
        "just now",
        "just now",
        "1 min ago",
        "59 min ago",
        "1 h ago",
        "23 h ago",
        "1 d ago",
        "just now",
    ]
    marks = _w(
        page,
        """
        const ws = {phase: "ready", current_source: "queue", up_next_index: 1};
        const on = {...ws, phase: "playing", current_source: "web_stream"};
        const queue = {...ws, phase: "playing"};
        return [
          W.rowMark({current: true}, 0, on, "playing").kind,
          W.rowMark({current: true}, 0, queue, "playing").kind,
          W.rowMark({current: false, watched: true}, 1, ws, "idle").kind,
          W.rowMark({current: false, resume_fraction: 0.5, remaining_s: 10}, 2, ws, "idle").text,
          W.rowMark({current: true}, 0, {...ws, phase: "needs_pick"}, "idle").kind,
        ];
        """,
    )
    assert marks == ["playing", "none", "up_next", "1 min left", "none"]


def test_large_text_keeps_the_card_inside_the_column(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web(up_next=7, up_next_index=5)))
    big_text(page)
    width = page.evaluate("document.documentElement.clientWidth")
    right = page.evaluate("document.querySelector('.ws-card').getBoundingClientRect().right")
    assert right <= width + 0.5
    expect(view.locator(".ws-play")).to_be_visible()


# ---- tester additions (FT2.8.2) ----------------------------------------------------------------


def test_store_applies_web_stream_and_media_frames(page: Page, server: LiveServer) -> None:
    """The store.js fix: both section events replace their snapshot section (they were dropped)."""
    start(page, server, snap(e.WebStreamState()))
    got = page.evaluate(
        """async () => {
        const { applyFrame } = await import('/static/js/store.js');
        const f = (type, seq, more) => ({ v: 1, type, seq, ...more });
        const s0 = applyFrame(null, f('snapshot', 0, { web_stream: null, media: null }));
        const s1 = applyFrame(s0, f('web_stream_changed', 1, { web_stream: { phase: 'ready' } }));
        const s2 = applyFrame(s1, f('media_changed', 2, { media: { title: 'x' } }));
        return [s1.web_stream, s2.media, s2.web_stream, s0.web_stream];
        }"""
    )
    assert got == [{"phase": "ready"}, {"title": "x"}, {"phase": "ready"}, None]


def test_new_stream_while_another_plays_keeps_the_player_title(
    page: Page, server: LiveServer
) -> None:
    """W11: a new stream arrives while the old one plays; the card shows the new one ready, the
    player bar keeps the playing title, and Next stays an episode switch."""
    other = dataclasses.replace(STREAM, title="Harbor Lights", page_key="k2", sent_at=2_000.0)
    ws = web(
        e.WebStreamPhase.READY,
        stream=other,
        current_source=e.PlaybackSource.WEB_STREAM,
        playing_title="Starfall Academy · S1 E7",
    )
    view = open_view(page, server, playing_web(ws))
    expect(view.locator(".ws-card__title")).to_have_text("Harbor Lights")
    expect(view.locator(".ws-play")).to_be_visible()
    expect(page.locator("#player-title")).to_have_text("Starfall Academy · S1 E7")
    expect(page.locator("#p-shuffle")).to_be_disabled()


def test_up_next_index_out_of_range_shows_the_last_episode(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web(up_next=99, up_next_index=42)))
    expect(view.locator(".ws-next__text > span:not(.caption)")).to_be_visible()
    expect(view.locator(".ws-next .caption")).to_be_hidden()
    expect(view.locator(".ws-auto")).to_be_hidden()
    expect(view.locator(".ws-ep__mark--next")).to_have_count(0)


def test_reconnecting_holds_play_and_episode_taps(page: Page, server: LiveServer) -> None:
    state = dataclasses.replace(
        playing(queue=e.QueueState(), state=e.PlayerState.CONNECTING), web_stream=web()
    )
    view = open_view(page, server, state)
    play = view.locator(".ws-play")
    expect(play).to_have_attribute("aria-disabled", "true")
    play.dispatch_event("click")
    view.locator(".ws-ep .row__body").first.dispatch_event("click")
    nothing_sent(server)


def test_a_new_stream_swaps_or_drops_the_poster(page: Page, server: LiveServer) -> None:
    server.core.poster = _png(120, 180)
    first = dataclasses.replace(STREAM, has_poster=True)
    view = open_view(page, server, snap(web(stream=first)))
    img = view.locator(".ws-poster__img")
    expect(img).to_have_attribute("src", "/api/web-stream/poster?v=k1-1000")
    expect(img).to_be_visible()
    # the next stream has a wide poster: new ?v=, fetched again, shown on the blurred copy
    server.core.poster = _png(320, 180)
    second = dataclasses.replace(STREAM, has_poster=True, sent_at=2_000.0)
    server.core.emit(e.WebStreamChanged(web(stream=second)))
    expect(img).to_have_attribute("src", "/api/web-stream/poster?v=k1-2000")
    expect(view.locator(".ws-poster")).to_have_class("ws-poster ws-poster--fit")
    # then one without a poster: back to the default, hued by the new title
    third = dataclasses.replace(STREAM, title="Harbor Lights", sent_at=3_000.0)
    server.core.emit(e.WebStreamChanged(web(stream=third)))
    expect(view.locator(".ws-poster")).to_have_class("ws-poster ws-poster--default")
    expect(img).to_be_hidden()
    shift = page.evaluate(
        "getComputedStyle(document.querySelector('.ws-poster')).getPropertyValue('--ws-shift')"
    )
    assert int(shift) == poster_shift("Harbor Lights")


def test_keyboard_reaches_play_and_rows(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web(up_next=7, up_next_index=5)))
    rows = view.locator(".ws-ep .row__body")
    expect(rows.nth(1)).to_have_attribute("aria-label", "Episode 3, The Bell Tower, Watched")
    expect(view.locator(".ws-card")).to_have_attribute(
        "aria-label", "Web stream: Starfall Academy, season 1 episode 7"
    )
    play = view.locator(".ws-play")
    play.focus()
    page.keyboard.press("Enter")
    assert sent(server, c.PlayWebStream) == [c.PlayWebStream(resume=True)]
    rows.nth(0).focus()
    page.keyboard.press("Space")
    assert sent(server, c.PlayWebEpisode) == [c.PlayWebEpisode(0)]
    # Tab moves to the next row; its focus ring is drawn on the row's ::after
    page.keyboard.press("Tab")
    focus = page.evaluate(
        """() => {
        const a = document.activeElement;
        return [a.getAttribute('aria-label'), getComputedStyle(a, '::after').outlineStyle];
        }"""
    )
    assert focus == ["Episode 3, The Bell Tower, Watched", "solid"]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_default_poster_gradient_resolves_in_both_schemes(
    browser: Browser, server: LiveServer, scheme: str
) -> None:
    """The relative-colour gradient (hsl(from var(--accent) ...)) is valid CSS: a dropped
    declaration would leave the plain fill. No page or console error in either scheme."""
    ctx = browser.new_context(viewport={"width": 360, "height": 740}, color_scheme=scheme)  # type: ignore[arg-type]
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    # the signed-out session probe before sign-in is a 401 by design
    pg.on(
        "console",
        lambda m: errors.append(m.text) if m.type == "error" and "401" not in m.text else None,
    )
    try:
        view = open_view(pg, server, snap(web()))
        expect(view.locator(".ws-poster")).to_have_class("ws-poster ws-poster--default")
        bg = pg.evaluate("getComputedStyle(document.querySelector('.ws-poster')).backgroundImage")
        assert bg.startswith("linear-gradient("), bg
    finally:
        ctx.close()
    assert not errors


@pytest.mark.parametrize("width", [320, 360])
@pytest.mark.parametrize(
    "phase",
    [
        e.WebStreamPhase.READY,
        e.WebStreamPhase.PLAYING,
        e.WebStreamPhase.SWITCHING,
        e.WebStreamPhase.NEEDS_BROWSER,
        e.WebStreamPhase.NEEDS_CLICK,
        e.WebStreamPhase.NEEDS_TAB,
        e.WebStreamPhase.NEEDS_PICK,
        e.WebStreamPhase.LOADING,
        e.WebStreamPhase.REFRESHING,
    ],
)
def test_large_text_on_small_phones_has_no_sideways_scroll(
    browser: Browser, server: LiveServer, phase: e.WebStreamPhase, width: int
) -> None:
    """200 % text at 320 and 360 px (design 5, WCAG 1.4.10): nothing in the view, including the
    episode row marks, pushes the page wider than the screen."""
    ctx = browser.new_context(viewport={"width": width, "height": 640})
    pg = ctx.new_page()
    try:
        if phase is e.WebStreamPhase.READY:
            state = snap(web(up_next=7, up_next_index=5))
        elif phase is e.WebStreamPhase.PLAYING:
            state = playing_web()
        else:
            state = _waiting(phase)
        open_view(pg, server, state)
        big_text(pg)
        _assert_no_sideways_scroll(pg)
    finally:
        ctx.close()


@pytest.mark.parametrize("phase", [e.WebStreamPhase.PLAYING, e.WebStreamPhase.LOADING])
def test_very_long_device_name_does_not_widen_the_status_line(
    browser: Browser, server: LiveServer, phase: e.WebStreamPhase
) -> None:
    """A device name with no spaces breaks inside the status line at 320 px and 200 % text."""
    name = "LivingRoomChromecastUltraWithAVeryLongNameThatNeverEnds"
    devices = e.DeviceState(available=(dataclasses.replace(DEVICE, name=name),), selected="u1")
    ws = web(phase, current_source=e.PlaybackSource.WEB_STREAM, playing_title="Starfall · S1 E7")
    ctx = browser.new_context(viewport={"width": 320, "height": 640})
    pg = ctx.new_page()
    try:
        open_view(pg, server, playing_web(ws, devices=devices))
        expect(pg.locator(".ws-status").first).to_contain_text(name)
        big_text(pg)
        _assert_no_sideways_scroll(pg)
    finally:
        ctx.close()


def _assert_no_sideways_scroll(pg: Page) -> None:
    wide = pg.evaluate(
        """() => {
        const edge = document.documentElement.clientWidth + 0.5;
        return [...document.querySelectorAll('body *')]
          .filter((n) => n.getClientRects().length && n.getBoundingClientRect().right > edge)
          .slice(0, 4)
          .map((n) => `${n.className} ${Math.round(n.getBoundingClientRect().right)}`);
        }"""
    )
    scroll = pg.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert scroll <= 0 and not wide, (scroll, wide)


@pytest.mark.parametrize(
    ("step", "current", "done"),
    [(None, 0, 0), (e.SwitchStep.OPENED, 0, 0), (e.SwitchStep.STARTING, 2, 2)],
)
def test_switch_steps_mark_the_current_one(
    page: Page, server: LiveServer, step: e.SwitchStep | None, current: int, done: int
) -> None:
    view = open_view(page, server, _waiting(e.WebStreamPhase.SWITCHING, switch_step=step))
    items = view.locator(".ws-steps li")
    expect(items.nth(current)).to_have_attribute("aria-current", "step")
    expect(view.locator('.ws-steps li[aria-current="step"]')).to_have_count(1)
    expect(view.locator('.ws-steps li[data-s="done"]')).to_have_count(done)


def test_offline_autoplay_switch_name_has_the_suffix(page: Page, server: LiveServer) -> None:
    view = open_view(page, server, snap(web(up_next=7, up_next_index=5)))
    auto = view.locator(".ws-auto input")
    expect(auto).to_have_attribute("aria-label", "Autoplay")
    go_offline(page, server)
    expect(auto).to_have_attribute("aria-label", "Autoplay, unavailable while offline")
    expect(auto).to_have_attribute("aria-disabled", "true")
