"""Subtitle look on the device (M3.4.2, M6.16.2): size, colours, edge, font and background, sent as
a Cast ``textTrackStyle``; the vertical position is a ``line:NN%`` cue setting instead (not part of
``textTrackStyle``: the served WebVTT is rewritten and reloaded, M6.16.3).

The style goes in every LOAD (``LoadRequest.style``) and, to change it while playing, in an
``EDIT_TRACKS_INFO`` (``CastAdapter.set_text_style``); both were accepted and shown by a Gen1 in
the M0.3 spike (runs C and D). Every field is always sent, so a later edit back to the default
really resets the receiver (an omitted field would keep the previous value). The one exception is
``fontGenericFamily``: ``font_family`` None ("TV default") leaves it out, because a Gen1 draws its
own default differently from SANS_SERIF (M6.16.1 phases 1-2).

The chosen style is a user setting, not per file: ``Settings.subtitle_style`` in the settings file
(``core/settings.py``, M5.6.6). :func:`load_style` / :func:`save_style` read and write the M3.4
file ``config_dir()/subtitle_style.json``; only the one-time migration still reads it.
"""

import enum
import json
import logging
import os
import re
import stat
import tempfile
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from chromecastplaylist.core import paths
from chromecastplaylist.core.errors import ConfigError, InvalidDataError

log = logging.getLogger(__name__)

STYLE_FILE = "subtitle_style.json"
MAX_STYLE_BYTES = 64 * 1024  # the real file is about 120 bytes
MIN_FONT_SCALE = 0.5
MAX_FONT_SCALE = 3.0  # the M0.3 spike showed 1.8 fits a 720p line; 3.0 is already huge
_COLOUR = re.compile(r"#[0-9A-F]{8}")  # Cast TextTrackStyle colours are #RRGGBBAA
MAX_POSITION_PERCENT = 90  # the top of the cue box; lower than 90 % the cue leaves the picture


class EdgeType(enum.StrEnum):
    """Cast ``TextTrackEdgeType``."""

    NONE = "NONE"
    OUTLINE = "OUTLINE"
    DROP_SHADOW = "DROP_SHADOW"
    RAISED = "RAISED"
    DEPRESSED = "DEPRESSED"


class FontFamily(enum.StrEnum):
    """Cast ``TextTrackFontGenericFamily``; all 7 render distinctly on a Gen1 (M6.16.1)."""

    SANS_SERIF = "SANS_SERIF"
    MONOSPACED_SANS_SERIF = "MONOSPACED_SANS_SERIF"
    SERIF = "SERIF"
    MONOSPACED_SERIF = "MONOSPACED_SERIF"
    CASUAL = "CASUAL"
    CURSIVE = "CURSIVE"
    SMALL_CAPITALS = "SMALL_CAPITALS"


class FontStyle(enum.StrEnum):
    """Cast ``TextTrackFontStyle``."""

    NORMAL = "NORMAL"
    BOLD = "BOLD"
    ITALIC = "ITALIC"
    BOLD_ITALIC = "BOLD_ITALIC"


@dataclass(frozen=True, slots=True)
class SubtitleStyle:
    """Defaults are the look of every device run so far: white text, black outline, scale 1, the
    receiver's own font and place, no box (black at alpha 0)."""

    font_scale: float = 1.0
    foreground_color: str = "#FFFFFFFF"
    edge_type: EdgeType = EdgeType.OUTLINE
    edge_color: str = "#000000FF"
    font_family: FontFamily | None = None  # None: ``fontGenericFamily`` not sent
    font_style: FontStyle = FontStyle.NORMAL
    background_color: str = "#00000000"
    position_percent: int | None = None  # top of the cue, percent from the top; None: no ``line:``

    def __post_init__(self) -> None:
        scale = self.font_scale
        if isinstance(scale, bool) or not isinstance(scale, int | float):
            raise InvalidDataError("SubtitleStyle: font_scale must be a number")
        # Exact int/float comparison: NaN and inf fail it, and a huge int never becomes a float.
        if not MIN_FONT_SCALE <= scale <= MAX_FONT_SCALE:
            raise InvalidDataError("SubtitleStyle: font_scale out of range")
        object.__setattr__(self, "font_scale", float(scale))
        for name in ("foreground_color", "edge_color", "background_color"):
            value = getattr(self, name)
            if not isinstance(value, str) or not _COLOUR.fullmatch(value.upper()):
                raise InvalidDataError(f"SubtitleStyle: {name} must be #RRGGBBAA")
            object.__setattr__(self, name, value.upper())
        try:
            object.__setattr__(self, "edge_type", EdgeType(self.edge_type))
        except ValueError:
            raise InvalidDataError("SubtitleStyle: unknown edge_type") from None
        try:
            object.__setattr__(self, "font_style", FontStyle(self.font_style))
            if self.font_family is not None:
                object.__setattr__(self, "font_family", FontFamily(self.font_family))
        except ValueError:
            raise InvalidDataError("SubtitleStyle: unknown font_family or font_style") from None
        position = self.position_percent
        if position is not None and (
            isinstance(position, bool)
            or not isinstance(position, int)
            or not 0 <= position <= MAX_POSITION_PERCENT
        ):
            raise InvalidDataError("SubtitleStyle: position_percent must be 0-90 or None")

    def to_message(self) -> dict[str, Any]:
        """The Cast ``textTrackStyle`` object (a fresh dict every call)."""
        message: dict[str, Any] = {
            "backgroundColor": self.background_color,
            "edgeType": str(self.edge_type),
            "edgeColor": self.edge_color,
            "fontScale": self.font_scale,
            "fontStyle": str(self.font_style),
            "foregroundColor": self.foreground_color,
        }
        if self.font_family is not None:
            message["fontGenericFamily"] = str(self.font_family)
        return message

    def to_dict(self) -> dict[str, Any]:
        return {
            "font_scale": self.font_scale,
            "foreground_color": self.foreground_color,
            "edge_type": str(self.edge_type),
            "edge_color": self.edge_color,
            "font_family": None if self.font_family is None else str(self.font_family),
            "font_style": str(self.font_style),
            "background_color": self.background_color,
            "position_percent": self.position_percent,
        }

    @classmethod
    def from_dict(cls, data: object) -> "SubtitleStyle":
        """Validate stored or received data; unknown keys are ignored, missing ones default (a file
        written before M6.16 has no font, background or position keys)."""
        if not isinstance(data, dict):
            raise InvalidDataError("SubtitleStyle: expected an object")
        return cls(**{k: data[k] for k in _FIELDS if k in data})


_FIELDS = tuple(f.name for f in fields(SubtitleStyle))


def style_path() -> Path:
    return paths.config_dir() / STYLE_FILE


def load_style(path: Path | None = None) -> SubtitleStyle:
    """The saved style; the default when none is saved or the file is unusable (logged)."""
    path = path if path is not None else style_path()
    try:
        if not stat.S_ISREG(path.stat().st_mode):  # a FIFO would block the read forever
            raise InvalidDataError("the saved subtitle style is not a regular file")
        if path.stat().st_size > MAX_STYLE_BYTES:
            raise InvalidDataError("the saved subtitle style is too large")
        return SubtitleStyle.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return SubtitleStyle()
    except (OSError, ValueError, InvalidDataError) as exc:  # JSONDecodeError is a ValueError
        log.warning("saved subtitle style not usable (%s); using the default", type(exc).__name__)
        return SubtitleStyle()


def save_style(style: SubtitleStyle, path: Path | None = None) -> None:
    """Write ``style`` atomically. ``ConfigError`` when it cannot be written. Blocking."""
    path = path if path is not None else style_path()
    try:
        paths.ensure_dir(path.parent)
        fd, temp = tempfile.mkstemp(dir=path.parent, suffix=".partial")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(style.to_dict(), handle)
            Path(temp).replace(path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
    except OSError:
        raise ConfigError("the subtitle style cannot be saved") from None
