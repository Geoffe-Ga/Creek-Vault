"""Decision detection for Creek decisions: a model's judgment, or nothing.

A model reads each admitted fragment and says whether its writer is in the
middle of a decision of their own, and why (#2160, epic #2155: "I'd rather
fail than pass on keywords and rules"). The title keywords, the
frequency/confidence pattern, the fixed 0.6/0.7/0.9 confidences and the
unused Jaccard decision-context gatherer are deleted. What stays is
deterministic: the privacy screens, the note writer, the phase moves, and
the Section 12.4 directive-wording guard (:func:`soften_directives`), which
now softens the model's own reason before it is written.

With no model, the report refuses (:class:`~creek.generate.liminal_judge.
LiminalJudgmentRefusedError`) and writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

import frontmatter

from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    raw_privacy_tier,
    within_ceiling,
)
from creek.generate.liminal_judge import (
    LiminalJudgmentRefusedError,
    Passage,
    Verdict,
)
from creek.models import (
    Decision,
    DecisionCandidate,
    DecisionStatus,
    Frequency,
    Phase,
    PrivacyTier,
    _generate_decision_id,
)
from creek.vault.reader import (
    FRONTMATTER_LOAD_ERRORS,
    iter_vault_fragments,
    load_post_or_raise,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from creek.generate.liminal_judge import LiminalJudge
    from creek.models import Fragment

logger = logging.getLogger(__name__)

# Both sets below are built from ``.value`` rather than from the enum members
# themselves (issue #991). ``StrEnum`` members compare equal to their values,
# so a set of members satisfies every membership test a set of strings would
# -- which is exactly why the ``frozenset[str]`` annotations went
# unchallenged, and why the discrepancy only surfaced once a member survived
# ``_VALID_PHASES``' guard and reached ``frontmatter.dumps``, where PyYAML has
# no representer for it and raises.

# Statuses that map to the Active/ folder; all others go to Archive/.
_ACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        DecisionStatus.SENSING.value,
        DecisionStatus.DELIBERATING.value,
        DecisionStatus.COMMITTING.value,
    },
)

_VALID_PHASES: frozenset[str] = frozenset(
    {
        DecisionStatus.SENSING.value,
        DecisionStatus.DELIBERATING.value,
        DecisionStatus.COMMITTING.value,
        DecisionStatus.ENACTED.value,
        DecisionStatus.REFLECTING.value,
    },
)

_COMPLETE_PHASES: frozenset[str] = _VALID_PHASES - _ACTIVE_STATUSES
"""The phases that complete a decision, and so file it into ``Archive/`` (#2137).

Derived rather than listed, so it can never disagree with the folder rule
:meth:`DecisionDetector.update_decision_phase` and
:meth:`creek.vault.writer.VaultWriter.write_decision` already apply: every
valid phase that is not active (``enacted``, ``reflecting``).
"""

_SOURCE_FRAGMENTS_HEADING: str = "## source fragments"
"""Lowercased body heading whose first bullet names a note's source fragment.

Compared against ``line.strip().lower()``, so a note that capitalises the
heading differently still identifies itself.
"""

_JUDGED_LEDGER: tuple[str, str, str] = (
    "00-Creek-Meta",
    "State",
    "decision-judgments.json",
)
"""Where the fragments a model judged *not* a decision are recorded (#2160).

One entry per fragment id: the SHA-256 of the body the model read. A fragment
whose body is unchanged is not sent again; an edited one is. Only the noes are
kept: a yes becomes a note, and the note is the record. The ledger names
fragment ids and digests, never prose.
"""

_MAX_FILENAME_ORDINALS: int = 10_000
"""Cap on the paths :func:`_resolve_decision_note_path` probes.

Counts the unsuffixed name, so a cap of 3 means ``stem``, ``stem-1``,
``stem-2``. Mirrors ``creek.vault.writer._MAX_FILENAME_COLLISION_RETRIES``:
high enough that no real vault reaches it, low enough that a runaway
collision pattern surfaces as a loud ``RuntimeError`` rather than an
infinite loop. The probe is
dearer than the writer's — it parses each occupant rather than attempting an
exclusive create — so a stem shared by *n* identities costs O(n²) reads across
the batch. That is the same cost profile the writer already accepts, and it
only bites a vault that has already gone degenerate.
"""


def _sanitize_title(title: str) -> str:
    """Sanitise a title string into a safe filename component.

    Args:
        title: The raw title string.

    Returns:
        A sanitised string suitable for use in a filename.
    """
    cleaned = re.sub(r"[^\w\s-]", "", title)
    cleaned = cleaned.strip().replace(" ", "-")
    return cleaned[:80]


def _build_frequency_context(fragment: Fragment) -> list[Frequency]:
    """Extract all frequency values from a fragment.

    Args:
        fragment: The source fragment.

    Returns:
        List of ``Frequency`` enum values (e.g. ``[Frequency.F1, Frequency.F5]``),
        excluding the ``UNCLASSIFIED`` primary.
    """
    freqs: list[Frequency] = []
    primary = Frequency(fragment.frequency.primary)
    if primary != Frequency.UNCLASSIFIED:
        freqs.append(primary)
    for sec in fragment.frequency.secondary:
        freqs.append(Frequency(sec))
    return freqs


def _decision_source_fragment_id(post: frontmatter.Post) -> str | None:
    """Return the source fragment id *post* records, or ``None``.

    The identity rule, in one place: the first bullet under the note body's
    ``## Source Fragments`` heading. ``None`` means the note declares no
    source fragment at all — a hand-written Decision note, or one whose
    generated section the operator removed — and therefore that its identity
    cannot be positively established.

    Args:
        post: A parsed Decision note.

    Returns:
        The recorded source fragment id, or ``None``.
    """
    in_source_section = False
    for line in post.content.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            in_source_section = stripped.lower() == _SOURCE_FRAGMENTS_HEADING
            continue
        if in_source_section and stripped.startswith("- "):
            return stripped[2:].strip()
    return None


def _recorded_decision_source(note: Path) -> str | None:
    """Return the source fragment id a Decision note on disk records, or ``None``.

    Args:
        note: Path to a candidate markdown note.

    Returns:
        The recorded source fragment id, or ``None``.
    """
    post = _load_post(note)
    return None if post is None else _decision_source_fragment_id(post)


def _resolve_decision_note_path(
    target_dir: Path,
    stem: str,
    fragment_id: str | None,
) -> Path:
    """Return the path *fragment_id*'s Decision note owns under *target_dir*.

    Probes ``stem.md``, ``stem-1.md``, ``stem-2.md``, … and returns the first
    path that is either free or already occupied by a note recording
    *fragment_id*. A path occupied by anything else — a different fragment,
    or a note whose identity :func:`_recorded_decision_source` cannot
    establish — is skipped, never overwritten.

    ``fragment_id=None`` means the caller claims ownership of *nothing*, so
    every occupied path is a stranger's and the first **free** one is
    returned (#1430). :meth:`DecisionDetector.update_decision_phase` passes
    ``None`` because a *move* is not a write: the note it carries already
    exists in full, so nothing at the destination could be a legitimate
    refresh of it, and a same-fragment occupant is a second decision with
    its own ``id:`` and its own prose rather than an earlier draft of this
    one. ``None`` is also what :func:`_recorded_decision_source` returns for
    a note it cannot read, and the explicit guard below is what stops those
    two ``None`` values meeting and reading as a match.

    Deliberately *not* ``VaultWriter._atomic_create``: that helper advances on
    occupancy, so it would mint a new file every run and never converge. This
    one advances on ownership, so the file count is bounded by the number of
    distinct source fragments. Advancing on occupancy is safe for the move
    caller for the opposite reason — a move *frees* its source name as it
    takes the destination one, so a note shuttled between ``Active`` and
    ``Archive`` reclaims its natural name on every leg instead of accruing an
    ordinal.

    Only exact paths are probed — never ``glob``/``iterdir``, which would make
    a batch quadratic in directory size at 35k-fragment scale.

    Args:
        target_dir: Directory the note will be written into.
        stem: Filename stem (without ``.md``) the candidate naturally wants.
        fragment_id: The candidate's source fragment id — its identity — or
            ``None`` to claim no existing note and take the first free path.

    Returns:
        The path to write to.

    Raises:
        RuntimeError: If every one of :data:`_MAX_FILENAME_ORDINALS` probed
            paths is occupied by a note this caller does not own.
    """
    # The ordinal loop is duplicated in creek/generate/compost.py on purpose.
    # Hoisting a shared filename builder is explicitly out of scope for #1334
    # and is issue #1417's job; merging them here would pre-empt it.
    for ordinal in range(_MAX_FILENAME_ORDINALS):
        suffix = "" if ordinal == 0 else f"-{ordinal}"
        note_path = target_dir / f"{stem}{suffix}.md"
        if not note_path.exists() or (
            fragment_id is not None
            and _recorded_decision_source(note_path) == fragment_id
        ):
            return note_path
    msg = (
        f"Could not allocate a unique filename for '{stem}.md' in "
        f"{target_dir} after {_MAX_FILENAME_ORDINALS} attempts"
    )
    raise RuntimeError(msg)


class DecisionDetector:
    """Detect decision-relevant fragments and manage decision notes.

    Provides three capabilities: scanning fragments for decision signals
    (keywords and frequency/confidence patterns), creating draft Decision
    notes in the vault, and updating decision phase with folder moves.
    """

    def detect_decisions(
        self,
        passages: Sequence[Passage],
        judge: LiminalJudge,
    ) -> list[DecisionCandidate]:
        """Ask the model which passages record a decision being made (#2160).

        There is no keyword or pattern path: a candidate exists only where the
        model said so, carrying the model's own one-line reason, softened by
        :func:`soften_directives`.

        Args:
            passages: Admitted fragments with their bodies.
            judge: The model.

        Returns:
            One candidate per passage the model judged a decision.

        Raises:
            LiminalJudgmentRefusedError: When no model may see a passage, or
                its call failed or came back unusable.
        """
        by_id = {passage.fragment.id: passage.fragment for passage in passages}
        return [
            _candidate(by_id[verdict.fragment_ids[0]], verdict)
            for verdict in judge.decisions(passages)
        ]

    def create_decision_note(
        self,
        candidate: DecisionCandidate,
        vault_path: Path,
    ) -> Path:
        """Create a draft Decision note in the vault from a candidate.

        Generates a markdown file with YAML frontmatter in
        ``08-Decisions/Active/``, defaulting to ``sensing`` status.

        **This method applies no privacy screen and trusts its caller.** The
        ``intimate`` screen added by #1431 lives upstream in
        :func:`_admitted_decision_fragments`, which filters the *fragments*
        before they ever become candidates — a :class:`DecisionCandidate`
        carries no tier field, so by the time one reaches here the information
        needed to screen it is gone. Production is covered, because
        :func:`generate_decisions` is the only live producer into
        ``08-Decisions``. A caller that builds a candidate itself and invokes
        this method directly inherits the responsibility: ``candidate
        .fragment_title`` is written verbatim into both the ``title:`` front
        matter and the filename stem.

        The filename is ``<date>-<sanitised fragment title>[-N].md``, falling
        back to ``<date>[-N].md`` when the title sanitises to nothing. Because
        that stem is derived from the title alone, two different fragments can
        want it — :func:`_sanitize_title`'s 80-character truncation
        manufactures collisions by itself, and every untitled candidate of a
        given day wants the same bare date — so the path is resolved by
        *ownership* rather than by name: :func:`_resolve_decision_note_path`
        probes ``-1``, ``-2``, … until it finds a path that is free or already
        records this candidate's source fragment. **A note recording a
        different fragment is never overwritten** (#1334).

        **A note this candidate already owns is refreshed in place, and the
        refresh is destructive.** The rewritten note carries a freshly minted
        ``id:`` and its ``status:`` resets to ``sensing``, discarding whatever
        phase the operator had advanced it to along with any prose they added
        beneath the generated sections. That is today's behaviour and is
        preserved deliberately: :func:`generate_decisions` is index-gated and
        never calls this method for a fragment already captured, so production
        does not reach that branch. Callers that invoke this method directly
        inherit the clobber.

        "Already owns" means *at today's stem*. The stem embeds
        ``date.today()``, so a note this candidate owns from an earlier day
        is never probed, and a direct call on a later day writes a second
        note rather than refreshing the first. ``creek/generate/paradox.py``
        carries the same caveat for the same reason (#1320): a filename
        containing the date is not a stable identity across runs. Production
        is unaffected — the index spans both folders and every date, so
        :func:`generate_decisions` skips the candidate before the stem is
        ever built.

        Args:
            candidate: The DecisionCandidate to create a note for.
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            Path to the created decision note file.

        Raises:
            RuntimeError: If :data:`_MAX_FILENAME_ORDINALS` consecutive
                candidate filenames all belong to other fragments.
        """
        decision_id = _generate_decision_id()
        today = date.today()

        body = f"## Source Fragments\n\n- {candidate.fragment_id}\n\n"
        if candidate.reason:
            body += f"## What Is Being Decided\n\n{candidate.reason}\n\n"
        body += "## Options\n\n- _Option 1_\n- _Option 2_\n\n"
        body += "## Criteria\n\n- _Add evaluation criteria here_\n"

        post = frontmatter.Post(
            content=body,
            type="decision",
            id=decision_id,
            title=candidate.fragment_title,
            status=str(DecisionStatus.SENSING),  # noqa: FURB123  # yaml.safe_dump cannot serialise StrEnum directly; convert to plain str.
            opened=today.isoformat(),
            wavelength_phase_at_opening=candidate.wavelength_phase_at_detection,
            frequency_context=candidate.frequency_context.copy(),
            detection_method=candidate.detection_method,
            judged_by=candidate.judged_by,
        )

        target_dir = vault_path / "08-Decisions" / "Active"
        target_dir.mkdir(parents=True, exist_ok=True)

        sanitized = _sanitize_title(candidate.fragment_title)
        stem = f"{today.isoformat()}-{sanitized}" if sanitized else today.isoformat()
        note_path = _resolve_decision_note_path(
            target_dir,
            stem,
            candidate.fragment_id,
        )

        note_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        return note_path

    def update_decision_phase(
        self,
        decision_id: str,
        new_phase: DecisionStatus | str,
        vault_path: Path,
    ) -> Path:
        """Update a decision's phase and move between Active/Archive folders.

        Active statuses (sensing, deliberating, committing) live in
        ``08-Decisions/Active/``. Completed statuses (enacted, reflecting)
        live in ``08-Decisions/Archive/``.

        A ``DecisionStatus`` member is accepted as well as its value and is
        narrowed to that value on the way in (issue #991). Callers naturally
        reach for the member, and the validity guard has always accepted one
        -- ``StrEnum`` compares equal to its value -- but the member itself
        has no PyYAML representer, so writing it unconverted raised
        ``RepresenterError`` from ``frontmatter.dumps`` rather than producing
        a note. Converting once, here at the boundary, is what keeps the
        vault free of enum objects.

        **The move never lands on an occupied path.** The destination used to
        be ``target_dir / source_path.name`` handed straight to
        ``Path.rename``, which on POSIX *silently replaces* an existing file:
        archiving a decision whose ``<date>-<sanitised title>`` stem was
        already taken in ``Archive`` destroyed the note that was there, with
        no exception and nothing in the return value to notice it by (#1430).
        The destination is now resolved by :func:`_resolve_decision_note_path`
        with a ``None`` identity, so an occupied path is skipped for an
        ordinal rather than overwritten — see that function for why a move
        claims ownership of nothing and why that cannot accrue copies.

        Resolution happens *before* the status rewrite, so a directory with no
        free name leaves the vault untouched rather than stranding a note
        stamped with its new phase in the folder for the old one.

        Args:
            decision_id: The ID of the decision to update.
            new_phase: The new phase, as a ``DecisionStatus`` member or as
                the equivalent string.
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            Path to the (possibly moved) decision note.

        Raises:
            ValueError: If the decision ID is not found or the phase is invalid.
            RuntimeError: If :data:`_MAX_FILENAME_ORDINALS` consecutive
                destination filenames are all occupied by other notes.
        """
        phase = str(new_phase)
        if phase not in _VALID_PHASES:
            msg = f"Invalid decision phase: {new_phase!r}"
            raise ValueError(msg)

        decisions_dir = vault_path / "08-Decisions"
        source_path = self._find_decision_by_id(decision_id, decisions_dir)
        if source_path is None:
            msg = f"Decision {decision_id!r} not found in vault"
            raise ValueError(msg)
        return _move_to_phase(source_path, phase, decisions_dir)

    @staticmethod
    def _find_decision_by_id(
        decision_id: str,
        decisions_dir: Path,
    ) -> Path | None:
        """Search Active/ and Archive/ for a decision note by ID.

        Args:
            decision_id: The decision ID to find.
            decisions_dir: The 08-Decisions directory path.

        An unreadable neighbour costs itself, not the search: ``08-Decisions``
        is an operator-editable folder, and this load was unguarded, so one
        hand-edited note there — a non-string frontmatter key raises
        ``TypeError`` out of ``frontmatter.load``'s ``**metadata`` splat —
        aborted every lookup in the folder rather than being stepped over
        (#924, #1475). Skipping is the same policy the module's other loader,
        :func:`_load_post`, already applies, and it is safe here because the
        skipped file could not have answered the query anyway: its ``id`` is
        exactly what could not be read. The cost is the one #926 tracks — the
        note is invisible, so a subsequent write may duplicate it.

        Returns:
            Path to the matching note, or None if not found.
        """
        for subfolder in ("Active", "Archive"):
            search_dir = decisions_dir / subfolder
            if not search_dir.exists():
                continue
            for md_file in search_dir.glob("*.md"):
                try:
                    post = frontmatter.load(str(md_file))
                except FRONTMATTER_LOAD_ERRORS:
                    logger.debug("Skipping unreadable decision note: %s", md_file)
                    continue
                if post.get("id") == decision_id:
                    return md_file
        return None


# ---- The Section 12.4 directive-wording guard ----


_DIRECTIVE_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\byou should\b", re.IGNORECASE), "one option is to"),
    (re.compile(r"\byou need to\b", re.IGNORECASE), "one possibility is to"),
    (re.compile(r"\byou must\b", re.IGNORECASE), "one possibility is to"),
    (re.compile(r"\bthe best option\b", re.IGNORECASE), "one option"),
    (re.compile(r"\bthe right choice\b", re.IGNORECASE), "one possibility"),
    (re.compile(r"\bit'?s clear that\b", re.IGNORECASE), "one reading is that"),
    (re.compile(r"\bobviously\b", re.IGNORECASE), "from one perspective"),
    (re.compile(r"\bact now\b", re.IGNORECASE), "act when it feels right"),
    (
        re.compile(r"\bbefore it'?s too late\b", re.IGNORECASE),
        "when the moment feels right",
    ),
    (re.compile(r"\blast chance\b", re.IGNORECASE), "a moment that is present"),
    (
        re.compile(r"\bthis is permanent\b", re.IGNORECASE),
        "some considerations include",
    ),
    (
        re.compile(r"\bthis is irreversible\b", re.IGNORECASE),
        "some considerations include",
    ),
)
"""Directive/urgency/scarcity patterns replaced by descriptive language.

Section 12.4 of the Ontology prohibits the decision layer from recommending
options, weighting rationality over felt sense, or using urgency/scarcity
framing. The patterns above are scrubbed by
:func:`soften_directives`, which every model reason passes through before it
is written (#2160).
"""


def soften_directives(text: str) -> str:
    """Scrub directive, urgency, and permanence framing from *text*.

    Replaces patterns like "you should", "the best option", "act now", and
    "this is permanent" with descriptive, option-surfacing language. A safety
    gate, not a judgment: since #2160 it is applied to every reason a model
    gives before a Decision note records it.

    Args:
        text: Input text.

    Returns:
        Text with directive language replaced by descriptive phrasing.
    """
    result = text
    for pattern, replacement in _DIRECTIVE_REPLACEMENTS:
        result = pattern.sub(replacement, result)
    return result


def _candidate(fragment: Fragment, verdict: Verdict) -> DecisionCandidate:
    """Build the candidate a model's yes makes.

    Args:
        fragment: The fragment judged.
        verdict: The model's yes and reason.

    Returns:
        The candidate, its reason softened.
    """
    return DecisionCandidate(
        fragment_id=fragment.id,
        fragment_title=fragment.title,
        detection_method="model",
        judged_by=verdict.model,
        reason=soften_directives(verdict.reason),
        wavelength_phase_at_detection=str(fragment.wavelength.phase),
        frequency_context=_build_frequency_context(fragment),
    )


def _load_post(path: Path) -> frontmatter.Post | None:
    """Safely load a frontmatter post from disk.

    ``yaml.YAMLError`` is caught alongside ``OSError`` and ``ValueError``
    because it is neither: a note whose frontmatter will not parse used to
    escape this helper and crash the caller. Every call site already treats
    ``None`` as "skip this note", so widening the tuple is what they all
    meant — and :func:`_recorded_decision_source` now depends on it, having
    taken over the inline handler
    :func:`_existing_decision_fragment_ids` used to carry. Same bug class as
    issue #1416.

    The tuple is **not** exhaustive, and this docstring should not be read
    as claiming it is: ``frontmatter.load`` passes the parsed mapping as
    keyword arguments, so a non-string YAML key (``2024-01-01:``, ``true:``,
    ``1:``) still raises ``TypeError`` past this handler. The synchronicity
    scans closed that gap by dropping ``frontmatter`` for the header-only
    :func:`creek.vault.links.read_header_meta` (#1416); this loader has not
    yet followed, and the remaining gap is tracked on #1475 rather than
    widened blindly here, because ``TypeError`` also covers genuine
    programming errors that should not be silently skipped.

    Args:
        path: The markdown file path.

    Returns:
        Loaded post, or ``None`` if the file cannot be read or parsed.
    """
    try:
        return frontmatter.load(str(path))
    except FRONTMATTER_LOAD_ERRORS:
        return None


def _listify(value: object) -> list[str]:
    """Coerce a frontmatter value into a list of strings.

    Args:
        value: Raw value from a frontmatter field.

    Returns:
        A list of strings, empty if the input is falsy or unsupported.
    """
    if not value:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        return [value]
    return []


def _coerce_phase(raw: object) -> str:
    """Coerce a raw phase value to a known Phase string or empty."""
    value = str(raw or "")
    valid = {p.value for p in Phase}
    return value if value == "" or value in valid else ""


def _coerce_opened(raw: object) -> date | None:
    """Coerce a raw ``opened`` value to a date, or ``None`` if unparseable."""
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return None
    return None


def decision_from_note(note_path: Path) -> Decision:
    """Load a Decision Pydantic model from a note file.

    Args:
        note_path: Path to a Decision markdown note.

    Returns:
        A :class:`~creek.models.Decision` built from the note's
        frontmatter. Missing fields fall back to the model defaults.
    """
    post = load_post_or_raise(note_path)
    metadata = post.metadata.copy()
    metadata["title"] = metadata.get("title") or note_path.stem
    metadata["id"] = metadata.get("id") or _generate_decision_id()
    valid_freqs = {freq.value for freq in Frequency}
    metadata["frequency_context"] = [
        f for f in _listify(metadata.get("frequency_context")) if f in valid_freqs
    ]
    metadata["wavelength_phase_at_opening"] = _coerce_phase(
        metadata.get("wavelength_phase_at_opening"),
    )
    opened = _coerce_opened(metadata.get("opened"))
    if opened is not None:
        metadata["opened"] = opened
    else:
        metadata.pop("opened", None)
    return Decision.model_validate(metadata)


def _move_to_phase(source_path: Path, phase: str, decisions_dir: Path) -> Path:
    """Stamp *phase* on the note at *source_path* and file it into its folder.

    The move shared by :meth:`DecisionDetector.update_decision_phase`, which
    finds the note by ``id``, and :func:`_archive_complete_decisions`, which
    already holds its path (#2137). See the former for why the destination is
    resolved before the rewrite and never lands on an occupied path.

    The front matter is rewritten only when its ``status`` differs from
    *phase*: a note whose owner already recorded the phase moves byte-for-byte,
    keeping their formatting.

    Args:
        source_path: The Decision note on disk.
        phase: A phase in :data:`_VALID_PHASES`, as its plain value.
        decisions_dir: The vault's ``08-Decisions`` folder.

    Returns:
        Path to the (possibly moved) decision note.

    Raises:
        RuntimeError: If :data:`_MAX_FILENAME_ORDINALS` consecutive
            destination filenames are all occupied by other notes.
    """
    target_subfolder = "Active" if phase in _ACTIVE_STATUSES else "Archive"
    target_dir = decisions_dir / target_subfolder
    target_dir.mkdir(parents=True, exist_ok=True)
    dest_path = (
        source_path
        if source_path.parent == target_dir
        else _resolve_decision_note_path(target_dir, source_path.stem, None)
    )

    post = load_post_or_raise(source_path)
    if post.get("status") != phase:
        post["status"] = phase
        source_path.write_text(frontmatter.dumps(post), encoding="utf-8")

    # ``rename`` rather than ``os.replace``: the resolved destination is always
    # a free path, so nothing here is meant to be overwritten, and on the
    # platforms where the two differ ``rename`` is the one that refuses. The
    # probe-then-move window against a *concurrent* writer is the same one
    # ``create_decision_note``'s probe-then-write carries.
    if dest_path != source_path:
        source_path.rename(dest_path)
    return dest_path


def _complete_phase(note: Path, admitted: frozenset[str]) -> str | None:
    """Return the complete phase *note* records, if this run may archive it.

    Two conditions. The note's ``status:`` is one of :data:`_COMPLETE_PHASES`:
    the owner's own declaration, read as written and never inferred, so no
    keyword or rule stands in for a judgment. And its source fragment is one
    this run admitted (:func:`_admitted_decision_fragments`): the archived
    path is reported back to the caller and carries that fragment's title, so
    a run moves only the notes it may name. A note naming no source fragment
    has no tier to admit it and fails closed.

    Args:
        note: A note in ``08-Decisions/Active``.
        admitted: Ids of the fragments this run's privacy screens admitted.

    Returns:
        The note's complete phase, or ``None`` to leave it where it is.
    """
    post = _load_post(note)
    if post is None:
        return None
    status = post.get("status")
    if not isinstance(status, str) or status not in _COMPLETE_PHASES:
        return None
    if _decision_source_fragment_id(post) not in admitted:
        return None
    return status


def _archive_complete_decisions(
    vault_path: Path,
    admitted: frozenset[str],
) -> tuple[Path, ...]:
    """File every complete decision in ``Active/`` into ``Archive/`` (#2137).

    Reads only the top level of ``08-Decisions/Active`` — the folder
    :meth:`DecisionDetector.create_decision_note` writes and
    :meth:`DecisionDetector._find_decision_by_id` searches — in name order, so
    a run's report is stable. Idempotent: a moved note has left ``Active/``,
    so a re-run finds nothing to do. Unreadable notes are skipped.

    Args:
        vault_path: Root of the Obsidian vault.
        admitted: Ids of the fragments this run's privacy screens admitted.

    Returns:
        The archived notes' new paths, in move order.
    """
    decisions_dir = vault_path / "08-Decisions"
    active = decisions_dir / "Active"
    if not active.is_dir():
        return ()
    archived: list[Path] = []
    for note in sorted(active.glob("*.md")):
        phase = _complete_phase(note, admitted)
        if phase is not None:
            archived.append(_move_to_phase(note, phase, decisions_dir))
    return tuple(archived)


def _existing_decision_fragment_ids(vault_path: Path) -> set[str]:
    """Return the source fragment ids already captured by Decision notes (#581).

    Walks ``08-Decisions/{Active,Archive}/`` and reads each note's identity
    through :func:`_recorded_decision_source` — the same extractor the note
    writer resolves filenames with, so the index and the writer can never
    disagree about who owns what (#1334). A re-run therefore skips candidates
    whose Decision note already exists. Unreadable notes are skipped rather
    than crashing the report.

    Args:
        vault_path: Root of the Obsidian vault.

    Returns:
        The set of source fragment ids already recorded in Decision notes.
    """
    seen: set[str] = set()
    decisions_dir = vault_path / "08-Decisions"
    for subfolder in ("Active", "Archive"):
        folder = decisions_dir / subfolder
        if not folder.is_dir():
            continue
        for md_file in folder.rglob("*.md"):
            fragment_id = _recorded_decision_source(md_file)
            if fragment_id is not None:
                seen.add(fragment_id)
    return seen


def _admitted_decision_fragments(
    vault_path: Path,
    override: PrivacyTierOverride,
) -> tuple[list[Passage], int]:
    """Return the passages decisions may name, and how many were withheld (#1431).

    Two independent conditions, in this order:

    1. :func:`~creek.classify.privacy_filter.within_ceiling` — the shared #968
       tier ceiling. This is the operator's dial: ``--include-tier``, or the
       MCP ``privacy_tier_ceiling``, or the ``ALL`` that ``creek fill`` states
       for every step because it has no tier flag of its own.
    2. An **unconditional** intimate screen. This one is not a dial, and it is
       not defeasible by any caller. It is here because ``decisions`` is the
       one report whose artifact carries a source fragment's title in its
       *filename*: ``create_decision_note`` sanitises ``fragment_title`` into
       the stem, and that name is then visible to Obsidian's file pane, to
       ``ls``, to Spotlight and to any sync client, with no front matter
       attached that could declare what tier it came from. A ceiling of ``ALL``
       is a reasonable instruction to include intimate *content* in a report;
       it is not an instruction to spell an intimate title out in the vault
       tree. (#1431 chose this — screen the fragment and write nothing —
       over stubbing the title, because a stubbed title collapses every
       intimate candidate onto the bare ``<date>`` stem that untitled
       candidates already contend for under
       :data:`_MAX_FILENAME_ORDINALS`.)

    The screen reads :func:`~creek.classify.privacy_filter.raw_privacy_tier`,
    not the model's ``fragment.privacy_tier``, for two reasons. It is the
    reader ``within_ceiling`` itself reduces to, so the gate and the screen can
    never end up holding two different tier opinions inside one expression. And
    it fails closed: a note whose front matter has **no** ``privacy_tier:`` key
    ranks ``intimate`` rather than the model's ``unclassified``, which is the
    answer ``tests/test_mcp_report_tier_ceiling.py``'s
    ``test_fragment_with_no_privacy_tier_key_fails_closed_to_intimate``
    already pins for report artifacts. The model reader would leave the #1431
    filename reproducible for exactly that fragment shape. An *explicit*
    ``privacy_tier: unclassified`` is unaffected — it ranks with ``personal``
    and still gets its note — and every pipeline-written fragment states the
    key, because :meth:`creek.vault.writer.VaultWriter._write_model`
    serialises ``model_dump(mode="json")``.

    This differs from the sibling rule in :mod:`creek.generate.compost`, and
    the difference is deliberate rather than an oversight:
    ``CompostTracker.__init__`` takes ``skip_intimate: bool = True``, a
    constructor *default* a caller can switch off, forced on only inside
    ``run_compost_scan`` — and forced there because that scan feeds fragment
    bodies to a potentially cloud-hosted verifier. Decisions' first harm is
    local filesystem visibility, which no caller has a legitimate reason to opt
    into; since #2160 it also sends each admitted body to a model, and the
    screen keeps every intimate one off every route, cloud or local.

    Withheld fragments are counted rather than named. The count exists so the
    screen cannot disable a report in silence — see :func:`generate_decisions`
    — and it is a count and nothing else because the title is the leaking
    value.

    Args:
        vault_path: Root of the Obsidian vault.
        override: The #968 tier ceiling to apply.

    Returns:
        ``(admitted passages, number withheld by the intimate screen)``. The
        count covers only condition 2; fragments refused by the ceiling are not
        counted, since that refusal is what the operator asked for.
    """
    admitted: list[Passage] = []
    withheld = 0
    for _path, fragment, body, raw in iter_vault_fragments(
        vault_path / "01-Fragments",
    ):
        # Kept as a literal ``within_ceiling(...)`` call resolved from module
        # globals, never folded into ``tier_within_override(raw_privacy_tier(
        # raw), override)``: the inverted-gate obedience proof in
        # tests/test_mcp_report_tier_ceiling.py monkeypatches
        # ``creek.generate.decisions.within_ceiling`` and asserts it was
        # actually called.
        if not within_ceiling(raw, override):
            continue
        if raw_privacy_tier(raw) is PrivacyTier.INTIMATE:
            withheld += 1
            continue
        admitted.append(Passage(fragment=fragment, body=body))
    return admitted, withheld


def _digest(body: str) -> str:
    """Return the ledger fingerprint of a passage body."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _read_ledger(vault_path: Path) -> dict[str, str]:
    """Return the fragments a model already judged not a decision, by id.

    A missing or unreadable ledger is empty: the cost is asking again, never
    skipping a fragment nobody judged.

    Args:
        vault_path: Root of the Obsidian vault.

    Returns:
        Fragment id to the digest of the body the model read.
    """
    path = vault_path.joinpath(*_JUDGED_LEDGER)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(k): str(v) for k, v in loaded.items()}


def _write_ledger(vault_path: Path, ledger: dict[str, str]) -> None:
    """Persist the not-a-decision ledger.

    Args:
        vault_path: Root of the Obsidian vault.
        ledger: Fragment id to body digest.
    """
    path = vault_path.joinpath(*_JUDGED_LEDGER)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, sort_keys=True), encoding="utf-8")


@dataclass(frozen=True, slots=True)
class DecisionsReport:
    """What one :func:`generate_decisions` run wrote, and what it refused.

    Deliberately a plain dataclass rather than a tuple or a
    :class:`typing.NamedTuple`, and that is a correctness choice rather than a
    stylistic one. ``creek_mcp/tools/report.py`` consumes this function's
    result as ``list(generate_decisions(...))``; against an *iterable* return
    that call site would have kept type-checking and kept running, while
    silently yielding ``[[Path, ...], 0]`` — a list whose first element is a
    list and whose second is an int — straight into the MCP ``report_paths``
    envelope. A non-iterable dataclass turns the same mistake into a
    mypy-strict error at check time and a ``TypeError`` at run time, so no
    call site can be missed when the return value grows a field (#1487).

    ``notes`` is a ``tuple``, not a ``list``, so the report is immutable
    through and through: a caller that mistakes it for the old ``list[Path]``
    and appends to it fails loudly instead of mutating a result nobody
    re-reads.

    Attributes:
        notes: Paths of the Decision notes this run newly wrote, in write
            order. Empty when there was nothing new to write.
        withheld: How many fragments the unconditional intimate screen in
            :func:`_admitted_decision_fragments` refused. Counts that screen
            only — never a ceiling refusal, which is what the operator asked
            for. :func:`withheld_notice` turns it into the wording both the
            log and the console use.
        archived: New paths of the Decision notes this run moved from
            ``Active/`` to ``Archive/`` because their phase is complete
            (#2137), in move order. Empty when none was.
    """

    notes: tuple[Path, ...]
    withheld: int
    archived: tuple[Path, ...] = ()


def withheld_notice(withheld: int) -> str | None:
    """Return the operator-facing explanation of a withholding, or ``None``.

    This is the **single** source of that wording. It feeds both the
    ``logger.warning`` in :func:`generate_decisions` and the console message
    ``creek.cli._report_decisions`` prints, so a maintainer reading a log and
    an operator reading a terminal cannot be handed two different
    explanations of the same refusal (#1487).

    The count is stated as "fragment(s)", never "candidate(s)": it is taken
    *before* decision detection runs, so it includes withheld fragments that
    were never decision candidates at all.

    Both remedies the notice names were checked against what the pipeline
    actually does. ``creek classify`` assigns a tier outright to a keyless
    note (``creek/classify/privacy_pass.py:165-169`` — the ratchet is reached
    only for a tier already on disk), so re-running it genuinely readmits
    one; but ``creek/classify/privacy.py:136-140`` tiers a self-authored
    ``platform: journal`` fragment ``INTIMATE`` unconditionally, and that is
    the commonest keyless shape, so the exception is stated rather than left
    for the operator to discover. Editing ``privacy_tier:`` by hand is the
    remedy for that case and for an already-recorded ``intimate``.

    The wording carries no square bracket anywhere on purpose: the console it
    reaches is a Rich console, which would eat ``[anything]`` as a style tag
    and drop the clause from the terminal while leaving it in the log.

    Args:
        withheld: Number of fragments the intimate screen refused.

    Returns:
        The notice, or ``None`` when nothing was withheld. ``None`` rather
        than an empty string is what keeps the notice conditional by
        construction at both call sites.
    """
    if withheld <= 0:
        return None
    return (
        f"{withheld} fragment(s) withheld from the decisions report: intimate "
        "tier, or no privacy_tier key at all (which fails closed to intimate). "
        "Re-run `creek classify` to tier a keyless note — a self-authored "
        "journal note is tiered intimate and stays out — or set privacy_tier "
        "by hand. A tier already recorded as intimate is never lowered."
    )


def generate_decisions(
    vault_path: Path,
    *,
    override: PrivacyTierOverride = PrivacyTierOverride.ALL,
    judge: LiminalJudge | None = None,
) -> DecisionsReport:
    """Ask a model which fragments record a decision, and write new notes (#581).

    Loads fragments via :func:`creek.vault.reader.iter_vault_fragments` (the
    shared reader the other vault-iterating reports use), screens them
    (:func:`_admitted_decision_fragments`), and sends every one not already
    captured by a note — and not already judged *not* a decision with the same
    body (the ledger at :data:`_JUDGED_LEDGER`) — to *judge* (#2160). One
    Decision note is written per fragment the model calls a decision, with the
    model's reason, so re-running is idempotent and never duplicates notes for
    one fragment. There is no keyword or pattern path and no fixed confidence:
    with no model, the run refuses and writes nothing.

    Since #1334 that guarantee holds in both directions: the index gate stops
    one fragment getting two notes, and :func:`_resolve_decision_note_path`
    stops two distinct candidates sharing one *file*. A vault already damaged
    the pre-#1334 way heals on the next run: the survivor is left byte-for-byte
    alone and the fragment it displaced is written to the next free ordinal.

    Then the run files every decision whose phase is complete into
    ``08-Decisions/Archive`` (:func:`_archive_complete_decisions`, #2137). The
    phase is the owner's: the ``status:`` they advanced the note to, read as
    written, so that step asks no model and runs even when nothing awaits
    judgment. It runs only after judgment succeeds, so a refused run still
    writes nothing, and it moves only notes whose source fragment this run's
    privacy screens admitted.

    Args:
        vault_path: Root of the Obsidian vault.
        override: Tier ceiling (#968), applied to each fragment's *raw*
            frontmatter — which the shared reader already yields, so no
            second read is introduced. Defaults to
            :attr:`~creek.classify.privacy_filter.PrivacyTierOverride.ALL`,
            meaning "no ceiling declared" — a genuine no-op for callers that
            predate #968, and safe because both production report surfaces
            state an override explicitly (pinned by
            ``tests/test_mcp_report_tier_ceiling.py``'s
            ``test_production_report_callers_always_state_an_override``).

            The ceiling is **not** the whole admission rule here, and since
            #1431 it is not the strictest part of it. The stakes are unusually
            concrete: a generated note's ``title:`` frontmatter is a source
            fragment's title verbatim, and its filename is that same title
            sanitised — plus a ``-N`` ordinal when another fragment already
            holds the name. So on top of the ceiling,
            :func:`_admitted_decision_fragments` applies an unconditional
            ``intimate`` screen that **no value of this argument can lift**,
            reading the fail-closed
            :func:`~creek.classify.privacy_filter.raw_privacy_tier`. See that
            helper for why the reader is the fail-closed one and why this rule
            is non-defeasible where compost's ``skip_intimate`` is a default.

            How a screened fragment gets back in is worth stating precisely,
            because getting it wrong prints a false remedy at the operator.
            The ``privacy_tier`` ratchet binds a tier **already recorded on
            disk** (``creek/classify/privacy_pass.py:165-169``: ``escalate``
            is reached only on the ``not assigning`` branch), so an explicit
            ``intimate`` is never lowered by ``creek classify``, even with
            ``--force``, and a hand edit of the front matter is the only way
            back in for that fragment. A note with **no** ``privacy_tier:``
            key is not ratcheted at all — ``needs_tier`` is ``True`` when the
            key is absent, so ``creek classify`` assigns it a tier outright
            and can readmit it. The caveat that decides the common case:
            ``creek/classify/privacy.py:136-140`` classifies a self-authored
            ``platform: journal`` fragment ``INTIMATE`` unconditionally, so
            for the commonest keyless shape re-running ``creek classify``
            does *not* readmit it, and a hand edit of ``privacy_tier:`` is
            again the remedy.

        judge: The model, or ``None`` for none.

    Raises:
        LiminalJudgmentRefusedError: When fragments await judgment and there
            is no model, no route may see them, or a call failed. Nothing is
            written.

    Returns:
        A :class:`DecisionsReport` carrying the newly written note paths and
        the number of fragments the intimate screen withheld. ``notes`` is
        empty when there are no new decision candidates — or when every
        candidate was screened, and telling those two cases apart is exactly
        why ``withheld`` travels back to the caller instead of dying in the
        log (#1487). ``archived`` carries the notes moved to ``Archive/``.
    """
    passages, withheld = _admitted_decision_fragments(vault_path, override)
    notice = withheld_notice(withheld)
    if notice is not None:
        logger.warning("%s", notice)
    already = _existing_decision_fragment_ids(vault_path)
    ledger = _read_ledger(vault_path)
    pending = [
        passage
        for passage in passages
        if passage.fragment.id not in already
        and ledger.get(passage.fragment.id) != _digest(passage.body)
    ]
    written: tuple[Path, ...] = ()
    if pending:
        if judge is None:
            raise LiminalJudgmentRefusedError(unavailable=True)
        written = _write_judged(vault_path, pending, judge, ledger)
    archived = _archive_complete_decisions(
        vault_path,
        frozenset(passage.fragment.id for passage in passages),
    )
    return DecisionsReport(notes=written, withheld=withheld, archived=archived)


def _write_judged(
    vault_path: Path,
    pending: list[Passage],
    judge: LiminalJudge,
    ledger: dict[str, str],
) -> tuple[Path, ...]:
    """Ask *judge* about *pending*, write a note per yes, record the noes.

    Only a passage a model answered for is recorded as a no. One no route
    could see was never asked, so it stays pending for the next run rather
    than being cleared on a silence.

    Args:
        vault_path: Root of the Obsidian vault.
        pending: Passages no note captures and the ledger has not cleared.
        judge: The model.
        ledger: The not-a-decision ledger, updated and persisted here.

    Returns:
        The notes written, in write order.

    Raises:
        LiminalJudgmentRefusedError: When the model refused.
    """
    detector = DecisionDetector()
    candidates = detector.detect_decisions(pending, judge)
    written = tuple(
        detector.create_decision_note(candidate, vault_path) for candidate in candidates
    )
    decided = {candidate.fragment_id for candidate in candidates}
    ledger.update(
        (p.fragment.id, _digest(p.body))
        for p in pending
        if p.fragment.id in judge.judged and p.fragment.id not in decided
    )
    _write_ledger(vault_path, ledger)
    return written
