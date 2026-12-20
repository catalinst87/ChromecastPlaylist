"""Windows compatibility (M9.1): paths and URIs (M9.1.1), job objects for ffmpeg (M9.1.2).

Windows cannot be tested here, so the Windows code paths take a ``windows`` flag or a fake
:class:`~chromecastplaylist.core.winjob.JobApi` and run on Linux. The Linux paths must not change.
"""

import asyncio
import ctypes
import os
import re
import subprocess
import sys
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from hypothesis import given
from hypothesis import strategies as st

from chromecastplaylist.core import (
    browse,
    ffmpeg,
    paths,
    power,
    probe,
    subtitles,
    transcode,
    winjob,
)
from chromecastplaylist.core.encoders import subtitles_filter
from chromecastplaylist.core.errors import BrowsePathInvalidError
from chromecastplaylist.core.logging import _basename
from chromecastplaylist.core.models import SubtitleStream
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.playlist_files import file_uri, file_uri_path, parse_m3u
from chromecastplaylist.core.server import MediaServer

LONG_DIR = "C:\\" + "\\".join(["dossier"] * 40)  # 320 characters
assert len(LONG_DIR) >= paths.LONG_PATH_CHARS

# ---- M9.1.1 long paths -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("C:\\Movies\\a.mkv", "C:\\Movies\\a.mkv"),  # short: unchanged
        (LONG_DIR + "\\a.mkv", "\\\\?\\" + LONG_DIR + "\\a.mkv"),
        (LONG_DIR.replace("\\", "/") + "/a.mkv", "\\\\?\\" + LONG_DIR + "\\a.mkv"),  # normalised
        (LONG_DIR + "\\x\\..\\a.mkv", "\\\\?\\" + LONG_DIR + "\\a.mkv"),  # `..` resolved first
        (
            "\\\\srv\\share\\" + LONG_DIR[3:] + "\\a.mkv",
            "\\\\?\\UNC\\srv\\share\\" + LONG_DIR[3:] + "\\a.mkv",
        ),  # UNC
        ("\\\\?\\" + LONG_DIR + "\\a.mkv", "\\\\?\\" + LONG_DIR + "\\a.mkv"),  # already prefixed
        (LONG_DIR[3:] + "\\a.mkv", LONG_DIR[3:] + "\\a.mkv"),  # relative: left alone
        ("\\" + LONG_DIR[3:] + "\\a.mkv", "\\" + LONG_DIR[3:] + "\\a.mkv"),  # drive-relative
        ("C:" + LONG_DIR[3:] + "\\a.mkv", "C:" + LONG_DIR[3:] + "\\a.mkv"),  # drive, no root
        (LONG_DIR + "\\é 日本 🎬.mkv", "\\\\?\\" + LONG_DIR + "\\é 日本 🎬.mkv"),
    ],
)
def test_long_path_windows(text: str, expected: str) -> None:
    assert paths.long_path(text, windows=True) == expected


@pytest.mark.parametrize("text", ["/" + "a" * 500, LONG_DIR, "C:\\x", "relative/" + "b" * 300])
def test_long_path_is_identity_off_windows(text: str) -> None:
    assert paths.long_path(text, windows=False) == text


def test_long_path_threshold() -> None:
    short = "C:\\" + "a" * (paths.LONG_PATH_CHARS - 4)
    assert len(short) == paths.LONG_PATH_CHARS - 1
    assert paths.long_path(short, windows=True) == short
    assert paths.long_path(short + "b", windows=True) == "\\\\?\\" + short + "b"


def test_tool_arg_on_linux_is_the_absolute_path(tmp_path: Path, monkeypatch: Any) -> None:
    long = tmp_path / ("d" * 200) / ("é" * 100 + ".mkv")
    assert paths.tool_arg(long) == str(long)
    monkeypatch.chdir(tmp_path)
    assert paths.tool_arg(Path("a.mkv")) == str(tmp_path / "a.mkv")


def test_command_builders_use_the_absolute_path(tmp_path: Path) -> None:
    source = tmp_path / ("é" * 150) / "film 日本.mkv"
    assert probe.ffprobe_command("ffprobe", source)[-1] == str(source)
    argv = subtitles.extract_command("ffmpeg", source, SubtitleStream(2, "subrip", is_text=True))
    assert argv[argv.index("-i") + 1] == str(source)


def test_burn_in_filter_escapes_drive_and_extended_prefix() -> None:
    assert subtitles_filter("C:\\Movies\\a b.mkv", 1) == (
        "subtitles=filename=C\\\\:\\\\\\\\Movies\\\\\\\\a b.mkv:si=1"
    )
    prefixed = paths.long_path(LONG_DIR + "\\a.mkv", windows=True)
    assert "\\\\?" in subtitles_filter(prefixed, 0).replace("\\\\\\\\", "\\\\")


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("\\\\?\\C:\\Movies\\Film é.mkv", "Film é.mkv"),
        ("\\\\?\\UNC\\srv\\share\\x.mkv", "x.mkv"),
        ("C:\\Movies\\日本.mkv", "日本.mkv"),
    ],
)
def test_info_log_reduces_windows_paths_to_the_name(path: str, name: str) -> None:
    assert _basename(path) == name


# ---- M9.1.1 file:// URIs -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("file:///C:/Movies/a.mkv", "C:\\Movies\\a.mkv"),
        ("file:///c:/Movies/a%20b.mkv", "c:\\Movies\\a b.mkv"),
        ("file://localhost/C:/x.mkv", "C:\\x.mkv"),
        ("file:///C:/%C3%A9%20%E6%97%A5.mkv", "C:\\é 日.mkv"),
        ("file:///C:/100%25.mkv", "C:\\100%.mkv"),
        ("file://server/share/dir/x.mkv", "\\\\server\\share\\dir\\x.mkv"),
        ("file:///C:/bad%FF.mkv", None),  # not UTF-8
        ("file:///C:/nul%00.mkv", None),
    ],
)
def test_file_uri_path_windows(uri: str, expected: str | None) -> None:
    assert file_uri_path(uri, windows=True) == expected


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("file:///home/a%20b.mkv", "/home/a b.mkv"),
        ("file://localhost/x.mkv", "/x.mkv"),
        ("file://server/share/x.mkv", None),  # no UNC off Windows
        ("file:///C:/x.mkv", "/C:/x.mkv"),  # a POSIX name, as before
        ("file:///a%FF.mkv", os.fsdecode(b"/a\xff.mkv")),  # any bytes
        ("file:///a%00.mkv", None),
    ],
)
def test_file_uri_path_posix_unchanged(uri: str, expected: str | None) -> None:
    assert file_uri_path(uri, windows=False) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("C:\\Movies\\a b.mkv", "file:///C:/Movies/a%20b.mkv"),
        ("C:\\é\n.mkv", "file:///C:/%C3%A9%0A.mkv"),
        ("C:\\#100%.mkv", "file:///C:/%23100%25.mkv"),
        ("\\\\server\\share\\x y.mkv", "file://server/share/x%20y.mkv"),
    ],
)
def test_file_uri_windows(path: str, expected: str) -> None:
    assert file_uri(path, windows=True) == expected
    assert file_uri_path(expected, windows=True) == path


def test_file_uri_posix_unchanged() -> None:
    assert file_uri("/a b/\udcff.mkv", windows=False) == "file:///a%20b/%FF.mkv"


_NAME = st.text(
    st.characters(blacklist_characters='\\/:*?"<>|\0', blacklist_categories=("Cs",)),
    min_size=1,
    max_size=20,
)


@given(drive=st.sampled_from("CDz"), parts=st.lists(_NAME, min_size=1, max_size=4))
def test_file_uri_round_trip_windows(drive: str, parts: list[str]) -> None:
    path = f"{drive}:\\" + "\\".join(parts)
    uri = file_uri(path, windows=True)
    assert uri.startswith(f"file:///{drive}:/")
    assert file_uri_path(uri, windows=True) == path


@given(
    host=st.from_regex(r"[a-z][a-z0-9-]{0,10}", fullmatch=True),
    parts=st.lists(_NAME, min_size=1, max_size=3),
)
def test_file_uri_round_trip_unc(host: str, parts: list[str]) -> None:
    path = f"\\\\{host}\\" + "\\".join(parts)
    assert file_uri_path(file_uri(path, windows=True), windows=True) == path


def test_m3u_import_reads_file_uri_on_linux_as_before(tmp_path: Path) -> None:
    items = parse_m3u("#EXTM3U\nfile:///films/%C3%A9.mkv\nfile://server/share/x.mkv\n", tmp_path)
    assert [str(i.path) for i in items] == ["/films/é.mkv"]


# ---- M9.1.1 browse on Windows ------------------------------------------------------------------


@pytest.fixture
def windows_browse(monkeypatch: Any) -> None:
    monkeypatch.setattr(browse, "_WINDOWS", True)
    monkeypatch.setattr(browse, "_SEPARATORS", browse.re.compile(r"[/\\]"))


@pytest.mark.parametrize(
    "rel",
    ["C:x", "C:\\x", "\\x", "sub/C:evil", "sub\\D:\\x", "film.mkv:stream", "a/b:$DATA", "..\\x"],
)
def test_browse_windows_refuses_drives_streams_and_climbs(
    windows_browse: None, tmp_path: Path, rel: str
) -> None:
    with pytest.raises(BrowsePathInvalidError):
        browse.resolve([str(tmp_path)], 0, rel)


def test_browse_windows_still_lists_unicode_names(windows_browse: None, tmp_path: Path) -> None:
    (tmp_path / "日本").mkdir()
    (tmp_path / "日本" / "é film.mkv").write_bytes(b"x")
    page = browse.list_dir([str(tmp_path)], 0, "日本")
    assert [e.path for e in page.entries] == ["日本/é film.mkv"]
    assert (
        browse.resolve([str(tmp_path)], 0, "日本\\é film.mkv") == tmp_path / "日本" / "é film.mkv"
    )


def test_browse_linux_allows_colon_names(tmp_path: Path) -> None:
    (tmp_path / "a:b.mkv").write_bytes(b"x")
    assert browse.resolve([str(tmp_path)], 0, "a:b.mkv") == tmp_path / "a:b.mkv"


# ---- M9.1.1 media URLs carry only the token -----------------------------------------------------


@pytest.fixture
async def server() -> AsyncIterator[MediaServer]:
    srv = MediaServer("127.0.0.1", PortRange(20100, 20199), allow_loopback=True)
    await srv.start()
    yield srv
    await srv.stop()


async def test_media_url_holds_no_part_of_a_unicode_path(
    server: MediaServer, tmp_path: Path
) -> None:
    folder = tmp_path / "C: 日本 %20 #?&"
    folder.mkdir()
    media = folder / "é film [1] %41.mkv"
    media.write_bytes(b"0123456789")
    url = server.add(media, "video/x-matroska")
    token = url.rsplit("/", 1)[-1]
    assert urllib.parse.quote(token, safe="-_") == token  # URL-safe as is, no quoting needed
    for piece in ("日本", "film", "%20", "%41", "#", "C:", "é", "mkv"):
        assert piece not in url
    async with aiohttp.ClientSession() as http, http.get(url) as response:
        assert response.status == 200
        assert await response.read() == b"0123456789"


# ---- M9.1.2 job objects ------------------------------------------------------------------------


class FakeJobApi:
    def __init__(self) -> None:
        self.next = 100
        self.open: set[int] = set()
        self.members: dict[int, int] = {}  # pid -> job
        self.terminated: list[int] = []
        self.fail: set[str] = set()

    def create_job(self) -> int:
        if "create" in self.fail:
            raise OSError("create")
        self.next += 1
        self.open.add(self.next)
        return self.next

    def assign(self, job: int, pid: int) -> None:
        if "assign" in self.fail:
            raise OSError("assign")
        self.members[pid] = job

    def terminate(self, job: int) -> None:
        if "terminate" in self.fail:
            raise OSError("terminate")
        self.terminated.append(job)

    def close(self, handle: int) -> None:
        if "close" in self.fail:
            raise OSError("close")
        self.open.remove(handle)


@pytest.fixture
def api(monkeypatch: Any) -> FakeJobApi:
    fake = FakeJobApi()
    monkeypatch.setattr(winjob, "_api", fake)
    monkeypatch.setattr(winjob, "_jobs", {})
    return fake


def test_no_api_off_windows() -> None:
    assert winjob._api is None  # Linux: nothing loaded
    winjob.adopt(os.getpid())
    assert winjob.kill(os.getpid()) is False
    with pytest.raises(OSError, match="Windows only"):
        winjob.Win32JobApi()


def test_adopt_then_kill_terminates_and_closes(api: FakeJobApi) -> None:
    winjob.adopt(42)
    job = api.members[42]
    assert job in api.open
    assert winjob.kill(42) is True
    assert api.terminated == [job]
    assert api.open == set()
    assert winjob.kill(42) is False  # twice: nothing left to do


def test_kill_of_unknown_pid_is_false(api: FakeJobApi) -> None:
    assert winjob.kill(7) is False
    assert api.terminated == []


@pytest.mark.parametrize("fail", ["create", "assign"])
def test_adopt_failure_leaves_nothing_open(api: FakeJobApi, fail: str) -> None:
    api.fail.add(fail)
    winjob.adopt(42)
    assert api.open == set()
    assert winjob.kill(42) is False  # caller falls back to killing the process alone


def test_terminate_failure_still_closes(api: FakeJobApi) -> None:
    winjob.adopt(42)
    api.fail.add("terminate")
    assert winjob.kill(42) is True
    assert api.open == set()


def test_close_failure_is_swallowed(api: FakeJobApi) -> None:
    winjob.adopt(42)
    api.fail.add("close")
    assert winjob.kill(42) is True


def test_reused_pid_releases_the_old_job(api: FakeJobApi) -> None:
    winjob.adopt(42)
    first = api.members[42]
    winjob.adopt(42)
    assert first not in api.open
    assert len(api.open) == 1


@pytest.mark.skipif(ctypes.sizeof(ctypes.c_void_p) != 8, reason="64-bit layout")
def test_extended_limit_struct_matches_win64_layout() -> None:
    assert ctypes.sizeof(winjob.ExtendedLimit) == 144
    assert winjob.ExtendedLimit.BasicLimitInformation.offset == 0
    assert winjob._BasicLimit.LimitFlags.offset == 16
    assert winjob.ExtendedLimit.IoInfo.offset == 64


class FakeProc:
    def __init__(self, pid: int, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.killed = 0

    def kill(self) -> None:
        self.killed += 1


def _kill_fns() -> list[Any]:
    return [
        transcode._signal_group,
        ffmpeg._kill_group,
        lambda p: probe._kill_group(p, leftovers=True),
        subtitles._kill_group,
    ]


@pytest.mark.parametrize("index", range(4))
def test_windows_kill_sites_use_the_job(api: FakeJobApi, monkeypatch: Any, index: int) -> None:
    kill = _kill_fns()[index]
    winjob.adopt(42)
    job = api.members[42]
    proc = FakeProc(42)
    with monkeypatch.context() as m:
        m.setattr(os, "name", "nt")
        kill(proc)
    assert api.terminated == [job]
    assert proc.killed == 0  # the job did it


@pytest.mark.parametrize("index", range(4))
def test_windows_kill_sites_fall_back_to_the_process(
    api: FakeJobApi, monkeypatch: Any, index: int
) -> None:
    kill = _kill_fns()[index]
    proc = FakeProc(42)  # never adopted (adopt failed)
    with monkeypatch.context() as m:
        m.setattr(os, "name", "nt")
        kill(proc)
    assert proc.killed == 1


def test_windows_probe_releases_the_job_after_exit(api: FakeJobApi, monkeypatch: Any) -> None:
    winjob.adopt(42)
    proc = FakeProc(42, returncode=0)
    with monkeypatch.context() as m:
        m.setattr(os, "name", "nt")
        probe._kill_group(proc)  # type: ignore[arg-type]  # exited, no leftovers: nothing
        assert api.open
        probe._kill_group(proc, leftovers=True)  # type: ignore[arg-type]
    assert api.open == set()
    assert proc.killed == 0  # exited: never killed directly


# ---- tester additions (M9.1) -------------------------------------------------------------------


def test_winjob_threads_adopt_and_kill_leak_no_handle(api: FakeJobApi) -> None:
    import threading

    def work(pid: int) -> None:
        winjob.adopt(pid)
        winjob.kill(pid)

    threads = [threading.Thread(target=work, args=(1000 + i,)) for i in range(64)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert api.open == set()
    assert winjob._jobs == {}


def test_winjob_kill_twice_second_is_false(api: FakeJobApi) -> None:
    winjob.adopt(7)
    assert winjob.kill(7) is True
    assert winjob.kill(7) is False
    assert api.open == set()


class _Dead:
    pid = 2**22 + 12345
    returncode = 0


def test_probe_kill_group_posix_exited_without_leftovers_is_a_no_op(monkeypatch: Any) -> None:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    probe._kill_group(_Dead())  # type: ignore[arg-type]
    assert calls == []
    probe._kill_group(_Dead(), leftovers=True)  # type: ignore[arg-type]
    assert len(calls) == 1  # leftovers still signal the group on POSIX, as before


# ---- no console window on Windows (BF9.1) -------------------------------------------------------

SRC = Path(__file__).resolve().parents[1] / "src" / "chromecastplaylist"
_SPAWN_CALL = re.compile(
    r"\b(?:create_subprocess_exec|create_subprocess_shell|Popen|subprocess\.run|check_output"
    r"|check_call|subprocess\.call|QProcess|os\.system|os\.popen|os\.spawn\w*|startfile"
    r"|subprocess_exec|subprocess_shell|posix_spawnp?|getoutput|getstatusoutput)\("
)


def _spawn_sites() -> list[Any]:
    """Every spawn site, each started with a fake that records its kwargs and fails to start."""
    return [
        lambda: ffmpeg.run_check(["ffmpeg", "-version"], 1.0),
        lambda: asyncio.run(probe._run_ffprobe(["ffprobe", "x"], Path("x"), 1.0)),
        lambda: asyncio.run(subtitles._run_extract(["ffmpeg", "x"], Path("x"), 1.0)),
        lambda: asyncio.run(transcode.TranscodeJob(["ffmpeg", "x"], Path("out.mp4")).start()),
        lambda: asyncio.run(power._run_power_command(("shutdown.exe", "/s"), timeout_s=1.0)),
    ]


@pytest.mark.parametrize("platform", ["win32", "linux"])
@pytest.mark.parametrize("index", range(5))
def test_every_spawn_site_hides_the_console_on_windows_only(
    monkeypatch: Any, platform: str, index: int
) -> None:
    seen: list[dict[str, Any]] = []

    def record(*_args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        raise FileNotFoundError

    async def record_async(*args: Any, **kwargs: Any) -> Any:
        return record(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", record)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_async)
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", platform)
        with pytest.raises(Exception):  # noqa: B017 - each site maps the failure its own way
            _spawn_sites()[index]()
    assert len(seen) == 1
    kwargs = seen[0]
    assert kwargs["creationflags"] == (winjob.CREATE_NO_WINDOW if platform == "win32" else 0)
    assert "shell" not in kwargs
    if index < 4:  # ffmpeg/ffprobe keep their own session on POSIX (power-off never had one)
        assert kwargs["start_new_session"] is (os.name == "posix")


def test_creationflags_value() -> None:
    assert winjob.CREATE_NO_WINDOW == 0x08000000
    if sys.platform == "win32":
        assert winjob.CREATE_NO_WINDOW == subprocess.CREATE_NO_WINDOW
    else:
        assert winjob.creationflags() == 0  # Popen rejects any other value off Windows


def test_no_spawn_site_outside_the_tested_ones() -> None:
    """A new spawn site must pass ``creationflags=winjob.creationflags()`` and join the list."""
    found: dict[str, int] = {}
    flagged: dict[str, int] = {}
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        calls = len(_SPAWN_CALL.findall(text))
        if calls:
            found[path.name] = calls
            flagged[path.name] = text.count("creationflags=winjob.creationflags()")
    expected = {"ffmpeg.py": 1, "probe.py": 1, "subtitles.py": 1, "transcode.py": 1, "power.py": 1}
    assert found == expected
    assert flagged == expected


@pytest.mark.parametrize("index", range(5))
def test_every_spawn_site_on_full_windows_has_no_console_and_no_posix_session(
    monkeypatch: Any, index: int
) -> None:
    """Both ``os.name`` and ``sys.platform`` as on Windows: no POSIX session hooks, flag set."""
    seen: list[dict[str, Any]] = []

    def record(*_args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        raise FileNotFoundError

    async def record_async(*args: Any, **kwargs: Any) -> Any:
        return record(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", record)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_async)
    site = _spawn_sites()[index]
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "win32")
        m.setattr(os, "name", "nt")
        with pytest.raises(Exception):  # noqa: B017 - each site maps the failure its own way
            site()
    assert len(seen) == 1
    kwargs = seen[0]
    assert kwargs["creationflags"] == winjob.CREATE_NO_WINDOW
    assert kwargs.get("start_new_session", False) is False
    assert kwargs.get("preexec_fn") is None


def test_creationflags_reads_the_platform_at_call_time(monkeypatch: Any) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert winjob.creationflags() == winjob.CREATE_NO_WINDOW
    monkeypatch.setattr(sys, "platform", "linux")
    assert winjob.creationflags() == 0


@pytest.mark.parametrize(
    "line",
    [
        "subprocess.run(['x'])",
        "subprocess.Popen(['x'])",
        "subprocess.check_output(['x'])",
        "await asyncio.create_subprocess_exec('x')",
        "await asyncio.create_subprocess_shell('x')",
        "await loop.subprocess_exec(f, 'x')",
        "await loop.subprocess_shell(f, 'x')",
        "os.posix_spawn('x', ['x'], {})",
        "os.posix_spawnp('x', ['x'], {})",
        "os.spawnv(os.P_NOWAIT, 'x', ['x'])",
        "os.system('x')",
        "subprocess.getoutput('x')",
        "QProcess(self)",
    ],
)
def test_spawn_scan_pattern_catches_each_spawn_form(line: str) -> None:
    assert len(_SPAWN_CALL.findall(line)) == 1
