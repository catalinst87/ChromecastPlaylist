"""M3.3.3 device script, run against a fake device that fetches the tracks over loopback."""

import asyncio
import functools
import json
import logging
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from chromecastplaylist.core import cast_adapter
from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    LoadRequest,
    PyChromecastAdapter,
    TextTrack,
    load_message,
)
from chromecastplaylist.core.probe import probe
from fake_cast import wait_until
from helpers.device_scripts import FetchingFake, _patch
from helpers.device_scripts import subtitles_script as script
from script_modules import load_script

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")


async def test_script_runs_every_phase_with_one_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes: list[FetchingFake] = []

    def make() -> FetchingFake:
        fakes.append(FetchingFake())
        return fakes[-1]

    monkeypatch.setattr(script, "PyChromecastAdapter", make)
    monkeypatch.setattr(script, "local_address_for", lambda _hosts: "127.0.0.1")
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01)
    assert summary["all_active_as_wanted"] and summary["one_session"]
    assert [p["wanted"] for p in summary["phases"]] == [[100], [101], [], [100], [101]]
    assert summary["vtt_fetches"] == {"external": 2, "embedded": 2}
    assert len(fakes[0].loads) == 1
    assert "[EXT] external 1 at 0s" in FetchingFake.texts[100]
    assert "[EMB] embedded 1 at 0s" in FetchingFake.texts[101]
    assert FetchingFake.texts[100].startswith("WEBVTT")


async def test_step_mode_waits_for_the_gate_file_before_each_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    work = tmp_path / "work"
    work.mkdir()
    (work / "next").touch()  # stale gate from an earlier run: must not skip phase 1
    run = asyncio.create_task(script.run("127.0.0.1", work, 0.0, step=True, step_timeout=30))
    printed: list[str] = []

    def says(text: str) -> bool:
        printed.append(capsys.readouterr().out)
        return text in "".join(printed)

    for number in range(1, 6):
        await wait_until(functools.partial(says, f"WAITING phase {number}"), 30)
        switches = [c for c in fakes[0].calls if c[0] == "set_active_tracks"]
        await asyncio.sleep(0.2)  # no timer: nothing moves without the gate
        assert [c for c in fakes[0].calls if c[0] == "set_active_tracks"] == switches
        assert len(switches) == number - 1 and not run.done()
        (work / "next").touch()
    summary = await asyncio.wait_for(run, 30)
    assert summary["all_active_as_wanted"] and summary["one_session"]
    assert not (work / "next").exists()
    assert len(fakes[0].loads) == 1 and ("stop",) in fakes[0].calls


async def test_step_mode_timeout_aborts_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    with pytest.raises(SystemExit, match="phase 1"):
        await script.run("127.0.0.1", tmp_path / "work", 0.0, step=True, step_timeout=0.3)
    calls = [c[0] for c in fakes[0].calls]
    assert calls[-2:] == ["stop", "disconnect"]


class _Info:
    def __init__(self, name: str, host: str) -> None:
        self.friendly_name, self.host, self.port = name, host, 8009


A, B = _Info("Living room", "192.0.2.10"), _Info("Bedroom", "192.0.2.11")


@pytest.mark.parametrize(
    ("infos", "name", "expected"),
    [([A], None, A), ([A, B], "Bedroom", B), ([A], "Living room", A)],
)
def test_choose_device_picks_the_only_or_the_named_one(
    infos: list[_Info], name: str | None, expected: _Info
) -> None:
    assert script.choose_device(infos, name) is expected


@pytest.mark.parametrize(
    ("infos", "name", "says"),
    [
        ([], None, "no Chromecast found"),
        ([A], "Kitchen", "no Chromecast with that name"),
        ([A, B], None, "'Bedroom', 'Living room'"),
        ([A, _Info("Living room", "192.0.2.12")], "Living room", "several"),
    ],
)
def test_choose_device_refuses_and_never_shows_a_host(
    infos: list[_Info], name: str | None, says: str
) -> None:
    with pytest.raises(SystemExit) as caught:
        script.choose_device(infos, name)
    assert says in str(caught.value) and "192.0.2" not in str(caught.value)


class _Browser:
    stopped = False

    def stop_discovery(self) -> None:
        self.stopped = True


@pytest.mark.parametrize("found", [[A], [A, B]])
def test_discover_keeps_the_browser_open_only_on_success(
    monkeypatch: pytest.MonkeyPatch, found: list[_Info]
) -> None:
    import zeroconf

    spike = load_script("spike_cast")
    browser = _Browser()
    waited: list[float] = []
    monkeypatch.setattr(zeroconf, "Zeroconf", lambda: "zc")
    monkeypatch.setattr(spike, "start_browser", lambda zc: browser)
    monkeypatch.setattr(
        spike, "wait_for_devices", lambda b, s, want: waited.append(s) or list(found)
    )
    if len(found) == 1:
        info, got = script.discover(None)
        assert info is A and got is browser and not browser.stopped
    else:
        with pytest.raises(SystemExit):
            script.discover(None)
        assert browser.stopped
    assert waited == [8.0]


# --- M11.10 jitter variants -----------------------------------------------------------------

TRACK = "http://192.0.2.1:8010/sub/t/100.vtt"


def _request(tracks: bool = True) -> LoadRequest:
    return LoadRequest(
        "http://192.0.2.1:8010/media/t",
        "video/mp4",
        tracks=(TextTrack(100, TRACK),) if tracks else (),
        active_track_ids=(100,) if tracks else (),
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # the product default background is #00000000 since M6.16 (was #FFFFFF00; both no box)
        ("baseline", {"backgroundColor": "#00000000", "edgeType": "OUTLINE"}),
        ("edge-none", {"backgroundColor": "#00000000", "edgeType": "NONE"}),
        ("bg-box", {"backgroundColor": "#000000B3", "edgeType": "OUTLINE"}),
        ("full-style", {"fontScale": 1.0, "windowType": "NONE", "fontStyle": "NORMAL"}),
        ("cue-top", {"edgeType": "OUTLINE", "edgeColor": "#000000FF"}),
    ],
)
def test_variant_message_merges_the_style(name: str, expected: dict[str, object]) -> None:
    style = script.variant_message(script.VARIANTS[name], load_message(_request()))
    assert expected.items() <= style["media"]["textTrackStyle"].items()


def test_variant_message_no_style_and_no_tracks() -> None:
    no_style = script.VARIANTS["no-style"]
    assert (
        "textTrackStyle" not in script.variant_message(no_style, load_message(_request()))["media"]
    )
    plain = load_message(_request(tracks=False))
    for variant in script.VARIANTS.values():  # a LOAD without tracks never gets a style
        assert script.variant_message(variant, load_message(_request(tracks=False))) == plain


class _Controller:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    def send_message(self, message: dict[str, object], inc_session_id: bool = False) -> None:
        self.sent.append(message)


class _Cast:
    app_id = DMR_APP_ID

    def __init__(self) -> None:
        self.media_controller = _Controller()


def test_variant_loads_reaches_the_real_adapter_send_and_is_undone() -> None:
    cast, adapter = _Cast(), PyChromecastAdapter()
    with script.variant_loads(script.VARIANTS["window-none"]):
        adapter._load(cast, _request())
    adapter._load(cast, _request())
    first, second = (m["media"]["textTrackStyle"] for m in cast.media_controller.sent)
    assert first["windowType"] == "NONE" and "windowType" not in second
    assert cast_adapter.load_message is load_message


def test_with_cue_settings_touches_timing_lines_only() -> None:
    vtt = "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.800\nA\n\n00:02.000 --> 00:03.800 line:0\nB\n"
    out = script.with_cue_settings(vtt, "line:85% align:center")
    assert out == (
        "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.800 line:85% align:center\nA\n\n"
        "00:02.000 --> 00:03.800 line:85% align:center\nB\n"
    )
    assert script.with_cue_settings(vtt, "") == vtt


@pytest.mark.parametrize(("on_ms", "end"), [(1800, "00:00:01,800"), (2000, "00:00:02,000")])
def test_srt_cue_length(on_ms: int, end: str) -> None:
    first = script.srt("EXT", 4, on_ms).split("\n\n")[0]
    assert first == f"1\n00:00:00,000 --> {end}\n[EXT] external 1 at 0s"


async def test_dump_served_writes_what_the_device_gets(tmp_path: Path) -> None:
    work = tmp_path / "work"
    variant = script.VARIANTS["baseline"]
    video, _ext = await script.prepare(work, 6, variant=variant)
    built = video.stat().st_mtime_ns
    await script.dump_served(work, video, variant)
    assert "--> 00:01.800\n" in (work / "served-embedded.vtt").read_text()

    # same clip key: the clip is reused, the served files follow the variant
    cue_top = script.VARIANTS["cue-top"]
    video, _ext = await script.prepare(work, 6, variant=cue_top)
    assert video.stat().st_mtime_ns == built
    files = await script.dump_served(work, video, cue_top)
    assert files == {
        "external": "served-external.vtt",
        "embedded": "served-embedded.vtt",
        "load": "load.json",
    }
    for name in ("external", "embedded"):
        lines = (work / f"served-{name}.vtt").read_text().splitlines()
        timings = [line for line in lines if "-->" in line]
        assert len(timings) == 3
        assert all(t.endswith(" line:10% position:50% align:center") for t in timings)
    load = json.loads((work / "load.json").read_text())
    assert load["media"]["textTrackStyle"]["edgeType"] == "OUTLINE"
    assert [t["trackId"] for t in load["media"]["tracks"]] == [100, 101]

    # other cue timing: the clip is rebuilt and the embedded track is not the old cached one
    video, _ext = await script.prepare(work, 6, variant=script.VARIANTS["touching"])
    assert video.stat().st_mtime_ns != built
    await script.dump_served(work, video, script.VARIANTS["touching"])
    for name in ("external", "embedded"):
        assert "00:02.000" in (work / f"served-{name}.vtt").read_text().split("\n\n")[1]


async def test_run_with_a_variant_serves_it_and_records_ratings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    work = tmp_path / "work"
    run = asyncio.create_task(
        script.run("127.0.0.1", work, 0.0, step=True, step_timeout=30, variant_name="cue-line-pct")
    )
    printed: list[str] = []

    def says(text: str) -> bool:
        printed.append(capsys.readouterr().out)
        return text in "".join(printed)

    for number in range(1, 6):
        await wait_until(functools.partial(says, f"WAITING phase {number}"), 30)
        (work / "next").write_text(f"jitter=strong ghost=yes phase {number}\n")
    summary = await asyncio.wait_for(run, 30)
    assert "variant cue-line-pct: cue settings line:85%" in "".join(printed)
    assert summary["variant"] == "cue-line-pct"
    assert [p["rating"] for p in summary["phases"]] == [
        f"jitter=strong ghost=yes phase {n}" for n in range(1, 6)
    ]
    for track in (100, 101):
        assert "01.800 line:85% position:50% align:center\n" in FetchingFake.texts[track]


@pytest.mark.parametrize(
    ("name", "rate"),
    [
        ("baseline", "25"),
        ("fps24", "24"),
        ("fps2398", "24000/1001"),
        ("fps30", "30"),
        ("fps50", "50"),
        ("fps60", "60"),
    ],
)
def test_fps_variants_set_the_clip_rate(name: str, rate: str) -> None:
    variant = script.VARIANTS[name]
    argv = script.build_command("ffmpeg", Path("e.srt"), Path("o.mp4"), 6, variant=variant)
    assert f"testsrc2=size=1280x720:rate={rate}:duration=6" in argv
    assert argv[argv.index("2:s") - 1 : argv.index("2:s") + 1] == ["-map", "2:s"]


def test_build_command_without_the_embedded_track() -> None:
    no_emb = script.VARIANTS["no-emb-stream"]
    argv = script.build_command("ffmpeg", Path("e.srt"), Path("o.mp4"), 6, variant=no_emb)
    assert "e.srt" not in argv and "2:s" not in argv and "mov_text" not in argv
    assert argv[-1] == "o.mp4" and argv[argv.index("0:v") - 1 : argv.index("1:a") + 1] == [
        "-map",
        "0:v",
        "-map",
        "1:a",
    ]


async def test_a_frame_rate_change_rebuilds_the_clip(tmp_path: Path) -> None:
    work = tmp_path / "work"
    video, _ext = await script.prepare(work, 4)
    built = video.stat().st_mtime_ns
    video, _ext = await script.prepare(work, 4, variant=script.VARIANTS["fps2398"])
    assert video.stat().st_mtime_ns != built
    (stream,) = (await probe(video)).video
    assert stream.fps == pytest.approx(24000 / 1001, abs=0.001)
    assert "rate=24000/1001:" in (work / "m33.key").read_text()


async def test_no_emb_stream_serves_the_external_track_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    variant = script.VARIANTS["no-emb-stream"]
    assert variant.fps == "25" and not variant.embedded
    work = tmp_path / "prep"
    video, _ext = await script.prepare(work, 4, variant=variant)
    assert (await probe(video)).subtitles == ()
    files = await script.dump_served(work, video, variant)
    assert files == {"external": "served-external.vtt", "load": "load.json"}
    load = json.loads((work / "load.json").read_text())
    assert [t["trackId"] for t in load["media"]["tracks"]] == [100]

    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01, variant_name="no-emb-stream")
    assert [p["phase"] for p in summary["phases"]] == ["1 external", "3 off", "4 external again"]
    assert [p["wanted"] for p in summary["phases"]] == [[100], [], [100]]
    assert summary["all_active_as_wanted"] and summary["one_session"]
    assert summary["vtt_fetches"] == {"external": 2, "embedded": 0}
    assert [t.track_id for t in fakes[0].loads[0].tracks] == [100]


ROUND2 = ["ts90k", "pattern", "fps20", "fps26", "gop-short", "fps25-cfr-exact"]


@pytest.mark.parametrize(
    ("name", "present"),
    [
        ("ts90k", ["-video_track_timescale", "90000"]),
        ("pattern", ["testsrc=size=1280x720:rate=25:duration=6"]),
        ("fps20", ["testsrc2=size=1280x720:rate=20:duration=6"]),
        ("fps26", ["testsrc2=size=1280x720:rate=26:duration=6"]),
        ("gop-short", ["-g", "12", "-keyint_min", "12"]),
        ("fps25-cfr-exact", ["-vf", "fps=25", "-fps_mode", "cfr", "-r", "25"]),
    ],
)
def test_round2_variants_change_only_their_knob(name: str, present: list[str]) -> None:
    def command(variant_name: str) -> list[str]:
        variant = script.VARIANTS[variant_name]
        return script.build_command("ffmpeg", Path("e.srt"), Path("o.mp4"), 6, variant=variant)

    argv, base = command(name), command("baseline")
    assert any(argv[i : i + len(present)] == present for i in range(len(argv)))
    added = [a for a in argv if a not in base]
    assert added and all(a in present for a in added)  # nothing else changed
    assert script.VARIANTS[name].first_phase_only


async def test_round2_clips_have_the_knob_and_get_rebuilt(tmp_path: Path) -> None:
    work = tmp_path / "work"
    keys = set()
    for name in ["baseline", "ts90k", "gop-short"]:
        video, _ext = await script.prepare(work, 2, variant=script.VARIANTS[name])
        keys.add((work / "m33.key").read_text())
        out = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=time_base:packet=flags", "-of", "json", str(video),
            stdout=asyncio.subprocess.PIPE,
        )  # fmt: skip
        data = json.loads((await out.communicate())[0])
        time_base = data["streams"][0]["time_base"]
        keyframes = [i for i, p in enumerate(data["packets"]) if "K" in p["flags"]]
        if name == "ts90k":
            assert time_base == "1/90000" and keyframes == [0]
        elif name == "gop-short":
            assert time_base == "1/12800" and keyframes == [0, 12, 24, 36, 48]
        else:
            assert time_base == "1/12800" and keyframes == [0]
    assert len(keys) == 3


async def test_first_phase_only_runs_phase_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    work = tmp_path / "work"
    run = asyncio.create_task(
        script.run("127.0.0.1", work, 0.0, step=True, step_timeout=30, variant_name="ts90k")
    )
    printed: list[str] = []

    def says(text: str) -> bool:
        printed.append(capsys.readouterr().out)
        return text in "".join(printed)

    await wait_until(functools.partial(says, "WAITING phase 1"), 30)
    (work / "next").write_text("jitter=none ghost=no\n")
    summary = await asyncio.wait_for(run, 30)
    assert "WAITING phase 2" not in "".join(printed)
    assert [p["phase"] for p in summary["phases"]] == ["1 external"]
    assert summary["phases"][0]["rating"] == "jitter=none ghost=no"
    assert summary["all_active_as_wanted"] and summary["variant"] == "ts90k"
    assert [t.track_id for t in fakes[0].loads[0].tracks] == [100, 101]
    assert not [c for c in fakes[0].calls if c[0] == "set_active_tracks"]


def test_list_variants_names_round2(capsys: pytest.CaptureFixture[str]) -> None:
    import sys

    argv = sys.argv
    sys.argv = ["m33", "--list-variants"]
    try:
        assert script.main() == 0
    finally:
        sys.argv = argv
    listed = [line.split()[0] for line in capsys.readouterr().out.splitlines()]
    assert listed == list(script.VARIANTS) and set(ROUND2) <= set(listed)


# --- round 3: bitrate / detail and the user's own file ---------------------------------------


@pytest.mark.parametrize(
    ("name", "source", "args"),
    [
        ("lowrate", "testsrc2", ["-b:v", "400k", "-maxrate", "400k", "-bufsize", "800k"]),
        (
            "highrate",
            "testsrc",
            ["-b:v", "4M", "-minrate", "4M", "-maxrate", "4M", "-bufsize", "8M", "-x264-params"],
        ),
    ],
)
def test_rate_variants_command(name: str, source: str, args: list[str]) -> None:
    variant = script.VARIANTS[name]
    argv = script.build_command("ffmpeg", Path("e.srt"), Path("o.mp4"), 6, variant=variant)
    assert f"{source}=size=1280x720:rate=25:duration=6" in argv
    start = argv.index(args[0])
    assert argv[start : start + len(args)] == args and variant.first_phase_only
    if name == "highrate":
        assert argv[start + len(args)] == "nal-hrd=cbr"


@pytest.mark.parametrize(
    ("name", "low", "high"), [("lowrate", 0, 500_000), ("highrate", 3.5e6, 4.5e6)]
)
async def test_rate_variants_reach_their_bitrate(
    tmp_path: Path, name: str, low: float, high: float
) -> None:
    video, _ext = await script.prepare(tmp_path / name, 6, fast=True, variant=script.VARIANTS[name])
    (stream,) = (await probe(video)).video
    assert stream.bit_rate is not None and low <= stream.bit_rate <= high
    assert stream.fps == 25.0


async def _make_own_file(tmp_path: Path) -> Path:
    built, _ext = await script.prepare(
        tmp_path / "build", 4, variant=script.VARIANTS["no-emb-stream"]
    )
    own = tmp_path / "Private Folder" / "My Movie.mp4"
    own.parent.mkdir()
    shutil.copyfile(built, own)
    return own


async def test_video_file_mode_plays_the_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    own = await _make_own_file(tmp_path)
    before = (own.read_bytes(), own.stat().st_mtime_ns, sorted(own.parent.iterdir()))
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01, video_file=own)
    assert (own.read_bytes(), own.stat().st_mtime_ns, sorted(own.parent.iterdir())) == before
    assert summary["variant"] == "video-file"
    assert [p["phase"] for p in summary["phases"]] == ["1 external"]
    info = summary["video_file"]
    assert info["file"] == "My Movie.mp4" and info["video"]["fps"] == 25.0
    assert info["video"]["codec"] == "h264" and info["audio"]["codec"] == "aac"
    assert info["video"]["width"] == 1280 and info["bit_rate"]
    (load,) = fakes[0].loads
    assert [t.track_id for t in load.tracks] == [100] and load.content_type == "video/mp4"
    assert "[EXT] external 1 at 0s" in FetchingFake.texts[100]  # generated cues
    out = capsys.readouterr().out + json.dumps(summary)
    assert "Private Folder" not in out and str(tmp_path) not in out


async def test_video_file_mode_uses_the_given_subtitle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = await _make_own_file(tmp_path)
    srt = tmp_path / "Private Folder" / "mine.en.srt"
    srt.write_text("1\n00:00:00,500 --> 00:00:02,000\nmy own line\n", encoding="utf-8")
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    await script.run("127.0.0.1", tmp_path / "work", 0.01, video_file=own, external_srt=srt)
    assert "my own line" in FetchingFake.texts[100]
    assert srt.read_text(encoding="utf-8").startswith("1\n00:00:00,500")


async def test_video_file_mode_refuses_what_needs_a_transcode(tmp_path: Path) -> None:
    bad = tmp_path / "Private Folder" / "old.mp4"
    bad.parent.mkdir()
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi",
        "-i", "testsrc=size=320x240:rate=25:duration=1", "-c:v", "mpeg4", str(bad),
    )  # fmt: skip
    assert await proc.wait() == 0
    with pytest.raises(SystemExit) as caught:
        await script.file_source(tmp_path / "work", bad, None)
    message = str(caught.value)
    assert "old.mp4" in message and "direct-play H.264/AAC" in message
    assert "Private Folder" not in message
    with pytest.raises(SystemExit, match="cannot be probed"):
        await script.file_source(tmp_path / "work", tmp_path / "missing.mp4", None)


def test_video_option_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    for argv in (["--external-srt", "x.srt"], ["--video", "a.mp4", "--variant", "fps30"]):
        monkeypatch.setattr("sys.argv", ["m33", *argv])
        with pytest.raises(SystemExit) as caught:
            script.main()
        assert caught.value.code == 2


# --- fix round 1 (tester 118: O1, O2) --------------------------------------------------------


async def _ffmpeg(*args: str) -> None:
    base = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25"]
    tone = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    proc = await asyncio.create_subprocess_exec(*base, *tone, "-t", "1", *args)
    assert await proc.wait() == 0


@pytest.mark.parametrize(
    ("name", "args", "says"),
    [
        (
            "late.mp4",  # no +faststart: ffmpeg writes the moov atom at the end
            ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
            "move the moov atom to the front (ffmpeg -movflags +faststart)",
        ),
        (
            "mp3.mkv",
            ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "libmp3lame"],
            "this script needs AAC audio (found ['mp3'])",
        ),
    ],
)
async def test_video_refusal_says_what_to_change(
    tmp_path: Path, name: str, args: list[str], says: str
) -> None:
    bad = tmp_path / "Private Folder" / name
    bad.parent.mkdir()
    await _ffmpeg(*args, str(bad))
    with pytest.raises(SystemExit) as caught:
        await script.file_source(tmp_path / "work", bad, None)
    message = str(caught.value)
    assert message.startswith(f"{name}: ") and says in message
    assert "pick an" not in message and "plan direct" not in message
    assert "Private Folder" not in message and not (tmp_path / "work").exists()


def test_unwritable_work_is_a_one_line_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    try:
        for work in (locked / "w", blocker / "w", locked):
            monkeypatch.setattr("sys.argv", ["m33", "--prepare-only", "--work", str(work)])
            with pytest.raises(SystemExit) as caught:
                script.main()
            message = str(caught.value.code)
            assert message.startswith(f"cannot use the work directory {work}: ")
            assert "\n" not in message and "Traceback" not in capsys.readouterr().err
    finally:
        locked.chmod(0o755)


# ============================================================================================
# From test_m33_device_script_tester.py
# M11.10 tester: ``--video`` against hostile names/files, gate edge cases, variant_loads safety.
# ============================================================================================


PRIVATE = 'Private Dir\'s "q" ; $(x)'  # a directory name nobody may see in output


def _make_clip(out: Path, *extra: str, audio: str | None = "aac", video: str = "libx264") -> None:
    inputs = ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=2"]
    if audio:
        inputs += ["-f", "lavfi", "-i", "sine=d=2"]
    codecs = ["-c:v", video, *(["-pix_fmt", "yuv420p"] if video == "libx264" else [])]
    if audio:
        codecs += ["-c:a", audio]
    argv = ["ffmpeg", "-hide_banner", "-v", "error", "-y", *inputs, *codecs, *extra, str(out)]
    subprocess.run(argv, check=True)


@pytest.fixture(scope="module")
def good(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A direct-play H.264 + AAC MP4 with the moov atom first."""
    path = tmp_path_factory.mktemp("good") / "good.mp4"
    _make_clip(path, "-movflags", "+faststart")
    return path


@pytest.fixture
def private(tmp_path: Path) -> Iterator[Path]:
    directory = tmp_path / PRIVATE
    directory.mkdir()
    yield directory
    directory.chmod(0o755)  # may have been made read-only


def _snapshot(directory: Path) -> list[tuple[str, int, int, int]]:
    return sorted(
        (p.name, p.lstat().st_size, p.lstat().st_mtime_ns, p.lstat().st_mode)
        for p in directory.iterdir()
    )


def _main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["m33", *argv])
    return int(script.main())


HOSTILE_NAMES = [
    'my film\'s "x" (1).mp4',
    "a  b   c.mp4",
    "-leading-dash.mp4",
    "$(touch pwned).mp4",
    "semi;colon&amp|pipe.mp4",
    "ünï côdé 字幕.mp4",
    "new\nline.mp4",
    "-i.mp4",
]


@pytest.mark.parametrize("name", HOSTILE_NAMES)
def test_video_prepare_only_with_hostile_names_in_a_read_only_directory(
    name: str,
    good: Path,
    private: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    own = private / name
    shutil.copyfile(good, own)
    own.chmod(0o444)
    private.chmod(0o555)  # nothing may be written beside the file
    before = _snapshot(private)
    caplog.set_level(logging.INFO)  # DEBUG logs full paths by design
    work = tmp_path / "work"
    assert _main(monkeypatch, "--prepare-only", "--video", str(own), "--work", str(work)) == 0
    captured = capsys.readouterr()
    everything = captured.out + captured.err + caplog.text
    summary = json.loads(captured.out.strip().splitlines()[-1])
    assert summary["ok"] and summary["video_file"]["file"] == name
    assert PRIVATE not in everything and str(tmp_path) not in captured.out
    assert _snapshot(private) == before
    assert not (tmp_path / "pwned.mp4").exists() and not list(tmp_path.rglob("pwned*"))
    assert (work / "generated.en.srt").exists()
    assert not list(private.glob("*.srt"))


def test_video_symlink_is_served_under_its_own_name_and_target_is_untouched(
    good: Path,
    private: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = private / "target.mp4"
    shutil.copyfile(good, target)
    link = private / "link.mp4"
    link.symlink_to(target.name)
    before = _snapshot(private)
    assert (
        _main(monkeypatch, "--prepare-only", "--video", str(link), "--work", str(tmp_path / "w"))
        == 0
    )
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1])["video_file"]["file"] == "link.mp4"
    assert PRIVATE not in out and _snapshot(private) == before


def test_video_without_audio_is_accepted(
    private: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    silent = private / "silent.mp4"
    _make_clip(silent, "-movflags", "+faststart", audio=None)
    assert (
        _main(monkeypatch, "--prepare-only", "--video", str(silent), "--work", str(tmp_path / "w"))
        == 0
    )
    assert (
        json.loads(capsys.readouterr().out.strip().splitlines()[-1])["video_file"]["audio"] is None
    )


def _make_refused(kind: str, directory: Path) -> Path:
    path = directory / f"{kind}.mp4"
    match kind:
        case "directory":
            path.mkdir()
        case "empty":
            path.touch()
        case "text":
            path.write_text("not a video\n")
        case "dangling":
            path.symlink_to("nowhere.mp4")
        case "missing":
            pass
        case "moov-at-end":  # H.264 + AAC, but the Gen1 plan is a remux
            _make_clip(path)
        case "mpeg4":
            _make_clip(path, "-movflags", "+faststart", video="mpeg4")
        case "hevc":
            _make_clip(path, "-movflags", "+faststart", video="libx265")
        case "audio-only":
            path = directory / "audio-only.m4a"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=2",
                 "-c:a", "aac", "-movflags", "+faststart", str(path)],
                check=True,
            )  # fmt: skip
        case "mp3-audio":
            path = directory / "mp3-audio.mkv"
            _make_clip(path, audio="libmp3lame")
        case _:
            raise AssertionError(kind)
    return path


@pytest.mark.parametrize(
    "kind",
    [
        "directory", "empty", "text", "dangling", "missing", "moov-at-end", "mpeg4", "hevc",
        "audio-only", "mp3-audio",
    ],
)  # fmt: skip
def test_video_refuses_bad_files_by_basename_and_touches_nothing(
    kind: str,
    private: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = _make_refused(kind, private)
    before = _snapshot(private)
    caplog.set_level(logging.INFO)  # DEBUG logs full paths by design
    work = tmp_path / "work"
    with pytest.raises(SystemExit) as caught:
        _main(monkeypatch, "--prepare-only", "--video", str(bad), "--work", str(work))
    message = str(caught.value)
    captured = capsys.readouterr()
    assert bad.name in message and caught.value.code == message  # a message, not exit status 0
    assert PRIVATE not in message + captured.out + captured.err + caplog.text
    assert _snapshot(private) == before
    assert not work.exists()  # refused before anything was written


@pytest.mark.parametrize("name", ["missing.srt", "empty.srt", "binary.srt"])
def test_video_with_a_bad_subtitle_never_leaks_the_directory(
    name: str,
    good: Path,
    private: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = private / "film.mp4"
    shutil.copyfile(good, own)
    srt = private / name
    if name != "missing.srt":
        srt.write_bytes(b"" if name == "empty.srt" else b"\xff\xfe\x00\x01" * 50)
    argv = ("--prepare-only", "--video", str(own), "--external-srt", str(srt))
    try:
        code = _main(monkeypatch, *argv, "--work", str(tmp_path / "w"))
    except SystemExit as refused:  # a refusal names the subtitle, never the directory
        assert (
            isinstance(refused.code, str) and name in refused.code and PRIVATE not in refused.code
        )
    else:
        assert code == 0  # a lenient decoder is fine; a traceback would have failed the test
    assert own.read_bytes() == good.read_bytes()


async def test_video_run_never_logs_the_directory_or_changes_the_file(
    good: Path,
    private: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    own = private / 'my film\'s "x".mp4'
    shutil.copyfile(good, own)
    await asyncio.to_thread(private.chmod, 0o555)
    before = _snapshot(private)
    caplog.set_level(logging.INFO)
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01, step=False, video_file=own)
    out = capsys.readouterr().out + json.dumps(summary) + caplog.text
    assert PRIVATE not in out and str(tmp_path) not in out.replace(str(tmp_path / "work"), "")
    assert _snapshot(private) == before
    assert [p["phase"] for p in summary["phases"]] == ["1 external"]
    assert summary["one_session"] and summary["all_active_as_wanted"]
    assert ("stop",) in fakes[0].calls and fakes[0].calls[-1] == ("disconnect",)


@pytest.mark.parametrize("body", [b"", b"\xff\xfe\x80 not utf-8 \xc3\x28", b"jitter=none ghost=no"])
async def test_step_gate_text_is_stored_without_crashing(
    body: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes: list[FetchingFake] = []
    _patch(monkeypatch, fakes)
    monkeypatch.setattr(script, "STEP_CLIP_SECONDS", 30)
    work = tmp_path / "work"
    run = asyncio.create_task(
        script.run("127.0.0.1", work, 0.0, step=True, step_timeout=30, variant_name="pattern")
    )
    seen: list[str] = []

    def waiting() -> bool:
        seen.append(capsys.readouterr().out)
        return "WAITING phase 1" in "".join(seen)

    await wait_until(waiting, 60)
    assert not run.done()
    (work / "next").write_bytes(body)
    summary = await asyncio.wait_for(run, 30)
    (phase,) = summary["phases"]  # pattern is first_phase_only: exactly one gate
    assert phase["rating"] == body.decode("utf-8", "replace").strip()
    assert not (work / "next").exists()


async def test_variant_loads_restores_the_message_builder_after_an_error() -> None:
    original = cast_adapter.load_message
    with (
        pytest.raises(RuntimeError, match="boom"),
        script.variant_loads(script.VARIANTS["no-style"]),
    ):
        assert cast_adapter.load_message is not original
        raise RuntimeError("boom")
    assert cast_adapter.load_message is original


@pytest.mark.parametrize(
    ("kind", "must", "must_not"),
    [
        ("moov-at-end", ["moov atom", "-movflags +faststart"], ["pick an", "plan remux"]),
        ("mp3-audio", ["needs AAC audio", "mp3"], ["pick an", "plan direct"]),
        ("mpeg4", ["pick an H.264 + AAC MP4", "video_codec_unsupported"], ["moov", "needs AAC"]),
    ],
)
def test_video_refusal_hint_matches_the_cause(
    kind: str,
    must: list[str],
    must_not: list[str],
    private: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = _make_refused(kind, private)
    with pytest.raises(SystemExit) as caught:
        _main(monkeypatch, "--prepare-only", "--video", str(bad), "--work", str(tmp_path / "w"))
    message = str(caught.value)
    assert all(text in message for text in must), message
    assert not any(text in message for text in must_not), message


def _work_cases(tmp_path: Path) -> dict[str, Path]:
    afile = tmp_path / "afile"
    afile.touch()
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere" / "x")
    return {
        "file-as-work": afile,
        "file-as-parent": afile / "sub",
        "dangling-symlink": dangling,
        "long-name": tmp_path / ("a" * 300),
        "root-owned": Path("/proc/x"),
    }


@pytest.mark.parametrize(
    "case", ["file-as-work", "file-as-parent", "dangling-symlink", "long-name", "root-owned"]
)
def test_unusable_work_directory_is_one_line_without_traceback(
    case: str, good: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = _work_cases(tmp_path)[case]
    for argv in (["--variant", "baseline"], ["--video", str(good)]):
        with pytest.raises(SystemExit) as caught:
            _main(monkeypatch, "--prepare-only", *argv, "--work", str(work))
        message = str(caught.value)
        assert message.startswith("cannot use the work directory "), message
        assert "\n" not in message and "Traceback" not in message
        assert str(work) in message  # as typed, nothing else
        assert str(good.parent) not in message
