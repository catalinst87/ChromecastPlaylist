"""M5.6.2, M5.6.4, M5.6.5: settings through the core (UpdateSettings, file, snapshot, resume).

M9.5.2 merged into this file: ``test_settings_style.py``, ``test_subtitle_position.py``,
``test_subtitle_position_m616_tester.py``.
"""

import asyncio
import dataclasses
import json
import logging
import os
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import messages, tempspace
from chromecastplaylist.core import settings as s
from chromecastplaylist.core.cast_adapter import LoadRequest
from chromecastplaylist.core.commands import (
    LoadFiles,
    Pause,
    Play,
    Seek,
    SelectSubtitle,
    UpdateSettings,
    command_from_json,
    decode_command,
)
from chromecastplaylist.core.errors import (
    CastConnectError,
    ConfigUnparsableError,
    InvalidDataError,
    LanguageInvalidError,
)
from chromecastplaylist.core.events import PlayerState, SettingsChanged
from chromecastplaylist.core.service import CoreService
from chromecastplaylist.core.settings import Settings, Theme, UiStyle
from chromecastplaylist.core.subtitle_delay import shift_vtt, shifted_file
from chromecastplaylist.core.subtitle_style import (
    EdgeType,
    FontFamily,
    FontStyle,
    SubtitleStyle,
    save_style,
)
from chromecastplaylist.core.subtitles import SubtitleCache
from helpers.service import (
    FAST,
    PCore,
    fetch,
    hold_loads,
    media,
    needs_ffmpeg,
    playing,
    position_at,
    start,
    stored,
    wait,
)
from helpers.service import TOP as TOP_M616

PIN = "918273"


def changes(core: PCore) -> list[Settings]:
    return [e.settings for e in core.events if isinstance(e, SettingsChanged)]


def test_update_publishes_saves_and_survives_restart(tmp_path: Path) -> None:
    file = tmp_path / "cfg" / "config.toml"
    core = start(tmp_path, None, settings_file=file)
    try:
        core.send(UpdateSettings(theme=Theme.DARK, audio_languages=("fr",), resume_on_play=False))
        core.done()
        assert changes(core) == [core.snap.settings]
        assert core.snap.settings.theme is Theme.DARK
        assert core.snap.settings.audio_languages == ("fr",)
        assert core.service._resume_on_play is False
        core.send(UpdateSettings(theme=Theme.DARK))  # no change: no event, no write
        core.done()
        assert len(changes(core)) == 1
    finally:
        core.service.shutdown()
    again = start(tmp_path, None, settings_file=file)
    try:
        assert again.snap.settings == core.snap.settings
    finally:
        again.service.shutdown()


def test_update_ui_style_publishes_saves_and_survives_restart(tmp_path: Path) -> None:
    command = UpdateSettings(ui_style=UiStyle.GLASS)
    assert command_from_json(command.to_json()) == command

    file = tmp_path / "cfg" / "config.toml"
    core = start(tmp_path, None, settings_file=file)
    try:
        assert core.snap.settings.ui_style is UiStyle.DEFAULT
        core.send(command)
        core.done()
        assert core.snap.settings.ui_style is UiStyle.GLASS
        assert [c.ui_style for c in changes(core)] == [UiStyle.GLASS]
        assert tomllib.loads(file.read_text("utf-8")) == {"ui": {"style": "glass"}}
        core.send(UpdateSettings(ui_style=UiStyle.GLASS))  # no-op: no extra event
        core.done()
        assert len(changes(core)) == 1
    finally:
        core.service.shutdown()

    again = start(tmp_path, None, settings_file=file)
    try:
        assert again.snap.settings.ui_style is UiStyle.GLASS
        again.send(UpdateSettings(ui_style=UiStyle.DEFAULT))
        again.done()
        assert again.snap.settings.ui_style is UiStyle.DEFAULT
        assert tomllib.loads(file.read_text("utf-8")) == {}
    finally:
        again.service.shutdown()


@pytest.mark.parametrize(
    ("command", "code"),
    [
        (UpdateSettings(audio_languages=("english",)), "language_invalid"),
        (UpdateSettings(web_port=8010), "web_port_invalid"),  # the media server port
        (UpdateSettings(server_port_first=9100, server_port_last=9000), "port_range_invalid"),
        (UpdateSettings(web_bind="my-pc"), "web_bind_invalid"),
        (UpdateSettings(temp_cap_gib=0.2), "temp_cap_too_small"),
        (UpdateSettings(ffmpeg_path="/no/such/ffmpeg"), "ffmpeg_path_invalid"),
        (UpdateSettings(web_roots=("/no/such/folder",)), "web_root_invalid"),
        (UpdateSettings(web_pin="12"), "web_pin_invalid"),
        # one bad value refuses the whole patch
        (UpdateSettings(theme=Theme.DARK, web_bind="x"), "web_bind_invalid"),
    ],
)
def test_invalid_patch_changes_nothing(tmp_path: Path, command: UpdateSettings, code: str) -> None:
    file = tmp_path / "config.toml"
    file.write_text('[ui]\ntheme = "light"\n', "utf-8")
    core = start(tmp_path, None, settings_file=file)
    try:
        before = core.snap.settings
        core.send(command)
        core.done()
        assert core.errors() == [code]
        assert core.snap.settings == before and changes(core) == []
        assert file.read_text("utf-8") == '[ui]\ntheme = "light"\n'
    finally:
        core.service.shutdown()


def test_a_save_failure_changes_nothing(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    core = start(tmp_path, None, settings_file=file)
    try:
        file.mkdir()  # the file's place is taken by a folder: the replace fails
        core.send(UpdateSettings(theme=Theme.DARK))
        core.done()
        assert core.errors() == ["settings_unwritable"]
        assert core.snap.settings == Settings() and changes(core) == []
    finally:
        core.service.shutdown()


def test_without_a_file_changes_live_in_memory(tmp_path: Path) -> None:
    core = start(tmp_path, None)
    try:
        core.send(UpdateSettings(subtitles_enabled=False))
        core.done()
        assert core.snap.settings.subtitles_enabled is False
    finally:
        core.service.shutdown()


def test_pin_is_saved_but_never_published_or_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    file = tmp_path / "config.toml"
    core = start(tmp_path, None, settings_file=file)
    try:
        core.send(UpdateSettings(web_pin=PIN, web_interface_enabled=True))
        core.done()
        assert tomllib.loads(file.read_text("utf-8"))["web"]["pin"] == PIN
        assert core.service._web_pin == PIN
        assert all(PIN not in e.to_json() for e in core.events)
        assert PIN not in core.snap.to_json()
        assert PIN not in caplog.text
        core.send(UpdateSettings(theme=Theme.DARK))  # other changes keep the PIN
        core.done()
        assert tomllib.loads(file.read_text("utf-8"))["web"]["pin"] == PIN
        # removed; M7.4.1: only with the interface off (on, an empty PIN makes a new one)
        core.send(UpdateSettings(web_pin="", web_interface_enabled=False))
        core.done()
        assert "pin" not in tomllib.loads(file.read_text("utf-8")).get("web", {})
    finally:
        core.service.shutdown()
    assert PIN not in caplog.text


def test_constructor_rules(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        CoreService(settings=Settings(), settings_file=tmp_path / "c.toml")
    with pytest.raises(LanguageInvalidError):
        CoreService(settings=Settings(audio_languages=("??",)))
    file = tmp_path / "c.toml"
    file.write_text("[playback]\nresume_on_play = false\n", "utf-8")
    assert CoreService(settings_file=file)._resume_on_play is False
    assert CoreService(settings_file=file, resume_on_play=True)._resume_on_play is True


def played(tmp_path: Path, **options: Any) -> PCore:
    """A core that played ext_sub.mp4 to 6 s and paused there (stored), then left it."""
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / "lib.sqlite3", **options)
    core.connect()
    core.play(media("ext_sub.mp4"))
    position_at(core, 6.0)
    core.send(Pause())
    wait(lambda: core.snap.state is PlayerState.PAUSED)
    core.done()
    assert stored(tmp_path / "lib.sqlite3")[0][4] == pytest.approx(6.0, abs=0.5)
    return core


@needs_ffmpeg
def test_off_play_keeps_the_stored_position_and_on_again_resumes_there(tmp_path: Path) -> None:
    played(tmp_path).service.shutdown()
    core = start(tmp_path, tmp_path / "lib.sqlite3", resume_on_play=False)
    try:
        core.connect()
        core.send(Play())
        wait(lambda: core.adapter.loads and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].start_position == 0.0
        core.done()
        assert stored(tmp_path / "lib.sqlite3")[0][4] == pytest.approx(6.0, abs=0.5)  # M5.6.5
        memory = core.service._playlists[core.service._active or ""]
        assert memory.remembered_at == pytest.approx(6.0, abs=0.5)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_switching_on_at_run_time_resumes_the_old_position(tmp_path: Path) -> None:
    played(tmp_path).service.shutdown()
    core = start(tmp_path, tmp_path / "lib.sqlite3", resume_on_play=False)
    try:
        core.connect()
        core.send(UpdateSettings(resume_on_play=True), Play())
        wait(lambda: core.adapter.loads and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].start_position == pytest.approx(6.0, abs=0.5)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_off_play_after_device_loss_starts_at_0(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    core = start(tmp_path, tmp_path / "lib.sqlite3", reconnect=FAST, resume_on_play=False)
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        position_at(core, 4.0)
        core.adapter.connect_error = CastConnectError("unreachable")
        core.on_loop(core.adapter.simulate_socket_loss)
        wait(lambda: "cast_device_lost" in core.errors(), 15)
        core.adapter.connect_error = None
        wait(lambda: core.snap.state is PlayerState.IDLE, 15)  # reconnected, load released
        assert core.service._resume_at is not None  # the M4.4 kept position is there
        core.send(Play())
        wait(lambda: len(core.adapter.loads) == 2)
        assert core.adapter.loads[-1].start_position == 0.0  # M5.6.4: not used when off
        core.done()
        assert stored(tmp_path / "lib.sqlite3")[0][4] == pytest.approx(4.0, abs=0.5)
    finally:
        core.service.shutdown()


# ---- from test_settings_style.py ---------------------------------------------------
# M5.6.6: the subtitle style in the settings store, the one-time migration of
# ``subtitle_style.json`` (M3.4), ``UpdateSettings(subtitle_style=...)`` and the device.

BIG = SubtitleStyle(1.8, "#FFFF00FF", EdgeType.DROP_SHADOW, "#00000099")


LEGACY = "subtitle_style.json"


MIGRATED = "subtitle_style.json.migrated"


def styled(style: SubtitleStyle) -> s.StoredSettings:
    return s.StoredSettings(s.Settings(subtitle_style=style))


def test_default_style_is_not_written(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    s.save_settings(file, s.StoredSettings())
    assert "subtitles" not in tomllib.loads(file.read_text("utf-8"))
    assert s.load_settings(file).settings.subtitle_style == SubtitleStyle()


def test_style_round_trip_writes_only_changed_fields(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    s.save_settings(file, styled(BIG))
    assert s.load_settings(file).settings.subtitle_style == BIG
    s.save_settings(file, styled(SubtitleStyle(font_scale=2.5)))
    doc = tomllib.loads(file.read_text("utf-8"))
    assert doc["subtitles"]["style"] == {"font_scale": 2.5}  # field names as M3.4
    assert s.load_settings(file).settings.subtitle_style == SubtitleStyle(2.5)


def test_m616_fields_round_trip_and_old_files_load_defaults(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    look = SubtitleStyle(
        font_family=FontFamily.MONOSPACED_SERIF,
        font_style=FontStyle.ITALIC,
        background_color="#FFFFFF80",
        position_percent=0,
    )
    s.save_settings(file, styled(look))
    assert tomllib.loads(file.read_text("utf-8"))["subtitles"]["style"] == {
        "font_family": "MONOSPACED_SERIF",
        "font_style": "ITALIC",
        "background_color": "#FFFFFF80",
        "position_percent": 0,
    }
    assert s.load_settings(file).settings.subtitle_style == look
    file.write_text('[subtitles.style]\nfont_scale = 1.5\nedge_type = "RAISED"\n', "utf-8")
    old = s.load_settings(file).settings.subtitle_style  # written before M6.16
    assert old == SubtitleStyle(1.5, edge_type=EdgeType.RAISED)
    assert (old.font_family, old.position_percent, old.background_color) == (
        None,
        None,
        "#00000000",
    )


@pytest.mark.parametrize(
    "text",
    [
        "[subtitles.style]\nposition_percent = 95\n",
        "[subtitles.style]\nposition_percent = 1.5\n",
        '[subtitles.style]\nfont_family = "FANTASY"\n',
        '[subtitles.style]\nfont_style = "OBLIQUE"\n',
        '[subtitles.style]\nbackground_color = "#000"\n',
    ],
)
def test_m616_bad_fields_in_file_are_unparsable(tmp_path: Path, text: str) -> None:
    file = tmp_path / "config.toml"
    file.write_text(text, "utf-8")
    with pytest.raises(ConfigUnparsableError):
        s.load_settings(file)


def test_style_next_to_other_subtitle_settings(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    stored = s.StoredSettings(s.Settings(subtitles_enabled=False, subtitle_style=BIG), "4321")
    s.save_settings(file, stored)
    assert s.load_settings(file) == stored


def test_hand_written_table_form_loads(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    file.write_text(
        '[subtitles.style]\nfont_scale = 2\nedge_type = "RAISED"\nforeground_color = "#ff0000ff"\n',
        "utf-8",
    )
    style = s.load_settings(file).settings.subtitle_style
    assert style == SubtitleStyle(2.0, "#FF0000FF", EdgeType.RAISED)


@pytest.mark.parametrize(
    "text",
    [
        '[subtitles]\nstyle = "big"\n',
        "[subtitles.style]\nfont_scale = 10\n",
        '[subtitles.style]\nfont_scale = "2"\n',
        '[subtitles.style]\nedge_type = "GLOW"\n',
        '[subtitles.style]\nedge_color = "black"\n',
        "[subtitles.style]\nfont_scale = nan\n",
    ],
)
def test_bad_style_in_file_is_unparsable(tmp_path: Path, text: str) -> None:
    file = tmp_path / "config.toml"
    file.write_text(text, "utf-8")
    with pytest.raises(ConfigUnparsableError):
        s.load_settings(file)


def test_migration_moves_the_style_once_and_keeps_the_old_file(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    file.write_text('[ui]\ntheme = "dark"\n\n[web]\npin = "0042"\n', "utf-8")
    save_style(BIG, tmp_path / LEGACY)
    old_text = (tmp_path / LEGACY).read_text("utf-8")
    stored = s.load_settings(file)
    assert stored.settings.subtitle_style == BIG
    assert stored.settings.theme is s.Theme.DARK and stored.web_pin == "0042"  # kept
    assert not (tmp_path / LEGACY).exists()
    assert (tmp_path / MIGRATED).read_text("utf-8") == old_text  # user data not lost
    doc = tomllib.loads(file.read_text("utf-8"))
    assert doc["subtitles"]["style"]["edge_type"] == "DROP_SHADOW"
    assert doc["web"]["pin"] == "0042"
    # then the old file is never read again: a new one (an older app version) is ignored
    save_style(SubtitleStyle(3.0), tmp_path / LEGACY)
    s.save_settings(file, s.StoredSettings())  # the user went back to the default style
    assert s.load_settings(file).settings.subtitle_style == SubtitleStyle()
    assert (tmp_path / LEGACY).exists()  # left alone


def test_migration_without_a_settings_file_creates_it(tmp_path: Path) -> None:
    save_style(BIG, tmp_path / LEGACY)
    file = tmp_path / "config.toml"
    assert s.load_settings(file).settings.subtitle_style == BIG
    assert s.load_settings(file).settings.subtitle_style == BIG  # from the file now
    assert (file.stat().st_mode & 0o777) == 0o600


def test_style_already_in_the_file_wins(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    s.save_settings(file, styled(SubtitleStyle(2.0)))
    before = file.read_text("utf-8")
    save_style(BIG, tmp_path / LEGACY)
    assert s.load_settings(file).settings.subtitle_style == SubtitleStyle(2.0)
    assert file.read_text("utf-8") == before
    assert (tmp_path / MIGRATED).exists() and not (tmp_path / LEGACY).exists()


@pytest.mark.parametrize("content", ["{not json", json.dumps({"font_scale": 99}), "[]"])
def test_unusable_old_file_gives_the_default_and_is_kept(tmp_path: Path, content: str) -> None:
    (tmp_path / LEGACY).write_text(content, "utf-8")
    file = tmp_path / "config.toml"
    assert s.load_settings(file).settings.subtitle_style == SubtitleStyle()
    assert (tmp_path / MIGRATED).read_text("utf-8") == content


def test_no_old_file_writes_nothing(tmp_path: Path) -> None:
    s.load_settings(tmp_path / "config.toml")
    assert list(tmp_path.iterdir()) == []


def test_failed_save_keeps_the_old_file_for_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_style(BIG, tmp_path / LEGACY)

    def unwritable(path: Path, stored: s.StoredSettings) -> None:
        raise s.SettingsUnwritableError("no")

    monkeypatch.setattr(s, "save_settings", unwritable)
    file = tmp_path / "config.toml"
    assert s.load_settings(file).settings.subtitle_style == BIG  # used for this run
    assert (tmp_path / LEGACY).exists() and not (tmp_path / MIGRATED).exists()
    monkeypatch.undo()
    assert s.load_settings(file).settings.subtitle_style == BIG  # retried, done now
    assert (tmp_path / MIGRATED).exists()


def test_failed_rename_still_uses_the_style(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_style(BIG, tmp_path / LEGACY)

    def refuse(self: Path, target: Path) -> Path:
        raise PermissionError("no")

    monkeypatch.setattr(Path, "rename", refuse)
    file = tmp_path / "config.toml"
    assert s.load_settings(file).settings.subtitle_style == BIG
    assert (tmp_path / LEGACY).exists()
    monkeypatch.undo()
    # next start: the file has the style now, the old one is only renamed
    assert s.load_settings(file).settings.subtitle_style == BIG
    assert (tmp_path / MIGRATED).exists()


def test_update_settings_style_round_trip() -> None:
    command = UpdateSettings(subtitle_style=BIG)
    assert command_from_json(command.to_json()) == command


@pytest.mark.parametrize(
    "style", ["big", [], {"font_scale": 9}, {"edge_type": "GLOW"}, {"font_scale": True}]
)
def test_hostile_style_on_the_wire_is_invalid_data(style: object) -> None:
    data = {"v": messages.PROTOCOL_VERSION, "type": "update_settings", "subtitle_style": style}
    with pytest.raises(InvalidDataError):
        decode_command(data)


def test_update_saves_publishes_and_survives_restart(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    core = start(tmp_path, None, settings_file=file)
    try:
        core.send(UpdateSettings(subtitle_style=BIG))
        core.done()
        assert core.snap.settings.subtitle_style == BIG
        assert [e.settings.subtitle_style for e in core.events if isinstance(e, SettingsChanged)]
        assert core.calls("set_text_style") == []  # nothing on the device
    finally:
        core.service.shutdown()
    again = start(tmp_path, None, settings_file=file)
    try:
        assert again.snap.settings.subtitle_style == BIG
    finally:
        again.service.shutdown()


def test_core_start_migrates_the_old_file(tmp_path: Path) -> None:
    save_style(BIG, tmp_path / LEGACY)
    core = start(tmp_path, None, settings_file=tmp_path / "config.toml")
    try:
        assert core.snap.settings.subtitle_style == BIG
        assert (tmp_path / MIGRATED).exists()
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_loads_carry_the_style_and_a_change_restyles_the_device(tmp_path: Path) -> None:
    core = start(tmp_path, None, settings=s.Settings(subtitle_style=BIG))
    try:
        core.connect()
        core.play(media("ext_sub.mp4"))
        assert core.adapter.loads[-1].style == BIG and core.adapter.loads[-1].tracks
        core.send(UpdateSettings(subtitle_style=SubtitleStyle()))
        wait(lambda: core.calls("set_text_style") == [("set_text_style", SubtitleStyle())])
        assert core.adapter.style == SubtitleStyle()
    finally:
        core.service.shutdown()


# ---- from test_subtitle_position.py ------------------------------------------------
# M6.16.2-3: the subtitle position as a ``line:NN%`` cue setting (reload) next to the live font
# and background changes (``EDIT_TRACKS_INFO``).

VTT = (
    "WEBVTT\n\nNOTE 00:00:01.000 --> 00:00:02.000 line:3%\n\n"
    "1\n00:00:00.500 --> 00:00:01.500 align:start line:10%\nfirst\n\n"
    "00:00:02.000 --> 00:00:04.000\nsecond\n"
)


def timing_lines(vtt: str) -> list[str]:
    return [x for x in vtt.split("\n") if " --> " in x and not x.startswith("NOTE")]


def test_line_is_set_on_every_cue_and_replaces_an_old_one() -> None:
    out = shift_vtt(VTT, 0, line_percent=20)
    assert timing_lines(out) == [
        "00:00:00.500 --> 00:00:01.500 align:start line:20%",
        "00:00:02.000 --> 00:00:04.000 line:20%",
    ]
    assert "NOTE 00:00:01.000 --> 00:00:02.000 line:3%" in out  # a NOTE is not a cue


def test_line_together_with_a_delay() -> None:
    out = shift_vtt(VTT, 1000, line_percent=0)
    assert timing_lines(out)[1] == "00:00:03.000 --> 00:00:05.000 line:0%"


def test_no_line_keeps_the_cue_settings() -> None:
    assert shift_vtt(VTT, 0) == VTT
    assert timing_lines(shift_vtt(VTT, 1000))[0].endswith("align:start line:10%")


@pytest.mark.parametrize("bad", [-1, 101, 5.0, True, "50"])
def test_bad_line_is_refused(bad: object) -> None:
    with pytest.raises(InvalidDataError):
        shift_vtt(VTT, 0, line_percent=bad)  # type: ignore[arg-type]


def test_shifted_file_keys_on_the_line(tmp_path: Path) -> None:
    src = tmp_path / "t.vtt"
    src.write_text(VTT, encoding="utf-8")
    cache = SubtitleCache(tmp_path / "cache")
    assert shifted_file(cache, src, 0) == src  # nothing to do: the file itself
    top, middle = (
        shifted_file(cache, src, 0, line_percent=10),
        shifted_file(cache, src, 0, line_percent=50),
    )
    assert len({src, top, middle}) == 3
    assert "line:50%" in middle.read_text(encoding="utf-8")
    assert shifted_file(cache, src, 0, line_percent=10) == top  # cached


TOP = SubtitleStyle(position_percent=20)


def playing_with_track(tmp_path: Path, style: SubtitleStyle | None = None) -> PCore:
    core = start(tmp_path, None, settings=s.Settings(subtitle_style=style or SubtitleStyle()))
    core.connect()
    core.play(media("ext_sub.mp4"))
    core.send(SelectSubtitle("x:0"))
    wait(lambda: core.adapter.active_tracks == (100,))
    return core


def track_text(core: PCore) -> str:
    return fetch(core.adapter.loads[-1].tracks[0].url)[1].decode()


@needs_ffmpeg
def test_position_change_reloads_with_moved_cues(tmp_path: Path) -> None:
    core = playing_with_track(tmp_path)
    try:
        assert "line:" not in track_text(core)
        loads = len(core.adapter.loads)
        core.send(UpdateSettings(subtitle_style=TOP))
        wait(lambda: len(core.adapter.loads) == loads + 1)
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        request = core.adapter.loads[-1]
        assert request.style == TOP and request.active_track_ids == (100,)
        assert all(x.endswith(" line:20%") for x in timing_lines(track_text(core)))
        assert core.calls("set_text_style") == []  # the LOAD carries the style
        core.send(UpdateSettings(subtitle_style=SubtitleStyle()))  # back to TV default
        wait(lambda: len(core.adapter.loads) == loads + 2)
        assert "line:" not in track_text(core)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_font_and_background_are_live(tmp_path: Path) -> None:
    core = playing_with_track(tmp_path)
    try:
        loads = len(core.adapter.loads)
        look = SubtitleStyle(
            font_family=FontFamily.SERIF,
            font_style=FontStyle.BOLD,
            background_color="#00000080",
        )
        core.send(UpdateSettings(subtitle_style=look))
        wait(lambda: core.calls("set_text_style") == [("set_text_style", look)])
        core.done()
        assert len(core.adapter.loads) == loads and core.adapter.style == look
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_first_load_carries_the_saved_position(tmp_path: Path) -> None:
    core = playing_with_track(tmp_path, TOP)
    try:
        assert core.adapter.loads[-1].style == TOP
        assert all(x.endswith(" line:20%") for x in timing_lines(track_text(core)))
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_position_with_subtitles_off_waits_for_the_next_track(tmp_path: Path) -> None:
    core = playing_with_track(tmp_path)
    try:
        core.send(SelectSubtitle(None))
        wait(lambda: core.adapter.active_tracks == ())
        loads = len(core.adapter.loads)
        core.send(UpdateSettings(subtitle_style=TOP))
        core.done()
        assert len(core.adapter.loads) == loads  # saved, no reload
        assert core.snap.settings.subtitle_style == TOP
        core.send(SelectSubtitle("x:0"))  # the served cues are old: reload, not a track switch
        wait(lambda: len(core.adapter.loads) == loads + 1)
        assert core.adapter.loads[-1].active_track_ids == (100,)
        assert all(x.endswith(" line:20%") for x in timing_lines(track_text(core)))
        core.send(SelectSubtitle(None))
        wait(lambda: core.adapter.active_tracks == ())
        core.send(SelectSubtitle("x:0"))  # same position as served: a plain switch
        wait(lambda: core.adapter.active_tracks == (100,))
        assert len(core.adapter.loads) == loads + 1
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_style_changed_during_the_reload_reaches_the_device(tmp_path: Path) -> None:
    core = playing_with_track(tmp_path)
    try:
        hold = threading.Event()
        held = threading.Event()
        real_load = core.adapter.load

        async def slow_load(request: LoadRequest) -> None:
            if hold.is_set():
                held.set()
                while hold.is_set():  # noqa: ASYNC110 - set from the test thread
                    await asyncio.sleep(0.01)
            await real_load(request)

        core.adapter.load = slow_load  # type: ignore[method-assign]
        loads = len(core.adapter.loads)
        hold.set()
        core.send(UpdateSettings(subtitle_style=TOP))
        assert held.wait(10)
        wait(lambda: core.snap.state is PlayerState.LOADING)
        newest = dataclasses.replace(TOP, font_family=FontFamily.CASUAL)
        core.send(UpdateSettings(subtitle_style=newest))  # live, while the LOAD is out
        core.done()
        hold.clear()
        wait(lambda: len(core.adapter.loads) == loads + 1)
        assert core.adapter.loads[-1].style == TOP  # read when the LOAD went out
        wait(lambda: core.adapter.style == newest)  # then corrected after its first status
        assert core.calls("set_text_style")[-1] == ("set_text_style", newest)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_paused_seek_seek_during_the_reload_stays_paused(tmp_path: Path) -> None:
    """M6.16 D1, seek path: a second Seek while the first restart is LOADING keeps the pause."""
    core = start(tmp_path, None)
    try:
        core.connect()
        core.play(media("audio_two_lang.mkv"))
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        hold, held = threading.Event(), threading.Event()
        real_load = core.adapter.load

        async def slow_load(request: LoadRequest) -> None:
            if hold.is_set():
                held.set()
                while hold.is_set():  # noqa: ASYNC110 - set from the test thread
                    await asyncio.sleep(0.01)
            await real_load(request)

        core.adapter.load = slow_load  # type: ignore[method-assign]
        hold.set()
        core.send(Seek(3.0))
        assert held.wait(10)
        wait(lambda: core.snap.state is PlayerState.LOADING)
        core.send(Seek(5.0))
        core.done()
        hold.clear()
        wait(lambda: core.service._loading() is False)
        core.done()
        assert core.adapter.loads[-1].autoplay is False
        assert core.snap.state is PlayerState.PAUSED
    finally:
        core.service.shutdown()


# ---- from test_subtitle_position_m616_tester.py ------------------------------------
# M6.16.2-3 tester: settings migration edges, cue-rewrite edges and the position reload rule
# (paused, burn-in, nothing loaded, mixed change, rapid changes, privacy).


@pytest.mark.parametrize(
    "text",
    [
        '[subtitles.style]\nfont_family = ""\n',
        "[subtitles.style]\nposition_percent = true\n",
        "[subtitles.style]\nposition_percent = -5\n",
        '[subtitles.style]\nposition_percent = "50"\n',
        '[subtitles.style]\nbackground_color = "#00000000\\n"\n',
        '[subtitles.style]\nbackground_color = "#0000000"\n',
        '[subtitles.style]\nfont_style = "bold"\n',
    ],
)
def test_bad_new_fields_in_the_file_are_unparsable(tmp_path: Path, text: str) -> None:
    file = tmp_path / "config.toml"
    file.write_text(text, "utf-8")
    with pytest.raises(ConfigUnparsableError):
        s.load_settings(file)


def test_toml_minus_zero_is_the_top(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    file.write_text("[subtitles.style]\nposition_percent = -0\n", "utf-8")  # TOML: the integer 0
    assert s.load_settings(file).settings.subtitle_style.position_percent == 0


def test_m34_json_migration_gives_the_new_defaults(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    old = {"font_scale": 1.5, "foreground_color": "#FFFF00FF", "edge_type": "RAISED"}
    (tmp_path / "subtitle_style.json").write_text(json.dumps(old), "utf-8")
    style = s.load_settings(file).settings.subtitle_style
    assert (style.font_scale, style.foreground_color) == (1.5, "#FFFF00FF")
    assert style.font_family is None and style.font_style is FontStyle.NORMAL
    assert (style.background_color, style.position_percent) == ("#00000000", None)


def test_defaults_are_not_written_to_the_file(tmp_path: Path) -> None:
    file = tmp_path / "config.toml"
    s.save_settings(file, s.StoredSettings(s.Settings(), "1234"))
    assert "style" not in file.read_text("utf-8")
    assert s.load_settings(file).settings.subtitle_style == SubtitleStyle()


def test_crlf_and_other_settings_are_kept() -> None:
    vtt = (
        "WEBVTT\r\n\r\nSTYLE\r\n::cue { color: red }\r\n\r\n"
        "a\r\n00:00:01.000 --> 00:00:02.000 position:30% align:end line:5%,end size:50%\r\nx\r\n"
    )
    out = shift_vtt(vtt, 0, line_percent=45)
    assert "\r" not in out
    assert "a\n00:00:01.000 --> 00:00:02.000 position:30% align:end size:50% line:45%\nx" in out
    assert "STYLE\n::cue { color: red }" in out
    assert out.count("line:") == 1


def test_delay_and_line_cache_keys_do_not_collide(tmp_path: Path) -> None:
    src = tmp_path / "t.vtt"
    src.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\n", encoding="utf-8")
    cache = SubtitleCache(tmp_path / "cache")
    made = {
        shifted_file(cache, src, 1000),
        shifted_file(cache, src, 1000, line_percent=10),
        shifted_file(cache, src, 0, line_percent=10),
        shifted_file(cache, src, 10, line_percent=100),
        shifted_file(cache, src, 100, line_percent=10),
    }
    assert len(made) == 5
    both = shifted_file(cache, src, 1000, line_percent=10).read_text("utf-8")
    assert "00:00:02.000 --> 00:00:03.000 line:10%" in both


@needs_ffmpeg
def test_paused_position_reload_stays_paused(tmp_path: Path) -> None:
    core = playing(tmp_path)
    try:
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        loads = len(core.adapter.loads)
        core.send(UpdateSettings(subtitle_style=TOP_M616))
        wait(lambda: len(core.adapter.loads) == loads + 1)
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        assert core.adapter.loads[-1].autoplay is False
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_paused_second_position_change_during_the_reload_stays_paused(tmp_path: Path) -> None:
    """Two quick position edits while paused: the second reload starts in LOADING."""
    core = playing(tmp_path)
    try:
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        hold, held = threading.Event(), threading.Event()
        real_load = core.adapter.load

        async def slow_load(request: LoadRequest) -> None:
            if hold.is_set():
                held.set()
                while hold.is_set():  # noqa: ASYNC110 - set from the test thread
                    await asyncio.sleep(0.01)
            await real_load(request)

        core.adapter.load = slow_load  # type: ignore[method-assign]
        hold.set()
        core.send(UpdateSettings(subtitle_style=TOP_M616))
        assert held.wait(10)
        wait(lambda: core.snap.state is PlayerState.LOADING)
        core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=60)))
        core.done()
        hold.clear()
        wait(lambda: core.service._loading() is False)
        core.done()
        assert core.adapter.loads[-1].style.position_percent == 60
        assert "line:60%" in track_text(core)
        assert core.adapter.loads[-1].autoplay is False  # the user paused
        assert core.snap.state is PlayerState.PAUSED
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_position_and_font_in_one_update_is_one_reload_without_a_live_send(
    tmp_path: Path,
) -> None:
    core = playing(tmp_path)
    try:
        wait(lambda: core.adapter.active_tracks == (100,))
        loads, sends = len(core.adapter.loads), len(core.calls("set_text_style"))
        both = SubtitleStyle(position_percent=0, font_family=FontFamily.SERIF)
        core.send(UpdateSettings(subtitle_style=both))
        wait(lambda: len(core.adapter.loads) == loads + 1)
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        core.done()
        assert len(core.adapter.loads) == loads + 1
        assert len(core.calls("set_text_style")) == sends
        assert core.adapter.style == both
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_rapid_position_changes_end_with_the_newest_cues(tmp_path: Path) -> None:
    core = playing(tmp_path)
    try:
        wait(lambda: core.adapter.active_tracks == (100,))
        for p in (10, 30, 50, 70, 90):
            core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=p)))
        core.done()
        wait(lambda: core.service._loading() is False and core.snap.state is PlayerState.PLAYING)
        assert core.adapter.loads[-1].style.position_percent == 90
        assert core.adapter.loads[-1].active_track_ids == (100,)
        assert "line:90%" in track_text(core)
        assert not core.errors()
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_burned_in_track_position_change_is_only_saved(tmp_path: Path) -> None:
    core = playing(tmp_path, "sub_pgs.mkv", None)
    try:
        loads = len(core.adapter.loads)
        core.send(SelectSubtitle("s:2"))
        wait(lambda: len(core.adapter.loads) == loads + 1)
        wait(lambda: core.snap.state is PlayerState.PLAYING)
        loads = len(core.adapter.loads)
        core.send(UpdateSettings(subtitle_style=TOP_M616))
        core.done()
        assert len(core.adapter.loads) == loads
        assert core.snap.settings.subtitle_style == TOP_M616
    finally:
        core.service.shutdown()


def test_nothing_loaded_or_no_device_is_only_saved(tmp_path: Path) -> None:
    core = start(tmp_path, None)
    try:
        core.send(UpdateSettings(subtitle_style=TOP_M616))  # no device
        core.done()
        assert core.snap.settings.subtitle_style == TOP_M616
        core.connect()
        core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=40)))  # no item
        core.done()
        assert core.adapter.loads == [] and core.calls("set_text_style") == []
        assert not core.errors()
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_position_reload_logs_no_paths_at_info(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    core = playing(tmp_path)
    try:
        wait(lambda: core.adapter.active_tracks == (100,))
        loads = len(core.adapter.loads)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="chromecastplaylist"):
            core.send(UpdateSettings(subtitle_style=TOP_M616))
            wait(lambda: len(core.adapter.loads) == loads + 1)
            core.done()
        info = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
        assert info
        folder = str(media("ext_sub.mp4").parent)
        assert not any(folder in m or str(tmp_path) in m for m in info), info
    finally:
        core.service.shutdown()


def second_change_in_loading(core: PCore, between: object | None = None) -> None:
    """Position 20 (held in LOADING), optional command, position 60, then release."""
    hold, held = hold_loads(core)
    hold.set()
    core.send(UpdateSettings(subtitle_style=TOP_M616))
    assert held.wait(10)
    wait(lambda: core.snap.state is PlayerState.LOADING)
    if between is not None:
        core.send(between)  # type: ignore[arg-type]
        core.done()
    core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=60)))
    core.done()
    hold.clear()
    wait(lambda: core.service._loading() is False)
    core.done()
    assert core.adapter.loads[-1].style.position_percent == 60
    assert "line:60%" in track_text(core)


@needs_ffmpeg
def test_playing_second_position_change_during_the_reload_still_plays(tmp_path: Path) -> None:
    core = playing(tmp_path)
    try:
        wait(lambda: core.adapter.active_tracks == (100,))
        second_change_in_loading(core)
        assert core.adapter.loads[-1].autoplay is True
        wait(lambda: core.snap.state is PlayerState.PLAYING)
    finally:
        core.service.shutdown()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("between", "autoplay", "state"),
    [(Pause(), False, PlayerState.PAUSED), (Play(), True, PlayerState.PLAYING)],
    ids=["pause", "play"],
)
def test_pause_or_play_in_loading_of_a_paused_reload_decides_the_next_load(
    tmp_path: Path, between: object, autoplay: bool, state: PlayerState
) -> None:
    """M6.18.3 (was: ignored): the press in LOADING overrides the autoplay of the next LOAD."""
    core = playing(tmp_path)
    try:
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        second_change_in_loading(core, between)
        assert core.adapter.loads[-1].autoplay is autoplay
        wait(lambda: core.snap.state is state)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_pause_in_loading_of_a_playing_reload_pauses(tmp_path: Path) -> None:
    """M6.18.3 (was: ignored): the second reload's LOAD carries the Pause."""
    core = playing(tmp_path)
    try:
        wait(lambda: core.adapter.active_tracks == (100,))
        second_change_in_loading(core, Pause())
        assert core.adapter.loads[-1].autoplay is False
        wait(lambda: core.snap.state is PlayerState.PAUSED)
    finally:
        core.service.shutdown()


@needs_ffmpeg
def test_new_item_opened_while_paused_then_position_change_in_loading_plays(
    tmp_path: Path,
) -> None:
    core = playing(tmp_path)
    try:
        core.send(Pause())
        wait(lambda: core.snap.state is PlayerState.PAUSED)
        hold, held = hold_loads(core)
        hold.set()
        loads = len(core.adapter.loads)
        core.send(LoadFiles((media("ext_sub.mp4"),)))
        assert held.wait(10)
        wait(lambda: core.snap.state is PlayerState.LOADING)
        core.send(UpdateSettings(subtitle_style=SubtitleStyle(position_percent=60)))
        core.done()
        hold.clear()
        wait(lambda: core.service._loading() is False)
        core.done()
        assert len(core.adapter.loads) > loads  # the held open LOAD is superseded by the reload
        assert core.adapter.loads[-1].style.position_percent == 60
        assert core.adapter.loads[-1].autoplay is True  # a new item plays
        wait(lambda: core.snap.state is PlayerState.PLAYING)
    finally:
        core.service.shutdown()


# ---- BF11.2: the default tool lookup follows the core's own ffmpeg_path setting -------------


@pytest.mark.skipif(os.name != "posix", reason="fake tools are shell-free scripts")
def test_default_tool_lookup_follows_the_ffmpeg_path_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # CoreDeps(tools=None): the configured ffmpeg; a changed setting is used at the next
    # lookup; an empty setting is the plain PATH lookup (as find_tools_async was).
    from chromecastplaylist.core.service import CoreDeps
    from fake_cast import FakeCastAdapter, FakeDiscovery
    from helpers.cli import fake_ffmpeg_dir

    chosen = fake_ffmpeg_dir(tmp_path / "chosen")
    other = fake_ffmpeg_dir(tmp_path / "other")
    on_path = fake_ffmpeg_dir(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(on_path.parent))
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter),
        settings=Settings(ffmpeg_path=str(chosen)),
    )
    service.start()
    try:
        assert asyncio.run(service._get_tools()).ffmpeg == str(chosen)
        service.dispatch(UpdateSettings(ffmpeg_path=str(other)))
        assert service.flush()
        assert asyncio.run(service._get_tools()).ffmpeg == str(other)
        service.dispatch(UpdateSettings(ffmpeg_path=""))
        assert service.flush()
        assert asyncio.run(service._get_tools()).ffmpeg == str(on_path)
    finally:
        service.shutdown()
