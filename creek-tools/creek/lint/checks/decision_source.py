"""Deterministic check: Decision notes whose source fragment is now withheld (#1488).

A Decision note's filename is its source fragment's title. #1431 stopped
:func:`creek.generate.decisions.generate_decisions` writing one for an
``intimate`` fragment, but that fix looks forward only: the fragment is
screened out *before* detection, so a note an older run already wrote is never
re-detected, never re-resolved and never removed. This check is what notices
it, and it reports two different conditions, told apart by their token:

* :data:`RULE_SOURCE_INTIMATE` — the source fragment exists and reads as
  ``intimate``. :func:`~creek.classify.privacy_filter.raw_privacy_tier` does
  the reading, so a source that declares no ``privacy_tier`` ranks wherever
  :mod:`creek.vault.tier_reading` puts one. This check has no rule of its own.
* :data:`RULE_SOURCE_MISSING` — no fragment in the vault declares that id. The
  note has outlived the fragment it was made from.

**Reports only, and that is the decision, not a gap.** A Decision note may hold
prose its owner wrote beneath the generated sections, and renaming one breaks
every link to it. Neither is a call a lint run gets to make, so the finding
names the note and the owner renames or deletes it.

**Names the note's path and the fragment id, never the ``title:``.** The title
is the value that leaks, and ``creek state`` appends the lint report verbatim.
The path is the one locator a report can give, and every other check gives it
too; nothing else from inside the note is copied. An id that is not shaped like
one Creek generates is hand-typed text, so it is described and not quoted.
"""

from __future__ import annotations

import re
from datetime import datetime  # noqa: TC003  # used at runtime as a parameter type
from pathlib import Path  # noqa: TC003  # plain stdlib import; no lazy benefit
from typing import Final

from creek.classify.privacy_filter import max_source_tier, raw_privacy_tier
from creek.generate.decisions import _recorded_decision_source
from creek.lint._result import CheckResult
from creek.models import PrivacyTier
from creek.vault.links import read_header_meta
from creek.vault.reader import CORPUS_SUBDIRS

RULE_SOURCE_INTIMATE: Final[str] = "source-intimate"
RULE_SOURCE_MISSING: Final[str] = "source-missing"
"""Stable finding tokens, one per condition, so the two halves stay greppable."""

_DECISIONS_SUBDIR: Final[str] = "08-Decisions"

_FRAGMENT_ID_RE: Final[re.Pattern[str]] = re.compile(r"frag-[\w-]+")
"""The shape of an id Creek generates. Anything else is not quoted back."""


def _recorded_sources(vault_path: Path) -> list[tuple[Path, str]]:
    """Return every Decision note that records a source fragment, with its id.

    Args:
        vault_path: Vault root to scan.

    Returns:
        ``(note path, fragment id)`` pairs in path order. A note with no
        recorded source is one its owner wrote by hand, and is left out.
    """
    return [
        (note, source)
        for note in sorted((vault_path / _DECISIONS_SUBDIR).rglob("*.md"))
        if (source := _recorded_decision_source(note)) is not None
    ]


def _tiers_by_id(vault_path: Path, wanted: frozenset[str]) -> dict[str, PrivacyTier]:
    """Read the tier of every *wanted* fragment, straight off its frontmatter.

    Header-only, because neither question needs a body. Two files claiming one
    id resolve to the more sensitive of the two.

    Args:
        vault_path: Vault root to scan.
        wanted: The fragment ids Decision notes record.

    Returns:
        ``{fragment id: tier}``, without an entry for an id nothing declares.
    """
    tiers: dict[str, PrivacyTier] = {}
    for subdir in CORPUS_SUBDIRS:
        for path in sorted((vault_path / subdir).rglob("*.md")):
            meta = read_header_meta(path)
            fragment_id = meta.get("id")
            if not isinstance(fragment_id, str) or fragment_id not in wanted:
                continue
            tier = raw_privacy_tier(meta)
            known = tiers.get(fragment_id)
            tiers[fragment_id] = (
                tier if known is None else max_source_tier((known, tier))
            )
    return tiers


def _describe_id(fragment_id: str) -> str:
    """Return *fragment_id* for a finding, or a stand-in for hand-typed text."""
    if _FRAGMENT_ID_RE.fullmatch(fragment_id):
        return f"`{fragment_id}`"
    return "a hand-typed source"


def _finding(
    note: Path,
    fragment_id: str,
    tiers: dict[str, PrivacyTier],
) -> str | None:
    """Render the finding for one note, or ``None`` when its source is fine.

    Args:
        note: The note's vault-relative path.
        fragment_id: The source fragment id it records.
        tiers: The tier of every recorded source that exists.

    Returns:
        The finding line, or ``None``.
    """
    tier = tiers.get(fragment_id)
    source = _describe_id(fragment_id)
    if tier is None:
        return (
            f"- {RULE_SOURCE_MISSING}: `{note}` — no fragment in the vault has "
            f"the id it records ({source})"
        )
    if tier is PrivacyTier.INTIMATE:
        return (
            f"- {RULE_SOURCE_INTIMATE}: `{note}` — its source fragment "
            f"({source}) is intimate, and the filename is that fragment's title"
        )
    return None


def run(vault_path: Path, *, since: datetime | None = None) -> CheckResult:
    """Report Decision notes whose source fragment is intimate or gone.

    Args:
        vault_path: Vault root to scan.
        since: Accepted for registry uniformity and unused. A fragment can turn
            intimate long after its note was written, so a window could only
            hide a finding that is still live.

    Returns:
        One finding per affected note, in path order.
    """
    del since
    recorded = _recorded_sources(vault_path)
    tiers = (
        _tiers_by_id(vault_path, frozenset(source for _note, source in recorded))
        if recorded
        else {}
    )
    findings = [
        line
        for note, source in recorded
        if (line := _finding(note.relative_to(vault_path), source, tiers)) is not None
    ]
    # One count over both halves: ``creek.lint`` returns the summary to an MCP
    # caller at any ceiling, and how many are intimate is not theirs to know.
    return CheckResult(
        name="decision-source",
        summary=(
            f"{len(findings)} Decision note(s) whose source fragment is "
            "intimate or gone"
        ),
        findings=findings,
    )
