"""Track popups, the subtitle Delay and style dialog (desktop spec 5.8; M6.6.1) and the
"Why transcoding?" panel (spec 5.9; M6.6.2).

The widgets render ``TrackState`` / ``Settings`` / ``PlanInfo`` and emit ``Command`` intents; the
main window dispatches them. The ffmpeg command with full paths comes from the Qt-only query
``CoreBridge.ffmpeg_command()`` (decision 2026-11-18): ``PlanInfo.command`` has file names only.
"""

import dataclasses
import itertools
from collections.abc import Callable

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QLocale,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QHideEvent,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.commands import (
    Command,
    SelectAudio,
    SelectSubtitle,
    SetSubtitleDelay,
    UpdateSettings,
)
from chromecastplaylist.core.events import PlanInfo, Track, TrackKind, TrackState
from chromecastplaylist.core.models import COPY, PlayMode
from chromecastplaylist.core.subtitle_style import (
    MAX_FONT_SCALE,
    MAX_POSITION_PERCENT,
    MIN_FONT_SCALE,
    EdgeType,
    FontFamily,
    FontStyle,
    SubtitleStyle,
)
from chromecastplaylist.core.track_select import language_key
from chromecastplaylist.ui.derived import SwitchKind
from chromecastplaylist.ui.icons import set_action_icon
from chromecastplaylist.ui.player import (
    DELAY_DEBOUNCE_MS,
    DELAY_STEPS,
    MAX_DELAY_S,
    ModeBadge,
    TrackButton,
    signed_seconds,
    step_text,
)
from chromecastplaylist.ui.theme import apply_glass_menu, color, install_combo_dropdown_style
from chromecastplaylist.ui.theme.tokens import RADIUS

STYLE_DEBOUNCE_MS = 300
POSITION_DEBOUNCE_MS = 700  # a position change can reload (spec 5.8.1)
FIRST_CUSTOM_HEIGHT = 80  # the Height slider's value until the user picks one
_INSET = 4  # px the preview keeps the text inside its frame
WHITE, YELLOW, BLACK = "#FFFFFFFF", "#FFFF00FF", "#000000FF"
_LAYOUTS = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}
_SUB_CODECS = {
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
_EDGES = (
    (EdgeType.NONE, "None"),
    (EdgeType.OUTLINE, "Outline"),
    (EdgeType.DROP_SHADOW, "Drop shadow"),
    (EdgeType.RAISED, "Raised"),
    (EdgeType.DEPRESSED, "Depressed"),
)
_FAMILIES: tuple[tuple[FontFamily | None, str], ...] = (
    (None, "TV default"),
    (FontFamily.SANS_SERIF, "Sans serif"),
    (FontFamily.MONOSPACED_SANS_SERIF, "Monospaced sans serif"),
    (FontFamily.SERIF, "Serif"),
    (FontFamily.MONOSPACED_SERIF, "Monospaced serif"),
    (FontFamily.CASUAL, "Casual"),
    (FontFamily.CURSIVE, "Cursive"),
    (FontFamily.SMALL_CAPITALS, "Small capitals"),
)
_FONT_STYLES = (
    (FontStyle.NORMAL, "Regular"),
    (FontStyle.BOLD, "Bold"),
    (FontStyle.ITALIC, "Italic"),
    (FontStyle.BOLD_ITALIC, "Bold italic"),
)
# preview stand-ins for the Cast generic families (fontconfig names first, spec 5.8.1)
_PREVIEW_FAMILIES: dict[FontFamily, tuple[tuple[str, ...], QFont.StyleHint]] = {
    FontFamily.SANS_SERIF: (("sans-serif",), QFont.StyleHint.SansSerif),
    FontFamily.MONOSPACED_SANS_SERIF: (("monospace",), QFont.StyleHint.Monospace),
    FontFamily.SERIF: (("serif",), QFont.StyleHint.Serif),
    FontFamily.MONOSPACED_SERIF: (("Courier New", "Liberation Mono"), QFont.StyleHint.TypeWriter),
    FontFamily.CASUAL: (("Comic Neue", "Comic Sans MS"), QFont.StyleHint.Cursive),
    FontFamily.CURSIVE: (("cursive",), QFont.StyleHint.Cursive),
    FontFamily.SMALL_CAPITALS: (("sans-serif",), QFont.StyleHint.SansSerif),
}
_TRANSCODING = frozenset({PlayMode.AUDIO_TRANSCODE, PlayMode.VIDEO_TRANSCODE})
_SUMMARY = {
    PlayMode.DIRECT: "The file plays as it is.",
    PlayMode.REMUX: "The file is repackaged for the device. No quality is lost.",
    PlayMode.AUDIO_TRANSCODE: "The audio is converted for the device. The video is not touched.",
    PlayMode.VIDEO_TRANSCODE: "The video is converted for the device. This uses the CPU.",
}


def _tr(text: str) -> str:
    return QCoreApplication.translate("tracks", text)


# ---- pure helpers ----------------------------------------------------------------------------


def language_name(code: str | None) -> str:
    """``en`` / ``eng`` / ``fre`` -> "English" / "French"; unknown or None -> "Unknown language"."""
    key = language_key(code)
    language = QLocale.Language.AnyLanguage if key is None else QLocale.codeToLanguage(key)
    if language in (QLocale.Language.AnyLanguage, QLocale.Language.C):
        return _tr("Unknown language")
    return QLocale.languageToString(language)


def short_label(track: Track) -> str:
    """Language, plus the channel layout for audio: "English 5.1" (button names)."""
    name = language_name(track.language)
    layout = _LAYOUTS.get(track.channels or 0)
    return f"{name} {layout}" if track.kind is TrackKind.AUDIO and layout else name


def track_label(track: Track) -> str:
    """ "English - Commentary - 5.1 AC3 (Default, SDH)" (spec 5.8)."""
    parts = [language_name(track.language)]
    if track.title:
        parts.append(track.title)
    if track.kind is TrackKind.AUDIO:
        channels = track.channels
        layout = _LAYOUTS.get(channels or 0) or (
            _tr("{n} ch").format(n=channels) if channels else ""
        )
        parts.append(f"{layout} {track.codec.upper()}".strip())
    else:
        parts.append(_SUB_CODECS.get(track.codec.lower(), track.codec.upper()))
    markers = [
        _tr(text)
        for flag, text in (
            (track.default, "Default"),
            (track.forced, "Forced"),
            (track.hearing_impaired, "SDH"),
            (track.external, "External file"),
        )
        if flag
    ]
    label = " - ".join(p for p in parts if p)
    return f"{label} ({', '.join(markers)})" if markers else label


def tracks_of(state: TrackState, kind: TrackKind) -> list[Track]:
    return [t for t in state.available if t.kind is kind]


def selected(state: TrackState, kind: TrackKind) -> Track | None:
    wanted = state.audio_id if kind is TrackKind.AUDIO else state.subtitle_id
    return next((t for t in tracks_of(state, kind) if t.id == wanted), None)


def next_track(state: TrackState, kind: TrackKind) -> Command | None:
    """Shift+S / Shift+A: the command for the next track (subtitles cycle through Off)."""
    audio = kind is TrackKind.AUDIO
    ids: list[str | None] = [*([] if audio else [None]), *(t.id for t in tracks_of(state, kind))]
    if len(ids) < 2:
        return None
    current = state.audio_id if audio else state.subtitle_id
    at = ids.index(current) if current in ids else -1
    target = ids[(at + 1) % len(ids)]
    if audio:
        return None if target is None else SelectAudio(target)
    return SelectSubtitle(target)


def non_default(state: TrackState, kind: TrackKind) -> bool:
    """The 6 px dot (spec 5.7): the chosen track is not the file's default one."""
    track = selected(state, kind)
    return track is not None and not track.default


def style_colour(value: str) -> QColor:
    """``#RRGGBBAA`` (Cast) -> QColor."""
    c = QColor(value[:7])
    c.setAlpha(int(value[7:9], 16))
    return c


def cast_colour(c: QColor) -> str:
    """QColor -> ``#RRGGBBAA`` (Cast)."""
    return f"#{c.red():02X}{c.green():02X}{c.blue():02X}{c.alpha():02X}"


# ---- track menus -----------------------------------------------------------------------------


class TrackMenus(QObject):
    """The Subtitles and Audio menus (spec 5.8), shared by the player bar, the now-playing panel
    and the overflow menu; rebuilt from ``TrackState`` on every render."""

    commandRequested = Signal(object)  # Command
    styleRequested = Signal()  # "Delay and style..."

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.subtitles = QMenu(_tr("Subtitles"), parent)
        self.audio = QMenu(_tr("Audio"), parent)
        for menu in (self.subtitles, self.audio):
            apply_glass_menu(menu)
            menu.setToolTipsVisible(True)
        self.state = TrackState()
        self.enabled = True
        self.has_device = True
        self.buttons: list[tuple[QAbstractButton, TrackKind]] = []
        self._shown: tuple[TrackState, bool, bool] | None = None
        self.fill(self.state, True)

    def attach(self, button: QToolButton | QPushButton, kind: TrackKind) -> None:
        """Open this kind's menu from ``button`` and keep its state, name and text current."""
        button.setMenu(self.audio if kind is TrackKind.AUDIO else self.subtitles)
        self.buttons.append((button, kind))
        self._render_buttons()

    def fill(
        self, state: TrackState, enabled: bool, has_device: bool = True, *, force: bool = False
    ) -> None:
        """``enabled`` False without a device or while a switch runs (spec 5.7). Unchanged input
        is skipped: the window renders on every progress tick and an open menu must not flicker."""
        if not force and (state, enabled, has_device) == self._shown:
            return
        self._shown = (state, enabled, has_device)
        self.state, self.enabled, self.has_device = state, enabled, has_device
        self.subtitles.clear()
        off = self._add(
            self.subtitles,
            _tr("Off"),
            state.subtitle_id is None,
            SelectSubtitle(None),
            "captions-off",
        )
        off.setEnabled(enabled)
        for track in tracks_of(state, TrackKind.SUBTITLE):
            action = self._add(
                self.subtitles,
                track_label(track),
                track.id == state.subtitle_id,
                SelectSubtitle(track.id),
                "captions",
            )
            action.setEnabled(enabled)
            if track.needs_burn_in:
                note = _tr("Burned into the video, restarts playback")
                # shortcut: a QMenu row draws one line (the style draws the text with
                # TextSingleLine; "\n" becomes a space), so the note follows the label and is
                # the tooltip (M6.12.9f, decisions.md); upgrade with a custom popup for two lines.
                action.setText(f"{action.text()} - {note}")
                action.setToolTip(note)
        self.subtitles.addSeparator()
        # the window owns the Ctrl+Shift+S shortcut; the menu only shows it (after the tab)
        delay_action = self.subtitles.addAction(
            _tr("Delay and style...") + "\tCtrl+Shift+S", self.styleRequested.emit
        )
        set_action_icon(delay_action, "sliders-horizontal")
        load = self.subtitles.addAction(_tr("Load subtitle file..."))
        set_action_icon(load, "file-plus")
        load.setEnabled(False)  # needs AddExternalSubtitle (spec 13 N5)
        load.setToolTip(_tr("Available in a later version"))

        self.audio.clear()
        audio = tracks_of(state, TrackKind.AUDIO)
        for track in audio:
            action = self._add(
                self.audio,
                track_label(track),
                track.id == state.audio_id,
                SelectAudio(track.id),
                "audio-lines",
            )
            action.setEnabled(enabled and len(audio) > 1)
        if not audio:
            none_action = self.audio.addAction(_tr("No audio tracks"))
            set_action_icon(none_action, "volume-x")
            none_action.setEnabled(False)
        self._render_buttons()

    def _render_buttons(self) -> None:
        state = self.state
        sub, audio = selected(state, TrackKind.SUBTITLE), selected(state, TrackKind.AUDIO)
        sub_text = short_label(sub) if sub is not None else _tr("Off")
        names = {  # accessible names (spec 10) and the panel's button texts
            TrackKind.SUBTITLE: (
                _tr("Subtitles, {track}").format(track=sub_text),
                _tr("Subtitles: {track}").format(track=sub_text),
            ),
            TrackKind.AUDIO: (
                _tr("Audio, {track}").format(track=short_label(audio)) if audio else _tr("Audio"),
                _tr("Audio: {track}").format(track=short_label(audio)) if audio else _tr("Audio"),
            ),
        }
        for button, kind in self.buttons:
            on = self.audio_enabled() if kind is TrackKind.AUDIO else self.enabled
            name, text = names[kind]
            button.setEnabled(on)
            button.setAccessibleName(name)
            button.setToolTip(name if on or self.has_device else _tr("Choose a device first"))
            if isinstance(button, TrackButton):
                button.set_dot(non_default(state, kind))
            else:
                button.setText(text)

    def audio_enabled(self) -> bool:
        return self.enabled and len(tracks_of(self.state, TrackKind.AUDIO)) > 1

    def _add(
        self, menu: QMenu, text: str, checked: bool, command: Command, icon_name: str
    ) -> QAction:
        action = menu.addAction(text)
        action.setCheckable(True)
        action.setChecked(checked)
        set_action_icon(action, icon_name, checkable=True)
        action.triggered.connect(lambda _=False, c=command: self._choose(c))
        return action

    def _choose(self, command: Command) -> None:
        # the core's answer moves the check, not the click
        self.fill(self.state, self.enabled, self.has_device, force=True)
        self.commandRequested.emit(command)

    def cycle(self, kind: TrackKind) -> None:
        command = next_track(self.state, kind) if self.enabled else None
        if command is not None:
            self.commandRequested.emit(command)


def popup_at(menu: QMenu, widgets: tuple[QWidget, ...], fallback: QWidget) -> None:
    """Open ``menu`` above the first visible widget, else centred on ``fallback`` (S / A keys).
    ``popup`` does not block, unlike ``QToolButton.showMenu``."""
    for widget in widgets:
        if widget.isVisible() and widget.isEnabled():
            top = widget.mapToGlobal(QPoint(0, 0))
            menu.popup(QPoint(top.x(), top.y() - menu.sizeHint().height()))
            return
    menu.popup(fallback.mapToGlobal(fallback.rect().center()))


# ---- Delay and style dialog (spec 5.8) -------------------------------------------------------


class DelaySpin(QDoubleSpinBox):
    """Seconds with a sign: "+0.0 s"."""

    def __init__(self) -> None:
        super().__init__()
        self.setRange(-MAX_DELAY_S, MAX_DELAY_S)
        self.setSingleStep(0.1)
        self.setDecimals(1)
        self.setSuffix(" s")
        # the -/+ buttons around it step the value; QSS hides Fusion's arrows (NoButtons
        # collapses the text field to 1 px under the QSS padding)
        self.setProperty("arrows", "false")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAccessibleName(_tr("Subtitle delay in seconds"))

    def textFromValue(self, value: float) -> str:
        return signed_seconds(self.locale(), value)  # the locale's decimal point, as parsing


def opacity_percent(alpha: int) -> int:
    """Alpha byte -> opacity 0-100 in 5 % steps (spec 5.8.1)."""
    return round(alpha * 100 / 255 / 5) * 5


def alpha_byte(percent: int) -> int:
    """Opacity percent -> alpha byte; 50 % is ``80`` hex, the device-checked value (M6.16.1)."""
    return round(percent * 255 / 100)


def family_font(base: QFont, family: FontFamily | None) -> QFont:
    """``base`` with the preview's stand-in for a Cast generic family (None: ``base`` itself)."""
    font = QFont(base)
    if family is not None:
        names, hint = _PREVIEW_FAMILIES[family]
        font.setFamilies(list(names))
        font.setStyleHint(hint)
        if family is FontFamily.SMALL_CAPITALS:
            font.setCapitalization(QFont.Capitalization.SmallCaps)
    return font


def preview_font(base: QFont, style: SubtitleStyle) -> QFont:
    font = family_font(base, style.font_family)
    bold = style.font_style in (FontStyle.BOLD, FontStyle.BOLD_ITALIC)
    # the Gen1 draws its own default font about DemiBold; a named family at Regular is normal
    regular = QFont.Weight.DemiBold if style.font_family is None else QFont.Weight.Normal
    font.setWeight(QFont.Weight.Bold if bold else regular)
    font.setItalic(style.font_style in (FontStyle.ITALIC, FontStyle.BOLD_ITALIC))
    font.setPixelSize(max(round(StylePreview.BASE_PX * style.font_scale), 1))
    return font


def wrap_words(text: str, fits: Callable[[str], bool]) -> list[str]:
    """Greedy word wrap; a word that does not fit alone gets its own line (never elided)."""
    lines: list[str] = []
    for word in text.split():
        if lines and fits(f"{lines[-1]} {word}"):
            lines[-1] = f"{lines[-1]} {word}"
        else:
            lines.append(word)
    return lines


def block_top(frame: float, block: float, position: int | None) -> float:
    """Top of the text block: TV default ends 8 % above the bottom; NN % starts at NN % of the
    frame; clamped to stay inside with a 4 px inset, as the receiver keeps cues on screen."""
    top = frame * 0.92 - block if position is None else frame * position / 100
    return min(max(top, _INSET), frame - _INSET - block)


def colour_name(value: str) -> str:
    return {WHITE: _tr("white"), YELLOW: _tr("yellow")}.get(value, _tr("custom colour"))


def describe_style(s: SubtitleStyle) -> str:
    """The preview's accessible description (spec 5.8.1)."""
    position = (
        _tr("TV default")
        if s.position_percent is None
        else _tr("{n} percent from the top").format(n=s.position_percent)
    )
    return _tr("{font}, {style}, {colour}, {edge}, background {n} percent, position {pos}").format(
        font=_tr(dict(_FAMILIES)[s.font_family]),
        style=_tr(dict(_FONT_STYLES)[s.font_style]),
        colour=colour_name(s.foreground_color),
        edge=_tr(dict(_EDGES)[s.edge_type]),
        n=opacity_percent(int(s.background_color[7:9], 16)),
        pos=position,
    )


class StylePreview(QWidget):
    """ "Sample subtitle" with the chosen look and place on a 16:9 dark scene (spec 5.8.1), in
    both themes: subtitles show over video. The diagonal band makes a box and its opacity
    visible; on a flat dark fill a half-transparent black box would not show."""

    BASE_PX = 14
    WIDTH, HEIGHT = 320, 180

    def __init__(self) -> None:
        super().__init__()
        self.style_value = SubtitleStyle()
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName(_tr("Subtitle preview"))
        self.set_style_value(self.style_value)

    def set_style_value(self, style: SubtitleStyle) -> None:
        self.style_value = style
        self.setAccessibleDescription(describe_style(style))
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        s = self.style_value
        w, h = self.width(), self.height()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        scene = QLinearGradient(0, 0, 0, h)
        scene.setColorAt(0, color("dark", "track"))
        scene.setColorAt(1, color("dark", "surface-sunk"))
        painter.fillRect(self.rect(), scene)
        painter.setPen(QPen(color("dark", "text-secondary", 0.35), h * 0.2))
        painter.drawLine(QPointF(0, h * 1.2), QPointF(w, h * 0.45))  # crosses the text area
        font = preview_font(self.font(), s)
        metrics = QFontMetricsF(font)
        lines = wrap_words(
            _tr("Sample subtitle"), lambda t: metrics.horizontalAdvance(t) <= w * 0.9
        )
        line_h = metrics.height()
        top = block_top(h, line_h * len(lines), s.position_percent)
        box = style_colour(s.background_color)
        path = QPainterPath()
        for i, line in enumerate(lines):
            width = metrics.horizontalAdvance(line)
            x, y = (w - width) / 2, top + i * line_h
            if box.alpha():
                painter.fillRect(QRectF(x - 4, y - 1, width + 8, line_h + 2), box)
            path.addText(QPointF(x, y + metrics.ascent()), font, line)
        edge, fill = style_colour(s.edge_color), style_colour(s.foreground_color)
        offsets = {
            EdgeType.DROP_SHADOW: (2, 2),
            EdgeType.RAISED: (-1, -1),
            EdgeType.DEPRESSED: (1, 1),
        }
        painter.setPen(Qt.PenStyle.NoPen)
        if s.edge_type is EdgeType.OUTLINE:
            painter.strokePath(path, QPen(edge, 3))
        elif s.edge_type in offsets:
            painter.setBrush(edge)
            painter.drawPath(path.translated(*offsets[s.edge_type]))
        painter.setBrush(fill)
        painter.drawPath(path)
        painter.end()


class SubtitleDialog(QDialog):
    """Non-modal "Subtitle delay and style" dialog (spec 5.8, 5.8.1)."""

    commandRequested = Signal(object)  # Command

    def __init__(
        self,
        parent: QWidget | None = None,
        pick_colour: Callable[[QColor, QWidget], QColor | None] | None = None,
        pick_background: Callable[[QColor, QWidget], QColor | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(_tr("Subtitle delay and style"))
        self.setModal(False)
        self._pick = pick_colour or _pick_colour
        self._pick_background = pick_background or _pick_background
        self._rendering = False
        self.tracks = TrackState()
        self.style_value = SubtitleStyle()
        self._core_style = SubtitleStyle()  # the last style the core sent
        self._has_device = True
        self._switch: SwitchKind | None = None

        # Delay
        self.delay = DelaySpin()
        self.delay_buttons: list[tuple[QPushButton, float]] = []
        delay_row = QHBoxLayout()
        delay_row.setSpacing(4)
        for step in DELAY_STEPS:
            self._step_button(step)
        steps = [b for b, _ in self.delay_buttons]
        for widget in (*steps[:2], self.delay, *steps[2:]):
            delay_row.addWidget(widget, 1 if widget is self.delay else 0)
        self.reset_button = QPushButton(_tr("Reset"))
        self.reset_button.clicked.connect(lambda: self.delay.setValue(0.0))
        delay_row.addWidget(self.reset_button)
        self.delay_caption = QLabel(wordWrap=True)
        self.delay_caption.setProperty("role", "caption")
        self._delay_timer = QTimer(self, singleShot=True, interval=DELAY_DEBOUNCE_MS)
        self._delay_timer.timeout.connect(self._send_delay)
        self.delay.valueChanged.connect(self._delay_moved)

        # Style
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(round(MIN_FONT_SCALE * 100), round(MAX_FONT_SCALE * 100))
        self.size_slider.setSingleStep(10)
        self.size_slider.setPageStep(10)
        self.size_slider.setAccessibleName(_tr("Size"))
        self.size_label = QLabel()
        size_row = QHBoxLayout()
        size_row.addWidget(self.size_slider, 1)
        size_row.addWidget(self.size_label)
        self.font_combo = QComboBox()
        install_combo_dropdown_style(self.font_combo)
        self.font_combo.setAccessibleName(_tr("Font"))
        for family, text in _FAMILIES:
            self.font_combo.addItem(_tr(text), family)
            if family is not None:  # the list itself is a sample (TV default: platform font)
                index = self.font_combo.count() - 1
                sample = family_font(self.font_combo.font(), family)
                self.font_combo.setItemData(index, sample, Qt.ItemDataRole.FontRole)
        self.font_style = QComboBox()
        install_combo_dropdown_style(self.font_style)
        self.font_style.setAccessibleName(_tr("Font style"))
        for font_style, text in _FONT_STYLES:
            self.font_style.addItem(_tr(text), font_style)
        font_row = QHBoxLayout()
        for combo, stretch in ((self.font_combo, 3), (self.font_style, 2)):
            # narrow dialog: the boxes shrink and elide; the tooltip has the full name
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            combo.setMinimumContentsLength(4)
            font_row.addWidget(combo, stretch)
        self.text_white = QPushButton(_tr("White"))
        self.text_yellow = QPushButton(_tr("Yellow"))
        self.text_custom = QPushButton(_tr("Custom..."))
        self.edge_black = QPushButton(_tr("Black"))
        self.edge_custom = QPushButton(_tr("Custom..."))
        self.text_group = QButtonGroup(self)
        self.edge_group = QButtonGroup(self)
        text_row, edge_colour_row = QHBoxLayout(), QHBoxLayout()
        for group, row, buttons in (
            (self.text_group, text_row, (self.text_white, self.text_yellow, self.text_custom)),
            (self.edge_group, edge_colour_row, (self.edge_black, self.edge_custom)),
        ):
            for b in buttons:
                b.setCheckable(True)
                b.setProperty("choice", True)  # QSS shows which colour is picked
                group.addButton(b)
                row.addWidget(b)
            row.addStretch(1)
        self.text_custom.setAccessibleName(_tr("Custom text colour"))
        self.edge_custom.setAccessibleName(_tr("Custom edge colour"))
        self.edge = QComboBox()
        install_combo_dropdown_style(self.edge)
        self.edge.setAccessibleName(_tr("Edge"))
        for value, text in _EDGES:
            self.edge.addItem(_tr(text), value)
        self.bg_swatch = QToolButton()
        self.bg_swatch.setProperty("swatch", True)
        self.bg_opacity = QSlider(Qt.Orientation.Horizontal)
        self.bg_opacity.setRange(0, 100)
        self.bg_opacity.setSingleStep(5)
        self.bg_opacity.setPageStep(25)
        self.bg_opacity.setAccessibleName(_tr("Background opacity"))
        self.bg_label = QLabel()
        self.bg_label.setMinimumWidth(self.bg_label.fontMetrics().horizontalAdvance("100 %"))
        self.bg_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bg_row = QHBoxLayout()
        bg_row.addWidget(self.bg_swatch)
        bg_row.addWidget(self.bg_opacity, 1)
        bg_row.addWidget(self.bg_label)
        self.position = QComboBox()
        install_combo_dropdown_style(self.position)
        self.position.setAccessibleName(_tr("Subtitle position"))
        self.position.addItem(_tr("TV default"), None)
        self.position.addItem(_tr("Custom height"), "custom")
        self.height_slider = QSlider(Qt.Orientation.Horizontal)
        self.height_slider.setRange(0, MAX_POSITION_PERCENT)
        self.height_slider.setSingleStep(5)
        self.height_slider.setPageStep(10)
        self.height_slider.setTracking(False)  # every send can reload: only on release
        self.height_slider.setValue(FIRST_CUSTOM_HEIGHT)
        self.height_slider.setAccessibleName(_tr("Subtitle height from the top"))
        self.height_top = QLabel(_tr("Top"))
        self.height_bottom = QLabel(_tr("Bottom"))
        for end in (self.height_top, self.height_bottom):
            end.setProperty("role", "caption")
        self.height_label = QLabel()
        self.height_label.setMinimumWidth(self.bg_label.minimumWidth())
        self.height_label.setAlignment(self.bg_label.alignment())
        height_row = QHBoxLayout()
        for widget, stretch in (
            (self.height_top, 0),
            (self.height_slider, 1),
            (self.height_bottom, 0),
            (self.height_label, 0),
        ):
            height_row.addWidget(widget, stretch)
        self.preview = StylePreview()
        preview_caption = QLabel(_tr("Approximate preview. The TV uses its own fonts."))
        preview_caption.setProperty("role", "caption")
        preview_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.style_caption = QLabel(wordWrap=True)
        self.style_caption.setProperty("role", "caption")
        self.position_caption = QLabel(wordWrap=True)
        self.position_caption.setProperty("role", "caption")
        self._style_timer = QTimer(self, singleShot=True, interval=STYLE_DEBOUNCE_MS)
        self._style_timer.timeout.connect(self._send_style)
        self.size_slider.valueChanged.connect(lambda _v: self._style_changed())
        self.edge.currentIndexChanged.connect(lambda _i: self._style_changed())
        self.font_combo.currentIndexChanged.connect(lambda _i: self._style_changed())
        self.font_style.currentIndexChanged.connect(lambda _i: self._style_changed())
        self.bg_opacity.valueChanged.connect(lambda _v: self._style_changed())
        self.position.currentIndexChanged.connect(lambda _i: self._style_changed())
        self.height_slider.valueChanged.connect(lambda _v: self._style_changed())
        self.height_slider.sliderMoved.connect(self._height_dragged)
        self.text_white.clicked.connect(lambda: self._set_colour("foreground_color", WHITE))
        self.text_yellow.clicked.connect(lambda: self._set_colour("foreground_color", YELLOW))
        self.edge_black.clicked.connect(lambda: self._set_colour("edge_color", BLACK))
        self.text_custom.clicked.connect(lambda: self._custom("foreground_color"))
        self.edge_custom.clicked.connect(lambda: self._custom("edge_color"))
        self.bg_swatch.clicked.connect(self._custom_background)

        delay_title = QLabel(_tr("Delay"))
        delay_title.setProperty("role", "card-title")
        style_title = QLabel(_tr("Style"))
        style_title.setProperty("role", "card-title")
        form = QFormLayout()
        for text, buddy, field in (
            ("&Size", self.size_slider, size_row),
            ("&Font", self.font_combo, font_row),
            ("Te&xt colour", self.text_white, text_row),
            ("&Edge", self.edge, self.edge),
            ("Edge co&lour", self.edge_black, edge_colour_row),
            ("&Background", self.bg_swatch, bg_row),
            ("&Position", self.position, self.position),
            ("&Height", self.height_slider, height_row),
        ):
            label = QLabel(_tr(text))
            label.setBuddy(buddy)
            form.addRow(label, field)
        content = QWidget()
        column = QVBoxLayout(content)
        column.setContentsMargins(18, 0, 18, 0)
        column.addWidget(delay_title)
        column.addLayout(delay_row)
        column.addWidget(self.delay_caption)
        column.addSpacing(8)
        column.addWidget(style_title)
        column.addWidget(self.preview, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(preview_caption)
        column.addLayout(form)
        column.addWidget(self.style_caption)
        column.addWidget(self.position_caption)
        column.addStretch(1)  # a taller dialog leaves the free height at the end (M6.18.2)
        # a short screen: the content scrolls (vertical only); the fixed title and margins stay
        self.title_label = QLabel(_tr("Subtitle delay and style"))
        self.title_label.setProperty("role", "dialog-title")
        title_row = QHBoxLayout()
        title_row.setContentsMargins(18, 0, 18, 0)
        title_row.addWidget(self.title_label)
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("GlassViewport")
        self.scroll_area.setAutoFillBackground(False)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll_area.viewport().setObjectName("GlassViewport")
        self.scroll_area.viewport().setAutoFillBackground(False)
        self.scroll_area.setWidget(content)
        content.setObjectName("GlassViewport")
        content.setAutoFillBackground(False)
        self._content = content
        self._height_fitted = False  # the first show takes the content height (showEvent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 14, 0, 16)
        outer.setSpacing(8)
        outer.addLayout(title_row)
        outer.addWidget(self.scroll_area, 1)
        chain: list[QWidget] = [
            *steps[:2],
            self.delay,
            *steps[2:],
            self.reset_button,
            self.size_slider,
            self.font_combo,
            self.font_style,
            self.text_white,
            self.text_yellow,
            self.text_custom,
            self.edge,
            self.edge_black,
            self.edge_custom,
            self.bg_swatch,
            self.bg_opacity,
            self.position,
            self.height_slider,
        ]
        for first, second in itertools.pairwise(chain):
            QWidget.setTabOrder(first, second)
        self._label_steps()
        self.show_tracks(self.tracks)
        self.show_style(self.style_value)

    def _chrome_height(self) -> int:
        layout = self.layout()
        if layout is None:
            return 0
        margins = layout.contentsMargins()
        return (
            margins.top()
            + margins.bottom()
            + self.title_label.sizeHint().height()
            + max(layout.spacing(), 0)
        )

    def sizeHint(self) -> QSize:
        """The content's size plus fixed title chrome, at most the screen's height."""
        hint = self._content.sizeHint()
        total_h = hint.height() + self._chrome_height()
        bar = self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
        width = max(hint.width(), self._content.minimumSizeHint().width() + bar)
        screen = self.screen()
        if screen is not None and total_h > screen.availableGeometry().height() - 64:
            return QSize(width, screen.availableGeometry().height() - 64)
        return QSize(width, total_h)

    def _fit_width(self) -> None:
        """Floor = content minimum + scroll bar: never cut a control (5.8.1, M6.16 review)."""
        # the scroll area alone hints tiny, so without this the dialog shrinks and cuts controls;
        # measured after polish, because the theme's fonts and paddings decide the width
        bar = self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
        self.setMinimumWidth(self._content.minimumSizeHint().width() + bar)

    def showEvent(self, event: QShowEvent) -> None:
        parent = self.parentWidget()
        if parent is not None and parent.screen() is not self.screen():
            # a dialog born on another screen than its window is moved there while it shows, and
            # Qt then resets its size to the minimum; start on the right screen (M6.20)
            self.setScreen(parent.screen())
        self._fit_width()
        if not self._height_fitted:
            # M6.19.2: Qt sizes a new window to at most 2/3 of the screen (adjustSize), which cut
            # the first show short; take the full content height once (sizeHint caps it at the
            # screen). Before QDialog.showEvent, which centres the dialog with this size.
            self._height_fitted = True
            self.resize(self.width(), max(self.height(), self.sizeHint().height()))
            # opened from a closing popup menu the platform can still reset the size after the
            # show; once the event loop turns, restore it
            QTimer.singleShot(0, self, self._restore_height)
        super().showEvent(event)

    def _restore_height(self) -> None:
        want = self.sizeHint()
        # only the platform's reset to the minimum; a size the user chose is kept
        if self.isVisible() and self.height() <= self.minimumSizeHint().height():
            self.resize(max(self.width(), want.width()), want.height())

    def hideEvent(self, event: QHideEvent) -> None:
        """Closing (Esc or the window button) sends a pending change at once."""
        for timer, send in (
            (self._delay_timer, self._send_delay),
            (self._style_timer, self._send_style),
        ):
            if timer.isActive():
                timer.stop()
                send()
        super().hideEvent(event)

    def _step_button(self, step: float) -> None:
        button = QPushButton()
        button.clicked.connect(lambda: self.delay.setValue(self.delay.value() + step))
        self.delay_buttons.append((button, step))

    def _label_steps(self) -> None:
        """Step labels in the spin box's locale: "+0,1 s" next to "+1,5 s" (M6.12.9g)."""
        for button, step in self.delay_buttons:
            button.setText(step_text(self.delay.locale(), step))
            button.setAccessibleName(_tr("Delay {step}").format(step=button.text()))

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() is QEvent.Type.LocaleChange:
            self._label_steps()
        remeasure = (QEvent.Type.LocaleChange, QEvent.Type.StyleChange, QEvent.Type.FontChange)
        if event.type() in remeasure and self.isVisible():
            # the children are repolished after this event; measure once they are
            QTimer.singleShot(0, self, self._fit_width)

    # ---- state ---------------------------------------------------------------------------------

    def show_activity(self, has_device: bool, switch: SwitchKind | None) -> None:
        """What the position caption and the enabled controls depend on (spec 5.8.1)."""
        self._has_device, self._switch = has_device, switch
        self._render_controls()

    def _burned_in(self) -> bool:
        current = self.tracks.subtitle_id
        return any(t.id == current and t.needs_burn_in for t in self.tracks.available)

    def _render_controls(self) -> None:
        on = self.tracks.subtitle_id is not None
        busy = self._switch is not None
        for widget in (self.delay, self.reset_button, *(b for b, _ in self.delay_buttons)):
            widget.setEnabled(on and not busy)
        wait = _tr("Wait until the video has loaded.")
        custom = self.position.currentIndex() == 1
        self.position.setEnabled(not busy)
        self.position.setToolTip(wait if busy else "")
        self.height_slider.setEnabled(custom and not busy)
        self.height_slider.setToolTip(
            wait if busy else "" if custom else _tr("Choose Custom height to set the height")
        )
        visible_box = self.bg_opacity.value() > 0
        self.bg_swatch.setEnabled(visible_box)
        self.bg_swatch.setToolTip("" if visible_box else _tr("Raise the opacity to show a box"))
        if self._switch is SwitchKind.POSITION:
            caption = _tr("Moving subtitles...")
        elif busy:
            caption = wait
        elif not self._has_device:
            caption = _tr("Saved for all files. You see it on the TV the next time subtitles play.")
        elif not on:
            caption = _tr("Applies the next time subtitles play.")
        elif self._burned_in():
            caption = _tr(
                "This track is burned into the video and keeps its own place."
                " Other tracks use this setting."
            )
        else:
            caption = _tr("Changing the position reloads the video at the same point.")
        self.position_caption.setText(caption)
        self.style_caption.setText(
            _tr(
                "Applies to all files and to the subtitles playing now."
                " Burned-in subtitles keep their own look."
            )
            if self._has_device
            else _tr("Applies to all files. Burned-in subtitles keep their own look.")
        )

    # ---- delay ---------------------------------------------------------------------------------

    def show_tracks(self, tracks: TrackState) -> None:
        self.tracks = tracks
        on = tracks.subtitle_id is not None
        self._render_controls()
        self.delay_caption.setText(
            _tr("Positive shows subtitles later. Remembered for this file.")
            if on
            else _tr("Turn subtitles on to adjust the delay")
        )
        if not on:
            self._delay_timer.stop()  # the pending value has nothing to apply to
        if not self._delay_timer.isActive():  # the user's pending value wins over an echo
            self._rendering = True
            self.delay.setValue(tracks.subtitle_delay_ms / 1000)
            self._rendering = False

    def _delay_moved(self, _value: float) -> None:
        if not self._rendering:
            self._delay_timer.start()

    def _send_delay(self) -> None:
        delay_ms = round(self.delay.value() * 1000)
        if self.tracks.subtitle_id is not None and delay_ms != self.tracks.subtitle_delay_ms:
            self.commandRequested.emit(SetSubtitleDelay(delay_ms))

    # ---- style ---------------------------------------------------------------------------------

    def show_style(self, style: SubtitleStyle) -> None:
        """The core's style; a change the user is making (timer running) is not overwritten."""
        self._core_style = style
        if self._style_timer.isActive():
            return
        self.style_value = style
        self._rendering = True
        self.size_slider.setValue(round(style.font_scale * 100))
        self.edge.setCurrentIndex(max(self.edge.findData(style.edge_type), 0))
        self.font_combo.setCurrentIndex(max(self.font_combo.findData(style.font_family), 0))
        self.font_style.setCurrentIndex(max(self.font_style.findData(style.font_style), 0))
        self.bg_opacity.setValue(opacity_percent(int(style.background_color[7:9], 16)))
        self.position.setCurrentIndex(0 if style.position_percent is None else 1)
        if style.position_percent is not None:
            self.height_slider.setValue(style.position_percent)
        self._rendering = False
        self._show_values()

    def _show_values(self) -> None:
        s = self.style_value
        self.size_label.setText(f"{round(s.font_scale * 100)} %")
        self.size_slider.setAccessibleDescription(
            _tr("{n} percent").format(n=round(s.font_scale * 100))
        )
        text = {WHITE: self.text_white, YELLOW: self.text_yellow}.get(s.foreground_color)
        (text or self.text_custom).setChecked(True)
        (self.edge_black if s.edge_color == BLACK else self.edge_custom).setChecked(True)
        for combo in (self.font_combo, self.font_style):
            combo.setToolTip(combo.currentText())
        opacity = opacity_percent(int(s.background_color[7:9], 16))
        self.bg_label.setText(f"{opacity} %")
        self.bg_opacity.setAccessibleDescription(_tr("{n} percent").format(n=opacity))
        rgb = s.background_color[:7]
        name = {"#000000": _tr("black"), "#FFFFFF": _tr("white")}.get(rgb, _tr("custom"))
        self.bg_swatch.setAccessibleName(_tr("Background colour, {name}").format(name=name))
        # enabled only: at 0 % the app QSS draws the swatch empty, so it reads as disabled
        self.bg_swatch.setStyleSheet(f"QToolButton:enabled {{ background-color: {rgb}; }}")
        height = self.height_slider.value()
        self.height_label.setText(f"{height} %")
        self.height_slider.setAccessibleDescription(
            _tr("{n} percent from the top").format(n=height)
        )
        self.preview.set_style_value(s)
        self._render_controls()

    def _height_dragged(self, value: int) -> None:
        """While dragging, the preview follows the thumb; nothing is sent until release."""
        self.height_label.setText(f"{_snap(value)} %")
        self.preview.set_style_value(
            dataclasses.replace(self.style_value, position_percent=_snap(value))
        )

    def _set_colour(self, field: str, value: str) -> None:
        self._style_changed(**{field: value})

    def _custom(self, field: str) -> None:
        chosen = self._pick(style_colour(getattr(self.style_value, field)), self)
        if chosen is not None and chosen.isValid():
            self._set_colour(field, cast_colour(chosen))
        else:
            self._show_values()  # cancelled: the check goes back

    def _custom_background(self) -> None:
        current = style_colour(self.style_value.background_color)
        current.setAlpha(255)
        chosen = self._pick_background(current, self)
        if chosen is not None and chosen.isValid():  # the alpha stays the slider's
            self._set_colour("background_rgb", cast_colour(chosen)[:7])

    def _style_changed(self, **colours: str) -> None:
        if self._rendering:
            return
        scale = round(self.size_slider.value() / 10) / 10  # 10 % steps
        edge = EdgeType(self.edge.currentData())  # a combo box gives the StrEnum back as str
        family = self.font_combo.currentData()
        rgb = colours.get("background_rgb", self.style_value.background_color[:7])
        alpha = alpha_byte(_snap(self.bg_opacity.value()))
        self.style_value = SubtitleStyle(
            font_scale=min(max(scale, MIN_FONT_SCALE), MAX_FONT_SCALE),
            foreground_color=colours.get("foreground_color", self.style_value.foreground_color),
            edge_type=edge,
            edge_color=colours.get("edge_color", self.style_value.edge_color),
            font_family=None if family is None else FontFamily(family),
            font_style=FontStyle(self.font_style.currentData()),
            background_color=f"{rgb}{alpha:02X}",
            position_percent=(
                _snap(self.height_slider.value()) if self.position.currentIndex() == 1 else None
            ),
        )
        self._show_values()
        moved = self.style_value.position_percent != self._core_style.position_percent
        self._style_timer.setInterval(POSITION_DEBOUNCE_MS if moved else STYLE_DEBOUNCE_MS)
        self._style_timer.start()

    def _send_style(self) -> None:
        self.commandRequested.emit(UpdateSettings(subtitle_style=self.style_value))


def _snap(value: int) -> int:
    """A slider value on its 5 % grid (a mouse drag gives any value)."""
    return round(value / 5) * 5


def _pick_colour(initial: QColor, parent: QWidget) -> QColor | None:
    chosen = QColorDialog.getColor(
        initial, parent, _tr("Choose a colour"), QColorDialog.ColorDialogOption.ShowAlphaChannel
    )
    return chosen if chosen.isValid() else None


def _pick_background(initial: QColor, parent: QWidget) -> QColor | None:
    """No alpha channel: the opacity slider owns it (spec 5.8.1)."""
    chosen = QColorDialog.getColor(initial, parent, _tr("Choose a background colour"))
    return chosen if chosen.isValid() else None


# ---- "Why transcoding?" panel (spec 5.9) -------------------------------------------------------


def plan_title(info: PlanInfo | None) -> str:
    if info is not None and info.plan.mode not in _TRANSCODING:
        return _tr("Why it plays directly")
    return _tr("Why transcoding?")


def _codec(value: str) -> str:
    return _tr("unchanged") if value == COPY else value.upper()


class PlanDialog(QDialog):
    """Non-modal panel: mode badge, summary, reasons, Details with the full ffmpeg command."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setModal(False)
        self.setFixedWidth(520)
        self.badge = ModeBadge()
        self.summary = QLabel(wordWrap=True)
        self.summary.setProperty("role", "card-title")
        self.reasons = QLabel(wordWrap=True)
        self.reasons.setTextFormat(Qt.TextFormat.PlainText)
        self.details_button = QToolButton()
        self.details_button.setText(_tr("Details"))
        self.details_button.setCheckable(True)
        self.details_button.setProperty("actionButton", True)
        self.details_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.details_button.setArrowType(Qt.ArrowType.RightArrow)
        # Qt drops a QSS radius larger than half the height: the collapsed button was 22 px
        # high, so its focus ring was square (M6.12.9i)
        self.details_button.setMinimumHeight(2 * RADIUS["md"])
        self.details_button.toggled.connect(self._toggle_details)
        self.facts = QLabel()
        self.facts.setTextFormat(Qt.TextFormat.PlainText)
        command_title = QLabel(_tr("ffmpeg command"))
        self.command = QPlainTextEdit(readOnly=True)
        self.command.setProperty("mono", "true")
        self.command.setAccessibleName(_tr("ffmpeg command"))
        self.command.setMaximumHeight(120)
        self.no_command = QLabel(_tr("No ffmpeg process for this file."))
        self.no_command.setProperty("role", "secondary")
        self.copy_button = QPushButton(_tr("Copy"))
        self.copy_button.setAccessibleName(_tr("Copy ffmpeg command"))
        self.copy_button.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self.command.toPlainText())
        )
        self.details = QWidget()
        self.details.setObjectName("GlassViewport")
        self.details.setAutoFillBackground(False)
        details = QVBoxLayout(self.details)
        details.setContentsMargins(0, 0, 0, 0)
        details.addWidget(self.facts)
        details.addWidget(command_title)
        details.addWidget(self.command)
        details.addWidget(self.no_command)
        copy_row = QHBoxLayout()
        copy_row.addStretch(1)
        copy_row.addWidget(self.copy_button)
        details.addLayout(copy_row)
        self.details.hide()
        badge_row = QHBoxLayout()
        badge_row.addWidget(self.badge)
        badge_row.addStretch(1)
        column = QVBoxLayout(self)
        column.setContentsMargins(18, 15, 18, 16)
        column.setSpacing(10)
        column.addLayout(badge_row)
        column.addWidget(self.summary)
        column.addWidget(self.reasons)
        column.addWidget(self.details_button, 0, Qt.AlignmentFlag.AlignLeft)
        column.addWidget(self.details)
        column.addStretch(1)
        self.show_plan(None, None)

    def _toggle_details(self, on: bool) -> None:
        self.details_button.setArrowType(Qt.ArrowType.DownArrow if on else Qt.ArrowType.RightArrow)
        self.details.setVisible(on)
        self.adjustSize()

    def show_plan(self, info: PlanInfo | None, full_command: str | None) -> None:
        """``full_command``: from ``CoreBridge.ffmpeg_command()``, never ``info.command``."""
        self.setWindowTitle(plan_title(info))
        if info is None:
            self.badge.hide()
            self.summary.setText(_tr("Nothing playing"))
            self.reasons.setText("")
            self.details_button.hide()
            self.details.hide()
            return
        plan = info.plan
        self.badge.set_mode(plan.mode)
        self.badge.show()
        self.summary.setText(_tr(_SUMMARY[plan.mode]))
        reasons = info.reasons or (_tr("No conversion is needed."),)
        self.reasons.setText("\n".join(f"• {r}" for r in reasons))
        self.details_button.show()
        self.details.setVisible(self.details_button.isChecked())
        self.facts.setText(
            "\n".join(
                (
                    _tr("Container: {v}").format(v=plan.container),
                    _tr("Video: {v}").format(v=_codec(plan.video_codec)),
                    _tr("Audio: {v}").format(v=_codec(plan.audio_codec)),
                )
            )
        )
        has = full_command is not None
        self.command.setPlainText(full_command or "")
        self.command.setVisible(has)
        self.copy_button.setVisible(has)
        self.no_command.setVisible(not has)
        self.adjustSize()  # no empty space left after a longer plan (M6.6 review)
