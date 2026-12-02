"""M9.6.1/M9.6.2: ``chromecastplaylist profile-device`` with fake discovery and a fake cast
adapter (no device). The clips are put in the cache folder first, so ffmpeg never runs."""

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from chromecastplaylist import cli
from chromecastplaylist.core import devices, paths, profile_probe
from chromecastplaylist.core.cast_adapter import DeviceInfo, DiscoveryKind, LoadRequest
from chromecastplaylist.core.device_manager import Device
from chromecastplaylist.core.device_profile import CLIPS, REFERENCE_CLIP, to_json
from chromecastplaylist.core.ffmpeg import FfmpegTools
from chromecastplaylist.core.net import PortRange
from chromecastplaylist.core.server import MediaServer
from fake_cast import FakeCastAdapter, FakeDiscovery

TOOLS = FfmpegTools("ffmpeg", "ffprobe", "test", (7, 0))
NAME = "Bob's Bedroom"
HOST = "192.0.2.55"
UUID = str(uuid.uuid4())


class Announcing(FakeDiscovery):
    def start(self, on_change: Any) -> None:
        super().start(on_change)
        on_change(DiscoveryKind.ADDED, DeviceInfo(UUID, NAME, HOST, 8009, "Chromecast", "cast"))


class Rejecting(FakeCastAdapter):
    def __init__(self, reject: set[str]) -> None:
        super().__init__()
        self.reject = reject

    async def load(self, request: LoadRequest) -> None:
        await super().load(request)
        if (request.title or "").removeprefix("Profile test: ") in self.reject:
            self.simulate_playback_error(104)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "setup_logging", lambda **_: None)


@pytest.fixture
def clips() -> Path:
    folder = paths.ensure_dir(profile_probe.clips_dir())
    for clip in CLIPS:
        (folder / f"{clip.id}{clip.extension}").write_bytes(b"\0" * 32)
    return folder


def services(adapter: FakeCastAdapter, hosts: list[str] | None = None) -> cli.Services:
    async def tools() -> FfmpegTools:
        return TOOLS

    async def firmware(host: str) -> str | None:
        if hosts is not None:
            hosts.append(host)
        return "1.36.157768"

    def server(device: Device) -> MediaServer:
        return MediaServer("127.0.0.1", PortRange(38400, 38499), allow_loopback=True)

    return cli.Services(
        discovery=Announcing,
        adapter=lambda: adapter,
        tools=tools,
        server=server,
        firmware=firmware,
    )


FAST = ("--timeout", "2", "--load-timeout", "0.5", "--play-seconds", "0.05")


def test_profile_device_saves_a_private_export(
    clips: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out.json"
    hosts: list[str] = []
    adapter = Rejecting({"hevc_main_1080p30"})
    argv = ["profile-device", "--device", "bedroom", "--output", str(out), *FAST]
    code = cli.main(argv, services(adapter, hosts))
    captured = capsys.readouterr()
    assert code == cli.EXIT_OK, captured.err
    assert hosts == [HOST]
    text = out.read_text(encoding="utf-8")
    doc = json.loads(text)
    assert doc["device"]["model"] == "Chromecast" and doc["base_profile"] == "gen1_2"
    by_clip = {r["clip"]: r for r in doc["results"]}
    assert by_clip["hevc_main_1080p30"]["outcome"] == "rejected"
    assert by_clip["hevc_main_1080p30"]["error_code"] == 104
    assert by_clip["aac_51"] == {
        "clip": "aac_51",
        "outcome": "played",
        "error_code": None,
        "confirmed": None,  # stdin is not a terminal under pytest: nobody is asked
    }
    for secret in (NAME, "Bob", HOST, UUID, str(tmp_path), str(clips)):
        assert secret not in text
    lines = captured.out.splitlines()
    assert f"[1/{len(CLIPS)}] {REFERENCE_CLIP.id}" in lines
    assert "Saved out.json. Paste this line into an issue:" in lines
    summary = lines[lines.index("Saved out.json. Paste this line into an issue:") + 1]
    assert summary.startswith("chromecastplaylist ") and "no=hevc_main_1080p30" in summary
    assert lines[-1].startswith("| Chromecast | 1.36.157768 |")
    for secret in (HOST, UUID, str(clips)):
        assert secret not in captured.out


def test_default_output_name_in_the_current_folder(
    clips: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    code = cli.main(["profile-device", "--device", NAME, *FAST], services(FakeCastAdapter()))
    assert code == cli.EXIT_OK
    [saved] = list(tmp_path.glob("device-profile-chromecast-*.json"))
    assert json.loads(saved.read_text(encoding="utf-8"))["format_version"] == 1


def test_reference_failure_exits_7_with_the_user_text(
    clips: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out.json"
    adapter = Rejecting({REFERENCE_CLIP.id})
    code = cli.main(
        ["profile-device", "--device", NAME, "--output", str(out), *FAST], services(adapter)
    )
    err = capsys.readouterr().err
    assert code == cli.EXIT_CAST
    assert "(profile_probe_failed)" in err and "firewall" in err
    assert not out.exists()


def test_unknown_device_exits_3(clips: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["profile-device", "--device", "kitchen", "--timeout", "0.2"]
    assert cli.main(argv, services(FakeCastAdapter())) == cli.EXIT_NO_DEVICE


def test_unwritable_output_exits_1(
    clips: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "missing-folder" / "out.json"
    code = cli.main(
        ["profile-device", "--device", NAME, "--output", str(out), *FAST],
        services(FakeCastAdapter()),
    )
    err = capsys.readouterr().err
    assert code == cli.EXIT_ERROR and "out.json" in err and str(tmp_path) not in err


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("y", True),
        (" YES ", True),
        ("n", False),
        ("No", False),
        ("s", None),
        ("", None),
        ("?", None),
    ],
)
def test_parse_answer(text: str, answer: bool | None) -> None:
    assert cli.parse_answer(text) is answer


def test_help_lists_the_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["profile-device", "--help"])
    out = capsys.readouterr().out
    assert "--no-ask" in out and "--output" in out and "--play-seconds" in out


def test_main_loads_exported_profiles_from_the_profiles_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from helpers.device_profile import export

    folder = paths.ensure_dir(paths.profiles_dir())
    (folder / "ultra.json").write_text(to_json(export("ultra", "Chromecast Ultra")), "utf-8")
    try:
        media = tmp_path / "x.mp4"
        cli.main(["plan", str(media), "--profile", "user_ultra"])  # the file is missing: exit 4
        assert "user_ultra" in [p.id for p in devices.user_profiles()]
        assert "Unknown capability profile" not in capsys.readouterr().err
    finally:
        devices.set_user_profiles(())


@pytest.mark.parametrize(("typed", "answer"), [("y", True), ("n", False), (EOFError, None)])
async def test_terminal_ask_reads_one_answer(
    monkeypatch: pytest.MonkeyPatch, typed: Any, answer: bool | None
) -> None:
    prompts: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        if typed is EOFError:
            raise EOFError
        return str(typed)

    monkeypatch.setattr("builtins.input", fake_input)
    assert await cli._terminal_ask(REFERENCE_CLIP) is answer
    assert prompts == [f"  {REFERENCE_CLIP.question} [y/n/s=not sure] "]
