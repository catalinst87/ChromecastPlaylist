# ruff: noqa: F811
"""M11.19/M11.20: Flatpak portal folders get an info callout in Settings; no display-path helper."""

from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import paths
from chromecastplaylist.core.commands import UpdateSettings
from chromecastplaylist.core.packaging import FLATPAK_APP_ID, portal_override
from chromecastplaylist.core.settings import Settings
from helpers.ui import (  # noqa: F401  # type: ignore[import-not-found]  # noqa: F401  # type: ignore[import-not-found]  # noqa: F401
    COMMAND,
    PORTAL,
    PORTAL_SETTINGS,
    _view,
    bridge,
    clock,
    core,
    make_window,
    open_settings,  # type: ignore[import-not-found]
    ui_settings,
    window,
)
from helpers.ui import each_theme as themed  # noqa: F401

FLATPAK = {"FLATPAK_ID": FLATPAK_APP_ID}


@pytest.mark.parametrize("uid", ["0", "1000", "60001"])
def test_portal_path_in_flatpak_gives_the_override_command(uid: str) -> None:
    assert portal_override(f"/run/user/{uid}/doc/x/Movies", FLATPAK) == COMMAND


def test_app_id_comes_from_the_environment() -> None:
    assert portal_override(PORTAL, {"FLATPAK_ID": "org.example.Other"}) == (
        "flatpak override --user --filesystem=<folder> org.example.Other"
    )


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/media/videos",
        "/run/user/1000/docx/x",
        "/run/user/1000/doc",
        "/run/user//doc/x",
        "/run/user/abc/doc/x",
        " /run/user/1000/doc/x",
        "relative/run/user/1000/doc/x",
        "/run/user/\u0661\u0662\u0663/doc/x",  # tester 424 D1: non-ASCII digits are no uid
    ],
)
def test_other_paths_give_no_command(path: str) -> None:
    assert portal_override(path, FLATPAK) is None


@pytest.mark.parametrize("environ", [{}, {"FLATPAK_ID": ""}, {"APPIMAGE": "/x.AppImage"}])
def test_no_command_outside_flatpak(environ: dict[str, str]) -> None:
    assert portal_override(PORTAL, environ) is None


def test_display_path_helper_is_removed() -> None:
    assert not hasattr(paths, "display_path")
    assert not hasattr(paths, "PORTAL_HOST_XATTR")
    src = Path("src/chromecastplaylist")
    assert not any("display_path" in f.read_text() for f in src.rglob("*.py"))
    assert not Path("tests/test_display_path.py").exists()


# ---- desktop settings view (M11.20 callout) ------------------------------------------------

TIP = "Flatpak portal folder. See the note below."


@pytest.mark.gui
def test_callout_shown_for_portal_folders_in_flatpak(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chromecastplaylist.ui.callout import CommandCallout

    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    sent: list[Any] = []
    view.commandRequested.connect(sent.append)
    view.show_settings(PORTAL_SETTINGS, force=True)
    # stored values shown unchanged
    assert view.temp_dir.text() == PORTAL
    assert [view.roots.item(i).text() for i in range(view.roots.count())] == list(
        PORTAL_SETTINGS.web_roots
    )
    for callout in (view.temp_hint, view.roots_hint):
        assert isinstance(callout, CommandCallout) and not callout.isHidden()
        assert callout.property("callout") == "info" and callout.command == COMMAND
        assert callout.command_label.toPlainText() == COMMAND  # <folder> stays visible
        assert callout.toolTip() == ""
    assert view.temp_hint.title.text() == "Folder opened through the Flatpak portal"
    assert view.roots_hint.title.text() == "Some folders are opened through the Flatpak portal"
    assert view.temp_hint.accessibleName() == view.temp_hint.title.text()
    assert (
        "<folder>" in view.temp_hint.note.text() or "&lt;folder&gt;" in view.temp_hint.note.text()
    )
    assert view.temp_dir.toolTip() == TIP
    # every row tooltip keeps the full path (spec 5.11.2); a portal row adds the note
    assert view.roots.item(0).toolTip() == "/media/plain"
    assert view.roots.item(1).toolTip() == f"{PORTAL}\n{TIP}"
    assert view.roots.item(0).icon().isNull() and not view.roots.item(1).icon().isNull()
    # leaving the field sends nothing; Remove removes the stored portal value
    view.temp_dir.editingFinished.emit()
    assert sent == []
    view.roots.setCurrentRow(1)
    view.remove_root.click()
    assert sent == [UpdateSettings(web_roots=("/media/plain",))]
    # a normal folder afterwards hides the callouts and the row marks again
    view.show_settings(Settings(temp_dir="/srv/tmp", web_roots=("/media/a",)), force=True)
    assert view.temp_hint.isHidden() and view.roots_hint.isHidden()
    assert view.temp_dir.toolTip() == "" and view.roots.item(0).toolTip() == "/media/a"
    assert view.roots.item(0).icon().isNull()


@pytest.mark.gui
def test_no_callout_for_normal_folders_in_flatpak(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.show_settings(Settings(temp_dir="/srv/tmp", web_roots=("/media/a",)), force=True)
    assert view.temp_hint.isHidden() and view.roots_hint.isHidden()
    assert view.temp_dir.text() == "/srv/tmp" and view.roots.item(0).text() == "/media/a"


@pytest.mark.gui
def test_no_callout_outside_flatpak(qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    view = _view(qtbot)
    view.show_settings(PORTAL_SETTINGS, force=True)
    assert view.temp_hint.isHidden() and view.roots_hint.isHidden()
    assert view.temp_dir.toolTip() == "" and view.roots.item(1).toolTip() == PORTAL
    assert view.roots.item(1).icon().isNull()
    assert view.temp_dir.text() == PORTAL


@pytest.mark.gui
def test_copy_puts_the_exact_command_on_the_clipboard(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtGui import QGuiApplication

    from chromecastplaylist.ui.theme.tokens import COPIED_MS

    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.show_settings(PORTAL_SETTINGS, force=True)
    view.show()
    QGuiApplication.clipboard().setText("before")
    button = view.temp_hint.copy_button
    assert button.text() == "Copy command" and button.property("ccIconName") == "copy"
    width = button.width()
    button.click()
    assert QGuiApplication.clipboard().text() == COMMAND
    assert button.text() == "Copied" and button.property("ccIconName") == "check"
    assert button.property("ccIconRole") == "ok"
    qtbot.wait(10)
    assert button.width() == width
    qtbot.wait(COPIED_MS // 2)
    button.click()  # a second click restarts the 2 s
    assert view.temp_hint._timer.remainingTime() > COPIED_MS - 200
    qtbot.wait(COPIED_MS // 2 + 200)
    assert button.text() == "Copied"
    qtbot.waitUntil(lambda: button.text() == "Copy command", timeout=COPIED_MS + 500)
    assert button.property("ccIconName") == "copy" and button.width() == width


@pytest.mark.gui
def test_keyboard_reaches_and_presses_the_copy_button(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication

    from chromecastplaylist.ui.settings_view import APPEARANCE_TAB, NETWORK_TAB

    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.show_settings(PORTAL_SETTINGS, force=True)
    view.show()
    qtbot.waitExposed(view)
    for tab, chain in (
        (
            APPEARANCE_TAB,
            [
                view.temp_dir,
                view.temp_browse,
                view.temp_default,
                view.temp_hint.copy_button,
                view.temp_cap,
            ],
        ),
        # spec 5.11.2 (M11.22): the callout is its own last row, so its Copy command comes after
        # Add... and Remove (the list's focus makes a row current; the card is hidden while off)
        (NETWORK_TAB, [view.roots, view.add_root, view.remove_root, view.roots_hint.copy_button]),
    ):
        view.tabs.setCurrentIndex(tab)
        chain[0].setFocus()
        qtbot.waitUntil(chain[0].hasFocus)
        for widget in chain[1:]:
            qtbot.keyClick(view.focusWidget(), Qt.Key.Key_Tab)
            assert view.focusWidget() is widget or widget.isAncestorOf(view.focusWidget())
    for key in (Qt.Key.Key_Space, Qt.Key.Key_Enter, Qt.Key.Key_Return):
        button = view.roots_hint.copy_button
        button.setFocus()
        QGuiApplication.clipboard().setText("before")
        view.roots_hint._show_copy()
        qtbot.keyClick(button, key)
        assert QGuiApplication.clipboard().text() == COMMAND, key
        assert button.text() == "Copied" and button.hasFocus()
    # the command and note are not Tab stops
    assert view.temp_hint.command_label.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert view.temp_hint.note.focusPolicy() == Qt.FocusPolicy.NoFocus


@pytest.mark.gui
@pytest.mark.parametrize("width", [800, 1400])
def test_callout_is_not_clipped(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, themed: str, width: int
) -> None:
    from PySide6.QtWidgets import QLabel

    from chromecastplaylist.ui.settings_view import APPEARANCE_TAB, NETWORK_TAB
    from chromecastplaylist.ui.theme.tokens import CALLOUT_MAX_WIDTH

    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.resize(width, 900)
    view.show_settings(PORTAL_SETTINGS, force=True)
    view.show()
    for tab, callout, label in (
        (APPEARANCE_TAB, view.temp_hint, "Temporary folder"),
        (NETWORK_TAB, view.roots_hint, "Library folders"),
    ):
        view.tabs.setCurrentIndex(tab)
        qtbot.waitUntil(callout.isVisible)
        qtbot.wait(10)
        for text in [w for w in callout.findChildren(QLabel) if w.wordWrap()]:
            assert text.height() >= text.heightForWidth(text.width()), text.text()
        code = callout.command_label
        assert code.height() >= code.heightForWidth(code.width())
        assert code.document().size().height() <= code.viewport().height()  # every line shows
        assert callout.width() <= CALLOUT_MAX_WIDTH
        page = view.pages[tab]
        assert page.widget().width() <= page.viewport().width()  # nothing cut on the right
        # the row label lines up with the field, not with field + callout (spec 3.4)
        row = next(w for w in page.widget().findChildren(QLabel) if w.text() == label)
        field = view.fields["temp_dir" if tab == APPEARANCE_TAB else "web_roots"]
        assert (
            abs(
                row.mapTo(page.widget(), row.rect().topLeft()).y()
                - field.mapTo(page.widget(), field.rect().topLeft()).y()
            )
            <= 2
        )


@pytest.mark.gui
def test_theme_switch_recolours_the_placeholder(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, themed: str
) -> None:
    from PySide6.QtWidgets import QApplication

    from chromecastplaylist.core.settings import Theme
    from chromecastplaylist.ui.theme import apply_theme, color

    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.show_settings(PORTAL_SETTINGS, force=True)
    view.show()
    other = "dark" if themed == "light" else "light"
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    apply_theme(app, Theme(other))
    accent = color(other, "accent-text").name()
    qtbot.waitUntil(lambda: accent in view.temp_hint.command_label.toHtml())
    assert accent in view.temp_hint.note.text()
    assert view.temp_hint.command_label.toPlainText() == COMMAND
    # the row icons are redrawn on the palette change: only the portal row gets one, although
    # every row now has a (full-path) tooltip
    assert view.roots.item(0).icon().isNull() and not view.roots.item(1).icon().isNull()


@pytest.mark.gui
def test_callout_fits_the_smallest_window(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    themed: str,
    window: Any,
) -> None:
    """At the 800 px minimum window the long app id wraps inside the code block instead of
    widening the Settings page past its viewport (spec 9.4)."""
    from chromecastplaylist.ui.settings_view import APPEARANCE_TAB, NETWORK_TAB
    from chromecastplaylist.ui.theme.tokens import MIN_WINDOW

    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    window.resize(*MIN_WINDOW)
    view = open_settings(qtbot, window)
    view.show_settings(PORTAL_SETTINGS, force=True)
    for tab, callout in ((APPEARANCE_TAB, view.temp_hint), (NETWORK_TAB, view.roots_hint)):
        view.tabs.setCurrentIndex(tab)
        qtbot.waitUntil(callout.isVisible)
        qtbot.wait(20)
        page = view.pages[tab]
        assert page.widget().width() <= page.viewport().width()
        code = callout.command_label
        assert code.document().size().height() <= code.viewport().height()


def test_non_ascii_digit_uid_gets_no_command() -> None:
    assert portal_override("/run/user/\u0661\u0662\u0663/doc/x", FLATPAK) is None


# ----------------------------------------------------------------------
# M11.20 tester: extra break attempts for the portal callout (font, long id, tab order).


@pytest.mark.parametrize(
    "uid", ["\uff11\uff10", "\u00b9\u00b2", "\u0967\u0968", "1\u0662", "", "-1", "1 "]
)
def test_other_unicode_digit_forms_are_no_uid(uid: str) -> None:
    assert portal_override(f"/run/user/{uid}/doc/x", FLATPAK) is None


def _check_fit(qtbot: Any, view: Any) -> None:
    from chromecastplaylist.ui.settings_view import APPEARANCE_TAB, NETWORK_TAB

    for tab, callout in ((APPEARANCE_TAB, view.temp_hint), (NETWORK_TAB, view.roots_hint)):
        view.tabs.setCurrentIndex(tab)
        qtbot.waitUntil(callout.isVisible)
        qtbot.wait(20)
        page = view.pages[tab]
        assert page.widget().width() <= page.viewport().width()
        code = callout.command_label
        assert code.document().size().height() <= code.viewport().height()
        for lab in callout.findChildren(type(callout.title)):
            if lab.wordWrap():
                assert lab.height() >= lab.heightForWidth(lab.width())


@pytest.mark.gui
@pytest.mark.parametrize("width", [800, 1400])
@pytest.mark.parametrize("app_id", [FLATPAK_APP_ID, "x" * 120])
def test_fits_with_long_id_large_font_and_narrow_view(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    themed: str,
    width: int,
    app_id: str,
) -> None:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    assert isinstance(app, QApplication)
    font = app.font()
    big = app.font()
    big.setPixelSize(16)
    monkeypatch.setenv("FLATPAK_ID", app_id)
    app.setFont(big)
    try:
        view = _view(qtbot)
        view.resize(width, 900)
        view.show_settings(PORTAL_SETTINGS, force=True)
        view.show()
        _check_fit(qtbot, view)
        assert view.temp_hint.command == f"flatpak override --user --filesystem=<folder> {app_id}"
    finally:
        app.setFont(font)


@pytest.mark.gui
def test_error_label_stays_visible_with_callout(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.show_settings(PORTAL_SETTINGS, force=True)
    view.show()
    from chromecastplaylist.ui.settings_view import APPEARANCE_TAB

    view.tabs.setCurrentIndex(APPEARANCE_TAB)
    view._set_error("temp_dir", "not writable")
    qtbot.wait(20)
    err, box = view.errors["temp_dir"], view.temp_hint
    assert err.isVisible() and box.isVisible()
    top = err.mapTo(view, err.rect().topLeft()).y()
    assert top >= box.mapTo(view, box.rect().bottomLeft()).y() - 1  # under the callout, not hidden


@pytest.mark.gui
def test_portal_to_portal_change_keeps_callout_and_command(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.show_settings(PORTAL_SETTINGS, force=True)
    view.show_settings(Settings(temp_dir="/run/user/1000/doc/zz/Other", web_roots=()), force=True)
    assert not view.temp_hint.isHidden() and view.temp_hint.command == COMMAND
    assert view.roots_hint.isHidden()


@pytest.mark.gui
def test_selection_copies_real_text_and_tab_skips_hidden(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QApplication

    monkeypatch.setenv("FLATPAK_ID", FLATPAK_APP_ID)
    view = _view(qtbot)
    view.show_settings(Settings(temp_dir=PORTAL, web_roots=("/media/a",)), force=True)
    view.show()
    code = view.temp_hint.command_label
    code.selectAll()
    code.copy()
    assert QApplication.clipboard().text().split() == COMMAND.split()
    assert view.roots_hint.isHidden() and not view.roots_hint.copy_button.isVisible()
    # no callout at all: Tab from the field reaches Browse, then Default, never a hidden button
    view.show_settings(Settings(temp_dir="/srv/t", web_roots=()), force=True)
    assert view.temp_hint.isHidden()
    view.temp_dir.setFocus()
    qtbot.wait(20)
    seen = []
    for _ in range(3):
        view.focusNextChild()
        seen.append(view.focusWidget())
    assert view.temp_hint.copy_button not in seen
    assert view.roots_hint.copy_button not in seen
