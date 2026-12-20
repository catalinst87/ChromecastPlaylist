"""Command-line entry point: ``devices``, ``probe``, ``plan``, ``cast`` (M1.8), ``play`` and
``serve`` (M4.5), ``profile-device`` (M9.6).

The commands are thin: they call the core (probe, decision engine, remux, media server, cast
adapter) and print the result. Everything that touches the network, the terminal or ffmpeg comes
through :class:`Services`, so the tests run the same code with fakes. Messages for errors come from
the shared table keyed by the stable error code (``core.errors.user_text``); raw exception
text is never printed.

``play`` and ``serve`` run the :class:`~chromecastplaylist.core.service.CoreService`: ``play`` only
sends commands and prints what the events say (architecture rule 2); ``serve`` runs the core
until SIGINT or SIGTERM with the web interface attached (M7.16): ``serve --web [--pin DIGITS]``
turns it on and prints its address (and a PIN made in this run).

Exit codes: 0 ok, 1 other error, 2 usage, 3 no (or no unique) device, 4 bad file, 5 ffmpeg missing
or unusable, 6 the file needs transcoding (not available yet) or cannot be played at all, 7 cast
or network failure, 130 interrupted (Ctrl-C), 143 terminated (SIGTERM to ``play``).
"""

import argparse
import asyncio
import contextlib
import logging
import os
import re
import signal
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from chromecastplaylist import __version__
from chromecastplaylist.core import decision, device_profile, paths, profile_probe
from chromecastplaylist.core.cast_adapter import (
    CastAdapter,
    CastEvent,
    CastState,
    ConnectionEvent,
    ConnectionState,
    DeviceDiscovery,
    IdleReason,
    LoadFailure,
    LoadRequest,
    MediaStatus,
    PyChromecastAdapter,
    PyChromecastDiscovery,
    ReceiverStatus,
)
from chromecastplaylist.core.commands import (
    Command,
    LoadFiles,
    Next,
    Pause,
    Play,
    Previous,
    Seek,
    SelectDevice,
    Stop,
    UpdateSettings,
)
from chromecastplaylist.core.device_manager import (
    Device,
    DeviceEvent,
    DeviceEventKind,
    DeviceManager,
)
from chromecastplaylist.core.devices import profile_by_id, set_user_profiles
from chromecastplaylist.core.errors import (
    CastError,
    CastPlaybackError,
    CastTakenOverError,
    ChromecastPlaylistError,
    ConfigError,
    DeviceLostError,
    FfmpegError,
    ManualHostError,
    MediaNotFoundError,
    MediaReadError,
    NetworkError,
    PlanError,
    ProbeError,
    UnknownProfileError,
    WebPinInvalidError,
    user_text,
)
from chromecastplaylist.core.events import (
    ErrorOccurred,
    Event,
    PlanChanged,
    PlayerState,
    QueueChanged,
    Snapshot,
    StateChanged,
)
from chromecastplaylist.core.ffmpeg import FfmpegTools, find_configured_tools
from chromecastplaylist.core.logging import setup_logging
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.core.models import MediaInfo, PlayMode, PlayPlan
from chromecastplaylist.core.net import DEFAULT_PORT_RANGE, local_address_for, web_url
from chromecastplaylist.core.probe import probe
from chromecastplaylist.core.reasons import explain_reasons
from chromecastplaylist.core.server import MediaServer, content_type_for
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import check_pin, load_settings, settings_path
from chromecastplaylist.core.tempconfig import apply_temp_settings
from chromecastplaylist.core.transcode import planned_audio_codec, remux
from chromecastplaylist.web.server import WebListener

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NO_DEVICE = 3
EXIT_BAD_FILE = 4
EXIT_NO_FFMPEG = 5
EXIT_NOT_PLAYABLE = 6
EXIT_CAST = 7
EXIT_INTERRUPTED = 130
EXIT_TERMINATED = 143  # 128 + SIGTERM

DEVICES_WAIT_S = 5.0
FIND_WAIT_S = 10.0
LOAD_WAIT_S = 30.0
CLEANUP_WAIT_S = 5.0
FLUSH_WAIT_S = 10.0  # the Stop sent at the end of `play` (device STOP: 5 s at most, then cleanup)
IDLE_GRACE_S = 1.0  # after an idle state, how long an error that explains it may take to arrive
POLL_S = 0.1
SEEK_STEP_S = 10.0

# What a key press (or an escape sequence from the terminal) means in `cast`.
_KEYS = {
    " ": "toggle",
    "p": "toggle",
    "\x1b[D": "back",
    "j": "back",
    "\x1b[C": "forward",
    "l": "forward",
    "n": "next",
    "b": "previous",
    "q": "quit",
}
KEY_HELP = "Keys: space pause/resume, left/right (or j/l) seek 10 s, n/b next/previous file, q quit"


def _error_classes(base: type[ChromecastPlaylistError]) -> dict[str, type[ChromecastPlaylistError]]:
    found = {base.code: base}
    for sub in base.__subclasses__():
        found |= _error_classes(sub)
    return found


_ERROR_CLASSES = _error_classes(ChromecastPlaylistError)  # stable code -> class


def _exit_code(kind: type[ChromecastPlaylistError]) -> int:
    if issubclass(kind, FfmpegError):
        return EXIT_NO_FFMPEG
    if issubclass(kind, MediaNotFoundError | MediaReadError | ProbeError):
        return EXIT_BAD_FILE
    if issubclass(kind, PlanError):
        return EXIT_NOT_PLAYABLE
    if issubclass(kind, ManualHostError | UnknownProfileError | ConfigError):
        return EXIT_USAGE
    if issubclass(kind, CastError | NetworkError):
        return EXIT_CAST
    return EXIT_ERROR


class _Fail(Exception):
    """A failure that ends the command: print ``message`` and exit with ``exit_code``."""

    def __init__(self, exit_code: int, message: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.message = message


def _failure(exc: ChromecastPlaylistError) -> _Fail:
    """Map a core error to an exit code and a message that carries no path or address."""
    if isinstance(exc, FfmpegError):
        return _Fail(EXIT_NO_FFMPEG, str(exc))
    text = user_text(exc.code, exc.detail)
    if isinstance(exc, ManualHostError):  # the shared text cannot name the command-line option
        text = f"--host: {text}"
    return _Fail(_exit_code(type(exc)), f"{text} ({exc.code})")


def _code_failure(code: str, detail: str | None = None) -> _Fail:
    """An error the core reported only by its code (``ErrorOccurred``)."""
    kind = _ERROR_CLASSES.get(code, ChromecastPlaylistError)
    return _Fail(_exit_code(kind), f"{user_text(code, detail)} ({code})")


# --------------------------------------------------------------------------------------
# Services (what the tests replace)
# --------------------------------------------------------------------------------------


def _default_server(device: Device) -> MediaServer:
    local_ip = local_address_for([device.info.host])
    return MediaServer(local_ip, allowed_ips=[device.info.host])


try:
    import termios

    _TTY_ERRORS: tuple[type[Exception], ...] = (OSError, termios.error)  # not an OSError subclass
except ImportError:  # Windows
    _TTY_ERRORS = (OSError,)


async def _terminal_keys() -> AsyncIterator[str]:
    """Raw key presses from a terminal; yields nothing (and never ends) without one."""
    if os.name != "posix" or not sys.stdin.isatty():
        await asyncio.Event().wait()
        return
    import termios
    import tty

    fd = sys.stdin.fileno()
    loop = asyncio.get_running_loop()
    chunks: asyncio.Queue[bytes] = asyncio.Queue()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)  # ISIG stays on, so Ctrl-C still works
    loop.add_reader(fd, lambda: chunks.put_nowait(os.read(fd, 8)))
    print(KEY_HELP)
    try:
        while data := await chunks.get():
            yield data.decode("utf-8", "ignore")
    finally:
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


async def configured_tools() -> FfmpegTools:
    """ffmpeg/ffprobe from the ``ffmpeg_path`` of the settings file, found the way the desktop
    app finds them (BF11.2: a deleted configured file falls back to the PATH)."""

    def find() -> FfmpegTools:
        return find_configured_tools(load_settings(settings_path()).settings.ffmpeg_path)

    return await asyncio.to_thread(find)


@dataclass(frozen=True, slots=True)
class Services:
    discovery: Callable[[], DeviceDiscovery] = PyChromecastDiscovery
    adapter: Callable[[], CastAdapter] = PyChromecastAdapter
    tools: Callable[[], Awaitable[FfmpegTools]] = configured_tools
    server: Callable[[Device], MediaServer] = _default_server
    keys: Callable[[], AsyncIterator[str]] = _terminal_keys
    firmware: profile_probe.FirmwareReader = profile_probe.fetch_firmware


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _safe(text: object) -> str:
    """``text`` with control characters (so ANSI escapes) replaced, for names we print."""
    return _CONTROL.sub("?", str(text))


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def _size(count: int) -> str:
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{count} B"  # unreachable


def _tags(*items: object) -> str:
    return " ".join(_safe(item) for item in items if item not in (None, "", False))


def format_info(info: MediaInfo) -> str:
    """The text ``probe`` prints (file name only, no directory)."""
    lines = [
        f"File:      {_safe(info.path.name)}",
        f"Container: {info.container} ({info.format_name}), {_size(info.size)}, "
        f"{_clock(info.duration)}",
    ]
    for v in info.video:
        fps = f"{v.fps:g} fps" if v.fps else None
        lines.append(
            "Video:     "
            + _tags(
                f"#{v.index}",
                v.codec,
                v.profile,
                f"{v.width}x{v.height}",
                fps,
                f"{v.bit_depth}-bit",
                v.pix_fmt,
                "interlaced" if v.interlaced else None,
                v.hdr if v.hdr != "none" else None,
            )
        )
    for a in info.audio:
        rate = f"{a.sample_rate} Hz" if a.sample_rate else None
        lines.append(
            "Audio:     "
            + _tags(f"#{a.index}", a.codec, f"{a.channels}ch", rate, a.language, a.title)
        )
    for s in info.subtitles:
        kind = "text" if s.is_text else "bitmap"
        lines.append("Subtitle:  " + _tags(f"#{s.index}", s.codec, kind, s.language, s.title))
    return "\n".join(lines)


def format_plan(plan: PlayPlan, device: Device | None = None, profile_id: str | None = None) -> str:
    """The text ``plan`` prints: the mode, the streams and one sentence per reason."""
    lines = []
    if device is not None:
        lines.append(f"Device:    {_safe(device.name)} (profile {device.profile.id})")
    elif profile_id is not None:
        lines.append(f"Profile:   {profile_id}")
    lines.append(f"Mode:      {plan.mode.value}, container {plan.container}")
    if plan.video_index is not None:
        lines.append(f"Video:     stream #{plan.video_index}, {plan.video_codec}")
    if plan.audio_index is not None:
        lines.append(f"Audio:     stream #{plan.audio_index}, {plan.audio_codec}")
    lines.append("Why:")
    lines.extend(f"  - {text}" for text in explain_reasons(plan.reasons))
    return "\n".join(lines)


def _device_line(device: Device) -> str:
    info = device.info
    name, model = _safe(info.name), _safe(info.model or "-")
    return f"{name:<28} {model:<20} {info.host}:{info.port}  {device.profile.id}"


# --------------------------------------------------------------------------------------
# Devices
# --------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _discovering(
    services: Services, hosts: Sequence[str], listener: Callable[[DeviceEvent], None] | None = None
) -> AsyncIterator[DeviceManager]:
    manager = DeviceManager(services.discovery(), manual_hosts=hosts)
    await manager.start(listener)
    try:
        yield manager
    finally:
        await manager.stop()


class _Named(Protocol):
    @property
    def name(self) -> str: ...


def _matches[T: _Named](devices: Sequence[T], name: str) -> list[T]:
    """Devices named ``name`` (ignoring case); if none, those whose name contains it."""
    wanted = name.casefold().strip()
    exact = [d for d in devices if d.name.casefold() == wanted]
    return exact or [d for d in devices if wanted and wanted in d.name.casefold()]


async def _find_device[T: _Named](devices: Callable[[], Sequence[T]], name: str, wait: float) -> T:
    found: list[T] = []
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(wait):
            while True:
                found = _matches(devices(), name)
                if len(found) == 1:
                    return found[0]
                await asyncio.sleep(POLL_S)
    if found:
        names = ", ".join(sorted(_safe(d.name) for d in found))
        raise _Fail(EXIT_NO_DEVICE, f"More than one device matches that name: {names}.")
    raise _Fail(
        EXIT_NO_DEVICE,
        f"No device named {name!r} was found. Run 'chromecastplaylist devices' to list them, "
        "or pass --host IP if discovery does not see it.",
    )


async def _cmd_devices(args: argparse.Namespace, services: Services) -> int:
    def show(event: DeviceEvent) -> None:
        if event.kind is DeviceEventKind.ADDED:
            print(_device_line(event.device), flush=True)

    async with _discovering(services, args.host, show) as manager:
        await asyncio.sleep(args.timeout)
        count = len(manager.devices)
    if count == 0:
        raise _Fail(
            EXIT_NO_DEVICE, "No devices found. Check the network, or pass --host IP to look there."
        )
    return EXIT_OK


# --------------------------------------------------------------------------------------
# probe, plan
# --------------------------------------------------------------------------------------


async def _probe_file(path: Path, services: Services) -> tuple[FfmpegTools, MediaInfo]:
    tools = await services.tools()
    return tools, await probe(path, ffprobe=tools.ffprobe)


async def _cmd_probe(args: argparse.Namespace, services: Services) -> int:
    _, info = await _probe_file(args.file, services)
    print(format_info(info))
    return EXIT_OK


async def _cmd_plan(args: argparse.Namespace, services: Services) -> int:
    _, info = await _probe_file(args.file, services)
    if args.profile is not None:
        profile = profile_by_id(args.profile)
        print(format_plan(decision.plan(info, profile), profile_id=profile.id))
        return EXIT_OK
    async with _discovering(services, args.host) as manager:
        device = await _find_device(lambda: manager.devices, args.device, args.timeout)
    print(format_plan(decision.plan(info, device.profile), device))
    return EXIT_OK


# --------------------------------------------------------------------------------------
# cast
# --------------------------------------------------------------------------------------


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("could not delete temporary file %s", path.name)


async def _quietly(work: Awaitable[object]) -> None:
    """Best-effort cleanup call: a device that does not answer must not hide the real result."""
    try:
        await asyncio.wait_for(work, CLEANUP_WAIT_S)
    except (ChromecastPlaylistError, TimeoutError, OSError):
        log.debug("cleanup call failed", exc_info=True)


def _position(status: MediaStatus | None) -> float:
    if status is None:
        return 0.0
    if status.state is CastState.PLAYING:
        return status.current_time + (time.monotonic() - status.received_at) * status.playback_rate
    return status.current_time


async def _key_action(
    action: str, adapter: CastAdapter, status: MediaStatus | None, duration: float | None
) -> bool:
    """Run one key action; True means quit. A refused command is reported, not fatal."""
    try:
        match action:
            case "toggle":
                if status is not None and status.state is CastState.PAUSED:
                    await adapter.play()
                else:
                    await adapter.pause()
            case "back" | "forward":
                step = SEEK_STEP_S if action == "forward" else -SEEK_STEP_S
                target = max(0.0, _position(status) + step)
                limit = (status.duration if status else None) or duration
                if limit is not None:
                    target = min(target, limit)
                await adapter.seek(target)
            case "quit":
                await adapter.stop()
                return True
    except ChromecastPlaylistError as exc:
        print(f"{_failure(exc).message}", file=sys.stderr)
    return False


async def _watch(
    adapter: CastAdapter,
    queue: "asyncio.Queue[CastEvent | str]",
    *,
    load_wait: float,
    port: int | None,
    duration: float | None,
) -> int:
    """Follow the device and the keys until the media ends, the user quits or something fails."""
    started = False
    state: CastState | None = None
    status: MediaStatus | None = None
    deadline = time.monotonic() + load_wait
    while True:
        wait = None if started else max(0.0, deadline - time.monotonic())
        try:
            item = await asyncio.wait_for(queue.get(), wait)
        except TimeoutError:
            raise _Fail(
                EXIT_CAST,
                f"The device did not start playing within {load_wait:g} s. Check that the firewall "
                f"allows incoming connections from the device to port {port}.",
            ) from None
        match item:
            case str():
                if await _key_action(item, adapter, status, duration):
                    print("Stopped.")
                    return EXIT_OK
            case MediaStatus():
                if item.state in (CastState.BUFFERING, CastState.PLAYING, CastState.PAUSED):
                    started, status = True, item
                    if item.state is not state:
                        state = item.state
                        print(f"{item.state.value.capitalize()}.", flush=True)
                elif item.state is CastState.IDLE and started:
                    if item.idle_reason is IdleReason.ERROR:
                        raise _Fail(EXIT_CAST, "The device stopped with a playback error.")
                    print("Finished." if item.idle_reason is IdleReason.FINISHED else "Stopped.")
                    return EXIT_OK
            case LoadFailure():
                raise _Fail(EXIT_CAST, f"{user_text(CastPlaybackError.code)} ({item.meaning})")
            case ConnectionEvent():
                if item.state is ConnectionState.FAILED:
                    raise _Fail(EXIT_CAST, "Lost the connection to the device.")
                if item.state is ConnectionState.LOST:
                    print("Connection lost; waiting for it to come back.", file=sys.stderr)
                elif item.state is ConnectionState.CONNECTED and started:
                    print("Reconnected.", file=sys.stderr)
            case ReceiverStatus():
                if started and not item.is_ours:
                    print("Another app took over the device.")
                    return EXIT_OK


async def _play(
    device: Device,
    served: Path,
    plan: PlayPlan,
    info: MediaInfo,
    args: argparse.Namespace,
    services: Services,
) -> int:
    server = services.server(device)
    adapter = services.adapter()
    queue: asyncio.Queue[CastEvent | str] = asyncio.Queue()
    content_type = content_type_for(plan.container, has_video=plan.video_index is not None)
    keys: asyncio.Task[None] | None = None
    try:
        port = await server.start()
        keys = asyncio.create_task(_pump_keys(services.keys(), queue.put_nowait))
        url = server.add(served, content_type)
        adapter.set_listener(queue.put_nowait)
        await adapter.connect(device.info)
        try:
            print(f"Casting {_safe(info.path.name)} to {_safe(device.name)}.", flush=True)
            await adapter.load(
                LoadRequest(url=url, content_type=content_type, title=info.path.name)
            )
            return await _watch(
                adapter, queue, load_wait=args.load_timeout, port=port, duration=info.duration
            )
        except BaseException:
            await _quietly(adapter.stop())
            raise
        finally:
            await _quietly(adapter.disconnect())
    finally:
        try:
            if keys is not None:
                keys.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keys
        finally:  # whatever the key task raised, the server must stop
            await server.stop()


async def _pump_keys(keys: AsyncIterator[str], put: Callable[[str], object]) -> None:
    try:
        async for chunk in keys:
            action = _KEYS.get(chunk)
            if action is not None:
                put(action)
    except _TTY_ERRORS:  # the tty went away: keep casting without keys
        print("Keyboard input stopped; the cast continues without keys.", file=sys.stderr)


async def _cmd_cast(args: argparse.Namespace, services: Services) -> int:
    tools, info = await _probe_file(args.file, services)
    async with _discovering(services, args.host) as manager:
        device = await _find_device(lambda: manager.devices, args.device, args.timeout)
    plan = decision.plan(info, device.profile)
    print(format_plan(plan, device), flush=True)
    if plan.mode not in (PlayMode.DIRECT, PlayMode.REMUX):
        raise _Fail(
            EXIT_NOT_PLAYABLE,
            f"This file needs transcoding ({plan.mode.value}), which this command does not do yet.",
        )
    if plan.mode is PlayMode.DIRECT:
        return await _play(device, args.file, plan, info, args, services)
    print("Remuxing ...", flush=True)
    output = await remux(
        args.file,
        plan,
        ffmpeg=tools.ffmpeg,
        audio_source_codec=planned_audio_codec(info, plan),
    )
    try:
        return await _play(device, output, plan, info, args, services)
    finally:
        await asyncio.shield(asyncio.get_running_loop().run_in_executor(None, _remove, output))


# --------------------------------------------------------------------------------------
# play, serve (the core service)
# --------------------------------------------------------------------------------------

_SHOWN = frozenset({PlayerState.BUFFERING, PlayerState.PLAYING, PlayerState.PAUSED})
# An error in these states does not end the item (a refused key); one after them does.
_ACTIVE = _SHOWN | {PlayerState.LOADING, PlayerState.CONNECTING}
_REFUSALS = frozenset({"nothing_loaded", "invalid_data"})  # a key the core refused; ends nothing


def _core(
    services: Services,
    hosts: Sequence[str],
    tools: Callable[[], Awaitable[FfmpegTools]] | None = None,
    *,
    web: bool = False,
) -> CoreService:
    listener = WebListener() if web else None  # the core makes it first: its core is set below
    deps = CoreDeps(
        discovery=services.discovery,
        adapter=services.adapter,
        tools=tools or services.tools,
        server=services.server,
        web=None if listener is None else (lambda: listener),
        durations=web,  # rows of a web remote show durations before the first play (M7.23.4)
        thumbnails=web,  # seek previews for the web remote (M8.2)
        prefetch_subtitles=web,
    )
    service = CoreService(deps, settings_file=settings_path(), manual_hosts=hosts)
    if listener is not None:
        listener.core = service
    return service


class _PlaySession:
    """What ``play`` prints and decides, from the core's events alone (rule 2)."""

    def __init__(self, service: CoreService, load_wait: float) -> None:
        self.service = service
        self.load_wait = load_wait
        self.snap = Snapshot()
        self.started = False  # the current item reached loading (so an idle state ends it)
        self.load_deadline: float | None = None  # still loading then: the device never started
        self.idle_deadline: float | None = None  # no error explained the idle state by then
        self.shown_item: str | None = None
        self.shown_plan: PlayPlan | None = None
        self.exit = EXIT_OK  # the last failed item's exit code

    async def run(self, queue: "asyncio.Queue[Event | str]") -> int:
        while True:
            deadlines = [d for d in (self.load_deadline, self.idle_deadline) if d is not None]
            wait = max(0.0, min(deadlines) - time.monotonic()) if deadlines else None
            result: int | None
            try:
                item = await asyncio.wait_for(queue.get(), wait)
            except TimeoutError:
                result = self._timed_out()
            else:
                result = self._key(item) if isinstance(item, str) else self._event(item)
            if result is not None:
                return result

    def _send(self, command: Command) -> None:
        self.service.dispatch(command)

    def _timed_out(self) -> int:
        if self.load_deadline is not None and time.monotonic() >= self.load_deadline:
            raise _Fail(
                EXIT_CAST,
                f"The device did not start playing within {self.load_wait:g} s. Check that the "
                "firewall allows incoming connections from the device to the media server port "
                f"({DEFAULT_PORT_RANGE.first} by default).",
            )
        # shortcut: a fixed grace; an error queued behind a slow command can come later
        print("Stopped.")  # ended on the device with no error: TV remote, interrupted
        return self.exit

    def _key(self, action: str) -> int | None:
        state = self.snap.state
        match action:
            case "toggle":
                if state is PlayerState.PAUSED:
                    self._send(Play())
                elif state in (PlayerState.BUFFERING, PlayerState.PLAYING):
                    self._send(Pause())
            case "back" | "forward":
                step = SEEK_STEP_S if action == "forward" else -SEEK_STEP_S
                position = self.service.snapshot().progress.position  # interpolated by the core
                self._send(Seek(max(0.0, position + step)))  # the core clamps to the duration
            case "next":
                self._send(Next())
            case "previous":
                self._send(Previous())
            case "quit":
                print("Stopped.")
                return self.exit
        return None

    def _event(self, event: Event) -> int | None:
        before = self.snap.state
        self.snap = event if isinstance(event, Snapshot) else self.snap.apply(event)
        match event:
            case QueueChanged(queue=queue) if queue.current_item_id != self.shown_item:
                self.shown_item = queue.current_item_id
                self.shown_plan = None
                ids = [e.item_id for e in queue.entries]
                if self.shown_item in ids:
                    index = ids.index(self.shown_item)
                    title = _safe(queue.entries[index].title)
                    print(f"File {index + 1} of {len(ids)}: {title}", flush=True)
            # a seek restart sends the same plan with a new ffmpeg command: print it once
            case PlanChanged(plan=info) if info is not None and info.plan != self.shown_plan:
                self.shown_plan = info.plan
                print(format_plan(info.plan), flush=True)
            case StateChanged(state=state):
                return self._state(before, state)
            case ErrorOccurred(code=code, skipped=skipped, detail=detail):
                return self._error(code, skipped, detail)
        return None

    def _state(self, before: PlayerState, state: PlayerState) -> int | None:
        now = time.monotonic()
        self.load_deadline = now + self.load_wait if state is PlayerState.LOADING else None
        if state in _ACTIVE:
            self.idle_deadline = None
        if state is PlayerState.CONNECTING and self.started:
            print("Connection lost; reconnecting.", file=sys.stderr, flush=True)
        elif state in _SHOWN:
            if before is PlayerState.CONNECTING and self.started:
                print("Reconnected.", file=sys.stderr, flush=True)
            print(f"{state.value.capitalize()}.", flush=True)
        if state in _SHOWN or state is PlayerState.LOADING:
            self.started = True
        elif state is PlayerState.FINISHED and self.started:
            self.started = False
            print("Finished.", flush=True)
            return None if self._has_next() else self.exit  # the core advances by itself
        elif state in (PlayerState.IDLE, PlayerState.DISCONNECTED) and self.started:
            self.started = False
            self.idle_deadline = now + IDLE_GRACE_S  # an error may follow and explain it
        return None

    def _error(self, code: str, skipped: bool = False, detail: str | None = None) -> int | None:
        failure = _code_failure(code, detail)
        if code == CastTakenOverError.code:  # not ours to stop: end quietly, like `cast`
            print(failure.message, flush=True)
            return self.exit
        if code == DeviceLostError.code:
            raise failure
        if code in _REFUSALS or self.snap.state in _ACTIVE:
            print(failure.message, file=sys.stderr, flush=True)
            return None
        self.started, self.idle_deadline = False, None
        if failure.exit_code == EXIT_CAST and code != CastPlaybackError.code:
            raise failure  # the device, not the file: no other file can play either
        print(failure.message, file=sys.stderr, flush=True)
        self.exit = failure.exit_code
        return None if skipped else self._advance()  # skipped: the core went on by itself

    def _advance(self) -> int | None:
        """The current item failed: play the next one (the core advances only on a finish)."""
        if self._has_next():
            self._send(Next())
            return None
        return self.exit

    def _has_next(self) -> bool:
        queue = self.snap.queue
        ids = [e.item_id for e in queue.entries]
        current = queue.current_item_id
        return current in ids and ids.index(current) + 1 < len(ids)


async def _cmd_play(args: argparse.Namespace, services: Services) -> int:
    found = await services.tools()  # a missing ffmpeg fails before any device work

    async def tools() -> FfmpegTools:
        return found

    service = _core(services, args.host, tools)
    queue: asyncio.Queue[Event | str] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def on_event(event: Event) -> None:  # core thread: hand over to this loop
        post_to_loop(loop, queue.put_nowait, event)

    keys: asyncio.Task[None] | None = None
    task = asyncio.current_task()
    terminated = False

    def on_term() -> None:  # SIGTERM ends the session like Ctrl-C: the finally below runs
        nonlocal terminated
        # a Ctrl-C already cancelling us ends the session; a 2nd cancel would turn its
        # KeyboardInterrupt (exit 130) into a raw CancelledError out of asyncio.run
        if not terminated and task is not None and not task.cancelling():
            terminated = True
            task.cancel()

    with contextlib.suppress(NotImplementedError):  # Windows: no SIGTERM handler
        loop.add_signal_handler(signal.SIGTERM, on_term)
    try:
        await asyncio.to_thread(service.start)
        service.subscribe(on_event)
        device = await _find_device(
            lambda: service.snapshot().devices.available, args.device, args.timeout
        )
        print(f"Casting to {_safe(device.name)}.", flush=True)
        service.dispatch(SelectDevice(device.uuid))
        service.dispatch(LoadFiles(tuple(args.files)))
        keys = asyncio.create_task(_pump_keys(services.keys(), queue.put_nowait))
        return await _PlaySession(service, args.load_timeout).run(queue)
    except asyncio.CancelledError:
        if not terminated or task is None:
            raise
        while task.uncancel() > 0:  # a Ctrl-C with the SIGTERM cancelled us twice: clear both
            pass
        print("Terminated.", file=sys.stderr)
        return EXIT_TERMINATED
    finally:
        try:
            if keys is not None:
                keys.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keys
        finally:
            # q, Ctrl-C, SIGTERM or an error: stop our cast (the core sends no STOP when it is
            # not ours), and let the Stop run before the shutdown cancels the command worker
            service.dispatch(Stop())
            service.flush(FLUSH_WAIT_S)
            service.shutdown()
            with contextlib.suppress(NotImplementedError):  # a 2nd SIGTERM above is ignored
                loop.remove_signal_handler(signal.SIGTERM)


async def _turn_web_on(service: CoreService, pin: str | None) -> None:
    """``UpdateSettings(web_interface_enabled=True)`` (and the PIN), saved like the desktop
    toggle; waits until the core has run it. Raises ``_Fail`` when the listener does not run."""
    loop = asyncio.get_running_loop()
    codes: list[str] = []

    def on_event(event: Event) -> None:  # core thread: hand over to this loop
        if isinstance(event, ErrorOccurred):
            loop.call_soon_threadsafe(codes.append, event.code)

    unsubscribe = service.subscribe(on_event)
    try:
        service.dispatch(UpdateSettings(web_interface_enabled=True, web_pin=pin))
        # flush, not dispatch(done=): done runs before the command's error is emitted
        await asyncio.to_thread(service.flush)
    finally:
        unsubscribe()
    if service.web_address() is None:
        raise _code_failure(codes[-1] if codes else "web_listen_failed")


async def _cmd_serve(args: argparse.Namespace, services: Services) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # Windows: Ctrl-C still interrupts
            loop.add_signal_handler(number, stop.set)
    service = _core(services, args.host, web=True)
    had_pin = bool(service.web_pin())
    try:
        await asyncio.to_thread(service.start)
        if args.web:
            await _turn_web_on(service, args.pin)
        address = service.web_address()
        if address is not None:
            print(f"Web interface: {web_url(*address)}", flush=True)
            if not had_pin and args.pin is None:  # made this run: no other way to learn it
                print(f"PIN: {service.web_pin()}", flush=True)
        print("Running without a window. Press Ctrl-C to stop.", flush=True)
        await stop.wait()
    finally:
        service.shutdown()
    print("Stopped.")
    return EXIT_OK


# --------------------------------------------------------------------------------------
# profile-device (M9.6)
# --------------------------------------------------------------------------------------

_YES, _NO = frozenset({"y", "yes"}), frozenset({"n", "no"})


def parse_answer(text: str) -> bool | None:
    """y/yes -> True, n/no -> False, anything else (s, empty) -> None (not sure)."""
    answer = text.strip().casefold()
    return True if answer in _YES else False if answer in _NO else None


async def _terminal_ask(clip: device_profile.ProbeClip) -> bool | None:
    loop = asyncio.get_running_loop()
    answer: asyncio.Future[str] = loop.create_future()

    def done(text: str) -> None:
        if not answer.done():
            answer.set_result(text)

    def read() -> None:
        try:
            text = input(f"  {clip.question} [y/n/s=not sure] ")
        except (EOFError, OSError, ValueError):
            text = ""
        with contextlib.suppress(RuntimeError):  # the loop is closed: Ctrl-C ended the run
            loop.call_soon_threadsafe(done, text)

    # a daemon thread, not the executor: a Ctrl-C must not wait for an Enter key at exit
    threading.Thread(target=read, name="profile-ask", daemon=True).start()
    return parse_answer(await answer)


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


async def _cmd_profile_device(args: argparse.Namespace, services: Services) -> int:
    tools = await services.tools()
    async with _discovering(services, args.host) as manager:
        device = await _find_device(lambda: manager.devices, args.device, args.timeout)
    ask = None if args.no_ask or not sys.stdin.isatty() else _terminal_ask
    print(
        f"Profiling {_safe(device.name)}: {len(device_profile.CLIPS)} test clips, "
        f"{args.play_seconds:g} s each."
        + (" After each clip, answer whether it played correctly." if ask else ""),
        flush=True,
    )

    def progress(index: int, total: int, clip: device_profile.ProbeClip) -> None:
        print(f"[{index}/{total}] {clip.id}", flush=True)

    export = await profile_probe.profile_device(
        device,
        adapter=services.adapter(),
        server=services.server(device),
        ffmpeg=tools.ffmpeg,
        ask=ask,
        progress=progress,
        firmware=services.firmware,
        load_wait_s=args.load_timeout,
        play_s=args.play_seconds,
    )
    output: Path = args.output or Path(device_profile.file_name(export))
    try:
        await asyncio.to_thread(_write_text, output, device_profile.to_json(export))
    except OSError:
        raise _Fail(EXIT_ERROR, f"The profile cannot be saved as {_safe(output.name)}.") from None
    print(f"Saved {_safe(output.name)}. Paste this line into an issue:")
    print(device_profile.summary_line(export))
    print("Row for assets/docs/device-matrix.md:")
    print(device_profile.matrix_row(export))
    return EXIT_OK


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------

_Handler = Callable[[argparse.Namespace, Services], Coroutine[Any, Any, int]]
_COMMANDS: dict[str, _Handler] = {
    "devices": _cmd_devices,
    "probe": _cmd_probe,
    "plan": _cmd_plan,
    "cast": _cmd_cast,
    "play": _cmd_play,
    "serve": _cmd_serve,
    "profile-device": _cmd_profile_device,
}


def _non_negative(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError("must be a finite number, 0 or more")
    return value


def _pin(text: str) -> str:
    if not text:
        raise argparse.ArgumentTypeError(user_text("web_pin_invalid"))
    try:
        return check_pin(text)
    except WebPinInvalidError:
        raise argparse.ArgumentTypeError(user_text("web_pin_invalid")) from None


WEB_STREAM_HELP = """\
Web stream (desktop app only, no subcommand):
  The ChromecastPlaylist browser extension (Chrome, Brave, Edge) sends the video
  playing in a browser tab to the app, which casts it. Load it unpacked from the
  folder shown in Settings > Web stream, click Connect in its panel and allow the
  browser in the app. The browser must stay open while a web stream plays and
  to load the next episode. DRM-protected videos and hosts that answer only a
  real browser are not supported. Page addresses, stream headers and tokens stay
  in memory on this computer. See README.md, "Web stream".
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chromecastplaylist",
        description="Cast local video files to Chromecast devices.",
        epilog=WEB_STREAM_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")
    parser.add_argument(
        "--temp-dir", metavar="PATH", help="folder for converted files (before the command)"
    )
    parser.add_argument(
        "--temp-cap", metavar="GIB", help="size limit of converted files, at least 1 (default 20)"
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(
        name: str, help_text: str, *, file: bool = False, find: bool = False
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text, description=help_text)
        if file:
            sub.add_argument("file", type=Path, help="media file")
        if find:
            sub.add_argument(
                "--host",
                action="append",
                default=[],
                metavar="IP",
                help="also look for a device at this IP address (repeatable)",
            )
            sub.add_argument(
                "--timeout",
                type=_non_negative,
                default=FIND_WAIT_S,
                metavar="S",
                help=f"seconds to look for the device (default {FIND_WAIT_S:g})",
            )
        return sub

    devices = add("devices", "list the Chromecast devices on the network")
    devices.add_argument(
        "--host",
        action="append",
        default=[],
        metavar="IP",
        help="also look for a device at this IP address (repeatable)",
    )
    devices.add_argument(
        "--timeout",
        type=_non_negative,
        default=DEVICES_WAIT_S,
        metavar="S",
        help=f"seconds to listen (default {DEVICES_WAIT_S:g})",
    )
    add("probe", "show what is in a media file", file=True)
    plan = add("plan", "show how a file would be played on a device", file=True, find=True)
    target = plan.add_mutually_exclusive_group(required=True)
    target.add_argument("--device", metavar="NAME", help="device name (or part of it)")
    target.add_argument("--profile", metavar="ID", help="capability profile id, without a device")
    cast = add("cast", "play a file on a device (direct play or remux)", file=True, find=True)
    play = add("play", "play files on a device, one after the other (any plan)", find=True)
    play.add_argument("files", nargs="+", type=Path, metavar="FILE", help="media files")
    for sub in (cast, play):
        sub.add_argument(
            "--device", required=True, metavar="NAME", help="device name (or part of it)"
        )
        sub.add_argument(
            "--load-timeout",
            type=_non_negative,
            default=LOAD_WAIT_S,
            metavar="S",
            help=f"seconds to wait for playback to start (default {LOAD_WAIT_S:g})",
        )
    serve = add("serve", "run the player core without a window (stop with Ctrl-C or SIGTERM)")
    serve.add_argument(
        "--host",
        action="append",
        default=[],
        metavar="IP",
        help="also look for a device at this IP address (repeatable)",
    )
    serve.add_argument(
        "--web",
        action="store_true",
        help="turn the web interface on (saved, like the desktop menu) and print its address",
    )
    serve.add_argument(
        "--pin",
        type=_pin,
        metavar="DIGITS",
        help="web interface PIN, 4 to 12 digits (saved; needs --web)",
    )
    profile = add(
        "profile-device",
        "cast test clips to a device and save which ones play, as a JSON file to share",
        find=True,
    )
    profile.add_argument("--device", required=True, metavar="NAME", help="device name")
    profile.add_argument(
        "--output", type=Path, metavar="FILE", help="where to save (default: a name in this folder)"
    )
    profile.add_argument(
        "--no-ask", action="store_true", help="do not ask after each clip (protocol results only)"
    )
    profile.add_argument(
        "--load-timeout",
        type=_non_negative,
        default=profile_probe.LOAD_WAIT_S,
        metavar="S",
        help=f"seconds to wait for a clip to start (default {profile_probe.LOAD_WAIT_S:g})",
    )
    profile.add_argument(
        "--play-seconds",
        type=_non_negative,
        default=profile_probe.PLAY_WAIT_S,
        metavar="S",
        help=f"seconds to watch each clip (default {profile_probe.PLAY_WAIT_S:g})",
    )
    return parser


def load_user_profiles() -> None:
    """Install the exported profiles of the profiles folder (M9.6.3); a bad set is ignored."""
    try:
        set_user_profiles(device_profile.load_profiles(paths.profiles_dir()))
    except ChromecastPlaylistError:
        log.warning("exported device profiles were not loaded")


def main(argv: Sequence[str] | None = None, services: Services | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "serve" and args.pin is not None and not args.web:
        parser.error("--pin needs --web")
    if args.command is not None:
        setup_logging(level=logging.DEBUG if args.verbose else logging.INFO, console=args.verbose)
    load_user_profiles()
    try:
        if args.command is None:
            from chromecastplaylist.app import run

            return run(verbose=args.verbose, temp_dir=args.temp_dir, temp_cap=args.temp_cap)
        if args.command in ("cast", "play", "serve"):  # the commands that convert files
            apply_temp_settings(cli_dir=args.temp_dir, cli_cap=args.temp_cap)
        return asyncio.run(_COMMANDS[args.command](args, services or Services()))
    except _Fail as fail:
        failure = fail
    except ChromecastPlaylistError as exc:
        failure = _failure(exc)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception:
        log.exception("unexpected error")
        failure = _Fail(EXIT_ERROR, "Unexpected error. Run with -v and see the log file.")
    print(f"chromecastplaylist: error: {failure.message}", file=sys.stderr)
    return failure.exit_code
