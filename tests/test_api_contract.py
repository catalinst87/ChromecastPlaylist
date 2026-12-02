"""M7.2: ``assets/docs/api.md`` is the web API contract; these tests fail when the code and it
drift.

They parse the document's tables (route index, commands, events, objects, enums, error codes) and
compare them with ``core/`` and, once it exists, with the route table of the web app.
"""

import dataclasses
import importlib.util
import json
import re
import types
import typing
from enum import StrEnum
from pathlib import Path

import pytest
from aiohttp import web

from chromecastplaylist.core import browse, commands, errors, events
from chromecastplaylist.core.errors import ChromecastPlaylistError
from chromecastplaylist.core.settings import Settings
from chromecastplaylist.web import api
from helpers.api_contract import (
    COMMAND_ROWS,
    DOC,
    DOC_ROUTES,
    ROOT,
    ROUTES,
    WEB_HIDDEN_SETTINGS,
    _table_after,
    app_routes,
    table,
    unquote,
)

# The plan is a development file that the published branch leaves out: there, the checks that
# tie the document to plan steps are skipped and the code-vs-document checks still run.
PLAN_FILE = ROOT / "docs" / "implementation-plan.md"
PLAN = PLAN_FILE.read_text(encoding="utf-8") if PLAN_FILE.is_file() else ""

WEB_EDITABLE_SETTINGS = frozenset(api.EDITABLE)
WEB_ONLY_SERVER_FRAMES = frozenset({"reply"})
WEB_ONLY_CLIENT_FRAMES = frozenset({"resync"})

_TICKED = re.compile(r"`([^`]+)`")
_ROUTE = re.compile(r"\b(GET|POST|PATCH|DELETE) (/[^`\s]*)")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


# ---- document parsing ----------------------------------------------------------------------


def object_tables(doc: str = DOC) -> dict[str, list[dict[str, str]]]:
    lines = doc.splitlines()
    found: dict[str, list[dict[str, str]]] = {}
    for i, line in enumerate(lines):
        if line.startswith("### Object: "):
            name = line.removeprefix("### Object: ").strip()
            assert name not in found, f"two sections for {name}"
            found[name] = _table_after(lines, i, line)
    return found


def ticked(cell: str) -> list[str]:
    return _TICKED.findall(cell)


def fields_cell(cell: str) -> dict[str, str]:
    """``name?: type; ...`` (``none``: no fields) -> {name?: type}."""
    if cell == "none":
        return {}
    pairs = (unquote(part).split(": ", 1) for part in cell.split("; "))
    return dict(pair for pair in pairs if len(pair) == 2)


def done_steps(plan: str = PLAN) -> set[str]:
    """Steps whose every task is ticked."""
    state: dict[str, bool] = {}
    for mark, step in re.findall(r"^- \[([ x])\] (M\d+\.\d+)\.\d+ ", plan, re.MULTILINE):
        state[step] = state.get(step, True) and mark == "x"
    return {step for step, done in state.items() if done}


def plan_steps(plan: str = PLAN) -> set[str]:
    return set(re.findall(r"^### (M\d+\.\d+) ", plan, re.MULTILINE))


# ---- what the code says --------------------------------------------------------------------


def type_name(tp: object) -> str:
    """A type annotation in the document's notation."""
    origin = typing.get_origin(tp)
    if origin is types.UnionType or origin is typing.Union:
        (inner,) = [a for a in typing.get_args(tp) if a is not type(None)]
        return f"{type_name(inner)} | null"
    if origin is tuple:
        return f"{type_name(typing.get_args(tp)[0])}[]"
    simple = {bool: "boolean", int: "integer", float: "number", str: "string", Path: "string"}
    if tp in simple:
        return simple[tp]
    assert isinstance(tp, type), tp
    return tp.__name__


def expected_fields(cls: type, *, optional_mark: bool) -> dict[str, str]:
    hints = typing.get_type_hints(cls)
    out: dict[str, str] = {}
    for f in dataclasses.fields(cls):
        has_default = (
            f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING
        )
        mark = "?" if optional_mark and has_default else ""
        out[f"{f.name}{mark}"] = type_name(hints[f.name])
    return out


def _leaves(tp: object) -> list[object]:
    args = typing.get_args(tp)
    return [leaf for arg in args for leaf in _leaves(arg)] if args else [tp]


def reachable() -> tuple[dict[str, type], dict[str, type[StrEnum]]]:
    """Every object and enum a web client can receive or send, by name."""
    objects: dict[str, type] = {}
    enums: dict[str, type[StrEnum]] = {}

    def walk(cls: type, *, is_object: bool) -> None:
        if is_object:
            if cls.__name__ in objects:
                return
            objects[cls.__name__] = cls
        for tp in typing.get_type_hints(cls).values():
            for leaf in _leaves(tp):
                if isinstance(leaf, type) and issubclass(leaf, StrEnum):
                    enums[leaf.__name__] = leaf
                elif isinstance(leaf, type) and dataclasses.is_dataclass(leaf):
                    walk(leaf, is_object=True)

    walk(events.Snapshot, is_object=True)
    for message in (*commands.COMMAND_TYPES, *events.EVENT_TYPES):
        walk(message, is_object=False)
    walk(browse.BrowseRoot, is_object=True)
    walk(browse.BrowsePage, is_object=True)
    enums[browse.EntryKind.__name__] = browse.EntryKind
    return objects, enums


def error_codes(base: type[ChromecastPlaylistError] = ChromecastPlaylistError) -> set[str]:
    return {base.code, *(c for sub in base.__subclasses__() for c in error_codes(sub))}


EVENT_ROWS = {unquote(row["Type"]): row for row in table("### 8.2 Server to client")}


# ---- M7.2.2: routes ------------------------------------------------------------------------


def test_route_index_has_no_duplicates_and_names_real_steps() -> None:
    assert len(DOC_ROUTES) == len(ROUTES)
    if not PLAN:
        return
    steps = plan_steps()
    for row in ROUTES:
        assert row["Step"] in steps, row


def test_every_api_route_needs_a_session_and_writes_need_csrf() -> None:
    for row in ROUTES:
        method, path = row["Method"], unquote(row["Path"])
        if not path.startswith("/api/") or (method, path) == ("POST", "/api/login"):
            want = "public"
        else:
            want = "session" if method == "GET" else "session+csrf"
        assert row["Auth"] == want, (method, path)


def test_commands_and_routes_point_at_each_other() -> None:
    by_route = {
        (row["Method"], unquote(row["Path"])): {
            t for t in ticked(row["Command / response"]) if t in commands.COMMANDS
        }
        for row in ROUTES
    }
    for name, row in COMMAND_ROWS.items():
        for route in _ROUTE.findall(row["REST"]):
            assert route in DOC_ROUTES, (name, route)
            assert name in by_route[route], (name, route)
    for route, names in by_route.items():
        for name in names:
            assert route in _ROUTE.findall(COMMAND_ROWS[name]["REST"]), (name, route)


def test_app_route_comparison_sees_every_kind_of_route(tmp_path: Path) -> None:
    """The helper the drift test uses: an app built from the index gives the index back."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response()

    app = web.Application()
    for method, path in sorted(DOC_ROUTES):
        if path == "/static/{tail}":
            app.router.add_static("/static", tmp_path)
        else:
            app.router.add_route(method, path, handler)
    assert app_routes(app) == DOC_ROUTES
    app.router.add_get("/api/undocumented", handler)
    assert app_routes(app) - DOC_ROUTES == {("GET", "/api/undocumented")}


def test_web_app_routes_match_the_document() -> None:
    """Every route of the app is documented; a documented route of a finished step exists."""
    done = done_steps()
    if importlib.util.find_spec("chromecastplaylist.web.server") is None:
        assert "M7.3" not in done, "M7.3 is ticked but web/server.py does not exist"
        pytest.skip("web/server.py is built in M7.3")
    from chromecastplaylist.web import server  # type: ignore[attr-defined]

    # M7.3 contract: create_app() builds the web app without starting it (fakes for the core).
    actual = app_routes(server.create_app())
    assert actual - DOC_ROUTES == set(), "routes missing from assets/docs/api.md"
    owed = {(row["Method"], unquote(row["Path"])) for row in ROUTES if row["Step"] in done}
    assert owed - actual == set(), "documented routes of finished steps missing from the app"


def test_done_steps_reads_the_plan() -> None:
    plan = "- [x] M1.1.1 a\n- [x] M1.1.2 b\n- [x] M1.2.1 c\n- [ ] M1.2.2 d\n"
    assert done_steps(plan) == {"M1.1"}


# ---- commands, events and objects ----------------------------------------------------------


def test_command_table_matches_core_commands() -> None:
    assert set(COMMAND_ROWS) == set(commands.COMMANDS)
    for name, cls in commands.COMMANDS.items():
        assert fields_cell(COMMAND_ROWS[name]["Fields"]) == expected_fields(
            cls, optional_mark=True
        ), name


def test_commands_carrying_paths_are_refused_on_the_socket() -> None:
    """A path may only come from the browse allow-list (POST /api/load), never from a frame."""
    for name, cls in commands.COMMANDS.items():
        hints = typing.get_type_hints(cls)
        carries_path = any(Path in _leaves(tp) for tp in hints.values())
        ws = COMMAND_ROWS[name]["WebSocket"]
        if carries_path:
            assert ws.startswith("no"), name
        elif name == "update_settings":
            assert ws == "allow-list only"
        else:
            assert ws == "yes", name


def test_event_table_matches_core_events() -> None:
    assert set(EVENT_ROWS) == set(events.EVENTS) | WEB_ONLY_SERVER_FRAMES
    assert not WEB_ONLY_SERVER_FRAMES & set(events.EVENTS)
    for name, cls in events.EVENTS.items():
        assert fields_cell(EVENT_ROWS[name]["Fields"]) == expected_fields(
            cls, optional_mark=True
        ), name


def test_client_frames_do_not_collide_with_commands() -> None:
    rows = table("### 8.3 Client to server")
    own = {unquote(row["Type"]) for row in rows if row["Type"].startswith("`")}
    assert own == WEB_ONLY_CLIENT_FRAMES
    assert not own & set(commands.COMMANDS)


def test_object_tables_match_the_dataclasses() -> None:
    objects, _ = reachable()
    documented = object_tables()
    assert set(documented) == set(objects)
    for name, cls in objects.items():
        got = {unquote(r["Field"]): unquote(r["Type"]) for r in documented[name]}
        want = expected_fields(cls, optional_mark=False)
        if cls is Settings:
            want = {k: v for k, v in want.items() if k not in WEB_HIDDEN_SETTINGS}
        assert got == want, name


def test_settings_view_hides_server_paths_and_marks_the_allow_list() -> None:
    rows = object_tables()["Settings"]
    names = {unquote(r["Field"]) for r in rows}
    assert not names & WEB_HIDDEN_SETTINGS
    editable = {unquote(r["Field"]) for r in rows if r["Notes"].startswith("editable")}
    assert editable == WEB_EDITABLE_SETTINGS
    update_fields = {f.name for f in dataclasses.fields(commands.UpdateSettings)}
    assert update_fields >= WEB_EDITABLE_SETTINGS
    for secret in ("web_pin", "ffmpeg_path", "web_roots", "theme"):
        assert secret not in WEB_EDITABLE_SETTINGS


def test_enum_table_matches_core_enums() -> None:
    _, enums = reachable()
    rows = {
        unquote(r["Enum"]): [unquote(v) for v in r["Values"].split(", ")]
        for r in table("## 12. Enums")
    }
    assert set(rows) == set(enums)
    for name, enum in enums.items():
        assert rows[name] == [m.value for m in enum], name


def test_examples_decode_with_the_core_codec() -> None:
    blocks = re.findall(r"^```json (command|event)\n(.*?)\n```$", DOC, re.MULTILINE | re.DOTALL)
    assert {kind for kind, _ in blocks} == {"command", "event"}
    for kind, text in blocks:
        if kind == "command":
            commands.command_from_json(text)
        else:
            data = json.loads(text)
            assert isinstance(data.get("seq"), int)
            event = events.event_from_json(text)
            extra = set(data) - set(event.to_dict())
            assert extra <= {"seq", "message"}, extra
            if isinstance(event, events.ErrorOccurred):
                assert data["message"] == errors.user_text(event.code, event.detail)


# ---- M7.2.3: error codes -------------------------------------------------------------------


def test_every_core_error_code_is_documented_with_its_user_text() -> None:
    rows = {unquote(r["Code"]): r["User text"] for r in table("## 9. Error codes (core)")}
    assert set(rows) == error_codes(), "api.md section 9 and core/errors.py differ"
    assert rows == dict(errors.USER_TEXT)
    assert "transcode_filter_missing" in rows


def test_planned_web_codes_are_not_core_codes_yet_and_are_well_formed() -> None:
    rows = table("## 10. Error codes (web layer, planned)")
    steps = plan_steps()
    for row in rows:
        code = unquote(row["Code"])
        assert _CODE.fullmatch(code), code
        assert code not in errors.USER_TEXT, f"{code} is in core/errors.py: move it to section 9"
        assert row["User text"] and row["User text"] not in errors.USER_TEXT.values()
        assert not PLAN or row["Step"] in steps
        assert row["HTTP"].isdigit()


def test_contract_check_catches_a_missing_code() -> None:
    """A code added to core/errors.py without a row here fails the code-table test."""
    doc = DOC.replace("| `transcode_filter_missing` |", "| `transcode_filter_gone` |")
    rows = {unquote(r["Code"]) for r in table("## 9. Error codes (core)", doc)}
    assert "transcode_filter_missing" in error_codes() - rows


def test_http_status_paragraph_names_only_documented_codes() -> None:
    """Tester: a code in the "HTTP status per code" paragraph must have a row in 9 or 10."""
    para = next(p for p in DOC.splitlines() if p.startswith("HTTP status per code:"))
    known = {unquote(r["Code"]) for r in table("## 9. Error codes (core)")}
    known |= {unquote(r["Code"]) for r in table("## 10. Error codes (web layer, planned)")}
    named = {c for c in _TICKED.findall(para) if _CODE.fullmatch(c)}
    assert named - known - {"config_invalid"} == set()  # config_invalid: subclass family
    assert len(named) > 20
