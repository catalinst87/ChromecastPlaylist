"""Qt UI test helpers (``ui/``): main window, player bar, playlist view, tracks,
settings page, web toggle, reconnect banners, the app wiring and the portal hint.
"""

import dataclasses
import socket
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QDropEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from chromecastplaylist.core import tempspace
from chromecastplaylist.core.cast_adapter import DeviceInfo, DiscoveryKind
from chromecastplaylist.core.commands import Command
from chromecastplaylist.core.events import (
    DeviceState,
    DeviceSummary,
    ErrorOccurred,
    Event,
    PlanInfo,
    PlayerState,
    PlaylistInfo,
    PlaylistsState,
    Progress,
    QueueEntry,
    QueueState,
    Snapshot,
    Track,
    TrackKind,
    TrackState,
    VolumeState,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.packaging import FLATPAK_APP_ID
from chromecastplaylist.core.playlists import RepeatMode
from chromecastplaylist.core.power import FakePowerAdapter
from chromecastplaylist.core.service import CoreDeps, CoreService, ReconnectPolicy
from chromecastplaylist.core.settings import Settings, Theme
from chromecastplaylist.core.subtitles import SubtitleCache
from chromecastplaylist.ui import playlist as pl
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.ui.player import PlayerBar
from chromecastplaylist.ui.playlist import PlaylistModel, PlaylistView
from chromecastplaylist.ui.settings_view import SettingsView
from chromecastplaylist.ui.sidebar import View
from chromecastplaylist.ui.theme import apply_theme
from chromecastplaylist.web.server import WebListener
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.service import Core as ServiceCore
from helpers.service import media

# --- Main window: core harness, bridge, window and dispatched commands ---


class Core:
    def __init__(self, tmp_path: Path) -> None:
        self.discovery = FakeDiscovery()
        deps = CoreDeps(
            discovery=lambda: self.discovery,
            adapter=FakeCastAdapter,
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
            power=FakePowerAdapter,
        )
        self.service = CoreService(deps, settings=Settings(), position_interval=0.0)

    def emit(self, event: Event) -> None:
        loop = self.service._loop
        assert loop is not None
        loop.call_soon_threadsafe(self.service._emit, event)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def core(tmp_path: Path) -> Iterator[Core]:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.service.start()
    yield harness
    harness.service.shutdown()


@pytest.fixture
def bridge(qtbot: Any, core: Core) -> Iterator[CoreBridge]:
    b = CoreBridge(core.service)
    with qtbot.waitSignal(b.snapshotReplaced, timeout=5000):
        pass
    yield b
    b.close()


@pytest.fixture
def ui_settings(tmp_path: Path) -> QSettings:
    return QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_window(
    qtbot: Any, bridge: CoreBridge, ui_settings: QSettings, clock: Clock
) -> Callable[[], MainWindow]:
    def make() -> MainWindow:
        win = MainWindow(bridge, ui_settings, clock=clock)
        qtbot.addWidget(win)
        win.show()
        qtbot.waitExposed(win)
        return win

    return make


@pytest.fixture
def window(make_window: Callable[[], MainWindow]) -> MainWindow:
    return make_window()


@pytest.fixture
def sent(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> list[Command]:
    """Commands the window dispatches (also with ``dispatch_then``); they still reach the core."""
    got: list[Command] = []
    real, real_then = window.bridge.dispatch, window.bridge.dispatch_then

    def spy(command: Command) -> bool:
        got.append(command)
        return real(command)

    def spy_then(command: Command, then: Callable[[], None]) -> bool:
        got.append(command)
        return real_then(command, then)

    monkeypatch.setattr(window.bridge, "dispatch", spy)
    monkeypatch.setattr(window.bridge, "dispatch_then", spy_then)
    return got


def announce(qtbot: Any, core: Core, bridge: CoreBridge, kind: DiscoveryKind, info: DeviceInfo):
    present = kind is not DiscoveryKind.REMOVED
    with qtbot.waitSignal(
        bridge.devicesChanged,
        timeout=5000,
        check_params_cb=lambda d: any(s.uuid == info.uuid for s in d.available) == present,
    ):
        core.discovery.announce(kind, info)


def device(name: str = "Living Room TV", model: str = "Chromecast Ultra") -> DeviceInfo:
    return DeviceInfo(str(uuid.uuid4()), name, "192.0.2.20", 8009, model, "cast")


def menu_texts(win: MainWindow) -> list[str]:
    return [a.text() for a in win.device_menu.actions() if not a.isSeparator()]


def show(qtbot: Any, core: Core, window: MainWindow, code: str, item: str | None = None) -> None:
    core.emit(ErrorOccurred(code, item))
    qtbot.waitUntil(lambda: window.banner.code == code and window.banner.isVisible())


def click_action(window: MainWindow, label: str) -> None:
    next(b for b in window.banner.action_buttons if b.text() == label).click()


# --- Player bar: snapshots and pushes ---


DEV = DeviceSummary("dev-1", "Living Room TV", "Chromecast")


NOW = 100.0


def plan(mode: PlayMode = PlayMode.DIRECT) -> PlanInfo:
    video = "h264" if mode is PlayMode.VIDEO_TRANSCODE else "copy"
    audio = "aac" if mode is PlayMode.AUDIO_TRANSCODE else "copy"
    return PlanInfo(PlayPlan(mode, "mp4", 0, 1, video_codec=video, audio_codec=audio))


def snap(
    state: PlayerState = PlayerState.PLAYING,
    *,
    selected: str | None = "dev-1",
    with_plan: PlanInfo | None = plan(),  # noqa: B008  # frozen
    position: float = 261.0,
    duration: float | None = 734.0,
    buffered: tuple[float, float] | None = None,
    entries: tuple[QueueEntry, ...] = (QueueEntry("i1", "Tears of Steel", 734.0),),
    level: float | None = 0.5,
    muted: bool = False,
    shuffle: bool = False,
    repeat: RepeatMode = RepeatMode.OFF,
) -> Snapshot:
    start, end = buffered if buffered else (None, None)
    return Snapshot(
        state=state,
        progress=Progress(position, duration, start, end),
        devices=DeviceState((DEV,), selected),
        volume=VolumeState(level, muted),
        queue=QueueState(entries, entries[0].item_id if entries else None),
        plan=with_plan,
        playlists=PlaylistsState(
            (PlaylistInfo("p1", "Films", entries, repeat=repeat, shuffle=shuffle),), "p1"
        ),
    )


@pytest.fixture
def bar(qtbot: Any) -> PlayerBar:
    widget = PlayerBar()
    qtbot.addWidget(widget)
    widget.resize(1060, 92)
    widget.show()
    qtbot.waitExposed(widget)
    return widget


@pytest.fixture
def got(bar: PlayerBar) -> list[Command]:
    commands: list[Command] = []
    bar.commandRequested.connect(commands.append)
    return commands


def push(qtbot: Any, core: Core, bridge: CoreBridge, s: Snapshot) -> None:
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
        core.emit(s)


# --- Playlist view: entries, dialogs, drag and drop ---


def entry(n: int, **kw: Any) -> QueueEntry:
    return QueueEntry(f"i{n}", f"Episode {n}", **kw)


def info(pid: str = "p1", n: int = 3, name: str = "My Playlist", **kw: Any) -> PlaylistInfo:
    return PlaylistInfo(pid, name, tuple(entry(i) for i in range(n)), **kw)


def playlist_snap(
    *playlists: PlaylistInfo,
    active: str | None = "p1",
    current: str | None = None,
    state: PlayerState = PlayerState.IDLE,
    device: bool = True,
    mode: PlayMode | None = None,
) -> Snapshot:
    active_info = next((p for p in playlists if p.playlist_id == active), None)
    plan = PlanInfo(PlayPlan(mode, "mp4", 0, 1)) if mode is not None else None
    return Snapshot(
        state=state,
        devices=DeviceState(available=(DEV,), selected="dev-1" if device else None),
        queue=QueueState(active_info.entries if active_info else (), current),
        playlists=PlaylistsState(tuple(playlists), active),
        plan=plan,
    )


class Dialogs:
    """Stub for ``FileDialogs``: returns preset answers and records calls."""

    def __init__(self) -> None:
        self.files_result: list[Path] = []
        self.folder_result: Path | None = None
        self.m3u_result: Path | None = None
        self.save_result: Path | None = None
        self.confirm_result = True
        self.calls: list[tuple[str, Any]] = []

    def files(self) -> list[Path]:
        self.calls.append(("files", None))
        return self.files_result

    def folder(self) -> Path | None:
        self.calls.append(("folder", None))
        return self.folder_result

    def m3u(self) -> Path | None:
        self.calls.append(("m3u", None))
        return self.m3u_result

    def save_m3u(self, name: str) -> Path | None:
        self.calls.append(("save", name))
        return self.save_result

    def confirm(self, text: str, accept: str) -> bool:
        self.calls.append(("confirm", text))
        return self.confirm_result


@pytest.fixture
def dialogs() -> Dialogs:
    return Dialogs()


@pytest.fixture
def view(qtbot: Any, ui_settings: QSettings, dialogs: Dialogs) -> PlaylistView:
    v = PlaylistView(ui_settings, dialogs)  # type: ignore[arg-type]
    qtbot.addWidget(v)
    v.resize(900, 500)
    v.show()
    qtbot.waitExposed(v)
    return v


@pytest.fixture
def playlist_got(view: PlaylistView) -> list[Any]:
    out: list[Any] = []
    view.commandRequested.connect(out.append)
    return out


def select_rows(view: PlaylistView, *rows: int) -> None:
    sm = view.list.selectionModel()
    sm.clearSelection()
    for r in rows:
        sm.select(view.model.index(r), sm.SelectionFlag.Select)


def action(menu: Any, text: str) -> Any:
    return next(a for a in menu.actions() if a.text() == text)


def ids(model: PlaylistModel) -> list[str]:
    return [model.index(r).data(pl.ENTRY_ROLE).item_id for r in range(model.rowCount())]


def E(*names: str) -> list[QueueEntry]:
    return [QueueEntry(n, n.upper()) for n in names]


def click(view: PlaylistView, point: QPoint) -> None:
    viewport = view.list.viewport()
    for kind in (QMouseEvent.Type.MouseButtonPress, QMouseEvent.Type.MouseButtonRelease):
        event = QMouseEvent(
            kind,
            QPointF(point),
            QPointF(viewport.mapToGlobal(point)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton
            if kind is QMouseEvent.Type.MouseButtonPress
            else Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(viewport, event)


def drop(view: PlaylistView, widget: Any, point: QPoint, mime: QMimeData) -> QDropEvent:
    event = QDropEvent(
        QPointF(point),
        Qt.DropAction.CopyAction | Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.dropEvent(event)  # direct: offscreen Qt routes a synthetic drop only during a drag
    return event


def urls(*paths: Path) -> QMimeData:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
    return mime


@pytest.fixture
def stubbed(window: MainWindow, dialogs: Dialogs) -> Dialogs:
    window.dialogs.files = dialogs.files  # type: ignore[method-assign]
    window.dialogs.folder = dialogs.folder  # type: ignore[method-assign]
    window.dialogs.m3u = dialogs.m3u  # type: ignore[method-assign]
    window.dialogs.save_m3u = dialogs.save_m3u  # type: ignore[method-assign]
    window.dialogs.confirm = dialogs.confirm  # type: ignore[method-assign]
    return dialogs


# --- Tracks: sample tracks and plan info ---


EN_51 = Track("a:1", TrackKind.AUDIO, "ac3", "eng", channels=6, default=True)


FR_20 = Track("a:2", TrackKind.AUDIO, "aac", "fre", "Commentary", channels=2)


S_EN = Track("s:3", TrackKind.SUBTITLE, "subrip", "en", default=True)


S_PGS = Track("s:4", TrackKind.SUBTITLE, "hdmv_pgs_subtitle", None, forced=True, needs_burn_in=True)


X_ES = Track("x:0", TrackKind.SUBTITLE, "srt", "es", hearing_impaired=True, external=True)


TRACKS = TrackState((EN_51, FR_20, S_EN, S_PGS, X_ES), "a:1", None, 0)


FULL = "/usr/bin/ffmpeg -i '/home/someone/Videos/My dir/a.mkv' -c:v copy out.mp4"


def plan_info(mode: PlayMode, reasons: tuple[str, ...] = ()) -> PlanInfo:
    video = "h264" if mode is PlayMode.VIDEO_TRANSCODE else "copy"
    audio = "aac" if mode in (PlayMode.AUDIO_TRANSCODE, PlayMode.VIDEO_TRANSCODE) else "copy"
    plan = PlayPlan(mode, "mp4", 0, 1, video_codec=video, audio_codec=audio)
    return PlanInfo(
        plan, reasons, "ffmpeg -i a.mkv out.mp4" if mode is not PlayMode.DIRECT else None
    )


def with_tracks(tracks: TrackState = TRACKS, **kw: Any) -> Snapshot:
    return dataclasses.replace(snap(**kw), tracks=tracks)


# --- Playlist subtitles column: subtitles on, theme switch ---


SUBS_ON = dataclasses.replace(TRACKS, subtitle_id="s:3", subtitle_delay_ms=0)


@pytest.fixture
def theme_switch(qapp: QApplication) -> Any:
    """Apply a theme for the test; the app QSS and palette come back afterwards."""
    sheet, palette = qapp.styleSheet(), qapp.palette()
    yield lambda theme: apply_theme(qapp, theme)
    qapp.setStyleSheet(sheet)
    qapp.setPalette(palette)


# --- Settings page: lists and change signals ---


def lists(
    *playlists: PlaylistInfo, active: str | None = None, state: PlayerState = PlayerState.IDLE
) -> Snapshot:
    active_id = active or (playlists[0].playlist_id if playlists else None)
    current = next((p for p in playlists if p.playlist_id == active_id), None)
    entries = current.entries if current else ()
    return Snapshot(
        state=state,
        playlists=PlaylistsState(playlists, active_id),
        queue=QueueState(entries, entries[0].item_id if entries else None),
    )


def settings_page(qtbot: Any, window: MainWindow) -> SettingsView:
    qtbot.keyClick(window, Qt.Key.Key_Comma, Qt.KeyboardModifier.ControlModifier)
    assert window.sidebar.current() is View.SETTINGS
    assert window.stack.currentWidget() is window.settings_view
    return window.settings_view


def changed(qtbot: Any, bridge: CoreBridge, action: Any) -> None:
    with qtbot.waitSignal(bridge.settingsChanged, timeout=5000):
        action()


# --- Settings shortcut ---


CTRL = Qt.KeyboardModifier.ControlModifier


def open_settings(qtbot: Any, window: MainWindow) -> SettingsView:
    qtbot.keyClick(window, Qt.Key.Key_Comma, CTRL)
    assert window.sidebar.current() is View.SETTINGS
    return window.settings_view


# --- Dark theme ---


@pytest.fixture
def themed(qtbot: Any) -> Iterator[QApplication]:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    sheet, palette = app.styleSheet(), app.palette()
    apply_theme(app, Theme.DARK)
    yield app
    app.setStyleSheet(sheet)
    app.setPalette(palette)


# --- Web toggle: core with a real web listener, notice answers ---


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
def web_core(tmp_path: Path) -> Iterator[SimpleNamespace]:
    """The main-window ``core`` with a real web listener at 127.0.0.1 (off until a toggle)."""
    tempspace.configure(tmp_path / "temp")
    listener = WebListener()
    deps = CoreDeps(
        discovery=FakeDiscovery,
        adapter=FakeCastAdapter,
        subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
        web=lambda: listener,
        power=FakePowerAdapter,
    )
    settings = Settings(web_bind="127.0.0.1", web_port=free_port())
    service = CoreService(deps, settings=settings, position_interval=0.0)
    listener.core = service
    service.start()
    yield SimpleNamespace(service=service, listener=listener)
    service.shutdown()


def notice(window: MainWindow) -> QMessageBox:
    assert window.web_notice is not None and window.web_notice.isVisible()
    return window.web_notice


def answer(box: QMessageBox, text: str) -> None:
    next(b for b in box.buttons() if b.text() == text).click()


def turn_on(qtbot: Any, window: MainWindow) -> None:
    with qtbot.waitSignal(window.bridge.settingsChanged, timeout=5000):
        window.web_action.trigger()
        answer(notice(window), "Turn on")


# --- Reconnect banners on a real service core ---


FAST = ReconnectPolicy(first=0.05, maximum=0.2, keep_load=0.3)  # device lost after 0.3 s


SLOW = ReconnectPolicy(first=30.0, maximum=30.0)  # stays "reconnecting" until we say so


def _harness(tmp_path: Path, policy: ReconnectPolicy) -> ServiceCore:
    tempspace.configure(tmp_path / "temp")
    core = ServiceCore(tmp_path, reconnect=policy)
    core.service.start()
    return core


@pytest.fixture
def slow(tmp_path: Path) -> Iterator[ServiceCore]:
    core = _harness(tmp_path, SLOW)
    yield core
    core.service.shutdown()


@pytest.fixture
def fast(tmp_path: Path) -> Iterator[ServiceCore]:
    core = _harness(tmp_path, FAST)
    yield core
    core.service.shutdown()


def _window(qtbot: Any, core: ServiceCore) -> MainWindow:
    bridge = CoreBridge(core.service)
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
        pass
    win = MainWindow(bridge)
    qtbot.addWidget(win)
    win.destroyed.connect(bridge.close)
    return win


def _playing(qtbot: Any, core: ServiceCore) -> MainWindow:
    win = _window(qtbot, core)
    core.connect()
    core.play(media("ext_sub.mp4"))
    qtbot.waitUntil(lambda: win.bridge.snapshot.state is PlayerState.PLAYING, timeout=5000)
    return win


def _shown(win: MainWindow, code: str) -> bool:
    return win.banner.code == code and not win.banner.isHidden()


# --- Resume buttons in the queue rows ---


def _resume_buttons(win: MainWindow) -> list[Any]:
    return [
        win.playlist_view.continue_card.resume_button,
        win.library_view.continue_card.resume_button,
    ]


def _row_play_on(win: MainWindow) -> list[bool]:
    return [v.list.row_delegate.play_enabled for v in (win.playlist_view, win.queue_view)]


# --- Derived view state: snapshots without a window ---


DERIVED_DEV = DeviceSummary("dev-1", "Living Room")


def derived_plan(mode: PlayMode = PlayMode.REMUX) -> PlanInfo:
    video = "h264" if mode is PlayMode.VIDEO_TRANSCODE else "copy"
    audio = "aac" if mode is PlayMode.AUDIO_TRANSCODE else "copy"
    return PlanInfo(PlayPlan(mode, "mp4", 0, 1, video_codec=video, audio_codec=audio))


def derived_snap(
    state: PlayerState = PlayerState.PLAYING,
    *,
    selected: str | None = "dev-1",
    available: tuple[DeviceSummary, ...] = (DERIVED_DEV,),
    with_plan: PlanInfo | None = None,
    current: str | None = "i1",
    subtitle_id: str | None = None,
) -> Snapshot:
    tracks = TrackState(
        available=(
            Track("s:2", TrackKind.SUBTITLE, "subrip"),
            Track("s:3", TrackKind.SUBTITLE, "hdmv_pgs_subtitle", needs_burn_in=True),
        ),
        subtitle_id=subtitle_id,
    )
    entries = (QueueEntry("i1", "One"), QueueEntry("i2", "Two"))
    return Snapshot(
        state=state,
        devices=DeviceState(available, selected),
        plan=with_plan,
        queue=QueueState(entries, current),
        tracks=tracks,
    )


# --- App wiring: service and window ---


def make_service(tmp_path: Path, settings: Settings | None = None) -> CoreService:
    tempspace.configure(tmp_path / "temp")
    deps = CoreDeps(
        discovery=FakeDiscovery,
        adapter=FakeCastAdapter,
        subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
        power=FakePowerAdapter,
    )
    return CoreService(deps, settings=settings or Settings(), position_interval=0.0)


@pytest.fixture
def service(tmp_path: Path) -> Iterator[CoreService]:
    svc = make_service(tmp_path)
    svc.start()
    yield svc
    svc.shutdown()


@pytest.fixture
def app_window(qtbot: Any, service: CoreService) -> Iterator[MainWindow]:
    bridge = CoreBridge(service)
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
        pass
    win = MainWindow(bridge)
    qtbot.addWidget(win)
    yield win
    bridge.close()


def core_error(service: CoreService, code: str) -> None:
    """Raise ``code`` the way the core does: on its thread, through ``_error``."""
    loop = service._loop
    assert loop is not None
    loop.call_soon_threadsafe(service._error, code)


# --- Flatpak portal hint in the settings view ---


PORTAL = "/run/user/1000/doc/a1b2c3d4/Movies"


COMMAND = f"flatpak override --user --filesystem=<folder> {FLATPAK_APP_ID}"


PORTAL_SETTINGS = Settings(temp_dir=PORTAL, web_roots=("/media/plain", PORTAL))


def _view(qtbot: Any) -> Any:
    from chromecastplaylist.ui.settings_view import SettingsView

    view = SettingsView()
    qtbot.addWidget(view)
    return view


@pytest.fixture(params=["light", "dark"])
def each_theme(request: pytest.FixtureRequest) -> Iterator[str]:
    """The app styled light or dark for one test, then back to the unstyled state."""
    from PySide6.QtWidgets import QApplication

    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.theme import apply_theme

    app = QApplication.instance()
    assert isinstance(app, QApplication)
    palette, style = app.palette(), app.style().name()
    apply_theme(app, Theme(request.param))
    yield request.param
    app.setStyleSheet("")
    app.setStyle(style)
    app.setPalette(palette)
