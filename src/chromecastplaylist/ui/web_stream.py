"""Web stream main-menu view (FT2.6, design 4.1-4.4, 7, 8, 9.2).

Rule 2: this view only renders ``Snapshot`` (plus Qt-only poster/favicon image bytes) and emits
``Command`` / navigation intents; the main window carries them out.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from urllib.parse import urlsplit

from PySide6.QtCore import (
    QAbstractListModel,
    QCoreApplication,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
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
    QAccessible,
    QAccessibleEvent,
    QColor,
    QFont,
    QFontMetrics,
    QHideEvent,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QShowEvent,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QListView,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.commands import (
    CancelWebStreamWait,
    ClearWebStream,
    PlayWebEpisode,
    PlayWebStream,
    ShowEpisodeTab,
    UpdateSettings,
)
from chromecastplaylist.core.events import (
    ExtensionStatus,
    PlaybackSource,
    PlayerState,
    Snapshot,
    SwitchStep,
    WebStreamEpisode,
    WebStreamExtension,
    WebStreamPhase,
    WebStreamState,
    WebStreamSummary,
)
from chromecastplaylist.core.webstream import CapturedImage, poster_shift
from chromecastplaylist.ui import derived
from chromecastplaylist.ui.devices import selected_device
from chromecastplaylist.ui.icons import current_scheme, icon, set_action_icon, set_icon
from chromecastplaylist.ui.notices import ClampedLabel
from chromecastplaylist.ui.player import ModeBadge, format_time, language_name
from chromecastplaylist.ui.playlist import (
    ROW_GAP,
    ROW_HEIGHT,
    Density,
    StyledMenu,
    scrolling,
)
from chromecastplaylist.ui.theme import color
from chromecastplaylist.ui.theme.tokens import CONTROL, ICON, RADIUS, SPACING, TYPE, Scheme

POSTER_SIZE: dict[bool, tuple[int, int]] = {False: (88, 132), True: (72, 108)}
POSTER_RADIUS = 8
AGE_REFRESH_MS = 30_000
_SPINNER_FRAMES = 12
_SPINNER_MS = 80
_WAITING_PHASES = frozenset(
    {
        WebStreamPhase.SWITCHING,
        WebStreamPhase.NEEDS_CLICK,
        WebStreamPhase.NEEDS_BROWSER,
        WebStreamPhase.NEEDS_TAB,
        WebStreamPhase.NEEDS_PICK,
    }
)


def _tr(text: str) -> str:
    return QCoreApplication.translate("web_stream", text)


# ---- pure formatting helpers (tested directly) ----------------------------------------------


def is_safe_http_url(url: str | None) -> bool:
    """True only for an ``http://`` or ``https://`` URL with a hostname."""
    if not url:
        return False
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def extension_status_display(ext: WebStreamExtension) -> tuple[str, str]:
    """``(colour_role, label)`` for the title-row extension indicator (design 4.3)."""
    browser = ext.browser or _tr("Browser")
    if ext.status is ExtensionStatus.CONNECTED:
        return "ok", _tr("{browser} connected").format(browser=browser)
    if ext.status is ExtensionStatus.OFF:
        return "warn", _tr("Send to app is off in {browser}").format(browser=browser)
    if ext.status is ExtensionStatus.DISCONNECTED:
        return "warn", _tr("Browser not connected")
    if ext.status is ExtensionStatus.UNAVAILABLE:
        return "danger", _tr("Browser connection unavailable")
    return "text-muted", _tr("No browser connected")


def format_sent_age(sent_at: float, now: float) -> str:
    """Human age label for the card's source line: ``Just now``, ``5 min ago``, ..."""
    delta = max(now - sent_at, 0.0)
    if delta < 60:
        return _tr("Just now")
    minutes = int(delta // 60)
    if minutes < 60:
        return _tr("{n} min ago").format(n=minutes)
    hours = minutes // 60
    if hours < 24:
        return _tr("{n} hr ago").format(n=hours)
    days = hours // 24
    return _tr("{n} d ago").format(n=days)


def format_episode_line(stream: WebStreamSummary) -> str:
    """``Season 1 · Episode 7 · The Quiet Comet`` (omits absent parts)."""
    parts: list[str] = []
    if stream.season is not None:
        parts.append(_tr("Season {n}").format(n=stream.season))
    if stream.episode is not None:
        parts.append(_tr("Episode {n}").format(n=stream.episode))
    if stream.episode_title:
        parts.append(stream.episode_title)
    return " · ".join(parts)


def format_subtitles_chip(languages: tuple[str, ...], count: int) -> str | None:
    """``Subtitles: English`` or ``Subtitles: English +2``; None when 0."""
    if count <= 0:
        return None
    if languages:
        first_raw = languages[0]
        pretty = language_name(first_raw)
        first = first_raw if pretty == _tr("Unknown language") else pretty
    else:
        first = _tr("1 track") if count == 1 else _tr("{n} tracks").format(n=count)
        return _tr("Subtitles: {first}").format(first=first)
    if count == 1:
        return _tr("Subtitles: {first}").format(first=first)
    return _tr("Subtitles: {first} +{rest}").format(first=first, rest=count - 1)


def format_primary_action(stream: WebStreamSummary, *, resume_on_play: bool) -> tuple[str, bool]:
    """``(button_label, use_resume)`` for W1 / W10 card primary action (design 4.4)."""
    if stream.resume_position is not None and stream.resume_position > 0 and resume_on_play:
        return _tr("Resume from {time}").format(time=format_time(stream.resume_position)), True
    if stream.watched:
        return _tr("Play again"), False
    return _tr("Play"), False


def format_remaining(remaining_s: float) -> str:
    """``12 min left`` for an in-progress episode row (design 4.3)."""
    minutes = max(1, round(remaining_s / 60.0))
    return _tr("{n} min left").format(n=minutes)


def _episode_display_title(ep: WebStreamEpisode) -> str:
    if ep.title:
        return ep.title
    if ep.number is not None:
        return _tr("Episode {n}").format(n=ep.number)
    return ep.label or _tr("Episode")


# ---- poster widget (design 4.3a) ------------------------------------------------------------


def _default_poster_colors(title: str, scheme: Scheme) -> tuple[QColor, QColor]:
    """Deterministic 12-hue gradient from ``accent`` hue + ``poster_shift(title) * 30`` (4.3a)."""
    shift = poster_shift(title)
    base_hue = color(scheme, "accent").hslHueF() * 360.0
    hue = (base_hue + shift * 30.0) % 360.0
    hue2 = (hue + 40.0) % 360.0
    if scheme == "dark":
        top = QColor.fromHslF(hue / 360.0, 0.55, 0.26)
        bottom = QColor.fromHslF(hue2 / 360.0, 0.60, 0.13)
    else:
        top = QColor.fromHslF(hue / 360.0, 0.70, 0.90)
        bottom = QColor.fromHslF(hue2 / 360.0, 0.55, 0.80)
    return top, bottom


def _soft_blur(image: QImage, target: QSize) -> QImage:
    """Fast box-softened fill background for wide posters (no Qt graphics-effect overhead)."""
    tiny = image.scaled(
        max(target.width() // 8, 8),
        max(target.height() // 8, 8),
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    return tiny.scaled(
        target,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )


class PosterWidget(QWidget):
    """Fixed 2:3 poster slot (88x132 normal, 72x108 narrow), decorative (design 4.3a)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("")
        self._narrow = False
        self._poster: CapturedImage | None = None
        self._favicon: CapturedImage | None = None
        self._title = ""
        self._domain = ""
        self._cache_key: tuple[object, ...] | None = None
        self._pixmap: QPixmap | None = None
        self.set_narrow(False)

    def set_narrow(self, narrow: bool) -> None:
        self._narrow = narrow
        w, h = POSTER_SIZE[narrow]
        self.setFixedSize(w, h)
        self._cache_key = None
        self.update()

    def set_content(
        self,
        *,
        title: str,
        domain: str,
        poster: CapturedImage | None,
        favicon: CapturedImage | None,
    ) -> None:
        self._title = title
        self._domain = domain
        self._poster = poster
        self._favicon = favicon
        self._cache_key = None
        self.update()

    def _build_pixmap(self) -> QPixmap:
        w, h = self.width(), self.height()
        dpr = max(self.devicePixelRatioF(), 1.0)
        scheme = current_scheme()
        key = (
            w,
            h,
            round(dpr, 2),
            scheme,
            id(self._poster) if self._poster is not None else 0,
            id(self._favicon) if self._favicon is not None else 0,
            self._title,
            self._domain,
        )
        if self._pixmap is not None and self._cache_key == key:
            return self._pixmap

        pw, ph = max(round(w * dpr), 1), max(round(h * dpr), 1)
        pix = QPixmap(pw, ph)
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.GlobalColor.transparent)

        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0.0, 0.0, w, h), POSTER_RADIUS, POSTER_RADIUS)
        painter.setClipPath(clip)

        img = QImage()
        has_img = (
            self._poster is not None and img.loadFromData(self._poster.data) and not img.isNull()
        )
        if has_img:
            aspect = img.width() / max(img.height(), 1)
            if not (0.58 <= aspect <= 0.76):
                # Non-portrait: blurred-dimmed cover + centred contain (design 4.3a).
                bg = _soft_blur(img, QSize(pw, ph))
                bx = (bg.width() - pw) // 2
                by = (bg.height() - ph) // 2
                painter.drawImage(QRectF(0, 0, w, h), bg, QRectF(bx, by, pw, ph))
                painter.fillRect(QRectF(0, 0, w, h), QColor(0, 0, 0, 115))
                fg = img.scaled(
                    pw,
                    ph,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                fw, fh = fg.width() / dpr, fg.height() / dpr
                painter.drawImage(QRectF((w - fw) / 2.0, (h - fh) / 2.0, fw, fh), fg)
            else:
                scaled = img.scaled(
                    pw,
                    ph,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                sx = (scaled.width() - pw) // 2
                sy = (scaled.height() - ph) // 2
                painter.drawImage(QRectF(0, 0, w, h), scaled, QRectF(sx, sy, pw, ph))
        else:
            top, bottom = _default_poster_colors(self._title or self._domain, scheme)
            grad = QLinearGradient(QPointF(w * 0.33, 0.0), QPointF(w * 0.67, float(h)))
            grad.setColorAt(0.0, top)
            grad.setColorAt(1.0, bottom)
            painter.fillRect(QRectF(0, 0, w, h), grad)

            # Top-left 20x20 site badge (radius 5, surface fill, 6 px inset, design 4.3a).
            badge_rect = QRectF(6.0, 6.0, 20.0, 20.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color(scheme, "surface"))
            painter.drawRoundedRect(badge_rect, 5.0, 5.0)
            fav_img = QImage()
            if (
                self._favicon is not None
                and fav_img.loadFromData(self._favicon.data)
                and not fav_img.isNull()
            ):
                painter.drawImage(QRectF(9.0, 9.0, 14.0, 14.0), fav_img)
            else:
                letter_src = (self._domain or self._title).lstrip()
                letter = next((c.upper() for c in letter_src if c.isalnum()), "")
                if letter:
                    bf = QFont(self.font())
                    bf.setPixelSize(11)
                    bf.setWeight(QFont.Weight.Bold)
                    painter.setFont(bf)
                    painter.setPen(color(scheme, "text"))
                    painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, letter)
                else:
                    icon("globe", "text-secondary", 14).paint(painter, QRect(9, 9, 14, 14))

            # Wrapped show title anchored at the bottom-left with step-down + ellipsis (4.3a).
            title_text = self._title or self._domain
            pad = 8.0
            max_w = max(w - 2.0 * pad, 10.0)
            max_lines = 4 if w >= 80 else 3
            font = QFont(self.font())
            font.setWeight(QFont.Weight.DemiBold)
            longest = max(title_text.split(), key=len, default="")
            for px in (13, 12, 11) if w >= 80 else (12, 11):
                font.setPixelSize(px)
                if QFontMetrics(font).horizontalAdvance(longest) <= max_w:
                    break
            layout = QTextLayout(title_text, font)
            opt = QTextOption()
            opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            layout.setTextOption(opt)
            layout.beginLayout()
            lines: list[tuple[int, int]] = []
            while len(lines) < max_lines:
                ln = layout.createLine()
                if not ln.isValid():
                    break
                ln.setLineWidth(max_w)
                lines.append((ln.textStart(), ln.textLength()))
            truncated = layout.createLine().isValid()
            layout.endLayout()

            fm = QFontMetrics(font)
            line_h = fm.lineSpacing()
            rendered: list[str] = [
                title_text[start : start + length].rstrip() for start, length in lines
            ]
            if truncated and rendered:
                last_start = lines[-1][0]
                rendered[-1] = fm.elidedText(
                    title_text[last_start:].strip(), Qt.TextElideMode.ElideRight, int(max_w)
                )
            y = h - pad - len(rendered) * line_h
            painter.setFont(font)
            painter.setPen(color(scheme, "text"))
            for text_line in rendered:
                painter.drawText(
                    QRectF(pad, y, max_w, float(line_h)),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    text_line,
                )
                y += line_h

        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        edge = (
            QColor(255, 255, 255, 31)
            if has_img or scheme == "dark"
            else color(scheme, "border-subtle")
        )
        painter.setPen(QPen(edge, 1.0))
        painter.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), POSTER_RADIUS, POSTER_RADIUS)
        painter.end()

        self._cache_key = key
        self._pixmap = pix
        return pix

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._build_pixmap())
        painter.end()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
            QEvent.Type.DevicePixelRatioChange,
        ):
            self._cache_key = None
            self.update()
        super().changeEvent(event)


# ---- episode list model, delegate, view -----------------------------------------------------


def _row_mark(
    ep: WebStreamEpisode,
    row: int,
    *,
    up_next_index: int | None,
    phase: WebStreamPhase,
    player_state: PlayerState,
    is_playing_source: bool,
) -> tuple[str, str, str]:
    """``(kind, label, tone)`` for an episode row's right-hand mark (design 4.3)."""
    if ep.current:
        if phase is WebStreamPhase.PLAYING and is_playing_source:
            if player_state is PlayerState.PAUSED:
                return "paused", _tr("Paused"), "accent-text"
            return "playing", _tr("Playing"), "accent-text"
        if phase in (WebStreamPhase.LOADING, WebStreamPhase.SWITCHING, WebStreamPhase.REFRESHING):
            return "loading", _tr("Loading..."), "accent-text"
        if phase in (
            WebStreamPhase.NEEDS_CLICK,
            WebStreamPhase.NEEDS_BROWSER,
            WebStreamPhase.NEEDS_TAB,
        ):
            return "waiting", _tr("Waiting for your browser"), "warn"
    if up_next_index is not None and row == up_next_index and not ep.current:
        return "up_next", _tr("Up next"), "accent-text"
    if ep.watched:
        return "watched", _tr("Watched"), "ok"
    if ep.resume_fraction is not None and ep.remaining_s is not None:
        return "progress", format_remaining(ep.remaining_s), "text-secondary"
    if ep.opened:
        return "opened", _tr("Opened"), "text-secondary"
    return "none", "", "text-muted"


_ROOT_INDEX = QModelIndex()


class WebEpisodeModel(QAbstractListModel):
    """Read-only model over ``WebStreamState.episodes``."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.episodes: tuple[WebStreamEpisode, ...] = ()
        self.up_next_index: int | None = None
        self.phase = WebStreamPhase.IDLE
        self.player_state = PlayerState.IDLE
        self.is_playing_source = False

    def set_state(self, ws: WebStreamState, player_state: PlayerState) -> None:
        is_src = ws.current_source is PlaybackSource.WEB_STREAM
        if (
            ws.episodes == self.episodes
            and ws.up_next_index == self.up_next_index
            and ws.phase is self.phase
            and player_state is self.player_state
            and is_src == self.is_playing_source
        ):
            return
        if ws.episodes != self.episodes:
            self.beginResetModel()
            self.episodes = ws.episodes
            self.up_next_index = ws.up_next_index
            self.phase = ws.phase
            self.player_state = player_state
            self.is_playing_source = is_src
            self.endResetModel()
        else:
            self.up_next_index = ws.up_next_index
            self.phase = ws.phase
            self.player_state = player_state
            self.is_playing_source = is_src
            if self.episodes:
                self.dataChanged.emit(self.index(0), self.index(len(self.episodes) - 1))

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = _ROOT_INDEX) -> int:
        return 0 if parent.isValid() else len(self.episodes)

    def data(
        self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        if not index.isValid() or not (0 <= index.row() < len(self.episodes)):
            return None
        row = index.row()
        ep = self.episodes[row]
        title = _episode_display_title(ep)
        if role == Qt.ItemDataRole.DisplayRole:
            return title
        if role == Qt.ItemDataRole.AccessibleTextRole:
            _, mark_label, _ = _row_mark(
                ep,
                row,
                up_next_index=self.up_next_index,
                phase=self.phase,
                player_state=self.player_state,
                is_playing_source=self.is_playing_source,
            )
            head = (
                _tr("Episode {n}").format(n=ep.number)
                if ep.number is not None
                else (ep.label or _tr("Episode"))
            )
            parts = [head]
            if ep.title:
                parts.append(ep.title)
            if mark_label:
                parts.append(mark_label)
            return ", ".join(parts)
        return None


class WebEpisodeDelegate(QStyledItemDelegate):
    """Paints episode rows with density, current highlight, and icon+word marks (design 4.3)."""

    def __init__(self, model: WebEpisodeModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self.density = Density.STANDARD
        self.reduce_effects = False
        self.spinner_step = 0

    def sizeHint(
        self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> QSize:
        return QSize(0, ROW_HEIGHT[self.density] + ROW_GAP)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        row = index.row()
        if not (0 <= row < len(self.model.episodes)):
            return
        ep = self.model.episodes[row]
        scheme = current_scheme()
        rect = option.rect.adjusted(0, ROW_GAP // 2, 0, -(ROW_GAP // 2))
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Row background
        if ep.current:
            painter.setBrush(color(scheme, "accent-tint"))
            painter.setPen(QPen(color(scheme, "accent-border"), 1.0))
            painter.drawRoundedRect(
                QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), RADIUS["md"], RADIUS["md"]
            )
            bar = QRectF(rect.left() + 1.0, rect.top() + 5, 3.0, max(rect.height() - 10, 4))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color(scheme, "accent"))
            painter.drawRoundedRect(bar, 1.5, 1.5)
        elif hovered:
            painter.setBrush(color(scheme, "surface-hover"))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(rect), RADIUS["md"], RADIUS["md"])

        if focused:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(color(scheme, "accent-border"), 1.0))
            painter.drawRoundedRect(
                QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), RADIUS["md"], RADIUS["md"]
            )

        pad = SPACING["s3"]
        cy = rect.center().y()
        x = rect.left() + pad
        right = rect.right() - pad

        # Episode number chip (28x22, border-subtle, radius 6, design 4.3)
        num_text = str(ep.number) if ep.number is not None else ep.label
        num_font = QFont(option.font)
        num_font.setPixelSize(TYPE["caption"][0])
        num_font.setWeight(QFont.Weight.DemiBold if ep.current else QFont.Weight.Medium)
        num_fm = QFontMetrics(num_font)
        num_w = max(28, num_fm.horizontalAdvance(num_text) + 10)
        num_h = 22
        num_rect = QRectF(x, cy - num_h / 2.0, num_w, num_h)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color(scheme, "accent-border" if ep.current else "border-subtle"), 1.0))
        painter.drawRoundedRect(num_rect, 6.0, 6.0)
        painter.setFont(num_font)
        painter.setPen(color(scheme, "accent-text" if ep.current else "text-secondary"))
        painter.drawText(num_rect, Qt.AlignmentFlag.AlignCenter, num_text)
        x += num_w + SPACING["s3"]

        # Right-hand mark (icon + word)
        kind, mark_label, tone = _row_mark(
            ep,
            row,
            up_next_index=self.model.up_next_index,
            phase=self.model.phase,
            player_state=self.model.player_state,
            is_playing_source=self.model.is_playing_source,
        )
        mark_font = QFont(option.font)
        mark_font.setPixelSize(TYPE["caption"][0])
        mark_font.setWeight(QFont.Weight.Medium)
        mark_fm = QFontMetrics(mark_font)

        if kind == "up_next":
            pill_font = QFont(option.font)
            pill_font.setPixelSize(11)
            pill_font.setWeight(QFont.Weight.DemiBold)
            pill_fm = QFontMetrics(pill_font)
            pill_w = pill_fm.horizontalAdvance(mark_label) + 16
            pill_h = 20
            pill = QRectF(right - pill_w, cy - pill_h / 2.0, pill_w, pill_h)
            painter.setBrush(color(scheme, "accent-tint"))
            painter.setPen(QPen(color(scheme, "accent-border"), 1.0))
            painter.drawRoundedRect(pill, 10.0, 10.0)
            painter.setFont(pill_font)
            painter.setPen(color(scheme, "accent-text"))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, mark_label)
            right = int(pill.left()) - SPACING["s2"]
        elif kind == "progress" and ep.resume_fraction is not None:
            tw = mark_fm.horizontalAdvance(mark_label)
            bar_w = 72
            painter.setFont(mark_font)
            painter.setPen(color(scheme, "text-secondary"))
            painter.drawText(
                QRect(right - tw, rect.top(), tw, rect.height()),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                mark_label,
            )
            bar_x = right - tw - SPACING["s2"] - bar_w
            bar_rect = QRectF(bar_x, cy - 1.5, bar_w, 3.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color(scheme, "track"))
            painter.drawRoundedRect(bar_rect, 1.5, 1.5)
            fill_w = max(bar_w * min(max(ep.resume_fraction, 0.0), 1.0), 3.0)
            painter.setBrush(color(scheme, "slider-fill"))
            painter.drawRoundedRect(QRectF(bar_x, cy - 1.5, fill_w, 3.0), 1.5, 1.5)
            right = bar_x - SPACING["s2"]
        elif kind != "none":
            tw = mark_fm.horizontalAdvance(mark_label)
            painter.setFont(mark_font)
            painter.setPen(color(scheme, tone))
            painter.drawText(
                QRect(right - tw, rect.top(), tw, rect.height()),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                mark_label,
            )
            icon_right = right - tw - 5
            icon_size = ICON["sm"]
            icon_rect = QRect(icon_right - icon_size, cy - icon_size // 2, icon_size, icon_size)
            if kind == "loading":
                if self.reduce_effects:
                    icon("loader", tone, icon_size).paint(painter, icon_rect)
                else:
                    painter.save()
                    painter.translate(icon_rect.center())
                    painter.rotate((self.spinner_step * 360.0) / _SPINNER_FRAMES)
                    painter.translate(-icon_rect.center())
                    icon("loader", tone, icon_size).paint(painter, icon_rect)
                    painter.restore()
                right = icon_rect.left() - SPACING["s2"]
            elif kind in ("playing", "paused", "watched", "waiting", "opened"):
                glyph = {
                    "playing": "volume-2",
                    "paused": "pause",
                    "watched": "circle-check",
                    "waiting": "app-window",
                    "opened": "eye",
                }[kind]
                icon(glyph, tone, icon_size).paint(painter, icon_rect)
                right = icon_rect.left() - SPACING["s2"]
            else:
                right = right - tw - SPACING["s2"]

        # Episode title
        title_w = max(right - x, 0)
        title_font = QFont(option.font)
        title_font.setPixelSize(TYPE["body"][0])
        title_font.setWeight(QFont.Weight.DemiBold if ep.current else QFont.Weight.Normal)
        painter.setFont(title_font)
        painter.setPen(color(scheme, "text" if ep.current or not ep.watched else "text-secondary"))
        elided = QFontMetrics(title_font).elidedText(
            _episode_display_title(ep), Qt.TextElideMode.ElideRight, title_w
        )
        painter.drawText(
            QRect(x, rect.top(), title_w, rect.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            elided,
        )
        painter.restore()


class WebEpisodeList(QListView):
    """Keyboard- and context-menu-enabled episode list."""

    episodeActivated = Signal(int)
    episodeMenuRequested = Signal(int, QPoint)

    def __init__(self, model: WebEpisodeModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setModel(model)
        self.row_delegate = WebEpisodeDelegate(model, self)
        self.setItemDelegate(self.row_delegate)
        self.setMouseTracking(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self.doubleClicked.connect(self._on_double_clicked)
        self._spinner = QTimer(self, interval=_SPINNER_MS)
        self._spinner.timeout.connect(self._tick)

    def set_density(self, density: Density) -> None:
        self.row_delegate.density = density
        self.doItemsLayout()

    def set_reduce_effects(self, on: bool) -> None:
        self.row_delegate.reduce_effects = on
        self.update_spinner()
        self.viewport().update()

    def update_spinner(self) -> None:
        model = self.model()
        need = (
            isinstance(model, WebEpisodeModel)
            and not self.row_delegate.reduce_effects
            and model.phase
            in (WebStreamPhase.LOADING, WebStreamPhase.SWITCHING, WebStreamPhase.REFRESHING)
            and any(ep.current for ep in model.episodes)
        )
        if need and not self._spinner.isActive():
            self._spinner.start()
        elif not need and self._spinner.isActive():
            self._spinner.stop()

    def _tick(self) -> None:
        self.row_delegate.spinner_step = (self.row_delegate.spinner_step + 1) % _SPINNER_FRAMES
        self.viewport().update()

    def _on_double_clicked(self, idx: QModelIndex) -> None:
        if idx.isValid():
            self.episodeActivated.emit(idx.row())

    def _on_context_menu(self, pos: QPoint) -> None:
        idx = self.indexAt(pos)
        if idx.isValid():
            self.episodeMenuRequested.emit(idx.row(), self.viewport().mapToGlobal(pos))

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            idx = self.currentIndex()
            if idx.isValid():
                self.episodeActivated.emit(idx.row())
                event.accept()
                return
        if event.key() == Qt.Key.Key_Menu:
            idx = self.currentIndex()
            if idx.isValid():
                rect = self.visualRect(idx)
                self.episodeMenuRequested.emit(
                    idx.row(), self.viewport().mapToGlobal(rect.center())
                )
                event.accept()
                return
        super().keyPressEvent(event)


# ---- main view ------------------------------------------------------------------------------


class _FlowLayout(QLayout):
    """Minimal wrapping layout for facts chips at narrow widths (design 4.2)."""

    def __init__(self, parent: QWidget | None = None, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, apply=True)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect: QRect, *, apply: bool) -> int:
        m = self.contentsMargins()
        area = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = area.x()
        y = area.y()
        line_h = 0
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width()
            if next_x > area.right() + 1 and line_h > 0:
                x = area.x()
                y += line_h + self._spacing
                next_x = x + hint.width()
                line_h = 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x + self._spacing
            line_h = max(line_h, hint.height())
        return y + line_h - rect.y() + m.bottom()


def _set_role(label: QLabel, role: str) -> None:
    if label.property("role") != role:
        label.setProperty("role", role)
        label.style().unpolish(label)
        label.style().polish(label)


def _step_tile(number: int) -> tuple[QFrame, QLabel, QLabel, QLabel]:
    frame = QFrame()
    frame.setObjectName("WsStep")
    col = QVBoxLayout(frame)
    col.setContentsMargins(SPACING["s3"], SPACING["s3"], SPACING["s3"], SPACING["s3"])
    col.setSpacing(SPACING["s2"])
    disc = QLabel(str(number))
    disc.setProperty("wsDisc", "true")
    disc.setAlignment(Qt.AlignmentFlag.AlignCenter)
    heading = QLabel()
    heading.setProperty("role", "body-strong")
    heading.setWordWrap(True)
    body = QLabel()
    body.setProperty("role", "caption")
    body.setWordWrap(True)
    col.addWidget(disc, 0, Qt.AlignmentFlag.AlignLeft)
    col.addWidget(heading)
    col.addWidget(body)
    col.addStretch(1)
    return frame, disc, heading, body


class WebStreamView(QWidget):
    """Desktop Web stream main-menu view (design 4.1-4.4)."""

    commandRequested = Signal(object)  # Command | Target
    openPageRequested = Signal(object)  # int | None (episode index or None for current)
    copyPageRequested = Signal(object)  # int | None
    settingsRequested = Signal()

    def __init__(
        self,
        *,
        poster_provider: Callable[[], CapturedImage | None] = lambda: None,
        favicon_provider: Callable[[], CapturedImage | None] = lambda: None,
        url_provider: Callable[[int | None], str | None] = lambda _i: None,
        clock: Callable[[], float] = time.time,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._poster_provider = poster_provider
        self._favicon_provider = favicon_provider
        self._url_provider = url_provider
        self._clock = clock
        self.snapshot = Snapshot()
        self.narrow = False
        self._play_held = False
        self._primary_resume = True
        self._episode_menu: QMenu | None = None

        # ---- title row ----
        self.title_label = QLabel(_tr("Web stream"))
        self.title_label.setProperty("role", "page-title")
        self.ext_dot = QLabel()
        self.ext_dot.setFixedSize(8, 8)
        self.ext_status = QLabel()
        self.ext_status.setProperty("role", "secondary")
        self.more_button = QToolButton()
        self.more_button.setProperty("round", "36")
        self.more_button.setFixedSize(CONTROL["button-md"], CONTROL["button-md"])
        self.more_button.setAccessibleName(_tr("More actions"))
        self.more_button.setToolTip(_tr("More actions"))
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        set_icon(self.more_button, "ellipsis")
        self.more_menu = StyledMenu(self)
        self.more_button.setMenu(self.more_menu)
        self.act_open_page = self.more_menu.addAction(_tr("Open page in browser"))
        set_action_icon(self.act_open_page, "external-link")
        self.act_open_page.triggered.connect(lambda: self.openPageRequested.emit(None))
        self.act_copy_page = self.more_menu.addAction(_tr("Copy page address"))
        set_action_icon(self.act_copy_page, "copy")
        self.act_copy_page.triggered.connect(lambda: self.copyPageRequested.emit(None))
        self.act_play_beginning = self.more_menu.addAction(_tr("Play from the beginning"))
        set_action_icon(self.act_play_beginning, "play")
        self.act_play_beginning.triggered.connect(
            lambda: self.commandRequested.emit(PlayWebStream(resume=False))
        )
        self.more_menu.addSeparator()
        self.act_clear = self.more_menu.addAction(_tr("Clear web stream"))
        set_action_icon(self.act_clear, "x")
        self.act_clear.triggered.connect(lambda: self.commandRequested.emit(ClearWebStream()))
        self.more_menu.addSeparator()
        self.act_settings = self.more_menu.addAction(_tr("Web stream settings..."))
        set_action_icon(self.act_settings, "settings")
        self.act_settings.triggered.connect(self.settingsRequested)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(SPACING["s2"])
        title_row.addWidget(self.title_label)
        title_row.addStretch(1)
        title_row.addWidget(self.ext_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addWidget(self.ext_status, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addSpacing(SPACING["s2"])
        title_row.addWidget(self.more_button)

        # ---- empty state (W0a / W0b) ----
        empty_outer = QWidget()
        empty_outer.setAutoFillBackground(False)
        empty_outer_col = QVBoxLayout(empty_outer)
        empty_outer_col.setContentsMargins(0, 0, 0, 0)
        empty_outer_col.setSpacing(0)

        empty_card = QFrame()
        empty_card.setProperty("aboutCard", "true")
        empty_col = QVBoxLayout(empty_card)
        empty_col.setContentsMargins(SPACING["s6"], SPACING["s6"], SPACING["s6"], SPACING["s6"])
        empty_col.setSpacing(SPACING["s3"])
        self.empty_icon = QLabel()
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_icon(self.empty_icon, "tv-minimal-play", "accent-text", 48)
        self.empty_title = QLabel()
        self.empty_title.setProperty("role", "card-title")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_title.setWordWrap(True)
        self.empty_hint = QLabel()
        self.empty_hint.setProperty("role", "secondary")
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_hint.setWordWrap(True)
        empty_col.addWidget(self.empty_icon, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_col.addWidget(self.empty_title)
        empty_col.addWidget(self.empty_hint)

        self._step_discs: list[QLabel] = []
        self._step_titles: list[QLabel] = []
        self.step_labels: list[QLabel] = []
        steps_row = QHBoxLayout()
        steps_row.setContentsMargins(0, SPACING["s2"], 0, SPACING["s2"])
        steps_row.setSpacing(SPACING["s3"])
        for n in (1, 2, 3):
            tile, disc, heading, body = _step_tile(n)
            self._step_discs.append(disc)
            self._step_titles.append(heading)
            self.step_labels.append(body)
            steps_row.addWidget(tile, 1)
        empty_col.addLayout(steps_row)

        self.setup_button = QPushButton(_tr("Web stream settings..."))
        self.setup_button.setProperty("variant", "accent")
        self.setup_button.clicked.connect(self.settingsRequested)
        empty_col.addWidget(self.setup_button, 0, Qt.AlignmentFlag.AlignHCenter)

        empty_outer_col.addWidget(empty_card)
        empty_outer_col.addStretch(1)
        self.empty_page = scrolling(empty_outer)

        # ---- active stream page ----
        self.active_page = QWidget()
        self.active_page.setAutoFillBackground(False)
        active_col = QVBoxLayout(self.active_page)
        active_col.setContentsMargins(0, 0, 0, 0)
        active_col.setSpacing(SPACING["s3"])

        # Now-playing card
        self.card = QFrame()
        self.card.setObjectName("WsCard")
        self.card.setProperty("aboutCard", "true")
        card_col = QVBoxLayout(self.card)
        card_col.setContentsMargins(SPACING["s4"], SPACING["s4"], SPACING["s4"], SPACING["s3"])
        card_col.setSpacing(SPACING["s3"])

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(SPACING["s4"])

        self.poster = PosterWidget()
        top_row.addWidget(self.poster, 0, Qt.AlignmentFlag.AlignTop)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(SPACING["s2"])

        # Source meta line (favicon + semibold domain + muted age, design 4.3)
        source_row = QHBoxLayout()
        source_row.setContentsMargins(0, 0, 0, 0)
        source_row.setSpacing(6)
        self.favicon_label = QLabel()
        self.favicon_label.setFixedSize(16, 16)
        self.source_domain = QLabel()
        self.source_domain.setProperty("role", "ws-domain")
        self.source_domain.setTextFormat(Qt.TextFormat.PlainText)
        self.source_label = QLabel()
        self.source_label.setProperty("role", "caption")
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        source_row.addWidget(self.favicon_label, 0, Qt.AlignmentFlag.AlignVCenter)
        source_row.addWidget(self.source_domain, 0, Qt.AlignmentFlag.AlignVCenter)
        source_row.addWidget(self.source_label, 1, Qt.AlignmentFlag.AlignVCenter)
        info_col.addLayout(source_row)

        # Title + episode line
        self.stream_title = ClampedLabel(2)
        self.stream_title.setProperty("role", "ws-title")
        self.stream_title.setTextFormat(Qt.TextFormat.PlainText)
        self.episode_line = QLabel()
        self.episode_line.setProperty("role", "secondary")
        self.episode_line.setTextFormat(Qt.TextFormat.PlainText)
        self.episode_line.setWordWrap(True)
        info_col.addWidget(self.stream_title)
        info_col.addWidget(self.episode_line)

        # Facts chips row (wraps on narrow widths, design 4.2)
        self.chips_box = QWidget()
        self.chips_box.setAutoFillBackground(False)
        self.chips_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.chips_row = _FlowLayout(self.chips_box, spacing=6)
        self._chips: list[QLabel] = []
        info_col.addWidget(self.chips_box)

        # Shared Open page button (beside Play in W1, right of status in W3; icon-only at 800 px)
        self.open_page_button = QPushButton(_tr("Open page"))
        self.open_page_button.setAccessibleName(_tr("Open page in browser"))
        self.open_page_button.setToolTip(_tr("Open page in browser"))
        set_icon(self.open_page_button, "external-link", "text", ICON["sm"])
        self.open_page_button.clicked.connect(lambda: self.openPageRequested.emit(None))

        # State area: W1 (ready)
        self.ready_box = QWidget()
        self.ready_box.setAutoFillBackground(False)
        ready_col = QVBoxLayout(self.ready_box)
        ready_col.setContentsMargins(0, 2, 0, 0)
        ready_col.setSpacing(SPACING["s2"])
        self.resume_row = QWidget()
        self.resume_row.setAutoFillBackground(False)
        res_lay = QVBoxLayout(self.resume_row)
        res_lay.setContentsMargins(0, 0, 0, 0)
        res_lay.setSpacing(4)
        self.resume_bar = QProgressBar()
        self.resume_bar.setObjectName("WsResumeBar")
        self.resume_bar.setRange(0, 1000)
        self.resume_bar.setTextVisible(False)
        self.resume_caption = QLabel()
        self.resume_caption.setProperty("role", "caption")
        res_lay.addWidget(self.resume_bar)
        res_lay.addWidget(self.resume_caption)
        self.play_button = QPushButton(_tr("Play"))
        self.play_button.setProperty("variant", "accent")
        set_icon(self.play_button, "play", "accent-contrast", ICON["sm"])
        self.play_button.clicked.connect(
            lambda: self.commandRequested.emit(PlayWebStream(resume=self._primary_resume))
        )
        self._ready_actions = QHBoxLayout()
        self._ready_actions.setContentsMargins(0, 0, 0, 0)
        self._ready_actions.setSpacing(SPACING["s2"])
        self._ready_actions.addWidget(self.play_button)
        self._ready_actions.addWidget(self.open_page_button)
        self._ready_actions.addStretch(1)
        ready_col.addWidget(self.resume_row)
        ready_col.addLayout(self._ready_actions)
        info_col.addWidget(self.ready_box)

        # State area: W2 / W3 / W8 status row
        self.status_row_widget = QWidget()
        self.status_row_widget.setAutoFillBackground(False)
        self._status_layout = QHBoxLayout(self.status_row_widget)
        self._status_layout.setContentsMargins(0, 2, 0, 0)
        self._status_layout.setSpacing(SPACING["s2"])
        self.mode_badge = ModeBadge()
        self.status_icon = QLabel()
        self.status_icon.setFixedSize(ICON["sm"], ICON["sm"])
        self.status_text = QLabel()
        self.status_text.setProperty("role", "secondary")
        self.status_cancel = QPushButton(_tr("Cancel"))
        self.status_cancel.clicked.connect(
            lambda: self.commandRequested.emit(CancelWebStreamWait())
        )
        self._status_layout.addWidget(self.mode_badge)
        self._status_layout.addWidget(self.status_icon)
        self._status_layout.addWidget(self.status_text, 1)
        self._status_layout.addWidget(self.status_cancel)
        info_col.addWidget(self.status_row_widget)

        # State area: W4-W7 notice box (buttons under text so narrow widths never squeeze, 4.2/4.3)
        self.notice_box = QFrame()
        self.notice_box.setObjectName("WsNotice")
        self.notice_box.setProperty("tone", "progress")
        notice_col = QVBoxLayout(self.notice_box)
        notice_col.setContentsMargins(SPACING["s3"], SPACING["s3"], SPACING["s3"], SPACING["s3"])
        notice_col.setSpacing(SPACING["s2"])
        notice_head = QHBoxLayout()
        notice_head.setContentsMargins(0, 0, 0, 0)
        notice_head.setSpacing(SPACING["s2"])
        self.notice_icon = QLabel()
        self.notice_icon.setFixedSize(18, 18)
        self.notice_title = QLabel()
        self.notice_title.setProperty("role", "body-strong")
        notice_head.addWidget(self.notice_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        notice_head.addWidget(self.notice_title, 1, Qt.AlignmentFlag.AlignVCenter)
        self.notice_body = QLabel()
        self.notice_body.setProperty("role", "secondary")
        self.notice_body.setWordWrap(True)

        # W4 3-step horizontal progress indicator (design 4.3, 4.4)
        self.steps_widget = QWidget()
        self.steps_widget.setAutoFillBackground(False)
        steps_lay = QHBoxLayout(self.steps_widget)
        steps_lay.setContentsMargins(0, 2, 0, 2)
        steps_lay.setSpacing(SPACING["s2"])
        self._switch_step_icons: list[QLabel] = []
        self._switch_step_labels: list[QLabel] = []
        self._switch_step_lines: list[QFrame] = []
        for idx, step_text in enumerate((_tr("Open page"), _tr("Get stream"), _tr("Start on TV"))):
            if idx > 0:
                line = QFrame()
                line.setProperty("wsStepLine", "open")
                self._switch_step_lines.append(line)
                steps_lay.addWidget(line, 0, Qt.AlignmentFlag.AlignVCenter)
            step_icon = QLabel()
            step_icon.setFixedSize(ICON["sm"], ICON["sm"])
            step_lbl = QLabel(step_text)
            step_lbl.setProperty("role", "secondary")
            self._switch_step_icons.append(step_icon)
            self._switch_step_labels.append(step_lbl)
            steps_lay.addWidget(step_icon, 0, Qt.AlignmentFlag.AlignVCenter)
            steps_lay.addWidget(step_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        steps_lay.addStretch(1)
        self.steps_widget.hide()

        self.show_tab_button = QPushButton(_tr("Show the episode tab"))
        self.show_tab_button.setProperty("variant", "accent")
        set_icon(self.show_tab_button, "app-window", "accent-contrast", ICON["sm"])
        self.show_tab_button.clicked.connect(lambda: self.commandRequested.emit(ShowEpisodeTab()))
        self.show_tab_button.hide()

        self.notice_cancel = QPushButton(_tr("Cancel"))
        self.notice_cancel.clicked.connect(
            lambda: self.commandRequested.emit(CancelWebStreamWait())
        )
        notice_acts = QHBoxLayout()
        notice_acts.setContentsMargins(0, 0, 0, 0)
        notice_acts.setSpacing(SPACING["s2"])
        notice_acts.addWidget(self.show_tab_button)
        notice_acts.addWidget(self.notice_cancel)
        notice_acts.addStretch(1)
        notice_col.addLayout(notice_head)
        notice_col.addWidget(self.steps_widget)
        notice_col.addWidget(self.notice_body)
        notice_col.addLayout(notice_acts)
        info_col.addWidget(self.notice_box)

        top_row.addLayout(info_col, 1)
        card_col.addLayout(top_row)

        # Card footer divider + Up next / Autoplay / W7 no-list note
        self.footer_divider = QFrame()
        self.footer_divider.setObjectName("WsDivider")
        card_col.addWidget(self.footer_divider)

        self.footer_row = QWidget()
        self.footer_row.setAutoFillBackground(False)
        footer_lay = QHBoxLayout(self.footer_row)
        footer_lay.setContentsMargins(0, 0, 0, 0)
        footer_lay.setSpacing(SPACING["s2"])
        self.up_next_icon = QLabel()
        self.up_next_icon.setFixedSize(ICON["sm"], ICON["sm"])
        set_icon(self.up_next_icon, "skip-forward", "text-secondary", ICON["sm"])
        self.up_next_prefix = QLabel(_tr("Up next"))
        self.up_next_prefix.setProperty("role", "secondary")
        self.up_next_label = QLabel()
        self.up_next_label.setProperty("role", "secondary")
        self.up_next_label.setWordWrap(True)
        self.autoplay_switch = QCheckBox(_tr("Autoplay"))
        self.autoplay_switch.setProperty("switch", "true")
        self.autoplay_switch.setAccessibleName(_tr("Play next episode automatically"))
        self.autoplay_switch.toggled.connect(self._on_autoplay_toggled)
        footer_lay.addWidget(self.up_next_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        footer_lay.addWidget(self.up_next_prefix, 0, Qt.AlignmentFlag.AlignVCenter)
        footer_lay.addWidget(self.up_next_label, 1, Qt.AlignmentFlag.AlignVCenter)
        footer_lay.addWidget(self.autoplay_switch, 0, Qt.AlignmentFlag.AlignVCenter)
        card_col.addWidget(self.footer_row)

        active_col.addWidget(self.card)

        # Episodes header + list
        self.episodes_box = QWidget()
        self.episodes_box.setAutoFillBackground(False)
        ep_col = QVBoxLayout(self.episodes_box)
        ep_col.setContentsMargins(0, 0, 0, 0)
        ep_col.setSpacing(SPACING["s2"])
        ep_hdr = QHBoxLayout()
        ep_hdr.setContentsMargins(0, 0, 0, 0)
        ep_hdr.setSpacing(SPACING["s2"])
        self.episodes_heading = QLabel(_tr("Episodes"))
        self.episodes_heading.setProperty("role", "body-strong")
        self.episodes_meta = QLabel()
        self.episodes_meta.setProperty("role", "secondary")
        ep_hdr.addWidget(self.episodes_heading)
        ep_hdr.addWidget(self.episodes_meta)
        ep_hdr.addStretch(1)
        ep_col.addLayout(ep_hdr)

        self.episode_model = WebEpisodeModel(self)
        self.episode_list = WebEpisodeList(self.episode_model, self)
        self.episode_list.setAccessibleName(_tr("Episodes"))
        self.episode_list.episodeActivated.connect(self._on_episode_activated)
        self.episode_list.episodeMenuRequested.connect(self._open_episode_menu)
        ep_col.addWidget(self.episode_list, 1)
        active_col.addWidget(self.episodes_box, 1)
        self._no_episodes_spacer = QWidget()
        self._no_episodes_spacer.setAutoFillBackground(False)
        self._no_episodes_spacer.hide()
        active_col.addWidget(self._no_episodes_spacer, 1)

        # Stack
        self.body = QStackedWidget()
        self.body.setObjectName("GlassViewport")
        self.body.setAutoFillBackground(False)
        self.body.setMinimumHeight(1)
        self.body.addWidget(self.empty_page)
        self.body.addWidget(self.active_page)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, SPACING["s2"], 0, 0)
        root.setSpacing(SPACING["s3"])
        root.addLayout(title_row)
        root.addWidget(self.body, 1)

        self._age_timer = QTimer(self, interval=AGE_REFRESH_MS)
        self._age_timer.timeout.connect(self._refresh_age)
        self.show_state(self.snapshot)

    # ---- public API -------------------------------------------------------------------------

    def set_narrow(self, narrow: bool) -> None:
        self.narrow = narrow
        self.poster.set_narrow(narrow)
        self.open_page_button.setText("" if narrow else _tr("Open page"))
        self.open_page_button.setProperty("compact", "true" if narrow else "false")
        self.open_page_button.style().unpolish(self.open_page_button)
        self.open_page_button.style().polish(self.open_page_button)
        self.open_page_button.setToolTip(_tr("Open page in browser"))

    def set_density(self, density: Density) -> None:
        self.episode_list.set_density(density)

    def set_reduce_effects(self, on: bool) -> None:
        self.episode_list.set_reduce_effects(on)

    def set_play_held(self, held: bool) -> None:
        self._play_held = held
        self._sync_play_enabled()

    def show_state(self, s: Snapshot) -> None:
        self.snapshot = s
        ws = s.web_stream
        self._render_extension(ws.extension)
        has_stream = ws.stream is not None
        playing_this = (
            has_stream
            and ws.current_source is PlaybackSource.WEB_STREAM
            and ws.phase in (WebStreamPhase.PLAYING, WebStreamPhase.LOADING)
        )
        page_url = self._url_provider(None) if has_stream else None
        has_safe_url = is_safe_http_url(page_url)
        self.act_open_page.setEnabled(has_safe_url)
        self.act_copy_page.setEnabled(has_safe_url)
        self.act_play_beginning.setEnabled(has_stream and self._can_play(s))
        self.act_clear.setEnabled(has_stream and not playing_this)

        if ws.stream is None:
            self._render_empty(ws.extension)
            self.body.setCurrentWidget(self.empty_page)
            self._age_timer.stop()
            self.episode_model.set_state(ws, s.state)
            self.episode_list.update_spinner()
            return

        self.body.setCurrentWidget(self.active_page)
        self._render_card(s, ws, ws.stream, has_safe_url=has_safe_url)
        self._render_episodes(s, ws)
        if self.isVisible() and not self._age_timer.isActive():
            self._age_timer.start()

    # ---- internal rendering -----------------------------------------------------------------

    def _can_play(self, s: Snapshot) -> bool:
        status = derived.device_status(s)
        has_device = status not in (derived.DeviceStatus.NONE, derived.DeviceStatus.UNREACHABLE)
        return has_device and not self._play_held

    def _sync_play_enabled(self) -> None:
        can = self._can_play(self.snapshot)
        status = derived.device_status(self.snapshot)
        has_device = status not in (derived.DeviceStatus.NONE, derived.DeviceStatus.UNREACHABLE)
        self.play_button.setEnabled(can)
        self.play_button.setToolTip("" if has_device else _tr("Choose a device first"))
        self.act_play_beginning.setEnabled(self.snapshot.web_stream.stream is not None and can)

    def _render_extension(self, ext: WebStreamExtension) -> None:
        tone, label = extension_status_display(ext)
        dot = "dot-hollow" if ext.status is ExtensionStatus.NOT_CONNECTED else "dot"
        set_icon(self.ext_dot, dot, tone, 8)
        self.ext_status.setText(label)

    def _render_empty(self, ext: WebStreamExtension) -> None:
        self.empty_title.setText(_tr("No web stream to play"))
        self.empty_hint.setText(_tr("Videos you send from your browser show up here."))
        connected = ext.status in (ExtensionStatus.CONNECTED, ExtensionStatus.OFF)
        disc1 = self._step_discs[0]
        if connected:
            browser = ext.browser or _tr("your browser")
            steps = (
                (
                    _tr("Browser connected"),
                    _tr("{browser} can send videos.").format(browser=browser),
                ),
                (_tr("Play a video"), _tr("On any site, in that browser.")),
                (
                    _tr("Press Send to app"),
                    _tr("The button on the video, or the extension's panel."),
                ),
            )
            disc1.setText("")
            set_icon(disc1, "check", "ok", 14)
            if disc1.property("wsDisc") != "ok":
                disc1.setProperty("wsDisc", "ok")
                disc1.style().unpolish(disc1)
                disc1.style().polish(disc1)
            self.setup_button.hide()
        else:
            steps = (
                (
                    _tr("Connect your browser"),
                    _tr("Add the ChromecastPlaylist extension, then click Connect in its panel."),
                ),
                (_tr("Play a video"), _tr("On any site, in that browser.")),
                (
                    _tr("Press Send to app"),
                    _tr("The button on the video, or the extension's panel."),
                ),
            )
            disc1.setPixmap(QPixmap())
            disc1.setProperty("ccIconName", None)
            disc1.setText("1")
            if disc1.property("wsDisc") != "true":
                disc1.setProperty("wsDisc", "true")
                disc1.style().unpolish(disc1)
                disc1.style().polish(disc1)
            self.setup_button.show()
        for heading, body, (title_txt, body_txt) in zip(
            self._step_titles, self.step_labels, steps, strict=True
        ):
            heading.setText(title_txt)
            body.setText(body_txt)

    def _render_card(
        self,
        s: Snapshot,
        ws: WebStreamState,
        stream: WebStreamSummary,
        *,
        has_safe_url: bool,
    ) -> None:
        poster = self._poster_provider() if stream.has_poster else None
        favicon = self._favicon_provider() if stream.has_favicon else None
        self.poster.set_content(
            title=stream.title, domain=stream.domain, poster=poster, favicon=favicon
        )

        # Favicon + domain + age
        fav_img = QImage()
        if favicon is not None and fav_img.loadFromData(favicon.data) and not fav_img.isNull():
            pix = QPixmap.fromImage(
                fav_img.scaled(
                    16,
                    16,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
            self.favicon_label.setProperty("ccIconName", None)
            self.favicon_label.setPixmap(pix)
        else:
            set_icon(self.favicon_label, "globe", "text-secondary", 14)
        self._refresh_age()
        self.open_page_button.setEnabled(has_safe_url)

        self.stream_title.set_full_text(stream.title or stream.domain)
        ep_line = self._episode_line_for(ws, stream)
        self.episode_line.setText(ep_line)
        self.episode_line.setVisible(bool(ep_line))
        card_a11y = _tr("Web stream: {title}").format(title=stream.title or stream.domain)
        if stream.season is not None and stream.episode is not None:
            card_a11y = _tr("Web stream: {title}, season {s} episode {e}").format(
                title=stream.title or stream.domain, s=stream.season, e=stream.episode
            )
        elif stream.episode is not None:
            card_a11y = _tr("Web stream: {title}, episode {e}").format(
                title=stream.title or stream.domain, e=stream.episode
            )
        self.card.setAccessibleName(card_a11y)

        # Facts chips
        chips: list[str] = []
        if stream.server_label:
            chips.append(_tr("Server {label}").format(label=stream.server_label))
        if stream.height is not None:
            chips.append(f"{stream.height}p")
        if stream.audio_label:
            chips.append(stream.audio_label)
        sub_chip = format_subtitles_chip(stream.subtitle_languages, stream.subtitle_count)
        if sub_chip:
            chips.append(sub_chip)
        self._set_chips(chips)

        # State area
        self.ready_box.hide()
        self.status_row_widget.hide()
        self.notice_box.hide()

        device = selected_device(s)
        dev_name = device.name if device is not None else _tr("TV")
        phase = ws.phase

        if phase is WebStreamPhase.READY:
            label, use_resume = format_primary_action(
                stream, resume_on_play=s.settings.resume_on_play
            )
            self._primary_resume = use_resume
            self.play_button.setText(label)
            self.play_button.setAccessibleName(label)
            self._sync_play_enabled()
            show_resume = (
                stream.resume_position is not None
                and stream.resume_position > 0
                and s.settings.resume_on_play
            )
            self.resume_row.setVisible(show_resume)
            if show_resume and stream.resume_position is not None:
                frac = (
                    min(max(stream.resume_position / stream.duration, 0.0), 1.0)
                    if stream.duration and stream.duration > 0
                    else 0.0
                )
                self.resume_bar.setValue(round(frac * 1000))
                self.resume_bar.setVisible(bool(stream.duration and stream.duration > 0))
                self.resume_caption.setText(
                    _tr("Stopped at {time}").format(time=format_time(stream.resume_position))
                )
            if self._ready_actions.indexOf(self.open_page_button) < 0:
                self._ready_actions.insertWidget(1, self.open_page_button)
            self.open_page_button.show()
            self.ready_box.show()
        elif phase is WebStreamPhase.LOADING:
            self.mode_badge.hide()
            set_icon(self.status_icon, "loader", "accent-text", ICON["sm"])
            self.status_icon.show()
            self.status_text.setText(_tr("Loading on {device}...").format(device=dev_name))
            self.status_cancel.hide()
            self.open_page_button.hide()
            self.status_row_widget.show()
        elif phase is WebStreamPhase.PLAYING:
            mode = derived.mode(s)
            if mode is not None:
                self.mode_badge.set_mode(mode)
                self.mode_badge.show()
            else:
                self.mode_badge.hide()
            self.status_icon.hide()
            if s.state is PlayerState.PAUSED:
                self.status_text.setText(_tr("Paused on {device}").format(device=dev_name))
            elif s.state is PlayerState.BUFFERING:
                self.status_text.setText(_tr("Buffering on {device}...").format(device=dev_name))
            else:
                self.status_text.setText(_tr("Playing on {device}").format(device=dev_name))
            self.status_cancel.hide()
            if self._status_layout.indexOf(self.open_page_button) < 0:
                self._status_layout.addWidget(self.open_page_button)
            self.open_page_button.show()
            self.status_row_widget.show()
        elif phase is WebStreamPhase.REFRESHING:
            self.mode_badge.hide()
            set_icon(self.status_icon, "loader", "accent-text", ICON["sm"])
            self.status_icon.show()
            self.status_text.setText(_tr("Refreshing the stream..."))
            self.status_cancel.show()
            self.open_page_button.hide()
            self.status_row_widget.show()
        elif phase in _WAITING_PHASES:
            self.open_page_button.hide()
            self._render_notice(s, ws)
            self.notice_box.show()

        # Footer (Up next / Last episode / No episode list)
        self.autoplay_switch.blockSignals(True)
        self.autoplay_switch.setChecked(s.settings.web_stream_auto_next)
        self.autoplay_switch.blockSignals(False)
        if ws.episodes:
            if ws.up_next_index is not None and 0 <= ws.up_next_index < len(ws.episodes):
                nxt = ws.episodes[ws.up_next_index]
                nxt_label = (
                    _tr("Episode {n} · {title}").format(n=nxt.number, title=nxt.title)
                    if nxt.number is not None and nxt.title
                    else _episode_display_title(nxt)
                )
                self.up_next_icon.show()
                self.up_next_prefix.show()
                self.autoplay_switch.show()
                _set_role(self.up_next_label, "body-strong")
                self.up_next_label.setText(nxt_label)
            else:
                self.up_next_icon.hide()
                self.up_next_prefix.hide()
                self.autoplay_switch.hide()
                _set_role(self.up_next_label, "secondary")
                self.up_next_label.setText(_tr("Last episode in the list"))
        else:
            self.up_next_icon.hide()
            self.up_next_prefix.hide()
            self.autoplay_switch.hide()
            _set_role(self.up_next_label, "secondary")
            self.up_next_label.setText(
                _tr(
                    "No episode list on this page. Start the next episode there: it is sent here"
                    " automatically."
                )
            )

    def _episode_line_for(self, ws: WebStreamState, stream: WebStreamSummary) -> str:
        """During W4-W6 show the target episode on the card's episode line (design 4.3, 4.4)."""
        if ws.phase in (
            WebStreamPhase.SWITCHING,
            WebStreamPhase.NEEDS_CLICK,
            WebStreamPhase.NEEDS_BROWSER,
            WebStreamPhase.NEEDS_TAB,
        ):
            target = next((ep for ep in ws.episodes if ep.current), None)
            if target is not None or ws.target_episode is not None:
                parts: list[str] = []
                if stream.season is not None:
                    parts.append(_tr("Season {n}").format(n=stream.season))
                num = target.number if target is not None else ws.target_episode
                if num is not None:
                    parts.append(_tr("Episode {n}").format(n=num))
                if target is not None and target.title:
                    parts.append(target.title)
                if parts:
                    return " · ".join(parts)
        return format_episode_line(stream)

    def _render_notice(self, s: Snapshot, ws: WebStreamState) -> None:
        phase = ws.phase
        n = ws.target_episode
        ep_ref = _tr("episode {n}").format(n=n) if n is not None else _tr("the next episode")
        browser = ws.extension.browser or _tr("your browser")
        show_steps = False
        show_tab_btn = False
        if phase is WebStreamPhase.SWITCHING:
            tone = "progress"
            glyph = "loader"
            icon_role = "accent-text"
            title = (
                _tr("Loading episode {n}").format(n=n)
                if n is not None
                else _tr("Loading next episode")
            )
            body = (
                _tr(
                    "Your browser shows the episode tab for a moment, then goes back to the tab"
                    " you were on."
                )
                if s.settings.web_stream_show_tab
                else _tr("Keep the episode tab open in your browser.")
            )
            show_steps = True
            self._render_switch_steps(ws.switch_step)
        elif phase is WebStreamPhase.NEEDS_CLICK:
            tone = "warn"
            glyph = "mouse-pointer-click"
            icon_role = "warn"
            title = _tr("Press play in your browser")
            body = _tr(
                "The player for {ep} waits for a click. Casting continues as soon as the video"
                " starts."
            ).format(ep=ep_ref)
            show_tab_btn = True
        elif phase is WebStreamPhase.NEEDS_BROWSER:
            tone = "warn"
            glyph = "app-window"
            icon_role = "warn"
            title = _tr("Open your browser")
            body = _tr(
                "The video loads when {browser} is open and Send to app is on in the extension."
            ).format(browser=browser)
        elif phase is WebStreamPhase.NEEDS_TAB:
            tone = "warn"
            glyph = "app-window"
            icon_role = "warn"
            title = _tr("Show the episode tab in your browser")
            body = _tr(
                "The video is loading in a background tab. Its player starts only when the tab is"
                " shown."
            )
            show_tab_btn = True
        else:
            tone = "warn"
            glyph = "app-window"
            icon_role = "warn"
            title = _tr("Pick the next episode in your browser")
            body = _tr("Start it on the page. It is sent here as soon as it plays.")
        if self.notice_box.property("tone") != tone:
            self.notice_box.setProperty("tone", tone)
            self.notice_box.style().unpolish(self.notice_box)
            self.notice_box.style().polish(self.notice_box)
        self.steps_widget.setVisible(show_steps)
        self.show_tab_button.setVisible(show_tab_btn)
        set_icon(self.notice_icon, glyph, icon_role, 18)
        prev_title = self.notice_title.text()
        self.notice_title.setText(title)
        self.notice_body.setText(body)
        if title != prev_title and self.isVisible():
            QAccessible.updateAccessibility(
                QAccessibleEvent(self.notice_title, QAccessible.Event.NameChanged)
            )

    def _render_switch_steps(self, step: SwitchStep | None) -> None:
        order = {SwitchStep.OPENED: 0, SwitchStep.CAPTURING: 1, SwitchStep.STARTING: 2}
        active = order.get(step or SwitchStep.OPENED, 0)
        for idx, (ico, lbl) in enumerate(
            zip(self._switch_step_icons, self._switch_step_labels, strict=True)
        ):
            if idx < active:
                set_icon(ico, "circle-check", "ok", ICON["sm"])
                _set_role(lbl, "secondary")
            elif idx == active:
                set_icon(ico, "loader", "accent-text", ICON["sm"])
                _set_role(lbl, "body-strong")
            else:
                set_icon(ico, "dot-hollow", "text-muted", ICON["sm"])
                _set_role(lbl, "secondary")
        for idx, line in enumerate(self._switch_step_lines):
            state = "done" if idx < active else "open"
            if line.property("wsStepLine") != state:
                line.setProperty("wsStepLine", state)
                line.style().unpolish(line)
                line.style().polish(line)

    def _set_chips(self, texts: list[str]) -> None:
        if [chip.text() for chip in self._chips] == texts:
            self.chips_box.setVisible(bool(texts))
            return
        while self.chips_row.count():
            item = self.chips_row.takeAt(0)
            if item is not None and (w := item.widget()) is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._chips.clear()
        for text in texts:
            chip = QLabel(text)
            chip.setProperty("wsChip", "true")
            chip.setTextFormat(Qt.TextFormat.PlainText)
            self._chips.append(chip)
            self.chips_row.addWidget(chip)
        self.chips_box.setVisible(bool(texts))
        self.chips_box.updateGeometry()

    def _render_episodes(self, s: Snapshot, ws: WebStreamState) -> None:
        self.episode_model.set_state(ws, s.state)
        self.episode_list.update_spinner()
        if not ws.episodes:
            self.episodes_box.hide()
            self._no_episodes_spacer.show()
            return
        self._no_episodes_spacer.hide()
        watched = sum(1 for ep in ws.episodes if ep.watched)
        self.episodes_meta.setText(
            _tr("{total} · {watched} watched").format(total=len(ws.episodes), watched=watched)
        )
        self.episodes_box.show()

    def _refresh_age(self) -> None:
        stream = self.snapshot.web_stream.stream
        if stream is None:
            return
        age = format_sent_age(stream.sent_at, self._clock())
        self.source_domain.setText(stream.domain)
        self.source_label.setText(f"· sent {age.lower()}")

    def _on_autoplay_toggled(self, checked: bool) -> None:
        self.commandRequested.emit(UpdateSettings(web_stream_auto_next=checked))

    def _is_playing_episode_row(self, row: int) -> bool:
        ws = self.snapshot.web_stream
        if not (0 <= row < len(ws.episodes)):
            return False
        return (
            ws.episodes[row].current
            and ws.current_source is PlaybackSource.WEB_STREAM
            and ws.phase in (WebStreamPhase.PLAYING, WebStreamPhase.LOADING)
        )

    def _on_episode_activated(self, row: int) -> None:
        ws = self.snapshot.web_stream
        if self._play_held or not (0 <= row < len(ws.episodes)):
            return
        if self._is_playing_episode_row(row):
            return
        self.commandRequested.emit(PlayWebEpisode(row))

    def _open_episode_menu(self, row: int, global_pos: QPoint) -> None:
        url = self._url_provider(row)
        safe = is_safe_http_url(url)
        menu = StyledMenu(self)
        act_play = menu.addAction(_tr("Play episode"))
        set_action_icon(act_play, "play")
        act_play.setEnabled(not self._play_held and not self._is_playing_episode_row(row))
        act_play.triggered.connect(lambda: self._on_episode_activated(row))
        act_open = menu.addAction(_tr("Open episode page"))
        set_action_icon(act_open, "external-link")
        act_open.setEnabled(safe)
        act_open.triggered.connect(lambda: self.openPageRequested.emit(row))
        act_copy = menu.addAction(_tr("Copy page address"))
        set_action_icon(act_copy, "copy")
        act_copy.setEnabled(safe)
        act_copy.triggered.connect(lambda: self.copyPageRequested.emit(row))
        self._episode_menu = menu
        menu.popup(global_pos)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self.snapshot.web_stream.stream is not None:
            self._refresh_age()
            if not self._age_timer.isActive():
                self._age_timer.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._age_timer.stop()
        super().hideEvent(event)
