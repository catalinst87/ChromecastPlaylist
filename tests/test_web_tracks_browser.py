# ruff: noqa: E501, F811
"""M7.15: tracks sheet, switching states, "Why transcoding?" sheet, Settings view and error
toasts in a real browser (``-m web``).

Reuses the live listener of the M7.11 tests (``LiveServer``: the real web app over a streaming
fake core that records commands). The pure helpers of tracks.js, settings.js, keys.js and
derived.js are table-tested through the page.
"""

from __future__ import annotations

import dataclasses
import time
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from chromecastplaylist import __version__
from chromecastplaylist.core import commands as c
from chromecastplaylist.core import events as e
from chromecastplaylist.core.errors import user_text
from chromecastplaylist.core.models import PlayMode, PlayPlan
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.core.subtitle_style import SubtitleStyle
from helpers.web_browser import (  # noqa: F401  # noqa: F401
    TRACKS,
    LiveServer,
    browser,
    mod,
    nothing_sent,
    page,
    playing,
    sent,
    server,
    sign_in,
    snap,
)
from helpers.web_browser import start_tracks as start
from test_web_shell_browser import CONTRAST_JS, RULES_JS

pytestmark = pytest.mark.web

REMUX = e.PlanInfo(
    plan=PlayPlan(PlayMode.REMUX, "mp4", 0, 1),
    reasons=("The container is not supported by the device.",),
    command="ffmpeg -i Tears.mkv -map 0:0 -map 0:1 -c copy out.mp4",
)


def only(server: LiveServer, kind: type[c.Command], wait_s: float = 0.3) -> list[Any]:
    """Every ``kind`` command sent after a short settle (debounces must have fired once)."""
    got = sent(server, kind)
    time.sleep(wait_s)
    return [cmd for cmd in server.core.sent if isinstance(cmd, kind)] or got


# ---- Pure helpers ------------------------------------------------------------------------------


def test_track_labels_and_language_names(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = mod(
        page,
        """
        const t = (o) => ({ kind: 'audio', codec: 'aac', language: null, title: null,
                            channels: null, default: false, forced: false,
                            hearing_impaired: false, external: false, needs_burn_in: false, ...o });
        return {
          names: ['en', 'eng', 'fre', 'ger', 'pt-BR', 'und', null, '', 'qqq', '!!']
                 .map(T.languageName),
          audio: T.trackLabel(t({ language: 'eng', channels: 6, codec: 'ac3', default: true })),
          titled: T.trackLabel(t({ language: 'fre', title: 'Commentary', channels: 3 })),
          sub: T.trackLabel(t({ kind: 'subtitle', codec: 'subrip', language: 'en', forced: true,
                                hearing_impaired: true, external: true })),
          pgs: T.trackLabel(t({ kind: 'subtitle', codec: 'hdmv_pgs_subtitle' })),
          short: [T.shortLabel(t({ language: 'en', channels: 6 })),
                  T.shortLabel(t({ kind: 'subtitle', language: 'en', channels: 6 }))],
        };""",
    )
    assert got["names"] == [
        "English",
        "English",
        "French",
        "German",
        "Portuguese",
        *["Unknown language"] * 5,
    ]
    assert got["audio"] == "English - 5.1 AC3 (Default)"
    assert got["titled"] == "French - Commentary - 3 ch AAC"
    assert got["sub"] == "English - SRT (Forced, SDH, External file)"
    assert got["pgs"] == "Unknown language - PGS"
    assert got["short"] == ["English 5.1", "English"]


def test_next_track_delay_and_style_helpers(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = mod(
        page,
        """
        const style = { font_scale: 1, foreground_color: '#FFFF00FF', edge_type: 'OUTLINE',
                        edge_color: '#000000FF', font_family: null, font_style: 'BOLD',
                        background_color: '#00000080', position_percent: 40 };
        return {
          text: [0, 1500, -100, -600000].map(T.delayText),
          parse: ['1,5', '+0.1 s', '-2', '.5', 'abc', '', '700', '-9999', '0.06'].map(T.parseDelay),
          steps: [-1, -0.1, 0.1, 1].map(T.stepText),
          alpha: [0, 50, 100].map(T.alphaByte), opacity: [0, 128, 255, 13].map(T.opacityPercent),
          describe: T.describeStyle(style),
          describeTv: T.describeStyle({ ...style, foreground_color: '#123456FF',
                                        position_percent: null, font_family: 'SERIF',
                                        font_style: 'NORMAL', edge_type: 'NONE' }),
          titles: [T.planTitle('direct'), T.planTitle('remux'), T.planTitle('audio_transcode'),
                   T.planTitle('video_transcode'), T.planTitle(null)],
          langs: ['en, fre', ' en  de;it,,', ''].map(P.parseLanguages),
        };""",
    )
    assert got["text"] == ["+0.0", "+1.5", "-0.1", "-600.0"]
    assert got["parse"] == [1500, 100, -2000, 500, None, None, 600000, -600000, 100]
    assert got["steps"] == ["-1 s", "-0.1 s", "+0.1 s", "+1 s"]
    assert got["alpha"] == [0, 128, 255] and got["opacity"] == [0, 50, 100, 5]
    assert got["describe"] == (
        "TV default, Bold, yellow, Outline, background 50 percent, position 40 percent from the top"
    )
    assert got["describeTv"] == (
        "Serif, Regular, custom colour, None, background 50 percent, position TV default"
    )
    assert got["titles"] == ["Why it plays directly"] * 2 + ["Why transcoding?"] * 3
    assert got["langs"] == [["en", "fre"], ["en", "de", "it"], []]


def test_switch_kinds_captions_keys_and_error_kinds(page: Page, server: LiveServer) -> None:
    page.goto(server.url + "#/login")
    got = mod(
        page,
        """
        const tracks = { available: [{ id: 's:1', kind: 'subtitle', needs_burn_in: false },
                                     { id: 's:2', kind: 'subtitle', needs_burn_in: true }],
                         audio_id: 'a:1', subtitle_id: 's:1' };
        const base = { plan: { plan: { mode: 'direct' } }, tracks,
                       settings: { subtitle_style: { position_percent: null } }, queue: {} };
        const k = (cmd, o = {}) => D.switchKind(cmd, { ...base, ...o });
        const style = (p) => ({ type: 'update_settings', subtitle_style: { position_percent: p } });
        const off = { tracks: { ...tracks, subtitle_id: null } };
        const burned = { tracks: { ...tracks, subtitle_id: 's:2' } };
        const key = (key, shiftKey = false) => K.shortcut({ key, shiftKey }, null);
        return {
          kinds: [k({ type: 'select_audio', track_id: 'a:2' }),
                  k({ type: 'select_audio', track_id: 'a:2' }, { plan: null }),
                  k({ type: 'select_subtitle', track_id: null }),
                  k({ type: 'select_subtitle', track_id: 's:2' }),
                  k({ type: 'select_subtitle', track_id: 's:1' }, burned),
                  k({ type: 'set_subtitle_delay', delay_ms: 100 }),
                  k({ type: 'set_subtitle_delay', delay_ms: 100 }, off),
                  k(style(40)), k(style(null)), k(style(40), off), k(style(40), burned),
                  k({ type: 'update_settings', resume_on_play: true })],
          captions: [['position', true, tracks], ['audio', true, tracks], [null, false, tracks],
                     [null, true, off.tracks], [null, true, burned.tracks], [null, true, tracks]]
                    .map((a) => T.positionCaption(...a)),
          keys: [key('s'), key('S', true), key('a'), key('A', true)],
          errors: ['nothing_loaded', 'audio_track_invalid', 'subtitle_track_invalid',
                   'subtitle_unsupported', 'media_not_found', 'language_invalid']
                  .map((code) => D.errorView({ code, message: 'm' }).kind),
        };""",
    )
    assert got["kinds"] == [
        "audio",
        None,
        None,
        "subtitles",
        "subtitles",
        "delay",
        None,
        "position",
        None,
        None,
        None,
        None,
    ]
    assert got["captions"] == [
        "Moving subtitles...",
        "Wait until the video has loaded.",
        "Saved for all files. You see it on the TV the next time subtitles play.",
        "Applies the next time subtitles play.",
        "This track is burned into the video and keeps its own place."
        " Other tracks use this setting.",
        "Changing the position reloads the video at the same point.",
    ]
    assert got["keys"] == [None] * 4  # S / A not mapped (coordinator, M7.15: phones first)
    assert got["errors"] == ["toast"] * 4 + ["banner"] * 2


# ---- Tracks sheet (M7.15.1) --------------------------------------------------------------------


def test_track_buttons_names_dot_and_disabled_rules(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")  # Peek -> Expanded: the secondary row shows
    subs, audio = page.locator("#p-subtitles"), page.locator("#p-audio")
    expect(subs).to_have_attribute("aria-label", "Subtitles, English")
    expect(audio).to_have_attribute("aria-label", "Audio, English 5.1")
    expect(subs.locator(".player__changed")).to_be_hidden()
    server.core.emit(e.TracksChanged(dataclasses.replace(TRACKS, audio_id="a:2", subtitle_id=None)))
    expect(audio).to_have_attribute("aria-label", "Audio, French 2.0 (changed)")
    expect(audio.locator(".player__changed")).to_be_attached()
    expect(audio.locator(".player__changed")).not_to_have_attribute("hidden", "")
    expect(subs).to_have_attribute("aria-label", "Subtitles, Off")
    server.core.emit(
        e.DevicesChanged(dataclasses.replace(server.core.state.devices, selected=None))
    )
    expect(subs).to_be_disabled()
    expect(subs).to_have_attribute("title", "Choose a device first")


def test_sheet_lists_tracks_and_sends_choices(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-audio")
    sheet = page.locator("#tracks-sheet")
    expect(sheet).to_be_visible()
    expect(page.locator("#tracks-sheet-title")).to_have_text("Audio and subtitles")
    audio = sheet.get_by_role("radiogroup", name="Audio track").get_by_role("radio")
    expect(audio).to_have_count(2)
    expect(audio.nth(0)).to_have_attribute("aria-checked", "true")
    expect(audio.nth(1)).to_contain_text("French - Commentary - 2.0 AAC")
    subs = sheet.get_by_role("radiogroup", name="Subtitles").get_by_role("radio")
    expect(subs).to_have_count(4)  # Off + 3
    expect(subs.nth(0)).to_have_text("Off")
    expect(subs.nth(2)).to_contain_text("Burned into the video, restarts playback")
    expect(subs.nth(3)).to_contain_text("Unknown language - ASS (External file)")
    # arrows move focus only (each choice can reload)
    audio.nth(0).focus()
    page.keyboard.press("ArrowDown")
    expect(audio.nth(1)).to_be_focused()
    nothing_sent(server)
    page.keyboard.press("Enter")
    assert sent(server, c.SelectAudio) == [c.SelectAudio("a:2")]
    server.core.sent.clear()
    audio.nth(0).click()  # the chosen one: nothing to do
    subs.nth(0).click()
    assert sent(server, c.SelectSubtitle) == [c.SelectSubtitle(None)]


def test_switching_state_disables_reloads_and_ends(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-audio")
    radios = page.locator("#tracks-sheet [role=radio]")
    radios.nth(1).click()
    sent(server, c.SelectAudio)
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(page.locator("#player-status")).to_have_text("Switching audio...")
    expect(page.locator("#tracks-sheet .sheet__meta")).to_have_text("Switching audio...")
    expect(radios.nth(0)).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#delay-input")).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#style-position")).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#style-size")).not_to_have_attribute("aria-disabled", "true")  # live
    expect(page.locator("#tracks-sheet .tracks__caption[role=status]")).to_have_text(
        "Wait until the video has loaded."
    )
    expect(page.locator("#seek")).to_have_attribute("data-switching", "")
    server.core.sent.clear()
    radios.nth(0).click()
    nothing_sent(server)
    server.core.emit(e.StateChanged(e.PlayerState.PLAYING))
    expect(page.locator("#player-status")).to_have_text("4:21 / 12:14")
    expect(page.locator("#tracks-sheet .sheet__meta")).to_have_text("")
    expect(radios.nth(0)).not_to_have_attribute("aria-disabled", "true")


def test_burn_in_subtitle_switch_shows_switching_subtitles(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    page.locator("#tracks-sheet [role=radio]", has_text="German").click()
    assert sent(server, c.SelectSubtitle) == [c.SelectSubtitle("s:4")]
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(page.locator("#player-status")).to_have_text("Switching subtitles...")


def test_delay_steps_debounce_and_typed_value(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    plus = page.get_by_role("button", name="Delay +0.1 s")
    for _ in range(3):
        plus.click()
    expect(page.locator("#delay-input")).to_have_value("+0.3 s")
    time.sleep(0.2)
    assert not [x for x in server.core.sent if isinstance(x, c.SetSubtitleDelay)]  # 400 ms
    assert only(server, c.SetSubtitleDelay) == [c.SetSubtitleDelay(300)]
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(page.locator("#player-status")).to_have_text("Applying delay...")
    server.core.emit(e.StateChanged(e.PlayerState.PLAYING))
    server.core.emit(e.TracksChanged(dataclasses.replace(TRACKS, subtitle_delay_ms=300)))
    server.core.sent.clear()
    page.fill("#delay-input", "-1,5")
    page.press("#delay-input", "Enter")
    assert only(server, c.SetSubtitleDelay) == [c.SetSubtitleDelay(-1500)]
    server.core.sent.clear()
    page.fill("#delay-input", "soon")
    page.press("#delay-input", "Enter")
    expect(page.locator("#delay-input")).to_have_value("-1.5 s")
    page.get_by_role("button", name="Reset").click()
    assert only(server, c.SetSubtitleDelay) == [c.SetSubtitleDelay(0)]
    # subtitles off: the row is off with its caption
    server.core.emit(e.TracksChanged(dataclasses.replace(TRACKS, subtitle_id=None)))
    expect(page.locator("#delay-input")).to_have_attribute("aria-disabled", "true")
    expect(page.get_by_text("Turn subtitles on to adjust the delay").first).to_be_visible()


def test_closing_the_sheet_sends_a_pending_delay_at_once(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    page.get_by_role("button", name="Delay +1 s").click()
    page.keyboard.press("Escape")
    expect(page.locator("#tracks-sheet")).to_be_hidden()
    assert sent(server, c.SetSubtitleDelay, timeout=0.3) == [c.SetSubtitleDelay(1000)]


def test_style_form_sends_the_whole_style(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    page.select_option("#style-font", "SERIF")
    page.locator("#style-size").fill("150")
    page.get_by_role("button", name="Yellow").click()
    got = only(server, c.UpdateSettings, wait_s=0.5)
    assert got[-1] == c.UpdateSettings(
        subtitle_style=SubtitleStyle(
            font_scale=1.5, foreground_color="#FFFF00FF", font_family="SERIF"
        )
    )
    expect(page.get_by_role("button", name="Yellow")).to_have_attribute("aria-pressed", "true")
    preview = page.locator(".style-preview")
    expect(preview).to_have_attribute("data-family", "SERIF")
    expect(preview).to_have_attribute(
        "aria-label",
        "Subtitle preview: Serif, Regular, yellow, Outline, background 0 percent,"
        " position TV default",
    )
    # opacity 0: the background swatch is off with its reason
    expect(page.locator("#style-bg")).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#style-bg")).to_have_attribute("title", "Raise the opacity to show a box")
    page.locator("#style-bg-opacity").fill("50")
    expect(page.locator("#style-bg")).not_to_have_attribute("aria-disabled", "true")


def test_core_echo_does_not_overwrite_a_pending_change(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    page.locator("#style-size").fill("200")
    server.core.emit(e.SettingsChanged(Settings(subtitle_style=SubtitleStyle(font_scale=0.5))))
    expect(page.locator("#style-size")).to_have_value("200")
    got = only(server, c.UpdateSettings)
    assert got[-1].subtitle_style.font_scale == 2.0


def test_position_change_reloads_with_moving_subtitles(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    expect(page.locator("#style-height")).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#style-height")).to_have_attribute(
        "title", "Choose Custom height to set the height"
    )
    page.select_option("#style-position", "custom")
    expect(page.locator("#style-height")).to_have_value("80")
    time.sleep(0.4)
    assert not [x for x in server.core.sent if isinstance(x, c.UpdateSettings)]  # 700 ms
    got = only(server, c.UpdateSettings)
    assert got[-1].subtitle_style.position_percent == 80
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(page.locator("#player-status")).to_have_text("Moving subtitles...")
    expect(page.locator("#tracks-sheet .tracks__caption[role=status]")).to_have_text(
        "Moving subtitles..."
    )


def test_add_subtitle_file_from_the_sheet(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    with page.expect_file_chooser() as chooser:
        page.get_by_role("button", name="Add subtitle file...").click()
    chooser.value.set_files(
        {
            "name": "extra.srt",
            "mimeType": "application/x-subrip",
            "buffer": b"1\n00:00:01,000 --> 00:00:02,000\nHi\n",
        }
    )
    (cmd,) = sent(server, c.AddExternalSubtitle)
    assert cmd.item_id == "i1" and cmd.path.name == "extra.srt"
    expect(page.locator(".toast").last).to_have_text("Added subtitle file to Tears of Steel")


def test_lg_tracks_panel_is_non_modal(page: Page, server: LiveServer) -> None:
    page.set_viewport_size({"width": 1280, "height": 800})
    start(page, server)
    page.click("#p-subtitles")
    sheet = page.locator("#tracks-sheet")
    expect(sheet).to_be_visible()
    assert page.evaluate("document.getElementById('tracks-sheet').matches(':modal')") is False
    page.click("#p-next")  # the page stays usable
    sent(server, c.Next)
    page.locator("#tracks-sheet-title").focus()
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()


# ---- Why transcoding, Settings, error toasts (M7.15.2) -----------------------------------------


def test_why_transcoding_from_the_menu(page: Page, server: LiveServer) -> None:
    start(page, server, snap(plan=REMUX))
    page.click("#more-btn")
    page.get_by_role("menuitem", name="Why transcoding?").click()
    sheet = page.locator("#plan-sheet")
    expect(sheet).to_be_visible()
    expect(page.locator("#plan-sheet-title")).to_have_text("Why it plays directly")
    expect(sheet).to_contain_text("The file is repackaged for the device. No quality is lost.")
    expect(sheet.locator(".plan__reasons li")).to_have_text(
        ["The container is not supported by the device."]
    )
    sheet.locator("summary").click()
    expect(sheet.locator(".plan__facts li")).to_have_text(
        ["Container: mp4", "Video: unchanged", "Audio: unchanged"]
    )
    expect(sheet.locator(".plan__command")).to_have_text(REMUX.command or "")
    copy = sheet.get_by_role("button", name="Copy ffmpeg command")
    copy.click()  # plain http: selects the text
    expect(copy).to_have_text("Press and hold to copy")
    # a new plan re-renders the open sheet
    server.core.emit(
        e.PlanChanged(
            e.PlanInfo(plan=PlayPlan(PlayMode.VIDEO_TRANSCODE, "mp4", 0, 1, video_codec="h264"))
        )
    )
    expect(page.locator("#plan-sheet-title")).to_have_text("Why transcoding?")
    expect(sheet.locator(".plan__reasons li")).to_have_text(["No conversion is needed."])
    expect(sheet.get_by_text("No ffmpeg process for this file.")).to_be_visible()
    page.keyboard.press("Escape")
    server.core.emit(e.PlanChanged(None))
    page.click("#more-btn")
    expect(page.get_by_role("menuitem", name="Why transcoding?")).to_be_hidden()


def test_why_transcoding_from_the_row_badge_and_sheet(page: Page, server: LiveServer) -> None:
    start(page, server, snap(plan=REMUX))
    current = page.locator("#view-playlist .row[data-current]")
    badge = current.get_by_role("button", name="Mode: Remux, why?")
    badge.click()
    expect(page.locator("#plan-sheet")).to_be_visible()
    page.keyboard.press("Escape")
    expect(badge).to_be_focused()
    other = page.locator("#view-playlist .row").nth(1)
    expect(other.locator(".badge")).to_have_attribute("aria-hidden", "true")
    current.locator(".row__more").click()
    page.locator("#row-sheet").get_by_role("button", name="Why transcoding?").click()
    expect(page.locator("#plan-sheet")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#row-sheet")).to_be_visible()  # it stays under the plan sheet
    page.keyboard.press("Escape")
    other.locator(".row__more").click()
    expect(page.locator("#row-sheet").get_by_role("button", name="Why transcoding?")).to_be_hidden()


def test_settings_view_fields_send_one_change_each(page: Page, server: LiveServer) -> None:
    start(page, server, route="#/settings")
    view = page.locator("#view-settings")
    expect(view.get_by_role("heading", name="Settings", level=2)).to_be_visible()
    view.get_by_role("switch", name="Resume where I stopped").click()
    assert sent(server, c.UpdateSettings) == [c.UpdateSettings(resume_on_play=False)]
    server.core.sent.clear()
    view.get_by_label("Video quality").select_option("quality")
    assert sent(server, c.UpdateSettings) == [c.UpdateSettings(video_quality="quality")]
    server.core.sent.clear()
    view.get_by_label("When the app quits").select_option("leave_playing")
    assert sent(server, c.UpdateSettings) == [c.UpdateSettings(on_quit="leave_playing")]
    server.core.sent.clear()
    field = view.get_by_label("Preferred audio languages")
    field.fill("en, fre")
    field.press("Enter")
    assert sent(server, c.UpdateSettings) == [c.UpdateSettings(audio_languages=("en", "fre"))]
    expect(view).to_contain_text("Other settings are in the desktop app.")
    for hidden in ("ffmpeg", "Temporary", "PIN", "port"):
        expect(view).not_to_contain_text(hidden)
    expect(view.locator("#set-about")).to_contain_text(f"Version {__version__} · MIT")
    expect(view.locator("#set-remote .settings__roots")).to_contain_text("No library folders")


def test_settings_field_error_from_the_server(page: Page, server: LiveServer) -> None:
    start(page, server, route="#/settings")
    field = page.get_by_label("Preferred subtitle languages")
    field.fill("klingon!!")
    field.press("Enter")
    error = page.locator("#set-subtitle_languages-error")
    expect(error).to_have_text(user_text("language_invalid"))
    expect(field).to_have_attribute("aria-invalid", "true")
    nothing_sent(server)
    field.fill("en")
    field.press("Enter")
    expect(error).to_have_text("")
    expect(field).not_to_have_attribute("aria-invalid", "true")


def test_settings_theme_style_and_sign_out(page: Page, server: LiveServer) -> None:
    start(page, server, route="#/settings")
    view = page.locator("#view-settings")
    view.get_by_role("radio", name="Dark").check()
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    nothing_sent(server)  # client only, never Settings.theme
    view.get_by_role("button", name="Subtitle style...").click()
    expect(page.locator("#tracks-sheet")).to_be_visible()
    page.keyboard.press("Escape")
    view.get_by_role("button", name="Sign out").click()
    expect(page.locator("#login")).to_be_visible()


def test_settings_tabs_from_md(page: Page, server: LiveServer) -> None:
    page.set_viewport_size({"width": 768, "height": 1024})
    start(page, server, route="#/settings")
    tabs = page.locator("#view-settings").get_by_role("tab")
    expect(tabs).to_have_count(4)
    expect(tabs).to_have_text(["Playback", "Appearance", "Remote session", "About"])
    expect(page.locator("#set-appearance")).to_be_hidden()
    expect(page.locator("#set-remote")).to_be_hidden()
    expect(page.locator("#set-about")).to_be_hidden()
    tabs.nth(0).focus()
    page.keyboard.press("ArrowRight")
    expect(tabs.nth(1)).to_have_attribute("aria-selected", "true")
    expect(tabs.nth(1)).to_be_focused()
    expect(page.locator("#set-appearance")).to_be_visible()
    expect(page.locator("#set-playback")).to_be_hidden()
    page.keyboard.press("End")
    expect(tabs.nth(3)).to_have_attribute("aria-selected", "true")
    expect(tabs.nth(3)).to_be_focused()
    expect(page.locator("#set-about")).to_be_visible()
    expect(page.locator("#set-about")).to_contain_text(f"Version {__version__} · MIT")
    page.keyboard.press("ArrowRight")  # wraps back to Playback
    expect(tabs.nth(0)).to_have_attribute("aria-selected", "true")
    expect(tabs.nth(0)).to_be_focused()
    expect(page.locator("#set-playback")).to_be_visible()
    page.keyboard.press("ArrowLeft")  # wraps to About
    expect(tabs.nth(3)).to_have_attribute("aria-selected", "true")
    expect(tabs.nth(3)).to_be_focused()
    page.keyboard.press("ArrowLeft")
    expect(tabs.nth(2)).to_have_attribute("aria-selected", "true")
    expect(tabs.nth(2)).to_be_focused()
    expect(page.locator("#set-remote")).to_be_visible()
    page.keyboard.press("Home")
    expect(tabs.nth(0)).to_have_attribute("aria-selected", "true")
    expect(tabs.nth(0)).to_be_focused()


def test_settings_remote_session_and_about_cards(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    movies = tmp_path / "Movies"
    shorts = tmp_path / "Short films"
    movies.mkdir()
    shorts.mkdir()
    page.set_viewport_size({"width": 390, "height": 800})
    start(
        page,
        server,
        snap(settings=Settings(web_roots=(str(movies), str(shorts)))),
        route="#/settings",
    )
    view = page.locator("#view-settings")
    chips = view.locator(".settings__index .settings__chip")
    expect(chips).to_have_text(["Playback", "Appearance", "Remote session", "About"])
    expect(view.locator(".settings__index")).not_to_have_attribute("role", "tablist")
    assert view.locator(".settings__section").evaluate_all("(ns) => ns.map((n) => n.id)") == [
        "set-playback",
        "set-appearance",
        "set-remote",
        "set-about",
    ]
    # Remote session: Library folders label, vertical list with folder icons, Sign out below left
    remote = page.locator("#set-remote")
    expect(remote.get_by_role("heading", name="Remote session", level=3)).to_be_visible()
    expect(remote).to_contain_text("Library folders")
    items = remote.locator(".settings__root")
    expect(items).to_have_text(["Movies", "Short films"])
    assert items.locator("svg use").evaluate_all(
        "(ns) => ns.map((n) => n.getAttribute('href'))"
    ) == [
        "/static/icons.svg#i-folder",
        "/static/icons.svg#i-folder",
    ]
    sign_out = remote.get_by_role("button", name="Sign out")
    expect(sign_out).to_be_visible()
    remote_box = remote.bounding_box()
    list_box = remote.locator(".settings__roots").bounding_box()
    sign_box = sign_out.bounding_box()
    assert remote_box and list_box and sign_box
    assert sign_box["y"] > list_box["y"] + list_box["height"]
    assert abs(sign_box["x"] - list_box["x"]) < 2.0

    # About card: icon, app name, shared description, version + MIT, GitHub external link
    about = page.locator("#set-about")
    expect(about.get_by_role("heading", name="About", level=3)).to_be_visible()
    img = about.locator("img.settings__about-icon")
    expect(img).to_have_attribute("src", "/static/icons/app-192.png")
    expect(img).to_have_attribute("alt", "")
    assert img.evaluate("(i) => i.complete && i.naturalWidth > 0")
    expect(about.locator(".settings__about-name")).to_have_text("ChromecastPlaylist")
    expect(about.locator(".settings__about-desc")).to_have_text(
        "Cast local videos to a Chromecast with playlists, subtitles, and resume."
    )
    expect(about.locator(".settings__about-version")).to_have_text(f"Version {__version__} · MIT")
    link = about.get_by_role("link", name="View on GitHub ↗")
    expect(link).to_have_attribute("href", "https://github.com/catalinst87/ChromecastPlaylist")
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noopener noreferrer")

    # Phone chip navigation and bottom scroll clearance above the mobile player sheet
    chips.nth(3).click()
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    player_box = page.locator("#player").bounding_box()
    about_box = about.bounding_box()
    footer_box = view.locator(".settings__footer").bounding_box()
    assert player_box and about_box and footer_box
    assert about_box["y"] + about_box["height"] < player_box["y"]
    assert footer_box["y"] + footer_box["height"] <= player_box["y"]

    # Narrow phone width: no horizontal overflow and link stays inside the card
    page.set_viewport_size({"width": 320, "height": 740})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    narrow_about = about.bounding_box()
    narrow_link = link.bounding_box()
    assert narrow_about and narrow_link
    assert narrow_link["x"] >= narrow_about["x"]
    assert narrow_link["x"] + narrow_link["width"] <= narrow_about["x"] + narrow_about["width"] + 1


def test_settings_about_static_content_survives_unavailable_version(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    folder = tmp_path / "Series"
    folder.mkdir()
    page.route("**/api/settings", lambda route: route.abort("failed"))
    start(page, server, snap(settings=Settings(web_roots=(str(folder),))), route="#/settings")
    about = page.locator("#set-about")
    expect(about.locator(".settings__about-name")).to_have_text("ChromecastPlaylist")
    expect(about.locator(".settings__about-desc")).to_have_text(
        "Cast local videos to a Chromecast with playlists, subtitles, and resume."
    )
    expect(about.locator(".settings__about-version")).to_have_text("MIT")
    expect(about.get_by_role("link", name="View on GitHub ↗")).to_be_visible()
    expect(page.locator("#set-remote .settings__root")).to_have_text(["Series"])
    # Also when GET /api/settings answers 200 without a version field
    page.unroute("**/api/settings")
    page.route(
        "**/api/settings",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"settings": {}, "editable": []}'
        ),
    )
    page.goto(server.url + "#/")
    page.goto(server.url + "#/settings")
    expect(about.locator(".settings__about-version")).to_have_text("MIT")
    expect(about.locator(".settings__about-name")).to_have_text("ChromecastPlaylist")


def test_settings_about_themes_light_dark_system(page: Page, server: LiveServer) -> None:
    page.set_viewport_size({"width": 390, "height": 800})
    start(page, server, route="#/settings")
    view = page.locator("#view-settings")
    for mode, scheme in (
        ("Light", "light"),
        ("Dark", "dark"),
        ("System", "light"),
        ("System", "dark"),
    ):
        page.emulate_media(color_scheme=scheme)  # type: ignore[arg-type]
        view.get_by_role("radio", name=mode).check()
        expect(page.locator("#set-about")).to_be_visible()
        expect(page.locator("#set-remote")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_settings_width_transitions_across_700px(page: Page, server: LiveServer) -> None:
    page.set_viewport_size({"width": 390, "height": 800})
    start(page, server, route="#/settings")
    page.locator("#set-tab-about").click()
    for width, height in (
        (390, 800),
        (699, 800),
        (700, 800),
        (1280, 800),
        (699, 700),
        (360, 740),
        (320, 740),
    ):
        page.set_viewport_size({"width": width, "height": height})
        is_tabs = width >= 700
        if is_tabs:
            expect(page.locator(".settings__index")).to_have_attribute("role", "tablist")
            expect(page.locator("#set-about")).to_be_visible()
            expect(page.locator("#set-about")).to_have_attribute("role", "tabpanel")
            expect(page.locator("#set-about")).to_have_attribute("aria-labelledby", "set-tab-about")
            expect(page.locator("#set-remote")).to_be_hidden()
        else:
            expect(page.locator(".settings__index")).not_to_have_attribute("role", "tablist")
            for sid in ("#set-playback", "#set-appearance", "#set-remote", "#set-about"):
                sec = page.locator(sid)
                expect(sec).to_be_visible()
                expect(sec).not_to_have_attribute("role", "tabpanel")
                expect(sec).to_have_attribute("aria-labelledby", f"{sid[1:]}-h")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), width


def test_settings_about_and_remote_xss_long_names_and_200_zoom(
    page: Page, server: LiveServer
) -> None:
    xss_name = "<img src=x onerror=window.__xss=1>"
    long_name = "SuperLongUnbreakableLibraryFolderNameWithoutSpaces_0123456789"
    long_version = "9.99.999-rc.1+build.unbreakableSHA256_0123456789abcdef"
    page.route(
        "**/api/browse",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=(
                f'{{"roots": [{{"id": "0", "name": "{xss_name}"}}, '
                f'{{"id": "1", "name": "{long_name}"}}]}}'
            ),
        ),
    )
    page.route(
        "**/api/settings",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=f'{{"settings": {{}}, "editable": [], "version": "{long_version}"}}',
        ),
    )
    page.set_viewport_size({"width": 320, "height": 740})
    start(page, server, route="#/settings")
    expect(page.locator("#set-remote .settings__root-name")).to_have_text([xss_name, long_name])
    expect(page.locator(".settings__about-version")).to_have_text(f"Version {long_version} · MIT")
    assert page.evaluate("window.__xss ?? null") is None
    assert page.locator("#set-remote .settings__roots img").count() == 0
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    # 200% text scaling at 360px phone width: no overflow, icon capped at 64px, link & version inside card
    page.set_viewport_size({"width": 360, "height": 740})
    page.evaluate("document.documentElement.style.fontSize = '200%'")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    icon_box = page.locator(".settings__about-icon").bounding_box()
    about_box = page.locator("#set-about").bounding_box()
    version_box = page.locator(".settings__about-version").bounding_box()
    link_box = page.locator(".settings__about-link").bounding_box()
    assert icon_box and about_box and version_box and link_box
    assert icon_box["width"] <= 64.5
    assert version_box["x"] + version_box["width"] <= about_box["x"] + about_box["width"] + 1
    assert link_box["height"] >= 43.5
    assert link_box["x"] >= about_box["x"]
    assert link_box["x"] + link_box["width"] <= about_box["x"] + about_box["width"] + 1


def test_settings_facts_partial_failures_and_edge_versions(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    folder = tmp_path / "Clips"
    folder.mkdir()
    start(page, server, snap(settings=Settings(web_roots=(str(folder),))), route="#/settings")
    about_ver = page.locator(".settings__about-version")
    expect(about_ver).to_have_text(f"Version {__version__} · MIT")

    def fulfill_json(payload: str) -> Any:
        return lambda route: route.fulfill(
            status=200, content_type="application/json", body=payload
        )

    for body in (
        '{"settings": {}, "editable": [], "version": ""}',
        '{"settings": {}, "editable": [], "version": "   \\t "}',
        '{"settings": {}, "editable": [], "version": null}',
        '{"settings": {}, "editable": [], "version": 42}',
    ):
        page.unroute("**/api/settings")
        page.route("**/api/settings", fulfill_json(body))
        page.goto(server.url + "#/")
        page.goto(server.url + "#/settings")
        expect(about_ver).to_have_text("MIT")
        expect(page.locator("#set-remote .settings__root-name")).to_have_text(["Clips"])

    # Browse failure does not block live version in About, and empty fallback renders cleanly
    page.unroute("**/api/settings")
    page.route("**/api/browse", lambda route: route.abort("failed"))
    page.goto(server.url + "#/settings")
    page.reload()
    expect(page.locator("#view-settings")).to_be_visible()
    expect(about_ver).to_have_text(f"Version {__version__} · MIT")
    expect(page.locator("#set-remote .settings__roots")).to_have_text("No library folders")

    # Offline mode keeps Sign out and View on GitHub enabled
    server.core.refuse = True
    server.close_sockets(1011)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    expect(page.locator("#set-remote .settings__signout")).not_to_have_attribute(
        "aria-disabled", "true"
    )
    expect(page.locator("#set-about .settings__about-link")).not_to_have_attribute(
        "aria-disabled", "true"
    )


def test_settings_about_contrast_themes_and_local_assets(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    folder = tmp_path / "Movies"
    folder.mkdir()
    reqs: list[str] = []
    page.on("request", lambda req: reqs.append(req.url))
    page.set_viewport_size({"width": 768, "height": 1024})
    start(page, server, snap(settings=Settings(web_roots=(str(folder),))), route="#/settings")
    external = [
        u
        for u in reqs
        if not u.startswith(server.url)
        and not u.startswith("ws://127.0.0.1")
        and not u.startswith("ws://localhost")
    ]
    assert external == [], external

    for mode, scheme, contrast, glass in (
        ("Light", "light", "no-preference", None),
        ("Dark", "dark", "no-preference", None),
        ("System", "light", "no-preference", None),
        ("System", "dark", "no-preference", None),
        ("Light", "light", "more", None),
        ("Dark", "dark", "more", None),
        ("Light", "light", "no-preference", "off"),
        ("Dark", "dark", "no-preference", "off"),
    ):
        page.emulate_media(
            color_scheme=scheme,
            contrast=contrast,
            reduced_motion="reduce",  # type: ignore[arg-type]
        )
        page.locator("#set-tab-appearance").click()
        page.locator("#view-settings").get_by_role("radio", name=mode).check()
        if glass:
            page.evaluate("document.documentElement.dataset.glass = 'off'")
        else:
            page.evaluate("delete document.documentElement.dataset.glass")
        for tab_id in ("#set-tab-remote", "#set-tab-about"):
            page.locator(tab_id).click()
            assert page.evaluate(RULES_JS) == [], (mode, scheme, contrast, glass, tab_id)
            assert page.evaluate(CONTRAST_JS) == [], (mode, scheme, contrast, glass, tab_id)
        if contrast == "more":
            glow = page.evaluate(
                "getComputedStyle(document.documentElement).getPropertyValue('--glow').trim()"
            )
            assert glow == "transparent"


def test_settings_mobile_keyboard_focus_clears_player(
    page: Page, server: LiveServer, tmp_path: Path
) -> None:
    movies = tmp_path / "Movies"
    shorts = tmp_path / "Short films"
    movies.mkdir()
    shorts.mkdir()
    page.set_viewport_size({"width": 360, "height": 740})
    start(
        page,
        server,
        snap(settings=Settings(web_roots=(str(movies), str(shorts)))),
        route="#/settings",
    )
    active_info_js = """() => {
        const el = document.activeElement;
        if (!el) return null;
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return {
            inSettings: Boolean(el.closest('#view-settings')),
            id: el.id || '',
            text: (el.textContent || el.getAttribute('aria-label') || '').trim(),
            top: r.top,
            bottom: r.bottom,
            outlineStyle: s.outlineStyle,
            outlineWidth: parseFloat(s.outlineWidth),
        };
    }"""
    for width, detent in ((360, "peek"), (360, "mini"), (320, "peek")):
        page.set_viewport_size({"width": width, "height": 740})
        page.evaluate(f"document.querySelector('#player').dataset.detent = '{detent}'")
        page.wait_for_timeout(150)
        header_box = page.locator(".app-header").bounding_box()
        player_box = page.locator("#player").bounding_box()
        assert header_box is not None and player_box is not None
        header_bottom = header_box["y"] + header_box["height"]

        page.evaluate("window.scrollTo(0, 0)")
        page.locator("#view-settings .settings__chip").first.focus()
        seen_labels: dict[str, dict[str, Any]] = {}
        visited_count = 0
        for _ in range(40):
            page.keyboard.press("Tab")
            info = page.evaluate(active_info_js)
            if not info or not info["inSettings"]:
                break
            visited_count += 1
            assert info["outlineStyle"] != "none" and info["outlineWidth"] > 0, (
                width,
                detent,
                info,
            )
            assert info["bottom"] <= player_box["y"] + 1, (
                f"{info['text'] or info['id']} obscured by {detent} player at {width}px: "
                f"bottom={info['bottom']:.1f} > player.y={player_box['y']:.1f}"
            )
            assert info["top"] >= header_bottom - 1, (
                f"{info['text'] or info['id']} obscured by header at {width}px: "
                f"top={info['top']:.1f} < header.bottom={header_bottom:.1f}"
            )
            for label in ("Sign out", "View on GitHub ↗"):
                if label in info["text"]:
                    seen_labels[label] = info
        assert visited_count >= 10, (width, detent, visited_count)
        assert set(seen_labels) == {"Sign out", "View on GitHub ↗"}, (width, detent, seen_labels)

        # Shift+Tab back up to the top of Settings: controls must clear both header and player
        for _ in range(visited_count):
            page.keyboard.press("Shift+Tab")
            info = page.evaluate(active_info_js)
            if not info or not info["inSettings"]:
                break
            assert info["bottom"] <= player_box["y"] + 1, (
                f"Shift+Tab {info['text'] or info['id']} obscured by {detent} player at {width}px: "
                f"bottom={info['bottom']:.1f} > player.y={player_box['y']:.1f}"
            )
            assert info["top"] >= header_bottom - 1, (
                f"Shift+Tab {info['text'] or info['id']} obscured by header at {width}px: "
                f"top={info['top']:.1f} < header.bottom={header_bottom:.1f}"
            )


def test_settings_offline_controls_are_off(page: Page, server: LiveServer) -> None:
    start(page, server, route="#/settings")
    switch = page.get_by_role("switch", name="Resume where I stopped")
    expect(switch).to_be_checked()
    server.core.refuse = True  # no reconnect
    server.close_sockets(1011)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    expect(switch).to_have_attribute("aria-disabled", "true")
    switch.click(force=True)  # aria-disabled stays focusable and clickable
    expect(switch).to_be_checked()
    assert not [x for x in server.core.sent if isinstance(x, c.UpdateSettings)]


def test_track_errors_are_toasts_until_dismissed(page: Page, server: LiveServer) -> None:
    start(page, server)
    server.core.emit(e.ErrorOccurred("subtitle_track_invalid"))
    toast = page.locator(".toast--error")
    expect(toast).to_have_text(user_text("subtitle_track_invalid"))
    expect(toast).to_have_attribute("role", "alert")
    expect(page.locator("#banner-slot .app-banner")).to_have_count(0)
    page.wait_for_timeout(4300)  # longer than an info toast
    expect(toast).to_be_visible()
    server.core.emit(e.ErrorOccurred("audio_track_invalid"))
    expect(toast).to_have_count(1)  # the newer one replaces it
    expect(toast).to_have_text(user_text("audio_track_invalid"))
    toast.get_by_role("button", name="Dismiss").click()
    expect(toast).to_have_count(0)


# ==== merged from test_web_tracks_browser_tester.py ==============================
# M7.15 tester: delay parser, switching ends, offline, toasts, layout.


def test_parse_delay_table(page: Page, server: LiveServer) -> None:
    start(page, server)
    texts = [
        "1,5",
        "+.5",
        "-600.05",
        "9999",
        "1e3",
        "0x10",
        "",
        "   ",
        " 2 s ",
        "-.5",
        "1.25",
        "--1",
        "1 2",
    ]
    got = mod(page, f"return {texts!r}.map((t) => T.parseDelay(t));")
    assert got == [1500, 500, -600000, 600000, None, None, None, None, 2000, -500, 1300, None, None]


def test_switching_ends_on_error_frame_item_change_and_timeout(
    page: Page, server: LiveServer
) -> None:
    start(page, server)
    got = mod(
        page,
        """
        const snap = {queue: {current_item_id: 'i1'}, state: 'loading'};
        let sw = {kind: 'audio', item: 'i1', since: 0, active: false};
        const out = {started: true};
        sw = D.nextSwitching(sw, snap, null, 1);
        out.active = sw.active;
        out.error = D.nextSwitching(sw, snap, {type: 'error'}, 2);
        out.item = D.nextSwitching(sw, {...snap, queue: {current_item_id: 'i2'}}, null, 2);
        out.timeout = D.nextSwitching(sw, snap, null, 20001);
        out.still = D.nextSwitching(sw, snap, null, 19999) !== null;
        return out;
        """,
    )
    assert got["started"] and got["active"] and got["still"]
    assert got["error"] is None and got["item"] is None and got["timeout"] is None


def test_switching_blocks_every_reload_control_but_not_live_style(
    page: Page, server: LiveServer
) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    page.locator("#tracks-sheet [role=radio]", has_text="German").click()
    sent(server, c.SelectSubtitle)
    server.core.emit(e.StateChanged(e.PlayerState.LOADING))
    expect(page.locator("#player-status")).to_have_text("Switching subtitles...")
    server.core.sent.clear()
    for name in ("Delay +0.1 s", "Delay -1 s"):
        page.get_by_role("button", name=name).click(force=True)
    page.locator("#delay-input").focus()  # real typing (fill() bypasses beforeinput)
    page.keyboard.press("Control+a")
    page.keyboard.type("2")
    page.keyboard.press("Enter")
    page.locator("#style-position").click(force=True)
    for radio in page.locator("#tracks-sheet [role=radio]").all():
        radio.click(force=True)
    assert server.core.sent == [], server.core.sent
    # an error frame ends it: controls work again
    server.core.emit(e.ErrorOccurred("subtitle_track_invalid"))
    expect(page.locator("#player-status")).not_to_have_text("Switching subtitles...")


def test_odd_track_titles_render_as_text(page: Page, server: LiveServer) -> None:
    odd = '<img src=x onerror="window.__xss=1">"\'& ' + "x" * 300
    tracks = dataclasses.replace(
        TRACKS,
        available=(
            *TRACKS.available,
            e.Track(id="a:9", kind=e.TrackKind.AUDIO, codec="aac", language="zz", title=odd),
        ),
    )
    start(page, server, snap(tracks=tracks))
    page.click("#player-handle")
    page.click("#p-audio")
    expect(page.locator("#tracks-sheet [role=radio]")).to_have_count(7)
    assert page.evaluate("window.__xss") is None
    assert page.locator("#tracks-sheet img").count() == 0
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_offline_sheet_controls_snap_back_and_send_nothing(page: Page, server: LiveServer) -> None:
    start(page, server)
    page.click("#player-handle")
    page.click("#p-subtitles")
    server.core.refuse = True
    server.close_sockets(1011)
    expect(page.locator("#shell")).to_have_attribute("data-link", "offline")
    server.core.sent.clear()
    page.locator("#tracks-sheet [role=radio]").nth(1).click(force=True)
    page.get_by_role("button", name="Delay +1 s").click(force=True)
    page.fill("#delay-input", "3", force=True)
    for sel in ("#style-size", "#style-position"):
        loc = page.locator(sel)
        expect(loc).to_have_attribute("aria-disabled", "true")
    before = page.locator("#style-size").input_value()
    page.locator("#style-size").evaluate(
        "(n) => { n.value = n.max; n.dispatchEvent(new Event('input', {bubbles: true})); }"
    )
    page.keyboard.press("Escape")
    nothing_sent(server, 1.0)
    assert before is not None


def test_other_codes_still_go_to_the_banner(page: Page, server: LiveServer) -> None:
    start(page, server)
    server.core.emit(e.ErrorOccurred("nothing_loaded"))
    expect(page.locator(".toast--error")).to_have_text(user_text("nothing_loaded"))
    server.core.emit(e.ErrorOccurred("cast_taken_over"))
    expect(page.locator("#banner-slot .app-banner")).to_have_count(1)


def test_lg_panel_keys_reach_the_page_and_esc_is_scoped(page: Page, server: LiveServer) -> None:
    page.set_viewport_size({"width": 1280, "height": 800})
    start(page, server)
    page.click("#p-subtitles")
    expect(page.locator("#tracks-sheet")).to_be_visible()
    page.locator("#p-next").focus()
    page.keyboard.press("n")
    sent(server, c.Next)
    # S and A stay unmapped (user decision 2026-11-22)
    server.core.sent.clear()
    page.locator("body").click(position={"x": 5, "y": 5})
    for key in ("s", "S", "a", "A"):
        page.keyboard.press(key)
    nothing_sent(server)
    expect(page.locator("#tracks-sheet")).to_be_visible()
    # resize below lg while open must not leave a broken page
    page.set_viewport_size({"width": 700, "height": 800})
    page.wait_for_timeout(200)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.locator("#tracks-sheet-title").focus()
    page.keyboard.press("Escape")
    expect(page.locator("#tracks-sheet")).to_be_hidden()


def test_theme_survives_reload(page: Page, server: LiveServer) -> None:
    start(page, server, route="#/settings")
    page.locator("#view-settings").get_by_role("radio", name="Dark").check()
    page.reload()
    expect(page.locator("#shell")).to_be_visible()
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"


@pytest.mark.parametrize("size", [(360, 740), (768, 1024), (1280, 800)])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_layout_no_overflow_and_targets(
    page: Page, server: LiveServer, size: tuple[int, int], scheme: str
) -> None:
    page.emulate_media(color_scheme=scheme)  # type: ignore[arg-type]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    start(page, server)
    if page.locator("#player-handle").is_visible():
        page.click("#player-handle")
    page.click("#p-subtitles")
    sheet = page.locator("#tracks-sheet")
    expect(sheet).to_be_visible()
    small = sheet.locator("button:visible, [role=radio]:visible").evaluate_all(
        "(ns) => ns.filter(n => { const r = n.getBoundingClientRect(); return r.height < 43.5 && !n.matches('.swatch-btn'); }).map(n => n.textContent.trim() + ':' + n.getBoundingClientRect().height)"
    )
    assert small == [], small
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.keyboard.press("Escape")
    page.goto(page.url.split("#")[0] + "#/settings")
    expect(page.locator("#view-settings")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    small = (
        page.locator("#view-settings")
        .locator(
            "button:visible, a:visible, select:visible, input[type=text]:visible, label.settings__switch:visible, label.settings__radio:visible"
        )
        .evaluate_all(
            "(ns) => ns.filter(n => n.getBoundingClientRect().height < 43.5).map(n => (n.getAttribute('aria-label')||n.textContent||n.id).trim() + ':' + n.getBoundingClientRect().height)"
        )
    )
    assert small == [], small
    about_tab = page.locator("#set-tab-about")
    if about_tab.get_attribute("role") == "tab":
        about_tab.click()
        expect(page.locator("#set-about")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        small_about = (
            page.locator("#set-about")
            .locator("button:visible, a:visible")
            .evaluate_all(
                "(ns) => ns.filter(n => n.getBoundingClientRect().height < 43.5).map(n => n.textContent.trim() + ':' + n.getBoundingClientRect().height)"
            )
        )
        assert small_about == [], small_about


def test_route_change_right_after_a_sheet_closes_is_kept(page: Page, server: LiveServer) -> None:
    # BF5: the close handler's history.back() lands after a route change made at once and undid it
    start(page, server)
    if page.locator("#player-handle").is_visible():
        page.click("#player-handle")
    page.click("#p-subtitles")
    expect(page.locator("#tracks-sheet")).to_be_visible()
    # Navigate in the same task as the sheet's close handler, so before its history step lands
    page.evaluate(
        """() => {
            const d = document.getElementById('tracks-sheet');
            d.addEventListener('close', () => { location.hash = '#/settings'; }, { once: true });
            d.close();
        }"""
    )
    expect(page.locator("#view-settings")).to_be_visible()
    expect(page.locator("#tracks-sheet")).to_be_hidden()
    assert page.evaluate("location.hash") == "#/settings"
    page.go_back()  # one Back returns to the view under the sheet, no stale sheet entry between
    expect(page.locator("#view-playlist")).to_be_visible()
    assert page.evaluate("[location.hash, history.state]") == ["#/", None]


@pytest.mark.parametrize(
    ("dialog", "opener"),
    [
        ("device-sheet", "#device-card"),
        ("keys-sheet", "?"),
        ("power-confirm-dialog", "#power-now-btn"),
    ],
)
def test_route_change_right_after_other_sheets_close_is_kept(
    page: Page, server: LiveServer, dialog: str, opener: str
) -> None:
    # BF5: the devices, keys and power-confirm close handlers share dom.leaveSheetEntry
    page.set_viewport_size({"width": 360, "height": 740})  # the device list is a sheet below lg
    power = e.PowerState(
        can_shutdown=True, shutdown_after_current=False, countdown_remaining_s=None
    )
    start(page, server, dataclasses.replace(snap(), power=power))
    if opener == "?":
        page.evaluate("document.activeElement?.blur()")
        page.keyboard.press("?")
    else:
        if opener == "#power-now-btn":
            page.click("#power-btn")
        page.click(opener)
    expect(page.locator(f"#{dialog}")).to_be_visible()
    page.evaluate(
        """(id) => {
            const d = document.getElementById(id);
            d.addEventListener('close', () => { location.hash = '#/settings'; }, { once: true });
            d.close();
        }""",
        dialog,
    )
    expect(page.locator("#view-settings")).to_be_visible()
    expect(page.locator(f"#{dialog}")).to_be_hidden()
    page.wait_for_function("location.hash === '#/settings' && history.state === null")
    page.go_back()
    expect(page.locator("#view-playlist")).to_be_visible()
    assert page.evaluate("[location.hash, history.state]") == ["#/", None]
