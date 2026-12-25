"""Vault-scanning compost detection: the engine behind ``creek compost scan``.

Four invariants shape the design, and each is pinned by a test in
``tests/test_compost_scan.py``:

**A model reads the notes.** Whether a note is about something its writer gave
up is a judgment, so with a model every admitted fragment is asked about
(#2479). Until then a similarity gate chose which to ask about, and it let
through almost none: twelve made-up notes about abandoned plans scored 0.17 to
0.38 against its floor of 0.6, and ordinary notes scored the same.

**The similarity gate never gets the last word.** It is what is left without a
model (``--no-llm``), and all it finds goes to the operator review queue,
never to canonical compost. An embedding hit is a suspicion, not a finding.

**Intimate content never reaches the verifier, or the vault.**
``skip_intimate`` is forced on rather than plumbed through
:class:`~creek.config.CompostConfig`, so no config edit or flag can send
intimate fragment bodies to a cloud provider. ``creek/cli.py``'s
``_build_compost_verifier`` carries a durable caveat about exactly this call
site; ``creek.cli._build_scan_verifier`` is the tier-aware builder that caveat
asks for. Two things widen that guarantee past egress (issue #1311):
:meth:`~creek.generate.compost.CompostTracker._screen` removes withheld
fragments at the detection boundary, so they reach the *note writer* no more
than they reach the verifier; and :func:`_load_fragments` re-derives each
tier from raw frontmatter, so a note that declares no tier at all fails
closed to ``intimate`` instead of inheriting the model's ``unclassified``
default.

**Costs are quoted before they are incurred, and paid once.** The number of
calls is known, and can be refused, before the first one goes out. A note the
model said no about is remembered by its text
(:mod:`creek.generate.judged_ledger`) and not asked about again until it
changes. What has been judged is kept as it goes, so a scan that is stopped
picks up where it left off.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import frontmatter
from pydantic import ValidationError

from creek._containment import vault_markdown
from creek.classify.privacy_filter import raw_privacy_tier
from creek.generate.compost import (
    CANONICAL_RELDIR,
    CompostTracker,
    _recorded_compost_source,
    _unwrap_source_id,
)
from creek.generate.compost_verifier import CompostNotJudgedError, CompostVerdict
from creek.generate.judged_ledger import read_ledger, text_digest, write_ledger
from creek.models import Thread
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, iter_vault_fragments

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime
    from pathlib import Path

    from creek.config import CompostConfig
    from creek.generate.compost import CompostCandidate
    from creek.generate.compost_verifier import SupportsVerifyCompost
    from creek.models import Fragment

logger = logging.getLogger(__name__)

_FRAGMENTS_RELDIR: str = "01-Fragments"
"""Vault-relative folder the scan reads fragments from."""

_THREADS_RELDIR: str = "02-Threads"
"""Vault-relative folder the scan reads threads from."""

_JUDGED_LEDGER: str = "compost-judgments.json"
"""The ledger of fragments a model said are not given up (#2479)."""

MAX_FAILURES_IN_A_ROW: int = 3
"""How many notes in a row may go unanswered before a scan stops.

One slow note is worth skipping. Three in a row is a model that isn't there,
and a vault's worth of timeouts would take days.
"""


@dataclass(frozen=True)
class CompostScanPlan:
    """Pre-flight estimate of the work a scan will do.

    Produced before any verification request is made, so an operator can see
    the cost and bail.

    Attributes:
        fragment_candidates: Fragments to ask the model about or, without
            one, those that cleared the embedding gate. Fragments already
            composted, or already answered about, are not counted.
        thread_candidates: Dormant or resolved threads found.
        project_candidates: Tagged projects that have fallen silent.
        llm_calls: Verification requests the scan will issue — equal to
            ``fragment_candidates`` when a verifier is wired, otherwise 0.
            Thread and project detection is deterministic and never calls
            an LLM.
    """

    fragment_candidates: int
    thread_candidates: int
    project_candidates: int
    llm_calls: int


@dataclass(frozen=True)
class CompostScanResult:
    """Outcome of one :func:`run_compost_scan` invocation.

    Attributes:
        plan: The pre-flight estimate the run was based on.
        composted: Paths of notes written to :data:`CANONICAL_RELDIR`.
        review_queued: Paths of notes written to the review queue.
        skipped_existing: Candidates dropped because the vault already
            holds a compost note for that source — the idempotency count.
        skipped_judged: Fragments not asked about again, because the model
            already said no and they have not changed.
        unread: Fragments the model gave no usable answer about. Nothing is
            recorded of them, so the next scan asks again.
    """

    plan: CompostScanPlan
    composted: list[Path] = field(default_factory=list)
    review_queued: list[Path] = field(default_factory=list)
    skipped_existing: int = 0
    skipped_judged: int = 0
    unread: int = 0


def _safe_post(md_file: Path) -> frontmatter.Post | None:
    """Return a parsed frontmatter post, or ``None`` when it will not parse."""
    try:
        return frontmatter.load(str(md_file))
    except FRONTMATTER_LOAD_ERRORS:
        logger.debug("Skipping unreadable markdown file: %s", md_file)
        return None


def load_composted_source_ids(
    vault_path: Path,
    *,
    review_queue_relpath: str,
) -> set[str]:
    """Return every source ID the vault already holds a compost note for.

    Spans both the canonical folder and the review queue: a candidate
    awaiting operator triage has already been surfaced, so re-filing it on
    the next scan would duplicate work and re-spend an LLM call. Notes that
    are unreadable, are not ``type: compost``, or carry none of the source
    keys are ignored — which is how the ``_Compost-Report.md`` shell
    (``type: compost-report``) stays out of the index.

    Per-note extraction is delegated to
    ``creek.generate.compost._recorded_compost_source``, which lives beside
    the metadata writer so reader and writer cannot drift (#1334). It yields
    the ``(source key, raw value)`` *pair*; this index projects that down to
    the unwrapped id, because the unwrapped id is what
    :func:`run_compost_scan` filters candidates on. The pair matters to the
    writer, which must not let a project tagged ``X`` land on the note
    recording fragment ``X``. Flattening it here keeps this function's
    long-standing contract — including its long-standing blind spot, that a
    project tagged ``X`` is skipped once fragment ``X`` has been composted.

    Args:
        vault_path: Root of the Obsidian vault.
        review_queue_relpath: Vault-relative review-queue path, normally
            ``config.compost.review_queue_relpath``.

    Returns:
        The set of ``source_id`` values already recorded. Empty for a vault
        that has never been scanned.
    """
    seen: set[str] = set()
    folders = (vault_path / CANONICAL_RELDIR, vault_path / review_queue_relpath)
    for folder in folders:
        if not folder.exists():
            continue
        for md_file in sorted(folder.rglob("*.md")):
            recorded = _recorded_compost_source(md_file)
            if recorded is None:
                continue
            _key, raw = recorded
            seen.add(_unwrap_source_id(raw))
    return seen


def _load_fragments(vault_path: Path) -> tuple[list[Fragment], dict[str, str]]:
    """Load every fragment under ``01-Fragments`` plus its body text.

    The bodies matter: the verifier is shown ``title`` and ``body``, and the
    embedding gate scores both. :func:`creek.vault.reader.iter_vault_fragments`
    is the only loader that returns them alongside the validated model.

    Each fragment's ``privacy_tier`` is re-derived from its **raw**
    frontmatter through :func:`creek.classify.privacy_filter.raw_privacy_tier`
    before it leaves this function, following the precedent
    ``creek.generate.mining`` sets for liminal fragments. Reading the tier
    off the validated model instead would fail *open* on the one case that
    matters: ``Fragment.privacy_tier`` defaults to ``unclassified`` when the
    key is absent, so a hand-written or legacy note that never declared a
    tier at all would be admitted, while ``raw_privacy_tier`` — and
    therefore every other reader in the codebase — resolves the same file to
    ``intimate``. Two tools that disagree about one file is a bug class, not
    a style question (issue #1311).

    The narrowing is scoped to the missing key: an explicit ``unclassified``
    ranks with ``personal`` (#876/#961) and stays admitted. An
    *unrecognised* tier string never reaches here — it fails
    ``Fragment.model_validate`` and
    :func:`creek.vault.reader.try_load_fragment` drops the note — which
    ``tests/test_compost_scan.py`` pins so that behaviour stays a contract
    rather than an accident.

    Args:
        vault_path: Root of the Obsidian vault.

    Returns:
        ``(fragments, {fragment_id: body})``, with tiers already narrowed.
    """
    records = iter_vault_fragments(vault_path / _FRAGMENTS_RELDIR)
    fragments = [
        fragment.model_copy(update={"privacy_tier": raw_privacy_tier(raw)})
        for _path, fragment, _body, raw in records
    ]
    bodies = {fragment.id: body for _path, fragment, body, _raw in records}
    return fragments, bodies


def _load_threads(vault_path: Path) -> list[Thread]:
    """Load every thread under ``02-Threads``, skipping unparseable notes."""
    root = vault_path / _THREADS_RELDIR
    if not root.exists():
        return []
    threads: list[Thread] = []
    for md_file in vault_markdown(vault_path, root):
        post = _safe_post(md_file)
        if post is None:
            continue
        metadata = dict(post.metadata)
        if metadata.get("type") != "thread":
            continue
        try:
            threads.append(Thread.model_validate(metadata))
        except ValidationError:
            logger.debug("Skipping invalid thread frontmatter: %s", md_file)
            continue
    return threads


def _build_plan(
    candidates: Sequence[CompostCandidate],
    *,
    verifying: bool,
) -> CompostScanPlan:
    """Summarise *candidates* into a pre-flight plan.

    Args:
        candidates: What is left once the sources already dealt with are
            taken out.
        verifying: Whether a verifier is wired. Drives ``llm_calls``.

    Returns:
        The populated :class:`CompostScanPlan`.
    """
    counts = Counter(candidate.source_type for candidate in candidates)
    fragment_candidates = counts["fragment"]
    return CompostScanPlan(
        fragment_candidates=fragment_candidates,
        thread_candidates=counts["thread"],
        project_candidates=counts["project"],
        llm_calls=fragment_candidates if verifying else 0,
    )


def _judged_text(candidate: CompostCandidate, bodies: Mapping[str, str]) -> str:
    """Return the text a model reads of *candidate*, for the ledger to name."""
    return f"{candidate.title}\n{bodies.get(candidate.source_id, '')}"


def _not_judged_before(
    candidates: Sequence[CompostCandidate],
    ledger: Mapping[str, str],
    bodies: Mapping[str, str],
) -> list[CompostCandidate]:
    """Drop the fragments the model already said no about, as they stand now.

    Args:
        candidates: Candidates no compost note records.
        ledger: Fragment id to the digest of the text it was judged by.
        bodies: ``{fragment_id: body}``.

    Returns:
        The candidates still to be judged. Threads and projects always are:
        a model never judges those.
    """
    return [
        candidate
        for candidate in candidates
        if candidate.source_type != "fragment"
        or ledger.get(candidate.source_id)
        != text_digest(_judged_text(candidate, bodies))
    ]


@dataclass
class _Filing:
    """Judge candidates one at a time and file each before the next.

    Filing as it goes is what lets a stopped scan keep what it paid for.

    Attributes:
        tracker: The tracker whose clock datestamps the notes.
        vault_path: Root of the Obsidian vault.
        review_queue_relpath: Vault-relative review-queue path.
        verifier: The model, or ``None`` under ``--no-llm``.
        bodies: ``{fragment_id: body}`` for the verifier.
        ledger: The fragments the model said no about, updated here.
        composted: Notes written to the canonical folder.
        review_queued: Notes written to the review queue.
        unread: Fragments the model gave no usable answer about, those it was
            never asked about because the scan stopped among them.
    """

    tracker: CompostTracker
    vault_path: Path
    review_queue_relpath: str
    verifier: SupportsVerifyCompost | None
    bodies: Mapping[str, str]
    ledger: dict[str, str]
    composted: list[Path] = field(default_factory=list)
    review_queued: list[Path] = field(default_factory=list)
    unread: int = 0

    def file_all(self, candidates: Sequence[CompostCandidate]) -> None:
        """File every candidate, stopping when the model stops answering.

        Threads and projects are filed as they are. Their reasons are
        arithmetic (dormancy windows, silence gaps), so there is nothing for a
        model to confirm. They come first, since nothing can stop them.

        Args:
            candidates: Candidates neither filed nor judged before.
        """
        fragments = [c for c in candidates if c.source_type == "fragment"]
        for candidate in candidates:
            if candidate.source_type != "fragment":
                self._write(candidate)
        try:
            self._file_fragments(fragments)
        finally:
            if self.verifier is not None:
                write_ledger(self.vault_path, _JUDGED_LEDGER, self.ledger)

    def _file_fragments(self, fragments: Sequence[CompostCandidate]) -> None:
        """File each fragment, until several in a row go unanswered."""
        failures = 0
        for done, candidate in enumerate(fragments):
            if failures == MAX_FAILURES_IN_A_ROW:
                self.unread += len(fragments) - done
                return
            failures = 0 if self._file_fragment(candidate) else failures + 1

    def _file_fragment(self, candidate: CompostCandidate) -> bool:
        """File one fragment where its verdict says; report whether it has one.

        * no verifier (``--no-llm``) → review queue. The gate alone is a
          suspicion, and filing a suspicion as canonical compost is the
          dishonesty #882 exists to remove;
        * ``yes`` → canonical compost;
        * ``ambiguous`` → review queue;
        * ``no`` → nowhere, and the ledger remembers it.
        """
        if self.verifier is None:
            self._write(replace(candidate, for_review=True))
            return True
        body = self.bodies.get(candidate.source_id, "")
        try:
            result = self.verifier.verify(title=candidate.title, body=body)
        except CompostNotJudgedError:
            self.unread += 1
            return False
        if result.verdict == CompostVerdict.NO:
            self.ledger[candidate.source_id] = text_digest(
                _judged_text(candidate, self.bodies)
            )
            return True
        self._write(
            replace(
                candidate,
                reason=result.reasoning,
                verifier_reasoning=result.reasoning,
                for_review=result.verdict == CompostVerdict.AMBIGUOUS,
            )
        )
        return True

    def _write(self, candidate: CompostCandidate) -> None:
        """Write *candidate*'s note and record which folder it went to."""
        note_path = self.tracker.create_compost_note(
            candidate,
            self.vault_path,
            review_queue_relpath=self.review_queue_relpath,
        )
        target = self.review_queued if candidate.for_review else self.composted
        target.append(note_path)


def run_compost_scan(
    vault_path: Path,
    *,
    similarity_fn: Callable[[str], float] | None,
    config: CompostConfig,
    verifier: SupportsVerifyCompost | None = None,
    now: datetime | None = None,
    will_verify: bool | None = None,
    approve: Callable[[CompostScanPlan], bool] | None = None,
) -> CompostScanResult:
    """Scan *vault_path* for compost candidates and write their notes.

    Runs in two phases so the cost is quotable before it is spent:

    1. **Plan.** Threads and projects are found by their dates. Fragments are
       every one the screen admits when a model will judge them, and those
       *similarity_fn* scores high enough when none will. A source that
       already has a compost note is dropped and counted in
       ``skipped_existing``, and a fragment the model already said no about,
       unchanged since, in ``skipped_judged``. That is what makes a re-scan
       idempotent and keeps a second run from re-spending LLM calls.
    2. **Judge and write.** Each survivor is judged and filed by
       :class:`_Filing` through
       :meth:`~creek.generate.compost.CompostTracker.create_compost_note`,
       which already handles canonical-vs-review-queue placement, and which
       since #1334 gives two sources sharing a title two files instead of
       one. That is what the idempotency claim above rests on. Before #1334
       a write destroyed the note recording the *other* source, so the index
       this run read back had only ever seen the survivor, and the scan
       re-detected and re-verified the loser on every subsequent run,
       forever. A write can no longer destroy another source's note.

    A vault already damaged that way heals on the next scan: the surviving
    note is left byte-for-byte alone, and the source it displaced is written
    to the next free ordinal.

    ``skip_intimate`` is forced on regardless of *config*: this function
    feeds fragment bodies to a potentially cloud-hosted verifier, and the
    Intimate-never-cloud rule must not be defeasible by a config edit.

    Args:
        vault_path: Root of the Obsidian vault.
        similarity_fn: Text → max cosine similarity against the compost
            exemplars (see
            :func:`creek.generate.compost_embedding.make_similarity_fn`).
            Read only when no model will judge; ``None`` then finds no
            fragments at all.
        config: Compost settings — embedding floor, paradox skipping, and
            the review-queue path.
        verifier: LLM verifier, or ``None`` for a gate-only (``--no-llm``)
            run in which no fragment content leaves the device.
        now: Reference clock for dormancy maths and note datestamps.
            Defaults to :func:`creek.time.now_la` via ``CompostTracker``.
        will_verify: Whether a real run *would* verify, for ``llm_calls``.
            Defaults to ``verifier is not None``, which is right whenever the
            verifier was actually built. A dry run deliberately skips building
            one — so an operator with no credentials can still get an estimate
            — and must pass this explicitly, or the plan would quote 0 calls
            for a run that will make many.
        approve: Shown the plan before anything is spent or written; a
            ``False`` stops the scan there. That is all a dry run is.

    Returns:
        A :class:`CompostScanResult` describing what was planned and written.
    """
    fragments, bodies = _load_fragments(vault_path)
    verifying = (verifier is not None) if will_verify is None else will_verify
    tracker = CompostTracker(
        now=now,
        similarity_fn=None if verifying else similarity_fn,
        verifier=None,
        embedding_threshold=config.embedding_threshold,
        skip_paradox=config.skip_paradox,
        skip_intimate=True,
    )
    candidates = tracker.detect_compost_candidates(
        _load_threads(vault_path),
        fragments,
        fragment_bodies=bodies,
    )
    ledger: dict[str, str] = {}
    if verifying:
        candidates += tracker.unjudged_fragments(fragments)
        ledger = read_ledger(vault_path, _JUDGED_LEDGER)

    seen = load_composted_source_ids(
        vault_path,
        review_queue_relpath=config.review_queue_relpath,
    )
    unfiled = [c for c in candidates if c.source_id not in seen]
    fresh = _not_judged_before(unfiled, ledger, bodies)
    planned = CompostScanResult(
        plan=_build_plan(fresh, verifying=verifying),
        skipped_existing=len(candidates) - len(unfiled),
        skipped_judged=len(unfiled) - len(fresh),
    )
    if approve is not None and not approve(planned.plan):
        return planned

    filing = _Filing(
        tracker=tracker,
        vault_path=vault_path,
        review_queue_relpath=config.review_queue_relpath,
        verifier=verifier,
        bodies=bodies,
        ledger=ledger,
    )
    filing.file_all(fresh)
    return replace(
        planned,
        composted=filing.composted,
        review_queued=filing.review_queued,
        unread=filing.unread,
    )
