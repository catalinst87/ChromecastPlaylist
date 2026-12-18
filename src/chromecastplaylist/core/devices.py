"""Device capability profiles and the model-name to profile mapping.

A :class:`CapabilityProfile` says what a Cast device can play directly. The decision engine
(``core/decision.py``, M1.3) reads it; nothing here does I/O.

Evidence. Every limit carries an :class:`Evidence` value so that a guess is never mistaken for a
fact (project rule: facts about Chromecast behaviour are verified on a device before the decision
engine relies on them):

* ``HARDWARE``: measured on a real device with eyes and ears (Chromecast Gen1, 2026-11-15, M0
  device spike).
* ``DOCS``: stated on Google's "Supported Media for Google Cast" page (checked 2026-11-15) and not
  measured here. Good enough to direct-play the headline case (H.264 High at the documented level);
  every Gen1 mismatch found so far was *outside* the documented range, never inside it.
  A documented entry capped to a smaller box (the same codec at a lower resolution than Google
  lists) is still ``DOCS``; a combination Google does not state (a higher frame rate, say) is not.
* ``ASSUMED``: inferred or derived (not stated by Google), or contradicted by a measurement
  elsewhere. The decision engine must not direct-play on an ``ASSUMED`` entry (see
  :attr:`Evidence.direct_ok` and :meth:`VideoLimit.fits_trusted`).

What is *absent* from a profile is unsupported: HEVC, VP9 and MPEG-TS on Gen1 were rejected by the
device (error 104 / ``LOAD_FAILED``) and therefore have no entry there.

ffprobe vocabulary is used throughout: codec names (``h264``, ``hevc``, ``vp8``, ``vp9``, ``av1``),
lower-case profile names (``high``, ``main 10``, ``profile 2``), integer levels (H.264 level x 10,
HEVC level x 30) and the container names of :func:`chromecastplaylist.core.models.container_kind`.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType

from chromecastplaylist.core.errors import ProfileError, UnknownProfileError
from chromecastplaylist.core.models import HdrFormat


class Evidence(StrEnum):
    """How well a capability is known (see the module docstring)."""

    HARDWARE = "hardware"
    DOCS = "docs"
    ASSUMED = "assumed"

    @property
    def rank(self) -> int:
        return _EVIDENCE_RANK[self]

    @property
    def direct_ok(self) -> bool:
        """True when the decision engine may direct-play on this evidence."""
        return self is not Evidence.ASSUMED


_EVIDENCE_RANK = {Evidence.ASSUMED: 0, Evidence.DOCS: 1, Evidence.HARDWARE: 2}


def weaker(a: Evidence, b: Evidence) -> Evidence:
    """The less certain of two evidence values."""
    return a if a.rank <= b.rank else b


# H.264 level numbers as ffprobe reports them (level x 10) and HEVC levels (level x 30).
H264_L4_0 = 40
H264_L4_1 = 41
H264_L4_2 = 42
H264_L5_1 = 51
H264_L5_2 = 52
HEVC_L5_1 = 153

H264_PROFILES = frozenset({"baseline", "constrained baseline", "main", "high"})
"""H.264 profiles the Cast hardware decodes ("High Profile" in Google's table; Baseline and Main are
subsets of High; only High was tested on hardware)."""

VIDEO_CONTAINERS = frozenset({"mp4", "matroska", "webm", "mpegts", "mov"})
"""Containers (``container_kind`` names) that can carry video. ``mp3``, ``ogg`` and ``wav`` are
audio-only files: a profile lists them for audio playback, never for video."""

WEBM_VIDEO_CODECS = frozenset({"vp8", "vp9", "av1"})
"""The only video codecs WebM allows."""


def video_codec_fits_container(codec: str, container: str) -> bool:
    """Codec/container validity independent of any device (so hand-built profiles cannot break it).

    Video only goes into video containers; WebM carries VP8/VP9/AV1 only; HEVC is never allowed in
    MPEG-TS (Google: "HEVC is not supported on Transport Stream containers").
    """
    codec = codec.lower()
    container = container.lower()
    if container not in VIDEO_CONTAINERS:
        return False
    if container == "webm":
        return codec in WEBM_VIDEO_CODECS
    return not (codec == "hevc" and container == "mpegts")


FPS_TOLERANCE = 0.1
"""A stream at 30.03 fps is "30 fps"; 59.94 and 29.97 are below their nominal rate anyway."""


@dataclass(frozen=True, slots=True)
class ResolutionLimit:
    """One accepted combination: up to ``width`` x ``height`` at up to ``fps`` frames per second."""

    width: int
    height: int
    fps: float
    evidence: Evidence

    def fits(self, width: int, height: int, fps: float | None) -> bool:
        """True when the stream fits the box. Unknown (``None``) fps is not checked."""
        if width > self.width or height > self.height:
            return False
        return fps is None or fps <= self.fps + FPS_TOLERANCE

    def dominates(self, other: "ResolutionLimit") -> bool:
        return (
            self.width >= other.width
            and self.height >= other.height
            and self.fps >= other.fps
            and self.evidence.rank >= other.evidence.rank
        )


@dataclass(frozen=True, slots=True)
class VideoLimit:
    """What the device decodes for one video codec.

    ``tiers`` are alternatives ("1080p30 or 720p60"). An empty ``profiles`` or ``containers`` set
    means "no restriction beyond the profile's own". ``max_level`` is in ffprobe units and is also
    the encode target. A declared level above it is not judged for pictures at most
    ``level_free_height`` lines high (hardware, Gen1: a 640x360 H.264 stream declaring level 5.1
    plays, but 1080p High at level 5.0 stalls even relabelled to 4.1). ``allow_interlaced`` is False
    everywhere: Gen1 showed combing on interlaced H.264 (deinterlace first).
    """

    codec: str
    tiers: tuple[ResolutionLimit, ...]
    evidence: Evidence
    profiles: frozenset[str] = frozenset()
    max_level: int | None = None
    level_free_height: int = 0
    max_bit_depth: int = 8
    allow_interlaced: bool = False
    containers: frozenset[str] = frozenset()
    note: str = ""

    def fits(
        self, width: int, height: int, fps: float | None, *, hardware_only: bool = False
    ) -> bool:
        """True when the picture size and frame rate fit a tier (only measured tiers if asked)."""
        return any(
            tier.fits(width, height, fps)
            for tier in self.tiers
            if not hardware_only or tier.evidence is Evidence.HARDWARE
        )

    def fits_trusted(self, width: int, height: int, fps: float | None) -> bool:
        """Like :meth:`fits`, but only through tiers the engine may direct-play on.

        Needs the limit itself and the tier to be non-``ASSUMED`` (:attr:`Evidence.direct_ok`).
        """
        return self.evidence.direct_ok and any(
            tier.fits(width, height, fps) for tier in self.tiers if tier.evidence.direct_ok
        )

    def profile_ok(self, profile: str | None) -> bool:
        """An unknown profile (``None``) is refused when the limit names profiles."""
        if not self.profiles:
            return True
        return profile is not None and profile.strip().lower() in self.profiles

    def level_ok(self, level: int | None, height: int | None = None) -> bool:
        """Unknown levels (``None``, zero, negative) cannot be judged and pass: size decides.

        A known ``height`` of at most ``level_free_height`` lines passes whatever its level.
        """
        if self.max_level is None or level is None or level <= 0:
            return True
        if height is not None and 0 < height <= self.level_free_height:
            return True
        return level <= self.max_level

    def bit_depth_ok(self, bit_depth: int) -> bool:
        return bit_depth <= self.max_bit_depth

    def container_ok(self, container: str) -> bool:
        return not self.containers or container in self.containers

    @property
    def max_resolution(self) -> tuple[int, int]:
        """Width and height of the largest tier by pixel count."""
        best = max(self.tiers, key=lambda t: (t.width * t.height, t.fps))
        return best.width, best.height


@dataclass(frozen=True, slots=True)
class AudioLimit:
    """What the device accepts for one audio codec.

    ``passthrough`` means the Cast device forwards the bitstream and the connected TV or receiver
    decodes it, so support depends on that equipment (AC-3, E-AC-3). Stereo AAC is the safe default.
    """

    codec: str
    max_channels: int
    evidence: Evidence
    passthrough: bool = False
    note: str = ""


@dataclass(frozen=True, slots=True)
class ContainerLimit:
    """A container the device is documented or measured to take."""

    name: str
    evidence: Evidence
    note: str = ""


@dataclass(frozen=True, slots=True)
class CapabilityProfile:
    """Everything the decision engine needs to know about a kind of device."""

    id: str
    display_name: str
    supports_video: bool
    video: tuple[VideoLimit, ...]
    audio: tuple[AudioLimit, ...]
    containers: tuple[ContainerLimit, ...]
    hdr_formats: frozenset[HdrFormat] = frozenset()
    measured_on: str | None = None
    verify: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def hardware_verified(self) -> bool:
        """True when this profile (or part of it) was measured on a real device."""
        return self.measured_on is not None

    def video_limit(self, codec: str) -> VideoLimit | None:
        """The limit for ``codec`` (ffprobe codec name), or None when it is unsupported."""
        return next((v for v in self.video if v.codec == codec.lower()), None)

    def audio_limit(self, codec: str) -> AudioLimit | None:
        return next((a for a in self.audio if a.codec == codec.lower()), None)

    def container_limit(self, container: str) -> ContainerLimit | None:
        return next((c for c in self.containers if c.name == container.lower()), None)

    def supports_hdr(self, hdr: HdrFormat) -> bool:
        """SDR always passes; an HDR format passes only when the profile lists it."""
        return hdr is HdrFormat.NONE or hdr in self.hdr_formats

    def video_in_container(self, codec: str, container: str) -> bool:
        """True when ``codec`` is supported, ``container`` is listed and the codec may be in it.

        Evidence is not considered (check ``container_limit(...).evidence``). The codec/container
        rules of :func:`video_codec_fits_container` always apply: video never goes into an
        audio-only container, WebM takes only VP8/VP9/AV1, and HEVC is never allowed in MPEG-TS,
        whatever the limits of a (possibly hand-built) profile say.
        """
        limit = self.video_limit(codec)
        name = container.lower()
        return (
            limit is not None
            and video_codec_fits_container(limit.codec, name)
            and self.container_limit(name) is not None
            and limit.container_ok(name)
        )


# ---------------------------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------------------------

_HW = Evidence.HARDWARE
_DOCS = Evidence.DOCS
_ASSUMED = Evidence.ASSUMED


def _tier(width: int, height: int, fps: float, evidence: Evidence) -> ResolutionLimit:
    return ResolutionLimit(width, height, fps, evidence)


_UHD = (3840, 2160)
_FHD = (1920, 1080)
_HD = (1280, 720)

_AC3_NOTE = "passthrough: the TV or receiver decodes it; stereo AAC is the safe default"


def _audio_set(
    *,
    aac: Evidence,
    mp3: Evidence,
    ac3: Evidence | None,
    eac3: Evidence | None,
    other: Evidence,
) -> tuple[AudioLimit, ...]:
    """The audio codecs Google lists, with the evidence for each. Stereo is the verified layout."""
    items = [
        AudioLimit("aac", 2, aac, note="stereo AAC-LC verified; multichannel AAC not tested"),
        AudioLimit("mp3", 2, mp3),
    ]
    if ac3 is not None:
        items.append(AudioLimit("ac3", 6, ac3, passthrough=True, note=_AC3_NOTE))
    if eac3 is not None:
        items.append(AudioLimit("eac3", 6, eac3, passthrough=True, note=_AC3_NOTE))
    items += [AudioLimit(codec, 2, other) for codec in ("opus", "vorbis", "flac")]
    return tuple(items)


def _containers(**evidence: Evidence) -> tuple[ContainerLimit, ...]:
    return tuple(ContainerLimit(name, ev) for name, ev in evidence.items())


_DOCS_VERIFY = (
    "whole profile comes from Google's Supported Media page and was never run on this model"
)
_CONTAINER_VERIFY = "Matroska and MPEG-TS direct play (Gen1 plays Matroska, rejects MPEG-TS)"

_H264_GEN1_NOTE = (
    "hardware (Gen1): High, 8-bit, progressive plays up to 1080p30; 1080p60 L4.2 stutters; "
    "10-bit is garbled; interlaced shows combing; a level 5.1 flag on 640x360 plays; "
    "1080p High at level 5.0 stalls (also relabelled to 4.1), re-encoded to level 4.1 it plays"
)


def _gen1_2() -> CapabilityProfile:
    return CapabilityProfile(
        id="gen1_2",
        display_name="Chromecast (1st/2nd generation)",
        supports_video=True,
        video=(
            VideoLimit(
                "h264",
                (_tier(*_FHD, 30, _HW), _tier(*_HD, 60, _DOCS)),
                _HW,
                profiles=H264_PROFILES,
                max_level=H264_L4_1,
                level_free_height=720,
                note=_H264_GEN1_NOTE,
            ),
            VideoLimit(
                "vp8",
                (_tier(*_FHD, 30, _DOCS), _tier(*_HD, 60, _DOCS)),
                _DOCS,
                containers=frozenset({"webm"}),
            ),
        ),
        audio=_audio_set(aac=_HW, mp3=_HW, ac3=_HW, eac3=_DOCS, other=_DOCS),
        containers=_containers(mp4=_HW, matroska=_HW, webm=_DOCS, mp3=_DOCS, ogg=_DOCS, wav=_DOCS),
        measured_on="Chromecast Gen1 (Eureka Dongle, cast build 1.36.157768), 2026-11-15",
        verify=(
            "Gen2 behaves like Gen1 (only a Gen1 was tested)",
            "H.264 Baseline and Main profiles (inferred from High, which was tested)",
            "H.264 declared level above 4.1 between 361 and 720 lines (360 plays at 5.1, 1080 "
            "stalls at 5.0)",
            "720p60 H.264 and VP8/WebM (documented, not tested)",
            "E-AC-3, Opus, Vorbis, FLAC audio; plain MP3, OGG, WAV files (documented, not tested)",
            "multichannel AAC (only stereo was tested)",
            "AC-3/E-AC-3 passthrough to an AV receiver (only TV speakers were tested)",
        ),
        notes=(
            "hardware: HEVC and VP9 are rejected (error 104); H.264 in MPEG-TS is rejected "
            "(LOAD_FAILED, protocol level only); Matroska with H.264 plus AAC, AC-3 or MP3 plays",
            "the model name 'Chromecast' is also reported by Gen3, so Gen3 owners get this "
            "conservative profile until they pick Gen3 (user override)",
        ),
    )


def _gen3() -> CapabilityProfile:
    return CapabilityProfile(
        id="gen3",
        display_name="Chromecast (3rd generation)",
        supports_video=True,
        video=(
            VideoLimit(
                "h264",
                (_tier(*_FHD, 60, _DOCS),),
                _DOCS,
                profiles=H264_PROFILES,
                max_level=H264_L4_2,
            ),
            VideoLimit(
                "vp8",
                (_tier(*_FHD, 30, _DOCS), _tier(*_HD, 60, _DOCS)),
                _DOCS,
                containers=frozenset({"webm"}),
            ),
        ),
        audio=_audio_set(aac=_DOCS, mp3=_DOCS, ac3=_DOCS, eac3=_DOCS, other=_DOCS),
        containers=_containers(
            mp4=_DOCS,
            webm=_DOCS,
            mp3=_DOCS,
            ogg=_DOCS,
            wav=_DOCS,
            matroska=_ASSUMED,
            mpegts=_ASSUMED,
        ),
        verify=(_DOCS_VERIFY, _CONTAINER_VERIFY, "interlaced and 10-bit H.264 (Gen1 fails both)"),
        notes=("Gen1 rejected H.264 in MPEG-TS although Google lists MP2T, so it is not trusted",),
    )


def _hevc(tiers: tuple[ResolutionLimit, ...]) -> VideoLimit:
    return VideoLimit(
        "hevc",
        tiers,
        _DOCS,
        profiles=frozenset({"main", "main 10"}),
        max_level=HEVC_L5_1,
        max_bit_depth=10,
        containers=frozenset({"mp4"}),
        note="HEVC is not supported in MPEG-TS (Google); MP4 only",
    )


def _vp9(profiles: frozenset[str], tiers: tuple[ResolutionLimit, ...]) -> VideoLimit:
    return VideoLimit(
        "vp9", tiers, _DOCS, profiles=profiles, max_bit_depth=10, note="Profile 2 is 10-bit"
    )


_GOOGLE_TV_HDR_VERIFY = (
    "HDR10 and Dolby Vision on this model are not on Google's Supported Media page (it lists HDR "
    "only for Chromecast Ultra); taken from the device's known capabilities, never run here"
)
_VP9_P0_P2 = frozenset({"profile 0", "profile 2"})
_VP9_P2 = frozenset({"profile 2"})
_HDR_UHD = frozenset({HdrFormat.HDR10, HdrFormat.DOLBY_VISION})


def _ultra() -> CapabilityProfile:
    return CapabilityProfile(
        id="ultra",
        display_name="Chromecast Ultra",
        supports_video=True,
        video=(
            VideoLimit(
                "h264",
                (_tier(*_FHD, 60, _DOCS),),
                _DOCS,
                profiles=H264_PROFILES,
                max_level=H264_L4_2,
            ),
            VideoLimit("vp8", (_tier(*_UHD, 30, _DOCS),), _DOCS, containers=frozenset({"webm"})),
            _hevc((_tier(*_UHD, 60, _DOCS),)),
            _vp9(_VP9_P0_P2, (_tier(*_UHD, 60, _DOCS),)),
        ),
        audio=_audio_set(aac=_DOCS, mp3=_DOCS, ac3=_DOCS, eac3=_DOCS, other=_DOCS),
        containers=_containers(
            mp4=_DOCS,
            webm=_DOCS,
            mp3=_DOCS,
            ogg=_DOCS,
            wav=_DOCS,
            matroska=_ASSUMED,
            mpegts=_ASSUMED,
        ),
        hdr_formats=_HDR_UHD,
        verify=(
            _DOCS_VERIFY,
            _CONTAINER_VERIFY,
            "HDR10 and Dolby Vision (also needs an HDR TV; otherwise tone-map)",
            "VP9 in MP4 (Google lists VP9 for the device, not the container)",
        ),
    )


def _google_tv(
    profile_id: str,
    name: str,
    *,
    h264_tiers: tuple[ResolutionLimit, ...],
    hevc_tiers: tuple[ResolutionLimit, ...],
    vp9_tiers: tuple[ResolutionLimit, ...],
    h264_level: int,
    hdr: frozenset[HdrFormat],
    extra_video: tuple[VideoLimit, ...] = (),
    verify: tuple[str, ...] = (),
    notes: tuple[str, ...] = (),
) -> CapabilityProfile:
    return CapabilityProfile(
        id=profile_id,
        display_name=name,
        supports_video=True,
        video=(
            VideoLimit("h264", h264_tiers, _DOCS, profiles=H264_PROFILES, max_level=h264_level),
            _hevc(hevc_tiers),
            _vp9(_VP9_P2, vp9_tiers),
            *extra_video,
        ),
        audio=_audio_set(aac=_DOCS, mp3=_DOCS, ac3=_DOCS, eac3=_DOCS, other=_DOCS),
        containers=_containers(
            mp4=_DOCS,
            webm=_DOCS,
            mp3=_DOCS,
            ogg=_DOCS,
            wav=_DOCS,
            matroska=_ASSUMED,
            mpegts=_ASSUMED,
        ),
        hdr_formats=hdr,
        verify=(
            _DOCS_VERIFY,
            _CONTAINER_VERIFY,
            "VP9 Profile 0 (Google lists only Profile 2, so only Profile 2 is allowed)",
            *((_GOOGLE_TV_HDR_VERIFY,) if hdr else ()),
            *verify,
        ),
        notes=notes,
    )


def _google_tv_hd() -> CapabilityProfile:
    return _google_tv(
        "google_tv_hd",
        "Chromecast with Google TV (HD)",
        h264_tiers=(_tier(*_FHD, 60, _ASSUMED), _tier(*_FHD, 30, _DOCS)),
        hevc_tiers=(_tier(*_FHD, 60, _DOCS),),
        vp9_tiers=(_tier(*_FHD, 60, _DOCS),),
        h264_level=H264_L5_1,
        hdr=frozenset(),
        verify=(
            "Google lists one 'Chromecast with Google TV' entry for the HD and 4K models: the HD "
            "model's HEVC and VP9 1080p60 tiers are that entry capped at its 1080p output; its "
            "H.264 1080p60 tier is derived from level 5.1 (Google lists 4K30), hence ASSUMED",
        ),
        notes=("no HDR on the HD model: HDR sources are tone-mapped",),
    )


def _google_tv_4k() -> CapabilityProfile:
    return _google_tv(
        "google_tv_4k",
        "Chromecast with Google TV (4K)",
        h264_tiers=(_tier(*_UHD, 30, _DOCS), _tier(*_FHD, 60, _ASSUMED)),
        hevc_tiers=(_tier(*_UHD, 60, _DOCS),),
        vp9_tiers=(_tier(*_UHD, 60, _DOCS),),
        h264_level=H264_L5_1,
        hdr=_HDR_UHD,
        verify=("H.264 1080p60 (derived from level 5.1, hence ASSUMED; Google lists 4K30)",),
        notes=("the model name 'Chromecast' may be reported by this device: pick this profile",),
    )


def _google_tv_streamer() -> CapabilityProfile:
    return _google_tv(
        "google_tv_streamer",
        "Google TV Streamer",
        h264_tiers=(_tier(*_UHD, 60, _DOCS),),
        hevc_tiers=(_tier(*_UHD, 60, _DOCS),),
        vp9_tiers=(_tier(*_UHD, 60, _DOCS),),
        h264_level=H264_L5_2,
        hdr=_HDR_UHD,
        extra_video=(
            VideoLimit(
                "av1",
                (_tier(*_UHD, 60, _DOCS),),
                _DOCS,
                profiles=frozenset({"main"}),
                max_bit_depth=10,
                containers=frozenset({"mp4", "webm"}),
                note="only the Google TV Streamer lists AV1 (Main profile, level 5.1)",
            ),
        ),
        verify=("AV1 in MP4 and WebM",),
    )


def _audio_only() -> CapabilityProfile:
    return CapabilityProfile(
        id="audio_only",
        display_name="Audio-only Cast device",
        supports_video=False,
        video=(),
        audio=tuple(
            AudioLimit(codec, 2, _DOCS) for codec in ("aac", "mp3", "opus", "vorbis", "flac")
        ),
        containers=_containers(mp4=_DOCS, webm=_DOCS, mp3=_DOCS, ogg=_DOCS, wav=_DOCS),
        verify=(_DOCS_VERIFY, "FLAC up to 96 kHz/24-bit; WAV (LPCM) files"),
        notes=("no AC-3/E-AC-3: speakers have no TV or receiver to pass the bitstream to",),
    )


GEN1_2 = _gen1_2()
GEN3 = _gen3()
ULTRA = _ultra()
GOOGLE_TV_HD = _google_tv_hd()
GOOGLE_TV_4K = _google_tv_4k()
GOOGLE_TV_STREAMER = _google_tv_streamer()
AUDIO_ONLY = _audio_only()


# ---------------------------------------------------------------------------------------------
# Groups: lowest common profile
# ---------------------------------------------------------------------------------------------


def _both_or_one(a: frozenset[str], b: frozenset[str]) -> frozenset[str] | None:
    """Intersection of two "empty means unrestricted" sets; None when it is impossible."""
    if not a:
        return b
    if not b:
        return a
    common = a & b
    return common or None


def _intersect_tiers(
    a: Sequence[ResolutionLimit], b: Sequence[ResolutionLimit]
) -> tuple[ResolutionLimit, ...]:
    candidates: dict[tuple[int, int, float], ResolutionLimit] = {}
    for x in a:
        for y in b:
            tier = ResolutionLimit(
                min(x.width, y.width),
                min(x.height, y.height),
                min(x.fps, y.fps),
                weaker(x.evidence, y.evidence),
            )
            key = (tier.width, tier.height, tier.fps)
            kept = candidates.get(key)
            if kept is None or tier.evidence.rank > kept.evidence.rank:
                candidates[key] = tier
    tiers = list(candidates.values())
    minimal = [t for t in tiers if not any(o is not t and o.dominates(t) for o in tiers)]
    minimal.sort(key=lambda t: (-t.width * t.height, -t.fps))
    return tuple(minimal)


def _join_notes(*notes: str) -> str:
    seen: list[str] = []
    for note in notes:
        if note and note not in seen:
            seen.append(note)
    return "; ".join(seen)


def _intersect_video(a: VideoLimit, b: VideoLimit) -> VideoLimit | None:
    profiles = _both_or_one(a.profiles, b.profiles)
    containers = _both_or_one(a.containers, b.containers)
    tiers = _intersect_tiers(a.tiers, b.tiers)
    if profiles is None or containers is None or not tiers:
        return None
    levels = [x for x in (a.max_level, b.max_level) if x is not None]
    return VideoLimit(
        codec=a.codec,
        tiers=tiers,
        evidence=weaker(a.evidence, b.evidence),
        profiles=profiles,
        max_level=min(levels) if levels else None,
        level_free_height=min(a.level_free_height, b.level_free_height),
        max_bit_depth=min(a.max_bit_depth, b.max_bit_depth),
        allow_interlaced=a.allow_interlaced and b.allow_interlaced,
        containers=containers,
        note=_join_notes(a.note, b.note),
    )


def _unique(items: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def group_profile(
    members: Sequence[CapabilityProfile],
    *,
    profile_id: str = "group",
    display_name: str = "Cast group (lowest common profile)",
) -> CapabilityProfile:
    """The profile every member can play: the intersection of their capabilities.

    A codec or container survives only if all members list it; limits take the minimum; evidence
    takes the weakest; passthrough is kept if any member passes through (the stricter reading); HDR
    survives only if all members show it; video is supported only if all members support it.
    """
    if not members:
        raise ProfileError("a group profile needs at least one member profile")
    result = members[0]
    for other in members[1:]:
        result = _intersect_two(result, other)
    return replace(result, id=profile_id, display_name=display_name)


def _intersect_two(a: CapabilityProfile, b: CapabilityProfile) -> CapabilityProfile:
    video: list[VideoLimit] = []
    for x in a.video:
        y = b.video_limit(x.codec)
        merged = _intersect_video(x, y) if y is not None else None
        if merged is not None:
            video.append(merged)
    audio: list[AudioLimit] = []
    for p in a.audio:
        q = b.audio_limit(p.codec)
        if q is not None:
            audio.append(
                AudioLimit(
                    p.codec,
                    min(p.max_channels, q.max_channels),
                    weaker(p.evidence, q.evidence),
                    passthrough=p.passthrough or q.passthrough,
                    note=_join_notes(p.note, q.note),
                )
            )
    containers: list[ContainerLimit] = []
    for c in a.containers:
        d = b.container_limit(c.name)
        if d is not None:
            containers.append(
                ContainerLimit(c.name, weaker(c.evidence, d.evidence), _join_notes(c.note, d.note))
            )
    supports_video = a.supports_video and b.supports_video
    return CapabilityProfile(
        id=a.id,
        display_name=a.display_name,
        supports_video=supports_video,
        video=tuple(video) if supports_video else (),
        audio=tuple(audio),
        containers=tuple(containers),
        hdr_formats=a.hdr_formats & b.hdr_formats,
        measured_on=a.measured_on if a.measured_on == b.measured_on else None,
        verify=_unique((*a.verify, *b.verify)),
        notes=_unique((*a.notes, *b.notes)),
    )


def _unmeasured(profile: CapabilityProfile) -> CapabilityProfile:
    """The profile with its hardware evidence downgraded to ``DOCS`` and ``measured_on`` cleared.

    The Gen1 measurements were made on one device, not on a group, so a group built from them does
    not claim to be measured (it still may direct-play wherever Gen1 did).
    """

    def down(evidence: Evidence) -> Evidence:
        return Evidence.DOCS if evidence is Evidence.HARDWARE else evidence

    return replace(
        profile,
        video=tuple(
            replace(
                v,
                evidence=down(v.evidence),
                tiers=tuple(replace(t, evidence=down(t.evidence)) for t in v.tiers),
            )
            for v in profile.video
        ),
        audio=tuple(replace(a, evidence=down(a.evidence)) for a in profile.audio),
        containers=tuple(replace(c, evidence=down(c.evidence)) for c in profile.containers),
        measured_on=None,
    )


GROUP = replace(
    _unmeasured(group_profile((GEN1_2,))),
    verify=(
        "Cast group playback was never run: the group profile is Gen1/2 capabilities, for audio "
        "and video, until the member devices are known",
        *GEN1_2.verify,
    ),
    notes=(
        "default for a Cast group: the conservative video-capable baseline (Gen1/2, the weakest "
        "member class); select another profile or use group_profile(members) for real members",
    ),
)
"""Default for ``cast_type == "group"``: the lowest common profile of video-capable members, started
from Gen1/2, so it plays audio and video. It is Gen1/2 capability without the hardware claim (a
group was never measured). Use :func:`group_profile` with the real members when known."""


# ---------------------------------------------------------------------------------------------
# Model name -> profile
# ---------------------------------------------------------------------------------------------

PROFILES: Mapping[str, CapabilityProfile] = MappingProxyType(
    {
        p.id: p
        for p in (
            GEN1_2,
            GEN3,
            ULTRA,
            GOOGLE_TV_HD,
            GOOGLE_TV_4K,
            GOOGLE_TV_STREAMER,
            AUDIO_ONLY,
            GROUP,
        )
    }
)
"""All built-in profiles by id; these ids are what a user override names."""

DEFAULT_PROFILE = GEN1_2
"""Conservative default for an unknown model: the 1st/2nd generation profile (the weakest video
device and the only one measured)."""

_MODEL_PROFILE_IDS: Mapping[str, str] = MappingProxyType(
    {
        # "Chromecast" is reported by Gen1, Gen2 and Gen3 (and maybe the 4K Google TV model); the
        # conservative profile is used until the user overrides it.
        "chromecast": "gen1_2",
        "chromecast ultra": "ultra",
        "chromecast hd": "google_tv_hd",
        "chromecast with google tv": "google_tv_4k",
        "google tv streamer": "google_tv_streamer",
        "chromecast audio": "audio_only",
        "google home": "audio_only",
        "google home mini": "audio_only",
        "google home max": "audio_only",
        "google nest mini": "audio_only",
        "nest mini": "audio_only",
        "google nest audio": "audio_only",
        "nest audio": "audio_only",
    }
)


class SelectionSource(StrEnum):
    """Why a profile was chosen (shown next to the device and logged)."""

    OVERRIDE = "override"
    CAST_TYPE = "cast_type"
    MODEL = "model"
    DEFAULT = "default"


@dataclass(frozen=True, slots=True)
class ProfileSelection:
    profile: CapabilityProfile
    source: SelectionSource


def normalize_model_name(name: str) -> str:
    """Case-folded model name with single spaces, the key of the model table."""
    return " ".join(name.split()).casefold()


# Exported profiles from the user's profiles folder (M9.6.3). Replaced as a whole, once, at
# process start (before the core thread runs), so readers on any thread see a complete mapping.
_user_profiles: Mapping[str, CapabilityProfile] = MappingProxyType({})
_user_models: Mapping[str, str] = MappingProxyType({})  # normalised model -> user profile id


def set_user_profiles(entries: Iterable[tuple[CapabilityProfile, str]]) -> None:
    """Install exported profiles as ``(profile, model name)`` pairs, replacing earlier ones.

    Their ids can be pinned like built-in ids. A model that exactly one of them names picks that
    profile automatically (before the built-in model table); a model named by several picks none
    of them. ``ProfileError`` (nothing changes) for an id that is built-in or repeated.
    """
    global _user_profiles, _user_models
    by_id: dict[str, CapabilityProfile] = {}
    models: dict[str, list[str]] = {}
    for profile, model in entries:
        if profile.id in PROFILES or profile.id in by_id:
            raise ProfileError("an exported profile id is built-in or used twice")
        by_id[profile.id] = profile
        models.setdefault(normalize_model_name(model), []).append(profile.id)
    _user_profiles = MappingProxyType(by_id)
    _user_models = MappingProxyType({m: ids[0] for m, ids in models.items() if len(ids) == 1})


def user_profiles() -> tuple[CapabilityProfile, ...]:
    """The installed exported profiles (:func:`set_user_profiles`), in load order."""
    return tuple(_user_profiles.values())


def profile_by_id(profile_id: str) -> CapabilityProfile:
    """The built-in or exported profile with this id (case-insensitive); ``UnknownProfileError``
    if none."""
    key = profile_id.strip().lower()
    profile = PROFILES.get(key) or _user_profiles.get(key)
    if profile is None:
        raise UnknownProfileError("no capability profile has that id")
    return profile


def select_profile(
    model_name: str | None,
    cast_type: str | None = None,
    *,
    override: str | None = None,
    exported: bool = True,
) -> ProfileSelection:
    """Pick the capability profile for a device.

    Order: the user override (an empty string counts as none; an unknown id raises
    :class:`UnknownProfileError`), then ``cast_type`` (``audio`` -> audio-only, ``group`` -> group),
    then an exported profile for the model (unless ``exported`` is False), then the model name,
    then the conservative default (``gen1_2``) for anything unknown.
    """
    if override is not None and override.strip():
        return ProfileSelection(profile_by_id(override), SelectionSource.OVERRIDE)
    kind = (cast_type or "").strip().lower()
    if kind == "group":
        return ProfileSelection(GROUP, SelectionSource.CAST_TYPE)
    if kind == "audio":
        return ProfileSelection(AUDIO_ONLY, SelectionSource.CAST_TYPE)
    if exported and model_name:
        user_id = _user_models.get(normalize_model_name(model_name))
        if user_id is not None:
            return ProfileSelection(_user_profiles[user_id], SelectionSource.MODEL)
    if model_name:
        profile_id = _MODEL_PROFILE_IDS.get(normalize_model_name(model_name))
        if profile_id is not None:
            return ProfileSelection(PROFILES[profile_id], SelectionSource.MODEL)
    return ProfileSelection(DEFAULT_PROFILE, SelectionSource.DEFAULT)
