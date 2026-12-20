"""CoreService: the headless core on its own actor loop thread (M4.3).

Front ends (Qt, web, CLI, media keys) use four calls, all safe from any thread:

* :meth:`CoreService.dispatch` queues a :class:`~chromecastplaylist.core.commands.Command`;
* :meth:`CoreService.subscribe` delivers the :class:`~chromecastplaylist.core.events.Snapshot`
  and then every event (``PositionChanged`` throttled, ``EventThrottle``);
* :meth:`CoreService.snapshot` returns the latest snapshot (an immutable value);
* :meth:`CoreService.flush` waits until the commands dispatched before it have run;
* :meth:`CoreService.start` / :meth:`CoreService.shutdown` run and stop the loop thread.

Everything else happens on the actor loop: commands run one at a time in arrival order, adapter
and discovery events arrive through ``post_to_loop``, blocking work goes to the executor. A
failed command never raises to the sender; it becomes ``ErrorOccurred`` with a stable code.

Load pipeline (M4.3.2): probe -> track defaults (``select_tracks``) -> plan -> output -> LOAD with
the text tracks, the default one active. A ``DIRECT`` plan serves the file as it is (ranged) and
seeks natively; every other plan runs a fragmented ffmpeg job behind a ``RestartingStream``
(chunked, seek by restart, M2.6). Every LOAD gets a new token URL and a new
``PlaybackMachine`` generation, so the old session's statuses are dropped. Loads (new item, seek
by restart, audio or burn-in switch, delay change, reload) run as one cancellable task: a newer
one cancels the older, whose job is stopped.

Subtitles on a restarted output (M4.7): the receiver clock starts at 0 at the output's measured
offset (the keyframe before the target for copied video, M2.6), so the cues are moved by
``delay - offset``. The shift is computed when the device fetches the track, after waiting for the
measurement; if it never succeeds the offset is the target (cues up to one GOP early).

Status tracking (M4.4): between receiver statuses the position is interpolated from the last one
and sent every ``tick_interval`` while a session is on, with the written range of a growing
output (``Progress.buffered_*``). Another app taking the receiver (``ReceiverStatus.app_id``
leaving ours while a load is current) releases our load without a device STOP, keeps the
position for the next ``Play`` and reports ``cast_taken_over``. A lost connection is retried with
exponential backoff (``ReconnectPolicy``); on reconnect the core asks the device for its status and
follows it (never a blind reload). When the connection stays down for ``keep_load`` seconds the
load is released (``cast_device_lost``, position kept) and the retries go on at the longest delay.

Resume (M5.3): while playing, the position goes into the playlist memory every ``save_interval``
seconds; ``Play`` of the remembered item starts where :class:`~chromecastplaylist.core.resume.
ResumeRule` says (0 under 10 s or when watched). Audio, subtitle and delay choices are kept per
file (fingerprint) and restored at every load of it; on a stopped item they are only recorded.
With the ``resume_on_play`` setting off, ``Play`` starts at 0, also after a takeover or a lost
device, and leaves the stored position as it was (M5.6.3 to M5.6.5).

Settings (M5.6): the snapshot's ``settings`` section; ``UpdateSettings`` checks, saves
(``settings_file``) and publishes ``SettingsChanged``. The PIN stays out of every message.

Web interface (M7.3): ``CoreDeps.web`` (None: no web front end) is a :class:`WebListener` that
runs on this loop. It listens while ``web_interface_enabled`` is on, at ``web_bind:web_port``; an
``UpdateSettings`` that turns it on, off or moves it applies before the save, so a bind failure
(``web_port_in_use``, ``web_listen_failed``) leaves the settings as they were. At start a failure
is logged, and the core runs on without it.

PIN (M7.4.1): turning the web interface on without a PIN (also at start) makes one
(``settings.generate_pin``) and saves it; the listener gets the PIN with ``set_pin`` before it
starts and after every change (a new PIN ends the web sessions). ``web_pin()`` returns it to
in-process callers (the desktop's web interface dialog); it is never in a message or a log.

Browser extension (FT2.3): ``CoreDeps.extension`` (None: no extension listener; only the desktop
app has one, because pairing needs the desktop's Allow) is an :class:`ExtensionListener` on this
loop, on ``127.0.0.1`` whether the web interface is on or off. Its pairing lives in the store.
Its state and pairing request reach the desktop only through the Qt-only calls
``extension_state``, ``watch_extension``, ``answer_extension_pairing`` and
``disconnect_extension``; never an event or the snapshot (the web must not see the code).

Shutdown (M4.3.4): stop the web and extension listeners, the load task and the ffmpeg jobs, close
the subtitle worker and the media server, disconnect from the device, stop discovery, end the loop,
join the thread. Before the jobs go, the ``on_quit`` setting (M8.3.2) decides the device: ``stop``
sends a STOP when our session is on or loading; ``leave_playing`` leaves it, and the device plays
what it has buffered (its URL goes with the app). After a takeover or while offline nothing is
sent.
"""

import asyncio
import collections
import contextlib
import dataclasses
import functools
import logging
import math
import os
import random
import shutil
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import aiohttp

from chromecastplaylist.core import (
    decision,
    device_manager,
    diagnostics,
    paths,
    playlist_files,
    playlists,
    profile_probe,
    resume,
    thumbnails,
)
from chromecastplaylist.core import extension_listener as extension_mod
from chromecastplaylist.core import settings as settings_mod
from chromecastplaylist.core import subtitles as subtitles_mod
from chromecastplaylist.core.cast_adapter import (
    DEFAULT_SUBTITLE_TRACK_ID,
    CastAdapter,
    CastEvent,
    CastState,
    ConnectionEvent,
    ConnectionState,
    DeviceDiscovery,
    LoadRequest,
    MediaStatus,
    PyChromecastAdapter,
    PyChromecastDiscovery,
    ReceiverStatus,
    TextTrack,
)
from chromecastplaylist.core.commands import (
    AddExternalSubtitle,
    AddItems,
    AddManualDevice,
    CancelPendingShutdown,
    CancelWebStreamWait,
    ClearWebStream,
    Command,
    CreatePlaylist,
    DedupePlaylist,
    DeletePlaylist,
    ExportM3U,
    ImportFolder,
    ImportM3U,
    LoadFiles,
    MoveItems,
    Next,
    Pause,
    Play,
    PlayItem,
    PlayNext,
    PlayWebEpisode,
    PlayWebStream,
    PowerOffNow,
    Previous,
    Reload,
    RemoveItems,
    RemoveManualDevice,
    RemoveWatched,
    RenamePlaylist,
    Seek,
    SelectAudio,
    SelectDevice,
    SelectSubtitle,
    SetMuted,
    SetProfileOverride,
    SetRepeat,
    SetShuffle,
    SetShutdownAfterCurrent,
    SetSubtitleDelay,
    SetVolume,
    ShowEpisodeTab,
    SortPlaylist,
    Stop,
    UpdateSettings,
)
from chromecastplaylist.core.decision import STILL_IMAGE_CODECS, PlanChoices
from chromecastplaylist.core.device_manager import (
    Device,
    DeviceEvent,
    DeviceEventKind,
    DeviceManager,
)
from chromecastplaylist.core.device_profile import ProfileExport
from chromecastplaylist.core.devices import CapabilityProfile, SelectionSource
from chromecastplaylist.core.encoders import LIBX264, VideoEncoder, VideoQuality, target_level
from chromecastplaylist.core.errors import (
    FFMPEG_CODES,
    AudioTrackError,
    BadInputError,
    CastPlaybackError,
    CastTakenOverError,
    ChromecastPlaylistError,
    DeviceLostError,
    DeviceNotFoundError,
    DiskFullError,
    FfmpegNotFoundError,
    ImportEmptyError,
    InvalidDataError,
    MediaNotFoundError,
    NoDeviceError,
    NotConnectedError,
    NothingLoadedError,
    PlaylistItemNotFoundError,
    PlaylistNotFoundError,
    PowerUnavailableError,
    ProfileProbeError,
    StoreError,
    SubtitleExtractError,
    SubtitleReadError,
    SubtitleTooLargeError,
    SubtitleTrackError,
    TranscodeError,
    UnsupportedPlanError,
    WebStreamEpisodeTimeoutError,
    WebStreamExpiredError,
    WebStreamExtensionOffError,
    WebStreamNoNextError,
    WebStreamNoStreamError,
    WebStreamNotConnectedError,
    WebStreamNotReadyError,
    WebStreamNoVideoError,
    WebStreamProtectedError,
)
from chromecastplaylist.core.events import (
    DevicesChanged,
    DeviceState,
    DeviceSummary,
    ErrorOccurred,
    Event,
    EventThrottle,
    ExtensionStatus,
    ManualDevice,
    MediaChanged,
    MediaSummary,
    PlanChanged,
    PlanInfo,
    PlaybackSource,
    PlayerState,
    PlaylistInfo,
    PlaylistsChanged,
    PlaylistsState,
    PositionChanged,
    PowerChanged,
    PowerState,
    Progress,
    QueueChanged,
    QueueEntry,
    QueueState,
    SettingsChanged,
    Snapshot,
    StateChanged,
    SwitchStep,
    ThumbnailInfo,
    ThumbnailsChanged,
    ThumbnailStatus,
    Track,
    TrackKind,
    TracksChanged,
    TrackState,
    VolumeChanged,
    VolumeState,
    WebSourceSummary,
    WebStreamChanged,
    WebStreamEpisode,
    WebStreamExtension,
    WebStreamPhase,
    WebStreamState,
    WebStreamSummary,
    profile_options,
)
from chromecastplaylist.core.ffmpeg import FfmpegTools, find_configured_tools_async
from chromecastplaylist.core.fingerprint import Fingerprinter
from chromecastplaylist.core.hwaccel import EncoderChoice, choose_encoder_async
from chromecastplaylist.core.logging import format_command
from chromecastplaylist.core.loop_bridge import post_to_loop
from chromecastplaylist.core.models import (
    MediaInfo,
    PlaylistItem,
    PlayMode,
    PlayPlan,
    SubtitleStream,
)
from chromecastplaylist.core.net import local_address_for
from chromecastplaylist.core.playback import EndReason, LoadEnded, PlaybackMachine
from chromecastplaylist.core.playlists import Playlist
from chromecastplaylist.core.power import PowerAdapter, default_power_adapter
from chromecastplaylist.core.probe import probe, probe_document, probe_relay
from chromecastplaylist.core.relay import LoopbackRelay, RelaySession
from chromecastplaylist.core.resume import FileChoices, MediaNote, ResumeRule, WebResume
from chromecastplaylist.core.seek import Build, RestartingStream, TimelineMapper
from chromecastplaylist.core.server import MediaServer, SubtitleSource, content_type_for
from chromecastplaylist.core.settings import HardwareAccel, OnQuit, Settings
from chromecastplaylist.core.store import Store
from chromecastplaylist.core.subtitle_delay import shifted_file
from chromecastplaylist.core.subtitle_style import SubtitleStyle
from chromecastplaylist.core.subtitles import (
    EmbeddedSubtitleWorker,
    ExternalSubtitle,
    SubtitleCache,
    decode_subtitle_bytes,
    discover_external,
    manual_subtitle,
    to_webvtt,
)
from chromecastplaylist.core.track_select import select_tracks
from chromecastplaylist.core.transcode import (
    build_audio_transcode_command,
    build_remux_command,
    build_video_transcode_command,
    planned_audio_codec,
)
from chromecastplaylist.core.webstream import (
    CapturedImage,
    CapturedStream,
    CapturedSubtitle,
    constant_query_params,
    page_key,
    variant_lists_video,
    web_stream_fingerprint,
)

log = logging.getLogger(__name__)

START_TIMEOUT_S = 30.0
SHUTDOWN_TIMEOUT_S = 30.0
SHUTDOWN_COUNTDOWN_S = 30
SHUTDOWN_TICK_S = 1.0
DIAGNOSTICS_TIMEOUT_S = 60.0  # ffprobe (30 s at most) plus reading the logs
REMUX_WAIT_CAP_S = 90.0  # max seconds to let a remux finish before full subtitle scan starts
HEAD_RELOAD_LEAD_S = 15.0  # reload onto cached full tracks this early before head window ends
CLEANUP_WAIT_S = 5.0  # a device that does not answer must not hold up a switch or the shutdown
SEEK_SAVE_DELAY_S = 1.0  # a burst of seeks writes the memory once, this long after the last one
DURATION_PROBES = 2  # background duration probes at a time (M7.23.4)
DURATION_EMIT_EVERY = 20  # the rows follow after this many found durations (and at the end)
SAVE_INTERVAL_S = 5.0  # while playing, the position goes into the memory this often (M5.3.1)
WEB_REFRESH_TIMEOUT_S = 20.0  # how long an expiry re-capture waits for the extension (FT2.6)
WEB_WAIT_TIMEOUT_S = 120.0  # how long episode switching / browser waits last (FT2.7, design 9.1)
WEB_TRACE_SIZE = 200  # web-stream steps kept for the diagnostics bundle (FT2.9)
_EXT_FAIL_CODES = frozenset(
    {
        "webstream_no_stream",
        "webstream_protected",
        "webstream_browser_only",
        "webstream_extension_off",
        "webstream_not_connected",
        "webstream_episode_timeout",
    }
)
_UNSET = object()  # CoreService(resume_on_play=) not given
SEEK_REACHED_SLACK_S = 2.0  # a reported position this close to a seek target confirms it (M5.4.5)
# Gen1 acks a SEEK with PLAYING and buffers about 0.5 s later (M6.15.4 spike): an ack with no
# BUFFERING this long after it was the whole seek (a cached range). A load re-buffers the same
# way after its first PLAYING (M6.15.6 spike): its steady PLAYING is one with no BUFFERING this
# long after it (M6.15.5)
SEEK_ACK_WAIT_S = 2.0
_STEADY = " (steady)"  # a load clock past its first PLAYING, timing steady playback (M6.15.5)

Subscriber = Callable[[Event], None]


class WebListener(Protocol):
    """The web interface listener (``web/server.py``), driven by the settings (M7.3)."""

    async def start(self, host: str, port: int) -> None:
        """Listen at ``host:port``; raises ``WebPortInUseError`` or ``WebListenError``."""

    async def stop(self) -> None:
        """Close every connection and stop listening; a no-op when stopped."""

    async def set_pin(self, pin: str) -> None:
        """Sign in with ``pin`` from now on (``""``: nobody); a new PIN ends every session."""


def _web_address(s: Settings) -> tuple[str, int] | None:
    return (s.web_bind, s.web_port) if s.web_interface_enabled else None


@dataclass(frozen=True, slots=True)
class ReconnectPolicy:
    """Delays between reconnect attempts: ``first``, doubled each time, at most ``maximum``.

    Each attempt's ``connect()`` gives up after ``attempt_timeout`` seconds. When the connection
    has been down for ``keep_load`` seconds the current load is released (its position is kept).
    Defaults from the M4.4 Gen1 unplug run (decisions.md, M4.8.1).
    """

    first: float = 1.0
    maximum: float = 10.0
    keep_load: float = 60.0
    attempt_timeout: float = 6.0

    def delay(self, attempt: int) -> float:
        """The wait before attempt ``attempt`` (0-based)."""
        return float(min(self.first * 2 ** min(attempt, 32), self.maximum))


@dataclass(frozen=True, slots=True)
class _Resync:
    """Internal: the connection is back; ask the device for its status."""


@dataclass(frozen=True, slots=True)
class _OwedStop:
    """Internal: a Stop made while offline; the first receiver status after the reconnect showed
    our app, so the device gets its STOP now (T1, M4.6.4)."""


@dataclass(frozen=True, slots=True)
class _OwedStyle:
    """Internal: the style changed after the LOAD of the playing output was sent; the first
    status of that output came, so the device gets the newest style now (M6.16.3)."""


@dataclass(frozen=True, slots=True)
class _OwedPress:
    """Internal: Pause (``play`` False) or Play pressed in LOADING; the load landed, so the press
    is applied now (M6.18.3)."""

    play: bool


@dataclass(frozen=True, slots=True)
class _EncoderFailed:
    """Internal: the hardware-encoded job of ``stream`` failed while playing (M8.5.2)."""

    stream: RestartingStream


@dataclass(frozen=True, slots=True)
class _Flush:
    """Internal: every command queued before this one has run; set ``done``."""

    done: threading.Event


@dataclass(frozen=True, slots=True)
class _Then:
    """Internal: run ``command``, then call ``done`` with the id of the playlist it created
    (None: none, or it failed) on the core thread (``dispatch(command, done)``, M7.21.4)."""

    command: Command
    done: Callable[[str | None], None]


@dataclass(frozen=True, slots=True)
class _Released:
    """Internal: our load was released on the device side (takeover, device lost)."""

    code: str


@dataclass(frozen=True, slots=True)
class _SeekSave:
    """Internal: ``SEEK_SAVE_DELAY_S`` after the last seek; its target goes into the memory."""


@dataclass(frozen=True, slots=True)
class _PeriodicSave:
    """Internal: ``save_interval`` passed while playing; the position goes into the memory."""


@dataclass(frozen=True, slots=True)
class _Skip:
    """Internal: an auto-advance load failed on an unplayable file; play ``item_id`` (M6.9.3)."""

    item_id: str


@dataclass(frozen=True, slots=True)
class _AutoConnect:
    """Internal: discovery found the last used device at start-up; connect to it (M6.15.2)."""

    uuid: str


@dataclass(frozen=True, slots=True)
class _CountdownExpired:
    """Internal: the post-file shutdown countdown reached 0 (M11.21.3)."""

    token: int


@dataclass(frozen=True, slots=True)
class _ReloadFullSubtitles:
    """Internal: before the head window runs out, switch to the answered held full track
    (M11.31), else reload onto verified cached full subtitles."""

    generation: int


@dataclass(frozen=True, slots=True)
class _WebStreamReceived:
    """Internal: a captured web stream arrived from the paired browser extension (FT2.6)."""

    stream: CapturedStream


@dataclass(frozen=True, slots=True)
class _WebStreamExpired:
    """Internal: the active loopback relay session hit upstream 403/410 (FT2.6)."""

    token: str


@dataclass(frozen=True, slots=True)
class _WebStreamRelayFailed:
    """Internal: the ffmpeg job failed on a web stream due to a relay/upstream error."""

    token: str
    code: str


@dataclass(frozen=True, slots=True)
class _WebStreamRefreshTimeout:
    """Internal: an expiry re-capture did not receive a fresh stream in time."""

    token: int


@dataclass(frozen=True, slots=True)
class _WebStreamSwitchTimeout:
    """Internal: waiting for the browser extension to load/start an episode timed out (FT2.7)."""

    token: int


@dataclass(frozen=True, slots=True)
class _WebStreamExtensionEvent:
    """Internal: ``switch_progress`` or ``switch_status`` frame from the paired extension."""

    kind: str
    data: dict[str, object]


@dataclass(frozen=True, slots=True)
class _WebStreamExtensionReady:
    """Internal: extension came back online/enabled while waiting in W6/W7 (FT2.7)."""


@dataclass(frozen=True, slots=True)
class _WebStreamPushStatus:
    """Internal: coalesced ``tv_status`` push to a subscribed extension socket (FT2.7)."""


@dataclass(slots=True)
class _WebSwitch:
    """Active episode switch or browser wait (W4/W5/W6/W6b/W7, FT2.7)."""

    token: int
    switch_id: str
    tab_id: int
    origin_page_key: str
    target_index: int | None = None
    target_number: int | None = None
    target_title: str | None = None
    target_url: str | None = None
    episode_label: str | None = None
    next_control: bool = False
    step: SwitchStep | None = None
    timer: asyncio.TimerHandle | None = None
    awaiting_reconnect: bool = False
    follow_tab: bool = False
    resume: bool = True
    releasing: bool = False


type _Queued = (
    Command
    | LoadEnded
    | _Resync
    | _Released
    | _OwedStop
    | _OwedStyle
    | _OwedPress
    | _EncoderFailed
    | _Flush
    | _Then
    | _SeekSave
    | _PeriodicSave
    | _Skip
    | _AutoConnect
    | _CountdownExpired
    | _ReloadFullSubtitles
    | _WebStreamReceived
    | _WebStreamExpired
    | _WebStreamRelayFailed
    | _WebStreamRefreshTimeout
    | _WebStreamSwitchTimeout
    | _WebStreamExtensionEvent
    | _WebStreamExtensionReady
    | _WebStreamPushStatus
)


def _hardware_may_cause(error: TranscodeError) -> bool:
    """A failure a hardware encoder can cause (not a bad source, a full disk or a bad plan)."""
    return not isinstance(error, BadInputError | DiskFullError | UnsupportedPlanError)


# spec 9.1: the codes after which an auto-advance goes on to the next item
_SKIP_CODES = frozenset(
    {"media_not_found", "media_unreadable", "no_media_streams", "transcode_bad_input"}
)


def _skippable(code: str) -> bool:
    return code in _SKIP_CODES or code.startswith("probe_")


_SESSION_STATES = frozenset({PlayerState.BUFFERING, PlayerState.PLAYING, PlayerState.PAUSED})
_BUSY_STATES = frozenset({PlayerState.LOADING, PlayerState.BUFFERING, PlayerState.PLAYING})
_OFFLINE = frozenset({PlayerState.DISCONNECTED, PlayerState.CONNECTING})


def media_server_for(device: Device) -> MediaServer:
    """The media server for ``device``: on the local address that routes to it, open to it only."""
    return MediaServer(local_address_for([device.info.host]), allowed_ips=[device.info.host])


@dataclass(frozen=True, slots=True)
class CoreDeps:
    """What the core talks to; tests pass fakes (``FakeCastAdapter``, ``FakeDiscovery``)."""

    discovery: Callable[[], DeviceDiscovery] = PyChromecastDiscovery
    adapter: Callable[[], CastAdapter] = PyChromecastAdapter
    # None: ffmpeg from this core's ``ffmpeg_path`` setting, as the desktop app and CLI (BF11.2)
    tools: Callable[[], Awaitable[FfmpegTools]] | None = None
    encoder: Callable[[str, HardwareAccel], Awaitable[EncoderChoice]] = choose_encoder_async
    server: Callable[[Device], MediaServer] = media_server_for
    subtitle_cache: Callable[[], SubtitleCache] = SubtitleCache
    store: Callable[[], Store | None] = lambda: None  # None: playlists live in memory only
    web: Callable[[], WebListener] | None = None  # None: no web interface (core tests, CLI play)
    # None: no browser extension listener (core tests, CLI); the desktop app makes one (FT2.3)
    extension: Callable[[], extension_mod.ExtensionListener] | None = None
    # None: default LoopbackRelay created lazily on first web stream play; tests pass a fake/local
    relay: Callable[[], LoopbackRelay] | None = None
    durations: bool = False  # probe never-played playlist files for their duration (M7.23.4)
    thumbnails: bool = False  # make seek-preview sprites in ``thumbnails_dir()`` (M8.2)
    prefetch_subtitles: bool = False  # pre-extract embedded text subtitles while idle / next
    firmware: profile_probe.FirmwareReader = profile_probe.fetch_firmware  # M9.6 export
    power: Callable[[], PowerAdapter] = default_power_adapter  # M11.21 host shutdown


@dataclass(frozen=True, slots=True)
class _Media:
    """The probed current item (local file or relayed web stream)."""

    item: PlaylistItem
    info: MediaInfo
    external: tuple[ExternalSubtitle, ...]
    fingerprint: str | None = None  # None: not computable; per-file choices are not kept
    relay_url: str | None = None  # non-None for web streams (loopback relay URL)
    web_page_key: str | None = None  # opaque hash of the normalised page URL (resume key)
    web_source: WebSourceSummary | None = None  # Now Playing SOURCE section
    web_subtitles: tuple[CapturedSubtitle, ...] = ()


@dataclass(frozen=True, slots=True)
class _Sprite:
    """A seek-preview sprite to make for the current item after its first PLAYING (M8.2)."""

    item_id: str
    key: str
    source: Path
    stream_index: int
    duration: float


def _sprite_of(media: "_Media", plan: PlayPlan) -> _Sprite | None:
    """What to make a sprite from (spec 2.1); None: no real video, no fingerprint, or no known
    duration of at least a second."""
    if media.relay_url is not None:
        return None
    duration, index = media.info.duration, plan.video_index
    if media.fingerprint is None or index is None or not duration:
        return None
    if not math.isfinite(duration) or duration < thumbnails.MIN_DURATION_S:
        return None
    stream = next((v for v in media.info.video if v.index == index), None)
    if stream is None or stream.codec.lower() in STILL_IMAGE_CODECS:
        return None  # cover art only
    key = thumbnails.thumb_key(media.fingerprint)
    return _Sprite(media.item.item_id, key, media.info.path, index, duration)


@dataclass(frozen=True, slots=True)
class _Text:
    """A text subtitle track that goes into every LOAD of the current item."""

    track_id: str  # events.Track id: "x:<n>" or "s:<index>"
    cast_id: int
    language: str | None
    name: str | None
    source: Callable[[], Awaitable[Path]]


@dataclass(slots=True)
class _HeadWindow:
    """Fast-head WebVTTs for uncached embedded text tracks on long files until the background
    full-file batch finishes and caches them permanently."""

    temp_dir: Path
    head_files: dict[str, Path]  # track_id ("s:<idx>") -> ephemeral head .vtt path
    start_s: float
    end_s: float
    cached_ids: frozenset[str] = frozenset()  # head track_ids verified cached on disk
    reload_requested: bool = False
    ready: asyncio.Task[bool] | None = None  # head window extraction (runs alongside the LOAD)
    task: asyncio.Task[None] | None = None
    # M11.31: one extra inactive track, last in the LOAD, mirrors the user's track ``full_id``
    # with the full cues; its request is held until ``full_ready`` (True: cached, False: 404,
    # cancelled on teardown: 503). The window end switches activeTrackIds to it, no LOAD.
    # M11.32: ``full_id`` is the LOAD's choice until the answer, then the stream answered.
    full_id: str | None = None
    full_cast_id: int = 0
    full_ready: asyncio.Future[bool] | None = None
    full_fetching: bool = False  # the device's request is held or being answered
    full_served: bool = False  # the request got the full cues
    full_shown: bool = False  # activeTrackIds switched to it


async def _cancel_head_tasks(head: _HeadWindow) -> None:
    """Stop the head and full extraction tasks before their temp dir is removed; a held full
    track request is answered (503), never left open across the next LOAD (Gen1 pool)."""
    if head.full_ready is not None:
        head.full_ready.cancel()
    tasks = [t for t in (head.ready, head.task) if t is not None and not t.done()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@dataclass(frozen=True, slots=True)
class _Output:
    """What the device plays now: a served file (``url``) or a restarting ffmpeg job."""

    duration: float | None
    url: str | None = None
    stream: RestartingStream | None = None

    @property
    def current_url(self) -> str | None:
        return self.stream.url if self.stream is not None else self.url

    def to_media(self, receiver_time: float) -> float:
        mapper = (
            self.stream.mapper if self.stream is not None else TimelineMapper(0.0, self.duration)
        )
        return mapper.to_media(receiver_time)


def _builder(
    ffmpeg: str,
    info: MediaInfo,
    plan: PlayPlan,
    profile: CapabilityProfile,
    encoder: VideoEncoder = LIBX264,
    quality: VideoQuality = VideoQuality.BALANCED,
    *,
    source: Path | str | None = None,
) -> Build:
    """The fragmented command builder for a plan that needs ffmpeg (served while it grows)."""
    input_source: Path | str = info.path if source is None else source
    if plan.mode is PlayMode.AUDIO_TRANSCODE:
        return lambda out: build_audio_transcode_command(
            ffmpeg, input_source, out, plan, fragmented=True
        )
    codec = planned_audio_codec(info, plan)
    if plan.mode is PlayMode.VIDEO_TRANSCODE:
        level = target_level(profile)
        return lambda out: build_video_transcode_command(
            ffmpeg,
            input_source,
            out,
            plan,
            audio_source_codec=codec,
            fragmented=True,
            encoder=encoder,
            quality=quality,
            level=level,
            subtitles=info.subtitles,
        )
    return lambda out: build_remux_command(
        ffmpeg, input_source, out, plan, audio_source_codec=codec, fragmented=True
    )


def _format_web_playing_title(stream: CapturedStream) -> str:
    """Player-bar title for a web stream (design 4.4 W3, 9.2): ``{series} · S{s} E{e}``."""
    meta = stream.metadata
    base = meta.title or stream.domain
    parts: list[str] = []
    if meta.season is not None:
        parts.append(f"S{meta.season}")
    if meta.episode is not None:
        parts.append(f"E{meta.episode}")
    return f"{base} · {' '.join(parts)}" if parts else base


def _extension_summary(state: extension_mod.ExtensionState | None) -> WebStreamExtension:
    """Map the Qt-only ``ExtensionState`` to the secret-free snapshot summary (design 4.3)."""
    if state is None:
        return WebStreamExtension(ExtensionStatus.NOT_CONNECTED, None)
    if not state.listening:
        return WebStreamExtension(ExtensionStatus.UNAVAILABLE, state.browser)
    if state.browser is None:
        return WebStreamExtension(ExtensionStatus.NOT_CONNECTED, None)
    if not state.online:
        return WebStreamExtension(ExtensionStatus.DISCONNECTED, state.browser)
    if not state.enabled:
        return WebStreamExtension(ExtensionStatus.OFF, state.browser)
    return WebStreamExtension(ExtensionStatus.CONNECTED, state.browser)


def _stream_index(track_id: str, prefix: str, error: type[ChromecastPlaylistError]) -> int:
    """The ffprobe index in a track id such as ``a:1``; ``error`` for anything else."""
    head, _, tail = track_id.partition(":")
    if head != prefix or not tail.isdigit():
        raise error("the track id does not name a stream of this kind")
    return int(tail)


def _with_languages(media: "_Media", prefs: FileChoices) -> FileChoices:
    """``prefs`` with the languages of its audio and subtitle choice (row badges, M6.9)."""
    audio = next((a.language for a in media.info.audio if a.index == prefs.audio_index), None)
    head, _, tail = (prefs.subtitle_id or "").partition(":")
    subtitle = None
    if head == "s" and tail.isdigit():
        subtitle = next((s.language for s in media.info.subtitles if s.index == int(tail)), None)
    elif head == "x" and tail.isdigit():
        idx = int(tail)
        if media.relay_url is not None and idx < len(media.web_subtitles):
            subtitle = media.web_subtitles[idx].language
        elif idx < len(media.external):
            subtitle = media.external[idx].language
    return dataclasses.replace(prefs, audio_language=audio, subtitle_language=subtitle)


def _volume(status: ReceiverStatus) -> VolumeState:
    level = status.volume_level
    known = isinstance(level, int | float) and math.isfinite(level)
    return VolumeState(min(max(level, 0.0), 1.0) if known else None, bool(status.volume_muted))


def _seconds(at: float) -> float:
    """A position fit for the memory: NaN, infinite or negative become 0."""
    return at if math.isfinite(at) and at > 0 else 0.0


async def _quietly(work: Awaitable[object]) -> None:
    """Best-effort device call during a switch or the shutdown."""
    try:
        await asyncio.wait_for(work, CLEANUP_WAIT_S)
    except (ChromecastPlaylistError, TimeoutError, OSError):
        log.debug("cleanup call failed", exc_info=True)


class CoreService:
    """The core: one actor loop thread that owns the controller state (module docstring)."""

    def __init__(
        self,
        deps: CoreDeps | None = None,
        *,
        settings: Settings | None = None,
        settings_file: Path | None = None,
        manual_hosts: Sequence[str] = (),
        position_interval: float = 1.0,
        tick_interval: float = 1.0,
        reconnect: ReconnectPolicy | None = None,
        resume_on_play: object = _UNSET,
        save_interval: float = SAVE_INTERVAL_S,
        resume_rule: ResumeRule | None = None,
        power: PowerAdapter | None = None,
        shutdown_countdown_s: int = SHUTDOWN_COUNTDOWN_S,
        shutdown_tick_s: float = SHUTDOWN_TICK_S,
        web_refresh_timeout_s: float = WEB_REFRESH_TIMEOUT_S,
        web_wait_timeout_s: float = WEB_WAIT_TIMEOUT_S,
    ) -> None:
        """``settings_file``: load the settings (and PIN) from it now, save every change to it;
        None: ``settings`` (default: the defaults) in memory only. ``resume_on_play`` overrides
        that setting (a bool; tests)."""
        if settings is not None and settings_file is not None:
            raise TypeError("pass settings or settings_file, not both")
        if isinstance(shutdown_countdown_s, bool) or shutdown_countdown_s < 0:
            raise ValueError("shutdown_countdown_s must be a non-negative integer")
        if (
            isinstance(shutdown_tick_s, bool)
            or not math.isfinite(shutdown_tick_s)
            or shutdown_tick_s < 0
        ):
            raise ValueError("shutdown_tick_s must be a finite non-negative number")
        stored = (
            settings_mod.load_settings(settings_file)
            if settings_file is not None
            else settings_mod.StoredSettings(settings_mod.validate(settings or Settings()))
        )
        if resume_on_play is not _UNSET:
            if not isinstance(resume_on_play, bool):
                raise TypeError("resume_on_play must be a bool")
            stored = dataclasses.replace(
                stored,
                settings=dataclasses.replace(stored.settings, resume_on_play=resume_on_play),
            )
        self._settings_file = settings_file
        self._web_pin = stored.web_pin  # a secret: never in the snapshot, an event or a log
        self._save_interval = save_interval
        self._resume_rule = resume_rule or ResumeRule()
        self._deps = deps or CoreDeps()
        self._power: PowerAdapter = power if power is not None else self._deps.power()
        self._shutdown_countdown_s = shutdown_countdown_s
        self._shutdown_tick_s = shutdown_tick_s
        self._snapshot = Snapshot(settings=stored.settings)
        self._ffmpeg_command: str | None = None  # full paths: in-process callers only (M6.6.2)
        self._throttle = EventThrottle(position_interval)
        self._tick_interval = tick_interval
        self._reconnect_policy = reconnect or ReconnectPolicy()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        # Below: actor loop only.
        self._subscribers: list[Subscriber] = []
        self._commands: asyncio.Queue[_Queued] = asyncio.Queue()
        self._created: str | None = None  # the playlist the running _Then command created
        self._stopping = asyncio.Event()
        self._adapter = self._deps.adapter()
        self._devices = DeviceManager(self._deps.discovery(), manual_hosts=manual_hosts)
        self._cache = self._deps.subtitle_cache()
        self._fingerprints = Fingerprinter()
        self._machine = PlaybackMachine()
        self._tools: FfmpegTools | None = None
        self._encoder: tuple[tuple[str, HardwareAccel], EncoderChoice] | None = None
        self._subtitle_worker: EmbeddedSubtitleWorker | None = None
        self._device: Device | None = None
        self._server: MediaServer | None = None
        self._store = self._deps.store()
        self._web = self._deps.web() if self._deps.web is not None else None
        self._web_at: tuple[str, int] | None = None  # where the web listener listens; None: off
        self._extension = self._deps.extension() if self._deps.extension is not None else None
        self._extension_watcher: Callable[[extension_mod.ExtensionState], None] | None = None
        self._relay: LoopbackRelay | None = None
        self._relay_session: RelaySession | None = None
        self._web_sub_paths: dict[tuple[str, int], Path] = {}
        self._web_stream: CapturedStream | None = None  # latest sent stream (in memory only)
        self._playing_web_stream: CapturedStream | None = None  # stream playing on the TV
        self._current_source: PlaybackSource = PlaybackSource.QUEUE
        self._web_phase: WebStreamPhase = WebStreamPhase.IDLE
        self._web_resume: dict[str, WebResume] = {}  # page_key -> resume/watched mirror
        self._web_seek_target: tuple[str, float] | None = None
        self._web_refresh_timeout_s = web_refresh_timeout_s
        self._web_wait_timeout_s = web_wait_timeout_s
        self._web_refresh_used = False
        self._web_refresh_at: float | None = None
        self._web_refresh_resume = False
        self._web_refresh_page_key: str | None = None
        self._web_open_intent: tuple[bool, float | None] | None = None
        self._web_refresh_token = 0
        self._web_refresh_timer: asyncio.TimerHandle | None = None
        self._web_switch_token = 0
        self._web_switch: _WebSwitch | None = None
        self._web_queued_episode_index: int | None = None
        # web-stream steps for the diagnostics bundle (FT2.9): hosts, steps, codes; memory only
        self._web_trace: collections.deque[dict[str, object]] = collections.deque(
            maxlen=WEB_TRACE_SIZE
        )
        self._status_push_queued = False
        self._rng = random.Random()  # noqa: S311  # play order, not security
        self._playlists: dict[str, Playlist] = {}
        self._active: str | None = None  # the playlist the queue plays
        self._memory_ids = 0  # playlist ids without a store
        self._queue: list[PlaylistItem] = []  # the active playlist in play order
        self._index: int | None = None
        self._media: _Media | None = None
        self._choices = PlanChoices()
        self._plan: PlayPlan | None = None
        self._texts: tuple[_Text, ...] = ()
        self._embedded_batch: tuple[str, Path, tuple[SubtitleStream, ...]] | None = None
        self._head_window: _HeadWindow | None = None
        self._added_subtitles: dict[str, tuple[ExternalSubtitle, ...]] = {}  # item id -> added
        self._subtitle_id: str | None = None
        self._delay_ms = 0
        self._sent_style: SubtitleStyle | None = None  # the style the device has (M6.16.3)
        self._style_owed = False  # an ``_OwedStyle`` is queued
        self._served_line: int | None = None  # the position in the tracks of the last LOAD
        self._output: _Output | None = None
        self._output_generation: int | None = None  # machine generation of the output's LOAD
        self._last_status: MediaStatus | None = None
        self._load_task: asyncio.Task[None] | None = None
        self._load_autoplay = True  # autoplay of the last LOAD: in LOADING it is the user's intent
        self._pending_play: bool | None = None  # last Pause/Play pressed in LOADING (M6.18.3)
        self._resume_at: float | None = None  # position kept after a takeover or a lost device
        self._receiver_ours = False  # the last receiver status showed our app
        self._connected = False  # the adapter's last connection event was CONNECTED
        self._stop_owed = False  # Stop while offline with a load: STOP once our app is seen again
        self._reconnect_task: asyncio.Task[None] | None = None
        self._give_up: asyncio.TimerHandle | None = None  # keep_load timer of the current outage
        self._seek_save: asyncio.TimerHandle | None = None  # pending memory write of a seek
        self._seek_target: tuple[str, float] | None = None  # (item, position) of that write
        self._seek_time = 0.0  # monotonic time of that seek
        self._preload: tuple[str, asyncio.Task[_Media | None]] | None = None  # next item (M5.4.2)
        self._subtitle_prefetch: tuple[str, asyncio.Task[None]] | None = None  # idle / next subs
        self._file_choices: dict[str, FileChoices] = {}  # fingerprint -> choices written (M5.3.3)
        self._prefs = FileChoices()  # the current media's remembered choices
        self._watched_marked = False  # the current media's watched mark is written
        self._notes: dict[str, MediaNote] = {}  # fingerprint -> what its rows show (M6.9)
        self._note_paths: dict[Path, str] = {}  # last known path -> fingerprint
        self._exists: dict[Path, bool] = {}  # file there at the last check (M6.9 ``missing``)
        self._checks: set[asyncio.Task[None]] = set()  # running existence and duration checks
        self._duration_seen: set[Path] = set()  # queued for a duration probe once per run
        self._duration_done: set[Path] = set()  # probed (found or not) in this run
        self._duration_todo: collections.deque[Path] = collections.deque()
        self._duration_workers = 0
        self._skips = 0  # unplayable items skipped in a row by the auto-advance (M6.9.3)
        self._last_device: str | None = None  # uuid of the device last connected to (M6.15.2)
        self._auto_device: str | None = None  # connect to it once found; None: not (any more)
        # M6.15.1: (what, monotonic start, BUFFERING seen) of a LOAD or seek until it plays
        self._playing_clock: tuple[str, float, bool] | None = None
        self._sprite: _Sprite | None = None  # the current item's sprite still to make (M8.2)
        self._sprite_task: asyncio.Task[None] | None = None
        self._sprites_swept = False  # leftover ``.partial`` folders removed in this run
        self._profile_task: asyncio.Task[ProfileExport] | None = None  # M9.6 probe running
        self._countdown_task: asyncio.Task[None] | None = None  # M11.21.3 30 s shutdown countdown
        self._countdown_token = 0  # invalidates stale countdown ticks and _CountdownExpired
        self._powering_off = False  # guards duplicate PowerOffNow while power-off is in progress

    @property
    def _resume_on_play(self) -> bool:
        """M5.6.3: on, Play starts the remembered item at its stored position; off, from 0."""
        return self._snapshot.settings.resume_on_play

    # -- any thread --------------------------------------------------------------------

    def start(self, timeout: float = START_TIMEOUT_S) -> None:
        """Start the loop thread and discovery; returns once commands are accepted."""
        if self._thread is not None:
            raise RuntimeError("the core was started already")
        self._thread = threading.Thread(target=self._run, name="core-loop", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            raise TimeoutError("the core did not start in time")
        if self._start_error is not None:
            self._thread.join(timeout)
            raise self._start_error

    def dispatch(self, command: Command, done: Callable[[str | None], None] | None = None) -> bool:
        """Queue ``command``; returns at once. False: the core is not running (dropped).

        ``done`` runs on the core thread once the command has run, with the id of the playlist
        it created (``CreatePlaylist``, an import into a new playlist) or None (none, or it
        failed: its error comes as an event). It is not called when the core stops first."""
        if not isinstance(command, Command):
            raise TypeError("dispatch() takes a Command")
        loop = self._loop
        item: _Queued = command if done is None else _Then(command, done)
        return loop is not None and post_to_loop(loop, self._commands.put_nowait, item)

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """Call ``callback`` with the snapshot, then with every event; returns ``unsubscribe``.

        The callback runs on the core thread: it must return quickly and hand the event to its
        own thread (a queued Qt signal, ``call_soon_threadsafe``). An exception it raises is
        logged and does not stop the other subscribers.
        """
        loop = self._loop
        if loop is None or not self._ready.is_set() or self._stopping.is_set() or loop.is_closed():
            raise RuntimeError("the core is not running")

        def add() -> None:
            self._deliver(callback, self._snapshot)
            self._subscribers.append(callback)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

        def unsubscribe() -> None:
            post_to_loop(loop, remove)

        post_to_loop(loop, add)
        return unsubscribe

    def snapshot(self) -> Snapshot:
        """The latest snapshot (immutable; replaced, never changed, by the core thread)."""
        return self._snapshot

    def ffmpeg_command(self) -> str | None:
        """The ffmpeg command of ``snapshot().plan`` with full paths (secrets masked), for the
        desktop "Why transcoding?" panel; None when ``plan.command`` is None (decision
        2026-11-18, M4.6). In-process callers only: it never goes into an event, the snapshot,
        a log at INFO or a web response. Like :meth:`snapshot` it is replaced, never changed."""
        return self._ffmpeg_command

    def web_pin(self) -> str:
        """The web interface PIN (``""``: none yet), for the desktop's web interface dialog.
        In-process callers only: never in an event, the snapshot, a log or a web response."""
        return self._web_pin

    def extension_state(self) -> extension_mod.ExtensionState | None:
        """The browser extension listener's state, for the desktop (FT2.3); None: this core has
        no extension listener. In-process callers only: it holds the pairing code while a request
        waits. Atomic read, like :meth:`snapshot`."""
        return None if self._extension is None else self._extension.state

    def watch_extension(
        self, callback: Callable[[extension_mod.ExtensionState], None] | None
    ) -> None:
        """Call ``callback(state)`` on the core thread after every extension state change (None:
        stop). One watcher (the desktop bridge); it must hand over to its own thread."""
        self._extension_watcher = callback

    def web_stream_poster(self) -> CapturedImage | None:
        """The latest web stream's poster bytes (memory only; in-process callers: the desktop and
        the web image route, never an event or the snapshot)."""
        stream = self._web_stream
        return None if stream is None else stream.poster

    def web_stream_favicon(self) -> CapturedImage | None:
        """The latest web stream's site favicon bytes (memory only; in-process callers: the desktop
        and the web image route, never an event or the snapshot)."""
        stream = self._web_stream
        return None if stream is None else stream.favicon

    def web_stream_page_url(self, episode_index: int | None = None) -> str | None:
        """Page URL of the current web stream or one episode (Qt-only: never in snapshots)."""
        stream = self._web_stream
        if stream is None:
            return None
        if episode_index is None:
            return stream.page_url
        if 0 <= episode_index < len(stream.episodes):
            return stream.episodes[episode_index].url
        return None

    def answer_extension_pairing(self, allow: bool) -> bool:
        """The user's Allow / Don't allow for the waiting pairing request; False: not running."""
        return self._on_extension(lambda listener: listener.answer(allow))

    def disconnect_extension(self) -> bool:
        """Forget the paired browser extension (its token stops working); False: not running."""
        return self._on_extension(lambda listener: listener.disconnect())

    def _on_extension(
        self, work: Callable[[extension_mod.ExtensionListener], Coroutine[Any, Any, None]]
    ) -> bool:
        loop, listener = self._loop, self._extension
        if loop is None or listener is None or loop.is_closed() or self._stopping.is_set():
            return False
        try:
            asyncio.run_coroutine_threadsafe(work(listener), loop)
        except RuntimeError:  # the loop closed meanwhile
            return False
        return True

    def web_address(self) -> tuple[str, int] | None:
        """``(bind, port)`` the web listener listens at; None: not listening (off, or it could
        not start). For the desktop dialog and ``serve`` (M7.16); in-process callers only."""
        return self._web_at

    def playlist_export(self, playlist_id: str) -> tuple[str, str] | None:
        """``(name, M3U8 text)`` of the playlist from its stored items, entries as file names
        only (``playlist_files.format_m3u_names``), for the web download (M7.8.4); None: no
        playlist has this id. Writes nothing. Call it on the core thread (the web listener runs
        there): it reads the core's playlists."""
        pl = self._playlists.get(playlist_id)
        return None if pl is None else (pl.name, playlist_files.format_m3u_names(pl.items))

    async def diagnostics(self) -> bytes:
        """The diagnostics bundle (M8.4, ``core/diagnostics.py``): the zip bytes, personal paths,
        secrets and addresses redacted. Call it on the core thread (the web listener runs there);
        other threads use :meth:`diagnostics_bundle`. ffprobe runs again on the current item so
        the bundle has its document even when its load failed."""
        snapshot, device = self._snapshot, self._device
        item = (
            self._queue[self._index]
            if self._current_source is PlaybackSource.QUEUE and self._index is not None
            else None
        )
        probe_part: Any = None
        version = None if self._tools is None else self._tools.version
        if item is not None:
            try:
                tools = await self._get_tools()
                version = tools.version
                probe_part = await probe_document(item.path, ffprobe=tools.ffprobe)
            except ChromecastPlaylistError as exc:
                probe_part = exc.code
        dirs = {i.path.parent for pl in self._playlists.values() for i in pl.items}
        s = snapshot.settings
        dirs.update(Path(p) for p in (s.ffmpeg_path, s.temp_dir, *s.web_roots) if p)
        device_part = (
            None
            if device is None
            else diagnostics.device_info(
                device.info.model,
                device.info.cast_type,
                device.profile,
                device.profile_source.value,
            )
        )
        log.info("diagnostics bundle requested")
        return await asyncio.to_thread(
            diagnostics.build_bundle,
            snapshot=snapshot,
            probe=probe_part,
            device=device_part,
            ffmpeg_version=version,
            log_dir=paths.log_dir(),
            home=Path.home(),
            dirs=dirs,
            secrets=(self._web_pin,),
            web_trace=tuple(self._web_trace),
        )

    def diagnostics_bundle(self, timeout: float = DIAGNOSTICS_TIMEOUT_S) -> bytes:
        """:meth:`diagnostics` from another thread (the desktop's worker); blocks. Raises
        ``RuntimeError`` when the core is not running, ``TimeoutError`` after ``timeout``."""
        if self._thread is not None and threading.current_thread() is self._thread:
            raise RuntimeError("diagnostics_bundle() cannot run on the core thread")
        loop = self._loop
        if loop is None or self._stopping.is_set() or loop.is_closed():
            raise RuntimeError("the core is not running")
        return asyncio.run_coroutine_threadsafe(self.diagnostics(), loop).result(timeout)

    async def run_profile_probe(
        self, device_uuid: str, ask: profile_probe.Ask | None = None
    ) -> ProfileExport:
        """Run the device profile probe (M9.6) on a known device; on the core thread. It uses
        its own adapter connection and media server: disconnect the core from that device first
        (``SelectDevice(None)``). One probe at a time; cancelled by a shutdown."""
        device = self._devices.get(device_uuid)
        if device is None:
            raise DeviceNotFoundError("no device has that uuid")
        if self._profile_task is not None:
            raise ProfileProbeError("a device profile probe is already running")
        tools = await self._get_tools()
        task = asyncio.create_task(
            profile_probe.profile_device(
                device,
                adapter=self._deps.adapter(),
                server=self._deps.server(device),
                ffmpeg=tools.ffmpeg,
                ask=ask,
                firmware=self._deps.firmware,
                load_wait_s=profile_probe.LOAD_WAIT_S,
                play_s=profile_probe.PLAY_WAIT_S,
            ),
            name="profile-probe",
        )
        self._profile_task = task
        try:
            return await task
        finally:
            self._profile_task = None

    def profile_device(
        self, device_uuid: str, ask: profile_probe.Ask | None = None
    ) -> ProfileExport:
        """:meth:`run_profile_probe` from another thread (the desktop's worker); blocks until the
        probe ends. Raises ``RuntimeError`` (core not running), a core error, or
        ``concurrent.futures.CancelledError`` when the core shuts down meanwhile."""
        if self._thread is not None and threading.current_thread() is self._thread:
            raise RuntimeError("profile_device() cannot run on the core thread")
        loop = self._loop
        if loop is None or self._stopping.is_set() or loop.is_closed():
            raise RuntimeError("the core is not running")
        return asyncio.run_coroutine_threadsafe(
            self.run_profile_probe(device_uuid, ask), loop
        ).result()

    async def _cancel_profile(self) -> None:
        task = self._profile_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def flush(self, timeout: float = SHUTDOWN_TIMEOUT_S) -> bool:
        """Block until every command dispatched before this call has run (a ``Stop`` before a
        ``shutdown``, so its device STOP is sent). False: the core is not running, or timeout."""
        if self._thread is not None and threading.current_thread() is self._thread:
            raise RuntimeError("flush() cannot run on the core thread")
        loop, done = self._loop, threading.Event()
        if loop is None or self._stopping.is_set():
            return False
        return post_to_loop(loop, self._commands.put_nowait, _Flush(done)) and done.wait(timeout)

    def shutdown(self, timeout: float = SHUTDOWN_TIMEOUT_S) -> None:
        """Stop jobs, close servers, disconnect, end the loop and join the thread. Idempotent."""
        thread = self._thread
        if thread is None:
            return
        if threading.current_thread() is thread:
            raise RuntimeError("shutdown() cannot run on the core thread")
        loop = self._loop
        if loop is not None:
            post_to_loop(loop, self._stopping.set)
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("the core did not stop in time")

    # -- loop lifecycle ----------------------------------------------------------------

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as exc:
            if self._ready.is_set():
                log.exception("the core loop crashed")
            else:
                self._start_error = exc
        finally:
            self._ready.set()

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        await self._load_playlists()
        await self._load_devices()
        await self._probe_power()
        self._adapter.set_listener(self._on_cast_event)
        await self._devices.start(self._on_device_event)
        worker = asyncio.create_task(self._work(), name="core-commands")
        ticker = asyncio.create_task(self._tick(), name="core-ticker")
        saver = asyncio.create_task(self._autosave(), name="core-autosave")
        await self._guarded(self._start_web, "web start")  # a taken port must not stop the core
        await self._start_extension()
        self._ready.set()
        try:
            await self._stopping.wait()
        finally:
            worker.cancel()
            ticker.cancel()
            saver.cancel()
            await asyncio.gather(worker, ticker, saver, return_exceptions=True)
            await self._close()

    async def _close(self) -> None:
        """M4.3.4 order: jobs, servers, device connection, discovery."""
        steps: list[tuple[str, Callable[[], Awaitable[object]]]] = [
            ("power countdown", self._cancel_countdown),
            ("web interface", functools.partial(self._move_web, None)),
            ("extension listener", self._stop_extension),
            ("web refresh", self._cancel_web_refresh_async),
            ("remember", self._remember_here),
            ("subtitle prefetch", self._cancel_subtitle_prefetch),
            ("preload", self._cancel_preload),
            ("path checks", self._cancel_checks),
            ("load", self._cancel_load),
            ("on quit", self._apply_on_quit),
            ("thumbnails", self._stop_sprite),
            ("device profile", self._cancel_profile),
            ("reconnect", self._cancel_reconnect),
            ("jobs", self._drop_output),
            ("subtitle jobs", self._close_subtitle_worker),
            ("webstream relay", self._stop_relay),
            ("media server", self._close_server),
            ("device", lambda: _quietly(self._adapter.disconnect())),
            ("discovery", self._devices.stop),
            ("store", self._close_store),
        ]
        for what, step in steps:
            try:
                await step()
            except Exception:
                log.exception("shutdown step failed: %s", what)
        self._adapter.set_listener(None)
        # a cancelled load can leave a shielded job stop running: let it finish its cleanup
        others = asyncio.all_tasks() - {asyncio.current_task()}
        leftover = list((await asyncio.wait(others, timeout=CLEANUP_WAIT_S))[1]) if others else []
        if leftover:
            names = sorted(getattr(t.get_coro(), "__qualname__", "?") for t in leftover)
            log.warning("tasks still running after the shutdown: %s", ", ".join(names))
        log.info("core stopped")

    async def _apply_on_quit(self) -> None:
        """The ``on_quit`` setting (M8.3.2): STOP our session on the device, or leave it."""
        ours = self._machine.state in _SESSION_STATES or self._machine.state is PlayerState.LOADING
        if self._device is None or not ours:
            return  # nothing of ours plays (idle, offline, or another app took over)
        if self._snapshot.settings.on_quit is OnQuit.LEAVE_PLAYING:
            log.info("on quit: leaving the device playing")
            return
        log.info("on quit: stopping the device")
        await _quietly(self._adapter.stop())

    async def _close_subtitle_worker(self) -> None:
        if self._subtitle_worker is not None:
            await self._subtitle_worker.close()

    async def _close_store(self) -> None:
        if self._store is not None:
            await self._store.close()

    async def _start_web(self) -> None:
        """At start: make a PIN if the interface is on without one, then listen."""
        if self._web is None:
            return
        settings = self._snapshot.settings
        if settings.web_interface_enabled and not self._web_pin:
            self._web_pin = settings_mod.generate_pin()
            if self._settings_file is not None:
                stored = settings_mod.StoredSettings(settings, self._web_pin)
                try:
                    await asyncio.to_thread(settings_mod.save_settings, self._settings_file, stored)
                except ChromecastPlaylistError as exc:  # kept in memory for this run
                    log.warning("the new web PIN cannot be saved: %s", exc.code)
        await self._web.set_pin(self._web_pin)
        await self._move_web(_web_address(settings))

    async def _move_web(self, address: tuple[str, int] | None) -> None:
        """Make the web listener listen at ``address`` (None: stopped). A failed start leaves
        it stopped."""
        if self._web is None or address == self._web_at:
            return
        if self._web_at is not None:
            self._web_at = None
            await self._web.stop()
        if address is not None:
            await self._web.start(*address)
            self._web_at = address

    async def _start_extension(self) -> None:
        """At start: the stored pairing, then listen. A failure is logged and the core runs on;
        the desktop reads it from ``extension_state().listening``."""
        listener = self._extension
        if listener is None:
            return
        listener.watcher = self._on_extension_state
        listener.on_stream = self._on_extension_stream
        listener.on_event = self._on_extension_event
        pairing = None
        if self._store is not None:
            try:
                pairing = await self._store.run(extension_mod.load_pairing)
            except ChromecastPlaylistError as exc:
                log.warning("the browser extension pairing cannot be read: %s", exc.code)
        try:
            await listener.start(pairing, self._save_pairing)
        except ChromecastPlaylistError as exc:
            log.warning("browser extension listener start failed: %s", exc.code)
        self._emit_web_stream()

    def _on_extension_state(self, state: extension_mod.ExtensionState) -> None:
        """Forward extension state to both the snapshot's ``web_stream`` section and Qt."""
        sw = self._web_switch
        if sw is not None:
            if state.browser is None:
                # Unpaired while waiting -> cancel cleanly.
                if sw.timer is not None:
                    sw.timer.cancel()
                self._web_switch = None
                self._web_phase = (
                    WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
                )
                self._error(WebStreamNotConnectedError.code)
            elif not state.online or not state.enabled:
                if self._web_phase in (
                    WebStreamPhase.SWITCHING,
                    WebStreamPhase.NEEDS_CLICK,
                    WebStreamPhase.NEEDS_TAB,
                ):
                    sw.awaiting_reconnect = True
                    sw.step = None
                    self._web_phase = WebStreamPhase.NEEDS_BROWSER
            elif sw.awaiting_reconnect or sw.follow_tab:
                self._commands.put_nowait(_WebStreamExtensionReady())
        self._emit_web_stream()
        if state.online and state.enabled:
            self._schedule_extension_status()
        if self._web_phase is WebStreamPhase.REFRESHING and (not state.online or not state.enabled):
            self._commands.put_nowait(_WebStreamRefreshTimeout(self._web_refresh_token))
        watcher = self._extension_watcher
        if watcher is not None:
            watcher(state)

    def _on_extension_stream(self, stream: CapturedStream) -> None:
        """Accept a captured stream on the actor loop and hand it to the command worker."""
        self._commands.put_nowait(_WebStreamReceived(stream))

    def _on_extension_event(self, kind: str, data: Mapping[str, object]) -> None:
        """Queue a ``switch_progress`` or ``switch_status`` frame onto the command worker."""
        self._commands.put_nowait(_WebStreamExtensionEvent(kind, dict(data)))

    async def _ensure_relay(self) -> LoopbackRelay:
        if self._relay is None:
            self._relay = self._deps.relay() if self._deps.relay is not None else LoopbackRelay()
        if not self._relay.running:
            await self._relay.start()
        return self._relay

    async def _stop_relay(self) -> None:
        relay, self._relay = self._relay, None
        self._relay_session = None
        self._web_sub_paths.clear()
        if relay is not None:
            await relay.stop()

    async def _cancel_web_refresh_async(self) -> None:
        self._cancel_web_refresh()
        await self._cancel_web_switch(notify=False)

    async def _save_pairing(self, pairing: extension_mod.Pairing | None) -> None:
        if self._store is not None:
            await self._store.run(lambda conn: extension_mod.save_pairing(conn, pairing))

    async def _stop_extension(self) -> None:
        if self._extension is not None:
            await self._extension.stop()

    async def _close_server(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            await server.stop()

    # -- commands ----------------------------------------------------------------------

    async def _work(self) -> None:
        while True:
            command = await self._commands.get()
            await self._guarded(functools.partial(self._handle, command), type(command).__name__)

    async def _guarded(self, work: Callable[[], Awaitable[None]], what: str) -> None:
        try:
            await work()  # created here: a task cancelled before its first step drops nothing
        except ChromecastPlaylistError as exc:
            log.warning("%s failed: %s", what, exc.code)
            self._error(exc.code, detail=exc.detail)
        except Exception:
            log.exception("%s failed", what)
            self._error(ChromecastPlaylistError.code)

    async def _handle(self, command: _Queued) -> None:
        match command:
            case _OwedStop():
                await self._pay_owed_stop()
            case _OwedStyle():
                self._style_owed = False
                await self._send_style(trusted=True)
            case _EncoderFailed(stream=failed):
                output = self._output
                if output is not None and output.stream is failed and self._encoder_fallback():
                    await self._reload_at(self._position_now())
            case _OwedPress(play=play):
                state = self._machine.state
                if state in _SESSION_STATES or state is PlayerState.LOADING:
                    await (self._play() if play else self._pause())
            case _Flush(done=done):
                done.set()
            case _Then(command=inner, done=then):
                self._created = None
                try:
                    await self._handle(inner)
                finally:
                    created, self._created = self._created, None
                    then(created)
            case LoadEnded():
                await self._load_ended(command)
            case _Resync():
                await self._resync()
            case _SeekSave():
                self._seek_save = None
                if self._seek_target is not None:
                    await self._remember(*self._seek_target)
                elif self._web_seek_target is not None:
                    key, target = self._web_seek_target
                    dur = self._duration()
                    await self._save_web_resume(
                        key, target, dur, watched=self._resume_rule.near_end(target, dur)
                    )
            case _WebStreamReceived(stream=stream):
                await self._handle_web_stream_received(stream)
            case _WebStreamExpired(token=token):
                if self._relay_session is not None and self._relay_session.token == token:
                    await self._handle_web_stream_expired()
            case _WebStreamRelayFailed(token=token, code=code):
                if self._relay_session is not None and self._relay_session.token == token:
                    await self._handle_web_stream_relay_failed(code)
            case _WebStreamRefreshTimeout(token=token):
                if (
                    self._web_phase is WebStreamPhase.REFRESHING
                    and token == self._web_refresh_token
                ):
                    self._cancel_web_refresh()
                    self._web_phase = (
                        WebStreamPhase.READY
                        if self._web_stream is not None
                        else WebStreamPhase.IDLE
                    )
                    self._emit_web_stream()
                    self._error(WebStreamExpiredError.code)
            case _WebStreamSwitchTimeout(token=token):
                await self._handle_web_switch_timeout(token)
            case _WebStreamExtensionEvent(kind=kind, data=data):
                await self._handle_web_extension_event(kind, data)
            case _WebStreamExtensionReady():
                await self._handle_web_extension_ready()
            case _WebStreamPushStatus():
                self._status_push_queued = False
                await self._push_extension_status()
            case _PeriodicSave():
                if self._machine.state is PlayerState.PLAYING:
                    await self._remember_here(quiet=True)  # rows follow at pause, stop, seek
            case _AutoConnect(uuid=device_uuid):
                await self._auto_connect(device_uuid)
            case _CountdownExpired(token=token):
                if token == self._countdown_token:
                    self._countdown_task = None
                    await self._power_off(clear_countdown_before=False)
            case _ReloadFullSubtitles(generation=generation):
                head = self._head_window
                if (
                    head is not None
                    and generation == self._output_generation
                    and self._machine.state in _SESSION_STATES
                    and self._subtitle_id in head.cached_ids
                ):
                    if head.full_served and self._subtitle_id == head.full_id:
                        head.full_shown = True
                        log.info("switching to the full subtitle track without a reload")
                        await self._adapter.set_active_tracks(self._active_cast_ids())
                    else:
                        await self._reload_at(self._position_now())
            case _Skip(item_id=item_id):
                index = next((i for i, x in enumerate(self._queue) if x.item_id == item_id), None)
                if index is not None and not self._loading() and not self._machine.has_load:
                    await self._play_index(index, auto=True)
            case _Released(code=code):
                self._pending_play = None
                self._cancel_web_refresh()
                had_switch = self._web_switch is not None
                await self._cancel_web_switch(notify=True)
                self._web_open_intent = None
                await self._remember_here()  # takeover, device lost: the kept position (M5.8.5)
                await self._cancel_subtitle_prefetch()
                await self._cancel_load()
                await self._drop_output()
                if self._subtitle_worker is not None:
                    await self._subtitle_worker.cancel_other(None)
                if (
                    self._current_source is PlaybackSource.WEB_STREAM
                    or self._web_phase is WebStreamPhase.REFRESHING
                    or had_switch
                ):
                    self._web_phase = (
                        WebStreamPhase.READY
                        if self._web_stream is not None
                        else WebStreamPhase.IDLE
                    )
                    self._emit_web_stream()
                self._error(code)
            case Play():
                await self._cancel_countdown()
                await self._play()
            case PlayWebStream(resume=use_resume):
                await self._cancel_countdown()
                await self._play_web_stream(resume=use_resume)
            case PlayWebEpisode(index=index):
                await self._cancel_countdown()
                await self._play_web_episode(index)
            case ShowEpisodeTab():
                await self._show_episode_tab()
            case ClearWebStream():
                await self._clear_web_stream()
            case CancelWebStreamWait():
                await self._cancel_web_stream_wait()
            case UpdateSettings():
                await self._update_settings(command)
            case PowerOffNow():
                await self._power_off(clear_countdown_before=True)
            case SetShutdownAfterCurrent(enabled=enabled):
                self._set_shutdown_after_current(enabled)
            case CancelPendingShutdown():
                await self._cancel_countdown()
            case Pause():
                await self._pause()
            case Stop():
                here = self._here()
                web_here = self._web_here()
                await self._stop()
                await self._remember_here(here, web_here=web_here)
            case Seek(position=position):
                self._seek_later(await self._seek(position))
            case Next():
                await self._cancel_countdown()
                await self._step(+1)
            case Previous():
                await self._cancel_countdown()
                await self._step(-1)
            case SetVolume(level=level):
                await self._adapter.set_volume(level)
            case SetMuted(muted=muted):
                await self._adapter.set_muted(muted)
            case SelectDevice(uuid=device_uuid):
                await self._select_device(device_uuid)
            case AddManualDevice(host=host):
                host = self._devices.check_new_host(host)  # ManualHostError: manual_host_invalid
                await self._store_devices(device_manager.save_manual_host, host)
                self._devices.add_manual_host(host)
                self._emit_devices()
            case RemoveManualDevice(host=host):
                host = device_manager.normalize_manual_host(host)
                await self._store_devices(device_manager.delete_manual_host, host)
                self._devices.remove_manual_host(host)
                self._emit_devices()
            case SetProfileOverride(uuid=device_uuid, profile_id=profile_id):
                if self._devices.get(device_uuid) is None:
                    raise DeviceNotFoundError("no device with this uuid is known")
                profile_id = device_manager.canonical_profile(profile_id)  # unknown_profile
                await self._store_devices(
                    device_manager.save_profile_override, device_uuid, profile_id
                )
                self._devices.set_profile_override(device_uuid, profile_id)
            case LoadFiles(paths=paths, start_index=start):
                await self._cancel_countdown()
                await self._load_files(paths, start)
            case PlayItem(item_id=item_id, resume=resume):
                await self._cancel_countdown()
                await self._play_item(item_id, resume)
            case SelectAudio(track_id=track_id):
                await self._select_audio(track_id)
            case SelectSubtitle(track_id=track_id):
                await self._select_subtitle(track_id)
            case SetSubtitleDelay(delay_ms=delay_ms):
                await self._set_delay(delay_ms)
            case AddExternalSubtitle(item_id=item_id, path=path):
                await self._add_subtitle(item_id, path)
            case Reload():
                await self._cancel_countdown()
                self._require_media()
                await self._reload_at(self._position_now())
            case CreatePlaylist(name=name):
                await self._create_playlist(name.strip())
            case DeletePlaylist(playlist_id=playlist_id):
                await self._delete_playlist(playlist_id)
            case ImportFolder(path=path, playlist_id=pid, recursive=recursive):
                if pid is not None:
                    self._playlist(pid)  # unknown id: fail before the walk
                scan = functools.partial(playlist_files.scan_folder, path, recursive=recursive)
                found = await asyncio.to_thread(scan)
                name = playlist_files.playlist_name(path, folder=True)
                await self._import([playlists.new_item(p) for p in found], pid, name)
            case ImportM3U(path=path, playlist_id=pid):
                if pid is not None:
                    self._playlist(pid)
                items = await asyncio.to_thread(playlist_files.read_m3u, path)
                await self._import(items, pid, playlist_files.playlist_name(path, folder=False))
            case ExportM3U(playlist_id=pid, path=path):
                stored = self._playlist(pid).items  # the stored items: snapshots carry no paths
                await asyncio.to_thread(playlist_files.write_m3u, stored, path)
                log.info("exported a playlist of %d items as M3U", len(stored))
            case _:
                await self._edit_playlist(command)

    async def _edit_playlist(self, command: _Queued) -> None:
        """The playlist commands that change one playlist."""
        match command:
            case RenamePlaylist(playlist_id=pid, name=name):
                pl = self._playlist(pid)
                await self._save(dataclasses.replace(pl, name=name.strip()))
            case AddItems(paths=paths, playlist_id=pid, before=before):
                pl = await self._target(pid)
                items = [playlists.new_item(Path(p)) for p in paths]
                current = self._current_in(pl)
                await self._save(
                    playlists.add(pl, items, before=before, current=current, rng=self._rng)
                )
            case PlayNext(paths=paths):
                pl = await self._target(None)
                items = [playlists.new_item(Path(p)) for p in paths]
                await self._save(playlists.play_next(pl, items, self._current_in(pl)))
            case RemoveItems(item_ids=item_ids, playlist_id=pid):
                await self._save(playlists.remove(self._playlist(pid), item_ids))
            case MoveItems(item_ids=item_ids, before=before, playlist_id=pid):
                await self._save(playlists.move(self._playlist(pid), item_ids, before))
            case SortPlaylist(key=key, playlist_id=pid):
                pl = self._playlist(pid)
                # by the row's duration: a played or probed file has one in its note (M7.23)
                await self._save(
                    playlists.sort_items(pl, key, lambda i: self._entry(pl, i).duration)
                )
            case DedupePlaylist(playlist_id=pid):
                pl = self._playlist(pid)
                await self._save(playlists.remove(pl, playlists.duplicate_ids(pl.items)))
            case RemoveWatched(playlist_id=pid):
                pl = self._playlist(pid)
                await self._save(playlists.remove(pl, await self._watched_ids(pl)))
            case SetShuffle(enabled=enabled, playlist_id=pid):
                pl = self._playlist(pid)
                current = self._current_in(pl)
                await self._save(playlists.set_shuffle(pl, enabled, current, self._rng))
            case SetRepeat(mode=mode, playlist_id=pid):
                await self._save(dataclasses.replace(self._playlist(pid), repeat=mode))
            case _:
                raise InvalidDataError("unknown command")

    async def _update_settings(self, command: UpdateSettings) -> None:
        """Check the changed values together, save, then publish (M5.6.2). A failed check or
        save changes nothing."""
        changes = {
            f.name: value
            for f in dataclasses.fields(command)
            if (value := getattr(command, f.name)) is not None
        }
        pin = settings_mod.check_pin(changes.pop("web_pin", self._web_pin))
        old = self._snapshot.settings
        new = settings_mod.validate(dataclasses.replace(old, **changes))
        if new.web_interface_enabled and not pin:
            pin = settings_mod.generate_pin()  # M7.4.1: never on without a PIN
        file = self._settings_file
        base = file.parent if file is not None else paths.config_dir()
        await asyncio.to_thread(settings_mod.check_paths, old, new, base)
        listening = self._web_at
        try:
            await self._move_web(_web_address(new))
            if file is not None and (new, pin) != (old, self._web_pin):
                await asyncio.to_thread(
                    settings_mod.save_settings, file, settings_mod.StoredSettings(new, pin)
                )
        except Exception:
            try:  # nothing changes: back to where it listened (the old port may be gone now)
                await self._move_web(listening)
            except ChromecastPlaylistError as exc:
                log.warning("the web interface could not listen again: %s", exc.code)
            raise
        if pin != self._web_pin and self._web is not None:
            await self._web.set_pin(pin)
        self._web_pin = pin
        if new.ffmpeg_path != old.ffmpeg_path:
            self._tools = None  # the next lookup uses the new path (M6.11.1)
        if new != old:
            log.info("settings changed: %s", ", ".join(sorted(changes)))  # names only
            self._emit(SettingsChanged(new))
            if (
                new.web_stream_auto_next != old.web_stream_auto_next
                or new.web_stream_show_tab != old.web_stream_show_tab
            ):
                self._schedule_extension_status()
        if new.subtitle_style == old.subtitle_style:
            return
        state = self._machine.state
        # LOADING: require an active output generation so changing position_percent during
        # begin_preparing() (before _prepare() runs) does not reload at the previous item's time
        live = state in _SESSION_STATES or state is PlayerState.LOADING
        moved = new.subtitle_style.position_percent != old.subtitle_style.position_percent
        if (
            moved
            and live
            and self._output is not None
            and self._output_generation is not None
            and self._plan is not None
            and self._active_cast_ids()
        ):
            # the position is in the cues (M6.16.3): reload with them rewritten, as for a delay;
            # the reload's LOAD carries the whole new style
            await self._reload_at(self._position_now())
        else:  # restyle what plays now (M3.4.2); the next LOAD carries it anyway
            await self._send_style(trusted=state in _SESSION_STATES and not self._loading())

    async def _send_style(self, *, trusted: bool) -> None:
        """Send the setting's style live (``EDIT_TRACKS_INFO``). ``trusted`` False (mid-load):
        the edit may reach the old session, so the first status of the new output sends it again
        (``_OwedStyle``)."""
        style = self._snapshot.settings.subtitle_style
        if self._output is None or not self._texts or style == self._sent_style:
            return
        try:
            await self._adapter.set_text_style(style)
            if trusted:
                self._sent_style = style
        except ChromecastPlaylistError as exc:
            log.warning("subtitle style not applied on the device (%s)", exc.code)

    async def _pause(self) -> None:
        state = self._machine.state
        if state is PlayerState.LOADING:
            self._pending_play = False  # applied when the load lands (M6.18.3)
        elif state in (PlayerState.BUFFERING, PlayerState.PLAYING):
            await self._adapter.pause()
            await self._remember_here()

    async def _play(self) -> None:
        state = self._machine.state
        if state is PlayerState.LOADING:
            self._pending_play = True  # applied when the load lands (M6.18.3)
        elif state is PlayerState.PAUSED:
            await self._adapter.play()
        elif state not in _BUSY_STATES:
            if self._current_source is PlaybackSource.WEB_STREAM:
                if self._resume_at is not None:
                    at = self._resume_at if self._resume_on_play else 0.0
                    self._resume_at = None
                    await self._play_web_stream(resume=False, start_at=at)
                    return
                if self._web_stream is not None:
                    await self._play_web_stream(resume=self._resume_on_play)
                    return
                raise WebStreamNotReadyError("no web stream to play")
            if self._resume_at is not None and self._media is not None:
                # back from a takeover or a lost device; resume_on_play off: from 0 (M5.6.4)
                await self._reload_at(self._resume_at if self._resume_on_play else 0.0)
                return
            if not self._queue:
                raise NothingLoadedError("nothing to play")
            index = self._index if self._index is not None else self._remembered_index()
            index = 0 if index is None else index
            pl = self._playlists[self._active] if self._active is not None else None
            same = pl is not None and self._queue[index].item_id == pl.remembered
            if same and pl is not None and self._resume_on_play:
                await self._play_index(index, pl.remembered_at, resume=True)
            else:  # off: the stored position stays for when the setting is on again (M5.6.5)
                await self._play_index(index, remember=not same)

    async def _stop(self) -> None:
        self._resume_at = self._pending_play = None
        self._cancel_web_refresh()
        await self._cancel_web_switch(notify=True)
        self._web_open_intent = None
        await self._cancel_subtitle_prefetch()
        await self._cancel_load()
        await self._end_session()
        self._emit_media(clear=True)
        if self._subtitle_worker is not None:
            await self._subtitle_worker.cancel_other(None)
        if self._current_source is PlaybackSource.WEB_STREAM:
            self._web_phase = (
                WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
            )
            self._emit_web_stream()

    async def _end_session(self) -> None:
        """Idle the machine, STOP the device if a session is on, drop the output."""
        on_device = (
            self._machine.state in _SESSION_STATES or self._machine.state is PlayerState.LOADING
        )
        if self._machine.state in _OFFLINE and self._machine.has_load:
            self._stop_owed = True  # the device plays on through the outage: STOP it once back
        self._playing_clock = None  # the device's IDLE after this is stale: no timing line
        self._machine.cancel()
        self._sync_state()
        try:
            if on_device:
                await self._adapter.stop()
        finally:
            await self._drop_output()

    async def _pay_owed_stop(self) -> None:
        """STOP the device for a Stop made while offline, unless a new load has started since."""
        if not self._stop_owed or self._loading() or self._machine.has_load:
            return
        self._stop_owed = False
        log.info("sending the stop owed from the outage")
        await _quietly(self._adapter.stop())

    async def _seek(self, position: float) -> float:
        """Seek the current item; returns the clamped target."""
        media = self._require_media()
        target = TimelineMapper(0.0, media.info.duration).clamp(position)
        output = self._output
        head = self._head_window
        # M11.30: only a target the shown head track does not cover reloads; full tracks being
        # cached is no reason (the window-end switch picks them up), so an ordinary seek is a SEEK
        need_reload = (
            head is not None
            and self._subtitle_id in head.head_files
            and not (head.full_shown and self._subtitle_id == head.full_id)
            and not head.start_s <= target < head.end_s
        )
        if (
            output is not None
            and output.url is not None
            and self._machine.state in _SESSION_STATES
            and not need_reload
        ):
            if self._machine.state is not PlayerState.PAUSED:
                self._playing_clock = ("seek", time.monotonic(), False)
            await self._adapter.seek(target)  # a complete ranged file: the device seeks itself
        else:
            await self._reload_at(target)
        return target

    def _seek_later(self, target: float) -> None:
        """Remember a seek target after ``SEEK_SAVE_DELAY_S``; a newer seek or any other memory
        write replaces it, so a burst of seeks costs one write."""
        self._drop_seek_save()
        if self._current_source is PlaybackSource.WEB_STREAM:
            key = None if self._media is None else self._media.web_page_key
            if key is None:
                return
            self._web_seek_target, self._seek_time = (key, target), time.monotonic()
            self._seek_save = asyncio.get_running_loop().call_later(
                SEEK_SAVE_DELAY_S, self._commands.put_nowait, _SeekSave()
            )
            return
        current = self._loaded_current()
        if current is None:
            return
        self._seek_target, self._seek_time = (current, target), time.monotonic()
        self._seek_save = asyncio.get_running_loop().call_later(
            SEEK_SAVE_DELAY_S, self._commands.put_nowait, _SeekSave()
        )

    def _drop_seek_save(self) -> None:
        self._cancel_seek_save()
        self._seek_target = None
        self._web_seek_target = None

    def _cancel_seek_save(self) -> None:
        if self._seek_save is not None:
            self._seek_save.cancel()
        self._seek_save = None

    def _seek_reached(self, position: float) -> bool:
        """``position`` (from the device) is at the seek target, or past it by no more than the
        time since the seek: the device has done the seek. An older report (before or after the
        target) is not (M5.4.5)."""
        target = (
            self._web_seek_target
            if self._current_source is PlaybackSource.WEB_STREAM
            else self._seek_target
        )
        if target is None:
            return False
        ahead = position - target[1]
        elapsed = time.monotonic() - self._seek_time
        return -SEEK_REACHED_SLACK_S <= ahead <= elapsed + SEEK_REACHED_SLACK_S

    async def _step(self, delta: int) -> None:
        if self._current_source is PlaybackSource.WEB_STREAM:
            await self._step_web_episode(delta)
            return
        if not self._queue:
            raise NothingLoadedError("the queue is empty")
        target = self._step_target(delta)
        if target is not None:
            await self._play_index(target)

    def _step_target(self, delta: int, *, auto: bool = False) -> int | None:
        """Queue position of Next/Previous (``auto``: the advance at the end of an item)."""
        active = self._playlists[self._active] if self._active is not None else None
        repeat = playlists.RepeatMode.OFF if active is None else active.repeat
        return playlists.step(len(self._queue), self._index, delta, repeat, auto=auto)

    # -- preload (M5.4.2, M5.4.3) --------------------------------------------------------

    async def _update_preload(self) -> None:
        """While an item is loaded, probe the item the auto-advance would play next; a preload
        of any other item is cancelled (a jump or a queue change)."""
        if self._current_source is PlaybackSource.WEB_STREAM:
            await self._cancel_preload()
            return
        loaded = self._loaded_current() is not None and self._machine.has_load
        target = self._step_target(+1, auto=True) if loaded else None
        wanted = None if target is None or target == self._index else self._queue[target]
        if self._preload is not None and (wanted is None or self._preload[0] != wanted.item_id):
            await self._cancel_preload()
        if wanted is not None and self._preload is None:
            task = asyncio.create_task(self._preload_work(wanted), name="core-preload")
            self._preload = (wanted.item_id, task)

    async def _preload_work(self, item: PlaylistItem) -> _Media | None:
        try:
            media = await self._probe_item(item, await self._get_tools())
        except Exception:  # the load probes again and reports it
            log.debug("preload failed", exc_info=True)
            return None
        if self._deps.prefetch_subtitles:
            self._schedule_next_subtitle_prefetch(media)
        return media

    async def _take_preload(self, item: PlaylistItem) -> _Media | None:
        """The preloaded probe of ``item``; a preload of another item is cancelled."""
        preload = self._preload
        if preload is None:
            return None
        if preload[0] != item.item_id:
            await self._cancel_preload()
            return None
        self._preload = None
        log.info("using the preloaded probe of the next item")
        return await preload[1]

    async def _cancel_preload(self) -> None:
        await self._cancel_subtitle_prefetch()
        preload, self._preload = self._preload, None
        if preload is not None and not preload[1].done():
            log.info("preload cancelled")
            preload[1].cancel()
            await asyncio.gather(preload[1], return_exceptions=True)

    # -- background subtitle pre-extraction ----------------------------------------------

    def _schedule_next_subtitle_prefetch(self, media: _Media) -> None:
        """Pre-extract the next item's embedded text subtitles once current disk work settles."""
        embedded = tuple(s for s in media.info.subtitles if not s.burn_in_only)
        if not embedded or media.fingerprint is None:
            return
        self._replace_subtitle_prefetch(
            media.item.item_id, self._prefetch_next_subtitles(media, embedded)
        )

    def _is_idle_for_prefetch(self) -> bool:
        return not (
            self._loading()
            or self._machine.has_load
            or self._machine.state in _BUSY_STATES
            or self._machine.state in _SESSION_STATES
        )

    async def _schedule_idle_subtitle_prefetch(self) -> None:
        """While idle, pre-extract the active playlist's target item's embedded text subtitles."""
        if not self._deps.prefetch_subtitles or not self._is_idle_for_prefetch():
            return
        index = self._index if self._index is not None else self._remembered_index()
        if index is None and self._queue:
            index = 0
        target = None if index is None or index >= len(self._queue) else self._queue[index]
        if target is None:
            await self._cancel_subtitle_prefetch()
            if self._subtitle_worker is not None:
                await self._subtitle_worker.cancel_other(None)
            return
        self._replace_subtitle_prefetch(target.item_id, self._prefetch_idle_subtitles(target))

    def _replace_subtitle_prefetch(self, item_id: str, coro: Coroutine[Any, Any, None]) -> None:
        existing = self._subtitle_prefetch
        if existing is not None:
            if existing[0] == item_id and not existing[1].done():
                coro.close()
                return
            if not existing[1].done():
                existing[1].cancel()
        task = asyncio.create_task(coro, name="core-subtitle-prefetch")
        self._subtitle_prefetch = (item_id, task)
        task.add_done_callback(lambda done: self._clear_subtitle_prefetch(done))

    def _clear_subtitle_prefetch(self, task: asyncio.Task[None]) -> None:
        if self._subtitle_prefetch is not None and self._subtitle_prefetch[1] is task:
            self._subtitle_prefetch = None

    async def _cancel_subtitle_prefetch(self) -> None:
        prefetch, self._subtitle_prefetch = self._subtitle_prefetch, None
        if prefetch is not None and not prefetch[1].done():
            prefetch[1].cancel()
            await asyncio.gather(prefetch[1], return_exceptions=True)

    async def _ensure_subtitle_worker(self, tools: FfmpegTools) -> EmbeddedSubtitleWorker:
        if self._subtitle_worker is None:
            self._subtitle_worker = EmbeddedSubtitleWorker(self._cache, ffmpeg=tools.ffmpeg)
        return self._subtitle_worker

    async def _prefetch_next_subtitles(
        self, media: _Media, embedded: tuple[SubtitleStream, ...]
    ) -> None:
        fingerprint = media.fingerprint
        if fingerprint is None:
            return
        try:
            output = self._output
            stream_out = None if output is None or output.stream is None else output.stream.output
            if stream_out is not None and not stream_out.done.done():
                await asyncio.wait({stream_out.done})
            head = self._head_window
            if head is not None and head.task is not None and not head.task.done():
                await asyncio.wait({head.task})
            if self._subtitle_worker is not None:
                await self._subtitle_worker.wait_idle()
            sprite_task = self._sprite_task
            if sprite_task is not None and not sprite_task.done():
                await asyncio.wait({sprite_task})
            if self._preload is None or self._preload[0] != media.item.item_id:
                return
            tools = await self._get_tools()
            worker = await self._ensure_subtitle_worker(tools)
            if await worker.all_cached(fingerprint, embedded):
                return
            await worker.prepare_batch(fingerprint, media.item.path, embedded)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("next-item subtitle prefetch failed", exc_info=True)

    async def _prefetch_idle_subtitles(self, item: PlaylistItem) -> None:
        try:
            tools = await self._get_tools()
            info = await probe(item.path, ffprobe=tools.ffprobe)
            if not self._is_idle_for_prefetch():
                return
            embedded = tuple(s for s in info.subtitles if not s.burn_in_only)
            if not embedded:
                if self._subtitle_worker is not None:
                    await self._subtitle_worker.cancel_other(None)
                return
            fingerprint = await self._fingerprints.compute_async(item.path, info.duration)
            if not self._is_idle_for_prefetch():
                return
            worker = await self._ensure_subtitle_worker(tools)
            await worker.cancel_other((fingerprint, item.path))
            if await worker.all_cached(fingerprint, embedded):
                return
            await worker.prepare_batch(fingerprint, item.path, embedded)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("idle subtitle prefetch failed", exc_info=True)
            if self._is_idle_for_prefetch() and self._subtitle_worker is not None:
                await self._subtitle_worker.cancel_other(None)

    # -- playlists ---------------------------------------------------------------------

    async def _load_playlists(self) -> None:
        """Open the store (if any) and restore the playlists (M5.8.3): the stored active playlist
        (else the first), shuffle orders, and the active one's remembered item as the current
        item, not playing."""
        if self._store is None:
            return
        try:
            await self._store.open()
            loaded, active, notes = await self._store.run(
                lambda conn: (
                    playlists.load_playlists(conn),
                    playlists.load_active(conn),
                    resume.load_notes(conn),
                )
            )
        except BaseException:
            await self._store.close()  # start() fails; the store thread must not stay behind
            raise
        for pl, reshuffle in loaded:
            if reshuffle:  # stored as shuffled before schema v5: a new order, written once
                pl = playlists.set_shuffle(pl, True, pl.remembered, self._rng)
                try:
                    await self._store.run(functools.partial(playlists.save_playlist, playlist=pl))
                except StoreError as exc:  # the next edit writes it; a start must not fail on it
                    log.warning("writing the new shuffle order failed: %s", exc.code)
            self._playlists[pl.playlist_id] = pl
        for fingerprint, path, note in notes:
            self._notes[fingerprint] = note
            self._note_paths[path] = fingerprint
        self._active = active if active in self._playlists else next(iter(self._playlists), None)
        self._sync_queue()
        self._index = self._remembered_index()
        self._emit_playlists()
        self._emit_queue()
        self._check_paths(item for pl in self._playlists.values() for item in pl.items)
        self._probe_durations(item for pl in self._playlists.values() for item in pl.items)
        await self._schedule_idle_subtitle_prefetch()

    async def _load_devices(self) -> None:
        """Restore the stored manual addresses and profile overrides (M6.8.3). A failed read is
        logged and the start goes on: discovery works without them. Restored addresses show as
        offline until a device answers there."""
        if self._store is not None:
            try:
                hosts, overrides = await self._store.run(device_manager.load_device_memory)
                self._last_device = await self._store.run(device_manager.load_last_device)
            except StoreError as exc:
                log.warning("reading the stored devices failed: %s", exc.code)
            else:
                self._devices.restore(hosts, overrides)
        if self._snapshot.settings.connect_last_device:
            self._auto_device = self._last_device
        self._emit_devices()

    async def _store_devices(self, fn: Callable[..., None], *args: object) -> None:
        """Write a device change first (StoreError: nothing changes); no store: memory only."""
        if self._store is not None:
            await self._store.run(lambda conn: fn(conn, *args))

    def _remembered_index(self) -> int | None:
        """Queue position of the active playlist's remembered item."""
        pl = None if self._active is None else self._playlists.get(self._active)
        if pl is None or pl.remembered is None:
            return None
        return next((i for i, x in enumerate(self._queue) if x.item_id == pl.remembered), None)

    def _loaded_current(self) -> str | None:
        """The current item's id when it is the probed media (not one still being prepared)."""
        if self._current_source is PlaybackSource.WEB_STREAM:
            return None
        media, index = self._media, self._index
        if media is None or index is None or self._queue[index].item_id != media.item.item_id:
            return None
        return media.item.item_id

    def _web_here(self) -> tuple[str, float] | None:
        """The active web stream's ``(page_key, position)`` while loaded (or after a release)."""
        if self._current_source is not PlaybackSource.WEB_STREAM or self._media is None:
            return None
        key = self._media.web_page_key
        if key is None:
            return None
        if self._resume_at is not None:
            return key, self._resume_at
        if self._web_seek_target is not None and self._web_seek_target[0] == key:
            return self._web_seek_target
        if not self._machine.has_load:
            return None
        return key, self._position_now()

    def _here(self) -> tuple[str, float] | None:
        """The current item and its position while it is loaded (or kept after a release)."""
        current = self._loaded_current()
        if current is None:
            return None
        if self._resume_at is not None:
            return current, self._resume_at
        if self._seek_target is not None and self._seek_target[0] == current:
            return self._seek_target  # the device may not have reported the seek yet
        if not self._machine.has_load:
            return None
        return current, self._position_now()

    async def _remember_here(
        self,
        here: tuple[str, float] | None = None,
        *,
        quiet: bool = False,
        web_here: tuple[str, float] | None = None,
    ) -> None:
        """Stop, pause, exit, switch: the current item's position goes into the memory.
        ``quiet``: the rows are not sent (the periodic save)."""
        web = web_here if web_here is not None else (None if here is not None else self._web_here())
        if web is not None:
            key, pos = web
            if self._web_seek_target == web:
                self._cancel_seek_save()
            else:
                self._drop_seek_save()
            dur = self._duration()
            watched = self._resume_rule.near_end(pos, dur)
            await self._save_web_resume(key, pos, dur, watched=watched, quiet=quiet)
            return
        here = here or self._here()
        if here is None:
            self._drop_seek_save()
            return
        if self._resume_rule.near_end(here[1], self._duration()):
            await self._mark_watched()
        await self._remember(*here, quiet=quiet)

    async def _mark_watched(self) -> None:
        """Set the current media's watched mark once per load (a store write; M5.3.2)."""
        media = self._media
        if self._watched_marked or media is None or media.fingerprint is None:
            return
        if self._store is not None:
            try:
                await self._store.run(
                    functools.partial(
                        resume.mark_watched,
                        fingerprint=media.fingerprint,
                        path=media.item.path,
                        duration=media.info.duration,
                    )
                )
            except StoreError as exc:
                log.warning("writing the watched mark failed: %s", exc.code)
                self._error(exc.code)
                return
        self._set_note(media, watched=True)
        if self._media is media:
            self._watched_marked = True

    async def _remember(self, item_id: str, at: float, *, quiet: bool = False) -> None:
        """The active playlist resumes ``item_id`` at ``at`` (M5.8.2). Playback has happened
        already, so a failed write is reported (``store_error``) and leaves the memory as it was.
        ``quiet``: the rows (``resume_position``) are not sent now.
        """
        if self._seek_target == (item_id, at):
            self._cancel_seek_save()  # the seek target itself: kept until the device reports it
        else:
            self._drop_seek_save()  # another position replaces a pending seek write
        pl = None if self._active is None else self._playlists.get(self._active)
        if pl is None or pl.index_of(item_id) is None:
            return
        at = _seconds(at)
        if (pl.remembered, pl.remembered_at) == (item_id, at):
            return
        new = dataclasses.replace(pl, remembered=item_id, remembered_at=at)
        if self._store is not None:
            try:
                await self._store.run(functools.partial(playlists.save_memory, playlist=new))
            except StoreError as exc:
                log.warning("remembering the position failed: %s", exc.code)
                self._error(exc.code)
                return
        self._playlists[new.playlist_id] = new
        if not quiet:
            self._emit_entries()

    def _playlist(self, playlist_id: str | None) -> Playlist:
        """The playlist with this id; None: the active one."""
        key = self._active if playlist_id is None else playlist_id
        pl = None if key is None else self._playlists.get(key)
        if pl is None:
            raise PlaylistNotFoundError("no playlist has this id")
        return pl

    async def _target(self, playlist_id: str | None) -> Playlist:
        """Like ``_playlist``, but with no active playlist a "Queue" playlist is made active."""
        if playlist_id is None and self._active is None:
            await self._create_playlist("Queue", activate=True)
        return self._playlist(playlist_id)

    def _current_in(self, pl: Playlist) -> str | None:
        if pl.playlist_id != self._active or self._index is None:
            return None
        return self._queue[self._index].item_id

    async def _import(self, items: list[PlaylistItem], playlist_id: str | None, name: str) -> None:
        """Append imported ``items`` (in order) to ``playlist_id``; None: to a new playlist."""
        if not items:
            raise ImportEmptyError("nothing to import")
        if playlist_id is None:
            playlist_id = await self._create_playlist(name)
        pl = self._playlist(playlist_id)
        current = self._current_in(pl)
        await self._save(playlists.add(pl, items, before=None, current=current, rng=self._rng))
        log.info("imported %d items", len(items))

    async def _create_playlist(self, name: str, *, activate: bool = False) -> str:
        if self._store is not None:
            playlist_id = await self._store.run(
                functools.partial(playlists.create_playlist, name=name, activate=activate)
            )
        else:
            self._memory_ids += 1
            playlist_id = str(self._memory_ids)
        self._playlists[playlist_id] = Playlist(playlist_id, name)
        self._created = playlist_id
        if activate:
            self._active = playlist_id
        self._emit_playlists()
        return playlist_id

    async def _delete_playlist(self, playlist_id: str) -> None:
        self._playlist(playlist_id)  # unknown id: error
        was_active = playlist_id == self._active
        after = next((key for key in self._playlists if key != playlist_id), None)
        if self._store is not None:
            await self._store.run(
                functools.partial(
                    playlists.delete_playlist,
                    playlist_id=playlist_id,
                    activate=after if was_active else None,
                )
            )
        del self._playlists[playlist_id]
        if was_active:
            self._active = after
            await self._after_queue_change()
            await self._schedule_idle_subtitle_prefetch()
        self._emit_playlists()

    async def _save(self, pl: Playlist, *, replaces_current: bool = False) -> None:
        """Store ``pl`` (when there is a store), then make it current and tell the front ends.
        Memory changes only after the write succeeded. ``replaces_current``: a new load takes
        over from the playing item, so it is not stopped. A removed current item hands the
        memory to the item that becomes current (written in the same transaction)."""
        index = self._index
        if pl.playlist_id == self._active and index is not None and not replaces_current:
            kept = {item.item_id for item in pl.items}
            if self._queue[index].item_id not in kept:
                follower = next(
                    (x.item_id for x in self._queue[index + 1 :] if x.item_id in kept), None
                )
                pl = dataclasses.replace(pl, remembered=follower, remembered_at=0.0)
        if self._store is not None:
            await self._store.run(functools.partial(playlists.save_playlist, playlist=pl))
        if replaces_current:
            self._index = None
        self._playlists[pl.playlist_id] = pl
        self._check_paths(pl.items)
        self._probe_durations(pl.items)
        self._emit_playlists()
        if pl.playlist_id == self._active:
            await self._after_queue_change()
            if not replaces_current:
                await self._schedule_idle_subtitle_prefetch()

    async def _after_queue_change(self) -> None:
        """Rebuild the queue; a current item that left it is stopped (the next one is current)."""
        removed = self._sync_queue()
        self._emit_queue()
        if removed:
            await self._stop()
        await self._update_preload()

    def _sync_queue(self) -> bool:
        """Queue = the active playlist's play order; keep the current item. True: it was removed,
        and the item that followed it (if still there) is current now."""
        old, index = self._queue, self._index
        active = None if self._active is None else self._playlists.get(self._active)
        self._queue = [] if active is None else list(active.play_order())
        if index is None:
            return False
        positions = {item.item_id: i for i, item in enumerate(self._queue)}
        self._index = positions.get(old[index].item_id)
        if self._index is not None:
            return False
        self._index = next(
            (positions[x.item_id] for x in old[index + 1 :] if x.item_id in positions), None
        )
        return True

    async def _watched_ids(self, pl: Playlist) -> list[str]:
        if self._store is None:
            return []
        paths, fingerprints = await self._store.run(playlists.watched_media)
        return [
            item.item_id
            for item in pl.items
            if item.path in paths
            or (item.fingerprint is not None and item.fingerprint in fingerprints)
        ]

    async def _load_files(self, paths: Sequence[Path], start: int) -> None:
        pl = await self._target(None)
        items = tuple(playlists.new_item(Path(p)) for p in paths)
        first = items[start].item_id
        replaced = dataclasses.replace(
            pl, items=items, shuffle_order=None, sort=None, remembered=None, remembered_at=0.0
        )
        if pl.shuffle:
            replaced = playlists.set_shuffle(replaced, True, first, self._rng)
        await self._save(replaced, replaces_current=True)
        await self._play_index(next(i for i, x in enumerate(self._queue) if x.item_id == first))

    async def _play_item(self, item_id: str, resume: bool = False) -> None:
        owner = next(
            (pl for pl in self._playlists.values() if pl.index_of(item_id) is not None), None
        )
        if owner is None:
            raise PlaylistItemNotFoundError("no playlist item has this id")
        if owner.playlist_id != self._active:
            await self._switch_active(owner.playlist_id)
        index = next(i for i, x in enumerate(self._queue) if x.item_id == item_id)
        # the Continue card (M6.7.2): the same rule as Play of the remembered item
        same = resume and item_id == owner.remembered
        if same and self._resume_on_play:
            await self._play_index(index, owner.remembered_at, resume=True)
        else:
            await self._play_index(index, remember=not same)

    async def _switch_active(self, playlist_id: str) -> None:
        """Make another playlist active (stored first); the one left keeps its current item and
        position. The new load replaces the old one (no STOP)."""
        left = None if self._active is None else self._playlists.get(self._active)
        here = self._here()
        if left is not None and here is not None:
            left = dataclasses.replace(left, remembered=here[0], remembered_at=_seconds(here[1]))
        if self._store is not None:
            await self._store.run(
                functools.partial(playlists.switch_active, playlist_id=playlist_id, left=left)
            )
        if left is not None:
            self._playlists[left.playlist_id] = left
        self._active, self._index = playlist_id, None
        self._sync_queue()
        self._emit_playlists()
        await self._update_preload()
        await self._schedule_idle_subtitle_prefetch()

    async def _auto_connect(self, device_uuid: str) -> None:
        """M6.15.2: connect once to the last used device when discovery finds it at start-up,
        unless a device was chosen first or the setting is off. A failure is only logged: the
        user asked for nothing yet, and Play tries again (M6.15.3)."""
        if device_uuid != self._auto_device:
            return
        self._auto_device = None
        if self._device is not None or not self._snapshot.settings.connect_last_device:
            return
        log.info("connecting to the last used device")
        try:
            await self._select_device(device_uuid)
        except ChromecastPlaylistError as exc:
            log.info("connecting to the last used device failed: %s", exc.code)

    async def _connect_for_play(self) -> None:
        """M6.15.3: Play with no device connected: connect to the last used device if
        discovery sees it, else to the only device found; else ``cast_no_device``."""
        last = None if self._last_device is None else self._devices.get(self._last_device)
        found = self._devices.devices
        target = last if last is not None else found[0] if len(found) == 1 else None
        if target is None:
            raise NoDeviceError("no device to play on")
        log.info("play: connecting to the %s first", "last used device" if last else "only device")
        await self._select_device(target.uuid)

    async def _select_device(self, device_uuid: str | None) -> None:
        self._auto_device = None  # a device chosen (or none) wins over the start-up connect
        current = None if self._device is None else self._device.uuid
        if device_uuid == current:
            return
        device = None if device_uuid is None else self._devices.get(device_uuid)
        if device_uuid is not None and device is None:
            raise DeviceNotFoundError("no device with this uuid is known")
        here = self._here()
        web_here = self._web_here()
        await self._release_device()
        await self._remember_here(here, web_here=web_here)
        if device is None:
            return
        server = self._deps.server(device)
        await server.start()
        try:
            await self._adapter.connect(device.info)
        except BaseException:
            self._go_offline()  # attempts reported CONNECTING/FAILED: the state must not stay there
            await server.stop()
            raise
        self._device, self._server = device, server
        self._emit_devices()
        if device.uuid != self._last_device:
            self._last_device = device.uuid
            try:
                await self._store_devices(device_manager.save_last_device, device.uuid)
            except StoreError as exc:  # the connection stands; only the next start misses it
                log.warning("storing the last used device failed: %s", exc.code)

    async def _release_device(self) -> None:
        await self._cancel_subtitle_prefetch()
        await self._cancel_load()
        await self._cancel_reconnect()
        self._resume_at, self._receiver_ours, self._stop_owed = None, False, False
        self._playing_clock = self._pending_play = None
        self._cancel_web_refresh()
        had_switch = self._web_switch is not None
        await self._cancel_web_switch(notify=True)
        self._web_open_intent = None
        if self._device is not None:
            if self._machine.state in _SESSION_STATES:
                await _quietly(self._adapter.stop())
            await self._drop_output()
            await _quietly(self._adapter.disconnect())
            self._go_offline()
            self._device = None
            self._emit_devices()
        else:
            await self._drop_output()
        await self._close_server()
        self._emit_media(clear=True)
        if self._subtitle_worker is not None:
            await self._subtitle_worker.cancel_other(None)
        if (
            self._current_source is PlaybackSource.WEB_STREAM
            or self._web_phase is WebStreamPhase.REFRESHING
            or had_switch
        ):
            phase = WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
            if phase is not self._web_phase:
                self._web_phase = phase
                self._emit_web_stream()

    def _go_offline(self) -> None:
        """Our own disconnect: the machine ends the load; no reconnect."""
        self._connected = False
        step = self._machine.feed(ConnectionEvent(ConnectionState.DISCONNECTED))
        self._sync_state()
        if step.ended is not None:
            self._commands.put_nowait(step.ended)

    # -- reconnect (M4.4.3) --------------------------------------------------------------

    def _start_reconnect(self) -> None:
        if self._device is None or self._stopping.is_set():
            return
        if self._give_up is None:  # armed per outage: a recovered outage's timer is gone
            self._give_up = asyncio.get_running_loop().call_later(
                self._reconnect_policy.keep_load, self._outage_too_long
            )
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect(), name="core-reconnect")

    def _cancel_give_up(self) -> None:
        if self._give_up is not None:
            self._give_up.cancel()
            self._give_up = None

    async def _cancel_reconnect(self) -> None:
        self._cancel_give_up()
        task, self._reconnect_task = self._reconnect_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _reconnect(self) -> None:
        """Retry until connected; pychromecast's own retry may win first (then this just ends)."""
        policy, attempt = self._reconnect_policy, 0
        while True:
            await asyncio.sleep(policy.delay(attempt))
            device = self._device
            if self._connected or device is None:
                return
            log.info("reconnect attempt %d", attempt + 1)
            try:
                await self._adapter.disconnect()
                await self._adapter.connect(device.info, wait_s=policy.attempt_timeout)
            except ChromecastPlaylistError as exc:
                log.info("reconnect attempt %d failed: %s", attempt + 1, exc.code)
            else:
                return  # CONNECTED arrived through the listener: the resync is queued
            attempt += 1

    def _web_active_wait(self) -> bool:
        return (self._web_switch is not None and not self._web_switch.releasing) or (
            self._web_phase is WebStreamPhase.REFRESHING and self._web_refresh_timer is not None
        )

    def _outage_too_long(self) -> None:
        """``keep_load`` seconds offline: release the load (the retries go on)."""
        self._give_up = None
        if not self._connected and (self._machine.has_load or self._web_active_wait()):
            self._release(DeviceLostError.code)

    async def _resync(self) -> None:
        """Back online: the device's status decides (never a blind reload)."""
        if not (self._connected and self._machine.has_load):
            return
        try:
            await self._adapter.request_status()
        except ChromecastPlaylistError as exc:
            log.info("status request after reconnect failed: %s", exc.code)

    def _release(self, code: str) -> None:
        """End our load without a device STOP (the device is not ours or not there); keep the
        position for the next ``Play``. The job and URL go in the worker (``_Released``)."""
        position = self._position_now()
        log.info("load released (%s) at %.1f s", code, position)
        self._resume_at = position
        self._playing_clock = None  # the session ended on our side: no timing line
        if self._web_switch is not None:
            self._web_switch.releasing = True
            if self._web_switch.timer is not None:
                self._web_switch.timer.cancel()
        if self._web_phase is WebStreamPhase.REFRESHING:
            self._cancel_web_refresh()
        self._machine.cancel()
        self._sync_state()
        self._emit(PositionChanged(Progress(position, self._duration())))
        self._commands.put_nowait(_Released(code))

    async def _select_audio(self, track_id: str) -> None:
        media, device = self._require_media(), self._require_device()
        index = _stream_index(track_id, "a", AudioTrackError)
        plan = decision.plan_for_audio(media.info, device.profile, self._choices, index)
        await self._switch(dataclasses.replace(self._choices, audio_index=index), plan)
        await self._save_prefs(audio_index=index)

    async def _select_subtitle(self, track_id: str | None) -> None:
        media, device = self._require_media(), self._require_device()
        burned = self._choices.burn_subtitle_index
        if track_id is None or track_id in {t.track_id for t in self._texts}:
            self._subtitle_id = track_id
            if burned is not None:  # back from burn-in: the plan without it, the track in the LOAD
                plan = decision.plan_for_burn_in(media.info, device.profile, self._choices, None)
                await self._switch(
                    dataclasses.replace(self._choices, burn_subtitle_index=None), plan
                )
            else:
                self._emit_tracks()
                line = self._snapshot.settings.subtitle_style.position_percent
                if self._machine.state in _SESSION_STATES:
                    head = self._head_window
                    on_full = head is not None and head.full_served and track_id == head.full_id
                    want_full = (
                        head is not None
                        and track_id is not None
                        and track_id in head.cached_ids
                        and not on_full
                    )
                    if (track_id is not None and line != self._served_line) or want_full:
                        # position moved while off, or full tracks are verified cached: reload
                        await self._reload_at(self._position_now())
                    else:
                        if on_full and head is not None:  # M11.32: back to the answered track
                            head.full_shown = True
                        await self._adapter.set_active_tracks(self._active_cast_ids())
        else:
            index = _stream_index(track_id, "s", SubtitleTrackError)
            plan = decision.plan_for_burn_in(media.info, device.profile, self._choices, index)
            self._subtitle_id = track_id
            await self._switch(dataclasses.replace(self._choices, burn_subtitle_index=index), plan)
        await self._save_prefs(subtitle_id=track_id or resume.SUBTITLE_OFF)

    async def _add_subtitle(self, item_id: str, path: Path) -> None:
        """``AddExternalSubtitle``: remember the file for the item; for the current item, show it
        (a LOAD again while casting: a Gen1 reads tracks only at the LOAD, M3.4.3)."""
        if not any(pl.index_of(item_id) is not None for pl in self._playlists.values()):
            raise PlaylistItemNotFoundError("no playlist item has this id")
        subtitle = await asyncio.to_thread(manual_subtitle, path)  # subtitle_* codes
        added = self._added_subtitles.get(item_id, ())
        if subtitle not in added:
            self._added_subtitles[item_id] = (*added, subtitle)
        log.info("added a subtitle file to an item: %s", path.name)
        media = self._media
        if media is None or media.item.item_id != item_id:
            return  # used when the item is prepared (``_with_added``)
        media = self._with_added(media)
        if media == self._media:
            return
        self._media = media
        self._texts = await self._text_tracks(media, await self._get_tools())
        track_id = f"x:{media.external.index(subtitle)}"
        if self._choices.burn_subtitle_index is not None:
            await self._select_subtitle(track_id)  # back from burn-in: a new plan and a LOAD
            return
        self._subtitle_id = track_id
        self._emit_tracks()
        if self._snapshot.media is not None:
            self._emit_media()
        # shortcut: a LOAD already in flight (LOADING) keeps the old tracks; the next one has it
        if self._machine.state in _SESSION_STATES:
            await self._reload_at(self._position_now())

    def _with_added(self, media: _Media) -> _Media:
        """``media`` with the files added to its item (``AddExternalSubtitle``) after its own."""
        extra = [
            s for s in self._added_subtitles.get(media.item.item_id, ()) if s not in media.external
        ]
        return dataclasses.replace(media, external=(*media.external, *extra)) if extra else media

    async def _set_delay(self, delay_ms: int) -> None:
        self._require_media()
        if delay_ms == self._delay_ms:
            return
        self._delay_ms = delay_ms
        self._emit_tracks()
        if self._active_cast_ids() and self._machine.state in _SESSION_STATES:
            # a Gen1 reads a track only at the LOAD (M3.4.3): reload with the moved cues
            await self._reload_at(self._position_now())
        await self._save_prefs(delay_ms=delay_ms)

    async def _save_prefs(self, **changes: Any) -> None:
        """Remember a track or delay choice for the current file (M5.3.3). The choice is in
        effect already, so a failed write is reported (``store_error``) and changes no memory."""
        media = self._media
        if media is None or media.fingerprint is None:
            return
        prefs = _with_languages(media, dataclasses.replace(self._prefs, **changes))
        if self._store is not None:
            try:
                await self._store.run(
                    functools.partial(
                        resume.save_choices,
                        fingerprint=media.fingerprint,
                        path=None if media.relay_url is not None else media.item.path,
                        duration=media.info.duration,
                        choices=prefs,
                    )
                )
            except StoreError as exc:
                log.warning("remembering the track choice failed: %s", exc.code)
                self._error(exc.code)
                return
        self._file_choices[media.fingerprint] = prefs
        if media.relay_url is None:
            self._set_note(
                media,
                audio_language=prefs.audio_language,
                subtitle_language=prefs.subtitle_language,
            )
        if self._media is media:  # a new item may have been prepared during the write
            self._prefs = prefs

    async def _load_prefs(self, fingerprint: str | None) -> FileChoices:
        """The remembered choices of a file; a failed read gives the defaults (logged)."""
        if fingerprint is None:
            return FileChoices()
        known = self._file_choices.get(fingerprint)
        if known is not None or self._store is None:
            return known or FileChoices()
        try:
            return await self._store.run(
                functools.partial(resume.load_choices, fingerprint=fingerprint)
            )
        except StoreError as exc:
            log.warning("reading the track choices failed: %s", exc.code)
            return FileChoices()

    async def _switch(self, choices: PlanChoices, plan: PlayPlan) -> None:
        """New choices for the current item: reload at the current position if the plan changed."""
        changed = plan != self._plan
        if changed:
            self._require_online()  # refuse before the choice is recorded
        position = self._position_now()
        self._choices, self._plan = choices, plan
        # a changed plan has no job yet (the reload starts one); an unchanged one keeps its command
        self._emit(PlanChanged(PlanInfo.of(plan) if changed else self._plan_info()))
        self._emit_tracks()
        state = self._machine.state
        live = state in _SESSION_STATES or state is PlayerState.LOADING or self._loading()
        if live or self._snapshot.media is not None:
            self._emit_media()
        if changed and self._media is not None:
            await self._record_plan(self._media, plan)
        if changed and live:  # a stopped item only records the choice (M5.3 note)
            await self._reload_at(position)

    # -- load pipeline (M4.3.2) ----------------------------------------------------------

    def _require_online(self) -> None:
        """While reconnecting a load must not start: it would end the load being kept."""
        if self._device is not None and self._machine.state in _OFFLINE:
            raise NotConnectedError("the connection to the device is not up")

    async def _play_index(
        self,
        index: int,
        at: float = 0.0,
        *,
        resume: bool = False,
        remember: bool = True,
        auto: bool = False,
    ) -> None:
        """Play queue position ``index`` from ``at``; ``resume``: ``at`` is a remembered position,
        the resume rule decides once the duration is probed (M5.3.2). ``remember`` False: the
        playlist memory is not written at the start. ``auto``: an auto-advance (an unplayable
        file is skipped, M6.9.3). No device connected: connect first (M6.15.3)."""
        self._require_online()
        if not auto:
            self._skips = 0
        if self._current_source is PlaybackSource.WEB_STREAM or self._web_switch is not None:
            web_here = self._web_here()
            await self._remember_here(web_here=web_here)
            self._cancel_web_refresh()
            await self._cancel_web_switch(notify=True)
            self._web_open_intent = None
            self._web_queued_episode_index = None
            self._current_source = PlaybackSource.QUEUE
            self._playing_web_stream = None
            self._web_phase = (
                WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
            )
            self._emit_web_stream()
        self._pending_play = None  # a press after this, while still LOADING, is for this item
        self._index = index
        self._emit_queue()
        if self._device is None and not auto:
            try:
                await self._connect_for_play()
            except ChromecastPlaylistError:  # the item stays current and remembered (D2)
                if remember:
                    await self._remember(self._queue[index].item_id, at)
                raise
        item = self._queue[index]  # the queue may change before the load task runs
        await self._start_load(lambda: self._open(item, at, resume, auto))
        if remember:
            await self._remember(item.item_id, at)

    async def _start_load(self, work: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run ``work`` as the load task; a load still running is cancelled first."""
        await self._cancel_load()
        self._load_task = asyncio.create_task(self._guarded(work, "load"), name="core-load")

    async def _cancel_load(self) -> None:
        task, self._load_task = self._load_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _loading(self) -> bool:
        return self._load_task is not None and not self._load_task.done()

    async def _open(
        self, item: PlaylistItem, at: float = 0.0, resume: bool = False, auto: bool = False
    ) -> None:
        """Probe and plan ``item`` and play it from ``at`` s (``resume``: after the rule;
        ``auto``: an auto-advance, which skips an unplayable file)."""
        try:
            await self._prepare_item(item)
        except Exception as exc:
            # the item failed before its LOAD: nothing of the previous item may stay current
            self._media, self._plan, self._texts = None, None, ()
            self._embedded_batch = None
            self._choices, self._subtitle_id, self._delay_ms = PlanChoices(), None, 0
            self._emit(PlanChanged(None))
            self._emit(TracksChanged(TrackState()))
            self._emit_media(clear=True)
            await self._set_thumbnails(None)
            await _quietly(self._end_session())
            if auto and self._skip_failed(exc):
                return
            raise
        if resume:
            start = self._resume_rule.start_at(at, self._duration())
            log.info("resume: stored %.1f s, starting at %.1f s", at, start)
            at = start
        await self._play_at(at)
        self._skips = 0
        await self._update_preload()

    def _skip_failed(self, exc: Exception) -> bool:
        """An auto-advance hit an unplayable file (spec 9.1 codes): report it as skipped and
        queue the next item. At most one pass over the queue, so a queue of broken files ends;
        repeat one (the same item again) does not skip."""
        code = exc.code if isinstance(exc, ChromecastPlaylistError) else None
        target = self._step_target(+1, auto=True)
        if (
            code is None
            or not _skippable(code)
            or target is None
            or target == self._index
            or self._skips >= len(self._queue)
        ):
            return False
        self._skips += 1
        log.warning("load failed: %s; skipping to queue position %d", code, target)
        self._error(code, skipped=True)
        self._commands.put_nowait(_Skip(self._queue[target].item_id))
        return True

    async def _prepare_item(self, item: PlaylistItem) -> None:
        """Probe and plan ``item``; it becomes the current media."""
        device = self._require_device()
        tools = await self._get_tools()
        await self._drop_output()  # the old job stops now; the device plays on until the LOAD
        media = await self._take_preload(item) or await self._probe_item(item, tools)
        media = self._with_added(media)
        info, external, fingerprint = media.info, media.external, media.fingerprint
        settings = self._snapshot.settings
        selection = select_tracks(
            info,
            external,
            audio_languages=settings.audio_languages,
            subtitle_languages=settings.subtitle_languages,
        )
        prefs = await self._load_prefs(fingerprint)
        texts = await self._text_tracks(media, tools)
        subtitle = selection.subtitle if settings.subtitles_enabled else None
        subtitle_id = (
            None
            if subtitle is None
            else f"s:{subtitle.index}"
            if isinstance(subtitle, SubtitleStream)
            else f"x:{external.index(subtitle)}"
        )
        # remembered choices win over the defaults; one that is gone from the file is ignored
        audio = prefs.audio_index
        if not any(a.index == audio for a in info.audio):
            audio = selection.audio_index
        burn = None
        wanted = prefs.subtitle_id
        if wanted == resume.SUBTITLE_OFF:
            subtitle_id = None
        elif wanted in {t.track_id for t in texts}:
            subtitle_id = wanted
        elif wanted is not None and info.video:
            head, _, tail = wanted.partition(":")
            if head == "s" and tail.isdigit() and any(s.index == int(tail) for s in info.subtitles):
                burn, subtitle_id = int(tail), wanted
        choices = PlanChoices(audio_index=audio, burn_subtitle_index=burn)
        plan = decision.plan(info, device.profile, choices)
        self._media, self._choices, self._plan, self._texts = media, choices, plan, texts
        self._prefs, self._watched_marked = prefs, False
        self._delay_ms = prefs.delay_ms
        self._subtitle_id = subtitle_id
        self._emit(PlanChanged(PlanInfo.of(plan)))
        self._emit_tracks()
        self._emit_media()
        await self._set_thumbnails(media, plan)
        await self._record_plan(media, plan)

    async def _record_plan(self, media: _Media, plan: PlayPlan) -> None:
        """The plan's mode goes to the file's rows (M6.9) and the store; a failed write is only
        logged (the mode is a hint, playback goes on)."""
        if media.relay_url is not None or media.fingerprint is None:
            return
        if self._store is not None:
            try:
                await self._store.run(
                    functools.partial(
                        resume.save_mode,
                        fingerprint=media.fingerprint,
                        path=media.item.path,
                        duration=media.info.duration,
                        mode=plan.mode,
                    )
                )
            except StoreError as exc:
                log.warning("writing the play mode failed: %s", exc.code)
        self._set_note(media, mode=plan.mode)

    async def _probe_item(self, item: PlaylistItem, tools: FfmpegTools) -> _Media:
        """Probe, external subtitles and fingerprint of ``item`` (the slow part of a load)."""
        try:
            info = await probe(item.path, ffprobe=tools.ffprobe)
        except MediaNotFoundError:
            self._set_exists(item.path, False)
            raise
        self._set_exists(item.path, True)
        external = await asyncio.to_thread(discover_external, item.path)
        try:
            fingerprint: str | None = await self._fingerprints.compute_async(
                item.path, info.duration
            )
        except ChromecastPlaylistError as exc:
            log.warning("no fingerprint, track choices are not kept: %s", exc.code)
            fingerprint = None
        return _Media(item, info, external, fingerprint)

    async def _text_tracks(self, media: _Media, tools: FfmpegTools) -> tuple[_Text, ...]:
        """External files first, then embedded text streams; bitmap streams need burn-in."""
        embedded = tuple(s for s in media.info.subtitles if not s.burn_in_only)
        if not media.external and not embedded:
            self._embedded_batch = None
            return ()
        path = media.item.path
        fingerprint = media.fingerprint or await self._fingerprints.compute_async(
            path, media.info.duration
        )
        self._embedded_batch = (fingerprint, path, embedded) if embedded else None
        if self._subtitle_worker is None:
            self._subtitle_worker = EmbeddedSubtitleWorker(self._cache, ffmpeg=tools.ffmpeg)
        worker, cache = self._subtitle_worker, self._cache
        texts = [
            _Text(
                f"x:{n}",
                0,
                sub.language,
                None,
                functools.partial(cache.get_or_convert_async, fingerprint, sub),
            )
            for n, sub in enumerate(media.external)
        ]
        texts += [
            _Text(
                f"s:{s.index}",
                0,
                s.language,
                s.title,
                functools.partial(worker.get, fingerprint, path, s, batch=embedded),
            )
            for s in embedded
        ]
        return tuple(
            dataclasses.replace(t, cast_id=DEFAULT_SUBTITLE_TRACK_ID + n)
            for n, t in enumerate(texts)
        )

    async def _reload_at(self, position: float) -> None:
        """Load the current item again at ``position``; a paused item stays paused."""
        self._require_online()
        state = self._machine.state
        # LOADING replaces a LOAD in flight: keep its paused/playing intent (M6.16 D1)
        autoplay = (
            self._load_autoplay if state is PlayerState.LOADING else state is not PlayerState.PAUSED
        )
        await self._start_load(lambda: self._play_at(position, autoplay))

    async def _play_at(self, at: float, autoplay: bool = True) -> None:
        """Start an output of the current plan at ``at`` s of the media and LOAD it."""
        media, plan, device, server = self._media, self._plan, self._device, self._server
        if media is None or plan is None or device is None or server is None:
            raise NotConnectedError("no device or nothing to play")
        tools = await self._get_tools()
        await self._drop_output(keep_relay=media.relay_url is not None)
        await self._cancel_subtitle_prefetch()
        if self._subtitle_worker is not None:
            keep = (
                self._embedded_batch[:2]
                if self._choices.burn_subtitle_index is None and self._embedded_batch is not None
                else None
            )
            await self._subtitle_worker.cancel_other(keep)
        duration = media.info.duration
        at = TimelineMapper(0.0, duration).clamp(at)
        content_type = content_type_for(plan.container, has_video=plan.video_index is not None)
        title = media.item.display_title
        try:
            if self._choices.burn_subtitle_index is None and self._embedded_batch is not None:
                await self._prepare_embedded_subtitles(at, duration, autoplay, tools)
                self._require_online()
            if plan.mode is PlayMode.DIRECT:
                log.info("direct plan: %s, reasons %s", plan.container, ",".join(plan.reasons))
                url = server.add(media.info.path, content_type)
                self._output = _Output(duration, url=url)
                request = LoadRequest(url, content_type, title, at, autoplay)
                await self._adapter.load(self._prepare(request, 0.0, None))
                self._start_head_full_extraction(None)
            else:
                video = plan.mode is PlayMode.VIDEO_TRANSCODE
                choice = await self._video_encoder(tools.ffmpeg) if video else None
                quality = self._snapshot.settings.video_quality

                def build(encoder: VideoEncoder) -> Build:
                    return _builder(
                        tools.ffmpeg,
                        media.info,
                        plan,
                        device.profile,
                        encoder,
                        quality,
                        source=media.relay_url,
                    )

                def on_stream_failure(_exc: Exception) -> None:
                    session = self._relay_session
                    if media.relay_url is not None and session is not None:
                        if session.expired:
                            self._commands.put_nowait(_WebStreamExpired(session.token))
                            return
                        if session.last_error is not None:
                            self._commands.put_nowait(
                                _WebStreamRelayFailed(session.token, session.last_error)
                            )
                            return
                    if choice is not None and choice.hardware:
                        self._commands.put_nowait(_EncoderFailed(stream))

                has_failure_handler = media.relay_url is not None or (
                    choice is not None and choice.hardware
                )
                stream = RestartingStream(
                    self._adapter,
                    server,
                    plan,
                    build(LIBX264 if choice is None else choice.encoder),
                    content_type=content_type,
                    duration=duration,
                    title=title,
                    prepare=lambda r: self._prepare(
                        dataclasses.replace(r, autoplay=autoplay), at, stream
                    ),
                    on_failure=on_stream_failure if has_failure_handler else None,
                )
                self._output = _Output(duration, stream=stream)
                try:
                    await stream.start(at)
                except TranscodeError as exc:
                    hardware = choice is not None and choice.hardware
                    if (
                        media.relay_url is not None
                        and self._relay_session is not None
                        and (self._relay_session.expired or self._relay_session.last_error)
                    ):
                        raise
                    if not (hardware and _hardware_may_cause(exc) and self._encoder_fallback()):
                        raise
                    await stream.reload(plan, build(LIBX264), at)
                self._start_head_full_extraction(stream)
        except asyncio.CancelledError:
            await asyncio.shield(self._clear_head_window())
            raise
        except Exception:
            session = self._relay_session
            self._machine.cancel()
            self._sync_state()
            await self._drop_output()
            if self._subtitle_worker is not None:
                await self._subtitle_worker.cancel_other(None)
            if media.relay_url is not None and session is not None:
                if session.expired:
                    await self._handle_web_stream_expired(resume_at=at)
                    return
                if session.last_error is not None:
                    self._web_phase = (
                        WebStreamPhase.READY
                        if self._web_stream is not None
                        else WebStreamPhase.IDLE
                    )
                    self._emit_web_stream()
                    self._error(session.last_error)
                    return
            raise

    def _active_embedded_stream(self, embedded: Sequence[SubtitleStream]) -> SubtitleStream | None:
        if self._subtitle_id is None or not self._subtitle_id.startswith("s:"):
            return None
        active_index = int(self._subtitle_id.split(":", 1)[1])
        return next((s for s in embedded if s.index == active_index), None)

    async def _prepare_embedded_subtitles(
        self, at: float, duration: float | None, autoplay: bool, tools: FfmpegTools
    ) -> None:
        """Prepare uncached embedded text tracks before starting remux and sending LOAD.

        Short files (<= ``HEAD_WINDOW_S``) extract in full before the LOAD. Long files
        (> ``HEAD_WINDOW_S``) start an 8-minute head window extraction from ``at`` without
        waiting for it (M11.30: it cost ~6-8 s before every LOAD, seeks by restart included);
        the full-file batch extracts in the background after the LOAD and caches permanently
        for reload on track switch, seek out of the window, or window end.
        """
        worker, batch = self._subtitle_worker, self._embedded_batch
        if worker is None or batch is None:
            return
        fp, path, embedded = batch
        uncached = await worker.uncached(fp, embedded)
        if not uncached:
            return
        if duration is not None and duration > subtitles_mod.HEAD_WINDOW_S:
            await self._prepare_head_window(path, uncached, at, duration, tools)
            return
        self._load_autoplay = autoplay
        self._machine.begin_preparing()
        self._sync_state()
        active_stream = self._active_embedded_stream(embedded)
        ordered: Sequence[SubtitleStream] = (
            sorted(embedded, key=lambda s: s.index != active_stream.index)
            if active_stream is not None
            else embedded
        )
        await worker.prepare_batch(fp, path, ordered, active=active_stream)

    async def _prepare_head_window(
        self,
        path: Path,
        uncached: Sequence[SubtitleStream],
        at: float,
        duration: float,
        tools: FfmpegTools,
    ) -> None:
        """Start extracting a ``[at - preroll, at + HEAD_WINDOW_S]`` window for ``uncached``.

        Does not wait (M11.30): the window costs ~6-8 s of disk reads on a 10 GiB file on a
        spinning disk, so the LOAD goes out at once and the head track URLs answer when it is done.
        """
        start_s = max(at - subtitles_mod.HEAD_PREROLL_S, 0.0)
        end_s = min(at + subtitles_mod.HEAD_WINDOW_S, duration)
        try:
            await asyncio.to_thread(paths.ensure_dir, self._cache.root)
            temp_dir = Path(
                await asyncio.to_thread(
                    lambda: tempfile.mkdtemp(dir=self._cache.root, prefix=".head-")
                )
            )
        except OSError:
            log.warning("fast-head subtitle temp dir cannot be created")
            return
        head = _HeadWindow(
            temp_dir=temp_dir,
            head_files={f"s:{s.index}": temp_dir / f"{s.index}.vtt" for s in uncached},
            start_s=start_s,
            end_s=end_s,
        )
        if self._subtitle_id in head.head_files:  # M11.31: the user's language only
            head.full_id = self._subtitle_id
            head.full_cast_id = DEFAULT_SUBTITLE_TRACK_ID + len(self._texts)
            head.full_ready = asyncio.get_running_loop().create_future()
        head.ready = asyncio.create_task(
            self._extract_head_window(head, path, uncached, tools), name="core-subtitle-head"
        )
        self._head_window = head

    async def _extract_head_window(
        self,
        head: _HeadWindow,
        path: Path,
        uncached: Sequence[SubtitleStream],
        tools: FfmpegTools,
    ) -> bool:
        """Write the head ``.vtt`` files; False when the window could not be extracted."""
        started = time.monotonic()
        try:
            window_vtts = await subtitles_mod.extract_embedded_window(
                path,
                uncached,
                start_s=head.start_s,
                end_s=head.end_s,
                work_dir=self._cache.root,
                ffmpeg=tools.ffmpeg,
            )
            for stream in uncached:
                vtt = window_vtts.get(stream.index, subtitles_mod.EMPTY_VTT)
                target = head.head_files[f"s:{stream.index}"]
                await asyncio.to_thread(target.write_text, vtt, "utf-8")
        except ChromecastPlaylistError as exc:
            log.warning("fast-head subtitle extraction failed: %s", exc.code)
            return False
        except OSError:
            log.warning("fast-head subtitle files cannot be written")
            return False
        log.info(
            "prepared fast-head subtitles (%.0f-%.0fs) for %d streams of %s in %.1fs",
            head.start_s,
            head.end_s,
            len(uncached),
            path.name,
            time.monotonic() - started,
        )
        return True

    @staticmethod
    async def _head_source(
        head: _HeadWindow, track_id: str, fallback: Callable[[], Awaitable[Path]]
    ) -> Path:
        """A head track's file once the window is written; the full-track source if it failed.
        Shielded: a device request that goes away must not cancel the shared extraction."""
        if head.ready is not None and await asyncio.shield(head.ready):
            return head.head_files[track_id]
        return await fallback()

    async def _full_source(self, head: _HeadWindow, ready: asyncio.Future[bool]) -> Path:
        """The extra full track (M11.31): held until full extraction ends (``ready``), then the
        cached full file of the embedded track selected now (M11.32: a language change while it
        was held still switches with no reload), else of ``full_id``; 404 when not cached.
        Shielded like ``_head_source``."""
        head.full_fetching = True
        try:
            if not await asyncio.shield(ready):
                raise SubtitleExtractError("full subtitles were not extracted")
            if self._subtitle_id in head.cached_ids:  # off, external: the LOAD's choice
                head.full_id = self._subtitle_id
            if head.full_id not in head.cached_ids:
                raise SubtitleExtractError("full subtitles were not extracted")
            log.info("answering the full subtitle track with %s", head.full_id)
            path = await next(t for t in self._texts if t.track_id == head.full_id).source()
            # shortcut: set before the shifted copy is written; a write failure then 404s while
            # served, which would need an OSError in the cache dir; track the response if seen.
            head.full_served = True
            return path
        finally:
            head.full_fetching = False
            if self._head_window is head:  # the window end may have waited for this answer
                self._maybe_switch_head_to_full(self._position_now())

    def _start_head_full_extraction(self, stream: RestartingStream | None) -> None:
        head = self._head_window
        generation = self._output_generation
        if head is None or generation is None:
            return
        head.task = asyncio.create_task(
            self._extract_full_head_subtitles(head, generation, stream),
            name="core-subtitle-full",
        )

    async def _extract_full_head_subtitles(
        self, head: _HeadWindow, generation: int, stream: RestartingStream | None
    ) -> None:
        """Run full-file extraction after LOAD (waiting for remux to settle) and record verified
        cached tracks so the next switch, seek, or window-end reload uses full subtitles."""
        try:
            worker, batch = self._subtitle_worker, self._embedded_batch
            if worker is None or batch is None:
                return
            fp, path, embedded = batch
            stream_out = None if stream is None else stream.output
            if (
                self._plan is not None
                and self._plan.mode is PlayMode.REMUX
                and stream_out is not None
                and not stream_out.done.done()
                and not worker.has_job(fp, path)
            ):
                await asyncio.wait({stream_out.done}, timeout=REMUX_WAIT_CAP_S)
            if head.ready is not None:  # the head window first: one disk region at a time
                await asyncio.wait({head.ready})
            if self._head_window is not head or generation != self._output_generation:
                return
            if stream is not None and (
                stream_out is None
                or stream.output is not stream_out
                or stream_out.done.cancelled()
                or (stream_out.done.done() and stream_out.done.exception() is not None)
            ):
                return
            active_stream = self._active_embedded_stream(embedded)
            ordered: Sequence[SubtitleStream] = (
                sorted(embedded, key=lambda s: s.index != active_stream.index)
                if active_stream is not None
                else embedded
            )
            await worker.prepare_batch(fp, path, ordered, active=active_stream)
            if self._head_window is not head or generation != self._output_generation:
                return
            remaining = await worker.uncached(fp, embedded)
            if self._head_window is not head or generation != self._output_generation:
                return
            uncached_ids = {f"s:{s.index}" for s in remaining}
            head.cached_ids = frozenset(head.head_files) - uncached_ids
            if not head.cached_ids:
                log.warning("full subtitle extraction cached no tracks; keeping head window")
                return
            if head.full_ready is not None:  # answers the held full track first
                head.full_ready.set_result(True)  # ``_full_source`` picks the stream (M11.32)
            self._maybe_switch_head_to_full(self._position_now())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("full subtitle extraction failed", exc_info=True)
        finally:
            if head.full_ready is not None and not head.full_ready.done():
                head.full_ready.set_result(False)  # 404; the head track stays, as before M11.31

    def _maybe_switch_head_to_full(self, position: float) -> None:
        head = self._head_window
        if (
            head is None
            or head.reload_requested
            or head.full_fetching  # M11.31: wait; ``_full_source``'s ``finally`` calls again
            or self._output_generation is None
            or self._machine.state not in _SESSION_STATES
            or self._subtitle_id not in head.cached_ids
        ):
            return
        duration = self._duration()
        if duration is not None and head.end_s >= duration:
            return
        lead = min(HEAD_RELOAD_LEAD_S, max((head.end_s - head.start_s) * 0.25, 0.0))
        if position >= head.end_s - lead:
            head.reload_requested = True
            self._commands.put_nowait(_ReloadFullSubtitles(self._output_generation))

    async def _clear_head_window(self) -> None:
        head, self._head_window = self._head_window, None
        if head is None:
            return
        await _cancel_head_tasks(head)
        await asyncio.shield(asyncio.to_thread(shutil.rmtree, head.temp_dir, True))

    def _prepare(
        self, request: LoadRequest, at: float, stream: RestartingStream | None
    ) -> LoadRequest:
        """Right before a LOAD: register the text tracks for its URL and start a generation."""
        if self._pending_play is not None:  # a press in LOADING beats the load's own autoplay
            request = dataclasses.replace(request, autoplay=self._pending_play)
        server = self._server
        if server is None:
            raise NotConnectedError("no device selected")
        head = self._head_window
        head_cache = None if head is None else SubtitleCache(head.temp_dir)
        tracks_list: list[TextTrack] = []
        for t in self._texts:
            if head is not None and t.track_id in head.head_files:
                head_source = functools.partial(self._head_source, head, t.track_id, t.source)
                tracks_list.append(
                    self._register_track(
                        server,
                        request.url,
                        t.cast_id,
                        t.language,
                        t.name,
                        head_source,
                        stream,
                        cache=head_cache,
                    )
                )
            else:
                tracks_list.append(self._register(server, request.url, t, stream))
        if head is not None and head.full_ready is not None:  # last: head tracks are fetched first
            t = next(t for t in self._texts if t.track_id == head.full_id)
            source = functools.partial(self._full_source, head, head.full_ready)
            tracks_list.append(
                self._register_track(
                    server, request.url, head.full_cast_id, t.language, t.name, source, stream
                )
            )
        tracks = tuple(tracks_list)
        self._served_line = self._snapshot.settings.subtitle_style.position_percent
        active = self._active_cast_ids()
        self._output_generation = self._machine.begin_load(request.url)
        self._load_autoplay = request.autoplay
        self._playing_clock = (
            (f"load generation {self._output_generation}", time.monotonic(), False)
            if request.autoplay
            else None  # a paused load plays only when the user presses Play
        )
        self._last_status = None
        self._resume_at = None
        self._stop_owed = False  # a new load replaces whatever the device still plays
        self._sync_state()
        plan = self._plan_info()
        if plan != self._snapshot.plan:  # the job of this load (a direct plan has none)
            self._emit(PlanChanged(plan))
        self._emit_media()
        self._emit(PositionChanged(self._progress(request.start_position + at)))
        style = self._sent_style = self._snapshot.settings.subtitle_style  # M5.6.6
        return dataclasses.replace(request, tracks=tracks, active_track_ids=active, style=style)

    def _register(
        self, server: MediaServer, media_url: str, text: _Text, stream: RestartingStream | None
    ) -> TextTrack:
        return self._register_track(
            server, media_url, text.cast_id, text.language, text.name, text.source, stream
        )

    def _register_track(
        self,
        server: MediaServer,
        media_url: str,
        cast_id: int,
        language: str | None,
        name: str | None,
        source_fn: Callable[[], Awaitable[Path]],
        stream: RestartingStream | None,
        cache: SubtitleCache | None = None,
    ) -> TextTrack:
        source: SubtitleSource = source_fn
        line = self._snapshot.settings.subtitle_style.position_percent  # M6.16.3
        if stream is not None or self._delay_ms or line is not None:
            source = functools.partial(
                self._shifted, source_fn, self._delay_ms, stream, media_url, line, cache
            )
        url = server.add_subtitle(media_url, cast_id, source)
        return TextTrack(cast_id, url, language or "und", name)

    async def _shifted(
        self,
        source: Callable[[], Awaitable[Path]],
        delay_ms: int,
        stream: RestartingStream | None,
        media_url: str,
        line_percent: int | None = None,
        cache: SubtitleCache | None = None,
    ) -> Path:
        """The track moved by ``delay - offset``, the offset measured once the output exists, and
        placed at ``line_percent`` (None: the receiver's place)."""
        base = await source()
        offset = 0.0 if stream is None else await stream.measured_offset(media_url)
        shift = delay_ms - round(offset * 1000)
        return await asyncio.to_thread(
            shifted_file,
            cache or self._cache,
            base,
            shift,
            limit=None,
            line_percent=line_percent,
        )

    async def _drop_output(self, *, keep_relay: bool = False) -> None:
        head, self._head_window = self._head_window, None
        output, self._output = self._output, None
        self._output_generation = None
        try:
            if head is not None:
                await _cancel_head_tasks(head)
            if output is not None:
                shown = self._snapshot.progress
                if shown.buffered_end is not None:  # nothing is written for the device any more
                    self._emit(PositionChanged(Progress(shown.position, shown.duration)))
                if output.stream is not None:
                    await output.stream.stop()
                elif output.url is not None and self._server is not None:
                    self._server.revoke(output.url)
        finally:
            if not keep_relay:
                session, self._relay_session = self._relay_session, None
                if session is not None and self._relay is not None:
                    self._relay.revoke(session.token)
                stale = list(self._web_sub_paths.values())
                self._web_sub_paths.clear()
                if stale:
                    await asyncio.shield(asyncio.to_thread(_unlink_paths, stale))
            if head is not None:
                await asyncio.shield(asyncio.to_thread(shutil.rmtree, head.temp_dir, True))

    async def _load_ended(self, ended: LoadEnded) -> None:
        """The device ended our current load (end of media, error, stop from the TV)."""
        if ended.generation != self._output_generation or self._loading():
            return  # an older load, or one a newer load is replacing
        if self._current_source is PlaybackSource.WEB_STREAM:
            session = self._relay_session
            playing = self._playing_web_stream
            if ended.reason is EndReason.ERROR:
                if session is not None and session.expired:
                    await self._handle_web_stream_expired()
                    return
                code = (
                    session.last_error
                    if session is not None and session.last_error is not None
                    else CastPlaybackError.code
                )
                self._error(code)
            elif ended.reason is EndReason.FINISHED and playing is not None:
                key = self._page_key_for(playing)
                await self._save_web_resume(key, 0.0, self._duration(), watched=True)
            await self._drop_output()
            if ended.reason is EndReason.FINISHED and self._snapshot.power.shutdown_after_current:
                if self._web_phase is not WebStreamPhase.REFRESHING:
                    self._web_phase = (
                        WebStreamPhase.READY
                        if self._web_stream is not None
                        else WebStreamPhase.IDLE
                    )
                    self._emit_web_stream()
                await self._start_shutdown_countdown()
                return
            if (
                ended.reason is EndReason.FINISHED
                and playing is not None
                and self._web_stream is playing
                and self._web_phase is not WebStreamPhase.REFRESHING
            ):
                await self._on_web_stream_finished(playing)
                return
            if self._web_phase is not WebStreamPhase.REFRESHING:
                self._web_phase = (
                    WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
                )
                self._emit_web_stream()
            return
        if ended.reason is EndReason.ERROR:
            self._error(CastPlaybackError.code)
        current = self._loaded_current()
        finished = current if ended.reason is EndReason.FINISHED else None
        if finished is not None:
            await self._mark_watched()
            await self._remember(finished, 0.0)  # played to the end: Play starts it from the top
        await self._drop_output()  # ffmpeg must not run on for nobody
        if ended.reason is EndReason.FINISHED:
            if self._snapshot.power.shutdown_after_current:
                await self._cancel_preload()
                await self._start_shutdown_countdown()
                return
            if finished is not None:  # auto-advance (M5.4.1): repeat and shuffle pick the next item
                target = self._step_target(+1, auto=True)
                if target is not None:
                    log.info("auto-advance to queue position %d", target)
                    await self._play_index(target, auto=True)

    # -- host computer shutdown (M11.21.3) ---------------------------------------------

    async def _probe_power(self) -> None:
        """Check whether this host supports shutdown; never fails start-up."""
        try:
            can = bool(await self._power.can_shutdown())
        except Exception:
            log.warning("power capability probe failed", exc_info=True)
            can = False
        self._set_power(dataclasses.replace(self._snapshot.power, can_shutdown=can))

    def _set_power(self, state: PowerState) -> None:
        if state != self._snapshot.power:
            self._emit(PowerChanged(state))

    def _set_shutdown_after_current(self, enabled: bool) -> None:
        if enabled and not self._snapshot.power.can_shutdown:
            raise PowerUnavailableError("computer shutdown unavailable")
        self._set_power(dataclasses.replace(self._snapshot.power, shutdown_after_current=enabled))

    async def _start_shutdown_countdown(self) -> None:
        """Disarm shutdown-after-current and run the 1 Hz cancellable countdown."""
        self._countdown_token += 1
        token = self._countdown_token
        old, self._countdown_task = self._countdown_task, None
        if old is not None and not old.done():
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
        self._set_power(
            dataclasses.replace(
                self._snapshot.power,
                shutdown_after_current=False,
                countdown_remaining_s=self._shutdown_countdown_s,
            )
        )
        self._countdown_task = asyncio.create_task(
            self._run_countdown(token), name="core-power-countdown"
        )

    async def _run_countdown(self, token: int) -> None:
        remaining = self._shutdown_countdown_s
        while remaining > 0:
            await asyncio.sleep(self._shutdown_tick_s)
            if token != self._countdown_token:
                return
            remaining -= 1
            self._set_power(
                dataclasses.replace(self._snapshot.power, countdown_remaining_s=remaining)
            )
        if token == self._countdown_token:
            self._commands.put_nowait(_CountdownExpired(token))

    async def _cancel_countdown(self) -> None:
        self._countdown_token += 1
        task, self._countdown_task = self._countdown_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._snapshot.power.countdown_remaining_s is not None:
            self._set_power(dataclasses.replace(self._snapshot.power, countdown_remaining_s=None))

    async def _power_off(self, *, clear_countdown_before: bool) -> None:
        if self._powering_off:
            return
        if not self._snapshot.power.can_shutdown:
            await self._cancel_countdown()
            raise PowerUnavailableError("computer shutdown unavailable")
        self._powering_off = True
        try:
            if clear_countdown_before:
                await self._cancel_countdown()
            else:
                self._countdown_token += 1
                task, self._countdown_task = self._countdown_task, None
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if self._snapshot.power.shutdown_after_current:
                self._set_power(
                    dataclasses.replace(self._snapshot.power, shutdown_after_current=False)
                )
            await self._prepare_for_power_off()
            log.info("requesting host computer power off")
            await self._power.power_off()
        except Exception:
            self._powering_off = False
            raise
        finally:
            if self._snapshot.power.countdown_remaining_s is not None:
                self._set_power(
                    dataclasses.replace(self._snapshot.power, countdown_remaining_s=None)
                )

    async def _prepare_for_power_off(self) -> None:
        """Stop playback, ffmpeg and background jobs, then flush SQLite before host power-off."""
        here = self._here()
        self._resume_at = self._pending_play = None
        await self._cancel_subtitle_prefetch()
        await self._cancel_preload()
        await self._cancel_load()
        on_device = (
            self._machine.state in _SESSION_STATES or self._machine.state is PlayerState.LOADING
        )
        self._playing_clock = None
        self._machine.cancel()
        self._sync_state()
        try:
            if on_device:
                await _quietly(self._adapter.stop())
        finally:
            await self._drop_output()
        await self._stop_sprite()
        if self._subtitle_worker is not None:
            worker, self._subtitle_worker = self._subtitle_worker, None
            await worker.close()
        await self._remember_here(here)
        if self._store is not None:
            try:
                await self._store.checkpoint()
            except StoreError as exc:
                log.warning("store checkpoint before power off failed: %s", exc.code)

    async def _video_encoder(self, ffmpeg: str) -> EncoderChoice:
        """The encoder for video transcodes (M8.5): detected once per ffmpeg and setting."""
        key = (ffmpeg, self._snapshot.settings.hardware_accel)
        if self._encoder is None or self._encoder[0] != key:
            choice = await self._deps.encoder(*key)
            log.info("video encoder: %s (%s)", choice.encoder.name, choice.reason)
            self._encoder = (key, choice)
        return self._encoder[1]

    def _encoder_fallback(self) -> bool:
        """Switch from a failed hardware encoder to libx264 until ffmpeg or the setting changes.

        False when the encoder in use is already libx264 (nothing to fall back to).
        """
        if self._encoder is None or not self._encoder[1].hardware:
            return False
        key, failed = self._encoder
        log.warning("%s failed; falling back to libx264", failed.encoder.name)
        self._encoder = (key, EncoderChoice(LIBX264, f"{failed.encoder.name} failed in a job"))
        return True

    async def _get_tools(self) -> FfmpegTools:
        if self._tools is None:
            find = self._deps.tools
            self._tools = await (
                find()
                if find is not None
                else find_configured_tools_async(self._snapshot.settings.ffmpeg_path)
            )
        return self._tools

    # -- adapter and discovery events (actor loop) -------------------------------------

    def _on_cast_event(self, event: CastEvent) -> None:
        if isinstance(event, ReceiverStatus):
            was_ours, self._receiver_ours = self._receiver_ours, event.is_ours
            if self._stop_owed and self._connected:
                # first receiver status after the reconnect: only our own app is ever stopped
                self._stop_owed = event.is_ours
                if event.is_ours:
                    self._commands.put_nowait(_OwedStop())
            if (
                was_ours
                and not event.is_ours
                and (self._machine.has_load or self._web_active_wait())
            ):
                log.info("another app took the receiver")
                self._release(CastTakenOverError.code)
        elif (
            event == ConnectionEvent(ConnectionState.DISCONNECTED)
            and self._device is not None
            and (self._machine.has_load or self._web_active_wait())
        ):
            self._release(DeviceLostError.code)  # closed for good: keep the position
        step = self._machine.feed(event)
        self._sync_state()
        if step.ended is not None:
            self._commands.put_nowait(step.ended)
        if isinstance(event, ReceiverStatus):
            volume = _volume(event)
            if volume != self._snapshot.volume:
                self._emit(VolumeChanged(volume))
        elif isinstance(event, MediaStatus) and not step.stale:
            self._time_playing(event)
            self._on_media_status(event)
        elif isinstance(event, ConnectionEvent):
            self._on_connection(event.state)

    def _time_playing(self, status: MediaStatus) -> None:
        """M6.15.1: log at INFO how long a LOAD or a seek took to reach PLAYING; M6.15.5: and a
        LOAD to steady playback (its first PLAYING with no BUFFERING after it)."""
        clock = self._playing_clock
        if clock is None or status.state is CastState.UNKNOWN:
            return
        what, start, buffered = clock
        if status.state is CastState.BUFFERING:
            self._playing_clock = (what, start, True)
            return
        if status.state is not CastState.PLAYING:
            self._playing_clock = None  # PAUSED or IDLE first: no PLAYING of this request to time
            return
        seconds = time.monotonic() - start
        if not what.endswith(_STEADY) and (what != "seek" or buffered):
            log.info("%s: first PLAYING %.2f s after the request", what, seconds)
            if what == "seek":
                self._playing_clock = None
                return
            clock = self._playing_clock = (what + _STEADY, start, False)  # O1: time steady next
        # a seek's ack (D1) or a load's PLAYING (O1): it holds if no BUFFERING follows in time
        asyncio.get_running_loop().call_later(
            SEEK_ACK_WAIT_S, self._playing_settled, clock, seconds
        )

    def _playing_settled(self, clock: tuple[str, float, bool], seconds: float) -> None:
        """No BUFFERING (nor a new request, PAUSED or IDLE) followed this PLAYING: report it."""
        if self._playing_clock is not clock:
            return
        self._playing_clock = None
        what = clock[0]
        if what.endswith(_STEADY):
            what = what.removesuffix(_STEADY)
            log.info("%s: steady PLAYING %.2f s after the request", what, seconds)
        else:
            log.info("%s: first PLAYING %.2f s after the request", what, seconds)

    def _on_connection(self, state: ConnectionState) -> None:
        self._connected = state is ConnectionState.CONNECTED
        if self._connected:
            self._cancel_give_up()
            if self._machine.has_load:
                self._commands.put_nowait(_Resync())
        elif state is not ConnectionState.CONNECTING:  # LOST, FAILED, DISCONNECTED
            self._start_reconnect()

    def _on_media_status(self, status: MediaStatus) -> None:
        output = self._output
        if output is None or status.content_id != output.current_url:
            return
        if self._machine.state not in _SESSION_STATES:
            return  # IDLE resets the receiver clock to 0: not a position
        self._last_status = status
        if self._pending_play is not None:  # the load landed: apply the press made in LOADING
            self._commands.put_nowait(_OwedPress(self._pending_play))
            self._pending_play = None
        if (
            self._texts
            and not self._style_owed
            and self._sent_style != self._snapshot.settings.subtitle_style
        ):
            self._style_owed = True
            self._commands.put_nowait(_OwedStyle())
        position = output.to_media(status.current_time)
        if self._seek_reached(position):
            self._seek_target = None  # from now on the device's position is the real one
            self._web_seek_target = None
        self._emit(PositionChanged(self._progress(position)))
        self._maybe_switch_head_to_full(position)

    def _on_device_event(self, event: DeviceEvent) -> None:
        new, current = event.device, self._device
        if (
            current is not None
            and event.kind is DeviceEventKind.UPDATED
            and new.uuid == current.uuid
        ):
            # a changed override reaches the next plan; the connection keeps its own info
            self._device = dataclasses.replace(
                current, profile=new.profile, profile_source=new.profile_source
            )
        if (
            new.uuid == self._auto_device
            and event.kind is not DeviceEventKind.REMOVED
            and current is None
        ):
            self._commands.put_nowait(_AutoConnect(new.uuid))
        self._emit_devices()

    async def _autosave(self) -> None:
        """M5.3.1: every ``save_interval`` while playing, queue a memory write (the worker runs
        it, as every write; an unchanged position writes nothing)."""
        while True:
            await asyncio.sleep(self._save_interval)
            if self._machine.state is PlayerState.PLAYING:
                self._commands.put_nowait(_PeriodicSave())

    async def _tick(self) -> None:
        """Interpolated position and buffered range between receiver statuses (M4.4.1).

        shortcut: the position is not clamped to the written range, so a transcode slower than
        real time shows it ahead until the device reports BUFFERING; clamp if users see it.
        """
        while True:
            await asyncio.sleep(self._tick_interval)
            if self._machine.state not in _SESSION_STATES or self._output is None:
                continue
            try:
                progress = self._progress(self._position_now())
            except ChromecastPlaylistError:  # a value Progress refuses: skip this tick
                log.debug("tick skipped", exc_info=True)
                continue
            if progress != self._snapshot.progress:
                self._emit(PositionChanged(progress))
            self._maybe_switch_head_to_full(progress.position)

    # -- state helpers -----------------------------------------------------------------

    def _require_device(self) -> Device:
        if self._device is None:
            raise NotConnectedError("no device selected")
        return self._device

    def _require_media(self) -> _Media:
        if self._media is None:
            raise NothingLoadedError("nothing is loaded")
        return self._media

    def _duration(self) -> float | None:
        return None if self._media is None else self._media.info.duration

    def _position_now(self) -> float:
        """The media position now: the last status moved on by the time since, while playing."""
        status, output = self._last_status, self._output
        if status is None or output is None:
            return self._snapshot.progress.position
        receiver = status.current_time
        if self._machine.state is PlayerState.PLAYING:
            receiver += max(time.monotonic() - status.received_at, 0.0) * status.playback_rate
        return output.to_media(receiver)

    def _progress(self, position: float) -> Progress:
        """``position`` with the duration and, for a growing output, the written range."""
        duration = self._duration()
        output = self._output
        stream = None if output is None else output.stream
        growing = None if stream is None else stream.output
        if stream is None or growing is None:
            return Progress(position, duration)
        start = stream.mapper.offset
        written = growing.job.progress
        out_us = None if written is None else written.out_time_us
        end = start + (out_us or 0) / 1_000_000
        done = growing.done
        if duration is not None:
            finished = done.done() and not done.cancelled() and done.exception() is None
            end = duration if finished else min(end, duration)
        return Progress(position, duration, start, max(end, start))

    def _active_cast_ids(self) -> tuple[int, ...]:
        if self._choices.burn_subtitle_index is not None:
            return ()
        head = self._head_window
        if head is not None and head.full_shown and self._subtitle_id == head.full_id:
            return (head.full_cast_id,)
        return tuple(t.cast_id for t in self._texts if t.track_id == self._subtitle_id)

    # -- events ------------------------------------------------------------------------

    def _emit(self, event: Event) -> None:
        if isinstance(event, PlanChanged):  # the full-path twin of plan.command (M6.6.2)
            argv, info = self._job_argv(), event.plan
            shown = info is not None and info.command is not None
            self._ffmpeg_command = format_command(argv) if shown and argv is not None else None
        self._snapshot = self._snapshot.apply(event)
        if self._throttle.admit(event, time.monotonic()):
            for callback in tuple(self._subscribers):
                self._deliver(callback, event)
            if isinstance(event, (StateChanged, PositionChanged, DevicesChanged)):
                self._schedule_extension_status()

    @staticmethod
    def _deliver(callback: Subscriber, event: Event) -> None:
        try:
            callback(event)
        except Exception:
            log.exception("an event subscriber failed")

    def _error(self, code: str, *, skipped: bool = False, detail: str | None = None) -> None:
        if self._current_source is PlaybackSource.WEB_STREAM or code.startswith("webstream_"):
            self._trace_web("error", code=code)
        item = (
            None
            if self._index is None
            or self._current_source is PlaybackSource.WEB_STREAM
            or code.startswith("webstream_")
            else self._queue[self._index].item_id
        )
        if code in FFMPEG_CODES:
            self._tools = None  # look again on the next use: ffmpeg may be fixed by then (M6.11)
        self._emit(ErrorOccurred(code, item, skipped, detail))

    def _sync_state(self) -> None:
        if self._machine.state is not self._snapshot.state:
            self._emit(StateChanged(self._machine.state))
            if self._machine.state is PlayerState.PLAYING:
                self._start_sprite()
                if self._current_source is PlaybackSource.WEB_STREAM:
                    self._web_refresh_used = False
        if (
            self._current_source is PlaybackSource.WEB_STREAM
            and self._web_phase is not WebStreamPhase.REFRESHING
            and self._web_switch is None
        ):
            if self._playing_web_stream is not self._web_stream:
                phase = (
                    WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
                )
            elif self._machine.state is PlayerState.LOADING:
                phase = WebStreamPhase.LOADING
            elif self._machine.state in _SESSION_STATES:
                phase = WebStreamPhase.PLAYING
            else:
                phase = (
                    WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
                )
            if phase is not self._web_phase:
                self._web_phase = phase
                self._emit_web_stream()

    # -- seek-preview sprites (M8.2) ---------------------------------------------------

    async def _set_thumbnails(self, media: _Media | None, plan: PlayPlan | None = None) -> None:
        """The thumbnails section of a new current item (None: nothing current): ``ready`` from
        the cache, ``pending`` until its first PLAYING made the sprite, or ``unavailable``. A job
        for another item is stopped; one for the same file goes on."""
        if not self._deps.thumbnails:
            return
        sprite = None if media is None or plan is None else _sprite_of(media, plan)
        running = self._sprite_task is not None and not self._sprite_task.done()
        owed = self._sprite
        if sprite is not None and running and owed is not None and owed.key == sprite.key:
            self._sprite = sprite  # the same file again: let its job finish
            self._emit_thumbnails(ThumbnailInfo(sprite.item_id, ThumbnailStatus.PENDING))
            return
        await self._stop_sprite()
        self._sprite = None
        if media is None:
            self._emit_thumbnails(None)
            return
        item_id = media.item.item_id
        if sprite is None:
            self._emit_thumbnails(ThumbnailInfo(item_id, ThumbnailStatus.UNAVAILABLE))
            return
        root = thumbnails.thumbnails_dir()
        cached = await asyncio.to_thread(thumbnails.lookup, sprite.key, item_id, root)
        self._sprite = None if cached is not None else sprite
        self._emit_thumbnails(cached or ThumbnailInfo(item_id, ThumbnailStatus.PENDING))

    def _start_sprite(self) -> None:
        """At a PLAYING: start the current item's sprite job if one is owed and none runs."""
        sprite = self._sprite
        if sprite is None or (self._sprite_task is not None and not self._sprite_task.done()):
            return
        self._sprite_task = asyncio.create_task(self._make_sprite(sprite), name="core-sprite")

    async def _make_sprite(self, sprite: _Sprite) -> None:
        root = thumbnails.thumbnails_dir()
        try:
            head = self._head_window
            if head is not None and head.task is not None and not head.task.done():
                await asyncio.wait({head.task})
            if self._subtitle_worker is not None:
                await self._subtitle_worker.wait_idle()
            tools = await self._get_tools()
            if not self._sprites_swept:
                self._sprites_swept = True
                await asyncio.to_thread(thumbnails.sweep_partials, root)
            info = await thumbnails.generate(
                tools.ffmpeg,
                sprite.source,
                sprite.stream_index,
                sprite.duration,
                sprite.key,
                sprite.item_id,
                root,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never an error event: a missing preview is not the user's
            code = exc.code if isinstance(exc, ChromecastPlaylistError) else type(exc).__name__
            log.warning("thumbnails: failed %s (%s)", sprite.source.name, code)
            info = ThumbnailInfo(sprite.item_id, ThumbnailStatus.UNAVAILABLE)
        if self._sprite is not None and self._sprite.key == sprite.key:
            current = self._sprite.item_id
            self._sprite = None
            self._emit_thumbnails(dataclasses.replace(info, item_id=current))

    async def _stop_sprite(self) -> None:
        task, self._sprite_task = self._sprite_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _emit_thumbnails(self, info: ThumbnailInfo | None) -> None:
        if info != self._snapshot.thumbnails:
            self._emit(ThumbnailsChanged(info))

    def _plan_info(self) -> PlanInfo | None:
        """The plan section: the current plan with the command of the current output's job."""
        if self._plan is None:
            return None
        return PlanInfo.of(self._plan, self._job_argv())

    def _job_argv(self) -> Sequence[str] | None:
        """The exact command of the current output's ffmpeg job; None when none runs."""
        output = self._output
        growing = None if output is None or output.stream is None else output.stream.output
        return None if growing is None else growing.job.command

    # -- row data (M6.9) ---------------------------------------------------------------

    def _entry(self, pl: Playlist | None, item: PlaylistItem) -> QueueEntry:
        """The row of ``item`` of ``pl``: its note (by fingerprint, else by path), the
        playlist memory and the last existence check. No path leaves here."""
        keys = (item.fingerprint, self._note_paths.get(item.path))
        note = next(
            (n for k in keys if k is not None and (n := self._notes.get(k)) is not None),
            MediaNote(),
        )
        duration = item.duration if item.duration is not None else note.duration
        resume_at = None
        if pl is not None and pl.remembered == item.item_id:
            resume_at = self._resume_rule.start_at(pl.remembered_at, duration) or None
        return QueueEntry(
            item.item_id,
            item.display_title,
            duration,
            resume_at,
            note.watched,
            self._exists.get(item.path) is False,
            note.audio_language,
            note.subtitle_language,
            note.mode,
        )

    def _set_note(self, media: _Media, **changes: Any) -> None:
        """Update the note of the media's file (memory only; callers wrote the store)."""
        fingerprint = media.fingerprint
        if fingerprint is None:
            return
        old = self._notes.get(fingerprint, MediaNote())
        self._notes[fingerprint] = dataclasses.replace(old, duration=media.info.duration, **changes)
        self._note_paths[media.item.path] = fingerprint
        self._emit_entries()

    def _set_exists(self, path: Path, exists: bool) -> None:
        was_missing = self._exists.get(path) is False
        self._exists[path] = exists
        if was_missing == exists:  # the missing flag flipped
            self._emit_entries()

    def _check_paths(self, items: Iterable[PlaylistItem]) -> None:
        """Look up, off the loop, whether the files not checked yet are there; the rows follow.

        shortcut: a file deleted after its check shows as missing only after a failed load or a
        restart; add a periodic re-check if users ask for it.
        """
        unknown = list(dict.fromkeys(i.path for i in items if i.path not in self._exists))
        if unknown:
            task = asyncio.create_task(self._check_work(unknown), name="core-path-check")
            self._checks.add(task)
            task.add_done_callback(self._checks.discard)

    async def _check_work(self, paths: list[Path]) -> None:
        # os.path.exists: False on any error (Path.exists raises PermissionError)
        gone = await asyncio.to_thread(lambda: {p for p in paths if not os.path.exists(p)})  # noqa: PTH110
        for path in paths:
            self._exists.setdefault(path, path not in gone)  # a load since knows better
        self._emit_entries()

    def media_durations(self, paths: Sequence[Path]) -> tuple[dict[Path, float], bool]:
        """The known durations of library files (``GET /api/browse``, M7.23.4) and True while
        one of the others is still waiting for its background probe; the unknown ones go to the
        front of the probe queue (the folder on screen first). Call it on the core thread (the
        web listener runs there)."""
        known: dict[Path, float] = {}
        for path in paths:
            note = self._notes.get(self._note_paths.get(path, ""))
            if note is not None and note.duration is not None:
                known[path] = note.duration
        self._queue_durations([p for p in paths if p not in known], first=True)
        pending = any(p in self._duration_seen and p not in self._duration_done for p in paths)
        return known, pending

    def _probe_durations(self, items: Iterable[PlaylistItem]) -> None:
        """Find, in the background, the duration of rows that show none (never played, M7.23.4).
        See :meth:`_queue_durations`."""
        self._queue_durations([i.path for i in items if self._entry(None, i).duration is None])

    def _queue_durations(self, paths: Sequence[Path], *, first: bool = False) -> None:
        """Probe ``paths`` in the background: at most ``DURATION_PROBES`` ffprobes at a time,
        each file once per run; the result is kept in the store (a media row), so the next
        start knows it. ``first``: before the files queued earlier."""
        if not self._deps.durations:
            return
        new = [p for p in dict.fromkeys(paths) if p not in self._duration_seen]
        self._duration_seen.update(new)
        if first:
            self._duration_todo.extendleft(reversed(new))
        else:
            self._duration_todo.extend(new)
        while self._duration_todo and self._duration_workers < DURATION_PROBES:
            self._duration_workers += 1
            task = asyncio.create_task(self._duration_work(), name="core-duration-probe")
            self._checks.add(task)
            task.add_done_callback(self._checks.discard)

    async def _duration_work(self) -> None:
        found = 0
        try:
            while self._duration_todo:
                path = self._duration_todo.popleft()
                try:
                    found += await self._probe_duration(path)
                except FfmpegNotFoundError:  # no ffprobe: no point trying the others
                    self._duration_done.update(self._duration_todo)
                    self._duration_todo.clear()
                except ChromecastPlaylistError as exc:  # a load of that file reports it
                    log.debug("no duration for %s: %s", path.name, exc.code)
                finally:
                    self._duration_done.add(path)
                if found >= DURATION_EMIT_EVERY:
                    found = 0
                    self._emit_entries()
        finally:
            self._duration_workers -= 1
            if found:
                self._emit_entries()

    async def _probe_duration(self, path: Path) -> int:
        """1: the duration of ``path`` is known now; 0: the file has none."""
        info = await probe(path, ffprobe=(await self._get_tools()).ffprobe)
        if info.duration is None:
            return 0
        fingerprint = await self._fingerprints.compute_async(path, info.duration)
        if self._store is not None:
            try:
                await self._store.run(
                    functools.partial(
                        resume.save_duration,
                        fingerprint=fingerprint,
                        path=path,
                        duration=info.duration,
                    )
                )
            except StoreError as exc:  # the rows still show it until the app closes
                log.warning("writing a duration failed: %s", exc.code)
        old = self._notes.get(fingerprint, MediaNote())
        self._notes[fingerprint] = dataclasses.replace(old, duration=info.duration)
        self._note_paths[path] = fingerprint
        return 1

    async def _cancel_checks(self) -> None:
        tasks = list(self._checks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _queue_state(self) -> QueueState:
        pl = None if self._active is None else self._playlists.get(self._active)
        entries = tuple(self._entry(pl, item) for item in self._queue)
        current = None if self._index is None else self._queue[self._index].item_id
        return QueueState(entries, current)

    def _playlists_state(self) -> PlaylistsState:
        infos = tuple(
            PlaylistInfo.of(pl, functools.partial(self._entry, pl))
            for pl in self._playlists.values()
        )
        return PlaylistsState(infos, self._active)

    def _emit_queue(self) -> None:
        self._emit(QueueChanged(self._queue_state()))

    def _emit_playlists(self) -> None:
        self._emit(PlaylistsChanged(self._playlists_state()))

    def _emit_entries(self) -> None:
        """Row data changed: send the sections whose rows differ from the snapshot."""
        state = self._playlists_state()
        if state != self._snapshot.playlists:
            self._emit(PlaylistsChanged(state))
        queue = self._queue_state()
        if queue != self._snapshot.queue:
            self._emit(QueueChanged(queue))

    def _emit_devices(self) -> None:
        available = tuple(
            DeviceSummary(
                d.uuid,
                d.name,
                d.info.model,
                d.info.cast_type or "cast",
                d.profile.id if d.profile_source is SelectionSource.OVERRIDE else None,
            )
            for d in self._devices.devices
        )
        selected = None if self._device is None else self._device.uuid
        at = {d.info.host: d.uuid for d in self._devices.devices}
        manual = tuple(ManualDevice(h, at.get(h)) for h in self._devices.manual_hosts)
        self._emit(
            DevicesChanged(
                DeviceState(available, selected, profiles=profile_options(), manual=manual)
            )
        )

    def _emit_tracks(self) -> None:
        media = self._media
        if media is None:
            return
        info = media.info
        web_tracks = tuple(
            Track(
                id=f"x:{len(media.external) + n}",
                kind=TrackKind.SUBTITLE,
                codec=sub.format,
                language=sub.language,
                title=sub.label,
                default=sub.default,
                external=True,
            )
            for n, sub in enumerate(media.web_subtitles)
        )
        available = (
            *(Track.from_audio(a) for a in info.audio),
            *(Track.from_subtitle(s) for s in info.subtitles),
            *(Track.from_external(x, n) for n, x in enumerate(media.external)),
            *web_tracks,
        )
        audio = None if self._plan is None else self._plan.audio_index
        self._emit(
            TracksChanged(
                TrackState(
                    available,
                    None if audio is None else f"a:{audio}",
                    self._subtitle_id,
                    self._delay_ms,
                )
            )
        )

    def _media_summary(self) -> MediaSummary | None:
        if self._media is None or self._plan is None:
            return None
        return MediaSummary.from_media(
            self._media.info, self._plan, self._snapshot.tracks, source=self._media.web_source
        )

    def _emit_media(self, *, clear: bool = False) -> None:
        summary = None if clear else self._media_summary()
        if summary != self._snapshot.media:
            self._emit(MediaChanged(summary))

    # -- web stream playback (FT2.6) ---------------------------------------------------

    def _page_key_for(self, stream: CapturedStream) -> str:
        urls = [stream.page_url, *(ep.url for ep in stream.episodes if ep.url)]
        ignore = constant_query_params(urls)
        return page_key(stream.page_url, ignore_params=ignore)

    def _episode_keys(self, stream: CapturedStream) -> list[str | None]:
        urls = [stream.page_url, *(ep.url for ep in stream.episodes if ep.url)]
        ignore = constant_query_params(urls)
        return [
            page_key(ep.url, ignore_params=ignore) if ep.url else None for ep in stream.episodes
        ]

    async def _load_web_resumes(self, keys: Iterable[str]) -> None:
        if self._store is None:
            return
        missing = [k for k in dict.fromkeys(keys) if k and k not in self._web_resume]
        if not missing:
            return
        try:
            loaded = await self._store.run(
                functools.partial(resume.load_web_resume, page_keys=missing)
            )
        except StoreError as exc:
            log.warning("reading web stream resume failed: %s", exc.code)
            return
        self._web_resume.update(loaded)

    async def _save_web_resume(
        self,
        key: str,
        position: float,
        duration: float | None,
        *,
        watched: bool = False,
        quiet: bool = False,
    ) -> None:
        if self._web_seek_target == (key, position):
            self._cancel_seek_save()
        else:
            self._drop_seek_save()
        pos = _seconds(position)
        prev = self._web_resume.get(key)
        new_watched = watched or (prev.watched if prev is not None else False)
        new_dur = (
            duration if duration is not None else (prev.duration if prev is not None else None)
        )
        if prev is not None and (prev.position, prev.duration, prev.watched) == (
            pos,
            new_dur,
            new_watched,
        ):
            return
        if self._store is not None:
            try:
                await self._store.run(
                    functools.partial(
                        resume.save_web_resume,
                        page_key=key,
                        position=pos,
                        duration=new_dur,
                        watched=new_watched,
                    )
                )
            except StoreError as exc:
                log.warning("saving web stream resume failed: %s", exc.code)
                self._error(exc.code)
                return
        self._web_resume[key] = WebResume(position=pos, duration=new_dur, watched=new_watched)
        if not quiet:
            self._emit_web_stream()

    def _can_autostart_device(self) -> bool:
        if self._device is not None:
            return self._connected
        if self._last_device is not None and self._devices.get(self._last_device) is not None:
            return True
        return len(self._devices.devices) == 1

    def _current_episode_index(self, stream: CapturedStream) -> int | None:
        key = self._page_key_for(stream)
        ep_keys = self._episode_keys(stream)
        for idx, (ep, ep_key) in enumerate(zip(stream.episodes, ep_keys, strict=True)):
            if ep.current or (ep_key is not None and ep_key == key):
                return idx
        return None

    async def _handle_web_stream_received(self, stream: CapturedStream) -> None:
        self._trace_web(
            "received",
            domain=stream.domain,
            stream_host=urlsplit(stream.master_url).hostname,
            kind=stream.kind.value,
            variants=len(stream.variants),
            audio=len(stream.audio_renditions),
            subtitles=len(stream.subtitles),
            episodes=len(stream.episodes),
        )
        prev = self._web_stream
        if (
            prev is not None
            and prev.domain.lower() == stream.domain.lower()
            and prev.metadata.title.strip().lower() == stream.metadata.title.strip().lower()
        ):
            stream = dataclasses.replace(
                stream,
                poster=stream.poster or prev.poster,
                favicon=stream.favicon or prev.favicon,
            )
        key = self._page_key_for(stream)
        ep_keys = [k for k in self._episode_keys(stream) if k is not None]
        await self._load_web_resumes([key, *ep_keys])
        self._web_queued_episode_index = None

        if self._web_phase is WebStreamPhase.REFRESHING:
            same_page = self._web_refresh_page_key == key
            resume_at = self._web_refresh_at
            use_resume = self._web_refresh_resume
            self._cancel_web_refresh()
            if same_page:
                self._web_stream = stream
                log.info(
                    "web stream refreshed; resuming at %s",
                    f"{resume_at:.1f} s"
                    if resume_at is not None
                    else ("saved position" if use_resume else "0.0 s"),
                )
                try:
                    await self._play_web_stream(
                        resume=use_resume, start_at=resume_at, keep_refresh_used=True
                    )
                except BaseException:
                    self._web_phase = WebStreamPhase.READY
                    self._emit_web_stream()
                    raise
                return

        sw = self._web_switch
        if sw is not None:
            if sw.follow_tab and self._web_phase is WebStreamPhase.NEEDS_PICK:
                if stream.tab_id == sw.tab_id:
                    await self._cancel_web_switch(notify=False)
                    if self._extension is not None:
                        await self._extension.send_command(
                            {"type": "follow_tab", "tab_id": sw.tab_id, "active": False}
                        )
                    self._web_stream = stream
                    try:
                        await self._play_web_stream(resume=True)
                    except BaseException:
                        self._web_phase = WebStreamPhase.READY
                        self._emit_web_stream()
                        raise
                    return
                await self._cancel_web_switch(notify=True)
            else:
                same_url = False
                if sw.target_url is not None:
                    urls = [
                        stream.page_url,
                        sw.target_url,
                        *(ep.url for ep in stream.episodes if ep.url),
                    ]
                    ignore = constant_query_params(urls)
                    same_url = page_key(sw.target_url, ignore_params=ignore) == page_key(
                        stream.page_url, ignore_params=ignore
                    )
                if stream.tab_id == sw.tab_id or same_url:
                    use_resume = sw.resume
                    await self._cancel_web_switch(notify=False)
                    self._web_stream = stream
                    try:
                        await self._play_web_stream(resume=use_resume)
                    except BaseException:
                        self._web_phase = WebStreamPhase.READY
                        self._emit_web_stream()
                        raise
                    return
                await self._cancel_web_switch(notify=True)

        busy = (
            self._machine.state in _SESSION_STATES
            or self._machine.state is PlayerState.LOADING
            or self._loading()
        )
        if (
            busy
            and self._current_source is PlaybackSource.WEB_STREAM
            and self._playing_web_stream is not None
            and self._page_key_for(self._playing_web_stream) == key
        ):
            self._web_stream = stream
            self._playing_web_stream = stream
            self._web_phase = (
                WebStreamPhase.LOADING
                if self._machine.state is PlayerState.LOADING or self._loading()
                else WebStreamPhase.PLAYING
            )
            self._emit_web_stream()
            return

        self._web_stream = stream
        if (
            not busy
            and self._snapshot.settings.web_stream_autostart
            and self._can_autostart_device()
        ):
            try:
                await self._play_web_stream(resume=True)
            except BaseException:
                self._web_phase = WebStreamPhase.READY
                self._emit_web_stream()
                raise
            return
        self._web_phase = WebStreamPhase.READY
        self._emit_web_stream()

    async def _play_web_stream(
        self,
        *,
        resume: bool = True,
        start_at: float | None = None,
        keep_refresh_used: bool = False,
    ) -> None:
        stream = self._web_stream
        if stream is None:
            raise WebStreamNotReadyError("no web stream is ready to play")
        if self._web_queued_episode_index is not None and start_at is None:
            queued = self._web_queued_episode_index
            await self._play_web_episode(queued, resume=resume)
            return
        self._require_online()
        here = self._here()
        web_here = self._web_here()
        await self._remember_here(here, web_here=web_here)
        if self._device is None:
            await self._connect_for_play()
        self._cancel_web_refresh()
        await self._cancel_web_switch(notify=True)
        if not keep_refresh_used:
            self._web_refresh_used = False
        self._pending_play = None
        self._current_source = PlaybackSource.WEB_STREAM
        self._playing_web_stream = stream
        self._web_open_intent = (resume, start_at)
        self._web_phase = WebStreamPhase.LOADING
        self._emit_web_stream()
        await self._start_load(
            lambda: self._open_web_stream(stream, use_resume=resume, start_at=start_at)
        )

    async def _play_web_episode(
        self, index: int, *, auto: bool = False, resume: bool = True
    ) -> None:
        """Switch to episode ``index`` of the current web stream's episode list (FT2.7)."""
        stream = self._web_stream
        if stream is None or not (0 <= index < len(stream.episodes)):
            raise WebStreamNotReadyError("no web episode at that index")
        cur_idx = self._current_episode_index(stream)
        if (
            not auto
            and self._web_queued_episode_index is None
            and self._web_switch is None
            and cur_idx == index
        ):
            if (
                self._current_source is PlaybackSource.WEB_STREAM
                and self._playing_web_stream is stream
                and self._web_phase in (WebStreamPhase.PLAYING, WebStreamPhase.LOADING)
            ):
                return  # already playing/loading this episode (design 4.3)
            await self._play_web_stream(resume=resume)
            return

        self._require_online()
        here = self._here()
        web_here = self._web_here()
        await self._remember_here(here, web_here=web_here)
        if self._device is None:
            await self._connect_for_play()

        self._cancel_web_refresh()
        await self._cancel_web_switch(notify=True)
        self._web_queued_episode_index = None
        self._web_open_intent = None
        self._pending_play = None

        # Stop any currently playing item before switching so old playback cannot fire FINISHED.
        if self._machine.state in _SESSION_STATES or self._loading():
            await self._cancel_subtitle_prefetch()
            await self._cancel_load()
            await self._end_session()
            self._emit_media(clear=True)

        self._current_source = PlaybackSource.WEB_STREAM
        ep = stream.episodes[index]
        ext = self._extension
        if ext is None or ext.state.browser is None:
            self._web_phase = WebStreamPhase.READY
            self._emit_web_stream()
            self._error(WebStreamNotConnectedError.code)
            return

        is_next = auto or (cur_idx is not None and index == cur_idx + 1)
        sw = self._new_web_switch(
            tab_id=stream.tab_id,
            origin_page_key=self._page_key_for(stream),
            target_index=index,
            target_number=ep.number,
            target_title=ep.title,
            target_url=ep.url,
            episode_label=ep.label,
            next_control=(ep.url is None and is_next),
            resume=resume,
        )
        self._web_switch = sw
        if not ext.state.online or not ext.state.enabled:
            sw.awaiting_reconnect = True
            self._web_phase = WebStreamPhase.NEEDS_BROWSER
            self._emit_web_stream()
            if ext.state.online and not ext.state.enabled and not auto:
                self._error(WebStreamExtensionOffError.code)
            return

        sw.step = SwitchStep.OPENED
        self._web_phase = WebStreamPhase.SWITCHING
        self._emit_web_stream()
        sent = await self._send_web_switch_load(sw)
        if not sent:
            sw.awaiting_reconnect = True
            sw.step = None
            self._web_phase = WebStreamPhase.NEEDS_BROWSER
            self._emit_web_stream()

    async def _step_web_episode(self, delta: int) -> None:
        stream = self._web_stream
        if stream is None:
            raise WebStreamNotReadyError("no web stream to step")
        if not stream.episodes:
            if delta > 0:
                self._error(WebStreamNoNextError.code)
            return
        if self._web_switch is not None and self._web_switch.target_index is not None:
            base = self._web_switch.target_index
        elif self._web_queued_episode_index is not None:
            base = self._web_queued_episode_index
        else:
            cur = self._current_episode_index(stream)
            base = 0 if cur is None else cur
        target = base + delta
        if target >= len(stream.episodes):
            self._error(WebStreamNoNextError.code)
            return
        if target < 0:
            # Previous on the first episode replays it from the start (same rule as playlists).
            if self._current_episode_index(stream) == 0 and self._web_switch is None:
                await self._play_web_stream(resume=False)
            else:
                await self._play_web_episode(0, resume=False)
            return
        await self._play_web_episode(target, resume=True)

    async def _on_web_stream_finished(self, playing: CapturedStream) -> None:
        """Handle natural end of a web stream episode (auto-advance, W10, W7, Autoplay off)."""
        auto_next = self._snapshot.settings.web_stream_auto_next
        if playing.episodes:
            cur_idx = self._current_episode_index(playing)
            next_idx = (
                cur_idx + 1 if cur_idx is not None and cur_idx + 1 < len(playing.episodes) else None
            )
            if next_idx is None:
                self._web_phase = WebStreamPhase.READY
                self._emit_web_stream()
                self._error(WebStreamNoNextError.code)
                return
            if auto_next:
                log.info("web stream auto-advance to episode index %d", next_idx)
                await self._play_web_episode(next_idx, auto=True, resume=True)
                return
            self._web_queued_episode_index = next_idx
            self._web_phase = WebStreamPhase.READY
            self._emit_web_stream()
            return

        # No episode list on the page: try the page's Next control, else W7 follow-tab.
        if auto_next:
            await self._start_next_without_list(playing)
            return
        self._web_phase = WebStreamPhase.READY
        self._emit_web_stream()

    async def _start_next_without_list(self, playing: CapturedStream) -> None:
        ext = self._extension
        if ext is None or ext.state.browser is None:
            self._web_phase = WebStreamPhase.READY
            self._emit_web_stream()
            return
        sw = self._new_web_switch(
            tab_id=playing.tab_id,
            origin_page_key=self._page_key_for(playing),
            next_control=True,
            follow_tab=True,
            resume=True,
        )
        self._web_switch = sw
        if ext.state.online and ext.state.enabled:
            sw.step = SwitchStep.OPENED
            self._web_phase = WebStreamPhase.SWITCHING
            self._emit_web_stream()
            sent = await self._send_web_switch_load(sw)
            if sent:
                return
        sw.step = None
        sw.follow_tab = True
        self._web_phase = WebStreamPhase.NEEDS_PICK
        self._emit_web_stream()

    def _new_web_switch(
        self,
        *,
        tab_id: int,
        origin_page_key: str,
        target_index: int | None = None,
        target_number: int | None = None,
        target_title: str | None = None,
        target_url: str | None = None,
        episode_label: str | None = None,
        next_control: bool = False,
        follow_tab: bool = False,
        resume: bool = True,
    ) -> _WebSwitch:
        self._web_switch_token += 1
        token = self._web_switch_token
        timer = asyncio.get_running_loop().call_later(
            self._web_wait_timeout_s,
            self._commands.put_nowait,
            _WebStreamSwitchTimeout(token),
        )
        return _WebSwitch(
            token=token,
            switch_id=f"sw-{token}",
            tab_id=tab_id,
            origin_page_key=origin_page_key,
            target_index=target_index,
            target_number=target_number,
            target_title=target_title,
            target_url=target_url,
            episode_label=episode_label,
            next_control=next_control,
            timer=timer,
            follow_tab=follow_tab,
            resume=resume,
        )

    async def _send_web_switch_load(self, sw: _WebSwitch) -> bool:
        ext = self._extension
        if ext is None:
            return False
        payload: dict[str, object] = {
            "type": "load_episode",
            "id": sw.switch_id,
            "tab_id": sw.tab_id,
            "show_tab": self._snapshot.settings.web_stream_show_tab,
            "refresh": False,
        }
        if sw.target_url is not None:
            payload["url"] = sw.target_url
        if sw.next_control:
            payload["next_control"] = True
        if sw.target_number is not None:
            payload["episode_number"] = sw.target_number
        if sw.target_title is not None:
            payload["episode_title"] = sw.target_title
        if sw.episode_label is not None:
            payload["episode_label"] = sw.episode_label
        return await ext.send_command(payload)

    async def _show_episode_tab(self) -> None:
        ext = self._extension
        if ext is None:
            return
        tab_id = (
            self._web_switch.tab_id
            if self._web_switch is not None
            else (self._web_stream.tab_id if self._web_stream is not None else None)
        )
        if tab_id is not None:
            await ext.send_command({"type": "show_tab", "tab_id": tab_id})

    async def _handle_web_extension_event(self, kind: str, data: Mapping[str, object]) -> None:
        sw = self._web_switch
        if sw is None or data.get("id") != sw.switch_id:
            return
        self._trace_web(
            kind,
            switch_step=data.get("step"),
            status=data.get("status"),
            code=data.get("code"),
        )
        if kind == "switch_progress":
            raw_step = str(data.get("step", ""))
            if raw_step in SwitchStep._value2member_map_:
                sw.step = SwitchStep(raw_step)
                if self._web_phase is not WebStreamPhase.SWITCHING:
                    self._web_phase = WebStreamPhase.SWITCHING
                self._emit_web_stream()
            return
        if kind == "switch_status":
            status = str(data.get("status", ""))
            if status == "needs_click":
                sw.step = None
                self._web_phase = WebStreamPhase.NEEDS_CLICK
                self._emit_web_stream()
            elif status == "needs_tab":
                sw.step = None
                self._web_phase = WebStreamPhase.NEEDS_TAB
                self._emit_web_stream()
            elif status == "needs_pick":
                sw.step = None
                sw.follow_tab = True
                self._web_phase = WebStreamPhase.NEEDS_PICK
                self._emit_web_stream()
                if self._extension is not None:
                    await self._extension.send_command(
                        {"type": "follow_tab", "tab_id": sw.tab_id, "active": True}
                    )
            elif status == "cancelled":
                await self._cancel_web_switch(notify=False)
                self._web_phase = (
                    WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
                )
                self._emit_web_stream()
            elif status == "failed":
                raw_code = data.get("code")
                code = (
                    raw_code
                    if isinstance(raw_code, str) and raw_code in _EXT_FAIL_CODES
                    else WebStreamNoStreamError.code
                )
                await self._cancel_web_switch(notify=False)
                self._web_phase = (
                    WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
                )
                self._emit_web_stream()
                self._error(code)

    async def _handle_web_extension_ready(self) -> None:
        sw = self._web_switch
        ext = self._extension
        if sw is None or ext is None or not ext.state.online or not ext.state.enabled:
            return
        if sw.awaiting_reconnect:
            sw.awaiting_reconnect = False
            sw.step = SwitchStep.OPENED
            self._web_phase = WebStreamPhase.SWITCHING
            self._emit_web_stream()
            sent = await self._send_web_switch_load(sw)
            if not sent:
                sw.awaiting_reconnect = True
                sw.step = None
                self._web_phase = WebStreamPhase.NEEDS_BROWSER
                self._emit_web_stream()
        elif sw.follow_tab and self._web_phase is WebStreamPhase.NEEDS_PICK:
            await ext.send_command({"type": "follow_tab", "tab_id": sw.tab_id, "active": True})

    async def _handle_web_switch_timeout(self, token: int) -> None:
        sw = self._web_switch
        if sw is None or sw.token != token:
            return
        await self._cancel_web_switch(notify=True)
        self._web_phase = (
            WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
        )
        self._emit_web_stream()
        self._error(WebStreamEpisodeTimeoutError.code)

    async def _cancel_web_switch(self, *, notify: bool = False) -> None:
        sw, self._web_switch = self._web_switch, None
        if sw is None:
            return
        if sw.timer is not None:
            sw.timer.cancel()
        if notify and self._extension is not None:
            await self._extension.send_command({"type": "cancel_load", "id": sw.switch_id})
            if sw.follow_tab:
                await self._extension.send_command(
                    {"type": "follow_tab", "tab_id": sw.tab_id, "active": False}
                )

    def _schedule_extension_status(self) -> None:
        ext = self._extension
        if ext is None or not ext.wants_status or self._status_push_queued:
            return
        self._status_push_queued = True
        self._commands.put_nowait(_WebStreamPushStatus())

    async def _push_extension_status(self) -> None:
        ext = self._extension
        if ext is None or not ext.wants_status:
            return
        snap = self._snapshot
        ws = snap.web_stream
        device = self._device.info.name if self._device is not None else None
        up_next: dict[str, object] | None = None
        if ws.up_next_index is not None and 0 <= ws.up_next_index < len(ws.episodes):
            nxt = ws.episodes[ws.up_next_index]
            up_next = {"number": nxt.number, "title": nxt.title}
        pos = round(snap.progress.position) if snap.progress.position > 0 else 0
        dur = (
            round(snap.progress.duration)
            if snap.progress.duration is not None and snap.progress.duration > 0
            else None
        )
        tab_id = (
            self._web_switch.tab_id
            if self._web_switch is not None
            else (self._web_stream.tab_id if self._web_stream is not None else None)
        )
        await ext.send_status(
            {
                "type": "tv_status",
                "phase": ws.phase.value,
                "player_state": snap.state.value,
                "device": device,
                "title": ws.stream.title if ws.stream is not None else None,
                "season": ws.stream.season if ws.stream is not None else None,
                "episode": ws.stream.episode if ws.stream is not None else None,
                "episode_title": ws.stream.episode_title if ws.stream is not None else None,
                "position": pos if ws.current_source is PlaybackSource.WEB_STREAM else None,
                "duration": dur if ws.current_source is PlaybackSource.WEB_STREAM else None,
                "up_next": up_next,
                "auto_next": snap.settings.web_stream_auto_next,
                "show_tab": snap.settings.web_stream_show_tab,
                "target_episode": ws.target_episode,
                "switch_step": ws.switch_step.value if ws.switch_step is not None else None,
                "tab_id": tab_id,
            }
        )

    async def _open_web_stream(
        self,
        stream: CapturedStream,
        *,
        use_resume: bool = True,
        start_at: float | None = None,
    ) -> None:
        device = self._require_device()
        tools = await self._get_tools()
        settings = self._snapshot.settings
        await self._drop_output()
        relay = await self._ensure_relay()
        session = relay.register(
            stream,
            profile=device.profile,
            audio_languages=settings.audio_languages,
            audio_name=stream.metadata.audio_label,
            on_expired=self._on_relay_expired,
        )
        self._relay_session = session
        try:
            info = await probe_relay(session.media_url, ffprobe=tools.ffprobe)
            real_video = [v for v in info.video if v.codec.lower() not in STILL_IMAGE_CODECS]
            self._trace_web(
                "probed",
                video=real_video[0].codec if real_video else None,
                height=real_video[0].height if real_video else None,
                audio_codec=info.audio[0].codec if info.audio else None,
                duration=info.duration,
            )
            if not real_video and any(variant_lists_video(v) for v in stream.variants):
                raise WebStreamNoVideoError("no video stream found in the captured web stream")
            if (
                info.duration is None
                and stream.metadata.duration_s is not None
                and stream.metadata.duration_s > 0
            ):
                info = dataclasses.replace(info, duration=stream.metadata.duration_s)
            key = self._page_key_for(stream)
            fp = web_stream_fingerprint(key)
            item = PlaylistItem(
                item_id=f"web:{key}",
                path=Path("webstream"),
                title=_format_web_playing_title(stream),
                duration=info.duration,
                fingerprint=fp,
            )
            ext_browser = self._extension.state.browser if self._extension is not None else None
            web_source = WebSourceSummary(
                domain=stream.domain,
                server_label=stream.server_label,
                browser=ext_browser,
            )
            media = _Media(
                item=item,
                info=info,
                external=(),
                fingerprint=fp,
                relay_url=session.media_url,
                web_page_key=key,
                web_source=web_source,
                web_subtitles=stream.subtitles,
            )
            synth_external = tuple(
                ExternalSubtitle(
                    path=Path(f"web-{n}.{sub.format}"),
                    language=sub.language,
                    forced=False,
                    hearing_impaired=False,
                    default=sub.default,
                    manual=False,
                )
                for n, sub in enumerate(stream.subtitles)
            )
            selection = select_tracks(
                info,
                synth_external,
                audio_languages=settings.audio_languages,
                subtitle_languages=settings.subtitle_languages,
            )
            prefs = await self._load_prefs(fp)
            texts = tuple(
                _Text(
                    f"x:{n}",
                    DEFAULT_SUBTITLE_TRACK_ID + n,
                    sub.language,
                    sub.label,
                    functools.partial(
                        self._get_web_subtitle,
                        session.token,
                        fp,
                        n,
                        sub,
                        session.subtitle_urls[n],
                    ),
                )
                for n, sub in enumerate(stream.subtitles)
            )
            subtitle = selection.subtitle if settings.subtitles_enabled else None
            subtitle_id = (
                f"x:{synth_external.index(subtitle)}"
                if isinstance(subtitle, ExternalSubtitle)
                else None
            )
            # BF7.5: the track the page shows beats the language rules; global off and a
            # remembered choice for this page (below) still win.
            shown = next((n for n, sub in enumerate(stream.subtitles) if sub.active), None)
            if settings.subtitles_enabled and shown is not None:
                subtitle_id = f"x:{shown}"
            audio = prefs.audio_index
            if not any(a.index == audio for a in info.audio):
                audio = selection.audio_index
            wanted = prefs.subtitle_id
            if wanted == resume.SUBTITLE_OFF:
                subtitle_id = None
            elif wanted in {t.track_id for t in texts}:
                subtitle_id = wanted
            choices = PlanChoices(audio_index=audio, burn_subtitle_index=None, allow_direct=False)
            plan = decision.plan(info, device.profile, choices)
        except Exception as exc:
            self._media, self._plan, self._texts = None, None, ()
            self._embedded_batch = None
            self._choices, self._subtitle_id, self._delay_ms = PlanChoices(), None, 0
            self._emit(PlanChanged(None))
            self._emit(TracksChanged(TrackState()))
            self._emit_media(clear=True)
            await self._set_thumbnails(None)
            await self._drop_output()
            await _quietly(self._end_session())
            if session.expired:
                await self._handle_web_stream_expired(resume_at=start_at)
                return
            self._web_open_intent = None
            self._web_phase = (
                WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
            )
            self._emit_web_stream()
            if session.last_error is not None and not isinstance(
                exc, (WebStreamNoVideoError, WebStreamProtectedError)
            ):
                self._error(session.last_error)
                return
            raise

        self._media, self._choices, self._plan, self._texts = media, choices, plan, texts
        self._prefs, self._watched_marked = prefs, False
        self._embedded_batch = None
        self._delay_ms = prefs.delay_ms
        self._subtitle_id = subtitle_id
        self._emit(PlanChanged(PlanInfo.of(plan)))
        self._emit_tracks()
        self._emit_media()
        await self._set_thumbnails(media, plan)
        self._emit_web_stream()

        if start_at is not None:
            at = start_at
        elif use_resume:
            stored = self._web_resume.get(key)
            at = self._resume_rule.start_at(stored.position, info.duration) if stored else 0.0
        else:
            at = 0.0
        await self._play_at(at)
        self._web_open_intent = None

    async def _get_web_subtitle(
        self,
        token: str,
        fingerprint: str,
        index: int,
        sub: CapturedSubtitle,
        relay_url: str,
    ) -> Path:
        cached = self._web_sub_paths.get((token, index))
        if cached is not None and cached.is_file():
            return cached
        data = await _fetch_relay_bytes(relay_url, subtitles_mod.MAX_BYTES)
        track_key = f"web:{token}:{index}:{sub.format}"
        if sub.format == "vtt" and b"WEBVTT" in data[:32]:
            path = await asyncio.to_thread(self._cache.store_bytes, fingerprint, track_key, data)
        else:
            text = await asyncio.to_thread(decode_subtitle_bytes, data, sub.language)
            vtt = await asyncio.to_thread(to_webvtt, text)
            path = await asyncio.to_thread(self._cache.store, fingerprint, track_key, vtt)
        self._web_sub_paths[(token, index)] = path
        return path

    def _on_relay_expired(self, token: str, _status: int) -> None:
        self._commands.put_nowait(_WebStreamExpired(token))

    async def _handle_web_stream_expired(self, *, resume_at: float | None = None) -> None:
        if self._web_phase is WebStreamPhase.REFRESHING:
            return
        self._trace_web("expired")
        stream = self._playing_web_stream or self._web_stream
        opening, self._web_open_intent = self._web_open_intent, None
        if opening is not None:
            # Expired before this web stream loaded: keep stored SQLite resume untouched and
            # preserve the original resume/start_at intent across refresh.
            refresh_use_resume, refresh_at = opening
        else:
            if resume_at is not None:
                pos = resume_at
            elif (here := self._web_here()) is not None:
                pos = here[1]
            elif (
                stream is not None
                and self._media is not None
                and self._media.web_page_key == self._page_key_for(stream)
            ):
                pos = self._position_now()
            else:
                pos = 0.0
            refresh_use_resume, refresh_at = False, pos
            if stream is not None:
                key = self._page_key_for(stream)
                await self._save_web_resume(key, pos, self._duration())
        if self._load_task is not None and self._load_task is not asyncio.current_task():
            await self._cancel_load()
        self._machine.cancel()
        await self._drop_output()
        ext = self._extension
        can_refresh = (
            not self._web_refresh_used
            and stream is not None
            and ext is not None
            and ext.state.online
            and ext.state.enabled
        )
        if can_refresh and stream is not None and ext is not None:
            sent = await ext.send_command(
                {
                    "type": "load_episode",
                    "url": stream.page_url,
                    "tab_id": stream.tab_id,
                    "episode_number": stream.metadata.episode,
                    "show_tab": self._snapshot.settings.web_stream_show_tab,
                    "refresh": True,
                }
            )
            if sent:
                self._web_refresh_used = True
                self._web_refresh_at = refresh_at
                self._web_refresh_resume = refresh_use_resume
                self._web_refresh_page_key = self._page_key_for(stream)
                self._web_refresh_token += 1
                token = self._web_refresh_token
                self._web_phase = WebStreamPhase.REFRESHING
                self._web_refresh_timer = asyncio.get_running_loop().call_later(
                    self._web_refresh_timeout_s,
                    self._commands.put_nowait,
                    _WebStreamRefreshTimeout(token),
                )
                self._emit_web_stream()
                self._sync_state()
                log.info("web stream expired; requested refresh from browser extension")
                return
        self._web_phase = (
            WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
        )
        self._emit_web_stream()
        self._sync_state()
        self._error(WebStreamExpiredError.code)

    async def _handle_web_stream_relay_failed(self, code: str) -> None:
        self._web_open_intent = None
        if self._load_task is not None and self._load_task is not asyncio.current_task():
            await self._cancel_load()
        self._machine.cancel()
        await self._drop_output()
        self._web_phase = (
            WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
        )
        self._emit_web_stream()
        self._sync_state()
        self._error(code)

    def _cancel_web_refresh(self) -> None:
        self._web_refresh_token += 1
        self._web_refresh_at = None
        self._web_refresh_resume = False
        self._web_refresh_page_key = None
        timer, self._web_refresh_timer = self._web_refresh_timer, None
        if timer is not None:
            timer.cancel()

    async def _cancel_web_stream_wait(self) -> None:
        self._cancel_web_refresh()
        await self._cancel_web_switch(notify=True)
        if self._web_phase in (
            WebStreamPhase.REFRESHING,
            WebStreamPhase.SWITCHING,
            WebStreamPhase.NEEDS_CLICK,
            WebStreamPhase.NEEDS_BROWSER,
            WebStreamPhase.NEEDS_TAB,
            WebStreamPhase.NEEDS_PICK,
        ):
            self._web_phase = (
                WebStreamPhase.READY if self._web_stream is not None else WebStreamPhase.IDLE
            )
            self._emit_web_stream()

    async def _clear_web_stream(self) -> None:
        self._cancel_web_refresh()
        await self._cancel_web_switch(notify=True)
        self._web_open_intent = None
        self._web_queued_episode_index = None
        if self._current_source is PlaybackSource.WEB_STREAM:
            web_here = self._web_here()
            await self._stop()
            await self._remember_here(web_here=web_here)
            self._current_source = PlaybackSource.QUEUE
            self._playing_web_stream = None
        self._web_stream = None
        self._web_phase = WebStreamPhase.IDLE
        self._emit_web_stream()

    def _web_stream_state(self) -> WebStreamState:
        ext = _extension_summary(None if self._extension is None else self._extension.state)
        stream = self._web_stream
        if stream is None:
            return WebStreamState(
                extension=ext,
                stream=None,
                episodes=(),
                phase=WebStreamPhase.IDLE,
                current_source=self._current_source,
                playing_title=None,
            )
        key = self._page_key_for(stream)
        ep_keys = self._episode_keys(stream)
        sw = self._web_switch
        queued_idx = (
            self._web_queued_episode_index
            if self._web_queued_episode_index is not None
            and 0 <= self._web_queued_episode_index < len(stream.episodes)
            and sw is None
            and self._web_phase is WebStreamPhase.READY
            else None
        )
        # Active row index: target episode while switching, queued next when Autoplay is off,
        # otherwise the stream's own episode.
        override_idx = (
            sw.target_index
            if sw is not None
            and sw.target_index is not None
            and 0 <= sw.target_index < len(stream.episodes)
            else queued_idx
        )
        if queued_idx is not None:
            q_ep = stream.episodes[queued_idx]
            q_key = ep_keys[queued_idx]
            stored = self._web_resume.get(q_key) if q_key is not None else None
            duration = stored.duration if stored is not None else None
            resume_pos = (
                self._resume_rule.start_at(stored.position, duration) or None
                if stored is not None
                else None
            )
            sum_episode = q_ep.number
            sum_ep_title = q_ep.title
            sum_watched = stored.watched if stored is not None else False
        else:
            stored = self._web_resume.get(key)
            duration = stream.metadata.duration_s
            if (
                self._playing_web_stream is stream
                and self._media is not None
                and self._media.info.duration is not None
            ):
                duration = self._media.info.duration
            elif duration is None and stored is not None:
                duration = stored.duration
            resume_pos = (
                self._resume_rule.start_at(stored.position, duration) or None
                if stored is not None
                else None
            )
            sum_episode = stream.metadata.episode
            sum_ep_title = stream.metadata.episode_title
            sum_watched = stored.watched if stored is not None else False
        height: int | None = None
        if (
            self._playing_web_stream is stream
            and self._media is not None
            and self._media.info.video
        ):
            height = self._media.info.video[0].height
        elif self._relay_session is not None and self._relay_session.picked_variant is not None:
            height = self._relay_session.picked_variant.height
        if height is None:
            heights = [v.height for v in stream.variants if v.height is not None]
            if heights:
                height = max(heights)
        sub_langs = tuple(
            dict.fromkeys(
                sub.language or sub.label for sub in stream.subtitles if sub.language or sub.label
            )
        )
        summary = WebStreamSummary(
            domain=stream.domain,
            title=stream.metadata.title,
            season=stream.metadata.season,
            episode=sum_episode,
            episode_title=sum_ep_title,
            audio_label=stream.metadata.audio_label,
            server_label=stream.server_label,
            height=height,
            subtitle_languages=sub_langs,
            subtitle_count=len(stream.subtitles),
            sent_at=stream.received_at.timestamp(),
            page_key=key,
            duration=duration,
            resume_position=resume_pos,
            watched=sum_watched,
            has_poster=stream.poster is not None,
            has_favicon=stream.favicon is not None,
        )
        episodes: list[WebStreamEpisode] = []
        current_idx: int | None = None
        for idx, (ep, ep_key) in enumerate(zip(stream.episodes, ep_keys, strict=True)):
            if override_idx is not None:
                is_current = idx == override_idx
            else:
                is_current = ep.current or (ep_key is not None and ep_key == key)
            if is_current and current_idx is None:
                current_idx = idx
            ep_res = self._web_resume.get(ep_key) if ep_key is not None else None
            ep_watched = ep_res.watched if ep_res is not None else False
            ep_frac: float | None = None
            ep_rem: float | None = None
            if (
                ep_res is not None
                and not ep_watched
                and ep_res.duration is not None
                and ep_res.duration > 0
                and self._resume_rule.start_at(ep_res.position, ep_res.duration) > 0
            ):
                ep_frac = min(max(ep_res.position / ep_res.duration, 0.0), 1.0)
                ep_rem = max(ep_res.duration - ep_res.position, 0.0)
            episodes.append(
                WebStreamEpisode(
                    number=ep.number,
                    label=ep.label,
                    title=ep.title,
                    current=is_current,
                    watched=ep_watched,
                    opened=ep.opened,
                    resume_fraction=ep_frac,
                    remaining_s=ep_rem,
                )
            )
        up_next_index = (
            current_idx + 1 if current_idx is not None and current_idx + 1 < len(episodes) else None
        )
        up_next = episodes[up_next_index].number if up_next_index is not None else None
        playing_title = (
            _format_web_playing_title(self._playing_web_stream)
            if self._current_source is PlaybackSource.WEB_STREAM
            and self._playing_web_stream is not None
            else None
        )
        return WebStreamState(
            extension=ext,
            stream=summary,
            episodes=tuple(episodes),
            up_next=up_next,
            up_next_index=up_next_index,
            phase=self._web_phase,
            target_episode=sw.target_number if sw is not None else None,
            switch_step=sw.step if sw is not None else None,
            current_source=self._current_source,
            playing_title=playing_title,
        )

    def _trace_web(self, step: str, **fields: object) -> None:
        """Add one step to the web-stream trace (``diagnostics.sanitize_web_trace`` filters it)."""
        at = datetime.now(UTC).isoformat(timespec="seconds")
        self._web_trace.append({"at": at, "step": step, **fields})

    def _emit_web_stream(self) -> None:
        state = self._web_stream_state()
        if state.phase is not self._snapshot.web_stream.phase:
            self._trace_web("phase", phase=state.phase.value)
        if state != self._snapshot.web_stream:
            self._emit(WebStreamChanged(state))
            self._schedule_extension_status()


def _unlink_paths(paths_to_remove: Iterable[Path]) -> None:
    for path in paths_to_remove:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


async def _fetch_relay_bytes(relay_url: str, limit: int) -> bytes:
    """Fetch a loopback relay subtitle URL, capped at ``limit`` bytes."""
    timeout = aiohttp.ClientTimeout(total=15.0)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as client,
            client.get(relay_url) as resp,
        ):
            if resp.status != 200:
                raise SubtitleReadError("web subtitle could not be fetched")
            data = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                data += chunk
                if len(data) > limit:
                    raise SubtitleTooLargeError("subtitle track is too large")
            return bytes(data)
    except (SubtitleReadError, SubtitleTooLargeError):
        raise
    except (aiohttp.ClientError, TimeoutError, OSError):
        raise SubtitleReadError("web subtitle could not be fetched") from None
