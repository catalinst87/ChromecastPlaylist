"""Reason codes of the decision engine and their plain-language text.

A reason is a short stable string, ``code`` or ``code:argument`` (for example
``video_codec_unsupported:hevc``). The engine stores the codes in ``PlayPlan.reasons`` (ordered as
it met them); ``PlayPlan.explain()`` turns them into sentences for the "Why transcoding?" panel. The
argument is a short token taken from the file's metadata (a codec name, a size, a rate) and is
cleaned by :func:`make_reason`, so a hostile file cannot put markup, paths or long text into it.

This module has no dependencies, so ``models`` can use it without a cycle.
"""

import re
from collections.abc import Iterable

_UNSAFE = re.compile(r"[^A-Za-z0-9 .@/+_=-]")
MAX_ARGUMENT = 40

# code -> sentence; "{}" is the argument (the sentence is chosen with or without it).
_TEXT: dict[str, str] = {
    # result
    "direct_play": "The device plays this file as it is: video, audio and container are all "
    "accepted.",
    # choices and stream selection
    "audio_choice_invalid": "The chosen audio track is not in this file; the default track is "
    "used.",
    "subtitle_choice_invalid": "The chosen subtitle track cannot be burned in (it is not in this "
    "file, or there is no video); no subtitles are burned in.",
    "device_audio_only": "This device cannot show video; only the audio is sent.",
    "extra_streams": "The file has more than one video or audio stream; only the selected ones "
    "are sent, so the file is rewritten.",
    "burn_subtitle": "Subtitles are burned into the picture, which needs the video to be "
    "re-encoded.",
    # video
    "video_codec_unsupported": "The device cannot decode {} video.",
    "video_codec_unverified": "Support for {} video on this device is assumed, not confirmed.",
    "video_profile_unsupported": "The device does not accept the video profile {}.",
    "video_level_too_high": "The video level {} is higher than the device accepts.",
    "video_bit_depth": "The device cannot decode {}-bit video.",
    "video_pixel_format": "The device cannot decode the pixel format {} (it needs 4:2:0).",
    "video_interlaced": "The video is interlaced and shows combing on the device; it is "
    "deinterlaced.",
    "video_resolution_too_large": "The video size {} is larger than the device accepts.",
    "video_fps_too_high": "The frame rate of {} fps is higher than the device plays smoothly.",
    "video_unverified_tier": "Playing {} on this device is assumed, not confirmed, so it is "
    "converted to a size and rate that are known to work.",
    "video_hdr_unsupported": "The device or its profile cannot show {}; the picture is "
    "tone-mapped to standard dynamic range.",
    # container
    "container_not_supported": "The device does not take the {} container; the streams are "
    "copied into MP4.",
    "container_mov": "QuickTime (.mov) files are not sent as they are; the streams are copied "
    "into MP4.",
    "container_unverified": "Playing the {} container directly on this device is not confirmed; "
    "the streams are copied into a container that is.",
    "video_codec_not_in_container": "The device does not take {} video in this container; the "
    "streams are copied into one that works.",
    "mp4_moov_at_end": "The MP4 index is at the end of the file, which makes playback start "
    "slowly; the file is rewritten with the index first.",
    "web_stream_relay": "Web streams are relayed through ffmpeg into a growing stream for the "
    "device.",
    # audio
    "audio_codec_unsupported": "The device cannot decode {} audio.",
    "audio_unverified": "Support for {} audio on this device is assumed, not confirmed.",
    "audio_channels": "The audio has {} channels, more than the device plays as it is.",
    "audio_channels_unknown": "The number of audio channels could not be read, so the audio is "
    "re-encoded to be safe.",
    "audio_not_in_container": "{} audio cannot be copied into the container that is used, so it "
    "is re-encoded.",
    "audio_downmix_stereo": "The audio is converted to stereo AAC.",
    "audio_ac3_surround": "The surround audio is converted to AC-3 5.1 (the TV or receiver "
    "decodes it).",
    # nothing fits
    "no_container_fits": "No container the device accepts can carry these streams as they are; "
    "the video is re-encoded.",
}


_DISPLAY = {
    "h264": "H.264",
    "hevc": "HEVC",
    "vp8": "VP8",
    "vp9": "VP9",
    "av1": "AV1",
    "mpeg2video": "MPEG-2",
    "aac": "AAC",
    "mp3": "MP3",
    "ac3": "AC-3",
    "eac3": "E-AC-3",
    "dts": "DTS",
    "truehd": "TrueHD",
    "flac": "FLAC",
    "opus": "Opus",
    "vorbis": "Vorbis",
    "hdr10": "HDR10",
    "hlg": "HLG",
    "dolby_vision": "Dolby Vision",
    "matroska": "Matroska",
    "mpegts": "MPEG-TS",
    "webm": "WebM",
    "mp4": "MP4",
}


def make_reason(code: str, argument: object = None) -> str:
    """``code`` or ``code:argument`` with the argument reduced to a short, safe token."""
    if argument is None:
        return code
    text = _UNSAFE.sub("", str(argument)).strip()[:MAX_ARGUMENT]
    return f"{code}:{text}" if text else code


def split_reason(reason: str) -> tuple[str, str]:
    """``(code, argument)``; the argument is empty when there is none."""
    code, _, argument = reason.partition(":")
    return code, argument


def reason_text(reason: str) -> str:
    """One sentence for a reason; unknown codes give a generic line that names the code."""
    code, argument = split_reason(reason)
    if code == "container_not_supported" and argument.lower() == "mov":
        code = "container_mov"
    template = _TEXT.get(code)
    if template is None:
        return f"Reason: {reason}" if reason else "Reason not recorded."
    if "{}" in template:
        return template.format(_DISPLAY.get(argument.lower(), argument) or "this")
    return template


def explain_reasons(reasons: Iterable[str]) -> tuple[str, ...]:
    """The sentences for ``reasons``, in the same order."""
    return tuple(reason_text(reason) for reason in reasons)


def known_codes() -> frozenset[str]:
    """Every code with a sentence (tests check that the engine only emits these)."""
    return frozenset(_TEXT)
