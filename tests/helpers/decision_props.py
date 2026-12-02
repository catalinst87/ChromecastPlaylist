"""Hypothesis strategies for the decision engine (``core/decision.py``)."""

from itertools import count
from pathlib import Path

from hypothesis import strategies as st

from chromecastplaylist.core.decision import PlanChoices, SurroundMode
from chromecastplaylist.core.models import (
    AudioStream,
    HdrFormat,
    MediaInfo,
    VideoStream,
)
from decision_helpers import CONTAINER_NAMES, audio, subtitle, video

CODECS = ["h264", "hevc", "vp8", "vp9", "av1", "mpeg2video", "mpeg4", "vc1", "H264"]


PROFILE_NAMES = [
    None, "High", "Main", "Baseline", "Constrained Baseline", "High 10", "High 4:2:2",
    "Main 10", "Profile 0", "Profile 2", "0", "", "weird <b>",
]  # fmt: skip


PIX_FMTS = [None, "yuv420p", "yuv420p10le", "yuv422p", "yuv444p", "nv12", "gbrp", "yuvj420p"]


AUDIO_CODECS = [
    "aac",
    "mp3",
    "ac3",
    "eac3",
    "dts",
    "truehd",
    "flac",
    "opus",
    "vorbis",
    "mp2",
    "pcm_s16le",
]


fps_values = st.one_of(
    st.none(),
    st.sampled_from(
        [
            24.0,
            30.0,
            60.0,
            60.0,
            12.0,
            23.976,
            24.0,
            25.0,
            29.97,
            30.0,
            30.05,
            30.2,
            50.0,
            59.94,
            60.0,
            120.0,
        ]
    ),
    st.floats(min_value=0.1, max_value=300, allow_nan=False),
)


dimensions = st.sampled_from(
    [
        (0, 0),
        (1920, 1080),
        (1920, 1080),
        (3840, 2160),
        (320, 180),
        (640, 360),
        (1280, 720),
        (1920, 1080),
        (1920, 1088),
        (2560, 1440),
        (3840, 2160),
        (4096, 2160),
        (7680, 4320),
    ]
)


LIKELY_CONTAINERS = ["mp4"] * 6 + ["matroska"] * 3 + ["webm"]


GOOD_PROFILE = {
    "h264": "High",
    "hevc": "Main 10",
    "vp9": "Profile 2",
    "vp8": "0",
    "av1": "Main",
}


@st.composite
def video_streams(draw: st.DrawFn, index: int) -> VideoStream:
    """Half the streams are "clean" (only size, rate and codec vary), half are fully random."""
    width, height = draw(dimensions)
    codec = draw(st.sampled_from(CODECS))
    if draw(st.booleans()):
        return video(
            codec,
            width,
            height,
            draw(fps_values),
            profile=GOOD_PROFILE.get(codec.lower(), "Main"),
            level=draw(st.sampled_from([41, 42, 51, 153])),
            bit_depth=draw(st.sampled_from([8, 8, 10])),
            index=index,
            default=draw(st.booleans()),
        )
    return video(
        codec,
        width,
        height,
        draw(fps_values),
        profile=draw(st.sampled_from(PROFILE_NAMES)),
        level=draw(
            st.one_of(st.none(), st.sampled_from([-99, 0, 1, 30, 40, 41, 42, 51, 52, 93, 153, 186]))
        ),
        pix_fmt=draw(st.sampled_from(PIX_FMTS)),
        bit_depth=draw(st.sampled_from([8, 8, 10, 12])),
        interlaced=draw(st.booleans()),
        hdr=draw(st.sampled_from(list(HdrFormat))),
        index=index,
        default=draw(st.booleans()),
    )


@st.composite
def audio_streams(draw: st.DrawFn, index: int) -> AudioStream:
    clean = draw(st.booleans())
    return audio(
        draw(st.sampled_from(["aac", "ac3", "mp3"] if clean else AUDIO_CODECS)),
        draw(st.sampled_from([2, 2, 6]) if clean else st.integers(0, 8)),
        index=index,
        default=draw(st.booleans()),
    )


@st.composite
def media_files(draw: st.DrawFn) -> MediaInfo:
    indexes = count(draw(st.integers(0, 2)))
    videos = tuple(
        draw(video_streams(next(indexes))) for _ in range(draw(st.sampled_from([1, 1, 1, 1, 0, 2])))
    )
    audios = tuple(
        draw(audio_streams(next(indexes))) for _ in range(draw(st.sampled_from([1, 1, 1, 0, 2, 3])))
    )
    subs = tuple(
        subtitle(next(indexes), is_text=draw(st.booleans())) for _ in range(draw(st.integers(0, 2)))
    )
    container = draw(st.sampled_from([*sorted(CONTAINER_NAMES), *LIKELY_CONTAINERS]))
    format_name, suffix = CONTAINER_NAMES[container]
    return MediaInfo(
        path=Path("/library") / f"file{suffix}",
        format_name=format_name,
        size=1,
        video=videos,
        audio=audios,
        subtitles=subs,
        faststart=draw(st.sampled_from([None, True, False])),
    )


choices_strategy = st.builds(
    PlanChoices,
    audio_index=st.one_of(st.none(), st.integers(-1, 9)),
    surround=st.sampled_from(list(SurroundMode)),
    burn_subtitle_index=st.one_of(st.none(), st.integers(-1, 9)),
)
