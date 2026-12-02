"""The "Continue" card (desktop spec 5.12; M6.7.2): the one item to continue, from the snapshot.

The candidate (user decision 2026-11-21): the active (last used) playlist's remembered item if it
has one, else the first playlist in list order that has one. ``stopped_at`` 0 is a candidate too.
The card hides while that item plays, is paused or loads (the player bar has it then).
Resume sends ``PlayItem(item_id, resume=True)``: the core starts where ``Play`` would.
"""

from dataclasses import dataclass

from PySide6.QtCore import QCoreApplication, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from chromecastplaylist.core.commands import PlayItem
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.events import PlayerState, PlaylistInfo, QueueEntry, Snapshot
from chromecastplaylist.ui.icons import set_icon
from chromecastplaylist.ui.player import ElidedLabel, format_time
from chromecastplaylist.ui.theme.tokens import SPACING

CARD_HEIGHT = 72
THUMB = (96, 54)
ON_STATES = frozenset(
    {PlayerState.LOADING, PlayerState.BUFFERING, PlayerState.PLAYING, PlayerState.PAUSED}
)


def _tr(text: str) -> str:
    return QCoreApplication.translate("continue_card", text)


@dataclass(frozen=True, slots=True)
class Candidate:
    playlist: PlaylistInfo
    entry: QueueEntry
    stopped_at: float


def candidate(s: Snapshot) -> Candidate | None:
    """The item to continue, or None (nothing remembered, or it is the item on now)."""
    lists = s.playlists.playlists
    ordered = sorted(lists, key=lambda p: p.playlist_id != s.playlists.active_id)  # stable
    for p in ordered:
        if p.remembered_item_id is None:
            continue
        entry = next((e for e in p.entries if e.item_id == p.remembered_item_id), None)
        if entry is None:
            continue
        if s.state in ON_STATES and s.queue.current_item_id == entry.item_id:
            return None
        return Candidate(p, entry, p.stopped_at or 0.0)
    return None


def detail_text(c: Candidate, resume_on: bool) -> str:
    if not resume_on:
        return _tr("Starts from the beginning (resume is off in Settings)")
    duration = c.entry.duration
    if duration:
        text = _tr("Stopped at {at} of {total} - {playlist}")
    else:
        text = _tr("Stopped at {at} - {playlist}")
    return text.format(
        at=format_time(c.stopped_at), total=format_time(duration or 0), playlist=c.playlist.name
    )


class ContinueCard(QFrame):
    """Thumbnail slot, title, "Stopped at ..." line, 2 px progress, [Resume]."""

    commandRequested = Signal(object)  # PlayItem

    def __init__(self) -> None:
        super().__init__()
        self.setProperty("card", "true")
        self.setFixedHeight(CARD_HEIGHT)
        self.item_id: str | None = None
        self.missing = False
        self.held = False  # reconnecting: Resume is off (spec 6, M8.7.2)
        self.thumb = QLabel()
        self.thumb.setFixedSize(*THUMB)
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_icon(self.thumb, "play", "text-secondary")
        self.title = ElidedLabel()  # long file names end in "..." (full text in the tooltip)
        self.title.setProperty("role", "card-title")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail = ElidedLabel()  # a long playlist name ends in "..." (M6.13.2)
        self.detail.setProperty("role", "secondary")
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(2)
        self.resume_button = QPushButton(_tr("Resume"))
        self.resume_button.setProperty("variant", "accent")
        self.resume_button.clicked.connect(self._resume)
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addWidget(self.title)
        text.addWidget(self.detail)
        text.addWidget(self.progress)
        row = QHBoxLayout(self)
        row.setContentsMargins(SPACING["s2"], SPACING["s2"], SPACING["s4"], SPACING["s2"])
        row.setSpacing(SPACING["s3"])
        row.addWidget(self.thumb)
        row.addLayout(text, 1)
        row.addWidget(self.resume_button)
        self.hide()

    def show_candidate(self, c: Candidate | None, resume_on: bool) -> None:
        self.setVisible(c is not None)
        if c is None:
            self.item_id = None
            return
        self.item_id = c.entry.item_id
        detail = detail_text(c, resume_on)
        if c.entry.missing:
            detail = user_text("media_not_found")
        self.title.set_full_text(c.entry.title)
        self.detail.set_full_text(detail)
        duration = c.entry.duration or 0.0
        share = min(c.stopped_at / duration, 1.0) if duration > 0 else 0.0
        self.progress.setValue(round(share * 1000) if resume_on else 0)
        self.missing = c.entry.missing
        self.set_held(self.held)
        self.resume_button.setAccessibleName(_tr("Resume {title}").format(title=c.entry.title))
        self.setAccessibleName(_tr("Continue: {title}").format(title=c.entry.title))

    def set_held(self, held: bool) -> None:
        self.held = held
        self.resume_button.setEnabled(not self.missing and not held)

    def _resume(self) -> None:
        if self.item_id is not None:
            self.commandRequested.emit(PlayItem(self.item_id, resume=True))
