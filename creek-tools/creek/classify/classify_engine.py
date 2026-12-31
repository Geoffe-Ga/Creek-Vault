"""Vault-driven classification engine for the ``creek classify`` command.

Loads every fragment from ``<vault>/01-Fragments/``, dispatches to the
configured model classifier, and rewrites each fragment file
in place with the updated frontmatter. Records the chosen ``method``
and ``classified_at`` timestamp on each fragment so that subsequent
``creek classify`` runs can preserve manual decisions and resume
mid-run after a crash.

Resume contract (OPS-001)
-------------------------

``creek classify --method llm`` is **resumable by default**:

1. Each fragment's frontmatter is rewritten the moment the LLM call
   returns, so progress is durable on per-fragment granularity.
2. Re-running the command short-circuits any fragment whose
   ``classification_method`` is already ``llm`` (or ``manual``). Pass
   ``--force`` to re-classify everything from scratch.
3. The set of fragment IDs touched during the current run is appended
   to ``<vault>/00-Creek-Meta/Processing-Log/llm-progress.jsonl`` for
   observability (newline-delimited JSON, one ``{"id": ...}`` object
   per line); this file is informational and **not** the source of
   truth — the per-fragment frontmatter is.

Model-only ``llm`` (issue #2156)
-------------------------------

``--method llm`` is the model's verdict or nothing (epic #2155: "I'd rather
fail than pass on keywords and rules"). Every eligible fragment is sent to
the model; the rule classifier's keyword confidence no longer decides that
the call can be skipped, and the model is handed the fragment as it is on
disk rather than a rules pass's verdict to override. A call that produces
nothing writes no verdict at all: the fragment keeps whatever classification
it had (none, if it had none), is counted on
:attr:`ClassifySummary.llm_call_failed`, and only the free, non-judgment
passes still land on it, through the same narrow writers the resume
short-circuit uses — the privacy tier and the hashtag backfill. A pass whose
classifier cannot run at all refuses with
:class:`LLMProviderUnavailableError`, and before it does it runs that same
tier pass over the files it would have visited, so the privacy
gate never depends on a model being present.

Privacy-tier pass (issue #876)
------------------------------

Every fragment leaves this engine carrying a real
:class:`~creek.models.PrivacyTier`. **Invariant: the classify engine
never persists ``privacy_tier: unclassified``.** The policy lives in
:mod:`creek.classify.privacy_pass`; the engine only decides *when* to
call it:

* **Before the router.** The tier is assigned immediately after the
  fragment is loaded and *before*
  :meth:`TierClassifiers.for_tier` picks a provider. That ordering is
  the security payload: the router reads the fragment's tier to honour
  Intimate-never-cloud (#666 / ADR-0003), so an untiered journal entry
  used to resolve to "not INTIMATE" and get shipped to the configured
  cloud provider on the very run meant to classify it.
* **Above the resume short-circuit.** A fragment already stamped
  ``classification_method: llm`` or ``manual`` still gets a tier
  *without* ``--force``, and is persisted through
  :func:`_write_tier_only`, which touches only ``privacy_tier`` and the
  derived ``voice_proxy_eligible``. This is a deliberate exception to
  the OPS-001 resume contract above: that short-circuit exists to
  protect operator curation and paid LLM tokens, and a deterministic,
  free, local tier assignment threatens neither. (The 35k-fragment demo
  vault is entirely ``llm``-stamped, so gating this behind ``--force``
  would mean re-paying for 35k cloud calls to fix a bug that needs
  zero.)
* **A recorded tier is never touched.** The tier is the owner's to set, so a
  pass fills in a missing one with ``personal`` and leaves every other alone,
  ``--force`` included. Until 2026-12-23 a pass also raised tiers from a word
  list and from the model's reading of the voice; the owner ended that.

The caller's ceiling (issue #1748)
----------------------------------

A caller that declares a ceiling (``creek.classify`` over MCP, ``/v1``) never
has a more private fragment sent off the device for it. A fragment whose
*recorded* tier is above the ceiling, and whose classifier is not local, is
withheld: no model is asked, no verdict or stamp is written, and it is counted
on :attr:`ClassifySummary.withheld_above_ceiling`, so a later pass that may
send it finds it unclassified. A local classifier is still asked, because
nothing leaves the device then. A fragment with no recorded tier goes through:
nobody has marked it, and skipping it would keep it unclassified for no gain.
The CLI, ``creek process``, ``creek sync`` and ``creek fill`` declare no
ceiling, so nothing is withheld from them.

Praxis (issues #877, #2158)
---------------------------

:class:`~creek.models.PraxisPotential` is a judgment, so since #2158 only the
model writes it: the ``praxis`` section of the classification answer, merged
escalate-only by :func:`creek.classify.llm.parsing._apply_praxis`. The keyword
signal table that used to run after every classifier — rules and ``llm``
alike — is gone (epic #2155), and so is the rules pass itself (#2157); a body
full of commitment language is not praxis unless the model says
so. :attr:`ClassifySummary.praxis_marked` compares the fragment as loaded with
the fragment as written, so it counts exactly the model's raises.

The axis is **not** backfilled on the preserved short-circuit:
:func:`_write_tier_only` makes a narrow, auditable promise ("changing ONLY the
privacy-tier fields"), so an ``llm``/``manual``-stamped fragment gains a
praxis verdict only under an explicit ``creek classify --method llm --force``.

A verdict is not yet an entity. After the per-fragment dispatch, still
inside the content-mutation lock, the engine runs
:func:`creek.classify.praxis_writer.write_praxis_pages`, which writes one
``proposed`` ``04-Praxis/`` page per ``explicit`` fragment that has none
(#2122) — before it, :meth:`~creek.vault.writer.VaultWriter.write_praxis`
had no caller and ``04-Praxis/`` never filled.
:attr:`ClassifySummary.praxis_written` counts them.

Tags pass (issue #878)
----------------------

Same shape, one axis over: :attr:`~creek.models.Fragment.tags` had no
real producer either, so 2000/2000 sampled fragments of the operator's
35,330-fragment vault read ``tags: []`` and the Tag Garden read "*No tags
found in vault.*". The policy lives in :mod:`creek.classify.tags_pass`
and there are exactly **two** call sites for it in the whole toolchain:

* :func:`creek.ingest.base.assemble_ingested_fragment`, the universal
  ingest chokepoint, which tags everything arriving from now on; and
* this engine, after the classifier, which is the *backfill* half —
  and the half that matters today, because the operator's vault was
  ingested long before ``tags`` had any producer at all.

There is deliberately **no third call** in
:func:`creek.pipeline.run_pipeline`: tags come from the body, which no
stage between ingest and write mutates. The ingest chokepoint is
therefore strictly earlier and strictly sufficient for the ``creek
process`` path, and a second call there would be pure duplication.

* **Union-merge, never replace.** :func:`~creek.classify.tags_pass.merge`
  keeps every tag already on record and appends what the body yields, so
  a re-classify can never delete a tag an operator hand-wrote in Obsidian
  (or the ``low-priority`` literal
  :mod:`creek.clean.context` appends). That makes the pass idempotent: a
  second run over an unchanged vault reports ``0``.
* **On the preserved short-circuit too, since #1207** — the one place
  this axis parts company with praxis. #878 originally declined the
  exception, which left the operator's vault (35,330 fragments, every one
  of them stamped ``classification_method: llm``) able to gain tags only
  through a paid ``creek classify --method llm --force``, to recover data
  already sitting in the fragment bodies on local disk. Two properties
  make the free pass safe here where a praxis verdict is not: hashtag
  extraction is a lossless mechanical restatement of literal
  author-written syntax rather than a judgment, so re-deriving it cannot
  disagree with operator curation; and the merge is a union, so it cannot
  drop a tag a hand ever wrote. The backfill goes through the **sibling**
  narrow writer :func:`_write_tags_only` — :func:`_write_tier_only`'s
  "changes ONLY the privacy-tier fields" promise is untouched, because a
  writer whose field set is legible from its name survives review of a
  path that rewrites already-curated user vaults, and one that takes its
  scope as an argument does not. ``creek fill`` still surfaces the
  outstanding count, now naming the free command
  (:func:`creek.cli._hint_tags_backfill`).

:attr:`ClassifySummary.tags_extracted` reports how many fragments the run
actually gained a tag on, on both paths.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from itertools import islice
from pathlib import Path  # noqa: TC003  # no issue: runtime dataclass field
from time import monotonic
from typing import TYPE_CHECKING, Final, TypeVar

import frontmatter

from creek._fsio import atomic_rewrite_text
from creek.classify.constants import (
    CLASSIFICATION_METHOD_KEY,
    CLASSIFICATION_PROVIDER_KEY,
    CLASSIFICATION_REASONING_KEY,
    CLASSIFICATION_REASONING_MAX_CHARS,
    CLASSIFIED_AT_KEY,
    CLASSIFY_TRACE_LOG_FILENAME,
    LLM_METHOD,
    MANUAL_METHOD,
)
from creek.classify.join_pass import JoinOutcome, join_short_chats
from creek.classify.llm import LLMClassifier
from creek.classify.llm.pool_boundary import declared_pool_request, pool_wire_tier
from creek.classify.llm.providers import provider_intimate_eligible
from creek.classify.llm.router import NON_INTIMATE_ROUTE, IntimateRoutingError
from creek.classify.pass_scope import (
    PassScope,
    corpus_scope,
    record_completed_pass,
)
from creek.classify.praxis_writer import PraxisWriteSummary, write_praxis_pages
from creek.classify.privacy_filter import tier_of, tier_within_override
from creek.classify.privacy_pass import (
    PRIVACY_TIER_KEY,
    assign_tier,
    needs_tier,
)
from creek.classify.provenance_pass import has_unearned_llm_stamp
from creek.classify.reatomize import (
    ClassificationTree,
    Classifier,
    ReatomizeConfig,
    bubble_up_weighted,
    classify_reatomize,
    without_own_phase,
)
from creek.classify.tags_pass import TAGS_KEY, apply_tags
from creek.classify.turns import CutUnansweredError, turn_finder
from creek.classify.weighted import classify_weighted
from creek.ingest.base import IngestedFragment
from creek.models import Fragment, PraxisPotential, PrivacyTier
from creek.time import now_la
from creek.vault.index import index_fragment_written
from creek.vault.mutations import (
    ContentMutationHold,
    Fingerprint,
    file_fingerprint,
    hold_content_mutation_in_batches,
)
from creek.vault.notes_above import NotesAbove
from creek.vault.reader import (
    FRONTMATTER_LOAD_ERRORS,
    at_tier,
    load_post_or_raise,
    try_load_fragment,
)
from creek.vault.writer import VaultWriter

LLM_PROGRESS_FILENAME = "llm-progress.jsonl"
"""Per-vault progress log filename written under ``00-Creek-Meta/Processing-Log/``.

Newline-delimited JSON (one ``{"id": ...}`` object per line); the
``.jsonl`` suffix signals the format honestly to an operator opening
the file.
"""

_PROCESSING_LOG_SUBDIR = ("00-Creek-Meta", "Processing-Log")
"""Per-vault subdirectory carrying the LLM progress + trace logs."""

_VOICE_PROXY_ELIGIBLE_KEY = "voice_proxy_eligible"
"""Frontmatter key derived from ``privacy_tier`` (BUG-009).

A :func:`~pydantic.computed_field` on :class:`~creek.models.Fragment`, so
it is serialised to disk and would go stale if a tier-only rewrite
(:func:`_write_tier_only`) left it behind.
"""

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Sequence

    from creek._pacing import CpuPacer
    from creek.classify.llm.base import LLMProvider
    from creek.classify.privacy_filter import PrivacyTierOverride
    from creek.config import ClassificationConfig, CreekConfig, LLMConfig

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
"""What :func:`_dispatch_files` hands each worker: a file, or a staged index."""

CLASSIFY_BATCH_SIZE: Final[int] = 25
"""How many fragment files one batch of a pass loads, judges and writes (#2202).

The content lock is held to load a batch and again to write it back, and let
go between the two (while the model judges) and between batches, so a journal
save or an upload waits for at most one batch's file work rather than for the
whole pass. Small enough that a batch's locked work is about a second on a
managed vault; large enough that the per-batch lock round trip is noise.
"""

SAVE_EVERY_SECONDS: Final[float] = 60.0
"""How long finished verdicts may wait to be written (#2543).

A model on the owner's own computer takes about a minute a note. Holding a whole
batch until it was judged meant that a killed run lost 25 minutes of answers.
Calls already running when the time is up are waited for, and saved too.
"""


class LLMProviderUnavailableError(RuntimeError):
    """Raised when ``creek classify --method llm`` cannot reach its provider.

    Surfaced by :func:`run_classify` *before* any fragment is rewritten
    so that:

    1. The CLI can exit non-zero instead of pretending the run
       succeeded with zero work done.
    2. The vault stays clean — no fragments end up stamped with
       ``classification_method: llm`` when the LLM never actually ran.

    The configured provider name is preserved on the exception so the
    CLI message can name it ("anthropic" / "ollama") and point the
    operator at the right environment variable to fix.

    Attributes:
        provider: The configured ``llm.provider`` (e.g. ``"anthropic"``).
    """

    def __init__(self, provider: str, detail: str) -> None:
        """Build the exception with a CLI-ready message.

        Args:
            provider: The configured LLM provider name.
            detail: Provider-specific reason (env var missing, health
                check failed, etc.) — embedded in the message so the
                operator does not have to scroll back through warnings
                to see what went wrong.
        """
        self.provider = provider
        super().__init__(
            f"LLM provider {provider!r} is unavailable: {detail}",
        )


LLM_PROVIDER_UNAVAILABLE_REASON: Final[str] = (
    "LLM provider unavailable for classification"
)
"""What an MCP or ``/v1`` caller is told for :class:`LLMProviderUnavailableError`.

The exception's own message is written for the CLI operator: it names the
configured provider and the environment variable or config key to fix. That is
remediation, not something a remote client may be handed (#2073), so
``creek.classify`` answers this instead, as its refusal ``reason`` (no rules
pass stands in for the model since #2156), and keeps the detail on the
traceback of its operator log record. The CLI still prints the full message. A durable
``/v1`` job that ends on it publishes ``failure_code: "inference_unavailable"``
(#2152), matched by exact equality. It is deliberately unmapped by the
synchronous :func:`creek_mcp.httpapi.pipeline.pipeline_refusal_code`, which no
``llm`` pass reaches, so it fails closed there. It lives beside the
exception, as :data:`creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON`
lives beside its own, so no tool module has to import another (#1772).
"""


class ClassifyOutcome(Enum):
    """Whether the classifier the run asked for produced a verdict (#1356).

    Until #2156 there was a third state, ``RULES_SUFFICED``, for an ``llm``
    run that let the rule classifier's keyword confidence stand in for the
    model. That stand-in is gone, so an ``llm`` fragment is either the
    model's verdict or no verdict at all.

    Attributes:
        CLASSIFIED: The model produced the verdict. (A ``--method rules``
            run was the other producer until #2157 deleted it.)
        LLM_FAILED: ``--method llm`` invoked the provider and the call
            produced nothing (unavailable, retries exhausted, transport error,
            malformed response). No verdict is written: the fragment keeps
            its previous classification and stays eligible for a later
            re-classify, so the corpus is under-classified and the honest
            next step is to run again.
    """

    CLASSIFIED = "classified"
    LLM_FAILED = "llm_failed"


@dataclass(frozen=True)
class ClassifySummary:
    """Counts produced by a single ``creek classify`` run.

    The dataclass is genuinely immutable: ``errors`` is a tuple, not a
    list, so ``frozen=True`` actually prevents mutation. Callers that
    want to mutate the per-run state should work with the private
    :class:`_RunCounts` accumulator instead.

    Attributes:
        total: Number of Creek fragments visited (non-fragment markdown
            files in ``01-Fragments`` are silently skipped and not
            counted here).
        classified: Fragments whose classification this run wrote: the
            model's verdict. A failed model call is never counted
            here (#2156); it is :attr:`llm_call_failed`.
        preserved_manual: Fragments left unchanged because a human
            previously stamped ``classification_method: manual`` and
            ``--force`` was not passed. This counter reflects genuine
            operator curation only; fragments preserved by the OPS-001
            LLM resume path are reported on ``preserved_llm`` so the
            CLI summary can label the two reasons honestly (issue
            #321).
        preserved_llm: Fragments left unchanged because a prior
            ``--method llm`` run already stamped them with
            ``classification_method: llm`` and ``--force`` was not
            passed. Re-running ``--method llm`` after a crash skips
            these so the operator does not re-pay for tokens (OPS-001
            resume contract). Distinct from :attr:`preserved_manual`
            because the user never touched these files.
        llm_call_failed: Fragments for which the LLM **was invoked** and
            produced nothing — provider unreachable, retries exhausted,
            transport error, unparseable response (#744 / #1330) — or whose
            tier's classifier could not serve them. Disjoint from
            :attr:`classified` since #2156: no verdict is written and no
            ``classification_method`` is stamped, so the fragment keeps its
            previous classification and stays eligible for a later
            re-classify. Only its privacy tier and hashtags may still be
            written. Non-zero means the corpus is under-classified and the
            run is worth repeating.
        llm_failure_reason: Why the last of those calls produced nothing.
        errors: Human-readable error messages (one per failure).
        privacy_tiers_assigned: Fragments that carried no privacy tier (or an
            explicit ``unclassified``) and were given one (issue #876).
            This counts the decision, not the bytes: a fragment whose
            subsequent write fails is counted here *and* reported on
            :attr:`errors`.
        praxis_marked: Fragments this run raised to a stronger
            :class:`~creek.models.PraxisPotential` (issue #877). Since
            #2158 only the model's verdict can raise it. The merge is
            escalate-only, so a model agreeing with the verdict on record
            raises nothing.
            Fragments the resume short-circuit preserved are **not**
            counted: they are not given a praxis verdict at all without
            ``--force`` (see the module docstring). Like
            :attr:`privacy_tiers_assigned` this counts the decision, not the
            bytes — a fragment whose write then fails is counted here *and*
            reported on :attr:`errors`.
        tags_extracted: Fragments this run added at least one
            :attr:`~creek.models.Fragment.tags` entry to (issue #878).
            Counts *fragments changed*, not tags written, and only
            genuine additions: re-deriving a hashtag the fragment already
            records is not work the operator needs reported, so the merge
            being a union makes a second run over an unchanged vault
            report ``0``. Fragments the resume short-circuit preserved
            **are** counted since #1207: the free backfill runs on them
            too, through a narrow tags-only write that touches no other
            frontmatter field (see the module docstring). Like
            :attr:`privacy_tiers_assigned` this counts the decision, not
            the bytes — a fragment whose write then fails is counted here
            *and* reported on :attr:`errors`.
        healed_unearned_llm: Fragments this run refused to preserve because
            their ``classification_method: llm`` was written by the pre-#1358
            weighted soft-failure path and no LLM ever ran (issue #1357).
            Counted whether or not ``--force`` was passed, since the
            fabricated ``weighted`` block is cleared either way. Not a subset
            of :attr:`preserved_llm` but its complement: these are exactly the
            fragments that stamp would otherwise have stranded.
        praxis_written: ``04-Praxis/`` pages the post-pass created (#2122) —
            one per ``explicit`` fragment in the vault that had none yet,
            including fragments this run preserved. A second run over an
            unchanged vault reports ``0``; a page that could not be written
            is reported on :attr:`errors` instead.
        split_route: Whether this run sent any fragment to the separate local
            INTIMATE route instead of the configured ``classification`` stage
            (#1921). What was dialled, not what was configured: ``False`` when
            the vault has such a route and no fragment needed it.
        withheld_above_ceiling: Fragments no model was asked about, because
            their recorded tier is above the caller's ceiling and their
            classifier is off the device (#1748). Not a failure and not a
            verdict: each keeps the classification it had. Always ``0`` for a
            caller that declares no ceiling.
        messages_joined: Short chat messages that were joined with others
            before anything was sorted (ADR-0023).
        notes_joined: How many notes they became.
    """

    total: int
    classified: int
    preserved_manual: int
    preserved_llm: int
    errors: tuple[str, ...]
    # Appended last, with defaults, so the positional
    # ``ClassifySummary(0, 0, 0, 0, ())`` construction below stays short.
    privacy_tiers_assigned: int = 0
    praxis_marked: int = 0
    tags_extracted: int = 0
    llm_call_failed: int = 0
    healed_unearned_llm: int = 0
    praxis_written: int = 0
    split_route: bool = False
    withheld_above_ceiling: int = 0
    llm_failure_reason: str = ""
    messages_joined: int = 0
    notes_joined: int = 0


@dataclass
class _RunCounts:
    """Mutable counters threaded through the per-file dispatch.

    Pulled out of :func:`run_classify` so the loop body can update
    counts without inflating that function's cyclomatic complexity.
    """

    total: int = 0
    classified: int = 0
    preserved_manual: int = 0
    preserved_llm: int = 0
    llm_call_failed: int = 0
    privacy_tiers_assigned: int = 0
    praxis_marked: int = 0
    tags_extracted: int = 0
    healed_unearned_llm: int = 0
    withheld_above_ceiling: int = 0
    changed_mid_pass: int = 0
    llm_failure_reason: str = ""
    unreadable: int = 0
    """Files that could not be read; each is also one entry in :attr:`errors`."""
    """Verdicts dropped because their fragment changed or went away while the
    lock was let go (#2202); each is left for the next pass."""
    errors: list[str] = field(default_factory=list)
    praxis_candidates: list[Path] = field(default_factory=list)
    """Files this pass left marked ``explicit`` — the praxis post-pass's input.

    Collected as the loop goes, so the post-pass does not re-read and
    re-parse every fragment's header a second time (incident 2026-11-29, R3:
    that rescan was ~44% of a classify pass's CPU). Only ``explicit`` files
    are kept, never fragment content.
    """


def _note_praxis_candidate(
    md_file: Path, praxis_potential: object, counts: _RunCounts
) -> None:
    """Remember *md_file* for the praxis post-pass when it is ``explicit``.

    Args:
        md_file: The fragment file as it stands on disk after this pass.
        praxis_potential: The ``praxis_potential`` value that file now holds.
        counts: Mutable per-run counters; mutated in place.
    """
    if praxis_potential == PraxisPotential.EXPLICIT.value:
        counts.praxis_candidates.append(md_file)


@dataclass(frozen=True)
class TierClassifiers:
    """Per-tier LLM classifiers for one classify run (#666).

    ``non_intimate`` serves OPEN / PERSONAL / UNCLASSIFIED fragments with the
    configured ``classification`` provider; ``intimate`` serves INTIMATE
    fragments, redirected off any cloud provider to a local one by the
    :class:`~creek.classify.llm.router.ModelRouter` chokepoint (Intimate-never-
    cloud, #647). The two are the **same instance** when the configured
    ``classification`` provider is already local — the backward-compatible case.

    When ``classification`` is cloud and no local ``default`` exists, the Intimate
    route cannot be honoured: ``intimate`` is ``None`` and ``routing_error`` holds
    the :class:`IntimateRoutingError`, **deferred** so it fires only if an actual
    Intimate fragment is reached — a run with no Intimate content stays valid.
    """

    non_intimate: LLMClassifier
    intimate: LLMClassifier | None
    routing_error: IntimateRoutingError | None
    intimate_degrades: bool = False
    """Whether an unavailable INTIMATE classifier degrades rather than refuses.

    ``False`` (the default) keeps the pre-ADR-0015 fail-fast: any unreachable
    classifier refuses the whole run. ``True`` only for a request-scoped run,
    whose OPEN/PERSONAL work is the writer's own provider: there an unavailable
    *local* INTIMATE route leaves those fragments unclassified (counted as
    ``llm_call_failed``) instead of refusing the writer's whole pass. Nothing
    INTIMATE is ever sent to the writer's provider either way.
    """
    ceiling: PrivacyTierOverride | None = None
    """The caller's declared ceiling (#1748), or ``None`` when it has none."""

    def for_tier(
        self, tier: PrivacyTier, *, recorded: bool = True
    ) -> LLMClassifier | None:
        """Return the classifier for *tier* — the local one for INTIMATE.

        Args:
            tier: The fragment's privacy tier.
            recorded: Whether *tier* was on the fragment before this run.
                ``False`` for one the run filled in, which the ceiling does
                not gate (#1748).

        Returns:
            The classifier, or ``None`` when the fragment is withheld: its
            recorded tier is above :attr:`ceiling` and the classifier is off
            the device. Never ``None`` without a ceiling.

        Raises:
            IntimateRoutingError: For an INTIMATE fragment when the config has no
                local backend to route it to (the deferred build-time error).
        """
        if tier is not PrivacyTier.INTIMATE:
            classifier = self.non_intimate
        elif self.intimate is None:
            raise self._deferred_routing_error()
        else:
            classifier = self.intimate
        if recorded and self._withholds(tier, classifier):
            return None
        return classifier

    def _withholds(self, tier: PrivacyTier, classifier: LLMClassifier) -> bool:
        """Whether :attr:`ceiling` keeps *tier* content from *classifier* (#1748).

        "Off the device" is the router's own test,
        :func:`~creek.classify.llm.providers.provider_intimate_eligible`: every
        cloud vendor and the shared inference pool.

        Args:
            tier: The fragment's recorded tier.
            classifier: The classifier that tier routes to.

        Returns:
            ``True`` for a concrete tier above the ceiling bound off the device.
        """
        if self.ceiling is None or tier is PrivacyTier.UNCLASSIFIED:
            return False
        return not tier_within_override(
            tier, self.ceiling
        ) and not provider_intimate_eligible(classifier.config.provider)

    def distinct(self) -> tuple[LLMClassifier, ...]:
        """The unique classifiers to availability-check before iterating.

        Excludes the Intimate classifier when it shares the configured instance
        or is deferred (``None``) — the non-Intimate fail-fast is unchanged from
        the pre-#666 single-provider check.
        """
        if self.intimate is None or self.intimate is self.non_intimate:
            return (self.non_intimate,)
        return (self.non_intimate, self.intimate)

    def split(self) -> bool:
        """Whether this run asked the separate INTIMATE classifier anything (#1921).

        Always ``False`` when both tiers share one classifier. Read after the
        run's workers have finished.
        """
        return any(
            classifier.asked
            for classifier in self.distinct()
            if classifier is not self.non_intimate
        )

    def _deferred_routing_error(self) -> IntimateRoutingError:
        """Return the captured deferred routing error (invariant: set here)."""
        if self.routing_error is None:  # pragma: no cover - defensive invariant
            msg = "Intimate route unavailable but no routing error was captured."
            raise RuntimeError(msg)
        return self.routing_error


@dataclass(frozen=True)
class RequestScopedClassifier:
    """A writer's own provider for one classify run's OPEN/PERSONAL work (ADR-0015).

    Built and admitted by the caller (:mod:`creek_mcp.tools.classify`, on a
    managed vault only), never by the engine, which neither reads keys nor
    decides who may use one. It holds the provider for one run and is never
    persisted.

    Attributes:
        provider: The provider bound to the writer's request-scoped key.
        config: The stage configuration that provider was built from.
        intimate_route_serves: Whether the vault's own local INTIMATE route may
            serve this run. ``False`` marks it unavailable up front, so those
            fragments degrade rather than reaching any provider.
    """

    provider: LLMProvider
    config: LLMConfig
    intimate_route_serves: bool


def build_tier_classifiers(
    config: CreekConfig,
    request_scoped: RequestScopedClassifier | None = None,
    ceiling: PrivacyTierOverride | None = None,
) -> TierClassifiers:
    """Build the per-tier classifiers via the ModelRouter chokepoint (#666).

    Resolves ``classification`` with
    :data:`~creek.classify.llm.router.NON_INTIMATE_ROUTE` for non-Intimate
    fragments (the router requires a tier, #1948) and with
    ``PrivacyTier.INTIMATE`` for Intimate ones, so the Intimate route is
    redirected to a local provider. When both resolve to the same config (a local
    ``classification`` stage), a single classifier instance is shared — identical
    to the pre-#666 behaviour. When no local backend exists, the resulting
    :class:`IntimateRoutingError` is captured and **deferred** (see
    :class:`TierClassifiers`) rather than failing a run that has no Intimate
    content.

    With *request_scoped* (ADR-0015), OPEN/PERSONAL fragments use the writer's
    provider and INTIMATE fragments still resolve through the router exactly as
    before — the one tier gate — so the writer's provider is never handed an
    INTIMATE fragment.

    Args:
        config: The loaded Creek configuration (carrying the model router).
        request_scoped: A writer's request-scoped provider, or ``None``.
        ceiling: The caller's declared ceiling, which
            :meth:`TierClassifiers.for_tier` holds every off-device classifier
            to (#1748), or ``None`` for a caller that has none.

    Returns:
        The :class:`TierClassifiers` for this run.
    """
    if request_scoped is not None:
        return replace(
            _request_scoped_tier_classifiers(config, request_scoped), ceiling=ceiling
        )
    router = config.model_router
    non_intimate = LLMClassifier(
        config=router.resolve("classification", NON_INTIMATE_ROUTE)
    )
    try:
        intimate_cfg = router.resolve("classification", PrivacyTier.INTIMATE)
    except IntimateRoutingError as exc:
        return TierClassifiers(
            non_intimate=non_intimate,
            intimate=None,
            routing_error=exc,
            ceiling=ceiling,
        )
    intimate = (
        non_intimate
        if intimate_cfg == non_intimate.config
        else LLMClassifier(config=intimate_cfg)
    )
    return TierClassifiers(
        non_intimate=non_intimate,
        intimate=intimate,
        routing_error=None,
        ceiling=ceiling,
    )


def _request_scoped_tier_classifiers(
    config: CreekConfig, request_scoped: RequestScopedClassifier
) -> TierClassifiers:
    """Build the per-tier classifiers for a request-scoped run (ADR-0015).

    Args:
        config: The loaded Creek configuration (carrying the model router).
        request_scoped: The writer's provider for OPEN/PERSONAL fragments.

    Returns:
        Classifiers whose INTIMATE route is the router's local one, marked to
        degrade rather than refuse when it cannot serve.
    """
    non_intimate = LLMClassifier(
        config=request_scoped.config, provider=request_scoped.provider
    )
    try:
        intimate_cfg = config.model_router.resolve(
            "classification", PrivacyTier.INTIMATE
        )
    except IntimateRoutingError as exc:
        return TierClassifiers(
            non_intimate=non_intimate,
            intimate=None,
            routing_error=exc,
            intimate_degrades=True,
        )
    intimate = LLMClassifier(
        config=intimate_cfg,
        available=None if request_scoped.intimate_route_serves else False,
    )
    return TierClassifiers(
        non_intimate=non_intimate,
        intimate=intimate,
        routing_error=None,
        intimate_degrades=True,
    )


def run_classify(
    *,
    vault_path: Path,
    config: CreekConfig,
    method: str,
    force: bool,
    request_scoped: RequestScopedClassifier | None = None,
    pacer: CpuPacer | None = None,
    fragment_ids: Collection[str] | None = None,
    ceiling: PrivacyTierOverride | None = None,
) -> ClassifySummary:
    """Classify a vault in batches, each inside the shared mutation boundary.

    The pass holds the content lock to load a batch and to write it, and lets
    go of it for the model calls and between batches (#2202), so a journal
    save or an upload is admitted within one batch rather than refused for the
    whole pass. Journal withdrawal keeps its linearization point per batch:
    a batch re-checks under the lock, before it writes, that every fragment it
    loaded is still there and unchanged, and drops the verdict of any that is
    not; a DELETE that lands between batches is simply not loaded by the next.
    So the pass can never write plaintext back after DELETE reports success.

    Args:
        vault_path: Vault root.
        config: Loaded Creek configuration.
        method: ``"llm"``, the only classifier (#2157). Anything else is
            refused with :class:`ValueError`; the keyword ``rules`` method
            was deleted.
        force: Whether to overwrite preserved classifications.
        request_scoped: A writer's request-scoped provider for OPEN/PERSONAL
            fragments (ADR-0015), or ``None`` for the configured routing.
        pacer: Consulted after every fragment to hold the pass to a CPU duty
            cycle, or ``None`` to run unpaced (see :mod:`creek._pacing`).
        fragment_ids: Classify only these fragments, or ``None`` for every
            fragment under ``01-Fragments`` (#2182). Each id is looked up
            through the vault's id index *inside* the content lock, so the
            rest of the corpus is never listed or parsed, and an id a
            withdrawal removed first is simply absent.
        ceiling: The caller's declared ceiling: a fragment recorded above it is
            withheld from an off-device classifier (#1748). ``None`` for a
            caller that has none, as every CLI command.

    Returns:
        A :class:`ClassifySummary` reporting per-method counts.

    Raises:
        creek.vault.mutations.ContentMutationBusyError: When another content
            mutation held the shared boundary past its bounded wait, so the
            pass never started (#2087). A
            :class:`~creek._fslock.VaultLockTimeoutError` raised *under* the
            hold — by a lock taken while working — propagates as itself.
        LLMProviderUnavailableError: When the requested provider is
            unavailable.
        ValueError: When *method* is not ``"llm"``; raised before the
            content lock is taken.
    """
    if method != LLM_METHOD:
        msg = f"unknown classify method {method!r}; only {LLM_METHOD!r} exists"
        raise ValueError(msg)
    with hold_content_mutation_in_batches(vault_path) as hold:
        return _run_classify_with_content_lock_held(
            vault_path=vault_path,
            config=config,
            method=method,
            force=force,
            request_scoped=request_scoped,
            pacer=pacer,
            fragment_ids=fragment_ids,
            ceiling=ceiling,
            hold=hold,
        )


def _pass_scope(
    vault_path: Path, fragment_ids: Collection[str] | None, *, widen: bool
) -> PassScope:
    """Return the fragment files one pass visits, sorted.

    For a whole-corpus pass (*fragment_ids* ``None``), what the sidecar index
    reports as unclassified or changed since the last completed pass, or every
    fragment when *widen* (:func:`~creek.classify.pass_scope.corpus_scope`,
    #2201). Otherwise each id's live file through
    :meth:`VaultWriter.find_fragment`, which reads the per-directory id index
    rather than parsing fragments, so a scoped pass over a large corpus opens
    only what it names (#2182). An id with no live file is dropped.

    Args:
        vault_path: Vault root.
        fragment_ids: The ids to visit, or ``None`` for all.
        widen: ``force``: a whole-corpus pass visits every
            fragment.

    Returns:
        The pass's scope: the distinct files to classify, in path order.
    """
    if fragment_ids is None:
        return corpus_scope(vault_path, widen=widen)
    writer = VaultWriter(vault_path=vault_path)
    found = (writer.find_fragment(fragment_id) for fragment_id in set(fragment_ids))
    return PassScope(files=sorted({path for path in found if path is not None}))


def _run_classify_with_content_lock_held(
    *,
    vault_path: Path,
    config: CreekConfig,
    method: str,
    force: bool,
    request_scoped: RequestScopedClassifier | None = None,
    pacer: CpuPacer | None = None,
    fragment_ids: Collection[str] | None = None,
    ceiling: PrivacyTierOverride | None = None,
    hold: ContentMutationHold,
) -> ClassifySummary:
    """Implement :func:`run_classify`, entered with its content lock held.

    The files are listed under the lock; each batch is then loaded and written
    under it and judged with it let go (#2202).

    Args:
        vault_path: Vault root.
        config: Loaded Creek configuration.
        method: ``"llm"``; :func:`run_classify` refused anything else.
        force: When ``True``, overwrite ``classification_method:
            manual`` decisions.
        request_scoped: See :func:`run_classify`.
        pacer: See :func:`run_classify`.
        fragment_ids: See :func:`run_classify`.
        ceiling: See :func:`run_classify`.
        hold: The pass's content-lock hold, taken.

    Returns:
        A :class:`ClassifySummary` reporting per-method counts.

    Raises:
        LLMProviderUnavailableError: When the
            configured provider fails its availability check. Raised
            *before* any fragment is processed so the vault is not
            polluted with bogus ``classification_method: llm`` stamps
            when the LLM never ran.
    """
    fragments_root = vault_path / "01-Fragments"
    if not fragments_root.exists():
        return ClassifySummary(0, 0, 0, 0, ())

    # Per-stage + per-tier routing (#646/#666): non-Intimate fragments use the
    # configured ``classification`` provider; Intimate fragments are redirected
    # to a local provider by the ModelRouter chokepoint (Intimate-never-cloud,
    # #647). Resolving here also fails the run loudly (IntimateRoutingError) when
    # classification is cloud and no local default exists to route Intimate to.
    tier_classifiers = build_tier_classifiers(config, request_scoped, ceiling)
    scope = _pass_scope(vault_path, fragment_ids, widen=force)
    files = scope.files
    _require_classifiers(tier_classifiers, files, pacer=pacer, hold=hold)
    joined = JoinOutcome()
    if fragment_ids is None and config.classification.join_short_chats:
        joined = _join_chats(vault_path, pacer=pacer, hold=hold)
        files = sorted((set(files) - joined.gone) | joined.added)
    counts = _RunCounts(
        total=scope.settled_llm + scope.settled_manual,
        preserved_llm=scope.settled_llm,
        preserved_manual=scope.settled_manual,
    )
    counts.errors.extend(joined.errors)
    progress_dir = vault_path.joinpath(*_PROCESSING_LOG_SUBDIR)
    # Create the directory once, not per fragment — a 10k-fragment
    # vault would otherwise issue 10k redundant ``mkdir`` syscalls
    # in ``_record_llm_progress``.
    progress_dir.mkdir(parents=True, exist_ok=True)
    progress_path: Path | None = progress_dir / LLM_PROGRESS_FILENAME
    trace_log_path: Path | None = progress_dir / CLASSIFY_TRACE_LOG_FILENAME

    # The vault writer is only needed when re-atomization is enabled —
    # building it eagerly avoids per-fragment construction cost and
    # surfaces a missing ``01-Fragments`` once, here, rather than
    # mid-loop.
    reatomize_enabled = config.classification.reatomize
    vault_writer: VaultWriter | None = (
        VaultWriter(vault_path=vault_path) if reatomize_enabled else None
    )

    # Concurrency (#764/#783): the per-fragment LLM call is network-bound, so
    # running files through a thread pool lets the calls overlap — previously
    # this loop was serial and ``max_concurrent`` had no effect. Each distinct
    # provider gets its OWN bounded semaphore sized by its own stage's
    # ``max_concurrent``: INTIMATE fragments route to a local provider (#666),
    # which must not inherit the cloud stage's width (#783). The outer pool is
    # sized as the SUM of the distinct providers' widths so both tiers can
    # saturate their own cap at the same time without oversubscribing either.
    # Re-atomization shares one writer, so it stays serial (workers forced to 1).
    throttle, workers = _build_classify_throttle(tier_classifiers)
    if vault_writer is not None:
        workers = 1

    context = _PassContext(
        method=method,
        force=force,
        tier_classifiers=tier_classifiers,
        classification_config=config.classification,
        counts=counts,
        progress_path=progress_path,
        trace_log_path=trace_log_path,
        vault_writer=vault_writer,
        throttle=throttle,
        notes_above=NotesAbove(vault_path),
    )
    _classify_in_batches(files, context, hold=hold, pacer=pacer, workers=workers)
    if counts.changed_mid_pass:
        logger.info(
            "%d fragment(s) changed or were withdrawn while their batch was "
            "with the model; left for the next pass",
            counts.changed_mid_pass,
        )
    # Post-pass (#2122), in batches under the content lock: materialise a
    # 04-Praxis page for every explicit fragment lacking one. Vault-wide rather
    # than per-classified-fragment, so a vault whose fragments the resume
    # short-circuit preserved still backfills. Re-atomization writes child
    # fragments the loop never saw, so only that opt-in run still rescans the
    # corpus for candidates.
    praxis = _write_praxis_in_batches(
        vault_path,
        candidates=None if vault_writer is not None else counts.praxis_candidates,
        hold=hold,
    )
    counts.errors.extend(praxis.errors)
    _settle(vault_path, scope, counts)

    return ClassifySummary(
        total=counts.total,
        classified=counts.classified,
        preserved_manual=counts.preserved_manual,
        preserved_llm=counts.preserved_llm,
        # Snapshot-by-tuple so the frozen dataclass is genuinely
        # immutable: the caller can't accidentally append to the
        # underlying list and reach into completed-run state.
        errors=tuple(counts.errors),
        privacy_tiers_assigned=counts.privacy_tiers_assigned,
        praxis_marked=counts.praxis_marked,
        tags_extracted=counts.tags_extracted,
        llm_call_failed=counts.llm_call_failed,
        llm_failure_reason=counts.llm_failure_reason,
        healed_unearned_llm=counts.healed_unearned_llm,
        praxis_written=praxis.written,
        split_route=tier_classifiers.split(),
        withheld_above_ceiling=counts.withheld_above_ceiling,
        messages_joined=joined.messages,
        notes_joined=joined.notes,
    )


def _join_chats(
    vault_path: Path, *, pacer: CpuPacer | None, hold: ContentMutationHold
) -> JoinOutcome:
    """Join the vault's short chat messages, letting the lock go between batches.

    Args:
        vault_path: Vault root.
        pacer: The run's pacer, or ``None``.
        hold: The pass's content-lock hold, held on entry and on return.

    Returns:
        What was joined.
    """

    def let_go(files: int) -> None:
        with hold.released():
            _pace(pacer, files)

    return join_short_chats(vault_path, between_batches=let_go)


def _settle(vault_path: Path, scope: PassScope, counts: _RunCounts) -> None:
    """Record a completed whole-corpus pass's watermark, unless a write failed.

    An unreadable file is no reason to hold the watermark back: the next pass
    opens it again whatever the watermark says. A failed write is: the file
    it was meant for is unchanged, and only the old watermark re-opens it.

    Args:
        vault_path: Vault root.
        scope: The pass's scope.
        counts: The pass's counters, praxis errors included.
    """
    if scope.whole_corpus and len(counts.errors) == counts.unreadable:
        record_completed_pass(vault_path, scope)


def _build_classify_throttle(
    tier_classifiers: TierClassifiers,
) -> tuple[dict[int, threading.BoundedSemaphore], int]:
    """Size the classify pool and build per-provider concurrency permits (#783).

    Each distinct classifier (non-Intimate vs the local Intimate route, #666)
    gets its own :class:`threading.BoundedSemaphore` sized by that classifier's
    ``max_concurrent``, keyed by ``id(classifier)`` so a fragment's resolved
    classifier maps to its own permit. The pool width is the **sum** of the
    distinct widths, so both tiers can run at their own cap simultaneously
    without either oversubscribing its provider. When ``distinct()`` returns a
    single classifier — the shared-instance / single-provider case — this
    collapses to exactly the pre-#783 single-stage width (no regression).

    Note that the pool width sums **all** distinct classifiers' ``max_concurrent``
    up front, even when a run contains fragments for only one tier (e.g. an
    all-OPEN vault with a configured-but-unused local Intimate route still gets
    ``cloud_width + local_width`` threads). Those extra threads sit idle rather
    than oversubscribe any provider — harmless, but worth knowing if the
    thread count ever surprises someone profiling (#799).

    Args:
        tier_classifiers: The per-tier classifier set.

    Returns:
        ``(throttle, workers)``: the ``id(classifier) -> semaphore`` map and the
        summed pool width.
    """
    throttle: dict[int, threading.BoundedSemaphore] = {}
    workers = 0
    for classifier in tier_classifiers.distinct():
        width = classifier.config.concurrency
        throttle[id(classifier)] = threading.BoundedSemaphore(width)
        workers += width
    return throttle, workers


@contextmanager
def _classify_permit(
    throttle: dict[int, threading.BoundedSemaphore],
    llm: LLMClassifier | None,
) -> Iterator[None]:
    """Hold the resolved classifier's concurrency permit for the classify call.

    Wraps only the leaf ``_classify_one`` call (#783): the permit is acquired
    OUTSIDE the shared ``lock`` — exactly where the expensive provider call
    already runs unlocked (#764) — and released on the way out, including on
    exception. When there is no matching semaphore (``llm`` is ``None``, or a
    provider with no registered permit) this yields without throttling.

    Args:
        throttle: The ``id(classifier) -> semaphore`` map from
            :func:`_build_classify_throttle`.
        llm: The classifier resolved for this fragment's tier, or ``None``.

    Yields:
        ``None`` while the permit (if any) is held.
    """
    semaphore = throttle.get(id(llm)) if llm is not None else None
    if semaphore is None:
        yield
        return
    with semaphore:
        yield


def _record_if_preserved(
    raw: dict[str, object],
    counts: _RunCounts,
) -> bool:
    """Update *counts* in place when *raw* names a preserved prior method.

    Returns ``True`` (caller should short-circuit) when the fragment's
    existing ``classification_method`` is either ``manual`` (operator
    curation) or ``llm`` (paid LLM call from a prior OPS-001 resume
    point). The two reasons are tallied separately so the CLI summary
    can label them distinctly (issue #321) rather than blaming the
    operator for state actually left behind by automation.

    Args:
        raw: Frontmatter dict for the fragment under consideration.
        counts: Mutable per-run counters; mutated in place when the
            fragment is preserved.

    Returns:
        ``True`` when the fragment is preserved (caller must not
        re-classify it); ``False`` when classification should proceed.
    """
    existing_method = raw.get(CLASSIFICATION_METHOD_KEY)
    if existing_method == MANUAL_METHOD:
        counts.preserved_manual += 1
        return True
    if existing_method == LLM_METHOD:
        counts.preserved_llm += 1
        return True
    return False


def _resolve_resume(
    fragment: Fragment,
    raw: dict[str, object],
    counts: _RunCounts,
    *,
    force: bool,
) -> tuple[Fragment, bool]:
    """Decide whether the resume short-circuit owns this fragment (#1357).

    The unearned-stamp check comes *first* and is not conditioned on
    ``force``: an ``llm`` stamp the pre-#1358 weighted soft-failure path
    wrote is not a resume point, it is a lie, and honouring it is what
    strands the fragment permanently — no ordinary run ever revisits a
    fragment :func:`_record_if_preserved` skipped. Refusing it here is what
    lets a plain ``creek classify --method llm`` heal the vault without
    ``--force``, which would re-pay for every already-good fragment.

    The fabricated all-zero ``weighted`` block is dropped here rather than
    left for the classifier to overwrite, because the classifier may not get
    the chance: if the provider is still down no verdict is written, and
    carrying the block across would trade the false claim "an
    LLM classified this" for the equally false "a weighted detection ran".

    Args:
        fragment: The fragment as loaded (already tiered by the caller).
        raw: Its frontmatter dict, carrying the provenance keys.
        counts: Mutable per-run counters; mutated in place.
        force: Whether this run re-derives settled classifications.

    Returns:
        ``(fragment, preserved)``. *preserved* is ``True`` when the caller
        must short-circuit; the returned fragment has the fabricated profile
        cleared when an unearned stamp was found.
    """
    if has_unearned_llm_stamp(fragment, raw):
        counts.healed_unearned_llm += 1
        return fragment.model_copy(update={"weighted": None}), False
    return fragment, not force and _record_if_preserved(raw, counts)


def _record_praxis(
    before: PraxisPotential,
    fragment: Fragment,
    counts: _RunCounts,
) -> None:
    """Tally a fragment whose praxis verdict this run raised (issue #877).

    Kept as its own function so the ``if`` lives here rather than in
    :func:`_commit_verdict`, whose cyclomatic complexity is already at its
    working ceiling. Comparing before/after is safe precisely because the
    model's verdict merges through :func:`~creek.classify.praxis_pass.escalate`:
    the values can only ever differ upwards, so this counts real work and
    never churn.

    Args:
        before: The verdict the fragment carried as loaded, before the model.
        fragment: The fragment after classification.
        counts: Mutable per-run counters; mutated in place.
    """
    if fragment.praxis_potential != before:
        counts.praxis_marked += 1


def _record_tags(
    before: list[str],
    fragment: Fragment,
    counts: _RunCounts,
) -> None:
    """Tally a fragment this run added a tag to (issue #878).

    Kept as its own function for the same reason as :func:`_record_praxis`
    — :func:`_commit_verdict`'s cyclomatic complexity is already at its
    working ceiling and does not need another ``if``. Comparing
    before/after is safe precisely because
    :func:`~creek.classify.tags_pass.apply_tags` merges as a union that
    never loses a tag: the list can only grow, or be re-canonicalised in
    place — which can shorten it, when two spellings of one tag collapse
    to the single tag they always named — so any difference is real work
    and never churn.

    Args:
        before: The tags the fragment carried before the pass.
        fragment: The fragment after the pass.
        counts: Mutable per-run counters; mutated in place.
    """
    if fragment.tags != before:
        counts.tags_extracted += 1


def _assert_classifiers_available(tier_classifiers: TierClassifiers) -> None:
    """Raise if any per-tier classifier's provider is unreachable (#666).

    Refuses to iterate when a provider is unreachable so the vault is never
    stamped with ``classification_method: llm`` for fragments the LLM never saw.
    The orchestrator already logged the provider-specific reason (missing key,
    missing consent, Ollama down) as a WARNING; this surfaces the remediation
    hint instead of burying it in stderr.

    Args:
        tier_classifiers: The per-tier classifier set.

    Raises:
        LLMProviderUnavailableError: When a configured provider is unavailable.
    """
    for classifier in tier_classifiers.distinct():
        # ``.available`` is read for every classifier — it is also the serial
        # pre-warm the concurrent pass relies on — before deciding whether an
        # unavailable one refuses the run.
        if not classifier.available and not _degrades(tier_classifiers, classifier):
            raise LLMProviderUnavailableError(
                provider=classifier.config.provider,
                detail=_describe_llm_unavailability(classifier.config.provider),
            )


def _require_classifiers(
    tier_classifiers: TierClassifiers,
    files: list[Path],
    *,
    pacer: CpuPacer | None,
    hold: ContentMutationHold,
) -> None:
    """Refuse a pass no classifier can run, after running the privacy gate (#2156).

    The refusal is :func:`_assert_classifiers_available`'s, unchanged. What
    this adds is the tier pass over *files* before it propagates: the tier is
    not a model judgment, so it must not wait for a model, and without this an
    untiered fragment would sit at ``unclassified`` for as long as the vault has
    none. Nothing else is written: no verdict, no stamp.

    Args:
        tier_classifiers: The run's classifiers.
        files: The fragment files the pass would have visited.
        pacer: The run's CPU pacer, or ``None``.
        hold: The pass's content-lock hold, let go while the pacer is
            consulted (#2337).

    Raises:
        LLMProviderUnavailableError: When a configured provider is unavailable.
    """
    try:
        _assert_classifiers_available(tier_classifiers)
    except LLMProviderUnavailableError:
        _tier_files(files, pacer=pacer, hold=hold)
        raise


def tier_without_classifying(
    *,
    vault_path: Path,
    force: bool,
    pacer: CpuPacer | None = None,
    fragment_ids: Collection[str] | None = None,
) -> None:
    """Run only the privacy-tier pass, under the content lock (#2156).

    For a caller that refuses an ``llm`` pass before :func:`run_classify` can
    — :mod:`creek_mcp.tools.classify`'s model-pin check — so its refusal keeps
    the privacy gate running exactly as the engine's own refusal does. Writes
    nothing but tiers, through the resume short-circuit's narrow writer.

    Args:
        vault_path: Vault root.
        force: The refused pass's ``force``: visit every fragment.
        pacer: Consulted after every file, or ``None``.
        fragment_ids: The refused pass's scope, or ``None`` for every fragment.

    Raises:
        creek.vault.mutations.ContentMutationBusyError: When another content
            mutation held the shared boundary past its bounded wait.
    """
    fragments_root = vault_path / "01-Fragments"
    with hold_content_mutation_in_batches(vault_path) as hold:
        if not fragments_root.exists():
            return
        scope = _pass_scope(vault_path, fragment_ids, widen=force)
        _tier_files(scope.files, pacer=pacer, hold=hold)


def _tier_files(
    files: list[Path],
    *,
    pacer: CpuPacer | None,
    hold: ContentMutationHold,
) -> None:
    """Apply :func:`_tier_only` to every file in *files*, serially and paced.

    Each file is one read-modify-write under the lock, and the pacer is
    consulted between files with the lock let go (#2337): a paced sleep never
    refuses an upload ``busy``, and no read outlives a release.

    Args:
        files: The fragment files.
        pacer: Consulted after every file, or ``None``.
        hold: The pass's content-lock hold.
    """
    counts = _RunCounts()
    tier_one = partial(_tier_only, counts=counts)
    _dispatch_files(files, _paced(tier_one, pacer, hold=hold), workers=1)
    if counts.errors:
        # A count only: each entry names a vault path.
        logger.warning(
            "classify refusal's tier pass failed on %d fragment(s)",
            len(counts.errors),
        )


def _tier_only(
    md_file: Path,
    *,
    counts: _RunCounts,
) -> None:
    """Persist the tier :func:`_prepare_fragment` would assign, and nothing else.

    The same decision, through the same narrow :func:`_persist_tier_only`
    writer the resume short-circuit uses, so a refused pass and a completed
    one can never tier a fragment differently. A file whose tier this would
    not change is not rewritten.

    Args:
        md_file: The fragment file.
        counts: Mutable counters; read failures and write failures land on
            :attr:`_RunCounts.errors`.
    """
    record = _load_classifiable_fragment(md_file=md_file, counts=counts)
    if record is None:
        return
    fragment, body, raw = record
    tiered = assign_tier(fragment, raw)
    if tiered.privacy_tier == fragment.privacy_tier:
        return
    _persist_tier_only(
        md_file=md_file, fragment=tiered, body=body, raw=raw, counts=counts
    )


def _degrades(tier_classifiers: TierClassifiers, classifier: LLMClassifier) -> bool:
    """Return whether *classifier* being unavailable degrades instead of refusing.

    Args:
        tier_classifiers: The run's classifier set.
        classifier: One of its distinct classifiers.

    Returns:
        ``True`` only for the INTIMATE classifier of a request-scoped run.
    """
    return (
        tier_classifiers.intimate_degrades and classifier is tier_classifiers.intimate
    )


@dataclass(frozen=True)
class _PassContext:
    """What every batch of one classify pass shares (#2202).

    Attributes:
        method: ``"llm"``.
        force: Whether to overwrite settled classifications.
        tier_classifiers: Per-tier classifiers (#666).
        classification_config: The FEAT-023-aware classification config.
        counts: Mutable per-run counters; only ever mutated with the content
            lock held, by the one thread that runs the batches.
        progress_path: The LLM-progress checkpoint file (OPS-001), or ``None``.
        trace_log_path: The FEAT-017 reasoning trace log, or ``None``.
        vault_writer: The re-atomization writer, or ``None``.
        throttle: Per-provider concurrency permits (#783).
        notes_above: Says how private the note is that a part was split from.
    """

    method: str
    force: bool
    tier_classifiers: TierClassifiers
    classification_config: ClassificationConfig
    counts: _RunCounts
    progress_path: Path | None
    trace_log_path: Path | None
    vault_writer: VaultWriter | None
    throttle: dict[int, threading.BoundedSemaphore]
    notes_above: NotesAbove


@dataclass(frozen=True)
class _Staged:
    """A fragment loaded under the lock and waiting for the model (#2202).

    Attributes:
        md_file: Its file.
        prepared: The loaded, tiered fragment and its classifier.
        fingerprint: :func:`~creek.vault.mutations.file_fingerprint` of the
            file as loaded, which it must still match when the verdict is
            written.
        parts: The parts below it that the vault holds.
        named: Those that it names itself.
    """

    md_file: Path
    prepared: _PreparedFragment
    fingerprint: Fingerprint | None
    parts: frozenset[str] = frozenset()
    named: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Verdict:
    """What the model made of one staged fragment, not yet written (#2202).

    Attributes:
        staged: The fragment as loaded.
        new_fragment: The classified and tagged fragment.
        outcome: How the model call went.
        reasoning: The routed reasoning trace.
        tags_before: The fragment's tags before the hashtag merge.
        tree: The fragment and its parts, when it is to be split.
        parts_by: The provider that sorted the parts.
        uncut: The fragment as it is written when the parts can't be.
    """

    staged: _Staged
    new_fragment: Fragment
    outcome: ClassifyOutcome
    reasoning: str
    tags_before: list[str]
    tree: ClassificationTree | None = None
    parts_by: str = ""
    uncut: Fragment | None = None


def _paced(
    process_one: Callable[[Path], None],
    pacer: CpuPacer | None,
    *,
    hold: ContentMutationHold,
) -> Callable[[Path], None]:
    """Return *process_one*, consulting *pacer* after every file when given.

    Args:
        process_one: Callback handling one file, with the lock held.
        pacer: The run's pacer, or ``None``.
        hold: The pass's content-lock hold, let go while the pacer is
            consulted (#2337).

    Returns:
        *process_one* itself when there is no pacer.
    """
    if pacer is None:
        return process_one

    def _process_then_pace(md_file: Path) -> None:
        process_one(md_file)
        with hold.released():
            pacer.pace()

    return _process_then_pace


def _pace(pacer: CpuPacer | None, files: int) -> None:
    """Consult *pacer* once per file of the batch just done, when there is one.

    Args:
        pacer: The run's pacer, or ``None``.
        files: How many files the batch covered.
    """
    if pacer is None:
        return
    for _ in range(files):
        pacer.pace()


def _classify_in_batches(
    files: list[Path],
    context: _PassContext,
    *,
    hold: ContentMutationHold,
    pacer: CpuPacer | None,
    workers: int,
) -> None:
    """Classify *files* :data:`CLASSIFY_BATCH_SIZE` at a time (#2202).

    Entered and left with the content lock held. After every batch the lock
    is let go (while the pacer is consulted for each file the model did not
    judge; a judged file is paced on its worker thread, as before #2202), and
    taken back deferring to any writer that queued meanwhile, so a writer
    waits for at most one batch.

    Args:
        files: The files the pass visits, in order.
        context: The pass's shared state.
        hold: The pass's content-lock hold.
        pacer: The run's pacer, or ``None``.
        workers: Model-call pool width (1 = serial).
    """
    size = CLASSIFY_BATCH_SIZE
    for start in range(0, len(files), size):
        batch = files[start : start + size]
        judged = _classify_batch(
            batch, context, hold=hold, pacer=pacer, workers=workers
        )
        with hold.released():
            _pace(pacer, len(batch) - judged)


def _classify_batch(
    batch: Sequence[Path],
    context: _PassContext,
    *,
    hold: ContentMutationHold,
    pacer: CpuPacer | None,
    workers: int,
) -> int:
    """Load *batch* under the lock, judge it without, write it back under it.

    With a slow model it is written back in parts, at least one a minute
    (:data:`SAVE_EVERY_SECONDS`), so a killed run keeps what it had.

    Verdicts already in hand are written even when a later model call in the
    batch raises (a refused key, say): they were paid for, and the re-check
    in :func:`_commit_verdict` is what makes writing them safe. They are not
    written if the lock could not be taken back.

    Args:
        batch: The batch's files.
        context: The pass's shared state.
        hold: The pass's content-lock hold, held on entry and on return.
        pacer: Consulted on the worker after every judged file, or ``None``.
            Concurrent workers sleep off the same CPU debt together, which is
            how the pacer pauses the pass as a whole.
        workers: Model-call pool width (1 = serial).

    Returns:
        How many files the model judged (and the pacer was consulted for).
    """
    staged = [s for s in (_stage_file(f, context) for f in batch) if s is not None]
    waiting = deque(range(len(staged)))
    while waiting:
        _judge_and_save(
            staged, waiting, context, hold=hold, pacer=pacer, workers=workers
        )
    return len(staged)


def _judge_and_save(
    staged: Sequence[_Staged],
    waiting: deque[int],
    context: _PassContext,
    *,
    hold: ContentMutationHold,
    pacer: CpuPacer | None,
    workers: int,
) -> None:
    """Judge staged files for :data:`SAVE_EVERY_SECONDS`, then write them.

    Args:
        staged: The batch's files, as they were loaded.
        waiting: Which of them are still to be judged. Those judged here, at
            least one, are taken off.
        context: The pass's shared state.
        hold: The pass's content-lock hold, held on entry and on return.
        pacer: Consulted on the worker after every judged file, or ``None``.
        workers: Model-call pool width (1 = serial).
    """
    verdicts: dict[int, _Verdict] = {}
    until = monotonic() + SAVE_EVERY_SECONDS

    def judge(index: int) -> None:
        verdicts[index] = _judge(staged[index], context)
        if pacer is not None:
            pacer.pace()

    def while_there_is_time() -> Iterator[int]:
        yield waiting.popleft()
        while waiting and monotonic() < until:
            yield waiting.popleft()

    try:
        with hold.released():
            _dispatch_files(while_there_is_time(), judge, workers=workers)
    finally:
        if hold.held:
            for index in sorted(verdicts):
                _commit_verdict(verdicts[index], context)


def _write_praxis_in_batches(
    vault_path: Path,
    *,
    candidates: list[Path] | None,
    hold: ContentMutationHold,
) -> PraxisWriteSummary:
    """Run the praxis post-pass, letting the lock go between batches (#2202).

    A candidate withdrawn while the lock was let go is unreadable by the time
    its batch runs, and :func:`write_praxis_pages` skips it.

    Args:
        vault_path: Vault root.
        candidates: The ``explicit`` files the pass left, or ``None`` to have
            the post-pass rescan the corpus (one batch, as before).
        hold: The pass's content-lock hold, held on entry and on return.

    Returns:
        The summed summary of every batch.
    """
    if candidates is None:
        return write_praxis_pages(vault_path, candidates=None)
    written = 0
    errors: list[str] = []
    size = CLASSIFY_BATCH_SIZE
    for start in range(0, len(candidates), size):
        if start:
            with hold.released():
                pass
        part = write_praxis_pages(
            vault_path, candidates=candidates[start : start + size]
        )
        written += part.written
        errors.extend(part.errors)
    return PraxisWriteSummary(written=written, errors=tuple(errors))


def _dispatch_files(
    files: Iterable[_T],
    process_one: Callable[[_T], None],
    *,
    workers: int,
) -> None:
    """Run *process_one* over *files* — concurrently when ``workers > 1`` (#764).

    A thread pool sized by *workers* lets the network-bound per-fragment LLM
    calls overlap; ``workers == 1`` preserves the original strictly-serial loop.

    **No file starts after the first failure is observed** (#1877, #2010): the
    run is about to raise anyway, and every further file would cost one more
    provider call — for a writer's revoked key, one refused vendor call per
    fragment in the vault. See :func:`_dispatch_concurrently` for how that is
    made exact rather than best-effort. Files already running finish before the
    error propagates; their writes are as complete as on the serial path.

    Args:
        files: Fragment files to process, in order.
        process_one: Callback classifying and writing one file.
        workers: Thread-pool width (1 = serial).
    """
    if workers > 1:
        _dispatch_concurrently(files, process_one, workers=workers)
    else:
        for md_file in files:
            process_one(md_file)


def _dispatch_concurrently(
    files: Iterable[_T],
    process_one: Callable[[_T], None],
    *,
    workers: int,
) -> None:
    """Feed *files* to a pool through a window of at most *workers* (#2010).

    Submitting every file up front let a worker that had just failed pull the
    next queued file before the main thread could cancel it — and draining
    results in submission order kept the main thread parked on a slow early
    file while a later one had already failed. Here a file is submitted only
    when a slot frees *successfully*: the main thread reacts to whichever file
    completes first, and once a failure is among the completed nothing more is
    submitted. Only the files already running when the failure is observed (at
    most ``workers - 1``) finish after it; of failures that complete together,
    the earliest-submitted one is re-raised as it was raised.

    Args:
        files: Fragment files to process, in order (started in this order).
        process_one: Callback classifying and writing one file.
        workers: Thread-pool width (> 1).
    """
    queued = iter(enumerate(files))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        in_flight: dict[Future[None], int] = {}

        def _submit(count: int) -> None:
            for index, md_file in islice(queued, count):
                in_flight[executor.submit(process_one, md_file)] = index

        _submit(workers)
        while in_flight:
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in sorted(done, key=in_flight.__getitem__):
                future.result()
            for future in done:
                del in_flight[future]
            _submit(len(done))


@dataclass(frozen=True)
class _PreparedFragment:
    """A loaded, tiered fragment that still needs classifying (issue #876).

    The return shape of :func:`_prepare_fragment` — everything the
    judge and commit halves (:func:`_judge`, :func:`_commit_verdict`) need, so that half
    never has to re-derive the tier decision.

    Attributes:
        fragment: The fragment as loaded, carrying a concrete privacy
            tier.
        body: Its markdown body.
        raw: Its frontmatter exactly as read from disk (non-Fragment
            keys are preserved through the rewrite).
        llm: The classifier the fragment's tier resolved to.
        pool_tier: The tier this fragment may be declared as on the shared
            inference pool's wire, or ``None`` when the pool contract has no
            spelling for it — which is every INTIMATE and unclassified
            fragment (ADR-0016 Decision 1 item 4). Carried per fragment
            rather than per classifier because the fragment's own tier is
            what the pool must be told, and this is the frame that knows it:
            one classifier serves every non-INTIMATE tier, so a tier declared
            on the classifier would have had to be the stricter of them
            instead of the true one.
        owns_tier: Whether this run assigned the fragment's privacy tier,
            and so has one to persist even when the model call then fails
            and no classification is written (#2156).
        healed: Whether the fragment carried an ``llm`` stamp no LLM earned
            (#1357), so a failed call must still clear that stamp rather than
            leave the lie on disk.
    """

    fragment: Fragment
    body: str
    raw: dict[str, object]
    llm: LLMClassifier | None
    pool_tier: str | None = None
    owns_tier: bool = False
    healed: bool = False


def _prepare_fragment(
    *,
    md_file: Path,
    force: bool,
    tier_classifiers: TierClassifiers,
    counts: _RunCounts,
    notes_above: NotesAbove,
) -> _PreparedFragment | None:
    """Load *md_file*, tier it, and resolve its classifier — or short-circuit.

    Runs with the content lock held (:func:`_stage_file`). Ordering here is load-bearing
    (issue #876): the privacy tier is assigned *before*
    :meth:`TierClassifiers.for_tier` reads it, so an Intimate fragment
    routes to the local provider on its very first classification rather
    than after the cloud has already seen the body; and it is assigned
    *above* the OPS-001 / issue-#321 preserved short-circuit, so the
    ``llm``/``manual``-stamped fragments that make up a mature vault can
    acquire a tier without ``--force`` re-paying for their classification.

    Args:
        md_file: The file to consider.
        force: Whether to re-derive settled classifications. Never the tier.
        tier_classifiers: Per-tier :class:`LLMClassifier` set.
        counts: Mutable per-run counters; mutated in place.
        notes_above: Raises a part's tier to that of its note.

    Returns:
        The :class:`_PreparedFragment` to classify, or ``None`` when the
        file is not a Creek fragment, is unreadable, was preserved by
        the resume short-circuit (in which case any newly-assigned tier
        has already been persisted here), or is withheld from its
        classifier by the caller's ceiling (#1748).
    """
    record = _load_classifiable_fragment(md_file=md_file, counts=counts)
    if record is None:
        return None
    fragment, body, raw = record

    # #876: a missing tier is filled in before anything else looks at one. A
    # recorded tier is the owner's, so nothing here changes it, ``force`` or not.
    owns_tier = needs_tier(raw)
    fragment = assign_tier(fragment, raw)
    if owns_tier:
        counts.privacy_tiers_assigned += 1
    # #2620: then a mark on the note above, written down before anything is sent.
    marked = notes_above.cover(fragment)
    if marked is not fragment:
        fragment, owns_tier = marked, False
        raw = (
            _persist_tier_only(
                md_file=md_file, fragment=fragment, body=body, raw=raw, counts=counts
            )
            or raw
        )

    # Per-tier routing (#666): pick the classifier for this fragment's
    # privacy tier. ``tier_of`` fails closed to INTIMATE for an unrecognised
    # tier, so an unknown fragment is classified locally rather than risking
    # cloud egress. ``None`` is a fragment the caller's ceiling withholds
    # (#1748); a tier filled in just above is not one the owner recorded.
    llm = tier_classifiers.for_tier(tier_of(fragment), recorded=not owns_tier)

    # Skip fragments whose previous run already settled the classification.
    # Tracked on distinct counters so the CLI summary can label "manual
    # preserved" and "previously LLM-classified preserved" honestly
    # (issue #321). The free, non-destructive passes — the tier assigned
    # above (#876) and the hashtag backfill (#1207) — still land, each
    # through a narrow writer that touches nothing else.
    # #1357: the resume decision also refuses an ``llm`` stamp no LLM earned.
    # Resolved *after* the tier work above so a healed fragment carries the
    # same tier it would have had anyway.
    healed_before = counts.healed_unearned_llm
    fragment, preserved = _resolve_resume(fragment, raw, counts, force=force)
    if preserved:
        # The preserved writers touch only the tier and tags, so the value
        # on disk is the one read.
        _note_praxis_candidate(md_file, raw.get("praxis_potential"), counts)
        _backfill_preserved(
            md_file=md_file,
            fragment=fragment,
            body=body,
            raw=raw,
            owns_tier=owns_tier,
            counts=counts,
        )
        return None
    prepared = _PreparedFragment(
        fragment=fragment,
        body=body,
        raw=raw,
        llm=llm,
        # ADR-0016 Decision 1 item 4: the shared pool's closed request shape
        # carries the declared tier, and ``pool_wire_tier`` has no spelling
        # for ``intimate`` or ``unclassified`` — so a fragment routed to the
        # local INTIMATE classifier leaves the declaration empty and a pool
        # dial from it would refuse rather than carry a guessed tier. The
        # ``ModelRouter`` chokepoint has already refused or redirected such a
        # fragment; this is the defence-in-depth layer.
        pool_tier=pool_wire_tier(tier_of(fragment)),
        owns_tier=owns_tier,
        healed=counts.healed_unearned_llm != healed_before,
    )
    if llm is None:
        counts.withheld_above_ceiling += 1
        _leave_unjudged(md_file, prepared, counts)
        return None
    return prepared


def _stage_file(md_file: Path, context: _PassContext) -> _Staged | None:
    """Load and tier one file with the content lock held (#2202).

    Args:
        md_file: The file to consider.
        context: The pass's shared state.

    Returns:
        The fragment staged for the model, or ``None`` when there is nothing
        to judge: the file is gone (withdrawn since the pass listed it), is
        not a Creek fragment, is unreadable, was preserved by the resume
        short-circuit, or is withheld by the caller's ceiling (the narrow
        writes of both have already landed).
    """
    if not md_file.exists():
        return None
    prepared = _prepare_fragment(
        md_file=md_file,
        force=context.force,
        tier_classifiers=context.tier_classifiers,
        counts=context.counts,
        notes_above=context.notes_above,
    )
    if prepared is None:
        return None
    parts = context.notes_above.below(prepared.fragment)
    routed = _routed_by_its_parts(prepared, parts, context)
    if routed.llm is None:
        context.counts.withheld_above_ceiling += 1
        _leave_unjudged(md_file, routed, context.counts)
        return None
    return _Staged(
        md_file=md_file,
        prepared=routed,
        fingerprint=file_fingerprint(md_file),
        parts=parts,
        named=_named_parts(prepared.fragment, parts, context.vault_writer),
    )


def _named_parts(
    note: Fragment, parts: frozenset[str], writer: VaultWriter | None
) -> list[str]:
    """Return those of the parts *note* names that are in the vault.

    One whose front matter is broken has no row in the index, so its file is
    looked for too. A pass that doesn't cut has no use for the answer, and
    takes the note's word for it.
    """
    if writer is None:
        return note.child_ids
    return [
        part
        for part in note.child_ids
        if part in parts or writer.find_fragment(part) is not None
    ]


def _routed_by_its_parts(
    prepared: _PreparedFragment, parts: frozenset[str], context: _PassContext
) -> _PreparedFragment:
    """Return *prepared*, kept on the device when one of its *parts* has to be.

    The note holds the same words as its parts. When the owner marked one of
    them intimate and not the note, the note goes where that part may go, and
    keeps its own mark (#2621). With no model on the device, only this note is
    left out and not the whole run.
    """
    note = prepared.fragment
    tier = tier_of(_as_private_as_its_parts(note, parts, context))
    if tier is tier_of(note) or tier is not PrivacyTier.INTIMATE:
        return prepared
    try:
        llm = context.tier_classifiers.for_tier(tier)
    except IntimateRoutingError:
        llm = None
    return replace(prepared, llm=llm, pool_tier=pool_wire_tier(tier))


def _as_private_as_its_parts(
    note: Fragment, parts: frozenset[str], context: _PassContext
) -> Fragment:
    """Return *note*, at the tier of the most private of *parts* if that is more."""
    for part in parts:
        note = at_tier(note, {}, context.notes_above.tier(part))[0]
    return note


def _judge(staged: _Staged, context: _PassContext) -> _Verdict:
    """Ask the model about one staged fragment, with the content lock let go.

    The provider call is the expensive, network-bound step (#764). It runs on
    a worker thread so calls overlap, but under the resolved provider's own
    bounded semaphore (#783), so the local Intimate provider is capped by its
    own width, not the cloud stage's. Nothing here touches the vault or the
    run's counters: the verdict is only written by :func:`_commit_verdict`,
    after the lock is taken back and the fragment re-checked.

    Args:
        staged: The fragment as loaded under the lock.
        context: The pass's shared state.

    Returns:
        The verdict, not yet written.
    """
    prepared = staged.prepared
    with (
        _classify_permit(context.throttle, prepared.llm),
        declared_pool_request(prepared.pool_tier),
    ):
        new_fragment, outcome, reasoning = _classify_one(
            fragment=prepared.fragment,
            body=prepared.body,
            llm=prepared.llm,
            weighted_classification=context.classification_config.weighted_classification,
        )
    verdict = _Verdict(
        staged=staged,
        new_fragment=new_fragment,
        outcome=outcome,
        reasoning=reasoning,
        tags_before=new_fragment.tags.copy(),
    )
    if outcome is ClassifyOutcome.LLM_FAILED:
        return verdict
    # #878: extract the body's hashtags into ``tags``; a union, so it is
    # order-independent with respect to everything around it.
    tagged = apply_tags(new_fragment, prepared.body)
    try:
        return _split_when_asked(replace(verdict, new_fragment=tagged), context)
    except CutUnansweredError as exc:
        # Kept, the verdict would settle the note whole, and no later pass
        # would ask where it turns (#2621).
        return replace(verdict, outcome=ClassifyOutcome.LLM_FAILED, reasoning=str(exc))


def _split_when_asked(verdict: _Verdict, context: _PassContext) -> _Verdict:
    """Return *verdict* with the note as it splits, when this pass splits notes.

    A note that has all its parts keeps them, and has no phase of its own. One
    whose parts are all gone is whole again, and one that lacks a few is cut
    anew to get them back. No pass takes a part away: they are the owner's. So a
    note is only cut when the parts there are belong to that cut (#2621).
    """
    staged, note = verdict.staged, verdict.new_fragment
    held = staged.named
    whole = note.model_copy(update={"child_ids": []})
    uncut = _still_cut(note, staged.prepared.fragment) if held else whole
    verdict = replace(verdict, new_fragment=uncut, uncut=uncut)
    if context.vault_writer is None or (held and held == note.child_ids):
        return verdict
    return _cut_anew(verdict, whole, context)


def _cut_anew(verdict: _Verdict, whole: Fragment, context: _PassContext) -> _Verdict:
    """Return *verdict* with the parts of *whole*, or as it is without any."""
    prepared, held = verdict.staged.prepared, verdict.staged.parts
    # #1877: resolved from the tier being written, never assumed.
    llm = _reatomize_classifier_for(
        context.tier_classifiers,
        _as_private_as_its_parts(whole, held, context),
        recorded=not prepared.owns_tier,
    )
    if llm is None:
        return verdict
    with (
        _classify_permit(context.throttle, llm),
        declared_pool_request(prepared.pool_tier),
    ):
        tree = _reatomize(
            root_fragment=whole,
            body=prepared.body,
            llm=llm,
            classification_config=context.classification_config,
        )
    if tree is None or not held.union(verdict.staged.named) <= {
        node.fragment.fragment.id for node in _nodes_below(tree)
    }:
        return verdict
    return replace(
        verdict,
        new_fragment=tree.fragment.fragment,
        tree=tree,
        parts_by=llm.config.provider,
    )


def _still_cut(sorted_again: Fragment, note: Fragment) -> Fragment:
    """Return *sorted_again* with what its parts say left to them.

    Its phase is in its parts, a practice is filed from the part that holds it,
    and a weighted profile was added up from theirs.
    """
    kept = {
        "praxis_potential": note.praxis_potential,
        "praxis_type": note.praxis_type,
        "praxis_explanation": note.praxis_explanation,
        "weighted": note.weighted or sorted_again.weighted,
    }
    return without_own_phase(sorted_again).model_copy(update=kept)


def _commit_verdict(verdict: _Verdict, context: _PassContext) -> None:
    """Write one verdict back, with the content lock held, if still valid.

    The fragment was loaded before the lock was let go for the model call, so
    it is re-checked first (#2202): a fragment that was rewritten or withdrawn
    meanwhile keeps what is on disk now, and the verdict computed from the old
    text is dropped, never written. A withdrawal therefore leaves no trace in
    the fragment, the progress log or the trace log.

    Args:
        verdict: The model's verdict on a staged fragment.
        context: The pass's shared state.
    """
    staged = verdict.staged
    counts = context.counts
    if file_fingerprint(staged.md_file) != staged.fingerprint:
        counts.changed_mid_pass += 1
        return
    prepared = staged.prepared
    if verdict.outcome is ClassifyOutcome.LLM_FAILED:
        counts.llm_failure_reason = verdict.reasoning or counts.llm_failure_reason
        _record_failed_call(staged.md_file, prepared, counts)
        return
    # FEAT-023 wire-up (issue #318): the parts are persisted first, so the
    # root's own write below can name them. (Commits run on the batch thread
    # alone, so the shared VaultWriter is never touched concurrently.)
    new_fragment = _place_parts(verdict, context)
    if new_fragment is None:
        return
    _record_praxis(
        PraxisPotential(prepared.fragment.praxis_potential), new_fragment, counts
    )
    _record_tags(verdict.tags_before, new_fragment, counts)
    llm = prepared.llm
    _finalise_fragment_write(
        md_file=staged.md_file,
        new_fragment=new_fragment,
        body=prepared.body,
        raw=prepared.raw,
        reasoning=verdict.reasoning,
        method=context.method,
        # The fragment's tier picked the classifier (#666); record its
        # provider so a later quality-aware run can rank local-LLM vs
        # cloud-LLM. Only an actual ``llm`` write keeps it.
        provider=llm.config.provider if llm is not None else None,
        counts=counts,
        progress_path=context.progress_path,
        trace_log_path=context.trace_log_path,
    )


def _place_parts(verdict: _Verdict, context: _PassContext) -> Fragment | None:
    """Write the parts a note was cut into, and return the note that names them.

    The parts come first, and the note's own file after them. A pass that fails
    or is broken off in between leaves the note as it was, and the next one cuts
    it again and keeps the parts that are there already (#2621).

    Args:
        verdict: The model's verdict on the note.
        context: The pass's shared state.

    Returns:
        The note as it is to be written. ``None`` when a part could not be
        written: the note then has no verdict from this pass.
    """
    note, writer = verdict.new_fragment, context.vault_writer
    if verdict.tree is None or writer is None:
        return note
    try:
        fits = _fits(verdict.tree, writer, context.notes_above)
        placed = (
            _persist_children(
                verdict.tree,
                root_tier=tier_of(note),
                provider=verdict.parts_by,
                vault_writer=writer,
            )
            if fits
            else verdict.uncut
        )
    except (OSError, KeyError, ValueError) as exc:
        # The exception's type only: its text can name a file, or quote one.
        context.counts.errors.append(
            f"failed to write the parts of {note.id} ({type(exc).__name__})"
        )
        staged = verdict.staged
        _leave_unjudged(staged.md_file, staged.prepared, context.counts)
        return None
    return placed


def _fits(
    tree: ClassificationTree, writer: VaultWriter, notes_above: NotesAbove
) -> bool:
    """Return whether every part of *tree* that is there already says the same.

    A part's id is its place in the note, and a file that has the id is kept. One
    that the owner has written in, or that an earlier cut made elsewhere in the
    note or cut further, would leave words out of the parts, or have them twice.
    """
    for node in _nodes_below(tree):
        planned = node.fragment
        path = writer.find_fragment(planned.fragment.id)
        if path is None:
            if notes_above.tier(planned.fragment.id) is not None:
                # Its owner has moved it out of reach of the writer.
                return False
        elif not _says_the_same(path, planned, _named_below(node)):
            return False
    return True


def _says_the_same(path: Path, planned: IngestedFragment, parts: list[str]) -> bool:
    """Return whether the file at *path* has the words and the *parts* planned."""
    try:
        post = load_post_or_raise(path)
    except ValueError:
        # Nobody can tell what is in it, so it is left alone.
        return False
    return (
        post.content.split() == planned.body.split()
        and post.get("child_ids", []) == parts
    )


def _named_below(tree: ClassificationTree) -> list[str]:
    """Return the ids of the parts that *tree*'s own note is to name."""
    return [node.fragment.fragment.id for node in tree.children]


def _nodes_below(tree: ClassificationTree) -> Iterator[ClassificationTree]:
    """Yield every node under *tree*."""
    for node in tree.children:
        yield node
        yield from _nodes_below(node)


def _record_failed_call(
    md_file: Path, prepared: _PreparedFragment, counts: _RunCounts
) -> None:
    """Account for a model call that produced nothing, writing no verdict (#2156).

    Before #2156 a failed call wrote the rule classifier's verdict, stamped
    ``rules``. Now the fragment keeps its previous classification — or none —
    and only the free, non-judgment passes land on it, through the narrow
    writers the resume short-circuit uses: the tier this run assigned and the
    hashtag backfill. Runs with the content lock held (:func:`_stage_file`).

    Args:
        md_file: The fragment's file.
        prepared: The fragment as loaded and tiered.
        counts: Mutable per-run counters; mutated in place.
    """
    counts.llm_call_failed += 1
    _leave_unjudged(md_file, prepared, counts)


def _leave_unjudged(
    md_file: Path, prepared: _PreparedFragment, counts: _RunCounts
) -> None:
    """Write what needs no model to a fragment that got no verdict.

    Shared by a failed model call (#2156) and a fragment the caller's ceiling
    withheld (#1748). Neither is stamped as classified, and an unearned stamp
    (#1357) is cleared, so a later pass picks the fragment up.

    Args:
        md_file: The fragment's file.
        prepared: The fragment as loaded and tiered.
        counts: Mutable per-run counters; mutated in place.
    """
    _note_praxis_candidate(md_file, prepared.raw.get("praxis_potential"), counts)
    metadata = prepared.raw
    if prepared.healed:
        metadata = _without_unearned_stamp(md_file, prepared, counts)
    _backfill_preserved(
        md_file=md_file,
        fragment=prepared.fragment,
        body=prepared.body,
        raw=metadata,
        owns_tier=prepared.owns_tier,
        counts=counts,
    )


_UNEARNED_STAMP_KEYS: Final[frozenset[str]] = frozenset(
    {
        CLASSIFICATION_METHOD_KEY,
        CLASSIFICATION_PROVIDER_KEY,
        CLASSIFICATION_REASONING_KEY,
        CLASSIFIED_AT_KEY,
        "weighted",
    }
)
"""What a pre-#1358 unearned ``llm`` stamp wrote that claims a classification."""


def _without_unearned_stamp(
    md_file: Path, prepared: _PreparedFragment, counts: _RunCounts
) -> dict[str, object]:
    """Clear an unearned ``llm`` stamp when no verdict replaced it.

    A healed fragment getting no verdict is the one case where "write no verdict"
    is not "leave the frontmatter alone": what is on disk is the false claim
    "an LLM classified this" plus a fabricated all-zero profile (#1357).
    Before #2156 the rules verdict overwrote both; now the claim is removed
    and nothing is written in its place, so the fragment reads as
    unclassified and stays eligible for the next pass.

    Args:
        md_file: The fragment's file, rewritten in place.
        prepared: The fragment as loaded.
        counts: Mutable counters; a write failure lands on its errors.

    Returns:
        The frontmatter now on disk (as read, when the write failed).
    """
    metadata = {
        key: value
        for key, value in prepared.raw.items()
        if key not in _UNEARNED_STAMP_KEYS
    }
    try:
        _rewrite_frontmatter(md_file=md_file, body=prepared.body, metadata=metadata)
    except OSError as exc:
        counts.errors.append(f"failed to clear unearned stamp on {md_file}: {exc}")
        return prepared.raw
    return metadata


def _reatomize_classifier_for(
    tier_classifiers: TierClassifiers,
    fragment: Fragment,
    *,
    recorded: bool,
) -> LLMClassifier | None:
    """Re-resolve the classifier for re-atomizing *fragment* at its final tier.

    The children go to the model the fragment's own tier allows, read again
    here so an INTIMATE fragment's text can never reach the classifier that
    serves PERSONAL ones (#1877), through the same
    :meth:`TierClassifiers.for_tier` gate. When the INTIMATE route does not
    exist the fragment is not re-atomized at all (``None``): its children would
    have no model to classify them (#2157), and raising the deferred routing
    error mid-run would abort the whole pass over one fragment the router would
    never have let reach the cloud anyway.

    Args:
        tier_classifiers: The run's per-tier classifiers.
        fragment: The fragment as classified.
        recorded: Whether its tier was on record before this run, as
            :meth:`TierClassifiers.for_tier` was asked for the fragment itself.

    Returns:
        The classifier for the fragment's final tier, or ``None`` when no
        route may serve it.
    """
    try:
        return tier_classifiers.for_tier(tier_of(fragment), recorded=recorded)
    except IntimateRoutingError:
        return None


def _load_classifiable_fragment(
    *,
    md_file: Path,
    counts: _RunCounts,
) -> tuple[Fragment, str, dict[str, object]] | None:
    """Read ``md_file`` and decide whether it needs a fresh classification.

    Returns the ``(fragment, body, raw)`` triple when the file should
    flow into the classifier. Returns ``None`` when the file is not a
    Creek fragment or is unreadable. Updates ``counts`` in place for
    the ``total`` and ``errors`` cases so the caller only handles the
    happy path. The OPS-001 / issue #321 "preserved" short-circuit is
    applied by :func:`_record_if_preserved` in :func:`_prepare_fragment`
    so the per-reason counters (``preserved_manual`` vs
    ``preserved_llm``) stay the single source of truth.

    Args:
        md_file: Vault fragment to consider.
        counts: Mutable per-run counters; mutated in place when the
            fragment is identified or proves unreadable.
    """
    try:
        record = _read_fragment(md_file)
    except FRONTMATTER_LOAD_ERRORS as exc:
        counts.errors.append(f"unreadable fragment {md_file}: {exc}")
        counts.unreadable += 1
        return None
    if record is None:
        # File parsed cleanly but is not a Creek fragment (no
        # ``type: fragment`` field, or schema mismatch). Silently skip —
        # markdown notes coexist with fragments in the vault, and it
        # would be misleading to count them in ``total``.
        return None
    # Only count files we actually identify as Creek fragments.
    counts.total += 1
    return record


def _finalise_fragment_write(
    *,
    md_file: Path,
    new_fragment: Fragment,
    body: str,
    raw: dict[str, object],
    reasoning: str,
    method: str,
    provider: str | None = None,
    counts: _RunCounts,
    progress_path: Path | None,
    trace_log_path: Path | None,
) -> None:
    """Persist the (re-)classified root fragment back to its source file.

    Pulled out of :func:`_commit_verdict` so the FEAT-023 wire-up does
    not push that function past the cyclomatic-complexity ceiling.

    Only a verdict the requested classifier produced reaches here, so the
    provenance stamp is always *method*: a failed model call is
    :func:`_record_failed_call`'s, and writes no verdict (#2156).
    """
    write_method = method

    reasoning_for_frontmatter = _route_reasoning(
        fragment=new_fragment,
        reasoning=reasoning,
        method=write_method,
        trace_log_path=trace_log_path,
    )
    try:  # noqa: TRY101  # ARG: clear failure-mode separation (read vs. write)
        _write_fragment(
            md_file=md_file,
            fragment=new_fragment,
            body=body,
            method=write_method,
            raw=raw,
            reasoning=reasoning_for_frontmatter,
            provider=provider,
        )
    except OSError as exc:
        counts.errors.append(f"failed to update {md_file}: {exc}")
        _note_praxis_candidate(md_file, raw.get("praxis_potential"), counts)
        return
    _note_praxis_candidate(md_file, new_fragment.praxis_potential, counts)
    counts.classified += 1
    if progress_path is not None and write_method == LLM_METHOD:
        _record_llm_progress(progress_path, new_fragment.id)


def _backfill_preserved(
    *,
    md_file: Path,
    fragment: Fragment,
    body: str,
    raw: dict[str, object],
    owns_tier: bool,
    counts: _RunCounts,
) -> None:
    """Apply the free, non-destructive passes to a preserved fragment.

    The whole of the OPS-001 short-circuit's write surface, and the only
    place where more than one narrow writer can fire on one file. Both
    passes are deterministic, local and free, so neither threatens what
    the short-circuit protects (operator curation and paid tokens):

    * the #876 privacy tier, when this run owns it; then
    * the #1207 hashtag backfill, when the body carries a tag ``tags``
      does not already record.

    **The ordering is a data dependency, not a preference.** Each writer
    rewrites the whole file from the frontmatter it is handed, so the
    tags write has to build on what the tier write actually left on disk.
    Handing it the frontmatter as originally *read* would drop the tier
    that had just been assigned and silently re-open the cloud-egress
    hole #876 exists to close — which is why :func:`_persist_tier_only`
    returns its result rather than ``None``.

    Args:
        md_file: The preserved fragment's file, rewritten in place.
        fragment: The fragment as loaded, carrying any tier this run
            assigned.
        body: Its markdown body; retained byte-identical by both
            writers, and the input the hashtag extractor reads.
        raw: Its frontmatter exactly as read from disk.
        owns_tier: Whether this run assigned the privacy tier (and so
            has one to persist).
        counts: Mutable per-run counters; mutated in place.
    """
    metadata = raw
    if owns_tier:
        written = _persist_tier_only(
            md_file=md_file,
            fragment=fragment,
            body=body,
            raw=metadata,
            counts=counts,
        )
        if written is not None:
            metadata = written

    tagged = apply_tags(fragment, body)
    if tagged is fragment:
        # ``apply_tags`` returns the same object when the union adds
        # nothing, so an already-backfilled vault is not rewritten at
        # all — the pass is idempotent down to the file's bytes.
        return
    counts.tags_extracted += 1
    _persist_tags_only(
        md_file=md_file,
        fragment=tagged,
        body=body,
        raw=metadata,
        counts=counts,
    )


def _persist_tier_only(
    *,
    md_file: Path,
    fragment: Fragment,
    body: str,
    raw: dict[str, object],
    counts: _RunCounts,
) -> dict[str, object] | None:
    """Write a preserved fragment's new privacy tier, recording any failure.

    A single unwritable file must not abort a 35k-file run, so an
    :class:`OSError` is appended to :attr:`_RunCounts.errors` and the
    remaining fragments still classify normally — the same contract the
    main write path (:func:`_finalise_fragment_write`) honours.

    Args:
        md_file: Destination file, rewritten in place.
        fragment: The fragment carrying the freshly-assigned tier.
        body: Markdown body to retain, byte-identical, below the
            frontmatter.
        raw: The frontmatter as read from disk.
        counts: Mutable per-run counters; write failures land on
            :attr:`_RunCounts.errors`.

    Returns:
        The frontmatter now on disk, so the sibling writer that may run
        after it (see :func:`_backfill_preserved`) composes on this
        result instead of reverting it; ``None`` when the write failed.
    """
    try:
        return _write_tier_only(
            md_file=md_file,
            fragment=fragment,
            body=body,
            raw=raw,
        )
    except OSError as exc:
        counts.errors.append(
            f"failed to update privacy tier for {fragment.id} ({md_file}): {exc}",
        )
        return None


def _write_tier_only(
    *,
    md_file: Path,
    fragment: Fragment,
    body: str,
    raw: dict[str, object],
) -> dict[str, object]:
    """Rewrite *md_file* changing ONLY the privacy-tier fields (issue #876).

    Used exclusively on the preserved short-circuit path, where the whole
    point is that the run did *not* re-classify the fragment. So this
    writer must leave ``classification_method``, ``classified_at``,
    ``classification_provider``, ``classification_reasoning`` and the body
    exactly as they were, and touch only:

    * ``privacy_tier`` — the newly-assigned tier; and
    * ``voice_proxy_eligible`` — a ``@computed_field`` on
      :class:`~creek.models.Fragment` derived from the tier (BUG-009).
      Because it *is* serialised into frontmatter, leaving it behind
      would let a fragment freshly marked ``intimate`` keep advertising
      itself as voice-proxy eligible.

    That promise is unchanged by #1207: the tags backfill went into the
    **sibling** :func:`_write_tags_only` rather than widening this
    function's scope into a parameter. A writer whose scope is its name
    can be audited from its call site; one whose scope is an argument
    cannot, and these run over already-classified user vaults. The
    return value is not a widening — it is exactly the two fields above
    on top of *raw*, handed back so a sibling writer can compose on what
    is now on disk rather than clobber it.

    Args:
        md_file: Destination file, rewritten in place.
        fragment: The fragment carrying the freshly-assigned tier.
        body: Markdown body to retain unchanged.
        raw: Original frontmatter; every other key is copied verbatim.

    Returns:
        The frontmatter written, i.e. *raw* with the two tier fields
        replaced.

    Raises:
        OSError: When the file cannot be written. The caller
            (:func:`_persist_tier_only`) records it and carries on.
    """
    new_metadata = raw.copy()
    # ``.value`` because the fragment's tier is a member (#1792), and YAML's
    # SafeDumper cannot represent a bare StrEnum member.
    new_metadata[PRIVACY_TIER_KEY] = PrivacyTier(fragment.privacy_tier).value
    new_metadata[_VOICE_PROXY_ELIGIBLE_KEY] = fragment.voice_proxy_eligible

    _rewrite_frontmatter(md_file=md_file, body=body, metadata=new_metadata)
    return new_metadata


def _persist_tags_only(
    *,
    md_file: Path,
    fragment: Fragment,
    body: str,
    raw: dict[str, object],
    counts: _RunCounts,
) -> None:
    """Write a preserved fragment's backfilled tags, recording any failure.

    The exact contract :func:`_persist_tier_only` honours, one axis over:
    an unwritable file is reported on :attr:`_RunCounts.errors` and the
    rest of the vault still backfills.

    Args:
        md_file: Destination file, rewritten in place.
        fragment: The fragment carrying the merged tag list.
        body: Markdown body to retain, byte-identical, below the
            frontmatter.
        raw: The frontmatter to write on top of — the tier writer's
            result when it ran, otherwise the frontmatter as read.
        counts: Mutable per-run counters; write failures land on
            :attr:`_RunCounts.errors`.
    """
    try:
        _write_tags_only(md_file=md_file, fragment=fragment, body=body, raw=raw)
    except OSError as exc:
        counts.errors.append(
            f"failed to update tags for {fragment.id} ({md_file}): {exc}",
        )


def _write_tags_only(
    *,
    md_file: Path,
    fragment: Fragment,
    body: str,
    raw: dict[str, object],
) -> None:
    """Rewrite *md_file* changing ONLY ``tags`` (issue #1207).

    The deliberate sibling of :func:`_write_tier_only` rather than a
    widening of it. Both run over vaults that are already classified and
    already curated, and the property that makes them reviewable is that
    the set of fields each may touch is legible from its *name* — a
    field-scoped writer taking its scope as an argument would push that
    question out to every call site.

    Unlike the tier, ``tags`` has no derived companion key: nothing else
    in the frontmatter is computed from it, so this writer's field set is
    exactly one key. ``classification_method``, ``classified_at``, the
    provider/reasoning stamps and the body are all left byte-identical —
    the run did not re-classify anything, and must not claim to have.

    Safe on the preserved path only because
    :func:`~creek.classify.tags_pass.merge` is a union: the value written
    always contains every tag already on record, so a hand-written
    Obsidian tag cannot be lost to a pass the operator did not ask for.

    Args:
        md_file: Destination file, rewritten in place.
        fragment: The fragment carrying the merged tag list.
        body: Markdown body to retain unchanged.
        raw: Frontmatter to write on top of; every other key is copied
            verbatim.

    Raises:
        OSError: When the file cannot be written. The caller
            (:func:`_persist_tags_only`) records it and carries on.
    """
    new_metadata = raw.copy()
    new_metadata[TAGS_KEY] = fragment.tags.copy()
    _rewrite_frontmatter(md_file=md_file, body=body, metadata=new_metadata)


def _rewrite_frontmatter(
    *,
    md_file: Path,
    body: str,
    metadata: dict[str, object],
) -> None:
    """Rewrite *md_file* as *metadata* over an unchanged *body*.

    The shared I/O tail of the narrow writers above. It deliberately
    decides *nothing* about which fields may change — that is each
    writer's own, named responsibility — so that keeping the two in
    lockstep on serialisation cannot blur their scopes.

    Args:
        md_file: Destination file, rewritten in place.
        body: Markdown body to retain unchanged.
        metadata: The complete frontmatter to serialise.

    Raises:
        OSError: When the file cannot be written.
    """
    post = frontmatter.Post(content=body)
    post.metadata.update(metadata)
    atomic_rewrite_text(md_file, frontmatter.dumps(post))
    index_fragment_written(md_file)


def _classify_one(
    *,
    fragment: Fragment,
    body: str,
    llm: LLMClassifier | None,
    weighted_classification: bool = False,
) -> tuple[Fragment, ClassifyOutcome, str]:
    """Run the model classifier on a single fragment.

    Every fragment reaches the model, and the model is handed *fragment* as
    loaded (#2156). Before #2156 the rule classifier's keyword confidence
    could skip the call, and its verdict was the base the model's was layered
    over; #2157 deleted the rule classifier.

    Args:
        fragment: Fragment to classify.
        body: Markdown body, shown to the classifier.
        llm: The fragment's tier's :class:`LLMClassifier`.
        weighted_classification: When ``True``, the LLM path
            dispatches through
            :func:`creek.classify.weighted.classify_weighted`, persists
            the resulting weighted profile to
            :attr:`Fragment.weighted`, and merges the derived legacy
            single-pick fields over the fragment via
            :meth:`WeightedFragmentClassification.merge_onto` — a
            dimension the profile is silent about keeps its prior
            value rather than being reset. On a failed call :attr:`Fragment.weighted`
            stays what it was. The *merge* itself is no longer particular
            to this flag: since #1331 the single-pick LLM parse layers its
            verdict the same way, through the one shared rule in
            :mod:`creek.classify.evidence`.

    Returns:
        ``(updated_fragment, outcome, reasoning)``. On
        :attr:`ClassifyOutcome.LLM_FAILED` the fragment is *fragment*,
        unchanged, and the caller writes no verdict. ``reasoning`` is the
        LLM's reasoning trace (FEAT-017); empty string when the LLM
        produced no preamble. On a failure it is why the call failed (#2410).
    """
    if llm is None:  # pragma: no cover  # no issue: defensive guard, unreachable
        msg = "a model classifier is required"
        raise RuntimeError(msg)
    if weighted_classification:
        return _classify_one_weighted(fragment, body, llm)
    llm_result = llm.classify_with_reasoning(fragment, content=body)
    if not llm_result.succeeded:
        # The call failed (provider unavailable / retries exhausted) and
        # returned the fragment unchanged. No verdict is written (#2156): not
        # a lying ``llm`` stamp (#744) and not a keyword verdict in its place.
        return fragment, ClassifyOutcome.LLM_FAILED, llm_result.failure
    return llm_result.fragment, ClassifyOutcome.CLASSIFIED, llm_result.reasoning


def _classify_one_weighted(
    fragment: Fragment,
    body: str,
    llm: LLMClassifier,
) -> tuple[Fragment, ClassifyOutcome, str]:
    """Dispatch the LLM call through the weighted classifier.

    Replaces the single-pick LLM path when
    :attr:`ClassificationConfig.weighted_classification` is set.
    Populates :attr:`Fragment.weighted` with the full weighted
    profile and derives the legacy single-pick fields from the
    profile's top entries, so existing consumers (lint, compile,
    voice-skill generation) keep reading a canonical pick.

    Those derived fields **merge** over the fragment's existing
    classification rather than replacing it wholesale — a dimension
    the profile is silent about leaves the prior value standing. The
    merge rule, and why the wholesale form was a privacy defect, live
    on :func:`creek.classify.evidence.layer_determined_over`, which
    :meth:`WeightedFragmentClassification.merge_onto` calls (#1309) and
    which the rule pass upstream of it now calls too (#1331) — so by
    the time a fragment reaches here its rule-derived evidence is
    intact rather than already half destroyed.

    When the underlying call fails soft to an empty
    profile (whitespace-only body, provider unavailable, transport
    error, malformed YAML) nothing is derived from it: the input
    fragment is handed back untouched and reported as
    :attr:`ClassifyOutcome.LLM_FAILED`, exactly as the single-pick path
    reports its own failures (#744, #1330, #1356), and the caller writes
    no verdict (#2156).

    Args:
        fragment: The fragment as loaded, whose existing classification
            the weighted profile merges over.
        body: Markdown body, supplied because :class:`Fragment` does
            not carry its content text on the model itself.
        llm: The fragment's tier's classifier, asked as it stands (#2362).

    Returns:
        ``(fragment, outcome, reasoning)``. On success,
        ``(updated_fragment, CLASSIFIED, reasoning)``: the weighted
        profile plus its derived legacy fields land on the returned
        Fragment, and the reasoning trace mirrors the model's preamble
        for FEAT-017 observability. On failure,
        ``(fragment, LLM_FAILED, "")``: the input fragment unchanged,
        counted as a provider failure and not written.

    Raises:
        RequestKeyRejectedError: When the vendor refuses the writer's key.
    """
    ingested = IngestedFragment(fragment=fragment, body=body)
    result = classify_weighted(ingested, llm)
    if not result.succeeded:
        # The weighted call produced nothing (whitespace-only body, provider
        # unavailable, transport error, malformed YAML) and there is no profile
        # to derive from. No verdict is written (#2156), so the fragment stays
        # eligible for a later re-classify rather than being skipped by
        # ``_record_if_preserved`` forever (#744, #1330).
        return fragment, ClassifyOutcome.LLM_FAILED, ""
    weighted = result.classification
    updated = weighted.merge_onto(fragment)
    return updated, ClassifyOutcome.CLASSIFIED, weighted.reasoning


def _build_reatomize_classifier(
    llm: LLMClassifier, *, weighted: bool = False
) -> Classifier:
    """Build a :class:`Classifier` closure for :func:`classify_reatomize`.

    Each call reuses the model dispatch of the single-pass path
    (:func:`_classify_one`) and returns the ``(IngestedFragment, verdict)``
    shape FEAT-023 expects, so the orchestrator recurses on a unit the model
    gave no verdict. A failed call leaves the unit as it was: unclassified,
    never a keyword stand-in (#2157).

    Args:
        llm: The :class:`LLMClassifier` for the root fragment's final tier.
        weighted: Whether the run keeps a weighted profile of each fragment.

    Returns:
        A callable matching the FEAT-023 :data:`Classifier` protocol.
    """

    def _classify(
        ingested: IngestedFragment,
    ) -> tuple[IngestedFragment, bool]:
        classified, outcome, _reasoning = _classify_one(
            fragment=ingested.fragment,
            body=ingested.body,
            llm=llm,
            weighted_classification=weighted,
        )
        return (
            IngestedFragment(fragment=classified, body=ingested.body),
            outcome is ClassifyOutcome.CLASSIFIED,
        )

    return _classify


def _reatomize(
    *,
    root_fragment: Fragment,
    body: str,
    llm: LLMClassifier | None,
    classification_config: ClassificationConfig,
) -> ClassificationTree | None:
    """Return *root_fragment* as it splits, or ``None`` when it stays whole.

    Only invoked when ``classification.reatomize`` is True, on a fragment the
    model just gave a verdict, so the fragment itself is not asked about again
    (#2587). Writes nothing: like every other model call it runs with the
    content lock let go, and :func:`_persist_children` writes the parts.

    Re-atomizing needs a model: every child is classified by it or left
    unclassified (#2157). With no classifier for the fragment's final tier,
    nothing is split.

    Args:
        root_fragment: The already-classified root fragment.
        body: The root fragment's markdown body (for the splitter).
        llm: The :class:`LLMClassifier` for the fragment's final tier, or
            ``None`` when no route may serve it.
        classification_config: Drives the FEAT-023 knobs (max-depth,
            direction).

    Returns:
        The tree, when the root has children in it.
    """
    if llm is None:
        return None
    weighted = classification_config.weighted_classification
    tree = classify_reatomize(
        IngestedFragment(fragment=root_fragment, body=body),
        _build_reatomize_classifier(llm, weighted=weighted),
        config=ReatomizeConfig.from_classification_config(classification_config),
        find_turns=turn_finder(llm),
        judged=True,
    )
    if not tree.children:
        return None
    # Only ``Fragment.weighted`` is rolled up via the holonic combiner; the
    # legacy single-pick fields on each fragment are untouched here.
    return bubble_up_weighted(tree) if weighted else tree


def _persist_children(
    tree: ClassificationTree,
    *,
    root_tier: PrivacyTier,
    provider: str,
    vault_writer: VaultWriter,
) -> Fragment:
    """Write every descendant of *tree* to the vault, and return its root.

    The root is **not** written here: the surrounding engine rewrites the source
    file in place. Every other node is a part of it, and needs its own file
    under the appropriate ``01-Fragments/<subfolder>/`` directory. Each part
    the model sorted says so, or the next pass would sort it all over (#2587).

    Args:
        tree: Output of :func:`classify_reatomize`, or a part of it.
        root_tier: The root's privacy tier, inherited fail-closed by any
            child that arrives untiered (issue #876).
        provider: The provider that sorted the parts.
        vault_writer: Shared :class:`VaultWriter` instance.

    Returns:
        The root's fragment, naming its parts.

    Raises:
        OSError: When a part could not be written. A note that named only some
            of its parts would hide the rest of its words (#2621).
    """
    for node in tree.children:
        part = node.fragment.fragment
        # Before its own parts: they would be nobody's if the pass broke off.
        if vault_writer.find_fragment(part.id) is None:
            vault_writer.write_fragment(
                _child_with_concrete_tier(
                    part.model_copy(update={"child_ids": _named_below(node)}), root_tier
                ),
                body=node.fragment.body,
                extra_frontmatter=(
                    _stamp(LLM_METHOD, provider, "") if node.verdict else None
                ),
            )
        _persist_children(
            node, root_tier=root_tier, provider=provider, vault_writer=vault_writer
        )
    return tree.fragment.fragment.model_copy(update={"child_ids": _named_below(tree)})


def _child_with_concrete_tier(child: Fragment, root_tier: PrivacyTier) -> Fragment:
    """Return *child* guaranteed to carry a real tier, inheriting the root's.

    The FEAT-021 splitter derives children with ``parent.model_copy``, so
    they normally inherit the tier the engine just assigned. This guard
    covers the paths that do not — a future operator that mints a child
    fresh, or a :class:`~creek.models.Fragment` default that survives —
    because these children are written through :class:`VaultWriter`, a
    path the root never travels and where an ``unclassified`` row would
    silently re-open the fail-open hole (issue #876) in a vault the
    classify run had just finished cleaning.

    Args:
        child: A re-atomized descendant fragment.
        root_tier: The already-assigned tier of the fragment it was
            derived from.

    Returns:
        *child* unchanged when it already carries a tier, otherwise a
        copy at *root_tier*.
    """
    if tier_of(child) is not PrivacyTier.UNCLASSIFIED:
        return child
    return child.model_copy(update={"privacy_tier": root_tier})


def _route_reasoning(
    *,
    fragment: Fragment,
    reasoning: str,
    method: str,
    trace_log_path: Path | None,
) -> str:
    """Persist the LLM reasoning trace per FEAT-017 tier-routing rules.

    For ``intimate``-tier fragments the full reasoning is appended to
    ``trace_log_path`` (gitignored per FEAT-019) and the frontmatter
    receives an empty string — keeping intimate model traces out of
    files that may be synced or shared. For all other tiers the trace
    is truncated to :data:`CLASSIFICATION_REASONING_MAX_CHARS` and
    returned for direct embedding in frontmatter.

    The tier is read through
    :func:`~creek.classify.privacy_filter.tier_of` — already this
    module's reader elsewhere — so a tier string the enum does not
    recognise fails closed and routes to the log. The bare attribute
    comparison this replaced wrote the reasoning preamble into the
    fragment's vault frontmatter instead (#1489).

    Args:
        fragment: The fragment whose tier dictates routing.
        reasoning: The raw reasoning preamble; may be empty.
        method: ``"llm"`` or ``"manual"`` (no-op routing).
        trace_log_path: Destination for intimate-tier full traces.

    Returns:
        The string the engine should store in
        ``classification_reasoning`` frontmatter. Empty when there is
        no reasoning to persist or the fragment is
        intimate (the full trace goes to the log file instead).
    """
    if method != LLM_METHOD or not reasoning:
        return ""
    if tier_of(fragment) is PrivacyTier.INTIMATE:
        if trace_log_path is not None:
            _append_trace_log(trace_log_path, fragment, reasoning)
        return ""
    return _truncate_reasoning(reasoning)


def _truncate_reasoning(text: str) -> str:
    """Truncate *text* to :data:`CLASSIFICATION_REASONING_MAX_CHARS`.

    The truncation marker is a single ``…`` so a downstream reader can
    tell the trace was cropped without parsing the byte length.
    """
    if len(text) <= CLASSIFICATION_REASONING_MAX_CHARS:
        return text
    return text[: CLASSIFICATION_REASONING_MAX_CHARS - 1] + "…"


def _append_trace_log(
    trace_log_path: Path,
    fragment: Fragment,
    reasoning: str,
) -> None:
    """Append a full reasoning trace to the intimate-tier log file.

    Failing to write the trace is logged at ``WARNING`` and the
    classification proceeds — losing the log entry costs observability,
    never a re-classification.

    Args:
        trace_log_path: Destination JSONL file.
        fragment: Source fragment for the ID + tier in the record.
        reasoning: Full reasoning text (un-truncated).
    """
    record = {
        "id": fragment.id,
        "tier": fragment.privacy_tier,
        "reasoning": reasoning,
    }
    try:
        with trace_log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError as exc:
        logger.warning(
            "[fragment=%s trace=%s] Could not append to classify-trace log: %s",
            fragment.id,
            trace_log_path,
            type(exc).__name__,
        )


def _read_fragment(md_file: Path) -> tuple[Fragment, str, dict[str, object]] | None:
    """Thin alias for :func:`creek.vault.reader.try_load_fragment`.

    Kept as a private name so existing patches in
    ``tests/test_classify_engine.py`` continue to target the engine
    module rather than the shared reader. The semantics are
    identical: ``None`` means "not a Creek fragment, silently skip",
    while real I/O failures propagate so the engine's outer
    ``except`` block can record them on
    :attr:`ClassifySummary.errors`.

    Args:
        md_file: Markdown file to load.

    Returns:
        ``(fragment, body, raw_metadata)`` for valid fragments, or
        ``None`` when the file is well-formed YAML but is **not** a
        Creek fragment.

    Raises:
        OSError: When the file cannot be opened.
        ValueError: When the YAML cannot be parsed.
        yaml.YAMLError: When the YAML parser rejects the document.
    """
    return try_load_fragment(md_file)


def _write_fragment(
    *,
    md_file: Path,
    fragment: Fragment,
    body: str,
    method: str,
    raw: dict[str, object],
    reasoning: str,
    provider: str | None = None,
) -> None:
    """Persist updated fragment metadata back to its file.

    Preserves the existing classification provenance keys so that
    ``classified_at`` reflects the most recent update and the prior
    ``method`` is replaced. The reasoning trace (FEAT-017) is stored
    in :data:`creek.classify.constants.CLASSIFICATION_REASONING_KEY`
    when non-empty, and removed from the frontmatter otherwise so an
    intimate-tier fragment never inherits a stale trace from a
    previous run at a different tier.

    Args:
        md_file: Destination file (rewritten in place).
        fragment: Updated fragment metadata.
        body: Markdown body to retain below the frontmatter.
        method: ``"llm"`` or ``"manual"``.
        raw: Original frontmatter dict — used to preserve any
            non-Fragment keys (e.g. operator-applied tags).
        reasoning: Per-FEAT-017 ``classification_reasoning`` value
            already truncated / tier-routed by :func:`_route_reasoning`.
            Empty string clears the field on disk.
        provider: The LLM provider behind an ``llm`` classification
            (e.g. ``anthropic`` / ``ollama``). Stamped as
            ``classification_provider`` for ``llm`` writes so a
            quality-aware re-run can tell local-LLM from cloud-LLM;
            cleared for ``manual`` so no stale value lingers.
    """
    _persist_verdict(md_file, fragment, body, raw, _stamp(method, provider, reasoning))


_STAMP_KEYS: Final[tuple[str, ...]] = (
    CLASSIFICATION_METHOD_KEY,
    CLASSIFIED_AT_KEY,
    CLASSIFICATION_PROVIDER_KEY,
    CLASSIFICATION_REASONING_KEY,
)
"""The keys that say who classified a note, when, and why."""


def _stamp(method: str, provider: str | None, reasoning: str) -> dict[str, object]:
    """Return the provenance of a verdict given now; a key it lacks is absent."""
    # BUG-002: route through the shared LA helper rather than calling
    # ``datetime.now(tz=LA_TZ)`` directly, so every classified_at
    # timestamp written to disk uses the same code path as every
    # other LA-anchored timestamp in the pipeline.
    stamp: dict[str, object] = {
        CLASSIFICATION_METHOD_KEY: method,
        CLASSIFIED_AT_KEY: now_la().isoformat(),
    }
    if method == LLM_METHOD and provider:
        stamp[CLASSIFICATION_PROVIDER_KEY] = provider
    if reasoning:
        stamp[CLASSIFICATION_REASONING_KEY] = reasoning
    return stamp


def _persist_verdict(
    md_file: Path,
    fragment: Fragment,
    body: str,
    raw: dict[str, object],
    stamp: dict[str, object],
) -> None:
    """Rewrite *md_file* with *fragment*'s fields and *stamp*, and nothing stale."""
    kept = {key: value for key, value in raw.items() if key not in _STAMP_KEYS}
    post = frontmatter.Post(content=body)
    post.metadata.update(kept | fragment.model_dump(mode="json") | stamp)
    atomic_rewrite_text(md_file, frontmatter.dumps(post))
    index_fragment_written(md_file)


def model_stamp(
    fragment: Fragment, *, reasoning: str, provider: str, vault_path: Path
) -> dict[str, object]:
    """Return what a note must carry for its classification to be kept (#2453).

    ``creek classify`` passes over a note stamped ``llm``. ``creek process``
    asks the same model and wrote only the answer, so the next pass asked again
    about every note.

    Args:
        fragment: The note as the model classified it.
        reasoning: The model's reasoning. An intimate note's goes to the trace
            log and not into the stamp.
        provider: Who answered, such as ``ollama``.
        vault_path: The vault's root.

    Returns:
        The provenance keys to write beside the fragment's own.
    """
    trace_log = vault_path.joinpath(
        *_PROCESSING_LOG_SUBDIR, CLASSIFY_TRACE_LOG_FILENAME
    )
    routed = _route_reasoning(
        fragment=fragment,
        reasoning=reasoning,
        method=LLM_METHOD,
        trace_log_path=trace_log,
    )
    return _stamp(LLM_METHOD, provider, routed)


def refile_verdict(md_file: Path, fragment: Fragment, stamp: dict[str, object]) -> None:
    """Write a new classification into a note the vault already holds.

    Args:
        md_file: The note.
        fragment: Its fields, classified.
        stamp: What :func:`model_stamp` made of the answer.

    Raises:
        OSError: When the note can't be read or written.
        ValueError: When its header can't be read.
    """
    loaded = try_load_fragment(md_file)
    if loaded is not None:
        _persist_verdict(md_file, fragment, loaded[1], loaded[2], stamp)


def _describe_llm_unavailability(provider: str) -> str:
    """Build a remediation hint for :class:`LLMProviderUnavailableError`.

    The hint is provider-specific so a first-time user can act on it
    without scrolling back through orchestrator WARNING logs. Anthropic
    needs two env vars (API key + consent); Ollama needs the local
    daemon to be reachable with the configured model installed.

    Args:
        provider: ``llm.provider`` from the loaded config.

    Returns:
        Human-readable sentence the CLI can render verbatim.
    """
    if provider == "anthropic":
        return (
            "set ANTHROPIC_API_KEY and CREEK_ANTHROPIC_CONSENT=1 to "
            "authorise sending fragment content to Anthropic's servers"
        )
    if provider == "ollama":
        return (
            "ensure the Ollama daemon is running at the URL configured under "
            "`llm.url` in creek_config.yaml and has the configured model installed"
        )
    return (
        "check the `llm.*` settings in creek_config.yaml and the "
        "provider-specific credentials / health-check requirements"
    )


def _record_llm_progress(progress_path: Path, fragment_id: str) -> None:
    """Append *fragment_id* to the per-vault LLM-progress checkpoint (OPS-001).

    The progress file is informational: the per-fragment frontmatter is
    the source of truth for "this was classified by the LLM". Failing
    to write the checkpoint is logged at ``WARNING`` and the
    classification proceeds — losing the line costs at most extra log
    output on the next run, never a re-classification.

    The parent directory is created up-front by :func:`run_classify`,
    so this writer never issues ``mkdir`` per fragment.

    Args:
        progress_path: Destination path under
            ``<vault>/00-Creek-Meta/Processing-Log/``.
        fragment_id: ID of the fragment just classified by the LLM.
    """
    try:
        with progress_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": fragment_id}) + "\n")
    except OSError as exc:
        # OPS-003: keep the fragment-id prefix so this WARNING is
        # grep-able alongside other per-fragment failures. ``checkpoint=``
        # rather than ``path=`` because the file path here is the
        # progress checkpoint, not the fragment's source — the OPS-003
        # convention reserves ``path=`` for ``source.original_file``.
        logger.warning(
            "[fragment=%s checkpoint=%s] "
            "Could not append to llm-progress checkpoint: %s",
            fragment_id,
            progress_path,
            type(exc).__name__,
        )
