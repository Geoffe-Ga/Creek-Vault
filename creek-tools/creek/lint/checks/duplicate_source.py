"""Deterministic check: one source file held as fragments by two ingestors (#1384).

Before #1304 ``creek process`` kept the output of every ingestor that claimed a
file. It now keeps one, but the losers' fragments from older runs are still in
the vault: their ids differ from the winner's, so nothing matches them, and the
loser never runs over those files again. ``creek process`` names only the files
*its own* run contested, so a stray whose source file has since moved or been
deleted was reported by nothing. ``creek process`` asks this check too, and
says how many there are when there are any (#2470).

**More than one fragment per file is not the defect.** A workbook yields one
per sheet, a module one per function, a conversation one per turn. Two
*writers* is the defect, so fragments are grouped by the file they came from
and a group is reported only when it holds more than one writer. A writer is
identified by:

* ``source.platform``, which differs between almost every pair of ingestors; and
* for the platform ``other`` alone, whether ``authored_at`` is present.
  ``DocumentIngestor`` and ``GenericIngestor`` both write ``other`` for a
  ``.txt`` or ``.html`` file, which is the pair #1304 names, and only the
  generic one dates it from the file's modification time.

**Both spellings of a path are one file.** Ingest records a vault-relative or
digested key since #1575 and recorded the host path before it, so each is
passed through :func:`~creek.ingest.pipeline.derive_source_key` first. That is
also what keeps an absolute host path out of the report, which ``creek state``
appends verbatim.

**Reports only.** Which copy to keep is the owner's call, since either may have
been edited or linked by hand. ``creek purge fragment <id>`` removes one and
scrubs its references through :mod:`creek.purge.engine`.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime  # noqa: TC003  # used at runtime as a parameter type
from pathlib import Path  # noqa: TC003  # plain stdlib import; no lazy benefit
from typing import Final

import frontmatter

from creek.ingest.pipeline import derive_source_key
from creek.lint._result import CheckResult
from creek.models import SourcePlatform
from creek.vault.links import read_header_meta
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS

_FRAGMENTS_SUBDIR: Final[str] = "01-Fragments"
"""The one subtree surveyed: it is what ``creek purge source`` searches."""


@dataclass(frozen=True)
class _Member:
    """One fragment, as this check groups and reports it.

    Attributes:
        path: The fragment's file.
        fragment_id: Its declared id.
        platform: Its ``source.platform``.
        dated: Whether its frontmatter carries an ``authored_at``.
    """

    path: Path
    fragment_id: str
    platform: str
    dated: bool

    @property
    def writer(self) -> tuple[str, bool]:
        """Return the signature of the ingestor that wrote this fragment."""
        if self.platform == SourcePlatform.OTHER.value:
            return (self.platform, self.dated)
        return (self.platform, False)


def _member_of(path: Path) -> tuple[str, _Member] | None:
    """Return the recorded source of the fragment at *path*, and the fragment.

    Args:
        path: A markdown file under ``01-Fragments``.

    Returns:
        ``(source.original_file, member)``, or ``None`` for a file that is not
        a fragment or records no source file.
    """
    meta = read_header_meta(path)
    source = meta.get("source")
    if meta.get("type") != "fragment" or not isinstance(source, dict):
        return None
    original = source.get("original_file")
    if not isinstance(original, str) or not original:
        return None
    return original, _Member(
        path=path,
        fragment_id=str(meta.get("id")),
        platform=str(source.get("platform")),
        dated=meta.get("authored_at") is not None,
    )


def duplicated_sources(vault_path: Path) -> dict[str, list[_Member]]:
    """Group fragments by source file and keep the groups with two writers.

    Args:
        vault_path: Vault root to scan.

    Returns:
        ``{source key: members in path order}``, in key order.
    """
    groups: dict[str, list[_Member]] = defaultdict(list)
    for path in sorted((vault_path / _FRAGMENTS_SUBDIR).rglob("*.md")):
        found = _member_of(path)
        if found is not None:
            original, member = found
            groups[derive_source_key(original, vault_path)].append(member)
    return {
        key: members
        for key, members in sorted(groups.items())
        if len({member.writer for member in members}) > 1
    }


def _body_length(path: Path) -> int:
    """Return how many characters *path*'s body holds, frontmatter excluded.

    Read only for a fragment that is about to be reported, so a clean vault
    costs headers alone.
    """
    try:
        post = frontmatter.load(str(path))
    except FRONTMATTER_LOAD_ERRORS:
        return 0
    return len(post.content)


def run(vault_path: Path, *, since: datetime | None = None) -> CheckResult:
    """Report every source file whose fragments came from two ingestors.

    Args:
        vault_path: Vault root to scan.
        since: Accepted for registry uniformity and unused. Every stray
            predates #1304, so a recent window would hide all of them.

    Returns:
        One finding per fragment of each affected file: the file's key, then
        the fragment's id, path, platform and body length.
    """
    del since
    groups = duplicated_sources(vault_path)
    findings = [
        f"- `{key}` — `{member.fragment_id}` "
        f"(`{member.path.relative_to(vault_path)}`, platform {member.platform}, "
        f"{_body_length(member.path)} characters)"
        for key, members in groups.items()
        for member in members
    ]
    return CheckResult(
        name="duplicate-source",
        summary=f"{len(groups)} source file(s) held as fragments by two ingestors",
        findings=findings,
    )
