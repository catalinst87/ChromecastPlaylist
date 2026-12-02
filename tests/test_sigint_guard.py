"""M11.12: the session SIGINT guard in conftest.py. This module has no SIGINT fixture of its own."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


@POSIX
def test_self_sigint_raises_keyboard_interrupt() -> None:
    with pytest.raises(KeyboardInterrupt):
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(5)  # the handler runs between bytecodes; a dropped signal ends up here


@POSIX
def test_guard_works_when_pytest_starts_with_sigint_ignored() -> None:
    """Run the test above in a child pytest that inherits SIGINT as SIG_IGN (as from `cmd &`)."""
    node = f"{Path(__file__).name}::test_self_sigint_raises_keyboard_interrupt"
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", node],
        cwd=Path(__file__).parent,
        capture_output=True,
        text=True,
        timeout=60,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 passed" in done.stdout
