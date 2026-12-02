"""Device profile helpers (``core/device_profile.py``): probe results and exports."""

import datetime

from chromecastplaylist import __version__
from chromecastplaylist.core.device_profile import (
    CLIPS,
    ClipResult,
    Outcome,
    ProfileExport,
    build_export,
)

DAY = datetime.date(2026, 11, 24)


def results(**verdicts: str) -> tuple[ClipResult, ...]:
    """Every clip PLAYED and unconfirmed, except ``clip=yes|no|rejected|nostart|skipped``."""
    out = []
    for clip in CLIPS:
        match verdicts.get(clip.id):
            case "yes":
                out.append(ClipResult(clip.id, Outcome.PLAYED, None, True))
            case "no":
                out.append(ClipResult(clip.id, Outcome.PLAYED, None, False))
            case "rejected":
                out.append(ClipResult(clip.id, Outcome.REJECTED, 104))
            case "nostart":
                out.append(ClipResult(clip.id, Outcome.NO_START))
            case "skipped":
                out.append(ClipResult(clip.id, Outcome.SKIPPED))
            case _:
                out.append(ClipResult(clip.id, Outcome.PLAYED))
    return tuple(out)


def export(base: str = "gen1_2", model: str = "Chromecast", **verdicts: str) -> ProfileExport:
    return build_export(
        model=model,
        manufacturer="Google Inc.",
        cast_type="cast",
        firmware="1.36.157768",
        base_profile=base,
        app_version=__version__,
        created=DAY,
        results=results(**verdicts),
    )
