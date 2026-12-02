"""M6.16.1 device script, run against a fake device that fetches the track over loopback."""

import shutil
from pathlib import Path

import pytest

from helpers.fetching_fake import FetchingFake
from script_modules import load_script

script = load_script("device_subtitle_style")
pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")


async def test_script_restyles_live_and_reloads_only_for_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes: list[FetchingFake] = []

    def make() -> FetchingFake:
        fakes.append(FetchingFake())
        return fakes[-1]

    monkeypatch.setattr(script, "PyChromecastAdapter", make)
    monkeypatch.setattr(script, "local_address_for", lambda _hosts: "127.0.0.1")
    monkeypatch.setattr(script, "SETTLE_S", 0.0)
    summary = await script.run("127.0.0.1", tmp_path / "work", 0.01)
    device = fakes[0]
    phases = summary["phases"]
    assert [int(p["phase"].split()[0]) for p in phases] == list(range(1, 21))
    lines = [p for p in script.PHASES if p.line is not None]
    assert len(device.loads) == 1 + len(lines) and summary["reload_on_position_only"]
    assert summary["track_stayed_active"] and summary["position_kept"]
    assert summary["refetched_on_reload"] and summary["load_failures"] == 0
    assert len({load.tracks[0].url for load in device.loads}) == len(device.loads)
    # every live edit names family and style, so no phase inherits the previous one's value
    sent = [c[1].to_message() for c in device.calls if c[0] == "set_text_style"]
    assert len(sent) == len([p for p in script.PHASES if p.style is not None])
    assert all({"fontGenericFamily", "fontStyle", "backgroundColor"} <= m.keys() for m in sent)
    assert [m["fontGenericFamily"] for m in sent[:7]] == [
        "SANS_SERIF", "MONOSPACED_SANS_SERIF", "SERIF", "MONOSPACED_SERIF",
        "CASUAL", "CURSIVE", "SMALL_CAPITALS",
    ]  # fmt: skip
    assert [m["fontStyle"] for m in sent[7:11]] == ["NORMAL", "BOLD", "ITALIC", "BOLD_ITALIC"]
    assert [m["backgroundColor"] for m in sent[11:]] == ["#000000FF", "#00000080", "#FFFFFF00"]
    assert sent[-1]["fontStyle"] == "NORMAL" and sent[-1]["edgeType"] == "OUTLINE"
    # texts: LOAD, then one fetch per reload; the line setting is on every cue of that reload
    texts = device.texts
    assert len(texts) == 1 + len(lines)
    for text, phase in zip(texts[1:], lines, strict=True):
        cues = text.count(" --> ")
        assert cues > 10
        if phase.line:
            assert text.count(f".800 {phase.line}\n") == cues
        else:
            assert "line:" not in text
    assert "Hag iii WWW abc ABC 0O 1lI (0s)" in texts[0]


def test_every_phase_says_what_to_look_for_and_what_to_answer() -> None:
    assert all(p.look and p.answer for p in script.PHASES)
    assert all("jitter=" in p.answer for p in script.PHASES if p.line is not None)
    assert {p.line for p in script.PHASES if p.line is not None} == {
        "", "line:10%", "line:50%", "line:85%",
    }  # fmt: skip
    clip = script.m33.build_command("ffmpeg", Path("e.srt"), Path("o.mp4"), 6, variant=script.CLIP)
    assert "testsrc2=size=1280x720:rate=30:duration=6" in clip and "mov_text" not in clip
