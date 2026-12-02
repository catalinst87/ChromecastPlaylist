"""M11.14: app version, a muted caption under the sidebar brand."""

import re
from collections.abc import Iterator
from typing import Any

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QWidget

from chromecastplaylist import __version__
from chromecastplaylist.core.settings import Theme
from chromecastplaylist.ui.sidebar import Sidebar
from chromecastplaylist.ui.theme import apply_theme
from chromecastplaylist.ui.theme.tokens import CONTROL, TYPE, colors

pytestmark = pytest.mark.gui


@pytest.fixture
def app() -> Iterator[QApplication]:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    sheet, palette = app.styleSheet(), app.palette()
    yield app
    app.setStyleSheet(sheet)
    app.setPalette(palette)


def test_version_is_semver() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)


@pytest.mark.parametrize("theme", [Theme.DARK, Theme.LIGHT])
def test_sidebar_shows_muted_version_caption(qtbot: Any, app: QApplication, theme: Theme) -> None:
    scheme = apply_theme(app, theme)
    bar = Sidebar()
    qtbot.addWidget(bar)
    bar.show()
    qtbot.waitExposed(bar)
    label = bar.version
    assert label.text() == f"v{__version__}"
    assert label.accessibleName() == f"Version {__version__}"
    assert label.property("role") == "caption"
    assert label.isVisible()
    # caption size, secondary text colour of the token set
    assert label.font().pixelSize() == TYPE["caption"][0]
    colour = label.palette().color(QPalette.ColorRole.WindowText).name()
    assert colour == colors(scheme)["text-secondary"]
    # under the brand name, on one line, inside the sidebar
    assert (
        label.mapTo(bar, label.rect().topLeft()).y()
        > bar.brand.mapTo(bar, bar.brand.rect().topLeft()).y()
    )
    assert label.mapTo(bar, label.rect().topRight()).x() <= bar.width()
    assert label.sizeHint().height() < bar.brand.sizeHint().height()


def test_rail_hides_version_without_overflow(qtbot: Any, app: QApplication) -> None:
    apply_theme(app, Theme.DARK)
    bar = Sidebar()
    qtbot.addWidget(bar)
    bar.show()
    qtbot.waitExposed(bar)
    glyph_y = bar.glyph.y()
    bar.set_narrow(True)
    assert bar.width() == CONTROL["rail"]
    assert not bar.version.isVisible() and not bar.brand.isVisible()
    assert bar.glyph.isVisible() and bar.glyph.geometry().right() < bar.width()
    for child in bar.findChildren(QWidget):  # nothing visible sticks out of the 64 px rail
        if child.isVisible():
            box = child.geometry().translated(child.parentWidget().mapTo(bar, QPoint(0, 0)))
            assert bar.rect().contains(box), child
    bar.set_narrow(False)
    assert bar.version.isVisible() and bar.version.text() == f"v{__version__}"
    assert bar.glyph.y() == glyph_y


@pytest.mark.parametrize("value", ["2.3.4", "1.0.0rc1+local.build.123456789", "\u0663.\u0661"])
def test_caption_follows_patched_version_and_stays_in_rail_width(
    qtbot: Any, app: QApplication, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setattr("chromecastplaylist.ui.sidebar.__version__", value)
    apply_theme(app, Theme.LIGHT)
    bar = Sidebar()
    qtbot.addWidget(bar)
    bar.show()
    qtbot.waitExposed(bar)
    assert bar.version.text() == f"v{value}"
    assert bar.version.accessibleName() == f"Version {value}"
    bar.set_narrow(True)
    assert not bar.version.isVisible()


def test_short_window_keeps_nav_inside_sidebar(qtbot: Any, app: QApplication) -> None:
    apply_theme(app, Theme.DARK)
    bar = Sidebar()
    qtbot.addWidget(bar)
    bar.resize(bar.width(), 600)
    bar.show()
    qtbot.waitExposed(bar)
    for _ in range(3):  # repeated narrow/wide toggles must not shift the nav
        before = [b.geometry() for b in bar.buttons.values()]
        bar.set_narrow(True)
        bar.set_narrow(False)
        assert [b.geometry() for b in bar.buttons.values()] == before
    last = max(b.mapTo(bar, b.rect().bottomLeft()).y() for b in bar.buttons.values())
    assert last <= bar.height()
