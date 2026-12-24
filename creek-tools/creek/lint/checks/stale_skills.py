"""Deterministic check: voice skills written before their privacy gate (#1280).

``<vault>/creek-skills/`` is what the drafting tools and CrawDad read as voice
context. #971 stopped the generator quoting fragments above the caller's tier
ceiling, and #1284 stopped it naming threads and eddies built from them. Both
look forward only, so a tree generated earlier still carries those passages and
names until something replaces it, and nothing told its owner.

Every generated file already records ``generated_date``, so a file is stale
when that date is earlier than the gate which now covers its folder, or when it
has no readable date. The date says when the file was written and not by which
version, so a tree written *after* the gate by an older install still running
reads as fresh.

**The finding names a folder and a count, never a file.** A thread or eddy
skill's filename is a title, ``creek state`` appends this report verbatim, and
the titles worth warning about are exactly the ones that should not be copied.

**The remedy it names is true.** Regenerating overwrites the fixed folders and,
since #1280, also removes the thread and eddy skills the run no longer writes.
``.SKILL.md`` and ``.SIGNATURE.md`` files are separate trees that share a
folder, and each run replaces its own kind, so each is reported with its own
command. A skill somebody wrote by hand is not reported: no run would replace it.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003  # plain stdlib import; no lazy benefit
from typing import Final

from creek.generate.skills import (
    SIGNATURE_SUFFIX,
    SKILL_SUFFIX,
    TITLED_SKILL_DIRS,
    generated_skill_files,
)
from creek.lint._result import CheckResult
from creek.time import ensure_aware
from creek.vault.links import read_header_meta

_SKILL_TREE: Final[str] = "creek-skills"

CEILING_GATE: Final[datetime] = datetime(2026, 8, 10, 2, 12, 58, tzinfo=UTC)
"""When #971 (commit ``5dfd278``) gated the passages a skill may quote."""

MEMBER_TIER_GATE: Final[datetime] = datetime(2026, 8, 11, 0, 37, 18, tzinfo=UTC)
"""When #1284 (commit ``9444922``) gated thread and eddy skills by their members."""

_REMEDIES: Final[dict[str, str]] = {
    SKILL_SUFFIX: "creek skills generate --generate",
    SIGNATURE_SUFFIX: "creek skills generate --generate --signature-only",
}
"""The command that replaces each kind of skill file."""


def _generated_at(path: Path) -> datetime | None:
    """Return when *path* says it was generated, or ``None`` if it does not say.

    YAML may already have parsed the stamp. The generator writes a zone, so one
    without it was typed by hand and is read on the vault's own clock.
    """
    stamp = read_header_meta(path).get("generated_date")
    if isinstance(stamp, str):
        try:
            stamp = datetime.fromisoformat(stamp)
        except ValueError:
            return None
    return ensure_aware(stamp) if isinstance(stamp, datetime) else None


def _is_stale(path: Path) -> bool:
    """Return whether *path* was written before the gate covering its folder."""
    gate = MEMBER_TIER_GATE if path.parent.name in TITLED_SKILL_DIRS else CEILING_GATE
    generated = _generated_at(path)
    return generated is None or generated < gate


def run(vault_path: Path, *, since: datetime | None = None) -> CheckResult:
    """Count the voice skills written before the privacy gate, by folder.

    Args:
        vault_path: Vault root to scan.
        since: Accepted for registry uniformity and unused. Every stale file is
            old by definition, so a window could only hide them.

    Returns:
        One finding per folder and kind of file, each naming the command that
        replaces it. Empty for a tree generated since the gate, or no tree.
    """
    del since
    tree = vault_path / _SKILL_TREE
    stale = Counter(
        (path.parent.relative_to(vault_path).as_posix(), suffix)
        for suffix in _REMEDIES
        for path in generated_skill_files(tree, suffix)
        if _is_stale(path)
    )
    findings = [
        f"- `{folder}/`: {count} `*{suffix}` file(s) — replace them with "
        f"`{_REMEDIES[suffix]}`"
        for (folder, suffix), count in sorted(stale.items())
    ]
    return CheckResult(
        name="stale-skills",
        summary=(
            f"{stale.total()} voice skill file(s) written before private text "
            "was kept out of them"
        ),
        findings=findings,
    )
