"""Every ``creek`` command shown in the docs is one Creek accepts (#2402).

``docs/ingestion.md`` told a new person to run ``--type documents`` and
``--type images``, which Creek refuses. This reads each command out of the
docs' code blocks and checks its name, its options and its ``--type``.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import pytest
from typer.main import get_command

from creek.ingest import INGESTOR_REGISTRY
from creek.main import app
from creek.surface_modes import LINK_METHODS, REPORT_TYPES

_ROOT = Path(__file__).resolve().parents[1]
_PAGES = [_ROOT / "README.md", *sorted((_ROOT / "docs").glob("*.md"))]
_FENCE = re.compile(r"^```(?:bash|sh|shell|console)?\n(.*?)^```", re.M | re.S)
_CHOICES = {
    ("ingest", "--type"): frozenset(INGESTOR_REGISTRY),
    ("report", "--type"): frozenset(REPORT_TYPES),
    ("link", "--method"): frozenset(LINK_METHODS),
}


def _documented_commands() -> list[tuple[str, list[str]]]:
    """Return each documented ``creek`` command as ``(page, words)``."""
    found = []
    for page in _PAGES:
        for block in _FENCE.findall(page.read_text(encoding="utf-8")):
            for line in block.replace("\\\n", " ").splitlines():
                if not line.strip().startswith("creek "):
                    continue
                words = shlex.split(line, comments=True)
                found.append((page.name, words[1:]))
    return found


def _problem(words: list[str]) -> str | None:
    """Return why Creek would refuse a command, or ``None``.

    Args:
        words: The command line after ``creek``.

    Returns:
        A short reason naming the word at fault.
    """
    command: Any = get_command(app)
    path: list[str] = []
    rest = words.copy()
    while hasattr(command, "commands") and rest and not rest[0].startswith("-"):
        name = rest.pop(0)
        if name not in command.commands:
            return f"no command {name!r}"
        path.append(name)
        command = command.commands[name]
    options = {"--help"} | {name for param in command.params for name in param.opts}
    options |= {name for param in command.params for name in param.secondary_opts}
    for position, word in enumerate(rest):
        option, _, inline = word.partition("=")
        if not re.match(r"--?[a-z]", word):
            continue
        if option not in options:
            return f"{' '.join(path)} has no option {option}"
        allowed = _CHOICES.get((path[0] if path else "", option))
        value = inline or (rest[position + 1] if position + 1 < len(rest) else "")
        if allowed is not None and value[:1] not in "<$" and value not in allowed:
            return f"{' '.join(path)} {option} does not take {value!r}"
    return None


def test_the_docs_show_commands_at_all() -> None:
    """The check below would pass on an empty list."""
    assert len(_documented_commands()) > 50


@pytest.mark.parametrize(
    ("words", "problem"),
    [
        (["ingest", "--type", "documents"], "ingest --type does not take 'documents'"),
        (["ingest", "--kind", "document"], "ingest has no option --kind"),
        (["digest"], "no command 'digest'"),
        (["report", "--type", "voice"], None),
    ],
)
def test_a_wrong_command_is_noticed(words: list[str], problem: str | None) -> None:
    """The check names each kind of mistake it exists for."""
    assert _problem(words) == problem


def test_every_documented_command_is_accepted() -> None:
    """No page shows a command, an option or a type that Creek refuses."""
    wrong = [
        f"{page}: creek {' '.join(words)}: {problem}"
        for page, words in _documented_commands()
        if (problem := _problem(words)) is not None
    ]
    assert wrong == []
