"""M1.3: the decision engine on synthetic files (one behaviour per test)."""

# ruff: noqa: E501 - the case table is one case per line

import os
import re
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import decision, reasons
from chromecastplaylist.core import devices as dev
from chromecastplaylist.core.decision import PlanChoices, SurroundMode, plan
from chromecastplaylist.core.devices import (
    AUDIO_ONLY,
    GEN1_2,
    GEN3,
    GOOGLE_TV_4K,
    GOOGLE_TV_HD,
    GOOGLE_TV_STREAMER,
    GROUP,
    PROFILES,
    ULTRA,
    AudioLimit,
    CapabilityProfile,
    ContainerLimit,
    Evidence,
    VideoLimit,
    group_profile,
)
from chromecastplaylist.core.errors import (
    InterfaceOverrideError,
    LocalAddressError,
    NoFreePortError,
    NoRouteError,
    PlanError,
    PortRangeError,
)
from chromecastplaylist.core.models import HdrFormat, MediaInfo, PlayMode, PlayPlan
from chromecastplaylist.core.net import PortRange, local_address_for, pick_port
from chromecastplaylist.core.reasons import known_codes, split_reason
from decision_helpers import audio, media, subtitle, vid, video
from helpers.decision_props import choices_strategy, media_files
from oracle import copy_problems, direct_problems

D, R, A, V = PlayMode.DIRECT, PlayMode.REMUX, PlayMode.AUDIO_TRANSCODE, PlayMode.VIDEO_TRANSCODE


# ---------------------------------------------------------------------------------------------
# The headline cases
# ---------------------------------------------------------------------------------------------


def test_h264_aac_mp4_plays_directly_on_gen1() -> None:
    result = plan(media(), GEN1_2)
    assert result.mode is D
    assert result.container == "mp4"
    assert (result.video_index, result.audio_index) == (0, 1)
    assert result.reasons == ("direct_play",)


def test_mkv_h264_aac_direct_on_gen1_but_remuxed_elsewhere() -> None:
    assert plan(media("matroska"), GEN1_2).mode is D
    assert plan(media("matroska"), GROUP).mode is D
    for profile in (GEN3, ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K, GOOGLE_TV_STREAMER):
        result = plan(media("matroska"), profile)
        assert (result.mode, result.container) == (R, "mp4"), profile.id
        assert result.reasons == ("container_unverified:matroska",)


@pytest.mark.parametrize("container", ["mpegts", "avi"])
def test_untrusted_or_unlisted_containers_are_remuxed_to_mp4(container: str) -> None:
    result = plan(media(container), GEN1_2)
    assert (result.mode, result.container) == (R, "mp4")
    assert result.video_codec == "copy" and result.audio_codec == "copy"


def test_mov_is_never_sent_as_it_is_it_becomes_mp4() -> None:
    for profile in (GEN1_2, ULTRA, GROUP, GOOGLE_TV_4K):
        result = plan(media("mov"), profile)
        assert (result.mode, result.container) == (R, "mp4"), profile.id
        assert result.reasons == ("container_not_supported:mov",)
        assert "QuickTime" in result.explain()[0]


def test_moov_at_end_is_remuxed_and_faststart_mp4_is_direct() -> None:
    late = plan(media(faststart=False), GEN1_2)
    assert (late.mode, late.container, late.reasons) == (R, "mp4", ("mp4_moov_at_end",))
    assert plan(media(faststart=True), GEN1_2).mode is D
    assert plan(media(faststart=None), GEN1_2).mode is D  # unknown: not a reason to rewrite


def test_moov_at_end_only_matters_for_mp4() -> None:
    assert plan(media("matroska", faststart=False), GEN1_2).mode is D


def test_moov_at_end_with_bad_audio_is_one_audio_transcode() -> None:
    result = plan(media(faststart=False, audios=(audio("dts", 6),)), GEN1_2)
    assert result.mode is A
    assert "mp4_moov_at_end" not in result.reasons


# ---------------------------------------------------------------------------------------------
# Video checks
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stream", "profile", "reason"),
    [
        (video("hevc", profile="Main", level=153), GEN1_2, "video_codec_unsupported:hevc"),
        (video("vp9", profile="Profile 0", level=-99), GEN1_2, "video_codec_unsupported:vp9"),
        (video("mpeg2video", profile="Main", level=8), ULTRA, "video_codec_unsupported:mpeg2video"),
        (video(profile="High 10", bit_depth=10), GEN1_2, "video_profile_unsupported:High 10"),
        (video(profile=None), GEN1_2, "video_profile_unsupported:unknown"),
        (video(profile="High", bit_depth=10), GEN1_2, "video_bit_depth:10"),
        (video(pix_fmt="yuv422p"), GEN1_2, "video_pixel_format:yuv422p"),
        (video(pix_fmt="yuv444p"), GEN3, "video_pixel_format:yuv444p"),
        (video(interlaced=True), GEN1_2, "video_interlaced"),
        (video(level=52), GEN3, "video_level_too_high:5.2"),
        (video(width=3840, height=2160, fps=30), GEN1_2, "video_resolution_too_large:3840x2160"),
        (video(width=1920, height=1080, fps=60), GEN1_2, "video_fps_too_high:60"),
        (video(width=1920, height=1080, fps=59.94), GEN1_2, "video_fps_too_high:59.94"),
        (
            video(width=1920, height=1080, fps=60),
            GOOGLE_TV_HD,
            "video_unverified_tier:1920x1080@60",
        ),
        (
            video("hevc", profile="Main 10", level=186, bit_depth=10),
            ULTRA,
            "video_level_too_high:6.2",
        ),
        (
            video("hevc", profile="Main", level=153, hdr=HdrFormat.HLG),
            ULTRA,
            "video_hdr_unsupported:hlg",
        ),
        (
            video("hevc", profile="Main 10", level=153, bit_depth=10, hdr=HdrFormat.HDR10),
            GEN3,
            "video_codec_unsupported:hevc",
        ),
    ],
)
def test_each_video_problem_gives_a_transcode_with_its_reason(
    stream: object, profile: CapabilityProfile, reason: str
) -> None:
    result = plan(media(videos=(stream,)), profile)  # type: ignore[arg-type]
    assert result.mode is V
    assert reason in result.reasons
    assert result.video_codec == "h264" and result.container == "mp4"


def test_gen1_plays_720p60_and_1080p30_and_a_level_51_flag_on_small_content() -> None:
    assert plan(media(videos=(vid(1280, 720, 60),)), GEN1_2).mode is D  # type: ignore[arg-type]
    assert plan(media(videos=(vid(1920, 1080, 30),)), GEN1_2).mode is D
    assert plan(media(videos=(vid(1920, 1080, 29.97),)), GEN1_2).mode is D
    assert plan(media(videos=(vid(640, 360, 24, level=51),)), GEN1_2).mode is D
    assert plan(media(videos=(vid(1280, 720, 30, level=51),)), GEN1_2).mode is D


@pytest.mark.parametrize("allow_direct", [True, False])
def test_gen1_transcodes_1080p_above_level_41_and_copies_main_40(allow_direct: bool) -> None:
    # BF7.3 [HW]: 1080p High at level 5.0 stalls on Gen1 (also relabelled to 4.1); Main 4.0 plays.
    choices = PlanChoices(allow_direct=allow_direct)
    high50 = video(width=1920, height=1080, fps=23.976, profile="High", level=50)
    result = plan(media(videos=(high50,)), GEN1_2, choices)
    assert result.mode is V
    assert "video_level_too_high:5.0" in result.reasons
    main40 = video(width=1920, height=1080, fps=23.976, profile="Main", level=40)
    copied = plan(media(videos=(main40,)), GEN1_2, choices)
    assert copied.mode is (D if allow_direct else REMUX)
    assert not any(r.startswith("video_") for r in copied.reasons)
    # the first line above 720 is judged; 720 itself is not
    assert plan(media(videos=(vid(1280, 721, 24, level=42),)), GEN1_2).mode is V
    assert plan(media(videos=(vid(1280, 720, 24, level=42),)), GEN1_2).mode is D


def test_gen1_level_rule_edges_and_other_profiles_stay_strict() -> None:
    # BF7.3: unknown levels still copy at 1080p; level 4.1 copies; portrait counts its height.
    for unknown in (None, 0, -99):
        assert plan(media(videos=(vid(1920, 1080, 24, level=unknown),)), GEN1_2).mode is D
    assert plan(media(videos=(vid(1920, 1080, 30, level=41),)), GEN1_2).mode is D
    portrait = plan(media(videos=(vid(1080, 1920, 30, level=50),)), GEN1_2)
    assert portrait.mode is V and "video_level_too_high:5.0" in portrait.reasons
    assert plan(media(videos=(vid(1920, 800, 24, level=50),)), GEN1_2).mode is V
    # every other profile judges the level at every height, as before
    gen3 = PROFILES["gen3"]
    assert plan(media(videos=(vid(640, 360, 24, level=51),)), gen3).mode is V
    # a group with Gen1 takes the stricter rule of its members
    group = group_profile([GEN1_2, gen3])
    assert plan(media(videos=(vid(640, 360, 24, level=51),)), group).mode is V
    gen1_only = group_profile([GEN1_2, GEN1_2])
    assert plan(media(videos=(vid(640, 360, 24, level=51),)), gen1_only).mode is D
    assert plan(media(videos=(vid(1920, 1080, 24, level=50),)), gen1_only).mode is V


def test_level_is_only_judged_for_h264_and_hevc() -> None:
    for level in (-99, 1, 0, 255):
        stream = video("vp9", 1920, 1080, 30, profile="Profile 0", level=level)
        assert plan(media("webm", (stream,), (audio("opus"),)), ULTRA).mode is D, level
    assert (
        plan(media(videos=(video("hevc", 1920, 1080, 24, profile="Main", level=153),)), ULTRA).mode
        is D
    )
    assert (
        plan(media(videos=(video("hevc", 1920, 1080, 24, profile="Main", level=-99),)), ULTRA).mode
        is D
    )


def test_interlaced_is_never_judged_by_fps() -> None:
    # the interlaced fixture reports 12 fps: it must still be deinterlaced
    result = plan(media(videos=(vid(640, 360, 12, interlaced=True),)), ULTRA)
    assert (result.mode, result.deinterlace) == (V, True)
    assert result.reasons == ("video_interlaced",)
    # and a progressive 12 fps clip is untouched
    assert plan(media(videos=(vid(640, 360, 12),)), ULTRA).mode is D


def test_assumed_tier_is_never_direct_played() -> None:
    for profile in (GOOGLE_TV_HD, GOOGLE_TV_4K):
        result = plan(media(videos=(vid(1920, 1080, 60),)), profile)
        assert result.mode is V
        assert "video_unverified_tier:1920x1080@60" in result.reasons
        assert result.max_fps == 30
    # the documented 4K30 tier on the same profile is fine
    assert plan(media(videos=(vid(3840, 2160, 30),)), GOOGLE_TV_4K).mode is D
    assert plan(media(videos=(vid(1920, 1080, 30),)), GOOGLE_TV_HD).mode is D


def test_hand_built_assumed_limits_never_direct_play() -> None:
    assumed_video = VideoLimit(
        "h264", GEN1_2.video[0].tiers, Evidence.ASSUMED, profiles=GEN1_2.video[0].profiles
    )
    profile = CapabilityProfile(
        "x", "x", True, (assumed_video,), GEN1_2.audio, GEN1_2.containers, measured_on=None
    )
    result = plan(media(), profile)
    assert result.mode is V and "video_codec_unverified:h264" in result.reasons

    assumed_audio = tuple(
        AudioLimit(a.codec, a.max_channels, Evidence.ASSUMED) for a in GEN1_2.audio
    )
    profile = CapabilityProfile("x", "x", True, GEN1_2.video, assumed_audio, GEN1_2.containers)
    result = plan(media(), profile)
    assert result.mode is A and "audio_unverified:aac" in result.reasons

    assumed_box = tuple(ContainerLimit(c.name, Evidence.ASSUMED) for c in GEN1_2.containers)
    profile = CapabilityProfile("x", "x", True, GEN1_2.video, GEN1_2.audio, assumed_box)
    result = plan(media(), profile)
    # nothing is trusted: nowhere to copy to, so the last resort is a video re-encode into MP4
    assert result.mode is V and "no_container_fits" in result.reasons


def test_hevc_and_vp9_direct_where_listed() -> None:
    hevc = video("hevc", 3840, 2160, 60, profile="Main 10", level=153, bit_depth=10)
    assert plan(media(videos=(hevc,)), ULTRA).mode is D
    assert plan(media(videos=(hevc,)), GOOGLE_TV_4K).mode is D
    assert plan(media(videos=(hevc,)), GOOGLE_TV_HD).mode is V  # 4K on a 1080p model
    assert plan(media(videos=(hevc,)), GEN1_2).mode is V


def test_hevc_in_matroska_or_ts_goes_to_mp4_never_ts() -> None:
    hevc = video("hevc", 1920, 1080, 24, profile="Main", level=120)
    for container in ("matroska", "mpegts"):
        result = plan(media(container, (hevc,)), ULTRA)
        assert (result.mode, result.container) == (R, "mp4"), container


def test_vp9_prefers_webm_when_audio_allows() -> None:
    vp9 = video("vp9", 1920, 1080, 30, profile="Profile 0", level=-99)
    result = plan(media("matroska", (vp9,), (audio("opus"),)), ULTRA)
    assert (result.mode, result.container) == (R, "webm")
    result = plan(media("matroska", (vp9,), (audio("aac"),)), ULTRA)
    assert (result.mode, result.container) == (R, "mp4")


def test_vp8_webm_direct_on_gen1_and_audio_that_webm_cannot_hold_is_reencoded() -> None:
    vp8 = video("vp8", 640, 360, 24, profile="0", level=-99)
    assert plan(media("webm", (vp8,), (audio("vorbis"),)), GEN1_2).mode is D
    result = plan(media("matroska", (vp8,), (audio("dts"),)), GEN1_2)
    # webm cannot carry the AAC the audio would become, nothing else takes VP8: re-encode the video
    assert (result.mode, result.container, result.video_codec) == (V, "mp4", "h264")
    assert "no_container_fits" in result.reasons


# ---------------------------------------------------------------------------------------------
# Resolution and frame-rate caps of a re-encode
# ---------------------------------------------------------------------------------------------


def test_transcode_caps_to_the_best_trusted_tier() -> None:
    result = plan(media(videos=(vid(3840, 2160, 60),)), GEN1_2)
    assert (result.max_width, result.max_height, result.max_fps) == (1920, 1080, 30)
    result = plan(media(videos=(vid(3840, 2160, 24),)), GEN1_2)
    assert (result.max_width, result.max_height, result.max_fps) == (1920, 1080, None)
    result = plan(media(videos=(vid(1920, 1080, 60),)), GEN1_2)
    assert (result.max_width, result.max_height, result.max_fps) == (None, None, 30)


def test_a_reencode_that_already_fits_a_tier_does_not_scale_or_cut_fps() -> None:
    # 720p60 10-bit on Gen1: the 720p60 tier fits, so only the bit depth is fixed
    result = plan(media(videos=(vid(1280, 720, 60, profile="High 10", bit_depth=10),)), GEN1_2)
    assert result.mode is V
    assert (result.max_width, result.max_height, result.max_fps) == (None, None, None)


def test_transcode_to_a_4k_device_keeps_the_size() -> None:
    result = plan(media(videos=(vid(3840, 2160, 30, interlaced=True),)), GOOGLE_TV_4K)
    assert (result.mode, result.max_width, result.max_height) == (V, None, None)
    assert result.deinterlace


# ---------------------------------------------------------------------------------------------
# HDR
# ---------------------------------------------------------------------------------------------


def test_hdr_is_tone_mapped_when_the_profile_lacks_it_and_kept_when_it_has_it() -> None:
    hdr = video(
        "hevc", 3840, 2160, 24, profile="Main 10", level=153, bit_depth=10, hdr=HdrFormat.HDR10
    )
    result = plan(media("mp4", (hdr,)), GOOGLE_TV_HD)
    assert (result.mode, result.tone_map) == (V, True)
    assert "video_hdr_unsupported:hdr10" in result.reasons
    kept = plan(media("mp4", (hdr,)), ULTRA)
    assert (kept.mode, kept.tone_map) == (D, False)


def test_hdr_reencoded_for_another_reason_is_still_tone_mapped() -> None:
    # the output is 8-bit SDR H.264, so HDR that the device supports cannot stay HDR
    hdr = video(
        "hevc", 7680, 4320, 24, profile="Main 10", level=153, bit_depth=10, hdr=HdrFormat.HDR10
    )
    result = plan(media("mp4", (hdr,)), ULTRA)
    assert (result.mode, result.tone_map) == (V, True)
    assert "video_hdr_unsupported:hdr10" not in result.reasons


def test_dolby_vision_needs_the_profile_to_list_it() -> None:
    dv = video(
        "hevc",
        3840,
        2160,
        24,
        profile="Main 10",
        level=153,
        bit_depth=10,
        hdr=HdrFormat.DOLBY_VISION,
    )
    assert plan(media("mp4", (dv,)), ULTRA).mode is D
    assert plan(media("mp4", (dv,)), GOOGLE_TV_HD).mode is V


# ---------------------------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("codec", "channels", "out_codec", "out_channels", "expected_codes"),
    [
        ("dts", 6, "aac", 2, ["audio_codec_unsupported", "audio_downmix_stereo"]),
        ("dts", 2, "aac", 2, ["audio_codec_unsupported"]),
        ("dts", 1, "aac", 1, ["audio_codec_unsupported"]),
        ("aac", 6, "aac", 2, ["audio_channels", "audio_downmix_stereo"]),
        ("flac", 2, "aac", 2, ["audio_not_in_container"]),
        ("truehd", 8, "aac", 2, ["audio_codec_unsupported", "audio_downmix_stereo"]),
        ("mp3", 6, "aac", 2, ["audio_channels", "audio_downmix_stereo"]),
    ],
)
def test_audio_transcode_defaults_to_stereo_aac(
    codec: str, channels: int, out_codec: str, out_channels: int, expected_codes: list[str]
) -> None:
    result = plan(media(audios=(audio(codec, channels),)), GEN1_2)
    assert result.mode is A
    assert (result.audio_codec, result.audio_channels) == (out_codec, out_channels)
    assert result.video_codec == "copy"
    assert [split_reason(r)[0] for r in result.reasons] == expected_codes


def test_ac3_and_eac3_51_are_passed_through_not_downmixed() -> None:
    for codec in ("ac3", "eac3"):
        result = plan(media("mp4", audios=(audio(codec, 6),)), GEN1_2)
        assert (result.mode, result.audio_codec) == (D, "copy"), codec
    # even when the user prefers AC-3 surround: nothing to re-encode
    result = plan(
        media("mp4", audios=(audio("ac3", 6),)), GEN1_2, PlanChoices(surround=SurroundMode.AC3)
    )
    assert result.mode is D


def test_ac3_surround_option_applies_to_multichannel_that_must_be_reencoded() -> None:
    choice = PlanChoices(surround=SurroundMode.AC3)
    for codec, channels in (("dts", 6), ("aac", 6), ("flac", 8), ("dts", 5)):
        result = plan(media(audios=(audio(codec, channels),)), GEN1_2, choice)
        assert (result.mode, result.audio_codec, result.audio_channels) == (A, "ac3", 6)
        assert result.reasons[-1] == "audio_ac3_surround"
    # stereo and 3.0/4.0 sources are not upmixed
    for channels in (1, 2, 3, 4):
        result = plan(media(audios=(audio("dts", channels),)), GEN1_2, choice)
        assert (result.audio_codec, result.audio_channels) == ("aac", min(channels, 2))


def test_ac3_surround_needs_the_profile_to_allow_ac3() -> None:
    choice = PlanChoices(surround=SurroundMode.AC3)
    result = plan(media("mp4", (), (audio("dts", 6),)), AUDIO_ONLY, choice)
    assert (result.audio_codec, result.audio_channels) == ("aac", 2)


def test_ac3_surround_with_a_video_transcode() -> None:
    result = plan(
        media(videos=(video(profile="High 10", bit_depth=10),), audios=(audio("dts", 6),)),
        GEN1_2,
        PlanChoices(surround=SurroundMode.AC3),
    )
    assert (result.mode, result.audio_codec, result.audio_channels) == (V, "ac3", 6)


def test_audio_that_the_container_cannot_hold_is_reencoded() -> None:
    # Opus in MKV: Gen1 takes Opus (docs), but Matroska is only trusted with AAC/AC-3/MP3
    # and the MP4 table has no Opus
    result = plan(media("matroska", audios=(audio("opus", 2),)), GEN1_2)
    assert result.mode is A
    assert result.reasons == ("audio_not_in_container:opus",)


def test_eac3_in_matroska_moves_to_mp4_not_direct() -> None:
    result = plan(media("matroska", audios=(audio("eac3", 6),)), GEN1_2)
    assert (result.mode, result.container) == (R, "mp4")


def test_video_transcode_copies_audio_mp4_can_carry_and_reencodes_the_rest() -> None:
    bad_video = video(profile="High 10", bit_depth=10)
    assert plan(media(videos=(bad_video,)), GEN1_2).audio_codec == "copy"
    result = plan(media(videos=(bad_video,), audios=(audio("dts", 6),)), GEN1_2)
    assert (result.audio_codec, result.audio_channels) == ("aac", 2)
    result = plan(media("matroska", (bad_video,), (audio("opus"),)), GEN1_2)
    assert result.audio_codec == "aac"
    assert "audio_not_in_container:opus" in result.reasons


# ---------------------------------------------------------------------------------------------
# Choosing streams (-map)
# ---------------------------------------------------------------------------------------------


def two_audio(first_default: bool = True) -> MediaInfo:
    return media(
        "mp4",
        audios=(
            audio("aac", 2, index=1, default=first_default, language="eng"),
            audio("aac", 2, index=2, default=not first_default, language="fre"),
        ),
    )


def test_two_audio_tracks_are_rewritten_with_the_selected_one() -> None:
    result = plan(two_audio(), GEN1_2)
    assert (result.mode, result.audio_index) == (R, 1)
    assert result.reasons == ("extra_streams",)
    chosen = plan(two_audio(), GEN1_2, PlanChoices(audio_index=2))
    assert (chosen.mode, chosen.audio_index) == (R, 2)


def test_default_audio_then_first_audio() -> None:
    assert plan(two_audio(first_default=False), GEN1_2).audio_index == 2
    none_default = media(
        audios=(audio("aac", 2, index=3, default=False), audio("aac", 2, index=1, default=False))
    )
    assert plan(none_default, GEN1_2).audio_index == 1  # the lowest index


def test_chosen_audio_that_needs_work_is_the_one_transcoded() -> None:
    both = media(audios=(audio("aac", 2, index=1), audio("dts", 6, index=2, default=False)))
    result = plan(both, GEN1_2, PlanChoices(audio_index=2))
    assert (result.mode, result.audio_index, result.audio_codec) == (A, 2, "aac")
    assert plan(both, GEN1_2, PlanChoices(audio_index=1)).audio_index == 1


def test_a_choice_that_is_not_in_the_file_falls_back_with_a_reason() -> None:
    result = plan(media(), GEN1_2, PlanChoices(audio_index=9))
    assert result.mode is D and result.audio_index == 1
    assert result.reasons == ("audio_choice_invalid", "direct_play")


def test_two_video_streams_pick_the_largest_and_rewrite() -> None:
    small = vid(640, 360, 24, index=0, default=True)
    big = vid(1920, 1080, 24, index=3, default=False)
    result = plan(media("matroska", (small, big)), GEN1_2)
    assert (result.mode, result.video_index, result.container) == (R, 3, "mp4")
    assert result.reasons == ("extra_streams",)


def test_subtitle_streams_do_not_block_direct_play() -> None:
    subs = (subtitle(2), subtitle(3, "hdmv_pgs_subtitle", is_text=False))
    assert plan(media("matroska", subtitles=subs), GEN1_2).mode is D


def test_video_only_file_is_direct_with_no_audio_index() -> None:
    result = plan(media(audios=()), GEN1_2)
    assert (result.mode, result.audio_index) == (D, None)


def test_audio_only_files() -> None:
    mp3 = media("mp3", (), (audio("mp3", 2, index=0),))
    assert plan(mp3, GEN1_2).mode is D
    m4a = media("mp4", (), (audio("aac", 2, index=0),))
    result = plan(m4a, AUDIO_ONLY)
    assert (result.mode, result.video_index) == (D, None)
    ogg = media("ogg", (), (audio("vorbis", 2, index=0),))
    assert plan(ogg, GEN1_2).mode is D
    wav = media("wav", (), (audio("pcm_s16le", 2, index=0),))
    result = plan(wav, GEN1_2)
    assert (result.mode, result.container, result.audio_codec) == (A, "mp4", "aac")
    flac = media("flac", (), (audio("flac", 2, index=0),))
    result = plan(flac, GEN1_2)
    assert (result.mode, result.container) == (A, "mp4")


# ---------------------------------------------------------------------------------------------
# Devices that cannot show video, burned subtitles, impossible files
# ---------------------------------------------------------------------------------------------


def test_video_file_on_an_audio_only_device_sends_the_audio() -> None:
    result = plan(media(), AUDIO_ONLY)
    assert (result.mode, result.video_index, result.audio_index) == (R, None, 1)
    assert result.reasons == ("device_audio_only",)
    result = plan(media(audios=(audio("dts", 6),)), AUDIO_ONLY)
    assert (result.mode, result.video_index, result.audio_codec) == (A, None, "aac")


def test_video_only_file_on_an_audio_only_device_cannot_be_played() -> None:
    with pytest.raises(PlanError) as raised:
        plan(media(audios=()), AUDIO_ONLY)
    assert raised.value.code == "plan_not_playable"


def test_a_file_without_streams_cannot_be_played() -> None:
    with pytest.raises(PlanError):
        plan(media(videos=(), audios=()), GEN1_2)


def test_burned_subtitle_forces_a_video_transcode_without_resizing() -> None:
    subs = (subtitle(2, "hdmv_pgs_subtitle", is_text=False),)
    result = plan(media("matroska", subtitles=subs), GEN1_2, PlanChoices(burn_subtitle_index=2))
    assert (result.mode, result.burn_subtitle_index) == (V, 2)
    assert result.reasons == ("burn_subtitle",)
    assert (result.max_width, result.max_height, result.max_fps) == (None, None, None)
    assert result.audio_codec == "copy"


def test_burned_subtitle_that_does_not_exist_is_ignored_with_a_reason() -> None:
    result = plan(media(), GEN1_2, PlanChoices(burn_subtitle_index=5))
    assert result.mode is D and result.burn_subtitle_index is None
    assert result.reasons == ("subtitle_choice_invalid", "direct_play")


def test_burn_in_needs_a_picture() -> None:
    audio_file = media("mp3", (), (audio("mp3", index=0),), (subtitle(1),))
    result = plan(audio_file, GEN1_2, PlanChoices(burn_subtitle_index=1))
    assert result.mode is D and result.burn_subtitle_index is None
    on_speaker = plan(
        media(subtitles=(subtitle(2),)), AUDIO_ONLY, PlanChoices(burn_subtitle_index=2)
    )
    assert on_speaker.burn_subtitle_index is None and on_speaker.video_index is None


# ---------------------------------------------------------------------------------------------
# Purity
# ---------------------------------------------------------------------------------------------


def test_same_inputs_same_plan_and_inputs_are_not_changed() -> None:
    info = media("matroska", audios=(audio("dts", 6),))
    before = info.to_dict()
    first = plan(info, ULTRA)
    assert plan(info, ULTRA) == first
    assert plan(MediaInfo.from_dict(before), ULTRA) == first
    assert info.to_dict() == before


def test_every_reason_code_is_known() -> None:
    source = Path(decision.__file__).read_text(encoding="utf-8")
    used = set(re.findall(r'make_reason\(\s*"([a-z0-9_]+)"', source))
    assert used and used <= reasons.known_codes()
    assert known_codes() >= used


def test_unknown_channels_on_every_surround_mode_never_say_unknown_channels() -> None:
    for count in (0, -1):
        for mode in SurroundMode:
            result = plan(
                media("mp4", None, (audio("aac", count),)), GEN1_2, PlanChoices(surround=mode)
            )
            text = " ".join(result.explain())
            assert "unknown channels" not in text and "channels" in text


# ----------------------------------------------------------------------
# M1.3 tester round: independent expectations, single-fault properties, hostile metadata.
#
# Expectations here are written from the M0 device spike findings and the profile data, not
# from the engine or its golden table. Findings that are product defects are strict xfails (they
# flip
# to failures once fixed, so the marker must then be removed).

DIRECT, REMUX = PlayMode.DIRECT, PlayMode.REMUX
AUDIO_T, VIDEO_T = PlayMode.AUDIO_TRANSCODE, PlayMode.VIDEO_TRANSCODE
SETTINGS = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
VIDEO_PROFILES = [p for p in PROFILES.values() if p.supports_video]

# ---------------------------------------------------------------------------------------------
# Gen1 hardware rows (findings sections 7 and 8), written independently of the engine
# ---------------------------------------------------------------------------------------------

GEN1_CASES = [
    # id, media, expected mode, expected container
    ("720p30 mp4", media("mp4", (vid(1280, 720, 30),)), DIRECT, "mp4"),
    ("1080p30 mp4", media("mp4", (vid(1920, 1080, 30),)), DIRECT, "mp4"),
    ("1080p60 stutters", media("mp4", (vid(1920, 1080, 60, level=42),)), VIDEO_T, "mp4"),
    ("10-bit garbled", media("mp4", (vid(1280, 720, 24, bit_depth=10, profile="High 10"),)), VIDEO_T, "mp4"),
    ("interlaced combing", media("mp4", (vid(1280, 720, 25, interlaced=True),)), VIDEO_T, "mp4"),
    ("hevc rejected", media("mp4", (video("hevc", 1920, 1080, 24, profile="Main"),)), VIDEO_T, "mp4"),
    ("vp9 rejected", media("webm", (video("vp9", 1280, 720, 30, profile="Profile 0"),), (audio("opus"),)), VIDEO_T, "mp4"),
    ("mkv h264+aac plays", media("matroska"), DIRECT, "matroska"),
    ("mkv h264+ac3 plays", media("matroska", None, (audio("ac3", 6),)), DIRECT, "matroska"),
    ("mkv h264+mp3 plays", media("matroska", None, (audio("mp3", 2),)), DIRECT, "matroska"),
    ("ts rejected", media("mpegts"), REMUX, "mp4"),
    ("mp4 ac3 5.1 plays", media("mp4", None, (audio("ac3", 6),)), DIRECT, "mp4"),
    ("mp4 mp3 plays", media("mp4", None, (audio("mp3", 2),)), DIRECT, "mp4"),
    ("level 5.1 on 360p plays", media("mp4", (vid(640, 360, 24, level=51),)), DIRECT, "mp4"),
    ("level 5.0 on 1080p stalls", media("mp4", (vid(1920, 1080, 24, level=50),)), VIDEO_T, "mp4"),
    ("moov at end", media("mp4", faststart=False), REMUX, "mp4"),
    ("dts needs aac", media("mp4", None, (audio("dts", 6),)), AUDIO_T, "mp4"),
    ("aac 5.1 not measured", media("mp4", None, (audio("aac", 6),)), AUDIO_T, "mp4"),
    ("avi copy into mp4", media("avi"), REMUX, "mp4"),
    ("4k60 hevc hdr", media("matroska", (video("hevc", 3840, 2160, 60, bit_depth=10, hdr=HdrFormat.HDR10, profile="Main 10"),)), VIDEO_T, "mp4"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("label", "info", "mode", "container"), GEN1_CASES, ids=[c[0] for c in GEN1_CASES]
)
def test_gen1_rows_from_the_spike(
    label: str, info: MediaInfo, mode: PlayMode, container: str
) -> None:
    result = plan(info, dev.GEN1_2)
    assert (result.mode, result.container) == (mode, container), result.reasons


def test_gen1_1080p60_is_capped_to_30_fps_and_keeps_its_size() -> None:
    result = plan(media("mp4", (vid(1920, 1080, 60),)), dev.GEN1_2)
    assert result.max_fps == 30 and result.max_width is None and result.max_height is None


def test_gen1_4k_hdr_is_scaled_into_1080p30_and_tone_mapped() -> None:
    stream = video("hevc", 3840, 2160, 60, bit_depth=10, hdr=HdrFormat.HDR10, profile="Main 10")
    result = plan(media("mp4", (stream,)), dev.GEN1_2)
    assert (result.max_width, result.max_height, result.max_fps) == (1920, 1080, 30)
    assert result.tone_map and result.video_codec == "h264"


def test_fps_tolerance_edges() -> None:
    assert plan(media("mp4", (vid(1920, 1080, 30.1),)), dev.GEN1_2).mode is DIRECT
    assert plan(media("mp4", (vid(1920, 1080, 30.11),)), dev.GEN1_2).mode is VIDEO_T


# ---------------------------------------------------------------------------------------------
# Single-fault property: a clean, directly playable stream plus exactly one fault is never direct
# ---------------------------------------------------------------------------------------------


def clean_stream_for(profile: CapabilityProfile, codec: str):  # type: ignore[no-untyped-def]
    limit = profile.video_limit(codec)
    if limit is None or not limit.evidence.direct_ok:
        return None
    tiers = [t for t in limit.tiers if t.evidence.direct_ok]
    if not tiers:
        return None
    tier = min(tiers, key=lambda t: t.width * t.height)
    return video(
        codec,
        tier.width,
        tier.height,
        min(tier.fps, 24.0),
        profile=sorted(limit.profiles)[-1] if limit.profiles else "Main",
        level=limit.max_level,
        bit_depth=min(8, limit.max_bit_depth),
    )


def clean_cases() -> list[tuple[CapabilityProfile, str]]:
    cases = []
    for profile in VIDEO_PROFILES:
        for limit in profile.video:
            stream = clean_stream_for(profile, limit.codec)
            if stream is None:
                continue
            container = "webm" if limit.codec in ("vp8", "vp9", "av1") else "mp4"
            audio_codec = "opus" if container == "webm" else "aac"
            info = media(container, (stream,), (audio(audio_codec, 2),))
            if plan(info, profile).mode is DIRECT:
                cases.append((profile, limit.codec))
    return cases


CLEAN = clean_cases()


def test_every_video_profile_has_a_clean_h264_baseline() -> None:
    covered = {p.id for p, codec in CLEAN if codec == "h264"}
    assert covered == {p.id for p in VIDEO_PROFILES}


FAULTS = {
    "interlaced": lambda s, _p: replace(s, interlaced=True),
    "hdr_unsupported": lambda s, _p: replace(s, hdr=HdrFormat.HLG),
    "pix_fmt_422": lambda s, _p: replace(s, pix_fmt="yuv422p"),
    "pix_fmt_444": lambda s, _p: replace(s, pix_fmt="yuv444p"),
    "bit_depth": lambda s, p: replace(s, bit_depth=p.video_limit(s.codec).max_bit_depth + 2),  # type: ignore[union-attr]
    "width": lambda s, _p: replace(s, width=s.width * 2 + 2),
    "height": lambda s, _p: replace(s, height=s.height * 2 + 2),
    "fps": lambda s, _p: replace(s, fps=(s.fps or 24) * 5 + 50),
    "profile_unknown": lambda s, p: (
        replace(s, profile="Some Future Profile")
        if p.video_limit(s.codec).profiles  # type: ignore[union-attr]
        else replace(s, bit_depth=s.bit_depth)
    ),
}


@pytest.mark.parametrize("fault", sorted(FAULTS))
@pytest.mark.parametrize(("profile", "codec"), CLEAN, ids=[f"{p.id}-{c}" for p, c in CLEAN])
def test_one_fault_defeats_direct_play(profile: CapabilityProfile, codec: str, fault: str) -> None:
    stream = clean_stream_for(profile, codec)
    assert stream is not None
    if fault == "hdr_unsupported" and profile.supports_hdr(HdrFormat.HLG):
        pytest.skip("this profile shows HLG")
    broken = FAULTS[fault](stream, profile)
    if broken == stream:
        pytest.skip("fault does not apply")
    container = "webm" if codec in ("vp8", "vp9", "av1") else "mp4"
    info = media(container, (broken,), (audio("opus" if container == "webm" else "aac", 2),))
    result = plan(info, profile)
    assert result.mode is VIDEO_T, (fault, result.reasons)
    assert result.video_codec == "h264" and result.container == "mp4"
    assert result.deinterlace == (fault == "interlaced")
    assert result.tone_map == (fault == "hdr_unsupported")


def test_level_above_the_enforced_maximum_defeats_direct_play() -> None:
    for profile in VIDEO_PROFILES:
        limit = profile.video_limit("h264")
        if limit is None or limit.max_level is None:
            continue
        stream = clean_stream_for(profile, "h264")
        assert stream is not None
        ok = plan(media("mp4", (stream,)), profile)
        bad = plan(media("mp4", (replace(stream, level=limit.max_level + 1),)), profile)
        free = stream.height <= limit.level_free_height  # small pictures: the level is not judged
        assert ok.mode is DIRECT and bad.mode is (DIRECT if free else VIDEO_T), profile.id


# ---------------------------------------------------------------------------------------------
# Group profiles and degenerate hand-built profiles
# ---------------------------------------------------------------------------------------------

members = st.lists(st.sampled_from(list(PROFILES.values())), min_size=1, max_size=3)


@SETTINGS
@given(media_files(), members, choices_strategy)
def test_group_profiles_never_break_the_oracle(
    info: MediaInfo, group: list[CapabilityProfile], choices: PlanChoices
) -> None:
    profile = group_profile(tuple(group))
    if not (info.audio or (info.video and profile.supports_video)):
        with pytest.raises(PlanError):
            plan(info, profile, choices)
        return
    result = plan(info, profile, choices)
    if result.mode is DIRECT:
        assert direct_problems(info, profile, result) == []
    elif result.mode in (REMUX, AUDIO_T) and "no_container_fits" not in result.reasons:
        assert copy_problems(info, profile, result) == []


def degrade(profile: CapabilityProfile, flags: list[int]) -> CapabilityProfile:
    """Drop or blank entries of a profile in ways the built-ins never do."""
    pick = iter(flags * 50)

    def cut(items: tuple, keep_min: int = 0) -> tuple:  # type: ignore[type-arg]
        return tuple(i for i in items if next(pick) % 3 != 0) if items else items

    video_limits = tuple(
        replace(v, tiers=cut(v.tiers), max_bit_depth=next(pick) % 3 * 5) for v in profile.video
    )
    return replace(
        profile,
        video=cut(video_limits),
        audio=cut(profile.audio),
        containers=cut(profile.containers),
        hdr_formats=frozenset(),
    )


@SETTINGS
@given(
    media_files(),
    st.sampled_from(list(PROFILES.values())),
    st.lists(st.integers(0, 20), min_size=1, max_size=40),
    choices_strategy,
)
def test_degenerate_profiles_never_crash_or_direct_play_wrongly(
    info: MediaInfo, base: CapabilityProfile, flags: list[int], choices: PlanChoices
) -> None:
    profile = degrade(base, flags)
    if not (info.audio or (info.video and profile.supports_video)):
        with pytest.raises(PlanError):
            plan(info, profile, choices)
        return
    result = plan(info, profile, choices)
    assert isinstance(result, PlayPlan)
    if result.mode is DIRECT:
        assert direct_problems(info, profile, result) == []
    elif result.mode in (REMUX, AUDIO_T) and "no_container_fits" not in result.reasons:
        assert copy_problems(info, profile, result) == []


def test_profile_with_nothing_in_it_still_plans() -> None:
    nothing = CapabilityProfile("none", "none", True, (), (), ())
    assert plan(media("mp4"), nothing).mode is VIDEO_T
    assert plan(media("mp3", (), (audio("mp3", 2, index=0),)), nothing).mode is AUDIO_T


def test_nothing_is_direct_when_everything_is_assumed() -> None:
    p = dev.GEN1_2
    assumed = replace(
        p,
        video=tuple(
            replace(
                v,
                evidence=Evidence.ASSUMED,
                tiers=tuple(replace(t, evidence=Evidence.ASSUMED) for t in v.tiers),
            )
            for v in p.video
        ),
        audio=tuple(replace(a, evidence=Evidence.ASSUMED) for a in p.audio),
        containers=tuple(replace(c, evidence=Evidence.ASSUMED) for c in p.containers),
    )
    for info in (media("mp4"), media("matroska"), media("mp3", (), (audio("mp3", index=0),))):
        assert plan(info, assumed).mode in (VIDEO_T, AUDIO_T)


# ---------------------------------------------------------------------------------------------
# -map semantics
# ---------------------------------------------------------------------------------------------


def test_map_indexes_follow_the_file_not_the_ordinal() -> None:
    info = media(
        "matroska",
        (vid(1920, 1080, 24, index=3),),
        (audio("aac", 2, index=7, default=False), audio("ac3", 6, index=5, default=True)),
        (subtitle(9),),
    )
    result = plan(info, dev.GEN1_2)
    assert (result.video_index, result.audio_index) == (3, 5)
    assert plan(info, dev.GEN1_2, PlanChoices(audio_index=7)).audio_index == 7
    assert plan(info, dev.GEN1_2, PlanChoices(audio_index=0)).audio_index == 5  # ordinal is ignored
    assert plan(info, dev.GEN1_2, PlanChoices(burn_subtitle_index=9)).burn_subtitle_index == 9


@pytest.mark.parametrize("bad", [-1, 0, 4, 2**31, 2**63, -(2**63)])
def test_absurd_choices_fall_back_without_error(bad: int) -> None:
    info = media(
        "matroska", None, (audio(), audio("ac3", 6, index=2, default=False)), (subtitle(3),)
    )
    result = plan(info, dev.GEN1_2, PlanChoices(audio_index=bad, burn_subtitle_index=bad))
    assert result.audio_index == 1 and result.burn_subtitle_index is None
    assert "audio_choice_invalid" in result.reasons and "subtitle_choice_invalid" in result.reasons


def test_choice_that_points_at_the_wrong_kind_of_stream_is_invalid() -> None:
    info = media("mp4", None, None, (subtitle(2),))
    # audio_index 0 is the video, burn index 1 is the audio
    result = plan(info, dev.GEN1_2, PlanChoices(audio_index=0, burn_subtitle_index=1))
    assert result.audio_index == 1 and result.burn_subtitle_index is None


def test_multiple_audio_tracks_remux_with_exactly_one_audio_map() -> None:
    info = media("matroska", None, (audio(index=1), audio("ac3", 6, index=2, default=False)))
    result = plan(info, dev.GEN1_2)
    assert result.mode is REMUX and result.reasons == ("extra_streams",)
    assert (result.video_index, result.audio_index) == (0, 1)


def test_second_video_stream_is_not_sent() -> None:
    small = video("mjpeg", 320, 240, None, profile=None, level=None, index=2, default=False)
    result = plan(media("mp4", (video(index=0), small)), dev.GEN1_2)
    assert result.video_index == 0 and result.mode is REMUX


def test_no_audio_and_no_video_files() -> None:
    assert plan(media("mp4", None, ()), dev.GEN1_2).audio_index is None
    assert plan(media("mp4", (), None), dev.GEN1_2).video_index is None
    with pytest.raises(PlanError) as raised:
        plan(media("mp4", (), ()), dev.GEN1_2)
    assert raised.value.code == "plan_not_playable" and "/library" not in str(raised.value)


# ---------------------------------------------------------------------------------------------
# AC-3 / stereo
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("profile", VIDEO_PROFILES, ids=lambda p: p.id)
@pytest.mark.parametrize("channels", [1, 2, 3, 4, 5, 6, 7, 8])
@pytest.mark.parametrize("surround", list(SurroundMode))
def test_dts_audio_target_per_channel_count(
    profile: CapabilityProfile, channels: int, surround: SurroundMode
) -> None:
    result = plan(
        media("mp4", None, (audio("dts", channels),)), profile, PlanChoices(surround=surround)
    )
    assert result.mode is AUDIO_T
    ac3 = profile.audio_limit("ac3")
    want_ac3 = (
        surround is SurroundMode.AC3
        and channels >= 5
        and ac3 is not None
        and ac3.evidence.direct_ok
        and ac3.max_channels >= 6
    )
    if want_ac3:
        assert (result.audio_codec, result.audio_channels) == ("ac3", 6)
    else:
        assert (result.audio_codec, result.audio_channels) == ("aac", min(channels, 2))


def test_stereo_is_the_default_choice() -> None:
    assert PlanChoices().surround is SurroundMode.STEREO
    assert plan(media("mp4", None, (audio("dts", 6),)), dev.GEN1_2).audio_channels == 2


# ---------------------------------------------------------------------------------------------
# explain()
# ---------------------------------------------------------------------------------------------

HOSTILE = [
    "<script>alert(1)</script>",
    "{}",
    "{0}{1}%s%d",
    "a\nb\r\nc\x00d",
    "A" * 10_000,
    "é日本語\u202e\u2028",
    "/home/user/secret.mkv",
    "../../etc/passwd",
    "\\\\server\\share",
    "'\"&amp;`$(rm -rf)`",
    "",
]


@pytest.mark.parametrize("text", HOSTILE)
def test_explain_never_leaks_markup_paths_or_format_fields(text: str) -> None:
    info = MediaInfo(
        path=Path("/private/dir/üñí secret name.mkv"),
        format_name="matroska,webm",
        size=1,
        video=(video(text, profile=text, pix_fmt=text),),
        audio=(audio(text, 2),),
    )
    for choices in (None, PlanChoices(surround=SurroundMode.AC3)):
        result = plan(info, dev.GEN1_2, choices)
        for reason, sentence in zip(result.reasons, result.explain(), strict=True):
            assert split_reason(reason)[0] in known_codes()
            assert len(sentence) < 250, sentence
            assert not re.search(r"[<>{}\x00-\x1f\u2028\u202e&\"'`$\\%]", sentence), sentence
            assert "private" not in sentence and "secret" not in sentence.lower().replace(
                "/home/user/secret.mkv", ""
            ).replace("secret.mkv", "")


def test_explain_has_one_sentence_per_reason_in_order() -> None:
    info = media(
        "matroska", (vid(1920, 1080, 60, interlaced=True),), (audio("dts", 6),), (subtitle(2),)
    )
    result = plan(info, dev.GEN1_2, PlanChoices(audio_index=99, burn_subtitle_index=2))
    kinds = [split_reason(r)[0] for r in result.reasons]
    assert kinds[0] == "audio_choice_invalid"  # selection notes come first
    assert kinds.index("video_interlaced") < kinds.index("audio_codec_unsupported")
    assert kinds.index("burn_subtitle") < kinds.index("audio_codec_unsupported")
    assert kinds[-1] == "audio_downmix_stereo"
    assert len(result.explain()) == len(result.reasons)


def test_remux_lists_only_container_side_reasons() -> None:
    result = plan(media("mpegts"), dev.GEN1_2)
    assert result.mode is REMUX
    assert {split_reason(r)[0] for r in result.reasons} <= {
        "container_not_supported",
        "container_unverified",
        "video_codec_not_in_container",
        "audio_not_in_container",
        "mp4_moov_at_end",
        "extra_streams",
        "device_audio_only",
        "audio_choice_invalid",
        "subtitle_choice_invalid",
    }


def test_every_code_has_a_sentence_without_placeholders_left_over() -> None:
    from chromecastplaylist.core import reasons

    for code in known_codes():
        sentence = reasons.reason_text(
            reasons.make_reason(code, "x" if code != "direct_play" else None)
        )
        assert "{" not in sentence and sentence.endswith(".")


# ---------------------------------------------------------------------------------------------
# Determinism across interpreter hash seeds
# ---------------------------------------------------------------------------------------------

_DET = """
import hashlib, sys
sys.path.insert(0, {tests!r})
from decision_helpers import *
from chromecastplaylist.core import devices as dev
from chromecastplaylist.core.decision import plan, PlanChoices, SurroundMode
h = hashlib.sha256()
profiles = list(dev.PROFILES.values()) + [
    dev.group_profile((dev.GEN1_2, dev.GOOGLE_TV_4K)), dev.group_profile((dev.ULTRA, dev.GEN3, dev.AUDIO_ONLY))]
files = [media(c, (video(w, 1920, 1080, 24) if False else vid(1920, 1080, 24),), (audio(a, ch),))
         for c in ("mp4", "matroska", "webm", "mpegts", "avi", "mov")
         for a, ch in (("aac", 2), ("ac3", 6), ("dts", 6), ("eac3", 6), ("opus", 2))]
for p in profiles:
    for m in files:
        for s in SurroundMode:
            h.update(repr(plan(m, p, PlanChoices(surround=s))).encode())
print(h.hexdigest())
"""


def test_plans_do_not_depend_on_the_hash_seed() -> None:
    tests = str(Path(__file__).parent)
    code = _DET.format(tests=tests).replace("video(w, 1920, 1080, 24) if False else ", "")
    digests = set()
    for seed in ("0", "1", "2", "4242", "random"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
        )
        digests.add(out.stdout.strip())
    assert len(digests) == 1


# ---------------------------------------------------------------------------------------------
# Findings (product defects; strict xfail until fixed)
# ---------------------------------------------------------------------------------------------


def test_unknown_channel_count_has_a_sensible_sentence() -> None:
    result = plan(media("mp4", None, (audio("ac3", 0),)), dev.GEN1_2)
    assert "unknown channels" not in " ".join(result.explain())


def test_a_big_cover_image_stream_does_not_replace_the_film() -> None:
    cover = video("png", 3000, 3000, None, profile=None, level=None, index=2, default=False)
    result = plan(media("matroska", (video(index=0), cover)), dev.GEN1_2)
    assert result.video_index == 0


# ----------------------------------------------------------------------
# M1.4.3 and M1.4.4: the two M1.3 tester defects (T-M13-1, T-M13-2).


def test_unknown_channel_count_reason_and_sentence() -> None:
    result = plan(media("mp4", None, (audio("ac3", 0),)), GEN1_2)
    assert "audio_channels_unknown" in result.reasons
    assert "audio_channels" not in result.reasons
    sentence = next(s for s in result.explain() if "channels" in s)
    assert "could not be read" in sentence and "unknown channels" not in sentence


def test_known_channel_count_sentence_is_unchanged() -> None:
    result = plan(media("mp4", None, (audio("aac", 6),)), GEN1_2)
    assert "The audio has 6 channels, more than the device plays as it is." in result.explain()


@pytest.mark.parametrize("codec", ["png", "mjpeg", "bmp", "gif", "webp", "PNG"])
def test_still_image_stream_never_beats_the_film(codec: str) -> None:
    cover = video(codec, 4000, 4000, None, profile=None, level=None, index=1, default=True)
    assert plan(media("matroska", (video(index=0), cover)), GEN1_2).video_index == 0


def test_image_only_file_keeps_its_image_stream() -> None:
    cover = video("mjpeg", 500, 500, None, profile=None, level=None, index=3)
    assert plan(media("matroska", (cover,)), GEN1_2).video_index == 3


def test_largest_real_video_still_wins_among_real_streams() -> None:
    small, big = video(width=640, height=360, index=0), video(index=2, default=False)
    assert plan(media("matroska", (small, big)), GEN1_2).video_index == 2


# ----------------------------------------------------------------------
# M1.5.7-M1.5.10: the M1.4 tester quirks L1-L4.


# L1
def test_ipv4_mapped_device_host_is_unmapped_before_probing() -> None:
    probed: list[str] = []

    def probe(device_ip: str) -> str:
        probed.append(device_ip)
        return "::ffff:192.168.7.20"  # even a mapped answer is unmapped

    assert local_address_for(["::ffff:192.168.7.5"], probe=probe) == "192.168.7.20"
    assert probed == ["192.168.7.5"]


def test_ipv4_mapped_override_is_unmapped() -> None:
    bound: list[str] = []

    def can_bind(ip: str) -> bool:
        bound.append(ip)
        return True

    assert local_address_for([], override="::ffff:127.0.0.1", can_bind=can_bind) == "127.0.0.1"
    assert bound == ["127.0.0.1"]


def test_ipv4_mapped_unspecified_override_is_rejected() -> None:
    with pytest.raises(InterfaceOverrideError):
        local_address_for([], override="::ffff:0.0.0.0", can_bind=lambda _ip: True)


def test_plain_ipv6_is_kept() -> None:
    assert local_address_for(["fd00::5"], probe=lambda _ip: "fd00::9") == "fd00::9"


# L2
@pytest.mark.parametrize(
    ("first", "last"),
    [(1024.0, 1025.0), (1024, 1025.0), (True, 2000), (1024, True), ("8010", "8010"), (None, 9000)],
)
def test_port_range_rejects_non_int_bounds(first: object, last: object) -> None:
    with pytest.raises(PortRangeError):
        PortRange(first, last)  # type: ignore[arg-type]


# L3
@pytest.mark.parametrize("bad", ["not-an-ip", "", "localhost", "192.168.7.999", "1.2.3"])
def test_pick_port_rejects_a_non_ip_local_address(bad: str) -> None:
    with pytest.raises(LocalAddressError) as caught:
        pick_port(bad, PortRange(20300, 20301))
    assert caught.value.code == "local_address_invalid"
    assert bad not in str(caught.value) or bad == ""


def test_pick_port_rejects_a_non_string_local_address() -> None:
    with pytest.raises(LocalAddressError):
        pick_port(None, PortRange(20300, 20301))  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [5, b"127.0.0.1", ("127.0.0.1", 1)])
def test_pick_port_rejects_other_non_string_local_addresses(bad: object) -> None:
    with pytest.raises(LocalAddressError):
        pick_port(bad, PortRange(20300, 20301))  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["fe80::1%eth0", "fe80::1%1", "127.0.0.1%lo"])
def test_pick_port_rejects_a_scoped_address(bad: str) -> None:
    with pytest.raises(LocalAddressError) as caught:
        pick_port(bad, PortRange(20300, 20301))
    assert caught.value.code == "local_address_invalid"


def test_pick_port_rejects_an_address_this_machine_does_not_own() -> None:
    with pytest.raises(LocalAddressError):  # TEST-NET-3: never assigned to a local interface
        pick_port("203.0.113.9", PortRange(20300, 20301))


def test_a_busy_port_is_still_no_free_port_not_a_local_address_error() -> None:
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        busy = holder.getsockname()[1]
        with pytest.raises(NoFreePortError):
            pick_port("127.0.0.1", PortRange(busy, busy))


# L4
def test_apng_cover_never_beats_the_film() -> None:
    cover = video("apng", 4000, 4000, None, profile=None, level=None, index=1, default=True)
    assert plan(media("matroska", (video(index=0), cover)), GEN1_2).video_index == 0


@pytest.mark.parametrize("host", [None, 5, b"1.2.3.4", 1.5, object()])
def test_non_string_device_hosts_are_no_route_not_attribute_error(host: object) -> None:
    with pytest.raises(NoRouteError):
        local_address_for([host], probe=lambda _ip: "192.168.7.20")  # type: ignore[list-item]


@pytest.mark.parametrize("override", [5, b"127.0.0.1", ["127.0.0.1"], 1.5])
def test_non_string_override_is_a_stable_error(override: object) -> None:
    with pytest.raises(InterfaceOverrideError):
        local_address_for(["192.168.7.5"], override=override)  # type: ignore[arg-type]
