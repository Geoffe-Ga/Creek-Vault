"""Every ruff call in ``crawdad/scripts/`` must read the tree, not a cache.

Issue #1513, the crawdad half of #1119. Ruff keys its per-file cache on
mtime alone, so a change that leaves the mtime unchanged or restored
(``cp -p``, ``rsync -t``, a checkout of an older tree) leaves a cached
verdict standing. CI never has a ``.ruff_cache``, so ``check-all.sh`` can
report zero violations on a tree CI rejects.

creek-tools pins its own two scripts in ``tests/test_ruff_gate_parity.py``.
That module is not importable from crawdad's rootdir, so the small parser
below is local. It walks every script rather than naming today's two, so a
script added later is held to the flag without anyone remembering to list
it here.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

#: Tokens that end one command's argument vector.
_SHELL_OPERATORS = frozenset({"||", "&&", "|", ";", "&"})

#: The ruff subcommands that read or write the cache.
_CACHING_SUBCOMMANDS = frozenset({"check", "format"})

_CONTINUATION = re.compile(r"\\\n\s*")


def _ruff_invocations(script_text: str) -> list[list[str]]:
    """Return the argument vector of every ruff call in a shell script.

    Comments are dropped and continuations joined first, so neither prose
    naming a flag nor a flag on the next line can mislead the assertion.
    ``ruff``, ``./bin/ruff`` and ``python -m ruff`` are all recognised.

    Args:
        script_text: The full text of a shell script.

    Returns:
        One token list per call, starting at the ruff program name.
    """
    invocations: list[list[str]] = []
    for line in _CONTINUATION.sub(" ", script_text).splitlines():
        if "ruff" not in line or line.lstrip().startswith("#"):
            continue
        tokens = shlex.split(line, comments=True)
        for index, token in enumerate(tokens[:-1]):
            if Path(token).name != "ruff":
                continue
            if tokens[index + 1] not in _CACHING_SUBCOMMANDS:
                continue
            argv: list[str] = []
            for argument in tokens[index:]:
                if argument in _SHELL_OPERATORS:
                    break
                argv.append(argument)
            invocations.append(argv)
    return invocations


def test_every_ruff_call_passes_no_cache() -> None:
    """No crawdad gate script may answer from ``.ruff_cache``."""
    found = {
        script.name: _ruff_invocations(script.read_text(encoding="utf-8"))
        for script in sorted(_SCRIPTS.glob("*.sh"))
    }
    assert found.get("lint.sh"), "no ruff call was found in lint.sh"
    assert found.get("format.sh"), "no ruff call was found in format.sh"

    cached = [
        (name, argv)
        for name, calls in found.items()
        for argv in calls
        if "--no-cache" not in argv
    ]
    assert not cached, (
        "these ruff calls may answer from a cache CI never has, so "
        f"check-all.sh can pass a tree CI rejects (#1513): {cached!r}"
    )


@pytest.mark.parametrize(
    ("line", "is_cache_free"),
    [
        ("ruff check --no-cache crawdad", True),
        ("ruff check $FIX crawdad tests", False),
        ("ruff check crawdad  # still needs --no-cache", False),
        ("ruff check crawdad || echo --no-cache", False),
        ("python -m ruff format crawdad", False),
        ("ruff check crawdad \\\n    --no-cache", True),
    ],
)
def test_the_parser_reads_the_command_and_not_the_prose(
    line: str, is_cache_free: bool
) -> None:
    """A flag counts only when ruff itself receives it."""
    (argv,) = _ruff_invocations(line)
    assert ("--no-cache" in argv) is is_cache_free


def test_a_commented_out_call_is_not_a_call() -> None:
    """A comment quoting the command must not satisfy the presence check."""
    assert _ruff_invocations("# ruff check --no-cache crawdad") == []
