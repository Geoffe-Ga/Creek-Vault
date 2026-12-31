"""Materialise ``04-Praxis/`` pages from explicit-praxis fragments (#2122).

The model stamps ``praxis_potential: explicit`` on a fragment that writes a
practice down (#2158), but until #2122 nothing turned that
verdict into a :class:`~creek.models.Praxis` entity:
:meth:`creek.vault.writer.VaultWriter.write_praxis` had no caller, so
``04-Praxis/`` stayed empty in every vault and
``ReflectionResponse.related_praxis`` (:mod:`creek_mcp.compiled_pages`) could
never return anything. This module is that missing writer pass. Both
orchestrators — the ``creek classify`` engine (and through it ``POST
/v1/classifications``) and the ``creek process`` pipeline — call
:func:`write_praxis_pages` while they still hold the vault content-mutation
lock, so a page is written in the same load-to-write window as the verdict
that justifies it.

Rules this pass keeps:

* **Only the owner's.** Advice in an assistant's answer is not a practice of
  theirs (#2554).
* **Only ``explicit``.** ``latent`` is a practice the author has not named;
  proposing one would be guessing.
* **Only with the model's type.** The page's ``praxis_type``, and so its
  folder, is the fragment's ``praxis_type``: the model's ``praxis.type``
  answer (#2186) — ``habit`` → ``Daily/``, ``commitment`` → ``Seasonal/``,
  ``insight`` → ``Situational/``. An ``explicit`` fragment with no type gets
  **no page** and one entry in :attr:`PraxisWriteSummary.errors`; it is never
  given a type read off its body.
* **Proposed, never promoted.** Every page is written ``status: proposed``.
  Only the owner moves it on.
* **In plain words.** The page opens with the model's ``praxis.explanation``,
  asked for in the same call as the verdict, or with the note's own first
  words when there is none (:func:`page_words`).
* **Never a second page, never a rewrite.** Dedupe is by ``derived_from``
  across the whole of ``04-Praxis/``, whatever a page's status or subfolder.
  A fragment that already has a page — written by an earlier run, moved by
  the owner, promoted to ``active`` — is skipped, so an owner's edit is never
  overwritten and a re-run converges.
* **The source's tier, never a lower one.** The page copies its source's
  first sentence, so it is stamped with the source's ``privacy_tier`` read
  off raw frontmatter (a fragment with none is ``personal``, ADR-0021; a value
  nobody can read is ``intimate``). The read-side
  gate in :mod:`creek_mcp.compiled_pages` still re-checks every contributor;
  the stamp is what any other whole-vault walker sees.
* **Says how it was derived.** Every page is stamped ``derived_by: model``
  (:data:`PRAXIS_DERIVED_BY_MODEL`, #2183): its verdict and its type are both
  the model's. Pages written before the stamp carry none and read as
  keyword-derived; they are never rewritten to add it.
* **Erasure follows provenance.** A page whose *only* source is a purged
  fragment is deleted by :class:`creek.purge.engine.PurgeEngine`, because its
  title and body are that fragment's words.

Until #2186 the type came from a keyword map over the body (habit language →
``habit``, pledge language → ``commitment``, else ``insight``), so "I
committed a fix this morning" filed as a Daily habit. Epic #2155 removed it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from creek._containment import escaping_child
from creek.classify.privacy_filter import raw_privacy_tier
from creek.models import Praxis, PraxisPotential, PraxisType, PrivacyTier
from creek.opening_words import cut_on_a_word, opening_words, plain_lines
from creek.own_words import is_owners_own
from creek.vault.links import link_safe_name, read_header_meta
from creek.vault.notes_above import NotesAbove
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, try_load_fragment
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from creek.models import Fragment

logger = logging.getLogger(__name__)

PRAXIS_TITLE_MAX_CHARS: Final[int] = 80
"""Longest title a generated page may carry (the issue's bound)."""

_WORDS_MAX_CHARS: Final[int] = 280
"""The most of its source's words a generated page opens with."""

PRAXIS_ID_PREFIX: Final[str] = "praxis-"
"""Prefix of a generated page's id; the rest is the source fragment's id."""

_FRAGMENTS_RELDIR: Final[str] = "01-Fragments"
"""Where the source fragments live."""

_PRAXIS_RELDIR: Final[str] = "04-Praxis"
"""Where praxis pages live, in any subfolder."""

_SENTENCE_END_RE: Final[re.Pattern[str]] = re.compile(r"[.!?](?=\s|$)")
"""A sentence terminator followed by whitespace or the end of the text."""

PRAXIS_DERIVED_BY_MODEL: Final[str] = "model"
"""The ``derived_by`` stamp on every page this pass writes (#2183).

Since #2158 the model's verdict is the only producer of ``praxis_potential``
and since #2186 its ``praxis.type`` is the only producer of ``praxis_type``,
so a page written here is model-derived on both axes. A page without this
exact stamp (one written before it existed, or by hand) is reported as
keyword-derived by :mod:`creek_mcp.praxis_pages`.
"""

_NO_TYPE_REASON: Final[str] = "no praxis type from the model"
"""Fixed error reason for an ``explicit`` fragment the model left untyped."""


@dataclass(frozen=True)
class PraxisWriteSummary:
    """What one :func:`write_praxis_pages` pass did.

    Attributes:
        written: Pages this pass created.
        errors: One message per page that could not be written. Each names
            the source fragment id and a fixed reason or the exception type
            only — never a path or message, since both can carry vault
            content. An ``explicit`` fragment the model gave no type is one
            of them (#2186).
    """

    written: int
    errors: tuple[str, ...]


class MissingPraxisTypeError(ValueError):
    """An ``explicit`` fragment the model gave no praxis type (#2186)."""


def praxis_title(fragment: Fragment, body: str) -> str:
    """Name a praxis after its source's first sentence.

    Args:
        fragment: The source fragment; its title is the fallback.
        body: The fragment's markdown body.

    Returns:
        The first sentence of *body*'s first line of prose (embeds and
        Markdown marks stripped, whitespace collapsed; a line break ends a
        sentence too), bounded to :data:`PRAXIS_TITLE_MAX_CHARS`.
        Falls back to the fragment's own title when the body has no prose.
    """
    prose = next(iter(plain_lines(body)), "")
    end = _SENTENCE_END_RE.search(prose)
    sentence = prose[: end.end()] if end else prose
    return cut_on_a_word(
        sentence or " ".join(fragment.title.split()), PRAXIS_TITLE_MAX_CHARS
    )


def praxis_from_fragment(fragment: Fragment, body: str) -> Praxis:
    """Build the proposed :class:`~creek.models.Praxis` for *fragment*.

    Args:
        fragment: An explicit-praxis source fragment carrying the model's
            ``praxis_type``.
        body: Its markdown body; it names the page and never types it.

    Returns:
        A ``proposed`` praxis derived from exactly that fragment, with a
        deterministic id so the writer's own id index also refuses a twin.

    Raises:
        MissingPraxisTypeError: When the fragment carries no praxis type.
    """
    if fragment.praxis_type is None:
        raise MissingPraxisTypeError(fragment.id)
    return Praxis(
        id=f"{PRAXIS_ID_PREFIX}{fragment.id}",
        title=praxis_title(fragment, body),
        praxis_type=PraxisType(fragment.praxis_type),
        derived_from=[fragment.id],
    )


def page_words(fragment: Fragment, body: str, source: Path, tier: PrivacyTier) -> str:
    """Say what a praxis is in plain words, and link the note it came from.

    The words are the model's explanation, written in the answer that sorted
    the note. A note sorted before there was one, or a model that gave none,
    leaves the note's own first words. An intimate source is only linked:
    what it says stays in its own file, as an intimate paradox's does (#1506).

    Args:
        fragment: The source fragment.
        body: Its markdown body.
        source: Its file, which the page links.
        tier: The tier its header records.

    Returns:
        The page's body.
    """
    shown = link_safe_name(fragment.title) or source.stem
    link = f"From [[{source.stem}|{shown}]].\n"
    if tier is PrivacyTier.INTIMATE:
        return link
    words = fragment.praxis_explanation or opening_words(body, _WORDS_MAX_CHARS)
    return f"{words}\n\n{link}" if words else link


def praxis_page_sources(path: Path) -> list[str]:
    """Return the string ``derived_from`` ids of one praxis page.

    Args:
        path: A markdown file under ``04-Praxis``.

    Returns:
        The ids, or ``[]`` when the page is not ``type: praxis`` or its
        ``derived_from`` is not a list.
    """
    meta = read_header_meta(path)
    derived = meta.get("derived_from")
    if meta.get("type") != "praxis" or not isinstance(derived, list):
        return []
    return [entry for entry in derived if isinstance(entry, str)]


def derived_fragment_ids(vault_path: Path) -> set[str]:
    """Return every fragment id some ``04-Praxis`` page is derived from.

    Args:
        vault_path: Vault root.

    Returns:
        The union of every praxis page's ``derived_from`` ids, whatever the
        page's status or subfolder.
    """
    root = vault_path / _PRAXIS_RELDIR
    if not root.is_dir():
        return set()
    found: set[str] = set()
    for path in root.rglob("*.md"):
        found.update(praxis_page_sources(path))
    return found


def _explicit_candidates(
    vault_path: Path, skip: set[str], known: Iterable[Path] | None = None
) -> list[Path]:
    """Return the fragment files whose header says ``explicit``, header-only.

    Args:
        vault_path: Vault root.
        skip: Fragment ids that already have a page.
        known: The files a caller already knows are ``explicit`` — a classify
            pass that just wrote them. ``None`` rescans the whole corpus.
            Either way a file outside the fragments root is dropped, and an
            id that already has a page is skipped by :func:`_write_one`.

    Returns:
        Sorted fragment paths worth loading in full.
    """
    root = vault_path / _FRAGMENTS_RELDIR
    if not root.is_dir():
        return []
    resolved_root = root.resolve(strict=False)
    if known is not None:
        return sorted(p for p in known if not escaping_child(p, resolved_root))
    candidates: list[Path] = []
    for path in sorted(root.rglob("*.md")):
        if escaping_child(path, resolved_root):
            continue
        meta = read_header_meta(path)
        if meta.get("praxis_potential") != PraxisPotential.EXPLICIT.value:
            continue
        if meta.get("id") in skip:
            continue
        candidates.append(path)
    return candidates


def _write_one(
    writer: VaultWriter, path: Path, done: set[str], notes_above: NotesAbove
) -> str | None:
    """Write the page for one candidate fragment file.

    Args:
        writer: The vault writer.
        path: The candidate fragment file.
        done: Ids that already have a page; extended on success.
        notes_above: How private the note is that a part was split from.

    Returns:
        The written source id, or ``None`` when nothing was written.

    Raises:
        OSError: When the page could not be written.
        MissingPraxisTypeError: When the model gave the fragment no type.
    """
    try:
        record = try_load_fragment(path)
    except FRONTMATTER_LOAD_ERRORS:
        logger.debug("Skipping unreadable praxis candidate: %s", path)
        return None
    if record is None:
        return None
    fragment, body, raw = record
    if fragment.id in done or not is_owners_own(fragment):
        return None
    tier = raw_privacy_tier(notes_above.mark(raw))
    writer.write_praxis(
        praxis_from_fragment(fragment, body),
        privacy_tier=tier,
        derived_by=PRAXIS_DERIVED_BY_MODEL,
        body=page_words(fragment, body, path, tier),
    )
    done.add(fragment.id)
    return fragment.id


def write_praxis_pages(
    vault_path: Path, *, candidates: Iterable[Path] | None = None
) -> PraxisWriteSummary:
    """Write a proposed ``04-Praxis`` page for every explicit fragment lacking one.

    The caller must hold the vault content-mutation lock
    (:func:`creek.vault.mutations.hold_content_mutation`): this reads
    fragments and writes pages derived from them, the same load-to-write
    window classification itself holds the lock for.

    Args:
        vault_path: Vault root.
        candidates: The fragment files already known to be ``explicit``, so
            the corpus is not re-read header by header to find them; ``None``
            (every caller but a classify pass) rescans it.

    Returns:
        How many pages were written and which sources failed.
    """
    done = derived_fragment_ids(vault_path)
    found = _explicit_candidates(vault_path, done, candidates)
    if not found:
        return PraxisWriteSummary(written=0, errors=())
    try:
        writer = VaultWriter(vault_path=vault_path)
    except FileNotFoundError:
        # Not a scaffolded vault (no ``00-Creek-Meta``): there is nowhere a
        # provenance-logged page may go. Classification itself does not need
        # the scaffold, so this is a skipped stage, not a failed pass.
        logger.warning(
            "Skipping %d praxis page(s): vault layout incomplete; run `creek init`.",
            len(found),
        )
        return PraxisWriteSummary(written=0, errors=())
    written = 0
    errors: list[str] = []
    notes_above = NotesAbove(vault_path)
    for path in found:
        try:
            if _write_one(writer, path, done, notes_above) is not None:
                written += 1
        except MissingPraxisTypeError:
            source = read_header_meta(path).get("id", "?")
            errors.append(f"praxis page not written for {source}: {_NO_TYPE_REASON}")
        except OSError as exc:
            # The id comes from the header; the message and path stay out,
            # since both can carry vault content.
            source = read_header_meta(path).get("id", "?")
            errors.append(f"praxis page not written for {source}: {type(exc).__name__}")
    return PraxisWriteSummary(written=written, errors=tuple(errors))
