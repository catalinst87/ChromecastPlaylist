"""Library view (desktop spec 4; M6.12.5): every playlist as a card with Open, Rename, Delete
and Save as M3U, plus Add folder... and Open M3U....

The view sends no command itself: it emits :attr:`LibraryView.actionRequested` and the main
window runs the matching Playlist view action (the same dialogs, confirm and inline name editor).
The "Continue" card (spec 5.12, M6.7.2) sits above the playlist cards; the main window runs
its command.
"""

from enum import StrEnum

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.ui.continue_card import ContinueCard, candidate
from chromecastplaylist.ui.icons import set_icon
from chromecastplaylist.ui.playlist import meta_text, scrolling
from chromecastplaylist.ui.theme.tokens import SPACING


class LibraryAction(StrEnum):
    OPEN = "open"
    RENAME = "rename"
    DELETE = "delete"
    SAVE = "save"
    ADD_FOLDER = "add_folder"
    OPEN_M3U = "open_m3u"


def _tr(text: str) -> str:
    return QCoreApplication.translate("library", text)


TITLE_MIN = 160  # a card keeps its buttons on the title's row only while the title gets this


class LibraryCard(QFrame):
    """One playlist: name and meta, then Open, Rename, Delete, Save as M3U. When the row does not
    fit (Beside the list, about 400-500 px) the buttons go under the text in two rows, so they
    never scroll sideways (M6.12.9b)."""

    def __init__(self, name: str, meta: str) -> None:
        super().__init__()
        self.setProperty("card", "true")
        title = QLabel(name)
        title.setProperty("role", "card-title")
        title.setTextFormat(Qt.TextFormat.PlainText)
        # Long names wrap (and clip when one word is too long) instead of widening the card
        # and pushing its buttons out of view.
        title.setWordWrap(True)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title.setToolTip(name)
        info = QLabel(meta)
        info.setProperty("role", "secondary")
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(title)
        text.addWidget(info)
        self.buttons: list[QPushButton] = []
        # Two pairs: side by side they make one row of four, stacked a 2 x 2 block.
        self._pairs = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._pairs.setSpacing(SPACING["s2"])
        self._pair_rows = [QHBoxLayout(), QHBoxLayout()]
        for pair in self._pair_rows:
            pair.setSpacing(SPACING["s2"])
            self._pairs.addLayout(pair)
        self._row = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._row.setContentsMargins(SPACING["s4"], SPACING["s3"], SPACING["s4"], SPACING["s3"])
        self._row.setSpacing(SPACING["s2"])
        self._row.addLayout(text, 1)
        self._row.addLayout(self._pairs)
        self.compact = False

    def add_button(self, button: QPushButton) -> None:
        self._pair_rows[len(self.buttons) // 2].addWidget(button)
        self.buttons.append(button)

    def wide_width(self) -> int:
        """The width the one-row layout needs, with ``TITLE_MIN`` for the name."""
        margins = self._row.contentsMargins()
        buttons = sum(b.sizeHint().width() for b in self.buttons)
        gaps = SPACING["s2"] * len(self.buttons)  # between the buttons and after the text
        return margins.left() + margins.right() + TITLE_MIN + buttons + gaps

    def set_compact(self, compact: bool) -> None:
        if compact == self.compact:
            return
        self.compact = compact
        down, right = QBoxLayout.Direction.TopToBottom, QBoxLayout.Direction.LeftToRight
        self._row.setDirection(down if compact else right)
        self._pairs.setDirection(down if compact else right)


class LibraryView(QWidget):
    """The Library destination: title row with the import buttons, then one card per playlist."""

    actionRequested = Signal(object, object)  # LibraryAction, playlist_id | None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._shown: list[tuple[str, str, str, bool]] | None = None
        self.cards: dict[str, LibraryCard] = {}

        title = QLabel(_tr("Library"))
        title.setProperty("role", "page-title")
        self.add_folder_button = QPushButton(_tr("Add folder..."))
        self.open_m3u_button = QPushButton(_tr("Open M3U..."))
        title_row = QHBoxLayout()
        title_row.setSpacing(SPACING["s2"])
        title_row.addWidget(title, 1)
        title_row.addWidget(self.add_folder_button, 0, Qt.AlignmentFlag.AlignBottom)
        title_row.addWidget(self.open_m3u_button, 0, Qt.AlignmentFlag.AlignBottom)

        # Empty state like the Playlist one: icon, title, hint, buttons (spec 6).
        empty_card = QFrame()
        empty_column = QVBoxLayout(empty_card)
        empty_column.setSpacing(SPACING["s2"])
        empty_column.addStretch(1)
        self.empty_icon = QLabel()
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_icon(self.empty_icon, "folder", "accent-text", 48)
        empty_title = QLabel(_tr("No playlists yet"))
        empty_title.setProperty("role", "card-title")
        empty_hint = QLabel(_tr("Add a folder or open an M3U playlist."))
        empty_hint.setProperty("role", "secondary")
        self.empty_add_folder = QPushButton(_tr("Add folder"))
        self.empty_open_m3u = QPushButton(_tr("Open M3U"))
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.empty_add_folder)
        buttons.addWidget(self.empty_open_m3u)
        buttons.addStretch(1)
        for w in (self.empty_icon, empty_title, empty_hint):
            empty_column.addWidget(w, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_column.addSpacing(SPACING["s2"])
        empty_column.addLayout(buttons)
        empty_column.addStretch(1)
        self.empty = scrolling(empty_card)
        self.card_box = QWidget()
        self.card_column = QVBoxLayout(self.card_box)
        self.card_column.setContentsMargins(0, 0, 0, 0)
        self.card_column.setSpacing(SPACING["s2"])
        self.card_column.addStretch(1)
        self.scroll_area = scrolling(self.card_box)
        # Cards fit the viewport (they reflow), never the other way round: no sideways scroll.
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.viewport().installEventFilter(self)
        # One page at a time keeps the view's minimum height small (Below layout, spec 3.3).
        self.body = QStackedWidget()
        self.body.setObjectName("GlassViewport")
        self.body.setAutoFillBackground(False)
        self.body.addWidget(self.scroll_area)
        self.body.addWidget(self.empty)

        column = QVBoxLayout(self)
        column.setContentsMargins(0, SPACING["s2"], 0, 0)
        column.setSpacing(SPACING["s4"])
        self.continue_card = ContinueCard()
        column.addLayout(title_row)
        column.addWidget(self.continue_card)
        column.addWidget(self.body, 1)

        for button, action in (
            (self.add_folder_button, LibraryAction.ADD_FOLDER),
            (self.empty_add_folder, LibraryAction.ADD_FOLDER),
            (self.open_m3u_button, LibraryAction.OPEN_M3U),
            (self.empty_open_m3u, LibraryAction.OPEN_M3U),
        ):
            button.clicked.connect(lambda _=False, a=action: self.actionRequested.emit(a, None))
        self.show_state(Snapshot())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.scroll_area.viewport() and event.type() is QEvent.Type.Resize:
            self._fit_cards()
        return super().eventFilter(watched, event)

    def _fit_cards(self) -> None:
        """One row per card while it fits the viewport, else the buttons go under the text."""
        width = self.scroll_area.viewport().width()
        for card in self.cards.values():
            card.set_compact(width < card.wide_width())

    def set_play_held(self, held: bool) -> None:
        self.continue_card.set_held(held)

    def show_state(self, s: Snapshot) -> None:
        self.continue_card.show_candidate(candidate(s), s.settings.resume_on_play)
        wanted = [
            (p.playlist_id, p.name, meta_text(p.entries), p.playlist_id == s.playlists.active_id)
            for p in s.playlists.playlists
        ]
        self.body.setCurrentWidget(self.scroll_area if wanted else self.empty)
        if wanted == self._shown:
            return
        self._shown = wanted
        for card in self.cards.values():
            self.card_column.removeWidget(card)
            card.hide()  # removed cards stay drawn until the deferred delete runs
            card.deleteLater()
        self.cards = {}
        for i, (playlist_id, name, meta, active) in enumerate(wanted):
            card = self._card(playlist_id, name, meta, active)
            self.card_column.insertWidget(i, card)
            self.cards[playlist_id] = card
        self._fit_cards()

    def _card(self, playlist_id: str, name: str, meta: str, active: bool) -> LibraryCard:
        card = LibraryCard(name, meta + (_tr(" · playing") if active else ""))
        for action, label in (
            (LibraryAction.OPEN, _tr("Open")),
            (LibraryAction.RENAME, _tr("Rename")),
            (LibraryAction.DELETE, _tr("Delete")),
            (LibraryAction.SAVE, _tr("Save as M3U...")),
        ):
            button = QPushButton(label)
            button.setAccessibleName(f"{label} {name}")
            button.clicked.connect(
                lambda _=False, a=action: self.actionRequested.emit(a, playlist_id)
            )
            card.add_button(button)
        card.setAccessibleName(name)
        return card
