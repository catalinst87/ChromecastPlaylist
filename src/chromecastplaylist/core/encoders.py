"""Video encoders and the filter chain of a ``VIDEO_TRANSCODE`` plan (M2.4).

The output is always H.264 8-bit 4:2:0 SDR. :func:`video_filters` turns the plan's video work
into one ``-vf`` chain, in this order (cheap steps first, so the costly ones see fewer pixels):

1. ``deinterlace``: ``bwdif`` one frame per frame (25i stays 25p; Gen1 shows combing otherwise).
2. ``max_fps``: ``fps=`` drops frames down to the cap (Gen1 stutters at 1080p60).
3. ``max_width``/``max_height``: ``scale`` fits the picture inside the box, keeps the aspect ratio
   and makes both sides even. Without a box, ``crop`` trims an odd last row/column (4:2:0 needs
   even sides). The engine sets a box only when the source exceeds it, so this never upscales.
4. ``tone_map``: HDR10/HLG to BT.709 SDR through ``zscale`` (linear light, Hable curve). Needs an
   ffmpeg built with libzimg; without it the job fails (``transcode_failed``). Dolby Vision
   profile 5 has no HDR10 base layer and comes out with wrong colours (known gap; libplacebo
   would be needed).
5. Burn-in (M3.5), when the plan has one: a text track through ``subtitles`` (libass, reads the
   track from the source file; styles of ASS tracks are kept), a bitmap track (PGS, VobSub, DVB)
   through ``overlay`` of the subtitle stream scaled to the picture (:func:`overlay_graph`).
6. The encoder's pixel filters (``format=yuv420p`` for libx264: 10-bit becomes 8-bit here).

A text burn-in chain is wrapped in :data:`TEXT_BURN_SHIFT`: libass times its cues by the frame
timestamps, and an input ``-ss`` restarts those at 0, so
:func:`~chromecastplaylist.core.transcode.with_start` puts the start offset into the two ``setpts``.

A path inside a filter argument goes through :func:`filter_value`, which escapes it for both levels
of ffmpeg's filter syntax, so no file name can end the option or the filter (M3.5.3).

:class:`VideoEncoder` is the plug-in point for hardware encoders: :class:`Nvenc`, :class:`Vaapi`
and :class:`Qsv` (M8.5) supply their own pixel filters (for example ``format=nv12,hwupload``) and
arguments; ``core/hwaccel.py`` picks one that works, else libx264.
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from chromecastplaylist.core.devices import H264_L4_1, CapabilityProfile
from chromecastplaylist.core.errors import UnsupportedPlanError
from chromecastplaylist.core.models import PlayPlan

DEINTERLACE = "bwdif=mode=send_frame:parity=auto:deint=all"
EVEN_CROP = "crop=trunc(iw/2)*2:trunc(ih/2)*2"
TONE_MAP = (
    "zscale=t=linear:npl=100",
    "format=gbrpf32le",
    "zscale=p=bt709",
    "tonemap=tonemap=hable:desat=0",
    "zscale=t=bt709:m=bt709:r=tv",
)
SDR_TAGS = ("-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709")
"""Output colour tags after a tone-map, so the receiver does not guess BT.2020."""
TEXT_BURN_SHIFT = ("setpts=PTS+0/TB", "setpts=PTS-0/TB")
"""First and last filter of a text burn-in chain; ``with_start`` replaces the 0 with the start."""
BURN_OUTPUT = "[vburn]"
"""Output label of :func:`overlay_graph` (the stream to ``-map``)."""
_OPTION_SPECIAL = re.compile(r"[\\':]")
_GRAPH_SPECIAL = re.compile(r"[\\'\[\],;]")
_FILTER_WHITESPACE = " \n\t\r"  # what ffmpeg's av_get_token strips around a value


class VideoQuality(StrEnum):
    """Quality presets; each encoder maps them to its own settings."""

    FAST = "fast"
    BALANCED = "balanced"
    QUALITY = "quality"


class VideoEncoder(Protocol):
    """An H.264 encoder: its pixel filters (end of the ``-vf`` chain) and its arguments."""

    @property
    def name(self) -> str: ...

    @property
    def pixel_filters(self) -> tuple[str, ...]: ...

    def args(self, quality: VideoQuality, level: int) -> list[str]:
        """Encoder arguments (``-c:v`` and its options, after any global hardware-device
        options); ``level`` is ffprobe units (41 = 4.1)."""
        ...


@dataclass(frozen=True, slots=True)
class _X264Setting:
    preset: str
    crf: int
    maxrate_mbit: int


# Never "ultrafast": it drops CABAC and 8x8 transforms (Constrained Baseline, decisions M0.2).
# maxrate stays far below the level 4.0 High limit (25 Mbit/s) and suits Wi-Fi.
_X264: dict[VideoQuality, _X264Setting] = {
    VideoQuality.FAST: _X264Setting("superfast", 23, 6),
    VideoQuality.BALANCED: _X264Setting("veryfast", 21, 10),
    VideoQuality.QUALITY: _X264Setting("fast", 19, 15),
}


@dataclass(frozen=True, slots=True)
class Libx264:
    """Software H.264 (libx264), High profile capped at the device level, CRF with a VBV cap."""

    name: str = "libx264"
    pixel_filters: tuple[str, ...] = ("format=yuv420p",)

    def args(self, quality: VideoQuality, level: int) -> list[str]:
        setting = _X264[quality]
        return [
            "-c:v",
            self.name,
            "-preset",
            setting.preset,
            "-crf",
            str(setting.crf),
            "-maxrate",
            f"{setting.maxrate_mbit}M",
            "-bufsize",
            f"{2 * setting.maxrate_mbit}M",
            "-profile:v",
            "high",
            "-level:v",
            level_text(level),
        ]


LIBX264 = Libx264()

# Hardware encoders (M8.5). Same VBV caps as libx264; quality targets are not checked by eye on a
# device (verify). Each names its own hardware device with global options (``-init_hw_device``),
# which ffmpeg reads wherever they stand, so ``args`` may put them before ``-c:v``.
_NVENC_PRESET = {VideoQuality.FAST: "p2", VideoQuality.BALANCED: "p4", VideoQuality.QUALITY: "p6"}
_QSV_PRESET = {
    VideoQuality.FAST: "veryfast",
    VideoQuality.BALANCED: "medium",
    VideoQuality.QUALITY: "slow",
}
HW_DEVICE = "ccdev"
"""Name of the hardware device in ``-init_hw_device``/``-filter_hw_device``."""


def _vbv(quality: VideoQuality, average: bool) -> list[str]:
    """``-maxrate``/``-bufsize`` of the libx264 preset; ``average`` adds ``-b:v`` at half."""
    rate = _X264[quality].maxrate_mbit
    head = ["-b:v", f"{rate * 500}k"] if average else []
    return [*head, "-maxrate", f"{rate}M", "-bufsize", f"{2 * rate}M"]


@dataclass(frozen=True, slots=True)
class Nvenc:
    """NVIDIA NVENC: takes system-memory frames, constant-quality VBR under the VBV cap."""

    name: str = "h264_nvenc"
    pixel_filters: tuple[str, ...] = ("format=yuv420p",)

    def args(self, quality: VideoQuality, level: int) -> list[str]:
        cq = _X264[quality].crf + 2  # NVENC's cq looks softer than x264's crf at the same number
        return [
            "-c:v",
            self.name,
            "-preset",
            _NVENC_PRESET[quality],
            "-rc",
            "vbr",
            "-cq",
            str(cq),
            *_vbv(quality, average=False),
            "-profile:v",
            "high",
            "-level:v",
            level_text(level),
        ]


@dataclass(frozen=True, slots=True)
class Vaapi:
    """VAAPI (Intel/AMD on Linux) on the render node ``device``: frames uploaded as NV12, VBR."""

    device: str = "/dev/dri/renderD128"
    name: str = "h264_vaapi"
    pixel_filters: tuple[str, ...] = ("format=nv12", "hwupload")

    def args(self, quality: VideoQuality, level: int) -> list[str]:
        return [
            "-init_hw_device",
            f"vaapi={HW_DEVICE}:{self.device}",
            "-filter_hw_device",
            HW_DEVICE,
            "-c:v",
            self.name,
            "-rc_mode",
            "VBR",
            *_vbv(quality, average=True),
            "-profile:v",
            "high",
            "-level:v",
            level_text(level),
        ]


@dataclass(frozen=True, slots=True)
class Qsv:
    """Intel Quick Sync: frames uploaded as NV12, VBR."""

    name: str = "h264_qsv"
    pixel_filters: tuple[str, ...] = ("format=nv12", "hwupload=extra_hw_frames=64")

    def args(self, quality: VideoQuality, level: int) -> list[str]:
        level_text(level)  # same check as the others; h264_qsv takes the level as a plain number
        return [
            "-init_hw_device",
            f"qsv={HW_DEVICE}",
            "-filter_hw_device",
            HW_DEVICE,
            "-c:v",
            self.name,
            "-preset",
            _QSV_PRESET[quality],
            *_vbv(quality, average=True),
            "-profile:v",
            "high",
            "-level:v",
            str(level),
        ]


def level_text(level: int) -> str:
    """ffprobe's H.264 level (41) as the encoder option (``4.1``)."""
    if level <= 0:
        raise UnsupportedPlanError("the H.264 level must be positive")
    return f"{level / 10:.1f}"


def target_level(profile: CapabilityProfile) -> int:
    """The H.264 level to encode for ``profile``: its H.264 limit's level, else 4.1."""
    limit = profile.video_limit("h264")
    return limit.max_level if limit is not None and limit.max_level else H264_L4_1


def _fps_text(fps: float) -> str:
    """30.0 -> ``30``, 29.97 -> ``29.97``; ``fps=`` takes a decimal rate."""
    return f"{fps:.3f}".rstrip("0").rstrip(".")


def _base_filters(plan: PlayPlan) -> list[str]:
    """Steps 1 to 4 of the module docstring."""
    chain: list[str] = []
    if plan.deinterlace:
        chain.append(DEINTERLACE)
    if plan.max_fps is not None:
        chain.append(f"fps={_fps_text(plan.max_fps)}")
    if plan.max_width is not None or plan.max_height is not None:
        width = plan.max_width if plan.max_width is not None else "iw"
        height = plan.max_height if plan.max_height is not None else "ih"
        chain.append(
            f"scale=w={width}:h={height}:force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
    else:
        chain.append(EVEN_CROP)
    if plan.tone_map:
        chain += TONE_MAP
    return chain


def video_filters(plan: PlayPlan, encoder: VideoEncoder, text_burn: str | None = None) -> str:
    """The ``-vf`` chain for ``plan`` (see the module docstring). Pure.

    ``text_burn`` is a ``subtitles`` filter (:func:`subtitles_filter`); the chain is then wrapped
    in :data:`TEXT_BURN_SHIFT`.
    """
    chain = _base_filters(plan)
    if text_burn is None:
        return ",".join([*chain, *encoder.pixel_filters])
    return ",".join(
        [TEXT_BURN_SHIFT[0], *chain, text_burn, *encoder.pixel_filters, TEXT_BURN_SHIFT[1]]
    )


def overlay_graph(plan: PlayPlan, encoder: VideoEncoder, subtitle_index: int) -> str:
    """The ``-filter_complex`` that burns in bitmap subtitle stream ``subtitle_index``. Pure.

    The subtitle canvas (1920x1080 for a Blu-ray PGS, 720x576 for a DVD) is scaled to the picture
    after steps 1 to 4, so it lines up with a scaled video. ``eof_action=pass``: the video goes on
    after the last subtitle. The output is :data:`BURN_OUTPUT`; the graph names no file.
    """
    if plan.video_index is None:
        raise UnsupportedPlanError("burn-in needs a video stream")
    base = ",".join(_base_filters(plan))
    tail = ",".join(["overlay=eof_action=pass", *encoder.pixel_filters])
    return (
        f"[0:{plan.video_index}]{base}[base];"
        f"[0:{subtitle_index}][base]scale2ref=w=iw:h=ih[sub][ref];"
        f"[ref][sub]{tail}{BURN_OUTPUT}"
    )


def filter_value(value: str) -> str:
    """``value`` as one option value inside a filtergraph string (ffmpeg's two escaping levels).

    Level 1 (the filter's options): ``\\``, ``'`` and ``:`` get a backslash, and so does a
    trailing run of spaces, tabs or newlines (ffmpeg would strip it). Level 2 (the graph): every
    ``\\``, ``'``, ``[``, ``]``, ``,`` and ``;`` gets a backslash, so the value cannot end the
    option or the filter, start a label or a new chain. The backslash form (not quotes) is what
    the log's path reducer reads (``core/logging.py``). Checked with real ffmpeg on hostile names.
    """
    body = value.rstrip(_FILTER_WHITESPACE)
    trailing = "".join("\\" + c for c in value[len(body) :])
    level1 = _OPTION_SPECIAL.sub(r"\\\g<0>", body) + trailing
    return _GRAPH_SPECIAL.sub(r"\\\g<0>", level1)


def subtitles_filter(source: str, position: int) -> str:
    """The libass ``subtitles`` filter for the ``position``-th subtitle stream of ``source``.

    ``source`` must be an absolute path (a relative one could read as a protocol); ``si`` counts
    subtitle streams only, not ffprobe indexes.
    """
    return f"subtitles=filename={filter_value(source)}:si={position}"
