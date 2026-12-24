"""What the embeddings pass embeds, and how it treats a cached row (#2311).

PR 2 of 4 under epic #2188. The pass takes its text recipe as a value
(:class:`EmbeddingInputs`) from :func:`creek.link.embeddings.recipe_for_route`:
:attr:`~creek.embedding_text.EmbeddingRecipe.TITLE_AND_BODY` on the local route
since #2313, :attr:`~creek.embedding_text.EmbeddingRecipe.TITLE` on every
hosted route until #2314.

**Three row states.** A cached row in the pass's vector space is:

* **fresh** when its ``content_hash`` is the fragment's target hash under the
  recipe: the index row's ``content_hash`` under ``TITLE``, its
  ``body_text_hash`` under ``TITLE_AND_BODY``;
* **due** when the recipe is ``TITLE_AND_BODY`` and its hash is the
  fragment's title hash: a vector from the title alone, still served (it lives
  in the same space, so mixing costs quality and nothing else) until the pass
  replaces it;
* **stale** otherwise, and dropped as it always was.

Fragments with no row are embedded first, then due ones, in the pass's
checkpoint batches, and the fold keeps every due row not yet replaced, so a
recipe change never shrinks the cache (:class:`PassRows`).

**Bodies.** The index holds both hashes, so judging rows opens no file. A body
is read only for a fragment of the batch about to be embedded, through the
index's own parser and containment rule
(:func:`creek.vault.index.read_fragment_text`), and only its excerpt is kept,
for that batch. A fragment its route refuses by tier is never read at all.

**A body leaves only with a declared tier.** On a non-local route the body is
read only for a fragment whose *declared* tier (the index's fail-closed
``declared_tier``: a file that never wrote its tier down counts as INTIMATE)
the route accepts. An untiered fragment the route still accepts by its model
tier is embedded from its title, as today, with the title hash as its target;
an INTIMATE one is refused by the route's chokepoint, as today. The local
route sends nothing and reads every body.

**Readers outside the pass** (#2312) — the Writing Desk's retrieval, and
reflection grounding and letters through it — judge a row and embed a miss
through :class:`ReaderRecipe`, by the same rules: a due row is served, so a
recipe change alone never spends a live embed, and a miss is embedded from the
text the pass would embed, a body only with a declared tier the route accepts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from creek.embedding_text import (
    EmbeddingRecipe,
    embedding_hash,
    fragment_embedding_text,
    fragment_text,
)
from creek.link.embeddings import content_hash_for_text, recipe_for_route
from creek.link.vector_matrix import GrowingMatrix
from creek.vault.index import read_fragment_text
from creek.vault.tier_reading import DEFAULT_TIER

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from creek.link.embeddings import EmbeddingLinker
    from creek.link.vector_matrix import CacheRowMeta
    from creek.models import Fragment, PrivacyTier

_NEEDS_INDEX_ROWS = (
    "the title-and-body recipe needs the index rows and the vault to read bodies from"
)
"""Why :class:`EmbeddingInputs` refuses a body recipe with nowhere to read."""


class EmbeddingSource(NamedTuple):
    """What the index knows of one fragment's embedding text, file unopened.

    Attributes:
        relpath: The row's vault-relative path: where the body is read from.
        title_hash: The row's ``content_hash``, the ``TITLE`` recipe's hash.
        body_hash: The row's ``body_text_hash``, the ``TITLE_AND_BODY`` hash.
        declared_tier: The row's fail-closed ``declared_tier``: whether a
            non-local route may be sent the body.
    """

    relpath: str
    title_hash: str
    body_hash: str
    declared_tier: str


@dataclass(frozen=True)
class EmbeddingInputs:
    """The recipe a pass embeds under, and where its texts come from.

    Attributes:
        recipe: The text recipe of the pass's route.
        vault_path: The vault the bodies are read from, or ``None``.
        sources: Each fragment's :class:`EmbeddingSource` by id, from the
            index rows the pass loaded, or ``None`` for a caller holding
            whole fragments and no index rows (the ``TITLE`` recipe only).

    Raises:
        ValueError: On construction, for ``TITLE_AND_BODY`` without a vault
            and sources: there is no body to read, and no title fallback.
    """

    recipe: EmbeddingRecipe
    vault_path: Path | None = None
    sources: Mapping[str, EmbeddingSource] | None = None

    def __post_init__(self) -> None:
        """Refuse a body recipe that could not read a body."""
        if self.recipe is EmbeddingRecipe.TITLE_AND_BODY:
            self._body_sources()

    def _body_sources(self) -> tuple[Path, Mapping[str, EmbeddingSource]]:
        """Return the vault and sources a body read needs.

        Raises:
            ValueError: When either is missing.
        """
        if self.vault_path is None or self.sources is None:
            raise ValueError(_NEEDS_INDEX_ROWS)
        return self.vault_path, self.sources

    def _reads_body(self, linker: EmbeddingLinker, source: EmbeddingSource) -> bool:
        """Return whether the pass embeds this fragment's body on *linker*'s route."""
        return self.recipe is EmbeddingRecipe.TITLE_AND_BODY and not (
            linker.refuses_tier(source.declared_tier)
        )

    def targets(
        self, fragments: Sequence[Fragment], linker: EmbeddingLinker
    ) -> dict[str, str]:
        """Return each fragment's target hash: a row holding it is fresh.

        Args:
            fragments: Every fragment of the pass.
            linker: The pass's linker: whether its route may be sent a body.

        Returns:
            Fragment id to the hash of the text the recipe embeds. Read off
            the index rows; a caller with no rows (``TITLE`` only) gets the
            title recipe's hash of each whole fragment.
        """
        if self.sources is None:
            return {
                frag.id: content_hash_for_text(fragment_embedding_text(frag))
                for frag in fragments
            }
        return {
            frag.id: source.body_hash
            if self._reads_body(linker, source := self.sources[frag.id])
            else source.title_hash
            for frag in fragments
        }

    def due_hashes(
        self, fragments: Sequence[Fragment], linker: EmbeddingLinker
    ) -> dict[str, str]:
        """Return the title hash a row must hold to be due, by fragment id.

        Args:
            fragments: Every fragment of the pass.
            linker: The pass's linker: whether its route may be sent a body.

        Returns:
            Empty under ``TITLE``, where no row can be due. Under
            ``TITLE_AND_BODY``, each fragment whose body is embedded and
            whose title hash differs from its target (one with a body),
            mapped to that title hash.
        """
        if self.recipe is EmbeddingRecipe.TITLE:
            return {}
        _vault, sources = self._body_sources()
        return {
            frag.id: source.title_hash
            for frag in fragments
            if (source := sources[frag.id]).title_hash != source.body_hash
            and self._reads_body(linker, source)
        }

    def batch_texts(
        self, linker: EmbeddingLinker, pending: Sequence[Fragment]
    ) -> dict[str, str] | None:
        """Read the embedding texts of the batch about to be embedded.

        Called with the content lock held. Only this batch's excerpts are
        kept; each body is dropped as soon as its excerpt is cut.

        Args:
            linker: The pass's linker: a fragment its route refuses by tier
                is skipped unread.
            pending: The batch's fragments that need a vector.

        Returns:
            ``None`` under ``TITLE``, which opens no file. Otherwise each
            fragment's text by id: the title alone, unread, for a fragment
            whose body may not be sent on the route; the title and excerpt
            read now for the rest. A fragment whose file has gone, no longer
            parses or now holds another id is left out, so it is not
            embedded this pass and its row stays as it is.
        """
        if self.recipe is EmbeddingRecipe.TITLE:
            return None
        _vault, sources = self._body_sources()
        texts: dict[str, str] = {}
        for frag in pending:
            if linker.refuses(frag):
                continue
            source = sources[frag.id]
            text = (
                self._read_text(frag.id, source)
                if self._reads_body(linker, source)
                else fragment_embedding_text(frag)
            )
            if text is not None:
                texts[frag.id] = text
        return texts

    def _read_text(self, fragment_id: str, source: EmbeddingSource) -> str | None:
        """Return a fragment's embedding text as its file holds it now, or ``None``."""
        vault_path, _sources = self._body_sources()
        read = read_fragment_text(vault_path, source.relpath)
        if read is None or read.id != fragment_id:
            return None
        return fragment_text(read, read.body, self.recipe)


TITLE_INPUTS = EmbeddingInputs(recipe=EmbeddingRecipe.TITLE)
"""The inputs of a caller with whole fragments and no index rows."""


@dataclass
class PassRows:
    """The vectors a pass serves, and the cache rows they came from.

    Attributes:
        store: The pass's matrix: fresh rows, then due rows, then whatever
            the pass embeds.
        metas: One cache row's metadata per filled row of *store*.
        fresh_ids: Ids whose row is fresh: never re-embedded this pass.
        due_rows: Ids whose row is due and not yet replaced, to their row.
        computed: Vectors this pass embedded.
    """

    store: GrowingMatrix
    metas: list[CacheRowMeta]
    fresh_ids: set[str]
    due_rows: dict[str, int]
    computed: int = 0

    @classmethod
    def empty(cls, capacity: int) -> PassRows:
        """Return the rows of a pass that found no usable cache row."""
        return cls(GrowingMatrix(capacity), [], set(), {})

    def pending(self, fragments: Sequence[Fragment]) -> list[Fragment]:
        """Return the fragments still needing a vector: no row first, then due."""
        missing = [
            frag
            for frag in fragments
            if frag.id not in self.fresh_ids and frag.id not in self.due_rows
        ]
        return missing + [frag for frag in fragments if frag.id in self.due_rows]

    def place(
        self, metas: Sequence[CacheRowMeta], vectors: Mapping[str, list[float]]
    ) -> list[int]:
        """Put newly embedded vectors in: over their due row, or appended.

        Args:
            metas: The new rows' metadata, one per embedded fragment.
            vectors: The new vectors by fragment id.

        Returns:
            The filled rows now holding the new vectors, in *metas* order of
            the replaced rows first, then the appended ones: what the batch's
            checkpoint writes.
        """
        replaced: list[int] = []
        appended: list[CacheRowMeta] = []
        for meta in metas:
            index = self.due_rows.pop(meta.fragment_id, None)
            if index is None:
                appended.append(meta)
                continue
            self.store.overwrite(index, vectors[meta.fragment_id])
            self.metas[index] = meta
            replaced.append(index)
        start = len(self.metas)
        self.store.extend(
            [meta.fragment_id for meta in appended],
            [vectors[meta.fragment_id] for meta in appended],
        )
        self.metas.extend(appended)
        self.computed += len(metas)
        return replaced + list(range(start, start + len(appended)))

    def row_hashes(self) -> dict[str, str]:
        """Return the ``content_hash`` of the row each served vector came from."""
        return {meta.fragment_id: meta.content_hash for meta in self.metas}


_TIER_KEY = "privacy_tier"
"""The front-matter key whose absence makes a fragment's declared tier INTIMATE."""


def declared_tier(fragment: Fragment) -> PrivacyTier:
    """Return the tier *fragment*'s file declared, or the default (#2312).

    The index row's ``declared_tier`` for a fragment loaded whole: a file that
    never wrote its tier down counts as PERSONAL. The model defaults a missing
    tier to ``unclassified``, so the rule reads whether the tier was among the
    fields the file set. Pinned equal to the index's reading by
    ``tests/test_embedding_recipe_readers.py``.

    Args:
        fragment: A fragment validated from its file's front matter.

    Returns:
        Its own tier when its file set one, the default otherwise.
    """
    if _TIER_KEY not in fragment.model_fields_set:
        return DEFAULT_TIER
    return fragment.privacy_tier


@dataclass(frozen=True)
class ReaderRecipe:
    """How a reader of the cache outside the pass follows its recipe (#2312).

    Attributes:
        recipe: The recipe of the reader's route.
        linker: The reader's linker: whether its route may be sent a body.
    """

    recipe: EmbeddingRecipe
    linker: EmbeddingLinker

    @classmethod
    def of(cls, linker: EmbeddingLinker) -> ReaderRecipe:
        """Return the recipe of *linker*'s route.

        Args:
            linker: The reader's linker.

        Returns:
            The reader's recipe, from :func:`recipe_for_route`.
        """
        return cls(recipe_for_route(linker.space.route), linker)

    def _reads_body(self, fragment: Fragment) -> bool:
        """Return whether the pass embeds *fragment*'s body on this route."""
        return self.recipe is EmbeddingRecipe.TITLE_AND_BODY and not (
            self.linker.refuses_tier(declared_tier(fragment))
        )

    def text(self, fragment: Fragment, body: str) -> str:
        """Return the text the pass embeds for *fragment*: what a miss embeds.

        Args:
            fragment: The fragment.
            body: Its body, as the reader's record carries it.

        Returns:
            Its title and *body* under the body recipe when the route may be
            sent the body; its title otherwise.
        """
        if self._reads_body(fragment):
            return fragment_text(fragment, body, self.recipe)
        return fragment_embedding_text(fragment)

    def target(self, fragment: Fragment, body: str) -> str:
        """Return the hash a fresh row for *fragment* holds.

        Args:
            fragment: The fragment.
            body: Its body, as the reader's record carries it.

        Returns:
            The hash of :meth:`text`.
        """
        return embedding_hash(self.text(fragment, body))

    def served(self, fragment: Fragment, body: str) -> tuple[str, ...]:
        """Return the hashes of the rows a reader serves for *fragment*.

        Args:
            fragment: The fragment.
            body: Its body, as the reader's record carries it.

        Returns:
            The target first. Under ``TITLE_AND_BODY`` the title hash follows
            it: a due row is served until the pass replaces it, so a recipe
            change alone never spends a live embed.
        """
        target = self.target(fragment, body)
        if self.recipe is EmbeddingRecipe.TITLE:
            return (target,)
        return target, embedding_hash(fragment_embedding_text(fragment))
