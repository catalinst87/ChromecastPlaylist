"""Default audio and subtitle track selection (M3.6).

``select_tracks(media, external, audio_languages=..., subtitle_languages=...)`` picks the tracks a
file starts with when the user has no remembered choice for it. It is pure: no I/O, no clock, no
globals. A remembered per-file choice (store, M4) always wins over these rules; the caller applies
it instead of calling this function.

Languages
    Every language (stream tag, external file tag, preference) is reduced to a key before it is
    compared: lower case, the region or script after ``-`` or ``_`` dropped (``pt-BR`` -> ``pt``),
    ISO 639-2 codes, bibliographic and terminology, mapped to ISO 639-1 where the table knows them
    (``eng`` and ``en`` match; ``fre``, ``fra`` and ``fr`` match; ``ger``, ``deu`` and ``de``
    match). A code the table does not know is compared as it is. ``und``, ``zxx``, ``mul``,
    ``mis``, an empty tag and no tag mean "unknown language": an unknown language never matches a
    preference. Norwegian ``no``, ``nb`` and ``nn`` stay three different languages. Preference
    lists are tried in order; duplicates and unknown entries in them are ignored.

Audio
    1. The first preferred audio language (in list order) that some audio stream has. Among the
       streams in that language: the default-flagged one, then the lowest index.
    2. No preference matches (or the list is empty): the default-flagged stream, then the lowest
       index (the same fallback as ``decision.plan``).
    3. No audio stream: none.

Subtitles (candidates: the embedded streams of ``media`` and the ``external`` files)
    Only text tracks are picked automatically. A bitmap stream (PGS, VobSub, DVB) can only be
    burned in, which re-encodes the video, so it is never turned on by default; the user can still
    pick it. Then, first rule that gives a track:

    1. Preferred language: the first preferred subtitle language (in list order) that has a full
       (not forced) text track. Shown even when the audio is in the same language: the user listed
       the language, so they want it.
    2. Forced: a forced text track in the language of the selected audio (forced tracks translate
       only the foreign parts of a film). When the audio language is unknown, a forced track with
       an unknown language counts as matching (both untagged: it belongs to that audio). When
       there is no audio stream, this rule is skipped.
    3. Default flag: a full text track with the default flag, whatever its language (the file's
       author meant it to be shown; the same fallback as players such as mpv). A forced track
       with the default flag only counts through rule 2.
    4. Otherwise: subtitles off.

    Ties inside one rule: an external file before an embedded stream (the user put it next to the
    video), then the default flag, then not hearing-impaired (SDH/CC), then the original order
    (embedded by stream index, external in discovery order).

The result names the rule that chose each track (``AudioRule``, ``SubtitleRule``) so the caller can
log it with the plan.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from chromecastplaylist.core.models import AudioStream, MediaInfo, SubtitleStream
from chromecastplaylist.core.subtitles import ExternalSubtitle

# ISO 639-1 code, then the ISO 639-2 codes (bibliographic first when it differs) that mean it.
# A language with no 639-1 code (``fil``) is listed by its 639-2 code alone.
_LANGUAGE_TABLE = """
af afr|am amh|ar ara|az aze|be bel|bg bul|bn ben|bo tib bod|bs bos|ca cat|cs cze ces|cy wel cym
da dan|de ger deu|el gre ell|en eng|es spa|et est|eu baq eus|fa per fas|fi fin|fil|fr fre fra
ga gle|gl glg|gu guj|he heb|hi hin|hr hrv|hu hun|hy arm hye|id ind|is ice isl|it ita|ja jpn
ka geo kat|kk kaz|km khm|kn kan|ko kor|ku kur|lb ltz|lo lao|lt lit|lv lav|mi mao mri|mk mac mkd
ml mal|mn mon|mr mar|ms may msa|mt mlt|my bur mya|nb nob|ne nep|nl dut nld|nn nno|no nor|pa pan
pl pol|ps pus|pt por|ro rum ron|ru rus|si sin|sk slo slk|sl slv|so som|sq alb sqi|sr srp|sv swe
sw swa|ta tam|te tel|th tha|tl tgl|tr tur|uk ukr|ur urd|uz uzb|vi vie|yi yid|zh chi zho|zu zul
"""
_TO_KEY: dict[str, str] = {
    code: codes[0]
    for entry in _LANGUAGE_TABLE.replace("\n", "|").split("|")
    if (codes := entry.split())
    for code in codes
}
_UNKNOWN = frozenset({"", "und", "zxx", "mul", "mis"})


def language_key(language: str | None) -> str | None:
    """The comparable key of a language tag (``eng`` -> ``en``), or None for an unknown language."""
    if language is None:
        return None
    base = language.strip().lower().replace("_", "-").split("-", 1)[0]
    if base in _UNKNOWN:
        return None
    return _TO_KEY.get(base, base)


class AudioRule(StrEnum):
    PREFERRED = "preferred"
    DEFAULT = "default"
    NONE = "none"


class SubtitleRule(StrEnum):
    PREFERRED = "preferred"
    FORCED = "forced"
    DEFAULT = "default"
    NONE = "none"


type SubtitleTrack = SubtitleStream | ExternalSubtitle


@dataclass(frozen=True, slots=True)
class TrackSelection:
    """The default tracks; ``audio_index`` is an ffprobe stream index (for ``PlanChoices``)."""

    audio_index: int | None
    audio_rule: AudioRule
    subtitle: SubtitleTrack | None
    subtitle_rule: SubtitleRule


def _keys(languages: Iterable[str]) -> list[str]:
    keys: list[str] = []
    for language in languages:
        key = language_key(language)
        if key is not None and key not in keys:
            keys.append(key)
    return keys


def _select_audio(
    streams: Sequence[AudioStream], preferred: list[str]
) -> tuple[AudioStream | None, AudioRule]:
    if not streams:
        return None, AudioRule.NONE

    def best(group: Iterable[AudioStream]) -> AudioStream:
        return min(group, key=lambda a: (not a.default, a.index))

    for key in preferred:
        matching = [a for a in streams if language_key(a.language) == key]
        if matching:
            return best(matching), AudioRule.PREFERRED
    return best(streams), AudioRule.DEFAULT


def _subtitle_rank(order: int, track: SubtitleTrack) -> tuple[bool, bool, bool, int]:
    return (
        not isinstance(track, ExternalSubtitle),
        not track.default,
        track.hearing_impaired,
        order,
    )


def _best(candidates: list[tuple[int, SubtitleTrack]]) -> SubtitleTrack | None:
    if not candidates:
        return None
    return min(candidates, key=lambda c: _subtitle_rank(*c))[1]


def _select_subtitle(
    tracks: list[SubtitleTrack],
    preferred: list[str],
    audio: AudioStream | None,
) -> tuple[SubtitleTrack | None, SubtitleRule]:
    # Bitmap streams are burn-in only (a video re-encode), never turned on by default.
    usable = [
        (order, t) for order, t in enumerate(tracks) if isinstance(t, ExternalSubtitle) or t.is_text
    ]
    full = [(o, t) for o, t in usable if not t.forced]
    for key in preferred:
        chosen = _best([(o, t) for o, t in full if language_key(t.language) == key])
        if chosen is not None:
            return chosen, SubtitleRule.PREFERRED
    if audio is not None:
        audio_key = language_key(audio.language)
        chosen = _best(
            [(o, t) for o, t in usable if t.forced and language_key(t.language) == audio_key]
        )
        if chosen is not None:
            return chosen, SubtitleRule.FORCED
    chosen = _best([(o, t) for o, t in full if t.default])
    if chosen is not None:
        return chosen, SubtitleRule.DEFAULT
    return None, SubtitleRule.NONE


def select_tracks(
    media: MediaInfo,
    external: Sequence[ExternalSubtitle] = (),
    *,
    audio_languages: Sequence[str] = (),
    subtitle_languages: Sequence[str] = (),
) -> TrackSelection:
    """The default audio stream and subtitle track for ``media`` (rules in the module docstring)."""
    audio, audio_rule = _select_audio(media.audio, _keys(audio_languages))
    embedded = sorted(media.subtitles, key=lambda s: s.index)
    subtitle, subtitle_rule = _select_subtitle(
        [*external, *embedded], _keys(subtitle_languages), audio
    )
    return TrackSelection(
        audio_index=audio.index if audio is not None else None,
        audio_rule=audio_rule,
        subtitle=subtitle,
        subtitle_rule=subtitle_rule,
    )
