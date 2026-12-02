"""Transcode test helpers (``core/transcode.py``): ffmpeg on PATH, video transcode plans."""

import shutil
from pathlib import Path

from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.transcode import build_video_transcode_command

# --- ffmpeg on PATH ---


HAVE_FFMPEG = shutil.which("ffmpeg") is not None


# --- Video transcode plans and commands ---


def vplan(**kw: object) -> PlayPlan:
    base: dict[str, object] = {
        "mode": PlayMode.VIDEO_TRANSCODE,
        "container": "mp4",
        "video_index": 0,
        "audio_index": 1,
        "video_codec": "h264",
    }
    base.update(kw)
    return PlayPlan(**base)  # type: ignore[arg-type]


def build(p: PlayPlan, **kw: object) -> list[str]:
    kw.setdefault("audio_source_codec", "aac")
    return build_video_transcode_command(
        "ffmpeg",
        Path("/m/in.mkv"),
        Path("/t/out.mp4"),
        p,
        **kw,  # type: ignore[arg-type]
    )
