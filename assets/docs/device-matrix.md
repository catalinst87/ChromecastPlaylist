# Device matrix

Which test clips play on which Cast device. One row per device export made with the profile
export tool (M9.6): `chromecastplaylist profile-device --device NAME`, or Tools > Profile this
device... in the desktop app. The tool prints the row for this table after the run
(`device_profile.matrix_row`); paste it below. The columns are the clip ids of
`core/device_profile.py` (`CLIPS`), in that order; a test checks that this header matches them.

Cells:

- `yes`: the device reported PLAYING and the person watching confirmed picture and sound.
- `no`: the device rejected the clip (load failure, error 104, IDLE/ERROR), or it played and the
  person said it did not look or sound right.
- `plays?`: PLAYING at protocol level, not confirmed by a person (the protocol alone proves
  nothing: Gen1 reported PLAYING for 1080p60 and 10-bit clips that were unusable).
- `no start`: the device never reached PLAYING within the load timeout.
- `-`: not run (the ffmpeg build lacked the encoder, or the clip was not part of that test).

Only `yes` and `no` change a capability profile when the export is loaded (see
`docs/decisions.md`, M9.6). Never add an IP address, device name or path to this file.

## Matrix

| Model | Firmware | App | Base | h264_high_1080p30 | h264_main_720p30 | h264_baseline_720p30 | h264_high_1080p60 | h264_high10_720p30 | hevc_main_1080p30 | hevc_main10_1080p30 | vp9_p0_1080p30 | vp9_p2_1080p30 | aac_51 | ac3_51 | eac3_51 | opus_stereo | mkv_h264_aac | vtt_subtitle |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Chromecast (Gen1, spike M0) | 1.36.157768 | spike | gen1_2 | yes | - | - | no | no | no | - | no | - | - | yes | - | - | yes | yes |

## Notes per row

- **Chromecast (Gen1, spike M0)**: not made with the export tool. Taken from the M0 spike on
  2026-11-15 (`docs/spikes/m0-cast-findings.md`, sections 4 and 8), with similar but not
  identical clips: 1080p60 H.264 stutters, 10-bit H.264 is garbled, HEVC Main and VP9 (WebM with
  Opus) are rejected with error 104 (VP9 at protocol level only), AC-3 5.1 plays (downmixed by
  the TV), Matroska with H.264 and AAC plays, a WebVTT track in the LOAD shows. Device
  verification with the export tool is pending.
