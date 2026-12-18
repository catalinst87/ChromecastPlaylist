import itertools
from dataclasses import FrozenInstanceError, replace
from itertools import combinations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from chromecastplaylist.core.devices import (
    AUDIO_ONLY,
    DEFAULT_PROFILE,
    GEN1_2,
    GEN3,
    GOOGLE_TV_4K,
    GOOGLE_TV_HD,
    GOOGLE_TV_STREAMER,
    GROUP,
    H264_L4_1,
    H264_L4_2,
    PROFILES,
    ULTRA,
    CapabilityProfile,
    ContainerLimit,
    Evidence,
    ResolutionLimit,
    SelectionSource,
    VideoLimit,
    group_profile,
    normalize_model_name,
    profile_by_id,
    select_profile,
    video_codec_fits_container,
    weaker,
)
from chromecastplaylist.core.errors import ProfileError, UnknownProfileError
from chromecastplaylist.core.models import (
    HdrFormat,
)

VIDEO_PROFILES = [GEN1_2, GEN3, ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K, GOOGLE_TV_STREAMER]
ALL_IDS = [
    "gen1_2",
    "gen3",
    "ultra",
    "google_tv_hd",
    "google_tv_4k",
    "google_tv_streamer",
    "audio_only",
    "group",
]


def _h264(profile: CapabilityProfile) -> VideoLimit:
    limit = profile.video_limit("h264")
    assert limit is not None
    return limit


# ---- catalogue ------------------------------------------------------------------------------


def test_all_builtin_profiles_exist_with_matching_ids() -> None:
    assert list(PROFILES) == ALL_IDS
    for key, profile in PROFILES.items():
        assert profile.id == key


def test_profiles_mapping_is_read_only() -> None:
    with pytest.raises(TypeError):
        PROFILES["x"] = GEN1_2  # type: ignore[index]


def test_profiles_are_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        GEN1_2.id = "other"  # type: ignore[misc]


@pytest.mark.parametrize("profile", PROFILES.values(), ids=list(PROFILES))
def test_profile_entries_use_ffprobe_vocabulary(profile: CapabilityProfile) -> None:
    for v in profile.video:
        assert v.codec == v.codec.lower()
        assert all(p == p.lower() for p in v.profiles)
        assert v.tiers, "a video limit needs at least one tier"
        assert all(t.width > 0 and t.height > 0 and t.fps > 0 for t in v.tiers)
    assert len({v.codec for v in profile.video}) == len(profile.video)
    assert len({a.codec for a in profile.audio}) == len(profile.audio)
    assert len({c.name for c in profile.containers}) == len(profile.containers)
    assert all(a.codec == a.codec.lower() and a.max_channels >= 1 for a in profile.audio)
    assert all(c.name == c.name.lower() for c in profile.containers)


@pytest.mark.parametrize("profile", PROFILES.values(), ids=list(PROFILES))
def test_every_container_a_video_codec_requires_is_listed_by_the_profile(
    profile: CapabilityProfile,
) -> None:
    for v in profile.video:
        for name in v.containers:
            assert profile.container_limit(name) is not None, (profile.id, v.codec, name)


def test_only_gen1_2_claims_hardware_measurements() -> None:
    for profile in PROFILES.values():
        measured = profile.id == "gen1_2"
        assert profile.hardware_verified is measured, profile.id
        has_hw = any(
            e is Evidence.HARDWARE
            for e in (
                *(v.evidence for v in profile.video),
                *(a.evidence for a in profile.audio),
                *(c.evidence for c in profile.containers),
            )
        )
        assert has_hw is measured, profile.id


@pytest.mark.parametrize("profile", PROFILES.values(), ids=list(PROFILES))
def test_every_profile_lists_what_still_needs_verifying(profile: CapabilityProfile) -> None:
    assert profile.verify, "unverified facts must be marked"
    if not profile.hardware_verified and profile.id != "group":
        assert any("never run on this model" in v for v in profile.verify)


def test_evidence_helpers() -> None:
    assert Evidence.HARDWARE.direct_ok and Evidence.DOCS.direct_ok
    assert not Evidence.ASSUMED.direct_ok
    assert weaker(Evidence.HARDWARE, Evidence.DOCS) is Evidence.DOCS
    assert weaker(Evidence.ASSUMED, Evidence.HARDWARE) is Evidence.ASSUMED
    assert weaker(Evidence.DOCS, Evidence.DOCS) is Evidence.DOCS


# ---- Gen1/2: facts measured on the device (findings 4, 7, 8) ---------------------------------


def test_gen1_h264_is_high_8bit_progressive_up_to_1080p30() -> None:
    h = _h264(GEN1_2)
    assert h.evidence is Evidence.HARDWARE
    assert h.fits(1920, 1080, 30, hardware_only=True)
    assert h.fits(1280, 720, 30, hardware_only=True)
    assert h.fits(640, 360, 24, hardware_only=True)
    assert h.profile_ok("High") and h.profile_ok(" high ")
    assert h.max_bit_depth == 8 and not h.bit_depth_ok(10)
    assert not h.allow_interlaced


def test_gen1_1080p60_is_not_supported_but_720p60_is_only_documented() -> None:
    h = _h264(GEN1_2)
    assert not h.fits(1920, 1080, 60)
    assert not h.fits(1920, 1080, 48)
    assert not h.fits(1920, 1080, 31)
    assert h.fits(1280, 720, 60)
    assert not h.fits(1280, 720, 60, hardware_only=True)  # no hardware evidence for 720p60
    assert not h.fits(3840, 2160, 24)


def test_fps_tolerance_accepts_nominal_rates() -> None:
    h = _h264(GEN1_2)
    assert h.fits(1920, 1080, 29.97) and h.fits(1920, 1080, 30.03)
    assert h.fits(1280, 720, 59.94)
    assert not h.fits(1920, 1080, 30.5)


def test_unknown_fps_is_not_checked_but_size_still_is() -> None:
    h = _h264(GEN1_2)
    assert h.fits(1920, 1080, None)
    assert not h.fits(1921, 1080, None)


def test_gen1_declared_level_is_judged_only_above_720_lines() -> None:
    h = _h264(GEN1_2)
    assert h.max_level == H264_L4_1 and h.level_free_height == 720
    assert h.level_ok(51, 360) and h.level_ok(41, 1080) and h.level_ok(None, 1080)
    assert not h.level_ok(50, 1080)


def test_gen1_has_no_hevc_vp9_av1_and_no_mpegts() -> None:
    for codec in ("hevc", "vp9", "av1", "mpeg2video"):
        assert GEN1_2.video_limit(codec) is None
        assert not GEN1_2.video_in_container(codec, "mp4")
    assert GEN1_2.container_limit("mpegts") is None
    assert not GEN1_2.video_in_container("h264", "mpegts")
    assert GEN1_2.video_limit("vp8") is not None


def test_gen1_matroska_plays_directly_on_hardware_evidence() -> None:
    mkv = GEN1_2.container_limit("matroska")
    assert mkv is not None and mkv.evidence is Evidence.HARDWARE
    mp4 = GEN1_2.container_limit("mp4")
    assert mp4 is not None and mp4.evidence is Evidence.HARDWARE
    assert GEN1_2.video_in_container("h264", "matroska")


def test_gen1_audio_matrix() -> None:
    for codec in ("aac", "mp3", "ac3"):
        limit = GEN1_2.audio_limit(codec)
        assert limit is not None and limit.evidence is Evidence.HARDWARE, codec
    aac = GEN1_2.audio_limit("aac")
    assert aac is not None and aac.max_channels == 2 and not aac.passthrough
    for codec in ("dts", "truehd", "alac", "pcm_s16le"):
        assert GEN1_2.audio_limit(codec) is None


def test_gen1_documented_only_entries_are_not_marked_as_measured() -> None:
    for codec in ("eac3", "opus", "vorbis", "flac"):
        limit = GEN1_2.audio_limit(codec)
        assert limit is not None and limit.evidence is Evidence.DOCS, codec
    webm = GEN1_2.container_limit("webm")
    assert webm is not None and webm.evidence is Evidence.DOCS
    vp8 = GEN1_2.video_limit("vp8")
    assert vp8 is not None and vp8.evidence is Evidence.DOCS


def test_gen1_sdr_only() -> None:
    assert GEN1_2.supports_hdr(HdrFormat.NONE)
    for hdr in (HdrFormat.HDR10, HdrFormat.HLG, HdrFormat.DOLBY_VISION):
        assert not GEN1_2.supports_hdr(hdr)


def test_gen1_measurement_date_and_firmware_are_recorded() -> None:
    assert GEN1_2.measured_on is not None
    assert "Gen1" in GEN1_2.measured_on and "1.36.157768" in GEN1_2.measured_on


# ---- the 2026 facts (M1.1.4) ------------------------------------------------------------------


@pytest.mark.parametrize("profile", VIDEO_PROFILES, ids=lambda p: p.id)
def test_hevc_is_never_allowed_in_mpeg_ts(profile: CapabilityProfile) -> None:
    assert not profile.video_in_container("hevc", "mpegts")
    # even if a profile were to list MPEG-TS as a container, HEVC would stay out of it
    hevc = profile.video_limit("hevc")
    if hevc is not None:
        with_ts = replace(
            profile, containers=(*profile.containers, ContainerLimit("mpegts", Evidence.DOCS))
        )
        assert not with_ts.video_in_container("hevc", "mpegts")
        assert hevc.container_ok("mp4") and not hevc.container_ok("mpegts")


@pytest.mark.parametrize("profile", [GEN3, ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K, GOOGLE_TV_STREAMER])
def test_mpegts_and_matroska_are_not_trusted_beyond_gen1(profile: CapabilityProfile) -> None:
    # Google lists MP2T, but Gen1 rejected H.264 in MPEG-TS, so it is only assumed here.
    for name in ("mpegts", "matroska"):
        limit = profile.container_limit(name)
        assert limit is not None and limit.evidence is Evidence.ASSUMED, (profile.id, name)
        assert not limit.evidence.direct_ok
    mp4 = profile.container_limit("mp4")
    assert mp4 is not None and mp4.evidence.direct_ok


@pytest.mark.parametrize("profile", [GEN1_2, GEN3, ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K])
def test_ac3_and_eac3_are_flagged_passthrough(profile: CapabilityProfile) -> None:
    for codec in ("ac3", "eac3"):
        limit = profile.audio_limit(codec)
        assert limit is not None and limit.passthrough, (profile.id, codec)
        assert limit.max_channels == 6
        assert "TV or receiver" in limit.note


def test_streamer_passes_ac3_through_too_and_aac_is_not_passthrough() -> None:
    for codec in ("ac3", "eac3"):
        limit = GOOGLE_TV_STREAMER.audio_limit(codec)
        assert limit is not None and limit.passthrough
    for profile in PROFILES.values():
        for codec in ("aac", "mp3", "opus", "vorbis", "flac"):
            limit = profile.audio_limit(codec)
            if limit is not None:
                assert not limit.passthrough, (profile.id, codec)


def test_audio_only_has_no_passthrough_codecs() -> None:
    assert AUDIO_ONLY.audio_limit("ac3") is None
    assert AUDIO_ONLY.audio_limit("eac3") is None


@pytest.mark.parametrize(
    ("profile", "level"),
    [
        (GEN1_2, 41),
        (GEN3, 42),
        (ULTRA, 42),
        (GOOGLE_TV_HD, 51),
        (GOOGLE_TV_4K, 51),
        (GOOGLE_TV_STREAMER, 52),
    ],
)
def test_h264_level_limits(profile: CapabilityProfile, level: int) -> None:
    assert _h264(profile).max_level == level


def test_h264_level_enforcement_outside_gen1() -> None:
    h = _h264(GEN3)
    assert h.max_level == H264_L4_2 and h.level_free_height == 0
    assert h.level_ok(41) and h.level_ok(42)
    assert not h.level_ok(51) and not h.level_ok(50)
    # unknown levels cannot be judged: size and fps decide
    assert h.level_ok(None) and h.level_ok(0) and h.level_ok(-99)


def test_h264_resolution_per_generation() -> None:
    assert _h264(GEN3).fits(1920, 1080, 60)
    assert _h264(ULTRA).fits(1920, 1080, 60)
    assert not _h264(ULTRA).fits(3840, 2160, 30)  # Ultra's 4K is HEVC/VP9/VP8, not H.264
    assert _h264(GOOGLE_TV_4K).fits(3840, 2160, 30)
    assert not _h264(GOOGLE_TV_4K).fits(3840, 2160, 60)
    assert _h264(GOOGLE_TV_STREAMER).fits(3840, 2160, 60)
    assert not _h264(GOOGLE_TV_HD).fits(3840, 2160, 30)
    assert _h264(GOOGLE_TV_HD).fits(1920, 1080, 60)


@pytest.mark.parametrize("profile", VIDEO_PROFILES, ids=lambda p: p.id)
def test_h264_accepts_high_and_refuses_10_bit_and_interlaced_everywhere(
    profile: CapabilityProfile,
) -> None:
    h = _h264(profile)
    assert h.profile_ok("High") and h.profile_ok("Main") and h.profile_ok("Constrained Baseline")
    assert not h.profile_ok("High 10") and not h.profile_ok("High 4:2:2")
    assert not h.profile_ok(None)
    assert not h.bit_depth_ok(10)
    assert not h.allow_interlaced


def test_vp9_profiles() -> None:
    ultra = ULTRA.video_limit("vp9")
    assert ultra is not None
    assert ultra.profile_ok("Profile 0") and ultra.profile_ok("Profile 2")
    assert not ultra.profile_ok("Profile 1") and not ultra.profile_ok("Profile 3")
    assert ultra.max_bit_depth == 10 and ultra.fits(3840, 2160, 60)
    for profile in (GOOGLE_TV_HD, GOOGLE_TV_4K, GOOGLE_TV_STREAMER):
        limit = profile.video_limit("vp9")
        assert limit is not None
        assert limit.profile_ok("Profile 2") and not limit.profile_ok("Profile 0")
    assert GEN1_2.video_limit("vp9") is None and GEN3.video_limit("vp9") is None


def test_hevc_profiles_and_levels() -> None:
    for profile in (ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K, GOOGLE_TV_STREAMER):
        hevc = profile.video_limit("hevc")
        assert hevc is not None
        assert hevc.profile_ok("Main") and hevc.profile_ok("Main 10")
        assert not hevc.profile_ok("Rext") and not hevc.profile_ok("Main Still Picture")
        assert hevc.max_level == 153  # level 5.1 in ffprobe units
        assert hevc.level_ok(150) and hevc.level_ok(153) and not hevc.level_ok(156)
        assert hevc.bit_depth_ok(10) and not hevc.bit_depth_ok(12)
    ultra = ULTRA.video_limit("hevc")
    assert ultra is not None and ultra.fits(3840, 2160, 60) and not ultra.fits(4096, 2304, 30)
    hd = GOOGLE_TV_HD.video_limit("hevc")
    assert hd is not None and not hd.fits(3840, 2160, 24)


def test_only_the_streamer_has_av1() -> None:
    for profile in PROFILES.values():
        has = profile.video_limit("av1") is not None
        assert has is (profile is GOOGLE_TV_STREAMER), profile.id
    av1 = GOOGLE_TV_STREAMER.video_limit("av1")
    assert av1 is not None and av1.profile_ok("Main") and not av1.profile_ok("Professional")
    assert av1.container_ok("mp4") and av1.container_ok("webm") and not av1.container_ok("mpegts")


def test_vp8_only_in_webm_and_4k_only_on_ultra() -> None:
    for profile in (GEN1_2, GEN3, ULTRA):
        vp8 = profile.video_limit("vp8")
        assert vp8 is not None and vp8.container_ok("webm") and not vp8.container_ok("mp4")
    ultra = ULTRA.video_limit("vp8")
    assert ultra is not None and ultra.fits(3840, 2160, 30) and not ultra.fits(3840, 2160, 60)
    gen3 = GEN3.video_limit("vp8")
    assert gen3 is not None and not gen3.fits(3840, 2160, 30)


def test_hdr_support() -> None:
    for profile in (ULTRA, GOOGLE_TV_4K, GOOGLE_TV_STREAMER):
        assert profile.supports_hdr(HdrFormat.HDR10)
        assert profile.supports_hdr(HdrFormat.DOLBY_VISION)
        assert not profile.supports_hdr(HdrFormat.HLG)  # not documented: tone-map
    for profile in (GEN1_2, GEN3, GOOGLE_TV_HD, AUDIO_ONLY, GROUP):
        assert not profile.supports_hdr(HdrFormat.HDR10)
        assert profile.supports_hdr(HdrFormat.NONE)


def test_max_resolution_property() -> None:
    assert _h264(GEN1_2).max_resolution == (1920, 1080)
    assert _h264(GOOGLE_TV_4K).max_resolution == (3840, 2160)


def test_codec_lookup_is_case_insensitive_and_unknown_is_none() -> None:
    assert ULTRA.video_limit("HEVC") is ULTRA.video_limit("hevc")
    assert ULTRA.audio_limit("AC3") is ULTRA.audio_limit("ac3")
    assert ULTRA.container_limit("MP4") is ULTRA.container_limit("mp4")
    assert ULTRA.video_limit("") is None and ULTRA.video_limit("bogus") is None
    assert not ULTRA.video_in_container("bogus", "mp4")


def test_profile_limit_helpers_edge_cases() -> None:
    limit = VideoLimit("x", (ResolutionLimit(100, 100, 10, Evidence.DOCS),), Evidence.DOCS)
    assert limit.profile_ok(None) and limit.profile_ok("anything")  # no restriction
    assert limit.container_ok("whatever")
    assert limit.level_ok(999)  # no max level
    assert not limit.fits(101, 100, 10) and not limit.fits(100, 101, 10)
    assert limit.fits(0, 0, 0)


# ---- model name -> profile, override, default (M1.1.3) ---------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("Chromecast", "gen1_2"),
        ("chromecast", "gen1_2"),
        ("  CHROMECAST  ", "gen1_2"),
        ("Chromecast Ultra", "ultra"),
        ("chromecast   ultra", "ultra"),
        ("Chromecast HD", "google_tv_hd"),
        ("Chromecast with Google TV", "google_tv_4k"),
        ("Google TV Streamer", "google_tv_streamer"),
        ("Chromecast Audio", "audio_only"),
        ("Google Home", "audio_only"),
        ("Google Home Mini", "audio_only"),
        ("Nest Mini", "audio_only"),
    ],
)
def test_model_name_maps_to_profile(model: str, expected: str) -> None:
    selection = select_profile(model, "cast")
    # audio models are matched by name even when cast_type is wrongly "cast"
    assert selection.profile.id == expected
    assert selection.source is SelectionSource.MODEL


@pytest.mark.parametrize(
    "model",
    [
        None,
        "",
        "   ",
        "Sony BRAVIA 4K",
        "Google Nest Hub",
        "SHIELD Android TV",
        "Chromecast 4",
        "?",
    ],
)
def test_unknown_model_gets_the_conservative_gen2_like_default(model: str | None) -> None:
    selection = select_profile(model, "cast")
    assert selection.profile is DEFAULT_PROFILE is GEN1_2
    assert selection.source is SelectionSource.DEFAULT
    assert select_profile(model).profile is GEN1_2  # cast_type omitted


def test_default_is_no_more_capable_than_any_other_video_profile() -> None:
    # "conservative" means: every other video profile does at least what the default does
    for other in VIDEO_PROFILES:
        for limit in GEN1_2.video:
            theirs = other.video_limit(limit.codec)
            if theirs is None:
                continue  # vp8 on Google TV is not documented; that is not a regression
            assert theirs.max_resolution[0] >= limit.max_resolution[0]
            assert theirs.max_bit_depth >= limit.max_bit_depth


def test_cast_type_audio_and_group_win_over_the_model_name() -> None:
    assert select_profile("Chromecast Ultra", "audio").profile is AUDIO_ONLY
    assert select_profile("Chromecast Ultra", "group").profile is GROUP
    assert select_profile(None, "audio").source is SelectionSource.CAST_TYPE
    assert select_profile(None, " GROUP ").profile is GROUP
    assert select_profile("Google Cast Group", "group").profile is GROUP


@pytest.mark.parametrize("override", ALL_IDS)
def test_override_wins_over_everything(override: str) -> None:
    for model, cast_type in (("Chromecast Audio", "audio"), ("Chromecast", "group"), (None, None)):
        selection = select_profile(model, cast_type, override=override)
        assert selection.profile.id == override
        assert selection.source is SelectionSource.OVERRIDE


def test_override_is_case_and_space_insensitive_and_empty_means_none() -> None:
    assert select_profile("Chromecast", override="  ULTRA ").profile is ULTRA
    assert select_profile("Chromecast Ultra", override="").profile is ULTRA
    assert select_profile("Chromecast Ultra", override="   ").source is SelectionSource.MODEL
    assert select_profile("Chromecast Ultra", override=None).source is SelectionSource.MODEL


@pytest.mark.parametrize("bad", ["gen4", "Gen 3", "../etc/passwd", "ultra;", "gen1", "default"])
def test_unknown_override_is_a_typed_error_that_does_not_echo_the_value(bad: str) -> None:
    with pytest.raises(UnknownProfileError) as caught:
        select_profile("Chromecast", override=bad)
    assert caught.value.code == "unknown_profile"
    assert bad not in str(caught.value)
    with pytest.raises(UnknownProfileError):
        profile_by_id(bad)


def test_profile_by_id_returns_the_builtin_objects() -> None:
    for profile_id in ALL_IDS:
        assert profile_by_id(profile_id) is PROFILES[profile_id]


def test_normalize_model_name() -> None:
    assert normalize_model_name("  Chromecast \t Ultra\n") == "chromecast ultra"
    assert normalize_model_name("") == ""


# ---- groups: lowest common profile ------------------------------------------------------------


def test_group_of_one_is_a_renamed_copy() -> None:
    g = group_profile([ULTRA], profile_id="g1", display_name="G")
    assert (g.id, g.display_name) == ("g1", "G")
    assert replace(g, id=ULTRA.id, display_name=ULTRA.display_name) == ULTRA


def test_empty_group_is_a_typed_error() -> None:
    with pytest.raises(ProfileError) as caught:
        group_profile([])
    assert caught.value.code == "profile_invalid"


def test_group_of_ultra_and_gen1_keeps_only_what_both_play() -> None:
    g = group_profile([ULTRA, GEN1_2])
    assert g.supports_video
    assert {v.codec for v in g.video} == {"h264", "vp8"}
    h264 = _h264(g)
    assert h264.fits(1920, 1080, 30) and not h264.fits(1920, 1080, 60)
    assert h264.max_level == H264_L4_1 and h264.level_free_height == 0  # the stricter reading
    vp8 = g.video_limit("vp8")
    assert vp8 is not None and not vp8.fits(3840, 2160, 30) and vp8.fits(1920, 1080, 30)
    assert g.hdr_formats == frozenset()
    mkv = g.container_limit("matroska")  # Gen1 measured it, Ultra only assumes it
    assert mkv is not None and mkv.evidence is Evidence.ASSUMED


def test_group_evidence_is_the_weakest_of_the_members() -> None:
    g = group_profile([GEN1_2, GEN3])
    mkv = g.container_limit("matroska")
    assert mkv is not None and mkv.evidence is Evidence.ASSUMED  # Gen1 HARDWARE, Gen3 ASSUMED
    mp4 = g.container_limit("mp4")
    assert mp4 is not None and mp4.evidence is Evidence.DOCS  # Gen1 HARDWARE, Gen3 DOCS
    aac = g.audio_limit("aac")
    assert aac is not None and aac.evidence is Evidence.DOCS
    assert _h264(g).evidence is Evidence.DOCS
    assert not g.hardware_verified


def test_group_of_two_hardware_equal_profiles_keeps_the_measurement() -> None:
    g = group_profile([GEN1_2, GEN1_2])
    assert g.measured_on == GEN1_2.measured_on
    assert _h264(g).evidence is Evidence.HARDWARE


def test_group_with_an_audio_only_member_has_no_video_and_no_passthrough_codecs() -> None:
    g = group_profile([GOOGLE_TV_4K, AUDIO_ONLY])
    assert not g.supports_video and g.video == ()
    assert g.audio_limit("ac3") is None and g.audio_limit("eac3") is None
    assert g.audio_limit("aac") is not None and g.audio_limit("flac") is not None
    assert g.container_limit("matroska") is None and g.container_limit("mp4") is not None


def test_group_keeps_passthrough_if_any_member_passes_through() -> None:
    quiet = replace(GEN1_2, audio=tuple(replace(a, passthrough=False) for a in GEN1_2.audio))
    g = group_profile([quiet, GEN1_2])
    ac3 = g.audio_limit("ac3")
    assert ac3 is not None and ac3.passthrough


def test_group_minimums_for_audio_channels() -> None:
    wide = replace(GEN1_2, audio=tuple(replace(a, max_channels=8) for a in GEN1_2.audio))
    g = group_profile([wide, GEN1_2])
    assert g.audio_limit("ac3") is not None and g.audio_limit("ac3").max_channels == 6  # type: ignore[union-attr]
    assert g.audio_limit("aac") is not None and g.audio_limit("aac").max_channels == 2  # type: ignore[union-attr]


def test_group_profile_restrictions_that_cannot_be_met_drop_the_codec() -> None:
    only_p0 = VideoLimit(
        "vp9",
        (ResolutionLimit(1920, 1080, 30, Evidence.DOCS),),
        Evidence.DOCS,
        profiles=frozenset({"profile 0"}),
    )
    only_p2 = replace(only_p0, profiles=frozenset({"profile 2"}))
    a = replace(ULTRA, video=(only_p0,))
    b = replace(ULTRA, video=(only_p2,))
    assert group_profile([a, b]).video == ()
    assert group_profile([a, a]).video_limit("vp9") is not None
    # a container restriction that cannot be met drops the codec too
    in_mp4 = replace(only_p0, containers=frozenset({"mp4"}))
    in_webm = replace(only_p0, containers=frozenset({"webm"}))
    assert group_profile([replace(a, video=(in_mp4,)), replace(a, video=(in_webm,))]).video == ()


def test_group_tier_intersection_is_the_union_of_pairwise_overlaps() -> None:
    def prof(*tiers: tuple[int, int, float]) -> CapabilityProfile:
        limit = VideoLimit(
            "h264",
            tuple(ResolutionLimit(w, h, f, Evidence.DOCS) for w, h, f in tiers),
            Evidence.DOCS,
        )
        return replace(GEN1_2, video=(limit,))

    # 1080p30 or 720p60  x  1080p60  ->  1080p30 or 720p60
    g = group_profile([prof((1920, 1080, 30), (1280, 720, 60)), prof((1920, 1080, 60))])
    limit = _h264(g)
    assert limit.fits(1920, 1080, 30) and limit.fits(1280, 720, 60)
    assert not limit.fits(1920, 1080, 60) and not limit.fits(1920, 1080, 45)
    assert len(limit.tiers) == 2
    # 4K30 x 1080p60 -> 1080p30
    g2 = group_profile([prof((3840, 2160, 30)), prof((1920, 1080, 60))])
    assert [(t.width, t.height, t.fps) for t in _h264(g2).tiers] == [(1920, 1080, 30)]


def test_default_group_profile_supports_audio_and_video_like_gen1() -> None:
    assert GROUP.id == "group"
    assert GROUP.supports_video and GROUP.video
    assert GROUP.audio_limit("aac") is not None
    assert select_profile("Google Cast Group", "group").profile is GROUP
    # capabilities equal Gen1/2 ...
    assert [v.codec for v in GROUP.video] == [v.codec for v in GEN1_2.video]
    assert [a.codec for a in GROUP.audio] == [a.codec for a in GEN1_2.audio]
    assert [c.name for c in GROUP.containers] == [c.name for c in GEN1_2.containers]
    assert GROUP.hdr_formats == GEN1_2.hdr_formats == frozenset()
    gen1, grp = _h264(GEN1_2), _h264(GROUP)
    assert (grp.max_level, grp.level_free_height, grp.max_bit_depth) == (
        gen1.max_level,
        gen1.level_free_height,
        gen1.max_bit_depth,
    )
    assert [(t.width, t.height, t.fps) for t in grp.tiers] == [
        (t.width, t.height, t.fps) for t in gen1.tiers
    ]
    assert grp.fits(1920, 1080, 30) and not grp.fits(1920, 1080, 60)
    assert GROUP.video_in_container("h264", "mp4") and GROUP.video_in_container("h264", "matroska")
    assert not GROUP.video_in_container("hevc", "mp4")
    assert not GROUP.video_in_container("h264", "mpegts")
    # ... but the group claims no hardware measurement (Gen1 was measured alone)
    assert not GROUP.hardware_verified
    assert GROUP.verify and any("group" in v.lower() for v in GROUP.verify)
    # evidence kept direct-playable where Gen1 was (HARDWARE -> DOCS)
    assert grp.evidence is Evidence.DOCS and grp.fits_trusted(1920, 1080, 30)
    mkv = GROUP.container_limit("matroska")
    assert mkv is not None and mkv.evidence.direct_ok


def test_default_group_is_what_a_group_of_gen1_members_allows() -> None:
    plain = group_profile([GEN1_2, GEN1_2])
    for v in plain.video:
        mine = GROUP.video_limit(v.codec)
        assert mine is not None
        assert (mine.profiles, mine.max_level, mine.containers) == (
            v.profiles,
            v.max_level,
            v.containers,
        )


def test_group_profile_with_explicit_members_still_drops_video_for_a_speaker() -> None:
    assert not group_profile([GEN1_2, AUDIO_ONLY]).supports_video


def test_group_is_order_independent_for_what_it_allows() -> None:
    ab = group_profile([ULTRA, GEN3, GOOGLE_TV_HD])
    ba = group_profile([GOOGLE_TV_HD, GEN3, ULTRA])
    assert {v.codec for v in ab.video} == {v.codec for v in ba.video}
    assert {a.codec for a in ab.audio} == {a.codec for a in ba.audio}
    assert {c.name for c in ab.containers} == {c.name for c in ba.containers}
    for codec in {v.codec for v in ab.video}:
        left, right = ab.video_limit(codec), ba.video_limit(codec)
        assert left is not None and right is not None
        assert set(left.tiers) == set(right.tiers)
        assert (left.max_level, left.max_bit_depth, left.profiles, left.containers) == (
            right.max_level,
            right.max_bit_depth,
            right.profiles,
            right.containers,
        )


@given(st.lists(st.sampled_from(list(PROFILES.values())), min_size=1, max_size=4))
def test_group_never_allows_more_than_any_member(members: list[CapabilityProfile]) -> None:
    g = group_profile(members)
    assert g.supports_video <= all(m.supports_video for m in members)
    for member in members:
        for limit in g.video:
            theirs = member.video_limit(limit.codec)
            assert theirs is not None, (limit.codec, member.id)
            assert limit.max_bit_depth <= theirs.max_bit_depth
            assert limit.allow_interlaced <= theirs.allow_interlaced
            assert all(any(_covers(t, o) for o in theirs.tiers) for t in limit.tiers)
            if theirs.profiles:
                assert limit.profiles and limit.profiles <= theirs.profiles
            if theirs.containers:
                assert limit.containers and limit.containers <= theirs.containers
            if theirs.max_level is not None:
                assert limit.max_level is not None and limit.max_level <= theirs.max_level
        for audio in g.audio:
            theirs_a = member.audio_limit(audio.codec)
            assert theirs_a is not None
            assert audio.max_channels <= theirs_a.max_channels
            assert audio.evidence.rank <= theirs_a.evidence.rank
            assert audio.passthrough >= theirs_a.passthrough
        for container in g.containers:
            theirs_c = member.container_limit(container.name)
            assert theirs_c is not None and container.evidence.rank <= theirs_c.evidence.rank
        assert g.hdr_formats <= member.hdr_formats


def _covers(inner: ResolutionLimit, outer: ResolutionLimit) -> bool:
    return inner.width <= outer.width and inner.height <= outer.height and inner.fps <= outer.fps


@given(st.lists(st.sampled_from(list(PROFILES.values())), min_size=1, max_size=3))
def test_group_is_idempotent_on_its_own_members(members: list[CapabilityProfile]) -> None:
    g = group_profile(members)
    again = group_profile([g, g])
    assert replace(again, id=g.id, display_name=g.display_name) == g


@pytest.mark.parametrize(("a", "b"), list(combinations(VIDEO_PROFILES, 2)), ids=lambda p: p.id)
def test_every_pair_of_video_profiles_forms_a_valid_group(
    a: CapabilityProfile, b: CapabilityProfile
) -> None:
    g = group_profile([a, b])
    assert g.supports_video
    assert g.video_limit("h264") is not None  # every video profile has H.264


# ---- fix round 1 (tester handoff 028): D2, D2b, D3, D4 ----------------------------------------


@pytest.mark.parametrize("profile", VIDEO_PROFILES, ids=lambda p: p.id)
@pytest.mark.parametrize("container", ["mp3", "ogg", "wav"])
@pytest.mark.parametrize("codec", ["h264", "hevc", "vp8", "vp9", "av1"])
def test_d2_no_video_in_audio_only_containers(
    profile: CapabilityProfile, container: str, codec: str
) -> None:
    assert not profile.video_in_container(codec, container)
    assert profile.container_limit(container) is not None  # still listed for audio files


@pytest.mark.parametrize("profile", VIDEO_PROFILES, ids=lambda p: p.id)
def test_d2_webm_takes_only_vp8_vp9_av1(profile: CapabilityProfile) -> None:
    assert not profile.video_in_container("h264", "webm")
    assert not profile.video_in_container("hevc", "webm")
    for codec in ("vp8", "vp9", "av1"):
        limit = profile.video_limit(codec)
        if limit is not None and limit.container_ok("webm"):
            assert profile.video_in_container(codec, "webm"), (profile.id, codec)


@pytest.mark.parametrize(
    ("codec", "container", "expected"),
    [
        ("h264", "mp4", True),
        ("h264", "matroska", True),
        ("h264", "mpegts", True),
        ("h264", "mov", True),
        ("h264", "webm", False),
        ("hevc", "mpegts", False),
        ("HEVC", "MPEGTS", False),
        ("hevc", "webm", False),
        ("hevc", "mp4", True),
        ("vp9", "webm", True),
        ("av1", "webm", True),
        ("vp8", "WebM", True),
        ("h264", "mp3", False),
        ("vp9", "ogg", False),
        ("h264", "wav", False),
        ("h264", "", False),
        ("h264", "avi", False),
    ],
)
def test_d2_codec_container_rule_is_independent_of_any_profile(
    codec: str, container: str, expected: bool
) -> None:
    assert video_codec_fits_container(codec, container) is expected


def test_d2b_hevc_never_in_mpegts_even_for_hand_built_profiles() -> None:
    hevc = VideoLimit(
        "hevc", (ResolutionLimit(1920, 1080, 30, Evidence.DOCS),), Evidence.DOCS
    )  # no container list at all
    p = CapabilityProfile(
        "x",
        "x",
        True,
        (hevc,),
        (),
        (ContainerLimit("mpegts", Evidence.DOCS), ContainerLimit("mp4", Evidence.DOCS)),
    )
    assert not p.video_in_container("hevc", "mpegts")
    assert p.video_in_container("hevc", "mp4")
    listed = replace(hevc, containers=frozenset({"mpegts", "mp4"}))
    assert not replace(p, video=(listed,)).video_in_container("hevc", "mpegts")


def test_d3_google_tv_hdr_source_is_documented() -> None:
    for profile in (GOOGLE_TV_4K, GOOGLE_TV_STREAMER):
        assert profile.hdr_formats == {HdrFormat.HDR10, HdrFormat.DOLBY_VISION}
        assert any("not on Google's" in v and "HDR" in v for v in profile.verify), profile.id
    # Ultra's HDR is on the page; HD Google TV claims none, so neither needs the line
    assert not any("HDR10 and Dolby Vision on this model" in v for v in GOOGLE_TV_HD.verify)
    assert not any("HDR10 and Dolby Vision on this model" in v for v in ULTRA.verify)


def test_d4_derived_tiers_are_assumed_and_stated_ones_are_docs() -> None:
    def tiers(profile: CapabilityProfile, codec: str) -> dict[tuple[int, int, float], Evidence]:
        limit = profile.video_limit(codec)
        assert limit is not None
        return {(t.width, t.height, t.fps): t.evidence for t in limit.tiers}

    # Google lists H.264 4Kx2K/30 for Google TV: 1080p60 is derived
    assert tiers(GOOGLE_TV_4K, "h264") == {
        (3840, 2160, 30): Evidence.DOCS,
        (1920, 1080, 60): Evidence.ASSUMED,
    }
    assert tiers(GOOGLE_TV_HD, "h264") == {
        (1920, 1080, 30): Evidence.DOCS,
        (1920, 1080, 60): Evidence.ASSUMED,
    }
    # a documented 4K60 entry capped to 1080p60 is still within what Google states
    assert tiers(GOOGLE_TV_HD, "hevc") == {(1920, 1080, 60): Evidence.DOCS}
    assert tiers(GOOGLE_TV_HD, "vp9") == {(1920, 1080, 60): Evidence.DOCS}
    # stated exactly on the page
    assert tiers(GOOGLE_TV_STREAMER, "h264") == {(3840, 2160, 60): Evidence.DOCS}
    assert tiers(GEN3, "h264") == {(1920, 1080, 60): Evidence.DOCS}
    assert tiers(ULTRA, "h264") == {(1920, 1080, 60): Evidence.DOCS}


def test_d4_direct_play_consequences_follow_the_tier_evidence() -> None:
    for profile in (GOOGLE_TV_HD, GOOGLE_TV_4K):
        h264 = _h264(profile)
        assert h264.fits(1920, 1080, 60)  # the box fits ...
        assert not h264.fits_trusted(1920, 1080, 60)  # ... but not on trusted evidence
        assert h264.fits_trusted(1920, 1080, 30)
        assert h264.fits_trusted(1920, 1080, 29.97)
    assert _h264(GOOGLE_TV_4K).fits_trusted(3840, 2160, 30)
    assert _h264(GOOGLE_TV_STREAMER).fits_trusted(3840, 2160, 60)
    hd_hevc = GOOGLE_TV_HD.video_limit("hevc")
    assert hd_hevc is not None and hd_hevc.fits_trusted(1920, 1080, 60)
    # an ASSUMED limit never passes, whatever its tiers say
    assumed = replace(_h264(GEN3), evidence=Evidence.ASSUMED)
    assert assumed.fits(1920, 1080, 30) and not assumed.fits_trusted(1920, 1080, 30)


def test_google_tv_tier_order_is_stable_under_grouping() -> None:
    g = group_profile([GOOGLE_TV_HD])
    assert g.video == GOOGLE_TV_HD.video


# ----------------------------------------------------------------------
# Independent tester checks for M1.1 (models, capability profiles, selection).
#
# Facts are written here from Google's "Supported Media" page (fetched 2026-11-15) and from
# the M0 device spike findings, not copied from the profile code. Tests marked
# ``xfail(strict=True)`` documented defects reported by the M1.1 tester; the
# markers were removed in fix round 1 once the defects were fixed.


SECRET = "SECRET-/home/alice/private/film.mkv"  # noqa: S105


# ---------------------------------------------------------------------------------------------
# Profile facts, written independently from Google's page and the Gen1 findings
# ---------------------------------------------------------------------------------------------

# (profile, h264 level, hevc?, vp9 profiles, av1?, vp8 max (w,h))
GOOGLE_TABLE = [
    (GEN1_2, 41, False, None, False, (1920, 1080)),
    (GEN3, 42, False, None, False, (1920, 1080)),
    (ULTRA, 42, True, {"profile 0", "profile 2"}, False, (3840, 2160)),
    (GOOGLE_TV_HD, 51, True, {"profile 2"}, False, None),
    (GOOGLE_TV_4K, 51, True, {"profile 2"}, False, None),
    (GOOGLE_TV_STREAMER, 52, True, {"profile 2"}, True, None),
]


@pytest.mark.parametrize(
    ("profile", "level", "hevc", "vp9", "av1", "vp8"),
    GOOGLE_TABLE,
    ids=[row[0].id for row in GOOGLE_TABLE],
)
def test_profile_matches_google_page(
    profile: CapabilityProfile,
    level: int,
    hevc: bool,
    vp9: set[str] | None,
    av1: bool,
    vp8: tuple[int, int] | None,
) -> None:
    h264 = profile.video_limit("h264")
    assert h264 is not None
    assert h264.max_level == level
    assert "high" in h264.profiles
    assert h264.max_bit_depth == 8
    assert not h264.allow_interlaced
    assert (profile.video_limit("hevc") is not None) is hevc
    if hevc:
        limit = profile.video_limit("hevc")
        assert limit is not None
        assert limit.max_level == 153  # level 5.1 x 30
        assert {"main", "main 10"} <= limit.profiles
        assert not limit.container_ok("mpegts")
        assert not profile.video_in_container("hevc", "mpegts")
        assert profile.video_in_container("hevc", "mp4")
    v9 = profile.video_limit("vp9")
    if vp9 is None:
        assert v9 is None
    else:
        assert v9 is not None
        assert set(v9.profiles) == vp9
    assert (profile.video_limit("av1") is not None) is av1
    v8 = profile.video_limit("vp8")
    if vp8 is not None:
        assert v8 is not None
        assert v8.max_resolution == vp8
    # AC-3 / E-AC-3 are passthrough everywhere they exist
    for codec in ("ac3", "eac3"):
        a = profile.audio_limit(codec)
        assert a is not None
        assert a.passthrough
    # nothing but Ultra claims 4K via VP8 or lists MPEG-TS as a trusted container
    ts = profile.container_limit("mpegts")
    if ts is not None:
        assert not ts.evidence.direct_ok


def test_gen1_levels_resolution_and_fps_follow_hardware_findings() -> None:
    h264 = GEN1_2.video_limit("h264")
    assert h264 is not None
    assert h264.fits(1920, 1080, 30, hardware_only=True)
    assert h264.fits(1280, 720, 30, hardware_only=True)
    assert not h264.fits(1920, 1080, 60)  # 1080p60 stutters on hardware
    assert not h264.fits(1920, 1080, 59.94)
    assert not h264.fits(3840, 2160, 24)
    assert h264.max_bit_depth == 8  # 10-bit garbled
    assert not h264.allow_interlaced  # combing
    assert h264.level_ok(51, 360)  # 640x360 at level 5.1 played
    assert not h264.level_ok(50, 1080)  # 1080p High at level 5.0 stalled (BF7.3)
    assert GEN1_2.video_limit("hevc") is None
    assert GEN1_2.video_limit("vp9") is None
    assert GEN1_2.container_limit("mpegts") is None
    for codec in ("aac", "mp3", "ac3"):
        a = GEN1_2.audio_limit(codec)
        assert a is not None
        assert a.evidence is Evidence.HARDWARE
    for name in ("mp4", "matroska"):
        c = GEN1_2.container_limit(name)
        assert c is not None
        assert c.evidence is Evidence.HARDWARE


def _hardware_entries(p: CapabilityProfile) -> set[str]:
    found: set[str] = set()
    for v in p.video:
        if v.evidence is Evidence.HARDWARE:
            found.add(f"video:{v.codec}")
        found |= {
            f"tier:{v.codec}:{t.width}x{t.height}@{t.fps:g}"
            for t in v.tiers
            if t.evidence is Evidence.HARDWARE
        }
    found |= {f"audio:{a.codec}" for a in p.audio if a.evidence is Evidence.HARDWARE}
    found |= {f"container:{c.name}" for c in p.containers if c.evidence is Evidence.HARDWARE}
    return found


def test_hardware_evidence_only_where_the_findings_support_it() -> None:
    assert _hardware_entries(GEN1_2) == {
        "video:h264",
        "tier:h264:1920x1080@30",
        "audio:aac",
        "audio:mp3",
        "audio:ac3",
        "container:mp4",
        "container:matroska",
    }
    for p in PROFILES.values():
        if p.id != "gen1_2":
            # a group of Gen1 + something may inherit nothing hardware beyond the weaker side
            assert not _hardware_entries(p) or p is GROUP, p.id
            if p is not GROUP:
                assert not p.hardware_verified
    assert GEN1_2.hardware_verified
    assert not GROUP.hardware_verified  # members' measured_on differ


def test_group_default_has_no_trusted_hardware_claims() -> None:
    assert _hardware_entries(GROUP) == set()
    # changed in fix round 1 (user decision 2026-11-15): the default group supports video (Gen1/2)
    assert GROUP.supports_video is True
    assert {v.codec for v in GROUP.video} == {v.codec for v in GEN1_2.video}


def test_hdr_claims_are_exactly_ultra_and_4k_google_tv() -> None:
    both = {HdrFormat.HDR10, HdrFormat.DOLBY_VISION}
    assert ULTRA.hdr_formats == both
    assert GOOGLE_TV_4K.hdr_formats == both
    assert GOOGLE_TV_STREAMER.hdr_formats == both
    for p in (GEN1_2, GEN3, GOOGLE_TV_HD, AUDIO_ONLY, GROUP):
        assert p.hdr_formats == frozenset()
    for p in PROFILES.values():
        assert not p.supports_hdr(HdrFormat.HLG)
        assert p.supports_hdr(HdrFormat.NONE)


def test_only_streamer_has_av1_and_only_ultra_vp9_profile_0() -> None:
    assert [p.id for p in PROFILES.values() if p.video_limit("av1")] == ["google_tv_streamer"]
    assert [
        p.id
        for p in PROFILES.values()
        if (v := p.video_limit("vp9")) is not None and "profile 0" in v.profiles
    ] == ["ultra"]


def test_no_non_gen1_profile_trusts_matroska_or_mpegts() -> None:
    for p in (GEN3, ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K, GOOGLE_TV_STREAMER):
        for name in ("matroska", "mpegts"):
            c = p.container_limit(name)
            assert c is not None
            assert c.evidence is Evidence.ASSUMED


@pytest.mark.parametrize("profile", list(PROFILES.values()), ids=list(PROFILES))
def test_every_profile_has_verify_list_and_unique_entries(profile: CapabilityProfile) -> None:
    assert profile.verify
    assert len({v.codec for v in profile.video}) == len(profile.video)
    assert len({a.codec for a in profile.audio}) == len(profile.audio)
    assert len({c.name for c in profile.containers}) == len(profile.containers)
    if not profile.supports_video:
        assert profile.video == ()


# --- video-in-container semantics -------------------------------------------------------------

AUDIO_ONLY_CONTAINERS = ["mp3", "ogg", "wav"]


@pytest.mark.parametrize(
    "profile", [GEN1_2, GEN3, ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K], ids=lambda p: p.id
)
@pytest.mark.parametrize("container", AUDIO_ONLY_CONTAINERS)
def test_defect_h264_not_in_audio_only_containers(
    profile: CapabilityProfile, container: str
) -> None:
    assert not profile.video_in_container("h264", container)


def test_video_in_container_core_cases() -> None:
    assert GEN1_2.video_in_container("h264", "mp4")
    assert GEN1_2.video_in_container("h264", "matroska")
    assert not GEN1_2.video_in_container("h264", "mpegts")  # rejected by hardware
    assert not GEN1_2.video_in_container("hevc", "mp4")
    assert not ULTRA.video_in_container("hevc", "mpegts")
    assert not ULTRA.video_in_container("vp8", "mp4")
    assert ULTRA.video_in_container("VP8", "WEBM")  # case-insensitive
    assert not AUDIO_ONLY.video_in_container("h264", "mp4")


def test_defect_hevc_never_in_mpegts_for_hand_built_profile() -> None:
    p = CapabilityProfile(
        "x",
        "x",
        True,
        (VideoLimit("hevc", (ResolutionLimit(1920, 1080, 30, Evidence.DOCS),), Evidence.DOCS),),
        (),
        (ContainerLimit("mpegts", Evidence.DOCS),),
    )
    assert not p.video_in_container("hevc", "mpegts")


# --- VideoLimit boundaries -----------------------------------------------------------------


def test_fits_boundaries_on_gen1() -> None:
    h264 = GEN1_2.video_limit("h264")
    assert h264 is not None
    assert h264.fits(1920, 1080, 30.0)
    assert h264.fits(1920, 1080, 30.1)  # tolerance
    assert not h264.fits(1920, 1080, 30.11)
    assert not h264.fits(1921, 1080, 30.0)
    assert not h264.fits(1920, 1081, 30.0)
    assert h264.fits(1280, 720, 60.0)
    assert not h264.fits(1280, 720, 60.2)
    assert not h264.fits(1281, 720, 60.0)
    assert h264.fits(1920, 1080, None)  # unknown fps is not checked
    assert not h264.fits(1280, 720, 60.0, hardware_only=True)  # 720p60 is docs only
    # a portrait video that fits the pixel box in neither orientation is refused
    assert not h264.fits(1080, 1920, 30.0)


def test_level_and_profile_helpers() -> None:
    strict = GEN3.video_limit("h264")
    lax = GEN1_2.video_limit("h264")
    assert strict is not None
    assert lax is not None
    for level in (None, 0, -99, -1):
        assert strict.level_ok(level)
    assert strict.level_ok(42)
    assert not strict.level_ok(43)
    assert not strict.level_ok(51)
    assert lax.level_ok(51, 360) and lax.level_ok(52, 720)
    assert not lax.level_ok(42, 721) and not lax.level_ok(50, 1080)
    assert not lax.level_ok(51)  # unknown height: the level decides
    assert strict.level_ok(41, 1080) and not strict.level_ok(51, 360)
    assert strict.profile_ok("High")
    assert strict.profile_ok("  high\t")
    assert strict.profile_ok("Constrained Baseline")
    assert not strict.profile_ok("High 10")
    assert not strict.profile_ok("High 4:2:2")
    assert not strict.profile_ok("High  Intra")
    assert not strict.profile_ok(None)
    assert not strict.profile_ok("")
    assert not strict.bit_depth_ok(10)
    assert strict.bit_depth_ok(8)


# ---------------------------------------------------------------------------------------------
# select_profile
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (None, "gen1_2"),
        ("", "gen1_2"),
        ("   ", "gen1_2"),
        ("Chromecast", "gen1_2"),
        ("chromecast", "gen1_2"),
        ("CHROMECAST ULTRA", "ultra"),
        ("  Chromecast   Ultra  ", "ultra"),
        ("Chromecast\u00a0Ultra", "ultra"),
        ("Chromecast\tUltra", "ultra"),
        ("Chromecast Ultra\n", "ultra"),
        ("Google TV Streamer", "google_tv_streamer"),
        ("Chromecast HD", "google_tv_hd"),
        ("Chromecast with Google TV", "google_tv_4k"),
        ("Google Nest Mini", "audio_only"),
        # anything not exactly known falls back to the conservative default
        ("ULTRA", "gen1_2"),
        ("Chromecast Ultra 2", "gen1_2"),
        ("Chromecast\u200bUltra", "gen1_2"),
        ("\uff23\uff48\uff52\uff4f\uff4d\uff45\uff43\uff41\uff53\uff54", "gen1_2"),
        ("Chromecast\x00Ultra", "gen1_2"),
        ("\U0001f4fa", "gen1_2"),
        ("x" * 100_000, "gen1_2"),
    ],
)
def test_model_name_mapping(model: str | None, expected: str) -> None:
    assert select_profile(model).profile.id == expected


@given(st.one_of(st.none(), st.text(max_size=60)), st.one_of(st.none(), st.text(max_size=12)))
def test_select_profile_never_raises_without_override(
    model: str | None, cast_type: str | None
) -> None:
    sel = select_profile(model, cast_type)
    assert sel.profile in PROFILES.values()
    assert sel.source is not SelectionSource.OVERRIDE


@pytest.mark.parametrize("override", ["", " ", "\n", "\t "])
def test_blank_override_is_no_override(override: str) -> None:
    sel = select_profile("Chromecast Ultra", override=override)
    assert (sel.profile.id, sel.source) == ("ultra", SelectionSource.MODEL)


@pytest.mark.parametrize("override", ["ULTRA", "ultra\n", " Ultra ", "uLtRa"])
def test_override_is_trimmed_and_case_insensitive(override: str) -> None:
    sel = select_profile("Chromecast", override=override)
    assert (sel.profile.id, sel.source) == ("ultra", SelectionSource.OVERRIDE)


@pytest.mark.parametrize(
    "override", ["nope", "\uff55\uff4c\uff54\uff52\uff41", "ultra\x00", "gen1", "gen1-2", SECRET]
)
def test_unknown_override_raises_without_echoing_it(override: str) -> None:
    with pytest.raises(UnknownProfileError) as info:
        select_profile("Chromecast", override=override)
    assert "SECRET" not in str(info.value)
    assert "alice" not in str(info.value)
    assert info.value.code == "unknown_profile"


def test_override_naming_group_and_precedence() -> None:
    assert select_profile("Chromecast", override="group").profile is GROUP
    # override beats cast_type, cast_type beats the model name
    assert select_profile("Chromecast", "group", override="gen3").profile is GEN3
    assert select_profile("Chromecast Ultra", "audio").profile is AUDIO_ONLY
    assert select_profile("Chromecast Ultra", " GROUP ").profile is GROUP
    assert select_profile("Chromecast Ultra", "cast").profile is ULTRA
    assert select_profile("Chromecast Ultra", None).profile is ULTRA
    assert select_profile("Mystery", "").source is SelectionSource.DEFAULT


def test_profiles_mapping_rejects_set_and_delete() -> None:
    with pytest.raises(TypeError):
        PROFILES["x"] = GEN1_2  # type: ignore[index]
    with pytest.raises(TypeError):
        del PROFILES["gen1_2"]  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------------------------
# group_profile: never allows more than any member (hand-built profiles)
# ---------------------------------------------------------------------------------------------

ev = st.sampled_from(list(Evidence))
tier_st = st.builds(
    ResolutionLimit,
    st.integers(1, 4000),
    st.integers(1, 3000),
    st.sampled_from([24.0, 30.0, 50.0, 60.0, 120.0]),
    ev,
)
profile_names = st.sampled_from(["high", "main", "baseline", "main 10", "profile 0", "profile 2"])
video_st = st.builds(
    VideoLimit,
    st.just("h264"),
    st.lists(tier_st, min_size=1, max_size=3).map(tuple),
    ev,
    st.frozensets(profile_names, max_size=4),
    st.one_of(st.none(), st.integers(30, 60)),
    st.booleans(),
    st.integers(8, 12),
    st.booleans(),
    st.frozensets(st.sampled_from(["mp4", "matroska", "webm"]), max_size=3),
)


def _profile(
    pid: str, video: VideoLimit | None, ac3: bool, pt: bool, ev_: Evidence, hdr: bool
) -> CapabilityProfile:
    from chromecastplaylist.core.devices import AudioLimit

    return CapabilityProfile(
        pid,
        pid,
        video is not None,
        (video,) if video else (),
        (AudioLimit("ac3", 6, ev_, passthrough=pt), AudioLimit("aac", 2, ev_))
        if ac3
        else (AudioLimit("aac", 2, ev_),),
        (ContainerLimit("mp4", ev_), ContainerLimit("matroska", ev_)),
        frozenset({HdrFormat.HDR10}) if hdr else frozenset(),
    )


profile_st = st.builds(
    _profile,
    st.just("m"),
    st.one_of(st.none(), video_st),
    st.booleans(),
    st.booleans(),
    ev,
    st.booleans(),
)


@settings(max_examples=300, deadline=None)
@given(
    members=st.lists(profile_st, min_size=1, max_size=4),
    width=st.integers(1, 4000),
    height=st.integers(1, 3000),
    fps=st.one_of(st.none(), st.sampled_from([23.976, 24.0, 29.97, 30.0, 50.0, 59.94, 60.0])),
    prof=st.one_of(st.none(), profile_names),
    level=st.one_of(st.none(), st.integers(-99, 80)),
    depth=st.integers(8, 12),
)
def test_group_never_allows_more_than_any_member_hand_built(
    members: list[CapabilityProfile],
    width: int,
    height: int,
    fps: float | None,
    prof: str | None,
    level: int | None,
    depth: int,
) -> None:
    g = group_profile(members)
    gv = g.video_limit("h264")
    if gv is not None:
        for m in members:
            mv = m.video_limit("h264")
            assert mv is not None and m.supports_video
            if gv.fits(width, height, fps):
                assert mv.fits(width, height, fps)
            if gv.profile_ok(prof):
                assert mv.profile_ok(prof)
            if gv.level_ok(level):
                assert mv.level_ok(level)
            if gv.bit_depth_ok(depth):
                assert mv.bit_depth_ok(depth)
            for c in ("mp4", "matroska", "webm"):
                if gv.container_ok(c):
                    assert mv.container_ok(c)
            assert (not gv.allow_interlaced) or mv.allow_interlaced
            assert gv.evidence.rank <= mv.evidence.rank
    else:
        # dropped video must be justified: someone lacks it, or tiers/profiles do not overlap
        pass
    if g.supports_video:
        assert all(m.supports_video for m in members)
    for a in g.audio:
        for m in members:
            ma = m.audio_limit(a.codec)
            assert ma is not None
            assert a.max_channels <= ma.max_channels
            assert a.evidence.rank <= ma.evidence.rank
            assert (not ma.passthrough) or a.passthrough  # passthrough flag is never lost
    assert g.hdr_formats <= frozenset.intersection(*(m.hdr_formats for m in members))
    for c in g.containers:
        for m in members:
            mc = m.container_limit(c.name)
            assert mc is not None
            assert c.evidence.rank <= mc.evidence.rank


def test_group_duplicates_and_single_member_are_idempotent() -> None:
    once = group_profile((GEN3,))
    twice = group_profile((GEN3, GEN3, GEN3))
    for g in (once, twice):
        assert g.video == GEN3.video
        assert g.audio == GEN3.audio
        assert g.containers == GEN3.containers
        assert g.id == "group"
    assert group_profile((GEN1_2, GEN1_2)).hardware_verified  # same measured_on survives
    assert not group_profile((GEN1_2, GEN3)).hardware_verified


def test_group_of_eight_mixed_members_is_commutative_for_limits() -> None:
    members = [GEN1_2, GEN3, ULTRA, GOOGLE_TV_HD, GOOGLE_TV_4K, GOOGLE_TV_STREAMER, GEN3, ULTRA]
    a = group_profile(members)
    b = group_profile(list(reversed(members)))
    assert {v.codec for v in a.video} == {v.codec for v in b.video} == {"h264"}
    h = a.video_limit("h264")
    assert h is not None
    assert h.max_level == 41
    assert h.fits(1920, 1080, 30)
    assert not h.fits(1920, 1080, 60)
    assert a.hdr_formats == frozenset()
    assert {c.name for c in a.containers} == {c.name for c in b.containers}
    assert a.audio_limit("ac3") is not None and a.audio_limit("ac3").passthrough  # type: ignore[union-attr]


def test_group_with_empty_video_member_has_no_video() -> None:
    g = group_profile((ULTRA, AUDIO_ONLY))
    assert not g.supports_video
    assert g.video == ()
    assert not g.video_in_container("h264", "mp4")


def test_group_without_members_is_an_error() -> None:
    with pytest.raises(Exception) as info:
        group_profile(())
    assert getattr(info.value, "code", None) == "profile_invalid"


# ----------------------------------------------------------------------
# Tester re-check of M1.1 after fix round 1.
#
# Independent attacks on the D1-D4 fixes, the new ``video_codec_fits_container`` and
# ``VideoLimit.fits_trusted``, and the Gen1/2-equivalent default ``GROUP`` profile.

_BUILTIN = list(PROFILES.values())
_CODECS = ["h264", "hevc", "vp8", "vp9", "av1", "mpeg2video", "mpeg4", "H264", "HEVC", "", "x"]
_CONTAINERS = [
    "mp4",
    "mov",
    "matroska",
    "webm",
    "mpegts",
    "mp3",
    "ogg",
    "wav",
    "flac",
    "avi",
    "mpeg",
    "unknown",
    "MP4",
    "MPEGTS",
    "",
    " mp4",
    "matroska,webm",
    "mov,mp4,m4a,3gp,3g2,mj2",
    "mp4\x00",
]


# ------------------------------------------------------------------------------------------
# D2 / D2b: video_codec_fits_container and video_in_container
# ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("codec", _CODECS)
@pytest.mark.parametrize("container", _CONTAINERS)
def test_rule_function_never_puts_video_in_non_video_containers(codec: str, container: str) -> None:
    ok = video_codec_fits_container(codec, container)
    if ok:
        assert container.lower() in {"mp4", "mov", "matroska", "webm", "mpegts"}
        if container.lower() == "webm":
            assert codec.lower() in {"vp8", "vp9", "av1"}
        if container.lower() == "mpegts":
            assert codec.lower() != "hevc"


def test_rule_function_exact_table_for_known_codecs() -> None:
    yes = {
        ("h264", "mp4"),
        ("h264", "mov"),
        ("h264", "matroska"),
        ("h264", "mpegts"),
        ("hevc", "mp4"),
        ("hevc", "mov"),
        ("hevc", "matroska"),
    }
    for codec in ("vp8", "vp9", "av1"):
        for c in ("mp4", "mov", "matroska", "webm", "mpegts"):
            yes.add((codec, c))
    for codec, container in itertools.product(("h264", "hevc", "vp8", "vp9", "av1"), _CONTAINERS):
        assert video_codec_fits_container(codec, container) == (
            (codec, container.lower()) in yes
        ), (codec, container)


@pytest.mark.parametrize("profile", _BUILTIN, ids=lambda p: p.id)
def test_every_builtin_profile_respects_the_rule(profile: CapabilityProfile) -> None:
    for v in profile.video:
        for c in _CONTAINERS:
            if profile.video_in_container(v.codec, c):
                assert video_codec_fits_container(v.codec, c)
                assert profile.container_limit(c) is not None
                assert v.container_ok(c.lower())
    for codec, c in itertools.product(_CODECS, ("mp3", "ogg", "wav", "flac", "avi", "unknown")):
        assert not profile.video_in_container(codec, c)
    assert not profile.video_in_container("hevc", "mpegts")
    assert not profile.video_in_container("h264", "webm")
    assert not profile.video_in_container("hevc", "webm")


@pytest.mark.parametrize("profile", _BUILTIN, ids=lambda p: p.id)
def test_video_in_container_is_case_insensitive_and_unknown_codec_false(
    profile: CapabilityProfile,
) -> None:
    for v in profile.video:
        for c in profile.containers:
            assert profile.video_in_container(v.codec.upper(), c.name.upper()) == (
                profile.video_in_container(v.codec, c.name)
            )
    assert not profile.video_in_container("nonsense", "mp4")
    assert not profile.video_in_container("", "")


_NAMES = ["mp4", "mov", "matroska", "webm", "mpegts", "mp3", "ogg", "wav", "avi"]
_VC = ["h264", "hevc", "vp8", "vp9", "av1"]
_names = st.sampled_from(_NAMES)
_vcodecs = st.sampled_from(_VC)
_tier = st.builds(
    ResolutionLimit,
    st.integers(16, 8192),
    st.integers(16, 4320),
    st.sampled_from([24.0, 30.0, 60.0]),
    st.sampled_from(list(Evidence)),
)
_limit = st.builds(
    VideoLimit,
    _vcodecs,
    st.lists(_tier, min_size=1, max_size=3).map(tuple),
    st.sampled_from(list(Evidence)),
    containers=st.frozensets(_names, max_size=9),
)


@st.composite
def _profiles(draw: st.DrawFn) -> CapabilityProfile:
    limits = draw(st.lists(_limit, max_size=4, unique_by=lambda v: v.codec))
    conts = draw(st.lists(_names, max_size=9, unique=True))
    return CapabilityProfile(
        id="hb",
        display_name="hb",
        supports_video=bool(limits),
        video=tuple(limits),
        audio=(),
        containers=tuple(ContainerLimit(n, draw(st.sampled_from(list(Evidence)))) for n in conts),
    )


@settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(_profiles())
def test_hand_built_profiles_can_never_violate_the_rule(profile: CapabilityProfile) -> None:
    for codec, c in itertools.product(_VC, _NAMES):
        if profile.video_in_container(codec, c):
            assert video_codec_fits_container(codec, c)


@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(_profiles(), _profiles())
def test_group_of_hand_built_profiles_keeps_the_rule(
    a: CapabilityProfile, b: CapabilityProfile
) -> None:
    g = group_profile([a, b])
    for v in g.video:
        for c in ("mp3", "ogg", "wav", "avi"):
            assert not g.video_in_container(v.codec, c)
        assert not g.video_in_container("hevc", "mpegts")
        assert not g.video_in_container(v.codec, "webm") or v.codec in {"vp8", "vp9", "av1"}


# ------------------------------------------------------------------------------------------
# fits_trusted
# ------------------------------------------------------------------------------------------

_SIZES = [(1, 1), (640, 360), (1280, 720), (1920, 1080), (1921, 1080), (3840, 2160), (4096, 2160)]
_FPS = [None, 1.0, 24.0, 29.97, 30.0, 30.1, 30.11, 50.0, 59.94, 60.0, 60.1, 60.11, 120.0]


@pytest.mark.parametrize("profile", _BUILTIN, ids=lambda p: p.id)
def test_fits_trusted_is_never_looser_than_fits(profile: CapabilityProfile) -> None:
    for v in profile.video:
        for (w, h), fps in itertools.product(_SIZES, _FPS):
            if v.fits_trusted(w, h, fps):
                assert v.fits(w, h, fps), (profile.id, v.codec, w, h, fps)
                assert v.evidence.direct_ok
            # hardware_only is stricter still
            if v.fits(w, h, fps, hardware_only=True):
                assert v.fits(w, h, fps)


def test_fits_trusted_exact_google_tv_consequences() -> None:
    # derived 1080p60 H.264 is box-fit but not trusted; 1080p30 is trusted
    for p in (GOOGLE_TV_HD, GOOGLE_TV_4K):
        h264 = p.video_limit("h264")
        assert h264 is not None
        assert h264.fits(1920, 1080, 60.0)
        assert not h264.fits_trusted(1920, 1080, 60.0)
        assert h264.fits_trusted(1920, 1080, 30.0)
        assert h264.fits_trusted(1920, 1080, None)
        assert not h264.fits_trusted(1920, 1080, 59.94)
    assert GOOGLE_TV_4K.video_limit("h264").fits_trusted(3840, 2160, 30.0)  # type: ignore[union-attr]
    assert not GOOGLE_TV_4K.video_limit("h264").fits_trusted(3840, 2160, 60.0)  # type: ignore[union-attr]
    # Ultra / Gen3 H.264 1080p60 are documented and stay trusted
    for p in (ULTRA, GEN3, GOOGLE_TV_STREAMER):
        h264 = p.video_limit("h264")
        assert h264 is not None
        assert h264.fits_trusted(1920, 1080, 60.0)


def test_fits_trusted_hand_built_assumed_limit_or_tier() -> None:
    t_docs = ResolutionLimit(1920, 1080, 30, Evidence.DOCS)
    t_asm = ResolutionLimit(1920, 1080, 60, Evidence.ASSUMED)
    assert not VideoLimit("h264", (t_docs,), Evidence.ASSUMED).fits_trusted(1280, 720, 24)
    assert not VideoLimit("h264", (t_asm,), Evidence.DOCS).fits_trusted(1280, 720, 24)
    assert not VideoLimit("h264", (t_asm,), Evidence.HARDWARE).fits_trusted(1280, 720, 24)
    both = VideoLimit("h264", (t_asm, t_docs), Evidence.DOCS)
    assert both.fits_trusted(1920, 1080, 30)
    assert not both.fits_trusted(1920, 1080, 31)  # only the assumed tier covers this
    assert not both.fits_trusted(1920, 1080, 60)
    # no tiers at all
    assert not VideoLimit("h264", (), Evidence.HARDWARE).fits_trusted(1, 1, None)


# ------------------------------------------------------------------------------------------
# Default GROUP
# ------------------------------------------------------------------------------------------


def _down(e: Evidence) -> Evidence:
    return Evidence.DOCS if e is Evidence.HARDWARE else e


def test_group_equals_gen1_2_field_by_field_except_evidence_and_id() -> None:
    g, s = GROUP, GEN1_2
    assert g.supports_video is True and s.supports_video is True
    assert g.id == "group"
    assert g.hdr_formats == s.hdr_formats == frozenset()
    assert g.measured_on is None and not g.hardware_verified
    assert [v.codec for v in g.video] == [v.codec for v in s.video]
    for gv, sv in zip(g.video, s.video, strict=True):
        assert gv.profiles == sv.profiles
        assert gv.max_level == sv.max_level
        assert gv.level_free_height == sv.level_free_height
        assert gv.max_bit_depth == sv.max_bit_depth
        assert gv.allow_interlaced == sv.allow_interlaced
        assert gv.containers == sv.containers
        assert gv.evidence is _down(sv.evidence)
        assert sorted((t.width, t.height, t.fps, _down(t.evidence)) for t in sv.tiers) == sorted(
            (t.width, t.height, t.fps, t.evidence) for t in gv.tiers
        )
    assert [(a.codec, a.max_channels, a.passthrough, a.evidence) for a in g.audio] == [
        (a.codec, a.max_channels, a.passthrough, _down(a.evidence)) for a in s.audio
    ]
    assert [(c.name, c.evidence) for c in g.containers] == [
        (c.name, _down(c.evidence)) for c in s.containers
    ]
    for ac in ("ac3", "eac3"):
        lim = g.audio_limit(ac)
        assert lim is not None and lim.passthrough
    # no HEVC, VP9, AV1, mpegts
    for codec in ("hevc", "vp9", "av1"):
        assert g.video_limit(codec) is None
    assert g.container_limit("mpegts") is None
    assert g.video_limit("h264").fits(1920, 1080, 30)  # type: ignore[union-attr]
    assert not g.video_limit("h264").fits(1920, 1080, 60)  # type: ignore[union-attr]
    assert not g.video_limit("h264").fits(1280, 720, 61)  # type: ignore[union-attr]


def test_group_has_no_hardware_entries_anywhere_and_is_not_mutated_gen1() -> None:
    for v in GROUP.video:
        assert v.evidence is not Evidence.HARDWARE
        assert all(t.evidence is not Evidence.HARDWARE for t in v.tiers)
    assert all(a.evidence is not Evidence.HARDWARE for a in GROUP.audio)
    assert all(c.evidence is not Evidence.HARDWARE for c in GROUP.containers)
    # Gen1 itself keeps its measurements
    assert GEN1_2.hardware_verified
    assert GEN1_2.video_limit("h264").evidence is Evidence.HARDWARE  # type: ignore[union-attr]
    assert GEN1_2.container_limit("matroska").evidence is Evidence.HARDWARE  # type: ignore[union-attr]
    assert any("group" in line.lower() and "never run" in line for line in GROUP.verify)


def test_group_still_direct_plays_the_gen1_headline_case() -> None:
    h264 = GROUP.video_limit("h264")
    assert h264 is not None
    assert h264.fits_trusted(1920, 1080, 30.0)
    assert GROUP.video_in_container("h264", "mp4")
    assert GROUP.video_in_container("h264", "matroska")
    assert not GROUP.video_in_container("h264", "mpegts")
    assert not GROUP.video_in_container("h264", "webm")
    assert GROUP.video_in_container("vp8", "webm")
    assert not GROUP.video_in_container("vp8", "mp4")


def test_group_selection_paths() -> None:
    assert select_profile("Anything", "group").profile is GROUP
    assert select_profile(None, " GROUP ").profile is GROUP
    assert select_profile("Chromecast Ultra", "group").profile is GROUP
    assert select_profile("Chromecast", "audio", override="group").profile is GROUP
    assert select_profile("Chromecast", "group", override="ultra").profile is ULTRA


def test_group_profile_member_semantics_unchanged() -> None:
    assert group_profile([GEN1_2, AUDIO_ONLY]).supports_video is False
    assert group_profile([GEN1_2, AUDIO_ONLY]).video == ()
    assert group_profile([GROUP, AUDIO_ONLY]).video == ()
    single = group_profile([GEN1_2])
    assert single.supports_video and single.measured_on == GEN1_2.measured_on


def _trusted_direct(p: CapabilityProfile, codec: str, w: int, h: int, fps: float | None) -> bool:
    v = p.video_limit(codec)
    return v is not None and v.fits_trusted(w, h, fps)


@pytest.mark.parametrize("n", [1, 2, 3])
def test_group_trust_never_exceeds_any_member(n: int) -> None:
    for members in itertools.combinations_with_replacement(_BUILTIN, n):
        g = group_profile(list(members))
        if any(not m.supports_video for m in members):
            assert g.video == ()
        for v in g.video:
            for (w, h), fps in itertools.product(_SIZES, _FPS):
                if v.fits_trusted(w, h, fps):
                    for m in members:
                        assert _trusted_direct(m, v.codec, w, h, fps), (
                            [x.id for x in members],
                            v.codec,
                            w,
                            h,
                            fps,
                        )
                if v.fits(w, h, fps):
                    for m in members:
                        mv = m.video_limit(v.codec)
                        assert mv is not None and mv.fits(w, h, fps)
            for c in g.containers:
                if g.video_in_container(v.codec, c.name):
                    for m in members:
                        assert m.video_in_container(v.codec, c.name)
                        mc = m.container_limit(c.name)
                        assert mc is not None and mc.evidence.rank >= c.evidence.rank
        for a in g.audio:
            for m in members:
                ma = m.audio_limit(a.codec)
                assert ma is not None and a.max_channels <= ma.max_channels
                assert a.evidence.rank <= ma.evidence.rank
        assert g.hdr_formats <= frozenset.intersection(*(m.hdr_formats for m in members))
        assert not g.hardware_verified or all(m.hardware_verified for m in members)


def test_group_of_group_is_idempotent_for_capabilities() -> None:
    g2 = group_profile([GROUP, GROUP])
    assert g2.video == GROUP.video
    assert g2.audio == GROUP.audio
    assert g2.containers == GROUP.containers


def test_group_with_google_tv_hd_has_assumed_1080p60_untrusted() -> None:
    g = group_profile([GEN1_2, GOOGLE_TV_HD])
    h264 = g.video_limit("h264")
    assert h264 is not None
    assert not h264.fits_trusted(1920, 1080, 60.0)
    assert not h264.fits(1920, 1080, 60.0)  # Gen1 caps at 30 anyway
    assert h264.fits_trusted(1920, 1080, 30.0)


# ------------------------------------------------------------------------------------------
# D3 / D4 documentation and evidence
# ------------------------------------------------------------------------------------------


def test_d3_hdr_claims_are_documented_where_not_on_google_page() -> None:
    for p in (GOOGLE_TV_4K, GOOGLE_TV_STREAMER):
        assert p.hdr_formats
        assert any("HDR" in v and "not on Google" in v for v in p.verify), p.id
    assert not any("not on Google" in v and "HDR" in v for v in ULTRA.verify)
    assert not any("HDR" in v and "not on Google" in v for v in GOOGLE_TV_HD.verify)


def test_d4_assumed_tiers_are_exactly_the_derived_1080p60_h264() -> None:
    assumed: set[str] = set()
    for p in _BUILTIN:
        for v in p.video:
            if v.evidence is Evidence.ASSUMED:
                assumed.add(f"{p.id}:{v.codec}:limit")
            for t in v.tiers:
                if t.evidence is Evidence.ASSUMED:
                    assumed.add(f"{p.id}:{v.codec}:{t.width}x{t.height}@{t.fps:g}")
    assert assumed == {
        "google_tv_hd:h264:1920x1080@60",
        "google_tv_4k:h264:1920x1080@60",
    }


def test_d4_hevc_vp9_on_google_tv_hd_are_documented_entries_capped_not_widened() -> None:
    """Opinion check: the HD profile's HEVC/VP9 tiers never exceed the 4K profile's tiers."""
    for codec in ("hevc", "vp9"):
        hd = GOOGLE_TV_HD.video_limit(codec)
        k4 = GOOGLE_TV_4K.video_limit(codec)
        assert hd is not None and k4 is not None
        assert hd.profiles == k4.profiles
        assert hd.max_level == k4.max_level
        for t in hd.tiers:
            assert any(
                t.width <= u.width and t.height <= u.height and t.fps <= u.fps for u in k4.tiers
            )
            assert t.width * t.height <= 1920 * 1080
