"""PyInstaller runtime hook: put the bundled ffmpeg folder first on PATH (M9.2.2).

The app finds ffmpeg/ffprobe with ``shutil.which`` (core/ffmpeg.py) unless the settings name a
path. The Windows build ships them in ``_internal/ffmpeg/``; this runs before the app starts.
"""

import os
import sys

_bundled = os.path.join(getattr(sys, "_MEIPASS", ""), "ffmpeg")  # noqa: PTH118
if os.path.isfile(os.path.join(_bundled, "ffmpeg.exe")):  # noqa: PTH113, PTH118
    os.environ["PATH"] = _bundled + os.pathsep + os.environ.get("PATH", "")
