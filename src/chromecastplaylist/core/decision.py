"""The playback decision engine: ``plan(media, profile, choices) -> PlayPlan``.

A pure function: no I/O, no clock, no globals, no logging (the caller logs the returned plan). The
same inputs always give the same plan.

Order, cheapest first:

1. ``DIRECT``: the device accepts the video, the audio and the container, the file has exactly the
   streams that are played, and an MP4 has its index first. The file is served as it is.
2. ``REMUX``: video and audio are fine but the container is not (or the file has extra streams, or
   an MP4 has its ``moov`` at the end): copy the selected streams into a container the device takes.
3. ``AUDIO_TRANSCODE``: the video is fine, the audio is not (DTS, multichannel AAC, ...): copy the
   video, re-encode the audio to stereo AAC (or AC-3 5.1 when asked and the device allows it).
4. ``VIDEO_TRANSCODE``: anything wrong with the video, a burned-in subtitle, or no container that
   can carry the streams: re-encode to H.264 8-bit SDR inside the device's limits (MP4).

Trust rule (project rule: unverified means "do not direct-play"). A stream is copied only through
limits whose evidence is not ``ASSUMED`` (``VideoLimit.fits_trusted``, ``ContainerLimit.evidence``,
``AudioLimit.evidence``). A file that fits only through an assumed entry is re-encoded.

Decisions (M1.3): ``.mov`` is never sent as it is (remux to MP4);
the video stream played is the largest one; the audio stream is the chosen one, else the default,
else the first; a file with more than one video or audio stream is rewritten with an explicit
selection; embedded subtitle streams do not block direct play (subtitles reach the device as
WebVTT, never as embedded tracks); invalid choices fall back with a reason instead of failing.
"""

from dataclasses import dataclass, replace
from enum import StrEnum

from chromecastplaylist.core.devices import (
    FPS_TOLERANCE,
    CapabilityProfile,
    Evidence,
    ResolutionLimit,
)
from chromecastplaylist.core.errors import AudioTrackError, PlanError, SubtitleTrackError
from chromecastplaylist.core.models import (
    COPY,
    AudioStream,
    HdrFormat,
    MediaInfo,
    PlayMode,
    PlayPlan,
    VideoStream,
)
from chromecastplaylist.core.reasons import make_reason

TARGET_VIDEO_CODEC = "h264"
"""What the video transcode produces: H.264 High, 8-bit, 4:2:0, SDR."""
TARGET_CONTAINER = "mp4"
"""The container of every re-encoded output, and the last resort for a copy."""
AAC = "aac"
AC3 = "ac3"
AC3_CHANNELS = 6
SURROUND_MIN_CHANNELS = 5
"""AC-3 5.1 is offered for sources with at least this many channels (5.0, 5.1, 6.1, 7.1)."""

FALLBACK_TARGET = ResolutionLimit(1920, 1080, 30.0, Evidence.DOCS)
"""Target box when a (hand-built) profile lists no trusted H.264 tier."""

_LEVEL_DIVISOR = {"h264": 10.0, "hevc": 30.0}
"""Codecs whose ffprobe ``level`` is meaningful, and the divisor that gives the usual number."""

_AUDIO_IN_CONTAINER: dict[str, frozenset[str]] = {
    "mp4": frozenset({"aac", "mp3", "ac3", "eac3"}),
    "matroska": frozenset({"aac", "mp3", "ac3"}),
    "mpegts": frozenset({"aac", "mp3", "ac3", "eac3"}),
    "webm": frozenset({"opus", "vorbis"}),
    "mp3": frozenset({"mp3"}),
    "ogg": frozenset({"opus", "vorbis"}),
}
"""Audio codecs that may be copied into a container. Only pairings that are documented or were seen
to play are listed: Matroska takes AAC, AC-3 and MP3 (the Gen1 hardware runs), not E-AC-3, Opus,
Vorbis or FLAC; Opus and FLAC in MP4 are left out (muxable, never seen to play on a Cast device);
WAV carries PCM, which no profile lists; FLAC has no entry (a native .flac container is in no
profile). Anything else is re-encoded to AAC."""

_VIDEO_CONTAINER_ORDER: dict[str, tuple[str, ...]] = {
    "vp8": ("webm",),
    "vp9": ("webm", "mp4"),
    "av1": ("webm", "mp4"),
}
_DEFAULT_VIDEO_CONTAINER_ORDER = ("mp4",)
_LAST_RESORT_CONTAINER = "matroska"
_AUDIO_CONTAINER_ORDER = ("mp4", "mp3", "webm", "ogg", "matroska")


class SurroundMode(StrEnum):
    """What to do with multichannel audio that has to be re-encoded."""

    STEREO = "stereo"
    AC3 = "ac3"


@dataclass(frozen=True, slots=True)
class PlanChoices:
    """The user's choices for one playback.

    ``audio_index`` and ``burn_subtitle_index`` are ffprobe stream indexes (None = automatic / no
    burn-in). A choice that does not exist in the file is ignored with a reason, so a remembered
    choice for a replaced file never stops playback. ``surround`` applies only when the audio has to
    be re-encoded: an AC-3 or E-AC-3 stream the device passes through is copied as it is.
    """

    audio_index: int | None = None
    surround: SurroundMode = SurroundMode.STEREO
    burn_subtitle_index: int | None = None
    allow_direct: bool = True


# ---------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------


def _level_text(codec: str, level: int | None) -> str:
    divisor = _LEVEL_DIVISOR.get(codec)
    if divisor is None or level is None or level <= 0:
        return "unknown"
    return f"{level / divisor:.1f}"


def _fps_text(fps: float) -> str:
    return f"{fps:.2f}".rstrip("0").rstrip(".")


def _is_420(pix_fmt: str) -> bool:
    name = pix_fmt.lower()
    return "420" in name or name.startswith(("nv12", "nv21", "p010", "p016"))


def _audio_fits_container(codec: str, container: str) -> bool:
    return codec.lower() in _AUDIO_IN_CONTAINER.get(container.lower(), frozenset())


# Codecs of cover art that some muxers store as an ordinary video stream (no attached_pic flag).
STILL_IMAGE_CODECS = frozenset(
    {"png", "apng", "mjpeg", "bmp", "gif", "webp", "tiff", "jpeg2000", "jpegls"}
)


def _select_video(media: MediaInfo) -> VideoStream | None:
    """The largest video stream, not counting still images when a real video exists.

    Ties: the default stream, then the lowest index. A file whose only video stream is an image
    keeps it (an MJPEG-only file is a real, if rare, video).
    """
    if not media.video:
        return None
    real = [v for v in media.video if v.codec.lower() not in STILL_IMAGE_CODECS]
    return max(real or media.video, key=lambda v: (v.width * v.height, v.default, -v.index))


def _select_audio(media: MediaInfo, choices: PlanChoices, notes: list[str]) -> AudioStream | None:
    """The chosen audio stream, else the default one, else the first."""
    if not media.audio:
        return None
    if choices.audio_index is not None:
        for stream in media.audio:
            if stream.index == choices.audio_index:
                return stream
        notes.append(make_reason("audio_choice_invalid"))
    return min(media.audio, key=lambda a: (not a.default, a.index))


def _burn_choice(
    media: MediaInfo, choices: PlanChoices, video: VideoStream | None, notes: list[str]
) -> int | None:
    index = choices.burn_subtitle_index
    if index is None:
        return None
    if video is not None and any(s.index == index for s in media.subtitles):
        return index
    notes.append(make_reason("subtitle_choice_invalid"))
    return None


# ---------------------------------------------------------------------------------------------
# What is wrong with a stream or container (each returns reasons; empty means "fine as it is")
# ---------------------------------------------------------------------------------------------


def _video_issues(video: VideoStream, profile: CapabilityProfile) -> list[str]:
    limit = profile.video_limit(video.codec)
    if limit is None:
        return [make_reason("video_codec_unsupported", video.codec)]
    issues: list[str] = []
    if not limit.evidence.direct_ok:
        issues.append(make_reason("video_codec_unverified", video.codec))
    if not limit.profile_ok(video.profile):
        issues.append(make_reason("video_profile_unsupported", video.profile or "unknown"))
    if video.codec in _LEVEL_DIVISOR and not limit.level_ok(video.level, video.height):
        issues.append(make_reason("video_level_too_high", _level_text(video.codec, video.level)))
    if not limit.bit_depth_ok(video.bit_depth):
        issues.append(make_reason("video_bit_depth", video.bit_depth))
    if video.pix_fmt is not None and not _is_420(video.pix_fmt):
        issues.append(make_reason("video_pixel_format", video.pix_fmt))
    if video.interlaced and not limit.allow_interlaced:
        issues.append(make_reason("video_interlaced"))
    if not limit.fits(video.width, video.height, video.fps):
        if limit.fits(video.width, video.height, None):
            issues.append(make_reason("video_fps_too_high", _fps_text(video.fps or 0.0)))
        else:
            issues.append(
                make_reason("video_resolution_too_large", f"{video.width}x{video.height}")
            )
    elif limit.evidence.direct_ok and not limit.fits_trusted(video.width, video.height, video.fps):
        size = f"{video.width}x{video.height}"
        if video.fps is not None:
            size += f"@{_fps_text(video.fps)}"
        issues.append(make_reason("video_unverified_tier", size))
    if video.hdr is not HdrFormat.NONE and not profile.supports_hdr(video.hdr):
        issues.append(make_reason("video_hdr_unsupported", video.hdr.value))
    return issues


def _audio_issues(audio: AudioStream, profile: CapabilityProfile) -> list[str]:
    limit = profile.audio_limit(audio.codec)
    if limit is None:
        return [make_reason("audio_codec_unsupported", audio.codec)]
    if not limit.evidence.direct_ok:
        return [make_reason("audio_unverified", audio.codec)]
    if audio.channels <= 0:
        return [make_reason("audio_channels_unknown")]
    if audio.channels > limit.max_channels:
        return [make_reason("audio_channels", audio.channels)]
    return []


def _container_issues(
    media: MediaInfo,
    profile: CapabilityProfile,
    video: VideoStream | None,
    audio_codec: str | None,
) -> list[str]:
    """Why the file's own container cannot be sent as it is (``audio_codec`` None: do not judge)."""
    name = media.container
    limit = profile.container_limit(name)
    if limit is None:
        return [make_reason("container_not_supported", name)]
    if not limit.evidence.direct_ok:
        return [make_reason("container_unverified", name)]
    issues: list[str] = []
    if video is not None and not profile.video_in_container(video.codec, name):
        issues.append(make_reason("video_codec_not_in_container", video.codec))
    if audio_codec is not None and not _audio_fits_container(audio_codec, name):
        issues.append(make_reason("audio_not_in_container", audio_codec))
    if name == "mp4" and media.faststart is False:
        issues.append(make_reason("mp4_moov_at_end"))
    return issues


# ---------------------------------------------------------------------------------------------
# Choosing outputs
# ---------------------------------------------------------------------------------------------


def _pick_container(
    profile: CapabilityProfile, video: VideoStream | None, audio_codec: str | None
) -> str | None:
    """A container the device takes (non-assumed) that can carry the copied streams, or None."""
    if video is None:
        order: tuple[str, ...] = _AUDIO_CONTAINER_ORDER
    else:
        order = (
            *_VIDEO_CONTAINER_ORDER.get(video.codec.lower(), _DEFAULT_VIDEO_CONTAINER_ORDER),
            _LAST_RESORT_CONTAINER,
        )
    for name in order:
        limit = profile.container_limit(name)
        if limit is None or not limit.evidence.direct_ok:
            continue
        if video is not None and not profile.video_in_container(video.codec, name):
            continue
        if audio_codec is not None and not _audio_fits_container(audio_codec, name):
            continue
        if video is None and audio_codec is None:
            continue
        return name
    return None


def _audio_target(
    audio: AudioStream, profile: CapabilityProfile, choices: PlanChoices
) -> tuple[str, int, list[str]]:
    """``(codec, channels, notes)`` for audio that has to be re-encoded."""
    if choices.surround is SurroundMode.AC3 and audio.channels >= SURROUND_MIN_CHANNELS:
        ac3 = profile.audio_limit(AC3)
        if ac3 is not None and ac3.evidence.direct_ok and ac3.max_channels >= AC3_CHANNELS:
            return AC3, AC3_CHANNELS, [make_reason("audio_ac3_surround")]
    channels = 2 if audio.channels <= 0 else min(audio.channels, 2)
    notes = [make_reason("audio_downmix_stereo")] if audio.channels > 2 else []
    return AAC, channels, notes


def _video_target(video: VideoStream, profile: CapabilityProfile) -> ResolutionLimit | None:
    """The tier to cap a re-encode to, or None when the video already fits one (no cap needed).

    Fitting a tier needs no scaling and no frame-rate cut. Otherwise the tier with the most pixels
    (then the highest rate) is used: 1080p30 rather than 720p60 on a Gen1.
    """
    limit = profile.video_limit(TARGET_VIDEO_CODEC)
    tiers = (
        [t for t in limit.tiers if t.evidence.direct_ok]
        if limit is not None and limit.evidence.direct_ok
        else []
    )
    if not tiers:
        tiers = [FALLBACK_TARGET]
    if any(t.fits(video.width, video.height, video.fps) for t in tiers):
        return None
    return max(tiers, key=lambda t: (t.width * t.height, t.fps))


# ---------------------------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------------------------


def plan(
    media: MediaInfo, profile: CapabilityProfile, choices: PlanChoices | None = None
) -> PlayPlan:
    """Decide how ``media`` reaches a device with ``profile``. See the module docstring.

    Raises :class:`~chromecastplaylist.core.errors.PlanError` only when no stream of the file can be
    played on the device at all (for example a video-only file for an audio-only speaker).
    """
    choices = choices or PlanChoices()
    notes: list[str] = []
    video = _select_video(media)
    audio = _select_audio(media, choices, notes)
    video_dropped = False
    if video is not None and not profile.supports_video:
        notes.append(make_reason("device_audio_only"))
        video = None
        video_dropped = True
    if video is None and audio is None:
        raise PlanError("this device cannot play any stream of the file")
    burn = _burn_choice(media, choices, video, notes)

    video_issues = _video_issues(video, profile) if video is not None else []
    if video is not None and (video_issues or burn is not None):
        if burn is not None:
            video_issues.append(make_reason("burn_subtitle"))
        return _video_transcode(profile, video, audio, choices, burn, [*notes, *video_issues])

    audio_issues = _audio_issues(audio, profile) if audio is not None else []
    audio_copy_ok = not audio_issues
    container_issues = _container_issues(
        media, profile, video, audio.codec if audio is not None and audio_copy_ok else None
    )
    extra = (not video_dropped and len(media.video) > 1) or len(media.audio) > 1
    video_index = video.index if video is not None else None
    audio_index = audio.index if audio is not None else None

    if (
        audio_copy_ok
        and not container_issues
        and not extra
        and not video_dropped
        and choices.allow_direct
    ):
        return PlayPlan(
            mode=PlayMode.DIRECT,
            container=media.container,
            video_index=video_index,
            audio_index=audio_index,
            reasons=(*notes, make_reason("direct_play")),
        )

    if audio_copy_ok:
        container = _pick_container(profile, video, audio.codec if audio is not None else None)
        if container is not None:
            reasons = [*notes, *container_issues]
            if extra:
                reasons.append(make_reason("extra_streams"))
            if not choices.allow_direct and not container_issues and not extra:
                reasons.append(make_reason("web_stream_relay"))
            return PlayPlan(
                mode=PlayMode.REMUX,
                container=container,
                video_index=video_index,
                audio_index=audio_index,
                reasons=tuple(reasons),
            )

    if audio is not None:
        codec, channels, target_notes = _audio_target(audio, profile, choices)
        container = _pick_container(profile, video, codec)
        if container is not None:
            cause = audio_issues or [make_reason("audio_not_in_container", audio.codec)]
            return PlayPlan(
                mode=PlayMode.AUDIO_TRANSCODE,
                container=container,
                video_index=video_index,
                audio_index=audio_index,
                audio_codec=codec,
                audio_channels=channels,
                reasons=(*notes, *cause, *target_notes),
            )

    last_resort = [make_reason("no_container_fits")]
    if video is None:
        return _audio_last_resort(profile, audio, choices, [*notes, *last_resort])
    return _video_transcode(profile, video, audio, choices, None, [*notes, *last_resort])


def plan_for_audio(
    media: MediaInfo, profile: CapabilityProfile, choices: PlanChoices | None, audio_index: int
) -> PlayPlan:
    """The plan after the user picks audio stream ``audio_index`` (M2.7), from :func:`plan`.

    Unlike a remembered choice, an explicit switch to a stream that is not an audio stream of the
    file raises :class:`~chromecastplaylist.core.errors.AudioTrackError` (``audio_track_invalid``)
    instead of falling back. Copy or re-encode is decided for the chosen stream, as for any plan.
    """
    if isinstance(audio_index, bool) or not any(a.index == audio_index for a in media.audio):
        raise AudioTrackError("the requested audio stream is not in the file")
    return plan(media, profile, replace(choices or PlanChoices(), audio_index=audio_index))


def plan_for_burn_in(
    media: MediaInfo,
    profile: CapabilityProfile,
    choices: PlanChoices | None,
    subtitle_index: int | None,
) -> PlayPlan:
    """The plan after the user turns burn-in on for ``subtitle_index`` or off (None) (M3.5).

    Like :func:`plan_for_audio`: an explicit burn-in of a stream that is not a subtitle stream of
    the file, or of a file without video, raises
    :class:`~chromecastplaylist.core.errors.SubtitleTrackError` (``subtitle_track_invalid``)
    instead of falling back. Turning it off gives the plan without burn-in (maybe no transcode).
    """
    if subtitle_index is not None and (
        isinstance(subtitle_index, bool)
        or not media.video
        or not any(s.index == subtitle_index for s in media.subtitles)
    ):
        raise SubtitleTrackError("the requested subtitle stream cannot be burned in")
    return plan(
        media, profile, replace(choices or PlanChoices(), burn_subtitle_index=subtitle_index)
    )


def _audio_last_resort(
    profile: CapabilityProfile,
    audio: AudioStream | None,
    choices: PlanChoices,
    reasons: list[str],
) -> PlayPlan:
    """Audio only and no container the profile trusts: re-encode into MP4 anyway."""
    if audio is None:  # unreachable: plan() has raised already; keeps the types honest
        raise PlanError("this device cannot play any stream of the file")
    codec, channels, target_notes = _audio_target(audio, profile, choices)
    return PlayPlan(
        mode=PlayMode.AUDIO_TRANSCODE,
        container=TARGET_CONTAINER,
        video_index=None,
        audio_index=audio.index,
        audio_codec=codec,
        audio_channels=channels,
        reasons=(*reasons, *target_notes),
    )


def _video_transcode(
    profile: CapabilityProfile,
    video: VideoStream,
    audio: AudioStream | None,
    choices: PlanChoices,
    burn: int | None,
    reasons: list[str],
) -> PlayPlan:
    """Re-encode the video to H.264 8-bit SDR in MP4; the audio is copied if MP4 can carry it."""
    audio_codec = COPY
    audio_channels: int | None = None
    if audio is not None:
        issues = _audio_issues(audio, profile)
        if issues or not _audio_fits_container(audio.codec, TARGET_CONTAINER):
            codec, channels, target_notes = _audio_target(audio, profile, choices)
            reasons = [
                *reasons,
                *(issues or [make_reason("audio_not_in_container", audio.codec)]),
                *target_notes,
            ]
            audio_codec, audio_channels = codec, channels
    tier = _video_target(video, profile)
    max_width: int | None = None
    max_height: int | None = None
    max_fps: float | None = None
    if tier is not None:
        if video.width > tier.width or video.height > tier.height:
            max_width, max_height = tier.width, tier.height
        if video.fps is not None and video.fps > tier.fps + FPS_TOLERANCE:
            max_fps = tier.fps
    return PlayPlan(
        mode=PlayMode.VIDEO_TRANSCODE,
        container=TARGET_CONTAINER,
        video_index=video.index,
        audio_index=audio.index if audio is not None else None,
        video_codec=TARGET_VIDEO_CODEC,
        audio_codec=audio_codec,
        audio_channels=audio_channels,
        max_width=max_width,
        max_height=max_height,
        max_fps=max_fps,
        deinterlace=video.interlaced,
        tone_map=video.hdr is not HdrFormat.NONE,
        burn_subtitle_index=burn,
        reasons=tuple(reasons),
    )
