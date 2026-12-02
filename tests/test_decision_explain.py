"""M1.3.4: ``PlayPlan.explain()`` and the reason catalog (exact sentences for 16 distinct cases)."""

import pytest

from chromecastplaylist.core.decision import PlanChoices, SurroundMode, plan
from chromecastplaylist.core.devices import (
    AUDIO_ONLY,
    GEN1_2,
    GEN3,
    GOOGLE_TV_HD,
    ULTRA,
)
from chromecastplaylist.core.models import COPY, HdrFormat, PlayMode, PlayPlan
from chromecastplaylist.core.reasons import (
    explain_reasons,
    known_codes,
    make_reason,
    reason_text,
    split_reason,
)
from decision_helpers import audio, media, subtitle, vid, video

HDR_VIDEO = video(
    "hevc", 3840, 2160, 24, profile="Main 10", level=153, bit_depth=10, hdr=HdrFormat.HDR10
)
PGS = (subtitle(2, "hdmv_pgs_subtitle", is_text=False),)

CASES = {
    "direct": (
        media(),
        GEN1_2,
        None,
        ("The device plays this file as it is: video, audio and container are all accepted.",),
    ),
    "mkv_on_ultra": (
        media("matroska"),
        ULTRA,
        None,
        (
            "Playing the Matroska container directly on this device is not confirmed; the "
            "streams are copied into a container that is.",
        ),
    ),
    "mov": (
        media("mov"),
        GEN1_2,
        None,
        ("QuickTime (.mov) files are not sent as they are; the streams are copied into MP4.",),
    ),
    "moov_at_end": (
        media(faststart=False),
        GEN1_2,
        None,
        (
            "The MP4 index is at the end of the file, which makes playback start slowly; the "
            "file is rewritten with the index first.",
        ),
    ),
    "dts_51": (
        media(audios=(audio("dts", 6),)),
        GEN1_2,
        None,
        ("The device cannot decode DTS audio.", "The audio is converted to stereo AAC."),
    ),
    "dts_51_ac3": (
        media(audios=(audio("dts", 6),)),
        GEN1_2,
        PlanChoices(surround=SurroundMode.AC3),
        (
            "The device cannot decode DTS audio.",
            "The surround audio is converted to AC-3 5.1 (the TV or receiver decodes it).",
        ),
    ),
    "hevc_on_gen1": (
        media(videos=(video("hevc", profile="Main", level=153),)),
        GEN1_2,
        None,
        ("The device cannot decode HEVC video.",),
    ),
    "ten_bit": (
        media(videos=(vid(1920, 1080, 24, profile="High 10", bit_depth=10),)),
        GEN1_2,
        None,
        (
            "The device does not accept the video profile High 10.",
            "The device cannot decode 10-bit video.",
        ),
    ),
    "interlaced": (
        media(videos=(vid(640, 360, 12, interlaced=True),)),
        GEN1_2,
        None,
        ("The video is interlaced and shows combing on the device; it is deinterlaced.",),
    ),
    "fps_60": (
        media(videos=(vid(1920, 1080, 60),)),
        GEN1_2,
        None,
        ("The frame rate of 60 fps is higher than the device plays smoothly.",),
    ),
    "assumed_tier": (
        media(videos=(vid(1920, 1080, 60),)),
        GOOGLE_TV_HD,
        None,
        (
            "Playing 1920x1080@60 on this device is assumed, not confirmed, so it is converted "
            "to a size and rate that are known to work.",
        ),
    ),
    "too_large": (
        media(videos=(vid(3840, 2160, 30),)),
        GEN1_2,
        None,
        ("The video size 3840x2160 is larger than the device accepts.",),
    ),
    "hdr_to_sdr": (
        media(videos=(HDR_VIDEO,)),
        GOOGLE_TV_HD,
        None,
        (
            "The video size 3840x2160 is larger than the device accepts.",
            "The device or its profile cannot show HDR10; the picture is tone-mapped to "
            "standard dynamic range.",
        ),
    ),
    "level": (
        media(videos=(vid(1920, 1080, 30, level=52),)),
        GEN3,
        None,
        ("The video level 5.2 is higher than the device accepts.",),
    ),
    "burn_in": (
        media(subtitles=PGS),
        GEN1_2,
        PlanChoices(burn_subtitle_index=2),
        ("Subtitles are burned into the picture, which needs the video to be re-encoded.",),
    ),
    "speaker": (
        media(),
        AUDIO_ONLY,
        None,
        ("This device cannot show video; only the audio is sent.",),
    ),
    "second_audio": (
        media(audios=(audio(index=1), audio(index=2, default=False))),
        GEN1_2,
        PlanChoices(audio_index=7),
        (
            "The chosen audio track is not in this file; the default track is used.",
            "The file has more than one video or audio stream; only the selected ones are "
            "sent, so the file is rewritten.",
        ),
    ),
}


@pytest.mark.parametrize("case", list(CASES))
def test_explain_gives_the_exact_sentences_in_order(case: str) -> None:
    info, profile, choices, expected = CASES[case]
    assert plan(info, profile, choices).explain() == expected


def test_there_are_at_least_ten_distinct_explanations() -> None:
    assert len({text for *_, expected in CASES.values() for text in expected}) >= 10


def test_every_catalog_code_has_a_sentence_and_the_argument_is_used() -> None:
    for code in sorted(known_codes()):
        bare = reason_text(code)
        assert bare and not bare.startswith("Reason:"), code
        with_argument = reason_text(f"{code}:zz9")
        assert "{" not in with_argument
    assert "HEVC" in reason_text("video_codec_unsupported:hevc")


def test_unknown_codes_still_explain_themselves() -> None:
    assert reason_text("brand_new_code:x") == "Reason: brand_new_code:x"
    assert reason_text("") == "Reason not recorded."


def test_make_reason_cleans_the_argument() -> None:
    assert make_reason("a") == "a"
    assert make_reason("a", None) == "a"
    assert make_reason("a", 10) == "a:10"
    assert make_reason("a", "High 10") == "a:High 10"
    hostile = "x{}\n<script>alert(1)</script>/etc/passwd:\\\x00" + "y" * 200
    cleaned = make_reason("a", hostile)
    code, argument = split_reason(cleaned)
    assert code == "a"
    assert len(argument) <= 40
    assert not set(argument) & set("{}<>\n\\:\x00'\"")
    assert make_reason("a", "{}<>") == "a"  # nothing left: no empty argument


def test_split_reason_keeps_everything_after_the_first_colon() -> None:
    assert split_reason("code:a:b") == ("code", "a:b")
    assert split_reason("code") == ("code", "")


def test_a_hostile_file_cannot_put_markup_into_explain() -> None:
    nasty = video(profile="<img src=x onerror=alert(1)>{0}")
    result = plan(media(videos=(nasty,)), GEN1_2)
    text = " ".join(result.explain())
    assert "<" not in text and "{" not in text and ">" not in text


def test_explain_on_a_hand_built_plan_and_from_dict() -> None:
    built = PlayPlan(PlayMode.REMUX, "mp4", 0, 1, reasons=("mp4_moov_at_end", "something_new:7"))
    assert built.explain() == (reason_text("mp4_moov_at_end"), "Reason: something_new:7")
    assert PlayPlan.from_dict(built.to_dict()).explain() == built.explain()
    assert PlayPlan(PlayMode.DIRECT, "mp4", 0, 1).explain() == ()
    assert explain_reasons(()) == ()
    assert built.video_codec == COPY
