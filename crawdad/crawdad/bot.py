"""Pure-logic Discord message handling (FEAT-013 → FEAT-015 → FEAT-027).

``handle_message`` is a free function so the test suite can drive it
with fakes for ``Message``, ``Author``, and ``Channel``. The thin
``CrawDadClient`` subclass forwards Discord events; every interesting
decision lives here.

FEAT-015 wires the full agent loop: the handler hands off to
:func:`crawdad.loop.run_one_turn`, which orchestrates router →
dispatcher → composer with a hard cap of
:attr:`CrawDadConfig.max_loop_rounds` (default
:data:`crawdad.config.MAX_LOOP_ROUNDS`; FEAT-036). The handler's other
responsibilities are the allowlist gate, the session-state fallback,
posting the loop's reply, and (FEAT-027) processing Discord
attachments through the safety pass before any ingest.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

import discord
from discord import app_commands

from crawdad.attachments import (
    ProcessedAttachments,
    format_attachment_summary,
    process_attachments,
)
from crawdad.config import CAPTURE_ADMITTED_TIERS, DEFAULT_CHANNEL_TIER
from crawdad.consent import (
    PendingBatch,
    PendingBatchStore,
    PendingFile,
    build_pending_batch,
    classify_followup_message,
    format_type_question,
)
from crawdad.discord_text import (
    _MCP_UNAVAILABLE_REPLY,
    _truncate_for_discord,
)
from crawdad.history import ConversationHistory
from crawdad.intents import CEILING_RANK, PrivacyTierCeiling
from crawdad.loop import run_one_turn
from crawdad.mcp_client import MCPUnavailableError
from crawdad.slash_commands import register as register_slash_commands

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from crawdad.attachments import _AttachmentLike
    from crawdad.capture import MessageCapture
    from crawdad.composer import SonnetComposer
    from crawdad.config import CrawDadConfig
    from crawdad.mcp_client import MCPClient
    from crawdad.router import IntentRouter
    from crawdad.skill_loader import SkillStackRegistry, VoiceSkillStack
    from crawdad.slash_commands import LoopRunner, RegisterSwitcher, WorkflowRunner
    from crawdad.state import SessionState, StateUnavailableError

_LOGGER = logging.getLogger("crawdad.bot")

_STATE_UNAVAILABLE_REPLY = (
    "I don't have a read on your vault yet. Run `creek state` in your vault, "
    "then come back and I'll know where things stand."
)
# FEAT-027: name of the MCP tool the bot invokes for the safety pass on
# Discord attachments. Sourced from
# ``creek_mcp.tools.redact.TOOL_NAME``; duplicated here so the bot has
# no Python-level dependency on creek-tools beyond the MCP contract.
_REDACT_SCAN_TOOL = "creek.redact.scan"

# #1088: the ``status`` value creek-tools returns when it *declines* to
# scan rather than scanning. Sourced from ``refusal_response()``
# (``creek-tools/creek_mcp/tier_ceiling.py:264-281``), which returns
# exactly ``{"status", "tool", "tier_ceiling", "reason"}``;
# ``creek.redact.scan`` is registered ``-> dict[str, Any]``
# (``creek-tools/creek_mcp/server.py:637``), so FastMCP JSON-serialises
# that dict and :meth:`crawdad.mcp_client.MCPSession.call_tool` hands the
# bot the JSON as a plain string. Mirrored, not imported, for the same
# reason as :data:`_REDACT_SCAN_TOOL` above.
_SCAN_REFUSED_STATUS = "refused"

_REDACT_TOOL_MISSING_REPLY = (
    "I downloaded your file(s), but I can't run the safety check from here "
    "right now. Run `creek redact --scan <saved path>` in your terminal "
    "first if you want to go ahead."
)

# FEAT-027 ships the safety-pass + staging half of the consent flow.
# FEAT-034 (issue #281) closes the loop by wiring the conversational
# "Reply `ingest`" follow-up directly through to ``creek.ingest``
# via the per-channel :class:`PendingBatchStore` threaded through this
# module. The CLI escape hatch in the prompt below is preserved for
# users who prefer the deterministic terminal path.
#
# #1054: this prompt is now sent ONLY when the redaction scan actually
# ran. When it could not, the turn closes with _SCAN_BLOCKED_REPLY
# instead, and ``PendingBatch.scanned=False`` makes the refusal stick
# at the dispatch boundary — so the bot can no longer tell the user to
# "run `creek redact --scan` before ingesting" and offer `ingest` in
# the very next message.
_INGEST_CONSENT_PROMPT = (
    "Nothing's been added to your vault yet. Reply `ingest` and I'll bring "
    "these files in, or `cancel` to leave them out. (Prefer the terminal? "
    "`creek ingest --type <type> --input <saved path>` does the same.)"
)

# #1054: the refusal for a batch whose redaction scan never ran. ONE
# constant deliberately serves TWO call sites — the close of an
# unscanned attachment turn (:func:`_handle_attachments`) and the
# refusal at the dispatch boundary
# (:func:`_dispatch_ingest_for_batch`) — so the two messages are
# literally the same string and cannot drift into contradicting each
# other the way _REDACT_TOOL_MISSING_REPLY and _INGEST_CONSENT_PROMPT
# did. The wording claims only the invariant actually enforced ("could
# not scan"); it must NOT be reworded to imply a successful scan blocks
# findings, because ``creek.redact.scan`` returns a permissive status
# even when it finds secrets. See crawdad/CLAUDE.md §5.3.
_SCAN_BLOCKED_REPLY = (
    "I couldn't run the safety check on these files, so I'm not adding "
    "them to your vault. You can check them yourself from the terminal "
    "(`creek redact --scan <saved path>`), or reply `cancel` and we'll "
    "leave them out."
)

# #1088: the scan section for a turn where ``creek.redact.scan`` answered
# with a refusal envelope instead of a report. The copy claims ONLY the
# invariant actually established — that no scan ran — and says nothing
# about whether the files are clean, because a scan that *does* run
# returns a permissive status even when it finds secrets (crawdad/CLAUDE.md
# §5.3). Swapping one false reassurance for another would miss the point
# of the fix.
#
# It also does not assert *which* refusal fired. ``status="refused"`` covers
# every refusal reason creek-tools has — the out-of-scope staging root that
# motivated #1088, but also ``input_path not found`` (redact.py:200-205) and
# the off-vault-symlink case. Naming the staging root as the definite cause
# would misdirect an operator debugging a different failure, so the fixed
# copy hedges ("most common cause") and :func:`_scan_refusal_text` appends
# creek-tools' own ``reason`` verbatim, which is authoritative for whichever
# refusal actually fired. Register matches _REDACT_TOOL_MISSING_REPLY; the
# turn still closes with the shared _SCAN_BLOCKED_REPLY.
_SCAN_REFUSED_REPLY = (
    "The safety check wouldn't run on these files, so nothing was checked. "
    "The most common cause is a staging folder outside "
    "`00-Creek-Meta/Inbound/` — look at `attachments.staging_subpath` in "
    "`crawdad.yaml`. To check the files yourself, run "
    "`creek redact --scan <saved path>` in your terminal."
)

_ALREADY_STAGED_REPLY = (
    "I already had all of these from an earlier upload — nothing new to "
    "check or bring in."
)

# FEAT-034: name of the MCP tool the consent flow dispatches when the
# user gives an affirmative reply. Mirrors the ``creek.ingest`` server
# tool registered in ``creek_mcp/server.py``.
_INGEST_TOOL = "creek.ingest"

_INGEST_TOOL_MISSING_REPLY = (
    "I've got the file(s) saved, but I can't bring them into your vault from "
    "here right now. Run `creek ingest --type <type> --input <saved path>` "
    "in your terminal to finish."
)

_BATCH_ABANDONED_REPLY = (
    "Okay, leaving those out — nothing went into your vault. The files are "
    "still where I saved them; upload again any time to start over."
)

_ALREADY_INGESTED_REPLY = (
    "Those files are already in your vault — nothing more to do. Upload "
    "something new whenever you like."
)


class _MessageLike(Protocol):
    """Structural protocol covering the bits of ``discord.Message`` we use."""

    @property
    def id(self) -> int: ...  # pragma: no cover - protocol stub

    @property
    def author(self) -> _AuthorLike: ...  # pragma: no cover - protocol stub

    @property
    def channel(self) -> _ChannelLike: ...  # pragma: no cover - protocol stub

    @property
    def content(self) -> str: ...  # pragma: no cover - protocol stub

    @property
    def attachments(
        self,
    ) -> Sequence[_AttachmentLike]: ...  # pragma: no cover - protocol stub


class _AuthorLike(Protocol):
    """Subset of ``discord.User`` / ``discord.Member`` used by the handler."""

    @property
    def id(self) -> int: ...  # pragma: no cover - protocol stub

    @property
    def bot(self) -> bool: ...  # pragma: no cover - protocol stub


class _ChannelLike(Protocol):
    """Subset of ``discord.abc.Messageable`` used by the handler.

    ``parent_id`` is deliberately absent: only ``discord.Thread`` carries
    one, so :func:`_parent_channel_id` reads it structurally rather than
    forcing every channel type (and every test fake) to declare it.
    """

    @property
    def id(self) -> int: ...  # pragma: no cover - protocol stub

    async def send(self, content: str) -> None: ...  # pragma: no cover


async def handle_message(
    message: _MessageLike,
    *,
    config: CrawDadConfig,
    session_state: SessionState | None,
    bot_user_id: int,
    router: IntentRouter | None = None,
    composer: SonnetComposer | None = None,
    mcp_client: MCPClient | None = None,
    known_tools: tuple[str, ...] = (),
    history: ConversationHistory | None = None,
    skills: VoiceSkillStack | None = None,
    skill_registry: SkillStackRegistry | None = None,
    pending_batches: PendingBatchStore | None = None,
    workflow_runner: WorkflowRunner | None = None,
) -> None:
    """Process one Discord message.

    Args:
        message: The inbound Discord (or fake) message.
        config: Runtime config — supplies the allowlist.
        session_state: Result of :func:`crawdad.state.load_session_state`,
            or ``None`` if missing.
        bot_user_id: The bot's own Discord user id (self-suppression).
        router: FEAT-014 Haiku router.
        composer: FEAT-015 Sonnet composer.
        mcp_client: Factory for opening an MCP session per message.
        known_tools: MCP tool names snapshotted at session start.
        history: Conversation transcript appended in place.
        skills: Voice-skill stack loaded at session start.
        skill_registry: FEAT-029 mutable registry. When provided it
            takes precedence over ``skills`` and routes
            ``crawdad.activate_register`` intents through to a live
            stack swap.
        pending_batches: FEAT-034 per-channel pending-batch store. When
            provided, a successful attachment turn records a batch on
            the store and the next non-attachment message in the same
            channel is inspected for a consent / abandonment token
            *before* the agent loop runs.
        workflow_runner: ADAPT-003 async callback backing
            ``crawdad.run_workflow`` intents. Threaded through to
            :func:`run_one_turn` so a free-text request to run an
            authored workflow dispatches the same walk the
            ``/crawdad workflow run`` slash command uses (#527). When
            ``None``, those intents soft-error.

    When ``router``, ``composer``, or ``mcp_client`` is ``None``, the
    handler falls back to the FEAT-013 stub reply — useful for tests
    that don't exercise the full loop.

    Session-state note (#527): the loop and composer tolerate
    ``session_state=None`` everywhere (e.g. ``_wavelength_block``,
    ``_phase_hint_for``), so a free-text turn runs even when
    ``latest.md`` is absent — matching the slash-command contract,
    which never gates on session state. The bot no longer dead-ends
    free-text on a "session unavailable" reply; ``creek state`` guidance
    is surfaced only at startup (see ``cli._safe_load_state``) and via
    :func:`render_state_unavailable_reply`.

    Gate ordering note (FEAT-027): attachments are handled *before* the
    loop so a user dropping a file during a degraded session-state
    condition still gets their file staged with a clear safety report.
    The attachment path does not need ``session_state``.
    """
    if not _passes_allowlist(message, config=config, bot_user_id=bot_user_id):
        return
    if message.attachments:
        await _handle_attachments(
            message=message,
            config=config,
            mcp_client=mcp_client,
            known_tools=known_tools,
            pending_batches=pending_batches,
        )
        return
    if await _handle_consent_followup(
        message=message,
        config=config,
        mcp_client=mcp_client,
        known_tools=known_tools,
        pending_batches=pending_batches,
    ):
        return
    if router is None or composer is None or mcp_client is None:
        await message.channel.send(_stub_reply())
        return

    outcome = await run_one_turn(
        message=message.content,
        router=router,
        composer=composer,
        mcp_client=mcp_client,
        known_tools=known_tools,
        history=history or ConversationHistory(),
        session_state=session_state,
        skills=_resolve_skills(skill_registry, skills),
        skill_registry=skill_registry,
        max_rounds=config.max_loop_rounds,
        workflow_runner=workflow_runner,
    )
    _LOGGER.info("loop outcome: %s", outcome.kind)
    await message.channel.send(_truncate_for_discord(outcome.reply))


def _passes_allowlist(
    message: _MessageLike,
    *,
    config: CrawDadConfig,
    bot_user_id: int,
) -> bool:
    """Pure (non-side-effecting) self-suppression + allowlist gate.

    Returns ``True`` when the caller should keep processing the
    message, ``False`` when the message should be silently dropped
    (per FEAT-013 §non-allowlisted callers get no response).

    Two callers share this gate: :func:`handle_message` (the command
    path) and :func:`_capture_allowed` (bot-capture, #1052), so
    "silently dropped" now means no reply *and* no capture record.
    """
    if message.author.id == bot_user_id or message.author.bot:
        return False
    return config.is_allowed(user_id=message.author.id, channel_id=message.channel.id)


def _capture_allowed(
    message: _MessageLike,
    *,
    config: CrawDadConfig,
    bot_user_id: int,
) -> bool:
    """Whether *message* may be written to the bot-capture log (#1052).

    The capture boundary is the command boundary **plus** a tier gate.
    Reusing :func:`_passes_allowlist` is the point: capture used to run
    ahead of it and so logged messages the bot would never answer —
    strangers, other bots, and channels the operator never allowlisted.
    Anything the command path refuses, capture refuses for the same
    reason.

    The extra condition is the channel's privacy tier, which the command
    path deliberately does not consult (the bot still *talks* in an
    channel declared ``all``): the record carries the channel's tier into
    the vault (#1262), so only tiers a note can be filed at, those in
    :data:`~crawdad.config.CAPTURE_ADMITTED_TIERS`, may be written.
    :func:`_channel_tier` fails closed to ``personal`` for a
    channel with no override, so an operator who never wrote a
    ``channel_privacy_tiers`` block keeps capture.

    Fail-closed contract: this returns ``True`` only when every gate
    affirmatively passes. Callers must treat a raised exception as a
    refusal — see :meth:`CrawDadClient._capture_message`, which
    evaluates this inside its ``try``.
    """
    if not _passes_allowlist(message, config=config, bot_user_id=bot_user_id):
        return False
    tier = _channel_tier(channel=message.channel, config=config)
    return tier in CAPTURE_ADMITTED_TIERS


def _empty_skills() -> VoiceSkillStack:
    """Return an empty :class:`VoiceSkillStack` for callers that opt out."""
    from crawdad.skill_loader import VoiceSkillStack

    return VoiceSkillStack(skills=())


@dataclass(frozen=True, slots=True)
class _ScanOutcome:
    """What :func:`_run_safety_scan` did, and what to tell the user (#1054).

    Attributes:
        scanned: ``True`` only when ``creek.redact.scan`` actually
            executed and returned a report rather than a refusal
            envelope (#1088). ``False`` for every failure
            mode, and it is the value recorded on
            :attr:`crawdad.consent.PendingBatch.scanned`. Deliberately
            narrow: ``True`` says the scan *ran*, not that it came back
            clean — the tool reports findings with a permissive status.
        text: Discord-safe section to show the user — the formatted scan
            report on success, a soft error otherwise.
    """

    scanned: bool
    text: str


async def _handle_attachments(
    *,
    message: _MessageLike,
    config: CrawDadConfig,
    mcp_client: MCPClient | None,
    known_tools: tuple[str, ...],
    pending_batches: PendingBatchStore | None = None,
) -> None:
    """FEAT-027 attachment processing: download → safety scan → reply.

    The handler short-circuits the regular agent loop on turns that
    carry attachments. The flow is deliberately deterministic so users
    get a predictable safety report before any ingest call is dispatched:

    1. Download every attachment to the per-channel / per-message
       staging directory under ``00-Creek-Meta/Inbound/``. Size and
       extension limits are enforced before bytes are read.
    2. If every accepted file was an idempotent re-upload (same content
       hash already on disk), say the bot already had them and stop — no
       redundant scan or ingest.
    3. Otherwise invoke ``creek.redact.scan`` on the staging directory
       via MCP. If MCP is unreachable, the tool is not advertised, there
       is no MCP client, the call raises, or creek-tools answers with a
       ``status="refused"`` envelope because the staging root is outside
       its canonical scope (#1088), the returned
       :class:`_ScanOutcome` carries ``scanned=False`` and a soft error.
    4. Record the staged batch on the per-channel
       :class:`PendingBatchStore` (FEAT-034) **including** that
       ``scanned`` flag, so a follow-up ``ingest`` / ``yes`` /
       ``proceed`` message dispatches ``creek.ingest`` only for a batch
       that was actually scanned. An unscanned batch is still recorded —
       it stays inspectable and cancel-able — but
       :func:`_dispatch_ingest_for_batch` refuses it (#1054).
    5. Reply with the combined download summary and scan section, then
       close with the consent prompt when the scan ran or
       :data:`_SCAN_BLOCKED_REPLY` when it did not. The bot **never**
       auto-ingests; the user must respond explicitly, and for an
       unscanned batch even an explicit ``ingest`` is refused.
    """
    channel_id = message.channel.id
    processed = await process_attachments(
        attachments=message.attachments,
        vault_path=config.vault_path,
        channel_id=channel_id,
        message_id=message.id,
        config=config.attachments,
    )

    summary = format_attachment_summary(processed, vault_path=config.vault_path)

    if not processed.accepted:
        # Every attachment was rejected at the boundary — say so and stop.
        await message.channel.send(_truncate_for_discord(summary))
        return

    if processed.all_already_present:
        await message.channel.send(
            _truncate_for_discord(f"{summary}\n\n{_ALREADY_STAGED_REPLY}")
        )
        return

    outcome = await _run_safety_scan(
        processed=processed,
        config=config,
        mcp_client=mcp_client,
        known_tools=known_tools,
        channel=message.channel,
    )

    # Hold the per-channel consent lock during the record so a racing
    # ``ingest`` follow-up cannot observe a half-built batch. The lock
    # is uncontended unless the consent flow is mid-dispatch — see the
    # ``PendingBatchStore.lock_for`` docstring for the TOCTOU rationale.
    if pending_batches is not None:
        async with pending_batches.lock_for(channel_id):
            _record_pending_batch(
                pending_batches=pending_batches,
                processed=processed,
                channel=message.channel,
                config=config,
                scanned=outcome.scanned,
            )

    # Send the summary + scan section first (may be truncated for long
    # scan bodies) and then the closing message as a separate message.
    # The closing string is short and well under the Discord cap; sending
    # it on its own guarantees the "Nothing's been added to your vault yet"
    # trust
    # signal — or, for an unscanned batch, the refusal — can never be
    # silently dropped by truncation of the scan section, even for a
    # multi-file batch with many findings.
    body = "\n\n".join((summary, outcome.text))
    await message.channel.send(_truncate_for_discord(body))
    await message.channel.send(
        _INGEST_CONSENT_PROMPT if outcome.scanned else _SCAN_BLOCKED_REPLY
    )


def _record_pending_batch(
    *,
    pending_batches: PendingBatchStore | None,
    processed: ProcessedAttachments,
    channel: _ChannelLike,
    config: CrawDadConfig,
    scanned: bool,
) -> None:
    """Record *processed* on the pending-batch store, superseding prior state.

    Skipped (no-op) when the store wasn't wired (test paths that don't
    exercise the consent flow) or when no files landed on disk.

    Args:
        pending_batches: Store to record on; ``None`` is a no-op.
        processed: Result of the attachment download/staging pass.
        channel: Discord channel the batch belongs to. Passed whole
            rather than as a bare id so :func:`_channel_tier` can see a
            thread's parent (#1265); the batch is still keyed on
            ``channel.id``, which is the thread's own id.
        config: Bot config, consulted for the channel's tier ceiling.
        scanned: :attr:`_ScanOutcome.scanned` from this turn's safety
            pass, persisted on the batch so the dispatch boundary can
            refuse a batch that was never scanned (#1054).
    """
    if pending_batches is None or not processed.accepted:
        return
    files = tuple(
        PendingFile(
            filename=a.filename,
            original_filename=a.original_filename,
            staged_path=a.staged_path,
            content_hash=a.content_hash,
            inferred_type=a.inferred_type,
        )
        for a in processed.accepted
    )
    batch = build_pending_batch(
        channel_id=channel.id,
        staging_dir=processed.staging_dir,
        accepted_files=files,
        privacy_tier_ceiling=_channel_tier(channel=channel, config=config),
        now=pending_batches.now(),
        scanned=scanned,
    )
    pending_batches.record(batch)


async def _handle_consent_followup(
    *,
    message: _MessageLike,
    config: CrawDadConfig,
    mcp_client: MCPClient | None,
    known_tools: tuple[str, ...],
    pending_batches: PendingBatchStore | None,
) -> bool:
    """Try to handle *message* as a follow-up to a pending consent batch.

    Returns ``True`` when the message was consumed by the consent flow
    (a reply was sent and the regular agent loop should be skipped) and
    ``False`` when the caller should continue with normal processing.

    Concurrency note: the entire read-classify-dispatch cycle runs
    under the per-channel lock from :meth:`PendingBatchStore.lock_for`
    so two rapid ``ingest`` messages on the same channel can't both
    observe ``awaiting_consent`` and double-fire ``creek.ingest`` for
    the same batch (PR #308 review HIGH).

    Trust boundary: the batch is keyed by ``channel.id``, not by user
    id, so any user the operator has allowlisted into a channel can
    consent to that channel's pending batch. For the documented
    personal-use deployment target this is acceptable — see FEAT-013
    §5.1; broaden the consent key before adding multi-user channels.
    """
    if pending_batches is None:
        return False
    async with pending_batches.lock_for(message.channel.id):
        batch = pending_batches.get(message.channel.id)
        if batch is None:
            return False

        kind, payload = classify_followup_message(
            message.content,
            consent_tokens=config.consent.consent_tokens,
            abandon_tokens=config.consent.abandon_tokens,
        )
        if kind == "none":
            return False
        if kind == "abandon":
            pending_batches.clear(message.channel.id)
            await message.channel.send(_BATCH_ABANDONED_REPLY)
            return True
        if kind == "type":
            return await _apply_disambiguation_reply(
                batch=batch,
                ingest_type=payload or "",
                message=message,
                mcp_client=mcp_client,
                known_tools=known_tools,
                pending_batches=pending_batches,
                config=config,
            )
        # kind == "consent"
        return await _apply_consent_reply(
            batch=batch,
            message=message,
            mcp_client=mcp_client,
            known_tools=known_tools,
            pending_batches=pending_batches,
            config=config,
        )


async def _apply_consent_reply(
    *,
    batch: PendingBatch,
    message: _MessageLike,
    mcp_client: MCPClient | None,
    known_tools: tuple[str, ...],
    pending_batches: PendingBatchStore,
    config: CrawDadConfig,
) -> bool:
    """Handle a ``consent``-kind follow-up against *batch*.

    Branches on batch state:

    * ``"ingested"``: re-consent is a clear no-op.
    * unresolved types: transition to ``"awaiting_type"`` and ask
      which type to apply to the unresolved subset.
    * everything resolved: hand off to
      :func:`_dispatch_ingest_for_batch`, which refuses the batch
      outright if its redaction scan never ran (#1054).

    Note the ordering: an unscanned batch with an unresolved file type
    still gets the type question on this turn and the refusal on the
    next. One wasted turn, zero ``creek.ingest`` calls — the gate lives
    at the shared callee so it cannot be bypassed by either route.
    """
    if batch.state == "ingested":
        await message.channel.send(_ALREADY_INGESTED_REPLY)
        return True
    if batch.needs_type_disambiguation:
        updated = batch.with_state("awaiting_type")
        pending_batches.record(updated)
        await message.channel.send(format_type_question(updated))
        return True
    await _dispatch_ingest_for_batch(
        batch=batch,
        message=message,
        mcp_client=mcp_client,
        known_tools=known_tools,
        pending_batches=pending_batches,
        config=config,
    )
    return True


async def _apply_disambiguation_reply(
    *,
    batch: PendingBatch,
    ingest_type: str,
    message: _MessageLike,
    mcp_client: MCPClient | None,
    known_tools: tuple[str, ...],
    pending_batches: PendingBatchStore,
    config: CrawDadConfig,
) -> bool:
    """Handle a ``type``-kind follow-up against *batch*.

    Only acts when the batch is in the ``"awaiting_type"`` state — a
    type word landing while the batch is still ``"awaiting_consent"``
    or already ``"ingested"`` falls through to the regular agent loop
    so the user is never trapped inside the consent state machine.

    ``with_resolved_types`` is a :func:`dataclasses.replace` copy, so
    :attr:`PendingBatch.scanned` survives disambiguation unchanged and
    this route cannot launder an unscanned batch past the gate in
    :func:`_dispatch_ingest_for_batch` (#1054).
    """
    if batch.state != "awaiting_type":
        return False
    resolved = batch.with_resolved_types(ingest_type)
    pending_batches.record(resolved)
    await _dispatch_ingest_for_batch(
        batch=resolved,
        message=message,
        mcp_client=mcp_client,
        known_tools=known_tools,
        pending_batches=pending_batches,
        config=config,
    )
    return True


async def _dispatch_ingest_for_batch(
    *,
    batch: PendingBatch,
    message: _MessageLike,
    mcp_client: MCPClient | None,
    known_tools: tuple[str, ...],
    pending_batches: PendingBatchStore,
    config: CrawDadConfig,
) -> None:
    """Refuse unscanned batches; otherwise invoke ``creek.ingest`` and reply.

    **The redaction-scan gate lives here** (#1054). A batch whose
    ``creek.redact.scan`` never ran (:attr:`PendingBatch.scanned` is
    ``False``) is refused before any tool call. This function is the
    single convergence point of the consent flow — both
    :func:`_apply_consent_reply` and :func:`_apply_disambiguation_reply`
    reach ingest through it — so guarding the callee rather than the two
    callers closes the ``ingest`` route, the
    ``ingest`` → type-question → type-word route, and any future third
    caller with one branch that cannot drift out of sync. The gate
    enforces "the scan could not run", **not** "the scan found nothing";
    see crawdad/CLAUDE.md §5.3.

    Otherwise the batch is mutated in the store to track ingested hashes
    (so a follow-up consent in the same channel reports "already
    ingested") and to transition state to ``"ingested"`` only once every
    file in the batch has landed. A partial failure (mid-batch
    :class:`MCPUnavailableError`) leaves the batch in
    ``"awaiting_consent"`` so the user can retry; the already-landed
    files are then skipped on the retry via their content hashes.
    """
    if not batch.scanned:
        await message.channel.send(_SCAN_BLOCKED_REPLY)
        return
    if mcp_client is None or _INGEST_TOOL not in known_tools:
        await message.channel.send(_INGEST_TOOL_MISSING_REPLY)
        return
    groups = batch.resolved_groups()
    reply, ingested = await _run_ingest_dispatch(
        batch=batch,
        groups=groups,
        mcp_client=mcp_client,
        config=config,
    )
    if ingested:
        updated = batch.with_ingested(ingested)
        # Only mark the batch ingested when every file landed — a partial
        # failure (mid-batch MCPUnavailableError) keeps the batch in
        # ``awaiting_consent`` so the user can retry; the already-landed
        # files are skipped on the retry via their content hashes.
        if updated.all_ingested:
            updated = updated.with_state("ingested")
        pending_batches.record(updated)
    await message.channel.send(_truncate_for_discord(reply))


async def _run_ingest_dispatch(
    *,
    batch: PendingBatch,
    groups: tuple[tuple[str, tuple[PendingFile, ...]], ...],
    mcp_client: MCPClient,
    config: CrawDadConfig,
) -> tuple[str, frozenset[str]]:
    """Open one MCP session and call ``creek.ingest`` per file.

    Returns the user-facing reply text and the set of content hashes
    that landed successfully. A mid-batch
    :class:`MCPUnavailableError` short-circuits remaining files and
    surfaces the documented soft error. Any other unexpected exception
    (timeout, protocol error, malformed JSON, …) is also caught and
    surfaced as the same soft error rather than left to bubble up into
    the Discord ``on_message`` handler, where it would log a stack
    trace and leave the user staring at silence.
    """
    lines: list[str] = ["**Ingest results**"]
    ingested: set[str] = set()
    try:
        async with mcp_client.connect() as session:
            for ingest_type, files in groups:
                for file in files:
                    if file.content_hash in batch.ingested_hashes:
                        lines.append(
                            f"- `{file.filename}` ({ingest_type}): already ingested"
                        )
                        continue
                    rel_path = _relative_to_vault(file.staged_path, config=config)
                    body = await session.call_tool(
                        _INGEST_TOOL,
                        {
                            "source_type": ingest_type,
                            "input_path": str(rel_path),
                            "privacy_tier_ceiling": batch.privacy_tier_ceiling,
                        },
                    )
                    ingested.add(file.content_hash)
                    lines.append(f"- `{file.filename}` ({ingest_type}): {body}")
    except MCPUnavailableError as exc:
        _LOGGER.warning("creek.ingest failed: %s", exc)
        return _MCP_UNAVAILABLE_REPLY, frozenset(ingested)
    except Exception:
        # Match the safety-pass handler in ``_run_safety_scan``: log the
        # full traceback for the operator, but surface a soft error to
        # the user. Without this the exception would propagate out of
        # ``handle_message`` and the user would be left in silence.
        _LOGGER.exception("unexpected error during creek.ingest call")
        return _MCP_UNAVAILABLE_REPLY, frozenset(ingested)
    return "\n".join(lines), frozenset(ingested)


def _relative_to_vault(path: Path, *, config: CrawDadConfig) -> Path:
    """Render *path* relative to the vault when possible, else verbatim."""
    try:
        return path.relative_to(config.vault_path)
    except ValueError:
        return path


async def _run_safety_scan(
    *,
    processed: ProcessedAttachments,
    config: CrawDadConfig,
    mcp_client: MCPClient | None,
    known_tools: tuple[str, ...],
    channel: _ChannelLike,
) -> _ScanOutcome:
    """Invoke ``creek.redact.scan`` on the staging dir; report what happened.

    Returns an :class:`_ScanOutcome` rather than a bare string so the
    caller can branch on whether the scan *ran* without string-sniffing
    the reply text. That distinction matters: the soft-error strings are
    shared with the ingest path (:func:`_run_ingest_dispatch`) and the
    state path (:func:`render_mcp_unavailable_reply`), so comparing
    against them would be a latent bug.

    All five ways the scan can fail to run — no MCP client, the tool
    unadvertised, :class:`MCPUnavailableError`, any other unexpected
    exception, and (#1088) a call that returns creek-tools' refusal
    envelope instead of a report — return ``scanned=False`` with a
    Discord-safe soft error. The bot never raises out of an attachment
    turn and never goes silent; it just refuses to ingest afterwards
    (#1054).
    """
    if mcp_client is None or _REDACT_SCAN_TOOL not in known_tools:
        return _ScanOutcome(scanned=False, text=_REDACT_TOOL_MISSING_REPLY)

    try:
        rel_staging = processed.staging_dir.relative_to(config.vault_path)
    except ValueError:
        rel_staging = processed.staging_dir

    try:
        async with mcp_client.connect() as session:
            body = await session.call_tool(
                _REDACT_SCAN_TOOL,
                {
                    "input_path": str(rel_staging),
                    "privacy_tier_ceiling": _channel_tier(
                        channel=channel, config=config
                    ),
                },
            )
    except MCPUnavailableError as exc:
        _LOGGER.warning("creek.redact.scan failed: %s", exc)
        return _ScanOutcome(scanned=False, text=_MCP_UNAVAILABLE_REPLY)
    except Exception:
        # Any other failure (timeout, protocol error, bad JSON, etc.)
        # must not bubble up — the bot would go silent on the user's
        # attachment turn. Log a full traceback for the operator and
        # surface the same soft error.
        _LOGGER.exception("unexpected error during creek.redact.scan call")
        return _ScanOutcome(scanned=False, text=_MCP_UNAVAILABLE_REPLY)

    parsed = _parse_scan_body(body)
    refusal = _scan_refusal_text(parsed)
    if refusal is not None:
        # A refusal is a scan that was *declined*, not one that came back
        # clean: the tool never read a byte, so the batch is unscanned.
        _LOGGER.warning("creek.redact.scan refused the scan target: %s", body)
        return _ScanOutcome(scanned=False, text=refusal)

    return _ScanOutcome(
        scanned=True, text=_format_scan_section(body=body, parsed=parsed)
    )


def _parse_scan_body(body: str) -> dict[str, Any] | None:
    """Parse an MCP scan response into a JSON object, or ``None``.

    Both readers of the body — the ``status="refused"`` check in
    :func:`_run_safety_scan` and the ``report_markdown`` extraction in
    :func:`_format_scan_section` — need the same parse, so it happens
    exactly once here instead of twice behind two ``try``/``except``
    blocks that could drift apart.

    ``None`` means "nothing structured to read": plain text, malformed
    JSON, and a well-formed JSON *array* or scalar all land there, and
    every caller falls back to today's behaviour for them. That
    fail-open default is deliberate — it keeps the #1088 change able only
    to *remove* admissions, never to newly refuse a turn that works now.
    """
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        return parsed
    return None


def _scan_refusal_text(parsed: dict[str, Any] | None) -> str | None:
    """Return the reply for a scan refusal, or ``None`` if not one (#1088).

    Keyed on ``status`` being exactly :data:`_SCAN_REFUSED_STATUS`. Widening
    that to "carries a status" or "is a JSON object" would refuse every
    attachment turn and brick the feature, so the match stays exact.

    Detection and rendering live together so there is exactly one place
    that decides a body is a refusal — a separate predicate could drift
    out of step with the copy that explains it.

    creek-tools' own ``reason`` is appended verbatim when present.
    :data:`_SCAN_REFUSED_REPLY` can only hedge about *why* the scan was
    declined, because ``status="refused"`` covers several reasons; the
    echoed ``reason`` is authoritative for the one that actually fired.
    It discloses nothing new — an out-of-scope reason is a fixed string,
    and a "not found" reason names a staging path the download summary
    already showed the user in the same turn.
    """
    if parsed is None:
        return None
    # Annotated ``object`` rather than the value's ``Any``: the comparison
    # then resolves through ``object.__eq__`` and is statically a ``bool``.
    status: object = parsed.get("status")
    if status != _SCAN_REFUSED_STATUS:
        return None
    reason = parsed.get("reason")
    if isinstance(reason, str) and reason.strip():
        return f"{_SCAN_REFUSED_REPLY}\n\ncreek-tools said: {reason.strip()}"
    return _SCAN_REFUSED_REPLY


def _format_scan_section(*, body: str, parsed: dict[str, Any] | None) -> str:
    """Wrap the MCP scan tool's response into a Discord-safe section.

    The MCP transport already concatenates the tool's text content into
    a single string; ``creek.redact.scan`` puts a Markdown summary in
    that text. When *parsed* (from :func:`_parse_scan_body`) carries a
    ``report_markdown`` field — e.g. because a future tool revision
    returns structured content directly — render that so users do not
    see a JSON blob; otherwise fall back to *body* verbatim in a fence.
    """
    if parsed is not None and isinstance(parsed.get("report_markdown"), str):
        return f"**Safety scan**\n\n{parsed['report_markdown']}"
    return f"**Safety scan**\n```\n{body}\n```"


def _parent_channel_id(channel: _ChannelLike) -> int | None:
    """Return *channel*'s parent channel id, or ``None`` when it has none.

    ``discord.Thread`` is the only channel type that carries a
    ``parent_id``; every other ``discord.abc.Messageable`` the bot sees
    is its own top-level channel. Read structurally rather than via
    ``isinstance(channel, discord.Thread)`` so the handler stays
    drivable with the plain fakes the test suite uses — the same reason
    :class:`_ChannelLike` is a Protocol.

    Fails closed: anything that is not an ``int`` (missing attribute,
    ``None`` on a partially-hydrated thread) yields ``None``, which
    :func:`_channel_tier` reads as "no parent tier to inherit" and so
    never widens the ceiling.
    """
    parent_id = getattr(channel, "parent_id", None)
    if isinstance(parent_id, int) and not isinstance(parent_id, bool):
        return parent_id
    return None


def _channel_tier(*, channel: _ChannelLike, config: CrawDadConfig) -> str:
    """Return the privacy tier ceiling governing *channel*.

    Looks up :attr:`AttachmentConfig.channel_privacy_tiers` for the
    channel's own id **and**, when *channel* is a thread, its parent
    channel's id (#1265). ``message.channel.id`` inside a thread is the
    *thread's* id, so keying on it alone silently dropped a ceiling the
    operator had declared on the parent — a de-escalation of an explicit
    operator declaration.

    Of the tiers found, the most restrictive wins, ranked by
    :data:`~crawdad.intents.CEILING_RANK` — the codebase's single tier
    ordering table, reused here rather than copied so no second ordering
    can drift from it. "Most restrictive" is the *highest*-ranked tier
    (``open`` < ``personal`` < ``intimate`` < ``all``), because a
    channel tier declares how sensitive that channel's material is: a
    higher tier means the operator asked for *more* protection, and the
    resolved value only ever moves up. The three call sites read that
    monotonically:

    * :func:`_capture_allowed` admits only
      :data:`~crawdad.config.CAPTURE_ADMITTED_TIERS`, which is every rank
      but the highest, and :meth:`CrawDadClient._capture_message` writes the
      tier on the record (#1262) — so raising the tier files the note as more
      private or refuses the capture, never the reverse.
    * :func:`_record_pending_batch` stamps the value on the staged
      batch, so a raised tier marks the ingested material as more
      private downstream (``privacy_tier`` is a one-way ratchet).
    * :func:`_run_safety_scan` passes it as the scan's ceiling, so a
      raised tier lets the scan see the parent channel's declared
      sensitivity instead of assuming the ``personal`` default — the
      point of the fix.

    So the rule is a ratchet in both directions it can move: a thread
    may tighten itself inside an ``open`` parent, and an ``intimate``
    parent still binds a thread that declares itself ``open``.

    Falls back to :data:`~crawdad.config.DEFAULT_CHANNEL_TIER`
    (``personal``) only when *neither* id is declared — ingest writes
    default to personal per FEAT-011, so a missing entry never silently
    relaxes the ceiling. An undeclared parent contributes nothing rather
    than contributing the default, so a channel the operator explicitly
    declared ``open`` keeps resolving to ``open``.
    """
    tiers = config.attachments.channel_privacy_tiers
    parent_id = _parent_channel_id(channel)
    candidate_ids = (channel.id,) if parent_id is None else (channel.id, parent_id)
    declared = [tiers[cid] for cid in candidate_ids if cid in tiers]
    if not declared:
        return DEFAULT_CHANNEL_TIER
    return max(declared, key=lambda tier: CEILING_RANK[PrivacyTierCeiling(tier)])


def _resolve_skills(
    registry: SkillStackRegistry | None, fallback: VoiceSkillStack | None
) -> VoiceSkillStack:
    """Return the active skill stack, preferring the registry when wired.

    Extracted out of :func:`handle_message` so the message-handling
    branch stays under the project's cyclomatic-complexity cap.
    """
    if registry is not None:
        return registry.stack
    return fallback or _empty_skills()


def render_state_unavailable_reply(error: StateUnavailableError) -> str:
    """Map :class:`StateUnavailableError` to the user-facing message."""
    _LOGGER.info("state unavailable: %s", error)
    return _STATE_UNAVAILABLE_REPLY


def render_mcp_unavailable_reply(error: MCPUnavailableError) -> str:
    """Map :class:`MCPUnavailableError` to the user-facing message."""
    _LOGGER.warning("MCP unavailable: %s", error)
    return _MCP_UNAVAILABLE_REPLY


def _stub_reply() -> str:
    """Fallback used when the loop components aren't wired (test-only path)."""
    return (
        "I'm here, but your vault's tools didn't show up when I started, so I "
        "can't do much yet. Check that `creek-tools-mcp` is installed where "
        "`crawdad.yaml` points (`mcp_server_command`), then restart me."
    )


class CrawDadClient(discord.Client):
    """``discord.Client`` subclass that delegates to :func:`handle_message`."""

    def __init__(
        self,
        *,
        config: CrawDadConfig,
        session_state: SessionState | None,
        router: IntentRouter | None = None,
        composer: SonnetComposer | None = None,
        mcp_client: MCPClient | None = None,
        known_tools: tuple[str, ...] = (),
        history: ConversationHistory | None = None,
        skills: VoiceSkillStack | None = None,
        skill_registry: SkillStackRegistry | None = None,
        loop_runner: LoopRunner | None = None,
        register_switcher: RegisterSwitcher | None = None,
        pending_batches: PendingBatchStore | None = None,
        workflow_lister: Callable[[], list[str]] | None = None,
        workflow_runner: WorkflowRunner | None = None,
        message_capture: MessageCapture | None = None,
        intents: discord.Intents | None = None,
    ) -> None:
        """Store config + agent-loop components; init the parent ``Client``.

        ``loop_runner`` (FEAT-016) is the closure the slash command
        callbacks invoke to enter the FEAT-015 loop with a pre-baked
        user message. When ``None``, slash commands are not registered.

        ``skill_registry`` and ``register_switcher`` (FEAT-029) thread
        the mutable voice-register state through the free-text handler
        and the ``/crawdad register`` slash command respectively, so
        register switches survive across turns within the bot's
        lifetime.

        ``pending_batches`` (FEAT-034) is the per-channel pending-batch
        store the consent flow reads on every non-attachment turn and
        writes on every successful attachment turn. When ``None``, the
        consent flow is disabled and the user must fall back to the
        ``creek ingest`` CLI path.

        ``workflow_lister`` and ``workflow_runner`` (ADAPT-003) are the
        closures the ``/crawdad workflow`` command invokes for its
        ``list`` and ``run`` subactions. Both default to ``None`` —
        sessions without an MCP tool surface still register the
        command but the handler soft-errors instead of crashing.
        ``workflow_runner`` is additionally forwarded to the free-text
        :func:`handle_message` path (#527) so a router-emitted
        ``crawdad.run_workflow`` intent on a natural-language turn
        dispatches the same walk as the slash command.
        """
        super().__init__(intents=intents or self._default_intents())
        self._config = config
        self._session_state = session_state
        self._router = router
        self._composer = composer
        self._mcp_client = mcp_client
        self._known_tools = known_tools
        self._history = history
        self._skills = skills
        self._skill_registry = skill_registry
        self._loop_runner = loop_runner
        self._pending_batches = pending_batches
        self._workflow_runner = workflow_runner
        self._message_capture = message_capture
        self.tree = app_commands.CommandTree(self)
        if loop_runner is not None:
            # discord.py's ``CommandTree.command`` signature is wider than
            # the ``_TreeLike`` Protocol the registration function uses,
            # so cast to Any at the boundary. Verified by the structural
            # ``test_register_wires_every_command_onto_tree`` test.
            register_slash_commands(
                cast("Any", self.tree),
                config=config,
                loop_runner=loop_runner,
                register_switcher=register_switcher,
                workflow_lister=workflow_lister,
                workflow_runner=workflow_runner,
            )

    @staticmethod
    def _default_intents() -> discord.Intents:
        """Return the minimum intents the v1.0 bot needs."""
        intents = discord.Intents.default()
        intents.message_content = True
        return intents

    async def setup_hook(self) -> None:
        """Sync slash commands with Discord once the client is ready.

        ``setup_hook`` runs after login but before the gateway is
        ready, which is the documented home for ``CommandTree.sync()``.
        Skipped when the loop runner wasn't provided (test wiring).
        """
        if self._loop_runner is not None:
            await self.tree.sync()
            _LOGGER.info("synced /crawdad slash commands with Discord")

    async def on_ready(self) -> None:
        """Log connection details. Real session-start work happens in CLI."""
        _LOGGER.info("crawdad connected as %s", self.user)

    async def on_message(self, message: discord.Message) -> None:
        """Capture the message (best-effort), then forward to :func:`handle_message`."""
        if self.user is None:
            _LOGGER.debug("on_message before client ready; dropping event")
            return
        await self._capture_message(message, bot_user_id=self.user.id)
        await handle_message(
            cast("_MessageLike", message),
            config=self._config,
            session_state=self._session_state,
            bot_user_id=self.user.id,
            router=self._router,
            composer=self._composer,
            mcp_client=self._mcp_client,
            known_tools=self._known_tools,
            history=self._history,
            skills=self._skills,
            skill_registry=self._skill_registry,
            pending_batches=self._pending_batches,
            workflow_runner=self._workflow_runner,
        )

    async def _capture_message(
        self, message: discord.Message, *, bot_user_id: int
    ) -> None:
        """Append the message to the bot-capture log, never disturbing commands.

        No-op when capture is disabled, and no-op unless :func:`_capture_allowed`
        admits the message — capture answers to the command path's own gate
        (self-suppression, the ``author.bot`` filter, both allowlists) plus the
        channel-tier gate, so it can no longer log what the bot would refuse to
        answer (#1052). The tier that was gated on is written on the record, so
        the note is filed as private as the operator declared (#1262).

        The gate is evaluated *inside* the ``try`` on purpose: a gate that raises
        (a malformed message, a Discord object that errors on attribute access)
        must fail closed to "not captured" and still leave the command path
        running. A capture write failure is likewise logged and swallowed —
        capture is best-effort and must never break the command path (#687).
        """
        if self._message_capture is None:
            return
        try:
            seen = cast("_MessageLike", message)
            if not _capture_allowed(seen, config=self._config, bot_user_id=bot_user_id):
                return
            await self._message_capture.on_message(
                message,
                privacy_tier=_channel_tier(channel=seen.channel, config=self._config),
            )
        except Exception:
            # Best-effort capture: any failure (bad message shape, disk error,
            # or a gate that raised) is logged and swallowed so it can never
            # break the command path — and a raising gate never admits.
            _LOGGER.exception("bot-capture failed; continuing command path")
