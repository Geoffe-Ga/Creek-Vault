"""``creek.reflect`` MCP tool — anchored Higher-Self margin notes (#751).

Takes one journal entry (raw ``content`` or an ``entry_ref`` fragment id) plus a
privacy-tier ceiling and returns ``{notes: [{quote, kind, note}], essay?}`` —
warm, second-person, anti-guru reflections that mirror the user's own wisdom,
read beside at most three of their own past notes. Those are found by where the
entry stands (frequency, phase, dosage) through the fragment index, never by
reading the vault (:mod:`creek_mcp.past_grounding`, ADR-0022), and the entry's
position also picks the voice skills the prompt carries. Distinct from the
essay-shaped ``draft``/``author``/``mine`` surface; this is the reflection
surface Adepthood's journal needs.

Since #873 an ``ok``/``empty`` response may also carry two **optional**,
bounded fields — ``related_praxis`` and ``related_eddies`` — naming the
compiled-layer structures the entry and its grounding belong to. They are
absent whenever nothing qualifies, so a consumer written against the older
shape parses an unchanged response. Their admission rule is *not* the
reflection's: a compiled page carries no ``privacy_tier`` of its own and is
synthesised from fragments the caller may not be entitled to, so
:mod:`creek_mcp.compiled_pages` publishes one only when every contributing
fragment is within the ceiling, and withholds any page whose provenance it
cannot enumerate in full.

Since #2126 every ``ok``/``empty`` response carries ``voice``: ``owner`` when
the prompt carried the owner's own style
(:func:`creek.author.reply_voice.reply_style`, admitted at the caller's
ceiling), ``higher_self`` when the vault holds none or the style had to be
given up to fit the pool cap.

Four guarantees this module enforces:

- **The ceiling is enforced on read (#846).** An ``entry_ref`` resolves a vault
  fragment the caller did not supply, so its classified tier is checked against
  the caller's ``privacy_tier_ceiling`` before anything is done with its text: an
  above-ceiling fragment is refused outright rather than reflected. Raw inline
  ``content`` is the caller's own text and carries no classification, so it is
  never gated here.
- **INTIMATE never egresses.** The LLM callable is obtained from a *tier-keyed
  factory* (``llm_factory(tier)``). The production factory resolves through
  :class:`creek.classify.llm.router.ModelRouter`, whose
  ``_enforce_local_for_intimate`` chokepoint redirects an INTIMATE call to the
  local ``default`` model — or raises :class:`IntimateRoutingError` rather than
  egressing. This module never picks a provider or re-checks the tier itself; it
  only derives the routing tier and hands it over. The routing tier is the
  **more sensitive** of the entry's own classified ``privacy_tier`` (when it came
  from a vault fragment via ``entry_ref``) and the ceiling-derived tier — so an
  admitted INTIMATE fragment still routes local under a broader ceiling, which is
  defense in depth behind the read-side gate above. Raw inline ``content`` carries
  no classification, so there the guarantee is bounded by the caller's declared
  ceiling (a caller cannot mark intimate content ``open`` and also have it treated
  as intimate without classifying it first). Both fail closed to INTIMATE on
  anything unrecognised.
- **Quotes are verbatim.** Every returned ``quote`` is validated to be a
  substring of the entry (whitespace-normalised). Model-supplied spans that are
  not are dropped — the client re-anchors verbatim quotes to character offsets
  itself, so a hallucinated span must never reach it.
- **Care boundary (#753).** A ``care_guard`` seam is injected; when it flags the
  entry, the tool escalates (returning the structured ``CARE_SIGNAL`` pointing to
  human support) and never calls the model. The production guard is
  :func:`creek.care.guardrail.acute_distress_guard`, threaded in by
  ``build_server``; the seam stays injectable so tests can substitute their own.

Underneath those guarantees, every read and parse failure answers with a
structured dict rather than raising: a malformed or unreadable file under
``01-Fragments`` is skipped during ``entry_ref`` resolution (#847), and a
malformed model turn degrades to no notes. No parse error crosses the MCP
boundary. Nor does a failed model dial: anything in
:data:`~creek.classify.llm.providers.PROVIDER_CALL_FAILURES` — an Ollama
``httpx`` error included, which once escaped as FastMCP ``isError`` text with
its URL (#2083) — is a structured refusal naming the exception's type only.
Nor does a failed *build* of the LLM factory or grounding route: a stale
``CREEK_CONFIG``, a schema-invalid config, or a config YAML cannot parse —
each of whose messages names the config path — once escaped as ``isError``
text, because both were built before this module's catch (#2091).
:func:`build_reflect_factory` builds it for the MCP tool and ``POST
/v1/reflections`` alike and refuses with the type name. That refusal is decided
before :func:`reflect_tool` runs, so it appends no audit line: nothing was
reflected, and the one audit append lives inside the tool.

A dial or build failure is logged as one WARNING carrying the **type name
only**: no message, no ``exc_info``, no ``logger.exception``. This is deliberately
narrower than the traceback-bearing record ``creek.draft`` and
``creek.author`` keep, because the ``/v1`` refusal-log contract
(``tests/test_api_reflect_refusal_log.py``) forbids provider text in any
record on this path, a formatted traceback included.

The LLM and the grounding are both injectable seams so the tool is unit-testable
with no live calls. ``build_server`` supplies the production LLM factory and
leaves ``retrieve`` unset. The title retrieval further down
(:func:`_default_retrieve`, :class:`GroundingSession`) serves a letter's related
pages through :func:`related_for_content`, not reflections.
"""

from __future__ import annotations

import logging
import re
import threading
from itertools import chain, islice, starmap
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Protocol

from creek._containment import escaping_child
from creek.care.guardrail import CARE_POLICY, CARE_SIGNAL
from creek.classify.llm.pool_boundary import pool_prompt_within_cap
from creek.classify.llm.providers import (
    PROVIDER_CALL_FAILURES,
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.classify.structured import (
    JSONSchema,
    ShapedPrompt,
    nullable,
    object_schema,
)
from creek.config import CONFIG_LOAD_FAILURES
from creek.reply_voice import HIGHER_SELF_STYLE, ReplyStyle, ReplyVoice
from creek.vault.past_notes import Position, Relation
from creek.vault.reader import (
    CORPUS_SUBDIRS,
    FRONTMATTER_LOAD_ERRORS,
    PARSER_FAULTS,
    at_tier,
    tiers_from_above,
    try_validate_fragment,
)
from creek.vault.tier_reading import as_private_as
from creek_mcp.audit import MCPAuditLog
from creek_mcp.compiled_pages import RelatedCompiled, related_compiled
from creek_mcp.past_grounding import Entry, ground_in_past_notes, placed_by_model
from creek_mcp.tier_ceiling import (
    TierCeiling,
    frontmatter_tier,
    refusal_response,
    routing_tier,
    tier_allowed,
    to_privacy_override,
)
from creek_mcp.vault_index import (
    FRAGMENTS_SUBDIR,
    in_subtree,
    read_through_index,
    walk_order,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from creek.author.agents import RetrievalSpecialist
    from creek.author.models import EvidenceBundle
    from creek.classify.privacy_filter import PrivacyTierOverride
    from creek.link.embeddings import EmbeddingSpace, TextEmbedder
    from creek.models import Fragment, PrivacyTier
    from creek.vault.index import VaultIndex
    from creek.vault.past_notes import PastNote
    from creek_mcp.index_warmer import IndexWarmer

    # Reads one corpus file under a root: ``_read_document``, or a memo of it.
    _DocumentReader = Callable[[Path, Path], "_CorpusDocument | None"]

    GroundingRoute = Callable[[PrivacyTier], TextEmbedder | None]
    """Decides, per routing tier, which embedding route grounds a reflection.

    ``None`` keeps the local route; an embedder routes grounding through it;
    raising means no route may ground this request, so it is ungrounded.
    """

logger = logging.getLogger(__name__)

TOOL_NAME = "creek.reflect"

PROMPT_TOO_LONG_REASON: Final[str] = "prompt_too_long"
"""The refusal reason for an entry that cannot fit under the prompt cap.

ADR-0016 Decision 1 item 4, vault side. Grounding snippets are dropped first;
an entry that still exceeds the cap is **refused, never truncated**, so a
reflection never silently reads part of an entry and reports margin notes as
though it had read the whole thing. The reason is content-free — the name of
the condition and nothing about the entry — and
:func:`creek_mcp.httpapi.reflect.reflect_refusal_code` maps it to
``invalid_request``, because the caller can act on it: send less, or send the
entry in pieces they chose.

Imported by the HTTP adapter rather than respelled there: a drifted copy would
silently fall through that mapping to ``internal_error``.
"""

RATE_LIMITED_REASON: Final[str] = "reflection rate limited"
"""The refusal reason for a rate limit, as opposed to an outage.

Distinguished from the generic provider-failure refusal because the two want
different client behaviour and, since contract 0.19, different wire codes: a
cap means wait, an outage means retry or escalate (ADR-0016 Decision 1
items 4, 8 and 10).

It covers **two** sources, deliberately, because both are the same fact about
the same request: the shared pool's own admission refusal, and a 429 from the
vendor a writer's request key is spending on (ADR-0015). Both arrive as
:class:`~creek.classify.llm.providers.ProviderRateLimitError`, and a writer
whose own key is rate limited should be shown a wait for exactly the reason a
pool-capped one should. The ``retry_after`` such an error may carry is **not**
forwarded: the published ``Retry-After`` is a constant, because a wait derived
from a vendor's own response would relay upstream detail this surface never
relays.
"""

REQUEST_KEY_REJECTED_REASON: Final[str] = "reflection request key rejected"
"""The refusal reason for a writer's request key its vendor refused (0.28).

Separated from the generic provider-failure refusal for the reason
:data:`RATE_LIMITED_REASON` is: the two want different client behaviour. An
outage may clear on retry; a key the vendor answered ``401``/``403`` fails the
same way every time, and only the writer replacing it helps (ADR-0015).
:func:`creek_mcp.httpapi.reflect.reflect_refusal_code` maps it to
``request_key_rejected``. Raised only for a call that carried a request key, so
the operator's own refused key still reaches the generic refusal. Fixed text:
never the key, the vendor's message or its status.

Imported by the HTTP adapter rather than respelled there, like
:data:`PROMPT_TOO_LONG_REASON`.
"""

_DEFAULT_MAX_NOTES = 6
_ALLOWED_KINDS = {"reframe", "fear", "longing", "value", "pattern", "tension", "gift"}

_MAX_REQUESTED_NOTES: Final[int] = 10
_REFLECTION_BASE_OUTPUT_TOKENS: Final[int] = 64
_REFLECTION_TOKENS_PER_NOTE: Final[int] = 48
_REFLECTION_MAX_OUTPUT_TOKENS: Final[int] = 512
"""Trusted output-budget inputs for one reflection model turn (#1820).

The HTTP contract admits one through ten notes. Direct MCP callers still pass
an ordinary integer, so the count is clamped before it can influence cost. The
hard cap is the production-deadline bound; the smaller values let one-note
callers buy less generation rather than always paying the maximum.

The cap was 128 until a live measurement (2026-10-23): ``claude-sonnet-4-6``
answering a ten-note request on an ordinary five-sentence entry wrote ~515
characters (about 130-150 tokens) for three notes. Truncation is refused rather
than parsed (``_complete_generation``), so every real reflection on a managed
vault came back ``temporarily_unavailable``. 512 holds that reply with room for
longer entries, and stays well under the letter's ``LETTER_MAX_OUTPUT_TOKENS``.
"""

_MAX_LIVE_EMBEDS: Final[int] = 256
"""Cache misses one interactive grounding pass may embed from scratch (#1034).

Bounds the **first** call against a cold vault, which is the unbounded case:
with no ``embeddings.parquet``, ranking previously live-embedded the entire
admitted corpus on every request, and ``POST /v1/reflections`` is published as a
read under a 30 s deadline whose caller is *shed* while the abandoned worker
thread keeps embedding — so a retrying caller stacked detached grounding passes.

Why a cap and not the alternatives, recorded so the choice is not re-litigated
silently. *Refuse-with-reason* would remove working grounding from every vault
that has not run ``creek link --method embeddings`` — the normal state of a new
vault. *Persist-back* bounds call two while leaving call one unbounded, and puts
a vault **write** on a route ``docs/api.md`` publishes as mutating no vault
state, racing ``creek link``. A cap is the only option that is a strict
narrowing, adds no write, bounds the first call, and leaves every vault smaller
than the budget bit-identical.

256 is chosen so it exceeds any vault this bound is not meant to change while
staying far below the corpus sizes that made the pass pathological; the batch
producer (``creek link``) remains the way to ground a large vault fully.

A change of the route's text recipe does not spend it (#2312): the specialist
serves a cached title vector while the link pass replaces it, and embeds a
true miss from the text that pass would embed.
"""


_QUOTED_PHRASE: Final[re.Pattern[str]] = re.compile(r'"([^"]+)"')
"""A phrase in plain double quotation marks; :func:`_plain` runs first."""

_QUOTED_PHRASE_WORDS: Final[int] = 4
"""Fewest words in quotation marks that read as a quotation."""

_PLAIN_MARKS: Final[dict[int, str]] = str.maketrans(
    {"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"}
)

_RELATION_GLOSS: Final[dict[Relation, str]] = {
    Relation.SAME_PLACE: "from the same place as this entry",
    Relation.OTHER_DOSAGE: "from the same place on its other side",
    Relation.NEAREST: "from nearby",
}
"""How the prompt says why a past note is there."""

_PAST_NOTES_ASK: Final[str] = (
    "The SOURCE FRAGMENTS are the writer's own past notes. When one truly "
    "speaks to this entry, let a margin note remember it for them: say in up "
    "to 30 words what they already knew or lived then, and add "
    '"past": <that fragment\'s number> and "past_words": <a short span copied '
    "verbatim from that fragment> to that note. Never invent a memory, and "
    "leave both keys out of a note that draws on none.\n\n"
)
"""Added to the prompt only when past notes ride along."""


class _CorpusDocument(NamedTuple):
    """One readable Markdown document from a reflection corpus subtree."""

    metadata: dict[str, Any]
    body: str


def _read_document(path: Path, root: Path) -> _CorpusDocument | None:
    """Parse one corpus file, or ``None`` when it escapes *root* or cannot be read.

    The per-file rule every reflection corpus read shares: a leaf symlinked
    out of its subtree is skipped with a warning, and an unreadable file is
    skipped at debug (#847) — logging the exception's type only, for the
    reason given at :func:`_resolve_entry`.
    """
    import frontmatter

    if escaping_child(path, root):
        logger.warning("Skipping a fragment whose symlink leaves %s: %s", root, path)
        return None
    try:
        post = frontmatter.load(path)
    except (*FRONTMATTER_LOAD_ERRORS, *PARSER_FAULTS) as exc:
        logger.debug("Skipping unreadable fragment %s (%s)", path, type(exc).__name__)
        return None
    return _CorpusDocument(post.metadata.copy(), post.content)


def _matching_entry(
    paths: Sequence[Path], root: Path, entry_ref: str, read: _DocumentReader
) -> _CorpusDocument | None:
    """Return the first readable document among *paths* whose ``id`` is *entry_ref*."""
    for path in paths:
        document = read(path, root)
        if document is not None and str(document.metadata.get("id", "")) == entry_ref:
            return document
    return None


def _indexed_entry(
    index: VaultIndex, entry_ref: str, read: _DocumentReader
) -> _CorpusDocument | None:
    """Resolve *entry_ref* opening only the files that could carry it (#2200).

    Those are the fragment rows the index holds for the id and the
    ``01-Fragments`` files that are not fragments at all — ``entry_ref`` has
    always resolved from raw front matter, so a plain note carrying an ``id``
    still resolves — visited in walk order, so the first match is the walk's.
    """
    rows = in_subtree(index.find(entry_ref), FRAGMENTS_SUBDIR)
    others = index.non_fragment_paths(FRAGMENTS_SUBDIR)
    vault_path = index.vault_path
    paths = [
        vault_path / relpath
        for relpath in walk_order([*(r.path for r in rows), *others])
    ]
    root = (vault_path / FRAGMENTS_SUBDIR).resolve(strict=False)
    document = _matching_entry(paths, root, entry_ref, read)
    if document is None:
        return None
    # A row holds the tier of the note above it too, which one file can't show.
    for row in rows:
        own = document.metadata.get("privacy_tier")
        stricter = as_private_as(own, row.declared_tier) if row.parent_id else None
        if stricter is not None:
            document.metadata["privacy_tier"] = stricter.value
    return document


def _walked_entry(
    vault_path: Path, entry_ref: str, read: _DocumentReader
) -> _CorpusDocument | None:
    """Resolve *entry_ref* by walking ``01-Fragments``: the index-less fallback."""
    root = vault_path / FRAGMENTS_SUBDIR
    if not root.exists():
        return None
    paths = sorted(root.rglob("*.md"))
    return _matching_entry(paths, root.resolve(strict=False), entry_ref, read)


def _walked_retrieval_records(
    vault_path: Path, read: _DocumentReader
) -> list[tuple[Fragment, str]]:
    """Return every model-valid corpus record, parsed from every corpus file."""
    records: list[tuple[Fragment, str]] = []
    for subdir in CORPUS_SUBDIRS:
        root = vault_path / subdir
        if not root.exists():
            continue
        resolved_root = root.resolve(strict=False)
        for path in sorted(root.rglob("*.md")):
            document = read(path, resolved_root)
            if document is None:
                continue
            fragment = try_validate_fragment(document.metadata, path)
            if fragment is not None:
                records.append((fragment, document.body))
    tiers = tiers_from_above(fragment for fragment, _body in records)
    return [
        (at_tier(fragment, {}, tiers.get(fragment.id))[0], body)
        for fragment, body in records
    ]


class _ReflectionCorpus:
    """One request's tier-neutral, lazily read view of the corpus.

    Nothing is filtered by a caller's ceiling here; each consumer applies its
    own admission rule. Entry resolution reads the sidecar index and opens
    only the files that could carry the id (#2200); compiled-page provenance
    reads the index itself (:func:`creek_mcp.compiled_pages.read_corpus`).
    Only the production grounder needs every body — its lexical ranking
    scores each admitted fragment's text — so the full parse happens on the
    first :meth:`retrieval_records` call. Each file is parsed at most once per
    request: the files entry resolution opened are reused by that parse.

    The view is deliberately request-scoped: caching it on the server would
    make edits invisible and, if filtered first, could carry one caller's tier
    override into another.
    """

    def __init__(self, vault_path: Path) -> None:
        """Bind the view to *vault_path*; nothing is read yet."""
        self._vault_path = vault_path
        self._records: list[tuple[Fragment, str]] | None = None
        self._parsed: dict[Path, _CorpusDocument | None] = {}

    def _read(self, path: Path, root: Path) -> _CorpusDocument | None:
        """Return :func:`_read_document` of *path*, parsing it once per request."""
        if path not in self._parsed:
            self._parsed[path] = _read_document(path, root)
        return self._parsed[path]

    def entry(self, entry_ref: str) -> _CorpusDocument | None:
        """Return the first ``01-Fragments`` document whose ``id`` is *entry_ref*."""
        vault_path = self._vault_path
        return read_through_index(
            vault_path,
            lambda index: _indexed_entry(index, entry_ref, self._read),
            lambda: _walked_entry(vault_path, entry_ref, self._read),
        )

    def retrieval_records(self) -> list[tuple[Fragment, str]]:
        """Return every model-valid corpus record, without tier filtering."""
        if self._records is None:
            self._records = _walked_retrieval_records(self._vault_path, self._read)
        return list(self._records)


def _load_reflection_corpus(vault_path: Path) -> _ReflectionCorpus:
    """Return this request's corpus view; see :class:`_ReflectionCorpus`."""
    return _ReflectionCorpus(vault_path)


class GroundingSession:
    """One owner's reused :class:`RetrievalSpecialist`, held for a server or app.

    The #1034 defect is one of **lifetime**, not of memoisation:
    :class:`~creek.author.agents.RetrievalSpecialist` already memoises its model
    handle and its parquet map per instance (pinned by
    ``test_retrieval_reuses_linker_across_gather_calls`` and
    ``test_retrieval_loads_cache_once_across_gather_calls`` in
    ``tests/test_real_agents.py``), but :func:`_default_retrieve` built a fresh
    one *inline in the call expression* and dropped it, so every
    ``creek.reflect`` paid a sentence-transformer load from disk plus a full
    parquet read before any corpus work. This class supplies the missing
    lifetime and owns the bounded, in-memory vectors produced during it.

    **Owner-scoped, never a module global.** One instance per ``build_server``
    and one per ``create_app``, passed down explicitly. A process global or an
    ``lru_cache`` would carry one test's autouse model mock into the next —
    the hazard ``RetrievalSpecialist``'s own docstring names.

    **Exactly one specialist at a time.** A different vault *replaces* the slot
    rather than accumulating one entry per path. That matters on ``/v1``, where
    production passes no ``vault_path`` and ``configured_vault`` re-reads
    ``creek_config.yaml`` per request: a per-vault dict on a multi-vault or
    reconfigured host would grow one loaded model plus one full id→vector map
    per distinct path, for the life of the process — unbounded per-request
    growth introduced by a change whose purpose is bounding cost.

    **All shared mutation happens under one lock.** ``/v1`` serves reads in
    worker threads with several concurrency slots, so two first requests really
    can race. Building, warming, gathering, and filling the live-vector cache
    under the lock makes each cold fragment embed a single spend rather than a
    duplicated miss in both workers.

    **No override-derived decision is reused.** The session keys on the vault
    only. Tier admission is re-decided per call from that caller's own override;
    what is shared is the tier-blind model handle, parquet map, and at most
    :data:`_MAX_LIVE_EMBEDS` content-hash-keyed live vectors. The live map is
    reconciled from a deterministic prefix of the unfiltered corpus before the
    override is applied, so neither call order nor a prior ceiling selects its
    membership. Ranking consults vectors only for ids the current call then
    admits; stale vectors are replaced, and all are dropped on a vault switch.
    """

    def __init__(self) -> None:
        """Create an empty session; the first :meth:`specialist` call fills it."""
        self._lock = threading.RLock()
        self._specialist: RetrievalSpecialist | None = None
        self._vault: Path | None = None
        self._space: EmbeddingSpace | None = None
        self._live_vectors: dict[str, tuple[str, list[float]]] = {}

    def specialist(
        self, vault: Path, embedder: TextEmbedder | None = None
    ) -> RetrievalSpecialist:
        """Return this session's warmed specialist for *vault*, building once.

        The import is deferred to here, not module scope, so importing this tool
        does not drag in the author agents and their embedding stack — the same
        reason :func:`_default_retrieve` imports lazily, which keeps the server
        bootable when those heavier deps are missing.

        Failure stores nothing: if the model or the parquet cannot be loaded the
        exception propagates to :func:`_default_retrieve`'s swallow, the slot is
        left as it was, and the next call retries rather than caching a broken
        session for the life of the process.

        :data:`_MAX_LIVE_EMBEDS` is read **here, at construction time**, not
        captured as a parameter default when this class was defined. That is
        deliberate and load-bearing for testability: a default argument binds
        once at import, so the published cap could not be reached from a test
        without passing it explicitly — which would have tested a value the
        production path never uses. Reading the module constant at call time
        means a test can monkeypatch it and exercise the real production path,
        and it is why this method takes no budget argument at all.

        **Keyed on the vector space too (#1904).** A specialist built for the
        local route and one built for the attested pool read different parquet
        rows and produce incommensurable vectors, so switching route replaces
        the slot and clears the live map exactly as switching vault does. The
        live map never holds vectors from two spaces at once.

        Args:
            vault: The vault this grounding pass will read.
            embedder: The non-local embedding route this pass uses, or
                ``None`` for the local sentence-transformer.

        Returns:
            The warmed specialist, freshly built when this session held none or
            held one for a different vault or a different vector space.
        """
        from creek.author.agents import RetrievalSpecialist

        space = None if embedder is None else embedder.space
        with self._lock:
            if (
                self._specialist is not None
                and self._vault == vault
                and self._space == space
            ):
                return self._specialist
            built = RetrievalSpecialist(
                max_live_embeds=_MAX_LIVE_EMBEDS, embedder=embedder
            )
            built.warm(vault)
            self._specialist = built
            self._vault = vault
            self._space = space
            self._live_vectors.clear()
            return built

    def can_embed(self, vault: Path, embedder: TextEmbedder | None = None) -> bool:
        """Return whether this route can embed a query, before any corpus is read.

        Args:
            vault: The vault the grounding pass would read.
            embedder: The non-local embedding route, or ``None`` for local.

        Returns:
            :meth:`~creek.author.agents.RetrievalSpecialist.can_embed`'s answer
            for this session's specialist.
        """
        with self._lock:
            return self.specialist(vault, embedder).can_embed(vault)

    def gather(
        self,
        query: str,
        vault: Path,
        override: PrivacyTierOverride,
        *,
        corpus: Sequence[tuple[Fragment, str]] | None = None,
        query_tier: PrivacyTier | None = None,
        embedder: TextEmbedder | None = None,
    ) -> EvidenceBundle:
        """Gather with one bounded live-vector cache under the session lock.

        Serialising the whole gather is intentional. ``/v1`` may run two reads
        concurrently; without this lock both cold calls can miss the same
        in-memory row and duplicate every live embed before either stores it.
        The cache holds at most :data:`_MAX_LIVE_EMBEDS` tier-blind vectors,
        reconciled from the unfiltered *corpus* before this call independently
        applies its own tier override for ranking. It clears on a vault switch.

        Args:
            query: Entry text whose neighbours are requested.
            vault: Vault root owning the corpus and cache.
            override: This call's privacy admission override.
            corpus: Optional request snapshot, already parsed but unfiltered.
            query_tier: The routing tier of the entry being reflected, handed
                to a non-local route's chokepoint for the query vector.
            embedder: The non-local embedding route, or ``None`` for local.

        Returns:
            The specialist's provenance-carrying evidence bundle.
        """
        with self._lock:
            specialist = self.specialist(vault, embedder)
            return specialist.gather(
                query,
                vault,
                override=override,
                corpus=corpus,
                live_cache=self._live_vectors,
                max_live_cache_entries=_MAX_LIVE_EMBEDS,
                query_tier=query_tier,
            )


class _Grounding(NamedTuple):
    """One grounding pass: the prompt lines, and the fragments they came from.

    The ids are carried so :mod:`creek_mcp.compiled_pages` can *select*
    candidate eddy and praxis pages from the same pass rather than running a
    second embedding sweep (issue #873's constraint). They select only: every
    candidate page's provenance is re-checked against the ceiling there, so
    these ids confer no authority.

    Attributes:
        lines: The grounding snippets fed to :func:`_build_prompt` — corpus
            fragment *titles* under the default grounder, never body text,
            most relevant first.
        line_ids: The ids of the fragments each line was drawn from, parallel
            to *lines*. Empty for an injected grounder, which returns none.
        entry_ids: The reflected entry's own ``entry_ref``, when it resolved a
            fragment. It leads the seeds, and no cap drops it.
        notes: The past notes behind *lines*, parallel to them. Empty for an
            injected grounder and for a letter's title retrieval.
        ready: ``False`` when the fragment index could not answer, so having
            no lines does not mean nothing fits.
    """

    lines: list[str]
    line_ids: list[list[str]]
    entry_ids: list[str]
    notes: tuple[PastNote, ...] = ()
    ready: bool = True

    def seeds(self, kept: int) -> list[str]:
        """Return the ids that may select compiled pages for this prompt.

        Only the first *kept* lines count: a neighbour whose snippet was
        dropped to fit the prompt cap did not ground the reflection, so it may
        not name a page as related to it (#1923).

        Args:
            kept: How many of *lines* the prompt carries.

        Returns:
            The entry's own id, then the kept lines' ids, in retrieval order.
        """
        return [*self.entry_ids, *chain.from_iterable(self.line_ids[:kept])]

    @property
    def source_ids(self) -> list[str]:
        """Every id this pass drew on, as if no line were dropped."""
        return self.seeds(len(self.lines))


class _RouteDecision(NamedTuple):
    """Which embedding route grounds one reflection (#1904, ADR-0018).

    Attributes:
        embedder: The non-local route, or ``None`` for the local default.
        query_tier: The tier the query is embedded at — the reflection's own
            routing tier, never a looser one.
        allowed: ``False`` when the route decision itself refused grounding
            (the pool was chosen but no attested embedding pin can be met), in
            which case the reflection is ungrounded and nothing is embedded.
    """

    embedder: TextEmbedder | None = None
    query_tier: PrivacyTier | None = None
    allowed: bool = True


def _decide_route(
    grounding_route: GroundingRoute | None, tier: PrivacyTier
) -> _RouteDecision:
    """Ask *grounding_route* which embedding route grounds a *tier* reflection.

    Any failure to decide is a refusal to ground, never a fallback to some
    other route: ADR-0016 Q2's fallback is option (iii), ungrounded, so an
    embedding never leaves by a route nobody chose. Only the exception's type
    name is logged.

    Args:
        grounding_route: The injected decision, or ``None`` for local.
        tier: The reflection's routing tier.

    Returns:
        The decision.
    """
    if grounding_route is None:
        return _RouteDecision(query_tier=tier)
    try:
        embedder = grounding_route(tier)
    except Exception as exc:
        logger.info("Grounding withheld: no admissible route (%s)", type(exc).__name__)
        return _RouteDecision(query_tier=tier, allowed=False)
    return _RouteDecision(embedder=embedder, query_tier=tier)


class _LLM(Protocol):
    """A prompt-completion callable returning the model's raw text."""

    def __call__(self, prompt: str) -> str:
        """Return the completion for *prompt*."""


class _LLMFactory(Protocol):
    """Builds a tier-routed LLM callable; INTIMATE is forced local by the router."""

    def __call__(self, tier: PrivacyTier, *, max_tokens: int) -> _LLM:
        """Return a routed LLM callable with a hard output ceiling."""


def _bounded_note_count(max_notes: int) -> int:
    """Clamp any direct-call note count to the public contract's safe range."""
    return min(max(max_notes, 1), _MAX_REQUESTED_NOTES)


def _reflection_output_token_budget(max_notes: int) -> int:
    """Return the trusted, hard-capped output budget for one reflection turn."""
    requested = _bounded_note_count(max_notes)
    scaled = _REFLECTION_BASE_OUTPUT_TOKENS + _REFLECTION_TOKENS_PER_NOTE * requested
    return min(scaled, _REFLECTION_MAX_OUTPUT_TOKENS)


def _routing_tier(ceiling: TierCeiling, entry_tier: PrivacyTier | None) -> PrivacyTier:
    """Pick the routing tier — never below the entry's *actual* classification.

    The router's cloud gate keys on :class:`PrivacyTier`, never on
    :class:`TierCeiling`. Two signals are reconciled by taking the **more
    sensitive**:

    - *entry_tier* — the entry's own classified ``privacy_tier`` when it came
      from a vault fragment (``None`` for raw inline ``content``, which carries
      no classification). This is the load-bearing signal: an INTIMATE fragment
      must route local even if the caller declared a lower ceiling.
    - the *ceiling*-derived tier (its most-sensitive admitted tier), which is the
      only signal available for raw ``content``.

    Failing closed: an unrecognised ceiling, or an *entry_tier* outside the known
    ranks, routes as INTIMATE (local-only).

    An above-ceiling *entry_tier* is now refused upstream by
    :func:`_above_ceiling` before this function ever runs (#846), so in practice
    this only reconciles an *admitted* ``entry_ref`` (or raw ``content``, which
    has no *entry_tier*) against the ceiling. It stays in place as defense in
    depth — the load-bearing INTIMATE-never-egresses guarantee — and must not be
    removed.

    The reconciliation itself lives in
    :func:`creek_mcp.tier_ceiling.routing_tier`, shared with ``creek.compile``
    (#928); this wrapper keeps the reflect-specific reasoning above attached to
    the call site that depends on it.
    """
    return routing_tier(ceiling, entry_tier)


def _above_ceiling(entry_tier: PrivacyTier | None, ceiling: TierCeiling) -> bool:
    """Return whether a resolved entry's classified tier exceeds *ceiling*.

    Delegates the rank comparison to :func:`creek_mcp.tier_ceiling.tier_allowed`,
    the canonical read-side admission predicate, so this tool cannot drift from
    the rest of the MCP surface.

    Args:
        entry_tier: The entry's classified ``privacy_tier``, or ``None`` for raw
            inline ``content`` — which carries no classification and is the
            caller's own text, so it is never above the ceiling.
        ceiling: The caller's declared ceiling.

    Returns:
        ``True`` when the entry must be refused rather than reflected.
    """
    return entry_tier is not None and not tier_allowed(entry_tier, ceiling)


def _normalise(text: str) -> str:
    """Collapse runs of whitespace so quote matching tolerates LLM reflow."""
    return " ".join(text.split())


def _is_verbatim(quote: str, entry: str) -> bool:
    """Return whether *quote* appears in *entry* (whitespace-normalised)."""
    needle = _normalise(quote)
    return bool(needle) and needle in _normalise(entry)


def _parse_notes(response_text: str) -> tuple[list[dict[str, Any]], str | None]:
    """Parse the model response into raw notes + an optional essay.

    Strips a single code fence, then parses JSON (falling back to a YAML
    safe-load for fenced YAML), and reads ``notes`` / ``essay``. Any structural
    problem degrades to ``([], None)`` rather than raising — a malformed model
    turn yields no notes, never a crash or unvalidated output.
    """
    import json

    import yaml

    text = response_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if len(lines) >= 2 else lines)
        text = text.removesuffix("```")
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        try:
            data = yaml.safe_load(text)
        except (ValueError, TypeError, yaml.YAMLError):
            # ``yaml.YAMLError`` (ScannerError/ParserError) is NOT a ValueError,
            # so it must be caught explicitly or malformed YAML would crash the
            # tool across the MCP boundary, breaking the never-raises contract.
            return [], None
    if not isinstance(data, dict):
        return [], None
    raw_notes = data.get("notes")
    notes = (
        [n for n in raw_notes if isinstance(n, dict)]
        if isinstance(raw_notes, list)
        else []
    )
    essay = data.get("essay")
    return notes, essay if isinstance(essay, str) and essay.strip() else None


def _clean_notes(
    raw_notes: list[dict[str, Any]],
    entry: str,
    *,
    max_notes: int,
    past: Sequence[PastNote] = (),
) -> list[dict[str, Any]]:
    """Keep only well-formed notes that quote the writer truthfully.

    A surviving note carries exactly ``quote`` / ``kind`` / ``note``, its quote
    a verbatim span of the entry and its kind from the known vocabulary
    (unknown kinds fall back to ``pattern``). One that points at a past note
    also carries ``past_note`` (:func:`_past_reference`). A note that puts words
    in quotation marks which neither the entry nor a past note holds is
    dropped: it would show the writer something they never wrote as their own.
    """
    sources = [entry, *(note.passage for note in past)]
    cleaned = (_clean_note(note, entry, past, sources) for note in raw_notes)
    return list(islice((note for note in cleaned if note is not None), max_notes))


def _clean_note(
    note: dict[str, Any],
    entry: str,
    past: Sequence[PastNote],
    sources: Sequence[str],
) -> dict[str, Any] | None:
    """Return one published note, or ``None`` when it may not be shown."""
    quote, kind, body = note.get("quote"), note.get("kind"), note.get("note")
    if not isinstance(quote, str) or not isinstance(body, str) or not body.strip():
        return None
    if not _is_verbatim(quote, entry) or _misquotes(body, sources):
        return None
    safe_kind = kind if isinstance(kind, str) and kind in _ALLOWED_KINDS else "pattern"
    kept: dict[str, Any] = {"quote": quote, "kind": safe_kind, "note": body}
    reference = _past_reference(note, past)
    if reference is not None:
        kept["past_note"] = reference
    return kept


def _misquotes(body: str, sources: Sequence[str]) -> bool:
    """Return whether *body* quotes a phrase none of *sources* holds.

    Only a phrase of :data:`_QUOTED_PHRASE_WORDS` words or more counts, so a
    single word in quotation marks for emphasis is left alone. Case is ignored:
    a sentence quoted inside another loses its capital.
    """
    phrases = (
        phrase.strip(" .,;:!?") for phrase in _QUOTED_PHRASE.findall(_plain(body))
    )
    return any(
        len(phrase.split()) >= _QUOTED_PHRASE_WORDS
        and not any(
            _is_verbatim(phrase.casefold(), _plain(source).casefold())
            for source in sources
        )
        for phrase in phrases
    )


def _plain(text: str) -> str:
    """Return *text* with typographic quotation marks and apostrophes made plain."""
    return text.translate(_PLAIN_MARKS)


def _past_reference(
    note: dict[str, Any], past: Sequence[PastNote]
) -> dict[str, str | None] | None:
    """Return the past note *note* points at, or ``None`` when it may not.

    The model names a past note by its number in the prompt and copies the
    words it leans on. The reference is dropped, and the note kept, when the
    number names no note that was sent or the words are not in its passage.

    Args:
        note: One raw model note.
        past: The past notes the prompt carried, in order.

    Returns:
        ``{id, title, written_on, relation, quote}``, or ``None``.
    """
    number, words = note.get("past"), note.get("past_words")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    if not 1 <= number <= len(past) or not isinstance(words, str):
        return None
    source = past[number - 1]
    if not _is_verbatim(_plain(words), _plain(source.passage)):
        return None
    return {
        "id": source.fragment_id,
        "title": source.title,
        "written_on": source.written_on.isoformat(),
        "relation": source.relation.value,
        "quote": words,
    }


class _Prompt(NamedTuple):
    """A prompt under the cap and the voice it was written to carry.

    Attributes:
        text: The prompt.
        voice: ``OWNER`` when the owner's style is in it (#2126).
        kept: How many grounding snippets, from the most relevant, it carries.
    """

    text: str
    voice: ReplyVoice
    kept: int


def _past_line(number: int, note: PastNote) -> str:
    """Render one past note for the prompt: its number, title, day and passage."""
    gloss = _RELATION_GLOSS[note.relation]
    day = note.written_on.isoformat()
    name = "Untitled" if note.title is None else note.title
    return f"[{number}] {name} ({day}, {gloss})\n  {note.passage}"


def _capped_prompt(
    entry: str,
    grounding: list[str],
    *,
    max_notes: int,
    style: ReplyStyle = HIGHER_SELF_STYLE,
) -> _Prompt | None:
    """Return a prompt under the pool's token cap, or ``None`` to refuse.

    The owner's style (#2126) is the second thing given up, after every
    grounding snippet and before the entry: a reflection in the generic Higher
    Self voice is still a reflection, and one that does not read the whole
    entry is not.

    ADR-0016 Decision 1 item 4, vault side, in its exact order: **grounding
    snippets are dropped first**, one at a time from the least relevant end,
    and only an entry that still does not fit is refused. The entry itself is
    never trimmed, so a reflection either reads the whole entry or reads none
    of it.

    Dropping from the tail rather than all at once is not politeness: the
    grounding lines arrive in relevance order, so a single over-long snippet
    costs the reflection one neighbour instead of all of them.

    The cap is enforced here even on a local route. It is the pool's cap, but
    a prompt whose size depends on which provider happens to be configured is
    a prompt whose *answer* does, and a reflection that silently varies with
    deployment is worse than one bound by one rule everywhere.

    Args:
        entry: The entry being reflected on.
        grounding: The grounding snippets, most relevant first.
        max_notes: The caller's requested note count.
        style: The voice to write in.

    Returns:
        The prompt to send, its voice and how much grounding it kept, or
        ``None`` when even the ungrounded Higher Self prompt exceeds the cap.
    """
    styles = (style, HIGHER_SELF_STYLE) if style.block else (style,)
    for candidate in styles:
        prompt = _grounded_within_cap(
            entry,
            grounding,
            max_notes=max_notes,
            style=candidate,
        )
        if prompt is not None:
            return prompt
    return None


def _grounded_within_cap(
    entry: str,
    grounding: list[str],
    *,
    max_notes: int,
    style: ReplyStyle,
) -> _Prompt | None:
    """Drop grounding from the least relevant end until *style*'s prompt fits."""
    snippets = grounding.copy()
    while True:
        prompt = _build_prompt(
            entry,
            snippets,
            max_notes=max_notes,
            style=style,
        )
        if pool_prompt_within_cap(prompt):
            return _Prompt(prompt, style.voice, len(snippets))
        if not snippets:
            return None
        snippets.pop()


def _build_prompt(
    entry: str,
    grounding: list[str],
    *,
    max_notes: int = _DEFAULT_MAX_NOTES,
    style: ReplyStyle = HIGHER_SELF_STYLE,
) -> ShapedPrompt:
    """Compose a concise, output-bounded margin-note prompt.

    With the owner's style (#2126) the Higher Self framing is kept and the
    owner's source-free style block follows it. A placed entry adds the tone
    its position calls for, and past notes add how to point at one. With none
    of the three the prompt is exactly the generic one.
    """
    sources = "\n\n".join(f"- {snippet}" for snippet in grounding) or "(none)"
    kinds = ", ".join(sorted(_ALLOWED_KINDS))
    note_limit = _bounded_note_count(max_notes)
    schema = (
        'Return JSON: {"notes": [{"quote": <verbatim span copied from the ENTRY>, '
        '"kind": <one of: '
        + kinds
        + '>, "note": <one warm sentence of at most 16 words>}]}. '
        f"Return at most {note_limit} notes. Every quote MUST be copied verbatim "
        "from the ENTRY. Keep each note to one warm sentence of at most 16 words. "
        "Prefer one strong note; add another only when essential. Return JSON only: "
        "no analysis, preamble, Markdown fence, or essay."
    )
    owner = style.voice is ReplyVoice.OWNER
    voice = " in the writer's own style, as described below" if owner else ""
    style_block = f"{style.block}\n\n" if style.block else ""
    memory = _PAST_NOTES_ASK if grounding else ""
    return ShapedPrompt(
        CARE_POLICY
        + "\n\n"
        + "You are the writer's own Higher Self leaving warm, second-person margin "
        f"notes on their journal entry{voice}. Mirror their wisdom back; never "
        "advise from above, never diagnose, never console with platitudes. Ground "
        "every note in their own words and the source fragments below.\n\n"
        + style_block
        + memory
        + schema
        + f"\n\nSOURCE FRAGMENTS:\n{sources}\n\nENTRY:\n{entry}",
        _answer_shape(note_limit, len(grounding)),
    )


def _answer_shape(max_notes: int, past_notes: int) -> JSONSchema:
    """Return the shape of an answer of at most *max_notes* notes (#2461).

    Args:
        max_notes: How many notes the prompt asks for at most.
        past_notes: How many past notes it carries. With any, a note may point
            at one, or say ``null`` that it draws on none.

    Returns:
        The answer's schema.
    """
    text: JSONSchema = {"type": "string"}
    keys: dict[str, object] = {
        "quote": text,
        "kind": {"type": "string", "enum": sorted(_ALLOWED_KINDS)},
        "note": text,
    }
    if past_notes:
        numbers = list(range(1, past_notes + 1))
        keys["past"] = nullable({"type": "integer", "enum": numbers})
        keys["past_words"] = nullable(text)
    notes = {"type": "array", "items": object_schema(keys), "maxItems": max_notes}
    return object_schema({"notes": notes})


def _fragment_tier(metadata: dict[str, Any]) -> PrivacyTier:
    """Return a fragment's classified ``privacy_tier``, failing closed to INTIMATE.

    Mirrors :func:`creek.classify.privacy_filter.tier_of`: a recognised value
    (including ``unclassified``) is honoured; anything unrecognised — or a
    missing field — is treated as the most-restrictive tier so an unknown
    classification is never routed to a cloud provider.

    The rule itself lives in :func:`creek_mcp.tier_ceiling.frontmatter_tier`,
    shared with :mod:`creek_mcp.compiled_pages` (#873), which has to rank the
    *contributors* to an eddy or praxis page by the identical reading — a
    second copy that fails closed differently would admit a compiled page built
    from a fragment this tool would refuse to reflect on.
    """
    return frontmatter_tier(metadata)


def _resolve_entry(
    content: str | None,
    entry_ref: str | None,
    vault_path: Path,
    corpus: _ReflectionCorpus | None = None,
) -> tuple[str, PrivacyTier | None]:
    """Return the entry text plus its *classified* tier (``None`` for raw content).

    Raw *content* carries no classification, so its tier is ``None`` and the
    caller falls back to the ceiling. An *entry_ref* is resolved to a fragment
    markdown file under ``01-Fragments``; its body becomes the entry **and its
    persisted ``privacy_tier`` becomes both the admission tier and the routing
    tier** — the caller checks the admission tier against the ceiling via
    :func:`_above_ceiling` (#846) before doing anything else with the text, and
    separately folds it into :func:`_routing_tier` so an admitted INTIMATE
    fragment still routes local. A fragment with the ``privacy_tier`` key
    missing entirely fails closed to INTIMATE (:func:`_fragment_tier`) — but
    that only fires for hand-edited or legacy files, and is refused at
    every ceiling below ``intimate``. A normally pipeline-written,
    not-yet-classified fragment carries an *explicit*
    ``privacy_tier: unclassified`` (the ``Fragment`` model default,
    serialised by every write), which ranks with ``personal`` (#876,
    extended to the MCP ceiling by #961) and is refused by this same
    #846 gate at ``ceiling=open`` — it needs at least ``personal`` to be
    admitted. The distinction between the two cases still matters and is
    now visible at ``ceiling=personal``: there, an explicit
    ``unclassified`` entry is admitted while one with a missing key is
    still refused (routing INTIMATE only, per :func:`_fragment_tier`).
    That ranking is owned by ``creek_mcp.tier_ceiling._TIER_RANK`` and
    matches ``creek.classify.privacy_filter._TIER_RANK``, not this
    fail-closed path. A blank result yields ``("", None)``, which the
    caller turns into a refusal.

    A fragment file that cannot be parsed or even read is skipped, debug-logged,
    and the scan continues (#847) — one hand-edited or half-written file must not
    take down ``entry_ref`` resolution for the whole vault. The skip is
    fail-closed: such a fragment can never be *returned* as an entry either, so
    it is unreadable-by-anyone rather than readable-without-a-tier. Its front
    matter never became usable metadata — the file may not even have been read —
    so its ``privacy_tier`` is unknown and unknowable, and salvaging the id or
    the body out of the raw text would hand an ``open``-ceiling caller content
    nobody can vouch for — walking around the #846 gate rather than through it.
    The skip is also deliberately indistinguishable from not-found (both land on
    the caller's ``"entry_ref not found"`` refusal): a distinct "unreadable"
    reason would confirm to an unadmitted caller that a fragment with that id
    exists, a new existence oracle over the corpus in the one place where the
    tier is unknown.
    """
    if content and content.strip():
        return content, None
    if entry_ref:
        snapshot = corpus if corpus is not None else _load_reflection_corpus(vault_path)
        document = snapshot.entry(entry_ref)
        if document is not None:
            return document.body, _fragment_tier(document.metadata)
    return "", None


def _admit_entry(
    *,
    content: str | None,
    entry_ref: str | None,
    vault_path: Path,
    ceiling: TierCeiling,
    care_guard: Callable[[str], str | None] | None,
    corpus: _ReflectionCorpus | None = None,
) -> tuple[str, PrivacyTier | None] | dict[str, Any]:
    """Resolve the entry and run the three admission gates, in source order.

    The order is load-bearing, and keeping the three gates in one function
    is what keeps it reviewable in one screen: resolve-and-empty-check,
    then the read-side ceiling gate (#846), then the care seam (#753). The
    ceiling gate sits *above* the care seam on purpose -- see the comment
    on it below.

    The audit append deliberately stays in :func:`reflect_tool`, above the
    call to this function, so a refused above-ceiling attempt is still
    recorded and there is still exactly one append per call.

    Args:
        content: The raw entry text, or ``None`` to resolve *entry_ref*.
        entry_ref: A fragment id whose body is the entry, when *content*
            is absent.
        vault_path: Vault root, for fragment resolution.
        ceiling: The caller's declared ceiling.
        care_guard: ``(entry) -> reason | None``; the #753 seam, or
            ``None`` when no guard is wired.

    Returns:
        Either a ``dict``, which **is** the terminal response for the whole
        call and must be returned to the caller verbatim with nothing added
        to it, or the ``(entry, entry_tier)`` pair of an admitted entry.
    """
    entry, entry_tier = _resolve_entry(content, entry_ref, vault_path, corpus)
    if not entry.strip():
        reason = "entry_ref not found" if entry_ref else "no entry content supplied"
        return refusal_response(tool=TOOL_NAME, ceiling=ceiling, reason=reason)

    # The read-side ceiling gate (#846). It sits *above* the care seam on
    # purpose: an ``escalate`` response is a one-bit oracle telling a caller who
    # is not admitted to this fragment that it carries acute-distress markers.
    # Care still runs for every raw-``content`` call and every within-ceiling
    # ``entry_ref`` — only unadmitted reads skip it, and they skip the model too.
    if _above_ceiling(entry_tier, ceiling):
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            # Unlike ``save``'s refusal, this reason does NOT echo the offending
            # tier. There the tier came from the caller's own input, so echoing
            # it tells them nothing new; here it is derived from content the
            # caller is not admitted to, so echoing it would turn the refusal
            # into a tier-classification oracle over the corpus.
            #
            # ACCEPTED RESIDUAL RISK: keeping this reason distinct from
            # "entry_ref not found" is itself a coarse existence-and-rank oracle
            # across repeated probes (refused at ``open`` implies tier >=
            # personal; refused at ``personal`` implies the entry *ranks*
            # intimate -- which includes one whose ``privacy_tier`` is missing
            # or unrecognised and fails closed, not only classified content).
            #
            # *Id unguessability is not a control here.* Both generators are
            # deterministic: :func:`creek.ingest.base.generate_fragment_id`
            # hashes source+timestamp+content, and
            # :func:`creek.ingest.base.generate_child_fragment_id` hashes only
            # ``f"{parent_id}:{level}:{index}"`` over an eight-value
            # :data:`creek.models.FragmentLevel` (five minted today; #1342
            # retired the other three). So from a single admitted
            # parent id a caller enumerates every child id knowing nothing
            # about the content. The id space around known content IS
            # sweepable; only a blind sweep of the full 48-bit space is
            # infeasible.
            #
            # *Probe cost is not a control either*, and here the property is
            # the converse of ``creek.compile``'s: its survey ranks the index
            # the compile engine builds from one non-short-circuiting walk
            # (``AncestorIndex.chain_tiers`` over that walk since #930),
            # whereas :func:`_resolve_entry` above walks a lazy rglob and
            # returns at the match. So an above-ceiling probe is never *more*
            # expensive than a miss, and is cheaper for every fragment but the
            # last one the walk happens to yield.
            #
            # What is left is deliberately weak, and it is the whole of the
            # acceptance. The oracle yields existence and a rank bound, never
            # content. :func:`reflect_tool` appends exactly one audit row per
            # call, unconditionally and outcome-free, so a sweep surfaces only
            # as an elevated rate of ``has_entry_ref`` calls by a named
            # consumer -- it is NOT distinguishable from legitimate
            # ``entry_ref`` traffic, and there is no per-probe outcome to
            # correlate; see the comment on that append. And the distinct
            # not-found reason is what makes a legitimate client's bug
            # debuggable. This residual is confined to the MCP surface: the
            # HTTP application API collapses both reasons into one
            # ``privacy_refused`` and does not carry it
            # (:func:`creek_mcp.httpapi.reflect.reflect_refusal_code`).
            # If the two reasons are ever unified, the scan must be
            # equalised too: the not-found path attempts to parse every
            # fragment file whereas this path early-returns at the match, so
            # the timing difference would preserve the oracle as a side
            # channel.
            reason="entry_ref tier exceeds ceiling",
        )

    if care_guard is not None:
        care_reason = care_guard(entry)
        if care_reason:
            return {
                "status": "escalate",
                "tool": TOOL_NAME,
                "tier_ceiling": ceiling.value,
                "reason": care_reason,
                "care_signal": CARE_SIGNAL,
            }

    return entry, entry_tier


def _ground(
    entry: Entry,
    *,
    vault_path: Path,
    ceiling: TierCeiling,
    llm: Callable[[int], _LLM],
    warmer: IndexWarmer | None,
    retrieve: Callable[[str, Path, PrivacyTierOverride], list[str]] | None,
) -> tuple[_Grounding, Position]:
    """Return the past notes for *entry*'s prompt, and where the entry stands.

    The notes come from :func:`creek_mcp.past_grounding.ground_in_past_notes`:
    at most three of the owner's own, found by frequency, phase, dosage and
    links, each at or below both the ceiling and the entry's own tier. So the
    routing tier, never below either, dominates every passage in the prompt.

    Args:
        entry: The admitted entry.
        vault_path: Vault root.
        ceiling: The caller's declared ceiling.
        llm: Builds this request's model for an output budget; used only to
            place an entry the vault has not classified.
        warmer: The server's background index upkeep, or ``None``.
        retrieve: An injected grounder, which replaces all of the above: its
            lines carry no ids and no notes, and place the entry nowhere.

    Returns:
        The grounding and the position.

    Raises:
        ProviderRateLimitError: When placing the entry was rate limited, which
            the reflection's own call would be too.
        RequestKeyRejectedError: When the writer's key was refused likewise.
    """
    entry_ids = [] if entry.fragment_id is None else [entry.fragment_id]
    if retrieve is not None:
        lines = retrieve(entry.text, vault_path, to_privacy_override(ceiling))
        return _Grounding(lines, [], entry_ids), Position()
    past = ground_in_past_notes(
        entry,
        vault_path,
        ceiling,
        place=lambda text: placed_by_model(text, llm),
        warmer=warmer,
    )
    grounding = _Grounding(
        lines=list(starmap(_past_line, enumerate(past.notes, start=1))),
        line_ids=[[note.fragment_id] for note in past.notes],
        entry_ids=entry_ids if past.entry_id is None else [past.entry_id],
        notes=past.notes,
        ready=past.ready,
    )
    return grounding, past.position


def _dropped_grounding(grounding: _Grounding, prompt: _Prompt) -> int:
    """Return how many snippets the prompt cap dropped, recording any (#1923).

    A reflection grounded in less than it retrieved must not look like one
    grounded in all of it, so the drop is logged for both surfaces, and the MCP
    answer carries the count. Two integers and nothing else: no title, id or
    prompt text.

    Args:
        grounding: What the grounding pass retrieved.
        prompt: The prompt that fitted the cap.

    Returns:
        The number of snippets retrieved but not sent.
    """
    dropped = len(grounding.lines) - prompt.kept
    if dropped:
        logger.info(
            "reflection grounding dropped to fit the prompt cap kept=%d dropped=%d",
            prompt.kept,
            dropped,
        )
    return dropped


def _reflection_response(
    *,
    notes: list[dict[str, Any]],
    essay: str | None,
    related: RelatedCompiled,
    ceiling: TierCeiling,
    tier: PrivacyTier,
    voice: ReplyVoice = ReplyVoice.HIGHER_SELF,
    grounding_dropped: int = 0,
    past_notes_ready: bool = True,
) -> dict[str, Any]:
    """Render the answered-reflection response, omitting what does not qualify.

    Only the ``ok`` / ``empty`` paths render through here. A ``refused`` or
    ``escalate`` response is built by :func:`_admit_entry` (or by the
    provider-unavailable handler) and deliberately carries a *smaller* key
    set -- no ``routed_tier``, ``notes`` or ``essay_grounded`` -- because it
    never reached the model. Routing an escalation through this function
    would invent all three.

    Args:
        notes: The cleaned, verbatim-verified notes; empty means ``empty``.
        essay: The model's free prose, or ``None`` when it offered none.
        related: The admitted compiled structures; empty on every axis when
            nothing qualifies.
        ceiling: The caller's declared ceiling, echoed back.
        tier: The tier the model call was actually routed at.
        voice: Which voice the prompt carried (#2126).
        grounding_dropped: How many retrieved snippets the prompt cap dropped
            (#1923).
        past_notes_ready: Whether the fragment index could answer.

    Returns:
        The ``ok`` / ``empty`` response dict.
    """
    result: dict[str, Any] = {
        "status": "ok" if notes else "empty",
        "tool": TOOL_NAME,
        "tier_ceiling": ceiling.value,
        "routed_tier": tier.value,
        "notes": notes,
        # ``essay`` is free model prose and is NOT verbatim/grounding-checked the
        # way ``notes[].quote`` is — a client must not treat it as grounded.
        "essay_grounded": False,
        "voice": voice.value,
    }
    if essay is not None:
        result["essay"] = essay
    # Every key is OMITTED when nothing qualifies, never present-and-empty: a
    # consumer written before #873 must parse a reflection with no compiled
    # neighbours byte-for-byte as it did before.
    optional: dict[str, Any] = {
        "related_praxis": related.praxis,
        "related_eddies": related.eddies,
        "related_threads": related.threads,
        "grounding_dropped": grounding_dropped,
        "past_notes_unavailable": not past_notes_ready,
    }
    result.update({key: value for key, value in optional.items() if value})
    return result


def _style(
    vault_path: Path, ceiling: TierCeiling, position: Position, *, owner: bool
) -> ReplyStyle:
    """Return the style for this reflection: the owner's, at *position*.

    Imported lazily: the HTTP API must cold-start without importing
    ``creek.author``. With *owner* false nothing is read and the prompt stays
    the generic Higher Self one.
    """
    if not owner:
        return HIGHER_SELF_STYLE
    from creek.author.reply_voice import reply_style

    return reply_style(
        vault_path, override=to_privacy_override(ceiling), position=position
    )


def _corpus_for_entry(
    content: str | None,
    entry_ref: str | None,
    vault_path: Path,
) -> _ReflectionCorpus | None:
    """Load the snapshot only when resolving an entry reference requires it."""
    has_inline_content = bool(content and content.strip())
    if entry_ref is None or has_inline_content:
        return None
    return _load_reflection_corpus(vault_path)


def reflect_tool(
    *,
    vault_path: Path,
    llm_factory: _LLMFactory,
    content: str | None = None,
    entry_ref: str | None = None,
    content_sources: Sequence[str] = (),
    retrieve: Callable[[str, Path, PrivacyTierOverride], list[str]] | None = None,
    related_lookup: (
        Callable[[Sequence[str], Path, TierCeiling], RelatedCompiled] | None
    ) = None,
    care_guard: Callable[[str], str | None] | None = None,
    warmer: IndexWarmer | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
    max_notes: int = _DEFAULT_MAX_NOTES,
    apply_owner_voice: bool = True,
) -> dict[str, Any]:
    """Return anchored Higher-Self margin notes for a single journal entry.

    Args:
        vault_path: Vault root (for retrieval grounding + the audit log).
        llm_factory: Tier-keyed LLM builder; ``llm_factory(tier)`` returns the
            completion callable. The production factory routes INTIMATE local.
        content: The raw entry text. Mutually exclusive-ish with *entry_ref*;
            *content* wins when both are given.
        entry_ref: A fragment id whose body is the entry, when *content* is
            absent.
        content_sources: The source keys (``source.origin_key``) the vault may
            hold *content* under, first match wins. They only inform the choice
            of past notes: the entry is never read beside itself, its saved
            labels place it, and its saved tier caps them. A key that names
            nothing, or an entry above the ceiling, changes nothing.
        retrieve: ``(query, vault, override) -> grounding lines`` source. The
            default grounds in the owner's own past notes (:func:`_ground`). An
            injected callable *replaces* the default outright: it places the
            entry nowhere, carries no fragment ids and so contributes **no**
            seeds to the compiled-layer lookup below, and its lines cannot be
            pointed at by a margin note.
        related_lookup: ``(seed_ids, vault, ceiling) -> RelatedCompiled``
            source for the optional ``related_praxis`` / ``related_eddies``
            fields (#873). Defaults to
            :func:`creek_mcp.compiled_pages.related_compiled`, which admits a
            compiled page only when **every** fragment it was compiled from is
            within *privacy_tier_ceiling*. Injectable so a test can drive the
            projection without a corpus; the admission rule itself is not a
            policy this tool implements.
        care_guard: ``(entry) -> reason | None``; a non-``None`` reason escalates
            to a human and skips the model entirely (#753 seam).
        warmer: The server's background index upkeep. With one, a reflection
            never waits for the fragment index to be built or checked: an
            index that is not ready means no past notes this time, reported as
            ``past_notes_unavailable``. ``None`` builds it here and now, for a
            one-off call with nobody waiting.
        privacy_tier_ceiling: The ceiling; gates admission of the *entry itself*
            when it came from an ``entry_ref`` (see :func:`_above_ceiling`),
            corpus admission for grounding retrieval, and — via
            :func:`_routing_tier` — the local-vs-cloud routing tier.
        consumer: Free-form consumer id for the audit log.
        max_notes: Cap on returned notes.
        apply_owner_voice: Whether the owner's style may shape the notes
            (#2126). ``POST /v1/reflections`` passes ``False`` to a caller
            declaring a minor below
            :data:`~creek_mcp.api.models.VOICE_SINCE_MINOR`, which cannot read
            ``voice``: its prompt stays the generic Higher Self one, byte for
            byte, and the owner's style is not even read. The MCP tool has no
            declared minor and keeps the default, reporting ``voice`` itself.

    Returns:
        ``{status, tool, tier_ceiling, ...}`` — ``ok`` with ``notes`` (+ optional
        ``essay``), ``escalate`` with a ``reason``, or a structured ``refused``
        response for one of: no *entry_ref*/*content* resolves to text
        (``"entry_ref not found"`` — which also covers a fragment whose front
        matter is unparseable or unreadable, see :func:`_resolve_entry` — or
        ``"no entry content supplied"``); the
        *entry_ref*'s classified tier exceeds *privacy_tier_ceiling*
        (``"entry_ref tier exceeds ceiling"``, #846 — see :func:`_above_ceiling`);
        or the LLM provider is unavailable/raises (``"reflection unavailable:
        ..."``). Each ``notes[].quote`` is a verified verbatim span of the entry;
        the optional ``essay`` is free model prose and is **not**
        grounding-checked, flagged by ``essay_grounded: False`` so a client never
        treats it as grounded.

        An ``ok`` / ``empty`` result may additionally carry ``related_praxis``
        (≤3 ``{title, praxis_type, status, excerpt}``), ``related_eddies``
        (≤2 ``{title, description, fragment_count, formed}``) and, since
        #2127, ``related_threads`` (≤2 ``{id, title, status}``) — the compiled
        structures the reflected entry and its grounding belong to (#873). Each
        key is **absent** when nothing qualifies, so the response a
        pre-#873 consumer parses is unchanged whenever the vault has no
        admitted compiled neighbours. Neither is a new read privilege: a
        compiled page is published only when every fragment it was compiled
        from is itself within *privacy_tier_ceiling*, and a page whose
        provenance cannot be enumerated in full is withheld
        (:mod:`creek_mcp.compiled_pages`).

        A note that remembers one of the owner's past notes also carries
        ``past_note``: ``{id, title, written_on, relation, quote}``, its quote
        verified verbatim against the passage that was sent.
        ``past_notes_unavailable: True`` is present when the fragment index
        could not answer, so the reflection went ahead without any.

        ``grounding_dropped`` is present, and positive, when retrieved snippets
        were dropped to fit the prompt cap (#1923). Those neighbours reached
        neither the prompt nor the selection of the ``related_*`` keys. ``/v1``
        does not publish the count; the operator log records it there too.
    """
    # Logged unconditionally, above the ceiling gate in :func:`_admit_entry`, so
    # a refused above-ceiling attempt is still recorded (tool, ceiling, consumer,
    # has_entry_ref, timestamp) — this is the only append for this call; no
    # second append happens on refusal. The probed entry_ref itself and the
    # call's outcome are deliberately NOT logged, so this record cannot
    # answer "did consumer X read fragment F?" in either direction: a
    # probing consumer shows up as an elevated rate of has_entry_ref calls,
    # never as a named target.
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"has_entry_ref": entry_ref is not None},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )

    admitted = _admit_entry(
        content=content,
        entry_ref=entry_ref,
        vault_path=vault_path,
        ceiling=privacy_tier_ceiling,
        care_guard=care_guard,
        corpus=_corpus_for_entry(content, entry_ref, vault_path),
    )
    if isinstance(admitted, dict):
        return admitted
    entry, entry_tier = admitted
    # Before anything is dialled: building the factory probes the provider, and
    # placing the entry calls it. An over-cap entry must be refused with
    # **zero** dials (ADR-0016 T20).
    bare = _capped_prompt(entry, [], max_notes=max_notes)
    if bare is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=PROMPT_TOO_LONG_REASON,
        )

    tier = _routing_tier(privacy_tier_ceiling, entry_tier)
    own_id = None if entry_tier is None else entry_ref

    def llm(max_tokens: int) -> _LLM:
        return llm_factory(tier, max_tokens=max_tokens)

    try:
        grounding, position = _ground(
            Entry(entry, own_id, entry_tier, tuple(content_sources)),
            vault_path=vault_path,
            ceiling=privacy_tier_ceiling,
            llm=llm,
            warmer=warmer,
            retrieve=retrieve,
        )
        style = _style(
            vault_path, privacy_tier_ceiling, position, owner=apply_owner_voice
        )
        prompt = (
            _capped_prompt(
                entry,
                grounding.lines,
                max_notes=max_notes,
                style=style,
            )
            or bare
        )
        dropped = _dropped_grounding(grounding, prompt)
        response_text = llm(_reflection_output_token_budget(max_notes))(prompt.text)
    except PROVIDER_CALL_FAILURES as exc:
        # Type name only — see the module docstring (#2083).
        logger.warning(
            "reflection refused on a provider dial failure: %s", type(exc).__name__
        )
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=_dial_refusal_reason(exc),
        )

    raw_notes, essay = _parse_notes(response_text)
    notes = _clean_notes(
        raw_notes, entry, max_notes=max_notes, past=grounding.notes[: prompt.kept]
    )
    related = _related(
        grounding.seeds(prompt.kept),
        vault_path,
        privacy_tier_ceiling,
        related_lookup,
    )
    return _reflection_response(
        notes=notes,
        essay=essay,
        related=related,
        ceiling=privacy_tier_ceiling,
        tier=tier,
        voice=prompt.voice,
        grounding_dropped=dropped,
        past_notes_ready=grounding.ready,
    )


_SEAM_BUILD_FAILURES: Final[tuple[type[Exception], ...]] = (
    RuntimeError,
    *CONFIG_LOAD_FAILURES,
)
"""What building a reflection's LLM factory or grounding route may raise (#2091).

:data:`creek.config.CONFIG_LOAD_FAILURES` — ``OSError`` for a missing or stale
``CREEK_CONFIG``, ``ValueError`` for a config that fails validation,
``yaml.YAMLError`` for one YAML cannot parse — plus ``RuntimeError`` for a
provider that cannot be built. The config half is the tuple shared with every
other MCP tool and the HTTP adapter (#2096), defined in :mod:`creek.config` so
a tool module never reaches up into :mod:`creek_mcp.httpapi`.
"""


def build_reflect_factory(
    build_factory: Callable[[], _LLMFactory], *, ceiling: TierCeiling
) -> _LLMFactory | dict[str, Any]:
    """Build one reflection's LLM factory, or refuse (#2091).

    The production builder reads the served vault's config, so it can fail on a
    config that cannot load. The MCP tool and ``POST /v1/reflections`` both
    build through here, so the two surfaces refuse that failure one way.

    The refusal reason is ``reflection unavailable: <TypeName>`` for every
    failure — a rate-limit or rejected-key error raised while *building* is not
    relabelled the way :func:`_dial_refusal_reason` labels one raised by the
    dial, so ``/v1``'s wire code for a build failure is unchanged. The failure
    is logged as one WARNING carrying the type name only, for the reason the
    module docstring gives; on ``/v1`` it sits beside, and does not replace,
    the refusal logger's own closed-vocabulary line.

    Args:
        build_factory: Builds the tier-keyed LLM factory.
        ceiling: The call's privacy-tier ceiling, echoed by a refusal.

    Returns:
        The factory, or a structured refusal when the build raised.
    """
    try:
        return build_factory()
    except _SEAM_BUILD_FAILURES as exc:
        # Type name only — see the module docstring (#2083, #2091).
        logger.warning(
            "reflection refused on a seam build failure: %s", type(exc).__name__
        )
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason=f"reflection unavailable: {type(exc).__name__}",
        )


def _dial_refusal_reason(exc: Exception) -> str:
    """Return the published refusal reason for a failed model dial.

    Three outcomes, distinguished because each wants different client
    behaviour and, on ``/v1``, a different wire code:

    - :class:`~creek.classify.llm.providers.ProviderRateLimitError` is a cap,
      not an outage: only waiting clears it (contract 0.19).
    - :class:`~creek.classify.llm.providers.RequestKeyRejectedError` is the
      writer's own key refused by its vendor: nothing but a new key clears it
      (contract 0.28). Both subclass ``RuntimeError``, which is why they are
      tested here first rather than falling through to the generic reason —
      the fall-through once told a writer to retry a key that will never be
      accepted.
    - Anything else covers a missing/unavailable provider,
      ``IntimateRoutingError`` and every ``PoolBoundaryError`` — the router
      raises the first rather than egressing intimate content when no local
      backend exists, and the pool boundary raises the last when its one
      destination refuses, is unreachable, or dies mid-request after
      accepting the connection (#1894) — and every Ollama ``httpx.HTTPError``,
      :class:`~creek.classify.llm.local_boundary.NonLoopbackOllamaError`
      among them (#2083). Its reason carries only the exception's type name,
      never its message.

    Args:
        exc: What the factory or the completion raised.

    Returns:
        :data:`RATE_LIMITED_REASON`, :data:`REQUEST_KEY_REJECTED_REASON`, or
        ``"reflection unavailable: <TypeName>"``.
    """
    if isinstance(exc, ProviderRateLimitError):
        return RATE_LIMITED_REASON
    if isinstance(exc, RequestKeyRejectedError):
        return REQUEST_KEY_REJECTED_REASON
    return f"reflection unavailable: {type(exc).__name__}"


def _related(
    seeds: Sequence[str],
    vault_path: Path,
    ceiling: TierCeiling,
    lookup: Callable[[Sequence[str], Path, TierCeiling], RelatedCompiled] | None,
) -> RelatedCompiled:
    """Look up the compiled layer, degrading to nothing on any failure.

    Runs **after** the model call on purpose, so a refused or unavailable
    provider costs no corpus walk at all, and so a failure here can only ever
    subtract the optional fields — never veto a reflection that was already
    produced. That inversion is the point: this is an enrichment step, and an
    enrichment step that can take down the answer it decorates is worse than
    one that is silently absent.

    The catch is broad for the same reason :func:`_default_retrieve`'s is: the
    lookup walks user-managed vault markdown through several tolerant readers,
    so its residual failure surface is open-ended, and none of it may cross the
    MCP boundary. Only the exception's *type name* is logged — never
    ``str(exc)`` — because a YAML error stringifies with the offending source
    snippet, which would write tier-unknown vault content into an untiered log.

    Args:
        seeds: Fragment ids that select candidate pages; may be empty.
        vault_path: Vault root.
        ceiling: The caller's declared ceiling, enforced inside the lookup.
        lookup: The injected seam, or ``None`` for the production default.

    Returns:
        The bounded, admitted compiled structures, or empty on both axes.
    """
    try:
        if lookup is not None:
            return lookup(seeds, vault_path, ceiling)
        return related_compiled(seeds, vault_path, ceiling)
    except Exception as exc:
        logger.warning(
            "Related compiled layer degraded to none (%s)", type(exc).__name__
        )
        return RelatedCompiled([], [], [])


def related_for_content(
    content: str,
    vault_path: Path,
    ceiling: TierCeiling,
    tier: PrivacyTier,
    *,
    session: GroundingSession | None = None,
    grounding_route: GroundingRoute | None = None,
) -> RelatedCompiled:
    """Return the compiled structures raw entry text touches, at *ceiling* (#2127).

    The letter route's selection, and deliberately the reflection's own: the
    entry is grounded by :func:`_default_retrieve` exactly as an inline
    ``content`` reflection is, and the ids of the fragments it retrieves seed
    :func:`creek_mcp.compiled_pages.related_compiled`. So a letter names the
    same practices, eddies and threads a reflection on the same entry would,
    and none the entry does not touch. Raw text is the caller's own and is not
    a corpus fragment, so it contributes no seed of its own.

    It never raises: grounding and the lookup each degrade to nothing, and a
    route decision that refuses grounding embeds nothing and seeds nothing.

    Args:
        content: The entry text.
        vault_path: Vault root.
        ceiling: The caller's declared ceiling: the retrieval cutoff and the
            admission rule for every candidate page.
        tier: The routing tier, at which a non-local route embeds the query.
        session: The owner's warmed :class:`GroundingSession`, or ``None``.
        grounding_route: The embedding-route decision, or ``None`` for local.

    Returns:
        The bounded, admitted structures; empty on every axis when none
        qualifies.
    """
    decision = _decide_route(grounding_route, tier)
    if not decision.allowed:
        return RelatedCompiled([], [], [])
    grounding = _default_retrieve(
        content,
        vault_path,
        to_privacy_override(ceiling),
        session,
        _load_reflection_corpus(vault_path),
        query_tier=decision.query_tier,
        embedder=decision.embedder,
    )
    return _related(grounding.source_ids, vault_path, ceiling, None)


def _default_retrieve(
    query: str,
    vault_path: Path,
    override: PrivacyTierOverride,
    session: GroundingSession | None = None,
    corpus: _ReflectionCorpus | None = None,
    *,
    query_tier: PrivacyTier | None = None,
    embedder: TextEmbedder | None = None,
) -> _Grounding:
    """Production grounding: the *titles* of the corpus fragments nearest *query*.

    Returns the titles of the top ``author.retrieval_top_k`` (default 5) corpus
    fragments semantically nearest *query*, drawn from ``01-Fragments``,
    ``09-Reference`` and ``11-Other-Authors``. The author retrieval specialist
    is imported lazily so the server still boots when its (heavier) deps are
    unavailable.

    **Titles, not bodies — and that is the decision, not an accident.** Three
    reasons, recorded because "grounding" reads like it ought to mean body text:

    - :func:`_build_prompt` validates every returned ``notes[].quote`` as a
      verbatim span of the *entry*, never of a source, so grounding supplies
      thematic context and is structurally unquotable — titles serve that role.
    - Bodies would mean changing ``creek.author.agents._fragment_claim``, whose
      "one assertion, one short sentence" contract is shared by
      ``GraphSpecialist`` and the Writing Desk's citation and leak-gate
      machinery.
    - :func:`reflect_tool`'s ``retrieve=`` is an injectable seam, so the
      *default* is deliberately the conservative one; a deployment wanting
      richer grounding supplies its own callable.

    **The ceiling invariant.** ``creek.author.agents._load_corpus`` applies
    ``tier_within_override`` — a **hard rank cutoff** — so an above-ceiling
    fragment contributes *nothing*: no title, no body, no id. This is
    explicitly NOT ``filter_fragments_by_tier``'s summarise-the-body path,
    which is the shape #931/#1032 found leaking titles for fragments whose
    bodies policy had already dropped. Verified admitted sets: ``open`` admits
    ``open`` only; ``personal`` admits ``open`` + ``personal`` +
    ``unclassified``; ``intimate`` and ``all`` admit all four.

    **The routing consequence.** The most sensitive tier that can reach the
    prompt is therefore bounded by the ceiling, and :func:`reflect_tool` keys
    the model with :func:`creek_mcp.tier_ceiling.routing_tier`, whose
    ceiling-derived floor is the most sensitive tier that ceiling admits. So
    the routing tier always dominates every retrieved fragment's tier, and
    intimate titles can only be retrieved under a ceiling that already forces
    INTIMATE (local-only) routing. Pinned by
    ``test_title_retrieval_admits_exactly_the_within_ceiling_corpus``.

    **The cost, honestly.** What a *session* bounds, and what it does not.

    With a *session*, the retrieval specialist is built and warmed once per
    server/app and reused, so the sentence-transformer load from disk and the
    embeddings-parquet read are each paid **once per process**, not once per
    call. That load is corpus-size independent and is paid even on a
    two-fragment vault, because ``_load_sentence_transformer`` carries no
    ``lru_cache`` and ``EmbeddingLinker._model`` is a per-instance slot.
    **Measured, so it is not overstated:** re-instantiating the model costs
    ~60 ms once the weights are in the OS page cache (~2 s on the first load in
    a process, ~20 s on a genuinely cold one), against ~13 ms per embed. So on a
    warm host the dominant per-call cost of a cold-parquet reflection is the
    embed pass, not the model load — which is why the cap below matters at least
    as much as the shared lifetime. Live
    embedding of cache misses is bounded per call by
    :data:`_MAX_LIVE_EMBEDS`, so a cold vault no longer embeds its whole
    admitted corpus in one request.

    **Cold once, warm thereafter.** Vectors computed live are retained in a
    session-only map capped at the same :data:`_MAX_LIVE_EMBEDS` bound. The
    second request therefore embeds its query but reuses every unchanged
    fragment vector from the first. Membership is the deterministic id-ordered
    prefix of unfiltered parquet misses, never the first caller's admitted view,
    and cannot advance past the fixed cap. The session lock serialises cold
    gathers, so simultaneous first requests cannot duplicate that work. Rows
    are keyed by fragment id plus the same content hash as the parquet cache,
    replaced in the same call when a fragment changes, and cleared when the
    session switches vaults. This is an
    in-memory optimisation only: ``POST /v1/reflections`` still writes no vault
    state and cannot race ``creek link``. Filling the parquet with
    ``creek link --method embeddings`` remains the way to ground a large vault
    fully rather than against the bounded prefix.

    With a *session*, the route is asked whether it can embed the query before
    any corpus file is read (:meth:`GroundingSession.can_embed`): on the local
    route that loads the model, and one that cannot load reads nothing.

    With no *session* — every ``retrieve=``-injecting test, both read-gate
    probes, and any caller that does not pass one — this is unchanged: a fresh
    ``RetrievalSpecialist`` per call, an unbounded cold-cache pass, model load
    included.

    **One parse per request, not three.** Production builds one request-scoped,
    unfiltered :class:`_ReflectionCorpus`. Entry resolution, tier-filtered
    retrieval, and compiled-page provenance project from that same snapshot, so
    each corpus Markdown file crosses ``frontmatter.load`` at most once. The
    snapshot is intentionally not cached between requests: doing so would hide
    live Obsidian edits. It contains no override-derived view, so the retrieval
    cutoff and compiled-page fail-closed check are still evaluated independently
    for the current caller.

    A known asymmetry: a fragment with **no** ``privacy_tier`` key at all is
    admitted here from ``ceiling=personal`` (the ``Fragment`` model default is
    ``unclassified``), while :func:`_fragment_tier` fails that same file closed
    to INTIMATE as an *entry*. Tracked by #1033.

    **The provenance ride-along (#873).** The same claims already carry the
    fragment ids they were drawn from, and the return type now keeps them
    (:class:`_Grounding`) instead of dropping them on the floor. That is what
    lets ``related_praxis`` / ``related_eddies`` be *selected* from this one
    pass, honouring #873's "no second embedding sweep on the hot path"
    constraint. The ids are a selection signal only — the tier of every
    fragment a compiled page was built from is re-checked in
    :func:`creek_mcp.compiled_pages.related_compiled`, so a widened id set
    cannot widen what is returned.

    Args:
        query: The entry text to retrieve against.
        vault_path: Vault root whose corpus subtrees are searched.
        override: The ceiling-derived admission override, applied as a hard
            cutoff inside the corpus walk.
        session: The owner-scoped :class:`GroundingSession` holding the warmed
            specialist to reuse, or ``None`` to build a cold one for this call
            (the pre-#1034 behaviour, and still the live path for every caller
            that passes none). The session supplies a *lifetime* only: it is
            keyed on the vault and holds nothing override-derived, so *override*
            below is still applied per call, by this call, inside ``gather``.
        corpus: The request-scoped, unfiltered corpus snapshot. Production
            supplies one so entry resolution, retrieval, and compiled-page
            provenance parse each Markdown file at most once.
        query_tier: The reflection's routing tier, at which the query is
            embedded on a non-local route.
        embedder: The non-local embedding route (#1904), or ``None`` for the
            local sentence-transformer.

    Returns:
        Fragment titles, most relevant first, paired with the ids they came
        from — both empty when retrieval fails.
    """
    try:
        if session is not None and not session.can_embed(vault_path, embedder):
            # Ranking needs the query's vector, so a route with no model grounds
            # nothing. Asked first: the parse below grows with the vault, and on
            # a managed Machine's shared core it can outlast the request deadline.
            logger.info("Grounding withheld: no embedding model on this route")
            return _Grounding([], [], [])
        records = corpus.retrieval_records() if corpus is not None else None
        if session is not None:
            bundle = session.gather(
                query,
                vault_path,
                override,
                corpus=records,
                query_tier=query_tier,
                embedder=embedder,
            )
        else:
            from creek.author.agents import RetrievalSpecialist

            if embedder is None:
                # The local call is unchanged from before #1904.
                bundle = RetrievalSpecialist().gather(
                    query, vault_path, override=override
                )
            else:
                bundle = RetrievalSpecialist(embedder=embedder).gather(
                    query, vault_path, override=override, query_tier=query_tier
                )
        return _Grounding(
            lines=[claim.claim for claim in bundle.claims],
            line_ids=[claim.source_fragments.copy() for claim in bundle.claims],
            entry_ids=[],
        )
    except Exception as exc:
        # This log line is the #964 remedy. The attribute this comprehension
        # reads was wrong for the entire life of the feature, so grounding
        # raised on every production call and every reflection was ungrounded —
        # undetected precisely because this swallow was silent. The log is what
        # makes the next such failure findable.
        #
        # The catch stays broad on purpose: ``RetrievalSpecialist.gather``
        # reaches ``load_config``, a full corpus parse and the
        # sentence-transformer model load, so its failure surface is open-ended
        # (ImportError, OSError, yaml errors, pydantic ``ValidationError``,
        # model-load failures) and none of it may cross the MCP boundary.
        #
        # Building and warming the session's specialist happens *inside* this
        # try for exactly that reason: it reaches the same import, the same
        # config load and the same model load, so a session that cannot be
        # built degrades to an ungrounded-but-successful reflection like every
        # other retrieval failure. ``GroundingSession.specialist`` stores
        # nothing when it raises, so the next call retries rather than serving
        # a permanently broken session.
        #
        # Log the exception's *type name only* — never ``str(exc)``,
        # ``exc_info``, or ``logger.exception``, for the reason given at
        # ``_resolve_entry`` above: these are the same user-managed corpus
        # files, and ``yaml.MarkedYAMLError`` stringifies with the offending
        # source snippet, so the message text would write tier-unknown vault
        # content into a log that carries no tier and is not covered by the
        # ceiling.
        #
        # At warning, because the server logs from INFO up: at debug, the line
        # that was to make the next failure findable was never written (#1406).
        logger.warning("Grounding degraded to none (%s)", type(exc).__name__)
        return _Grounding([], [], [])
