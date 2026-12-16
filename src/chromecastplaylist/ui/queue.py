"""Queue view (desktop spec 4, 5.5; M6.12.5): the active playlist in play order.

The rows are ``QueueState.entries`` (shuffled while shuffle is on) drawn with the Playlist
view's row component. "Up next" names what plays after the current item. While shuffle is on the
grip is hidden and reordering is off: the manual order is edited in the Playlist view. File drops
are not taken here; they go on to the window, which adds them to the selected tab (spec 8).
"""

from functools import partial

from PySide6.QtCore import QCoreApplication, QPoint, Qt, Signal
from PySide6.QtWidgets import QFrame, QLabel, QMenu, QStackedWidget, QVBoxLayout, QWidget

from chromecastplaylist.core.commands import Pause, Play, PlayItem, RemoveItems
from chromecastplaylist.core.events import PlaybackSource, PlayerState, QueueEntry, Snapshot
from chromecastplaylist.core.playlists import RepeatMode
from chromecastplaylist.ui import derived
from chromecastplaylist.ui.icons import set_action_icon, set_icon
from chromecastplaylist.ui.notices import Target
from chromecastplaylist.ui.playlist import (
    PlaylistList,
    PlaylistModel,
    drop_move_command,
    meta_text,
    move_command,
    playlist_info,
    scrolling,
)
from chromecastplaylist.ui.theme.glass import apply_glass_menu
from chromecastplaylist.ui.theme.tokens import SPACING

PLAYING = frozenset({PlayerState.PLAYING, PlayerState.BUFFERING})


def _tr(text: str) -> str:
    return QCoreApplication.translate("queue", text)


def up_next(
    entries: tuple[QueueEntry, ...], current: str | None, repeat: RepeatMode
) -> QueueEntry | None:
    """The entry that plays after ``current`` in play order: the first when nothing is current,
    the same one with repeat one, the first again after the last with repeat all. Missing files
    are passed over, as auto-advance skips them; repeat one names the current item anyway (the
    core does not skip it)."""
    ids = [e.item_id for e in entries]
    if current not in ids:
        return next((e for e in entries if not e.missing), None)
    at = ids.index(current)
    if repeat is RepeatMode.ONE:
        return entries[at]
    after = entries[at + 1 :] + (entries[: at + 1] if repeat is RepeatMode.ALL else ())
    return next((e for e in after if not e.missing), None)


class QueueView(QWidget):
    """The Queue destination: title, "Up next", the rows in play order or the empty state."""

    commandRequested = Signal(object)  # Command | Target

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.snapshot = Snapshot()
        self.shuffled = False
        self._menu: QMenu | None = None

        self.title = QLabel(_tr("Queue"))
        self.title.setProperty("role", "page-title")
        self.meta = QLabel()
        self.meta.setProperty("role", "secondary")
        self.next_label = QLabel()
        self.next_label.setProperty("role", "secondary")
        self.next_label.setTextFormat(Qt.TextFormat.PlainText)

        self.model = PlaylistModel(self)
        self.list = PlaylistList(self.model)
        self.list.accept_files = False
        self.list.setAccessibleName(_tr("Queue items"))
        empty_card = QFrame()
        empty_column = QVBoxLayout(empty_card)
        empty_column.setSpacing(SPACING["s2"])
        empty_column.addStretch(1)
        self.empty_icon = QLabel()
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_icon(self.empty_icon, "layers", "accent-text", 48)
        empty_title = QLabel(_tr("Nothing to play"))
        empty_title.setProperty("role", "card-title")
        empty_hint = QLabel(_tr("Add files to a playlist, then press Play."))
        empty_hint.setProperty("role", "secondary")
        for w in (self.empty_icon, empty_title, empty_hint):
            empty_column.addWidget(w, 0, Qt.AlignmentFlag.AlignHCenter)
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
        column.setContentsMargins(0, SPACING["s2"], 0, 0)
        column.setSpacing(SPACING["s2"])
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(self.title)
        text.addWidget(self.meta)
        column.addLayout(text)
        column.addWidget(self.next_label)
        column.addWidget(self.body, 1)

        self.list.activatedRow.connect(self._play_row)
        self.list.doubleClicked.connect(lambda index: self._play_row(index.row()))
        self.list.removeRequested.connect(self.remove_selected)
        self.list.moveRequested.connect(self.move_selected)
        self.list.itemsDropped.connect(self._items_dropped)
        self.list.customContextMenuRequested.connect(self._list_menu)
        self.list.row_delegate.playClicked.connect(self._play_button)
        self.list.row_delegate.menuClicked.connect(self._open_row_menu)
        self.list.row_delegate.whyClicked.connect(lambda _r: self.commandRequested.emit(Target.WHY))
        self.show_state(self.snapshot)

    # ---- state -----------------------------------------------------------------------------

    def show_state(self, s: Snapshot) -> None:
        self.snapshot = s
        active = s.playlists.active_id
        info = playlist_info(s, active)
        entries = s.queue.entries
        self.shuffled = info.shuffle if info is not None else False
        web_active = s.web_stream.current_source is PlaybackSource.WEB_STREAM
        current = None if web_active else s.queue.current_item_id
        self.model.set_rows(active, entries)
        self.model.set_play(current, s.state, None if web_active else derived.mode(s))
        self.model.set_progress(s.progress)
        shuffled = _tr(" · shuffled") if self.shuffled else ""  # explains the missing grips
        self.meta.setText(meta_text(entries) + shuffled)
        following = up_next(
            entries, s.queue.current_item_id, info.repeat if info else RepeatMode.OFF
        )
        self.next_label.setText(
            _tr("Up next: {title}").format(title=following.title) if following else ""
        )
        self.next_label.setVisible(following is not None)
        self.body.setCurrentWidget(self.list if entries else self.empty)
        # Reorder only in manual order: the queue order is the playlist order then.
        self.list.row_delegate.show_grip = not self.shuffled
        self.list.setDragEnabled(not self.shuffled)
        self.list.viewport().update()
        self.list.update_spinner()

    def set_play_held(self, held: bool) -> None:
        """Row play buttons off while reconnecting (spec 6, M8.7.2)."""
        self.list.row_delegate.play_enabled = not held
        self.list.viewport().update()

    def show_error(self, code: str, item_id: str | None) -> None:
        self.model.set_error(item_id, code)

    def set_narrow(self, narrow: bool) -> None:
        self.list.row_delegate.narrow = narrow
        self.list.viewport().update()

    def selected_ids(self) -> list[str]:
        rows = sorted(i.row() for i in self.list.selectionModel().selectedRows())
        return [self.model.entries[r].item_id for r in rows if r < len(self.model.entries)]

    # ---- intents ---------------------------------------------------------------------------

    def _play_row(self, row: int) -> None:
        """Double-click / Enter; sends nothing while play is held (spec 6, M8.8.2)."""
        if self.list.row_delegate.play_enabled and 0 <= row < len(self.model.entries):
            self.commandRequested.emit(PlayItem(self.model.entries[row].item_id))

    def _play_button(self, row: int) -> None:
        """The current item's button toggles pause; other rows start (spec 5.5)."""
        if 0 <= row < len(self.model.entries) and (
            self.model.entries[row].item_id == self.model.current_id
        ):
            self.commandRequested.emit(Pause() if self.model.state in PLAYING else Play())
        else:
            self._play_row(row)

    def remove_selected(self) -> None:
        ids = self.selected_ids()
        if ids:
            self.commandRequested.emit(RemoveItems(tuple(ids), self.model.playlist_id))

    def move_selected(self, up: bool) -> None:
        if self.shuffled:
            return
        command = move_command(
            self.model.ids(), set(self.selected_ids()), up, self.model.playlist_id
        )
        if command is not None:
            self.commandRequested.emit(command)

    def _items_dropped(self, ids: tuple[str, ...], row: int) -> None:
        if self.shuffled:
            return
        command = drop_move_command(self.model.ids(), ids, row, self.model.playlist_id)
        if command is not None:
            self.commandRequested.emit(command)

    def _list_menu(self, pos: QPoint) -> None:
        index = self.list.indexAt(pos)
        if index.isValid():
            self._open_row_menu(index.row(), self.list.viewport().mapToGlobal(pos))

    def _open_row_menu(self, row: int, global_pos: QPoint) -> None:
        index = self.model.index(row)
        selection = self.list.selectionModel()
        if not selection.isSelected(index):
            self.list.setCurrentIndex(index)
            selection.select(index, selection.SelectionFlag.ClearAndSelect)
        self.row_menu().popup(global_pos)

    def row_menu(self) -> QMenu:
        """Play (one row), Move up, Move down (manual order only), Remove."""
        if self._menu is not None:
            self._menu.deleteLater()
        menu = self._menu = QMenu(self)
        apply_glass_menu(menu)
        ids = self.selected_ids()
        if len(ids) == 1:
            play = menu.addAction(_tr("Play"), lambda: self.commandRequested.emit(PlayItem(ids[0])))
            set_action_icon(play, "play")
            play.setEnabled(self.list.row_delegate.play_enabled)  # held while reconnecting (M8.8.2)
        order, chosen, pid = self.model.ids(), set(ids), self.model.playlist_id
        for label, up, keys, icon_name in (
            (_tr("Move up"), True, "Ctrl+Up", "arrow-up"),
            (_tr("Move down"), False, "Ctrl+Down", "arrow-down"),
        ):
            action = menu.addAction(label, partial(self.move_selected, up))
            set_action_icon(action, icon_name)
            action.setShortcut(keys)
            action.setEnabled(
                not self.shuffled and move_command(order, chosen, up, pid) is not None
            )
            if self.shuffled:
                action.setToolTip(_tr("Turn shuffle off to change the order"))
        remove = menu.addAction(_tr("Remove"), self.remove_selected)
        set_action_icon(remove, "trash-2")
        remove.setShortcut("Del")
        remove.setEnabled(bool(ids))
        menu.setToolTipsVisible(True)
        return menu
