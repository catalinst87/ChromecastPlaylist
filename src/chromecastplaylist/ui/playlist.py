"""Playlist view (desktop spec 5.3-5.6, 6, 8; M6.5): the playlist switcher (M11.27), title-row
actions, the row list
(model + delegate), drag and drop, multi-select, and the file dialogs of the Add and File menus.

The widgets render the ``Snapshot`` and emit intents (a ``Command`` or a ``notices.Target``)
through :attr:`PlaylistView.commandRequested`; the main window dispatches them. Nothing here
changes the rows itself: a drop or a menu action sends a command, and the rows change when the
core's ``playlistsChanged`` arrives.

Row data comes from ``QueueEntry`` (M6.9): duration, resume position, watched, missing, the
remembered audio/subtitle languages and the last mode. The current item's mode comes from the
live plan when there is one.
"""

import contextlib
import json
import os
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QCoreApplication,
    QEvent,
    QMimeData,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSettings,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFocusEvent,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QHideEvent,
    QKeyEvent,
    QKeySequence,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QStylePainter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.commands import (
    AddItems,
    Command,
    CreatePlaylist,
    DedupePlaylist,
    DeletePlaylist,
    ExportM3U,
    ImportFolder,
    ImportM3U,
    MoveItems,
    Pause,
    Play,
    PlayItem,
    RemoveItems,
    RemoveWatched,
    RenamePlaylist,
    SetRepeat,
    SetShuffle,
    SortPlaylist,
)
from chromecastplaylist.core.errors import InvalidDataError, user_text
from chromecastplaylist.core.events import (
    PlaybackSource,
    PlayerState,
    PlaylistInfo,
    Progress,
    QueueEntry,
    Snapshot,
)
from chromecastplaylist.core.models import PlayMode
from chromecastplaylist.core.playlist_files import MEDIA_EXTENSIONS
from chromecastplaylist.core.playlists import RepeatMode, SortKey
from chromecastplaylist.core.settings import UiStyle
from chromecastplaylist.ui import derived
from chromecastplaylist.ui.continue_card import ON_STATES, ContinueCard, candidate
from chromecastplaylist.ui.derived import DeviceStatus
from chromecastplaylist.ui.icons import StyledMenu, current_scheme, icon, set_action_icon, set_icon
from chromecastplaylist.ui.notices import Target
from chromecastplaylist.ui.player import BADGE_ICONS, BADGES, format_time
from chromecastplaylist.ui.theme import color, glass
from chromecastplaylist.ui.theme.glass import (
    apply_glass_menu,
    current_style,
    glass_color,
    install_contact_shadow,
)
from chromecastplaylist.ui.theme.tokens import (
    ALPHA,
    CONTROL,
    ICON,
    MENU_ITEM_PAD_LEFT,
    MENU_ITEM_PAD_RIGHT,
    MENU_PAD,
    RADIUS,
    SPACING,
    TYPE,
    Scheme,
)

ITEMS_MIME = "application/x-chromecastplaylist-items"
DRAG_THRESHOLD = 6  # px before a press on a row starts a reorder drag (spec 8)
SPIN_MS = 33  # loader spinner: one step per frame at about 30 fps
SPIN_STEP = 12  # degrees per step: one turn per second
ENTRY_ROLE = Qt.ItemDataRole.UserRole + 1
MOVE_LIMIT = 64  # more single-row moves than this in one update: one layout change instead
PLAYLIST_SUFFIXES = frozenset({".m3u", ".m3u8"})
ROW_GAP = SPACING["s1"]
REDUCE_EFFECTS = "ccReduceEffects"  # QApplication property: the "Reduce effects" setting
SELECTED_KEY = "playlist/selected"
_PLAYING = frozenset({PlayerState.PLAYING, PlayerState.BUFFERING})
_TICKING = _PLAYING | {PlayerState.PAUSED}
_LIST_CODES = ("playlist_", "folder_", "import_")  # errors that end a pending create/import
_NEXT_REPEAT = {
    RepeatMode.OFF: RepeatMode.ALL,
    RepeatMode.ALL: RepeatMode.ONE,
    RepeatMode.ONE: RepeatMode.OFF,
}
_SORTS = (
    (SortKey.TITLE, "By title", "arrow-down-a-z"),
    (SortKey.PATH, "By file path", "folder"),
    (SortKey.DURATION, "By duration", "timer"),
)


def _tr(text: str) -> str:
    return QCoreApplication.translate("playlist", text)


# ---- pure helpers --------------------------------------------------------------------------


def total_text(entries: Sequence[QueueEntry]) -> str:
    """Sum of the known durations: ``4h 26m``, under an hour ``26m 10s``; ``+`` when some are
    unknown; empty when none is known (spec 5.6)."""
    known = [e.duration for e in entries if e.duration is not None]
    if not known:
        return ""
    hours, rest = divmod(int(sum(known)), 3600)
    minutes, seconds = divmod(rest, 60)
    text = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {seconds:02d}s"
    return text + ("+" if len(known) < len(entries) else "")


META_SEP = " \u00b7 "  # " · " between meta parts (spec 5.6, M11.27)


def meta_text(entries: Sequence[QueueEntry]) -> str:
    """``12 items · 4h 26m``; ``1 item · 26m 10s``; ``0 items``."""
    n = len(entries)
    count = _tr("1 item") if n == 1 else _tr("{n} items").format(n=n)
    total = total_text(entries)
    return f"{count}{META_SEP}{total}" if total else count


def drop_commands(
    paths: Sequence[Path], playlist_id: str | None, before: str | None
) -> list[Command]:
    """Commands for paths dropped from a file manager (spec 5.5): files are added before
    ``before`` in one ``AddItems``; a folder is imported (appended), so is an M3U file."""
    files: list[Path] = []
    imports: list[Command] = []
    for path in paths:
        if os.path.isdir(path):  # noqa: PTH112  # False on any OSError; Path.is_dir raises on EACCES
            imports.append(ImportFolder(path, playlist_id))
        elif path.suffix.lower() in PLAYLIST_SUFFIXES:
            imports.append(ImportM3U(path, playlist_id))
        else:
            files.append(path)
    head: list[Command] = [AddItems(tuple(files), playlist_id, before)] if files else []
    return head + imports


def move_command(
    order: Sequence[str], selected: Collection[str], up: bool, playlist_id: str | None
) -> MoveItems | None:
    """Move up: before the entry above the first selected; down: before the entry two below the
    last selected (None at the end). None when the move is not possible (spec 5.5)."""
    rows = [i for i, item_id in enumerate(order) if item_id in selected]
    if not rows:
        return None
    ids = tuple(order[i] for i in rows)
    if up:
        if rows[0] == 0:
            return None
        return MoveItems(ids, order[rows[0] - 1], playlist_id)
    if rows[-1] >= len(order) - 1:
        return None
    after = rows[-1] + 2
    return MoveItems(ids, order[after] if after < len(order) else None, playlist_id)


def play_next_command(
    s: Snapshot, playlist_id: str | None, selected: Sequence[str]
) -> MoveItems | None:
    """``MoveItems`` of the selection to right after the current item, for the active playlist
    with shuffle off; None otherwise (spec 5.5, 13 N3)."""
    info = playlist_info(s, playlist_id)
    if info is None or info.shuffle or playlist_id != s.playlists.active_id:
        return None
    current = s.queue.current_item_id
    ids = tuple(i for i in selected if i != current)
    if not ids:
        return None
    order = [e.item_id for e in info.entries]
    start = order.index(current) + 1 if current in order else 0
    before = next((i for i in order[start:] if i not in ids), None)
    return MoveItems(ids, before, playlist_id)


def drop_before(order: Sequence[str], row: int, moved: Collection[str] = ()) -> str | None:
    """The item a drop at ``row`` goes before: the first item from ``row`` on that is not moved
    (None: the end)."""
    return next((i for i in order[max(row, 0) :] if i not in moved), None)


def drop_move_command(
    order: Sequence[str], ids: Sequence[str], row: int, playlist_id: str | None
) -> MoveItems | None:
    """``MoveItems`` for rows dragged to ``row``; None when the block is dropped where it is."""
    before = drop_before(order, row, ids)
    rest = [i for i in order if i not in ids]
    at = rest.index(before) if before is not None else len(rest)
    if rest[:at] + list(ids) + rest[at:] == list(order):
        return None
    return MoveItems(tuple(ids), before, playlist_id)


class Density(StrEnum):
    """Row height choice (spec 5.13, 7.2): UI-only, kept in ``QSettings``."""

    COMPACT = "compact"
    STANDARD = "standard"
    COMFORTABLE = "comfortable"


ROW_HEIGHT = {
    Density.COMPACT: CONTROL["row-compact"],
    Density.STANDARD: CONTROL["row"],
    Density.COMFORTABLE: CONTROL["row-comfortable"],
}


def reduce_effects() -> bool:
    """The "Reduce effects" setting (spec 5.13): no glow, no animation."""
    app = QApplication.instance()
    return (app is not None and bool(app.property(REDUCE_EFFECTS))) or glass.reduce_effects()


def set_reduce_effects(on: bool) -> None:
    app = QApplication.instance()
    if app is not None:
        app.setProperty(REDUCE_EFFECTS, on)
    glass.set_reduce_effects(on)


def motion_allowed() -> bool:
    """False when the platform reduces animations or Reduce effects is on (spec 7.2); spinners
    then stay still."""
    return QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateCombo) and not reduce_effects()


def playlist_info(s: Snapshot, playlist_id: str | None) -> PlaylistInfo | None:
    return next((p for p in s.playlists.playlists if p.playlist_id == playlist_id), None)


def kept_positions(values: Sequence[int]) -> set[int]:
    """Indices of one longest increasing subsequence of ``values`` (the rows a reorder keeps in
    place; every other row is moved)."""
    tails: list[int] = []  # index into values of the smallest tail per length
    parent = [-1] * len(values)
    for i, value in enumerate(values):
        lo, hi = 0, len(tails)
        while lo < hi:
            mid = (lo + hi) // 2
            if values[tails[mid]] < value:
                lo = mid + 1
            else:
                hi = mid
        parent[i] = tails[lo - 1] if lo else -1
        if lo == len(tails):
            tails.append(i)
        else:
            tails[lo] = i
    kept: set[int] = set()
    at = tails[-1] if tails else -1
    while at != -1:
        kept.add(at)
        at = parent[at]
    return kept


def row_description(
    entry: QueueEntry, current: bool, mode: PlayMode | None, error: str | None
) -> str:
    """Accessible text (spec 10): "{title}, {duration}, playing, Transcode, audio FRE,
    subtitles EN, stopped at 4:21 of 12:14, watched" (only the parts that apply)."""
    parts = [entry.title]
    if entry.duration is not None:
        parts.append(format_time(entry.duration))
    if current:
        parts.append(_tr("playing"))
    if mode is not None:
        parts.append(_tr(BADGES[mode][1]))
    if entry.audio_language:
        parts.append(_tr("audio {lang}").format(lang=entry.audio_language.upper()))
    if entry.subtitle_language:
        parts.append(_tr("subtitles {lang}").format(lang=entry.subtitle_language.upper()))
    if entry.resume_position and not entry.watched:  # the same rule as the progress bar
        at = format_time(entry.resume_position)
        parts.append(
            _tr("stopped at {at} of {total}").format(at=at, total=format_time(entry.duration))
            if entry.duration
            else _tr("stopped at {at}").format(at=at)
        )
    if entry.watched:
        parts.append(_tr("watched"))
    if entry.missing:
        parts.append(_tr("file not found"))
    if error is not None:
        parts.append(user_text(error))
    return ", ".join(parts)


# ---- model ---------------------------------------------------------------------------------


class PlaylistModel(QAbstractListModel):
    """The rows of one playlist. :meth:`set_rows` diffs by ``item_id`` and emits row inserts,
    moves and removes (keeps selection and scroll); a different playlist resets the model."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.playlist_id: str | None = None
        self.entries: list[QueueEntry] = []
        self.current_id: str | None = None
        self.state = PlayerState.IDLE
        self.current_mode: PlayMode | None = None
        self.error: tuple[str, str] | None = None  # (item_id, code)
        self.progress = Progress()

    # ---- Qt API ----------------------------------------------------------------------------

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = 0) -> object:
        if not index.isValid() or not 0 <= index.row() < len(self.entries):
            return None
        entry = self.entries[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return entry.title
        if role == ENTRY_ROLE:
            return entry
        if role in (Qt.ItemDataRole.AccessibleTextRole, Qt.ItemDataRole.ToolTipRole):
            current = entry.item_id == self.current_id
            text = row_description(entry, current, self.mode_of(entry), self.error_of(entry))
            return text
        return None

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled  # drops go between rows, never onto one
        return (
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        )

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.CopyAction | Qt.DropAction.MoveAction

    def mimeTypes(self) -> list[str]:
        return [ITEMS_MIME]

    def mimeData(self, indexes: Sequence[QModelIndex]) -> QMimeData:
        rows = sorted({i.row() for i in indexes if i.isValid()})
        payload = {"playlist": self.playlist_id, "items": [self.entries[r].item_id for r in rows]}
        mime = QMimeData()
        mime.setData(ITEMS_MIME, QByteArray(json.dumps(payload).encode()))
        return mime

    # ---- helpers ---------------------------------------------------------------------------

    def ids(self) -> list[str]:
        return [e.item_id for e in self.entries]

    def mode_of(self, entry: QueueEntry) -> PlayMode | None:
        if entry.item_id == self.current_id and self.current_mode is not None:
            return self.current_mode
        return entry.mode

    def error_of(self, entry: QueueEntry) -> str | None:
        if self.error is not None and self.error[0] == entry.item_id:
            return self.error[1]
        return None

    def parse_items(self, mime: QMimeData) -> tuple[str, ...] | None:
        """The item ids of an internal drag, if they all belong to this playlist."""
        try:
            payload = json.loads(bytes(mime.data(ITEMS_MIME).data()).decode())
            items = payload["items"]
            same = payload["playlist"] == self.playlist_id
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            return None
        if not same or not isinstance(items, list) or not items:
            return None
        known = set(self.ids())
        if not all(isinstance(i, str) and i in known for i in items) or len(set(items)) != len(
            items
        ):
            return None
        return tuple(items)

    # ---- updates ---------------------------------------------------------------------------

    def set_play(self, current_id: str | None, state: PlayerState, mode: PlayMode | None) -> None:
        if self.current_id == current_id and self.state is state and self.current_mode is mode:
            return
        self.current_id, self.state, self.current_mode = current_id, state, mode
        if (
            self.error is not None
            and self.error[0] == current_id
            and state in (PlayerState.PLAYING, PlayerState.LOADING)
        ):
            self.error = None  # cleared when the item next plays (spec 5.5)
        self._changed_all()

    def set_progress(self, progress: Progress) -> None:
        """A position tick: repaint only the current row, and only when its bar moves."""
        row = next((r for r, e in enumerate(self.entries) if e.item_id == self.current_id), None)
        before = None if row is None else self.fraction_of(self.entries[row])
        self.progress = progress
        if row is not None and self.fraction_of(self.entries[row]) != before:
            self.dataChanged.emit(self.index(row), self.index(row))

    def fraction_of(self, entry: QueueEntry) -> float:
        """The bar of a row: the current row follows the live position while it plays, is
        paused or buffers (as the web rows, M7.22.4); other rows show their resume point."""
        p = self.progress
        if entry.item_id == self.current_id and self.state in _TICKING and p.duration:
            return min(max(p.position / p.duration, 0.0), 1.0)
        return resume_fraction(entry)

    def set_error(self, item_id: str | None, code: str) -> None:
        self.error = (item_id, code) if item_id is not None else None
        self._changed_all()

    def _changed_all(self) -> None:
        if self.entries:
            self.dataChanged.emit(self.index(0), self.index(len(self.entries) - 1))

    def set_rows(self, playlist_id: str | None, entries: Sequence[QueueEntry]) -> None:
        new = list(entries)
        if playlist_id != self.playlist_id:
            self.beginResetModel()
            self.playlist_id, self.entries = playlist_id, new
            self.endResetModel()
            return
        root = QModelIndex()
        old_by_id = {e.item_id: e for e in self.entries}
        new_ids = {e.item_id for e in new}
        # 1. removals, as contiguous ranges from the bottom
        i = len(self.entries) - 1
        while i >= 0:
            if self.entries[i].item_id in new_ids:
                i -= 1
                continue
            end = i
            while i >= 0 and self.entries[i].item_id not in new_ids:
                i -= 1
            self.beginRemoveRows(root, i + 1, end)
            del self.entries[i + 1 : end + 1]
            self.endRemoveRows()
        # 2. moves of the surviving rows into the new relative order
        target = [e.item_id for e in new if e.item_id in old_by_id]
        self._reorder(target)
        # 3. inserts, as contiguous ranges
        i = 0
        while i < len(new):
            if new[i].item_id in old_by_id:
                i += 1
                continue
            start = i
            while i < len(new) and new[i].item_id not in old_by_id:
                i += 1
            self.beginInsertRows(root, start, i - 1)
            self.entries[start:start] = new[start:i]
            self.endInsertRows()
        # 4. changed row data
        changed = [
            r for r, e in enumerate(new) if e.item_id in old_by_id and old_by_id[e.item_id] != e
        ]
        self.entries = new
        for r in changed:
            self.dataChanged.emit(self.index(r), self.index(r))

    def _reorder(self, target: list[str]) -> None:
        current = self.ids()
        if current == target:
            return
        position = {item_id: i for i, item_id in enumerate(current)}
        kept_rows = kept_positions([position[i] for i in target])
        to_move = [t for k, t in enumerate(target) if k not in kept_rows]
        if len(to_move) > MOVE_LIMIT:  # a sort of a long list: one layout change
            self.layoutAboutToBeChanged.emit()
            by_id = {e.item_id: e for e in self.entries}
            old_indexes = self.persistentIndexList()
            old_ids = [self.entries[ix.row()].item_id for ix in old_indexes]
            self.entries = [by_id[t] for t in target]
            row_of = {t: r for r, t in enumerate(target)}
            self.changePersistentIndexList(old_indexes, [self.index(row_of[t]) for t in old_ids])
            self.layoutChanged.emit()
            return
        root = QModelIndex()
        placed = {target[k] for k in kept_rows}
        for k, item_id in enumerate(target):
            if item_id in placed:
                continue
            ids = self.ids()
            source = ids.index(item_id)
            previous = next((target[p] for p in range(k - 1, -1, -1) if target[p] in placed), None)
            dest = 0 if previous is None else ids.index(previous) + 1
            if dest not in (source, source + 1):
                self.beginMoveRows(root, source, source, root, dest)
                entry = self.entries.pop(source)
                self.entries.insert(dest - 1 if dest > source else dest, entry)
                self.endMoveRows()
            placed.add(item_id)


# ---- delegate ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RowRects:
    body: QRect
    grip: QRect
    play: QRect
    title: QRect  # badges are cut from its right end at paint time
    mark: QRect  # watched tick or error icon
    duration: QRect
    more: QRect


def row_rects(rect: QRect) -> RowRects:
    """The parts of a row (spec 5.5): grip 16, play 28, title, badges, mark, duration 56, ... 28."""
    body = rect.adjusted(0, ROW_GAP // 2, 0, -(ROW_GAP // 2))
    cy = body.center().y()
    pad, gap = SPACING["s3"], SPACING["s2"]
    x = body.left() + pad
    grip = QRect(x, cy - 7, ICON["sm"], ICON["sm"])
    x += ICON["sm"] + pad
    play = QRect(x, cy - 13, 28, 28)
    x += 28 + pad
    right = body.right() - SPACING["s2"]
    more = QRect(right - 27, cy - 13, 28, 28)
    right = more.left() - gap
    duration = QRect(right - 55, body.top(), 56, body.height())
    right = duration.left() - gap
    mark = QRect(right - 15, cy - 7, ICON["sm"], ICON["sm"])
    right = mark.left() - gap
    title = QRect(x, body.top(), max(right - x, 0), body.height())
    return RowRects(body, grip, play, title, mark, duration, more)


def _font(base: QFont, kind: str, tabular: bool = False) -> QFont:
    size, weight = TYPE[kind]
    font = QFont(base)
    font.setPixelSize(size)
    font.setWeight(QFont.Weight(weight))
    if tabular and hasattr(font, "setFeature"):
        with contextlib.suppress(AttributeError, TypeError):  # older Qt: proportional digits
            font.setFeature(QFont.Tag("tnum"), 1)
    return font


def paint_play_chip(
    painter: QPainter,
    box: QRectF,
    scheme: Scheme,
    *,
    current: bool,
    enabled: bool = True,
    reduced: bool = False,
) -> None:
    """Paint the M11.23 circular row play/pause chip inside ``box`` behind the glyph."""
    if not enabled:
        painter.setBrush(color(scheme, "surface"))
        painter.setPen(QPen(glass_color(scheme, "btn-rim"), 1.0))
        painter.drawEllipse(box)
        return
    if not reduced:
        painter.setPen(Qt.PenStyle.NoPen)
        for spread, alpha in ((2, 9), (1, 16)):
            painter.setBrush(QColor(4, 14, 27, alpha))
            painter.drawEllipse(box.translated(0.0, 1.0).adjusted(-spread, -spread, spread, spread))
    face = QLinearGradient(box.topLeft(), box.bottomLeft())
    if current:
        face.setColorAt(0.0, glass_color(scheme, "chip-current-top"))
        face.setColorAt(1.0, glass_color(scheme, "chip-current-bottom"))
    else:
        face.setColorAt(0.0, glass_color(scheme, "chip-top"))
        face.setColorAt(1.0, glass_color(scheme, "chip-bottom"))
    painter.setBrush(face)
    painter.setPen(QPen(glass_color(scheme, "chip-rim"), 1.0))
    painter.drawEllipse(box)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(glass_color(scheme, "chip-arc"), 1.0))
    painter.drawArc(box.adjusted(0.6, 0.6, -0.6, -0.6), 30 * 16, 120 * 16)


class RowDelegate(QStyledItemDelegate):
    """Paints a row (spec 5.5) and reports clicks on the play button and the ``...`` button."""

    playClicked = Signal(int)  # row
    menuClicked = Signal(int, QPoint)  # row, global position
    whyClicked = Signal(int)  # row: the current row's mode badge (spec 5.5 -> 5.9)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.select_mode = False
        self.narrow = False  # mode badge shows its icon only (spec 3.2)
        self.show_grip = True  # False in the Queue view while shuffled (spec 5.5)
        self.spin_angle = 0  # rotation of the current row's loader glyph (0: still)
        self.row_height = CONTROL["row"]  # Density (spec 5.13)
        self.play_enabled = True  # False while reconnecting (spec 6, M8.7.2)

    def sizeHint(
        self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> QSize:
        return QSize(200, self.row_height + ROW_GAP)

    def editorEvent(
        self,
        event: QEvent,
        model: object,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        if (
            isinstance(event, QMouseEvent)
            and event.type() is QEvent.Type.MouseButtonRelease
            and event.button() == Qt.MouseButton.LeftButton
        ):
            rects = row_rects(option.rect)
            point = event.position().toPoint()
            if rects.play.contains(point):
                if self.play_enabled:
                    self.playClicked.emit(index.row())
                return True
            if rects.more.contains(point):
                self.menuClicked.emit(index.row(), event.globalPosition().toPoint())
                return True
            if self._on_why_badge(option, index, point):
                self.whyClicked.emit(index.row())
                return True
        return False

    def _on_why_badge(
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
        point: QPoint,
    ) -> bool:
        """Only the current row's badge opens 5.9: the panel shows the live plan, and the badge
        of any other row is the last plan made for its file (M6.12.9c)."""
        model, entry = index.model(), index.data(ENTRY_ROLE)
        if not isinstance(model, PlaylistModel) or not isinstance(entry, QueueEntry):
            return False
        mode = model.mode_of(entry)
        if entry.item_id != model.current_id or mode is None:
            return False
        pills, _ = self.badge_layout(option, entry, mode)
        return bool(pills) and pills[0][0].contains(point)

    def badge_layout(
        self, option: QStyleOptionViewItem, entry: QueueEntry, mode: PlayMode | None
    ) -> tuple[list[tuple[QRect, str, str | None]], int]:
        """The badge pills (rect, text, mode icon) left to right, and the title's right edge.
        Shared by paint and the click test so they always agree."""
        r = row_rects(option.rect)
        metrics = QFontMetrics(_font(option.font, "badge"))
        parts = self.badges(entry, mode)
        widths = []
        for text, glyph_name in parts:
            if glyph_name is not None:  # mode pill: icon 12 + text, 8 padding
                inner = 12 + (4 + metrics.horizontalAdvance(text) if text else 0)
                widths.append(inner + 16)
            else:
                widths.append(metrics.horizontalAdvance(text) + 12)
        x = r.title.right() + 1 - (sum(widths) + SPACING["s2"] * max(len(widths) - 1, 0))
        if not parts or x < r.title.left() + 48:  # too narrow: badges are dropped, title wins
            return [], r.title.right() + 1
        title_right = x - SPACING["s2"]
        cy = r.body.center().y()
        pills = []
        for (text, glyph_name), width in zip(parts, widths, strict=True):
            pills.append((QRect(x, cy - 10, width, 20), text, glyph_name))
            x += width + SPACING["s2"]
        return pills, title_right

    def badges(self, entry: QueueEntry, mode: PlayMode | None) -> list[tuple[str, str | None]]:
        """(text, mode icon name or None) left to right: [Mode] [A FR] [S EN]."""
        out: list[tuple[str, str | None]] = []
        if mode is not None:
            out.append(("" if self.narrow else _tr(BADGES[mode][1]), BADGE_ICONS[mode][0]))
        if entry.audio_language:
            out.append((_tr("A {lang}").format(lang=entry.audio_language.upper()), None))
        if entry.subtitle_language:
            out.append((_tr("S {lang}").format(lang=entry.subtitle_language.upper()), None))
        return out

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        model = index.model()
        entry = index.data(ENTRY_ROLE)
        if not isinstance(model, PlaylistModel) or not isinstance(entry, QueueEntry):
            return
        scheme = current_scheme()

        def c(role: str, alpha: float = 1.0) -> QColor:
            return color(scheme, role, alpha)

        r = row_rects(option.rect)
        state = option.state
        selected = bool(state & QStyle.StateFlag.State_Selected)
        hover = bool(state & QStyle.StateFlag.State_MouseOver)
        focus = bool(state & QStyle.StateFlag.State_HasFocus)
        current = entry.item_id == model.current_id
        mode = model.mode_of(entry)
        error = model.error_of(entry)
        radius = RADIUS["md"]
        base_font: QFont = option.font
        reduced = reduce_effects()
        is_glass = current_style() is UiStyle.GLASS

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = QRectF(r.body).adjusted(0.5, 0.5, -0.5, -0.5)
        if current:
            # Glow (spec 5.5): a soft accent halo in the 2 px row gap; sets the current row
            # apart from selected rows, which share the tint and border. Off under Reduce effects.
            if not reduced:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(c("accent", ALPHA[f"glow-{scheme}"]), 4))
                painter.drawRoundedRect(body, radius, radius)
            gradient = QLinearGradient(body.topLeft(), body.topRight())
            gradient.setColorAt(0, c("accent-tint-strong"))
            gradient.setColorAt(1, c("accent-tint"))
            painter.setBrush(gradient)
            painter.setPen(QPen(c("accent-border"), 1))
        elif selected:
            painter.setBrush(c("accent-tint"))
            painter.setPen(QPen(c("accent-border"), 1))
        elif is_glass:
            if hover:
                painter.setBrush(glass_color(scheme, "row-hover"))
                painter.setPen(QPen(glass_color(scheme, "row-hover-border"), 1))
            else:
                painter.setBrush(glass_color(scheme, "row"))
                painter.setPen(QPen(glass_color(scheme, "row-border"), 1))
        else:
            painter.setBrush(c("surface-hover") if hover else c("surface"))
            painter.setPen(QPen(c("border-subtle"), 1))
        painter.drawRoundedRect(body, radius, radius)
        if focus:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(c("accent-border"), 1))
            painter.drawRoundedRect(body, radius, radius)

        # Grip, or a checkbox in Select mode.
        if self.select_mode:
            box = QRectF(r.grip).adjusted(0.5, 0.5, -0.5, -0.5)
            painter.setPen(QPen(c("accent-border") if selected else c("border-strong"), 1))
            painter.setBrush(c("accent") if selected else Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(box, 4, 4)
            if selected:
                icon("check", "accent-contrast", ICON["sm"]).paint(painter, r.grip)
        elif self.show_grip:
            icon("grip-vertical", "text-muted", ICON["sm"]).paint(painter, r.grip)

        # Play button: the current item's shows pause while playing, a loader while loading.
        accent = current and self.play_enabled
        if is_glass:
            chip_box = QRectF(r.play).adjusted(0.5, 0.5, -0.5, -0.5)
            paint_play_chip(
                painter,
                chip_box,
                scheme,
                current=accent,
                enabled=self.play_enabled,
                reduced=reduced,
            )
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(c("accent") if accent else c("surface-raised"))
            painter.drawEllipse(r.play)
        if current and model.state is PlayerState.LOADING:
            glyph = "loader"
        else:
            glyph = "pause" if current and model.state in _PLAYING else "play"
        glyph_rect = r.play.adjusted(6, 6, -6, -6)
        if glyph == "loader" and self.spin_angle:
            centre = QRectF(glyph_rect).center()
            painter.save()
            painter.translate(centre)
            painter.rotate(self.spin_angle)
            painter.translate(-centre)
        tone = "accent-contrast" if accent else "text" if self.play_enabled else "text-disabled"
        icon(glyph, tone, ICON["sm"]).paint(painter, glyph_rect)
        if glyph == "loader" and self.spin_angle:
            painter.restore()

        # Right side: mark, duration, "...".
        if error is not None or entry.missing:
            icon("triangle-alert", "danger", ICON["sm"]).paint(painter, r.mark)
        elif entry.watched:
            icon("check", "ok", 14).paint(painter, r.mark.adjusted(1, 1, -1, -1))
        painter.setFont(_font(base_font, "body", tabular=True))
        painter.setPen(c("accent-text") if current else c("text-secondary"))
        duration = format_time(entry.duration) if entry.duration is not None else "--:--"
        painter.drawText(
            r.duration, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight), duration
        )
        icon("ellipsis", "text-secondary", ICON["md"]).paint(painter, r.more.adjusted(4, 4, -4, -4))

        # Badges, right-aligned at the end of the title area.
        pills, title_right = self.badge_layout(option, entry, mode)
        painter.setFont(_font(base_font, "badge"))
        cy = r.body.center().y()
        for rect, text, glyph_name in pills:
            x, width = rect.x(), rect.width()
            pill = QRectF(x + 0.5, cy - 9.5, width - 1, 19)
            painter.setPen(QPen(c("border-subtle"), 1))
            if glyph_name is not None and mode is not None:
                painter.setBrush(c("surface-raised"))
                painter.drawRoundedRect(pill, 10, 10)
                tone = BADGE_ICONS[mode][1]
                icon(glyph_name, tone, 12).paint(painter, QRect(x + 8, cy - 6, 12, 12))
                if text:
                    painter.setPen(c(tone))
                    painter.drawText(
                        QRect(x + 24, r.body.top(), width - 32, r.body.height()),
                        int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                        text,
                    )
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(pill, RADIUS["sm"], RADIUS["sm"])
                painter.setPen(c("text-secondary"))
                painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), text)

        # Title.
        title_font = _font(base_font, "body-strong" if current else "body")
        painter.setFont(title_font)
        dim = entry.watched or entry.missing
        painter.setPen(c("text-secondary") if dim and not current else c("text"))
        title_rect = QRect(
            r.title.left(), r.title.top(), max(title_right - r.title.left(), 0), r.title.height()
        )
        elided = QFontMetrics(title_font).elidedText(
            entry.title, Qt.TextElideMode.ElideRight, title_rect.width()
        )
        painter.drawText(
            title_rect, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), elided
        )

        # Progress along the bottom: live on the current row, else the resume fraction; absent
        # at 0 or watched.
        fraction = model.fraction_of(entry)
        if fraction > 0:
            span = r.body.adjusted(radius, 0, -radius, 0)
            bar = QRectF(span.left(), r.body.bottom() - 2, span.width() * fraction, 2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(c("slider-fill"))
            painter.drawRect(bar)
        painter.restore()


def resume_fraction(entry: QueueEntry) -> float:
    if entry.watched or not entry.resume_position or not entry.duration:
        return 0.0
    return min(max(entry.resume_position / entry.duration, 0.0), 1.0)


# ---- list ----------------------------------------------------------------------------------


class PlaylistList(QListView):
    """``QListView`` with drag reorder, file drops, an insertion line and row keys (spec 5.5, 8)."""

    itemsDropped = Signal(object, int)  # item ids, row
    pathsDropped = Signal(object, int)  # list[Path], row
    activatedRow = Signal(int)  # Enter
    removeRequested = Signal()  # Delete
    moveRequested = Signal(bool)  # Ctrl+Up (True) / Ctrl+Down

    def __init__(self, model: PlaylistModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._model = model
        self.setModel(model)
        self.row_delegate = RowDelegate(self)
        self.setItemDelegate(self.row_delegate)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)  # we paint the 2 px insertion line
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDragDropOverwriteMode(False)
        self.setMouseTracking(True)
        self.setAutoFillBackground(False)
        self.viewport().setObjectName("GlassViewport")
        self.viewport().setAutoFillBackground(False)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setAccessibleName(_tr("Playlist items"))
        self.drop_row: int | None = None
        self.accept_files = True  # False: file drops go on to the window (Queue view)
        self._press: QPoint | None = None
        self._spin = QTimer(self, interval=SPIN_MS)
        self._spin.timeout.connect(self._spin_step)

    def playlist_model(self) -> PlaylistModel:
        return self._model

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.viewport().update()
        super().changeEvent(event)

    def row_at(self, pos: QPoint) -> int:
        """The insertion row for a drop at ``pos`` (viewport coordinates)."""
        index = self.indexAt(pos)
        if not index.isValid():
            return self.playlist_model().rowCount()
        rect = self.visualRect(index)
        return index.row() + (1 if pos.y() > rect.center().y() else 0)

    def _internal(self, event: QDropEvent) -> bool:
        return event.source() is self and event.mimeData().hasFormat(ITEMS_MIME)

    # ---- drag start (spec 8: 6 px threshold) -----------------------------------------------

    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        self._press = pos
        super().mousePressEvent(event)
        if not self.indexAt(pos).isValid():
            self.clearFocus()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        super().mouseMoveEvent(event)  # arms the drag (DraggingState); Qt's own distance is 10
        if (
            self._press is not None
            and self.state() is QAbstractItemView.State.DraggingState
            and event.buttons() & Qt.MouseButton.LeftButton
            and (event.position().toPoint() - self._press).manhattanLength() >= DRAG_THRESHOLD
        ):
            self._press = None
            self.startDrag(self.playlist_model().supportedDragActions())
            self.setState(QAbstractItemView.State.NoState)  # startDrag returns after the drop
            self.stopAutoScroll()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._press = None
        super().mouseReleaseEvent(event)

    def set_density(self, density: Density) -> None:
        self.row_delegate.row_height = ROW_HEIGHT[density]
        self.doItemsLayout()  # uniform item sizes: the cached row size is measured again

    # ---- loading spinner (spec 5.5, 7.2) ---------------------------------------------------

    def update_spinner(self) -> None:
        """Spin the current row's loader while it loads, unless motion is reduced."""
        model = self.playlist_model()
        on = (
            model.state is PlayerState.LOADING
            and model.current_id in model.ids()
            and motion_allowed()
        )
        if on and not self._spin.isActive():
            self._spin.start()
        elif not on and self._spin.isActive():
            self._spin.stop()
            self.row_delegate.spin_angle = 0
            self.viewport().update()

    def _spin_step(self) -> None:
        delegate = self.row_delegate
        delegate.spin_angle = (delegate.spin_angle + SPIN_STEP) % 360 or SPIN_STEP
        model = self.playlist_model()
        ids = model.ids()
        if model.current_id in ids:
            self.viewport().update(self.visualRect(model.index(ids.index(model.current_id))))

    # ---- drops -----------------------------------------------------------------------------

    def _accept(self, event: QDragMoveEvent) -> bool:
        if self._internal(event):
            event.setDropAction(Qt.DropAction.MoveAction)
        elif self.accept_files and event.mimeData().hasUrls():
            event.setDropAction(Qt.DropAction.CopyAction)  # never Move: the source keeps its files
        else:
            event.ignore()
            return False
        event.accept()
        return True

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        super().dragEnterEvent(event)
        if self._accept(event):
            self.setState(QAbstractItemView.State.DraggingState)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        super().dragMoveEvent(event)  # auto-scroll near the edges
        if self._accept(event):
            self._set_line(self.row_at(event.position().toPoint()))
        else:
            self._set_line(None)

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        super().dragLeaveEvent(event)
        self._set_line(None)

    def dropEvent(self, event: QDropEvent) -> None:
        row = self.row_at(event.position().toPoint())
        self._set_line(None)
        self.stopAutoScroll()
        self.setState(QAbstractItemView.State.NoState)
        mime = event.mimeData()
        if self._internal(event):
            ids = self.playlist_model().parse_items(mime)
            if ids is None:
                event.ignore()
                return
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self.itemsDropped.emit(ids, row)
        elif self.accept_files and mime.hasUrls():
            paths = [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()]
            if not paths:
                event.ignore()
                return
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.pathsDropped.emit(paths, row)
        else:
            event.ignore()

    def _set_line(self, row: int | None) -> None:
        if row != self.drop_row:
            self.drop_row = row
            self.viewport().update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        row = self.drop_row
        if row is None:
            return
        model = self.playlist_model()
        if model.rowCount() == 0:
            y = 1
        elif row < model.rowCount():
            y = self.visualRect(model.index(row)).top() + 1
        else:
            y = self.visualRect(model.index(model.rowCount() - 1)).bottom()
        painter = QPainter(self.viewport())
        painter.fillRect(
            QRect(0, y - 1, self.viewport().width(), 2), color(current_scheme(), "accent-border")
        )
        painter.end()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentIndex().isValid():
            self.activatedRow.emit(self.currentIndex().row())
        elif key == Qt.Key.Key_Delete:
            self.removeRequested.emit()
        elif ctrl and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.moveRequested.emit(key == Qt.Key.Key_Up)
        else:
            super().keyPressEvent(event)
            return
        event.accept()


# ---- dialogs -------------------------------------------------------------------------------


class FileDialogs:
    """The dialogs the playlist actions open. Tests replace the methods with stubs."""

    def __init__(self, parent: QWidget) -> None:
        self.parent = parent

    def files(self) -> list[Path]:
        patterns = " ".join(f"*{ext}" for ext in sorted(MEDIA_EXTENSIONS))
        chosen, _filter = QFileDialog.getOpenFileNames(
            self.parent,
            _tr("Add files"),
            "",
            _tr("Media files ({patterns});;All files (*)").format(patterns=patterns),
        )
        return [Path(p) for p in chosen]

    def folder(self) -> Path | None:
        chosen = QFileDialog.getExistingDirectory(self.parent, _tr("Add folder"))
        return Path(chosen) if chosen else None

    def m3u(self) -> Path | None:
        chosen, _filter = QFileDialog.getOpenFileName(
            self.parent, _tr("Open M3U playlist"), "", _tr("Playlists (*.m3u *.m3u8)")
        )
        return Path(chosen) if chosen else None

    def save_m3u(self, name: str) -> Path | None:
        chosen, _filter = QFileDialog.getSaveFileName(
            self.parent,
            _tr("Save playlist as M3U"),
            m3u_file_name(name),
            _tr("Playlists (*.m3u8 *.m3u)"),
        )
        if not chosen:
            return None
        path = Path(chosen)
        return (
            path
            if path.suffix.lower() in PLAYLIST_SUFFIXES
            else path.with_name(path.name + ".m3u8")
        )

    def save_diagnostics(self, name: str) -> Path | None:
        chosen, _filter = QFileDialog.getSaveFileName(
            self.parent, _tr("Save diagnostics"), name, _tr("Zip files (*.zip)")
        )
        if not chosen:
            return None
        path = Path(chosen)
        return path if path.suffix.lower() == ".zip" else path.with_name(path.name + ".zip")

    def save_device_profile(self, name: str) -> Path | None:
        chosen, _filter = QFileDialog.getSaveFileName(
            self.parent, _tr("Save device profile"), name, _tr("JSON files (*.json)")
        )
        if not chosen:
            return None
        path = Path(chosen)
        return path if path.suffix.lower() == ".json" else path.with_name(path.name + ".json")

    def confirm(self, text: str, accept: str) -> bool:
        box = QMessageBox(QMessageBox.Icon.Question, "ChromecastPlaylist", text, parent=self.parent)
        destructive = accept in (_tr("Delete"), _tr("Remove all"))
        glyph, role = ("triangle-alert", "warn") if destructive else ("info", "accent-text")
        box.setIconPixmap(icon(glyph, role, 26).pixmap(26, 26))
        ok = box.addButton(accept, QMessageBox.ButtonRole.DestructiveRole)
        if destructive:
            ok.setProperty("destructive", "true")
        box.addButton(_tr("Cancel"), QMessageBox.ButtonRole.RejectRole)
        if (layout := box.layout()) is not None:
            layout.setContentsMargins(22, 22, 22, 20)
        box.exec()
        return box.clickedButton() is ok


def scrolling(content: QWidget) -> QScrollArea:
    """``content`` in a frameless scroll area. An empty state is a page of a stack, and a stack
    is as tall as its tallest page minimum, shown or not; scrolling keeps that minimum small, so
    the empty state never squeezes the Now playing panel (spec 3.3) below its size."""
    area = QScrollArea()
    area.setObjectName("GlassViewport")
    area.setAutoFillBackground(False)
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.viewport().setObjectName("GlassViewport")
    area.viewport().setAutoFillBackground(False)
    area.setWidget(content)
    # QScrollArea.setWidget turns autoFillBackground on; reset it so the glass mesh shows through.
    if not content.objectName():
        content.setObjectName("GlassViewport")
    content.setAutoFillBackground(False)
    return area


def m3u_file_name(name: str) -> str:
    """``{playlist name}.m3u8`` with path separators and control characters replaced."""
    safe = "".join("_" if ch in "/\\" or ord(ch) < 32 else ch for ch in name).strip(" .")
    return f"{safe or 'playlist'}.m3u8"


# ---- view ----------------------------------------------------------------------------------


class NameEditor(QLineEdit):
    """The inline playlist name field (spec 5.4); Esc cancels."""

    cancelled = Signal()

    def sizeHint(self) -> QSize:
        # Left-aligned in the title column (spec 5.4.4), so the layout gives min(room, hint):
        # the hint is the 480 cap, the minimum width keeps 240.
        return QSize(self.maximumWidth(), super().sizeHint().height())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def _square(name: str, accessible: str) -> QToolButton:
    button = QToolButton()
    button.setProperty("square", "true")
    button.setFixedSize(CONTROL["button-md"], CONTROL["button-md"])
    button.setAccessibleName(accessible)
    button.setToolTip(accessible)
    set_icon(button, name)
    install_contact_shadow(button)
    return button


SWITCHER_CHROME = 46  # 1 px borders + 8 px left and 36 px right padding (base.qss, spec 5.4.2)
SWITCHER_MIN_W = 120
MENU_MAX_W = 480
MENU_NAME_MIN_W = 160


class PlaylistSwitcher(QPushButton):
    """The title-row playlist switcher (spec 5.4.2): the shown playlist's name elided at the end
    plus a chevron; its menu lists the playlists. It never asks for more width than it has."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("PlaylistSwitcher")
        self.full_text = ""
        self._filter_installed = False
        self._dismissed_outside = False
        self._watched_menu: QMenu | None = None
        self._clear_timer = QTimer(self, singleShot=True, interval=0)
        self._clear_timer.timeout.connect(self._clear_after_outside_dismiss)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(CONTROL["button-sm"])  # the name editor takes the same slot
        self.chevron = QLabel(self)
        self.chevron.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        set_icon(self.chevron, "chevron-down", "text-secondary", ICON["md"])
        inner = QHBoxLayout(self)
        inner.setContentsMargins(0, 0, 10, 0)
        inner.addStretch(1)
        inner.addWidget(self.chevron)

    def setMenu(self, menu: QMenu) -> None:
        if self._watched_menu is not None:
            with contextlib.suppress(RuntimeError, TypeError):
                self._watched_menu.aboutToShow.disconnect(self._on_menu_show)
                self._watched_menu.aboutToHide.disconnect(self._on_menu_hide)
        self._watched_menu = menu
        super().setMenu(menu)
        if menu is not None:
            menu.aboutToShow.connect(self._on_menu_show)
            menu.aboutToHide.connect(self._on_menu_hide)

    def _set_app_filter(self, on: bool) -> None:
        app = QApplication.instance()
        if app is None or on == self._filter_installed:
            return
        if on:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
        self._filter_installed = on

    def _on_menu_show(self) -> None:
        self._dismissed_outside = False
        self._clear_timer.stop()
        self._set_app_filter(True)

    def _on_menu_hide(self) -> None:
        if self._dismissed_outside:
            self._dismissed_outside = False
            self._clear_timer.start()
        elif not self.hasFocus():
            self._set_app_filter(False)

    def _clear_after_outside_dismiss(self) -> None:
        menu = self.menu()
        if menu is not None and menu.isVisible():
            return
        if self.hasFocus():
            self.clearFocus()
        self._set_app_filter(False)

    def focusInEvent(self, event: QFocusEvent) -> None:
        super().focusInEvent(event)
        self._set_app_filter(True)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        super().focusOutEvent(event)
        menu = self.menu()
        if menu is None or not menu.isVisible():
            self._set_app_filter(False)

    def hideEvent(self, event: QHideEvent) -> None:
        self._dismissed_outside = False
        self._clear_timer.stop()
        self._set_app_filter(False)
        super().hideEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() is QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and isinstance(watched, QWidget)
        ):
            gpos = event.globalPosition().toPoint()
            in_self = self.isVisible() and self.rect().contains(self.mapFromGlobal(gpos))
            menu = self.menu()
            if menu is not None and menu.isVisible():
                in_menu = menu.rect().contains(menu.mapFromGlobal(gpos))
                if not in_menu and not in_self:
                    self._dismissed_outside = True
            elif self.hasFocus() and not in_self and watched.window() is self.window():
                self.clearFocus()
        return super().eventFilter(watched, event)

    def sizeHint(self) -> QSize:  # the full name, so a layout gives back the room it has
        width = self.fontMetrics().horizontalAdvance(self.full_text) + SWITCHER_CHROME
        return QSize(max(width, SWITCHER_MIN_W), super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:
        return QSize(SWITCHER_MIN_W, super().minimumSizeHint().height())

    def set_full_text(self, text: str) -> None:
        if text != self.full_text:
            self.full_text = text
            self.updateGeometry()
        self.setToolTip(text)
        self._elide()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()  # the QSS font arrives after construction
            self._elide()

    def paintEvent(self, event: QPaintEvent) -> None:
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        # QSS padding is ignored on a menu button with a ::menu-indicator rule (the label fills
        # the whole rect); clearing HasMenu only changes painting, setMenu() still opens it.
        opt.features &= ~QStyleOptionButton.ButtonFeature.HasMenu
        QStylePainter(self).drawControl(QStyle.ControlElement.CE_PushButton, opt)

    def _elide(self) -> None:
        room = self.width() - SWITCHER_CHROME
        text = self.fontMetrics().elidedText(self.full_text, Qt.TextElideMode.ElideRight, room)
        if text != self.text():
            self.setText(text)


class PlaylistView(QWidget):
    """The Playlist destination (spec 4, 5.4-5.6): the playlist switcher and title row, rows or
    the empty state."""

    commandRequested = Signal(object)  # Command | Target
    noticeRequested = Signal(str)  # a toast text

    def __init__(
        self, ui_settings: QSettings, dialogs: FileDialogs, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.ui_settings = ui_settings
        self.dialogs = dialogs
        self.snapshot = Snapshot()
        stored = ui_settings.value(SELECTED_KEY)
        self.selected_id: str | None = stored if isinstance(stored, str) else None
        self._known: set[str] = set()
        self._expect_new = False
        self._editing: tuple[str, str | None] | None = None  # ("create", None) | ("rename", id)
        self._sent_name: str | None = None
        self._menu: QMenu | None = None

        # Playlist switcher (spec 5.4): replaces the page title; the name editor takes its slot.
        self.switcher = PlaylistSwitcher()
        self.switcher_menu = StyledMenu(self)
        self.switcher_menu.setMaximumWidth(MENU_MAX_W)
        self.switcher_menu.setToolTipsVisible(True)
        self.switcher_group = QActionGroup(self)
        self.switcher_group.setExclusive(True)
        self.switcher.setMenu(self.switcher_menu)
        self.name_editor = NameEditor()
        self.name_editor.setObjectName("PlaylistNameEditor")  # base.qss: 36 px in every state
        self.name_editor.setAccessibleName(_tr("Playlist name"))
        self.name_editor.setPlaceholderText(_tr("Playlist name"))
        self.name_editor.setFixedHeight(CONTROL["button-sm"])
        self.name_editor.setMinimumWidth(240)
        self.name_editor.setMaximumWidth(MENU_MAX_W)
        self.name_editor.hide()
        rename_key = QAction(self)
        rename_key.setShortcut(QKeySequence(Qt.Key.Key_F2))
        rename_key.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        rename_key.triggered.connect(self._rename_key)
        self.addAction(rename_key)

        # Title row (spec 5.6).
        self.meta = QLabel()
        self.meta.setProperty("role", "secondary")
        # shares the switcher text edge: its 1 px border plus 8 px padding (base.qss)
        self.meta.setContentsMargins(SPACING["s2"] + 1, 0, 0, 0)
        self.shuffle_button = _square("shuffle", _tr("Shuffle, off"))
        self.shuffle_button.setCheckable(True)
        self.repeat_button = _square("repeat", _tr("Repeat off"))
        self.repeat_button.setCheckable(True)
        self.sort_button = _square("arrow-up-down", _tr("Sort"))
        self.sort_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.sort_menu = QMenu(self)
        apply_glass_menu(self.sort_menu)
        self.sort_actions = {}
        for key, label, icon_name in _SORTS:
            action = self.sort_menu.addAction(_tr(label))
            action.setCheckable(True)
            set_action_icon(action, icon_name, checkable=True)
            action.triggered.connect(
                lambda _=False, k=key: self._send_for_selected(SortPlaylist, k)
            )
            self.sort_actions[key] = action
        self.sort_menu.addSeparator()
        self.dedupe_action = self.sort_menu.addAction(_tr("Remove duplicates"))
        set_action_icon(self.dedupe_action, "list-checks")
        self.dedupe_action.triggered.connect(lambda: self._send_for_selected(DedupePlaylist))
        self.sort_button.setMenu(self.sort_menu)
        self.select_button = _square("list-checks", _tr("Select"))
        self.select_button.setCheckable(True)
        self.remove_button = _square("trash-2", _tr("Remove"))
        self.remove_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.remove_menu = StyledMenu(self)
        self.remove_selected_action = self.remove_menu.addAction(_tr("Remove selected"))
        set_action_icon(self.remove_selected_action, "trash-2")
        self.remove_selected_action.triggered.connect(self.remove_selected)
        self.remove_watched_action = self.remove_menu.addAction(_tr("Remove watched"))
        set_action_icon(self.remove_watched_action, "check")
        self.remove_watched_action.triggered.connect(lambda: self._send_for_selected(RemoveWatched))
        self.clear_action = self.remove_menu.addAction(_tr("Clear playlist"))
        set_action_icon(self.clear_action, "trash-2", "danger")
        self.clear_action.triggered.connect(self.clear_playlist)
        self.remove_menu.aboutToShow.connect(self._update_remove_menu)
        self.remove_button.setMenu(self.remove_menu)
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(self.switcher, 0, Qt.AlignmentFlag.AlignLeft)
        text.addWidget(self.name_editor, 0, Qt.AlignmentFlag.AlignLeft)
        text.addWidget(self.meta)
        title_row = QHBoxLayout()
        title_row.setSpacing(SPACING["s2"])
        title_row.addLayout(text, 1)
        for b in (
            self.shuffle_button,
            self.repeat_button,
            self.sort_button,
            self.select_button,
            self.remove_button,
        ):
            title_row.addWidget(b, 0, Qt.AlignmentFlag.AlignBottom)

        # Selection bar (Select mode).
        self.selection_bar = QFrame()
        self.selection_bar.setProperty("card", "true")
        self.selection_bar.setAutoFillBackground(False)
        self.selection_count = QLabel()
        bar = QHBoxLayout(self.selection_bar)
        bar.setContentsMargins(SPACING["s3"], SPACING["s1"], SPACING["s3"], SPACING["s1"])
        bar.addWidget(self.selection_count, 1)
        self.bar_play_next = QPushButton(_tr("Play next"))
        self.bar_up = QPushButton(_tr("Move up"))
        self.bar_down = QPushButton(_tr("Move down"))
        self.bar_remove = QPushButton(_tr("Remove"))
        self.bar_done = QPushButton(_tr("Done"))
        for push in (self.bar_play_next, self.bar_up, self.bar_down, self.bar_remove):
            bar.addWidget(push)
        bar.addSpacing(SPACING["s4"])
        bar.addWidget(self.bar_done)
        self.selection_bar.hide()

        # Rows and the empty state.
        self.model = PlaylistModel(self)
        self.list = PlaylistList(self.model)
        empty_card = QFrame()
        empty_column = QVBoxLayout(empty_card)
        empty_column.setSpacing(SPACING["s2"])
        empty_column.addStretch(1)
        self.empty_icon = QLabel()
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_icon(self.empty_icon, "list-music", "accent-text", 48)
        empty_title = QLabel(_tr("This playlist is empty"))
        empty_title.setProperty("role", "card-title")
        empty_hint = QLabel(_tr("Drop videos here or click Add."))
        empty_hint.setProperty("role", "secondary")
        self.empty_add_files = QPushButton(_tr("Add files"))
        self.empty_add_folder = QPushButton(_tr("Add folder"))
        self.empty_ip_link = QPushButton(_tr("Enter an IP address"))
        self.empty_ip_link.setProperty("variant", "link")
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.empty_add_files)
        buttons.addWidget(self.empty_add_folder)
        buttons.addStretch(1)
        for w in (self.empty_icon, empty_title, empty_hint):
            empty_column.addWidget(w, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_column.addSpacing(SPACING["s2"])
        empty_column.addLayout(buttons)
        empty_column.addWidget(self.empty_ip_link, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_column.addStretch(1)
        self.empty = scrolling(empty_card)
        self.body = QStackedWidget()
        self.body.setObjectName("GlassViewport")
        self.body.setAutoFillBackground(False)
        # The list scrolls, so it may shrink below its scrollbar's hint (Below layout, spec 3.3).
        self.body.setMinimumHeight(1)
        self.body.addWidget(self.list)
        self.body.addWidget(self.empty)

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(SPACING["s2"])
        column.addLayout(title_row)
        column.addWidget(self.selection_bar)
        self.continue_card = ContinueCard()  # spec 5.12: when nothing plays or the tab is empty
        column.addWidget(self.continue_card)
        column.addWidget(self.body, 1)
        self.setAcceptDrops(True)  # drops outside the list append (spec 8 "File drop")

        self.switcher_menu.aboutToShow.connect(self.fill_switcher_menu)
        self.name_editor.returnPressed.connect(self._submit_name)
        self.name_editor.cancelled.connect(self.cancel_edit)
        self.name_editor.textEdited.connect(lambda _t: self._mark_invalid(False))
        self.shuffle_button.clicked.connect(self._toggle_shuffle)
        self.repeat_button.clicked.connect(self._cycle_repeat)
        self.select_button.toggled.connect(self.set_select_mode)
        self.bar_done.clicked.connect(lambda: self.select_button.setChecked(False))
        self.bar_play_next.clicked.connect(self.play_next_selected)
        self.bar_up.clicked.connect(lambda: self.move_selected(True))
        self.bar_down.clicked.connect(lambda: self.move_selected(False))
        self.bar_remove.clicked.connect(self.remove_selected)
        self.empty_add_files.clicked.connect(self.add_files)
        self.empty_add_folder.clicked.connect(lambda: self.add_folder())
        self.empty_ip_link.clicked.connect(lambda: self.commandRequested.emit(Target.ENTER_IP))
        self.list.itemsDropped.connect(self._items_dropped)
        self.list.pathsDropped.connect(self._paths_dropped)
        self.list.activatedRow.connect(self._play_row)
        self.list.doubleClicked.connect(lambda index: self._play_row(index.row()))
        self.list.removeRequested.connect(self.remove_selected)
        self.list.moveRequested.connect(self.move_selected)
        self.list.customContextMenuRequested.connect(self._list_menu)
        self.list.row_delegate.playClicked.connect(self._play_button)
        self.list.row_delegate.menuClicked.connect(self._row_menu_at)
        self.list.row_delegate.whyClicked.connect(lambda _r: self.commandRequested.emit(Target.WHY))
        self.list.selectionModel().selectionChanged.connect(lambda *_: self._render_selection())
        self.show_state(self.snapshot)

    # ---- state -----------------------------------------------------------------------------

    def selected(self) -> PlaylistInfo | None:
        return playlist_info(self.snapshot, self.selected_id)

    def selected_ids(self) -> list[str]:
        """Selected item ids in row order."""
        rows = sorted(i.row() for i in self.list.selectionModel().selectedRows())
        return [self.model.entries[r].item_id for r in rows if r < len(self.model.entries)]

    def show_state(self, s: Snapshot) -> None:
        self.snapshot = s
        infos = s.playlists.playlists
        ids = [p.playlist_id for p in infos]
        fresh = [i for i in ids if i not in self._known]
        if self._expect_new and fresh:
            self._expect_new = False
            self._select(fresh[-1])
            if self._editing == ("create", None):
                self._close_editor()
        self._known = set(ids)
        if self.selected_id not in ids:
            stored = self.ui_settings.value(SELECTED_KEY)
            if isinstance(stored, str) and stored in ids:
                self.selected_id = stored
            elif s.playlists.active_id in ids:
                self.selected_id = s.playlists.active_id
            else:
                self.selected_id = ids[0] if ids else None
        if self._editing is not None and self._editing[0] == "rename":
            info = playlist_info(s, self._editing[1])
            if info is None or info.name == self._sent_name:
                self._close_editor()
        self._render_list(s)

    def _position(self) -> tuple[int, int] | None:
        """``(x, y)`` for "playlist x of y" when there is more than one playlist."""
        ids = [p.playlist_id for p in self.snapshot.playlists.playlists]
        if len(ids) < 2 or self.selected_id not in ids:
            return None
        return ids.index(self.selected_id) + 1, len(ids)

    def _render_switcher(self, info: PlaylistInfo | None) -> None:
        position = self._position()
        if info is None:
            self.switcher.set_full_text(_tr("Playlist"))
            self.switcher.setAccessibleName(_tr("Choose playlist"))
        else:
            self.switcher.set_full_text(info.name)
            self.switcher.setAccessibleName(
                _tr("Playlist: {name}, choose playlist").format(name=info.name)
            )
        self.switcher.setAccessibleDescription(
            _tr("Playlist {x} of {y}").format(x=position[0], y=position[1]) if position else ""
        )

    def fill_switcher_menu(self) -> QMenu:
        """Rebuild the switcher menu from the current snapshot (spec 5.4.3) and return it."""
        menu = self.switcher_menu
        menu.clear()
        s = self.snapshot
        infos = s.playlists.playlists
        metrics = menu.fontMetrics()
        metas = [meta_text(p.entries) for p in infos]
        widest = max((metrics.horizontalAdvance(m) for m in metas), default=0)
        budget = max(
            MENU_MAX_W
            - 2 * MENU_PAD
            - MENU_ITEM_PAD_LEFT
            - MENU_ITEM_PAD_RIGHT
            - 28  # icon column
            - 24  # gap before the meta column
            - widest,
            MENU_NAME_MIN_W,
        )
        for p, meta in zip(infos, metas, strict=True):
            name = metrics.elidedText(p.name, Qt.TextElideMode.ElideRight, budget)
            action = menu.addAction(f"{name}\t{meta}")
            action.setToolTip(p.name)
            action.setCheckable(True)
            self.switcher_group.addAction(action)
            if p.playlist_id == self.selected_id:
                action.setChecked(True)
                bold = QFont(menu.font())
                bold.setWeight(QFont.Weight.DemiBold)
                action.setFont(bold)
            if p.playlist_id == s.playlists.active_id:
                set_action_icon(action, "volume-2", "accent-text", checkable=True)
            action.triggered.connect(lambda _=False, i=p.playlist_id: self.choose_playlist(i))
        if infos:
            menu.addSeparator()
        some = self.selected() is not None
        new = menu.addAction(_tr("New playlist") + "\tCtrl+T", self.start_create)
        set_action_icon(new, "plus")
        rename = menu.addAction(_tr("Rename...") + "\tF2", self._rename_key)
        set_action_icon(rename, "pencil")
        save = menu.addAction(_tr("Save as M3U..."), lambda: self.save_m3u(self.selected_id))
        set_action_icon(save, "save")
        delete = menu.addAction(_tr("Delete..."), self._delete_selected)
        set_action_icon(delete, "trash-2", "danger")
        for a in (rename, save, delete):
            a.setEnabled(some)
        return menu

    def choose_playlist(self, playlist_id: str) -> None:
        """A switcher menu row: a view-only choice, no command (spec 5.4.3)."""
        self.open_playlist(playlist_id)
        self.switcher.setFocus()

    def _delete_selected(self) -> None:
        if self.selected_id is not None:
            self.delete_playlist(self.selected_id)

    def _rename_key(self) -> None:
        """F2 and the menu's Rename...: rename the shown playlist."""
        if self._editing is None and self.selected_id is not None:
            self.start_rename(self.selected_id)

    def _render_list(self, s: Snapshot) -> None:
        info = self.selected()
        entries = info.entries if info is not None else ()
        self.model.set_rows(info.playlist_id if info else None, entries)
        active = (
            info is not None
            and info.playlist_id == s.playlists.active_id
            and s.web_stream.current_source is not PlaybackSource.WEB_STREAM
        )
        self.model.set_play(
            s.queue.current_item_id if active else None,
            s.state,
            derived.mode(s) if active else None,
        )
        self.model.set_progress(s.progress)
        self._render_switcher(info)
        position = self._position()
        where = _tr("playlist {x} of {y}").format(x=position[0], y=position[1]) if position else ""
        self.meta.setText(meta_text(entries) + (META_SEP + where if where else ""))
        has_rows = bool(entries)
        self.body.setCurrentWidget(self.list if has_rows else self.empty)
        quiet = s.state not in ON_STATES or not has_rows
        shown = candidate(s) if quiet else None
        self.continue_card.show_candidate(shown, s.settings.resume_on_play)
        self.list.update_spinner()
        self.empty_ip_link.setVisible(derived.device_status(s) is DeviceStatus.NONE)
        for button in (
            self.shuffle_button,
            self.repeat_button,
            self.sort_button,
            self.select_button,
            self.remove_button,
        ):
            button.setEnabled(has_rows)
        shuffle = info.shuffle if info else False
        repeat = info.repeat if info else RepeatMode.OFF
        self.shuffle_button.setChecked(shuffle)
        set_icon(self.shuffle_button, "shuffle", "accent-text" if shuffle else "text")
        name = _tr("Shuffle, on") if shuffle else _tr("Shuffle, off")
        self.shuffle_button.setAccessibleName(name)
        self.shuffle_button.setToolTip(name)
        self.repeat_button.setChecked(repeat is not RepeatMode.OFF)
        set_icon(
            self.repeat_button,
            "repeat-1" if repeat is RepeatMode.ONE else "repeat",
            "text" if repeat is RepeatMode.OFF else "accent-text",
        )
        name = {
            RepeatMode.OFF: _tr("Repeat off"),
            RepeatMode.ALL: _tr("Repeat all"),
            RepeatMode.ONE: _tr("Repeat one"),
        }[repeat]
        self.repeat_button.setAccessibleName(name)
        self.repeat_button.setToolTip(name)
        for key, action in self.sort_actions.items():
            action.setChecked(info is not None and info.sort is key)
        if not has_rows and self.select_button.isChecked():
            self.select_button.setChecked(False)
        self._render_selection()

    def _render_selection(self) -> None:
        ids = self.selected_ids()
        n = len(ids)
        self.selection_count.setText(
            _tr("1 selected") if n == 1 else _tr("{n} selected").format(n=n)
        )
        order = self.model.ids()
        playlist_id = self.model.playlist_id
        self.bar_play_next.setEnabled(
            play_next_command(self.snapshot, playlist_id, ids) is not None
        )
        self.bar_up.setEnabled(move_command(order, set(ids), True, playlist_id) is not None)
        self.bar_down.setEnabled(move_command(order, set(ids), False, playlist_id) is not None)
        self.bar_remove.setEnabled(bool(ids))

    def set_play_held(self, held: bool) -> None:
        """Row play buttons and Resume off while reconnecting (spec 6, M8.7.2)."""
        self.list.row_delegate.play_enabled = not held
        self.list.viewport().update()
        self.continue_card.set_held(held)

    def show_error(self, code: str, item_id: str | None) -> None:
        """An ``errorOccurred``: mark the row; a failed create/import ends the wait for it."""
        if code.startswith(_LIST_CODES):
            self._expect_new = False
        self.model.set_error(item_id, code)

    def set_narrow(self, narrow: bool) -> None:
        self.list.row_delegate.narrow = narrow
        self.list.viewport().update()

    # ---- playlist switcher -----------------------------------------------------------------

    def _select(self, playlist_id: str | None) -> None:
        if playlist_id != self.selected_id:
            self.list.clearSelection()
        self.selected_id = playlist_id
        if playlist_id is not None:
            self.ui_settings.setValue(SELECTED_KEY, playlist_id)

    def open_playlist(self, playlist_id: str) -> None:
        """Show ``playlist_id`` (the Library's Open, a switcher menu row)."""
        if playlist_info(self.snapshot, playlist_id) is not None:
            self._select(playlist_id)
            self._render_list(self.snapshot)

    def cycle_tab(self, step: int) -> None:
        """Ctrl+Tab / Ctrl+Shift+Tab: the next / previous playlist, wrapping (spec 5.4.5)."""
        ids = [p.playlist_id for p in self.snapshot.playlists.playlists]
        if len(ids) > 1:
            at = ids.index(self.selected_id) if self.selected_id in ids else 0
            self.open_playlist(ids[(at + step) % len(ids)])

    def start_create(self) -> None:
        self._open_editor(("create", None), "")

    def start_rename(self, playlist_id: str) -> None:
        info = playlist_info(self.snapshot, playlist_id)
        if info is not None:
            self._open_editor(("rename", playlist_id), info.name)

    def _open_editor(self, editing: tuple[str, str | None], text: str) -> None:
        self._editing = editing
        self._sent_name = None
        self.name_editor.setText(text)
        self._mark_invalid(False)
        self.switcher.hide()
        self.name_editor.show()
        self.name_editor.setFocus()
        self.name_editor.selectAll()

    def cancel_edit(self) -> bool:
        """Close the name editor; False when it was not open (Esc goes on)."""
        if self._editing is None:
            return False
        self._expect_new = False
        self._close_editor()
        return True

    def _close_editor(self) -> None:
        self._editing = None
        self._sent_name = None
        had_focus = self.name_editor.hasFocus()
        self.switcher.show()
        self.name_editor.hide()
        if had_focus:
            self.switcher.setFocus()

    def _mark_invalid(self, invalid: bool) -> None:
        if (self.name_editor.property("invalid") == "true") != invalid:
            self.name_editor.setProperty("invalid", "true" if invalid else "false")
            self.name_editor.style().unpolish(self.name_editor)
            self.name_editor.style().polish(self.name_editor)

    def _submit_name(self) -> None:
        if self._editing is None:
            return
        kind, playlist_id = self._editing
        name = self.name_editor.text()
        try:
            command: Command = (
                CreatePlaylist(name) if playlist_id is None else RenamePlaylist(playlist_id, name)
            )
        except InvalidDataError:
            self._mark_invalid(True)  # the core's own name rule; the editor stays open
            return
        self._sent_name = name
        if kind == "create":
            self._expect_new = True
        self.commandRequested.emit(command)

    def delete_playlist(self, playlist_id: str) -> None:
        info = playlist_info(self.snapshot, playlist_id)
        if info is None:
            return
        text = _tr("Delete playlist {name}? The files stay on disk.").format(name=info.name)
        if self.dialogs.confirm(text, _tr("Delete")):
            self.commandRequested.emit(DeletePlaylist(playlist_id))

    # ---- title row -------------------------------------------------------------------------

    def _send_for_selected(self, kind: Callable[..., Command], *args: object) -> None:
        if self.model.playlist_id is not None:
            self.commandRequested.emit(kind(*args, playlist_id=self.model.playlist_id))

    def _toggle_shuffle(self) -> None:
        info = self.selected()
        shuffle = info.shuffle if info else False
        self.shuffle_button.setChecked(shuffle)  # the core's answer sets the look
        if info is not None:
            self.commandRequested.emit(SetShuffle(not shuffle, info.playlist_id))

    def _cycle_repeat(self) -> None:
        info = self.selected()
        repeat = info.repeat if info else RepeatMode.OFF
        self.repeat_button.setChecked(repeat is not RepeatMode.OFF)
        if info is not None:
            self.commandRequested.emit(SetRepeat(_NEXT_REPEAT[repeat], info.playlist_id))

    def set_select_mode(self, on: bool) -> None:
        if self.select_button.isChecked() != on:
            self.select_button.setChecked(on)
            return
        self.list.row_delegate.select_mode = on
        self.list.setSelectionMode(
            QAbstractItemView.SelectionMode.MultiSelection
            if on
            else QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.list.setDragEnabled(not on)
        self.selection_bar.setVisible(on)
        if not on:
            self.list.clearSelection()
        self.list.viewport().update()
        self._render_selection()

    def _update_remove_menu(self) -> None:
        self.remove_selected_action.setEnabled(bool(self.selected_ids()))

    def clear_playlist(self) -> None:
        info = self.selected()
        if info is None or not info.entries:
            return
        text = _tr("Remove all {n} items from {name}?").format(n=len(info.entries), name=info.name)
        if self.dialogs.confirm(text, _tr("Remove all")):
            ids = tuple(e.item_id for e in info.entries)
            self.commandRequested.emit(RemoveItems(ids, info.playlist_id))

    # ---- rows ------------------------------------------------------------------------------

    def _play_row(self, row: int) -> None:
        """Double-click / Enter; sends nothing while play is held (spec 6, M8.8.2)."""
        if self.list.row_delegate.play_enabled and 0 <= row < len(self.model.entries):
            self.commandRequested.emit(PlayItem(self.model.entries[row].item_id))

    def _play_button(self, row: int) -> None:
        """The row's play button: the current item toggles pause, others start (spec 5.5)."""
        if not 0 <= row < len(self.model.entries):
            return
        if self.model.entries[row].item_id == self.model.current_id:
            playing = self.model.state in _PLAYING
            self.commandRequested.emit(Pause() if playing else Play())
        else:
            self._play_row(row)

    def remove_selected(self) -> None:
        ids = self.selected_ids()
        if ids:
            self.commandRequested.emit(RemoveItems(tuple(ids), self.model.playlist_id))

    def move_selected(self, up: bool) -> None:
        command = move_command(
            self.model.ids(), set(self.selected_ids()), up, self.model.playlist_id
        )
        if command is not None:
            self.commandRequested.emit(command)

    def play_next_selected(self) -> None:
        command = play_next_command(self.snapshot, self.model.playlist_id, self.selected_ids())
        if command is not None:
            self.commandRequested.emit(command)

    def _items_dropped(self, ids: tuple[str, ...], row: int) -> None:
        command = drop_move_command(self.model.ids(), ids, row, self.model.playlist_id)
        if command is not None:
            self.commandRequested.emit(command)

    def _paths_dropped(self, paths: list[Path], row: int) -> None:
        self.drop_paths(paths, drop_before(self.model.ids(), row))

    def drop_paths(self, paths: Sequence[Path], before: str | None = None) -> None:
        """Paths from a file manager: add, import or both (spec 5.5, 8)."""
        for command in drop_commands(paths, self.model.playlist_id, before):
            if isinstance(command, ImportFolder):
                self.noticeRequested.emit(
                    _tr("Importing {folder}...").format(folder=command.path.name)
                )
            if isinstance(command, ImportFolder | ImportM3U) and command.playlist_id is None:
                self._expect_new = True
            self.commandRequested.emit(command)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.drop_paths(paths)

    def _list_menu(self, pos: QPoint) -> None:
        index = self.list.indexAt(pos)
        if not index.isValid():
            return
        self._open_row_menu(index.row(), self.list.viewport().mapToGlobal(pos))

    def _row_menu_at(self, row: int, global_pos: QPoint) -> None:
        self._open_row_menu(row, global_pos)

    def _open_row_menu(self, row: int, global_pos: QPoint) -> None:
        index = self.model.index(row)
        if not self.list.selectionModel().isSelected(index):
            self.list.setCurrentIndex(index)  # a click outside the selection selects that row
            self.list.selectionModel().select(
                index, self.list.selectionModel().SelectionFlag.ClearAndSelect
            )
        self.row_menu().popup(global_pos)

    def row_menu(self) -> QMenu:
        """The context menu for the selected rows (spec 5.5)."""
        menu = self._new_menu()
        ids = self.selected_ids()
        playlist_id = self.model.playlist_id
        single = len(ids) == 1
        if single:
            play = menu.addAction(_tr("Play"), lambda: self.commandRequested.emit(PlayItem(ids[0])))
            set_action_icon(play, "play")
            play.setEnabled(self.list.row_delegate.play_enabled)  # held while reconnecting (M8.8.2)
        play_next = menu.addAction(_tr("Play next"), self.play_next_selected)
        set_action_icon(play_next, "list-plus")
        if play_next_command(self.snapshot, playlist_id, ids) is None:
            play_next.setEnabled(False)
            info = self.selected()
            if info is not None and info.shuffle:
                play_next.setToolTip(_tr("Turn shuffle off to choose what plays next"))
        order, chosen = self.model.ids(), set(ids)
        up = menu.addAction(_tr("Move up"), lambda: self.move_selected(True))
        set_action_icon(up, "arrow-up")
        up.setShortcut("Ctrl+Up")
        up.setEnabled(move_command(order, chosen, True, playlist_id) is not None)
        down = menu.addAction(_tr("Move down"), lambda: self.move_selected(False))
        set_action_icon(down, "arrow-down")
        down.setShortcut("Ctrl+Down")
        down.setEnabled(move_command(order, chosen, False, playlist_id) is not None)
        remove = menu.addAction(_tr("Remove"), self.remove_selected)
        set_action_icon(remove, "trash-2")
        remove.setShortcut("Del")
        remove.setEnabled(bool(ids))
        if single:
            menu.addSeparator()
            why = menu.addAction(
                _tr("Why transcoding?"), lambda: self.commandRequested.emit(Target.WHY)
            )
            set_action_icon(why, "cpu")
            why.setVisible(ids[0] == self.model.current_id)
            title = next(e.title for e in self.model.entries if e.item_id == ids[0])
            copy_action = menu.addAction(
                _tr("Copy title"), lambda: QGuiApplication.clipboard().setText(title)
            )
            set_action_icon(copy_action, "copy")
        menu.setToolTipsVisible(True)
        return menu

    def _new_menu(self) -> QMenu:
        if self._menu is not None:
            self._menu.deleteLater()
        self._menu = StyledMenu(self)
        return self._menu

    # ---- Add / File menu actions (spec 5.3; M6.5.4) ----------------------------------------

    def add_files(self) -> None:
        paths = self.dialogs.files()
        if paths:
            self.commandRequested.emit(AddItems(tuple(paths), self.model.playlist_id))

    def add_folder(self, new_playlist: bool = False) -> None:
        """Add a folder to the selected tab; ``new_playlist`` (Library): to a new playlist named
        after the folder."""
        path = self.dialogs.folder()
        if path is not None:
            playlist_id = None if new_playlist else self.model.playlist_id
            if playlist_id is None:
                self._expect_new = True  # the import makes a playlist, selected when it appears
            self.noticeRequested.emit(_tr("Importing {folder}...").format(folder=path.name))
            self.commandRequested.emit(ImportFolder(path, playlist_id, recursive=True))

    def open_m3u(self) -> None:
        """A new playlist named after the file; its tab is selected when it appears."""
        path = self.dialogs.m3u()
        if path is not None:
            self._expect_new = True
            self.commandRequested.emit(ImportM3U(path, None))

    def save_m3u(self, playlist_id: str | None = None) -> None:
        info = playlist_info(self.snapshot, playlist_id or self.selected_id)
        if info is None:
            return
        path = self.dialogs.save_m3u(info.name)
        if path is not None:
            self.commandRequested.emit(ExportM3U(info.playlist_id, path))
