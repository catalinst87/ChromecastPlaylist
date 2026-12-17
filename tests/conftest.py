import logging
import os
import signal
from collections.abc import Iterator

import pytest

# Must be set before any Qt module is imported.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_sigint_at_start: object = None


def pytest_configure(config: pytest.Config) -> None:
    """M11.12: a background shell job starts pytest with SIGINT set to SIG_IGN, so a test that
    sends itself SIGINT would never get it and hang. Use Python's normal handler for the session."""
    global _sigint_at_start
    _sigint_at_start = signal.getsignal(signal.SIGINT)
    if _sigint_at_start is signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.default_int_handler)


def pytest_unconfigure(config: pytest.Config) -> None:
    if _sigint_at_start is signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.SIG_IGN)


@pytest.fixture(autouse=True)
def _isolated_user_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """M11.3: no test reads the real user's temp settings (config.toml, CHROMECASTPLAYLIST_* env).

    Tests that need other values set the variables themselves (monkeypatch wins over this).
    """
    monkeypatch.delenv("CHROMECASTPLAYLIST_TEMP_DIR", raising=False)
    monkeypatch.delenv("CHROMECASTPLAYLIST_TEMP_CAP_GIB", raising=False)
    # M9.4.5: user_text(code) depends on the packaging type; a run inside a Flatpak or AppImage
    # must give the same results. Tests that need a type set these themselves.
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.delenv("APPIMAGE", raising=False)
    config_home = tmp_path_factory.mktemp("xdg-config")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    # M6.13: apply_theme writes SVG files to the cache dir; keep them out of the real ~/.cache
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("xdg-cache")))
    # FT2.9: Settings > Web stream copies the browser extension into the data dir
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path_factory.mktemp("xdg-data")))
    yield
    from chromecastplaylist.core import tempspace

    tempspace.configure(None)  # a CLI test's settings must not leak into the next test


@pytest.fixture(autouse=True)
def _reset_app_logger() -> Iterator[None]:
    """M11.15.3: a test that runs ``app.run`` or the CLI calls ``setup_logging``, which leaves the
    ``chromecastplaylist`` logger non-propagating with its own handlers. pytest then attaches its
    ``LogCaptureHandler``s to that logger in the next test (it does so for every non-propagating
    logger), and the open handlers leak. Undo what ``setup_logging`` did after every test."""
    yield
    from chromecastplaylist.core.logging import _HANDLER_MARK
    from chromecastplaylist.core.paths import APP_NAME

    package = logging.getLogger(APP_NAME)
    for handler in list(package.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            package.removeHandler(handler)
            handler.close()
    package.setLevel(logging.NOTSET)
    package.propagate = True
