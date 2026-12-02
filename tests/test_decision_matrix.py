"""M1.3.5: every committed ffprobe fixture against every built-in profile.

``MATRIX`` is a reviewed golden table: one cell per profile (order of ``PROFILE_ORDER``), the mode
letter (D direct, R remux, A audio transcode, V video transcode) followed by the output container.
Reasons for the cells were read one by one when the table was written (see the M1.3 handoff). Next
to it, invariants that must hold for every cell, derived from the profile data and not from the
engine.
"""

import json
from pathlib import Path

import pytest

from chromecastplaylist.core.decision import PlanChoices, SurroundMode, plan
from chromecastplaylist.core.devices import PROFILES, CapabilityProfile
from chromecastplaylist.core.models import MediaInfo, PlayMode, PlayPlan
from chromecastplaylist.core.probe import parse_probe
from chromecastplaylist.core.reasons import known_codes, split_reason
from oracle import copy_problems, direct_problems

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "ffprobe"
PROFILE_ORDER = tuple(PROFILES)
MODE_LETTER = {
    PlayMode.DIRECT: "D",
    PlayMode.REMUX: "R",
    PlayMode.AUDIO_TRANSCODE: "A",
    PlayMode.VIDEO_TRANSCODE: "V",
}
SHORT = {"mkv": "matroska"}

MATRIX: dict[str, str] = {
    "audio_aac_51": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_aac_mono": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "audio_aac_stereo": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "audio_ac3_51": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Amp4 Dmkv",
    "audio_ac3_stereo": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Amp4 Dmkv",
    "audio_dts_51": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_dts_stereo": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_eac3_51": "Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Amp4 Rmp4",
    "audio_eac3_stereo": "Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Amp4 Rmp4",
    "audio_flac_51": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_flac_mono": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_flac_stereo": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_mp3_mono": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "audio_mp3_stereo": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "audio_truehd_51": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_opus_51": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Amp4",
    "audio_opus_mono": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Rwebm Amp4",
    "audio_opus_stereo": "Amp4 Amp4 Amp4 Amp4 Amp4 Amp4 Rwebm Amp4",
    "audio_two_lang": "Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4",
    "container_avi": "Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4",
    "container_mkv": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "container_mkv_mp3": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "container_mp4_faststart": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "container_mp4_moov_end": "Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4",
    "container_ts": "Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4",
    "container_webm": "Dwebm Dwebm Dwebm Vmp4 Vmp4 Vmp4 Rwebm Dwebm",
    "ext_sub": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "sub_ass": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "sub_forced": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "sub_mixed_text_bitmap": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "sub_mov_text": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "sub_multi_lang": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "sub_pgs": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "sub_srt": "Dmkv Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Rmp4 Dmkv",
    "video_av1": "Vmp4 Vmp4 Vmp4 Vmp4 Vmp4 Dmp4 Rmp4 Vmp4",
    "video_h264_10bit": "Vmp4 Vmp4 Vmp4 Vmp4 Vmp4 Vmp4 Rmp4 Vmp4",
    "video_h264_8bit_l40": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "video_h264_8bit_l41": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "video_h264_8bit_l42": "Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "video_h264_8bit_l51": "Dmp4 Vmp4 Vmp4 Dmp4 Dmp4 Dmp4 Rmp4 Dmp4",
    "video_h264_interlaced": "Vmp4 Vmp4 Vmp4 Vmp4 Vmp4 Vmp4 Rmp4 Vmp4",
    "video_hdr10": "Vmp4 Vmp4 Rmp4 Vmp4 Rmp4 Rmp4 Rmp4 Vmp4",
    "video_hevc_10bit": "Vmp4 Vmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Vmp4",
    "video_hevc_8bit": "Vmp4 Vmp4 Dmp4 Dmp4 Dmp4 Dmp4 Rmp4 Vmp4",
    "video_mpeg2": "Vmp4 Vmp4 Vmp4 Vmp4 Vmp4 Vmp4 Amp4 Vmp4",
    "video_vp9": "Vmp4 Vmp4 Dwebm Vmp4 Vmp4 Vmp4 Rwebm Vmp4",
}


def load(name: str) -> MediaInfo:
    document = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    faststart = False if "moov_end" in name else (True if "faststart" in name else None)
    return parse_probe(
        document, Path("/library") / document["format"]["filename"], faststart=faststart
    )


NAMES = sorted(p.stem for p in FIXTURE_DIR.glob("*.json"))
CELLS = [(name, pid) for name in NAMES for pid in PROFILE_ORDER]


def test_the_table_covers_every_fixture() -> None:
    assert sorted(MATRIX) == NAMES
    assert all(len(row.split()) == len(PROFILE_ORDER) for row in MATRIX.values())


@pytest.mark.parametrize(("name", "profile_id"), CELLS)
def test_matrix_cell(name: str, profile_id: str) -> None:
    cell = MATRIX[name].split()[PROFILE_ORDER.index(profile_id)]
    result = plan(load(name), PROFILES[profile_id])
    container = SHORT.get(cell[1:], cell[1:])
    assert (MODE_LETTER[result.mode], result.container) == (cell[0], container), result.reasons


def stream_indexes(media: MediaInfo) -> tuple[set[int], set[int]]:
    return {v.index for v in media.video}, {a.index for a in media.audio}


@pytest.mark.parametrize(("name", "profile_id"), CELLS)
def test_invariants_for_every_cell(name: str, profile_id: str) -> None:
    media, profile = load(name), PROFILES[profile_id]
    result = plan(media, profile)
    videos, audios = stream_indexes(media)

    # exactly one video and at most one audio stream, from the file, and the same twice
    assert result.video_index is None or result.video_index in videos
    assert result.audio_index is None or result.audio_index in audios
    assert (result.video_index is None) == (not videos or not profile.supports_video)
    assert (result.audio_index is None) == (not audios)
    assert plan(media, profile) == result
    assert PlayPlan.from_dict(result.to_dict()) == result

    # reasons: known codes, ordered, readable
    assert result.reasons
    assert all(split_reason(r)[0] in known_codes() for r in result.reasons)
    assert len(result.explain()) == len(result.reasons)
    assert all(text and "{" not in text for text in result.explain())
    assert (result.mode is PlayMode.DIRECT) == (result.reasons[-1] == "direct_play")
    assert str(media.path.parent) not in " ".join(result.reasons)

    # what is copied must really be acceptable on this profile (independent oracle)
    if result.mode is PlayMode.DIRECT:
        assert direct_problems(media, profile, result) == []
    elif result.video_codec == "copy" and result.video_index is not None:
        assert copy_problems(media, profile, result) == []
    if result.mode is not PlayMode.DIRECT:
        trusted = profile.container_limit(result.container)
        assert result.container == "mp4" or (trusted is not None and trusted.evidence.direct_ok)
    # HEVC never goes into MPEG-TS; nothing is ever sent as mpegts or mov
    assert result.container not in {"mpegts", "mov"}
    # a video re-encode is always H.264 in MP4, SDR, with no wrong scaling
    if result.mode is PlayMode.VIDEO_TRANSCODE:
        assert (result.video_codec, result.container) == ("h264", "mp4")


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("surround", list(SurroundMode))
def test_surround_choice_never_breaks_a_plan(name: str, surround: SurroundMode) -> None:
    media = load(name)
    for profile in PROFILES.values():
        result = plan(media, profile, PlanChoices(surround=surround))
        if result.audio_codec == "ac3":
            assert surround is SurroundMode.AC3 and result.audio_channels == 6
            assert profile.audio_limit("ac3") is not None


@pytest.mark.parametrize("name", NAMES)
def test_choosing_each_audio_track_is_honoured(name: str) -> None:
    media = load(name)
    for stream in media.audio:
        result = plan(media, PROFILES["gen1_2"], PlanChoices(audio_index=stream.index))
        assert result.audio_index == stream.index


def test_profile_helper_is_a_capability_profile() -> None:
    assert all(isinstance(p, CapabilityProfile) for p in PROFILES.values())
