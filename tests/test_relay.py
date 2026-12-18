"""Tests for the loopback web-stream relay (FT2.5, ``core/relay.py``)."""

import asyncio
import gzip
import itertools
import logging
import shutil
import socket
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from urllib.parse import parse_qs

import aiohttp
import pytest
from aiohttp import abc as aiohttp_abc
from aiohttp import web
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import decision, devices, probe, transcode
from chromecastplaylist.core import logging as cc_logging
from chromecastplaylist.core.cast_adapter import DeviceInfo
from chromecastplaylist.core.errors import (
    InvalidDataError,
    ProbeError,
    TranscodeError,
    UnsupportedPlanError,
    WebStreamExpiredError,
    WebStreamMessageInvalidError,
    WebStreamProtectedError,
    WebStreamRelayError,
)
from chromecastplaylist.core.models import PlayMode, PlayPlan, SubtitleStream
from chromecastplaylist.core.relay import (
    TS_PACKET_SIZE,
    TS_SYNC_BYTE,
    FailureAction,
    LoopbackRelay,
    RelayConfig,
    RelayHostRewrite,
    TokenBucketPacer,
    _parse_avc_profile_level,
    build_picked_master,
    classify_upstream_error,
    classify_upstream_status,
    find_ts_sync,
    has_drm_key,
    is_public_ip,
    is_relay_url,
    learn_relay_rewrites,
    parse_hls_master,
    parse_retry_after,
    pick_audio_rendition,
    pick_variant,
    rewrite_media_playlist,
    rewrite_relay_url,
    strip_ts_prefix,
    validate_headers,
    validate_upstream_url,
)
from chromecastplaylist.core.seek import RestartingStream
from chromecastplaylist.core.server import MediaServer, PortRange, content_type_for
from chromecastplaylist.core.webstream import (
    AudioRendition,
    CapturedStream,
    CapturedSubtitle,
    StreamKind,
    StreamMetadata,
    StreamVariant,
)
from fake_cast import FakeCastAdapter

ROOT = Path(__file__).resolve().parent.parent
WEBSTREAM_MEDIA = ROOT / "tests" / "media" / "webstream"
TS_FIXTURE = ROOT / "tests" / "media" / "container_ts.ts"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_webstream_fixtures = pytest.mark.skipif(
    not (
        HAVE_FFMPEG
        and (WEBSTREAM_MEDIA / "main" / "master.m3u8").is_file()
        and (WEBSTREAM_MEDIA / "plain.mp4").is_file()
        and TS_FIXTURE.is_file()
    ),
    reason="needs ffmpeg/ffprobe and generated tests/media fixtures",
)


def _make_stream(
    *,
    kind: StreamKind = StreamKind.HLS,
    master_url: str = "http://127.0.0.1:9999/master.m3u8",
    headers: Mapping[str, str] | None = None,
    variants: tuple[StreamVariant, ...] = (),
    audio_renditions: tuple[AudioRendition, ...] = (),
    subtitles: tuple[CapturedSubtitle, ...] = (),
) -> CapturedStream:
    return CapturedStream(
        tab_id=1,
        page_url="https://watch.example.test/show/1",
        domain="watch.example.test",
        kind=kind,
        master_url=master_url,
        headers=MappingProxyType(dict(headers or {})),
        variants=variants,
        audio_renditions=audio_renditions,
        subtitles=subtitles,
        server_label="HD-1",
        metadata=StreamMetadata(title="Starfall Academy", season=1, episode=1),
        episodes=(),
    )


def _ts_packets(count: int, fill: int = 0x55) -> bytes:
    """Build ``count`` synthetic 188-byte MPEG-TS packets with 0x47 sync bytes."""
    pkt = bytes([TS_SYNC_BYTE]) + bytes([fill] * (TS_PACKET_SIZE - 1))
    return pkt * count


async def _start_fake_upstream(
    routes: list[tuple[str, str, Callable[[web.Request], Awaitable[web.StreamResponse]]]],
) -> tuple[web.AppRunner, int]:
    app = web.Application()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.5)
    await runner.setup()
    site = web.SockSite(runner, sock)
    await site.start()
    return runner, port


# ---- TS sync-byte prefix stripping (unit + hypothesis) --------------------------------------


def test_strip_ts_prefix_keeps_valid_ts_and_strips_png_prefix() -> None:
    ts = _ts_packets(6)
    assert strip_ts_prefix(ts) == ts
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x01\x02" * 120
    assert strip_ts_prefix(png + ts) == ts


def test_strip_ts_prefix_handles_short_3_packet_ts_and_non_ts_failsafe() -> None:
    short_ts = _ts_packets(3)
    prefix = b"JUNK_HEADER_BYTES" * 10
    assert strip_ts_prefix(prefix + short_ts) == short_ts
    fmp4 = b"\x00\x00\x00\x18stypmsdh\x00\x00\x00\x00msdhmsix" + b"\x00" * 500
    assert strip_ts_prefix(fmp4) == fmp4
    assert strip_ts_prefix(b"") == b""
    assert strip_ts_prefix(b"\x47short") == b"\x47short"


def test_strip_ts_prefix_skips_3_byte_coincidence_before_real_4_packet_ts() -> None:
    # Construct a prefix with an accidental 3-packet 0x47@188 run followed by non-0x47, then real TS
    bad = bytearray(b"\x11" * (4 * TS_PACKET_SIZE))
    bad[10] = TS_SYNC_BYTE
    bad[10 + TS_PACKET_SIZE] = TS_SYNC_BYTE
    bad[10 + 2 * TS_PACKET_SIZE] = TS_SYNC_BYTE
    # byte at 10 + 3 * TS_PACKET_SIZE stays 0x11 -> not a 4-packet run
    real_ts = _ts_packets(5, fill=0x22)
    assert strip_ts_prefix(bytes(bad) + real_ts) == real_ts


@given(
    prefix=st.binary(min_size=0, max_size=2048),
    packets=st.lists(
        st.binary(min_size=TS_PACKET_SIZE - 1, max_size=TS_PACKET_SIZE - 1),
        min_size=4,
        max_size=12,
    ),
)
@settings(max_examples=80, deadline=None)
def test_strip_ts_prefix_hypothesis_valid_ts(prefix: bytes, packets: list[bytes]) -> None:
    ts = b"".join(bytes([TS_SYNC_BYTE]) + p for p in packets)
    combined = prefix + ts
    stripped = strip_ts_prefix(combined)
    assert combined.endswith(stripped)
    assert len(stripped) >= len(ts)
    assert stripped[0] == TS_SYNC_BYTE
    assert all(stripped[k * TS_PACKET_SIZE] == TS_SYNC_BYTE for k in range(4))
    has_earlier_sync = any(
        combined[i] == TS_SYNC_BYTE
        and all(combined[i + k * TS_PACKET_SIZE] == TS_SYNC_BYTE for k in range(1, 4))
        for i in range(len(prefix))
        if i + 3 * TS_PACKET_SIZE < len(combined)
    )
    if not has_earlier_sync:
        assert stripped == ts


@given(data=st.binary(min_size=0, max_size=4096))
@settings(max_examples=80, deadline=None)
def test_strip_ts_prefix_hypothesis_arbitrary_bytes(data: bytes) -> None:
    out = strip_ts_prefix(data)
    assert isinstance(out, bytes)
    assert data.endswith(out)
    assert len(out) <= len(data)


# ---- variant & audio picking + master synthesis ---------------------------------------------


def test_pick_variant_gen1_prefers_1080p30_h264_within_profile() -> None:
    v_720 = StreamVariant(
        url="https://cdn.example/720.m3u8",
        width=1280,
        height=720,
        frame_rate=30.0,
        bandwidth=2_500_000,
        codecs="avc1.64001f,mp4a.40.2",
    )
    v_1080p30 = StreamVariant(
        url="https://cdn.example/1080p30.m3u8",
        width=1920,
        height=1080,
        frame_rate=30.0,
        bandwidth=5_000_000,
        codecs="avc1.640028,mp4a.40.2",
    )
    v_1080p60 = StreamVariant(
        url="https://cdn.example/1080p60.m3u8",
        width=1920,
        height=1080,
        frame_rate=60.0,
        bandwidth=8_000_000,
        codecs="avc1.64002a,mp4a.40.2",
    )
    v_1080_10bit = StreamVariant(
        url="https://cdn.example/1080_10bit.m3u8",
        width=1920,
        height=1080,
        frame_rate=24.0,
        bandwidth=6_000_000,
        codecs="avc1.6e0028,mp4a.40.2",
    )
    v_4k_hevc = StreamVariant(
        url="https://cdn.example/4k.m3u8",
        width=3840,
        height=2160,
        frame_rate=60.0,
        bandwidth=18_000_000,
        codecs="hvc1.2.4.L153.B0,mp4a.40.2",
    )
    variants = (v_720, v_1080p30, v_1080p60, v_1080_10bit, v_4k_hevc)
    assert pick_variant(variants, devices.GEN1_2) == v_1080p30
    assert pick_variant(variants, devices.GOOGLE_TV_4K) == v_4k_hevc
    assert pick_variant(variants, devices.AUDIO_ONLY) == v_720


def test_pick_variant_hevc_only_on_gen1_picks_1080p_over_4k() -> None:
    v_720 = StreamVariant(
        url="https://cdn.example/720.m3u8",
        width=1280,
        height=720,
        frame_rate=24.0,
        codecs="hvc1.1.6.L93",
    )
    v_1080 = StreamVariant(
        url="https://cdn.example/1080.m3u8",
        width=1920,
        height=1080,
        frame_rate=24.0,
        codecs="hvc1.1.6.L120",
    )
    v_4k = StreamVariant(
        url="https://cdn.example/4k.m3u8",
        width=3840,
        height=2160,
        frame_rate=24.0,
        codecs="hvc1.1.6.L150",
    )
    assert pick_variant((v_720, v_1080, v_4k), devices.GEN1_2) == v_1080
    assert pick_variant((v_4k,), devices.GEN1_2) == v_4k
    assert pick_variant((), devices.GEN1_2) is None


def test_pick_variant_gen1_skips_1080p_above_level_41_for_a_fitting_variant() -> None:
    # BF7.3 [HW]: 1080p High at level 5.0 stalls on Gen1; Main 4.0 1080p plays.
    def variant(name: str, height: int, codecs: str, bandwidth: int) -> StreamVariant:
        return StreamVariant(
            url=f"https://cdn.example/{name}.m3u8",
            width=height * 16 // 9,
            height=height,
            frame_rate=23.976,
            bandwidth=bandwidth,
            codecs=f"{codecs},mp4a.40.2",
        )

    high50 = variant("1080-high50", 1080, "avc1.640032", 1_500_000)
    main40 = variant("1080-main40", 1080, "avc1.4d0028", 1_200_000)
    hd = variant("720-high50", 720, "avc1.640032", 900_000)
    assert pick_variant((high50, main40, hd), devices.GEN1_2) == main40
    # at 720 lines the level is not judged (the 640x360 at 5.1 fact): 720p beats 1080p High 5.0
    assert pick_variant((high50, hd), devices.GEN1_2) == hd
    # only High 5.0 1080p: still picked (the plan then transcodes the video)
    assert pick_variant((high50,), devices.GEN1_2) == high50
    # devices that take level 5.0 keep the higher-bandwidth 1080p variant
    assert pick_variant((high50, main40), devices.GOOGLE_TV_4K) == high50
    # unparseable or legacy tags cannot be judged and do not demote a variant
    legacy = variant("1080-legacy", 1080, "avc1.100.50", 2_000_000)
    assert pick_variant((legacy, hd), devices.GEN1_2) == legacy


def test_pick_variant_level_check_through_a_parsed_master_and_odd_codecs() -> None:
    # BF7.3: the CODECS level check works on a real master text; odd tags never break the pick.
    master = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1920x1080,FRAME-RATE=23.976,CODECS="mp4a.40.2,AVC1.640032"\n'
        "hi50.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=1400000,RESOLUTION=1920x1080,FRAME-RATE=23.976,CODECS="avc3.4D0028,mp4a.40.2"\n'
        "main40.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=1280x720,FRAME-RATE=23.976,CODECS="avc1.64001f,mp4a.40.2"\n'
        "hd.m3u8\n"
    )
    variants, _ = parse_hls_master(master, "https://cdn.example/m/master.m3u8")
    by_name = {v.url.rsplit("/", 1)[-1]: v for v in variants}
    hi50, main40, hd = by_name["hi50.m3u8"], by_name["main40.m3u8"], by_name["hd.m3u8"]
    # audio listed first and upper-case hex still parse; avc3 Main 4.0 1080p wins on Gen1
    assert pick_variant(variants, devices.GEN1_2) == main40
    assert pick_variant((hi50, hd), devices.GEN1_2) == hd
    # Gen3/Ultra cap H.264 at 4.2: same choice as the engine (High 5.0 would transcode there too)
    assert pick_variant((hi50, main40), devices.GEN3) == main40
    # Google TV takes level 5.0: the higher-bandwidth 1080p stays
    assert pick_variant((hi50, main40), devices.GOOGLE_TV_HD) == hi50
    # audio-only devices: lowest bandwidth, untouched by the level check
    assert pick_variant(variants, devices.AUDIO_ONLY) == hd
    # a group with Gen1 judges like Gen1
    assert pick_variant(variants, devices.group_profile([devices.GEN1_2, devices.GEN3])) == main40

    def v(name: str, codecs: str | None, height: int = 1080) -> StreamVariant:
        return StreamVariant(
            url=f"https://cdn.example/{name}.m3u8",
            width=height * 16 // 9,
            height=height,
            frame_rate=23.976,
            bandwidth=height * 1000,
            codecs=codecs,
        )

    def pick(*vs: StreamVariant) -> str:
        chosen = pick_variant(vs, devices.GEN1_2)
        assert chosen is not None
        return chosen.url.rsplit("/", 1)[-1].removesuffix(".m3u8")

    hd = v("hd", "avc1.64001f", 720)
    # High 10 at 1080p 4.0 is still rejected (bit depth), 720p wins
    assert pick(v("hi10", "avc1.6e0028"), hd) == "hd"
    # Extended profile is not a Cast profile: no direct fit
    assert pick(v("ext", "avc1.580028"), hd) == "hd"
    # no CODECS or a malformed tag cannot be judged: the 1080p keeps tier 1 (probe decides)
    for odd in (None, "", "avc1.6400", "avc1.640032x", "avc1.64003g"):
        assert pick(v("odd", odd), hd) == "odd", odd
    # level 4.1 High at 1080p still fits Gen1 directly
    assert pick(v("hi41", "avc1.640029"), hd) == "hi41"
    # 720p at level 5.1 is not judged on Gen1 (the 640x360 at 5.1 fact extended to 720 lines)
    assert pick(v("hd51", "avc1.640033", 720), v("sd", "avc1.64001e", 480)) == "hd51"


@pytest.mark.parametrize(
    ("codecs", "expected"),
    [
        ("avc1.640032,mp4a.40.2", ("high", 50)),
        ("mp4a.40.2, avc1.4D0028", ("main", 40)),
        ("avc1.42e01e", ("constrained baseline", 30)),
        ("avc1.42001e", ("baseline", 30)),
        ("avc3.6e0029", ("high 10", 41)),
        ("avc1.990029", (None, 41)),
        ("avc1.66.30", (None, None)),
        ("avc1.64zz28", (None, None)),
        ("hvc1.1.6.L120", (None, None)),
        (None, (None, None)),
    ],
)
def test_parse_avc_profile_level(
    codecs: str | None, expected: tuple[str | None, int | None]
) -> None:
    assert _parse_avc_profile_level(codecs) == expected


def test_pick_audio_rendition_language_default_and_name() -> None:
    v = StreamVariant(url="https://cdn.example/v.m3u8", audio_group="aud")
    en = AudioRendition(group_id="aud", name="English", language="en", default=True)
    ja = AudioRendition(
        group_id="aud", name="Japanese", language="jpn", url="https://cdn.example/ja.m3u8"
    )
    other = AudioRendition(group_id="other", name="French", language="fr", default=True)
    assert pick_audio_rendition(v, (en, ja, other)) == en
    assert pick_audio_rendition(v, (en, ja, other), preferred_languages=("ja",)) == ja
    assert pick_audio_rendition(v, (en, ja, other), preferred_languages=("eng",)) == en
    assert pick_audio_rendition(v, (en, ja, other), audio_name="japanese") == ja


def test_pick_audio_rendition_prefers_the_page_choice() -> None:
    """BF7.5: the rendition the page plays beats DEFAULT, preferred languages and audio_name."""
    v = StreamVariant(url="https://cdn.example/v.m3u8", audio_group="stereo")
    ja = AudioRendition(
        group_id="stereo", name="Japanese", language="jpn", default=True, url="https://c/ja"
    )
    en = AudioRendition(group_id="stereo", name="English", language="eng", url="https://c/en")
    en_page = AudioRendition(
        group_id="stereo", name="English", language="eng", url="https://c/en", active=True
    )
    # Old behaviour (the reported bug): DEFAULT=YES Japanese wins without a page choice.
    assert pick_audio_rendition(v, (ja, en)) == ja
    assert pick_audio_rendition(v, (ja, en_page)) == en_page
    assert (
        pick_audio_rendition(v, (ja, en_page), preferred_languages=("ja",), audio_name="Japanese")
        == en_page
    )
    # The page's rendition is in a group the picked variant does not use: same name, then language.
    lo = StreamVariant(url="https://cdn.example/lo.m3u8", audio_group="lo")
    lo_ja = AudioRendition(group_id="lo", name="Japanese", language="ja", default=True)
    lo_en = AudioRendition(group_id="lo", name="English (US)", language="en-US")
    lo_en_named = AudioRendition(group_id="lo", name="english", language=None)
    assert pick_audio_rendition(lo, (ja, en_page, lo_ja, lo_en)) == lo_en
    assert pick_audio_rendition(lo, (ja, en_page, lo_ja, lo_en, lo_en_named)) == lo_en_named
    # No match for the page's choice in the variant's group: today's rules apply.
    fr_page = AudioRendition(group_id="stereo", name="French", language="fr", active=True)
    assert pick_audio_rendition(lo, (fr_page, lo_ja, lo_en)) == lo_ja


def test_pick_audio_rendition_page_choice_edges() -> None:
    """BF7.5: an untagged page rendition in another group matches by name only; with no match the
    page's audio label and preferred languages still apply; no variant group means no audio."""
    lo = StreamVariant(url="https://cdn.example/lo.m3u8", audio_group="lo")
    page = AudioRendition(group_id="hi", name="Dub", language=None, url="https://c/hi", active=True)
    lo_ja = AudioRendition(group_id="lo", name="Japanese", language="ja", default=True)
    lo_en = AudioRendition(group_id="lo", name="English", language="en")
    lo_dub = AudioRendition(group_id="lo", name="DUB ", language="en")
    # Untagged language: no language fallback, so the old rules (DEFAULT) pick.
    assert pick_audio_rendition(lo, (page, lo_ja, lo_en)) == lo_ja
    # Name match is case- and space-insensitive.
    assert pick_audio_rendition(lo, (page, lo_ja, lo_en, lo_dub)) == lo_dub
    # No match: audio_name, then preferred languages, as before.
    assert pick_audio_rendition(lo, (page, lo_ja, lo_en), audio_name="english") == lo_en
    assert pick_audio_rendition(lo, (page, lo_ja, lo_en), preferred_languages=("en",)) == lo_en
    # A variant without an audio group (muxed audio) ignores the page choice.
    muxed = StreamVariant(url="https://cdn.example/m.m3u8")
    assert pick_audio_rendition(muxed, (page, lo_ja)) is None


async def test_register_uses_the_page_audio_rendition(caplog: pytest.LogCaptureFixture) -> None:
    """BF7.5: the picked master names the page's rendition, and the log says it was the page's."""
    v = StreamVariant(
        url="http://127.0.0.1:9999/v.m3u8",
        audio_group="stereo",
        width=1280,
        height=720,
        codecs="avc1.4D401F,mp4a.40.2",
    )
    ja = AudioRendition(
        group_id="stereo",
        name="Japanese",
        language="jpn",
        default=True,
        url="http://127.0.0.1:9999/ja.m3u8",
    )
    en = AudioRendition(
        group_id="stereo",
        name="English",
        language="eng",
        url="http://127.0.0.1:9999/en.m3u8",
        active=True,
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True))
    await relay.start()
    try:
        with caplog.at_level(logging.INFO, logger="chromecastplaylist.core.relay"):
            session = relay.register(
                _make_stream(variants=(v,), audio_renditions=(ja, en)), profile=devices.GEN1_2
            )
        assert session.picked_audio == en
        assert 'NAME="English"' in session._state.master_body
        assert 'NAME="Japanese"' not in session._state.master_body
        assert "audio=eng (page choice)" in caplog.text
    finally:
        await relay.stop()


def test_build_picked_master_sanitizes_attributes_and_drops_extras() -> None:
    v = StreamVariant(
        url="https://cdn.example/v.m3u8",
        bandwidth=900_000,
        width=1280,
        height=720,
        frame_rate=24.0,
        codecs='avc1.4d401f,"injected',
        audio_group="g",
    )
    a = AudioRendition(group_id="g", name='Eng"lish', language="en", channels="2")
    master = build_picked_master(
        v, "/r/u/1.m3u8?token=T", audio=a, audio_relay_url="/r/u/2.m3u8?token=T"
    )
    assert master.startswith("#EXTM3U\n")
    assert 'NAME="English"' in master
    assert 'CODECS="avc1.4d401f,injected"' in master
    assert 'URI="/r/u/2.m3u8?token=T"' in master
    assert "/r/u/1.m3u8?token=T\n" in master
    assert "SUBTITLES" not in master


# ---- playlist rewriting, DRM, relay-host rewrites -------------------------------------------


def test_rewrite_media_playlist_honest_suffixes_and_drm_refusal() -> None:
    registered: list[tuple[str, str, str]] = []

    def reg(url: str, kind: object, suffix: str) -> str:
        registered.append((url, str(kind), suffix))
        return f"/r/u/{len(registered)}{suffix}?token=T"

    ts_pl = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:4\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="secret.png"\n'
        '#EXT-X-I-FRAME-STREAM-INF:URI="iframe.m3u8"\n'
        "#EXTINF:4.0,\n"
        "seg0.jpg\n"
        "#EXTINF:4.0,\n"
        "seg1.html?sig=abc\n"
        "#EXT-X-ENDLIST\n"
    )
    out = rewrite_media_playlist(ts_pl, "https://cdn.example/ep1/play.m3u8", reg)
    assert "I-FRAME" not in out
    assert 'URI="/r/u/1.key?token=T"' in out
    assert "/r/u/2.ts?token=T" in out
    assert "/r/u/3.ts?token=T" in out
    assert registered[0] == ("https://cdn.example/ep1/secret.png", "key", ".key")
    assert registered[1] == ("https://cdn.example/ep1/seg0.jpg", "segment_ts", ".ts")
    assert registered[2] == ("https://cdn.example/ep1/seg1.html?sig=abc", "segment_ts", ".ts")

    # fMP4 playlist gets .mp4 init and .m4s segments
    registered.clear()
    fmp4_pl = '#EXTM3U\n#EXT-X-MAP:URI="init.png"\n#EXTINF:2.0,\nchunk0.jpg\n#EXT-X-ENDLIST\n'
    out_fmp4 = rewrite_media_playlist(fmp4_pl, "https://cdn.example/ep1/v.m3u8", reg)
    assert 'URI="/r/u/1.mp4?token=T"' in out_fmp4
    assert "/r/u/2.m4s?token=T" in out_fmp4
    assert registered[0][1] == "init"
    assert registered[1][1] == "segment_fmp4"

    # DRM refused
    drm_pl = (
        '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="https://lic.example/k"\n#EXTINF:2.0,\nseg0.ts\n'
    )
    assert has_drm_key(drm_pl)
    with pytest.raises(WebStreamProtectedError):
        rewrite_media_playlist(drm_pl, "https://cdn.example/v.m3u8", reg)


def test_relay_host_rewrite_and_learning() -> None:
    rules = learn_relay_rewrites(
        ["https://origin.example/v/ep1/seg0.jpg", "https://origin.example/v/ep1/seg1.jpg"],
        ["https://relay1.example.net/v/ep1/seg0.jpg?domain=origin.example"],
    )
    assert rules == (
        RelayHostRewrite(
            source_host="origin.example",
            relay_host="relay1.example.net",
            scheme="https",
            domain_param="domain",
            relay_port=None,
        ),
    )
    rewritten = rewrite_relay_url("https://origin.example/v/ep1/seg2.jpg?sig=9", rules)
    assert rewritten == "https://relay1.example.net/v/ep1/seg2.jpg?sig=9&domain=origin.example"
    assert (
        rewrite_relay_url("https://other.example/seg.ts", rules) == "https://other.example/seg.ts"
    )


# ---- SSRF, header injection, failure table, pacer, protocol whitelist -----------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/a.ts",
        "data:text/plain,abc",
        "gopher://example.com/",
        "http://user:pass@example.com/a.m3u8",
        "http://localhost/a.m3u8",
        "http://sub.localhost/a.m3u8",
        "http://printer.local/a.m3u8",
        "http://svc.internal/a.m3u8",
        "http://127.0.0.1/a.m3u8",
        "http://127.0.0.2:8080/a.m3u8",
        "http://10.1.2.3/a.m3u8",
        f"http://{172}.{16}.5.1/a.m3u8",
        "http://192.168.7.1/a.m3u8",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/a.m3u8",
        "http://0.0.0.0/a.m3u8",
        "http://224.0.0.1/a.m3u8",
        "http://[::1]/a.m3u8",
        "http://[::ffff:127.0.0.1]/a.m3u8",
        "http://[::ffff:10.1.2.3]/a.m3u8",
        "http://[fc00::1]/a.m3u8",
        "http://[fe80::1]/a.m3u8",
        "http://[2002:7f00:0001::1]/a.m3u8",
        "http://2130706433/a.m3u8",
        "http://0x7f000001/a.m3u8",
        "http://0177.0.0.1/a.m3u8",
        "http://127.1/a.m3u8",
        "https://example.com/a\r\nX-Bad: 1",
    ],
)
def test_validate_upstream_url_refuses_private_and_forbidden(bad_url: str) -> None:
    with pytest.raises(WebStreamRelayError):
        validate_upstream_url(bad_url, allow_private=False)


def test_validate_upstream_url_allows_public_and_enforces_scheme_even_in_test_mode() -> None:
    assert validate_upstream_url("https://93.184.216.34/a.m3u8") == "https://93.184.216.34/a.m3u8"
    assert (
        validate_upstream_url("https://cdn.example.com/a.m3u8") == "https://cdn.example.com/a.m3u8"
    )
    assert validate_upstream_url("http://127.0.0.1:9000/a.m3u8", allow_private=True)
    with pytest.raises(WebStreamRelayError):
        validate_upstream_url("file:///etc/passwd", allow_private=True)


def test_is_public_ip_edge_cases() -> None:
    import ipaddress

    assert is_public_ip(ipaddress.ip_address("93.184.216.34"))
    assert is_public_ip(ipaddress.ip_address("2606:2800:220:1::1"))
    assert not is_public_ip(ipaddress.ip_address("127.0.0.1"))
    assert not is_public_ip(ipaddress.ip_address("::ffff:192.168.7.1"))
    assert not is_public_ip(ipaddress.ip_address("169.254.169.254"))


@pytest.mark.parametrize(
    "bad_headers",
    [
        {"X-Evil": "1"},
        {"Host": "evil.com"},
        {"Authorization": "Bearer secret"},
        {"Referer": "https://ok.test/\r\nX-Injected: yes"},
        {"User-Agent": "bad\x00ua"},
        {"Cookie\r\n": "a=b"},
    ],
)
def test_validate_headers_blocks_injection_and_unknown_headers(bad_headers: dict[str, str]) -> None:
    with pytest.raises(WebStreamMessageInvalidError):
        validate_headers(bad_headers)


def test_failure_table_and_retry_after() -> None:
    assert classify_upstream_status(429) is FailureAction.RETRY
    assert classify_upstream_status(500) is FailureAction.RETRY
    assert classify_upstream_status(503) is FailureAction.RETRY
    assert classify_upstream_status(403) is FailureAction.EXPIRED
    assert classify_upstream_status(410) is FailureAction.EXPIRED
    assert classify_upstream_status(404) is FailureAction.FAIL
    assert classify_upstream_status(400) is FailureAction.FAIL
    assert classify_upstream_error(TimeoutError()) is FailureAction.RETRY
    assert classify_upstream_error(aiohttp.ClientConnectionError()) is FailureAction.RETRY
    assert classify_upstream_error(WebStreamProtectedError("drm")) is FailureAction.FAIL
    assert parse_retry_after("2.5", cap_s=10.0) == 2.5
    assert parse_retry_after("999", cap_s=5.0) == 5.0
    assert parse_retry_after("-1") is None
    assert parse_retry_after("invalid") is None


async def test_token_bucket_pacer_spaces_requests_and_adapts_on_429() -> None:
    now = 100.0
    slept: list[float] = []

    def clock() -> float:
        return now

    async def fake_sleep(dt: float) -> None:
        nonlocal now
        slept.append(dt)
        now += dt

    pacer = TokenBucketPacer(
        rate_per_s=2.0, burst=2.0, min_rate_per_s=0.5, clock=clock, sleeper=fake_sleep
    )
    # First 2 fit the burst immediately
    assert await pacer.acquire("cdn.example") == 0.0
    assert await pacer.acquire("cdn.example") == 0.0
    # Third waits 0.5 s (1 / 2.0 req/s)
    assert await pacer.acquire("cdn.example") == pytest.approx(0.5)
    # 429 halves rate to 1.0 req/s and honours Retry-After=1.5
    pacer.note_rate_limited("cdn.example", retry_after_s=1.5)
    assert pacer.current_rate("cdn.example") == pytest.approx(1.0)
    wait = await pacer.acquire("cdn.example")
    assert wait == pytest.approx(1.5)
    # Successes gradually recover rate
    pacer.note_success("cdn.example")
    assert pacer.current_rate("cdn.example") > 1.0


def test_protocol_whitelist_only_for_relay_urls_and_token_redacted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    relay_url = "http://127.0.0.1:43210/r/master.m3u8?token=SUPERSECRETTOKEN123"
    assert is_relay_url(relay_url)
    for bad in (
        "https://127.0.0.1:43210/r/master.m3u8?token=x",
        "http://localhost:43210/r/master.m3u8?token=x",
        "http://127.0.0.2:43210/r/master.m3u8?token=x",
        "http://192.168.1.5:43210/r/master.m3u8?token=x",
        "http://example.com:80/r/master.m3u8?token=x",
        "http://127.0.0.1:43210/not-relay",
        "http://user@127.0.0.1:43210/r/master.m3u8",
        "file:///etc/passwd",
        "http://127.0.0.1:43210/r/master.m3u8\n-f",
    ):
        assert not is_relay_url(bad), bad

    # Local files strictly keep -protocol_whitelist file (even with a sneaky filename)
    sneaky_path = Path("http://127.0.0.1:43210/r/master.m3u8")
    fp_local = probe.ffprobe_command("ffprobe", sneaky_path)
    assert fp_local[fp_local.index("-protocol_whitelist") + 1] == "file"

    fp_relay = probe.ffprobe_relay_command("ffprobe", relay_url)
    assert fp_relay[fp_relay.index("-protocol_whitelist") + 1] == "file,http,tcp"
    assert fp_relay[-1] == relay_url
    with pytest.raises(InvalidDataError):
        probe.ffprobe_relay_command("ffprobe", "http://example.com/a.m3u8")

    remux_plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    audio_plan = PlayPlan(
        mode=PlayMode.AUDIO_TRANSCODE,
        container="mp4",
        video_index=0,
        audio_index=1,
        audio_codec="aac",
        audio_channels=2,
    )
    video_plan = PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE,
        container="mp4",
        video_index=0,
        audio_index=1,
        video_codec="h264",
        audio_codec="copy",
    )

    for argv in (
        transcode.build_remux_command(
            "ffmpeg", sneaky_path, Path("/t/o.mp4"), remux_plan, audio_source_codec="aac"
        ),
        transcode.build_audio_transcode_command(
            "ffmpeg", sneaky_path, Path("/t/o.mp4"), audio_plan
        ),
        transcode.build_video_transcode_command(
            "ffmpeg", sneaky_path, Path("/t/o.mp4"), video_plan, audio_source_codec="aac"
        ),
    ):
        assert argv[argv.index("-protocol_whitelist") + 1] == "file"

    for argv in (
        transcode.build_remux_command(
            "ffmpeg", relay_url, Path("/t/o.mp4"), remux_plan, audio_source_codec="aac"
        ),
        transcode.build_audio_transcode_command("ffmpeg", relay_url, Path("/t/o.mp4"), audio_plan),
        transcode.build_video_transcode_command(
            "ffmpeg", relay_url, Path("/t/o.mp4"), video_plan, audio_source_codec="aac"
        ),
    ):
        assert argv[argv.index("-protocol_whitelist") + 1] == "file,http,tcp"
        assert argv[argv.index("-i") + 1] == relay_url

    with pytest.raises(InvalidDataError):
        transcode.build_remux_command(
            "ffmpeg",
            "https://example.com/m.m3u8",
            Path("/t/o.mp4"),
            remux_plan,
            audio_source_codec="aac",
        )

    burn_plan = PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE,
        container="mp4",
        video_index=0,
        audio_index=1,
        video_codec="h264",
        audio_codec="copy",
        burn_subtitle_index=2,
    )
    with pytest.raises(UnsupportedPlanError):
        transcode.build_video_transcode_command(
            "ffmpeg",
            relay_url,
            Path("/t/o.mp4"),
            burn_plan,
            audio_source_codec="aac",
            subtitles=(SubtitleStream(index=2, codec="subrip", is_text=True),),
        )

    # Token is masked at BOTH INFO and DEBUG in log_ffmpeg_command
    test_log = logging.getLogger("chromecastplaylist.test.relay_redact")
    with caplog.at_level(logging.DEBUG, logger="chromecastplaylist.test.relay_redact"):
        cc_logging.log_ffmpeg_command(test_log, fp_relay)
    assert len(caplog.records) == 2
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "SUPERSECRETTOKEN123" not in msg
        assert "token=***" in msg


def test_relay_fragmented_commands_cut_2s_fragments_and_local_ones_do_not() -> None:
    """BF7.1.2: every fragmented MP4 command read from a relay URL carries
    ``-frag_duration 2000000`` next to ``-movflags`` (remux, audio and video transcode, the
    stdout pipe, and after ``with_start``); local files and non-fragmented outputs never do."""
    relay_url = "http://127.0.0.1:43210/r/master.m3u8?token=T"
    local = Path("/m/a.mkv")
    remux = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    audio = PlayPlan(
        mode=PlayMode.AUDIO_TRANSCODE,
        container="mp4",
        video_index=0,
        audio_index=1,
        audio_codec="aac",
        audio_channels=2,
    )
    video = PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE,
        container="mp4",
        video_index=0,
        audio_index=1,
        video_codec="h264",
        audio_codec="copy",
    )

    def builds(source: Path | str, out: Path | None, frag: bool) -> list[list[str]]:
        return [
            transcode.build_remux_command(
                "ffmpeg", source, out, remux, audio_source_codec="aac", fragmented=frag
            ),
            transcode.build_audio_transcode_command("ffmpeg", source, out, audio, fragmented=frag),
            transcode.build_video_transcode_command(
                "ffmpeg", source, out, video, audio_source_codec="aac", fragmented=frag
            ),
        ]

    def frag_option(argv: list[str]) -> str | None:
        if "-frag_duration" not in argv:
            return None
        at = argv.index("-frag_duration")
        assert argv[at - 2] == "-movflags"  # an output option, after the movflags
        assert at > argv.index("-i")
        return argv[at + 1]

    relayed = builds(relay_url, Path("/t/o.mp4"), True) + builds(relay_url, None, False)
    for argv in relayed:
        assert frag_option(argv) == "2000000" == transcode.RELAY_FRAGMENT_US
        assert "frag_keyframe" in argv[argv.index("-movflags") + 1]
        started = transcode.with_start(argv, 125.5)
        assert frag_option(started) == "2000000"
        assert started.index("-ss") < started.index("-i")
        assert "delay_moov" in started[started.index("-movflags") + 1]

    for argv in (
        builds(local, Path("/t/o.mp4"), True)
        + builds(local, None, False)
        + builds(local, Path("/t/o.mp4"), False)
        + builds(relay_url, Path("/t/o.mp4"), False)  # a complete (faststart) file
    ):
        assert "-frag_duration" not in argv
        assert "-frag_duration" not in transcode.with_start(argv, 30.0)


# ---- HTTP integration tests with fake upstream ----------------------------------------------


async def test_relay_auth_host_check_no_open_proxy_and_revocation() -> None:
    async def ok(_req: web.Request) -> web.Response:
        return web.Response(text="#EXTM3U\n#EXT-X-ENDLIST\n")

    up_runner, up_port = await _start_fake_upstream([("GET", "/v.m3u8", ok)])
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True))
    try:
        port = await relay.start()
        assert relay.port == port
        stream = _make_stream(
            kind=StreamKind.HLS_MEDIA,
            master_url=f"http://127.0.0.1:{up_port}/v.m3u8",
        )
        session = relay.register(stream)
        # Repr never leaks token or URLs
        assert session.token not in repr(session)
        assert session.media_url not in repr(session)

        async with aiohttp.ClientSession() as client:
            # Missing token -> 403
            async with client.get(f"http://127.0.0.1:{port}/r/master.m3u8") as r:
                assert r.status == 403
            # Wrong token -> 403
            async with client.get(f"http://127.0.0.1:{port}/r/master.m3u8?token=wrong") as r:
                assert r.status == 403
            # DNS rebinding Host mismatch -> 403
            async with client.get(session.media_url, headers={"Host": f"evil.example:{port}"}) as r:
                assert r.status == 403
            async with client.get(session.media_url, headers={"Host": f"localhost:{port}"}) as r:
                assert r.status == 403
            # Open-proxy attempts -> 404
            async with client.get(
                f"http://127.0.0.1:{port}/r/u/999.ts?token={session.token}&url=http://127.0.0.1:{up_port}/v.m3u8"
            ) as r:
                assert r.status == 404
            async with client.get(
                f"http://127.0.0.1:{port}/http://127.0.0.1:{up_port}/v.m3u8?token={session.token}"
            ) as r:
                assert r.status == 404
            # Valid request -> 200
            async with client.get(session.media_url) as r:
                assert r.status == 200
                assert "#EXTM3U" in await r.text()
            # Revoke -> 403 immediately
            relay.revoke(session.token)
            async with client.get(session.media_url) as r:
                assert r.status == 403
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_ssrf_blocks_private_dns_rebinding_and_redirects() -> None:
    hits = 0

    async def secret_target(_req: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        return web.Response(text="SECRET")

    up_runner, up_port = await _start_fake_upstream([("GET", "/secret", secret_target)])

    class RebindResolver(aiohttp_abc.AbstractResolver):
        async def resolve(
            self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
        ) -> list[aiohttp_abc.ResolveResult]:
            return [
                {
                    "hostname": host,
                    "host": "127.0.0.1",
                    "port": port,
                    "family": socket.AF_INET,
                    "proto": 0,
                    "flags": 0,
                }
            ]

        async def close(self) -> None:
            return None

    # Default allow_private_upstreams=False
    relay = LoopbackRelay(RelayConfig(max_retries=0), resolver=RebindResolver())
    try:
        await relay.start()
        # Direct private IP refused at registration
        with pytest.raises(WebStreamRelayError):
            relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/secret",
                )
            )
        # Public-looking hostname that DNS-rebinds to 127.0.0.1 refused before connecting
        session = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://rebind.example.test:{up_port}/secret",
            )
        )
        async with aiohttp.ClientSession() as client, client.get(session.media_url) as r:
            assert r.status == 403
        assert hits == 0
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_redirect_blocks_private_target_and_strips_cookie_cross_host() -> None:
    seen_headers: list[dict[str, str]] = []
    secret_hits = 0

    async def redir_to_private(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location="http://169.254.169.254/latest/meta-data/")

    async def redir_cross_host(req: web.Request) -> web.Response:
        target_port = int(req.query["to"])
        raise web.HTTPFound(location=f"http://127.0.0.1:{target_port}/final")

    async def final_handler(req: web.Request) -> web.Response:
        seen_headers.append(dict(req.headers))
        return web.Response(body=b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhi\n")

    async def secret(_req: web.Request) -> web.Response:
        nonlocal secret_hits
        secret_hits += 1
        return web.Response(text="NO")

    r1, p1 = await _start_fake_upstream(
        [
            ("GET", "/redir_priv", redir_to_private),
            ("GET", "/redir_cross", redir_cross_host),
        ]
    )
    r2, p2 = await _start_fake_upstream([("GET", "/final", final_handler), ("GET", "/s", secret)])
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        # Cross-host (different port) redirect strips Cookie while keeping Referer
        s = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{p1}/redir_cross?to={p2}",
                headers={"Referer": "https://player.test/", "Cookie": "sid=SECRET"},
                subtitles=(
                    CapturedSubtitle(
                        url=f"http://127.0.0.1:{p1}/redir_cross?to={p2}",
                        label="English",
                        language="en",
                    ),
                ),
            )
        )
        body = await relay.fetch_subtitle(s.token, 0)
        assert body.startswith(b"WEBVTT")
        assert len(seen_headers) == 1
        assert seen_headers[0].get("Referer") == "https://player.test/"
        assert "Cookie" not in seen_headers[0]
        assert secret_hits == 0
    finally:
        await relay.stop()
        await r1.cleanup()
        await r2.cleanup()


async def test_relay_forwards_only_captured_headers_and_rewrites_relay_host() -> None:
    captured_requests: list[tuple[str, dict[str, str], dict[str, list[str]]]] = []
    ts_payload = _ts_packets(5, fill=0x33)
    png_prefix = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100

    async def playlist_handler(req: web.Request) -> web.Response:
        captured_requests.append((req.path, dict(req.headers), parse_qs(req.query_string)))
        if (
            req.headers.get("Referer") != "https://player.test/"
            or req.headers.get("Cookie") != "tok=1"
        ):
            return web.Response(status=403)
        return web.Response(
            text="#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\nhttps://blocked-cdn.test/seg0.jpg\n#EXT-X-ENDLIST\n"
        )

    async def relay_host_handler(req: web.Request) -> web.Response:
        captured_requests.append((req.path, dict(req.headers), parse_qs(req.query_string)))
        if req.query.get("domain") != "blocked-cdn.test":
            return web.Response(status=403)
        if req.headers.get("Referer") != "https://player.test/":
            return web.Response(status=403)
        return web.Response(body=png_prefix + ts_payload, content_type="image/png")

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/v.m3u8", playlist_handler), ("GET", "/seg0.jpg", relay_host_handler)]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        stream = _make_stream(
            kind=StreamKind.HLS_MEDIA,
            master_url=f"http://127.0.0.1:{up_port}/v.m3u8",
            headers={
                "Referer": "https://player.test/",
                "Origin": "https://player.test",
                "User-Agent": "TestBrowser/1.0",
                "Cookie": "tok=1",
            },
        )
        session = relay.register(
            stream,
            host_rewrites=(
                RelayHostRewrite(
                    source_host="blocked-cdn.test",
                    relay_host="127.0.0.1",
                    scheme="http",
                    domain_param="domain",
                    relay_port=up_port,
                ),
            ),
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(
                session.media_url,
                headers={"X-Injected": "should-not-forward", "Authorization": "Bearer nope"},
            ) as r:
                assert r.status == 200
                pl = await r.text()
            seg_line = next(ln for ln in pl.splitlines() if ln.startswith("/r/u/"))
            assert seg_line.split("?")[0].endswith(".ts")
            async with client.get(f"http://127.0.0.1:{relay.port}{seg_line}") as r:
                assert r.status == 200
                assert r.headers["Content-Type"] == "video/mp2t"
                got = await r.read()
        assert got == ts_payload
        assert len(captured_requests) == 2
        for _path, hdrs, _qs in captured_requests:
            assert hdrs.get("Referer") == "https://player.test/"
            assert hdrs.get("Origin") == "https://player.test"
            assert hdrs.get("User-Agent") == "TestBrowser/1.0"
            assert "X-Injected" not in hdrs
            assert "Authorization" not in hdrs
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_subtitles_pass_through_byte_for_byte() -> None:
    raw_vtt = (
        b"\xef\xbb\xbfWEBVTT\r\n\r\n"
        b"1\r\n00:00:01.250 --> 00:00:03.750\r\n"
        b"<b>Caf\xc3\xa9</b>  --  exact   spacing!\r\n\r\n"
    )

    async def sub_handler(_req: web.Request) -> web.Response:
        return web.Response(body=raw_vtt, content_type="text/vtt")

    up_runner, up_port = await _start_fake_upstream([("GET", "/sub.vtt", sub_handler)])
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True))
    try:
        await relay.start()
        stream = _make_stream(
            kind=StreamKind.HLS_MEDIA,
            master_url=f"http://127.0.0.1:{up_port}/sub.vtt",
            subtitles=(
                CapturedSubtitle(
                    url=f"http://127.0.0.1:{up_port}/sub.vtt",
                    label="English",
                    language="en",
                    format="vtt",
                ),
            ),
        )
        session = relay.register(stream)
        assert len(session.subtitle_urls) == 1
        assert await relay.fetch_subtitle(session.token, 0) == raw_vtt
        async with aiohttp.ClientSession() as client, client.get(session.subtitle_urls[0]) as r:
            assert r.status == 200
            assert await r.read() == raw_vtt
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_retry_on_5xx_and_expiry_on_403_410() -> None:
    counts = {"flaky": 0, "exp403": 0, "exp410": 0}

    async def flaky(_req: web.Request) -> web.Response:
        counts["flaky"] += 1
        if counts["flaky"] <= 2:
            return web.Response(status=503)
        return web.Response(body=_ts_packets(4), content_type="video/mp2t")

    async def exp403(_req: web.Request) -> web.Response:
        counts["exp403"] += 1
        return web.Response(status=403)

    async def exp410(_req: web.Request) -> web.Response:
        counts["exp410"] += 1
        return web.Response(status=410)

    async def pl(req: web.Request) -> web.Response:
        target = req.query["t"]
        return web.Response(text=f"#EXTM3U\n#EXTINF:2.0,\n/{target}\n#EXT-X-ENDLIST\n")

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/pl.m3u8", pl),
            ("GET", "/flaky", flaky),
            ("GET", "/exp403", exp403),
            ("GET", "/exp410", exp410),
        ]
    )
    relay = LoopbackRelay(
        RelayConfig(
            allow_private_upstreams=True, max_retries=3, retry_base_s=0.01, retry_max_s=0.05
        )
    )
    try:
        await relay.start()
        async with aiohttp.ClientSession() as client:
            # 503 x2 -> retried and succeeds on 3rd try
            s_ok = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/pl.m3u8?t=flaky",
                )
            )
            async with client.get(s_ok.media_url) as r:
                seg = next(ln for ln in (await r.text()).splitlines() if ln.startswith("/r/u/"))
            async with client.get(f"http://127.0.0.1:{relay.port}{seg}") as r:
                assert r.status == 200
                assert len(await r.read()) == 4 * TS_PACKET_SIZE
            assert counts["flaky"] == 3
            assert not s_ok.expired

            # 403 -> NO retry, marked expired, callback fired once
            expired_events: list[tuple[str, int]] = []
            s_403 = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/pl.m3u8?t=exp403",
                ),
                on_expired=lambda tok, st_code: expired_events.append((tok, st_code)),
            )
            async with client.get(s_403.media_url) as r:
                seg = next(ln for ln in (await r.text()).splitlines() if ln.startswith("/r/u/"))
            async with client.get(f"http://127.0.0.1:{relay.port}{seg}") as r:
                assert r.status == 410
            assert counts["exp403"] == 1
            assert s_403.expired
            assert s_403.expired_status == 403
            assert s_403.last_error == WebStreamExpiredError.code
            assert expired_events == [(s_403.token, 403)]

            # 410 -> NO retry, marked expired
            s_410 = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/exp410",
                )
            )
            async with client.get(s_410.media_url) as r:
                assert r.status == 410
            assert counts["exp410"] == 1
            assert s_410.expired
            assert s_410.expired_status == 410
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_pacing_against_rate_limited_fake_host() -> None:
    """Rate-limited host returns 429 above 25 req/s; pacer adapts and keeps 429s tiny."""
    import time

    window_times: list[float] = []
    stats = {"ok": 0, "429": 0}
    ts = _ts_packets(4)

    async def limited_seg(_req: web.Request) -> web.Response:
        now = time.monotonic()
        # Allow at most 2 requests per 0.08 s (~25 req/s)
        window_times[:] = [t for t in window_times if now - t < 0.08]
        if len(window_times) >= 2:
            stats["429"] += 1
            return web.Response(status=429, headers={"Retry-After": "0.08"})
        window_times.append(now)
        stats["ok"] += 1
        return web.Response(body=ts, content_type="video/mp2t")

    async def pl(_req: web.Request) -> web.Response:
        lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2"]
        for i in range(8):
            lines.append("#EXTINF:2.0,")
            lines.append(f"/seg/{i}.ts")
        lines.append("#EXT-X-ENDLIST")
        return web.Response(text="\n".join(lines) + "\n")

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/pl.m3u8", pl), ("GET", "/seg/{id}.ts", limited_seg)]
    )
    relay = LoopbackRelay(
        RelayConfig(
            allow_private_upstreams=True,
            pace_rate_per_s=20.0,
            pace_burst=2.0,
            pace_min_rate_per_s=5.0,
            max_retries=4,
            retry_base_s=0.04,
            retry_max_s=0.2,
        )
    )
    try:
        await relay.start()
        session = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/pl.m3u8",
            )
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(session.media_url) as r:
                assert r.status == 200
                segs = [ln for ln in (await r.text()).splitlines() if ln.startswith("/r/u/")]
            assert len(segs) == 8

            # Fire all 8 segment requests concurrently to test pacer serialization
            async def fetch(path: str) -> int:
                async with client.get(f"http://127.0.0.1:{relay.port}{path}") as resp:
                    body = await resp.read()
                    assert body == ts
                    return resp.status

            statuses = await asyncio.gather(*(fetch(p) for p in segs))
        assert statuses == [200] * 8
        assert stats["ok"] == 8
        assert stats["429"] <= 2
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_size_and_timeout_limits_and_child_drm() -> None:
    async def huge_pl(_req: web.Request) -> web.Response:
        return web.Response(body=b"#EXTM3U\n" + b"a" * 4096)

    async def slow_pl(_req: web.Request) -> web.Response:
        await asyncio.sleep(1.0)
        return web.Response(text="#EXTM3U\n#EXT-X-ENDLIST\n")

    async def drm_child(_req: web.Request) -> web.Response:
        return web.Response(
            text=(
                "#EXTM3U\n"
                '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="https://lic.example/k",'
                'KEYFORMAT="urn:uuid:00000000-0000-0000-0000-000000000001"\n'
                "#EXTINF:2.0,\nseg.ts\n#EXT-X-ENDLIST\n"
            )
        )

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/huge.m3u8", huge_pl),
            ("GET", "/slow.m3u8", slow_pl),
            ("GET", "/drm.m3u8", drm_child),
        ]
    )
    relay = LoopbackRelay(
        RelayConfig(
            allow_private_upstreams=True,
            max_playlist_bytes=512,
            playlist_timeout_s=0.1,
            read_timeout_s=0.1,
            max_retries=0,
        )
    )
    try:
        await relay.start()
        async with aiohttp.ClientSession() as client:
            s_huge = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/huge.m3u8",
                )
            )
            async with client.get(s_huge.media_url) as r:
                assert r.status == 502
            assert s_huge.last_error == WebStreamRelayError.code

            s_slow = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/slow.m3u8",
                )
            )
            async with client.get(s_slow.media_url) as r:
                assert r.status == 504
            assert s_slow.last_error == WebStreamRelayError.code

            s_drm = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/drm.m3u8",
                )
            )
            async with client.get(s_drm.media_url) as r:
                assert r.status == 403
            assert s_drm.last_error == WebStreamProtectedError.code
    finally:
        await relay.stop()
        await up_runner.cleanup()


# ---- End-to-end ffprobe + ffmpeg through the relay on fixture streams -----------------------


@needs_webstream_fixtures
async def test_e2e_ffprobe_and_ffmpeg_fmp4_hls_fixture(tmp_path: Path) -> None:
    """End-to-end: ffprobe + decision + fragmented remux on webstream/main/master.m3u8."""
    required_referer = "https://player.fixture.test/"

    async def serve_file(req: web.Request) -> web.StreamResponse:
        if req.headers.get("Referer") != required_referer:
            return web.Response(status=403)
        rel = req.match_info["path"]
        target = (WEBSTREAM_MEDIA / rel).resolve()
        if not target.is_relative_to(WEBSTREAM_MEDIA.resolve()) or not target.is_file():
            return web.Response(status=404)
        return web.Response(body=target.read_bytes())

    up_runner, up_port = await _start_fake_upstream([("GET", "/{path:.+}", serve_file)])
    relay = LoopbackRelay(
        RelayConfig(allow_private_upstreams=True, pace_rate_per_s=100.0, pace_burst=100.0)
    )
    try:
        await relay.start()
        master_url = f"http://127.0.0.1:{up_port}/main/master.m3u8"
        variants, renditions = parse_hls_master(
            (WEBSTREAM_MEDIA / "main" / "master.m3u8").read_text(encoding="utf-8"),
            master_url,
        )
        stream = _make_stream(
            kind=StreamKind.HLS,
            master_url=master_url,
            headers={"Referer": required_referer},
            variants=variants,
            audio_renditions=renditions,
        )
        session = relay.register(stream, profile=devices.GEN1_2)
        assert session.picked_variant is not None
        assert (session.picked_variant.width, session.picked_variant.height) == (640, 360)
        assert session.picked_audio is not None
        assert session.picked_audio.language == "en"

        info = await probe.probe_relay(session.media_url)
        assert len(info.video) == 1
        assert info.video[0].codec == "h264"
        assert (info.video[0].width, info.video[0].height) == (640, 360)
        assert len(info.audio) == 1
        assert info.audio[0].codec == "aac"
        assert info.subtitles == ()

        play_plan = decision.plan(info, devices.GEN1_2)
        assert play_plan.mode is PlayMode.REMUX
        out = await transcode.remux(
            session.media_url,
            play_plan,
            out_dir=tmp_path,
            audio_source_codec=transcode.planned_audio_codec(info, play_plan),
            fragmented=True,
        )
        out_info = await probe.probe(out)
        assert out_info.container == "mp4"
        assert out_info.video[0].codec == "h264"
        assert (out_info.video[0].width, out_info.video[0].height) == (640, 360)
        assert out_info.audio[0].codec == "aac"

        # Seek-by-restart (-ss 2.0) through the relay
        seek_out = tmp_path / "seeked.mp4"
        base_argv = transcode.build_remux_command(
            "ffmpeg",
            session.media_url,
            seek_out,
            play_plan,
            audio_source_codec=transcode.planned_audio_codec(info, play_plan),
            fragmented=True,
        )
        seek_job = transcode.TranscodeJob(transcode.with_start(base_argv, 2.0), seek_out)
        await seek_job.start()
        await seek_job.wait()
        seek_info = await probe.probe(seek_out)
        assert seek_info.video[0].codec == "h264"
        assert seek_info.audio[0].codec == "aac"
        assert seek_out.stat().st_size < out.stat().st_size
        first_pts = await probe.first_packet_times(seek_out)
        assert 0 in first_pts and 1 in first_pts

        # Picking the separate Japanese audio rendition in the single picked master
        session_ja = relay.register(stream, profile=devices.GEN1_2, audio_languages=("ja",))
        assert session_ja.picked_audio is not None
        assert session_ja.picked_audio.language == "ja"
        info_ja = await probe.probe_relay(session_ja.media_url)
        assert len(info_ja.video) >= 1 and len(info_ja.audio) >= 1
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_dynamic_master_pick_and_log_privacy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When variants=() on StreamKind.HLS, relay fetches master, picks best variant, masks logs."""
    ts = _ts_packets(4, fill=0x44)

    async def master_h(_req: web.Request) -> web.Response:
        return web.Response(
            text=(
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180,CODECS="avc1.4d401e"\n'
                "/low.m3u8?sig=UPSTREAM_SECRET_1\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080,FRAME-RATE=30.0,CODECS="avc1.640028"\n'
                "/high.m3u8?sig=UPSTREAM_SECRET_2\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=15000000,RESOLUTION=3840x2160,FRAME-RATE=60.0,CODECS="hvc1.2.4.L153"\n'
                "/uhd.m3u8?sig=UPSTREAM_SECRET_3\n"
            )
        )

    async def high_h(_req: web.Request) -> web.Response:
        return web.Response(
            text="#EXTM3U\n#EXTINF:2.0,\n/seg.jpg?sig=UPSTREAM_SECRET_SEG\n#EXT-X-ENDLIST\n"
        )

    async def seg_h(_req: web.Request) -> web.Response:
        return web.Response(body=ts, content_type="image/jpeg")

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/master.m3u8", master_h),
            ("GET", "/high.m3u8", high_h),
            ("GET", "/seg.jpg", seg_h),
        ]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True))
    try:
        await relay.start()
        with caplog.at_level(logging.DEBUG, logger="chromecastplaylist"):
            session = relay.register(
                _make_stream(
                    kind=StreamKind.HLS,
                    master_url=f"http://127.0.0.1:{up_port}/master.m3u8?sig=UPSTREAM_SECRET_MASTER",
                    headers={"Cookie": "session=COOKIE_SECRET_VALUE"},
                ),
                profile=devices.GEN1_2,
            )
            assert session.picked_variant is None
            assert session.picked_audio is None
            async with aiohttp.ClientSession() as client:
                async with client.get(session.media_url) as r:
                    assert r.status == 200
                    picked = await r.text()
                assert session.picked_variant is not None
                assert (session.picked_variant.width, session.picked_variant.height) == (1920, 1080)
                assert session.picked_audio is None
                assert "RESOLUTION=1920x1080" in picked
                assert "3840x2160" not in picked
                assert "320x180" not in picked
                v_line = next(ln for ln in picked.splitlines() if ln.startswith("/r/u/"))
                async with client.get(f"http://127.0.0.1:{relay.port}{v_line}") as r:
                    assert r.status == 200
                    pl = await r.text()
                s_line = next(ln for ln in pl.splitlines() if ln.startswith("/r/u/"))
                assert s_line.split("?")[0].endswith(".ts")
                async with client.get(f"http://127.0.0.1:{relay.port}{s_line}") as r:
                    assert r.status == 200
                    assert await r.read() == ts

        all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        for secret in (
            session.token,
            "COOKIE_SECRET_VALUE",
            "UPSTREAM_SECRET_MASTER",
            "UPSTREAM_SECRET_2",
            "UPSTREAM_SECRET_SEG",
        ):
            assert secret not in all_logs
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_playlist_ssrf_and_redirect_to_private_ip_blocked() -> None:
    """In production mode (allow_private=False), private URIs and redirects fail 403."""

    # Playlist referencing metadata IP or file:// must be rejected by register callback
    def strict_reg(url: str, _kind: object, _suffix: str) -> str:
        validate_upstream_url(url, allow_private=False)
        return "/r/u/1.ts?token=T"

    evil_pl = "#EXTM3U\n#EXTINF:2.0,\nhttp://169.254.169.254/latest/meta-data/\n#EXT-X-ENDLIST\n"
    with pytest.raises(WebStreamRelayError):
        rewrite_media_playlist(evil_pl, "https://cdn.example/v.m3u8", strict_reg)

    file_pl = "#EXTM3U\n#EXTINF:2.0,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"
    with pytest.raises(WebStreamRelayError):
        rewrite_media_playlist(file_pl, "https://cdn.example/v.m3u8", strict_reg)

    # Live redirect to forbidden scheme (file://) is rejected inside _open_once's redirect loop
    async def redir_file(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location="file:///etc/passwd")

    up_runner, up_port = await _start_fake_upstream([("GET", "/v.m3u8", redir_file)])
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        session = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/v.m3u8",
            )
        )
        async with aiohttp.ClientSession() as client, client.get(session.media_url) as r:
            assert r.status == 403
        assert session.last_error == WebStreamRelayError.code
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_upstream_mid_stream_oversize_aborts_body() -> None:
    """When a chunked upstream exceeds max_segment_bytes mid-stream, relay aborts (no clean EOF)."""

    async def huge_chunked(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "video/iso.segment"})
        await resp.prepare(req)
        for _ in range(10):
            await resp.write(b"x" * 1024)
            await asyncio.sleep(0)
        await resp.write_eof()
        return resp

    async def pl(_req: web.Request) -> web.Response:
        return web.Response(
            text='#EXTM3U\n#EXT-X-MAP:URI="/init.mp4"\n#EXTINF:2.0,\n/big.m4s\n#EXT-X-ENDLIST\n'
        )

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/v.m3u8", pl), ("GET", "/big.m4s", huge_chunked)]
    )
    relay = LoopbackRelay(
        RelayConfig(allow_private_upstreams=True, max_segment_bytes=3000, max_retries=0)
    )
    try:
        await relay.start()
        session = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/v.m3u8",
            )
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(session.media_url) as r:
                seg = next(ln for ln in (await r.text()).splitlines() if ln.startswith("/r/u/"))
            with pytest.raises(aiohttp.ClientError):
                async with client.get(f"http://127.0.0.1:{relay.port}{seg}") as r:
                    await r.read()
    finally:
        await relay.stop()
        await up_runner.cleanup()


@needs_webstream_fixtures
async def test_e2e_ffprobe_and_ffmpeg_png_prefixed_jpg_ts_hls(tmp_path: Path) -> None:
    """End-to-end: MPEG-TS HLS segments disguised as .jpg and prefixed with a real PNG (F4, F25)."""
    hls_dir = tmp_path / "ts_hls"
    hls_dir.mkdir()
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-i",
        str(TS_FIXTURE),
        "-c",
        "copy",
        "-f",
        "hls",
        "-hls_time",
        "2",
        "-hls_playlist_type",
        "vod",
        "-hls_segment_filename",
        str(hls_dir / "seg_%03d.ts"),
        str(hls_dir / "index.m3u8"),
    )
    assert await asyncio.wait_for(proc.wait(), 30.0) == 0
    png_bytes = (WEBSTREAM_MEDIA / "poster_portrait.png").read_bytes()
    orig_pl = (hls_dir / "index.m3u8").read_text(encoding="utf-8")
    # Rename every .ts reference to .jpg and store PNG + TS bytes
    disguised_lines: list[str] = []
    disguised_blobs: dict[str, bytes] = {}
    for line in orig_pl.splitlines():
        if line.endswith(".ts"):
            jpg_name = line[:-3] + ".jpg"
            disguised_blobs[jpg_name] = png_bytes + (hls_dir / line).read_bytes()
            disguised_lines.append(jpg_name)
        else:
            disguised_lines.append(line)
    disguised_pl = "\n".join(disguised_lines) + "\n"

    async def serve_pl(_req: web.Request) -> web.Response:
        return web.Response(text=disguised_pl)

    async def serve_jpg(req: web.Request) -> web.Response:
        blob = disguised_blobs.get(req.match_info["name"])
        if blob is None:
            return web.Response(status=404)
        return web.Response(body=blob, content_type="image/jpeg")

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/stream.m3u8", serve_pl), ("GET", "/{name:[^/]+\\.jpg}", serve_jpg)]
    )
    relay = LoopbackRelay(
        RelayConfig(allow_private_upstreams=True, pace_rate_per_s=100.0, pace_burst=100.0)
    )
    try:
        await relay.start()
        session = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/stream.m3u8",
            )
        )
        info = await probe.probe_relay(session.media_url)
        assert len(info.video) == 1
        assert info.video[0].codec == "h264"
        assert len(info.audio) == 1
        assert info.audio[0].codec == "aac"

        play_plan = decision.plan(info, devices.GEN1_2)
        out = await transcode.remux(
            session.media_url,
            play_plan,
            out_dir=tmp_path,
            audio_source_codec=transcode.planned_audio_codec(info, play_plan),
            fragmented=True,
        )
        out_info = await probe.probe(out)
        assert out_info.container == "mp4"
        assert out_info.video[0].codec == "h264"
        assert out_info.audio[0].codec == "aac"

        # Seek-by-restart (-ss 4.0) on PNG-prefixed TS HLS through the relay
        ts_seek_out = tmp_path / "ts_seeked.mp4"
        ts_base_argv = transcode.build_remux_command(
            "ffmpeg",
            session.media_url,
            ts_seek_out,
            play_plan,
            audio_source_codec=transcode.planned_audio_codec(info, play_plan),
            fragmented=True,
        )
        ts_seek_job = transcode.TranscodeJob(transcode.with_start(ts_base_argv, 4.0), ts_seek_out)
        await ts_seek_job.start()
        await ts_seek_job.wait()
        assert ts_seek_out.stat().st_size < out.stat().st_size
        ts_pts = await probe.first_packet_times(ts_seek_out)
        assert 0 in ts_pts and 1 in ts_pts
    finally:
        await relay.stop()
        await up_runner.cleanup()


@needs_webstream_fixtures
async def test_e2e_ffprobe_and_ffmpeg_plain_mp4_with_range(tmp_path: Path) -> None:
    """End-to-end: StreamKind.FILE (webstream/plain.mp4) with Range support."""
    mp4_bytes = (WEBSTREAM_MEDIA / "plain.mp4").read_bytes()
    saw_range = False

    async def serve_mp4(req: web.Request) -> web.Response:
        nonlocal saw_range
        size = len(mp4_bytes)
        rng = req.headers.get("Range")
        if rng and rng.startswith("bytes="):
            saw_range = True
            start_s, _, end_s = rng[6:].partition("-")
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
            chunk = mp4_bytes[start : end + 1]
            return web.Response(
                status=206,
                body=b"" if req.method == "HEAD" else chunk,
                headers={
                    "Content-Type": "video/mp4",
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{size}",
                    "Content-Length": str(len(chunk)),
                },
            )
        return web.Response(
            status=200,
            body=b"" if req.method == "HEAD" else mp4_bytes,
            headers={
                "Content-Type": "video/mp4",
                "Accept-Ranges": "bytes",
                "Content-Length": str(size),
            },
        )

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/video.mp4", serve_mp4), ("HEAD", "/video.mp4", serve_mp4)]
    )
    relay = LoopbackRelay(
        RelayConfig(allow_private_upstreams=True, pace_rate_per_s=100.0, pace_burst=100.0)
    )
    try:
        await relay.start()
        session = relay.register(
            _make_stream(
                kind=StreamKind.FILE,
                master_url=f"http://127.0.0.1:{up_port}/video.mp4",
            )
        )
        assert session.media_url.split("?")[0].endswith("/r/media.mp4")
        info = await probe.probe_relay(session.media_url)
        assert info.video[0].codec == "h264"
        assert (info.video[0].width, info.video[0].height) == (320, 180)
        assert info.audio[0].codec == "aac"

        play_plan = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
        out = await transcode.remux(
            session.media_url,
            play_plan,
            out_dir=tmp_path,
            audio_source_codec="aac",
            fragmented=True,
        )
        out_info = await probe.probe(out)
        assert out_info.video[0].codec == "h264"
        assert out_info.audio[0].codec == "aac"
        assert saw_range
    finally:
        await relay.stop()
        await up_runner.cleanup()


# ---- Independent verification / break-it coverage -------------------------------------------


async def test_relay_methods_traversal_suffix_spoofing_cross_session_and_lifecycle() -> None:
    async def pl_a(_req: web.Request) -> web.Response:
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\n/a.jpg\n#EXT-X-ENDLIST\n")

    async def pl_b(_req: web.Request) -> web.Response:
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\n/b.jpg\n#EXT-X-ENDLIST\n")

    async def seg_a(_req: web.Request) -> web.Response:
        return web.Response(body=_ts_packets(4, fill=0x11))

    async def seg_b(_req: web.Request) -> web.Response:
        return web.Response(body=_ts_packets(4, fill=0x22))

    async def sub_h(_req: web.Request) -> web.Response:
        return web.Response(body=b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nok\n")

    async def file_h(_req: web.Request) -> web.Response:
        return web.Response(body=b"MP4DATA", content_type="video/mp4")

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/a.m3u8", pl_a),
            ("GET", "/b.m3u8", pl_b),
            ("GET", "/a.jpg", seg_a),
            ("GET", "/b.jpg", seg_b),
            ("GET", "/s.vtt", sub_h),
            ("GET", "/f.mp4", file_h),
            ("HEAD", "/f.mp4", file_h),
        ]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    stream_a = _make_stream(
        kind=StreamKind.HLS_MEDIA,
        master_url=f"http://127.0.0.1:{up_port}/a.m3u8",
        subtitles=(CapturedSubtitle(url=f"http://127.0.0.1:{up_port}/s.vtt", label="En"),),
    )
    # Register before start fails
    with pytest.raises(WebStreamRelayError):
        relay.register(stream_a)

    try:
        p1 = await relay.start()
        assert await relay.start() == p1  # idempotent start
        sa = relay.register(stream_a)
        sb = relay.register(
            _make_stream(kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}/b.m3u8")
        )
        sf = relay.register(
            _make_stream(kind=StreamKind.FILE, master_url=f"http://127.0.0.1:{up_port}/f.mp4")
        )

        async with aiohttp.ClientSession() as client:
            # Mutating methods refused (405)
            for method in ("POST", "PUT", "DELETE"):
                async with client.request(method, sa.media_url) as r:
                    assert r.status == 405
            # Bad Host variants and empty token -> 403
            for bad_host in ("127.0.0.1", f"127.0.0.1:{p1 + 1}", f"[::1]:{p1}"):
                async with client.get(sa.media_url, headers={"Host": bad_host}) as r:
                    assert r.status == 403
            async with client.get(f"http://127.0.0.1:{p1}/r/master.m3u8?token=") as r:
                assert r.status == 403

            # Populate session A's segment entry (entry 3 after root=1, sub=2)
            async with client.get(sa.media_url) as r:
                assert r.status == 200
                text_a = await r.text()
                seg_a_line = next(ln for ln in text_a.splitlines() if ln.startswith("/r/u/"))
            seg_a_id = seg_a_line.split("/r/u/", 1)[1].split(".", 1)[0]

            # Suffix spoofing & path traversal & wrong route for kind -> 404
            for bad_path in (
                f"/r/u/{seg_a_id}.jpg?token={sa.token}",
                f"/r/u/{seg_a_id}?token={sa.token}",
                f"/r/u/..%2fmaster.m3u8?token={sa.token}",
                f"/r/u/../../etc/passwd?token={sa.token}",
                f"/r/media.mp4?token={sa.token}",
                f"/r/master.m3u8?token={sf.token}",
                f"/r/media.mkv?token={sf.token}",
            ):
                async with client.get(f"http://127.0.0.1:{p1}{bad_path}") as r:
                    assert r.status == 404, bad_path

            # Cross-session isolation: session B cannot read session A's segment entry
            async with client.get(f"http://127.0.0.1:{p1}/r/u/{seg_a_id}.ts?token={sb.token}") as r:
                assert r.status == 404

            # HEAD works on master, file, subtitle
            async with client.head(sa.media_url) as r:
                assert r.status == 200
                assert int(r.headers["Content-Length"]) > 0
            async with client.head(sf.media_url) as r:
                assert r.status == 200
                assert r.headers.get("Accept-Ranges") == "bytes"
            async with client.head(sa.subtitle_urls[0]) as r:
                assert r.status == 200
                assert "text/vtt" in r.headers["Content-Type"]

            # Revoking A does not affect B
            relay.revoke(sa.token)
            async with client.get(sa.media_url) as r:
                assert r.status == 403
            async with client.get(sb.media_url) as r:
                assert r.status == 200
    finally:
        await relay.stop()
        await relay.stop()  # idempotent stop
        await up_runner.cleanup()

    with pytest.raises(WebStreamRelayError):
        relay.register(stream_a)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://0/a.m3u8",
        "http://0x7f.1/a.m3u8",
        "http://017700000001/a.m3u8",
        "http://localhost./a.m3u8",
        "http://foo.home.arpa./a.m3u8",
        "http://[::ffff:7f00:1]/a.m3u8",
        "http://[64:ff9b::127.0.0.1]/a.m3u8",
        "http://[2001:0000:7f00:0001:0000:0000:80ff:fffe]/a.m3u8",
        "http://[::1%25lo]/a.m3u8",
    ],
)
def test_validate_upstream_url_blocks_extra_obfuscated_and_ipv6_forms(bad_url: str) -> None:
    with pytest.raises(WebStreamRelayError):
        validate_upstream_url(bad_url, allow_private=False)


async def test_relay_ssrf_dns_variants_redirect_limits_and_dummy_cookie_jar() -> None:
    # 1. DNS rebinding to RFC1918, metadata IP, IPv6 loopback, and empty result all refused (403)
    for resolved_addrs in (["10.1.2.3"], ["169.254.169.254"], ["::1"], []):

        class StaticResolver(aiohttp_abc.AbstractResolver):
            def __init__(self, addrs: list[str]) -> None:
                self._addrs = addrs

            async def resolve(
                self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
            ) -> list[aiohttp_abc.ResolveResult]:
                return [
                    {
                        "hostname": host,
                        "host": addr,
                        "port": port,
                        "family": socket.AF_INET6 if ":" in addr else socket.AF_INET,
                        "proto": 0,
                        "flags": 0,
                    }
                    for addr in self._addrs
                ]

            async def close(self) -> None:
                return None

        relay = LoopbackRelay(RelayConfig(max_retries=0), resolver=StaticResolver(resolved_addrs))
        try:
            await relay.start()
            # Private subtitle URL and private relay-host rewrite refused at registration
            with pytest.raises(WebStreamRelayError):
                relay.register(
                    _make_stream(
                        kind=StreamKind.HLS_MEDIA,
                        master_url="https://cdn.example/v.m3u8",
                        subtitles=(CapturedSubtitle(url="http://127.0.0.1/sub.vtt", label="Bad"),),
                    )
                )
            with pytest.raises(WebStreamRelayError):
                relay.register(
                    _make_stream(
                        kind=StreamKind.HLS_MEDIA, master_url="https://cdn.example/v.m3u8"
                    ),
                    host_rewrites=(
                        RelayHostRewrite(source_host="cdn.example", relay_host="10.1.2.3"),
                    ),
                )
            session = relay.register(
                _make_stream(kind=StreamKind.HLS_MEDIA, master_url="http://rebind.example/v.m3u8")
            )
            async with aiohttp.ClientSession() as client, client.get(session.media_url) as r:
                assert r.status == 403
        finally:
            await relay.stop()

    # 2. Redirect loop, missing Location, credentials redirect, and DummyCookieJar isolation
    seen_cookies: list[str | None] = []

    async def redir_loop(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location="/loop")

    async def redir_no_loc(_req: web.Request) -> web.Response:
        return web.Response(status=302)

    async def redir_creds(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location="http://user:pass@127.0.0.1/x")

    async def set_cookie_h(req: web.Request) -> web.Response:
        seen_cookies.append(req.headers.get("Cookie"))
        return web.Response(
            text="#EXTM3U\n#EXT-X-ENDLIST\n",
            headers={"Set-Cookie": "leaked=YES; Path=/"},
        )

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/loop", redir_loop),
            ("GET", "/noloc", redir_no_loc),
            ("GET", "/creds", redir_creds),
            ("GET", "/cookie.m3u8", set_cookie_h),
        ]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0, max_redirects=2))
    try:
        await relay.start()
        async with aiohttp.ClientSession() as client:
            for path, expected_status in (("/loop", 502), ("/noloc", 502), ("/creds", 403)):
                s = relay.register(
                    _make_stream(
                        kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}{path}"
                    )
                )
                async with client.get(s.media_url) as r:
                    assert r.status == expected_status, path

            # DummyCookieJar: upstream Set-Cookie never echoed on second session/request
            s1 = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/cookie.m3u8",
                )
            )
            s2 = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/cookie.m3u8",
                )
            )
            async with client.get(s1.media_url) as r:
                assert r.status == 200
            async with client.get(s2.media_url) as r:
                assert r.status == 200
        assert seen_cookies == [None, None]
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_header_isolation_range_rules_and_no_default_ua() -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    async def pl_h(req: web.Request) -> web.Response:
        seen.append((req.path, dict(req.headers)))
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\n/seg.ts\n#EXT-X-ENDLIST\n")

    async def seg_h(req: web.Request) -> web.Response:
        seen.append((req.path, dict(req.headers)))
        return web.Response(body=_ts_packets(4))

    async def file_h(req: web.Request) -> web.Response:
        seen.append((req.path, dict(req.headers)))
        return web.Response(body=b"0123456789", content_type="video/mp4")

    # validate_headers limits
    with pytest.raises(WebStreamMessageInvalidError):
        validate_headers({"Referer": "x" * 9000})

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/pl.m3u8", pl_h), ("GET", "/seg.ts", seg_h), ("GET", "/f.mp4", file_h)]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        s_hls = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}/pl.m3u8"
            )
        )
        s_file = relay.register(
            _make_stream(kind=StreamKind.FILE, master_url=f"http://127.0.0.1:{up_port}/f.mp4")
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(
                s_hls.media_url,
                headers={"Range": "bytes=0-10", "X-Forwarded-For": "1.2.3.4"},
            ) as r:
                assert r.status == 200
                seg = next(ln for ln in (await r.text()).splitlines() if ln.startswith("/r/u/"))
            async with client.get(
                f"http://127.0.0.1:{relay.port}{seg}",
                headers={"Range": "bytes=0-10", "Cookie": "client=evil"},
            ) as r:
                assert r.status == 200
            # Multi-range / invalid / empty Range not forwarded on FILE
            for bad_rng in ("bytes=0-1, 2-3", "items=0-5", "bytes=abc", "bytes=-"):
                async with client.get(s_file.media_url, headers={"Range": bad_rng}) as r:
                    assert r.status == 200
            # Valid single Range forms (closed, open-ended, suffix) ARE forwarded on FILE
            for good_rng in ("bytes=0-4", "bytes=2-", "bytes=-4"):
                async with client.get(s_file.media_url, headers={"Range": good_rng}) as r:
                    assert r.status == 200

        # Playlist, segment, and bad-range file requests never got Range/Cookie/XFF/default UA
        for path, hdrs in seen[:-3]:
            assert "Range" not in hdrs, (path, hdrs)
            assert "X-Forwarded-For" not in hdrs
            assert "Cookie" not in hdrs
            assert "User-Agent" not in hdrs
        assert [hdrs.get("Range") for _, hdrs in seen[-3:]] == [
            "bytes=0-4",
            "bytes=2-",
            "bytes=-4",
        ]
    finally:
        await relay.stop()
        await up_runner.cleanup()


@given(
    prefix=st.binary(min_size=0, max_size=4096),
    packets=st.lists(
        st.binary(min_size=TS_PACKET_SIZE - 1, max_size=TS_PACKET_SIZE - 1),
        min_size=3,
        max_size=8,
    ),
    split_sizes=st.lists(st.integers(min_value=1, max_value=512), min_size=1, max_size=16),
)
@settings(max_examples=80, deadline=None)
def test_streaming_ts_prefix_buffer_matches_oneshot_hypothesis(
    prefix: bytes, packets: list[bytes], split_sizes: list[int]
) -> None:
    """Streaming chunked sync detection matches one-shot strip_ts_prefix for every split."""
    ts = b"".join(bytes([TS_SYNC_BYTE]) + p for p in packets)
    blob = prefix + ts
    chunks: list[bytes] = []
    pos = 0
    idx = 0
    while pos < len(blob):
        step = split_sizes[idx % len(split_sizes)]
        chunks.append(blob[pos : pos + step])
        pos += step
        idx += 1

    # Mirror _stream_upstream's streaming prefix buffer logic across arbitrary chunk splits
    prefix_buf = bytearray()
    out = bytearray()
    found = False
    for chunk in chunks:
        if found:
            out.extend(chunk)
            continue
        prefix_buf.extend(chunk)
        offset = find_ts_sync(prefix_buf, min_run=4)
        if offset is not None:
            out.extend(prefix_buf[offset:])
            found = True
    if not found:
        out.extend(strip_ts_prefix(bytes(prefix_buf)))

    assert bytes(out) == strip_ts_prefix(blob)


@pytest.mark.parametrize(
    ("prefix_len", "packet_count", "chunk_size"),
    [
        (333, 6, 17),
        (1000, 6, 187),
        (1000, 6, 189),
        (65400, 6, 65536),  # 4-packet sync run spans across the 64 KiB chunk boundary
        (70000, 6, 32768),  # > 64 KiB prefix (< 256 KiB buffer)
        (250, 3, 73),  # short 3-packet TS split across chunks
    ],
)
async def test_relay_streaming_ts_prefix_stripping_across_chunk_boundaries(
    prefix_len: int, packet_count: int, chunk_size: int
) -> None:
    prefix = b"\x89PNG\r\n\x1a\n" + (b"\x11\x22\x33\x44" * (prefix_len // 4 + 1))
    prefix = prefix[:prefix_len]
    ts = _ts_packets(packet_count, fill=0x5A)
    blob = prefix + ts

    async def chunked_seg(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "image/png"})
        await resp.prepare(req)
        for i in range(0, len(blob), chunk_size):
            await resp.write(blob[i : i + chunk_size])
            await asyncio.sleep(0)
        await resp.write_eof()
        return resp

    async def pl(_req: web.Request) -> web.Response:
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\n/seg/42\n#EXT-X-ENDLIST\n")

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/pl.m3u8", pl), ("GET", "/seg/42", chunked_seg)]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        s = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}/pl.m3u8"
            )
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(s.media_url) as r:
                seg = next(ln for ln in (await r.text()).splitlines() if ln.startswith("/r/u/"))
            assert seg.split("?")[0].endswith(".ts")
            async with client.get(f"http://127.0.0.1:{relay.port}{seg}") as r:
                assert r.status == 200
                assert await r.read() == ts
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_subtitles_non_utf8_expiry_oversize_and_clear_aes_key() -> None:
    raw_cp1252 = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nCaf\xe9 \xff\xfe\x80\x81\r\n"
    key_bytes = b"\x00\x01\x02\x03" * 4

    async def sub_raw(_req: web.Request) -> web.Response:
        return web.Response(body=raw_cp1252, content_type="application/octet-stream")

    async def sub_403(_req: web.Request) -> web.Response:
        return web.Response(status=403)

    async def sub_big(_req: web.Request) -> web.Response:
        return web.Response(body=b"A" * 2048)

    async def pl_aes(_req: web.Request) -> web.Response:
        return web.Response(
            text=(
                "#EXTM3U\n"
                '#EXT-X-KEY:METHOD=AES-128,URI="/k.bin"\n'
                "#EXTINF:2.0,\n/a.aac\n#EXT-X-ENDLIST\n"
            )
        )

    async def key_h(_req: web.Request) -> web.Response:
        return web.Response(body=key_bytes)

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/sub.srt", sub_raw),
            ("GET", "/sub403.ass", sub_403),
            ("GET", "/subbig.vtt", sub_big),
            ("GET", "/aes.m3u8", pl_aes),
            ("GET", "/k.bin", key_h),
        ]
    )
    relay = LoopbackRelay(
        RelayConfig(allow_private_upstreams=True, max_subtitle_bytes=512, max_retries=0)
    )
    try:
        await relay.start()
        expired_calls: list[tuple[str, int]] = []
        s = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/aes.m3u8",
                subtitles=(
                    CapturedSubtitle(
                        url=f"http://127.0.0.1:{up_port}/sub.srt", label="CP1252", format="srt"
                    ),
                    CapturedSubtitle(
                        url=f"http://127.0.0.1:{up_port}/sub403.ass", label="Exp", format="ass"
                    ),
                    CapturedSubtitle(
                        url=f"http://127.0.0.1:{up_port}/subbig.vtt", label="Big", format="vtt"
                    ),
                ),
            ),
            on_expired=lambda tok, st: expired_calls.append((tok, st)),
        )
        # Non-UTF-8 / invalid UTF-8 bytes pass through verbatim
        assert await relay.fetch_subtitle(s.token, 0) == raw_cp1252
        async with aiohttp.ClientSession() as client:
            async with client.get(s.subtitle_urls[0]) as r:
                assert r.status == 200
                assert await r.read() == raw_cp1252
            # Clear AES-128 key served as .key and raw .aac keeps suffix
            async with client.get(s.media_url) as r:
                pl = await r.text()
            assert ".key?token=" in pl
            assert ".aac?token=" in pl
            key_path = pl.split('URI="', 1)[1].split('"', 1)[0]
            async with client.get(f"http://127.0.0.1:{relay.port}{key_path}") as r:
                assert r.status == 200
                assert await r.read() == key_bytes

        # Subtitle 403 -> WebStreamExpiredError, on_expired fires once even on repeat
        with pytest.raises(WebStreamExpiredError):
            await relay.fetch_subtitle(s.token, 1)
        with pytest.raises(WebStreamExpiredError):
            await relay.fetch_subtitle(s.token, 1)
        assert expired_calls == [(s.token, 403)]

        # Subtitle oversize -> WebStreamRelayError
        with pytest.raises(WebStreamRelayError):
            await relay.fetch_subtitle(s.token, 2)

        # Out-of-range index & revoked token -> WebStreamRelayError
        with pytest.raises(WebStreamRelayError):
            await relay.fetch_subtitle(s.token, 99)
        relay.revoke(s.token)
        with pytest.raises(WebStreamRelayError):
            await relay.fetch_subtitle(s.token, 0)
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_retry_cap_non_retryable_4xx_and_entry_cap() -> None:
    hits = {"503": 0, "404": 0}

    async def always_503(_req: web.Request) -> web.Response:
        hits["503"] += 1
        return web.Response(status=503)

    async def always_404(_req: web.Request) -> web.Response:
        hits["404"] += 1
        return web.Response(status=404)

    async def many_segs(_req: web.Request) -> web.Response:
        lines = ["#EXTM3U", *[f"#EXTINF:2.0,\n/s{i}.ts" for i in range(10)], "#EXT-X-ENDLIST"]
        return web.Response(text="\n".join(lines) + "\n")

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/503.m3u8", always_503),
            ("GET", "/404.m3u8", always_404),
            ("GET", "/many.m3u8", many_segs),
        ]
    )
    relay = LoopbackRelay(
        RelayConfig(
            allow_private_upstreams=True,
            max_retries=2,
            retry_base_s=0.005,
            retry_max_s=0.01,
            max_entries=5,
        )
    )
    try:
        await relay.start()
        async with aiohttp.ClientSession() as client:
            s503 = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}/503.m3u8"
                )
            )
            async with client.get(s503.media_url) as r:
                assert r.status == 502
            assert hits["503"] == 3  # 1 initial + 2 retries
            assert not s503.expired

            s404 = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}/404.m3u8"
                )
            )
            async with client.get(s404.media_url) as r:
                assert r.status == 502
            assert hits["404"] == 1  # no retry on 404
            assert not s404.expired

            smany = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}/many.m3u8"
                )
            )
            async with client.get(smany.media_url) as r:
                assert r.status == 502
            assert smany.last_error == WebStreamRelayError.code
    finally:
        await relay.stop()
        await up_runner.cleanup()


@needs_webstream_fixtures
async def test_e2e_ffmpeg_audio_and_video_transcode_through_relay(tmp_path: Path) -> None:
    """End-to-end: audio_transcode and video_transcode read the picked master via the relay."""

    async def serve_file(req: web.Request) -> web.StreamResponse:
        target = (WEBSTREAM_MEDIA / req.match_info["path"]).resolve()
        if not target.is_relative_to(WEBSTREAM_MEDIA.resolve()) or not target.is_file():
            return web.Response(status=404)
        return web.Response(body=target.read_bytes())

    up_runner, up_port = await _start_fake_upstream([("GET", "/{path:.+}", serve_file)])
    relay = LoopbackRelay(
        RelayConfig(allow_private_upstreams=True, pace_rate_per_s=100.0, pace_burst=100.0)
    )
    try:
        await relay.start()
        master_url = f"http://127.0.0.1:{up_port}/main/master.m3u8"
        variants, renditions = parse_hls_master(
            (WEBSTREAM_MEDIA / "main" / "master.m3u8").read_text(encoding="utf-8"),
            master_url,
        )
        session = relay.register(
            _make_stream(
                kind=StreamKind.HLS,
                master_url=master_url,
                variants=variants,
                audio_renditions=renditions,
            ),
            profile=devices.GEN1_2,
        )
        audio_plan = PlayPlan(
            mode=PlayMode.AUDIO_TRANSCODE,
            container="mp4",
            video_index=0,
            audio_index=1,
            audio_codec="aac",
            audio_channels=2,
        )
        out_a = await transcode.audio_transcode(
            session.media_url, audio_plan, out_dir=tmp_path, fragmented=True
        )
        info_a = await probe.probe(out_a)
        assert info_a.video[0].codec == "h264"
        assert info_a.audio[0].codec == "aac"

        video_plan = PlayPlan(
            mode=PlayMode.VIDEO_TRANSCODE,
            container="mp4",
            video_index=0,
            audio_index=1,
            video_codec="h264",
            audio_codec="copy",
        )
        out_v = await transcode.video_transcode(
            session.media_url,
            video_plan,
            out_dir=tmp_path,
            audio_source_codec="aac",
            fragmented=True,
        )
        info_v = await probe.probe(out_v)
        assert info_v.video[0].codec == "h264"
        assert info_v.audio[0].codec == "aac"
    finally:
        await relay.stop()
        await up_runner.cleanup()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
async def test_relay_token_redacted_in_debug_stderr_on_ffprobe_and_ffmpeg_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """D1 regression: ffprobe and ffmpeg DEBUG stderr logs mask the relay ?token= query param."""

    async def h_403(_req: web.Request) -> web.Response:
        return web.Response(status=403)

    async def h_404(_req: web.Request) -> web.Response:
        return web.Response(status=404)

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/expired.m3u8", h_403), ("GET", "/missing.m3u8", h_404)]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        s_probe = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/expired.m3u8",
            )
        )
        with (
            caplog.at_level(logging.DEBUG, logger="chromecastplaylist"),
            pytest.raises(ProbeError),
        ):
            await probe.probe_relay(s_probe.media_url)
        probe_msgs = [rec.getMessage() for rec in caplog.records]
        assert not any(s_probe.token in msg for msg in probe_msgs)
        assert any(
            msg.startswith("ffprobe error output:") and "token=***" in msg for msg in probe_msgs
        )

        caplog.clear()
        s_ffmpeg = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/missing.m3u8",
            )
        )
        plan = PlayPlan(
            mode=PlayMode.REMUX,
            container="mp4",
            video_index=0,
            audio_index=1,
            video_codec="copy",
            audio_codec="copy",
        )
        with (
            caplog.at_level(logging.DEBUG, logger="chromecastplaylist"),
            pytest.raises(TranscodeError),
        ):
            await transcode.remux(
                s_ffmpeg.media_url, plan, out_dir=tmp_path, audio_source_codec="aac"
            )
        ffmpeg_msgs = [rec.getMessage() for rec in caplog.records]
        assert not any(s_ffmpeg.token in msg for msg in ffmpeg_msgs)
        assert any(
            msg.startswith("ffmpeg error output:") and "token=***" in msg for msg in ffmpeg_msgs
        )
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_redirected_playlists_resolve_relative_uris_and_pace_final_host() -> None:
    """D2 + D4 regression: redirected media/master playlists resolve against final URL and pace
    the final host, and dynamic master pick updates session.picked_variant/picked_audio."""
    ts = _ts_packets(4, fill=0x33)
    aac = b"\xff\xf1\x50\x80\x02\x1f\xfc" + b"\x00" * 64
    rate_limit_hits: dict[str, int] = {"pl": 0, "seg": 0}

    class _LocalAliasResolver(aiohttp_abc.AbstractResolver):
        async def resolve(
            self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
        ) -> list[aiohttp_abc.ResolveResult]:
            return [
                {
                    "hostname": host,
                    "host": "127.0.0.1",
                    "port": port,
                    "family": socket.AF_INET,
                    "proto": 0,
                    "flags": socket.AI_NUMERICHOST,
                }
            ]

        async def close(self) -> None:
            return None

    async def start_media(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location="/nested/dir/play.m3u8")

    async def nested_play(_req: web.Request) -> web.Response:
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n#EXT-X-ENDLIST\n")

    async def nested_seg(_req: web.Request) -> web.Response:
        return web.Response(body=ts)

    async def start_master(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location="/nested/master/index.m3u8")

    async def nested_master(_req: web.Request) -> web.Response:
        return web.Response(
            text=(
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",'
                'DEFAULT=YES,AUTOSELECT=YES,URI="audio/en.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,CODECS="avc1.64001f",'
                'AUDIO="aud"\n'
                "variants/720.m3u8\n"
            )
        )

    async def nested_variant(_req: web.Request) -> web.Response:
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\n../segs/v0.ts\n#EXT-X-ENDLIST\n")

    async def nested_audio(_req: web.Request) -> web.Response:
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\n../segs/a0.aac\n#EXT-X-ENDLIST\n")

    async def nested_aac(_req: web.Request) -> web.Response:
        return web.Response(body=aac)

    up_port_box: list[int] = []

    async def cross_pl_front(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location=f"http://cdn-pl.example.test:{up_port_box[0]}/real-pl.m3u8")

    async def cross_pl_cdn(_req: web.Request) -> web.Response:
        rate_limit_hits["pl"] += 1
        if rate_limit_hits["pl"] == 1:
            return web.Response(status=429, headers={"Retry-After": "0"})
        return web.Response(
            text=f"#EXTM3U\n#EXTINF:2.0,\nhttp://front-seg.example.test:{up_port_box[0]}/r-seg.ts\n#EXT-X-ENDLIST\n"
        )

    async def cross_seg_front(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location=f"http://cdn-seg.example.test:{up_port_box[0]}/real-seg.ts")

    async def cross_seg_cdn(_req: web.Request) -> web.Response:
        rate_limit_hits["seg"] += 1
        if rate_limit_hits["seg"] == 1:
            return web.Response(status=429, headers={"Retry-After": "0"})
        return web.Response(body=ts)

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/start.m3u8", start_media),
            ("GET", "/nested/dir/play.m3u8", nested_play),
            ("GET", "/nested/dir/seg0.ts", nested_seg),
            ("GET", "/start-master.m3u8", start_master),
            ("GET", "/nested/master/index.m3u8", nested_master),
            ("GET", "/nested/master/variants/720.m3u8", nested_variant),
            ("GET", "/nested/master/audio/en.m3u8", nested_audio),
            ("GET", "/nested/master/segs/v0.ts", nested_seg),
            ("GET", "/nested/master/segs/a0.aac", nested_aac),
            ("GET", "/r-pl.m3u8", cross_pl_front),
            ("GET", "/real-pl.m3u8", cross_pl_cdn),
            ("GET", "/r-seg.ts", cross_seg_front),
            ("GET", "/real-seg.ts", cross_seg_cdn),
        ]
    )
    up_port_box.append(up_port)

    async def _no_sleep(_s: float) -> None:
        return None

    relay = LoopbackRelay(
        RelayConfig(
            allow_private_upstreams=True,
            max_retries=2,
            pace_rate_per_s=10.0,
            pace_burst=10.0,
        ),
        resolver=_LocalAliasResolver(),
        sleeper=_no_sleep,
    )
    try:
        await relay.start()
        async with aiohttp.ClientSession() as client:
            # 1. Redirected media playlist with relative segment URI
            s_media = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://127.0.0.1:{up_port}/start.m3u8",
                )
            )
            async with client.get(s_media.media_url) as r:
                assert r.status == 200
                pl = await r.text()
            seg_path = next(ln for ln in pl.splitlines() if ln.startswith("/r/u/"))
            async with client.get(f"http://127.0.0.1:{relay.port}{seg_path}") as r:
                assert r.status == 200
                assert await r.read() == ts

            # 2. Redirected master playlist with relative variant + audio URIs (and dynamic pick)
            s_master = relay.register(
                _make_stream(
                    kind=StreamKind.HLS,
                    master_url=f"http://127.0.0.1:{up_port}/start-master.m3u8",
                ),
                profile=devices.GEN1_2,
            )
            assert s_master.picked_variant is None
            assert s_master.picked_audio is None
            async with client.get(s_master.media_url) as r:
                assert r.status == 200
                master_body = await r.text()
            assert s_master.picked_variant is not None
            assert s_master.picked_variant.url.endswith("/nested/master/variants/720.m3u8")
            assert s_master.picked_audio is not None
            assert s_master.picked_audio.language == "en"
            assert s_master.picked_audio.url is not None
            assert s_master.picked_audio.url.endswith("/nested/master/audio/en.m3u8")

            v_path = next(ln for ln in master_body.splitlines() if ln.startswith("/r/u/"))
            a_line = next(ln for ln in master_body.splitlines() if ln.startswith("#EXT-X-MEDIA:"))
            a_path = a_line.split('URI="', 1)[1].split('"', 1)[0]
            async with client.get(f"http://127.0.0.1:{relay.port}{v_path}") as r:
                assert r.status == 200
                v_pl = await r.text()
            v_seg = next(ln for ln in v_pl.splitlines() if ln.startswith("/r/u/"))
            async with client.get(f"http://127.0.0.1:{relay.port}{v_seg}") as r:
                assert r.status == 200
                assert await r.read() == ts
            async with client.get(f"http://127.0.0.1:{relay.port}{a_path}") as r:
                assert r.status == 200
                a_pl = await r.text()
            a_seg = next(ln for ln in a_pl.splitlines() if ln.startswith("/r/u/"))
            async with client.get(f"http://127.0.0.1:{relay.port}{a_seg}") as r:
                assert r.status == 200
                assert await r.read() == aac

            # 3. Cross-host redirect pacer feedback targets the final host (playlist + segment)
            s_pace = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://front-pl.example.test:{up_port}/r-pl.m3u8",
                )
            )
            async with client.get(s_pace.media_url) as r:
                assert r.status == 200
                pl_body = await r.text()
            seg_p = next(ln for ln in pl_body.splitlines() if ln.startswith("/r/u/"))
            async with client.get(f"http://127.0.0.1:{relay.port}{seg_p}") as r:
                assert r.status == 200
                assert await r.read() == ts

            # Front hosts never got 429 slowdown; final CDN hosts did (halved then recovered)
            assert relay.pacer.current_rate("front-pl.example.test") == pytest.approx(10.0)
            assert relay.pacer.current_rate("cdn-pl.example.test") < 10.0
            assert relay.pacer.current_rate("front-seg.example.test") == pytest.approx(10.0)
            assert relay.pacer.current_rate("cdn-seg.example.test") < 10.0
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_file_gzip_upstream_not_truncated_and_sends_identity() -> None:
    """D3 regression: FILE relay requests Accept-Encoding: identity and never truncates gzip."""
    raw = b"0123456789" * 100
    compressed = gzip.compress(raw)
    assert len(compressed) < len(raw)
    seen_accept_encoding: list[str | None] = []

    async def gz_handler(req: web.Request) -> web.Response:
        seen_accept_encoding.append(req.headers.get("Accept-Encoding"))
        headers = {"Content-Encoding": "gzip", "Content-Type": "video/mp4"}
        if req.method == "HEAD":
            headers["Content-Length"] = str(len(compressed))
            return web.Response(status=200, headers=headers)
        return web.Response(body=compressed, headers=headers)

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/gz.mp4", gz_handler), ("HEAD", "/gz.mp4", gz_handler)]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        session = relay.register(
            _make_stream(
                kind=StreamKind.FILE,
                master_url=f"http://127.0.0.1:{up_port}/gz.mp4",
            )
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(session.media_url) as r:
                assert r.status == 200
                body = await r.read()
                assert body == raw
            async with client.head(session.media_url) as r:
                assert r.status == 200
                assert r.headers.get("Content-Length") != str(len(compressed))
        assert seen_accept_encoding == ["identity", "identity"]
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_dynamic_master_ssrf_returns_403() -> None:
    """D5 regression: private/forbidden variant or audio URI in a dynamic master returns 403."""

    async def bad_variant_master(_req: web.Request) -> web.Response:
        return web.Response(
            text=(
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360\n"
                "file:///etc/passwd\n"
            )
        )

    async def bad_audio_master(req: web.Request) -> web.Response:
        port = req.url.port
        return web.Response(
            text=(
                "#EXTM3U\n"
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="En",LANGUAGE="en",'
                'DEFAULT=YES,URI="file:///etc/hosts"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360,AUDIO="aud"\n'
                f"http://127.0.0.1:{port}/ok.m3u8\n"
            )
        )

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/bad-variant.m3u8", bad_variant_master),
            ("GET", "/bad-audio.m3u8", bad_audio_master),
        ]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        async with aiohttp.ClientSession() as client:
            for path in ("/bad-variant.m3u8", "/bad-audio.m3u8"):
                session = relay.register(
                    _make_stream(
                        kind=StreamKind.HLS,
                        master_url=f"http://127.0.0.1:{up_port}{path}",
                    )
                )
                async with client.get(session.media_url) as r:
                    assert r.status == 403
                assert session.picked_variant is None
                assert session.picked_audio is None
                assert session.last_error == WebStreamRelayError.code
    finally:
        await relay.stop()
        await up_runner.cleanup()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
async def test_relay_token_redacted_on_audio_and_video_transcode_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """D1 break-it: audio_transcode, video_transcode and 502 probe_relay redact relay ?token=."""

    async def h_403(_req: web.Request) -> web.Response:
        return web.Response(status=403)

    async def h_404(_req: web.Request) -> web.Response:
        return web.Response(status=404)

    up_runner, up_port = await _start_fake_upstream(
        [("GET", "/expired.m3u8", h_403), ("GET", "/missing.m3u8", h_404)]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()

        # probe_relay against 502 (upstream 404)
        s_probe = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/missing.m3u8",
            )
        )
        with (
            caplog.at_level(logging.DEBUG, logger="chromecastplaylist"),
            pytest.raises(ProbeError),
        ):
            await probe.probe_relay(s_probe.media_url)
        probe_msgs = [rec.getMessage() for rec in caplog.records]
        assert not any(s_probe.token in msg for msg in probe_msgs)
        assert any(
            msg.startswith("ffprobe error output:") and "token=***" in msg for msg in probe_msgs
        )

        # audio_transcode against 410 (upstream 403)
        caplog.clear()
        s_audio = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/expired.m3u8",
            )
        )
        audio_plan = PlayPlan(
            mode=PlayMode.AUDIO_TRANSCODE,
            container="mp4",
            video_index=0,
            audio_index=1,
            video_codec="copy",
            audio_codec="aac",
            audio_channels=2,
        )
        with (
            caplog.at_level(logging.DEBUG, logger="chromecastplaylist"),
            pytest.raises(TranscodeError),
        ):
            await transcode.audio_transcode(s_audio.media_url, audio_plan, out_dir=tmp_path)
        audio_msgs = [rec.getMessage() for rec in caplog.records]
        assert not any(s_audio.token in msg for msg in audio_msgs)
        assert any(
            msg.startswith("ffmpeg error output:") and "token=***" in msg for msg in audio_msgs
        )

        # video_transcode against 502 (upstream 404)
        caplog.clear()
        s_video = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA,
                master_url=f"http://127.0.0.1:{up_port}/missing.m3u8",
            )
        )
        video_plan = PlayPlan(
            mode=PlayMode.VIDEO_TRANSCODE,
            container="mp4",
            video_index=0,
            audio_index=1,
            video_codec="h264",
            audio_codec="copy",
        )
        with (
            caplog.at_level(logging.DEBUG, logger="chromecastplaylist"),
            pytest.raises(TranscodeError),
        ):
            await transcode.video_transcode(
                s_video.media_url, video_plan, out_dir=tmp_path, audio_source_codec="aac"
            )
        video_msgs = [rec.getMessage() for rec in caplog.records]
        assert not any(s_video.token in msg for msg in video_msgs)
        assert any(
            msg.startswith("ffmpeg error output:") and "token=***" in msg for msg in video_msgs
        )
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_multihop_cross_host_redirects_cookie_strip_and_head_pacer() -> None:
    """D2 break-it: multi-hop cross-host redirects resolve final relative URIs, drop Cookie,
    and pace the final host on both GET and HEAD."""
    ts = _ts_packets(4, fill=0x22)
    seen_cookies: dict[str, str | None] = {}
    hits = {"edge_pl": 0, "edge_file": 0}
    up_port_box: list[int] = []

    class _AliasResolver(aiohttp_abc.AbstractResolver):
        async def resolve(
            self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
        ) -> list[aiohttp_abc.ResolveResult]:
            return [
                {
                    "hostname": host,
                    "host": "127.0.0.1",
                    "port": port,
                    "family": socket.AF_INET,
                    "proto": 0,
                    "flags": socket.AI_NUMERICHOST,
                }
            ]

        async def close(self) -> None:
            return None

    async def hop1_pl(req: web.Request) -> web.Response:
        seen_cookies["front"] = req.headers.get("Cookie")
        raise web.HTTPFound(location=f"http://mid.example.test:{up_port_box[0]}/lvl1/hop2.m3u8")

    async def hop2_pl(req: web.Request) -> web.Response:
        seen_cookies["mid"] = req.headers.get("Cookie")
        raise web.HTTPTemporaryRedirect(
            location=f"http://edge.example.test:{up_port_box[0]}/a/b/final.m3u8"
        )

    async def edge_pl(req: web.Request) -> web.Response:
        seen_cookies["edge"] = req.headers.get("Cookie")
        hits["edge_pl"] += 1
        if hits["edge_pl"] == 1:
            return web.Response(status=429, headers={"Retry-After": "0"})
        return web.Response(text="#EXTM3U\n#EXTINF:2.0,\n../c/seg0.ts\n#EXT-X-ENDLIST\n")

    async def edge_seg(_req: web.Request) -> web.Response:
        return web.Response(body=ts)

    async def file_hop1(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location=f"http://edge-file.example.test:{up_port_box[0]}/vid.mp4")

    async def edge_file(req: web.Request) -> web.Response:
        hits["edge_file"] += 1
        if hits["edge_file"] == 1:
            return web.Response(status=429, headers={"Retry-After": "0"})
        if req.method == "HEAD":
            return web.Response(
                status=200, headers={"Content-Type": "video/mp4", "Content-Length": "10"}
            )
        return web.Response(body=b"0123456789", content_type="video/mp4")

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/hop1.m3u8", hop1_pl),
            ("GET", "/lvl1/hop2.m3u8", hop2_pl),
            ("GET", "/a/b/final.m3u8", edge_pl),
            ("GET", "/a/c/seg0.ts", edge_seg),
            ("HEAD", "/file-hop1.mp4", file_hop1),
            ("HEAD", "/vid.mp4", edge_file),
            ("GET", "/vid.mp4", edge_file),
        ]
    )
    up_port_box.append(up_port)

    async def _no_sleep(_s: float) -> None:
        return None

    relay = LoopbackRelay(
        RelayConfig(
            allow_private_upstreams=True,
            max_retries=2,
            pace_rate_per_s=10.0,
            pace_burst=10.0,
        ),
        resolver=_AliasResolver(),
        sleeper=_no_sleep,
    )
    try:
        await relay.start()
        async with aiohttp.ClientSession() as client:
            s_pl = relay.register(
                _make_stream(
                    kind=StreamKind.HLS_MEDIA,
                    master_url=f"http://front.example.test:{up_port}/hop1.m3u8",
                    headers={"Cookie": "auth=secret"},
                )
            )
            async with client.get(s_pl.media_url) as r:
                assert r.status == 200
                body = await r.text()
            seg = next(ln for ln in body.splitlines() if ln.startswith("/r/u/"))
            async with client.get(f"http://127.0.0.1:{relay.port}{seg}") as r:
                assert r.status == 200
                assert await r.read() == ts

            assert seen_cookies == {"front": "auth=secret", "mid": None, "edge": None}
            assert relay.pacer.current_rate("front.example.test") == pytest.approx(10.0)
            assert relay.pacer.current_rate("mid.example.test") == pytest.approx(10.0)
            assert relay.pacer.current_rate("edge.example.test") < 10.0

            s_file = relay.register(
                _make_stream(
                    kind=StreamKind.FILE,
                    master_url=f"http://front-file.example.test:{up_port}/file-hop1.mp4",
                )
            )
            async with client.head(s_file.media_url) as r:
                assert r.status == 200
                assert r.headers.get("Content-Length") == "10"
            assert relay.pacer.current_rate("front-file.example.test") == pytest.approx(10.0)
            assert relay.pacer.current_rate("edge-file.example.test") < 10.0
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_file_gzip_head_omits_length_and_normal_range_206_preserves_headers() -> None:
    """D3 + D5 break-it: gzipped HEAD omits Content-Length, normal Range 206 preserves headers,
    and malformed Range headers are ignored."""
    raw = b"0123456789"
    compressed = gzip.compress(raw * 100)
    seen_ranges: list[str | None] = []

    async def gz_h(req: web.Request) -> web.Response:
        headers = {"Content-Encoding": "gzip", "Content-Type": "video/mp4"}
        if req.method == "HEAD":
            headers["Content-Length"] = str(len(compressed))
            return web.Response(status=200, headers=headers)
        return web.Response(body=compressed, headers=headers)

    async def plain_h(req: web.Request) -> web.Response:
        rng = req.headers.get("Range")
        seen_ranges.append(rng)
        if req.method == "HEAD":
            return web.Response(
                status=200,
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(raw))},
            )
        if rng and rng.lower() == "bytes=2-5":
            chunk = raw[2:6]
            return web.Response(
                status=206,
                body=chunk,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Range": f"bytes 2-5/{len(raw)}",
                    "Content-Length": str(len(chunk)),
                },
            )
        return web.Response(
            status=200,
            body=raw,
            headers={"Content-Type": "video/mp4", "Content-Length": str(len(raw))},
        )

    up_runner, up_port = await _start_fake_upstream(
        [
            ("GET", "/gz.mp4", gz_h),
            ("HEAD", "/gz.mp4", gz_h),
            ("GET", "/plain.mp4", plain_h),
            ("HEAD", "/plain.mp4", plain_h),
        ]
    )
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True, max_retries=0))
    try:
        await relay.start()
        s_gz = relay.register(
            _make_stream(kind=StreamKind.FILE, master_url=f"http://127.0.0.1:{up_port}/gz.mp4")
        )
        s_plain = relay.register(
            _make_stream(kind=StreamKind.FILE, master_url=f"http://127.0.0.1:{up_port}/plain.mp4")
        )
        async with aiohttp.ClientSession() as client:
            async with client.head(s_gz.media_url) as r:
                assert r.status == 200
                assert "Content-Length" not in r.headers

            # Normal uncompressed HEAD & full GET preserve Content-Length and Accept-Ranges
            async with client.head(s_plain.media_url) as r:
                assert r.status == 200
                assert r.headers.get("Content-Length") == "10"
                assert r.headers.get("Accept-Ranges") == "bytes"
            async with client.get(s_plain.media_url) as r:
                assert r.status == 200
                assert r.headers.get("Content-Length") == "10"
                assert r.headers.get("Accept-Ranges") == "bytes"
                assert await r.read() == raw

            # Normal Range 206 preserves Content-Length, Content-Range, Accept-Ranges
            async with client.get(s_plain.media_url, headers={"Range": "bytes=2-5"}) as r:
                assert r.status == 206
                assert r.headers.get("Content-Length") == "4"
                assert r.headers.get("Content-Range") == "bytes 2-5/10"
                assert r.headers.get("Accept-Ranges") == "bytes"
                assert await r.read() == b"2345"

            # Uppercase valid Range forwarded; malformed Range forms ignored
            async with client.get(s_plain.media_url, headers={"Range": "BYTES=2-5"}) as r:
                assert r.status == 206
                assert await r.read() == b"2345"
            for bad in (
                "bytes=-",
                "bytes=",
                "bytes=--5",
                "bytes=0--5",
                "bytes=0-1-2",
                "bytes= 0-5",
            ):
                async with client.get(s_plain.media_url, headers={"Range": bad}) as r:
                    assert r.status == 200
                    assert await r.read() == raw
        assert seen_ranges[-6:] == [None] * 6
    finally:
        await relay.stop()
        await up_runner.cleanup()


async def test_relay_dynamic_master_prod_ssrf_and_failed_pick_leave_state_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D4 + D5 break-it: production allow_private=False rejects RFC1918/metadata variant and
    audio URLs in a dynamic master with HTTP 403 and leaves picked_variant/picked_audio None."""
    relay_prod = LoopbackRelay(RelayConfig(allow_private_upstreams=False, max_retries=0))
    try:
        await relay_prod.start()
        masters = [
            # Private IPv4 variant
            (
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n"
                "http://10.1.2.3/v.m3u8\n",
                403,
            ),
            # Valid public variant + RFC1918 private audio URL
            (
                "#EXTM3U\n"
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="En",LANGUAGE="en",'
                'DEFAULT=YES,URI="http://192.168.7.5/a.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720,AUDIO="aud"\n'
                "https://cdn.example.test/v.m3u8\n",
                403,
            ),
            # Valid public variant + metadata IP audio URL
            (
                "#EXTM3U\n"
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="En",LANGUAGE="en",'
                'DEFAULT=YES,URI="http://169.254.169.254/latest/meta-data/"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720,AUDIO="aud"\n'
                "https://cdn.example.test/v.m3u8\n",
                403,
            ),
            # DRM master (#EXT-X-SESSION-KEY)
            (
                "#EXTM3U\n"
                '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="https://cdn.example.test/k"\n'
                "#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n"
                "https://cdn.example.test/v.m3u8\n",
                403,
            ),
            # Unplayable master (EXT-X-STREAM-INF with no variant URI)
            (
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n",
                502,
            ),
        ]
        async with aiohttp.ClientSession() as client:
            for master_text, expected_status in masters:

                async def _stub_fetch(
                    _state: object,
                    _url: str,
                    *,
                    max_bytes: int,
                    total_timeout_s: float,
                    payload: bytes = master_text.encode("utf-8"),
                ) -> tuple[bytes, str]:
                    return payload, "https://cdn.example.test/master.m3u8"

                monkeypatch.setattr(relay_prod, "_fetch_buffered", _stub_fetch)
                session = relay_prod.register(
                    _make_stream(
                        kind=StreamKind.HLS,
                        master_url="https://cdn.example.test/master.m3u8",
                    )
                )
                async with client.get(session.media_url) as r:
                    assert r.status == expected_status
                assert session.picked_variant is None
                assert session.picked_audio is None
    finally:
        await relay_prod.stop()


def _top_level_boxes(data: bytes) -> list[str]:
    """The top-level ISO BMFF box types of ``data`` (stops at a truncated box)."""
    boxes: list[str] = []
    pos = 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos : pos + 4], "big")
        if size < 8 or pos + size > len(data):
            break
        boxes.append(data[pos + 4 : pos + 8].decode("latin-1"))
        pos += size
    return boxes


def _children(data: bytes, start: int, end: int) -> dict[str, list[tuple[int, int]]]:
    """``{type: [(payload_start, box_end)]}`` for the ISO BMFF boxes in ``data[start:end]``."""
    out: dict[str, list[tuple[int, int]]] = {}
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(data[pos : pos + 4], "big")
        if size < 8 or pos + size > end:
            break
        out.setdefault(data[pos + 4 : pos + 8].decode("latin-1"), []).append((pos + 8, pos + size))
        pos += size
    return out


def _fragment_seconds(data: bytes) -> dict[str, list[float]]:
    """Per handler (``vide``/``soun``): the media seconds each ``moof`` holds, from the ``tfdt``
    of consecutive fragments (the last fragment, without a successor, is left out)."""
    top = _children(data, 0, len(data))
    tracks: dict[int, tuple[str, int]] = {}
    for t0, t1 in _children(data, *top["moov"][0]).get("trak", []):
        trak = _children(data, t0, t1)
        tkhd = trak["tkhd"][0][0]
        track_id = int.from_bytes(data[tkhd + 12 : tkhd + 16], "big")  # version 0
        if data[tkhd] == 1:
            track_id = int.from_bytes(data[tkhd + 20 : tkhd + 24], "big")
        mdia = _children(data, *trak["mdia"][0])
        mdhd = mdia["mdhd"][0][0]
        at = mdhd + (20 if data[mdhd] == 1 else 12)
        handler = data[mdia["hdlr"][0][0] + 8 : mdia["hdlr"][0][0] + 12].decode("latin-1")
        tracks[track_id] = (handler, int.from_bytes(data[at : at + 4], "big"))
    starts: dict[int, list[int]] = {}
    for m0, m1 in top.get("moof", []):
        for f0, f1 in _children(data, m0, m1).get("traf", []):
            traf = _children(data, f0, f1)
            tid = int.from_bytes(data[traf["tfhd"][0][0] + 4 : traf["tfhd"][0][0] + 8], "big")
            tfdt = traf["tfdt"][0][0]
            width = 8 if data[tfdt] == 1 else 4
            starts.setdefault(tid, []).append(
                int.from_bytes(data[tfdt + 4 : tfdt + 4 + width], "big")
            )
    return {
        tracks[tid][0]: [(b - a) / tracks[tid][1] for a, b in itertools.pairwise(s)]
        for tid, s in starts.items()
    }


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
async def test_e2e_long_gop_stream_is_served_in_short_fragments_from_the_media_server(
    tmp_path: Path,
) -> None:
    """BF7.1.2: a relayed HLS stream whose keyframes are 5 s apart (HLS sites often cut segments
    at 4-10 s keyframes) reaches the device as a growing fMP4 in fragments of at most about 2 s.
    Before the fix the copy made one fragment per source GOP; a Gen1 never advances on a growing
    output with 8 s fragments (M2.4 run 10). Real relay, ffprobe, ffmpeg, RestartingStream and
    MediaServer; only the Chromecast is a fake, and the test fetches the LOAD URL as it would."""
    hls_dir = tmp_path / "hls"
    hls_dir.mkdir()
    made = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24:duration=12",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-g", "120", "-keyint_min", "120", "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "64k",
        "-f", "hls", "-hls_time", "5", "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(hls_dir / "seg%d.ts"), str(hls_dir / "index.m3u8"),
    )  # fmt: skip
    assert await asyncio.wait_for(made.wait(), 60.0) == 0

    async def serve(req: web.Request) -> web.StreamResponse:
        target = hls_dir / req.match_info["name"]
        return web.Response(body=target.read_bytes()) if target.is_file() else web.HTTPNotFound()

    up_runner, up_port = await _start_fake_upstream([("GET", "/{name}", serve)])
    relay = LoopbackRelay(RelayConfig(allow_private_upstreams=True))  # production pacing
    server = MediaServer("127.0.0.1", PortRange(20900, 20999), allowed_ips=["127.0.0.1"])
    cast = FakeCastAdapter()
    stream: RestartingStream | None = None
    try:
        await relay.start()
        server_port = await server.start()
        session = relay.register(
            _make_stream(
                kind=StreamKind.HLS_MEDIA, master_url=f"http://127.0.0.1:{up_port}/index.m3u8"
            ),
            profile=devices.GEN1_2,
        )
        info = await probe.probe_relay(session.media_url)
        plan = decision.plan(info, devices.GEN1_2, decision.PlanChoices(allow_direct=False))
        assert plan.mode is PlayMode.REMUX
        codec = transcode.planned_audio_codec(info, plan)
        stream = RestartingStream(
            cast,
            server,
            plan,
            lambda out: transcode.build_remux_command(
                "ffmpeg", session.media_url, out, plan, audio_source_codec=codec, fragmented=True
            ),
            content_type=content_type_for(plan.container, has_video=True),
            duration=info.duration,
            out_dir=tmp_path,
        )
        await cast.connect(DeviceInfo("dev-1", "Living Room", "127.0.0.1", 8009, "Chromecast"))
        await stream.start(0.0)
        load = cast.loads[-1]
        # The device gets the media server's URL, never the loopback relay's.
        assert load.url.startswith(f"http://127.0.0.1:{server_port}/")
        assert not is_relay_url(load.url)
        assert load.content_type == "video/mp4"

        async with (
            aiohttp.ClientSession() as client,
            client.get(load.url, headers={"Range": "bytes=0-"}) as resp,
        ):
            assert resp.status == 200  # the Gen1 contract for a growing output: chunked, no ranges
            assert resp.headers["Content-Type"] == "video/mp4"
            assert resp.headers["Accept-Ranges"] == "none"
            assert resp.headers["Access-Control-Allow-Origin"] == "*"
            assert "Content-Length" not in resp.headers
            body = await asyncio.wait_for(resp.read(), 60.0)

        boxes = _top_level_boxes(body)
        assert boxes[:3] == ["ftyp", "moov", "moof"]
        assert boxes.count("moof") >= 6, boxes  # 12 s in fragments of at most about 2 s (was 3)
        # Every complete fragment holds at most about 2 s of media (the old copy: one 5 s GOP).
        spans = _fragment_seconds(body)
        assert set(spans) == {"vide", "soun"}, spans
        for handler, seconds in spans.items():
            assert seconds and max(seconds) <= 2.1, (handler, seconds)
        served = tmp_path / "served.mp4"
        served.write_bytes(body)
        served_info = await probe.probe(served)
        # Device-profile check: the Gen1 takes the served output as it is.
        assert decision.plan(served_info, devices.GEN1_2).mode is PlayMode.DIRECT
    finally:
        if stream is not None:
            await stream.stop()
        await server.stop()
        await relay.stop()
        await up_runner.cleanup()
