import json
import math
from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    InvalidDataError,
)
from chromecastplaylist.core.models import (
    COPY,
    AudioStream,
    Chapter,
    Device,
    HdrFormat,
    MediaInfo,
    PlaylistItem,
    PlayMode,
    PlayPlan,
    SubtitleStream,
    VideoStream,
    container_kind,
)

VIDEO = VideoStream(
    index=0,
    codec="h264",
    width=1920,
    height=1080,
    profile="High",
    level=41,
    fps=23.976,
    pix_fmt="yuv420p",
    bit_depth=8,
    interlaced=False,
    hdr=HdrFormat.NONE,
    bit_rate=5_000_000,
    default=True,
)
AUDIO = AudioStream(
    index=1,
    codec="eac3",
    channels=6,
    channel_layout="5.1(side)",
    sample_rate=48000,
    profile=None,
    language="eng",
    title="Surround",
    default=True,
    bit_rate=640_000,
)
SUB = SubtitleStream(
    index=2, codec="subrip", is_text=True, language="fra", title="French", forced=True
)
PGS = SubtitleStream(index=3, codec="hdmv_pgs_subtitle", is_text=False, default=True)
MEDIA = MediaInfo(
    path=Path("/media/Film.mkv"),
    format_name="matroska,webm",
    size=1_234_567_890,
    duration=7261.5,
    bit_rate=8_000_000,
    video=(VIDEO,),
    audio=(AUDIO,),
    subtitles=(SUB, PGS),
    chapters=(Chapter(0.0, 60.0, "Intro"), Chapter(60.0, 7261.5)),
    faststart=None,
)
PLAN = PlayPlan(
    mode=PlayMode.VIDEO_TRANSCODE,
    container="mp4",
    video_index=0,
    audio_index=1,
    video_codec="h264",
    audio_codec="aac",
    audio_channels=2,
    max_width=1920,
    max_height=1080,
    max_fps=30.0,
    deinterlace=True,
    tone_map=True,
    burn_subtitle_index=3,
    reasons=("hevc_unsupported", "audio_downmix"),
)
DEVICE = Device(
    uuid="00000000-0000-0000-0000-000000000001",
    name="Living room",
    host="192.0.2.10",
    port=8009,
    model_name="Chromecast Ultra",
    cast_type="cast",
    profile_override="gen3",
)
ITEM = PlaylistItem(
    item_id="a1",
    path=Path("/media/Film.mkv"),
    title="A Film",
    fingerprint="abc123",
    duration=7261.5,
)

ALL_MODELS: list[Any] = [VIDEO, AUDIO, SUB, PGS, Chapter(1.0, 2.0, "x"), MEDIA, PLAN, DEVICE, ITEM]


@pytest.mark.parametrize("obj", ALL_MODELS, ids=lambda o: type(o).__name__)
def test_round_trip_through_json(obj: Any) -> None:
    text = json.dumps(obj.to_dict())
    assert type(obj).from_dict(json.loads(text)) == obj


@pytest.mark.parametrize("obj", ALL_MODELS, ids=lambda o: type(o).__name__)
def test_models_are_frozen_and_slotted(obj: Any) -> None:
    field = next(iter(obj.to_dict()))
    with pytest.raises(FrozenInstanceError):
        setattr(obj, field, None)
    assert not hasattr(obj, "__dict__")


@pytest.mark.parametrize("obj", ALL_MODELS, ids=lambda o: type(o).__name__)
def test_to_dict_is_pure_json_types(obj: Any) -> None:
    def check(value: object) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                assert isinstance(key, str)
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        else:
            assert value is None or type(value) in (str, int, float, bool)

    check(obj.to_dict())


def test_defaults_when_optional_keys_are_missing() -> None:
    video = VideoStream.from_dict({"index": 0, "codec": "h264", "width": 640, "height": 360})
    assert video == VideoStream(index=0, codec="h264", width=640, height=360)
    media = MediaInfo.from_dict({"path": "a.mp4", "format_name": "mov,mp4", "size": 1})
    assert media.video == () and media.chapters == () and media.faststart is None
    dev = Device.from_dict({"uuid": "u", "name": "n", "host": "h"})
    assert (dev.port, dev.cast_type, dev.profile_override) == (8009, "cast", None)


def test_unknown_keys_are_ignored_for_forward_compatibility() -> None:
    data = DEVICE.to_dict() | {"future_field": [1, 2, 3]}
    assert Device.from_dict(data) == DEVICE


def test_null_means_absent_for_optional_fields() -> None:
    data = VIDEO.to_dict() | {"profile": None, "level": None, "fps": None, "hdr": None}
    video = VideoStream.from_dict(data)
    assert (video.profile, video.level, video.fps, video.hdr) == (None, None, None, HdrFormat.NONE)


def test_int_is_accepted_for_float_fields_and_stored_as_float() -> None:
    chapter = Chapter.from_dict({"start": 0, "end": 5})
    assert chapter.end == 5.0 and isinstance(chapter.end, float)


@pytest.mark.parametrize(
    ("cls", "data"),
    [
        (VideoStream, {"codec": "h264", "width": 1, "height": 1}),  # no index
        (VideoStream, {"index": 0, "width": 1, "height": 1}),  # no codec
        (VideoStream, {"index": "0", "codec": "h264", "width": 1, "height": 1}),
        (VideoStream, {"index": True, "codec": "h264", "width": 1, "height": 1}),
        (VideoStream, {"index": 1.0, "codec": "h264", "width": 1, "height": 1}),
        (VideoStream, {"index": -1, "codec": "h264", "width": 1, "height": 1}),
        (VideoStream, {"index": 0, "codec": 5, "width": 1, "height": 1}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "fps": "24"}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "fps": True}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "fps": -1}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "fps": math.nan}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "fps": math.inf}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "hdr": "sdr"}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "hdr": 3}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "bit_depth": 0}),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1, "default": 1}),
        (AudioStream, {"index": 0, "codec": "aac"}),  # no channels
        (SubtitleStream, {"index": 0, "codec": "subrip"}),  # is_text is required
        (SubtitleStream, {"index": 0, "codec": "subrip", "is_text": "yes"}),
        (Chapter, {"start": 0}),
        (Chapter, {"start": "0", "end": 1}),
        (MediaInfo, {"path": "a", "format_name": "x"}),  # no size
        (MediaInfo, {"path": "a", "format_name": "x", "size": 1, "video": "nope"}),
        (MediaInfo, {"path": "a", "format_name": "x", "size": 1, "video": [{}]}),
        (MediaInfo, {"path": "a", "format_name": "x", "size": 1, "video": [None]}),
        (MediaInfo, {"path": 5, "format_name": "x", "size": 1}),
        (Device, {"uuid": "u", "name": "n", "host": "h", "port": 0}),
        (Device, {"uuid": "u", "name": "n", "host": "h", "port": 65536}),
        (Device, {"uuid": "u", "name": "n", "host": "h", "port": "8009"}),
        (PlaylistItem, {"item_id": "a"}),
        (PlayPlan, {"container": "mp4", "video_index": 0, "audio_index": 1}),  # no mode
        (PlayPlan, {"mode": "teleport", "container": "mp4", "video_index": 0, "audio_index": 1}),
    ],
)
def test_from_dict_rejects_bad_data_with_a_typed_error(cls: Any, data: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError) as caught:
        cls.from_dict(data)
    assert isinstance(caught.value, ChromecastPlaylistError)
    assert caught.value.code == "invalid_data"


@pytest.mark.parametrize("bad", [None, [], "x", 5, [("index", 0)]])
def test_from_dict_rejects_non_objects(bad: object) -> None:
    for cls in (VideoStream, AudioStream, SubtitleStream, Chapter, MediaInfo, PlayPlan, Device):
        with pytest.raises(InvalidDataError):
            cls.from_dict(bad)


def test_error_messages_never_contain_the_offending_value() -> None:
    secret = "/home/someone/private/film.mkv"  # noqa: S105
    with pytest.raises(InvalidDataError) as caught:
        MediaInfo.from_dict({"path": secret, "format_name": "x", "size": secret})
    assert secret not in str(caught.value)
    assert "MediaInfo.size" in str(caught.value)


def test_nested_error_names_the_nested_model() -> None:
    data = MEDIA.to_dict()
    data["video"][0]["width"] = "wide"
    with pytest.raises(InvalidDataError, match=r"VideoStream\.width"):
        MediaInfo.from_dict(data)


def test_from_dict_does_not_mutate_its_input() -> None:
    data = MEDIA.to_dict()
    before = json.dumps(data, sort_keys=True)
    MediaInfo.from_dict(data)
    assert json.dumps(data, sort_keys=True) == before


def test_negative_and_zero_levels_survive_as_unknown_markers() -> None:
    # ffprobe reports -99 for VP9; it must round-trip rather than fail.
    stream = VideoStream(index=0, codec="vp9", width=1, height=1, level=-99)
    assert VideoStream.from_dict(stream.to_dict()).level == -99


def test_tuples_in_dict_input_are_accepted() -> None:
    data = MEDIA.to_dict()
    data["video"] = tuple(data["video"])
    assert MediaInfo.from_dict(data) == MEDIA


def test_play_mode_values_are_the_stable_wire_names() -> None:
    assert [m.value for m in PlayMode] == ["direct", "remux", "audio_transcode", "video_transcode"]
    assert [h.value for h in HdrFormat] == ["none", "hdr10", "hlg", "dolby_vision"]
    assert COPY == "copy"


# ---- container_kind ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("format_name", "suffix", "expected"),
    [
        ("matroska,webm", ".mkv", "matroska"),
        ("matroska,webm", ".MKV", "matroska"),
        ("matroska,webm", ".webm", "webm"),
        ("matroska,webm", ".WEBM", "webm"),
        ("matroska,webm", "", "matroska"),
        ("mov,mp4,m4a,3gp,3g2,mj2", ".mp4", "mp4"),
        ("mov,mp4,m4a,3gp,3g2,mj2", ".m4v", "mp4"),
        ("mov,mp4,m4a,3gp,3g2,mj2", ".mov", "mov"),
        ("mpegts", ".ts", "mpegts"),
        ("avi", ".avi", "avi"),
        ("mp3", ".mp3", "mp3"),
        ("mpeg", ".mpg", "mpeg"),
        ("ogg", ".ogv", "ogg"),
        ("  Matroska , WebM ", ".mkv", "matroska"),
        ("", ".x", "unknown"),
        (",", ".x", "unknown"),
    ],
)
def test_container_kind(format_name: str, suffix: str, expected: str) -> None:
    assert container_kind(format_name, suffix) == expected


def test_media_info_container_uses_the_path_suffix() -> None:
    assert MEDIA.container == "matroska"
    webm = MediaInfo(path=Path("clip.webm"), format_name="matroska,webm", size=1)
    assert webm.container == "webm"


# ---- PlayPlan invariants -------------------------------------------------------------------


def _plan(**kw: Any) -> PlayPlan:
    base: dict[str, Any] = {
        "mode": PlayMode.DIRECT,
        "container": "mp4",
        "video_index": 0,
        "audio_index": 1,
    }
    return PlayPlan(**(base | kw))


def test_valid_plans_of_every_mode() -> None:
    assert _plan().video_codec == COPY
    assert _plan(mode=PlayMode.REMUX).mode is PlayMode.REMUX
    assert _plan(mode=PlayMode.AUDIO_TRANSCODE, audio_codec="aac", audio_channels=2)
    assert _plan(mode=PlayMode.VIDEO_TRANSCODE, video_codec="h264", audio_codec="aac")
    assert _plan(mode=PlayMode.VIDEO_TRANSCODE, video_codec="h264", max_fps=30.0, deinterlace=True)
    # an audio-only file: no video stream at all
    assert _plan(video_index=None).video_index is None


@pytest.mark.parametrize(
    "kw",
    [
        {"mode": PlayMode.DIRECT, "video_codec": "h264"},
        {"mode": PlayMode.DIRECT, "audio_codec": "aac"},
        {"mode": PlayMode.REMUX, "audio_codec": "ac3"},
        {"mode": PlayMode.AUDIO_TRANSCODE},  # audio still "copy"
        {"mode": PlayMode.AUDIO_TRANSCODE, "audio_codec": "aac", "video_codec": "h264"},
        {"mode": PlayMode.VIDEO_TRANSCODE},  # video still "copy"
        {"mode": PlayMode.DIRECT, "max_fps": 30.0},
        {"mode": PlayMode.REMUX, "deinterlace": True},
        {"mode": PlayMode.AUDIO_TRANSCODE, "audio_codec": "aac", "tone_map": True},
        {"mode": PlayMode.DIRECT, "burn_subtitle_index": 2},
        {"mode": PlayMode.DIRECT, "max_height": 720},
        {"mode": PlayMode.DIRECT, "audio_channels": 2},
        {"mode": PlayMode.AUDIO_TRANSCODE, "audio_codec": "aac", "audio_index": None},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "video_index": None},
    ],
)
def test_contradictory_plans_are_refused(kw: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError):
        _plan(**kw)


@pytest.mark.parametrize(
    "kw",
    [
        {"video_index": -1},
        {"audio_index": -1},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "max_fps": 0.0},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "max_fps": -1.0},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "max_fps": math.nan},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "max_fps": math.inf},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "max_width": 0},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "max_height": -5},
        {"mode": PlayMode.AUDIO_TRANSCODE, "audio_codec": "aac", "audio_channels": 0},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "burn_subtitle_index": -1},
    ],
)
def test_plan_numbers_are_validated_on_construction_and_load(kw: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError):
        _plan(**kw)


def test_from_dict_applies_the_same_plan_invariants() -> None:
    data = PLAN.to_dict() | {"mode": "direct"}
    with pytest.raises(InvalidDataError):
        PlayPlan.from_dict(data)


def test_plan_reasons_must_be_strings() -> None:
    with pytest.raises(InvalidDataError):
        PlayPlan.from_dict(PLAN.to_dict() | {"reasons": ["ok", 3]})


def test_plan_reasons_keep_their_order() -> None:
    assert PlayPlan.from_dict(PLAN.to_dict()).reasons == ("hevc_unsupported", "audio_downmix")


# ---- PlaylistItem --------------------------------------------------------------------------


def test_playlist_item_display_title() -> None:
    assert ITEM.display_title == "A Film"
    assert PlaylistItem("x", Path("/a/b/Some.Show.S01E01.mkv")).display_title == "Some.Show.S01E01"
    assert PlaylistItem("x", Path("/a/b.mkv"), title="").display_title == "b"


def test_same_file_can_be_two_distinct_items() -> None:
    a = PlaylistItem("1", Path("x.mkv"))
    b = PlaylistItem("2", Path("x.mkv"))
    assert a != b


# ---- property tests ------------------------------------------------------------------------

_text = st.text(max_size=20)
_idx = st.integers(min_value=0, max_value=10**6)
_opt_int = st.none() | _idx
_pos = st.floats(min_value=0, max_value=1e9, allow_nan=False, allow_infinity=False)
_opt_pos = st.none() | _pos

_videos = st.builds(
    VideoStream,
    index=_idx,
    codec=_text,
    width=_idx,
    height=_idx,
    profile=st.none() | _text,
    level=st.none() | st.integers(min_value=-99, max_value=1000),
    fps=_opt_pos,
    pix_fmt=st.none() | _text,
    bit_depth=st.integers(min_value=1, max_value=32),
    interlaced=st.booleans(),
    hdr=st.sampled_from(HdrFormat),
    bit_rate=_opt_int,
    default=st.booleans(),
)
_audios = st.builds(
    AudioStream,
    index=_idx,
    codec=_text,
    channels=st.integers(min_value=0, max_value=32),
    channel_layout=st.none() | _text,
    sample_rate=_opt_int,
    profile=st.none() | _text,
    language=st.none() | _text,
    title=st.none() | _text,
    default=st.booleans(),
    bit_rate=_opt_int,
)
_subs = st.builds(
    SubtitleStream,
    index=_idx,
    codec=_text,
    is_text=st.booleans(),
    language=st.none() | _text,
    title=st.none() | _text,
    default=st.booleans(),
    forced=st.booleans(),
    hearing_impaired=st.booleans(),
)
_chapters = st.builds(Chapter, start=_pos, end=_pos, title=st.none() | _text)
_media = st.builds(
    MediaInfo,
    path=st.builds(Path, st.text(alphabet="abc/._ -", min_size=1, max_size=20)),
    format_name=_text,
    size=_idx,
    duration=_opt_pos,
    bit_rate=_opt_int,
    video=st.lists(_videos, max_size=2).map(tuple),
    audio=st.lists(_audios, max_size=3).map(tuple),
    subtitles=st.lists(_subs, max_size=3).map(tuple),
    chapters=st.lists(_chapters, max_size=3).map(tuple),
    faststart=st.none() | st.booleans(),
)
_devices = st.builds(
    Device,
    uuid=_text,
    name=_text,
    host=_text,
    port=st.integers(min_value=1, max_value=65535),
    model_name=st.none() | _text,
    cast_type=_text,
    profile_override=st.none() | _text,
)


@given(_media)
def test_media_info_round_trips_for_arbitrary_values(media: MediaInfo) -> None:
    assert MediaInfo.from_dict(json.loads(json.dumps(media.to_dict()))) == media


@given(_devices)
def test_device_round_trips_for_arbitrary_values(device: Device) -> None:
    assert Device.from_dict(json.loads(json.dumps(device.to_dict()))) == device


@given(
    st.sampled_from([PlayMode.VIDEO_TRANSCODE]),
    st.none() | st.integers(1, 3000),
    st.none() | st.floats(min_value=0.001, max_value=1e4),
    st.booleans(),
    st.booleans(),
    st.lists(_text, max_size=4).map(tuple),
)
def test_video_transcode_plan_round_trips(
    mode: PlayMode,
    max_height: int | None,
    max_fps: float | None,
    deinterlace: bool,
    tone_map: bool,
    reasons: tuple[str, ...],
) -> None:
    plan = PlayPlan(
        mode=mode,
        container="mp4",
        video_index=0,
        audio_index=1,
        video_codec="h264",
        audio_codec="aac",
        audio_channels=2,
        max_height=max_height,
        max_fps=max_fps,
        deinterlace=deinterlace,
        tone_map=tone_map,
        reasons=reasons,
    )
    assert PlayPlan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan


# ---- fix round 1 (tester handoff 028, D1): out-of-range integers in float fields ---------------

_PLAN_BASE: dict[str, Any] = {
    "mode": "video_transcode",
    "container": "mp4",
    "video_index": 0,
    "audio_index": 1,
    "video_codec": "h264",
}


@pytest.mark.parametrize("huge", [10**400, -(10**400), 10**309, 2**1024])
@pytest.mark.parametrize(
    ("cls", "base", "key"),
    [
        (Chapter, {"start": 0, "end": 1}, "start"),
        (Chapter, {"start": 0, "end": 1}, "end"),
        (PlaylistItem, {"item_id": "i", "path": "/p"}, "duration"),
        (MediaInfo, {"path": "/p", "format_name": "x", "size": 1}, "duration"),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1}, "fps"),
        (PlayPlan, _PLAN_BASE, "max_fps"),
    ],
)
def test_d1_huge_integer_in_a_float_field_is_invalid_data(
    cls: Any, base: dict[str, Any], key: str, huge: int
) -> None:
    with pytest.raises(InvalidDataError) as caught:
        cls.from_dict({**base, key: huge})
    assert key in str(caught.value)
    assert str(abs(huge))[:20] not in str(caught.value)  # the value is never echoed
    assert caught.value.code == "invalid_data"


def test_d1_large_but_representable_integers_still_load() -> None:
    chapter = Chapter.from_dict({"start": 0, "end": 10**300})
    assert chapter.end == 1e300
    assert math.isfinite(json.loads(json.dumps(chapter.to_dict()))["end"])


# ----------------------------------------------------------------------
# Independent tester checks for M1.1 (models, capability profiles, selection).
#
# Facts are written here from Google's "Supported Media" page (fetched 2026-11-15) and from
# docs/spikes/m0-cast-findings.md section 8, not copied from the profile code. Tests marked
# ``xfail(strict=True)`` documented defects reported in docs/handoffs/028-M1.1-tester.md; the
# markers were removed in fix round 1 once the defects were fixed.

ALL_MODEL_CLASSES: list[Any] = [
    VideoStream,
    AudioStream,
    SubtitleStream,
    Chapter,
    MediaInfo,
    PlayPlan,
    Device,
    PlaylistItem,
]

SECRET = "SECRET-/home/alice/private/film.mkv"  # noqa: S105


# ---------------------------------------------------------------------------------------------
# from_dict: only InvalidDataError may escape
# ---------------------------------------------------------------------------------------------

json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**30), max_value=10**30)
    | st.floats(allow_nan=True, allow_infinity=True)
    | st.text(max_size=12),
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=8), children, max_size=4)
    ),
    max_leaves=12,
)
KEYS = [
    "index",
    "codec",
    "width",
    "height",
    "profile",
    "level",
    "fps",
    "channels",
    "is_text",
    "start",
    "end",
    "path",
    "format_name",
    "size",
    "video",
    "audio",
    "subtitles",
    "chapters",
    "mode",
    "container",
    "video_index",
    "audio_index",
    "uuid",
    "name",
    "host",
    "port",
    "item_id",
    "duration",
    "hdr",
    "reasons",
    "video_codec",
    "audio_codec",
    "max_fps",
    "bit_depth",
]


@pytest.mark.parametrize("model", ALL_MODEL_CLASSES)
@settings(max_examples=150, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=st.dictionaries(st.sampled_from(KEYS), json_values, max_size=10))
def test_from_dict_random_json_only_raises_invalid_data(model: Any, data: dict[str, Any]) -> None:
    try:
        obj = model.from_dict(data)
    except InvalidDataError:
        return
    json.dumps(obj.to_dict(), allow_nan=False)


@pytest.mark.parametrize("model", ALL_MODEL_CLASSES)
@pytest.mark.parametrize(
    "value", [None, 0, 1.5, "text", [], [1], (), b"x", object(), True, float("nan")]
)
def test_from_dict_non_mapping_input(model: Any, value: object) -> None:
    with pytest.raises(InvalidDataError):
        model.from_dict(value)


class _ReadOnlyMapping(Mapping[str, Any]):
    def __init__(self, data: dict[str, Any]) -> None:
        self._d = data

    def __getitem__(self, key: str) -> Any:
        return self._d[key]

    def __iter__(self) -> Any:
        return iter(self._d)

    def __len__(self) -> int:
        return len(self._d)


def test_from_dict_accepts_non_dict_mapping() -> None:
    d = Device.from_dict(_ReadOnlyMapping({"uuid": "u", "name": "n", "host": "h"}))
    assert d.port == 8009


def test_from_dict_str_subclass_and_non_str_keys_are_harmless() -> None:
    class S(str):
        pass

    d = Device.from_dict({S("uuid"): S("u"), "name": S("n"), "host": "h", 5: "x", None: 1})
    # the str-subclass *key* equals "uuid" so it is found; the subclass value is accepted
    assert d.uuid == "u"
    assert type(d.name) is S  # documented: subclasses pass through unchanged


@pytest.mark.parametrize(
    ("model", "good", "bad_key", "bad_value"),
    [
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1}, "width", SECRET),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1}, "hdr", SECRET),
        (AudioStream, {"index": 0, "codec": "aac", "channels": 2}, "channels", SECRET),
        (SubtitleStream, {"index": 0, "codec": "srt", "is_text": True}, "forced", SECRET),
        (SubtitleStream, {"index": 0, "codec": "srt", "is_text": True}, "codec", [SECRET]),
        (Chapter, {"start": 0, "end": 1}, "end", SECRET),
        (MediaInfo, {"path": "/p", "format_name": "x", "size": 1}, "size", SECRET),
        (MediaInfo, {"path": "/p", "format_name": "x", "size": 1}, "video", SECRET),
        (MediaInfo, {"path": "/p", "format_name": "x", "size": 1}, "audio", [SECRET]),
        (MediaInfo, {"path": "/p", "format_name": "x", "size": 1}, "path", 5),
        (
            PlayPlan,
            {"mode": "direct", "container": "mp4", "video_index": 0, "audio_index": 1},
            "mode",
            SECRET,
        ),
        (
            PlayPlan,
            {"mode": "direct", "container": "mp4", "video_index": 0, "audio_index": 1},
            "reasons",
            [SECRET, None],
        ),
        (Device, {"uuid": "u", "name": "n", "host": "h"}, "port", SECRET),
        (Device, {"uuid": "u", "name": "n", "host": "h"}, "port", 70000),
        (PlaylistItem, {"item_id": "i", "path": "/p"}, "duration", SECRET),
    ],
)
def test_error_messages_never_contain_the_value(
    model: Any, good: dict[str, Any], bad_key: str, bad_value: object
) -> None:
    model.from_dict(good)  # the base is valid
    with pytest.raises(InvalidDataError) as info:
        model.from_dict({**good, bad_key: bad_value})
    text = str(info.value)
    assert "SECRET" not in text
    assert "alice" not in text
    assert bad_key.lower() in text.lower() or model.__name__ in text


@pytest.mark.parametrize(
    ("model", "good", "key"),
    [
        (Chapter, {"start": 0, "end": 1}, "start"),
        (Chapter, {"start": 0, "end": 1}, "end"),
        (PlaylistItem, {"item_id": "i", "path": "/p"}, "duration"),
        (MediaInfo, {"path": "/p", "format_name": "x", "size": 1}, "duration"),
        (VideoStream, {"index": 0, "codec": "h264", "width": 1, "height": 1}, "fps"),
    ],
)
def test_defect_huge_integer_in_float_field(model: Any, good: dict[str, Any], key: str) -> None:
    with pytest.raises(InvalidDataError):
        model.from_dict({**good, key: 10**400})


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), 1e308 * 10])
def test_non_finite_floats_rejected(value: float) -> None:
    with pytest.raises(InvalidDataError):
        Chapter.from_dict({"start": value, "end": 1})


def test_huge_integers_in_int_fields_do_not_crash_and_serialise() -> None:
    v = VideoStream.from_dict({"index": 10**40, "codec": "h264", "width": 10**40, "height": 1})
    assert json.loads(json.dumps(v.to_dict()))["width"] == 10**40


def test_json_text_with_big_exponent_is_rejected_not_crashed() -> None:
    data = json.loads('{"start": 1e400, "end": 1}')  # parses to inf
    with pytest.raises(InvalidDataError):
        Chapter.from_dict(data)


def test_depth_bomb_does_not_recurse() -> None:
    nested: object = []
    for _ in range(5000):
        nested = [nested]
    with pytest.raises(InvalidDataError):
        MediaInfo.from_dict({"path": "p", "format_name": "x", "size": 1, "video": nested})
    with pytest.raises(InvalidDataError):
        PlayPlan.from_dict({"mode": nested, "container": "mp4"})


# ---------------------------------------------------------------------------------------------
# to_dict / JSON
# ---------------------------------------------------------------------------------------------


def _sample_media() -> MediaInfo:
    return MediaInfo(
        path=Path("/m/été 映画.mkv"),
        format_name="matroska,webm",
        size=2**40,
        duration=3600.5,
        bit_rate=8_000_000,
        video=(
            VideoStream(
                0,
                "hevc",
                3840,
                2160,
                "Main 10",
                153,
                23.976,
                "yuv420p10le",
                10,
                False,
                HdrFormat.HDR10,
                5_000_000,
                True,
            ),
        ),
        audio=(AudioStream(1, "eac3", 6, "5.1", 48000, None, "ro", "Dub", True, 640_000),),
        subtitles=(SubtitleStream(2, "hdmv_pgs_subtitle", False, "en", None, False, True, False),),
        chapters=(Chapter(0.0, 10.5, "Intro"),),
        faststart=None,
    )


def test_media_info_round_trip_through_real_json() -> None:
    m = _sample_media()
    text = json.dumps(m.to_dict(), allow_nan=False)
    assert MediaInfo.from_dict(json.loads(text)) == m
    assert m.container == "matroska"


def test_models_are_frozen_hashable_and_slotted() -> None:
    m = _sample_media()
    hash(m)
    with pytest.raises((AttributeError, TypeError)):
        m.size = 1  # type: ignore[misc]
    with pytest.raises((AttributeError, TypeError)):
        m.extra = 1  # type: ignore[attr-defined]
    plan = PlayPlan(PlayMode.DIRECT, "mp4", 0, 1)
    hash(plan)
    with pytest.raises((AttributeError, TypeError)):
        plan.mode = PlayMode.REMUX  # type: ignore[misc]


def test_to_dict_does_not_alias_mutable_state() -> None:
    plan = PlayPlan(PlayMode.DIRECT, "mp4", 0, 1, reasons=("a",))
    d = plan.to_dict()
    d["reasons"].append("zzz")
    assert plan.reasons == ("a",)
    m = _sample_media()
    d2 = m.to_dict()
    d2["video"].clear()
    assert len(m.video) == 1


# ---------------------------------------------------------------------------------------------
# PlayPlan invariants
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": PlayMode.REMUX, "max_width": 1280},
        {"mode": PlayMode.REMUX, "tone_map": True},
        {"mode": PlayMode.REMUX, "burn_subtitle_index": 3},
        {"mode": PlayMode.REMUX, "max_fps": 30.0},
        {"mode": PlayMode.REMUX, "audio_channels": 2},
        {"mode": PlayMode.AUDIO_TRANSCODE, "audio_codec": "aac", "max_height": 720},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "max_height": -1},
        {"mode": PlayMode.VIDEO_TRANSCODE, "video_codec": "h264", "audio_channels": 0},
    ],
)
def test_plan_contradictions_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(InvalidDataError):
        PlayPlan(container="mp4", video_index=0, audio_index=1, **kwargs)


def test_plan_reencode_without_stream_refused() -> None:
    with pytest.raises(InvalidDataError):
        PlayPlan(PlayMode.VIDEO_TRANSCODE, "mp4", None, 1, video_codec="h264")
    with pytest.raises(InvalidDataError):
        PlayPlan(PlayMode.AUDIO_TRANSCODE, "mp4", 0, None, audio_codec="aac")
    with pytest.raises(InvalidDataError):
        PlayPlan(PlayMode.VIDEO_TRANSCODE, "mp4", 0, -1, video_codec="h264")


def test_plan_valid_shapes_round_trip() -> None:
    plans = [
        PlayPlan(PlayMode.DIRECT, "mp4", 0, 1),
        PlayPlan(PlayMode.REMUX, "mp4", 0, 1, reasons=("container_not_supported",)),
        PlayPlan(PlayMode.AUDIO_TRANSCODE, "mp4", 0, 1, audio_codec="aac", audio_channels=2),
        PlayPlan(
            PlayMode.VIDEO_TRANSCODE,
            "mp4",
            0,
            1,
            video_codec="h264",
            audio_codec="aac",
            max_width=1920,
            max_height=1080,
            max_fps=30.0,
            deinterlace=True,
            tone_map=True,
            burn_subtitle_index=4,
        ),
        PlayPlan(PlayMode.VIDEO_TRANSCODE, "mp4", 0, None, video_codec="h264"),
        PlayPlan(PlayMode.DIRECT, "mp3", None, 0),
    ]
    for plan in plans:
        assert PlayPlan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan


# ----------------------------------------------------------------------
# Tester re-check of M1.1 after fix round 1 (docs/handoffs/030-M1.1-tester.md).
#
# Independent attacks on the D1-D4 fixes, the new ``video_codec_fits_container`` and
# ``VideoLimit.fits_trusted``, and the Gen1/2-equivalent default ``GROUP`` profile.


# ------------------------------------------------------------------------------------------
# D1
# ------------------------------------------------------------------------------------------

_HUGE = [10**400, -(10**400), 10**309, 2**1024, -(2**1024), 10**4000]
_BASES: list[tuple[Any, str, dict[str, Any]]] = [
    (Chapter, "start", {"end": 1}),
    (Chapter, "end", {"start": 0}),
    (VideoStream, "fps", {"index": 0, "codec": "h264", "width": 1, "height": 1}),
    (MediaInfo, "duration", {"path": "/x", "format_name": "mp4", "size": 1}),
    (PlaylistItem, "duration", {"item_id": "a", "path": "/x"}),
    (
        PlayPlan,
        "max_fps",
        {"mode": "remux", "container": "mp4", "video_index": 0, "audio_index": 1},
    ),
]


@pytest.mark.parametrize("huge", _HUGE)
@pytest.mark.parametrize(("cls", "key", "base"), _BASES)
def test_d1_huge_ints_raise_invalid_data_naming_the_field(
    cls: Any, key: str, base: dict[str, Any], huge: int
) -> None:
    with pytest.raises(InvalidDataError) as exc:
        cls.from_dict({**base, key: huge})
    text = str(exc.value)
    assert f"{cls.__name__}.{key}" in text
    assert str(abs(huge))[:10] not in text


@pytest.mark.parametrize(("cls", "key", "base"), _BASES)
def test_d1_bool_and_float_edge_still_rejected(cls: Any, key: str, base: dict[str, Any]) -> None:
    for bad in (True, False, float("nan"), float("inf"), -float("inf"), "1", [1], {"a": 1}):
        with pytest.raises(InvalidDataError):
            cls.from_dict({**base, key: bad})


def test_d1_real_json_text_with_400_digit_number() -> None:
    blob = '{"start": ' + "9" * 400 + ', "end": 1}'
    with pytest.raises(InvalidDataError):
        Chapter.from_dict(json.loads(blob))
