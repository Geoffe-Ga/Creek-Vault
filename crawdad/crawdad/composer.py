"""Sonnet composer (FEAT-015).

The composer is the user-facing prose step of CrawDad's agent loop.
The router (Haiku, FEAT-014) extracts intents and the dispatcher
invokes MCP tools; this module takes the resulting context — user
message, tool results, session state, voice skills — and asks Sonnet
for a single voice-faithful Discord reply.

FEAT-015 §pre-decided choices honoured here:

* **Composer model** is read from
  :data:`crawdad.config.DEFAULT_COMPOSER_MODEL`. No literal model IDs
  live outside ``config.py`` — verified by
  ``tests/test_no_model_literals.py``.
* **`creek.draft` is never inlined.** The composer prompt only embeds
  the *result* of a draft tool call; it never asks Sonnet to draft an
  essay. Voice fidelity for drafts is owned by ``creek-tools``'s own
  LLM (FEAT-005) with its own skill-stack assembly.
* **Paradox-tolerant.** When a tool result reports a paradox (its own
  count says so: :func:`reports_paradox`) the prompt includes the "name
  it, never propose resolution" rule.
* **Phase-aware.** Wavelength snapshot lands in the prompt unchanged
  so Sonnet can read the current phase/dosage.
* **Voice-faithful.** The :class:`VoiceSkillStack` is concatenated
  into the prompt verbatim.

SDK errors (rate limits, auth, network) surface as
:class:`ComposerFailureError` so the loop can drop back to the
documented soft reply rather than crashing ``on_message``.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from crawdad.dispatcher import ToolResult
    from crawdad.history import ConversationHistory
    from crawdad.llm.base import AsyncLLMProvider
    from crawdad.skill_loader import VoiceSkillStack
    from crawdad.state import SessionState

_LOGGER = logging.getLogger("crawdad.composer")

_PARADOX = "paradox"
"""What Creek calls its paradox lint check, and its paradox report."""

_PARADOX_RULE = (
    "Paradox rule: if any tool result names a paradox, NAME the paradox "
    "in your reply but do NOT propose resolution. Paradoxes are evidence "
    "of polygnostic stance, not defects to flatten."
)
_DEFAULT_BEHAVIOR = (
    "Speak in the user's voice register — reflective, first-person, soft. "
    "Do not urge action during low-energy phases. Conditioning: phase + "
    "dosage from the wavelength snapshot."
)
_ROLE_PREAMBLE = (
    "You are CrawDad's voice — the conversational composer that wraps "
    "Creek vault tool results into a single Discord reply for the user. "
    "Read the user's voice-skill stack BELOW carefully; everything you "
    "write must sound like the user, not like a generic assistant."
)
_CLOSING_INSTRUCTION = (
    "Compose a single voice-faithful reply now. Keep it tight — Discord "
    "soft-caps around 2000 characters. Do not propose paradox resolution. "
    "Do not generate fresh essays inline; refer the user to the "
    "`creek.draft` tool output if a draft was produced."
)


class ComposerFailureError(RuntimeError):
    """The Sonnet composer call failed — SDK error or empty body.

    The loop maps this to the documented soft-error reply rather than
    letting it propagate through ``handle_message`` into Discord.
    """


def build_composer_prompt(
    *,
    user_message: str,
    tool_results: list[ToolResult],
    history: ConversationHistory,
    state: SessionState | None,
    skills: VoiceSkillStack,
) -> str:
    """Assemble the Sonnet composer prompt.

    Kept as a free function so prompt assembly is fully testable
    without an LLM client and the "no creek.draft instructions inlined"
    invariant can be grep-checked.
    """
    sections = [
        _ROLE_PREAMBLE,
        _DEFAULT_BEHAVIOR,
        _PARADOX_RULE if reports_paradox(tool_results) else "",
        f"## Voice-skill stack\n{_skills_block(skills)}",
        f"## {_wavelength_block(state)}",
        f"## {_history_block(history)}",
        f"## {_results_block(tool_results)}",
        f"## User message\n{user_message}",
        _CLOSING_INSTRUCTION,
    ]
    return "\n\n".join(section for section in sections if section)


def _skills_block(skills: VoiceSkillStack) -> str:
    """Return the voice-skill stack prompt context, or an empty-state marker."""
    return skills.as_prompt_context() or "(no voice-skill stack loaded)"


def _wavelength_block(state: SessionState | None) -> str:
    """Return the wavelength prompt block — snapshot text or empty marker."""
    wavelength = (
        state.wavelength_snapshot if state and state.wavelength_snapshot else None
    )
    if wavelength:
        return f"Current wavelength snapshot:\n{wavelength}"
    return "Current wavelength: (no wavelength snapshot available)"


def _history_block(history: ConversationHistory) -> str:
    """Return the recent-history prompt block — bulleted turns or empty marker."""
    lines = [f"  - {entry.role}: {entry.content}" for entry in history.as_list()]
    if not lines:
        return "Recent conversation history: (empty)"
    return "Recent conversation history:\n" + "\n".join(lines)


def _results_block(tool_results: list[ToolResult]) -> str:
    """Return the tool-results prompt block — one section per result, or empty."""
    if not tool_results:
        return "Tool results: (none — answer from state + skills)"
    lines: list[str] = []
    for result in tool_results:
        lines.append(f"### Tool: `{result.intent_type}`")
        lines.append(result.body.strip() or "(empty body)")
        lines.append("")
    return "Tool results:\n" + "\n".join(lines)


def reports_paradox(results: list[ToolResult]) -> bool:
    """Return whether any tool counts a paradox among its findings (#1043).

    Whether a text holds a paradox is a model's judgment. Creek makes it in the
    paradox report and records each pair, and two answers carry the outcome as
    data: ``creek.lint`` counts the recorded pairs, and ``creek.report`` lists
    the paradox notes it wrote. Only those fields are read. The word "paradox"
    in a result says nothing, since a clean lint has it too, so prose is never
    a yes. The router's model reads the prose and can ask for the save itself.
    """
    return any(_counts_a_paradox(result) for result in results)


def _counts_a_paradox(result: ToolResult) -> bool:
    """Return whether *result*'s own fields count at least one paradox."""
    try:
        answer = json.loads(result.body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(answer, dict):
        return False
    if result.intent_type == "creek.report":
        return answer.get("report_type") == _PARADOX and bool(
            answer.get("report_paths")
        )
    if result.intent_type != "creek.lint":
        return False
    checks = answer.get("checks")
    return isinstance(checks, list) and any(map(_found_a_paradox, checks))


def _found_a_paradox(check: object) -> bool:
    """Return whether *check* is the paradox lint check and it found one."""
    if not isinstance(check, dict) or check.get("name") != _PARADOX:
        return False
    count = check.get("finding_count")
    return isinstance(count, int) and count > 0


class SonnetComposer:
    """Wraps the Anthropic Sonnet call + prompt assembly for one turn."""

    def __init__(
        self,
        *,
        provider: AsyncLLMProvider,
        model: str,
        max_tokens: int = 1024,
    ) -> None:
        """Store the injected provider and model identifier.

        Args:
            provider: An :class:`~crawdad.llm.base.AsyncLLMProvider`
                instance (or a test double with the same ``complete`` shape).
            model: The Sonnet model identifier — resolved from
                :data:`crawdad.config.DEFAULT_COMPOSER_MODEL` by the
                caller, NEVER a literal in this module.
            max_tokens: Hard cap on the composer's reply length.
        """
        self._provider = provider
        self._model = model
        self._max_tokens = max_tokens

    async def compose(
        self,
        *,
        user_message: str,
        tool_results: list[ToolResult],
        history: ConversationHistory,
        state: SessionState | None,
        skills: VoiceSkillStack,
    ) -> str:
        """Produce the user-facing reply.

        Raises:
            ComposerFailureError: when the SDK call fails or the
                response has no text content.
        """
        prompt = build_composer_prompt(
            user_message=user_message,
            tool_results=tool_results,
            history=history,
            state=state,
            skills=skills,
        )
        try:
            completion = await self._provider.complete(
                [{"role": "user", "content": prompt}],
                model=self._model,
                max_tokens=self._max_tokens,
            )
        except RuntimeError as exc:
            _LOGGER.warning("Sonnet composer call failed: %s", exc)
            msg = f"Sonnet composer call failed: {exc}"
            raise ComposerFailureError(msg) from exc
        reply = completion.text
        if not reply.strip():
            msg = "Sonnet composer returned an empty body"
            raise ComposerFailureError(msg)
        return reply
