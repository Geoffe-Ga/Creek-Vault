"""Durable AI-attributed Voice Draft storage keyed by external id (#1727).

Voice Drafts are not uploads and are not owner-authored journal entries.  They
live in the reserved ``11-Other-Authors/ai-as-user`` subtree as real fragments,
which keeps them available to retrieval while the fixed zero voice weight and
AI authorship keep them out of the owner's voice corpus.

The caller-owned id is hashed into both the filename and fragment id.  Titles
and raw ids therefore never leak through directory listings, while the full id
remains inside tier-gated frontmatter so a hash collision or hand-edited note
cannot be mistaken for the requested resource.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from itertools import islice
from typing import TYPE_CHECKING, Final, NamedTuple

import frontmatter

from creek._fsio import atomic_write_text
from creek._fslock import vault_lock
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PrivacyTier,
    SourcePlatform,
)
from creek.save.router import SaveTarget, target_directory
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, try_load_fragment
from creek.voice_draft_erasure import erase_draft_traces

if TYPE_CHECKING:
    from pathlib import Path

_VOICE_DRAFT_KEY: Final[str] = "voice_draft"
_VOICE_KEY: Final[str] = "voice"
_PAST_NOTES_KEY: Final[str] = "past_notes"
_LOCK_RELPATH: Final[tuple[str, ...]] = (
    "00-Creek-Meta",
    "locks",
    "voice-drafts.lock",
)
_DEFAULT_TITLE: Final[str] = "Voice draft"
_SOURCE_KIND: Final[str] = "adepthood-voice-draft"
_SAVED_BY: Final[str] = "adepthood-v1"

ReadAdmission = Callable[[PrivacyTier], bool]
"""Predicate deciding whether a caller may touch an existing draft tier."""


class VoiceDraftAction(StrEnum):
    """The three outcomes of an idempotent Voice Draft upsert."""

    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"


class VoiceDraftAccessDeniedError(PermissionError):
    """The addressed draft exists above the caller's admitted ceiling."""


class VoiceDraftStorageError(RuntimeError):
    """The deterministic draft slot exists but cannot be trusted as a draft."""


class VoiceDraftTracesRemainError(RuntimeError):
    """The draft's note is gone but a derived store could not be cleared.

    Repeating the delete finishes the work (#1854).
    """


class _VoiceDraftFailure(StrEnum):
    """Content-free reasons a deterministic draft slot is untrustworthy."""

    SYMLINK = "voice draft path is a symlink"
    UNREADABLE = "voice draft is unreadable"
    INVALID_FRAGMENT = "voice draft is not a valid fragment"
    IDENTITY_MISMATCH = "voice draft identity does not match its slot"
    WRONG_AUTHOR = "voice draft does not carry AI authorship"
    WRONG_NAMESPACE = "voice draft is outside the AI author namespace"
    REDIRECTED_NAMESPACE = "voice draft namespace is redirected"
    NONZERO_VOICE = "voice draft has a non-zero voice weight"
    DISAPPEARED = "voice draft disappeared after its write"


class DrawnOn(NamedTuple):
    """One of the owner's past notes a vault-written letter was shown.

    Attributes:
        fragment_id: The note's id.
        origin: Its ``source.origin_key``, or ``None``.
    """

    fragment_id: str
    origin: str | None


@dataclass(frozen=True, slots=True)
class VoiceDraftRecord:
    """One validated Voice Draft loaded from its deterministic vault path."""

    external_id: str
    fragment_id: str
    title: str
    content: str
    tier: PrivacyTier
    path: Path
    voice: str | None = None
    past_notes: tuple[DrawnOn, ...] = ()


@dataclass(frozen=True, slots=True)
class VoiceDraftDocument:
    """The mutable document fields supplied for one Voice Draft upsert.

    Attributes:
        content: The draft body.
        title: Optional title; the placeholder is stored when absent.
        tier: The draft's tier.
        voice: Which voice a vault-written letter was written in (#2126), kept
            in the private ``voice_draft`` block so a repeat can report it
            without a model call. ``None`` for every other draft.
        past_notes: The owner's past notes a letter was shown. Recorded so that
            purging one of them erases the letter too, and so a repeat can
            name them; empty for every other draft.
    """

    content: str
    title: str | None
    tier: PrivacyTier
    voice: str | None = None
    past_notes: tuple[DrawnOn, ...] = ()


@dataclass(frozen=True, slots=True)
class VoiceDraftWriteResult:
    """A stored record paired with its idempotent write outcome."""

    action: VoiceDraftAction
    record: VoiceDraftRecord


def _identity_digest(external_id: str) -> str:
    """Return the full hexadecimal digest used for the private disk key."""
    return hashlib.sha256(external_id.encode("utf-8")).hexdigest()


def _fragment_id(external_id: str) -> str:
    """Return the fragment id a draft is stored under, whether or not it exists."""
    return f"voice-draft-{_identity_digest(external_id)[:24]}"


def _draft_path(vault_path: Path, external_id: str) -> Path:
    """Return the deterministic, content-free path for *external_id*."""
    digest = _identity_digest(external_id)
    return _draft_namespace(vault_path) / f"voice-draft-{digest}.md"


def _draft_namespace(vault_path: Path) -> Path:
    """Return the canonical namespace, refusing a redirected parent path."""
    canonical_vault = vault_path.resolve(strict=False)
    expected = target_directory(canonical_vault, SaveTarget.AI_AS_USER)
    addressed = target_directory(vault_path, SaveTarget.AI_AS_USER)
    try:
        resolved = addressed.resolve(strict=False)
    except OSError as error:
        raise VoiceDraftStorageError(_VoiceDraftFailure.REDIRECTED_NAMESPACE) from error
    if resolved != expected:
        raise VoiceDraftStorageError(_VoiceDraftFailure.REDIRECTED_NAMESPACE)
    return expected


def _lock_path(vault_path: Path) -> Path:
    """Return the one cross-process lock shared by all Voice Draft mutations."""
    return vault_path.joinpath(*_LOCK_RELPATH)


def _normalise_content(content: str) -> str:
    """Return the body shape frontmatter round-trips from a Markdown note."""
    return content.rstrip()


def _voice_draft_metadata(
    external_id: str, document: VoiceDraftDocument
) -> dict[str, object]:
    """Return the private identity block stored inside the tiered note."""
    block: dict[str, object] = {"external_id": external_id}
    if document.voice is not None:
        block[_VOICE_KEY] = document.voice
    if document.past_notes:
        block[_PAST_NOTES_KEY] = [note._asdict() for note in document.past_notes]
    return block


def _render_record(external_id: str, document: VoiceDraftDocument) -> str:
    """Render one AI-attributed fragment without deriving public text from body."""
    fragment = Fragment(
        id=_fragment_id(external_id),
        title=_effective_title(document),
        source=FragmentSource(
            platform=SourcePlatform.OTHER,
            author=Authorship.AI,
            author_slug=SaveTarget.AI_AS_USER.value,
        ),
        voice_weight=0.0,
        representativeness="endorsed",
        privacy_tier=document.tier,
    )
    metadata = fragment.model_dump(mode="json") | {
        _VOICE_DRAFT_KEY: _voice_draft_metadata(external_id, document),
        "saved_from": {
            "source_kind": _SOURCE_KIND,
            "source_id": external_id,
            "contributing_fragments": [
                note.fragment_id for note in document.past_notes
            ],
            "saved_at": datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            "saved_by": _SAVED_BY,
        },
    }
    body = f"{_normalise_content(document.content)}\n"
    post = frontmatter.Post(content=body, **metadata)
    return frontmatter.dumps(post)


def _stored_external_id(raw: Mapping[str, object]) -> str | None:
    """Return the typed private id from raw metadata, or ``None`` if malformed."""
    identity = raw.get(_VOICE_DRAFT_KEY)
    if not isinstance(identity, Mapping):
        return None
    value = identity.get("external_id")
    return str(value) if isinstance(value, str) else None


def _held_id(raw: Mapping[str, object], external_id: str | None) -> str:
    """Return the id a slot holds, which must be *external_id* when that is given."""
    held = _stored_external_id(raw)
    if held is None or held != (external_id or held):
        raise VoiceDraftStorageError(_VoiceDraftFailure.IDENTITY_MISMATCH)
    return held


def _stored_voice(raw: Mapping[str, object]) -> str | None:
    """Return the recorded voice of a vault-written letter, if any."""
    identity = raw.get(_VOICE_DRAFT_KEY)
    value = identity.get(_VOICE_KEY) if isinstance(identity, Mapping) else None
    return value if isinstance(value, str) else None


def _stored_past_notes(raw: Mapping[str, object]) -> tuple[DrawnOn, ...]:
    """Return the past notes a stored letter was shown, malformed rows left out."""
    identity = raw.get(_VOICE_DRAFT_KEY)
    rows = identity.get(_PAST_NOTES_KEY) if isinstance(identity, Mapping) else None
    if not isinstance(rows, list):
        return ()
    return tuple(
        DrawnOn(str(row["fragment_id"]), _text_or_none(row.get("origin")))
        for row in rows
        if isinstance(row, Mapping) and isinstance(row.get("fragment_id"), str)
    )


def _text_or_none(value: object) -> str | None:
    """Return *value* when it is text."""
    return value if isinstance(value, str) else None


def _load_path(path: Path, external_id: str | None) -> VoiceDraftRecord | None:
    """Load and validate one slot without applying policy.

    The draft must be the one *external_id* names, or, when that is ``None``,
    must name itself.
    """
    if path.is_symlink():
        raise VoiceDraftStorageError(_VoiceDraftFailure.SYMLINK)
    if not path.exists():
        return None
    try:
        loaded = try_load_fragment(path)
    except FRONTMATTER_LOAD_ERRORS as error:
        raise VoiceDraftStorageError(_VoiceDraftFailure.UNREADABLE) from error
    if loaded is None:
        raise VoiceDraftStorageError(_VoiceDraftFailure.INVALID_FRAGMENT)
    fragment, content, raw = loaded
    held = _held_id(raw, external_id)
    if str(fragment.source.author) != Authorship.AI.value:
        raise VoiceDraftStorageError(_VoiceDraftFailure.WRONG_AUTHOR)
    if fragment.source.author_slug != SaveTarget.AI_AS_USER.value:
        raise VoiceDraftStorageError(_VoiceDraftFailure.WRONG_NAMESPACE)
    if fragment.voice_weight != 0.0:
        raise VoiceDraftStorageError(_VoiceDraftFailure.NONZERO_VOICE)
    return VoiceDraftRecord(
        external_id=held,
        fragment_id=fragment.id,
        title=fragment.title,
        content=content,
        tier=PrivacyTier(str(fragment.privacy_tier)),
        path=path,
        voice=_stored_voice(raw),
        past_notes=_stored_past_notes(raw),
    )


def read_voice_draft(*, vault_path: Path, external_id: str) -> VoiceDraftRecord | None:
    """Return one validated draft, or ``None`` when its slot is absent."""
    return _load_path(_draft_path(vault_path, external_id), external_id)


def newest_voice_drafts(
    vault_path: Path, *, admits: ReadAdmission, limit: int
) -> tuple[VoiceDraftRecord, ...]:
    """Return the *limit* newest admitted drafts, newest first.

    Files are opened newest first and no further than needed. One that is not a
    valid draft, or that *admits* refuses, is passed over.

    Args:
        vault_path: The vault root.
        admits: Whether a draft of a given tier may be read.
        limit: How many to return at most.

    Returns:
        The drafts.
    """
    try:
        slots = sorted(
            _draft_namespace(vault_path).glob("*.md"),
            key=lambda slot: slot.lstat().st_mtime,
            reverse=True,
        )
    except (OSError, VoiceDraftStorageError):
        return ()
    drafts = (_draft_in(slot) for slot in slots)
    return tuple(
        islice((one for one in drafts if one is not None and admits(one.tier)), limit)
    )


def _draft_in(slot: Path) -> VoiceDraftRecord | None:
    """Return the draft a slot holds, or ``None`` when it is not a valid one."""
    try:
        return _load_path(slot, None)
    except VoiceDraftStorageError:
        return None


def upsert_voice_draft(
    *,
    vault_path: Path,
    external_id: str,
    document: VoiceDraftDocument,
    existing_is_admitted: ReadAdmission,
) -> VoiceDraftWriteResult:
    """Atomically create or update one external-id-owned Voice Draft.

    The admission predicate is evaluated while the mutation lock is held, so a
    lower-ceiling caller cannot race an admitted reader and overwrite a draft
    whose existing bytes it could not have read.
    """
    effective_title = _effective_title(document)
    effective_content = _normalise_content(document.content)
    with vault_lock(_lock_path(vault_path)):
        path = _prepared_path(vault_path, external_id)
        existing = _load_path(path, external_id)
        if existing is not None and not existing_is_admitted(existing.tier):
            raise VoiceDraftAccessDeniedError
        if (
            existing is not None
            and existing.title == effective_title
            and existing.content == effective_content
            and existing.tier == document.tier
        ):
            return VoiceDraftWriteResult(VoiceDraftAction.UNCHANGED, existing)
        stored = _write_record(path, external_id, document)
        action = (
            VoiceDraftAction.CREATED if existing is None else VoiceDraftAction.UPDATED
        )
        return VoiceDraftWriteResult(action, stored)


def create_voice_draft_if_absent(
    *,
    vault_path: Path,
    external_id: str,
    document: VoiceDraftDocument,
    existing_is_admitted: ReadAdmission,
) -> VoiceDraftWriteResult:
    """Create one Voice Draft only when its slot is empty (#1862).

    The first-writer-wins sibling of :func:`upsert_voice_draft`, for a document
    whose content is expensive to regenerate and must not be silently replaced:
    a vault-written letter. The emptiness check and the write share the one
    mutation lock, so two concurrent letters for the same id store exactly one
    of them and both callers are answered with it.

    Args:
        vault_path: The vault root.
        external_id: The caller-owned identity of the draft.
        document: The draft to store when the slot is empty.
        existing_is_admitted: Read admission for a draft already in the slot,
            evaluated under the lock.

    Returns:
        ``CREATED`` with the new record, or ``UNCHANGED`` with the record that
        already held the slot.

    Raises:
        VoiceDraftAccessDeniedError: When the slot holds a draft above the
            caller's admitted ceiling.
        VoiceDraftStorageError: When the slot exists but is not a valid draft.
    """
    with vault_lock(_lock_path(vault_path)):
        path = _prepared_path(vault_path, external_id)
        existing = _load_path(path, external_id)
        if existing is not None:
            if not existing_is_admitted(existing.tier):
                raise VoiceDraftAccessDeniedError
            return VoiceDraftWriteResult(VoiceDraftAction.UNCHANGED, existing)
        stored = _write_record(path, external_id, document)
        return VoiceDraftWriteResult(VoiceDraftAction.CREATED, stored)


def _effective_title(document: VoiceDraftDocument) -> str:
    """Return the stored title: the caller's, stripped, or the placeholder."""
    return document.title.strip() if document.title is not None else _DEFAULT_TITLE


def _prepared_path(vault_path: Path, external_id: str) -> Path:
    """Ensure the canonical namespace exists and return the draft's slot.

    Called with the mutation lock held.
    """
    _draft_namespace(vault_path).mkdir(parents=True, exist_ok=True)
    return _draft_path(vault_path, external_id)


def _write_record(
    path: Path, external_id: str, document: VoiceDraftDocument
) -> VoiceDraftRecord:
    """Atomically write *document* into *path* and return the reloaded record.

    Called with the mutation lock held.

    Raises:
        VoiceDraftStorageError: When the written slot cannot be read back.
    """
    atomic_write_text(path, _render_record(external_id, document))
    stored = _load_path(path, external_id)
    if stored is None:
        raise VoiceDraftStorageError(_VoiceDraftFailure.DISAPPEARED)
    return stored


def delete_voice_draft(
    *,
    vault_path: Path,
    external_id: str,
    existing_is_admitted: ReadAdmission,
) -> VoiceDraftRecord | None:
    """Delete one admitted draft with what was derived from it (#1854).

    An empty slot is not an error, and its derived stores are cleared too: the
    call that emptied it may have failed before it could clear them.

    Args:
        vault_path: The vault root.
        external_id: The caller-owned identity of the draft.
        existing_is_admitted: Read admission for a draft in the slot, evaluated
            under the lock.

    Returns:
        The deleted record, or ``None`` when the slot was already empty. Either
        way the draft is verifiably absent from the slot and from every store
        :func:`~creek.voice_draft_erasure.erase_draft_traces` names.

    Raises:
        VoiceDraftAccessDeniedError: When the slot holds a draft above the
            caller's admitted ceiling; nothing is deleted.
        VoiceDraftStorageError: When the slot exists but is not a valid draft.
        VoiceDraftTracesRemainError: When the note is gone but a derived store
            could not be cleared or read back.
    """
    path = _draft_path(vault_path, external_id)
    with vault_lock(_lock_path(vault_path)):
        existing = _load_path(path, external_id)
        if existing is not None:
            if not existing_is_admitted(existing.tier):
                raise VoiceDraftAccessDeniedError
            path.unlink()
        # The slot's path is under the resolved vault; so must the root be.
        root = vault_path.resolve(strict=False)
        if not erase_draft_traces(root, path, _fragment_id(external_id)):
            raise VoiceDraftTracesRemainError
        return existing
