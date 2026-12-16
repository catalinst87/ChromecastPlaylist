"""Player bar, seek slider and now-playing panel content (desktop spec 3.3, 5.7, 6; M6.4).

The widgets render ``Snapshot`` + ``UiMemory`` and emit ``Command`` intents; the main window
dispatches them. Which control is enabled is one pure function, :func:`controls`, so the rules
of spec 5.7 and 6 live in one place.
"""

import contextlib
from dataclasses import dataclass
from enum import StrEnum

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QLocale,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QFocusEvent,
    QFont,
    QHideEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpacerItem,
    QStyle,
    QStyleOption,
    QStyleOptionSlider,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.commands import (
    Command,
    Next,
    Pause,
    Play,
    Previous,
    Seek,
    SetMuted,
    SetRepeat,
    SetShuffle,
    SetVolume,
    Stop,
)
from chromecastplaylist.core.events import (
    AudioSummary,
    MediaSummary,
    PlaybackSource,
    PlayerState,
    PlaylistInfo,
    Progress,
    QueueEntry,
    Snapshot,
    ThumbnailInfo,
    TrackKind,
    TrackState,
    VideoSummary,
    WebStreamPhase,
)
from chromecastplaylist.core.models import COPY, HdrFormat, PlayMode, PlayPlan
from chromecastplaylist.core.playlists import RepeatMode
from chromecastplaylist.core.thumbnails import frame_rect, sheet_path
from chromecastplaylist.core.track_select import language_key
from chromecastplaylist.ui import derived
from chromecastplaylist.ui.derived import DeviceStatus, SwitchKind, UiMemory
from chromecastplaylist.ui.devices import selected_device
from chromecastplaylist.ui.icons import current_scheme, icon, set_icon
from chromecastplaylist.ui.theme import color
from chromecastplaylist.ui.theme.glass import install_contact_shadow
from chromecastplaylist.ui.theme.tokens import ALPHA, CONTROL, ICON, SPACING

HOLD_MS = 3000  # a released seek value stays this long unless the device catches up first
KEY_DELAY_MS = 250  # keyboard seeks accumulate; one Seek this long after the last key
VOLUME_MS = 100  # SetVolume at most this often while dragging
NEAR_S = 5.0  # a progress this close to the released value ends the hold
CENTRE_WIDTH = {False: 520, True: 300}  # by narrow; wide shrinks to CENTRE_MIN_WIDE when short
CENTRE_MIN_WIDE = 360
LEFT_MIN_WIDTH = {False: 200, True: 176}
RIGHT_SPACING = {False: SPACING["s2"], True: 6}
SHORTCUT = "ccShortcut"  # widget property: the key its tooltip names (spec 8)
PANEL_WIDE_BREAKPOINT = 740  # >= 740 px: 3-col 20 px gap; 620-739: 16 px; < 620: vertical
PANEL_SINGLE_COL_BELOW = 620


class NowPlayingLayout(StrEnum):
    OVERLAY = "overlay"
    BESIDE = "beside"
    BELOW = "below"


CHANNEL_LAYOUTS: dict[int, str] = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}
SUBTITLE_CODECS: dict[str, str] = {
    "subrip": "SRT",
    "srt": "SRT",
    "ass": "ASS",
    "ssa": "SSA",
    "webvtt": "WebVTT",
    "vtt": "WebVTT",
    "mov_text": "MOV text",
    "hdmv_pgs_subtitle": "PGS",
    "dvd_subtitle": "VobSub",
    "dvb_subtitle": "DVB",
}
_CONTAINER_NAMES: dict[str, str] = {
    "matroska": "MKV",
    "mp4": "MP4",
    "webm": "WebM",
    "mov": "MOV",
    "mpegts": "MPEG-TS",
    "avi": "AVI",
}
_VIDEO_CODECS: dict[str, str] = {
    "h264": "H.264",
    "hevc": "HEVC",
    "h265": "HEVC",
    "vp9": "VP9",
    "vp8": "VP8",
    "av1": "AV1",
    "mpeg4": "MPEG-4",
    "mpeg2video": "MPEG-2",
}
_AUDIO_CODECS: dict[str, str] = {
    "opus": "Opus",
    "vorbis": "Vorbis",
}
_HDR_LABELS: dict[HdrFormat, str] = {
    HdrFormat.NONE: "SDR",
    HdrFormat.HDR10: "HDR10",
    HdrFormat.HLG: "HLG",
    HdrFormat.DOLBY_VISION: "Dolby Vision",
}
_PLAYING = frozenset({PlayerState.PLAYING, PlayerState.BUFFERING})
_LOADING = frozenset({PlayerState.LOADING, PlayerState.BUFFERING})
_NO_DEVICE = frozenset({DeviceStatus.NONE, DeviceStatus.UNREACHABLE})
_SEEK_STEPS = {  # seconds per key; Shift makes Left/Right 60 s
    Qt.Key.Key_Left: -10,
    Qt.Key.Key_Right: 10,
    Qt.Key.Key_PageDown: -60,
    Qt.Key.Key_PageUp: 60,
}
_NEXT_REPEAT = {
    RepeatMode.OFF: RepeatMode.ALL,
    RepeatMode.ALL: RepeatMode.ONE,
    RepeatMode.ONE: RepeatMode.OFF,
}
_SWITCH_TEXT = {
    SwitchKind.AUDIO: "Switching audio...",
    SwitchKind.SUBTITLES: "Switching subtitles...",
    SwitchKind.SEEK: "Seeking...",
    SwitchKind.DELAY: "Applying delay...",
    SwitchKind.RELOAD: "Loading...",
    SwitchKind.POSITION: "Moving subtitles...",
}
# PlayMode -> (badge property, text, tooltip) (spec 9.2)
BADGES = {
    PlayMode.DIRECT: ("direct", "Direct", "Plays as it is"),
    PlayMode.REMUX: ("remux", "Remux", "Repackaged, no quality loss"),
    PlayMode.AUDIO_TRANSCODE: ("audio", "Audio", "Audio converted"),
    PlayMode.VIDEO_TRANSCODE: ("transcode", "Transcode", "Video converted, uses CPU"),
}
# PlayMode -> (icon, colour role) (spec 5.5); rows, the panel and the "Why" dialog share them
BADGE_ICONS = {
    PlayMode.DIRECT: ("zap", "ok"),
    PlayMode.REMUX: ("package", "accent-text"),
    PlayMode.AUDIO_TRANSCODE: ("audio-lines", "warn"),
    PlayMode.VIDEO_TRANSCODE: ("cpu", "warn"),
}
BADGE_ICON_PX = 12
MAX_DELAY_S = 600.0  # subtitle delay limit, both ways (core limit 600 000 ms)
DELAY_DEBOUNCE_MS = 400  # each SetSubtitleDelay reloads: never one per key or click
DELAY_STEPS = (-1.0, -0.1, 0.1, 1.0)


def _tr(text: str) -> str:
    return QCoreApplication.translate("player", text)


# ---- pure helpers --------------------------------------------------------------------------


def format_time(seconds: float) -> str:
    """``4:21``, ``1:02:03``."""
    hours, rest = divmod(max(int(seconds), 0), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def spoken_time(seconds: float) -> str:
    """``4 minutes 21 seconds`` for screen readers."""
    hours, rest = divmod(max(int(seconds), 0), 3600)
    minutes, secs = divmod(rest, 60)
    parts = [(hours, "hour", "hours"), (minutes, "minute", "minutes"), (secs, "second", "seconds")]
    words = [f"{n} {_tr(one if n == 1 else many)}" for n, one, many in parts if n]
    return " ".join(words) or f"0 {_tr('seconds')}"


def signed_seconds(locale: QLocale, value: float, decimals: int = 1) -> str:
    """ "+1.5" / "-0,1" with the locale's decimal point and signs (spin box, steps, panel)."""
    text = locale.toString(value, "f", decimals)
    return text if value < 0 else locale.positiveSign() + text


def step_text(locale: QLocale, step: float, unit: str = " s") -> str:
    """Delay step labels: "-1 s", "+0.1 s" ("+0,1 s" under a comma locale)."""
    return signed_seconds(locale, step, 0 if step == int(step) else 1) + unit


def language_name(code: str | None) -> str:
    """``en`` / ``eng`` / ``fre`` -> "English" / "French"; unknown or None -> "Unknown language"."""
    key = language_key(code)
    language = QLocale.Language.AnyLanguage if key is None else QLocale.codeToLanguage(key)
    if language in (QLocale.Language.AnyLanguage, QLocale.Language.C):
        return _tr("Unknown language")
    return QLocale.languageToString(language)


def inspector_empty(s: Snapshot) -> bool:
    """True when the Playing File Info inspector should render its empty state (spec 3.3)."""
    return derived.nothing_loaded(s) or (s.media is None and s.state is PlayerState.IDLE)


def _container_name(name: str) -> str:
    return _CONTAINER_NAMES.get(name.lower(), name.upper())


def _video_codec_name(codec: str) -> str:
    return _VIDEO_CODECS.get(codec.lower(), codec.upper())


def _audio_codec_name(codec: str) -> str:
    return _AUDIO_CODECS.get(codec.lower(), codec.upper())


def _channel_text(channels: int, channel_layout: str | None) -> str:
    if channels in CHANNEL_LAYOUTS:
        return CHANNEL_LAYOUTS[channels]
    if channel_layout:
        return channel_layout
    return f"{channels}ch" if channels > 0 else ""


def format_bitrate(bps: int | None) -> str | None:
    """``14.2 Mb/s`` / ``640 kb/s``; None when absent or non-positive."""
    if bps is None or bps <= 0:
        return None
    if bps >= 1_000_000:
        return f"{bps / 1_000_000:.1f} Mb/s"
    return f"{round(bps / 1000)} kb/s"


def format_file_size(size: int) -> str:
    """Binary-unit file size: ``4.82 GB`` / ``850 MB`` / ``512 KB``."""
    if size >= 1024**3:
        return f"{size / 1024**3:.2f} GB"
    if size >= 1024**2:
        return f"{round(size / 1024**2)} MB"
    return f"{round(size / 1024)} KB"


def format_pipeline(plan: PlayPlan, media: MediaSummary | None) -> str:
    """One-line cast pipeline summary (spec 3.3.4 / final §7.2)."""
    dst_c = _container_name(plan.container)
    if media is None:
        parts = [dst_c]
        if plan.video_codec:
            parts.append(
                _tr("copy") if plan.video_codec == COPY else _video_codec_name(plan.video_codec)
            )
        if plan.audio_codec:
            parts.append(
                _tr("copy") if plan.audio_codec == COPY else _audio_codec_name(plan.audio_codec)
            )
        return " · ".join(parts)
    src_c = _container_name(media.container)
    if plan.mode is PlayMode.DIRECT:
        return _tr("Direct play · no conversion")
    if plan.mode is PlayMode.REMUX:
        return _tr("{src} \u2192 {dst} · stream copy").format(src=src_c, dst=dst_c)
    if plan.mode is PlayMode.AUDIO_TRANSCODE:
        parts = []
        if src_c != dst_c:
            parts.append(f"{src_c} \u2192 {dst_c}")
        src_a = _audio_codec_name(media.audio.codec) if media.audio is not None else ""
        dst_a = _audio_codec_name(plan.audio_codec)
        a_part = f"{src_a} \u2192 {dst_a}" if src_a else dst_a
        if (
            plan.audio_channels is not None
            and media.audio is not None
            and plan.audio_channels != media.audio.channels
        ):
            ch = _channel_text(plan.audio_channels, None)
            if ch:
                a_part = f"{a_part} {ch}"
        parts.append(a_part)
        return " · ".join(parts)
    parts = []
    if src_c != dst_c:
        parts.append(f"{src_c} \u2192 {dst_c}")
    if media.video is not None:
        src_v = _video_codec_name(media.video.codec)
        dst_v = _video_codec_name(plan.video_codec)
        parts.append(f"{src_v} \u2192 {dst_v}")
    elif plan.video_codec and plan.video_codec != COPY:
        parts.append(_video_codec_name(plan.video_codec))
    if plan.audio_codec and plan.audio_codec != COPY:
        src_a = _audio_codec_name(media.audio.codec) if media.audio is not None else ""
        dst_a = _audio_codec_name(plan.audio_codec)
        parts.append(f"{src_a} \u2192 {dst_a}" if src_a else dst_a)
    if plan.tone_map:
        parts.append(_tr("tone-mapped"))
    if plan.deinterlace:
        parts.append(_tr("deinterlaced"))
    if plan.burn_subtitle_index is not None:
        parts.append(_tr("burned-in subs"))
    return " · ".join(parts)


def format_video_codec(video: VideoSummary) -> str:
    """``HEVC (Main 10 · L5.1)``, ``H.264 (High · L4.1)``, ``VP9``."""
    name = _video_codec_name(video.codec)
    details: list[str] = []
    if video.profile:
        details.append(video.profile)
    codec_l = video.codec.lower()
    if video.level is not None and video.level > 0:
        if codec_l == "h264":
            details.append(f"L{video.level / 10:.1f}")
        elif codec_l in ("hevc", "h265"):
            details.append(f"L{video.level / 30:.1f}")
    return f"{name} ({' · '.join(details)})" if details else name


def format_video_picture(video: VideoSummary) -> str:
    """``3840 x 2160 · 23.98 fps`` or ``1920 x 1080`` (formatted with U+00D7)."""
    base = f"{video.width} \u00d7 {video.height}"
    if video.fps is not None and video.fps > 0:
        fps_text = f"{video.fps:.2f}".rstrip("0").rstrip(".")
        return f"{base} · {fps_text} fps"
    return base


def format_video_range(video: VideoSummary) -> tuple[str, bool]:
    """Returns ``(label, is_hdr)``: e.g. ``('10-bit · HDR10', True)``."""
    hdr_label = _tr(_HDR_LABELS[video.hdr])
    text = f"{video.bit_depth}-bit · {hdr_label}"
    if video.interlaced:
        text = f"{text} · {_tr('Interlaced')}"
    return text, video.hdr is not HdrFormat.NONE


def format_audio_count(tracks: TrackState) -> str:
    """``1 of 3`` when more than one audio track is available, else ``""``."""
    audio_tracks = [t for t in tracks.available if t.kind is TrackKind.AUDIO]
    total = len(audio_tracks)
    if total <= 1:
        return ""
    pos = next((i for i, t in enumerate(audio_tracks, 1) if t.id == tracks.audio_id), 1)
    return _tr("{pos} of {total}").format(pos=pos, total=total)


def format_audio_track(audio: AudioSummary) -> str:
    """``English · EAC3 5.1``, ``English (Commentary) · AAC 2.0``, ``AAC 2.0``."""
    lang_part = ""
    if audio.language is not None:
        lang_part = language_name(audio.language)
    title = (audio.title or "").strip()
    if title and title.casefold() != lang_part.casefold():
        lang_part = f"{lang_part} ({title})" if lang_part else title
    codec_name = _audio_codec_name(audio.codec)
    channels = _channel_text(audio.channels, audio.channel_layout)
    codec_part = f"{codec_name} {channels}".strip()
    return " · ".join(p for p in (lang_part, codec_part) if p)


def format_audio_format(audio: AudioSummary) -> str | None:
    """``48 kHz · 640 kb/s``; None when neither sample rate nor bitrate is known."""
    parts: list[str] = []
    if audio.sample_rate is not None and audio.sample_rate > 0:
        parts.append(f"{audio.sample_rate / 1000:g} kHz")
    br = format_bitrate(audio.bit_rate)
    if br:
        parts.append(br)
    return " · ".join(parts) if parts else None


def format_subtitle_count(tracks: TrackState) -> str:
    """``None`` / ``1 track`` / ``4 tracks``."""
    count = sum(1 for t in tracks.available if t.kind is TrackKind.SUBTITLE)
    if count == 0:
        return _tr("None")
    if count == 1:
        return _tr("1 track")
    return _tr("{n} tracks").format(n=count)


def format_subtitle_active(tracks: TrackState, plan: PlayPlan | None) -> str:
    """``Off`` or ``English · SRT (External)`` / ``(Embedded)`` / ``(Burned in)``."""
    if tracks.subtitle_id is None:
        return _tr("Off")
    track = next((t for t in tracks.available if t.id == tracks.subtitle_id), None)
    if track is None:
        return _tr("Off")
    lang = language_name(track.language)
    codec = SUBTITLE_CODECS.get(track.codec.lower(), track.codec.upper())
    if (plan is not None and plan.burn_subtitle_index is not None) or track.needs_burn_in:
        source = _tr("Burned in")
    elif track.external:
        source = _tr("External")
    else:
        source = _tr("Embedded")
    return f"{lang} · {codec} ({source})"


def format_file_container(media: MediaSummary) -> str:
    """``MKV · 4.82 GB`` or ``MP4 (faststart) · 1.25 GB``."""
    name = _container_name(media.container)
    if media.container.lower() == "mp4" and media.faststart is not None:
        flag = _tr("faststart") if media.faststart else _tr("no faststart")
        name = f"{name} ({flag})"
    return f"{name} · {format_file_size(media.size)}"


def format_file_length(media: MediaSummary) -> str | None:
    """``2h 08m · 5.1 Mb/s`` / ``42m 15s``; None when neither duration nor bitrate is known."""
    parts: list[str] = []
    if media.duration is not None and media.duration > 0:
        total = int(media.duration)
        hours, rest = divmod(total, 3600)
        minutes, secs = divmod(rest, 60)
        parts.append(f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {secs:02d}s")
    br = format_bitrate(media.bit_rate)
    if br:
        parts.append(br)
    return " · ".join(parts) if parts else None


def format_chapters(count: int) -> str | None:
    """``1 chapter`` / ``16 chapters``; None when 0."""
    if count <= 0:
        return None
    if count == 1:
        return _tr("1 chapter")
    return _tr("{n} chapters").format(n=count)


def current_entry(s: Snapshot) -> QueueEntry | None:
    return next((e for e in s.queue.entries if e.item_id == s.queue.current_item_id), None)


def playing_title(s: Snapshot) -> str | None:
    """Title for the player bar and Now Playing panel: web stream title or current queue item."""
    if s.web_stream.current_source is PlaybackSource.WEB_STREAM:
        if s.web_stream.playing_title:
            return s.web_stream.playing_title
        return s.web_stream.stream.title if s.web_stream.stream is not None else None
    entry = current_entry(s)
    return None if entry is None else entry.title


def active_playlist(s: Snapshot) -> PlaylistInfo | None:
    return next((p for p in s.playlists.playlists if p.playlist_id == s.playlists.active_id), None)


def status_line(s: Snapshot, m: UiMemory, now: float) -> str:
    """The text under the title (spec 5.7), first match wins."""
    if s.web_stream.current_source is PlaybackSource.WEB_STREAM:
        phase = s.web_stream.phase
        if phase is WebStreamPhase.REFRESHING:
            return _tr("Switching...")
        if phase is WebStreamPhase.SWITCHING:
            n = s.web_stream.target_episode
            return (
                _tr("Loading episode {n}...").format(n=n)
                if n is not None
                else _tr("Loading next episode...")
            )
        if phase in (
            WebStreamPhase.NEEDS_CLICK,
            WebStreamPhase.NEEDS_BROWSER,
            WebStreamPhase.NEEDS_TAB,
            WebStreamPhase.NEEDS_PICK,
        ):
            return _tr("Waiting for your browser")
    kind = derived.switching(m, s, now)
    if kind is not None:
        return _tr(_SWITCH_TEXT[kind])
    if s.state is PlayerState.LOADING:
        return _tr("Loading...")
    if s.state is PlayerState.BUFFERING:
        return _tr("Buffering...")
    if derived.lost_offline(s, m):
        return _tr("Device lost")
    if derived.device_status(s) is DeviceStatus.RECONNECTING:
        return _tr("Reconnecting...")
    if derived.nothing_loaded(s):
        return ""
    if s.state is PlayerState.FINISHED:
        return _tr("Finished")
    duration = s.progress.duration
    total = format_time(duration) if duration else "--:--"
    return f"{format_time(s.progress.position)} / {total}"


@dataclass(frozen=True, slots=True)
class Controls:
    """Which player controls are enabled (spec 5.7 "Disabled", spec 6)."""

    has_device: bool
    play: bool
    transport: bool  # Previous, Next
    playlist: bool  # Shuffle, Repeat (active playlist)
    stop: bool
    seek: bool
    volume: bool
    take_back: bool  # Play reads "Take control back"


def controls(s: Snapshot, m: UiMemory, now: float) -> Controls:
    status = derived.device_status(s)
    has_device = status not in _NO_DEVICE
    released = s.devices.selected is not None and (derived.takeover(m) or derived.device_lost(m))
    transport = has_device and not released and status is not DeviceStatus.RECONNECTING
    loaded = not derived.nothing_loaded(s)
    web = s.web_stream.current_source is PlaybackSource.WEB_STREAM
    has_playable = (bool(s.web_stream.stream) or loaded) if web else bool(s.queue.entries)
    return Controls(
        has_device=has_device,
        play=(transport or released) and has_playable,
        transport=transport and (not web or bool(s.web_stream.episodes)),
        playlist=transport and not web and active_playlist(s) is not None,
        stop=transport and loaded and s.state is not PlayerState.FINISHED,
        seek=transport
        and loaded
        and bool(s.progress.duration)
        and s.state is not PlayerState.LOADING
        and derived.switching(m, s, now) is None,
        volume=has_device and s.volume.level is not None,
        take_back=derived.takeover(m),
    )


def _round(name: str, size: int, accessible: str, button: QToolButton | None = None) -> QToolButton:
    if button is None:
        button = QToolButton()
    button.setProperty("round", str(size))
    button.setFixedSize(size, size)
    button.setAccessibleName(accessible)
    button.setToolTip(accessible)
    set_icon(button, name)
    return button


def _enable(button: QWidget, enabled: bool, tip: str, has_device: bool) -> None:
    button.setEnabled(enabled)
    button.setToolTip(tip if enabled or has_device else _tr("Choose a device first"))


# ---- widgets -------------------------------------------------------------------------------


class TrackButton(QToolButton):
    """A round player-bar button with the 6 px ``accent`` "non-default" dot (spec 5.7)."""

    def __init__(self) -> None:
        super().__init__()
        self.dot = False

    def set_dot(self, on: bool) -> None:
        if on != self.dot:
            self.dot = on
            self.update()
        self.setAccessibleDescription(_tr("non-default") if on else "")

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.dot:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color(current_scheme(), "accent"))
            painter.drawEllipse(QPointF(self.width() - 7, 7), 3, 3)
            painter.end()


class ElidedLabel(QLabel):
    """A one-line label that elides its text to its width; the full text is the tooltip."""

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self.full_text = ""
        self.set_full_text(text)

    def sizeHint(self) -> QSize:  # the full text, so a layout can give the room back
        width = self.fontMetrics().horizontalAdvance(self.full_text) + 2
        return QSize(width, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def set_full_text(self, text: str) -> None:
        self.full_text = text
        self.updateGeometry()
        self.setToolTip(text)
        self.setAccessibleName(text)
        self._elide()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._elide()

    def _elide(self) -> None:
        metrics = self.fontMetrics()
        self.setText(metrics.elidedText(self.full_text, Qt.TextElideMode.ElideRight, self.width()))


MAX_MS = 2**31 - 1  # QSlider values are int32


def _ms(seconds: float) -> int:
    """Seconds to slider milliseconds, clamped to int32 (T-M64-1: about 596 h)."""
    return int(min(max(seconds * 1000, 0), MAX_MS))


PREVIEW_GAP = 8  # px between the preview and the groove, and its margin inside the window
PREVIEW_LINGER_MS = 600  # after a keyboard seek is sent the preview stays this long


class _GlassPopupFrame(QFrame):
    """Top-level translucent ``QFrame`` popup that paints its QSS background and rounded border."""

    def paintEvent(self, event: QPaintEvent) -> None:
        opt = QStyleOption()
        opt.initFrom(self)
        painter = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, painter, self)
        painter.end()


class SeekPreview(_GlassPopupFrame):
    """``QFrame#SeekPreview`` (seek-preview spec 4): frame and time above the seek bar. A
    frameless tool-tip window, never focused and transparent to the mouse; decorative only."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(
            parent,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setObjectName("SeekPreview")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.frame = QLabel()
        self.frame.setObjectName("SeekPreviewFrame")
        self.frame.setFixedSize(CONTROL["preview-w"], CONTROL["preview-h"])
        self.time = QLabel()
        self.time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = QFont(self.time.font())
        font.setPixelSize(13)
        font.setWeight(QFont.Weight(500))
        if hasattr(font, "setFeature"):
            with contextlib.suppress(AttributeError, TypeError):  # older Qt: proportional digits
                font.setFeature(QFont.Tag("tnum"), 1)
        self.time.setFont(font)
        box = QVBoxLayout(self)
        box.setSpacing(0)
        box.addWidget(self.frame, 0, Qt.AlignmentFlag.AlignHCenter)
        box.addWidget(self.time)
        self._box = box

    def show_at(self, slider: QWidget, x: int, seconds: float, frame: QPixmap | None) -> None:
        """Show ``seconds`` (and ``frame``) centred over ``x`` of ``slider``, clamped 8 px inside
        its window, 8 px above the slider (below it if the screen has no room above)."""
        self.time.setText(format_time(seconds))
        self.frame.setVisible(frame is not None)
        if frame is not None:
            self.frame.setPixmap(frame)
            self._box.setContentsMargins(4, 4, 4, 0)
            self.time.setContentsMargins(0, 4, 0, 6)
        else:
            self._box.setContentsMargins(8, 4, 8, 4)
            self.time.setContentsMargins(0, 0, 0, 0)
        self.adjustSize()
        window = slider.window()
        left = window.mapToGlobal(QPoint(0, 0)).x() + PREVIEW_GAP
        right = window.mapToGlobal(QPoint(window.width(), 0)).x() - PREVIEW_GAP - self.width()
        top_left = slider.mapToGlobal(QPoint(x, 0))
        gx = max(min(top_left.x() - self.width() // 2, right), left)
        gy = top_left.y() - PREVIEW_GAP - self.height()
        screen = slider.screen()
        if screen is not None and gy < screen.availableGeometry().top():
            gy = slider.mapToGlobal(QPoint(0, slider.height())).y() + PREVIEW_GAP
        self.move(gx, gy)
        self.show()


class SeekSlider(QSlider):
    """Seek bar (spec 5.7, 8): never fights live position updates.

    Progress updates are ignored while the handle is pressed or a keyboard seek is pending. A
    released value stays until a progress near it arrives outside LOADING/BUFFERING, or
    :data:`HOLD_MS` passed. Values are milliseconds.
    """

    seekRequested = Signal(float)  # seconds

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setObjectName("SeekSlider")
        self.setAccessibleName(_tr("Seek"))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setRange(0, 0)
        self.live = Progress()
        self.holding: float | None = None  # released target in seconds
        self.shimmer = False
        self._key_timer = QTimer(self, singleShot=True, interval=KEY_DELAY_MS)
        self._key_timer.timeout.connect(self._send)
        self._hold_timer = QTimer(self, singleShot=True, interval=HOLD_MS)
        self._hold_timer.timeout.connect(self._end_hold)
        self.sliderReleased.connect(self._send)
        self.preview = SeekPreview(self)
        self.thumbnails: ThumbnailInfo | None = None
        self._sheets: dict[int, QPixmap] = {}
        self._linger = QTimer(self, singleShot=True, interval=PREVIEW_LINGER_MS)
        self._linger.timeout.connect(self.preview.hide)
        self.sliderMoved.connect(self._preview)  # emitted before value() follows
        self.sliderReleased.connect(self.preview.hide)

    def key_pending(self) -> bool:
        return self._key_timer.isActive()

    def set_progress(self, progress: Progress, loading: bool) -> None:
        self.live = progress
        duration_ms = _ms(progress.duration) if progress.duration else 0
        if self.maximum() != duration_ms:
            self.setRange(0, duration_ms)
        self.update()  # buffered range
        if self.isSliderDown() or self.key_pending():
            return  # the user is choosing a position
        if self.holding is not None:
            if loading or abs(progress.position - self.holding) > NEAR_S:
                return  # stale or still loading; the hold timer ends it otherwise
            self.holding = None
            self._hold_timer.stop()
        self._show(progress.position)

    def _show(self, seconds: float) -> None:
        self.setValue(_ms(seconds))
        self._describe()

    def _describe(self) -> None:
        duration = self.live.duration
        if duration:
            text = _tr("{position} of {duration}").format(
                position=spoken_time(self.value() / 1000), duration=spoken_time(duration)
            )
        else:
            text = ""
        self.setAccessibleDescription(text)

    def _send(self) -> None:
        target = self.value() / 1000
        self.holding = target
        self._hold_timer.start()
        self._describe()
        self.seekRequested.emit(target)
        if self.preview.isVisible() and not self.isSliderDown():
            self._linger.start()  # a keyboard seek: the preview stays a moment (spec 4.2)

    # ---- seek preview (M8.2) ---------------------------------------------------------------

    def set_thumbnails(self, info: ThumbnailInfo | None) -> None:
        """The current item's sprite; its sheets load once, right after this returns."""
        if info == self.thumbnails:
            return
        self.thumbnails = info
        self._sheets = {}
        if info is not None and info.key is not None and frame_rect(info, 0) is not None:
            QTimer.singleShot(0, lambda: self._load_sheets(info))

    def _load_sheets(self, info: ThumbnailInfo) -> None:
        if info != self.thumbnails or info.key is None:
            return  # replaced before the load ran
        sheets: dict[int, QPixmap] = {}
        for n in range(info.sheets):
            path = sheet_path(info.key, n)
            pixmap = QPixmap() if path is None else QPixmap(str(path))
            if not pixmap.isNull():
                sheets[n] = pixmap
        self._sheets = sheets

    def frame_at(self, seconds: float) -> QPixmap | None:
        """The sprite cell for ``seconds``; None while there is none (time-only preview)."""
        info = self.thumbnails
        rect = None if info is None else frame_rect(info, seconds)
        if info is None or rect is None or rect[0] not in self._sheets:
            return None
        n, x, y = rect
        return self._sheets[n].copy(x, y, info.frame_width, info.frame_height)

    def _preview_ok(self) -> bool:
        return self.isEnabled() and self.maximum() > 0 and self.isActiveWindow()

    def _preview(self, value: int) -> None:
        if not self._preview_ok():
            self.preview.hide()
            return
        self._linger.stop()
        seconds = value / 1000
        self.preview.show_at(self, self.x_of(value), seconds, self.frame_at(seconds))

    def _preview_value(self) -> None:
        self._preview(self.value())

    def leaveEvent(self, event: QEvent) -> None:
        if not (self.isSliderDown() or self.key_pending() or self._linger.isActive()):
            self.preview.hide()
        super().leaveEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        if not self.isSliderDown():
            self._linger.stop()
            self.preview.hide()
        super().focusOutEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        self.preview.hide()
        super().hideEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        changes = (QEvent.Type.EnabledChange, QEvent.Type.ActivationChange)
        if event.type() in changes and not self._preview_ok():
            self.preview.hide()
        super().changeEvent(event)

    def _end_hold(self) -> None:
        self.holding = None
        if not (self.isSliderDown() or self.key_pending()):
            self._show(self.live.position)

    # ---- input -----------------------------------------------------------------------------

    def _geometry(self) -> tuple[QStyleOptionSlider, QRect, QRect]:
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        style = self.style()
        cc = QStyle.ComplexControl.CC_Slider
        groove = style.subControlRect(cc, opt, QStyle.SubControl.SC_SliderGroove, self)
        handle = style.subControlRect(cc, opt, QStyle.SubControl.SC_SliderHandle, self)
        return opt, groove, handle

    def value_at(self, x: float) -> int:
        _opt, groove, handle = self._geometry()
        span = max(groove.width() - handle.width(), 1)
        offset = int(x) - groove.x() - handle.width() // 2
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), offset, span)

    def x_of(self, value: int) -> int:
        _opt, groove, handle = self._geometry()
        span = max(groove.width() - handle.width(), 1)
        offset = QStyle.sliderPositionFromValue(self.minimum(), self.maximum(), value, span)
        return groove.x() + handle.width() // 2 + offset

    def mousePressEvent(self, event: QMouseEvent) -> None:
        point = event.position().toPoint()
        _opt, _groove, handle = self._geometry()
        if event.button() == Qt.MouseButton.LeftButton and not handle.contains(point):
            self.setValue(self.value_at(point.x()))  # jump; the press below then drags the handle
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self.isSliderDown():  # a drag previews the handle (sliderMoved)
            self._preview(self.value_at(event.position().x()))
        super().mouseMoveEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = Qt.Key(event.key())
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if key is Qt.Key.Key_Home:
            target = 0
        elif key is Qt.Key.Key_End:
            target = self.maximum()
        elif key in _SEEK_STEPS:
            step = _SEEK_STEPS[key] * (6 if shift and abs(_SEEK_STEPS[key]) == 10 else 1)
            target = self.value() + step * 1000
        else:
            event.ignore()  # Up/Down and the rest go to the window (volume, shortcuts)
            return
        if self.maximum() <= 0:
            return
        self.setValue(min(max(target, 0), self.maximum()))
        self._key_timer.start()
        self._preview_value()
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()  # a wheel over the bar must not move the position without a Seek

    # ---- painting --------------------------------------------------------------------------

    def _groove_x(self, groove: QRect, value: int) -> int:
        """Map ``value`` in ``[0, maximum]`` across the full groove width (end-to-end)."""
        maximum = self.maximum()
        if maximum <= 0:
            return groove.x()
        clamped = min(max(value, 0), maximum)
        return groove.x() + round(clamped / maximum * groove.width())

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        start, end = self.live.buffered_start, self.live.buffered_end
        if not self.shimmer and (start is None or end is None or self.maximum() <= 0):
            return
        opt, groove, handle = self._geometry()
        g = CONTROL["groove"]
        band = QRect(groove.x(), groove.center().y() - g // 2 + 1, groove.width(), g)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(band), g / 2, g / 2)
        painter = QPainter(self)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipPath(clip)
        fill = color(current_scheme(), "slider-fill")
        if self.shimmer:  # static stripes; animation is left out (reduced-motion look)
            painter.fillRect(band, QBrush(fill, Qt.BrushStyle.BDiagPattern))
        elif start is not None and end is not None and _ms(end) > self.value():
            x0 = max(self._groove_x(groove, _ms(start)), handle.center().x())
            x1 = self._groove_x(groove, _ms(end))
            if x1 > x0:
                painter.fillRect(
                    QRect(x0, band.y(), x1 - x0, g),
                    color(current_scheme(), "slider-fill", ALPHA["buffered"]),
                )
        painter.restore()
        opt.subControls = QStyle.SubControl.SC_SliderHandle
        self.style().drawComplexControl(QStyle.ComplexControl.CC_Slider, opt, painter, self)
        painter.end()


class VolumeSlider(QSlider):
    """0..100; the wheel moves it 5 per notch."""

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.setRange(0, 100)
        self.setSingleStep(5)
        self.setPageStep(10)
        self.setAccessibleName(_tr("Volume"))

    def wheelEvent(self, event: QWheelEvent) -> None:
        notches = event.angleDelta().y() // 120
        if notches:
            self.setValue(self.value() + 5 * notches)
        event.accept()


class PlayerBar(QFrame):
    """``QFrame#PlayerBar`` (spec 5.7): left (title, status), centre (transport, seek), right."""

    commandRequested = Signal(object)  # Command
    queueRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PlayerBar")
        self.setAutoFillBackground(False)
        self.setFixedHeight(CONTROL["player-bar"])
        self.narrow = False
        self._snapshot = Snapshot()
        self._shuffle = False
        self._repeat = RepeatMode.OFF
        self._muted = False
        self._play_command: Command = Play()
        self._rendering = False
        self._sent_volume: int | None = None

        # Left
        self.expand_button = _round("chevron-up", CONTROL["button-md"], _tr("File info"))
        self.title = ElidedLabel(_tr("Nothing playing"))
        self.title.setProperty("role", "card-title")
        self.status = QLabel()
        self.status.setProperty("role", "secondary")
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(self.title)
        text.addWidget(self.status)
        left = QHBoxLayout()
        left.setSpacing(SPACING["s3"])
        left.addWidget(self.expand_button)
        left.addLayout(text, 1)
        left_box = QWidget()
        left_box.setAutoFillBackground(False)
        left_box.setLayout(left)
        left_box.setMinimumWidth(LEFT_MIN_WIDTH[False])
        left.setContentsMargins(0, 0, 0, 0)
        self.left_box = left_box

        # Centre
        self.shuffle_button = _round("shuffle", CONTROL["button-md"], _tr("Shuffle, off"))
        self.previous_button = _round("skip-back", CONTROL["button-lg"], _tr("Previous"))
        self.play_button = _round("play", CONTROL["play-big"], _tr("Play"))
        self.play_button.setProperty("primary", "true")
        set_icon(self.play_button, "play", "accent-contrast", ICON["lg"])
        self.next_button = _round("skip-forward", CONTROL["button-lg"], _tr("Next"))
        self.repeat_button = _round("repeat", CONTROL["button-md"], _tr("Repeat off"))
        for toggle in (self.shuffle_button, self.repeat_button):
            toggle.setCheckable(True)
        buttons = QHBoxLayout()
        buttons.setSpacing(SPACING["s2"])
        buttons.addStretch(1)
        for b in (
            self.shuffle_button,
            self.previous_button,
            self.play_button,
            self.next_button,
            self.repeat_button,
        ):
            buttons.addWidget(b)
        buttons.addStretch(1)
        self.seek = SeekSlider()
        centre = QVBoxLayout()
        centre.setSpacing(0)
        centre.setContentsMargins(0, 0, 0, 0)
        centre.addLayout(buttons)
        centre.addWidget(self.seek)
        # The spacer asks for the spec width; the zone gives way down to 360 so that the bar
        # fits 1000-1140 px windows (left min 200 + 520 + right zone does not).
        self._centre_hint = QSpacerItem(CENTRE_WIDTH[False], 0, QSizePolicy.Policy.Preferred)
        centre.addSpacerItem(self._centre_hint)
        self.centre_box = QWidget()
        self.centre_box.setAutoFillBackground(False)
        self.centre_box.setLayout(centre)
        self._centre_layout = centre
        self.centre_box.setMinimumWidth(CENTRE_MIN_WIDE)
        self.centre_box.setMaximumWidth(CENTRE_WIDTH[False])

        # Right
        self.stop_button = _round("square", CONTROL["button-sm"], _tr("Stop"))
        # menus, state and names come from the main window (ui/tracks.py, M6.6.1)
        self.subtitles_button = TrackButton()
        self.audio_button = TrackButton()
        _round("captions", CONTROL["button-sm"], _tr("Subtitles"), self.subtitles_button)
        _round("languages", CONTROL["button-sm"], _tr("Audio"), self.audio_button)
        for track in (self.subtitles_button, self.audio_button):
            track.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.volume_button = _round("volume-2", CONTROL["button-sm"], _tr("Mute"))
        self.volume = VolumeSlider()
        self.volume.setFixedWidth(120)
        self.queue_button = _round("list-music", CONTROL["button-md"], _tr("Queue"))
        self.right = QHBoxLayout()
        self.right.setSpacing(SPACING["s2"])
        self.right.setContentsMargins(0, 0, 0, 0)
        self.right.addStretch(1)
        for w in (
            self.stop_button,
            self.subtitles_button,
            self.audio_button,
            self.volume_button,
            self.volume,
            self.queue_button,
        ):
            self.right.addWidget(w)
        right_box = QWidget()
        right_box.setAutoFillBackground(False)
        right_box.setLayout(self.right)

        for button in (
            self.expand_button,
            self.shuffle_button,
            self.previous_button,
            self.next_button,
            self.repeat_button,
            self.stop_button,
            self.subtitles_button,
            self.audio_button,
            self.volume_button,
            self.queue_button,
        ):
            install_contact_shadow(button)
        install_contact_shadow(self.play_button, primary=True)

        # Narrow: the volume slider lives in a popup opened by the volume button (spec 3.2).
        self.volume_popup = _GlassPopupFrame(
            self,
            Qt.WindowType.Popup
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.volume_popup.setObjectName("VolumePopup")
        self.volume_popup.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.volume_popup.setFixedSize(160, 44)
        self.volume_popup_row = QHBoxLayout(self.volume_popup)
        self.volume_popup_row.setContentsMargins(SPACING["s3"], 0, SPACING["s3"], 0)

        bar = QHBoxLayout(self)
        bar.setContentsMargins(SPACING["s4"], SPACING["s2"], SPACING["s4"], SPACING["s2"])
        bar.setSpacing(SPACING["s2"])
        bar.addWidget(left_box, 1)
        bar.addWidget(self.centre_box)
        bar.addWidget(right_box, 1)

        self._volume_timer = QTimer(self, singleShot=True, interval=VOLUME_MS)
        self._volume_timer.timeout.connect(self._send_volume)
        self.play_button.clicked.connect(lambda: self.commandRequested.emit(self._play_command))
        self.previous_button.clicked.connect(lambda: self.commandRequested.emit(Previous()))
        self.next_button.clicked.connect(lambda: self.commandRequested.emit(Next()))
        self.stop_button.clicked.connect(lambda: self.commandRequested.emit(Stop()))
        self.shuffle_button.clicked.connect(self._toggle_shuffle)
        self.repeat_button.clicked.connect(self._cycle_repeat)
        self.volume_button.clicked.connect(self._volume_clicked)
        self.queue_button.clicked.connect(self.queueRequested)
        self.seek.seekRequested.connect(self._seek)
        self.volume.valueChanged.connect(self._volume_moved)
        self.volume.sliderReleased.connect(self._send_volume)

    # ---- intents ---------------------------------------------------------------------------

    def _seek(self, seconds: float) -> None:
        self.commandRequested.emit(Seek(seconds))

    def _toggle_shuffle(self) -> None:
        self.shuffle_button.setChecked(self._shuffle)  # the core's answer sets the look
        self.commandRequested.emit(SetShuffle(not self._shuffle))

    def _cycle_repeat(self) -> None:
        self.repeat_button.setChecked(self._repeat is not RepeatMode.OFF)
        self.commandRequested.emit(SetRepeat(_NEXT_REPEAT[self._repeat]))

    def _volume_clicked(self) -> None:
        if self.narrow:
            below = self.volume_button.mapToGlobal(QPoint(0, 0))
            self.volume_popup.move(below.x(), below.y() - self.volume_popup.height())
            self.volume_popup.show()
        else:
            self.commandRequested.emit(SetMuted(not self._muted))

    def _volume_moved(self, value: int) -> None:
        if self._rendering:
            return
        if not self.volume.isSliderDown():
            self._send_volume()  # wheel or keys: one step, send now
        elif not self._volume_timer.isActive():
            self._send_volume()
            self._volume_timer.start()

    def _send_volume(self) -> None:
        value = self.volume.value()
        if value != self._sent_volume:
            self._sent_volume = value
            self.commandRequested.emit(SetVolume(value / 100))
        if self.volume.isSliderDown():
            self._volume_timer.start()  # keep sending while the drag lasts

    # ---- rendering -------------------------------------------------------------------------

    def set_narrow(self, narrow: bool) -> None:
        self.narrow = narrow
        self._centre_hint.changeSize(CENTRE_WIDTH[narrow], 0, QSizePolicy.Policy.Preferred)
        self.centre_box.setMinimumWidth(CENTRE_WIDTH[True] if narrow else CENTRE_MIN_WIDE)
        self.centre_box.setMaximumWidth(CENTRE_WIDTH[narrow])
        self._centre_layout.invalidate()
        self.left_box.setMinimumWidth(LEFT_MIN_WIDTH[narrow])
        self.right.setSpacing(RIGHT_SPACING[narrow])
        if narrow:
            self.volume_popup_row.addWidget(self.volume)
            self.volume_button.setAccessibleName(_tr("Volume"))
        else:
            self.volume_popup.hide()
            self.right.insertWidget(self.right.indexOf(self.queue_button), self.volume)
            self.volume.show()
        self._render_volume(self._snapshot)

    def show_state(self, s: Snapshot, m: UiMemory, now: float) -> None:
        self._snapshot = s
        c = controls(s, m, now)
        title = playing_title(s)
        web = s.web_stream.current_source is PlaybackSource.WEB_STREAM
        web_waiting = web and s.web_stream.phase in (
            WebStreamPhase.REFRESHING,
            WebStreamPhase.SWITCHING,
            WebStreamPhase.NEEDS_CLICK,
            WebStreamPhase.NEEDS_BROWSER,
            WebStreamPhase.NEEDS_TAB,
            WebStreamPhase.NEEDS_PICK,
        )
        loaded = not derived.nothing_loaded(s) or web_waiting
        self.title.set_full_text(title if loaded and title is not None else _tr("Nothing playing"))
        self.status.setText(status_line(s, m, now))

        playing = s.state in _PLAYING and not c.take_back
        self._play_command = Pause() if playing else Play()
        name = _tr("Take control back") if c.take_back else _tr("Pause" if playing else "Play")
        set_icon(self.play_button, "pause" if playing else "play", "accent-contrast", ICON["lg"])
        self.play_button.setAccessibleName(name)
        _enable(self.play_button, c.play, name, c.has_device)
        _enable(self.previous_button, c.transport, _tr("Previous"), c.has_device)
        _enable(self.next_button, c.transport, _tr("Next"), c.has_device)
        _enable(self.stop_button, c.stop, _tr("Stop"), c.has_device)

        playlist = active_playlist(s)
        self._shuffle = playlist.shuffle if playlist else False
        self._repeat = playlist.repeat if playlist else RepeatMode.OFF
        shuffle_name = _tr("Shuffle, on") if self._shuffle else _tr("Shuffle, off")
        repeat_name = {
            RepeatMode.OFF: _tr("Repeat off"),
            RepeatMode.ALL: _tr("Repeat all"),
            RepeatMode.ONE: _tr("Repeat one"),
        }[self._repeat]
        self.shuffle_button.setChecked(self._shuffle)
        set_icon(self.shuffle_button, "shuffle", "accent-text" if self._shuffle else "text")
        self.shuffle_button.setAccessibleName(shuffle_name)
        _enable(
            self.shuffle_button,
            c.playlist,
            _tr("Not used for web streams") if web else shuffle_name,
            c.has_device,
        )
        self.repeat_button.setChecked(self._repeat is not RepeatMode.OFF)
        self.repeat_button.setAccessibleName(repeat_name)
        set_icon(
            self.repeat_button,
            "repeat-1" if self._repeat is RepeatMode.ONE else "repeat",
            "text" if self._repeat is RepeatMode.OFF else "accent-text",  # on: accent (spec 2)
        )
        _enable(
            self.repeat_button,
            c.playlist,
            _tr("Not used for web streams") if web else repeat_name,
            c.has_device,
        )

        self.seek.shimmer = derived.switching(m, s, now) is not None
        self.seek.set_progress(s.progress, s.state in _LOADING)
        self.seek.setEnabled(c.seek)
        self.seek.set_thumbnails(s.thumbnails)
        self._render_volume(s, c.volume)

    def _render_volume(self, s: Snapshot, enabled: bool | None = None) -> None:
        level, muted = s.volume.level, s.volume.muted
        self._muted = muted
        if enabled is None:
            enabled = self.volume.isEnabled()
        self.volume.setEnabled(enabled)
        self.volume_button.setEnabled(enabled)
        percent = round((level or 0.0) * 100)
        if not self.volume.isSliderDown():  # a drag is not overridden by the device's echo
            self._rendering = True
            self.volume.setValue(percent)
            self._rendering = False
            self._sent_volume = percent
        self.volume.setAccessibleDescription(_tr("{n} percent").format(n=percent))
        glyph = "volume-x" if muted else ("volume-1" if percent < 50 else "volume-2")
        set_icon(self.volume_button, glyph)
        name = _tr("Volume") if self.narrow else (_tr("Unmute") if muted else _tr("Mute"))
        self.volume_button.setAccessibleName(name)
        self.volume_button.setToolTip(name if enabled else _tr("Choose a device first"))


class ModeBadge(QLabel):
    """The mode pill with its icon (spec 5.5): QSS ``QLabel[badge]`` draws the pill and the
    text (its left padding leaves room), the icon is painted on top, as in the rows."""

    def __init__(self) -> None:
        super().__init__()
        self.setProperty("badge", "direct")
        self.mode: PlayMode | None = None

    def set_mode(self, mode: PlayMode) -> None:
        key, text, tip = BADGES[mode]
        self.mode = mode
        if self.property("badge") != key:
            self.setProperty("badge", key)
            self.style().unpolish(self)
            self.style().polish(self)
        self.setText(_tr(text))
        self.setToolTip(_tr(tip))
        self.setAccessibleName(_tr("{mode}: {tip}").format(mode=_tr(text), tip=_tr(tip)))
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.mode is None:
            return
        glyph, tone = BADGE_ICONS[self.mode]
        size = BADGE_ICON_PX
        # 8 px from the pill's left edge; the QSS padding-left reserves icon + 4 px gap
        rect = QRect(self.contentsRect().left() - size - 4, (self.height() - size) // 2, size, size)
        painter = QPainter(self)
        icon(glyph, tone, size).paint(painter, rect)
        painter.end()


class ClickableBadge(ModeBadge):
    """The mode badge; click or Space/Enter opens "Why transcoding?" (spec 3.3, 5.9)."""

    clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class ActionToolButton(QToolButton):
    """A ``QToolButton`` that activates on Enter/Return as well as Space (spec 5.2)."""

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            event.accept()
            return
        super().keyPressEvent(event)


def _enable_tnum(widget: QWidget) -> None:
    font = QFont(widget.font())
    if hasattr(font, "setFeature"):
        with contextlib.suppress(AttributeError, TypeError):
            font.setFeature(QFont.Tag("tnum"), 1)
        widget.setFont(font)


def _repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def _clear_layout(layout: QLayout) -> None:
    """Detach widgets and delete nested sub-layouts without destroying persistent widgets."""
    while layout.count():
        item = layout.takeAt(0)
        if item is None:
            continue
        sub = item.layout()
        if sub is not None:
            _clear_layout(sub)
            sub.deleteLater()


def _make_divider(parent: QWidget) -> QFrame:
    line = QFrame(parent)
    line.setObjectName("PanelDivider")
    line.setFixedHeight(1)
    return line


class _KvRow(QWidget):
    """One aligned key/value row inside a Playing File Info section."""

    def __init__(self, key: str, *, tnum: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAutoFillBackground(False)
        self.key_label = QLabel(key)
        self.key_label.setProperty("role", "inspector-key")
        self.key_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.value_label = ElidedLabel()
        self.value_label.setProperty("role", "inspector-value")
        self.value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.value_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        if tnum:
            _enable_tnum(self.value_label)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(SPACING["s2"])
        row.addWidget(self.key_label)
        row.addWidget(self.value_label, 1)

    def set_key(self, text: str) -> None:
        self.key_label.setText(text)

    def set_value(self, text: str | None, *, accent: bool = False) -> None:
        if text is None:
            self.hide()
            return
        role = "inspector-value-accent" if accent else "inspector-value"
        if self.value_label.property("role") != role:
            self.value_label.setProperty("role", role)
            _repolish(self.value_label)
        self.value_label.set_full_text(text)
        self.show()


class _SectionBox(QWidget):
    """One uppercase-headed metadata section (VIDEO / AUDIO / SUBTITLES / FILE)."""

    def __init__(
        self,
        icon_name: str,
        title: str,
        rows: list[QWidget],
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAutoFillBackground(False)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(14, 14)
        set_icon(self.icon_label, icon_name, "accent-text", 14)
        self.heading_label = QLabel(title.upper())
        self.heading_label.setProperty("role", "inspector-section")
        self.count_label = QLabel()
        self.count_label.setProperty("role", "inspector-count")
        self.count_label.hide()

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        hdr.addWidget(self.icon_label)
        hdr.addWidget(self.heading_label)
        hdr.addStretch(1)
        hdr.addWidget(self.count_label)

        self._col = QVBoxLayout(self)
        self._col.setContentsMargins(0, 0, 0, 0)
        self._col.setSpacing(3)
        self._col.addLayout(hdr)
        for widget in rows:
            self._col.addWidget(widget)

    def set_header(self, icon_name: str, title: str) -> None:
        set_icon(self.icon_label, icon_name, "accent-text", 14)
        self.heading_label.setText(title.upper())

    def set_row_gap(self, px: int) -> None:
        self._col.setSpacing(px)

    def set_count(self, text: str) -> None:
        self.count_label.setText(text)
        self.count_label.setVisible(bool(text))


class NowPlayingView(QWidget):
    """Playing File Information Structured Spec Inspector (spec 3.3, M11.34).

    Adapts across ``Beside`` (vertical stack), ``Below`` (3-column compact grid, no eyebrow when
    playing), and ``Overlay`` (3-column grid with ``FILE INFO`` eyebrow), plus a responsive
    single-column fallback below 620 px and ``Nothing playing`` empty states.
    """

    whyRequested = Signal()
    subtitleDialogRequested = Signal()
    collapseRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAutoFillBackground(False)
        self._layout_mode: NowPlayingLayout = NowPlayingLayout.OVERLAY
        self._empty: bool = True
        self._width_tier: str = "wide"
        self._built_key: tuple[NowPlayingLayout, bool, str] | None = None
        self._delay_ms: int = 0
        self._has_device: bool = False
        self._show_video: bool = False
        self._show_audio: bool = False
        self._show_subs: bool = False
        self._show_file: bool = False
        self._pipeline_text: str = ""

        # Collapse / close button (owned here so it sits in the panel's top header row)
        self.collapse_button = ActionToolButton(self)
        self.collapse_button.setObjectName("PanelCollapseButton")
        self.collapse_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.collapse_button.clicked.connect(self.collapseRequested)

        # Header widgets
        self.eyebrow = QLabel(_tr("NOW PLAYING"), self)
        self.eyebrow.setProperty("role", "inspector-eyebrow")
        self.title = ElidedLabel(_tr("Nothing playing"))
        self.title.setParent(self)
        self.title.setProperty("role", "inspector-title")
        self.device = QLabel(self)
        self.device.setProperty("role", "caption")
        self.badge = ClickableBadge()
        self.badge.setParent(self)
        self.badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.badge.clicked.connect(self.whyRequested)
        self.why_button = QPushButton(_tr("Why?"), self)
        self.why_button.setProperty("variant", "link")
        self.why_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.why_button.clicked.connect(self.whyRequested)
        self.pipeline_wrap = QLabel(self)
        self.pipeline_wrap.setProperty("role", "inspector-pipeline")
        self.pipeline_wrap.setWordWrap(True)
        self.pipeline_elided = ElidedLabel()
        self.pipeline_elided.setParent(self)
        self.pipeline_elided.setProperty("role", "caption")

        # Hairline dividers
        self.header_divider = _make_divider(self)
        self._div_audio = _make_divider(self)
        self._div_subs = _make_divider(self)
        self._div_file = _make_divider(self)

        # VIDEO section
        self.video_codec_row = _KvRow(_tr("Codec"))
        self.video_picture_row = _KvRow(_tr("Picture"), tnum=True)
        self.video_range_row = _KvRow(_tr("Range"))
        self.video_bitrate_row = _KvRow(_tr("Bitrate"), tnum=True)
        self.video_codec_value = self.video_codec_row.value_label
        self.video_picture_value = self.video_picture_row.value_label
        self.video_range_value = self.video_range_row.value_label
        self.video_bitrate_value = self.video_bitrate_row.value_label
        self.video_section = _SectionBox(
            "film",
            _tr("Video"),
            [
                self.video_codec_row,
                self.video_picture_row,
                self.video_range_row,
                self.video_bitrate_row,
            ],
            parent=self,
        )

        # AUDIO section
        self.audio_track_row = _KvRow(_tr("Track"))
        self.audio_format_row = _KvRow(_tr("Format"), tnum=True)
        self.audio_track_value = self.audio_track_row.value_label
        self.audio_format_value = self.audio_format_row.value_label
        self.audio_section = _SectionBox(
            "audio-lines",
            _tr("Audio"),
            [self.audio_track_row, self.audio_format_row],
            parent=self,
        )
        self.audio_count_label = self.audio_section.count_label

        # SUBTITLES section (Active + Delay with "Adjust..." link)
        self.sub_active_row = _KvRow(_tr("Active"))
        self.sub_active_value = self.sub_active_row.value_label
        self.sub_delay_row = QWidget()
        self.sub_delay_row.setAutoFillBackground(False)
        delay_key = QLabel(_tr("Delay"))
        delay_key.setProperty("role", "inspector-key")
        delay_key.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.sub_delay_value = QLabel()
        self.sub_delay_value.setProperty("role", "inspector-value")
        _enable_tnum(self.sub_delay_value)
        self.adjust_button = QPushButton(_tr("Adjust..."))
        self.adjust_button.setProperty("variant", "link")
        self.adjust_button.setProperty("subtle", "true")
        self.adjust_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.adjust_button.setAccessibleName(_tr("Adjust subtitle delay and style"))
        self.adjust_button.setToolTip(_tr("Subtitle delay and style"))
        self.adjust_button.setProperty(SHORTCUT, "Ctrl+Shift+S")
        self.adjust_button.clicked.connect(self.subtitleDialogRequested)
        delay_lay = QHBoxLayout(self.sub_delay_row)
        delay_lay.setContentsMargins(0, 0, 0, 0)
        delay_lay.setSpacing(SPACING["s2"])
        delay_lay.addWidget(delay_key)
        delay_lay.addStretch(1)
        delay_lay.addWidget(self.sub_delay_value)
        delay_lay.addWidget(self.adjust_button)
        self.subtitles_section = _SectionBox(
            "captions",
            _tr("Subtitles"),
            [self.sub_active_row, self.sub_delay_row],
            parent=self,
        )
        self.sub_count_label = self.subtitles_section.count_label

        # FILE section
        self.file_container_row = _KvRow(_tr("Container"), tnum=True)
        self.file_length_row = _KvRow(_tr("Length"), tnum=True)
        self.file_chapters_row = _KvRow(_tr("Chapters"))
        self.file_container_value = self.file_container_row.value_label
        self.file_length_value = self.file_length_row.value_label
        self.file_chapters_value = self.file_chapters_row.value_label
        self.file_section = _SectionBox(
            "info",
            _tr("File"),
            [self.file_container_row, self.file_length_row, self.file_chapters_row],
            parent=self,
        )

        # Persistent 3-column containers (used in horizontal Below / Overlay)
        self._col1 = QWidget(self)
        self._col2 = QWidget(self)
        self._col3 = QWidget(self)
        self._col1_lay = QVBoxLayout(self._col1)
        self._col2_lay = QVBoxLayout(self._col2)
        self._col3_lay = QVBoxLayout(self._col3)
        for col, lay in (
            (self._col1, self._col1_lay),
            (self._col2, self._col2_lay),
            (self._col3, self._col3_lay),
        ):
            col.setAutoFillBackground(False)
            col.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(0)

        # Empty state container
        self.empty_box = QWidget(self)
        self.empty_box.setAutoFillBackground(False)
        self.empty_icon = QLabel()
        self.empty_icon.setFixedSize(32, 32)
        set_icon(self.empty_icon, "film", "text-muted", 32)
        self.empty_heading = QLabel(_tr("Nothing playing"))
        self.empty_heading.setProperty("role", "body-strong")
        self.empty_hint = QLabel(_tr("Play a file to see its stream and cast details."))
        self.empty_hint.setProperty("role", "secondary")
        self._empty_text_wrap = QWidget()
        self._empty_text_wrap.setAutoFillBackground(False)
        self._empty_text_col = QVBoxLayout(self._empty_text_wrap)
        self._empty_text_col.setContentsMargins(0, 0, 0, 0)
        self._empty_text_col.setSpacing(2)
        self._empty_text_col.addWidget(self.empty_heading)
        self._empty_text_col.addWidget(self.empty_hint)
        self._empty_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.empty_box)
        self._empty_layout.setContentsMargins(0, 8, 0, 8)
        self._empty_layout.setSpacing(SPACING["s3"])

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(SPACING["s2"])
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self._configure_collapse_button()
        self._rebuild_layout()
        self._sync_visibility()

    @property
    def is_empty(self) -> bool:
        return self._empty

    @property
    def is_vertical(self) -> bool:
        return self._layout_mode is NowPlayingLayout.BESIDE or self._width_tier == "narrow"

    @property
    def pipeline_text(self) -> str:
        return self._pipeline_text

    def set_layout_mode(self, mode: NowPlayingLayout) -> None:
        if mode is self._layout_mode:
            return
        self._layout_mode = mode
        self._configure_collapse_button()
        self._update_width_tier()
        self._rebuild_layout()
        self._sync_visibility()

    def _configure_collapse_button(self) -> None:
        beside = self._layout_mode is NowPlayingLayout.BESIDE
        overlay = self._layout_mode is NowPlayingLayout.OVERLAY
        size = 28 if beside else 26
        chevron = "chevron-right" if beside else "chevron-down"
        self.collapse_button.setFixedSize(size, size)
        self.collapse_button.setProperty("compact", "false" if beside else "true")
        _repolish(self.collapse_button)
        set_icon(self.collapse_button, chevron, "text-secondary", ICON["sm"])
        if overlay:
            self.collapse_button.setAccessibleName(_tr("Close file info"))
            self.collapse_button.setToolTip(_tr("Close file info"))
            self.collapse_button.setProperty(SHORTCUT, "Esc")
        else:
            self.collapse_button.setAccessibleName(_tr("Hide playing file info"))
            self.collapse_button.setToolTip(_tr("Hide file info"))
            self.collapse_button.setProperty(SHORTCUT, "Ctrl+I")

    def _compute_width_tier(self) -> str:
        if self._layout_mode is NowPlayingLayout.BESIDE:
            return "vertical"
        w = self.width()
        if w <= 0 or w >= PANEL_WIDE_BREAKPOINT:
            return "wide"
        if w >= PANEL_SINGLE_COL_BELOW:
            return "medium"
        return "narrow"

    def _update_width_tier(self) -> bool:
        tier = self._compute_width_tier()
        if tier == self._width_tier:
            return False
        self._width_tier = tier
        return True

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self.isVisible() and self._update_width_tier():
            self._rebuild_layout()
            self._sync_visibility()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._update_width_tier():
            self._rebuild_layout()
            self._sync_visibility()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() is QEvent.Type.LocaleChange:
            self._render_delay()

    def _configure_empty_box(self, horizontal: bool) -> None:
        _clear_layout(self._empty_layout)
        if horizontal:
            self._empty_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._empty_layout.setContentsMargins(0, 8, 0, 8)
            self._empty_layout.setSpacing(SPACING["s3"])
            self._empty_text_col.setSpacing(2)
            self.empty_heading.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            )
            self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.empty_hint.setWordWrap(False)
            self._empty_layout.addStretch(1)
            self._empty_layout.addWidget(self.empty_icon, 0, Qt.AlignmentFlag.AlignVCenter)
            self._empty_layout.addWidget(self._empty_text_wrap, 0, Qt.AlignmentFlag.AlignVCenter)
            self._empty_layout.addStretch(1)
        else:
            self._empty_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._empty_layout.setContentsMargins(
                SPACING["s2"], SPACING["s6"], SPACING["s2"], SPACING["s6"]
            )
            self._empty_layout.setSpacing(SPACING["s2"])
            self._empty_text_col.setSpacing(SPACING["s2"])
            self.empty_heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.empty_hint.setWordWrap(True)
            self._empty_layout.addStretch(1)
            self._empty_layout.addWidget(self.empty_icon, 0, Qt.AlignmentFlag.AlignHCenter)
            self._empty_layout.addWidget(self._empty_text_wrap)
            self._empty_layout.addStretch(1)

    def _rebuild_layout(self) -> None:
        key = (self._layout_mode, self._empty, self._width_tier)
        if key == self._built_key:
            return
        self._built_key = key

        _clear_layout(self._root)
        _clear_layout(self._col1_lay)
        _clear_layout(self._col2_lay)
        _clear_layout(self._col3_lay)

        overlay = self._layout_mode is NowPlayingLayout.OVERLAY
        below = self._layout_mode is NowPlayingLayout.BELOW
        self._root.setSpacing(SPACING["s2"] if overlay else 6)

        if self._empty:
            self.eyebrow.setText(_tr("NOW PLAYING"))
            hdr = QHBoxLayout()
            hdr.setContentsMargins(0, 0, 0, 0)
            hdr.setSpacing(SPACING["s2"])
            hdr.addWidget(self.eyebrow)
            hdr.addStretch(1)
            hdr.addWidget(self.collapse_button)
            self._root.addLayout(hdr)
            self._configure_empty_box(horizontal=self._layout_mode is not NowPlayingLayout.BESIDE)
            self._root.addWidget(self.empty_box, 1)
            return

        self.eyebrow.setText(_tr("FILE INFO"))
        if self.is_vertical:
            for sec in (
                self.video_section,
                self.audio_section,
                self.subtitles_section,
                self.file_section,
            ):
                sec.set_row_gap(3)
            hdr_block = QVBoxLayout()
            hdr_block.setContentsMargins(0, 0, 0, 0)
            hdr_block.setSpacing(3)
            hdr = QHBoxLayout()
            hdr.setContentsMargins(0, 0, 0, 0)
            hdr.setSpacing(SPACING["s2"])
            hdr.addWidget(self.eyebrow)
            hdr.addStretch(1)
            hdr.addWidget(self.collapse_button)
            hdr_block.addLayout(hdr)
            hdr_block.addWidget(self.title)
            hdr_block.addWidget(self.device)
            badge_row = QHBoxLayout()
            badge_row.setContentsMargins(0, 0, 0, 0)
            badge_row.setSpacing(SPACING["s2"])
            badge_row.addWidget(self.badge)
            badge_row.addWidget(self.why_button)
            badge_row.addStretch(1)
            hdr_block.addSpacing(2)
            hdr_block.addLayout(badge_row)
            hdr_block.addSpacing(1)
            hdr_block.addWidget(self.pipeline_wrap)
            self._root.addLayout(hdr_block)
            self._root.addWidget(self.header_divider)
            self._root.addWidget(self.video_section)
            self._root.addWidget(self._div_audio)
            self._root.addWidget(self.audio_section)
            self._root.addWidget(self._div_subs)
            self._root.addWidget(self.subtitles_section)
            self._root.addWidget(self._div_file)
            self._root.addWidget(self.file_section)
            self._root.addStretch(1)
        else:
            row_gap = 2 if below else 4
            for sec in (
                self.video_section,
                self.audio_section,
                self.subtitles_section,
                self.file_section,
            ):
                sec.set_row_gap(row_gap)
            hdr_block = QVBoxLayout()
            hdr_block.setContentsMargins(0, 0, 0, 0)
            hdr_block.setSpacing(3)
            if overlay:
                eyebrow_row = QHBoxLayout()
                eyebrow_row.setContentsMargins(0, 0, 0, 0)
                eyebrow_row.setSpacing(SPACING["s2"])
                eyebrow_row.addWidget(self.eyebrow)
                eyebrow_row.addStretch(1)
                eyebrow_row.addWidget(self.collapse_button)
                hdr_block.addLayout(eyebrow_row)
            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            top.setSpacing(SPACING["s2"] if self._width_tier == "medium" else SPACING["s3"])
            top.addWidget(self.title, 1)
            top.addWidget(self.device)
            top.addWidget(self.badge)
            top.addWidget(self.why_button)
            if below:
                top.addWidget(self.collapse_button)
            hdr_block.addLayout(top)
            hdr_block.addWidget(self.pipeline_elided)
            self._root.addLayout(hdr_block)
            self._root.addWidget(self.header_divider)

            self._col1_lay.addWidget(self.video_section)
            self._col1_lay.addStretch(1)
            self._col2_lay.setSpacing(4 if below else 6)
            self._col2_lay.addWidget(self.audio_section)
            self._col2_lay.addWidget(self.subtitles_section)
            self._col2_lay.addStretch(1)
            self._col3_lay.addWidget(self.file_section)
            self._col3_lay.addStretch(1)

            grid = QHBoxLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(SPACING["s4"] if self._width_tier == "medium" else SPACING["s5"])
            grid.addWidget(self._col1, 1)
            grid.addWidget(self._col2, 1)
            grid.addWidget(self._col3, 1)
            self._root.addLayout(grid, 1)

        # Reparenting between column containers and self can leave WA_UpdatesDisabled set under QSS.
        for sec in (
            self.video_section,
            self.audio_section,
            self.subtitles_section,
            self.file_section,
        ):
            sec.setUpdatesEnabled(True)

        self.setTabOrder(self.collapse_button, self.badge)
        self.setTabOrder(self.badge, self.why_button)
        self.setTabOrder(self.why_button, self.adjust_button)

    def _sync_visibility(self) -> None:
        self.collapse_button.show()
        if self._empty:
            self.eyebrow.show()
            self.empty_box.show()
            for w in (
                self.title,
                self.device,
                self.badge,
                self.why_button,
                self.pipeline_wrap,
                self.pipeline_elided,
                self.header_divider,
                self.video_section,
                self.audio_section,
                self.subtitles_section,
                self.file_section,
                self._div_audio,
                self._div_subs,
                self._div_file,
                self._col1,
                self._col2,
                self._col3,
            ):
                w.hide()
            return

        self.empty_box.hide()
        vertical = self.is_vertical
        show_eyebrow = vertical or self._layout_mode is NowPlayingLayout.OVERLAY
        self.eyebrow.setVisible(show_eyebrow)
        self.title.show()
        self.device.setVisible(self._has_device)
        self.badge.setVisible(self.badge.mode is not None)
        self.why_button.setVisible(self.badge.mode is not None)
        has_pipe = bool(self._pipeline_text)
        self.pipeline_wrap.setVisible(vertical and has_pipe)
        self.pipeline_elided.setVisible((not vertical) and has_pipe)

        any_section = self._show_video or self._show_audio or self._show_subs or self._show_file
        self.header_divider.setVisible(any_section)
        self.video_section.setVisible(self._show_video)
        self.audio_section.setVisible(self._show_audio)
        self.subtitles_section.setVisible(self._show_subs)
        self.file_section.setVisible(self._show_file)

        if vertical:
            self._col1.hide()
            self._col2.hide()
            self._col3.hide()
            self._div_audio.setVisible(self._show_audio and self._show_video)
            self._div_subs.setVisible(self._show_subs and (self._show_video or self._show_audio))
            self._div_file.setVisible(
                self._show_file and (self._show_video or self._show_audio or self._show_subs)
            )
        else:
            self._div_audio.hide()
            self._div_subs.hide()
            self._div_file.hide()
            self._col1.setVisible(self._show_video)
            self._col2.setVisible(self._show_audio or self._show_subs)
            self._col3.setVisible(self._show_file)

    def _render_delay(self) -> None:
        text = signed_seconds(self.locale(), self._delay_ms / 1000) + " s"
        self.sub_delay_value.setText(text)
        self.sub_delay_value.setAccessibleName(_tr("Subtitle delay {value}").format(value=text))

    def show_state(self, s: Snapshot, m: UiMemory, now: float) -> None:
        empty = inspector_empty(s)
        self._empty = empty
        if empty:
            self.title.set_full_text(_tr("Nothing playing"))
            self.device.setText("")
            self._has_device = False
            self.badge.mode = None
            self._pipeline_text = ""
            self._show_video = self._show_audio = self._show_subs = self._show_file = False
            self._rebuild_layout()
            self._sync_visibility()
            return

        title = playing_title(s)
        self.title.set_full_text(title if title is not None else _tr("Nothing playing"))
        device = selected_device(s)
        self._has_device = device is not None
        self.device.setText(_tr("on {device}").format(device=device.name) if device else "")

        plan = s.plan.plan if s.plan is not None else None
        mode = derived.mode(s)
        if mode is not None:
            self.badge.set_mode(mode)
        else:
            self.badge.mode = None

        pipe = format_pipeline(plan, s.media) if plan is not None else ""
        self._pipeline_text = pipe
        self.pipeline_wrap.setText(pipe)
        self.pipeline_elided.set_full_text(pipe)

        media = s.media
        if media is not None and media.video is not None:
            self._show_video = True
            v = media.video
            self.video_codec_row.set_value(format_video_codec(v))
            self.video_picture_row.set_value(format_video_picture(v))
            range_text, is_hdr = format_video_range(v)
            self.video_range_row.set_value(range_text, accent=is_hdr)
            self.video_bitrate_row.set_value(format_bitrate(v.bit_rate))
        else:
            self._show_video = False

        if media is not None and media.audio is not None:
            self._show_audio = True
            a = media.audio
            self.audio_section.set_count(format_audio_count(s.tracks))
            self.audio_track_row.set_value(format_audio_track(a))
            self.audio_format_row.set_value(format_audio_format(a))
        else:
            self._show_audio = False

        self._show_subs = True
        self.subtitles_section.set_count(format_subtitle_count(s.tracks))
        self.sub_active_row.set_value(format_subtitle_active(s.tracks, plan))
        self._delay_ms = s.tracks.subtitle_delay_ms
        self._render_delay()
        self.sub_delay_row.setVisible(s.tracks.subtitle_id is not None)

        if media is not None:
            self._show_file = True
            if media.source is not None:
                self.file_section.set_header("globe", _tr("Source"))
                self.file_container_row.set_key(_tr("Site"))
                self.file_container_row.set_value(media.source.domain)
                self.file_length_row.set_key(_tr("Server"))
                self.file_length_row.set_value(media.source.server_label)
                self.file_chapters_row.set_key(_tr("Sent from"))
                self.file_chapters_row.set_value(media.source.browser)
            else:
                self.file_section.set_header("info", _tr("File"))
                self.file_container_row.set_key(_tr("Container"))
                self.file_container_row.set_value(format_file_container(media))
                self.file_length_row.set_key(_tr("Length"))
                self.file_length_row.set_value(format_file_length(media))
                self.file_chapters_row.set_key(_tr("Chapters"))
                self.file_chapters_row.set_value(format_chapters(media.chapter_count))
        else:
            self._show_file = False

        self._rebuild_layout()
        self._sync_visibility()
