"""Structured logging setup: console plus a rotating file in the platform log directory."""

import logging
import logging.handlers
import os
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from chromecastplaylist.core.paths import APP_NAME, log_dir

LOG_FILE_NAME = "chromecastplaylist.log"
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

_MAX_BYTES = 2_000_000
_BACKUP_COUNT = 5
_HANDLER_MARK = "_chromecastplaylist_handler"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # C0, DEL, C1: terminal escapes and line breaks
_CONTROL_KEEP_LINES = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # as above, keeps \n and \t
_SECRET_QUERY = re.compile(r"(?i)\b(token|pin|key|secret|password)=[^&\s'\"]+")

_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_PROTOCOL = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]+:")  # two or more letters: "C:" is a drive
_WIN_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_PATH_PREFIXES = ("./", "../", "~/", ".\\", "..\\")
_NEGATIVE_NUMBER = re.compile(r"^-\d")
_SEPARATORS = re.compile(r"[\\/]+")
# Options whose value is a file path (the stream specifier after ":" is ignored).
_PATH_OPTIONS = frozenset(
    {
        "i",
        "attach",
        "dump_attachment",
        "progress",
        "passlogfile",
        "vstats_file",
        "sdp_file",
        "filter_script",
        "filter_complex_script",
        "hls_segment_filename",
        "segment_list",
        "hls_key_info_file",
    }
)
# Options whose value is a filter graph (searched for file-valued filter options).
_FILTER_OPTIONS = frozenset({"vf", "af", "filter", "filter_complex", "lavfi"})
# Options that take no value, so a following bare argument is a positional (an output file).
# Audited against ``ffmpeg -h full`` / ``ffprobe -h full`` (6.1) and the option tables in ffmpeg's
# source: the help text does not show whether an option has an argument, so only options known to
# be boolean/value-less are listed. A ``no`` prefix negates any of them (``-noautorotate``).
# ffprobe's ``-show_*`` flags are recognised by prefix (see ``_SHOW_WITH_VALUE``).
_FLAG_OPTIONS = frozenset(
    {
        # ffmpeg, global
        "y",
        "n",
        "stdin",
        "nostdin",
        "stats",
        "nostats",
        "hide_banner",
        "report",
        "xerror",
        "benchmark",
        "benchmark_all",
        "dump",
        "hex",
        "debug_ts",
        "psnr",
        "vstats",
        "qphist",
        "ignore_unknown",
        "copy_unknown",
        "recast_media",
        "auto_conversion_filters",
        # ffmpeg, per file or stream
        "an",
        "vn",
        "sn",
        "dn",
        "shortest",
        "copyts",
        "start_at_zero",
        "copyinkf",
        "re",
        "accurate_seek",
        "seek_timestamp",
        "autorotate",
        "autoscale",
        "display_hflip",
        "display_vflip",
        "force_fps",
        "fix_sub_duration",
        "find_stream_info",
        "bitexact",
        # ffprobe
        "count_frames",
        "count_packets",
        "pretty",
        "sexagesimal",
        "byte_binary_prefix",
        "private",
    }
)
# File extensions that mark a value as a file name even where the option is unknown (see
# ``_looks_like_media_path``).
_MEDIA_EXTENSIONS = frozenset(
    {
        "mp4", "m4v", "m4a", "mkv", "mka", "webm", "avi", "mov", "ts", "m2ts", "mts", "mpg",
        "mpeg", "m3u8", "mpd", "vtt", "srt", "ass", "ssa", "sub", "sup", "flac", "mp3", "aac",
        "ac3", "eac3", "ogg", "opus", "wav", "jpg", "jpeg", "png", "txt", "log", "json", "sdp",
        "tmp", "partial", "ffmeta", "mp2", "m2v", "wmv", "flv", "gif", "ttf", "otf",
    }
)  # fmt: skip
# ffmpeg quoting: ``'...'``; a literal quote is written ``'\''`` (close, escaped quote, reopen).
_QUOTED = r"'(?:[^']|'\\'')*'"
_UNTERMINATED = r"'(?:[^']|'\\'')*"  # a quote that is never closed (runs to the end)
_QUOTED_FULL = re.compile(_QUOTED)
_FILTER_FILE = re.compile(
    r"(?P<key>\b(?:(?:subtitles|ass|movie|amovie)=(?:filename=)?|filename=|fontsdir=|fontfile=|fontsfile=|textfile=))"
    # value: quoted runs, a double-level escaped colon (``\\:``), escaped chars, plain chars; then
    # an unterminated quote running to the end of the string (a broken graph still loses its
    # directories)
    rf"(?P<val>(?:{_QUOTED}|\\\\:|\\.|[^:,;\[\]\\'])*)"
    rf"(?P<tail>{_UNTERMINATED})?"
)
# ``name=...`` as an input: a lavfi source or ``movie=`` graph, not a file name.
_FILTER_SOURCE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Separators inside a filter-file value: ``/`` and runs of 2+ backslashes not escaping a colon.
# A run is only tried from its first backslash and never backtracked into (possessive), so the
# match is linear even for a run of 100k backslashes before a colon.
_FILTER_SEPARATORS = re.compile(r"/|(?<!\\)\\{2,}+(?![\\:])")
# ffprobe ``-show_*`` options that take a value (all others are flags).
_SHOW_WITH_VALUE = frozenset({"show_entries", "show_data_hash", "show_log", "show_optional_fields"})


class _SafeFormatter(logging.Formatter):
    """Formatter that keeps control characters out of the console and the log file.

    Log arguments carry names from files and devices. The message is flattened to one line (a
    newline in a name cannot forge a record); a traceback keeps its line breaks but loses every
    other control character, so an ESC or CSI from a name never reaches a terminal.
    """

    def formatMessage(self, record: logging.LogRecord) -> str:
        return _CONTROL.sub("?", super().formatMessage(record))

    def format(self, record: logging.LogRecord) -> str:
        return _CONTROL_KEEP_LINES.sub("?", super().format(record))


def default_log_dir() -> Path:
    return log_dir()


def setup_logging(
    *,
    level: int = logging.INFO,
    log_dir: Path | None = None,
    console: bool = True,
    file: bool = True,
) -> Path | None:
    """Configure the ``chromecastplaylist`` logger tree. Idempotent.

    Returns the log file path, or None if file logging is off or unavailable.
    Loggers are per module (``logging.getLogger(__name__)``) and inherit from
    the ``chromecastplaylist`` logger configured here; the root logger is untouched.
    """
    root = logging.getLogger(APP_NAME)
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)
    root.propagate = False
    formatter = _SafeFormatter(LOG_FORMAT)

    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        setattr(stream, _HANDLER_MARK, True)
        root.addHandler(stream)

    log_path: Path | None = None
    if file:
        directory = log_dir if log_dir is not None else default_log_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            candidate = directory / LOG_FILE_NAME
            rotating = logging.handlers.RotatingFileHandler(
                candidate, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8"
            )
        except OSError:
            root.warning("file logging unavailable (cannot open log directory)")
        else:
            rotating.setFormatter(formatter)
            setattr(rotating, _HANDLER_MARK, True)
            root.addHandler(rotating)
            log_path = candidate
    return log_path


def redact(text: str) -> str:
    """Mask values of secret-looking query parameters (token=, pin=, ...)."""
    return _SECRET_QUERY.sub(lambda m: f"{m.group(1)}=***", text)


def _is_option(arg: str) -> bool:
    return len(arg) > 1 and arg.startswith("-") and not _NEGATIVE_NUMBER.match(arg)


def _option_name(arg: str) -> str:
    """``-c:a`` -> ``c``; ``-i`` -> ``i`` (only meaningful when ``_is_option(arg)``)."""
    return arg.lstrip("-").split(":", 1)[0]


def _basename(path: str) -> str:
    """Last component of a POSIX or Windows style path; ``path`` itself if it has none."""
    windows_style = bool(_WIN_DRIVE.match(path)) or path.startswith("\\\\")
    if windows_style or os.sep == "\\":
        parts = [p for p in _SEPARATORS.split(path) if p]
    else:
        parts = [p for p in path.split("/") if p]
    return parts[-1] if parts else path


def _looks_like_path(arg: str) -> bool:
    return (
        arg.startswith("/")
        or bool(_WIN_DRIVE.match(arg))
        or arg.startswith("\\\\")
        or arg.startswith(_PATH_PREFIXES)
    )


def _looks_like_media_path(value: str) -> bool:
    """A relative path with a directory part and a known file extension (``out/x.mp4``).

    Used for values of options whose meaning is unknown: such a value is reduced because the
    privacy cost of showing a directory outweighs the cost of shortening a path-like value.
    ``key=value`` arguments, ratios (``16/9``) and anything without a known extension are not
    matched.
    """
    if "=" in value or ("/" not in value and "\\" not in value):
        return False
    _, dot, extension = _basename(value).rpartition(".")
    return bool(dot) and extension.lower() in _MEDIA_EXTENSIONS


def _reduce_value(value: str, *, positional: bool, loose: bool = False) -> str:
    """Reduce one argument that may be a path.

    ``positional`` is True where the argument is known to be a file operand (program name, value
    of ``-i`` and other path options, output file, anything after ``--``); otherwise only
    arguments that unambiguously look like a path (absolute, ``./``, ``../``, ``~/``) change.
    ``loose`` (the value of an option not known to take a path) also reduces a relative path that
    ends in a known media extension.
    """
    if value.startswith("file:"):
        return "file:" + _basename(value[len("file:") :])
    if _URL.match(value):
        return value
    if value.startswith(("concat:", "concatf:")):
        scheme, _, rest = value.partition(":")
        return scheme + ":" + "|".join(_reduce_value(p, positional=True) for p in rest.split("|"))
    if _PROTOCOL.match(value):
        return value
    if _looks_like_path(value) or positional or (loose and _looks_like_media_path(value)):
        return _basename(value)
    return value


def _reduce_filter(graph: str) -> str:
    """Reduce file-valued options of known filters (subtitles=, movie=, filename=, ...)."""

    def repl(match: re.Match[str]) -> str:
        val = match.group("val")
        tail = match.group("tail")
        if tail is not None:  # unterminated quote: reduce to the end of the string
            if val:
                opening, closing, inner = "", "", val + tail
            else:
                opening, closing, inner = "'", "", tail[1:]
        elif _QUOTED_FULL.fullmatch(val):
            opening, closing, inner = "'", "'", val[1:-1]
        else:
            opening, closing, inner = "", "", val
        pieces = [p for p in _FILTER_SEPARATORS.split(inner) if p]
        if len(pieces) < 2 and not inner.startswith("/"):
            return match.group(0)
        return match.group("key") + opening + (pieces[-1] if pieces else inner) + closing

    return _FILTER_FILE.sub(repl, graph)


def strip_directories(argv: Sequence[str]) -> list[str]:
    """Return ``argv`` with every file path reduced to its basename (display only).

    Path arguments are recognised by position and by shape, never by guessing at ``/`` or ``:``:

    - ``argv[0]`` (the program) and everything after ``--``;
    - the value of a path option: ``-i``, ``-progress``, ``-attach``, ``-passlogfile``,
      ``-hls_segment_filename``, ... (a stream specifier such as ``-dump_attachment:t`` is ignored);
    - every bare operand (an output file): an argument that is not the value of an option, i.e.
      one that follows the program, a known value-less flag such as ``-y``, or another value;
    - the value of an option that is not known to take a path, when it is a relative path with a
      directory part and a known media extension (``out/x.mp4``), see below;
    - any other non-option argument that is absolute (``/x``, ``C:\\x``, ``\\\\host\\x``) or starts
      with ``./``, ``../`` or ``~/``;
    - ``file:`` URLs (``file:`` kept, directories dropped) and each ``|`` part of ``concat:``;
    - file-valued options of known filters inside ``-vf/-af/-filter/-filter_complex/-lavfi``
      (``subtitles=``, ``ass=``, ``movie=``, ``filename=``, ``fontsdir=``, ...).

    Left untouched: options, ``http(s)://`` and other ``scheme://`` URLs (host and path stay; the
    query token is masked by ``redact``), ``pipe:1``/``fd:`` style protocols, ``-`` (stdout),
    filter graphs and expressions such as ``scale=iw/2:ih/2``, ratios such as ``16/9``, and
    ``key=value`` arguments such as ``-metadata title=/x/y``.

    An ``-i`` value after ``-f lavfi`` (or of the form ``name=...``, e.g. ``movie=/a/b.mkv``) is a
    filter graph and gets the filter reduction, not the path reduction. Quoted filter values
    understand ffmpeg's ``'\\''`` quote escape and ``\\\\:`` (double-level escaped colon).

    Unknown options and the privacy trade-off: ffmpeg has no machine-readable list of which options
    take a value, so ``_FLAG_OPTIONS`` (audited against ``ffmpeg -h full`` and the option tables)
    may lack a value-less flag. After such a flag the next bare argument looks like the flag's
    value, not an output. To fail closed, the value of any option that is not a known path or
    filter option is also reduced when it has a directory part and ends in a known media
    extension (``-newflag out/x.mp4`` -> ``x.mp4``). This never changes ``key=value`` arguments,
    ratios (``16/9``), numbers, URLs or protocols, only values that are file names anyway. The
    cost is that an extensionless relative output after an unknown value-less flag
    (``-newflag out/x``) keeps its directory. An unterminated quote in a filter value
    (``subtitles='/p/q/r.srt``) is reduced to the end of the string, which may also shorten
    text after the broken quote; that graph is invalid, so nothing correct is lost.

    Not handled (documented gaps): paths hidden inside other protocols (``unix:``, ``subfile:``);
    options that take two values (none known) would make the second value count as an operand;
    a relative ``-i`` path whose first component looks like ``name=...`` (``a=b/c.mkv``) is
    taken for a filter source and keeps its directory.
    Windows path handling is implemented with ``ntpath``-style splitting but has not been tested
    on Windows.
    """
    items = [str(a) for a in argv]
    out: list[str] = []
    after_double_dash = False
    input_format: str | None = None  # value of the most recent ``-f`` since the last ``-i``
    # What the previous argument was: "program", "option", "flag" (value-less option) or "value"
    # (an option's value or an operand). A non-option after "flag", "value" or "program" cannot
    # be the value of an option, so it is an operand (an output file).
    prev_kind = "program"
    prev_name = ""
    for idx, arg in enumerate(items):
        if idx == 0 or after_double_dash:
            out.append(_reduce_value(arg, positional=True))
            continue
        if arg == "--":
            after_double_dash = True
            out.append(arg)
            continue
        if _is_option(arg) and not (prev_kind == "option" and prev_name in _PATH_OPTIONS):
            opt = _option_name(arg)
            out.append(arg)
            is_flag = (
                opt in _FLAG_OPTIONS
                or (opt.startswith("no") and opt[2:] in _FLAG_OPTIONS)
                or (opt.startswith("show_") and opt not in _SHOW_WITH_VALUE)
            )
            prev_kind = "flag" if is_flag else "option"
            prev_name = opt
            continue
        # ``arg`` is a value or an operand (the value of a path option may start with ``-``).
        if prev_kind == "option":
            name = prev_name
            if name in _PATH_OPTIONS:
                if (name == "i" and input_format == "lavfi") or _is_filter_source(name, arg):
                    out.append(_reduce_filter(arg))
                else:
                    out.append(_reduce_value(arg, positional=True))
            elif name in _FILTER_OPTIONS:
                out.append(_reduce_filter(arg))
            else:
                if name == "f":
                    input_format = arg
                out.append(_reduce_value(arg, positional=False, loose=True))
            if name == "i":
                input_format = None
        else:
            out.append(_reduce_value(arg, positional=True))
        prev_kind = "value"
        prev_name = ""
    return out


def _is_filter_source(name: str, arg: str) -> bool:
    """True for an ``-i`` value like ``color=c=black`` or ``movie=/a/b.mkv`` (not a file name)."""
    return name == "i" and bool(_FILTER_SOURCE.match(arg)) and not _looks_like_path(arg)


def format_command(argv: Sequence[str]) -> str:
    """Render an argument list as a copy-pasteable shell line (display only, never executed)."""
    return redact(shlex.join(str(a) for a in argv))


def log_ffmpeg_command(
    logger: logging.Logger, argv: Sequence[str], *, level: int = logging.INFO
) -> None:
    """Log an ffmpeg/ffprobe command line as two records; secrets are masked in both.

    - ``level`` (default INFO): the command with every path reduced to its basename
      (see ``strip_directories``), so the normal log file does not reveal directory names.
    - DEBUG: the exact command with full paths, for diagnosing a problem.

    Both records are always emitted; the level of the logger and of each handler decides what is
    stored. Records that nobody will see are not formatted.
    """
    if logger.isEnabledFor(level):
        logger.log(level, "ffmpeg command: %s", format_command(strip_directories(argv)))
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("ffmpeg command (full paths): %s", format_command(argv))
