"""M11.23 glass backdrop, shadow, surface and combo helpers.

Spec: the M11.23 desktop glass design.

Pure Qt painting and lightweight widget helpers: no live backdrop blur, no WebEngine, no core
logic. Cached mesh and shadow pixmaps keep hover and scrolling inexpensive while refreshing cleanly
on window resize, theme switch, and device pixel ratio changes.
"""

import math
from collections import OrderedDict
from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QRadialGradient,
    QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QMenu,
    QStyledItemDelegate,
    QToolButton,
    QWidget,
)

from chromecastplaylist.core.settings import UiStyle
from chromecastplaylist.ui.theme.tokens import (
    DARK,
    GLASS,
    MESH_LAYERS,
    MESH_RADIUS,
    MESH_STRETCH_X,
    RADIUS,
    SHADOW_CONTROL_BLUR,
    SHADOW_CONTROL_OFFSET_Y,
    SHADOW_CONTROL_PRIMARY_BLUR,
    SHADOW_FLOAT_LAYERS,
    Scheme,
    colors,
)

# Outward paint padding required around a floating surface to hold its two soft shadow layers.
SHADOW_PAD_X = 20
SHADOW_PAD_TOP = 16
SHADOW_PAD_BOTTOM = 28

_SHADOW_CACHE_MAX = 24
_reduce_effects = False
_current_style: UiStyle = UiStyle.DEFAULT


def current_scheme() -> Scheme:
    """The scheme ``apply_theme`` set, read back from the application palette."""
    if QApplication.instance() is None:
        return "dark"
    window = QApplication.palette().window().color().name()
    return "dark" if window == DARK["bg"] else "light"


def current_style() -> UiStyle:
    """The active desktop visual theme (defaults to :attr:`UiStyle.DEFAULT`)."""
    return _current_style


def set_current_style(style: UiStyle) -> None:
    """Record the active desktop visual theme for custom-painted widgets."""
    global _current_style
    _current_style = style


def reduce_effects() -> bool:
    """True when the user turned Reduce effects on (suppresses shadows and glow)."""
    return _reduce_effects


def set_reduce_effects(on: bool) -> None:
    """Toggle M11.23 glass shadow suppression; callers refresh open widgets afterwards."""
    global _reduce_effects
    _reduce_effects = on


def glass_color(scheme: Scheme, role: str, alpha_scale: float = 1.0) -> QColor:
    """``QColor`` for an M11.23 glass token role with exact byte alpha."""
    hex_colour, alpha = GLASS[scheme][role]
    result = QColor(hex_colour)
    result.setAlpha(max(0, min(255, round(alpha * alpha_scale * 255))))
    return result


# ---- colour mesh backdrop ------------------------------------------------------------------


def paint_mesh(painter: QPainter, rect: QRectF, scheme: Scheme) -> None:
    """Paint the 4-layer static radial colour mesh into ``rect``."""
    if rect.width() <= 0 or rect.height() <= 0:
        return
    painter.fillRect(rect, QColor(colors(scheme)["bg"]))
    painter.save()
    painter.translate(rect.topLeft())
    painter.scale(rect.width(), rect.height())
    for cx, cy, hex_colour, alpha in MESH_LAYERS[scheme]:
        tone = QColor(hex_colour)
        tone.setAlphaF(alpha)
        clear = QColor(tone)
        clear.setAlpha(0)
        glow = QRadialGradient(cx / MESH_STRETCH_X, cy, MESH_RADIUS)
        glow.setColorAt(0.0, tone)
        glow.setColorAt(1.0, clear)
        brush = QBrush(glow)
        brush.setTransform(QTransform.fromScale(MESH_STRETCH_X, 1.0))
        painter.fillRect(QRectF(0.0, 0.0, 1.0, 1.0), brush)
    painter.restore()


class MeshBackdropCache:
    """Caches the rendered mesh ``QPixmap`` by ``(width, height, scheme, dpr)``."""

    def __init__(self) -> None:
        self._key: tuple[int, int, Scheme, float] | None = None
        self._pixmap = QPixmap()
        self.rebuilds = 0

    def invalidate(self) -> None:
        self._key = None
        self._pixmap = QPixmap()

    def pixmap(self, size: QSize, scheme: Scheme, dpr: float = 1.0) -> QPixmap:
        w, h = size.width(), size.height()
        if w <= 0 or h <= 0:
            return QPixmap()
        ratio = max(round(dpr, 3), 1.0)
        key = (w, h, scheme, ratio)
        if key == self._key and not self._pixmap.isNull():
            return self._pixmap
        pixmap = QPixmap(max(1, round(w * ratio)), max(1, round(h * ratio)))
        pixmap.setDevicePixelRatio(ratio)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_mesh(painter, QRectF(0.0, 0.0, float(w), float(h)), scheme)
        painter.end()
        self._key = key
        self._pixmap = pixmap
        self.rebuilds += 1
        return pixmap


# ---- floating shadows ----------------------------------------------------------------------


def paint_floating_shadow(painter: QPainter, shape: QRectF, radius: float, scheme: Scheme) -> None:
    """Paint the two soft floating shadow layers behind ``shape`` (contact + ambient)."""
    base = glass_color(scheme, "shadow-float")
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    for offset_y, spread, coefficient in SHADOW_FLOAT_LAYERS:
        box = shape.translated(0.0, float(offset_y))
        for distance in range(spread, -1, -1):
            ink = QColor(base)
            ink.setAlphaF(coefficient / spread * math.exp(-2.0 * (distance / spread) ** 2))
            painter.setBrush(ink)
            painter.drawRoundedRect(
                box.adjusted(-distance, -distance, distance, distance),
                radius + distance,
                radius + distance,
            )
    painter.restore()


class FloatingShadowCache:
    """Bounded LRU cache of rendered floating-shadow pixmaps keyed by shape, scheme, and DPR."""

    def __init__(self, max_entries: int = _SHADOW_CACHE_MAX) -> None:
        self._max = max_entries
        self._items: OrderedDict[tuple[int, int, int, Scheme, float], QPixmap] = OrderedDict()
        self.rebuilds = 0

    def clear(self) -> None:
        self._items.clear()

    def pixmap(self, size: QSize, radius: int, scheme: Scheme, dpr: float = 1.0) -> QPixmap:
        w, h = size.width(), size.height()
        if w <= 0 or h <= 0:
            return QPixmap()
        ratio = max(round(dpr, 3), 1.0)
        key = (w, h, radius, scheme, ratio)
        cached = self._items.get(key)
        if cached is not None:
            self._items.move_to_end(key)
            return cached
        pw = w + 2 * SHADOW_PAD_X
        ph = h + SHADOW_PAD_TOP + SHADOW_PAD_BOTTOM
        pixmap = QPixmap(max(1, round(pw * ratio)), max(1, round(ph * ratio)))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        paint_floating_shadow(
            painter,
            QRectF(float(SHADOW_PAD_X), float(SHADOW_PAD_TOP), float(w), float(h)),
            float(radius),
            scheme,
        )
        painter.end()
        self._items[key] = pixmap
        while len(self._items) > self._max:
            self._items.popitem(last=False)
        self.rebuilds += 1
        return pixmap

    def paint(
        self,
        painter: QPainter,
        shape: QRect,
        radius: int,
        scheme: Scheme,
        dpr: float = 1.0,
    ) -> None:
        if shape.width() <= 0 or shape.height() <= 0:
            return
        pixmap = self.pixmap(shape.size(), radius, scheme, dpr)
        if not pixmap.isNull():
            painter.drawPixmap(shape.left() - SHADOW_PAD_X, shape.top() - SHADOW_PAD_TOP, pixmap)


_SHADOW_CACHE = FloatingShadowCache()


def paint_cached_floating_shadow(
    painter: QPainter,
    shape: QRect,
    radius: int,
    scheme: Scheme,
    dpr: float = 1.0,
) -> None:
    """Paint a cached floating shadow behind ``shape``."""
    _SHADOW_CACHE.paint(painter, shape, radius, scheme, dpr)


class GlassBackdrop(QWidget):
    """Main-window client backdrop painting the cached 4-layer mesh and tracked panel shadows."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GlassBackdrop")
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.mesh_cache = MeshBackdropCache()
        self._targets: list[tuple[QWidget, int, Callable[[], bool] | None]] = []

    def add_shadow_target(
        self,
        widget: QWidget,
        radius: int,
        *,
        when: Callable[[], bool] | None = None,
    ) -> None:
        """Draw a cached floating shadow behind ``widget`` (in backdrop coordinates)."""
        self._targets.append((widget, radius, when))
        widget.installEventFilter(self)

    def refresh(self) -> None:
        self.mesh_cache.invalidate()
        self.update()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if current_style() is UiStyle.GLASS and event.type() in (
            QEvent.Type.Move,
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.Hide,
            QEvent.Type.ParentChange,
        ):
            self.update()
        return super().eventFilter(watched, event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
            QEvent.Type.DevicePixelRatioChange,
        ):
            self.refresh()
        super().changeEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        scheme = current_scheme()
        painter = QPainter(self)
        if current_style() is not UiStyle.GLASS:
            painter.fillRect(event.rect(), QColor(colors(scheme)["bg"]))
            painter.end()
            return
        dpr = self.devicePixelRatioF()
        mesh = self.mesh_cache.pixmap(self.size(), scheme, dpr)
        if not mesh.isNull():
            painter.drawPixmap(0, 0, mesh)
        if not reduce_effects():
            dirty = event.rect()
            for widget, radius, predicate in self._targets:
                if not widget.isVisibleTo(self):
                    continue
                if predicate is not None and not predicate():
                    continue
                top_left = widget.mapTo(self, QPoint(0, 0))
                box = QRect(top_left, widget.size())
                bounds = box.adjusted(
                    -SHADOW_PAD_X, -SHADOW_PAD_TOP, SHADOW_PAD_X, SHADOW_PAD_BOTTOM
                )
                if bounds.intersects(dirty):
                    paint_cached_floating_shadow(painter, box, radius, scheme, dpr)
        painter.end()


class FloatingShadowOverlay(QWidget):
    """Non-interactive sibling shadow layer stacked directly under a floating child widget.

    Keeps shadows out of hit testing, focus, and layout size; ideal for overlays floating above
    scrolled content (e.g. ``NowPlayingPanel`` in Overlay mode).
    """

    def __init__(self, target: QWidget, radius: int, host: QWidget) -> None:
        super().__init__(host)
        self.target = target
        self.radius = radius
        self.host = host
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()
        target.installEventFilter(self)

    def sync(self) -> None:
        if (
            current_style() is not UiStyle.GLASS
            or reduce_effects()
            or self.target.parentWidget() is not self.host
            or not self.target.isVisibleTo(self.host)
        ):
            self.hide()
            return
        geom = self.target.geometry().adjusted(
            -SHADOW_PAD_X, -SHADOW_PAD_TOP, SHADOW_PAD_X, SHADOW_PAD_BOTTOM
        )
        if self.geometry() != geom:
            self.setGeometry(geom)
        self.stackUnder(self.target)
        if not self.isVisible():
            self.show()
        self.update()

    def refresh(self) -> None:
        self.sync()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.sync()
        super().changeEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.target and event.type() in (
            QEvent.Type.Move,
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.Hide,
            QEvent.Type.ParentChange,
            QEvent.Type.ZOrderChange,
        ):
            self.sync()
        return super().eventFilter(watched, event)

    def paintEvent(self, event: QPaintEvent) -> None:
        if current_style() is not UiStyle.GLASS or reduce_effects() or self.target.size().isEmpty():
            return
        painter = QPainter(self)
        shape = QRect(QPoint(SHADOW_PAD_X, SHADOW_PAD_TOP), self.target.size())
        paint_cached_floating_shadow(
            painter, shape, self.radius, current_scheme(), self.devicePixelRatioF()
        )
        painter.end()


# ---- icon control contact shadows ----------------------------------------------------------


class _ContactShadowFilter(QObject):
    """Keeps a button's contact shadow synced with enabled state, theme, and Reduce effects."""

    def __init__(
        self, button: QToolButton, effect: QGraphicsDropShadowEffect, *, primary: bool
    ) -> None:
        super().__init__(button)
        self._button = button
        self._effect = effect
        self._primary = primary

    def sync(self) -> None:
        self._effect.setColor(glass_color(current_scheme(), "shadow-control"))
        self._effect.setBlurRadius(
            SHADOW_CONTROL_PRIMARY_BLUR if self._primary else SHADOW_CONTROL_BLUR
        )
        self._effect.setOffset(0.0, float(SHADOW_CONTROL_OFFSET_Y))
        self._effect.setEnabled(
            current_style() is UiStyle.GLASS and self._button.isEnabled() and not reduce_effects()
        )

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._button and event.type() in (
            QEvent.Type.EnabledChange,
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.sync()
        return super().eventFilter(watched, event)


def install_contact_shadow(
    button: QToolButton, *, primary: bool = False
) -> QGraphicsDropShadowEffect:
    """Install the M11.23 faint contact shadow on an icon/toolbar ``QToolButton``.

    Automatically disables when the button is disabled or Reduce effects is on, and stays out of
    hit testing and layout size.
    """
    effect = QGraphicsDropShadowEffect(button)
    button.setGraphicsEffect(effect)
    watcher = _ContactShadowFilter(button, effect, primary=primary)
    button.installEventFilter(watcher)
    button.setProperty("ccContactShadow", True)
    button.setProperty("ccContactShadowPrimary", primary)
    button.setProperty("_ccContactShadowFilter", watcher)
    watcher.sync()
    return effect


def refresh_contact_shadows(root: QWidget) -> None:
    """Refresh all installed icon contact shadows under ``root`` after theme/effects changes."""
    for button in root.findChildren(QToolButton):
        watcher = button.property("_ccContactShadowFilter")
        if isinstance(watcher, _ContactShadowFilter):
            watcher.sync()


# ---- frosted surface & rim helpers ---------------------------------------------------------


def paint_sidebar_surface(
    painter: QPainter,
    rect: QRectF,
    scheme: Scheme,
    radius: float = float(RADIUS["sidebar"]),
    style: UiStyle | None = None,
) -> None:
    """Paint the sidebar fill and continuous right+bottom rim with a rounded lower-right corner.

    In :attr:`UiStyle.GLASS` this draws the M11.23 frosted vertical gradient and ``rim-main``
    stroke; in :attr:`UiStyle.DEFAULT` it keeps the exact 24 px rounded lower-right geometry with
    solid ``surface-sunk`` fill and a 1 px ``border-subtle`` stroke.
    """
    if rect.width() <= 0 or rect.height() <= 0:
        return
    active_style = current_style() if style is None else style
    r = min(radius, rect.width(), rect.height())
    fill_path = QPainterPath()
    fill_path.moveTo(rect.left(), rect.top())
    fill_path.lineTo(rect.right(), rect.top())
    fill_path.lineTo(rect.right(), rect.bottom() - r)
    if r > 0:
        fill_path.arcTo(
            QRectF(rect.right() - 2.0 * r, rect.bottom() - 2.0 * r, 2.0 * r, 2.0 * r),
            0.0,
            -90.0,
        )
    fill_path.lineTo(rect.left(), rect.bottom())
    fill_path.closeSubpath()

    if active_style is UiStyle.GLASS:
        gradient = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        gradient.setColorAt(0.0, glass_color(scheme, "sidebar-top"))
        gradient.setColorAt(1.0, glass_color(scheme, "sidebar-bottom"))
        fill: QBrush = QBrush(gradient)
        rim_colour = glass_color(scheme, "rim-main")
    else:
        palette = colors(scheme)
        fill = QBrush(QColor(palette["surface-sunk"]))
        rim_colour = QColor(palette["border-subtle"])

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.fillPath(fill_path, fill)

    right = rect.right() - 0.5
    bottom = rect.bottom() - 0.5
    rim_r = max(r - 0.5, 0.0)
    rim_path = QPainterPath()
    rim_path.moveTo(right, rect.top())
    rim_path.lineTo(right, bottom - rim_r)
    if rim_r > 0:
        rim_path.arcTo(
            QRectF(right - 2.0 * rim_r, bottom - 2.0 * rim_r, 2.0 * rim_r, 2.0 * rim_r),
            0.0,
            -90.0,
        )
    rim_path.lineTo(rect.left(), bottom)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(rim_colour, 1.0))
    painter.drawPath(rim_path)
    painter.restore()


def paint_frosted_surface(
    painter: QPainter,
    rect: QRectF,
    radius: float,
    top: QColor,
    bottom: QColor,
    rim: QColor,
    top_highlight: QColor | None = None,
) -> None:
    """Paint a rounded vertical-gradient frosted glass surface with continuous rim and top edge."""
    if rect.width() <= 0 or rect.height() <= 0:
        return
    r = min(radius, rect.width() / 2.0, rect.height() / 2.0)
    fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    fill.setColorAt(0.0, top)
    fill.setColorAt(1.0, bottom)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(fill)
    painter.drawRoundedRect(rect, r, r)

    stroke_rect = rect.adjusted(0.5, 0.5, -0.5, -0.5)
    stroke_r = max(r - 0.5, 0.0)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(rim, 1.0))
    painter.drawRoundedRect(stroke_rect, stroke_r, stroke_r)

    if top_highlight is not None and stroke_rect.width() > 2.0 * stroke_r:
        painter.setPen(QPen(top_highlight, 1.0))
        painter.drawLine(
            QPointF(stroke_rect.left() + stroke_r, stroke_rect.top()),
            QPointF(stroke_rect.right() - stroke_r, stroke_rect.top()),
        )
    painter.restore()


# ---- combo-box dropdown helper -------------------------------------------------------------


class _ComboPopupRelayout(QObject):
    """Re-lays out ``QComboBoxListView`` rows when its popup opens so QSS item heights apply."""

    def __init__(self, view: QAbstractItemView, parent: QObject) -> None:
        super().__init__(parent)
        self.view = view

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Show:
            self.view.doItemsLayout()
        return super().eventFilter(watched, event)


def install_combo_dropdown_style(combo: QComboBox) -> None:
    """Install a ``QStyledItemDelegate`` and translucent rounded popup framing on ``combo``.

    Qt's default ``QComboBoxDelegate`` ignores ``QComboBox QAbstractItemView::item`` border-radius,
    padding, and min-height; installing ``QStyledItemDelegate`` lets QSS draw the M11.23 inset
    rounded selection pill (12 px popup, 4 px padding, 8 px item radius) cleanly.
    """
    combo.setItemDelegate(QStyledItemDelegate(combo))
    view = combo.view()
    if view is None:
        return
    view.setFrameShape(QFrame.Shape.NoFrame)
    popup = view.window()
    if popup is not None and popup is not combo.window():
        popup.setObjectName("GlassComboPopup")
        popup.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        popup.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint, True)
        popup.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # Scope transparency strictly to the container so child QComboBoxListView keeps its QSS.
        popup.setStyleSheet("QFrame#GlassComboPopup { background: transparent; border: none; }")
        watcher = popup.property("_ccComboRelayoutFilter")
        if isinstance(watcher, _ComboPopupRelayout):
            watcher.view = view
        else:
            watcher = _ComboPopupRelayout(view, popup)
            popup.installEventFilter(watcher)
            popup.setProperty("_ccComboRelayoutFilter", watcher)


# ---- glass menu helper ---------------------------------------------------------------------


def apply_glass_menu(menu: QMenu) -> None:
    """Configure an app-owned ``QMenu`` for M11.23 frosted rounded glass rendering.

    Preserves ``Qt.WindowType.Popup`` while removing square platform frame/drop-shadow chrome and
    enabling ``WA_TranslucentBackground`` so 16 px rounded corners clip cleanly without dark
    square corners.
    """
    menu.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
    menu.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint, True)
    menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
