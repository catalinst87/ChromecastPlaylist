"""M10.1.3/.4: the README and the issue templates name real paths, real CLI commands and
options, and no LAN address."""

import argparse
import ipaddress
import re
import shlex
from pathlib import Path

import pytest

from chromecastplaylist.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / ".github" / "ISSUE_TEMPLATE"
DOCS = [ROOT / "README.md", TEMPLATES / "bug_report.md", TEMPLATES / "device_profile.md"]
_REPO_PATH = re.compile(
    r"(?<![\w/.~-])(?:docs|packaging|scripts|src|data|tests|assets|\.github)/[\w./-]*[\w/]"
)
_INLINE = re.compile(r"`([^`\n]+)`")
_UV_RUN = re.compile(r"^uv run (?:--[\w-]+ )*")  # `uv run --locked --no-dev chromecastplaylist`
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _subcommands() -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    parser = build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return parser, dict(action.choices)
    raise AssertionError("no subcommands")


def _code_lines(text: str) -> list[str]:
    """Inline code spans and the lines of fenced blocks."""
    blocks = re.findall(r"^```[^\n]*\n(.*?)^```", text, flags=re.MULTILINE | re.DOTALL)
    return _INLINE.findall(re.sub(r"^```.*?^```", "", text, flags=re.MULTILINE | re.DOTALL)) + [
        line for block in blocks for line in block.splitlines()
    ]


def _subcommand_rows(text: str) -> list[str]:
    """First-column code spans of the README's "| Subcommand | Purpose |" table."""
    table = re.search(r"^\| Subcommand \|.*?(?=^[^|])", text, flags=re.MULTILINE | re.DOTALL)
    rows = table.group(0).splitlines()[2:] if table else []
    return [m.group(1) for row in rows if (m := re.match(r"\| `([^`\n]+)` \|", row))]


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_named_repo_paths_exist(doc: Path) -> None:
    text = _text(doc).replace("\\", "/")  # Windows command lines name the same files
    found = {m.group(0).rstrip(".") for m in _REPO_PATH.finditer(text)}
    assert found or doc.name == "bug_report.md"
    missing = sorted(p for p in found if "<" not in p and not (ROOT / p).exists())
    assert not missing


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_cli_commands_and_options_match_the_parser(doc: Path) -> None:
    main, subs = _subcommands()
    every_option = {o for p in (main, *subs.values()) for a in p._actions for o in a.option_strings}
    checked = 0
    text = _text(doc)
    rows = [f"chromecastplaylist {row}" for row in _subcommand_rows(text)]
    for line in _code_lines(text) + rows:
        line = _UV_RUN.sub("", line.strip())
        if line.split(" ", 1)[0] == "chromecastplaylist":
            words = shlex.split(line.split("#", 1)[0])
            assert words[0] == "chromecastplaylist", line
            command = next((w for w in words[1:] if not w.startswith("-")), None)
            if command in ("COMMAND", None):  # the generic "COMMAND --help" or no command
                allowed = {o for a in main._actions for o in a.option_strings}
            else:
                assert command in subs, line
                allowed = {
                    o for p in (main, subs[command]) for a in p._actions for o in a.option_strings
                }
            options = [w.split("=")[0] for w in words if w.startswith("--")]
            assert set(options) <= allowed, line
            checked += 1
        elif line.startswith("--"):  # an option named on its own, like `--host IP`
            assert line.split()[0] in every_option, line
            checked += 1
    assert checked or doc.name == "bug_report.md"


def test_readme_covers_every_subcommand() -> None:
    text = _text(ROOT / "README.md")
    _, subs = _subcommands()
    listed = {row.split()[0] for row in _subcommand_rows(text)}
    assert [c for c in subs if c not in listed and f"`chromecastplaylist {c}" not in text] == []


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_no_lan_address(doc: Path) -> None:
    for m in _IPV4.finditer(_text(doc)):
        address = ipaddress.ip_address(m.group(0))
        assert m.group(0) in ("0.0.0.0", "127.0.0.1") or any(  # noqa: S104
            address in net for net in _DOC_NETS
        ), m.group(0)


def test_bug_report_asks_for_the_diagnostics_bundle() -> None:
    text = _text(TEMPLATES / "bug_report.md")
    assert text.startswith("---\nname: Bug report\n")
    assert "Tools > Save diagnostics..." in text
    assert "[ ] I attached the diagnostics bundle" in text
