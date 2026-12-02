"""M3.6: default track selection rules (``core/track_select.py``), table-driven."""

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from chromecastplaylist.core.models import AudioStream, MediaInfo, SubtitleStream
from chromecastplaylist.core.probe import parse_probe
from chromecastplaylist.core.subtitles import ExternalSubtitle
from chromecastplaylist.core.track_select import (
    AudioRule,
    SubtitleRule,
    TrackSelection,
    language_key,
    select_tracks,
)
from decision_helpers import media as make_media

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "ffprobe"


def fixture(name: str) -> MediaInfo:
    document = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return parse_probe(document, Path("/library") / document["format"]["filename"])


def aud(index: int, language: str | None, *, default: bool = False) -> AudioStream:
    return AudioStream(index=index, codec="aac", channels=2, language=language, default=default)


def sub(
    index: int,
    language: str | None,
    *,
    text: bool = True,
    default: bool = False,
    forced: bool = False,
    hi: bool = False,
) -> SubtitleStream:
    return SubtitleStream(
        index=index,
        codec="subrip" if text else "hdmv_pgs_subtitle",
        is_text=text,
        language=language,
        default=default,
        forced=forced,
        hearing_impaired=hi,
    )


def ext(name: str, language: str | None, **flags: bool) -> ExternalSubtitle:
    return ExternalSubtitle(path=Path("/library") / name, language=language, **flags)


def describe(selection: TrackSelection) -> tuple[int | None, str, str | None, str]:
    """(audio index, audio rule, subtitle id, subtitle rule); id ``s<index>`` or the file name."""
    track = selection.subtitle
    if track is None:
        label = None
    elif isinstance(track, ExternalSubtitle):
        label = track.path.name
    else:
        label = f"s{track.index}"
    return selection.audio_index, selection.audio_rule, label, selection.subtitle_rule


# ---------------------------------------------------------------------------------------------
# Language keys
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "key"),
    [
        ("en", "en"),
        ("eng", "en"),
        ("ENG", "en"),
        (" eng ", "en"),
        ("fre", "fr"),
        ("fra", "fr"),
        ("ger", "de"),
        ("deu", "de"),
        ("chi", "zh"),
        ("zho", "zh"),
        ("zh-Hant", "zh"),
        ("pt-BR", "pt"),
        ("pt_br", "pt"),
        ("rum", "ro"),
        ("ron", "ro"),
        ("nor", "no"),
        ("nob", "nb"),
        ("nno", "nn"),
        ("fil", "fil"),
        ("tlh", "tlh"),  # not in the table: compared as it is
        ("und", None),
        ("zxx", None),
        ("mul", None),
        ("mis", None),
        ("", None),
        ("  ", None),
        (None, None),
    ],
)
def test_language_key(tag: str | None, key: str | None) -> None:
    assert language_key(tag) == key


# ---------------------------------------------------------------------------------------------
# The rule table
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    id: str
    audio: tuple[AudioStream, ...]
    subs: tuple[SubtitleStream, ...] = ()
    external: tuple[ExternalSubtitle, ...] = ()
    audio_langs: tuple[str, ...] = ()
    sub_langs: tuple[str, ...] = ()
    want: tuple[int | None, str, str | None, str] = field(
        default=(None, AudioRule.NONE, None, SubtitleRule.NONE)
    )


EN_FR = (aud(1, "eng", default=True), aud(2, "fre"))

CASES = [
    # --- audio ---
    Case("no audio, no subs", ()),
    Case("audio: no prefs takes the default", EN_FR, want=(1, "default", None, "none")),
    Case(
        "audio: default flag on the second stream",
        (aud(1, "eng"), aud(2, "fre", default=True)),
        want=(2, "default", None, "none"),
    ),
    Case(
        "audio: no default flag takes the lowest index",
        (aud(3, "eng"), aud(1, "fre")),
        want=(1, "default", None, "none"),
    ),
    Case(
        "audio: preferred 2-letter matches a 639-2/B tag",
        EN_FR,
        audio_langs=("fr",),
        want=(2, "preferred", None, "none"),
    ),
    Case(
        "audio: preferred 639-2/T matches 639-2/B",
        EN_FR,
        audio_langs=("fra",),
        want=(2, "preferred", None, "none"),
    ),
    Case(
        "audio: list order wins over stream order",
        EN_FR,
        audio_langs=("de", "fr", "en"),
        want=(2, "preferred", None, "none"),
    ),
    Case(
        "audio: no preference matches, default fallback",
        EN_FR,
        audio_langs=("ja", "de"),
        want=(1, "default", None, "none"),
    ),
    Case(
        "audio: two in the preferred language, default flag wins",
        (aud(1, "jpn", default=True), aud(2, "eng"), aud(3, "eng", default=True)),
        audio_langs=("en",),
        want=(3, "preferred", None, "none"),
    ),
    Case(
        "audio: two in the preferred language, no flag, lowest index",
        (aud(1, "jpn", default=True), aud(4, "eng"), aud(2, "eng")),
        audio_langs=("en",),
        want=(2, "preferred", None, "none"),
    ),
    Case(
        "audio: und never matches a preference",
        (aud(1, "und", default=True), aud(2, None)),
        audio_langs=("und", "en"),
        want=(1, "default", None, "none"),
    ),
    Case(
        "audio: region in preference and tag ignored",
        (aud(1, "por"), aud(2, "eng", default=True)),
        audio_langs=("pt-BR",),
        want=(1, "preferred", None, "none"),
    ),
    # --- subtitles: preferred ---
    Case(
        "subs: preferred language, shown even with same audio language",
        EN_FR,
        subs=(sub(3, "eng"), sub(4, "fre")),
        sub_langs=("en",),
        want=(1, "default", "s3", "preferred"),
    ),
    Case(
        "subs: list order wins",
        EN_FR,
        subs=(sub(3, "eng"), sub(4, "fre")),
        sub_langs=("ro", "fr", "en"),
        want=(1, "default", "s4", "preferred"),
    ),
    Case(
        "subs: forced track is not a full track for a preference",
        EN_FR,
        subs=(sub(3, "fre", forced=True), sub(4, "eng")),
        sub_langs=("fr", "en"),
        want=(1, "default", "s4", "preferred"),
    ),
    Case(
        "subs: bitmap in the preferred language is skipped",
        EN_FR,
        subs=(sub(3, "fre", text=False), sub(4, "eng")),
        sub_langs=("fr", "en"),
        want=(1, "default", "s4", "preferred"),
    ),
    Case(
        "subs: only bitmap tracks, never auto-selected",
        EN_FR,
        subs=(sub(3, "eng", text=False, default=True), sub(4, "eng", text=False, forced=True)),
        sub_langs=("en",),
        want=(1, "default", None, "none"),
    ),
    Case(
        "subs: external beats embedded in the same language",
        EN_FR,
        subs=(sub(3, "eng", default=True),),
        external=(ext("movie.en.srt", "en"),),
        sub_langs=("en",),
        want=(1, "default", "movie.en.srt", "preferred"),
    ),
    Case(
        "subs: hearing-impaired loses to a plain track",
        EN_FR,
        subs=(sub(3, "eng", hi=True), sub(4, "eng")),
        sub_langs=("en",),
        want=(1, "default", "s4", "preferred"),
    ),
    Case(
        "subs: default flag beats hearing-impaired",
        EN_FR,
        subs=(sub(3, "eng"), sub(4, "eng", hi=True, default=True)),
        sub_langs=("en",),
        want=(1, "default", "s4", "preferred"),
    ),
    Case(
        "subs: embedded ties go to the lowest index whatever the probe order",
        EN_FR,
        subs=(sub(5, "eng"), sub(3, "eng")),
        sub_langs=("en",),
        want=(1, "default", "s3", "preferred"),
    ),
    Case(
        "subs: external ties keep discovery order",
        EN_FR,
        external=(ext("movie.srt", "en"), ext("movie.en.srt", "en")),
        sub_langs=("eng",),
        want=(1, "default", "movie.srt", "preferred"),
    ),
    # --- subtitles: forced ---
    Case(
        "forced: in the audio language when no preference matches",
        EN_FR,
        subs=(sub(3, "eng", forced=True), sub(4, "fre")),
        sub_langs=("de",),
        want=(1, "default", "s3", "forced"),
    ),
    Case(
        "forced: follows the preferred audio, not the file default",
        EN_FR,
        subs=(sub(3, "eng", forced=True), sub(4, "fre", forced=True)),
        audio_langs=("fr",),
        want=(2, "preferred", "s4", "forced"),
    ),
    Case(
        "forced: other language than the audio is ignored",
        EN_FR,
        subs=(sub(3, "fre", forced=True),),
        want=(1, "default", None, "none"),
    ),
    Case(
        "forced: beats a default-flagged full track",
        EN_FR,
        subs=(sub(3, "fre", default=True), sub(4, "eng", forced=True)),
        want=(1, "default", "s4", "forced"),
    ),
    Case(
        "forced: external forced file in the audio language",
        EN_FR,
        external=(
            ext("movie.es.forced.srt", "es", forced=True),
            ext("movie.en.forced.srt", "en", forced=True),
        ),
        want=(1, "default", "movie.en.forced.srt", "forced"),
    ),
    Case(
        "forced: unknown audio language matches an untagged forced track",
        (aud(1, None),),
        subs=(sub(2, "und", forced=True), sub(3, "eng", forced=True)),
        want=(1, "default", "s2", "forced"),
    ),
    Case(
        "forced: known audio language does not match an untagged forced track",
        (aud(1, "eng"),),
        subs=(sub(2, None, forced=True),),
        want=(1, "default", None, "none"),
    ),
    Case(
        "forced: no audio stream skips the forced rule",
        (),
        subs=(sub(1, None, forced=True),),
        want=(None, "none", None, "none"),
    ),
    Case(
        "forced: bitmap forced track is not auto-selected",
        EN_FR,
        subs=(sub(3, "eng", forced=True, text=False),),
        want=(1, "default", None, "none"),
    ),
    Case(
        "forced: preferred full track wins over forced",
        EN_FR,
        subs=(sub(3, "eng", forced=True), sub(4, "eng")),
        sub_langs=("en",),
        want=(1, "default", "s4", "preferred"),
    ),
    # --- subtitles: default flag fallback ---
    Case(
        "default: no prefs, default-flagged full track",
        EN_FR,
        subs=(sub(3, "fre"), sub(4, "spa", default=True)),
        want=(1, "default", "s4", "default"),
    ),
    Case(
        "default: prefs do not match, default flag still used",
        EN_FR,
        subs=(sub(3, "spa", default=True),),
        sub_langs=("ro",),
        want=(1, "default", "s3", "default"),
    ),
    Case(
        "default: forced+default in another language is not shown",
        EN_FR,
        subs=(sub(3, "fre", default=True, forced=True),),
        want=(1, "default", None, "none"),
    ),
    Case(
        "default: external default tag",
        EN_FR,
        subs=(sub(3, "spa"),),
        external=(ext("movie.de.default.srt", "de", default=True),),
        want=(1, "default", "movie.de.default.srt", "default"),
    ),
    Case(
        "none: no flags, no match",
        EN_FR,
        subs=(sub(3, "spa"), sub(4, "ita")),
        sub_langs=("ro",),
        want=(1, "default", None, "none"),
    ),
    Case(
        "none: und subtitle never matches a preference",
        EN_FR,
        subs=(sub(3, "und"),),
        sub_langs=("und",),
        want=(1, "default", None, "none"),
    ),
]


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_rule_table(case: Case) -> None:
    media = make_media("matroska", audios=case.audio, subtitles=case.subs)
    selection = select_tracks(
        media,
        case.external,
        audio_languages=case.audio_langs,
        subtitle_languages=case.sub_langs,
    )
    assert describe(selection) == case.want


# ---------------------------------------------------------------------------------------------
# Multi-language fixtures (committed ffprobe JSON)
# ---------------------------------------------------------------------------------------------

FIXTURE_CASES = [
    # sub_multi_lang: s2 eng (default), s3 fre, s4 spa; audio 1 untagged
    ("sub_multi_lang", (), (), (1, "default", "s2", "default")),
    ("sub_multi_lang", (), ("fr",), (1, "default", "s3", "preferred")),
    ("sub_multi_lang", (), ("es", "fr"), (1, "default", "s4", "preferred")),
    ("sub_multi_lang", (), ("ro",), (1, "default", "s2", "default")),
    # sub_forced: s2 eng (default), s3 eng forced, s4 fre; audio 1 untagged
    ("sub_forced", (), (), (1, "default", "s2", "default")),
    ("sub_forced", (), ("fre",), (1, "default", "s4", "preferred")),
    ("sub_forced", (), ("en",), (1, "default", "s2", "preferred")),
    # audio_two_lang: a1 eng (default), a2 fre; no subtitles
    ("audio_two_lang", (), (), (1, "default", None, "none")),
    ("audio_two_lang", ("fr",), (), (2, "preferred", None, "none")),
    ("audio_two_lang", ("de", "en"), ("fr",), (1, "preferred", None, "none")),
    # sub_mixed_text_bitmap: s2 subrip eng (default), s3 ass eng, s4 pgs eng
    ("sub_mixed_text_bitmap", (), ("en",), (1, "default", "s2", "preferred")),
    ("sub_mixed_text_bitmap", (), (), (1, "default", "s2", "default")),
]


@pytest.mark.parametrize(("name", "audio_langs", "sub_langs", "want"), FIXTURE_CASES)
def test_fixture_table(
    name: str,
    audio_langs: tuple[str, ...],
    sub_langs: tuple[str, ...],
    want: tuple[int | None, str, str | None, str],
) -> None:
    selection = select_tracks(
        fixture(name), audio_languages=audio_langs, subtitle_languages=sub_langs
    )
    assert describe(selection) == want


def test_ext_sub_fixture_with_its_external_files() -> None:
    """``ext_sub.mp4`` (audio und) with the generated ``ext_sub.*.srt`` names as discovered."""
    external = (
        ext("ext_sub.srt", None),
        ext("ext_sub.en.srt", "en"),
        ext("ext_sub.es.forced.srt", "es", forced=True),
        ext("ext_sub.fr.srt", "fr"),
    )
    media = fixture("ext_sub")
    pick = lambda **kw: describe(select_tracks(media, external, **kw))  # noqa: E731
    assert pick() == (1, "default", None, "none")
    assert pick(subtitle_languages=("fr", "en")) == (1, "default", "ext_sub.fr.srt", "preferred")
    assert pick(subtitle_languages=("es",)) == (1, "default", None, "none")
    assert pick(audio_languages=("es",), subtitle_languages=("de",)) == (1, "default", None, "none")


def test_preferences_with_only_unknown_and_duplicate_entries_act_as_empty() -> None:
    media = make_media("matroska", audios=EN_FR, subtitles=(sub(3, "fre", default=True),))
    plain = select_tracks(media)
    noisy = select_tracks(
        media, audio_languages=("und", "", " "), subtitle_languages=("zxx", "mul", "")
    )
    assert plain == noisy
    assert describe(select_tracks(media, subtitle_languages=("fr", "fra", "fre"))) == (
        1,
        "default",
        "s3",
        "preferred",
    )


def test_inputs_are_not_changed_and_the_result_is_stable() -> None:
    subs = (sub(4, "eng"), sub(3, "eng"))
    media = make_media("matroska", audios=EN_FR, subtitles=subs)
    first = select_tracks(media, subtitle_languages=["en"])
    assert media.subtitles == subs
    assert select_tracks(media, subtitle_languages=["en"]) == first


# ----------------------------------------------------------------------
# M3.6 tester additions: odd language tags, bare-string preferences, ties and hypothesis laws.


@pytest.mark.parametrize(
    ("tag", "key"),
    [
        ("EN-us", "en"),
        ("en--", "en"),
        ("-en", None),
        ("-", None),
        ("_", None),
        ("e", "e"),
        ("english", "english"),
        ("ENGLISH", "english"),
        ("e n", "e n"),
        ("én", "én"),
        ("und-x", None),
        ("UND", None),
        ("zh-hans-cn", "zh"),
        ("eng\n", "en"),
    ],
)
def test_odd_language_tags(tag: str, key: str | None) -> None:
    assert language_key(tag) == key


def test_bare_string_as_preference_list_is_harmless() -> None:
    media = make_media("matroska", audios=(aud(1, "eng", default=True), aud(2, "fre")))
    subs = (sub(3, "eng", default=True), sub(4, "fre"))
    media = make_media("matroska", audios=media.audio, subtitles=subs)
    # "fr" iterates as "f", "r": no stream has such a language, so it acts as an empty list
    sel = select_tracks(media, audio_languages="fr", subtitle_languages="fr")  # type: ignore[arg-type]
    assert describe(sel) == describe(select_tracks(media))


def test_none_inside_preference_lists_is_ignored() -> None:
    media = make_media("matroska", audios=(aud(1, "eng"), aud(2, "fre")))
    sel = select_tracks(media, audio_languages=[None, "fr"])  # type: ignore[list-item]
    assert sel.audio_index == 2


def test_bitmap_with_default_and_forced_flags_is_never_chosen() -> None:
    subs = (
        sub(2, "eng", text=False, default=True),
        sub(3, "eng", text=False, forced=True, default=True),
    )
    media = make_media("matroska", audios=(aud(1, "eng"),), subtitles=subs)
    for langs in ((), ("en",), ("de",)):
        sel = select_tracks(media, subtitle_languages=langs)
        assert (sel.subtitle, sel.subtitle_rule) == (None, SubtitleRule.NONE)


def test_only_bitmap_in_preferred_language_falls_back_to_text_default() -> None:
    subs = (sub(2, "eng", text=False), sub(3, "fre", default=True))
    media = make_media("matroska", audios=(aud(1, "eng"),), subtitles=subs)
    assert describe(select_tracks(media, subtitle_languages=("en",)))[2:] == ("s3", "default")


def test_forced_unknown_audio_matches_und_and_untagged_but_not_tagged() -> None:
    media = make_media("matroska", audios=(aud(1, "und"),), subtitles=(sub(2, "eng", forced=True),))
    assert select_tracks(media).subtitle is None
    media = make_media("matroska", audios=(aud(1, None),), subtitles=(sub(2, "und", forced=True),))
    assert describe(select_tracks(media))[2:] == ("s2", "forced")


def test_forced_in_preferred_subtitle_language_but_not_audio_language_is_off() -> None:
    media = make_media("matroska", audios=(aud(1, "eng"),), subtitles=(sub(2, "fre", forced=True),))
    assert select_tracks(media, subtitle_languages=("fr",)).subtitle is None


def test_forced_external_beats_forced_embedded() -> None:
    media = make_media(
        "matroska", audios=(aud(1, "eng"),), subtitles=(sub(2, "eng", forced=True, default=True),)
    )
    sel = select_tracks(media, (ext("x.en.forced.srt", "en", forced=True),))
    assert describe(sel)[2:] == ("x.en.forced.srt", "forced")


def test_external_beats_embedded_default_and_hi_loses_even_with_default() -> None:
    media = make_media(
        "matroska", audios=(aud(1, "eng"),), subtitles=(sub(2, "eng", default=True),)
    )
    assert (
        describe(select_tracks(media, (ext("a.srt", "en"),), subtitle_languages=("en",)))[2]
        == "a.srt"
    )
    media = make_media(
        "matroska",
        audios=(aud(1, "eng"),),
        subtitles=(sub(2, "eng", default=True, hi=True), sub(3, "eng", default=True)),
    )
    assert describe(select_tracks(media, subtitle_languages=("en",)))[2] == "s3"
    # default beats not-HI: HI+default over plain non-default
    media = make_media(
        "matroska",
        audios=(aud(1, "eng"),),
        subtitles=(sub(2, "eng", default=True, hi=True), sub(3, "eng")),
    )
    assert describe(select_tracks(media, subtitle_languages=("en",)))[2] == "s2"


def test_forced_default_flag_only_counts_through_forced_rule() -> None:
    media = make_media(
        "matroska", audios=(aud(1, "eng"),), subtitles=(sub(2, "fre", forced=True, default=True),)
    )
    assert select_tracks(media).subtitle is None


# --- hypothesis laws ---------------------------------------------------------------------------

LANGS = st.sampled_from([None, "", "und", "eng", "en", "fre", "fra", "fr", "ger", "de", "pt-BR"])
PREFS = st.lists(st.sampled_from(["en", "eng", "fr", "de", "und", "", "pt", "xx"]), max_size=4)


@st.composite
def scenario(draw: st.DrawFn):  # type: ignore[no-untyped-def]
    n_a = draw(st.integers(0, 3))
    audios = tuple(
        AudioStream(
            index=i, codec="aac", channels=2, language=draw(LANGS), default=draw(st.booleans())
        )
        for i in range(n_a)
    )
    n_s = draw(st.integers(0, 5))
    subs = tuple(
        SubtitleStream(
            index=10 + i,
            codec="x",
            is_text=draw(st.booleans()),
            language=draw(LANGS),
            default=draw(st.booleans()),
            forced=draw(st.booleans()),
            hearing_impaired=draw(st.booleans()),
        )
        for i in range(n_s)
    )
    n_e = draw(st.integers(0, 3))
    exts = tuple(
        ExternalSubtitle(
            path=Path(f"/v/e{i}.srt"),
            language=draw(LANGS),
            forced=draw(st.booleans()),
            hearing_impaired=draw(st.booleans()),
            default=draw(st.booleans()),
        )
        for i in range(n_e)
    )
    return audios, subs, exts, draw(PREFS), draw(PREFS)


@settings(max_examples=300, deadline=None)
@given(scenario())
def test_laws(s) -> None:  # type: ignore[no-untyped-def]
    audios, subs, exts, apref, spref = s
    media = make_media("matroska", audios=audios, subtitles=subs)
    sel = select_tracks(media, exts, audio_languages=apref, subtitle_languages=spref)
    if audios:
        assert sel.audio_index in {a.index for a in audios}
    else:
        assert sel.audio_index is None
    if sel.subtitle is None:
        assert sel.subtitle_rule == SubtitleRule.NONE
    else:
        assert sel.subtitle in (*subs, *exts)
        if isinstance(sel.subtitle, SubtitleStream):
            assert sel.subtitle.is_text
        if sel.subtitle.forced:
            assert sel.subtitle_rule == SubtitleRule.FORCED
        else:
            assert sel.subtitle_rule != SubtitleRule.FORCED
        if sel.subtitle_rule == SubtitleRule.PREFERRED:
            assert language_key(sel.subtitle.language) in {language_key(p) for p in spref}
    # input order independence for embedded streams (sorted by index) and audio
    shuffled_a, shuffled_s = list(reversed(audios)), list(reversed(subs))
    media2 = make_media("matroska", audios=tuple(shuffled_a), subtitles=tuple(shuffled_s))
    assert select_tracks(media2, exts, audio_languages=apref, subtitle_languages=spref) == sel
