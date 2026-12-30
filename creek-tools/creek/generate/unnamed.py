"""Unnamed weekly digest generator.

Section 10.1 of the Creek ontology marks ``10-Liminal/Unnamed/`` as the
most important research site in the vault: fragments that resist all
classification. This module surfaces those fragments every week as a
single reflection note.

The :class:`UnnamedDigestGenerator`:

- Collects fragments created within a seven-day window under
  ``10-Liminal/Unnamed/`` (skipping the ``Digests/`` subfolder).
- Clusters them via cosine similarity over embeddings of their titles,
  using a deliberately loose threshold (default ``0.7``) so that even
  faint patterns surface. The titles are embedded on the route of the
  linker it is given (#2633), each at its note's own tier; a note that
  route may not see is left out of the clusters, and the digest says so.
- Writes a markdown digest at
  ``10-Liminal/Unnamed/Digests/<iso-year>-W<week>.md`` containing a
  fragment list with excerpts, cluster sections when similarity emerges,
  an open-ended reflection prompt, and week-over-week growth stats.
- Persists a history record at
  ``00-Creek-Meta/Processing-Log/unnamed-history.json`` so subsequent
  runs can report growth deltas.

The digest prompt is intentionally non-prescriptive — it asks what the
clustered fragments share that the current ontology cannot yet express,
honouring the ontology's stance that the Unnamed is a generative edge,
not an error to be corrected.
"""

from __future__ import annotations

import itertools
import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import frontmatter
from pydantic import ValidationError

from creek._containment import vault_markdown
from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    raw_privacy_tier,
    within_ceiling,
)
from creek.generate.note_links import open_note_links
from creek.link.embeddings import EmbeddingRefusedError
from creek.models import Fragment
from creek.time import effective_authored_at, effective_authored_date
from creek.vault.links import link_safe_name
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from creek.link.embeddings import EmbeddingLinker

logger = logging.getLogger(__name__)

UNNAMED_SUBPATH = ("10-Liminal", "Unnamed")
"""The folder whose fragment notes a digest quotes, and that holds the digests."""
DIGESTS_SUBFOLDER = "Digests"
"""The folder beneath it that is written to, and so never read."""
DIGEST_TYPE = "unnamed-digest"
"""The ``type`` in a digest's front matter."""
_HISTORY_SUBPATH = ("00-Creek-Meta", "Processing-Log", "unnamed-history.json")
_DEFAULT_SIMILARITY_THRESHOLD = 0.7
_EXCERPT_MAX_CHARS = 200
_WEEK_LENGTH_DAYS = 7
_NOTES_UNANSWERED = "the embedding route did not answer for every note of the week"
"""Why a digest was not written: part of the week could not be compared."""
_REFLECTION_PROMPT = "What do these share that none of the names you have yet can hold?"


@dataclass(frozen=True)
class _HistoryEntry:
    """Single history record persisted per digest run.

    Attributes:
        week_start: ISO week-start date string.
        fragment_count: Number of unnamed fragments observed that week.
        total_unnamed: Total unnamed fragments in the vault at run time.
        cluster_count: Number of similarity clusters detected that week.
        tier_ceiling: The ceiling the run read the folder under (#2264). Two
            counts are comparable only when this is the same.
    """

    week_start: str
    fragment_count: int
    total_unnamed: int
    cluster_count: int
    tier_ceiling: str

    def to_dict(self) -> dict[str, object]:
        """Return the entry as a JSON-serialisable dict.

        Returns:
            Dictionary with all history entry fields.
        """
        # ``generated_at`` is stamped live here (not stored on the dataclass) so
        # a genuinely new/changed week records when it was written; an unchanged
        # week's stamp is preserved by ``_upsert_history_entry`` to stay
        # byte-idempotent.
        return {
            "week_start": self.week_start,
            "fragment_count": self.fragment_count,
            "total_unnamed": self.total_unnamed,
            "cluster_count": self.cluster_count,
            _TIER_CEILING_KEY: self.tier_ceiling,
            "generated_at": datetime.now(tz=UTC).isoformat(),
        }


def _stable_digest_generated(
    path: Path,
    body: str,
    week_start_iso: str,
    week_end_iso: str,
) -> str:
    """Return the ``generated`` stamp for a digest, idempotent across re-runs.

    Reuses the existing digest's ``generated`` value when its body and week
    bounds are unchanged, so re-running the report writes byte-identical output
    instead of bumping a fresh wall-clock timestamp. Returns a current UTC
    timestamp when there is no prior digest or its content differs.

    Args:
        path: Target digest file (may not yet exist).
        body: The freshly rendered digest body.
        week_start_iso: ISO date of the week's Monday.
        week_end_iso: ISO date of the week's Sunday.

    Returns:
        An ISO-8601 timestamp string for the ``generated`` frontmatter field.
    """
    if path.exists():
        try:
            existing = frontmatter.loads(path.read_text(encoding="utf-8"))
        except FRONTMATTER_LOAD_ERRORS:
            existing = None
        if (
            existing is not None
            # frontmatter normalises trailing whitespace on round-trip, so
            # compare stripped bodies (the rewrite below renders identically).
            and existing.content.strip() == body.strip()
            and existing.get("week_start") == week_start_iso
            and existing.get("week_end") == week_end_iso
            and isinstance(existing.get("generated"), str)
        ):
            return str(existing["generated"])
    return datetime.now(tz=UTC).isoformat()


class UnnamedDigestGenerator:
    """Generate weekly digest notes for the ``10-Liminal/Unnamed/`` folder.

    Each run collects the fragments created within the target week,
    clusters them via embedding similarity, and writes a markdown
    reflection note plus a history record.

    Attributes:
        embedding_linker: Linker used to embed fragments for clustering.
        similarity_threshold: Cosine similarity cutoff for grouping
            fragments into a cluster. Defaults to ``0.7`` per the
            ontology's "loose threshold" guidance.
    """

    def __init__(
        self,
        embedding_linker: EmbeddingLinker,
        similarity_threshold: float = _DEFAULT_SIMILARITY_THRESHOLD,
        override: PrivacyTierOverride = PrivacyTierOverride.ALL,
    ) -> None:
        """Initialise the generator.

        Args:
            embedding_linker: Linker used to produce embeddings.
            similarity_threshold: Cosine-similarity cutoff for cluster
                membership. Lower values surface looser patterns.
            override: The caller's tier ceiling (#2241). A note is read only
                when :func:`~creek.classify.privacy_filter.within_ceiling`
                admits its raw front matter (a fragment with no tier counts as
                ``personal``), so an above-ceiling title or excerpt never
                reaches the digest and its counts never reach the history.
                ``ALL``, the default, is ``creek report``'s own ceiling.
        """
        self.embedding_linker = embedding_linker
        self.similarity_threshold = similarity_threshold
        self.override = override

    # ---- Public API ----

    def generate_weekly_digest(self, vault_path: Path, week_start: date) -> Path:
        """Generate the weekly Unnamed digest note.

        Orchestrates fragment collection, clustering, digest rendering,
        and history persistence.

        Args:
            vault_path: Path to the root of the Obsidian vault.
            week_start: Monday of the target ISO week (inclusive). The
                window is ``[week_start, week_start + 7 days)`` in
                date terms, which equals ``week_start`` through
                ``week_start + 6`` days inclusive — the convention also
                reflected in the rendered ``week_end`` frontmatter.

        Returns:
            Path to the generated digest markdown file.

        Raises:
            EmbeddingModelUnavailableError: When the week's notes cannot be
                compared. Nothing is written.
        """
        all_unnamed, excerpts = _load_unnamed_with_excerpts(
            vault_path, override=self.override
        )
        this_week = self.filter_fragments_in_week(all_unnamed, week_start)
        clusters = self.detect_unnamed_clusters(this_week)
        previous = self._load_history(vault_path, week_start)
        body = self._render_body(
            this_week,
            clusters,
            week_start,
            previous=previous,
            excerpts=excerpts,
            uncompared=sum(map(self.embedding_linker.refuses, this_week)),
        )
        digest_path = self._write_digest(vault_path, week_start, body)
        self._append_history(
            vault_path,
            _HistoryEntry(
                week_start=week_start.isoformat(),
                fragment_count=len(this_week),
                total_unnamed=len(all_unnamed),
                cluster_count=len(clusters),
                tier_ceiling=self.override.value,
            ),
        )
        logger.info(
            "Generated unnamed digest for week %s at %s",
            week_start.isoformat(),
            digest_path,
        )
        return digest_path

    def load_unnamed_fragments(self, vault_path: Path) -> list[Fragment]:
        """Load every Fragment stored under ``10-Liminal/Unnamed/``.

        Skips the ``Digests/`` subdirectory and any markdown files that
        cannot be parsed as a :class:`Fragment`.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            List of Fragment objects parsed from the vault.
        """
        # A projection of the shared walk: each body is bound for one loop
        # iteration and discarded, so this costs no more memory than the
        # per-file parse it always did.
        return [
            fragment
            for fragment, _body in _iter_unnamed_records(
                vault_path, override=self.override
            )
        ]

    @staticmethod
    def filter_fragments_in_week(
        fragments: list[Fragment],
        week_start: date,
    ) -> list[Fragment]:
        """Return the subset of *fragments* authored within the target week.

        The window is ``[week_start, week_start + 7)`` days, matching the
        standard ISO-week convention (Monday inclusive, next Monday
        exclusive). FEAT-031: bucketing uses
        :func:`creek.time.effective_authored_date` so a historical
        fragment (a 2024 essay re-ingested this week) lands in its
        true authored week, not the import week.

        Args:
            fragments: Candidate fragments.
            week_start: Monday of the target ISO week.

        Returns:
            Fragments whose effective authored date falls in the window.
        """
        week_end = week_start + timedelta(days=_WEEK_LENGTH_DAYS)
        return [
            f for f in fragments if week_start <= effective_authored_date(f) < week_end
        ]

    def detect_unnamed_clusters(
        self,
        fragments: list[Fragment],
    ) -> list[list[Fragment]]:
        """Cluster fragments via cosine similarity over their embeddings.

        Uses a union-find over pairs whose cosine similarity meets
        :attr:`similarity_threshold`. Clusters of size 1 are filtered
        out (a cluster implies at least one shared neighbour).

        Args:
            fragments: Fragments to cluster. Must be a list; empty
                input returns an empty list.

        Returns:
            Clusters as a list of fragment lists. Each cluster
            preserves input order. Outer list is sorted by descending
            cluster size, then by the first member's ID for stability.

        Raises:
            EmbeddingModelUnavailableError: When the linker's route cannot
                embed, or (:class:`~creek.link.embeddings.EmbeddingRefusedError`)
                left out a note it may see.

        Embeds each fragment's title, the ``TITLE`` recipe, whatever its
        route's recipe (#2312): it has no body in hand and writes no cache,
        so no row of its could ever be judged against the link pass's.

        A fragment the route may not see is in no cluster, and with fewer
        than two it may see nothing is sent (#2633).
        """
        comparable = self._comparable(fragments)
        if len(comparable) < 2:
            return []

        embeddings = self.embedding_linker.generate_embeddings(comparable)
        if len(embeddings) < len(comparable):
            raise EmbeddingRefusedError(_NOTES_UNANSWERED)
        resonant_pairs = self._resonant_pairs(embeddings)
        components = _connected_components(len(comparable), resonant_pairs)
        clusters = [
            [comparable[idx] for idx in sorted(component)]
            for component in components
            if len(component) > 1
        ]
        clusters.sort(key=lambda c: (-len(c), c[0].id))
        return clusters

    # ---- Private helpers ----

    def _comparable(self, fragments: list[Fragment]) -> list[Fragment]:
        """Return the fragments the linker's route may see, one per id.

        Vectors come back keyed by id, so the first of two fragments sharing
        one stands for both; a second would shift every later index.

        Args:
            fragments: The week's fragments.

        Returns:
            Those to embed, in input order.
        """
        by_id: dict[str, Fragment] = {}
        for fragment in fragments:
            if not self.embedding_linker.refuses(fragment):
                by_id.setdefault(fragment.id, fragment)
        return list(by_id.values())

    def _resonant_pairs(
        self,
        embeddings: dict[str, list[float]],
    ) -> list[tuple[int, int]]:
        """Return index pairs whose embeddings meet the similarity threshold.

        Computes cosine similarity inline rather than delegating to
        :meth:`EmbeddingLinker.find_resonances` to avoid mutating the
        linker's shared configuration.

        Args:
            embeddings: Mapping of fragment ID to embedding vector, in
                insertion order matching the original fragment list.

        Returns:
            List of ``(i, j)`` index pairs with ``i < j``.
        """
        ids = list(embeddings)
        if len(ids) < 2:
            return []
        import numpy as np  # lazy: numpy lives in the [embeddings] extra

        vectors = np.array([embeddings[fid] for fid in ids], dtype=np.float32)
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-10)
        normalized = vectors / norms
        similarity_matrix = normalized @ normalized.T
        pairs: list[tuple[int, int]] = [
            (i, j)
            for i, j in itertools.combinations(range(len(ids)), 2)
            if float(similarity_matrix[i, j]) >= self.similarity_threshold
        ]
        return pairs

    def _render_body(
        self,
        fragments: list[Fragment],
        clusters: list[list[Fragment]],
        week_start: date,
        *,
        previous: _HistoryEntry | None,
        excerpts: dict[str, str],
        uncompared: int,
    ) -> str:
        """Render the complete markdown body for the digest.

        Args:
            fragments: Fragments observed this week.
            clusters: Similarity clusters detected this week.
            week_start: Monday of the target ISO week.
            previous: Previous history entry, or ``None`` when no prior
                run has been recorded.
            excerpts: Mapping of fragment ID to a short body excerpt, built
                by :func:`_load_unnamed_with_excerpts` during the single
                pass over the Unnamed tree. It covers every unnamed
                fragment, not just *fragments*; the extra entries are
                simply never looked up.
            uncompared: How many of *fragments* the embedding route may not
                see.

        Returns:
            The markdown body (without frontmatter).
        """
        week_end = week_start + timedelta(days=_WEEK_LENGTH_DAYS - 1)
        sections = [
            f"# Unnamed Digest — {week_start.isoformat()} to {week_end.isoformat()}\n",
            _render_fragments_section(fragments, excerpts),
            _render_clusters_section(clusters, uncompared),
            _render_prompt_section(),
            _render_growth_section(len(fragments), previous),
        ]
        return "\n".join(sections)

    def _write_digest(
        self,
        vault_path: Path,
        week_start: date,
        body: str,
    ) -> Path:
        """Serialise the digest note with frontmatter and write it to disk.

        Uses :func:`frontmatter.dumps` for consistency with
        :class:`creek.vault.writer.VaultWriter`.

        Args:
            vault_path: Path to the root of the Obsidian vault.
            week_start: Monday of the target ISO week.
            body: Rendered markdown body.

        Returns:
            Path to the written digest file.
        """
        digests_dir = vault_path.joinpath(*UNNAMED_SUBPATH, DIGESTS_SUBFOLDER)
        digests_dir.mkdir(parents=True, exist_ok=True)
        iso_year, iso_week, _ = week_start.isocalendar()
        filename = f"{iso_year}-W{iso_week:02d}.md"
        week_end = week_start + timedelta(days=_WEEK_LENGTH_DAYS - 1)
        digest_path = digests_dir / filename
        # The ids stay in it so that a purge can tell which notes it quotes.
        body = open_note_links(body, vault_path, keep_ids=True)
        post = frontmatter.Post(
            content=body,
            type=DIGEST_TYPE,
            week_start=week_start.isoformat(),
            week_end=week_end.isoformat(),
            # Reuse the prior stamp when nothing else changed so a re-run is
            # byte-idempotent (a fresh wall-clock stamp every run would otherwise
            # rewrite an unchanged digest).
            generated=_stable_digest_generated(
                digest_path, body, week_start.isoformat(), week_end.isoformat()
            ),
        )
        digest_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        return digest_path

    @staticmethod
    def _history_path(vault_path: Path) -> Path:
        """Return the path to the unnamed-history JSON file.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            Path to the JSON history file.
        """
        return vault_path.joinpath(*_HISTORY_SUBPATH)

    def _load_history(self, vault_path: Path, before: date) -> _HistoryEntry | None:
        """Load the most recent history entry for a week strictly before *before*.

        Excluding the current week is what keeps a re-run idempotent: the run
        records the current week in history, so without this filter a second
        ``generate`` would read its own entry back as the "previous week" and
        rewrite the digest's growth section.

        Only entries taken at :attr:`override`'s ceiling are considered
        (#2264). A run at ``open`` reads fewer notes than one at ``all``, so a
        change measured between the two would be a change of ceiling reported
        as growth.

        Args:
            vault_path: Path to the root of the Obsidian vault.
            before: The current week's Monday; only earlier weeks are considered.

        Returns:
            The most recent prior-week :class:`_HistoryEntry` at this ceiling,
            or ``None`` when no earlier week was recorded at it.
        """
        entries = _read_history_entries(self._history_path(vault_path))
        cutoff = before.isoformat()
        prior = [
            e
            for e in entries
            if str(e.get("week_start", "")) < cutoff
            and _entry_ceiling(e) == self.override.value
        ]
        if not prior:
            return None
        last = max(prior, key=lambda e: str(e.get("week_start", "")))
        return _HistoryEntry(
            week_start=str(last.get("week_start", "")),
            fragment_count=int(str(last.get("fragment_count", 0))),
            total_unnamed=int(str(last.get("total_unnamed", 0))),
            cluster_count=int(str(last.get("cluster_count", 0))),
            tier_ceiling=_entry_ceiling(last),
        )

    def _append_history(
        self,
        vault_path: Path,
        entry: _HistoryEntry,
    ) -> None:
        """Record *entry*, upserting its row so a re-run stays idempotent.

        Args:
            vault_path: Path to the root of the Obsidian vault.
            entry: History record to persist.
        """
        path = self._history_path(vault_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        merged = _upsert_history_entry(_read_history_entries(path), entry.to_dict())
        path.write_text(json.dumps(merged, indent=2), encoding="utf-8")


# ---- Module-level helpers ----


_HISTORY_DATA_KEYS = ("fragment_count", "total_unnamed", "cluster_count")
"""History fields whose equality means a week's data is unchanged (so its
``generated_at`` stamp is preserved on a re-run, keeping the log byte-stable)."""


_TIER_CEILING_KEY: str = "tier_ceiling"
"""History field recording the ceiling a run was taken under (#2264).

The name ``tag-history.json`` already uses for the same fact."""


def _entry_ceiling(entry: dict[str, object]) -> str:
    """Return the ceiling a history row was taken under.

    Args:
        entry: A row as read from disk.

    Returns:
        The recorded ceiling. A row without one reads as ``all``, the only
        ceiling a run could have before #2262 let a caller narrow it.
    """
    return str(entry.get(_TIER_CEILING_KEY, PrivacyTierOverride.ALL.value))


def _read_history_entries(path: Path) -> list[dict[str, object]]:
    """Return the unnamed-history JSON as a list of entry dicts.

    Yields an empty list when the file is missing, empty, corrupt, or not a JSON
    list — the same fail-soft behaviour both the read and append paths relied on.

    Args:
        path: The history JSON path.

    Returns:
        The recorded entries, or an empty list.
    """
    if not path.exists():
        return []
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Corrupt unnamed history at %s; treating as no prior data", path)
        return []
    return loaded if isinstance(loaded, list) else []


def _upsert_history_entry(
    entries: list[dict[str, object]],
    new_entry: dict[str, object],
) -> list[dict[str, object]]:
    """Return *entries* with *new_entry*'s row replaced (not duplicated), sorted.

    A row is identified by its week **and** its ceiling (#2264): a run at
    ``open`` must not overwrite the ``all`` row the same week already has, or
    the next ``all`` run would find nothing to compare with.

    When the prior row carries identical data fields, its
    ``generated_at`` stamp is preserved so a re-run leaves the history file
    byte-identical (idempotent).

    Args:
        entries: Existing history rows.
        new_entry: The row to upsert.

    Returns:
        The merged, week-sorted list of rows.
    """
    key = _history_key(new_entry)
    prior = next((e for e in entries if _history_key(e) == key), None)
    if prior is not None and all(
        prior.get(name) == new_entry.get(name) for name in _HISTORY_DATA_KEYS
    ):
        # Copy rather than mutate the caller's dict (no surprising side-effect).
        new_entry = new_entry | {
            "generated_at": prior.get("generated_at", new_entry["generated_at"]),
        }
    merged = [e for e in entries if _history_key(e) != key]
    merged.append(new_entry)
    merged.sort(key=_history_key)
    return merged


def _history_key(entry: dict[str, object]) -> tuple[str, str]:
    """Return the ``(week, ceiling)`` pair that identifies a history row."""
    return str(entry.get("week_start", "")), _entry_ceiling(entry)


def _load_fragment(
    md_file: Path, *, override: PrivacyTierOverride = PrivacyTierOverride.ALL
) -> tuple[Fragment, str] | None:
    """Parse a markdown file into ``(fragment, body)``, or ``None`` on failure.

    Returns the markdown body alongside the validated model so a caller that
    needs an excerpt already has it and never reopens the file. The shape is
    the one :func:`creek.generate.skills._load_fragment` already sets for the
    same job in this package.

    Args:
        md_file: Path to the markdown file.
        override: The caller's tier ceiling (#2241), asked of the raw front
            matter before the model is built.

    Returns:
        ``(fragment, body)`` when the file is a valid fragment record the
        ceiling admits, or ``None`` when it is not. The fragment carries the
        tier the ceiling was asked about, because its title may be sent to a
        hosted embedding route at that tier (#2633).
    """
    try:
        post = frontmatter.load(str(md_file))
    except FRONTMATTER_LOAD_ERRORS:
        logger.debug("Skipping unreadable markdown file: %s", md_file)
        return None
    metadata = post.metadata
    if metadata.get("type") != "fragment" or not within_ceiling(metadata, override):
        return None
    try:  # noqa: TRY101  # Separate failure modes: file IO vs schema validation each return None with distinct debug logs.
        fragment = Fragment.model_validate(metadata)
    except ValidationError:
        logger.debug("Skipping invalid fragment frontmatter: %s", md_file)
        return None
    tiered = fragment.model_copy(update={"privacy_tier": raw_privacy_tier(metadata)})
    return tiered, post.content


def _connected_components(
    node_count: int,
    edges: list[tuple[int, int]],
) -> list[list[int]]:
    """Compute connected components via union-find.

    Args:
        node_count: Total number of nodes.
        edges: Undirected edges as ``(u, v)`` pairs.

    Returns:
        Components as lists of node indices, ordered by ascending root.
    """
    parent = list(range(node_count))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for u, v in edges:
        root_u = find(u)
        root_v = find(v)
        if root_u != root_v:
            parent[root_u] = root_v

    buckets: dict[int, list[int]] = {}
    for node in range(node_count):
        buckets.setdefault(find(node), []).append(node)
    return [buckets[root] for root in sorted(buckets)]


def excerpt_from_body(body: str) -> str:
    """Cut a short, single-line excerpt from a fragment's markdown body.

    Newlines collapse to spaces because the excerpt is rendered as a markdown
    list item, where an embedded newline would break out of the bullet and
    corrupt the digest's structure.

    Args:
        body: The fragment's markdown body, as already parsed from its file.

    Returns:
        A trimmed excerpt of at most :data:`_EXCERPT_MAX_CHARS` characters —
        the last of which is an ellipsis when the body was truncated — or the
        empty string when the body carries no text.
    """
    collapsed = body.strip().replace("\n", " ")
    if not collapsed:
        return ""
    if len(collapsed) <= _EXCERPT_MAX_CHARS:
        return collapsed
    return collapsed[: _EXCERPT_MAX_CHARS - 1].rstrip() + "…"


def _iter_unnamed_records(
    vault_path: Path, *, override: PrivacyTierOverride = PrivacyTierOverride.ALL
) -> Iterator[tuple[Fragment, str]]:
    """Yield ``(fragment, body)`` for each valid fragment under ``Unnamed/``.

    The single definition of the Unnamed walk: the directory guard, the
    ``sorted`` ``rglob`` order (which is what makes duplicate-ID resolution
    deterministic rather than filesystem-dependent), and the ``Digests/``
    skip that keeps generated digests out of the fragment set.

    This is deliberately a **lazy generator** — it ``yield``s, and must never
    be "cleaned up" into a list comprehension. The laziness *is* the memory
    property: each body is live only for the consumer's loop iteration, so a
    vault with tens of thousands of unnamed notes never holds every body at
    once. Materialising a list would keep every test in the suite green while
    silently reintroducing unbounded retention.

    Unlike :func:`creek.vault.reader.iter_vault_fragments`, which yields
    ``(path, fragment, body, raw)``, this yields no path and no raw metadata:
    nothing downstream consumes them now that excerpts come from the body in
    hand, and carrying unused data would be dead weight.

    Args:
        vault_path: Path to the root of the Obsidian vault.
        override: The caller's tier ceiling (#2241); a note it does not admit
            is skipped like an unreadable one.

    Yields:
        ``(fragment, body)`` per markdown file that validates as a
        :class:`Fragment`, in sorted path order.
    """
    unnamed_dir = vault_path.joinpath(*UNNAMED_SUBPATH)
    if not unnamed_dir.is_dir():
        return
    for md_file in vault_markdown(vault_path, unnamed_dir):
        if DIGESTS_SUBFOLDER in md_file.relative_to(unnamed_dir).parts:
            continue
        record = _load_fragment(md_file, override=override)
        if record is not None:
            yield record


def _load_unnamed_with_excerpts(
    vault_path: Path, *, override: PrivacyTierOverride = PrivacyTierOverride.ALL
) -> tuple[list[Fragment], dict[str, str]]:
    """Load every unnamed fragment and its excerpt in one pass over the tree.

    Exactly one frontmatter parse per unnamed markdown file for a whole digest
    run (#1321): the excerpt is cut from the body of the file the fragment was
    parsed from, so the tree is never rescanned to find a fragment's own file.
    Only the truncated excerpts are retained — the bodies fall out of scope as
    the generator advances.

    Excerpts are built for *every* unnamed fragment, not just the target
    week's. ``filter_fragments_in_week`` runs after this load, so restricting
    the map would mean either duplicating that predicate here or holding all
    bodies live until the filter runs. An out-of-week entry costs at most
    :data:`_EXCERPT_MAX_CHARS` characters and is simply never looked up.

    Args:
        vault_path: Path to the root of the Obsidian vault.
        override: The caller's tier ceiling (#2241).

    Returns:
        ``(fragments, {fragment_id: excerpt})``.
    """
    fragments: list[Fragment] = []
    excerpts: dict[str, str] = {}
    for fragment, body in _iter_unnamed_records(vault_path, override=override):
        fragments.append(fragment)
        # ``setdefault`` is first-wins, so a duplicated ID publishes the
        # sorted-first file's excerpt — the deterministic successor to the old
        # "first unsorted rglob match wins". Plain assignment would be
        # last-wins: the same arbitrary pick, pointed the other way.
        excerpts.setdefault(fragment.id, excerpt_from_body(body))
    return fragments, excerpts


def heading_line(title: str) -> str:
    """Return the line a digest opens a fragment's entry with.

    Shared, as :func:`excerpt_line` is, with the purge, which finds a digest
    from before #2369 by what it quotes.

    Args:
        title: The fragment's title.

    Returns:
        A markdown heading.
    """
    return f"### {title}"


def excerpt_line(excerpt: str) -> str:
    """Return the line a digest quotes a fragment's words on.

    Args:
        excerpt: What :func:`excerpt_from_body` cut from the fragment's body.

    Returns:
        A markdown list item.
    """
    return f"- Excerpt: {excerpt}"


def _render_fragments_section(
    fragments: list[Fragment],
    excerpts: dict[str, str],
) -> str:
    """Render the per-fragment listing section.

    Args:
        fragments: Fragments observed this week.
        excerpts: Mapping of fragment ID to a short body excerpt.

    Returns:
        Markdown string for the Fragments section.
    """
    lines = ["## Fragments This Week\n"]
    if not fragments:
        lines.append("No unnamed fragments recorded this week.\n")
        return "\n".join(lines) + "\n"
    for frag in fragments:
        created = effective_authored_at(frag).date().isoformat()
        lines.extend(
            (
                f"{heading_line(frag.title)}\n",
                f"- Link: [[{frag.id}]]",
                f"- Created: {created}",
            )
        )
        excerpt = excerpts.get(frag.id, "")
        if excerpt:
            lines.append(excerpt_line(excerpt))
        lines.append("")
    return "\n".join(lines) + "\n"


def _uncompared_line(count: int) -> str:
    """Return the sentence that says *count* notes are in no cluster, and why.

    Only intimate notes are ever refused: every other tier a note can carry
    is one a hosted route may see.
    """
    were = "was" if count == 1 else "were"
    return (
        "Only a model on the vault's own machine may compare intimate notes, "
        f"and this run used none, so {count} {were} left out.\n"
    )


def _render_clusters_section(clusters: list[list[Fragment]], uncompared: int) -> str:
    """Render the Similarity Clusters section.

    Args:
        clusters: Detected clusters.
        uncompared: How many of the week's notes no route could compare.

    Returns:
        Markdown string for the Similarity Clusters section.
    """
    lines = ["## Similarity Clusters\n"]
    if uncompared:
        lines.append(_uncompared_line(uncompared))
    if not clusters:
        lines.append("No similarity clusters emerged this week.\n")
        return "\n".join(lines) + "\n"
    for index, cluster in enumerate(clusters, start=1):
        lines.append(f"### Cluster {index}\n")
        for frag in cluster:
            lines.append(f"- [[{frag.id}|{link_safe_name(frag.title)}]]")
        lines.append("")
    return "\n".join(lines) + "\n"


def _render_prompt_section() -> str:
    """Render the open-ended reflection prompt section.

    Returns:
        Markdown string for the Reflection Prompt section.
    """
    return (
        "## Reflection Prompt\n\n"
        f"> {_REFLECTION_PROMPT}\n\n"
        "What is the Unnamed asking of the ontology?\n\n"
    )


def _render_growth_section(
    this_week_count: int,
    previous: _HistoryEntry | None,
) -> str:
    """Render the Week-over-Week Growth section.

    Args:
        this_week_count: Number of unnamed fragments this week.
        previous: Previous history entry, or ``None`` when this is the
            first run.

    Returns:
        Markdown string for the growth section.
    """
    lines = [
        "## Week-over-Week Growth\n",
        f"- This week: {this_week_count} unnamed fragment(s)",
    ]
    if previous is None:
        lines.extend(("- Previous week: (no earlier digest to compare with)", ""))
        return "\n".join(lines) + "\n"
    delta = this_week_count - previous.fragment_count
    sign = "+" if delta >= 0 else ""
    lines.extend(
        (
            f"- Previous week ({previous.week_start}): {previous.fragment_count}"
            f" unnamed fragment(s)",
            f"- Change: {sign}{delta}",
            "",
        )
    )
    return "\n".join(lines) + "\n"
