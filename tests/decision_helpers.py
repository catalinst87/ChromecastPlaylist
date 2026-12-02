"""Builders for decision-engine tests (synthetic MediaInfo, no ffprobe)."""

from pathlib import Path
from typing import Any

from chromecastplaylist.core.models import (
    AudioStream,
    HdrFormat,
    MediaInfo,
    SubtitleStream,
    VideoStream,
)

CONTAINER_NAMES: dict[str, tuple[str, str]] = {
    # canonical container -> (ffprobe format_name, file suffix)
    "mp4": ("mov,mp4,m4a,3gp,3g2,mj2", ".mp4"),
    "mov": ("mov,mp4,m4a,3gp,3g2,mj2", ".mov"),
    "matroska": ("matroska,webm", ".mkv"),
    "webm": ("matroska,webm", ".webm"),
    "mpegts": ("mpegts", ".ts"),
    "avi": ("avi", ".avi"),
    "mp3": ("mp3", ".mp3"),
    "ogg": ("ogg", ".ogg"),
    "wav": ("wav", ".wav"),
    "flac": ("flac", ".flac"),
}


def video(
    codec: str = "h264",
    width: int = 1920,
    height: int = 1080,
    fps: float | None = 24.0,
    *,
    profile: str | None = "High",
    level: int | None = 41,
    pix_fmt: str | None = "yuv420p",
    bit_depth: int = 8,
    interlaced: bool = False,
    hdr: HdrFormat = HdrFormat.NONE,
    index: int = 0,
    default: bool = True,
) -> VideoStream:
    return VideoStream(
        index=index,
        codec=codec,
        width=width,
        height=height,
        profile=profile,
        level=level,
        fps=fps,
        pix_fmt=pix_fmt,
        bit_depth=bit_depth,
        interlaced=interlaced,
        hdr=hdr,
        default=default,
    )


def vid(width: int, height: int, fps: float | None = 24.0, **kwargs: Any) -> VideoStream:
    """An H.264 stream of this size (shorthand for ``video("h264", width, height, fps)``)."""
    return video("h264", width, height, fps, **kwargs)


def audio(
    codec: str = "aac",
    channels: int = 2,
    *,
    index: int = 1,
    default: bool = True,
    language: str | None = None,
) -> AudioStream:
    return AudioStream(
        index=index, codec=codec, channels=channels, default=default, language=language
    )


def subtitle(index: int = 2, codec: str = "subrip", *, is_text: bool = True) -> SubtitleStream:
    return SubtitleStream(index=index, codec=codec, is_text=is_text)


def media(
    container: str = "mp4",
    videos: tuple[VideoStream, ...] | None = None,
    audios: tuple[AudioStream, ...] | None = None,
    subtitles: tuple[SubtitleStream, ...] = (),
    *,
    faststart: bool | None = None,
) -> MediaInfo:
    """A file in ``container`` (default: one 1080p24 H.264 video and one stereo AAC audio)."""
    format_name, suffix = CONTAINER_NAMES[container]
    return MediaInfo(
        path=Path("/library") / f"movie{suffix}",
        format_name=format_name,
        size=1_000_000,
        duration=60.0,
        video=(video(),) if videos is None else videos,
        audio=(audio(),) if audios is None else audios,
        subtitles=subtitles,
        faststart=faststart,
    )
