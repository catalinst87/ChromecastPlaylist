#!/usr/bin/env python3
"""Generate the synthetic test media in ``tests/media/`` (git-ignored).

Everything is produced with ``ffmpeg -f lavfi`` sources or written by this script, so the
repository never stores media. Only the ffprobe JSON of each file is committed
(``scripts/snapshot_ffprobe.py`` -> ``tests/fixtures/ffprobe/``).

Usage:
  make_fixtures.py                 build everything that is missing
  make_fixtures.py --list          show the matrix and whether the local ffmpeg can build it
  make_fixtures.py --only h264 pgs build only fixtures whose name contains one of the words
  make_fixtures.py --force         rebuild existing files
  make_fixtures.py --out DIR       output directory (default: tests/media)
  make_fixtures.py --duration 2    clip length in seconds (default 10)

A fixture whose encoder is missing from the local ffmpeg is skipped with a clear message and
the script still exits 0. Exit code 1 means a fixture the build *can* make failed.
The matrix is documented in ``tests/fixtures/README.md``.
"""

from __future__ import annotations

import argparse
import re
import shutil
import struct
import subprocess
import sys
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "tests" / "media"
DEFAULT_DURATION = 10
SOURCES_DIR = "src"  # sub-directory of the output dir holding subtitle sources
SUBS_DIR = "subs"  # sub-directory holding the charset variants of external subtitles
FFMPEG_TIMEOUT_S = 300
EXIT_INTERRUPTED = 130  # conventional exit code for SIGINT (128 + 2)

# Output types that `snapshot_ffprobe.py` probes (top-level files only).
MEDIA_SUFFIXES = frozenset({".mp4", ".mkv", ".avi", ".webm", ".ts", ".mpg"})


# --------------------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Fixture:
    """One file to produce.

    ``kind == "ffmpeg"``: ``input_args`` and ``output_args`` are placed around ``-i`` sources;
    ``needs`` lists encoder names that must exist in the local ffmpeg.
    ``kind == "write"``: ``writer(path)`` creates the file in Python (no ffmpeg).
    ``depends`` are fixture names (relative to the output dir) that must exist first.
    """

    name: str  # path relative to the output dir, with extension
    group: str  # video | audio | container | subtitle | support
    description: str
    kind: str = "ffmpeg"
    input_args: tuple[str, ...] = ()
    output_args: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    depends: tuple[str, ...] = ()
    writer: Callable[[Path], None] | None = field(default=None, compare=False)

    @property
    def probe(self) -> bool:
        """True when this file is a media file that gets an ffprobe snapshot."""
        return "/" not in self.name and Path(self.name).suffix in MEDIA_SUFFIXES


# --------------------------------------------------------------------------------------
# lavfi sources
# --------------------------------------------------------------------------------------

_LAYOUT_PAN = {
    "mono": "mono|c0=c0",
    "stereo": "stereo|FL=c0|FR=c0",
    "5.1": "5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0",
}


def video_source(duration: float, *, size: str = "640x360", rate: int = 24) -> tuple[str, ...]:
    return ("-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={duration}")


def audio_source(duration: float, layout: str = "stereo") -> tuple[str, ...]:
    """A 440 Hz sine up/down-mixed to ``layout`` (mono, stereo or 5.1) with ``pan``."""
    pan = _LAYOUT_PAN[layout]
    return (
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration},pan={pan}",
    )


def _h264(level: str | None, pix_fmt: str = "yuv420p", profile: str = "high") -> tuple[str, ...]:
    args = ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", profile]
    if level:
        args += ["-level:v", level]
    args += ["-pix_fmt", pix_fmt, "-g", "48"]
    return tuple(args)


_AAC = ("-c:a", "aac", "-b:a", "128k")
_FASTSTART = ("-movflags", "+faststart")

_HDR10_X265 = (
    "hdr10=1:hdr10-opt=1:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:"
    "colormatrix=bt2020nc:"
    "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):"
    "max-cll=1000,400:log-level=error"
)


# --------------------------------------------------------------------------------------
# Subtitle texts and writers
# --------------------------------------------------------------------------------------

# language tag -> (ISO 639-2 code, display name, cues)
CUES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "en": (
        "eng",
        "English",
        (
            "Hello there. This is the first line.",
            "Where are you going so late at night?",
            "I have already had dinner at the hotel.",
            "Nobody knows what happens next.",
            "The end of the test clip.",
        ),
    ),
    "fr": (
        "fre",
        "Francais",
        (
            "Bonjour à tous. Voici la première ligne.",
            "Où êtes-vous allé si tard dans la soirée ?",
            "J'ai déjà dîné à l'hôtel, merci beaucoup.",
            "Personne ne sait ce qui arrivera ensuite.",
            "Fin de l'extrait de test, à bientôt !",
        ),
    ),
    "es": (
        "spa",
        "Espanol",
        (
            "Hola a todos. Esta es la primera línea.",
            "¿Adónde vas tan tarde por la noche?",
            "Ya cené en el hotel, muchas gracias.",
            "Nadie sabe lo que pasará después.",
            "Fin del clip de prueba, ¡hasta pronto!",
        ),
    ),
    "pl": (
        "pol",
        "Polski",
        (
            "Dzień dobry wszystkim. To jest pierwsza linia.",
            "Dokąd idziesz tak późno w nocy?",
            "Zjadłem już kolację w hotelu, dziękuję bardzo.",
            "Nikt nie wie, co stanie się dalej.",
            "Koniec klipu testowego, do zobaczenia!",
        ),
    ),
    "ru": (
        "rus",
        "Russkij",
        (
            "Всем привет. Это первая строка.",
            "Куда вы идёте так поздно ночью?",
            "Я уже поужинал в гостинице, большое спасибо.",
            "Никто не знает, что будет дальше.",
            "Конец тестового ролика, до встречи!",
        ),
    ),
    "el": (
        "gre",
        "Ellinika",
        (
            "Γεια σας. Αυτή είναι η πρώτη γραμμή.",
            "Πού πηγαίνετε τόσο αργά τη νύχτα;",
            "Έχω ήδη φάει βραδινό στο ξενοδοχείο.",
            "Κανείς δεν ξέρει τι θα συμβεί μετά.",
            "Τέλος του δοκιμαστικού βίντεο, τα λέμε!",
        ),
    ),
    "ja": (
        "jpn",
        "Nihongo",
        (
            "皆さん、こんにちは。これは最初の行です。",
            "こんな夜遅くにどこへ行くのですか？",
            "ホテルでもう夕食を済ませました。",
            "次に何が起こるか誰にも分かりません。",
            "テストクリップはこれで終わりです。",
        ),
    ),
    "zh": (
        "chi",
        "Zhongwen",
        (
            "大家好，这是第一行字幕。",
            "这么晚了你要去哪里？",
            "我已经在酒店吃过晚饭了，谢谢。",
            "没有人知道接下来会发生什么。",
            "测试片段到此结束，再见！",
        ),
    ),
    "zh-tw": (
        "chi",
        "Zhongwen (traditional)",
        (
            "大家好，這是第一行字幕。",
            "這麼晚了你要去哪裡？",
            "我已經在酒店吃過晚飯了，謝謝。",
            "沒有人知道接下來會發生什麼。",
            "測試片段到此結束，再見！",
        ),
    ),
    "ko": (
        "kor",
        "Hangugeo",
        (
            "여러분 안녕하세요. 첫 번째 줄입니다.",
            "이렇게 늦은 밤에 어디 가세요?",
            "호텔에서 이미 저녁을 먹었습니다.",
            "다음에 무슨 일이 일어날지 아무도 모릅니다.",
            "테스트 클립의 끝입니다.",
        ),
    ),
}

# external charset variants: (file tag, python codec, language, newline)
CHARSET_VARIANTS: tuple[tuple[str, str, str, str], ...] = (
    ("utf8", "utf-8", "fr", "\n"),
    ("utf8-bom", "utf-8-sig", "fr", "\n"),
    ("utf8-crlf", "utf-8", "es", "\r\n"),
    ("utf16le-bom", "utf-16", "fr", "\r\n"),  # python "utf-16" writes BOM + little endian
    ("utf16be-bom", "utf-16-be-bom", "fr", "\r\n"),  # handled in encode_text
    ("cp1252", "cp1252", "fr", "\r\n"),
    ("latin1", "iso8859-1", "es", "\n"),
    ("iso8859-2", "iso8859-2", "pl", "\n"),
    ("cp1250", "cp1250", "pl", "\r\n"),
    ("cp1251", "cp1251", "ru", "\r\n"),
    ("cp1253", "cp1253", "el", "\r\n"),
    ("shift_jis", "shift_jis", "ja", "\r\n"),
    ("gbk", "gbk", "zh", "\r\n"),
    ("big5", "big5", "zh-tw", "\n"),
    ("euc-kr", "euc-kr", "ko", "\n"),
)

_CUE_START_S = (0.5, 2.0, 4.0, 6.0, 8.0)
_CUE_LEN_S = 1.5


def _timestamp(seconds: float, sep: str) -> str:
    ms = round(seconds * 1000)
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def srt_text(lang: str, newline: str = "\n") -> str:
    """A five-cue SRT in ``lang`` (a key of ``CUES``)."""
    cues = CUES[lang][2]
    blocks = []
    for i, (text, start) in enumerate(zip(cues, _CUE_START_S, strict=True), start=1):
        end = start + _CUE_LEN_S
        blocks.append(f"{i}\n{_timestamp(start, ',')} --> {_timestamp(end, ',')}\n{text}\n")
    return "\n".join(blocks).replace("\n", newline)


def ass_text(lang: str = "en") -> str:
    """A small ASS script with two styles, positioning and override tags."""
    cues = CUES[lang][2]
    lines = [
        "[Script Info]",
        "Title: ChromecastPlaylist fixture",
        "ScriptType: v4.00+",
        "PlayResX: 640",
        "PlayResY: 360",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,DejaVu Sans,24,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,"
        "100,100,0,0,1,2,1,2,10,10,20,1",
        "Style: Top,DejaVu Sans,20,&H0000FFFF,&H000000FF,&H00000000,&H64000000,-1,0,0,0,"
        "100,100,0,0,1,2,1,8,10,10,20,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for i, (text, start) in enumerate(zip(cues, _CUE_START_S, strict=True)):
        style = "Top" if i % 2 else "Default"
        body = r"{\i1}" + text + r"{\i0}\Nsecond line" if i == 0 else text
        lines.append(
            f"Dialogue: 0,{_timestamp(start, '.')[1:-1]},"
            f"{_timestamp(start + _CUE_LEN_S, '.')[1:-1]},{style},,0,0,0,,{body}"
        )
    return "\n".join(lines) + "\n"


def encode_text(text: str, codec: str) -> bytes:
    """Encode ``text`` with ``codec``; ``utf-16-be-bom`` means UTF-16 BE with a BOM."""
    if codec == "utf-16-be-bom":
        return b"\xfe\xff" + text.encode("utf-16-be")
    return text.encode(codec)


def _write_encoded_srt(lang: str, codec: str, newline: str) -> Callable[[Path], None]:
    """A writer that encodes the SRT only when it runs (so a bad codec fails one fixture)."""

    def write(path: Path) -> None:
        path.write_bytes(encode_text(srt_text(lang, newline), codec))

    return write


def _write_bytes(data: bytes) -> Callable[[Path], None]:
    def write(path: Path) -> None:
        path.write_bytes(data)

    return write


def vtt_text(lang: str) -> str:
    """A five-cue WebVTT in ``lang`` (a key of ``CUES``)."""
    cues = CUES[lang][2]
    blocks = ["WEBVTT", ""]
    for text, start in zip(cues, _CUE_START_S, strict=True):
        end = start + _CUE_LEN_S
        blocks.append(f"{_timestamp(start, '.')} --> {_timestamp(end, '.')}\n{text}\n")
    return "\n".join(blocks)


def thumbs_vtt_text() -> str:
    """A thumbnail-sprite WebVTT carrying ``#xywh=`` coordinates (must be skipped as subtitles)."""
    lines = ["WEBVTT", ""]
    for i in range(5):
        cue = f"00:00:{i * 2:02d}.000 --> 00:00:{i * 2 + 2:02d}.000"
        lines += [cue, "sprite.jpg#xywh=0,0,80,45", ""]
    return "\n".join(lines)


def png_bytes(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Minimal valid RGB PNG written with stdlib ``zlib`` (no Pillow needed)."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    row = b"\x00" + bytes(rgb) * width
    raw = zlib.compress(row * height, level=6)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


# --------------------------------------------------------------------------------------
# PGS (HDMV presentation graphic stream) writer
# --------------------------------------------------------------------------------------
# ffmpeg has no PGS encoder, so a minimal, valid .sup is written by hand: one solid
# rectangle per event, shown for 1.5 s, then cleared.

_PGS_W, _PGS_H = 128, 24
_PGS_X, _PGS_Y = 256, 280
_PGS_COLOR = 1  # palette entry used for the rectangle


def _pgs_segment(kind: int, pts_s: float, payload: bytes) -> bytes:
    pts = round(pts_s * 90_000)
    return b"PG" + struct.pack(">IIBH", pts, 0, kind, len(payload)) + payload


def _pgs_rle_rectangle(width: int, height: int, color: int) -> bytes:
    """RLE rows of ``width`` pixels of ``color``, each row ended by ``00 00``."""
    # `00 11LLLLLL LLLLLLLL CC`: a run of L pixels (14 bit) of colour CC.
    run = b"\x00" + bytes([0xC0 | (width >> 8), width & 0xFF, color])
    return (run + b"\x00\x00") * height


def pgs_stream(starts: Sequence[float] = _CUE_START_S, length: float = _CUE_LEN_S) -> bytes:
    """Bytes of a ``.sup`` file with one rectangle per entry in ``starts``."""
    out = bytearray()
    comp = 0
    # An empty display set at t=0: ffmpeg shifts a file's timestamps by its first pts, so a
    # stream that started at the first cue would be moved to 0.
    out += _pgs_segment(0x16, 0.0, struct.pack(">HHBHBBBB", 1280, 720, 0x10, comp, 0x80, 0, 0, 0))
    out += _pgs_segment(0x17, 0.0, struct.pack(">BBHHHH", 1, 0, _PGS_X, _PGS_Y, _PGS_W, _PGS_H))
    out += _pgs_segment(0x80, 0.0, b"")
    for start in starts:
        for pts, show in ((start, True), (start + length, False)):
            comp += 1
            # presentation composition: epoch start when showing, normal when clearing
            n_obj = 1 if show else 0
            pcs = struct.pack(
                ">HHBHBBBB", 1280, 720, 0x10, comp, 0x80 if show else 0x00, 0, 0, n_obj
            )
            if show:
                pcs += struct.pack(">HBBHH", 0, 0, 0, _PGS_X, _PGS_Y)
            out += _pgs_segment(0x16, pts, pcs)
            wds = struct.pack(">BBHHHH", 1, 0, _PGS_X, _PGS_Y, _PGS_W, _PGS_H)
            out += _pgs_segment(0x17, pts, wds)
            if show:
                # palette: entry 1 = white, opaque (Y Cr Cb A)
                pds = struct.pack(">BB", 0, 0) + struct.pack(
                    ">BBBBB", _PGS_COLOR, 235, 128, 128, 255
                )
                out += _pgs_segment(0x14, pts, pds)
                rle = _pgs_rle_rectangle(_PGS_W, _PGS_H, _PGS_COLOR)
                ods = struct.pack(">HBB", 0, 0, 0xC0)  # object id, version, first+last
                ods += struct.pack(">I", len(rle) + 4)[1:]  # 24-bit length incl. width+height
                ods += struct.pack(">HH", _PGS_W, _PGS_H) + rle
                out += _pgs_segment(0x15, pts, ods)
            out += _pgs_segment(0x80, pts, b"")
    return bytes(out)


def parse_pgs_segments(data: bytes) -> list[tuple[int, float, int]]:
    """Split a ``.sup`` into ``(segment type, pts seconds, payload size)``; for tests."""
    segments = []
    pos = 0
    while pos < len(data):
        if data[pos : pos + 2] != b"PG":
            raise ValueError(f"bad PGS magic at offset {pos}")
        pts, _dts, kind, size = struct.unpack(">IIBH", data[pos + 2 : pos + 13])
        segments.append((kind, pts / 90_000, size))
        pos += 13 + size
    if pos != len(data):
        raise ValueError("trailing bytes in PGS stream")
    return segments


# --------------------------------------------------------------------------------------
# The matrix
# --------------------------------------------------------------------------------------


def _video(
    name: str,
    description: str,
    codec_args: tuple[str, ...],
    needs: tuple[str, ...],
    *,
    container_args: tuple[str, ...] = _FASTSTART,
    audio: tuple[str, ...] = _AAC,
    input_extra: tuple[str, ...] = (),
) -> Fixture:
    return Fixture(
        name=name,
        group="video",
        description=description,
        output_args=(*input_extra, *codec_args, *audio, *container_args),
        needs=needs,
    )


def fixture_specs(encoders: frozenset[str] | None = None) -> list[Fixture]:
    """The full fixture matrix, in build order.

    ``encoders`` is the set of encoder names of the local ffmpeg; it only decides which AV1
    encoder is used. Pass ``None`` to get the default (libsvtav1).
    """
    av1 = next(
        (e for e in ("libsvtav1", "libaom-av1", "librav1e") if encoders and e in encoders),
        "libsvtav1",
    )
    av1_args: dict[str, tuple[str, ...]] = {
        "libsvtav1": ("-c:v", "libsvtav1", "-preset", "10", "-pix_fmt", "yuv420p"),
        "libaom-av1": (
            "-c:v",
            "libaom-av1",
            "-cpu-used",
            "8",
            "-crf",
            "40",
            "-b:v",
            "0",
            "-pix_fmt",
            "yuv420p",
        ),
        "librav1e": ("-c:v", "librav1e", "-speed", "10", "-pix_fmt", "yuv420p"),
    }

    specs: list[Fixture] = []

    # ---- video (M0.2.1) ----
    for level in ("4.0", "4.1", "4.2", "5.1"):
        specs.append(
            _video(
                f"video_h264_8bit_l{level.replace('.', '')}.mp4",
                f"H.264 High 8-bit yuv420p, level {level}, AAC stereo",
                _h264(level),
                ("libx264", "aac"),
            )
        )
    specs.append(
        _video(
            "video_h264_10bit.mp4",
            "H.264 High 10 (10-bit yuv420p10le), AAC stereo",
            _h264("4.1", "yuv420p10le", "high10"),
            ("libx264", "aac"),
        )
    )
    specs.append(
        _video(
            "video_hevc_8bit.mp4",
            "HEVC Main 8-bit, hvc1 tag, AAC stereo",
            (
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-tag:v",
                "hvc1",
                "-x265-params",
                "log-level=error:keyint=48",
            ),
            ("libx265", "aac"),
        )
    )
    specs.append(
        _video(
            "video_hevc_10bit.mp4",
            "HEVC Main 10 (yuv420p10le), hvc1 tag, AAC stereo",
            (
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p10le",
                "-tag:v",
                "hvc1",
                "-x265-params",
                "log-level=error:keyint=48",
            ),
            ("libx265", "aac"),
        )
    )
    specs.append(
        _video(
            "video_vp9.webm",
            "VP9 profile 0, Opus stereo, WebM",
            (
                "-c:v",
                "libvpx-vp9",
                "-deadline",
                "realtime",
                "-cpu-used",
                "8",
                "-b:v",
                "500k",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "48",
            ),
            ("libvpx-vp9", "libopus"),
            audio=("-c:a", "libopus", "-b:a", "96k"),
            container_args=(),
        )
    )
    specs.append(
        _video(
            "video_av1.mp4",
            f"AV1 8-bit ({av1}), AAC stereo",
            av1_args[av1],
            (av1, "aac"),
        )
    )
    specs.append(
        _video(
            "video_mpeg2.mpg",
            "MPEG-2 video main profile, MP2 audio, MPEG program stream",
            ("-c:v", "mpeg2video", "-b:v", "2M", "-pix_fmt", "yuv420p", "-g", "12"),
            ("mpeg2video", "mp2"),
            audio=("-c:a", "mp2", "-b:a", "192k"),
            container_args=("-f", "mpeg"),
        )
    )
    specs.append(
        _video(
            "video_h264_interlaced.mp4",
            "H.264 interlaced, top field first (tt), AAC stereo",
            (
                "-vf",
                "interlace=scan=tff",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-flags",
                "+ilme+ildct",
                "-x264opts",
                "tff=1:pic-struct=1",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "48",
            ),
            ("libx264", "aac"),
        )
    )
    specs.append(
        _video(
            "video_hdr10.mkv",
            "HEVC Main 10, BT.2020 / SMPTE ST 2084 (PQ), mastering display + MaxCLL",
            (
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p10le",
                "-color_primaries",
                "bt2020",
                "-color_trc",
                "smpte2084",
                "-colorspace",
                "bt2020nc",
                "-x265-params",
                _HDR10_X265,
            ),
            ("libx265", "aac"),
            container_args=(),
        )
    )

    # ---- audio (M0.2.2) ----
    audio_rows: tuple[tuple[str, str, str, tuple[str, ...], str, tuple[str, ...]], ...] = (
        # name part, layout, container, codec args, encoder, extra output args
        ("aac_stereo", "stereo", "mp4", ("-c:a", "aac", "-b:a", "128k"), "aac", ()),
        ("aac_mono", "mono", "mp4", ("-c:a", "aac", "-b:a", "64k"), "aac", ()),
        ("aac_51", "5.1", "mp4", ("-c:a", "aac", "-b:a", "384k"), "aac", ()),
        ("ac3_stereo", "stereo", "mkv", ("-c:a", "ac3", "-b:a", "192k"), "ac3", ()),
        ("ac3_51", "5.1", "mkv", ("-c:a", "ac3", "-b:a", "448k"), "ac3", ()),
        ("eac3_stereo", "stereo", "mkv", ("-c:a", "eac3", "-b:a", "192k"), "eac3", ()),
        ("eac3_51", "5.1", "mkv", ("-c:a", "eac3", "-b:a", "640k"), "eac3", ()),
        (
            "dts_stereo",
            "stereo",
            "mkv",
            ("-c:a", "dca", "-strict", "-2", "-b:a", "768k"),
            "dca",
            (),
        ),
        ("dts_51", "5.1", "mkv", ("-c:a", "dca", "-strict", "-2", "-b:a", "1536k"), "dca", ()),
        ("truehd_51", "5.1", "mkv", ("-c:a", "truehd", "-strict", "-2"), "truehd", ()),
        ("flac_stereo", "stereo", "mkv", ("-c:a", "flac"), "flac", ()),
        ("flac_mono", "mono", "mkv", ("-c:a", "flac"), "flac", ()),
        ("flac_51", "5.1", "mkv", ("-c:a", "flac"), "flac", ()),
        ("opus_stereo", "stereo", "mkv", ("-c:a", "libopus", "-b:a", "96k"), "libopus", ()),
        ("opus_mono", "mono", "mkv", ("-c:a", "libopus", "-b:a", "48k"), "libopus", ()),
        ("opus_51", "5.1", "mkv", ("-c:a", "libopus", "-b:a", "256k"), "libopus", ()),
        ("mp3_stereo", "stereo", "mp4", ("-c:a", "libmp3lame", "-b:a", "192k"), "libmp3lame", ()),
        ("mp3_mono", "mono", "mp4", ("-c:a", "libmp3lame", "-b:a", "96k"), "libmp3lame", ()),
    )
    for part, layout, container, codec_args, encoder, extra in audio_rows:
        specs.append(
            Fixture(
                name=f"audio_{part}.{container}",
                group="audio",
                description=f"{part.replace('_', ' ')} ({layout}) with a small H.264 video",
                input_args=(),
                output_args=(
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-pix_fmt",
                    "yuv420p",
                    *codec_args,
                    *extra,
                ),
                needs=("libx264", encoder),
            )
        )

    # ---- containers (M0.2.3) ----
    h264 = _h264("4.1")
    specs += [
        Fixture(
            "container_mp4_faststart.mp4",
            "container",
            "MP4 with moov before mdat (-movflags +faststart)",
            output_args=(*h264, *_AAC, "-movflags", "+faststart"),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "container_mp4_moov_end.mp4",
            "container",
            "MP4 with moov after mdat (ffmpeg default; not streamable until fully read)",
            output_args=(*h264, *_AAC),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "container_mkv.mkv",
            "container",
            "Matroska, H.264 + AAC",
            output_args=(*h264, *_AAC),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "container_mkv_mp3.mkv",
            "container",
            "Matroska, H.264 + MP3",
            output_args=(*h264, "-c:a", "libmp3lame", "-b:a", "128k"),
            needs=("libx264", "libmp3lame"),
        ),
        Fixture(
            "container_avi.avi",
            "container",
            "AVI, H.264 + MP3",
            output_args=(*h264, "-c:a", "libmp3lame", "-b:a", "128k"),
            needs=("libx264", "libmp3lame"),
        ),
        Fixture(
            "container_webm.webm",
            "container",
            "WebM, VP8 + Vorbis",
            output_args=(
                "-c:v",
                "libvpx",
                "-deadline",
                "realtime",
                "-cpu-used",
                "8",
                "-b:v",
                "500k",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "libvorbis",
            ),
            needs=("libvpx", "libvorbis"),
        ),
        Fixture(
            "container_ts.ts",
            "container",
            "MPEG-TS, H.264 + AAC",
            output_args=(*h264, *_AAC, "-f", "mpegts"),
            needs=("libx264", "aac"),
        ),
        # M2.7: two audio languages; the second one needs a re-encode (no Opus in MP4).
        Fixture(
            "audio_two_lang.mkv",
            "audio",
            "Matroska, H.264 + AAC stereo (eng, default) + Opus stereo (fre, quieter)",
            output_args=(
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-map",
                "1:a",
                *h264,
                "-c:a:0",
                "aac",
                "-b:a:0",
                "128k",
                "-c:a:1",
                "libopus",
                "-b:a:1",
                "96k",
                "-filter:a:1",
                "volume=0.25",
                "-metadata:s:a:0",
                "language=eng",
                "-metadata:s:a:1",
                "language=fre",
                "-disposition:a:0",
                "default",
                "-disposition:a:1",
                "0",
            ),
            needs=("libx264", "aac", "libopus"),
        ),
    ]

    # ---- subtitle sources (support files) ----
    src = SOURCES_DIR
    for lang in ("en", "fr", "es"):
        specs.append(
            Fixture(
                f"{src}/{lang}.srt",
                "support",
                f"SRT source, {lang}",
                kind="write",
                writer=_write_bytes(srt_text(lang).encode("utf-8")),
            )
        )
    specs.append(
        Fixture(
            f"{src}/en.ass",
            "support",
            "ASS source, English",
            kind="write",
            writer=_write_bytes(ass_text("en").encode("utf-8")),
        )
    )
    specs.append(
        Fixture(
            f"{src}/en.sup",
            "support",
            "Hand-written PGS stream (rectangles), see README",
            kind="write",
            writer=_write_bytes(pgs_stream()),
        )
    )

    # ---- embedded subtitles (M0.2.4) ----
    base_out = (*h264, *_AAC)

    def sub_fixture(
        name: str,
        description: str,
        subs: Sequence[tuple[str, str, Sequence[str]]],
        *,
        container_args: tuple[str, ...] = (),
        codec: str = "copy",
        needs: tuple[str, ...] = (),
    ) -> Fixture:
        """``subs`` are ``(source file, language tag, dispositions)``."""
        inputs: list[str] = []
        maps = ["-map", "0:v", "-map", "1:a"]
        meta: list[str] = []
        for i, (path, lang, dispositions) in enumerate(subs):
            inputs += ["-i", path]
            maps += ["-map", str(i + 2)]
            meta += [
                f"-metadata:s:s:{i}",
                f"language={CUES.get(lang, ('und', '', ()))[0]}",
                f"-metadata:s:s:{i}",
                f"title={CUES.get(lang, ('und', lang, ()))[1]}",
                f"-disposition:s:{i}",
                "+".join(dispositions) if dispositions else "0",
            ]
        return Fixture(
            name=name,
            group="subtitle",
            description=description,
            input_args=tuple(inputs),
            output_args=(*maps, *base_out, "-c:s", codec, *meta, *container_args),
            needs=("libx264", "aac", *needs),
            depends=tuple(path for path, _, _ in subs),
        )

    specs += [
        sub_fixture(
            "sub_srt.mkv",
            "One embedded SRT track (subrip), eng",
            [(f"{src}/en.srt", "en", ["default"])],
        ),
        sub_fixture(
            "sub_ass.mkv", "One embedded ASS track, eng", [(f"{src}/en.ass", "en", ["default"])]
        ),
        sub_fixture(
            "sub_mov_text.mp4",
            "One embedded mov_text track (tx3g), eng",
            [(f"{src}/en.srt", "en", ["default"])],
            codec="mov_text",
            container_args=("-movflags", "+faststart"),
        ),
        sub_fixture(
            "sub_pgs.mkv",
            "One embedded PGS (hdmv_pgs_subtitle) bitmap track, eng",
            [(f"{src}/en.sup", "en", ["default"])],
        ),
        sub_fixture(
            "sub_multi_lang.mkv",
            "Three SRT tracks: eng (default), fre, spa",
            [
                (f"{src}/en.srt", "en", ["default"]),
                (f"{src}/fr.srt", "fr", []),
                (f"{src}/es.srt", "es", []),
            ],
        ),
        sub_fixture(
            "sub_forced.mkv",
            "eng full (default), eng forced, fre full; forced flag on track 1",
            [
                (f"{src}/en.srt", "en", ["default"]),
                (f"{src}/en.srt", "en", ["forced"]),
                (f"{src}/fr.srt", "fr", []),
            ],
        ),
        sub_fixture(
            "sub_mixed_text_bitmap.mkv",
            "SRT (eng) + ASS (eng) + PGS (eng) tracks",
            [
                (f"{src}/en.srt", "en", ["default"]),
                (f"{src}/en.ass", "en", []),
                (f"{src}/en.sup", "en", []),
            ],
        ),
    ]

    # ---- external subtitles next to a video ----
    specs.append(
        Fixture(
            "ext_sub.mp4",
            "subtitle",
            "Video with external subtitles next to it (ext_sub*.srt)",
            output_args=(*h264, *_AAC, "-movflags", "+faststart"),
            needs=("libx264", "aac"),
        )
    )
    for suffix, lang in (
        (".srt", "en"),
        (".en.srt", "en"),
        (".fr.srt", "fr"),
        (".es.forced.srt", "es"),
    ):
        specs.append(
            Fixture(
                f"ext_sub{suffix}",
                "subtitle",
                f"External SRT ({lang}) paired with ext_sub.mp4",
                kind="write",
                writer=_write_bytes(srt_text(lang).encode("utf-8")),
            )
        )
    for tag, codec, lang, newline in CHARSET_VARIANTS:
        specs.append(
            Fixture(
                f"{SUBS_DIR}/charset_{tag}.srt",
                "subtitle",
                f"External SRT in {codec} ({lang}, newline {newline!r})",
                kind="write",
                writer=_write_encoded_srt(lang, codec, newline),
            )
        )

    # ---- web stream fixtures (FT2.4) ----
    hls_base = (
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-profile:v",
        "baseline",
        "-level:v",
        "3.0",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "48",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-f",
        "hls",
        "-hls_time",
        "2",
        "-hls_playlist_type",
        "vod",
        "-hls_segment_type",
        "fmp4",
    )
    specs += [
        Fixture(
            "webstream/main/v_high.m3u8",
            "webstream",
            "Web stream main HLS 640x360 fMP4 variant",
            output_args=(
                *hls_base,
                "-b:v",
                "400k",
                "-hls_fmp4_init_filename",
                "init_high.mp4",
                "-hls_segment_filename",
                "webstream/main/seg_high_%03d.m4s",
            ),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "webstream/main/v_low.m3u8",
            "webstream",
            "Web stream main HLS 320x180 fMP4 variant",
            output_args=(
                "-vf",
                "scale=320:180",
                *hls_base,
                "-b:v",
                "150k",
                "-hls_fmp4_init_filename",
                "init_low.mp4",
                "-hls_segment_filename",
                "webstream/main/seg_low_%03d.m4s",
            ),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "webstream/ad/stream.m3u8",
            "webstream",
            "Web stream ad decoy HLS 320x180 4 s fMP4 stream",
            output_args=(
                "-vf",
                "scale=320:180,trim=duration=4,setpts=PTS-STARTPTS",
                "-af",
                "atrim=duration=4,asetpts=PTS-STARTPTS",
                "-shortest",
                *hls_base,
                "-b:v",
                "150k",
                "-hls_fmp4_init_filename",
                "init.mp4",
                "-hls_segment_filename",
                "webstream/ad/seg_%03d.m4s",
            ),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "webstream/plain.mp4",
            "webstream",
            "Web stream plain MP4 (320x180 H.264 + AAC, faststart)",
            output_args=("-vf", "scale=320:180", *_h264("3.0"), *_AAC, *_FASTSTART),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "webstream/preview.mp4",
            "webstream",
            "Web stream small preview decoy MP4 (160x90, 4 s)",
            output_args=(
                "-vf",
                "scale=160:90,trim=duration=4,setpts=PTS-STARTPTS",
                "-af",
                "atrim=duration=4,asetpts=PTS-STARTPTS",
                "-shortest",
                *_h264("3.0"),
                *_AAC,
                *_FASTSTART,
            ),
            needs=("libx264", "aac"),
        ),
        Fixture(
            "webstream/subs_en.vtt",
            "webstream",
            "Web stream English WebVTT subtitle",
            kind="write",
            writer=_write_bytes(vtt_text("en").encode("utf-8")),
        ),
        Fixture(
            "webstream/subs_fr.vtt",
            "webstream",
            "Web stream French WebVTT subtitle",
            kind="write",
            writer=_write_bytes(vtt_text("fr").encode("utf-8")),
        ),
        Fixture(
            "webstream/subs_es.vtt",
            "webstream",
            "Web stream Spanish WebVTT subtitle",
            kind="write",
            writer=_write_bytes(vtt_text("es").encode("utf-8")),
        ),
        Fixture(
            "webstream/thumbs.vtt",
            "webstream",
            "Web stream thumbnail sprite VTT (#xywh=, must be skipped)",
            kind="write",
            writer=_write_bytes(thumbs_vtt_text().encode("utf-8")),
        ),
        Fixture(
            "webstream/main/master.m3u8",
            "webstream",
            "Web stream multi-variant HLS master (2 variants, 2 audio renditions, 1 subtitle)",
            kind="write",
            depends=(
                "webstream/main/v_high.m3u8",
                "webstream/main/v_low.m3u8",
                "webstream/subs_es.vtt",
            ),
            writer=_write_bytes(
                b"#EXTM3U\n"
                b"#EXT-X-VERSION:7\n"
                b'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",LANGUAGE="en",'
                b'DEFAULT=YES,AUTOSELECT=YES,CHANNELS="2"\n'
                b'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Japanese",LANGUAGE="ja",'
                b'DEFAULT=NO,AUTOSELECT=YES,CHANNELS="2",URI="v_low.m3u8"\n'
                b'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Spanish",LANGUAGE="es",'
                b'DEFAULT=NO,URI="../subs_es.vtt"\n'
                b"#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,FRAME-RATE=24.000,"
                b'CODECS="avc1.42c01e,mp4a.40.2",AUDIO="audio",SUBTITLES="subs"\n'
                b"v_high.m3u8\n"
                b"#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180,FRAME-RATE=24.000,"
                b'CODECS="avc1.42c01e,mp4a.40.2",AUDIO="audio",SUBTITLES="subs"\n'
                b"v_low.m3u8\n"
            ),
        ),
        Fixture(
            "webstream/ad/master.m3u8",
            "webstream",
            "Web stream ad decoy HLS master",
            kind="write",
            depends=("webstream/ad/stream.m3u8",),
            writer=_write_bytes(
                b"#EXTM3U\n"
                b"#EXT-X-VERSION:7\n"
                b"#EXT-X-STREAM-INF:BANDWIDTH=250000,RESOLUTION=320x180,"
                b'CODECS="avc1.42c01e,mp4a.40.2"\n'
                b"stream.m3u8\n"
            ),
        ),
        Fixture(
            "webstream/drm/stream.m3u8",
            "webstream",
            "Web stream DRM-protected HLS media playlist (SAMPLE-AES Widevine)",
            kind="write",
            writer=_write_bytes(
                b"#EXTM3U\n"
                b"#EXT-X-VERSION:7\n"
                b"#EXT-X-TARGETDURATION:2\n"
                b'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="https://license.invalid/key",'
                b'KEYFORMAT="urn:uuid:00000000-0000-0000-0000-000000000001"\n'
                b'#EXT-X-MAP:URI="../main/init_low.mp4"\n'
                b"#EXTINF:2.0,\n"
                b"../main/seg_low_000.m4s\n"
                b"#EXT-X-ENDLIST\n"
            ),
        ),
        Fixture(
            "webstream/drm/master.m3u8",
            "webstream",
            "Web stream DRM-protected HLS master",
            kind="write",
            depends=("webstream/drm/stream.m3u8",),
            writer=_write_bytes(
                b"#EXTM3U\n"
                b"#EXT-X-VERSION:7\n"
                b"#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180,"
                b'CODECS="avc1.42c01e,mp4a.40.2"\n'
                b"stream.m3u8\n"
            ),
        ),
        Fixture(
            "webstream/poster_portrait.png",
            "webstream",
            "Web stream synthetic portrait poster (200x300 PNG)",
            kind="write",
            writer=_write_bytes(png_bytes(200, 300, (42, 74, 128))),
        ),
        Fixture(
            "webstream/poster_wide.png",
            "webstream",
            "Web stream synthetic wide poster (320x180 PNG)",
            kind="write",
            writer=_write_bytes(png_bytes(320, 180, (128, 64, 48))),
        ),
        Fixture(
            "webstream/favicon.png",
            "webstream",
            "Web stream synthetic site favicon (32x32 PNG)",
            kind="write",
            writer=_write_bytes(png_bytes(32, 32, (64, 160, 144))),
        ),
    ]
    return specs


# --------------------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------------------


def parse_encoders(text: str) -> frozenset[str]:
    """Encoder names from the output of ``ffmpeg -encoders``."""
    names = set()
    for line in text.splitlines():
        m = re.match(r"^\s([VAS][A-Z.]{5})\s+([^\s=]\S*)\s", line)
        if m:
            names.add(m.group(2))
    return frozenset(names)


def list_encoders(ffmpeg: str) -> frozenset[str]:
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return parse_encoders(proc.stdout)


def _sources_for(fixture: Fixture, duration: float) -> tuple[str, ...]:
    """The lavfi video/audio inputs that every ffmpeg fixture starts with."""
    layout = "stereo"
    name = fixture.name
    if name.startswith("audio_"):
        part = name.removeprefix("audio_").rsplit(".", 1)[0]
        if part.endswith("_mono"):
            layout = "mono"
        elif part.endswith("_51"):
            layout = "5.1"
    size = "320x180" if fixture.group in ("audio", "subtitle", "container") else "640x360"
    return (*video_source(duration, size=size), *audio_source(duration, layout))


def build_command(
    fixture: Fixture, out_dir: Path, duration: float = DEFAULT_DURATION, ffmpeg: str = "ffmpeg"
) -> list[str]:
    """The ffmpeg argv that produces ``fixture`` (written to a ``.partial`` sibling)."""
    if fixture.kind != "ffmpeg":
        raise ValueError(f"{fixture.name} is not an ffmpeg fixture")
    target = partial_path(out_dir / fixture.name)
    output_args = _prefix_output_paths(fixture.output_args, out_dir)
    # Explicit stream selection: one video, one audio, then the subtitle inputs.
    has_map = "-map" in output_args
    return [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        *_sources_for(fixture, duration),
        *(_prefix_inputs(fixture, out_dir)),
        *([] if has_map else ["-map", "0:v", "-map", "1:a"]),
        *output_args,
        "-t",
        str(duration),
        str(target),
    ]


def _prefix_inputs(fixture: Fixture, out_dir: Path) -> list[str]:
    """Rewrite the relative ``-i`` sources of subtitle fixtures to absolute paths."""
    args = list(fixture.input_args)
    for i, item in enumerate(args):
        if i and args[i - 1] == "-i":
            args[i] = str(out_dir / item)
    return args


def _prefix_output_paths(output_args: Sequence[str], out_dir: Path) -> list[str]:
    """Rewrite relative ``-hls_segment_filename`` paths to live under ``out_dir``."""
    args = list(output_args)
    for i, item in enumerate(args):
        if i and args[i - 1] == "-hls_segment_filename":
            args[i] = str(out_dir / item)
    return args


def partial_path(path: Path) -> Path:
    """``a.mp4`` -> ``a.partial.mp4`` (keeps the extension so ffmpeg picks the muxer)."""
    return path.with_name(f"{path.stem}.partial{path.suffix}")


@dataclass(frozen=True, slots=True)
class Result:
    name: str
    status: str  # built | exists | unavailable | failed
    message: str = ""


def build_fixture(
    fixture: Fixture,
    out_dir: Path,
    *,
    duration: float,
    force: bool,
    ffmpeg: str,
    encoders: frozenset[str],
) -> Result:
    target = out_dir / fixture.name
    if target.exists() and target.stat().st_size > 0 and not force:
        return Result(fixture.name, "exists")
    missing = [e for e in fixture.needs if e not in encoders]
    if missing:
        return Result(
            fixture.name, "unavailable", f"local ffmpeg has no encoder: {', '.join(missing)}"
        )
    absent = [d for d in fixture.depends if not (out_dir / d).exists()]
    if absent:
        return Result(fixture.name, "unavailable", f"missing source file: {', '.join(absent)}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if fixture.kind == "write":
        if fixture.writer is None:
            return Result(fixture.name, "failed", "write fixture without a writer")
        fixture.writer(target)
        return Result(fixture.name, "built")
    cmd = build_command(fixture, out_dir, duration, ffmpeg)
    tmp = partial_path(target)
    tmp.unlink(missing_ok=True)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        tmp.unlink(missing_ok=True)
        return Result(fixture.name, "failed", f"ffmpeg timed out after {FFMPEG_TIMEOUT_S}s")
    except KeyboardInterrupt:
        # subprocess.run has already killed ffmpeg; never leave a half-written file behind.
        tmp.unlink(missing_ok=True)
        raise
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        tail = " | ".join(proc.stderr.strip().splitlines()[-3:])
        return Result(fixture.name, "failed", f"ffmpeg exit {proc.returncode}: {tail}")
    tmp.replace(target)
    return Result(fixture.name, "built")


def select(specs: Iterable[Fixture], only: Sequence[str]) -> list[Fixture]:
    """Fixtures whose name contains any of ``only`` (all when empty), plus their sources."""
    specs = list(specs)
    if not only:
        return specs
    chosen = {f.name for f in specs if any(word in f.name for word in only)}
    by_name = {f.name: f for f in specs}
    for name in list(chosen):
        chosen.update(by_name[name].depends)
    return [f for f in specs if f.name in chosen]


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: Ctrl-C anywhere in ``_run`` prints one line and exits 130, never a traceback.

    Residual window: a SIGINT while the interpreter is still importing this module (the stdlib
    imports above, a few ms) cannot be caught from inside the script and gives a traceback.
    """
    try:
        return _run(argv)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


def _run(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output directory")
    parser.add_argument("--duration", type=float, default=DEFAULT_DURATION, help="seconds")
    parser.add_argument("--only", nargs="+", default=[], metavar="WORD", help="name filter")
    parser.add_argument("--force", action="store_true", help="rebuild existing files")
    parser.add_argument("--list", action="store_true", help="list the matrix and exit")
    args = parser.parse_args(argv)

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        print("error: ffmpeg not found on PATH", file=sys.stderr)
        return 2
    try:
        encoders = list_encoders(ffmpeg)
    except KeyboardInterrupt:
        print("interrupted while listing ffmpeg encoders", file=sys.stderr)
        return EXIT_INTERRUPTED
    specs = select(fixture_specs(encoders), args.only)

    if args.list:
        for f in specs:
            missing = [e for e in f.needs if e not in encoders]
            state = "SKIP (no " + ", ".join(missing) + ")" if missing else "ok"
            print(f"{f.name:40} {f.group:10} {state:24} {f.description}")
        return 0

    args.out.mkdir(parents=True, exist_ok=True)
    results = []
    try:
        for f in specs:
            r = build_fixture(
                f,
                args.out,
                duration=args.duration,
                force=args.force,
                ffmpeg=ffmpeg,
                encoders=encoders,
            )
            results.append(r)
            extra = f": {r.message}" if r.message else ""
            print(f"[{r.status:11}] {r.name}{extra}")
    except KeyboardInterrupt:
        print(f"interrupted: {len(results)} of {len(specs)} fixtures processed", file=sys.stderr)
        return EXIT_INTERRUPTED
    counts = {
        s: sum(1 for r in results if r.status == s)
        for s in ("built", "exists", "unavailable", "failed")
    }
    print(
        f"done: {counts['built']} built, {counts['exists']} already present, "
        f"{counts['unavailable']} skipped (unavailable), {counts['failed']} failed"
    )
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
