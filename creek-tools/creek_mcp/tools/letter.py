"""The vault writes a margin note's Voice Draft letter (#1862).

A vault-bound Adepthood writer's AI operations must stay inside their vault, so
the letter that expands one margin note is written here rather than by an
app-side provider, and stored as the same AI-attributed Voice Draft
``PUT /v1/voice-drafts/{external_id}`` writes. This module is the
transport-neutral half; :mod:`creek_mcp.httpapi.letters` maps its outcomes onto
the wire.

**The gates, in order, and why that order.**

1. *Ceiling.* The declared entry tier must be writable under the caller's
   ceiling (:func:`creek_mcp.tier_ceiling.write_tier_allowed`) — a ``personal``
   entry under an ``open`` ceiling is refused before anything else happens.
2. *Care.* :func:`creek.care.guardrail.acute_distress_guard` runs on the entry
   and on the note before any model call; an acute-distress source escalates
   instead of being written to.
3. *Existing letter.* A slot already holding an admitted letter is returned as
   stored, with no model call: a note's first letter is the letter, and a retry
   after a lost acknowledgement costs nothing. A slot above the ceiling is
   refused, exactly as the Voice Draft read is.
4. *Routing.* The prompt carries the caller's own entry and note and vault
   content no more sensitive than them, so its content tier is the declared
   one. :func:`creek_mcp.tier_ceiling.routing_tier` takes the more sensitive of
   that and the ceiling-derived tier, and the tier-keyed factory resolves the
   ``generation`` stage through the vault's
   :class:`~creek.classify.llm.router.ModelRouter`, so an ``INTIMATE`` call is
   forced local or refused (``IntimateRoutingError``), and a cloud provider is
   built only with cloud consent. This module never picks a provider.
5. *Write.* The letter is stored first-writer-wins
   (:func:`creek.voice_drafts.create_voice_draft_if_absent`), so two concurrent
   letters for one id store exactly one.

**Voice (#2126).** Once every gate has passed and no stored letter answers,
:func:`creek.author.reply_voice.reply_style` reads the owner's own style —
owner-authored skills, register samples admitted at the caller's ceiling, and
the voice fingerprint when that ceiling admits ``personal`` — and the prompt
carries it after the care policy and the ask. The voice applied is stored in the
Voice Draft, so a repeat reports it without a model call. Earlier letters are
AI-authored, zero-weight Voice Drafts under ``11-Other-Authors`` and never become
style; the newest ride along only so that a new letter does not repeat them.

**What a letter is read beside (#2530, contract 0.67).** After the same gates the
entry is placed on the wavelength (its saved labels, else one short call to the letter's
own model) and up to three of the owner's past notes are found there, each at or
below both the ceiling and the entry's own tier (ADR-0022). A caller that could
not be told which notes were used gets neither. The notes are recorded in the
stored letter, so purging one erases the letter too. What the shared pool's cap
has no room for is given up in the order :func:`creek_mcp.tools.letter_prompt.fitted`
says.

**Disclosure.** The audit row and the log records carry lengths, the declared
tier and a closed-vocabulary outcome only — never the entry, the note, the
prompt or the letter.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING, Final, Protocol, TypeAlias

from creek._fslock import VaultLockTimeoutError
from creek.classify.llm.providers import (
    PROVIDER_CALL_FAILURES,
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.config import CONFIG_LOAD_FAILURES
from creek.reply_voice import HIGHER_SELF_STYLE, ReplyStyle, ReplyVoice
from creek.voice_drafts import (
    DrawnOn,
    VoiceDraftAccessDeniedError,
    VoiceDraftAction,
    VoiceDraftDocument,
    VoiceDraftRecord,
    VoiceDraftStorageError,
    VoiceDraftWriteResult,
    create_voice_draft_if_absent,
    delete_voice_draft,
    newest_voice_drafts,
    read_voice_draft,
)
from creek_mcp.api.models import MAX_LETTER_CHARS
from creek_mcp.audit import MCPAuditLog
from creek_mcp.past_grounding import (
    Entry,
    PastGrounding,
    admitted_tiers,
    ground_in_past_notes,
    origins_now,
    placed_by_model,
)
from creek_mcp.tier_ceiling import (
    TierCeiling,
    routing_tier,
    tier_allowed,
    to_privacy_override,
    write_tier_allowed,
)
from creek_mcp.tools.letter_prompt import (
    LetterBeside,
    LetterSource,
    build_letter_prompt,
    fitted,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.models import PrivacyTier
    from creek.vault.past_notes import PastNote, Position
    from creek_mcp.index_warmer import IndexWarmer

__all__ = [
    "EARLIER_LETTERS",
    "LETTER_MAX_OUTPUT_TOKENS",
    "MAX_LETTER_CHARS",
    "LetterCall",
    "LetterEscalation",
    "LetterLLMFactory",
    "LetterRefusal",
    "LetterSource",
    "LetterWrite",
    "build_letter_prompt",
    "letter_voice",
    "write_letter",
]

TOOL_NAME: Final[str] = "creek.letter.write"
"""The audit-log tool name of one letter attempt."""

EARLIER_LETTERS: Final[int] = 2
"""How many letters already written ride along, so that a new one is new."""

LETTER_MAX_OUTPUT_TOKENS: Final[int] = 1_500
"""Hard output budget for one letter turn.

Sized for a short letter of a few hundred words with headroom; a turn that
reaches it is refused as truncated by the production completion rather than
stored half-written.
"""

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

_UNAVAILABLE_FAILURES: Final[tuple[type[Exception], ...]] = (
    *PROVIDER_CALL_FAILURES,
    *CONFIG_LOAD_FAILURES,
)
"""What a letter's dial raises that means "no provider can write it now".

:data:`~creek.classify.llm.providers.PROVIDER_CALL_FAILURES` — an Ollama
``httpx.HTTPError`` included since #2083 — plus
:data:`~creek.config.CONFIG_LOAD_FAILURES`, what a vault config that cannot
load raises while the factory is built: ``OSError``, ``ValueError`` and, since
#2097, ``yaml.YAMLError``, which is not a ``ValueError`` and used to escape as
a ``500``. Named rather than starred inline because mypy rejects a starred
``except`` tuple.
"""


class LetterRefusal(StrEnum):
    """The closed vocabulary of reasons a letter is not written.

    Attributes:
        ABOVE_CEILING: The declared tier, or the stored letter's tier, is above
            the caller's ceiling.
        PROVIDER_UNAVAILABLE: No provider may serve this routing tier — it is
            unavailable, unconsented, unpinned, or the router refused to egress.
        RATE_LIMITED: The dial was admitted nowhere: the shared pool refused
            admission, or the vendor a writer's request key spends on answered
            ``429``. Split from ``PROVIDER_UNAVAILABLE`` because only one of
            the two clears by waiting, and because the reflection route beside
            this one has reported the distinction since contract 0.19 while
            dialling the very same ``generation`` chokepoint against the very
            same account (ADR-0016 Decision 1 items 4 and 8; #1903 step 6).
            Nothing is stored, exactly as for every other refusal.
        REQUEST_KEY_REJECTED: The vendor refused the writer's request-scoped
            key (ADR-0015) with ``401``/``403``. Split from
            ``PROVIDER_UNAVAILABLE`` because waiting never clears it — only
            the writer replacing the key does — and because the reflection
            route beside this one reports it the same way since contract
            0.28. Raised only for a call that carried a request key; the
            operator's own refused key stays ``PROVIDER_UNAVAILABLE``.
        EMPTY_LETTER: The model's turn was blank; nothing is stored.
        PAST_NOTE_GONE: A past note the letter was shown is no longer in the
            vault, so the letter is not kept; asking again writes another.
        STORAGE_BUSY: The Voice Draft mutation lock could not be taken in time.
        STORAGE_INVALID: The addressed slot exists but is not a valid draft.
    """

    ABOVE_CEILING = "above_ceiling"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    RATE_LIMITED = "rate_limited"
    REQUEST_KEY_REJECTED = "request_key_rejected"
    EMPTY_LETTER = "empty_letter"
    PAST_NOTE_GONE = "past_note_gone"
    STORAGE_BUSY = "storage_busy"
    STORAGE_INVALID = "storage_invalid"


@dataclass(frozen=True, slots=True)
class LetterEscalation:
    """The care guard fired; the caller is handed the care signal instead.

    Attributes:
        reason: The guard's stable reason code, never matched text.
    """

    reason: str


LetterWrite: TypeAlias = VoiceDraftWriteResult
"""A stored letter: ``CREATED``, or ``UNCHANGED`` when the id held one."""

LetterOutcome: TypeAlias = LetterWrite | LetterEscalation | LetterRefusal
"""Everything :func:`write_letter` can answer."""


class _LetterLLM(Protocol):
    """A prompt-completion callable returning the letter text."""

    def __call__(self, prompt: str, /) -> str:
        """Return the completion for *prompt*."""


class LetterLLMFactory(Protocol):
    """Tier-keyed builder for the letter LLM client.

    The production factory resolves the ``generation`` stage through the
    vault's :class:`~creek.classify.llm.router.ModelRouter`; see
    :func:`creek_mcp.server._build_letter_llm_factory`.
    """

    def __call__(self, tier: PrivacyTier, *, max_tokens: int) -> _LetterLLM:
        """Return a routed completion callable with a hard output ceiling."""


@dataclass(frozen=True, slots=True)
class LetterCall:
    """Everything one :func:`write_letter` call needs besides its source.

    Attributes:
        vault_path: The vault root.
        external_id: The caller-owned id the letter is stored under.
        ceiling: The caller's admitted ceiling.
        consumer: The authenticated consumer, for the audit row.
        build_factory: Zero-argument thunk returning the tier-keyed factory.
            Invoked only once every gate has passed, so a provider that cannot
            be built costs nothing on a refused call.
        care_guard: ``(text) -> reason | None``.
        apply_owner_voice: Whether the owner's style may shape the letter
            (#2126). ``POST /v1/letters`` passes ``False`` to a caller
            declaring a minor below
            :data:`~creek_mcp.api.models.VOICE_SINCE_MINOR`, which cannot read
            ``voice``: its prompt stays the generic Higher Self one, byte for
            byte, the owner's style is not read, and the letter is stored as
            ``higher_self``.
        names_past_notes: Whether the caller is told which past notes a letter
            was shown (contract 0.67). Without that it could not remove the
            letter with one of them, so its letters are placed nowhere and read
            beside none, and cost one dial as before.
        warmer: The server's background index upkeep, or ``None``.
        pool_capped: Whether the shared pool's prompt cap applies. It does not
            when the writer's own key pays, a call that never reaches the pool.
    """

    vault_path: Path
    external_id: str
    ceiling: TierCeiling
    consumer: str
    build_factory: Callable[[], LetterLLMFactory]
    care_guard: Callable[[str], str | None]
    apply_owner_voice: bool = True
    names_past_notes: bool = False
    warmer: IndexWarmer | None = None
    pool_capped: bool = True


LETTER_RATING_TOOL: Final = "creek.letter"
"""The writing path an owner-voiced letter's rating is logged under."""


def letter_voice(record: VoiceDraftRecord) -> ReplyVoice:
    """Return the voice a stored letter was written in.

    Only an explicit ``owner`` record is the owner's voice. Every letter
    stored before #2126 carries no voice and was written in the generic
    Higher Self voice, and anything unrecognised is never promoted to owner.
    """
    if record.voice == ReplyVoice.OWNER.value:
        return ReplyVoice.OWNER
    return ReplyVoice.HIGHER_SELF


def _bounded_letter(completion: str) -> str:
    """Return the completion stripped and capped to :data:`MAX_LETTER_CHARS`."""
    return completion.strip()[:MAX_LETTER_CHARS].rstrip()


def _audit(call: LetterCall, source: LetterSource) -> None:
    """Append the one body-free audit row for this attempt."""
    MCPAuditLog(call.vault_path).append(
        tool=TOOL_NAME,
        args={
            "has_external_id": True,
            "has_title": source.title is not None,
            "content_len": len(source.content),
            "note_len": len(source.note),
            "tier": source.tier.value,
        },
        tier_ceiling=call.ceiling,
        consumer=call.consumer,
    )


def _log_outcome(call: LetterCall, outcome: str) -> None:
    """Record one closed-vocabulary outcome, keyed by consumer only."""
    _LOGGER.info(
        "letter outcome",
        extra={"letter_outcome": outcome, "consumer": call.consumer},
    )


def _existing_letter(
    call: LetterCall,
) -> VoiceDraftRecord | LetterRefusal | None:
    """Return the admitted letter already in the slot, a refusal, or ``None``."""
    try:
        existing = read_voice_draft(
            vault_path=call.vault_path, external_id=call.external_id
        )
    except (OSError, VoiceDraftStorageError):
        return LetterRefusal.STORAGE_INVALID
    if existing is not None and not tier_allowed(existing.tier, call.ceiling):
        return LetterRefusal.ABOVE_CEILING
    return existing


@dataclass(frozen=True, slots=True)
class _Written:
    """One letter just written, and what it was read beside."""

    text: str
    beside: LetterBeside


def _generate(call: LetterCall, source: LetterSource) -> _Written | LetterRefusal:
    """Gather what the letter is read beside, dial the model, return its letter.

    The cap clause is ordered **first** and that ordering is the whole of
    #1903 step 6 on this side of the seam:
    :class:`~creek.classify.llm.providers.ProviderRateLimitError` subclasses
    ``RuntimeError``, so the broad clause below used to swallow it and report a
    per-account admission refusal as an unavailable provider — while
    ``creek_mcp/tools/reflect.py``, dialling the same chokepoint, separated the
    two. A cap clears by waiting and an outage may not, and the writer is owed
    the difference on whichever route they happened to ask on. A refused
    request key is ordered ahead of the broad clause for the same reason
    (contract 0.28): it too subclasses ``RuntimeError``, and it clears only
    when the writer replaces the key.

    Placing an unplaced entry is a dial of its own, so it happens in here,
    under the same clauses.
    """
    tier = routing_tier(call.ceiling, source.tier)
    try:
        factory = call.build_factory()

        def model(max_tokens: int) -> _LetterLLM:
            return factory(tier, max_tokens=max_tokens)

        beside = fitted(
            source, _read_beside(call, source, model), capped=call.pool_capped
        )
        prompt = build_letter_prompt(source, beside)
        letter = _bounded_letter(model(LETTER_MAX_OUTPUT_TOKENS)(prompt))
    except ProviderRateLimitError:
        return LetterRefusal.RATE_LIMITED
    except RequestKeyRejectedError:
        return LetterRefusal.REQUEST_KEY_REJECTED
    except _UNAVAILABLE_FAILURES:
        # ``IntimateRoutingError`` is a ``RuntimeError``: the router refused to
        # egress and there is no local backend. It never falls back to cloud.
        # An Ollama ``httpx.HTTPError`` is not a ``RuntimeError``, and it is an
        # unavailable provider all the same: ``docs/api.md`` promises a
        # retryable ``503`` for one, not the ``500`` its escape used to earn
        # (#2083). No new log record here: ``_log_outcome`` already writes the
        # closed-vocabulary record the module's Disclosure paragraph allows.
        return LetterRefusal.PROVIDER_UNAVAILABLE
    return _Written(letter, beside) if letter else LetterRefusal.EMPTY_LETTER


def _read_beside(
    call: LetterCall, source: LetterSource, model: Callable[[int], _LetterLLM]
) -> LetterBeside:
    """Gather what this letter is read beside (#2530).

    A careful letter is read beside nothing and costs no lookup.
    """
    if source.careful:
        return LetterBeside()
    past = _past_beside(call, source, model)
    position = past.position
    admitted = admitted_tiers(call.ceiling, source.tier)
    earlier = newest_voice_drafts(
        call.vault_path, admits=admitted.__contains__, limit=EARLIER_LETTERS
    )
    return LetterBeside(
        position=position,
        past=past.notes,
        earlier=tuple(draft.content for draft in earlier),
        course=source.course_at(position),
        style=_letter_style(call, position),
    )


def _past_beside(
    call: LetterCall, source: LetterSource, model: Callable[[int], _LetterLLM]
) -> PastGrounding:
    """Return where the entry stands, and the past notes to read it beside.

    Where it stands comes from its saved labels, else one short call to the
    letter's own model, made even when the vault holds no past writing: a place
    is worth teaching on its own. Only for a caller that is told which notes
    were used, because only it can let the letter go with one of them.
    """
    if not call.names_past_notes:
        return PastGrounding()

    @cache
    def place(text: str) -> Position:
        return placed_by_model(text, model)

    past = ground_in_past_notes(
        Entry(source.content, tier=source.tier, sources=source.entry_sources),
        call.vault_path,
        call.ceiling,
        place=place,
        warmer=call.warmer,
    )
    if past.position.is_placed:
        return past
    return past._replace(position=place(source.content).linked_as(past.position))


def _every_note_still_held(call: LetterCall, past: tuple[PastNote, ...]) -> bool:
    """Return whether the vault still holds every past note the letter was shown.

    A letter takes seconds, and the owner may erase a note meanwhile.
    """
    ids = {note.fragment_id for note in past}
    return not ids or ids <= origins_now(call.vault_path, ids, call.ceiling).keys()


def _store_while_held(
    call: LetterCall, source: LetterSource, written: _Written
) -> LetterWrite | LetterRefusal:
    """Store the letter, and take it back if a note it was shown has gone.

    Checked after the write and not before it: a purge that comes later finds
    the letter by itself, and one that came earlier is seen here.
    """
    stored = _store(call, source, written)
    if isinstance(stored, LetterRefusal) or stored.action is VoiceDraftAction.UNCHANGED:
        return stored
    if _every_note_still_held(call, written.beside.past):
        return stored
    try:
        delete_voice_draft(
            vault_path=call.vault_path,
            external_id=call.external_id,
            existing_is_admitted=lambda tier: tier_allowed(tier, call.ceiling),
        )
    except (OSError, RuntimeError):
        # A lock held elsewhere, or a derived store that would not clear. The
        # caller is refused either way, and its own delete finishes the work.
        return LetterRefusal.STORAGE_BUSY
    return LetterRefusal.PAST_NOTE_GONE


def _store(
    call: LetterCall, source: LetterSource, written: _Written
) -> LetterWrite | LetterRefusal:
    """Store the letter first-writer-wins, with its voice and the notes it was shown."""
    try:
        return create_voice_draft_if_absent(
            vault_path=call.vault_path,
            external_id=call.external_id,
            document=VoiceDraftDocument(
                content=written.text,
                title=source.title,
                tier=source.tier,
                voice=written.beside.style.voice.value,
                past_notes=tuple(
                    DrawnOn(note.fragment_id, note.origin)
                    for note in written.beside.past
                ),
            ),
            existing_is_admitted=lambda tier: tier_allowed(tier, call.ceiling),
        )
    except VoiceDraftAccessDeniedError:
        return LetterRefusal.ABOVE_CEILING
    except VaultLockTimeoutError:
        return LetterRefusal.STORAGE_BUSY
    except (OSError, VoiceDraftStorageError):
        return LetterRefusal.STORAGE_INVALID


def _care_reason(call: LetterCall, source: LetterSource) -> str | None:
    """Return the care guard's reason for the entry or the note, if either fires."""
    return call.care_guard(source.content) or call.care_guard(source.note)


def _letter_style(call: LetterCall, position: Position) -> ReplyStyle:
    """Return the style this letter is written in (#2126).

    *position* picks the owner's skills and the shipped tone for that place, as
    it does for a reflection (ADR-0022).

    Read after the ceiling, care and stored-letter gates, so an above-ceiling,
    escalated or repeated call reads none of the owner's style. It *is* read
    before the dial, so a call refused at dial time (rate limit, rejected key,
    unavailable provider) has already read it; nothing it read is stored or
    returned on that path. Samples are admitted at the caller's own ceiling.
    A caller that cannot read ``voice`` (``apply_owner_voice`` false) gets the
    generic style without reading anything.

    Imported here, not at module top: the HTTP API must cold-start without
    importing ``creek.author`` (tests/test_container_image_contract.py).
    """
    if not call.apply_owner_voice:
        return HIGHER_SELF_STYLE
    from creek.author.reply_voice import reply_style

    return reply_style(
        call.vault_path,
        override=to_privacy_override(call.ceiling),
        position=position,
    )


def _admitted_outcome(call: LetterCall, source: LetterSource) -> LetterOutcome:
    """Run the gates after the ceiling check, in source order."""
    reason = _care_reason(call, source)
    if reason:
        return LetterEscalation(reason=reason)
    existing = _existing_letter(call)
    if isinstance(existing, LetterRefusal):
        return existing
    if existing is not None:
        return VoiceDraftWriteResult(VoiceDraftAction.UNCHANGED, existing)
    written = _generate(call, source)
    if isinstance(written, LetterRefusal):
        return written
    stored = _store_while_held(call, source, written)
    owner = written.beside.style.voice is ReplyVoice.OWNER
    if owner and not isinstance(stored, LetterRefusal):
        _log_voice_rating(call.vault_path, written.text)
    return stored


def _log_voice_rating(vault_path: Path, letter: str) -> None:
    """Rate an owner-voiced letter and append it to the voice-ratings ledger.

    Monitoring only: nothing is refused or returned, and the wire shape is
    unchanged. Only letters written in the owner's style are rated; the
    generic Higher Self voice is not meant to match the owner's fingerprint.
    Imported here for the same cold-start reason as :func:`_letter_style`.
    """
    from creek.generate.ai_style.rating import load_voice_scorer, record_voice_rating

    scorer = load_voice_scorer(vault_path)
    record_voice_rating(
        vault_path,
        tool=LETTER_RATING_TOOL,
        rating=None if scorer is None else scorer.rate(letter),
    )


def write_letter(call: LetterCall, source: LetterSource) -> LetterOutcome:
    """Write, store and return one margin note's Voice Draft letter.

    Args:
        call: The vault, id, ceiling, consumer, factory thunk and care guard.
        source: The caller's own entry and note.

    Returns:
        The stored letter (``CREATED`` or ``UNCHANGED``), an escalation, or a
        closed-vocabulary refusal. Nothing is stored on any non-``CREATED``
        path.
    """
    _audit(call, source)
    outcome: LetterOutcome
    if not write_tier_allowed(source.tier, call.ceiling):
        outcome = LetterRefusal.ABOVE_CEILING
    else:
        outcome = _admitted_outcome(call, source)
    _log_outcome(call, _outcome_word(outcome))
    return outcome


def _outcome_word(outcome: LetterOutcome) -> str:
    """Return the closed-vocabulary word naming *outcome* for the log."""
    if isinstance(outcome, LetterRefusal):
        return outcome.value
    if isinstance(outcome, LetterEscalation):
        return "escalated"
    return outcome.action.value
