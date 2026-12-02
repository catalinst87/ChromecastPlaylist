"""M5.5: folder import, M3U/M3U8 import and export (core/playlist_files.py)."""

# ruff: noqa: RUF001 - accented, typographic and Cyrillic names are the test data

import os
import stat
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import errors, playlist_files
from chromecastplaylist.core.errors import (
    FolderReadError,
    PlaylistFileEncodingError,
    PlaylistFileError,
    PlaylistFileWriteError,
)
from chromecastplaylist.core.models import PlaylistItem
from chromecastplaylist.core.playlist_files import (
    VIDEO_EXTENSIONS,
    decode_m3u_bytes,
    format_m3u,
    parse_m3u,
    playlist_name,
    read_m3u,
    scan_folder,
    write_m3u,
)
from chromecastplaylist.core.playlists import check_name, new_item
from chromecastplaylist.core.subtitles import decode_subtitle_bytes

ROOT_USER = hasattr(os, "geteuid") and os.geteuid() == 0


def _touch(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


def _rel(root: Path, paths: list[Path]) -> list[str]:
    return [p.relative_to(root).as_posix() for p in paths]


# ---------------------------------------------------------------------------------------------
# Folder import
# ---------------------------------------------------------------------------------------------


def test_scan_is_recursive_and_natural(tmp_path: Path) -> None:
    _touch(
        tmp_path,
        "Season 10/E1.mkv",
        "Season 2/E10.mkv",
        "Season 2/E2.mkv",
        "Season 2/e1.MP4",
        "b.mkv",
        "A.avi",
        "a/nested/deep/x.webm",
    )
    assert _rel(tmp_path, scan_folder(tmp_path)) == [
        "a/nested/deep/x.webm",
        "A.avi",
        "b.mkv",
        "Season 2/e1.MP4",
        "Season 2/E2.mkv",
        "Season 2/E10.mkv",
        "Season 10/E1.mkv",
    ]


def test_scan_filters_media_types(tmp_path: Path) -> None:
    _touch(tmp_path, "a.mkv", "a.srt", "b.mp3", "c.txt", "d.nfo", "e.FLAC", "noext")
    assert _rel(tmp_path, scan_folder(tmp_path)) == ["a.mkv", "b.mp3", "e.FLAC"]
    assert _rel(tmp_path, scan_folder(tmp_path, VIDEO_EXTENSIONS)) == ["a.mkv"]
    assert _rel(tmp_path, scan_folder(tmp_path, {".TXT"})) == ["c.txt"]


def test_scan_skips_hidden_and_non_regular(tmp_path: Path) -> None:
    _touch(tmp_path, ".hidden.mkv", ".git/x.mkv", "ok.mkv")
    (tmp_path / "dir.mkv").mkdir()
    os.mkfifo(tmp_path / "pipe.mkv")
    (tmp_path / "broken.mkv").symlink_to(tmp_path / "missing.mkv")
    assert _rel(tmp_path, scan_folder(tmp_path)) == ["ok.mkv"]


def test_scan_follows_symlinks_once_and_survives_loops(tmp_path: Path) -> None:
    _touch(tmp_path, "real/a.mkv")
    (tmp_path / "real" / "loop").symlink_to(tmp_path)
    (tmp_path / "z_link").symlink_to(tmp_path / "real")
    (tmp_path / "file_link.mkv").symlink_to(tmp_path / "real" / "a.mkv")
    found = _rel(tmp_path, scan_folder(tmp_path))
    assert found == ["file_link.mkv", "real/a.mkv"]


def test_scan_follows_a_symlinked_folder_outside_the_root(tmp_path: Path) -> None:
    _touch(tmp_path, "outside/a.mkv")
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "link").symlink_to(tmp_path / "outside")
    assert _rel(tmp_path / "root", scan_folder(tmp_path / "root")) == ["link/a.mkv"]


@pytest.mark.skipif(ROOT_USER, reason="root reads every folder")
def test_scan_skips_unreadable_subfolders(tmp_path: Path) -> None:
    _touch(tmp_path, "locked/a.mkv", "b.mkv")
    locked = tmp_path / "locked"
    locked.chmod(0)
    try:
        assert _rel(tmp_path, scan_folder(tmp_path)) == ["b.mkv"]
    finally:
        locked.chmod(0o755)


def test_scan_root_errors(tmp_path: Path) -> None:
    with pytest.raises(FolderReadError):
        scan_folder(tmp_path / "missing")
    _touch(tmp_path, "file.mkv")
    with pytest.raises(FolderReadError):
        scan_folder(tmp_path / "file.mkv")


def test_scan_empty_folder(tmp_path: Path) -> None:
    assert scan_folder(tmp_path) == []


def test_scan_unicode_and_non_utf8_names(tmp_path: Path) -> None:
    _touch(tmp_path, "Épisode 2 - ünïcödé.mkv", "日本語 1.mkv")
    raw = os.fsdecode(b"caf\xe9.mkv")  # a Latin-1 name on a UTF-8 system
    (tmp_path / raw).write_bytes(b"x")
    found = scan_folder(tmp_path)
    assert sorted(p.name for p in found) == sorted([raw, "Épisode 2 - ünïcödé.mkv", "日本語 1.mkv"])


def test_scan_relative_root_gives_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _touch(tmp_path, "sub/a.mkv")
    monkeypatch.chdir(tmp_path)
    assert scan_folder(Path("sub")) == [tmp_path / "sub" / "a.mkv"]


# ---------------------------------------------------------------------------------------------
# M3U parsing
# ---------------------------------------------------------------------------------------------


def _summary(items: list[PlaylistItem]) -> list[tuple[str, str | None, float | None]]:
    return [(str(i.path), i.title, i.duration) for i in items]


def test_parse_extinf_relative_absolute_and_comments() -> None:
    text = (
        "#EXTM3U\n"
        "#EXTINF:123,The Title, with comma\n"
        "Season 1/ep1.mkv\n"
        "# a comment\n"
        "#EXTVLCOPT:network-caching=1000\n"
        "\n"
        "/abs/ep2.mkv\n"
        "#EXTINF:-1,Live\n"
        "../up/ep3.mkv\n"
        '#EXTINF:-1 tvg-id="a,b" tvg-name="x",Attr Title\n'
        "./ep4.mkv\n"
        "#EXTINF:12.5,ep5\n"
        "ep5.mkv\n"
    )
    assert _summary(parse_m3u(text, Path("/lists"))) == [
        ("/lists/Season 1/ep1.mkv", "The Title, with comma", 123.0),
        ("/abs/ep2.mkv", None, None),
        ("/up/ep3.mkv", "Live", None),
        ("/lists/ep4.mkv", "Attr Title", None),
        ("/lists/ep5.mkv", None, 12.5),  # a title equal to the file name is not kept
    ]


def test_parse_extinf_only_applies_to_the_next_path() -> None:
    items = parse_m3u("#EXTINF:5,One\na.mkv\nb.mkv\n#EXTINF:7,dangling\n", Path("/l"))
    assert _summary(items) == [("/l/a.mkv", "One", 5.0), ("/l/b.mkv", None, None)]


def test_parse_malformed_extinf_keeps_the_title() -> None:
    items = parse_m3u("#EXTINF:abc,Weird\na.mkv\n#EXTINF:\nb.mkv\n", Path("/l"))
    assert _summary(items) == [("/l/a.mkv", "Weird", None), ("/l/b.mkv", None, None)]


def test_parse_urls_and_line_endings() -> None:
    text = (
        "http://example.invalid/a.mkv\r\n"
        "rtsp://cam/stream\r\n"
        "file:///media/caf%C3%A9%20x.mkv\r\n"
        "FILE://localhost/media/b.mkv\r"
        "file://otherhost/share/c.mkv\n"
        "file:///media/raw%E9.mkv\n"
    )
    assert [str(i.path) for i in parse_m3u(text, Path("/l"))] == [
        "/media/café x.mkv",
        "/media/b.mkv",
        os.fsdecode(b"/media/raw\xe9.mkv"),
    ]


def test_parse_skips_nul_bytes() -> None:
    items = parse_m3u("file:///a%00b.mkv\nc\0d.mkv\nok.mkv\n", Path("/l"))
    assert [str(i.path) for i in items] == ["/l/ok.mkv"]


def test_parse_windows_relative_paths() -> None:
    items = parse_m3u("Season 1\\ep1.mkv\n..\\x.mkv\n", Path("/l/m"))
    assert [str(i.path) for i in items] == ["/l/m/Season 1/ep1.mkv", "/l/x.mkv"]


def test_parse_ids_are_fresh_and_unique() -> None:
    items = parse_m3u("a.mkv\na.mkv\n", Path("/l"))
    assert len({i.item_id for i in items}) == 2


# ---------------------------------------------------------------------------------------------
# Decoding and reading
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "m3u8", "expected"),
    [
        ("café.mkv".encode(), False, "café.mkv"),
        (b"\xef\xbb\xbfcaf\xc3\xa9.mkv", True, "café.mkv"),
        ("café.mkv".encode("utf-16"), False, "café.mkv"),
        (
            "#EXTINF:120,Amélie\nAmélie Poulain - Première partie.mkv\n".encode("cp1252"),
            False,
            "#EXTINF:120,Amélie\nAmélie Poulain - Première partie.mkv\n",
        ),
        (b"caf\xe9.mkv", True, os.fsdecode(b"caf\xe9.mkv")),
    ],
)
def test_decode(data: bytes, m3u8: bool, expected: str) -> None:
    assert decode_m3u_bytes(data, m3u8=m3u8) == expected


def test_decode_failure_has_a_stable_code(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(data: bytes) -> str:
        raise errors.SubtitleEncodingError("x")

    monkeypatch.setattr(playlist_files, "decode_subtitle_bytes", fail)
    with pytest.raises(PlaylistFileEncodingError) as caught:
        decode_m3u_bytes(b"\xff\xfe\xfd", m3u8=False)
    assert caught.value.code == "playlist_file_encoding_unknown"


def test_read_m3u_resolves_against_its_folder(tmp_path: Path) -> None:
    (tmp_path / "lists").mkdir()
    (tmp_path / "lists" / "l.m3u").write_bytes("#EXTINF:3,Café\n../v/é.mkv\n".encode("cp1252"))
    items = read_m3u(tmp_path / "lists" / "l.m3u")
    assert _summary(items) == [(str(tmp_path / "v" / "é.mkv"), "Café", 3.0)]


def test_read_m3u_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(PlaylistFileError):
        read_m3u(tmp_path / "missing.m3u")
    with pytest.raises(PlaylistFileError):
        read_m3u(tmp_path)
    os.mkfifo(tmp_path / "pipe.m3u")
    with pytest.raises(PlaylistFileError):
        read_m3u(tmp_path / "pipe.m3u")  # must not block
    monkeypatch.setattr(playlist_files, "MAX_PLAYLIST_BYTES", 10)
    (tmp_path / "big.m3u8").write_bytes(b"a" * 11)
    with pytest.raises(PlaylistFileError) as caught:
        read_m3u(tmp_path / "big.m3u8")
    assert caught.value.code == "playlist_file_unreadable"
    assert "big" not in str(caught.value)


# ---------------------------------------------------------------------------------------------
# Export and round trip
# ---------------------------------------------------------------------------------------------


def _norm(text: str) -> str:
    return " ".join(text.split())


def _item(
    path: str | Path, title: str | None = None, duration: float | None = None
) -> PlaylistItem:
    item = new_item(Path(path), title)
    return PlaylistItem(item.item_id, item.path, item.title, None, duration)


def test_format_relative_absolute_and_uri() -> None:
    base = Path("/lists")
    text = format_m3u(
        [
            _item("/lists/sub/a.mkv", "A", 61.6),
            _item("/other/b.mkv"),
            _item("/lists/#c.mkv"),
            _item("/lists/ d.mkv"),
            _item("/lists/line\nbreak.mkv", None, 5),
            _item(os.fsdecode(b"/lists/raw\xe9.mkv")),
            _item("/lists/back\\slash.mkv"),
        ],
        base,
    )
    assert text == (
        "#EXTM3U\n"
        "#EXTINF:62,A\n"
        "sub/a.mkv\n"
        "/other/b.mkv\n"
        "/lists/#c.mkv\n"
        "/lists/ d.mkv\n"
        "#EXTINF:5,line break\n"
        "file:///lists/line%0Abreak.mkv\n"
        "file:///lists/raw%E9.mkv\n"
        "/lists/back\\slash.mkv\n"
    )
    text.encode("utf-8")  # always valid UTF-8


def test_round_trip_preserves_order_titles_and_unicode(tmp_path: Path) -> None:
    media = tmp_path / "media"
    names = [
        "Épisode 10.mkv",
        "日本語/第2話.mp4",
        "emoji 🎬.webm",
        "#hash.mkv",
        " lead.mkv",
        "tab\there.mkv",
        "nbsp\u00a0end\u00a0.mkv",
        "sep\u2028line.mkv",
        os.fsdecode(b"latin\xe9.mkv"),
        "back\\slash.mkv",
        "http:/not-a-url.mkv",
    ]
    items = [
        _item(media / n, f"T{i} - ü" if i % 2 else None, i * 10.0 or None)
        for i, n in enumerate(names)
    ]
    items.append(_item(tmp_path.parent / "outside.mkv", "Out"))
    target = media / "list.m3u8"
    media.mkdir()
    write_m3u(items, target)
    back = read_m3u(target)
    assert [i.path for i in back] == [i.path for i in items]
    # titles are written on one line with runs of white space as one space
    assert [i.display_title for i in back] == [
        i.path.stem if i.title is None else _norm(i.title) for i in items
    ]
    assert [i.duration for i in back] == [i.duration for i in items]


def test_round_trip_through_a_moved_folder(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    write_m3u([_item(tmp_path / "a" / "x.mkv")], tmp_path / "a" / "l.m3u")
    (tmp_path / "a").rename(tmp_path / "b")
    assert [i.path for i in read_m3u(tmp_path / "b" / "l.m3u")] == [tmp_path / "b" / "x.mkv"]


def test_write_replaces_atomically_and_keeps_the_mode(tmp_path: Path) -> None:
    target = tmp_path / "l.m3u8"
    target.write_text("old")
    target.chmod(0o600)
    write_m3u([_item(tmp_path / "a.mkv")], target)
    assert target.read_text() == "#EXTM3U\na.mkv\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["l.m3u8"]


def test_write_new_file_mode(tmp_path: Path) -> None:
    write_m3u([], tmp_path / "l.m3u8")
    assert stat.S_IMODE((tmp_path / "l.m3u8").stat().st_mode) == 0o644
    assert (tmp_path / "l.m3u8").read_text() == "#EXTM3U\n"


def test_write_errors_leave_no_temp_file(tmp_path: Path) -> None:
    with pytest.raises(PlaylistFileWriteError) as caught:
        write_m3u([], tmp_path / "missing" / "l.m3u8")
    assert caught.value.code == "playlist_file_unwritable"
    (tmp_path / "dir.m3u8").mkdir()
    with pytest.raises(PlaylistFileWriteError):
        write_m3u([], tmp_path / "dir.m3u8")
    assert [p.name for p in tmp_path.iterdir()] == ["dir.m3u8"]


_NAME = st.text(
    st.characters(exclude_characters="/\x00", exclude_categories=("Cs",)), min_size=1, max_size=20
).filter(lambda s: s not in (".", ".."))


@settings(max_examples=300, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.lists(_NAME, min_size=1, max_size=3),
            st.booleans(),
            st.one_of(st.none(), st.text(max_size=15)),
            st.one_of(st.none(), st.integers(0, 10**6)),
        ),
        max_size=8,
    )
)
def test_round_trip_property(entries: list[tuple[list[str], bool, str | None, int | None]]) -> None:
    base = Path("/base/list dir")
    items = [
        _item((base if inside else Path("/elsewhere")).joinpath(*parts), title, dur)
        for parts, inside, title, dur in entries
    ]
    back = parse_m3u(format_m3u(items, base), base)
    assert [i.path for i in back] == [i.path for i in items]
    assert [i.duration for i in back] == [
        None if i.duration is None else float(i.duration) for i in items
    ]
    for old, new in zip(items, back, strict=True):
        if old.title is None:
            assert new.title is None
        elif _norm(old.display_title):
            assert _norm(new.display_title) == _norm(old.display_title)


# ---------------------------------------------------------------------------------------------
# M5.5.4: Western-European M3U decoding; D1 (normalised root), recursive flag, entry cap
# ---------------------------------------------------------------------------------------------

WESTERN_NAMES = [
    "Épisode 2 – élève",  # the case charset-normalizer read as cp1250 ("élčve")
    "Café",
    "élève",
    "über",
    "ñ",
    "Mädchen größe",
    "Niño año señor",
    "Açaí coração",
    "Øresund æble å",
    "Björk – Jóga",
    "Zoë’s “best”",
    "Fête à la plage",
]


@pytest.mark.parametrize("name", WESTERN_NAMES)
def test_short_cp1252_m3u_reads_as_cp1252(tmp_path: Path, name: str) -> None:
    text = f"#EXTM3U\n#EXTINF:5,{name}\n{name}/01.mkv\n"
    (tmp_path / "l.m3u").write_bytes(text.encode("cp1252"))
    (item,) = read_m3u(tmp_path / "l.m3u")
    assert (item.title, item.path) == (name, tmp_path / name / "01.mkv")


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_utf16_without_bom_is_not_read_as_cp1252(encoding: str) -> None:
    text = "#EXTM3U\n#EXTINF:3,Film é\nfilm é.mkv\n"
    assert decode_m3u_bytes(text.encode(encoding), m3u8=False) == text


def test_long_cyrillic_m3u_keeps_the_detector() -> None:
    text = "#EXTM3U\n" + "".join(
        f"#EXTINF:100,Серия {n}, Война и мир\nВойна и мир/Серия {n}.avi\n" for n in range(20)
    )
    assert decode_m3u_bytes(text.encode("cp1251"), m3u8=False) == text


def test_subtitle_decoder_is_unchanged() -> None:
    """Regression: subtitles keep the detector for Central-European text (cp1250 is common)."""
    polish = "Zażółć gęślą jaźń\n"
    assert decode_subtitle_bytes(polish.encode("cp1250")) == polish
    czech = "Příliš žluťoučký kůň úpěl ďábelské ódy\n"
    assert decode_subtitle_bytes(czech.encode("cp1250"), "cs") == czech
    french = "Épisode 2 – élève\n"
    assert decode_subtitle_bytes(french.encode("cp1252"), "fr") == french


def test_scan_root_with_dotdot_is_normalised(tmp_path: Path) -> None:
    (tmp_path / "show" / "S2").mkdir(parents=True)
    (tmp_path / "show" / "a.mkv").write_bytes(b"")
    (tmp_path / "show" / "S2" / "b.mkv").write_bytes(b"")
    found = scan_folder(tmp_path / "show" / "S2" / "..")
    assert found == [tmp_path / "show" / "a.mkv", tmp_path / "show" / "S2" / "b.mkv"]
    assert found == scan_folder(tmp_path / "show")
    assert scan_folder(tmp_path / "show", recursive=False) == [tmp_path / "show" / "a.mkv"]


def test_scan_entry_cap(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    for n in range(3):
        (tmp_path / "sub" / f"{n}.mkv").write_bytes(b"")
    assert len(scan_folder(tmp_path, limit=4)) == 3  # 1 folder + 3 files
    with pytest.raises(FolderReadError) as caught:
        scan_folder(tmp_path, limit=3)
    assert caught.value.code == "folder_too_large"
    assert str(tmp_path) not in str(caught.value)
    assert len(scan_folder(tmp_path, recursive=False, limit=1)) == 0  # subfolder not entered


@pytest.mark.parametrize(
    ("path", "folder", "expected"),
    [
        (Path("/m/Season 2/.."), True, "m"),
        (Path("/"), True, "Imported"),
        (Path("/m/My list.m3u8"), False, "My list"),
        (Path("/m/a\n\tb .m3u"), False, "a b"),
        (Path(os.fsdecode(b"/m/caf\xe9")), True, "caf?"),
        (Path("/m/" + "x" * 300), True, "x" * 200),
        (Path("/m/.m3u"), False, ".m3u"),
    ],
)
def test_playlist_name(path: Path, folder: bool, expected: str) -> None:
    name = playlist_name(path, folder=folder)
    assert name == expected
    check_name("name", name)


def test_format_m3u_names_writes_no_directory(tmp_path: Path) -> None:
    """M7.8.4: the web download names files only, whatever their folders."""
    from chromecastplaylist.core.playlist_files import format_m3u_names

    items = [
        PlaylistItem("1", tmp_path / "a" / "Film 1.mkv", "Film one", duration=61.4),
        PlaylistItem("2", Path("/elsewhere/deep/b.mp4")),
        PlaylistItem("3", tmp_path / "#odd.mkv"),
        PlaylistItem("4", tmp_path / os.fsdecode(b"bad\xff.mkv")),
    ]
    text = format_m3u_names(items)
    assert text.startswith("#EXTM3U\n#EXTINF:61,Film one\nFilm 1.mkv\nb.mp4\n")
    assert "\n/#odd.mkv\n" in text  # a leading "#" would be a comment line
    assert "file:///bad%FF.mkv" in text
    assert str(tmp_path) not in text and "elsewhere" not in text
    text.encode("utf-8")  # always valid UTF-8


# ----------------------------------------------------------------------
# Tester additions for M5.5: natural order, loops, relative roots, hostile M3U lines.


def test_scan_natural_order_loops_and_relative_root(tmp_path: Path, monkeypatch) -> None:
    for name in ["E1.mkv", "E01.mkv", "E2.mkv", "E10.mkv", "a.MKV", "noext", "b.txt",
                 "Season 10/x.mp4", "Season 2/x.mp4"]:  # fmt: skip
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x")
    (tmp_path / "loop").symlink_to(tmp_path)
    (tmp_path / "dir.mkv").mkdir()
    monkeypatch.chdir(tmp_path)
    got = [
        Path(os.path.normpath(p)).relative_to(tmp_path) for p in scan_folder(Path("Season 2/.."))
    ]  # low defect: raw paths keep ".."
    assert [str(p) for p in got] == [
        "a.MKV", "E01.mkv", "E1.mkv", "E2.mkv", "E10.mkv", "Season 2/x.mp4", "Season 10/x.mp4"
    ]  # fmt: skip


def test_parse_hostile_lines() -> None:
    base = Path("/m")
    text = "file://host/x.mkv\nfile:///a%00b\nhttp://x/y.mp4\n#EXTINF:5\n../../../../x.mkv\n"
    assert [str(i.path) for i in parse_m3u(text, base)] == ["/x.mkv"]


def test_round_trip_odd_names(tmp_path: Path) -> None:
    names = ["#a.mkv", " sp.mkv", "new\nline.mkv", "back\\slash.mkv", "é日本.mkv", "..x/a.mkv"]
    items = [new_item(tmp_path / n, "t\n\tx") for n in names]
    items.append(new_item(Path(os.fsdecode(bytes(tmp_path) + b"/bad\xff.mkv")), None))
    out = tmp_path / "p.m3u8"
    write_m3u(items, out)
    back = read_m3u(out)
    assert [i.path for i in back] == [i.path for i in items]
    assert isinstance(back[0], PlaylistItem)
    assert format_m3u(back, tmp_path).count("#EXTM3U") == 1
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".m3u-")] == []
