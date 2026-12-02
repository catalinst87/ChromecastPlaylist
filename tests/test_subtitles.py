"""M3.1: ``core/subtitles.py`` (external discovery, charset decoding, WebVTT, cache)."""

import codecs
import os
import threading
import unicodedata
from pathlib import Path

import pytest

from chromecastplaylist.core import subtitles as subs
from chromecastplaylist.core.errors import (
    SubtitleCacheError,
    SubtitleEncodingError,
    SubtitleError,
    SubtitleNotFoundError,
    SubtitleParseError,
    SubtitleReadError,
    SubtitleTooLargeError,
    SubtitleUnsupportedError,
)
from script_modules import ROOT, load_script

fixtures = load_script("make_fixtures")
MEDIA = ROOT / "tests" / "media"
FP = "1:100:abc:10000"


def encode(text: str, codec: str) -> bytes:
    if codec == "utf-16-be-bom":
        return codecs.BOM_UTF16_BE + text.encode("utf-16-be")
    return text.encode(codec)


def touch(directory: Path, *names: str) -> None:
    for name in names:
        (directory / name).write_text("x")


# --- M3.1.1 discovery -------------------------------------------------------------------


def test_discovery_finds_bare_and_tagged_names(tmp_path: Path) -> None:
    touch(
        tmp_path,
        "Movie.mkv",
        "Movie.srt",
        "Movie.en.srt",
        "movie.FR.ASS",
        "Movie.es.forced.ssa",
        "Movie.pt-BR.sdh.vtt",
        "Movie.1080p.de.sub",
        "Movie.nl.txt",  # wrong extension
        "Movie2.en.srt",  # other video
        "Other.srt",
        "Moviex.srt",
    )
    (tmp_path / "Movie.dir.srt").mkdir()
    found = subs.discover_external(tmp_path / "Movie.mkv")
    assert [(s.path.name, s.language, s.forced, s.hearing_impaired) for s in found] == [
        ("Movie.srt", None, False, False),
        ("Movie.1080p.de.sub", "de", False, False),
        ("Movie.en.srt", "en", False, False),
        ("Movie.es.forced.ssa", "es", True, False),
        ("Movie.pt-BR.sdh.vtt", "pt-br", False, True),
        ("movie.FR.ASS", "fr", False, False),
    ]
    assert not any(s.manual for s in found)
    assert found[-1].format == "ass"


def test_discovery_skips_vobsub_and_survives_missing_dir(tmp_path: Path) -> None:
    touch(tmp_path, "a.mkv", "a.sub", "a.idx", "a.en.sub")
    assert [s.path.name for s in subs.discover_external(tmp_path / "a.mkv")] == ["a.en.sub"]
    assert subs.discover_external(tmp_path / "nope" / "a.mkv") == ()


def test_last_language_tag_wins_and_flags(tmp_path: Path) -> None:
    touch(tmp_path, "v.mp4", "v.eng.default.cc.fre.srt")
    (found,) = subs.discover_external(tmp_path / "v.mp4")
    assert (found.language, found.default, found.hearing_impaired) == ("fre", True, True)


def names(video: Path) -> list[str]:
    return [s.path.name for s in subs.discover_external(video)]


@pytest.mark.parametrize(
    ("video", "subtitle", "language"),
    [
        ("STRASSE.mkv", "Straße.fr.forced.srt", "fr"),  # name longer folded than raw
        ("Straße.mkv", "STRASSE.de.forced.srt", "de"),  # name shorter folded than raw
    ],
)
def test_case_fold_length_change_keeps_tags(
    tmp_path: Path, video: str, subtitle: str, language: str
) -> None:
    touch(tmp_path, video, subtitle, subtitle.split(".")[0] + ".srt")
    found = subs.discover_external(tmp_path / video)
    assert [(s.language, s.forced) for s in found] == [(None, False), (language, True)]


def test_case_fold_near_misses_are_not_matched(tmp_path: Path) -> None:
    # "straß" folds to "strass", one letter short of "strasse"; "straßen" runs past it.
    touch(tmp_path, "Strasse.mkv", "Straß.en.srt", "Straßen.en.srt", "Strass.srt")
    assert names(tmp_path / "Strasse.mkv") == []


def test_longer_sibling_video_keeps_its_subtitles(tmp_path: Path) -> None:
    touch(
        tmp_path,
        "Movie.mkv",
        "Movie.2020.MP4",
        "Movie.2020.en.srt",
        "MOVIE.2020.srt",
        "Movie.en.srt",
        "Movie.2020x.en.srt",  # no sibling "Movie.2020x" video: stays with Movie.mkv
    )
    assert names(tmp_path / "Movie.mkv") == ["Movie.2020x.en.srt", "Movie.en.srt"]
    assert names(tmp_path / "Movie.2020.MP4") == ["MOVIE.2020.srt", "Movie.2020.en.srt"]


def test_tagged_subtitle_attaches_when_no_longer_sibling_video(tmp_path: Path) -> None:
    # A non-video sibling with that stem (and the subtitle itself) does not count as a video.
    touch(tmp_path, "Movie.mkv", "Movie.2020.en.srt", "Movie.2020.nfo", "Movie.2020.jpg")
    (found,) = subs.discover_external(tmp_path / "Movie.mkv")
    assert (found.path.name, found.language) == ("Movie.2020.en.srt", "en")


def test_sibling_with_the_videos_own_unusual_extension_counts(tmp_path: Path) -> None:
    touch(tmp_path, "Show.vob", "Show.ep1.vob", "Show.ep1.en.srt", "Show.en.srt")
    assert names(tmp_path / "Show.vob") == ["Show.en.srt"]


def test_ext_sub_fixture_discovery() -> None:
    if not (MEDIA / "ext_sub.mp4").exists():
        pytest.skip("tests/media not built (scripts/make_fixtures.py)")
    found = subs.discover_external(MEDIA / "ext_sub.mp4")
    assert [(s.path.name, s.language, s.forced) for s in found] == [
        ("ext_sub.srt", None, False),
        ("ext_sub.en.srt", "en", False),
        ("ext_sub.es.forced.srt", "es", True),
        ("ext_sub.fr.srt", "fr", False),
    ]


def test_manual_add(tmp_path: Path) -> None:
    path = tmp_path / "Some.Film.2020.1080p.French.it.forced.srt"
    path.write_text("x")
    sub = subs.manual_subtitle(path)
    assert (sub.manual, sub.language, sub.forced) == (True, "it", True)
    with pytest.raises(SubtitleNotFoundError):
        subs.manual_subtitle(tmp_path / "missing.srt")
    with pytest.raises(SubtitleUnsupportedError):
        subs.manual_subtitle(tmp_path / "x.txt")
    (tmp_path / "d.srt").mkdir()
    with pytest.raises(SubtitleReadError):
        subs.manual_subtitle(tmp_path / "d.srt")
    touch(tmp_path, "b.sub", "b.idx")
    with pytest.raises(SubtitleUnsupportedError):
        subs.manual_subtitle(tmp_path / "b.sub")


# --- M3.1.2 decoding and conversion -----------------------------------------------------


@pytest.mark.parametrize("variant", fixtures.CHARSET_VARIANTS, ids=lambda v: v[0])
@pytest.mark.parametrize("with_hint", [False, True])
def test_every_charset_variant_decodes_to_the_original_text(
    variant: tuple[str, str, str, str], with_hint: bool
) -> None:
    _tag, codec, lang, newline = variant
    text = fixtures.srt_text(lang, newline)
    assert subs.decode_subtitle_bytes(encode(text, codec), lang if with_hint else None) == text


@pytest.mark.parametrize("variant", fixtures.CHARSET_VARIANTS, ids=lambda v: v[0])
def test_generated_charset_files_give_vtt_with_known_strings(
    variant: tuple[str, str, str, str],
) -> None:
    tag, _codec, lang, _newline = variant
    path = MEDIA / "subs" / f"charset_{tag}.srt"
    if not path.exists():
        pytest.skip("tests/media not built (scripts/make_fixtures.py)")
    vtt = subs.convert_file(subs.ExternalSubtitle(path))
    assert vtt.startswith("WEBVTT")
    for cue in fixtures.CUES[lang][2]:
        assert cue in vtt
    assert vtt.count(" --> ") == 5
    assert "\r" not in vtt


def test_cp1252_fixture_is_not_mojibake() -> None:
    text = fixtures.srt_text("fr", "\r\n")
    decoded = subs.decode_subtitle_bytes(text.encode("cp1252"))
    assert "première" in decoded
    assert "premičre" not in decoded


@pytest.mark.parametrize(
    ("raw", "hint"),
    [
        ("Zażółć gęślą jaźń. Pchnąć w tę łódź jeża lub ośm skrzyń fig.", "pl"),
        ("Ąžuolas ąsotis, ėglė, įlanka, šaltinis, ūkis, žąsis ir čiulbėjimas.", "lt"),
    ],
)
def test_non_western_hint_keeps_the_detector(raw: str, hint: str) -> None:
    text = fixtures.srt_text("en").replace("Hello there.", raw)
    codec = "cp1250" if hint == "pl" else "cp1257"
    assert raw in subs.decode_subtitle_bytes(text.encode(codec), hint)


def test_bom_mismatch_and_undetectable() -> None:
    with pytest.raises(SubtitleEncodingError):
        subs.decode_subtitle_bytes(codecs.BOM_UTF8 + b"\xff\xfe\xfd bad")
    assert subs.decode_subtitle_bytes(codecs.BOM_UTF8 + "é".encode()) == "é"
    assert subs.decode_subtitle_bytes(codecs.BOM_UTF32_LE + "é".encode("utf-32-le")) == "é"


def test_ass_converts_with_styles_dropped() -> None:
    vtt = subs.to_webvtt(fixtures.ass_text("en"))
    assert vtt.startswith("WEBVTT")
    assert "Nobody knows what happens next." in vtt
    assert "\\pos" not in vtt and "{" not in vtt


def test_microdvd_without_fps_uses_default() -> None:
    vtt = subs.to_webvtt("{24}{48}Hello|world\n")
    assert "00:00:01.001 --> 00:00:02.002" in vtt
    assert "Hello\nworld" in vtt


@pytest.mark.parametrize("text", ["", "not a subtitle at all", "WEBVTT\n\n"])
def test_unparsable_or_empty_raises(text: str) -> None:
    with pytest.raises(SubtitleParseError):
        subs.to_webvtt(text)


def test_convert_file_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SubtitleNotFoundError):
        subs.convert_file(subs.ExternalSubtitle(tmp_path / "gone.srt"))
    with pytest.raises(SubtitleUnsupportedError):
        subs.convert_file(subs.ExternalSubtitle(tmp_path / "x.exe"))
    big = tmp_path / "big.srt"
    big.write_bytes(b"x" * 64)
    monkeypatch.setattr(subs, "MAX_BYTES", 63)
    with pytest.raises(SubtitleTooLargeError):
        subs.convert_file(subs.ExternalSubtitle(big))


def test_error_messages_carry_no_path(tmp_path: Path) -> None:
    secret = tmp_path / "secret-name.srt"
    with pytest.raises(SubtitleNotFoundError) as info:
        subs.convert_file(subs.ExternalSubtitle(secret))
    assert "secret" not in str(info.value)


# --- M3.1.3 cache -----------------------------------------------------------------------


def write_srt(path: Path, lang: str = "fr", codec: str = "cp1252") -> Path:
    path.write_bytes(encode(fixtures.srt_text(lang, "\r\n"), codec))
    return path


def test_cache_converts_once_and_keys_by_fingerprint_and_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = subs.SubtitleCache(tmp_path / "cache")
    sub = subs.ExternalSubtitle(write_srt(tmp_path / "m.fr.srt"), "fr")
    calls: list[Path] = []
    real = subs.convert_file
    monkeypatch.setattr(subs, "convert_file", lambda s: calls.append(s.path) or real(s))

    first = cache.get_or_convert(FP, sub)
    assert first.parent == tmp_path / "cache" and first.suffix == ".vtt"
    assert "première" in first.read_text("utf-8")
    assert cache.get_or_convert(FP, sub) == first
    assert len(calls) == 1
    assert cache.get_or_convert("1:100:other:10000", sub) != first
    assert len(calls) == 2
    assert not list((tmp_path / "cache").glob("*.partial"))
    assert "m.fr" not in first.name  # names in the cache are hashes


def test_cache_reconverts_an_edited_subtitle(tmp_path: Path) -> None:
    cache = subs.SubtitleCache(tmp_path / "cache")
    path = write_srt(tmp_path / "m.srt")
    sub = subs.ExternalSubtitle(path)
    first = cache.get_or_convert(FP, sub)
    write_srt(path, "es", "utf-8")
    os.utime(path, ns=(1, 1))
    second = cache.get_or_convert(FP, sub)
    assert second != first
    assert fixtures.CUES["es"][2][0] in second.read_text("utf-8")


def test_cache_default_root_is_under_the_cache_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert subs.SubtitleCache().root == tmp_path / "chromecastplaylist" / "subtitles"


def test_cache_write_failure_is_a_typed_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cache = subs.SubtitleCache(blocker / "cache")
    with pytest.raises(SubtitleCacheError):
        cache.store(FP, "k", "WEBVTT\n")


async def test_async_wrapper(tmp_path: Path) -> None:
    cache = subs.SubtitleCache(tmp_path / "cache")
    sub = subs.ExternalSubtitle(write_srt(tmp_path / "m.srt"))
    path = await cache.get_or_convert_async(FP, sub)
    assert path.read_text("utf-8").startswith("WEBVTT")


def test_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.srt"
    os.mkfifo(fifo)
    with pytest.raises(SubtitleReadError):
        subs.convert_file(subs.ExternalSubtitle(fifo))
    assert subs.discover_external(tmp_path / "pipe.mkv") == ()


# ----------------------------------------------------------------------
# M3.1 tester round: break attempts on ``core/subtitles.py`` (discovery, decoding, cache).

SRT = "1\n00:00:01,000 --> 00:00:02,000\n{}\n\n"
FRENCH = "".join(
    SRT.format(line).replace("1\n", f"{i}\n", 1)
    for i, line in enumerate(
        [
            "Où êtes-vous allé hier soir?",
            "Ça m'est égal, j'ai déjà mangé à l'hôtel.",
            "Il était très fâché, naïf et à bout de forces.",
            "Noël, Pâques: fête à Besançon!",
        ]
        * 3
    )
)


# --- discovery ----------------------------------------------------------------------------


@pytest.mark.parametrize("stem", ["a[b]", "a*b", "(x)+", "Movie.2020", "a b", "é"])
def test_stems_with_special_characters_match_literally(tmp_path: Path, stem: str) -> None:
    for name in (f"{stem}.mkv", f"{stem}.en.srt", f"{stem}x.srt", "azb.en.srt", "a.en.srt"):
        (tmp_path / name).write_text("x")
    assert names(tmp_path / f"{stem}.mkv") == [f"{stem}.en.srt"]


def test_non_regular_entries_are_not_offered(tmp_path: Path) -> None:
    (tmp_path / "v.mkv").write_text("x")
    (tmp_path / "d").mkdir()
    (tmp_path / "v.dir.srt").mkdir()  # directory named like a subtitle
    (tmp_path / "v.link.srt").symlink_to(tmp_path / "d")  # symlink to a directory
    (tmp_path / "v.broken.srt").symlink_to(tmp_path / "nope")
    os.mkfifo(tmp_path / "v.fifo.srt")
    (tmp_path / "v.ok.srt").write_text("x")
    assert names(tmp_path / "v.mkv") == ["v.ok.srt"]


def test_extension_in_the_middle_and_backup_names_are_not_subtitles(tmp_path: Path) -> None:
    for name in ("v.mkv", "v.en.srt.bak", "v.srt~", "v.srt.txt", "v.en.srt"):
        (tmp_path / name).write_text("x")
    assert names(tmp_path / "v.mkv") == ["v.en.srt"]


def test_language_is_kept_when_case_fold_changes_the_length(tmp_path: Path) -> None:
    (tmp_path / "STRASSE.mkv").write_text("x")
    (tmp_path / "Straße.fr.forced.srt").write_text("x")
    (found,) = subs.discover_external(tmp_path / "STRASSE.mkv")
    assert (found.language, found.forced) == ("fr", True)


def test_other_videos_subtitles_are_not_attached(tmp_path: Path) -> None:
    for name in ("Movie.mkv", "Movie.2020.mkv", "Movie.2020.en.srt", "Movie.en.srt"):
        (tmp_path / name).write_text("x")
    assert names(tmp_path / "Movie.mkv") == ["Movie.en.srt"]


# --- decoding -----------------------------------------------------------------------------


@pytest.mark.parametrize("codec", ["iso8859-15", "cp1252", "latin-1"])
@pytest.mark.parametrize("hint", [None, "fr"])
def test_realistic_french_western_codecs(codec: str, hint: str | None) -> None:
    assert subs.decode_subtitle_bytes(FRENCH.encode(codec), hint) == FRENCH


@pytest.mark.parametrize("hint", [None, "pl"])
def test_polish_cp1250_with_and_without_hint(hint: str | None) -> None:
    text = "".join(
        SRT.format(line) for line in ["Zażółć gęślą jaźń", "Mężny bądź chroń pułk twój"] * 3
    )
    assert subs.decode_subtitle_bytes(text.encode("cp1250"), hint) == text


def test_empty_and_bom_only_files_convert_to_a_typed_error(tmp_path: Path) -> None:
    for data in (b"", codecs_bom(), b"\xef\xbb\xbf", b"\x00" * 50, b"\xff\xfe\x00"):
        path = tmp_path / "e.srt"
        path.write_bytes(data)
        with pytest.raises(SubtitleError):
            subs.convert_file(subs.ExternalSubtitle(path))


def codecs_bom() -> bytes:
    return b"\xff\xfe"


def test_bomless_utf16_fails_cleanly(tmp_path: Path) -> None:
    path = tmp_path / "u.srt"
    path.write_bytes(SRT.format("Hello").encode("utf-16-le"))
    with pytest.raises(SubtitleParseError):
        subs.convert_file(subs.ExternalSubtitle(path))


def test_truncated_utf16_bom_file_is_a_typed_error() -> None:
    with pytest.raises(SubtitleEncodingError):
        subs.decode_subtitle_bytes(b"\xff\xfe" + b"a\x00b")


def test_random_binary_never_leaks_a_foreign_exception(tmp_path: Path) -> None:
    for seed in range(40):
        path = tmp_path / "r.srt"
        path.write_bytes(bytes((seed * 31 + i * 17) % 256 for i in range(400)))
        try:
            subs.convert_file(subs.ExternalSubtitle(path))
        except SubtitleError as err:
            assert str(tmp_path) not in str(err)


@pytest.mark.parametrize(
    "text",
    [
        "1\n99:59:59,999 --> 99999:00:00,000\nhi\n\n",
        "1\n-00:00:01,000 --> 00:00:02,000\nhi\n\n",
        "[Script Info]\n\n[Events]\nFormat: Layer, Start, End, Style, Text\n"
        "Comment: 0,0:00:01.00,0:00:02.00,Default,x\n",
        "\x00\x01\x02garbage" * 100,
        "WEBVTT\n\n",
        "{1}{2}\n",
    ],
)
def test_hostile_text_gives_vtt_or_a_typed_error(text: str) -> None:
    try:
        out = subs.to_webvtt(text)
    except SubtitleParseError:
        return
    assert out.startswith("WEBVTT")


def test_oversized_file_is_refused_before_decoding(tmp_path: Path) -> None:
    path = tmp_path / "big.srt"
    path.write_bytes(b"x" * (subs.MAX_BYTES + 1))
    with pytest.raises(SubtitleTooLargeError):
        subs.convert_file(subs.ExternalSubtitle(path))


# --- cache --------------------------------------------------------------------------------


def test_concurrent_get_or_convert_gives_one_complete_file(tmp_path: Path) -> None:
    path = tmp_path / "c.srt"
    path.write_text(SRT.format("hi"))
    sub = subs.ExternalSubtitle(path)
    cache = subs.SubtitleCache(tmp_path / "cache")
    results: list[Path] = []
    errors: list[BaseException] = []
    gate = threading.Barrier(16)

    def run() -> None:
        try:
            gate.wait()
            target = cache.get_or_convert("fp", sub)
            results.append(target)
            assert target.read_text("utf-8").startswith("WEBVTT")  # never a partial file
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=run) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(set(results)) == 1
    assert [p.name for p in (tmp_path / "cache").iterdir()] == [results[0].name]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_read_only_cache_dir_is_a_typed_error(tmp_path: Path) -> None:
    path = tmp_path / "c.srt"
    path.write_text(SRT.format("hi"))
    cache_dir = tmp_path / "ro"
    cache_dir.mkdir()
    cache_dir.chmod(0o500)
    try:
        with pytest.raises(SubtitleCacheError):
            subs.SubtitleCache(cache_dir / "sub").get_or_convert("fp", subs.ExternalSubtitle(path))
    finally:
        cache_dir.chmod(0o700)


def test_cache_miss_after_subtitle_deleted_is_not_found(tmp_path: Path) -> None:
    path = tmp_path / "gone.srt"
    path.write_text(SRT.format("hi"))
    sub = subs.ExternalSubtitle(path)
    path.unlink()
    with pytest.raises(SubtitleError) as err:
        subs.SubtitleCache(tmp_path / "cache").get_or_convert("fp", sub)
    assert str(tmp_path) not in str(err.value)


# ----------------------------------------------------------------------
# M11.9 tester round: break attempts on external subtitle discovery (D1 case-fold, D2 siblings).


def found(video: Path) -> list[tuple[str, str | None, bool]]:
    return [(s.path.name, s.language, s.forced) for s in subs.discover_external(video)]


@pytest.mark.parametrize(
    ("video", "subtitle"),
    [
        ("OFFICE.mkv", "oﬃce.fr.forced.srt"),  # U+FB03 ligature folds to 3 chars
        ("Oﬃce.mkv", "OFFICE.fr.forced.srt"),
        ("ﬁlm.mkv", "FILM.fr.forced.srt"),  # U+FB01, folds to 2 chars, at the start
        ("FILM.mkv", "ﬁlm.fr.forced.srt"),
        ("STRASSE.mkv", "Straße.fr.forced.srt"),  # D1 repro
        ("Maß.mkv", "MASS.fr.forced.srt"),  # fold expansion at the very end of the stem
        ("MASS.mkv", "Maß.fr.forced.srt"),
        (
            "ΟΔΟΣ.mkv",
            "οδος.fr.forced.srt",
        ),  # Greek capital/small/final sigma all fold to one letter
        ("οδος.mkv", "ΟΔΟΣ.fr.forced.srt"),
        ("İstanbul.mkv", "i̇stanbul.fr.forced.srt"),  # Turkish dotted I folds to i + U+0307
        ("i̇stanbul.mkv", "İSTANBUL.fr.forced.srt"),
        ("ǰ.mkv", "ǰ.fr.forced.srt"),  # j + combining caron stays 1 or 2 code points
    ],
)
def test_case_fold_expansions_keep_language_and_flags(
    tmp_path: Path, video: str, subtitle: str
) -> None:
    touch(tmp_path, video, subtitle)
    assert found(tmp_path / video) == [(subtitle, "fr", True)]


def test_ligature_fold_is_not_a_prefix_of_a_longer_word(tmp_path: Path) -> None:
    touch(tmp_path, "Off.mkv", "oﬃce.en.srt", "ﬀx.en.srt", "Offx.en.srt")
    # "ﬀx" folds to "ffx", "oﬃce" to "office", "Offx" is a longer word: none has "off" + dot.
    assert found(tmp_path / "Off.mkv") == []


def test_split_fold_does_not_match_inside_an_expansion(tmp_path: Path) -> None:
    # "ß" folds to "ss": a video "Stras.mkv" must not match "Straß.en.srt" (stops mid-expansion).
    touch(tmp_path, "Stras.mkv", "Straß.en.srt", "Strass.en.srt")
    assert found(tmp_path / "Stras.mkv") == []


def test_nfc_and_nfd_names_are_not_conflated_but_never_crash(tmp_path: Path) -> None:
    nfc = unicodedata.normalize("NFC", "é")
    nfd = unicodedata.normalize("NFD", "é")
    touch(tmp_path, f"{nfc}.mkv", f"{nfd}.en.srt")
    assert found(tmp_path / f"{nfc}.mkv") == []  # documented: case-fold only, no normalisation


def test_bare_name_still_sorts_first_after_fold_change(tmp_path: Path) -> None:
    touch(tmp_path, "STRASSE.mkv", "Straße.de.srt", "Straße.srt", "AAA", "strasse.en.srt")
    assert [n for n, _, _ in found(tmp_path / "STRASSE.mkv")] == [
        "Straße.srt",
        "Straße.de.srt",
        "strasse.en.srt",
    ]


def test_chain_of_sibling_videos_each_gets_its_own(tmp_path: Path) -> None:
    touch(
        tmp_path,
        "A.mkv",
        "A.B.mkv",
        "A.B.C.mkv",
        "A.en.srt",
        "A.B.en.srt",
        "A.B.C.en.srt",
        "A.srt",
        "A.B.srt",
        "A.B.C.srt",
    )
    assert [n for n, _, _ in found(tmp_path / "A.mkv")] == ["A.srt", "A.en.srt"]
    assert [n for n, _, _ in found(tmp_path / "A.B.mkv")] == ["A.B.srt", "A.B.en.srt"]
    assert [n for n, _, _ in found(tmp_path / "A.B.C.mkv")] == ["A.B.C.srt", "A.B.C.en.srt"]


def test_stems_with_dots_and_extended_sibling(tmp_path: Path) -> None:
    touch(
        tmp_path,
        "Movie.Part.1.mkv",
        "Movie.Part.1.Extended.mkv",
        "Movie.Part.1.en.srt",
        "Movie.Part.1.Extended.en.srt",
    )
    assert found(tmp_path / "Movie.Part.1.mkv") == [("Movie.Part.1.en.srt", "en", False)]
    assert found(tmp_path / "Movie.Part.1.Extended.mkv") == [
        ("Movie.Part.1.Extended.en.srt", "en", False)
    ]


@pytest.mark.parametrize(
    "sibling",
    [
        "Movie.2020.nfo",
        "Movie.2020.txt",
        "Movie.2020.srt.bak",
        "Movie.2020.mkv.part",
        "Movie.2020.jpg",
    ],
)
def test_non_video_siblings_hide_nothing(tmp_path: Path, sibling: str) -> None:
    touch(tmp_path, "Movie.mkv", sibling, "Movie.2020.en.srt")
    assert found(tmp_path / "Movie.mkv") == [("Movie.2020.en.srt", "en", False)]


@pytest.mark.parametrize("sibling", ["movie.2020.MKV", "MOVIE.2020.Mp4", "Movie.2020.avi",
                                     "Movie.2020.m2ts", "Movie.2020.webm"])  # fmt: skip
def test_video_sibling_any_case_or_container_hides(tmp_path: Path, sibling: str) -> None:
    touch(tmp_path, "Movie.mkv", sibling, "Movie.2020.en.srt", "Movie.en.srt")
    assert found(tmp_path / "Movie.mkv") == [("Movie.en.srt", "en", False)]


def test_same_extension_sibling_and_subtitle_for_sibling_only(tmp_path: Path) -> None:
    touch(tmp_path, "Ep.mp4", "Ep.2.mp4", "Ep.2.en.srt")
    assert found(tmp_path / "Ep.mp4") == []
    assert found(tmp_path / "Ep.2.mp4") == [("Ep.2.en.srt", "en", False)]


def test_video_without_extension(tmp_path: Path) -> None:
    touch(tmp_path, "Movie", "Movie.en.srt", "Movie.2020.en.srt")
    # no-extension video: video.suffix is "" so the only "video" extensions are the listed ones
    assert [n for n, _, _ in found(tmp_path / "Movie")] == ["Movie.2020.en.srt", "Movie.en.srt"]


def test_sibling_that_is_a_subtitle_named_like_a_video_does_not_hide(tmp_path: Path) -> None:
    touch(tmp_path, "Movie.mkv", "Movie.2020.srt", "Movie.2020.en.srt")
    assert [n for n, _, _ in found(tmp_path / "Movie.mkv")] == [
        "Movie.2020.en.srt",
        "Movie.2020.srt",
    ]


def test_fold_expanding_sibling_video_hides_its_subtitle(tmp_path: Path) -> None:
    touch(tmp_path, "STRASSE.mkv", "Straße.2020.mkv", "STRASSE.2020.en.srt", "Straße.en.srt")
    assert found(tmp_path / "STRASSE.mkv") == [("Straße.en.srt", "en", False)]


def test_discovery_is_deterministic_and_leaves_directory_alone(tmp_path: Path) -> None:
    touch(tmp_path, "Movie.mkv", "Movie.en.srt", "Movie.fr.srt")
    before = sorted(p.name for p in tmp_path.iterdir())
    first = found(tmp_path / "Movie.mkv")
    assert first == found(tmp_path / "Movie.mkv")
    assert sorted(p.name for p in tmp_path.iterdir()) == before
