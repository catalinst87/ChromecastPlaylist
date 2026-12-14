"""Unit tests for scripts/make_fixtures.py (no ffmpeg needed except the `slow` tests)."""

import itertools
import os
import shutil
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

import pysubs2
import pytest

from script_modules import ROOT, load_script

mf = load_script("make_fixtures")

ALL_ENCODERS = frozenset(
    {
        "libx264", "libx265", "libvpx", "libvpx-vp9", "libsvtav1", "aac", "ac3", "eac3", "dca",
        "flac", "libopus", "libmp3lame", "libvorbis", "mpeg2video", "mp2",
    }
)  # fmt: skip


def specs(encoders: frozenset[str] | None = ALL_ENCODERS):
    return mf.fixture_specs(encoders)


def by_name(encoders: frozenset[str] | None = ALL_ENCODERS):
    return {f.name: f for f in specs(encoders)}


# ---- matrix coverage (what the plan asks for) ----


@pytest.mark.parametrize(
    "name",
    [
        "video_h264_8bit_l40.mp4", "video_h264_8bit_l41.mp4", "video_h264_8bit_l42.mp4",
        "video_h264_8bit_l51.mp4", "video_h264_10bit.mp4", "video_hevc_8bit.mp4",
        "video_hevc_10bit.mp4", "video_vp9.webm", "video_av1.mp4", "video_mpeg2.mpg",
        "video_h264_interlaced.mp4", "video_hdr10.mkv",
        "audio_aac_stereo.mp4", "audio_ac3_stereo.mkv", "audio_eac3_stereo.mkv",
        "audio_dts_stereo.mkv", "audio_flac_stereo.mkv", "audio_opus_stereo.mkv",
        "audio_mp3_stereo.mp4", "audio_aac_mono.mp4", "audio_aac_51.mp4", "audio_ac3_51.mkv",
        "container_mp4_faststart.mp4", "container_mp4_moov_end.mp4", "container_mkv.mkv",
        "container_avi.avi", "container_webm.webm", "container_ts.ts", "container_mkv_mp3.mkv",
        "sub_srt.mkv", "sub_ass.mkv", "sub_mov_text.mp4", "sub_pgs.mkv", "sub_multi_lang.mkv",
        "sub_forced.mkv", "ext_sub.mp4", "ext_sub.srt", "ext_sub.en.srt", "ext_sub.fr.srt",
        "ext_sub.es.forced.srt",
    ],
)  # fmt: skip
def test_matrix_contains_planned_fixture(name: str) -> None:
    assert name in by_name()


def test_names_unique_and_stems_unique_for_probed_files() -> None:
    names = [f.name for f in specs()]
    assert len(names) == len(set(names))
    stems = [Path(f.name).stem for f in specs() if f.probe]
    assert len(stems) == len(set(stems)), "ffprobe snapshots are named by stem"


def test_dependencies_come_before_dependents() -> None:
    seen: set[str] = set()
    for f in specs():
        assert set(f.depends) <= seen, f"{f.name} built before its sources"
        seen.add(f.name)


def test_every_charset_variant_is_a_fixture() -> None:
    names = by_name()
    for tag, _codec, _lang, _nl in mf.CHARSET_VARIANTS:
        assert f"subs/charset_{tag}.srt" in names
    assert len(mf.CHARSET_VARIANTS) >= 8


def test_webstream_fixtures_and_writers() -> None:
    names = by_name()
    for expected in (
        "webstream/main/v_high.m3u8",
        "webstream/main/v_low.m3u8",
        "webstream/main/master.m3u8",
        "webstream/ad/stream.m3u8",
        "webstream/ad/master.m3u8",
        "webstream/drm/master.m3u8",
        "webstream/plain.mp4",
        "webstream/preview.mp4",
        "webstream/subs_en.vtt",
        "webstream/thumbs.vtt",
        "webstream/poster_portrait.png",
        "webstream/poster_wide.png",
        "webstream/favicon.png",
    ):
        assert expected in names
        assert not names[expected].probe
    assert "#xywh=" in mf.thumbs_vtt_text()
    assert mf.vtt_text("en").startswith("WEBVTT")
    png = mf.png_bytes(64, 96, (10, 20, 30))
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", png[16:24]) == (64, 96)


def test_probe_property() -> None:
    names = by_name()
    assert names["video_hdr10.mkv"].probe
    assert not names["ext_sub.srt"].probe
    assert not names["src/en.sup"].probe
    assert not names["subs/charset_cp1251.srt"].probe


def test_only_media_files_use_ffmpeg_and_only_text_is_written() -> None:
    for f in specs():
        assert f.kind in {"ffmpeg", "write"}
        if f.kind == "write":
            assert f.writer is not None
            assert not f.probe


# ---- commands ----


def test_build_command_golden_h264_level_41(tmp_path: Path) -> None:
    f = by_name()["video_h264_8bit_l41.mp4"]
    cmd = mf.build_command(f, tmp_path, 10, "ffmpeg")
    assert cmd == [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=10",
        "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=48000:duration=10,pan=stereo|FL=c0|FR=c0",
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-level:v", "4.1",
        "-pix_fmt", "yuv420p", "-g", "48",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        "-t", "10", str(tmp_path / "video_h264_8bit_l41.partial.mp4"),
    ]  # fmt: skip


def test_commands_never_use_a_shell_string(tmp_path: Path) -> None:
    for f in specs():
        if f.kind != "ffmpeg":
            continue
        cmd = mf.build_command(f, tmp_path)
        assert all(isinstance(a, str) for a in cmd)
        assert cmd[-1].endswith(f".partial{Path(f.name).suffix}")
        # exactly one video and one audio from the lavfi sources are mapped
        assert cmd.count("-map") >= 2
        assert cmd[cmd.index("-map") + 1] == "0:v"


@pytest.mark.parametrize(
    ("name", "layout_pan"),
    [
        ("audio_aac_mono.mp4", "pan=mono|c0=c0"),
        ("audio_flac_51.mkv", "pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0"),
        ("audio_opus_stereo.mkv", "pan=stereo|FL=c0|FR=c0"),
    ],
)
def test_audio_layouts_in_source(tmp_path: Path, name: str, layout_pan: str) -> None:
    cmd = mf.build_command(by_name()[name], tmp_path)
    assert any(a.endswith(layout_pan) for a in cmd)


def test_subtitle_inputs_are_absolute_and_follow_the_media_inputs(tmp_path: Path) -> None:
    cmd = mf.build_command(by_name()["sub_multi_lang.mkv"], tmp_path)
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs[0].startswith("testsrc2") and inputs[1].startswith("sine")
    assert inputs[2:] == [str(tmp_path / "src" / f"{lang}.srt") for lang in ("en", "fr", "es")]
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
    assert maps == ["0:v", "1:a", "2", "3", "4"]


def test_forced_and_default_dispositions(tmp_path: Path) -> None:
    cmd = mf.build_command(by_name()["sub_forced.mkv"], tmp_path)
    pairs = {cmd[i]: cmd[i + 1] for i, a in enumerate(cmd) if a.startswith("-disposition:s:")}
    assert pairs == {
        "-disposition:s:0": "default", "-disposition:s:1": "forced", "-disposition:s:2": "0",
    }  # fmt: skip


def test_languages_are_iso_639_2(tmp_path: Path) -> None:
    cmd = mf.build_command(by_name()["sub_multi_lang.mkv"], tmp_path)
    langs = [a for a in cmd if a.startswith("language=")]
    assert langs == ["language=eng", "language=fre", "language=spa"]


def test_mov_text_subtitle_codec(tmp_path: Path) -> None:
    cmd = mf.build_command(by_name()["sub_mov_text.mp4"], tmp_path)
    assert cmd[cmd.index("-c:s") + 1] == "mov_text"
    cmd = mf.build_command(by_name()["sub_pgs.mkv"], tmp_path)
    assert cmd[cmd.index("-c:s") + 1] == "copy"


def test_write_fixture_has_no_command(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not an ffmpeg fixture"):
        mf.build_command(by_name()["ext_sub.srt"], tmp_path)


def test_partial_path_keeps_extension() -> None:
    assert mf.partial_path(Path("/x/a.b.mkv")) == Path("/x/a.b.partial.mkv")


@pytest.mark.parametrize(
    ("encoders", "expected"),
    [
        (frozenset({"libsvtav1", "libaom-av1"}), "libsvtav1"),
        (frozenset({"libaom-av1", "librav1e"}), "libaom-av1"),
        (frozenset({"librav1e"}), "librav1e"),
        (frozenset(), "libsvtav1"),
    ],
)
def test_av1_encoder_selection(encoders: frozenset[str], expected: str) -> None:
    f = by_name(encoders)["video_av1.mp4"]
    assert expected in f.needs
    assert expected in f.output_args


def test_parse_encoders() -> None:
    text = (
        "Encoders:\n V..... = Video\n ------\n"
        " V....D libx264              libx264 H.264 / AVC\n"
        " A....D aac                  AAC (Advanced Audio Coding)\n"
        " S..... mov_text             3GPP Timed Text subtitle\n"
    )
    assert mf.parse_encoders(text) == {"libx264", "aac", "mov_text"}
    assert mf.parse_encoders("") == frozenset()


# ---- skipping and building (subprocess mocked) ----


def _no_subprocess(*_a: object, **_k: object) -> None:
    raise AssertionError("ffmpeg must not run")


def test_missing_encoder_is_skipped_with_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mf.subprocess, "run", _no_subprocess)
    f = by_name()["video_hevc_8bit.mp4"]
    r = mf.build_fixture(
        f, tmp_path, duration=10, force=False, ffmpeg="ffmpeg", encoders=frozenset({"aac"})
    )
    assert r.status == "unavailable"
    assert "libx265" in r.message and "no encoder" in r.message
    assert not list(tmp_path.iterdir())


def test_missing_source_file_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mf.subprocess, "run", _no_subprocess)
    r = mf.build_fixture(
        by_name()["sub_srt.mkv"], tmp_path, duration=10, force=False, ffmpeg="ffmpeg",
        encoders=ALL_ENCODERS,
    )  # fmt: skip
    assert r.status == "unavailable"
    assert "src/en.srt" in r.message


def test_existing_file_is_kept_unless_forced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = by_name()["container_mkv.mkv"]
    (tmp_path / f.name).write_bytes(b"old")
    monkeypatch.setattr(mf.subprocess, "run", _no_subprocess)
    r = mf.build_fixture(
        f, tmp_path, duration=10, force=False, ffmpeg="ffmpeg", encoders=ALL_ENCODERS
    )
    assert r.status == "exists"
    assert (tmp_path / f.name).read_bytes() == b"old"


def test_empty_existing_file_is_rebuilt(tmp_path: Path) -> None:
    f = by_name()["ext_sub.srt"]
    (tmp_path / f.name).write_bytes(b"")
    r = mf.build_fixture(
        f, tmp_path, duration=10, force=False, ffmpeg="ffmpeg", encoders=ALL_ENCODERS
    )
    assert r.status == "built"
    assert (tmp_path / f.name).stat().st_size > 0


def test_failed_ffmpeg_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = by_name()["container_mkv.mkv"]

    def fake_run(cmd: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[-1]).write_bytes(b"junk")
        return subprocess.CompletedProcess(cmd, 1, "", "line1\nline2\nboom")

    monkeypatch.setattr(mf.subprocess, "run", fake_run)
    r = mf.build_fixture(
        f, tmp_path, duration=10, force=True, ffmpeg="ffmpeg", encoders=ALL_ENCODERS
    )
    assert r.status == "failed" and "boom" in r.message
    assert not list(tmp_path.iterdir())


def test_timeout_is_reported_as_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **_k: object) -> None:
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(mf.subprocess, "run", fake_run)
    r = mf.build_fixture(
        by_name()["container_mkv.mkv"], tmp_path, duration=10, force=True, ffmpeg="ffmpeg",
        encoders=ALL_ENCODERS,
    )  # fmt: skip
    assert r.status == "failed" and "timed out" in r.message


def test_keyboard_interrupt_removes_partial_and_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(cmd: list[str], **_k: object) -> None:
        Path(cmd[-1]).write_bytes(b"half")
        raise KeyboardInterrupt

    monkeypatch.setattr(mf.subprocess, "run", fake_run)
    with pytest.raises(KeyboardInterrupt):
        mf.build_fixture(
            by_name()["container_mkv.mkv"], tmp_path, duration=10, force=True, ffmpeg="ffmpeg",
            encoders=ALL_ENCODERS,
        )  # fmt: skip
    assert not list(tmp_path.iterdir())


def test_main_reports_interrupt_without_traceback_and_exits_130(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mf.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(mf, "list_encoders", lambda _ffmpeg: ALL_ENCODERS)

    def interrupt(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(mf, "build_fixture", interrupt)
    assert mf.main(["--out", str(tmp_path)]) == 130
    err = capsys.readouterr().err
    assert "interrupted" in err and "Traceback" not in err


def test_sigint_during_real_run_cleans_up_and_exits_130(tmp_path: Path) -> None:
    """End to end: a fake ffmpeg that hangs after creating its output; send SIGINT to the script."""
    import os
    import signal
    import sys
    import time

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    listing = "".join(f" VFS... {name} fake encoder\n" for name in sorted(ALL_ENCODERS))
    fake = bin_dir / "ffmpeg"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "if '-encoders' in sys.argv:\n"
        f"    sys.stdout.write({listing!r})\n"
        "    sys.exit(0)\n"
        "open(sys.argv[-1], 'wb').write(b'half')\n"
        "time.sleep(60)\n"
    )
    fake.chmod(0o755)
    out = tmp_path / "out"
    env = {**os.environ, "PATH": str(bin_dir)}
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "make_fixtures.py"), "--out", str(out),
         "--only", "container_mkv"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # bg job passes SIG_IGN
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not list(out.glob("*.partial.*")):
            time.sleep(0.05)
        assert list(out.glob("*.partial.*")), "fake ffmpeg never started"
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 130, (stdout, stderr)
    assert "Traceback" not in stderr and "interrupted" in stderr
    assert not list(out.glob("*.partial.*"))


def test_sigint_during_encoder_listing_exits_130(tmp_path: Path) -> None:
    """D5, end to end and deterministic: the fake ffmpeg hangs on ``-encoders`` after writing a
    marker file; the SIGINT is sent only once the marker exists."""
    import os
    import signal
    import sys
    import time

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "listing-started"
    fake = bin_dir / "ffmpeg"
    fake.write_text(
        f"#!{sys.executable}\nimport time\nopen({str(marker)!r}, 'w').close()\ntime.sleep(60)\n"
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": str(bin_dir)}
    script = str(ROOT / "scripts" / "make_fixtures.py")
    proc = subprocess.Popen(
        [sys.executable, script, "--out", str(tmp_path / "out")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # bg job passes SIG_IGN
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.02)
        assert marker.exists(), "fake ffmpeg never started"
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 130, (stdout, stderr)
    assert "Traceback" not in stderr and "interrupted" in stderr


def test_success_renames_partial_to_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[-1]).write_bytes(b"media")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mf.subprocess, "run", fake_run)
    r = mf.build_fixture(
        by_name()["container_mkv.mkv"], tmp_path, duration=10, force=False, ffmpeg="ffmpeg",
        encoders=ALL_ENCODERS,
    )  # fmt: skip
    assert r.status == "built"
    assert [p.name for p in tmp_path.iterdir()] == ["container_mkv.mkv"]


def test_select_pulls_in_sources() -> None:
    chosen = [f.name for f in mf.select(specs(), ["sub_pgs"])]
    assert chosen == ["src/en.sup", "sub_pgs.mkv"]
    assert [f.name for f in mf.select(specs(), [])] == [f.name for f in specs()]
    assert mf.select(specs(), ["no-such-fixture"]) == []


def test_main_without_ffmpeg_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mf.shutil, "which", lambda _name: None)
    assert mf.main([]) == 2
    assert "ffmpeg not found" in capsys.readouterr().err


def test_main_skips_missing_codecs_and_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stripped-down ffmpeg: only the text-writing fixtures are built, the rest skipped."""
    monkeypatch.setattr(mf.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(mf, "list_encoders", lambda _ffmpeg: frozenset())
    monkeypatch.setattr(mf.subprocess, "run", _no_subprocess)
    assert mf.main(["--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "[unavailable] video_av1.mp4: local ffmpeg has no encoder: libsvtav1" in out
    assert "0 failed" in out
    assert (tmp_path / "ext_sub.fr.srt").exists()
    assert (tmp_path / "src" / "en.sup").exists()
    assert not (tmp_path / "video_av1.mp4").exists()


def test_main_list_marks_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mf.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(mf, "list_encoders", lambda _ffmpeg: ALL_ENCODERS - {"dca"})
    assert mf.main(["--list", "--only", "dts_51", "aac_51"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any("audio_dts_51.mkv" in ln and "SKIP (no dca)" in ln for ln in lines)
    assert any("audio_aac_51.mp4" in ln and " ok " in ln for ln in lines)


# ---- subtitle content ----


@pytest.mark.parametrize("lang", sorted(mf.CUES))
def test_srt_parses_with_pysubs2(lang: str) -> None:
    subs = pysubs2.SSAFile.from_string(mf.srt_text(lang), format_="srt")
    assert len(subs) == 5
    assert [e.text for e in subs] == list(mf.CUES[lang][2])
    assert subs[0].start == 500
    assert subs[0].end == 2000
    assert all(a.end <= b.start for a, b in itertools.pairwise(subs))


def test_srt_crlf_variant() -> None:
    text = mf.srt_text("fr", "\r\n")
    assert "\r\n" in text
    assert "\n" not in text.replace("\r\n", "")
    assert len(pysubs2.SSAFile.from_string(text, format_="srt")) == 5


def test_ass_parses_with_pysubs2_and_has_styles() -> None:
    subs = pysubs2.SSAFile.from_string(mf.ass_text("en"), format_="ass")
    assert len(subs) == 5
    assert {"Default", "Top"} <= set(subs.styles)
    assert {e.style for e in subs} == {"Default", "Top"}
    assert "\\N" in subs[0].text and "\\i1" in subs[0].text


def test_timestamps() -> None:
    assert mf._timestamp(3723.456, ",") == "01:02:03,456"
    assert mf._timestamp(0.0, ".") == "00:00:00.000"


@pytest.mark.parametrize(("tag", "codec", "lang", "newline"), mf.CHARSET_VARIANTS)
def test_charset_variant_round_trips(tag: str, codec: str, lang: str, newline: str) -> None:
    text = mf.srt_text(lang, newline)
    data = mf.encode_text(text, codec)
    if codec == "utf-16-be-bom":
        assert data[:2] == b"\xfe\xff"
        decoded = data.decode("utf-16")
    else:
        decoded = data.decode(codec)
    assert decoded.lstrip("﻿") == text
    assert newline in decoded


def test_non_utf8_variants_really_are_not_valid_utf8() -> None:
    for tag, codec, lang, newline in mf.CHARSET_VARIANTS:
        data = mf.encode_text(mf.srt_text(lang, newline), codec)
        is_utf8 = codec in {"utf-8", "utf-8-sig"}
        try:
            data.decode("utf-8")
            valid = True
        except UnicodeDecodeError:
            valid = False
        assert valid == is_utf8, tag


def test_utf8_bom_and_utf16_boms() -> None:
    assert mf.encode_text("a", "utf-8-sig").startswith(b"\xef\xbb\xbf")
    assert mf.encode_text("a", "utf-16").startswith((b"\xff\xfe", b"\xfe\xff"))
    assert mf.encode_text("a", "utf-16-be-bom") == b"\xfe\xff\x00a"


def test_charset_normalizer_detects_the_unicode_variants(tmp_path: Path) -> None:
    from charset_normalizer import from_bytes

    for tag, codec, lang, newline in mf.CHARSET_VARIANTS:
        if not tag.startswith(("utf8", "utf16")):
            continue
        best = from_bytes(mf.encode_text(mf.srt_text(lang, newline), codec)).best()
        assert best is not None
        assert best.encoding.startswith(("utf_8", "utf_16")), tag


# ---- PGS ----


def _decode_rle(rle: bytes, width: int, height: int) -> list[list[int]]:
    rows: list[list[int]] = []
    row: list[int] = []
    i = 0
    while i < len(rle):
        b = rle[i]
        if b != 0:
            row.append(b)
            i += 1
            continue
        flag = rle[i + 1]
        if flag == 0:  # end of line
            rows.append(row)
            row = []
            i += 2
        elif flag & 0xC0 == 0xC0:  # 14-bit run with colour
            n = ((flag & 0x3F) << 8) | rle[i + 2]
            row += [rle[i + 3]] * n
            i += 4
        else:
            raise AssertionError(f"unexpected RLE code {flag:#x}")
    assert len(rows) == height
    assert all(len(r) == width for r in rows)
    return rows


def test_pgs_stream_structure() -> None:
    data = mf.pgs_stream()
    segs = mf.parse_pgs_segments(data)
    kinds = [k for k, _pts, _size in segs]
    # 1 empty set at t=0, then show + clear for each of the five cues
    assert kinds.count(0x16) == 1 + 2 * 5
    assert kinds.count(0x80) == kinds.count(0x16)
    assert kinds.count(0x15) == 5  # object definitions only when shown
    assert kinds.count(0x14) == 5
    pts = [p for _k, p, _s in segs]
    assert pts == sorted(pts)
    assert pts[0] == 0.0
    shown = sorted({p for k, p, _s in segs if k == 0x15})
    assert shown == list(mf._CUE_START_S)
    # every display set is closed by an END segment
    sets = [k for k in kinds if k in (0x16, 0x80)]
    assert sets == [0x16, 0x80] * (len(sets) // 2)


def test_pgs_object_rle_decodes_to_the_rectangle() -> None:
    data = mf.pgs_stream((1.0,), 1.0)
    pos = 0
    found = False
    while pos < len(data):
        kind, size = data[pos + 10], struct.unpack(">H", data[pos + 11 : pos + 13])[0]
        payload = data[pos + 13 : pos + 13 + size]
        if kind == 0x15:
            found = True
            length = int.from_bytes(payload[4:7], "big")
            width, height = struct.unpack(">HH", payload[7:11])
            assert (width, height) == (mf._PGS_W, mf._PGS_H)
            assert length == len(payload) - 7
            rows = _decode_rle(payload[11:], width, height)
            assert {c for r in rows for c in r} == {mf._PGS_COLOR}
        pos += 13 + size
    assert found


def test_parse_pgs_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="bad PGS magic"):
        mf.parse_pgs_segments(b"XX" + b"\x00" * 20)
    with pytest.raises(ValueError, match="bad PGS magic"):
        mf.parse_pgs_segments(mf.pgs_stream() + b"x")
    assert mf.parse_pgs_segments(b"") == []


# ---- repository hygiene ----


def test_generated_media_is_git_ignored() -> None:
    lines = (ROOT / ".gitignore").read_text().splitlines()
    assert "tests/media/" in lines


def test_no_shell_true_in_scripts() -> None:
    for name in ("make_fixtures.py", "snapshot_ffprobe.py"):
        assert "shell=True" not in (ROOT / "scripts" / name).read_text()


# ---- real ffmpeg (slow) ----

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def top_level_atoms(path: Path) -> list[str]:
    atoms = []
    data = path.read_bytes()
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[pos : pos + 8])
        atoms.append(kind.decode("latin1"))
        if size == 1:
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
        if size == 0:
            break
        pos += size
    return atoms


@pytest.mark.slow
@needs_ffmpeg
def test_real_build_faststart_vs_moov_at_end(tmp_path: Path) -> None:
    rc = mf.main(["--out", str(tmp_path), "--duration", "1", "--only", "container_mp4"])
    assert rc == 0
    fast = top_level_atoms(tmp_path / "container_mp4_faststart.mp4")
    slow = top_level_atoms(tmp_path / "container_mp4_moov_end.mp4")
    assert fast.index("moov") < fast.index("mdat")
    assert slow.index("moov") > slow.index("mdat")


@pytest.mark.slow
@needs_ffmpeg
def test_real_build_pgs_and_forced_tracks(tmp_path: Path) -> None:
    snap = load_script("snapshot_ffprobe")
    ffprobe = shutil.which("ffprobe")
    assert ffprobe
    rc = mf.main(["--out", str(tmp_path), "--duration", "1", "--only", "sub_pgs", "sub_forced"])
    assert rc == 0
    pgs = snap.probe_file(ffprobe, tmp_path / "sub_pgs.mkv")
    subs = [s for s in pgs["streams"] if s["codec_type"] == "subtitle"]
    assert [s["codec_name"] for s in subs] == ["hdmv_pgs_subtitle"]
    forced = snap.probe_file(ffprobe, tmp_path / "sub_forced.mkv")
    flags = [
        (s["tags"]["language"], s["disposition"]["forced"], s["disposition"]["default"])
        for s in forced["streams"]
        if s["codec_type"] == "subtitle"
    ]
    assert flags == [("eng", 0, 1), ("eng", 1, 0), ("fre", 0, 0)]
    assert not list(tmp_path.glob("*.partial.*"))


@pytest.mark.parametrize("where", ["which", "fixture_specs", "select", "mkdir"])
def test_interrupt_anywhere_in_main_exits_130_without_traceback(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D6: Ctrl-C outside the narrow try blocks (start-up code in ``main``) is also clean."""

    def interrupt(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(mf.shutil, "which", lambda _n: "/usr/bin/ffmpeg")
    monkeypatch.setattr(mf, "list_encoders", lambda _ffmpeg: ALL_ENCODERS)
    if where == "which":
        monkeypatch.setattr(mf.shutil, "which", interrupt)
    elif where == "fixture_specs":
        monkeypatch.setattr(mf, "fixture_specs", interrupt)
    elif where == "select":
        monkeypatch.setattr(mf, "select", interrupt)
    else:
        monkeypatch.setattr(mf.Path, "mkdir", interrupt)
    try:
        rc = mf.main(["--out", str(tmp_path / "o")])
    except KeyboardInterrupt:
        pytest.fail("KeyboardInterrupt escaped main()")
    assert rc == 130
    err = capsys.readouterr().err
    assert "interrupted" in err and "Traceback" not in err


# ----------------------------------------------------------------------
# Tester checks for the M0.2 / M11.2 low-severity fix round (handoff 018).
#
# - real SIGINT delivery to the two fixture scripts (not a monkeypatched KeyboardInterrupt);
# - the D4 separator regex gives exactly the old regex's answers;
# - app-shaped ffmpeg/ffprobe argv: no directory survives, no non-path value changes;
# - ``_FLAG_OPTIONS`` against the local ffmpeg/ffprobe (value-less really means value-less).

snap = load_script("snapshot_ffprobe")


# ---------------------------------------------------------------- M0.2 D6: real SIGINT


def _sigint_at(module: object, attr: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``module.attr`` deliver a *real* SIGINT to this process instead of working."""

    def deliver(*_a: object, **_k: object) -> None:
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(1)  # the handler runs between bytecodes; never reached when it raises

    monkeypatch.setattr(module, attr, deliver)


@pytest.mark.parametrize("where", ["fixture_specs", "select", "list_encoders"])
def test_real_sigint_in_make_fixtures_main(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        pytest.skip("SIGINT handler replaced by the test runner")
    monkeypatch.setattr(mf.shutil, "which", lambda _n: "/usr/bin/ffmpeg")
    monkeypatch.setattr(mf, "list_encoders", lambda _f: frozenset({"libx264"}))
    _sigint_at(mf, where, monkeypatch)
    rc = None
    try:
        rc = mf.main(["--out", str(tmp_path / "o")])
    except KeyboardInterrupt:
        pytest.fail("KeyboardInterrupt escaped main()")
    assert rc == 130
    err = capsys.readouterr().err
    assert "Traceback" not in err and "interrupted" in err


@pytest.mark.parametrize("where", ["list_media", "probe_file"])
def test_real_sigint_in_snapshot_main(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        pytest.skip("SIGINT handler replaced by the test runner")
    media = tmp_path / "m"
    media.mkdir()
    (media / "a.mkv").write_bytes(b"x")
    monkeypatch.setattr(snap.shutil, "which", lambda _n: "/usr/bin/ffprobe")
    _sigint_at(snap, where, monkeypatch)
    rc = None
    try:
        rc = snap.main(["--media", str(media), "--out", str(tmp_path / "o")])
    except KeyboardInterrupt:
        pytest.fail("KeyboardInterrupt escaped main()")
    assert rc == 130
    assert "Traceback" not in capsys.readouterr().err
    assert not list((tmp_path / "o").glob("*")) if (tmp_path / "o").exists() else True


@needs_ffmpeg
def test_sigint_during_a_real_build_leaves_nothing_behind(tmp_path: Path) -> None:
    """SIGINT while ffmpeg is encoding: exit 130, no traceback, no .partial file, no ffmpeg left."""
    out = tmp_path / "o"
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "make_fixtures.py"),
        "--out", str(out), "--duration", "20", "--only", "video_h264_8bit_l40",
    ]  # fmt: skip
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # A background shell job passes SIGINT as SIG_IGN, and Python then keeps ignoring it.
        # Back to SIG_DFL, so the child installs its KeyboardInterrupt handler as usual.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not list(out.glob("*.partial.*")):
            if proc.poll() is not None:
                break
            time.sleep(0.01)
        if proc.poll() is not None:
            pytest.skip("build finished before the signal could be sent")
        proc.send_signal(signal.SIGINT)
        _stdout, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 130, stderr
    assert "Traceback" not in stderr
    assert not list(out.glob("*.partial.*")) and not list(out.glob("*.mp4"))
    assert subprocess.run(["pgrep", "-f", str(out)], capture_output=True).returncode == 1
