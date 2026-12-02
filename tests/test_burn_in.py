"""M3.5: subtitle burn-in.

``plan_for_burn_in`` (explicit on/off), the burn-in commands of ``build_video_transcode_command``
(text through libass ``subtitles``, bitmap through ``overlay``), ``filter_value`` (escaping of
user paths for ffmpeg's filter syntax), ``with_start`` on a text burn-in chain, the failure
classifier on the subtitles filter's echo lines, and toggling by ``RestartingStream.reload``.
Real-ffmpeg tests use the generated ``sub_*.mkv`` fixtures (320x180, cues at 0.5, 2, 4, 6, 8 s,
1.5 s long; the PGS rectangle sits at x 64-96, y 70-76 once scaled to the picture).
"""

# ruff: noqa: F811  (the pytest fixtures imported from test_seek are parameters here)
# ruff: noqa: F811

import asyncio
import json
import logging
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from chromecastplaylist.core.decision import PlanChoices, plan, plan_for_burn_in
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.encoders import filter_value, subtitles_filter
from chromecastplaylist.core.errors import (
    MissingFilterError,
    PlanError,
    SubtitleTrackError,
    TranscodeError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.logging import log_ffmpeg_command, strip_directories
from chromecastplaylist.core.models import MediaInfo, PlayMode, PlayPlan, SubtitleStream
from chromecastplaylist.core.probe import parse_probe, probe
from chromecastplaylist.core.seek import Build, RestartingStream
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.transcode import (
    build_remux_command,
    build_video_transcode_command,
    classify_failure,
    planned_audio_codec,
    video_transcode,
    with_start,
)
from fake_cast import FakeCastAdapter
from helpers.seek import (  # noqa: F401  (fixtures)  # noqa: F401
    CT,
    HAVE_FFMPEG,
    Fake,
    _fetch,
    _need,
    cast,
    fast_poll,
    posix_only,
    server,
    start_of,
)

FFPROBE = Path(__file__).parent / "fixtures" / "ffprobe"
GEN1 = PROFILES["gen1_2"]
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")


def info_of(name: str) -> MediaInfo:
    document = json.loads((FFPROBE / f"{name}.json").read_text(encoding="utf-8"))
    return parse_probe(document, Path("/library") / document["format"]["filename"])


# ---- plan_for_burn_in (pure) -----------------------------------------------------------------


@pytest.mark.parametrize("index", [2, 3, 4])  # SRT, ASS, PGS
def test_burn_in_turns_on_a_video_transcode(index: int) -> None:
    media = info_of("sub_mixed_text_bitmap")
    chosen = plan_for_burn_in(media, GEN1, None, index)
    assert (chosen.mode, chosen.burn_subtitle_index, chosen.video_codec) == (
        PlayMode.VIDEO_TRANSCODE,
        index,
        "h264",
    )
    assert chosen == plan(media, GEN1, PlanChoices(burn_subtitle_index=index))


def test_burn_in_off_gives_the_plan_without_it() -> None:
    media = info_of("sub_srt")
    on = PlanChoices(audio_index=1, burn_subtitle_index=2)
    off = plan_for_burn_in(media, GEN1, on, None)
    assert off.burn_subtitle_index is None and off.mode is not PlayMode.VIDEO_TRANSCODE
    assert off.audio_index == 1 and off == plan(media, GEN1)


@pytest.mark.parametrize("bad", [0, 1, 5, 99, -1, True])  # 0 video, 1 audio
def test_an_invalid_burn_in_raises_a_stable_code(bad: int) -> None:
    with pytest.raises(SubtitleTrackError) as raised:
        plan_for_burn_in(info_of("sub_srt"), GEN1, None, bad)
    assert raised.value.code == "subtitle_track_invalid"
    assert isinstance(raised.value, PlanError) and "/library" not in str(raised.value)


def test_burn_in_without_a_picture_raises() -> None:
    media = info_of("sub_srt")
    no_video = MediaInfo(media.path, media.format_name, media.size, media.duration, None, (),
                         media.audio, media.subtitles)  # fmt: skip
    with pytest.raises(SubtitleTrackError):
        plan_for_burn_in(no_video, GEN1, None, 2)


# ---- filter_value (escaping) -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "escaped"),
    [
        ("/a/b c.mkv", "/a/b c.mkv"),
        ("/a:b", r"/a\\:b"),
        ("/it's", r"/it\\\'s"),
        ("/a,b;c[d]", r"/a\,b\;c\[d\]"),
        ("/back\\slash", r"/back\\\\slash"),
        ("/No such filter: 'x'", r"/No such filter\\: \\\'x\\\'"),
        ("/end \n", "/end\\\\ \\\\\n"),  # a trailing run is escaped, ffmpeg strips it
        ("/in side", "/in side"),
    ],
)
def test_filter_value_golden(value: str, escaped: str) -> None:
    assert filter_value(value) == escaped


def test_subtitles_filter_golden() -> None:
    assert subtitles_filter("/m/a:b.mkv", 1) == r"subtitles=filename=/m/a\\:b.mkv:si=1"


# ---- commands (golden) -----------------------------------------------------------------------


def _burn_plan(media: MediaInfo, index: int) -> PlayPlan:
    return plan_for_burn_in(media, GEN1, None, index)


def _cmd(media: MediaInfo, chosen: PlayPlan, source: Path = Path("/m/in.mkv")) -> list[str]:
    return build_video_transcode_command(
        "ff", source, Path("/t/o.mp4"), chosen,
        audio_source_codec=planned_audio_codec(media, chosen), subtitles=media.subtitles,
    )  # fmt: skip


def test_text_burn_in_command() -> None:
    media = info_of("sub_mixed_text_bitmap")
    argv = _cmd(media, _burn_plan(media, 3))  # ASS, the 2nd subtitle stream
    assert argv[argv.index("-vf") + 1] == (
        "setpts=PTS+0/TB,crop=trunc(iw/2)*2:trunc(ih/2)*2,"
        "subtitles=filename=/m/in.mkv:si=1,format=yuv420p,setpts=PTS-0/TB"
    )
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-map"] == ["0:0", "0:1"]
    assert "-filter_complex" not in argv and "-sn" in argv


def test_bitmap_burn_in_command() -> None:
    media = info_of("sub_mixed_text_bitmap")
    argv = _cmd(media, _burn_plan(media, 4))
    assert argv[argv.index("-filter_complex") + 1] == (
        "[0:0]crop=trunc(iw/2)*2:trunc(ih/2)*2[base];"
        "[0:4][base]scale2ref=w=iw:h=ih[sub][ref];"
        "[ref][sub]overlay=eof_action=pass,format=yuv420p[vburn]"
    )
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-map"] == ["[vburn]", "0:1"]
    assert "-vf" not in argv


def test_burn_in_keeps_the_other_video_work_in_order() -> None:
    chosen = PlayPlan(mode=PlayMode.VIDEO_TRANSCODE, container="mp4", video_index=0,
                      audio_index=None, video_codec="h264", max_width=1280, max_height=720,
                      deinterlace=True, tone_map=True, burn_subtitle_index=2)  # fmt: skip
    text = (SubtitleStream(2, "ass", True),)
    vf = build_video_transcode_command("ff", Path("/m/a.mkv"), None, chosen, subtitles=text)
    chain = vf[vf.index("-vf") + 1].split(",")
    assert chain[0] == "setpts=PTS+0/TB" and chain[-1] == "setpts=PTS-0/TB"
    assert chain[1].startswith("bwdif") and chain[2].startswith("scale")
    assert chain[-3] == "subtitles=filename=/m/a.mkv:si=0" and chain[-2] == "format=yuv420p"
    assert chain.index("tonemap=tonemap=hable:desat=0") < len(chain) - 3
    pgs = (SubtitleStream(2, "hdmv_pgs_subtitle", False),)
    fc = build_video_transcode_command("ff", Path("/m/a.mkv"), None, chosen, subtitles=pgs)
    graph = fc[fc.index("-filter_complex") + 1]
    assert graph.index("bwdif") < graph.index("tonemap") < graph.index("[base];")


@pytest.mark.parametrize("subs", [(), (SubtitleStream(3, "subrip", True),)])
def test_a_burn_in_stream_the_file_does_not_list_is_refused(
    subs: tuple[SubtitleStream, ...],
) -> None:
    chosen = PlayPlan(mode=PlayMode.VIDEO_TRANSCODE, container="mp4", video_index=0,
                      audio_index=None, video_codec="h264", burn_subtitle_index=2)  # fmt: skip
    with pytest.raises(UnsupportedPlanError):
        build_video_transcode_command("ff", Path("/m/a.mkv"), None, chosen, subtitles=subs)


def test_a_hostile_source_name_stays_inside_the_filter_option() -> None:
    media = info_of("sub_srt")
    source = Path("/m/x,setpts=PTS+0/TB,[a];b 'No such filter: q'/in.mkv")
    argv = _cmd(media, _burn_plan(media, 2), source)
    vf = argv[argv.index("-vf") + 1]
    assert vf.endswith("/in.mkv:si=0,format=yuv420p,setpts=PTS-0/TB")
    assert ",[" not in vf and ";" not in vf.replace(r"\;", "")
    started = with_start(argv, 7.25)
    svf = started[started.index("-vf") + 1]
    assert svf.startswith("setpts=PTS+7.250/TB,") and svf.endswith(",setpts=PTS-7.250/TB")
    assert r"x\,setpts=PTS+0/TB\," in svf  # the name is not rewritten


# ---- with_start on a text burn-in ------------------------------------------------------------


def test_with_start_shifts_the_text_burn_in_clock() -> None:
    media = info_of("sub_srt")
    argv = _cmd(media, _burn_plan(media, 2))
    started = with_start(argv, 4.2)
    vf = started[started.index("-vf") + 1]
    assert vf == argv[argv.index("-vf") + 1].replace("PTS+0/", "PTS+4.200/").replace(
        "PTS-0/", "PTS-4.200/"
    )
    assert start_of(started) == 4.2 and argv == _cmd(media, _burn_plan(media, 2))
    assert with_start(argv, 0) == argv


def test_with_start_leaves_other_chains_and_the_overlay_alone() -> None:
    media = info_of("sub_pgs")
    overlay = _cmd(media, _burn_plan(media, 2))
    at = overlay.index("-i")
    assert with_start(overlay, 3.0) == [*overlay[:at], "-ss", "3.000", *overlay[at:]]
    plain = ["ff", "-i", "/a", "-vf", "setpts=PTS+0/TB,scale=2:2", "/o"]  # no closing shift
    assert with_start(plain, 3.0) == ["ff", "-ss", "3.000", *plain[1:]]


# ---- failure classification and logging -----------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "[Parsed_subtitles_1 @ 0x5e2119] Unable to open /m/No such filter: 'zscale'.mkv",
        "[Parsed_subtitles_0 @ 0x58d824] Unable to locate subtitle stream in /m/no such filter: x",
    ],
)
def test_the_subtitles_filter_echo_does_not_pick_missing_filter(line: str) -> None:
    error = classify_failure([line, "[AVFilterGraph @ 0x1] Error initializing filters"])
    assert not isinstance(error, MissingFilterError)
    # a real missing filter is still found
    real = classify_failure([line, "[AVFilterGraph @ 0x1] No such filter: 'subtitles'"])
    assert isinstance(real, MissingFilterError)


@pytest.mark.parametrize("folder", ["it's, [x];y", "No such filter: 'q'", "a\\b", "c:d=e"])
def test_info_log_of_a_burn_in_command_has_no_directories(
    folder: str, caplog: pytest.LogCaptureFixture
) -> None:
    media = info_of("sub_srt")
    source = Path(f"/home/secret dir/{folder}/movie: 1.mkv")
    argv = _cmd(media, _burn_plan(media, 2), source)
    reduced = " ".join(strip_directories(argv))
    assert "secret" not in reduced and folder not in reduced and "movie: 1.mkv" in reduced
    with caplog.at_level(logging.INFO, logger="burn-test"):
        log_ffmpeg_command(logging.getLogger("burn-test"), argv, level=logging.INFO)
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert info and all("secret" not in m for m in info)


# ---- real ffmpeg: frames of the output -------------------------------------------------------


async def _region(path: Path, at: float, crop: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
        "-vf", f"scale=320:180,crop={crop}", "-f", "rawvideo", "-pix_fmt", "gray", "-",
        stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await proc.communicate()
    assert proc.returncode == 0 and out
    return out


async def _diff(a: Path, a_at: float, b: Path, b_at: float, crop: str) -> float:
    """Share of the pixels of one region that differ by more than 64 (of 255) between two frames.

    Re-encoding moves a pixel by a few levels; a drawn subtitle by far more.
    """
    x, y = await _region(a, a_at, crop), await _region(b, b_at, crop)
    return sum(abs(p - q) > 64 for p, q in zip(x, y, strict=True)) / len(x)


# regions (w:h:x:y); TOP leaves out the source's clock (top left, changes every frame)
BOTTOM, TOP, PGS_BOX = "320:36:0:144", "200:26:110:0", "32:6:64:70"
SHOWN, CLEAR = 0.01, 0.002  # share of changed pixels: a burned cue vs re-encoding noise


async def _burn(src: Path, index: int | None, tmp: Path) -> Path:
    """``src`` transcoded with stream ``index`` burned in (None: the same transcode without)."""
    info = await probe(src)
    chosen = plan_for_burn_in(info, GEN1, None, 2 if index is None else index)
    chosen = replace(chosen, burn_subtitle_index=index)
    return await video_transcode(
        src, chosen, out_dir=tmp, audio_source_codec=planned_audio_codec(info, chosen),
        subtitles=info.subtitles,
    )  # fmt: skip


@needs_ffmpeg
async def test_pgs_burn_in_shows_the_rectangle_only_during_cues(tmp_path: Path) -> None:
    src = _need("sub_pgs.mkv")
    out = await _burn(src, 2, tmp_path)
    for at, shown in ((0.25, False), (1.0, True), (3.7, False), (4.5, True), (5.8, False)):
        diff = await _diff(out, at, src, at, PGS_BOX)
        assert (diff > SHOWN) if shown else (diff < CLEAR), (at, diff)


@needs_ffmpeg
@pytest.mark.parametrize(("index", "shown", "clear"), [(2, BOTTOM, TOP), (3, TOP, BOTTOM)])
async def test_text_burn_in_picks_the_stream_and_keeps_ass_styles(
    index: int, shown: str, clear: str, tmp_path: Path
) -> None:
    # cue 2 (2.0-3.5 s): SRT at the bottom; ASS style "Top" puts it at the top
    src = _need("sub_mixed_text_bitmap.mkv")
    out, plain = await _burn(src, index, tmp_path), await _burn(src, None, tmp_path)
    assert await _diff(out, 2.7, plain, 2.7, shown) > SHOWN
    assert await _diff(out, 2.7, plain, 2.7, clear) < CLEAR
    assert await _diff(out, 3.8, plain, 3.8, shown) < CLEAR  # between cues


HOSTILE = [
    "it's",
    "a:b",
    "a,b",
    "[x]",
    "No such filter: 'zscale'",
    "back\\slash",
    "semi;colon",
    "new\nline",
    "trailing ",
    "%d=pct",
    "ünï 字",
    "x',scale=2:2,'",
]


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("name", HOSTILE)
async def test_hostile_names_burn_in_with_real_ffmpeg(name: str, tmp_path: Path) -> None:
    folder = tmp_path / name
    folder.mkdir()
    src = folder / f"m.mkv{name}"  # the name also ends the path (trailing space, newline)
    shutil.copyfile(_need("sub_srt.mkv"), src)
    out = await _burn(src, 2, tmp_path / "out")
    assert await _diff(out, 4.7, src, 4.7, BOTTOM) > SHOWN  # the cue is drawn


# ---- M3.5.2: toggling = reload at the current position ---------------------------------------


# Off is a remux here: the file would play DIRECT, and moving between a direct URL and a restarting
# stream is the controller's job (M4).
REMUX = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)


def _real_build(src: Path, info: MediaInfo, chosen: PlayPlan) -> Build:
    def build(out: Path | None) -> list[str]:
        codec = planned_audio_codec(info, chosen)
        if chosen.mode is PlayMode.VIDEO_TRANSCODE:
            return build_video_transcode_command(
                "ffmpeg", src, out, chosen, audio_source_codec=codec, fragmented=True,
                subtitles=info.subtitles,
            )  # fmt: skip
        return build_remux_command("ffmpeg", src, out, chosen, audio_source_codec=codec,
                                   fragmented=True)  # fmt: skip

    return build


@posix_only
async def test_toggle_reloads_at_the_position_with_a_fake_ffmpeg(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    info = info_of("sub_srt")
    on_plan = plan_for_burn_in(info, GEN1, None, 2)
    on_build = _real_build(Path("/m/in.mkv"), info, on_plan)
    plain_plan = REMUX
    plain_build = _real_build(Path("/m/in.mkv"), info, plain_plan)
    stream = RestartingStream(
        cast, server, plain_plan, lambda out: [str(fake.path), *plain_build(out)[1:]],
        content_type=CT, duration=600.0, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    old_url = stream.url
    try:
        cast.position = 42.5
        at = stream.position(cast._media())
        await stream.reload(on_plan, lambda out: [str(fake.path), *on_build(out)[1:]], at or 0.0)
        [(_, first), (_, second)] = fake.runs()
        assert "-vf" not in first and start_of(second) == 42.5
        vf = second[second.index("-vf") + 1]
        assert vf.startswith("setpts=PTS+42.500/TB,") and "subtitles=" in vf
        assert [load.url for load in cast.loads] == [old_url, stream.url] and stream.url != old_url
        assert ("seek", 42.5) not in cast.calls and fake.alive() == [second]
        await stream.reload(plain_plan, lambda out: [str(fake.path), *plain_build(out)[1:]], 50)
        assert "-vf" not in fake.runs()[-1][1] and start_of(fake.runs()[-1][1]) == 50.0
    finally:
        await stream.stop()
    assert fake.alive() == []


@needs_ffmpeg
async def test_toggle_on_with_real_ffmpeg_shows_the_cue_at_the_position(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    src = _need("sub_srt.mkv")
    info = await probe(src)
    off = REMUX
    stream = RestartingStream(
        cast, server, off, _real_build(src, info, off), content_type=CT,
        duration=info.duration, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    try:
        cast.position = 4.2  # inside cue 3 (4.0-5.5 s)
        at = stream.position(cast._media())
        assert at == 4.2
        on = plan_for_burn_in(info, GEN1, None, 2)
        await stream.reload(on, _real_build(src, info, on), at)
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        # output 0.5 s = media 4.7 s: cue 3 is drawn; output 1.6 s = media 5.8 s: no cue
        assert await _diff(played, 0.5, src, 4.7, BOTTOM) > SHOWN
        assert await _diff(played, 1.6, src, 5.8, BOTTOM) < CLEAR
    finally:
        await stream.stop()


# ----------------------------------------------------------------------
# M3.5 tester additions: hostile names the developer did not try (real ffmpeg), the classifier.
#
# Reuses the helpers of ``test_burn_in``. Every name here must reach libass as a plain file name:
# the
# cue of the SRT fixture is drawn in the output (never a filter error).

NAMES = [
    "'lead",
    "\\\\:x",
    "a\\'b",
    "\\'\\'",
    "   ",
    "$HOME `id` $(id)",
    "tab\there",
    "cr\rhere",
    "cr\r",
    "tab\t",
    "end\\",
    "end\\\\",
    "end\\ ",
    "ends with quote'",
    "x=y=z",
    "a@b#c~d|e",
    '"dq" {x} *? %s %%',
    "文" * 40 + "ünï" * 10,
    "setpts=PTS-0/TB",
    ",setpts=PTS+0/TB,",
    "x,format=yuv420p,setpts=PTS-0/TB",
    "]\\[;,'",
    "si=1:filename=/etc/passwd",
    "a:b\\:c\\\\:d",
    "\n",
    "\n\n x",
    "No such filter: 'subtitles'\nNo such filter: 'zscale'",
]


@needs_ffmpeg
@posix_only
@pytest.mark.skipif(sys.platform == "darwin", reason="unicode normalisation")
@pytest.mark.parametrize("name", NAMES, ids=[f"n{i}" for i in range(len(NAMES))])
@pytest.mark.parametrize("where", ["file", "folder"])
async def test_more_hostile_names(name: str, where: str, tmp_path: Path) -> None:
    # a "/" in a name is a directory boundary: the sentinel names then cross directories
    src = tmp_path / name / "m.mkv" if where == "folder" else tmp_path / f"m{name}"
    src.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_need("sub_srt.mkv"), src)
    out = await _burn(src, 2, tmp_path / "out")
    assert await _diff(out, 4.7, src, 4.7, BOTTOM) > SHOWN


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize("name", ["setpts=PTS-0/TB", ",setpts=PTS+0/TB,", "x,setpts=PTS-0/TB"])
async def test_sentinel_names_with_a_start_offset(name: str, tmp_path: Path) -> None:
    """with_start must not rewrite the sentinel text inside a path; cues still line up."""
    src = tmp_path / f"m{name}.mkv"
    src.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_need("sub_srt.mkv"), src)
    info = await probe(src)
    chosen = plan_for_burn_in(info, GEN1, None, 2)
    argv = _cmd(info, chosen, src)
    started = with_start(argv, 4.2)
    vf = started[started.index("-vf") + 1]
    assert vf.startswith("setpts=PTS+4.200/TB,") and vf.endswith(",setpts=PTS-4.200/TB")
    assert vf.count("PTS+4.200") == 1 and vf.count("PTS-4.200") == 1


@pytest.mark.parametrize("seconds", [0.0004, 0.0005, 1e-9, 3599.9996, 1e7])
def test_with_start_edge_offsets(seconds: float) -> None:
    media = info_of("sub_srt")
    argv = _cmd(media, _burn_plan(media, 2))
    started = with_start(argv, seconds)
    vf = started[started.index("-vf") + 1]
    text = f"{seconds:.3f}"
    assert started[started.index("-ss") + 1] == text
    assert vf.startswith(f"setpts=PTS+{text}/TB,") and vf.endswith(f",setpts=PTS-{text}/TB")


def test_filter_value_never_leaves_a_raw_special() -> None:
    """After level 2 no unescaped , ; [ ] ' remains for any name (checked by walking the string)."""
    for name in NAMES:
        text = subtitles_filter("/m/" + name, 0)
        i, bare = 0, []
        while i < len(text):
            if text[i] == "\\":
                i += 2
                continue
            if text[i] in ",;[]'":
                bare.append(text[i])
            i += 1
        assert bare == [], (name, text)


@pytest.mark.parametrize(
    "line",
    [
        "[Parsed_subtitles_0 @ 0x1] Unable to open /m/a\nNo such filter: 'x'",
        "[Parsed_subtitles_0 @ 0x1] Unable to open /m/No such filter: 'x'.mkv",
        "[Parsed_SUBTITLES_0 @ 0x1] Unable to open /m/No such filter: 'x'.mkv",
    ],
)
def test_echo_with_embedded_newline_and_case(line: str) -> None:
    lines = line.split("\n")  # ffmpeg prints each physical line on its own
    paths = ["/m/a\nNo such filter: 'x'"]  # the job's paths: the caller passes them (T-M115-1)
    error = classify_failure([*lines, "Error initializing filters"], paths)
    assert not isinstance(error, MissingFilterError), line


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize(
    "hostile", ["No such filter: 'zscale'", "line\nNo such filter: 'subtitles'"]
)
async def test_deleted_source_fails_without_filter_class(hostile: str, tmp_path: Path) -> None:
    src = tmp_path / f"{hostile}.mkv"
    shutil.copyfile(_need("sub_srt.mkv"), src)
    info = await probe(src)
    chosen = plan_for_burn_in(info, GEN1, None, 2)
    # a bad subtitle position (si past the last stream) and a deleted file, via the real job
    bad = src
    argv = build_video_transcode_command(
        "ffmpeg", bad, tmp_path / "o.mp4", chosen,
        audio_source_codec=planned_audio_codec(info, chosen), subtitles=info.subtitles,
    )  # fmt: skip
    argv = [a.replace(":si=0", ":si=7") for a in argv]
    import asyncio

    proc = await asyncio.create_subprocess_exec(
        *argv, stderr=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL
    )
    _, err = await proc.communicate()
    assert proc.returncode != 0
    error = classify_failure(
        err.decode(errors="replace").splitlines(), [str(bad), str(tmp_path / "o.mp4")]
    )
    assert isinstance(error, TranscodeError) and not isinstance(error, MissingFilterError)
    assert "No such filter" not in str(error) and str(tmp_path) not in str(error)
    # the real job on a file deleted before ffmpeg opens it
    src.unlink()
    with pytest.raises(TranscodeError) as raised:
        await video_transcode(
            src, replace(chosen), out_dir=tmp_path / "o2",
            audio_source_codec=planned_audio_codec(info, chosen), subtitles=info.subtitles,
        )  # fmt: skip
    assert not isinstance(raised.value, MissingFilterError)
    assert str(tmp_path) not in str(raised.value) and "zscale" not in str(raised.value)
    _ = filter_value


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize(
    "hostile", ["a\nNo such filter: 'zscale'", "No such filter: 'x'", "x\n\nNo such filter:"]
)
async def test_libass_failure_through_the_job_is_not_a_missing_filter(
    hostile: str, tmp_path: Path
) -> None:
    """Input opens, libass cannot find the stream (si=1 of a one-subtitle file): the real job."""
    from chromecastplaylist.core.models import SubtitleStream

    src = tmp_path / f"{hostile}.mkv"
    src.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_need("sub_srt.mkv"), src)
    info = await probe(src)
    chosen = replace(plan_for_burn_in(info, GEN1, None, 2), burn_subtitle_index=9)
    lying = (SubtitleStream(2, "subrip", True), SubtitleStream(9, "subrip", True))
    with pytest.raises(TranscodeError) as raised:
        await video_transcode(
            src, chosen, out_dir=tmp_path / "o",
            audio_source_codec=planned_audio_codec(info, chosen), subtitles=lying,
        )  # fmt: skip
    assert type(raised.value) is TranscodeError, type(raised.value)
    assert str(tmp_path) not in str(raised.value) and "zscale" not in str(raised.value)


async def _scaled(src: Path, tmp: Path, burn: int | None, **work: object) -> Path:
    info = await probe(src)
    base = plan_for_burn_in(info, GEN1, None, 2)
    chosen = replace(base, burn_subtitle_index=burn, **work)  # type: ignore[arg-type]
    return await video_transcode(
        src, chosen, out_dir=tmp, audio_source_codec=planned_audio_codec(info, chosen),
        subtitles=info.subtitles,
    )  # fmt: skip


@needs_ffmpeg
@pytest.mark.parametrize(
    "work",
    [
        {"max_width": 160, "max_height": 90},
        {"max_width": 160, "max_height": 90, "max_fps": 12.0, "deinterlace": True},
        {"max_fps": 10.0},
        {"deinterlace": True},
    ],
    ids=["scale", "scale-fps-deint", "fps", "deint"],
)
async def test_pgs_rectangle_stays_in_place_with_video_work(
    work: dict[str, object], tmp_path: Path
) -> None:
    src = _need("sub_pgs.mkv")
    burned = await _scaled(src, tmp_path / "a", 2, **work)
    plain = await _scaled(src, tmp_path / "b", None, **work)
    for at, shown in ((1.0, True), (4.5, True), (0.25, False), (3.7, False), (5.8, False)):
        inside = await _diff(burned, at, plain, at, PGS_BOX)
        below = await _diff(burned, at, plain, at, "32:6:64:120")  # same size, 50 px lower
        assert (inside > 0.5) if shown else (inside < 0.02), (at, inside)
        assert below < 0.02, (at, below)


@needs_ffmpeg
async def test_toggle_on_off_on_and_a_superseded_reload_leave_no_job(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    src = _need("sub_srt.mkv")
    info = await probe(src)
    on = plan_for_burn_in(info, GEN1, None, 2)
    stream = RestartingStream(
        cast, server, REMUX, _real_build(src, info, REMUX), content_type=CT,
        duration=info.duration, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    try:
        await stream.reload(on, _real_build(src, info, on), 4.2)
        first = stream.url
        await stream.reload(REMUX, _real_build(src, info, REMUX), 2.1)
        assert stream.url != first
        # on again, superseded by a seek issued while the reload is in flight
        reload = asyncio.create_task(stream.reload(on, _real_build(src, info, on), 4.2))
        await asyncio.sleep(0)
        await stream.seek(1.0)
        await reload
        assert stream.url is not None
        played = tmp_path / "p.mp4"
        await _fetch(stream.url, played)
        assert played.stat().st_size > 0
    finally:
        await stream.stop()
