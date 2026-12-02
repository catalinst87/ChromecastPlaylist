"""Unit tests for the pure helpers and the media server of ``scripts/spike_cast.py`` (M0.3).

The device-facing scenarios are not run against a real Chromecast here. The tester sections
follow, then the M2.4 to M2.6 device-round scenarios run against fake devices.
"""

from __future__ import annotations

import asyncio
import http.client
import itertools
import json
import logging
import re
import shutil
import socket
import struct
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pysubs2
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core.decision import plan as decide
from chromecastplaylist.core.devices import PROFILES
from chromecastplaylist.core.encoders import LIBX264, VideoQuality, target_level
from chromecastplaylist.core.errors import MissingFilterError, TranscodeError
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.transcode import planned_audio_codec, video_transcode

# the M2.5 helpers' HAVE_FFMPEG only checks ffmpeg on PATH (the M2.4 one also needs ffprobe);
# their ``sc`` is the same cached module object as the one loaded below
from helpers.device_scripts import HAVE_FFMPEG as FFMPEG_ON_PATH
from helpers.device_scripts import _FakeSession
from script_modules import load_script

sc = load_script("spike_cast")


# ---- parse_range ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "size", "expected"),
    [
        (None, 100, None),
        ("", 100, None),
        ("bytes=0-", 100, (0, 99)),
        ("bytes=0-0", 100, (0, 0)),
        ("bytes=10-19", 100, (10, 19)),
        ("bytes=90-", 100, (90, 99)),
        ("bytes=99-99", 100, (99, 99)),
        ("bytes=50-500", 100, (50, 99)),  # end beyond EOF is clamped
        ("bytes=-10", 100, (90, 99)),  # suffix
        ("bytes=-500", 100, (0, 99)),  # suffix longer than the file
        ("BYTES=5-6", 100, (5, 6)),
        ("  bytes=5-6  ", 100, (5, 6)),
        ("bytes=-", 100, None),  # no numbers: ignored
        ("items=0-5", 100, None),  # other unit: ignored
        ("bytes=abc", 100, None),  # malformed: ignored
        ("bytes=1-2-3", 100, None),
    ],
)
def test_parse_range_valid_and_ignored(
    header: str | None, size: int, expected: tuple[int, int] | None
) -> None:
    result = sc.parse_range(header, size)
    if expected is None:
        assert result is None
    else:
        assert (result.start, result.end) == expected
        assert result.length == expected[1] - expected[0] + 1


@pytest.mark.parametrize(
    ("header", "size"),
    [
        ("bytes=100-", 100),  # start at EOF
        ("bytes=101-200", 100),
        ("bytes=-0", 100),  # empty suffix
        ("bytes=20-10", 100),  # inverted
        ("bytes=0-5,10-15", 100),  # multi-range is rejected
        ("bytes=0-", 0),  # empty resource
        ("bytes=-5", 0),
    ],
)
def test_parse_range_not_satisfiable(header: str, size: int) -> None:
    with pytest.raises(sc.RangeNotSatisfiable):
        sc.parse_range(header, size)


# ---- VTT -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "00:00:00.000"),
        (1.5, "00:00:01.500"),
        (59.9996, "00:01:00.000"),  # rounding carries over
        (3661.007, "01:01:01.007"),
        (-3, "00:00:00.000"),
    ],
)
def test_vtt_timestamp(seconds: float, text: str) -> None:
    assert sc.vtt_timestamp(seconds) == text


def test_format_vtt_structure_and_escaping() -> None:
    vtt = sc.format_vtt([(1.0, 2.5, "Hello & <b>bye</b>"), (3, 4, "a --> b\nsecond line")])
    assert vtt.startswith("WEBVTT\n\n1\n00:00:01.000 --> 00:00:02.500\n")
    assert "Hello &amp; &lt;b>bye&lt;/b>" in vtt
    assert "a -> b\nsecond line" in vtt  # the cue arrow is not allowed inside text
    assert "\n2\n00:00:03.000 --> 00:00:04.000\n" in vtt
    assert vtt.endswith("\n")


def test_format_vtt_rejects_empty_cue() -> None:
    with pytest.raises(ValueError, match="cue 1"):
        sc.format_vtt([(2.0, 2.0, "x")])


def test_spike_cues_cover_the_clip_and_label_the_variant() -> None:
    cues = sc.spike_cues("B", total=60)
    assert cues[0][2] == "[B] cue 1 at 1 s"
    assert all(end <= 60 and end > start for start, end, _ in cues)
    assert len(cues) == 20
    sc.format_vtt(cues)  # valid


# ---- small helpers -------------------------------------------------------------------------


def test_mask_secrets() -> None:
    text = "http://h:1/abc123/file.mp4 and abc123 again"
    assert sc.mask_secrets(text, ["abc123"]) == "http://h:1/<token>/file.mp4 and <token> again"
    assert sc.mask_secrets(text, [""]) == text


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("http://h:1/tok/s720.mp4", "s720.mp4"),
        ("http://h:1/tok/s720.mp4?x=1", "s720.mp4"),
        ("", None),
        (None, None),
    ],
)
def test_basename_of_url(url: str | None, name: str | None) -> None:
    assert sc.basename_of_url(url) == name


def test_edit_tracks_message_and_style() -> None:
    style = sc.text_track_style(font_scale=2.0)
    assert style["fontScale"] == 2.0
    assert style["foregroundColor"].startswith("#") and len(style["foregroundColor"]) == 9
    msg = sc.edit_tracks_message(7, active_track_ids=[1], style=style)
    assert msg == {
        "type": "EDIT_TRACKS_INFO",
        "mediaSessionId": 7,
        "activeTrackIds": [1],
        "textTrackStyle": style,
    }
    assert "activeTrackIds" not in sc.edit_tracks_message(7, style=style)
    assert sc.edit_tracks_message(7, active_track_ids=[])["activeTrackIds"] == []


def test_summarize_transitions_collapses_equal_runs() -> None:
    rows = [
        {"t": 1.0, "state": "PLAYING", "idle": None, "cid": "a"},
        {"t": 2.0, "state": "PLAYING", "idle": None, "cid": "a"},
        {"t": 3.0, "state": "IDLE", "idle": "INTERRUPTED", "cid": "a"},
        {"t": 4.0, "state": "BUFFERING", "idle": None, "cid": "b"},
        {"t": 5.0, "state": "PLAYING", "idle": None, "cid": "a"},
    ]
    out = sc.summarize_transitions(rows)
    assert [(t.state, t.idle_reason, t.content, t.count) for t in out] == [
        ("PLAYING", None, "a", 2),
        ("IDLE", "INTERRUPTED", "a", 1),
        ("BUFFERING", None, "b", 1),
        ("PLAYING", None, "a", 1),
    ]
    assert (out[0].first_t, out[0].last_t) == (1.0, 2.0)
    assert sc.summarize_transitions([]) == []


@pytest.mark.parametrize(
    ("reached", "advanced", "failed", "idle", "expected"),
    [
        (True, True, None, None, "PLAYING"),
        (True, False, None, None, "PLAYING_NOT_ADVANCING"),
        (False, False, 104, None, "LOAD_FAILED(104)"),
        (False, False, None, "ERROR", "IDLE(ERROR)"),
        (True, False, None, "ERROR", "IDLE(ERROR)"),  # PLAYING for an instant, then ERROR
        (False, False, None, None, "NO_PLAYBACK"),
        (True, True, 100, None, "LOAD_FAILED(100)"),
    ],
)
def test_verdict(
    reached: bool, advanced: bool, failed: int | None, idle: str | None, expected: str
) -> None:
    result = sc.verdict(
        reached_playing=reached, advanced=advanced, load_failed=failed, idle_reason=idle
    )
    assert result == expected


# ---- ffmpeg command builders ---------------------------------------------------------------


def test_media_commands_are_argument_lists_with_explicit_output(tmp_path: Path) -> None:
    cmds = sc.media_commands("ffmpeg", tmp_path)
    assert {"s720.mp4", "ac3_51.mp4", "mkv_h264_aac.mkv", "mkv_remux.mp4"} <= set(cmds)
    for name, argv in cmds.items():
        assert all(isinstance(a, str) for a in argv)
        assert argv[-2:] == ["--", str(tmp_path / name)]
        assert "-nostdin" in argv
    assert "ac3" in cmds["ac3_stereo.mp4"]
    assert cmds["s1080p60.mp4"][cmds["s1080p60.mp4"].index("-level:v") + 1] == "4.2"
    remux = cmds["mkv_remux.mp4"]
    assert remux[remux.index("-c") + 1] == "copy"
    assert str(tmp_path / "mkv_h264_aac.mkv") in remux


def test_growing_command_is_realtime_fragmented_mp4(tmp_path: Path) -> None:
    argv = sc.growing_command("ffmpeg", tmp_path / "in.mp4", tmp_path / "out.mp4", seconds=40)
    assert "-re" in argv
    assert argv.index("-re") < argv.index("-i")  # -re is an input option
    assert argv[argv.index("-movflags") + 1] == "frag_keyframe+empty_moov+default_base_moof"
    assert argv[-2:] == ["--", str(tmp_path / "out.mp4")]


# ---- media server (loopback, real sockets) -------------------------------------------------


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[object, http.client.HTTPConnection, bytes]]:
    payload = bytes(range(256)) * 40  # 10240 bytes
    path = tmp_path / "clip.bin"
    path.write_bytes(payload)
    rec = sc.Recorder()
    server = sc.MediaServer(rec, "127.0.0.1", ["127.0.0.1"], 0)
    server.start()
    server.add_file("clip.bin", path, "video/mp4")
    server.add_text("a.vtt", "WEBVTT\n", "text/vtt; charset=utf-8")
    server.add_text("nocors.vtt", "WEBVTT\n", "text/vtt", cors=False)
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        yield server, conn, payload
    finally:
        conn.close()
        server.stop()


def _get(
    conn: http.client.HTTPConnection, path: str, headers: dict[str, str] | None = None, method="GET"
) -> tuple[http.client.HTTPResponse, bytes]:
    conn.request(method, path, headers=headers or {})
    resp = conn.getresponse()
    return resp, resp.read()


def test_server_full_file(served) -> None:
    server, conn, payload = served
    resp, body = _get(conn, f"/{server.token}/clip.bin")
    assert resp.status == 200
    assert body == payload
    assert resp.getheader("Accept-Ranges") == "bytes"
    assert resp.getheader("Content-Length") == str(len(payload))
    assert resp.getheader("Content-Type") == "video/mp4"
    assert resp.getheader("Access-Control-Allow-Origin") == "*"


@pytest.mark.parametrize(
    ("rng", "start", "end"),
    [("bytes=0-99", 0, 99), ("bytes=10000-", 10000, 10239), ("bytes=-40", 10200, 10239)],
)
def test_server_range(served, rng: str, start: int, end: int) -> None:
    server, conn, payload = served
    resp, body = _get(conn, f"/{server.token}/clip.bin", {"Range": rng})
    assert resp.status == 206
    assert body == payload[start : end + 1]
    assert resp.getheader("Content-Range") == f"bytes {start}-{end}/{len(payload)}"
    assert resp.getheader("Content-Length") == str(end - start + 1)


@pytest.mark.parametrize("rng", ["bytes=10240-", "bytes=0-1,5-6", "bytes=9-3", "bytes=-0"])
def test_server_range_not_satisfiable(served, rng: str) -> None:
    server, conn, payload = served
    resp, _ = _get(conn, f"/{server.token}/clip.bin", {"Range": rng})
    assert resp.status == 416
    assert resp.getheader("Content-Range") == f"bytes */{len(payload)}"


def test_server_head_has_length_and_no_body(served) -> None:
    server, conn, payload = served
    resp, body = _get(conn, f"/{server.token}/clip.bin", method="HEAD")
    assert resp.status == 200
    assert body == b""
    assert resp.getheader("Content-Length") == str(len(payload))


def test_server_rejects_wrong_token_unknown_name_and_foreign_ip(served) -> None:
    server, conn, _ = served
    assert _get(conn, "/wrong-token/clip.bin")[0].status == 404
    assert _get(conn, f"/{server.token}/missing.bin")[0].status == 404
    server.allowed_ips = frozenset({"10.9.9.9"})  # the device is somebody else
    assert _get(conn, f"/{server.token}/clip.bin")[0].status == 403


def test_server_cors_options_and_vtt_without_cors(served) -> None:
    server, conn, _ = served
    resp, _ = _get(conn, f"/{server.token}/a.vtt", method="OPTIONS")
    assert resp.status == 204
    assert resp.getheader("Access-Control-Allow-Origin") == "*"
    assert "Range" in (resp.getheader("Access-Control-Allow-Headers") or "")
    resp, body = _get(conn, f"/{server.token}/nocors.vtt")
    assert resp.status == 200
    assert body == b"WEBVTT\n"
    assert resp.getheader("Access-Control-Allow-Origin") is None
    assert resp.getheader("Content-Type") == "text/vtt"


def test_server_merges_request_start_and_end(served) -> None:
    server, conn, _payload = served
    _get(conn, f"/{server.token}/clip.bin", {"Range": "bytes=0-9"})
    # the end record is written just after the last byte is flushed: wait for it
    assert server.rec.wait_for(lambda r: r.kind == "http" and r.data["status"] == 206, 5)
    reqs = server.requests_for("clip.bin")
    assert len(reqs) == 1
    data = reqs[0].data
    assert (data["method"], data["range"], data["status"], data["sent"]) == (
        "GET",
        "bytes=0-9",
        206,
        10,
    )


def test_server_log_masks_the_token(served, caplog: pytest.LogCaptureFixture) -> None:
    server, _conn, _ = served
    with caplog.at_level("INFO", logger="spike"):
        server.rec.add("probe", url=server.url("clip.bin"))
    assert server.token not in caplog.text
    assert "<token>" in caplog.text


# ---- log sanitising ------------------------------------------------------------------------

_RAW_LOG = (
    '+ 8.0s device {"friendly_name":"Kitchen TV","host":"192.168.7.21","port":8009,'
    '"uuid":"0a1b2c3d-1111-4222-8333-444455556666"}\n'
    '+ 8.1s server {"bind":"192.168.7.9","port":8010,"allowed":["192.168.7.21"]}\n'
    '+ 9.0s eureka_info {"name":"Kitchen TV"}\n'
    "[Kitchen TV(192.168.7.21):8009] Connecting from 10.0.0.5 and 172.20.3.4 and 8.8.8.8\n"
    '+ 9.1s http {"ip":"192.168.7.21","name":"s720.mp4"}\n'
)


def test_sanitize_log_text_replaces_identifiers() -> None:
    out = sc.sanitize_log_text(_RAW_LOG)
    for leaked in ("Kitchen", "192.168", "10.0.0.5", "172.20", "0a1b2c3d"):
        assert leaked not in out
    assert '"friendly_name":"<device-name>"' in out
    assert '"host":"<device-ip>"' in out
    assert '"bind":"<host-ip>"' in out
    assert "<device-name>(<device-ip>):8009" in out
    assert "<private-ip> and <private-ip>" in out
    assert "8.8.8.8" in out  # public addresses are not private identifiers
    assert '"uuid":"<uuid>"' in out
    assert "s720.mp4" in out and "8009" in out  # useful content survives


def test_sanitize_log_text_is_idempotent_and_leaves_clean_text() -> None:
    once = sc.sanitize_log_text(_RAW_LOG)
    assert sc.sanitize_log_text(once) == once
    assert (
        sc.sanitize_log_text("nothing to hide: 3 s, port 8010") == "nothing to hide: 3 s, port 8010"
    )


def test_sanitize_log_files_rewrites_only_changed_files(tmp_path: Path) -> None:
    dirty = tmp_path / "a.log"
    clean = tmp_path / "b.log"
    dirty.write_text(_RAW_LOG, encoding="utf-8")
    clean.write_text("fine\n", encoding="utf-8")
    assert sc.sanitize_log_files([dirty, clean]) == [dirty]
    assert "192.168" not in dirty.read_text(encoding="utf-8")
    assert clean.read_text(encoding="utf-8") == "fine\n"


def test_sanitize_short_name_only_in_structured_fields() -> None:
    raw = (
        '+ 1s device {"friendly_name":"a","host":"192.168.7.21"}\n'
        '+ 2s s {"text":"Default Media a video/mp4","name":"a"}\n'
    )
    out = sc.sanitize_log_text(raw)
    assert "Default Media a video/mp4" in out  # free text untouched for a one-letter name
    assert '"friendly_name":"<device-name>"' in out and '"name":"<device-name>"' in out


def test_sanitize_name_is_not_replaced_inside_other_names_values() -> None:
    raw = '+ 1s device {"friendly_name":"Hall"}\n+ 2s load {"name":"s720.mp4"}\n'
    assert '"name":"s720.mp4"' in sc.sanitize_log_text(raw)


def test_sanitize_long_name_replaced_in_free_text_on_word_boundaries() -> None:
    raw = (
        '+ 1s device {"friendly_name":"Den speaker"}\n'
        "[Den speaker(192.168.7.21):8009] Connecting; Den speakers stay\n"
    )
    out = sc.sanitize_log_text(raw)
    assert "<device-name>(<private-ip>):8009" in out
    assert "Den speakers stay" in out


def test_sanitize_ipv6_and_mac() -> None:
    out = sc.sanitize_log_text(
        "a 2001:0db8:0000:0000:0000:ff00:0042:8329 b fe80::1ff:fe23:4567:890a%eth0 "
        "c aa:bb:cc:dd:ee:ff d 18:51:54 e"
    )
    assert out == "a <private-ip> b <private-ip> c <mac> d 18:51:54 e"


# ---- MP3 in Matroska probe (M0.3 follow-up) -------------------------------------------------


def test_limits_includes_the_mp3_in_mkv_clip() -> None:
    names = dict(sc.LIMIT_FILES)
    assert "container_mkv_mp3.mkv" in names
    assert len(sc.LIMIT_FILES) == 12
    # `limits --only mp3.mkv` must select exactly that clip and not the MP3-in-MP4 one
    picked = [rel for rel, _ in sc.LIMIT_FILES if "mp3.mkv" in rel]
    assert picked == ["container_mkv_mp3.mkv"]


def test_mp3_mkv_log_is_a_single_sanitised_playing_run() -> None:
    import json

    root = Path(__file__).resolve().parent.parent
    log = root / "docs" / "spikes" / "logs" / "limits_mkv_mp3.log"
    if not log.exists():
        pytest.skip("spike logs not present")
    text = log.read_text(encoding="utf-8")
    observed = [
        json.loads(ln.split(" observed ", 1)[1]) for ln in text.splitlines() if " observed " in ln
    ]
    assert [o["name"] for o in observed] == ["container_mkv_mp3.mkv"]
    obs = observed[0]
    assert obs["verdict"] == "PLAYING" and obs["advanced"] and obs["error_codes"] == []
    assert "<device-ip>" in text and "<token>" in text


# ---- M2.1 growing-file modes (clamp, estlen) and the remux command ---------------------------


class _Proc:
    """Stands in for the ffmpeg Popen: running until ``done`` is set."""

    def __init__(self) -> None:
        self.done = False

    def poll(self) -> int | None:
        return 0 if self.done else None


@pytest.fixture
def growing(tmp_path: Path) -> Iterator[tuple[object, Path, _Proc, http.client.HTTPConnection]]:
    out = tmp_path / "grow.mp4"
    out.write_bytes(bytes(range(256)) * 4)  # 1024 bytes written so far
    proc = _Proc()
    server = sc.MediaServer(sc.Recorder(), "127.0.0.1", ["127.0.0.1"], 0)
    server.start()
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        yield server, out, proc, conn
    finally:
        conn.close()
        server.stop()


def _serve(server, name, out, proc, mode, declared=4096, wait=0.2):
    source = sc.GrowingSource(out, proc, mode, declared, wait)
    server.add_growing(name, source, "video/mp4")
    return f"/{server.token}/{name}"


def test_clamp_answers_only_written_bytes_with_the_estimated_total(growing) -> None:
    server, out, proc, conn = growing
    path = _serve(server, "c.mp4", out, proc, "clamp")
    resp, body = _get(conn, path, {"Range": "bytes=0-"})
    assert (resp.status, len(body)) == (206, 1024)
    assert resp.getheader("Content-Range") == "bytes 0-1023/4096"
    resp, body = _get(conn, path, {"Range": "bytes=100-199"})
    assert (resp.status, len(body), resp.getheader("Content-Range")) == (
        206,
        100,
        "bytes 100-199/4096",
    )


def test_clamp_past_the_edge_waits_then_416_and_uses_the_real_total_when_done(growing) -> None:
    server, out, proc, conn = growing
    path = _serve(server, "c.mp4", out, proc, "clamp")
    resp, _ = _get(conn, path, {"Range": "bytes=1024-"})  # nothing written there yet
    assert resp.status == 416
    assert resp.getheader("Content-Range") == "bytes */4096"
    proc.done = True  # the job ended: the written size is the real size
    resp, body = _get(conn, path, {"Range": "bytes=1000-"})
    assert (resp.status, len(body), resp.getheader("Content-Range")) == (
        206,
        24,
        "bytes 1000-1023/1024",
    )
    resp, _ = _get(conn, path, {"Range": "bytes=1024-"})
    assert (resp.status, resp.getheader("Content-Range")) == (416, "bytes */1024")


def test_clampstar_never_sends_an_invalid_star_over_star(growing) -> None:
    server, out, proc, conn = growing
    path = _serve(server, "s.mp4", out, proc, "clampstar")
    resp, _ = _get(conn, path, {"Range": "bytes=0-9"})
    assert resp.getheader("Content-Range") == "bytes 0-9/*"
    resp, _ = _get(conn, path, {"Range": "bytes=5000-"})
    assert resp.status == 416
    assert resp.getheader("Content-Range") is None  # "bytes */*" is not valid HTTP


def test_estlen_declares_the_estimate_and_rejects_a_start_beyond_it(growing) -> None:
    server, out, proc, conn = growing
    proc.done = True
    path = _serve(server, "e.mp4", out, proc, "estlen", declared=2048)
    resp, body = _get(conn, path, {"Range": "bytes=0-99"})
    assert (resp.status, len(body), resp.getheader("Content-Range")) == (
        206,
        100,
        "bytes 0-99/2048",
    )
    resp, _ = _get(conn, path, {"Range": "bytes=2048-"})
    assert (resp.status, resp.getheader("Content-Range")) == (416, "bytes */2048")


def test_m21_remux_command_is_the_product_command_plus_a_producer_speed(tmp_path: Path) -> None:
    src, out = tmp_path / "in.ts", tmp_path / "out.mp4"
    for producer, extra in (("re", ["-re"]), ("x3", ["-readrate", "3"]), ("fast", [])):
        argv = sc.m21_remux_command("ffmpeg", "tsaac", src, out, producer)
        at = argv.index("-i")
        assert argv[at - len(extra) - 2 : at - 2] == extra  # before -protocol_whitelist file
        assert argv[argv.index("-bsf:a") + 1] == "aac_adtstoasc"
        assert "frag_keyframe" in argv[argv.index("-movflags") + 1]
    ac3 = sc.m21_remux_command("ffmpeg", "ac3", src, out, "fast")
    assert ac3[ac3.index("-movflags") + 1].endswith("+delay_moov")


def test_m21_logs_are_scrubbed() -> None:
    logs = sorted((Path(__file__).resolve().parent.parent / "docs/spikes/logs").glob("m21_*.log"))
    if not logs:
        pytest.skip("spike logs not present")
    for log in logs:
        text = log.read_text(encoding="utf-8")
        assert sc.sanitize_log_text(text) == text, log.name
        assert "192.168." not in text and "Living Room" not in text, log.name


# ---- M2.1 tester: break the new serving modes on loopback ------------------------------------


@pytest.mark.parametrize("mode", ["clamp", "clampstar", "estlen"])
def test_odd_ranges_never_crash_the_growing_modes(growing, mode: str) -> None:
    """Suffix, multi-range, reversed, garbage: a clean status, never a 500 or a dead server."""
    server, out, proc, conn = growing
    proc.done = True  # ignored ranges tail a running job; end the job to bound them
    path = _serve(server, "o.mp4", out, proc, mode, declared=1024, wait=0.05)
    for rng in ("bytes=-50", "bytes=0-9,20-29", "bytes=9-0", "bytes=abc", "bytes=-0", "units=1-2"):
        if mode == "estlen" and rng in ("bytes=abc", "units=1-2"):
            continue  # ignored range = whole declared body; fine, covered by the full-body tests
        resp, _ = _get(conn, path, {"Range": rng})
        assert resp.status in (200, 206, 416), (mode, rng, resp.status)
        if resp.status == 416:
            assert resp.getheader("Content-Range") in (None, "bytes */1024"), (mode, rng)
    resp, _ = _get(conn, path, {"Range": "bytes=0-9"})  # server still alive afterwards
    assert resp.status == 206


@pytest.mark.parametrize("mode", ["clamp", "clampstar"])
def test_clamp_modes_on_an_empty_file_answer_416_not_a_hang(growing, mode: str) -> None:
    server, out, proc, conn = growing
    out.write_bytes(b"")  # ffmpeg has not written anything yet
    path = _serve(server, "z.mp4", out, proc, mode, wait=0.05)
    resp, _ = _get(conn, path, {"Range": "bytes=0-"})
    assert resp.status == 416
    proc.done = True  # a job that ended without output: the real total is 0
    resp, _ = _get(conn, path, {"Range": "bytes=0-"})
    assert resp.status == 416


def test_clamp_without_range_streams_whole_file_and_ends_when_job_exits(growing) -> None:
    import threading

    server, out, proc, conn = growing
    path = _serve(server, "n.mp4", out, proc, "clamp")

    def append_then_finish() -> None:
        import time

        time.sleep(0.3)
        with out.open("ab") as handle:
            handle.write(b"\x01" * 100)
        time.sleep(0.2)
        proc.done = True

    thread = threading.Thread(target=append_then_finish)
    thread.start()
    resp, body = _get(conn, path)
    thread.join()
    assert resp.status == 200 and len(body) == 1124  # tailed the growing file to the end
    assert resp.getheader("Content-Length") is None


def test_clamp_request_waiting_at_the_edge_is_released_when_the_job_dies(growing) -> None:
    import threading
    import time

    server, out, proc, conn = growing
    path = _serve(server, "d.mp4", out, proc, "clamp", wait=10.0)
    threading.Timer(0.3, lambda: setattr(proc, "done", True)).start()
    started = time.monotonic()
    resp, _ = _get(conn, path, {"Range": "bytes=1024-"})
    assert time.monotonic() - started < 5  # released by the exit, not by the 10 s wait
    assert (resp.status, resp.getheader("Content-Range")) == (416, "bytes */1024")


@pytest.mark.parametrize("mode", ["clamp", "clampstar", "estlen", "chunked"])
def test_head_sends_headers_and_no_body(growing, mode: str) -> None:
    server, out, proc, conn = growing
    path = _serve(server, "h.mp4", out, proc, mode, declared=2048)
    conn.request("HEAD", path, headers={"Range": "bytes=0-99"})
    resp = conn.getresponse()
    assert resp.read() == b""
    assert resp.status in (200, 206)


def test_client_abort_mid_body_leaves_the_server_serving(growing) -> None:
    import socket

    server, out, proc, conn = growing
    path = _serve(server, "a.mp4", out, proc, "chunked")
    raw = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    raw.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\n\r\n".encode())
    assert raw.recv(64)  # headers (+ first bytes) arrive, body still open (ffmpeg "running")
    raw.close()  # abort mid-body
    proc.done = True
    resp, body = _get(conn, path)  # a fresh request on a new connection still works
    assert (resp.status, len(body)) == (200, 1024)


def test_chunked_ignores_range_and_sends_no_length_and_no_ranges(growing) -> None:
    server, out, proc, conn = growing
    proc.done = True
    path = _serve(server, "k.mp4", out, proc, "chunked")
    resp, body = _get(conn, path, {"Range": "bytes=500-"})
    assert (resp.status, len(body)) == (200, 1024)  # from byte 0, whole file
    assert resp.getheader("Content-Length") is None
    assert resp.getheader("Content-Range") is None
    assert resp.getheader("Accept-Ranges") == "none"
    assert resp.getheader("Transfer-Encoding") == "chunked"


def test_chunked_holds_the_first_request_until_the_file_exists(tmp_path: Path, growing) -> None:
    import threading
    import time

    server, _, proc, conn = growing
    late = tmp_path / "late.mp4"
    path = _serve(server, "l.mp4", late, proc, "chunked")

    def create() -> None:
        time.sleep(0.4)
        late.write_bytes(b"x" * 10)
        proc.done = True

    thread = threading.Thread(target=create)
    thread.start()
    started = time.monotonic()
    resp, body = _get(conn, path)
    thread.join()
    assert (resp.status, body) == (200, b"x" * 10)
    assert time.monotonic() - started >= 0.35  # the request was held, not refused


def test_tsaac_fragmented_mp4_needs_delay_moov_for_a_filled_audio_config(tmp_path: Path) -> None:
    """M2.1 root cause, offline: empty_moov + aac_adtstoasc leaves an empty esds (profile -1)."""
    import shutil
    import subprocess

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe not installed")
    src = tmp_path / "in.ts"
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25",
         "-f", "lavfi", "-i", "sine=frequency=440", "-t", "3", "-c:v", "libx264", "-g", "25",
         "-c:a", "aac", "-f", "mpegts", str(src)],
        check=True,
    )  # fmt: skip

    def audio_profile(flags: str) -> tuple[str, str]:
        out = tmp_path / f"o_{len(flags)}.mp4"
        subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-i", str(src), "-map", "0:v", "-map", "0:a",
             "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", flags, str(out)],
            check=True,
        )  # fmt: skip
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=profile,extradata_size", "-of", "csv=p=0", str(out)],
            check=True, capture_output=True, text=True,
        )  # fmt: skip
        profile, _, extra = probe.stdout.strip().partition(",")
        return profile, extra

    base = "frag_keyframe+empty_moov+default_base_moof"
    assert audio_profile(base)[0] in ("-1", "-1,")  # empty esds: the receiver never gets audio
    assert audio_profile(base + "+delay_moov") == ("LC", "2")


# ============================================================================================
# From test_spike_cast_tester.py
# Tester additions for ``scripts/spike_cast.py`` (M0.3): properties, abuse, log sanitiser attacks.
#
# Pure/loopback only; nothing here needs a Chromecast.
# ============================================================================================


ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "docs" / "spikes" / "logs"

# ---- parse_range properties ----------------------------------------------------------------


@settings(max_examples=400, deadline=None)
@given(header=st.one_of(st.none(), st.text(max_size=60)), size=st.integers(0, 10**6))
def test_parse_range_never_raises_other_than_not_satisfiable(header: str | None, size: int) -> None:
    try:
        result = sc.parse_range(header, size)
    except sc.RangeNotSatisfiable:
        return
    if result is not None:
        assert 0 <= result.start <= result.end <= size - 1
        assert result.length == result.end - result.start + 1


_NUM = st.integers(0, 10**30)


@settings(max_examples=300, deadline=None)
@given(
    first=st.one_of(st.just(""), _NUM.map(str)),
    last=st.one_of(st.just(""), _NUM.map(str)),
    size=st.integers(1, 10**9),
)
def test_parse_range_wellformed_headers_are_inside_the_resource(
    first: str, last: str, size: int
) -> None:
    try:
        result = sc.parse_range(f"bytes={first}-{last}", size)
    except sc.RangeNotSatisfiable:
        return
    if first == "" and last == "":
        assert result is None
        return
    assert result is not None
    assert 0 <= result.start <= result.end < size
    if first != "":
        assert result.start == int(first)


# ---- format_vtt ----------------------------------------------------------------------------

_CUE_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs", "Cc"), blacklist_characters="\r"),
    min_size=1,
    max_size=40,
).filter(lambda s: s.strip() != "" and not s.startswith(("NOTE", "STYLE", "REGION")))


@settings(max_examples=100, deadline=None)
@given(texts=st.lists(_CUE_TEXT, min_size=1, max_size=8))
def test_format_vtt_roundtrips_through_pysubs2(texts: list[str]) -> None:
    cues = [(1.0 + 3 * i, 3.0 + 3 * i, t.strip()) for i, t in enumerate(texts)]
    vtt = sc.format_vtt(cues)
    assert vtt.startswith("WEBVTT\n")
    body = vtt.split("\n\n", 1)[1]
    assert body.count("-->") == len(cues)  # no cue text can fake a timing line
    subs = pysubs2.SSAFile.from_string(vtt, format_="vtt")
    assert len(subs) == len(cues)
    assert [e.start for e in subs] == [round(c[0] * 1000) for c in cues]


def test_format_vtt_arrow_in_text_is_defused() -> None:
    vtt = sc.format_vtt([(0, 1, "a --> b <i>x</i> & y")])
    assert vtt.count("-->") == 1
    assert "<i>" not in vtt and "&amp;" in vtt
    subs = pysubs2.SSAFile.from_string(vtt, format_="vtt")
    assert len(subs) == 1


# ---- mask_secrets / Recorder ---------------------------------------------------------------


def test_recorder_masks_token_in_nested_values_and_keys(caplog: pytest.LogCaptureFixture) -> None:
    token = "Zx9_tokenvalue-AAAA"  # noqa: S105 (test value)
    rec = sc.Recorder([token])
    with caplog.at_level("INFO", logger="spike"):
        rec.add(
            "probe",
            url=f"http://h:1/{token}/x.mp4",
            nested={"deep": [f"http://h:1/{token}/y.vtt", {"k": token}], token: 1},
            data={"media": {"contentId": f"http://h/{token}/z"}},
        )
    assert token not in caplog.text
    assert caplog.text.count("<token>") >= 4


def test_mask_secrets_ignores_empty_secret_and_masks_all_occurrences() -> None:
    assert sc.mask_secrets("abc", [""]) == "abc"
    assert sc.mask_secrets("T/T/T", ["T"]) == "<token>/<token>/<token>"


def test_recorder_add_secret_after_creation(caplog: pytest.LogCaptureFixture) -> None:
    rec = sc.Recorder()
    rec.add_secret("SECRET123")
    with caplog.at_level("INFO", logger="spike"):
        rec.add("x", v="a SECRET123 b")
    assert "SECRET123" not in caplog.text


# ---- summarize_transitions -----------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(
    seq=st.lists(
        st.tuples(
            st.sampled_from(["IDLE", "BUFFERING", "PLAYING", None]),
            st.sampled_from([None, "FINISHED", "INTERRUPTED"]),
            st.sampled_from(["a", "b", None]),
        ),
        max_size=30,
    )
)
def test_summarize_transitions_counts_add_up(
    seq: list[tuple[str | None, str | None, str | None]],
) -> None:
    recs = [{"t": float(i), "state": s, "idle": r, "cid": c} for i, (s, r, c) in enumerate(seq)]
    out = sc.summarize_transitions(recs)
    assert sum(t.count for t in out) == len(seq)
    for a, b in itertools.pairwise(out):
        assert (a.state, a.idle_reason, a.content) != (b.state, b.idle_reason, b.content)


# ---- media server abuse (loopback) ---------------------------------------------------------


@pytest.fixture
def big(tmp_path: Path) -> Iterator[tuple[object, bytes]]:
    payload = (bytes(range(256)) * 4096) * 20  # 20 MiB
    path = tmp_path / "big.bin"
    path.write_bytes(payload)
    rec = sc.Recorder()
    server = sc.MediaServer(rec, "127.0.0.1", ["127.0.0.1"], 0)
    server.start()
    server.add_file("big.bin", path, "video/mp4")
    try:
        yield server, payload
    finally:
        server.stop()


def _request(server, headers: dict[str, str], method: str = "GET", path: str = "big.bin"):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    try:
        conn.request(method, f"/{server.token}/{path}", headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_server_single_byte_range_and_huge_numbers(big) -> None:
    server, payload = big
    status, hdr, body = _request(server, {"Range": "bytes=0-0"})
    assert (status, body) == (206, payload[:1])
    assert hdr["Content-Range"] == f"bytes 0-0/{len(payload)}"
    status, hdr, body = _request(server, {"Range": f"bytes={len(payload) - 1}-{10**40}"})
    assert (status, body) == (206, payload[-1:])
    status, hdr, _ = _request(server, {"Range": f"bytes={10**40}-"})
    assert status == 416 and hdr["Content-Range"] == f"bytes */{len(payload)}"
    status, _, body = _request(server, {"Range": "bytes=-99999999999999999999"})
    assert (status, len(body)) == (206, len(payload))


def test_server_head_with_range_has_no_body_and_range_headers(big) -> None:
    server, payload = big
    status, hdr, body = _request(server, {"Range": "bytes=10-19"}, method="HEAD")
    assert status == 206 and body == b""
    assert hdr["Content-Length"] == "10"
    assert hdr["Content-Range"] == f"bytes 10-19/{len(payload)}"


@pytest.mark.parametrize(
    "value", ["bytes=0-0,", "bytes=,", "bytes= 0-5", "bytes=0 -5", "bytes=\x7f"]
)
def test_server_odd_range_values_never_5xx(big, value: str) -> None:
    server, _ = big
    try:
        status, _, _ = _request(server, {"Range": value})
    except (http.client.HTTPException, ConnectionError, ValueError):
        return  # a client library or aiohttp refusing a header is fine
    assert status < 500


def test_server_repeated_range_headers_never_5xx(big) -> None:
    server, payload = big
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    try:
        conn.putrequest("GET", f"/{server.token}/big.bin")
        conn.putheader("Range", "bytes=0-9")
        conn.putheader("Range", "bytes=20-29")
        conn.endheaders()
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status in (200, 206, 416)
        assert body in (payload, payload[:10], payload[20:30], b"")
    finally:
        conn.close()


def test_server_token_is_compared_exactly_and_path_tricks_404(big) -> None:
    server, _ = big
    for path in (
        f"/{server.token[:-1]}/big.bin",
        f"/{server.token}x/big.bin",
        f"/{server.token}/../big.bin",
        f"/{server.token}/%2e%2e/big.bin",
        f"/{server.token}/big.bin/extra",
        "//big.bin",
        "/",
    ):
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
        conn.request("GET", path)
        status = conn.getresponse().status
        conn.close()
        assert status in (400, 404, 405), (path, status)


def test_server_client_reset_mid_body_is_recorded_without_traceback(
    big, caplog: pytest.LogCaptureFixture
) -> None:
    server, payload = big
    with caplog.at_level(logging.DEBUG):
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
        sock.sendall(
            f"GET /{server.token}/big.bin HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\n\r\n".encode()
        )
        got = b""
        while b"\r\n\r\n" not in got:
            got += sock.recv(4096)
        sock.recv(1024)
        # SO_LINGER 0 turns close() into an RST, like the Chromecast does on seek/stop
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        done = server.rec.wait_for(
            lambda r: r.kind == "http" and r.data.get("aborted_by_client") is True, 10
        )
    assert done is not None, "the aborted transfer was never recorded"
    assert done.data["sent"] < len(payload)
    [req] = server.requests_for("big.bin")
    assert req.data["aborted_by_client"] is True
    bad = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not bad, [r.getMessage()[:200] for r in bad]
    assert "Traceback" not in caplog.text
    # the server still works after the abort
    assert _request(server, {"Range": "bytes=0-4"})[0] == 206


def test_server_concurrent_readers(big) -> None:
    import concurrent.futures as cf

    server, payload = big

    def one(i: int) -> bool:
        start = i * 1000
        status, _, body = _request(server, {"Range": f"bytes={start}-{start + 4095}"})
        return status == 206 and body == payload[start : start + 4096]

    with cf.ThreadPoolExecutor(20) as pool:
        assert all(pool.map(one, range(50)))


# ---- log sanitiser attacks -----------------------------------------------------------------


def _log(name: str) -> str:
    return (
        "+ 8.0s device "
        + json.dumps(
            {
                "friendly_name": name,
                "host": "192.168.7.21",
                "uuid": "0A1B2C3D-1111-4222-8333-444455556666",
            },
            separators=(",", ":"),
        )
        + '\n+ 8.1s server {"bind":"192.168.7.9","port":8010}\n'
        + '+ 9.0s status {"state":"PLAYING","text":"Casting: s720.mp4"}\n'
    )


@settings(max_examples=150, deadline=None)
@given(
    name=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "Zs"), max_codepoint=0x2FF),
        min_size=6,
        max_size=24,
    ).filter(lambda s: s.strip() == s and "s720" not in s)
)
def test_sanitizer_removes_name_ips_uuid_for_ordinary_names(name: str) -> None:
    out = sc.sanitize_log_text(_log(name))
    assert name not in re.sub(r"<[a-z-]+>", "", out)  # placeholders are not leaks
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", out)
    assert "0A1B2C3D" not in out.upper()
    assert sc.sanitize_log_text(out) == out  # idempotent


def test_sanitizer_crlf_and_uppercase_uuid() -> None:
    raw = _log("Bedroom speaker").replace("\n", "\r\n")
    out = sc.sanitize_log_text(raw)
    assert "Bedroom" not in out and "0A1B2C3D" not in out.upper() and "192.168" not in out
    assert out.count("\r\n") == raw.count("\r\n")


@pytest.mark.parametrize("name", ["Kitchen (2)", "a.b*c+d", "x[y]z", "TV|Hall", "^$ Room"])
def test_sanitizer_regex_metacharacters_in_name(name: str) -> None:
    out = sc.sanitize_log_text(_log(name))
    assert name not in out and "<device-name>" in out


def test_sanitizer_private_ranges_edges() -> None:
    out = sc.sanitize_log_text(
        "10.0.0.1 172.16.0.1 172.31.255.255 192.168.0.1 172.15.0.1 172.32.0.1 8.8.8.8"
    )
    assert (
        out == "<private-ip> <private-ip> <private-ip> <private-ip> 172.15.0.1 172.32.0.1 8.8.8.8"
    )


# Former known limitations of the sanitiser (tester handoff M0.3, L1 to L3), fixed in fix round 1.


def test_sanitizer_short_device_name_does_not_overreplace() -> None:
    out = sc.sanitize_log_text(_log("TV") + '+ 9.1s x {"text":"Casting: tv TV"}\n')
    assert "Casting: s720.mp4" in sc.sanitize_log_text(_log("Cast"))
    assert "Casting" in out


def test_sanitizer_name_with_double_quote_leaves_no_fragment() -> None:
    out = sc.sanitize_log_text(_log('Jo said "hi" there'))
    assert "hi" not in out.split("device", 1)[1].split("\n", 1)[0].replace("<device-name>", "")


def test_sanitizer_numeric_name_does_not_leak_ip_octets() -> None:
    out = sc.sanitize_log_text(_log("1"))
    assert "92." not in out and "68." not in out


# ---- committed artefacts carry no identifiers ----------------------------------------------

_LEAK = re.compile(
    r"\b(?:10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b"
    r"|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    r"|\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b"
)


@pytest.mark.skipif(not LOG_DIR.exists(), reason="spike logs not present")
def test_committed_spike_logs_and_findings_carry_no_identifiers() -> None:
    files = [*sorted(LOG_DIR.glob("*.log")), ROOT / "docs" / "spikes" / "m0-cast-findings.md"]
    assert len(files) > 3
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert not _LEAK.search(text), path.name
        assert "/home/" not in text and "/drives/" not in text, path.name
        for line in text.splitlines():
            if '"friendly_name"' in line:
                assert '"friendly_name":"<device-name>"' in line, path.name


@pytest.mark.skipif(not LOG_DIR.exists(), reason="spike logs not present")
def test_committed_spike_logs_have_no_url_token() -> None:
    for path in LOG_DIR.glob("*.log"):
        for m in re.finditer(r"http://[^\s\"']+", path.read_text(encoding="utf-8")):
            url = m.group(0)
            assert "<token>" in url or not re.search(r"/[A-Za-z0-9_-]{14,}/", url), (path.name, url)


# ============================================================================================
# From test_spike_cast_followup.py
# Tester checks for the M0.3 follow-up: MP3-in-MKV probe and the recorded `watch` results.
#
# Pure; nothing here needs a Chromecast. The assertions tie the numbers in findings section 6.1
# to ``docs/spikes/logs/watch.log`` and make sure the MP3-in-MKV claims are the same everywhere.
# ============================================================================================


FINDINGS = ROOT / "docs" / "spikes" / "m0-cast-findings.md"
DECISIONS = ROOT / "docs" / "decisions.md"
PROTOCOL = (
    ROOT / ".claude" / "skills" / "chromecaster-developer" / "references" / "cast-protocol.md"
)
FFPROBE = ROOT / "tests" / "fixtures" / "ffprobe" / "container_mkv_mp3.json"

LINE = re.compile(r"^\S+ INFO\s+spike: \+\s*([\d.]+)s (\w+)\s+(\{.*\})\s*$")


def _doc(path: Path) -> str:
    """A development document; the published branch leaves these out, so the check skips."""
    if not path.exists():
        pytest.skip("development docs not present")
    return path.read_text(encoding="utf-8")


def _records(name: str) -> list[tuple[float, str, dict[str, Any]]]:
    path = LOG_DIR / name
    if not path.exists():
        pytest.skip("spike logs not present")
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        m = LINE.match(ln)
        if m:
            out.append((float(m.group(1)), m.group(2), json.loads(m.group(3))))
    return out


def _section_61() -> str:
    text = _doc(FINDINGS)
    start = text.index("### 6.1 ")
    return text[start : text.index("\n## 7.", start)]


def _at(recs: list[tuple[float, str, dict[str, Any]]], kind: str, t: float, tol: float = 0.06):
    return [d for ts, k, d in recs if k == kind and abs(ts - t) <= tol]


# ---- watch.log ------------------------------------------------------------------------------


def test_watch_log_is_sanitised() -> None:
    text = _doc(LOG_DIR / "watch.log")
    assert "<device-name>" in text and "<device-ip>" in text and "<token>" in text
    assert not re.search(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+(?:\.\d+)?\b", text)
    assert not re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-", text)
    assert not re.search(r"(?i)\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b", text)


def test_watch_log_sends_only_load_and_get_status() -> None:
    """Findings 6.1: 'The script only loads s720.mp4 and then polls; it sends nothing else.'"""
    types = [d["data"]["type"] for _, k, d in _records("watch.log") if k == "raw_out"]
    assert types[0] == "LOAD"
    assert set(types[1:]) == {"GET_STATUS"}
    assert types.count("LOAD") == 1


def test_watch_log_never_records_who_acted() -> None:
    """The log has no field naming the sender or the user's action: the findings must not
    claim to read it from the log (they attribute it to the user's account)."""
    for _, _, d in _records("watch.log"):
        assert not {"sender", "sender_id", "user", "action", "source"} & set(d)


def test_watch_phone_cast_timeline_matches_findings_61() -> None:
    recs = _records("watch.log")
    sec = _section_61()

    # our load and PLAYING
    load = [ts for ts, k, _ in recs if k == "load"]
    assert load == [8.156]
    playing = next(ts for ts, k, d in recs if k == "status" and d["state"] == "PLAYING")
    assert playing == 10.748 and "+8.2" in sec and "+10.7" in sec

    # connection reset at +19.77: 9.7 s, 26738688 bytes
    http = [d for _, k, d in recs if k == "http"]
    assert len(http) == 1
    assert http[0]["aborted_by_client"] is True and http[0]["sent"] == 26738688
    assert round(http[0]["ms"] / 1000, 1) == 9.7
    assert "26738688" in sec and "9.7 s" in sec
    # UNKNOWN + app_id null at +19.81, 11.7 s after the load
    unk = _at(recs, "status", 19.81)
    assert unk and unk[0]["state"] == "UNKNOWN" and unk[0]["idle"] is None
    assert unk[0]["msid"] is None
    cs = _at(recs, "cast_status", 19.81)
    assert cs and cs[0]["app_id"] is None and cs[0]["session"] is False
    assert round(19.81 - 8.156, 1) == 11.7 and "11.7 s after our" in sec
    # last sampled position before the reset
    assert _at(recs, "status", 18.282)[0]["ct"] == pytest.approx(6.879, abs=0.001)
    assert "6.88 s at +18.28" in sec

    # YouTube at +23.09 (3.3 s later), IDLEs at +23.15 with a foreign msid and cmds 262147
    yt = _at(recs, "cast_status", 23.095)
    assert yt and yt[0]["app_id"] == "233637DE" and yt[0]["app"] == "YouTube"
    assert round(23.094 - 19.81, 1) == 3.3 and "3.3 s later" in sec
    idles = _at(recs, "status", 23.155)
    assert len(idles) == 2
    for d in idles:
        assert d["state"] == "IDLE" and d["idle"] is None and d["cid"] is None
        assert d["msid"] == 1817779725 and d["cmds"] == 262147
    assert "262147" in sec

    # x-youtube/video BUFFERING at +28.56; ct 15 at +31.1; duration 791.8; PLAYING +36.1 ct 15.43
    b = _at(recs, "status", 28.561)[0]
    assert b["state"] == "BUFFERING" and b["ctype"] == "x-youtube/video"
    assert _at(recs, "status", 31.124)[0]["ct"] == 15
    assert _at(recs, "status", 31.757)[0]["dur"] == pytest.approx(791.821)
    p = _at(recs, "status", 36.145)[0]
    assert p["state"] == "PLAYING" and p["ct"] == pytest.approx(15.434)
    for s in ("+28.56", "+31.1", "791.8", "+36.1", "15.43"):
        assert s in sec

    # cmds 262147 -> 311363 at +39.6, state PLAYING at the time (not at the pause)
    c = _at(recs, "status", 39.565)[0]
    assert c["state"] == "PLAYING" and c["cmds"] == 311363
    before = [d for ts, k, d in recs if k == "status" and ts < 39.565 and d["cmds"]]
    assert before[-1]["cmds"] == 262147
    assert "311363" in sec and "+39.6 while `PLAYING`" in sec

    # PAUSED +52.95 at 32.085, frozen until +85.0
    pa = [(ts, d) for ts, k, d in recs if k == "status" and d["state"] == "PAUSED"]
    assert pa[0][0] == 52.952 and pa[0][1]["ct"] == pytest.approx(32.085)
    assert {d["ct"] for _, d in pa} == {32.085}
    assert max(ts for ts, _ in pa) == pytest.approx(84.986)
    assert "+52.95" in sec and "32.085" in sec and "+85.0" in sec

    # end of the cast: BUFFERING +85.64 (same session), UNKNOWN + null +85.95, Backdrop +87.99,
    # null again +90.09, Default Media Receiver +91.66 and UNKNOWN until the end
    assert _at(recs, "status", 85.643)[0]["msid"] == 1817779725
    assert _at(recs, "status", 85.952)[0]["state"] == "UNKNOWN"
    assert _at(recs, "cast_status", 85.952)[0]["app_id"] is None
    assert _at(recs, "cast_status", 87.994)[0]["app_id"] == "E8C28D3C"
    assert _at(recs, "cast_status", 90.086)[0]["app_id"] is None
    dmr = _at(recs, "cast_status", 91.658)[0]
    assert dmr["app_id"] == "CC1AD845" and dmr["text"] == "Default Media Receiver"
    tail = [d for ts, k, d in recs if k == "status" and ts > 91.7]
    assert tail and all(d["state"] == "UNKNOWN" for d in tail)
    assert max(ts for ts, k, _ in recs if k == "status") < 112
    for s in ("+85.64", "+85.95", "+87.99", "+90.09", "+91.66", "+111.9"):
        assert s in sec

    # no LOAD after ours, and the DMR appears ~1.6 s after the poll at +90.03
    polls = [ts for ts, k, d in recs if k == "raw_out" and d["data"]["type"] == "GET_STATUS"]
    assert 90.028 in polls
    assert round(91.658 - 90.028, 1) == 1.6 and "1.6 s after" in sec


def test_watch_log_polls_are_about_every_five_seconds() -> None:
    """Findings say 'GET_STATUS every 5 s'. Extra polls exist (right after app changes), which
    is why the 'polling' explanation stays unproven; at least the steady cadence is 5 s."""
    polls = [
        ts
        for ts, k, d in _records("watch.log")
        if k == "raw_out" and d["data"]["type"] == "GET_STATUS"
    ]
    gaps = [round(b - a, 1) for a, b in itertools.pairwise(polls)]
    assert sum(1 for g in gaps if 4.9 <= g <= 5.4) >= 12


def test_watch_findings_state_what_is_not_known() -> None:
    sec = _section_61()
    low = sec.lower()
    assert "overwritten" in low and "not re-checkable" in low
    assert "not isolated" in low
    assert "not in the log" in low  # the moment the user pressed Cast
    gaps = _doc(FINDINGS).split("## 11.")[1]
    assert "first run's log is gone" in gaps and "not isolated" in gaps


# ---- MP3 in Matroska ------------------------------------------------------------------------


def test_mp3_mkv_snapshot_is_h264_plus_mp3_in_matroska() -> None:
    doc = json.loads(FFPROBE.read_text(encoding="utf-8"))
    assert doc["format"]["format_name"] == "matroska,webm"
    assert doc["format"]["filename"] == "container_mkv_mp3.mkv"
    codecs = [(s["codec_type"], s["codec_name"]) for s in doc["streams"]]
    assert codecs == [("video", "h264"), ("audio", "mp3")]
    assert FFPROBE.read_text(encoding="utf-8").endswith("\n")


def test_mp3_mkv_log_matches_findings_numbers() -> None:
    recs = _records("limits_mkv_mp3.log")
    obs = [d for _, k, d in recs if k == "observed"]
    assert len(obs) == 1
    o = obs[0]
    assert o["verdict"] == "PLAYING" and o["t_to_playing"] == 2.411 and o["duration"] == 10.023
    assert o["device_bytes"] == 463106 and o["device_http_requests"] == 1
    assert o["times"][0] == 1.6 and o["times"][-1] == 5.57 and o["error_codes"] == []
    http = [d for _, k, d in recs if k == "http"]
    assert [h["status"] for h in http] == [206]
    assert http[0]["size"] == http[0]["sent"] == 463106
    text = _doc(FINDINGS)
    row = next(ln for ln in text.splitlines() if ln.startswith("| MP3 audio in MKV"))
    for s in ("2.4 s", "10.023", "463106", "0.6 -> 5.6", "[HW]"):
        assert s in row


def test_mp3_mkv_claim_is_the_same_in_all_three_documents() -> None:
    """Confirmed [HW] everywhere; nobody calls it untested, pending or [proto] any more."""
    findings = _doc(FINDINGS)
    decisions = _doc(DECISIONS)
    protocol = _doc(PROTOCOL)
    assert "H.264 + AAC, H.264 + AC-3 and H.264 + MP3" in decisions
    assert "H.264 + AAC, H.264 + AC-3 and H.264 + MP3" in protocol
    assert "H.264 + AAC, H.264 + AC-3 and H.264 + MP3" in findings
    for name, text in (("findings", findings), ("decisions", decisions), ("protocol", protocol)):
        for m in re.finditer(
            r"(?i)mp3[^.;|\n]{0,40}(?:mkv|matroska)|(?:mkv|matroska)[^.;|\n]{0,40}mp3", text
        ):
            window = text[max(0, m.start() - 80) : m.end() + 80].lower()
            for bad in ("untested", "not tested", "pending", "[proto]"):
                assert bad not in window, (name, bad, window)


def test_ufw_note_claims_no_scope() -> None:
    """The 8010 rule is the user's (VLC); its scope is unverified everywhere."""
    for path in (FINDINGS, DECISIONS, PROTOCOL):
        text = _doc(path)
        assert "VLC" in text
        assert "unverified" in text
    findings = _doc(FINDINGS)
    assert "presumably" in findings


def test_limit_files_has_twelve_unique_clips_in_the_fixture_matrix() -> None:
    from script_modules import load_script as _load

    mf = _load("make_fixtures")
    built = {f.name for f in mf.fixture_specs()}
    names = [rel for rel, _ in sc.LIMIT_FILES]
    assert len(names) == 12 and len(set(names)) == 12
    assert {Path(n).name for n in names if "/" not in n} <= built
    assert [n for n in names if "mp3" in n] == ["audio_mp3_stereo.mp4", "container_mkv_mp3.mkv"]
    # `--only mp3` picks both MP3 clips, `--only mp3.mkv` just one
    assert len([n for n in names if "mp3" in n]) == 2
    assert [n for n in names if "mp3.mkv" in n] == ["container_mkv_mp3.mkv"]


# ============================================================================================
# From test_spike_cast_recheck.py
# Tester re-check (M0.3 fix round 1): sanitiser attacks round 2 and committed-artefact checks.
#
# Pure; nothing here needs a Chromecast. Only made-up identifiers (192.168.7.x, 0a1b2c3d) appear.
# ============================================================================================


UUID = "0a1b2c3d-1111-4222-8333-444455556666"


def _recheck_log(name: str, extra: str = "", host: str = "192.168.7.21") -> str:
    device = {
        "friendly_name": name,
        "host": host,
        "port": 8009,
        "model": "Chromecast",
        "uuid": UUID,
    }
    return (
        "+ 8s device "
        + json.dumps(device, separators=(",", ":"))
        + '\n+ 8s server {"bind":"192.168.7.9","port":8010}\n'
        + extra
    )


def _no_leak(out: str, *needles: str) -> None:
    for needle in needles:
        assert needle not in out, (needle, out)


# ---- sanitiser: structured vs free text, quotes, unicode, ids -------------------------------


@pytest.mark.parametrize("name", ['Jo "J" O\'Brien', "Café Ünï", "Küche & Bad", "A\\B C"])
def test_awkward_names_removed_from_structured_and_free_text(name: str) -> None:
    free = name  # free text carries the decoded form
    escaped = json.dumps(name)[1:-1]
    out = sc.sanitize_log_text(
        _recheck_log(name, f'+ 9s other {{"x":"{escaped}"}}\n[{free}(192.168.7.21)]\n')
    )
    _no_leak(out, name, escaped, "192.168.7")
    assert sc.sanitize_log_text(out) == out


def test_second_device_name_and_ip_removed() -> None:
    extra = (
        '+ 9s device {"friendly_name":"Garage Hub","host":"10.0.0.8"}\n+ 9s y Garage Hub 10.0.0.8\n'
    )
    out = sc.sanitize_log_text(_recheck_log("Kitchen TV", extra))
    _no_leak(out, "Garage", "Kitchen", "10.0.0.8")


def test_substring_of_other_word_not_replaced_but_exact_word_is() -> None:
    out = sc.sanitize_log_text(
        _recheck_log("Bedroom", '+ 9s x "Bedrooms" "xBedroom" Bedroom-TV Bedroom\n')
    )
    assert '"Bedrooms"' in out and '"xBedroom"' in out
    assert "Bedroom-TV" not in out and "<device-name>-TV" in out
    assert out.rstrip().endswith("<device-name>")


@pytest.mark.parametrize("name", ["8010", "1", "192", "a", "TV", "name", "host", "fn", "ip"])
def test_short_numeric_and_key_like_names_never_corrupt_ids_or_keys(name: str) -> None:
    extra = '+ 9s http {"port":8010,"ip":"192.168.7.21","host":"192.168.7.21","name":"s720.mp4"}\n'
    out = sc.sanitize_log_text(_recheck_log(name, extra))
    assert '"port":8010' in out and '"port":8009' in out
    assert "192.168" not in out and "0a1b2c3d" not in out
    assert '"name":"s720.mp4"' in out or name == "name"
    assert '"host"' in out and '"friendly_name":"<device-name>"' in out
    assert "<device-ip>" in out and "<uuid>" in out
    assert sc.sanitize_log_text(out) == out


@pytest.mark.parametrize(
    ("raw", "must_go"),
    [
        ("AA:BB:CC:DD:EE:FF", "AA:BB"),
        ("aa:bb:cc:dd:ee:ff", "aa:bb"),
        (UUID.upper(), "0A1B2C3D"),
        (UUID, "0a1b2c3d"),
        ("2001:0db8:0000:0000:0000:ff00:0042:8329", "2001"),
        ("fe80::1ff:fe23:4567:890a", "fe80"),
        ("FE80::1FF:FE23:4567:890A%wlan0", "FE80"),
        ("192.168.7.99", "192.168.7.99"),
        ("172.16.0.1", "172.16.0.1"),
        ("10.9.8.7", "10.9.8.7"),
    ],
)
def test_identifier_forms_removed(raw: str, must_go: str) -> None:
    out = sc.sanitize_log_text(
        _recheck_log("Kitchen TV", f'+ 9s x {{"v":"{raw}"}} and bare {raw} end\n')
    )
    _no_leak(out, must_go)


def test_documented_limits_are_the_only_unhandled_forms() -> None:
    """Pin the documented limits so a change is noticed: compressed global IPv6 and hyphen-less
    uuids are not recognised (the spike never logs them)."""
    out = sc.sanitize_log_text(
        _recheck_log(
            "Kitchen TV", '+ 9s x {"a":"2001:db8::1","b":"0a1b2c3d111122223333444455556666"}\n'
        )
    )
    assert "2001:db8::1" in out and "0a1b2c3d111122223333444455556666" in out


def test_public_ip_and_loopback_and_version_numbers_survive() -> None:
    extra = '+ 9s x {"dns":"8.8.8.8","lo":"127.0.0.1","ver":"1.36.157768","ct":192.168}\n'
    out = sc.sanitize_log_text(_recheck_log("Kitchen TV", extra))
    assert "8.8.8.8" in out and "127.0.0.1" in out and "1.36.157768" in out


_NAMES = st.text(
    alphabet=st.characters(blacklist_categories=("Cs", "Cc"), max_codepoint=0x2FF),
    min_size=0,
    max_size=14,
)


@settings(max_examples=300, deadline=None)
@given(name=_NAMES, tail=st.text(max_size=60))
def test_sanitizer_is_idempotent_and_total_for_any_name(name: str, tail: str) -> None:
    text = _recheck_log(name, "+ 9s free " + tail.replace("\n", " ") + "\n")
    once = sc.sanitize_log_text(text)
    assert sc.sanitize_log_text(once) == once
    assert "192.168.7" not in once and "0a1b2c3d" not in once


@settings(max_examples=200, deadline=None)
@given(
    name=st.text(alphabet="abcdefghijklmnop ÄÖ-_", min_size=6, max_size=16).filter(
        lambda s: s.strip() == s
    )
)
def test_distinctive_name_never_survives_anywhere(name: str) -> None:
    out = sc.sanitize_log_text(
        _recheck_log(name, f"+ 9s free about {name} and ({name}) and [{name}]\n")
    )
    assert name not in out


# ---- limits.log / findings consistency ---------------------------------------------------


def _limits_rows(text: str) -> list[list[object]]:
    for line in text.splitlines():
        if " limits_table " in line:
            return json.loads(line.split(" limits_table ", 1)[1])["rows"]
    raise AssertionError("no limits_table record")


@pytest.mark.skipif(not LOG_DIR.exists(), reason="spike logs not present")
def test_limits_log_holds_the_full_eleven_clip_matrix() -> None:
    text = (LOG_DIR / "limits.log").read_text(encoding="utf-8")
    observed = [
        json.loads(ln.split(" observed ", 1)[1]) for ln in text.splitlines() if " observed " in ln
    ]
    assert len(observed) == 11 and len({o["name"] for o in observed}) == 11
    rows = _limits_rows(text)
    assert [r[0] for r in rows] == [o["name"] for o in observed]
    verdicts = {r[0]: r[2] for r in rows}
    for name in ("video_hevc_8bit.mp4", "video_vp9.webm"):
        obs = next(o for o in observed if o["name"] == name)
        assert obs["error_codes"] == [104] and verdicts[name] == "IDLE(ERROR)"
    assert verdicts["container_ts.ts"] == "IDLE(ERROR)"
    ok = [n for n, v in verdicts.items() if v == "PLAYING"]
    assert len(ok) == 8
    assert not any(v == "PLAYING_NOT_ADVANCING" for v in verdicts.values())
    for o in observed:
        if o["verdict"] == "PLAYING":
            assert o["advanced"] and o["times"][-1] > o["times"][0]


@pytest.mark.skipif(not FINDINGS.exists(), reason="findings not present")
def test_findings_matrix_matches_limits_log() -> None:
    text = _doc(FINDINGS)
    section = text.split("## 8.", 1)[1].split("## 9.", 1)[0]
    table = [ln for ln in section.splitlines() if ln.startswith("| ") and "---" not in ln][1:]
    clips = [ln for ln in table if "not run" not in ln]
    assert len(clips) == 11
    ok_rows = [ln for ln in clips if ln.split("|")[2].strip().startswith("OK")]
    err_rows = [
        ln for ln in clips if "ERROR" in ln.split("|")[2] or "LOAD_FAILED" in ln.split("|")[2]
    ]
    assert (len(ok_rows), len(err_rows)) == (8, 3)


# ---- artefacts ----------------------------------------------------------------------------


def test_no_empty_sanitize_logs_artifact() -> None:
    assert not (LOG_DIR / "sanitize-logs.log").exists()


def test_sanitize_logs_and_prepare_write_no_log_file(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "spike_cast.py"
    san = subprocess.run(
        [sys.executable, str(script), "--log-dir", str(tmp_path), "sanitize-logs"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert san.returncode == 0
    assert list(tmp_path.iterdir()) == []


_PRIVATE_IP = re.compile(
    r"(?<![\d.])(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.])"
)


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_RE = re.compile(rf"\b{_UUID}\b")
# a Claude session id in a scratchpad or tasks path (/tmp/claude-<uid>/<project>/<session>/...)
_CLAUDE_SCRATCH_RE = re.compile(rf"/claude-\d+/[^/\s]+/{_UUID}/(?:scratchpad|tasks)\b")


def _full_uuids(text: str) -> list[str]:
    """Full UUIDs in ``text``, except a Claude session id inside its scratchpad/tasks path."""
    return _UUID_RE.findall(_CLAUDE_SCRATCH_RE.sub("", text))


def test_full_uuid_check_skips_only_a_claude_scratch_path() -> None:
    sid = "9f8e7d6c" + "-1234-4abc-8def-0123456789ab"  # split: the docs scan reads this file
    assert _full_uuids(f"/root-dir/claude-1000/-proj-X/{sid}/scratchpad/dev/run.py") == []
    assert _full_uuids(f"/root-dir/claude-1000/-proj-X/{sid}/tasks/a.output") == []
    assert _full_uuids(f"device uuid {sid} here") == [sid]
    assert _full_uuids(f"/root-dir/claude-1000/-proj-X/{sid}/other/x") == [sid]
    assert _full_uuids(f"/root-dir/x/{sid}/scratchpad") == [sid]
    assert _full_uuids(f"/root-dir/claude-1000/-p/{sid}/scratchpad and {sid}") == [sid]


def test_full_uuid_check_still_reports_a_device_style_uuid_near_a_scratch_path() -> None:
    """M6.15 tester (fix round 1): only the session segment is skipped, nothing next to it."""
    sid = "9f8e7d6c" + "-1234-4abc-8def-0123456789ab"  # split: the docs scan reads this file
    dev = "aabbccdd" + "-1111-2222-3333-444455556666"
    root = "/root-dir/claude-1000/-proj-X"
    assert _full_uuids(f"{root}/{sid}/tasks/{dev}.output") == [dev]  # a file name inside
    assert _full_uuids(f"{root}/{sid}/scratchpad/{dev}/x") == [dev]
    assert _full_uuids(f"{root}/{sid}/scratchpads/x") == [sid]  # not the scratchpad directory
    assert _full_uuids(f"claude-1000/-proj-X/{sid}/scratchpad") == [sid]  # no leading slash
    assert _full_uuids(f"{root}/{sid}/scratchpad\nuuid {dev.upper()}") == [dev.upper()]


def test_docs_and_skills_contain_no_real_lan_ip_or_full_uuid() -> None:
    # 192.168.1.77, 10.1.2.3: made-up test addresses from handoff 377 (user decision 2026-11-23,
    # M8.9 D1)
    allowed_ip = re.compile(r"192\.168\.7\.\d+|192\.168\.1\.5\b|192\.168\.1\.77|10\.1\.2\.3")
    for other in (
        "192.168.1.7",
        "192.168.1.78",
        "192.168.1.177",
        "192.168.0.77",
        "10.0.1.77",
        "10.1.2.30",
    ):
        assert not allowed_ip.fullmatch(other), other  # the guard stays strict
    # M11.16: committed handoffs (385, 406) and the plan quote the made-up near-miss above;
    # earlier handoffs are never edited, so this exact value is allowed under docs/ only.
    # Handoffs 418 and 431 quote the made-up address 10.0.0.5 (user decision 2026-11-29).
    near_miss_quotes = {"10.1.2.30", "10.0.0.5"}
    roots = [ROOT / "docs", ROOT / ".claude", ROOT / "scripts", ROOT / "tests"]
    for base in roots:
        for path in base.rglob("*"):
            if (
                not path.is_file()
                or "__pycache__" in path.parts
                or "media" in path.relative_to(ROOT).parts[:2]
            ):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            rel = path.relative_to(ROOT).as_posix()
            for m in _PRIVATE_IP.finditer(text):
                assert (
                    allowed_ip.fullmatch(m.group(0))
                    or (rel.startswith("docs/") and m.group(0) in near_miss_quotes)
                    or path.name.startswith(("test_spike_cast", "test_logging"))
                ), (rel, m.group(0))
            for found in _full_uuids(text):
                assert found.lower().startswith(("0a1b2c3d", "00000000", "12345678")), (
                    path.relative_to(ROOT),
                    found,
                )


# ============================================================================================
# From test_m24_device_round.py
# M2.4 device round: the ``vtranscode`` helpers of ``scripts/spike_cast.py`` and the
# "ffmpeg without libzimg" check (a PATH-style shim that has no ``zscale`` filter).
#
# The device runs themselves are manual (``spike_cast.py vtranscode --matrix``).
# ============================================================================================


MEDIA = Path(__file__).resolve().parent / "media"
REAL_FFMPEG = shutil.which("ffmpeg")
HAVE_FFMPEG = REAL_FFMPEG is not None and shutil.which("ffprobe") is not None


def test_source_command_maps_one_video_one_audio_and_ends_with_the_output() -> None:
    case = sc.VT_CASES["hdr10"]
    argv = sc.vt_source_command("ffmpeg", case, Path("/x"))
    assert argv[argv.index("-i") + 1] == case.graph
    assert argv[argv.index("-map") : argv.index("-map") + 4] == ["-map", "0:v", "-map", "1:a"]
    assert argv[argv.index("-t") + 1] == "60"
    assert argv[-2:] == ["--", str(Path("/x") / case.source)]


def test_every_case_has_a_look_prompt_and_a_unique_source() -> None:
    sources = [case.source for case in sc.VT_CASES.values()]
    assert len(set(sources)) == len(sources)
    assert all(case.look and case.what for case in sc.VT_CASES.values())


def test_force_video_transcode_turns_a_remux_into_h264_and_keeps_a_video_plan() -> None:
    remux = PlayPlan(mode=PlayMode.REMUX, container="mp4", video_index=0, audio_index=1)
    forced = sc.force_video_transcode(remux)
    assert (forced.mode, forced.video_codec, forced.container) == (
        PlayMode.VIDEO_TRANSCODE,
        "h264",
        "mp4",
    )
    assert forced.reasons[-1] == "spike_forced"
    already = PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE,
        container="mp4",
        video_index=0,
        audio_index=1,
        video_codec="h264",
    )
    assert sc.force_video_transcode(already) is already


def test_maxrate_override_changes_only_the_vbv_cap() -> None:
    base = LIBX264.args(VideoQuality.QUALITY, 41)
    over = sc.MaxrateX264(20).args(VideoQuality.QUALITY, 41)
    diff = [(a, b) for a, b in zip(base, over, strict=True) if a != b]
    assert diff == [("15M", "20M"), ("30M", "40M")]
    assert sc.MaxrateX264(2.5).args(VideoQuality.FAST, 41)[7:10] == ["2.5M", "-bufsize", "5M"]


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        # stale PLAYING at the old position, BUFFERING, then PLAYING at the target
        (
            [
                {"t": 10.0, "state": "PLAYING", "ct": 5.0, "idle": None},
                {"t": 10.2, "state": "BUFFERING", "ct": 35.0, "idle": None},
                {"t": 11.0, "state": "PLAYING", "ct": 34.2, "idle": None},
            ],
            {"to_playing_s": 1.0, "landed_ct": 34.2, "on_target": True, "buffering_statuses": 1},
        ),
        # never got back to PLAYING near the target
        (
            [{"t": 10.5, "state": "PLAYING", "ct": 1.0, "idle": None}],
            {"to_playing_s": None, "landed_ct": None, "on_target": False, "buffering_statuses": 0},
        ),
        # statuses before the seek do not count
        (
            [
                {"t": 9.0, "state": "PLAYING", "ct": 35.0, "idle": None},
                {"t": 12.0, "state": "IDLE", "ct": None, "idle": "ERROR"},
            ],
            {"to_playing_s": None, "on_target": False, "idle": ["ERROR"]},
        ),
    ],
)
def test_seek_outcome(statuses: list[dict[str, object]], expected: dict[str, object]) -> None:
    out = sc.seek_outcome(statuses, 10.0, 35.0)
    assert {k: out[k] for k in expected} == expected


def test_last_progress_returns_the_last_block_with_a_speed() -> None:
    text = (
        "out_time_us=1000000\nspeed=N/A\nprogress=continue\n"
        "out_time_us=2000000\nspeed=2.5x\nprogress=continue\n"
        "out_time_us=3000000\nspeed=N/A\nprogress=end\n"
    )
    last = sc.last_progress(text)
    assert last is not None and last.speed == 2.5
    assert sc.last_progress("") is None


def test_matrix_lines_parse_and_have_unique_log_names() -> None:
    runs = sc.vt_matrix()
    names = []
    for cmd, look in runs:
        args = sc.build_parser().parse_args(cmd.split())
        assert args.command == "vtranscode" and args.case in sc.VT_CASES and look
        names.append(args.log_name)
    assert len(set(names)) == len(names)
    assert {"motion", "hdr10", "interlaced", "hevc10", "p60"} <= {
        sc.build_parser().parse_args(c.split()).case for c, _ in runs
    }


def test_output_name_carries_the_overrides() -> None:
    args = sc.build_parser().parse_args(
        [
            "vtranscode",
            "--case",
            "p60",
            "--quality",
            "fast",
            "--keyframe-seconds",
            "8",
            "--maxrate",
            "4",
            "--growing",
        ]
    )
    assert sc.vt_output_name(args) == "vt_p60_fast_k8_m4_grow.mp4"


def test_matrix_needs_no_device(capsys: pytest.CaptureFixture[str]) -> None:
    assert sc.main(["vtranscode", "--matrix"]) == 0
    out = capsys.readouterr().out
    assert "LOOK:" in out and "vtranscode --case hdr10" in out


# ---- ffmpeg without libzimg -------------------------------------------------------------------


def _no_zimg_ffmpeg(tmp_path: Path) -> str:
    """An ffmpeg that behaves like a build without libzimg: real ffmpeg, but ``zscale`` unknown.

    The shim renames the filter so that real ffmpeg rejects it, and renames it back in stderr,
    so the exit code and the messages are ffmpeg's own ("No such filter: 'zscale'").
    """
    shim = tmp_path / "bin" / "ffmpeg"
    shim.parent.mkdir()
    shim.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys\n"
        "args = [a.replace('zscale=', 'zscale_absent=') for a in sys.argv[1:]]\n"
        f"p = subprocess.run([{REAL_FFMPEG!r}, *args], stderr=subprocess.PIPE)\n"
        "sys.stderr.buffer.write(p.stderr.replace(b'zscale_absent', b'zscale'))\n"
        "sys.exit(p.returncode)\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return str(shim)


async def _run(src: Path, ffmpeg: str, out_dir: Path) -> Path:
    profile = PROFILES["gen1_2"]
    info = await probe(src)
    chosen = decide(info, profile)
    return await video_transcode(
        src,
        chosen,
        ffmpeg=ffmpeg,
        out_dir=out_dir,
        audio_source_codec=planned_audio_codec(info, chosen),
        level=target_level(profile),
    )


@pytest.mark.skipif(not HAVE_FFMPEG or sys.platform == "win32", reason="needs ffmpeg, POSIX")
def test_hdr_job_on_ffmpeg_without_zscale_fails_with_the_filter_code(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src = MEDIA / "video_hdr10.mkv"
    if not src.exists():
        pytest.skip("run scripts/make_fixtures.py --only video")
    ffmpeg = _no_zimg_ffmpeg(tmp_path)
    out_dir = tmp_path / "out"
    with pytest.raises(TranscodeError) as caught:
        asyncio.run(_run(src, ffmpeg, out_dir))
    # M11.4: the M2.4 device round found the generic code here; a missing filter now has its own
    # code even though ffmpeg 6.1 also prints "Error opening output file".
    assert type(caught.value) is MissingFilterError
    assert caught.value.code == "transcode_filter_missing"
    assert str(caught.value) == "ffmpeg failed"
    assert list(out_dir.iterdir()) == []
    assert "zscale" not in str(caught.value)


@pytest.mark.skipif(not HAVE_FFMPEG or sys.platform == "win32", reason="needs ffmpeg, POSIX")
def test_sdr_job_on_ffmpeg_without_zscale_still_works(tmp_path: Path) -> None:
    src = MEDIA / "video_hevc_10bit.mp4"
    if not src.exists():
        pytest.skip("run scripts/make_fixtures.py --only video")
    out = asyncio.run(_run(src, _no_zimg_ffmpeg(tmp_path), tmp_path / "out"))
    assert out.is_file() and out.stat().st_size > 0


# ---- scenario smoke run with a fake device (catches harness bugs before a device session) ----


class _FakeServer:
    def __init__(self) -> None:
        self.entries: dict[str, object] = {}

    def add_file(self, name: str, path: Path, ctype: str) -> str:
        self.entries[name] = path
        return f"http://h/t/{name}"

    def add_growing(self, name: str, source: object, ctype: str) -> str:
        self.entries[name] = source
        return f"http://h/t/{name}"

    def requests_for(self, name: str, mark: int = 0) -> list[object]:
        return []


class _FakeMc:
    status = None

    def __init__(self) -> None:
        self.seeks: list[float] = []

    def seek(self, target: float, timeout: float = 0) -> None:
        self.seeks.append(target)

    def stop(self, timeout: float = 0) -> None:
        pass


class _TranscodeFakeSession:
    def __init__(self) -> None:
        self.rec = sc.Recorder()
        self.srv = _FakeServer()
        self.mc = _FakeMc()
        self.growing: list[object] = []

    def load(self, name: str, path: Path, ctype: str) -> tuple[int, str]:
        return self.play(self.srv.add_file(name, path, ctype), ctype, name=name)

    def play(self, url: str, ctype: str, *, name: str) -> tuple[int, str]:
        mark = self.rec.mark()
        self.rec.add("load", name=name)
        return mark, url

    def observe(self, name: str, mark: int, seconds: float) -> dict[str, object]:
        return {"reached_playing": True, "t_to_playing": 1.0, "verdict": "PLAYING",
                "times": [1.0, 3.0], "error_codes": [], "duration": 10.0}  # fmt: skip

    def poll_time(self) -> float:
        return 5.0


@pytest.mark.skipif(not HAVE_FFMPEG or sys.platform == "win32", reason="needs ffmpeg, POSIX")
@pytest.mark.parametrize("growing", [False, True])
def test_scenario_smoke_with_a_fake_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, growing: bool
) -> None:
    src = MEDIA / "video_hevc_10bit.mp4"
    if not src.exists():
        pytest.skip("run scripts/make_fixtures.py --only video")
    monkeypatch.setattr(sc, "VT_OUT", tmp_path / "vt")
    monkeypatch.setattr(sc, "vt_source", lambda ffmpeg, key: src)
    monkeypatch.setattr(sc, "VT_SECONDS", 10)
    argv = ["vtranscode", "--case", "hevc10", "--quality", "fast", "--seek-window", "0"]
    argv += ["--keyframe-seconds", "3", "--maxrate", "3", *(["--growing"] if growing else [])]
    args = sc.build_parser().parse_args(argv)
    s = _TranscodeFakeSession()
    sc.scenario_vtranscode(s, args)
    [result] = s.rec.since(0, "vt_result")
    assert result.data["verdict"] == "PLAYING"
    out = tmp_path / "vt" / ("vt_hevc10_fast_k3_m3" + ("_grow" if growing else "") + ".mp4")
    assert out.is_file()
    if growing:
        assert result.data["ffmpeg_rc"] == 0 and result.data["speed"]
        assert result.data["first_bytes_s"] is not None
    else:
        assert result.data["speed"] and result.data["avg_kbit_s"]
        assert s.mc.seeks == [35.0, 0.0]  # +30 s and -10 s from the (fake) clock at 5 s
        [facts] = s.rec.since(0, "vt_transcoded")
        assert facts.data["replan_mode"] == "direct"


# ============================================================================================
# From test_m25_device_round.py
# M2.5 device round: the ``growing5`` scenario of ``scripts/spike_cast.py`` against a fake device.
#
# The fake device fetches the product server's URL over loopback, so the harness plumbing (product
# ``MediaServer`` in a loop thread, ``start_growing``, ``add_growing``/``add_live``, abort, the
# live pipe's second request) runs for real with ffmpeg. The device runs are manual.
# ============================================================================================


growing5_needs = pytest.mark.skipif(
    not FFMPEG_ON_PATH or sys.platform == "win32", reason="ffmpeg, POSIX"
)


def _growing5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *argv: str) -> _FakeSession:
    monkeypatch.setattr(sc, "SPIKE_MEDIA", tmp_path)
    monkeypatch.setattr(sc, "M25_OUT", tmp_path / "m25")
    monkeypatch.setattr(sc, "M21_SECONDS", 6)
    args = sc.build_parser().parse_args(["growing5", *argv])
    s = _FakeSession()
    sc.scenario_growing5(s, args)
    return s


def _first_record(s: _FakeSession, kind: str) -> dict[str, object]:
    found = [r.data for r in s.rec.since(0, kind)]
    assert found, kind
    return found[0]


@growing5_needs
def test_clock_rate() -> None:
    assert sc.clock_rate([1.0, 3.0, 5.0]) == 1.0
    assert sc.clock_rate([0.0, 0.0]) == 0.0
    assert sc.clock_rate([1.0]) is None


@growing5_needs
@pytest.mark.parametrize("source", ["aac", "tsaac"])
def test_start_serves_the_growing_file_with_delay_moov(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    s = _growing5(tmp_path, monkeypatch, "--case", "start", "--source", source, "--producer", "x3")
    started = _first_record(s, "growing_started")
    assert started["live"] is False and started["delay_moov"] is True
    result = _first_record(s, "m25_result")
    assert result["verdict"] == "PLAYING" and result["spawn_to_playing_s"] is not None
    assert s.device.got > 0
    assert not list((tmp_path / "m25").glob("*.mp4"))  # the job was stopped: file deleted


@growing5_needs
@pytest.mark.parametrize("how", ["stop", "kill"])
def test_abort_cuts_the_body_and_a_reload_plays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    s = _growing5(
        tmp_path, monkeypatch, "--case", "abort", "--how", how, "--after", "2", "--reload"
    )
    first_device_end = _first_record(s, "abort_result")
    assert first_device_end["done_error"] == "TranscodeError"
    methods = {r.data["id"]: r.data["method"] for r in s.rec.since(0, "http_in")}
    gets = [r.data for r in s.rec.since(0, "http") if methods[r.data["id"]] == "GET"]
    [cut, reload_] = gets[:2]
    assert cut["status"] == 200 and cut["closed"] is True  # aborted, never ended cleanly
    assert s.device.ended not in (None, "clean")
    labels = [r.data["label"] for r in s.rec.since(0, "m25_result")]
    assert labels == ["abort", "reload"]
    assert reload_["name"] != cut["name"]


@growing5_needs
def test_live_fallback_streams_and_a_second_get_is_410(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _growing5(tmp_path, monkeypatch, "--case", "live", "--after", "0", "--seconds", "0")
    assert _first_record(s, "growing_started")["live"] is True
    assert s.device.second == 410
    assert _first_record(s, "live_second_request")["requests"]
    assert s.device.got > 0


# ============================================================================================
# From test_m26_device_round.py
# M2.6 device round: the ``seek6`` scenario of ``scripts/spike_cast.py`` against a fake device.
#
# Reuses the fake device of the M2.5 round test: it fetches the product server's URL over loopback,
# so ``RestartingStream`` (real ffmpeg, real ``MediaServer``) runs for real. The device runs are
# manual.
# ============================================================================================


seek6_needs = pytest.mark.skipif(not FFMPEG_ON_PATH, reason="ffmpeg")


def _seek6(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *argv: str) -> _FakeSession:
    monkeypatch.setattr(sc, "SPIKE_MEDIA", tmp_path)
    monkeypatch.setattr(sc, "M26_OUT", tmp_path / "m26")
    monkeypatch.setattr(sc, "M21_SECONDS", 12)
    args = sc.build_parser().parse_args(["seek6", *argv, "--producer", "x3", "--after", "0"])
    s = _FakeSession()
    sc.scenario_seek6(s, args)
    return s


def _only_record(s: _FakeSession, kind: str) -> dict[str, object]:
    [found] = [r.data for r in s.rec.since(0, kind)]
    return found


@seek6_needs
@pytest.mark.parametrize("source", ["aac", "avimp3"])
def test_seek_restarts_with_a_new_url_and_no_seek_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    s = _seek6(tmp_path, monkeypatch, "--case", "seek", "--source", source, "--target", "6")
    restarted = _only_record(s, "m26_restarted")
    assert restarted["offset"] == 6.0 and restarted["first_job_stopped"] is True
    assert restarted["ffmpeg_alive"] == 1 and restarted["loads_for_the_seeks"] == 1
    assert "delay_moov" in str(restarted["movflags"])  # D1: also for the MP3 copy
    assert restarted["keyframe_before_target"] == (6.0 if source == "aac" else 0.0)
    result = _only_record(s, "m26_result")
    assert result["seek_messages_sent"] == 0 and len(result["requested"]) == 2  # type: ignore[arg-type]
    assert _only_record(s, "m26_cleanup") == {"ffmpeg_alive": 0, "out_files": 0}


@seek6_needs
def test_rapid_seeks_leave_one_job_and_load_the_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _seek6(tmp_path, monkeypatch, "--case", "rapid", "--targets", "2", "4", "6", "8")
    restarted = _only_record(s, "m26_restarted")
    assert restarted["offset"] == 8.0 and restarted["ffmpeg_alive"] == 1
    assert restarted["out_files"] == 1
    assert _only_record(s, "m26_result")["seek_messages_sent"] == 0
    assert _only_record(s, "m26_cleanup") == {"ffmpeg_alive": 0, "out_files": 0}
