"""M3.4.2 subtitle style: model validation, the Cast message, the saved setting, the adapter."""

import json
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from chromecastplaylist.core.cast_adapter import LoadRequest, TextTrack, load_message
from chromecastplaylist.core.errors import (
    CastCommandError,
    CastTimeoutError,
    ConfigError,
    InvalidDataError,
)
from chromecastplaylist.core.subtitle_style import (
    EdgeType,
    FontFamily,
    FontStyle,
    SubtitleStyle,
    load_style,
    save_style,
)
from fake_cast import FakeCastAdapter
from helpers.cast_adapter import (
    DEVICE,
    URL,
    VTT,
    Rig,
    _reply_to_get_status,
    make_rig,
    status_data,
)

BIG_YELLOW = SubtitleStyle(1.8, "#ffff00ff", EdgeType.DROP_SHADOW, "#00000099")


def test_default_is_the_look_of_the_device_runs() -> None:
    # M6.16: no fontGenericFamily (TV default), NORMAL style, black at alpha 0 (still no box)
    assert SubtitleStyle().to_message() == {
        "backgroundColor": "#00000000",
        "edgeType": "OUTLINE",
        "edgeColor": "#000000FF",
        "fontScale": 1.0,
        "fontStyle": "NORMAL",
        "foregroundColor": "#FFFFFFFF",
    }


def test_m616_font_and_background_in_the_message() -> None:
    style = SubtitleStyle(
        font_family=FontFamily.SERIF,
        font_style=FontStyle.BOLD_ITALIC,
        background_color="#00000080",
        position_percent=10,
    )
    message = style.to_message()
    assert message["fontGenericFamily"] == "SERIF"
    assert message["fontStyle"] == "BOLD_ITALIC"
    assert message["backgroundColor"] == "#00000080"
    assert not any("line" in k.lower() or "position" in k.lower() for k in message)  # in cues


def test_m616_text_values_become_enums_and_old_dicts_load_defaults() -> None:
    style = SubtitleStyle.from_dict(
        {"font_family": "CURSIVE", "font_style": "ITALIC", "background_color": "#ffffff40"}
    )
    assert style.font_family is FontFamily.CURSIVE and style.font_style is FontStyle.ITALIC
    assert style.background_color == "#FFFFFF40"
    old = {"font_scale": 1.5, "foreground_color": "#FFFF00FF", "edge_type": "RAISED"}
    loaded = SubtitleStyle.from_dict(old)  # an M3.4/M5.6 file: no M6.16 keys
    assert (loaded.font_family, loaded.font_style) == (None, FontStyle.NORMAL)
    assert (loaded.background_color, loaded.position_percent) == ("#00000000", None)
    full = SubtitleStyle(1.2, font_family=FontFamily.CASUAL, position_percent=0)
    assert SubtitleStyle.from_dict(full.to_dict()) == full
    assert SubtitleStyle.from_dict({"font_family": None, "position_percent": None}) == (
        SubtitleStyle()
    )


def test_message_carries_size_colour_and_edge() -> None:
    message = BIG_YELLOW.to_message()
    assert message["fontScale"] == 1.8
    assert message["foregroundColor"] == "#FFFF00FF"  # upper-cased
    assert (message["edgeType"], message["edgeColor"]) == ("DROP_SHADOW", "#00000099")
    message["fontScale"] = 9
    assert BIG_YELLOW.to_message()["fontScale"] == 1.8  # a fresh dict every call


@pytest.mark.parametrize(
    "kwargs",
    [
        {"font_scale": 0.49},
        {"font_scale": 3.01},
        {"font_scale": float("nan")},
        {"font_scale": float("inf")},
        {"font_scale": True},
        {"font_scale": "1.0"},
        {"foreground_color": "#FFF"},
        {"foreground_color": "#FFFFFF"},
        {"foreground_color": "white"},
        {"foreground_color": "#GGGGGGGG"},
        {"foreground_color": "#FFFFFFFF\n"},
        {"edge_color": None},
        {"edge_type": "GLOW"},
        {"edge_type": "outline"},
        {"font_family": "FANTASY"},
        {"font_family": "serif"},
        {"font_family": 1},
        {"font_style": None},
        {"font_style": "OBLIQUE"},
        {"background_color": "#000000"},
        {"background_color": None},
        {"position_percent": -1},
        {"position_percent": 91},
        {"position_percent": 50.0},
        {"position_percent": True},
        {"position_percent": "50"},
    ],
)
def test_bad_values_are_refused(kwargs: dict[str, object]) -> None:
    with pytest.raises(InvalidDataError):
        SubtitleStyle(**kwargs)  # type: ignore[arg-type]


def test_edge_type_from_text_and_int_scale() -> None:
    style = SubtitleStyle(font_scale=2, edge_type="RAISED")  # type: ignore[arg-type]
    assert style.edge_type is EdgeType.RAISED and style.font_scale == 2.0


def test_dict_round_trip_and_partial_data() -> None:
    assert SubtitleStyle.from_dict(BIG_YELLOW.to_dict()) == BIG_YELLOW
    assert SubtitleStyle.from_dict({"font_scale": 1.5, "unknown": 1}) == SubtitleStyle(1.5)
    with pytest.raises(InvalidDataError):
        SubtitleStyle.from_dict(["not", "a", "dict"])


def test_saved_style_is_remembered(tmp_path: Path) -> None:
    path = tmp_path / "cfg" / "subtitle_style.json"
    assert load_style(path) == SubtitleStyle()  # nothing saved yet
    save_style(BIG_YELLOW, path)
    assert load_style(path) == BIG_YELLOW
    save_style(SubtitleStyle(), path)
    assert load_style(path) == SubtitleStyle()
    assert [p.name for p in path.parent.iterdir()] == ["subtitle_style.json"]  # no temp left


def test_default_path_is_in_the_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("chromecastplaylist.core.paths.config_dir", lambda: tmp_path)
    save_style(BIG_YELLOW)
    assert json.loads((tmp_path / "subtitle_style.json").read_text())["font_scale"] == 1.8
    assert load_style() == BIG_YELLOW


@pytest.mark.parametrize(
    "content", [b"{", b"[]", b'{"font_scale": 99}', b'{"edge_type": "GLOW"}', b"\xff\xfe"]
)
def test_unusable_saved_style_falls_back_to_the_default(
    tmp_path: Path, content: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "subtitle_style.json"
    path.write_bytes(content)
    with caplog.at_level(logging.WARNING):
        assert load_style(path) == SubtitleStyle()
    assert "not usable" in caplog.text and str(tmp_path) not in caplog.text


def test_save_failure_is_a_config_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(ConfigError):
        save_style(BIG_YELLOW, blocker / "subtitle_style.json")


# --- in the LOAD and while playing ---------------------------------------------------------------


@pytest.fixture
async def online() -> AsyncIterator[Rig]:
    rig = make_rig()
    await rig.adapter.connect(DEVICE)
    yield rig
    await rig.adapter.disconnect()


def test_load_message_carries_the_chosen_style() -> None:
    request = LoadRequest(URL, "video/mp4", tracks=(TextTrack(100, VTT),), style=BIG_YELLOW)
    assert load_message(request)["media"]["textTrackStyle"] == BIG_YELLOW.to_message()
    assert "textTrackStyle" not in load_message(LoadRequest(URL, "video/mp4"))["media"]
    with pytest.raises(InvalidDataError):
        LoadRequest(URL, "video/mp4", style={"fontScale": 2})  # type: ignore[arg-type]


async def test_set_text_style_edits_the_current_session(online: Rig) -> None:
    online.cast.media_status(status_data(session=1))  # cached: before the last LOAD
    _reply_to_get_status(online.cast, status_data(session=2))
    await online.adapter.set_text_style(BIG_YELLOW)
    assert [m["type"] for m in online.cast.sent] == ["GET_STATUS", "EDIT_TRACKS_INFO"]
    edit = online.cast.sent[1]
    assert edit["mediaSessionId"] == 2
    assert edit["textTrackStyle"] == BIG_YELLOW.to_message()
    assert "activeTrackIds" not in edit  # M0.3 run C: the active track stays as it is


async def test_set_text_style_without_a_session_is_a_command_error(online: Rig) -> None:
    _reply_to_get_status(online.cast, None)
    with pytest.raises(CastCommandError):
        await online.adapter.set_text_style(BIG_YELLOW)
    assert [m["type"] for m in online.cast.sent] == ["GET_STATUS"]


async def test_set_text_style_refuses_a_non_style(online: Rig) -> None:
    with pytest.raises(CastCommandError):
        await online.adapter.set_text_style({"fontScale": 2})  # type: ignore[arg-type]
    assert online.cast.sent == []


async def test_fake_adapter_keeps_the_style() -> None:
    fake = FakeCastAdapter()
    await fake.connect(DEVICE)
    await fake.load(LoadRequest(URL, "video/mp4", style=BIG_YELLOW))
    assert fake.style == BIG_YELLOW
    await fake.set_text_style(SubtitleStyle())
    assert fake.style == SubtitleStyle() and len(fake.loads) == 1
    assert fake.calls[-1] == ("set_text_style", SubtitleStyle())


def test_saved_style_that_is_not_a_regular_file_is_not_read(tmp_path: Path) -> None:
    import os

    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    assert load_style(fifo) == SubtitleStyle()  # returns at once, does not block
    assert load_style(tmp_path) == SubtitleStyle()  # a directory
    big = tmp_path / "big.json"
    big.write_text(" " * (64 * 1024 + 1) + "{}")
    assert load_style(big) == SubtitleStyle()


# ----------------------------------------------------------------------
# M3.4 tester additions: try to break shift_vtt, the delay reload, the style model and its file.


# --- style ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scale", "ok"),
    [(0.5, True), (3.0, True), (0.4999, False), (3.0001, False), (1, True), (3, True), (0, False)],
)
def test_font_scale_edges(scale: float, ok: bool) -> None:
    if ok:
        assert SubtitleStyle(font_scale=scale).font_scale == float(scale)
    else:
        with pytest.raises(InvalidDataError):
            SubtitleStyle(font_scale=scale)


@pytest.mark.parametrize("colour", ["#ffffffff", "#FfFfFfFf"])
def test_colours_are_stored_upper_case(colour: str) -> None:
    assert SubtitleStyle(foreground_color=colour).foreground_color == "#FFFFFFFF"


@pytest.mark.parametrize(
    "colour",
    ["#FFFFFFF", "#FFFFFFFFF", "#ffffffff\n", " #FFFFFFFF", "FFFFFFFF", "#FFFFFFFG", "\uff26" * 8],
)
def test_colour_edges_refused(colour: str) -> None:
    with pytest.raises(InvalidDataError):
        SubtitleStyle(edge_color=colour)


@pytest.mark.parametrize("edge", [5, None, [], {}, "Outline", ""])
def test_edge_type_edges_refused(edge: object) -> None:
    with pytest.raises(InvalidDataError):
        SubtitleStyle(edge_type=edge)  # type: ignore[arg-type]


@pytest.mark.parametrize("data", [None, [], "x", 3, [("font_scale", 1)]])
def test_from_dict_rejects_non_objects(data: object) -> None:
    with pytest.raises(InvalidDataError):
        SubtitleStyle.from_dict(data)


def test_from_dict_ignores_unknown_keys_and_rejects_wrong_types() -> None:
    assert SubtitleStyle.from_dict({"font_scale": 2, "evil": "<script>"}) == SubtitleStyle(2)
    for bad in (
        {"font_scale": "2"},
        {"font_scale": None},
        {"edge_color": 5},
        {"foreground_color": []},
    ):
        with pytest.raises(InvalidDataError):
            SubtitleStyle.from_dict(bad)


def test_huge_integer_font_scale_is_invalid_data_not_overflow() -> None:
    with pytest.raises(InvalidDataError):
        SubtitleStyle(font_scale=10**400)


def test_saved_style_with_a_huge_integer_falls_back_to_the_default(tmp_path: Path) -> None:
    path = tmp_path / "subtitle_style.json"
    path.write_text('{"font_scale": 1' + "0" * 400 + "}")
    assert load_style(path) == SubtitleStyle()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"null",
        b'{"font_scale": NaN}',
        b'{"font_scale": Infinity}',
        b'{"font_scale": -1}',
        b'"x"',
        b"\xef\xbb\xbf{}",
    ],
)
def test_odd_saved_files_fall_back_to_the_default(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "s.json"
    path.write_bytes(content)
    # a BOM-prefixed empty object is not valid JSON for json.loads(str) either: default
    assert load_style(path) == SubtitleStyle()


def test_symlinked_style_file_is_followed_when_regular(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    save_style(SubtitleStyle(2.0), real)
    link = tmp_path / "subtitle_style.json"
    link.symlink_to(real)
    assert load_style(link) == SubtitleStyle(2.0)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    bad = tmp_path / "bad.json"
    bad.symlink_to(fifo)
    assert load_style(bad) == SubtitleStyle()  # does not block


def test_save_into_a_read_only_directory_leaves_no_temp_and_no_path_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as a user that ignores directory permissions")
        with caplog.at_level(logging.DEBUG), pytest.raises(ConfigError) as caught:
            save_style(SubtitleStyle(2.0), ro / "subtitle_style.json")
        assert str(tmp_path) not in str(caught.value) and str(tmp_path) not in caplog.text
    finally:
        ro.chmod(0o700)
    assert list(ro.iterdir()) == []


def test_failed_replace_leaves_the_old_file_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "subtitle_style.json"
    save_style(SubtitleStyle(2.0), path)

    def boom(self: Path, target: object) -> Path:
        raise OSError("disk gone")

    monkeypatch.setattr(Path, "replace", boom)
    with pytest.raises(ConfigError):
        save_style(SubtitleStyle(1.5), path)
    monkeypatch.undo()
    assert load_style(path) == SubtitleStyle(2.0)
    assert [p.name for p in tmp_path.iterdir()] == ["subtitle_style.json"]


def test_save_writes_only_the_style_fields(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    save_style(SubtitleStyle(edge_type=EdgeType.NONE), path)
    assert set(json.loads(path.read_text())) == {
        "font_scale",
        "foreground_color",
        "edge_type",
        "edge_color",
        "font_family",  # M6.16.2: the four fields below were added
        "font_style",
        "background_color",
        "position_percent",
    }


@pytest.mark.parametrize("edge", list(EdgeType))
def test_every_edge_type_round_trips_through_the_file(tmp_path: Path, edge: EdgeType) -> None:
    path = tmp_path / "s.json"
    save_style(SubtitleStyle(edge_type=edge), path)
    assert load_style(path).edge_type is edge


# --- adapter: set_text_style ---------------------------------------------------------------------


async def test_set_text_style_unanswered_status_is_a_timeout() -> None:
    rig: Rig = make_rig()
    await rig.adapter.connect(DEVICE)
    try:
        rig.cast.media_status(status_data())
        rig.cast.answer = False  # GET_STATUS gets no reply
        with pytest.raises(CastTimeoutError):
            await rig.adapter.set_text_style(SubtitleStyle(2.0))
        assert [m["type"] for m in rig.cast.sent] == ["GET_STATUS"]
    finally:
        await rig.adapter.disconnect()


async def test_set_text_style_sends_only_the_style_after_a_stale_session() -> None:
    from helpers.cast_adapter import _reply_to_get_status

    rig: Rig = make_rig()
    await rig.adapter.connect(DEVICE)
    try:
        rig.cast.media_status(status_data(session=7))
        _reply_to_get_status(rig.cast, status_data(session=8))
        style = SubtitleStyle(1.5, "#00FF00FF", EdgeType.RAISED, "#11223344")
        await rig.adapter.set_text_style(style)
        edit = rig.cast.sent[-1]
        assert edit["type"] == "EDIT_TRACKS_INFO" and edit["mediaSessionId"] == 8
        assert set(edit) - {"requestId"} == {"type", "mediaSessionId", "textTrackStyle"}
        assert edit["textTrackStyle"] == style.to_message()
    finally:
        await rig.adapter.disconnect()
