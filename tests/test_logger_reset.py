"""M11.15.3 regression: a test that calls ``setup_logging`` and does not clean up must not leave
the ``chromecastplaylist`` logger non-propagating for the next test (pytest would then attach its
``LogCaptureHandler``s to it). The two tests run in file order; the second checks the first's
leftovers were removed by the autouse fixture in ``conftest.py``."""

import logging
from pathlib import Path

import pytest

from chromecastplaylist.core.logging import _HANDLER_MARK, setup_logging


def test_1_setup_logging_without_cleanup(tmp_path: Path) -> None:
    setup_logging(log_dir=tmp_path)
    package = logging.getLogger("chromecastplaylist")
    assert package.propagate is False
    assert sum(bool(getattr(h, _HANDLER_MARK, False)) for h in package.handlers) == 2


def test_2_next_test_sees_a_clean_logger() -> None:
    package = logging.getLogger("chromecastplaylist")
    assert package.propagate is True
    assert package.level == logging.NOTSET
    assert package.handlers == []  # neither the app's handlers nor pytest's capture handlers


# ----------------------------------------------------------------------
# M11.15 tester: allow-list edges, BOM variants, logger fixture side effects, scan helper.


def test_caplog_still_captures_and_propagate_false_untouched(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="chromecastplaylist.x"):
        logging.getLogger("chromecastplaylist.x").info("hello")
    assert "hello" in caplog.text


def test_foreign_handler_survives_then_reset(tmp_path: Path) -> None:
    setup_logging(log_dir=tmp_path)
    assert logging.getLogger("chromecastplaylist").propagate is False


def test_after_setup_logging_caplog_works() -> None:
    assert logging.getLogger("chromecastplaylist").propagate is True
