#!/usr/bin/env python3
"""M3.3.3 device run: external, embedded and no subtitles on a real Chromecast, switched live.

Uses the product code end to end: ``discover_external`` + ``SubtitleCache`` (external SRT),
``EmbeddedSubtitleWorker`` (embedded mov_text, extracted when the device asks), ``MediaServer``
``/sub/<token>/<track>.vtt``, and ``PyChromecastAdapter`` (one LOAD with two tracks, then
``set_active_tracks``). Cue text says which source is on screen: ``[EXT]`` or ``[EMB]``.

  uv run python scripts/device_subtitles.py                    # find the device by mDNS
  uv run python scripts/device_subtitles.py --device "Living room"   # several on the LAN
  uv run python scripts/device_subtitles.py --host <device ip>
  uv run python scripts/device_subtitles.py --host <device ip> --step   # confirm each phase
  uv run python scripts/device_subtitles.py --prepare-only    # build + check files, no device
  uv run python scripts/device_subtitles.py --list-variants   # M11.10 jitter experiments
  uv run python scripts/device_subtitles.py --step --variant no-style
  uv run python scripts/device_subtitles.py --prepare-only --variant cue-top   # served files

``--variant NAME`` (M11.10, subtitle jitter): changes one thing against the product default (the
LOAD's ``textTrackStyle``, cue settings in the served WebVTT, cue timing, or the clip's frame rate)
and otherwise runs exactly as before; ``baseline`` is the product as it is. With ``--prepare-only``
it also writes the bytes the device would get: ``served-external.vtt``, ``served-embedded.vtt`` and
``load.json`` (the LOAD message, placeholder URLs). In ``--step`` mode the gate file may carry the
user's rating (``echo "jitter=strong ghost=yes" > <work>/next``); it goes into the summary.

``--video PATH`` [``--external-srt PATH``]: the same LOAD and phase 1 with your own file instead
of the clip. The file is served as it is (never copied, changed or re-encoded), so it must be a
direct-play H.264/AAC file for a Gen1 (else the script exits). Without ``--external-srt`` the cue
SRT is generated in ``<work>``. Only basenames are printed; the summary has the file's codec,
resolution, fps and bitrate. ``--prepare-only --video PATH`` checks the file without a device.

``--step``: after each phase the script prints ``WAITING phase N`` and waits until the file
``<work>/next`` exists (``touch <work>/next``), deletes it and goes on. The clip is then 15 min
long, so all five phases must be confirmed within 15 min; one phase waits at most 10 min, and the
run also stops when the clip has ended. Either way it stops the cast and cleans up.

Without ``--host`` (or ``CHROMECAST_TEST_HOST``) the device is found by mDNS within 8 s
(``spike_cast.start_browser``): the only one found, or the one named by ``--device``. Several
devices and no ``--device``: the names are listed and the script exits. The browser stays open
until the run is over (M0.3 finding: ``stop_discovery()`` closes its Zeroconf).

The device address is never printed. The last line is a JSON summary.
"""

import argparse
import asyncio
import contextlib
import functools
import json
import logging
import math
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chromecastplaylist.core import cast_adapter, decision
from chromecastplaylist.core.cast_adapter import (
    DEFAULT_SUBTITLE_TRACK_ID,
    CastEvent,
    CastState,
    DeviceInfo,
    LoadFailure,
    LoadRequest,
    MediaStatus,
    PyChromecastAdapter,
    TextTrack,
)
from chromecastplaylist.core.devices import GEN1_2
from chromecastplaylist.core.errors import ChromecastPlaylistError
from chromecastplaylist.core.models import MediaInfo, PlayMode
from chromecastplaylist.core.net import local_address_for
from chromecastplaylist.core.paths import ensure_dir, temp_dir
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.server import MediaServer, content_type_for
from chromecastplaylist.core.subtitles import (
    EmbeddedSubtitleWorker,
    ExternalSubtitle,
    SubtitleCache,
    discover_external,
    manual_subtitle,
)

EXT_ID = DEFAULT_SUBTITLE_TRACK_ID  # 100
EMB_ID = DEFAULT_SUBTITLE_TRACK_ID + 1  # 101
FINGERPRINT = "m33-device-run"
CUE_EVERY = 2  # seconds
STEP_CLIP_SECONDS = 900  # --step: the clip must outlast the user's confirmations
STEP_TIMEOUT_S = 600.0  # --step: longest wait for one phase's gate file
GATE_POLL_S = 0.2
DISCOVERY_SECONDS = 8.0
ON_SCREEN_MS = 1800
FPS = "25"  # an ffmpeg rate: integer or fraction ("24000/1001")


CUE_TEXT = "[{tag}] {label} {n} at {start}s"
# whole clip seconds, large, top centre (cues sit at the bottom); fontconfig picks a Sans font
CLOCK_FILTER = (
    r"drawtext=text='CLOCK %{eif\:t\:d}':font=Sans:fontsize=110:fontcolor=white"
    ":box=1:boxcolor=black:boxborderw=20:x=(w-tw)/2:y=40"
)


@dataclass(frozen=True)
class Variant:
    """One M11.10 jitter experiment: a single change against the product default."""

    what: str
    style: dict[str, Any] = field(default_factory=dict)  # merged over the product style
    omit_style: bool = False  # send no ``textTrackStyle`` at all
    cue_settings: str = ""  # appended to every cue timing line of the served WebVTT
    on_screen_ms: int = ON_SCREEN_MS  # each cue starts every 2 s and stays this long
    fps: str = FPS
    embedded: bool = True  # False: the clip has no mov_text track, external track only
    source: str = "testsrc2"  # lavfi video source
    timescale: int | None = None  # -video_track_timescale (ffmpeg picks 12800 for 25 fps)
    gop: int | None = None  # -g / -keyint_min (libx264 default: keyint 250)
    cfr: bool = False  # force constant frame rate timestamps (fps filter + -fps_mode cfr)
    first_phase_only: bool = False  # run phase 1 (external, from the LOAD) only
    video_args: tuple[str, ...] = ()  # extra libx264 rate-control arguments
    clock: bool = False  # burn a large "CLOCK <second>" into the picture (M3.4 delay check)
    cue_text: str = CUE_TEXT  # cue line; fields: tag, label, n, start (seconds)


FULL_STYLE = {
    "foregroundColor": "#FFFFFFFF",
    "backgroundColor": "#FFFFFF00",
    "edgeType": "OUTLINE",
    "edgeColor": "#000000FF",
    "fontScale": 1.0,
    "fontGenericFamily": "SANS_SERIF",
    "fontStyle": "NORMAL",
    "windowType": "NONE",
}
VARIANTS: dict[str, Variant] = {
    "baseline": Variant("the product as it is (reference rating)"),
    "no-style": Variant("no textTrackStyle: the receiver's own style", omit_style=True),
    "full-style": Variant("every style field explicit, same look", style=FULL_STYLE),
    "font-scale-1": Variant("fontScale 1.0 explicit", style={"fontScale": 1.0}),
    "window-none": Variant("windowType NONE explicit", style={"windowType": "NONE"}),
    "edge-none": Variant("edgeType NONE (no outline)", style={"edgeType": "NONE"}),
    "edge-drop": Variant("edgeType DROP_SHADOW", style={"edgeType": "DROP_SHADOW"}),
    "bg-clear-black": Variant(
        "backgroundColor #00000000 (transparent black)", style={"backgroundColor": "#00000000"}
    ),
    "bg-box": Variant(
        "backgroundColor #000000B3 (visible box)", style={"backgroundColor": "#000000B3"}
    ),
    "cue-line-pct": Variant(
        "cue settings line:85% position:50% align:center (no snap-to-lines)",
        cue_settings="line:85% position:50% align:center",
    ),
    "cue-top": Variant(
        "cue settings line:10% position:50% align:center (top of the picture)",
        cue_settings="line:10% position:50% align:center",
    ),
    "touching": Variant("cues touch: on screen 2.0 s, no gap", on_screen_ms=2000),
    "gap-1s": Variant("cues on screen 1.0 s, 1 s gap", on_screen_ms=1000),
    "fps30": Variant("clip at 30 fps instead of 25", fps="30"),
    "fps24": Variant("clip at 24 fps instead of 25", fps="24"),
    "fps2398": Variant("clip at 23.976 fps (24000/1001) instead of 25", fps="24000/1001"),
    "fps50": Variant("clip at 50 fps instead of 25", fps="50"),
    "fps60": Variant("clip at 60 fps instead of 25", fps="60"),
    "no-emb-stream": Variant(
        "25 fps clip WITHOUT the mov_text track: external track only (phases 1, 3, 4)",
        embedded=False,
    ),
    # round 2 (all 25 fps unless named otherwise; phase 1 is enough)
    "ts90k": Variant(
        "25 fps, video track timescale 90000 instead of 12800",
        timescale=90000,
        first_phase_only=True,
    ),
    "pattern": Variant(
        "25 fps, lavfi testsrc instead of testsrc2 (other moving pattern)",
        source="testsrc",
        first_phase_only=True,
    ),
    "fps20": Variant("clip at 20 fps", fps="20", first_phase_only=True),
    "fps26": Variant("clip at 26 fps", fps="26", first_phase_only=True),
    "gop-short": Variant(
        "25 fps, keyframe every 12 frames (-g 12 -keyint_min 12) instead of 250",
        gop=12,
        first_phase_only=True,
    ),
    "fps25-cfr-exact": Variant(
        "25 fps with forced CFR timestamps (fps=25 filter, -fps_mode cfr, -r 25)",
        cfr=True,
        first_phase_only=True,
    ),
    # round 3: picture detail and bitrate at 25 fps (testsrc2 ~2.8 Mbit/s, testsrc ~0.1 Mbit/s)
    "lowrate": Variant(
        "25 fps testsrc2 (detailed) at 400 kbit/s (-b:v 400k -maxrate 400k -bufsize 800k)",
        video_args=("-b:v", "400k", "-maxrate", "400k", "-bufsize", "800k"),
        first_phase_only=True,
    ),
    "highrate": Variant(
        "25 fps testsrc (simple) at 4 Mbit/s CBR; x264 pads with filler NAL units (nal-hrd=cbr)",
        source="testsrc",
        video_args=(
            "-b:v",
            "4M",
            "-minrate",
            "4M",
            "-maxrate",
            "4M",
            "-bufsize",
            "8M",
            "-x264-params",
            "nal-hrd=cbr",
        ),
        first_phase_only=True,
    ),
}
# --video: the user's own file, external track only, phase 1 (not a --variant choice)
VIDEO_FILE = Variant(
    "the user's own file (--video), direct play, external track only",
    embedded=False,
    first_phase_only=True,
)


def variant_message(variant: Variant, message: dict[str, Any]) -> dict[str, Any]:
    """``message`` (a LOAD) with the variant's text style; messages without tracks unchanged."""
    media = message["media"]
    if "textTrackStyle" in media:
        if variant.omit_style:
            del media["textTrackStyle"]
        else:
            media["textTrackStyle"] = {**media["textTrackStyle"], **variant.style}
    return message


@contextlib.contextmanager
def variant_loads(variant: Variant) -> Iterator[None]:
    """Make the product adapter send the variant's LOAD (``_load`` calls ``load_message``)."""
    original = cast_adapter.load_message
    cast_adapter.load_message = lambda request: variant_message(variant, original(request))
    try:
        yield
    finally:
        cast_adapter.load_message = original


_TIMING = re.compile(r"^(\S+ --> \S+)[^\n]*$", re.MULTILINE)


def with_cue_settings(vtt: str, settings: str) -> str:
    """``vtt`` with ``settings`` replacing whatever follows each cue's timing."""
    if not settings:
        return vtt
    return _TIMING.sub(lambda m: f"{m.group(1)} {settings}", vtt)


def srt(tag: str, seconds: int, on_screen_ms: int = ON_SCREEN_MS, text: str = CUE_TEXT) -> str:
    """One cue every 2 s, on screen ``on_screen_ms`` (1.8 s): ``[EXT] external 7 at 14s``."""

    def stamp(ms: int) -> str:
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"

    label = {"EXT": "external", "EMB": "embedded"}[tag]
    blocks = []
    for n, start in enumerate(range(0, seconds, CUE_EVERY), 1):
        begin = start * 1000
        blocks.append(
            f"{n}\n{stamp(begin)} --> {stamp(begin + on_screen_ms)}\n"
            f"{text.format(tag=tag, label=label, n=n, start=start)}\n"
        )
    return "\n".join(blocks)


def build_command(
    ffmpeg: str,
    emb_srt: Path,
    out: Path,
    seconds: int,
    *,
    fast: bool = False,
    variant: Variant | None = None,
) -> list[str]:
    """H.264 high 4.0 yuv420p + AAC stereo in MP4 (Gen1 direct play) with a mov_text track.

    ``variant`` (default ``baseline``) sets the clip knobs: frame rate, lavfi source, video track
    timescale, GOP, forced CFR, and whether the mov_text track (and ``emb_srt``) is there.

    ``fast`` (the 15 min ``--step`` clip) adds ``-preset veryfast`` to keep the build short.
    """
    v = variant or VARIANTS["baseline"]
    fps, embedded = v.fps, v.embedded
    preset = ["-preset", "veryfast"] if fast else []
    gop = ["-g", str(v.gop), "-keyint_min", str(v.gop)] if v.gop else []
    filters = [*([f"fps={fps}"] if v.cfr else []), *([CLOCK_FILTER] if v.clock else [])]
    vf = ["-vf", ",".join(filters)] if filters else []
    cfr = ["-fps_mode", "cfr", "-r", fps] if v.cfr else []
    timescale = ["-video_track_timescale", str(v.timescale)] if v.timescale else []
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"{v.source}=size=1280x720:rate={fps}:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}",
        *(["-i", str(emb_srt)] if embedded else []),
        "-map", "0:v", "-map", "1:a", *(["-map", "2:s"] if embedded else []),
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0", "-pix_fmt", "yuv420p",
        *preset, *v.video_args, *gop, *vf, *cfr, "-c:a", "aac", "-ac", "2",
        *(["-c:s", "mov_text", "-metadata:s:s:0", "language=eng"] if embedded else []),
        *timescale, "-movflags", "+faststart", "-t", str(seconds), str(out),
    ]  # fmt: skip


async def prepare(
    work: Path, seconds: int, *, fast: bool = False, variant: Variant = VARIANTS["baseline"]
) -> tuple[Path, Path]:
    """Build the clip and its external SRT; returns (video, external .srt). Checks both.

    The clip is reused when ``m33.key`` (cue timing + the exact ffmpeg command) matches: a 15 min
    build takes about a minute, and most variants only change the LOAD.
    """
    work_dir(work)
    video, ext = work / "m33.mp4", work / "m33.en.srt"
    emb = ensure_dir(work / "src") / "emb.srt"  # not beside the clip: not an external sidecar
    ext.write_text(srt("EXT", seconds, variant.on_screen_ms, variant.cue_text), encoding="utf-8")
    emb.write_text(srt("EMB", seconds, variant.on_screen_ms, variant.cue_text), encoding="utf-8")
    argv = build_command("ffmpeg", emb, video, seconds, fast=fast, variant=variant)
    stamp, key = work / "m33.key", f"{variant.on_screen_ms} {' '.join(argv)}"
    if not (video.exists() and stamp.exists() and stamp.read_text() == key):
        stamp.unlink(missing_ok=True)
        # the fingerprint is a constant: a rebuilt clip must not get the old clip's cached tracks
        shutil.rmtree(work / "subtitle-cache", ignore_errors=True)
        proc = await asyncio.create_subprocess_exec(*argv)
        if await proc.wait() != 0:
            raise SystemExit("ffmpeg could not build the test clip")
        stamp.write_text(key)
    info = await probe(video)
    if [s.codec for s in info.subtitles] != (["mov_text"] if variant.embedded else []):
        raise SystemExit("the test clip does not have the expected mov_text track")
    if [s.path for s in discover_external(video)] != [ext]:
        raise SystemExit("discover_external did not find the external SRT")
    return video, ext


def choose_device(infos: list[Any], name: str | None) -> Any:
    """The CastInfo to use: the only one found, or the one named ``name``. Never shows hosts."""
    if name is not None:
        infos = [i for i in infos if i.friendly_name == name]
    if not infos:
        missing = "no Chromecast found" if name is None else "no Chromecast with that name"
        raise SystemExit(f"{missing} on this network; give --device NAME or --host IP")
    if len(infos) > 1:
        names = ", ".join(sorted(repr(i.friendly_name) for i in infos))
        raise SystemExit(f"several Chromecasts found: {names}; choose one with --device NAME")
    return infos[0]


def discover(name: str | None, seconds: float = DISCOVERY_SECONDS) -> tuple[Any, Any]:
    """(chosen CastInfo, running browser). The caller calls ``browser.stop_discovery()``."""
    import zeroconf

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import spike_cast  # reuse the M0.3 browser helpers

    browser = spike_cast.start_browser(zeroconf.Zeroconf())
    try:
        return choose_device(spike_cast.wait_for_devices(browser, seconds, name), name), browser
    except BaseException:
        browser.stop_discovery()
        raise


def _with_settings(
    name: str, settings: str, work: Path, provide: Callable[[], Awaitable[Path]]
) -> Callable[[], Awaitable[Path]]:
    """``provide``, then a copy of its WebVTT with ``settings`` on every cue (if any)."""

    async def wrapper() -> Path:
        path = await provide()
        if not settings:
            return path
        out = work / f"served-{name}.vtt"
        text = await asyncio.to_thread(path.read_text, encoding="utf-8")
        await asyncio.to_thread(out.write_text, with_cue_settings(text, settings), encoding="utf-8")
        return out

    return wrapper


def _counted(
    name: str, counts: dict[str, int], provide: Callable[[], Awaitable[Path]]
) -> Callable[[], Awaitable[Path]]:
    async def wrapper() -> Path:
        counts[name] += 1
        print(f"  [server] device fetched the {name} track (fetch #{counts[name]})", flush=True)
        return await provide()

    return wrapper


async def dump_served(work: Path, video: Path, variant: Variant) -> dict[str, str]:
    """Write what the device would get for ``variant``: the WebVTT tracks and the LOAD JSON."""
    info = await probe(video)
    (external,) = discover_external(video)
    cache = SubtitleCache(work / "subtitle-cache")
    worker = EmbeddedSubtitleWorker(cache)
    providers: dict[str, Callable[[], Awaitable[Path]]] = {
        "external": functools.partial(cache.get_or_convert_async, FINGERPRINT, external),
    }
    if variant.embedded:
        (stream,) = info.subtitles
        providers["embedded"] = functools.partial(worker.get, FINGERPRINT, video, stream)
    files: dict[str, str] = {}
    try:
        for name, provide in providers.items():
            path = await _with_settings(name, variant.cue_settings, work, provide)()
            out = work / f"served-{name}.vtt"
            if path != out:
                shutil.copyfile(path, out)
            files[name] = out.name
    finally:
        await worker.close()
    base = "http://media-server.invalid:8010"
    request = LoadRequest(
        f"{base}/media/TOKEN",
        "video/mp4",
        title="M3.3 subtitles",
        tracks=(
            TextTrack(EXT_ID, f"{base}/sub/TOKEN/{EXT_ID}.vtt", "en", "External"),
            *(
                (TextTrack(EMB_ID, f"{base}/sub/TOKEN/{EMB_ID}.vtt", "en", "Embedded"),)
                if variant.embedded
                else ()
            ),
        ),
        active_track_ids=(EXT_ID,),
    )
    with variant_loads(variant):
        message = cast_adapter.load_message(request)
    (work / "load.json").write_text(json.dumps(message, indent=2) + "\n", encoding="utf-8")
    files["load"] = "load.json"
    return files


async def wait_for_gate(
    gate: Path, number: int, timeout_s: float, playing: Callable[[], bool]
) -> str:
    """Block until ``gate`` exists, delete it and return its text (the user's rating, may be "").

    ``SystemExit`` on timeout or clip end.
    """
    print(f"WAITING phase {number}: touch {gate} to go on", flush=True)
    deadline = time.monotonic() + timeout_s
    while not await asyncio.to_thread(gate.exists):
        if time.monotonic() > deadline:
            raise SystemExit(f"no confirmation for phase {number} within {timeout_s:.0f} s")
        if not playing():
            raise SystemExit(f"the clip stopped playing while waiting for phase {number}")
        await asyncio.sleep(GATE_POLL_S)
    text = await asyncio.to_thread(gate.read_text, encoding="utf-8", errors="replace")
    await asyncio.to_thread(gate.unlink, True)
    return text.strip()[:200]


def check_direct_play(info: MediaInfo) -> None:
    """``SystemExit`` unless the Gen1 plays ``info`` as it is: H.264 video, AAC audio, DIRECT plan.

    The ``--video`` file is served untouched (no remux, no re-encode), so anything else is refused.
    """
    name = info.path.name
    try:
        chosen = decision.plan(info, GEN1_2)
    except ChromecastPlaylistError as error:
        raise SystemExit(f"{name}: cannot be played on a Gen1 ({error.code})") from None
    video, audio = [v.codec for v in info.video], [a.codec for a in info.audio]
    never = "this mode serves the file as it is (no remux, no re-encode)"
    if chosen.mode is PlayMode.DIRECT:
        if video != ["h264"]:
            raise SystemExit(f"{name}: this script needs H.264 video (found {video}); {never}")
        if set(audio) - {"aac"}:
            raise SystemExit(f"{name}: this script needs AAC audio (found {audio}); {never}")
        return
    if video == ["h264"] and not set(audio) - {"aac"} and "mp4_moov_at_end" in chosen.reasons:
        raise SystemExit(
            f"{name}: the MP4 index (moov atom) is at the end; {never}, so move the moov atom "
            "to the front (ffmpeg -movflags +faststart)"
        )
    why = ", ".join(chosen.reasons)
    raise SystemExit(
        f"{name}: not a direct-play H.264/AAC file for a Gen1 (plan {chosen.mode}: {why}); "
        f"{never}, so pick an H.264 + AAC MP4"
    )


def work_dir(work: Path) -> Path:
    """``ensure_dir(work)``, or a one-line ``SystemExit`` when it cannot be created or written."""
    try:
        ensure_dir(work)
        if not os.access(work, os.W_OK):
            raise PermissionError(13, "Permission denied")
    except OSError as error:
        raise SystemExit(f"cannot use the work directory {work}: {error.strerror}") from None
    return work


def media_summary(info: MediaInfo) -> dict[str, object]:
    """What the rating is correlated with: basename, container, rates, codecs. No directories."""
    video, audio = info.video[0], (info.audio[0] if info.audio else None)
    return {
        "file": info.path.name,
        "container": info.container,
        "duration": info.duration,
        "bit_rate": info.bit_rate,
        "video": {
            "codec": video.codec,
            "profile": video.profile,
            "level": video.level,
            "width": video.width,
            "height": video.height,
            "fps": video.fps,
            "pix_fmt": video.pix_fmt,
            "bit_rate": video.bit_rate,
        },
        "audio": None if audio is None else {"codec": audio.codec, "channels": audio.channels},
    }


async def file_source(
    work: Path, video: Path, external_srt: Path | None
) -> tuple[MediaInfo, ExternalSubtitle]:
    """Probe and check the user's file; its external track (given, or generated cues in work)."""
    try:
        info = await probe(video)
    except ChromecastPlaylistError as error:
        raise SystemExit(f"{video.name}: cannot be probed ({error.code})") from None
    check_direct_play(info)
    if external_srt is None:
        external_srt = work_dir(work) / "generated.en.srt"
        seconds = math.ceil(info.duration or STEP_CLIP_SECONDS)
        external_srt.write_text(srt("EXT", seconds), encoding="utf-8")
    try:
        return info, manual_subtitle(external_srt)
    except ChromecastPlaylistError as error:
        raise SystemExit(f"{external_srt.name}: cannot be used ({error.code})") from None


async def run(
    host: str,
    work: Path,
    phase: float,
    *,
    port: int = 8009,
    step: bool = False,
    step_timeout: float = STEP_TIMEOUT_S,
    variant_name: str = "baseline",
    video_file: Path | None = None,
    external_srt: Path | None = None,
) -> dict[str, object]:
    """The device run. ``video_file``: the user's own file instead of the clip (never changed)."""
    file_info: dict[str, object] | None = None
    if video_file is None:
        variant = VARIANTS[variant_name]
        seconds = STEP_CLIP_SECONDS if step else int(phase * 5 + 30)
        video, _ext = await prepare(work, seconds, fast=step, variant=variant)
        if step:
            print(f"step mode: the clip is {seconds // 60} min long; confirm every phase within it")
        info = await probe(video)
        (external,) = discover_external(video)
    else:
        variant, variant_name, video = VIDEO_FILE, "video-file", video_file
        info, external = await file_source(work, video_file, external_srt)
        file_info = media_summary(info)
        print(f"video file: {json.dumps(file_info)}", flush=True)
    gate = work / "next"
    gate.unlink(missing_ok=True)  # a gate left from an earlier run must not skip phase 1
    print(f"variant {variant_name}: {variant.what}", flush=True)
    cache = SubtitleCache(work / "subtitle-cache")
    worker = EmbeddedSubtitleWorker(cache)
    counts = {"external": 0, "embedded": 0}
    statuses: list[MediaStatus] = []
    failures: list[LoadFailure] = []

    def listen(event: CastEvent) -> None:
        if isinstance(event, MediaStatus):
            statuses.append(event)
        elif isinstance(event, LoadFailure):
            failures.append(event)

    server = MediaServer(local_address_for([host]), allowed_ips=[host])
    adapter = PyChromecastAdapter()
    adapter.set_listener(listen)
    observed: list[dict[str, object]] = []
    await server.start()
    try:
        media_url = server.add(video, content_type_for(info.container, has_video=True))
        ext_url = server.add_subtitle(
            media_url,
            EXT_ID,
            _counted(
                "external",
                counts,
                _with_settings(
                    "external",
                    variant.cue_settings,
                    work,
                    functools.partial(cache.get_or_convert_async, FINGERPRINT, external),
                ),
            ),
        )
        tracks: tuple[TextTrack, ...] = (TextTrack(EXT_ID, ext_url, "en", "External"),)
        if variant.embedded:
            (stream,) = info.subtitles
            emb_url = server.add_subtitle(
                media_url,
                EMB_ID,
                _counted(
                    "embedded",
                    counts,
                    _with_settings(
                        "embedded",
                        variant.cue_settings,
                        work,
                        functools.partial(worker.get, FINGERPRINT, video, stream),
                    ),
                ),
            )
            tracks += (TextTrack(EMB_ID, emb_url, "en", "Embedded"),)
        await adapter.connect(DeviceInfo(str(uuid.uuid4()), "Test device", host, port))
        with variant_loads(variant):
            await adapter.load(
                LoadRequest(
                    media_url,
                    "video/mp4",
                    title="M3.3 subtitles",
                    tracks=tracks,
                    active_track_ids=(EXT_ID,),
                )
            )
        deadline = time.monotonic() + 30
        while not any(s.state is CastState.PLAYING for s in statuses):
            if failures or time.monotonic() > deadline:
                raise SystemExit(f"the device did not start playing: {failures}")
            await asyncio.sleep(0.2)
        session = next(s for s in statuses if s.state is CastState.PLAYING).media_session_id
        phases: list[tuple[str, tuple[int, ...], str]] = [
            ("1 external", (EXT_ID,), "white '[EXT] external N at Ss' lines"),
            ("2 embedded", (EMB_ID,), "'[EMB] embedded N at Ss' lines, no [EXT]"),
            ("3 off", (), "NO subtitle text at all"),
            ("4 external again", (EXT_ID,), "'[EXT] external N' lines again"),
            ("5 embedded again", (EMB_ID,), "'[EMB] embedded N' lines again"),
        ]
        loaded = {t.track_id for t in tracks}
        phases = [p for p in phases if set(p[1]) <= loaded]  # no-emb-stream: phases 1, 3, 4
        if variant.first_phase_only:
            phases = phases[:1]
        for i, (name, ids, expect) in enumerate(phases):
            if i:  # phase 1 comes from the LOAD itself
                await adapter.set_active_tracks(ids)
            await asyncio.sleep(1.0)
            await adapter.request_status()
            await asyncio.sleep(0.5)
            last = statuses[-1]
            print(
                f"\nPHASE {name}: active {list(last.active_track_ids)} (wanted {list(ids)}), "
                f"session {'same' if last.media_session_id == session else 'CHANGED'}, "
                f"at {last.current_time:.1f}s\n  USER: you should now see {expect}. "
                f"The picture must keep playing (no black screen, no restart from 0).",
                flush=True,
            )
            if ids:
                print(
                    "  RATE: the first line after this switch: jitter none/slight/strong, "
                    "ghosting yes/no; later lines stable yes/no",
                    flush=True,
                )
            observed.append(
                {
                    "phase": name,
                    "wanted": list(ids),
                    "active": list(last.active_track_ids),
                    "same_session": last.media_session_id == session,
                    "position": round(last.current_time, 1),
                }
            )
            if step:
                observed[-1]["rating"] = await wait_for_gate(
                    gate,
                    int(name.split()[0]),
                    step_timeout,
                    lambda: statuses[-1].state is not CastState.IDLE,
                )
            else:
                await asyncio.sleep(phase)
    finally:
        with contextlib.suppress(Exception):  # also on an abort: never leave the cast running
            await adapter.stop()
        await adapter.disconnect()
        await server.stop()
        await worker.close()
    return {
        "variant": variant_name,
        **({"video_file": file_info} if file_info is not None else {}),
        "phases": observed,
        "vtt_fetches": counts,
        "load_failures": len(failures),
        "all_active_as_wanted": all(o["active"] == o["wanted"] for o in observed),
        "one_session": all(o["same_session"] for o in observed),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=os.environ.get("CHROMECAST_TEST_HOST"))
    parser.add_argument("--device", help="friendly name, when mDNS finds several devices")
    parser.add_argument("--work", type=Path, default=temp_dir() / "m33-device")
    parser.add_argument("--phase", type=float, default=20.0, help="seconds per phase")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument(
        "--step", action="store_true", help="wait for <work>/next after each phase (15 min clip)"
    )
    parser.add_argument("--variant", choices=sorted(VARIANTS), default="baseline")
    parser.add_argument("--list-variants", action="store_true")
    parser.add_argument(
        "--video", type=Path, help="your own H.264/AAC file instead of the clip (served as is)"
    )
    parser.add_argument(
        "--external-srt", type=Path, help="with --video: its subtitle (default: generated cues)"
    )
    args = parser.parse_args()
    if args.external_srt is not None and args.video is None:
        parser.error("--external-srt needs --video")
    if args.video is not None and args.variant != "baseline":
        parser.error("--video runs its own flow; do not combine it with --variant")
    if args.list_variants:
        for name, variant in VARIANTS.items():
            print(f"{name:15} {variant.what}")
        return 0
    if shutil.which("ffmpeg") is None:
        print("ffmpeg is not installed", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("pychromecast").setLevel(logging.WARNING)  # its INFO lines name the host
    if args.prepare_only and args.video is not None:
        info, external = asyncio.run(file_source(args.work, args.video, args.external_srt))
        summary = {"video_file": media_summary(info), "external": external.path.name, "ok": True}
        print(json.dumps(summary))
        return 0
    if args.prepare_only:
        variant = VARIANTS[args.variant]
        video, ext = asyncio.run(prepare(args.work, 30, variant=variant))
        served = asyncio.run(dump_served(args.work, video, variant))
        print(json.dumps({"video": video.name, "external": ext.name, "served": served, "ok": True}))
        return 0
    if args.host:
        summary = asyncio.run(
            run(
                args.host,
                args.work,
                args.phase,
                step=args.step,
                variant_name=args.variant,
                video_file=args.video,
                external_srt=args.external_srt,
            )
        )
    else:
        info, browser = discover(args.device)
        try:
            print(f"found device {info.friendly_name!r}", flush=True)
            summary = asyncio.run(
                run(
                    info.host,
                    args.work,
                    args.phase,
                    port=int(info.port),
                    step=args.step,
                    variant_name=args.variant,
                    video_file=args.video,
                    external_srt=args.external_srt,
                )
            )
        finally:
            browser.stop_discovery()
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
