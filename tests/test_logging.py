import logging
import logging.handlers
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from chromecastplaylist.cli import main
from chromecastplaylist.core.logging import (
    LOG_FILE_NAME,
    default_log_dir,
    format_command,
    log_ffmpeg_command,
    redact,
    setup_logging,
)


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    root = logging.getLogger("chromecastplaylist")
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    root.setLevel(logging.NOTSET)
    root.propagate = True


def _flush() -> None:
    for h in logging.getLogger("chromecastplaylist").handlers:
        h.flush()


def test_writes_to_rotating_file(tmp_path: Path) -> None:
    path = setup_logging(log_dir=tmp_path, console=False)
    assert path == tmp_path / LOG_FILE_NAME
    logging.getLogger("chromecastplaylist.core.thing").info("hello %s", "world")
    _flush()
    text = path.read_text(encoding="utf-8")
    assert "hello world" in text
    assert "chromecastplaylist.core.thing" in text
    handler = next(
        h
        for h in logging.getLogger("chromecastplaylist").handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    )
    assert handler.maxBytes > 0
    assert handler.backupCount > 0


def test_setup_is_idempotent(tmp_path: Path) -> None:
    setup_logging(log_dir=tmp_path)
    setup_logging(log_dir=tmp_path)
    assert len(logging.getLogger("chromecastplaylist").handlers) == 2
    path = tmp_path / LOG_FILE_NAME
    logging.getLogger("chromecastplaylist.x").info("once")
    _flush()
    assert path.read_text(encoding="utf-8").count("once") == 1


def test_console_goes_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging(log_dir=tmp_path, file=False)
    logging.getLogger("chromecastplaylist.y").warning("to console")
    captured = capsys.readouterr()
    assert "to console" in captured.err
    assert captured.out == ""


def test_level_is_respected(tmp_path: Path) -> None:
    path = setup_logging(level=logging.WARNING, log_dir=tmp_path, console=False)
    assert path is not None
    logging.getLogger("chromecastplaylist.z").info("quiet")
    logging.getLogger("chromecastplaylist.z").warning("loud")
    _flush()
    text = path.read_text(encoding="utf-8")
    assert "quiet" not in text
    assert "loud" in text


def test_unwritable_log_dir_does_not_raise(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert setup_logging(log_dir=blocker / "sub", console=False) is None


def test_does_not_touch_root_logger(tmp_path: Path) -> None:
    before = list(logging.getLogger().handlers)
    setup_logging(log_dir=tmp_path)
    assert logging.getLogger().handlers == before


def test_default_log_dir_is_platformdirs() -> None:
    assert "chromecastplaylist" in str(default_log_dir())


def test_format_command_quotes_unsafe_arguments() -> None:
    line = format_command(["ffmpeg", "-i", "/media/My Movie; rm -rf x.mkv", "out.mp4"])
    assert "'/media/My Movie; rm -rf x.mkv'" in line


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://h:1/media/x?token=abc123&b=1", "http://h:1/media/x?token=***&b=1"),
        ("PIN=1234", "PIN=***"),
        ("nothing secret", "nothing secret"),
    ],
)
def test_redact(raw: str, expected: str) -> None:
    assert redact(raw) == expected


def test_log_ffmpeg_command_logs_masked_line(
    tmp_path: Path,
) -> None:
    path = setup_logging(log_dir=tmp_path, console=False)
    assert path is not None
    log_ffmpeg_command(
        logging.getLogger("chromecastplaylist.core.ffmpeg"),
        ["ffmpeg", "-i", "http://x/a?token=SECRET", "-c", "copy", "o.mp4"],
    )
    _flush()
    text = path.read_text(encoding="utf-8")
    assert "ffmpeg command: ffmpeg -i" in text
    assert "SECRET" not in text
    assert "token=***" in text


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_control_characters_never_reach_console_or_file(
    level: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = setup_logging(level=level, log_dir=tmp_path)
    assert path is not None
    log = logging.getLogger("chromecastplaylist.z")
    log.info("name %s ok", "A\x1b[31mred\x9b31m\x07\r\nforged line token=abc123")
    try:
        raise ValueError("bad \x1b]0;title\x07 name")
    except ValueError:
        log.warning("failed %s", "B\x1b[0m", exc_info=True)
    _flush()
    err = capsys.readouterr().err
    stored = path.read_text(encoding="utf-8")
    for text in (err, stored):
        assert not any(c in text for c in ("\x1b", "\x9b", "\x07", "\r"))
        assert "A?[31mred?31m" in text and "forged line" in text
        assert "Traceback" in text  # a traceback keeps its own line breaks
    assert [line for line in stored.splitlines() if line.startswith("forged")] == []  # no split


# ----------------------------------------------------------------------
# Tester-added edge cases for M0.1.5 logging (concurrency, unicode, redaction, entry point).


def test_concurrent_setup_leaves_exactly_one_handler_per_kind(tmp_path: Path) -> None:
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        try:
            barrier.wait()
            for _ in range(20):
                setup_logging(log_dir=tmp_path)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    # Setup is documented as idempotent; after a final call from one thread the state is clean.
    setup_logging(log_dir=tmp_path)
    handlers = logging.getLogger("chromecastplaylist").handlers
    # diagnostics for a flake seen once in a full run: leaked handler, or the file open failed
    assert len(handlers) == 2, (handlers, len(list(Path("/proc/self/fd").iterdir())))
    assert sum(isinstance(h, logging.handlers.RotatingFileHandler) for h in handlers) == 1


def test_non_ascii_messages_and_paths_round_trip(tmp_path: Path) -> None:
    log_dir = tmp_path / "журнал ログ"
    path = setup_logging(log_dir=log_dir, console=False)
    assert path is not None
    logging.getLogger("chromecastplaylist.core.u").info("файл %s", "/media/映画/Café ☃.mkv")
    _flush()
    assert "/media/映画/Café ☃.mkv" in path.read_text(encoding="utf-8")


def test_log_dir_is_created_recursively(tmp_path: Path) -> None:
    path = setup_logging(log_dir=tmp_path / "a" / "b" / "c", console=False)
    assert path is not None
    assert path.parent.is_dir()


def test_log_dir_that_is_a_file_keeps_console_working(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "f"
    blocker.write_text("x")
    assert setup_logging(log_dir=blocker) is None
    logging.getLogger("chromecastplaylist.q").warning("still here")
    assert "still here" in capsys.readouterr().err


def test_resetup_with_new_dir_moves_output(tmp_path: Path) -> None:
    first = setup_logging(log_dir=tmp_path / "one", console=False)
    second = setup_logging(log_dir=tmp_path / "two", console=False)
    assert first is not None
    assert second is not None
    logging.getLogger("chromecastplaylist.m").info("after move")
    _flush()
    assert "after move" in second.read_text(encoding="utf-8")
    assert "after move" not in first.read_text(encoding="utf-8")


def test_rotation_actually_rolls_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("chromecastplaylist.core.logging._MAX_BYTES", 2000)
    monkeypatch.setattr("chromecastplaylist.core.logging._BACKUP_COUNT", 2)
    path = setup_logging(log_dir=tmp_path, console=False)
    assert path is not None
    log = logging.getLogger("chromecastplaylist.rot")
    for i in range(200):
        log.info("line %04d %s", i, "x" * 40)
    _flush()
    assert (tmp_path / f"{LOG_FILE_NAME}.1").is_file()
    assert not (tmp_path / f"{LOG_FILE_NAME}.3").exists()


def test_child_logger_inherits_level_and_does_not_double_log(tmp_path: Path) -> None:
    path = setup_logging(level=logging.DEBUG, log_dir=tmp_path, console=False)
    assert path is not None
    logging.getLogger("chromecastplaylist.core.a.b").debug("deep")
    _flush()
    assert path.read_text(encoding="utf-8").count("deep") == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("?a=1&token=abc", "?a=1&token=***"),
        ("?token=abc", "?token=***"),
        ("?TOKEN=abc", "?TOKEN=***"),
        (
            "?token=abc&pin=1234&secret=s&password=p&key=k",
            "?token=***&pin=***&secret=***&password=***&key=***",
        ),
        ("token=", "token="),
        ("token=a%2Fb%3D", "token=***"),
    ],
)
def test_redact_edge_cases(raw: str, expected: str) -> None:
    assert redact(raw) == expected


def test_redact_in_shell_quoted_command() -> None:
    line = format_command(["ffmpeg", "-i", "http://h/x?token=SECRET&b=1", "o.mp4"])
    assert "SECRET" not in line
    assert "token=***" in line
    assert line.endswith("o.mp4")


def test_redact_handles_newlines_and_quotes() -> None:
    line = format_command(["ffmpeg", "-metadata", 'title=a"b\nc', "-i", "x?token=T1"])
    assert "T1" not in line


def test_main_runs_and_logs_to_user_log_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chromecastplaylist.core.logging.default_log_dir", lambda: tmp_path)
    monkeypatch.setattr("chromecastplaylist.app._run_ui", lambda: 0)  # M6.2: no window
    assert main([]) == 0
    _flush()
    assert "ChromecastPlaylist started" in (tmp_path / LOG_FILE_NAME).read_text(encoding="utf-8")


def test_verbose_flag_enables_debug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("chromecastplaylist.core.logging.default_log_dir", lambda: tmp_path)
    monkeypatch.setattr("chromecastplaylist.app._run_ui", lambda: 0)  # M6.2: no window
    assert main(["-v"]) == 0
    assert logging.getLogger("chromecastplaylist").level == logging.DEBUG
