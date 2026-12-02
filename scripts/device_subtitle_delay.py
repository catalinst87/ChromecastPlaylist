#!/usr/bin/env python3
"""M3.4 device run: subtitle delay by reload, and subtitle style changed live, on a Chromecast.

Product code end to end: ``SubtitleCache`` (external SRT to WebVTT), ``MediaServer``
``/sub/<token>/100.vtt``, ``subtitle_delay.reload_with_delay`` (M3.4.3: a new LOAD of the same
media at the current position, the shifted track under a new URL) and
``PyChromecastAdapter.set_text_style`` (no LOAD).
The clip is the M3.3 one (``device_subtitles.prepare``) with the ``CLIP`` variant: a large
``CLOCK <second>`` burned into the top of the picture, and a cue every 2 s reading
``SUB says S``, where ``S`` is the clip second the cue was written for.

  uv run python scripts/device_subtitle_delay.py --step          # find the device by mDNS
  uv run python scripts/device_subtitle_delay.py --step --device "Living room"
  uv run python scripts/device_subtitle_delay.py --host <device ip> --step
  uv run python scripts/device_subtitle_delay.py --prepare-only  # build + check, no device

Phases (``S`` on screen compared with the CLOCK on screen):

1. delay 0, default style: ``S`` = CLOCK.
2. delay +10000 ms (reload): ``S`` = CLOCK - 10 (text 10 s late). The track is fetched again
   (``fetches`` grows) and the position after the reload is about the one before (printed).
3. delay -4000 ms (reload): ``S`` = CLOCK + 4 (text early).
4. style: big yellow text with a drop shadow (``set_text_style``), delay unchanged.
5. style back to the default (white, black outline, normal size).

``--step`` waits for ``touch <work>/next`` after each phase (the gate file may hold the user's
answer, e.g. ``echo "late=yes" > <work>/next``). The device address is never printed. The last
line is a JSON summary.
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
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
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
from chromecastplaylist.core.server import MediaServer, SubtitleSource, content_type_for
from chromecastplaylist.core.subtitle_delay import reload_with_delay
from chromecastplaylist.core.subtitle_style import EdgeType, SubtitleStyle
from chromecastplaylist.core.subtitles import SubtitleCache, discover_external

TRACK = m33.EXT_ID
BIG_YELLOW = SubtitleStyle(1.8, "#FFFF00FF", EdgeType.DROP_SHADOW, "#000000FF")
# (name, delay ms or None, style or None, what the user should see)
PHASES: list[tuple[str, int | None, SubtitleStyle | None, str]] = [
    ("1 baseline", None, None, "the SUB number EQUAL to the CLOCK number (no delay)"),
    ("2 delay +10000", 10_000, None, "the SUB number 10 LOWER than the CLOCK (text 10 s late)"),
    ("3 delay -4000", -4_000, None, "the SUB number 4 HIGHER than the CLOCK (text 4 s early)"),
    (
        "4 style big yellow",
        None,
        BIG_YELLOW,
        "large YELLOW text with a drop shadow; the SUB number still 4 HIGHER than the CLOCK",
    ),
    (
        "5 style default",
        None,
        SubtitleStyle(),
        "normal white text with a black outline; the SUB number still 4 HIGHER than the CLOCK",
    ),
]
# the clip shows a large "CLOCK <second>" and every cue reads "SUB says <second it was written for>"
CLIP = m33.Variant(
    "M3.4 delay check: clip clock burned in, cues name their clip second",
    clock=True,
    cue_text="SUB says {start}",
)
COMPARE = (
    "Compare the CLOCK number at the top with the 'SUB says N' number at the bottom, a few "
    "times (the picture keeps playing; a new subtitle comes every 2 s and may lag the clock by 1)."
)


def _position(status: MediaStatus) -> float:
    """The device position now, from the last status (it keeps moving while playing)."""
    if status.state is not CastState.PLAYING:
        return status.current_time
    return status.current_time + (time.monotonic() - status.received_at) * status.playback_rate


class CountingServer(MediaServer):
    """Counts every device fetch of a track, also of the shifted copies the product registers."""

    def __init__(self, counts: dict[str, int], *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.counts = counts

    def add_subtitle(self, media_url: str, track_id: int, source: SubtitleSource) -> str:
        async def provide() -> Path:
            return source if isinstance(source, Path) else await source()

        return super().add_subtitle(
            media_url, track_id, m33._counted("external", self.counts, provide)
        )


async def run(
    host: str,
    work: Path,
    phase: float,
    *,
    port: int = 8009,
    step: bool = False,
    step_timeout: float = m33.STEP_TIMEOUT_S,
) -> dict[str, object]:
    seconds = m33.STEP_CLIP_SECONDS if step else int(phase * len(PHASES) + 30)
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

    server = CountingServer(counts, local_address_for([host]), allowed_ips=[host])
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
            title="M3.4 delay and style",
            tracks=(TextTrack(TRACK, url, "en", "External"),),
            active_track_ids=(TRACK,),
        )

        async def playing(since: int) -> int | None:
            """Wait for PLAYING in a new session, reported after ``statuses[since]``.

            Only statuses received after the LOAD count, and only for a session id not seen
            before it: an old session's PLAYING must not stand in for the new one.
            """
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
        for name, delay, style, expect in PHASES:
            before = counts["external"]
            position_before = None
            previous = session
            if delay is not None:
                await adapter.request_status()
                await asyncio.sleep(0.5)
                position_before = _position(statuses[-1])
                mark = len(statuses)
                current = await reload_with_delay(
                    server, adapter, cache, current, TRACK, source, delay, position_before
                )
                session = await playing(mark)
            if style is not None:
                await adapter.set_text_style(style)
            await asyncio.sleep(2.0)  # give the device time to fetch
            await adapter.request_status()
            await asyncio.sleep(0.5)
            last = statuses[-1]
            moved = (
                ""
                if position_before is None
                else f"position before the reload {position_before:.1f}s, after "
            )
            print(
                f"\nPHASE {name}: {moved}position {last.current_time:.1f}s, active "
                f"{list(last.active_track_ids)}, session "
                f"{'same' if last.media_session_id == previous else 'NEW (reload)'}, "
                f"track fetches {before} -> {counts['external']}\n"
                f"  USER: you should see {expect}. {COMPARE} The picture must go on "
                "from about the same point (no restart from 0).",
                flush=True,
            )
            observed.append(
                {
                    "phase": name,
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
    delays = [o for o in observed if "delay" in str(o["phase"])]
    others = [o for o in observed if o not in delays]
    return {
        "phases": observed,
        "vtt_fetches": counts["external"],
        "refetched_on_delay": all(int(str(o["fetches_during_phase"])) > 0 for o in delays),
        # the reload starts where it was: at most 1 s back, at most 10 s on (2.5 s of waiting)
        "position_kept": all(
            -1.0 <= float(str(o["position"])) - float(str(o["position_before"])) <= 10.0
            for o in delays
        ),
        "load_failures": len(failures),
        "track_stayed_active": all(o["active"] == [TRACK] for o in observed),
        "reload_on_delay_only": all(not o["same_session"] for o in delays)
        and all(o["same_session"] for o in others),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=os.environ.get("CHROMECAST_TEST_HOST"))
    parser.add_argument("--device", help="friendly name, when mDNS finds several devices")
    parser.add_argument("--work", type=Path, default=temp_dir() / "m34-device")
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
        video, ext = asyncio.run(m33.prepare(args.work, 30, variant=CLIP))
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
