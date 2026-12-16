# ruff: noqa: F811
"""M7.12: player, device card and sheet, banners and error texts in a real browser (``-m web``).

Reuses the live listener of the M7.11 tests (``LiveServer``: a real web app over a streaming
fake core). Covers the transport commands and their disabled rules (5.6), the seek bar (mouse,
touch, keyboard, no jump back, buffered range), volume and mute, the device card and sheet
(5.2), the md/lg layouts (3.2, 3.3), the sheet detents, and that every error code shows the
server's text and an unknown one the generic text (M7.12.3). The pure modules (format.js,
derived.js) are table-tested through the page.
"""

from __future__ import annotations

import dataclasses
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.core import thumbnails
from chromecastplaylist.core.commands import Stop
from chromecastplaylist.core.errors import GENERIC_TEXT, USER_TEXT, CastConnectError, user_text
from chromecastplaylist.core.events import PlayerState
from chromecastplaylist.core.models import PlayMode, PlayPlan
from helpers.service import Core, media, wait  # noqa: F401
from helpers.web_auth import PIN
from helpers.web_browser import (  # noqa: F401  # noqa: F401
    DEVICE,
    ENTRIES,
    ITEMS,
    SPEAKER,
    LiveServer,
    RealCoreServer,
    _playing,
    big_text,
    box,
    browser,
    fast,
    js,
    library,
    nothing_sent,
    page,
    playing,
    row,
    seek_box,
    sent,
    server,
    sign_in,
    slow,
    start,
    touch,
)

pytestmark = pytest.mark.web

# ---- Pure modules ------------------------------------------------------------------------------


def test_format_times(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """return [[0, 5.9, 61, 261, 3599, 3725, null, -1, NaN].map(F.formatTime),
                   [0, 1, 61, 261, 3600, 3725].map(F.spokenTime),
                   [F.seekValueText(261, 734), F.seekValueText(5, null)]];""",
    )
    assert got[0] == ["0:00", "0:05", "1:01", "4:21", "59:59", "1:02:05"] + ["--:--"] * 3
    assert got[1] == [
        "0 seconds",
        "1 second",
        "1 minute 1 second",
        "4 minutes 21 seconds",
        "1 hour",
        "1 hour 2 minutes 5 seconds",
    ]
    assert got[2] == ["4 minutes 21 seconds of 12 minutes 14 seconds", "5 seconds"]


def test_derived_device_status_and_status_line(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const base = { devices: { selected: 'u', available: [] }, plan: null, state: 'idle',
                       queue: { entries: [] } };
        const s = (o) => ({ ...base, ...o });
        return {
          status: [s({ devices: { selected: null, available: [] } }), s({ state: 'connecting' }),
                   s({ state: 'connecting', plan: {} }), s({ state: 'disconnected' }), s({})]
                  .map(D.deviceStatus),
          line: [s({ devices: { selected: null, available: [] } }), s({}),
                 s({ state: 'loading', plan: {} }), s({ state: 'buffering', plan: {} }),
                 s({ state: 'connecting', plan: {} }), s({ state: 'finished', plan: {} }),
                 s({ state: 'playing', plan: {} })].map((x) => D.statusLine(x)),
          seeking: D.statusLine(s({ state: 'loading', plan: {} }), { kind: 'seek', active: true }),
          reload: D.statusLine(s({ state: 'idle', plan: {} }), { kind: 'reload', active: true }),
        };""",
    )
    assert got["status"] == ["none", "connecting", "reconnecting", "unreachable", "connected"]
    assert got["line"] == [
        "Choose a device to start",
        "",
        "Loading...",
        "Buffering...",
        "Reconnecting...",
        "Finished",
        None,
    ]
    assert got["seeking"] == "Seeking..."
    assert got["reload"] == "Loading..."


def test_derived_player_controls(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const ok = { devices: { selected: 'u', available: [] }, plan: {}, state: 'playing',
          queue: { entries: [{ item_id: 'a' }], current_item_id: 'a' },
          progress: { position: 1, duration: 10 }, volume: { level: 0.5, muted: false },
          playlists: { active_id: 'p', playlists: [{ playlist_id: 'p' }] } };
        const pick = (c) => [c.play, c.stop, c.next, c.seek, c.volume, c.shuffle, c.playLabel];
        return {
          ok: pick(D.playerControls(ok)),
          noDevice: pick(D.playerControls({ ...ok, devices: { selected: null, available: [] } })),
          nothing: pick(D.playerControls({ ...ok, plan: null, state: 'idle' })),
          empty: pick(D.playerControls({ ...ok, queue: { entries: [], current_item_id: null } })),
          takeover: pick(D.playerControls(ok, { takeover: true })),
          switching: pick(D.playerControls(ok, { switching: { active: true } })),
          noLevel: pick(D.playerControls({ ...ok, volume: { level: null, muted: false } })),
          noDuration: pick(D.playerControls({ ...ok, progress: { position: 1, duration: null } })),
          optimistic: D.playerControls(ok, { playing: false }).playLabel,
        };""",
    )
    choose = "Choose a device first"
    assert got["ok"] == [None, None, None, None, None, None, "Pause"]
    assert got["noDevice"] == [choose] * 6 + ["Pause"]
    assert got["nothing"] == [None, "", None, "", None, None, "Play"]
    assert got["empty"][0] == ""
    assert got["takeover"] == [None, "", "", "", None, "", "Take control back"]
    assert got["switching"][3] == "" and got["switching"][0] is None
    assert got["noLevel"][4] == ""
    assert got["noDuration"][3] == ""
    assert got["optimistic"] == "Play"


def test_derived_switching_and_alerts(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const snap = (state, item = 'a', mode = 'remux') => ({ state, plan: { plan: { mode } },
          queue: { current_item_id: item } });
        const out = {};
        const seek3 = { type: 'seek', position: 3 };
        out.directSeek = D.startSwitching(seek3, snap('playing', 'a', 'direct'), 0);
        let sw = D.startSwitching(seek3, snap('playing'), 0);
        out.start = sw;
        sw = D.nextSwitching(sw, snap('playing'), { type: 'position_changed' }, 10);
        out.waiting = sw.active;
        sw = D.nextSwitching(sw, snap('loading'), { type: 'state_changed' }, 20);
        out.active = sw.active;
        out.stillLoading = D.nextSwitching(sw, snap('buffering'), null, 30) !== null;
        out.ended = D.nextSwitching(sw, snap('playing'), null, 40);
        out.itemChange = D.nextSwitching(sw, snap('loading', 'b'), null, 40);
        out.error = D.nextSwitching(sw, snap('loading'), { type: 'error' }, 40);
        out.timeout = D.nextSwitching(sw, snap('loading'), null, 20001);
        out.reload = D.startSwitching({ type: 'reload' }, snap('playing', 'a', 'direct'), 0).kind;
        const none = { takeover: null, lost: null };
        const taken = { type: 'error', code: 'cast_taken_over', message: 'T' };
        const t = D.nextAlerts(none, { frame: taken });
        out.takeover = t;
        const changed = { type: 'state_changed' };
        out.keep = D.nextAlerts(t, { frame: changed, snap: { state: 'paused' } }) === t;
        out.clearPlay = D.nextAlerts(t, { frame: changed, snap: { state: 'playing' } });
        out.clearStop = D.nextAlerts(t, { sent: { type: 'stop' } });
        out.lost = D.nextAlerts(none, { frame: { type: 'error', code: 'cast_device_lost' } });
        return out;""",
    )
    assert got["directSeek"] is None  # a direct seek does not reload
    assert got["start"] == {"kind": "seek", "item": "a", "since": 0, "active": False}
    assert got["waiting"] is False and got["active"] is True and got["stillLoading"] is True
    for key in ("ended", "itemChange", "error", "timeout"):
        assert got[key] is None, key
    assert got["reload"] == "reload"
    assert got["takeover"] == {"takeover": "T", "lost": None}
    assert got["keep"] is True
    assert got["clearPlay"] == got["clearStop"] == {"takeover": None, "lost": None}
    assert got["lost"] == {"takeover": None, "lost": GENERIC_TEXT}


def test_derived_error_view(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const v = (f) => { const x = D.errorView({ type: 'error', ...f });
                           return [x.kind, x.text, x.hint, x.actions.join(',')]; };
        return {
          unknown: v({ code: 'never_heard_of_it' }),
          blank: v({ code: 'media_not_found', message: '  ' }),
          noCode: v({ message: 'x' }),
          media: v({ code: 'media_not_found', message: 'M', item_id: 'i', skipped: true }),
          mediaNoItem: v({ code: 'probe_failed', message: 'P' }),
          transcode: v({ code: 'transcode_filter_missing', message: 'F' }),
          disk: v({ code: 'transcode_disk_full', message: 'D' }),
          network: v({ code: 'cast_timeout', message: 'N' }),
          ffmpeg: v({ code: 'ffmpeg_missing', message: 'X' }),
          store: v({ code: 'store_write_failed', message: 'S' }),
          nothing: v({ code: 'nothing_loaded', message: 'L' }),
          code: D.errorView({ message: 'x' }).code,
        };""",
    )
    assert got["unknown"] == ["banner", GENERIC_TEXT, None, ""]
    assert got["blank"][1] == GENERIC_TEXT
    assert got["code"] == "internal_error"
    assert got["media"] == ["banner", "M", "The item is skipped.", "remove-item"]
    assert got["mediaNoItem"] == ["banner", "P", None, ""]
    assert got["transcode"] == ["banner", "F", None, "reload"]
    assert got["disk"][3] == "reload" and "Free some space" in got["disk"][2]
    assert got["network"] == [
        "banner",
        "N",
        "Check that the device is on and on the same network.",
        "reselect,choose-device",
    ]
    assert got["ffmpeg"][2] == "Change this in the desktop app."
    assert got["store"][2] == "Your playlists may not be saved."
    assert got["nothing"][0] == "toast"


# ---- Transport (M7.12.1) -----------------------------------------------------------------------


def test_transport_buttons_send_their_commands(page: Page, server: LiveServer) -> None:
    start(page, server)
    expect(page.locator("#player-title")).to_have_text("Tears of Steel")
    expect(page.locator("#player-status")).to_have_text("4:21 / 12:14")
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Pause")
    for button, kind in [
        ("#p-play", c.Pause),
        ("#p-next", c.Next),
        ("#p-prev", c.Previous),
        ("#p-shuffle", c.SetShuffle),
        ("#p-repeat", c.SetRepeat),
        ("#p-mute", c.SetMuted),
    ]:
        page.click(button)
        sent(server, kind)
    assert sent(server, c.SetShuffle)[0] == c.SetShuffle(enabled=True, playlist_id=None)
    assert sent(server, c.SetRepeat)[0] == c.SetRepeat(mode=e.RepeatMode.ALL, playlist_id=None)
    assert sent(server, c.SetMuted)[0] == c.SetMuted(muted=True)
    page.click("#p-expand")  # Stop lives in Expanded on a phone
    page.click("#p-stop")
    sent(server, c.Stop)


def test_play_pause_flips_at_once_and_reverts_without_state(page: Page, server: LiveServer) -> None:
    page.clock.install()
    start(page, server)
    play = page.locator("#p-play")
    play.click()
    expect(play).to_have_attribute("aria-label", "Play")  # optimistic, before any state
    sent(server, c.Pause)
    page.clock.run_for(5_100)
    expect(play).to_have_attribute("aria-label", "Pause")  # no StateChanged in 5 s
    play.click()
    expect(play).to_have_attribute("aria-label", "Play")
    server.core.emit(e.StateChanged(e.PlayerState.PAUSED))
    page.clock.run_for(5_100)
    expect(play).to_have_attribute("aria-label", "Play")  # the real state now


def test_repeat_and_shuffle_show_the_active_playlist(page: Page, server: LiveServer) -> None:
    pl = e.PlaylistInfo(
        playlist_id="p1", name="Movies", entries=ENTRIES, repeat=e.RepeatMode.ONE, shuffle=True
    )
    start(page, server, playing(playlists=e.PlaylistsState(playlists=(pl,), active_id="p1")))
    expect(page.locator("#p-repeat")).to_have_attribute("aria-label", "Repeat one")
    expect(page.locator("#p-repeat")).to_have_attribute("data-mode", "one")
    expect(page.locator("#p-repeat use")).to_have_attribute("href", "/static/icons.svg#i-repeat-1")
    expect(page.locator("#p-shuffle")).to_have_attribute("aria-pressed", "true")
    page.click("#p-repeat")
    assert sent(server, c.SetRepeat)[0].mode is e.RepeatMode.OFF


def test_disabled_rules(page: Page, server: LiveServer) -> None:
    start(page, server, e.Snapshot())
    expect(page.locator("#player-title")).to_have_text("Nothing playing")
    expect(page.locator("#player-status")).to_have_text("Choose a device to start")
    for sel in ("#p-play", "#p-next", "#p-prev", "#p-shuffle", "#p-repeat", "#p-mute"):
        expect(page.locator(sel)).to_be_disabled()
    expect(page.locator("#p-play")).to_have_attribute("title", "Choose a device first")
    for sel in ("#seek", "#volume"):
        expect(page.locator(sel)).to_have_attribute("aria-disabled", "true")
    page.locator("#seek").focus()
    page.keyboard.press("ArrowRight")
    nothing_sent(server)
    # a device, idle, nothing loaded: Play works, Stop and seek do not
    server.core.emit(e.DevicesChanged(e.DeviceState(available=(DEVICE,), selected="u1")))
    server.core.emit(e.StateChanged(e.PlayerState.IDLE))
    server.core.emit(e.QueueChanged(e.QueueState(entries=ENTRIES)))
    expect(page.locator("#p-play")).to_be_enabled()
    expect(page.locator("#p-stop")).to_be_disabled()
    expect(page.locator("#seek")).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#volume")).to_have_attribute("aria-disabled", "true")  # level unknown
    server.core.emit(e.VolumeChanged(e.VolumeState(level=0.3)))
    expect(page.locator("#volume")).not_to_have_attribute("aria-disabled", "true")
    expect(page.locator("#p-mute use")).to_have_attribute("href", "/static/icons.svg#i-volume-1")


def test_offline_player_sends_nothing(page: Page, server: LiveServer) -> None:
    from aiohttp import WSCloseCode

    start(page, server)
    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    play = page.locator("#p-play")
    expect(play).to_have_attribute("aria-disabled", "true")
    expect(play).to_have_attribute("aria-label", "Pause, unavailable while offline")
    expect(page.locator("#seek")).to_have_attribute("aria-label", "Seek, unavailable while offline")
    play.click(force=True)  # aria-disabled stays clickable: the click must do nothing
    page.locator("#seek").focus()
    page.keyboard.press("End")
    expect(play).to_have_attribute("aria-label", "Pause, unavailable while offline")
    nothing_sent(server)
    assert (
        page.evaluate("s => Number(getComputedStyle(document.querySelector(s)).opacity)", "#player")
        == 1
    )
    server.core.refuse = False
    expect(page.locator("#shell")).to_have_attribute("data-link", "online", timeout=15000)
    expect(play).to_have_attribute("aria-label", "Pause")


# ---- Seek bar ----------------------------------------------------------------------------------


def test_seek_click_and_drag_ignore_updates_and_hold(page: Page, server: LiveServer) -> None:
    start(page, server)
    seek = page.locator("#seek")
    expect(seek).to_have_attribute("aria-valuemax", "734")
    expect(seek).to_have_attribute("aria-valuenow", "261")
    expect(seek).to_have_attribute(
        "aria-valuetext", "4 minutes 21 seconds of 12 minutes 14 seconds"
    )
    # buffered range (transcode): 200..400 of 734
    buf = page.evaluate(
        "() => { const s = getComputedStyle(document.querySelector('#seek'));"
        " return [s.getPropertyValue('--buf-start'), s.getPropertyValue('--buf-end')]; }"
    )
    assert [round(float(v), 3) for v in buf] == [round(200 / 734, 3), round(400 / 734, 3)]
    box = seek_box(page)
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + box["width"] * 0.5, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.75, y, steps=4)
    expect(seek).to_have_attribute("data-dragging", "")
    expect(page.locator("#seek-preview")).to_be_visible()
    server.core.emit(e.PositionChanged(e.Progress(position=10.0, duration=734.0)))
    page.wait_for_timeout(200)
    assert abs(int(seek.get_attribute("aria-valuenow") or 0) - 550) <= 4  # update ignored
    page.mouse.up()
    position = sent(server, c.Seek)[0].position
    assert abs(position - 734 * 0.75) < 4
    expect(page.locator("#seek-preview")).to_be_hidden()
    # held while the device reloads (a position from LOADING does not move the thumb back)
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    server.core.emit(e.PositionChanged(e.Progress(position=261.0, duration=734.0)))
    page.wait_for_timeout(200)
    assert abs(int(seek.get_attribute("aria-valuenow") or 0) - position) <= 1
    expect(page.locator("#player-status")).to_have_text("Seeking...")
    server.core.emit(e.StateChanged(e.PlayerState.PLAYING))
    server.core.emit(e.PositionChanged(e.Progress(position=551.0, duration=734.0)))
    expect(seek).to_have_attribute("aria-valuenow", "551")
    expect(page.locator("#player-status")).to_have_text("9:11 / 12:14")


def test_seek_hold_ends_after_3_s(page: Page, server: LiveServer) -> None:
    page.clock.install()
    start(page, server, playing(plan=e.PlanInfo(plan=PlayPlan(PlayMode.DIRECT, "mp4", 0, 1))))
    box = seek_box(page)
    page.mouse.click(box["x"] + box["width"] * 0.25, box["y"] + box["height"] / 2)
    sent(server, c.Seek)
    seek = page.locator("#seek")
    held = seek.get_attribute("aria-valuenow")
    expect(page.locator("#player-status")).not_to_have_text("Seeking...")  # direct: no reload
    page.clock.run_for(3_100)
    expect(seek).to_have_attribute("aria-valuenow", "261")  # nothing came: back to the store
    assert held != "261"


def test_seek_keys_accumulate_into_one_command(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.locator("#seek").focus()
    for key in ("ArrowRight", "ArrowRight", "Shift+ArrowRight", "PageDown", "ArrowLeft"):
        page.keyboard.press(key)
    expect(page.locator("#seek")).to_have_attribute("aria-valuenow", "271")
    seeks = sent(server, c.Seek)
    time.sleep(0.4)
    assert [s.position for s in server.core.sent if isinstance(s, c.Seek)] == [271.0]
    assert seeks[0].position == 271.0
    page.keyboard.press("End")
    expect(page.locator("#seek")).to_have_attribute("aria-valuenow", "734")


def test_seek_touch_tap_slop_and_vertical_cancel(page: Page, server: LiveServer) -> None:
    start(page, server)
    box = seek_box(page)
    y = box["y"] + box["height"] / 2
    x0 = box["x"] + box["width"] * 0.5
    seek = page.locator("#seek")
    expect(seek).to_have_css("touch-action", "pan-y")
    # a small move is not a drag; a horizontal one is; a far vertical one cancels
    touch(page, "pointerdown", x0, y)
    touch(page, "pointermove", x0 + 6, y)
    expect(seek).not_to_have_attribute("data-dragging", "")
    touch(page, "pointermove", x0 + 40, y)
    expect(seek).to_have_attribute("data-dragging", "")
    touch(page, "pointermove", x0 + 60, y + 130)
    expect(seek).not_to_have_attribute("data-dragging", "")
    expect(seek).to_have_attribute("aria-valuenow", "261")
    touch(page, "pointerup", x0 + 60, y + 130)
    nothing_sent(server)
    # a tap jumps there
    touch(page, "pointerdown", x0, y)
    touch(page, "pointerup", x0, y)
    assert abs(sent(server, c.Seek)[0].position - 367) < 4


def test_seek_disabled_while_switching_shows_stripes(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.locator("#seek").focus()
    page.keyboard.press("ArrowRight")
    sent(server, c.Seek)
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    seek = page.locator("#seek")
    expect(seek).to_have_attribute("data-switching", "")
    expect(seek).to_have_attribute("aria-disabled", "true")
    server.core.emit(e.StateChanged(e.PlayerState.PLAYING))
    expect(seek).not_to_have_attribute("data-switching", "")
    expect(seek).not_to_have_attribute("aria-disabled", "true")


# ---- Volume ------------------------------------------------------------------------------------


def test_volume_keys_drag_and_mute(page: Page, server: LiveServer) -> None:
    start(page, server)
    vol = page.locator("#volume")
    expect(vol).to_have_attribute("aria-valuetext", "60 percent")
    vol.focus()
    page.keyboard.press("ArrowUp")
    assert sent(server, c.SetVolume)[0].level == pytest.approx(0.65)
    server.core.sent.clear()
    box = vol.bounding_box()
    assert box is not None
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + box["width"] * 0.2, y)
    page.mouse.down()
    server.core.emit(e.VolumeChanged(e.VolumeState(level=0.9)))  # ignored while pressed
    page.mouse.move(box["x"] + box["width"] * 0.3, y, steps=3)
    page.wait_for_timeout(150)
    assert int(vol.get_attribute("aria-valuenow") or 0) in range(27, 34)
    page.mouse.up()
    levels = [cmd.level for cmd in sent(server, c.SetVolume)]
    time.sleep(0.2)
    levels = [cmd.level for cmd in server.core.sent if isinstance(cmd, c.SetVolume)]
    assert levels[-1] == pytest.approx(0.3, abs=0.04)
    assert len(levels) <= 4  # throttled to one per 100 ms while dragging, plus the release
    server.core.emit(e.VolumeChanged(e.VolumeState(level=0.3, muted=True)))
    expect(page.locator("#p-mute")).to_have_attribute("aria-label", "Unmute")
    expect(page.locator("#p-mute use")).to_have_attribute("href", "/static/icons.svg#i-volume-x")
    expect(page.locator("#p-mute")).not_to_have_attribute("aria-pressed", "true")


# ---- Device card and sheet (M7.12.2) -----------------------------------------------------------


def test_device_card_states(page: Page, server: LiveServer) -> None:
    page.clock.install()
    start(page, server, e.Snapshot())
    card = page.locator("#device-card")
    expect(card).to_have_attribute("aria-label", "Device: Choose a device, Searching...")
    expect(page.locator("#device-discovering")).to_be_visible()
    server.core.emit(e.DevicesChanged(e.DeviceState(available=(DEVICE, SPEAKER))))
    page.clock.run_for(10_100)
    expect(card).to_have_attribute("aria-label", "Device: Choose a device, 2 found")
    expect(page.locator("#device-discovering")).to_be_hidden()
    server.core.emit(e.DevicesChanged(e.DeviceState(available=(DEVICE, SPEAKER), selected="u2")))
    server.core.emit(e.StateChanged(e.PlayerState.CONNECTING))
    expect(card).to_have_attribute("aria-label", "Device: Kitchen, Connecting...")
    expect(page.locator(".device-card__icon use")).to_have_attribute(
        "href", "/static/icons.svg#i-speaker"
    )
    server.core.emit(e.StateChanged(e.PlayerState.IDLE))
    expect(card).to_have_attribute("aria-label", "Device: Kitchen, Chromecast - Connected")
    expect(card.locator(".dot")).to_have_class("dot dot--ok")
    # the device drops out of discovery: it keeps its name, "Not reachable"
    server.core.emit(e.DevicesChanged(e.DeviceState(available=(DEVICE,), selected="u2")))
    server.core.emit(e.StateChanged(e.PlayerState.DISCONNECTED))
    expect(card).to_have_attribute("aria-label", "Device: Kitchen, Not reachable")


def test_device_sheet_commands(page: Page, server: LiveServer) -> None:
    start(page, server, playing(devices=e.DeviceState(available=(DEVICE, SPEAKER), selected="u1")))
    page.click("#device-card")
    sheet = page.locator("#device-sheet")
    expect(sheet).to_be_visible()
    rows = sheet.locator(".device-list").first.locator("li")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("Chromecast Ultra - Connected")
    expect(rows.nth(0)).to_contain_text("In use")
    expect(rows.nth(1)).to_contain_text("Chromecast - Available")
    rows.nth(1).get_by_role("button", name="Use this device: Kitchen").click()
    assert sent(server, c.SelectDevice)[0] == c.SelectDevice(uuid="u2")
    profile = rows.nth(0).get_by_role("combobox", name="Profile, Living Room TV")
    profile_id = e.DeviceState().profiles[0].id
    profile.select_option(profile_id)
    assert sent(server, c.SetProfileOverride)[0] == c.SetProfileOverride("u1", profile_id)
    profile.select_option("")
    end = time.monotonic() + 5
    while len(sent(server, c.SetProfileOverride)) < 2 and time.monotonic() < end:
        time.sleep(0.02)
    assert sent(server, c.SetProfileOverride)[1] == c.SetProfileOverride("u1", None)
    sheet.get_by_role("button", name="Disconnect").click()
    assert sent(server, c.SelectDevice)[-1] == c.SelectDevice(uuid=None)
    # re-rendering keeps the row nodes (focus survives a devices_changed tick)
    use = rows.nth(1).get_by_role("button", name="Use this device: Kitchen")
    use.focus()
    server.core.emit(e.DevicesChanged(e.DeviceState(available=(DEVICE, SPEAKER), selected="u1")))
    page.wait_for_timeout(200)
    expect(use).to_be_focused()
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(page.locator("#device-card")).to_be_focused()


def test_device_sheet_add_and_remove_by_ip(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#device-card")
    sheet = page.locator("#device-sheet")
    field = sheet.get_by_label("IP address")
    field.fill("not-an-ip")
    field.press("Enter")
    error = sheet.locator(".field__error")
    expect(error).to_have_text(user_text("manual_host_invalid"))  # the server's reply
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(field).to_have_value("not-an-ip")
    field.fill("192.0.2.10")
    expect(field).not_to_have_attribute("aria-invalid", "true")
    sheet.get_by_role("button", name="Add", exact=True).click()
    assert sent(server, c.AddManualDevice)[0] == c.AddManualDevice("192.0.2.10")
    expect(field).to_have_value("")
    # the core refuses later (e.g. the 33rd address): shown under the field while it is open
    server.core.emit(e.ErrorOccurred("manual_host_invalid"))
    expect(error).to_have_text(user_text("manual_host_invalid"))
    expect(page.locator(".app-banner")).to_have_count(0)
    manual = (e.ManualDevice("192.0.2.10", "u1"), e.ManualDevice("192.0.2.11"))
    server.core.emit(
        e.DevicesChanged(e.DeviceState(available=(DEVICE,), selected="u1", manual=manual))
    )
    expect(sheet).to_contain_text("Added addresses")
    expect(sheet).to_contain_text("Found: Living Room TV")
    expect(sheet).to_contain_text("Not answering")
    sheet.get_by_role("button", name="Remove 192.0.2.11").click()
    assert sent(server, c.RemoveManualDevice)[0] == c.RemoveManualDevice("192.0.2.11")


def test_back_closes_the_device_sheet_first(page: Page, server: LiveServer) -> None:
    start(page, server, route="#/queue")
    page.click("#device-card")
    expect(page.locator("#device-sheet")).to_be_visible()
    page.go_back()
    expect(page.locator("#device-sheet")).to_be_hidden()
    assert page.evaluate("location.hash") == "#/queue"
    page.click("#device-card")
    page.click("#device-sheet-close")
    expect(page.locator("#device-sheet")).to_be_hidden()
    page.wait_for_timeout(200)
    assert page.evaluate("location.hash") == "#/queue"


# ---- Errors (M7.12.3) --------------------------------------------------------------------------


def test_every_error_code_shows_the_server_text(page: Page, server: LiveServer) -> None:
    start(page, server)
    banner = page.locator("#banner-slot .banner__msg")
    for code, text in USER_TEXT.items():
        server.core.emit(e.ErrorOccurred(code, item_id="i1"))
        if code in ("nothing_loaded", "audio_track_invalid") or code.startswith("subtitle_"):
            expect(page.locator(".toast--error")).to_have_text(text)  # M7.15: toast, not banner
        elif code == "webstream_no_next":  # FT2.8: a 4 s note toast (design 4.7)
            expect(page.locator(".toast").filter(has_text=text)).to_have_count(1)
        else:
            expect(banner).to_have_text(text)
        if code in ("cast_taken_over", "cast_device_lost"):  # their own banners
            page.locator("#banner-slot").get_by_role("button", name="Dismiss").click()
            server.core.emit(e.StateChanged(e.PlayerState.PLAYING))
    # an unknown code: the server sends the generic text
    server.core.emit(e.ErrorOccurred("a_code_from_the_future"))
    expect(banner).to_have_text(GENERIC_TEXT)
    page.locator("#banner-slot summary").click()
    expect(page.locator("#banner-slot .details .mono")).to_have_text(
        "Error code: a_code_from_the_future"
    )


def test_stubbed_error_event_unknown_code_and_message(page: Page, server: LiveServer) -> None:
    """The text is the frame's ``message``; no message (or blank): the generic text."""
    start(page, server)
    inject = """async (f) => (await import('/static/js/app.js')).store.applyFrame(
                  { v: 1, type: 'error', seq: 999, ...f })"""
    banner = page.locator("#banner-slot .app-banner")
    page.evaluate(
        inject,
        {
            "code": "transcode_filter_missing",
            "item_id": "i1",
            "skipped": True,
            "message": user_text("transcode_filter_missing"),
        },
    )
    expect(banner.locator(".banner__msg")).to_have_text(user_text("transcode_filter_missing"))
    expect(banner).to_have_attribute("role", "alert")
    expect(banner.get_by_role("button", name="Retry")).to_be_visible()
    page.evaluate(inject, {"code": "zz_unknown"})
    expect(banner.locator(".banner__msg")).to_have_text(GENERIC_TEXT)
    page.evaluate(inject, {"code": "zz_unknown", "message": 42})
    expect(banner.locator(".banner__msg")).to_have_text(GENERIC_TEXT)
    page.evaluate(inject, {"code": "zz_unknown", "message": "<b>not html</b>"})
    expect(banner.locator(".banner__msg")).to_have_text("<b>not html</b>")
    expect(banner.locator("b")).to_have_count(0)
    banner.get_by_role("button", name="Dismiss").click()
    expect(page.locator("#banner-slot .app-banner")).to_have_count(0)


def test_error_actions(page: Page, server: LiveServer) -> None:
    start(page, server)
    slot = page.locator("#banner-slot")
    server.core.emit(e.ErrorOccurred("media_not_found", item_id="i2", skipped=True))
    expect(slot).to_contain_text("The item is skipped.")
    slot.get_by_role("button", name="Remove item").click()
    assert sent(server, c.RemoveItems)[0] == c.RemoveItems(("i2",), None)
    server.core.emit(e.ErrorOccurred("cast_command_failed"))
    slot.get_by_role("button", name="Retry").click()
    sent(server, c.Reload)
    server.core.emit(e.ErrorOccurred("cast_timeout"))
    expect(slot).to_contain_text("Check that the device is on and on the same network.")
    slot.get_by_role("button", name="Retry").click()
    assert sent(server, c.SelectDevice)[0] == c.SelectDevice("u1")
    slot.get_by_role("button", name="Choose a device").click()
    expect(page.locator("#device-sheet")).to_be_visible()


def test_takeover_banner_and_take_control_back(page: Page, server: LiveServer) -> None:
    start(page, server)
    server.core.emit(e.ErrorOccurred("cast_taken_over"))
    slot = page.locator("#banner-slot")
    expect(slot.locator(".banner__msg")).to_have_text(user_text("cast_taken_over"))
    play = page.locator("#p-play")
    expect(play).to_have_attribute("aria-label", "Take control back")
    expect(page.locator("#p-next")).to_be_disabled()
    slot.get_by_role("button", name="Take control back").click()
    sent(server, c.Play)
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(slot.locator(".app-banner")).to_have_count(0)
    expect(page.locator("#p-next")).to_be_enabled()
    # device lost -> Play again / Choose a device
    server.core.emit(e.ErrorOccurred("cast_device_lost"))
    expect(slot.locator(".banner__msg")).to_have_text(user_text("cast_device_lost"))
    expect(slot.get_by_role("button", name="Play again")).to_be_visible()


def test_reconnecting_banner(page: Page, server: LiveServer) -> None:
    start(page, server)
    server.core.emit(e.StateChanged(e.PlayerState.CONNECTING))  # with a plan: reconnecting
    slot = page.locator("#banner-slot")
    expect(slot).to_contain_text("Lost connection to Living Room TV. Reconnecting...")
    expect(page.locator("#player-status")).to_have_text("Reconnecting...")
    slot.get_by_role("button", name="Disconnect").click()
    assert sent(server, c.SelectDevice)[0] == c.SelectDevice(None)


# ---- Layout and detents ------------------------------------------------------------------------


def sized(browser: Browser, server: LiveServer, width: int, height: int) -> Page:
    ctx = browser.new_context(viewport={"width": width, "height": height})
    pg = ctx.new_page()
    server.core.state = playing()
    sign_in(pg, server)
    return pg


def box_of(page: Page, sel: str) -> dict[str, float]:
    box = page.locator(sel).bounding_box()
    assert box is not None, sel
    return box


def test_md_two_columns(browser: Browser, server: LiveServer) -> None:
    pg = sized(browser, server, 768, 1024)
    try:
        main, player = box_of(pg, "#main"), box_of(pg, "#player")
        assert player["width"] == pytest.approx(320, abs=1)
        assert player["x"] >= main["x"] + main["width"]
        assert player["y"] < 300  # docked beside the list, not a bottom sheet
        card, tabs = box_of(pg, "#device-card"), box_of(pg, ".app-nav")
        assert abs(card["y"] - tabs["y"]) < 20  # card and tabs share the top row
        expect(pg.locator("#player-handle")).to_be_hidden()
        expect(pg.locator("#p-stop")).to_be_visible()
        expect(pg.locator("#player-badge")).to_contain_text("Audio")
        expect(pg.locator("#sidebar")).to_be_hidden()
        pg.click("#device-card")
        expect(pg.locator("#device-sheet")).to_be_visible()  # a sheet below lg
    finally:
        pg.context.close()


def test_lg_sidebar_and_player_bar(browser: Browser, server: LiveServer) -> None:
    pg = sized(browser, server, 1280, 800)
    try:
        side = box_of(pg, "#sidebar")
        assert side["width"] == pytest.approx(208, abs=1)
        expect(pg.locator(".app-nav")).to_be_hidden()
        expect(pg.locator(".app-header .brand")).to_be_hidden()
        item = pg.locator('.sidebar__item[data-route="#/"]')
        expect(item).to_have_attribute("aria-current", "page")
        bar = box_of(pg, "#player")
        assert bar["y"] + bar["height"] > 760 and bar["width"] > 1200  # docked at the bottom
        assert bar["height"] >= 92
        card, header = box_of(pg, "#device-card"), box_of(pg, ".app-header")
        assert card["y"] < header["y"] + header["height"] and card["x"] < 300  # in the header row
        expect(pg.locator("#p-queue")).to_be_visible()
        pg.click("#p-queue")
        expect(pg.locator('.sidebar__item[data-route="#/queue"]')).to_have_attribute(
            "aria-current", "page"
        )
        expect(item).not_to_have_attribute("aria-current", "page")
        pg.click("#device-card")  # at lg the panel is the #/devices view
        assert pg.evaluate("location.hash") == "#/devices"
        expect(pg.locator("#device-sheet")).to_be_hidden()
        view = pg.locator("#view-devices")
        expect(view).to_contain_text("Living Room TV")
        expect(view.get_by_role("heading", name="Devices")).to_be_visible()
        view.get_by_role("button", name="Use this device: Kitchen").click()
        assert sent(server, c.SelectDevice)[0] == c.SelectDevice("u2")
    finally:
        pg.context.close()


def test_detents_cycle_and_expanded_is_modal(page: Page, server: LiveServer) -> None:
    start(page, server)  # 360 x 740: Peek
    player = page.locator("#player")
    handle = page.locator("#player-handle")
    expect(player).to_have_attribute("data-detent", "peek")
    expect(handle).to_have_attribute("aria-label", "Player size: Peek")
    expect(page.locator("#p-stop")).to_be_hidden()
    handle.click()
    expect(player).to_have_attribute("data-detent", "expanded")
    expect(player).to_have_attribute("aria-modal", "true")
    expect(page.locator("#p-stop")).to_be_visible()
    assert page.evaluate("document.querySelector('.app-header').inert") is True
    page.keyboard.press("Escape")
    expect(player).to_have_attribute("data-detent", "peek")
    expect(player).not_to_have_attribute("aria-modal", "true")
    assert page.evaluate("document.querySelector('.app-header').inert") is False
    handle.focus()
    page.keyboard.press("ArrowDown")
    expect(player).to_have_attribute("data-detent", "mini")
    expect(page.locator("#seek")).to_be_hidden()
    expect(page.locator("#p-play")).to_be_visible()
    expect(page.locator("#p-next")).to_be_hidden()
    assert page.evaluate("localStorage.getItem('cp.detent')") == "mini"
    page.reload()
    expect(page.locator("#player")).to_have_attribute("data-detent", "mini")
    page.locator("#player-handle").click()
    expect(page.locator("#player")).to_have_attribute("data-detent", "peek")
    # the list keeps clear of the sheet
    page.wait_for_function(
        """() => parseFloat(getComputedStyle(document.querySelector('#main')).paddingBottom)
                 >= document.querySelector('#player').getBoundingClientRect().height"""
    )


def test_short_phone_starts_in_mini(browser: Browser, server: LiveServer) -> None:
    pg = sized(browser, server, 360, 640)
    try:
        expect(pg.locator("#player")).to_have_attribute("data-detent", "mini")
    finally:
        pg.context.close()


def test_pin_toggle_still_works_signed_in_flow(page: Page, server: LiveServer) -> None:
    # D5 is asserted in test_login_wrong_pin_then_right; here: a sign-in with the PIN shown
    page.goto(server.url)
    page.click("#pin-show")
    page.fill("#pin", PIN)
    page.press("#pin", "Enter")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")


# ---- Tester additions (M7.12) ------------------------------------------------------------------


def test_tester_odd_progress_values_do_not_break_the_seek_bar(
    page: Page, server: LiveServer
) -> None:
    start(page, server)
    seek = page.locator("#seek")
    errors: list[str] = []
    page.on("pageerror", lambda x: errors.append(str(x)))
    for prog in (
        {"position": 5, "duration": 0},
        {"position": 5, "duration": None},
        {"position": 900, "duration": 734, "buffered_start": 500, "buffered_end": 100},
        {"position": 5, "duration": 734, "buffered_start": -50, "buffered_end": 9999},
    ):
        page.evaluate(
            """async (d) => (await import('/static/js/app.js')).store.applyFrame(
                 { v: 1, type: 'position_changed', progress: d,
                   seq: 9000 + Math.random() * 1e6 })""",
            prog,
        )
        page.wait_for_timeout(150)
        buf = page.evaluate(
            "() => { const s = document.querySelector('#seek').style;"
            " return [s.getPropertyValue('--buf-start'), s.getPropertyValue('--buf-end')]; }"
        )
        for v in buf:
            assert v == "" or 0 <= float(v) <= 1, (prog, buf)
    assert errors == []
    expect(seek).to_be_visible()


def test_tester_seek_keys_home_end_and_pointercancel(page: Page, server: LiveServer) -> None:
    start(page, server)
    seek = page.locator("#seek")
    seek.focus()
    seek.press("End")
    pos = sent(server, c.Seek)[-1].position
    assert 0 <= pos <= 734
    # pointercancel mid-drag ends the drag without a command
    server.core.sent.clear()
    box = seek_box(page)
    y = box["y"] + box["height"] / 2
    x0 = box["x"] + box["width"] * 0.5
    touch(page, "pointerdown", x0, y)
    touch(page, "pointermove", x0 + 50, y)
    expect(seek).to_have_attribute("data-dragging", "")
    touch(page, "pointercancel", x0 + 50, y)
    expect(seek).not_to_have_attribute("data-dragging", "")
    nothing_sent(server)


def test_tester_server_text_is_never_html(page: Page, server: LiveServer) -> None:
    evil = '<img src=x onerror="window.__xss=1">'
    dev = e.DeviceSummary(uuid="u<1>", name=evil, model_name=evil)
    entries = (e.QueueEntry(item_id="i1", title=evil, duration=10.0),)
    snap = playing(
        devices=e.DeviceState(available=(dev,), selected="u<1>"),
        queue=e.QueueState(entries=entries, current_item_id="i1"),
    )
    start(page, server, snap)
    page.evaluate(
        """async (code) => (await import('/static/js/app.js')).store.applyFrame(
             { v: 1, type: 'error', seq: 999, code, message: code })""",
        evil,
    )
    page.wait_for_timeout(300)
    page.locator("#banner-slot summary").click()
    assert page.evaluate("() => window.__xss") is None
    assert page.locator("img[src='x']").count() == 0
    assert page.locator("#banner-slot .details .mono").text_content() == f"Error code: {evil}"


# ==== merged from test_web_m722_browser.py ==============================
# M7.22: web UI polish round in a real browser (``-m web``).
#
# Covers the live row progress line on position ticks (the bug, section 4), the two-line rows with
# the watched disc (3), the header title on its own line (2), the volume level readout and its
# clearance from the dragged thumb (5), the playlist sheet without sideways scroll (6) and the
# chip look of the player and header buttons (7), at 360 px with 100 % and 200 % text.

LONG = "The.Institute.S01.720p.AMZN.WEB-DL.DDP5.1.H.264-NTb"


def progress_of(locator: Any) -> str:
    return str(
        locator.locator(".row-progress").evaluate("n => n.style.getPropertyValue('--progress')")
    )


# ---- 4. Live row progress ----------------------------------------------------------------------


def test_row_state_uses_the_live_position_for_the_current_row(
    page: Page, server: LiveServer
) -> None:
    page.goto(server.url + "#/login")
    got = js(
        page,
        """
        const pl = { playlist_id: 'p', entries: [] };
        const snap = (state, progress) => ({ state, progress, queue: { current_item_id: 'b' },
          playlists: { active_id: 'p', playlists: [pl] } });
        const b = { item_id: 'b', title: 'B', duration: 600, resume_position: 150 };
        const w = { item_id: 'b', title: 'W', duration: 600, watched: true };
        const o = { item_id: 'o', title: 'O', duration: 600, resume_position: 60 };
        const half = { position: 300, duration: 600 };
        const f = (s, entry) => D.rowState(s, entry, pl).fraction;
        return {
          playing: f(snap('playing', half), b), paused: f(snap('paused', half), b),
          buffering: f(snap('buffering', half), b),
          loading: f(snap('loading', half), b), idle: f(snap('idle', half), b),
          finished: f(snap('finished', half), b),
          noDuration: f(snap('playing', { position: 300, duration: null }), b),
          zeroDuration: f(snap('playing', { position: 300, duration: 0 }), b),
          noProgress: f(snap('playing', undefined), b),
          past: f(snap('playing', { position: 900, duration: 600 }), b),
          watchedLive: f(snap('playing', half), w), watchedIdle: f(snap('idle', half), w),
          other: f(snap('playing', half), o),
          otherPlaylist: D.rowState(snap('playing', half), b, { ...pl, playlist_id: 'q' }).fraction,
        };""",
    )
    assert got["playing"] == got["paused"] == got["buffering"] == 0.5
    # not ticking (or no usable duration): the stored resume position
    for key in ("loading", "idle", "finished", "noDuration", "zeroDuration", "noProgress"):
        assert got[key] == 0.25, key
    assert got["past"] == 1
    assert (
        got["watchedLive"] == 0.5 and got["watchedIdle"] == 0
    )  # watched: the line only while live
    assert got["other"] == 0.1 and got["otherPlaylist"] == 0.25


@pytest.mark.parametrize("route", ["", "#/queue"])
def test_position_ticks_move_only_the_current_row_line(
    page: Page, server: LiveServer, route: str
) -> None:
    start(page, server, library(), route)
    view = "#view-queue" if route else "#view-playlist"
    rows = page.locator(f"{view} .row")
    tears = rows.filter(has_text="Tears")
    sintel = rows.filter(has_text="Sintel")
    expect(tears.locator(".row-progress")).to_be_visible()
    label = tears.locator(".row__body").get_attribute("aria-label")
    sintel_label = sintel.locator(".row__body").get_attribute("aria-label")
    assert label is not None and "1 percent watched" in label
    for position in (367.0, 550.5):
        server.core.emit(e.PositionChanged(e.Progress(position=position, duration=734.0)))
        page.wait_for_function(
            "([sel, want]) => document.querySelector(sel).style.getPropertyValue('--progress')"
            " === want",
            arg=[f"{view} .row[data-key='c'] .row-progress", str(position / 734.0)],
        )
        # a tick changes no accessible name, and no other row
        assert tears.locator(".row__body").get_attribute("aria-label") == label
        assert sintel.locator(".row__body").get_attribute("aria-label") == sintel_label
        assert progress_of(sintel) == "0.5"
    # the next full render brings the name up to date
    server.core.emit(e.StateChanged(e.PlayerState.PAUSED))
    expect(tears.locator(".row__body")).to_have_attribute(
        "aria-label", label.replace("1 percent", "75 percent")
    )


def test_tick_without_a_current_row_is_harmless(page: Page, server: LiveServer) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    start(page, server, library(queue=e.QueueState(entries=ITEMS, current_item_id=None)))
    server.core.emit(e.PositionChanged(e.Progress(position=5.0, duration=10.0)))
    page.wait_for_timeout(300)
    assert progress_of(row(page, "Sintel")) == "0.5"
    assert errors == []


# ---- 2/3. Header and rows ----------------------------------------------------------------------


def long_library() -> e.Snapshot:
    snap = library()
    movies = dataclasses.replace(snap.playlists.playlists[0], name=LONG)
    return dataclasses.replace(
        snap,
        playlists=dataclasses.replace(
            snap.playlists, playlists=(movies, *snap.playlists.playlists[1:])
        ),
    )


def test_header_title_has_its_own_line(page: Page, server: LiveServer) -> None:
    start(page, server, long_library())
    head = box(page, "#view-playlist .list-head")
    title = box(page, "#view-playlist .list-title")
    meta = box(page, "#view-playlist .list-head > .list-meta")
    actions = box(page, "#view-playlist .list-actions")
    assert title.get("width", 0) >= head["width"] - 2  # full width (its -4 px margin aside)
    assert meta["top"] >= title["bottom"] - 4 and actions["top"] >= title["bottom"] - 4
    assert abs((meta["top"] + meta["bottom"]) / 2 - (actions["top"] + actions["bottom"]) / 2) < 12
    big_text(page)
    actions = box(page, "#view-playlist .list-actions")
    meta = box(page, "#view-playlist .list-head > .list-meta")
    assert actions["top"] >= meta["bottom"] - 1  # a third line at large text
    assert page.evaluate("document.scrollingElement.scrollWidth") <= 360
    # the queue view has the same structure
    page.evaluate("location.hash = '#/queue'")  # the tabs sit under the 200 % player sheet
    expect(page.locator("#view-queue .list-head > .list-meta")).to_have_text("4 items - 37m 36s+")


def test_two_line_rows_with_the_watched_disc(page: Page, server: LiveServer) -> None:
    start(page, server, library(state=e.PlayerState.IDLE))
    bunny = row(page, "Bunny")
    # line 2 order: duration, mode badge, watched disc
    order = bunny.locator(".row__meta > *").evaluate_all(
        "ns => ns.filter(n => getComputedStyle(n).display !== 'none')"
        ".map(n => n.className.baseVal ?? n.className)"
    )
    assert [o.split()[0] for o in order] == ["row__dur", "badge", "row__watched"]
    disc = bunny.locator(".row__watched")
    expect(disc).to_have_attribute("aria-hidden", "true")
    size = disc.evaluate("n => [n.getBoundingClientRect().width, n.getBoundingClientRect().height]")
    assert size == [24, 24]
    # the name says watched (not colour alone); the disc is not in the tree
    expect(bunny.locator(".row__body")).to_have_attribute(
        "aria-label", "Big Buck Bunny, watched, Direct, 10:34"
    )
    expect(bunny.locator(".play-chip")).to_have_attribute(
        "aria-label", "Play Big Buck Bunny, watched"
    )
    # the title is alone on line 1, the meta line under it; 64 px rows
    title = bunny.locator(".row__title").bounding_box()
    meta = bunny.locator(".row__meta").bounding_box()
    assert title is not None and meta is not None
    assert meta["y"] >= title["y"] + title["height"] - 1
    assert bunny.evaluate("n => n.getBoundingClientRect().height") >= 64
    # the missing alert stays on line 1, the flag never shows the check
    cosmos = row(page, "Cosmos")
    expect(cosmos.locator(".row__flag .row__alert")).to_be_visible()
    expect(bunny.locator(".row__flag")).to_be_hidden()
    # the progress line clears line 2
    sintel = row(page, "Sintel")
    line = sintel.locator(".row-progress").bounding_box()
    smeta = sintel.locator(".row__meta").bounding_box()
    assert line is not None and smeta is not None and line["y"] >= smeta["y"] + smeta["height"]


def test_unknown_duration_never_wraps_at_200_percent(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    big_text(page)
    dur = row(page, "Cosmos").locator(".row__dur")
    expect(dur).to_have_text("--:--")
    assert dur.evaluate("n => getComputedStyle(n).whiteSpace") == "nowrap"
    height, font = dur.evaluate(
        "n => [n.getBoundingClientRect().height, parseFloat(getComputedStyle(n).fontSize)]"
    )
    assert height < font * 2  # one line
    # large text: the disc wraps under the duration, never under More; no sideways scroll
    bunny = row(page, "Bunny")
    more = bunny.locator(".row__more").bounding_box()
    disc = bunny.locator(".row__watched").bounding_box()
    assert more is not None and disc is not None and disc["x"] + disc["width"] <= more["x"]
    assert page.evaluate("document.scrollingElement.scrollWidth") <= 360


@pytest.fixture
def desk(browser: Browser) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    yield pg
    ctx.close()


def test_wide_rows_stay_on_one_line(desk: Page, server: LiveServer) -> None:
    start(desk, server, library())
    tears = row(desk, "Tears")
    title = tears.locator(".row__title").bounding_box()
    dur = tears.locator(".row__dur").bounding_box()
    chip = tears.locator(".row__chip").first.bounding_box()
    assert title is not None and dur is not None and chip is not None
    centre = lambda b: b["y"] + b["height"] / 2  # noqa: E731
    assert abs(centre(title) - centre(dur)) < 4
    assert dur["x"] > chip["x"]  # durations stay the last column
    # lg bar: no level readout (no room), the slider still says the value
    expect(desk.locator(".player__volume-level")).to_be_hidden()


# ---- 5. Volume readout -------------------------------------------------------------------------


CLEARANCE = """() => {
  const s = document.querySelector('#volume').getBoundingClientRect();
  const t = document.querySelector('#volume .slider__thumb').getBoundingClientRect();
  const r = document.querySelector('.player__volume-level').getBoundingClientRect();
  const m = document.querySelector('#p-mute').getBoundingClientRect();
  const over = (t.width * 1.17) / 2;  // the dragged thumb (x1.17) at 0 or 100 %
  const cy = t.top + t.height / 2;
  if (r.bottom <= cy - over) {
    return {stacked: true, readout: cy - over - r.bottom, mute: cy - over - m.bottom};
  }
  return {stacked: false, readout: r.left - (s.right + over), mute: (s.left - over) - m.right};
}"""


@pytest.mark.parametrize("text", ["100%", "200%"])
def test_volume_level_is_never_covered_by_the_thumb(
    page: Page, server: LiveServer, text: str
) -> None:
    start(page, server, library())
    page.click("#p-expand")
    expect(page.locator("#player")).to_have_attribute("data-detent", "expanded")
    level = page.locator(".player__volume-level")
    expect(level).to_have_text("50%")
    expect(level).to_have_attribute("aria-hidden", "true")
    expect(page.locator(".player__volume-deco")).to_have_count(0)
    if text == "200%":
        big_text(page)
    got = page.evaluate(CLEARANCE)
    assert got["stacked"] is (text == "200%")
    assert got["readout"] >= 8 and got["mute"] >= 8, got
    if text == "200%":  # the slider takes the whole second line
        slider = box(page, "#volume")
        assert slider["width"] > 200
    assert page.evaluate("document.querySelector('#player').scrollWidth") <= 360


def test_volume_level_follows_updates_drag_and_mute(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.click("#p-expand")
    level = page.locator(".player__volume-level")
    vol = page.locator("#volume")
    server.core.emit(e.VolumeChanged(e.VolumeState(level=0.734)))
    expect(level).to_have_text("73%")
    # live while dragging (outside updates are ignored while pressed): same value as the slider
    b = vol.bounding_box()
    assert b is not None
    y = b["y"] + b["height"] / 2
    page.mouse.move(b["x"] + b["width"] * 0.2, y)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] * 0.3, y, steps=3)
    now = vol.get_attribute("aria-valuenow")
    assert now is not None and int(now) in range(27, 34)
    expect(level).to_have_text(f"{now}%")
    page.mouse.up()
    server.core.emit(e.VolumeChanged(e.VolumeState(level=0.3, muted=True)))
    expect(level).to_have_text("30%")  # muted: the number stays, the icon says muted
    expect(page.locator("#p-mute use")).to_have_attribute("href", "/static/icons.svg#i-volume-x")


# ---- 6. Playlist sheet -------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["100%", "200%"])
def test_playlist_sheet_never_scrolls_sideways(page: Page, server: LiveServer, text: str) -> None:
    start(page, server, long_library())
    if text == "200%":
        big_text(page)
    # a script click: at 200 % the peek player sheet covers the title
    page.evaluate("document.querySelector('#view-playlist .list-title__btn').click()")
    sheet = page.locator("#playlist-sheet")
    expect(sheet).to_be_visible()
    page.wait_for_timeout(150)
    sw, cw = sheet.evaluate("d => [d.scrollWidth, d.clientWidth]")
    assert sw <= cw
    first = sheet.locator(".playlist-choice").first
    expect(first.locator(".playlist-choice__playing")).to_be_visible()
    name = first.locator(".truncate")
    assert name.evaluate("n => n.scrollWidth > n.clientWidth")  # truncated with an ellipsis
    assert name.evaluate("n => getComputedStyle(n).textOverflow") == "ellipsis"
    cols = sheet.locator(".playlist-manage").evaluate(
        "n => getComputedStyle(n).gridTemplateColumns.split(' ').length"
    )
    assert cols == (2 if text == "100%" else 1)
    for b in sheet.locator(".playlist-manage > *").all():
        bb = b.bounding_box()
        assert bb is not None and bb["height"] >= 44 and bb["x"] + bb["width"] <= 360


# ---- 7. Chip look ------------------------------------------------------------------------------


def test_control_buttons_have_the_chip_look(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.click("#p-expand")
    bg = lambda sel: page.evaluate(  # noqa: E731
        "(s) => getComputedStyle(document.querySelector(s)).backgroundImage", sel
    )
    for sel in (
        "#p-prev",
        "#p-next",
        "#p-shuffle",
        "#p-mute",
        "#p-stop",
        "#more-btn",
        "#view-playlist .list-actions .icon-btn",
    ):
        assert "linear-gradient" in bg(sel), sel
    for sel in ("#p-play", "#p-expand", "#view-playlist .row__more"):
        assert "gradient" not in bg(sel), sel
    # a pressed toggle keeps a distinct (accent) look
    server.core.emit(
        e.PlaylistsChanged(
            dataclasses.replace(
                library().playlists,
                playlists=(
                    dataclasses.replace(library().playlists.playlists[0], shuffle=True),
                    *library().playlists.playlists[1:],
                ),
            )
        )
    )
    expect(page.locator("#p-shuffle")).to_have_attribute("aria-pressed", "true")
    assert bg("#p-shuffle") != bg("#p-prev")  # accent-tint gradient vs the chip gradient


# ==== merged from test_web_m722_tester_browser.py ==============================
# M7.22 tester additions: select mode at 200 %, md rows, 320 px, tick edge cases, chip states.


@pytest.fixture
def md(browser: Browser) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 768, "height": 1024})
    pg = ctx.new_page()
    yield pg
    ctx.close()


@pytest.fixture
def tiny(browser: Browser) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 320, "height": 640})
    pg = ctx.new_page()
    yield pg
    ctx.close()


def test_select_mode_at_200_percent_no_overlap(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    big_text(page)
    page.evaluate(
        "[...document.querySelectorAll('#view-playlist .list-actions button')]"
        ".find(b => b.getAttribute('aria-label') === 'Select').click()"
    )
    page.wait_for_function("document.querySelector('#view-playlist [data-selecting]') !== null")
    r = row(page, "Sintel")
    check = r.locator(".row__check, input[type=checkbox], [role=checkbox]").first.bounding_box()
    chip = r.locator(".play-chip, .row__chip").first.bounding_box()
    title = r.locator(".row__title").bounding_box()
    assert check and chip and title
    assert check["x"] + check["width"] <= chip["x"] + 1
    assert (
        chip["x"] + chip["width"] <= title["x"] + 1 or chip["y"] + chip["height"] <= title["y"] + 1
    )
    assert page.evaluate("document.scrollingElement.scrollWidth") <= 360


def test_md_rows_two_line_and_no_overflow(md: Page, server: LiveServer) -> None:
    start(md, server, library())
    r = row(md, "Bunny")
    title = r.locator(".row__title").bounding_box()
    meta = r.locator(".row__meta").bounding_box()
    assert title and meta
    assert meta["y"] >= title["y"] + title["height"] - 1 or meta["x"] > title["x"] + title["width"]
    assert md.evaluate("document.scrollingElement.scrollWidth") <= 768


def test_320px_no_sideways_scroll_and_sheet(tiny: Page, server: LiveServer) -> None:
    start(tiny, server, library())
    assert tiny.evaluate("document.scrollingElement.scrollWidth") <= 320
    big_text(tiny)
    assert tiny.evaluate("document.scrollingElement.scrollWidth") <= 320
    tiny.evaluate("document.querySelector('#view-playlist .list-title__btn').click()")
    sheet = tiny.locator("#playlist-sheet")
    expect(sheet).to_be_visible()
    tiny.wait_for_timeout(150)
    sw, cw = sheet.evaluate("d => [d.scrollWidth, d.clientWidth]")
    assert sw <= cw


def test_tick_with_search_filtering_out_current_row(page: Page, server: LiveServer) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    start(page, server, library())
    page.evaluate(
        "() => { const i = document.querySelector('#view-playlist input[type=search]');"
        " if (i) { i.value = 'Bunny'; i.dispatchEvent(new Event('input', {bubbles: true})); } }"
    )
    server.core.emit(e.PositionChanged(e.Progress(position=100.0, duration=734.0)))
    page.wait_for_timeout(300)
    assert errors == []


def test_chip_states_and_play_accent(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.click("#p-expand")
    css = lambda sel, prop: page.evaluate(  # noqa: E731
        "([s, p]) => getComputedStyle(document.querySelector(s))[p]", [sel, prop]
    )
    assert css("#p-play", "backgroundImage") != css("#p-prev", "backgroundImage")
    assert css("#p-play", "backgroundColor") != css("#p-prev", "backgroundColor")
    assert css("#p-prev", "boxShadow") != "none"
    # focus ring
    page.focus("#p-prev")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Tab")
    ring = page.evaluate(
        "() => { const s = getComputedStyle(document.activeElement);"
        " return [s.outlineStyle, parseFloat(s.outlineWidth)]; }"
    )
    assert ring[0] != "none" and ring[1] >= 2
    # forced colors: disc still visible
    page.emulate_media(forced_colors="active")
    expect(row(page, "Bunny").locator(".row__watched")).to_be_visible()
    page.emulate_media(forced_colors="none")


def test_disabled_chip_is_flat(page: Page, server: LiveServer) -> None:
    start(page, server, library())
    page.click("#p-expand")
    page.evaluate("document.querySelector('#p-prev').disabled = true")
    page.wait_for_timeout(500)  # box-shadow transitions
    assert page.evaluate("getComputedStyle(document.querySelector('#p-prev')).boxShadow") == "none"
    assert box(page, "#p-prev")["width"] >= 40


# ==== merged from test_web_m82_browser.py ==============================
# M8.2.2: the web seek preview (``#seek-preview``, seek-preview spec 5) in a real browser.
#
# Sheets are one ``testsrc2`` JPEG made with ffmpeg; which cell is shown is read back from the
# CSSOM custom properties (``--fx``/``--fy``) the CSS uses for ``background-position``.

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
KEY = "0123456789abcdef0123456789abcdef"
INFO = e.ThumbnailInfo("i1", e.ThumbnailStatus.READY, KEY, 2.0, 367, sheets=4)  # 734 s


@pytest.fixture
def sheets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    folder = thumbnails.thumbnails_dir() / KEY
    folder.mkdir(parents=True)
    first = folder / thumbnails.sheet_name(0)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1600x900",
         "-frames:v", "1", str(first)],
        check=True, timeout=60,
    )  # fmt: skip
    for n in range(1, 4):
        shutil.copy(first, folder / thumbnails.sheet_name(n))
    return folder


def preview_state(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """() => { const p = document.querySelector('#seek-preview');
          const f = p.querySelector('.seek-preview__frame');
          const s = p.style; const r = p.getBoundingClientRect();
          const fr = f.getBoundingClientRect();
          return { hidden: p.hidden, frame: !f.hidden && getComputedStyle(f).display !== 'none',
                   fx: s.getPropertyValue('--fx'), fy: s.getPropertyValue('--fy'),
                   sheet: s.getPropertyValue('--sheet'),
                   time: p.querySelector('.seek-preview__time').textContent,
                   left: r.left, right: r.right, bottom: r.bottom, parent: p.parentElement.id,
                   width: fr.width, height: fr.height }; }"""
    )  # fmt: skip


def hover_at(page: Page, fraction: float) -> None:
    box = seek_box(page)
    page.mouse.move(box["x"] + box["width"] * fraction, box["y"] + box["height"] / 2)


def decoded(page: Page) -> None:
    """Wait until the page fetched and decoded all four sheets."""
    page.wait_for_function(
        """() => performance.getEntriesByType('resource')
                  .filter((r) => r.name.includes('/api/thumbnails/')).length >= 4"""
    )
    page.wait_for_timeout(100)


@needs_ffmpeg
def test_frame_rect_matches_the_core(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = page.evaluate(
        """async () => { const D = await import('/static/js/derived.js');
          const info = { status: 'ready', count: 250, interval_s: 2, columns: 10, rows: 10,
                         frame_width: 160, frame_height: 90 };
          const at = [0, 0.9, 1, 18, 20, 199, 498, 10000, -5, NaN];
          return at.map((t) => D.frameRect(info, t))
            .concat([D.frameRect({ ...info, status: 'pending' }, 3), D.frameRect(null, 3)]); }"""
    )
    info = dataclasses.replace(INFO, count=250, interval_s=2.0)
    want = [thumbnails.frame_rect(info, t) for t in (0, 0.9, 1, 18, 20, 199, 498, 10000, -5)]
    assert got == [list(r) if r else None for r in want] + [None, None, None]


@needs_ffmpeg
def test_hover_shows_the_frame_above_the_bar_with_no_request_per_move(
    page: Page, server: LiveServer, sheets: Path
) -> None:
    start(page, server, playing(thumbnails=INFO))
    decoded(page)
    before = page.evaluate("() => performance.getEntriesByType('resource').length")
    hover_at(page, 0.5)
    state = preview_state(page)
    assert not state["hidden"] and state["frame"] and state["parent"] == "shell"
    assert (state["width"], state["height"]) == (160, 90)
    value = 734 * 0.5
    rect = thumbnails.frame_rect(INFO, value)
    assert rect is not None
    assert abs(int(state["fx"]) - rect[1]) <= 160 and abs(int(state["fy"]) - rect[2]) <= 90
    assert f"/api/thumbnails/{KEY}/{rect[0]}.jpg" in state["sheet"]
    assert state["bottom"] <= seek_box(page)["y"]
    for fraction in (0.1, 0.3, 0.7, 0.9):
        hover_at(page, fraction)
    after = page.evaluate("() => performance.getEntriesByType('resource').length")
    assert after == before  # the sheets were preloaded: hovering fetches nothing
    page.mouse.move(5, 5)  # off the bar
    expect(page.locator("#seek-preview")).to_be_hidden()


@needs_ffmpeg
def test_the_box_stays_inside_a_360_px_viewport(
    page: Page, server: LiveServer, sheets: Path
) -> None:
    start(page, server, playing(thumbnails=INFO))
    decoded(page)
    for fraction in (0.005, 0.995):
        hover_at(page, fraction)
        state = preview_state(page)
        assert state["left"] >= 8 - 0.5 and state["right"] <= 360 - 8 + 0.5, state


@needs_ffmpeg
@pytest.mark.parametrize(
    "info",
    [
        None,
        e.ThumbnailInfo("i1", e.ThumbnailStatus.PENDING),
        e.ThumbnailInfo("i1", e.ThumbnailStatus.UNAVAILABLE),
    ],
)
def test_without_a_ready_sprite_it_is_time_only(
    page: Page, server: LiveServer, info: e.ThumbnailInfo | None
) -> None:
    start(page, server, playing(thumbnails=info))
    hover_at(page, 0.5)
    state = preview_state(page)
    assert not state["hidden"] and not state["frame"]
    assert state["time"] == "6:07"


@needs_ffmpeg
def test_a_ready_event_brings_frames_without_a_reload(
    page: Page, server: LiveServer, sheets: Path
) -> None:
    start(page, server, playing(thumbnails=e.ThumbnailInfo("i1", e.ThumbnailStatus.PENDING)))
    hover_at(page, 0.5)
    assert not preview_state(page)["frame"]
    server.core.emit(e.ThumbnailsChanged(INFO))
    decoded(page)
    hover_at(page, 0.6)
    assert preview_state(page)["frame"]


@needs_ffmpeg
def test_touch_drag_lifts_the_box_and_a_tap_shows_nothing(
    page: Page, server: LiveServer, sheets: Path
) -> None:
    start(page, server, playing(thumbnails=INFO))
    decoded(page)
    box = seek_box(page)
    y = box["y"] + box["height"] / 2
    x0 = box["x"] + box["width"] * 0.5
    touch(page, "pointerdown", x0, y)
    assert preview_state(page)["hidden"]
    touch(page, "pointermove", x0 + 40, y)
    state = preview_state(page)
    assert not state["hidden"] and state["frame"]
    assert state["bottom"] <= box["y"] - 32 + 1  # 8 px gap + 24 px lift above the finger
    touch(page, "pointerup", x0 + 40, y)
    assert preview_state(page)["hidden"]
    touch(page, "pointerdown", x0, y)  # a tap seeks and never flashes the box
    flashed = page.evaluate("() => !document.querySelector('#seek-preview').hidden")
    touch(page, "pointerup", x0, y)
    assert not flashed and preview_state(page)["hidden"]


@needs_ffmpeg
def test_touch_vertical_cancel_hides_it(page: Page, server: LiveServer, sheets: Path) -> None:
    start(page, server, playing(thumbnails=INFO))
    box = seek_box(page)
    y = box["y"] + box["height"] / 2
    x0 = box["x"] + box["width"] * 0.5
    touch(page, "pointerdown", x0, y)
    touch(page, "pointermove", x0 + 40, y)
    assert not preview_state(page)["hidden"]
    touch(page, "pointermove", x0 + 60, y + 130)
    assert preview_state(page)["hidden"]


@needs_ffmpeg
def test_keys_show_the_target_then_it_hides(page: Page, server: LiveServer, sheets: Path) -> None:
    start(page, server, playing(thumbnails=INFO))
    decoded(page)
    page.locator("#seek").focus()
    page.keyboard.press("ArrowRight")
    state = preview_state(page)
    assert not state["hidden"] and state["time"] == "4:31" and state["frame"]
    rect = thumbnails.frame_rect(INFO, 271)
    assert rect is not None and (int(state["fx"]), int(state["fy"])) == rect[1:]
    started = time.monotonic()
    expect(page.locator("#seek-preview")).to_be_hidden(timeout=3000)
    assert time.monotonic() - started >= 0.5  # 250 ms batch + 600 ms linger


@needs_ffmpeg
def test_disabled_seek_bar_shows_nothing(page: Page, server: LiveServer, sheets: Path) -> None:
    start(page, server, playing(thumbnails=INFO, devices=e.DeviceState()))
    hover_at(page, 0.5)
    assert preview_state(page)["hidden"]


@needs_ffmpeg
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_frame_background_is_black_in_both_themes(
    page: Page, server: LiveServer, sheets: Path, scheme: str
) -> None:
    page.emulate_media(color_scheme=scheme)
    start(page, server, playing(thumbnails=INFO))
    decoded(page)
    hover_at(page, 0.5)
    got = page.evaluate(
        "() => getComputedStyle(document.querySelector('.seek-preview__frame')).backgroundColor"
    )
    assert got == "rgb(0, 0, 0)"


@needs_ffmpeg
def test_hover_to_visible_frame_is_within_200_ms_with_cached_sheets(
    page: Page, server: LiveServer, sheets: Path
) -> None:
    start(page, server, playing(thumbnails=INFO))
    decoded(page)
    box = seek_box(page)
    page.mouse.move(box["x"] + 5, box["y"] + box["height"] / 2)  # enter the bar first
    page.evaluate(
        """() => { window.__t0 = performance.now();
          const p = document.querySelector('#seek-preview');
          new MutationObserver((_m, o) => {
            if (p.hidden) return;
            window.__dt = performance.now() - window.__t0; o.disconnect();
          }).observe(p, { attributes: true, attributeFilter: ['hidden', 'style'] }); }"""
    )  # fmt: skip
    page.mouse.move(box["x"] + box["width"] * 0.6, box["y"] + box["height"] / 2)
    page.wait_for_function(
        "() => window.__dt !== undefined || !document.querySelector('#seek-preview').hidden"
    )
    dt = page.evaluate("() => window.__dt ?? 0")
    assert dt < 200


# ==== merged from test_web_m83_browser.py ==============================
# M8.3.1: takeover, reconnecting and device lost in a real browser, driven by scripted faults.
#
# Unlike the M7.12 tests (a streaming fake core), the web app here runs over a real
# ``CoreService`` with ``FakeCastAdapter`` and the M4.4 fault scripts, so the banner, status line
# and player controls are checked against what the core really sends (web-ui.md 5.11, 6).


def test_takeover_banner_and_take_control_back_real_core(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    core.on_loop(core.adapter.simulate_takeover)
    slot = page.locator("#banner-slot")
    expect(slot.locator(".banner__msg")).to_have_text(user_text("cast_taken_over"))
    expect(slot.locator(".banner--warn")).to_have_count(1)
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Take control back")
    expect(page.locator("#p-next")).to_be_disabled()
    expect(page.locator("#p-stop")).to_be_disabled()

    loads = len(core.adapter.loads)
    slot.get_by_role("button", name="Take control back").click()
    wait(lambda: len(core.adapter.loads) == loads + 1)
    expect(slot.locator(".app-banner")).to_have_count(0)
    expect(page.locator("#p-play")).not_to_have_attribute("aria-label", "Take control back")


def test_reconnecting_banner_follows_the_connection(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    core.on_loop(core.adapter.simulate_socket_loss)
    slot = page.locator("#banner-slot")
    expect(slot).to_contain_text("Lost connection to Living Room. Reconnecting...")
    expect(slot.locator(".banner__close")).to_have_count(0)  # no Dismiss
    expect(page.locator("#player-status")).to_have_text("Reconnecting...")
    expect(page.locator("#p-stop")).to_be_disabled()

    core.on_loop(core.adapter.simulate_reconnect)
    expect(slot.locator(".app-banner")).to_have_count(0)
    expect(page.locator("#p-stop")).to_be_enabled()


def test_reconnecting_banner_disconnect(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    core.on_loop(core.adapter.simulate_socket_loss)
    slot = page.locator("#banner-slot")
    slot.get_by_role("button", name="Disconnect").click()
    wait(lambda: core.snap.devices.selected is None)
    expect(slot.locator(".app-banner")).to_have_count(0)


def test_device_lost_banner_then_reconnecting_then_play_again(
    page: Page, fast: RealCoreServer
) -> None:
    core = _playing(page, fast)
    core.adapter.connect_error = CastConnectError("unreachable")
    core.on_loop(core.adapter.simulate_socket_loss)
    slot = page.locator("#banner-slot")
    expect(slot.locator(".banner__msg")).to_have_text(user_text("cast_device_lost"))
    expect(slot.locator(".banner--danger")).to_have_count(1)
    expect(slot.get_by_role("button", name="Play again")).to_be_visible()
    expect(page.locator("#p-play")).to_be_enabled()  # transport except Play (6)
    expect(page.locator("#p-stop")).to_be_disabled()

    slot.locator(".banner__close").click()  # dismissed: the outage still shows
    expect(slot).to_contain_text("Lost connection to Living Room. Reconnecting...")

    core.adapter.connect_error = None  # the device comes back
    wait(lambda: core.snap.state is PlayerState.IDLE)
    expect(slot.locator(".app-banner")).to_have_count(0)
    loads = len(core.adapter.loads)
    page.locator("#p-play").click()
    wait(lambda: len(core.adapter.loads) == loads + 1)


def test_derived_controls_while_reconnecting_and_lost(page: Page, slow: RealCoreServer) -> None:
    page.goto(slow.url + "#/login")
    got = page.evaluate(
        """async () => {
        const D = await import('/static/js/derived.js');
        const on = { devices: { selected: 'u', available: [] }, plan: {}, state: 'connecting',
          queue: { entries: [{ item_id: 'a' }], current_item_id: 'a' },
          progress: { position: 1, duration: 10 }, volume: { level: 0.5, muted: false },
          playlists: { active_id: 'p', playlists: [{ playlist_id: 'p' }] } };
        const pick = (c) => [c.play, c.stop, c.next, c.seek, c.volume, c.shuffle, c.playLabel];
        return {
          reconnecting: pick(D.playerControls(on)),
          lost: pick(D.playerControls(on, { lost: true })),
          lostBack: pick(D.playerControls({ ...on, state: 'idle' }, { lost: true })),
        };
        }"""
    )
    # desktop 6: reconnecting disables transport; device lost disables all but Play
    assert got["reconnecting"] == ["", "", "", "", None, "", "Play"]
    assert got["lost"] == [None, "", "", "", None, "", "Play"]
    assert got["lostBack"] == [None, "", "", "", None, "", "Play"]


# ==== merged from test_web_m87_browser.py ==============================
# M8.7: M8.3 review follow-ups in a real browser over a real core (designer D1, D2; handoff 370).
#
# D1: while device lost (retries going on) the status line says "Device lost" and the device card
# "Not reachable" with the danger dot (user decision 2026-11-23). D2: while reconnecting the row
# play buttons and the Continue card's Resume are off.


def test_device_lost_status_line_and_device_card(page: Page, fast: RealCoreServer) -> None:
    core = _playing(page, fast)
    core.adapter.connect_error = CastConnectError("unreachable")
    core.on_loop(core.adapter.simulate_socket_loss)
    card = page.locator("#device-card")
    expect(page.locator("#player-status")).to_have_text("Device lost")
    expect(card.locator(".device-card__status-text")).to_have_text("Not reachable")
    expect(card.locator(".dot")).to_have_class("dot dot--danger")
    expect(card).to_have_attribute("aria-label", "Device: Living Room, Not reachable")
    expect(page.locator("#p-play")).to_be_enabled()  # 6: transport except Play

    page.locator("#banner-slot .banner__close").click()  # dismissed: still device lost
    expect(page.locator("#banner-slot")).to_contain_text("Reconnecting...")
    expect(page.locator("#player-status")).to_have_text("Device lost")

    core.adapter.connect_error = None  # the device comes back
    wait(lambda: core.snap.state is PlayerState.IDLE)
    expect(card.locator(".device-card__status-text")).to_contain_text("Connected")
    expect(page.locator("#player-status")).not_to_have_text("Device lost")


def test_reconnecting_holds_row_play_and_resume(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    page.goto(slow.url + "#/queue")
    chip = page.locator("#view-queue .row .play-chip").first
    expect(chip).not_to_have_attribute("aria-disabled", "true")
    core.on_loop(core.adapter.simulate_socket_loss)
    expect(page.locator("#player-status")).to_have_text("Reconnecting...")
    expect(page.locator("#device-card .device-card__status-text")).to_have_text("Reconnecting...")
    expect(chip).to_have_attribute("aria-disabled", "true")
    loads = len(core.adapter.loads)
    chip.click(force=True)  # aria-disabled: the handler must ignore it
    page.goto(slow.url + "#/library")
    resume = page.locator(".continue-card button")
    expect(resume).to_be_visible()
    expect(resume).to_have_attribute("aria-disabled", "true")
    resume.click(force=True)
    page.wait_for_timeout(200)
    assert len(core.adapter.loads) == loads  # nothing was sent

    core.on_loop(core.adapter.simulate_reconnect)
    wait(lambda: core.snap.state is not PlayerState.CONNECTING)
    core.send(Stop())  # the card shows again once nothing plays
    expect(resume).to_be_visible()
    expect(resume).not_to_have_attribute("aria-disabled", "true")
    page.goto(slow.url + "#/queue")
    expect(chip).not_to_have_attribute("aria-disabled", "true")


def test_derived_lost_and_held(page: Page, slow: RealCoreServer) -> None:
    page.goto(slow.url + "#/login")
    got = page.evaluate(
        """async () => {
        const D = await import('/static/js/derived.js');
        const snap = (state, plan) => ({ devices: { selected: 'u', available: [] }, plan, state,
          queue: { entries: [] }, progress: {} });
        const re = snap('connecting', {});
        const card = (s, lost) => {
          const c = D.deviceCard(s, false, 'TV', lost);
          return [c.text, c.dot];
        };
        const line = (s, lost) => D.statusLine(s, null, lost);
        return {
          line: [line(re, false), line(re, true), line(snap('connecting', null), true),
                 line(snap('idle', {}), true)],
          card: [card(re, false), card(re, true), card(snap('paused', {}), true)],
          held: [D.playHeld(re), D.playHeld(re, { lost: true }), D.playHeld(re, { takeover: true }),
                 D.playHeld(snap('paused', {}))],
        };
        }"""
    )
    assert got["line"] == ["Reconnecting...", "Device lost", "Device lost", None]
    assert got["card"] == [
        ["Reconnecting...", "dot--warn"],
        ["Not reachable", "dot--danger"],
        ["Chromecast - Connected", "dot--ok"],
    ]
    assert got["held"] == [True, False, False, False]


# ==== merged from test_web_m87_tester_browser.py ==============================
# M8.7 tester: held row play buttons ignore the keyboard, and Disconnect releases the hold.


def test_held_chip_ignores_keyboard_and_current_row_pause(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    page.goto(slow.url + "#/queue")
    chip = page.locator("#view-queue .row .play-chip").first
    core.on_loop(core.adapter.simulate_socket_loss)
    expect(chip).to_have_attribute("aria-disabled", "true")
    loads, calls = len(core.adapter.loads), len(core.adapter.calls)
    chip.focus()
    for key in ("Enter", "Space"):
        page.keyboard.press(key)
    page.wait_for_timeout(300)
    assert len(core.adapter.loads) == loads
    assert len(core.adapter.calls) == calls


def test_disconnect_while_reconnecting_releases_hold(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    page.goto(slow.url + "#/queue")
    chip = page.locator("#view-queue .row .play-chip").first
    core.on_loop(core.adapter.simulate_socket_loss)
    expect(chip).to_have_attribute("aria-disabled", "true")
    page.locator("#banner-slot").get_by_role("button", name="Disconnect").click()
    wait(lambda: core.snap.devices.selected is None)
    expect(chip).not_to_have_attribute("aria-disabled", "true")


# ==== merged from test_web_m88_browser.py ==============================
# M8.8: M8.7 review follow-ups in a real browser over a real core (designer D2, D3; handoff 373).
#
# D2: while device lost (retries going on) the device sheet row of the selected device says
# "{model} - Not reachable", like the card. D3: while reconnecting (play held) a row-body tap or
# Enter sends nothing; select mode still toggles rows.


def test_device_lost_sheet_row_follows_card(page: Page, fast: RealCoreServer) -> None:
    core = _playing(page, fast)
    page.click("#device-card")
    line = page.locator("#device-sheet .device-row__line").first
    expect(line).to_have_text("Chromecast - Connected")
    core.adapter.connect_error = CastConnectError("unreachable")
    core.on_loop(core.adapter.simulate_socket_loss)
    expect(page.locator("#player-status")).to_have_text("Device lost")
    expect(line).to_have_text("Chromecast - Not reachable")

    core.adapter.connect_error = None  # the device comes back
    wait(lambda: core.snap.state is PlayerState.IDLE)
    expect(line).to_have_text("Chromecast - Connected")


def test_reconnecting_sheet_row_says_reconnecting(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    page.click("#device-card")
    core.on_loop(core.adapter.simulate_socket_loss)
    expect(page.locator("#device-sheet .device-row__line").first).to_have_text(
        "Chromecast - Reconnecting..."
    )


def test_reconnecting_row_open_sends_nothing(page: Page, slow: RealCoreServer) -> None:
    frames: list[str] = []
    page.on("websocket", lambda ws: ws.on("framesent", lambda f: frames.append(str(f))))
    core = _playing(page, slow)
    core.on_loop(core.adapter.simulate_socket_loss)
    expect(page.locator("#player-status")).to_have_text("Reconnecting...")
    loads, seen = len(core.adapter.loads), len(frames)
    for view in ("queue", "playlist"):
        page.goto(f"{slow.url}#/{view}")
        body = page.locator(f"#view-{view} .row .row__body").first
        expect(body).to_be_visible()
        expect(body).not_to_have_attribute("aria-disabled", "true")  # stays focusable / tappable
        body.click()
        body.focus()
        page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    assert not [f for f in frames[seen:] if "play_item" in f]
    assert len(core.adapter.loads) == loads

    # select mode still toggles the row while held
    page.evaluate(
        "[...document.querySelectorAll('#view-playlist .list-actions button')]"
        ".find(b => b.getAttribute('aria-label') === 'Select').click()"
    )
    page.wait_for_function("document.querySelector('#view-playlist [data-selecting]') !== null")
    body = page.locator("#view-playlist .row .row__body").first
    body.click()
    expect(body).to_have_attribute("aria-pressed", "true")
    assert not [f for f in frames[seen:] if "play_item" in f]

    core.on_loop(core.adapter.simulate_reconnect)  # released: a tap plays again
    wait(lambda: core.snap.state is not PlayerState.CONNECTING)
    page.goto(f"{slow.url}#/queue")
    expect(page.locator("#player-status")).not_to_have_text("Reconnecting...")
    loads = len(core.adapter.loads)
    page.locator("#view-queue .row .row__body").first.click()
    wait(lambda: len(core.adapter.loads) > loads)


def test_reconnecting_holds_row_sheet_play(page: Page, slow: RealCoreServer) -> None:
    frames: list[str] = []
    page.on("websocket", lambda ws: ws.on("framesent", lambda f: frames.append(str(f))))
    core = _playing(page, slow)
    page.goto(f"{slow.url}#/queue")
    page.locator("#view-queue .row__more").first.click()
    play = page.locator("#row-sheet .menu__item").filter(has_text="Play").first
    expect(play).to_be_enabled()
    core.on_loop(core.adapter.simulate_socket_loss)  # while the sheet is open
    expect(page.locator("#player-status")).to_have_text("Reconnecting...")
    expect(play).to_be_disabled()
    expect(play).to_contain_text("Reconnecting...")  # the reason line
    seen = len(frames)
    play.click(force=True)
    page.wait_for_timeout(200)
    assert not [f for f in frames[seen:] if "play_item" in f]

    core.on_loop(core.adapter.simulate_reconnect)  # released: Play works again
    expect(play).to_be_enabled()
    loads = len(core.adapter.loads)
    play.click()
    wait(lambda: len(core.adapter.loads) > loads)


def test_disconnect_releases_row_hold_and_lost_not_held(page: Page, slow: RealCoreServer) -> None:
    core = _playing(page, slow)
    core.on_loop(core.adapter.simulate_socket_loss)
    slot = page.locator("#banner-slot")
    slot.get_by_role("button", name="Disconnect").click()
    wait(lambda: core.snap.devices.selected is None)
    page.goto(f"{slow.url}#/queue")
    page.locator("#view-queue .row__more").first.click()
    play = page.locator("#row-sheet .menu__item").filter(has_text="Play").first
    expect(play).not_to_contain_text("Reconnecting...")
