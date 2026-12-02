"""Derived UI states (desktop spec 5.0): pure functions of the snapshot and what the UI did.

No Qt and no clock: the caller passes ``now`` (``time.monotonic()``). The bridge keeps one
:class:`UiMemory`, updated with :func:`after_command` for every dispatched command and
:func:`after_event` for every core event; widgets ask the query functions below.
"""

import dataclasses
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from chromecastplaylist.core.commands import (
    Command,
    Reload,
    Seek,
    SelectAudio,
    SelectSubtitle,
    SetSubtitleDelay,
    Stop,
    UpdateSettings,
)
from chromecastplaylist.core.events import (
    ErrorOccurred,
    Event,
    PlayerState,
    Snapshot,
    StateChanged,
)
from chromecastplaylist.core.models import PlayMode

DISCOVERY_S: Final = 10.0  # "Searching..." after start or after the device popup opened
SWITCH_TIMEOUT_S: Final = 20.0
RELEASE_CODES: Final = frozenset({"cast_taken_over", "cast_device_lost"})

_LOADING: Final = frozenset({PlayerState.LOADING, PlayerState.BUFFERING})
_SHOWING: Final = frozenset({PlayerState.PLAYING, PlayerState.PAUSED})
_RECLAIMED: Final = frozenset({PlayerState.LOADING, PlayerState.PLAYING})


class DeviceStatus(StrEnum):
    NONE = "none"
    CONNECTING = "connecting"
    RECONNECTING = "reconnecting"
    UNREACHABLE = "unreachable"
    CONNECTED = "connected"


class SwitchKind(StrEnum):
    AUDIO = "audio"
    SUBTITLES = "subtitles"
    SEEK = "seek"
    DELAY = "delay"
    RELOAD = "reload"
    POSITION = "position"  # a subtitle position change reloads (M6.16.3)


@dataclass(frozen=True, slots=True)
class UiMemory:
    """What the snapshot alone does not tell: the pending switch and the last release error."""

    switch: SwitchKind | None = None
    switch_item: str | None = None  # queue.current_item_id when the switch was dispatched
    switch_at: float = 0.0
    switch_started: bool = False  # the state went LOADING/BUFFERING after the dispatch
    released: str | None = None  # cast_taken_over or cast_device_lost, until cleared


def _end_switch(m: UiMemory) -> UiMemory:
    return dataclasses.replace(m, switch=None, switch_item=None, switch_started=False)


def device_status(s: Snapshot) -> DeviceStatus:
    if s.devices.selected is None:
        return DeviceStatus.NONE
    if s.state is PlayerState.CONNECTING:
        return DeviceStatus.RECONNECTING if s.plan is not None else DeviceStatus.CONNECTING
    if s.state is PlayerState.DISCONNECTED:
        return DeviceStatus.UNREACHABLE
    return DeviceStatus.CONNECTED


def discovering(s: Snapshot, now: float, since: float) -> bool:
    """``since``: app start or the last opening of the device popup (the later one); the main
    window ends that window at a connect attempt or its failure (M11.26.1). Never while a device
    is selected: the pill shows the connection then, even if discovery lost the device."""
    if s.devices.selected is not None:
        return False
    return not s.devices.available or now - since < DISCOVERY_S


def nothing_loaded(s: Snapshot) -> bool:
    return s.plan is None


def mode(s: Snapshot) -> PlayMode | None:
    return None if s.plan is None else s.plan.plan.mode


def switch_kind(command: Command, s: Snapshot) -> SwitchKind | None:
    """The switch ``command`` starts in state ``s`` (before it runs); None: not a reload."""
    if isinstance(command, SelectAudio):
        return SwitchKind.AUDIO
    if isinstance(command, SelectSubtitle):
        burn = {t.id for t in s.tracks.available if t.needs_burn_in}
        if s.tracks.subtitle_id in burn or command.track_id in burn:
            return SwitchKind.SUBTITLES
        return None
    if isinstance(command, Seek):
        return SwitchKind.SEEK if s.plan is not None and mode(s) is not PlayMode.DIRECT else None
    if isinstance(command, SetSubtitleDelay):
        return SwitchKind.DELAY if s.tracks.subtitle_id is not None else None
    if isinstance(command, Reload):
        return SwitchKind.RELOAD
    if isinstance(command, UpdateSettings) and command.subtitle_style is not None:
        old = s.settings.subtitle_style.position_percent
        burn = {t.id for t in s.tracks.available if t.needs_burn_in}
        text_on = s.tracks.subtitle_id is not None and s.tracks.subtitle_id not in burn
        if command.subtitle_style.position_percent != old and s.plan is not None and text_on:
            return SwitchKind.POSITION
    return None


def after_command(m: UiMemory, command: Command, s: Snapshot, now: float) -> UiMemory:
    """``m`` after the UI dispatched ``command``; ``s``: the snapshot at that moment."""
    kind = switch_kind(command, s)
    if kind is not None:
        m = dataclasses.replace(
            m, switch=kind, switch_item=s.queue.current_item_id, switch_at=now, switch_started=False
        )
    if isinstance(command, Stop):
        m = dataclasses.replace(m, released=None)
    return m


def after_event(m: UiMemory, event: Event, s: Snapshot) -> UiMemory:
    """``m`` after ``event``; ``s``: the snapshot with ``event`` applied."""
    if isinstance(event, ErrorOccurred):
        released = event.code if event.code in RELEASE_CODES else m.released
        return _end_switch(dataclasses.replace(m, released=released))
    if isinstance(event, StateChanged | Snapshot) and s.state in _RECLAIMED:
        m = dataclasses.replace(m, released=None)
    if m.switch is None:
        return m
    if s.queue.current_item_id != m.switch_item:
        return _end_switch(m)
    if s.state in _LOADING:
        return m if m.switch_started else dataclasses.replace(m, switch_started=True)
    if m.switch_started and s.state in _SHOWING:
        return _end_switch(m)
    return m


def switching(m: UiMemory, s: Snapshot, now: float) -> SwitchKind | None:
    """The switch in progress: started, still loading, and not older than 20 s."""
    if m.switch is None or not m.switch_started or s.state not in _LOADING:
        return None
    return m.switch if now - m.switch_at < SWITCH_TIMEOUT_S else None


def takeover(m: UiMemory) -> bool:
    return m.released == "cast_taken_over"


def device_lost(m: UiMemory) -> bool:
    return m.released == "cast_device_lost"


_RETRYING: Final = frozenset({DeviceStatus.CONNECTING, DeviceStatus.RECONNECTING})


def lost_offline(s: Snapshot, m: UiMemory) -> bool:
    """Device lost and the retries go on: status line "Device lost", pill "Not reachable"
    (user decision 2026-11-23, M8.7.1). Ends with the release or when the device is back."""
    return device_lost(m) and device_status(s) in _RETRYING


def shown_status(s: Snapshot, m: UiMemory) -> DeviceStatus:
    """``device_status`` as the device pill shows it (spec 5.2)."""
    return DeviceStatus.UNREACHABLE if lost_offline(s, m) else device_status(s)


def play_held(s: Snapshot, m: UiMemory) -> bool:
    """Reconnecting and not released: Play, row play buttons and Resume are off (spec 6)."""
    return device_status(s) is DeviceStatus.RECONNECTING and m.released is None
