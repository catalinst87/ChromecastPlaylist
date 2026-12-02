"""M8.2.1: seek-preview sprites (``core/thumbnails.py``; spec ``docs/design/seek-preview-m8.2.md``).

Pure parts are table-tested; generation runs the real ffmpeg on a tiny clip made here with
``-f lavfi`` (64 x 36, a few seconds of decode: no CPU stress). A job that never ends uses a
real-time (``-re``) lavfi source, so it idles until it is killed.
"""

import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient

import helpers.web_api as web_api_helpers
import helpers.web_thumbnails as web_thumbnails_helpers
from chromecastplaylist.core import thumbnails as t
from chromecastplaylist.core.errors import InvalidDataError
from chromecastplaylist.core.events import ThumbnailInfo, ThumbnailStatus
from helpers.service import ffmpeg_children
from helpers.thumbnails import endless

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
KEY = "0123456789abcdef0123456789abcdef"


def clip(path: Path, seconds: float, *, gop: int = 10, size: str = "64x36") -> Path:
    """A video-only H.264 clip: 10 fps, a keyframe every ``gop`` frames."""
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi",
            "-i", f"testsrc2=size={size}:rate=10:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", str(gop), str(path),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip
    return path


def ready(count: int = 250, interval: float = 2.0, sheets: int = 3) -> ThumbnailInfo:
    return ThumbnailInfo("i1", ThumbnailStatus.READY, KEY, interval, count, sheets=sheets)


# ---- pure maths ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("duration", "interval"),
    [(20 * 60, 3), (2 * 3600, 18), (3 * 3600, 27), (40, 2), (1, 2), (800, 2), (801, 3)],
)
def test_interval_keeps_at_most_400_frames_and_at_least_2_s(duration: float, interval: int) -> None:
    assert t.interval_for(duration) == interval
    assert math.ceil(duration / interval) <= t.MAX_FRAMES


def test_key_is_opaque_hex_and_follows_the_fingerprint() -> None:
    a, b = t.thumb_key("100:abc:60.0"), t.thumb_key("100:abd:60.0")
    assert len(a) == 32 and int(a, 16) >= 0 and a == a.lower()
    assert a != b and a == t.thumb_key("100:abc:60.0")


@pytest.mark.parametrize(
    ("at", "rect"),
    [
        (0.0, (0, 0, 0)),
        (0.9, (0, 0, 0)),
        (1.0, (0, 160, 0)),  # half rounds up, like Math.round
        (2.0, (0, 160, 0)),
        (18.0, (0, 9 * 160, 0)),
        (20.0, (0, 0, 90)),
        (199.0, (1, 0, 0)),  # frame 100 starts sheet 1
        (2 * 249, (2, 9 * 160, 4 * 90)),  # frame 249: the last one
        (10_000.0, (2, 9 * 160, 4 * 90)),  # past the end: clamped to the last frame
        (-5.0, (0, 0, 0)),
    ],
)
def test_frame_rect(at: float, rect: tuple[int, int, int]) -> None:
    assert t.frame_rect(ready(), at) == rect


@pytest.mark.parametrize(
    "info",
    [
        ThumbnailInfo("i1", ThumbnailStatus.PENDING),
        ThumbnailInfo("i1", ThumbnailStatus.UNAVAILABLE),
        ThumbnailInfo("i1", ThumbnailStatus.READY, KEY, 2.0, 0, sheets=0),
    ],
)
def test_no_frame_unless_ready(info: ThumbnailInfo) -> None:
    assert t.frame_rect(info, 10.0) is None
    assert t.frame_rect(ready(), math.nan) is None


def test_info_checks_its_key() -> None:
    for bad in ("", "0123", KEY.upper(), "../" + KEY[3:], KEY + "0"):
        with pytest.raises(InvalidDataError):
            ThumbnailInfo("i1", ThumbnailStatus.PENDING, bad)
    with pytest.raises(InvalidDataError):
        ThumbnailInfo("i1", ThumbnailStatus.READY)


def test_command_decodes_keyframes_only_with_one_thread(tmp_path: Path) -> None:
    argv = t.build_command("ffmpeg", Path("/m/a b.mkv"), 3, 18, tmp_path)
    i = argv.index("-i")
    assert argv[i + 1] == "/m/a b.mkv"
    assert argv[argv.index("-skip_frame") + 1] == "nokey" and argv.index("-skip_frame") < i
    assert argv[argv.index("-threads") + 1] == "1" and argv.index("-threads") < i
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    graph = argv[argv.index("-filter_complex") + 1]
    assert graph.startswith("[0:3]fps=1/18,scale=160:90:force_original_aspect_ratio=decrease,")
    assert "pad=160:90:(ow-iw)/2:(oh-ih)/2:black" in graph and "tile=10x10" in graph
    assert argv[-1] == str(tmp_path / "sheet-%03d.jpg")
    assert argv[argv.index("-start_number") + 1] == "0"


# ---- cache -----------------------------------------------------------------------------------


def sprite_dir(root: Path, key: str, sheets: int = 1, size: int = 10, count: int = 5) -> Path:
    folder = root / key
    folder.mkdir(parents=True)
    for n in range(sheets):
        (folder / t.sheet_name(n)).write_bytes(b"x" * size)
    manifest = {"version": 1, "interval_s": 2, "count": count, "sheets": sheets}
    (folder / t.MANIFEST).write_text(json.dumps(manifest))
    return folder


def test_sheet_path_checks_key_and_number(tmp_path: Path) -> None:
    sprite_dir(tmp_path, KEY, sheets=2)
    assert t.sheet_path(KEY, 1, tmp_path) == tmp_path / KEY / "sheet-001.jpg"
    for key, n in [(KEY, 2), (KEY, -1), (KEY, 1000), (KEY, True), ("../x", 0), (KEY.upper(), 0)]:
        assert t.sheet_path(key, n, tmp_path) is None, (key, n)


def test_lookup_touches_a_whole_sprite_and_refuses_a_broken_one(tmp_path: Path) -> None:
    folder = sprite_dir(tmp_path, KEY, sheets=1, count=5)
    os.utime(folder / t.MANIFEST, (1, 1))
    info = t.lookup(KEY, "i9", tmp_path)
    assert info == ThumbnailInfo("i9", ThumbnailStatus.READY, KEY, 2.0, 5, sheets=1)
    assert (folder / t.MANIFEST).stat().st_mtime > 1  # LRU: used now
    (folder / t.sheet_name(0)).unlink()
    assert t.lookup(KEY, "i9", tmp_path) is None  # a sheet is missing
    other = "f" * 32
    sprite_dir(tmp_path, other, count=101)  # 101 frames cannot fit in one sheet
    assert t.lookup(other, "i9", tmp_path) is None
    (tmp_path / other / t.MANIFEST).write_text("{not json")
    assert t.lookup(other, "i9", tmp_path) is None
    assert t.lookup("nope", "i9", tmp_path) is None


def test_sweep_removes_partial_folders_only(tmp_path: Path) -> None:
    (tmp_path / (KEY + ".partial")).mkdir()
    (tmp_path / (KEY + ".partial") / "sheet-000.jpg").write_bytes(b"x")
    sprite_dir(tmp_path, KEY)
    assert t.sweep_partials(tmp_path) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [KEY]
    assert t.sweep_partials(tmp_path / "missing") == 0


def test_prune_deletes_least_recently_used_but_never_the_new_one(tmp_path: Path) -> None:
    keys = [f"{i:032x}" for i in range(4)]
    for age, key in enumerate(keys):
        folder = sprite_dir(tmp_path, key, size=1000)
        os.utime(folder / t.MANIFEST, (100 + age, 100 + age))
    os.utime(tmp_path / keys[0] / t.MANIFEST, (1, 1))  # oldest, but it is the new sprite
    (tmp_path / "not-a-sprite").mkdir()
    total = sum(p.stat().st_size for p in tmp_path.rglob("*") if p.is_file())
    removed = t.prune(tmp_path, cap=total - 1500, keep=keys[0])
    assert removed == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([keys[0], keys[3], "not-a-sprite"])


# ---- generation (real ffmpeg) ----------------------------------------------------------------


def cell_mean(sheet: Path, x: int, y: int) -> float:
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", str(sheet), "-vf", f"crop=160:90:{x}:{y}",
            "-f", "rawvideo", "-pix_fmt", "gray", "-",
        ],
        check=True, capture_output=True, timeout=30,
    ).stdout  # fmt: skip
    return sum(raw) / len(raw)


@needs_ffmpeg
async def test_generate_counts_frames_exactly_over_two_sheets(tmp_path: Path) -> None:
    source = clip(tmp_path / "film.mp4", 250)  # interval 2 s, a keyframe every second
    root = tmp_path / "cache"
    info = await t.generate("ffmpeg", source, 0, 250.0, KEY, "i1", root)
    assert info.status is ThumbnailStatus.READY and info.interval_s == 2.0
    assert info.sheets == 2 and info.count == 125  # = ceil(250 / 2), checked on the tiles below
    assert t.lookup(KEY, "i1", root) == info
    assert not (root / (KEY + ".partial")).exists()
    manifest = json.loads((root / KEY / t.MANIFEST).read_text())
    assert manifest == {
        "version": 1, "interval_s": 2, "count": info.count, "columns": 10, "rows": 10,
        "frame_width": 160, "frame_height": 90, "sheets": 2,
    }  # fmt: skip
    # the count matches the tiles: the last frame is a picture, the cell after it padding
    last = t.frame_rect(info, (info.count - 1) * 2.0)
    assert last is not None and last[0] == 1
    sheet = root / KEY / t.sheet_name(1)
    assert cell_mean(sheet, last[1], last[2]) > 30
    after = (info.count % 100) % 10, (info.count % 100) // 10
    assert cell_mean(sheet, after[0] * 160, after[1] * 90) < 8
    assert ffmpeg_children() == []


@needs_ffmpeg
async def test_letterboxed_cells_keep_the_aspect(tmp_path: Path) -> None:
    source = clip(tmp_path / "tall.mp4", 4, size="36x64")
    info = await t.generate("ffmpeg", source, 0, 4.0, KEY, "i1", tmp_path)
    raw = pixels(tmp_path / KEY / t.sheet_name(0))
    assert info.count >= 1 and max(raw) < 30  # pillarbox: black at the left of the cell


def pixels(sheet: Path) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(sheet), "-vf", "crop=20:90:0:0",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        check=True, capture_output=True, timeout=30,
    ).stdout  # fmt: skip


def empty(folder: Path) -> bool:
    return not any(folder.iterdir())


@needs_ffmpeg
async def test_a_timeout_kills_the_job_and_leaves_no_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(t, "build_command", endless)
    with pytest.raises(TimeoutError):
        await t.generate("ffmpeg", tmp_path / "x.mp4", 0, 60.0, KEY, "i1", tmp_path, timeout_s=0.5)
    assert empty(tmp_path)
    assert ffmpeg_children() == []


@needs_ffmpeg
async def test_a_failed_run_leaves_nothing(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video")
    root = tmp_path / "cache"
    with pytest.raises(Exception) as caught:
        await t.generate("ffmpeg", bad, 0, 60.0, KEY, "i1", root)
    assert getattr(caught.value, "code", None)  # a typed error, never ffmpeg's text
    assert list(root.iterdir()) == []
    assert ffmpeg_children() == []


@needs_ffmpeg
async def test_cancelling_kills_the_process_group_and_leaves_no_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setattr(t, "build_command", endless)
    job = asyncio.create_task(
        t.generate("ffmpeg", tmp_path / "x.mp4", 0, 60.0, KEY, "i1", tmp_path)
    )
    try:
        # nice 19 is set after start() returns, so the child can exist with the inherited
        # niceness for a moment (M8.9 D2): wait for 19, do not read it once
        niceness = None
        for _ in range(200):
            await asyncio.sleep(0.02)
            children = ffmpeg_children()
            if children and (niceness := os.getpriority(os.PRIO_PROCESS, children[0])) == 19:
                break
        assert len(ffmpeg_children()) == 1
        assert niceness == 19
    finally:
        # never leak the task: the loop teardown would cancel it together with asyncio's own
        # pipe-connect task, which hangs CPython 3.12 when a spawn is in flight (M8.9 D2)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    assert empty(tmp_path)
    assert ffmpeg_children() == []


@needs_ffmpeg
async def test_cancelling_while_ffmpeg_is_being_spawned_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M8.9 D2: a cancel that lands inside start() (child forked, spawn not returned)."""
    import asyncio

    monkeypatch.setattr(t, "build_command", endless)
    job = asyncio.create_task(
        t.generate("ffmpeg", tmp_path / "x.mp4", 0, 60.0, KEY, "i1", tmp_path)
    )
    for _ in range(100_000):  # bounded; yields to the loop, no busy CPU work
        await asyncio.sleep(0)
        if ffmpeg_children() or job.done():
            break
    job.cancel()
    async with asyncio.timeout(10):
        with pytest.raises(asyncio.CancelledError):
            await job
    assert empty(tmp_path)
    assert ffmpeg_children() == []


# ----------------------------------------------------------------------
# M8.2 tester probes: sheet-route probing, manifest corruption, parent death (SIGKILL).

client = web_api_helpers.client
fake = web_api_helpers.fake
sprite = web_thumbnails_helpers.sprite


@pytest.mark.parametrize(
    "n",
    ["%2B1", "%D9%A0", "0x1", "0001", "1%2F..%2F0", "%2e%2e", "0%00", "1.JPG", "%201"],
)
async def test_odd_sheet_numbers_are_thumbnail_not_found(
    client: TestClient,
    sprite: Path,
    n: str,
) -> None:
    suffix = "" if n.endswith("JPG") else ".jpg"
    r = await client.get(f"/api/thumbnails/{KEY}/{n}{suffix}")
    assert r.status == 404 and r.headers["Cache-Control"] == "no-store"
    assert (await r.json())["error"]["code"] in {"thumbnail_not_found", "route_not_found"}


async def test_miss_bodies_do_not_tell_disk_from_no_disk(client: TestClient, sprite: Path) -> None:
    other = sprite.parent / ("e" * 32)
    other.mkdir()
    (other / t.sheet_name(0)).write_bytes(b"x")
    a = await client.get(f"/api/thumbnails/{'e' * 32}/0.jpg")
    b = await client.get(f"/api/thumbnails/{'d' * 32}/0.jpg")
    assert a.status == b.status == 404 and await a.read() == await b.read()


async def test_head_and_error_never_get_the_long_cache(client: TestClient, sprite: Path) -> None:
    r = await client.head(f"/api/thumbnails/{KEY}/0.jpg")
    assert r.status in (200, 405)  # no GET-only leak either way
    r = await client.get(f"/api/thumbnails/{KEY}/9.jpg")
    assert r.headers["Cache-Control"] == "no-store"
    for path in ("/api/state", "/api/thumbnails"):
        assert (await client.get(path)).headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "patch",
    [
        {"count": True},
        {"count": 1.5},
        {"sheets": True},
        {"interval_s": 0},
        {"interval_s": True},
        {"interval_s": "2"},
        {"count": 0},
        {"sheets": 1000},
        {"version": 2},
        {"count": 101},
    ],
)
def test_lookup_refuses_bad_manifests(tmp_path: Path, patch: dict[str, object]) -> None:
    folder = sprite_dir(tmp_path, KEY, sheets=1, count=5)
    data = json.loads((folder / t.MANIFEST).read_text()) | patch
    (folder / t.MANIFEST).write_text(json.dumps(data))
    assert t.lookup(KEY, "i", tmp_path) is None


def test_lookup_refuses_manifest_that_is_not_an_object(tmp_path: Path) -> None:
    folder = sprite_dir(tmp_path, KEY)
    for text in ("[]", "null", "3", '"x"'):
        (folder / t.MANIFEST).write_text(text)
        assert t.lookup(KEY, "i", tmp_path) is None


def test_prune_with_everything_over_cap_keeps_only_the_new_one(tmp_path: Path) -> None:
    keys = [f"{i:032x}" for i in range(3)]
    for k in keys:
        sprite_dir(tmp_path, k, size=1000)
    t.prune(tmp_path, cap=0, keep=keys[1])
    assert [p.name for p in tmp_path.iterdir()] == [keys[1]]


def test_sigkill_of_the_parent_leaves_no_ffmpeg_and_the_next_run_sweeps(tmp_path: Path) -> None:
    src = clip(tmp_path / "a.mp4", 3)
    root = tmp_path / "root"
    root.mkdir()
    script = (
        "import asyncio, sys, pathlib\n"
        "from chromecastplaylist.core import thumbnails as t\n"
        "import test_thumbnails as tt\n"
        "def endless(ffmpeg, source, i, iv, out):\n"
        "    return [ffmpeg,'-nostdin','-re','-f','lavfi','-i','testsrc=size=64x36:rate=1',\n"
        "            '-t','600','-f','image2', str(out/'sheet-%03d.jpg')]\n"
        "t.build_command = endless\n"
        f"asyncio.run(t.generate('ffmpeg', pathlib.Path({str(src)!r}), 0, 3.0, {KEY!r}, 'i',"
        f" pathlib.Path({str(root)!r})))\n"
    )
    p = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parent,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    part = root / (KEY + ".partial")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (part.is_dir() and any(part.iterdir())):
        time.sleep(0.1)
    assert part.is_dir()
    marker = str(part)
    os.kill(p.pid, signal.SIGKILL)
    p.wait()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        alive = subprocess.run(
            ["pgrep", "-f", "-x", "-c", ".*" + marker.replace(".", r"\.") + ".*"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if alive in ("", "0"):
            break
        time.sleep(0.2)
    assert alive in ("", "0"), "ffmpeg survived parent SIGKILL"
    assert t.sweep_partials(root) == 1 and not part.exists()
