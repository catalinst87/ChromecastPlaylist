"""Tests for scripts/snapshot_ffprobe.py and the committed ffprobe JSON fixtures. The M0.2 tester
section compares the locally generated ``tests/media/`` with those snapshots."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from script_modules import ROOT, load_script

snap = load_script("snapshot_ffprobe")
mf = load_script("make_fixtures")

FFPROBE_DIR = ROOT / "tests" / "fixtures" / "ffprobe"
README = ROOT / "tests" / "fixtures" / "README.md"


def load(stem: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FFPROBE_DIR / f"{stem}.json").read_text(encoding="utf-8"))
    return data


def streams(stem: str, kind: str) -> list[dict[str, Any]]:
    return [s for s in load(stem)["streams"] if s["codec_type"] == kind]


# ---- the script ----


def test_ffprobe_command_is_an_argument_list_with_double_dash() -> None:
    cmd = snap.ffprobe_command("ffprobe", Path("/m/-weird name.mkv"))
    assert cmd[-2:] == ["--", "/m/-weird name.mkv"]
    assert "-show_format" in cmd and "-show_streams" in cmd and "-show_chapters" in cmd
    assert cmd[cmd.index("-print_format") + 1] == "json"


def test_normalize_strips_paths_and_encoder_tags_without_mutating_input() -> None:
    probe = {
        "streams": [
            {"codec_type": "video", "tags": {"ENCODER": "Lavc60", "language": "eng"}},
            {"codec_type": "audio", "tags": {"encoder": "Lavc60"}},
            {"codec_type": "audio"},
        ],
        "format": {
            "filename": "/home/someone/private/tests/media/a.mkv",
            "tags": {"encoder": "Lavf60", "creation_time": "2026-01-01"},
        },
    }
    before = json.dumps(probe)
    out = snap.normalize(probe, "a.mkv")
    assert json.dumps(probe) == before
    assert out["format"]["filename"] == "a.mkv"
    assert "tags" not in out["format"]
    assert out["streams"][0]["tags"] == {"language": "eng"}
    assert "tags" not in out["streams"][1]
    assert "tags" not in out["streams"][2]


def test_normalize_tolerates_missing_sections() -> None:
    assert snap.normalize({}, "x.mkv") == {}
    assert snap.normalize({"streams": [], "format": {}}, "x.mkv") == {"streams": [], "format": {}}


def test_snapshot_path_drops_extension(tmp_path: Path) -> None:
    assert snap.snapshot_path(tmp_path, Path("m/video_hdr10.mkv")) == tmp_path / "video_hdr10.json"


def test_list_media_only_top_level_media_files(tmp_path: Path) -> None:
    for name in ("b.mkv", "a.mp4", "c.srt", "d.partial.txt", "e.ts"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "subs").mkdir()
    (tmp_path / "subs" / "z.mkv").write_bytes(b"x")
    assert [p.name for p in snap.list_media(tmp_path)] == ["a.mp4", "b.mkv", "e.ts"]
    assert [p.name for p in snap.list_media(tmp_path, ["b.mkv", "a.mp4", "a.mp4"])] == [
        "a.mp4",
        "b.mkv",
    ]


def test_main_errors_without_media_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(snap.shutil, "which", lambda _n: "/usr/bin/ffprobe")
    assert snap.main(["--media", str(tmp_path / "nope"), "--out", str(tmp_path / "o")]) == 2
    assert "make_fixtures.py" in capsys.readouterr().err
    (tmp_path / "empty").mkdir()
    assert snap.main(["--media", str(tmp_path / "empty"), "--out", str(tmp_path / "o")]) == 2
    monkeypatch.setattr(snap.shutil, "which", lambda _n: None)
    assert snap.main(["--media", str(tmp_path)]) == 2


@pytest.mark.parametrize("where", ["which", "list_media", "probe_file"])
def test_interrupt_anywhere_in_main_exits_130_without_traceback(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def interrupt(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    media = tmp_path / "m"
    media.mkdir()
    (media / "a.mkv").write_bytes(b"x")
    monkeypatch.setattr(snap.shutil, "which", lambda _n: "/usr/bin/ffprobe")
    if where == "which":
        monkeypatch.setattr(snap.shutil, "which", interrupt)
    else:
        monkeypatch.setattr(snap, where, interrupt)
    try:
        rc = snap.main(["--media", str(media), "--out", str(tmp_path / "o")])
    except KeyboardInterrupt:
        pytest.fail("KeyboardInterrupt escaped main()")
    assert rc == 130
    err = capsys.readouterr().err
    assert "interrupted" in err and "Traceback" not in err


def test_main_reports_failed_probe_and_keeps_going(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    media = tmp_path / "media"
    media.mkdir()
    (media / "bad.mkv").write_bytes(b"not media")
    (media / "ok.mkv").write_bytes(b"x")
    monkeypatch.setattr(snap.shutil, "which", lambda _n: "ffprobe")

    def fake_run(cmd: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
        if cmd[-1].endswith("bad.mkv"):
            return subprocess.CompletedProcess(cmd, 1, "", "Invalid data found")
        doc = {"format": {"filename": cmd[-1]}, "streams": []}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(doc), "")

    monkeypatch.setattr(snap.subprocess, "run", fake_run)
    out = tmp_path / "out"
    assert snap.main(["--media", str(media), "--out", str(out)]) == 1
    text = capsys.readouterr().out
    assert "[failed] bad.mkv: ffprobe exit 1: Invalid data found" in text
    assert not (out / "bad.json").exists()
    written = json.loads((out / "ok.json").read_text())
    assert written["format"]["filename"] == "ok.mkv"
    assert (out / "ok.json").read_text().endswith("}\n")


# ---- committed fixtures cover the matrix ----

PROBED = sorted(Path(f.name).stem for f in mf.fixture_specs(None) if f.probe)


def test_every_probed_fixture_has_a_committed_json() -> None:
    committed = {p.stem for p in FFPROBE_DIR.glob("*.json")}
    assert committed == set(PROBED), (
        f"missing {sorted(set(PROBED) - committed)}, stale {sorted(committed - set(PROBED))}"
    )


@pytest.mark.parametrize("stem", PROBED)
def test_committed_json_is_clean(stem: str) -> None:
    text = (FFPROBE_DIR / f"{stem}.json").read_text(encoding="utf-8")
    assert text.endswith("}\n")
    doc = json.loads(text)
    assert set(doc) >= {"streams", "format"}
    filename = doc["format"]["filename"]
    assert "/" not in filename and "\\" not in filename
    assert Path(filename).stem == stem
    assert "/home/" not in text and "/drives/" not in text and "/Users/" not in text
    assert all("encoder" not in {k.lower() for k in s.get("tags", {})} for s in doc["streams"])
    assert float(doc["format"]["duration"]) >= 9.5


def test_every_fixture_is_documented_in_the_readme() -> None:
    text = README.read_text(encoding="utf-8")
    for f in mf.fixture_specs(None):
        if f.group == "support":
            continue
        assert f.name in text or Path(f.name).stem in text, f"{f.name} not in README"
    assert "PGS" in text and "Windows" in text


# (stem) -> (codec, profile, level, pix_fmt)
VIDEO_EXPECT = {
    "video_h264_8bit_l40": ("h264", "High", 40, "yuv420p"),
    "video_h264_8bit_l41": ("h264", "High", 41, "yuv420p"),
    "video_h264_8bit_l42": ("h264", "High", 42, "yuv420p"),
    "video_h264_8bit_l51": ("h264", "High", 51, "yuv420p"),
    "video_h264_10bit": ("h264", "High 10", 41, "yuv420p10le"),
    "video_hevc_8bit": ("hevc", "Main", 63, "yuv420p"),
    "video_hevc_10bit": ("hevc", "Main 10", 63, "yuv420p10le"),
    "video_vp9": ("vp9", "Profile 0", None, "yuv420p"),
    "video_av1": ("av1", "Main", None, "yuv420p"),
    "video_mpeg2": ("mpeg2video", "Main", None, "yuv420p"),
}


@pytest.mark.parametrize(("stem", "expected"), VIDEO_EXPECT.items())
def test_video_fixture_matches_its_description(stem: str, expected: tuple[Any, ...]) -> None:
    (video,) = streams(stem, "video")
    codec, profile, level, pix_fmt = expected
    assert video["codec_name"] == codec
    assert video["profile"] == profile
    assert video["pix_fmt"] == pix_fmt
    if level is not None:
        assert video["level"] == level
    assert (video["width"], video["height"]) == (640, 360)


def test_interlaced_fixture_reports_field_order() -> None:
    (video,) = streams("video_h264_interlaced", "video")
    assert video["field_order"] == "tt"
    for stem in ("video_h264_8bit_l41", "video_hevc_8bit"):
        assert streams(stem, "video")[0]["field_order"] == "progressive"


def test_hdr10_fixture_has_pq_bt2020() -> None:
    (video,) = streams("video_hdr10", "video")
    assert video["codec_name"] == "hevc" and video["pix_fmt"] == "yuv420p10le"
    assert video["color_transfer"] == "smpte2084"
    assert video["color_primaries"] == "bt2020"
    assert video["color_space"] == "bt2020nc"
    for stem in ("video_hevc_10bit", "video_h264_8bit_l41"):
        assert "color_transfer" not in streams(stem, "video")[0]


AUDIO_EXPECT = {
    "audio_aac_stereo": ("aac", 2),
    "audio_aac_mono": ("aac", 1),
    "audio_aac_51": ("aac", 6),
    "audio_ac3_stereo": ("ac3", 2),
    "audio_ac3_51": ("ac3", 6),
    "audio_eac3_stereo": ("eac3", 2),
    "audio_eac3_51": ("eac3", 6),
    "audio_dts_stereo": ("dts", 2),
    "audio_dts_51": ("dts", 6),
    "audio_truehd_51": ("truehd", 6),
    "audio_flac_stereo": ("flac", 2),
    "audio_flac_mono": ("flac", 1),
    "audio_flac_51": ("flac", 6),
    "audio_opus_stereo": ("opus", 2),
    "audio_opus_mono": ("opus", 1),
    "audio_opus_51": ("opus", 6),
    "audio_mp3_stereo": ("mp3", 2),
    "audio_mp3_mono": ("mp3", 1),
}


@pytest.mark.parametrize(("stem", "expected"), AUDIO_EXPECT.items())
def test_audio_fixture_codec_and_channels(stem: str, expected: tuple[str, int]) -> None:
    (audio,) = streams(stem, "audio")
    assert (audio["codec_name"], audio["channels"]) == expected
    assert len(streams(stem, "video")) == 1


CONTAINER_EXPECT = {
    "container_mp4_faststart": ("mov,mp4,m4a,3gp,3g2,mj2", "h264", "aac"),
    "container_mp4_moov_end": ("mov,mp4,m4a,3gp,3g2,mj2", "h264", "aac"),
    "container_mkv": ("matroska,webm", "h264", "aac"),
    "container_mkv_mp3": ("matroska,webm", "h264", "mp3"),
    "container_avi": ("avi", "h264", "mp3"),
    "container_webm": ("matroska,webm", "vp8", "vorbis"),
    "container_ts": ("mpegts", "h264", "aac"),
}


@pytest.mark.parametrize(("stem", "expected"), CONTAINER_EXPECT.items())
def test_container_fixture(stem: str, expected: tuple[str, str, str]) -> None:
    fmt, vcodec, acodec = expected
    assert load(stem)["format"]["format_name"] == fmt
    assert streams(stem, "video")[0]["codec_name"] == vcodec
    assert streams(stem, "audio")[0]["codec_name"] == acodec


def test_webm_extension_fixture_is_webm() -> None:
    assert load("video_vp9")["format"]["format_name"] == "matroska,webm"


def sub_summary(stem: str) -> list[tuple[str, str, int, int]]:
    return [
        (
            s["codec_name"],
            s.get("tags", {}).get("language", ""),
            s["disposition"]["default"],
            s["disposition"]["forced"],
        )
        for s in streams(stem, "subtitle")
    ]


def test_embedded_subtitle_fixtures() -> None:
    assert sub_summary("sub_srt") == [("subrip", "eng", 1, 0)]
    assert sub_summary("sub_ass") == [("ass", "eng", 1, 0)]
    assert sub_summary("sub_mov_text") == [("mov_text", "eng", 1, 0)]
    assert sub_summary("sub_pgs") == [("hdmv_pgs_subtitle", "eng", 1, 0)]
    assert sub_summary("sub_multi_lang") == [
        ("subrip", "eng", 1, 0),
        ("subrip", "fre", 0, 0),
        ("subrip", "spa", 0, 0),
    ]
    assert sub_summary("sub_forced") == [
        ("subrip", "eng", 1, 0),
        ("subrip", "eng", 0, 1),
        ("subrip", "fre", 0, 0),
    ]
    assert [s[0] for s in sub_summary("sub_mixed_text_bitmap")] == [
        "subrip",
        "ass",
        "hdmv_pgs_subtitle",
    ]
    assert streams("ext_sub", "subtitle") == []


def test_subtitle_titles_use_ascii_names() -> None:
    for s in streams("sub_multi_lang", "subtitle"):
        assert s["tags"]["title"].isascii()


# ---- real ffprobe on a real (tiny) file ----


@pytest.mark.slow
@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg missing"
)
def test_real_snapshot_round_trip(tmp_path: Path) -> None:
    media = tmp_path / "media"
    out = tmp_path / "ffprobe"
    assert mf.main(["--out", str(media), "--duration", "1", "--only", "container_mkv"]) == 0
    assert snap.main(["--media", str(media), "--out", str(out)]) == 0
    doc = json.loads((out / "container_mkv.json").read_text())
    assert doc["format"]["filename"] == "container_mkv.mkv"
    assert str(tmp_path) not in json.dumps(doc)
    again = snap.main(["--media", str(media), "--out", str(out)])
    assert again == 0
    assert json.loads((out / "container_mkv.json").read_text()) == doc


# ============================================================================================
# From test_fixtures_live.py
# Tester additions for M0.2: generated media vs committed JSON, and documented defects.
#
# The committed ffprobe JSON is only useful if ``scripts/make_fixtures.py`` still produces files
# that look like it. These tests probe the locally generated ``tests/media/`` (skipped when it
# has not been built) and compare the structural fields with the committed snapshots.
# ============================================================================================


MEDIA = ROOT / "tests" / "media"

STREAM_KEYS = (
    "codec_type",
    "codec_name",
    "profile",
    "level",
    "pix_fmt",
    "width",
    "height",
    "channels",
    "channel_layout",
    "field_order",
    "color_space",
    "color_transfer",
    "color_primaries",
)


def project(doc: dict[str, Any]) -> dict[str, Any]:
    """The fields of an ffprobe document that must not drift (no sizes, bit rates, times)."""
    streams = []
    for s in doc["streams"]:
        item = {k: s[k] for k in STREAM_KEYS if k in s}
        item["disposition"] = {k: v for k, v in s.get("disposition", {}).items() if v}
        tags = s.get("tags", {})
        item["tags"] = {k: tags[k] for k in ("language", "title") if k in tags}
        streams.append(item)
    return {
        "format_name": doc["format"]["format_name"],
        "nb_streams": doc["format"]["nb_streams"],
        "streams": streams,
    }


def _probed_stems() -> list[str]:
    return sorted(p.stem for p in FFPROBE_DIR.glob("*.json"))


@pytest.mark.parametrize("stem", _probed_stems())
def test_generated_media_matches_committed_json(stem: str) -> None:
    """Rebuild drift check: the file the script makes today vs the JSON in git."""
    committed = json.loads((FFPROBE_DIR / f"{stem}.json").read_text(encoding="utf-8"))
    name = committed["format"]["filename"]
    media = MEDIA / name
    if not media.exists():
        pytest.skip(f"{name} not generated (run scripts/make_fixtures.py)")
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        pytest.skip("ffprobe not installed")
    live = snap.probe_file(ffprobe, media)
    assert project(live) == project(committed), (
        f"{name} no longer matches its committed JSON: rebuild with --force, re-snapshot "
        "and review the diff"
    )
    assert float(live["format"]["duration"]) == pytest.approx(
        float(committed["format"]["duration"]), abs=0.1
    ), "clip length differs (was tests/media built with --duration?)"


# ---- regressions for the fixed defects D1, D2 and the documented detector behaviour D4 ----


def test_list_media_ignores_leftover_partial_files(tmp_path: Path) -> None:
    (tmp_path / "a.mp4").write_bytes(b"x")
    (tmp_path / "a.partial.mp4").write_bytes(b"x")
    (tmp_path / "b.partial.mkv").write_bytes(b"x")
    assert [p.name for p in snap.list_media(tmp_path)] == ["a.mp4"]


def test_committed_json_has_no_tool_version_strings() -> None:
    leaks = [
        p.name
        for p in FFPROBE_DIR.glob("*.json")
        if re.search(r"Lavf|Lavc|x264|x265|libvpx|SvtAv1", p.read_text(encoding="utf-8"))
    ]
    assert leaks == []


@pytest.mark.parametrize("key", ["software", "SOFTWARE"])
def test_normalize_drops_software_tag(key: str) -> None:
    doc = {
        "format": {"filename": "a.avi", "tags": {key: "Lavf60.16.100", "title": "keep"}},
        "streams": [{"tags": {key: "Lavf60.16.100"}}],
    }
    out = snap.normalize(doc, "a.avi")
    assert out["format"]["tags"] == {"title": "keep"}
    assert "tags" not in out["streams"][0]


_LEGACY = [v for v in mf.CHARSET_VARIANTS if not v[0].startswith(("utf8", "utf16"))]


@pytest.mark.parametrize(("tag", "codec", "lang", "newline"), _LEGACY, ids=[v[0] for v in _LEGACY])
def test_legacy_charset_variant_decodes_with_its_own_codec(
    tag: str, codec: str, lang: str, newline: str
) -> None:
    data = mf.encode_text(mf.srt_text(lang, newline), codec)
    assert data.decode(codec) == mf.srt_text(lang, newline)
    assert any(b >= 0x80 for b in data), "variant must contain non-ASCII bytes"


def _is_single_byte(encoding: str) -> bool:
    """True when every byte of 0x80-0xFF maps to exactly one character in ``encoding``."""
    return len(bytes(range(0x80, 0x100)).decode(encoding, errors="replace")) == 0x80


def test_cp1252_fixture_detection_is_known_to_be_unreliable() -> None:
    """D4: documents (does not require) the detector's behaviour on the cp1252 fixture.

    The fixture is correct: it decodes to the original text as cp1252. charset-normalizer 3.5.2
    picks cp1257 and yields mojibake; other versions may get it right. Either way the answer
    must be a single-byte legacy encoding, which is the case the M3.1.2 charset logic must
    handle with a cp1252 preference or a language hint (docs/decisions.md).
    """
    from charset_normalizer import from_bytes

    text = mf.srt_text("fr", "\r\n")
    data = mf.encode_text(text, "cp1252")
    assert data.decode("cp1252") == text  # the mitigation that M3.1.2 relies on

    best = from_bytes(data).best()
    assert best is not None
    detected = best.encoding
    if str(best) != text:
        assert _is_single_byte(detected), f"unexpected non single-byte detection: {detected}"
        pytest.skip(f"detector picked {detected}, which mis-decodes cp1252 (known limitation)")


# ---- tester additions, fix round 1 ----


def test_list_media_ignores_partials_of_every_fixture_the_generator_can_write(
    tmp_path: Path,
) -> None:
    """Producer/consumer agreement: whatever name make_fixtures uses for its temp output must be
    skipped by the snapshot scan (guards a rename of ``partial_path`` on either side)."""
    for f in mf.fixture_specs():
        if not f.probe:
            continue
        partial = mf.partial_path(Path(f.name))
        assert snap.PARTIAL_MARKER in partial.name, f.name
        listed = tmp_path / partial.name
        listed.write_bytes(b"x")
    assert snap.list_media(tmp_path) == []


def test_list_media_partial_name_edge_cases(tmp_path: Path) -> None:
    keep = ["partial.mp4", "a.mp4", "mypartial.mkv", "x.partial"]
    skip = [
        "x.partial.mp4",
        "x.partial.mkv",
        "y.partial.ts",
        "z.partial.v2.webm",
        "ü ü.partial.avi",
    ]
    for n in keep + skip:
        (tmp_path / n).write_bytes(b"x")
    (tmp_path / "dir.partial.mp4").mkdir()  # directories are never listed
    names = [p.name for p in snap.list_media(tmp_path)]
    assert names == sorted(n for n in keep if Path(n).suffix in snap.MEDIA_SUFFIXES)
    # an explicitly named file still goes through (documented: names are used as given)
    assert [p.name for p in snap.list_media(tmp_path, ["x.partial.mp4"])] == ["x.partial.mp4"]


def test_snapshot_main_skips_partials_end_to_end(tmp_path: Path) -> None:
    if shutil.which("ffprobe") is None or shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg/ffprobe not installed")
    import subprocess

    media = tmp_path / "m"
    media.mkdir()
    ok = media / "ok.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.2", str(ok)],
        check=True,
    )
    (media / "ok.partial.mp4").write_bytes(b"garbage")
    out = tmp_path / "j"
    assert snap.main(["--media", str(media), "--out", str(out)]) == 0
    assert [p.name for p in out.iterdir()] == ["ok.json"]


def test_interrupt_during_encoder_listing_exits_130(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mf.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    def interrupt(_ffmpeg: str) -> frozenset[str]:
        raise KeyboardInterrupt

    monkeypatch.setattr(mf, "list_encoders", interrupt)
    try:
        rc = mf.main(["--out", str(tmp_path)])
    except KeyboardInterrupt:  # not an Exception: a failure here must not abort the session
        pytest.fail("KeyboardInterrupt escaped main() during the encoder listing")
    assert rc == 130
    assert "Traceback" not in capsys.readouterr().err


def test_d4_test_passes_when_detector_is_correct_and_fails_for_non_single_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replaced D4 test must neither be vacuous nor brittle: a correct detector -> pass,
    a detector that returns a wrong *multi-byte* answer -> failure."""
    import charset_normalizer

    import test_snapshot_ffprobe as me  # this module, to call the D4 test directly

    real = charset_normalizer.from_bytes
    text = mf.srt_text("fr", "\r\n")
    data = mf.encode_text(text, "cp1252")

    class Match:
        def __init__(self, encoding: str, decoded: str) -> None:
            self.encoding, self._d = encoding, decoded

        def __str__(self) -> str:
            return self._d

    class Result:
        def __init__(self, m: Match) -> None:
            self._m = m

        def best(self) -> Match:
            return self._m

    monkeypatch.setattr(
        charset_normalizer, "from_bytes", lambda _b: Result(Match("cp1252", data.decode("cp1252")))
    )
    me.test_cp1252_fixture_detection_is_known_to_be_unreliable()  # passes, no skip

    monkeypatch.setattr(
        charset_normalizer, "from_bytes", lambda _b: Result(Match("utf_16", "garbage"))
    )
    with pytest.raises(AssertionError, match="non single-byte"):
        me.test_cp1252_fixture_detection_is_known_to_be_unreliable()

    monkeypatch.setattr(charset_normalizer, "from_bytes", real)
