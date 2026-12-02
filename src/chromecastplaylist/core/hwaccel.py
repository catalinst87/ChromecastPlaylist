"""Pick the H.264 encoder for video transcodes: hardware when asked for and working (M8.5).

The ``hardware_accel`` setting is opt-in (default off = libx264). Otherwise
:func:`choose_encoder` asks ffmpeg for its encoder list (``-encoders``), then runs a tiny test
encode (a fraction of a second of a 256x144 black picture into the null muxer) for each listed
candidate in turn and takes the first that exits cleanly. ``auto`` tries NVENC, then VAAPI on
each render node, then QSV. When nothing passes, the choice is libx264 with the reason. The
service caches the choice per ffmpeg and setting and also falls back to libx264 when a hardware
job fails at run time.

Blocking (short subprocess calls in their own process group): use :func:`choose_encoder_async`
from the actor loop. The test commands carry no user paths.
"""

import asyncio
import logging
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from chromecastplaylist.core.encoders import LIBX264, Nvenc, Qsv, Vaapi, VideoEncoder, VideoQuality
from chromecastplaylist.core.ffmpeg import run_check
from chromecastplaylist.core.logging import log_ffmpeg_command
from chromecastplaylist.core.settings import HardwareAccel

log = logging.getLogger(__name__)

LIST_TIMEOUT_S = 10.0
TEST_TIMEOUT_S = 20.0  # a first GPU context can take a few seconds to open
TEST_SOURCE = "color=c=black:s=256x144:r=25:d=0.2"
TEST_FRAMES = 5
TEST_LEVEL = 41
DRI_DIR = Path("/dev/dri")

_ENCODER_LINE = re.compile(r"^\s*V\S{5}\s+(\w\S*)", re.MULTILINE)

Runner = Callable[[list[str], float], tuple[int, str]]
"""``run_check``'s shape: ``(argv, timeout) -> (exit code, stdout)``; tests pass fakes."""


@dataclass(frozen=True, slots=True)
class EncoderChoice:
    """The encoder to use and why (for the log)."""

    encoder: VideoEncoder
    reason: str

    @property
    def hardware(self) -> bool:
        return self.encoder.name != LIBX264.name


def render_nodes(dri: Path = DRI_DIR) -> tuple[str, ...]:
    """The DRM render nodes (``/dev/dri/renderD128``, ...) VAAPI can open; none off Linux."""
    try:
        return tuple(str(p) for p in sorted(dri.glob("renderD*")))
    except OSError:
        return ()


def candidates(accel: HardwareAccel, nodes: Sequence[str]) -> tuple[VideoEncoder, ...]:
    """The hardware encoders to try for ``accel``, in order (none for ``off``)."""
    vaapi: tuple[VideoEncoder, ...] = tuple(Vaapi(node) for node in nodes)
    by_kind: dict[HardwareAccel, tuple[VideoEncoder, ...]] = {
        HardwareAccel.NVENC: (Nvenc(),),
        HardwareAccel.VAAPI: vaapi,
        HardwareAccel.QSV: (Qsv(),),
    }
    if accel is HardwareAccel.AUTO:
        return (*by_kind[HardwareAccel.NVENC], *vaapi, *by_kind[HardwareAccel.QSV])
    return by_kind.get(accel, ())


def parse_encoders(output: str) -> frozenset[str]:
    """Video encoder names from ``ffmpeg -encoders`` output."""
    return frozenset(_ENCODER_LINE.findall(output))


def probe_command(ffmpeg: str, encoder: VideoEncoder) -> list[str]:
    """The test encode for ``encoder``: a few frames of a lavfi picture into the null muxer."""
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        TEST_SOURCE,
        "-vf",
        ",".join(encoder.pixel_filters),
        *encoder.args(VideoQuality.BALANCED, TEST_LEVEL),
        "-frames:v",
        str(TEST_FRAMES),
        "-an",
        "-f",
        "null",
        "-",
    ]


def _passes(argv: list[str], timeout: float, run: Runner) -> int | None:
    """Exit code of ``argv``; None when it could not run or timed out."""
    try:
        return run(argv, timeout)[0]
    except (OSError, subprocess.SubprocessError):
        return None


def choose_encoder(
    ffmpeg: str,
    accel: HardwareAccel,
    *,
    run: Runner = run_check,
    nodes: Sequence[str] | None = None,
) -> EncoderChoice:
    """The encoder for ``accel`` (see the module docstring). Blocking; never raises for a GPU
    problem: every failure gives libx264 with the reason."""
    if accel is HardwareAccel.OFF:
        return EncoderChoice(LIBX264, "hardware encoding is off")
    try:
        code, listing = run([ffmpeg, "-hide_banner", "-encoders"], LIST_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        code, listing = -1, ""
    if code != 0:
        return EncoderChoice(LIBX264, "the ffmpeg encoder list could not be read")
    available = parse_encoders(listing)
    wanted = candidates(accel, render_nodes() if nodes is None else nodes)
    listed = [e for e in wanted if e.name in available]
    if not listed:
        return EncoderChoice(LIBX264, f"ffmpeg has no usable {accel.value} encoder")
    for encoder in listed:
        argv = probe_command(ffmpeg, encoder)
        log_ffmpeg_command(log, argv, level=logging.DEBUG)
        code_or_none = _passes(argv, TEST_TIMEOUT_S, run)
        if code_or_none == 0:
            return EncoderChoice(encoder, "the test encode passed")
        log.info("test encode with %s failed (exit code %s)", encoder.name, code_or_none)
    return EncoderChoice(LIBX264, f"no {accel.value} encoder passed the test encode")


async def choose_encoder_async(ffmpeg: str, accel: HardwareAccel) -> EncoderChoice:
    """:func:`choose_encoder` on the default executor, for use from the actor loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, choose_encoder, ffmpeg, accel)
