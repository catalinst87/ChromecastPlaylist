"""Player bar, seek slider and now-playing panel content (desktop spec 3.3, 5.7, 6; M6.4).

The widgets render ``Snapshot`` + ``UiMemory`` and emit ``Command`` intents; the main window
dispatches them. Which control is enabled is one pure function, :func:`controls`, so the rules
of spec 5.7 and 6 live in one place.
"""

import contextlib
from dataclasses import dataclass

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
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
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
    SetSubtitleDelay,
    SetVolume,
    Stop,
)
from chromecastplaylist.core.events import (
    PlayerState,
    PlaylistInfo,
    Progress,
    QueueEntry,
    Snapshot,
    ThumbnailInfo,
    TrackState,
)
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.core.playlists import RepeatMode
from chromecastplaylist.core.thumbnails import frame_rect, sheet_path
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
CENTRE_WIDTH = {False: 520, True: 360}  # by narrow; wide shrinks to 360 when the bar is short
STACK_BELOW = 480  # now-playing panel narrower than this stacks the thumbnail on top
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


def current_entry(s: Snapshot) -> QueueEntry | None:
    return next((e for e in s.queue.entries if e.item_id == s.queue.current_item_id), None)


def active_playlist(s: Snapshot) -> PlaylistInfo | None:
    return next((p for p in s.playlists.playlists if p.playlist_id == s.playlists.active_id), None)


def status_line(s: Snapshot, m: UiMemory, now: float) -> str:
    """The text under the title (spec 5.7), first match wins."""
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
    return Controls(
        has_device=has_device,
        play=(transport or released) and bool(s.queue.entries),
        transport=transport,
        playlist=transport and active_playlist(s) is not None,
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
        self.expand_button = _round("chevron-up", CONTROL["button-md"], _tr("Now playing"))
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
        left_box.setMinimumWidth(200)
        left.setContentsMargins(0, 0, 0, 0)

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
        self.centre_box.setMinimumWidth(CENTRE_WIDTH[True])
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
        self.centre_box.setMaximumWidth(CENTRE_WIDTH[narrow])
        self._centre_layout.invalidate()
        for w in (self.stop_button, self.subtitles_button, self.audio_button):
            w.setVisible(not narrow)  # these move into the now-playing panel (spec 3.2)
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
        entry = current_entry(s)
        loaded = not derived.nothing_loaded(s)
        self.title.set_full_text(
            entry.title if loaded and entry is not None else _tr("Nothing playing")
        )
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
        _enable(self.shuffle_button, c.playlist, shuffle_name, c.has_device)
        self.repeat_button.setChecked(self._repeat is not RepeatMode.OFF)
        self.repeat_button.setAccessibleName(repeat_name)
        set_icon(
            self.repeat_button,
            "repeat-1" if self._repeat is RepeatMode.ONE else "repeat",
            "text" if self._repeat is RepeatMode.OFF else "accent-text",  # on: accent (spec 2)
        )
        _enable(self.repeat_button, c.playlist, repeat_name, c.has_device)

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
    """The mode badge; a click opens "Why transcoding?" (the "Why?" link is the keyboard path)."""

    clicked = Signal()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class DelayRow(QWidget):
    """Inline subtitle delay in the now-playing panel (spec 3.3 sketch, M6.12.9e):
    ``[-1 s] [-0.1 s] +0.0 s [+0.1 s] [+1 s]``. Steps add up and one ``SetSubtitleDelay`` goes
    out 400 ms after the last click (each one reloads); the core's echo shows when idle."""

    commandRequested = Signal(object)  # Command

    def __init__(self) -> None:
        super().__init__()
        self.value_ms = 0  # what the row shows: the pending value, else the core's
        self.core_ms = 0
        self._timer = QTimer(self, singleShot=True, interval=DELAY_DEBOUNCE_MS)
        self._timer.timeout.connect(self._send)
        self.caption = QLabel(_tr("Delay"))
        self.caption.setProperty("role", "secondary")
        self.value = QLabel()
        self.value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.buttons: list[tuple[QPushButton, float]] = []
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(SPACING["s1"])
        for step in DELAY_STEPS:
            button = QPushButton()
            button.setProperty("compact", "true")
            button.clicked.connect(lambda _=False, s=step: self.step(s))
            self.buttons.append((button, step))
        widgets = [self.caption, *(b for b, _ in self.buttons)]
        widgets.insert(3, self.value)  # caption, -1, -0.1, value, +0.1, +1
        for widget in widgets:
            row.addWidget(widget)
        row.addStretch(1)
        self._label()
        self.show_tracks(TrackState(), True)

    def _label(self) -> None:
        locale = self.locale()
        for button, step in self.buttons:
            # no unit on the steps: the row must fit the 306 px panel Beside the list
            button.setText(step_text(locale, step, ""))
            button.setAccessibleName(
                _tr("Subtitle delay {step}").format(step=step_text(locale, step))
            )
        self._render()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() is QEvent.Type.LocaleChange:
            self._label()

    def show_tracks(self, tracks: TrackState, enabled: bool) -> None:
        """Disabled without subtitles, without a device and while a switch runs."""
        on = enabled and tracks.subtitle_id is not None
        self.setEnabled(on)
        self.setToolTip("" if on else _tr("Turn subtitles on to adjust the delay"))
        self.core_ms = tracks.subtitle_delay_ms
        if not on:
            self._timer.stop()  # the pending value has nothing to apply to
        if not self._timer.isActive():  # the user's pending value wins over an echo
            self.value_ms = self.core_ms
            self._render()

    def step(self, seconds: float) -> None:
        limit = round(MAX_DELAY_S * 1000)
        self.value_ms = min(max(self.value_ms + round(seconds * 1000), -limit), limit)
        self._render()
        self._timer.start()

    def _render(self) -> None:
        text = signed_seconds(self.locale(), self.value_ms / 1000) + " s"
        self.value.setText(text)
        self.value.setAccessibleName(_tr("Subtitle delay {value}").format(value=text))

    def _send(self) -> None:
        if self.value_ms != self.core_ms:
            self.commandRequested.emit(SetSubtitleDelay(self.value_ms))


class NowPlayingView(QWidget):
    """Content of the now-playing panel (spec 3.3; M6.4.2): thumbnail, title, device, badge,
    Stop, the Audio / Subtitles track buttons (M6.6; menus set by the main window) and the
    inline delay row (M6.12.9e)."""

    commandRequested = Signal(object)  # Command
    whyRequested = Signal()

    THUMB = (160, 90)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAutoFillBackground(False)
        self.thumbnail = QLabel()
        self.thumbnail.setObjectName("Thumbnail")
        self.thumbnail.setProperty("card", "true")
        self.thumbnail.setFixedSize(*self.THUMB)
        self.thumbnail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail.setAccessibleName(_tr("Thumbnail"))
        set_icon(self.thumbnail, "brand", "accent-text", 48)  # until M8.2 thumbnails
        self.title = ElidedLabel(_tr("Nothing playing"))
        self.title.setProperty("role", "card-title")
        self.device = QLabel()
        self.device.setProperty("role", "secondary")
        self.badge = ClickableBadge()
        self.badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.badge.hide()
        self.badge.clicked.connect(self.whyRequested)
        self.why_button = QPushButton(_tr("Why?"))
        self.why_button.setProperty("variant", "link")
        self.why_button.hide()
        self.why_button.clicked.connect(self.whyRequested)
        self.stop_button = _round("square", CONTROL["button-sm"], _tr("Stop"))
        self.stop_button.clicked.connect(lambda: self.commandRequested.emit(Stop()))
        self.audio_button = QPushButton(_tr("Audio"))
        self.subtitles_button = QPushButton(_tr("Subtitles"))
        # Beside the list (stacked, about 300 px) Audio and Subtitles do not fit on one row next
        # to Stop: they stack in a column of equal width (M6.6 review).
        self._tracks = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._tracks.setSpacing(SPACING["s2"])
        self._tracks.addWidget(self.audio_button)
        self._tracks.addWidget(self.subtitles_button)
        controls_row = QHBoxLayout()
        controls_row.setSpacing(SPACING["s2"])
        controls_row.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignTop)
        controls_row.addLayout(self._tracks)
        controls_row.addStretch(1)
        self.delay_row = DelayRow()
        # Its width never decides when the panel stacks: about 256 px fits both the stacked
        # panel (at least 268 inside) and the row layout (480 - thumbnail = 304).
        self.delay_row.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.delay_row.commandRequested.connect(self.commandRequested)

        title_row = QHBoxLayout()
        title_row.setSpacing(SPACING["s3"])
        title_row.addWidget(self.title)
        title_row.addWidget(self.badge)
        title_row.addWidget(self.why_button)
        title_row.addStretch(1)
        text = QVBoxLayout()
        text.setSpacing(SPACING["s1"])
        text.addLayout(title_row)
        text.addWidget(self.device)
        text.addSpacing(SPACING["s2"])
        text.addLayout(controls_row)
        text.addWidget(self.delay_row)
        text.addStretch(1)
        self._row = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(SPACING["s4"])
        self._row.addWidget(self.thumbnail, 0, Qt.AlignmentFlag.AlignTop)
        self._row.addLayout(text, 1)
        # In the panel's scroll area (M6.12.9) take the viewport width, never the one-row
        # minimum: else the view stays wider than the panel, never stacks and is cut (review).
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def _controls_width(self) -> int:
        """Width Stop and the two track buttons need on one row."""
        buttons = (self.stop_button, self.audio_button, self.subtitles_button)
        return sum(b.minimumSizeHint().width() for b in buttons) + 2 * SPACING["s2"]

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        # Beside the list (about 340 px) the title gets no room next to the thumbnail: stack.
        # Long track names can need more than STACK_BELOW on one row: stack then too.
        controls = self._controls_width()
        stack = self.width() < max(STACK_BELOW, self.THUMB[0] + SPACING["s4"] + controls)
        down, across = QBoxLayout.Direction.TopToBottom, QBoxLayout.Direction.LeftToRight
        self._row.setDirection(down if stack else across)
        # the track buttons stay on one row whenever they fit (Overlay at 800 px)
        self._tracks.setDirection(down if self.width() < controls else across)

    def show_state(self, s: Snapshot, m: UiMemory, now: float) -> None:
        c = controls(s, m, now)
        entry = current_entry(s)
        loaded = not derived.nothing_loaded(s)
        self.title.set_full_text(
            entry.title if loaded and entry is not None else _tr("Nothing playing")
        )
        device = selected_device(s)
        self.device.setText(
            _tr("on {device}").format(device=device.name) if loaded and device else ""
        )
        mode = derived.mode(s)
        self.why_button.setVisible(mode is not None)
        if mode is None:
            self.badge.hide()
        else:
            self.badge.set_mode(mode)
            self.badge.show()
        _enable(self.stop_button, c.stop, _tr("Stop"), c.has_device)
        idle = derived.switching(m, s, now) is None
        self.delay_row.show_tracks(s.tracks, c.has_device and idle)
