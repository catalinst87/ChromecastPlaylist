"""An independent check of a ``PlayPlan`` against a profile, for the decision-engine tests.

Written from the profile data only (never from ``core/decision.py``), and deliberately plain: it
answers "would copying these streams as they are break a rule?" and returns the broken rules.
"""

from chromecastplaylist.core.devices import CapabilityProfile
from chromecastplaylist.core.models import HdrFormat, MediaInfo, PlayPlan

_AUDIO_COPY_OK = {
    "mp4": {"aac", "mp3", "ac3", "eac3"},
    "matroska": {"aac", "mp3", "ac3"},
    "webm": {"opus", "vorbis"},
    "mp3": {"mp3"},
    "ogg": {"opus", "vorbis"},
    "mpegts": {"aac", "mp3", "ac3", "eac3"},
}


def video_problems(media: MediaInfo, profile: CapabilityProfile, index: int) -> list[str]:
    stream = next(v for v in media.video if v.index == index)
    problems: list[str] = []
    limit = profile.video_limit(stream.codec)
    if limit is None:
        return ["codec"]
    if not limit.evidence.direct_ok:
        problems.append("codec evidence")
    if limit.profiles and (stream.profile or "").lower() not in limit.profiles:
        problems.append("profile")
    if (
        stream.codec in ("h264", "hevc")
        and stream.height > limit.level_free_height
        and limit.max_level is not None
        and stream.level is not None
        and stream.level > 0
        and stream.level > limit.max_level
    ):
        problems.append("level")
    if stream.bit_depth > limit.max_bit_depth:
        problems.append("bit depth")
    if (
        stream.pix_fmt is not None
        and "420" not in stream.pix_fmt
        and not stream.pix_fmt.startswith(("nv12", "nv21", "p010", "p016"))
    ):
        problems.append("pixel format")
    if stream.interlaced and not limit.allow_interlaced:
        problems.append("interlaced")
    if not any(
        t.evidence.direct_ok
        and stream.width <= t.width
        and stream.height <= t.height
        and (stream.fps is None or stream.fps <= t.fps + 0.1)
        for t in limit.tiers
    ):
        problems.append("size/fps")
    if stream.hdr is not HdrFormat.NONE and stream.hdr not in profile.hdr_formats:
        problems.append("hdr")
    return problems


def audio_problems(media: MediaInfo, profile: CapabilityProfile, index: int) -> list[str]:
    stream = next(a for a in media.audio if a.index == index)
    limit = profile.audio_limit(stream.codec)
    if limit is None:
        return ["audio codec"]
    problems = []
    if not limit.evidence.direct_ok:
        problems.append("audio evidence")
    if not 0 < stream.channels <= limit.max_channels:
        problems.append("channels")
    return problems


def container_problems(
    profile: CapabilityProfile, container: str, plan: PlayPlan, media: MediaInfo
) -> list[str]:
    limit = profile.container_limit(container)
    if limit is None:
        return ["container"]
    problems = []
    if not limit.evidence.direct_ok:
        problems.append("container evidence")
    if plan.video_index is not None:
        codec = next(v.codec for v in media.video if v.index == plan.video_index)
        if not profile.video_in_container(codec, container):
            problems.append("video in container")
        if codec == "hevc" and container == "mpegts":
            problems.append("hevc in ts")
    if plan.audio_index is not None and plan.audio_codec == "copy":
        audio_codec = next(a.codec for a in media.audio if a.index == plan.audio_index)
        if audio_codec not in _AUDIO_COPY_OK.get(container, set()):
            problems.append("audio in container")
    return problems


def copy_problems(media: MediaInfo, profile: CapabilityProfile, plan: PlayPlan) -> list[str]:
    """Problems with the streams the plan copies, as they sit in the output container."""
    problems: list[str] = []
    if plan.video_index is not None and plan.video_codec == "copy":
        problems += video_problems(media, profile, plan.video_index)
    if plan.audio_index is not None and plan.audio_codec == "copy":
        problems += audio_problems(media, profile, plan.audio_index)
    problems += container_problems(profile, plan.container, plan, media)
    return problems


def direct_problems(media: MediaInfo, profile: CapabilityProfile, plan: PlayPlan) -> list[str]:
    """Everything that must hold for a direct play (the file is sent as it is)."""
    problems = copy_problems(media, profile, plan)
    if plan.container != media.container:
        problems.append("container changed")
    if len(media.video) > 1 or len(media.audio) > 1:
        problems.append("extra streams")
    if media.container == "mp4" and media.faststart is False:
        problems.append("moov at end")
    if plan.video_index is None and media.video:
        problems.append("video dropped")
    return problems
