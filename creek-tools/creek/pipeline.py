"""Pipeline orchestrator -- wire all Creek processing stages end-to-end.

The :class:`Pipeline` class initialises every subsystem (redaction, ingestion,
classification, linking, indexing) and executes them in sequence against a
source directory, producing a :class:`PipelineResult` with aggregate counts.

Processing is gated on user consent via :class:`~creek.consent.ConsentManager`:
if consent has not been recorded for a source, the pipeline skips ingestion.

The redaction stage is **fail-loud**: when ``redaction.enabled`` is true and
the scanner finds unresolved sensitive content, the pipeline raises
:class:`RedactionRequiredError` and refuses to ingest. The user must run
``creek redact --apply`` first. This trades a small ergonomic cost for the
guarantee that ``creek process`` can never silently leak secrets into the
vault.

The pipeline runs in three named passes (FEAT-005):

* **Pass 1 (deterministic, local):** redaction scan, ingestion, the
  privacy-tier pass, frontmatter generation. No network
  egress.
* **Pass 2 (local model-based):** embeddings, OCR, future Whisper. Local
  model inference; still no network egress.
* **Pass 3 (the configured model):** classification of every fragment, by
  the provider its privacy tier routes to (INTIMATE stays local).

Classification is the model's or nothing (#2157, epic #2155: "I'd rather fail
than pass on keywords and rules"). The keyword pass that used to run first and
decide which fragments the model saw, and the ``--no-llm`` flag that kept it
as the only pass, are deleted. A run with no reachable model ingests and
writes its fragments, tiered and unclassified, then stops before linking and
says so: :attr:`PipelineResult.classification_unavailable`.
"""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import BaseModel, Field

from creek.audit.yield_summary import (
    PreLLMYieldSummary,
    format_yield_line,
    write_yield_summary,
)
from creek.classify.classify_engine import (
    TierClassifiers,
    build_tier_classifiers,
    model_stamp,
    refile_verdict,
)
from creek.classify.llm import LLMClassifier
from creek.classify.llm.router import IntimateRoutingError
from creek.classify.praxis_writer import write_praxis_pages
from creek.classify.privacy_filter import tier_of
from creek.classify.privacy_pass import PRIVACY_TIER_KEY, assign_tier
from creek.classify.review import ReviewQueueGenerator
from creek.classify.short_chats import ChatNote, join, runs_to_join
from creek.config import CreekConfig
from creek.consent import ConsentManager
from creek.generate.indexes import IndexGenerator
from creek.ingest import INGESTOR_REGISTRY
from creek.ingest._detection import is_discord_companion, is_left_unread
from creek.ingest.already_filed import FiledNotes
from creek.ingest.base import (
    IngestedFragment,
    ParsedFragment,
    assemble_ingested_fragment,
)
from creek.ingest.file_readers import FileReaders
from creek.ingest.intake import SecretScan, take_in
from creek.ingest.kept_originals import keep_original
from creek.ingest.ledger import LedgerRecord
from creek.ingest.pipeline import run_ingestor
from creek.ingest.routing import SKIPPED_DIRECTORY_NAMES, Arbitration, arbitrate
from creek.ingest.source_memory import SourceMemory
from creek.link.cluster_names import cluster_namer_from_config
from creek.link.link_engine import LinkSummary, run_link
from creek.models import Fragment
from creek.redact.scanner import RedactionScanner
from creek.vault.mutations import hold_content_mutation
from creek.vault.writer import VaultWriter

logger = logging.getLogger(__name__)

_UNCLAIMED_LOG_SAMPLE: Final[int] = 10
"""How many unclaimed source paths to name in the warning log line.

The full list is always on :attr:`PipelineResult.unclaimed_sources`; the
log only samples it, so a source tree with thousands of unreadable files
cannot flood the console.
"""

_PROCESS_LINK_METHODS: Final[tuple[str, ...]] = ("eddies", "threads")
"""Linker stages ``creek process`` runs, in order — and why only these two.

**Why not all three.** ``creek link``'s ``embeddings`` method persists only
the *vector* parquet —
the resonance edges it counts are discarded, there is no ``Resonance``
writer anywhere in the codebase, and :class:`~creek.models.Fragment` has
no ``resonances`` field. Running it here would reproduce the very
overclaim #1303 is about, and ``find_resonances`` is additionally the
O(n^2) hotspot (#857/#858) that issue declares out of scope. The vector
cache it would have warmed is written by the eddies pass anyway.

**Why two calls and not one shared load.** The tuple is ordered and each
entry is a *separate* :func:`~creek.link.link_engine.run_link` call
precisely because ``run_link`` re-reads fragments from disk every time.
``_persist_fragment_link_updates`` rewrites frontmatter from the
in-memory model's full dump, so it overwrites *every* Fragment-owned key
— including the link list the other stage owns. A design that loaded the
corpus once and fed both detectors would have the second stage write
``eddies: []`` over the wiki-links the first stage had just persisted,
and it would still pass a page-existence assertion. The per-call reload
is the correctness boundary, guarded by the both-lists assertion in
``tests/e2e/test_full_pipeline_linking.py``.

Deliberately *not* ``creek.surface_modes.LINK_METHODS``: that tuple is
the ``creek link`` surface and must keep all four.
"""


# Map a ``creek sync`` source name -> the ingestor type it routes to.
_SYNC_INGEST_TYPE: dict[str, str] = {
    "journal": "markdown",
    "discord": "discord",
    "chatgpt": "chatgpt",
    "claude": "claude",
    "essays": "substack",
}


def sync_ingest_type(source: str) -> str:
    """Return the ingestor type a ``creek sync`` source routes to (#676)."""
    return _SYNC_INGEST_TYPE.get(source, source)


def resolve_tier_a_plan(source: str) -> list[str]:
    """Return the ordered Tier-A subcommand plan for *source* (#676).

    Tier A is the cheap, per-source pass: pull the source and incrementally
    ingest it. It does not classify: classification is a model's, and runs in
    Tier B (#2157 deleted the keyword pass Tier A used to run). This is a
    *plan* (an ordered list of human-readable step strings), which is all
    ``creek sync --tier A --dry-run`` prints. A bare ``creek sync --tier A``
    does not use this function at all: #678 shipped real execution, and the
    equivalent steps are run for real by
    :func:`~creek.cli._sync_run_tier_a`. Keep the two in step — this list is
    what the operator is shown when they ask what the tier *would* do.
    """
    if source == "gdrive":
        return ["pull", "ingest each new or changed file by its kind"]
    ingest_type = sync_ingest_type(source)
    return [
        "pull",
        f"ingest --type {ingest_type} --since <ledger>",
    ]


def resolve_tier_b_plan() -> list[str]:
    """Return the ordered Tier-B subcommand plan (#676).

    Tier B is the nightly, global pass: LLM classification then the expensive
    link + index rebuilds. Returned as an ordered list of step strings.
    """
    return ["classify --method llm", "link", "index"]


def _as_aware(value: datetime) -> datetime:
    """Return *value* as an aware datetime, assuming UTC when naive.

    UTC here is a **deferral, not a preference**, and the distinction is
    recorded because it is the one naive anchor #1115 deliberately did not
    fold onto :func:`creek.time.ensure_aware`. Everywhere else in the
    pipeline an offsetless timestamp is a Creek-written
    America/Los_Angeles wall clock that lost its offset in transit, and
    the LA anchor is the repair. The operands here are different: one side
    is the ``--since`` cutoff an *operator typed on the command line*,
    where UTC is a defensible reading, and the argument is parsed in
    ``creek/cli.py``, which is uncommitted operator work in progress that
    #1115 could not touch. Consolidating one end of a comparison without
    the other would be worse than leaving both.

    Pinned by ``tests/test_ingest_incremental.py::TestUnitIsChanged::
    test_since_naive_timestamp_is_utc_not_la``, which sits inside the
    7-8 h LA band so a later lane "finishing the sweep" gets a red test
    rather than a silent reversal. Its sibling
    ``test_since_naive_timestamp_assumed_utc`` does *not* discriminate the
    two anchors and cannot stand in for it.

    Args:
        value: A datetime that may be naive or timezone-aware.

    Returns:
        *value* unchanged when already aware, otherwise the same wall
        clock with UTC attached.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def unit_is_changed(
    timestamp: datetime,
    content_hash: str,
    record: LedgerRecord | None,
    since: datetime | None,
) -> bool:
    """Return whether a source unit should be (re)processed by incremental ingest.

    Two cursors, used by the two incremental modes (#677):

    * ``since`` given (``creek ingest --since``): a unit is changed when its
      timestamp is strictly newer than the cutoff (mtime-style, generalising
      the Drive mtime-skip to every file source). Naive timestamps are treated
      as UTC.
    * ``since`` is ``None`` (``--incremental``, ledger-driven): a unit is
      changed when the ledger has no record for it, or its recorded
      ``content_hash`` differs from *content_hash* — so a touch-without-edit
      (same hash) is still skipped.

    Args:
        timestamp: The source unit's timestamp (fragment mtime/authored time).
        content_hash: SHA-256 of the unit's current content.
        record: The prior ledger record for this unit, or ``None``.
        since: Explicit cutoff datetime, or ``None`` for ledger-driven mode.

    Returns:
        ``True`` when the unit should be processed; ``False`` to skip it.
    """
    if since is not None:
        return _as_aware(timestamp) > _as_aware(since)
    if record is not None:
        return record.content_hash != content_hash
    return True


class RedactionRequiredError(RuntimeError):
    """Raised when ``creek process`` finds unresolved redaction matches.

    The pipeline refuses to ingest until the user runs
    ``creek redact --apply --source <path>`` (or accepts the matches by
    setting ``redaction.dry_run: true``). Carrying the match count lets
    the CLI render an exact remediation message.

    Attributes:
        match_count: Number of unresolved redaction matches found.
        source_path: The source directory that was scanned.
    """

    def __init__(self, match_count: int, source_path: Path) -> None:
        """Build a fail-loud redaction error with a remediation hint.

        Args:
            match_count: Number of unresolved sensitive matches.
            source_path: Source directory the scanner walked.
        """
        self.match_count = match_count
        self.source_path = source_path
        super().__init__(
            f"Redaction scan found {match_count} unresolved match(es) in "
            f"{source_path}. Run `creek redact --apply --source "
            f"{source_path}` (or set redaction.dry_run: true to skip "
            "this gate) before re-running `creek process`."
        )


class SymlinkEscapedSourceError(RuntimeError):
    """Raised when the redaction scan declined to read part of the source tree.

    The read tools skip an escaping symlink; ``creek process`` refuses over
    it, and the asymmetry is the point (#1087).

    This was once the *only* containment check standing between an
    out-of-tree file and the vault, because the ingestor walks had none of
    their own. Since #1294 they do:
    :func:`creek._containment.assert_source_contained` gates
    ``Ingestor.ingest`` for every registered ingestor. This refusal is kept
    all the same, and is not redundant. It fires earlier — before any
    ingestor runs — and it carries the count of files the *scan* declined,
    which is the number an operator needs to distinguish one stale link
    from a whole unscanned subtree. Skipping here would still turn a
    blocked ingest into a silent partial one, with the gate that used to
    stop it reporting success.

    Attributes:
        skipped_count: Number of files the scan declined to read.
        source_path: The source directory that was scanned.
    """

    def __init__(self, skipped_count: int, source_path: Path) -> None:
        """Build a path-traversal refusal that names the offending tree.

        Args:
            skipped_count: Number of symlinked files the scan declined.
            source_path: Source directory the scanner walked.
        """
        self.skipped_count = skipped_count
        self.source_path = source_path
        super().__init__(
            f"Redaction scan declined to read {skipped_count} file(s) under "
            f"{source_path}: each is a symlink whose target resolves outside "
            "that tree, so the scanner could not check content that "
            "ingestion would still have read. Remove or re-point the "
            f"offending link(s) under {source_path} before re-running "
            "`creek process`."
        )


def _is_authored_content(path: Path, source_path: Path) -> bool:
    """Decide whether *path* is a file a user meant to have ingested.

    The exclusion contract behind
    :attr:`PipelineResult.unclaimed_sources`, kept deliberately narrow
    so the report stays trustworthy: directories are not files, and
    anything beneath a directory named in
    :data:`~creek.ingest.routing.SKIPPED_DIRECTORY_NAMES` or beneath a
    dot-directory is machinery. The test is on the *parent* directories
    only — a dotfile the user put in the source root is still their
    file, and gets reported.

    Args:
        path: Candidate path, anywhere under *source_path*.
        source_path: Root of the scanned source tree.

    Returns:
        ``True`` when *path* is a file worth reporting on.
    """
    if not path.is_file():
        return False
    return not any(
        part in SKIPPED_DIRECTORY_NAMES or part.startswith(".")
        for part in path.relative_to(source_path).parts[:-1]
    )


def _unclaimed_files(source_path: Path, seen: set[str]) -> list[str]:
    """List source files that no ingestor produced a fragment from.

    Args:
        source_path: Root of the scanned source tree.
        seen: Source paths every ingestor produced output for, taken
            before arbitration so a losing claimant still counts as
            having seen the file.

    Returns:
        Sorted absolute paths, excluding machinery per
        :func:`_is_authored_content`, the subscriber lists a notice counts, and
        the files that only name a Discord package's channels or repeat a
        ChatGPT export's conversations, which their readers do read.
    """
    # A document read out of an archive is recorded at ``<archive>/<member>``.
    read = seen | {str(parent) for path in seen for parent in Path(path).parents}
    return [
        str(path)
        for path in sorted(source_path.rglob("*"))
        if str(path) not in read
        and _is_authored_content(path, source_path)
        and not is_discord_companion(path)
        and not is_left_unread(path)
    ]


class PipelineResult(BaseModel):
    """Aggregate counts from a full pipeline run.

    Attributes:
        files_scanned: Number of source files scanned for sensitive data.
        fragments_created: Number of fragments this run brought in.
        updated: Notes rewritten because their file was edited (#2452), or
            because a newer Creek reads their export better (#2494).
        already_filed: Fragments of this source the vault already held, which
            were neither classified nor written again (#2417).
        messages_joined: Short chat messages this run joined with others
            before it classified them (ADR-0023). :attr:`fragments_created`
            counts the notes they became.
        notes_joined: How many notes they became.
        classifications_made: Number of fragments the model classified;
            the same count as :attr:`model_classified`.
        links_found: Link artefacts this run **persisted to the vault**:
            eddy pages written under ``03-Eddies/`` plus thread pages
            written under ``02-Threads/{Active,Dormant,Resolved}/``.
            Sourced from ``eddies_written``/``threads_written``, never
            from ``*_detected``, so a cluster the writer failed on is not
            reported as a success. It deliberately excludes resonance
            edges: ``creek process`` does not compute them, and
            nothing in this codebase can persist them (#1303). Before
            #1303 this field summed four in-memory counts and the whole
            graph was then discarded, so a large number meant nothing.
        link_summaries: Per-stage :class:`LinkSummary` objects, one per
            entry in :data:`_PROCESS_LINK_METHODS`, in execution order.
            Empty when the run had no fragments to link.
        indexes_generated: Number of index notes generated.
        model_classified: Fragments the model gave a verdict this run.
        local_model_processed: Pass-2 local-model work done by this run —
            in practice the embedding vectors the sentence-transformer
            actually computed. Fragments served from the embeddings
            parquet cache are *not* counted, so a re-run over an
            unchanged corpus honestly reports near-zero local-model work
            rather than re-billing the whole vault (#1303). Nothing adds
            an OCR count here today, despite Pass 2 nominally covering
            OCR; the field's older docstring claimed otherwise.
        unclassified: Fragments this run wrote without a verdict: a failed
            model call, no model at all, an INTIMATE fragment with no local
            route, or a ``human_review_sources`` fragment held for review.
        classification_unavailable: ``True`` when no model could classify
            at all. The run then wrote its fragments tiered and unclassified
            and stopped before linking; ``creek process`` exits non-zero
            with a "classification needs a model" message.
        model_failures: Fragments a reachable model was asked about and gave
            no verdict on (#2405). When it is every one asked,
            ``creek process`` exits non-zero.
        model_failure_reason: Why, from the last of them.
        praxis_pages_written: ``04-Praxis/`` pages written for ``explicit``
            fragments that had none (#2122), by the same post-pass
            ``creek classify`` runs.
        errors: Human-readable error messages collected from each stage.
            Each entry is prefixed with its source ingestor name so the
            user can trace the failure back to the offending file.
        notices: What the readers left out on purpose, once each (#2493).
        contested_sources: Absolute paths of source files that more than
            one ingestor produced fragments for. One ingestor's output
            was kept (see :mod:`creek.ingest.routing`); the rest was
            discarded before it reached the vault. Reported because a
            vault ingested before #1304 already holds the discarded
            ingestor's fragments and nothing removes them.
        unclaimed_sources: Absolute paths of source files that produced
            no fragments at all, under the exclusion contract in
            :meth:`Pipeline._record_source_coverage`. Surfaces a
            pre-existing silent drop rather than a new one.
    """

    files_scanned: int = 0
    fragments_created: int = 0
    updated: int = 0
    already_filed: int = 0
    messages_joined: int = 0
    notes_joined: int = 0
    classifications_made: int = 0
    links_found: int = 0
    link_summaries: list[LinkSummary] = Field(default_factory=list)
    indexes_generated: int = 0
    model_classified: int = 0
    local_model_processed: int = 0
    unclassified: int = 0
    classification_unavailable: bool = False
    model_failures: int = 0
    model_failure_reason: str = ""
    praxis_pages_written: int = 0
    errors: list[str] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)
    contested_sources: list[str] = Field(default_factory=list)
    unclaimed_sources: list[str] = Field(default_factory=list)


def _note_once(said: list[str], notices: list[str]) -> None:
    """Add to *said* each notice that is not in it.

    Two readers claim a ``.csv``, so both report the same files left out.

    Args:
        said: What the run will tell the owner; extended in place.
        notices: What one reader reported.
    """
    said.extend(notice for notice in notices if notice not in said)


def _classifier_for(
    tier_classifiers: TierClassifiers, fragment: Fragment
) -> LLMClassifier | None:
    """Return the classifier *fragment*'s tier routes to, or ``None``.

    Args:
        tier_classifiers: The run's per-tier classifiers.
        fragment: A tiered fragment.

    Returns:
        The classifier, or ``None`` for an INTIMATE fragment with no local
        route (the router refused; it is left unclassified, never sent).
    """
    try:
        return tier_classifiers.for_tier(tier_of(fragment))
    except IntimateRoutingError:
        return None


@dataclass
class _Incoming:
    """What a source brings, told apart by what the vault holds of it."""

    new: list[IngestedFragment] = field(default_factory=list)
    edited: list[IngestedFragment] = field(default_factory=list)
    filed: list[IngestedFragment] = field(default_factory=list)
    put_right: int = 0
    """How many of *filed* an older Creek had read wrongly (#2494)."""


def _writer_for(vault_path: Path) -> VaultWriter | None:
    """Return a writer, or ``None`` for a vault that is not set up yet.

    Such a vault holds nothing; writing to it is what reports that.
    """
    try:
        return VaultWriter(vault_path=vault_path)
    except FileNotFoundError:
        return None


def _sort_incoming(
    ingested: list[IngestedFragment],
    memory: SourceMemory,
    writer: VaultWriter | None,
    vault_path: Path,
) -> _Incoming:
    """Tell what a source brings that is new, edited, or already filed.

    A file the ledger holds is known by its name, so an edit is seen as one
    (#2452). Anything else is known by its text, and is recorded when found,
    so that its next edit is too.

    Args:
        ingested: Everything the source holds.
        memory: Which note each file became.
        writer: The run's vault writer, if the vault is set up.
        vault_path: The vault's root.

    Returns:
        The fragments, each under the id its note has.
    """
    if writer is None:
        return _Incoming(new=ingested)
    incoming = _Incoming()
    notes = FiledNotes(writer, vault_path)
    piles = {
        "gone": incoming.new,
        "edited": incoming.edited,
        "filed": incoming.filed,
    }
    for item in ingested:
        standing = memory.standing_of(item)
        if standing != "unknown":
            piles[standing].append(item)
            continue
        held = notes.put_right(item)
        if held is not None:
            incoming.put_right += 1
        else:
            held = notes.find(item.fragment, item.body)
        if held is None:
            incoming.new.append(item)
            continue
        item.fragment.id = held
        memory.remember(item)
        incoming.filed.append(item)
    return incoming


def _join_chats(incoming: _Incoming, result: PipelineResult) -> None:
    """Join the short chat messages a source brings before they are sorted.

    ``creek classify`` does this in the vault (ADR-0023). Here the messages have
    no files yet, so nothing has to be removed.

    Args:
        incoming: What the source brings. Its new notes are joined in place; the
            ones the vault holds already only keep apart what they stand between.
        result: Pipeline result; mutated with what was joined.
    """
    by_id = {item.fragment.id: item for item in incoming.new}
    held = [
        ChatNote(item.fragment, item.body, item.extra_frontmatter, held=True)
        for item in (*incoming.edited, *incoming.filed)
    ]
    new = [
        ChatNote(item.fragment, item.body, item.extra_frontmatter)
        for item in incoming.new
    ]
    for run in runs_to_join([*new, *held]):
        for note in run[1:]:
            del by_id[note.fragment.id]
        fragment, body, extra = join(run)
        by_id[run[0].fragment.id] = IngestedFragment(
            fragment=fragment, body=body, extra_frontmatter=extra
        )
        result.messages_joined += len(run)
        result.notes_joined += 1
    incoming.new = list(by_id.values())


class Pipeline:
    """Orchestrate the full Creek processing pipeline.

    Wires redaction, ingestion, classification, linking, and indexing
    stages together.  Handles gracefully the case where no ingestor is
    registered for a given source type (the INGESTOR_REGISTRY may be
    empty during the skeleton phase).

    Processing is gated on user consent: if a ``consent_manager`` is
    provided and consent has not been recorded for the source, the
    pipeline skips ingestion and downstream stages.

    Attributes:
        config: The Creek configuration governing all subsystems.
        scanner: The redaction scanner for PII detection.
        privacy_classifier: Assigns each fragment's privacy tier before the
            per-tier router reads it (#876).
        tier_classifiers: Per-tier LLM classifiers (#666/#706) — the fragment's
            privacy tier selects the provider so Intimate stays local.
        review_generator: Review queue generator for uncertain fragments.
        consent_manager: Optional consent manager for gating processing.
    """

    def __init__(
        self,
        config: CreekConfig,
        consent_manager: ConsentManager | None = None,
    ) -> None:
        """Initialise the pipeline and all subsystem components.

        Args:
            config: Top-level Creek configuration.
            consent_manager: Optional consent manager. When provided,
                ``run()`` checks for prior consent before ingesting.
        """
        self.config = config
        self.consent_manager = consent_manager
        self.scanner = RedactionScanner(config=config.redaction)
        # Issue #876: a freshly-ingested fragment is always ``unclassified``,
        # so without this the per-tier router below saw "not INTIMATE" for
        # every fragment and shipped journal entries to the cloud.
        # Per-tier routing (#666/#706): each fragment is classified by the
        # provider its privacy tier resolves to — Intimate stays local even when
        # ``classification`` is cloud. Building here is safe with any config:
        # build_tier_classifiers defers IntimateRoutingError (it never raises at
        # construction), so an all-cloud ``process`` run is fine.
        self.tier_classifiers = build_tier_classifiers(config)
        self.review_generator = ReviewQueueGenerator(config=config.classification)

    def run(self, source_path: Path, vault_path: Path) -> PipelineResult:
        """Execute the full pipeline from source to vault.

        If a ``consent_manager`` is configured and no prior consent exists
        for the source, ingestion and all downstream stages are skipped.
        Redaction scanning and index generation still run regardless.

        Stages:
            0. Consent check (if consent_manager configured)
            1. Redaction scan on source files
            2. Ingestion (discover ingestors for source type)
            3. Classification (tier -> model -> review queue); with no model
               the fragments are written unclassified and the run stops after 4
            4. Vault write (persist classified fragments + bodies)
               -- stages 2-4 hold the vault content-mutation lock (#2086)
            5. Linking (eddies then threads, each persisted to the vault;
               ``run_link`` takes the same lock itself, after it is released)
            6. Index generation

        Args:
            source_path: Directory containing source files to process.
            vault_path: Obsidian vault root to write results into.

        Returns:
            A :class:`PipelineResult` with aggregate counts.

        Raises:
            ContentMutationBusyError: When the content-mutation lock stayed
                held elsewhere past the bounded wait, at stages 2-4 (nothing
                written) or at stage 5 (stages 2-4 already wrote).
        """
        result = PipelineResult()

        # Stage 0: Consent check
        has_consent = self._check_consent(source_path)

        # Stage 1: Redaction scan
        files_scanned = self._run_redaction(source_path, result)
        result.files_scanned = files_scanned

        if not has_consent:
            logger.warning(
                "Consent not granted for %s — skipping ingestion.",
                source_path,
            )
            # Still run indexing on existing vault content
            index_count = self._run_indexing(vault_path, result)
            result.indexes_generated = index_count
            return result

        # Stages 2-4 under the content-mutation lock; released before stage 5.
        classified = self._ingest_classify_write(source_path, vault_path, result)
        if result.classification_unavailable:
            # #2157: no model, so nothing was classified. The fragments are on
            # disk, tiered; linking and indexing an unclassified corpus would
            # report work that is not there, so the run stops here and says so.
            self._emit_yield_summary(vault_path, result)
            return result

        # Stage 5: Linking
        fragments_only = [item.fragment for item in classified]
        summaries = self._run_linking(fragments_only, vault_path, result)
        result.link_summaries = summaries
        # ``*_written``, never ``*_detected``: a cluster the writer could
        # not materialise must not be reported as a persisted artefact.
        result.links_found = sum(
            summary.eddies_written + summary.threads_written for summary in summaries
        )

        # Stage 6: Indexing
        index_count = self._run_indexing(vault_path, result)
        result.indexes_generated = index_count

        # Stage 7: Pre-LLM yield summary (FEAT-005). Always emit — even on
        # consent-skipped runs the audit report wants a row, so callers
        # writing dashboards do not silently lose the bookkeeping.
        self._emit_yield_summary(vault_path, result)

        logger.info("Pipeline complete: %s", result)
        return result

    def _ingest_classify_write(
        self,
        source_path: Path,
        vault_path: Path,
        result: PipelineResult,
    ) -> list[IngestedFragment]:
        """Run stages 2-4 inside the vault content-mutation lock (#2086).

        Stage 4 writes ``01-Fragments``, the snapshot ``creek classify`` and
        ``creek link`` load and rewrite under
        :func:`~creek.vault.mutations.content_mutation_lock_path`, so the
        write must sit inside that boundary. Stages 2 and 3 sit inside it too,
        as the load half of the same load-to-write window the module
        docstring of :mod:`creek.vault.mutations` describes: they build
        exactly what stage 4 writes, and stage 3 also writes the review queue
        for those fragments into the vault.

        The hold ends here, before stage 5. :func:`run_link` takes the same
        lock itself and the lock is not reentrant, so a hold that spanned
        stage 5 would make every run wait out the bound and fail. None of
        stages 2-4 takes the lock: stage 3 classifies in-process and never
        calls :func:`~creek.classify.classify_engine.run_classify`.

        Args:
            source_path: Directory containing source files to process.
            vault_path: Obsidian vault root to write results into.
            result: Pipeline result; mutated with the stage counts and errors.

        Returns:
            The fragment+body bundles of this source the vault now holds, an
            edited one that was classified again counted twice. Only whether
            there are any matters: the link stage reads the vault itself.

        Raises:
            ContentMutationBusyError: When another writer held the lock past
                the bounded wait; stages 2-4 did not run and nothing was
                written.
        """
        with hold_content_mutation(vault_path):
            # Stage 2: Ingestion
            writer = _writer_for(vault_path)
            memory = SourceMemory(writer, vault_path, source_path)
            readers = FileReaders(writer, vault_path) if writer is not None else None
            ingested = self._run_ingestion(source_path, result, memory, readers, writer)
            incoming = _sort_incoming(ingested, memory, writer, vault_path)
            if self.config.classification.join_short_chats:
                _join_chats(incoming, result)
            result.fragments_created = len(incoming.new)
            result.updated += incoming.put_right
            result.already_filed = len(incoming.filed) - incoming.put_right
            reread = self._rewrite_edited(incoming.edited, memory, result)

            # Stage 3: Classification, of what the vault does not hold yet and
            # what an edit changed. The writer would keep any other filed note
            # as it is and drop a new answer.
            unread = incoming.new + reread
            answered = self._run_classification(unread, vault_path, result)
            if ingested and not unread:
                # Still the answer to "can this vault be linked?" on a second
                # run made because the first one had no model.
                result.classification_unavailable = not self._model_available()
            result.classifications_made = result.model_classified

            # Stage 4: Vault write -- persist classified fragments+bodies.
            classified = answered[: len(incoming.new)]
            self._write_to_vault(classified, vault_path, result, memory)
            self._refile_edited(answered[len(incoming.new) :], writer, result)

            # Stage 4b (#2122): the explicit verdicts stage 3 stamped become
            # 04-Praxis pages, in the same locked window as their sources.
            praxis = write_praxis_pages(vault_path)
            result.praxis_pages_written = praxis.written
            result.errors.extend(praxis.errors)
        return answered + incoming.edited + incoming.filed

    def _emit_yield_summary(
        self,
        vault_path: Path,
        result: PipelineResult,
    ) -> None:
        """Persist a one-line yield summary to ``run-summary.jsonl``.

        Failure to write the summary must NOT abort the pipeline — the
        audit substrate is observability, not a precondition for the
        run. We log the exception and move on. The line itself is also
        logged at INFO so operators reading stdout still see the yield.

        Args:
            vault_path: Vault root the run wrote into.
            result: Populated pipeline result with yield counts.
        """
        summary = PreLLMYieldSummary(
            run_id=uuid.uuid4().hex,
            model_classified=result.model_classified,
            local_model_processed=result.local_model_processed,
            unclassified=result.unclassified,
            classification_unavailable=result.classification_unavailable,
        )
        try:
            write_yield_summary(vault_path=vault_path, summary=summary)
        except OSError:
            logger.exception(
                "Failed to write the run yield summary under %s",
                vault_path,
            )
        logger.info(format_yield_line(summary))

    def _check_consent(self, source_path: Path) -> bool:
        """Check if consent has been granted for the given source.

        If no consent_manager is configured, consent is assumed.

        The returned bool no longer carries every outcome, and that is
        the point. An I/O failure reading the consent log raises rather
        than returning ``False``, so fail-closed behaviour is now
        enforced *by the type*: a destroyed or unreadable record can no
        longer reach :meth:`run`'s ``if not has_consent:`` branch (skip
        ingestion, still index) and masquerade there as a deliberate
        operator refusal. The run aborts instead.

        One residual ambiguity is honest and remains: a *corrupt*
        (unparsable) log is quarantined rather than raised on, so it
        legitimately still yields ``False`` and still takes that
        branch. What distinguishes "the record was destroyed" from
        "consent was never granted" in that single case is out-of-band
        — the WARNING the quarantine emits, which names both the
        original and the quarantine path, plus the
        ``consent-log.json.corrupt-<timestamp>-<rand>`` artifact left
        on disk for inspection.

        Args:
            source_path: The source directory to check consent for.

        Returns:
            ``True`` if consent exists or no consent_manager is set;
            ``False`` when consent was never recorded, or when the log
            was corrupt and has been quarantined.

        Raises:
            ConsentLogUnavailableError: When the consent log cannot be
                read — an unreadable file, an unreadable parent
                directory, or a directory sitting at the log path. This
                aborts the run instead of being downgraded to a bool.
        """
        if self.consent_manager is None:
            return True

        return self.consent_manager.check_consent(
            source_type="pipeline",
            source_path=str(source_path),
        )

    def _run_redaction(self, source_path: Path, result: PipelineResult) -> int:
        """Scan source files for sensitive data and abort if any are found.

        When ``redaction.enabled`` is true and the scanner reports any
        unresolved matches, this method raises
        :class:`RedactionRequiredError` rather than ingest sensitive
        content into the vault. Set ``redaction.dry_run: true`` to keep
        the scan informational (matches are logged but the pipeline
        proceeds); the documented remediation is to run
        ``creek redact --apply`` first.

        A source tree holding a symlink whose target escapes it is refused
        outright via :class:`SymlinkEscapedSourceError` — before the
        ``dry_run`` arm, because a path-traversal guard admits no waiver and
        the scan came back clean only because it declined to look. Setting
        ``redaction.enabled: false`` still bypasses this whole stage, symlink
        check included — but no longer bypasses containment: since #1294 the
        ingestors refuse such a tree themselves, so the posture no longer
        depends on a config toggle. What ``redaction.enabled: false`` now
        costs is the PII scan, not the path-traversal guard.

        Args:
            source_path: Directory to scan.
            result: Pipeline result (unused directly but kept for symmetry).

        Returns:
            Number of files scanned.

        Raises:
            SymlinkEscapedSourceError: When the scan declined to read any
                file because its symlink target escapes *source_path*.
            RedactionRequiredError: When matches are found and
                ``redaction.dry_run`` is false.
        """
        if not source_path.exists():
            logger.warning("Source path does not exist: %s", source_path)
            return 0

        files = list(source_path.rglob("*"))
        file_count = sum(1 for f in files if f.is_file())

        if not self.config.redaction.enabled:
            return file_count

        summary = self.scanner.scan_batch(source_path)

        if summary.files_skipped_symlink:
            logger.error(
                "Redaction scan declined to read %d file(s) in %s whose "
                "symlink targets escape it; refusing to ingest past an "
                "unscanned file.",
                summary.files_skipped_symlink,
                source_path,
            )
            raise SymlinkEscapedSourceError(
                summary.files_skipped_symlink,
                source_path,
            )

        # A list no reader will open is no reason to stop (#2493).
        matches = [
            match for match in summary.matches if not is_left_unread(match.file_path)
        ]
        if not matches:
            return file_count

        if self.config.redaction.dry_run:
            logger.warning(
                "Redaction scan found %d potential PII match(es) "
                "(dry_run=true; pipeline will continue without applying)",
                len(matches),
            )
            return file_count

        logger.error(
            "Redaction scan found %d unresolved match(es) in %s; "
            "refusing to ingest until they are applied.",
            len(matches),
            source_path,
        )
        raise RedactionRequiredError(len(matches), source_path)

    def _run_ingestion(
        self,
        source_path: Path,
        result: PipelineResult,
        memory: SourceMemory,
        readers: FileReaders | None = None,
        writer: VaultWriter | None = None,
    ) -> list[IngestedFragment]:
        """Run every ingestor, then keep one ingestor's output per source file.

        Each entry in :data:`INGESTOR_REGISTRY` still sees the whole
        source tree, because several ingestors identify their input by
        sniffing its structure or content rather than by its extension —
        a Discord export is a directory shape, a ChatGPT export is a
        particular JSON envelope — and no dispatch table can express
        that. What changed in issue #1304 is what happens next: the
        collected fragments are arbitrated by
        :func:`creek.ingest.routing.arbitrate`, so a file claimed by two
        ingestors is written to the vault once, by the higher-priority
        one, instead of twice.

        Arbitration is on **written output**, not on parsing: contested
        text files are still parsed by every claimant, and the losers'
        fragments are discarded before assembly. That ordering is
        deliberate — an ingestor that discovered a file but failed to
        parse it forfeits, so a malformed spreadsheet still reaches the
        vault as text instead of vanishing. See
        :mod:`creek.ingest.routing` for the priority order and the
        reasoning behind each contested extension.

        The steps:

        1. Call ``ingest()`` on every registered ingestor.
        2. Forward **every** ingestor's errors onto
           :attr:`PipelineResult.errors`, prefixed with its registry key
           — including the losers', so arbitration never suppresses a
           failure report.
        3. Arbitrate, recording the contested paths on
           :attr:`PipelineResult.contested_sources` and any file no
           ingestor claimed on :attr:`PipelineResult.unclaimed_sources`.
        4. Assemble each surviving fragment into an
           :class:`IngestedFragment` carrying a deterministic ``frag-``
           ID and the converted body.
        5. Treat per-fragment assembly failures as recoverable: the
           failure is recorded on ``result.errors`` and skipped, rather
           than aborting the whole pipeline.

        Step 4 also has *memory* record where each fragment came from, without
        the host's own path (#1575), and which ledger knows its file (#2452).

        Args:
            source_path: Directory containing source files.
            result: Pipeline result; mutated to collect error messages,
                contested paths and unclaimed paths.
            memory: Which note each file became.
            readers: Which ingestor already filed a file in this vault, if it
                is set up. That one reads it again (#2474).
            writer: The run's vault writer, if the vault is set up. A copy of
                each picture and scan is kept beside its note (#2436).

        Returns:
            List of :class:`IngestedFragment` ready for classification
            and vault writing, with duplicates already removed — so
            ``len()`` of it is an honest fragment count.
        """
        if not INGESTOR_REGISTRY:
            logger.warning(
                "No ingestors registered -- ingestion stage skipped. "
                "Register concrete ingestors in creek.ingest.INGESTOR_REGISTRY."
            )
            return []

        claims: dict[str, list[ParsedFragment]] = {}
        for name, ingestor_cls in INGESTOR_REGISTRY.items():
            logger.info("Running ingestor: %s", name)
            # ``self.config.ocr`` rather than nothing: ``creek process``
            # reaches the image ingestor through this loop, so leaving it
            # un-threaded would honour ``ocr.enabled`` on ``creek ingest``
            # and ignore it here — half a fix, and the half that is silent
            # (#1517).
            ingest_result = run_ingestor(
                ingestor_cls,
                source_path,
                ocr=self.config.ocr,
                encodings=self.config.pinned_encodings(),
                discord=self.config.cleaning.discord,
            )
            for err in ingest_result.errors:
                result.errors.append(f"[{name}] {err}")
            claims[name] = ingest_result.fragments.copy()
            _note_once(result.notices, ingest_result.notices)

        arbitration = arbitrate(claims, readers.of if readers is not None else None)
        self._record_source_coverage(source_path, claims, arbitration, result)

        scan = SecretScan(self.config.redaction)
        ingested: list[IngestedFragment] = []
        for name, fragments in arbitration.winners.items():
            for parsed in fragments:
                try:
                    assembled = take_in(assemble_ingested_fragment(parsed), scan)
                    memory.introduce(name, parsed, assembled.fragment)
                    ingested.append(
                        keep_original(
                            assembled, parsed.source_path, writer, result.errors
                        )
                    )
                except (KeyError, ValueError) as exc:
                    # Surface contract / validation failures as user-visible
                    # errors instead of silently dropping the fragment.
                    result.errors.append(
                        f"[{name}] failed to assemble fragment from "
                        f"{parsed.source_path}: {exc}",
                    )
                    logger.exception(
                        "Failed to assemble fragment from %s",
                        parsed.source_path,
                    )

        return ingested

    @staticmethod
    def _record_source_coverage(
        source_path: Path,
        claims: dict[str, list[ParsedFragment]],
        arbitration: Arbitration,
        result: PipelineResult,
    ) -> None:
        """Record which source files were contested and which went unclaimed.

        Both lists are diagnostics, not control flow — nothing is
        skipped, deleted or retried on the strength of them.

        *Contested* paths are the migration story for issue #1304. A
        vault ingested before that change already holds the losing
        ingestor's fragment, and nothing here removes it or ever
        re-derives it: fragment ids hash source path, timestamp and
        content, and the two ingestors disagree on the latter two, so
        the survivor resolves to its own pre-existing id and the loser's
        file is simply left behind. ``creek process`` looks for such
        strays when a run has a contested path, and says so if it finds any.

        *Unclaimed* paths are files no ingestor produced anything from.
        The exclusion contract, deliberately narrow: directories are not
        files; anything under a directory named in
        :data:`~creek.ingest.routing.SKIPPED_DIRECTORY_NAMES` or under a
        dot-directory is machinery rather than authored content. Note
        this reports a pre-existing gap rather than a new one — a plain
        ``.json`` that is not a chat export has always yielded nothing,
        because the sniffers reject it and ``GenericIngestor`` excludes
        the extension.

        Args:
            source_path: Root of the scanned source tree.
            claims: Every ingestor's fragments *before* arbitration — a
                loser still proves the file was seen.
            arbitration: The resolved claims.
            result: Pipeline result; mutated in place.
        """
        result.contested_sources = list(arbitration.contested)

        if not source_path.is_dir():
            return
        seen = {
            fragment.source_path
            for fragments in claims.values()
            for fragment in fragments
        }
        unclaimed = _unclaimed_files(source_path, seen)
        result.unclaimed_sources = unclaimed
        if unclaimed:
            logger.warning(
                "%d source file(s) produced no fragments -- no ingestor "
                "claimed them: %s",
                len(unclaimed),
                ", ".join(unclaimed[:_UNCLAIMED_LOG_SAMPLE]),
            )

    def _run_classification(
        self,
        ingested: list[IngestedFragment],
        vault_path: Path,
        result: PipelineResult,
    ) -> list[IngestedFragment]:
        """Tier every fragment, then send each to the model, or none of them.

        Classification is the model's or nothing (#2157). Every fragment
        whose source is not in ``human_review_sources`` is sent to the
        provider its privacy tier routes to; a failed call leaves it
        unclassified. The keyword pass that used to classify first, and
        decide from its own confidence which fragments the model saw, is
        deleted. When no model can run at all the fragments are still
        tiered and written, unclassified, and
        :attr:`PipelineResult.classification_unavailable` is set so the run
        stops before linking.

        Every fragment is stamped with a real privacy tier before the
        dispatch (#876), because the per-tier router reads that tier to keep
        Intimate content off cloud providers and a freshly-ingested fragment
        carries none. An INTIMATE fragment with no local route is left
        unclassified rather than sent anywhere.

        The praxis-potential and audience axes are judgments, so only the
        model writes them (#2158).

        Classification operates on the inner :class:`Fragment`; the body
        is preserved unchanged on the returned :class:`IngestedFragment`.

        Args:
            ingested: Ingested fragment+body bundles to classify.
            vault_path: Vault path for writing the review queue.
            result: Pipeline result; mutated with ``model_classified``,
                ``unclassified`` and ``classification_unavailable``.

        Returns:
            List of :class:`IngestedFragment` items, classified or not.
        """
        if not ingested:
            logger.info("No fragments to classify.")
            return []

        available = self._model_available()
        result.classification_unavailable = not available
        if not available:
            logger.warning(
                "Classification needs a model and none is reachable; "
                "fragments are written unclassified."
            )
        classified: list[IngestedFragment] = []
        for item in ingested:
            # Issue #876: a real privacy tier is needed BEFORE ``for_tier``
            # picks a provider (Intimate-never-cloud, ADR-0003). Intake has
            # normally filed one already; a recorded tier is never changed.
            raw: dict[str, object] = {PRIVACY_TIER_KEY: item.fragment.privacy_tier}
            frag = assign_tier(item.fragment, raw)
            frag, stamp = self._model_verdict(
                frag, item.body, vault_path, result, available=available
            )
            # ``extra_frontmatter`` is carried through, not rebuilt: it is
            # provenance the ingestor already resolved (#1392).
            classified.append(
                IngestedFragment(
                    fragment=frag,
                    body=item.body,
                    extra_frontmatter=item.extra_frontmatter | stamp,
                ),
            )

        self.review_generator.generate_queue(
            [item.fragment for item in classified],
            vault_path,
        )
        return classified

    def _model_available(self) -> bool:
        """Return whether the non-intimate classification model can run.

        Returns:
            ``True`` when the provider the ``classification`` stage routes
            OPEN and PERSONAL fragments to is reachable.
        """
        return bool(self.tier_classifiers.non_intimate.available)

    def _model_verdict(
        self,
        fragment: Fragment,
        content: str,
        vault_path: Path,
        result: PipelineResult,
        *,
        available: bool,
    ) -> tuple[Fragment, dict[str, object]]:
        """Return the model's classification of *fragment*, or *fragment* as is.

        Left unclassified: every fragment when no model is *available*, a
        ``human_review_sources`` fragment (held for a person, never sent),
        an INTIMATE fragment with no local route, and a failed call.

        Args:
            fragment: The tiered fragment.
            content: Its markdown body.
            vault_path: The vault's root, where an intimate note's reasoning
                is logged.
            result: Mutated with ``model_classified``, ``unclassified`` and
                the model's failures.
            available: Whether a model can run at all this pass.

        Returns:
            The classified fragment and the stamp that says a model classified
            it (#2453), or *fragment* unchanged and no stamp.
        """
        review = self.config.classification.human_review_sources
        held = fragment.source.platform in review
        classifier = (
            _classifier_for(self.tier_classifiers, fragment)
            if available and not held
            else None
        )
        if classifier is None:
            result.unclassified += 1
            return fragment, {}
        outcome = classifier.classify_with_reasoning(fragment, content=content)
        if not outcome.succeeded:
            result.unclassified += 1
            result.model_failures += 1
            result.model_failure_reason = outcome.failure
            return fragment, {}
        result.model_classified += 1
        return outcome.fragment, model_stamp(
            outcome.fragment,
            reasoning=outcome.reasoning,
            provider=classifier.config.provider,
            vault_path=vault_path,
        )

    def _rewrite_edited(
        self,
        edited: list[IngestedFragment],
        memory: SourceMemory,
        result: PipelineResult,
    ) -> list[IngestedFragment]:
        """Put each edited file's text into its note (#2452).

        Args:
            edited: The notes whose files say something else now.
            memory: Which note each file became.
            result: Mutated with ``updated`` and any errors.

        Returns:
            The notes the model has to read again: those the edit changed by
            more than ``reclassify_on_edit_threshold`` allows, and any that
            were never classified.
        """
        threshold = self.config.classification.reclassify_on_edit_threshold
        reread: list[IngestedFragment] = []
        for item in edited:
            try:
                note = memory.rewrite(item, threshold)
            except (OSError, ValueError) as exc:
                result.errors.append(f"[vault-writer] {item.fragment.id}: {exc}")
                logger.exception("Failed to update fragment %s", item.fragment.id)
                continue
            result.updated += 1
            if note is not None:
                reread.append(IngestedFragment(fragment=note, body=item.body))
        return reread

    @staticmethod
    def _refile_edited(
        answered: list[IngestedFragment],
        writer: VaultWriter | None,
        result: PipelineResult,
    ) -> None:
        """Write the model's new answers into the notes that were edited.

        Args:
            answered: The notes sent to the model again. One it gave no answer
                for carries no stamp, and is left for the next pass.
            writer: The run's vault writer.
            result: Mutated with any errors.
        """
        for item in answered:
            path = None if writer is None else writer.find_fragment(item.fragment.id)
            if path is None or not item.extra_frontmatter:
                continue
            try:
                refile_verdict(path, item.fragment, item.extra_frontmatter)
            except (OSError, ValueError) as exc:
                result.errors.append(f"[vault-writer] {item.fragment.id}: {exc}")
                logger.exception("Failed to reclassify %s", item.fragment.id)

    def _write_to_vault(
        self,
        classified: list[IngestedFragment],
        vault_path: Path,
        result: PipelineResult,
        memory: SourceMemory | None = None,
    ) -> None:
        """Persist classified fragments to the vault, body and all.

        Each fragment is written via :class:`VaultWriter`, which routes
        to the correct ``01-Fragments/<subfolder>/`` directory based on
        the fragment's source platform. Idempotency is enforced by the
        writer's existing ID-based duplicate detection: re-running the
        pipeline against the same source produces zero new files.

        Failures are appended to :attr:`PipelineResult.errors` so the
        user can see which fragments were not persisted.

        Args:
            classified: Classified fragment+body bundles.
            vault_path: Root of the Obsidian vault to write into.
            result: Pipeline result; mutated to collect error messages.
            memory: Told which note each file became, once it is written.
        """
        if not classified:
            return

        try:
            writer = VaultWriter(vault_path=vault_path)
        except FileNotFoundError as exc:
            result.errors.append(f"[vault-writer] {exc}")
            logger.exception("Vault writer initialisation failed")
            return

        for item in classified:
            try:
                # Forwarded so `creek process` writes the same frontmatter
                # `creek ingest` does for the same source (#1392); the
                # allowlist upstream decides which keys exist at all.
                writer.write_fragment(
                    item.fragment,
                    body=item.body,
                    extra_frontmatter=item.extra_frontmatter,
                )
                if memory is not None:
                    memory.remember(item)
            except (OSError, KeyError) as exc:
                # OSError covers filesystem-level failures (permissions,
                # disk full). KeyError covers a missing platform mapping —
                # ``_PLATFORM_SUBFOLDER`` is enforced as total by a unit
                # test, but if a future enum value slips through review
                # the writer's bare ``dict[]`` access would otherwise
                # crash the whole run. Record either as a per-fragment
                # error and keep processing the rest.
                result.errors.append(
                    f"[vault-writer] failed to write {item.fragment.id}: {exc}",
                )
                logger.exception(
                    "Failed to write fragment %s to vault",
                    item.fragment.id,
                )

    def _run_linking(
        self,
        fragments: list[Fragment],
        vault_path: Path,
        result: PipelineResult,
    ) -> list[LinkSummary]:
        """Run — and persist — the link stage over the vault.

        Delegates to :func:`~creek.link.link_engine.run_link`, the same
        entry point ``creek link`` uses, once per entry in
        :data:`_PROCESS_LINK_METHODS`. Before #1303 this stage ran a
        second, count-only orchestrator that wrote nothing at all.

        **Scope is the whole vault, not just this run's fragments.**
        ``run_link`` re-reads ``01-Fragments/`` itself, so a freshly
        ingested note can join an eddy of notes ingested months ago —
        which is the only way membership-derived cluster ids stay
        coherent. The *fragments* argument is therefore a trigger, not an
        input set: an empty list short-circuits so a run that ingested
        nothing never re-clusters the corpus. The accepted cost is one
        DBSCAN pass plus one union-find pass per ``creek process``,
        i.e. exactly ``creek link --method eddies`` followed by
        ``--method threads``, with no ``find_resonances``.

        Pass-2 accounting is now honest: ``local_model_processed`` is
        bumped by the vectors the model actually computed, not by the
        fragment count. The second ``run_link`` call reads the parquet
        the first one wrote, so it contributes ``0`` and there is no
        double count.

        Args:
            fragments: Classified fragments from this run. Used only to
                decide whether there is anything to link.
            vault_path: Vault root to link over and write into.
            result: Pipeline result; mutated to record
                ``local_model_processed``.

        Returns:
            One :class:`LinkSummary` per method, in execution order, or
            an empty list when there was nothing to link.
        """
        if not fragments:
            logger.info("No fragments to link.")
            return []

        summaries: list[LinkSummary] = []
        for method in _PROCESS_LINK_METHODS:
            summary = run_link(
                vault_path=vault_path,
                config=self.config,
                method=method,
                rebuild=False,
                namer=cluster_namer_from_config(self.config),
            )
            result.local_model_processed += summary.fragments_embedded
            summaries.append(summary)
        return summaries

    def _run_indexing(self, vault_path: Path, result: PipelineResult) -> int:
        """Generate Dataview index notes in the vault.

        Args:
            vault_path: Vault root for index generation.
            result: Pipeline result (unused directly but kept for symmetry).

        Returns:
            Number of index files generated.
        """
        generated = IndexGenerator(vault_path=vault_path).generate_all()
        return len(generated)
