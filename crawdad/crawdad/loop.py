"""Bounded-round agent loop (FEAT-015, FEAT-036).

Orchestrates the FEAT-014 router + dispatcher around the FEAT-015
Sonnet composer. The loop's contract:

::

    user message
       │
       ▼  ── ROUND N ──┐
    router.extract_intents
       │
       ├─ intents=[] ─► composer.compose ─► reply
       │
       └─ intents non-empty
              │
              ▼
          open MCP session
              │
              ▼
          dispatcher.dispatch(intents)  →  aggregate ToolResults
              │                            + record the ``tool`` turn
              │
              ├─ compose=True ─► composer.compose ─► reply
              │
              └─ compose=False ─► ROUND N+1 ──┘
       (loop until ``max_rounds`` rounds; the next attempt is refused)

``compose`` is read *after* the dispatch, not before it: the router is
prompted to emit its intents and set ``compose: true`` in the same
response once it has everything it needs, so a bundled round must run
the tools it asked for and then compose within that same round (#915).
Only an *empty* intent list short-circuits straight to the composer.

The cap defaults to :data:`MAX_LOOP_ROUNDS` (5) and can be raised or
lowered per deployment via the ``max_loop_rounds`` key in
``crawdad.yaml`` (FEAT-036, bounded ``[1, 50]``). The cap is reached
only when the router keeps returning intents with ``compose=false``.

Side-effects: the loop appends ``user`` and ``assistant`` turns to the
shared :class:`ConversationHistory` (the source the next router pass
consumes). On a cap-exhaustion refusal the history is cleared per
FEAT-015 §pre-decided choice §27.

Paradox routing (§31): if any tool result reports a paradox, by its own count
and never by its words (#1043: :func:`crawdad.composer.reports_paradox`), AND
the advertised tool set includes ``creek.save``, the loop injects a
``creek.save`` call (target=paradox) so the surfaced contradiction is
routed to ``10-Liminal/Paradoxes/`` before the composer sees it. The note's
body is the text of the results that reported the paradox, and it is filed at
the highest tier any result in the turn was read at (#1493). When
``creek.save`` is not advertised (FEAT-011 not yet merged, etc.) the
loop still composes — the composer's prompt carries the paradox-name-
no-resolution rule independently.

Each tool-call round opens a fresh MCP session (per the FEAT-013
per-message lifecycle). A long-lived session is FEAT-016 territory.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from crawdad.composer import ComposerFailureError, reports_paradox
from crawdad.config import MAX_LOOP_ROUNDS
from crawdad.discord_text import _MCP_UNAVAILABLE_REPLY
from crawdad.dispatcher import (
    IntentDispatcher,
    ToolResult,
    UnknownIntentError,
)
from crawdad.intents import (
    CEILING_RANK,
    Intent,
    PrivacyTierCeiling,
    RouterResponse,
)
from crawdad.mcp_client import MCPUnavailableError
from crawdad.router import RouterParseError

if TYPE_CHECKING:
    from collections.abc import Callable

    from crawdad.composer import SonnetComposer
    from crawdad.dispatcher import WorkflowDispatchRunner
    from crawdad.history import ConversationHistory
    from crawdad.mcp_client import MCPClient
    from crawdad.router import IntentRouter
    from crawdad.skill_loader import SkillStackRegistry, VoiceSkillStack
    from crawdad.state import SessionState

_LOGGER = logging.getLogger("crawdad.loop")

_TOO_DEEP_REPLY = (
    "I went too deep on this — let's back up. Can you reframe what you're looking for?"
)
_ROUTER_PARSE_REPLY = "I lost the thread on that one — can you rephrase your question?"
_UNKNOWN_INTENT_REPLY = (
    "I reached for a tool I don't actually have. Try asking a different way — "
    "if this keeps happening, your creek-tools install may be missing a tool "
    "I expect."
)
_COMPOSER_FAILURE_REPLY = (
    "I'm having trouble composing right now — try again in a moment."
)

_SAVE_TOOL_NAME = "creek.save"

_PARADOX_NOTE_TITLE = "Paradox surfaced in conversation"
"""Title of an auto-filed paradox note: fixed wording, so it quotes nothing.

A note's title is also its filename, and ``creek.save`` writes a supplied title
verbatim at every tier, so a title drawn from the tool results would publish
them past the tier the note is filed at.
"""


OutcomeKind = Literal[
    "composed",
    "too_deep",
    "router_parse_error",
    "unknown_intent",
    "mcp_unavailable",
    "composer_failure",
]


class LoopOutcome(BaseModel):
    """The user-facing result of one loop run.

    The bot handler reads ``reply`` and posts it to Discord. ``kind``
    is logged so operators can tell apart "the loop worked" from "the
    loop fell back to a soft error message".
    """

    model_config = ConfigDict(frozen=True)

    kind: OutcomeKind
    reply: str


class AgentLoop:
    """Run-once orchestrator for the router/dispatch/compose pipeline."""

    def __init__(
        self,
        *,
        router: IntentRouter,
        composer: SonnetComposer,
        mcp_client: MCPClient,
        known_tools: tuple[str, ...],
        history: ConversationHistory,
        session_state: SessionState | None,
        skills: VoiceSkillStack,
        skill_registry: SkillStackRegistry | None = None,
        max_rounds: int = MAX_LOOP_ROUNDS,
        workflow_runner: WorkflowDispatchRunner | None = None,
    ) -> None:
        """Cache injected components for the per-turn :meth:`run` call.

        ``skill_registry`` (FEAT-029) is the mutable holder backing
        ``crawdad.activate_register`` intents. When supplied, the loop
        reads the current stack from the registry on each compose and
        hands its ``activate_register`` method to the dispatcher so
        register switches persist across turns. Without it the loop
        falls back to the static ``skills`` argument.

        ``workflow_runner`` (ADAPT-003) is the async callback backing
        ``crawdad.run_workflow`` intents. When supplied, the loop hands
        it to the dispatcher so natural-language phrasing can drive an
        authored workflow walk. Without it those intents soft-error.
        """
        self._router = router
        self._composer = composer
        self._mcp_client = mcp_client
        self._known_tools = tuple(known_tools)
        self._history = history
        self._session_state = session_state
        self._skills = skills
        self._skill_registry = skill_registry
        self._max_rounds = max_rounds
        self._workflow_runner = workflow_runner

    async def run(self, message: str) -> LoopOutcome:
        """Execute one user-turn loop end-to-end."""
        self._history.append("user", message)
        aggregated: list[ToolResult] = []

        for _round in range(self._max_rounds):
            try:
                response = await self._router.extract_intents(
                    message=message,
                    history=self._history,
                    state=self._session_state,
                )
            except RouterParseError as exc:
                _LOGGER.warning("router parse error mid-loop: %s", exc)
                return LoopOutcome(kind="router_parse_error", reply=_ROUTER_PARSE_REPLY)

            # Nothing to dispatch: go straight to the composer.
            if not response.intents:
                break

            try:
                results = await self._dispatch_round(response)
            except UnknownIntentError as exc:
                _LOGGER.warning("unknown intent mid-loop: %s", exc)
                return LoopOutcome(kind="unknown_intent", reply=_UNKNOWN_INTENT_REPLY)
            except MCPUnavailableError as exc:
                _LOGGER.warning("MCP unavailable mid-loop: %s", exc)
                return LoopOutcome(kind="mcp_unavailable", reply=_MCP_UNAVAILABLE_REPLY)
            aggregated.extend(results)
            self._record_tool_round(results)

            # Intents bundled with compose=true (#915): the tools above
            # have now run, so this round composes rather than costing an
            # extra router pass. Recording the round above keeps history
            # identical to the two-round path — the break below guarantees
            # no second router pass, so there is no duplicate turn.
            if response.compose:
                break
        else:
            # Exhausted max_rounds without the router setting compose=true.
            _LOGGER.warning(
                "agent loop exceeded %d rounds without compose=true; "
                "resetting session history",
                self._max_rounds,
            )
            self._history.clear()
            return LoopOutcome(kind="too_deep", reply=_TOO_DEEP_REPLY)

        try:
            aggregated = await self._maybe_route_paradox(aggregated)
        except MCPUnavailableError as exc:
            _LOGGER.warning("MCP unavailable during paradox save: %s", exc)
            return LoopOutcome(kind="mcp_unavailable", reply=_MCP_UNAVAILABLE_REPLY)

        try:
            reply = await self._composer.compose(
                user_message=message,
                tool_results=aggregated,
                history=self._history,
                state=self._session_state,
                skills=self._current_skills(),
            )
        except ComposerFailureError as exc:
            _LOGGER.warning("composer failed: %s", exc)
            return LoopOutcome(kind="composer_failure", reply=_COMPOSER_FAILURE_REPLY)

        self._history.append("assistant", reply)
        return LoopOutcome(kind="composed", reply=reply)

    async def _dispatch_round(self, response: RouterResponse) -> list[ToolResult]:
        """Open one MCP session, dispatch this round's intents, return results."""
        async with self._mcp_client.connect() as session:
            dispatcher = IntentDispatcher(
                session=session,
                known_tools=self._known_tools,
                register_switcher=self._register_switcher(),
                workflow_runner=self._workflow_runner,
            )
            return await dispatcher.dispatch(response)

    def _record_tool_round(self, results: list[ToolResult]) -> None:
        """Thread this round's tool results back into the router's context.

        The router's prompt (:func:`crawdad.router.build_router_prompt`)
        renders the conversation history, and its instructions reference
        "prior tool results in the history". Without this turn the router
        sees byte-identical inputs every round and cannot converge to
        ``compose=true`` (#526). Recording a synthetic ``tool`` turn here
        lets the next :meth:`IntentRouter.extract_intents` observe that
        the tools already ran and stop re-dispatching. Empty rounds are
        skipped so the history stays meaningful.
        """
        if not results:
            return
        self._history.append("tool", _render_tool_results(results))

    def _current_skills(self) -> VoiceSkillStack:
        """Return the active skill stack, preferring the registry when wired."""
        if self._skill_registry is not None:
            return self._skill_registry.stack
        return self._skills

    def _register_switcher(self) -> Callable[[str], bool] | None:
        """Return the dispatcher's register-switch callback or ``None``."""
        if self._skill_registry is None:
            return None
        return self._skill_registry.activate_register

    async def _maybe_route_paradox(self, results: list[ToolResult]) -> list[ToolResult]:
        """If results report a paradox, ensure a save call to liminal land.

        The auto-injected ``creek.save`` inherits the highest
        ``privacy_tier_ceiling`` seen across the surfacing results so
        the save call is authorised for whatever tier the source content
        sat at. Using a fixed OPEN ceiling would silently fail when a
        paradox surfaced inside personal- or intimate-tier content.

        The note's ``tier`` comes from that same ceiling, never a fixed
        ``open``: its body quotes the results, so a lower tier would file
        private text in the clear (#1491, #1493). ``creek.save`` requires
        ``body`` and refuses a call that names no ``tier``.

        Returns the (possibly augmented) results list. Idempotent — if
        a ``creek.save`` was already dispatched in this turn, no extra
        call is made.
        """
        if not reports_paradox(results):
            return results
        if _SAVE_TOOL_NAME not in self._known_tools:
            _LOGGER.debug(
                "paradox surfaced but %s not advertised; composer handles it",
                _SAVE_TOOL_NAME,
            )
            return results
        already_saved = any(r.intent_type == _SAVE_TOOL_NAME for r in results)
        if already_saved:
            return results

        ceiling = _max_ceiling_from(results)
        surfacing = [result for result in results if reports_paradox([result])]
        save_intent = Intent(
            type=_SAVE_TOOL_NAME,
            privacy_tier_ceiling=ceiling,
            args={
                "target": "paradox",
                "body": _render_tool_results(surfacing),
                "title": _PARADOX_NOTE_TITLE,
                "tier": _filing_tier(ceiling),
            },
        )
        save_response = RouterResponse(intents=[save_intent], compose=False)
        try:
            saved = await self._dispatch_round(save_response)
        except UnknownIntentError:
            # Race: tool surface disagreed at the last moment. Just skip.
            _LOGGER.debug("creek.save dispatch race; skipping paradox routing")
            return results
        return [*results, *saved]


def _render_tool_results(results: list[ToolResult]) -> str:
    """Render tool results as text for the router, or for a paradox note.

    Each result becomes a ``<intent_type>: <body>`` line so the router
    can see both which tool ran and what it returned. The body is left
    untruncated here — :meth:`ConversationHistory.append` enforces the
    per-entry character budget.
    """
    return "\n".join(f"{result.intent_type}: {result.body}" for result in results)


def _filing_tier(ceiling: PrivacyTierCeiling) -> str:
    """Return the privacy tier a note drawn from *ceiling* content is filed at.

    Each ceiling but ``all`` is spelled like the tier it admits. ``all`` is no
    tier a note can carry, so it files at ``intimate``, the strictest one.
    """
    if ceiling is PrivacyTierCeiling.ALL:
        return PrivacyTierCeiling.INTIMATE.value
    return ceiling.value


def _max_ceiling_from(results: list[ToolResult]) -> PrivacyTierCeiling:
    """Return the most permissive ceiling observed across *results*.

    Ordered low→high by :data:`crawdad.intents.CEILING_RANK`, which used
    to live here as a local dict literal (#1152 moved it so the
    dispatcher could share it — ``crawdad.dispatcher`` cannot import
    ``crawdad.loop``). The ordering is *not* "by the underlying enum
    value strings", as this docstring used to claim: the members are
    ``StrEnum``, so comparing them compares spelling, which would rank
    ``all`` — the broadest tier, the literal "no ceiling" sentinel —
    below every other one. Hence the hand-written table, and hence
    exactly one of it. Defaults to OPEN when no results carry a ceiling.

    The comparison is one-directional by design: this only ever moves
    upward. That is safe only because every ceiling that reaches a
    :class:`ToolResult` was already clamped by
    ``crawdad.dispatcher._capped``.
    """
    best = PrivacyTierCeiling.OPEN
    for result in results:
        if CEILING_RANK[result.privacy_tier_ceiling] > CEILING_RANK[best]:
            best = result.privacy_tier_ceiling
    return best


async def run_one_turn(
    *,
    message: str,
    router: IntentRouter,
    composer: SonnetComposer,
    mcp_client: MCPClient,
    known_tools: tuple[str, ...],
    history: ConversationHistory,
    session_state: SessionState | None,
    skills: VoiceSkillStack,
    skill_registry: SkillStackRegistry | None = None,
    max_rounds: int = MAX_LOOP_ROUNDS,
    workflow_runner: WorkflowDispatchRunner | None = None,
) -> LoopOutcome:
    """Convenience wrapper the bot handler calls.

    Constructs an :class:`AgentLoop` from the per-session components and
    runs it for one user turn. Returns the structured :class:`LoopOutcome`
    so callers can branch on ``kind`` for logging / metrics.

    ``skill_registry`` (FEAT-029) — when supplied, the loop reads the
    active skill stack from the registry and routes
    ``crawdad.activate_register`` intents through it so the register
    switch persists across turns.

    ``max_rounds`` (FEAT-036) — operator-configurable cap forwarded to
    :class:`AgentLoop`. Defaults to :data:`MAX_LOOP_ROUNDS` so callers
    that do not thread the config value preserve the pre-FEAT-036
    behaviour.

    ``workflow_runner`` (ADAPT-003) — when supplied, the loop hands it
    to the dispatcher so ``crawdad.run_workflow`` intents drive an
    authored workflow walk instead of soft-erroring.
    """
    loop = AgentLoop(
        router=router,
        composer=composer,
        mcp_client=mcp_client,
        known_tools=known_tools,
        history=history,
        session_state=session_state,
        skills=skills,
        skill_registry=skill_registry,
        max_rounds=max_rounds,
        workflow_runner=workflow_runner,
    )
    return await loop.run(message)
