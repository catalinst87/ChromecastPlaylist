# ruff: noqa: F811  (pytest fixtures imported from helpers/ are parameters here)
"""M7.6: the WebSocket state stream ``GET /api/ws`` and ``GET /api/state``
(``assets/docs/api.md`` 7.1, 8).

Snapshot then events with ``seq``, heartbeat, commands with the REST checks and one ``reply``
each, ``resync``, the per-socket queue (drop for a snapshot, 4408), the close codes on real
sockets (4401, 1001, 1009), and JSON without lone surrogates (M7.6.5).
"""

import asyncio
import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from chromecastplaylist.core import commands as c
from chromecastplaylist.core import errors, tempspace
from chromecastplaylist.core.commands import LoadFiles as c_LoadFiles
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.events import (
    ErrorOccurred,
    Event,
    PlayerState,
    PlaylistsChanged,
    PowerChanged,
    PowerState,
    QueueChanged,
    QueueEntry,
    QueueState,
    Snapshot,
    StateChanged,
    VolumeChanged,
    VolumeState,
)
from chromecastplaylist.core.playlists import check_name
from chromecastplaylist.core.service import CoreDeps, CoreService
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.core.store import Store
from chromecastplaylist.web import api, auth, wire, ws
from chromecastplaylist.web.auth import Auth
from chromecastplaylist.web.server import WebListener, create_app
from fake_cast import FakeCastAdapter, FakeDiscovery
from helpers.api_contract import COMMAND_ROWS, WEB_HIDDEN_SETTINGS
from helpers.service import PCore, paths, start
from helpers.web_api import FakeCore, headers
from helpers.web_auth import PIN, origin
from helpers.web_server import LOCAL, free_port
from helpers.web_ws import (  # noqa: F401
    BAD_NAME,
    SHOWN,
    Clock,
    StreamCore,
    StuckSocket,
    ask,
    client,
    closed,
    connect,
    core,
    frame,
    guard,
)

NOT_ALLOWED = "command_not_allowed"


def web_view(event: Event) -> dict[str, Any]:
    data = event.to_dict()
    if "settings" in data:
        data["settings"] = {
            k: v for k, v in data["settings"].items() if k not in WEB_HIDDEN_SETTINGS
        }
    return data


# ---- M7.6.1: snapshot on connect, then events, heartbeat --------------------------------------


async def test_connect_sends_the_web_snapshot_then_events_in_order(
    client: TestClient, core: StreamCore
) -> None:
    sock = await connect(client)
    first = await frame(sock)
    assert first.pop("seq") == 0
    assert first == web_view(core.state)
    assert first["type"] == "snapshot" and first["v"] == 1
    assert not set(first["settings"]) & WEB_HIDDEN_SETTINGS
    assert "web_pin" not in first["settings"]
    sent: list[Event] = [
        StateChanged(PlayerState.PLAYING),
        VolumeChanged(VolumeState(0.3, False)),
        ErrorOccurred("transcode_filter_missing", "3f2a", True),
    ]
    for event in sent:
        core.emit(event)
    for seq, event in enumerate(sent, start=1):
        got = await frame(sock)
        assert got.pop("seq") == seq
        if isinstance(event, ErrorOccurred):
            assert got.pop("message") == user_text(event.code)
        assert got == event.to_dict()
    await sock.close()


async def test_settings_changed_frames_get_the_web_filter(
    client: TestClient, core: StreamCore
) -> None:
    from chromecastplaylist.core.events import SettingsChanged

    sock = await connect(client)
    await frame(sock)
    core.emit(SettingsChanged(Settings(ffmpeg_path="/opt/ff/ffmpeg", temp_dir="/srv/tmp")))
    got = await frame(sock)
    assert not set(got["settings"]) & WEB_HIDDEN_SETTINGS
    assert "/opt" not in json.dumps(got) and "/srv" not in json.dumps(got)
    await sock.close()


def test_web_filter_names_the_documented_settings() -> None:
    assert api.HIDDEN_SETTINGS == WEB_HIDDEN_SETTINGS


async def test_heartbeat_pings_the_client(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ws.HEARTBEAT_S == 45.0
    monkeypatch.setattr(ws, "HEARTBEAT_S", 0.2)
    sock = await connect(client, autoping=False)
    await frame(sock)
    msg = await asyncio.wait_for(sock.receive(), 5)
    assert msg.type is WSMsgType.PING
    await sock.close()


async def test_state_route_sends_the_web_snapshot(client: TestClient, core: StreamCore) -> None:
    core.state = Snapshot(settings=Settings(ffmpeg_path="/opt/ff/ffmpeg"))
    r = await client.get("/api/state")
    assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
    assert await r.json() == web_view(core.state)


# ---- upgrade checks and close codes on real sockets ---------------------------------------------


async def test_upgrade_needs_session_and_origin(core: StreamCore, guard: Auth) -> None:
    async with TestClient(TestServer(create_app(guard, core))) as cl:
        with pytest.raises(aiohttp.WSServerHandshakeError) as no_session:
            await connect(cl)
        assert no_session.value.status == 401
        await cl.post("/api/login", json={"pin": PIN}, headers={"Origin": origin(cl)})
        for bad in ({}, {"Origin": "http://evil.example"}):
            with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                await cl.ws_connect(ws.PATH, headers=bad)
            assert refused.value.status == 403
        r = await cl.get(ws.PATH)  # signed in, no upgrade
        assert r.status == 400 and (await r.json())["error"]["code"] == "invalid_data"


async def test_logout_closes_the_socket_with_4401(client: TestClient) -> None:
    sock = await connect(client)
    await frame(sock)
    r = await client.post("/api/logout", headers=headers(client))
    assert r.status == 200
    assert await closed(sock) == auth.CLOSE_SESSION_ENDED


async def test_a_new_pin_closes_the_socket_with_4401(client: TestClient, guard: Auth) -> None:
    sock = await connect(client)
    await frame(sock)
    await guard.set_pin("135790")
    assert await closed(sock) == 4401


async def test_a_session_past_30_days_is_closed_with_4401_at_the_heartbeat(
    core: StreamCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ws, "HEARTBEAT_S", 0.1)
    clock = Clock()
    guard = Auth(clock=clock)
    await guard.set_pin(PIN)
    async with TestClient(TestServer(create_app(guard, core))) as cl:
        r = await cl.post("/api/login", json={"pin": PIN}, headers={"Origin": origin(cl)})
        assert r.status == 200
        sock = await connect(cl)
        await frame(sock)
        clock.now += auth.SESSION_MAX_AGE_S - 1
        with pytest.raises(TimeoutError):  # a few ticks with a valid session: pings only
            await asyncio.wait_for(sock.receive(), 0.35)
        core.emit(StateChanged(PlayerState.PLAYING))
        assert (await frame(sock))["type"] == "state_changed"
        clock.now += 1  # now exactly 30 days old
        assert await closed(sock) == auth.CLOSE_SESSION_ENDED == 4401
        r = await cl.get("/api/state")
        assert r.status == 401 and (await r.json())["error"]["code"] == "session_expired"


async def test_a_session_ended_without_closing_its_sockets_is_caught_at_the_heartbeat(
    client: TestClient, guard: Auth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ws, "HEARTBEAT_S", 0.1)
    sock = await connect(client)
    await frame(sock)
    guard._sessions.clear()  # ended behind the socket's back (no close from Auth.end)
    assert await closed(sock) == 4401


async def test_a_frame_over_64_kib_closes_with_1009(client: TestClient) -> None:
    sock = await connect(client)
    await frame(sock)
    await sock.send_str(json.dumps({"v": 1, "type": "play", "req": "x" * (64 * 1024)}))
    assert await closed(sock) == 1009


async def test_a_core_that_is_not_running_closes_with_1011(
    client: TestClient, core: StreamCore
) -> None:
    core.refuse = True
    sock = await connect(client)
    assert await closed(sock) == 1011


async def test_closing_the_socket_unsubscribes(client: TestClient, core: StreamCore) -> None:
    sock = await connect(client)
    await frame(sock)
    assert len(core.subscribers) == 1
    await sock.close()
    for _ in range(100):
        if not core.subscribers:
            break
        await asyncio.sleep(0.01)
    assert core.subscribers == []


# ---- M7.6.3: commands with the REST checks ----------------------------------------------------


async def test_a_command_frame_is_dispatched_and_answered(
    client: TestClient, core: StreamCore
) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 1, "type": "seek", "position": 12.5, "req": "c17"})
    assert got == {"v": 1, "type": "reply", "req": "c17", "ok": True, "seq": 1}
    got = await ask(sock, {"v": 1, "type": "move_items", "item_ids": ["a"], "playlist_id": None})
    assert got["ok"] is True and got["req"] is None and got["seq"] == 2
    assert core.sent == [c.Seek(12.5), c.MoveItems(("a",), None, None)]
    await sock.close()


# (REST path, body) pairs and the frame that sends the same command
SAME_AS_REST = [
    ("/api/playback/seek", {"position": -1}),
    ("/api/playback/seek", {"position": True}),
    ("/api/playback/seek", {}),
    ("/api/playback/volume", {"level": 1.5}),
    ("/api/playback/volume", {"level": None}),
    ("/api/playback/mute", {"muted": 1}),
    ("/api/devices/select", {"uuid": ""}),
    ("/api/devices/manual", {"host": "example.com"}),
    ("/api/devices/manual", {"host": "192.0.2.1:8009"}),
    ("/api/devices/manual/remove", {"host": "[::1]"}),
    ("/api/devices/profile", {"uuid": "a1", "profile_id": "  "}),
    ("/api/devices/profile", {"uuid": "", "profile_id": None}),
    ("/api/devices/manual", {"host": "192.0.2.10"}),
    ("/api/playback/seek", {"position": 3}),
    ("/api/power/off", {}),
    ("/api/power/after-current", {"enabled": True}),
    ("/api/power/after-current", {"enabled": "true"}),
    ("/api/power/after-current", {}),
    ("/api/power/cancel", {}),
]


@pytest.mark.parametrize(("path", "body"), SAME_AS_REST)
async def test_frames_and_rest_give_the_same_answer(
    client: TestClient, core: StreamCore, path: str, body: dict[str, Any]
) -> None:
    r = await client.post(path, json=body, headers=headers(client))
    rest = (await r.json()).get("error")
    rest_sent = list(core.sent)
    core.sent.clear()
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 1, "type": api.COMMAND_ROUTES[path].TYPE, **body})
    assert got.get("error") == rest
    assert got["ok"] is (rest is None) and core.sent == rest_sent
    await sock.close()


async def test_an_empty_profile_id_clears_only_over_rest(client: TestClient) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 1, "type": "set_profile_override", "uuid": "a1", "profile_id": ""})
    assert got["error"]["code"] == "invalid_data" and got["error"]["field"] == "profile_id"
    await sock.close()


@pytest.mark.parametrize(
    ("data", "code", "field"),
    [
        ("not json", "invalid_data", None),
        ("[1, 2]", "invalid_data", None),
        ({"type": "play"}, "invalid_data", "v"),
        ({"v": True, "type": "play"}, "invalid_data", "v"),
        ({"v": 2, "type": "play"}, "protocol_version", "v"),
        ({"v": 2, "type": "load_files", "paths": ["/etc/passwd"]}, "protocol_version", "v"),
        ({"v": 1}, "invalid_data", "type"),
        ({"v": 1, "type": "reply"}, "invalid_data", "type"),
        ({"v": 1, "type": "snapshot"}, "invalid_data", "type"),
        ({"v": 1, "type": ["play"]}, "invalid_data", "type"),  # D1: unhashable type
        ({"v": 1, "type": {"a": 1}}, "invalid_data", "type"),  # D1
        ({"v": 1, "type": "load_files", "paths": ["/etc/passwd"]}, NOT_ALLOWED, None),
        ({"v": 1, "type": "load_files", "paths": 7}, NOT_ALLOWED, None),
        ({"v": 1, "type": "add_items", "paths": ["/x.mkv"]}, NOT_ALLOWED, None),
        ({"v": 1, "type": "play_next", "paths": ["/x.mkv"]}, NOT_ALLOWED, None),
        ({"v": 1, "type": "import_folder", "path": "/"}, NOT_ALLOWED, None),
        ({"v": 1, "type": "import_m3u", "path": "/a.m3u"}, NOT_ALLOWED, None),
        (
            {"v": 1, "type": "export_m3u", "playlist_id": "p", "path": "/a"},
            "command_not_allowed",
            None,
        ),
        ({"v": 1, "type": "show_episode_tab"}, NOT_ALLOWED, None),
        (
            {"v": 1, "type": "update_settings", "web_stream_show_tab": False},
            "setting_not_allowed",
            "web_stream_show_tab",
        ),
        (
            {"v": 1, "type": "update_settings", "ffmpeg_path": "/bin/sh"},
            "setting_not_allowed",
            "ffmpeg_path",
        ),
        (
            {"v": 1, "type": "update_settings", "resume_on_play": True, "web_pin": None},
            "setting_not_allowed",
            "web_pin",
        ),
        (
            {"v": 1, "type": "update_settings", "audio_languages": ["not a code"]},
            "language_invalid",
            "audio_languages",
        ),
        ({"v": 1, "type": "update_settings", "on_quit": 3}, "invalid_data", "on_quit"),
        ({"v": 1, "type": "play", "req": 5}, "invalid_data", "req"),
        ({"v": 1, "type": "play", "req": "x" * 65}, "invalid_data", "req"),
        ({"v": 1, "type": "seek", "position": "1"}, "invalid_data", "position"),
    ],
)
async def test_refused_frames_get_an_error_reply_and_keep_the_socket(
    client: TestClient, core: StreamCore, data: object, code: str, field: str | None
) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, data)
    assert got["type"] == "reply" and got["ok"] is False and got["req"] is None
    assert got["error"] == {"code": code, "message": user_text(code), "field": field}
    assert core.sent == []
    got = await ask(sock, {"v": 1, "type": "play", "req": "after"})  # still open
    assert got["ok"] is True and got["req"] == "after" and core.sent == [c.Play()]
    await sock.close()


async def test_the_req_tag_is_echoed_on_errors_and_binary_frames_are_refused(
    client: TestClient,
) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 1, "type": "seek", "position": -1, "req": "r" * 64})
    assert got["req"] == "r" * 64 and got["error"]["field"] == "position"
    await sock.send_bytes(b'{"v": 1, "type": "play"}')
    got = await frame(sock)
    assert got["ok"] is False and got["error"]["code"] == "invalid_data"
    await sock.close()


async def test_a_stopped_core_answers_internal_error(client: TestClient, core: StreamCore) -> None:
    sock = await connect(client)
    await frame(sock)
    core.running = False
    got = await ask(sock, {"v": 1, "type": "play", "req": "a"})
    assert got["error"]["code"] == "internal_error" and got["req"] == "a"
    await sock.close()


def test_the_refused_commands_are_the_documented_ones() -> None:
    documented = {name for name, row in COMMAND_ROWS.items() if row["WebSocket"] != "yes"}
    documented = {name for name, row in COMMAND_ROWS.items() if row["WebSocket"].startswith("no")}
    assert documented == ws.REFUSED  # update_settings: "allow-list only" (M7.10)


async def test_an_allowed_settings_frame_is_sent(client: TestClient, core: StreamCore) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 1, "type": "update_settings", "resume_on_play": False, "req": "s"})
    assert got["ok"] is True and got["req"] == "s"
    assert core.sent == [c.UpdateSettings(resume_on_play=False)]
    await sock.close()


# ---- M7.6.4: seq and resync -------------------------------------------------------------------


async def test_resync_sends_a_fresh_snapshot_and_a_reply(
    client: TestClient, core: StreamCore
) -> None:
    sock = await connect(client)
    await frame(sock)
    core.state = core.state.apply(StateChanged(PlayerState.PAUSED))  # changed without an event
    await sock.send_str(json.dumps({"v": 1, "type": "resync", "req": "r1"}))
    snap, rep = await frame(sock), await frame(sock)
    assert snap.pop("seq") == 1 and snap == web_view(core.state)
    assert rep == {"v": 1, "type": "reply", "req": "r1", "ok": True, "seq": 2}
    got = await ask(sock, {"v": 2, "type": "resync"})
    assert got["error"]["code"] == "protocol_version"
    assert core.sent == []
    await sock.close()


async def test_a_new_connection_starts_again_at_seq_0(client: TestClient, core: StreamCore) -> None:
    sock = await connect(client)
    await frame(sock)
    core.emit(StateChanged(PlayerState.PLAYING))
    assert (await frame(sock))["seq"] == 1
    await sock.close()
    again = await connect(client)
    first = await frame(again)
    assert first["seq"] == 0 and first["state"] == "playing"
    await again.close()


# ---- M7.6.2: per-socket queue ------------------------------------------------------------------


async def test_a_full_queue_is_replaced_by_one_snapshot_then_closed_on_a_second_overflow() -> None:
    sock, clock = StuckSocket(), Clock()
    state = Snapshot(state=PlayerState.PLAYING)
    client = ws.Client(sock, lambda: state, limit=4, window=10.0, clock=clock)  # type: ignore[arg-type]
    for i in range(4):
        client.push(VolumeChanged(VolumeState(i / 10, False)))  # never blocks: no awaits
    client.push(StateChanged(PlayerState.PAUSED))  # the fifth: overflow -> one snapshot
    sender = asyncio.create_task(client.run())
    sock.release.set()
    await asyncio.sleep(0.05)
    assert [f["type"] for f in sock.sent] == ["snapshot"]
    assert sock.sent[0]["seq"] == 0 and sock.sent[0]["state"] == "playing"
    sock.release.clear()
    client.push(StateChanged(PlayerState.PLAYING))
    await asyncio.sleep(0)  # the sender takes it and hangs in send_str: the client stalls
    for _ in range(5):  # first overflow while stalled
        client.push(StateChanged(PlayerState.PLAYING))
    assert sock.close_code is None
    clock.now += 9.9
    for _ in range(4):  # fills again within 10 s, the sender still stuck in the same send
        client.push(StateChanged(PlayerState.PLAYING))
    await asyncio.sleep(0)
    assert sock.close_code == ws.CLOSE_TOO_FAR_BEHIND == 4408
    client.push(StateChanged(PlayerState.PLAYING))  # ignored once closing
    sender.cancel()


class FastSocket:
    """A socket whose sends finish at once; records frames and the close."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.close_code: int | None = None

    async def send_str(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
        self.close_code = code
        return True


@pytest.mark.parametrize("yield_between", [True, False])
async def test_a_draining_client_gets_a_snapshot_per_overflow_never_4408(
    yield_between: bool,
) -> None:
    sock, clock = FastSocket(), Clock()
    client = ws.Client(sock, Snapshot, limit=4, window=10.0, clock=clock)  # type: ignore[arg-type]
    sender = asyncio.create_task(client.run())
    for _ in range(3):  # three bursts within 10 s, each over the limit
        for _ in range(9):  # two overflows per burst when the sender gets no turn
            client.push(StateChanged(PlayerState.PLAYING))
        clock.now += 1.0
        if yield_between:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.01)
    assert sock.close_code is None
    assert [f["seq"] for f in sock.sent] == list(range(len(sock.sent)))
    assert sock.sent[-1]["type"] in ("snapshot", "state_changed")
    assert sum(f["type"] == "snapshot" for f in sock.sent) >= (3 if yield_between else 1)
    sender.cancel()


async def test_a_stalled_client_is_not_closed_when_the_overflows_are_10_s_apart() -> None:
    sock, clock = StuckSocket(), Clock()
    client = ws.Client(sock, Snapshot, limit=2, window=10.0, clock=clock)  # type: ignore[arg-type]
    sender = asyncio.create_task(client.run())
    client.push(StateChanged(PlayerState.PLAYING))
    await asyncio.sleep(0)  # stuck in the first send
    for _ in range(3):
        client.push(StateChanged(PlayerState.PLAYING))
    clock.now += 10.0
    for _ in range(2):
        client.push(StateChanged(PlayerState.PLAYING))
    assert sock.close_code is None
    sender.cancel()


async def test_a_fast_real_client_survives_two_bursts_over_the_limit(
    client: TestClient, core: StreamCore
) -> None:
    sock = await connect(client)
    await frame(sock)
    expected = 1
    for _ in range(2):  # each burst overflows the queue before the sender runs
        for i in range(ws.QUEUE_FRAMES + 44):
            core.emit(VolumeChanged(VolumeState((i % 10) / 10, False)))
        got = await frame(sock)
        assert (got["type"], got["seq"]) == ("snapshot", expected)
        for seq in range(expected + 1, expected + 44):
            assert (await frame(sock))["seq"] == seq
        expected += 44
    await sock.send_str(json.dumps({"v": 1, "type": "resync"}))
    assert (await frame(sock))["type"] == "snapshot"  # still open and answering
    await sock.close()


async def test_an_overflow_after_the_window_gives_another_snapshot() -> None:
    sock, clock = StuckSocket(), Clock()
    client = ws.Client(sock, Snapshot, limit=2, window=10.0, clock=clock)  # type: ignore[arg-type]
    for _ in range(3):
        client.push(StateChanged(PlayerState.PLAYING))
    clock.now += 10.0  # a full window later: another snapshot, not a close
    for _ in range(2):
        client.push(StateChanged(PlayerState.PLAYING))
    assert sock.close_code is None
    sender = asyncio.create_task(client.run())
    sock.release.set()
    await asyncio.sleep(0.05)
    assert [(f["type"], f["seq"]) for f in sock.sent] == [("snapshot", 0)]
    sender.cancel()


async def test_a_stuck_socket_does_not_hold_up_another(
    client: TestClient, core: StreamCore
) -> None:
    stuck = ws.Client(StuckSocket(), core.snapshot)  # type: ignore[arg-type]
    core.subscribers.append(stuck.push)
    sender = asyncio.create_task(stuck.run())
    sock = await connect(client)
    await frame(sock)
    burst = ws.QUEUE_FRAMES - 1  # the live socket's sender runs between bursts
    for n in range(3):
        for i in range(burst):
            core.emit(VolumeChanged(VolumeState((i % 10) / 10, False)))
        for seq in range(n * burst + 1, (n + 1) * burst + 1):
            assert (await frame(sock))["seq"] == seq
    assert stuck._ws.close_code == 4408  # type: ignore[attr-defined]  # it fell behind twice
    sender.cancel()
    await sock.close()


# ---- M7.6.5: no lone surrogate in sent JSON ---------------------------------------------------


def test_clean_replaces_every_surrogate() -> None:
    value = {BAD_NAME: [BAD_NAME, ("\ud800",), 1, None, 2.5], "ok": "café"}
    got = wire.clean(value)
    assert got == {
        SHOWN: [SHOWN, ["\ufffd"], 1, None, 2.5],
        "ok": "café",
    }
    text = wire.dumps(value)
    text.encode("utf-8")  # strict: no surrogate left
    assert "\\ud" not in text
    with pytest.raises(ValueError):
        wire.dumps(float("nan"))


async def test_a_non_utf8_title_is_valid_text_in_frames_and_rest(
    client: TestClient, core: StreamCore
) -> None:
    queue = QueueState((QueueEntry("i1", BAD_NAME),), "i1")
    core.state = Snapshot(queue=queue)
    sock = await connect(client)
    msg = await asyncio.wait_for(sock.receive(), 5)
    assert "\\ud" not in msg.data
    assert json.loads(msg.data)["queue"]["entries"][0]["title"] == SHOWN
    core.emit(QueueChanged(queue))
    assert (await frame(sock))["queue"]["entries"][0]["title"] == SHOWN
    await sock.close()
    r = await client.get("/api/state")
    raw = await r.read()
    raw.decode("utf-8")  # strict
    assert b"\\ud" not in raw
    assert (await r.json())["queue"]["entries"][0]["title"] == SHOWN


# ---- the real core behind a real listener -----------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="non-UTF-8 file names are a POSIX case")
def test_the_real_core_streams_a_non_utf8_queue_name(tmp_path: Path) -> None:
    media = tmp_path / os.fsdecode(b"bad\xff.mkv")
    media.write_bytes(b"")
    port = free_port()
    listener = WebListener()
    service = CoreService(
        CoreDeps(discovery=FakeDiscovery, adapter=FakeCastAdapter, web=lambda: listener),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    listener.core = service
    service.start()

    async def go() -> tuple[str, list[str], int | None]:
        base = f"http://{LOCAL}:{port}"
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            assert r.status == 200
            sock = await s.ws_connect(f"{base}{ws.PATH}", headers={"Origin": base})
            first = await frame(sock)
            service.dispatch(c.AddItems((media,)))
            while True:
                got = await frame(sock)
                if got["type"] == "queue_changed" and got["queue"]["entries"]:
                    break
            titles = [e["title"] for e in got["queue"]["entries"]]
            stopping = asyncio.ensure_future(asyncio.to_thread(service.shutdown))
            code = await closed(sock)  # read while it stops, so the close handshake completes
            await stopping
            return first["type"], titles, code

    try:
        kind, titles, code = asyncio.run(go())
    finally:
        service.shutdown()
    assert kind == "snapshot"
    assert all("\ufffd" in t for t in titles) and titles
    assert code == 1001  # the listener stops: going away


# ---- merged from test_web_ws_tester.py -------------------------------------------------
# M7.6 tester: attacks on the WebSocket stream over real sockets (slow reader, order, frames).


async def test_frames_sent_before_the_snapshot_do_not_reorder_seq(
    client: TestClient, core: StreamCore
) -> None:
    sock = await connect(client)
    for i in range(3):
        await sock.send_str(json.dumps({"v": 1, "type": "resync", "req": f"r{i}"}))
    seen = [await frame(sock) for _ in range(7)]
    assert [f["seq"] for f in seen] == list(range(7))
    assert seen[0]["type"] == "snapshot"
    assert [f["req"] for f in seen if f["type"] == "reply"] == ["r0", "r1", "r2"]
    await sock.close()


async def test_a_reader_that_never_reads_does_not_delay_a_live_client(
    client: TestClient, core: StreamCore
) -> None:
    slow = await connect(client)  # never read: its TCP buffers fill
    live = await connect(client)
    await frame(live)
    big = "x" * 40000
    for n in range(120):  # bounded: 120 frames of about 40 KB
        core.emit(QueueChanged(QueueState((QueueEntry("i", big + str(n)),), "i")))
    for _ in range(120):
        await asyncio.wait_for(live.receive(), 5)  # on time, never stalled by the slow one
    core.emit(StateChanged(PlayerState.PAUSED))
    last = await frame(live)
    assert last["type"] == "state_changed" and last["seq"] == 121
    await live.close()
    await slow.close()


def _raw(fin: bool, opcode: int, payload: bytes) -> bytes:
    """One masked client frame (mask key 0, so the payload is sent as is)."""
    head = bytes([(0x80 if fin else 0) | opcode, 0x80 | 126]) + len(payload).to_bytes(2, "big")
    return head + b"\0\0\0\0" + payload


async def test_oversize_frame_in_fragments_closes_1009(client: TestClient) -> None:
    sock = await connect(client)
    await frame(sock)
    chunk = b"a" * 20000
    transport = sock._writer.transport  # type: ignore[attr-defined]
    transport.write(_raw(False, 0x1, b'{"v":1,"type":"play","req":"' + chunk))
    for _ in range(2):
        transport.write(_raw(False, 0x0, chunk))
    transport.write(_raw(True, 0x0, chunk + b'"}'))  # 80 KB in total
    assert await closed(sock) == 1009


async def test_a_fragmented_small_frame_works(client: TestClient, core: StreamCore) -> None:
    sock = await connect(client)
    await frame(sock)
    transport = sock._writer.transport  # type: ignore[attr-defined]
    transport.write(_raw(False, 0x1, b'{"v":1,"type":'))
    transport.write(_raw(True, 0x0, b'"pause","req":"f"}'))
    got = await frame(sock)
    assert got["ok"] is True and got["req"] == "f"
    await sock.close()


@pytest.mark.parametrize(
    ("data", "ok", "field"),
    [
        ({"v": 1, "type": "play", "req": "r" * 64}, True, None),
        ({"v": 1, "type": "play", "req": "r" * 65}, False, "req"),
        ({"v": 1, "type": "play", "req": None}, True, None),
        ({"v": 1, "type": "play", "req": ["a"]}, False, "req"),
        ({"v": 1, "type": "play", "req": {"a": 1}}, False, "req"),
        ({"v": 1.0, "type": "play"}, False, "v"),
        ({"v": False, "type": "play"}, False, "v"),
        ({"v": "1", "type": "play"}, False, "v"),
        ({"v": 1, "type": ["play"]}, False, "type"),
        ({"v": 1, "type": None}, False, "type"),
        ({"v": 1, "type": 5}, False, "type"),
        ({"v": 1, "type": {"a": 1}}, False, "type"),
    ],
)
async def test_frame_edges_never_close_the_socket_or_dispatch_on_error(
    client: TestClient, core: StreamCore, data: dict[str, Any], ok: bool, field: str | None
) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, data)
    assert got["ok"] is ok
    if not ok:
        assert got["error"]["code"] == "invalid_data"
        assert field is None or got["error"]["field"] == field
        assert core.sent == []
    again = await ask(sock, {"v": 1, "type": "resync"})  # still open and in order
    assert again["type"] == "snapshot" and again["seq"] == got["seq"] + 1
    await sock.close()


async def test_duplicate_keys_last_wins_like_rest(client: TestClient, core: StreamCore) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, '{"v":1,"type":"play","type":"load_files","paths":["/etc/passwd"]}')
    assert got["error"]["code"] == "command_not_allowed" and core.sent == []
    got = await ask(sock, '{"v":1,"type":"load_files","type":"pause"}')
    assert got["ok"] is True and [type(x).__name__ for x in core.sent] == ["Pause"]
    await sock.close()


async def test_wrong_version_beats_refusal_and_text_garbage(
    client: TestClient, core: StreamCore
) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 9, "type": "update_settings", "ffmpeg_path": "/bin/sh"})
    assert got["error"]["code"] == "protocol_version"
    for raw in ('{"v":1,"type":"play"', "\x00", "[" * 5000, "null"):
        got = await ask(sock, raw)
        assert got["error"]["code"] == "invalid_data"
    assert core.sent == []
    await sock.close()


async def test_a_binary_frame_is_refused_and_keeps_the_socket(client: TestClient) -> None:
    sock = await connect(client)
    await frame(sock)
    await sock.send_bytes(b"\xff\xfe")
    got = await frame(sock)
    assert got["ok"] is False and got["error"]["code"] == "invalid_data"
    await sock.close()


async def test_upgrade_variants_and_methods(client: TestClient, core: StreamCore) -> None:
    ok = {"Origin": client.make_url("/").origin().__str__()}
    r = await client.post(ws.PATH, headers=headers(client))
    assert r.status == 405
    # mixed-case Upgrade is still a WebSocket upgrade
    sock = await client.ws_connect(ws.PATH, headers={**ok, "Upgrade": "WebSocket"})
    assert (await frame(sock))["seq"] == 0
    await sock.close()
    # Upgrade header padded by spaces: no Origin must never get a stream
    for hdr in ({"Upgrade": " websocket"}, {"Upgrade": "websocket "}, {"Upgrade": "WEBSOCKET"}):
        r = await client.get(ws.PATH, headers=hdr)
        assert r.status in (400, 403), (hdr, r.status)
        assert (await r.json())["error"]["code"] in ("invalid_data", "origin_rejected")
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await client.ws_connect(ws.PATH, headers={"Origin": "null"})
    assert e.value.status == 403


async def test_anon_requests_get_401_before_404_405_on_ws_and_state() -> None:
    from aiohttp.test_utils import TestServer

    from chromecastplaylist.web.auth import Auth
    from chromecastplaylist.web.server import create_app

    async with TestClient(TestServer(create_app(Auth(), StreamCore()))) as cl:
        for method, path in (
            ("GET", "/api/state"),
            ("GET", "/api/ws"),
            ("POST", "/api/ws"),
            ("DELETE", "/api/state"),
            ("POST", "/api/state"),
        ):
            hdr = {"Origin": f"http://{cl.host}:{cl.port}"}
            r = await cl.request(method, path, headers=hdr)
            assert r.status in (401, 403), (method, path, r.status)
        r = await cl.get("/api/state", headers={"Origin": "http://evil.example"})
        assert r.status == 403


async def test_ending_another_session_keeps_this_socket(client: TestClient) -> None:
    sock = await connect(client)
    await frame(sock)
    base = f"http://{client.host}:{client.port}"
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True)
    ) as other:  # its own cookie jar: another session
        r = await other.post(f"{base}/api/login", json={"pin": PIN}, headers={"Origin": base})
        assert r.status == 200
        csrf = (await r.json())["csrf_token"]
        r = await other.post(f"{base}/api/logout", headers={"Origin": base, "X-CSRF-Token": csrf})
        assert r.status == 200, await r.text()
    reply = await ask(sock, {"v": 1, "type": "resync"})
    assert reply["type"] == "snapshot"
    await sock.close()


async def test_leaks_after_close(client: TestClient, core: StreamCore) -> None:
    app = client.server.app
    socks = [await connect(client) for _ in range(5)]
    for s in socks:
        await frame(s)
    assert len(core.subscribers) == 5 and len(app[ws.SOCKETS]) == 5
    for s in socks:
        await s.close()
    for _ in range(100):
        if not core.subscribers:
            break
        await asyncio.sleep(0.01)
    assert core.subscribers == []
    await asyncio.sleep(0.05)
    import gc

    gc.collect()
    assert len(app[ws.SOCKETS]) == 0
    tasks = [t for t in asyncio.all_tasks() if "run" in repr(t) and "Client" in repr(t)]
    assert tasks == []


async def test_surrogate_in_dict_key_and_error_text_is_valid_utf8(
    client: TestClient, core: StreamCore
) -> None:
    from chromecastplaylist.web import wire

    text = wire.dumps({BAD_NAME: {BAD_NAME: [BAD_NAME]}})
    text.encode("utf-8")
    assert "\\ud" not in text and SHOWN in text
    # an error frame that carries a lone surrogate from a frame field still decodes strictly
    sock = await connect(client)
    await frame(sock)
    await sock.send_str('{"v":1,"type":"seek","position":"\\udcff"}')
    msg = await asyncio.wait_for(sock.receive(), 5)
    assert msg.type is WSMsgType.TEXT
    msg.data.encode("utf-8")
    assert "\\ud" not in msg.data
    await sock.close()


# ---- M7.6.3 re-check: non-string / unhashable values at every frame key -----------------------

ODD = [
    ["play"],
    {"a": 1},
    7,
    1.5,
    None,
    True,
    False,
    "nope",
    [],
    {},
    [["load_files"]],
    ["load_files"],
]


@pytest.mark.parametrize("odd", ODD, ids=repr)
@pytest.mark.parametrize("key", ["type", "v", "req", "position", "level", "device_id"])
async def test_odd_values_at_any_key_never_break_the_socket(
    client: TestClient, core: StreamCore, key: str, odd: object
) -> None:
    sock = await connect(client)
    await frame(sock)
    base: dict[str, Any] = {"v": 1, "type": "seek", "position": 1}
    base[key] = odd
    base["paths"] = ["/etc/passwd"]  # never reaches the core, from any frame
    await sock.send_str(json.dumps(base))
    got = await frame(sock)
    assert got["type"] == "reply"  # valid odd values (req None, position 7) may be ok
    assert not any(isinstance(x, c_LoadFiles) for x in core.sent)
    got = await ask(sock, {"v": 1, "type": "play", "req": "after"})
    assert got["ok"] is True  # still open and sane
    await sock.close()


# ---- M7.6.6 / M7.6.7 tester: stall rule and heartbeat session check over real sockets ----------

BIG = "x" * 200_000


def _burst(core: StreamCore, n: int, tag: str = "") -> None:
    for i in range(n):
        core.emit(QueueChanged(QueueState((QueueEntry("i", BIG + tag + str(i)),), "i")))


async def test_a_real_stalled_client_gets_4408_and_the_queue_stays_capped(
    client: TestClient, core: StreamCore
) -> None:
    stalled = await connect(client)  # reads the snapshot, then never reads again
    await frame(stalled)
    live = await connect(client)
    await frame(live)
    for n in range(4):  # separate loop turns: the sender stalls in a send between bursts
        _burst(core, ws.QUEUE_FRAMES + 50, f"b{n}")
        await asyncio.sleep(0.2)
    sub_clients = [
        cell.cell_contents
        for cb in core.subscribers
        for cell in cb.__closure__ or ()
        if isinstance(cell.cell_contents, ws.Client)
    ]
    assert len(sub_clients) >= 1
    for sub in sub_clients:  # bounded memory: no queue above the cap
        assert len(sub._items) <= ws.QUEUE_FRAMES
    # the stalled socket is closed with 4408 once it reads on (close frame is behind its data)
    code = None
    for _ in range(2000):
        msg = await asyncio.wait_for(stalled.receive(), 5)
        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
            code = stalled.close_code
            break
    assert code == ws.CLOSE_TOO_FAR_BEHIND
    await live.close()


async def _drain(sock: aiohttp.ClientWebSocketResponse) -> None:
    while True:
        await sock.receive()


async def test_a_real_fast_client_under_repeated_bursts_never_gets_4408(
    client: TestClient, core: StreamCore
) -> None:
    sock = await connect(client)
    await frame(sock)
    seqs = [0]
    for n in range(6):  # bursts over the limit, back to back (no sleep) and spaced
        for i in range(ws.QUEUE_FRAMES * 2 + 10):
            core.emit(VolumeChanged(VolumeState((i % 10) / 10, False)))
        if n % 2:
            await asyncio.sleep(0)
    await sock.send_str(json.dumps({"v": 1, "type": "resync", "req": "end"}))
    while True:
        f = await frame(sock)
        seqs.append(f["seq"])
        if f.get("req") == "end":
            break
    assert seqs == list(range(len(seqs)))  # no gaps, still open and answering
    await sock.close()


async def test_a_session_check_closes_only_its_own_socket(
    core: StreamCore, guard: Auth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ws, "HEARTBEAT_S", 0.1)
    async with TestClient(TestServer(create_app(guard, core))) as cl:
        h = {"Origin": origin(cl)}
        await cl.post("/api/login", json={"pin": PIN}, headers=h)
        mine = await connect(cl)
        await frame(mine)
        key = next(iter(guard._sessions))
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as other:
            r = await other.post(str(cl.make_url("/api/login")), json={"pin": PIN}, headers=h)
            assert r.status == 200
            theirs = await other.ws_connect(str(cl.make_url(ws.PATH)), headers=h)
            await frame(theirs)
            del guard._sessions[key]  # mine ended behind its back
            assert await closed(mine) == 4401
            with pytest.raises(TimeoutError):  # a few ticks: pings only, answered by receive
                await asyncio.wait_for(theirs.receive(), 0.35)
            core.emit(StateChanged(PlayerState.PAUSED))
            assert (await frame(theirs))["type"] == "state_changed"
            await theirs.close()


async def test_a_listener_stop_closes_with_1001_and_leaves_no_checker(
    core: StreamCore, guard: Auth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ws, "HEARTBEAT_S", 30)
    cl = TestClient(TestServer(create_app(guard, core)))
    await cl.start_server()
    await cl.post("/api/login", json={"pin": PIN}, headers={"Origin": origin(cl)})
    sock = await connect(cl)
    await frame(sock)
    await cl.app.shutdown()  # what a listener stop runs: closes sockets with 1001
    msg = await asyncio.wait_for(sock.receive(), 5)
    assert msg.type is WSMsgType.CLOSE and msg.data == 1001
    await sock.close()
    await asyncio.sleep(0.1)
    await cl.close()
    left = [t for t in asyncio.all_tasks() if "_check_session" in repr(t.get_coro())]
    assert left == []


async def test_a_client_that_stalls_after_the_first_overflow_is_closed_on_the_third() -> None:
    from helpers.web_ws import Clock, StuckSocket

    sock, clock = StuckSocket(), Clock()
    client = ws.Client(sock, Snapshot, limit=2, window=10.0, clock=clock)  # type: ignore[arg-type]
    sender = asyncio.create_task(client.run())
    for _ in range(3):  # overflow 1 while the sender idles: a snapshot
        client.push(StateChanged(PlayerState.PLAYING))
    await asyncio.sleep(0)  # the sender takes the snapshot and sticks
    for _ in range(3):  # overflow 2: it took a frame since overflow 1, so not yet stalled
        client.push(StateChanged(PlayerState.PLAYING))
    assert sock.close_code is None
    clock.now += 5
    for _ in range(3):  # overflow 3: stuck since overflow 2, inside 10 s -> 4408
        client.push(StateChanged(PlayerState.PLAYING))
    await asyncio.sleep(0)
    assert sock.close_code == 4408
    assert len(client._items) <= 2  # capped
    sender.cancel()


# ---- merged from test_web_library_ws_tester.py -----------------------------------------
# M7.8 tester: the WebSocket refuses add_external_subtitle (it carries a server path).


async def test_ws_refuses_add_external_subtitle(client: TestClient, core: StreamCore) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(
        sock,
        {"v": 1, "type": "add_external_subtitle", "item_id": "3f2a", "path": "/etc/passwd"},
    )
    assert got["ok"] is False and got["error"]["code"] == "command_not_allowed"
    assert core.sent == []
    await sock.close()


# ---- merged from test_m720_errors.py ---------------------------------------------------
# M7.20.1: a refused playlist name has its own stable code, over REST and the WebSocket.


@pytest.mark.parametrize("name", ["", "   ", "\t\n", "x" * 201])
def test_check_name_raises_its_own_code(name: str) -> None:
    with pytest.raises(errors.PlaylistNameError) as info:
        check_name("create_playlist.name", name)
    assert info.value.code == "playlist_name_invalid"
    assert isinstance(info.value, errors.InvalidDataError)  # old catch sites still hold


@pytest.mark.parametrize("name", ["x", "x" * 200, " a "])
def test_check_name_accepts(name: str) -> None:
    check_name("n", name)
    assert c.CreatePlaylist(name).name == name


def test_user_text_names_the_rule() -> None:
    assert (
        errors.user_text("playlist_name_invalid") == "Use a playlist name of 1 to 200 characters."
    )


@pytest.mark.parametrize(
    "frame_body",
    [
        {"type": "create_playlist", "name": " "},
        {"type": "rename_playlist", "playlist_id": "p1", "name": "y" * 201},
    ],
)
async def test_socket_reply_carries_the_code_and_field(
    client: TestClient, core: StreamCore, frame_body: dict[str, object]
) -> None:
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 1, "req": "r1", **frame_body})
    assert got["ok"] is False and got["req"] == "r1"
    assert got["error"] == {
        "code": "playlist_name_invalid",
        "message": "Use a playlist name of 1 to 200 characters.",
        "field": "name",
    }
    assert core.sent == []
    await sock.close()


async def test_rest_answers_400_with_the_code(client: TestClient, core: StreamCore) -> None:
    r = await client.patch("/api/playlists/p1", json={"name": ""}, headers=headers(client))
    assert r.status == 400
    assert (await r.json())["error"]["code"] == "playlist_name_invalid"
    assert core.sent == []


def test_emoji_name_counts_code_points_not_utf16_units() -> None:
    check_name("n", "\U0001f600" * 200)  # 400 UTF-16 units, 200 code points: accepted
    with pytest.raises(errors.PlaylistNameError):
        check_name("n", "\U0001f600" * 201)


@pytest.mark.parametrize("name", [None, 5, ["a"]])
def test_non_string_name_stays_invalid_data(name: object) -> None:
    with pytest.raises(errors.InvalidDataError) as info:
        c.decode_command({"type": "create_playlist", "name": name})
    assert info.value.code == "invalid_data"


# ---- merged from test_m721_create_reply.py ---------------------------------------------
# M7.21.4: the create reply names the new playlist (core ``dispatch(command, done)``, the
# socket ``reply``'s ``playlist_id``); REST stays ``202 {"ok": true}``.


@pytest.fixture(params=["memory", "store"])
def pcore(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[PCore]:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, None if request.param == "memory" else tmp_path / "lib.sqlite3")
    yield harness
    harness.service.shutdown()


def _ask(core: PCore, command: c.Command) -> tuple[str | None, int]:
    """``done``'s id and how many events came before it (on the core thread)."""
    got: list[tuple[str | None, int]] = []
    called = threading.Event()

    def done(playlist_id: str | None) -> None:
        got.append((playlist_id, len(core.events)))
        called.set()

    assert core.service.dispatch(command, done)
    assert called.wait(10)
    core.done()
    assert len(got) == 1  # once
    return got[0]


def test_done_gets_the_new_id_after_the_playlist_is_in_the_snapshot(pcore: PCore) -> None:
    new_id, seen = _ask(pcore, c.CreatePlaylist("Kids"))
    assert new_id is not None
    assert [p.name for p in pcore.snap.playlists.playlists if p.playlist_id == new_id] == ["Kids"]
    # the PlaylistsChanged that holds it came before done
    assert any(
        isinstance(e, PlaylistsChanged)
        and any(p.playlist_id == new_id for p in e.playlists.playlists)
        for e in pcore.events[:seen]
    )


def test_two_same_name_creates_get_their_own_ids(pcore: PCore) -> None:
    first, _ = _ask(pcore, c.CreatePlaylist("Same"))
    second, _ = _ask(pcore, c.CreatePlaylist("Same"))
    assert first is not None and second is not None and first != second


def test_done_gets_none_when_nothing_is_created(pcore: PCore) -> None:
    assert _ask(pcore, c.RenamePlaylist("999", "x"))[0] is None  # an error, no playlist
    assert "playlist_not_found" in pcore.errors()
    assert _ask(pcore, c.AddItems(paths("a")))[0] is not None  # the first add makes the queue
    assert _ask(pcore, c.AddItems(paths("b")))[0] is None


def test_done_gets_none_when_the_store_fails(tmp_path: Path) -> None:
    tempspace.configure(tmp_path / "temp")
    harness = start(tmp_path, tmp_path / "lib.sqlite3")
    try:
        store = harness.service._store
        assert isinstance(store, Store)

        async def broken(_fn: Any) -> Any:
            from chromecastplaylist.core.errors import StoreError

            raise StoreError("disk gone")

        store.run = broken  # type: ignore[method-assign]
        assert _ask(harness, c.CreatePlaylist("Kids"))[0] is None
        assert harness.errors() == ["store_error"]
        assert not [e for e in harness.events if isinstance(e, ErrorOccurred) and "disk" in str(e)]
    finally:
        harness.service.shutdown()


def test_dispatch_without_done_is_unchanged(pcore: PCore) -> None:
    assert pcore.service.dispatch(c.CreatePlaylist("Plain"))
    pcore.done()
    assert [p.name for p in pcore.snap.playlists.playlists] == ["Plain"]
    assert _ask(pcore, c.Play())[0] is None  # a create before does not leak into a later done


# ---- the socket reply ---------------------------------------------------------------------


def test_answer_with_later_replies_through_it_with_the_id() -> None:
    fake = FakeCore()
    fake.created_id = "p9"
    later: list[Any] = []
    text = '{"v": 1, "type": "create_playlist", "name": "Kids", "req": "c1"}'
    assert ws.answer(fake, text, later.append) == []
    assert later == [{**ws.reply("c1"), "playlist_id": "p9"}]
    assert fake.sent == [c.CreatePlaylist("Kids")]


def test_answer_without_later_and_other_commands_are_unchanged() -> None:
    fake = FakeCore()
    fake.created_id = "p9"
    later: list[Any] = []
    text = '{"v": 1, "type": "create_playlist", "name": "Kids"}'
    assert ws.answer(fake, text) == [ws.reply(None)]
    rename = '{"v": 1, "type": "rename_playlist", "playlist_id": "p1", "name": "K"}'
    assert ws.answer(fake, rename, later.append) == [ws.reply(None)]
    assert later == []


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ('{"v": 1, "type": "create_playlist", "name": "  "}', "playlist_name_invalid"),
        ('{"v": 1, "type": "create_playlist", "name": 5}', "invalid_data"),
        ('{"v": 2, "type": "create_playlist", "name": "x"}', "protocol_version"),
    ],
)
def test_a_refused_create_is_answered_at_once(text: str, code: str) -> None:
    fake = FakeCore()
    later: list[Any] = []
    (got,) = ws.answer(fake, text, later.append)
    assert got["ok"] is False and got["error"]["code"] == code
    assert later == [] and fake.sent == []


def test_a_stopped_core_refuses_the_create_at_once() -> None:
    fake = FakeCore()
    fake.running = False
    later: list[Any] = []
    (got,) = ws.answer(fake, '{"v": 1, "type": "create_playlist", "name": "x"}', later.append)
    assert got["ok"] is False and later == []


async def test_the_socket_reply_carries_the_id(
    client: TestClient,
    core: StreamCore,
) -> None:
    core.created_id = "p9"
    sock = await connect(client)
    await frame(sock)
    got = await ask(sock, {"v": 1, "type": "create_playlist", "name": "Kids"})
    assert got["ok"] is True and got["playlist_id"] == "p9"
    core.created_id = None
    got = await ask(sock, {"v": 1, "type": "create_playlist", "name": "Kids"})
    assert got["ok"] is True and got["playlist_id"] is None
    got = await ask(sock, {"v": 1, "type": "rename_playlist", "playlist_id": "p9", "name": "K"})
    assert got["ok"] is True and "playlist_id" not in got
    await sock.close()


async def test_a_held_reply_comes_later_and_other_frames_are_not_blocked(
    client: TestClient,
    core: StreamCore,
) -> None:
    core.hold = True
    sock = await connect(client)
    await frame(sock)
    await sock.send_str(json.dumps({"v": 1, "type": "create_playlist", "name": "A", "req": "a"}))
    got = await ask(sock, {"v": 1, "type": "play"})  # answered while the create waits
    assert got["ok"] is True and got["req"] != "a"
    (done,) = core.held
    done("p4")
    late = await frame(sock)
    assert late["type"] == "reply" and late["req"] == "a" and late["playlist_id"] == "p4"
    await sock.close()


async def test_rest_create_is_unchanged(client: TestClient, core: StreamCore) -> None:
    core.created_id = "p9"
    r = await client.post("/api/playlists", json={"name": "Kids"}, headers=headers(client))
    assert r.status == 202 and await r.json() == {"ok": True}
    assert core.sent == [c.CreatePlaylist("Kids")]


def test_concurrent_same_name_creators_each_get_a_distinct_real_id(pcore: PCore) -> None:
    """Tester: 6 threads create "Same" at once; every done id is unique and names a playlist."""
    ids: list[str | None] = []
    lock = threading.Lock()
    gate = threading.Barrier(6)

    def creator() -> None:
        gate.wait()
        new_id, _ = _ask(pcore, c.CreatePlaylist("Same"))
        with lock:
            ids.append(new_id)

    threads = [threading.Thread(target=creator) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(ids) == 6 and None not in ids and len(set(ids)) == 6
    pcore.done()
    assert {p.playlist_id for p in pcore.snap.playlists.playlists} >= set(ids)


def test_a_raising_done_does_not_stop_the_core(pcore: PCore) -> None:
    def boom(_id: str | None) -> None:
        raise RuntimeError("done failed")

    assert pcore.service.dispatch(c.CreatePlaylist("First"), boom)
    pcore.done()
    assert _ask(pcore, c.CreatePlaylist("Second"))[0] is not None


async def test_power_snapshot_events_and_commands_over_ws(
    client: TestClient, core: StreamCore
) -> None:
    core.state = Snapshot(power=PowerState(can_shutdown=True, shutdown_after_current=False))
    sock = await connect(client)
    first = await frame(sock)
    assert first["power"] == {
        "can_shutdown": True,
        "shutdown_after_current": False,
        "countdown_remaining_s": None,
    }
    for req, payload, expected in (
        (
            "p1",
            {"v": 1, "type": "set_shutdown_after_current", "enabled": True},
            c.SetShutdownAfterCurrent(True),
        ),
        ("p2", {"v": 1, "type": "cancel_pending_shutdown"}, c.CancelPendingShutdown()),
        ("p3", {"v": 1, "type": "power_off_now"}, c.PowerOffNow()),
    ):
        rep = await ask(sock, {**payload, "req": req})
        assert rep["ok"] is True and rep["req"] == req
        assert core.sent[-1] == expected
    changed = PowerState(can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=24)
    core.emit(PowerChanged(changed))
    got = await frame(sock)
    assert got["type"] == "power_changed"
    assert got["power"] == {
        "can_shutdown": True,
        "shutdown_after_current": False,
        "countdown_remaining_s": 24,
    }
    r = await client.get("/api/state")
    assert (await r.json())["power"] == got["power"]
    await sock.close()


def test_real_core_power_countdown_sync_cancel_and_power_off_over_ws(tmp_path: Path) -> None:
    import shutil

    from chromecastplaylist.core.cast_adapter import DiscoveryKind
    from chromecastplaylist.core.power import FakePowerAdapter
    from chromecastplaylist.core.server import MediaServer
    from chromecastplaylist.core.subtitles import SubtitleCache
    from helpers.service import RANGE, clips, device, wait

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("needs ffmpeg and ffprobe")

    tempspace.configure(tmp_path / "temp")
    port = free_port()
    listener = WebListener()
    discovery = FakeDiscovery()
    adapter = FakeCastAdapter()
    power = FakePowerAdapter(can_shutdown_value=True)
    service = CoreService(
        CoreDeps(
            discovery=lambda: discovery,
            adapter=lambda: adapter,
            server=lambda _d: MediaServer("127.0.0.1", RANGE, allow_loopback=True),
            subtitle_cache=lambda: SubtitleCache(tmp_path / "subs"),
            web=lambda: listener,
            power=lambda: power,
        ),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
        position_interval=0.0,
        shutdown_countdown_s=3,
        shutdown_tick_s=0.06,
    )
    listener.core = service
    service.start()

    async def recv_power(
        sock: aiohttp.ClientWebSocketResponse,
        pred: Any,
    ) -> dict[str, Any]:
        async with asyncio.timeout(5.0):
            while True:
                msg = await sock.receive_json()
                if msg.get("type") == "power_changed" and pred(msg["power"]):
                    return msg["power"]

    async def go() -> None:
        base = f"http://{LOCAL}:{port}"
        ws_url = f"ws://{LOCAL}:{port}{ws.PATH}"
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            assert r.status == 200
            csrf = (await r.json())["csrf_token"]
            h = {"Origin": base, auth.CSRF_HEADER: csrf}

            async with (
                s.ws_connect(ws_url, headers={"Origin": base}) as ws1,
                s.ws_connect(ws_url, headers={"Origin": base}) as ws2,
            ):
                snap1 = await ws1.receive_json()
                snap2 = await ws2.receive_json()
                expected_idle = {
                    "can_shutdown": True,
                    "shutdown_after_current": False,
                    "countdown_remaining_s": None,
                }
                assert snap1["type"] == "snapshot" and snap1["power"] == expected_idle
                assert snap2["type"] == "snapshot" and snap2["power"] == expected_idle

                # Arm via WS from client 1 -> synced to both clients.
                await ws1.send_json(
                    {"v": 1, "type": "set_shutdown_after_current", "enabled": True, "req": "arm1"}
                )
                p1, p2 = await asyncio.gather(
                    recv_power(ws1, lambda p: p["shutdown_after_current"] is True),
                    recv_power(ws2, lambda p: p["shutdown_after_current"] is True),
                )
                assert p1 == p2

                # Connect device, load clip, finish naturally -> 1 Hz countdown on both WS clients.
                info = device()
                discovery.announce(DiscoveryKind.ADDED, info)
                wait(lambda: any(d.uuid == info.uuid for d in service.snapshot().devices.available))
                assert service.dispatch(c.SelectDevice(info.uuid))
                wait(lambda: service.snapshot().state is PlayerState.IDLE)
                (c0,) = clips(tmp_path, 1)
                assert service.dispatch(c_LoadFiles((c0,)))
                wait(lambda: service.snapshot().state is PlayerState.PLAYING)

                assert service._loop is not None
                service._loop.call_soon_threadsafe(adapter.simulate_end_of_media)
                c1_start, c2_start = await asyncio.gather(
                    recv_power(ws1, lambda p: p["countdown_remaining_s"] == 3),
                    recv_power(ws2, lambda p: p["countdown_remaining_s"] == 3),
                )
                assert c1_start["shutdown_after_current"] is False
                assert c2_start == c1_start

                # Client 2 cancels over WS -> aborts power_off() and syncs None to both clients.
                await ws2.send_json({"v": 1, "type": "cancel_pending_shutdown", "req": "cancel1"})
                await asyncio.gather(
                    recv_power(ws1, lambda p: p["countdown_remaining_s"] is None),
                    recv_power(ws2, lambda p: p["countdown_remaining_s"] is None),
                )
                await asyncio.sleep(0.35)
                assert service.flush()
                assert power.power_off_calls == 0

                # Arm via REST, replay, finish naturally -> countdown reaches 0 -> power_off().
                r = await s.post(
                    f"{base}/api/power/after-current", json={"enabled": True}, headers=h
                )
                assert r.status == 202
                await asyncio.gather(
                    recv_power(ws1, lambda p: p["shutdown_after_current"] is True),
                    recv_power(ws2, lambda p: p["shutdown_after_current"] is True),
                )
                assert service.dispatch(c_LoadFiles((c0,)))
                wait(lambda: service.snapshot().state is PlayerState.PLAYING)
                service._loop.call_soon_threadsafe(adapter.simulate_end_of_media)

                await asyncio.gather(
                    recv_power(ws1, lambda p: p["countdown_remaining_s"] == 0),
                    recv_power(ws2, lambda p: p["countdown_remaining_s"] == 0),
                )
                await asyncio.gather(
                    recv_power(ws1, lambda p: p["countdown_remaining_s"] is None),
                    recv_power(ws2, lambda p: p["countdown_remaining_s"] is None),
                )
                wait(lambda: power.power_off_calls == 1, seconds=5.0)

    try:
        asyncio.run(go())
    finally:
        service.shutdown()


def test_real_core_power_off_now_and_error_frame_over_ws() -> None:
    from chromecastplaylist.core.errors import PowerPermissionDeniedError
    from chromecastplaylist.core.power import FakePowerAdapter
    from helpers.service import wait

    port = free_port()
    listener = WebListener()
    power = FakePowerAdapter(
        can_shutdown_value=True,
        fail_with=PowerPermissionDeniedError("host policy refused"),
    )
    service = CoreService(
        CoreDeps(
            discovery=FakeDiscovery,
            adapter=FakeCastAdapter,
            web=lambda: listener,
            power=lambda: power,
        ),
        settings=Settings(web_bind=LOCAL, web_port=port, web_interface_enabled=True),
    )
    listener.core = service
    service.start()

    async def go() -> None:
        base = f"http://{LOCAL}:{port}"
        ws_url = f"ws://{LOCAL}:{port}{ws.PATH}"
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            r = await s.post(
                f"{base}/api/login", json={"pin": service.web_pin()}, headers={"Origin": base}
            )
            assert r.status == 200
            async with s.ws_connect(ws_url, headers={"Origin": base}) as sock:
                snap = await sock.receive_json()
                assert snap["power"]["can_shutdown"] is True

                await sock.send_json({"v": 1, "type": "power_off_now", "req": "off1"})
                got_reply = None
                got_error = None
                async with asyncio.timeout(5.0):
                    while got_reply is None or got_error is None:
                        msg = await sock.receive_json()
                        if msg.get("type") == "reply" and msg.get("req") == "off1":
                            got_reply = msg
                        elif msg.get("type") == "error":
                            got_error = msg
                assert got_reply is not None and got_reply["ok"] is True
                assert got_error is not None
                assert got_error["code"] == "power_permission_denied"
                assert got_error["message"] == user_text("power_permission_denied")
                assert "host policy refused" not in json.dumps(got_error)
                assert power.power_off_calls == 1

                # Retry after clearing failure succeeds via WS.
                power.fail_with = None
                await sock.send_json({"v": 1, "type": "power_off_now", "req": "off2"})
                wait(lambda: power.power_off_calls == 2, seconds=5.0)

    try:
        asyncio.run(go())
    finally:
        service.shutdown()
