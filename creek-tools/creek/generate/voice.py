"""Voice exemplar collection and pattern extraction.

Implements Section 11.1 of the Creek Ontology.

**Exemplar collection** — :class:`VoiceExemplarCollector` scans the vault
for fragments whose ``voice.confidence`` has crystallised (``settled`` or
``conviction``), groups them by ``voice.register``, has a model choose the
best of each (:mod:`creek.generate.voice_judge`, #2161), and writes them
under ``07-Voice/Register-Samples/<register>/``
so a voice proxy can later train against curated samples.

**Pattern measurement** — :class:`VoicePatternExtractor` measures exemplar
body texts: sentence structure, paragraph structure, transitions,
punctuation habits, recurring phrases and citation density. Metaphor
families and rhetorical moves are judgments and are the model's (#2161):
with no model a profile keeps its measurements and says its judged sections
were not made, and no new register sample is chosen.

**Voice fidelity** is guarded separately from privacy, by three additive
gates in :func:`_eligible_register` and the walks around it. The primary
one is authorship (#1213): a fragment whose ``source.author`` is not
``self`` is refused outright, which is what enforces the guarantee
:attr:`~creek.models.Fragment.voice_proxy_eligible` documents. Behind it
sit two backstops from #466 — ``voice_weight > 0``, stamped to ``0.0`` on
AI turns at ingest, and the ``11-Other-Authors`` path exclusion
(:data:`_OTHER_AUTHORS_SEGMENT`). Both are retained deliberately: they
catch a fragment whose authorship axis is missing or mis-set.

The collector is deliberately conservative about privacy, and two
independent gates say so. ``allow_intimate`` is a **consent** gate: the
voice proxy is opt-in even at ``--include-tier intimate``
(``creek/templates/skills/privacy-tier.SKILL.md:47``). ``override`` is a
**ceiling** gate (#968): the caller's declared
:class:`~creek.classify.privacy_filter.PrivacyTierOverride`, applied to each
note's raw frontmatter via
:func:`~creek.classify.privacy_filter.within_ceiling`. They are additive by
design — admission is ``allow_intimate`` *and* ``within_ceiling`` — and must
not be "simplified" into one.

Both gates read the same tier because :func:`_load_fragment_with_body`
materialises the **declared** tier onto every model it returns (#1212): a
note with no ``privacy_tier`` key resolves to ``intimate`` rather than to
the model's ``unclassified`` default, so it is refused wherever a
declared-intimate note is. Without that, the consent gate — which sees only
the model — admitted unvouched-for content whenever the ceiling gate was at
:attr:`~creek.classify.privacy_filter.PrivacyTierOverride.ALL` and therefore
short-circuiting.

Saved exemplars include a per-register summary note recording the breakdown
of confidence levels and the manifest of the copies the run wrote
(:func:`_sample_digest`), which is what entitles the next run to delete one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import tempfile
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import frontmatter
from pydantic import ValidationError

from creek._containment import vault_markdown
from creek._fsio import atomic_rewrite_text
from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    raw_privacy_tier,
    tier_of,
    tier_within_override,
    within_ceiling,
)
from creek.config import VoiceAudienceWeightingConfig
from creek.derivation import DERIVED_BY_KEY, DERIVED_BY_MODEL
from creek.generate.own_phrases import count_phrases
from creek.generate.voice_judge import VoiceJudgmentRefusedError
from creek.models import (
    Authorship,
    Confidence,
    Fragment,
    PrivacyTier,
    VoiceRegister,
)
from creek.vault.links import link_safe_name, read_header_meta
from creek.vault.mutations import file_fingerprint
from creek.vault.notes_above import NotesAbove
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from contextlib import AbstractContextManager

    from creek._pacing import CpuPacer
    from creek.generate.voice_judge import VoiceExtraction, VoiceJudge
    from creek.vault.mutations import ContentMutationHold, Fingerprint

logger = logging.getLogger(__name__)

VOICE_REGISTERS: tuple[str, ...] = tuple(register.value for register in VoiceRegister)
"""All seven canonical voice registers from the Creek ontology."""

DEFAULT_MAX_PER_REGISTER: int = 20
"""Default cap on exemplars retained per register."""

DEFAULT_MIN_PER_REGISTER: int = 5
"""Registers with fewer than this many exemplars trigger a warning."""

_FRAGMENTS_SUBDIR: str = "01-Fragments"
"""Vault subdirectory scanned for fragment markdown files."""

_OTHER_AUTHORS_SEGMENT: str = "11-Other-Authors"
"""Vault path segment holding borrowed / AI-authored content (Issue #466).

Any fragment whose source path contains this segment is excluded from the
voice corpus regardless of its ``voice_weight``, as a defensive backstop
against voice drift.

Since #1213 this is a backstop to a real frontmatter gate rather than a
front-line defence, and it is **retained deliberately** — it still catches
a fragment whose ``source.author`` axis is absent or mis-set. It was never
load-bearing on its own: the walks only rglob :data:`_FRAGMENTS_SUBDIR`,
while :meth:`creek.vault.writer.VaultWriter._fragment_target_dir` routes
borrowed fragments to a vault-root ``11-Other-Authors/<slug>/`` that is
outside the scan root entirely. What this segment check actually catches
is a nested or symlinked occurrence *inside* ``01-Fragments/``.
"""

_SAMPLES_SUBPATH: tuple[str, str] = ("07-Voice", "Register-Samples")
"""Vault path where ranked exemplars are persisted."""

_QUALIFYING_CONFIDENCE: frozenset[str] = frozenset(
    {Confidence.SETTLED.value, Confidence.CONVICTION.value},
)
"""Confidence levels that make a fragment eligible as an exemplar."""

_SUMMARY_FILENAME: str = "_Summary.md"
"""Filename used for the per-register summary note."""

_SUMMARY_STEM: str = Path(_SUMMARY_FILENAME).stem
"""The summary's own stem, which no exemplar copy may claim.

Derived rather than restated so the reserved name cannot drift away from
the file it reserves.
"""

_MANIFEST_KEY: str = "exemplar_digests"
"""Summary frontmatter key holding one fingerprint per copy the run wrote."""

_ID_PATH_CHARS: frozenset[str] = frozenset({"/", "\\", "\x00"})
"""Characters that make a ``Fragment.id`` a path rather than a filename."""

_ID_DIRECTORY_NAMES: frozenset[str] = frozenset({"", ".", ".."})
"""Whole-id values that name a directory (or nothing) rather than a file."""

_NAME_MAX_BYTES: int = 255
"""POSIX ``NAME_MAX``: the byte length limit on a single filename.

255 on every filesystem creek runs on (APFS, ext4, XFS). The unit is bytes,
not characters, because that is what the kernel counts: a non-ASCII id
spends more of the budget than its length suggests.
"""


@dataclass(frozen=True)
class _ExemplarRecord:
    """Cached scoring data captured during ``collect_exemplars``.

    Attributes:
        body: The fragment's body, which the model reads to rank it (#2161).
        source_path: Original markdown path of the fragment, used by
            :meth:`VoiceExemplarCollector.save_exemplars` to copy the
            file into the register samples folder.
        fingerprint: The source file's fingerprint when it was read, which
            the write phase compares before trusting the read (#2337).
    """

    body: str
    source_path: Path
    fingerprint: Fingerprint | None


def _confidence_value(fragment: Fragment) -> str:
    """Return the fragment's voice confidence as a string (or empty)."""
    return str(fragment.voice.confidence) if fragment.voice.confidence else ""


def _register_value(fragment: Fragment) -> str:
    """Return the fragment's voice register as a string (or empty)."""
    return str(fragment.voice.voice_register) if fragment.voice.voice_register else ""


def audience_authority(
    fragment: Fragment,
    weighting: VoiceAudienceWeightingConfig,
) -> float:
    """Return the audience-authority multiplier for *fragment*.

    Combines a per-``privacy_tier`` factor (public-facing work outranks
    private writing) with a per-``representativeness`` factor (the owner's own
    and endorsed material outranks aspirational and borrowed material). Since
    #2161 it weights only the measured ``citation_density`` of a profile, so
    public-work citation habits dominate; which exemplars represent a register
    is the model's judgment, not a weighted score.

    A fragment whose file declared no ``privacy_tier`` reaches here as
    ``intimate`` — :func:`_load_fragment_with_body` materialises the declared
    tier (#1212) — and therefore scores ``0.0`` rather than ``unclassified``'s
    ``0.75``. That is deliberate and accepted: keyless content behaves exactly
    like declared-intimate content at every reader in this module, and on the
    ``allow_intimate=True`` path where it is still admitted a ``0.0`` only
    discounts its citation habits. Do not carve an exception out here — a second
    tier opinion inside one module is the bug #1079 and #1212 both were.

    Args:
        fragment: The candidate exemplar fragment.
        weighting: The audience-weighting configuration. When disabled every
            fragment returns ``1.0`` (the pre-weighting uniform ranking).

    Returns:
        A non-negative multiplier; ``0.0`` for tiers with no authority
        (e.g. ``intimate``). Unknown tier / representativeness values fall
        back to ``1.0`` so a new enum member never silently zeroes a fragment.
    """
    if not weighting.enabled:
        return 1.0
    privacy = weighting.privacy_tier_authority.get(str(fragment.privacy_tier), 1.0)
    representativeness = weighting.representativeness_authority.get(
        str(fragment.representativeness),
        1.0,
    )
    return privacy * representativeness


def _is_other_authors_path(md_file: Path) -> bool:
    """Return whether *md_file* lives under an ``11-Other-Authors`` segment.

    Borrowed and AI-authored content is captured under
    ``11-Other-Authors/`` and must never seed the voice corpus (Issue
    #466). The check matches whole path *segments* (via ``Path.parts``)
    rather than a substring of the full path, so a folder merely
    *containing* the text — e.g. ``my-11-Other-Authors-notes`` — does not
    trigger a false exclusion.

    Args:
        md_file: Path to a candidate fragment markdown file.

    Returns:
        ``True`` when any path component equals the
        ``11-Other-Authors`` segment, otherwise ``False``.
    """
    return _OTHER_AUTHORS_SEGMENT in md_file.parts


def _is_safe_sample_stem(fragment_id: str) -> bool:
    """Return whether *fragment_id* may be used as a bare sample filename.

    :meth:`VoiceExemplarCollector._persist_fragment` composes
    ``<register_dir>/{fragment.id}.md``, and ``Fragment.id`` is an
    unconstrained ``str`` carried over from an export
    (``creek/models.py``), so an id has four separate hazards to clear
    before it can name a file:

    * **Traversal.** A separator or a ``..`` component steers the write
      out of the register folder entirely — ``id="../../escape"`` lands
      in ``07-Voice/``.
    * **Emptiness.** An empty id writes ``.md``, whose ``Path.stem`` is
      ``".md"`` rather than the id, so the prune pass could never
      recognise the file as its own again.
    * **Length.** The name that has to fit in a directory entry is
      ``f"{id}.md"``, three bytes more than the id, and the limit is
      :data:`_NAME_MAX_BYTES`. An over-long name reaches ``shutil.copy2``
      and raises ``OSError`` (``ENAMETOOLONG``), which takes the whole
      command down. The bound is measured on the **encoded** name because
      the kernel's is: ids arrive verbatim from exports, and a non-ASCII
      one costs more bytes than it shows characters.
    * **Collision with the summary.** ``_Summary`` would send a verbatim
      fragment body to the path :meth:`VoiceExemplarCollector._write_summary`
      is about to write. Today the summary wins by writing last; a process
      killed in between leaves a fragment body in ``_Summary.md`` instead
      — a file the prune exempts *by name* and so never cleans up.

    Same reasoning as the register guard in
    :meth:`VoiceProfileGenerator.write_profile`; the response differs
    because one unusable id is one unusable exemplar rather than a
    malformed call, so the collector skips it and goes on saving the rest.

    Windows device names (``CON``, ``NUL``), NTFS alternate data streams,
    and Unicode-normalisation collisions are deliberately **not** handled
    here — they are tracked in issue #1214, not overlooked.

    Args:
        fragment_id: The candidate id.

    Returns:
        ``True`` when ``f"{fragment_id}.md"`` is a plain filename that
        resolves inside its own directory and fits in a directory entry.
    """
    if fragment_id in _ID_DIRECTORY_NAMES or fragment_id == _SUMMARY_STEM:
        return False
    if any(char in fragment_id for char in _ID_PATH_CHARS):
        return False
    filename = f"{fragment_id}.md"
    if Path(filename).name != filename:
        return False
    return len(filename.encode("utf-8")) <= _NAME_MAX_BYTES


def _eligible_register(
    fragment: Fragment,
    *,
    allow_intimate: bool,
) -> str | None:
    """Return the fragment's register if it qualifies as an exemplar.

    Args:
        fragment: Candidate fragment.
        allow_intimate: When ``False``, ``intimate`` privacy tier
            fragments are rejected.

    Returns:
        The canonical register string when the fragment is self-authored
        and has qualifying confidence, a positive ``voice_weight``, allowed
        privacy tier, and a canonical register; otherwise ``None``.
    """
    # Authorship gate (Issue #1213), first because it is the primary one:
    # this is what enforces the guarantee
    # :attr:`~creek.models.Fragment.voice_proxy_eligible` documents — that
    # AI-, collaborator- and other-authored prose can never train the voice
    # proxy. Before this clause the corpus consulted no authorship axis at
    # all, and the two gates below were the whole defence.
    #
    # Re-derived rather than delegated to the property, exactly as
    # :func:`creek.generate.skills._is_snapshot_fragment` is and for the
    # same documented reason: the property bakes in the INTIMATE exclusion,
    # while ``allow_intimate=True`` deliberately overrides it, so
    # ``return fragment.voice_proxy_eligible`` would silently revoke the
    # operator's opt-in to their *own* intimate writing.
    #
    # Compared by value, not identity: ``FragmentSource`` sets
    # ``use_enum_values=True``, so ``author`` is a plain ``str`` at runtime.
    # Deliberately
    # not ``Authorship(...) is Authorship.SELF``, which raises on a
    # hand-corrupted frontmatter value instead of failing closed.
    if str(fragment.source.author) != Authorship.SELF.value:
        return None
    # Voice-fidelity backstop (Issue #466): ``ai-as-user`` content is
    # stamped ``voice_weight=0.0`` at ingest, which refuses it a second
    # time even if its authorship axis is ever mis-set. ``voice_weight`` is
    # already coerced to a float in ``[0, 1]`` by the model, so a plain
    # comparison is safe.
    if fragment.voice_weight <= 0:
        return None
    if _confidence_value(fragment) not in _QUALIFYING_CONFIDENCE:
        return None
    # Through the canonical reader, so a tier nobody recognises is refused as
    # ``intimate`` rather than admitted as "not intimate" (#1743).
    if not allow_intimate and tier_of(fragment) is PrivacyTier.INTIMATE:
        return None
    register = _register_value(fragment)
    if register not in VOICE_REGISTERS:
        return None
    return register


class _JsonlWriter:
    """Append-only JSONL writer used by the streaming exemplar accumulator.

    Holds the file handle open for the duration of the walk so each
    appended line costs an ``fwrite`` rather than an ``open + close``,
    and flushes/closes the handle when the caller invokes
    :meth:`close` (or the surrounding context manager exits).
    """

    def __init__(self, path: Path) -> None:
        """Open *path* for append-binary writing."""
        path.parent.mkdir(parents=True, exist_ok=True)
        # Binary mode keeps newlines pristine across platforms; we do
        # the encoding ourselves so a stray non-UTF8 char surfaces
        # immediately rather than silently coercing.
        self._fp = path.open("ab")

    def append(self, payload: dict[str, object]) -> None:
        """Serialise *payload* as a single JSON line and append it.

        Each line is flushed to the OS so an interrupted run (SIGKILL,
        OOM) leaves a coherent prefix rather than half a line. The
        flush is per-line; the kernel still buffers to disk, so this
        is a debuggability gain rather than a durability guarantee.
        """
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._fp.write(line)
        self._fp.flush()

    def close(self) -> None:
        """Flush and close the underlying file handle."""
        if not self._fp.closed:
            self._fp.flush()
            self._fp.close()


def _spooled_fingerprint(value: object) -> Fingerprint | None:
    """Return a spooled ``fingerprint`` value as a fingerprint, or ``None``."""
    if (
        isinstance(value, list)
        and len(value) == len(("inode", "size", "mtime_ns"))
        and all(isinstance(part, int) for part in value)
    ):
        inode, size, mtime_ns = value
        return inode, size, mtime_ns
    return None


def _iter_exemplars_from_jsonl(jsonl_path: Path) -> Iterator[_Spooled]:
    """Yield each exemplar a streaming-accumulator JSONL file holds, with its source.

    Lines that fail to parse are skipped with a debug log entry so a
    partial flush under interrupt does not poison the rest of the
    register's analysis.
    """
    with jsonl_path.open("r", encoding="utf-8") as fp:
        for line in fp:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                logger.debug("Skipping malformed exemplar line in %s", jsonl_path)
                continue
            if not isinstance(payload, dict):
                continue
            fragment_data = payload.get("fragment")
            body = payload.get("body")
            source = payload.get("source")
            if (
                not isinstance(fragment_data, dict)
                or not isinstance(body, str)
                or not isinstance(source, str)
            ):
                continue
            try:
                fragment = Fragment.model_validate(fragment_data)
            except ValidationError:
                logger.debug("Skipping invalid fragment payload in %s", jsonl_path)
                continue
            yield _Spooled(
                exemplar=Exemplar(fragment=fragment, body=body),
                source=Path(source),
                fingerprint=_spooled_fingerprint(payload.get("fingerprint")),
            )


def _load_fragment_with_body(
    md_file: Path,
) -> tuple[Fragment, str, dict[str, object]] | None:
    """Parse *md_file* into a Fragment and return it with body and raw frontmatter.

    The returned model carries the **declared** tier: this loader overwrites
    ``privacy_tier`` with
    :func:`~creek.classify.privacy_filter.raw_privacy_tier` of the raw
    frontmatter, so a file with no ``privacy_tier`` key resolves to
    ``INTIMATE`` (``creek/classify/privacy_filter.py:409-415``) instead of
    reaching the consent gate as Pydantic's ``unclassified`` default (#1212).
    That doctrine is not new here — "the tier field is missing → ``intimate``"
    is already published to every vault at
    ``creek/templates/skills/privacy-tier.SKILL.md:27`` — and the shape is
    copied verbatim from :func:`creek.generate.mining._admitted_liminal_entry`
    (``creek/generate/mining.py:441``), which closed the identical hole in
    #1079. Doing it once, at the single loader every walk in this module goes
    through, is what makes all three walks see one tier per file.

    The substitution is **one-way**: it can only ever refuse more. Whenever the
    key is present the two readers agree — both read the same dict, and an
    unparseable value already failed ``model_validate`` above — so the only
    fragment whose tier moves is the keyless one, and it moves towards
    ``intimate``.

    The raw frontmatter is still returned alongside the model because the
    ceiling gate (#968) runs *before* the consent gate at each walk and takes
    raw: :func:`~creek.classify.privacy_filter.within_ceiling` must keep
    reading frontmatter rather than a model, since the tier it needs precedes
    validation.

    One subtlety the callers depend on: ``Fragment``'s config is
    ``use_enum_values=True`` (``creek/models.py:766``), so ``privacy_tier`` is
    normally a plain ``str`` at runtime, and ``model_copy(update=...)``
    bypasses validation — after this substitution that one field holds a
    genuine :class:`~creek.models.PrivacyTier` member. Every reader survives
    because ``PrivacyTier`` is a ``StrEnum`` (``creek/models.py:333``):
    ``str(member)`` is the value, ``model_dump(mode="json")`` emits the value,
    and ``!=`` against another tier compares by value.

    Args:
        md_file: Markdown file to read.

    Returns:
        A ``(fragment, body, raw)`` triple whose fragment carries the declared
        tier, or ``None`` when the file is not a valid fragment record
        (unreadable, wrong type, or invalid frontmatter).
    """
    try:
        post = frontmatter.load(str(md_file))
    except FRONTMATTER_LOAD_ERRORS:
        logger.debug("Skipping unreadable markdown file: %s", md_file)
        return None
    metadata = post.metadata
    if metadata.get("type") != "fragment":
        return None
    try:  # noqa: TRY101  # Separate failure modes: file IO vs schema validation each return None with distinct debug logs.
        fragment = Fragment.model_validate(metadata)
    except ValidationError:
        logger.debug("Skipping invalid fragment frontmatter: %s", md_file)
        return None
    # Materialised unconditionally: for a file that reaches this line the key
    # is either absent (the one case that changes) or a valid tier string that
    # ``raw_privacy_tier`` reads back identically off the same dict. A guard
    # would only add an arm that can never be taken.
    declared = fragment.model_copy(
        update={"privacy_tier": raw_privacy_tier(metadata)},
    )
    return declared, post.content, metadata


def _sample_digest(stem: str) -> str:
    """Return the manifest fingerprint of a sample filename *stem*.

    The manifest records fingerprints rather than the ids themselves
    because of where it lives — the frontmatter of ``_Summary.md``, an
    ordinary ``.md`` file inside the vault. ``creek purge`` rewrites
    **every** ``.md`` in the vault in place, replacing a purged id with
    ``[purged]`` (``creek/purge/engine.py``). A plaintext manifest is
    therefore edited out from under the prune by the very command whose
    leftovers the prune exists to remove, leaving the copy undeletable. A
    digest survives that rewrite untouched, so the copy stays deletable.

    **This is a stability property, not an erasure guarantee.** The digest
    is unsalted SHA-256 over a low-entropy, enumerable value: fragment ids
    come verbatim from exports, so anyone holding a candidate id list can
    confirm membership by recomputing the digest, including after a purge.
    The manifest is therefore best understood as a *confirmable* record of
    which ids this folder once held, not as an anonymised one. It is
    accepted because the alternative — a plaintext ledger somewhere purge
    cannot reach — is strictly worse residue, and because the prune it
    enables removes the fragment *bodies*, which are the sensitive part.
    Domain-separating the digest (HMAC under a per-vault key) would close
    the confirmation gap and is the obvious upgrade if that judgement ever
    changes.

    Args:
        stem: The sample filename stem — equivalently the fragment id,
            since :meth:`VoiceExemplarCollector._persist_fragment` writes
            ``f"{fragment.id}.md"``.

    Returns:
        The hex digest recorded for *stem*.
    """
    return hashlib.sha256(stem.encode("utf-8")).hexdigest()


def _read_sample_manifest(register_dir: Path) -> frozenset[str]:
    """Return the digests the previous run recorded writing into *register_dir*.

    A missing, unreadable, or manifest-less summary yields an empty set,
    which makes the prune a no-op. That is the safe direction: the
    collector deletes only what it can prove it wrote, so a lost record
    costs a stale copy rather than an operator's file.

    The header is read with :func:`~creek.vault.links.read_header_meta`, which
    folds every unreadable shape into that empty mapping — and, unlike
    ``frontmatter.load``, never splats the parsed header into keyword
    arguments, so a non-string frontmatter key no longer raises ``TypeError``
    out of a prune (#1475). Only :data:`_MANIFEST_KEY` is read; the summary's
    body is not consulted.

    Header-only reading carries the same three deliberate consequences #1416
    accepted and documents in full at
    :func:`creek.generate.synchronicity._existing_synchronicity_pairs`: the
    ``---`` fence must open line 1, the 200-line / 64 KB header caps apply, and
    a note carrying a stray non-string key is tolerated rather than rejected.

    Args:
        register_dir: The register's samples folder, which may not exist.

    Returns:
        Every entry recorded under :data:`_MANIFEST_KEY`, read as text —
        the note is on disk and may have been hand-edited, and an entry
        that is not a digest simply matches no file.
    """
    summary_path = register_dir / _SUMMARY_FILENAME
    if not summary_path.is_file():
        return frozenset()
    recorded = read_header_meta(summary_path).get(_MANIFEST_KEY)
    if not isinstance(recorded, list):
        return frozenset()
    return frozenset(str(entry) for entry in recorded)


def _summary_judged(register_dir: Path) -> bool:
    """Return whether *register_dir*'s summary says a model chose its copies.

    Args:
        register_dir: The register's samples folder, which may not exist.

    Returns:
        ``True`` only when the summary carries ``derived_by: model``.
    """
    summary_path = register_dir / _SUMMARY_FILENAME
    if not summary_path.is_file():
        return False
    return read_header_meta(summary_path).get(DERIVED_BY_KEY) == DERIVED_BY_MODEL


@dataclass(frozen=True)
class OwnerVoiceSample:
    """One owner-authored register sample admitted for revoice grounding.

    Attributes:
        register: The canonical register folder it was saved under.
        body: The sample's prose, without frontmatter.
    """

    register: str
    body: str


def _owner_sample(
    md_file: Path, override: PrivacyTierOverride
) -> OwnerVoiceSample | None:
    """Return *md_file* as an owner sample if every gate admits it, else ``None``.

    The samples folder is one an operator also curates by hand, so a file's
    location proves nothing. Each sample is re-screened on its own
    frontmatter: self-authored, positive ``voice_weight`` (an AI draft is
    stamped ``0.0``), qualifying confidence and canonical register through
    :func:`_eligible_register`, then admitted by tier at *override*.
    """
    if md_file.name == _SUMMARY_FILENAME or md_file.is_symlink():
        return None
    loaded = _load_fragment_with_body(md_file)
    if loaded is None:
        return None
    fragment, body, _raw = loaded
    if not tier_within_override(PrivacyTier(str(fragment.privacy_tier)), override):
        return None
    if _eligible_register(fragment, allow_intimate=True) is None or not body.strip():
        return None
    return OwnerVoiceSample(register=md_file.parent.name, body=body.strip())


def load_owner_voice_samples(
    vault_path: Path, *, override: PrivacyTierOverride
) -> list[OwnerVoiceSample]:
    """Load the persisted register samples a revoice may be grounded in.

    Reads only ``07-Voice/Register-Samples/<canonical register>/*.md``, as
    written by :meth:`VoiceExemplarCollector.save_exemplars`. It does not
    follow symlinks and never walks the corpus, so it costs at most
    :data:`DEFAULT_MAX_PER_REGISTER` files per register.

    Args:
        vault_path: The vault root.
        override: The admission ceiling; samples above it are skipped.

    Returns:
        Admitted samples in a stable (register, filename) order.
    """
    root = vault_path.joinpath(*_SAMPLES_SUBPATH)
    found = (
        _owner_sample(md_file, override)
        for register in VOICE_REGISTERS
        if (root / register).is_dir() and not (root / register).is_symlink()
        for md_file in vault_markdown(vault_path, root / register, recursive=False)
    )
    return [sample for sample in found if sample is not None]


def _released(hold: ContentMutationHold | None) -> AbstractContextManager[None]:
    """Let *hold* go for a block, or do nothing when there is no hold (#2337).

    Args:
        hold: The pass's content-lock hold, or ``None`` (the CLI, a test).

    Returns:
        A context manager that releases the lock for its block.
    """
    return nullcontext() if hold is None else hold.released()


def _pace(pacer: CpuPacer | None, hold: ContentMutationHold | None = None) -> None:
    """Consult *pacer* when there is one, with *hold* let go meanwhile.

    The voice pass reads every fragment twice and copies each sample; on a
    managed vault's shared core that ran flat out until #2226. The ``/v1`` job
    passes the managed pacer; the CLI passes none, like ``creek report``.

    A paced sleep never holds the content lock (#2337): the ``/v1`` job passes
    its hold, and every consultation lets it go, so an upload is not refused
    ``busy`` for the length of a paced pass. Whatever was read before the
    release is read again before anything is written from it
    (:func:`_reread`).
    """
    if pacer is None:
        return
    with _released(hold):
        pacer.pace()


@dataclass(frozen=True)
class _Admitted:
    """A fragment file every voice gate admitted, as it was read.

    Attributes:
        register: The canonical register it belongs to.
        fragment: Its model, carrying the declared tier (#1212).
        body: Its prose body.
        fingerprint: Its file's fingerprint, taken before the read.
    """

    register: str
    fragment: Fragment
    body: str
    fingerprint: Fingerprint | None


@dataclass(frozen=True)
class _Spooled:
    """One exemplar the profiles walk spooled, with where it was read from.

    Attributes:
        exemplar: The fragment and its body.
        source: The file it was read from.
        fingerprint: That file's fingerprint when it was read.
    """

    exemplar: Exemplar
    source: Path
    fingerprint: Fingerprint | None


def _admit(
    md_file: Path,
    *,
    override: PrivacyTierOverride,
    allow_intimate: bool,
    notes_above: NotesAbove,
) -> _Admitted | None:
    """Read *md_file* and return it if the ceiling and consent gates admit it.

    The fingerprint is taken before the read, so a write that races the read
    can only make a later comparison fail, never pass.

    Args:
        md_file: A candidate fragment file.
        override: The caller's tier ceiling (#968).
        allow_intimate: The consent gate's setting.
        notes_above: How private the note is that a part was split from.

    Returns:
        The admitted fragment, or ``None``.
    """
    fingerprint = file_fingerprint(md_file)
    loaded = _load_fragment_with_body(md_file)
    if loaded is None:
        return None
    fragment, body, raw = loaded
    fragment, raw = notes_above.cover(fragment), notes_above.mark(raw)
    # Ceiling gate (#968), above the consent gate: an above-ceiling
    # fragment must not reach the corpus even when the operator has
    # opted the voice proxy in to intimate content.
    if not within_ceiling(raw, override):
        return None
    register = _eligible_register(fragment, allow_intimate=allow_intimate)
    if register is None:
        return None
    return _Admitted(register, fragment, body, fingerprint)


def _reread(
    source: Path,
    *,
    register: str,
    override: PrivacyTierOverride,
    allow_intimate: bool,
) -> _Admitted | None:
    """Read *source* again, under the lock, after it changed since it was read.

    A pass that let the content lock go may not write from what it read
    before (#2337): a fragment withdrawn, re-tiered or edited meanwhile is
    read afresh, and kept only if every gate still admits it to *register*.

    Args:
        source: The fragment file.
        register: The register it was read into.
        override: The caller's tier ceiling.
        allow_intimate: The consent gate's setting.

    Returns:
        The fragment as it now is, or ``None`` when it is gone, no longer
        admitted, or has moved to another register.
    """
    vault_path = next(
        folder.parent for folder in source.parents if folder.name == _FRAGMENTS_SUBDIR
    )
    admitted = _admit(
        source,
        override=override,
        allow_intimate=allow_intimate,
        notes_above=NotesAbove(vault_path),
    )
    if admitted is None or admitted.register != register:
        return None
    return admitted


class VoiceExemplarCollector:
    """Collect, rank, and persist voice exemplars from the vault.

    The collector caches per-fragment bodies and source paths during
    :meth:`collect_exemplars` so that :meth:`rank_exemplars` and
    :meth:`save_exemplars` can reuse the data without re-reading disk.
    Calling ``rank_exemplars`` or ``save_exemplars`` before
    ``collect_exemplars`` still works — fragments without cached data
    are ranked from an empty body and fall back to in-memory serialisation.

    Which exemplars are kept is the model's judgment (#2161): :attr:`judge`
    ranks each register. With no judge, or a refused call, no new sample is
    chosen; the register's earlier copies whose fragment is still eligible
    stay, the rest are pruned, and the refusal is kept in :attr:`unjudged`.

    Attributes:
        max_per_register: Maximum exemplars retained per register after
            ranking.
        min_per_register: Minimum exemplars expected per register; below
            this threshold the collector emits a warning.
        allow_intimate: When ``True``, fragments tagged ``intimate``
            participate in collection. Defaults to ``False``. A *consent*
            gate, not a ceiling one — see :attr:`override`.
        override: The caller's tier ceiling (#968). Additive to
            :attr:`allow_intimate`: a fragment is collected only when both
            admit it.
        judge: The model that ranks each register, or ``None``.
        pacer: The CPU pacer consulted before each fragment read and after
            each sample written (#2226), or ``None`` to run unpaced.
        hold: The content-lock hold the pass runs under, let go while the
            pacer is consulted (#2337), or ``None`` when the caller keeps
            whatever it holds for the whole pass.
        unjudged: Register to refusal, for the last :meth:`save_exemplars`.
    """

    def __init__(
        self,
        *,
        max_per_register: int = DEFAULT_MAX_PER_REGISTER,
        min_per_register: int = DEFAULT_MIN_PER_REGISTER,
        allow_intimate: bool = False,
        override: PrivacyTierOverride = PrivacyTierOverride.ALL,
        audience_weighting: VoiceAudienceWeightingConfig | None = None,
        judge: VoiceJudge | None = None,
        pacer: CpuPacer | None = None,
        hold: ContentMutationHold | None = None,
    ) -> None:
        """Initialise the collector.

        Args:
            max_per_register: Cap on exemplars retained per register.
                Must be at least 1.
            min_per_register: Minimum exemplars per register before a
                warning is emitted. Must be at least 1.
            allow_intimate: Whether to include ``intimate`` privacy tier
                fragments. Defaults to ``False``. This is the FEAT opt-in
                for the voice proxy, which
                ``creek/templates/skills/privacy-tier.SKILL.md:47`` requires
                "even with ``--include-tier intimate``" — so it is *not*
                superseded by *override* and the two must stay separate.
            override: Tier ceiling for the corpus walk (#968). Defaults to
                :attr:`~creek.classify.privacy_filter.PrivacyTierOverride.ALL`,
                meaning "no ceiling declared", so adding it is a genuine
                no-op for every caller that predates #968. The default is
                safe because both production report surfaces state an
                override explicitly, which
                ``tests/test_mcp_report_tier_ceiling.py``'s
                ``test_production_report_callers_always_state_an_override``
                enforces structurally.
            audience_weighting: Graduated audience-authority multipliers.
                Since #2161 they no longer rank: :class:`VoiceProfileGenerator`
                reads them off its collector to weight the measured
                ``citation_density``. They can never admit or exclude a
                fragment — membership belongs to :func:`within_ceiling` and
                :meth:`_eligible_register` alone. (The fingerprint path
                differs: ``if weight > 0.0`` at
                ``creek/generate/ai_style/fingerprint.py`` makes a zero
                authority a genuine membership gate there. See #1313.)
            judge: The model that ranks each register's samples (#2161).
                ``None`` means no model, and no sample is chosen.
            pacer: The CPU pacer the walk and the copies consult (#2226).
                ``None`` runs unpaced; pacing never changes what is chosen
                or written.
            hold: The content-lock hold to let go while the pacer is
                consulted (#2337). Each register is read again under it
                before it is written, so letting go never writes a stale
                read.

        Raises:
            ValueError: If ``max_per_register`` or ``min_per_register``
                is less than 1, or if ``min_per_register`` exceeds
                ``max_per_register``.
        """
        if max_per_register < 1:
            msg = f"max_per_register must be >= 1, got {max_per_register}"
            raise ValueError(msg)
        if min_per_register < 1:
            msg = f"min_per_register must be >= 1, got {min_per_register}"
            raise ValueError(msg)
        if min_per_register > max_per_register:
            msg = (
                f"min_per_register ({min_per_register}) "
                f"> max_per_register ({max_per_register})"
            )
            raise ValueError(msg)
        self.max_per_register = max_per_register
        self.min_per_register = min_per_register
        self.allow_intimate = allow_intimate
        self.override = override
        self.audience_weighting = audience_weighting or VoiceAudienceWeightingConfig()
        self.judge = judge
        self.pacer = pacer
        self.hold = hold
        self.unjudged: dict[str, VoiceJudgmentRefusedError] = {}
        self._records: dict[str, _ExemplarRecord] = {}

    # ---- Collection ----

    def collect_exemplars(self, vault_path: Path) -> dict[str, list[Fragment]]:
        """Scan ``01-Fragments/`` and group qualifying exemplars by register.

        Fragments are kept when they are **self-authored** (#1213), their
        ``voice.confidence`` is ``settled`` or ``conviction``, their
        ``voice_weight`` is positive, and their ``voice.register`` is set.
        Intimate privacy tier fragments are filtered out unless
        :attr:`allow_intimate` is ``True``, and so are untiered ones — a file
        with no ``privacy_tier`` key reads as ``intimate`` at every gate
        (#1212; see :func:`_load_fragment_with_body`). Every fragment must
        additionally sit within :attr:`override` (#968). Each register key
        in the returned dict is always present; empty registers map to
        ``[]``.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            Dict mapping every voice register to its qualifying
            fragments, in the order they were discovered on disk.
        """
        self._records = {}
        buckets: dict[str, list[Fragment]] = {reg: [] for reg in VOICE_REGISTERS}
        fragments_dir = vault_path / _FRAGMENTS_SUBDIR
        if not fragments_dir.is_dir():
            self._warn_below_minimum(buckets)
            return buckets

        notes_above = NotesAbove(vault_path)
        for md_file in vault_markdown(vault_path, fragments_dir):
            # Defensive path gate (Issue #466): skip borrowed / AI-authored
            # content under ``11-Other-Authors`` before parsing, so it never
            # reaches the voice corpus even if symlinked or the scan root
            # later broadens.
            if _is_other_authors_path(md_file):
                continue
            _pace(self.pacer, self.hold)
            admitted = _admit(
                md_file,
                override=self.override,
                allow_intimate=self.allow_intimate,
                notes_above=notes_above,
            )
            if admitted is None:
                continue
            buckets[admitted.register].append(admitted.fragment)
            self._records[admitted.fragment.id] = _ExemplarRecord(
                body=admitted.body,
                source_path=md_file,
                fingerprint=admitted.fingerprint,
            )

        self._warn_below_minimum(buckets)
        return buckets

    def collect_all_exemplars(self, vault_path: Path) -> list[Exemplar]:
        """Collect every qualifying exemplar across all registers, with bodies.

        Shares the eligibility gate with :meth:`collect_exemplars`
        (self-authored, ``settled`` or ``conviction`` confidence, positive
        ``voice_weight``, a set register, intimate — and, since #1212,
        untiered — filtered unless :attr:`allow_intimate`, within
        :attr:`override`, ``11-Other-Authors`` excluded) but returns a flat
        :class:`Exemplar` list — fragment paired
        with its on-disk body — rather than per-register ``Fragment`` buckets.
        Consumers that need the whole voice corpus as one unit (e.g. the
        lexicon) use this so they share a single source of truth for *which*
        fragments count as exemplars.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            Every qualifying exemplar with its body, in on-disk discovery order.
        """
        fragments_dir = vault_path / _FRAGMENTS_SUBDIR
        exemplars: list[Exemplar] = []
        if not fragments_dir.is_dir():
            return exemplars
        notes_above = NotesAbove(vault_path)
        for md_file in vault_markdown(vault_path, fragments_dir):
            if _is_other_authors_path(md_file):
                continue
            # Never let go of a hold here: nothing re-reads this walk.
            _pace(self.pacer)
            admitted = _admit(
                md_file,
                override=self.override,
                allow_intimate=self.allow_intimate,
                notes_above=notes_above,
            )
            if admitted is not None:
                exemplars.append(
                    Exemplar(fragment=admitted.fragment, body=admitted.body)
                )
        return exemplars

    def _eligible_register(self, fragment: Fragment) -> str | None:
        """Return the fragment's register if it qualifies, else ``None``.

        This answers the *consent* question only (``allow_intimate``, plus
        authorship / confidence / voice-weight / register eligibility).
        The *ceiling*
        question is asked separately by
        :func:`~creek.classify.privacy_filter.within_ceiling` at each walk,
        because it needs the raw frontmatter this method never sees. Do not
        collapse the two: one is the operator's opt-in to voice-proxy
        training, the other is the caller's declared ceiling, and a fragment
        needs both.

        The tier this method reads off the model *is* the declared one, even
        though it never sees frontmatter, because
        :func:`_load_fragment_with_body` materialised it there first (#1212).
        The model still cannot distinguish "no key on disk" from an explicit
        ``unclassified`` — it does not have to: the loader has already
        resolved the keyless case to ``intimate``, and the model value
        ``UNCLASSIFIED`` keeps its #876 standing here.
        """
        return _eligible_register(fragment, allow_intimate=self.allow_intimate)

    def _warn_below_minimum(self, buckets: dict[str, list[Fragment]]) -> None:
        """Emit a warning for registers with some but too few exemplars.

        Registers with zero exemplars are silently skipped — a warning
        is only useful when a register *has* data but not enough.
        """
        for register, frags in buckets.items():
            if 0 < len(frags) < self.min_per_register:
                logger.warning(
                    "Voice register %r has only %d exemplars (minimum %d).",
                    register,
                    len(frags),
                    self.min_per_register,
                )

    # ---- Ranking ----

    def rank_exemplars(
        self, register: str, fragments: list[Fragment]
    ) -> list[Fragment]:
        """Return the model's best ``max_per_register`` of *fragments*, best first.

        The model reads each candidate's cached body (an empty one when the
        fragment was not collected first) and its audience, and chooses
        (#2161). Nothing is scored here.

        Args:
            register: The canonical register the fragments share.
            fragments: Fragments to rank. May be empty.

        Returns:
            Up to :attr:`max_per_register` fragments, the model's order.

        Raises:
            VoiceJudgmentRefusedError: When there is no judge, no route may
                see a candidate, or a call failed or came back unusable.
            RequestKeyRejectedError: When the writer's relayed key was
                refused.
        """
        if not fragments:
            return []
        if self.judge is None:
            raise VoiceJudgmentRefusedError(unavailable=True)
        candidates = [
            Exemplar(fragment=fragment, body=self._body(fragment))
            for fragment in fragments
        ]
        ranked = self.judge.rank(register, candidates, self.max_per_register)
        return [exemplar.fragment for exemplar in ranked]

    def _body(self, fragment: Fragment) -> str:
        """Return *fragment*'s cached body, or an empty one."""
        record = self._records.get(fragment.id)
        return "" if record is None else record.body

    # ---- Persistence ----

    def save_exemplars(
        self,
        exemplars: dict[str, list[Fragment]],
        vault_path: Path,
        *,
        on_prune: Callable[[Path], None] | None = None,
        on_persist: Callable[[Path], None] | None = None,
    ) -> dict[str, Path]:
        """Copy ranked exemplars into ``07-Voice/Register-Samples/<register>/``.

        For every register named in *exemplars* the collector first prunes
        the copies an earlier run recorded writing (#879), then — for the
        non-empty ones — creates the destination folder, copies (or
        rewrites) up to :attr:`max_per_register` of the top-ranked
        fragments, and writes a ``_Summary.md`` note recording statistics
        about the cohort. A register that has just emptied keeps neither:
        its existing summary is rewritten to an honest zero rather than
        left describing the cohort that has gone.

        Fragments in each register bucket are ranked internally via
        :meth:`rank_exemplars` before being persisted — callers do not
        need to pre-rank. A register whose ranking is refused keeps only
        its earlier copies whose fragment is still in the bucket, and is
        recorded in :attr:`unjudged`.

        Args:
            exemplars: Mapping of register → fragments, typically the
                output of :meth:`collect_exemplars`. Non-canonical
                register keys are skipped with a debug log entry, and are
                not pruned either: an unrecognised key describes a folder
                this collector never wrote.
            vault_path: Path to the root of the Obsidian vault.
            on_prune: Invoked once per deleted copy, with its path.
                Deletion is the half of this pass the return value cannot
                describe, and ``creek fill`` runs it unattended, so the
                CLI passes a collector here to report it (#879).
            on_persist: Invoked once per exemplar copy written, with its
                path. The returned mapping counts registers, not copies, and
                the ``/v1`` voice job reports copies (#2153).

        Returns:
            Mapping of register → path of the written summary note, one
            entry per register that had exemplars to rank. A register that
            has just lost its last exemplar gets its existing summary
            rewritten to an honest zero, but is deliberately **absent**
            from the mapping: callers count these entries as samples
            written, and that register had none.
        """
        samples_root = vault_path.joinpath(*_SAMPLES_SUBPATH)
        summaries: dict[str, Path] = {}
        self.unjudged = {}
        for register, fragments in exemplars.items():
            if register not in VOICE_REGISTERS:
                logger.debug("Skipping unknown voice register %r", register)
                continue
            summary = self._save_register(
                register,
                fragments,
                samples_root / register,
                on_prune,
                on_persist,
            )
            if summary is not None:
                summaries[register] = summary
        return summaries

    def _save_register(
        self,
        register: str,
        fragments: list[Fragment],
        register_dir: Path,
        on_prune: Callable[[Path], None] | None,
        on_persist: Callable[[Path], None] | None = None,
    ) -> Path | None:
        """Prune, persist, and summarise a single register.

        Args:
            register: The canonical register being saved.
            fragments: Every candidate fragment collected for it.
            register_dir: Its samples folder, which may not exist yet.
            on_prune: Per-deletion callback, forwarded to
                :meth:`_prune_stale_copies`.
            on_persist: Per-copy callback, invoked with each written path.

        Returns:
            Path of the summary note describing this run's cohort, or
            ``None`` when the register had nothing to rank.
        """
        fragments = self._reread_changed(register, fragments)
        try:
            ranked = self.rank_exemplars(register, fragments)
            judged = True
        except VoiceJudgmentRefusedError as refusal:
            self.unjudged[register] = refusal
            ranked = self._retained(fragments, register_dir)
            # The copies kept are the earlier run's; they stay the model's
            # only if that run's summary said so (#2163).
            judged = _summary_judged(register_dir)
        # Above the empty-bucket branch on purpose: a register that lost
        # every exemplar is exactly the case with the most to clear.
        self._prune_stale_copies(register_dir, {f.id for f in ranked}, on_prune)
        if not ranked:
            self._rewrite_emptied_summary(register, register_dir)
            return None
        register_dir.mkdir(parents=True, exist_ok=True)
        # Only the fragments that actually reached disk are summarised: an
        # id the filename guard rejected must not be counted, wikilinked,
        # or recorded in the manifest, because a manifest entry for a file
        # that was never written aims the next run's prune at a phantom.
        persisted: list[Fragment] = []
        for fragment in ranked:
            written = self._persist_fragment(fragment, register_dir)
            if written is None:
                continue
            persisted.append(fragment)
            if on_persist is not None:
                on_persist(written)
        summary = self._write_summary(register, persisted, register_dir, judged=judged)
        self._pace_written(len(persisted))
        return summary

    def _reread_changed(
        self, register: str, fragments: list[Fragment]
    ) -> list[Fragment]:
        """Return *fragments* as they are now, reading again any that changed.

        Called under the lock before a register is ranked and written. The
        walk let the lock go at every pacer consultation (#2337), so a
        fragment may have been withdrawn, re-tiered or edited since it was
        read; one whose file no longer matches its read is read again and
        kept only if it is still admitted to *register*. A fragment with no
        cached record was never read from disk here, and is kept as given.

        Args:
            register: The register being written.
            fragments: Its candidates, as the walk read them.

        Returns:
            The candidates every gate admits now, in the walk's order.
        """
        kept: list[Fragment] = []
        for fragment in fragments:
            record = self._records.get(fragment.id)
            if record is None or (
                file_fingerprint(record.source_path) == record.fingerprint
            ):
                kept.append(fragment)
                continue
            del self._records[fragment.id]
            fresh = _reread(
                record.source_path,
                register=register,
                override=self.override,
                allow_intimate=self.allow_intimate,
            )
            if fresh is None:
                continue
            self._records[fresh.fragment.id] = _ExemplarRecord(
                body=fresh.body,
                source_path=record.source_path,
                fingerprint=fresh.fingerprint,
            )
            kept.append(fresh.fragment)
        return kept

    def _pace_written(self, written: int) -> None:
        """Consult the pacer once per sample just written, the lock let go.

        A register's samples, prune and summary are written as one unit under
        the lock; the pacer is consulted afterwards rather than between the
        copies, so its sleeps never fall inside a unit (#2337).

        Args:
            written: How many samples the register wrote.
        """
        if self.pacer is None or not written:
            return
        with _released(self.hold):
            for _ in range(written):
                self.pacer.pace()

    @staticmethod
    def _retained(fragments: list[Fragment], register_dir: Path) -> list[Fragment]:
        """Return the earlier copies a refused ranking keeps, by id.

        Only a copy the previous summary records writing, whose fragment is
        still eligible, stays: no new sample is chosen without a model, and a
        fragment that left the corpus is still pruned (#879).

        Args:
            fragments: The register's eligible fragments now.
            register_dir: Its samples folder, which may not exist.

        Returns:
            The fragments whose copies stay.
        """
        manifest = _read_sample_manifest(register_dir)
        return sorted(
            (
                fragment
                for fragment in fragments
                if _sample_digest(fragment.id) in manifest
                and (register_dir / f"{fragment.id}.md").is_file()
            ),
            key=lambda fragment: fragment.id,
        )

    def _rewrite_emptied_summary(self, register: str, register_dir: Path) -> None:
        """Rewrite the summary of a register that has just lost every exemplar.

        The prune removes the copies, but the summary an earlier run wrote
        outlives them and goes on naming the departed fragments by id
        **and title**, and goes on reporting the ``tier_ceiling`` of a
        corpus that no longer exists. That residue is introduced by the
        prune pass itself, so it is the prune pass that has to clear it
        (#879).

        Nothing is created here. A register that never had a summary keeps
        no folder and gains no note, which is what
        ``tests/test_voice_exemplars.py::TestSaveExemplars::
        test_skips_empty_registers`` holds.

        Args:
            register: The canonical register that emptied.
            register_dir: Its samples folder, which may not exist.
        """
        if not (register_dir / _SUMMARY_FILENAME).is_file():
            return
        self._write_summary(register, [], register_dir)

    @staticmethod
    def _prune_stale_copies(
        register_dir: Path,
        keep_ids: set[str],
        on_prune: Callable[[Path], None] | None,
    ) -> None:
        """Delete exemplar copies from an earlier run that no longer rank.

        Persisting alone only ever adds, so without this pass a fragment
        that drops out of the top :attr:`max_per_register`, is re-tiered
        above the caller's ceiling, or is deleted from the vault outright
        leaves a verbatim copy of its body in the samples tree forever
        (#879).

        A file is deleted only when the *previous* summary's manifest
        records this collector writing it and this run is not about to
        rewrite it. Authorship is a record, never a guess:
        ``Register-Samples/<register>/`` is a folder an operator keeps
        their own notes in, and a fragment they curated into it is — in
        shape, byte for byte — indistinguishable from one this tool wrote.
        Conversely the match is on the filename **stem**, so scrubbing a
        copy's frontmatter, which ``creek purge`` does to every ``.md`` in
        the vault, cannot make it unrecognisable and therefore immortal.

        The scan is deliberately non-recursive, and never creates
        *register_dir*, so a register with no exemplars stays folderless.

        Args:
            register_dir: The register's samples folder. Left untouched
                when it does not exist.
            keep_ids: Ids of the exemplars this run is about to write.
            on_prune: Invoked with the path of each deleted copy, or
                ``None`` when the caller does not need to know.
        """
        manifest = _read_sample_manifest(register_dir)
        if not manifest:
            return
        for candidate in sorted(register_dir.glob("*.md")):
            # The summary is exempted by name as well as by manifest: it
            # is the one file in here the collector rewrites rather than
            # replaces, and losing it would lose the manifest with it.
            if candidate.name == _SUMMARY_FILENAME or candidate.stem in keep_ids:
                continue
            if _sample_digest(candidate.stem) not in manifest:
                continue
            candidate.unlink()
            # Named, not just counted. The CLI reports a total, but a total
            # scrolls past inside an unattended ``creek fill`` and cannot
            # answer "which file did it take?". WARNING is the level rather
            # than INFO because creek configures no logging handlers, so
            # INFO is swallowed by ``logging.lastResort`` and a silent
            # deletion is one nobody can audit (#879).
            logger.warning("Pruned stale voice register sample: %s", candidate)
            if on_prune is not None:
                on_prune(candidate)

    def _persist_fragment(self, fragment: Fragment, register_dir: Path) -> Path | None:
        """Copy the source file for *fragment* (or serialise from memory).

        Args:
            fragment: The ranked exemplar to persist.
            register_dir: The register's samples folder, already created.

        Returns:
            Path of the written copy, or ``None`` when ``fragment.id`` is
            unusable as a filename (see :func:`_is_safe_sample_stem`) and
            nothing was written.
        """
        if not _is_safe_sample_stem(fragment.id):
            logger.warning(
                "Skipping voice exemplar %r: its id is not usable as a filename.",
                fragment.id,
            )
            return None
        target = register_dir / f"{fragment.id}.md"
        record = self._records.get(fragment.id)
        if record is not None and record.source_path.exists():
            shutil.copy2(record.source_path, target)
            return target
        data = fragment.model_dump(mode="json")
        post = frontmatter.Post(content="", **data)
        atomic_rewrite_text(target, frontmatter.dumps(post))
        return target

    def _write_summary(
        self,
        register: str,
        persisted: list[Fragment],
        register_dir: Path,
        *,
        judged: bool = False,
    ) -> Path:
        """Write the per-register summary note and return its path.

        Beyond its human-readable statistics the note carries two records.

        The :attr:`override` the run was taken under, for the same reason
        ``00-Creek-Meta/Processing-Log/tag-history.json`` does
        (``creek_mcp/tools/report.py``): a narrow ceiling surveys a
        smaller corpus *and* prunes samples a wider one produced, so two
        summaries written at two ceilings describe two different corpora
        and their counts are not comparable.

        And the manifest under :data:`_MANIFEST_KEY`, which is the record
        of which copies in this folder are the collector's own and the
        only thing that entitles the next run to delete one. It
        fingerprints the fragments that actually reached disk — see
        :func:`_sample_digest` for why the ids themselves are not stored.

        Args:
            register: The canonical register this cohort belongs to.
            persisted: The exemplars written alongside this note. Empty
                when the register has just lost its last one.
            register_dir: The register's samples folder.
            judged: Whether a model chose *persisted*. Only then is the note
                stamped ``derived_by: model``, which is how the
                owner-triggered reset (#2163) tells these copies from the
                ones the deleted hand-weighted ranking chose.

        Returns:
            Path of the written summary note.
        """
        conviction = sum(
            1 for f in persisted if _confidence_value(f) == Confidence.CONVICTION.value
        )
        settled = sum(
            1 for f in persisted if _confidence_value(f) == Confidence.SETTLED.value
        )
        body = self._render_summary_body(register, persisted, conviction, settled)
        post = frontmatter.Post(
            content=body,
            type="voice-register-summary",
            voice_register=register,
            exemplar_count=len(persisted),
            conviction_count=conviction,
            settled_count=settled,
            tier_ceiling=self.override.value,
            generated_at=datetime.now(tz=UTC).isoformat(),
            tags=["voice", "voice-register", register],
        )
        # Assigned rather than passed as a keyword so the key stays the
        # single constant the prune's reader looks it up by.
        post.metadata[_MANIFEST_KEY] = [_sample_digest(f.id) for f in persisted]
        if judged:
            post.metadata[DERIVED_BY_KEY] = DERIVED_BY_MODEL
        summary_path = register_dir / _SUMMARY_FILENAME
        atomic_rewrite_text(summary_path, frontmatter.dumps(post))
        return summary_path

    @staticmethod
    def _render_summary_body(
        register: str,
        persisted: list[Fragment],
        conviction: int,
        settled: int,
    ) -> str:
        """Render the markdown body of a register summary note."""
        lines: list[str] = [
            f"# Voice Register: {register}",
            "",
            "## Statistics",
            "",
            f"- Exemplar count: {len(persisted)}",
            f"- Conviction confidence: {conviction}",
            f"- Settled confidence: {settled}",
            "",
            "## Exemplars",
            "",
        ]
        if persisted:
            for fragment in persisted:
                lines.append(f"- [[{fragment.id}|{link_safe_name(fragment.title)}]]")
        else:
            lines.append("_No exemplars collected._")
        lines.append("")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Voice pattern extraction — data models & extractor
# ---------------------------------------------------------------------------

_TRANSITION_WORDS: tuple[str, ...] = (
    "however",
    "therefore",
    "moreover",
    "furthermore",
    "nevertheless",
    "consequently",
    "meanwhile",
    "similarly",
    "additionally",
    "alternatively",
    "instead",
    "otherwise",
    "nonetheless",
    "likewise",
    "accordingly",
    "hence",
    "thus",
    "besides",
)

_TRANSITION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (word, re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE))
    for word in _TRANSITION_WORDS
)
"""Pre-compiled case-insensitive regexes for each transition word."""

_SENTENCE_SPLIT_RE: re.Pattern[str] = re.compile(
    r"(?<=[.!?])\s+(?=[A-Z\"'\u201c])",
)
"""Split text into sentences on terminal punctuation followed by a capital.

NOTE: Known limitation — abbreviations followed by a capitalised word
(e.g. ``"Mr. Smith"``, ``"U.S. Senator"``) are split as if the period
ended the sentence, slightly inflating ``total_sentences``. Acceptable
for informal personal-journal prose; callers analysing formal or
academic writing may want a dedicated tokenizer.
"""

_EM_DASH_RE: re.Pattern[str] = re.compile(r"\u2014|--")
_ELLIPSIS_RE: re.Pattern[str] = re.compile(r"\.{3}|\u2026")
_PARENTHETICAL_RE: re.Pattern[str] = re.compile(r"\([^)]+\)")
_EXCLAMATION_RE: re.Pattern[str] = re.compile(r"!")

# Citation / quotation / reference signals. Each matched span is one
# "citation signal"; their per-1000-word rate is ``citation_density``.
_QUOTATION_SPAN_RE: re.Pattern[str] = re.compile(r'"[^"\n]+"|\u201c[^\u201d\n]+\u201d')
_BLOCKQUOTE_LINE_RE: re.Pattern[str] = re.compile(r"^\s*>", re.MULTILINE)
_ATTRIBUTION_RE: re.Pattern[str] = re.compile(
    r"\baccording to\b"
    r"|\bas [^,.\n]{1,40}? (?:notes|writes|argues|observes|put it|puts it|said|says)\b"
    r"|\bin [^,.\n]{1,30}?'s words\b",
    re.IGNORECASE,
)
_REFERENCE_MARKER_RE: re.Pattern[str] = re.compile(
    r"\[\d+\]|\([A-Z][A-Za-z.-]+(?: et al\.?)?,?\s+\d{4}[a-z]?\)",
)
# Stop before terminal punctuation so a trailing ``.``/``,`` does not inflate
# the match (e.g. "see https://example.com." counts one clean link).
_OUTBOUND_LINK_RE: re.Pattern[str] = re.compile(r"https?://[^\s.,;:!?)]+")

_MIN_QUOTE_WORDS: int = 4
"""Minimum whitespace-token count for a quoted span to count as a citation.

Quoting a *source* tends to span several words; short quoted spans are almost
always dialogue tags, scare quotes (``the "obvious" fix``), or inline code
(``"--verbose"``), so requiring at least this many words filters those false
positives out of ``citation_density``."""

_CITATION_PROMPT_THRESHOLD: float = 1.0
"""Citation density (signals per 1000 words) above which the generated voice
skill explicitly instructs the writer to reference and quote sources."""

_SHORT_SENTENCE_MAX: int = 9
"""Sentences with at most this many words are classified as *short*."""

_LONG_SENTENCE_MIN: int = 26
"""Sentences with at least this many words are classified as *long*."""

_FRAGMENT_MAX_WORDS: int = 3
"""Sentences with at most this many words are counted as *fragments*."""

_PER_THOUSAND: float = 1000.0
"""Multiplier for per-1000-word frequency calculations."""

_MIN_PHRASE_OCCURRENCES: int = 2
"""Minimum occurrences for a bigram to count as a recurring phrase."""


@dataclass(frozen=True)
class SentenceMetrics:
    """Sentence structure metrics extracted from voice exemplar texts.

    Attributes:
        average_length: Mean word count per sentence.
        short_count: Sentences with at most 9 words.
        medium_count: Sentences with 10-25 words.
        long_count: Sentences with 26 or more words.
        fragment_count: Very short sentences (≤3 words) used as
            rhetorical fragments.
        question_frequency: Fraction of sentences ending with ``?``.
        total_sentences: Total number of sentences analysed.
    """

    average_length: float
    short_count: int
    medium_count: int
    long_count: int
    fragment_count: int
    question_frequency: float
    total_sentences: int


@dataclass(frozen=True)
class ParagraphMetrics:
    """Paragraph structure metrics.

    Attributes:
        average_sentences_per_paragraph: Mean sentence count across
            all paragraphs in the analysed texts.
    """

    average_sentences_per_paragraph: float


@dataclass(frozen=True)
class PunctuationHabits:
    """Punctuation usage frequencies (per 1 000 words).

    Attributes:
        em_dash_frequency: Em-dash (``—`` or ``--``) occurrences.
        ellipsis_frequency: Ellipsis (``...`` or ``…``) occurrences.
        parenthetical_frequency: Parenthetical aside occurrences.
        exclamation_frequency: Exclamation mark occurrences.
    """

    em_dash_frequency: float
    ellipsis_frequency: float
    parenthetical_frequency: float
    exclamation_frequency: float


@dataclass(frozen=True)
class VoicePatterns:
    """The measured voice patterns of a set of exemplar texts.

    Measurement only: counts, lengths and rates a reader could check by hand.
    The judgments — which passages show a register, its metaphor families and
    rhetorical moves — come from the model in
    :mod:`creek.generate.voice_judge` (#2161), never from here.

    Attributes:
        sentence_metrics: Sentence structure analysis.
        paragraph_metrics: Paragraph structure analysis.
        transitions: Transition words used, with counts, sorted by
            descending frequency.
        punctuation: Punctuation habit frequencies.
        recurring_phrases: Word pairs the texts repeat, most frequent first.
        citation_density: Citation / quotation / reference signals per ~1000
            words, aggregated across the corpus weighted by each text's
            audience authority. ``0.0`` when the corpus cites nothing.
    """

    sentence_metrics: SentenceMetrics
    paragraph_metrics: ParagraphMetrics
    transitions: tuple[tuple[str, int], ...]
    punctuation: PunctuationHabits
    recurring_phrases: tuple[str, ...] = ()
    citation_density: float = 0.0


# ---- Sentence helpers ----


def _split_sentences(text: str) -> list[str]:
    """Split *text* into sentences using terminal-punctuation heuristics."""
    stripped = text.strip()
    if not stripped:
        return []
    parts = _SENTENCE_SPLIT_RE.split(stripped)
    return [s.strip() for s in parts if s.strip()]


def _count_words(text: str) -> int:
    """Return the whitespace-delimited token count of *text*."""
    return len(text.split())


def _is_question(sentence: str) -> bool:
    """Return whether *sentence* ends with a question mark."""
    return sentence.rstrip().endswith("?")


def _classify_length(word_count: int) -> str:
    """Classify a sentence as ``'short'``, ``'medium'``, or ``'long'``."""
    if word_count <= _SHORT_SENTENCE_MAX:
        return "short"
    if word_count >= _LONG_SENTENCE_MIN:
        return "long"
    return "medium"


def _compute_sentence_metrics(all_sentences: list[str]) -> SentenceMetrics:
    """Compute sentence-level metrics from a flat list of sentences."""
    total = len(all_sentences)
    if total == 0:
        return SentenceMetrics(
            average_length=0.0,
            short_count=0,
            medium_count=0,
            long_count=0,
            fragment_count=0,
            question_frequency=0.0,
            total_sentences=0,
        )
    lengths = [_count_words(s) for s in all_sentences]
    avg = sum(lengths) / total
    buckets = Counter(_classify_length(n) for n in lengths)
    fragments = sum(1 for n in lengths if n <= _FRAGMENT_MAX_WORDS)
    questions = sum(1 for s in all_sentences if _is_question(s))
    return SentenceMetrics(
        average_length=avg,
        short_count=buckets.get("short", 0),
        medium_count=buckets.get("medium", 0),
        long_count=buckets.get("long", 0),
        fragment_count=fragments,
        question_frequency=questions / total,
        total_sentences=total,
    )


# ---- Paragraph helpers ----


def _split_paragraphs(text: str) -> list[str]:
    """Split *text* into paragraphs on double-newline boundaries."""
    parts = re.split(r"\n\s*\n", text.strip())
    return [p.strip() for p in parts if p.strip()]


def _compute_paragraph_metrics(texts: list[str]) -> ParagraphMetrics:
    """Compute paragraph-level metrics across multiple texts."""
    all_paragraphs: list[str] = []
    for text in texts:
        all_paragraphs.extend(_split_paragraphs(text))
    if not all_paragraphs:
        return ParagraphMetrics(average_sentences_per_paragraph=0.0)
    counts = [len(_split_sentences(p)) for p in all_paragraphs]
    avg = sum(counts) / len(counts)
    return ParagraphMetrics(average_sentences_per_paragraph=avg)


# ---- Transition helpers ----


def _count_transitions(combined: str) -> tuple[tuple[str, int], ...]:
    """Count transition word occurrences in *combined* text."""
    found: list[tuple[str, int]] = []
    for word, pattern in _TRANSITION_PATTERNS:
        count = len(pattern.findall(combined))
        if count > 0:
            found.append((word, count))
    return tuple(sorted(found, key=lambda t: (-t[1], t[0])))


# ---- Punctuation helpers ----


def _frequency_per_thousand(count: int, total_words: int) -> float:
    """Return *count* normalised to per-1000-word frequency."""
    if total_words == 0:
        return 0.0
    return count / total_words * _PER_THOUSAND


def _compute_punctuation(combined: str, total_words: int) -> PunctuationHabits:
    """Quantify punctuation habits in *combined* text."""
    return PunctuationHabits(
        em_dash_frequency=_frequency_per_thousand(
            len(_EM_DASH_RE.findall(combined)),
            total_words,
        ),
        ellipsis_frequency=_frequency_per_thousand(
            len(_ELLIPSIS_RE.findall(combined)),
            total_words,
        ),
        parenthetical_frequency=_frequency_per_thousand(
            len(_PARENTHETICAL_RE.findall(combined)),
            total_words,
        ),
        exclamation_frequency=_frequency_per_thousand(
            len(_EXCLAMATION_RE.findall(combined)),
            total_words,
        ),
    )


def _count_quotation_spans(text: str) -> int:
    """Count source-quotation spans (quoted spans of at least 4 words).

    The word-count floor (:data:`_MIN_QUOTE_WORDS`) filters dialogue tags,
    scare quotes, and inline code, which are short quoted spans rather than
    quoted source material.
    """
    return sum(
        1
        for span in _QUOTATION_SPAN_RE.findall(text)
        if len(span.split()) >= _MIN_QUOTE_WORDS
    )


def _count_citation_signals(text: str) -> int:
    """Return the number of citation / quotation / reference signals in *text*.

    Sums five independent signal families: source-quotation spans (see
    :func:`_count_quotation_spans`), blockquote lines, attribution phrases,
    reference markers (``[1]`` / author-year), and outbound source links.

    The families are counted **independently and by design** — a single dense
    construct (e.g. a blockquote that both attributes a source and links to it)
    legitimately fires several counters, because layering quotation, attribution
    and a link *is* denser citation behaviour than any one alone. The signal is
    a soft voice-shaping rate, not an exact count, so this compounding is the
    intended behaviour rather than double-counting to be deduplicated.
    """
    return (
        _count_quotation_spans(text)
        + len(_BLOCKQUOTE_LINE_RE.findall(text))
        + len(_ATTRIBUTION_RE.findall(text))
        + len(_REFERENCE_MARKER_RE.findall(text))
        + len(_OUTBOUND_LINK_RE.findall(text))
    )


def _compute_citation_density(
    texts: list[str],
    weights: list[float] | None,
) -> float:
    """Return the audience-weighted citation density across *texts*.

    Each text contributes its own per-1000-word citation rate, combined as a
    weighted mean using *weights* (per-fragment audience authority). A
    ``None`` or wrong-length *weights* falls back to uniform weighting;
    negative weights are clamped to ``0.0``; a non-positive total weight
    yields ``0.0``.

    Args:
        texts: Exemplar body texts.
        weights: Per-text non-negative audience-authority weights, or ``None``.

    Returns:
        The weighted citation density (signals per ~1000 words).
    """
    if not texts:
        return 0.0
    if weights is None or len(weights) != len(texts):
        resolved = [1.0] * len(texts)
    else:
        resolved = [max(0.0, weight) for weight in weights]
    total_weight = sum(resolved)
    if total_weight <= 0:
        return 0.0
    accumulated = 0.0
    for text, weight in zip(texts, resolved, strict=True):
        density = _frequency_per_thousand(
            _count_citation_signals(text), _count_words(text)
        )
        accumulated += weight * density
    return accumulated / total_weight


# ---- Phrase helpers ----


def _find_recurring_bigrams(texts: list[str]) -> tuple[str, ...]:
    """Find word pairs appearing at least ``_MIN_PHRASE_OCCURRENCES`` times."""
    return tuple(
        pair
        for pair, count in count_phrases(texts, 2, 2).most_common()
        if count >= _MIN_PHRASE_OCCURRENCES
    )


# ---- VoicePatternExtractor ----


class VoicePatternExtractor:
    """Measure the voice patterns of exemplar body texts.

    Sentence structure, paragraph structure, transitions, punctuation habits,
    recurring phrases and citation density, as Section 11.1 of the Creek
    Ontology lists them. Metaphor families and rhetorical moves are judgments
    and are the model's (:mod:`creek.generate.voice_judge`, #2161).
    """

    def extract_patterns(
        self,
        texts: list[str],
        *,
        weights: list[float] | None = None,
    ) -> VoicePatterns:
        """Measure every pattern of *texts*.

        Args:
            texts: Body texts of voice exemplar fragments.
            weights: Optional per-text audience-authority weights, parallel
                to *texts*. Used only for ``citation_density`` so public-work
                citation habits dominate; ``None`` weights every text equally.

        Returns:
            A :class:`VoicePatterns` containing every measurement.
        """
        combined = "\n\n".join(texts)
        all_sentences: list[str] = []
        for text in texts:
            all_sentences.extend(_split_sentences(text))
        total_words = _count_words(combined)
        return VoicePatterns(
            sentence_metrics=_compute_sentence_metrics(all_sentences),
            paragraph_metrics=_compute_paragraph_metrics(texts),
            transitions=_count_transitions(combined),
            punctuation=_compute_punctuation(combined, total_words),
            recurring_phrases=_find_recurring_bigrams(texts),
            citation_density=_compute_citation_density(texts, weights),
        )


# ---------------------------------------------------------------------------
# Voice register profile generation — Section 11.2
# ---------------------------------------------------------------------------


_PROFILE_SUBDIR: str = "07-Voice"
"""Vault subdirectory where register profile notes are persisted."""

_PROFILE_FILENAME_SUFFIX: str = "-profile.md"
"""Filename suffix for register profile markdown files."""

_RHETORICAL_SUBDIR: tuple[str, str] = ("07-Voice", "Rhetorical-Patterns")
"""Vault subdirectory where per-register rhetorical-pattern notes are persisted."""

_DEFAULT_MAX_EXEMPLARS_PER_PROFILE: int = 10
"""Default maximum number of exemplar passages included in a profile."""

_DEFAULT_MIN_EXEMPLARS_PER_PROFILE: int = 5
"""Registers below this threshold trigger a warning during profile generation."""

_REGISTER_VOICE_DESCRIPTIONS: dict[str, str] = {
    "confessional": (
        "Write in a confessional register. Use first person. "
        "Start from vulnerability and sensory detail, then arrive at insight. "
        "Let paragraphs build from concrete experience to abstract reflection. "
        "Favour em-dashes for asides."
    ),
    "analytical": (
        "Write in an analytical register. Use precise, qualified claims "
        "grounded in evidence. Move from observation to inference to "
        "implication. Metaphors illustrate; they do not carry the argument."
    ),
    "playful": (
        "Write in a playful register. Let wit carry the argument. "
        "Puns, reversals, and small jokes are welcome. Irony underlines "
        "sincerity rather than distancing from it."
    ),
    "prophetic": (
        "Write in a prophetic register. Speak with declarative clarity. "
        "Let each claim stand without apology. Cadence matters — "
        "short lines have weight."
    ),
    "instructional": (
        "Write in an instructional register. Lead the reader one step at a "
        "time. Define every term on first use. Resolve each paragraph to "
        "an actionable understanding."
    ),
    "raw": (
        "Write in a raw register. Preserve the rough edges of the thought. "
        "Let ideas arrive half-formed. Use fragments. Trust the reader to "
        "fill the gaps."
    ),
    "conversational": (
        "Write in a conversational register. Address the reader directly. "
        "Use the second person when natural. Keep paragraphs short so the "
        "exchange stays alive."
    ),
}
"""Register-specific opening lines for the generated LLM voice prompts."""

_REGISTER_ANTI_PATTERNS: dict[str, tuple[str, ...]] = {
    "confessional": (
        "Do not use corporate or management language.",
        "Do not hedge with qualifiers like 'perhaps' or 'possibly'.",
        "Do not structure thoughts as bullet points.",
    ),
    "analytical": (
        "Do not assert emotion without evidence.",
        "Do not adopt confessional first-person intimacy.",
        "Do not issue prophetic pronouncements.",
    ),
    "playful": (
        "Do not adopt formal academic solemnity.",
        "Do not use jargon without winking at it.",
        "Do not chain flat declarative sentences without variation.",
    ),
    "prophetic": (
        "Do not hedge or qualify the vision.",
        "Do not soften the claim with bureaucratic disclaimers.",
        "Do not diminish the statement with self-deprecation.",
    ),
    "instructional": (
        "Do not insert confessional asides that detour the reader.",
        "Do not leave jargon undefined on first use.",
        "Do not stop at metaphor without making the mechanism explicit.",
    ),
    "raw": (
        "Do not polish the rough edges into smoothness.",
        "Do not pre-empt the reader with explanatory framing.",
        "Do not translate the moment into academic language.",
    ),
    "conversational": (
        "Do not monologue without addressing the reader.",
        "Do not use academic distance or formal register.",
        "Do not bury the exchange under dense paragraphs.",
    ),
}
"""Register-specific list of constraints the voice should never violate."""


@dataclass(frozen=True)
class Exemplar:
    """A voice exemplar: a fragment's metadata paired with its body text.

    :class:`VoiceProfileGenerator` consumes these to compose register
    profiles. Bodies are kept separate from the :class:`Fragment` model
    because Fragment only stores frontmatter; the body lives in the
    markdown file alongside it.

    Attributes:
        fragment: The exemplar fragment's metadata.
        body: The exemplar's prose body as stored on disk.
    """

    fragment: Fragment
    body: str


@dataclass(frozen=True)
class RegisterJudgment:
    """What the model judged about one register (#2161).

    Attributes:
        samples: The passages it ranked as the register's best, best first.
        extraction: The metaphor families, rhetorical moves, coinages and
            borrowed terms it found in those passages.
    """

    samples: tuple[Exemplar, ...]
    extraction: VoiceExtraction


@dataclass(frozen=True)
class VoiceProfile:
    """A per-register voice profile ready to be persisted as markdown.

    Attributes:
        register: The canonical voice register this profile describes.
        exemplars: The sample passages the model ranked best, at most
            ``max_exemplars``; empty when no model judged the register.
        patterns: The :class:`VoicePatterns` measured over the register's
            whole corpus.
        voice_prompt: A reusable LLM instruction block describing how to
            write in this register.
        anti_patterns: The register's "DO NOT" constraints.
        generated_at: Timezone-aware timestamp of profile generation.
        extraction: What the model found in the passages, or ``None`` when no
            model judged the register (#2161).
    """

    register: str
    exemplars: tuple[str, ...]
    patterns: VoicePatterns
    voice_prompt: str
    anti_patterns: tuple[str, ...]
    generated_at: datetime
    extraction: VoiceExtraction | None = None

    @property
    def exemplar_count(self) -> int:
        """Return the number of sample passages included in the profile."""
        return len(self.exemplars)

    @property
    def judged(self) -> bool:
        """Whether a model judged this register's samples and patterns."""
        return self.extraction is not None


_NOT_JUDGED: str = "Not judged: no model could read this register's passages."
"""What a profile section a model did not fill says instead (#2161)."""

NEEDS_JUDGMENT_TAG: str = "needs-judgment"
"""Tag on a profile whose judged sections are empty because no model ran."""


def _format_structural_patterns(patterns: VoicePatterns) -> list[str]:
    """Render the structural pattern section as markdown bullet lines."""
    sm = patterns.sentence_metrics
    pm = patterns.paragraph_metrics
    lines = [
        f"- Average sentence length: {sm.average_length:.1f} words "
        f"(short {sm.short_count} / medium {sm.medium_count} / "
        f"long {sm.long_count}).",
        f"- Sentence fragments used as rhetorical beats: {sm.fragment_count}.",
        f"- Question frequency: {sm.question_frequency:.2f}.",
        f"- Average sentences per paragraph: {pm.average_sentences_per_paragraph:.1f}.",
    ]
    if patterns.transitions:
        top = ", ".join(word for word, _ in patterns.transitions[:5])
        lines.append(f"- Preferred transitions: {top}.")
    return lines


def _format_metaphor_families(extraction: VoiceExtraction | None) -> list[str]:
    """Render the metaphor family section as markdown bullet lines."""
    if extraction is None:
        return [f"- {_NOT_JUDGED}"]
    if not extraction.metaphor_families:
        return ["- No recurring metaphor families found."]
    return [
        f"- **{family.domain}**: {', '.join(family.expressions) or family.domain}."
        for family in extraction.metaphor_families
    ]


def _format_rhetorical_moves(extraction: VoiceExtraction | None) -> list[str]:
    """Render the rhetorical moves section as markdown bullet lines."""
    if extraction is None:
        return [f"- {_NOT_JUDGED}"]
    if not extraction.rhetorical_moves:
        return ["- No characteristic rhetorical moves found."]
    return [
        f"- **{move.name}**: {move.description}".rstrip(": ")
        for move in extraction.rhetorical_moves
    ]


def _build_voice_prompt(
    register: str,
    patterns: VoicePatterns,
    extraction: VoiceExtraction | None,
    anti_patterns: tuple[str, ...],
) -> str:
    """Construct the LLM-ready voice prompt for a register.

    Args:
        register: Canonical register name.
        patterns: Measured :class:`VoicePatterns` for this register.
        extraction: What the model found, or ``None`` when no model judged
            the register; its lines are then left out, never guessed.
        anti_patterns: The register's DO NOT constraints.

    Returns:
        A multi-paragraph instruction block an LLM can follow to write
        in this register.
    """
    lines: list[str] = [_REGISTER_VOICE_DESCRIPTIONS[register], ""]
    if extraction is not None and extraction.metaphor_families:
        domains = ", ".join(f.domain for f in extraction.metaphor_families)
        lines.append(f"Metaphors surface from: {domains}.")
    if patterns.citation_density >= _CITATION_PROMPT_THRESHOLD:
        lines.append(
            "Reference and quote your sources — you cite at roughly "
            f"{patterns.citation_density:.1f} markers per 1000 words; "
            "ground claims in attributed quotations and references.",
        )
    if extraction is not None and extraction.rhetorical_moves:
        moves = "; ".join(
            f"{move.name} ({move.description})" if move.description else move.name
            for move in extraction.rhetorical_moves
        )
        lines.append(f"Use your own rhetorical moves: {moves}.")
    if patterns.recurring_phrases:
        phrases = ", ".join(patterns.recurring_phrases[:3])
        lines.append(f"Lean on recurring phrases such as: {phrases}.")
    lines.extend(("", f"NEVER: {' '.join(anti_patterns)}"))
    return "\n".join(lines)


class VoiceProfileGenerator:
    """Compose per-register voice profiles from exemplars and patterns.

    The generator realises Section 11.2 of the Creek Ontology: for each
    voice register, produce a profile note combining 5-10 exemplar
    passages, the extracted :class:`VoicePatterns`, a reusable LLM voice
    prompt, and register-specific anti-patterns.

    Attributes:
        max_exemplars: Upper bound on exemplars retained per profile.
        min_exemplars: Threshold below which a warning is logged.
    """

    def __init__(
        self,
        *,
        max_exemplars: int = _DEFAULT_MAX_EXEMPLARS_PER_PROFILE,
        min_exemplars: int = _DEFAULT_MIN_EXEMPLARS_PER_PROFILE,
        collector: VoiceExemplarCollector | None = None,
        extractor: VoicePatternExtractor | None = None,
        override: PrivacyTierOverride = PrivacyTierOverride.ALL,
        audience_weighting: VoiceAudienceWeightingConfig | None = None,
        judge: VoiceJudge | None = None,
        on_unjudged: Callable[[str, VoiceJudgmentRefusedError], None] | None = None,
        pacer: CpuPacer | None = None,
        hold: ContentMutationHold | None = None,
    ) -> None:
        """Initialise the generator.

        Args:
            max_exemplars: Upper bound on exemplars per profile. Must be
                at least 1.
            min_exemplars: Lower bound below which a warning is logged.
                Must be at least 1 and no greater than ``max_exemplars``.
            collector: Optional :class:`VoiceExemplarCollector` used by
                :meth:`generate_all_profiles`. Defaults to a collector
                configured with the same exemplar bounds. **An injected
                collector keeps its own** ``override``: it is a fully
                configured object the caller built deliberately, and
                silently overwriting one of its privacy settings from a
                sibling argument would be the more surprising behaviour.
            extractor: Optional :class:`VoicePatternExtractor` used by
                :meth:`generate_all_profiles`. Defaults to a plain
                extractor.
            override: Tier ceiling for the corpus walk (#968), forwarded
                into the *default* collector only (see *collector*).
                Defaults to
                :attr:`~creek.classify.privacy_filter.PrivacyTierOverride.ALL`,
                meaning "no ceiling declared", so it is a genuine no-op for
                callers that predate #968. The default is safe because both
                production report surfaces state an override explicitly,
                which ``tests/test_mcp_report_tier_ceiling.py``'s
                ``test_production_report_callers_always_state_an_override``
                enforces structurally. The value is *not* stored on the
                generator: :meth:`_stream_into` reads it back off
                ``self._collector`` so there is exactly one storage location
                and an injected collector cannot be contradicted.
            audience_weighting: Graduated audience-authority multipliers
                that weight each profile's measured citation density (#2161),
                forwarded into the *default*
                collector only (see *collector*), on the same terms as
                *override*: the value is **not** stored on the generator.
                :meth:`_iter_register_patterns` reads it back
                off ``self._collector`` so there is exactly one storage
                location and an injected collector cannot be contradicted.
                ``None`` means "the standard weighting" —
                :class:`~creek.config.VoiceAudienceWeightingConfig`'s defaults,
                which is *enabled*. That is the opposite of
                :func:`~creek.generate.ai_style.fingerprint.build_fingerprint`,
                whose ``None`` means off; see that function's docstring for
                why the two differ and why neither default moved (#1313).
                No production caller *on this path* relies on the default:
                ``tests/test_mcp_report_tier_ceiling.py``'s
                ``test_production_voice_callers_always_state_an_audience_weighting``
                requires every construction of this class,
                :class:`VoiceExemplarCollector` and
                :func:`generate_register_samples` to pass the vault's config
                explicitly. That guard covers those three symbols only — it
                says nothing about
                :func:`~creek.generate.ai_style.fingerprint.build_fingerprint`,
                which has a production caller still taking its default
                (see #1410).
            judge: The model that ranks each register's samples and reads
                its metaphor families and rhetorical moves (#2161). ``None``
                means no model: every profile is written with its
                measurements only, its judged sections saying so, and the
                register is recorded in :attr:`unjudged`.
            on_unjudged: Also invoked once per register whose judgment was
                refused, so a caller can keep the chained
                ``VoiceProfileGenerator(...).generate_all_profiles(vault)``
                shape the tier-ceiling guard reads.
            pacer: The CPU pacer consulted before each fragment read (#2226),
                forwarded into the *default* collector only, on the same
                terms as *override*: :meth:`_stream_into` reads it back off
                ``self._collector``.
            hold: The content-lock hold let go while the pacer is consulted
                (#2337), forwarded into the *default* collector only, on the
                same terms as *pacer*.

        Raises:
            ValueError: If either bound is less than 1, or if
                ``min_exemplars`` exceeds ``max_exemplars``.
        """
        if max_exemplars < 1:
            msg = f"max_exemplars must be >= 1, got {max_exemplars}"
            raise ValueError(msg)
        if min_exemplars < 1:
            msg = f"min_exemplars must be >= 1, got {min_exemplars}"
            raise ValueError(msg)
        if min_exemplars > max_exemplars:
            msg = f"min_exemplars ({min_exemplars}) > max_exemplars ({max_exemplars})"
            raise ValueError(msg)
        self.max_exemplars = max_exemplars
        self.min_exemplars = min_exemplars
        self._collector = collector or VoiceExemplarCollector(
            max_per_register=max_exemplars,
            min_per_register=min_exemplars,
            override=override,
            audience_weighting=audience_weighting,
            pacer=pacer,
            hold=hold,
        )
        self._extractor = extractor or VoicePatternExtractor()
        self._judge = judge
        self._on_unjudged = on_unjudged
        self.unjudged: dict[str, VoiceJudgmentRefusedError] = {}

    def generate_profile(
        self,
        register: str,
        patterns: VoicePatterns,
        judgment: RegisterJudgment | None,
    ) -> VoiceProfile:
        """Compose a :class:`VoiceProfile` from measurements and a judgment.

        Args:
            register: One of the seven canonical voice registers.
            patterns: :class:`VoicePatterns` measured over the register.
            judgment: What the model judged, or ``None`` when no model did;
                the profile then carries no sample passages and its judged
                sections say so.

        Returns:
            A fully populated :class:`VoiceProfile`.

        Raises:
            ValueError: If *register* is not one of the seven canonical
                voice registers.
        """
        if register not in VOICE_REGISTERS:
            msg = f"Unknown voice register: {register!r}"
            raise ValueError(msg)
        extraction = None if judgment is None else judgment.extraction
        samples = () if judgment is None else judgment.samples[: self.max_exemplars]
        anti_patterns = _REGISTER_ANTI_PATTERNS[register]
        return VoiceProfile(
            register=register,
            exemplars=tuple(e.body for e in samples),
            patterns=patterns,
            voice_prompt=_build_voice_prompt(
                register, patterns, extraction, anti_patterns
            ),
            anti_patterns=anti_patterns,
            generated_at=datetime.now(tz=UTC),
            extraction=extraction,
        )

    def write_profile(
        self,
        profile: VoiceProfile,
        vault_path: Path,
    ) -> Path:
        """Persist *profile* to ``07-Voice/<register>-profile.md``.

        The output follows the Section 11.2 template with the required
        markdown headings and a YAML frontmatter block capturing the
        profile metadata.

        Args:
            profile: The profile to write.
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            Absolute path of the written markdown file.

        Raises:
            ValueError: If ``profile.register`` is not one of the seven
                canonical voice registers. :class:`VoiceProfile` is a
                public dataclass, so this guard prevents path traversal
                when a caller constructs a profile directly.
        """
        if profile.register not in VOICE_REGISTERS:
            msg = f"Unknown voice register on profile: {profile.register!r}"
            raise ValueError(msg)
        profile_dir = vault_path / _PROFILE_SUBDIR
        profile_dir.mkdir(parents=True, exist_ok=True)
        target = profile_dir / f"{profile.register}{_PROFILE_FILENAME_SUFFIX}"
        body = self._render_profile_body(profile)
        post = frontmatter.Post(
            content=body,
            type="voice_profile",
            register=profile.register,
            exemplar_count=profile.exemplar_count,
            judged=profile.judged,
            generated_date=profile.generated_at.isoformat(),
            tags=[
                "voice",
                "voice-profile",
                profile.register,
                *(() if profile.judged else (NEEDS_JUDGMENT_TAG,)),
            ],
        )
        atomic_rewrite_text(target, frontmatter.dumps(post))
        return target

    def generate_all_profiles(self, vault_path: Path) -> list[Path]:
        """Generate profile notes for every register with exemplars.

        Scans ``01-Fragments/`` lazily, routing each qualifying fragment
        to a per-register JSONL accumulator on disk and dropping its
        body before reading the next file. Memory therefore peaks at
        the largest single register, not the whole vault — a 10 000-
        fragment vault stays well under the 200 MB envelope mandated
        by PERF-004.

        Each profile's measurements cover the register's whole corpus. Its
        sample passages, metaphor families and rhetorical moves are the
        model's (#2161); a register no model judged is still written, with
        those sections saying so, and is recorded in :attr:`unjudged`.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            List of paths written, one per register with exemplars.

        Raises:
            RequestKeyRejectedError: When the writer's relayed key was
                refused; every later call would be too.
        """
        self.unjudged = {}
        written: list[Path] = []
        for register, exemplars, patterns in self._iter_register_patterns(vault_path):
            judgment = self._judged(register, exemplars)
            profile = self.generate_profile(register, patterns, judgment)
            written.append(self.write_profile(profile, vault_path))
        return written

    def generate_rhetorical_patterns(self, vault_path: Path) -> list[Path]:
        """Persist a per-register rhetorical-patterns note (#582).

        Writes the ontology's "### Rhetorical Moves" section, as the model
        found it in the register's ranked samples (#2161), to
        ``07-Voice/Rhetorical-Patterns/<register>.md``. A register no model
        judged gets no note and is recorded in :attr:`unjudged`: the whole
        note is a judgment, and none is guessed.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            List of paths written, one per judged register.

        Raises:
            RequestKeyRejectedError: When the writer's relayed key was
                refused.
        """
        self.unjudged = {}
        written: list[Path] = []
        for register, exemplars, _patterns in self._iter_register_patterns(vault_path):
            judgment = self._judged(register, exemplars)
            if judgment is not None:
                written.append(
                    self._write_rhetorical_note(
                        register, judgment.extraction, vault_path
                    )
                )
        return written

    # ---- Private helpers ----

    def _judged(
        self, register: str, exemplars: list[Exemplar]
    ) -> RegisterJudgment | None:
        """Ask the model about *register*, recording a refusal.

        Args:
            register: The register.
            exemplars: Its whole eligible corpus.

        Returns:
            The judgment, or ``None`` when it was refused.
        """
        try:
            samples, extraction = self._judge_one(register, exemplars)
        except VoiceJudgmentRefusedError as exc:
            self.unjudged[register] = exc
            if self._on_unjudged is not None:
                self._on_unjudged(register, exc)
            return None
        return RegisterJudgment(samples=tuple(samples), extraction=extraction)

    def _judge_one(
        self, register: str, exemplars: list[Exemplar]
    ) -> tuple[list[Exemplar], VoiceExtraction]:
        """Rank *register*'s samples and read their patterns with the model.

        Args:
            register: The register.
            exemplars: Its whole eligible corpus.

        Returns:
            The ranked samples and what the model found in them.

        Raises:
            VoiceJudgmentRefusedError: When there is no judge, or it refused.
        """
        if self._judge is None:
            raise VoiceJudgmentRefusedError(unavailable=True)
        samples = self._judge.rank(register, exemplars, self.max_exemplars)
        return samples, self._judge.extract(samples)

    def _iter_register_patterns(
        self,
        vault_path: Path,
    ) -> Iterator[tuple[str, list[Exemplar], VoicePatterns]]:
        """Yield ``(register, exemplars, patterns)`` per non-empty register.

        The single streaming exemplar-collection + measurement path shared by
        :meth:`generate_all_profiles` and :meth:`generate_rhetorical_patterns`.
        Memory peaks at the largest single register: each register's working
        set is released before the next is loaded (PERF-004).

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Yields:
            ``(register, its eligible exemplars, their measured patterns)``
            for every register that has qualifying exemplars.
        """
        with self._streaming_accumulator(vault_path) as register_paths:
            for register in VOICE_REGISTERS:
                jsonl_path = register_paths.get(register)
                if jsonl_path is None or not jsonl_path.exists():
                    continue
                register_exemplars = self._reread_changed(
                    register, _iter_exemplars_from_jsonl(jsonl_path)
                )
                if not register_exemplars:
                    continue
                if len(register_exemplars) < self.min_exemplars:
                    logger.warning(
                        "Voice register %r has only %d exemplar(s) for profile "
                        "(minimum %d).",
                        register,
                        len(register_exemplars),
                        self.min_exemplars,
                    )
                weights = [
                    audience_authority(e.fragment, self._collector.audience_weighting)
                    for e in register_exemplars
                ]
                patterns = self._extractor.extract_patterns(
                    [e.body for e in register_exemplars], weights=weights
                )
                yield register, register_exemplars, patterns
                del register_exemplars, patterns

    def _reread_changed(
        self, register: str, spooled: Iterator[_Spooled]
    ) -> list[Exemplar]:
        """Return *register*'s spooled exemplars as they are now (#2337).

        The profiles walk let the content lock go at every pacer consultation,
        so before a profile is measured, judged and written under the lock,
        each spooled exemplar whose file no longer matches its read is read
        again, and kept only if it is still admitted to *register*.

        Args:
            register: The register being written.
            spooled: Its spooled exemplars, as the walk read them.

        Returns:
            The exemplars every gate admits now, in the walk's order.
        """
        kept: list[Exemplar] = []
        for item in spooled:
            if file_fingerprint(item.source) == item.fingerprint:
                kept.append(item.exemplar)
                continue
            fresh = _reread(
                item.source,
                register=register,
                override=self._collector.override,
                allow_intimate=self._collector.allow_intimate,
            )
            if fresh is not None:
                kept.append(Exemplar(fragment=fresh.fragment, body=fresh.body))
        return kept

    def _write_rhetorical_note(
        self,
        register: str,
        extraction: VoiceExtraction,
        vault_path: Path,
    ) -> Path:
        """Write *register*'s rhetorical-moves note and return its path."""
        target_dir = vault_path.joinpath(*_RHETORICAL_SUBDIR)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{register}.md"
        body = "\n".join(
            [
                f"# Rhetorical Patterns — {register}",
                "",
                "### Rhetorical Moves",
                "",
                *_format_rhetorical_moves(extraction),
                "",
            ],
        )
        post = frontmatter.Post(
            content=body,
            type="rhetorical_patterns",
            register=register,
            generated_date=datetime.now(tz=UTC).isoformat(),
            tags=["voice", "rhetorical-patterns", register],
        )
        post.metadata[DERIVED_BY_KEY] = DERIVED_BY_MODEL
        atomic_rewrite_text(target, frontmatter.dumps(post))
        return target

    @contextmanager
    def _streaming_accumulator(
        self,
        vault_path: Path,
    ) -> Iterator[dict[str, Path]]:
        """Stream qualifying fragments into per-register JSONL files.

        Yields a mapping of ``register -> jsonl_path`` for use within
        :meth:`generate_all_profiles`. The temp directory is deleted on
        context-manager exit so partial runs leave no debris.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Yields:
            Mapping of canonical register name to the absolute path of
            its JSONL accumulator file. Registers with no qualifying
            fragments are absent from the mapping.
        """
        with tempfile.TemporaryDirectory(prefix="creek-voice-") as tmp:
            tmp_path = Path(tmp)
            register_paths: dict[str, Path] = {}
            register_handles: dict[str, _JsonlWriter] = {}
            try:
                fragments_dir = vault_path / _FRAGMENTS_SUBDIR
                if fragments_dir.is_dir():
                    self._stream_into(
                        fragments_dir,
                        tmp_path,
                        register_paths,
                        register_handles,
                    )
            finally:
                for handle in register_handles.values():
                    handle.close()
            yield register_paths

    def _stream_into(
        self,
        fragments_dir: Path,
        tmp_path: Path,
        register_paths: dict[str, Path],
        register_handles: dict[str, _JsonlWriter],
    ) -> None:
        """Walk *fragments_dir* and append eligible exemplars to JSONL files.

        Both privacy settings are read back off ``self._collector`` rather
        than duplicated onto the generator, so an injected collector governs
        this walk exactly as it governs the collector's own (#968).
        """
        notes_above = NotesAbove(fragments_dir.parent)
        for md_file in vault_markdown(fragments_dir.parent, fragments_dir):
            # Defensive path gate (Issue #466): skip borrowed / AI-authored
            # content under ``11-Other-Authors`` so it never reaches the
            # streaming voice-profile corpus, mirroring ``collect_exemplars``.
            if _is_other_authors_path(md_file):
                continue
            _pace(self._collector.pacer, self._collector.hold)
            # The ceiling gate (#968) and the allow_intimate consent gate,
            # additively — see ``VoiceExemplarCollector._eligible_register``.
            admitted = _admit(
                md_file,
                override=self._collector.override,
                allow_intimate=self._collector.allow_intimate,
                notes_above=notes_above,
            )
            if admitted is None:
                continue
            register = admitted.register
            handle = register_handles.get(register)
            if handle is None:
                jsonl_path = tmp_path / f"{register}.jsonl"
                handle = _JsonlWriter(jsonl_path)
                register_handles[register] = handle
                register_paths[register] = jsonl_path
            fingerprint = admitted.fingerprint
            handle.append(
                {
                    "fragment": admitted.fragment.model_dump(mode="json"),
                    "body": admitted.body,
                    # Where and as what it was read, so the write phase can
                    # tell a stale read from a current one (#2337).
                    "source": str(md_file),
                    "fingerprint": None if fingerprint is None else list(fingerprint),
                }
            )
            # Drop the local body reference before the next iteration
            # so the per-iteration peak is bounded by a single fragment.
            del admitted

    @staticmethod
    def _render_profile_body(profile: VoiceProfile) -> str:
        """Render the markdown body of a voice profile note."""
        lines: list[str] = [
            f"# Voice Proxy: {profile.register.title()}",
            "",
            "## Prompt for LLM",
            "",
            profile.voice_prompt,
            "",
            "### Structural Patterns",
            "",
            *_format_structural_patterns(profile.patterns),
            "",
            "### Metaphor Families",
            "",
            *_format_metaphor_families(profile.extraction),
            "",
            "### Rhetorical Moves",
            "",
            *_format_rhetorical_moves(profile.extraction),
            "",
            "### Sample Passages",
            "",
        ]
        if not profile.judged:
            lines.extend((f"_{_NOT_JUDGED}_", ""))
        for index, passage in enumerate(profile.exemplars, start=1):
            lines.extend((f"{index}. {passage}", ""))
        lines.extend(("### Anti-Patterns (DO NOT)", ""))
        lines.extend(f"- {pattern}" for pattern in profile.anti_patterns)
        lines.append("")
        return "\n".join(lines)


def generate_register_samples(
    vault_path: Path,
    *,
    override: PrivacyTierOverride = PrivacyTierOverride.ALL,
    audience_weighting: VoiceAudienceWeightingConfig | None = None,
    on_prune: Callable[[Path], None] | None = None,
    on_persist: Callable[[Path], None] | None = None,
    judge: VoiceJudge | None = None,
    on_unjudged: Callable[[str, VoiceJudgmentRefusedError], None] | None = None,
    pacer: CpuPacer | None = None,
    hold: ContentMutationHold | None = None,
) -> dict[str, Path]:
    """Collect the voice corpus and persist its register samples (#879).

    Mirrors :func:`creek.generate.lexicon.generate_lexicon`: **one**
    collector, built with the caller's ceiling, walks the vault and then
    writes what that same walk found. The single instance is load-bearing
    rather than stylistic — :meth:`VoiceExemplarCollector._persist_fragment`
    copies a fragment's source file only while the collector's record cache
    holds an entry for it, and only
    :meth:`VoiceExemplarCollector.collect_exemplars` fills that cache.
    Saving through a second collector still produces a full set of
    valid-looking exemplar notes, every one of them with an **empty body**.

    Only :func:`run_voice_pass` calls this, for
    ``creek report --type voice`` and the ``/v1`` voice-profiles job (#2153).
    The ``report_type="voice"`` MCP tool writes profiles alone, on purpose
    (#1204): saving samples also removes the ones this walk didn't choose, and
    an assistant's walk may see less of the vault than the owner's did.

    Args:
        vault_path: Root of the Obsidian vault.
        override: Tier ceiling for the corpus walk (#968), forwarded to the
            collector. Defaults to
            :attr:`~creek.classify.privacy_filter.PrivacyTierOverride.ALL`,
            meaning "no ceiling declared", so the default is a genuine no-op
            for callers that predate #968. Additive to — never a replacement
            for — the collector's ``allow_intimate`` consent gate, which
            stays off here. The ceiling matters more on this path than on a
            rendered report: a persisted sample is a source fragment's file
            copied into the vault byte for byte.
        audience_weighting: Graduated audience-authority multipliers,
            forwarded to the collector (#1313). ``None`` selects
            :class:`~creek.config.VoiceAudienceWeightingConfig`'s defaults, and
            the default exists only for library callers: every production
            caller must state the vault's own config, which
            ``tests/test_mcp_report_tier_ceiling.py``'s
            ``test_production_voice_callers_always_state_an_audience_weighting``
            enforces structurally. Since #2161 it neither ranks nor gates on
            this path: the model chooses the samples, so the knob cannot change
            who is eligible or whose file is copied.
        on_prune: Invoked once per deleted stale copy, with its path. This
            call both writes and *deletes* vault content, and the returned
            mapping describes only the writing, so a caller that reports
            what happened needs this to see the other half (#879).
        on_persist: Invoked once per exemplar copy written, with its path,
            for a caller that reports copies rather than registers (#2153).
        judge: The model that ranks each register's samples (#2161). ``None``
            means no model: no new sample is chosen, copies whose fragment
            left the corpus are still pruned, and every register with
            candidates is reported to *on_unjudged*.
        on_unjudged: Invoked once per register whose ranking was refused.
        pacer: The CPU pacer consulted before each fragment read and after
            each sample written (#2226), or ``None`` to run unpaced.
        hold: The content-lock hold let go while the pacer is consulted
            (#2337), or ``None``.

    Returns:
        Mapping of register → path of the written ``_Summary.md``, one entry
        per register that kept at least one sample. Empty when the corpus is.
    """
    collector = VoiceExemplarCollector(
        override=override,
        audience_weighting=audience_weighting,
        judge=judge,
        pacer=pacer,
        hold=hold,
    )
    buckets = collector.collect_exemplars(vault_path)
    summaries = collector.save_exemplars(
        buckets, vault_path, on_prune=on_prune, on_persist=on_persist
    )
    if on_unjudged is not None:
        for register, refusal in collector.unjudged.items():
            on_unjudged(register, refusal)
    return summaries


# ---------------------------------------------------------------------------
# The voice pass: both halves, for every surface (#2153)
# ---------------------------------------------------------------------------
#
# ``creek report --type voice`` ran the two halves inline (#879), and the
# ``/v1`` voice-profiles job runs exactly the same two, so they live here once
# and both surfaces call :func:`run_voice_pass`.
#
# The profile's sentence, paragraph and punctuation metrics are measurements.
# Which fragments rank as a register's exemplars, and the metaphor families
# and rhetorical moves a profile lists, are the model's (#2161). The samples
# half runs first so the profiles half is served the same ranking from the
# judge's cache instead of asking twice.


@dataclass(frozen=True, slots=True)
class VoicePassSummary:
    """What one voice pass wrote and removed.

    Paths, for the CLI that prints register names. A remote caller is shown
    the counts only: a stem is a fragment id.

    Attributes:
        profile_paths: One rendered profile per register with exemplars.
        sample_summaries: Register to its rewritten ``_Summary.md``, one entry
            per register that kept at least one exemplar.
        samples_written: Every exemplar copy written this pass.
        samples_removed: Every stale copy deleted this pass.
        unjudged: Register to the refusal that left it unjudged, across both
            halves (#2161). Empty when the model judged every register.
    """

    profile_paths: tuple[Path, ...]
    sample_summaries: Mapping[str, Path]
    samples_written: tuple[Path, ...]
    samples_removed: tuple[Path, ...]
    unjudged: Mapping[str, VoiceJudgmentRefusedError] = field(default_factory=dict)

    @property
    def refusal(self) -> VoiceJudgmentRefusedError | None:
        """The refusal to report for this pass, or ``None`` when all was judged.

        An unavailable route outranks a failed call: no retry fixes the first.
        """
        refusals = sorted(
            self.unjudged.values(), key=lambda refusal: not refusal.unavailable
        )
        return refusals[0] if refusals else None


def run_voice_pass(
    vault_path: Path,
    *,
    override: PrivacyTierOverride,
    audience_weighting: VoiceAudienceWeightingConfig,
    judge: VoiceJudge | None,
    pacer: CpuPacer | None = None,
    hold: ContentMutationHold | None = None,
) -> VoicePassSummary:
    """Write the voice profiles and the register samples of *vault_path*.

    Both privacy inputs are required rather than defaulted: the library
    defaults of both generators are unfiltered and the built-in weighting, and
    every production caller must state the vault's own (#968, #1313). The
    collector's ``allow_intimate`` consent gate stays off on both halves, the
    ``11-Other-Authors`` path exclusion and the sample filename guard are the
    collector's own, and nothing here can widen any of them.

    The samples half also **deletes** a copy whose fragment left the corpus,
    and it runs even when no profile was written: an emptied corpus is the run
    with the most to remove (#879). It is a second full walk of
    ``01-Fragments``, knowingly; sharing the walk is #1220.

    The judgments are *judge*'s (#2161). With no model, or a refused call,
    each profile is still written with its measurements, no new sample is
    chosen, and the refusal is recorded in :attr:`VoicePassSummary.unjudged`
    for the surface to report; nothing is guessed in the model's place.

    Args:
        vault_path: Vault root.
        override: Tier ceiling for both corpus walks.
        audience_weighting: The vault's own audience-authority weighting.
        judge: The model, or ``None`` for none.
        pacer: The managed vault's CPU pacer (#2226), consulted before every
            fragment read on both walks and after every sample written, so
            the ``/v1`` job yields its shared core to request work as the
            classification and link jobs do. ``None``, the CLI's choice as for
            every ``creek report``, runs unpaced. Pacing only sleeps: it never
            changes what the pass writes.
        hold: The ``/v1`` job's content-lock hold (#2337). Every pacer
            consultation lets it go, so a paced sleep never refuses an upload
            ``busy``; each register is then read again under it before its
            samples or profile are written, so no write comes from a read
            taken before a release. ``None`` keeps whatever the caller holds.

    Returns:
        What the pass wrote and removed.

    Raises:
        RequestKeyRejectedError: When the writer's relayed key was refused.
    """
    written: list[Path] = []
    removed: list[Path] = []
    unjudged: dict[str, VoiceJudgmentRefusedError] = {}
    summaries = generate_register_samples(
        vault_path,
        override=override,
        audience_weighting=audience_weighting,
        on_prune=removed.append,
        on_persist=written.append,
        judge=judge,
        on_unjudged=unjudged.__setitem__,
        pacer=pacer,
        hold=hold,
    )
    profile_paths = VoiceProfileGenerator(
        override=override,
        audience_weighting=audience_weighting,
        judge=judge,
        on_unjudged=unjudged.__setitem__,
        pacer=pacer,
        hold=hold,
    ).generate_all_profiles(vault_path)
    return VoicePassSummary(
        profile_paths=tuple(profile_paths),
        sample_summaries=summaries,
        samples_written=tuple(written),
        samples_removed=tuple(removed),
        unjudged=unjudged,
    )


__all__ = [
    "DEFAULT_MAX_PER_REGISTER",
    "DEFAULT_MIN_PER_REGISTER",
    "NEEDS_JUDGMENT_TAG",
    "VOICE_REGISTERS",
    "Exemplar",
    "ParagraphMetrics",
    "PunctuationHabits",
    "RegisterJudgment",
    "SentenceMetrics",
    "VoiceExemplarCollector",
    "VoicePassSummary",
    "VoicePatternExtractor",
    "VoicePatterns",
    "VoiceProfile",
    "VoiceProfileGenerator",
    "generate_register_samples",
    "run_voice_pass",
]
