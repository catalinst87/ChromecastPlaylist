"""M3.4 device script, run against fake devices that fetch the track over loopback."""

import asyncio
import shutil
from pathlib import Path

import pytest

from chromecastplaylist.core.cast_adapter import (
    CastEvent,
    CastState,
    LoadRequest,
    MediaStatus,
)
from chromecastplaylist.core.subtitle_style import SubtitleStyle
from helpers.fetching_fake import FetchingFake
from script_modules import load_script

script = load_script("device_subtitle_delay")
pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")


class StaleFake(FetchingFake):
    refetch = False  # what M3.3 and M3.4 saw on a Gen1 for a re-select


@pytest.mark.parametrize("fake", [FetchingFake, StaleFake])
async def test_script_reloads_for_each_delay_at_the_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: type[FetchingFake]
) -> None:
    fakes: list[FetchingFake] = []

    def make() -> FetchingFake:
        fakes.append(fake())
        return fakes[-1]

    monkeypatch.setattr(script, "PyChromecastAdapter", make)
    monkeypatch.setattr(script, "local_address_for", lambda _hosts: "127.0.0.1")
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01)
    device = fakes[0]
    phases = summary["phases"]
    assert [p["phase"].split()[0] for p in phases] == ["1", "2", "3", "4", "5"]
    # one LOAD, then one reload per delay phase (2 and 3), none for the style phases
    assert len(device.loads) == 3 and summary["reload_on_delay_only"]
    assert summary["track_stayed_active"] and summary["position_kept"]
    for load, phase in zip(device.loads[1:], phases[1:3], strict=True):
        assert load.start_position == pytest.approx(phase["position_before"], abs=0.05)
        assert load.active_track_ids == (script.TRACK,) and load.url == device.loads[0].url
    urls = {load.tracks[0].url for load in device.loads}
    assert len(urls) == 3  # every reload names the track under a new URL
    assert [c[1] for c in device.calls if c[0] == "set_text_style"] == [
        script.BIG_YELLOW,
        SubtitleStyle(),
    ]
    assert not [c for c in device.calls if c[0] == "set_active_tracks"]
    # the reload makes even a device that never re-reads a track fetch the shifted one
    assert summary["refetched_on_delay"] and summary["vtt_fetches"] == 3
    assert "00:00:00.000 --> 00:00:01.800\nSUB says 0\n" in device.texts[0]
    assert "00:00:10.000 --> 00:00:11.800\nSUB says 0\n" in device.texts[1]
    # -4 s: cues 1 and 2 end before 0 and are dropped; cue 3 (4 s) now starts at 0
    assert device.texts[2].count(" --> ") == device.texts[0].count(" --> ") - 2
    assert "00:00:00.000 --> 00:00:01.800\nSUB says 4\n" in device.texts[2]
    assert "[EXT]" not in device.texts[0]


def test_every_phase_tells_the_user_the_expected_clock_difference() -> None:
    expect = {p[0]: p[3] for p in script.PHASES}
    assert "EQUAL to the CLOCK" in expect["1 baseline"]
    assert "10 LOWER than the CLOCK" in expect["2 delay +10000"]
    assert "4 HIGHER than the CLOCK" in expect["3 delay -4000"]
    assert all("4 HIGHER" in expect[k] for k in ("4 style big yellow", "5 style default"))
    assert "a few times" in script.COMPARE


def test_m34_clip_command_burns_in_the_clock_and_m33_default_does_not(tmp_path: Path) -> None:
    m33 = script.m33
    clock = m33.build_command("ffmpeg", Path("e.srt"), Path("o.mp4"), 6, variant=script.CLIP)
    assert clock[clock.index("-vf") + 1] == m33.CLOCK_FILTER
    assert "-vf" not in m33.build_command("ffmpeg", Path("e.srt"), Path("o.mp4"), 6)
    assert m33.srt("EXT", 4) == m33.srt("EXT", 4, text=m33.CUE_TEXT)  # M3.3 wording unchanged
    assert "[EXT] external 1 at 0s" in m33.srt("EXT", 4)


async def test_prepared_m34_clip_shows_a_clock_that_changes_each_second(tmp_path: Path) -> None:
    video, ext = await script.m33.prepare(tmp_path, 3, fast=True, variant=script.CLIP)
    assert "SUB says 2" in ext.read_text(encoding="utf-8")

    async def frame(at: float) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-ss", str(at), "-i", str(video), "-frames:v", "1",
            # the digit, inside the opaque clock box ("CLOCK n" centred at the top, box 385-895)
            "-vf", "crop=180:80:700:45", "-f", "rawvideo", "-pix_fmt", "gray", "-",
            stdout=asyncio.subprocess.PIPE,
        )  # fmt: skip
        out, _ = await proc.communicate()
        assert proc.returncode == 0 and out
        return out

    def diff(a: bytes, b: bytes) -> int:
        return sum(abs(x - y) for x, y in zip(a, b, strict=True))

    # the clock area changes between seconds and (codec noise aside) not within one second
    one, two, two_later = await frame(0.2), await frame(1.2), await frame(1.6)
    assert diff(one, two) > 20 * diff(two, two_later) + 10_000


class LatePlayingFake(FetchingFake):
    """A real receiver reports PLAYING for a new session a moment after the LOAD."""

    hold = False

    def emit(self, event: CastEvent) -> None:
        if self.hold and isinstance(event, MediaStatus) and event.state is CastState.PLAYING:
            return
        super().emit(event)

    async def load(self, request: LoadRequest) -> None:
        later = bool(self.loads)
        self.hold = later
        await super().load(request)
        self.hold = False
        if later:
            asyncio.get_running_loop().call_later(0.8, lambda: self.emit(self._media()))


async def test_script_waits_for_the_new_session_on_every_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``playing()`` counts the PLAYING of an older session as the new one, so phase 3 does not
    wait and the summary misreports sessions on a real device."""
    fakes: list[LatePlayingFake] = []

    def make() -> LatePlayingFake:
        fakes.append(LatePlayingFake())
        return fakes[-1]

    monkeypatch.setattr(script, "PyChromecastAdapter", make)
    monkeypatch.setattr(script, "local_address_for", lambda _hosts: "127.0.0.1")
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01)
    assert summary["reload_on_delay_only"] and summary["position_kept"]
