"""Cast adapter helpers (``core/cast_adapter.py``): a stand-in pychromecast cast and its rig."""

import threading
import uuid
from typing import Any

from pychromecast.controllers.media import MediaController

from chromecastplaylist.core.cast_adapter import (
    DMR_APP_ID,
    CastEvent,
    DeviceInfo,
    PyChromecastAdapter,
)

DEVICE = DeviceInfo(
    str(uuid.uuid4()), "Living room", "192.0.2.10", 8009, "Chromecast", "cast", "Google Inc."
)


URL = "http://192.0.2.5:8010/media/TOKEN"


VTT = "http://192.0.2.5:8010/media/SUBTOKEN"


class StandInCast:
    """What the adapter uses of ``pychromecast.Chromecast``; records the thread of every call."""

    def __init__(self, *, app_id: str | None = DMR_APP_ID) -> None:
        self.app_id = app_id
        self.log: list[str] = []
        self.threads: dict[str, int] = {}
        self.sent: list[dict[str, Any]] = []
        self.answer = True  # False: the device never answers a command
        self.wait_error: BaseException | None = None
        self.wait_gate: threading.Event | None = None
        self.connection_listeners: list[Any] = []
        self.status_listeners: list[Any] = []
        self.volume: float | None = None
        self.muted: bool | None = None
        self.media_controller = MediaController()
        self.media_controller.send_message = self._send  # type: ignore[method-assign]

    def _note(self, name: str) -> None:
        self.log.append(name)
        self.threads[name] = threading.get_ident()

    def _send(self, data: Any, *, callback_function: Any = None, **_: Any) -> None:
        self._note("send:" + data["type"])
        self.sent.append(data)
        if callback_function is not None and self.answer:
            callback_function(True, {})

    def register_connection_listener(self, listener: Any) -> None:
        self._note("register_connection")
        self.connection_listeners.append(listener)

    def register_status_listener(self, listener: Any) -> None:
        self._note("register_status")
        self.status_listeners.append(listener)

    def wait(self, timeout: float | None = None) -> None:
        self._note("wait")
        if self.wait_gate is not None:
            self.wait_gate.wait(5)
        if self.wait_error is not None:
            raise self.wait_error

    def disconnect(self, timeout: float | None = None) -> None:
        self._note("disconnect")

    def start_app(self, app_id: str, force_launch: bool = False, timeout: float = 10) -> None:
        self._note("start_app")
        self.app_id = app_id

    def set_volume(self, volume: float, timeout: float = 10) -> float:
        self._note("set_volume")
        self.volume = volume
        return volume

    def set_volume_muted(self, muted: bool, timeout: float = 10) -> None:
        self._note("set_volume_muted")
        self.muted = muted

    # helpers for the test: what the device sends
    def media_status(self, data: dict[str, Any]) -> None:
        self.media_controller.receive_message(
            None,  # type: ignore[arg-type]
            {"type": "MEDIA_STATUS", "status": [data]},
        )

    def raw(self, data: dict[str, Any]) -> None:
        self.media_controller.receive_message(None, data)  # type: ignore[arg-type]


def status_data(state: str = "PLAYING", session: int = 1, **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "mediaSessionId": session,
        "playerState": state,
        "currentTime": 12.5,
        "playbackRate": 1,
        "supportedMediaCommands": 15,
        "media": {"contentId": URL, "streamType": "BUFFERED", "duration": 120.0},
    }
    data.update(extra)
    return data


class Rig:
    def __init__(self, cast: StandInCast, adapter: PyChromecastAdapter) -> None:
        self.cast = cast
        self.adapter = adapter
        self.events: list[CastEvent] = []
        self.threads: set[int] = set()
        adapter.set_listener(self._on_event)

    def _on_event(self, event: CastEvent) -> None:
        self.threads.add(threading.get_ident())
        self.events.append(event)

    def of(self, kind: type) -> list[Any]:
        return [e for e in self.events if isinstance(e, kind)]


def make_rig(cast: StandInCast | None = None, **kwargs: Any) -> Rig:
    cast = cast or StandInCast()
    infos: list[Any] = []

    def factory(info: Any) -> Any:
        infos.append(info)
        return cast

    adapter = PyChromecastAdapter(chromecast_factory=factory, command_timeout=0.3, **kwargs)
    rig = Rig(cast, adapter)
    rig.infos = infos  # type: ignore[attr-defined]
    return rig


def _reply_to_get_status(cast: StandInCast, data: dict[str, Any] | None) -> None:
    """The device answers GET_STATUS with ``data`` (None: an empty status, no session)."""
    send = cast.media_controller.send_message

    def reply(message: dict[str, Any], **kwargs: Any) -> None:
        if message["type"] == "GET_STATUS":
            if data is None:
                cast.raw({"type": "MEDIA_STATUS", "status": []})
            else:
                cast.media_status(data)
        send(message, **kwargs)

    cast.media_controller.send_message = reply  # type: ignore[method-assign]
