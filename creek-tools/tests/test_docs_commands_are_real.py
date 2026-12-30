"""Every ``creek`` command shown in the docs is one Creek accepts (#2402).

``docs/ingestion.md`` told a new person to run ``--type documents`` and
``--type images``, which Creek refuses. This reads each command out of the
docs' code blocks and checks its name, its options and its ``--type``.

The guided walkthrough (``.claude/skills/creek-walkthrough``) told a new person's
guide to run ``classify --method rules`` and ``link --method temporal`` long after
both were deleted (#2634). It shows its commands in the middle of sentences, so
they are read from there, with one more rule: a command it shows with options
names the vault, because without ``--vault`` Creek would look for another one.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import pytest
from typer.exceptions import TyperException
from typer.main import get_command

from creek.cli import _CLASSIFY_METHODS
from creek.ingest import INGESTOR_REGISTRY
from creek.main import app
from creek.surface_modes import LINK_METHODS, REPORT_TYPES

_ROOT = Path(__file__).resolve().parents[1]
_PAGES = [_ROOT / "README.md", *sorted((_ROOT / "docs").glob("*.md"))]
_WALKTHROUGH = _ROOT.parent / ".claude" / "skills" / "creek-walkthrough"
_FENCE = re.compile(r"^```([^\n]*)\n(.*?)^```", re.M | re.S)
"""Every code block, whatever its language: skip one and the next pairs up wrong."""
_SHELL = frozenset({"", "bash", "sh", "shell", "console"})
_CHOICES = {
    ("ingest", "--type"): frozenset(INGESTOR_REGISTRY),
    ("report", "--type"): frozenset(REPORT_TYPES),
    ("link", "--method"): frozenset(LINK_METHODS),
    ("classify", "--method"): frozenset(_CLASSIFY_METHODS),
}
_INLINE = re.compile(r"`creek\s([^`]+)`")
_PLACEHOLDER = re.compile(r"<[^<>]+>")
_STAND_IN = "<0>"
"""One word for any ``<their path>``: it starts like a placeholder still."""


def _documented_commands() -> list[tuple[str, list[str]]]:
    """Return each documented ``creek`` command as ``(page, words)``."""
    found = []
    for page in _PAGES:
        for language, block in _FENCE.findall(page.read_text(encoding="utf-8")):
            if language not in _SHELL:
                continue
            for line in block.replace("\\\n", " ").splitlines():
                if not line.strip().startswith("creek "):
                    continue
                words = shlex.split(line, comments=True)
                found.append((page.name, words[1:]))
    return found


def _walkthrough_commands() -> list[tuple[str, list[str]]]:
    """Return each command in the walkthrough's sentences as ``(page, words)``."""
    found = []
    for page in sorted(_WALKTHROUGH.rglob("*.md")):
        for text in _INLINE.findall(page.read_text(encoding="utf-8")):
            words = shlex.split(_PLACEHOLDER.sub(_STAND_IN, text))
            if words[0] != _STAND_IN:
                found.append((page.name, words))
    return found


def _unparsed(words: list[str]) -> str | None:
    """Return why Creek could not read a whole command, or ``None``.

    This is Creek's own reading of the line, up to the moment it would start,
    so an option that has to be there and is missing is noticed as well.

    Args:
        words: The command line after ``creek``, its placeholders filled in.
    """
    command: Any = get_command(app)
    try:
        with command.make_context("creek", words.copy()) as context:
            name, found, rest = command.resolve_command(context, words.copy())
            found.make_context(name, rest, parent=context)
    except TyperException as refused:
        return refused.format_message()
    return None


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
    assert len(_documented_commands()) > 100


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


def test_the_walkthrough_shows_commands_in_every_working_stage() -> None:
    """The checks below would pass on an empty list, or on one stage's."""
    whole = {page for page, words in _walkthrough_commands() if "--vault" in words}
    assert len(whole) == 10, sorted(whole)


def test_every_walkthrough_command_is_accepted() -> None:
    """The walkthrough names no command, option or method that Creek refuses."""
    wrong = [
        f"{page}: creek {' '.join(words)}: {problem}"
        for page, words in _walkthrough_commands()
        if (problem := _problem(words)) is not None
    ]
    assert wrong == []


def test_every_walkthrough_command_runs_as_written() -> None:
    """A command shown with options names the vault and leaves nothing out."""
    wrong = []
    for page, words in _walkthrough_commands():
        if "--help" in words or not any(word.startswith("--") for word in words):
            continue
        filled = [word.replace(_STAND_IN, "0") for word in words]
        problem = _unparsed(filled) if "--vault" in words else "names no --vault"
        if problem is not None:
            wrong.append(f"{page}: creek {' '.join(words)}: {problem}")
    assert wrong == []


@pytest.mark.parametrize(
    ("words", "problem"),
    [
        (["compile", "0", "--vault", "0"], "Missing option '--target-id'."),
        (
            ["draft", "--index", "first"],
            "Invalid value for '--index': 'first' is not a valid int.",
        ),
        (["mine", "extra"], "Got unexpected extra argument(s) (extra)"),
        (["mine", "--vault", "0"], None),
    ],
)
def test_an_unreadable_command_is_noticed(
    words: list[str], problem: str | None
) -> None:
    """The whole-line check names what is missing or malformed."""
    assert _unparsed(words) == problem
