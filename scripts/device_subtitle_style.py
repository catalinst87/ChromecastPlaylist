#!/usr/bin/env python3
"""M6.16.1 device run: subtitle font family, font style, background box and vertical position.

Product code end to end: ``SubtitleCache`` (external SRT to WebVTT), ``MediaServer``
``/sub/<token>/100.vtt``, ``PyChromecastAdapter.set_text_style`` (``EDIT_TRACKS_INFO``, no LOAD)
and ``subtitle_delay.reload_with_delay`` with offset 0 (a new LOAD at the current position, the
track under a new URL: the M3.4 delay path) for the position phases.

``SubtitleStyle`` has no font family, font style or background fields yet (M6.16.2), so the font
and background phases send the product ``textTrackStyle`` with the trial fields merged over it
(:class:`TrialStyle`). Every trial message names ``fontGenericFamily`` and ``fontStyle``, so an
omitted field never keeps the previous phase's value. The position phases put ``line:NN%`` on
every cue of the served WebVTT (``m33.with_cue_settings``).

The clip is testsrc2 at 30 fps without an in-file text track: clean in M11.10 (``fps30``), so any
jitter seen in the position phases is new. Each cue reads :data:`CUE_TEXT`.

  uv run python scripts/device_subtitle_style.py --step          # find the device by mDNS
  uv run python scripts/device_subtitle_style.py --step --device "Living room"
  uv run python scripts/device_subtitle_style.py --host <device ip> --step
  uv run python scripts/device_subtitle_style.py --prepare-only  # build + check, no device

``--step`` waits for ``touch <work>/next`` after each phase; the gate file may hold the user's
answer (``echo "differs=yes" > <work>/next``), which goes into the summary. The device address is
never printed. The last line is a JSON summary.
"""

import argparse
import asyncio
import contextlib
import functools
import json
import logging
import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import device_subtitle_delay as m34  # reuse the counting server and the position helper
import device_subtitles as m33  # reuse the M3.3 clip, discovery and gate helpers

from chromecastplaylist.core.cast_adapter import (
    CastEvent,
    CastState,
    DeviceInfo,
    LoadFailure,
    LoadRequest,
    MediaStatus,
    PyChromecastAdapter,
    TextTrack,
)
from chromecastplaylist.core.net import local_address_for
from chromecastplaylist.core.paths import temp_dir
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.server import content_type_for
from chromecastplaylist.core.subtitle_delay import reload_with_delay
from chromecastplaylist.core.subtitle_style import SubtitleStyle
from chromecastplaylist.core.subtitles import SubtitleCache, discover_external

TRACK = m33.EXT_ID
CLIP_SECONDS = 1800  # --step: 20 phases rated on the TV; 15 min was tight
SETTLE_S = 2.0  # after a change, before the status read (the device fetches and redraws)
# serif feet (H, a, g), monospace (iii vs WWW same width), small caps (abc vs ABC), cursive / casual
CUE_TEXT = "Hag iii WWW abc ABC 0O 1lI ({start}s)"
CLIP = m33.Variant(
    "M6.16.1 style check: 30 fps (clean in M11.10), external track only",
    fps="30",
    embedded=False,
    cue_text=CUE_TEXT,
)
# the product default has no family and style fields; trial messages always name both
BASE = {"fontGenericFamily": "SANS_SERIF", "fontStyle": "NORMAL"}
RATE_JITTER = (
    "rate the text as in M11.10: jitter none/slight/strong, ghost yes/no; compare with phase 16"
)


@dataclass(frozen=True, slots=True)
class TrialStyle(SubtitleStyle):
    """The product style with extra ``textTrackStyle`` fields merged over it (device trial only)."""

    extra: tuple[tuple[str, str], ...] = ()

    def to_message(self) -> dict[str, Any]:
        # zero-argument super() does not work in a slots dataclass
        return {**SubtitleStyle.to_message(self), **BASE, **dict(self.extra)}


@dataclass(frozen=True, slots=True)
class Phase:
    name: str  # "<number> <what>"
    look: str  # what the viewer should look for
    answer: str  # what to write into the gate file
    style: dict[str, str] | None = None  # trial fields sent live (EDIT_TRACKS_INFO)
    line: str | None = None  # a WebVTT ``line:`` setting ("" none), reload at the position


def _family(n: int, family: str, look: str) -> Phase:
    return Phase(
        f"{n} family {family}",
        f"fontGenericFamily {family}: {look}",
        f'differs=yes|no looks="<a few words>" (compared with phase {1 if n == 2 else 2})',
        style={"fontGenericFamily": family},
    )


def _font_style(n: int, style: str, look: str) -> Phase:
    return Phase(
        f"{n} style {style}",
        f"fontStyle {style} (family SANS_SERIF): {look}",
        "shown=yes|no",
        style={"fontStyle": style},
    )


def _background(n: int, colour: str, look: str) -> Phase:
    return Phase(
        f"{n} background {colour}",
        f"backgroundColor {colour}: {look}",
        'box=yes|no looks="<a few words>"',
        style={"backgroundColor": colour},
    )


def _line(n: int, setting: str, look: str) -> Phase:
    return Phase(
        f"{n} line {setting or 'none'}",
        f"WebVTT cue setting {setting or '(none)'}, reloaded at the position: {look}",
        "where=<top|middle|low|bottom> restart=no jitter=none|slight|strong ghost=yes|no",
        line=setting,
    )


PHASES: list[Phase] = [
    Phase(
        "1 product default",
        "the product's own style (no family or font style sent): white text, black outline, "
        "at the bottom. This is the reference",
        'ok=yes looks="<a few words>"',
    ),
    _family(2, "SANS_SERIF", "plain letters without feet; may look the same as phase 1"),
    _family(3, "MONOSPACED_SANS_SERIF", "every letter the same width: 'iii' as wide as 'WWW'"),
    _family(4, "SERIF", "small feet on H, a and g (a book or newspaper font)"),
    _family(5, "MONOSPACED_SERIF", "typewriter look: feet AND 'iii' as wide as 'WWW'"),
    _family(6, "CASUAL", "an informal, comic-like font"),
    _family(7, "CURSIVE", "joined, handwriting-like letters"),
    _family(8, "SMALL_CAPITALS", "'abc' drawn as small capitals, lower than 'ABC'"),
    _font_style(9, "NORMAL", "upright, normal weight (as phase 2)"),
    _font_style(10, "BOLD", "thicker letters than phase 9"),
    _font_style(11, "ITALIC", "slanted letters"),
    _font_style(12, "BOLD_ITALIC", "thicker AND slanted letters"),
    _background(13, "#000000FF", "an opaque black box behind the text"),
    _background(14, "#00000080", "a half-transparent black box (the picture shows through)"),
    _background(15, "#FFFFFF00", "no box (the product default, transparent)"),
    _line(16, "", "at the receiver's own place (the bottom); the jitter reference"),
    _line(17, "line:10%", "near the TOP of the picture"),
    _line(18, "line:50%", "in the MIDDLE of the picture"),
    _line(19, "line:85%", "LOW, a little above where phase 16 put it (or at the bottom)"),
    _line(20, "", "back at the receiver's own place (as phase 16)"),
]


async def run(
    host: str,
    work: Path,
    phase: float,
    *,
    port: int = 8009,
    step: bool = False,
    step_timeout: float = m33.STEP_TIMEOUT_S,
) -> dict[str, object]:
    seconds = CLIP_SECONDS if step else int((phase + SETTLE_S + 1) * len(PHASES) + 30)
    video, _ext = await m33.prepare(work, seconds, fast=step, variant=CLIP)
    info = await probe(video)
    (external,) = discover_external(video)
    gate = work / "next"
    gate.unlink(missing_ok=True)  # a gate left from an earlier run must not skip phase 1
    cache = SubtitleCache(work / "subtitle-cache")
    counts = {"external": 0}
    source = functools.partial(cache.get_or_convert_async, m33.FINGERPRINT, external)
    statuses: list[MediaStatus] = []
    failures: list[LoadFailure] = []

    def listen(event: CastEvent) -> None:
        if isinstance(event, MediaStatus):
            statuses.append(event)
        elif isinstance(event, LoadFailure):
            failures.append(event)

    server = m34.CountingServer(counts, local_address_for([host]), allowed_ips=[host])
    adapter = PyChromecastAdapter()
    adapter.set_listener(listen)
    observed: list[dict[str, object]] = []
    await server.start()
    try:
        media_url = server.add(video, content_type_for(info.container, has_video=True))
        url = server.add_subtitle(media_url, TRACK, source)
        await adapter.connect(DeviceInfo(str(uuid.uuid4()), "Test device", host, port))
        current = LoadRequest(
            media_url,
            "video/mp4",
            title="M6.16 subtitle style",
            tracks=(TextTrack(TRACK, url, "en", "External"),),
            active_track_ids=(TRACK,),
        )

        async def playing(since: int) -> int | None:
            """PLAYING in a session not seen before ``statuses[since]`` (as in M3.4)."""
            seen = {s.media_session_id for s in statuses[:since]}
            deadline = time.monotonic() + 30
            while True:
                hit = [
                    s
                    for s in statuses[since:]
                    if s.state is CastState.PLAYING and s.media_session_id not in seen
                ]
                if hit:
                    return hit[-1].media_session_id
                if failures or time.monotonic() > deadline:
                    raise SystemExit(f"the device did not start playing: {failures}")
                await asyncio.sleep(0.2)

        mark = len(statuses)
        await adapter.load(current)
        session = await playing(mark)
        for p in PHASES:
            number = int(p.name.split()[0])
            before, previous, position_before = counts["external"], session, None
            if p.line is not None:
                await adapter.request_status()
                await asyncio.sleep(0.5)
                position_before = m34._position(statuses[-1])
                mark = len(statuses)
                served = m33._with_settings(f"line{number}", p.line, work, source)
                current = await reload_with_delay(
                    server, adapter, cache, current, TRACK, served, 0, position_before
                )
                session = await playing(mark)
            if p.style is not None:
                await adapter.set_text_style(TrialStyle(extra=tuple(p.style.items())))
            await asyncio.sleep(SETTLE_S)
            await adapter.request_status()
            await asyncio.sleep(0.5)
            last = statuses[-1]
            moved = "" if position_before is None else f"position before {position_before:.1f}s, "
            print(
                f"\nPHASE {p.name}: {moved}position {last.current_time:.1f}s, session "
                f"{'same' if last.media_session_id == previous else 'NEW (reload)'}, "
                f"track fetches {before} -> {counts['external']}\n"
                f"  LOOK: {p.look}.\n"
                f"  ANSWER: echo '{p.answer}' > {gate}",
                flush=True,
            )
            if p.line is not None:
                print(f"  RATE: {RATE_JITTER}.", flush=True)
            observed.append(
                {
                    "phase": p.name,
                    "sent": None if p.style is None else {**BASE, **p.style},
                    "line": p.line,
                    "position_before": None
                    if position_before is None
                    else round(position_before, 1),
                    "position": round(last.current_time, 1),
                    "active": list(last.active_track_ids),
                    "same_session": last.media_session_id == previous,
                    "fetches_during_phase": counts["external"] - before,
                }
            )
            if step:
                observed[-1]["answer"] = await m33.wait_for_gate(
                    gate, number, step_timeout, lambda: statuses[-1].state is not CastState.IDLE
                )
            else:
                await asyncio.sleep(phase)
    finally:
        with contextlib.suppress(Exception):  # also on an abort: never leave the cast running
            await adapter.stop()
        await adapter.disconnect()
        await server.stop()
    reloads = [o for o in observed if o["line"] is not None]
    others = [o for o in observed if o["line"] is None]
    return {
        "phases": observed,
        "vtt_fetches": counts["external"],
        "refetched_on_reload": all(int(str(o["fetches_during_phase"])) > 0 for o in reloads),
        "position_kept": all(
            -1.0 <= float(str(o["position"])) - float(str(o["position_before"])) <= 10.0
            for o in reloads
        ),
        "load_failures": len(failures),
        "track_stayed_active": all(o["active"] == [TRACK] for o in observed),
        "reload_on_position_only": all(not o["same_session"] for o in reloads)
        and all(o["same_session"] for o in others),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=os.environ.get("CHROMECAST_TEST_HOST"))
    parser.add_argument("--device", help="friendly name, when mDNS finds several devices")
    parser.add_argument("--work", type=Path, default=temp_dir() / "m616-device")
    parser.add_argument("--phase", type=float, default=20.0, help="seconds per phase")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--step", action="store_true", help="wait for <work>/next after each phase")
    args = parser.parse_args()
    if shutil.which("ffmpeg") is None:
        print("ffmpeg is not installed", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("pychromecast").setLevel(logging.WARNING)  # its INFO lines name the host
    if args.prepare_only:
        # the --step clip (fast build), so the real run reuses it
        video, ext = asyncio.run(m33.prepare(args.work, CLIP_SECONDS, fast=True, variant=CLIP))
        print(json.dumps({"video": video.name, "external": ext.name, "ok": True}))
        return 0
    if args.host:
        summary = asyncio.run(run(args.host, args.work, args.phase, step=args.step))
    else:
        found, browser = m33.discover(args.device)
        try:
            print(f"found device {found.friendly_name!r}", flush=True)
            summary = asyncio.run(
                run(found.host, args.work, args.phase, port=int(found.port), step=args.step)
            )
        finally:
            browser.stop_discovery()
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
