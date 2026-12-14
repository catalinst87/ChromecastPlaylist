# Test fixtures

Synthetic media for the tests. **No media is committed.** Only the ffprobe JSON in
`tests/fixtures/ffprobe/` (and this file) is in git; the media itself is generated into
`tests/media/` (git-ignored) with `ffmpeg -f lavfi` sources.

```
uv run python scripts/make_fixtures.py            # build everything missing (about 15 s)
uv run python scripts/make_fixtures.py --list     # show the matrix and what the local ffmpeg can build
uv run python scripts/make_fixtures.py --only pgs h264 --force
uv run python scripts/snapshot_ffprobe.py         # (re)write tests/fixtures/ffprobe/<name>.json
```

Every clip is 10 s (`--duration` changes it), 24 fps, test pattern (`testsrc2`) plus a
440 Hz sine. Video fixtures are 640x360; audio, container and subtitle fixtures are 320x180.
Files are written to `<name>.partial.<ext>` first and renamed on success, so an interrupted
run never leaves a half file. Existing files are kept unless `--force` is given.

## Skipping and gaps

The script asks `ffmpeg -encoders` first. A fixture whose encoder is missing is reported as
`[unavailable] <name>: local ffmpeg has no encoder: <name>` and skipped; the script still
exits 0 (exit 1 only means a buildable fixture failed). AV1 uses the first of `libsvtav1`,
`libaom-av1`, `librav1e` that exists. If a fixture is skipped on your machine, its committed
JSON is still there, so JSON-based tests keep working; tests that need the media must skip
when the file is absent.

Known gaps and quirks (ffmpeg 6.1.1 on Ubuntu 24.04, where everything below was built):

- **PGS**: ffmpeg has a `sup` muxer and demuxer but no PGS *encoder*. `src/en.sup` is
  written by hand in `make_fixtures.py` (`pgs_stream`): five 128x24 solid rectangles, shown
  for 1.5 s each, with one RLE object per display set. ffmpeg demuxes it as
  `hdmv_pgs_subtitle`. It is a structurally valid stream, not readable text; it exists to
  exercise "bitmap subtitle, needs burn-in" logic. It starts with an empty display set at
  t=0 because ffmpeg shifts an input by its first timestamp. Not verified on a player or
  Chromecast.
- **DTS**: encoded with the experimental `dca` encoder (`-strict -2`); ffprobe reports
  `dts`, profile `DTS`. Real-world DTS-HD MA / DTS:X are not covered.
- **HDR10**: the stream JSON carries `color_transfer=smpte2084`, `color_primaries=bt2020`,
  `color_space=bt2020nc`. The mastering-display and MaxCLL metadata are in-band HEVC SEI
  messages, visible to ffprobe only with `-show_frames` (not in the committed JSON).
  No Dolby Vision fixture (no encoder).
- **MPEG-2** is a program stream (`.mpg`, ffprobe format `mpeg`); the transport-stream case
  is `container_ts.ts` (H.264).
- **Interlaced** is H.264 High (level 2.2, as ffprobe reports it), top-field-first
  (`field_order=tt`) via the `interlace` filter and `-flags +ilme+ildct`.
- **Levels**: the H.264 level is a flag written to the SPS (`-level:v`); the 640x360 content
  does not need level 5.1. The `High`/`Main` *profile* is real; the bitrate is unconstrained.
- **Channel layouts**: AC-3, E-AC-3 and DTS 5.1 report `5.1(side)`; AAC, FLAC and Opus 5.1
  report `5.1`. MP3 has no 5.1 variant (the codec cannot carry it).
- **Not covered**: Dolby Atmos, TrueHD, 4K/8K, VFR, chapters, attachments (fonts), 3D,
  multiple video streams, audio-only files, files with a cover-art stream.
- **Windows** is advisory: the script uses only `pathlib` and argument lists and should run
  anywhere ffmpeg does, but it has not been run there.

## Matrix

### Video codecs (M0.2.1)

| File | What it is |
|---|---|
| `video_h264_8bit_l40.mp4` | H.264 High 8-bit yuv420p, level 4.0, AAC stereo |
| `video_h264_8bit_l41.mp4` | H.264 High 8-bit yuv420p, level 4.1, AAC stereo |
| `video_h264_8bit_l42.mp4` | H.264 High 8-bit yuv420p, level 4.2, AAC stereo |
| `video_h264_8bit_l51.mp4` | H.264 High 8-bit yuv420p, level 5.1, AAC stereo |
| `video_h264_10bit.mp4` | H.264 High 10 (10-bit yuv420p10le), AAC stereo |
| `video_hevc_8bit.mp4` | HEVC Main 8-bit, hvc1 tag, AAC stereo |
| `video_hevc_10bit.mp4` | HEVC Main 10 (yuv420p10le), hvc1 tag, AAC stereo |
| `video_vp9.webm` | VP9 profile 0, Opus stereo, WebM |
| `video_av1.mp4` | AV1 8-bit (libsvtav1), AAC stereo |
| `video_mpeg2.mpg` | MPEG-2 video main profile, MP2 audio, MPEG program stream |
| `video_h264_interlaced.mp4` | H.264 interlaced, top field first (tt), AAC stereo |
| `video_hdr10.mkv` | HEVC Main 10, BT.2020 / SMPTE ST 2084 (PQ), mastering display + MaxCLL |

### Audio codecs and layouts (M0.2.2)

| File | What it is |
|---|---|
| `audio_aac_stereo.mp4` | aac stereo (stereo) with a small H.264 video |
| `audio_aac_mono.mp4` | aac mono (mono) with a small H.264 video |
| `audio_aac_51.mp4` | aac 51 (5.1) with a small H.264 video |
| `audio_ac3_stereo.mkv` | ac3 stereo (stereo) with a small H.264 video |
| `audio_ac3_51.mkv` | ac3 51 (5.1) with a small H.264 video |
| `audio_eac3_stereo.mkv` | eac3 stereo (stereo) with a small H.264 video |
| `audio_eac3_51.mkv` | eac3 51 (5.1) with a small H.264 video |
| `audio_dts_stereo.mkv` | dts stereo (stereo) with a small H.264 video |
| `audio_dts_51.mkv` | dts 51 (5.1) with a small H.264 video |
| `audio_truehd_51.mkv` | truehd 51 (5.1) with a small H.264 video |
| `audio_flac_stereo.mkv` | flac stereo (stereo) with a small H.264 video |
| `audio_flac_mono.mkv` | flac mono (mono) with a small H.264 video |
| `audio_flac_51.mkv` | flac 51 (5.1) with a small H.264 video |
| `audio_opus_stereo.mkv` | opus stereo (stereo) with a small H.264 video |
| `audio_opus_mono.mkv` | opus mono (mono) with a small H.264 video |
| `audio_opus_51.mkv` | opus 51 (5.1) with a small H.264 video |
| `audio_mp3_stereo.mp4` | mp3 stereo (stereo) with a small H.264 video |
| `audio_mp3_mono.mp4` | mp3 mono (mono) with a small H.264 video |
| `audio_two_lang.mkv` | Matroska, H.264 + AAC stereo (eng, default, stream 1) + Opus stereo (fre, not default, volume 0.25, stream 2); M2.7 audio switching |

### Containers (M0.2.3)

| File | What it is |
|---|---|
| `container_mp4_faststart.mp4` | MP4 with moov before mdat (-movflags +faststart) |
| `container_mp4_moov_end.mp4` | MP4 with moov after mdat (ffmpeg default; not streamable until fully read) |
| `container_mkv.mkv` | Matroska, H.264 + AAC |
| `container_mkv_mp3.mkv` | Matroska, H.264 + MP3 |
| `container_avi.avi` | AVI, H.264 + MP3 |
| `container_webm.webm` | WebM, VP8 + Vorbis |
| `container_ts.ts` | MPEG-TS, H.264 + AAC |

### Subtitles (M0.2.4)

| File | What it is |
|---|---|
| `sub_srt.mkv` | One embedded SRT track (subrip), eng |
| `sub_ass.mkv` | One embedded ASS track, eng |
| `sub_mov_text.mp4` | One embedded mov_text track (tx3g), eng |
| `sub_pgs.mkv` | One embedded PGS (hdmv_pgs_subtitle) bitmap track, eng |
| `sub_multi_lang.mkv` | Three SRT tracks: eng (default), fre, spa |
| `sub_forced.mkv` | eng full (default), eng forced, fre full; forced flag on track 1 |
| `sub_mixed_text_bitmap.mkv` | SRT (eng) + ASS (eng) + PGS (eng) tracks |
| `ext_sub.mp4` | Video with external subtitles next to it (ext_sub*.srt) |
| `ext_sub.srt` | External SRT (en) paired with ext_sub.mp4 |
| `ext_sub.en.srt` | External SRT (en) paired with ext_sub.mp4 |
| `ext_sub.fr.srt` | External SRT (fr) paired with ext_sub.mp4 |
| `ext_sub.es.forced.srt` | External SRT (es) paired with ext_sub.mp4 |
| `subs/charset_utf8.srt` | External SRT in utf-8 (fr, newline '\n') |
| `subs/charset_utf8-bom.srt` | External SRT in utf-8-sig (fr, newline '\n') |
| `subs/charset_utf8-crlf.srt` | External SRT in utf-8 (es, newline '\r\n') |
| `subs/charset_utf16le-bom.srt` | External SRT in utf-16 (fr, newline '\r\n') |
| `subs/charset_utf16be-bom.srt` | External SRT in utf-16-be-bom (fr, newline '\r\n') |
| `subs/charset_cp1252.srt` | External SRT in cp1252 (fr, newline '\r\n') |
| `subs/charset_latin1.srt` | External SRT in iso8859-1 (es, newline '\n') |
| `subs/charset_iso8859-2.srt` | External SRT in iso8859-2 (pl, newline '\n') |
| `subs/charset_cp1250.srt` | External SRT in cp1250 (pl, newline '\r\n') |
| `subs/charset_cp1251.srt` | External SRT in cp1251 (ru, newline '\r\n') |
| `subs/charset_cp1253.srt` | External SRT in cp1253 (el, newline '\r\n') |
| `subs/charset_shift_jis.srt` | External SRT in shift_jis (ja, newline '\r\n') |
| `subs/charset_gbk.srt` | External SRT in gbk (zh, newline '\r\n') |
| `subs/charset_big5.srt` | External SRT in big5 (zh-tw, newline '\n') |
| `subs/charset_euc-kr.srt` | External SRT in euc-kr (ko, newline '\n') |
Subtitle details:

- `sub_*.mkv` / `sub_mov_text.mp4` carry the subtitle tracks with ISO 639-2 language tags
  (`eng`, `fre`, `spa`) and ASCII titles. In `sub_forced`, track 1 (eng) is the only one with
  the forced disposition; track 0 is default. Sources are in `tests/media/src/`.
- Cues run from 0.5 s to 9.5 s. Muxed mkv files report a duration of about 10.02 s (mkv
  rounds the last block); do not assert exact durations.
- `ext_sub.mp4` has no embedded subtitles; the `ext_sub*.srt` files next to it exercise
  external discovery: bare name, `.en`, `.fr`, and `.es.forced` (language plus forced tag).
- `subs/charset_*.srt` hold the same five cues re-encoded. `utf8*` and `utf16*` are Unicode
  (with and without BOM, LF and CRLF); the rest are legacy code pages. Language is chosen
  per code page (`fr`: cp1252, `pl`: iso8859-2/cp1250, `ru`: cp1251, `el`: cp1253,
  `ja`: shift_jis, `zh`: gbk, `zh-tw`: big5, `ko`: euc-kr). Every variant round-trips with
  its own codec (`bytes.decode(codec)` gives the original text), and that is what tests
  should use as ground truth.
- **Detector limitation (charset-normalizer 3.5.2).** The Unicode variants are detected
  exactly. Most legacy ones are detected as a superset or sibling that decodes the text
  correctly (`latin1` as `cp1252`, `shift_jis` as `cp932`, `gbk` as `gb18030`, `euc-kr` as
  `cp949`), but `charset_cp1252.srt` is detected as `cp1257` and decodes to mojibake
  (`première` becomes `premičre`). This is a property of statistical detection on short
  single-byte Western text, not a fixture defect, and it can change between detector
  versions. Consequence for M3.1.2: `core/subtitles` must not trust the detector alone for
  single-byte text; for example prefer `cp1252` when the detector returns a different
  single-byte Western/Baltic code page and the bytes decode as `cp1252`, or confirm with a
  language hint (the file's language suffix or the track language). Tests of the future
  charset logic should assert the decoded text, never the encoding name (project decision:
  charset detection is not trusted alone).

## Web stream fixtures (FT2.4)

| File | What it is |
|---|---|
| `webstream/main/v_high.m3u8` | Web stream main HLS 640x360 fMP4 variant |
| `webstream/main/v_low.m3u8` | Web stream main HLS 320x180 fMP4 variant |
| `webstream/main/master.m3u8` | Multi-variant HLS master (2 variants, 2 audio renditions, 1 subtitle) |
| `webstream/ad/stream.m3u8` | Ad decoy HLS 320x180 4 s fMP4 stream |
| `webstream/ad/master.m3u8` | Ad decoy HLS master |
| `webstream/drm/stream.m3u8` | DRM-protected HLS media playlist (SAMPLE-AES Widevine) |
| `webstream/drm/master.m3u8` | DRM-protected HLS master |
| `webstream/plain.mp4` | Plain MP4 (320x180 H.264 + AAC, faststart) |
| `webstream/preview.mp4` | Small preview decoy MP4 (160x90, 4 s) |
| `webstream/subs_en.vtt` | English WebVTT subtitle |
| `webstream/subs_fr.vtt` | French WebVTT subtitle |
| `webstream/subs_es.vtt` | Spanish WebVTT subtitle |
| `webstream/thumbs.vtt` | Thumbnail sprite VTT (`#xywh=`, must be skipped as subtitles) |
| `webstream/poster_portrait.png` | Synthetic portrait poster (200x300 PNG) |
| `webstream/poster_wide.png` | Synthetic wide poster (320x180 PNG) |
| `webstream/favicon.png` | Synthetic site favicon (32x32 PNG) |

## ffprobe JSON

`tests/fixtures/ffprobe/<name>.json` is the output of
`ffprobe -v error -print_format json -show_format -show_streams -show_chapters -- <file>`
for each media file, with two edits so the diff is the same on every machine:
`format.filename` is reduced to the base name and `encoder`, `software` and `creation_time`
tags (which carry tool versions and dates) are removed. File names are the fixture name
without the extension. `tests/test_snapshot_ffprobe.py` checks that every media fixture has one, that
none is stale, that no path leaks, and that the codec, profile, level, pixel format, channel
count, field order, container and subtitle flags match the matrix above.

When the fixture definitions change: run `make_fixtures.py --force`, then
`snapshot_ffprobe.py`, then `git diff tests/fixtures/ffprobe` and check the changes are
intended. A different ffmpeg version can change sizes, bit rates and `start_time` values.
