"""Playwright helpers for the web UI (``web/static``): a live server, sign-in, the
player, playlist, library and tracks screens, keyboard shortcuts, layout probes and the
reconnect banner on a real core.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from playwright.sync_api import Browser, ConsoleMessage, Page, expect, sync_playwright

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.core import tempspace
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.service import ReconnectPolicy
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import SOCKETS, create_app
from helpers.service import Core, media
from helpers.web_auth import PIN
from helpers.web_server import LOCAL
from helpers.web_ws import StreamCore

# --- Live server, browser, page and sign-in ---


class LiveServer:
    """The web app on 127.0.0.1:<free port>, served from a thread with its own loop."""

    def __init__(self) -> None:
        self.core = StreamCore()
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        self.auth: Auth = self.call(self._make_auth())
        self.app = create_app(self.auth, self.core)
        self.runner = web.AppRunner(self.app, shutdown_timeout=1)
        self.call(self.runner.setup())
        site = web.TCPSite(self.runner, LOCAL, 0)
        self.call(site.start())
        self.url = f"http://{LOCAL}:{self.runner.addresses[0][1]}/"

    @staticmethod
    async def _make_auth() -> Auth:
        auth = Auth()
        await auth.set_pin(PIN)
        return auth

    def call(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    def close_sockets(self, code: int) -> None:
        async def close() -> None:
            for s in list(self.app[SOCKETS]):
                await s.close(code=code)

        self.call(close())

    def stop(self) -> None:
        self.call(self.runner.cleanup())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        self.loop.close()


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    # Own module browser (not pytest-playwright's session one): its loop breaks asyncio tests.
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def server() -> Iterator[LiveServer]:
    s = LiveServer()
    yield s
    s.stop()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 360, "height": 740})
    pg = ctx.new_page()
    problems: list[str] = []

    def watch(msg: ConsoleMessage) -> None:
        # expected API answers (401, 429) and socket drops are logged by the browser too
        expected = (
            "status of 401",
            "status of 429",
            "WebSocket",
            "net::ERR_FAILED",
            "net::ERR_CONNECTION_REFUSED",
        )
        if msg.type == "error" and not any(e in msg.text for e in expected):
            problems.append(msg.text)

    pg.on("console", watch)
    pg.on("pageerror", lambda exc: problems.append(str(exc)))
    yield pg
    ctx.close()
    assert not problems  # CSP violations, 404s, script errors


def sign_in(page: Page, server: LiveServer, route: str = "") -> None:
    page.goto(server.url + route)
    page.fill("#pin", PIN)
    page.click("#sign-in")
    expect(page.locator("#shell")).to_be_visible()
    expect(page.locator("#shell")).to_have_attribute("data-link", "online")


# --- Player screen ---


DEVICE = e.DeviceSummary(uuid="u1", name="Living Room TV", model_name="Chromecast Ultra")


SPEAKER = e.DeviceSummary(uuid="u2", name="Kitchen", cast_type="audio")


ENTRIES = (
    e.QueueEntry(item_id="i1", title="Tears of Steel", duration=734.0),
    e.QueueEntry(item_id="i2", title="Sintel", duration=888.0),
)


PLAN = e.PlanInfo(plan=PlayPlan(PlayMode.AUDIO_TRANSCODE, "mp4", 0, 1, audio_codec="aac"))


def playing(**changes: Any) -> e.Snapshot:
    """A device in use, Tears of Steel playing at 4:21 of 12:14 (audio transcode)."""
    snap = e.Snapshot(
        state=e.PlayerState.PLAYING,
        progress=e.Progress(
            position=261.0, duration=734.0, buffered_start=200.0, buffered_end=400.0
        ),
        devices=e.DeviceState(available=(DEVICE, SPEAKER), selected="u1"),
        volume=e.VolumeState(level=0.6),
        queue=e.QueueState(entries=ENTRIES, current_item_id="i1"),
        plan=PLAN,
        playlists=e.PlaylistsState(
            playlists=(e.PlaylistInfo(playlist_id="p1", name="Movies", entries=ENTRIES),),
            active_id="p1",
        ),
    )
    return dataclasses.replace(snap, **changes)


def start(page: Page, server: LiveServer, snap: e.Snapshot | None = None, route: str = "") -> None:
    server.core.state = snap if snap is not None else playing()
    sign_in(page, server, route)


def sent(server: LiveServer, kind: type[c.Command], timeout: float = 5.0) -> list[Any]:
    """Wait until the core got at least one ``kind`` command; return all of them."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = [cmd for cmd in list(server.core.sent) if isinstance(cmd, kind)]
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError(f"no {kind.__name__} sent; got {server.core.sent}")


def nothing_sent(server: LiveServer, wait_s: float = 0.4) -> None:
    time.sleep(wait_s)
    assert server.core.sent == []


def js(page: Page, body: str) -> Any:
    return page.evaluate(
        f"""async () => {{
        const F = await import('/static/js/format.js');
        const D = await import('/static/js/derived.js');
        {body}
        }}"""
    )


def seek_box(page: Page) -> dict[str, float]:
    box = page.locator("#seek").bounding_box()
    assert box is not None
    return box


def touch(page: Page, kind: str, x: float, y: float) -> None:
    page.evaluate(
        """([kind, x, y]) => document.querySelector('#seek').dispatchEvent(new PointerEvent(kind,
             { pointerType: 'touch', pointerId: 7, clientX: x, clientY: y, bubbles: true,
               isPrimary: true }))""",
        [kind, x, y],
    )


# --- Playlist screen ---


ITEMS = (
    e.QueueEntry(
        item_id="a", title="Big Buck Bunny", duration=634.0, watched=True, mode=PlayMode.DIRECT
    ),
    e.QueueEntry(item_id="b", title="Sintel", duration=888.0, resume_position=444.0),
    e.QueueEntry(item_id="c", title="Tears of Steel", duration=734.0, audio_language="fre"),
    e.QueueEntry(item_id="d", title="Cosmos Laundromat", duration=None, missing=True),
)


OTHER = (e.QueueEntry(item_id="x", title="Elephants Dream", duration=653.0),)


PLAYLIST_PLAN = e.PlanInfo(plan=PlayPlan(PlayMode.VIDEO_TRANSCODE, "mp4", 0, 1, video_codec="h264"))


def library(**changes: Any) -> e.Snapshot:
    """Movies (active, 4 items, Tears of Steel playing) and Series (1 item)."""
    movies = e.PlaylistInfo(
        playlist_id="p1", name="Movies", entries=ITEMS, remembered_item_id="b", stopped_at=444.0
    )
    series = e.PlaylistInfo(playlist_id="p2", name="Series", entries=OTHER)
    snap = e.Snapshot(
        state=e.PlayerState.PLAYING,
        progress=e.Progress(position=10.0, duration=734.0),
        devices=e.DeviceState(available=(DEVICE,), selected="u1"),
        volume=e.VolumeState(level=0.5),
        queue=e.QueueState(entries=ITEMS, current_item_id="c"),
        plan=PLAYLIST_PLAN,
        playlists=e.PlaylistsState(playlists=(movies, series), active_id="p1"),
    )
    return dataclasses.replace(snap, **changes)


def reordered(snap: e.Snapshot, ids: list[str]) -> e.PlaylistsState:
    by_id = {x.item_id: x for x in ITEMS}
    movies = dataclasses.replace(snap.playlists.playlists[0], entries=tuple(by_id[i] for i in ids))
    return dataclasses.replace(snap.playlists, playlists=(movies, *snap.playlists.playlists[1:]))


def row(page: Page, title: str) -> Any:
    return page.locator("#view-playlist .row").filter(has_text=title)


def titles(page: Page, view: str = "playlist") -> list[str]:
    return page.locator(f"#view-{view} .row .row__title").all_inner_texts()


def moves(server: LiveServer) -> list[c.MoveItems]:
    return list(sent(server, c.MoveItems))


def center(page: Page, locator: Any) -> tuple[float, float]:
    box = locator.bounding_box()
    assert box is not None
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


# --- Playlist management sheet ---


def view(page: Page) -> Any:
    return page.locator("#view-playlist")


def go_offline(page: Page, server: LiveServer) -> None:
    from aiohttp import WSCloseCode

    server.core.refuse = True
    server.close_sockets(WSCloseCode.INTERNAL_ERROR)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    server.core.sent.clear()


def open_sheet(page: Page) -> Any:
    page.locator(".list-title__btn").click()
    sheet = page.locator("#playlist-sheet")
    expect(sheet).to_be_visible()
    return sheet


# --- Library screen ---


# the refusals these tests provoke (404 browse_not_found, 400, 415) are logged by the browser
EXPECTED = (
    "status of 400",
    "status of 401",
    "status of 404",
    "status of 415",
    "WebSocket",
    "net::ERR_",
)


FILES = ("Ep 10.mkv", "Ep 2.mkv", "Ep 1.mkv", "notes.txt", "Shows.m3u8", ".hidden.mkv")


def make_lib(base: Path, name: str = "Videos") -> Path:
    root = base / name
    (root / "Season 2").mkdir(parents=True)
    (root / "Season 2" / "S2E1.mp4").write_bytes(b"\0" * 1536)
    (root / "Extras").mkdir()
    for f in FILES:
        (root / f).write_bytes(b"")
    return root


def snap_with(*roots: Path, **changes: Any) -> e.Snapshot:
    return library(settings=Settings(web_roots=tuple(str(r) for r in roots)), **changes)


def open_library(page: Page, server: LiveServer, *roots: Path, **changes: Any) -> None:
    start(page, server, snap_with(*roots, **changes), route="#/library")
    expect(page.locator("#view-library .lib-view")).to_be_visible()


def lib_rows(page: Page) -> Any:
    return page.locator("#view-library .lib-list:not([hidden]) .lib-row")


def lib_row(page: Page, name: str) -> Any:
    return lib_rows(page).filter(has=page.locator(".lib-row__name", has_text=name))


def names(page: Page) -> list[str]:
    return page.locator("#view-library .lib-list:not([hidden]) .lib-row__name").all_inner_texts()


def crumbs(page: Page) -> list[str]:
    return page.locator("#view-library .crumb").all_inner_texts()


def bar(page: Page) -> Any:
    return page.locator("#view-library .lib-bar")


def bar_button(page: Page, name: str) -> Any:
    return bar(page).locator(".selection-bar__actions .btn").filter(has_text=name)


def paths(cmd: Any) -> list[str]:
    return [Path(p).name for p in cmd.paths]


def upload(page: Page, title: str, name: str, data: bytes) -> None:
    page.locator("#view-playlist .row").filter(has_text=title).locator(".row__more").click()
    sheet = page.locator("#row-sheet")
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Add subtitle file...").click()
    expect(sheet).to_be_hidden()
    chooser.value.set_files({"name": name, "mimeType": "application/x-subrip", "buffer": data})


# --- Tracks sheet ---


TRACKS = e.TrackState(
    available=(
        e.Track(
            id="a:1", kind=e.TrackKind.AUDIO, codec="ac3", language="eng", channels=6, default=True
        ),
        e.Track(
            id="a:2",
            kind=e.TrackKind.AUDIO,
            codec="aac",
            language="fre",
            channels=2,
            title="Commentary",
        ),
        e.Track(id="s:3", kind=e.TrackKind.SUBTITLE, codec="subrip", language="en", default=True),
        e.Track(
            id="s:4",
            kind=e.TrackKind.SUBTITLE,
            codec="hdmv_pgs_subtitle",
            language="ger",
            needs_burn_in=True,
        ),
        e.Track(id="x:0", kind=e.TrackKind.SUBTITLE, codec="ass", language=None, external=True),
    ),
    audio_id="a:1",
    subtitle_id="s:3",
    subtitle_delay_ms=0,
)


def snap(**changes: Any) -> e.Snapshot:
    return dataclasses.replace(playing(tracks=TRACKS), **changes)


def start_tracks(
    page: Page, server: LiveServer, state: e.Snapshot | None = None, route: str = ""
) -> None:
    server.core.state = state if state is not None else snap()
    sign_in(page, server, route)


def mod(page: Page, body: str) -> Any:
    return page.evaluate(
        f"""async () => {{
        const T = await import('/static/js/tracks.js');
        const D = await import('/static/js/derived.js');
        const K = await import('/static/js/keys.js');
        const P = await import('/static/js/settings.js');
        {body}
        }}"""
    )


# --- Search and keyboard shortcuts ---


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


def body_focus(page: Page) -> None:
    """Focus on nothing in particular (the shortcuts' usual case)."""
    page.evaluate("document.activeElement?.blur()")


NO_SOCKET = """window.WebSocket = class { constructor() {} send() {} close() {} };"""


# --- Large text and element boxes ---


def big_text(page: Page) -> None:
    page.evaluate("document.documentElement.style.fontSize = '200%'")
    page.wait_for_timeout(150)


def box(page: Page, selector: str) -> dict[str, float]:
    got = page.evaluate(
        "(s) => { const r = document.querySelector(s).getBoundingClientRect();"
        " return {left: r.left, right: r.right, top: r.top, bottom: r.bottom,"
        " width: r.width, height: r.height}; }",
        selector,
    )
    assert isinstance(got, dict)
    return got


# --- Long file names ---


LONG = "The.Institute.S01E03.Graduation.720p.AMZN.WEB-DL.DDP5.1.H.264-RAWR"


def open_with_long_name(page: Page, server: LiveServer, tmp_path: Path) -> Path:
    root = make_lib(tmp_path)
    snap = snap_with(root)
    first, *rest = snap.playlists.playlists
    playlists = dataclasses.replace(
        snap.playlists, playlists=(dataclasses.replace(first, name=LONG), *rest)
    )
    open_library(page, server, root, playlists=playlists)
    return root


def geometry(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """() => {
          const bar = document.querySelector('#view-library .lib-bar');
          const box = (el) => el.getBoundingClientRect();
          const b = box(bar);
          const parts = [...bar.querySelectorAll('.btn, .icon-btn, select')].map((el) => {
            const r = box(el);
            return {
              name: el.getAttribute('aria-label') || el.textContent.trim(),
              w: r.width, h: r.height,
              inside: r.left >= b.left - 0.5 && r.right <= b.right + 0.5,
              clipped: el.scrollWidth > el.clientWidth + 1 && el.tagName !== 'SELECT',
            };
          });
          const sel = bar.querySelector('select');
          return {
            page: document.documentElement.scrollWidth <= document.documentElement.clientWidth,
            bar: bar.scrollWidth <= bar.clientWidth,
            parts,
            overflow: getComputedStyle(sel).textOverflow,
          };
        }"""
    )


# --- Reconnect banner on a real core ---


FAST = ReconnectPolicy(first=0.05, maximum=0.2, keep_load=0.3)  # device lost after 0.3 s


SLOW = ReconnectPolicy(first=30.0, maximum=30.0)  # stays "reconnecting" until we say so


class RealCoreServer:
    """The web app on 127.0.0.1:<free port> over a started real core (``Core`` harness)."""

    def __init__(self, core: Core) -> None:
        self.core = core
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        auth: Auth = self.call(self._make_auth())
        self.runner = web.AppRunner(create_app(auth, core.service), shutdown_timeout=1)
        self.call(self.runner.setup())
        self.call(web.TCPSite(self.runner, "127.0.0.1", 0).start())
        self.url = f"http://127.0.0.1:{self.runner.addresses[0][1]}/"

    @staticmethod
    async def _make_auth() -> Auth:
        auth = Auth()
        await auth.set_pin(PIN)
        return auth

    def call(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    def stop(self) -> None:
        self.call(self.runner.cleanup())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        self.loop.close()


def _serve(tmp_path: Path, policy: ReconnectPolicy) -> Iterator[RealCoreServer]:
    tempspace.configure(tmp_path / "temp")
    core = Core(tmp_path, reconnect=policy)
    core.service.start()
    server = RealCoreServer(core)
    try:
        yield server
    finally:
        server.stop()
        core.service.shutdown()


@pytest.fixture
def slow(tmp_path: Path) -> Iterator[RealCoreServer]:
    yield from _serve(tmp_path, SLOW)


@pytest.fixture
def fast(tmp_path: Path) -> Iterator[RealCoreServer]:
    yield from _serve(tmp_path, FAST)


def _playing(page: Page, server: RealCoreServer) -> Core:
    core = server.core
    core.connect()
    core.play(media("ext_sub.mp4"))
    sign_in(page, server)  # type: ignore[arg-type]  # only .url is used
    expect(page.locator("#p-stop")).to_be_enabled()
    return core
