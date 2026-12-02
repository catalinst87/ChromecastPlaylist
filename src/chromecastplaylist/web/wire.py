"""JSON text the web interface sends (REST bodies and WebSocket frames, M7.6.5).

A file name that is not valid UTF-8 reaches the core as a ``str`` with lone surrogates
(``os.fsdecode``). JSON would carry them as ``\\udcXX`` escapes that a browser turns into broken
strings, so every lone surrogate becomes U+FFFD (the replacement character) before encoding.
"""

import functools
import json
import re
from typing import Any, Final

from aiohttp import web

_SURROGATE: Final = re.compile("[\ud800-\udfff]")


def clean(value: Any) -> Any:
    """``value`` with every surrogate in its strings (keys too) replaced by U+FFFD."""
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {clean(k): clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [clean(v) for v in value]
    return value


def dumps(value: Any) -> str:
    """JSON text of ``value`` that always encodes as UTF-8 (no NaN, no lone surrogate)."""
    return json.dumps(clean(value), allow_nan=False, ensure_ascii=False)


json_response: Final = functools.partial(web.json_response, dumps=dumps)
"""``web.json_response`` with :func:`dumps`: use it for every JSON body of the web app."""
