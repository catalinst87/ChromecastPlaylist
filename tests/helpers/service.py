"""Core service test harnesses (``core/service.py``).

``Core`` drives a ``CoreService`` with fake discovery and a fake device; ``PCore`` adds the
SQLite store. Also: reconnect and relaunch fakes, subtitle timing checks, error privacy
helpers, queue and resume persistence, auto-advance probes and the device profile rig.
"""

import asyncio
import concurrent.futures
import functools
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import device_manager, profile_probe, seek, tempspace
from chromecastplaylist.core import paths as core_paths
from chromecastplaylist.core import playlists as pl
from chromecastplaylist.core import service as service_module
from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    CastState,
    DeviceInfo,
    DiscoveryKind,
    LoadRequest,
)
from chromecastplaylist.core.commands import LoadFiles, SelectDevice, SelectSubtitle
from chromecastplaylist.core.device_profile import CLIPS
from chromecastplaylist.core.events import (
    ErrorOccurred,
    Event,
    PlanInfo,
    PlayerState,
    PlaylistInfo,
    QueueEntry,
    Snapshot,
)
from chromecastplaylist.core.ffmpeg import FfmpegTools
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.power import FakePowerAdapter
from chromecastplaylist.core.resume import ResumeRule
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.service import CoreDeps, CoreService, ReconnectPolicy
from chromecastplaylist.core.store import Store
from chromecastplaylist.core.subtitle_style import SubtitleStyle
from chromecastplaylist.core.subtitles import SubtitleCache
from fake_cast import FakeCastAdapter, FakeDiscovery

# --- Core harness: fake device, media files, ffmpeg children ---


MEDIA = Path(__file__).parent.parent / "media"


RANGE = PortRange(20700, 20799)


HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc for ffmpeg children")


def device(name: str = "Living Room") -> DeviceInfo:
    return DeviceInfo(str(uuid.uuid4()), name, "127.0.0.1", 8009, "Chromecast", "cast")


def media(name: str) -> Path:
    path = MEDIA / name
    if not path.is_file():
        pytest.skip(f"{name} not generated (scripts/make_fixtures.py)")
    return path


def wait(predicate: Callable[[], bool], seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.01)


def ffmpeg_children() -> list[int]:
    """Pids of ffmpeg/ffprobe processes whose parent is this test process."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        comm = stat[stat.index("(") + 1 : stat.rindex(")")]
        ppid = int(stat[stat.rindex(")") + 2 :].split()[1])
        if ppid == os.getpid() and comm.startswith(("ffmpeg", "ffprobe")):
            found.append(int(entry.name))
    return found


def fetch(url: str) -> tuple[dict[str, str], bytes]:
    with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 - our own http URL
        return dict(response.headers), response.read()


class Core:
    def __init__(self, tmp_path: Path, **options: Any) -> None:
        self.adapter = FakeCastAdapter()
        self.discovery = FakeDiscovery()
        power = options.pop("power", None)
        self.power = power if power is not None else FakePowerAdapter()
        self.servers: list[MediaServer] = []
        self.events: list[Event] = []

        def server(_device: Any) -> MediaServer:
            srv = MediaServer("127.0.0.1", RANGE, allow_loopback=True)
            self.servers.append(srv)
            return srv

        deps = CoreDeps(
            discovery=lambda: self.discovery,
            adapter=lambda: self.adapter,
            server=server,
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
            power=lambda: self.power,
        )
        self.service = CoreService(deps, position_interval=0.0, **options)

    @property
    def snap(self) -> Snapshot:
        return self.service.snapshot()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        loop = self.service._loop
        assert loop is not None
        return loop

    def on_loop(self, fn: Callable[[], object]) -> object:
        """Run ``fn`` on the core thread (the fake adapter's scripts must run there)."""
        done: concurrent.futures.Future[object] = concurrent.futures.Future()

        def run() -> None:
            try:
                done.set_result(fn())
            except BaseException as exc:
                done.set_exception(exc)

        self.loop.call_soon_threadsafe(run)
        return done.result(10)

    def send(self, *commands: Any) -> None:
        for command in commands:
            assert self.service.dispatch(command)

    def connect(self, info: DeviceInfo | None = None) -> DeviceInfo:
        info = info or device()
        self.discovery.announce(DiscoveryKind.ADDED, info)
        wait(lambda: any(d.uuid == info.uuid for d in self.snap.devices.available))
        self.send(SelectDevice(info.uuid))
        wait(lambda: self.snap.devices.selected == info.uuid)
        wait(lambda: self.snap.state is PlayerState.IDLE)
        return info

    def play(self, *paths: Path) -> None:
        loads = len(self.adapter.loads)
        self.send(LoadFiles(tuple(paths)))
        wait(lambda: len(self.adapter.loads) > loads and self.snap.state is PlayerState.PLAYING)

    def errors(self) -> list[str]:
        return [e.code for e in self.events if isinstance(e, ErrorOccurred)]

    def calls(self, name: str) -> list[tuple[object, ...]]:
        return [c for c in self.adapter.calls if c[0] == name]

    def job_pid(self) -> int | None:
        output = self.service._output
        stream = None if output is None else output.stream
        return None if stream is None or stream.output is None else stream.output.job.pid


# --- ffmpeg jobs started by the core ---


def ffmpeg_jobs() -> list[int]:
    """Pids of ffmpeg (not ffprobe) children of this test process."""
    pids = []
    for pid in ffmpeg_children():
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            continue
        if comm.startswith("ffmpeg"):
            pids.append(pid)
    return pids


# --- Error privacy: hidden paths and the job command ---


HIDDEN = "t0p-s3cret dir; 'quoted' $HOME"


def _hidden_copy(tmp_path: Path, name: str, as_name: str | None = None) -> Path:
    folder = tmp_path / HIDDEN
    folder.mkdir(exist_ok=True)
    target = folder / (as_name or name)
    shutil.copy(media(name), target)
    return target


def _job_command(core: Core) -> list[str]:
    job = core.service._output.stream.output.job  # type: ignore[union-attr]
    return list(job.command)


# --- Error privacy: raw-text markers, plan and stop counts ---


RAW_MARKERS = (
    "traceback",
    "exception",
    "errno",
    "error:",
    "0x",
    "@",
    "{",
    "}",
    "%s",
    "\n",
    "/home",
    "c:\\",
)


def _plan(snap: Snapshot) -> PlanInfo:
    assert snap.plan is not None
    return snap.plan


def _stops(core: Core) -> int:
    return len(core.calls("stop"))


# --- Reconnect: timed adapter, start and status helpers ---


FAST = ReconnectPolicy(first=0.05, maximum=0.2, keep_load=0.3)


SLOW = ReconnectPolicy(first=30.0, maximum=30.0)  # only pychromecast's own reconnect can win


class TimedAdapter(FakeCastAdapter):
    """Records when ``connect`` was called."""

    def __init__(self) -> None:
        super().__init__()
        self.connect_times: list[float] = []

    async def connect(self, device: DeviceInfo, *, wait_s: float | None = None) -> None:
        self.connect_times.append(time.monotonic())
        await super().connect(device, wait_s=wait_s)


def _start(tmp_path: Path, **options: Any) -> Core:
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path, **options)
    harness.adapter = TimedAdapter()
    harness.service._adapter = harness.adapter  # before start(): the loop wires the listener
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    return harness


def _status(core: Core, position: float, state: CastState = CastState.PLAYING) -> None:
    def emit() -> None:
        core.adapter.position, core.adapter.state = position, state
        core.adapter.emit(core.adapter._media())

    core.on_loop(emit)


# --- Reconnect: start with a custom adapter ---


def _start_with(tmp_path: Path, adapter: TimedAdapter, **options: Any) -> Core:
    """Like ``_start`` but with a custom adapter wired before the loop starts."""
    tempspace.configure(tmp_path / "temp")
    harness = Core(tmp_path, **options)
    harness.adapter = adapter
    harness.service._adapter = adapter
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    return harness


# --- Subtitle timing: cues in the served WebVTT against the output ---


CUES = (1, 3, 5, 6, 7, 9)  # source times (s) of one-second cues


COPY_TOLERANCE = 0.25


EXACT_TOLERANCE = 0.1


def with_srt(tmp_path: Path, fixture: str) -> Path:
    folder = tmp_path / "lib"
    folder.mkdir()
    video = folder / f"clip{Path(fixture).suffix}"
    shutil.copy(media(fixture), video)
    srt = "".join(
        f"{n}\n00:00:{t:02d},000 --> 00:00:{t:02d},900\ncue {t}\n\n" for n, t in enumerate(CUES, 1)
    )
    (video.with_suffix(".srt")).write_text(srt, encoding="utf-8")
    return video


def cue_starts(vtt: bytes) -> dict[str, float]:
    """Cue text -> start (s) in the served WebVTT."""
    found = re.findall(r"(\d+):(\d+):(\d+)\.(\d+) --> [^\n]+\n(cue \d+)", vtt.decode())
    return {t: int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000 for h, m, s, ms, t in found}


def output_path(core: Core) -> Path:
    output = core.service._output
    stream = None if output is None else output.stream
    assert stream is not None and stream.output is not None and stream.output.job.output
    return stream.output.job.output


def output_start(path: Path, target: float) -> float:
    """Media time at receiver time 0: target + earliest packet pts of the whole output."""
    deadline = time.monotonic() + 20
    while True:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "packet=pts_time", "-of", "csv=p=0", path],
            capture_output=True,
            text=True,
            check=False,
        )
        times = [float(x.strip(",")) for x in result.stdout.split() if x.strip(",") != "N/A"]
        if times or time.monotonic() > deadline:
            break
        time.sleep(0.1)
    assert times, "no packets in the output"
    return target + min(min(times), 0.0)


def play_with_subtitles(core: Core, video: Path) -> None:
    core.connect()
    core.play(video)
    core.send(SelectSubtitle("x:0"))
    wait(lambda: core.adapter.active_tracks == (100,))


def check_cues(cues: dict[str, float], start: float, delay: float, tolerance: float) -> None:
    for t in CUES:
        shown = t + delay  # where the user wants the cue, in media time
        if shown + 0.9 <= start:
            assert f"cue {t}" not in cues  # wholly before the output: dropped
            continue
        if shown < start:
            continue  # cut at 0 by the shift
        assert cues[f"cue {t}"] + start == pytest.approx(shown, abs=tolerance), (t, cues, start)


class Gate:
    """Holds the output measurement (``first_packet_times``) until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.open = threading.Event()
        self.calls = 0
        real = seek.first_packet_times

        async def gated(path: Path) -> dict[int, float]:
            self.calls += 1
            while not self.open.is_set():  # noqa: ASYNC110 - set from the test thread
                await asyncio.sleep(0.01)  # cancellable, unlike a thread wait
            return await real(path)

        monkeypatch.setattr(seek, "first_packet_times", gated)


# --- Receiver relaunch after a takeover ---


class Relaunch(TimedAdapter):
    """``load`` after a takeover emits ``before`` receiver apps while our app starts, then the
    LOAD, then ``after`` receiver apps (what the Gen1 might send; the device run decides)."""

    def __init__(self) -> None:
        super().__init__()
        self.before: list[str | None] = []
        self.after: list[str | None] = []

    def _apps(self, apps: list[str | None]) -> None:
        for app in apps:
            self.app_id = app
            self.emit(self._receiver())

    async def load(self, request: LoadRequest) -> None:
        if self.app_id != DMR_APP_ID:
            self._apps(self.before)
        await super().load(request)
        self._apps(self.after)
        self.after = []


def _taken_over(core: Core) -> Relaunch:
    adapter = core.adapter
    assert isinstance(adapter, Relaunch)
    core.connect()
    core.play(media("ext_sub.mp4"))
    _status(core, 5.0)
    core.on_loop(adapter.simulate_takeover)  # null, then the foreign app (the Gen1 order)
    wait(lambda: "cast_taken_over" in core.errors())
    wait(lambda: core.service._output is None)
    return adapter


class Gen1Relaunch(Relaunch):
    """A LOAD that relaunches our app, in the exact order of both M4.8 device takeover runs:
    app null, app ours, (LOAD sent), media UNKNOWN without a session twice, a plain IDLE of
    session 1 with our URL, app ours again, BUFFERING and PLAYING of session 1. The Gen1 numbers
    media sessions from 1 on each launch, so session 1 is the id the first load already used."""

    async def load(self, request: LoadRequest) -> None:
        if self.app_id == DMR_APP_ID:
            await super().load(request)
            return
        self._require()
        self.calls.append(("load", request.url))
        self.loads.append(request)
        self.taken_over = False
        self._apps([None, DMR_APP_ID])
        self.position, self.active_tracks = request.start_position, request.active_track_ids
        self.session_id, self.state = None, CastState.UNKNOWN
        self.emit(self._media())
        self.emit(self._media())
        self.session_id, self.state = 1, CastState.IDLE
        self.emit(self._media())
        self.emit(self._receiver())
        for state in (CastState.BUFFERING, CastState.PLAYING):
            self.state = state
            self.emit(self._media())


# --- Store-backed core (PCore) ---


needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg and ffprobe")


class PCore(Core):
    """``Core`` with a store at ``db`` (None: memory only)."""

    def __init__(self, tmp_path: Path, db: Path | None, **options: Any) -> None:
        power = options.pop("power", None)
        super().__init__(tmp_path, power=power)
        # M5.3: the 10 s fixtures are inside the default 2 min "watched" tail, so every resume
        # would restart at 0. These tests are about the memory, so the rule is off by default
        # (start at the stored position unless it is the very end); test_service_resume.py
        # tests the real rule.
        options.setdefault("resume_rule", ResumeRule(min_s=0.0, watched_fraction=1.0, tail_s=0.0))
        deps = self.service._deps
        self.service = CoreService(
            CoreDeps(
                discovery=deps.discovery,
                adapter=deps.adapter,
                server=deps.server,
                subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
                store=lambda: None if db is None else Store(db),
                power=lambda: self.power,
            ),
            position_interval=0.0,
            **options,
        )

    def done(self) -> None:
        assert self.service.flush()

    def titles(self, playlist_id: str | None = None) -> list[str]:
        state = self.snap.playlists
        key = playlist_id or state.active_id
        (info,) = [p for p in state.playlists if p.playlist_id == key]
        return [e.title for e in info.entries]

    def queue_titles(self) -> list[str]:
        return [e.title for e in self.snap.queue.entries]

    def item_id(self, title: str) -> str:
        ids = [
            e.item_id for p in self.snap.playlists.playlists for e in p.entries if e.title == title
        ]
        return ids[0]


def start(tmp_path: Path, db: Path | None, **options: Any) -> PCore:
    harness = PCore(tmp_path, db, **options)
    harness.service.start()
    harness.service.subscribe(harness.events.append)
    return harness


def paths(*names: str) -> tuple[Path, ...]:
    return tuple(Path(f"/media/{n}.mkv") for n in names)


# --- Playlist info ---


def info(core: PCore, name: str) -> PlaylistInfo:
    (found,) = [p for p in core.snap.playlists.playlists if p.name == name]
    return found


# --- Reconnect with a stored library: boot, seen devices, timing logs ---


FILM = "audio_two_lang.mkv"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    tempspace.configure(tmp_path / "temp")
    return tmp_path / "lib.sqlite3"


@pytest.fixture
def cores() -> Iterator[list[PCore]]:
    started: list[PCore] = []
    yield started
    for core in started:
        core.service.shutdown()


def boot(tmp_path: Path, db: Path | None, cores: list[PCore], **options: object) -> PCore:
    if cores:
        cores[-1].service.shutdown()
    core = start(tmp_path, db, **options)
    cores.append(core)
    return core


def seen(core: PCore, *infos: object) -> None:
    for info in infos:
        core.discovery.announce(DiscoveryKind.ADDED, info)  # type: ignore[arg-type]
    wait(lambda: len(core.snap.devices.available) >= len(infos))


def stored_last(db: Path) -> str | None:
    with sqlite3.connect(db) as conn:
        return device_manager.load_last_device(conn)


def _timing(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "first PLAYING" in r.getMessage()]


# --- Queue entries and a short resume rule ---


SHORT = ResumeRule(min_s=2.0, watched_fraction=0.95, tail_s=0.5)  # 10 s fixtures


def entry(core: PCore, title: str) -> QueueEntry:
    (found,) = [e for e in core.snap.queue.entries if e.title == title]
    (in_playlist,) = [
        e for p in core.snap.playlists.playlists for e in p.entries if e.item_id == found.item_id
    ]
    assert in_playlist == found  # both sections carry the same row
    return found


# --- Device profile probe rig ---


NAME = "Carol's Den"


HOST = "192.0.2.66"


class Rig:
    def __init__(self) -> None:
        self.adapters: list[FakeCastAdapter] = []
        self.discovery = FakeDiscovery()
        self.info = DeviceInfo(str(uuid.uuid4()), NAME, HOST, 8009, "Chromecast", "cast")

        def adapter() -> FakeCastAdapter:
            made = FakeCastAdapter()
            self.adapters.append(made)
            return made

        async def tools() -> FfmpegTools:
            return FfmpegTools("ffmpeg", "ffprobe", "test", (7, 0))

        async def firmware(host: str) -> str | None:
            return "1.36.157768"

        def server(_device: Any) -> MediaServer:
            return MediaServer("127.0.0.1", PortRange(38500, 38599), allow_loopback=True)

        self.service = CoreService(
            CoreDeps(
                discovery=lambda: self.discovery,
                adapter=adapter,
                tools=tools,
                server=server,
                firmware=firmware,
                power=FakePowerAdapter,
            )
        )

    def start(self) -> None:
        self.service.start()
        self.discovery.announce(DiscoveryKind.ADDED, self.info)
        wait(lambda: bool(self.service.snapshot().devices.available))


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    folder = core_paths.ensure_dir(profile_probe.clips_dir())
    for clip in CLIPS:
        (folder / f"{clip.id}{clip.extension}").write_bytes(b"\0" * 32)
    monkeypatch.setattr(profile_probe, "PLAY_WAIT_S", 0.05)
    monkeypatch.setattr(profile_probe, "LOAD_WAIT_S", 0.5)
    harness = Rig()
    harness.start()
    yield harness
    harness.service.shutdown()


# --- Resume: library database, restart with the resume rule ---


def library_db(tmp_path: Path) -> Path:
    return tmp_path / "lib.sqlite3"


def run(tmp_path: Path, **options: object) -> PCore:
    """A core on the test database with the production resume rule unless one is given."""
    tempspace.configure(tmp_path / "temp")
    return start(tmp_path, library_db(tmp_path), **{"resume_rule": ResumeRule(), **options})


def restart_with_resume(tmp_path: Path, old: PCore, **options: object) -> PCore:
    old.service.shutdown()
    return start(tmp_path, library_db(tmp_path), **{"resume_rule": ResumeRule(), **options})


def stopped_at(tmp_path: Path) -> float | None:
    with sqlite3.connect(library_db(tmp_path)) as conn:
        row = conn.execute("SELECT stopped_at_s FROM playlist WHERE active = 1").fetchone()
    return None if row is None else row[0]


def media_rows(tmp_path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(library_db(tmp_path)) as conn:
        return conn.execute(
            "SELECT last_path, audio_pref, subtitle_pref, subtitle_delay_ms, watched FROM media"
        ).fetchall()


def settle(core: PCore, seconds: float = 0.5) -> None:
    core.done()
    time.sleep(seconds)
    core.done()


# --- Queue state persistence ---


def restart(tmp_path: Path, old: PCore) -> PCore:
    old.service.shutdown()
    return start(tmp_path, tmp_path / "lib.sqlite3")


def stored(db: Path) -> list[tuple[Any, ...]]:
    with sqlite3.connect(db) as c:
        rows = c.execute(
            "SELECT id, active, shuffle_order, current_position, stopped_at_s FROM playlist"
            " ORDER BY id"
        ).fetchall()
    c.close()
    return rows


def position_at(core: PCore, seconds: float) -> None:
    def tick() -> None:
        core.adapter.position = seconds
        core.adapter.emit(core.adapter._media())

    core.on_loop(tick)
    wait(lambda: core.snap.progress.position >= seconds - 0.01)


def memory_writes(core: PCore) -> list[float]:
    """Wrap the store: the ``stopped_at_s`` of every ``save_memory`` from now on."""
    store = core.service._store
    assert store is not None
    real, seen = store.run, []

    async def run(fn: Any) -> Any:
        if isinstance(fn, functools.partial) and fn.func is pl.save_memory:
            seen.append(fn.keywords["playlist"].remembered_at)
        return await real(fn)

    store.run = run  # type: ignore[method-assign]
    return seen


# --- Auto-advance: probes, clips, titles ---


real_probe = service_module.probe


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the files probed by the core, in order."""
    seen: list[str] = []

    async def counting(path: Path, **kw: Any) -> Any:
        seen.append(path.stem)
        return await real_probe(path, **kw)

    monkeypatch.setattr(service_module, "probe", counting)
    return seen


def clips(tmp_path: Path, n: int) -> list[Path]:
    """``n`` direct-playable copies, named c0, c1, ..."""
    paths = []
    for i in range(n):
        path = tmp_path / f"c{i}.mp4"
        shutil.copy(media("ext_sub.mp4"), path)
        paths.append(path)
    return paths


def finish(core: PCore) -> None:
    core.on_loop(core.adapter.simulate_end_of_media)


def titles(core: PCore) -> list[str]:
    return [r.title for r in core.adapter.loads]


class SlowProbe:
    """Probes of ``slow`` hang until cancelled (recorded)."""

    def __init__(self, slow: str) -> None:
        self.slow = slow
        self.started: list[str] = []
        self.cancelled: list[str] = []

    async def __call__(self, path: Path, **kw: Any) -> Any:
        self.started.append(path.stem)
        if path.stem == self.slow:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.cancelled.append(path.stem)
                raise
        return await real_probe(path, **kw)


# --- Subtitle position: playing core and held loads ---


TOP = SubtitleStyle(position_percent=20)


def playing(tmp_path: Path, name: str = "ext_sub.mp4", track: str | None = "x:0") -> PCore:
    core = start(tmp_path, None)
    core.connect()
    core.play(media(name))
    if track is not None:
        core.send(SelectSubtitle(track))
        wait(lambda: core.snap.tracks.subtitle_id == track)
    return core


def hold_loads(core: PCore) -> tuple[threading.Event, threading.Event]:
    """While ``hold`` is set, the next LOAD waits after ``_prepare`` (state LOADING)."""
    hold, held = threading.Event(), threading.Event()
    real_load = core.adapter.load

    async def slow_load(request: LoadRequest) -> None:
        if hold.is_set():
            held.set()
            while hold.is_set():  # noqa: ASYNC110 - set from the test thread
                await asyncio.sleep(0.01)
        await real_load(request)

    core.adapter.load = slow_load  # type: ignore[method-assign]
    return hold, held
