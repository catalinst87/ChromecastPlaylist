"""M2.7: audio track selection.

``plan_for_audio`` (the decision engine with an explicit audio choice) and
``RestartingStream.reload`` (restart at the current position with the new plan). Fake-ffmpeg tests
reuse the helpers of ``tests/test_seek.py``; the real-ffmpeg tests use the generated
``audio_two_lang.mkv`` (stream 1 AAC eng default, stream 2 Opus fre).
"""

# ruff: noqa: F811  (the pytest fixtures imported from test_seek are parameters here)

import asyncio
import dataclasses
import itertools
import json
from pathlib import Path

import pytest

from chromecastplaylist.core.decision import PlanChoices, plan, plan_for_audio
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.errors import (
    AudioTrackError,
    BadInputError,
    InvalidDataError,
    PlanError,
    UnsupportedPlanError,
)
from chromecastplaylist.core.models import (
    MediaInfo,
    PlayMode,
    PlayPlan,
)
from chromecastplaylist.core.probe import first_packet_times, parse_probe, probe
from chromecastplaylist.core.seek import Build, RestartingStream
from chromecastplaylist.core.server import MediaServer
from chromecastplaylist.core.transcode import (
    build_audio_transcode_command,
    build_remux_command,
    build_video_transcode_command,
    planned_audio_codec,
    with_start,
)
from fake_cast import FakeCastAdapter
from helpers.seek import (  # noqa: F401  (fixtures)
    CT,
    HAVE_FFMPEG,
    Fake,
    _fetch,
    _last_pts,
    _need,
    cast,
    fast_poll,
    posix_only,
    server,
    start_of,
)

FIXTURE = Path(__file__).parent / "fixtures" / "ffprobe" / "audio_two_lang.json"
GEN1 = PROFILES["gen1_2"]


def two_lang() -> MediaInfo:
    document = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return parse_probe(document, Path("/library") / document["format"]["filename"])


# ---- plan_for_audio (pure) -------------------------------------------------------------------


def test_default_plan_takes_the_default_track() -> None:
    chosen = plan(two_lang(), GEN1)
    assert (chosen.mode, chosen.audio_index) == (PlayMode.REMUX, 1)


@pytest.mark.parametrize(
    ("index", "mode", "audio_codec"),
    [
        (1, PlayMode.REMUX, "copy"),  # AAC: copied
        (2, PlayMode.AUDIO_TRANSCODE, "aac"),  # Opus: MP4 cannot carry it here, re-encoded
    ],
)
def test_copy_or_transcode_is_decided_for_the_chosen_stream(
    index: int, mode: PlayMode, audio_codec: str
) -> None:
    chosen = plan_for_audio(two_lang(), GEN1, None, index)
    assert (chosen.mode, chosen.container) == (mode, "mp4")
    assert (chosen.video_index, chosen.audio_index, chosen.audio_codec) == (0, index, audio_codec)
    assert chosen == plan(two_lang(), GEN1, PlanChoices(audio_index=index))


def test_other_choices_are_kept() -> None:
    choices = PlanChoices(audio_index=1, burn_subtitle_index=None)
    assert plan_for_audio(two_lang(), GEN1, choices, 2).audio_index == 2


@pytest.mark.parametrize("bad", [0, 3, 99, -1, True])  # 0 is the video stream
def test_an_invalid_index_raises_a_stable_code(bad: int) -> None:
    with pytest.raises(AudioTrackError) as raised:
        plan_for_audio(two_lang(), GEN1, None, bad)
    assert raised.value.code == "audio_track_invalid"
    assert isinstance(raised.value, PlanError)
    assert "/library" not in str(raised.value)


# ---- reload with a fake ffmpeg ---------------------------------------------------------------


def _plan(audio_index: int) -> PlayPlan:
    return PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=audio_index)


def _maps(args: list[str]) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == "-map"]


def _fake_build(fake: Fake, chosen: PlayPlan) -> Build:
    def build(out: Path | None) -> list[str]:
        return build_remux_command(
            str(fake.path), Path("/m/in.mkv"), out, chosen, audio_source_codec="aac",
            fragmented=True,
        )  # fmt: skip

    return build


@posix_only
async def test_reload_restarts_at_the_position_with_the_new_stream(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    first = _plan(1)
    stream = RestartingStream(
        cast, server, first, _fake_build(fake, first), content_type=CT, duration=600.0,
        out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    old_url = stream.url
    try:
        cast.position = 123.4  # the receiver has played that far
        at = stream.position(cast._media())
        assert at == 123.4
        second = _plan(2)
        await stream.reload(second, _fake_build(fake, second), at)
        [(_, a), (_, b)] = fake.runs()
        assert _maps(a) == ["0:0", "0:1"] and "-ss" not in a
        assert _maps(b) == ["0:0", "0:2"] and start_of(b) == 123.4
        assert [load.url for load in cast.loads] == [old_url, stream.url] and stream.url != old_url
        assert stream.generation == 2 and fake.alive() == [b]
        assert stream.position(cast._media()) == 123.4  # the receiver clock restarted at 0
        assert ("seek", 123.4) not in cast.calls
        await stream.seek(10.0)  # later seeks keep the new stream
        assert _maps(fake.runs()[-1][1]) == ["0:0", "0:2"]
    finally:
        await stream.stop()
    assert fake.alive() == []


@posix_only
@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
async def test_reload_with_a_bad_position_changes_nothing(
    bad: float, tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    first = _plan(1)
    stream = RestartingStream(
        cast, server, first, _fake_build(fake, first), content_type=CT, out_dir=tmp_path / "o"
    )
    await stream.start()
    try:
        second = _plan(2)
        with pytest.raises(InvalidDataError):
            await stream.reload(second, _fake_build(fake, second), bad)
        assert len(fake.runs()) == 1 and len(cast.loads) == 1 and stream.generation == 1
        await stream.seek(5.0)
        assert _maps(fake.runs()[-1][1]) == ["0:0", "0:1"]  # the old plan is still in use
    finally:
        await stream.stop()


@posix_only
async def test_reload_superseded_by_a_seek_uses_the_new_plan(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    first = _plan(1)
    stream = RestartingStream(
        cast, server, first, _fake_build(fake, first), content_type=CT, out_dir=tmp_path / "o"
    )
    await stream.start()
    try:
        second = _plan(2)
        await asyncio.gather(
            stream.reload(second, _fake_build(fake, second), 20.0), stream.seek(30)
        )
        assert start_of(fake.alive()[0]) == 30.0 and len(fake.alive()) == 1
        assert _maps(fake.alive()[0]) == ["0:0", "0:2"]
    finally:
        await stream.stop()
    assert fake.alive() == []


# ---- real ffmpeg on the two-language fixture -------------------------------------------------


def _real_build(src: Path, info: MediaInfo, chosen: PlayPlan) -> Build:
    def build(out: Path | None) -> list[str]:
        if chosen.mode is PlayMode.AUDIO_TRANSCODE:
            return build_audio_transcode_command("ffmpeg", src, out, chosen, fragmented=True)
        return build_remux_command(
            "ffmpeg", src, out, chosen, audio_source_codec=planned_audio_codec(info, chosen),
            fragmented=True,
        )  # fmt: skip

    return build


async def _audio_of(path: Path) -> list[tuple[str, str]]:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,codec_name:stream_tags=language",
        "-of", "json", str(path), stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await proc.communicate()
    streams = json.loads(out)["streams"]
    assert [s["codec_type"] for s in streams] == ["video", "audio"]  # exactly one of each
    return [(s["codec_name"], s.get("tags", {}).get("language", "")) for s in streams[1:]]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize(
    ("start_index", "switch_index", "expected"),
    [(1, 2, ("aac", "fre")), (2, 1, ("aac", "eng"))],
)
async def test_switching_audio_keeps_the_position_within_two_seconds(
    start_index: int,
    switch_index: int,
    expected: tuple[str, str],
    tmp_path: Path,
    cast: FakeCastAdapter,
    server: MediaServer,
) -> None:
    src = _need("audio_two_lang.mkv")
    info = await probe(src)
    assert info.duration is not None
    first = plan_for_audio(info, GEN1, None, start_index)
    stream = RestartingStream(
        cast, server, first, _real_build(src, info, first), content_type=CT,
        duration=info.duration, out_dir=tmp_path / "o",
    )  # fmt: skip
    await stream.start()
    old = stream.output
    # 5 s: between two keyframes (2 s GOP). A copy restarts at the keyframe before the target, so
    # a target on a keyframe can land up to one GOP + 0.13 s early (M2.6; see the M2.7 handoff).
    cast.position = 5.0
    at = stream.position(cast._media())
    assert at == 5.0
    second = plan_for_audio(info, GEN1, None, switch_index)
    assert second.mode is (PlayMode.AUDIO_TRANSCODE if switch_index == 2 else PlayMode.REMUX)
    await stream.reload(second, _real_build(src, info, second), at)
    try:
        assert old is not None and old.job.stopped and not old.job.running
        played = tmp_path / "played.mp4"
        await _fetch(stream.url or "", played)
        assert await _audio_of(played) == [expected]  # the chosen stream, and only it
        lands = await _last_pts(src) - await _last_pts(played)
        assert abs(lands - at) <= 2.0, (lands, at)
        for _ in range(40):  # let the offset measurement finish
            if stream.mapper.offset != at:
                break
            await asyncio.sleep(0.05)
        assert abs(stream.position(cast._media()) - at) <= 2.0  # type: ignore[operator]
    finally:
        await stream.stop()


# ----------------------------------------------------------------------
# M2.7 tester additions: plan_for_audio on every committed fixture, and reload under stress.
#
# Same helpers as ``tests/test_audio_switch.py`` (fake ffmpeg, real ``MediaServer``,
# FakeCastAdapter).

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "ffprobe"
NAMES = sorted(p.stem for p in FIXTURE_DIR.glob("*.json"))


def load(name: str) -> MediaInfo:
    document = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return parse_probe(document, Path("/secret/library") / document["format"]["filename"])


# ---- plan_for_audio on every fixture x profile ------------------------------------------------


@pytest.mark.parametrize("profile_id", sorted(PROFILES))
@pytest.mark.parametrize("name", NAMES)
def test_every_audio_stream_is_mapped_and_nothing_else_is_accepted(
    name: str, profile_id: str
) -> None:
    media, profile = load(name), PROFILES[profile_id]
    audio = {a.index for a in media.audio}
    for index in audio:
        assert plan_for_audio(media, profile, None, index).audio_index == index
    for bad in [*sorted(set(range(-2, 12)) - audio), 10**18, 2**63]:  # video, subs, unknown
        with pytest.raises(AudioTrackError) as raised:
            plan_for_audio(media, profile, None, bad)
        assert raised.value.code == "audio_track_invalid"
        assert "/" not in str(raised.value) and "secret" not in str(raised.value)


@pytest.mark.parametrize("bad", [None, True, False, "1", b"1", [1]])
def test_a_non_integer_index_is_audio_track_invalid(bad: object) -> None:
    with pytest.raises(AudioTrackError):
        plan_for_audio(two_lang(), PROFILES["gen1_2"], None, bad)  # type: ignore[arg-type]


def test_a_file_without_audio_has_no_valid_index() -> None:
    silent = dataclasses.replace(two_lang(), audio=())
    for index in (0, 1, 2):
        with pytest.raises(AudioTrackError):
            plan_for_audio(silent, PROFILES["gen1_2"], None, index)


def test_a_subtitle_index_is_not_an_audio_index() -> None:
    media = load("sub_multi_lang")
    assert media.subtitles and media.audio
    for sub in media.subtitles:
        with pytest.raises(AudioTrackError):
            plan_for_audio(media, PROFILES["gen1_2"], None, sub.index)


def test_the_remembered_choice_is_overridden_not_merged() -> None:
    stale = PlanChoices(audio_index=99)  # would fall back in plan(); the explicit index wins
    chosen = plan_for_audio(two_lang(), PROFILES["gen1_2"], stale, 2)
    assert chosen.audio_index == 2 and "audio_choice_invalid" not in chosen.reasons
    assert plan(two_lang(), PROFILES["gen1_2"], stale).audio_index == 1  # plan() still falls back
    assert stale.audio_index == 99  # the caller's choices are not mutated


def test_plan_for_audio_is_deterministic_and_pure() -> None:
    media = two_lang()
    first = plan_for_audio(media, PROFILES["gen1_2"], None, 2)
    assert first == plan_for_audio(media, PROFILES["gen1_2"], None, 2)
    assert media == two_lang()


# ---- reload under stress (fake ffmpeg) --------------------------------------------------------


def _stream(
    fake: Fake, cast: FakeCastAdapter, server: MediaServer, tmp_path: Path
) -> RestartingStream:
    first = _plan(1)
    return RestartingStream(
        cast, server, first, _fake_build(fake, first), content_type=CT, duration=600.0,
        out_dir=tmp_path / "o",
    )  # fmt: skip


@posix_only
async def test_rapid_reloads_end_with_one_job_for_the_last_request(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = _stream(fake, cast, server, tmp_path)
    await stream.start()
    try:
        calls = []
        for i in range(8):
            p = _plan(1 + i % 2)
            calls.append(stream.reload(p, _fake_build(fake, p), 10.0 + i))
        await asyncio.gather(*calls)
        [alive] = fake.alive()  # exactly one job, for the last call
        assert start_of(alive) == 17.0 and _maps(alive) == ["0:0", "0:2"]
        assert cast.loads[-1].url == stream.url
        assert len({load.url for load in cast.loads}) == len(cast.loads)  # no URL loaded twice
        assert stream.mapper.offset == 17.0
    finally:
        await stream.stop()
    assert fake.alive() == [] and stream.url is None
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_a_seek_then_a_reload_ends_with_the_reload(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = _stream(fake, cast, server, tmp_path)
    await stream.start()
    try:
        second = _plan(2)
        await asyncio.gather(
            stream.seek(30.0), stream.reload(second, _fake_build(fake, second), 20)
        )
        [alive] = fake.alive()
        assert start_of(alive) == 20.0 and _maps(alive) == ["0:0", "0:2"]
    finally:
        await stream.stop()
    assert fake.alive() == []


@posix_only
async def test_a_stop_during_a_reload_leaves_nothing(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path, file_line='sleep 0.2; printf a > "$last"; sleep 30')
    stream = _stream(fake, cast, server, tmp_path)
    second = _plan(2)
    task = asyncio.create_task(stream.reload(second, _fake_build(fake, second), 42.0))
    await asyncio.sleep(0.05)
    await stream.stop()
    await task
    assert fake.alive() == [] and cast.loads == [] and stream.url is None
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_a_cancelled_reload_leaves_nothing(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path, file_line='sleep 0.2; printf a > "$last"; sleep 30')
    stream = _stream(fake, cast, server, tmp_path)
    second = _plan(2)
    task = asyncio.create_task(stream.reload(second, _fake_build(fake, second), 42.0))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)  # the fake would have created its file by now
    assert fake.alive() == [] and cast.loads == [] and stream.url is None
    await stream.stop()


@posix_only
async def test_a_reload_after_stop_starts_one_job_with_the_new_plan(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = _stream(fake, cast, server, tmp_path)
    await stream.start()
    await stream.stop()
    assert fake.alive() == [] and stream.url is None
    second = _plan(2)
    await stream.reload(second, _fake_build(fake, second), 12.0)
    try:
        [alive] = fake.alive()
        assert start_of(alive) == 12.0 and _maps(alive) == ["0:0", "0:2"]
        assert len(cast.loads) == 2 and stream.url == cast.loads[-1].url
    finally:
        await stream.stop()
    assert fake.alive() == []


@posix_only
async def test_a_reload_whose_new_job_fails_leaves_no_job_and_no_load(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad = Fake(bad_dir, file_line='echo "Invalid data found when processing input" >&2; exit 1')
    stream = _stream(fake, cast, server, tmp_path)
    await stream.start()
    old_url = stream.url
    try:
        second = _plan(2)
        with pytest.raises(BadInputError):
            await stream.reload(second, _fake_build(bad, second), 9.0)
        # The old job was stopped by the restart; nothing runs, nothing is served, no new LOAD.
        assert fake.alive() == [] and bad.alive() == []
        assert stream.url is None and stream.output is None and cast.loads[-1].url == old_url
        assert len(cast.loads) == 1
    finally:
        await stream.stop()


@posix_only
async def test_a_reload_whose_builder_raises_leaves_no_job(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = _stream(fake, cast, server, tmp_path)
    await stream.start()

    def broken(out: Path | None) -> list[str]:
        raise UnsupportedPlanError("no command for this plan")

    try:
        with pytest.raises(UnsupportedPlanError):
            await stream.reload(_plan(2), broken, 9.0)
        assert fake.alive() == [] and stream.url is None and len(cast.loads) == 1
    finally:
        await stream.stop()
    assert list((tmp_path / "o").iterdir()) == []


@posix_only
async def test_a_reload_at_the_end_is_clamped_and_never_sends_a_seek(
    tmp_path: Path, cast: FakeCastAdapter, server: MediaServer
) -> None:
    fake = Fake(tmp_path)
    stream = _stream(fake, cast, server, tmp_path)
    await stream.start()
    try:
        second = _plan(2)
        build: Build = _fake_build(fake, second)
        await stream.reload(second, build, 10_000.0)  # past the 600 s duration
        assert [start_of(a) for a in fake.alive()] == [600.0]
        assert not any(call[0] == "seek" for call in cast.calls)
    finally:
        await stream.stop()


# ---- the Done-when bound on the real fixture (user decision 2026-11-17, option A) -------------


COPY_SLACK_S = 0.25  # M2.7 Done-when: one GOP + 0.25 s (the MKV seek can go one keyframe back)
REENCODE_BOUND_S = 0.1  # M2.7 Done-when: audio and video both re-encoded start on the target
# 4.0 is a keyframe; 4.15 and 6.15 are just after one (the worst case, tester handoff 105).
TARGETS = [0.0, 0.5, 1.9, 3.0, 4.0, 4.15, 5.0, 5.9, 6.15, 7.0, 9.0]


async def _keyframes(src: Path) -> list[float]:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
        "packet=pts_time,flags", "-of", "csv=p=0", "--", str(src), stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await proc.communicate()
    rows = (line.split(",") for line in out.decode().split())
    return sorted(float(row[0]) for row in rows if len(row) > 1 and "K" in row[1])


async def _gop(src: Path) -> float:
    """The longest keyframe interval of the fixture (2 s for ``audio_two_lang.mkv``)."""
    keys = await _keyframes(src)
    assert len(keys) >= 3, keys
    return max(b - a for a, b in itertools.pairwise(keys))


async def _restart_error(argv: list[str], at: float, out: Path) -> float:
    """|at - offset| for a restart at ``at``: the offset ``RestartingStream._measure`` sets."""
    proc = await asyncio.create_subprocess_exec(
        *with_start(argv, at), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    assert await proc.wait() == 0
    first = await first_packet_times(out)
    start = max(at + min(min(first.values()), 0.0), 0.0)
    return abs(at - start)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_the_fixture_has_the_keyframe_layout_the_targets_assume() -> None:
    keys = await _keyframes(_need("audio_two_lang.mkv"))
    assert 4.0 in keys and 6.0 in keys  # 4.0 aligned; 4.15 and 6.15 just after a keyframe


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("audio_index", [1, 2])
@pytest.mark.parametrize("at", TARGETS)
async def test_a_copied_video_restart_lands_within_one_gop_and_a_quarter_second(
    audio_index: int, at: float, tmp_path: Path
) -> None:
    src = _need("audio_two_lang.mkv")
    info = await probe(src)
    chosen = plan_for_audio(info, PROFILES["gen1_2"], None, audio_index)
    assert chosen.video_codec == "copy"
    out = tmp_path / "o.mp4"
    if chosen.mode is PlayMode.AUDIO_TRANSCODE:
        argv = build_audio_transcode_command("ffmpeg", src, out, chosen, fragmented=True)
    else:
        argv = build_remux_command(
            "ffmpeg", src, out, chosen, audio_source_codec=planned_audio_codec(info, chosen),
            fragmented=True,
        )  # fmt: skip
    error = await _restart_error(argv, at, out)
    assert error <= await _gop(src) + COPY_SLACK_S, (at, error)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("audio_index", [1, 2])
@pytest.mark.parametrize("at", [0.0, 3.0, 4.0, 4.15, 6.15, 9.0])
async def test_a_full_reencode_restart_lands_within_a_tenth_of_a_second(
    audio_index: int, at: float, tmp_path: Path
) -> None:
    src = _need("audio_two_lang.mkv")
    info = await probe(src)
    chosen = dataclasses.replace(
        plan_for_audio(info, PROFILES["gen1_2"], None, audio_index),
        mode=PlayMode.VIDEO_TRANSCODE, video_codec="h264", audio_codec="aac", reasons=(),
    )  # fmt: skip
    out = tmp_path / "o.mp4"
    argv = build_video_transcode_command("ffmpeg", src, out, chosen, fragmented=True)
    error = await _restart_error(argv, at, out)
    assert error <= REENCODE_BOUND_S, (at, error)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
async def test_the_copy_preroll_is_visible_so_the_bound_is_not_vacuous(tmp_path: Path) -> None:
    """Tester guard: 4.15 s is 0.15 s after a keyframe, so a copy restart starts ~2 s early.

    If the pre-roll were hidden (no ``delay_moov``) ``_restart_error`` would read 0 and every
    bound above would pass for the wrong reason.
    """
    src = _need("audio_two_lang.mkv")
    info = await probe(src)
    chosen = plan_for_audio(info, PROFILES["gen1_2"], None, 1)
    out = tmp_path / "o.mp4"
    argv = build_remux_command(
        "ffmpeg", src, out, chosen, audio_source_codec=planned_audio_codec(info, chosen),
        fragmented=True,
    )  # fmt: skip
    assert await _restart_error(argv, 4.15, out) > 1.0
