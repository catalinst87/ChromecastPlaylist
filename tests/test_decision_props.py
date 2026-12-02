"""M1.3.5: property tests for the decision engine (hypothesis).

Random files against the built-in profiles, with random entries downgraded to ``ASSUMED``. The
oracle (``tests/oracle.py``) is written from the profile data, independent of ``core/decision.py``.
"""

from dataclasses import replace

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from chromecastplaylist.core.decision import PlanChoices, plan
from chromecastplaylist.core.devices import PROFILES, CapabilityProfile, Evidence
from chromecastplaylist.core.errors import PlanError
from chromecastplaylist.core.models import (
    COPY,
    HdrFormat,
    MediaInfo,
    PlayMode,
    PlayPlan,
)
from chromecastplaylist.core.reasons import known_codes, split_reason
from helpers.decision_props import choices_strategy, media_files
from oracle import audio_problems, copy_problems, direct_problems, video_problems

SETTINGS = settings(max_examples=600, deadline=None, suppress_health_check=[HealthCheck.too_slow])


def weakened(profile: CapabilityProfile, flags: list[bool]) -> CapabilityProfile:
    """The profile with entries randomly downgraded to ``ASSUMED`` (``flags`` cycles)."""
    pool = iter(flags * 100)

    def pick(evidence: Evidence) -> Evidence:
        return Evidence.ASSUMED if next(pool) else evidence

    return replace(
        profile,
        video=tuple(
            replace(
                v,
                evidence=pick(v.evidence),
                tiers=tuple(replace(t, evidence=pick(t.evidence)) for t in v.tiers),
            )
            for v in profile.video
        ),
        audio=tuple(replace(a, evidence=pick(a.evidence)) for a in profile.audio),
        containers=tuple(replace(c, evidence=pick(c.evidence)) for c in profile.containers),
    )


@st.composite
def profiles(draw: st.DrawFn) -> CapabilityProfile:
    base = draw(st.sampled_from(list(PROFILES.values())))
    if draw(st.booleans()):
        return base
    return weakened(base, draw(st.lists(st.booleans(), min_size=1, max_size=12)))


def playable(media: MediaInfo, profile: CapabilityProfile) -> bool:
    return bool(media.audio) or (bool(media.video) and profile.supports_video)


@SETTINGS
@given(media_files(), profiles(), choices_strategy)
def test_plan_is_total_valid_and_deterministic(
    media: MediaInfo, profile: CapabilityProfile, choices: PlanChoices
) -> None:
    if not playable(media, profile):
        try:
            plan(media, profile, choices)
        except PlanError:
            return
        raise AssertionError("an unplayable file produced a plan")
    result = plan(media, profile, choices)
    assert plan(media, profile, choices) == result
    assert plan(MediaInfo.from_dict(media.to_dict()), profile, choices) == result
    assert PlayPlan.from_dict(result.to_dict()) == result

    videos = {v.index for v in media.video}
    audios = {a.index for a in media.audio}
    assert result.video_index is None or result.video_index in videos
    assert result.audio_index is None or result.audio_index in audios
    if media.audio:
        assert result.audio_index is not None
    if media.video and profile.supports_video:
        assert result.video_index is not None
    if not profile.supports_video:
        assert result.video_index is None and result.mode is not PlayMode.VIDEO_TRANSCODE
    if choices.audio_index in audios:
        assert result.audio_index == choices.audio_index
    assert result.reasons
    assert all(split_reason(r)[0] in known_codes() for r in result.reasons)
    assert (result.mode is PlayMode.DIRECT) == (result.reasons[-1] == "direct_play")
    assert len(result.explain()) == len(result.reasons)
    assert result.container not in {"mpegts", "mov"}


@SETTINGS
@given(media_files(), profiles(), choices_strategy)
def test_direct_play_is_never_chosen_for_anything_unsupported(
    media: MediaInfo, profile: CapabilityProfile, choices: PlanChoices
) -> None:
    if not playable(media, profile):
        return
    result = plan(media, profile, choices)
    if result.mode is PlayMode.DIRECT:
        assert direct_problems(media, profile, result) == []
        assert result.video_codec == COPY and result.audio_codec == COPY


@SETTINGS
@given(media_files(), profiles(), choices_strategy)
def test_copied_streams_are_always_acceptable_in_the_output_container(
    media: MediaInfo, profile: CapabilityProfile, choices: PlanChoices
) -> None:
    if not playable(media, profile):
        return
    result = plan(media, profile, choices)
    if "no_container_fits" in result.reasons:
        # last resort: the profile trusts no container for these streams; MP4 is used anyway
        assert result.container == "mp4"
        assert result.mode in (PlayMode.VIDEO_TRANSCODE, PlayMode.AUDIO_TRANSCODE)
    elif result.mode in (PlayMode.REMUX, PlayMode.AUDIO_TRANSCODE):
        assert copy_problems(media, profile, result) == []
    if result.mode is PlayMode.VIDEO_TRANSCODE:
        assert (result.video_codec, result.container) == ("h264", "mp4")
        assert result.video_index is not None
        selected = next(v for v in media.video if v.index == result.video_index)
        assert result.deinterlace == selected.interlaced
        assert result.tone_map == (selected.hdr is not HdrFormat.NONE)
        if result.audio_codec == COPY and result.audio_index is not None:
            assert audio_problems(media, profile, result.audio_index) == []
    if result.audio_codec != COPY:
        assert result.audio_codec in ("aac", "ac3")
        assert result.audio_channels in (1, 2, 6)
        assert (result.audio_codec == "ac3") == (result.audio_channels == 6)


@SETTINGS
@given(media_files(), profiles())
def test_a_stream_that_fails_the_oracle_is_never_copied(
    media: MediaInfo, profile: CapabilityProfile
) -> None:
    if not playable(media, profile):
        return
    result = plan(media, profile)
    if result.video_index is not None and video_problems(media, profile, result.video_index):
        assert result.mode is PlayMode.VIDEO_TRANSCODE
    if (
        result.audio_index is not None
        and audio_problems(media, profile, result.audio_index)
        and result.mode is not PlayMode.VIDEO_TRANSCODE
    ):
        assert result.mode is PlayMode.AUDIO_TRANSCODE
    if (
        result.mode is PlayMode.VIDEO_TRANSCODE
        and result.audio_index is not None
        and audio_problems(media, profile, result.audio_index)
    ):
        assert result.audio_codec != COPY


@SETTINGS
@given(media_files(), st.sampled_from(list(PROFILES.values())), st.data())
def test_burn_in_always_reencodes_video_when_the_stream_and_picture_exist(
    media: MediaInfo, profile: CapabilityProfile, data: st.DataObject
) -> None:
    if not (media.video and media.subtitles and profile.supports_video):
        return
    index = data.draw(st.sampled_from([s.index for s in media.subtitles]))
    result = plan(media, profile, PlanChoices(burn_subtitle_index=index))
    assert result.mode is PlayMode.VIDEO_TRANSCODE
    assert result.burn_subtitle_index == index
