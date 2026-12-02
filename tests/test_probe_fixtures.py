"""M1.2.2: the parser against every committed ffprobe JSON in ``tests/fixtures/ffprobe/``."""

import json
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core.models import HdrFormat, MediaInfo
from chromecastplaylist.core.probe import parse_probe

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "ffprobe"
NAMES = sorted(p.stem for p in FIXTURE_DIR.glob("*.json"))


def load(name: str) -> tuple[dict[str, Any], MediaInfo]:
    document = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    media = Path("/library") / document["format"]["filename"]
    return document, parse_probe(document, media)


# (codec, profile, level, bit_depth, interlaced, hdr, fps)
def video(
    codec: str = "h264",
    profile: str | None = "High",
    level: int | None = 41,
    depth: int = 8,
    interlaced: bool = False,
    hdr: HdrFormat = HdrFormat.NONE,
    fps: float = 24.0,
) -> tuple[Any, ...]:
    return (codec, profile, level, depth, interlaced, hdr, fps)


# ---- video and container fixtures: name -> (container, video) ------------------------------

VIDEO_CASES: dict[str, tuple[str, tuple[Any, ...]]] = {
    "container_avi": ("avi", video()),
    "container_mkv": ("matroska", video()),
    "container_mkv_mp3": ("matroska", video()),
    "container_mp4_faststart": ("mp4", video()),
    "container_mp4_moov_end": ("mp4", video()),
    "container_ts": ("mpegts", video()),
    "container_webm": ("webm", video("vp8", "0", -99)),
    "ext_sub": ("mp4", video()),
    "video_av1": ("mp4", video("av1", "Main", 1)),
    "video_h264_10bit": ("mp4", video(profile="High 10", depth=10)),
    "video_h264_8bit_l40": ("mp4", video(level=40)),
    "video_h264_8bit_l41": ("mp4", video(level=41)),
    "video_h264_8bit_l42": ("mp4", video(level=42)),
    "video_h264_8bit_l51": ("mp4", video(level=51)),
    "video_h264_interlaced": ("mp4", video(level=22, interlaced=True, fps=12.0)),
    "video_hdr10": ("matroska", video("hevc", "Main 10", 63, 10, hdr=HdrFormat.HDR10)),
    "video_hevc_10bit": ("mp4", video("hevc", "Main 10", 63, 10)),
    "video_hevc_8bit": ("mp4", video("hevc", "Main", 63)),
    "video_mpeg2": ("mpeg", video("mpeg2video", "Main", 8)),
    "video_vp9": ("webm", video("vp9", "Profile 0", -99)),
}

# ---- audio fixtures: name -> (container, codec, channels, layout, profile, language, default)

AUDIO_CASES: dict[str, tuple[Any, ...]] = {
    "audio_aac_51": ("mp4", "aac", 6, "5.1", "LC", "und", True),
    "audio_aac_mono": ("mp4", "aac", 1, "mono", "LC", "und", True),
    "audio_aac_stereo": ("mp4", "aac", 2, "stereo", "LC", "und", True),
    "audio_ac3_51": ("matroska", "ac3", 6, "5.1(side)", None, None, False),
    "audio_ac3_stereo": ("matroska", "ac3", 2, "stereo", None, None, False),
    "audio_dts_51": ("matroska", "dts", 6, "5.1(side)", "DTS", None, False),
    "audio_dts_stereo": ("matroska", "dts", 2, "stereo", "DTS", None, False),
    "audio_eac3_51": ("matroska", "eac3", 6, "5.1(side)", None, None, False),
    "audio_eac3_stereo": ("matroska", "eac3", 2, "stereo", None, None, False),
    "audio_truehd_51": ("matroska", "truehd", 6, "5.1(side)", None, None, False),
    "audio_flac_51": ("matroska", "flac", 6, "5.1", None, None, False),
    "audio_flac_mono": ("matroska", "flac", 1, "mono", None, None, False),
    "audio_flac_stereo": ("matroska", "flac", 2, "stereo", None, None, False),
    "audio_mp3_mono": ("mp4", "mp3", 1, "mono", None, "und", True),
    "audio_mp3_stereo": ("mp4", "mp3", 2, "stereo", None, "und", True),
    "audio_opus_51": ("matroska", "opus", 6, "5.1", None, None, False),
    "audio_opus_mono": ("matroska", "opus", 1, "mono", None, None, False),
    "audio_opus_stereo": ("matroska", "opus", 2, "stereo", None, None, False),
}

# ---- subtitle fixtures: name -> list of (index, codec, is_text, language, default, forced) ---

SUBTITLE_CASES: dict[str, list[tuple[Any, ...]]] = {
    "sub_ass": [(2, "ass", True, "eng", True, False)],
    "sub_srt": [(2, "subrip", True, "eng", True, False)],
    "sub_pgs": [(2, "hdmv_pgs_subtitle", False, "eng", True, False)],
    "sub_mov_text": [(2, "mov_text", True, "eng", True, False)],
    "sub_forced": [
        (2, "subrip", True, "eng", True, False),
        (3, "subrip", True, "eng", False, True),
        (4, "subrip", True, "fre", False, False),
    ],
    "sub_multi_lang": [
        (2, "subrip", True, "eng", True, False),
        (3, "subrip", True, "fre", False, False),
        (4, "subrip", True, "spa", False, False),
    ],
    "sub_mixed_text_bitmap": [
        (2, "subrip", True, "eng", True, False),
        (3, "ass", True, "eng", False, False),
        (4, "hdmv_pgs_subtitle", False, "eng", False, False),
    ],
}
SUBTITLE_CONTAINERS = {"sub_mov_text": "mp4"}  # every other subtitle fixture is Matroska

# ---- multi-audio fixtures (M2.7): name -> list of (index, codec, channels, language, default) ---

MULTI_AUDIO_CASES: dict[str, list[tuple[Any, ...]]] = {
    "audio_two_lang": [(1, "aac", 2, "eng", True), (2, "opus", 2, "fre", False)],
}


def test_every_committed_json_has_an_expectation() -> None:
    """Adding a fixture without saying what the parser must make of it fails here."""
    covered = set(VIDEO_CASES) | set(AUDIO_CASES) | set(SUBTITLE_CASES) | set(MULTI_AUDIO_CASES)
    assert set(NAMES) == covered


@pytest.mark.parametrize("name", NAMES)
def test_fixture_parses_with_sane_invariants(name: str) -> None:
    document, info = load(name)
    fmt = document["format"]
    assert info.size == int(fmt["size"])
    assert info.format_name == fmt["format_name"]
    assert info.duration == pytest.approx(float(fmt["duration"]))
    assert info.bit_rate == int(fmt["bit_rate"])
    assert len(info.video) == 1
    assert len(info.audio) == len(MULTI_AUDIO_CASES.get(name, [()]))
    indexes = [s.index for s in (*info.video, *info.audio, *info.subtitles)]
    assert len(indexes) == len(set(indexes))
    expected_indexes = {s["index"] for s in document["streams"]}
    assert set(indexes) == expected_indexes
    assert info.video[0].width > 0 and info.video[0].height > 0
    assert info.chapters == ()
    # the model accepts what the parser produced, and nothing is lost in a round trip
    assert MediaInfo.from_dict(json.loads(json.dumps(info.to_dict()))) == info


@pytest.mark.parametrize("name", sorted(VIDEO_CASES))
def test_video_and_container_fixtures(name: str) -> None:
    container, expected = VIDEO_CASES[name]
    _, info = load(name)
    stream = info.video[0]
    assert info.container == container
    assert (
        stream.codec,
        stream.profile,
        stream.level,
        stream.bit_depth,
        stream.interlaced,
        stream.hdr,
        stream.fps,
    ) == expected
    assert info.subtitles == ()


@pytest.mark.parametrize("name", sorted(AUDIO_CASES))
def test_audio_fixtures(name: str) -> None:
    container, codec, channels, layout, profile, language, default = AUDIO_CASES[name]
    _, info = load(name)
    stream = info.audio[0]
    assert info.container == container
    assert (stream.codec, stream.channels, stream.channel_layout, stream.profile) == (
        codec,
        channels,
        layout,
        profile,
    )
    assert (stream.language, stream.default) == (language, default)
    assert stream.sample_rate == 48000
    assert info.video[0].codec == "h264"
    assert info.video[0].bit_depth == 8 and not info.video[0].interlaced


@pytest.mark.parametrize("name", sorted(SUBTITLE_CASES))
def test_subtitle_fixtures(name: str) -> None:
    _, info = load(name)
    assert info.container == SUBTITLE_CONTAINERS.get(name, "matroska")
    got = [
        (s.index, s.codec, s.is_text, s.language, s.default, s.forced, s.hearing_impaired)
        for s in info.subtitles
    ]
    assert got == [(*row, False) for row in SUBTITLE_CASES[name]]


@pytest.mark.parametrize("name", sorted(MULTI_AUDIO_CASES))
def test_multi_audio_fixtures(name: str) -> None:
    _, info = load(name)
    got = [(a.index, a.codec, a.channels, a.language, a.default) for a in info.audio]
    assert got == MULTI_AUDIO_CASES[name]
    assert all(a.sample_rate == 48000 for a in info.audio)


def test_audio_bit_rates_come_from_the_stream_or_are_unknown() -> None:
    _, aac = load("audio_aac_stereo")
    _, flac = load("audio_flac_stereo")
    assert aac.audio[0].bit_rate == 128041
    assert flac.audio[0].bit_rate is None  # ffprobe gives none for FLAC in Matroska


def test_hdr10_is_found_from_the_transfer_function_only_on_that_fixture() -> None:
    for name in NAMES:
        _, info = load(name)
        wanted = HdrFormat.HDR10 if name == "video_hdr10" else HdrFormat.NONE
        assert info.video[0].hdr == wanted, name


def test_only_the_interlaced_fixture_is_interlaced() -> None:
    flagged = [n for n in NAMES if load(n)[1].video[0].interlaced]
    assert flagged == ["video_h264_interlaced"]


def test_faststart_is_not_set_by_the_pure_parser() -> None:
    _, info = load("container_mp4_faststart")
    assert info.faststart is None


def test_faststart_is_passed_through_for_mp4_only() -> None:
    document, _ = load("container_mp4_faststart")
    assert parse_probe(document, Path("a.mp4"), faststart=True).faststart is True
    mkv, _ = load("container_mkv")
    assert parse_probe(mkv, Path("a.mkv"), faststart=True).faststart is None


def test_webm_and_matroska_share_a_format_name_and_the_suffix_decides() -> None:
    document, info = load("container_webm")
    assert info.container == "webm"
    assert parse_probe(document, Path("/library/x.mkv")).container == "matroska"


# ----------------------------------------------------------------------
# M1.2 tester round: independent expectations and attempts to break M1.2.
#
# Expectations here are written from the raw ffprobe JSON and from first principles, not from the
# developer's tables or helpers.

FIXTURES = Path(__file__).parent / "fixtures" / "ffprobe"


def raw(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def parsed(name: str):
    return parse_probe(raw(name), Path("/media") / name)


# ---------------------------------------------------------------------------------------------
# M1.2.1 / M1.2.2: expectations derived from the raw JSON
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_stream_counts_and_indices_match_raw_json(path: Path) -> None:
    document = json.loads(path.read_text())
    info = parse_probe(document, Path("/m") / path.stem)
    by_type: dict[str, list[int]] = {"video": [], "audio": [], "subtitle": []}
    for stream in document["streams"]:
        if stream["codec_type"] in by_type and not stream["disposition"]["attached_pic"]:
            by_type[stream["codec_type"]].append(stream["index"])
    assert [v.index for v in info.video] == by_type["video"]
    assert [a.index for a in info.audio] == by_type["audio"]
    assert [s.index for s in info.subtitles] == by_type["subtitle"]
    assert info.duration == pytest.approx(float(document["format"]["duration"]))
    assert info.size == int(document["format"]["size"])


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_dispositions_and_language_match_raw_json(path: Path) -> None:
    document = json.loads(path.read_text())
    info = parse_probe(document, Path("/m") / path.stem)
    streams = {s["index"]: s for s in document["streams"]}
    for sub in info.subtitles:
        s = streams[sub.index]
        assert sub.default == bool(s["disposition"]["default"])
        assert sub.forced == bool(s["disposition"]["forced"])
        assert sub.language == s.get("tags", {}).get("language")
    for aud in info.audio:
        s = streams[aud.index]
        assert aud.default == bool(s["disposition"]["default"])
        assert aud.channels == s["channels"]
        assert aud.codec == s["codec_name"]
    for vid in info.video:
        s = streams[vid.index]
        assert (vid.width, vid.height) == (s["width"], s["height"])
        assert vid.codec == s["codec_name"]


def test_specific_video_facts_from_the_raw_json() -> None:
    ten = parsed("video_h264_10bit").video[0]
    assert (ten.profile, ten.level, ten.bit_depth, ten.pix_fmt) == (
        "High 10",
        41,
        10,
        "yuv420p10le",
    )
    hdr = parsed("video_hdr10").video[0]
    assert (hdr.codec, hdr.hdr, hdr.bit_depth) == ("hevc", HdrFormat.HDR10, 10)
    assert parsed("video_hevc_10bit").video[0].hdr is HdrFormat.NONE
    assert parsed("video_h264_interlaced").video[0].interlaced is True
    assert not any(
        parsed(n).video[0].interlaced for n in ("video_h264_8bit_l41", "video_hevc_8bit")
    )
    # No other fixture is HDR, and none is 10-bit except these three.
    for path in FIXTURES.glob("*.json"):
        info = parse_probe(json.loads(path.read_text()), Path("/m") / path.stem)
        for video in info.video:
            tenbit = "10" in (video.pix_fmt or "")
            assert (video.bit_depth == 10) == tenbit, path.stem
            assert (video.hdr is not HdrFormat.NONE) == (path.stem == "video_hdr10"), path.stem


def test_text_versus_bitmap_subtitles() -> None:
    assert [s.is_text for s in parsed("sub_pgs").subtitles] == [False]
    assert [(s.codec, s.is_text) for s in parsed("sub_mixed_text_bitmap").subtitles] == [
        ("subrip", True),
        ("ass", True),
        ("hdmv_pgs_subtitle", False),
    ]
    assert parsed("sub_mov_text").subtitles[0].is_text is True


def test_forced_fixture_has_exactly_one_forced_and_one_default() -> None:
    subs = parsed("sub_forced").subtitles
    assert [s.forced for s in subs] == [False, True, False]
    assert [s.default for s in subs] == [True, False, False]
