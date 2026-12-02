"""M11.2: ffmpeg command logging shows basenames at INFO and the exact command at DEBUG."""

# ruff: noqa: S108

import itertools
import logging
import re
import shlex
import shutil
import string
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import logging as cc_logging
from chromecastplaylist.core import logging as clog
from chromecastplaylist.core.logging import (
    format_command,
    log_ffmpeg_command,
    setup_logging,
    strip_directories,
)
from script_modules import load_script

LOGGER = "chromecastplaylist.core.ffmpeg"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        # program, -i, output
        (
            ["/usr/local/bin/ffmpeg", "-i", "/home/u/Movies/a.mkv", "/var/cache/out.mp4"],
            ["ffmpeg", "-i", "a.mkv", "out.mp4"],
        ),
        # relative paths after -i and as the output
        (
            ["ffmpeg", "-i", "movies/sub/a.mkv", "out/dir/o.mp4"],
            ["ffmpeg", "-i", "a.mkv", "o.mp4"],
        ),
        (["ffmpeg", "-i", "./a.mkv", "../o.mp4"], ["ffmpeg", "-i", "a.mkv", "o.mp4"]),
        (["ffmpeg", "-i", "~/v/a.mkv", "-y", "o/p.mp4"], ["ffmpeg", "-i", "a.mkv", "-y", "p.mp4"]),
        # spaces, unicode, shell metacharacters
        (
            ["ffmpeg", "-i", "/media/映画 collection/Café ☃; rm -rf.mkv", "-an", "/o/x y.mp4"],
            ["ffmpeg", "-i", "Café ☃; rm -rf.mkv", "-an", "x y.mp4"],
        ),
        # trailing slashes
        (["ffmpeg", "-i", "/media/dir/", "-y", "/out/dir/"], ["ffmpeg", "-i", "dir", "-y", "dir"]),
        (["ffmpeg", "-i", "/"], ["ffmpeg", "-i", "/"]),
        # -i as the last argument, missing value
        (["ffmpeg", "-i"], ["ffmpeg", "-i"]),
        # stdin/stdout and pipe protocols
        (
            ["ffmpeg", "-i", "pipe:0", "-progress", "pipe:1", "-f", "mpegts", "-"],
            ["ffmpeg", "-i", "pipe:0", "-progress", "pipe:1", "-f", "mpegts", "-"],
        ),
        (["ffmpeg", "-i", "-", "pipe:1"], ["ffmpeg", "-i", "-", "pipe:1"]),
        (["ffmpeg", "-progress", "/var/log/dir/p.txt"], ["ffmpeg", "-progress", "p.txt"]),
        # file: URLs
        (
            ["ffmpeg", "-i", "file:///home/u/a.mkv", "file:/tmp/x/o.mp4"],
            ["ffmpeg", "-i", "file:a.mkv", "file:o.mp4"],
        ),
        (["ffmpeg", "-i", "file:rel/dir/a.mkv"], ["ffmpeg", "-i", "file:a.mkv"]),
        (
            ["ffmpeg", "-i", "concat:/a/1.ts|/b/2.ts", "-c", "copy", "-"],
            ["ffmpeg", "-i", "concat:1.ts|2.ts", "-c", "copy", "-"],
        ),
        # http(s) URLs are left alone (token masking is redact's job)
        (
            ["ffmpeg", "-i", "http://192.168.1.5:8080/media/ab/c.mp4?token=T", "-c", "copy", "-"],
            ["ffmpeg", "-i", "http://192.168.1.5:8080/media/ab/c.mp4?token=T", "-c", "copy", "-"],
        ),
        (
            ["ffmpeg", "-i", "https://h/x/y.m3u8", "/o/p.mp4"],
            ["ffmpeg", "-i", "https://h/x/y.m3u8", "p.mp4"],
        ),
        # options with / or : in values are untouched
        (
            [
                "ffmpeg",
                "-ss",
                "00:01:00",
                "-map",
                "0:v:0",
                "-aspect",
                "16/9",
                "-r",
                "30000/1001",
                "-vf",
                "scale=iw/2:ih/2",
                "-c:a",
                "aac",
                "-movflags",
                "frag_keyframe+empty_moov",
                "-metadata",
                "title=/x/y",
                "-metadata:s:a:0",
                "language=eng",
            ],
            [
                "ffmpeg",
                "-ss",
                "00:01:00",
                "-map",
                "0:v:0",
                "-aspect",
                "16/9",
                "-r",
                "30000/1001",
                "-vf",
                "scale=iw/2:ih/2",
                "-c:a",
                "aac",
                "-movflags",
                "frag_keyframe+empty_moov",
                "-metadata",
                "title=/x/y",
                "-metadata:s:a:0",
                "language=eng",
            ],
        ),
        # a trailing option value with a separator is not an output file
        (
            ["ffmpeg", "-i", "/a/b.mkv", "-aspect", "16/9"],
            ["ffmpeg", "-i", "b.mkv", "-aspect", "16/9"],
        ),
        (
            ["ffmpeg", "-i", "/a/b.mkv", "-vf", "scale=iw/2:ih/2"],
            ["ffmpeg", "-i", "b.mkv", "-vf", "scale=iw/2:ih/2"],
        ),
        # filter graphs: file-valued filter options reduced, expressions untouched
        (
            ["ffmpeg", "-vf", "scale=iw/2:ih/2,subtitles=/home/u/s/a.srt:force_style='X=1/2'"],
            ["ffmpeg", "-vf", "scale=iw/2:ih/2,subtitles=a.srt:force_style='X=1/2'"],
        ),
        (
            ["ffmpeg", "-vf", "subtitles='/home/u/My Subs/a b.srt'"],
            ["ffmpeg", "-vf", "subtitles='a b.srt'"],
        ),
        (
            ["ffmpeg", "-vf", "subtitles=filename=/x/y/z.srt:si=1"],
            ["ffmpeg", "-vf", "subtitles=filename=z.srt:si=1"],
        ),
        (
            ["ffmpeg", "-filter_complex", "[0:v]movie=/a/b.mkv[x];[x]ass=/q/w.ass:fontsdir=/f/g"],
            ["ffmpeg", "-filter_complex", "[0:v]movie=b.mkv[x];[x]ass=w.ass:fontsdir=g"],
        ),
        (["ffmpeg", "-vf", "subtitles=a.srt"], ["ffmpeg", "-vf", "subtitles=a.srt"]),
        # after "--" everything is a path
        (["ffmpeg", "--", "d/e.mkv", "/x/y"], ["ffmpeg", "--", "e.mkv", "y"]),
        # ffprobe: operand after a value-less show_ flag or a value
        (["ffprobe", "-show_streams", "d/f.mkv"], ["ffprobe", "-show_streams", "f.mkv"]),
        (
            ["ffprobe", "-v", "error", "-of", "json", "/m/f.mkv"],
            ["ffprobe", "-v", "error", "-of", "json", "f.mkv"],
        ),
        # windows-style paths are reduced on any platform
        (
            ["C:\\ffmpeg\\bin\\ffmpeg.exe", "-i", "C:\\Users\\me\\a b.mkv", "D:/out/o.mp4"],
            ["ffmpeg.exe", "-i", "a b.mkv", "o.mp4"],
        ),
        (["ffmpeg", "-i", "\\\\srv\\share\\dir\\a.mkv"], ["ffmpeg", "-i", "a.mkv"]),
        # unknown shapes survive
        ([], []),
        (["ffmpeg"], ["ffmpeg"]),
        (["ffmpeg", "-ss", "-5", "-i", "a.mkv"], ["ffmpeg", "-ss", "-5", "-i", "a.mkv"]),
    ],
)
def test_strip_directories(argv: list[str], expected: list[str]) -> None:
    assert strip_directories(argv) == expected


def test_strip_directories_does_not_mutate_input_and_coerces_to_str() -> None:
    argv = ["ffmpeg", "-i", "/a/b.mkv"]
    copy = list(argv)
    strip_directories(argv)
    assert argv == copy


@pytest.fixture
def ffmpeg_logger() -> logging.Logger:
    return logging.getLogger(LOGGER)


ARGV = [
    "/usr/bin/ffmpeg",
    "-i",
    "/home/alice/Private Dir/Movie.mkv",
    "-i",
    "http://10.0.0.2:8080/s/1.vtt?token=SECRET&x=1",
    "-vf",
    "subtitles=/home/alice/Private Dir/Movie.srt",
    "/home/alice/cache/out.mp4",
]


def test_info_shows_basenames_only(
    caplog: pytest.LogCaptureFixture, ffmpeg_logger: logging.Logger
) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER):
        log_ffmpeg_command(ffmpeg_logger, ARGV)
    assert [r.levelno for r in caplog.records] == [logging.INFO]
    text = caplog.text
    assert "alice" not in text
    assert "Private Dir" not in text
    assert "Movie.mkv" in text
    assert "out.mp4" in text
    assert "SECRET" not in text
    assert "token=***" in text
    assert "10.0.0.2:8080" in text


def test_debug_shows_exact_command_with_masked_secrets(
    caplog: pytest.LogCaptureFixture, ffmpeg_logger: logging.Logger
) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        log_ffmpeg_command(ffmpeg_logger, ARGV)
    levels = {r.levelno: r.getMessage() for r in caplog.records}
    assert set(levels) == {logging.INFO, logging.DEBUG}
    assert "/home/alice/Private Dir/Movie.mkv" in levels[logging.DEBUG]
    assert "/home/alice/cache/out.mp4" in levels[logging.DEBUG]
    assert "SECRET" not in levels[logging.DEBUG]
    assert "token=***" in levels[logging.DEBUG]
    assert "alice" not in levels[logging.INFO]
    assert "SECRET" not in levels[logging.INFO]


def test_info_handler_on_debug_logger_stores_no_directories(
    ffmpeg_logger: logging.Logger,
) -> None:
    class Collect(logging.Handler):
        def __init__(self) -> None:
            super().__init__(logging.INFO)
            self.messages: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.messages.append(record.getMessage())

    handler = Collect()
    old_level = ffmpeg_logger.level
    ffmpeg_logger.setLevel(logging.DEBUG)
    ffmpeg_logger.addHandler(handler)
    try:
        log_ffmpeg_command(ffmpeg_logger, ARGV)
    finally:
        ffmpeg_logger.removeHandler(handler)
        ffmpeg_logger.setLevel(old_level)
    assert len(handler.messages) == 1
    assert "alice" not in handler.messages[0]


def test_warning_level_logs_nothing(
    caplog: pytest.LogCaptureFixture, ffmpeg_logger: logging.Logger
) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        log_ffmpeg_command(ffmpeg_logger, ARGV)
    assert caplog.records == []


def test_custom_level_for_sanitised_record(
    caplog: pytest.LogCaptureFixture, ffmpeg_logger: logging.Logger
) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        log_ffmpeg_command(ffmpeg_logger, ARGV, level=logging.WARNING)
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "alice" not in caplog.text


def test_secrets_masked_even_inside_a_path_at_debug(
    caplog: pytest.LogCaptureFixture, ffmpeg_logger: logging.Logger
) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        log_ffmpeg_command(ffmpeg_logger, ["ffmpeg", "-i", "/m/pin=1234/a.mkv", "/o/b.mp4"])
    assert "1234" not in caplog.text


def test_format_command_is_still_exact_apart_from_redaction() -> None:
    assert format_command(["ffmpeg", "-i", "/a b/c.mkv"]) == "ffmpeg -i '/a b/c.mkv'"


# ----------------------------------------------------------------------
# Tester-added checks for M11.2: real file handlers, level matrix, argv safety, leak hunting.

APP = "chromecastplaylist"
DIR = "PrivateHomeDir"  # marker that must never appear at INFO

SHAPES: list[list[str]] = [
    ["/usr/bin/ffmpeg", "-i", f"/home/{DIR}/Movies/a.mkv", f"/var/{DIR}/cache/out.mp4"],
    ["ffmpeg", "-i", f"{DIR}/sub/a.mkv", f"{DIR}/o/out.mp4"],
    ["ffmpeg", "-i", f"./{DIR}/a.mkv", f"../{DIR}/o.mp4"],
    ["ffmpeg", "-i", f"~/{DIR}/a.mkv", "-y", f"{DIR}/o.mp4"],
    ["ffmpeg", "-i", f"file:///home/{DIR}/a.mkv", f"file:/tmp/{DIR}/o.mp4"],
    ["ffmpeg", "-i", f"concat:/{DIR}/1.ts|/{DIR}/2.ts", "-c", "copy", "-"],
    ["ffmpeg", "-i", f"/{DIR}/a b/\u6620\u753b \u2603.mkv", "-an", f"/{DIR}/x y.mp4"],
    ["ffmpeg", "-vf", f"subtitles=/home/{DIR}/s/a.srt", f"/{DIR}/o.mp4"],
    ["ffmpeg", "-vf", f"subtitles='/home/{DIR}/My Subs/a b.srt':si=0", "pipe:1"],
    ["ffmpeg", "-vf", f"subtitles=/home/{DIR}/Star Wars\\: IV/a.srt", "pipe:1"],
    ["ffmpeg", "-vf", f"subtitles=C\\:/Users/{DIR}/a.srt", "pipe:1"],
    ["ffmpeg", "-filter_complex", f"[0:v]movie=/{DIR}/b.mkv[x];[x]ass=/{DIR}/w.ass", "-"],
    ["ffmpeg", "-i", f"/{DIR}/x.mkv", "-progress", f"/{DIR}/p.txt", "pipe:1"],
    ["ffmpeg", "--", f"{DIR}/e.mkv", f"/{DIR}/y"],
    ["ffprobe", "-show_streams", f"{DIR}/f.mkv"],
    ["ffprobe", "-v", "error", "-of", "json", f"/{DIR}/f.mkv"],
    ["C:\\bin\\ffmpeg.exe", "-i", f"C:\\Users\\{DIR}\\a b.mkv", f"D:/{DIR}/o.mp4"],
    ["ffmpeg", "-i", f"\\\\srv\\{DIR}\\a.mkv"],
    ["ffmpeg", "-i", f"/{DIR}/dir/"],
    ["ffmpeg", "-i", f"///{DIR}//a//"],
    ["ffmpeg", "-i", f"/{DIR}/a.mkv", "-metadata", "title=hello", f"/{DIR}/z.mp4"],
]


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    root = logging.getLogger(APP)
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    root.setLevel(logging.NOTSET)
    root.propagate = True
    logging.getLogger(LOGGER).setLevel(logging.NOTSET)  # tests above set it on the child


def _read(path: Path | None) -> str:
    assert path is not None
    for h in logging.getLogger(APP).handlers:
        h.flush()
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("argv", SHAPES, ids=[str(i) for i in range(len(SHAPES))])
def test_info_log_file_has_no_directory_marker(argv: list[str], tmp_path: Path) -> None:
    path = setup_logging(level=logging.INFO, log_dir=tmp_path, console=False)
    log_ffmpeg_command(logging.getLogger(LOGGER), argv)
    text = _read(path)
    assert "ffmpeg command:" in text
    assert DIR not in text


@pytest.mark.parametrize("argv", SHAPES, ids=[str(i) for i in range(len(SHAPES))])
def test_debug_log_file_has_exact_command(argv: list[str], tmp_path: Path) -> None:
    path = setup_logging(level=logging.DEBUG, log_dir=tmp_path, console=False)
    log_ffmpeg_command(logging.getLogger(LOGGER), argv)
    text = _read(path)
    assert f"ffmpeg command (full paths): {shlex.join(argv)}" in text
    info_line = next(line for line in text.splitlines() if " INFO " in line)
    assert DIR not in info_line


def test_info_file_handler_on_debug_logger_has_no_directories(tmp_path: Path) -> None:
    setup_logging(level=logging.DEBUG, log_dir=tmp_path / "dbg", console=False, file=True)
    info_file = tmp_path / "info.log"
    handler = logging.FileHandler(info_file, encoding="utf-8")
    handler.setLevel(logging.INFO)
    logging.getLogger(APP).addHandler(handler)
    for argv in SHAPES:
        log_ffmpeg_command(logging.getLogger(LOGGER), argv)
    handler.flush()
    text = info_file.read_text(encoding="utf-8")
    assert text.count("ffmpeg command") == len(SHAPES)
    assert DIR not in text
    assert "full paths" not in text


def test_warning_logger_writes_nothing(tmp_path: Path) -> None:
    path = setup_logging(level=logging.WARNING, log_dir=tmp_path, console=False)
    log_ffmpeg_command(logging.getLogger(LOGGER), SHAPES[0])
    assert "ffmpeg command" not in _read(path)


def test_secrets_masked_everywhere_in_files(tmp_path: Path) -> None:
    argv = [
        "ffmpeg",
        "-i",
        f"http://10.0.0.2:8080/s/{DIR}/1.mp4?token=TOK1&PIN=PIN2&Key=KEY3",
        "-i",
        f"/home/{DIR}/token=TOK4/a.mkv",
        "-vf",
        f"subtitles=/home/{DIR}/a.srt:force_style='secret=SEC5'",
        "-metadata",
        "comment=password=PW6",
        "-headers",
        "x: y",
        f"/o/{DIR}/o.mp4",
    ]
    path = setup_logging(level=logging.DEBUG, log_dir=tmp_path, console=False)
    log_ffmpeg_command(logging.getLogger(LOGGER), argv)
    text = _read(path)
    for secret in ("TOK1", "PIN2", "KEY3", "TOK4", "SEC5", "PW6"):
        assert secret not in text
    info_line = next(line for line in text.splitlines() if " INFO " in line)
    assert DIR not in info_line.replace(f"{DIR}/1.mp4", "")  # http path is kept by design


def test_argv_is_never_mutated_and_exact_text_survives(caplog: pytest.LogCaptureFixture) -> None:
    argv: list[str] = [*SHAPES[0], "-vf", "subtitles=/x/y/z.srt"]
    snapshot = list(argv)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        log_ffmpeg_command(logging.getLogger(LOGGER), argv)
    assert argv == snapshot
    out = strip_directories(argv)
    assert out is not argv
    assert argv == snapshot


def test_path_objects_and_odd_items_do_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    argv = ["ffmpeg", "-i", Path(f"/home/{DIR}/a.mkv"), "", "\n", "a\x00b", Path(f"/o/{DIR}/o.mp4")]
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        log_ffmpeg_command(logging.getLogger(LOGGER), argv)  # type: ignore[arg-type]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert infos
    assert DIR not in infos[0]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["ffmpeg"],
        ["ffmpeg", "-i"],
        ["ffmpeg", "--"],
        ["ffmpeg", "--", "--"],
        ["ffmpeg", "-i", "-c", "copy", f"/{DIR}/o.mp4"],
        ["ffmpeg", "-i", "pipe:"],
        ["ffmpeg", "-i", "file:"],
        ["ffmpeg", "-i", "file:///"],
        ["ffmpeg", "-i", "concat:|"],
        ["ffmpeg", "-i", "/"],
        ["ffmpeg", "-i", "//"],
        ["ffmpeg", "-i", "~"],
        ["ffmpeg", "-i", "C:"],
        ["ffmpeg", "-i", "\\\\srv"],
    ],
)
def test_degenerate_argv_never_raises(argv: list[str]) -> None:
    out = strip_directories(argv)
    assert len(out) == len(argv)
    logging.getLogger(LOGGER).setLevel(logging.DEBUG)
    log_ffmpeg_command(logging.getLogger(LOGGER), argv)


def test_nothing_is_formatted_when_both_levels_are_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise AssertionError("formatted although disabled")

    logger = logging.getLogger(LOGGER)
    logger.setLevel(logging.ERROR)
    monkeypatch.setattr(cc_logging, "strip_directories", boom)
    monkeypatch.setattr(cc_logging, "format_command", boom)
    log_ffmpeg_command(logger, SHAPES[0])


def test_huge_argv_is_fast_and_linear() -> None:
    argv = ["ffmpeg", *["-metadata", "k=/a/b"] * 20_000, f"/{DIR}/o.mp4"]
    out = strip_directories(argv)
    assert out[-1] == "o.mp4"
    assert out[:-1] == argv[:-1]


_SEG = st.text(alphabet=string.ascii_letters + string.digits + " _-.\u00e9\u6620", min_size=1)


@given(
    dirs=st.lists(_SEG.map(lambda s: "D@" + s), min_size=1, max_size=4),
    name=_SEG.map(lambda s: "f" + s),
    out=_SEG.map(lambda s: "o" + s),
)
def test_property_absolute_paths_lose_every_directory(dirs: list[str], name: str, out: str) -> None:
    prefix = "/" + "/".join(dirs) + "/"
    argv = [
        "/opt/bin/ffmpeg",
        "-i",
        prefix + name,
        "-vf",
        f"subtitles={prefix}{name}",
        prefix + out,
    ]
    reduced = strip_directories(argv)
    joined = "\n".join(reduced)
    assert "D@" not in joined
    assert reduced[0] == "ffmpeg"
    assert reduced[2] == name
    assert reduced[-1] == out


# --- Former gaps D1-D3 of handoff 008, fixed in handoff 016. ----------------------------


def test_lavfi_input_with_slash_is_not_damaged() -> None:
    value = "color=c=black:s=640x360:r=30000/1001"
    assert strip_directories(["ffmpeg", "-f", "lavfi", "-i", value, "-t", "1", "x.mp4"])[4] == value


def test_apostrophe_in_directory_with_ffmpeg_quoting_does_not_leak() -> None:
    graph = "subtitles='/home/o'\\''brien/PrivateMovies/a.srt'"
    assert "PrivateMovies" not in strip_directories(["ffmpeg", "-vf", graph])[2]


def test_relative_output_in_the_middle_is_reduced() -> None:
    argv = ["ffmpeg", "-i", "a.mkv", "-map", "0", "PrivateOut/dir/a.mp4", "-map", "1", "b.mp4"]
    assert "PrivateOut" not in " ".join(strip_directories(argv))


# --- Regression tests for the D1-D3 fixes (handoff 016) ------------------------------------------


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("movie=/a/b/c.mkv", "movie=c.mkv"),
        ("movie=filename=/a/b/c.mkv", "movie=filename=c.mkv"),
        ("movie='/a b/c d.mkv'", "movie='c d.mkv'"),
        ("movie=/a/b/c.mkv[v];anullsrc=r=48000/1", "movie=c.mkv[v];anullsrc=r=48000/1"),
        ("testsrc=size=1280x720:rate=30000/1001", "testsrc=size=1280x720:rate=30000/1001"),
        ("anullsrc=r=48000:cl=stereo", "anullsrc=r=48000:cl=stereo"),
        ("sine=f=440:b=4:d=2", "sine=f=440:b=4:d=2"),
    ],
)
@pytest.mark.parametrize("with_lavfi", [True, False])
def test_lavfi_style_input_is_reduced_as_a_filter(
    src: str, expected: str, with_lavfi: bool
) -> None:
    head = ["ffmpeg", "-f", "lavfi"] if with_lavfi else ["ffmpeg"]
    assert strip_directories([*head, "-i", src, "-t", "1", "x.mp4"])[len(head) + 1] == expected


def test_lavfi_format_applies_to_the_next_input_only() -> None:
    argv = [
        "ffmpeg",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:r=30000/1001",
        "-i",
        "/home/PrivateDir/a.mkv",
        "/o/out.mp4",
    ]
    assert strip_directories(argv) == [
        "ffmpeg",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:r=30000/1001",
        "-i",
        "a.mkv",
        "out.mp4",
    ]


def test_other_input_format_keeps_path_reduction() -> None:
    argv = ["ffmpeg", "-f", "matroska", "-i", "/home/PrivateDir/a.mkv", "x.mp4"]
    assert strip_directories(argv)[4] == "a.mkv"


def test_input_name_with_equals_that_is_an_absolute_path_is_still_a_path() -> None:
    assert strip_directories(["ffmpeg", "-i", "/home/PrivateDir/a=b/c.mkv", "x.mp4"])[2] == "c.mkv"


@pytest.mark.parametrize(
    "graph",
    [
        "subtitles='/home/o'\\''brien/PrivateMovies/a.srt'",
        "subtitles='/home/'\\''x/PrivateMovies/a.srt'",
        "subtitles='/home/o'\\'''\\''brien/PrivateMovies/a.srt'",
        "subtitles='/PrivateMovies/it'\\''s here/a.srt':force_style='Fontsize=20'",
        "movie='/home/o'\\''b/PrivateMovies/a.mkv'[v]",
        "subtitles=/home/o\\'brien/PrivateMovies/a.srt",
        "subtitles=/home/u/Mov\\\\:ies/PrivateMovies/a.srt",
        "subtitles=/home/u/Mov\\:ies/PrivateMovies/a.srt",
        "subtitles=C\\\\:/Users/PrivateMovies/a.srt",
        "subtitles=C\\:/Users/PrivateMovies/a.srt",
    ],
)
def test_filter_file_quoting_and_escapes_do_not_leak(graph: str) -> None:
    reduced = strip_directories(["ffmpeg", "-vf", graph])[2]
    assert "PrivateMovies" not in reduced
    assert "home" not in reduced
    assert "Users" not in reduced
    assert (
        reduced.rstrip("'").endswith(("a.srt", "a.mkv", "a.srt'", "']", "[v]"))
        or "force_style" in reduced
    )


def test_filter_file_apostrophe_result_and_following_options_are_kept() -> None:
    graph = (
        "subtitles='/home/o'\\''brien/PrivateMovies/a.srt'"
        ":force_style='Fontsize=20',scale=iw/2:ih/2"
    )
    assert strip_directories(["ffmpeg", "-vf", graph])[2] == (
        "subtitles='a.srt':force_style='Fontsize=20',scale=iw/2:ih/2"
    )


def test_filter_file_double_escaped_colon_in_name_is_kept() -> None:
    graph = "subtitles=/home/PrivateDir/a\\\\:b.srt,scale=640:360"
    assert strip_directories(["ffmpeg", "-vf", graph])[2] == "subtitles=a\\\\:b.srt,scale=640:360"


def test_filter_file_plain_quoted_value_without_directory_is_unchanged() -> None:
    graph = "subtitles='it'\\''s.srt'"
    assert strip_directories(["ffmpeg", "-vf", graph])[2] == graph


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["ffmpeg", "-i", "a.mkv", "-map", "0", "Priv/dir/a.mp4", "-map", "1", "b.mp4"],
            ["ffmpeg", "-i", "a.mkv", "-map", "0", "a.mp4", "-map", "1", "b.mp4"],
        ),
        (
            ["ffmpeg", "-i", "a.mkv", "-c:v", "libx264", "Priv/a.mp4", "-c", "copy", "Priv/b.mp4"],
            ["ffmpeg", "-i", "a.mkv", "-c:v", "libx264", "a.mp4", "-c", "copy", "b.mp4"],
        ),
        (
            ["ffmpeg", "-y", "-i", "a.mkv", "-an", "Priv/a.mp4", "-vn", "Priv/b.mka"],
            ["ffmpeg", "-y", "-i", "a.mkv", "-an", "a.mp4", "-vn", "b.mka"],
        ),
        (
            [
                "ffmpeg",
                "-i",
                "a.mkv",
                "-vf",
                "scale=iw/2:ih/2",
                "Priv/a.mp4",
                "-map",
                "0:1",
                "b.mp4",
            ],
            ["ffmpeg", "-i", "a.mkv", "-vf", "scale=iw/2:ih/2", "a.mp4", "-map", "0:1", "b.mp4"],
        ),
        (
            ["ffmpeg", "-i", "a.mkv", "-metadata", "title=a/b", "Priv/a.mp4"],
            ["ffmpeg", "-i", "a.mkv", "-metadata", "title=a/b", "a.mp4"],
        ),
    ],
)
def test_operands_in_the_middle_are_reduced(argv: list[str], expected: list[str]) -> None:
    assert strip_directories(argv) == expected


@pytest.mark.parametrize(
    "argv",
    [
        ["ffmpeg", "-i", "a.mkv", "-map", "0", "-c:v", "libx264", "-preset", "slow", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-map", "0:v:0", "-map", "0:a:0", "-t", "10", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-ss", "-5", "-metadata", "title=a/b", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-vf", "scale=iw/2:ih/2,fps=30000/1001", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-aspect", "16/9", "-r", "30000/1001", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-metadata:s:a:0", "title=x/y", "-map_metadata", "-1", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-f", "mp4", "-movflags", "+faststart/x", "-"],
        [
            "ffmpeg",
            "-i",
            "a.mkv",
            "-filter_complex",
            "[0:v]scale=1/2:1/2[v]",
            "-map",
            "[v]",
            "o.mp4",
        ],
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec/x", "-of", "json", "a.mkv"],
        ["ffprobe", "-show_streams", "-show_format", "-of", "json", "a.mkv"],
    ],
)
def test_option_values_that_are_not_paths_are_unchanged(argv: list[str]) -> None:
    assert strip_directories(argv) == argv


def test_ffprobe_show_options_with_values_do_not_make_the_next_argument_an_operand() -> None:
    argv = ["ffprobe", "-show_entries", "format=filename/x", "-of", "json", "/p/Priv/a.mkv"]
    assert strip_directories(argv) == [
        "ffprobe",
        "-show_entries",
        "format=filename/x",
        "-of",
        "json",
        "a.mkv",
    ]


def test_strip_directories_after_fix_still_returns_a_new_list_without_mutating() -> None:
    argv = ["ffmpeg", "-f", "lavfi", "-i", "movie=/a/b/c.mkv", "-map", "0", "P/a.mp4", "b.mp4"]
    snapshot = list(argv)
    out = strip_directories(argv)
    assert out is not argv
    assert argv == snapshot
    assert out[4] == "movie=c.mkv"
    assert out[7] == "a.mp4"


_NAME = st.text(
    alphabet=string.ascii_letters + string.digits + " _-.'", min_size=1, max_size=8
).filter(lambda s: s.strip(" .") != "" and s not in {".", ".."})


def _ffmpeg_quote(text: str) -> str:
    """Quote ``text`` the way ffmpeg expects: wrap in quotes, write a literal quote as ``'\\''``."""
    return "'" + text.replace("'", "'\\''") + "'"


@given(dirs=st.lists(_NAME.map(lambda s: "D@" + s), min_size=1, max_size=4), name=_NAME)
def test_property_quoted_filter_paths_with_apostrophes_lose_every_directory(
    dirs: list[str], name: str
) -> None:
    path = "/" + "/".join(dirs) + "/F" + name
    graph = f"subtitles={_ffmpeg_quote(path)}:force_style='Fontsize=20'"
    reduced = strip_directories(["ffmpeg", "-vf", graph])[2]
    assert "D@" not in reduced
    assert reduced.endswith(":force_style='Fontsize=20'")


@given(
    dirs=st.lists(_NAME.map(lambda s: "D@" + s), min_size=1, max_size=3),
    out=_NAME.map(lambda s: "o" + s),
)
def test_property_middle_relative_outputs_lose_every_directory(dirs: list[str], out: str) -> None:
    path = "/".join(dirs) + "/" + out
    argv = ["ffmpeg", "-i", "a.mkv", "-map", "0", path, "-map", "1", "b.mp4"]
    reduced = strip_directories(argv)
    assert "D@" not in "\n".join(reduced)
    assert reduced[5] == out


# ----------------------------------------------------------------------
# M11.2 low-severity fixes (handoff 017 D4-D6): linear time, unterminated quotes, unknown flags.

# ---- D4: linear time ----


@pytest.mark.parametrize(
    "value",
    [
        "subtitles=/a/b" + "\\" * 100_000 + ":x",  # run before a colon: no separator, all kept
        "subtitles=/a/b" + "\\" * 100_000 + "x",  # run before a plain char: one separator
        "subtitles=/a/b" + "\\\\:" * 33_000,
        "subtitles='" + "/a" * 50_000,
        "subtitles=" + "'\\''" * 25_000,
        "subtitles='a" * 10_000,
        "movie=a/" * 12_000,
    ],
    ids=["run-colon", "run-char", "double-escaped-colons", "unclosed-long", "quote-escapes",
         "many-lone-quotes", "many-movie"],
)  # fmt: skip
def test_pathological_filter_values_finish_quickly(value: str) -> None:
    start = time.perf_counter()
    strip_directories(["ffmpeg", "-vf", value, "x.mp4"])
    assert time.perf_counter() - start < 1.0


def test_backslash_run_semantics_unchanged() -> None:
    # a run of 2+ backslashes is a (Windows) separator unless it escapes a colon
    assert strip_directories(["ffmpeg", "-vf", "subtitles=C\\\\Users\\\\u\\\\a.srt", "x.mp4"]) == [
        "ffmpeg", "-vf", "subtitles=a.srt", "x.mp4",
    ]  # fmt: skip
    assert strip_directories(["ffmpeg", "-vf", "subtitles=/p/q\\\\\\\\:r/r.srt", "x.mp4"])[2] == (
        "subtitles=r.srt"
    )


# ---- D5: unterminated quote fails closed ----


@pytest.mark.parametrize(
    ("graph", "expected"),
    [
        ("subtitles='/p/q/r.srt", "subtitles='r.srt"),
        ("subtitles='/home/u/PRIV/a b.srt", "subtitles='a b.srt"),
        ("[0:v]subtitles='/p/q/r.srt", "[0:v]subtitles='r.srt"),
        ("subtitles=/p/q'r/s.srt", "subtitles=s.srt"),
        ("movie='/p/q/r.mkv", "movie='r.mkv"),
        (
            "subtitles='/p/o'\\''b/r.srt",
            "subtitles=r.srt",
        ),  # closes, escaped quote, reopens unclosed
        ("subtitles='/p/q/r.srt'", "subtitles='r.srt'"),  # balanced: unchanged behaviour
    ],
)
def test_unterminated_quote_is_reduced_to_basename(graph: str, expected: str) -> None:
    assert strip_directories(["ffmpeg", "-vf", graph, "x.mp4"]) == [
        "ffmpeg", "-vf", expected, "x.mp4",
    ]  # fmt: skip


def test_unterminated_quote_never_leaves_a_directory() -> None:
    out = strip_directories(["ffmpeg", "-vf", "subtitles='/home/PRIV/x/y.srt:si=0", "x.mp4"])
    assert "PRIV" not in " ".join(out)


# ---- D6: operand detection after value-less flags ----


@pytest.mark.parametrize("flag", sorted(clog._FLAG_OPTIONS))
def test_every_listed_flag_is_followed_by_a_reduced_output(flag: str) -> None:
    out = strip_directories(["ffmpeg", "-i", "a.mkv", f"-{flag}", "out/dir/x.mp4"])
    assert out == ["ffmpeg", "-i", "a.mkv", f"-{flag}", "x.mp4"]
    # extensionless relative outputs only work because the flag is known
    out = strip_directories(["ffmpeg", "-i", "a.mkv", f"-{flag}", "out/x"])
    assert out[-1] == "x"


@pytest.mark.parametrize(
    "flag",
    ["copyinkf", "autoscale", "noautoscale", "noautorotate", "nostdin", "ignore_unknown",
     "copy_unknown", "display_hflip", "force_fps", "fix_sub_duration", "find_stream_info",
     "recast_media", "seek_timestamp", "stdin", "hex", "dump", "debug_ts", "benchmark_all"],
)  # fmt: skip
def test_flags_that_were_missing_now_reduce_a_relative_output(flag: str) -> None:
    assert strip_directories(["ffmpeg", "-i", "a.mkv", f"-{flag}", "out/x"])[-1] == "x"


def test_unknown_flag_with_media_extension_fails_closed() -> None:
    assert strip_directories(["ffmpeg", "-i", "a.mkv", "-futureflag", "out/PRIV/x.mp4"]) == [
        "ffmpeg", "-i", "a.mkv", "-futureflag", "x.mp4",
    ]  # fmt: skip
    assert strip_directories(["ffmpeg", "-i", "a.mkv", "-futureflag", "out\\x.mkv"])[-1] in (
        "x.mkv",
        "out\\x.mkv",  # POSIX splitting: backslash is not a separator there
    )


def test_unknown_flag_without_extension_is_a_documented_gap() -> None:
    assert strip_directories(["ffmpeg", "-i", "a.mkv", "-futureflag", "out/x"])[-1] == "out/x"


@pytest.mark.parametrize(
    "argv",
    [
        ["ffmpeg", "-aspect", "16/9", "o.mp4"],
        ["ffmpeg", "-r", "30000/1001", "o.mp4"],
        ["ffmpeg", "-futureopt", "30000/1001", "o.mp4"],
        ["ffmpeg", "-futureopt", "title=a/b.mp4", "o.mp4"],
        ["ffmpeg", "-metadata", "title=a/b.mp4", "o.mp4"],
        ["ffmpeg", "-user_agent", "Mozilla/5.0 (X11; Linux) Safari/537.36", "o.mp4"],
        ["ffmpeg", "-headers", "Referer: http://h/a/b.mp4\r\n", "o.mp4"],
        ["ffmpeg", "-futureopt", "a/b", "o.mp4"],
        ["ffmpeg", "-futureopt", "1.5/2.5", "o.mp4"],
        ["ffmpeg", "-futureopt", "http://h/a/b.mp4", "o.mp4"],
        ["ffmpeg", "-futureopt", "pipe:1", "o.mp4"],
        ["ffmpeg", "-ss", "-5", "-t", "10", "o.mp4"],
        ["ffmpeg", "-map", "0:v:0", "-c:a", "aac", "-b:a", "192k", "o.mp4"],
        ["ffmpeg", "-futureopt", "a/b.unknownext", "o.mp4"],
    ],
)
def test_non_path_values_are_not_corrupted(argv: list[str]) -> None:
    assert strip_directories(argv) == argv


def test_input_list_not_mutated_and_result_is_new() -> None:
    argv = ["ffmpeg", "-i", "a/b.mkv", "-copyinkf", "out/x.mp4"]
    snapshot = list(argv)
    out = strip_directories(argv)
    assert argv == snapshot and out is not argv


# ----------------------------------------------------------------------
# Tester re-check of M11.2 fix round 1: operand state machine, filter quoting, perf, order.

MARK = "PRIV"

_ALPHA = "abc XY_-.:'\\,;[]=%"


def _q(path: str) -> str:
    return "'" + path.replace("'", "'\\''") + "'"


def _esc1(path: str) -> str:
    """Option-value escaping: backslash before ``\\``, ``'`` and ``:``."""
    return "".join("\\" + c if c in "\\':" else c for c in path)


def _esc2(path: str) -> str:
    """Filtergraph-level escaping on top of ``_esc1``: backslash before ``\\ ' , ; [ ]``."""
    return "".join("\\" + c if c in "\\',;[]" else c for c in _esc1(path))


_RNAME = st.text(alphabet=_ALPHA, min_size=1, max_size=6).filter(lambda s: s.strip(" .") != "")
_DIRS = st.lists(_RNAME.map(lambda s: MARK + s), min_size=1, max_size=3)
_BASE = st.text(alphabet="abcXY_-", min_size=1, max_size=5).map(lambda s: s + ".srt")


@settings(max_examples=300, deadline=None)
@given(dirs=_DIRS, base=_BASE, which=st.sampled_from(["subtitles", "ass", "movie"]))
@pytest.mark.parametrize("escape", [_q, _esc1, _esc2], ids=["quoted", "escaped1", "escaped2"])
def test_property_correctly_escaped_filter_paths_never_leak_a_directory(
    dirs: list[str], base: str, which: str, escape: object
) -> None:
    if escape is _esc1:  # level-1 only is valid in a graph only without , ; [ ]
        dirs = [d.translate(str.maketrans("", "", ",;[]")) for d in dirs]
    path = "/" + "/".join(dirs) + "/" + base
    esc = escape  # type: ignore[assignment]
    graph = f"[0:v]{which}={esc(path)}[o]"  # type: ignore[operator]
    got = strip_directories(["ffmpeg", "-filter_complex", graph, "x.mp4"])[2]
    assert MARK not in got, (graph, got)


def test_info_log_has_no_directory_and_debug_is_exact_for_real_shapes(tmp_path: Path) -> None:
    shapes = [
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-ss", "30", "-i", f"/h/{MARK}/a b.mkv",
            "-map", "0:v:0", "-map", "0:a:1", "-c:v", "libx264", "-preset", "veryfast",
            "-b:a", "192k", "-metadata", "title=a/b", "-aspect", "16/9",
            "-vf", f"scale=1280:-2,subtitles='/h/{MARK}/s.srt':force_style='Fontsize=24'",
            "-f", "mp4", "-movflags", "frag_keyframe+empty_moov",
            "-progress", f"/var/{MARK}/prog.txt", "pipe:1",
        ],
        [
            "ffmpeg", "-i", "http://127.0.0.1:8000/m/abc?token=SECRETTOK", "-c", "copy",
            "-f", "hls", "-hls_segment_filename", f"/var/{MARK}/seg_%03d.ts",
            f"/var/{MARK}/out.m3u8",
        ],
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "json",
         f"/h/{MARK}/a.mkv"],
    ]  # fmt: skip
    for level, name in ((logging.INFO, "info"), (logging.DEBUG, "debug")):
        log = tmp_path / name
        setup_logging(level=level, log_dir=log, console=False)
        try:
            for argv in shapes:
                log_ffmpeg_command(logging.getLogger(f"{APP}.core.ffmpeg"), argv)
            for h in logging.getLogger(APP).handlers:
                h.flush()
            text = "".join(p.read_text(encoding="utf-8") for p in log.iterdir())
        finally:
            _close()
        assert "SECRETTOK" not in text
        assert "token=***" in text
        assert "-i 'http://127.0.0.1:8000/m/abc?token=***'" in text
        if level == logging.INFO:
            assert MARK not in text
        else:
            assert f"/h/{MARK}/a b.mkv" in text


def _close() -> None:
    root = logging.getLogger(APP)
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    root.setLevel(logging.NOTSET)
    root.propagate = True
    logging.getLogger(f"{APP}.core.ffmpeg").setLevel(logging.NOTSET)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["ffmpeg", "-f", "lavfi", "-f", "mp4", "-i", "d/a.mp4", "x.mp4"],
         ["ffmpeg", "-f", "lavfi", "-f", "mp4", "-i", "a.mp4", "x.mp4"]),
        (["ffmpeg", "-i", "-weird/a.mkv", "x.mp4"], ["ffmpeg", "-i", "a.mkv", "x.mp4"]),
        (["ffmpeg", "-f", "lavfi", "-i", "a=1/2", "-i", "/h/x.mkv", "o/p.mp4"],
         ["ffmpeg", "-f", "lavfi", "-i", "a=1/2", "-i", "x.mkv", "p.mp4"]),
        (["ffmpeg", "-f", "lavfi", "-i", "color=r=30000/1001", "-f", "lavfi", "-i", "sine=f=1/2",
          "/x/y.mp4"],
         ["ffmpeg", "-f", "lavfi", "-i", "color=r=30000/1001", "-f", "lavfi", "-i", "sine=f=1/2",
          "y.mp4"]),
        (["ffmpeg", "-filter_complex", "movie=/a/b/c.mkv[v];movie='/d e/f.mkv'[w];[v][w]overlay",
          "-map", "[o]", "/o/out.mp4"],
         ["ffmpeg", "-filter_complex", "movie=c.mkv[v];movie='f.mkv'[w];[v][w]overlay",
          "-map", "[o]", "out.mp4"]),
        (["ffmpeg", "-vf", "[0:v]split[a][b];[a]subtitles=/p/q/r.srt:si=0[c];[b]scale=1/2:1[d]",
          "x.mp4"],
         ["ffmpeg", "-vf", "[0:v]split[a][b];[a]subtitles=r.srt:si=0[c];[b]scale=1/2:1[d]",
          "x.mp4"]),
        (["ffmpeg", "-vf", "subtitles='a b'/c.srt", "x.mp4"],
         ["ffmpeg", "-vf", "subtitles=c.srt", "x.mp4"]),
        (["ffmpeg", "-vf", "subtitles=/p/q\\\\\\\\:r/r.srt", "x.mp4"],
         ["ffmpeg", "-vf", "subtitles=r.srt", "x.mp4"]),
        (["ffmpeg", "-i", "a.mkv", "--", "/x/y.mp4"], ["ffmpeg", "-i", "a.mkv", "--", "y.mp4"]),
        (["ffmpeg", "-i", "a.mkv", "-map", "0:v", "-c", "copy", "o1/a.mp4", "-map", "0:a",
          "-c", "aac", "/o2/b.m4a"],
         ["ffmpeg", "-i", "a.mkv", "-map", "0:v", "-c", "copy", "a.mp4", "-map", "0:a",
          "-c", "aac", "b.m4a"]),
        (["ffprobe", "-show_streams", "-show_data_hash", "sha256", "-show_log", "24",
          "-show_optional_fields", "always", "-i", "/h/a.mkv"],
         ["ffprobe", "-show_streams", "-show_data_hash", "sha256", "-show_log", "24",
          "-show_optional_fields", "always", "-i", "a.mkv"]),
        (["ffmpeg", "-vf", "drawtext=fontfile=/usr/fonts/x.ttf:textfile=/h/u/t.txt:text='a/b'",
          "x.mp4"],
         ["ffmpeg", "-vf", "drawtext=fontfile=x.ttf:textfile=t.txt:text='a/b'", "x.mp4"]),
    ],
)  # fmt: skip
def test_recheck_operand_and_filter_shapes(argv: list[str], expected: list[str]) -> None:
    snap = list(argv)
    assert strip_directories(argv) == expected
    assert argv == snap


def test_long_backslash_run_before_colon_is_fast_enough_at_path_max() -> None:
    # PATH_MAX-sized runs are the realistic worst case; see handoff D4 for the quadratic tail.
    arg = "subtitles=/a/b" + "\\" * 4096 + ":x"
    start = time.perf_counter()
    strip_directories(["ffmpeg", "-vf", arg, "x.mp4"])
    assert time.perf_counter() - start < 1.0


# ----------------------------------------------------------------------
# Tester checks for the M0.2 / M11.2 low-severity fix round (handoff 018).
#
# - real SIGINT delivery to the two fixture scripts (not a monkeypatched KeyboardInterrupt);
# - the D4 separator regex gives exactly the old regex's answers;
# - app-shaped ffmpeg/ffprobe argv: no directory survives, no non-path value changes;
# - ``_FLAG_OPTIONS`` against the local ffmpeg/ffprobe (value-less really means value-less).

snap = load_script("snapshot_ffprobe")

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg"
)


# ---------------------------------------------------------------- M11.2 D4: regex equivalence

OLD_SEPARATORS = re.compile(r"/|\\\\+(?![\\:])")


def test_new_separator_regex_splits_exactly_like_the_old_one() -> None:
    """Exhaustive over every string of length <= 8 from the characters that matter."""
    for length in range(9):
        for chars in itertools.product("\\:/a", repeat=length):
            text = "".join(chars)
            assert clog._FILTER_SEPARATORS.split(text) == OLD_SEPARATORS.split(text), text


# ---------------------------------------------------------------- M11.2 D5/D6: argv shapes

SRC = "/home/me/Videos/My Show/ep 1 (2020).mkv"
SUB = "/home/me/.cache/cp/sub's.srt"
OUT = "/var/tmp/cp/job 7/out.mp4"
Q_SRC = "'" + SRC.replace("'", "'\\''") + "'"


def _quoted(path: str) -> str:
    return "'" + path.replace("'", "'\\''") + "'"


APP_ARGV = {
    "transcode": [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-y",
        "-ss",
        "12.5",
        "-i",
        SRC,
        "-map",
        "0:v:0",
        "-map",
        "0:a:1",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-b:v",
        "2M",
        "-maxrate",
        "4M",
        "-bufsize",
        "8M",
        "-vf",
        "scale=iw/2:ih,format=yuv420p",
        "-aspect",
        "16/9",
        "-r",
        "30000/1001",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "2",
        "-f",
        "mp4",
        "-movflags",
        "frag_keyframe+empty_moov",
        "pipe:1",
    ],
    "burn_in": [
        "ffmpeg",
        "-i",
        SRC,
        "-vf",
        f"subtitles={_quoted(SUB)}:force_style='FontSize=24'",
        "-c:v",
        "libx264",
        "-an",
        "-f",
        "mp4",
        OUT,
    ],
    "hls": [
        "ffmpeg",
        "-i",
        SRC,
        "-c",
        "copy",
        "-f",
        "hls",
        "-hls_time",
        "4",
        "-hls_segment_filename",
        "/var/tmp/cp/job 7/seg%03d.ts",
        "/var/tmp/cp/job 7/index.m3u8",
    ],
    "segment_muxer": [
        "ffmpeg",
        "-i",
        SRC,
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        "10",
        "-segment_list",
        "/var/tmp/cp/list.m3u8",
        "-segment_format",
        "mpegts",
        "/var/tmp/cp/s%05d.ts",
    ],
    "remux_flags": [
        "ffmpeg",
        "-re",
        "-copyinkf",
        "-accurate_seek",
        "-noautorotate",
        "-i",
        SRC,
        "-vn",
        "-sn",
        "-dn",
        "-shortest",
        "-c",
        "copy",
        "-f",
        "mp4",
        OUT,
    ],
    "probe": [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "-select_streams",
        "v:0",
        "-count_frames",
        "-pretty",
        SRC,
    ],
    "extract_subs": ["ffmpeg", "-y", "-i", SRC, "-map", "0:s:0", "-c:s", "webvtt", SUB],
    "thumbnail": ["ffmpeg", "-ss", "00:01:00", "-i", SRC, "-vframes", "1", "-q:v", "2", OUT],
}


@pytest.mark.parametrize("name", sorted(APP_ARGV))
def test_app_shaped_argv_leaks_no_directory(name: str) -> None:
    out = strip_directories(APP_ARGV[name])
    joined = "\n".join(out)
    for leaked in ("/home", "/var", "Videos", ".cache", "job 7", "My Show"):
        assert leaked not in joined, (leaked, out)
    assert len(out) == len(APP_ARGV[name])


@pytest.mark.parametrize("name", sorted(APP_ARGV))
def test_app_shaped_argv_only_changes_path_arguments(name: str) -> None:
    before = APP_ARGV[name]
    after = strip_directories(before)
    for old, new in zip(before, after, strict=True):
        if old != new:
            assert "/" in old, (old, new)
            assert new == old.rsplit("/", 1)[-1] or "'" in old or "subtitles" in old


def test_burn_in_filter_keeps_everything_but_the_directory() -> None:
    out = strip_directories(APP_ARGV["burn_in"])
    assert out[out.index("-vf") + 1] == "subtitles='sub'\\''s.srt':force_style='FontSize=24'"


@pytest.mark.parametrize(
    "argv",
    [
        ["ffmpeg", "-i", "a.mkv", "-metadata", "title=a/b.mp4", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-vf", "scale=iw/2:ih", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-filter_complex", "[0:v]scale=1/2:3[v]", "-map", "[v]", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-map", "0:v:0", "-b:v", "2M", "-r", "30000/1001", "o.mp4"],
        ["ffmpeg", "-i", "http://h/a/b.mp4", "-referer", "http://h/x/y.html", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-headers", "Referer: http://h/a/b.mp4\r\n", "o.mp4"],
        ["ffmpeg", "-i", "pipe:0", "-f", "mp4", "pipe:1"],
        ["ffmpeg", "-i", "a.mkv", "-t", "00:01:00", "-ss", "-5", "-aspect", "16/9", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-x264-params", "keyint=60:min-keyint=30", "o.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-vsync", "cfr", "-fps_mode", "vfr", "-disposition", "default"],
    ],
)  # fmt: skip
def test_non_path_option_values_survive(argv: list[str]) -> None:
    assert strip_directories(argv) == argv


@pytest.mark.parametrize(
    ("graph", "expected"),
    [
        ("x=1,movie='/a/b.mkv[v]", "x=1,movie='b.mkv[v]"),
        ("subtitles=filename='/a/b/c.srt:si=0", "subtitles=filename='c.srt:si=0"),
        ("subtitles='r.srt", "subtitles='r.srt"),
        ("subtitles=''", "subtitles=''"),
        ("ass='C:\\\\a\\\\b.ass", "ass='b.ass"),
    ],
)
def test_unterminated_and_balanced_quotes(graph: str, expected: str) -> None:
    assert strip_directories(["ffmpeg", "-vf", graph, "o.mp4"])[2] == expected


@pytest.mark.parametrize("count", [1_000, 100_000, 400_000])
@pytest.mark.parametrize(
    "shape",
    ["subtitles=/p/{b}:x.srt", "subtitles='/p/{b}", "subtitles=/p/{b}/x.srt", "a={b}subtitles='/a"],
)
def test_backslash_runs_are_linear(shape: str, count: int) -> None:
    value = shape.format(b="\\" * count)
    start = time.perf_counter()
    strip_directories(["ffmpeg", "-vf", value, "o.mp4"])
    assert time.perf_counter() - start < 1.5


def test_returns_a_new_list_and_leaves_the_input_alone() -> None:
    argv = list(APP_ARGV["transcode"])
    snapshot = list(argv)
    out = strip_directories(argv)
    assert out is not argv and argv == snapshot


# ---------------------------------------------------------------- _FLAG_OPTIONS vs real binaries


def _consumes_next_argument(
    program: str, flag: str, *, output_side: bool, sample: Path | None = None
) -> bool:
    """True when ``-flag`` swallows the argument after it (the option takes a value)."""
    if program == "ffprobe":
        # a flag leaves "-show_format" alone, so the format section is printed
        assert sample is not None
        run = subprocess.run(
            [
                "ffprobe",
                "-hide_banner",
                "-loglevel",
                "error",
                f"-{flag}",
                "-show_format",
                str(sample),
            ],
            capture_output=True,
        )
        return b"[FORMAT]" not in run.stdout
    source = ["-f", "lavfi", "-i", "nullsrc=d=0.04"]
    sink = ["-f", "null", "-"]
    args = [*source, f"-{flag}", *sink] if output_side else [f"-{flag}", *source, *sink]
    run = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        cwd=Path.cwd(),
    )
    return run.returncode != 0


# (flag, output side?) known value-less on ffmpeg 6.1: every one must be listed
FFMPEG_VALUELESS = [
    ("y", False), ("n", False), ("stats", False), ("hide_banner", False), ("xerror", False),
    ("ignore_unknown", False), ("copyts", False), ("start_at_zero", False), ("bitexact", False),
    ("re", False), ("accurate_seek", False), ("find_stream_info", False), ("display_hflip", False),
    ("display_vflip", False), ("recast_media", False), ("auto_conversion_filters", False),
    ("an", True), ("sn", True), ("dn", True), ("shortest", True), ("copyinkf", True),
    ("force_fps", True), ("fix_sub_duration", False),
]  # fmt: skip


@needs_ffmpeg
@pytest.mark.parametrize(("flag", "output_side"), FFMPEG_VALUELESS)
def test_listed_flag_is_really_value_less_in_the_local_ffmpeg(
    flag: str, output_side: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert flag in clog._FLAG_OPTIONS
    assert not _consumes_next_argument("ffmpeg", flag, output_side=output_side)


@needs_ffmpeg
@pytest.mark.parametrize(
    "flag",
    ["bitexact", "byte_binary_prefix", "count_frames", "count_packets", "find_stream_info",
     "pretty", "private", "sexagesimal"],
)  # fmt: skip
def test_listed_ffprobe_flag_is_really_value_less(flag: str, tmp_path: Path) -> None:
    sample = tmp_path / "t.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "nullsrc=d=0.1", "-c:v", "mpeg4",
         str(sample)],
        check=True,
    )  # fmt: skip
    assert flag in clog._FLAG_OPTIONS
    assert not _consumes_next_argument("ffprobe", flag, output_side=False, sample=sample)


@pytest.mark.xfail(strict=True, reason="tester D1: ffprobe -unit/-prefix are value-less, unlisted")
@pytest.mark.parametrize("flag", ["unit", "prefix"])
def test_ffprobe_unit_and_prefix_flags_reduce_a_relative_operand(flag: str) -> None:
    assert strip_directories(["ffprobe", f"-{flag}", "dir/clip"])[-1] == "clip"


@pytest.mark.xfail(strict=True, reason="tester D2: fix_sub_duration_heartbeat is value-less")
def test_fix_sub_duration_heartbeat_reduces_a_relative_output() -> None:
    out = strip_directories(["ffmpeg", "-i", "a.mkv", "-fix_sub_duration_heartbeat", "out/x"])
    assert out[-1] == "x"


@pytest.mark.parametrize(
    "argv",
    [
        ["ffmpeg", "-autorotate", "0", "-i", "a.mkv", "-c", "copy", "out/x.mp4"],
        ["ffmpeg", "-i", "a.mkv", "-autoscale", "0", "out/x"],
        ["ffmpeg", "-seek_timestamp", "1", "-i", "a.mkv", "out/x"],
        ["ffmpeg", "-i", "a.mkv", "-noautoscale", "out/x"],
    ],
)
def test_value_taking_bool_options_still_end_with_a_reduced_output(argv: list[str]) -> None:
    """ffmpeg 6.1 takes ``-autorotate 0`` / ``-autoscale 0`` / ``-seek_timestamp 1`` with a value
    although they are listed as flags: the value ("0") is harmlessly treated as an operand."""
    out = strip_directories(argv)
    assert out[-1] == argv[-1].rsplit("/", 1)[-1]
    assert out[:-1] == argv[:-1]
