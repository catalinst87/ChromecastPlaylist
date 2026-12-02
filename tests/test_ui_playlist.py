# ruff: noqa: F401, F811
"""Desktop playlist view: rows, model, drag and drop, cards, live row bar (M6.5, M6.12, M7.23)."""

from __future__ import annotations

import dataclasses
import itertools
import os
import random
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import (
    QEvent,
    QLocale,
    QMimeData,
    QModelIndex,
    QPoint,
    QPointF,
    QRect,
    QSettings,
    Qt,
    QUrl,
)
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPixmap,
)
from PySide6.QtTest import QAbstractItemModelTester, QTest
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QMenu,
    QPushButton,
    QStyleOptionViewItem,
    QTabBar,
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
    SetSubtitleDelay,
    SortPlaylist,
)
from chromecastplaylist.core.events import (
    DeviceState,
    DeviceSummary,
    PlanInfo,
    PlayerState,
    PlaylistInfo,
    PlaylistsState,
    PositionChanged,
    Progress,
    QueueEntry,
    QueueState,
    Snapshot,
    TrackState,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.playlists import RepeatMode, SortKey
from chromecastplaylist.core.settings import Theme
from chromecastplaylist.ui import playlist as pl
from chromecastplaylist.ui.bridge import CoreBridge
from chromecastplaylist.ui.derived import SwitchKind, UiMemory
from chromecastplaylist.ui.library import LibraryAction, LibraryCard, LibraryView
from chromecastplaylist.ui.main_window import MainWindow, NowPlayingLayout
from chromecastplaylist.ui.notices import Target
from chromecastplaylist.ui.player import (
    BADGE_ICONS,
    DelayRow,
    ModeBadge,
    signed_seconds,
    step_text,
)
from chromecastplaylist.ui.playlist import (
    DRAG_THRESHOLD,
    ITEMS_MIME,
    PlaylistModel,
    PlaylistView,
    drop_before,
    drop_commands,
    drop_move_command,
    kept_positions,
    m3u_file_name,
    meta_text,
    move_command,
    play_next_command,
    resume_fraction,
    row_description,
    row_rects,
    total_text,
)
from chromecastplaylist.ui.queue import QueueView, up_next
from chromecastplaylist.ui.sidebar import View
from chromecastplaylist.ui.theme import Theme as UiTheme
from chromecastplaylist.ui.theme import apply_theme, color
from chromecastplaylist.ui.tracks import PlanDialog, StylePreview, SubtitleDialog
from helpers.ui import (  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]  # type: ignore[import-not-found]
    SUBS_ON,
    TRACKS,
    Core,
    Dialogs,
    E,
    action,
    bridge,
    click,
    clock,
    core,
    dialogs,
    drop,
    entry,
    ids,
    info,
    make_window,
    plan_info,
    push,  # type: ignore[import-not-found]  # type: ignore[import-not-found]
    select_rows,
    sent,
    stubbed,
    ui_settings,  # type: ignore[import-not-found]
    urls,
    view,
    window,
    with_tracks,  # type: ignore[import-not-found]
)
from helpers.ui import (
    playlist_got as got,
)
from helpers.ui import (
    playlist_snap as snap,
)
from helpers.ui import snap as player_snap
from helpers.ui import theme_switch as themed

pytestmark = pytest.mark.gui

# PySide marks every QDragEnterEvent/QDragMoveEvent constructor deprecated; no other exists.
# Applied to each M6.12 test (it was that file's module mark).
qdrag_deprecated = pytest.mark.filterwarnings(
    "ignore:Function.*QDrag.*deprecated:DeprecationWarning"
)


# ----------------------------------------------------------------------
# M6.5: Playlist view. Row model diff signals, delegate, drag and drop, context menu,
# multi-select, tabs, title-row actions, and the Add / File menu actions with stubbed dialogs.


# ---- pure helpers --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("durations", "expected"),
    [
        ([], ""),
        ([None], ""),
        ([600.0, 970.0], "26m 10s"),
        ([3600.0 * 4, 26 * 60.0 + 59], "4h 26m"),
        ([60.0, None], "1m 00s+"),
        ([3600.0], "1h 00m"),
    ],
)
def test_total_text(durations: list[float | None], expected: str) -> None:
    entries = [QueueEntry(f"i{i}", "t", d) for i, d in enumerate(durations)]
    assert total_text(entries) == expected


def test_meta_text() -> None:
    assert meta_text([]) == "0 items"
    assert meta_text([QueueEntry("a", "t", 61.0)]) == "1 item · 1m 01s"
    assert meta_text([QueueEntry("a", "t"), QueueEntry("b", "t")]) == "2 items"


def test_drop_commands_split_files_folders_and_m3u(tmp_path: Path) -> None:
    folder = tmp_path / "Season 1"
    folder.mkdir()
    a, b = tmp_path / "a.mkv", tmp_path / "b.mp4"
    m3u = tmp_path / "list.M3U8"
    assert drop_commands([a, folder, b, m3u], "p1", "i2") == [
        AddItems((a, b), "p1", "i2"),
        ImportFolder(folder, "p1"),
        ImportM3U(m3u, "p1"),
    ]
    assert drop_commands([folder], None, "i2") == [ImportFolder(folder, None)]
    assert drop_commands([], "p1", None) == []


@pytest.mark.parametrize(
    ("selected", "up", "expected"),
    [
        ({"b"}, True, (("b",), "a")),
        ({"a"}, True, None),
        ({"b", "c"}, True, (("b", "c"), "a")),
        ({"b"}, False, (("b",), "d")),
        ({"c"}, False, (("c",), None)),  # two below is past the end
        ({"d"}, False, None),
        ({"a", "c"}, False, (("a", "c"), None)),
        (set(), True, None),
    ],
)
def test_move_command(selected: set[str], up: bool, expected: Any) -> None:
    command = move_command(["a", "b", "c", "d"], selected, up, "p1")
    if expected is None:
        assert command is None
    else:
        assert command == MoveItems(expected[0], expected[1], "p1")


def test_play_next_command_rules() -> None:
    p = info()
    s = snap(p, current="i0")
    assert play_next_command(s, "p1", ["i2"]) == MoveItems(("i2",), "i1", "p1")
    assert play_next_command(s, "p1", ["i1"]) == MoveItems(("i1",), "i2", "p1")  # no-op is fine
    assert play_next_command(s, "p1", ["i0"]) is None  # only the current item
    assert play_next_command(s, "p1", ["i0", "i2"]) == MoveItems(("i2",), "i1", "p1")
    assert play_next_command(snap(p, current=None), "p1", ["i2"]) == MoveItems(("i2",), "i0", "p1")
    shuffled = info(shuffle=True)
    assert play_next_command(snap(shuffled, current="i0"), "p1", ["i2"]) is None
    other = info("p2")
    assert play_next_command(snap(p, other, current="i0"), "p2", ["i2"]) is None  # not active
    last = snap(p, current="i2")
    assert play_next_command(last, "p1", ["i0"]) == MoveItems(("i0",), None, "p1")


def test_drop_before() -> None:
    order = ["a", "b", "c"]
    assert drop_before(order, 0) == "a"
    assert drop_before(order, 3) is None
    assert drop_before(order, 1, {"b"}) == "c"
    assert drop_before(order, -5) == "a"


def test_kept_positions_is_a_longest_increasing_subsequence() -> None:
    rng = random.Random(7)  # noqa: S311
    for _ in range(200):
        values = list(range(rng.randint(0, 30)))
        rng.shuffle(values)
        kept = sorted(kept_positions(values))
        picked = [values[i] for i in kept]
        assert picked == sorted(picked)
        best = [1] * len(values)  # O(n^2) reference length
        for i in range(len(values)):
            for j in range(i):
                if values[j] < values[i]:
                    best[i] = max(best[i], best[j] + 1)
        assert len(kept) == max(best, default=0)


def test_m3u_file_name() -> None:
    assert m3u_file_name("Anime") == "Anime.m3u8"
    assert m3u_file_name("a/b\\c") == "a_b_c.m3u8"
    assert m3u_file_name("..") == "playlist.m3u8"
    assert m3u_file_name("x\ny") == "x_y.m3u8"


def test_resume_fraction() -> None:
    assert resume_fraction(QueueEntry("a", "t", 100.0, resume_position=25.0)) == 0.25
    assert resume_fraction(QueueEntry("a", "t", 100.0, resume_position=25.0, watched=True)) == 0
    assert resume_fraction(QueueEntry("a", "t", None, resume_position=25.0)) == 0
    assert resume_fraction(QueueEntry("a", "t", 10.0, resume_position=50.0)) == 1.0


# ---- model (M6.5.1) ------------------------------------------------------------------------


def record(qtbot: Any, model: PlaylistModel) -> list[tuple[str, tuple[Any, ...]]]:
    log: list[tuple[str, tuple[Any, ...]]] = []
    model.rowsInserted.connect(lambda _p, a, b: log.append(("insert", (a, b))))
    model.rowsRemoved.connect(lambda _p, a, b: log.append(("remove", (a, b))))
    model.rowsMoved.connect(lambda _p, a, b, _d, d: log.append(("move", (a, b, d))))
    model.dataChanged.connect(lambda a, b, _r=(): log.append(("data", (a.row(), b.row()))))
    model.modelReset.connect(lambda: log.append(("reset", ())))
    model.layoutChanged.connect(lambda *_: log.append(("layout", ())))
    return log


def test_model_insert_remove_move_and_change_signals(qtbot: Any) -> None:
    model = PlaylistModel()
    QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Fatal)
    model.set_rows("p1", E("a", "b", "c"))
    log = record(qtbot, model)
    model.set_rows("p1", E("a", "x", "y", "b", "c"))
    assert log == [("insert", (1, 2))]
    log.clear()
    model.set_rows("p1", E("a", "c"))
    assert log == [("remove", (1, 3))]
    log.clear()
    model.set_rows("p1", E("c", "a"))
    assert [k for k, _ in log] == ["move"] and ids(model) == ["c", "a"]
    log.clear()
    changed = [QueueEntry("c", "C", 12.0), QueueEntry("a", "A")]
    model.set_rows("p1", changed)
    assert log == [("data", (0, 0))]
    log.clear()
    model.set_rows("p2", E("q"))
    assert log == [("reset", ())]


def test_model_moving_first_to_end_is_one_move(qtbot: Any) -> None:
    model = PlaylistModel()
    names = [f"n{i}" for i in range(50)]
    model.set_rows("p1", E(*names))
    log = record(qtbot, model)
    model.set_rows("p1", E(*names[1:], names[0]))
    assert log == [("move", (0, 0, 50))]


def test_model_big_reorder_is_one_layout_change_and_keeps_selection(qtbot: Any) -> None:
    model = PlaylistModel()
    names = [f"n{i:03d}" for i in range(300)]
    model.set_rows("p1", E(*names))
    persistent = [pl.QPersistentModelIndex(model.index(5))]
    log = record(qtbot, model)
    model.set_rows("p1", E(*reversed(names)))
    assert log == [("layout", ())]
    assert persistent[0].row() == 294 and ids(model) == list(reversed(names))


def test_model_random_diffs_end_in_the_new_order(qtbot: Any) -> None:
    rng = random.Random(11)  # noqa: S311
    model = PlaylistModel()
    QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Fatal)
    pool = [f"x{i}" for i in range(40)]
    for _ in range(150):
        names = rng.sample(pool, rng.randint(0, 25))
        model.set_rows("p1", E(*names))
        assert ids(model) == names


def test_model_selection_survives_an_insert(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(snap(info()))
    select_rows(view, 1)
    bigger = PlaylistInfo("p1", "My Playlist", (entry(9), *info().entries))
    view.show_state(snap(bigger))
    assert view.selected_ids() == ["i1"]


def test_model_roles_and_flags() -> None:
    model = PlaylistModel()
    e = QueueEntry("a", "Pilot", 61.0, watched=True, mode=PlayMode.REMUX)
    model.set_rows("p1", [e])
    model.set_play("a", PlayerState.PLAYING, PlayMode.VIDEO_TRANSCODE)
    index = model.index(0)
    assert index.data() == "Pilot"
    assert index.data(Qt.ItemDataRole.AccessibleTextRole) == (
        "Pilot, 1:01, playing, Transcode, watched"
    )
    assert model.flags(index) & Qt.ItemFlag.ItemIsDragEnabled
    assert not model.flags(index) & Qt.ItemFlag.ItemIsDropEnabled
    assert model.flags(QModelIndex()) & Qt.ItemFlag.ItemIsDropEnabled
    model.set_play(None, PlayerState.IDLE, None)
    assert index.data(Qt.ItemDataRole.AccessibleTextRole) == "Pilot, 1:01, Remux, watched"
    missing = QueueEntry("b", "Gone", missing=True)
    model.set_rows("p1", [missing])
    model.set_error("b", "media_not_found")
    text = model.index(0).data(Qt.ItemDataRole.ToolTipRole)
    assert "file not found" in text and "The file was not found." in text


def test_mime_round_trip_and_foreign_items_are_refused() -> None:
    model = PlaylistModel()
    model.set_rows("p1", E("a", "b", "c"))
    mime = model.mimeData([model.index(2), model.index(0)])
    assert model.parse_items(mime) == ("a", "c")
    other = PlaylistModel()
    other.set_rows("p2", E("a", "b", "c"))
    assert other.parse_items(mime) is None  # another playlist
    bad = QMimeData()
    bad.setData(ITEMS_MIME, b"{not json")
    assert model.parse_items(bad) is None
    bad.setData(ITEMS_MIME, b'{"playlist": "p1", "items": ["zz"]}')
    assert model.parse_items(bad) is None
    bad.setData(ITEMS_MIME, b'{"playlist": "p1", "items": ["a", "a"]}')
    assert model.parse_items(bad) is None


def test_error_mark_clears_when_the_item_plays() -> None:
    model = PlaylistModel()
    model.set_rows("p1", E("a", "b"))
    model.set_error("b", "media_unreadable")
    assert model.error_of(model.entries[1]) == "media_unreadable"
    model.set_play("a", PlayerState.PLAYING, None)
    assert model.error is not None
    model.set_play("b", PlayerState.LOADING, None)
    assert model.error is None


# ---- delegate (M6.5.1) ---------------------------------------------------------------------


def test_delegate_paints_every_row_state(qtbot: Any, view: PlaylistView) -> None:
    rows = (
        QueueEntry("i0", "Current", 100.0, resume_position=30.0, audio_language="fre"),
        QueueEntry("i1", "Watched", 50.0, watched=True, subtitle_language="eng"),
        QueueEntry("i2", "Missing " * 40, missing=True, mode=PlayMode.AUDIO_TRANSCODE),
        QueueEntry("i3", "Plain", 3700.0, mode=PlayMode.DIRECT),
    )
    p = PlaylistInfo("p1", "My Playlist", rows)
    for state in (PlayerState.LOADING, PlayerState.PLAYING, PlayerState.PAUSED):
        view.show_state(snap(p, current="i0", state=state, mode=PlayMode.REMUX))
        view.show_error("media_unreadable", "i3")
        select_rows(view, 1)
        for narrow in (False, True):
            view.set_narrow(narrow)
            for select_mode in (False, True):
                view.set_select_mode(select_mode)
                image = view.list.viewport().grab()
                assert not image.isNull()
    view.resize(420, 400)  # narrow rows drop the badges, the title stays
    assert not view.list.viewport().grab().isNull()


def test_delegate_badges() -> None:
    d = pl.RowDelegate()
    e = QueueEntry("a", "t", audio_language="fre", subtitle_language="en")
    assert d.badges(e, PlayMode.DIRECT) == [("Direct", "zap"), ("A FRE", None), ("S EN", None)]
    assert d.badges(QueueEntry("b", "t"), None) == []
    d.narrow = True
    assert d.badges(QueueEntry("b", "t"), PlayMode.VIDEO_TRANSCODE) == [("", "cpu")]


def test_row_play_button_plays_or_toggles_pause(
    qtbot: Any, view: PlaylistView, got: list[Any]
) -> None:
    view.show_state(snap(info(), current="i0", state=PlayerState.PLAYING))
    rect = view.list.visualRect(view.model.index(2))
    click(view, row_rects(rect).play.center())
    rect0 = view.list.visualRect(view.model.index(0))
    click(view, row_rects(rect0).play.center())
    view.show_state(snap(info(), current="i0", state=PlayerState.PAUSED))
    click(view, row_rects(rect0).play.center())
    assert got == [PlayItem("i2"), Pause(), Play()]


def test_row_more_button_opens_the_menu_for_that_row(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(snap(info()))
    rect = view.list.visualRect(view.model.index(1))
    with qtbot.waitSignal(view.list.row_delegate.menuClicked):
        click(view, row_rects(rect).more.center())
    assert view.selected_ids() == ["i1"]
    assert view._menu is not None
    view._menu.close()


# ---- drag and drop, menu, keys, multi-select (M6.5.2) --------------------------------------


def test_file_drop_between_rows_adds_before_that_row(
    tmp_path: Path, view: PlaylistView, got: list[Any]
) -> None:
    view.show_state(snap(info()))
    rect = view.list.visualRect(view.model.index(1))
    above_middle = QPoint(rect.center().x(), rect.top() + 3)
    a = tmp_path / "new.mkv"
    event = drop(view, view.list, above_middle, urls(a))
    assert got == [AddItems((a,), "p1", "i1")]
    assert event.dropAction() == Qt.DropAction.CopyAction  # the file manager keeps its file
    got.clear()
    below_last = QPoint(rect.center().x(), view.list.viewport().height() - 2)
    drop(view, view.list, below_last, urls(a))
    assert got == [AddItems((a,), "p1", None)]


def test_folder_and_m3u_drops_import_and_toast(
    qtbot: Any, tmp_path: Path, view: PlaylistView, got: list[Any]
) -> None:
    view.show_state(snap(info()))
    folder = tmp_path / "Show"
    folder.mkdir()
    m3u = tmp_path / "x.m3u"
    with qtbot.waitSignal(view.noticeRequested) as notice:
        drop(view, view.list, QPoint(10, 10), urls(folder, m3u))
    assert notice.args == ["Importing Show..."]
    assert got == [ImportFolder(folder, "p1"), ImportM3U(m3u, "p1")]


def test_drop_on_the_empty_state_appends(
    tmp_path: Path, view: PlaylistView, got: list[Any]
) -> None:
    view.show_state(snap(info(n=0)))
    assert view.body.currentWidget() is view.empty
    a = tmp_path / "a.mkv"
    drop(view, view, QPoint(50, 200), urls(a))
    assert got == [AddItems((a,), "p1", None)]


def test_non_file_urls_are_ignored(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    mime = QMimeData()
    mime.setUrls([QUrl("https://example.com/a.mkv")])
    drop(view, view.list, QPoint(10, 10), mime)
    mime = QMimeData()
    mime.setText("hello")
    drop(view, view.list, QPoint(10, 10), mime)
    assert got == []


@pytest.mark.parametrize(
    ("moved", "row", "expected"),
    [
        (("i0",), 3, MoveItems(("i0",), None, "p1")),
        (("i2",), 0, MoveItems(("i2",), "i0", "p1")),
        (("i0", "i2"), 2, MoveItems(("i0", "i2"), None, "p1")),  # block keeps its order
        (("i1",), 1, None),  # dropped where it is
        (("i1",), 2, None),
        (("i0", "i1"), 0, None),
    ],
)
def test_internal_drop_sends_one_move(
    view: PlaylistView, got: list[Any], moved: tuple[str, ...], row: int, expected: Any
) -> None:
    view.show_state(snap(info()))
    view.list.itemsDropped.emit(moved, row)
    assert got == ([] if expected is None else [expected])


def test_drop_row_from_position(view: PlaylistView) -> None:
    view.show_state(snap(info()))
    rect = view.list.visualRect(view.model.index(1))
    assert view.list.row_at(QPoint(10, rect.top() + 2)) == 1
    assert view.list.row_at(QPoint(10, rect.bottom() - 2)) == 2
    assert view.list.row_at(QPoint(10, view.list.viewport().height() - 1)) == 3
    view.list._set_line(1)
    assert not view.list.viewport().grab().isNull()  # insertion line painted
    view.list._set_line(None)


def test_keys_play_remove_and_move(qtbot: Any, view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    view.list.setFocus()
    view.list.setCurrentIndex(view.model.index(1))
    select_rows(view, 1)
    qtbot.keyClick(view.list, Qt.Key.Key_Return)
    qtbot.keyClick(view.list, Qt.Key.Key_Delete)
    qtbot.keyClick(view.list, Qt.Key.Key_Up, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(view.list, Qt.Key.Key_Down, Qt.KeyboardModifier.ControlModifier)
    assert got == [
        PlayItem("i1"),
        RemoveItems(("i1",), "p1"),
        MoveItems(("i1",), "i0", "p1"),
        MoveItems(("i1",), None, "p1"),
    ]


def test_double_click_plays(qtbot: Any, view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    view.list.doubleClicked.emit(view.model.index(2))
    assert got == [PlayItem("i2")]


def test_context_menu_single_and_multi(qtbot: Any, view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info(), current="i0", state=PlayerState.PLAYING))
    select_rows(view, 2)
    menu = view.row_menu()
    texts = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert texts == [
        "Play",
        "Play next",
        "Move up",
        "Move down",
        "Remove",
        "Why transcoding?",
        "Copy title",
    ]
    assert not action(menu, "Why transcoding?").isVisible()  # not the current item
    assert not action(menu, "Move down").isEnabled()
    action(menu, "Play").trigger()
    action(menu, "Play next").trigger()
    action(menu, "Move up").trigger()
    action(menu, "Remove").trigger()
    action(menu, "Copy title").trigger()
    assert QGuiApplication.clipboard().text() == "Episode 2"
    assert got == [
        PlayItem("i2"),
        MoveItems(("i2",), "i1", "p1"),
        MoveItems(("i2",), "i1", "p1"),
        RemoveItems(("i2",), "p1"),
    ]
    select_rows(view, 0, 2)
    texts = [a.text() for a in view.row_menu().actions() if not a.isSeparator()]
    assert texts == ["Play next", "Move up", "Move down", "Remove"]
    select_rows(view, 0)
    assert action(view.row_menu(), "Why transcoding?").isVisible()


def test_play_next_disabled_while_shuffled(view: PlaylistView) -> None:
    view.show_state(snap(info(shuffle=True), current="i0"))
    select_rows(view, 2)
    play_next = action(view.row_menu(), "Play next")
    assert not play_next.isEnabled()
    assert play_next.toolTip() == "Turn shuffle off to choose what plays next"


def test_right_click_outside_selection_selects_that_row(view: PlaylistView) -> None:
    view.show_state(snap(info()))
    select_rows(view, 0, 1)
    rect = view.list.visualRect(view.model.index(2))
    view._list_menu(rect.center())
    assert view.selected_ids() == ["i2"]
    select_rows(view, 0, 1)
    view._list_menu(view.list.visualRect(view.model.index(1)).center())
    assert view.selected_ids() == ["i0", "i1"]  # inside the selection: kept
    assert view._menu is not None
    view._menu.close()


def test_select_mode_bar(qtbot: Any, view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info(), current="i0"))
    view.select_button.click()
    assert view.selection_bar.isVisible() and view.list.row_delegate.select_mode
    assert view.list.selectionMode() is view.list.SelectionMode.MultiSelection
    select_rows(view, 1, 2)
    assert view.selection_count.text() == "2 selected"
    assert view.bar_up.isEnabled() and not view.bar_down.isEnabled()
    view.bar_play_next.click()
    view.bar_up.click()
    view.bar_remove.click()
    assert got == [
        MoveItems(("i1", "i2"), None, "p1"),
        MoveItems(("i1", "i2"), "i0", "p1"),
        RemoveItems(("i1", "i2"), "p1"),
    ]
    view.bar_done.click()
    assert not view.selection_bar.isVisible() and not view.select_button.isChecked()
    assert view.selected_ids() == []
    assert view.list.selectionMode() is view.list.SelectionMode.ExtendedSelection


# ---- playlist switcher and title row (M6.5.3, M11.27) ----------------------------------------


def menu_action(view: PlaylistView, label: str) -> Any:
    """The switcher menu action whose text before the tab is ``label`` (menu rebuilt first)."""
    view.fill_switcher_menu()
    return next(a for a in view.switcher_menu.actions() if a.text().split("\t")[0] == label)


def playlist_rows(view: PlaylistView) -> list[Any]:
    view.fill_switcher_menu()
    return [a for a in view.switcher_menu.actions() if a.isCheckable()]


def test_switcher_with_one_playlist(view: PlaylistView) -> None:
    view.show_state(snap(info()))
    assert view.findChildren(QTabBar) == []
    assert view.switcher.full_text == "My Playlist" and view.meta.text() == "3 items"
    assert view.switcher.toolTip() == "My Playlist"
    assert view.switcher.accessibleName() == "Playlist: My Playlist, choose playlist"
    assert view.switcher.accessibleDescription() == ""
    assert view.switcher.objectName() == "PlaylistSwitcher"
    assert view.switcher.menu() is view.switcher_menu


def test_switcher_with_no_playlists(view: PlaylistView) -> None:
    view.show_state(snap())
    assert view.switcher.full_text == "Playlist" and view.switcher.isEnabled()
    assert view.switcher.accessibleName() == "Choose playlist"
    view.fill_switcher_menu()
    actions = view.switcher_menu.actions()
    assert [a.text().split("\t")[0] for a in actions] == [
        "New playlist",
        "Rename...",
        "Save as M3U...",
        "Delete...",
    ]
    assert [a.isEnabled() for a in actions] == [True, False, False, False]
    assert view.meta.text() == "0 items"


def test_switcher_with_three_playlists_and_the_meta_position(view: PlaylistView) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime"), info("p3", 0, "Kids"), active="p2"))
    assert view.selected_id == "p2"  # first render: the active playlist
    assert view.meta.text() == "1 item \u00b7 playlist 2 of 3"
    assert view.switcher.accessibleDescription() == "Playlist 2 of 3"
    rows = playlist_rows(view)
    assert [a.text() for a in rows] == ["My Playlist\t3 items", "Anime\t1 item", "Kids\t0 items"]
    assert [a.isChecked() for a in rows] == [False, True, False]
    assert rows[1].font().weight() == QFont.Weight.DemiBold
    assert rows[0].font().weight() != QFont.Weight.DemiBold
    assert rows[1].property("ccIconName") == "volume-2"  # playing and shown
    assert rows[0].property("ccIconName") is None
    assert [a.toolTip() for a in rows] == ["My Playlist", "Anime", "Kids"]
    assert view.switcher_menu.maximumWidth() == 480
    assert view.switcher_menu.toolTipsVisible()
    delete = menu_action(view, "Delete...")
    assert delete.property("danger") is True
    assert menu_action(view, "New playlist").text() == "New playlist\tCtrl+T"
    assert menu_action(view, "Rename...").text() == "Rename...\tF2"


def test_choosing_a_menu_row_switches_without_a_command(
    view: PlaylistView, got: list[Any], ui_settings: QSettings
) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime"), active="p2"))
    playlist_rows(view)[0].trigger()
    assert view.selected_id == "p1" and view.model.playlist_id == "p1"
    assert view.switcher.full_text == "My Playlist"
    assert view.meta.text() == "3 items \u00b7 playlist 1 of 2"
    assert ui_settings.value("playlist/selected") == "p1"
    assert got == []
    assert [a.isChecked() for a in playlist_rows(view)] == [True, False]


def test_ctrl_tab_cycles_and_wraps(view: PlaylistView) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime"), info("p3", 0, "Kids")))
    assert view.selected_id == "p1"
    view.cycle_tab(1)
    assert view.selected_id == "p2"
    view.cycle_tab(1)
    view.cycle_tab(1)
    assert view.selected_id == "p1"  # wrapped
    view.cycle_tab(-1)
    assert view.selected_id == "p3" and view.switcher.full_text == "Kids"
    view.show_state(snap(info()))
    view.cycle_tab(1)
    assert view.selected_id == "p1"  # one playlist: nothing


def test_long_name_elides_at_the_end_without_widening(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(snap(info(name="Short")))
    before = view.minimumSizeHint().width()
    name = "Supergirl.2026.720p.WEBRip.DD+5.1.x264-playHD" * 3
    view.show_state(snap(info(name=name)))
    assert view.minimumSizeHint().width() == before
    view.resize(500, 500)
    qtbot.waitUntil(lambda: view.switcher.text() != name)
    shown = view.switcher.text()
    assert shown.endswith("\u2026") and name.startswith(shown[:-1])
    assert view.switcher.toolTip() == name
    assert view.switcher.width() <= 500


def test_switcher_hugs_a_short_name(view: PlaylistView) -> None:
    view.show_state(snap(info(name="Kids")))
    QApplication.processEvents()
    assert view.switcher.text() == "Kids"
    assert view.switcher.width() < 300  # chevron right after the text, not at the far end


def test_menu_elides_long_names(view: PlaylistView) -> None:
    name = "Supergirl.2026.720p.WEBRip.DD+5.1.x264-playHD" * 3
    view.show_state(snap(info(name=name), info("p2", 1, "Anime")))
    row = playlist_rows(view)[0]
    shown = row.text().split("\t")[0]
    assert shown != name and shown.endswith("\u2026")
    assert row.toolTip() == name


def test_title_row_does_not_move_when_a_second_playlist_arrives(view: PlaylistView) -> None:
    view.show_state(snap(info()))
    QApplication.processEvents()
    before = (view.switcher.geometry(), view.meta.geometry(), view.body.geometry())
    view.show_state(snap(info(), info("p2", 1, "Anime")))
    QApplication.processEvents()
    after = (view.switcher.geometry(), view.meta.geometry(), view.body.geometry())
    assert [g.y() for g in before] == [g.y() for g in after]
    assert before[0].height() == after[0].height()


def test_selected_tab_is_restored(qtbot: Any, ui_settings: QSettings, dialogs: Dialogs) -> None:
    ui_settings.setValue("playlist/selected", "p2")
    v = PlaylistView(ui_settings, dialogs)  # type: ignore[arg-type]
    qtbot.addWidget(v)
    v.show_state(snap(info(), info("p2", 1, "Anime")))
    assert v.selected_id == "p2"
    v.show_state(snap(info()))  # p2 deleted
    assert v.selected_id == "p1"


def test_current_row_only_in_the_active_playlist(view: PlaylistView) -> None:
    view.show_state(snap(info(), info("p2"), active="p2", current="i0"))
    assert view.model.current_id == "i0"
    view.choose_playlist("p1")
    assert view.model.current_id is None


def test_create_playlist_inline(qtbot: Any, view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    menu_action(view, "New playlist").trigger()
    assert view.name_editor.isVisible() and not view.switcher.isVisible()
    assert view.name_editor.hasFocus() and view.name_editor.height() == view.switcher.height()
    view.name_editor.setText("   ")
    qtbot.keyClick(view.name_editor, Qt.Key.Key_Return)
    assert got == [] and view.name_editor.property("invalid") == "true"
    view.name_editor.setText("")
    qtbot.keyClicks(view.name_editor, "Films")
    assert view.name_editor.property("invalid") == "false"
    qtbot.keyClick(view.name_editor, Qt.Key.Key_Return)
    assert got == [CreatePlaylist("Films")]
    assert view.name_editor.isVisible()  # until the core shows it
    view.show_state(snap(info(), info("p9", 0, "Films")))
    assert view.selected_id == "p9" and not view.name_editor.isVisible()
    assert view.switcher.isVisible() and view.switcher.hasFocus()
    assert view.switcher.full_text == "Films"
    assert view.body.currentWidget() is view.empty


def test_create_rejected_by_the_core_keeps_the_editor(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    view.start_create()
    view.name_editor.setText("Films")
    view.name_editor.returnPressed.emit()
    view.show_error("playlist_name_invalid", None)
    view.show_state(snap(info(), info("p7", 0, "From the web")))  # not ours
    assert view.name_editor.isVisible() and view.selected_id == "p1"


def test_escape_cancels_the_editor(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(snap(info()))
    view.start_create()
    qtbot.keyClick(view.name_editor, Qt.Key.Key_Escape)
    assert not view.name_editor.isVisible() and view.switcher.isVisible()
    assert view.switcher.hasFocus()
    assert view.cancel_edit() is False


def test_rename_and_delete_from_the_switcher_menu(
    view: PlaylistView, got: list[Any], dialogs: Dialogs
) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime")))
    view.choose_playlist("p2")
    menu_action(view, "Rename...").trigger()
    assert view.name_editor.text() == "Anime" and view.name_editor.selectedText() == "Anime"
    view.name_editor.setText("Anime 2")
    view.name_editor.returnPressed.emit()
    assert got == [RenamePlaylist("p2", "Anime 2")]
    view.show_state(snap(info(), info("p2", 1, "Anime 2")))
    assert not view.name_editor.isVisible() and view.switcher.hasFocus()
    assert view.switcher.full_text == "Anime 2"
    got.clear()
    dialogs.confirm_result = False
    menu_action(view, "Delete...").trigger()
    assert got == []
    dialogs.confirm_result = True
    menu_action(view, "Delete...").trigger()
    assert got == [DeletePlaylist("p2")]
    assert ("confirm", "Delete playlist Anime 2? The files stay on disk.") in dialogs.calls


def test_save_as_m3u_from_the_switcher_menu(
    view: PlaylistView, got: list[Any], dialogs: Dialogs, tmp_path: Path
) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime")))
    view.choose_playlist("p2")
    dialogs.save_result = tmp_path / "a.m3u8"
    menu_action(view, "Save as M3U...").trigger()
    assert got == [ExportM3U("p2", tmp_path / "a.m3u8")]


def test_f2_renames_the_shown_playlist(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime")))
    view.choose_playlist("p2")
    view.list.setFocus()
    qtbot.keyClick(view.list, Qt.Key.Key_F2)
    assert view.name_editor.isVisible() and view.name_editor.text() == "Anime"
    qtbot.keyClick(view.name_editor, Qt.Key.Key_F2)  # in the field: no restart
    assert view.name_editor.text() == "Anime"
    qtbot.keyClick(view.name_editor, Qt.Key.Key_Escape)
    assert view.switcher.hasFocus()


def test_f2_with_no_playlists_does_nothing(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(snap())
    view.switcher.setFocus()
    qtbot.keyClick(view.switcher, Qt.Key.Key_F2)
    assert not view.name_editor.isVisible()


# ---- playlist switcher: break-it checks (M11.27 tester) --------------------------------------


@pytest.mark.parametrize("style_name", ["DEFAULT", "GLASS"])
def test_window_minimum_width_ignores_a_200_character_name(
    qtbot: Any, make_window: Any, themed: Any, qapp: QApplication, style_name: str
) -> None:
    from chromecastplaylist.core.settings import Theme, UiStyle

    apply_theme(qapp, Theme.DARK, UiStyle[style_name])
    window = make_window()
    view = window.playlist_view
    window.bridge.snapshot = snap(info(name="Short"), info("p2", 1, "Anime"))
    window._render_all()
    QApplication.processEvents()
    before = window.minimumSizeHint().width()
    name = ("Supergirl.2026.720p.WEBRip.DD+5.1.x264-playHD." * 5)[:200]
    window.bridge.snapshot = snap(info(name=name), info("p2", 1, "Anime"))
    window._render_all()
    QApplication.processEvents()
    assert window.minimumSizeHint().width() == before
    for width in (window.minimumSizeHint().width(), 1100):
        window.resize(width, 700)
        qtbot.waitUntil(lambda w=width: window.width() == w, timeout=3000)
        QApplication.processEvents()
        shown = view.switcher.text()
        assert shown.endswith("…") and name.startswith(shown[:-1])
        # the chevron sits 10 px inside the button's right edge, right after the elided text
        chevron = view.switcher.chevron.geometry()
        assert chevron.right() == view.switcher.width() - 11
        text_end = 9 + view.switcher.fontMetrics().horizontalAdvance(shown)
        assert 0 <= chevron.left() - text_end <= 36
        # the switcher never spills over the title-row actions
        right = view.switcher.mapTo(view, QPoint(view.switcher.width(), 0)).x()
        assert right <= view.shuffle_button.mapTo(view, QPoint(0, 0)).x()


def test_menu_row_of_a_playlist_deleted_while_open_does_nothing(
    view: PlaylistView, got: list[Any], dialogs: Dialogs
) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime"), info("p3", 0, "Kids")))
    view.choose_playlist("p3")
    delete = menu_action(view, "Delete...")
    rows = [a for a in view.switcher_menu.actions() if a.isCheckable()]
    view.show_state(snap(info(), info("p2", 1, "Anime")))  # p3 deleted from the web
    assert view.selected_id == "p1"
    rows[2].trigger()  # the stale "Kids" row
    assert view.selected_id == "p1" and got == []
    rows[1].trigger()
    assert view.selected_id == "p2"
    dialogs.confirm_result = True
    delete.trigger()  # acts on the shown playlist at trigger time
    assert got == [DeletePlaylist("p2")]


def test_menu_refills_do_not_leak_actions(view: PlaylistView) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime"), info("p3", 0, "Kids")))
    for _ in range(20):
        view.fill_switcher_menu()
    QApplication.processEvents()
    assert len(view.switcher_group.actions()) == 3
    assert len(view.switcher_menu.actions()) == 3 + 1 + 4
    assert sum(a.isChecked() for a in view.switcher_group.actions()) == 1


@pytest.mark.parametrize("style_name", ["DEFAULT", "GLASS"])
def test_shown_menu_is_at_most_480_wide(
    qtbot: Any, view: PlaylistView, themed: Any, qapp: QApplication, style_name: str
) -> None:
    from chromecastplaylist.core.settings import Theme, UiStyle

    apply_theme(qapp, Theme.LIGHT, UiStyle[style_name])
    long = "Andor.S02.COMPLETE.1080p.DSNP.WEB-DL.DDP5.1.Atmos.H.264-FLUX" * 3
    many = tuple(info(f"p{i}", 120, long + str(i)) for i in range(6))
    view.show_state(snap(*many))
    menu = view.fill_switcher_menu()
    menu.popup(view.switcher.mapToGlobal(QPoint(0, view.switcher.height())))
    qtbot.waitUntil(menu.isVisible, timeout=3000)
    try:
        assert menu.width() <= 480
    finally:
        menu.close()


def test_space_opens_the_menu_and_escape_returns_focus(qtbot: Any, view: PlaylistView) -> None:
    from PySide6.QtCore import QTimer

    view.show_state(snap(info(), info("p2", 1, "Anime")))
    view.switcher.setFocus()
    seen: list[bool] = []

    def close() -> None:
        seen.append(view.switcher_menu.isVisible())
        qtbot.keyClick(view.switcher_menu, Qt.Key.Key_Escape)

    QTimer.singleShot(200, close)
    qtbot.keyClick(view.switcher, Qt.Key.Key_Space)  # QPushButton.showMenu runs the menu
    qtbot.waitUntil(lambda: bool(seen) and not view.switcher_menu.isVisible(), timeout=3000)
    assert seen == [True]
    qtbot.waitUntil(view.switcher.hasFocus, timeout=3000)
    assert view.selected_id == "p1"


def test_editor_keeps_the_title_row_in_place(view: PlaylistView) -> None:
    view.show_state(snap(info(), info("p2", 1, "Anime")))
    QApplication.processEvents()
    parts = (view.meta, view.shuffle_button, view.remove_button, view.body)
    before = [w.mapTo(view, QPoint(0, 0)) for w in parts]
    switcher_y = view.switcher.mapTo(view, QPoint(0, 0)).y()
    view.start_create()
    QApplication.processEvents()
    assert [w.mapTo(view, QPoint(0, 0)) for w in parts] == before
    assert view.name_editor.mapTo(view, QPoint(0, 0)).y() == switcher_y
    assert 240 <= view.name_editor.width() <= 480
    assert view.meta.text() == "3 items · playlist 1 of 2"  # unchanged while editing
    view.cancel_edit()
    QApplication.processEvents()
    assert [w.mapTo(view, QPoint(0, 0)) for w in parts] == before


@pytest.mark.parametrize("theme_name", ["LIGHT", "DARK"])
@pytest.mark.parametrize("style_name", ["DEFAULT", "GLASS"])
def test_editor_keeps_the_title_row_in_place_in_the_window(
    qtbot: Any,
    make_window: Any,
    themed: Any,
    qapp: QApplication,
    style_name: str,
    theme_name: str,
) -> None:
    from chromecastplaylist.core.settings import Theme, UiStyle

    apply_theme(qapp, Theme[theme_name], UiStyle[style_name])
    window = make_window()
    view = window.playlist_view
    window.bridge.snapshot = snap(info(), info("p2", 1, "Anime"))
    window._render_all()
    window.sidebar.select(View.PLAYLIST)
    QApplication.processEvents()
    minimum = window.minimumSizeHint().width()
    parts = (view.meta, view.shuffle_button, view.remove_button, view.body)

    def where() -> list[QPoint]:
        return [w.mapTo(view, QPoint(0, 0)) for w in parts]

    def resize(width: int) -> None:
        window.resize(width, 700)
        qtbot.waitUntil(lambda: window.width() == width, timeout=3000)
        QApplication.processEvents()

    def check_editor(switcher_at: QPoint) -> None:
        at = view.name_editor.mapTo(view, QPoint(0, 0))
        assert (at.x(), at.y()) == (switcher_at.x(), switcher_at.y())
        assert 240 <= view.name_editor.width() <= 480
        right = view.name_editor.mapTo(view, QPoint(view.name_editor.width(), 0)).x()
        assert right <= view.shuffle_button.mapTo(view, QPoint(0, 0)).x()

    for width in (minimum, 800, 1100, 1600):
        resize(width)
        for opener in (view.start_create, lambda: view.start_rename("p2")):
            before = where()
            min_before = window.minimumSizeHint().width()
            switcher_at = view.switcher.mapTo(view, QPoint(0, 0))
            opener()
            QApplication.processEvents()
            assert view.name_editor.isVisible()
            assert where() == before, width
            check_editor(switcher_at)
            assert window.minimumSizeHint().width() == min_before
            view._mark_invalid(True)  # the invalid-name style keeps the slot
            QApplication.processEvents()
            assert where() == before, width
            view.cancel_edit()
            QApplication.processEvents()
            assert where() == before, width
    # resize while the editor is open: the actions match a closed editor at each width
    resize(800)
    view.start_rename("p1")
    for width in (1600, 1100, minimum):
        resize(width)
        open_at = where()
        editor_w = view.name_editor.width()
        assert 240 <= editor_w <= 480
        view.cancel_edit()
        QApplication.processEvents()
        assert where() == open_at, width
        view.start_rename("p1")
        QApplication.processEvents()
    assert view.name_editor.width() <= 480 and view.name_editor.isVisible()
    view.cancel_edit()


def test_chevron_follows_the_scheme(
    qtbot: Any, make_window: Any, themed: Any, qapp: QApplication
) -> None:
    from chromecastplaylist.core.settings import Theme

    view = make_window().playlist_view  # the window recolours icons on a palette change
    view.show_state(snap(info()))
    apply_theme(qapp, Theme.LIGHT)
    QApplication.processEvents()
    light = view.switcher.chevron.pixmap().toImage()
    apply_theme(qapp, Theme.DARK)
    QApplication.processEvents()
    dark = view.switcher.chevron.pixmap().toImage()
    assert not light.isNull() and light != dark


def test_f2_only_renames_on_the_playlist_view(qtbot: Any, window: MainWindow) -> None:
    view = window.playlist_view
    window.bridge.snapshot = snap(info(), info("p2", 1, "Anime"))
    window._render_all()
    for page in (View.QUEUE, View.LIBRARY, View.SETTINGS):
        window.sidebar.select(page)
        QApplication.processEvents()
        target = QApplication.focusWidget() or window
        qtbot.keyClick(target, Qt.Key.Key_F2)
        assert not view.name_editor.isVisible(), page
    window.sidebar.select(View.PLAYLIST)
    view.switcher.setFocus()
    qtbot.keyClick(view.switcher, Qt.Key.Key_F2)
    assert view.name_editor.isVisible() and view.name_editor.text() == "My Playlist"
    qtbot.keyClick(view.name_editor, Qt.Key.Key_Escape)
    assert view.switcher.hasFocus()


def test_ctrl_tab_while_playing_only_changes_the_view(
    qtbot: Any, window: MainWindow, sent: list[Any]
) -> None:
    view = window.playlist_view
    window.bridge.snapshot = snap(
        info(),
        info("p2", 1, "Anime"),
        info("p3", 0, "Kids"),
        active="p1",
        current="i0",
        state=PlayerState.PLAYING,
    )
    window._render_all()
    window.sidebar.select(View.PLAYLIST)
    view.list.setFocus()
    ctrl = Qt.KeyboardModifier.ControlModifier
    qtbot.keyClick(view.list, Qt.Key.Key_Tab, ctrl)
    assert view.selected_id == "p2" and view.model.current_id is None
    qtbot.keyClick(view.list, Qt.Key.Key_Backtab, ctrl | Qt.KeyboardModifier.ShiftModifier)
    qtbot.keyClick(view.list, Qt.Key.Key_Backtab, ctrl | Qt.KeyboardModifier.ShiftModifier)
    assert view.selected_id == "p3"  # wrapped backwards
    assert view.meta.text() == "0 items · playlist 3 of 3"
    rows = playlist_rows(view)
    assert rows[0].property("ccIconName") == "volume-2" and rows[2].isChecked()
    assert sent == []


def test_shuffle_and_repeat_for_the_selected_tab(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info(), info("p2", 2, "Anime", repeat=RepeatMode.ALL), active="p1"))
    view.choose_playlist("p2")
    assert view.repeat_button.isChecked() and view.repeat_button.accessibleName() == "Repeat all"
    view.shuffle_button.click()
    assert not view.shuffle_button.isChecked()  # the core's answer sets the look
    view.repeat_button.click()
    assert got == [SetShuffle(True, "p2"), SetRepeat(RepeatMode.ONE, "p2")]
    view.show_state(snap(info(), info("p2", 2, "Anime", repeat=RepeatMode.ONE, shuffle=True)))
    assert view.shuffle_button.isChecked() and view.shuffle_button.accessibleName() == "Shuffle, on"
    assert view.repeat_button.accessibleName() == "Repeat one"
    assert view.repeat_button.property("ccIconName") == "repeat-1"


def test_sort_and_remove_menus(view: PlaylistView, got: list[Any], dialogs: Dialogs) -> None:
    view.show_state(snap(info(sort=SortKey.PATH)))
    assert view.sort_actions[SortKey.PATH].isChecked()
    view.sort_actions[SortKey.DURATION].trigger()
    view.dedupe_action.trigger()
    view.remove_watched_action.trigger()
    dialogs.confirm_result = False
    view.clear_action.trigger()
    dialogs.confirm_result = True
    view.clear_action.trigger()
    assert got == [
        SortPlaylist(SortKey.DURATION, "p1"),
        DedupePlaylist("p1"),
        RemoveWatched("p1"),
        RemoveItems(("i0", "i1", "i2"), "p1"),
    ]
    assert ("confirm", "Remove all 3 items from My Playlist?") in dialogs.calls
    view.remove_menu.aboutToShow.emit()
    assert not view.remove_selected_action.isEnabled()
    select_rows(view, 0)
    view.remove_menu.aboutToShow.emit()
    assert view.remove_selected_action.isEnabled()


def test_empty_playlist_state(view: PlaylistView, got: list[Any], dialogs: Dialogs) -> None:
    view.show_state(snap(info(n=0), device=False))
    assert view.body.currentWidget() is view.empty
    for b in (
        view.shuffle_button,
        view.repeat_button,
        view.sort_button,
        view.select_button,
        view.remove_button,
    ):
        assert not b.isEnabled()
    assert view.empty_ip_link.isVisible()
    view.empty_ip_link.click()
    view.empty_add_files.click()
    view.empty_add_folder.click()
    assert got == [Target.ENTER_IP]
    assert [c for c, _ in dialogs.calls] == ["files", "folder"]
    view.show_state(snap(info(n=0)))
    assert not view.empty_ip_link.isVisible()


def test_no_playlists_state(
    view: PlaylistView, got: list[Any], dialogs: Dialogs, tmp_path: Path
) -> None:
    view.show_state(snap(active=None))
    assert view.switcher.full_text == "Playlist" and view.body.currentWidget() is view.empty
    dialogs.files_result = [tmp_path / "a.mkv"]
    view.add_files()
    dialogs.folder_result = tmp_path
    view.add_folder()
    assert got == [AddItems((tmp_path / "a.mkv",), None), ImportFolder(tmp_path, None)]
    view.show_state(snap(info("q1", 1, "Queue"), active="q1"))
    assert view.selected_id == "q1"


# ---- Add / File menu with stubbed dialogs (M6.5.4) -----------------------------------------


def file_menu(window: MainWindow) -> Any:
    return next(a.menu() for a in window.overflow_menu.actions() if a.text() == "File")


def test_add_and_file_menus_list_the_actions(window: MainWindow) -> None:
    from PySide6.QtWidgets import QWidgetAction

    assert window.add_button.isEnabled()
    assert [a.text() for a in window.add_menu.actions()] == [
        "Add files...",
        "Add folder...",
        "M3U playlist...",
    ]
    texts = [
        a.text()
        for a in file_menu(window).actions()
        if not a.isSeparator() and not isinstance(a, QWidgetAction)
    ]
    assert texts == [
        "Add files...",
        "Add folder...",
        "Open M3U...",
        "Save playlist as M3U...",
        "New playlist",
        "Shut down after current file",
        "Shut down computer now...",
        "Quit",
    ]
    assert window.file_actions["files"].shortcut().toString() == "Ctrl+O"
    assert window.file_actions["folder"].shortcut().toString() == "Ctrl+Shift+O"
    assert window.stack.widget(View.PLAYLIST) is window.playlist_view


def test_menu_actions_send_the_commands(
    qtbot: Any, tmp_path: Path, window: MainWindow, stubbed: Dialogs, sent: list[Command]
) -> None:
    files = [tmp_path / "a.mkv", tmp_path / "b.mkv"]
    for f in files:
        f.write_bytes(b"x")
    stubbed.files_result = files
    window.file_actions["files"].trigger()
    qtbot.waitUntil(lambda: window.playlist_view.model.rowCount() == 2, timeout=5000)
    pid = window.playlist_view.selected_id
    assert pid is not None and sent[-1] == AddItems(tuple(files), None)  # no playlist yet

    stubbed.folder_result = tmp_path
    window.file_actions["folder"].trigger()
    assert sent[-1] == ImportFolder(tmp_path, pid, recursive=True)

    m3u = tmp_path / "Anime.m3u8"
    m3u.write_text("#EXTM3U\na.mkv\n", encoding="utf-8")
    stubbed.m3u_result = m3u
    window.file_actions["m3u"].trigger()
    assert sent[-1] == ImportM3U(m3u, None)
    qtbot.waitUntil(lambda: window.playlist_view.switcher.full_text == "Anime", timeout=5000)
    assert "playlist 2 of 2" in window.playlist_view.meta.text()  # two playlists now

    window.playlist_view.choose_playlist(pid)
    out = tmp_path / "out.m3u8"
    stubbed.save_result = out
    window.file_actions["save"].trigger()
    assert sent[-1] == ExportM3U(pid, out)
    assert ("save", window.playlist_view.selected().name) in stubbed.calls  # type: ignore[union-attr]
    qtbot.waitUntil(out.exists, timeout=5000)
    assert "a.mkv" in out.read_text(encoding="utf-8")


def test_cancelled_dialogs_send_nothing(
    window: MainWindow, stubbed: Dialogs, sent: list[Command]
) -> None:
    for key in ("files", "folder", "m3u", "save"):
        window.file_actions[key].trigger()
    assert sent == []


def test_new_playlist_shortcut_and_escape(qtbot: Any, window: MainWindow) -> None:
    window.file_actions["new"].trigger()
    assert window.playlist_view.name_editor.isVisible()
    window._escape()
    assert not window.playlist_view.name_editor.isVisible()


def test_window_drop_adds_to_the_selected_tab(
    tmp_path: Path, window: MainWindow, sent: list[Command]
) -> None:
    a = tmp_path / "a.mkv"
    drop(window.playlist_view, window, QPoint(20, 20), urls(a))
    assert sent == [AddItems((a,), None)]


def test_core_error_marks_the_row(
    qtbot: Any, tmp_path: Path, window: MainWindow, stubbed: Dialogs
) -> None:
    stubbed.files_result = [tmp_path / "gone.mkv"]  # does not exist
    window.file_actions["files"].trigger()
    view = window.playlist_view
    qtbot.waitUntil(lambda: view.model.rowCount() == 1, timeout=5000)
    item = view.model.entries[0].item_id
    window.bridge.errorOccurred.emit("media_not_found", item, False)
    assert view.model.error == (item, "media_not_found")


def test_narrow_window_narrows_the_badges(qtbot: Any, window: MainWindow) -> None:
    window.resize(800, 600)
    qtbot.waitUntil(lambda: window.narrow)
    assert window.playlist_view.list.row_delegate.narrow


def test_drag_enter_accepts_files_as_copy_only(view: PlaylistView, tmp_path: Path) -> None:
    from PySide6.QtGui import QDragEnterEvent

    view.show_state(snap(info()))

    def enter(mime: QMimeData) -> QDragEnterEvent:
        event = QDragEnterEvent(
            QPoint(10, 10),
            Qt.DropAction.CopyAction | Qt.DropAction.MoveAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        view.list.dragEnterEvent(event)
        return event

    event = enter(urls(tmp_path / "a.mkv"))
    assert event.isAccepted() and event.dropAction() == Qt.DropAction.CopyAction
    text = QMimeData()
    text.setText("x")
    assert not enter(text).isAccepted()
    # Item ids from outside this list (another window or app) are not an internal move.
    assert not enter(view.model.mimeData([view.model.index(0)])).isAccepted()


# ----------------------------------------------------------------------
# M6.5 tester additions: model fuzz and scale, hostile drops, edge cases of menus and tabs.


def test_model_fuzz_with_duplicate_titles_and_data_changes(qtbot: Any) -> None:
    rng = random.Random(5)  # noqa: S311
    model = PlaylistModel()
    QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Fatal)
    pool = [f"x{i}" for i in range(30)]
    names: list[str] = []
    for _ in range(300):
        op = rng.choice(["add", "remove", "move", "shuffle", "sort", "edit"])
        if op == "add":
            names = names[:]
            for n in rng.sample(pool, 3):
                if n not in names:
                    names.insert(rng.randint(0, len(names)), n)
        elif op == "remove" and names:
            names = [n for n in names if rng.random() > 0.3]
        elif op == "move" and names:
            n = names.pop(rng.randrange(len(names)))
            names.insert(rng.randint(0, len(names)), n)
        elif op == "shuffle":
            rng.shuffle(names)
        elif op == "sort":
            names.sort()
        # every title identical: only item_id identity matters
        entries = [QueueEntry(n, "same", float(rng.randint(0, 3))) for n in names]
        model.set_rows("p1", entries)
        assert ids(model) == names


def test_model_10000_rows_reverse_and_first_to_end_are_fast(qtbot: Any) -> None:
    model = PlaylistModel()
    names = [f"n{i}" for i in range(10_000)]
    model.set_rows("p1", E(*names))
    t = time.monotonic()
    model.set_rows("p1", E(*reversed(names)))
    assert ids(model) == names[::-1]
    t1 = time.monotonic() - t
    t = time.monotonic()
    rev = names[::-1]
    model.set_rows("p1", E(*rev[1:], rev[0]))
    assert ids(model)[-1] == rev[0]
    assert t1 < 5 and time.monotonic() - t < 5


def test_update_keeps_selection_and_scroll(qtbot: Any, view: PlaylistView) -> None:
    view.resize(900, 300)
    view.show_state(snap(info(n=100)))
    select_rows(view, 50, 52)
    view.list.scrollTo(view.model.index(60), view.list.ScrollHint.PositionAtTop)
    pos = view.list.verticalScrollBar().value()
    view.show_state(snap(info(n=100), state=PlayerState.PLAYING, current="i3"))
    assert view.selected_ids() == ["i50", "i52"]
    assert view.list.verticalScrollBar().value() == pos


def test_hostile_drops(tmp_path: Path, view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    odd = tmp_path / "a\nb‮.mkv"
    upper = tmp_path / "LIST.M3U8"
    broken = tmp_path / "dangling"
    broken.symlink_to(tmp_path / "nowhere")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        mime = urls(odd, upper, broken, locked)
        mime.setUrls([*mime.urls(), QUrl("ftp://h/x.mkv"), QUrl("http://h/y.mkv")])
        ev = drop(view, view.list, QPoint(10, 10), mime)
    finally:
        locked.chmod(0o700)
    assert ev.dropAction() == Qt.DropAction.CopyAction
    kinds = [type(c) for c in got]
    assert AddItems in kinds and ImportM3U in kinds
    add = next(c for c in got if isinstance(c, AddItems))
    assert odd in add.paths and broken in add.paths and len(add.paths) == 2
    assert any(isinstance(c, ImportM3U) and c.path == upper for c in got)
    # a non-readable dir is a dir to os.path.isdir only when stat works; either way no crash
    assert all(not isinstance(c, ImportFolder) or c.path == locked for c in got)


def test_non_utf8_path_drop(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    mime = QMimeData()
    mime.setUrls([QUrl.fromEncoded(b"file:///tmp/bad%ff%fe.mkv")])
    drop(view, view.list, QPoint(10, 10), mime)
    assert len(got) == 1 and isinstance(got[0], AddItems)


def test_text_only_drop_is_ignored(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info()))
    m = QMimeData()
    m.setText("hello")
    ev = drop(view, view.list, QPoint(10, 10), m)
    assert got == [] and not ev.isAccepted()


def test_internal_drop_noncontiguous_onto_row0_and_end(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info(n=5)))
    view._items_dropped(("i1", "i3"), 0)
    assert got[-1] == MoveItems(("i1", "i3"), "i0", "p1")
    view._items_dropped(("i1", "i3"), 5)
    assert got[-1] == MoveItems(("i1", "i3"), None, "p1")
    got.clear()
    view._items_dropped(("i4",), 5)  # last row onto the end: no-op
    view._items_dropped(("i0",), 0)
    view._items_dropped(("i0",), 1)
    assert got == []


def test_move_up_down_edges_noncontiguous(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info(n=5)))
    select_rows(view, 0, 2)
    view.move_selected(True)
    assert got == []
    select_rows(view, 2, 4)
    view.move_selected(False)
    assert got == []
    view.move_selected(True)
    assert got == [MoveItems(("i2", "i4"), "i1", "p1")]


def test_play_next_edge_cases(view: PlaylistView, got: list[Any]) -> None:
    view.show_state(snap(info(n=5), current="i1", state=PlayerState.PLAYING))
    select_rows(view, 1)  # only the current item
    view.play_next_selected()
    assert got == []
    select_rows(view, 1, 4)
    view.play_next_selected()
    assert got == [MoveItems(("i4",), "i2", "p1")]
    got.clear()
    view.show_state(snap(info(n=5)))  # no current
    select_rows(view, 3)
    view.play_next_selected()
    assert got == [MoveItems(("i3",), "i0", "p1")]
    got.clear()
    view.show_state(snap(info("p1"), info("p2"), active="p1"))
    view.cycle_tab(1)
    select_rows(view, 1)
    view.play_next_selected()
    assert got == []


def test_clear_cancelled_sends_nothing(
    view: PlaylistView, got: list[Any], dialogs: Dialogs
) -> None:
    view.show_state(snap(info()))
    dialogs.confirm_result = False
    view.clear_playlist()
    assert got == [] and dialogs.calls[-1][0] == "confirm"


@pytest.mark.parametrize("text", ["", "   ", "x" * 201, "a\nb"])
def test_create_odd_names_never_crash(
    qtbot: Any, view: PlaylistView, got: list[Any], text: str
) -> None:
    view.show_state(snap(info()))
    view.start_create()
    view.name_editor.setText(text)
    view._submit_name()
    if got:
        assert isinstance(got[0], CreatePlaylist)
    assert view.name_editor.isVisible() or got  # blank rejected: editor stays


def test_ctrl_tab_single_tab_and_stale_selected(
    qtbot: Any, ui_settings: Any, dialogs: Dialogs
) -> None:
    ui_settings.setValue("playlist/selected", "gone")
    v = PlaylistView(ui_settings, dialogs)  # type: ignore[arg-type]
    qtbot.addWidget(v)
    v.show_state(snap(info()))
    assert v.selected() is not None and v.selected().playlist_id == "p1"
    v.cycle_tab(1)
    v.cycle_tab(-1)
    assert v.selected().playlist_id == "p1"


def test_delete_selected_then_active_tab(
    view: PlaylistView, got: list[Any], dialogs: Dialogs
) -> None:
    view.show_state(snap(info("p1"), info("p2"), active="p1"))
    view.cycle_tab(1)
    view.delete_playlist("p2")
    view.delete_playlist("p1")
    assert [type(c) for c in got] == [DeletePlaylist, DeletePlaylist]
    view.show_state(snap(info("p1"), active="p1"))
    assert view.selected() is not None and view.selected().playlist_id == "p1"


@pytest.mark.parametrize("name", ["a/b", "..", "", "a\\b", "x\nx", "../../etc/passwd"])
def test_m3u_file_name_is_a_single_component(name: str) -> None:
    out = pl.m3u_file_name(name)
    assert (
        "/" not in out and "\\" not in out and out not in ("..", ".m3u8") and out.endswith(".m3u8")
    )
    assert Path(out).name == out


def test_save_cancel_and_no_playlist(view: PlaylistView, got: list[Any], dialogs: Dialogs) -> None:
    view.save_m3u()  # nothing selected
    view.show_state(snap(info()))
    view.save_m3u()  # dialog cancelled
    view.add_files()
    view.add_folder()
    view.open_m3u()
    assert got == []
    dialogs.save_result = Path("/m/out.m3u8")
    view.save_m3u()
    assert got == [ExportM3U("p1", Path("/m/out.m3u8"))]
    assert dialogs.calls[-1] == ("save", "My Playlist")


def test_add_files_with_no_playlists_selects_the_new_one(
    view: PlaylistView, got: list[Any], dialogs: Dialogs
) -> None:
    dialogs.files_result = [Path("/m/a.mkv")]
    view.show_state(snap(active=None))
    view.add_files()
    assert got == [AddItems((Path("/m/a.mkv"),), None)]


# ----------------------------------------------------------------------
# M6.12: Playlist view follow-ups. Drag-over frame, 6 px drag threshold, loading spinner,
# row accessible text, Queue view and Library view.


_KEEP: list[QMimeData] = []  # an event holds a raw pointer to its mime data: keep it alive


def drag_event(kind: type, pos: QPoint, mime: QMimeData) -> Any:
    _KEEP.append(mime)
    return kind(
        pos,
        Qt.DropAction.CopyAction | Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )


# ---- M6.12.1 drag-over frame ---------------------------------------------------------------


def drop_frame_rect(window: MainWindow) -> QRect:
    """The stack area, 8 px wider on each side and 4 px taller, kept inside the content."""
    stack = QRect(window.stack.mapTo(window.content, QPoint(0, 0)), window.stack.size())
    return stack.adjusted(-8, -4, 8, 4).intersected(window.content.rect())


@qdrag_deprecated
def test_drop_frame_is_outset_from_the_stack(tmp_path: Path, window: MainWindow) -> None:
    to_window(window, drag_event(QDragEnterEvent, QPoint(300, 300), urls(tmp_path / "a.mkv")))
    frame = window.drop_frame.geometry()
    stack = QRect(window.stack.mapTo(window.content, QPoint(0, 0)), window.stack.size())
    assert frame.left() == stack.left() - 8 and frame.right() == stack.right() + 8
    assert frame.top() == stack.top() - 4
    assert window.content.rect().contains(frame)  # clipped at the content's bottom edge


def to_window(window: MainWindow, event: QEvent) -> None:
    handle = window.windowHandle()
    assert handle is not None
    window.eventFilter(handle, event)  # what the platform sends to the window first


@qdrag_deprecated
@pytest.mark.parametrize("where", ["header", "title row", "list"])
def test_drag_over_anywhere_shows_the_frame(tmp_path: Path, window: MainWindow, where: str) -> None:
    view = window.playlist_view
    widget = {"header": window.add_button, "title row": view.switcher, "list": view.body}[where]
    pos = widget.mapTo(window, widget.rect().center())
    to_window(window, drag_event(QDragEnterEvent, pos, urls(tmp_path / "a.mkv")))
    frame = window.drop_frame
    assert frame.isVisible()
    assert frame.text == "Drop to add to Queue"  # no playlist yet: the core creates "Queue"
    assert frame.geometry() == drop_frame_rect(window)
    assert frame.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert not frame.grab().isNull()  # paints the dashed frame and the label
    to_window(window, QDragLeaveEvent())
    assert not frame.isVisible()


@qdrag_deprecated
def test_drag_frame_names_the_selected_playlist_and_hides_on_drop(
    tmp_path: Path, window: MainWindow
) -> None:
    window.playlist_view.show_state(snap(info(name="Anime")))
    pos = QPoint(300, 300)
    to_window(window, drag_event(QDragMoveEvent, pos, urls(tmp_path / "a.mkv")))
    assert window.drop_frame.isVisible()
    assert window.drop_frame.text == "Drop to add to Anime"
    mime = urls(tmp_path / "a.mkv")
    drop = pl.QDropEvent(
        QPointF(pos),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    to_window(window, drop)
    assert not window.drop_frame.isVisible()


@qdrag_deprecated
def test_no_frame_for_text_or_row_drags(window: MainWindow) -> None:
    text = QMimeData()
    text.setText("hello")
    rows = QMimeData()
    rows.setData(ITEMS_MIME, b'{"playlist": "p1", "items": ["i0"]}')
    for mime in (text, rows):
        to_window(window, drag_event(QDragEnterEvent, QPoint(300, 300), mime))
        assert not window.drop_frame.isVisible()


@qdrag_deprecated
def test_frame_filter_is_installed_on_the_window(tmp_path: Path, window: MainWindow) -> None:
    handle = window.windowHandle()
    assert handle is not None
    QApplication.sendEvent(handle, drag_event(QDragEnterEvent, QPoint(5, 5), urls(tmp_path)))
    assert window.drop_frame.isVisible()
    QApplication.sendEvent(handle, QDragLeaveEvent())
    assert not window.drop_frame.isVisible()


# ---- M6.12.2 drag threshold ----------------------------------------------------------------


def mouse(view: PlaylistView, kind: QEvent.Type, point: QPoint, held: bool) -> None:
    viewport = view.list.viewport()
    event = QMouseEvent(
        kind,
        QPointF(point),
        QPointF(viewport.mapToGlobal(point)),
        Qt.MouseButton.LeftButton if kind is not QEvent.Type.MouseMove else Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton if held else Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(viewport, event)


def drag_by(view: PlaylistView, steps: list[int], monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    started: list[Any] = []
    monkeypatch.setattr(view.list, "startDrag", started.append)
    start = view.list.visualRect(view.model.index(1)).center()
    mouse(view, QEvent.Type.MouseButtonPress, start, True)
    for dy in steps:
        mouse(view, QEvent.Type.MouseMove, start + QPoint(0, dy), True)
    mouse(view, QEvent.Type.MouseButtonRelease, start + QPoint(0, steps[-1]), False)
    return started


@qdrag_deprecated
def test_drag_starts_at_six_pixels(view: PlaylistView, monkeypatch: pytest.MonkeyPatch) -> None:
    assert DRAG_THRESHOLD == 6
    view.show_state(snap(info()))
    assert drag_by(view, [2, 4, 6], monkeypatch) != []
    assert view.list.state() is view.list.State.NoState


@qdrag_deprecated
def test_no_drag_below_six_pixels(view: PlaylistView, monkeypatch: pytest.MonkeyPatch) -> None:
    view.show_state(snap(info()))
    assert drag_by(view, [2, 3, 5], monkeypatch) == []


@qdrag_deprecated
def test_no_drag_in_select_mode(view: PlaylistView, monkeypatch: pytest.MonkeyPatch) -> None:
    view.show_state(snap(info()))
    view.set_select_mode(True)
    assert drag_by(view, [3, 8, 20], monkeypatch) == []


# ---- M6.12.3 spinner -----------------------------------------------------------------------


@qdrag_deprecated
def test_loading_row_spins_when_motion_is_allowed(
    qtbot: Any, view: PlaylistView, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pl, "motion_allowed", lambda: True)
    view.show_state(snap(info(), current="i0", state=PlayerState.LOADING))
    assert view.list._spin.isActive()
    qtbot.waitUntil(lambda: view.list.row_delegate.spin_angle != 0, timeout=2000)
    view.show_state(snap(info(), current="i0", state=PlayerState.PLAYING))
    assert not view.list._spin.isActive()
    assert view.list.row_delegate.spin_angle == 0


@qdrag_deprecated
def test_reduced_motion_keeps_the_loader_still(
    view: PlaylistView, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pl, "motion_allowed", lambda: False)
    view.show_state(snap(info(), current="i0", state=PlayerState.LOADING))
    assert not view.list._spin.isActive()
    assert view.list.row_delegate.spin_angle == 0


@qdrag_deprecated
def test_no_spin_for_a_playlist_that_is_not_active(
    view: PlaylistView, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pl, "motion_allowed", lambda: True)
    view.show_state(snap(info("p1"), info("p2"), active="p2", state=PlayerState.LOADING))
    view.open_playlist("p1")
    assert not view.list._spin.isActive()


@qdrag_deprecated
def test_spin_angle_rotates_the_glyph(qtbot: Any, view: PlaylistView) -> None:
    view.show_state(snap(info(), current="i0", state=PlayerState.LOADING))
    rect = row_rects(view.list.visualRect(view.model.index(0))).play
    delegate = view.list.row_delegate
    still = view.list.viewport().grab(rect).toImage()
    delegate.spin_angle = 45
    turned = view.list.viewport().grab(rect).toImage()
    assert still != turned


@qdrag_deprecated
def test_motion_allowed_follows_the_platform() -> None:
    from chromecastplaylist.ui.playlist import motion_allowed

    assert motion_allowed() is QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateCombo)


# ---- M6.12.4 accessible text ---------------------------------------------------------------


@qdrag_deprecated
@pytest.mark.parametrize(
    ("kw", "current", "mode", "expected"),
    [
        ({}, False, None, "Episode 1"),
        (
            {"duration": 734.0, "audio_language": "fre", "subtitle_language": "en"},
            True,
            PlayMode.VIDEO_TRANSCODE,
            "Episode 1, 12:14, playing, Transcode, audio FRE, subtitles EN",
        ),
        (
            {"duration": 734.0, "resume_position": 261.0},
            False,
            None,
            "Episode 1, 12:14, stopped at 4:21 of 12:14",
        ),
        ({"resume_position": 261.0}, False, None, "Episode 1, stopped at 4:21"),
        (  # watched: no progress, as on the row
            {"duration": 734.0, "resume_position": 261.0, "watched": True},
            False,
            None,
            "Episode 1, 12:14, watched",
        ),
        ({"resume_position": 0.0, "duration": 60.0}, False, None, "Episode 1, 1:00"),
        ({"subtitle_language": ""}, False, None, "Episode 1"),
    ],
)
def test_row_description_has_languages_and_progress(
    kw: dict[str, Any], current: bool, mode: PlayMode | None, expected: str
) -> None:
    assert row_description(entry(1, **kw), current, mode, None) == expected


@qdrag_deprecated
def test_model_accessible_text_uses_the_new_parts(view: PlaylistView) -> None:
    rows = (entry(0, duration=600.0, resume_position=60.0, audio_language="ger"),)
    view.show_state(snap(pl.PlaylistInfo("p1", "My Playlist", rows)))
    text = view.model.data(view.model.index(0), Qt.ItemDataRole.AccessibleTextRole)
    assert text == "Episode 0, 10:00, audio GER, stopped at 1:00 of 10:00"


# ---- M6.12.5 Queue view --------------------------------------------------------------------


def entries_at(*ns: int) -> tuple[QueueEntry, ...]:
    return tuple(entry(n) for n in ns)


@qdrag_deprecated
@pytest.mark.parametrize(
    ("current", "repeat", "expected"),
    [
        (None, RepeatMode.OFF, "i0"),
        ("i0", RepeatMode.OFF, "i1"),
        ("i2", RepeatMode.OFF, None),
        ("i2", RepeatMode.ALL, "i0"),
        ("i1", RepeatMode.ONE, "i1"),
        ("gone", RepeatMode.OFF, "i0"),
    ],
)
def test_up_next(current: str | None, repeat: RepeatMode, expected: str | None) -> None:
    got = up_next(entries_at(0, 1, 2), current, repeat)
    assert (got.item_id if got else None) == expected
    assert up_next((), None, RepeatMode.ALL) is None


def missing(*ns: int, gone: set[int]) -> tuple[QueueEntry, ...]:
    return tuple(entry(n, missing=n in gone) for n in ns)


@qdrag_deprecated
@pytest.mark.parametrize(
    ("current", "repeat", "gone", "expected"),
    [
        ("i0", RepeatMode.OFF, {1}, "i2"),  # passed over, as auto-advance skips it
        ("i0", RepeatMode.OFF, {1, 2}, None),
        ("i2", RepeatMode.ALL, {0}, "i1"),  # wraps, then skips
        ("i1", RepeatMode.ALL, {0, 2}, "i1"),  # only the current one is left
        (None, RepeatMode.OFF, {0}, "i1"),
        (None, RepeatMode.OFF, {0, 1, 2}, None),
        ("i1", RepeatMode.ONE, {1}, "i1"),  # repeat one is not skipped by the core
    ],
)
def test_up_next_passes_over_missing_files(
    current: str | None, repeat: RepeatMode, gone: set[int], expected: str | None
) -> None:
    got = up_next(missing(0, 1, 2, gone=gone), current, repeat)
    assert (got.item_id if got else None) == expected


@qdrag_deprecated
def test_queue_up_next_names_the_next_present_file(queue: QueueView) -> None:
    s = queue_snap(current="i0", state=PlayerState.PLAYING)
    rows = (entry(0), entry(1, missing=True), entry(2), entry(3))
    s = dataclasses.replace(s, queue=QueueState(rows, "i0"))
    queue.show_state(s)
    assert queue.next_label.text() == "Up next: Episode 2"


@pytest.fixture
def queue(qtbot: Any) -> QueueView:
    q = QueueView()
    qtbot.addWidget(q)
    q.resize(900, 500)
    q.show()
    qtbot.waitExposed(q)
    return q


@pytest.fixture
def qgot(queue: QueueView) -> list[Any]:
    out: list[Any] = []
    queue.commandRequested.connect(out.append)
    return out


def queue_snap(shuffle: bool = False, **kw: Any) -> Any:
    """Manual order i0..i3; with shuffle the play order is i2, i0, i3, i1."""
    s = snap(info(n=4, shuffle=shuffle), **kw)
    if shuffle:
        order = entries_at(2, 0, 3, 1)
        s = dataclasses.replace(s, queue=QueueState(order, s.queue.current_item_id))
    return s


@qdrag_deprecated
def test_queue_shows_play_order_and_current(queue: QueueView) -> None:
    queue.show_state(queue_snap(shuffle=True, current="i0", state=PlayerState.PLAYING))
    assert queue.model.ids() == ["i2", "i0", "i3", "i1"]
    assert queue.model.current_id == "i0"
    assert queue.next_label.text() == "Up next: Episode 3"
    assert queue.meta.text() == "4 items · shuffled"  # says why the grips are gone
    assert queue.body.currentWidget() is queue.list
    queue.show_state(queue_snap(shuffle=False, current="i0"))
    assert queue.meta.text() == "4 items"


@qdrag_deprecated
def test_queue_hides_grip_and_reorder_while_shuffled(
    queue: QueueView, qgot: list[Any], qtbot: Any
) -> None:
    queue.show_state(queue_snap(shuffle=True))
    assert not queue.list.row_delegate.show_grip
    assert not queue.list.dragEnabled()
    sm = queue.list.selectionModel()
    sm.select(queue.model.index(1), sm.SelectionFlag.ClearAndSelect)
    queue.move_selected(True)
    queue._items_dropped(("i0",), 0)
    menu = queue.row_menu()
    moves = [a for a in menu.actions() if a.text() in ("Move up", "Move down")]
    assert moves and not any(a.isEnabled() for a in moves)
    assert qgot == []
    queue.show_state(queue_snap(shuffle=False))
    assert queue.list.row_delegate.show_grip and queue.list.dragEnabled()
    sm.select(queue.model.index(1), sm.SelectionFlag.ClearAndSelect)
    queue.move_selected(True)
    queue._items_dropped(("i0",), 4)
    assert qgot == [MoveItems(("i1",), "i0", "p1"), MoveItems(("i0",), None, "p1")]


@qdrag_deprecated
def test_queue_grip_hidden_paints(queue: QueueView) -> None:
    queue.show_state(queue_snap(shuffle=True, current="i0"))
    assert not queue.list.viewport().grab().isNull()


@qdrag_deprecated
def test_queue_empty_state(queue: QueueView) -> None:
    queue.show_state(snap())
    assert queue.body.currentWidget() is queue.empty
    texts = [w.text() for w in queue.empty.findChildren(pl.QLabel)]
    assert "Nothing to play" in texts
    assert "Add files to a playlist, then press Play." in texts
    assert not queue.next_label.isVisible()


@qdrag_deprecated
def test_queue_play_pause_remove_and_menu(queue: QueueView, qgot: list[Any]) -> None:
    queue.show_state(queue_snap(current="i0", state=PlayerState.PLAYING))
    queue.list.doubleClicked.emit(queue.model.index(2))
    queue.list.row_delegate.playClicked.emit(0)
    sm = queue.list.selectionModel()
    sm.select(queue.model.index(3), sm.SelectionFlag.ClearAndSelect)
    queue.list.removeRequested.emit()
    menu = queue.row_menu()
    assert [a.text() for a in menu.actions()] == ["Play", "Move up", "Move down", "Remove"]
    next(a for a in menu.actions() if a.text() == "Play").trigger()
    assert qgot == [PlayItem("i2"), Pause(), RemoveItems(("i3",), "p1"), PlayItem("i3")]


@qdrag_deprecated
def test_queue_does_not_take_file_drops(queue: QueueView, tmp_path: Path) -> None:
    queue.show_state(queue_snap())
    event = drag_event(QDragEnterEvent, QPoint(10, 10), urls(tmp_path / "a.mkv"))
    queue.list.dragEnterEvent(event)
    assert not event.isAccepted()  # goes on to the window, which adds to the selected tab


@qdrag_deprecated
def test_queue_error_marks_the_row(queue: QueueView) -> None:
    queue.show_state(queue_snap())
    queue.show_error("media_not_found", "i1")
    assert queue.model.error == ("i1", "media_not_found")


@qdrag_deprecated
def test_player_bar_queue_button_opens_a_working_queue_view(
    qtbot: Any, tmp_path: Path, window: MainWindow, stubbed: Dialogs, sent: list[Command]
) -> None:
    files = [tmp_path / "a.mkv", tmp_path / "b.mkv"]
    for f in files:
        f.write_bytes(b"x")
    stubbed.files_result = files
    window.file_actions["files"].trigger()
    qtbot.waitUntil(lambda: window.queue_view.model.rowCount() == 2, timeout=5000)
    qtbot.mouseClick(window.player_bar.queue_button, Qt.MouseButton.LeftButton)
    assert window.stack.currentWidget() is window.queue_view
    assert [e.title for e in window.queue_view.model.entries] == ["a", "b"]
    window.queue_view.list.doubleClicked.emit(window.queue_view.model.index(1))
    assert isinstance(sent[-1], PlayItem)
    assert sent[-1].item_id == window.queue_view.model.entries[1].item_id


@qdrag_deprecated
def test_window_narrow_reaches_the_queue(qtbot: Any, window: MainWindow) -> None:
    window.resize(800, 600)
    qtbot.waitUntil(lambda: window.narrow)
    assert window.queue_view.list.row_delegate.narrow


@qdrag_deprecated
def test_search_stays_disabled(window: MainWindow) -> None:
    assert not window.search_button.isEnabled()


# ---- M6.12.5 Library view ------------------------------------------------------------------


@pytest.fixture
def library(qtbot: Any) -> LibraryView:
    lib = LibraryView()
    qtbot.addWidget(lib)
    lib.resize(900, 500)
    lib.show()
    return lib


@qdrag_deprecated
def test_library_cards(library: LibraryView) -> None:
    assert library.body.currentWidget() is library.empty and library.cards == {}
    s = snap(info("p1", n=2, name="Films"), info("p2", n=0, name="Anime"), active="p1")
    library.show_state(s)
    assert list(library.cards) == ["p1", "p2"]
    assert library.body.currentWidget() is library.scroll_area
    texts = [w.text() for w in library.cards["p1"].findChildren(pl.QLabel)]
    assert texts == ["Films", "2 items · playing"]
    buttons = [b.text() for b in library.cards["p2"].findChildren(pl.QPushButton)]
    assert buttons == ["Open", "Rename", "Delete", "Save as M3U..."]
    first = library.cards["p1"]
    library.show_state(s)
    assert library.cards["p1"] is first  # unchanged state: no rebuild


@qdrag_deprecated
def test_library_buttons_emit_actions(library: LibraryView) -> None:
    library.show_state(snap(info("p1", name="Films")))
    out: list[Any] = []
    library.actionRequested.connect(lambda a, p: out.append((a, p)))
    for b in library.cards["p1"].findChildren(pl.QPushButton):
        b.click()
    for b in (
        library.add_folder_button,
        library.open_m3u_button,
        library.empty_add_folder,
        library.empty_open_m3u,
    ):
        b.click()
    assert out == [
        (LibraryAction.OPEN, "p1"),
        (LibraryAction.RENAME, "p1"),
        (LibraryAction.DELETE, "p1"),
        (LibraryAction.SAVE, "p1"),
        (LibraryAction.ADD_FOLDER, None),
        (LibraryAction.OPEN_M3U, None),
        (LibraryAction.ADD_FOLDER, None),
        (LibraryAction.OPEN_M3U, None),
    ]


@qdrag_deprecated
def test_library_empty_state_has_icon_title_and_buttons(library: LibraryView) -> None:
    library.show_state(snap())
    assert library.body.currentWidget() is library.empty and library.empty.isVisible()
    texts = [w.text() for w in library.empty.findChildren(pl.QLabel)]
    assert "No playlists yet" in texts
    assert "Add a folder or open an M3U playlist." in texts
    assert not library.empty_icon.pixmap().isNull()
    assert library.empty_add_folder.isVisible() and library.empty_open_m3u.isVisible()
    assert library.empty_add_folder.text() == "Add folder"
    assert library.empty_open_m3u.text() == "Open M3U"


@qdrag_deprecated
def test_window_runs_library_actions(
    qtbot: Any, tmp_path: Path, window: MainWindow, stubbed: Dialogs, sent: list[Command]
) -> None:
    stubbed.folder_result = tmp_path
    window.library_action(LibraryAction.ADD_FOLDER, None)
    assert sent[-1] == ImportFolder(tmp_path, None, recursive=True)  # a new playlist
    m3u = tmp_path / "Anime.m3u8"
    stubbed.m3u_result = m3u
    window.library_action(LibraryAction.OPEN_M3U, None)
    assert sent[-1] == ImportM3U(m3u, None)

    view = window.playlist_view
    view.show_state(snap(info("p1", name="Films"), info("p2", name="Anime")))
    window.sidebar.select(View.LIBRARY)
    window.library_action(LibraryAction.OPEN, "p2")
    assert view.selected_id == "p2" and window.sidebar.current() is View.PLAYLIST
    window.library_action(LibraryAction.RENAME, "p1")
    assert view.selected_id == "p1" and view.name_editor.isVisible()
    assert view.name_editor.text() == "Films"
    out = tmp_path / "out.m3u8"
    stubbed.save_result = out
    window.library_action(LibraryAction.SAVE, "p2")
    assert sent[-1] == ExportM3U("p2", out)
    window.library_action(LibraryAction.DELETE, "p2")
    assert sent[-1] == DeletePlaylist("p2")
    count = len(sent)
    window.library_action(LibraryAction.DELETE, None)  # no playlist: nothing
    assert len(sent) == count


@qdrag_deprecated
def test_window_library_shows_core_playlists(
    qtbot: Any, tmp_path: Path, window: MainWindow, stubbed: Dialogs
) -> None:
    (tmp_path / "a.mkv").write_bytes(b"x")
    stubbed.files_result = [tmp_path / "a.mkv"]
    window.file_actions["files"].trigger()
    qtbot.waitUntil(lambda: len(window.library_view.cards) == 1, timeout=5000)
    assert window.stack.widget(View.LIBRARY) is window.library_view
    assert window.stack.widget(View.QUEUE) is window.queue_view


@qdrag_deprecated
def test_drop_move_command() -> None:
    order = ["a", "b", "c"]
    assert drop_move_command(order, ["a"], 0, "p") is None
    assert drop_move_command(order, ["a"], 1, "p") is None
    assert drop_move_command(order, ["a"], 3, "p") == MoveItems(("a",), None, "p")
    assert drop_move_command(order, ["c"], 0, "p") == MoveItems(("c",), "a", "p")


# ---- M6.12.6 empty states never squeeze the Below panel ------------------------------------


@pytest.fixture
def styled(qapp: QApplication) -> Any:
    """The app QSS (as ``app.py`` applies it); restored afterwards."""
    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.theme import apply_theme

    sheet, palette = qapp.styleSheet(), qapp.palette()
    apply_theme(qapp, Theme.DARK)
    yield qapp
    qapp.setStyleSheet(sheet)
    qapp.setPalette(palette)


@qdrag_deprecated
def test_below_panel_gets_its_size_with_the_app_style_sheet(
    qtbot: Any, styled: Any, make_window: Any
) -> None:
    from chromecastplaylist.ui.main_window import PANEL_DEFAULT, PANEL_MIN, NowPlayingLayout
    from chromecastplaylist.ui.theme import tokens

    window = make_window()  # no playlists: the Playlist view shows its empty state
    assert window.playlist_view.body.currentWidget() is window.playlist_view.empty
    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    qtbot.waitUntil(lambda: window.splitter.sizes()[1] == PANEL_DEFAULT["below"], timeout=3000)
    window.resize(*tokens.MIN_WINDOW)
    qtbot.waitUntil(lambda: window.height() == tokens.MIN_WINDOW[1], timeout=3000)
    # What the splitter gives the panel, not the panel's own height (which ignores clipping).
    qtbot.waitUntil(lambda: window.splitter.sizes()[1] >= PANEL_MIN["below"], timeout=3000)
    assert window.minimumSizeHint().height() <= tokens.MIN_WINDOW[1]
    for page in View:  # a stack is as tall as its tallest page minimum, shown or not
        window.sidebar.select(page)
        assert window.splitter.sizes()[1] >= PANEL_MIN["below"], page
    for page in (window.playlist_view, window.queue_view):
        assert page.empty.minimumSizeHint().height() <= page.list.minimumSizeHint().height()


# ---- tester additions (M6.12 break attempts) ------------------------------------------------


@qdrag_deprecated
def test_library_hostile_names_are_plain_text_and_many_cards_scroll(
    qtbot: Any, library: LibraryView
) -> None:
    names = ["<b>x</b>", "a\nb", "n" * 300, "&amp;", ""]
    infos = [info(f"p{i}", n=1, name=n) for i, n in enumerate(names)]
    infos += [info(f"q{i}", n=0, name=f"List {i}") for i in range(50)]
    library.resize(800, 400)
    library.show_state(snap(*infos, active="p0"))
    assert len(library.cards) == 55
    title = library.cards["p0"].findChildren(pl.QLabel)[0]
    assert title.text() == "<b>x</b>"
    assert title.textFormat() == Qt.TextFormat.PlainText
    out: list[Any] = []
    library.actionRequested.connect(lambda a, p: out.append((a, p)))
    library.cards["p2"].findChildren(pl.QPushButton)[2].click()  # Delete on the 300-char name
    assert out == [(LibraryAction.DELETE, "p2")]
    qtbot.waitUntil(lambda: library.scroll_area.verticalScrollBar().maximum() > 0, timeout=3000)
    library.show_state(snap(info("p1", name="only")))  # core removed the rest
    assert list(library.cards) == ["p1"]


@qdrag_deprecated
def test_frame_survives_repeated_cycles_resize_and_reshow(
    tmp_path: Path, window: MainWindow
) -> None:
    mime = urls(tmp_path / "a.mkv")
    for _ in range(25):
        to_window(window, drag_event(QDragEnterEvent, QPoint(50, 50), mime))
        to_window(window, drag_event(QDragMoveEvent, QPoint(60, 60), mime))
        to_window(window, QDragLeaveEvent())
        assert not window.drop_frame.isVisible()
    to_window(window, drag_event(QDragEnterEvent, QPoint(50, 50), mime))
    window.resize(900, 600)
    QApplication.processEvents()
    to_window(window, drag_event(QDragMoveEvent, QPoint(60, 60), mime))  # a move re-fits it
    assert window.drop_frame.geometry() == drop_frame_rect(window)
    to_window(window, QDragLeaveEvent())
    window.hide()
    window.show()
    calls: list[Any] = []
    real = window.show_drop_frame
    window.show_drop_frame = lambda *a, **k: (calls.append(1), real(*a, **k))[1]  # type: ignore[method-assign,assignment]
    handle = window.windowHandle()
    assert handle is not None
    QApplication.sendEvent(handle, drag_event(QDragEnterEvent, QPoint(5, 5), mime))
    QApplication.sendEvent(handle, QDragLeaveEvent())
    assert len(calls) <= 1


# ---- tester additions (M6.12.7 break attempts) ----------------------------------------------


@qdrag_deprecated
@pytest.mark.parametrize("theme_name", ["DARK", "LIGHT"])
def test_below_panel_220_every_view_both_themes_and_select_mode(
    qtbot: Any, qapp: QApplication, make_window: Any, theme_name: str
) -> None:
    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.main_window import PANEL_MIN, NowPlayingLayout
    from chromecastplaylist.ui.theme import apply_theme, tokens

    sheet, palette = qapp.styleSheet(), qapp.palette()
    apply_theme(qapp, Theme[theme_name])
    try:
        window = make_window()
        window.set_now_playing_layout(NowPlayingLayout.BELOW)
        window.resize(*tokens.MIN_WINDOW)
        qtbot.waitUntil(lambda: window.height() == tokens.MIN_WINDOW[1], timeout=3000)
        window.playlist_view.select_button.setChecked(True)  # selection bar may add height
        assert window.minimumSizeHint().height() <= tokens.MIN_WINDOW[1]
        for page in View:
            window.sidebar.select(page)
            qtbot.waitUntil(lambda: window.splitter.sizes()[1] >= PANEL_MIN["below"], timeout=3000)
            assert window.minimumSizeHint().height() <= tokens.MIN_WINDOW[1], page
    finally:
        qapp.setStyleSheet(sheet)
        qapp.setPalette(palette)


@qdrag_deprecated
def test_below_panel_with_error_banner_showing(qtbot: Any, styled: Any, make_window: Any) -> None:
    from chromecastplaylist.ui.main_window import PANEL_MIN, NowPlayingLayout
    from chromecastplaylist.ui.theme import tokens

    window = make_window()
    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    window.resize(*tokens.MIN_WINDOW)
    window.banner.show_error("E_DEVICE_LOST")
    # Qt lays out lazily: the hint is only current once the queued layout requests ran.
    qtbot.waitUntil(lambda: window.minimumSizeHint().height() <= tokens.MIN_WINDOW[1], timeout=3000)
    for page in View:
        window.sidebar.select(page)
        qtbot.wait(50)
        assert window.splitter.sizes()[1] >= PANEL_MIN["below"], (page, window.splitter.sizes())


_LONG = " ".join(["The cast device stopped answering while the next item was loading."] * 4)


@qdrag_deprecated
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(
    ("code", "skipped", "long", "details"),
    [
        ("cast_device_lost", False, False, False),  # two actions, no Details
        ("cast_timeout", False, True, False),  # hint line, Retry missing (no device)
        ("transcode_failed", False, True, True),  # Retry + Settings + Details open
        ("media_not_found", True, True, True),  # skipped hint, long text, Details open
    ],
)
def test_banner_never_breaks_the_minimum_size(
    qtbot: Any,
    qapp: QApplication,
    make_window: Any,
    monkeypatch: pytest.MonkeyPatch,
    theme: str,
    code: str,
    skipped: bool,
    long: bool,
    details: bool,
) -> None:
    """M6.12.8: any banner (wrapped long text, hint, Details, two actions) leaves the window
    minimum at 800x560 and the Below panel at 220; the view pane scrolls instead, and every
    banner button stays inside the banner, inside the content."""
    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui import notices
    from chromecastplaylist.ui.main_window import PANEL_MIN, NowPlayingLayout
    from chromecastplaylist.ui.theme import apply_theme, tokens

    sheet, palette = qapp.styleSheet(), qapp.palette()
    apply_theme(qapp, Theme(theme))
    try:
        if long:
            monkeypatch.setattr(notices, "user_text", lambda _code, _detail=None: _LONG)
        window = make_window()
        window.set_now_playing_layout(NowPlayingLayout.BELOW)
        window.resize(*tokens.MIN_WINDOW)
        qtbot.waitUntil(lambda: window.size().toTuple() == tokens.MIN_WINDOW, timeout=3000)
        banner = window.banner
        banner.show_error(code, item_id="i1", skipped=skipped)
        if details:
            banner.details_button.click()
        assert banner.message.full_text == (_LONG if long else notices.user_text(code))
        for page in View:
            window.sidebar.select(page)
            qtbot.wait(50)
            hint = window.minimumSizeHint()
            assert hint.width() <= tokens.MIN_WINDOW[0], (page, hint)
            assert hint.height() <= tokens.MIN_WINDOW[1], (page, hint)
            assert window.splitter.sizes()[1] >= PANEL_MIN["below"], (page, window.splitter.sizes())
            assert window.content.rect().contains(banner.geometry())
            for button in (*banner.action_buttons, banner.dismiss_button, banner.copy_button):
                if not button.isHidden():
                    rect = QRect(button.mapTo(banner, QPoint(0, 0)), button.size())
                    assert banner.rect().contains(rect), (page, button.text())
            # The page keeps its own minimum; the pane scrolls to reach all of it.
            assert window.stack.height() >= window.stack.minimumSizeHint().height(), page
        banner.dismiss()
        qtbot.wait(50)
        assert window.view_pane.minimumHeight() == window.stack.minimumSizeHint().height()
        assert window.view_pane.focusPolicy() is Qt.FocusPolicy.NoFocus  # Tab order unchanged
    finally:
        qapp.setStyleSheet(sheet)
        qapp.setPalette(palette)


@qdrag_deprecated
@pytest.mark.parametrize("size", [(800, 600), (1100, 700)])
@pytest.mark.parametrize("below", [True, False])
def test_drop_frame_stays_inside_content_every_view(
    qtbot: Any, tmp_path: Path, window: MainWindow, size: tuple[int, int], below: bool
) -> None:
    from chromecastplaylist.ui.main_window import NowPlayingLayout

    window.set_now_playing_layout(NowPlayingLayout.BELOW if below else NowPlayingLayout.BESIDE)
    window.resize(*size)
    qtbot.waitUntil(lambda: window.size().toTuple() == size, timeout=3000)
    for page in View:
        window.sidebar.select(page)
        qtbot.wait(30)  # let the layout settle
        to_window(window, drag_event(QDragEnterEvent, QPoint(300, 300), urls(tmp_path / "a.mkv")))
        assert window.drop_frame.isVisible()
        assert window.content.rect().contains(window.drop_frame.geometry()), (page, size)
        assert window.drop_frame.geometry() == drop_frame_rect(window)
        window.drop_frame.hide()


@qdrag_deprecated
@pytest.mark.parametrize(
    ("current", "repeat", "gone", "expected"),
    [
        ("i0", RepeatMode.ALL, {0}, None),  # one item, missing: nothing present to name
        ("i0", RepeatMode.ALL, set(), "i0"),
        ("i1", RepeatMode.ONE, {0, 1, 2}, "i1"),
        ("i0", RepeatMode.ALL, {1, 2}, "i0"),
        ("i0", RepeatMode.OFF, {0, 1, 2}, None),
        ("zzz", RepeatMode.ALL, {0, 1}, "i2"),
    ],
)
def test_up_next_tester_edges(
    current: str | None, repeat: RepeatMode, gone: set[int], expected: str | None
) -> None:
    n = 1 if current == "i0" and repeat is RepeatMode.ALL and gone in ({0}, set()) else 3
    got = up_next(missing(*range(n), gone=gone), current, repeat)
    assert (got.item_id if got else None) == expected


@qdrag_deprecated
def test_queue_up_next_all_missing_and_nothing_playing(queue: QueueView) -> None:
    rows = tuple(entry(n, missing=True) for n in range(3))
    s = queue_snap()
    queue.show_state(dataclasses.replace(s, queue=QueueState(rows, None)))
    assert "Episode" not in queue.next_label.text()  # no file present to name
    rows = (entry(0, missing=True), entry(1))
    queue.show_state(dataclasses.replace(s, queue=QueueState(rows, None)))
    assert queue.next_label.text() == "Up next: Episode 1"  # nothing playing: first present file


@qdrag_deprecated
def test_queue_shuffled_note_with_empty_queue(queue: QueueView) -> None:
    queue.show_state(snap(info(n=0, shuffle=True)))
    assert queue.body.currentWidget() is queue.empty
    assert queue.meta.text().endswith(" · shuffled") or queue.meta.text() == "0 items · shuffled"
    queue.show_state(snap(info(n=0, shuffle=False)))
    assert "shuffled" not in queue.meta.text()


@qdrag_deprecated
def test_library_empty_state_keyboard_and_names(qtbot: Any, library: LibraryView) -> None:
    library.show()
    assert library.body.currentWidget() is library.empty
    for b in (library.empty_add_folder, library.empty_open_m3u):
        assert b.isVisible() and b.focusPolicy() != Qt.FocusPolicy.NoFocus and b.text()
    out: list[Any] = []
    library.actionRequested.connect(lambda a, p: out.append((a, p)))
    qtbot.keyClick(library.empty_add_folder, Qt.Key.Key_Space)
    qtbot.keyClick(library.empty_open_m3u, Qt.Key.Key_Space)
    assert out == [(LibraryAction.ADD_FOLDER, None), (LibraryAction.OPEN_M3U, None)]
    library.show_state(snap(info("p1", n=1)))  # first playlist arrives
    assert library.body.currentWidget() is library.scroll_area
    assert not library.empty_add_folder.isVisible()
    library.show_state(snap())  # and back
    assert library.body.currentWidget() is library.empty


@qdrag_deprecated
@pytest.mark.parametrize("theme_name", ["DARK", "LIGHT"])
def test_below_panel_220_with_a_playlist_and_a_current_item(
    qtbot: Any, qapp: QApplication, make_window: Any, theme_name: str
) -> None:
    """D8: a stack is as tall as its tallest page; the list page must not set the minimum."""
    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.main_window import PANEL_MIN, NowPlayingLayout
    from chromecastplaylist.ui.theme import apply_theme, tokens

    sheet, palette = qapp.styleSheet(), qapp.palette()
    apply_theme(qapp, Theme[theme_name])
    try:
        window = make_window()
        window.set_now_playing_layout(NowPlayingLayout.BELOW)
        window.resize(*tokens.MIN_WINDOW)
        qtbot.waitUntil(lambda: window.height() == tokens.MIN_WINDOW[1], timeout=3000)
        window.bridge.snapshot = snap(
            info("p1", n=30), current="i2", state=PlayerState.PLAYING, mode=PlayMode.DIRECT
        )
        window._render_all()
        for page in View:
            window.sidebar.select(page)
            qtbot.wait(100)
            assert window.splitter.sizes()[1] >= PANEL_MIN["below"], (page, window.splitter.sizes())
            assert window.minimumSizeHint().height() <= tokens.MIN_WINDOW[1], page
        # usable at the minimum: the list shows rows, scrolls and selects
        window.sidebar.select(View.PLAYLIST)
        lst = window.playlist_view.list
        assert window.playlist_view.body.currentWidget() is lst
        qtbot.waitUntil(lambda: lst.verticalScrollBar().maximum() > 0, timeout=3000)
        assert lst.viewport().height() > 0
        lst.verticalScrollBar().setValue(lst.verticalScrollBar().maximum())
        last = lst.model().index(lst.model().rowCount() - 1)
        lst.setCurrentIndex(last)
        assert lst.currentIndex().row() == 29
    finally:
        qapp.setStyleSheet(sheet)
        qapp.setPalette(palette)


@qdrag_deprecated
def test_clamped_label_ellipsis_tooltip_and_restore(qtbot: Any) -> None:
    from chromecastplaylist.ui.notices import ClampedLabel

    label = ClampedLabel(3)
    qtbot.addWidget(label)
    label.resize(200, 200)
    label.show()  # resize events reach a shown label only
    label.set_full_text("Short.")
    assert label.text() == "Short." and label.toolTip() == ""
    label.set_full_text(_LONG)
    lines = label.text().split("\n")
    assert len(lines) == 3 and lines[-1].endswith("…")
    assert label.toolTip() == _LONG and label.accessibleName() == _LONG
    assert all(label.fontMetrics().horizontalAdvance(line) <= 200 for line in lines)
    label.resize(4000, 200)  # wide enough: the whole text again
    assert label.text() == _LONG and label.toolTip() == ""


# ---- M6.12.8 tester probes (T2) ------------------------------------------------------------


def _settled(qtbot: Any, window: MainWindow) -> None:
    from chromecastplaylist.ui.theme import tokens

    qtbot.waitUntil(lambda: window.minimumSizeHint().width() <= tokens.MIN_WINDOW[0], timeout=3000)
    qtbot.wait(50)


@qdrag_deprecated
@pytest.mark.parametrize("layout", ["below", "beside", "overlay"])
def test_banner_cycles_resizes_and_layouts_keep_the_minimum(
    qtbot: Any, make_window: Any, layout: str
) -> None:
    from chromecastplaylist.ui.main_window import NowPlayingLayout
    from chromecastplaylist.ui.theme import tokens

    window = make_window()
    window.set_now_playing_layout(NowPlayingLayout(layout))
    window.resize(1100, 700)
    qtbot.wait(50)
    stack_min = lambda: window.stack.minimumSizeHint().height()  # noqa: E731
    for code in ("cast_timeout", "cast_taken_over", "cast_device_lost", "transcode_failed"):
        window.banner.show_error(code, item_id="i1")
        for size in ((800, 560), (1100, 700), (800, 560)):
            for _ in range(3):  # a drag sends several resizes; one call may be clamped (T2 note)
                window.resize(*size)
                qtbot.wait(100)
            if size == (800, 560):
                _settled(qtbot, window)
                assert window.size().toTuple() == size, (layout, code, window.size())
            assert window.minimumSizeHint().width() <= (800 if size[0] == 800 else 1100)
            assert window.minimumSizeHint().width() <= 800 or size[0] > 800, (layout, code, size)
            assert window.minimumSizeHint().height() <= 560, (layout, code, size)
        window.banner.dismiss()
        qtbot.wait(50)
        assert window.view_pane.minimumHeight() == stack_min(), (layout, code)
    assert tokens.MIN_WINDOW == (800, 560)


@qdrag_deprecated
def test_banner_hidden_by_released_state_restores_the_pane(qtbot: Any, make_window: Any) -> None:
    window = make_window()
    window.banner.show_error("cast_taken_over")
    qtbot.wait(50)
    shrunk = window.view_pane.minimumHeight()
    window._clear_released_banner()  # nothing derived: the takeover banner goes
    qtbot.wait(50)
    assert window.banner.isHidden()
    assert window.view_pane.minimumHeight() > shrunk
    assert window.view_pane.minimumHeight() == window.stack.minimumSizeHint().height()


@qdrag_deprecated
def test_tab_order_has_no_view_pane_stop_and_toast_and_frame_stay_put(
    qtbot: Any, make_window: Any
) -> None:
    from chromecastplaylist.ui.main_window import NowPlayingLayout

    window = make_window()
    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    window.resize(800, 560)
    qtbot.wait(50)
    window.banner.show_error("transcode_failed", item_id="i1")
    window.banner.details_button.click()
    qtbot.wait(50)
    # Tab chain from the first banner button: never lands on the scroll area or its viewport.
    seen = []
    widget = window.banner.action_buttons[0]
    for _ in range(60):
        widget = widget.nextInFocusChain()
        if widget.focusPolicy() & Qt.FocusPolicy.TabFocus and widget.isVisible():
            seen.append(widget)
    assert window.view_pane not in seen and window.view_pane.viewport() not in seen
    assert window.view_pane.focusPolicy() is Qt.FocusPolicy.NoFocus
    # Toast sits inside the content, banner visible.
    window.toast.show_message("Nothing loaded")
    qtbot.wait(50)
    assert window.content.rect().contains(window.toast.geometry())
    window.toast.hide()
    # Drop frame follows the (scrolling) pane and stays inside the content.
    window.show_drop_frame()
    frame = window.drop_frame.geometry()
    assert window.content.rect().contains(frame)
    pane = QRect(window.view_pane.mapTo(window.content, QPoint(0, 0)), window.view_pane.size())
    assert frame.contains(pane.adjusted(0, 0, -1, -1))
    window.drop_frame.hide()


@qdrag_deprecated
def test_single_long_word_and_accessible_text(qtbot: Any) -> None:
    from chromecastplaylist.ui.notices import ClampedLabel

    label = ClampedLabel(3)
    qtbot.addWidget(label)
    label.resize(200, 100)
    label.show()
    word = "x" * 500
    label.set_full_text(word)
    assert label.text().count("\n") <= 2
    assert label.accessibleName() == word
    assert label.toolTip() in (word, "")
    label.set_full_text("")
    assert label.text() == "" and label.toolTip() == ""
    label.resize(0, 0)  # degenerate width must not loop or crash
    label.set_full_text("a b c " * 50)


@qdrag_deprecated
def test_banner_with_very_long_hint_and_details_open_probe(
    qtbot: Any, make_window: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 3-sentence hint with Details open still keeps the minimum and the panel."""
    from chromecastplaylist.ui import notices
    from chromecastplaylist.ui.main_window import NowPlayingLayout

    monkeypatch.setattr(
        notices, "error_hint", lambda *_a, **_k: "A fairly long hint sentence that wraps. " * 3
    )
    window = make_window()
    window.set_now_playing_layout(NowPlayingLayout.BELOW)
    window.resize(800, 560)
    qtbot.wait(50)
    window.banner.show_error("transcode_failed", item_id="i1")
    window.banner.details_button.click()
    qtbot.wait(100)
    _settled(qtbot, window)
    assert window.minimumSizeHint().height() <= 560
    assert window.splitter.sizes()[1] >= 220, window.splitter.sizes()


# ----------------------------------------------------------------------
# M6.12.9 polish: single resize with a banner, Library cards Beside, row badge click, badge
# icons, the panel's inline delay row, locale step labels, preview backdrop, Details focus ring.

COMMA = QLocale("ro_RO")
DOT = QLocale("en_US")


# ---- 9a: one resize from 1100 to 800 with a banner up ------------------------------------------


@pytest.mark.parametrize("theme", [None, Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("layout", list(NowPlayingLayout))
@pytest.mark.parametrize("code", ["cast_timeout", "cast_device_lost", "transcode_failed"])
def test_single_resize_to_minimum_with_banner(
    qtbot: Any, themed: Any, make_window: Any, theme: Theme | None, layout: Any, code: str
) -> None:
    if theme is not None:
        themed(theme)
    window = make_window()
    window.set_now_playing_layout(layout)
    window.resize(1100, 700)
    qtbot.waitUntil(lambda: window.size().toTuple() == (1100, 700), timeout=3000)
    window.banner.show_error(code, item_id="i1")
    qtbot.wait(50)
    window.resize(800, 560)  # one call, as a maximise-restore or a tiling WM sends
    assert window.size().toTuple() == (800, 560)
    qtbot.wait(50)
    assert window.size().toTuple() == (800, 560)
    assert window.minimumSizeHint().width() <= 800


# ---- 9b: Library cards in a narrow column ------------------------------------------------------


@pytest.mark.parametrize("width", [1000, 1100, 1400])
def test_library_cards_never_scroll_sideways_beside(
    qtbot: Any, themed: Any, make_window: Any, width: int
) -> None:
    themed(Theme.LIGHT)
    window = make_window()
    window.bridge.snapshot = snap(
        info("p1", n=3, name="Movies"), info("p2", n=2, name="A long playlist name " * 4)
    )
    window._render_all()
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.sidebar.select(View.LIBRARY)
    window.resize(width, 700)
    qtbot.waitUntil(lambda: window.size().toTuple() == (width, 700), timeout=3000)
    qtbot.wait(100)
    library = window.library_view
    viewport = library.scroll_area.viewport()
    assert library.scroll_area.horizontalScrollBar().maximum() == 0
    assert library.card_box.width() <= viewport.width()
    for card in library.cards.values():
        assert card.compact is (viewport.width() < card.wide_width())
        for button in card.buttons:  # "Save as M3U..." included, never cut
            rect = QRect(button.mapTo(viewport, QPoint(0, 0)), button.size())
            assert viewport.rect().contains(rect), (width, button.text(), rect)
            assert button.width() >= button.minimumSizeHint().width()
    if width <= 1100:  # the list column is 400-500 px: the buttons go under the name
        assert all(card.compact for card in library.cards.values())
    else:
        assert not any(card.compact for card in library.cards.values())


def test_library_card_reflows_both_ways(qtbot: Any) -> None:
    card = LibraryCard("Name", "1 item")
    qtbot.addWidget(card)
    for label in ("Open", "Rename", "Delete", "Save as M3U..."):
        card.add_button(QPushButton(label))
    card.show()
    wide = card.minimumSizeHint().width()
    card.set_compact(True)
    assert card.compact and card.minimumSizeHint().width() < wide
    card.resize(400, card.sizeHint().height())
    qtbot.wait(10)
    rows = {b.mapTo(card, QPoint(0, 0)).y() for b in card.buttons}
    assert len(rows) == 2  # Open, Rename / Delete, Save as
    card.set_compact(False)
    card.resize(800, card.sizeHint().height())
    qtbot.wait(10)
    assert len({b.mapTo(card, QPoint(0, 0)).y() for b in card.buttons}) == 1
    assert [b.text() for b in card.buttons] == ["Open", "Rename", "Delete", "Save as M3U..."]


# ---- 9c: the current row's mode badge opens "Why transcoding?" ---------------------------------


def badge_centre(lst: Any, row: int) -> QPoint | None:
    option = QStyleOptionViewItem()
    option.rect = lst.visualRect(lst.model().index(row))
    option.font = lst.font()
    entry_ = lst.playlist_model().entries[row]
    mode = lst.playlist_model().mode_of(entry_)
    pills, _ = lst.row_delegate.badge_layout(option, entry_, mode)
    return pills[0][0].center() if pills else None


def test_current_row_badge_click_asks_for_why(qtbot: Any, view: Any, got: list[Any]) -> None:
    rows = (entry(0), entry(1, mode=PlayMode.REMUX), entry(2))
    pl = dataclasses.replace(info(), entries=rows)
    view.show_state(snap(pl, current="i0", state=PlayerState.PLAYING, mode=PlayMode.DIRECT))
    point = badge_centre(view.list, 0)
    assert point is not None
    click(view, point)
    assert got == [Target.WHY]
    other = badge_centre(view.list, 1)  # a remembered mode, not the live plan: no panel
    assert other is not None
    click(view, other)
    assert got == [Target.WHY]
    assert view.selected_ids() == ["i1"]  # the click selects as usual
    title = view.list.visualRect(view.model.index(0)).adjusted(80, 0, 0, 0).topLeft()
    click(view, title + QPoint(0, 20))  # the title, not the badge
    assert got == [Target.WHY]


def test_badge_click_needs_the_active_playlist_and_a_badge(
    qtbot: Any, view: Any, got: list[Any]
) -> None:
    other = info("p2", name="Other")
    view.show_state(snap(info(), other))  # the view shows p1
    view.show_state(snap(info(), other, active="p2", current="i0", mode=PlayMode.REMUX))
    assert view.model.playlist_id == "p1" and view.model.current_id is None
    assert badge_centre(view.list, 0) is None  # no plan, no badge on rows that never played
    view.show_state(snap(info(), current="i0", mode=None))
    assert badge_centre(view.list, 0) is None
    view.show_state(snap(info(), current="i0", mode=PlayMode.DIRECT))
    assert badge_centre(view.list, 0) is not None
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 230, 44)  # too narrow: the badges are dropped, nothing to hit
    option.font = view.list.font()
    delegate = view.list.row_delegate
    assert delegate.badge_layout(option, view.model.entries[0], PlayMode.DIRECT)[0] == []
    assert not delegate._on_why_badge(option, view.model.index(0), QPoint(200, 22))
    assert got == []


def test_queue_badge_click_and_window_opens_the_panel(
    qtbot: Any, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = snap(info(), current="i1", state=PlayerState.PLAYING, mode=PlayMode.REMUX)
    window.bridge.snapshot = s
    window._render_all()
    window.sidebar.select(View.QUEUE)
    qtbot.wait(20)
    queue: QueueView = window.queue_view
    point = badge_centre(queue.list, 1)
    assert point is not None
    viewport = queue.list.viewport()
    qtbot.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=point)
    assert window.plan_dialog is not None and window.plan_dialog.isVisible()
    assert window.plan_dialog.badge.text() == "Remux"
    window.plan_dialog.close()
    window.sidebar.select(View.PLAYLIST)
    qtbot.wait(20)
    point = badge_centre(window.playlist_view.list, 1)
    assert point is not None
    qtbot.mouseClick(window.playlist_view.list.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert window.plan_dialog.isVisible()


def test_badge_paint_and_hit_test_share_one_layout(qtbot: Any, view: Any) -> None:
    rows = (entry(0, audio_language="fre", subtitle_language="eng"),)
    view.show_state(
        snap(dataclasses.replace(info(), entries=rows), current="i0", mode=PlayMode.REMUX)
    )
    option = QStyleOptionViewItem()
    option.rect = view.list.visualRect(view.model.index(0))
    option.font = view.list.font()
    pills, title_right = view.list.row_delegate.badge_layout(
        option, view.model.entries[0], PlayMode.REMUX
    )
    assert [p[1] for p in pills] == ["Remux", "A FRE", "S ENG"]
    assert pills[0][2] == BADGE_ICONS[PlayMode.REMUX][0]
    assert title_right < pills[0][0].left()
    assert all(a[0].right() < b[0].left() for a, b in itertools.pairwise(pills))


# ---- 9d: the panel and dialog badges carry the mode icon ----------------------------------------


def _closest(image: QImage, rect: QRect, want: QColor) -> int:
    """The smallest RGB distance to ``want`` inside ``rect`` (thin glyphs are antialiased)."""
    return min(
        abs(c.red() - want.red()) + abs(c.green() - want.green()) + abs(c.blue() - want.blue())
        for x in range(rect.left(), rect.right() + 1)
        for y in range(rect.top(), rect.bottom() + 1)
        for c in (image.pixelColor(x, y),)
    )


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("mode", list(PlayMode))
def test_mode_badge_paints_its_icon(qtbot: Any, themed: Any, theme: Theme, mode: PlayMode) -> None:
    themed(theme)
    badge = ModeBadge()
    qtbot.addWidget(badge)
    badge.set_mode(mode)
    badge.show()
    qtbot.waitExposed(badge)
    assert badge.text() and badge.accessibleName().startswith(badge.text())
    image = badge.grab().toImage()
    scheme = "dark" if theme is Theme.DARK else "light"
    tone = color(scheme, BADGE_ICONS[mode][1])
    icon_area = QRect(8, (badge.height() - 12) // 2, 12, 12)
    badge.mode = None  # the same pill without its icon
    bare = badge.grab().toImage()
    assert _closest(image, icon_area, tone) < _closest(bare, icon_area, tone), mode
    # the text starts after the icon: the padding keeps them apart
    assert badge.contentsRect().left() >= 8 + 12 + 4


def test_panel_and_dialog_use_the_icon_badge(qtbot: Any) -> None:
    from chromecastplaylist.ui.player import NowPlayingView

    dialog = PlanDialog()
    qtbot.addWidget(dialog)
    dialog.show_plan(plan_info(PlayMode.AUDIO_TRANSCODE), None)
    assert isinstance(dialog.badge, ModeBadge) and dialog.badge.mode is PlayMode.AUDIO_TRANSCODE
    assert dialog.badge.property("badge") == "audio"
    panel = NowPlayingView()
    qtbot.addWidget(panel)
    assert isinstance(panel.badge, ModeBadge)


# ---- 9e: inline delay row in the now-playing panel ----------------------------------------------


@pytest.fixture
def delay_row(qtbot: Any) -> tuple[DelayRow, list[Command]]:
    row = DelayRow()
    row.setLocale(DOT)
    qtbot.addWidget(row)
    out: list[Command] = []
    row.commandRequested.connect(out.append)
    return row, out


def test_delay_row_steps_are_debounced(qtbot: Any, delay_row: Any) -> None:
    row, out = delay_row
    row.show_tracks(SUBS_ON, True)
    assert row.isEnabled() and row.value.text() == "+0.0 s"
    assert [b.text() for b, _ in row.buttons] == ["-1", "-0.1", "+0.1", "+1"]
    assert row.buttons[0][0].accessibleName() == "Subtitle delay -1 s"
    for button, step in row.buttons:
        if step > 0:
            button.click()
    row.buttons[2][0].click()
    assert out == [] and row.value.text() == "+1.2 s"
    with qtbot.waitSignal(row.commandRequested, timeout=2000):
        pass
    assert out == [SetSubtitleDelay(1200)]
    row.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=1200), True)  # echo
    row.buttons[0][0].click()
    row.buttons[3][0].click()  # back to where the core is: nothing to send
    qtbot.wait(600)
    assert out == [SetSubtitleDelay(1200)]


def test_delay_row_pending_value_wins_and_echo_shows_when_idle(qtbot: Any, delay_row: Any) -> None:
    row, out = delay_row
    row.show_tracks(SUBS_ON, True)
    row.buttons[1][0].click()  # -0.1 pending
    row.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=5000), True)  # old echo
    assert row.value.text() == "-0.1 s"
    with qtbot.waitSignal(row.commandRequested, timeout=2000):
        pass
    assert out == [SetSubtitleDelay(-100)]
    row.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=2500), True)
    assert row.value.text() == "+2.5 s"


def test_delay_row_limits_and_disabled_states(qtbot: Any, delay_row: Any) -> None:
    row, out = delay_row
    row.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=599_500), True)
    row.buttons[3][0].click()
    row.buttons[3][0].click()
    assert row.value_ms == 600_000
    row.show_tracks(TRACKS, True)  # subtitles turned off while a change is pending
    assert not row.isEnabled() and row.toolTip() == "Turn subtitles on to adjust the delay"
    qtbot.wait(600)
    assert out == []
    assert row.value.text() == "+0.0 s"
    row.show_tracks(SUBS_ON, False)  # no device, or a switch running
    assert not row.isEnabled()
    row.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=-700_000), True)
    row.buttons[0][0].click()
    assert row.value_ms == -600_000


def test_window_panel_delay_row_reaches_the_core(
    qtbot: Any,
    core: Core,
    bridge: CoreBridge,
    window: MainWindow,
    sent: list[Command],
    clock: Any,
) -> None:
    row = window.now_playing.delay_row
    push(qtbot, core, bridge, with_tracks(SUBS_ON, state=PlayerState.LOADING))
    assert row.isEnabled()
    row.buttons[3][0].click()
    with qtbot.waitSignal(row.commandRequested, timeout=2000):
        pass
    assert sent == [SetSubtitleDelay(1000)]
    item = bridge.snapshot.queue.current_item_id
    bridge.memory = UiMemory(SwitchKind.DELAY, item, clock.now, switch_started=True)
    window._render_player()
    assert not row.isEnabled()  # "Applying delay..."
    push(qtbot, core, bridge, with_tracks(SUBS_ON, selected=None))
    assert not row.isEnabled()


@pytest.mark.parametrize("layout", [NowPlayingLayout.BELOW, NowPlayingLayout.BESIDE])
def test_delay_row_fits_the_panel(
    qtbot: Any, themed: Any, make_window: Any, layout: NowPlayingLayout
) -> None:
    from chromecastplaylist.ui.main_window import PANEL_MIN

    themed(Theme.DARK)
    window = make_window()
    window.set_now_playing_layout(layout)
    size = (800, 560) if layout is NowPlayingLayout.BELOW else (1000, 700)
    window.resize(*size)
    qtbot.waitUntil(lambda: window.size().toTuple() == size, timeout=3000)
    qtbot.wait(100)
    row = window.now_playing.delay_row
    panel = window.panel
    assert row.isVisible()
    for widget in (*(b for b, _ in row.buttons), row.value, row.caption):
        rect = QRect(widget.mapTo(panel, QPoint(0, 0)), widget.size())
        assert panel.rect().contains(rect), (layout, widget)
        assert widget.width() >= widget.minimumSizeHint().width()
    if layout is NowPlayingLayout.BELOW:
        assert window.splitter.sizes()[1] >= PANEL_MIN["below"]
    else:
        assert window.splitter.sizes()[1] <= 340  # the panel did not grow past its default


# ---- 9g: step labels follow the locale ----------------------------------------------------------


@pytest.mark.parametrize(
    ("locale", "steps", "value"),
    [
        (DOT, ["-1 s", "-0.1 s", "+0.1 s", "+1 s"], "+1.5 s"),
        (COMMA, ["-1 s", "-0,1 s", "+0,1 s", "+1 s"], "+1,5 s"),
    ],
)
def test_dialog_step_labels_follow_the_spin_box_locale(
    qtbot: Any, locale: QLocale, steps: list[str], value: str
) -> None:
    dialog = SubtitleDialog()
    qtbot.addWidget(dialog)
    dialog.setLocale(locale)  # a LocaleChange relabels the steps
    dialog.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=1500))
    assert [b.text() for b, _ in dialog.delay_buttons] == steps
    assert dialog.delay.text() == value
    assert dialog.delay_buttons[1][0].accessibleName() == f"Delay {steps[1]}"


def test_dialog_built_under_a_comma_default_locale(qtbot: Any) -> None:
    default = QLocale()
    QLocale.setDefault(COMMA)
    try:
        dialog = SubtitleDialog()
        qtbot.addWidget(dialog)
        dialog.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=-1500))
        assert dialog.delay.text() == "-1,5 s"
        assert dialog.delay_buttons[2][0].text() == "+0,1 s"
        row = DelayRow()
        qtbot.addWidget(row)
        row.show_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=-1500), True)
        assert row.value.text() == "-1,5 s" and row.buttons[1][0].text() == "-0,1"
    finally:
        QLocale.setDefault(default)


def test_signed_seconds_and_step_text() -> None:
    assert signed_seconds(DOT, 0.0) == "+0.0"
    assert signed_seconds(DOT, -0.05) in ("-0.1", "-0.0")
    assert signed_seconds(COMMA, 600.0) == "+600,0"
    assert step_text(DOT, -1.0) == "-1 s" and step_text(COMMA, 0.1) == "+0,1 s"
    assert step_text(DOT, 1.0, "") == "+1"


# ---- 9f: burn-in note stays on one line, with the tooltip ---------------------------------------


def test_menu_rows_are_one_line_so_the_note_stays_inline(qtbot: Any) -> None:
    """The reason recorded for 9f: a QMenu item draws one line, a newline does not add one."""
    one, two = QMenu(), QMenu()
    qtbot.addWidget(one)
    qtbot.addWidget(two)
    one.addAction("English - PGS")
    two.addAction("English - PGS\nBurned into the video, restarts playback")
    assert two.sizeHint().height() == one.sizeHint().height()


# ---- 9h: preview backdrop -----------------------------------------------------------------------


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_preview_sits_on_a_dark_backdrop_in_both_themes(
    qtbot: Any, themed: Any, theme: Theme
) -> None:
    themed(theme)
    preview = StylePreview()
    qtbot.addWidget(preview)
    image = preview.grab().toImage()
    corner = image.pixelColor(2, 2)
    # M6.16.4 (spec 5.8.1) replaced the flat dark ``bg`` with a dark scene: gradient from the
    # dark ``track`` at the top; still dark in both themes
    assert corner.lightness() < 110
    assert abs(corner.red() - color("dark", "track").red()) < 8


# ---- 9i: the collapsed Details button's focus ring is rounded ----------------------------------


def test_details_button_is_tall_enough_for_its_radius(qtbot: Any, themed: Any) -> None:
    from chromecastplaylist.ui.theme.tokens import RADIUS

    themed(Theme.DARK)
    dialog = PlanDialog()
    qtbot.addWidget(dialog)
    dialog.show_plan(plan_info(PlayMode.VIDEO_TRANSCODE), "ffmpeg x")
    dialog.show()
    qtbot.waitExposed(dialog)
    button = dialog.details_button
    for checked in (False, True, False):
        button.setChecked(checked)
        qtbot.wait(10)
        # Qt draws a QSS radius only when it fits in half the height
        assert button.height() >= 2 * RADIUS["md"], (checked, button.height())
    button.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.wait(10)
    image = button.grab().toImage()
    focus = color("dark", "accent-border")
    corner = image.pixelColor(0, 0)
    assert corner != focus  # a rounded ring leaves the corner pixel unpainted


def test_panel_body_scrolls_instead_of_raising_the_minimum(
    qtbot: Any, themed: Any, make_window: Any
) -> None:
    """With the delay row, Beside at 1000 x 560 with a banner needs more than the panel has:
    the panel body scrolls (no Tab stop, the panel's own fill shows through)."""
    themed(Theme.DARK)
    window = make_window()
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.resize(1000, 560)
    window.banner.show_error("cast_timeout", item_id="i1")
    qtbot.waitUntil(lambda: window.size().toTuple() == (1000, 560), timeout=3000)
    qtbot.wait(100)
    assert window.minimumSizeHint().height() <= 560
    body = window.panel_body
    assert body.widget() is window.now_playing
    assert body.focusPolicy() is Qt.FocusPolicy.NoFocus
    assert not body.viewport().autoFillBackground()
    assert not window.now_playing.autoFillBackground()
    bar = body.verticalScrollBar()
    bar.setValue(bar.maximum())  # the delay row can be scrolled into view
    row = window.now_playing.delay_row
    top = row.mapTo(body.viewport(), QPoint(0, 0)).y()
    assert top >= 0 and top + row.height() <= body.viewport().height()


# ----------------------------------------------------------------------
# Tester additions for M6.12.9: resize sequences, panel scroll area, Library names, Tab order.


@pytest.mark.parametrize("layout", list(NowPlayingLayout))
@pytest.mark.parametrize("code", ["cast_taken_over", "media_not_found", "cast_timeout"])
def test_resize_back_and_forth_one_call_each(
    qtbot: Any, make_window: Any, layout: Any, code: str
) -> None:
    window = make_window()
    window.set_now_playing_layout(layout)
    window.banner.show_error(code, item_id="i1")
    for w in (1100, 800, 1100, 800, 1100, 800):
        window.resize(w, 600)
        assert window.size().width() == w, (w, window.size())
        qtbot.wait(30)
        assert window.size().width() == w


@pytest.mark.parametrize(
    ("layout", "size"),
    [
        (NowPlayingLayout.BELOW, (800, 560)),
        (NowPlayingLayout.BESIDE, (1000, 560)),
        (NowPlayingLayout.BESIDE, (1100, 560)),
    ],
)
def test_panel_body_fits_or_scrolls_with_banner(
    qtbot: Any, make_window: Any, layout: Any, size: tuple[int, int]
) -> None:
    window = make_window()
    window.set_now_playing_layout(layout)
    window.banner.show_error("cast_timeout", item_id="i1")
    window.resize(*size)
    qtbot.waitUntil(lambda: window.size().toTuple() == size, timeout=3000)
    qtbot.wait(100)
    assert window.minimumSizeHint().height() <= size[1]
    body = window.panel_body
    assert body.horizontalScrollBar().maximum() == 0
    if layout is NowPlayingLayout.BELOW:
        assert body.verticalScrollBar().maximum() == 0  # nothing hidden
    row = window.now_playing.delay_row
    body.verticalScrollBar().setValue(body.verticalScrollBar().maximum())
    top = row.mapTo(body.viewport(), QPoint(0, 0)).y()
    assert top >= 0 and top + row.height() <= body.viewport().height()


@pytest.mark.parametrize("name", ["", "x", "n" * 50, "L" * 300])
def test_library_card_names_never_cut_buttons(qtbot: Any, make_window: Any, name: str) -> None:
    window = make_window()
    window.bridge.snapshot = snap(info("p1", n=2, name=name))
    window._render_all()
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.sidebar.select(View.LIBRARY)
    for w in (1000, 1400, 1000, 1100):
        window.resize(w, 700)
        qtbot.waitUntil(lambda w=w: window.size().width() == w, timeout=3000)
        qtbot.wait(60)
        lib = window.library_view
        vp = lib.scroll_area.viewport()
        assert lib.scroll_area.horizontalScrollBar().maximum() == 0
        for card in lib.cards.values():
            for b in card.buttons:
                rect = QRect(b.mapTo(vp, QPoint(0, 0)), b.size())
                assert vp.rect().contains(rect), (w, b.text())


def test_compact_card_tab_order(qtbot: Any, make_window: Any) -> None:
    window = make_window()
    window.bridge.snapshot = snap(info("p1", n=2, name="Movies"))
    window._render_all()
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    window.sidebar.select(View.LIBRARY)
    window.resize(1000, 700)
    qtbot.wait(100)
    card = next(iter(window.library_view.cards.values()))
    assert card.compact
    first = card.buttons[0]
    order = [first]
    w = first.nextInFocusChain()
    while w is not first and len(order) < 200:
        if w in card.buttons:
            order.append(w)
        w = w.nextInFocusChain()
    assert [b.text() for b in order] == [b.text() for b in card.buttons]
    assert [b.text() for b in card.buttons][:3] == ["Open", "Rename", "Delete"]


def test_badge_edges_and_track_badges(qtbot: Any, view: Any, got: list[Any]) -> None:
    import dataclasses

    from PySide6.QtWidgets import QStyleOptionViewItem

    from chromecastplaylist.core.events import PlayerState
    from chromecastplaylist.core.models import PlayMode
    from chromecastplaylist.ui.notices import Target
    from helpers.ui import click, entry

    rows = (entry(0, audio_language="fre", subtitle_language="eng"),)
    view.show_state(
        snap(
            dataclasses.replace(info(), entries=rows),
            current="i0",
            state=PlayerState.PLAYING,
            mode=PlayMode.REMUX,
        )
    )
    option = QStyleOptionViewItem()
    option.rect = view.list.visualRect(view.model.index(0))
    option.font = view.list.font()
    pills, _ = view.list.row_delegate.badge_layout(option, view.model.entries[0], PlayMode.REMUX)
    mode_rect, a_rect, s_rect = (p[0] for p in pills)
    click(view, mode_rect.topLeft())  # 1 px inside, inclusive corner
    click(view, mode_rect.bottomRight())
    assert got == [Target.WHY, Target.WHY]
    click(view, mode_rect.topLeft() + QPoint(-1, 0))  # just outside
    click(view, mode_rect.bottomRight() + QPoint(1, 0))
    click(view, mode_rect.bottomRight() + QPoint(0, 1))
    click(view, a_rect.center())  # the A and S badges are not the mode badge
    click(view, s_rect.center())
    assert got == [Target.WHY, Target.WHY]


# ---- designer review regressions (D1, D2) ------------------------------------------------------


def _settle(qtbot: Any, window: Any, size: tuple[int, int]) -> None:
    window.resize(*size)
    qtbot.waitUntil(lambda: window.size().toTuple() == size, timeout=3000)
    qtbot.wait(100)


def _assert_fits_and_stacked(window: Any) -> None:
    npv, body = window.now_playing, window.panel_body
    assert npv.width() <= body.viewport().width(), (npv.width(), body.viewport().width())
    assert body.horizontalScrollBar().maximum() == 0
    assert npv._row.direction() == QBoxLayout.Direction.TopToBottom  # D1: thumbnail stacked
    for w in (npv.stop_button, npv.audio_button, npv.subtitles_button):
        r = QRect(w.mapTo(body.viewport(), QPoint(0, 0)), w.size())
        assert body.viewport().rect().contains(r), w.text()


@pytest.mark.parametrize("via_below", [False, True])
def test_d1_beside_panel_fits_viewport_and_stacks(
    qtbot: Any, core: Any, bridge: Any, make_window: Any, via_below: bool
) -> None:
    window = make_window()
    push(qtbot, core, bridge, with_tracks(SUBS_ON))
    if via_below:
        window.set_now_playing_layout(NowPlayingLayout.BELOW)
        _settle(qtbot, window, (800, 560))
    window.set_now_playing_layout(NowPlayingLayout.BESIDE)
    _settle(qtbot, window, (1000, 700))
    _assert_fits_and_stacked(window)
    if via_below:  # and back again
        window.set_now_playing_layout(NowPlayingLayout.BELOW)
        _settle(qtbot, window, (800, 560))
        assert window.now_playing._row.direction() == QBoxLayout.Direction.LeftToRight
        window.set_now_playing_layout(NowPlayingLayout.BESIDE)
        _settle(qtbot, window, (1000, 700))
        _assert_fits_and_stacked(window)


def test_d2_overlay_800_keeps_delay_row_visible(
    qtbot: Any, core: Any, bridge: Any, make_window: Any
) -> None:
    window = make_window()
    push(qtbot, core, bridge, with_tracks(SUBS_ON))
    window.set_now_playing_layout(NowPlayingLayout.OVERLAY)
    _settle(qtbot, window, (800, 560))
    window.panel.show()
    qtbot.wait(100)
    npv, body = window.now_playing, window.panel_body
    # audio and subtitles share a row; the delay row is not pushed below the fold
    assert npv._tracks.direction() == QBoxLayout.Direction.LeftToRight
    row = npv.delay_row
    assert row.isVisible()
    top = row.mapTo(body.viewport(), QPoint(0, 0)).y()
    assert top >= 0 and top + row.height() <= body.viewport().height()


@pytest.mark.parametrize("layout", [NowPlayingLayout.BELOW, NowPlayingLayout.BESIDE])
def test_extreme_delay_label_keeps_buttons_in_the_panel(
    qtbot: Any, core: Any, bridge: Any, make_window: Any, layout: Any, themed: Any
) -> None:
    import dataclasses

    themed(UiTheme.DARK)
    window = make_window()
    window.set_now_playing_layout(layout)
    _settle(qtbot, window, (800, 560) if layout is NowPlayingLayout.BELOW else (1000, 700))
    row = window.now_playing.delay_row
    pos = []
    for ms in (0, -600_000, 599_900):
        push(qtbot, core, bridge, with_tracks(dataclasses.replace(SUBS_ON, subtitle_delay_ms=ms)))
        qtbot.wait(50)
        pos.append([b.x() for b, _ in row.buttons])
        for w in (*(b for b, _ in row.buttons), row.value, row.caption):
            r = QRect(w.mapTo(window.panel, QPoint(0, 0)), w.size())
            assert window.panel.rect().contains(r), (ms, w)
            assert w.width() >= w.minimumSizeHint().width(), (ms, w)
    assert row.value.text() in ("+599,9 s", "+599.9 s")
    # known polish: the + buttons move ~15 px as the label grows (not asserted); they stay inside
    assert max(pos[1][-1], pos[2][-1]) - pos[0][-1] < 40, pos


# ----------------------------------------------------------------------
# M7.23.1: the desktop playlist and queue row bar follows the live position while playing;
# a position tick repaints only the current row.

ROWS = (
    QueueEntry("a", "A", 100.0, resume_position=10.0),
    QueueEntry("b", "B", 200.0, resume_position=50.0),
    QueueEntry("c", "C", None),
)


def model_with(state: PlayerState, current: str | None = "b") -> PlaylistModel:
    model = PlaylistModel()
    model.set_rows("p1", ROWS)
    model.set_play(current, state, None)
    return model


@pytest.mark.parametrize(
    ("state", "progress", "expected"),
    [
        (PlayerState.PLAYING, Progress(150.0, 200.0), 0.75),
        (PlayerState.PAUSED, Progress(20.0, 200.0), 0.1),
        (PlayerState.BUFFERING, Progress(300.0, 200.0), 1.0),  # clamped
        (PlayerState.PLAYING, Progress(150.0, None), 0.25),  # no duration: resume point
        (PlayerState.PLAYING, Progress(150.0, 0.0), 0.25),
        (PlayerState.IDLE, Progress(150.0, 200.0), 0.25),  # stopped: resume point
        (PlayerState.LOADING, Progress(150.0, 200.0), 0.25),
    ],
)
def test_current_row_fraction(state: PlayerState, progress: Progress, expected: float) -> None:
    model = model_with(state)
    model.set_progress(progress)
    assert model.fraction_of(ROWS[1]) == pytest.approx(expected)
    assert model.fraction_of(ROWS[0]) == pytest.approx(0.1)  # others keep their resume point


def test_tick_repaints_only_the_current_row(qtbot: Any) -> None:
    model = model_with(PlayerState.PLAYING)
    changed: list[tuple[int, int]] = []
    model.dataChanged.connect(lambda a, b, *_: changed.append((a.row(), b.row())))
    model.set_progress(Progress(20.0, 200.0))
    model.set_progress(Progress(20.0, 200.0))  # same bar: no repaint
    model.set_progress(Progress(21.0, 200.0))
    assert changed == [(1, 1), (1, 1)]
    idle = model_with(PlayerState.PLAYING, current=None)
    idle.dataChanged.connect(lambda *_: changed.append((-1, -1)))
    idle.set_progress(Progress(30.0, 200.0))
    assert changed == [(1, 1), (1, 1)]


def test_window_rows_follow_position_events(
    qtbot: Any, core: Core, bridge: CoreBridge, window: MainWindow
) -> None:
    push(qtbot, core, bridge, player_snap(position=0.0, entries=(QueueEntry("i1", "T", 734.0),)))
    playlist, queue = window.playlist_view.model, window.queue_view.model
    rows: list[int] = []
    playlist.dataChanged.connect(lambda a, b, *_: rows.append(a.row()))
    with qtbot.waitSignal(bridge.progressChanged, timeout=5000):
        core.emit(PositionChanged(Progress(367.0, 734.0)))
    for model in (playlist, queue):
        assert model.fraction_of(model.entries[0]) == pytest.approx(0.5)
    assert rows == [0]


@pytest.mark.parametrize("theme_name", ["LIGHT", "DARK"])
@pytest.mark.parametrize("style_name", ["DEFAULT", "GLASS"])
def test_editor_stays_36_px_in_every_state_and_theme_switch(
    qtbot: Any,
    make_window: Any,
    themed: Any,
    qapp: QApplication,
    style_name: str,
    theme_name: str,
) -> None:
    """Spec 5.4.4 "height 36": rest, focus, invalid, typed (invalid cleared), and after a
    theme or style switch with the editor open; the text inset does not shift between states."""
    from chromecastplaylist.core.settings import Theme, UiStyle

    apply_theme(qapp, Theme[theme_name], UiStyle[style_name])
    window = make_window()
    window.activateWindow()
    view = window.playlist_view
    window.bridge.snapshot = snap(info(), info("p2", 1, "Anime"))
    window._render_all()
    window.sidebar.select(View.PLAYLIST)
    QApplication.processEvents()
    editor = view.name_editor
    meta_y = view.meta.mapTo(view, QPoint(0, 0)).y()

    def settle() -> None:
        QApplication.processEvents()
        assert editor.isVisible() and editor.height() == 36
        assert view.meta.mapTo(view, QPoint(0, 0)).y() == meta_y

    def text_x() -> int:
        editor.setCursorPosition(0)
        return editor.cursorRect().left()

    view.start_rename("p2")
    qtbot.waitUntil(editor.hasFocus, timeout=3000)
    settle()
    focus_x = text_x()
    view.shuffle_button.setFocus()  # rest: editor open without focus
    qtbot.waitUntil(lambda: not editor.hasFocus(), timeout=3000)
    settle()
    assert text_x() == focus_x
    view._mark_invalid(True)
    settle()
    assert text_x() == focus_x
    editor.setFocus()
    qtbot.waitUntil(editor.hasFocus, timeout=3000)
    qtbot.keyClick(editor, Qt.Key.Key_X)  # typing clears the invalid mark
    assert editor.property("invalid") == "false"
    settle()
    other_theme = Theme.DARK if theme_name == "LIGHT" else Theme.LIGHT
    other_style = UiStyle.GLASS if style_name == "DEFAULT" else UiStyle.DEFAULT
    for theme, style in ((other_theme, UiStyle[style_name]), (other_theme, other_style)):
        apply_theme(qapp, theme, style)
        settle()
        assert editor.isVisible()
    view.cancel_edit()
    QApplication.processEvents()
    assert view.meta.mapTo(view, QPoint(0, 0)).y() == meta_y


def _first_ink_x(image: QImage, ref_x: int) -> int:
    """First column (from x 2, past a 2 px focus ring) in the middle band whose pixel differs
    from the background pixel at `ref_x` in the same row; -1 if none. The band stays clear of
    the focus ring's rounded corners."""
    mid = image.height() // 2
    rows = range(max(mid - 5, 0), min(mid + 5, image.height()))
    for x in range(2, image.width()):
        for y in rows:
            a, b = image.pixelColor(x, y), image.pixelColor(ref_x, y)
            diff = abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue())
            if diff > 60:
                return x
    return -1


@pytest.mark.parametrize("theme_name", ["LIGHT", "DARK"])
@pytest.mark.parametrize("style_name", ["DEFAULT", "GLASS"])
def test_switcher_text_shares_the_meta_left_edge(
    qtbot: Any,
    make_window: Any,
    themed: Any,
    qapp: QApplication,
    style_name: str,
    theme_name: str,
) -> None:
    """Spec 5.4.2 "Meta alignment": the switcher name is drawn 8 px inside the button (QSS
    padding honoured despite setMenu) and shares one left edge with the meta line, at rest and
    with focus."""
    from chromecastplaylist.core.settings import UiStyle

    apply_theme(qapp, Theme[theme_name], UiStyle[style_name])
    window = make_window()
    window.activateWindow()
    view = window.playlist_view
    window.bridge.snapshot = snap(info(), info("p2", 1, "Anime"))
    window._render_all()
    window.sidebar.select(View.PLAYLIST)
    QApplication.processEvents()
    switcher, meta = view.switcher, view.meta
    meta_img = meta.grab().toImage()
    meta_x = meta.mapTo(view, QPoint(0, 0)).x() + _first_ink_x(meta_img, 0)

    def switcher_x() -> int:
        QApplication.processEvents()
        image = switcher.grab().toImage()
        ink = _first_ink_x(image, image.width() - 5)  # right of the chevron: background
        assert ink >= 0
        return switcher.mapTo(view, QPoint(0, 0)).x() + ink

    rest = switcher_x()
    assert 8 <= rest - switcher.mapTo(view, QPoint(0, 0)).x() <= 11
    assert abs(rest - meta_x) <= 1
    switcher.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(switcher.hasFocus, timeout=3000)
    focused = switcher_x()
    assert abs(focused - rest) <= 1
    assert abs(focused - meta_x) <= 1


@pytest.mark.parametrize("theme_name", ["LIGHT", "DARK"])
@pytest.mark.parametrize("style_name", ["DEFAULT", "GLASS"])
def test_switcher_text_edge_holds_on_hover_and_open_menu(
    qtbot: Any,
    make_window: Any,
    themed: Any,
    qapp: QApplication,
    style_name: str,
    theme_name: str,
) -> None:
    """Spec 5.4.2: the name stays on the meta's left edge on hover and while the menu is open
    (pressed fill shown); the chevron is drawn 10 px from the right edge and no native menu
    arrow is painted."""
    from chromecastplaylist.core.settings import UiStyle

    apply_theme(qapp, Theme[theme_name], UiStyle[style_name])
    window = make_window()
    window.activateWindow()
    view = window.playlist_view
    window.bridge.snapshot = snap(info(), info("p2", 1, "Anime"))
    window._render_all()
    window.sidebar.select(View.PLAYLIST)
    QApplication.processEvents()
    switcher, meta = view.switcher, view.meta
    left = switcher.mapTo(view, QPoint(0, 0)).x()
    meta_x = meta.mapTo(view, QPoint(0, 0)).x() + _first_ink_x(meta.grab().toImage(), 0)

    def shot() -> QImage:  # the composed view region, so fills show over the real background
        QApplication.processEvents()
        return view.grab(QRect(switcher.mapTo(view, QPoint(0, 0)), switcher.size())).toImage()

    def ink_x(image: QImage) -> int:
        ink = _first_ink_x(image, image.width() - 5)
        assert ink >= 0
        return left + ink

    view.shuffle_button.setFocus()
    QApplication.processEvents()
    rest_img = shot()
    rest = ink_x(rest_img)
    assert abs(rest - meta_x) <= 1

    # Chevron: a visible child pinned 10 px from the right edge, with ink of its own.
    chevron = view.switcher.chevron
    assert chevron.isVisible()
    assert switcher.width() - chevron.geometry().right() - 1 == 10
    chev = chevron.grab().toImage()
    assert _first_ink_x(chev, 0) >= 0 or any(
        chev.pixelColor(x, y).alpha() > 0 for x in range(chev.width()) for y in range(chev.height())
    )

    # No native menu arrow: with the chevron hidden, the right 36 px hold no ink.
    chevron.hide()
    bare = switcher.grab().toImage()
    chevron.show()
    mid = bare.height() // 2
    for x in range(bare.width() - 36, bare.width() - 3):
        for y in range(mid - 8, mid + 8):
            a, b = bare.pixelColor(x, y), bare.pixelColor(bare.width() - 3, y)
            diff = abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue())
            assert diff <= 60, (x, y)

    # Hover: the fill changes, the text does not move.
    QTest.mouseMove(view.shuffle_button, view.shuffle_button.rect().center())  # a fresh Enter
    QApplication.processEvents()
    QTest.mouseMove(switcher, switcher.rect().center())
    qtbot.waitUntil(switcher.underMouse, timeout=3000)
    hover_img = shot()
    assert hover_img.pixelColor(4, mid) != rest_img.pixelColor(4, mid)
    assert abs(ink_x(hover_img) - meta_x) <= 1

    # Pressed / menu open (showMenu returns with the popup shown on this platform).
    switcher.showMenu()
    try:
        qtbot.waitUntil(view.switcher_menu.isVisible, timeout=3000)
        assert switcher.isDown()
        open_img = shot()
    finally:
        view.switcher_menu.close()
    assert open_img.pixelColor(4, mid) not in (
        rest_img.pixelColor(4, mid),
        hover_img.pixelColor(4, mid),
    )
    assert abs(ink_x(open_img) - meta_x) <= 1


@pytest.mark.parametrize("scheme", ["dark", "light"])
@pytest.mark.parametrize("style_name", ["DEFAULT", "GLASS"])
def test_switcher_focus_uses_fine_1px_accent_border(scheme: str, style_name: str) -> None:
    """PlaylistSwitcher:focus draws a crisp 1 px accent-border fine line (not a 2 px white box)."""
    import re

    from chromecastplaylist.core.settings import UiStyle
    from chromecastplaylist.ui.theme.qss import build_qss
    from chromecastplaylist.ui.theme.tokens import SCHEMES

    qss = build_qss(scheme, style=UiStyle[style_name])  # type: ignore[arg-type]
    match = re.search(r"QPushButton#PlaylistSwitcher:focus\s*\{[^}]*\}", qss)
    assert match is not None
    expected = SCHEMES[scheme]["accent-border"]  # type: ignore[index]
    assert f"border: 1px solid {expected};" in match.group()
    assert "2px" not in match.group()


def test_switcher_focus_clears_when_clicking_outside_or_other_controls(
    qtbot: Any, view: PlaylistView, got: list[Any]
) -> None:
    """Clicking outside the switcher or on a TabFocus-only tool button clears its focus."""
    from PySide6.QtCore import QTimer

    view.show_state(snap(info(), info("p2", 1, "Anime")))
    view.activateWindow()
    QApplication.processEvents()

    # 1. Clicking a non-focusable label clears focus.
    view.switcher.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(view.switcher.hasFocus, timeout=3000)
    qtbot.mouseClick(view.meta, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not view.switcher.hasFocus(), timeout=3000)

    # 2. Clicking a TabFocus-only QToolButton clears focus AND still triggers the button.
    view.switcher.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(view.switcher.hasFocus, timeout=3000)
    qtbot.mouseClick(view.shuffle_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not view.switcher.hasFocus(), timeout=3000)
    assert got == [SetShuffle(True, "p1")]

    # 3. Dismissing the open switcher menu by clicking outside clears focus.
    view.switcher.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(view.switcher.hasFocus, timeout=3000)

    def dismiss_outside() -> None:
        gpos = view.meta.mapToGlobal(view.meta.rect().center())
        pos = view.switcher_menu.mapFromGlobal(gpos)
        QTest.mouseClick(view.switcher_menu, Qt.MouseButton.LeftButton, pos=pos)

    QTimer.singleShot(50, dismiss_outside)
    view.switcher.showMenu()
    qtbot.waitUntil(
        lambda: not view.switcher_menu.isVisible() and not view.switcher.hasFocus(),
        timeout=3000,
    )


def test_switcher_focus_clears_on_player_bar_click_in_window(
    qtbot: Any, make_window: Any, sent: list[Any]
) -> None:
    """Clicking a player bar QToolButton in the main window clears switcher focus and fires."""
    window = make_window()
    window.activateWindow()
    window.bridge.snapshot = snap(info(), info("p2", 1, "Anime"))
    window._render_all()
    window.sidebar.select(View.PLAYLIST)
    switcher = window.playlist_view.switcher
    switcher.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(switcher.hasFocus, timeout=3000)
    qtbot.mouseClick(window.player_bar.play_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not switcher.hasFocus(), timeout=3000)
    assert sent == [Play()]


def test_sidebar_playlist_and_queue_focus_clears_on_outside_click(
    qtbot: Any, make_window: Any
) -> None:
    """Clicking outside or on a tool button clears focus from sidebar menu items, playlist rows
    and queue rows (and clicking empty list space below rows clears list focus too)."""
    window = make_window()
    window.activateWindow()
    window.bridge.snapshot = snap(info("p1", 2), info("p2", 1, "Anime"), active="p1")
    window._render_all()
    window.sidebar.select(View.PLAYLIST)
    QApplication.processEvents()

    # 1. Sidebar menu button loses focus when clicking outside or on a tool button.
    nav_btn = window.sidebar.buttons[View.PLAYLIST]
    nav_btn.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(nav_btn.hasFocus, timeout=3000)
    qtbot.mouseClick(window.playlist_view.meta, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not nav_btn.hasFocus(), timeout=3000)

    # 2. Playlist list loses focus when clicking a player bar QToolButton or empty list space.
    pl_list = window.playlist_view.list
    pl_list.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(pl_list.hasFocus, timeout=3000)
    qtbot.mouseClick(window.player_bar.shuffle_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not pl_list.hasFocus(), timeout=3000)

    pl_list.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(pl_list.hasFocus, timeout=3000)
    empty_pt = QPoint(20, pl_list.viewport().height() - 5)
    assert not pl_list.indexAt(empty_pt).isValid()
    qtbot.mouseClick(pl_list.viewport(), Qt.MouseButton.LeftButton, pos=empty_pt)
    qtbot.waitUntil(lambda: not pl_list.hasFocus(), timeout=3000)

    # 3. Queue list loses focus when clicking outside it.
    window.sidebar.select(View.QUEUE)
    QApplication.processEvents()
    q_list = window.queue_view.list
    q_list.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(q_list.hasFocus, timeout=3000)
    qtbot.mouseClick(window.queue_view.title, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not q_list.hasFocus(), timeout=3000)
