#!/usr/bin/env python3
"""M11.30 follow-up spike: which text-track URLs does a Gen1 fetch, when, and what do held URLs do.

Own aiohttp server (not the product ``MediaServer``) so every request is logged: path, seconds
since the LOAD, ``Range``, status, when the answer went out, and when the device closed a held
request. Product ``PyChromecastAdapter`` sends the LOAD, ``set_active_tracks`` (EDIT_TRACKS_INFO)
and seeks, exactly as the app does. Cue text names its track (``HEAD 12`` / ``FULL 12``); the clip
burns ``CLOCK 12`` into the picture.

  uv run python scripts/device_track_fetch.py --prepare-only
  uv run python scripts/device_track_fetch.py [--device NAME] [--case eager ...]

Cases (``--case``, repeatable; default all, in this order):
  eager          HEAD active, FULL and OTHER inactive, no hold; then switch 101, 102, off, 101, 100.
  hold-active    HEAD active held 10 s, FULL inactive.
  hold-inactive  FULL inactive held 90 s and listed FIRST, HEAD active; seek at 45 s; switch to
                 FULL at 100 s.
  hold-many      HEAD active + 8 inactive FULL tracks held 200 s (more than a 6-connection pool);
                 seek at 40 s; switch to FULL0 at 215 s.
  remux-hold     hold-inactive on a REMUX-like stream: 200 chunked, no length, Range ignored.
  remux-control  REMUX-like stream, no hold (baseline start time for remux-hold).
  pool-seek      HEAD active + 6 inactive FULL tracks held 120 s; seek to 270 s at 10 s and back
                 to 30 s at 40 s (does a seek get a media connection while tracks are held?).

The device address is never printed or logged. Logs go to ``--logs`` (one file per case).
"""

import argparse
import asyncio
import contextlib
import json
import logging
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent))
from device_subtitles import CLOCK_FILTER, discover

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
from chromecastplaylist.core.net import DEFAULT_PORT_RANGE, local_address_for
from chromecastplaylist.core.paths import temp_dir

CLIP_S = 300
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*"}


@dataclass(frozen=True)
class Track:
    track_id: int
    label: str
    active: bool = False
    hold_s: float = 0.0


@dataclass(frozen=True)
class Case:
    tracks: tuple[Track, ...]
    duration_s: float
    switches: tuple[tuple[float, tuple[int, ...]], ...] = ()
    seeks: tuple[tuple[float, float], ...] = ()
    remux: bool = False


HOLD_INACTIVE = Case(
    (Track(101, "FULL", hold_s=90), Track(100, "HEAD", active=True)),
    130,
    switches=((100, (101,)),),
    seeks=((45, 120.0),),
)
CASES: dict[str, Case] = {
    "eager": Case(
        (Track(100, "HEAD", active=True), Track(101, "FULL"), Track(102, "OTHER")),
        75,
        switches=((20, (101,)), (30, (102,)), (40, ()), (50, (101,)), (60, (100,))),
    ),
    "hold-active": Case((Track(100, "HEAD", active=True, hold_s=10), Track(101, "FULL")), 40),
    "hold-inactive": HOLD_INACTIVE,
    "hold-many": Case(
        (
            Track(100, "HEAD", active=True),
            *(Track(101 + i, f"FULL{i}", hold_s=200) for i in range(8)),
        ),
        230,
        switches=((215, (101,)),),
        seeks=((40, 150.0),),
    ),
    "remux-hold": Case(HOLD_INACTIVE.tracks, 130, switches=HOLD_INACTIVE.switches, remux=True),
    "remux-control": Case((Track(100, "HEAD", active=True), Track(101, "FULL")), 45, remux=True),
    "pool-seek": Case(
        (
            Track(100, "HEAD", active=True),
            *(Track(101 + i, f"FULL{i}", hold_s=120) for i in range(6)),
        ),
        80,
        seeks=((10, 270.0), (40, 30.0)),
    ),
}


def vtt(label: str) -> str:
    def stamp(s: float) -> str:
        return f"{int(s // 60):02d}:{s % 60:06.3f}"

    cues = [f"{stamp(n)} --> {stamp(n + 1.8)}\n{label} {n}" for n in range(0, CLIP_S, 2)]
    return "WEBVTT\n\n" + "\n\n".join(cues) + "\n"


def prepare(work: Path) -> tuple[Path, Path]:
    """The DIRECT clip (H.264 high 4.0 + AAC, faststart) and its fragmented-MP4 copy."""
    work.mkdir(parents=True, exist_ok=True)
    direct, remux = work / "direct.mp4", work / "remux.mp4"
    if not direct.exists():
        subprocess.run(
            [
                FFMPEG,
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size=640x360:rate=25:duration={CLIP_S}",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={CLIP_S}",
                "-vf",
                CLOCK_FILTER,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-profile:v",
                "high",
                "-level",
                "4.0",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "50",
                "-threads",
                "2",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(direct),
            ],
            check=True,
        )
    if not remux.exists():
        subprocess.run(
            [
                FFMPEG,
                "-v",
                "error",
                "-y",
                "-i",
                str(direct),
                "-c",
                "copy",
                "-movflags",
                "frag_keyframe+empty_moov+default_base_moof",
                str(remux),
            ],
            check=True,
        )
    return direct, remux


@dataclass
class Recorder:
    t0: float = 0.0
    lines: list[str] = field(default_factory=list)
    requests: list[dict[str, object]] = field(default_factory=list)

    def now(self) -> float:
        return round(time.monotonic() - self.t0, 2)

    def log(self, text: str) -> None:
        line = f"{self.now():8.2f}  {text}"
        self.lines.append(line)
        print(line, flush=True)


def make_app(
    host: str, rec: Recorder, files: dict[str, Path], holds: dict[str, float]
) -> web.Application:
    @web.middleware
    async def logger(request: web.Request, handler):  # type: ignore[no-untyped-def]
        if request.remote != host:
            return web.Response(status=403)  # only the device; its address is never logged
        entry: dict[str, object] = {
            "path": request.path,
            "method": request.method,
            "range": request.headers.get("Range"),
            "start": rec.now(),
        }
        rec.requests.append(entry)
        request["entry"] = entry
        rec.log(f"REQ  {request.method} {request.path} range={entry['range']}")
        try:
            response = await handler(request)
        except (asyncio.CancelledError, ConnectionError) as error:
            entry["end"], entry["status"] = rec.now(), type(error).__name__
            rec.log(f"ABRT {request.path} {type(error).__name__}")
            raise
        entry["end"], entry["status"] = rec.now(), response.status
        rec.log(f"RESP {request.path} {response.status} after {entry['end'] - entry['start']:.2f}s")  # type: ignore[operator]
        return response

    async def track(request: web.Request) -> web.StreamResponse:
        name = f"{request.match_info['case']}/{request.match_info['name']}"
        hold, start = holds.get(name, 0.0), time.monotonic()
        while time.monotonic() - start < hold:
            transport = request.transport
            if transport is None or transport.is_closing():
                rec.log(f"GONE {request.path}: device closed the held request")
                return web.Response(status=499)
            await asyncio.sleep(0.25)
        return web.Response(
            text=files[name].read_text(encoding="utf-8"), content_type="text/vtt", headers=CORS
        )

    async def media(request: web.Request) -> web.StreamResponse:
        path = files[request.match_info["name"]]
        size, start, sent = path.stat().st_size, 0, 0
        headers = {**CORS, "Content-Type": "video/mp4"}
        if request.match_info["name"] == "direct.mp4":
            # DIRECT: single open/closed range, by hand so the log shows when the body ends
            if match := re.fullmatch(r"bytes=(\d+)-(\d*)", request.headers.get("Range", "")):
                start = int(match[1])
                end = int(match[2]) if match[2] else size - 1
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                status = 206
            else:
                end, status = size - 1, 200
            headers.update({"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)})
            response = web.StreamResponse(status=status, headers=headers)
            rate = 0.0
        else:
            # REMUX-like contract (product add_growing): 200, chunked, Range ignored, paced at 3x
            response = web.StreamResponse(headers=headers)
            response.enable_chunked_encoding()
            end, rate = size - 1, size / CLIP_S * 3
        await response.prepare(request)
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                while sent < end - start + 1 and (
                    chunk := handle.read(min(65536, end - start + 1 - sent))
                ):
                    await response.write(chunk)
                    sent += len(chunk)
                    if rate:
                        await asyncio.sleep(len(chunk) / rate)
            await response.write_eof()
        except ConnectionError:
            rec.log(
                f"BODY {request.path} closed by the device after {sent} of {end - start + 1} bytes"
            )
            raise
        rec.log(f"BODY {request.path} complete, {sent} bytes")
        return response

    async def options(request: web.Request) -> web.Response:
        return web.Response(headers=CORS)

    app = web.Application(middlewares=[logger])

    async def headers_sent(request: web.Request, response: web.StreamResponse) -> None:
        rec.log(f"HDRS {request.path} {response.status}")  # the real status (206 for ranges)
        if "entry" in request:
            request["entry"]["sent"] = response.status

    app.on_response_prepare.append(headers_sent)
    app.router.add_get("/m/{case}/{name}", media)
    app.router.add_get("/t/{case}/{name}", track)
    app.router.add_route("OPTIONS", "/{tail:.*}", options)
    return app


async def run_case(
    name: str,
    case: Case,
    adapter: PyChromecastAdapter,
    base: str,
    rec: Recorder,
    statuses: list[MediaStatus],
    failures: list[LoadFailure],
) -> dict[str, object]:
    media = "remux.mp4" if case.remux else "direct.mp4"
    tracks = tuple(
        TextTrack(t.track_id, f"{base}/t/{name}/{t.track_id}.vtt", "en", t.label)
        for t in case.tracks
    )
    active = tuple(t.track_id for t in case.tracks if t.active)
    rec.lines.clear()
    rec.requests.clear()
    statuses.clear()
    rec.t0 = time.monotonic()
    rec.log(
        f"CASE {name}: tracks {[(t.track_id, t.label, t.hold_s) for t in case.tracks]}"
        f" active {list(active)} media {media}"
    )
    await adapter.load(
        LoadRequest(
            f"{base}/m/{name}/{media}",
            "video/mp4",
            title=f"m1130 {name}",
            tracks=tracks,
            active_track_ids=active,
        )
    )
    rec.log("LOAD sent")
    events = sorted(
        [(t, "switch", ids) for t, ids in case.switches] + [(t, "seek", p) for t, p in case.seeks]
    )
    seen = 0
    while rec.now() < case.duration_s:
        if events and rec.now() >= events[0][0]:
            _, kind, arg = events.pop(0)
            rec.log(f"CMD  {kind} {arg}")
            try:
                if kind == "switch":
                    await adapter.set_active_tracks(arg)  # type: ignore[arg-type]
                else:
                    await adapter.seek(arg)  # type: ignore[arg-type]
                rec.log(f"CMD  {kind} done")
            except Exception as error:  # a timeout is a finding, not the end of the run
                rec.log(f"ERR  {kind} {type(error).__name__}")
        with contextlib.suppress(Exception):
            await adapter.request_status()
        await asyncio.sleep(1.0)
        for s in statuses[seen:]:
            rec.log(
                f"STAT {s.state} t={s.current_time:.1f} at={s.received_at - rec.t0:.2f}"
                f" session={s.media_session_id}"
                f" active={list(s.active_track_ids)}"
            )
        seen = len(statuses)
    playing = [s for s in statuses if s.state is CastState.PLAYING]
    first_play = round(playing[0].received_at - rec.t0, 2) if playing else None
    after = statuses[statuses.index(playing[0]) :] if playing else []
    track_fetches = {
        p: [(r["start"], r.get("end"), r.get("status")) for r in rec.requests if r["path"] == p]
        for p in {str(r["path"]) for r in rec.requests if "/t/" in str(r["path"])}
    }
    return {
        "case": name,
        "first_playing_s": first_play,
        "states_after_first_playing": sorted({str(s.state) for s in after}),
        "sessions": sorted(
            {s.media_session_id for s in statuses if s.media_session_id is not None}
        ),
        "track_fetches": dict(sorted(track_fetches.items())),
        "media_requests": [
            (r["start"], r["range"], r.get("sent"), r.get("end"))
            for r in rec.requests
            if "/m/" in str(r["path"])
        ],
        "load_failures": len(failures),
    }


async def run(
    host: str, port: int, work: Path, logs: Path, names: list[str]
) -> list[dict[str, object]]:
    direct, remux = prepare(work)
    files: dict[str, Path] = {"direct.mp4": direct, "remux.mp4": remux}
    holds: dict[str, float] = {}
    for name, case in CASES.items():
        for t in case.tracks:
            f = work / f"{t.label}.vtt"
            f.write_text(vtt(t.label), encoding="utf-8")
            files[f"{name}/{t.track_id}.vtt"] = f
    rec = Recorder()
    statuses: list[MediaStatus] = []
    failures: list[LoadFailure] = []

    def listen(event: CastEvent) -> None:
        if isinstance(event, MediaStatus):
            statuses.append(event)
        elif isinstance(event, LoadFailure):
            failures.append(event)

    runner = web.AppRunner(make_app(host, rec, files, holds))
    await runner.setup()
    bind = local_address_for([host])
    site = web.TCPSite(runner, bind, DEFAULT_PORT_RANGE.first)  # the port the firewall allows
    await site.start()
    base = f"http://{bind}:{runner.addresses[0][1]}"
    adapter = PyChromecastAdapter()
    adapter.set_listener(listen)
    results = []
    try:
        await adapter.connect(DeviceInfo(str(uuid.uuid4()), "Test device", host, port))
        for name in names:
            case = CASES[name]
            holds.clear()
            holds.update({f"{name}/{t.track_id}.vtt": t.hold_s for t in case.tracks})
            summary = await run_case(name, case, adapter, base, rec, statuses, failures)
            with contextlib.suppress(Exception):
                await adapter.stop()
            rec.log(f"SUMMARY {json.dumps(summary)}")
            (logs / f"m1130_{name}.log").write_text("\n".join(rec.lines) + "\n", encoding="utf-8")
            results.append(summary)
            await asyncio.sleep(3)
    finally:
        with contextlib.suppress(Exception):
            await adapter.stop()
        await adapter.disconnect()
        await runner.cleanup()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--device", help="friendly name, when mDNS finds several devices")
    parser.add_argument("--case", action="append", choices=list(CASES))
    parser.add_argument("--work", type=Path, default=temp_dir() / "m1130-device")
    parser.add_argument("--logs", type=Path, default=Path("docs/spikes/logs"))
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    if shutil.which("ffmpeg") is None:
        print("ffmpeg is not installed", file=sys.stderr)
        return 2
    if vtt("X").count("-->") != CLIP_S // 2 or "X 298" not in vtt("X"):  # self-check
        raise SystemExit("vtt() is broken")
    if args.prepare_only:
        print(json.dumps({"files": [p.name for p in prepare(args.work)], "ok": True}))
        return 0
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("pychromecast").setLevel(logging.WARNING)  # its INFO lines name the host
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)  # access lines carry the IP
    logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)  # aborts are logged as ABRT
    args.logs.mkdir(parents=True, exist_ok=True)
    info, browser = discover(args.device)
    try:
        print(f"found device {info.friendly_name!r}", flush=True)
        results = asyncio.run(
            run(info.host, int(info.port), args.work, args.logs, args.case or list(CASES))
        )
    finally:
        browser.stop_discovery()
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
