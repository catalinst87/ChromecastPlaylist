"""Check that an ffmpeg/ffprobe build has what the app needs (M9.2).

    python scripts/check_ffmpeg_build.py [--ffmpeg PATH] [--ffprobe PATH]

Checks (M9.2.1):
- both tools run and report a version not older than ``MIN_FFMPEG_VERSION``;
- the ``subtitles`` filter (libass: text subtitle burn-in);
- the ``zscale`` filter (libzimg: HDR to SDR tone mapping);
- the ``libx264`` encoder (software H.264, the default video encoder);
- the build is redistributable (no ``--enable-nonfree``).

Prints the licence the build falls under (GPL or LGPL, v2+ or v3) from its ``configuration`` line.
Exit code 0 when every check passes, 1 otherwise. Run it on the machine that runs the tools. No
package bundles ffmpeg (BF8); this checks the ffmpeg a user installed (for example on Windows).
"""

import argparse
import subprocess
import sys

from chromecastplaylist.core.ffmpeg import MIN_FFMPEG_VERSION, parse_version, run_check

TIMEOUT_S = 30.0
REQUIRED_FILTERS = {"subtitles": "libass", "zscale": "libzimg"}
REQUIRED_ENCODERS = {"libx264": "libx264"}


def listed_names(listing: str) -> set[str]:
    """Names from ``-filters`` / ``-encoders`` output: the word after the flags column."""
    names = set()
    for line in listing.splitlines():
        parts = line.split()
        # Rows are "<flags> <name> ..."; the legend rows ("V..... = Video") have "=" second.
        if len(parts) >= 2 and parts[1] != "=" and not line.startswith(("Filters:", "Encoders:")):
            names.add(parts[1])
    return names


def configuration(version_output: str) -> list[str]:
    """The ``--enable-...`` flags of the ``configuration:`` line of ``-version`` output."""
    for line in version_output.splitlines():
        if line.startswith("configuration:"):
            return line.removeprefix("configuration:").split()
    return []


def licence(flags: list[str]) -> str:
    """The licence the build is under: nonfree, GPL or LGPL, v3 or v2.1+/v2+."""
    if "--enable-nonfree" in flags:
        return "nonfree (not redistributable)"
    v3 = "--enable-version3" in flags
    if "--enable-gpl" in flags:
        return "GPL v3" if v3 else "GPL v2+"
    return "LGPL v3" if v3 else "LGPL v2.1+"


def problems(ffmpeg_version: str, ffprobe_version: str, filters: str, encoders: str) -> list[str]:
    """Everything missing from the build; empty when it is good to bundle. Pure."""
    found: list[str] = []
    for tool, output in (("ffmpeg", ffmpeg_version), ("ffprobe", ffprobe_version)):
        parsed = parse_version(output)
        if parsed is None:
            found.append(f"{tool}: no version banner (not ffmpeg?)")
        elif parsed[1] is not None and parsed[1] < MIN_FFMPEG_VERSION:
            found.append(f"{tool}: version {parsed[0]} is older than {MIN_FFMPEG_VERSION}")
    filter_names, encoder_names = listed_names(filters), listed_names(encoders)
    for name, library in REQUIRED_FILTERS.items():
        if name not in filter_names:
            found.append(f"filter {name} missing (needs {library})")
    for name, library in REQUIRED_ENCODERS.items():
        if name not in encoder_names:
            found.append(f"encoder {name} missing (needs {library})")
    if "--enable-nonfree" in configuration(ffmpeg_version):
        found.append("build uses --enable-nonfree: it may not be redistributed")
    return found


def _output(argv: list[str]) -> str:
    """The tool's stdout, or "" when it cannot run, fails or hangs (the checks then report it)."""
    try:
        code, out = run_check(argv, TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out if code == 0 else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args(argv)
    ffmpeg_version = _output([args.ffmpeg, "-hide_banner", "-version"])
    found = problems(
        ffmpeg_version,
        _output([args.ffprobe, "-hide_banner", "-version"]),
        _output([args.ffmpeg, "-hide_banner", "-filters"]),
        _output([args.ffmpeg, "-hide_banner", "-encoders"]),
    )
    parsed = parse_version(ffmpeg_version)
    print(f"ffmpeg version: {parsed[0] if parsed else 'unknown'}")
    print(f"licence: {licence(configuration(ffmpeg_version)) if parsed else 'unknown'}")
    for problem in found:
        print(f"MISSING: {problem}")
    print("ok: build has everything the app needs" if not found else "not ok")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
