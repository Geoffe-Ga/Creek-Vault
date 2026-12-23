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
4. *Routing.* The prompt carries only the caller's own entry and note, so its
   content tier is the declared one. :func:`creek_mcp.tier_ceiling.routing_tier`
   takes the more sensitive of that and the ceiling-derived tier, and the
   tier-keyed factory resolves the ``generation`` stage through the vault's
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
carries it after the care policy and the Higher Self framing. With none the
prompt is unchanged, and so it is when the style would push the prompt past the
shared pool's cap (:func:`_style_within_cap`, #2143). The voice applied is
stored in the Voice Draft, so a repeat reports it without a model call. Earlier
letters are AI-authored, zero-weight Voice Drafts under ``11-Other-Authors`` and
never become style.

**Disclosure.** The audit row and the log records carry lengths, the declared
tier and a closed-vocabulary outcome only — never the entry, the note, the
prompt or the letter.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol, TypeAlias

from creek._fslock import VaultLockTimeoutError
from creek.care.guardrail import CARE_POLICY
from creek.classify.llm.pool_boundary import pool_prompt_within_cap
from creek.classify.llm.providers import (
    PROVIDER_CALL_FAILURES,
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.config import CONFIG_LOAD_FAILURES
from creek.reply_voice import HIGHER_SELF_STYLE, ReplyStyle, ReplyVoice
from creek.voice_drafts import (
    VoiceDraftAccessDeniedError,
    VoiceDraftAction,
    VoiceDraftDocument,
    VoiceDraftRecord,
    VoiceDraftStorageError,
    VoiceDraftWriteResult,
    create_voice_draft_if_absent,
    read_voice_draft,
)
from creek_mcp.api.models import MAX_LETTER_CHARS
from creek_mcp.audit import MCPAuditLog
from creek_mcp.tier_ceiling import (
    TierCeiling,
    routing_tier,
    tier_allowed,
    to_privacy_override,
    write_tier_allowed,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.models import PrivacyTier

__all__ = [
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
        STORAGE_BUSY: The Voice Draft mutation lock could not be taken in time.
        STORAGE_INVALID: The addressed slot exists but is not a valid draft.
    """

    ABOVE_CEILING = "above_ceiling"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    RATE_LIMITED = "rate_limited"
    REQUEST_KEY_REJECTED = "request_key_rejected"
    EMPTY_LETTER = "empty_letter"
    STORAGE_BUSY = "storage_busy"
    STORAGE_INVALID = "storage_invalid"


@dataclass(frozen=True, slots=True)
class LetterSource:
    """The caller's own material a letter is written from.

    Attributes:
        content: The full journal entry.
        note: The margin note being expanded.
        anchor_text: The passage the note anchors to.
        kind: The note's kind token.
        tier: The source entry's tier, never ``INTIMATE`` from the wire.
        title: Optional stored title.
    """

    content: str
    note: str
    anchor_text: str
    kind: str
    tier: PrivacyTier
    title: str | None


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
    """

    vault_path: Path
    external_id: str
    ceiling: TierCeiling
    consumer: str
    build_factory: Callable[[], LetterLLMFactory]
    care_guard: Callable[[str], str | None]
    apply_owner_voice: bool = True


def build_letter_prompt(
    source: LetterSource, style: ReplyStyle = HIGHER_SELF_STYLE
) -> str:
    """Compose the letter prompt from the caller's own entry and note.

    Instructions first, then each caller field inside its own named delimiter,
    so the model can tell the material it is grounded in from the task. The
    care policy always leads. With the owner's style (#2126) the Higher Self
    framing is kept and the owner's source-free style block follows the
    instructions; without it the prompt is exactly the generic one.

    Args:
        source: The entry and note to write from.
        style: The owner's style, or :data:`HIGHER_SELF_STYLE` for none.

    Returns:
        The prompt.
    """
    owner = style.voice is ReplyVoice.OWNER
    voice = (
        "in their own Higher Self's voice and in the owner's own style, as "
        "described below,"
        if owner
        else "in their own Higher Self's voice,"
    )
    instructions = (
        "You are writing a short, warm letter to the person whose journal this "
        f"is, {voice} expanding on a margin note left on "
        "their entry: their words and wisdom handed back, never advice or a plan. "
        "Stay grounded in the passage the note anchors to and in the entry around "
        "it; speak in second person, plainly, like a smart friend. If a stage or "
        "phase of the wavelength fits, name it as a capacity or a season, never as "
        "who they are and never as above or below another. Be honest about what is "
        "hard; promise no arrival and no permanence. Leave them free to take or "
        "leave what you notice. Never refer to yourself as an AI. Return only the "
        "letter's text: no title, preamble, or Markdown fence."
    )
    material = (
        f"Margin note kind: {source.kind}\n"
        f"<note>\n{source.note}\n</note>\n\n"
        f"The passage it anchors to:\n<passage>\n{source.anchor_text}\n</passage>\n\n"
        f"The full entry for context:\n<entry>\n{source.content}\n</entry>"
    )
    head = f"{instructions}\n\n{style.block}" if owner else instructions
    return f"{CARE_POLICY}\n\n{head}\n\n{material}"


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


def _generate(
    call: LetterCall, source: LetterSource, style: ReplyStyle
) -> str | LetterRefusal:
    """Dial the tier-routed model once and return the bounded letter.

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
    """
    tier = routing_tier(call.ceiling, source.tier)
    try:
        llm = call.build_factory()(tier, max_tokens=LETTER_MAX_OUTPUT_TOKENS)
        completion = llm(build_letter_prompt(source, style))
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
    letter = _bounded_letter(completion)
    return letter or LetterRefusal.EMPTY_LETTER


def _store(
    call: LetterCall, source: LetterSource, letter: str, voice: ReplyVoice
) -> LetterWrite | LetterRefusal:
    """Store *letter* first-writer-wins under the caller's id, with its voice."""
    try:
        return create_voice_draft_if_absent(
            vault_path=call.vault_path,
            external_id=call.external_id,
            document=VoiceDraftDocument(
                content=letter,
                title=source.title,
                tier=source.tier,
                voice=voice.value,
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


def _letter_style(call: LetterCall) -> ReplyStyle:
    """Return the style this letter is written in (#2126).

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

    return reply_style(call.vault_path, override=to_privacy_override(call.ceiling))


def _style_within_cap(source: LetterSource, style: ReplyStyle) -> ReplyStyle:
    """Return *style*, or the generic one when its prompt exceeds the pool's cap.

    The pool refuses a prompt over its cap, and a letter in the Higher Self
    voice is worth more than none (#2143). The rule is the one a reflection
    follows (:func:`creek_mcp.tools.reflect._capped_prompt`): the style is given
    up on every route, a local one included, so the voice does not depend on
    which provider is configured, and the entry is never trimmed. An entry too
    long on its own is still sent, and the provider decides.
    """
    if pool_prompt_within_cap(build_letter_prompt(source, style)):
        return style
    return HIGHER_SELF_STYLE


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
    style = _style_within_cap(source, _letter_style(call))
    letter = _generate(call, source, style)
    if isinstance(letter, LetterRefusal):
        return letter
    stored = _store(call, source, letter, style.voice)
    if style.voice is ReplyVoice.OWNER and not isinstance(stored, LetterRefusal):
        _log_voice_rating(call.vault_path, letter)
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
