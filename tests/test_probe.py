"""M1.2.1: ``core/probe.py`` (parser edge cases, MP4 box walk, running ffprobe)."""

import asyncio
import contextlib
import copy
import json
import logging
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from chromecastplaylist.core.decision import plan
from chromecastplaylist.core.devices import GEN1_2
from chromecastplaylist.core.errors import (
    FfmpegNotFoundError,
    MediaNotFoundError,
    MediaReadError,
    NoMediaStreamsError,
    ProbeError,
    ProbeTimeoutError,
)
from chromecastplaylist.core.models import HdrFormat, MediaInfo
from chromecastplaylist.core.probe import (
    detect_faststart,
    ffprobe_command,
    parse_probe,
    probe,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "ffprobe"
MEDIA_DIR = Path(__file__).parent / "media"
MEDIA = Path("/library/movie.mkv")

posix_only = pytest.mark.skipif(os.name != "posix", reason="fake ffprobe scripts and killpg")


def doc(*streams: dict[str, Any], **fmt: Any) -> dict[str, Any]:
    return {
        "streams": list(streams),
        "format": {"format_name": "matroska,webm", "duration": "10.0", "size": "100", **fmt},
        "chapters": [],
    }


def vid(index: int = 0, **extra: Any) -> dict[str, Any]:
    return {
        "index": index,
        "codec_type": "video",
        "codec_name": "h264",
        "width": 640,
        "height": 360,
        **extra,
    }


def aud(index: int = 1, **extra: Any) -> dict[str, Any]:
    return {"index": index, "codec_type": "audio", "codec_name": "aac", "channels": 2, **extra}


def sub(index: int = 2, codec: str = "subrip", **extra: Any) -> dict[str, Any]:
    return {"index": index, "codec_type": "subtitle", "codec_name": codec, **extra}


def parse(document: object, path: Path = MEDIA) -> MediaInfo:
    return parse_probe(document, path)


# ---- structure ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad", [None, [], "x", 3, {}, {"streams": None}, {"streams": {}}, {"format": {}}]
)
def test_not_an_ffprobe_document(bad: object) -> None:
    with pytest.raises(ProbeError):
        parse(bad)


@pytest.mark.parametrize(
    "streams",
    [[], [sub()], [{"index": 0, "codec_type": "data"}], [vid(0, disposition={"attached_pic": 1})]],
)
def test_no_audio_or_video_is_an_error(streams: list[dict[str, Any]]) -> None:
    with pytest.raises(NoMediaStreamsError) as caught:
        parse(doc(*streams))
    assert caught.value.code == "no_media_streams"
    assert isinstance(caught.value, ProbeError)


def test_audio_only_file_is_fine() -> None:
    info = parse(doc(aud(0), format_name="mp3"))
    assert info.video == () and len(info.audio) == 1


def test_cover_art_is_not_a_video_stream() -> None:
    info = parse(doc(aud(0), vid(1, codec_name="mjpeg", disposition={"attached_pic": 1}), vid(2)))
    assert [v.index for v in info.video] == [2]


def test_garbage_entries_in_the_stream_list_are_skipped() -> None:
    document = doc(vid(0), aud(1))
    document["streams"][1:1] = [
        None,
        5,
        "x",
        [],
        {"codec_type": "video"},
        {"index": -1, "codec_type": "audio"},
    ]
    info = parse(document)
    assert [v.index for v in info.video] == [0] and [a.index for a in info.audio] == [1]


def test_duplicate_indexes_keep_the_first() -> None:
    info = parse(doc(vid(0), aud(0, codec_name="mp3")))
    assert len(info.video) == 1 and info.audio == ()


def test_stream_order_and_indexes_are_kept() -> None:
    info = parse(doc(sub(5), vid(3), aud(7), aud(1, codec_name="ac3"), sub(0, "ass")))
    assert [a.index for a in info.audio] == [7, 1]
    assert [s.index for s in info.subtitles] == [5, 0]


# ---- numbers --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("24/1", 24.0), ("24000/1001", 24000 / 1001), ("0/0", None), ("1/0", None), ("0/1", None),
     ("N/A", None), ("", None), (24, None), (None, None), ("-24/1", None), ("5000/1", None),
     ("24/1 ", 24.0), ("1e3/1", None), ("999999999999999999999/1", None)],
)  # fmt: skip
def test_frame_rate(raw: object, expected: float | None) -> None:
    fps = parse(doc(vid(0, avg_frame_rate=raw, r_frame_rate="0/0"), aud())).video[0].fps
    assert fps == (pytest.approx(expected) if expected is not None else None)


def test_frame_rate_falls_back_to_r_frame_rate() -> None:
    info = parse(doc(vid(0, avg_frame_rate="0/0", r_frame_rate="30000/1001"), aud()))
    assert info.video[0].fps == pytest.approx(29.97, abs=0.01)
    info = parse(doc(vid(0, avg_frame_rate="25/1", r_frame_rate="50/1"), aud()))
    assert info.video[0].fps == 25.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("41", 41), (41, 41), ("-99", -99), (-99, -99), (0, 0), (None, None), ("N/A", None),
     (True, None), (4.1, None), ("4.1", None), (10**30, None), ("9" * 5000, None),
     ("-" + "9" * 5000, None)],
)  # fmt: skip
def test_level(raw: object, expected: int | None) -> None:
    assert parse(doc(vid(0, level=raw), aud())).video[0].level == expected


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        ({"pix_fmt": "yuv420p"}, 8),
        ({"pix_fmt": "yuv420p10le"}, 10),
        ({"pix_fmt": "yuv444p12be"}, 12),
        ({"pix_fmt": "p010le"}, 10),
        ({"pix_fmt": "gray10le"}, 10),
        ({"pix_fmt": "nv12"}, 8),
        ({"pix_fmt": "rgb24"}, 8),
        ({"pix_fmt": "yuv420p", "bits_per_raw_sample": "10"}, 10),
        ({"pix_fmt": "yuv420p10le", "bits_per_raw_sample": "8"}, 10),
        ({"bits_per_raw_sample": "12"}, 12),
        ({"bits_per_raw_sample": "0"}, 8),
        ({"bits_per_raw_sample": "99"}, 8),
        ({"bits_per_raw_sample": "N/A"}, 8),
        ({"pix_fmt": "yuv420p99le"}, 8),
        ({"pix_fmt": 5}, 8),
        ({}, 8),
    ],
)
def test_bit_depth(stream: dict[str, Any], expected: int) -> None:
    assert parse(doc(vid(0, **stream), aud())).video[0].bit_depth == expected


@pytest.mark.parametrize(
    ("order", "interlaced"),
    [("tt", True), ("bb", True), ("tb", True), ("bt", True), ("progressive", False),
     ("unknown", False), ("", False), (None, False), (1, False), ("TT", False)],
)  # fmt: skip
def test_interlace(order: object, interlaced: bool) -> None:
    assert parse(doc(vid(0, field_order=order), aud())).video[0].interlaced is interlaced


def test_hdr_detection() -> None:
    cases = [
        ({"color_transfer": "smpte2084"}, HdrFormat.HDR10),
        ({"color_transfer": "arib-std-b67"}, HdrFormat.HLG),
        ({"color_transfer": "bt709"}, HdrFormat.NONE),
        ({"color_transfer": "unknown"}, HdrFormat.NONE),
        ({"color_transfer": ["smpte2084"]}, HdrFormat.NONE),
        ({"color_transfer": "smpte2084",
          "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 8}]},
         HdrFormat.DOLBY_VISION),
        ({"side_data_list": [{"side_data_type": "DOVI configuration record"}]},
         HdrFormat.DOLBY_VISION),
        ({"side_data_list": [{"side_data_type": "Mastering display metadata"}]}, HdrFormat.NONE),
        ({"side_data_list": "DOVI configuration record"}, HdrFormat.NONE),
        ({"side_data_list": [None, 3, "x"]}, HdrFormat.NONE),
    ]  # fmt: skip
    for extra, expected in cases:
        assert parse(doc(vid(0, **extra), aud())).video[0].hdr == expected, extra


def test_sizes_and_durations() -> None:
    info = parse(doc(vid(0), aud(), size="123456", duration="3600.5", bit_rate="777"))
    assert (info.size, info.duration, info.bit_rate) == (123456, 3600.5, 777)
    for bad in ("N/A", "", "-5", "1e999", "nan", "inf", None, [], "0x10", "\u0661\u0662\u0663"):
        info = parse_probe(doc(vid(0), aud(), size=bad, duration=bad, bit_rate=bad), MEDIA, size=42)
        assert info.size == 42 and info.duration is None and info.bit_rate is None, bad


def test_zero_or_missing_duration_is_unknown() -> None:
    assert parse(doc(vid(0), aud(), duration="0.000000")).duration is None
    document = doc(vid(0), aud())
    del document["format"]["duration"]
    assert parse(document).duration is None


def test_duration_falls_back_to_stream_values() -> None:
    document = doc(
        vid(0, tags={"DURATION": "00:01:02.500000000"}), aud(duration="61.0"), duration="N/A"
    )
    assert parse(document).duration == 62.5
    document = doc(vid(0, tags={"DURATION": "garbage"}), aud(), duration="N/A")
    assert parse(document).duration is None


def test_size_falls_back_to_stat_value_then_zero() -> None:
    document = doc(vid(0), aud())
    del document["format"]["size"]
    assert parse_probe(document, MEDIA, size=77).size == 77
    assert parse_probe(document, MEDIA).size == 0
    assert parse_probe(document, MEDIA, size=-5).size == 0


def test_missing_format_block() -> None:
    info = parse({"streams": [vid(0), aud()]})
    assert info.format_name == "unknown" and info.container == "unknown"
    info = parse({"streams": [vid(0), aud()], "format": "oops"})
    assert info.format_name == "unknown"


def test_bit_rate_falls_back_to_the_bps_tag_and_zero_is_unknown() -> None:
    info = parse(doc(vid(0, tags={"BPS": "5000"}), aud(bit_rate="0")))
    assert info.video[0].bit_rate == 5000 and info.audio[0].bit_rate is None
    info = parse(doc(vid(0, bit_rate="N/A"), aud(bit_rate="128000")))
    assert info.video[0].bit_rate is None and info.audio[0].bit_rate == 128000


# ---- text -----------------------------------------------------------------------------------


def test_tags_are_case_insensitive_cleaned_and_capped() -> None:
    info = parse(
        doc(
            vid(0),
            aud(1, tags={"LANGUAGE": "eng", "Title": "  Director\x00's\x1b cut\n "}),
            aud(2, tags={"language": 5, "title": "x" * 5000}),
            aud(3, tags={"title": "   ", "language": ""}),
            aud(4, tags="not a dict"),
        )
    )
    a1, a2, a3, a4 = info.audio
    assert (a1.language, a1.title) == ("eng", "Director's cut")
    assert a2.language is None and a2.title is not None and len(a2.title) == 500
    assert (a3.language, a3.title) == (None, None)
    assert (a4.language, a4.title) == (None, None)


def test_unknown_codec_name_becomes_unknown() -> None:
    info = parse(doc({"index": 0, "codec_type": "video"}, {"index": 1, "codec_type": "audio"}))
    assert info.video[0].codec == "unknown" and info.audio[0].codec == "unknown"
    assert (info.video[0].width, info.video[0].height, info.audio[0].channels) == (0, 0, 0)


@pytest.mark.parametrize(
    ("codec", "is_text"),
    [("subrip", True), ("ass", True), ("ssa", True), ("mov_text", True), ("webvtt", True),
     ("SubRip", True), ("hdmv_pgs_subtitle", False), ("dvd_subtitle", False),
     ("dvb_subtitle", False), ("xsub", False), ("dvb_teletext", False),
     ("something_new", False), ("unknown", False)],
)  # fmt: skip
def test_text_versus_bitmap_subtitles(codec: str, is_text: bool) -> None:
    assert parse(doc(vid(0), aud(), sub(2, codec))).subtitles[0].is_text is is_text


def test_subtitle_flags() -> None:
    info = parse(
        doc(
            vid(0),
            aud(),
            sub(2, disposition={"default": 1, "forced": 0, "hearing_impaired": 1}),
            sub(3, disposition={"forced": 1}),
            sub(4, disposition={"default": True, "forced": "1"}),  # not ffprobe's 0/1: ignored
            sub(5, disposition="x"),
        )
    )
    flags = [(s.default, s.forced, s.hearing_impaired) for s in info.subtitles]
    assert flags == [(True, False, True), (False, True, False), (False, False, False), (False,) * 3]


# ---- chapters -------------------------------------------------------------------------------


def chapter(start: object, end: object, **extra: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "time_base": "1/1000",
        **extra,
        "start_time": start,
        "end_time": end,
    }


def test_chapters() -> None:
    document = doc(vid(0), aud())
    document["chapters"] = [
        chapter("0.000000", "60.500000", tags={"title": "Intro"}),
        chapter("60.5", "120", tags={"TITLE": "Part 2"}),
        chapter("120", "180"),
        {"id": 4, "time_base": "1/1000", "start": 180000, "end": 240000},  # ticks only
        chapter("N/A", "10"),
        chapter("20", "10"),  # ends before it starts
        chapter("-1", "10"),
        chapter("1e999", "2e999"),
        None,
        "x",
    ]
    chapters = parse(document).chapters
    got = [(c.start, c.end, c.title) for c in chapters]
    assert got == [
        (0.0, 60.5, "Intro"),
        (60.5, 120.0, "Part 2"),
        (120.0, 180.0, None),
        (180.0, 240.0, None),
    ]


@pytest.mark.parametrize("raw", [None, "x", {}, 5])
def test_chapters_value_of_the_wrong_type(raw: object) -> None:
    document = doc(vid(0), aud())
    document["chapters"] = raw
    assert parse(document).chapters == ()


def test_chapter_ticks_with_bad_time_base() -> None:
    document = doc(vid(0), aud())
    document["chapters"] = [
        {"start": 1, "end": 2, "time_base": "1/0"},
        {"start": 1, "end": 2, "time_base": "x"},
        {"start": 1, "end": 2},
        {"start": True, "end": 2, "time_base": "1/1"},
    ]
    assert parse(document).chapters == ()


# ---- robustness -----------------------------------------------------------------------------

json_scalars = (
    st.none() | st.booleans() | st.integers(-(10**30), 10**30) | st.floats() | st.text(max_size=20)
)
json_values = st.recursive(
    json_scalars,
    lambda inner: (
        st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=12), inner, max_size=6)
    ),
    max_leaves=25,
)
KEYS = [
    "index", "codec_type", "codec_name", "width", "height", "profile", "level", "pix_fmt",
    "field_order", "avg_frame_rate", "r_frame_rate", "bit_rate", "bits_per_raw_sample",
    "channels", "channel_layout", "sample_rate", "disposition", "tags", "color_transfer",
    "side_data_list", "duration", "size", "format_name", "time_base", "start_time", "end_time",
]  # fmt: skip
stream_like = st.dictionaries(st.sampled_from(KEYS), json_values, max_size=12)


@settings(max_examples=150, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(
    streams=st.lists(stream_like, max_size=6),
    fmt=st.dictionaries(st.sampled_from(KEYS), json_values, max_size=6),
    chapters=json_values,
)
def test_fuzzed_documents_only_raise_probe_errors_and_roundtrip(
    streams: list[dict[str, Any]], fmt: dict[str, Any], chapters: object
) -> None:
    document = {"streams": streams, "format": fmt, "chapters": chapters}
    try:
        info = parse_probe(document, MEDIA, size=1)
    except ProbeError:
        return
    assert MediaInfo.from_dict(json.loads(json.dumps(info.to_dict()))) == info


@settings(max_examples=200, deadline=None)
@given(
    kind=st.sampled_from(["video", "audio", "subtitle"]),
    fields=st.dictionaries(st.sampled_from(KEYS), json_values, max_size=12),
)
def test_fuzzed_single_stream_never_escapes(kind: str, fields: dict[str, Any]) -> None:
    stream = {**fields, "index": 0, "codec_type": kind}
    anchor = aud(1) if kind != "audio" else vid(1)
    info = parse(doc(stream, anchor))
    assert len(info.video) + len(info.audio) + len(info.subtitles) == 2


def test_mutating_the_input_afterwards_does_not_change_the_result() -> None:
    document = doc(vid(0, tags={"title": "a"}), aud(1, tags={"title": "b"}))
    info = parse(document)
    snapshot = info.to_dict()
    document["streams"][1]["tags"]["title"] = "changed"
    assert info.to_dict() == snapshot


def test_the_parser_does_not_modify_its_input() -> None:
    document = json.loads((FIXTURE_DIR / "sub_forced.json").read_text(encoding="utf-8"))
    before = copy.deepcopy(document)
    parse(document)
    assert document == before


def test_many_streams_and_chapters_are_bounded() -> None:
    document = doc(*[aud(i) for i in range(5000)])
    document["chapters"] = [chapter(str(i), str(i + 1)) for i in range(30000)]
    info = parse(document)
    assert len(info.audio) == 1000 and len(info.chapters) == 20000


# ---- faststart ------------------------------------------------------------------------------


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def test_faststart_box_orders(tmp_path: Path) -> None:
    ftyp = box(b"ftyp", b"isom0000")
    cases = {
        "front": (ftyp + box(b"moov", b"m" * 20) + box(b"mdat", b"d" * 50), True),
        "end": (ftyp + box(b"mdat", b"d" * 50) + box(b"moov", b"m" * 20), False),
        "free_first": (ftyp + box(b"free", b"f" * 9) + box(b"moov") + box(b"mdat"), True),
        "wide_before_mdat": (ftyp + box(b"wide") + box(b"mdat", b"d") + box(b"moov"), False),
        "no_boxes_of_interest": (ftyp + box(b"free", b"f" * 5), None),
        "empty": (b"", None),
        "tiny": (b"\x00\x00", None),
        "garbage": (b"\xff" * 64, None),
    }
    for name, (data, expected) in cases.items():
        path = tmp_path / f"{name}.mp4"
        path.write_bytes(data)
        assert detect_faststart(path) is expected, name


def test_faststart_large_size_boxes(tmp_path: Path) -> None:
    ftyp = box(b"ftyp", b"isom0000")
    big_mdat = struct.pack(">I4sQ", 1, b"mdat", 16 + 30) + b"d" * 30  # 64-bit size
    path = tmp_path / "a.mp4"
    path.write_bytes(ftyp + big_mdat + box(b"moov"))
    assert detect_faststart(path) is False
    big_free = struct.pack(">I4sQ", 1, b"free", 16 + 4) + b"x" * 4
    path.write_bytes(ftyp + big_free + box(b"moov"))
    assert detect_faststart(path) is True


@pytest.mark.parametrize(
    "tail",
    [
        struct.pack(">I4s", 0, b"free"),  # size 0: runs to EOF
        struct.pack(">I4s", 4, b"free"),  # smaller than its header
        struct.pack(">I4s", 10**9, b"free"),  # beyond EOF
        struct.pack(">I4sQ", 1, b"free", 2**63),  # absurd 64-bit size
        struct.pack(">I4s", 1, b"free"),  # 64-bit marker but truncated
    ],
)
def test_faststart_hostile_boxes_end_the_walk(tmp_path: Path, tail: bytes) -> None:
    path = tmp_path / "a.mp4"
    path.write_bytes(box(b"ftyp", b"isom0000") + tail)
    assert detect_faststart(path) is None


def test_faststart_many_tiny_boxes_is_bounded(tmp_path: Path) -> None:
    path = tmp_path / "a.mp4"
    path.write_bytes(box(b"ftyp") + box(b"free") * 100 + box(b"moov"))
    assert detect_faststart(path) is None  # the moov is past the 64-box limit


def test_faststart_missing_or_directory(tmp_path: Path) -> None:
    assert detect_faststart(tmp_path / "nope.mp4") is None
    assert detect_faststart(tmp_path) is None


@pytest.mark.skipif(not (MEDIA_DIR / "container_mp4_moov_end.mp4").exists(), reason="no fixtures")
def test_faststart_on_real_files() -> None:
    assert detect_faststart(MEDIA_DIR / "container_mp4_faststart.mp4") is True
    assert detect_faststart(MEDIA_DIR / "container_mp4_moov_end.mp4") is False


# ---- command --------------------------------------------------------------------------------


def test_ffprobe_command_golden() -> None:
    path = Path("/media/Film (2020).mkv")
    assert ffprobe_command("/usr/bin/ffprobe", path) == [
        "/usr/bin/ffprobe", "-v", "error", "-protocol_whitelist", "file",
        "-print_format", "json", "-show_format", "-show_streams", "-show_chapters",
        "--", "/media/Film (2020).mkv",
    ]  # fmt: skip


def test_ffprobe_command_makes_the_path_unambiguous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("-i.mkv", "concat:a|b.mkv", "http://x/y.mkv", "pipe:0", "a b;rm -rf.mkv"):
        argv = ffprobe_command("ffprobe", Path(name))
        assert argv[-2] == "--"
        assert Path(argv[-1]).is_absolute()
        assert argv[-1] == str(tmp_path / name)


def test_command_is_logged_with_basename_only_at_info(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    if shutil.which("ffprobe") is None or not (MEDIA_DIR / "container_mkv.mkv").exists():
        pytest.skip("needs ffprobe and the generated fixtures")
    caplog.set_level(logging.INFO, logger="chromecastplaylist")
    asyncio.run(probe(MEDIA_DIR / "container_mkv.mkv"))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "container_mkv.mkv" in text and str(MEDIA_DIR) not in text


# ---- running ffprobe: fake executables ------------------------------------------------------


def fake_ffprobe(directory: Path, body: str, name: str = "ffprobe") -> str:
    script = directory / name
    script.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


@pytest.fixture
def media_file(tmp_path: Path) -> Path:
    path = tmp_path / "media" / "secret-name.mkv"
    path.parent.mkdir()
    path.write_bytes(b"not really media")
    return path


GOOD_DOC = json.dumps(doc(vid(0), aud(1, tags={"language": "eng"})))


@posix_only
async def test_probe_runs_the_command_and_parses(tmp_path: Path, media_file: Path) -> None:
    record = tmp_path / "argv.json"
    tool = fake_ffprobe(
        tmp_path,
        f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\nprint({GOOD_DOC!r})",
    )
    info = await probe(media_file, ffprobe=tool)
    assert info.path == media_file and info.size == 100
    assert info.video[0].codec == "h264" and info.audio[0].language == "eng"
    assert json.loads(record.read_text(encoding="utf-8")) == ffprobe_command(tool, media_file)[1:]


@posix_only
async def test_probe_uses_the_stat_size_when_ffprobe_has_none(
    tmp_path: Path, media_file: Path
) -> None:
    document = doc(vid(0), aud())
    del document["format"]["size"]
    tool = fake_ffprobe(tmp_path, f"print({json.dumps(document)!r})")
    assert (await probe(media_file, ffprobe=tool)).size == len(b"not really media")


@posix_only
@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("sys.stderr.write('boom secret-name.mkv\\n'); sys.exit(1)", ProbeError),
        ("print('{not json')", ProbeError),
        ("print('[1, 2]')", ProbeError),
        ("print('null')", ProbeError),
        ("sys.stdout.buffer.write(b'\\xff\\xfe\\x00')", ProbeError),
        ("pass", ProbeError),
        ("print('{\"streams\": []}')", NoMediaStreamsError),
        ("os.kill(os.getpid(), 9)", ProbeError),
    ],
)
async def test_probe_failures_are_typed_and_leak_nothing(
    tmp_path: Path, media_file: Path, body: str, error: type[ProbeError]
) -> None:
    tool = fake_ffprobe(tmp_path, body)
    with pytest.raises(error) as caught:
        await probe(media_file, ffprobe=tool)
    message = str(caught.value)
    assert "secret-name" not in message and str(tmp_path) not in message and "boom" not in message


@posix_only
async def test_probe_failure_logs_basename_without_directory(
    tmp_path: Path, media_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tool = fake_ffprobe(tmp_path, "sys.stderr.write('bad\\n'); sys.exit(1)")
    caplog.set_level(logging.INFO, logger="chromecastplaylist")
    with pytest.raises(ProbeError):
        await probe(media_file, ffprobe=tool)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret-name.mkv" in text and str(media_file.parent) not in text


async def test_missing_file_directory_and_bad_ffprobe(tmp_path: Path) -> None:
    with pytest.raises(MediaNotFoundError):
        await probe(tmp_path / "nope.mkv")
    with pytest.raises(MediaReadError):
        await probe(tmp_path)
    path = tmp_path / "a.mkv"
    path.write_bytes(b"x")
    with pytest.raises(FfmpegNotFoundError) as caught:
        await probe(path, ffprobe=str(tmp_path / "no-ffprobe"))
    assert caught.value.tool == "ffprobe" and str(tmp_path) not in str(caught.value)


@posix_only
async def test_ffprobe_that_is_not_executable(tmp_path: Path, media_file: Path) -> None:
    script = tmp_path / "ffprobe"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o644)
    with pytest.raises(ProbeError):
        await probe(media_file, ffprobe=str(script))


def slurp(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def pids_ready(path: Path) -> bool:
    return path.exists() and " " in slurp(path)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.exists():  # a zombie counts as dead
        return stat_file.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] != "Z"
    return True


def wait_dead(pid: int, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


HANG = """
import subprocess
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
open(sys.argv[0] + '.pids', 'w').write(f'{os.getpid()} {child.pid}')
time.sleep(60)
"""


@posix_only
async def test_timeout_kills_the_whole_process_group(tmp_path: Path, media_file: Path) -> None:
    tool = fake_ffprobe(tmp_path, HANG)
    started = time.monotonic()
    with pytest.raises(ProbeTimeoutError) as caught:
        await probe(media_file, ffprobe=tool, timeout_s=0.5)
    assert time.monotonic() - started < 5
    assert caught.value.code == "probe_timeout" and isinstance(caught.value, ProbeError)
    parent, child = map(int, slurp(tool + ".pids").split())
    assert wait_dead(parent) and wait_dead(child)


@posix_only
async def test_cancel_kills_the_whole_process_group(tmp_path: Path, media_file: Path) -> None:
    tool = fake_ffprobe(tmp_path, HANG)
    task = asyncio.create_task(probe(media_file, ffprobe=tool, timeout_s=60))
    pids = Path(tool + ".pids")
    for _ in range(100):
        if pids_ready(pids):
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    parent, child = map(int, slurp(pids).split())
    assert wait_dead(parent) and wait_dead(child)


@posix_only
async def test_leader_exit_still_reaps_a_leftover_child(tmp_path: Path, media_file: Path) -> None:
    body = f"""
import subprocess
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open(sys.argv[0] + '.pids', 'w').write(str(child.pid))
print({GOOD_DOC!r})
"""
    tool = fake_ffprobe(tmp_path, body)
    await probe(media_file, ffprobe=tool)
    assert wait_dead(int(slurp(tool + ".pids")))


@posix_only
async def test_ffprobe_is_not_in_our_process_group(tmp_path: Path, media_file: Path) -> None:
    tool = fake_ffprobe(
        tmp_path,
        f"open(sys.argv[0] + '.pgid', 'w').write(str(os.getpgrp()))\nprint({GOOD_DOC!r})",
    )
    await probe(media_file, ffprobe=tool)
    assert int(slurp(tool + ".pgid")) != os.getpgrp()


@posix_only
async def test_oversized_output_is_refused(
    tmp_path: Path, media_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chromecastplaylist.core.probe.MAX_OUTPUT_BYTES", 100)
    tool = fake_ffprobe(tmp_path, f"print({GOOD_DOC!r})")
    with pytest.raises(ProbeError, match="too large"):
        await probe(media_file, ffprobe=tool)


@posix_only
async def test_probe_does_not_block_the_loop(tmp_path: Path, media_file: Path) -> None:
    tool = fake_ffprobe(tmp_path, f"time.sleep(0.5)\nprint({GOOD_DOC!r})")
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    await probe(media_file, ffprobe=tool)
    task.cancel()
    assert ticks >= 10


@posix_only
async def test_concurrent_probes(tmp_path: Path, media_file: Path) -> None:
    tool = fake_ffprobe(tmp_path, f"time.sleep(0.3)\nprint({GOOD_DOC!r})")
    started = time.monotonic()
    results = await asyncio.gather(*(probe(media_file, ffprobe=tool) for _ in range(8)))
    assert len({r.size for r in results}) == 1
    assert time.monotonic() - started < 2.0


# ---- running the real ffprobe ---------------------------------------------------------------

real = pytest.mark.skipif(
    shutil.which("ffprobe") is None or not MEDIA_DIR.is_dir(), reason="needs ffprobe and fixtures"
)


@real
@pytest.mark.parametrize("name", sorted(p.stem for p in FIXTURE_DIR.glob("*.json")))
async def test_real_ffprobe_agrees_with_the_committed_json(name: str) -> None:
    candidates = [p for p in MEDIA_DIR.glob(f"{name}.*") if ".partial." not in p.name]
    if not candidates:
        pytest.skip(f"fixture media {name} not generated")
    media = candidates[0]
    live = await probe(media)
    document = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    from_json = parse_probe(document, media, size=media.stat().st_size)
    assert live.faststart in (None, True, False)
    assert live.__class__ is MediaInfo
    from dataclasses import replace

    assert replace(live, faststart=None) == from_json


@real
async def test_real_faststart_flags() -> None:
    if not (MEDIA_DIR / "container_mp4_moov_end.mp4").exists():
        pytest.skip("fixtures not generated")
    assert (await probe(MEDIA_DIR / "container_mp4_faststart.mp4")).faststart is True
    assert (await probe(MEDIA_DIR / "container_mp4_moov_end.mp4")).faststart is False
    assert (await probe(MEDIA_DIR / "container_mkv.mkv")).faststart is None


@real
async def test_real_ffprobe_with_awkward_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = MEDIA_DIR / "container_mkv.mkv"
    if not source.exists():
        pytest.skip("fixtures not generated")
    monkeypatch.chdir(tmp_path)
    for name in ("-i.mkv", "concat:x|y.mkv", "http:movie.mkv", "pipe:0.mkv", "sp ace ;&$(x).mkv",
                 "ünï côdé 映画.mkv"):  # fmt: skip
        shutil.copy(source, tmp_path / name)
        info = await probe(Path(name))  # relative path
        assert info.container == "matroska" and info.path == Path(name), name


@real
async def test_real_ffprobe_not_media_and_empty_files(tmp_path: Path) -> None:
    text = tmp_path / "notes.mkv"
    text.write_text("hello\n" * 100, encoding="utf-8")
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    for path in (text, empty):
        with pytest.raises(ProbeError):
            await probe(path)


@real
async def test_real_ffprobe_cannot_be_made_to_open_other_files_or_sockets(tmp_path: Path) -> None:
    """A playlist inside the media must not make ffprobe connect anywhere."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(0.5)
    port = server.getsockname()[1]
    playlist = tmp_path / "list.m3u8"
    playlist.write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\n"
        f"http://127.0.0.1:{port}/seg.ts\n#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    try:
        with pytest.raises(ProbeError):
            await probe(playlist, timeout_s=10)
        with pytest.raises(TimeoutError):
            server.accept()  # nobody connected
    finally:
        server.close()


@real
async def test_real_probe_of_a_symlink_and_a_special_name(tmp_path: Path) -> None:
    source = MEDIA_DIR / "container_mkv.mkv"
    if not source.exists():
        pytest.skip("fixtures not generated")
    link = tmp_path / "link.mkv"
    link.symlink_to(source)
    assert (await probe(link)).container == "matroska"


def test_chapter_text_times_win_over_ticks_and_bad_text_falls_back_to_ticks() -> None:
    document = doc(vid(0), aud())
    document["chapters"] = [
        {"time_base": "1/1000", "start": 5000, "end": 9000, "start_time": "1.0", "end_time": "2.0"},
        {"time_base": "1/1000", "start": 5000, "end": 9000, "start_time": "N/A", "end_time": "N/A"},
    ]
    assert [(c.start, c.end) for c in parse(document).chapters] == [(1.0, 2.0), (5.0, 9.0)]


def test_non_ascii_digits_are_not_numbers() -> None:
    document = doc(
        vid(
            0,
            width="\u0661\u0662\u0663",
            level="\uff14\uff11",
            avg_frame_rate="\u0662\u0664/\u0661",
        ),
        aud(),
        duration="\u0661\u0662\u0663",
    )
    info = parse(document)
    assert info.video[0].width == 0 and info.video[0].level is None
    assert info.video[0].fps is None and info.duration is None


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="no ffmpeg")
def test_real_mkv_with_png_video_stream_plays_the_film(tmp_path: Path) -> None:
    out = tmp_path / "film_with_png.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24:d=1",
            "-f", "lavfi", "-i", "color=c=red:size=2000x2000:d=1",
            "-map", "0:v", "-map", "1:v", "-c:v:0", "libx264", "-c:v:1", "png", "-frames:v", "24",
            str(out),
        ],
        check=True,
        timeout=60,
    )  # fmt: skip
    info = asyncio.run(probe(out))
    assert [v.codec for v in info.video] == ["h264", "png"] or info.video[0].codec == "h264"
    result = plan(info, GEN1_2)
    film = next(v for v in info.video if v.codec == "h264")
    assert result.video_index == film.index


# ----------------------------------------------------------------------
# M1.2 tester round: independent expectations and attempts to break M1.2.
#
# Expectations here are written from the raw ffprobe JSON and from first principles, not from the
# developer's tables or helpers.

FIXTURES = Path(__file__).parent / "fixtures" / "ffprobe"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe not installed")


def raw(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


# ---------------------------------------------------------------------------------------------
# M1.2.1: live ffprobe against files the fixtures do not cover
# ---------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def odd_media(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not installed")
    root = tmp_path_factory.mktemp("odd_media")

    def ff(*args: str) -> None:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", *args], cwd=root, check=True, stdin=subprocess.DEVNULL
        )

    ff("-f", "lavfi", "-i", "testsrc=s=160x90:d=3:r=10", "-f", "lavfi", "-i", "sine=d=3",
       "-c:v", "libx264", "-c:a", "aac", "base.mp4")  # fmt: skip
    ff("-f", "lavfi", "-i", "testsrc=s=64x64:d=1:r=1", "-frames:v", "1", "cover.png")
    ff("-i", "base.mp4", "-i", "cover.png", "-map", "0", "-map", "1", "-c", "copy",
       "-disposition:v:1", "attached_pic", "cover.mp4")  # fmt: skip
    ff("-f", "lavfi", "-i", "sine=d=2", "-i", "cover.png", "-map", "0", "-map", "1",
       "-c:a", "libmp3lame", "-c:v", "png", "cover.mp3")  # fmt: skip
    ff("-f", "lavfi", "-i", "sine=d=2", "-c:a", "flac", "audio_only.flac")
    (root / "meta.txt").write_text(
        ";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=one\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=3000\ntitle=two\n"
    )
    ff("-i", "base.mp4", "-i", "meta.txt", "-map_metadata", "1", "-c", "copy", "chap.mkv")
    ff("-f", "lavfi", "-i", "testsrc=s=160x90:d=2:r=10", "-f", "lavfi", "-i", "sine=d=2",
       "-f", "lavfi", "-i", "sine=f=880:d=2", "-map", "0", "-map", "1", "-map", "2",
       "-c:v", "libx264", "-c:a", "aac", "-metadata:s:a:0", "language=eng",
       "-metadata:s:a:1", "language=jpn", "-disposition:a:1", "default", "multi.mkv")  # fmt: skip
    ff("-i", "base.mp4", "-c", "copy", "-f", "mov", "clip.mov")
    ff("-i", "base.mp4", "-c", "copy", "-movflags", "+faststart", "fast.mp4")
    return root


@needs_ffmpeg
async def test_cover_art_is_not_a_video_stream_live(odd_media: Path) -> None:
    mp4 = await probe(odd_media / "cover.mp4")
    assert [v.codec for v in mp4.video] == ["h264"]
    mp3 = await probe(odd_media / "cover.mp3")
    assert mp3.video == ()
    assert [a.codec for a in mp3.audio] == ["mp3"]


@needs_ffmpeg
async def test_audio_only_chapters_multi_audio_and_mov(odd_media: Path) -> None:
    flac = await probe(odd_media / "audio_only.flac")
    assert (
        flac.video == () and len(flac.audio) == 1 and flac.duration == pytest.approx(2.0, abs=0.1)
    )
    chap = await probe(odd_media / "chap.mkv")
    assert [(c.start, c.end, c.title) for c in chap.chapters] == [
        (0.0, 1.0, "one"),
        (1.0, 3.0, "two"),
    ]
    multi = await probe(odd_media / "multi.mkv")
    assert [(a.language, a.default) for a in multi.audio] == [("eng", False), ("jpn", True)]
    mov = await probe(odd_media / "clip.mov")
    assert mov.container == "mov"
    assert mov.faststart is False  # ffmpeg writes moov at the end unless -movflags +faststart


@needs_ffmpeg
async def test_faststart_changes_with_movflags(odd_media: Path) -> None:
    assert (await probe(odd_media / "fast.mp4")).faststart is True
    assert (await probe(odd_media / "base.mp4")).faststart is False


@needs_ffmpeg
@posix_only
@pytest.mark.parametrize(
    "name",
    [
        "-leading.mp4",
        "new\nline.mp4",
        "quo'te\"d.mp4",
        "concat:x.mp4",
        "http:evil.mp4",
        "pipe:0",
        "file:x.mp4",
        "x.mp4|y",
        "ünï çödé 日本語.mp4",
        "sp ace.mp4",
    ],
)
async def test_hostile_file_names_are_files_not_protocols(
    odd_media: Path, tmp_path: Path, name: str
) -> None:
    target = tmp_path / name
    shutil.copy(odd_media / "base.mp4", target)
    info = await probe(target)
    assert len(info.video) == 1 and len(info.audio) == 1


@needs_ffmpeg
@posix_only
async def test_relative_path_starting_with_dash(
    odd_media: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.copy(odd_media / "base.mp4", tmp_path / "-rel.mp4")
    monkeypatch.chdir(tmp_path)
    assert len((await probe(Path("-rel.mp4"))).video) == 1


@posix_only
async def test_fifo_directory_and_dangling_symlink_fail_fast(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.mkv"
    os.mkfifo(fifo)
    (tmp_path / "dir.mp4").mkdir()
    (tmp_path / "dangling.mp4").symlink_to(tmp_path / "nowhere")
    (tmp_path / "linkfifo.mkv").symlink_to(fifo)
    for name, error in [
        ("pipe.mkv", MediaReadError),
        ("dir.mp4", MediaReadError),
        ("linkfifo.mkv", MediaReadError),
        ("dangling.mp4", MediaNotFoundError),
        ("missing.mp4", MediaNotFoundError),
    ]:
        with pytest.raises(error):
            await asyncio.wait_for(probe(tmp_path / name, timeout_s=2), 5)


@needs_ffmpeg
@pytest.mark.parametrize("content", [b"", b"hello world\n", os.urandom(4096)])
async def test_non_media_content_is_a_probe_error(tmp_path: Path, content: bytes) -> None:
    target = tmp_path / "junk.mkv"
    target.write_bytes(content)
    with pytest.raises(ProbeError) as caught:
        await probe(target)
    assert str(tmp_path) not in str(caught.value)


@needs_ffmpeg
@posix_only
async def test_cancel_at_many_points_and_concurrency_leave_nothing(odd_media: Path) -> None:
    clip = odd_media / "base.mp4"
    delays = [0, 0.0005, 0.002, 0.005, 0.01, 0.02]
    for i in range(60):
        task = asyncio.ensure_future(probe(clip))
        await asyncio.sleep(delays[i % len(delays)])
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    for i in range(20):
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(probe(clip), 0.001 + (i % 5) * 0.004)
    results = await asyncio.gather(*[probe(clip) for _ in range(60)])
    assert all(len(r.video) == 1 for r in results)
    await asyncio.sleep(0.2)
    me = os.getpid()
    done = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: subprocess.run(
            ["ps", "-o", "pid,stat,cmd", "--ppid", str(me)], capture_output=True, text=True
        ),
    )
    ps = done.stdout.splitlines()[1:]
    assert not [line for line in ps if "ffprobe" in line], ps


@posix_only
async def test_probe_timeout_reaps_grandchildren_and_is_fast(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild.pid"
    script = tmp_path / "ffprobe"
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {marker}\nsleep 300\n")
    script.chmod(0o755)
    target = tmp_path / "x.mkv"
    target.write_bytes(b"x")
    from chromecastplaylist.core.errors import ProbeTimeoutError

    with pytest.raises(ProbeTimeoutError):
        await asyncio.wait_for(probe(target, ffprobe=str(script), timeout_s=0.5), 5)
    pid = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail("grandchild survived the timeout")


@posix_only
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("exit 0", ProbeError),
        ("printf '\\377\\376'", ProbeError),
        ("echo '\"just a string\"'", ProbeError),
        ("echo '[1,2,3]'", ProbeError),
        ('echo \'{"streams":[],"format":{}}\'', Exception),  # no media streams
        ("echo '{' ; exit 3", ProbeError),
    ],
)
async def test_hostile_ffprobe_output_is_a_typed_error(
    tmp_path: Path, body: str, expected: type[Exception]
) -> None:
    script = tmp_path / "ffprobe"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    target = tmp_path / "x.mkv"
    target.write_bytes(b"x")
    with pytest.raises(expected) as caught:
        await probe(target, ffprobe=str(script))
    assert getattr(caught.value, "code", None), "errors carry a stable code"


def _stream(**fields: object) -> dict:
    base = {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 640, "height": 360}
    return {
        "streams": [{**base, **fields}],
        "format": {"format_name": "matroska,webm", "duration": "1.0"},
    }


@pytest.mark.parametrize(
    ("fields", "check"),
    [
        ({"pix_fmt": "yuv420p12le"}, lambda v: v.bit_depth == 12),
        ({"pix_fmt": "p010le"}, lambda v: v.bit_depth == 10),
        ({"pix_fmt": "nv12"}, lambda v: v.bit_depth == 8),
        ({"pix_fmt": "yuv420p", "bits_per_raw_sample": "10"}, lambda v: v.bit_depth == 10),
        (
            {"color_transfer": "arib-std-b67"},
            lambda v: v.hdr is HdrFormat.HLG,
        ),
        (
            {
                "color_transfer": "smpte2084",
                "side_data_list": [{"side_data_type": "DOVI configuration record"}],
            },
            lambda v: v.hdr is HdrFormat.DOLBY_VISION,
        ),
        ({"avg_frame_rate": "0/0", "r_frame_rate": "25/1"}, lambda v: v.fps == 25.0),
        ({"avg_frame_rate": "30000/1001"}, lambda v: abs(v.fps - 29.97) < 0.01),
        ({"avg_frame_rate": "1000000000/1", "r_frame_rate": "0/0"}, lambda v: v.fps is None),
        ({"level": "-99"}, lambda v: v.level <= 0),
        ({"width": -5, "height": "abc"}, lambda v: (v.width, v.height) == (0, 0)),
        ({"width": 10**400}, lambda v: v.width == 0),
        ({"width": float("nan")}, lambda v: v.width == 0),
        ({"tags": [1, 2]}, lambda v: True),
        ({"side_data_list": "oops"}, lambda v: v.hdr is HdrFormat.NONE),
    ],
)
def test_hostile_or_unusual_stream_fields_never_raise(fields: dict, check) -> None:
    info = parse_probe(_stream(**fields), Path("/x.mkv"))
    assert check(info.video[0])


def test_json_nan_tokens_survive_the_full_path() -> None:
    text = (
        '{"streams":[{"index":0,"codec_type":"video","width":NaN,"height":Infinity,'
        '"avg_frame_rate":"24/1"}],"format":{"duration":NaN,"size":-Infinity}}'
    )
    info = parse_probe(json.loads(text), Path("/x.mkv"))
    assert info.duration is None and info.size == 0 and info.video[0].width == 0


# ----------------------------------------------------------------------
# M1.3.6 to M1.3.8: the three M1.2 follow-ups (tester handoff 032: T-1, O-1, O-2).


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


# --- M1.3.6 (T-1) ----------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("depth", [1000, 200_000])
async def test_deeply_nested_ffprobe_output_is_a_probe_error(tmp_path: Path, depth: int) -> None:
    script = _script(tmp_path / "ffprobe", f"print('[' * {depth})\n")
    target = tmp_path / "x.mkv"
    target.write_bytes(b"x")
    with pytest.raises(ProbeError) as raised:
        await probe(target, ffprobe=script)
    assert raised.value.code == "probe_failed"


@posix_only
async def test_deeply_nested_objects_are_a_probe_error(tmp_path: Path) -> None:
    script = _script(tmp_path / "ffprobe", "print('{\"a\":' * 100000 + '1' + '}' * 100000)\n")
    target = tmp_path / "x.mkv"
    target.write_bytes(b"x")
    with pytest.raises(ProbeError):
        await probe(target, ffprobe=script)


# --- M1.3.7 (O-1) ----------------------------------------------------------------------------


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
async def test_unreadable_file_is_media_unreadable(tmp_path: Path) -> None:
    target = tmp_path / "locked.mkv"
    target.write_bytes(b"x" * 100)
    target.chmod(0)
    try:
        with pytest.raises(MediaReadError) as raised:
            await probe(target, ffprobe="ffprobe-that-must-not-run")
    finally:
        target.chmod(0o644)
    assert raised.value.code == "media_unreadable"
    assert str(tmp_path) not in str(raised.value)
