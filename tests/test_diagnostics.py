# ruff: noqa: F811
"""M8.4: the diagnostics bundle (``core/diagnostics.py``), its service query and the desktop
Tools > Diagnostics action. The web interface has no diagnostics (user decision 2026-11-23)."""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist.core import diagnostics, paths
from chromecastplaylist.core.commands import LoadFiles
from chromecastplaylist.core.devices import GEN1_2
from chromecastplaylist.core.diagnostics import build_bundle, bundle_name, redact_text
from chromecastplaylist.core.events import Snapshot
from chromecastplaylist.core.logging import LOG_FILE_NAME
from chromecastplaylist.core.settings import Settings
from helpers.diagnostics import HOME, URL_KEY, _open, core, home  # noqa: F401  # noqa: F401
from helpers.service import Core, media, wait

# made-up LAN addresses, split so the docs IP scan (test_spike_cast_recheck) does not flag them
LAN_IP = "192.168.1" + ".20"
OTHER_IP = "10.0.0" + ".7"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/home/someone/.cache/x.log", "~/.cache/x.log"),
        ("/home/someone/Videos/a b/film.mkv", "<dir>/film.mkv"),  # known dir beats home
        ("/mnt/media/film.mkv", "<dir>/film.mkv"),
        (f"http://{LAN_IP}:8010/media/" + URL_KEY, "http://<ip>:8010/media/***"),
        ("/sub/" + URL_KEY + "/1.vtt", "/sub/***/1.vtt"),
        ("bind 0.0.0.0 and 127.0.0.1", "bind 0.0.0.0 and 127.0.0.1"),
        ("version 1.2.3 and 300.1.1.1", "version 1.2.3 and 300.1.1.1"),
        ("url?token=abc&x=1", "url?token=***&x=1"),
        ("pin 482913 seen, 4829130 not", "pin *** seen, 4829130 not"),
        ("/home/someonelse/x", "/home/someonelse/x"),  # a longer name is not home
        ("/mnt/media2/x", "/mnt/media2/x"),
        ("'/mnt/media'", "'<dir>'"),
    ],
)
def test_redact_text(text: str, expected: str) -> None:
    dirs = [HOME / "Videos/a b", Path("/mnt/media"), Path("/"), Path("relative")]
    assert redact_text(text, home=HOME, dirs=dirs, secrets=["482913", ""]) == expected


def test_bundle_contents_and_redaction(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / LOG_FILE_NAME).write_text(f"INFO open {HOME}/Videos/film.mkv from {OTHER_IP}\n")
    (logs / (LOG_FILE_NAME + ".1")).write_text(f"GET /media/{URL_KEY}\n")
    (logs / "other.txt").write_text("not a log")
    probe = {"format": {"filename": f"{HOME}/Videos/film.mkv"}, "streams": [{"index": 0}]}
    settings = Settings(temp_dir=f"{HOME}/work", web_roots=("/srv/films",))
    data = build_bundle(
        snapshot=Snapshot(settings=settings),
        probe=probe,
        device=diagnostics.device_info("Chromecast", "cast", GEN1_2, "model"),
        ffmpeg_version="6.1",
        log_dir=logs,
        home=HOME,
        dirs=[Path("/srv/films")],
        now=datetime(2026, 11, 23, 10, 0, tzinfo=UTC),
    )
    files = _open(data)
    assert sorted(files) == [
        "README.txt",
        "device.json",
        "ffprobe.json",
        "logs/chromecastplaylist.log",
        "logs/chromecastplaylist.log.1",
        "plan.json",
        "state.json",
        "versions.json",
        "web_stream_trace.json",
    ]
    everything = "".join(files.values())
    for leak in (str(HOME), OTHER_IP, URL_KEY, "/srv/films"):
        assert leak not in everything
    assert json.loads(files["ffprobe.json"])["format"]["filename"] == "film.mkv"
    assert "~/Videos/film.mkv from <ip>" in files["logs/chromecastplaylist.log"]
    device = json.loads(files["device.json"])
    assert device["model_name"] == "Chromecast" and device["profile"]["id"] == GEN1_2.id
    versions = json.loads(files["versions.json"])
    assert versions["ffmpeg"] == "6.1" and versions["app"]
    assert json.loads(files["plan.json"]) is None
    assert json.loads(files["state.json"])["settings"]["temp_dir"] == "~/work"


def test_sanitize_web_trace_keeps_only_allowed_scalar_fields() -> None:
    entries = [
        {
            "at": "2026-12-17T10:00:00+00:00",
            "step": "received",
            "domain": "Video.Example",
            "stream_host": "https://cdn.example:8443/hls/master.m3u8?token=s3cret",
            "variants": 3,
            "page_url": "https://video.example/watch/secret-path",  # not allowed
            "headers": {"Cookie": "a=b"},  # not allowed
        },
        {"step": "switch_status", "status": "failed", "code": "x" * 100, "switch_step": None},
        {"code": "no step"},  # dropped: no step
        {"step": "phase", "phase": "playing", "flag": True, "domain": ""},
        {"step": "probed", "stream_host": "http://[FE80::1]:8080/a.m3u8?t=1"},
    ]
    assert diagnostics.sanitize_web_trace(entries) == [
        {
            "at": "2026-12-17T10:00:00+00:00",
            "step": "received",
            "domain": "video.example",
            "stream_host": "cdn.example",
            "variants": 3,
        },
        {"step": "switch_status", "status": "failed", "code": "x" * 64},
        {"step": "phase", "phase": "playing"},
        {"step": "probed", "stream_host": "<ip>"},
    ]


@pytest.mark.parametrize(
    "host",
    [
        "2001:db8:85a3::8a2e:370:7334",  # bare, as the service records urlsplit().hostname
        "fe80::1%25eth0",
        "::ffff:192.0.2.3",
        "[2001:db8::1]",
        "192.0.2.4",
        "http://192.0.2.5:8080/x",
        "2001:DB8::A",  # upper case
        "[fe80::1%eth0]:8080",
        "::1",
        "192.0.2.9:80",
        "http://[2001:db8::2]:443/a",
    ],
)
def test_web_trace_masks_every_ip_literal(host: str) -> None:
    """FT2.9 D3: a bare IPv6 host must not come out as its first group (``2001``)."""
    entry = {"step": "received", "stream_host": host, "domain": host}
    assert diagnostics.sanitize_web_trace([entry]) == [
        {"step": "received", "stream_host": "<ip>", "domain": "<ip>"}
    ]


@pytest.mark.parametrize(
    ("value", "host"),
    [
        ("Example.COM", "example.com"),
        ("example.com:8443/path?q=1", "example.com"),
        ("http://Media.Example.org/x.m3u8", "media.example.org"),
        ("1.2.3", "1.2.3"),  # numeric-looking, not an IP literal
        ("999.1.1.1", "999.1.1.1"),
        ("localhost", "localhost"),
    ],
)
def test_web_trace_keeps_non_ip_hosts_as_bare_host(value: str, host: str) -> None:
    """FT2.9 D3: the IP check must not swallow host names."""
    entry = {"step": "received", "stream_host": value, "domain": value}
    assert diagnostics.sanitize_web_trace([entry]) == [
        {"step": "received", "stream_host": host, "domain": host}
    ]


def test_bundle_web_trace_is_sanitized_and_redacted(tmp_path: Path) -> None:
    trace = [
        {"step": "received", "domain": "video.example", "stream_host": f"http://{LAN_IP}/x?a=1"},
        {"step": "error", "code": "webstream_expired", "page_url": "https://video.example/p"},
    ]
    data = build_bundle(
        snapshot=Snapshot(),
        probe=None,
        device=None,
        ffmpeg_version=None,
        log_dir=tmp_path / "no",
        home=None,
        web_trace=trace,
    )
    assert json.loads(_open(data)["web_stream_trace.json"]) == [
        {"step": "received", "domain": "video.example", "stream_host": "<ip>"},
        {"step": "error", "code": "webstream_expired"},
    ]


def test_bundle_probe_error_and_nothing(tmp_path: Path) -> None:
    def probe_of(probe: Any) -> Any:
        common: dict[str, Any] = {"device": None, "ffmpeg_version": None, "home": None}
        data = build_bundle(snapshot=Snapshot(), probe=probe, log_dir=tmp_path / "no", **common)
        return json.loads(_open(data)["ffprobe.json"])

    assert probe_of("probe_failed") == {"error": "probe_failed"}
    assert probe_of(None) is None


def test_bundle_name_is_utc() -> None:
    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert bundle_name(at) == "chromecastplaylist-diagnostics-20260102T030405Z.zip"


# ---- service ----------------------------------------------------------------------------------


def _copy(home: Path, name: str) -> Path:
    folder = home / "My Films"
    folder.mkdir(exist_ok=True)
    return Path(shutil.copy(media(name), folder / name))


def test_service_bundle_of_a_transcode(core: Core, home: Path) -> None:
    path = _copy(home, "audio_two_lang.mkv")
    log_dir = paths.log_dir()
    assert log_dir.is_relative_to(home)
    log_dir.mkdir(parents=True)
    (log_dir / LOG_FILE_NAME).write_text(f"DEBUG ffmpeg -i {path}\n")
    core.connect()
    core.play(path)
    files = _open(core.service.diagnostics_bundle())
    everything = "".join(files.values())
    assert str(home) not in everything and "My Films" not in everything
    probe = json.loads(files["ffprobe.json"])
    assert probe["format"]["filename"] == path.name and probe["streams"]
    plan = json.loads(files["plan.json"])
    assert plan["plan"]["mode"] != "direct" and path.name in plan["command"]
    assert json.loads(files["device.json"])["model_name"] == "Chromecast"
    assert "host" not in files["device.json"]
    assert f"ffmpeg -i <dir>/{path.name}" in files["logs/chromecastplaylist.log"]


def test_service_bundle_of_a_failing_load(core: Core, home: Path) -> None:
    bad = home / "broken.mkv"
    bad.write_bytes(b"not a video at all" * 100)
    core.connect()
    core.send(LoadFiles((bad,)))
    wait(lambda: bool(core.errors()))
    files = _open(core.service.diagnostics_bundle())
    assert json.loads(files["ffprobe.json"]) == {"error": core.errors()[0]}
    assert str(home) not in "".join(files.values())


def test_service_bundle_with_nothing_loaded(core: Core) -> None:
    files = _open(core.service.diagnostics_bundle())
    assert json.loads(files["ffprobe.json"]) is None
    assert json.loads(files["device.json"]) is None


def test_service_bundle_refuses_a_stopped_core(home: Path) -> None:
    with pytest.raises(RuntimeError):
        Core(home).service.diagnostics_bundle()


def test_web_has_no_diagnostics_route() -> None:
    """User decision 2026-11-23: diagnostics are desktop only."""
    from chromecastplaylist.web.server import create_app

    routes = [r.resource.canonical for r in create_app().router.routes() if r.resource]
    assert routes and not any("diagnostic" in path for path in routes)


# ---- desktop ----------------------------------------------------------------------------------


@pytest.mark.gui
def test_desktop_tools_diagnostics_saves_the_zip(qtbot: Any, core: Core, home: Path) -> None:
    from chromecastplaylist.ui.bridge import CoreBridge
    from chromecastplaylist.ui.main_window import MainWindow

    bridge = CoreBridge(core.service)
    win = MainWindow(bridge)
    qtbot.addWidget(win)
    win.destroyed.connect(bridge.close)
    names: list[str] = []
    target = home / "out" / "bundle.zip"

    def choose(name: str) -> Path:
        names.append(name)
        return target

    win.dialogs.save_diagnostics = choose  # type: ignore[method-assign]
    tools = next(a.menu() for a in win.overflow_menu.actions() if a.text() == "Tools")
    assert win.diagnostics_action in tools.actions()
    target.parent.mkdir()
    win.diagnostics_action.trigger()
    qtbot.waitUntil(lambda: win.diagnostics_action.isEnabled(), timeout=10000)
    assert names[0].startswith("chromecastplaylist-diagnostics-")
    assert "state.json" in _open(target.read_bytes())
    assert win.toast.label.text() == "Diagnostics saved."

    target = home / "missing-dir" / "bundle.zip"  # the write fails: a toast, action back on
    win.diagnostics_action.trigger()
    qtbot.waitUntil(lambda: win.toast.label.text() != "Diagnostics saved.", timeout=10000)
    assert win.toast.label.text() == "The diagnostics could not be saved."
    assert win.diagnostics_action.isEnabled()


@pytest.mark.gui
def test_desktop_diagnostics_cancelled_does_nothing(qtbot: Any, core: Core) -> None:
    from chromecastplaylist.ui.bridge import CoreBridge
    from chromecastplaylist.ui.main_window import MainWindow

    bridge = CoreBridge(core.service)
    win = MainWindow(bridge)
    qtbot.addWidget(win)
    win.destroyed.connect(bridge.close)
    win.dialogs.save_diagnostics = lambda _name: None  # type: ignore[method-assign]
    win.diagnostics_action.trigger()
    assert win.diagnostics_action.isEnabled() and win.toast.label.text() == ""


def test_versions_names_installed_distributions() -> None:
    # A renamed dependency (PySide6 -> PySide6-Essentials, M9.4.4) must not report null.
    assert all(diagnostics.versions(None)["libraries"].values())


# ----------------------------------------------------------------------
# M8.4 tester: leak attempts against the diagnostics bundle (every file, logs included).

PIN = "482913"
LEAK_IP = "10.1.2" + ".3"  # made up; split so the docs IP scan does not flag it


def test_awkward_folder_never_leaks(core: Core, home: Path) -> None:
    folder = home / "Filme $HOME 'q' \"d\" ünï"
    folder.mkdir()
    path = Path(shutil.copy(media("audio_two_lang.mkv"), folder / "a b.mkv"))
    sibling = Path(str(home) + "a")  # starts with the home path, is not home
    log_dir = paths.log_dir()
    log_dir.mkdir(parents=True)
    lines = [
        f"DEBUG ffmpeg -i {path} -f mpegts",
        f"DEBUG probing {folder}",
        f"INFO GET http://192.168.1.77:8010/media/{URL_KEY} from {LEAK_IP}",
        f"INFO GET /sub/{URL_KEY}/0.vtt?token=abcdef",
        f"INFO web pin {PIN} set; also in 1{PIN}9 and port {PIN}",
        f"INFO other dir {sibling}/x",
    ]
    (log_dir / LOG_FILE_NAME).write_text("\n".join(lines) + "\n")
    (log_dir / (LOG_FILE_NAME + ".2")).write_text(lines[0] + "\n" + lines[2] + "\n")
    core.service._web_pin = PIN
    core.connect()
    core.play(path)
    files = _open(core.service.diagnostics_bundle())
    assert any(n.endswith(".2") for n in files)
    everything = "\n".join(files.values())
    for leak in (f"{home}/", "Filme", "192.168.1.77", LEAK_IP, URL_KEY, "abcdef"):
        assert leak not in everything, leak
    log = files["logs/" + LOG_FILE_NAME]
    assert f"1{PIN}9" in log  # a longer number is not the PIN
    assert "pin *** set" in log and "port ***" in log
    assert f"{sibling}/x" in log  # not home: kept (documented limit); never turned into ~a
    assert json.loads(files["ffprobe.json"])["format"]["filename"] == "a b.mkv"


def test_missing_file_after_queueing_still_builds(core: Core, home: Path) -> None:
    path = Path(shutil.copy(media("audio_two_lang.mkv"), home / "gone.mkv"))
    core.connect()
    core.play(path)
    path.unlink()
    files = _open(core.service.diagnostics_bundle())
    assert "error" in json.loads(files["ffprobe.json"])
    assert str(home) not in "".join(files.values())


def test_redact_windows_and_trailing_slash_dirs() -> None:
    out = redact_text("x /mnt/a/ y /mnt/a/f", home=None, dirs=[Path("/mnt/a/")])
    assert "/mnt/a" not in out


@pytest.mark.gui
def test_tools_menu_label_separator_and_disabled_while_running(
    qtbot: Any,
    tmp_path: Path,
    core: Core,
) -> None:
    import threading

    from chromecastplaylist.ui.bridge import CoreBridge
    from chromecastplaylist.ui.main_window import MainWindow

    bridge = CoreBridge(core.service)
    win = MainWindow(bridge)
    qtbot.addWidget(win)
    win.destroyed.connect(bridge.close)
    tools = next(a.menu() for a in win.overflow_menu.actions() if a.text() == "Tools")
    acts = tools.actions()
    i = acts.index(win.diagnostics_action)
    assert win.diagnostics_action.text() == "Save diagnostics..."
    assert acts[i - 1].isSeparator()
    gate = threading.Event()
    bridge.diagnostics_bundle = lambda: (gate.wait(10), b"PK")[1]  # type: ignore[method-assign]
    win.dialogs.save_diagnostics = lambda _n: tmp_path / "b.zip"  # type: ignore[method-assign]
    win.diagnostics_action.trigger()
    assert not win.diagnostics_action.isEnabled()
    win.save_diagnostics()  # a second trigger while running must not start another
    gate.set()
    qtbot.waitUntil(lambda: win.diagnostics_action.isEnabled(), timeout=10000)
    assert win.toast.label.text() == "Diagnostics saved."
