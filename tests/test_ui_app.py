# ruff: noqa: F811
"""M6.2: app startup and shutdown, single instance, ffmpeg modal, error banner/toast texts."""

import gc
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QLockFile, Qt, QThread, QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from chromecastplaylist import app as app_mod
from chromecastplaylist.core import tempspace
from chromecastplaylist.core.cast_adapter import DeviceInfo, DiscoveryKind
from chromecastplaylist.core.commands import (
    Pause,
    Play,
    Reload,
    SelectDevice,
    SetVolume,
    UpdateSettings,
)
from chromecastplaylist.core.errors import (
    FFMPEG_CODES,
    GENERIC_TEXT,
    USER_TEXT,
    ChromecastPlaylistError,
    StoreOpenError,
    user_text,
)
from chromecastplaylist.core.events import (
    DevicesChanged,
    DeviceState,
    DeviceSummary,
    ErrorOccurred,
    Event,
    MediaChanged,
    MediaSummary,
    PlanChanged,
    PlayerState,
    PlaylistsChanged,
    PlaylistsState,
    PositionChanged,
    Progress,
    QueueChanged,
    QueueEntry,
    QueueState,
    SettingsChanged,
    Snapshot,
    StateChanged,
    TracksChanged,
    TrackState,
    VolumeChanged,
    VolumeState,
)
from chromecastplaylist.core.ffmpeg import FfmpegTools
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings, Theme, UiStyle
from chromecastplaylist.core.store import Store
from chromecastplaylist.core.subtitles import SubtitleCache
from chromecastplaylist.ui import main_window as main_window_mod
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.derived import SwitchKind
from chromecastplaylist.ui.ffmpeg_dialog import FfmpegDialog, ToolCheck, check_tools
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.ui.notices import TOAST_CODES, ErrorBanner, error_hint
from chromecastplaylist.ui.single_instance import SingleInstance
from chromecastplaylist.ui.theme import current_style, set_current_style
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.ui import app_window as window  # noqa: F401
from helpers.ui import core_error, make_service, service  # noqa: F401

pytestmark = pytest.mark.gui

TRANSCODE_CODES = ["transcode_filter_missing", "transcode_encoder_missing", "transcode_disk_full"]


# ---- M6.2.4 error texts --------------------------------------------------------------------


@pytest.mark.parametrize("code", TRANSCODE_CODES)
def test_transcode_error_shows_the_shared_text(
    qtbot: Any, service: CoreService, window: MainWindow, code: str
) -> None:
    with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
        core_error(service, code)
    assert window.banner.isVisibleTo(window) and window.banner.code == code
    assert window.banner.message.text() == user_text(code) == USER_TEXT[code]
    assert window.banner.message.text() != GENERIC_TEXT
    window.banner.details_button.click()
    assert window.banner.details.isVisibleTo(window)
    assert window.banner.details.text() == f"Error code: {code}"


def test_disk_full_has_its_hint(window: MainWindow) -> None:
    window.banner.show_error("transcode_disk_full")
    assert window.banner.hint.isVisibleTo(window)
    assert "Settings > Appearance > Advanced" in window.banner.hint.text()
    window.banner.show_error("transcode_filter_missing")
    assert not window.banner.hint.isVisibleTo(window)


def test_unknown_code_shows_the_generic_text(
    qtbot: Any, service: CoreService, window: MainWindow
) -> None:
    with qtbot.waitSignal(window.bridge.errorOccurred, timeout=5000):
        core_error(service, "not_a_code_this_build_knows")
    assert window.banner.message.text() == GENERIC_TEXT


def test_every_known_code_shows_its_text(qtbot: Any, window: MainWindow) -> None:
    for code, text in USER_TEXT.items():
        window._on_error(code, None)
        if code in TOAST_CODES:
            assert window.toast.label.text() == text
        else:
            assert window.banner.code == code and window.banner.message.text() == text


def test_nothing_loaded_is_a_toast_that_hides(qtbot: Any, window: MainWindow) -> None:
    window.show()
    window.toast._timer.setInterval(50)
    window._on_error("nothing_loaded", None)
    assert window.toast.isVisible() and not window.banner.isVisible()
    qtbot.waitUntil(lambda: not window.toast.isVisible(), timeout=2000)


def test_takeover_banner_is_warn_and_dismiss_hides(window: MainWindow) -> None:
    window._on_error("cast_taken_over", None)
    assert window.banner.property("banner") == "warn"
    window._on_error("network_error", None)
    assert window.banner.property("banner") == "danger"
    assert error_hint("network_error") == window.banner.hint.text()
    window.banner.dismiss_button.click()
    assert not window.banner.isVisibleTo(window) and window.banner.code is None


def test_error_banner_never_shows_raw_text(qtbot: Any) -> None:
    banner = ErrorBanner()
    qtbot.addWidget(banner)
    banner.show_error("store_error")
    shown = " ".join((banner.message.text(), banner.hint.text()))
    assert shown == f"{USER_TEXT['store_error']} Your playlists may not be saved."


# ---- window close ---------------------------------------------------------------------------


def test_closing_the_window_quits(monkeypatch: pytest.MonkeyPatch, window: MainWindow) -> None:
    quits: list[bool] = []
    monkeypatch.setattr(main_window_mod.QCoreApplication, "quit", lambda: quits.append(True))
    window.show()
    assert window.close()
    assert quits == [True]


# ---- ffmpeg modal ---------------------------------------------------------------------------


def test_check_tools_names_a_stale_ffmpeg_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # BF11: a deleted configured ffmpeg with nothing on the PATH gets its own code (and modal text).
    monkeypatch.setenv("PATH", str(tmp_path))
    assert check_tools(str(tmp_path / "gone" / "ffmpeg")) == "ffmpeg_path_missing"
    assert check_tools("") == "ffmpeg_missing"
    assert "ffmpeg_path_missing" in FFMPEG_CODES


def test_stale_path_modal_text_names_only_actions_in_the_modal(qtbot: Any) -> None:
    # BF11.2: the modal blocks Settings, so its text offers Choose ffmpeg... and Retry only.
    dialog = FfmpegDialog("ffmpeg_path_missing", "/gone/ffmpeg", check=lambda _p: None)
    qtbot.addWidget(dialog)
    text = dialog.message.text()
    assert text == user_text("ffmpeg_path_missing")
    assert "settings" not in text.lower() and "clear" not in text.lower()
    assert "Choose the ffmpeg file again" in text and "try again" in text
    assert not dialog.choose_button.isHidden() and not dialog.retry_button.isHidden()


def _ffmpeg_on_path(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Good fake ffmpeg and ffprobe (6.1) as the only tools on the PATH."""
    directory.mkdir()
    for tool in ("ffmpeg", "ffprobe"):
        script = directory / tool
        banner = f"{tool} version 6.1 Copyright (c) 2000-2023 the FFmpeg developers\n"
        script.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({banner!r})\n")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory))


@pytest.mark.skipif(os.name != "posix", reason="fake tools are shell-free scripts")
def test_modal_retry_with_a_stale_path_uses_the_path_and_keeps_the_setting(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # BF11: ffmpeg installed after the modal opened; Retry finds it on the PATH, the stale
    # setting is kept as it is (the dialog's ffmpeg_path is unchanged, so nothing is saved).
    stale = str(tmp_path / "gone" / "ffmpeg")
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    dialog = FfmpegDialog(check_tools(stale) or "", stale)
    qtbot.addWidget(dialog)
    assert dialog.message.text() == user_text("ffmpeg_path_missing")
    _ffmpeg_on_path(monkeypatch, tmp_path / "bin")
    dialog.retry_button.click()
    qtbot.waitUntil(lambda: dialog.result() == FfmpegDialog.DialogCode.Accepted)
    assert dialog.ffmpeg_path == stale


@pytest.mark.skipif(os.name != "posix", reason="fake tools are shell-free scripts")
async def test_real_core_tool_lookup_falls_back_from_a_stale_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # BF11: app.make_service's run-time lookup reads the setting and falls back to the PATH;
    # with nothing there it raises ffmpeg_path_missing (the core turns it into an error event).
    from chromecastplaylist.core.errors import FfmpegPathMissingError
    from chromecastplaylist.core.settings import settings_path

    stale = tmp_path / "gone" / "ffmpeg"
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(f'[ffmpeg]\npath = "{stale}"\n')
    service = app_mod.make_service()
    assert service.snapshot().settings.ffmpeg_path == str(stale)
    _ffmpeg_on_path(monkeypatch, tmp_path / "bin")
    tools = await service._get_tools()
    assert tools.ffmpeg == str(tmp_path / "bin" / "ffmpeg")
    service._tools = None  # what an ffmpeg error does: look up again
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    with pytest.raises(FfmpegPathMissingError):
        await service._get_tools()
    assert service.snapshot().settings.ffmpeg_path == str(stale)  # never rewritten


def test_dialog_retry(qtbot: Any) -> None:
    answers = iter(["ffmpeg_too_old", None])
    dialog = FfmpegDialog("ffmpeg_missing", "", check=lambda _p: next(answers))
    qtbot.addWidget(dialog)
    assert dialog.windowTitle() == "ffmpeg is needed"
    assert dialog.message.text() == user_text("ffmpeg_missing")
    dialog.retry_button.click()
    qtbot.waitUntil(lambda: dialog.message.text() == user_text("ffmpeg_too_old"))
    assert dialog.result() == 0 and dialog.retry_button.isEnabled()
    dialog.retry_button.click()
    qtbot.waitUntil(lambda: dialog.result() == FfmpegDialog.DialogCode.Accepted)


def test_dialog_choose(qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    tried: list[str] = []

    def check(path: str) -> str | None:
        tried.append(path)
        return None if path == "/good/ffmpeg" else "ffmpeg_unusable"

    dialog = FfmpegDialog("ffmpeg_missing", "", check=check)
    qtbot.addWidget(dialog)
    picks = iter([("", ""), ("/bad/ffmpeg", ""), ("/good/ffmpeg", "")])
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_k: next(picks))
    dialog.choose_button.click()  # cancelled
    assert tried == [] and dialog.result() == 0
    dialog.choose_button.click()
    qtbot.waitUntil(lambda: dialog.message.text() == user_text("ffmpeg_unusable"))
    assert dialog.ffmpeg_path == ""
    qtbot.waitUntil(dialog.choose_button.isEnabled)
    dialog.choose_button.click()
    qtbot.waitUntil(lambda: dialog.result() == FfmpegDialog.DialogCode.Accepted)
    assert dialog.ffmpeg_path == "/good/ffmpeg"


def test_dialog_quit(qtbot: Any) -> None:
    dialog = FfmpegDialog("ffmpeg_missing", check=lambda _p: None)
    qtbot.addWidget(dialog)
    dialog.quit_button.click()
    assert dialog.result() == FfmpegDialog.DialogCode.Rejected


# ---- DesktopApp start / stop ----------------------------------------------------------------


def test_desktop_app_starts_and_stops(qtbot: Any, qapp: QApplication, tmp_path: Path) -> None:
    desktop = app_mod.DesktopApp(qapp, make_service(tmp_path), check=lambda _p: None)
    desktop.start()
    window = desktop.window
    assert window is not None and window.isVisible()
    assert desktop.scheme in ("light", "dark")
    desktop.stop()
    assert desktop.window is None and desktop.bridge is None
    assert not any(t.name == "core-loop" for t in threading.enumerate())
    desktop.stop()  # idempotent


def test_desktop_app_start_refreshes_a_stale_extension_copy(
    qtbot: Any, qapp: QApplication, tmp_path: Path
) -> None:
    """FT2.9 D1: after an app update the data-dir copy is refreshed at start-up, without
    opening Settings, so "click reload" in the README loads the new extension."""
    from chromecastplaylist.core import paths
    from chromecastplaylist.core.packaging import shipped_extension_dir
    from chromecastplaylist.ui.sidebar import View

    shipped = shipped_extension_dir()
    assert shipped is not None
    stale = paths.data_dir() / "extension" / "popup.js"  # XDG_DATA_HOME is a temp dir in tests
    stale.parent.mkdir(parents=True)
    stale.write_text("// old version")
    desktop = app_mod.DesktopApp(qapp, make_service(tmp_path), check=lambda _p: None)
    desktop.start()
    try:
        qtbot.waitUntil(lambda: stale.read_bytes() == (shipped / "popup.js").read_bytes())
        assert (stale.parent / "manifest.json").is_file()
        assert desktop.window is not None
        assert desktop.window.sidebar.current() is not View.SETTINGS
    finally:
        desktop.stop()


def test_desktop_app_starts_when_the_extension_copy_fails(
    qtbot: Any, qapp: QApplication, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """FT2.9 D1: an unwritable extension folder at start-up does not stop the app; the worker
    thread ends, logs one warning without the path, and the window is up."""
    from chromecastplaylist.core import paths

    blocked = paths.data_dir() / "extension"  # a file where the folder goes: every write fails
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("not a folder")
    caplog.set_level(logging.WARNING, logger="chromecastplaylist.core.packaging")
    desktop = app_mod.DesktopApp(qapp, make_service(tmp_path), check=lambda _p: None)
    desktop.start()
    try:
        assert desktop.window is not None
        qtbot.waitUntil(lambda: not any(t.name == "extension-copy" for t in threading.enumerate()))
        warnings_ = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("could not copy the browser extension" in m for m in warnings_)
        assert not any(str(paths.data_dir()) in m for m in warnings_)
        assert blocked.read_text() == "not a folder"
    finally:
        desktop.stop()
    assert desktop.window is None


def test_theme_follows_the_setting(qtbot: Any, qapp: QApplication, tmp_path: Path) -> None:
    service = make_service(tmp_path, Settings(theme=Theme.DARK))
    desktop = app_mod.DesktopApp(qapp, service, check=lambda _p: None)
    try:
        desktop.start()
        assert desktop.scheme == "dark"
        assert desktop.bridge is not None
        desktop.bridge.dispatch(UpdateSettings(theme=Theme.LIGHT))
        qtbot.waitUntil(lambda: desktop.scheme == "light", timeout=5000)
    finally:
        desktop.stop()


def test_desktop_app_applies_persisted_theme_and_style_once_before_window(
    qtbot: Any, qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_sheet, prev_palette, prev_style = qapp.styleSheet(), qapp.palette(), current_style()
    events: list[tuple[str, Any]] = []
    real_apply = app_mod.apply_theme
    real_window = app_mod.MainWindow

    def spy_apply(app: QApplication, theme: Theme, style: UiStyle = UiStyle.DEFAULT) -> Any:
        events.append(("apply_theme", (theme, style)))
        return real_apply(app, theme, style)

    def spy_window(*args: Any, **kwargs: Any) -> MainWindow:
        events.append(("MainWindow", current_style()))
        return real_window(*args, **kwargs)

    monkeypatch.setattr(app_mod, "apply_theme", spy_apply)
    monkeypatch.setattr(app_mod, "MainWindow", spy_window)

    service = make_service(tmp_path, Settings(theme=Theme.DARK, ui_style=UiStyle.GLASS))
    desktop = app_mod.DesktopApp(qapp, service, check=lambda _p: None)
    try:
        desktop.start()
        assert desktop.scheme == "dark"
        assert desktop._ui_style is UiStyle.GLASS
        assert current_style() is UiStyle.GLASS
        assert events == [
            ("apply_theme", (Theme.DARK, UiStyle.GLASS)),
            ("MainWindow", UiStyle.GLASS),
        ]
    finally:
        desktop.stop()
        set_current_style(prev_style)
        qapp.setPalette(prev_palette)
        qapp.setStyleSheet(prev_sheet)


def test_desktop_app_reapplies_on_ui_style_change_and_system_scheme_preserves_style(
    qtbot: Any, qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_sheet, prev_palette, prev_style = qapp.styleSheet(), qapp.palette(), current_style()
    applied: list[tuple[Theme, UiStyle]] = []
    real_apply = app_mod.apply_theme

    def spy_apply(app: QApplication, theme: Theme, style: UiStyle = UiStyle.DEFAULT) -> Any:
        applied.append((theme, style))
        return real_apply(app, theme, style)

    monkeypatch.setattr(app_mod, "apply_theme", spy_apply)

    service = make_service(tmp_path, Settings(theme=Theme.DARK, ui_style=UiStyle.DEFAULT))
    desktop = app_mod.DesktopApp(qapp, service, check=lambda _p: None)
    try:
        desktop.start()
        assert applied == [(Theme.DARK, UiStyle.DEFAULT)]
        assert desktop.bridge is not None

        # Only ui_style changes (same colour scheme): must re-apply with new style.
        desktop.bridge.dispatch(UpdateSettings(ui_style=UiStyle.GLASS))
        qtbot.waitUntil(lambda: len(applied) == 2, timeout=5000)
        assert applied[-1] == (Theme.DARK, UiStyle.GLASS)
        assert current_style() is UiStyle.GLASS and desktop.scheme == "dark"

        # Unrelated settings change must not redundantly re-apply theme.
        desktop._on_settings(
            Settings(theme=Theme.DARK, ui_style=UiStyle.GLASS, resume_on_play=False)
        )
        assert len(applied) == 2

        # System scheme change is ignored on Dark, and preserves ui_style on System.
        desktop._on_system_scheme(Qt.ColorScheme.Light)
        assert len(applied) == 2

        desktop.bridge.dispatch(UpdateSettings(theme=Theme.SYSTEM))
        qtbot.waitUntil(lambda: len(applied) == 3, timeout=5000)
        assert applied[-1] == (Theme.SYSTEM, UiStyle.GLASS)

        desktop._on_system_scheme(Qt.ColorScheme.Light)
        assert len(applied) == 4
        assert applied[-1] == (Theme.SYSTEM, UiStyle.GLASS)
        assert current_style() is UiStyle.GLASS
    finally:
        desktop.stop()
        set_current_style(prev_style)
        qapp.setPalette(prev_palette)
        qapp.setStyleSheet(prev_sheet)


@pytest.mark.parametrize(("setting", "scheme"), [(Theme.DARK, "dark"), (Theme.LIGHT, "light")])
def test_desktop_app_live_switch_ui_style_via_settings_view_and_reduce_effects(
    qtbot: Any,
    qapp: QApplication,
    tmp_path: Path,
    setting: Theme,
    scheme: str,
) -> None:
    """End-to-end M11.25 verification: real DesktopApp + CoreService + config.toml + SettingsView
    live switching Default -> Glass -> Default inside the same colour scheme with wide/narrow
    sidebar, Overlay NowPlayingPanel, Toast, populated Playlist/Queue rows, and Reduce effects."""
    import tomllib

    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QGraphicsDropShadowEffect

    from chromecastplaylist.core.events import PlaylistInfo
    from chromecastplaylist.core.power import FakePowerAdapter
    from chromecastplaylist.core.settings import load_settings
    from chromecastplaylist.ui.playlist import row_rects
    from chromecastplaylist.ui.settings_view import APPEARANCE_TAB
    from chromecastplaylist.ui.sidebar import View
    from chromecastplaylist.ui.theme.tokens import SCHEMES

    prev_sheet, prev_palette, prev_style = qapp.styleSheet(), qapp.palette(), current_style()
    cfg = tmp_path / "cfg" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    # Start from a legacy [ui] theme-only config.toml (no style key -> UiStyle.DEFAULT).
    cfg.write_text(f'[ui]\ntheme = "{setting.value}"\n', "utf-8")
    tempspace.configure(tmp_path / "temp")

    def build_service() -> CoreService:
        deps = CoreDeps(
            discovery=FakeDiscovery,
            adapter=FakeCastAdapter,
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
            power=FakePowerAdapter,
        )
        return CoreService(deps, settings_file=cfg, position_interval=0.0)

    desktop = app_mod.DesktopApp(qapp, build_service(), check=lambda _p: None)
    restarted: app_mod.DesktopApp | None = None
    try:
        desktop.start()
        win = desktop.window
        assert win is not None and desktop.bridge is not None
        win.set_reduce_effects(False, save=False)
        win.resize(1100, 700)
        QApplication.processEvents()

        # Populate Device, Playlist, Queue, and Playing state so transport & rows are active.
        dev = DeviceSummary("d1", "Living Room TV", "Chromecast Ultra", "cast")
        entries = (
            QueueEntry("i1", "First Episode.mkv", 1200.0),
            QueueEntry("i2", "Second Episode.mkv", 1500.0),
        )
        loop = desktop.service._loop
        assert loop is not None
        loop.call_soon_threadsafe(
            desktop.service._emit,
            DevicesChanged(DeviceState(available=(dev,), selected="d1")),
        )
        loop.call_soon_threadsafe(
            desktop.service._emit,
            PlaylistsChanged(
                PlaylistsState(
                    playlists=(PlaylistInfo("p1", "Main", entries=entries),),
                    active_id="p1",
                )
            ),
        )
        loop.call_soon_threadsafe(
            desktop.service._emit,
            QueueChanged(QueueState(entries=entries, current_item_id="i2")),
        )
        loop.call_soon_threadsafe(desktop.service._emit, StateChanged(PlayerState.PLAYING))
        qtbot.waitUntil(lambda: win.playlist_view.list.model().rowCount() == 2, timeout=5000)
        qtbot.waitUntil(lambda: win.queue_view.list.model().rowCount() == 2, timeout=5000)
        qtbot.waitUntil(lambda: win.player_bar.play_button.isEnabled(), timeout=5000)

        def select_style(target: UiStyle) -> None:
            view = win.settings_view
            idx = view.ui_style.findData(target)
            assert idx >= 0
            view.ui_style.setCurrentIndex(idx)
            view.ui_style.activated.emit(idx)
            qtbot.waitUntil(lambda: current_style() is target, timeout=5000)
            qtbot.wait(30)
            QApplication.processEvents()

        expected_bg = SCHEMES[scheme]["bg"]
        expected_surface = SCHEMES[scheme]["surface"]
        expected_sunk = SCHEMES[scheme]["surface-sunk"]
        play_fx = win.player_bar.play_button.graphicsEffect()
        shuf_fx = win.playlist_view.shuffle_button.graphicsEffect()
        assert isinstance(play_fx, QGraphicsDropShadowEffect)
        assert isinstance(shuf_fx, QGraphicsDropShadowEffect)

        # Open Overlay panel + Toast while in Default (wide 208 px sidebar).
        win.toggle_overlay()
        win.toast.show_message("Live check")
        QApplication.processEvents()
        assert win.sidebar.width() == 208
        assert not win.panel_shadow.isVisible()
        assert not win.toast.shadow.isVisible()
        assert not play_fx.isEnabled() and not shuf_fx.isEnabled()
        bd_def = win.backdrop.grab().toImage()
        assert bd_def.pixelColor(bd_def.width() - 4, 4).name() == expected_bg
        assert win.sidebar.grab().toImage().pixelColor(4, 4).name() == expected_sunk

        # Turn Reduce effects ON in Default, then switch Default -> Glass via SettingsView.ui_style.
        win.sidebar.select(View.SETTINGS)
        win.settings_view.tabs.setCurrentIndex(APPEARANCE_TAB)
        win.set_reduce_effects(True, save=False)
        select_style(UiStyle.GLASS)

        # Glass mesh is active and persisted, while Reduce effects keeps shadows suppressed.
        assert tomllib.loads(cfg.read_text("utf-8")) == {
            "ui": {"theme": setting.value, "style": "glass"}
        }
        bd_glass_reduced = win.backdrop.grab().toImage()
        assert bd_glass_reduced.pixelColor(bd_glass_reduced.width() - 4, 4) != (
            bd_glass_reduced.pixelColor(4, bd_glass_reduced.height() - 4)
        )
        assert not win.panel_shadow.isVisible()
        assert not win.toast.shadow.isVisible()
        assert not play_fx.isEnabled() and not shuf_fx.isEnabled()

        # Turning Reduce effects OFF in Glass immediately restores floating + contact shadows.
        win.set_reduce_effects(False, save=False)
        QApplication.processEvents()
        assert win.panel_shadow.isVisible()
        assert win.toast.shadow.isVisible()
        assert play_fx.isEnabled() and shuf_fx.isEnabled()

        # Check narrow 64 px rail sidebar in Glass, then check Playlist & Queue rows.
        win.resize(800, 560)
        QApplication.processEvents()
        assert win.sidebar.width() == 64
        win.toggle_overlay()  # close overlay to inspect Playlist & Queue rows
        win.sidebar.select(View.PLAYLIST)
        QApplication.processEvents()
        plist = win.playlist_view.list
        rr0 = row_rects(plist.visualRect(plist.model().index(0, 0)))
        row_pt = plist.viewport().mapTo(win, QPoint(rr0.title.right() - 20, rr0.body.center().y()))
        glass_row_px = win.grab().toImage().pixelColor(row_pt)
        assert glass_row_px.name() != expected_surface

        win.sidebar.select(View.QUEUE)
        QApplication.processEvents()
        qlist = win.queue_view.list
        qr0 = row_rects(qlist.visualRect(qlist.model().index(0, 0)))
        q_pt = qlist.viewport().mapTo(win, QPoint(qr0.title.right() - 20, qr0.body.center().y()))
        glass_q_px = win.grab().toImage().pixelColor(q_pt)
        assert glass_q_px.name() != expected_surface

        # Switch back Glass -> Default via SettingsView.ui_style (same colour scheme, narrow rail).
        win.toggle_overlay()
        win.toast.show_message("Back to default")
        win.sidebar.select(View.SETTINGS)
        select_style(UiStyle.DEFAULT)
        assert tomllib.loads(cfg.read_text("utf-8")) == {"ui": {"theme": setting.value}}
        assert not win.panel_shadow.isVisible()
        assert not win.toast.shadow.isVisible()
        assert not play_fx.isEnabled() and not shuf_fx.isEnabled()
        assert win.sidebar.width() == 64
        assert win.sidebar.grab().toImage().pixelColor(4, 4).name() == expected_sunk
        bd_restored = win.backdrop.grab().toImage()
        assert bd_restored.pixelColor(bd_restored.width() - 4, 4).name() == expected_bg

        # Playlist and Queue rows immediately return to flat Default surface.
        win.toggle_overlay()
        win.sidebar.select(View.PLAYLIST)
        QApplication.processEvents()
        assert win.grab().toImage().pixelColor(row_pt).name() == expected_surface
        win.sidebar.select(View.QUEUE)
        QApplication.processEvents()
        assert win.grab().toImage().pixelColor(q_pt).name() == expected_surface

        # Switch to Glass once more, stop, and verify fresh restart loads Glass with synced combo.
        win.sidebar.select(View.SETTINGS)
        select_style(UiStyle.GLASS)
        desktop.stop()
        assert not any(t.name == "core-loop" for t in threading.enumerate())

        loaded = load_settings(cfg).settings
        assert loaded.theme is setting and loaded.ui_style is UiStyle.GLASS
        restarted = app_mod.DesktopApp(qapp, build_service(), check=lambda _p: None)
        restarted.start()
        assert restarted.window is not None
        assert current_style() is UiStyle.GLASS
        assert restarted.window.settings_view.ui_style.currentData() == UiStyle.GLASS
        assert restarted.window.settings_view.theme.currentData() == setting
    finally:
        if restarted is not None:
            restarted.stop()
        if desktop.bridge is not None or desktop.window is not None:
            desktop.stop()
        set_current_style(prev_style)
        qapp.setPalette(prev_palette)
        qapp.setStyleSheet(prev_sheet)


def test_ffmpeg_missing_at_start_opens_the_modal_and_quit_quits(
    qtbot: Any, qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quits: list[bool] = []
    monkeypatch.setattr(QApplication, "quit", lambda *_a: quits.append(True))
    desktop = app_mod.DesktopApp(qapp, make_service(tmp_path), check=lambda _p: "ffmpeg_missing")
    desktop.start()  # the window first; the check result comes through the event loop
    assert desktop.window is not None and desktop.window.isVisible()
    qtbot.waitUntil(lambda: desktop.modal is not None)
    modal = desktop.modal
    assert modal is not None and modal.code == "ffmpeg_missing" and modal.isVisible()
    assert modal.parent() is desktop.window
    modal.quit_button.click()
    assert quits == [True] and desktop.modal is None
    desktop.stop()
    assert not any(t.name == "core-loop" for t in threading.enumerate())


def test_ffmpeg_chosen_in_the_modal_is_saved(
    qtbot: Any, qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ffmpeg = tmp_path / "bin" / "ffmpeg"
    ffmpeg.parent.mkdir()
    ffmpeg.write_text("#!/bin/sh\n")
    ffmpeg.chmod(0o700)

    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(ffmpeg), ""))
    service = make_service(tmp_path)
    desktop = app_mod.DesktopApp(
        qapp, service, check=lambda p: None if p == str(ffmpeg) else "ffmpeg_missing"
    )
    try:
        desktop.start()
        qtbot.waitUntil(lambda: desktop.modal is not None)
        assert desktop.modal is not None
        desktop.modal.choose_button.click()
        qtbot.waitUntil(lambda: service.snapshot().settings.ffmpeg_path == str(ffmpeg))
        assert desktop.modal is None
    finally:
        desktop.stop()


def test_core_start_failure_is_raised(qapp: QApplication, tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")

    folder = tmp_path / "a-folder"  # not a database file: the store cannot open
    folder.mkdir()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, store=lambda: Store(folder)),
        settings=Settings(),
    )
    desktop = app_mod.DesktopApp(qapp, service, check=lambda _p: None)
    with pytest.raises(ChromecastPlaylistError):  # run() shows user_text(code) for it
        desktop.start()
    assert desktop.window is None
    desktop.stop()


# ---- run(): single instance and fatal start errors -----------------------------------------


@pytest.fixture
def quit_flag(qapp: QApplication) -> Iterator[None]:
    yield
    qapp.setQuitOnLastWindowClosed(True)


def test_second_launch_exits_and_raises_the_first(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quit_flag: None
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    first = SingleInstance(app_mod.ensure_dir(app_mod.data_dir()))
    assert first.acquire()
    started: list[bool] = []
    monkeypatch.setattr(app_mod, "make_service", lambda: started.append(True))
    try:
        with qtbot.waitSignal(first.activated, timeout=5000):
            assert app_mod._run_ui() == app_mod.EXIT_OK
        assert started == []  # no second core
    finally:
        first.release()


def test_lock_is_free_again_after_release(qtbot: Any, tmp_path: Path) -> None:
    one = SingleInstance(tmp_path)
    assert one.acquire()
    one.release()
    two = SingleInstance(tmp_path)
    assert two.acquire()
    two.release()


def test_socket_name_has_no_path(tmp_path: Path) -> None:
    name = SingleInstance(tmp_path).name
    assert name.startswith("chromecastplaylist-") and str(tmp_path) not in name


def test_fatal_start_error_shows_the_shared_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quit_flag: None
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _p, _t, text: shown.append(text))

    def fail() -> CoreService:
        raise StoreOpenError("raw sqlite text /home/user/secret")

    monkeypatch.setattr(app_mod, "make_service", fail)
    assert app_mod._run_ui() == app_mod.EXIT_ERROR
    assert shown == [user_text("store_open_failed")]
    again = SingleInstance(app_mod.data_dir())  # the lock was released
    assert again.acquire()
    again.release()


# ---- M9.7.2 application icon ---------------------------------------------------------------


def test_window_icon_is_the_app_icon_at_every_size(window: MainWindow) -> None:
    sizes = {s.width() for s in window.windowIcon().availableSizes()}
    assert {16, 24, 32, 48, 64, 128, 256, 512, 1024} <= sizes


# ----------------------------------------------------------------------
# M6.2: Qt bridge (``ui/bridge.py``) against a real ``CoreService`` with ``FakeCastAdapter``.


class Core:
    def __init__(self, tmp_path: Path) -> None:
        self.adapter = FakeCastAdapter()
        self.discovery = FakeDiscovery()
        deps = CoreDeps(
            discovery=lambda: self.discovery,
            adapter=lambda: self.adapter,
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
        )
        self.service = CoreService(deps, settings=Settings(), position_interval=0.0)

    def on_loop(self, fn: Callable[..., object], *args: Any) -> None:
        loop = self.service._loop
        assert loop is not None
        loop.call_soon_threadsafe(fn, *args)

    def emit(self, event: Event) -> None:
        """Publish ``event`` from the core thread, as the core does."""
        self.on_loop(self.service._emit, event)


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
        pass  # queued: only delivered once the wait runs the event loop
    yield b
    b.close()


def device_info(name: str = "Living Room") -> DeviceInfo:
    return DeviceInfo(str(uuid.uuid4()), name, "127.0.0.1", 8009, "Chromecast", "cast")


def test_first_callback_replaces_the_snapshot(qtbot: Any, core: Core) -> None:
    got: list[Snapshot] = []
    b = CoreBridge(core.service)
    b.snapshotReplaced.connect(got.append)
    qtbot.waitUntil(lambda: len(got) == 1, timeout=5000)
    assert got[0] == core.service.snapshot() == b.snapshot
    b.close()


SECTION_CASES: list[tuple[Event, str, str]] = [
    (StateChanged(PlayerState.IDLE), "stateChanged", "state"),
    (PositionChanged(Progress(12.5, 60.0)), "progressChanged", "progress"),
    (
        DevicesChanged(DeviceState((DeviceSummary("d1", "TV"),), "d1")),
        "devicesChanged",
        "devices",
    ),
    (VolumeChanged(VolumeState(0.4, True)), "volumeChanged", "volume"),
    (QueueChanged(QueueState((QueueEntry("i1", "One"),), "i1")), "queueChanged", "queue"),
    (PlaylistsChanged(PlaylistsState((), None)), "playlistsChanged", "playlists"),
    (PlanChanged(None), "planChanged", "plan"),
    (TracksChanged(TrackState(subtitle_delay_ms=250)), "tracksChanged", "tracks"),
    (SettingsChanged(Settings(theme=Theme.DARK)), "settingsChanged", "settings"),
]


@pytest.mark.parametrize(("event", "signal", "section"), SECTION_CASES)
def test_section_event_emits_its_signal_on_the_main_thread(
    qtbot: Any, core: Core, bridge: CoreBridge, event: Event, signal: str, section: str
) -> None:
    threads: list[QThread] = []
    getattr(bridge, signal).connect(lambda _v: threads.append(QThread.currentThread()))
    with qtbot.waitSignal(getattr(bridge, signal), timeout=5000) as blocker:
        core.emit(event)
    assert blocker.args == [getattr(event, section)]
    assert threads == [QApplication.instance().thread()]  # type: ignore[union-attr]
    assert getattr(bridge.snapshot, section) == getattr(event, section)


def test_each_signal_name_of_the_spec_exists() -> None:
    names = {s for _, s, _ in SECTION_CASES} | {"snapshotReplaced", "errorOccurred", "mediaChanged"}
    assert all(hasattr(CoreBridge, n) for n in names) and len(names) == 12


def test_bridge_media_changed_signal_and_snapshot(
    qtbot: Any, core: Core, bridge: CoreBridge
) -> None:
    summary = MediaSummary("matroska", 1024, duration=120.0, chapter_count=3)
    threads: list[QThread] = []
    bridge.mediaChanged.connect(lambda _v: threads.append(QThread.currentThread()))
    with qtbot.waitSignal(bridge.mediaChanged, timeout=5000) as blocker:
        core.emit(MediaChanged(summary))
    assert blocker.args == [summary]
    assert bridge.snapshot.media == summary
    with qtbot.waitSignal(bridge.mediaChanged, timeout=5000) as blocker:
        core.emit(MediaChanged(None))
    assert blocker.args == [None]
    assert bridge.snapshot.media is None
    assert threads == [QApplication.instance().thread()] * 2  # type: ignore[union-attr]


def test_snapshot_event_replaces_everything(qtbot: Any, core: Core, bridge: CoreBridge) -> None:
    other = Snapshot(state=PlayerState.PAUSED, volume=VolumeState(0.1))
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000) as blocker:
        core.emit(other)
    assert blocker.args == [other] and bridge.snapshot == other


def test_error_signal_carries_code_and_item(qtbot: Any, core: Core, bridge: CoreBridge) -> None:
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000) as blocker:
        core.emit(ErrorOccurred("transcode_disk_full", "item-7"))
    assert blocker.args == ["transcode_disk_full", "item-7", False]
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000) as blocker:
        core.emit(ErrorOccurred("network_error"))
    assert blocker.args == ["network_error", None, False]
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000) as blocker:
        core.emit(ErrorOccurred("media_not_found", "item-8", skipped=True))
    assert blocker.args == ["media_not_found", "item-8", True]


def test_real_core_errors_reach_the_bridge(qtbot: Any, core: Core, bridge: CoreBridge) -> None:
    with qtbot.waitSignal(bridge.errorOccurred, timeout=5000) as blocker:
        assert bridge.dispatch(Play())  # empty queue
    assert blocker.args == ["nothing_loaded", None, False]


def test_events_arrive_in_core_order(qtbot: Any, core: Core, bridge: CoreBridge) -> None:
    got: list[float] = []
    bridge.progressChanged.connect(lambda p: got.append(p.position))
    for n in range(200):
        core.emit(PositionChanged(Progress(float(n))))
    qtbot.waitUntil(lambda: len(got) == 200, timeout=5000)
    assert got == [float(n) for n in range(200)]


def test_discovery_and_select_device_end_to_end(qtbot: Any, core: Core, bridge: CoreBridge) -> None:
    info = device_info()
    with qtbot.waitSignal(
        bridge.devicesChanged,
        timeout=5000,
        check_params_cb=lambda d: any(s.uuid == info.uuid for s in d.available),
    ):
        core.discovery.announce(DiscoveryKind.ADDED, info)
    assert bridge.dispatch(SelectDevice(info.uuid))
    qtbot.waitUntil(
        lambda: (
            bridge.snapshot.devices.selected == info.uuid
            and bridge.snapshot.state is PlayerState.IDLE
        ),
        timeout=5000,
    )
    with qtbot.waitSignal(bridge.volumeChanged, timeout=5000):
        bridge.dispatch(SetVolume(0.3))
    assert bridge.snapshot.volume.level == pytest.approx(0.3)


def test_dispatch_records_the_switch(core: Core, bridge: CoreBridge) -> None:
    bridge.dispatch(Reload())
    assert bridge.memory.switch is SwitchKind.RELOAD


def test_dispatch_after_shutdown_is_false(core: Core, bridge: CoreBridge) -> None:
    bridge.close()
    core.service.shutdown()
    assert bridge.dispatch(Pause()) is False


@pytest.mark.qt_log_level_fail("WARNING")
@pytest.mark.filterwarnings("error")
def test_shutdown_without_warnings(
    qtbot: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path)
    harness.service.start()
    b = CoreBridge(harness.service)
    with qtbot.waitSignal(b.snapshotReplaced, timeout=5000):
        pass
    info = device_info()
    harness.discovery.announce(DiscoveryKind.ADDED, info)
    qtbot.waitUntil(lambda: bool(b.snapshot.devices.available), timeout=5000)
    b.dispatch(SelectDevice(info.uuid))
    qtbot.waitUntil(lambda: b.snapshot.state is PlayerState.IDLE, timeout=5000)
    with caplog.at_level(logging.WARNING), warnings.catch_warnings():
        warnings.simplefilter("error")
        b.close()
        b.close()  # idempotent
        harness.service.shutdown()
        qtbot.wait(50)  # let anything still queued run
        b.deleteLater()
        qtbot.wait(10)
        gc.collect()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert not any(t.name == "core-loop" for t in threading.enumerate())


def test_no_events_after_close(qtbot: Any, core: Core, bridge: CoreBridge) -> None:
    got: list[object] = []
    bridge.close()
    bridge.stateChanged.connect(got.append)
    qtbot.wait(50)  # the unsubscribe runs on the core thread
    core.emit(StateChanged(PlayerState.PAUSED))
    qtbot.wait(100)
    assert got == []


# ----------------------------------------------------------------------
# M6.11: run-time ffmpeg errors open the modal, the ffmpeg check runs off the GUI thread,
# SIGINT / SIGTERM quit the app through the normal shutdown path.

TESTS = Path(__file__).parent


@pytest.fixture
def quits(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    seen: list[bool] = []
    monkeypatch.setattr(QApplication, "quit", lambda *_a: seen.append(True))
    return seen


@pytest.fixture
def desktop(qtbot: Any, qapp: QApplication, tmp_path: Path) -> Iterator[app_mod.DesktopApp]:
    """Started, ffmpeg fine at start (no modal)."""
    checks: list[str] = []

    def check(path: str) -> str | None:
        checks.append(path)
        return None

    app = app_mod.DesktopApp(qapp, make_service(tmp_path), check=check)
    app.start()
    qtbot.waitUntil(lambda: checks == [""])
    yield app
    app.stop()


def service_of(desktop: app_mod.DesktopApp) -> CoreService:
    return desktop.service


# ---- M6.11.2 the check runs off the GUI thread -----------------------------------------


def test_tool_check_runs_on_a_worker_and_answers_on_the_gui_thread(qtbot: Any) -> None:
    threads: list[threading.Thread] = []

    def check(_path: str) -> str | None:
        threads.append(threading.current_thread())
        return "ffmpeg_too_old"

    runner = ToolCheck(check)
    answered: list[tuple[str, str | None, threading.Thread]] = []
    runner.done.connect(lambda p, c: answered.append((p, c, threading.current_thread())))
    with qtbot.waitSignal(runner.done, timeout=5000):
        runner.start("/x/ffmpeg")
    assert threads[0] is not threading.main_thread()
    assert answered == [("/x/ffmpeg", "ffmpeg_too_old", threading.main_thread())]


def test_a_failing_check_answers_ffmpeg_unavailable(qtbot: Any) -> None:
    def check(_path: str) -> str | None:
        raise OSError("boom /secret/path")

    runner = ToolCheck(check)
    with qtbot.waitSignal(runner.done, timeout=5000) as blocker:
        runner.start("")
    assert blocker.args == ["", "ffmpeg_unavailable"]


def test_tool_check_deleted_before_the_answer_is_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    crashes: list[Any] = []
    monkeypatch.setattr(threading, "excepthook", crashes.append)

    def check(_path: str) -> str | None:
        release.wait(5)
        return None

    runner = ToolCheck(check)
    runner.start("")
    thread = next(t for t in threading.enumerate() if t.name == "ffmpeg-check")
    shiboken6.delete(runner)
    release.set()
    thread.join(5)
    assert not thread.is_alive() and crashes == []


def test_slow_check_keeps_the_gui_responsive_and_buttons_disabled(qtbot: Any) -> None:
    release = threading.Event()

    def check(_path: str) -> str | None:
        release.wait(10)  # like a tool that hangs on -version
        return None

    dialog = FfmpegDialog("ffmpeg_missing", "", check=check)
    qtbot.addWidget(dialog)
    started = time.monotonic()
    dialog.retry_button.click()
    assert time.monotonic() - started < 1.0  # the click returned at once
    assert dialog.checking
    assert not dialog.retry_button.isEnabled() and not dialog.choose_button.isEnabled()
    assert dialog.quit_button.isEnabled()
    ticks: list[int] = []
    QTimer.singleShot(0, lambda: ticks.append(1))
    qtbot.waitUntil(lambda: ticks == [1])  # the event loop runs during the check
    dialog.retry_button.click()  # disabled: no second check
    release.set()
    qtbot.waitUntil(lambda: dialog.result() == FfmpegDialog.DialogCode.Accepted)


def test_result_after_quit_is_ignored(qtbot: Any) -> None:
    release = threading.Event()

    def check(_path: str) -> str | None:
        release.wait(10)
        return None

    dialog = FfmpegDialog("ffmpeg_missing", "", check=check)
    qtbot.addWidget(dialog)
    dialog.retry_button.click()
    dialog.quit_button.click()
    assert dialog.result() == FfmpegDialog.DialogCode.Rejected
    release.set()
    qtbot.wait(200)
    assert dialog.result() == FfmpegDialog.DialogCode.Rejected


def test_shortcut_comment_is_gone() -> None:
    source = (TESTS.parent / "src/chromecastplaylist/ui/ffmpeg_dialog.py").read_text()
    assert "shortcut:" not in source


def test_start_check_does_not_run_on_the_gui_thread(
    qtbot: Any, qapp: QApplication, tmp_path: Path
) -> None:
    threads: list[threading.Thread] = []
    release = threading.Event()

    def check(_path: str) -> str | None:
        threads.append(threading.current_thread())
        release.wait(10)
        return None

    desktop = app_mod.DesktopApp(qapp, make_service(tmp_path), check=check)
    try:
        started = time.monotonic()
        desktop.start()
        assert time.monotonic() - started < 5.0
        assert desktop.window is not None and desktop.window.isVisible()
        qtbot.waitUntil(lambda: len(threads) == 1)
        assert threads[0] is not threading.main_thread()
        release.set()
        qtbot.wait(100)
        assert desktop.modal is None
    finally:
        release.set()
        desktop.stop()


def test_start_check_answer_after_stop_is_ignored(
    qtbot: Any, qapp: QApplication, tmp_path: Path
) -> None:
    release = threading.Event()

    def check(_path: str) -> str | None:
        release.wait(10)
        return "ffmpeg_missing"

    desktop = app_mod.DesktopApp(qapp, make_service(tmp_path), check=check)
    desktop.start()
    desktop.stop()
    release.set()
    qtbot.wait(200)
    assert desktop.modal is None


# ---- M6.11.1 run-time ffmpeg errors open the modal -------------------------------------


@pytest.mark.parametrize("code", sorted(FFMPEG_CODES))
def test_runtime_ffmpeg_error_opens_the_modal_and_the_banner(
    qtbot: Any, desktop: app_mod.DesktopApp, code: str
) -> None:
    core_error(service_of(desktop), code)
    qtbot.waitUntil(lambda: desktop.modal is not None)
    modal = desktop.modal
    assert modal is not None and modal.isVisible() and modal.parent() is desktop.window
    assert modal.message.text() == user_text(code)
    assert desktop.window is not None and desktop.window.banner.code == code


def test_other_errors_open_no_modal(qtbot: Any, desktop: app_mod.DesktopApp) -> None:
    window = desktop.window
    assert window is not None
    for code in ("transcode_failed", "ffmpeg_path_invalid", "media_not_found"):
        core_error(service_of(desktop), code)
        qtbot.waitUntil(lambda c=code: window.banner.code == c or window.banner.code is None)
    qtbot.wait(100)
    assert desktop.modal is None


def test_second_ffmpeg_error_keeps_one_modal(qtbot: Any, desktop: app_mod.DesktopApp) -> None:
    core_error(service_of(desktop), "ffmpeg_missing")
    qtbot.waitUntil(lambda: desktop.modal is not None)
    first = desktop.modal
    core_error(service_of(desktop), "ffmpeg_unusable")
    assert desktop.window is not None
    qtbot.waitUntil(
        lambda: desktop.window is not None and desktop.window.banner.code == "ffmpeg_unusable"
    )
    assert desktop.modal is first
    modals = [w for w in desktop.window.findChildren(FfmpegDialog) if w.isVisible()]
    assert modals == [first]


def test_runtime_modal_quit_quits(
    qtbot: Any, desktop: app_mod.DesktopApp, quits: list[bool]
) -> None:
    core_error(service_of(desktop), "ffmpeg_missing")
    qtbot.waitUntil(lambda: desktop.modal is not None)
    assert desktop.modal is not None
    desktop.modal.reject()  # Esc / the title bar's close act as Quit
    assert quits == [True] and desktop.modal is None


def test_runtime_modal_choose_saves_the_path_and_clears_the_banner(
    qtbot: Any,
    desktop: app_mod.DesktopApp,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    quits: list[bool],
) -> None:
    ffmpeg = tmp_path / "bin" / "ffmpeg"
    ffmpeg.parent.mkdir()
    ffmpeg.write_text("#!/bin/sh\n")
    ffmpeg.chmod(0o700)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(ffmpeg), ""))
    core_error(service_of(desktop), "ffmpeg_missing")
    qtbot.waitUntil(lambda: desktop.modal is not None)
    assert desktop.modal is not None and desktop.window is not None
    desktop.modal.choose_button.click()
    qtbot.waitUntil(lambda: service_of(desktop).snapshot().settings.ffmpeg_path == str(ffmpeg))
    assert desktop.modal is None and desktop.window.banner.code is None and quits == []
    core_error(service_of(desktop), "ffmpeg_too_old")  # a later error opens a new modal
    qtbot.waitUntil(lambda: desktop.modal is not None)
    assert desktop.modal is not None and desktop.modal.ffmpeg_path == str(ffmpeg)


def test_runtime_modal_retry_same_path_saves_nothing(
    qtbot: Any, desktop: app_mod.DesktopApp, quits: list[bool]
) -> None:
    service = service_of(desktop)
    core_error(service, "ffmpeg_missing")
    qtbot.waitUntil(lambda: desktop.modal is not None)
    assert desktop.modal is not None
    desktop.modal.retry_button.click()
    qtbot.waitUntil(lambda: desktop.modal is None)
    assert quits == [] and service.snapshot().settings.ffmpeg_path == ""


# ---- core: a cached tool lookup is dropped when ffmpeg breaks or its path changes ------


async def test_core_looks_tools_up_again_after_an_ffmpeg_error_or_a_path_change(
    tmp_path: Path,
) -> None:
    from chromecastplaylist.core.commands import UpdateSettings
    from chromecastplaylist.core.service import CoreDeps
    from chromecastplaylist.core.settings import Settings
    from chromecastplaylist.core.subtitles import SubtitleCache
    from fake_cast import FakeCastAdapter, FakeDiscovery

    lookups: list[int] = []

    async def tools() -> FfmpegTools:
        lookups.append(1)
        return FfmpegTools(ffmpeg="/f", ffprobe="/p", version="7.0", release=(7, 0))

    deps = CoreDeps(
        discovery=FakeDiscovery,
        adapter=FakeCastAdapter,
        tools=tools,
        subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
    )
    service = CoreService(deps, settings=Settings())
    await service._get_tools()
    await service._get_tools()
    assert len(lookups) == 1  # cached
    service._error("transcode_failed")
    await service._get_tools()
    assert len(lookups) == 1  # other errors keep the cache
    service._error("ffmpeg_missing")
    await service._get_tools()
    assert len(lookups) == 2
    await service._update_settings(UpdateSettings(theme=Settings().theme))
    await service._get_tools()
    assert len(lookups) == 2  # unchanged path keeps the cache
    exe = tmp_path / "ffmpeg"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o700)
    await service._update_settings(UpdateSettings(ffmpeg_path=str(exe)))
    await service._get_tools()
    assert len(lookups) == 3


# ---- M6.11.3 SIGINT / SIGTERM ------------------------------------------------------------

CHILD = r"""
import logging, os, signal, sys, threading
from pathlib import Path
sys.path.insert(0, sys.argv[1])
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s: %(message)s")
from chromecastplaylist import app as app_mod
from helpers.ui import make_service

tmp = Path(sys.argv[2])
sigs = [getattr(signal, name) for name in sys.argv[3].split(",")]
stopped = []
def service():
    svc = make_service(tmp)
    real = svc.shutdown
    def shutdown(*a, **k):
        stopped.append(1)
        return real(*a, **k)
    svc.shutdown = shutdown
    return svc
app_mod.make_service = service
real_start = app_mod.DesktopApp.start
def start(self):
    real_start(self)
    def send():  # from another thread: the GUI thread sits idle in Qt's loop
        for sig in sigs:
            threading.Event().wait(1.0)
            os.kill(os.getpid(), sig)
    threading.Thread(target=send, daemon=True).start()
if sys.argv[4:] == ["early"]:  # the signal arrives during start, before Qt's loop runs
    def start(self):
        os.kill(os.getpid(), sigs[0])
        real_start(self)
app_mod.DesktopApp.start = start
code = app_mod._run_ui()
print(f"exit={code} stopped={len(stopped)} sigint={signal.getsignal(signal.SIGINT)!r}", flush=True)
print(f"lock={(app_mod.data_dir() / 'instance.lock').exists()}", flush=True)
"""


def _run_child(
    tmp_path: Path, signals: str, sigint: Any, *extra: str
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "QT_QPA_PLATFORM": "offscreen",
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }

    def preexec() -> None:
        signal.signal(signal.SIGINT, sigint)  # pytest in a background job passes SIG_IGN on

    return subprocess.run(
        [sys.executable, "-c", CHILD, str(TESTS), str(tmp_path), signals, *extra],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        preexec_fn=preexec,
        check=False,
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.parametrize(("name", "sig"), [("SIGINT", "SIGINT"), ("SIGTERM", "SIGTERM")])
def test_signal_quits_through_the_normal_shutdown(tmp_path: Path, name: str, sig: str) -> None:
    result = _run_child(tmp_path, sig, signal.SIG_DFL)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "exit=0 stopped=1" in result.stdout and "lock=False" in result.stdout
    assert f"{name} received, quitting" in result.stderr
    assert "core stopped" in result.stderr
    assert "default_int_handler" in result.stdout  # the handler is put back after the loop


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_sigterm_during_start_quits_and_releases_the_lock(tmp_path: Path) -> None:
    result = _run_child(tmp_path, "SIGTERM", signal.SIG_DFL, "early")
    assert result.returncode == 0, result.stderr[-2000:]
    assert "SIGTERM received, quitting" in result.stderr
    assert "exit=0 stopped=1" in result.stdout and "lock=False" in result.stdout


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_ignored_sigint_stays_ignored(tmp_path: Path) -> None:
    result = _run_child(tmp_path, "SIGINT,SIGTERM", signal.SIG_IGN)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "SIGINT received" not in result.stderr
    assert "SIGTERM received, quitting" in result.stderr
    assert "exit=0 stopped=1" in result.stdout and "Handlers.SIG_IGN" in result.stdout


BARE = r"""
import os, signal, sys, threading
from PySide6.QtWidgets import QApplication
from chromecastplaylist.app import QuitOnSignals
app = QApplication([])
def send():
    threading.Event().wait(1.0)
    os.kill(os.getpid(), signal.SIGTERM)
threading.Thread(target=send, daemon=True).start()
with QuitOnSignals(app):
    print("exit", app.exec(), flush=True)
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_signal_wakes_an_idle_event_loop() -> None:
    """No timers, no other events: only the wakeup fd lets the Python handler run (without it
    this child hangs until the timeout)."""
    result = subprocess.run(
        [sys.executable, "-c", BARE],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0 and "exit 0" in result.stdout, result.stderr[-2000:]


# ----------------------------------------------------------------------
# M6.2 tester break-its: stale lock, dialog close vs quit, burst order, bridge deleted early.


@pytest.fixture
def plain_service(tmp_path: Path) -> Iterator[CoreService]:
    tempspace.configure(tmp_path / "temp")
    deps = CoreDeps(
        discovery=FakeDiscovery,
        adapter=FakeCastAdapter,
        subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
    )
    svc = CoreService(deps, settings=Settings(), position_interval=0.0)
    svc.start()
    yield svc
    svc.shutdown()


def _hold_lock(lock: Path) -> subprocess.Popen[str]:
    """A child that holds ``lock`` like the app does, but has no single-instance socket."""
    code = (
        "import sys,time;from PySide6.QtCore import QLockFile;"
        "l=QLockFile(sys.argv[1]);l.setStaleLockTime(0);assert l.tryLock(0);"
        "print('held',flush=True);time.sleep(60)"
    )
    p = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdout=subprocess.PIPE, text=True)
    assert p.stdout is not None and p.stdout.readline().strip() == "held"
    return p


def test_lock_of_a_killed_process_is_taken_over(qapp: QApplication, tmp_path: Path) -> None:
    p = _hold_lock(tmp_path / "instance.lock")
    try:
        first = SingleInstance(tmp_path)
        assert not first.acquire()  # live holder: refused even without an answer (native lock)
        assert (tmp_path / "instance.lock").exists()
        p.kill()
        p.wait()
        second = SingleInstance(tmp_path)
        assert second.acquire()
        second.release()
    finally:
        p.kill()
        p.wait()


def test_lock_with_a_reused_live_pid_and_no_answer_is_taken_over(
    qapp: QApplication, tmp_path: Path
) -> None:
    """M11.35: in Flatpak the dead holder's PID is alive again (another process), so Qt keeps
    the lock; no socket answers, so the lock is removed and taken."""
    lock = tmp_path / "instance.lock"
    p = _hold_lock(lock)
    p.kill()
    p.wait()
    lines = lock.read_text().split("\n")
    lines[0] = str(os.getpid())  # a live process that is not the app
    lock.write_text("\n".join(lines))
    probe = QLockFile(str(lock))
    probe.setStaleLockTime(0)
    assert not probe.tryLock(0)  # Qt alone sees a live holder
    one = SingleInstance(tmp_path)
    assert one.acquire()
    two = SingleInstance(tmp_path)
    assert not two.acquire()  # the taken-over lock holds; ``one`` answers
    one.release()
    assert not lock.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX processes")
def test_lock_naming_a_live_foreign_process_is_taken_over(
    qapp: QApplication, tmp_path: Path
) -> None:
    """The lock names a live process that is not the app at all (``sleep``), with the app's
    executable name, as after a PID reuse: no answer, so the lock is taken."""
    lock = tmp_path / "instance.lock"
    other = subprocess.Popen(["sleep", "60"])
    try:
        lock.write_text(f"{other.pid}\n{Path(sys.executable).name}\n{os.uname().nodename}\n")
        one = SingleInstance(tmp_path)
        assert one.acquire()
        one.release()
        assert not lock.exists()
    finally:
        other.kill()
        other.wait()


@pytest.mark.parametrize("content", [b"", b"not a pid\n", b"-5\nx\ny\n", bytes(range(256))])
def test_lock_with_garbage_content_does_not_block(
    qapp: QApplication, tmp_path: Path, content: bytes
) -> None:
    (tmp_path / "instance.lock").write_bytes(content)
    one = SingleInstance(tmp_path)
    assert one.acquire()
    one.release()


def test_silent_holder_in_the_same_process_still_blocks(qapp: QApplication, tmp_path: Path) -> None:
    """A live holder whose socket is gone keeps its native lock, so no takeover happens."""
    one = SingleInstance(tmp_path)
    assert one.acquire()
    one._server.close()  # type: ignore[union-attr]
    one._server = None
    two = SingleInstance(tmp_path)
    try:
        assert not two.acquire()
        assert (tmp_path / "instance.lock").exists()
    finally:
        one.release()
    assert not (tmp_path / "instance.lock").exists()


def test_closing_a_dialog_does_not_quit(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, plain_service: CoreService
) -> None:
    quits: list[bool] = []
    monkeypatch.setattr(main_window_mod.QCoreApplication, "quit", lambda: quits.append(True))
    bridge = CoreBridge(plain_service)
    win = MainWindow(bridge)
    qtbot.addWidget(win)
    win.hide()  # tray-hidden state
    dialog = FfmpegDialog("ffmpeg_missing", "", check=lambda _p: None)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.close()
    dialog.reject()
    assert quits == []
    bridge.close()


def test_burst_keeps_order_on_main_thread(qtbot: Any, plain_service: CoreService) -> None:
    bridge = CoreBridge(plain_service)
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
        pass
    seen: list[tuple[int, bool]] = []
    main = QThread.currentThread()

    def on(ev: object) -> None:
        seen.append((len(seen), QThread.currentThread() == main))

    bridge.settingsChanged.connect(on)
    loop = plain_service._loop
    assert loop is not None
    base = Settings()

    n = 300
    done = threading.Event()

    def burst() -> None:
        for _i in range(n):
            plain_service._emit(SettingsChanged(base))
        done.set()

    loop.call_soon_threadsafe(burst)
    qtbot.waitUntil(lambda: len(seen) >= n, timeout=5000)
    assert done.is_set()
    assert all(m for _, m in seen)
    bridge.close()


def test_bridge_deleted_before_shutdown_is_quiet(
    qtbot: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tempspace.configure(tmp_path / "temp")
    deps = CoreDeps(
        discovery=FakeDiscovery,
        adapter=FakeCastAdapter,
        subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
    )
    svc = CoreService(deps, settings=Settings(), position_interval=0.0)
    svc.start()
    held = [CoreBridge(svc)]
    qtbot.waitUntil(lambda: svc._loop is not None and bool(held and held[0].snapshot), timeout=5000)
    loop = svc._loop
    assert loop is not None
    for _ in range(50):
        loop.call_soon_threadsafe(svc._emit, SettingsChanged(Settings()))
    held[0].deleteLater()
    QCoreApplication.sendPostedEvents(None, 0)
    held.clear()
    svc.shutdown()
    qtbot.wait(50)
    assert not [r for r in caplog.records if "already deleted" in r.getMessage()]
    assert not [t for t in threading.enumerate() if t.name.startswith("core-loop")]
