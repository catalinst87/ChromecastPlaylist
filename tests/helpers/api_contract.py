"""Web API contract helpers: parse the tables in ``assets/docs/api.md`` and list the app routes."""

import re
from pathlib import Path

from aiohttp import web

from chromecastplaylist.web import api

ROOT = Path(__file__).parents[2]


DOC = (ROOT / "assets" / "docs" / "api.md").read_text(encoding="utf-8")


# Settings the web view leaves out (api.md 7.1) and the ones a web client may change (7.7).
WEB_HIDDEN_SETTINGS = api.HIDDEN_SETTINGS


_PIPE = re.compile(r"(?<!\\)\|")


def _table_after(lines: list[str], start: int, where: str) -> list[dict[str, str]]:
    i = start + 1
    while not lines[i].startswith("|"):
        assert not lines[i].startswith("#"), f"no table under {where!r}"
        i += 1
    rows: list[list[str]] = []
    while i < len(lines) and lines[i].startswith("|"):
        cells = _PIPE.split(lines[i].strip())[1:-1]
        rows.append([c.strip().replace("\\|", "|") for c in cells])
        i += 1
    header, _separator, *body = rows
    return [dict(zip(header, row, strict=True)) for row in body]


def table(heading: str, doc: str = DOC) -> list[dict[str, str]]:
    """The first table below the heading line ``heading`` (exact text)."""
    lines = doc.splitlines()
    assert heading in lines, f"api.md lost the heading {heading!r}"
    return _table_after(lines, lines.index(heading), heading)


def unquote(cell: str) -> str:
    return cell.strip().strip("`")


def app_routes(app: web.Application) -> set[tuple[str, str]]:
    """``(method, path)`` of every route; HEAD twins left out, a static prefix as ``/{tail}``."""
    found: set[tuple[str, str]] = set()
    for route in app.router.routes():
        if route.method == "HEAD":
            continue
        resource = route.resource
        assert resource is not None
        path = resource.canonical
        if isinstance(resource, web.StaticResource):
            path = path.rstrip("/") + "/{tail}"
        found.add((route.method, path))
    return found


ROUTES = table("## 5. Route index")


DOC_ROUTES = {(row["Method"], unquote(row["Path"])) for row in ROUTES}


COMMAND_ROWS = {unquote(row["Type"]): row for row in table("## 6. Commands")}
