"""The compiled layer — threads, eddies and praxis — through a tier ceiling (#873).

``creek.reflect`` grounds its margin notes in the corpus fragments nearest an
entry. Those fragments *belong to* compiled structures — ``02-Threads/``
narrative currents and ``03-Eddies/`` topic clusters they carry ``threads:`` /
``eddies:`` wiki-links to, and ``04-Praxis/`` pages whose ``derived_from``
names them — and this module is the one place that turns a set of seed
fragment ids into the bounded, ceiling-admitted view of those structures that
:func:`creek_mcp.tools.reflect.reflect_tool` publishes as ``related_praxis`` /
``related_eddies`` / ``related_threads`` (threads since #2127, which also
publishes all three on letters).

**A compiled page is a laundering risk, and is treated as one.** An eddy page's
``description`` and ``fragment_count``, and a praxis page's body, are
*synthesised from fragments* — fragments the requesting caller may have no
right to. Neither page carries a ``privacy_tier`` of its own (see
:class:`creek.models.Eddy` and :class:`creek.models.Praxis`, which have no such
field), so there is nothing on the page itself to rank. That is the same shape
#1013 / #1538 closed for drafts, and the rule here is the same one:

    **Provenance authorizes; seeds only select.**

A seed id decides which pages are *candidates*. Whether a candidate may be
returned is decided by enumerating **every** fragment that page was compiled
from and admitting the page only when all of them are admitted under the
caller's ceiling. A page whose provenance cannot be enumerated in full is
**opaque**, and an opaque page is withheld — "no provenance" is never read as
"no sources". Concretely, a page is withheld when:

- any contributing fragment's tier exceeds the ceiling
  (:func:`provenance_admitted`);
- any contributing fragment id does not resolve to a fragment on disk at all,
  so its tier is unknown and unknowable;
- an eddy or thread page's own ``fragment_count`` disagrees with the number of member
  fragments that can be enumerated, which is what an above-ceiling,
  hand-deleted, purged or unreadable member looks like from here;
- a praxis page declares no ``derived_from`` at all, or declares one carrying a
  non-string entry;
- the page's own front matter is missing, malformed, or names a ``type`` other
  than the one being looked for.

Because the tier of every contributor is re-checked against the ceiling here,
the seed ids need not themselves be trusted: handing this function an
above-ceiling id widens the *candidate* set and admits nothing.

**No egress, no embeddings, no second sweep.** Every lookup here is a read of
vault markdown through the tolerant shared readers
(:func:`creek.vault.reader.iter_vault_fragments`,
:func:`creek.vault.links.read_header_meta`), which skip an unreadable or
malformed file rather than raising. Nothing in this module opens a socket,
loads a model, or embeds anything — ADR-0004's local-only guarantee is
inherited by construction, not by a runtime check.

**Fail-closed tier reading.** Contributor tiers come from
:func:`creek_mcp.tier_ceiling.frontmatter_tier` over the *raw* front matter, so
a fragment whose ``privacy_tier`` nobody can read ranks INTIMATE and cannot
contribute to a page a remote consumer is handed. One with the key missing
entirely ranks PERSONAL: the owner brought it in and has not marked it
(ADR-0021).
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from itertools import starmap
from operator import itemgetter
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from creek._containment import vault_markdown
from creek.models import PraxisStatus, PraxisType, PrivacyTier, ThreadStatus
from creek.vault.index import LinkKind, link_targets
from creek.vault.links import read_header_meta
from creek.vault.reader import iter_vault_fragments
from creek_mcp.praxis_words import (
    says_nothing,
    without_source_line,
    words_of_sources,
)
from creek_mcp.tier_ceiling import frontmatter_tier, tier_allowed, tier_sensitivity
from creek_mcp.vault_index import in_subtree, read_through_index, walk_order

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

    from creek.models import Fragment
    from creek.vault.index import IndexedFragment, VaultIndex
    from creek_mcp.tier_ceiling import TierCeiling

logger = logging.getLogger(__name__)

MAX_RELATED_PRAXIS: Final[int] = 3
"""Most praxis pages one reflection may carry (issue #873's suggested bound)."""

MAX_RELATED_EDDIES: Final[int] = 2
"""Most eddy pages one reflection may carry (issue #873's suggested bound)."""

MAX_RELATED_THREADS: Final[int] = 2
"""Most thread pages one reflection or letter may carry (#2127).

Matches :data:`MAX_RELATED_EDDIES`: a reflection is a note in the margin, not
a dashboard.
"""

EXCERPT_CHARS: Final[int] = 240
"""Hard cap on a praxis excerpt, in characters.

A bound rather than a summary: the excerpt is the page's own opening prose,
whitespace-collapsed and truncated. It is only ever taken from a page whose
whole provenance is already admitted, so the cap is about response size, not
about admission.
"""

_FRAGMENTS_SUBDIR: Final[str] = "01-Fragments"
_THREADS_SUBDIR: Final[str] = "02-Threads"
_EDDIES_SUBDIR: Final[str] = "03-Eddies"
_PRAXIS_SUBDIR: Final[str] = "04-Praxis"

_FENCE: Final[str] = "---"
_PRAXIS_TYPES: Final[frozenset[str]] = frozenset(member.value for member in PraxisType)
_PRAXIS_STATUSES: Final[frozenset[str]] = frozenset(
    member.value for member in PraxisStatus
)
_THREAD_STATUS_FOLDERS: Final[dict[str, str]] = {
    member.value.capitalize(): member.value for member in ThreadStatus
}
"""``02-Threads/`` subfolder -> the status it means.

The folder names are the ones :meth:`creek.vault.writer.VaultWriter.write_thread`
routes a thread into. A thread page anywhere else under ``02-Threads/`` has no
status this module can vouch for, so it is never published.
"""


class RelatedCompiled(NamedTuple):
    """The compiled structures one reflection or letter may carry.

    Every list is empty when nothing qualifies, which is what
    :func:`creek_mcp.tools.reflect.reflect_tool` renders as the fields being
    *absent* rather than present-and-empty.

    Attributes:
        praxis: At most :data:`MAX_RELATED_PRAXIS` ``{title, praxis_type,
            status, excerpt}`` mappings.
        eddies: At most :data:`MAX_RELATED_EDDIES` ``{title, description,
            fragment_count, formed}`` mappings.
        threads: At most :data:`MAX_RELATED_THREADS` ``{id, title, status}``
            mappings (#2127).
    """

    praxis: list[dict[str, Any]]
    eddies: list[dict[str, Any]]
    threads: list[dict[str, Any]]


class CompiledCorpus(NamedTuple):
    """The one corpus walk every compiled-page reader reads.

    Attributes:
        tier_by_id: Every fragment id on disk, mapped to its fail-closed tier.
            An id absent from this mapping is one whose tier is unknowable, and
            no page depending on it may be published.
        eddy_members: Eddy title -> the ordered, deduplicated ids of the
            fragments carrying an ``eddies:`` wiki-link to it.
        thread_members: Thread title -> the same, for ``threads:`` links.
        title_by_id: Fragment id -> its title, first file in walk order
            winning. Read only for a fragment a page's provenance already
            admits (:mod:`creek_mcp.praxis_pages`, #2183).
        origin_by_id: Fragment id -> its recorded ``source.origin_key``,
            first file in walk order winning; absent when it records none.
            Read only for an admitted source, to tell a caller's own journal
            entry (#2184).
    """

    tier_by_id: dict[str, PrivacyTier]
    eddy_members: dict[str, list[str]]
    thread_members: dict[str, list[str]]
    title_by_id: dict[str, str]
    origin_by_id: dict[str, str]


class _EddyPage(NamedTuple):
    """A well-formed ``03-Eddies/`` page's published fields."""

    title: str
    description: str
    fragment_count: int
    formed: str


class _ThreadPage(NamedTuple):
    """A well-formed ``02-Threads/<Status>/`` page's published fields."""

    id: str
    title: str
    status: str
    fragment_count: int


class PraxisPage(NamedTuple):
    """A well-formed ``04-Praxis/`` page's published fields plus its sources."""

    title: str
    praxis_type: str
    status: str
    derived_from: tuple[str, ...]
    excerpt: str


def _unique(ids: Iterable[str]) -> list[str]:
    """Return *ids* deduplicated, first occurrence first."""
    return list(dict.fromkeys(ids))


class _Contributor(NamedTuple):
    """What one fragment file contributes to the compiled-page provenance index."""

    fragment_id: str
    tier: PrivacyTier
    title: str
    origin_key: str | None
    eddies: tuple[object, ...]
    threads: tuple[object, ...]


def _from_record(fragment: Fragment, raw: Mapping[str, object]) -> _Contributor:
    """Return a parsed fragment's contribution, its tier read off *raw*."""
    return _Contributor(
        fragment.id,
        frontmatter_tier(raw),
        fragment.title,
        fragment.source.origin_key,
        tuple(fragment.eddies),
        tuple(fragment.threads),
    )


def _from_row(row: IndexedFragment) -> _Contributor:
    """Return an index row's contribution: the same fields, no file opened."""
    return _Contributor(
        row.id,
        PrivacyTier(row.declared_tier),
        row.title,
        row.source_id,
        row.eddies,
        row.threads,
    )


def _indexed_contributors(index: VaultIndex) -> list[_Contributor]:
    """Return every ``01-Fragments`` row's contribution, in walk order (#2200)."""
    rows = {row.path: row for row in index.iter(subtree=_FRAGMENTS_SUBDIR)}
    return [_from_row(rows[relpath]) for relpath in walk_order(rows)]


def _walked_contributors(vault_path: Path) -> list[_Contributor]:
    """Return every ``01-Fragments`` file's contribution by walking the subtree."""
    return [
        _from_record(fragment, raw)
        for _path, fragment, _body, raw in iter_vault_fragments(
            vault_path / _FRAGMENTS_SUBDIR
        )
    ]


def read_corpus(
    vault_path: Path,
    records: Sequence[tuple[Fragment, dict[str, Any]]] | None = None,
) -> CompiledCorpus:
    """Index tiers plus eddy membership from the sidecar index or a snapshot.

    The read is deliberately **unfiltered**: it must see the above-ceiling
    fragments too, because an eddy compiled from one of them is exactly the
    page that has to be withheld. Filtering here would leave the selectors
    blind to the content they exist to catch — the same reasoning
    :func:`creek.author.checks._resolve_cited_tiers` records for the leak gate.

    Without *records* it reads the sidecar index (#2200), whose rows carry
    every field this needs — the fail-closed ``declared_tier`` included — so
    no fragment file is opened; when the index cannot answer, ``01-Fragments``
    is walked as before.

    A fragment id seen on two files resolves **most-restrictive-wins**, so a
    duplicate cannot be used to launder the stricter copy's tier.

    Args:
        vault_path: Vault root.
        records: Optional unfiltered, already-parsed fragment records. The
            caller must not tier-filter them: above-ceiling contributors are
            exactly what this index needs to see to withhold a compiled page.

    Returns:
        The tier and title indexes and the eddy and thread membership maps.
    """
    contributors = (
        read_through_index(
            vault_path,
            _indexed_contributors,
            lambda: _walked_contributors(vault_path),
        )
        if records is None
        else list(starmap(_from_record, records))
    )
    return _corpus_of(contributors)


def _corpus_of(contributors: Iterable[_Contributor]) -> CompiledCorpus:
    """Index *contributors*, a fragment id seen twice taking its strictest tier."""
    tier_by_id: dict[str, PrivacyTier] = {}
    titles: dict[str, str] = {}
    origins: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    threads: dict[str, list[str]] = {}
    for contributor in contributors:
        fragment_id = contributor.fragment_id
        prior = tier_by_id.get(fragment_id)
        tier_by_id[fragment_id] = (
            contributor.tier
            if prior is None
            else max(prior, contributor.tier, key=tier_sensitivity)
        )
        titles.setdefault(fragment_id, contributor.title)
        if contributor.origin_key and fragment_id not in origins:
            origins[fragment_id] = contributor.origin_key
        _index_links(members, contributor.eddies, fragment_id)
        _index_links(threads, contributor.threads, fragment_id)
    return CompiledCorpus(
        tier_by_id, _deduplicated(members), _deduplicated(threads), titles, origins
    )


def _seeded_corpus(
    vault_path: Path, seeds: set[str], praxis: Sequence[PraxisPage]
) -> CompiledCorpus:
    """Index only the fragments that decide the pages *seeds* touch.

    Those are the seeds, every member of each thread and eddy a seed links to,
    and every source of the *praxis* pages naming a seed. Everything else in the
    vault could neither select a page nor withhold one, so the cost follows
    the pages touched and not the size of the vault.

    Each row is checked against its own file, so a member whose tier was
    raised, whose link was removed or whose file is gone is seen as it is now.
    A fragment that began linking to a page outside Creek, and that no refresh
    has read yet, is not counted; the page was not compiled from it.
    """
    sources = {source for page in praxis for source in page.derived_from}
    return _corpus_of(
        read_through_index(
            vault_path,
            lambda index: _seeded_contributors(index, seeds, sources),
            lambda: _walked_contributors(vault_path),
            refresh=False,
        )
    )


def sources_corpus(vault_path: Path, ids: Iterable[str]) -> CompiledCorpus:
    """Index only the fragments *ids* names: the sources a listing is made from.

    What :func:`read_corpus` would say of them, at the cost of the pages and not
    of the vault: a listing of a few dozen pages in a vault of thousands of
    notes took a second of CPU to load every row (adepthood#4209). Each row is
    checked against its own file. Two rows can't tell by themselves, and are
    read again after a refresh: an id with none, which may be a note written
    outside Creek, and a part, which is as private as the note it was cut from
    (#2620) and whose own file doesn't say when that note's mark changed.

    Args:
        vault_path: Vault root.
        ids: The ``derived_from`` ids of the pages being admitted.

    Returns:
        The tiers, titles and origins of those fragments that exist.
    """
    wanted = set(ids)
    return _corpus_of(
        read_through_index(
            vault_path,
            lambda index: _source_contributors(index, wanted),
            lambda: _walked_contributors(vault_path),
            refresh=False,
        )
    )


def _source_contributors(index: VaultIndex, ids: set[str]) -> list[_Contributor]:
    """Return what every fragment in *ids* says, refreshing where a row can't tell."""
    rows = _rows_of(index, ids)
    if ids - {row.id for row in rows} or any(row.parent_id for row in rows):
        index.refresh()
        rows = _rows_of(index, ids)
    return [_from_row(row) for row in rows]


def _rows_of(index: VaultIndex, ids: Iterable[str]) -> list[IndexedFragment]:
    """Return the row of every ``01-Fragments`` file carrying one of *ids*."""
    rows = {
        row.path: row for fragment_id in sorted(ids) for row in index.find(fragment_id)
    }
    return in_subtree(rows.values(), _FRAGMENTS_SUBDIR)


def _seeded_contributors(
    index: VaultIndex, seeds: set[str], sources: set[str]
) -> list[_Contributor]:
    """Return the contribution of every fragment :func:`_seeded_corpus` names."""
    seeded = [row for seed in sorted(seeds) for row in index.find(seed)]
    pages = {
        *((LinkKind.THREAD, page) for r in seeded for page in link_targets(r.threads)),
        *((LinkKind.EDDY, page) for r in seeded for page in link_targets(r.eddies)),
    }
    members = {row.id for page in sorted(pages) for row in index.members(*page)}
    return [_from_row(row) for row in _rows_of(index, seeds | sources | members)]


def _praxis_pages_naming(vault_path: Path, seeds: set[str]) -> list[PraxisPage]:
    """Return the well-formed praxis pages derived from any of *seeds*.

    A page is parsed only when its text holds a seed's id at all, which costs
    one read instead of one YAML parse for each page that cannot match.
    """
    parsed = (
        _praxis_page(path)
        for path in vault_markdown(vault_path, vault_path / _PRAXIS_SUBDIR)
        if _mentions(path, seeds)
    )
    return [page for page in parsed if page and seeds.intersection(page.derived_from)]


def _mentions(path: Path, seeds: set[str]) -> bool:
    """Return whether the file at *path* holds any of *seeds* verbatim."""
    try:
        text = path.read_bytes()
    except OSError:
        return False
    return any(seed.encode() in text for seed in seeds)


def _index_links(
    index: dict[str, list[str]], links: Iterable[object], frag_id: str
) -> None:
    """Record *frag_id* as a member of every page *links* names.

    Args:
        index: Page title -> member ids, updated in place.
        links: One fragment's ``eddies:`` or ``threads:`` entries.
        frag_id: That fragment's id.
    """
    for title in link_targets(links):
        index.setdefault(title, []).append(frag_id)


def _deduplicated(index: dict[str, list[str]]) -> dict[str, list[str]]:
    """Return *index* with every member list deduplicated, order kept."""
    return {title: _unique(ids) for title, ids in index.items()}


def provenance_admitted(
    ids: Iterable[str], corpus: CompiledCorpus, ceiling: TierCeiling
) -> bool:
    """Return whether every contributing fragment is admitted under *ceiling*.

    This is the admission decision for a compiled page, and it is the assertion
    the whole module exists to make. An id that resolves to no fragment at all
    fails it: an unresolvable contributor has no tier, and a page with an
    untierable contributor is opaque, not clean.

    Args:
        ids: The fragment ids the page was compiled from.
        corpus: The indexed corpus walk.
        ceiling: The caller's declared ceiling.

    Returns:
        ``True`` only when every id resolves *and* ranks within *ceiling*.
    """
    for fragment_id in ids:
        tier = corpus.tier_by_id.get(fragment_id)
        if tier is None or not tier_allowed(tier, ceiling):
            return False
    return True


def _date_str(value: object) -> str:
    """Render a front-matter date as ``YYYY-MM-DD``, or ``""`` when unusable.

    PyYAML resolves an unquoted ``formed: 2026-03-04`` to a
    :class:`datetime.date`, while a quoted one stays a string; both are
    accepted, anything else is not.

    Args:
        value: The raw front-matter value.

    Returns:
        The ISO date, or ``""``.
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value.strip()
    return ""


def _body_of(text: str) -> str:
    """Return *text* with a leading YAML front-matter block removed.

    Args:
        text: The whole markdown file.

    Returns:
        The body. A file whose header never closes yields ``""`` rather than
        its own front matter.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != _FENCE:
        return text
    for index in range(1, len(lines)):
        if lines[index].strip() == _FENCE:
            return "\n".join(lines[index + 1 :])
    return ""


def _excerpt(path: Path) -> str:
    """Return the page's opening prose, whitespace-collapsed and bounded.

    Args:
        path: The markdown page.

    Returns:
        At most :data:`EXCERPT_CHARS` characters, or ``""`` for an unreadable
        file — never a raised exception, because this runs inside a tool whose
        contract is that no read error crosses the MCP boundary.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        # Type name only, never ``str(exc)``: these are user-managed vault
        # files and the message could carry their content into a log that
        # carries no tier.
        logger.debug("Skipping unreadable page %s (%s)", path, type(exc).__name__)
        return ""
    return page_excerpt(text)


def page_excerpt(text: str) -> str:
    """Return a page's opening prose, whitespace-collapsed and bounded.

    Args:
        text: The whole markdown file.

    Returns:
        At most :data:`EXCERPT_CHARS` characters of its body.
    """
    return bounded_excerpt(_body_of(text))


def bounded_excerpt(body: str) -> str:
    """Return *body* whitespace-collapsed and bounded, as every excerpt is.

    The link a page ends on is left out: an excerpt is shown as plain words,
    and the page's sources are published beside it.

    Args:
        body: A page's body, without its front matter.

    Returns:
        At most :data:`EXCERPT_CHARS` characters of it.
    """
    return " ".join(without_source_line(body).split())[:EXCERPT_CHARS]


def _eddy_page(path: Path) -> _EddyPage | None:
    """Parse one ``03-Eddies/`` page, or ``None`` when it is not well-formed.

    Args:
        path: The markdown page.

    Returns:
        The page's published fields, or ``None`` when its ``type`` is not
        ``eddy``, its ``title`` or ``formed`` is missing, or its
        ``fragment_count`` is not a non-negative integer. ``fragment_count`` is
        load-bearing rather than cosmetic — :func:`_select_eddies` compares it
        against the members it can enumerate — so a page without a usable one
        cannot be published at all.
    """
    meta = read_header_meta(path)
    if meta.get("type") != "eddy":
        return None
    title = meta.get("title")
    count = meta.get("fragment_count")
    formed = _date_str(meta.get("formed"))
    description = meta.get("description")
    if not isinstance(title, str) or not title.strip() or not formed:
        return None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    return _EddyPage(
        title=title.strip(),
        description=description.strip() if isinstance(description, str) else "",
        fragment_count=count,
        formed=formed,
    )


def _praxis_page(path: Path) -> PraxisPage | None:
    """Parse one ``04-Praxis/`` page file, or ``None`` when it is not well-formed.

    Args:
        path: The markdown page.

    Returns:
        :func:`praxis_page_from_meta` over the page's header and excerpt.
    """
    return praxis_page_from_meta(read_header_meta(path), _excerpt(path))


def praxis_page_from_meta(
    meta: Mapping[str, object], excerpt: str
) -> PraxisPage | None:
    """Parse one ``04-Praxis/`` page's header, or ``None`` when not well-formed.

    The one praxis-page parser: ``related_praxis`` and
    :mod:`creek_mcp.praxis_pages` (#2183) both admit through it.

    Args:
        meta: The page's front matter.
        excerpt: The page's opening prose, already bounded.

    Returns:
        The page's published fields plus the ids it was derived from, or
        ``None``. ``derived_from`` must be a non-empty list of non-blank
        strings: an empty one is a page whose provenance cannot be enumerated,
        and a list carrying a non-string entry is one whose provenance cannot
        be enumerated *in full* — both are opaque, and neither may be
        published. ``praxis_type`` and ``status`` must name members of
        :class:`~creek.models.PraxisType` / :class:`~creek.models.PraxisStatus`,
        so a hand-edited vocabulary never reaches the published contract.
    """
    if meta.get("type") != "praxis":
        return None
    title = meta.get("title")
    praxis_type = meta.get("praxis_type")
    status = meta.get("status")
    derived = meta.get("derived_from")
    if not isinstance(title, str) or not title.strip():
        return None
    if praxis_type not in _PRAXIS_TYPES or status not in _PRAXIS_STATUSES:
        return None
    if not isinstance(derived, list) or not derived:
        return None
    ids = tuple(entry.strip() for entry in derived if isinstance(entry, str))
    if len(ids) != len(derived) or not all(ids):
        return None
    return PraxisPage(
        title=title.strip(),
        praxis_type=str(praxis_type),
        status=str(status),
        derived_from=ids,
        excerpt=excerpt,
    )


def _unambiguous(pages: Iterable[_EddyPage | _ThreadPage]) -> dict[str, Any]:
    """Index *pages* by title, dropping any title claimed twice.

    A title two pages both answer to is ambiguous, and an ambiguous title
    cannot be matched to the member set that authorizes it — so it is dropped
    rather than resolved by first- or last-wins.

    Args:
        pages: Well-formed pages of one kind.

    Returns:
        Unambiguous pages keyed by title.
    """
    indexed: dict[str, Any] = {}
    ambiguous: set[str] = set()
    for page in pages:
        if page.title in indexed:
            ambiguous.add(page.title)
        indexed[page.title] = page
    for title in ambiguous:
        del indexed[title]
    return indexed


def _eddy_pages(vault_path: Path) -> dict[str, _EddyPage]:
    """Index ``03-Eddies/`` by title, dropping any title claimed twice.

    Args:
        vault_path: Vault root.

    Returns:
        Unambiguous eddy pages keyed by title.
    """
    parsed = (
        _eddy_page(path)
        for path in vault_markdown(vault_path, vault_path / _EDDIES_SUBDIR)
    )
    return _unambiguous(page for page in parsed if page is not None)


def _thread_page(path: Path, status: str) -> _ThreadPage | None:
    """Parse one ``02-Threads/<Status>/`` page, or ``None`` when not well-formed.

    Args:
        path: The markdown page.
        status: The status its subfolder names. The subfolder, not the page's
            own ``status:`` key, is authoritative: it is where
            :meth:`~creek.vault.writer.VaultWriter.write_thread` routes a
            thread and where the owner moves one by hand.

    Returns:
        The page's published fields, or ``None`` when its ``type`` is not
        ``thread``, its ``id`` or ``title`` is missing or blank, or its
        ``fragment_count`` is not a non-negative integer. As for an eddy,
        ``fragment_count`` is load-bearing: :func:`_admitted_titles` compares
        it with the members it can enumerate.
    """
    meta = read_header_meta(path)
    if meta.get("type") != "thread":
        return None
    page_id = meta.get("id")
    title = meta.get("title")
    count = meta.get("fragment_count")
    if not isinstance(page_id, str) or not page_id.strip():
        return None
    if not isinstance(title, str) or not title.strip():
        return None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    return _ThreadPage(
        id=page_id.strip(), title=title.strip(), status=status, fragment_count=count
    )


def _thread_pages(vault_path: Path) -> dict[str, _ThreadPage]:
    """Index every status folder of ``02-Threads/`` by title, unambiguously.

    A title claimed by two pages — in one folder or across two — is dropped.

    Args:
        vault_path: Vault root.

    Returns:
        Unambiguous thread pages keyed by title.
    """
    root = vault_path / _THREADS_SUBDIR
    parsed = (
        _thread_page(path, status)
        for folder, status in _THREAD_STATUS_FOLDERS.items()
        for path in vault_markdown(vault_path, root / folder)
    )
    return _unambiguous(page for page in parsed if page is not None)


def _admitted_titles(
    seeds: set[str],
    members_by_title: dict[str, list[str]],
    counts: dict[str, int],
    corpus: CompiledCorpus,
    ceiling: TierCeiling,
    limit: int,
) -> list[str]:
    """Return the titles of the admitted member-compiled pages the seeds touch.

    Shared by eddies and threads, which are both compiled from the fragments
    linking to them. A page is a candidate only when a seed is one of its
    members — never padded with an untouched page. Candidates are ranked by
    how many seeds they contain, ties broken by title, so the result is
    deterministic and independent of filesystem order.

    Args:
        seeds: Seed fragment ids.
        members_by_title: Page title -> its enumerable member ids.
        counts: Page title -> the ``fragment_count`` the page declares; a
            title absent here has no well-formed page.
        corpus: The indexed corpus walk.
        ceiling: The caller's declared ceiling.
        limit: The most titles to return.

    Returns:
        At most *limit* titles.
    """
    overlaps = {
        title: len(seeds.intersection(members))
        for title, members in members_by_title.items()
        if title in counts and seeds.intersection(members)
    }
    selected: list[str] = []
    for title in sorted(overlaps, key=lambda name: (-overlaps[name], name)):
        members = members_by_title[title]
        # The completeness check. ``EddyDetector`` and ``ThreadDetector`` set
        # ``fragment_count`` to exactly the member list they then write the
        # wiki-links for, so a disagreement means a member is missing from the
        # walk — deleted, purged, unreadable, or simply never written — and a
        # page compiled from a fragment nobody can produce is opaque.
        if len(members) != counts[title]:
            continue
        if not provenance_admitted(members, corpus, ceiling):
            continue
        selected.append(title)
        if len(selected) >= limit:
            break
    return selected


def _select_eddies(
    seeds: set[str], corpus: CompiledCorpus, vault_path: Path, ceiling: TierCeiling
) -> list[dict[str, Any]]:
    """Return the admitted eddy pages the seed fragments belong to.

    Args:
        seeds: Seed fragment ids.
        corpus: The indexed corpus walk.
        vault_path: Vault root.
        ceiling: The caller's declared ceiling.

    Returns:
        At most :data:`MAX_RELATED_EDDIES` published mappings.
    """
    if not corpus.eddy_members:
        return []
    pages = _eddy_pages(vault_path)
    titles = _admitted_titles(
        seeds,
        corpus.eddy_members,
        {title: page.fragment_count for title, page in pages.items()},
        corpus,
        ceiling,
        MAX_RELATED_EDDIES,
    )
    return [
        {
            "title": pages[title].title,
            "description": pages[title].description,
            "fragment_count": pages[title].fragment_count,
            "formed": pages[title].formed,
        }
        for title in titles
    ]


def _select_threads(
    seeds: set[str], corpus: CompiledCorpus, vault_path: Path, ceiling: TierCeiling
) -> list[dict[str, Any]]:
    """Return the admitted thread pages the seed fragments belong to (#2127).

    The same gate as :func:`_select_eddies`: seed overlap selects, complete
    and ceiling-admitted membership authorizes. Only ``{id, title, status}``
    is published — never the page's body or member count.

    Args:
        seeds: Seed fragment ids.
        corpus: The indexed corpus walk.
        vault_path: Vault root.
        ceiling: The caller's declared ceiling.

    Returns:
        At most :data:`MAX_RELATED_THREADS` published mappings.
    """
    if not corpus.thread_members:
        return []
    pages = _thread_pages(vault_path)
    titles = _admitted_titles(
        seeds,
        corpus.thread_members,
        {title: page.fragment_count for title, page in pages.items()},
        corpus,
        ceiling,
        MAX_RELATED_THREADS,
    )
    return [
        {
            "id": pages[title].id,
            "title": pages[title].title,
            "status": pages[title].status,
        }
        for title in titles
    ]


def _select_praxis(
    seeds: set[str],
    corpus: CompiledCorpus,
    pages: Sequence[PraxisPage],
    vault_path: Path,
    ceiling: TierCeiling,
) -> list[dict[str, Any]]:
    """Return the admitted praxis pages derived from the seed fragments.

    Args:
        seeds: Seed fragment ids.
        corpus: The indexed corpus walk.
        pages: The well-formed praxis pages naming a seed.
        vault_path: Vault root, for the words of an older page's source.
        ceiling: The caller's declared ceiling.

    Returns:
        At most :data:`MAX_RELATED_PRAXIS` published mappings, ranked by seed
        overlap then title.
    """
    ranked: list[tuple[int, str, PraxisPage]] = []
    for page in pages:
        overlap = len(seeds.intersection(page.derived_from))
        if not provenance_admitted(page.derived_from, corpus, ceiling):
            continue
        ranked.append((-overlap, page.title, page))
    ranked.sort(key=itemgetter(0, 1))
    shown = [page for _overlap, _title, page in ranked[:MAX_RELATED_PRAXIS]]
    silent = {page.derived_from[0] for page in shown if says_nothing(page.excerpt)}
    words = words_of_sources(vault_path, silent)
    return [
        {
            "title": page.title,
            "praxis_type": page.praxis_type,
            "status": page.status,
            "excerpt": (
                bounded_excerpt(words.get(page.derived_from[0], ""))
                if says_nothing(page.excerpt)
                else page.excerpt
            ),
        }
        for page in shown
    ]


def related_compiled(
    seed_ids: Sequence[str],
    vault_path: Path,
    ceiling: TierCeiling,
) -> RelatedCompiled:
    """Return the compiled structures nearest *seed_ids*, admitted by *ceiling*.

    Runs inside a reflection, so it reads what the seeds touch and nothing
    more: see :func:`_seeded_corpus`.

    Args:
        seed_ids: Fragment ids that *select* candidate pages — the reflected
            entry's own id and the ids the grounding pass retrieved. They carry
            no authority: every candidate's provenance is re-checked against
            *ceiling* regardless of which seed found it.
        vault_path: Vault root.
        ceiling: The caller's declared ceiling. A remote caller never reaches
            this with more than ``personal``, because
            :data:`creek_mcp.policy.REMOTE_ADMITTED_CEILINGS` caps the request
            before dispatch.

    Returns:
        The bounded, admitted view. Empty on every axis when there are no
        seeds — no seeds means nothing selected, never "select everything".
    """
    seeds = {seed for seed in seed_ids if seed}
    if not seeds:
        return RelatedCompiled([], [], [])
    pages = _praxis_pages_naming(vault_path, seeds)
    corpus = _seeded_corpus(vault_path, seeds, pages)
    return RelatedCompiled(
        praxis=_select_praxis(seeds, corpus, pages, vault_path, ceiling),
        eddies=_select_eddies(seeds, corpus, vault_path, ceiling),
        threads=_select_threads(seeds, corpus, vault_path, ceiling),
    )
