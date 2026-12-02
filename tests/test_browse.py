# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""core/browse.py: allow-listed library browser (M5.7)."""

import os
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core import browse
from chromecastplaylist.core.browse import EntryKind, list_dir, list_roots, resolve
from chromecastplaylist.core.errors import (
    BrowseError,
    BrowseNotFoundError,
    BrowseNotLoadableError,
    BrowsePathInvalidError,
    BrowseUnreadableError,
    InvalidDataError,
)
from helpers.browse import IS_ROOT, lib  # noqa: F401


def names(page: browse.BrowsePage) -> list[str]:
    return [e.name for e in page.entries]


def test_roots_expose_names_and_ids_only(tmp_path: Path) -> None:
    roots = list_roots([str(tmp_path / "Films"), "/"])
    assert [(r.id, r.name) for r in roots] == [(0, "Films"), (1, "/")]


def test_listing_order_kinds_and_hiding(lib: tuple[list[str], Path]) -> None:
    roots, _ = lib
    page = list_dir(roots, 0)
    assert names(page) == [
        "in_dir",
        "Season 2",
        "Season 10",
        "Episode 2.mkv",
        "Episode 10.mkv",
        "in_link.mkv",
        "list.m3u8",
        "notes.txt",
        "song.MP3",
    ]
    kinds = {e.name: e.kind for e in page.entries}
    assert kinds["Season 2"] == EntryKind.DIR
    assert kinds["in_dir"] == EntryKind.DIR
    assert kinds["Episode 2.mkv"] == EntryKind.MEDIA
    assert kinds["song.MP3"] == EntryKind.MEDIA
    assert kinds["list.m3u8"] == EntryKind.PLAYLIST
    assert kinds["notes.txt"] == EntryKind.OTHER
    sizes = {e.name: e.size for e in page.entries}
    assert sizes["Episode 2.mkv"] == 5 and sizes["Season 2"] is None
    assert (page.root, page.path, page.offset, page.total, page.truncated) == (0, "", 0, 9, False)


def test_subfolder_paths_are_relative_and_normalised(lib: tuple[list[str], Path]) -> None:
    roots, root = lib
    page = list_dir(roots, 0, "./Season 2//")
    assert page.path == "Season 2"
    assert [(e.name, e.path) for e in page.entries] == [("e1.mp4", "Season 2/e1.mp4")]
    assert str(root) not in repr(page)
    assert resolve(roots, 0, page.entries[0].path) == root / "Season 2" / "e1.mp4"


@pytest.mark.parametrize(
    "rel",
    ["..", "../", "../outside", "a/../..", "Season 2/../../outside", "./..", "Season 2/..", "/.."],
)
def test_dotdot_is_refused(lib: tuple[list[str], Path], rel: str) -> None:
    roots, _ = lib
    with pytest.raises(BrowsePathInvalidError):
        list_dir(roots, 0, rel)
    with pytest.raises(BrowsePathInvalidError):
        resolve(roots, 0, rel)


@pytest.mark.parametrize("rel", ["/etc/passwd", "/", "//etc", "/Episode 2.mkv"])
def test_absolute_paths_are_refused(lib: tuple[list[str], Path], rel: str) -> None:
    roots, _ = lib
    with pytest.raises(BrowsePathInvalidError):
        resolve(roots, 0, rel)


@pytest.mark.parametrize("rel", ["a\0b", "x" * (browse.MAX_PATH_CHARS + 1), b"..", None, 3])
def test_unusable_text_is_refused(lib: tuple[list[str], Path], rel: object) -> None:
    roots, _ = lib
    with pytest.raises(BrowsePathInvalidError):
        resolve(roots, 0, rel)  # type: ignore[arg-type]


@pytest.mark.parametrize("rel", ["\ud800", "a/\udbff", "Season 2/\ud800x"])
def test_unencodable_surrogates_are_refused(lib: tuple[list[str], Path], rel: str) -> None:
    roots, _ = lib
    with pytest.raises(BrowsePathInvalidError):
        resolve(roots, 0, rel)
    with pytest.raises(BrowsePathInvalidError):
        list_dir(roots, 0, rel)


@pytest.mark.parametrize(
    "rel", ["%2e%2e", "%2e%2e%2foutside", "..%2f..%2fetc", "%252e%252e", "..\\outside", "‥"]
)
def test_encoded_variants_are_plain_names(lib: tuple[list[str], Path], rel: str) -> None:
    """No decoding in the core: these are file names that do not exist under the root."""
    if os.name == "nt" and "\\" in rel:
        pytest.skip("a separator on Windows")
    roots, _ = lib
    with pytest.raises(BrowseNotFoundError):
        resolve(roots, 0, rel)


@pytest.mark.parametrize(
    "rel", ["esc_file.mkv", "esc_dir", "esc_dir/secret.mkv", "esc_dir/dir", "loop", "broken.mkv"]
)
def test_escaping_or_broken_links_are_not_found(lib: tuple[list[str], Path], rel: str) -> None:
    roots, _ = lib
    with pytest.raises(BrowseNotFoundError):
        resolve(roots, 0, rel)
    with pytest.raises(BrowseNotFoundError):
        list_dir(roots, 0, rel)


def test_links_inside_the_root_work(lib: tuple[list[str], Path]) -> None:
    roots, root = lib
    assert resolve(roots, 0, "in_link.mkv") == root / "Episode 2.mkv"
    assert names(list_dir(roots, 0, "in_dir")) == ["e1.mp4"]
    assert resolve(roots, 0, "in_dir/e1.mp4") == root / "Season 2" / "e1.mp4"


def test_a_root_that_is_a_link_is_followed(lib: tuple[list[str], Path], tmp_path: Path) -> None:
    _, root = lib
    link = tmp_path / "rootlink"
    link.symlink_to(root)
    assert resolve([str(link)], 0, "Episode 2.mkv") == root / "Episode 2.mkv"
    with pytest.raises(BrowseNotFoundError):
        resolve([str(link)], 0, "esc_file.mkv")


def test_a_sibling_with_the_root_as_prefix_is_outside(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib2").mkdir()
    (tmp_path / "lib2" / "a.mkv").write_bytes(b"x")
    (tmp_path / "lib" / "l.mkv").symlink_to(tmp_path / "lib2" / "a.mkv")
    with pytest.raises(BrowseNotFoundError):
        resolve([str(tmp_path / "lib")], 0, "l.mkv")


@pytest.mark.parametrize("rel", [".hidden.mkv", ".hiddendir", "Season 2/.x", "..."])
def test_hidden_entries_are_not_found(lib: tuple[list[str], Path], rel: str) -> None:
    roots, _ = lib
    with pytest.raises(BrowseNotFoundError):
        resolve(roots, 0, rel)


@pytest.mark.parametrize("root_id", [-1, 1, 99, True, "0", None])
def test_unknown_root_is_not_found(lib: tuple[list[str], Path], root_id: object) -> None:
    roots, _ = lib
    with pytest.raises(BrowseNotFoundError):
        list_dir(roots, root_id)  # type: ignore[arg-type]


def test_missing_root_and_missing_entry(lib: tuple[list[str], Path], tmp_path: Path) -> None:
    roots, _ = lib
    with pytest.raises(BrowseNotFoundError):
        list_dir([str(tmp_path / "gone")], 0)
    with pytest.raises(BrowseNotFoundError):
        resolve(roots, 0, "nope.mkv")
    with pytest.raises(BrowseNotFoundError):
        list_dir(roots, 0, "Episode 2.mkv")  # a file is not a folder
    with pytest.raises(BrowseNotFoundError):
        resolve(roots, 0, "Episode 2.mkv/x")


def test_loadable_kinds(lib: tuple[list[str], Path]) -> None:
    roots, root = lib
    assert resolve(roots, 0, "") == root
    assert resolve(roots, 0, "Season 2") == root / "Season 2"
    assert resolve(roots, 0, "list.m3u8") == root / "list.m3u8"
    with pytest.raises(BrowseNotLoadableError):
        resolve(roots, 0, "notes.txt")
    with pytest.raises(BrowseNotLoadableError):
        resolve(roots, 0, "Season 2", kinds={EntryKind.MEDIA})
    assert resolve(roots, 0, "notes.txt", kinds=set(EntryKind)) == root / "notes.txt"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs")
def test_a_fifo_with_a_media_name_is_not_loadable(lib: tuple[list[str], Path]) -> None:
    roots, root = lib
    os.mkfifo(root / "pipe.mkv")
    with pytest.raises(BrowseNotLoadableError):
        resolve(roots, 0, "pipe.mkv")
    entry = next(e for e in list_dir(roots, 0).entries if e.name == "pipe.mkv")
    assert entry.kind == EntryKind.OTHER


@pytest.mark.skipif(IS_ROOT or os.name == "nt", reason="needs POSIX permissions, not root")
def test_permission_errors(lib: tuple[list[str], Path]) -> None:
    roots, root = lib
    locked = root / "locked"
    locked.mkdir()
    (locked / "a.mkv").write_bytes(b"x")
    secret = root / "Episode 2.mkv"
    try:
        secret.chmod(0)
        with pytest.raises(BrowseUnreadableError):
            resolve(roots, 0, "Episode 2.mkv")
        locked.chmod(0)
        with pytest.raises(BrowseUnreadableError):
            list_dir(roots, 0, "locked")
        with pytest.raises(BrowseUnreadableError):
            resolve(roots, 0, "locked")
        with pytest.raises(BrowseUnreadableError):
            resolve(roots, 0, "locked/a.mkv")
        assert "locked" in names(list_dir(roots, 0))  # the parent still lists
    finally:
        locked.chmod(0o755)
        secret.chmod(0o644)


def test_pagination(tmp_path: Path) -> None:
    for i in range(25):
        (tmp_path / f"f{i}.mkv").write_bytes(b"")
    roots = [str(tmp_path)]
    pages = [list_dir(roots, 0, offset=o, limit=10) for o in (0, 10, 20, 30)]
    assert [len(p.entries) for p in pages] == [10, 10, 5, 0]
    assert all(p.total == 25 for p in pages)
    assert [n for p in pages for n in names(p)] == [f"f{i}.mkv" for i in range(25)]


@pytest.mark.parametrize(
    ("offset", "limit"),
    [(-1, 10), (0, 0), (0, browse.MAX_PAGE_SIZE + 1), (0.5, 10), (0, "10"), (True, 10)],
)
def test_bad_page_arguments(tmp_path: Path, offset: object, limit: object) -> None:
    with pytest.raises(InvalidDataError):
        list_dir([str(tmp_path)], 0, offset=offset, limit=limit)  # type: ignore[arg-type]


def test_huge_folder_is_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browse, "MAX_DIR_ENTRIES", 5)
    for i in range(8):
        (tmp_path / f"f{i}.mkv").write_bytes(b"")
    page = list_dir([str(tmp_path)], 0)
    assert page.truncated and page.total == 5


@settings(max_examples=300, deadline=None)
@given(
    st.lists(
        st.sampled_from(["..", ".", "/", "\\", "%2e", "a", "esc_dir", "in_dir", "\0"]), max_size=12
    ).map("".join)
)
def test_fuzz_never_leaves_the_root(tmp_path_factory: pytest.TempPathFactory, rel: str) -> None:
    base = tmp_path_factory.getbasetemp() / "fuzz"
    root = base / "root"
    if not root.exists():
        (root / "a").mkdir(parents=True)
        (root / "in_dir").symlink_to(root / "a")
        (root / "esc_dir").symlink_to(base)
    real_root = os.path.realpath(root)
    try:
        got = resolve([str(root)], 0, rel)
    except BrowseError:
        return
    assert os.path.commonpath([str(got), real_root]) == real_root


def test_resolve_entry_gives_the_kind_the_listing_shows(lib: tuple[list[str], Path]) -> None:
    roots, root = lib
    assert browse.resolve_entry(roots, 0, "Season 2") == (root / "Season 2", EntryKind.DIR)
    assert browse.resolve_entry(roots, 0, "") == (Path(os.path.realpath(root)), EntryKind.DIR)
    assert browse.resolve_entry(roots, 0, "list.m3u8")[1] == EntryKind.PLAYLIST
    assert browse.resolve_entry(roots, 0, "in_link.mkv") == (
        root / "Episode 2.mkv",
        EntryKind.MEDIA,
    )
    with pytest.raises(BrowseNotLoadableError):
        browse.resolve_entry(roots, 0, "Season 2", {EntryKind.MEDIA})


# ----------------------------------------------------------------------
# core/browse.py: extra attack cases from the M5.7 tester (chains, leakage, edges).


@pytest.fixture
def link_lib(tmp_path: Path) -> tuple[list[str], Path, Path]:
    root = tmp_path / "Lib"
    out = tmp_path / "out"
    root.mkdir()
    out.mkdir()
    (out / "s.mkv").write_bytes(b"s")
    (root / "ok.mkv").write_bytes(b"1")
    (root / "hop1").symlink_to(root / "hop2")
    (root / "hop2").symlink_to(out)  # chain in -> in -> out
    (root / "up").symlink_to(tmp_path)  # link to the root's parent
    (root / "anc").symlink_to(root)  # link to the root itself
    (root / "x.mkv").symlink_to(out / "s.mkv")
    return [str(root)], root, out


@pytest.mark.parametrize(
    "rel", ["hop1", "hop1/s.mkv", "hop2/s.mkv", "up", "up/out/s.mkv", "x.mkv", "up/Lib/../out"]
)
def test_chain_and_ancestor_escapes(link_lib: tuple[list[str], Path, Path], rel: str) -> None:
    roots = link_lib[0]
    with pytest.raises(BrowseError) as e:
        resolve(roots, 0, rel)
    assert not isinstance(e.value, BrowseUnreadableError)
    page = list_dir(roots, 0)
    assert {x.name for x in page.entries} == {"ok.mkv", "anc"}


def test_link_to_root_stays_inside(link_lib: tuple[list[str], Path, Path]) -> None:
    assert resolve(link_lib[0], 0, "anc/anc/ok.mkv") == link_lib[1] / "ok.mkv"


@pytest.mark.parametrize(
    "rel", ["‥/x", "\uff0e\uff0e/x", "..\x00", "a\x00", "%00", "..%2f", "%2e%2e/x"]
)
def test_lookalikes_and_nul(link_lib: tuple[list[str], Path, Path], rel: str) -> None:
    with pytest.raises(BrowseError):
        list_dir(link_lib[0], 0, rel)


def test_long_paths(link_lib: tuple[list[str], Path, Path]) -> None:
    with pytest.raises(BrowsePathInvalidError):
        resolve(link_lib[0], 0, "a" * 5000)
    with pytest.raises(BrowseNotFoundError):  # under the char cap, over NAME_MAX
        resolve(link_lib[0], 0, "a" * 300 + ".mkv")
    with pytest.raises(BrowseNotFoundError):
        resolve(link_lib[0], 0, "/".join(["d"] * 1000))


def test_bool_root_and_negative(link_lib: tuple[list[str], Path, Path]) -> None:
    for rid in (True, -1, 1, 1.0):
        with pytest.raises(BrowseNotFoundError):
            list_dir(link_lib[0], rid)  # type: ignore[arg-type]


def test_offset_past_end_and_limit_bounds(link_lib: tuple[list[str], Path, Path]) -> None:
    p = list_dir(link_lib[0], 0, "", 10**9, 1000)
    assert p.entries == () and p.total == 2
    for lim in (0, 1001, -1):
        with pytest.raises(InvalidDataError):
            list_dir(link_lib[0], 0, "", 0, lim)
    assert len(list_dir(link_lib[0], 0, "", 0, 1).entries) == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_chmod_000_and_leakage(link_lib: tuple[list[str], Path, Path]) -> None:
    roots, root, _ = link_lib
    d = root / "locked"
    d.mkdir()
    (d / "a.mkv").write_bytes(b"1")
    f = root / "nope.mkv"
    f.write_bytes(b"1")
    f.chmod(0)
    d.chmod(0)
    try:
        errs: list[BaseException] = []
        for call in (
            lambda: list_dir(roots, 0, "locked"),
            lambda: resolve(roots, 0, "locked/a.mkv"),
            lambda: resolve(roots, 0, "nope.mkv"),
            lambda: resolve(roots, 0, "locked"),
            lambda: resolve(roots, 0, "hop1"),
            lambda: resolve(roots, 0, "../etc"),
            lambda: resolve(roots, 0, "missing/x.mkv"),
        ):
            with pytest.raises(BrowseError) as e:
                call()
            errs.append(e.value)
        for e in errs:
            s = f"{e!s} {e!r} {e.args}"
            assert str(root.parent) not in s and "Lib" not in s
    finally:
        d.chmod(0o700)
        f.chmod(0o600)


def test_fifo_named_media_listed_not_loadable(link_lib: tuple[list[str], Path, Path]) -> None:
    os.mkfifo(link_lib[1] / "pipe.mkv")
    from chromecastplaylist.core.errors import BrowseNotLoadableError

    with pytest.raises(BrowseNotLoadableError):
        resolve(link_lib[0], 0, "pipe.mkv")
