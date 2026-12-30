"""Notes filed at a lower privacy level than their original file names (#2632).

Before #1406 one slip anywhere in a file's header, such as a second colon in the
title, lost the ``privacy_tier: intimate`` under it, and the note was filed as
``personal``. A later import leaves a level on record alone (ADR-0021), so such
a note stays where a cloud model may read it, and nothing named it.

**Reports only, and calls nothing an error.** The vault doesn't record who set a
level. An owner who lowered one in the note, or marked the original after it was
imported, leaves the same trace as the slip did, and the level is theirs.

**The original is asked first.** Where it is gone or can't be opened, the note
can still answer: a header Creek couldn't read was kept whole at the top of the
note's text. With neither, the note is counted as one that can't be checked. A
note or folder that is a link out of the vault, or a folder that can't be opened,
is counted too: a check for leaks may not pass over a place in silence.

A finding holds the note's path and the two levels: never the mark as written,
nor the parser's message, nor the original's path, which may be a host path.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003  # used at runtime as a parameter type
from pathlib import Path
from typing import Final

import frontmatter

from creek._containment import escaping_child, survey_markdown
from creek.classify.privacy_filter import raw_privacy_tier, tier_sensitivity
from creek.config import CONFIG_LOAD_FAILURES, load_vault_config
from creek.ingest.base import normalize_encoding
from creek.ingest.markdown import MARKDOWN_EXTENSIONS, PrivacyMark, privacy_mark
from creek.ingest.source_roots import SourceRoots, configured_source_roots
from creek.lint._result import CheckResult
from creek.models import PrivacyTier
from creek.vault.links import read_header_meta
from creek.vault.reader import CORPUS_SUBDIRS, FRONTMATTER_LOAD_ERRORS

_NOTE_HOMES: Final[tuple[str, ...]] = (*CORPUS_SUBDIRS, "10-Liminal/Unnamed")
"""Where a filed note can be: the corpus, and where an owner sets one aside."""


def _sources(vault_path: Path) -> SourceRoots:
    """Return what finds an original again, in the vault or outside it.

    Settings that can't be loaded name no folder outside the vault, and must
    not cost the owner the rest of the lint report.
    """
    try:
        roots = configured_source_roots(load_vault_config(vault_path))
    except CONFIG_LOAD_FAILURES:
        roots = []
    return SourceRoots(vault_path, roots)


def _survey(vault_path: Path) -> tuple[list[Path], int]:
    """Return the pages in :data:`_NOTE_HOMES`, and how many places are closed.

    Args:
        vault_path: Vault root to scan.

    Returns:
        The pages, and the number of notes and folders that were not opened.
    """
    resolved = vault_path.resolve(strict=False)
    pages: list[Path] = []
    closed = 0
    for name in _NOTE_HOMES:
        home = vault_path / name
        if escaping_child(home, resolved) or escaping_child(home.parent, resolved):
            closed += 1
            continue
        found = survey_markdown(home)
        pages.extend(found.files)
        closed += found.refused + found.closed_folders
    return pages, closed


def _filed_note(path: Path) -> tuple[PrivacyTier, str] | None:
    """Return a note's level and its original, where that could name a stricter.

    Args:
        path: A page in one of :data:`_NOTE_HOMES`.

    Returns:
        ``(level, source.original_file)``, or ``None`` for a page that is no
        note, one already ``intimate``, and one from a format with no header.
    """
    meta = read_header_meta(path)
    source = meta.get("source")
    if meta.get("type") != "fragment" or not isinstance(source, dict):
        return None
    original = source.get("original_file")
    if (
        not isinstance(original, str)
        or Path(original).suffix.lower() not in MARKDOWN_EXTENSIONS
    ):
        return None
    tier = raw_privacy_tier(meta)
    return None if tier is PrivacyTier.INTIMATE else (tier, original)


def _original_text(original: str, sources: SourceRoots) -> str | None:
    """Return the text of a note's original, or ``None`` if it can't be read."""
    try:
        found = sources.locate(original)
        # Only a file: opening a pipe would wait for a writer.
        raw = found.read_bytes() if found.is_file() else None
    except OSError:
        return None
    return None if raw is None else normalize_encoding(raw)[0]


def _mark_kept_in(note: Path) -> PrivacyMark | None:
    """Return the mark in a header Creek couldn't read and left in the note."""
    try:
        post = frontmatter.load(str(note))
    except FRONTMATTER_LOAD_ERRORS:
        return None
    mark = privacy_mark(post.content)
    return None if mark is None or mark.readable else mark


def _finding(path: Path, tier: PrivacyTier, mark: PrivacyMark) -> str:
    """Return the line that names one note and both levels."""
    said = (
        f"its original says `{mark.tier.value}`"
        if mark.readable
        else "its original's privacy mark can't be read, which counts as "
        f"`{mark.tier.value}`"
    )
    return f"- `{path}`: the note is `{tier.value}`, {said}"


def run(vault_path: Path, *, since: datetime | None = None) -> CheckResult:
    """List every note less private than its original file asks for.

    Args:
        vault_path: Vault root to scan.
        since: Accepted for registry uniformity and unused. The notes this is
            for were filed before #1406, so a recent window would hide them.

    Returns:
        One finding per note, and in the summary how many can't be checked.
    """
    del since
    sources = _sources(vault_path)
    findings: list[str] = []
    unchecked = 0
    notes, closed = _survey(vault_path)
    for note in notes:
        filed = _filed_note(note)
        if filed is None:
            continue
        tier, original = filed
        text = _original_text(original, sources)
        mark = _mark_kept_in(note) if text is None else privacy_mark(text)
        if mark is None:
            if text is None:
                unchecked += 1
        elif tier_sensitivity(mark.tier) > tier_sensitivity(tier):
            findings.append(_finding(note.relative_to(vault_path), tier, mark))
    summary = f"{len(findings)} note(s) with a lower privacy level than their original"
    if findings:
        summary += ": right if you chose it, else change `privacy_tier` in the note"
    if unchecked:
        summary += (
            f"; can't check {unchecked} note(s) whose original can't be found or opened"
        )
    if closed:
        summary += (
            f"; didn't look in {closed} place(s) that are links out of the vault "
            "or can't be opened"
        )
    return CheckResult(name="privacy-level", summary=summary, findings=findings)
