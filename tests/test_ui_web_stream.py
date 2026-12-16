"""FT2.6 desktop UI tests (pytest-qt, offscreen): Web stream view, player bar, Now Playing,
Queue/Playlist isolation, Settings > Web stream > Playback, error banner actions, themes & narrow.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from chromecastplaylist.core.commands import (
    CancelWebStreamWait,
    ClearWebStream,
    PlayWebEpisode,
    PlayWebStream,
    ShowEpisodeTab,
    UpdateSettings,
)
from chromecastplaylist.core.events import (
    AudioSummary,
    DeviceState,
    DeviceSummary,
    ExtensionStatus,
    MediaSummary,
    PlanInfo,
    PlaybackSource,
    PlayerState,
    PlaylistInfo,
    PlaylistsState,
    Progress,
    QueueEntry,
    QueueState,
    Snapshot,
    SwitchStep,
    Track,
    TrackKind,
    TrackState,
    VideoSummary,
    WebSourceSummary,
    WebStreamEpisode,
    WebStreamExtension,
    WebStreamPhase,
    WebStreamState,
    WebStreamSummary,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.settings import Settings, UiStyle
from chromecastplaylist.core.webstream import CapturedImage, poster_shift
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.derived import UiMemory
from chromecastplaylist.ui.main_window import MainWindow
from chromecastplaylist.ui.notices import TOAST_CODES, Target, error_actions, settings_field
from chromecastplaylist.ui.player import NowPlayingView, PlayerBar, controls
from chromecastplaylist.ui.playlist import Density
from chromecastplaylist.ui.queue import QueueView
from chromecastplaylist.ui.settings_view import WEB_STREAM_TAB, SettingsView
from chromecastplaylist.ui.sidebar import View
from chromecastplaylist.ui.theme import apply_theme
from chromecastplaylist.ui.theme.tokens import MIN_WINDOW
from chromecastplaylist.ui.web_stream import (
    POSTER_SIZE,
    PosterWidget,
    WebStreamView,
    extension_status_display,
    format_episode_line,
    format_primary_action,
    format_remaining,
    format_sent_age,
    format_subtitles_chip,
    is_safe_http_url,
)
from helpers.ui import Core  # type: ignore[import-not-found]


def _make_png(width: int, height: int, rgb: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    img = QImage(width, height, QImage.Format.Format_RGBA8888)
    from PySide6.QtGui import QColor

    img.fill(QColor(*rgb))
    from PySide6.QtCore import QBuffer, QIODevice

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data().data())


def _device_state(selected: str | None = "dev-1") -> DeviceState:
    return DeviceState(
        available=(DeviceSummary("dev-1", "Living Room TV", "Chromecast", "cast"),),
        selected=selected,
    )


def _sample_summary(
    *,
    resume_position: float | None = None,
    watched: bool = False,
    has_poster: bool = False,
    has_favicon: bool = False,
) -> WebStreamSummary:
    return WebStreamSummary(
        domain="streamsite.example",
        title="Starfall Academy",
        season=1,
        episode=7,
        episode_title="The Quiet Comet",
        audio_label="Sub",
        server_label="HD-1",
        height=1080,
        subtitle_languages=("en", "fr", "es"),
        subtitle_count=3,
        sent_at=1_700_000_000.0,
        page_key="a" * 32,
        duration=1440.0,
        resume_position=resume_position,
        watched=watched,
        has_poster=has_poster,
        has_favicon=has_favicon,
    )


def _sample_episodes() -> tuple[WebStreamEpisode, ...]:
    return (
        WebStreamEpisode(number=1, label="1", title="Arrival", watched=True),
        WebStreamEpisode(
            number=6,
            label="6",
            title="Drift",
            resume_fraction=0.45,
            remaining_s=792.0,
        ),
        WebStreamEpisode(number=7, label="7", title="The Quiet Comet", current=True),
        WebStreamEpisode(number=8, label="8", title="Eclipse Drill"),
        WebStreamEpisode(number=9, label="9", title="Orbit", opened=True),
    )


def _remux_plan() -> PlanInfo:
    return PlanInfo.of(
        PlayPlan(
            mode=PlayMode.REMUX,
            container="mp4",
            video_index=0,
            audio_index=1,
            video_codec="copy",
            audio_codec="copy",
            reasons=("web_stream_relay",),
        )
    )


# ---- pure formatters ------------------------------------------------------------------------


def test_pure_formatters() -> None:
    assert extension_status_display(WebStreamExtension(ExtensionStatus.CONNECTED, "Brave")) == (
        "ok",
        "Brave connected",
    )
    assert extension_status_display(WebStreamExtension(ExtensionStatus.OFF, "Brave")) == (
        "warn",
        "Send to app is off in Brave",
    )
    assert extension_status_display(WebStreamExtension(ExtensionStatus.DISCONNECTED, "Brave")) == (
        "warn",
        "Browser not connected",
    )
    assert extension_status_display(WebStreamExtension(ExtensionStatus.UNAVAILABLE, None)) == (
        "danger",
        "Browser connection unavailable",
    )
    assert extension_status_display(WebStreamExtension(ExtensionStatus.NOT_CONNECTED, None)) == (
        "text-muted",
        "No browser connected",
    )
    assert format_sent_age(1000.0, 1020.0) == "Just now"
    assert format_sent_age(1000.0, 1300.0) == "5 min ago"
    assert format_sent_age(1000.0, 8200.0) == "2 hr ago"
    assert format_sent_age(1000.0, 200_000.0) == "2 d ago"
    assert format_episode_line(_sample_summary()) == "Season 1 · Episode 7 · The Quiet Comet"
    assert format_subtitles_chip(("en", "fr", "es"), 3) == "Subtitles: English +2"
    assert format_subtitles_chip(("en",), 1) == "Subtitles: English"
    assert format_subtitles_chip((), 0) is None
    assert format_primary_action(_sample_summary(resume_position=751.0), resume_on_play=True) == (
        "Resume from 12:31",
        True,
    )
    assert format_primary_action(_sample_summary(resume_position=751.0), resume_on_play=False) == (
        "Play",
        False,
    )
    assert format_primary_action(_sample_summary(watched=True), resume_on_play=True) == (
        "Play again",
        False,
    )
    assert format_remaining(720.0) == "12 min left"
    assert is_safe_http_url("https://streamsite.example/ep/7")
    assert is_safe_http_url("http://streamsite.example/ep/7")
    assert not is_safe_http_url("javascript:alert(1)")
    assert not is_safe_http_url("file:///etc/passwd")
    assert not is_safe_http_url(None)


def test_error_banner_actions_and_toast_codes() -> None:
    assert "webstream_no_next" in TOAST_CODES
    assert settings_field("webstream_not_connected") == "extension_status"
    actions = error_actions("webstream_not_connected", None, "dev-1")
    assert [(a.label, a.intent) for a in actions] == [("Set up...", Target.SETTINGS)]
    for code in ("webstream_expired", "webstream_relay_failed", "webstream_no_video"):
        retry = error_actions(code, None, "dev-1")
        assert [(a.label, a.intent) for a in retry] == [("Try again", PlayWebStream())]


# ---- view states (W0a through W10) ----------------------------------------------------------


def test_web_stream_view_all_states(qtbot: Any) -> None:
    sent: list[object] = []
    view = WebStreamView(
        url_provider=lambda i: f"https://streamsite.example/ep/{i if i is not None else 7}",
        clock=lambda: 1_700_000_120.0,
    )
    qtbot.addWidget(view)
    view.commandRequested.connect(sent.append)
    view.show()

    # W0a: not connected
    view.show_state(Snapshot())
    assert view.body.currentWidget() is view.empty_page
    assert view.empty_title.text() == "No web stream to play"
    assert view.ext_status.text() == "No browser connected"
    assert not view.setup_button.isHidden()
    assert not view.act_clear.isEnabled()

    # W0b: connected, no stream
    view.show_state(
        Snapshot(
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                phase=WebStreamPhase.IDLE,
            )
        )
    )
    assert view.body.currentWidget() is view.empty_page
    assert view.empty_title.text() == "No web stream to play"
    assert view.setup_button.isHidden()
    assert view.ext_status.text() == "Brave connected"

    # W1: ready with resume + no device -> disabled with tooltip
    ws_ready = WebStreamState(
        extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
        stream=_sample_summary(resume_position=751.0),
        episodes=_sample_episodes(),
        up_next=8,
        up_next_index=3,
        phase=WebStreamPhase.READY,
    )
    view.show_state(Snapshot(devices=_device_state(selected=None), web_stream=ws_ready))
    assert view.body.currentWidget() is view.active_page
    assert not view.play_button.isEnabled()
    assert view.play_button.toolTip() == "Choose a device first"
    assert view.play_button.text() == "Resume from 12:31"
    assert view.resume_caption.text() == "Stopped at 12:31"
    assert view.episodes_meta.text() == "5 · 1 watched"

    # W1 with device connected -> enabled, clicking emits PlayWebStream(resume=True)
    view.show_state(Snapshot(state=PlayerState.IDLE, devices=_device_state(), web_stream=ws_ready))
    assert view.play_button.isEnabled()
    view.play_button.click()
    assert sent[-1] == PlayWebStream(resume=True)

    # Autoplay switch toggles UpdateSettings(web_stream_auto_next=False)
    view.autoplay_switch.click()
    assert sent[-1] == UpdateSettings(web_stream_auto_next=False)

    # Clear menu action emits ClearWebStream
    assert view.act_clear.isEnabled()
    view.act_clear.trigger()
    assert sent[-1] == ClearWebStream()

    # W2: loading
    view.show_state(
        Snapshot(
            state=PlayerState.LOADING,
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=ws_ready.extension,
                stream=_sample_summary(),
                episodes=_sample_episodes(),
                up_next=8,
                up_next_index=3,
                phase=WebStreamPhase.LOADING,
                current_source=PlaybackSource.WEB_STREAM,
                playing_title="Starfall Academy · S1 E7",
            ),
        )
    )
    assert not view.status_row_widget.isHidden()
    assert "Living Room TV" in view.status_text.text()
    assert not view.act_clear.isEnabled()

    # W3: playing + ModeBadge
    view.show_state(
        Snapshot(
            state=PlayerState.PLAYING,
            devices=_device_state(),
            plan=_remux_plan(),
            web_stream=WebStreamState(
                extension=ws_ready.extension,
                stream=_sample_summary(),
                episodes=_sample_episodes(),
                up_next=8,
                up_next_index=3,
                phase=WebStreamPhase.PLAYING,
                current_source=PlaybackSource.WEB_STREAM,
                playing_title="Starfall Academy · S1 E7",
            ),
        )
    )
    assert view.status_text.text() == "Playing on Living Room TV"
    assert view.mode_badge.mode is PlayMode.REMUX
    assert not view.mode_badge.isHidden()

    # W8: refreshing + Cancel emits CancelWebStreamWait
    view.show_state(
        Snapshot(
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=ws_ready.extension,
                stream=_sample_summary(),
                phase=WebStreamPhase.REFRESHING,
                current_source=PlaybackSource.WEB_STREAM,
            ),
        )
    )
    assert view.status_text.text() == "Refreshing the stream..."
    assert not view.status_cancel.isHidden()
    view.status_cancel.click()
    assert sent[-1] == CancelWebStreamWait()

    # W4, W5, W6, W6b, W7 notices
    for phase, expected_title in (
        (WebStreamPhase.SWITCHING, "Loading episode 8"),
        (WebStreamPhase.NEEDS_CLICK, "Press play in your browser"),
        (WebStreamPhase.NEEDS_BROWSER, "Open your browser"),
        (WebStreamPhase.NEEDS_TAB, "Show the episode tab in your browser"),
        (WebStreamPhase.NEEDS_PICK, "Pick the next episode in your browser"),
    ):
        view.show_state(
            Snapshot(
                devices=_device_state(),
                web_stream=WebStreamState(
                    extension=ws_ready.extension,
                    stream=_sample_summary(),
                    phase=phase,
                    target_episode=8,
                ),
            )
        )
        assert not view.notice_box.isHidden()
        assert view.notice_title.text() == expected_title

    # W7 no episode list footer + W10 last episode footer
    view.show_state(
        Snapshot(
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=ws_ready.extension,
                stream=_sample_summary(watched=True),
                episodes=(),
                phase=WebStreamPhase.READY,
            ),
        )
    )
    assert view.episodes_box.isHidden()
    assert view.autoplay_switch.isHidden()
    assert "No episode list on this page" in view.up_next_label.text()
    assert view.play_button.text() == "Play again"

    view.show_state(
        Snapshot(
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=ws_ready.extension,
                stream=_sample_summary(watched=True),
                episodes=(WebStreamEpisode(number=12, label="12", title="Finale", current=True),),
                up_next=None,
                up_next_index=None,
                phase=WebStreamPhase.READY,
            ),
        )
    )
    assert view.up_next_label.text() == "Last episode in the list"


# ---- poster, episode list, themes, narrow ---------------------------------------------------


def test_poster_widget_portrait_wide_default_and_themes(qtbot: Any) -> None:
    assert poster_shift("Starfall Academy") == poster_shift("  starfall   academy ")
    poster = PosterWidget()
    qtbot.addWidget(poster)
    poster.show()
    assert (poster.width(), poster.height()) == POSTER_SIZE[False]
    assert poster.accessibleName() == ""

    # Default poster (no image)
    poster.set_content(
        title="Starfall Academy", domain="streamsite.example", poster=None, favicon=None
    )
    pix_default = poster.grab()
    assert not pix_default.isNull()

    # Portrait image
    portrait = CapturedImage("image/png", _make_png(60, 90), 60, 90, "og")
    poster.set_content(
        title="Starfall Academy", domain="streamsite.example", poster=portrait, favicon=None
    )
    assert not poster.grab().isNull()

    # Wide image (blurred fill + contain)
    wide = CapturedImage("image/png", _make_png(160, 90), 160, 90, "og")
    poster.set_content(
        title="Starfall Academy", domain="streamsite.example", poster=wide, favicon=None
    )
    assert not poster.grab().isNull()

    # Narrow size
    poster.set_narrow(True)
    assert (poster.width(), poster.height()) == POSTER_SIZE[True]


def test_episode_list_density_reduce_effects_accessibility_and_context_menu(qtbot: Any) -> None:
    copied: list[object] = []
    view = WebStreamView(
        url_provider=lambda i: f"https://streamsite.example/ep/{i}" if i is not None else None
    )
    qtbot.addWidget(view)
    view.copyPageRequested.connect(copied.append)
    view.show_state(
        Snapshot(
            state=PlayerState.PLAYING,
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                episodes=_sample_episodes(),
                up_next=8,
                up_next_index=3,
                phase=WebStreamPhase.PLAYING,
                current_source=PlaybackSource.WEB_STREAM,
                playing_title="Starfall Academy · S1 E7",
            ),
        )
    )
    view.show()

    model = view.episode_model
    assert model.rowCount() == 5
    assert "Watched" in str(model.data(model.index(0), Qt.ItemDataRole.AccessibleTextRole))
    assert "13 min left" in str(model.data(model.index(1), Qt.ItemDataRole.AccessibleTextRole))
    assert "Playing" in str(model.data(model.index(2), Qt.ItemDataRole.AccessibleTextRole))
    assert "Up next" in str(model.data(model.index(3), Qt.ItemDataRole.AccessibleTextRole))
    assert "Opened" in str(model.data(model.index(4), Qt.ItemDataRole.AccessibleTextRole))

    for density in (Density.COMPACT, Density.STANDARD, Density.COMFORTABLE):
        view.set_density(density)
        view.episode_list.grab()
    view.set_reduce_effects(True)
    view.episode_list.grab()

    # Context menu (FT2.7 adds "Play episode" first)
    view._open_episode_menu(1, view.mapToGlobal(QPoint(10, 10)))
    assert view._episode_menu is not None
    actions = view._episode_menu.actions()
    assert [a.text() for a in actions] == [
        "Play episode",
        "Open episode page",
        "Copy page address",
    ]
    assert actions[0].isEnabled()
    actions[2].trigger()
    assert copied == [1]


# ---- player bar, Now Playing SOURCE, Queue isolation, Settings > Web stream -----------------


def test_player_bar_now_playing_source_and_queue_isolation(qtbot: Any) -> None:
    snap = Snapshot(
        state=PlayerState.PLAYING,
        devices=_device_state(),
        plan=_remux_plan(),
        progress=Progress(120.0, 1440.0),
        queue=QueueState((QueueEntry("q1", "Local Movie.mkv", 3600.0),), current_item_id="q1"),
        playlists=PlaylistsState(
            (PlaylistInfo("p1", "Queue", (QueueEntry("q1", "Local Movie.mkv", 3600.0),)),),
            active_id="p1",
        ),
        tracks=TrackState(
            (
                Track("a:1", TrackKind.AUDIO, "aac", "ja", channels=2),
                Track("x:0", TrackKind.SUBTITLE, "vtt", "en", title="English", external=True),
            ),
            audio_id="a:1",
            subtitle_id="x:0",
        ),
        media=MediaSummary(
            container="hls",
            size=0,
            duration=1440.0,
            video=VideoSummary("h264", 1920, 1080, fps=24.0),
            audio=AudioSummary("aac", 2, language="ja"),
            source=WebSourceSummary("streamsite.example", "HD-1", "Brave"),
        ),
        web_stream=WebStreamState(
            extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
            stream=_sample_summary(),
            phase=WebStreamPhase.PLAYING,
            current_source=PlaybackSource.WEB_STREAM,
            playing_title="Starfall Academy · S1 E7",
        ),
    )

    c = controls(snap, UiMemory(), 0.0)
    assert c.play is True
    assert c.transport is False
    assert c.playlist is False

    bar = PlayerBar()
    qtbot.addWidget(bar)
    bar.show_state(snap, UiMemory(), 0.0)
    assert bar.title.full_text == "Starfall Academy · S1 E7"
    assert not bar.shuffle_button.isEnabled()
    assert not bar.repeat_button.isEnabled()
    assert bar.shuffle_button.toolTip() == "Not used for web streams"
    assert bar.repeat_button.toolTip() == "Not used for web streams"
    assert not bar.next_button.isEnabled()
    assert not bar.previous_button.isEnabled()

    # Refreshing shows "Switching..." in player bar
    refreshing = Snapshot(
        state=PlayerState.IDLE,
        devices=_device_state(),
        web_stream=WebStreamState(
            extension=snap.web_stream.extension,
            stream=_sample_summary(),
            phase=WebStreamPhase.REFRESHING,
            current_source=PlaybackSource.WEB_STREAM,
            playing_title="Starfall Academy · S1 E7",
        ),
    )
    bar.show_state(refreshing, UiMemory(), 0.0)
    assert bar.status.text() == "Switching..."

    # Now Playing shows SOURCE section instead of FILE
    panel = NowPlayingView()
    qtbot.addWidget(panel)
    panel.show_state(snap, UiMemory(), 0.0)
    assert panel.title.full_text == "Starfall Academy · S1 E7"
    assert panel.file_section.heading_label.text() == "SOURCE"
    assert panel.file_container_row.key_label.text() == "Site"
    assert panel.file_container_value.full_text == "streamsite.example"
    assert panel.file_length_row.key_label.text() == "Server"
    assert panel.file_length_value.full_text == "HD-1"
    assert panel.file_chapters_row.key_label.text() == "Sent from"
    assert panel.file_chapters_value.full_text == "Brave"

    # Queue view shows no current row while web stream plays
    queue = QueueView()
    qtbot.addWidget(queue)
    queue.show_state(snap)
    assert queue.model.current_id is None


def test_settings_web_stream_autostart_toggle(qtbot: Any) -> None:
    sent: list[object] = []
    view = SettingsView()
    qtbot.addWidget(view)
    view.commandRequested.connect(sent.append)
    assert view.tab_of["web_stream_autostart"] == WEB_STREAM_TAB
    view.show_settings(Settings(web_stream_autostart=True))
    assert view.web_autostart.isChecked()
    view.web_autostart.click()
    assert sent == [UpdateSettings(web_stream_autostart=False)]


def test_main_window_sidebar_shortcut_w11_toast_themes_and_narrow(
    qtbot: Any, tmp_path: Path
) -> None:
    core = Core(tmp_path)
    core.service.start()
    bridge = CoreBridge(core.service)
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
        pass
    win = MainWindow(bridge, QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat))
    qtbot.addWidget(win)
    win.show()
    try:
        # Sidebar order: Playlist, Queue, Library, Web stream, Devices, Settings
        views = list(win.sidebar.buttons.keys())
        assert views == [
            View.PLAYLIST,
            View.QUEUE,
            View.LIBRARY,
            View.WEB_STREAM,
            View.DEVICES,
            View.SETTINGS,
        ]
        assert win.sidebar.buttons[View.WEB_STREAM].text() == "Web stream"
        win.sidebar.select(View.WEB_STREAM)
        assert win.stack.currentWidget() is win.web_stream_view

        # W11 toast when new stream arrives while busy
        bridge.snapshot = Snapshot(
            state=PlayerState.PLAYING,
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                phase=WebStreamPhase.READY,
                current_source=PlaybackSource.WEB_STREAM,
                playing_title="Older Show · S1 E1",
            ),
        )
        win._on_web_stream_changed(bridge.snapshot.web_stream)
        assert "New web stream: Starfall Academy" in win.toast.label.text()

        # Narrow window (800x600): icon-only Open page button, min window preserved
        win.resize(800, 600)
        qtbot.wait(20)
        assert win.minimumWidth() <= MIN_WINDOW[0]
        assert win.web_stream_view.narrow is True
        assert win.web_stream_view.open_page_button.text() == ""

        # Theme smoke test: Default + Glass, Light + Dark
        app = QApplication.instance()
        assert isinstance(app, QApplication)
        for style in (UiStyle.DEFAULT, UiStyle.GLASS):
            for scheme in ("dark", "light"):
                apply_theme(app, scheme, style=style)
                win.web_stream_view.grab()
    finally:
        bridge.close()
        core.service.shutdown()


def test_now_playing_switches_source_back_to_file_and_unsafe_urls_ignored(
    qtbot: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    # 1) NowPlayingView switches SOURCE -> FILE when returning to local playback
    web_snap = Snapshot(
        state=PlayerState.PLAYING,
        devices=_device_state(),
        plan=_remux_plan(),
        media=MediaSummary(
            container="hls",
            size=0,
            duration=1440.0,
            video=VideoSummary("h264", 1920, 1080, fps=24.0),
            audio=AudioSummary("aac", 2, language="ja"),
            source=WebSourceSummary("streamsite.example", "HD-1", "Brave"),
        ),
        web_stream=WebStreamState(
            extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
            stream=_sample_summary(),
            phase=WebStreamPhase.PLAYING,
            current_source=PlaybackSource.WEB_STREAM,
            playing_title="Starfall Academy · S1 E7",
        ),
    )
    local_snap = Snapshot(
        state=PlayerState.PLAYING,
        devices=_device_state(),
        plan=_remux_plan(),
        queue=QueueState((QueueEntry("q1", "Local Movie.mkv", 3600.0),), current_item_id="q1"),
        playlists=PlaylistsState(
            (PlaylistInfo("p1", "Queue", (QueueEntry("q1", "Local Movie.mkv", 3600.0),)),),
            active_id="p1",
        ),
        media=MediaSummary(
            container="matroska",
            size=1024 * 1024,
            duration=3600.0,
            chapter_count=5,
            video=VideoSummary("h264", 1920, 1080, fps=24.0),
            audio=AudioSummary("aac", 2, language="en"),
            source=None,
        ),
        web_stream=WebStreamState(
            extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
            stream=_sample_summary(),
            phase=WebStreamPhase.READY,
            current_source=PlaybackSource.QUEUE,
            playing_title=None,
        ),
    )
    panel = NowPlayingView()
    qtbot.addWidget(panel)
    panel.show_state(web_snap, UiMemory(), 0.0)
    assert panel.file_section.heading_label.text() == "SOURCE"
    assert panel.file_container_row.key_label.text() == "Site"

    panel.show_state(local_snap, UiMemory(), 0.0)
    assert panel.file_section.heading_label.text() == "FILE"
    assert panel.file_container_row.key_label.text() == "Container"
    assert panel.file_length_row.key_label.text() == "Length"
    assert panel.file_chapters_row.key_label.text() == "Chapters"

    # 2) MainWindow W11 keeps old playing_title in PlayerBar, ignores javascript:/file: URLs,
    #    and clears PlaylistView current row during web playback
    core = Core(tmp_path)
    core.service.start()
    bridge = CoreBridge(core.service)
    with qtbot.waitSignal(bridge.snapshotReplaced, timeout=5000):
        pass
    win = MainWindow(bridge, QSettings(str(tmp_path / "ui2.ini"), QSettings.Format.IniFormat))
    qtbot.addWidget(win)
    win.show()
    try:
        opened: list[str] = []
        from PySide6.QtGui import QDesktopServices

        monkeypatch.setattr(QDesktopServices, "openUrl", lambda u: opened.append(u.toString()))
        QApplication.clipboard().setText("unchanged")

        for bad in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,hi"):
            monkeypatch.setattr(bridge, "web_stream_page_url", lambda _i=None, u=bad: u)
            win._open_web_page(None)
            win._copy_web_page(None)
        assert opened == []
        assert QApplication.clipboard().text() == "unchanged"

        # W11: old playing_title stays in PlayerBar while card switches to new stream
        bridge.snapshot = Snapshot(
            state=PlayerState.PLAYING,
            devices=_device_state(),
            plan=_remux_plan(),
            queue=local_snap.queue,
            playlists=local_snap.playlists,
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                phase=WebStreamPhase.READY,
                current_source=PlaybackSource.WEB_STREAM,
                playing_title="Older Show · S1 E1",
            ),
        )
        win._on_web_stream_changed(bridge.snapshot.web_stream)
        assert win.player_bar.title.full_text == "Older Show · S1 E1"
        assert win.web_stream_view.stream_title.full_text == "Starfall Academy"
        assert win.playlist_view.model.current_id is None
        assert win.queue_view.model.current_id is None

        # Switching back to local restores PlaylistView current row
        bridge.snapshot = local_snap
        win._render_views()
        assert win.playlist_view.model.current_id == "q1"
        assert win.queue_view.model.current_id == "q1"
    finally:
        bridge.close()
        core.service.shutdown()


def test_episode_list_keyboard_menu_key(qtbot: Any) -> None:
    view = WebStreamView(url_provider=lambda i: f"https://streamsite.example/ep/{i}")
    qtbot.addWidget(view)
    view.show_state(
        Snapshot(
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                episodes=_sample_episodes(),
                up_next=8,
                up_next_index=3,
                phase=WebStreamPhase.READY,
            ),
        )
    )
    view.show()
    view.episode_list.setCurrentIndex(view.episode_model.index(2))
    qtbot.keyClick(view.episode_list, Qt.Key.Key_Menu)
    assert view._episode_menu is not None
    assert [a.text() for a in view._episode_menu.actions()] == [
        "Play episode",
        "Open episode page",
        "Copy page address",
    ]


def test_d5_opened_row_eye_icon_and_poster_aspect_ratio_rule(qtbot: Any, monkeypatch: Any) -> None:
    """D5 regression: Opened rows draw the eye icon (not colour alone) and PosterWidget uses cover
    only for portrait 0.58 <= aspect <= 0.76 (square, wide, and very tall use blurred fill)."""
    import chromecastplaylist.ui.web_stream as ws_mod

    # 1) Opened row draws the "eye" icon with text-secondary tone
    drawn_icons: list[tuple[str, str]] = []
    real_icon = ws_mod.icon

    def spy_icon(name: str, tone: str, size: int = 16) -> Any:
        drawn_icons.append((name, tone))
        return real_icon(name, tone, size)

    monkeypatch.setattr(ws_mod, "icon", spy_icon)
    view = WebStreamView()
    qtbot.addWidget(view)
    view.show_state(
        Snapshot(
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                episodes=(WebStreamEpisode(number=9, label="9", title="Orbit", opened=True),),
                phase=WebStreamPhase.READY,
            ),
        )
    )
    view.show()
    view.episode_list.grab()
    assert ("eye", "text-secondary") in drawn_icons

    # 2) PosterWidget aspect ratio: solid white images distinguish cover vs blurred-fill+scrim.
    poster = PosterWidget()
    qtbot.addWidget(poster)
    poster.show()

    def _render(w: int, h: int) -> QImage:
        img = CapturedImage("image/png", _make_png(w, h, (255, 255, 255)), w, h, "og")
        poster.set_content(title="Show", domain="streamsite.example", poster=img, favicon=None)
        return poster.grab().toImage()

    # Portrait 2:3 (aspect 0.667 in [0.58, 0.76]) -> cover: top edge & centre both bright white.
    img_portrait = _render(60, 90)
    assert img_portrait.pixelColor(44, 6).red() > 240
    assert img_portrait.pixelColor(44, 66).red() > 240

    # Square 1:1 (aspect 1.0, outside [0.58, 0.76]) -> blurred fill: top dimmed, centre white.
    img_square = _render(100, 100)
    assert img_square.pixelColor(44, 6).red() < 200
    assert img_square.pixelColor(44, 66).red() > 240

    # Wide 16:9 (aspect 1.778) -> blurred fill + scrim: top dimmed, centre white.
    img_wide = _render(160, 90)
    assert img_wide.pixelColor(44, 6).red() < 200
    assert img_wide.pixelColor(44, 66).red() > 240

    # Very tall 1:3 (aspect 0.333 < 0.58) -> blurred fill + scrim: left edge dimmed, centre white.
    img_tall = _render(40, 120)
    assert img_tall.pixelColor(6, 66).red() < 200
    assert img_tall.pixelColor(44, 66).red() > 240

    # Exact [0.58, 0.76] boundary values: inside -> cover, just outside -> blurred fill + scrim.
    for w, h in ((58, 100), (76, 100)):
        img_in = _render(w, h)
        assert img_in.pixelColor(44, 6).red() > 240
        assert img_in.pixelColor(6, 66).red() > 240
    assert _render(57, 100).pixelColor(6, 66).red() < 200
    assert _render(77, 100).pixelColor(44, 6).red() < 200

    # 3) _render_extension uses dot-hollow ONLY for NOT_CONNECTED and dot for the other 4 states.
    set_dots: list[tuple[str, str]] = []
    real_set_icon = ws_mod.set_icon

    def spy_set_icon(label: Any, name: str, tone: str, size: int) -> None:
        if label is view.ext_dot:
            set_dots.append((name, tone))
        real_set_icon(label, name, tone, size)

    monkeypatch.setattr(ws_mod, "set_icon", spy_set_icon)
    for ext, expected in (
        (WebStreamExtension(ExtensionStatus.NOT_CONNECTED), ("dot-hollow", "text-muted")),
        (WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"), ("dot", "ok")),
        (WebStreamExtension(ExtensionStatus.OFF, "Brave"), ("dot", "warn")),
        (WebStreamExtension(ExtensionStatus.DISCONNECTED, "Brave"), ("dot", "warn")),
        (WebStreamExtension(ExtensionStatus.UNAVAILABLE), ("dot", "danger")),
    ):
        set_dots.clear()
        view._render_extension(ext)
        assert set_dots == [expected]


def test_ft27_w4_steps_w5_show_tab_row_activation_settings_and_player_bar(qtbot: Any) -> None:
    """FT2.7 desktop UI: W4 3-step indicator, W5/W6b Show tab, row activate, Settings, PlayerBar."""
    sent: list[object] = []
    view = WebStreamView(
        url_provider=lambda i: f"https://streamsite.example/ep/{i}" if i is not None else None
    )
    qtbot.addWidget(view)
    view.commandRequested.connect(sent.append)
    view.show()

    eps = (
        WebStreamEpisode(1, "1", "Arrival", current=False, watched=True),
        WebStreamEpisode(7, "7", "The Quiet Comet", current=False, watched=True),
        WebStreamEpisode(8, "8", "Eclipse Drill", current=True),
        WebStreamEpisode(9, "9", "Horizon", current=False),
    )

    # W4 SWITCHING: 3-step horizontal progress, target episode line, show_tab copy toggle
    view.show_state(
        Snapshot(
            devices=_device_state(),
            settings=Settings(web_stream_show_tab=True),
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                episodes=eps,
                up_next=9,
                up_next_index=3,
                phase=WebStreamPhase.SWITCHING,
                target_episode=8,
                switch_step=SwitchStep.CAPTURING,
                current_source=PlaybackSource.WEB_STREAM,
                playing_title="Starfall Academy · S1 E7",
            ),
        )
    )
    assert view.notice_box.isVisible()
    assert view.steps_widget.isVisible()
    assert not view.show_tab_button.isVisible()
    assert "Episode 8" in view.episode_line.text()
    assert "Eclipse Drill" in view.episode_line.text()
    assert view._switch_step_labels[1].property("role") == "body-strong"
    assert view._switch_step_lines[0].property("wsStepLine") == "done"
    assert view._switch_step_lines[1].property("wsStepLine") == "open"
    assert "goes back to the tab you were on" in view.notice_body.text()

    # With web_stream_show_tab=False, notice body says keep the tab open
    view.show_state(
        Snapshot(
            devices=_device_state(),
            settings=Settings(web_stream_show_tab=False),
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                episodes=eps,
                phase=WebStreamPhase.SWITCHING,
                target_episode=8,
                switch_step=SwitchStep.STARTING,
                current_source=PlaybackSource.WEB_STREAM,
            ),
        )
    )
    assert "Keep the episode tab open" in view.notice_body.text()
    assert view._switch_step_lines[1].property("wsStepLine") == "done"

    # W5 NEEDS_CLICK & W6b NEEDS_TAB: Show the episode tab button emits ShowEpisodeTab()
    for phase in (WebStreamPhase.NEEDS_CLICK, WebStreamPhase.NEEDS_TAB):
        sent.clear()
        view.show_state(
            Snapshot(
                devices=_device_state(),
                web_stream=WebStreamState(
                    extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                    stream=_sample_summary(),
                    episodes=eps,
                    phase=phase,
                    target_episode=8,
                    current_source=PlaybackSource.WEB_STREAM,
                ),
            )
        )
        assert not view.steps_widget.isVisible()
        assert view.show_tab_button.isVisible()
        view.show_tab_button.click()
        assert sent == [ShowEpisodeTab()]

    # Episode row activation (Enter & double-click & menu "Play episode") + playing-row guard
    sent.clear()
    view.show_state(
        Snapshot(
            state=PlayerState.PLAYING,
            devices=_device_state(),
            web_stream=WebStreamState(
                extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
                stream=_sample_summary(),
                episodes=eps,
                up_next=9,
                up_next_index=3,
                phase=WebStreamPhase.PLAYING,
                current_source=PlaybackSource.WEB_STREAM,
                playing_title="Starfall Academy · S1 E8",
            ),
        )
    )
    # Current playing row (index 2): double-click / Enter does nothing, Play episode disabled
    view.episode_list.setCurrentIndex(view.episode_model.index(2))
    qtbot.keyClick(view.episode_list, Qt.Key.Key_Return)
    assert sent == []
    view._open_episode_menu(2, view.mapToGlobal(QPoint(10, 10)))
    assert view._episode_menu is not None
    assert not view._episode_menu.actions()[0].isEnabled()

    # Non-playing row (index 3): Enter & menu Play episode emit PlayWebEpisode(3)
    view.episode_list.setCurrentIndex(view.episode_model.index(3))
    qtbot.keyClick(view.episode_list, Qt.Key.Key_Return)
    assert sent == [PlayWebEpisode(3)]
    sent.clear()
    view._open_episode_menu(0, view.mapToGlobal(QPoint(10, 10)))
    assert view._episode_menu is not None
    view._episode_menu.actions()[0].trigger()
    assert sent == [PlayWebEpisode(0)]

    # Play held (reconnecting): activation ignored
    sent.clear()
    view.set_play_held(True)
    view._on_episode_activated(3)
    assert sent == []
    view.set_play_held(False)

    # Settings > Web stream: Play next automatically & Show the episode tab briefly
    s_sent: list[object] = []
    sview = SettingsView()
    qtbot.addWidget(sview)
    sview.commandRequested.connect(s_sent.append)
    assert sview.tab_of["web_stream_auto_next"] == WEB_STREAM_TAB
    assert sview.tab_of["web_stream_show_tab"] == WEB_STREAM_TAB
    sview.show_settings(Settings(web_stream_auto_next=True, web_stream_show_tab=True))
    assert sview.web_auto_next.isChecked()
    assert sview.web_show_tab.isChecked()
    sview.web_auto_next.click()
    sview.web_show_tab.click()
    assert s_sent == [
        UpdateSettings(web_stream_auto_next=False),
        UpdateSettings(web_stream_show_tab=False),
    ]

    # PlayerBar: Next/Previous enabled when episodes exist, disabled when empty, status texts match
    bar = PlayerBar()
    qtbot.addWidget(bar)
    playing_with_eps = Snapshot(
        state=PlayerState.PLAYING,
        devices=_device_state(),
        web_stream=WebStreamState(
            extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
            stream=_sample_summary(),
            episodes=eps,
            phase=WebStreamPhase.PLAYING,
            current_source=PlaybackSource.WEB_STREAM,
            playing_title="Starfall Academy · S1 E8",
        ),
    )
    bar.show_state(playing_with_eps, UiMemory(), 0.0)
    assert bar.next_button.isEnabled()
    assert bar.previous_button.isEnabled()
    assert not bar.shuffle_button.isEnabled()
    assert not bar.repeat_button.isEnabled()

    switching_snap = Snapshot(
        state=PlayerState.IDLE,
        devices=_device_state(),
        web_stream=WebStreamState(
            extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
            stream=_sample_summary(),
            episodes=eps,
            phase=WebStreamPhase.SWITCHING,
            target_episode=9,
            switch_step=SwitchStep.OPENED,
            current_source=PlaybackSource.WEB_STREAM,
            playing_title="Starfall Academy · S1 E8",
        ),
    )
    bar.show_state(switching_snap, UiMemory(), 0.0)
    assert bar.status.text() == "Loading episode 9..."
    assert bar.title.full_text == "Starfall Academy · S1 E8"

    waiting_snap = Snapshot(
        state=PlayerState.IDLE,
        devices=_device_state(),
        web_stream=WebStreamState(
            extension=WebStreamExtension(ExtensionStatus.CONNECTED, "Brave"),
            stream=_sample_summary(),
            episodes=eps,
            phase=WebStreamPhase.NEEDS_CLICK,
            target_episode=9,
            current_source=PlaybackSource.WEB_STREAM,
            playing_title="Starfall Academy · S1 E8",
        ),
    )
    bar.show_state(waiting_snap, UiMemory(), 0.0)
    assert bar.status.text() == "Waiting for your browser"
