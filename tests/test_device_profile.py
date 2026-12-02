"""M9.6.2 and M9.6.3: the export document, its privacy, the summary line, the loader and the
mapping to ``assets/docs/device-matrix.md``."""

import json
import os
import socket
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist import __version__
from chromecastplaylist.core import decision, device_profile, devices
from chromecastplaylist.core.device_profile import (
    CLIPS,
    ClipResult,
    Outcome,
    ProfileExport,
    build_export,
    clean_text,
    file_name,
    load_profiles,
    matrix_header,
    matrix_row,
    parse_export,
    profile_from_export,
    summary_line,
    to_document,
    to_json,
)
from chromecastplaylist.core.devices import Evidence
from chromecastplaylist.core.errors import ProfileError, UnknownProfileError
from chromecastplaylist.core.events import PROFILE_OPTIONS, profile_options
from chromecastplaylist.core.models import PlayMode
from decision_helpers import audio, media, video
from helpers.device_profile import DAY, export, results  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _no_user_profiles() -> Iterator[None]:
    devices.set_user_profiles(())
    yield
    devices.set_user_profiles(())


# --------------------------------------------------------------------------------------------
# Export document and privacy (M9.6.2)
# --------------------------------------------------------------------------------------------


def test_document_shape_round_trips() -> None:
    e = export(hevc_main_1080p30="rejected", h264_high_1080p30="yes", aac_51="no")
    doc = json.loads(to_json(e))
    assert doc["format"] == "chromecastplaylist-device-profile" and doc["format_version"] == 1
    assert doc["device"] == {
        "model": "Chromecast",
        "manufacturer": "Google Inc.",
        "cast_type": "cast",
        "firmware": "1.36.157768",
    }
    assert [r["clip"] for r in doc["results"]] == [c.id for c in CLIPS]
    assert parse_export(doc) == e


@pytest.mark.parametrize(
    "value",
    [
        "192.168.7.20",
        "Chromecast 10.1.2.3",
        "fe80::1:2:3",
        "/home/alice/tv",
        "C:\\Users\\alice",
        "",
        "   ",
        "\x00\x1f",
        42,
        None,
    ],
)
def test_device_strings_that_look_like_addresses_or_paths_are_dropped(value: Any) -> None:
    e = build_export(
        model=value,
        manufacturer=value,
        cast_type=value,
        firmware=value,
        base_profile="gen1_2",
        app_version=__version__,
        created=DAY,
        results=(),
    )
    assert e.model == "unknown"
    assert e.manufacturer is None and e.cast_type is None and e.firmware is None


def test_device_strings_are_one_short_line() -> None:
    e = build_export(
        model="Chromecast\nUltra\x00",
        manufacturer="Google\tInc.",
        cast_type="cast",
        firmware="1.2.3 evil",
        base_profile="ultra",
        app_version=__version__,
        created=DAY,
        results=(),
    )
    assert e.model == "Chromecast Ultra"
    long = "Chromecast Ultra " + "x" * device_profile.MAX_TEXT
    assert (
        build_export(
            model=long,
            manufacturer=None,
            cast_type=None,
            firmware=None,
            base_profile="ultra",
            app_version=__version__,
            created=DAY,
            results=(),
        ).model
        == "unknown"
    )  # M11.15.4: too long is dropped, not cut
    assert e.manufacturer == "Google Inc."
    assert e.firmware is None  # a space is not part of a build string


def test_export_has_only_allow_listed_keys() -> None:
    doc = to_document(export())
    assert set(doc) == {
        "format",
        "format_version",
        "app_version",
        "created",
        "device",
        "base_profile",
        "results",
    }
    assert set(doc["device"]) == {"model", "manufacturer", "cast_type", "firmware"}
    assert all(set(r) == {"clip", "outcome", "error_code", "confirmed"} for r in doc["results"])
    assert doc["created"] == "2026-11-24"  # a date, no time of day


def test_base_profile_must_be_built_in() -> None:
    with pytest.raises(ProfileError):
        export(base="user_mine")


def test_summary_line_is_one_line_and_groups_results() -> None:
    line = summary_line(
        export(hevc_main_1080p30="rejected", h264_high_1080p30="yes", opus_stereo="skipped")
    )
    assert "\n" not in line
    assert line.startswith(f"chromecastplaylist {__version__} device-profile: model=chromecast ")
    assert "fw=1.36.157768 base=gen1_2" in line
    assert "yes=h264_high_1080p30" in line and "no=hevc_main_1080p30" in line
    assert "skipped=opus_stereo" in line and "plays?=" in line


def test_file_name() -> None:
    assert device_profile.file_name(export(model="Chromecast Ultra")) == (
        "device-profile-chromecast-ultra-2026-11-24.json"
    )


# --------------------------------------------------------------------------------------------
# Parsing (hostile files)
# --------------------------------------------------------------------------------------------


def _doc(**changes: Any) -> dict[str, Any]:
    doc = to_document(export())
    doc.update(changes)
    return doc


@pytest.mark.parametrize(
    "doc",
    [
        [],
        "text",
        _doc(format="other"),
        _doc(format_version=2),
        _doc(format_version="1"),
        _doc(base_profile="nope"),
        _doc(base_profile=None),
        _doc(created="yesterday"),
        _doc(device=[]),
        _doc(results={}),
        _doc(results=[1]),
        _doc(results=[{"clip": 1, "outcome": "played"}]),
        _doc(results=[{"clip": "aac_51", "outcome": "great"}]),
        _doc(results=[{"clip": "aac_51", "outcome": "played", "error_code": "104"}]),
        _doc(results=[{"clip": "aac_51", "outcome": "played", "error_code": True}]),
        _doc(results=[{"clip": "aac_51", "outcome": "played", "confirmed": "yes"}]),
        _doc(results=[{"clip": "aac_51", "outcome": "rejected", "confirmed": True}]),
        _doc(results=[{"clip": "aac_51", "outcome": "played"}] * 2),
        _doc(device={"model": 5}),
    ],
)
def test_bad_documents_are_refused(doc: Any) -> None:
    with pytest.raises(ProfileError):
        parse_export(doc)


def test_unknown_clips_are_ignored_and_strings_cleaned_on_read() -> None:
    doc = _doc(
        results=[
            {"clip": "av1_main_2160p60", "outcome": "played", "confirmed": True},
            {"clip": "aac_51", "outcome": "played", "confirmed": True},
        ],
        device={"model": "TV at 192.168.1.77", "manufacturer": None},
    )
    e = parse_export(doc)
    assert [r.clip for r in e.results] == ["aac_51"]
    assert e.model == "unknown"


# --------------------------------------------------------------------------------------------
# Export -> capability profile (M9.6.3)
# --------------------------------------------------------------------------------------------


def test_unconfirmed_results_change_nothing() -> None:
    p = profile_from_export(export(), "user_x")
    base = devices.GEN1_2
    assert (p.video, p.audio, p.containers) == (base.video, base.audio, base.containers)
    assert p.id == "user_x" and p.display_name == "Chromecast (exported profile)"
    assert p.measured_on == base.measured_on  # nothing confirmed: the base claim stays
    assert p.verify[0].startswith("exported profile (Chromecast, firmware 1.36.157768")


def test_confirmed_hevc_and_vp9_are_added_with_hardware_evidence() -> None:
    p = profile_from_export(
        export(hevc_main_1080p30="yes", hevc_main10_1080p30="no", vp9_p2_1080p30="yes"), "user_x"
    )
    hevc = p.video_limit("hevc")
    assert hevc is not None and hevc.evidence is Evidence.HARDWARE
    assert hevc.profiles == {"main"} and hevc.max_bit_depth == 8
    assert hevc.containers == {"mp4"} and hevc.fits_trusted(1920, 1080, 30)
    assert not hevc.fits_trusted(3840, 2160, 30)
    vp9 = p.video_limit("vp9")
    assert vp9 is not None and vp9.profiles == {"profile 2"} and vp9.max_bit_depth == 10
    assert vp9.containers == {"webm"}
    assert p.measured_on == "exported profile: Chromecast, firmware 1.36.157768, 2026-11-24"


def test_rejections_remove_codecs_and_profiles() -> None:
    p = profile_from_export(
        export(
            "google_tv_4k",
            "Chromecast with Google TV",
            hevc_main_1080p30="rejected",
            hevc_main10_1080p30="no",
            vp9_p2_1080p30="rejected",
            h264_main_720p30="no",
        ),
        "user_x",
    )
    assert p.video_limit("hevc") is None  # both profiles gone: the codec goes
    assert p.video_limit("vp9") is None  # google TV lists Profile 2 only
    h264 = p.video_limit("h264")
    assert h264 is not None and "main" not in h264.profiles and "high" in h264.profiles


def test_10bit_failure_caps_the_bit_depth() -> None:
    p = profile_from_export(export("ultra", "Chromecast Ultra", vp9_p2_1080p30="no"), "user_x")
    vp9 = p.video_limit("vp9")
    assert vp9 is not None and vp9.profiles == {"profile 0"} and vp9.max_bit_depth == 8


def test_1080p60_failure_caps_the_frame_rate_and_success_adds_a_tier() -> None:
    bad = profile_from_export(export("gen3", h264_high_1080p60="no"), "user_x").video_limit("h264")
    assert bad is not None and not bad.fits_trusted(1920, 1080, 60)
    assert bad.fits_trusted(1920, 1080, 30)
    good = profile_from_export(export(h264_high_1080p60="yes"), "user_x").video_limit("h264")
    assert good is not None and good.fits(1920, 1080, 60, hardware_only=True)
    assert "high" in good.profiles  # a tier clip never touches profiles


def test_high10_success_on_gen1_base_allows_10bit_high10() -> None:
    p = profile_from_export(export(h264_high10_720p30="yes"), "user_x")
    h264 = p.video_limit("h264")
    assert h264 is not None and "high 10" in h264.profiles and h264.max_bit_depth == 10


def test_audio_results() -> None:
    p = profile_from_export(
        export(aac_51="yes", ac3_51="rejected", eac3_51="yes", opus_stereo="no"), "user_x"
    )
    aac = p.audio_limit("aac")
    assert aac is not None and aac.max_channels == 6 and aac.evidence is Evidence.HARDWARE
    assert p.audio_limit("ac3") is None
    eac3 = p.audio_limit("eac3")
    assert eac3 is not None and eac3.passthrough and eac3.evidence is Evidence.HARDWARE
    assert p.audio_limit("opus") is None
    capped = profile_from_export(export(aac_51="no"), "user_x").audio_limit("aac")
    assert capped is not None and capped.max_channels == 2  # AAC stays, stereo only


def test_audio_codec_absent_from_base_is_added() -> None:
    p = profile_from_export(export("audio_only", "Nest Audio", ac3_51="yes"), "user_x")
    ac3 = p.audio_limit("ac3")
    assert ac3 is not None and ac3.passthrough and ac3.max_channels == 6
    assert p.video == ()  # an audio-only base never gains video


def test_container_results() -> None:
    gtv = "google_tv_hd"
    yes = profile_from_export(export(gtv, mkv_h264_aac="yes"), "user_x").container_limit("matroska")
    assert yes is not None and yes.evidence is Evidence.HARDWARE  # was ASSUMED
    no = profile_from_export(export(mkv_h264_aac="rejected"), "user_x")
    assert no.container_limit("matroska") is None


def test_subtitle_results_change_nothing() -> None:
    p = profile_from_export(export(vtt_subtitle="no"), "user_x")
    assert (p.video, p.audio, p.containers) == (
        devices.GEN1_2.video,
        devices.GEN1_2.audio,
        devices.GEN1_2.containers,
    )


def test_decision_engine_direct_plays_a_confirmed_hevc_file() -> None:
    p = profile_from_export(export(hevc_main_1080p30="yes"), "user_x")
    info = media("mp4", (video("hevc", 1920, 1080, 30.0, profile="Main", level=120),), (audio(),))
    assert decision.plan(info, devices.GEN1_2).mode is not PlayMode.DIRECT
    assert decision.plan(info, p).mode is PlayMode.DIRECT


# --------------------------------------------------------------------------------------------
# Loader, registry, selection
# --------------------------------------------------------------------------------------------


def write(folder: Path, name: str, e: ProfileExport | str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(e if isinstance(e, str) else to_json(e), encoding="utf-8")
    return path


def test_loader_reads_good_files_and_skips_bad_ones(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write(tmp_path, "a-ultra.json", export("ultra", "Chromecast Ultra", hevc_main_1080p30="yes"))
    write(tmp_path, "b-broken.json", "{not json")
    write(tmp_path, "c-wrong.json", json.dumps({"format": "x"}))
    write(tmp_path, "notes.txt", "ignored")
    (tmp_path / "d-big.json").write_bytes(b" " * (device_profile.MAX_FILE_BYTES + 1))
    (tmp_path / "e-dir.json").mkdir()
    write(tmp_path, "f-deep.json", "[" * 100_000)
    loaded = load_profiles(tmp_path)
    assert [(p.id, model) for p, model in loaded] == [("user_a_ultra", "Chromecast Ultra")]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 5
    assert all(str(tmp_path) not in w for w in warnings)  # file names only


def test_loader_missing_folder_and_duplicate_ids(tmp_path: Path) -> None:
    assert load_profiles(tmp_path / "missing") == []
    write(tmp_path, "My Profile.json", export())
    write(tmp_path, "my_profile.JSON", export())
    assert [p.id for p, _ in load_profiles(tmp_path)] == ["user_my_profile"]


def test_registered_profiles_are_selectable_by_id_and_model(tmp_path: Path) -> None:
    write(tmp_path, "gtv.json", export("google_tv_4k", "Chromecast with Google TV"))
    devices.set_user_profiles(load_profiles(tmp_path))
    assert devices.profile_by_id("USER_GTV").id == "user_gtv"
    chosen = devices.select_profile("chromecast with google tv", "cast")
    assert chosen.profile.id == "user_gtv"
    assert devices.select_profile("Chromecast with Google TV", exported=False).profile.id == (
        "google_tv_4k"
    )
    assert devices.select_profile("Chromecast", "group").profile.id == "group"  # cast type first
    assert devices.select_profile("Chromecast with Google TV", override="ultra").profile.id == (
        "ultra"
    )
    assert profile_options()[-1].id == "user_gtv"
    assert profile_options()[: len(PROFILE_OPTIONS)] == PROFILE_OPTIONS
    devices.set_user_profiles(())
    with pytest.raises(UnknownProfileError):
        devices.profile_by_id("user_gtv")


def test_two_exports_for_one_model_pick_none_automatically(tmp_path: Path) -> None:
    write(tmp_path, "one.json", export())
    write(tmp_path, "two.json", export())
    devices.set_user_profiles(load_profiles(tmp_path))
    assert devices.select_profile("Chromecast").profile.id == "gen1_2"
    assert devices.profile_by_id("user_two").id == "user_two"  # still pinnable


def test_registry_refuses_built_in_or_repeated_ids() -> None:
    p = profile_from_export(export(), "user_x")
    with pytest.raises(ProfileError):
        devices.set_user_profiles([(p, "a"), (p, "b")])
    with pytest.raises(ProfileError):
        devices.set_user_profiles([(profile_from_export(export(), "gen3"), "a")])
    assert devices.user_profiles() == ()


def test_device_manager_validates_overrides_against_exported_ids(tmp_path: Path) -> None:
    from chromecastplaylist.core.device_manager import canonical_profile

    write(tmp_path, "mine.json", export())
    devices.set_user_profiles(load_profiles(tmp_path))
    assert canonical_profile("User_Mine") == "user_mine"


# --------------------------------------------------------------------------------------------
# assets/docs/device-matrix.md
# --------------------------------------------------------------------------------------------


def test_matrix_row_has_one_cell_per_header_column() -> None:
    row = matrix_row(
        export(
            h264_high_1080p30="yes",
            hevc_main_1080p30="rejected",
            ac3_51="nostart",
            opus_stereo="skipped",
            aac_51="no",
        )
    )
    cells = [c.strip() for c in row.strip("|").split("|")]
    header = [c.strip() for c in matrix_header().splitlines()[0].strip("|").split("|")]
    assert len(cells) == len(header)
    by = dict(zip(header, cells, strict=True))
    assert by["Model"] == "Chromecast" and by["Firmware"] == "1.36.157768"
    assert by["h264_high_1080p30"] == "yes" and by["hevc_main_1080p30"] == "no"
    assert by["ac3_51"] == "no start" and by["opus_stereo"] == "-" and by["aac_51"] == "no"
    assert by["h264_main_720p30"] == "plays?"


def test_matrix_document_uses_the_tool_header() -> None:
    text = (ROOT / "assets" / "docs" / "device-matrix.md").read_text(encoding="utf-8")
    assert matrix_header() in text
    for line in text.splitlines():
        if line.startswith("| ") and not line.startswith("| Model"):
            assert line.count("|") == len(device_profile.MATRIX_COLUMNS) + 1


# ----------------------------------------------------------------------
# M9.6 tester: hostile device strings, hostile profile files, and the mapping never widening on
# an unconfirmed result.

HOSTILE = [
    "10.1.2.3:8009",
    "::ffff:192.0.2.1",
    "[fe80::1]",
    "fe80::1%eth0",
    "aa:bb:cc:dd:ee:ff",
    "file:///home/x",
    "~/x",
    "C:\\Users\\alice",
    "a" * 100000,
    "\u202e\u200b10.1.2.3",
    '"}, "evil": {"x": "',
    "x\ny\r\0z",
]


def _export(model: str, fw: object = "1.2.3"):
    return build_export(
        model=model,
        manufacturer=model,
        cast_type=model,
        firmware=fw,  # type: ignore[arg-type]
        base_profile="gen1_2",
        app_version=__version__,
        created=DAY,
        results=tuple(ClipResult(c.id, Outcome.PLAYED) for c in CLIPS),
    )


@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_strings_never_reach_any_output(value: str) -> None:
    e = _export(value, value)
    text = to_json(e)
    parsed = json.loads(text)
    assert set(parsed) == {
        "format", "format_version", "app_version", "created", "device", "base_profile", "results",
    }  # fmt: skip
    outputs = [text, summary_line(e), matrix_row(e), file_name(e)]
    for out in outputs:
        for bad in ("10.1.2.3", "192.0.2.1", "fe80", "alice", "/home", "aa:bb", "\n\n"):
            assert bad not in out, (bad, out[:200])
    assert "\n" not in summary_line(e) and "\n" not in matrix_row(e)
    assert "/" not in file_name(e) and ".." not in file_name(e)
    assert len(text) < 20000


def test_firmware_non_string_and_long_dropped() -> None:
    for fw in (None, 5, ["1.2"], {"a": 1}, "1" * 41, "1.2.3.4", "a b", "x/y"):
        assert _export("Chromecast", fw).firmware is None


def test_json_injection_stays_inside_the_string() -> None:
    d = json.loads(to_json(_export('"}, "evil": {"x": "')))
    assert "evil" not in d and "evil" not in d["device"]


@pytest.mark.parametrize(
    "value",
    [
        "alice-laptop.local",
        "%2Fhome%2Falice",
        "Alice's TV",
        "alice@example",
        "Wohnzimmer Fernseher \u00fc",
        "a.b",
        "x" * 65,
        "x" * 25,  # one word longer than 24 characters
    ],
)
def test_device_strings_outside_the_allow_list_are_dropped(value: str) -> None:
    """M11.15.4: replaces the M9.6 known-limit tests; such strings no longer pass."""
    e = _export(value)
    assert (e.model, e.manufacturer, e.cast_type) == ("unknown", None, None)
    assert "alice" not in to_json(e).lower()


@pytest.mark.parametrize(
    "value",
    [
        "Chromecast",
        "Chromecast Ultra",
        "Google TV Streamer",
        "Chromecast HD",
        "Google Inc.",
        "Chromecast (Google TV)",
        "Vizio P75-F1",
        "Nest Audio v2.0",
    ],
)
def test_real_device_strings_are_kept(value: str) -> None:
    e = _export(value)
    assert (e.model, e.manufacturer, e.cast_type) == (value, value, value)


def _doc_json(**over: object) -> str:
    d: dict[str, object] = json.loads(to_json(_export("Chromecast")))
    d.update(over)
    return json.dumps(d)


def test_loader_survives_hostile_files(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / "good.json").write_text(_doc_json(), encoding="utf-8")
    (folder / "bom.json").write_bytes(b"\xef\xbb\xbf" + _doc_json().encode())
    (folder / "latin.json").write_bytes(b"\xff\xfe\x00bad")
    (folder / "deep.json").write_text("[" * 100000 + "]" * 100000)
    (folder / "huge.json").write_text(" " * (300 * 1024) + _doc_json())
    (folder / "nan.json").write_text('{"format": NaN, "results": [NaN]}')
    (folder / "empty.json").write_text("")
    (folder / "dir.json").mkdir()
    (folder / "link.json").symlink_to(tmp_path / "does-not-exist")
    (folder / "secret.txt").write_text("x")
    # confirmed on a rejected result
    bad = json.loads(_doc_json())
    bad["results"][0] = {
        "clip": CLIPS[0].id,
        "outcome": "rejected",
        "error_code": 1,
        "confirmed": True,
    }
    (folder / "conf.json").write_text(json.dumps(bad))
    # string "true" instead of boolean, bool as error code
    s = json.loads(_doc_json())
    s["results"][1] = {
        "clip": CLIPS[1].id,
        "outcome": "played",
        "error_code": None,
        "confirmed": "yes",
    }
    (folder / "str.json").write_text(json.dumps(s))
    s["results"][1] = {
        "clip": CLIPS[1].id,
        "outcome": "played",
        "error_code": True,
        "confirmed": None,
    }
    (folder / "boolcode.json").write_text(json.dumps(s))
    if hasattr(os, "mkfifo"):
        os.mkfifo(folder / "fifo.json")
    with caplog.at_level("INFO"):
        got = load_profiles(folder)
    names = {p.id for p, _ in got}
    assert {"user_good", "user_bom"} <= names  # M11.15.5: a UTF-8 BOM (Notepad) is accepted
    assert not names & {"user_conf", "user_str", "user_boolcode", "user_deep", "user_huge"}
    for rec in caplog.records:
        assert str(tmp_path) not in rec.getMessage()


def test_loader_reads_a_file_with_and_without_bom(tmp_path: Path) -> None:
    (tmp_path / "plain.json").write_bytes(_doc_json().encode())
    (tmp_path / "bom.json").write_bytes(b"\xef\xbb\xbf" + _doc_json().encode())
    (tmp_path / "twobom.json").write_bytes(b"\xef\xbb\xbf" * 2 + _doc_json().encode())
    (tmp_path / "utf16.json").write_bytes(_doc_json().encode("utf-16"))
    got = {p.id: model for p, model in load_profiles(tmp_path)}
    assert got == {"user_bom": "Chromecast", "user_plain": "Chromecast"}


def test_loader_is_capped_and_symlink_dir(tmp_path: Path) -> None:
    folder = tmp_path / "p"
    folder.mkdir()
    for i in range(100):
        (folder / f"f{i:03}.json").write_text(_doc_json())
    assert len(load_profiles(folder)) <= 64
    link = tmp_path / "l"
    link.symlink_to(tmp_path / "nowhere")
    assert load_profiles(link) == []


def test_slug_collision_keeps_one(tmp_path: Path) -> None:
    for n in ("A B.json", "a_b.json", "a-b.json"):
        (tmp_path / n).write_text(_doc_json())
    assert len(load_profiles(tmp_path)) == 1


@pytest.mark.parametrize("base", ["gen1_2", "ultra", "gen3", "google_tv", "audio"])
def test_unconfirmed_and_no_never_widen(base: str) -> None:
    if base not in devices.PROFILES:
        pytest.skip("no such profile")
    ref = devices.PROFILES[base]
    for out in (Outcome.PLAYED, Outcome.NO_START, Outcome.SKIPPED):
        res = tuple(ClipResult(c.id, out) for c in CLIPS)
        e = build_export(
            model="m", manufacturer=None, cast_type=None, firmware=None, base_profile=base,
            app_version="1", created=DAY, results=res,
        )  # fmt: skip
        p = profile_from_export(e, "user_t")
        assert (p.video, p.audio, p.containers) == (ref.video, ref.audio, ref.containers)
    # all "no": no codec may gain anything
    res = tuple(ClipResult(c.id, Outcome.PLAYED, None, False) for c in CLIPS)
    e = build_export(
        model="m", manufacturer=None, cast_type=None, firmware=None, base_profile=base,
        app_version="1", created=DAY, results=res,
    )  # fmt: skip
    p = profile_from_export(e, "user_t")
    assert {v.codec for v in p.video} <= {v.codec for v in ref.video}
    assert {a.codec for a in p.audio} <= {a.codec for a in ref.audio}
    assert {c.name for c in p.containers} <= {c.name for c in ref.containers}


def test_all_yes_never_allows_hevc_in_mpegts() -> None:
    res = tuple(ClipResult(c.id, Outcome.PLAYED, None, True) for c in CLIPS)
    for base in devices.PROFILES:
        e = build_export(
            model="m", manufacturer=None, cast_type=None, firmware=None, base_profile=base,
            app_version="1", created=DAY, results=res,
        )  # fmt: skip
        p = profile_from_export(e, "user_t")
        for v in p.video:
            if v.codec == "hevc":
                assert "mpegts" not in v.containers and "ts" not in v.containers


def test_fifo_not_blocking(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo") or sys.platform == "win32":
        pytest.skip("posix only")
    os.mkfifo(tmp_path / "x.json")
    sock = socket.socket(socket.AF_UNIX)
    sock.close()
    assert load_profiles(tmp_path) == []


# ----------------------------------------------------------------------
# M11.15 tester: allow-list edges, BOM variants, logger fixture side effects, scan helper.


@pytest.mark.parametrize(
    "text",
    ["Chromecast Audio", "Nest Hub", "1.56.500000", "Chromecast\tUltra", "x" * 24, "(a)", "Alice"],
)
def test_kept(text: str) -> None:
    assert clean_text(text) == " ".join(text.split())


@pytest.mark.parametrize(
    "text",
    [
        "alice-laptop.local", "a%2Fb", "%", "1\uff12\uff13", "\u041f\u0440\u0438\u0432\u0435\u0442",
        "a..b", "1..2", "a.5", "..", "x" * 25, "a" * 64, ("a" * 7 + " ") * 8 + "a",
        "a:b", "ab'c", "1.2.3.4", "a/b", "a\\b", "\u202ea", "a\u200bb", "",
    ],
)  # fmt: skip
def test_dropped(text: str) -> None:
    assert clean_text(text) is None
    assert clean_text(text, default="unknown") == "unknown"


def test_exactly_64_chars_of_words_kept_65_dropped() -> None:
    ok = " ".join(["a"] * 32)  # 63 chars
    assert clean_text(ok) == ok
    assert clean_text(ok + "bb") is None  # 65


def test_bom_variants(tmp_path: Path) -> None:
    doc = _doc_json

    body = doc().encode()
    (tmp_path / "ws.json").write_bytes(b"\xef\xbb\xbf  \n" + body)
    (tmp_path / "mid.json").write_bytes(body[:5] + b"\xef\xbb\xbf" + body[5:])
    (tmp_path / "u16.json").write_bytes(b"\xff\xfe" + doc().encode("utf-16-le"))
    (tmp_path / "plain.json").write_bytes(body)
    got = {p.id for p, _ in load_profiles(tmp_path)}
    assert got == {"user_ws", "user_plain"}
