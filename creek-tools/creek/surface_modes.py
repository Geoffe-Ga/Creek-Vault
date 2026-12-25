"""The value-dispatch vocabularies every Creek frontend must agree on.

Two commands dispatch on the *value* of a flag rather than on its presence —
``creek link --method`` and ``creek report --type`` — and each is exposed
twice: once by :mod:`creek.cli` and once by a tool wrapper in
:mod:`creek_mcp.tools`. Until #1252/#1253 each frontend carried its own
retyped copy of the accepted values, and both copies had silently drifted:
``creek_mcp.tools.link`` had lost ``"threads"`` (the whole thread half of
#880, unreachable over MCP), and ``creek_mcp.tools.report`` advertised six of
eleven types.

Neither bug was a typo; both were the *mechanism*. A hand-maintained second
copy fails open — a new CLI mode simply never appears on the other surface, no
error is raised at import or at call time, and the only symptom is a caller
being told the mode does not exist. So the copies are gone: this module is the
one declaration, and every frontend reads it.

Adding a mode means adding it **here**. Both frontends then accept it
immediately, which is the point — and the wiring contract
(``tests/test_wiring_contract.py``) compares what each surface *advertises to a
caller* rather than the constant it imports, so a re-introduced copy is caught
by behaviour rather than by inspection.

Being reachable is not the same as being *served*: a mode this module names
that a frontend genuinely cannot honour must be refused **by name and with a
stated reason** (see ``creek_mcp.tools.report``'s ``wavelength`` period
refusal). Dropping it from the advertised set is what produced #1253 in the first place.

This module deliberately imports nothing. It is read at ``creek.cli`` import
time, which is on the critical path of every CLI invocation, and it is read by
MCP tool wrappers that must not drag a frontend's dependencies in behind it.
"""

from __future__ import annotations

from typing import Final

LINK_METHODS: Final[tuple[str, ...]] = (
    "embeddings",
    "eddies",
    "threads",
)
"""Linker stages ``creek link`` / ``creek.link`` accept, in help-text order.

Mirrors the dispatch inside :func:`creek.link.link_engine.run_link`, which is
where each name is turned into a linker. ``temporal`` is gone (#2159): it
scored pairs by a hand-weighted label score and persisted nothing.
"""

REPORT_TYPES: Final[tuple[str, ...]] = (
    "tags",
    "unnamed",
    "voice",
    "fingerprint",
    "decisions",
    "lexicon",
    "rhetorical-patterns",
    "mode-profiles",
    "paradox",
    "synchronicity",
    "wavelength",
)
"""Report types ``creek report`` / ``creek.report`` accept, in dispatch order.

Ten of these are keys of :data:`creek.cli._REPORT_DISPATCH`; ``wavelength`` is
the eleventh and is special-cased by ``creek report`` because it needs
``--period``, so enumerating that dict alone under-covers the surface by one —
the trap #1027 documented. ``tests/test_wiring_contract.py``'s
``test_report_error_message_lists_exactly_the_declared_types`` pins this tuple
against the dispatch dict so the two cannot drift apart either.
"""

_NO_VOICE_YET: Final[str] = (
    "no qualifying exemplars found. A note counts once it is your own writing "
    "and a model has sorted it, giving it a voice register and reading it as "
    "settled or conviction"
)

_NOTHING_WRITTEN: Final[dict[str, str]] = {
    "voice": f"No voice profiles generated: {_NO_VOICE_YET}.",
    "lexicon": f"No lexicon generated: {_NO_VOICE_YET}.",
    "rhetorical-patterns": f"No rhetorical patterns written: {_NO_VOICE_YET}.",
    "fingerprint": (
        "No voice fingerprint built: no self-authored fragments found in the vault."
    ),
    "decisions": "No decision notes generated: no new decision candidates found.",
    "mode-profiles": (
        "No mode profiles written: no classified-mode fragments found. A model "
        "has to sort your notes first."
    ),
    "paradox": (
        "No paradox notes generated: no contradictory fragment pairs beyond "
        "those already recorded in 10-Liminal/Paradoxes/."
    ),
    "synchronicity": (
        "No synchronicity notes generated: no cross-source pair a model judged "
        "a meaningful coincidence beyond those already recorded."
    ),
    "wavelength": (
        "No wavelength phase-map written: none of your fragments has a "
        "wavelength phase yet. Run `creek classify` first."
    ),
}
"""Why a report type wrote no file (#2430). ``tags`` and ``unnamed`` always do."""

_DECISIONS_SCREENED: Final[str] = (
    "No decision notes generated: no new candidates among the fragments this "
    "report could read."
)
"""Said when some were withheld: "none found" would be false of those (#1487)."""


def nothing_written(report_type: str, *, withheld: int = 0) -> str | None:
    """Return why *report_type* wrote no file, in the words every frontend uses.

    An assistant told only ``ok`` and an empty list tells the owner that the
    report was made (#2430).

    Args:
        report_type: One of :data:`REPORT_TYPES`.
        withheld: How many fragments the ``decisions`` report could not read.

    Returns:
        The sentence, or ``None`` for a type that always writes a file.
    """
    if report_type == "decisions" and withheld:
        return _DECISIONS_SCREENED
    return _NOTHING_WRITTEN.get(report_type)
