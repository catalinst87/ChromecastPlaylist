# ruff: noqa: E501, F811  (pytest fixtures imported from helpers/ are parameters here)
"""M7.11: the web remote's shell in a real browser (Chromium via Playwright, ``-m web``).

A real web listener (``create_app`` with a PIN and a streaming fake core) runs on its own loop
thread. Covers login (5.12: idle, wrong PIN, throttled, unreachable, expired, saved route),
routes and tabs, theme override without flash, the WebSocket client (snapshot, reconnect with
backoff, resync on a seq gap, 4401), the offline banner and write controls (5.11), the PWA
manifest (no service worker) and that no CSP violation happens.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp import WSCloseCode, web
from playwright.sync_api import Browser, Page, expect

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.web.server import create_app
from chromecastplaylist.web.ws import SOCKETS
from helpers.web_auth import PIN
from helpers.web_browser import (  # noqa: F401
    LiveServer,
    bar_button,
    browser,
    lib_row,
    library,
    make_lib,
    moves,
    nothing_sent,
    open_library,
    page,
    paths,
    playing,
    reordered,
    row,
    sent,
    server,
    sign_in,
)
from helpers.web_browser import snap as tracks_snap
from helpers.web_server import LOCAL
from helpers.web_ws import StreamCore  # noqa: F401

pytestmark = pytest.mark.web

# ---- Login (5.12) -------------------------------------------------------------------------------


def test_login_wrong_pin_then_right(page: Page, server: LiveServer) -> None:
    page.goto(server.url)
    expect(page.locator("#login")).to_be_visible()
    expect(page.locator("#shell")).to_be_hidden()
    assert page.evaluate("location.hash") == "#/login"
    pin = page.locator("#pin")
    for attr, value in [
        ("type", "password"),
        ("inputmode", "numeric"),
        ("autocomplete", "current-password"),
        ("maxlength", "12"),
    ]:
        expect(pin).to_have_attribute(attr, value)
    expect(page.locator("#login-notice")).to_be_hidden()
    sign = page.locator("#sign-in")
    pin.fill("123")
    expect(sign).to_be_disabled()
    pin.fill("1234")
    expect(sign).to_be_enabled()
    pin.press("Enter")
    expect(page.locator("#login-error")).to_have_text("That PIN isn't right.")
    expect(pin).to_have_value("")
    expect(pin).to_be_focused()
    show = page.locator("#pin-show")
    expect(show).to_have_attribute("aria-label", "Show PIN")
    expect(show).to_have_attribute("aria-controls", "pin")
    page.click("#pin-show")
    expect(pin).to_have_attribute("type", "text")
    # 5.12 (designer D5): the name changes, no aria-pressed ("Hide PIN, pressed" is ambiguous)
    expect(show).to_have_attribute("aria-label", "Hide PIN")
    expect(show).not_to_have_attribute("aria-pressed", re.compile(".*"))
    expect(show).to_have_text("Hide")
    page.click("#pin-show")
    expect(pin).to_have_attribute("type", "password")
    expect(show).to_have_attribute("aria-label", "Show PIN")
    expect(show).to_have_text("Show")
    page.click("#pin-show")
    pin.fill(PIN)
    pin.press("Enter")
    expect(page.locator("#shell")).to_be_visible()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    assert page.evaluate("location.hash") == "#/"
    expect(page.locator("#tab-playlist")).to_have_attribute("aria-selected", "true")
    expect(page.locator("#view-playlist")).to_be_visible()
    # nothing secret is kept in storage
    stored = page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}])")
    assert PIN not in stored and "csrf" not in stored.lower()
    # a reload keeps the session (cookie + GET /api/session), no login view
    page.reload()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    expect(page.locator("#login")).to_be_hidden()


def test_throttled_login_counts_down(page: Page, server: LiveServer) -> None:
    page.goto(server.url)
    pin = page.locator("#pin")
    for _ in range(4):  # 3 free failures, the 4th starts a 1 s wait
        pin.fill("0000")
        pin.press("Enter")
        expect(page.locator("#login-error")).to_have_text("That PIN isn't right.")
    pin.fill(PIN)
    pin.press("Enter")
    expect(page.locator("#login-error")).to_have_text("Too many attempts. Try again in 1 s.")
    expect(page.locator("#sign-in")).to_be_disabled()
    expect(page.locator("#sign-in")).to_be_enabled(timeout=3000)
    expect(page.locator("#login-error")).to_have_text("")
    pin.press("Enter")
    expect(page.locator("#shell")).to_be_visible()


def test_unreachable_login(page: Page, server: LiveServer) -> None:
    page.goto(server.url)
    page.route("**/api/login", lambda route: route.abort())
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#login-error")).to_have_text(
        "Can't reach the player. Is the web interface turned on?"
    )
    expect(page.locator("#pin")).not_to_have_attribute("readonly", "")
    expect(page.locator("#sign-in-label")).to_have_text("Sign in")


def test_expired_session_returns_to_the_same_route(page: Page, server: LiveServer) -> None:
    sign_in(page, server, "#/library")
    expect(page.locator("#tab-library")).to_have_attribute("aria-selected", "true")
    server.call(server.auth.end_all())  # a new PIN: sockets close with 4401
    expect(page.locator("#login")).to_be_visible()
    expect(page.locator("#login-notice")).to_be_visible()
    expect(page.locator("#login-notice")).to_have_text("You were signed out. Enter the PIN again.")
    page.fill("#pin", PIN)
    page.press("#pin", "Enter")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    assert page.evaluate("location.hash") == "#/library"


def test_sign_out_shows_login_without_notice(page: Page, server: LiveServer) -> None:
    sign_in(page, server)
    page.click("#more-btn")
    page.click("#sign-out")
    expect(page.locator("#login")).to_be_visible()
    expect(page.locator("#login-notice")).to_be_hidden()
    page.reload()  # the cookie is gone
    expect(page.locator("#login")).to_be_visible()


# ---- Routes, tabs, theme -------------------------------------------------------------------------


def test_routes_and_tab_keys(page: Page, server: LiveServer) -> None:
    sign_in(page, server)
    page.focus("#tab-playlist")
    page.keyboard.press("ArrowRight")
    assert page.evaluate("location.hash") == "#/queue"
    expect(page.locator("#view-queue")).to_be_visible()
    expect(page.locator("#view-playlist")).to_be_hidden()
    page.keyboard.press("End")
    expect(page.locator("#tab-library")).to_be_focused()
    expect(page.locator("#tab-library")).to_have_attribute("aria-selected", "true")
    page.keyboard.press("ArrowRight")  # wraps
    expect(page.locator("#tab-playlist")).to_have_attribute("aria-selected", "true")
    page.evaluate("location.hash = '#/nowhere'")
    page.wait_for_function("location.hash === '#/'")
    page.click("#more-btn")
    page.click("[data-go='#/settings']")
    expect(page.locator("#view-settings")).to_be_visible()
    expect(page.locator("#more-menu")).to_be_hidden()


def test_theme_override_is_applied_before_paint_and_persists(
    browser: Browser, server: LiveServer
) -> None:
    ctx = browser.new_context(color_scheme="light")
    ctx.add_init_script("localStorage.setItem('cp.theme', 'dark')")
    page = ctx.new_page()
    # what the first stylesheet sees: theme.js ran before it (blocking, in <head>)
    page.goto(server.url)
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    bg = page.evaluate("getComputedStyle(document.documentElement).backgroundColor")
    assert bg == "rgb(7, 17, 28)"  # dark --bg
    ctx.close()


def test_theme_menu(page: Page, server: LiveServer) -> None:
    page.emulate_media(color_scheme="dark")
    sign_in(page, server)
    root = "document.documentElement.dataset.theme"
    assert page.evaluate(root) is None
    page.click("#more-btn")
    expect(page.locator("#more-menu .menu__item").first).to_be_focused()
    page.click("[data-theme-choice='light']")
    assert page.evaluate(root) == "light"
    assert page.evaluate("localStorage.getItem('cp.theme')") == "light"
    expect(page.locator("[data-theme-choice='light']")).to_have_attribute("aria-checked", "true")
    expect(page.locator("[data-theme-choice='system']")).to_have_attribute("aria-checked", "false")
    page.reload()
    expect(page.locator("#shell")).to_be_visible()
    assert page.evaluate(root) == "light"
    page.click("#more-btn")
    page.click("[data-theme-choice='system']")
    assert page.evaluate(root) is None
    assert page.evaluate("localStorage.getItem('cp.theme')") is None
    page.keyboard.press("Escape")
    expect(page.locator("#more-menu")).to_be_hidden()
    expect(page.locator("#more-btn")).to_be_focused()


def test_menu_is_not_inside_a_blurred_ancestor(page: Page, server: LiveServer) -> None:
    sign_in(page, server)
    nested = page.evaluate(
        """() => { let n = document.getElementById('more-menu').parentElement;
        for (; n; n = n.parentElement) { const cs = getComputedStyle(n);
          if (cs.backdropFilter !== 'none' || cs.filter !== 'none' || Number(cs.opacity) < 1)
            return n.className; } return null; }"""
    )
    assert nested is None


# ---- Link state, offline banner (5.11) ---------------------------------------------------------


def test_offline_banner_dims_and_disables_writes_then_back_online(
    page: Page, server: LiveServer
) -> None:
    sign_in(page, server)
    page.evaluate(
        """async () => { const b = document.createElement('button'); b.id = 'w';
        b.dataset.write = ''; b.setAttribute('aria-label', 'Play');
        document.querySelector('.app-nav').append(b);  // views re-render on a snapshot
        (await import('/static/js/app.js')).syncWrites(); }"""
    )
    expect(page.locator("#w")).not_to_have_attribute("aria-disabled", "true")
    server.core.refuse = True  # reconnects fail until it is cleared
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#link-banner")).to_be_visible()
    expect(page.locator("#link-banner")).to_contain_text("Connection lost. Reconnecting...")
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    expect(page.locator("#w")).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#w")).to_have_attribute("aria-label", "Play, unavailable while offline")
    opacity = "s => Number(getComputedStyle(document.querySelector(s)).opacity)"
    assert page.evaluate(opacity, ".app-main") == pytest.approx(0.6)
    assert page.evaluate(opacity, ".app-header") == 1
    assert page.evaluate(opacity, ".shell") == 1
    server.core.refuse = False
    expect(page.locator("#shell")).to_have_attribute("data-link", "online", timeout=15000)
    expect(page.locator("#link-banner")).to_be_hidden()
    expect(page.locator(".toast")).to_have_text("Back online")
    expect(page.locator("#w")).to_have_attribute("aria-label", "Play")
    expect(page.locator(".toast")).to_have_count(0, timeout=4000)  # 2 s


def test_retry_now_appears_after_10_s_offline(page: Page, server: LiveServer) -> None:
    page.clock.install()
    sign_in(page, server)
    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#link-banner")).to_be_visible()
    expect(page.locator("#retry-now")).to_be_hidden()
    page.clock.run_for(10_500)
    expect(page.locator("#retry-now")).to_be_visible()
    server.core.refuse = False
    # a backoff retry may win the race and hide the button first; dispatch needs no visibility
    page.locator("#retry-now").dispatch_event("click")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    expect(page.locator("#retry-now")).to_be_hidden()


def test_snapshot_and_events_reach_the_store(page: Page, server: LiveServer) -> None:
    from chromecastplaylist.core.events import PlayerState, StateChanged

    sign_in(page, server)
    get = "async () => (await import('/static/js/app.js')).store.snapshot.state"
    assert page.evaluate(get) == "disconnected"
    server.core.emit(StateChanged(PlayerState.PLAYING))
    page.wait_for_function(
        "async () => (await import('/static/js/app.js')).store.snapshot.state === 'playing'"
    )


# ---- WebSocket client and store, against a fake socket ---------------------------------------

FAKE = """
class FakeSocket {
  static all = [];
  constructor(url) { this.url = url; this.sent = []; FakeSocket.all.push(this); }
  send(t) { this.sent.push(JSON.parse(t)); }
  close(code) { this.closedWith = code; }
  frame(f) { this.onmessage({ data: JSON.stringify({ v: 1, ...f }) }); }
  drop(code) { this.onclose({ code }); }
}
"""


def run_js(page: Page, server: LiveServer, body: str) -> Any:
    page.goto(server.url + "#/login")
    return page.evaluate(
        f"""async () => {{
        const {{ LinkClient, backoffDelay }} = await import('/static/js/ws.js');
        const {{ Store, applyFrame, LINK }} = await import('/static/js/store.js');
        {FAKE}
        const timers = [];
        const tick = () => new Promise(r => setTimeout(r, 0));
        {body}
        }}"""
    )


def test_backoff_delays(page: Page, server: LiveServer) -> None:
    got = run_js(
        page,
        server,
        """return [0, 1, 2, 3, 4, 5, 9].map(n => [backoffDelay(n, () => 0),
                                                   backoffDelay(n, () => 0.5),
                                                   backoffDelay(n, () => 1)]);""",
    )
    bases = [0.5, 1, 2, 4, 8, 8, 8]
    assert got == [[b * 0.75, b, b * 1.25] for b in bases]


def test_link_client_reconnects_resyncs_and_signs_out(page: Page, server: LiveServer) -> None:
    got = run_js(
        page,
        server,
        """
        const store = new Store(); const out = {}; let session = 'ok'; let signedOut = null;
        const client = new LinkClient({ store, url: 'ws://x/api/ws',
          checkSession: async () => {
            if (session === 'down') throw new Error('x');
            return session; },
          onSignedOut: (c) => { signedOut = c; }, WebSocketImpl: FakeSocket,
          setTimer: (fn, ms) => { timers.push([fn, ms]); return timers.length; },
          clearTimer: () => {}, random: () => 0.5 });
        client.start(); out.first = store.link; await tick();
        const s1 = FakeSocket.all[0];
        out.sendBefore = client.send({ type: 'play' });
        s1.frame({ type: 'snapshot', seq: 0, state: 'IDLE', queue: { entries: [] } });
        out.online = store.link;
        out.sendAfter = client.send({ type: 'play' });
        s1.frame({ type: 'state_changed', seq: 1, state: 'PLAYING' });
        out.noResync = s1.sent.filter(f => f.type === 'resync').length;
        s1.frame({ type: 'volume_changed', seq: 5, volume: { level: 0.5, muted: false } });
        out.resync = s1.sent.filter(f => f.type === 'resync').length;
        out.snap = JSON.stringify(store.snapshot);
        s1.drop(1006); out.afterDrop = store.link;
        session = 'down'; timers.shift()[0](); await tick();
        out.delays = timers.map(t => t[1]);
        timers.shift()[0](); await tick(); session = 'ok';
        timers.shift()[0](); await tick();
        out.sockets = FakeSocket.all.length;
        out.allDelays = [500, 1000, 2000];
        const s2 = FakeSocket.all[1];
        s2.frame({ type: 'snapshot', seq: 0, state: 'PAUSED' });
        out.back = store.link; out.state = store.snapshot.state;
        s2.frame({ type: 'state_changed', seq: 1, state: 'PLAYING' });
        out.resync2 = s2.sent.filter(f => f.type === 'resync').length;
        s2.drop(4401); out.final = store.link; out.signedOut = signedOut;
        out.timersLeft = timers.length;
        out.sent = s1.sent.filter(f => f.type === 'play');
        return out;""",
    )
    assert got["first"] == "connecting"
    assert got["sendBefore"] is False
    assert got["online"] == "online"
    assert got["sendAfter"] is True
    assert got["sent"] == [{"type": "play", "v": 1, "req": "c1"}]
    assert got["noResync"] == 0
    assert got["resync"] == 1  # seq 1 -> 5 is a gap
    assert '"state":"PLAYING"' in got["snap"] and '"level":0.5' in got["snap"]
    assert got["afterDrop"] == "offline"
    assert got["sockets"] == 2  # two failed session checks opened no socket
    assert got["back"] == "online" and got["state"] == "PAUSED"
    assert got["resync2"] == 0  # a new connection starts from its own snapshot
    assert got["final"] == "signed-out" and got["signedOut"] == "session_expired"
    assert got["timersLeft"] == 0  # no reconnect after 4401


def test_link_client_backs_off_and_resets(page: Page, server: LiveServer) -> None:
    got = run_js(
        page,
        server,
        """
        const store = new Store();
        const client = new LinkClient({ store, url: 'ws://x', checkSession: async () => 'ok',
          WebSocketImpl: FakeSocket, setTimer: (fn, ms) => { timers.push([fn, ms]); return 1; },
          clearTimer: () => {}, random: () => 0.5 });
        client.start(); await tick();
        const delays = [];
        for (let i = 0; i < 6; i++) {
          FakeSocket.all.at(-1).drop(1006);
          const [fn, ms] = timers.shift(); delays.push(ms); fn(); await tick();
        }
        FakeSocket.all.at(-1).frame({ type: 'snapshot', seq: 0 });
        FakeSocket.all.at(-1).drop(1001);
        delays.push(timers.shift()[1]);
        return delays;""",
    )
    assert got == [500, 1000, 2000, 4000, 8000, 8000, 500]


def test_link_client_protocol_mismatch_and_signed_out_check(page: Page, server: LiveServer) -> None:
    got = run_js(
        page,
        server,
        """
        let reloads = 0; let signedOut = null;
        const store = new Store();
        const a = new LinkClient({ store, url: 'ws://x', checkSession: async () => 'ok',
          WebSocketImpl: FakeSocket, onProtocolMismatch: () => reloads++,
          setTimer: () => 1, clearTimer: () => {} });
        a.start(); await tick();
        FakeSocket.all[0].onmessage({ data: JSON.stringify({ v: 2, type: 'snapshot', seq: 0 }) });
        const b = new LinkClient({ store: new Store(), url: 'ws://x',
          checkSession: async () => 'signed-out', onSignedOut: c => { signedOut = c; },
          WebSocketImpl: FakeSocket, setTimer: () => 1, clearTimer: () => {} });
        b.start(); await tick();
        return { reloads, closed: FakeSocket.all[0].closedWith, sockets: FakeSocket.all.length,
                 signedOut, link: b.store.link };""",
    )
    assert got == {
        "reloads": 1,
        "closed": 1000,
        "sockets": 1,
        "signedOut": "not_signed_in",
        "link": "signed-out",
    }


def test_store_apply_frame_is_pure(page: Page, server: LiveServer) -> None:
    got = run_js(
        page,
        server,
        """
        const s0 = applyFrame(null, { v: 1, type: 'snapshot', seq: 0, state: 'IDLE', plan: null });
        const s1 = applyFrame(s0, { v: 1, type: 'plan_changed', seq: 1, plan: { mode: 'DIRECT' } });
        const s2 = applyFrame(s1, { v: 1, type: 'error', seq: 2, code: 'x' });
        const s3 = applyFrame(s1, { v: 1, type: 'future_event', seq: 3, state: 'BAD' });
        const before = applyFrame(null, { v: 1, type: 'state_changed', seq: 0, state: 'X' });
        return { s0, s1, same: s2 === s1 && s3 === s1, untouched: s0.plan, before };""",
    )
    assert got["s0"] == {"state": "IDLE", "plan": None}
    assert got["s1"] == {"state": "IDLE", "plan": {"mode": "DIRECT"}}
    assert got["same"] is True and got["untouched"] is None and got["before"] is None


# ---- Seamless wake, visibility pause, liveness probe, grace period, session timeout (M11.33) ----


def test_link_client_pauses_backoff_while_hidden_and_wakes_immediately(
    page: Page, server: LiveServer
) -> None:
    got = run_js(
        page,
        server,
        """
        const { OFFLINE_GRACE_MS } = await import('/static/js/ws.js');
        const store = new Store();
        const active = new Map();
        let nextId = 1;
        const setTimer = (fn, ms) => { const id = nextId++; active.set(id, { fn, ms }); return id; };
        const clearTimer = (id) => { active.delete(id); };
        const pendingMs = () => [...active.values()].map(t => t.ms);
        const fireByMs = (ms) => {
          for (const [id, t] of [...active.entries()]) {
            if (t.ms === ms) { active.delete(id); t.fn(); return true; }
          }
          return false;
        };
        let hidden = false;
        let session = 'ok';
        const client = new LinkClient({
          store, url: 'ws://x/api/ws',
          checkSession: async () => { if (session === 'down') throw new Error('down'); return session; },
          WebSocketImpl: FakeSocket, setTimer, clearTimer, random: () => 0.5,
          isHidden: () => hidden, offlineGraceMs: OFFLINE_GRACE_MS,
        });
        client.start(); await tick();
        FakeSocket.all[0].frame({ type: 'snapshot', seq: 0, state: 'PLAYING' });
        const out = {};

        // Drop while hidden: no backoff timer, no grace timer, no offline flash, writes blocked.
        hidden = true;
        client.pause();
        FakeSocket.all[0].drop(1006);
        out.timersWhileHidden = pendingMs();
        out.linkWhileHidden = store.link;
        out.sendWhileHidden = client.send({ type: 'play' });

        // Wake: connects immediately (0 ms delay) inside grace, no offline flash, writes stay blocked until snapshot.
        hidden = false;
        client.wake();
        await tick();
        out.socketsAfterWake = FakeSocket.all.length;
        out.timersDuringWake = pendingMs();
        out.linkDuringWake = store.link;
        out.sendBeforeSnapshot = client.send({ type: 'play' });
        FakeSocket.all[1].frame({ type: 'snapshot', seq: 0, state: 'PAUSED' });
        out.timersAfterSnapshot = pendingMs();
        out.sendAfterSnapshot = client.send({ type: 'play' });

        // Real visible outage climbs backoff, then hides -> timer paused; wake resets attempt to 0.
        session = 'down';
        FakeSocket.all[1].drop(1006);
        fireByMs(OFFLINE_GRACE_MS);
        out.realOffline = store.link;
        fireByMs(500); await tick();   // attempt 0 fails -> schedules 1000
        fireByMs(1000); await tick();  // attempt 1 fails -> schedules 2000
        out.beforeHideBackoff = pendingMs();
        hidden = true;
        client.pause();
        out.afterHideBackoff = pendingMs();
        session = 'ok';
        hidden = false;
        client.wake();
        await tick();
        out.socketsAfterOutageWake = FakeSocket.all.length;
        // If this new socket drops immediately, attempt was reset -> 500 ms (not 4000 ms).
        FakeSocket.all[2].drop(1006);
        out.resetDelay = pendingMs();
        client.stop();
        return out;""",
    )
    assert got["timersWhileHidden"] == []
    assert got["linkWhileHidden"] == "online"
    assert got["sendWhileHidden"] is False
    assert got["socketsAfterWake"] == 2
    assert got["timersDuringWake"] == [1200]
    assert got["linkDuringWake"] == "online"
    assert got["sendBeforeSnapshot"] is False
    assert got["timersAfterSnapshot"] == []
    assert got["sendAfterSnapshot"] is True
    assert got["realOffline"] == "offline"
    assert got["beforeHideBackoff"] == [2000]
    assert got["afterHideBackoff"] == []
    assert got["socketsAfterOutageWake"] == 3
    assert got["resetDelay"] == [500]


def test_link_client_probes_open_socket_on_wake_and_recovers_half_open(
    page: Page, server: LiveServer
) -> None:
    got = run_js(
        page,
        server,
        """
        const { OFFLINE_GRACE_MS, PROBE_TIMEOUT_MS } = await import('/static/js/ws.js');
        const store = new Store();
        const active = new Map();
        let nextId = 1;
        const setTimer = (fn, ms) => { const id = nextId++; active.set(id, { fn, ms }); return id; };
        const clearTimer = (id) => { active.delete(id); };
        const pendingMs = () => [...active.values()].map(t => t.ms);
        const fireByMs = (ms) => {
          for (const [id, t] of [...active.entries()]) {
            if (t.ms === ms) { active.delete(id); t.fn(); return true; }
          }
          return false;
        };
        const client = new LinkClient({
          store, url: 'ws://x/api/ws', checkSession: async () => 'ok',
          WebSocketImpl: FakeSocket, setTimer, clearTimer, random: () => 0.5,
          isHidden: () => false, offlineGraceMs: OFFLINE_GRACE_MS,
        });
        client.start(); await tick();
        const s1 = FakeSocket.all[0];
        s1.readyState = 1;
        s1.frame({ type: 'snapshot', seq: 0, state: 'PLAYING' });
        const out = {};

        // 1) Live open socket: wake sends one resync probe; duplicate wake does not resend; snapshot clears it.
        client.wake();
        client.wake();
        out.probesSent = s1.sent.filter(f => f.type === 'resync').length;
        out.timersProbing = pendingMs();
        s1.frame({ type: 'snapshot', seq: 1, state: 'PAUSED' });
        out.timersAfterProbeOk = pendingMs();
        out.socketsAfterProbeOk = FakeSocket.all.length;

        // 2) Half-open socket: wake sends resync, no reply -> probe times out -> drops dead socket & reconnects immediately.
        client.wake();
        out.probeFired = fireByMs(PROBE_TIMEOUT_MS);
        await tick();
        out.s1Closed = s1.closedWith;
        out.socketsAfterTimeout = FakeSocket.all.length;
        out.linkDuringRecovery = store.link;
        const s2 = FakeSocket.all[1];
        s2.readyState = 1;
        s2.frame({ type: 'snapshot', seq: 0, state: 'PLAYING' });
        out.timersAfterRecovery = pendingMs();

        // 3) Socket send() throws on wake -> immediately tears down and opens replacement.
        s2.send = () => { throw new Error('broken pipe'); };
        client.wake();
        await tick();
        out.s2Closed = s2.closedWith;
        out.socketsAfterThrow = FakeSocket.all.length;

        // 4) Socket still CONNECTING (readyState = 0, no snapshot) on wake -> tears down and reconnects immediately.
        const s3 = FakeSocket.all[2];
        s3.readyState = 0;
        client.wake();
        await tick();
        out.s3Closed = s3.closedWith;
        out.socketsAfterConnectingWake = FakeSocket.all.length;
        client.stop();
        return out;""",
    )
    assert got["probesSent"] == 1
    assert got["timersProbing"] == [2500]
    assert got["timersAfterProbeOk"] == []
    assert got["socketsAfterProbeOk"] == 1
    assert got["probeFired"] is True
    assert got["s1Closed"] == 1000
    assert got["socketsAfterTimeout"] == 2
    assert got["linkDuringRecovery"] == "online"
    assert got["timersAfterRecovery"] == []
    assert got["s2Closed"] == 1000
    assert got["socketsAfterThrow"] == 3
    assert got["s3Closed"] == 1000
    assert got["socketsAfterConnectingWake"] == 4


def test_link_client_grace_suppresses_brief_drop_and_4401_signs_out_immediately(
    page: Page, server: LiveServer
) -> None:
    got = run_js(
        page,
        server,
        """
        const { OFFLINE_GRACE_MS } = await import('/static/js/ws.js');
        const store = new Store();
        const links = [];
        store.subscribe(ch => { if (ch.kind === 'link') links.push(ch.link); });
        const active = new Map();
        let nextId = 1;
        const setTimer = (fn, ms) => { const id = nextId++; active.set(id, { fn, ms }); return id; };
        const clearTimer = (id) => { active.delete(id); };
        const fireByMs = (ms) => {
          for (const [id, t] of [...active.entries()]) {
            if (t.ms === ms) { active.delete(id); t.fn(); return true; }
          }
          return false;
        };
        let signedOut = null;
        const client = new LinkClient({
          store, url: 'ws://x/api/ws', checkSession: async () => 'ok',
          onSignedOut: (c) => { signedOut = c; },
          WebSocketImpl: FakeSocket, setTimer, clearTimer, random: () => 0.5,
          isHidden: () => false, offlineGraceMs: OFFLINE_GRACE_MS,
        });
        client.start(); await tick();
        FakeSocket.all[0].frame({ type: 'snapshot', seq: 0 });
        links.length = 0;

        // Brief drop + reconnect before 1200 ms grace expires: never transitions to offline.
        FakeSocket.all[0].drop(1006);
        const sendInGrace = client.send({ type: 'play' });
        fireByMs(500); await tick();
        FakeSocket.all[1].frame({ type: 'snapshot', seq: 0 });
        const afterBriefLinks = [...links];

        // Drop followed by 4401 during grace: signs out immediately without waiting for grace.
        FakeSocket.all[1].drop(1006);
        fireByMs(500); await tick();
        FakeSocket.all[2].drop(4401);
        return {
          sendInGrace,
          afterBriefLinks,
          finalLinks: [...links],
          signedOut,
          timersLeft: active.size,
        };""",
    )
    assert got["sendInGrace"] is False
    assert got["afterBriefLinks"] == []
    assert got["finalLinks"] == ["signed-out"]
    assert got["signedOut"] == "session_expired"
    assert got["timersLeft"] == 0


def test_resume_session_times_out_stalled_fetch_and_aborts_on_wake(
    page: Page, server: LiveServer
) -> None:
    got = run_js(
        page,
        server,
        """
        const { resumeSession, Unreachable } = await import('/static/js/api.js');
        const origFetch = window.fetch;
        const signals = [];
        window.fetch = (_url, opts) => new Promise((_resolve, reject) => {
          signals.push(opts.signal);
          opts.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
        });
        let timedOut = false;
        try {
          await resumeSession(40);
        } catch (err) {
          timedOut = err instanceof Unreachable;
        }
        const firstAborted = signals[0]?.aborted === true;

        // Now verify LinkClient.wake() aborts a stalled pre-sleep checkSession and starts a fresh one.
        let calls = 0;
        window.fetch = (_url, opts) => {
          calls += 1;
          signals.push(opts.signal);
          if (calls === 1) {
            return new Promise((_resolve, reject) => {
              opts.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
            });
          }
          return Promise.resolve(new Response(JSON.stringify({ csrf_token: 'tok' }), {
            status: 200, headers: { 'Content-Type': 'application/json' },
          }));
        };
        const store = new Store();
        const client = new LinkClient({
          store, url: 'ws://x/api/ws', checkSession: resumeSession,
          WebSocketImpl: FakeSocket, isHidden: () => false,
        });
        client.start();
        await tick();
        const beforeWakeSockets = FakeSocket.all.length;
        client.wake();
        await tick();
        await tick();
        const stalledAborted = signals[1]?.aborted === true;
        const afterWakeSockets = FakeSocket.all.length;
        client.stop();
        window.fetch = origFetch;
        return { timedOut, firstAborted, beforeWakeSockets, stalledAborted, afterWakeSockets };""",
    )
    assert got == {
        "timedOut": True,
        "firstAborted": True,
        "beforeWakeSockets": 0,
        "stalledAborted": True,
        "afterWakeSockets": 1,
    }


def test_brief_reconnect_within_grace_does_not_flash_offline_or_toast(
    page: Page, server: LiveServer
) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """async () => {
        window.__link = (await import('/static/js/app.js')).link;
        window.__seen = { offlineAttr: false, bannerVisible: false, toasts: [] };
        const shell = document.getElementById('shell');
        const banner = document.getElementById('link-banner');
        const toasts = document.getElementById('toasts');
        new MutationObserver(() => {
          if (shell.dataset.link === 'offline') window.__seen.offlineAttr = true;
          if (!banner.hidden) window.__seen.bannerVisible = true;
        }).observe(shell, { attributes: true, subtree: true, attributeFilter: ['data-link', 'hidden'] });
        new MutationObserver(() => {
          for (const n of toasts.querySelectorAll('.toast')) window.__seen.toasts.push(n.textContent);
        }).observe(toasts, { childList: true });
        }"""
    )
    # Close the socket while the server is still up: reconnect finishes in ~0.5 s (< 1.2 s grace).
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    page.wait_for_function("() => !window.__link.isConnected()", timeout=3000)
    page.wait_for_function("() => window.__link.isConnected()", timeout=5000)
    server.core.emit(e.StateChanged(e.PlayerState.PAUSED))
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Play")
    seen = page.evaluate("window.__seen")
    assert seen == {"offlineAttr": False, "bannerVisible": False, "toasts": []}
    # Writes work on the replacement socket.
    server.core.sent.clear()
    page.click("#p-next")
    sent(server, c.Next)


def test_wake_visibility_and_pageshow_reconnect_immediately_without_flash(
    page: Page, server: LiveServer
) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """async () => {
        window.__link = (await import('/static/js/app.js')).link;
        window.__vis = 'visible';
        Object.defineProperty(document, 'visibilityState', {
          configurable: true, get: () => window.__vis,
        });
        window.__seen = { offlineAttr: false, bannerVisible: false, toasts: [] };
        const shell = document.getElementById('shell');
        const banner = document.getElementById('link-banner');
        const toasts = document.getElementById('toasts');
        new MutationObserver(() => {
          if (shell.dataset.link === 'offline') window.__seen.offlineAttr = true;
          if (!banner.hidden) window.__seen.bannerVisible = true;
        }).observe(shell, { attributes: true, subtree: true, attributeFilter: ['data-link', 'hidden'] });
        new MutationObserver(() => {
          for (const n of toasts.querySelectorAll('.toast')) window.__seen.toasts.push(n.textContent);
        }).observe(toasts, { childList: true });
        }"""
    )
    # Hide tab and drop socket (simulates OS killing socket while phone is locked).
    page.evaluate(
        "() => { window.__vis = 'hidden'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    page.wait_for_function("() => !window.__link.isConnected()", timeout=3000)
    # Wait past both the 0.5 s backoff and 1.2 s grace: must stay paused and never flash offline.
    page.wait_for_timeout(1500)
    assert sum(1 for s in list(server.app[SOCKETS]) if not s.closed) == 0
    assert not page.evaluate("() => window.__link.isConnected()")
    expect(page.locator("#link-banner")).to_be_hidden()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")

    # Wake via visibilitychange -> reconnects immediately with zero banner/toast flash.
    page.evaluate(
        "() => { window.__vis = 'visible'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    page.wait_for_function("() => window.__link.isConnected()", timeout=3000)
    assert sum(1 for s in list(server.app[SOCKETS]) if not s.closed) == 1

    # Also verify bfcache pageshow wakes a dropped socket immediately.
    page.evaluate(
        "() => { window.__vis = 'hidden'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    page.wait_for_function("() => !window.__link.isConnected()", timeout=3000)
    assert sum(1 for s in list(server.app[SOCKETS]) if not s.closed) == 0
    page.evaluate(
        "() => { window.__vis = 'visible'; window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })); }"
    )
    page.wait_for_function("() => window.__link.isConnected()", timeout=3000)
    assert sum(1 for s in list(server.app[SOCKETS]) if not s.closed) == 1
    assert page.evaluate("window.__seen") == {
        "offlineAttr": False,
        "bannerVisible": False,
        "toasts": [],
    }


def test_write_during_silent_reconnect_sends_nothing(page: Page, server: LiveServer) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """async () => {
        window.__link = (await import('/static/js/app.js')).link;
        window.__vis = 'hidden';
        Object.defineProperty(document, 'visibilityState', {
          configurable: true, get: () => window.__vis,
        });
        document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    page.wait_for_function("() => !window.__link.isConnected()", timeout=3000)
    server.core.sent.clear()
    # Even while #shell still shows data-link="online" (silent recovery), writes must not send or queue.
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    page.click("#p-next")
    nothing_sent(server)
    page.evaluate(
        "() => { window.__vis = 'visible'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    page.wait_for_function("() => window.__link.isConnected()", timeout=3000)
    nothing_sent(server)  # nothing was queued while disconnected
    page.click("#p-next")
    sent(server, c.Next)


def test_4401_during_grace_signs_out_immediately(page: Page, server: LiveServer) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """() => {
        window.__bannerShown = false;
        const banner = document.getElementById('link-banner');
        new MutationObserver(() => {
          if (!banner.hidden) window.__bannerShown = true;
        }).observe(banner, { attributes: true, attributeFilter: ['hidden'] });
        }"""
    )
    # Drop socket to enter the 1.2 s grace window, then revoke session before the first retry (~0.5 s).
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    server.call(server.auth.end_all())
    expect(page.locator("#login")).to_be_visible(timeout=5000)
    expect(page.locator("#login-notice")).to_be_visible()
    assert page.evaluate("window.__bannerShown") is False


def test_link_client_rapid_hide_show_flaps_and_body_timeout(page: Page, server: LiveServer) -> None:
    got = run_js(
        page,
        server,
        """
        const { OFFLINE_GRACE_MS, PROBE_TIMEOUT_MS } = await import('/static/js/ws.js');
        const { resumeSession, Unreachable } = await import('/static/js/api.js');
        const store = new Store();
        const active = new Map();
        let nextId = 1;
        const setTimer = (fn, ms) => { const id = nextId++; active.set(id, { fn, ms }); return id; };
        const clearTimer = (id) => { active.delete(id); };
        const pendingMs = () => [...active.values()].map(t => t.ms);
        const out = {};

        // 1) Starting while hidden waits paused in CONNECTING; wake connects and fails straight to OFFLINE (no grace).
        let hidden = true;
        let sessionCalls = 0;
        let pendingChecks = [];
        const client = new LinkClient({
          store, url: 'ws://x/api/ws',
          checkSession: (sig) => {
            sessionCalls += 1;
            return new Promise((resolve, reject) => {
              pendingChecks.push({ resolve, reject, sig });
              sig?.addEventListener('abort', () => reject(new Error('aborted')));
            });
          },
          WebSocketImpl: FakeSocket, setTimer, clearTimer, random: () => 0.5,
          isHidden: () => hidden, offlineGraceMs: OFFLINE_GRACE_MS,
        });
        client.start();
        out.linkStartHidden = store.link;
        out.checksStartHidden = sessionCalls;

        // Wake while initial CONNECTING: failure transitions immediately to OFFLINE without grace.
        hidden = false;
        client.wake();
        out.linkConnectingWake = store.link;
        pendingChecks.shift().reject(new Error('down'));
        await tick();
        out.linkAfterInitialFail = store.link;

        // 2) Rapid hide/show flaps during in-flight checkSession(): stale promises ignored, single socket.
        for (let i = 0; i < 4; i++) {
          hidden = true; client.pause();
          hidden = false; client.wake();
        }
        const staleChecks = pendingChecks.slice(0, -1);
        const latestCheck = pendingChecks.at(-1);
        out.staleAborted = staleChecks.every(c => c.sig?.aborted === true);
        // Resolve a stale check late (if it hadn't rejected) and resolve latest.
        latestCheck.resolve('ok');
        await tick();
        out.socketsAfterCheckFlaps = FakeSocket.all.length;
        const hs1 = FakeSocket.all[0];
        hs1.readyState = 0; // handshaking, no snapshot yet

        // 3) Rapid hide/show flaps during WS handshake: old handshaking sockets closed, stale events ignored.
        hidden = true; client.pause();
        hidden = false; client.wake();
        pendingChecks.at(-1).resolve('ok');
        await tick();
        const hs2 = FakeSocket.all[1];
        hs2.readyState = 0;
        out.hs1Closed = hs1.closedWith;
        // Stale close/frame on hs1 must not interfere with hs2.
        hs1.drop(1006);
        hs1.frame({ type: 'snapshot', seq: 0, state: 'ERROR' });
        hs2.readyState = 1;
        hs2.frame({ type: 'snapshot', seq: 0, state: 'PLAYING' });
        out.stateAfterHandshakeFlap = store.snapshot.state;
        out.timersAfterHandshake = pendingMs();

        // 4) Rapid hide/show flaps during active liveness probe: old probe timer cancelled, fresh probe settles.
        client.wake();
        out.probeTimers1 = pendingMs();
        hidden = true; client.pause();
        out.probeTimersPaused = pendingMs();
        hidden = false; client.wake();
        hidden = true; client.pause();
        hidden = false; client.wake();
        out.probeTimersAfterFlaps = pendingMs();
        hs2.frame({ type: 'snapshot', seq: 1, state: 'PAUSED' });
        out.timersAfterProbeSettled = pendingMs();
        out.socketsFinal = FakeSocket.all.length;
        out.stateFinal = store.snapshot.state;
        client.stop();
        out.timersAfterStop = pendingMs();

        // 5) response.json() hang inside resumeSession() times out and rejects with Unreachable.
        const origFetch = window.fetch;
        window.fetch = (_url, opts) => Promise.resolve({
          status: 200,
          json: () => new Promise((_res, rej) => {
            opts.signal?.addEventListener('abort', () => rej(new DOMException('Aborted', 'AbortError')));
          }),
        });
        let bodyTimedOut = false;
        try {
          await resumeSession(40);
        } catch (err) {
          bodyTimedOut = err instanceof Unreachable;
        }
        window.fetch = origFetch;
        out.bodyTimedOut = bodyTimedOut;
        return out;""",
    )
    assert got["linkStartHidden"] == "connecting"
    assert got["checksStartHidden"] == 0
    assert got["linkConnectingWake"] == "connecting"
    assert got["linkAfterInitialFail"] == "offline"
    assert got["staleAborted"] is True
    assert got["socketsAfterCheckFlaps"] == 1
    assert got["hs1Closed"] == 1000
    assert got["stateAfterHandshakeFlap"] == "PLAYING"
    assert got["timersAfterHandshake"] == []
    assert got["probeTimers1"] == [2500]
    assert got["probeTimersPaused"] == []
    assert got["probeTimersAfterFlaps"] == [2500]
    assert got["timersAfterProbeSettled"] == []
    assert got["socketsFinal"] == 2
    assert got["stateFinal"] == "PAUSED"
    assert got["timersAfterStop"] == []
    assert got["bodyTimedOut"] is True


def test_half_open_socket_recovery_and_bfcache_resync_in_browser(
    page: Page, server: LiveServer
) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """async () => {
        window.__link = (await import('/static/js/app.js')).link;
        window.__seen = { offlineAttr: false, bannerVisible: false, toasts: [] };
        const shell = document.getElementById('shell');
        const banner = document.getElementById('link-banner');
        const toasts = document.getElementById('toasts');
        new MutationObserver(() => {
          if (shell.dataset.link === 'offline') window.__seen.offlineAttr = true;
          if (!banner.hidden) window.__seen.bannerVisible = true;
        }).observe(shell, { attributes: true, subtree: true, attributeFilter: ['data-link', 'hidden'] });
        new MutationObserver(() => {
          for (const n of toasts.querySelectorAll('.toast')) window.__seen.toasts.push(n.textContent);
        }).observe(toasts, { childList: true });
        }"""
    )
    # 1) Healthy open socket + bfcache pageshow: resync probe refreshes stale state without new socket or flash.
    first_sock = next(s for s in list(server.app[SOCKETS]) if not s.closed)
    server.core.state = playing(state=e.PlayerState.PAUSED)  # mutated without emitting an event
    page.evaluate(
        "() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))"
    )
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Play", timeout=3000)
    assert [s for s in list(server.app[SOCKETS]) if not s.closed] == [first_sock]

    # 2) Half-open socket (blackholed resync): probe times out (~2.5 s), drops dead socket and reconnects.
    page.evaluate(
        """() => {
        window.__origSend = WebSocket.prototype.send;
        window.__dropResync = true;
        WebSocket.prototype.send = function(data) {
          if (window.__dropResync && typeof data === 'string' && data.includes('"resync"')) {
            window.__dropResync = false;
            return; // blackhole one resync to simulate a half-open TCP socket
          }
          return window.__origSend.call(this, data);
        };
        }"""
    )
    server.core.state = playing(state=e.PlayerState.PLAYING)  # silent change
    page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Pause", timeout=6000)
    live = [s for s in list(server.app[SOCKETS]) if not s.closed]
    assert len(live) == 1 and live[0] is not first_sock
    second_sock = live[0]

    # 3) Broken transport (send throws synchronously on resync): immediate teardown and reconnect.
    page.evaluate(
        """() => {
        window.__throwResync = true;
        WebSocket.prototype.send = function(data) {
          if (window.__throwResync && typeof data === 'string' && data.includes('"resync"')) {
            window.__throwResync = false;
            throw new Error('broken pipe');
          }
          return window.__origSend.call(this, data);
        };
        }"""
    )
    server.core.state = playing(state=e.PlayerState.PAUSED)  # silent change
    page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Play", timeout=4000)
    live = [s for s in list(server.app[SOCKETS]) if not s.closed]
    assert len(live) == 1 and live[0] is not second_sock
    assert page.evaluate("window.__seen") == {
        "offlineAttr": False,
        "bannerVisible": False,
        "toasts": [],
    }


def test_real_outage_after_wake_shows_offline_retry_now_and_back_online(
    page: Page, server: LiveServer
) -> None:
    page.clock.install()
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """async () => {
        window.__link = (await import('/static/js/app.js')).link;
        window.__vis = 'hidden';
        Object.defineProperty(document, 'visibilityState', {
          configurable: true, get: () => window.__vis,
        });
        document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    page.wait_for_function("() => !window.__link.isConnected()", timeout=3000)

    # Wake while server is down: still silent inside 1.2 s grace.
    page.evaluate(
        "() => { window.__vis = 'visible'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    page.clock.run_for(600)
    expect(page.locator("#link-banner")).to_be_hidden()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")

    # Past 1.2 s grace: offline banner, 0.6 dimming, aria-disabled writes.
    page.clock.run_for(800)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    expect(page.locator("#link-banner")).to_be_visible()
    expect(page.locator("#p-play")).to_have_attribute("aria-disabled", "true")
    assert page.evaluate(
        "Number(getComputedStyle(document.querySelector('.app-main')).opacity)"
    ) == (pytest.approx(0.6))
    expect(page.locator("#retry-now")).to_be_hidden()

    # After 10 s offline: Retry now appears; restoring server recovers with "Back online" toast.
    page.clock.run_for(10_500)
    expect(page.locator("#retry-now")).to_be_visible()
    server.core.refuse = False
    page.locator("#retry-now").dispatch_event("click")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online", timeout=5000)
    expect(page.locator("#link-banner")).to_be_hidden()
    expect(page.locator(".toast")).to_have_text("Back online")


def test_visible_outage_hide_pauses_retries_and_wake_recovers_with_toast(
    page: Page, server: LiveServer
) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """() => {
        window.__vis = 'visible';
        Object.defineProperty(document, 'visibilityState', {
          configurable: true, get: () => window.__vis,
        });
        }"""
    )
    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline", timeout=5000)
    expect(page.locator("#link-banner")).to_be_visible()

    # Hide while visibly offline: stays offline, stops retrying /api/session while hidden.
    page.evaluate(
        "() => { window.__vis = 'hidden'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    page.wait_for_timeout(150)  # let any already-dispatched in-flight request finish
    session_reqs: list[str] = []
    page.on("request", lambda r: session_reqs.append(r.url) if "/api/session" in r.url else None)
    page.wait_for_timeout(1500)
    assert session_reqs == []
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    expect(page.locator("#link-banner")).to_be_visible()

    # Server comes back and tab wakes: reconnects immediately and shows "Back online".
    server.core.refuse = False
    page.evaluate(
        "() => { window.__vis = 'visible'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    expect(page.locator("#shell")).to_have_attribute("data-link", "online", timeout=3000)
    expect(page.locator("#link-banner")).to_be_hidden()
    expect(page.locator(".toast")).to_have_text("Back online")


def test_writes_during_silent_reconnect_revert_and_send_nothing_across_controls(
    page: Page, server: LiveServer
) -> None:
    server.core.state = playing(power=e.PowerState(can_shutdown=True))
    sign_in(page, server)
    page.evaluate(
        """async () => {
        window.__link = (await import('/static/js/app.js')).link;
        window.__vis = 'hidden';
        Object.defineProperty(document, 'visibilityState', {
          configurable: true, get: () => window.__vis,
        });
        document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    page.wait_for_function("() => !window.__link.isConnected()", timeout=3000)
    server.core.sent.clear()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")

    # Play/Pause must not send and must NOT optimistically flip to Play.
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Pause")
    page.click("#p-play")
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Pause")

    # Seek must not send and must snap back to 261 after its 250 ms key debounce.
    seek = page.locator("#seek")
    expect(seek).to_have_attribute("aria-valuenow", "261")
    seek.focus()
    page.keyboard.press("ArrowRight")
    page.wait_for_timeout(350)
    expect(seek).to_have_attribute("aria-valuenow", "261")

    # Stop, Prev, Next, Mute, Volume send nothing.
    page.click("#p-prev")
    page.click("#p-next")
    page.click("#p-mute")
    page.locator("#volume").focus()
    page.keyboard.press("ArrowUp")
    page.click("#p-expand")
    page.click("#p-stop")
    page.click("#p-expand")

    # Power switch reverts cleanly when send() returns false.
    page.click("#power-btn")
    power_sw = page.locator("#power-after-switch")
    expect(power_sw).not_to_be_checked()
    power_sw.click(force=True)
    expect(power_sw).not_to_be_checked()
    page.keyboard.press("Escape")

    # Settings switch reverts cleanly when send() returns false.
    page.click("#more-btn")
    page.click("[data-go='#/settings']")
    resume_sw = page.locator("#set-resume_on_play")
    was_checked = resume_sw.is_checked()
    resume_sw.click(force=True)
    assert resume_sw.is_checked() is was_checked
    nothing_sent(server)

    # On wake, nothing queued is flushed; subsequent live commands work.
    page.evaluate(
        "() => { window.__vis = 'visible'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    page.wait_for_function("() => window.__link.isConnected()", timeout=3000)
    nothing_sent(server)
    page.click("#p-play")
    sent(server, c.Pause)


def test_4401_while_hidden_signs_out_immediately_with_expired_notice(
    page: Page, server: LiveServer
) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.evaluate(
        """() => {
        window.__vis = 'hidden';
        Object.defineProperty(document, 'visibilityState', {
          configurable: true, get: () => window.__vis,
        });
        window.__bannerShown = false;
        const banner = document.getElementById('link-banner');
        new MutationObserver(() => {
          if (!banner.hidden) window.__bannerShown = true;
        }).observe(banner, { attributes: true, attributeFilter: ['hidden'] });
        document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    # Revoke session while hidden: server sends real WS close 4401 immediately.
    server.call(server.auth.end_all())
    expect(page.locator("#login")).to_be_visible(timeout=5000)
    expect(page.locator("#login-notice")).to_be_visible()
    expect(page.locator("#login-notice")).to_have_text("You were signed out. Enter the PIN again.")
    assert page.evaluate("window.__bannerShown") is False

    # Waking after 4401 must not reconnect or loop.
    reqs: list[str] = []
    page.on("request", lambda r: reqs.append(r.url) if "/api/" in r.url else None)
    page.evaluate(
        "() => { window.__vis = 'visible'; document.dispatchEvent(new Event('visibilitychange')); }"
    )
    page.wait_for_timeout(800)
    assert reqs == []
    expect(page.locator("#login")).to_be_visible()


# ---- PWA (M7.11.3) -------------------------------------------------------------------------------


def test_manifest_parses_and_no_service_worker(page: Page, server: LiveServer) -> None:
    sign_in(page, server)
    cdp = page.context.new_cdp_session(page)
    manifest = cdp.send("Page.getAppManifest")
    assert manifest["url"].endswith("/static/manifest.webmanifest")
    assert manifest["errors"] == []
    errors = cdp.send("Page.getInstallabilityErrors")["installabilityErrors"]
    assert errors == [], errors  # 127.0.0.1 is a secure context; see the handoff for LAN http
    assert page.evaluate("navigator.serviceWorker.getRegistrations().then(r => r.length)") == 0


# ---- Tester additions (M7.11) -------------------------------------------------------------------


def test_pin_input_rejects_non_digits_and_overlong(page: Page, server: LiveServer) -> None:
    page.goto(server.url)
    pin = page.locator("#pin")
    sign = page.locator("#sign-in")
    pin.fill("abcd")
    expect(sign).to_be_disabled()  # pattern is digits only
    pin.fill(
        "1234567890123456"
    )  # maxlength is for typing; a programmatic value must still be refused
    pin.press("Enter")
    expect(page.locator("#shell")).to_be_hidden()
    assert page.evaluate("location.hash") == "#/login"
    pin.fill("12 34")
    expect(sign).to_be_disabled()


def test_double_submit_sends_one_login(page: Page, server: LiveServer) -> None:
    posts: list[str] = []
    page.on(
        "request",
        lambda r: posts.append(r.url) if r.method == "POST" and "/api/login" in r.url else None,
    )
    page.goto(server.url)
    page.fill("#pin", PIN)
    page.evaluate(
        "() => { const b = document.getElementById('sign-in'); b.click(); b.click();"
        " const p = document.getElementById('pin');"
        " p.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter'})); }"
    )
    expect(page.locator("#shell")).to_be_visible()
    assert len(posts) == 1


def test_pin_and_csrf_never_in_web_storage(page: Page, server: LiveServer) -> None:
    sign_in(page, server)
    dump = page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}])")
    assert PIN not in dump and "csrf" not in dump.lower()


def test_theme_works_with_blocked_storage(browser: Browser, server: LiveServer) -> None:
    ctx = browser.new_context()
    ctx.add_init_script(
        "Object.defineProperty(window, 'localStorage', {get() { throw new Error('blocked'); }})"
    )
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(server.url)
    expect(pg.locator("#login")).to_be_visible()
    assert pg.evaluate("document.documentElement.dataset.theme") is None
    ctx.close()
    assert not [e for e in errors if "theme" in e.lower()]


def test_no_service_worker_registered_in_browser(page: Page, server: LiveServer) -> None:
    sign_in(page, server)
    assert page.evaluate("navigator.serviceWorker.getRegistrations().then(r => r.length)") == 0


def test_listener_restart_recovers_to_login(page: Page, server: LiveServer) -> None:
    # the signing key of a new listener differs: the old cookie is dead, the page must not loop
    sign_in(page, server)
    port = int(server.url.rsplit(":", 1)[1].strip("/"))
    server.call(server.runner.cleanup())
    expect(page.locator("#link-banner")).to_be_visible()
    server.auth = server.call(server._make_auth())
    server.app = create_app(server.auth, server.core)
    server.runner = web.AppRunner(server.app, shutdown_timeout=1)
    server.call(server.runner.setup())
    server.call(web.TCPSite(server.runner, LOCAL, port).start())
    expect(page.locator("#login")).to_be_visible(timeout=20000)
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")


# ==== merged from test_web_m717_a11y.py ==============================
# M7.17.2 / M7.17.3: viewport screenshots, and own axe-style accessibility checks (``-m web``).
#
# No axe-core (no network, no vendored code): the rules are small checks run through the page.
# Screenshots (360x740, 768x1024, 1280x800; light and dark) go to ``tests/web/screens/m717/``
# (git-ignored) for the designer. Checks: accessible names, id and ARIA reference integrity, roles,
# no positive tabindex, landmarks, a keyboard-only path with a visible focus indicator on every
# stop and no trap, and measured text contrast (WCAG 2.x AA) on the rendered pixels' colours.

SCREENS = Path(__file__).parent / "web" / "screens" / "m717"
VIEWPORTS = {"360": (360, 740), "768": (768, 1024), "1280": (1280, 800)}
SCHEMES = ("light", "dark")
GRID = [(v, s) for v in VIEWPORTS for s in SCHEMES]


def new_page(browser: Browser, vp: str, scheme: str) -> Iterator[Page]:
    w, h = VIEWPORTS[vp]
    ctx = browser.new_context(viewport={"width": w, "height": h}, color_scheme=scheme)  # type: ignore[arg-type]
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    yield pg
    ctx.close()
    assert not errors


@pytest.fixture(params=GRID, ids=[f"{v}-{s}" for v, s in GRID])
def shot(request: Any, browser: Browser) -> Iterator[tuple[Page, str, str]]:
    vp, scheme = request.param
    yield from ((p, vp, scheme) for p in new_page(browser, vp, scheme))


def sign_in_online(page: Page, server: LiveServer, route: str = "") -> None:
    page.goto(server.url + route)
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")


def no_overflow(page: Page) -> None:
    over = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert over <= 0, f"horizontal overflow {over}px"


# ---- M7.17.2 screenshots ------------------------------------------------------------------------


def test_screenshots(shot: tuple[Page, str, str], server: LiveServer) -> None:
    page, vp, scheme = shot
    SCREENS.mkdir(parents=True, exist_ok=True)

    def take(name: str) -> None:
        no_overflow(page)
        path = SCREENS / f"{name}-{vp}-{scheme}.png"
        page.screenshot(path=str(path))
        assert path.stat().st_size > 2000

    page.goto(server.url)
    expect(page.locator("#login")).to_be_visible()
    take("login")
    server.core.state = tracks_snap(
        playlists=library().playlists, queue=library().queue, devices=library().devices
    )
    sign_in_online(page, server)
    take("playlist")
    page.goto(server.url + "#/queue")
    take("queue")
    page.goto(server.url + "#/library")
    take("library")
    page.goto(server.url + "#/settings")
    take("settings")
    page.goto(server.url + "#/")
    if vp == "1280":
        page.goto(server.url + "#/devices")
        take("devices")
    else:
        page.click("#device-card")
        expect(page.locator("#device-sheet")).to_be_visible()
        take("devices")
        page.keyboard.press("Escape")
    page.click("#more-btn")
    take("menu")
    page.keyboard.press("Escape")
    if vp == "360":
        page.click("#player-handle")
        take("player-expanded")
    page.click("#p-subtitles")
    expect(page.locator("#tracks-sheet")).to_be_visible()
    take("tracks")


# ---- M7.17.3 accessibility ----------------------------------------------------------------------

RULES_JS = """() => {
  const out = [];
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const all = [...document.querySelectorAll('body *')].filter((el) => !el.closest('[hidden]'));
  const label = (el) => {
    const a = el.getAttribute('aria-label'); if (a && a.trim()) return a;
    const by = el.getAttribute('aria-labelledby');
    if (by) { const t = by.split(/\\s+/).map((i) => document.getElementById(i)?.textContent ?? '').join(' ').trim(); if (t) return t; }
    if (el.labels && el.labels.length) { const t = [...el.labels].map((l) => l.textContent).join(' ').trim(); if (t) return t; }
    const t = [...el.childNodes].length ? el.textContent.trim() : ''; if (t) return t;
    const sr = el.querySelector('.sr-only'); if (sr && sr.textContent.trim()) return sr.textContent;
    return (el.getAttribute('title') || '').trim();
  };
  const NAMED = 'button, a[href], input:not([type=hidden]), select, textarea, [role=slider], [role=switch], [role=radio], [role=tab], [role=menuitem], [role=menuitemradio], [role=menuitemcheckbox], [role=checkbox], [role=button], summary';
  for (const el of document.querySelectorAll(NAMED)) {
    if (el.closest('[hidden]') || !vis(el)) continue;
    if (!label(el)) out.push('no accessible name: ' + el.outerHTML.slice(0, 120));
  }
  const ids = new Map();
  for (const el of document.querySelectorAll('[id]')) ids.set(el.id, (ids.get(el.id) ?? 0) + 1);
  for (const [id, n] of ids) if (n > 1) out.push('duplicate id ' + id);
  for (const attr of ['aria-controls', 'aria-labelledby', 'aria-describedby']) {
    for (const el of document.querySelectorAll('[' + attr + ']')) {
      if (el.closest('[hidden]')) continue;
      for (const id of el.getAttribute(attr).split(/\\s+/))
        if (id && !document.getElementById(id)) out.push(attr + ' -> missing #' + id + ' on ' + (el.id || el.tagName));
    }
  }
  const ROLES = new Set(['button','checkbox','dialog','alertdialog','group','img','link','list','listitem','menu','menuitem','menuitemradio','menuitemcheckbox','navigation','progressbar','radio','radiogroup','region','row','search','separator','slider','status','alert','switch','tab','tablist','tabpanel','tooltip','banner','main','complementary','presentation','none','table','cell','columnheader','rowheader','grid','gridcell','listbox','option','heading','form','article','toolbar']);
  for (const el of document.querySelectorAll('[role]'))
    for (const r of el.getAttribute('role').split(/\\s+/)) if (!ROLES.has(r)) out.push('unknown role ' + r);
  for (const el of document.querySelectorAll('[tabindex]'))
    if (Number(el.getAttribute('tabindex')) > 0) out.push('positive tabindex ' + el.outerHTML.slice(0, 80));
  for (const el of document.querySelectorAll('img')) if (!el.hasAttribute('alt')) out.push('img without alt');
  for (const el of document.querySelectorAll('svg[role=img]')) if (!label(el)) out.push('svg img without name');
  for (const el of document.querySelectorAll('[role=slider]')) {
    for (const a of ['aria-valuemin', 'aria-valuemax', 'aria-valuenow'])
      if (!el.hasAttribute(a)) out.push('slider ' + el.id + ' lacks ' + a);
  }
  for (const el of document.querySelectorAll('dialog')) if (!label(el) && !el.getAttribute('aria-labelledby')) out.push('dialog without name ' + el.id);
  for (const el of document.querySelectorAll('[aria-hidden=true]'))
    if (el.matches('button, a[href], input, select, textarea, [tabindex]') && el.getAttribute('tabindex') !== '-1' && !el.closest('[hidden]') && !el.disabled) out.push('focusable under aria-hidden ' + (el.id || el.tagName));
  if (document.documentElement.lang !== 'en') out.push('html lang missing');
  if (!document.querySelector('main')) out.push('no main landmark');
  const rep = [...document.querySelectorAll('input:not([type=hidden]), select, textarea')].filter((el) => !el.closest('[hidden]') && vis(el));
  for (const el of rep) if (!label(el)) out.push('control without label ' + (el.id || el.outerHTML.slice(0, 60)));
  return out;
}"""


def rules(page: Page) -> list[str]:
    result: list[str] = page.evaluate(RULES_JS)
    return result


def open_everything(page: Page, server: LiveServer, route: str) -> None:
    server.core.state = tracks_snap(
        playlists=library().playlists, queue=library().queue, devices=library().devices
    )
    sign_in_online(page, server, route)


A11Y_GRID = [("360", "light"), ("360", "dark"), ("1280", "light"), ("1280", "dark")]


@pytest.fixture(params=A11Y_GRID, ids=[f"{v}-{s}" for v, s in A11Y_GRID])
def ap(request: Any, browser: Browser) -> Iterator[tuple[Page, str, str]]:
    vp, scheme = request.param
    yield from ((p, vp, scheme) for p in new_page(browser, vp, scheme))


ROUTES = ["#/", "#/queue", "#/library", "#/settings"]


def test_axe_style_rules_on_every_view(ap: tuple[Page, str, str], server: LiveServer) -> None:
    page, _, _ = ap
    page.goto(server.url)
    expect(page.locator("#login")).to_be_visible()
    login = rules(page)
    assert login == [], login
    open_everything(page, server, "")
    for route in ROUTES:
        page.goto(server.url + route)
        found = rules(page)
        assert found == [], (route, found)
    if page.evaluate("innerWidth") < 640:
        page.click("#player-handle")  # Peek -> Half: the track buttons show
    for opener, sheet in (("#p-subtitles", "#tracks-sheet"), ("#p-audio", "#tracks-sheet")):
        page.click(opener)
        expect(page.locator(sheet)).to_be_visible()
        found = rules(page)
        assert found == [], (opener, found)
        page.keyboard.press("Escape")
    page.keyboard.press("Escape")  # leave a modal expanded player, if any
    page.click("#more-btn")
    found = rules(page)
    assert found == [], ("menu", found)
    page.keyboard.press("Escape")
    page.click("#device-card")
    found = rules(page)
    assert found == [], ("devices", found)


TAB_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const r = el.getBoundingClientRect(), s = getComputedStyle(el);
  const a = getComputedStyle(el, '::after');
  const ring = (st) => st.outlineStyle !== 'none' && parseFloat(st.outlineWidth) > 0;
  const shadow = s.boxShadow !== 'none' && /rgb/.test(s.boxShadow);
  return { id: el.id, tag: el.tagName, role: el.getAttribute('role'),
           name: el.getAttribute('aria-label') || el.textContent.trim().slice(0, 30),
           top: Math.round(r.top), left: Math.round(r.left), w: r.width, h: r.height,
           visible: r.width > 0 && r.height > 0,
           ring: ring(s) || ring(a) || shadow || el.matches('.slider:focus-visible, .slider') && ring(s) };
}"""


def tab_stops(page: Page, limit: int = 120) -> list[dict[str, Any]]:
    page.evaluate("document.activeElement && document.activeElement.blur()")
    stops: list[dict[str, Any]] = []
    for _ in range(limit):
        page.keyboard.press("Tab")
        info = page.evaluate(TAB_JS)
        if info is None:  # focus left the document (browser chrome): the path ended, no trap
            break
        key = (info["id"], info["name"], info["top"], info["left"])
        if stops and key == (
            stops[0]["id"],
            stops[0]["name"],
            stops[0]["top"],
            stops[0]["left"],
        ):
            break  # wrapped
        stops.append(info)
    return stops


def test_keyboard_path_has_visible_focus_and_no_trap(
    ap: tuple[Page, str, str], server: LiveServer
) -> None:
    page, vp, _ = ap
    open_everything(page, server, "")
    stops = tab_stops(page)
    assert len(stops) >= 10, stops
    assert stops[0]["id"] == "" and "Skip" in stops[0]["name"], stops[0]  # skip link first
    ids = [s["id"] for s in stops]
    for want in ("more-btn", "device-card", "p-play", "seek", "volume"):
        assert want in ids, (want, ids)
    assert ("player-handle" in ids) == (vp == "360"), ids
    bad = [s for s in stops if not s["visible"] or not s["ring"]]
    assert bad == [], bad
    assert len(stops) < 120  # reached the end or wrapped: not trapped


def test_tab_order_follows_reading_order(ap: tuple[Page, str, str], server: LiveServer) -> None:
    page, _, _ = ap
    open_everything(page, server, "")
    ids = [s["id"] for s in tab_stops(page)]
    # header before device card before tabs before the player controls
    assert ids.index("more-btn") < ids.index("device-card") < ids.index("p-play")
    assert ids.index("seek") < ids.index("p-play")


def test_sheets_trap_focus_and_return_it(ap: tuple[Page, str, str], server: LiveServer) -> None:
    page, vp, _ = ap
    open_everything(page, server, "")
    page.click("#device-card")
    sheet = page.locator("#device-sheet")
    if vp == "1280":
        page.keyboard.press("Escape")
        return  # lg: the devices view, not a sheet
    expect(sheet).to_be_visible()
    for _ in range(30):
        page.keyboard.press("Tab")
        # a native modal dialog hands Tab to the browser chrome (body), never to the page behind
        assert page.evaluate(
            "document.activeElement === document.body || !!document.activeElement.closest('dialog')"
        ), "focus left the sheet"
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(page.locator("#device-card")).to_be_focused()


CONTRAST_JS = """() => {
  const cv = document.createElement('canvas'); cv.width = cv.height = 1;
  const cx = cv.getContext('2d', { willReadFrequently: true });
  const rgba = (c) => { cx.clearRect(0, 0, 1, 1); cx.fillStyle = '#000'; cx.fillStyle = c; cx.fillRect(0, 0, 1, 1);
    const d = cx.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2], d[3] / 255]; };
  const over = (f, b) => [0, 1, 2].map((i) => f[i] * f[3] + b[i] * (1 - f[3])).concat([1]);
  const lum = (c) => { const [r, g, b] = c.slice(0, 3).map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const ratio = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
  const bgOf = (el) => { const chain = []; for (let n = el; n; n = n.parentElement) chain.push(n);
    let bg = rgba(getComputedStyle(document.documentElement).backgroundColor); if (bg[3] < 1) bg = [255, 255, 255, 1];
    for (const n of chain.reverse()) { const c = rgba(getComputedStyle(n).backgroundColor); if (c[3] > 0) bg = over(c, bg); }
    return bg; };
  const opacityOf = (el) => { let o = 1; for (let n = el; n; n = n.parentElement) o *= parseFloat(getComputedStyle(n).opacity); return o; };
  const out = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('[hidden], .sr-only, svg')) continue;
    const own = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    if (!own) continue;
    const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    if (r.width < 1 || r.height < 1 || s.visibility === 'hidden') continue;
    if (el.closest('[aria-disabled=true], :disabled')) continue;
    const bg = bgOf(el);
    let fg = rgba(s.color); const o = opacityOf(el);
    fg = over([fg[0], fg[1], fg[2], fg[3] * o], bg);
    const size = parseFloat(s.fontSize), bold = parseInt(s.fontWeight, 10) >= 700;
    const large = size >= 24 || (size >= 18.66 && bold);
    const need = large ? 3 : 4.5;
    const cr = ratio(fg, bg);
    const key = el.className + '|' + cr.toFixed(2);
    if (cr < need && !seen.has(key)) { seen.add(key);
      out.push({ ratio: Math.round(cr * 100) / 100, need, text: el.textContent.trim().slice(0, 30), cls: el.className.toString().slice(0, 40), id: el.id }); }
  }
  return out;
}"""


@pytest.mark.parametrize("route", ROUTES)
def test_text_contrast_on_every_view(
    ap: tuple[Page, str, str], server: LiveServer, route: str
) -> None:
    page, _, _ = ap
    open_everything(page, server, route)
    low: list[dict[str, Any]] = page.evaluate(CONTRAST_JS)
    assert low == [], low


def test_text_contrast_on_login(ap: tuple[Page, str, str], server: LiveServer) -> None:
    page, _, _ = ap
    page.goto(server.url)
    expect(page.locator("#login")).to_be_visible()
    low: list[dict[str, Any]] = page.evaluate(CONTRAST_JS)
    assert low == [], low


def test_focus_ring_contrast_against_the_surface(
    ap: tuple[Page, str, str], server: LiveServer
) -> None:
    page, _, _ = ap
    open_everything(page, server, "")
    got: float = page.evaluate(
        """() => { const rgb = (v) => { const p = document.createElement('i'); p.style.color = v;
          document.body.append(p); const m = getComputedStyle(p).color.match(/[\\d.]+/g).map(Number); p.remove(); return m; };
        const lum = (c) => { const [r,g,b] = c.slice(0,3).map((v) => { v/=255; return v<=0.03928?v/12.92:((v+0.055)/1.055)**2.4; });
          return 0.2126*r+0.7152*g+0.0722*b; };
        const a = lum(rgb('var(--focus)')), b = lum(rgb('var(--bg)'));
        return (Math.max(a,b)+0.05)/(Math.min(a,b)+0.05); }"""
    )
    assert got >= 3.0, got


def test_the_checkers_catch_what_they_claim_to(page_light: Page, server: LiveServer) -> None:
    """Mutation check: a washed-out text colour and a nameless button must be reported."""
    page = page_light
    open_everything(page, server, "")
    assert page.evaluate(CONTRAST_JS) == []
    page.evaluate("document.querySelector('#player-title').style.color = '#b0b8c0'")
    low = page.evaluate(CONTRAST_JS)
    assert any(x["id"] == "player-title" for x in low), low
    assert rules(page) == []
    page.evaluate("document.querySelector('#more-btn').removeAttribute('aria-label')")
    assert any("no accessible name" in x for x in rules(page))


@pytest.fixture
def page_light(browser: Browser) -> Iterator[Page]:
    yield from new_page(browser, "360", "light")


# ==== merged from test_web_m717_e2e.py ==============================
# M7.17.1: end-to-end journeys in a real browser (``-m web``).
#
# One test per journey of the original request, each driven only through the page (clicks and keys)
# against the live listener of the M7.11 tests; what the browser asked for is read from the fake
# core's recorded commands. Login, play/pause/seek/stop, load from the library, playlist reorder,
# subtitle change, settings, and reconnect after a listener restart (same key: no new login) and
# after a restart with a new key (back to login, same route).


def port_of(server: LiveServer) -> int:
    return int(server.url.rsplit(":", 1)[1].strip("/"))


def test_login_then_the_shell_shows_the_snapshot(page: Page, server: LiveServer) -> None:
    server.core.state = playing()
    page.goto(server.url)
    expect(page.locator("#login")).to_be_visible()
    page.fill("#pin", "0000")
    page.click("#sign-in")
    expect(page.locator("#login-error")).not_to_be_empty()
    page.fill("#pin", PIN)
    page.keyboard.press("Enter")  # keyboard submit
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    expect(page.locator("#player-title")).to_have_text("Tears of Steel")
    expect(page.locator("#device-card")).to_contain_text("Living Room TV")


def test_play_pause_seek_stop(page: Page, server: LiveServer) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.click("#player-handle")  # leave Peek: all controls reachable
    page.click("#p-play")
    sent(server, c.Pause)
    server.core.emit(e.StateChanged(e.PlayerState.PAUSED))
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Play")
    page.click("#p-play")
    sent(server, c.Play)
    server.core.emit(e.StateChanged(e.PlayerState.PLAYING))
    server.core.sent.clear()
    page.locator("#seek").focus()
    page.keyboard.press("ArrowRight")
    (seek,) = sent(server, c.Seek)
    assert seek.position == pytest.approx(271.0, abs=1.0)  # 4:21 + 10 s
    server.core.sent.clear()
    page.click("#p-next")
    sent(server, c.Next)
    page.click("#p-prev")
    sent(server, c.Previous)
    page.click("#p-stop")
    sent(server, c.Stop)
    server.core.emit(e.StateChanged(e.PlayerState.IDLE))
    expect(page.locator("#p-play")).to_have_attribute("aria-label", "Play")
    expect(page.locator("#player-status")).not_to_contain_text("Playing")


def test_load_from_the_library(page: Page, server: LiveServer, tmp_path: Path) -> None:
    open_library(page, server, make_lib(tmp_path))
    lib_row(page, "Ep 1.mkv").locator("button.lib-row__body").click()
    lib_row(page, "Ep 2.mkv").locator("button.lib-row__body").click()
    bar_button(page, "Play next").click()
    (cmd,) = sent(server, c.PlayNext)
    assert paths(cmd) == ["Ep 1.mkv", "Ep 2.mkv"]


def test_playlist_reorder_by_keyboard(page: Page, server: LiveServer) -> None:
    server.core.state = library()
    sign_in(page, server)
    row(page, "Sintel").locator(".row__body").focus()
    page.keyboard.press("Alt+ArrowDown")
    assert moves(server) == [c.MoveItems(("b",), "d", "p1")]
    server.core.emit(e.PlaylistsChanged(reordered(library(), ["a", "c", "b", "d"])))
    titles = page.locator("#view-playlist .row__title")
    expect(titles.nth(2)).to_have_text("Sintel")
    expect(row(page, "Sintel").locator(".row__body")).to_be_focused()


def test_subtitle_change_shows_switching_then_ends(page: Page, server: LiveServer) -> None:
    server.core.state = tracks_snap()
    sign_in(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    subs = page.locator("#tracks-sheet").get_by_role("radiogroup", name="Subtitles")
    subs.get_by_role("radio").filter(has_text="German").click()  # burned in: reloads
    assert sent(server, c.SelectSubtitle) == [c.SelectSubtitle("s:4")]
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(page.locator("#player-status")).to_have_text("Switching subtitles...")
    server.core.emit(e.StateChanged(e.PlayerState.PLAYING))
    expect(page.locator("#player-status")).not_to_contain_text("Switching")
    page.keyboard.press("Escape")
    expect(page.locator("#tracks-sheet")).to_be_hidden()


def test_settings_toggle_and_back(page: Page, server: LiveServer) -> None:
    server.core.state = playing()
    sign_in(page, server)
    page.click("#more-btn")
    page.get_by_role("menuitem", name="Settings").click()
    view = page.locator("#view-settings")
    expect(view).to_be_visible()
    view.get_by_role("switch", name="Resume where I stopped").click()
    assert sent(server, c.UpdateSettings) == [c.UpdateSettings(resume_on_play=False)]
    page.keyboard.press("1")  # key 1: Playlist
    expect(page.locator("#view-playlist")).to_be_visible()


def restart(server: LiveServer, *, keep_auth: bool) -> None:
    port = port_of(server)
    server.call(server.runner.cleanup())
    if not keep_auth:
        server.auth = server.call(server._make_auth())
    server.app = create_app(server.auth, server.core)
    server.runner = web.AppRunner(server.app, shutdown_timeout=1)
    server.call(server.runner.setup())
    server.call(web.TCPSite(server.runner, LOCAL, port).start())


def test_reconnect_after_restart_keeps_the_session(page: Page, server: LiveServer) -> None:
    server.core.state = playing()
    sign_in(page, server)
    port = port_of(server)
    server.call(server.runner.cleanup())
    expect(page.locator("#link-banner")).to_be_visible()
    server.app = create_app(server.auth, server.core)
    server.runner = web.AppRunner(server.app, shutdown_timeout=1)
    server.call(server.runner.setup())
    server.call(web.TCPSite(server.runner, LOCAL, port).start())
    expect(page.locator("#shell")).to_have_attribute("data-link", "online", timeout=30000)
    expect(page.locator("#link-banner")).to_be_hidden()
    expect(page.locator("#login")).to_be_hidden()
    # writes work again after the resync
    server.core.sent.clear()
    page.click("#player-handle")
    page.click("#p-next")
    sent(server, c.Next)


def test_restart_with_a_new_key_returns_to_login_on_the_same_route(
    page: Page, server: LiveServer
) -> None:
    server.core.state = playing()
    sign_in(page, server, "#/settings")
    server.call(server.runner.cleanup())
    expect(page.locator("#link-banner")).to_be_visible()
    server.auth = server.call(server._make_auth())
    server.app = create_app(server.auth, server.core)
    server.runner = web.AppRunner(server.app, shutdown_timeout=1)
    server.call(server.runner.setup())
    server.call(web.TCPSite(server.runner, LOCAL, port_of(server)).start())
    expect(page.locator("#login")).to_be_visible(timeout=30000)
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")
    assert page.evaluate("location.hash") == "#/settings"


def test_offline_write_sends_nothing(page: Page, server: LiveServer) -> None:
    server.core.state = playing()
    sign_in(page, server)
    server.call(server.runner.cleanup())
    expect(page.locator("#link-banner")).to_be_visible()
    page.click("#player-handle")
    page.click("#p-next", force=True)
    nothing_sent(server)
    restart(server, keep_auth=True)  # leave a live listener for the fixture teardown


# ==== merged from test_web_preview_style.py ==============================
# M11.13 tester: the glass style preview (tests/web/preview/index.html) in a real browser.
#
# Checks the rules of docs/design/web-ui.md 2.3-2.5, 5.1, 5.5 and 8 that numbers can prove:
# glass-off fallbacks, no nested blur, local assets only, no horizontal overflow, row order,
# icon-only badges by list width, tooltip, history mark placement, grip and header folding,
# 44 px targets. Screenshots stay with tests/web/preview/capture.py.

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = ROOT / "tests" / "web" / "preview" / "index.html"
CSS_DIR = ROOT / "src" / "chromecastplaylist" / "web" / "static" / "css"
SIZES = {320: 568, 360: 740, 500: 800, 768: 1024, 1280: 800}
MATERIALS = [".card", ".mat-bar", ".mat-sheet", ".mat-popover", ".toast"]


def _open(browser: Browser, width: int, scheme: str = "light", variant: str = "glass") -> Page:
    ctx = browser.new_context(
        viewport={"width": width, "height": SIZES.get(width, 800)}, color_scheme=scheme
    )
    page = ctx.new_page()
    if variant == "reduced-transparency":
        cdp = ctx.new_cdp_session(page)
        cdp.send(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-reduced-transparency", "value": "reduce"}]},
        )
    if variant == "contrast-more":
        page.emulate_media(contrast="more")
    page.goto(PREVIEW.as_uri())
    if variant == "glass-off":
        page.evaluate("document.documentElement.dataset.glass = 'off'")
    return page


@pytest.fixture
def pages(browser: Browser) -> Iterator[list[Page]]:
    opened: list[Page] = []
    yield opened
    for p in opened:
        p.context.close()


def _alpha(css_color: str) -> float:
    m = re.fullmatch(r"rgba?\(([^)]*)\)", css_color)
    assert m, css_color
    parts = re.split(r"[,\s/]+", m.group(1).strip())
    return float(parts[3]) if len(parts) == 4 else 1.0


PROBE = """sels => sels.map(sel => { const cs = getComputedStyle(document.querySelector(sel));
  return [sel, cs.backgroundColor, cs.backdropFilter]; })"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("variant", ["glass-off", "reduced-transparency", "contrast-more"])
def test_fallbacks_are_opaque_without_blur(
    browser: Browser, pages: list[Page], variant: str, scheme: str
) -> None:
    page = _open(browser, 360, scheme, variant)
    pages.append(page)
    for sel, bg, bf in page.evaluate(PROBE, MATERIALS):
        assert _alpha(bg) == 1.0, (variant, sel, bg)
        assert bf == "none", (variant, sel, bf)
    face = page.evaluate(
        "getComputedStyle(document.querySelector("
        "'.play-chip:not([data-current]) .play-chip__face')).backgroundImage"
    )
    raised = page.evaluate(
        "(() => { const d = document.createElement('div'); d.style.color = 'var(--surface-raised)';"
        " document.body.append(d); const c = getComputedStyle(d).color; d.remove(); return c; })()"
    )
    # Solid twin: both gradient stops are --surface-raised with no alpha.
    stops = re.findall(r"color\(srgb ([\d.]+) ([\d.]+) ([\d.]+)( /[^)]*)?\)", face)
    want = tuple(int(x) for x in re.findall(r"\d+", raised))
    assert len(stops) == 2, face
    for *rgb, alpha in stops:
        assert not alpha and tuple(round(float(v) * 255) for v in rgb) == want, (face, raised)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_glass_is_translucent_and_blurred(browser: Browser, pages: list[Page], scheme: str) -> None:
    page = _open(browser, 360, scheme)
    pages.append(page)
    rows = {sel: (bg, bf) for sel, bg, bf in page.evaluate(PROBE, MATERIALS)}
    assert _alpha(rows[".card"][0]) < 1 and rows[".card"][1] == "none"  # cards never blur
    for sel in MATERIALS[1:]:
        bg, bf = rows[sel]
        assert _alpha(bg) < 1 and "blur(" in bf and "saturate(1.6)" in bf, (sel, bg, bf)


def test_contrast_more_gives_strong_borders_and_no_glow(
    browser: Browser, pages: list[Page]
) -> None:
    page = _open(browser, 360, "dark", "contrast-more")
    pages.append(page)
    border, glass, strong, glow = page.evaluate(
        """() => { const cs = getComputedStyle(document.querySelector('.mat-bar'));
        const r = getComputedStyle(document.documentElement);
        return [cs.borderTopColor, r.getPropertyValue('--glass-border').trim(),
                r.getPropertyValue('--border-strong').trim(),
                r.getPropertyValue('--glow').trim()]; }"""
    )
    assert border == "rgb(91, 119, 145)", border  # --border-strong dark #5b7791
    assert glass == strong and glow == "transparent"


def test_supports_not_block_sets_same_values_as_glass_off() -> None:
    css = (CSS_DIR / "tokens.css").read_text()
    blocks = dict(
        re.findall(
            r"(@supports not [^{]+|:root\[data-glass=\"off\"\]\s*)\{\s*(?::root\s*\{)?([^}]*)\}",
            css,
        )
    )
    norm = {
        k.strip(): sorted(x.strip() for x in v.split(";") if x.strip()) for k, v in blocks.items()
    }
    sup = next(v for k, v in norm.items() if k.startswith("@supports not"))
    assert "backdrop-filter: blur(1px)" in next(k for k in norm if k.startswith("@supports"))
    assert sup == norm[':root[data-glass="off"]'], norm


def test_no_nested_blur_and_no_remote_requests(browser: Browser, pages: list[Page]) -> None:
    page = _open(browser, 1280)
    pages.append(page)
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url))
    page.reload()
    page.locator(".pv-rows .badge--remux").hover()  # opens a blurred tooltip
    bad = page.evaluate(
        """() => [...document.querySelectorAll('*')].flatMap(el => {
          const blurs = e => (getComputedStyle(e).backdropFilter || 'none') !== 'none';
          const blurLabel = e => getComputedStyle(e).backdropFilter !== 'none';
          if (!blurLabel(el)) return [];
          const out = [];
          for (let a = el.parentElement; a; a = a.parentElement) {
            const cs = getComputedStyle(a);
            if (blurs(a) || +cs.opacity < 1 || cs.filter !== 'none' || cs.clipPath !== 'none'
                || cs.maskImage !== 'none') out.push(el.className + ' in ' + a.className);
          }
          return out; })"""
    )
    assert bad == []
    assert requests and all(u.startswith("file://") for u in requests), requests


def test_every_backdrop_filter_has_a_webkit_twin() -> None:
    for f in CSS_DIR.glob("*.css"):
        for rule in re.findall(r"\{([^{}]*)\}", f.read_text()):
            plain = re.findall(r"(?<![-\w])backdrop-filter:\s*([^;]+)", rule)
            webkit = re.findall(r"-webkit-backdrop-filter:\s*([^;]+)", rule)
            assert plain == webkit, (f.name, rule)


def test_static_css_and_preview_have_no_remote_urls() -> None:
    files = [*CSS_DIR.glob("*.css"), *PREVIEW.parent.glob("*.html"), *PREVIEW.parent.glob("*.css")]
    for f in files:
        text = f.read_text()
        assert not re.search(r"https?://|url\(\s*['\"]?//|@import", text), f


ROWS_JS = """() => [...document.querySelectorAll('.pv-rows > li')].map(li => {
  const kids = [...li.children].filter(c => getComputedStyle(c).display !== 'none'
     && getComputedStyle(c).position !== 'absolute');
  const t = li.querySelector('.row__title');
  const lh = parseFloat(getComputedStyle(t).lineHeight);
  return {
    order: kids.map(c => c.classList.contains('row__title') ? 'title'
      : c.classList.contains('watched-check') ? 'check' : c.classList.contains('badge') ? 'badge'
      : c.classList.contains('pv-dur') ? 'dur' : c.classList.contains('play-chip') ? 'chip'
      : c.classList.contains('pv-more') ? 'more' : c.classList.contains('row__grip') ? 'grip'
      : c.tagName),
    gaps: kids.slice(1).map((c, i) => Math.round(c.getBoundingClientRect().left
      - kids[i].getBoundingClientRect().right)),
    titleOneLine: t.getBoundingClientRect().height <= lh + 1,
    ellipsis: getComputedStyle(t).textOverflow === 'ellipsis'
      && getComputedStyle(t).whiteSpace === 'nowrap',
    titleAttr: t.title === t.textContent, titleW: t.clientWidth,
    truncated: t.scrollWidth > t.clientWidth,
    rowW: li.getBoundingClientRect().width,
  }; })"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", list(SIZES))
def test_layout_rules_per_width(
    browser: Browser, pages: list[Page], width: int, scheme: str
) -> None:
    page = _open(browser, width, scheme)
    pages.append(page)
    # No horizontal overflow.
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    rows = page.evaluate(ROWS_JS)
    grip = ["grip"] if width >= 400 else []
    expected = [
        ["title", "check", "badge", "dur"],
        ["title", "dur"],
        ["title", "check", "badge", "dur"],
        ["title", "badge", "dur"],
        ["title", "dur"],
        ["title", "dur"],
    ]
    for r, exp in zip(rows, expected, strict=True):
        assert r["order"] == [*grip, "chip", *exp, "more"], (width, r["order"])
        # flex gap only between present parts (the preview's "more" stand-in adds 8 px margin)
        assert set(r["gaps"][:-1]) == {8} and r["gaps"][-1] == 16, (width, r)
        assert r["titleOneLine"] and r["ellipsis"] and r["titleAttr"], (width, r)
        assert r["titleW"] >= 64, (width, r)  # a useful length ("Big Buck Bun..."), not 1-3 letters
    # Badges icon-only iff the row list is under 480 px.
    list_w, badge_w, label_w = page.evaluate(
        """() => [document.querySelector('.pv-rows').getBoundingClientRect().width,
          document.querySelector('.pv-rows .badge--remux').getBoundingClientRect().width,
          document.querySelector('.pv-rows .badge--remux .badge__label')
            .getBoundingClientRect().width]"""
    )
    if list_w < 480:
        assert badge_w == 24 and label_w <= 1, (width, list_w, badge_w)
    else:
        assert badge_w > 40 and label_w > 20, (width, list_w, badge_w)
    # Header: Search/Add fold below 400 px; the full brand name shows; More is 44 x 44.
    hdr = page.evaluate(
        """() => { const n = document.querySelector('.pv-brand__name');
        const vis = s => [...document.querySelectorAll(s)]
          .map(e => getComputedStyle(e).display !== 'none');
        const more = document.querySelector('.pv-actions [aria-label=More]')
          .getBoundingClientRect();
        return {fits: n.scrollWidth <= n.clientWidth, text: n.textContent,
          hide: vis('.hide-narrow'), only: vis('.only-narrow'),
          more: [more.width, more.height]}; }"""
    )
    narrow = width < 400
    assert hdr["fits"] and hdr["text"] == "ChromecastPlaylist", hdr
    assert hdr["hide"] == [not narrow] * 2 and hdr["only"] == [narrow] * 3, hdr
    assert hdr["more"] == [44, 44]
    _assert_targets(page, ".segmented__item")  # segmented: own test below


def _assert_targets(page: Page, skip: str = "#none") -> None:
    small: list[Any] = page.evaluate(
        """skip => [...document.querySelectorAll(
          'button, [role=slider], summary, a[href], select, input')]
        .filter(e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden')
        .filter(e => !e.matches(
            'button.badge, input[type=checkbox], input[type=radio], input.switch')
          && !e.matches(skip))
        .map(e => [e.className || e.tagName, e.getBoundingClientRect()])
        .filter(([, r]) => r.width < 43.9 || r.height < 43.9)
        .map(([c, r]) => [c, Math.round(r.width), Math.round(r.height)])""",
        skip,
    )
    assert small == [], small


@pytest.mark.parametrize("width", [360, 1280])
def test_history_mark_and_current_badge_geometry(
    browser: Browser, pages: list[Page], width: int
) -> None:
    page = _open(browser, width)
    pages.append(page)
    g = page.evaluate(
        """() => { const r = e => e.getBoundingClientRect().toJSON();
        const row = document.querySelectorAll('.pv-rows > li')[1];
        const cur = document.querySelector('.card--current');
        const b = cur.querySelector('button.badge'), bs = getComputedStyle(b, '::before');
        const br = r(b);
        const hit = {top: br.top + parseFloat(bs.top), bottom: br.bottom - parseFloat(bs.bottom),
                     left: br.left + parseFloat(bs.left), right: br.right - parseFloat(bs.right)};
        return {mark: r(row.querySelector('.play-chip__mark')),
          chip: r(row.querySelector('.play-chip')),
          prog: r(row.querySelector('.row-progress')), hit, dur: r(cur.querySelector('.pv-dur')),
          nested: !!b.parentElement.closest('button'),
          chipTitle: row.querySelector('.play-chip').title,
          chipName: row.querySelector('.play-chip').getAttribute('aria-label')}; }"""
    )
    m, c, p = g["mark"], g["chip"], g["prog"]
    assert m["bottom"] < p["top"], g  # clear of the progress line
    assert abs(m["right"] - c["right"]) <= 2.5 and abs(m["top"] - c["top"]) <= 2.5, g  # top-right
    assert m["left"] > c["left"] + c["width"] / 2 and m["bottom"] < c["top"] + c["height"] / 2
    assert g["chipTitle"] == "Last played - stopped at 4:52"
    assert g["chipName"].endswith("last played, stopped at 4:52")
    hit = g["hit"]
    assert hit["bottom"] - hit["top"] >= 44, hit
    assert hit["right"] < g["dur"]["left"], g  # tap areas do not overlap
    assert not g["nested"]


def test_badge_tooltip_on_hover_and_keyboard(browser: Browser, pages: list[Page]) -> None:
    page = _open(browser, 360, "dark")
    pages.append(page)
    label = page.locator(".pv-rows .badge--remux .badge__label")

    def shown() -> bool:
        return bool(
            label.evaluate(
                """l => { const r = l.getBoundingClientRect();
                if (r.width < 20 || r.top < 0 || r.left < 0 || r.right > innerWidth) return false;
                l.style.pointerEvents = 'auto';  // the tooltip ignores the pointer by design
                const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                l.style.pointerEvents = '';
                return l.contains(hit); }"""
            )
        )

    assert not shown()
    page.locator(".pv-rows .badge--remux").hover()
    assert shown()
    page.mouse.move(0, 0)
    assert not shown()
    page.locator(".pv-rows > li").nth(1).locator(".play-chip").focus()
    page.keyboard.press("Tab")  # into the Sintel row's play button
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == (
        "Play Sintel, watched"
    )
    assert shown()
    # The word stays in the accessibility tree while clipped.
    page.mouse.move(0, 0)
    page.locator("body").focus()
    assert "Remux" in page.locator(".pv-rows").aria_snapshot()
    assert page.locator(".pv-rows").get_by_text("Remux").count() == 1


def test_reduced_motion_tokens(browser: Browser, pages: list[Page]) -> None:
    page = _open(browser, 360)
    pages.append(page)
    page.emulate_media(reduced_motion="reduce")
    vals = page.evaluate(
        """() => { const r = getComputedStyle(document.documentElement);
        return ['--t-fast', '--t-base', '--t-slow', '--press-scale']
          .map(v => r.getPropertyValue(v).trim()); }"""
    )
    assert vals == ["0ms", "0ms", "0ms", "1"]


@pytest.mark.parametrize("width", [360, 1280])
def test_segmented_items_have_44px_touch_area(
    browser: Browser, pages: list[Page], width: int
) -> None:
    """Spec 5.3 ("full segment height is the touch area") and 8 (every target >= 44 x 44)."""
    page = _open(browser, width)
    pages.append(page)
    sizes = page.evaluate(
        """() => [...document.querySelectorAll('.segmented__item')].map(e => {
        const r = e.getBoundingClientRect(), b = getComputedStyle(e, '::before');
        const extra = b.content !== 'none' && b.position === 'absolute'
          ? -parseFloat(b.top) - parseFloat(b.bottom) : 0;
        return Math.round(r.height + extra); })"""
    )
    assert sizes and min(sizes) >= 44, sizes
    page.add_style_tag(content=".pv-player { display: none; }")  # the fixed player covers some
    hits = page.evaluate(
        """() => [...document.querySelectorAll('.segmented')].flatMap(s => {
        s.scrollIntoView({block: 'center'});  // elementFromPoint sees the viewport only
        const t = s.getBoundingClientRect(), items = [...s.querySelectorAll('.segmented__item')];
        const at = (x, y) => document.elementFromPoint(x, y);
        const ys = [t.top + 1.5, t.top + t.height / 2, t.bottom - 1.5];
        const own = items.flatMap(it => { const r = it.getBoundingClientRect();
          return ys.map(y => it.contains(at(r.left + r.width / 2, y))); });
        const gaps = items.slice(1).flatMap((it, i) => {
          const x = (items[i].getBoundingClientRect().right + it.getBoundingClientRect().left) / 2;
          return ys.map(y => at(x, y) === s); });  // between segments: the track, no overlap
        return [...own, ...gaps]; })"""
    )
    assert hits and all(hits), hits
