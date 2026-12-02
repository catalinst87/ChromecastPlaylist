"""M5.6.1: typed settings, validation, the TOML file (core/settings.py)."""

import contextlib
import dataclasses
import json
import logging
import os
import stat
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import commands, errors, tempconfig
from chromecastplaylist.core import settings as s
from chromecastplaylist.core import settings as st
from chromecastplaylist.core.commands import UpdateSettings, command_from_json
from chromecastplaylist.core.encoders import VideoQuality
from chromecastplaylist.core.errors import (
    ChromecastPlaylistError,
    ConfigUnparsableError,
    FfmpegPathInvalidError,
    InvalidDataError,
    LanguageInvalidError,
    PortRangeError,
    SettingsUnwritableError,
    TempCapInvalidError,
    TempCapTooSmallError,
    TempDirNotDirectoryError,
    TempDirNotWritableError,
    WebBindInvalidError,
    WebPinInvalidError,
    WebPortInvalidError,
    WebRootInvalidError,
)
from chromecastplaylist.core.events import SettingsSubset
from chromecastplaylist.core.settings import Settings, StoredSettings, Theme, UiStyle
from chromecastplaylist.core.subtitle_style import STYLE_FILE, SubtitleStyle
from helpers.service import start

FULL = s.Settings(
    audio_languages=("en", "pt-BR", "fre"),
    subtitle_languages=("ro",),
    subtitles_enabled=False,
    web_interface_enabled=True,
    resume_on_play=False,
    on_quit=s.OnQuit.LEAVE_PLAYING,
    theme=s.Theme.DARK,
    ui_style=s.UiStyle.GLASS,
    video_quality=VideoQuality.QUALITY,
    hardware_accel=s.HardwareAccel.VAAPI,
    ffmpeg_path='/opt/ff "mpeg"\\x/bin/ffmpeg',
    server_port_first=9000,
    server_port_last=9010,
    temp_dir="~/Tmp ☃\ttab",
    temp_cap_gib=2.5,
    web_port=9100,
    web_bind="::",
    web_roots=("/media/Films ☃", "/srv/a#b"),
)


def test_defaults() -> None:
    d = s.Settings()
    assert s.validate(d) is d
    assert d.resume_on_play and d.subtitles_enabled and not d.web_interface_enabled
    assert d.on_quit is s.OnQuit.STOP  # a headless serve does not leave the device playing
    assert d.theme is s.Theme.SYSTEM and d.ui_style is s.UiStyle.DEFAULT
    assert (d.server_port_first, d.server_port_last) == (8010, 8010)
    assert d.temp_cap_gib == 20.0 and d.temp_dir == "" and d.ffmpeg_path == ""
    assert SettingsSubset is s.Settings


def test_update_command_names_every_setting_and_the_pin() -> None:
    names = {f.name for f in dataclasses.fields(commands.UpdateSettings)}
    assert names == {f.name for f in dataclasses.fields(s.Settings)} | {"web_pin"}
    assert set(s.TOML_KEYS) == names
    assert "1234" not in repr(commands.UpdateSettings(web_pin="1234"))
    assert "1234" not in repr(s.StoredSettings(web_pin="1234"))


def test_every_new_code_has_user_text() -> None:
    for cls in (
        SettingsUnwritableError,
        LanguageInvalidError,
        FfmpegPathInvalidError,
        WebPortInvalidError,
        WebBindInvalidError,
        WebPinInvalidError,
        WebRootInvalidError,
    ):
        assert issubclass(cls, errors.ConfigError)
        assert cls.code in errors.USER_TEXT


BAD: list[tuple[dict[str, Any], type[Exception]]] = [
    ({"audio_languages": ("english",)}, LanguageInvalidError),
    ({"audio_languages": ("",)}, LanguageInvalidError),
    ({"subtitle_languages": ("e1",)}, LanguageInvalidError),
    ({"subtitle_languages": ("en",) * 33}, LanguageInvalidError),
    ({"server_port_first": 80, "server_port_last": 80}, PortRangeError),
    ({"server_port_first": 9001, "server_port_last": 9000}, PortRangeError),
    ({"server_port_first": True}, PortRangeError),
    ({"web_port": 8010}, WebPortInvalidError),  # the media server's port
    ({"web_port": 1023}, WebPortInvalidError),
    ({"web_port": 65536}, WebPortInvalidError),
    ({"web_port": True}, WebPortInvalidError),
    ({"web_bind": "localhost"}, WebBindInvalidError),
    ({"web_bind": ""}, WebBindInvalidError),
    ({"web_bind": 2130706433}, WebBindInvalidError),
    ({"temp_cap_gib": 0.5}, TempCapTooSmallError),
    ({"temp_cap_gib": float("nan")}, TempCapInvalidError),
    ({"temp_cap_gib": 2.0**60}, TempCapInvalidError),
    ({"temp_dir": "a\x00b"}, TempDirNotDirectoryError),
    ({"temp_dir": "/m/\udce9"}, TempDirNotDirectoryError),  # not writable to the UTF-8 file
    ({"ffmpeg_path": "ffmpeg"}, FfmpegPathInvalidError),
    ({"ffmpeg_path": "/usr/bin/ff\x00"}, FfmpegPathInvalidError),
    ({"web_roots": ("media",)}, WebRootInvalidError),
    ({"web_roots": ("",)}, WebRootInvalidError),
    ({"web_roots": ("~/Videos",)}, WebRootInvalidError),
    ({"web_roots": tuple(f"/m/{n}" for n in range(65))}, WebRootInvalidError),
]


@pytest.mark.parametrize(("change", "error"), BAD)
def test_invalid_values_raise_typed_errors(change: dict[str, Any], error: type[Exception]) -> None:
    with pytest.raises(error) as info:
        s.validate(dataclasses.replace(s.Settings(), **change))
    assert "\x00" not in str(info.value) and "/m/" not in str(info.value)


def test_full_example_is_valid() -> None:
    assert s.validate(FULL) is FULL


@pytest.mark.parametrize("pin", ["", "0000", "123456789012"])
def test_good_pins(pin: str) -> None:
    assert s.check_pin(pin) == pin


@pytest.mark.parametrize("pin", ["123", "1234567890123", "12a4", " 1234", "١٢٣٤", 1234, None])
def test_bad_pins(pin: object) -> None:
    with pytest.raises(WebPinInvalidError):
        s.check_pin(pin)


# ---- file --------------------------------------------------------------------------------


def test_missing_file_gives_the_defaults(tmp_path: Path) -> None:
    assert s.load_settings(tmp_path / "none.toml") == s.StoredSettings()


def test_round_trip_and_private_mode(tmp_path: Path) -> None:
    path = tmp_path / "cfg" / "config.toml"
    stored = s.StoredSettings(FULL, "0042")
    s.save_settings(path, stored)
    assert s.load_settings(path) == stored
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["config.toml"]  # no temp file left
    data = tomllib.loads(path.read_text("utf-8"))
    assert data["temp"] == {"dir": FULL.temp_dir, "cap_gib": 2.5}  # the M11.3 names
    assert data["web"]["pin"] == "0042"


def test_only_changed_values_are_written(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    s.save_settings(path, s.StoredSettings(s.Settings(theme=s.Theme.LIGHT)))
    assert tomllib.loads(path.read_text("utf-8")) == {"ui": {"theme": "light"}}
    s.save_settings(path, s.StoredSettings())
    assert tomllib.loads(path.read_text("utf-8")) == {}


def test_ui_style_round_trip_and_backwards_compatibility(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    # Default is omitted from a fresh config file.
    s.save_settings(path, s.StoredSettings(Settings(ui_style=UiStyle.DEFAULT)))
    assert tomllib.loads(path.read_text("utf-8")) == {}
    # Non-default "glass" is written under [ui] style and round-trips.
    s.save_settings(path, s.StoredSettings(Settings(ui_style=UiStyle.GLASS)))
    assert tomllib.loads(path.read_text("utf-8")) == {"ui": {"style": "glass"}}
    assert s.load_settings(path).settings == Settings(ui_style=UiStyle.GLASS)
    # Coexists cleanly with [ui] theme.
    both = Settings(theme=Theme.DARK, ui_style=UiStyle.GLASS)
    s.save_settings(path, s.StoredSettings(both))
    assert tomllib.loads(path.read_text("utf-8")) == {"ui": {"theme": "dark", "style": "glass"}}
    assert s.load_settings(path).settings == both
    # Existing [ui] theme-only files stay backwards-compatible and default to UiStyle.DEFAULT.
    path.write_text('[ui]\ntheme = "light"\n', "utf-8")
    loaded = s.load_settings(path).settings
    assert loaded.theme is Theme.LIGHT and loaded.ui_style is UiStyle.DEFAULT
    # Explicit [ui] style = "default" loads cleanly and is omitted again on save.
    path.write_text('[ui]\nstyle = "default"\n', "utf-8")
    loaded = s.load_settings(path).settings
    assert loaded.ui_style is UiStyle.DEFAULT
    s.save_settings(path, s.StoredSettings(loaded))
    assert tomllib.loads(path.read_text("utf-8")) == {}


def test_the_written_temp_keys_are_read_by_tempconfig(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    s.save_settings(path, s.StoredSettings(s.Settings(temp_dir="rel", temp_cap_gib=3)))
    got = tempconfig.resolve_temp_settings(env={}, config_file=path)
    assert got.root == tmp_path / "rel" / tempconfig.CUSTOM_SUBDIR
    assert got.cap_bytes == 3 * tempconfig.GIB


def test_file_written_by_m11_3_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[temp]\ndir = "/x"\ncap_gib = "5"\n[other]\nkey = 1\n', "utf-8")
    loaded = s.load_settings(path).settings
    assert (loaded.temp_dir, loaded.temp_cap_gib) == ("/x", 5.0)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("ui = 5\n", ConfigUnparsableError),
        ("[ui]\ntheme = 5\n", ConfigUnparsableError),
        ('[ui]\ntheme = "purple"\n', ConfigUnparsableError),
        ("[ui]\nstyle = 5\n", ConfigUnparsableError),
        ('[ui]\nstyle = "frosted"\n', ConfigUnparsableError),
        ('[playback]\nresume_on_play = "yes"\n', ConfigUnparsableError),
        ("[server]\nport_first = 1.5\n", ConfigUnparsableError),
        ('[languages]\naudio = "en"\n', ConfigUnparsableError),
        ('[languages]\naudio = ["english"]\n', LanguageInvalidError),
        ("[web]\npin = 1234\n", WebPinInvalidError),
        ('[web]\npin = "12"\n', WebPinInvalidError),
        ("[web]\nport = 8010\n", WebPortInvalidError),
        ("[temp]\ndir = 5\n", TempDirNotDirectoryError),
        ('[temp]\ndir = ""\n', TempDirNotDirectoryError),
        ('[temp]\ncap_gib = "x"\n', TempCapInvalidError),
        ("[temp]\ncap_gib = 0.1\n", TempCapTooSmallError),
        ("not toml [\n", ConfigUnparsableError),
    ],
)
def test_bad_file_values(tmp_path: Path, text: str, error: type[Exception]) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text, "utf-8")
    with pytest.raises(error):
        s.load_settings(path)


def test_unwritable_place_is_a_typed_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(SettingsUnwritableError):
        s.save_settings(blocker / "config.toml", s.StoredSettings())


# ---- disk checks of a patch --------------------------------------------------------------


def test_check_paths(tmp_path: Path) -> None:
    old = s.Settings()
    exe = tmp_path / "ffmpeg"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    plain = tmp_path / "plain"
    plain.write_text("")
    good = s.Settings(ffmpeg_path=str(exe), web_roots=(str(tmp_path),), temp_dir="made")
    s.check_paths(old, good, tmp_path)
    assert (tmp_path / "made").is_dir()  # created, as M11.3 does
    for bad, error in [
        (s.Settings(ffmpeg_path=str(plain)), FfmpegPathInvalidError),
        (s.Settings(ffmpeg_path=str(tmp_path)), FfmpegPathInvalidError),
        (s.Settings(web_roots=(str(tmp_path / "gone"),)), WebRootInvalidError),
        (s.Settings(web_roots=(str(plain),)), WebRootInvalidError),
        (s.Settings(temp_dir=str(plain)), TempDirNotDirectoryError),
    ]:
        with pytest.raises(error):
            s.check_paths(old, bad, tmp_path)
    # a stored root that went missing (removable drive) is not checked again
    gone = s.Settings(web_roots=(str(tmp_path / "gone"),))
    s.check_paths(gone, dataclasses.replace(gone, theme=s.Theme.DARK), tmp_path)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a non-root posix user")
def test_check_paths_unwritable_temp_dir(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    try:
        with pytest.raises(TempDirNotWritableError):
            s.check_paths(s.Settings(), s.Settings(temp_dir=str(locked)), tmp_path)
    finally:
        locked.chmod(0o700)


# ----------------------------------------------------------------------
# M5.6 tester round: hostile files, concurrency, PIN leakage, M11.3 precedence, migration edges.

PIN = "5550199"


@pytest.mark.parametrize(
    "text",
    [
        "[ui\ntheme =",  # truncated
        "\x00\xff\xfe",  # binary
        'theme = "dark"\n[ui]\ntheme = 3\n',  # wrong type
        "[web]\nport = 70000\n",
        '[web]\npin = "12"\n',
        "[server]\nport_first = 9100\nport_last = 9000\n",
        "ui = 5\n",  # table is not a table
    ],
)
def test_corrupt_config_raises_a_typed_error_never_a_raw_one(tmp_path: Path, text: str) -> None:
    f = tmp_path / "config.toml"
    f.write_bytes(text.encode("latin-1"))
    with pytest.raises((ChromecastPlaylistError, PortRangeError)):
        st.load_settings(f)


def test_unknown_keys_and_tables_are_ignored(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    f.write_text('[ui]\ntheme = "dark"\nfuture = 1\n[zzz]\nq = 2\n', "utf-8")
    assert st.load_settings(f).settings == Settings(theme=Theme.DARK)


def test_pin_never_in_repr_or_error_text_even_with_a_bad_sibling(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    assert PIN not in repr(StoredSettings(Settings(), PIN)) and PIN not in repr(
        UpdateSettings(web_pin=PIN)
    )
    f = tmp_path / "config.toml"
    core = start(tmp_path, None, settings_file=f)
    try:
        core.send(UpdateSettings(web_pin=PIN, web_bind="nope"))
        core.done()
        assert core.errors() == ["web_bind_invalid"]
        assert not f.exists() and core.service._web_pin == ""
        assert all(PIN not in e.to_json() for e in core.events)
        assert PIN not in caplog.text
    finally:
        core.service.shutdown()


def test_save_is_atomic_0600_and_leaves_nothing(tmp_path: Path) -> None:
    f = tmp_path / "cfg" / "config.toml"
    st.save_settings(f, StoredSettings(Settings(theme=Theme.DARK), PIN))
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    before = f.read_bytes()
    f.parent.chmod(0o500)  # read-only folder: temp file cannot be made
    try:
        if os.access(f.parent, os.W_OK):
            pytest.skip("running as a user that ignores modes")
        with pytest.raises(ChromecastPlaylistError):
            st.save_settings(f, StoredSettings(Settings(theme=Theme.LIGHT)))
    finally:
        f.parent.chmod(0o700)
    assert f.read_bytes() == before
    assert [p.name for p in f.parent.iterdir()] == ["config.toml"]


def test_hostile_strings_round_trip(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    weird = "/a\"b\\c'''d\x01\x1f\x7f\U0001f600é"
    s = Settings(web_roots=(weird,), ffmpeg_path=weird)
    st.save_settings(f, StoredSettings(s))
    assert tomllib.loads(f.read_text("utf-8"))["web"]["roots"] == [weird]
    assert st.load_settings(f).settings == s


def test_surrogate_paths_are_refused() -> None:
    with pytest.raises(ChromecastPlaylistError):
        st.validate(Settings(web_roots=("/a\udc80",)))


@pytest.mark.parametrize(
    "kw",
    [
        {"web_port": 0},
        {"web_port": 65536},
        {"web_port": True},
        {"audio_languages": tuple("ab" for _ in range(33))},
        {"web_roots": tuple(f"/r{i}" for i in range(65))},
        {"temp_cap_gib": float("nan")},
        {"temp_cap_gib": float("inf")},
        {"temp_cap_gib": 0.99},
    ],
)
def test_validation_edges_refuse(kw: dict[str, object]) -> None:
    with pytest.raises((ChromecastPlaylistError, PortRangeError)):
        st.validate(Settings(**kw))  # type: ignore[arg-type]


def test_validation_edges_accept() -> None:
    st.validate(Settings(audio_languages=tuple("ab" for _ in range(32)), temp_cap_gib=1.0))
    st.validate(Settings(web_bind="::1"))
    st.validate(Settings(web_bind="fe80::1%eth0"))
    for pin in ("1234", "123456789012"):
        st.check_pin(pin)
    for pin in ("123", "1234567890123", "12a4", "١٢٣٤", " 1234"):
        with pytest.raises(ChromecastPlaylistError):
            st.check_pin(pin)


def test_concurrent_updates_serialise_and_the_last_file_matches_memory(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    core = start(tmp_path, None, settings_file=f)
    try:
        themes = [Theme.DARK, Theme.LIGHT] * 10

        def fire(t: Theme, i: int) -> None:
            core.send(UpdateSettings(theme=t, audio_languages=(("en", "fr")[i % 2],)))

        ts = [threading.Thread(target=fire, args=(t, i)) for i, t in enumerate(themes)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        core.done()
        assert core.errors() == []
        assert st.load_settings(f).settings == core.snap.settings
    finally:
        core.service.shutdown()


def test_m113_precedence_cli_env_file_unchanged(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    st.save_settings(f, StoredSettings(Settings(temp_dir=str(tmp_path / "file"), temp_cap_gib=7.0)))
    r = tempconfig.resolve_temp_settings(config_file=f, env={})
    assert (
        r.root is not None
        and r.root.is_relative_to(tmp_path / "file")
        and r.cap_bytes == 7 * tempconfig.GIB
    )
    env = {tempconfig.ENV_DIR: str(tmp_path / "env"), tempconfig.ENV_CAP: "5"}
    r = tempconfig.resolve_temp_settings(config_file=f, env=env)
    assert (
        r.root is not None
        and r.root.is_relative_to(tmp_path / "env")
        and r.cap_bytes == 5 * tempconfig.GIB
    )
    r = tempconfig.resolve_temp_settings(
        cli_dir=str(tmp_path / "cli"), cli_cap="3", config_file=f, env=env
    )
    assert (
        r.root is not None
        and r.root.is_relative_to(tmp_path / "cli")
        and r.cap_bytes == 3 * tempconfig.GIB
    )


def test_wire_hostile_update_settings_is_invalid_data_only() -> None:
    for body in (
        {"web_port": "80"},
        {"web_port": 1e400},
        {"theme": "neon"},
        {"ui_style": "frosted"},
        {"ui_style": 1},
        {"web_roots": "/x"},
        {"audio_languages": [1]},
        {"web_pin": 1234},
        {"subtitle_style": {"font_scale": float("nan")}},
        {"subtitle_style": 3},
        {"subtitle_style": {"font_scale": 10**400}},
    ):
        raw = json.dumps({"type": "update_settings", **body})
        with contextlib.suppress(InvalidDataError):
            command_from_json(raw)


# ---- migration edges (M5.6.6) ------------------------------------------------------------


def _old(d: Path, **kw: object) -> Path:
    p = d / STYLE_FILE
    p.write_text(json.dumps(SubtitleStyle(**kw).to_dict()), "utf-8")  # type: ignore[arg-type]
    return p


def test_migration_not_repeated_after_update_and_restart(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    old = _old(tmp_path, font_scale=1.5)
    content = old.read_bytes()
    core = start(tmp_path, None, settings_file=f)
    try:
        assert core.snap.settings.subtitle_style.font_scale == 1.5
        core.send(UpdateSettings(subtitle_style=SubtitleStyle()))
        core.done()
    finally:
        core.service.shutdown()
    assert (tmp_path / (STYLE_FILE + ".migrated")).read_bytes() == content
    again = start(tmp_path, None, settings_file=f)
    try:
        assert again.snap.settings.subtitle_style == SubtitleStyle()
    finally:
        again.service.shutdown()


def test_new_legacy_file_after_migration_is_never_read(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    _old(tmp_path, font_scale=1.5)
    st.load_settings(f)
    _old(tmp_path, font_scale=2.0)
    assert st.load_settings(f).settings.subtitle_style.font_scale == 1.5
    assert (tmp_path / STYLE_FILE).exists()


def test_migrated_marker_without_old_file_is_harmless(tmp_path: Path) -> None:
    (tmp_path / (STYLE_FILE + ".migrated")).write_text("{}", "utf-8")
    assert st.load_settings(tmp_path / "config.toml").settings == Settings()


def test_old_file_as_folder_or_fifo_does_not_block(tmp_path: Path) -> None:
    (tmp_path / STYLE_FILE).mkdir()
    st.load_settings(tmp_path / "config.toml")
    other = tmp_path / "x"
    other.mkdir()
    os.mkfifo(other / STYLE_FILE)
    done = []
    t = threading.Thread(target=lambda: done.append(st.load_settings(other / "config.toml")))
    t.daemon = True
    t.start()
    t.join(5)
    assert done, "load_settings blocked on a FIFO"


def test_migration_keeps_pin_and_other_settings_and_mode(tmp_path: Path) -> None:
    f = tmp_path / "config.toml"
    st.save_settings(f, StoredSettings(Settings(theme=Theme.DARK), PIN))
    f.write_text(f.read_text("utf-8"), "utf-8")
    _old(tmp_path, font_scale=1.5)
    got = st.load_settings(f)
    assert got.web_pin == PIN and got.settings.theme is Theme.DARK
    assert tomllib.loads(f.read_text("utf-8"))["web"]["pin"] == PIN
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
