"""Hand-off from foreign threads (pychromecast, zeroconf) into the actor loop."""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)


def post_to_loop(loop: asyncio.AbstractEventLoop, fn: Callable[..., object], *args: Any) -> bool:
    """Run ``fn(*args)`` on ``loop`` soon. Callable from any thread; never raises.

    Calls from one thread run in the order they were posted. Returns False (and drops the call)
    when the loop is closed, which happens when a library thread outlives the application.
    """
    try:
        loop.call_soon_threadsafe(fn, *args)
    except RuntimeError:
        log.debug("loop is closed; dropped a call from another thread")
        return False
    return True
