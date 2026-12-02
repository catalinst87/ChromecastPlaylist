"""Settings > About tab widgets: Night Glow hero card and Signal path diagram (M11.28)."""

import functools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import files
from typing import Final, Literal

from PySide6.QtCore import QByteArray, QCoreApplication, QEvent, QPointF, QRectF, QSize, Qt, QUrl
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QRadialGradient,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist import __version__
from chromecastplaylist.core.settings import UiStyle
from chromecastplaylist.ui.icons import current_scheme
from chromecastplaylist.ui.theme import color, current_style, glass_color
from chromecastplaylist.ui.theme.tokens import RADIUS, SPACING, Scheme

GITHUB_URL: Final = "https://github.com/catalinst87/ChromecastPlaylist"
_HERO_STACK_WIDTH: Final = 560  # card width below which artwork stacks above text
_ICON_DIR = files("chromecastplaylist.ui.theme") / "icons"
_APP_ICON_FILE = files("chromecastplaylist.ui.theme") / "app-icon" / "app-256.png"

# Lucide-style 24x24 inline SVGs (stroke 1.75) for diagram-only remote glyphs so the shared
# ui/theme/icons directory (which backs the web icon sprite) stays untouched.
_INLINE_SVGS: Final[dict[str, bytes]] = {
    "phone": (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24"'
        b' fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round"'
        b' stroke-linejoin="round">'
        b'<rect width="14" height="20" x="5" y="2" rx="2" ry="2"/>'
        b'<line x1="12" y1="18" x2="12.01" y2="18"/>'
        b"</svg>"
    ),
    "laptop": (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24"'
        b' fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round"'
        b' stroke-linejoin="round">'
        b'<path d="M4 16V7a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v9"/>'
        b'<line x1="2" y1="19" x2="22" y2="19"/>'
        b'<line x1="4" y1="16" x2="20" y2="16"/>'
        b"</svg>"
    ),
}

NodeKind = Literal["source", "hub", "target", "remote"]
ArrowKind = Literal["cast", "remote"]


def _tr(text: str) -> str:
    return QCoreApplication.translate("settings", text)


@functools.cache
def _app_icon_pixmap() -> QPixmap:
    pixmap = QPixmap()
    pixmap.loadFromData(_APP_ICON_FILE.read_bytes(), "PNG")
    return pixmap


@functools.cache
def _svg_bytes(name: str) -> bytes:
    if name in _INLINE_SVGS:
        return _INLINE_SVGS[name]
    return (_ICON_DIR / f"{name}.svg").read_bytes()


@functools.cache
def _tinted_svg_pixmap(name: str, hex_colour: str, size: int, scale_x2: int) -> QPixmap:
    scale = max(2, scale_x2) / 2.0
    pixel_size = max(1, round(size * scale))
    data = _svg_bytes(name).replace(b"currentColor", hex_colour.encode())
    renderer = QSvgRenderer(QByteArray(data))
    pixmap = QPixmap(pixel_size, pixel_size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0.0, 0.0, float(pixel_size), float(pixel_size)))
    painter.end()
    pixmap.setDevicePixelRatio(scale)
    return pixmap


def _rounded_polyline_path(points: Sequence[QPointF], radius: float) -> QPainterPath:
    """Path through ``points`` with rounded corners of up to ``radius`` logical pixels."""
    path = QPainterPath()
    if not points:
        return path
    path.moveTo(points[0])
    if len(points) == 2:
        path.lineTo(points[1])
        return path
    for idx in range(1, len(points) - 1):
        prev_pt, cur_pt, next_pt = points[idx - 1], points[idx], points[idx + 1]
        vx1, vy1 = prev_pt.x() - cur_pt.x(), prev_pt.y() - cur_pt.y()
        vx2, vy2 = next_pt.x() - cur_pt.x(), next_pt.y() - cur_pt.y()
        len1, len2 = math.hypot(vx1, vy1), math.hypot(vx2, vy2)
        if len1 < 1e-3 or len2 < 1e-3:
            path.lineTo(cur_pt)
            continue
        r = min(radius, len1 * 0.45, len2 * 0.45)
        start = QPointF(cur_pt.x() + vx1 / len1 * r, cur_pt.y() + vy1 / len1 * r)
        end = QPointF(cur_pt.x() + vx2 / len2 * r, cur_pt.y() + vy2 / len2 * r)
        path.lineTo(start)
        path.quadTo(cur_pt, end)
    path.lineTo(points[-1])
    return path


def _draw_arrowhead(
    painter: QPainter, tip: QPointF, prev: QPointF, colour: QColor, width: float
) -> None:
    """Open V-chevron arrowhead at ``tip`` pointing along ``prev -> tip``."""
    dx, dy = tip.x() - prev.x(), tip.y() - prev.y()
    length = math.hypot(dx, dy)
    if length < 1e-3:
        return
    ux, uy = dx / length, dy / length
    arm = 6.5
    spread = 0.56  # ~32 degrees half-angle
    cos_a, sin_a = math.cos(spread), math.sin(spread)
    left = QPointF(
        tip.x() - arm * (ux * cos_a - uy * sin_a),
        tip.y() - arm * (ux * sin_a + uy * cos_a),
    )
    right = QPointF(
        tip.x() - arm * (ux * cos_a + uy * sin_a),
        tip.y() - arm * (-ux * sin_a + uy * cos_a),
    )
    pen = QPen(
        colour, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin
    )
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPolyline([left, tip, right])


def _paint_dot_grid(painter: QPainter, rect: QRectF, dot_colour: QColor, step: int = 16) -> None:
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(dot_colour)
    start_x = rect.left() + step * 0.75
    start_y = rect.top() + step * 0.75
    y = start_y
    while y < rect.bottom() - 4:
        x = start_x
        while x < rect.right() - 4:
            painter.drawEllipse(QPointF(x, y), 0.9, 0.9)
            x += step
        y += step


class AboutHeroArtwork(QWidget):
    """Night Glow hero illustration: packaged app icon over dark blue dot-grid and cast arcs."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AboutHeroArtwork")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoFillBackground(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:
        return QSize(160, 136)

    def sizeHint(self) -> QSize:
        return QSize(288, 148)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.update()
        super().changeEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if rect.width() <= 2 or rect.height() <= 2:
            return
        scheme = current_scheme()
        radius = float(RADIUS["md"])
        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.save()
        painter.setClipPath(clip)

        # Deep Night Glow dark blue-to-indigo field (retained across both Light and Dark themes).
        bg = QLinearGradient(rect.topLeft(), rect.bottomRight())
        bg.setColorAt(0.0, QColor("#0a1929"))
        bg.setColorAt(0.55, QColor("#10223b"))
        bg.setColorAt(1.0, QColor("#241e4a"))
        painter.fillRect(rect, bg)

        # Soft teal glow near centre-left and violet glow toward bottom-right.
        teal_glow = QRadialGradient(
            QPointF(rect.left() + rect.width() * 0.40, rect.top() + rect.height() * 0.48),
            max(rect.width(), rect.height()) * 0.52,
        )
        teal_glow.setColorAt(0.0, QColor(45, 250, 234, 54))
        teal_glow.setColorAt(1.0, QColor(45, 250, 234, 0))
        painter.fillRect(rect, QBrush(teal_glow))

        violet_glow = QRadialGradient(
            QPointF(rect.left() + rect.width() * 0.85, rect.top() + rect.height() * 0.88),
            max(rect.width(), rect.height()) * 0.58,
        )
        violet_glow.setColorAt(0.0, QColor(140, 82, 255, 76))
        violet_glow.setColorAt(1.0, QColor(140, 82, 255, 0))
        painter.fillRect(rect, QBrush(violet_glow))

        # Faint dot grid.
        _paint_dot_grid(painter, rect, QColor(200, 224, 248, 28), step=15)

        # Oversized teal, blue, and violet cast arcs cropping cleanly into the right and top edges.
        arc_origin = QPointF(rect.left() + rect.width() * 0.36, rect.top() + rect.height() * 0.88)
        base_r = max(rect.width() * 0.34, rect.height() * 0.68)
        arcs = (
            (base_r * 0.96, QColor(45, 250, 234, 88), 1.6),
            (base_r * 1.32, QColor(96, 165, 250, 74), 1.5),
            (base_r * 1.68, QColor(167, 139, 250, 82), 1.5),
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for arc_r, arc_colour, stroke in arcs:
            painter.setPen(QPen(arc_colour, stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            arc_box = QRectF(
                arc_origin.x() - arc_r,
                arc_origin.y() - arc_r,
                arc_r * 2.0,
                arc_r * 2.0,
            )
            painter.drawEllipse(arc_box)

        # Subtle static accent dots echoing the Night Glow artwork.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(45, 250, 234, 195))
        painter.drawEllipse(
            QPointF(rect.left() + rect.width() * 0.13, rect.top() + rect.height() * 0.68), 3.0, 3.0
        )
        painter.setBrush(QColor(186, 160, 255, 190))
        painter.drawEllipse(
            QPointF(rect.left() + rect.width() * 0.86, rect.top() + rect.height() * 0.62), 2.2, 2.2
        )
        painter.setBrush(QColor(220, 238, 255, 175))
        painter.drawEllipse(
            QPointF(rect.left() + rect.width() * 0.88, rect.top() + rect.height() * 0.27), 1.8, 1.8
        )

        # Centered packaged Night Glow app icon with a soft dark lift shadow.
        icon_size = max(64.0, min(96.0, min(rect.width() * 0.34, rect.height() * 0.62)))
        icon_rect = QRectF(
            rect.center().x() - icon_size / 2.0,
            rect.center().y() - icon_size / 2.0,
            icon_size,
            icon_size,
        )
        for spread, alpha in ((8.0, 42), (4.0, 68)):
            shadow_rect = icon_rect.adjusted(-spread, spread * 0.5, spread, spread * 1.1)
            painter.setBrush(QColor(2, 8, 18, alpha))
            painter.drawRoundedRect(shadow_rect, icon_size * 0.24, icon_size * 0.24)
        pixmap = _app_icon_pixmap()
        if not pixmap.isNull():
            painter.drawPixmap(icon_rect.toRect(), pixmap)

        painter.restore()

        # Thin border framing the inset artwork.
        border_colour = QColor(158, 186, 217, 72) if scheme == "dark" else QColor(11, 26, 38, 48)
        painter.setPen(QPen(border_colour, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(clip)
        painter.end()


class AboutHeroCard(QFrame):
    """Hero Settings card: Night Glow artwork on the left, native app copy and GitHub link right."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AboutHeroCard")
        self.setProperty("aboutCard", "true")
        self.setAutoFillBackground(False)

        self._stacked = False
        self.artwork = AboutHeroArtwork(self)
        self.artwork.setFixedHeight(148)

        self.copy_box = QWidget(self)
        self.copy_box.setAutoFillBackground(False)
        self.copy_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        copy_layout = QVBoxLayout(self.copy_box)
        copy_layout.setContentsMargins(0, 0, 0, 0)
        copy_layout.setSpacing(SPACING["s1"])

        self.title_label = QLabel(_tr("ChromecastPlaylist"), self.copy_box)
        self.title_label.setProperty("role", "about-title")
        self.title_label.setWordWrap(True)

        self.description_label = QLabel(
            _tr("Cast local videos to a Chromecast with playlists, subtitles, and resume."),
            self.copy_box,
        )
        self.description_label.setProperty("role", "about-desc")
        self.description_label.setWordWrap(True)

        self.meta_label = QLabel(
            _tr("Version {version} · MIT licence").format(version=__version__),
            self.copy_box,
        )
        self.meta_label.setProperty("role", "about-meta")
        self.meta_label.setWordWrap(True)

        self.github_button = QPushButton(_tr("View on GitHub ↗"), self.copy_box)
        self.github_button.setObjectName("AboutGithubLink")
        self.github_button.setAutoDefault(True)  # Return/Enter activate when focused
        self.github_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.github_button.setToolTip(GITHUB_URL)
        self.github_button.setAccessibleDescription(
            _tr("Open {url} in your browser").format(url=GITHUB_URL)
        )
        self.github_button.clicked.connect(self._open_github)

        copy_layout.addWidget(self.title_label)
        copy_layout.addWidget(self.description_label)
        copy_layout.addSpacing(SPACING["s1"])
        copy_layout.addWidget(self.meta_label)
        copy_layout.addSpacing(SPACING["s2"])
        copy_layout.addWidget(self.github_button, 0, Qt.AlignmentFlag.AlignLeft)

        self._layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._layout.setContentsMargins(SPACING["s4"], SPACING["s3"], SPACING["s4"], SPACING["s3"])
        self._layout.setSpacing(SPACING["s6"])
        self._layout.addWidget(self.artwork, 2, Qt.AlignmentFlag.AlignVCenter)
        self._layout.addWidget(self.copy_box, 3, Qt.AlignmentFlag.AlignVCenter)
        self._apply_orientation(stacked=False)

    @property
    def is_stacked(self) -> bool:
        return self._stacked

    def _open_github(self) -> None:
        QDesktopServices.openUrl(QUrl(GITHUB_URL))

    def _apply_orientation(self, *, stacked: bool) -> None:
        self._stacked = stacked
        if stacked:
            self._layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._layout.setSpacing(SPACING["s3"])
            self._layout.setStretch(0, 0)
            self._layout.setStretch(1, 0)
            self._layout.setAlignment(self.artwork, Qt.AlignmentFlag(0))
            self._layout.setAlignment(self.copy_box, Qt.AlignmentFlag(0))
            self.artwork.setMaximumWidth(16777215)
            self.artwork.setFixedHeight(136)
        else:
            self._layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._layout.setSpacing(SPACING["s6"])
            self._layout.setStretch(0, 2)
            self._layout.setStretch(1, 3)
            self._layout.setAlignment(self.artwork, Qt.AlignmentFlag.AlignVCenter)
            self._layout.setAlignment(self.copy_box, Qt.AlignmentFlag.AlignVCenter)
            self.artwork.setMaximumWidth(330)
            self.artwork.setFixedHeight(148)
        self.updateGeometry()

    def _update_for_width(self, width: int) -> None:
        if width <= 0:
            return
        want_stacked = width < _HERO_STACK_WIDTH
        if want_stacked != self._stacked:
            self._apply_orientation(stacked=want_stacked)

    def resizeEvent(self, event: QResizeEvent) -> None:
        self._update_for_width(event.size().width())
        super().resizeEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        self._update_for_width(self.width())
        super().showEvent(event)


@dataclass(frozen=True, slots=True)
class DiagramNode:
    key: str
    label: str
    icon_name: str
    kind: NodeKind
    rect: QRectF


@dataclass(frozen=True, slots=True)
class DiagramArrow:
    source: str
    target: str
    kind: ArrowKind
    points: tuple[QPointF, ...]


@dataclass(frozen=True, slots=True)
class DiagramLayout:
    mode: Literal["horizontal", "vertical"]
    height: int
    nodes: dict[str, DiagramNode]
    arrows: tuple[DiagramArrow, ...]


class SignalPathDiagram(QWidget):
    """Static custom-painted signal path diagram inside an inset dot-grid panel.

    Casting path uses solid teal arrows (Local videos -> Computer -> TV with Chromecast).
    Remote controls use dotted violet arrows ending at Computer (Phone remote, Browser remote).
    Reflows into a clean crossing-free vertical layout when width is narrow.
    """

    _ICON_SIZE: Final = 16
    _ICON_GAP: Final = 8
    _PILL_PAD_X: Final = 14
    _PILL_RADIUS: Final = 10.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SignalPathDiagram")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoFillBackground(False)
        self.setAccessibleName(_tr("Signal path"))
        self.setAccessibleDescription(
            _tr(
                "Local videos cast from this computer to a TV with Chromecast. "
                "Phone remote and browser remote control playback through this computer."
            )
        )
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self._last_height = 0

    def _node_font(self) -> QFont:
        font = QFont(self.font())
        font.setPixelSize(13)
        font.setWeight(QFont.Weight.Medium)
        return font

    def _node_specs(self) -> tuple[tuple[str, str, str, NodeKind], ...]:
        return (
            ("local", _tr("Local videos"), "file-plus", "source"),
            ("computer", _tr("Computer"), "brand", "hub"),
            ("tv", _tr("TV with Chromecast"), "monitor", "target"),
            ("phone", _tr("Phone remote"), "phone", "remote"),
            ("browser", _tr("Browser remote"), "laptop", "remote"),
        )

    def compute_layout(self, width: int) -> DiagramLayout:
        """Compute node rectangles and arrow polylines for logical panel ``width``."""
        w = max(width, 220)
        fm = QFontMetrics(self._node_font())
        pill_h = float(max(34, fm.height() + 16))

        specs = self._node_specs()
        natural_widths: dict[str, float] = {}
        for key, label, _icon, kind in specs:
            text_w = max(fm.horizontalAdvance(label), fm.boundingRect(label).width()) + 6
            min_w = 136.0 if kind == "hub" else 120.0
            natural_widths[key] = max(
                min_w, float(self._PILL_PAD_X * 2 + self._ICON_SIZE + self._ICON_GAP + text_w)
            )

        pad_x = 16.0
        min_arrow = 34.0
        top_sum = natural_widths["local"] + natural_widths["computer"] + natural_widths["tv"]
        min_horiz = pad_x * 2 + top_sum + min_arrow * 2
        bot_min = pad_x * 2 + natural_widths["phone"] + 28.0 + natural_widths["browser"]

        if w >= max(min_horiz, bot_min):
            return self._layout_horizontal(float(w), pill_h, specs, natural_widths, pad_x)
        return self._layout_vertical(float(w), pill_h, specs, natural_widths)

    def _layout_horizontal(
        self,
        w: float,
        pill_h: float,
        specs: tuple[tuple[str, str, str, NodeKind], ...],
        widths: dict[str, float],
        pad_x: float,
    ) -> DiagramLayout:
        top_sum = widths["local"] + widths["computer"] + widths["tv"]
        arrow_len = min(76.0, max(34.0, (w - 2.0 * pad_x - top_sum) / 2.0))
        group_w = top_sum + 2.0 * arrow_len
        start_x = (w - group_w) / 2.0
        top_y = 16.0
        row_gap = 30.0
        bot_y = top_y + pill_h + row_gap

        local_rect = QRectF(start_x, top_y, widths["local"], pill_h)
        comp_rect = QRectF(local_rect.right() + arrow_len, top_y, widths["computer"], pill_h)
        tv_rect = QRectF(comp_rect.right() + arrow_len, top_y, widths["tv"], pill_h)

        # Align Phone remote beneath Local/Computer gap and Browser remote beneath Computer/TV gap.
        phone_cx = (local_rect.center().x() + comp_rect.center().x()) / 2.0 + 10.0
        phone_x = max(
            pad_x,
            min(phone_cx - widths["phone"] / 2.0, comp_rect.center().x() - 16.0 - widths["phone"]),
        )
        phone_rect = QRectF(phone_x, bot_y, widths["phone"], pill_h)

        browser_cx = (comp_rect.center().x() + tv_rect.center().x()) / 2.0 - 10.0
        browser_x = min(
            w - pad_x - widths["browser"],
            max(browser_cx - widths["browser"] / 2.0, comp_rect.center().x() + 16.0),
        )
        browser_rect = QRectF(browser_x, bot_y, widths["browser"], pill_h)

        rects = {
            "local": local_rect,
            "computer": comp_rect,
            "tv": tv_rect,
            "phone": phone_rect,
            "browser": browser_rect,
        }
        nodes = {
            key: DiagramNode(key, label, icon_name, kind, rects[key])
            for key, label, icon_name, kind in specs
        }

        mid_y = top_y + pill_h / 2.0
        elbow_y = top_y + pill_h + row_gap * 0.52
        comp_inset = min(22.0, comp_rect.width() * 0.22)
        left_target_x = comp_rect.center().x() - comp_inset
        right_target_x = comp_rect.center().x() + comp_inset

        arrows = (
            DiagramArrow(
                "local",
                "computer",
                "cast",
                (QPointF(local_rect.right() + 4.0, mid_y), QPointF(comp_rect.left() - 4.0, mid_y)),
            ),
            DiagramArrow(
                "computer",
                "tv",
                "cast",
                (QPointF(comp_rect.right() + 4.0, mid_y), QPointF(tv_rect.left() - 4.0, mid_y)),
            ),
            DiagramArrow(
                "phone",
                "computer",
                "remote",
                (
                    QPointF(phone_rect.center().x(), phone_rect.top() - 3.0),
                    QPointF(phone_rect.center().x(), elbow_y),
                    QPointF(left_target_x, elbow_y),
                    QPointF(left_target_x, comp_rect.bottom() + 4.0),
                ),
            ),
            DiagramArrow(
                "browser",
                "computer",
                "remote",
                (
                    QPointF(browser_rect.center().x(), browser_rect.top() - 3.0),
                    QPointF(browser_rect.center().x(), elbow_y),
                    QPointF(right_target_x, elbow_y),
                    QPointF(right_target_x, comp_rect.bottom() + 4.0),
                ),
            ),
        )
        return DiagramLayout("horizontal", round(bot_y + pill_h + 16.0), nodes, arrows)

    def _layout_vertical(
        self,
        w: float,
        pill_h: float,
        specs: tuple[tuple[str, str, str, NodeKind], ...],
        widths: dict[str, float],
    ) -> DiagramLayout:
        gutter = 24.0
        max_spine_w = max(120.0, w - 2.0 * (gutter + 12.0))
        cx = w / 2.0
        step_gap = 26.0
        top_y = 18.0

        def centered(key: str, y: float) -> QRectF:
            pw = min(widths[key], max_spine_w)
            return QRectF(cx - pw / 2.0, y, pw, pill_h)

        local_rect = centered("local", top_y)
        comp_rect = centered("computer", local_rect.bottom() + step_gap)
        tv_rect = centered("tv", comp_rect.bottom() + step_gap)

        remote_top = tv_rect.bottom() + 24.0
        side_by_side_w = widths["phone"] + 14.0 + widths["browser"]
        if side_by_side_w <= w - 2.0 * 34.0:
            left_x = cx - side_by_side_w / 2.0
            phone_rect = QRectF(left_x, remote_top, widths["phone"], pill_h)
            browser_rect = QRectF(phone_rect.right() + 14.0, remote_top, widths["browser"], pill_h)
            bottom_edge = browser_rect.bottom()
        else:
            phone_rect = centered("phone", remote_top)
            browser_rect = centered("browser", phone_rect.bottom() + 12.0)
            bottom_edge = browser_rect.bottom()

        rects = {
            "local": local_rect,
            "computer": comp_rect,
            "tv": tv_rect,
            "phone": phone_rect,
            "browser": browser_rect,
        }
        nodes = {
            key: DiagramNode(key, label, icon_name, kind, rects[key])
            for key, label, icon_name, kind in specs
        }

        left_lane = max(
            14.0,
            min(phone_rect.left() - 16.0, tv_rect.left() - 16.0, comp_rect.left() - 18.0),
        )
        right_lane = min(
            w - 14.0,
            max(
                browser_rect.right() + 16.0,
                phone_rect.right() + 16.0,
                tv_rect.right() + 16.0,
                comp_rect.right() + 18.0,
            ),
        )

        arrows = (
            DiagramArrow(
                "local",
                "computer",
                "cast",
                (QPointF(cx, local_rect.bottom() + 4.0), QPointF(cx, comp_rect.top() - 4.0)),
            ),
            DiagramArrow(
                "computer",
                "tv",
                "cast",
                (QPointF(cx, comp_rect.bottom() + 4.0), QPointF(cx, tv_rect.top() - 4.0)),
            ),
            DiagramArrow(
                "phone",
                "computer",
                "remote",
                (
                    QPointF(phone_rect.left() - 3.0, phone_rect.center().y()),
                    QPointF(left_lane, phone_rect.center().y()),
                    QPointF(left_lane, comp_rect.center().y()),
                    QPointF(comp_rect.left() - 4.0, comp_rect.center().y()),
                ),
            ),
            DiagramArrow(
                "browser",
                "computer",
                "remote",
                (
                    QPointF(browser_rect.right() + 3.0, browser_rect.center().y()),
                    QPointF(right_lane, browser_rect.center().y()),
                    QPointF(right_lane, comp_rect.center().y()),
                    QPointF(comp_rect.right() + 4.0, comp_rect.center().y()),
                ),
            ),
        )
        return DiagramLayout("vertical", round(bottom_edge + 18.0), nodes, arrows)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self.compute_layout(width).height

    def minimumSizeHint(self) -> QSize:
        return QSize(220, 130)

    def sizeHint(self) -> QSize:
        target_w = self.width() if self.width() > 0 else 640
        return QSize(target_w, self.heightForWidth(target_w))

    def resizeEvent(self, event: QResizeEvent) -> None:
        h = self.heightForWidth(event.size().width())
        if h != self._last_height:
            self._last_height = h
            self.updateGeometry()
        super().resizeEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        kind = event.type()
        if kind in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.update()
        elif kind is QEvent.Type.FontChange:
            self._last_height = 0
            self.updateGeometry()
            self.update()
        super().changeEvent(event)

    def _palette_tokens(self, scheme: Scheme, style: UiStyle) -> dict[str, QColor]:
        dark = scheme == "dark"
        if style is UiStyle.GLASS:
            panel_bg = QColor(11, 23, 36, 175) if dark else QColor(230, 238, 246, 178)
            panel_border = (
                glass_color("dark", "rim-main")
                if dark
                else glass_color("light", "settings-group-rim")
            )
        else:
            panel_bg = color(scheme, "surface-sunk")
            panel_border = color(scheme, "border-subtle")
        return {
            "panel_bg": panel_bg,
            "panel_border": panel_border,
            "dots": color(scheme, "text-muted", 0.17 if dark else 0.24),
            "node_bg": color(scheme, "surface"),
            "node_border": QColor("#3e5870") if dark else color(scheme, "border-strong"),
            "node_icon": color(scheme, "text"),
            "hub_bg": color(scheme, "accent-tint"),
            "hub_border": color(scheme, "accent-border"),
            "hub_icon": color(scheme, "accent-text"),
            "remote_bg": QColor("#1f1f3d") if dark else QColor("#f2edfd"),
            "remote_border": QColor("#7865b0") if dark else QColor("#7e5fd1"),
            "remote_icon": QColor("#c4b5fd") if dark else QColor("#5b36b8"),
            "text": color(scheme, "text"),
            "cast_arrow": QColor("#2dfaea") if dark else QColor("#007a74"),
            "remote_arrow": QColor("#a78bfa") if dark else QColor("#6941c6"),
        }

    def paintEvent(self, _event: QPaintEvent) -> None:
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if rect.width() <= 2 or rect.height() <= 2:
            return
        scheme = current_scheme()
        style = current_style()
        pal = self._palette_tokens(scheme, style)
        layout = self.compute_layout(self.width())
        panel_radius = float(RADIUS["md"])

        panel_path = QPainterPath()
        panel_path.addRoundedRect(rect, panel_radius, panel_radius)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        # Inset dot-grid panel.
        painter.save()
        painter.setClipPath(panel_path)
        painter.fillPath(panel_path, pal["panel_bg"])
        _paint_dot_grid(painter, rect, pal["dots"], step=16)

        # Arrows (solid teal for casting; dotted violet for remote control).
        for arrow in layout.arrows:
            path = _rounded_polyline_path(arrow.points, radius=8.0)
            if arrow.kind == "cast":
                arrow_colour = pal["cast_arrow"]
                stroke = 2.0
                pen = QPen(
                    arrow_colour,
                    stroke,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            else:
                arrow_colour = pal["remote_arrow"]
                stroke = 1.8
                pen = QPen(
                    arrow_colour,
                    stroke,
                    Qt.PenStyle.CustomDashLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
                pen.setDashPattern([2.2, 3.2])
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
            _draw_arrowhead(painter, arrow.points[-1], arrow.points[-2], arrow_colour, stroke)

        # Rounded nodes with outline icons and readable labels.
        node_font = self._node_font()
        painter.setFont(node_font)
        fm = QFontMetrics(node_font)
        scale_x2 = max(2, round(self.devicePixelRatioF() * 2))

        for node in layout.nodes.values():
            if node.kind == "hub":
                fill, border, icon_colour = pal["hub_bg"], pal["hub_border"], pal["hub_icon"]
            elif node.kind == "remote":
                fill, border, icon_colour = (
                    pal["remote_bg"],
                    pal["remote_border"],
                    pal["remote_icon"],
                )
            else:
                fill, border, icon_colour = pal["node_bg"], pal["node_border"], pal["node_icon"]

            pill = QPainterPath()
            pill.addRoundedRect(node.rect, self._PILL_RADIUS, self._PILL_RADIUS)
            painter.fillPath(pill, fill)
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(pill)

            icon_x = node.rect.left() + self._PILL_PAD_X
            icon_y = node.rect.center().y() - self._ICON_SIZE / 2.0
            glyph = _tinted_svg_pixmap(
                node.icon_name, icon_colour.name(), self._ICON_SIZE, scale_x2
            )
            painter.drawPixmap(QPointF(icon_x, icon_y), glyph)

            text_left = icon_x + self._ICON_SIZE + self._ICON_GAP
            avail_w = max(0.0, node.rect.right() - self._PILL_PAD_X - text_left)
            text_rect = QRectF(text_left, node.rect.top(), avail_w + 4.0, node.rect.height())
            elided = fm.elidedText(node.label, Qt.TextElideMode.ElideRight, math.ceil(avail_w))
            painter.setPen(pal["text"])
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                elided,
            )

        painter.restore()
        painter.setPen(QPen(pal["panel_border"], 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(panel_path)
        painter.end()


class AboutSignalCard(QFrame):
    """Second card on the About tab: compact heading above the inset Signal path diagram."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AboutSignalCard")
        self.setProperty("aboutCard", "true")
        self.setAutoFillBackground(False)

        column = QVBoxLayout(self)
        column.setContentsMargins(SPACING["s4"], SPACING["s3"], SPACING["s4"], SPACING["s3"])
        column.setSpacing(SPACING["s2"])

        self.heading = QLabel(_tr("Signal path"), self)
        self.heading.setProperty("role", "about-heading")
        self.diagram = SignalPathDiagram(self)

        column.addWidget(self.heading)
        column.addWidget(self.diagram)
