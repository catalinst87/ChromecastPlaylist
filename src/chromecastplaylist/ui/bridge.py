"""The Qt side of the core (desktop spec 5.0): commands in, one queued signal per section out.

``CoreService.subscribe`` calls back on the core thread. The callback only emits a private
signal; its queued connection delivers the event on the bridge's (main) thread, where the
bridge updates :attr:`CoreBridge.snapshot` and :attr:`CoreBridge.memory` and emits the public
signal. So every public signal is emitted on the main thread, in core order.
"""

import dataclasses
import logging
import time
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, Signal

from chromecastplaylist.core.commands import Command, SelectDevice
from chromecastplaylist.core.device_profile import ProfileExport
from chromecastplaylist.core.events import (
    DevicesChanged,
    ErrorOccurred,
    Event,
    MediaChanged,
    PlanChanged,
    PlaylistsChanged,
    PositionChanged,
    PowerChanged,
    QueueChanged,
    SettingsChanged,
    Snapshot,
    StateChanged,
    ThumbnailsChanged,
    TracksChanged,
    VolumeChanged,
    WebStreamChanged,
)
from chromecastplaylist.core.extension_listener import ExtensionState
from chromecastplaylist.core.net import web_url
from chromecastplaylist.core.profile_probe import Ask
from chromecastplaylist.core.service import CoreService
from chromecastplaylist.core.webstream import CapturedImage
from chromecastplaylist.ui import derived

log = logging.getLogger(__name__)

_SECTION_SIGNALS: dict[type[Event], str] = {
    StateChanged: "stateChanged",
    PositionChanged: "progressChanged",
    DevicesChanged: "devicesChanged",
    VolumeChanged: "volumeChanged",
    QueueChanged: "queueChanged",
    PlaylistsChanged: "playlistsChanged",
    PlanChanged: "planChanged",
    TracksChanged: "tracksChanged",
    SettingsChanged: "settingsChanged",
    ThumbnailsChanged: "thumbnailsChanged",
    PowerChanged: "powerChanged",
    MediaChanged: "mediaChanged",
    WebStreamChanged: "webStreamChanged",
}


class CoreBridge(QObject):
    """Wraps a started :class:`CoreService`. Create and use it on the main thread only."""

    snapshotReplaced = Signal(object)  # Snapshot
    stateChanged = Signal(object)  # PlayerState
    progressChanged = Signal(object)  # Progress
    devicesChanged = Signal(object)  # DeviceState
    volumeChanged = Signal(object)  # VolumeState
    queueChanged = Signal(object)  # QueueState
    playlistsChanged = Signal(object)  # PlaylistsState
    planChanged = Signal(object)  # PlanInfo | None
    tracksChanged = Signal(object)  # TrackState
    settingsChanged = Signal(object)  # Settings
    thumbnailsChanged = Signal(object)  # ThumbnailInfo | None
    powerChanged = Signal(object)  # PowerState
    mediaChanged = Signal(object)  # MediaSummary | None
    webStreamChanged = Signal(object)  # WebStreamState
    errorOccurred = Signal(str, object, bool)  # code, item_id (str | None), skipped
    extensionChanged = Signal(object)  # ExtensionState (Qt-only: holds the pairing code)

    _received = Signal(object)  # emitted on the core thread
    _ran = Signal(object)  # a dispatch_then callback, emitted on the core thread
    _extension = Signal(object)  # an ExtensionState, emitted on the core thread

    def __init__(
        self,
        service: CoreService,
        parent: QObject | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._clock = clock
        self.snapshot: Snapshot = service.snapshot()
        self.memory = derived.UiMemory()
        self.last_error: ErrorOccurred | None = None  # the full event behind errorOccurred
        self._received.connect(self._on_event, Qt.ConnectionType.QueuedConnection)
        self._ran.connect(self._run, Qt.ConnectionType.QueuedConnection)
        self._unsubscribe: Callable[[], None] | None = service.subscribe(self._received.emit)
        self._extension.connect(self.extensionChanged, Qt.ConnectionType.QueuedConnection)
        service.watch_extension(self._extension.emit)

    def dispatch(self, command: Command) -> bool:
        """Send ``command`` to the core; False: the core is not running (dropped)."""
        self.memory = derived.after_command(self.memory, command, self.snapshot, self._clock())
        return self._service.dispatch(command)

    def dispatch_then(self, command: Command, then: Callable[[], None]) -> bool:
        """:meth:`dispatch`, then ``then()`` on the main thread once the core has run it (after
        its events). For a change no event shows, such as a new PIN (M7.16)."""
        self.memory = derived.after_command(self.memory, command, self.snapshot, self._clock())
        return self._service.dispatch(command, lambda _id: self._ran.emit(then))

    def web_access(self) -> tuple[str | None, str]:
        """The web interface URL (None: not listening) and PIN (Qt-only query, spec 13 N7)."""
        address = self._service.web_address()
        return (None if address is None else web_url(*address)), self._service.web_pin()

    def web_listening(self) -> bool:
        """The web listener runs (cheap: no URL lookup; the header indicator, M11.22)."""
        return self._service.web_address() is not None

    def extension_state(self) -> ExtensionState | None:
        """The browser extension listener's state (Qt-only query, FT2.3); None: no listener."""
        return self._service.extension_state()

    def answer_extension_pairing(self, allow: bool) -> None:
        """Allow / Don't allow for the waiting pairing request."""
        self._service.answer_extension_pairing(allow)

    def disconnect_extension(self) -> None:
        """Forget the paired browser (its token stops working)."""
        self._service.disconnect_extension()

    def web_stream_poster(self) -> CapturedImage | None:
        """In-memory poster bytes of the latest web stream (Qt-only; never in snapshots)."""
        return self._service.web_stream_poster()

    def web_stream_favicon(self) -> CapturedImage | None:
        """In-memory site favicon bytes of the latest web stream (Qt-only; never in snapshots)."""
        return self._service.web_stream_favicon()

    def web_stream_page_url(self, episode_index: int | None = None) -> str | None:
        """Raw page URL for Open/Copy page actions (Qt-only; never in snapshots)."""
        return self._service.web_stream_page_url(episode_index)

    def ffmpeg_command(self) -> str | None:
        """The current job's ffmpeg command with full paths (Qt-only query, M6.6.2)."""
        return self._service.ffmpeg_command()

    def diagnostics_bundle(self) -> bytes:
        """The diagnostics zip (M8.4). Blocking: call it on a worker thread, never the GUI
        thread. Raises ``RuntimeError`` (core not running), ``TimeoutError`` or a core error."""
        return self._service.diagnostics_bundle()

    def profile_device(self, device_uuid: str, ask: Ask | None) -> ProfileExport:
        """Disconnect the core from the device, then run the device profile probe (M9.6) on it.
        Blocking for minutes: call it on a worker thread, never the GUI thread."""
        self._service.dispatch(SelectDevice(None))
        self._service.flush()
        return self._service.profile_device(device_uuid, ask)

    def close(self) -> None:
        """Stop receiving events (before the core shuts down). Idempotent."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
            self._service.watch_extension(None)
            self._extension.disconnect(self.extensionChanged)
            self._received.disconnect(self._on_event)
            self._ran.disconnect(self._run)

    def _run(self, then: Callable[[], None]) -> None:
        then()

    def _on_event(self, event: Event) -> None:
        self.snapshot = self.snapshot.apply(event)
        self.memory = derived.after_event(self.memory, event, self.snapshot)
        if isinstance(event, Snapshot):
            self.snapshotReplaced.emit(event)
        elif isinstance(event, ErrorOccurred):
            self.last_error = event  # its detail refines the banner text (M9.4.5)
            self.errorOccurred.emit(event.code, event.item_id, event.skipped)
        elif (name := _SECTION_SIGNALS.get(type(event))) is not None:
            (section,) = dataclasses.fields(event)
            getattr(self, name).emit(getattr(event, section.name))
        else:
            log.debug("bridge ignores event %s", type(event).__name__)
