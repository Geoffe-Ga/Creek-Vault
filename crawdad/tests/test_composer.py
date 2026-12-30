"""Tests for ``crawdad.composer`` — the Sonnet composer step."""

from __future__ import annotations

import json
from typing import Any

import pytest

from crawdad.composer import (
    ComposerFailureError,
    SonnetComposer,
    build_composer_prompt,
    reports_paradox,
)
from crawdad.dispatcher import ToolResult
from crawdad.history import ConversationHistory
from crawdad.llm.base import Completion
from crawdad.skill_loader import VoiceSkill, VoiceSkillStack
from crawdad.state import SessionState


def _lint(paradoxes: int) -> str:
    """A ``creek.lint`` answer whose paradox check counts *paradoxes*."""
    checks = [
        {"name": "paradox", "summary": "paradoxes", "finding_count": paradoxes},
        {"name": "orphans", "summary": "ok", "finding_count": 1},
    ]
    return json.dumps({"status": "ok", "checks": checks})


def _report(report_type: str, paths: list[str]) -> str:
    """A ``creek.report`` answer that wrote *paths*."""
    return json.dumps(
        {"status": "ok", "report_type": report_type, "report_paths": paths}
    )


@pytest.fixture
def session_state() -> SessionState:
    return SessionState(
        raw_markdown="snapshot",
        wavelength_snapshot="Phase: **rising** (confidence 0.84)",
        eddies=("eddy-clarity",),
        threads=("thread-voice",),
        suggested_questions=("What is surfacing?",),
    )


@pytest.fixture
def skills() -> VoiceSkillStack:
    return VoiceSkillStack(
        skills=(
            VoiceSkill(name="voice-core", body="Speak in the user's first person."),
            VoiceSkill(name="phase:rising", body="Energy is rising; lean in."),
            VoiceSkill(
                name="register:confessional", body="Reflective, soft, no advice-giving."
            ),
        )
    )


@pytest.fixture
def tool_results() -> list[ToolResult]:
    return [
        ToolResult(intent_type="creek.state.read", body="latest.md content here"),
    ]


class _FakeProvider:
    """Minimal ``AsyncLLMProvider`` double; returns a reply or raises."""

    def __init__(self, reply: str | Exception) -> None:
        self._reply = reply
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int,
    ) -> Completion:
        """Record the call and return a canned completion (or raise)."""
        self.calls.append(
            {"messages": messages, "model": model, "max_tokens": max_tokens}
        )
        if isinstance(self._reply, Exception):
            raise self._reply
        return Completion(text=self._reply)


def test_build_composer_prompt_embeds_skills_and_results(
    session_state: SessionState,
    skills: VoiceSkillStack,
    tool_results: list[ToolResult],
) -> None:
    """The prompt names voice skills, wavelength, tool results, and user msg."""
    prompt = build_composer_prompt(
        user_message="what's surfacing?",
        tool_results=tool_results,
        history=ConversationHistory(),
        state=session_state,
        skills=skills,
    )

    assert "voice-core" in prompt or "first person" in prompt
    assert "rising" in prompt
    assert "creek.state.read" in prompt
    assert "latest.md content here" in prompt
    assert "what's surfacing?" in prompt


def test_build_composer_prompt_never_inlines_creek_draft_body(
    session_state: SessionState,
    skills: VoiceSkillStack,
) -> None:
    """``creek.draft`` is invoked as a tool; the prompt must never embed it directly.

    FEAT-015 §pre-decided choices: voice fidelity for drafts is owned by
    ``creek-tools``'s own LLM call, NOT by the composer. The composer
    wraps the draft tool's output in conversational framing only.
    """
    # The composer prompt CAN include the draft tool's BODY (the result
    # of calling the tool); what it must never do is treat the draft
    # generator as inline instructions ("draft an essay about X"). The
    # safeguard is verified at the prompt-construction layer.
    draft_result = ToolResult(
        intent_type="creek.draft",
        body="Generated essay draft from creek-tools.",
    )

    prompt = build_composer_prompt(
        user_message="draft my next essay",
        tool_results=[draft_result],
        history=ConversationHistory(),
        state=session_state,
        skills=skills,
    )

    # The tool's body shows up wrapped in the tool-results block, but
    # there is no "draft an essay" instruction that bypasses the tool.
    assert "Generated essay draft" in prompt
    assert "draft an essay" not in prompt.lower()
    assert "compose an essay" not in prompt.lower()


def test_build_composer_prompt_includes_paradox_guidance_when_present(
    session_state: SessionState,
    skills: VoiceSkillStack,
) -> None:
    """A result that reports a paradox brings in the paradox-tolerance rule."""
    result = ToolResult(intent_type="creek.lint", body=_lint(2))

    prompt = build_composer_prompt(
        user_message="anything?",
        tool_results=[result],
        history=ConversationHistory(),
        state=session_state,
        skills=skills,
    )

    assert "Paradox rule: " in prompt


def test_build_composer_prompt_leaves_paradox_guidance_out_of_a_clean_lint(
    session_state: SessionState,
    skills: VoiceSkillStack,
) -> None:
    """A lint that found no paradox names the check, not a paradox (#1043)."""
    prompt = build_composer_prompt(
        user_message="anything?",
        tool_results=[ToolResult(intent_type="creek.lint", body=_lint(0))],
        history=ConversationHistory(),
        state=session_state,
        skills=skills,
    )

    assert "Paradox rule: " not in prompt


@pytest.mark.parametrize(
    ("intent_type", "body", "expected"),
    [
        ("creek.lint", _lint(2), True),
        ("creek.lint", _lint(0), False),
        ("creek.report", _report("paradox", ["10-Liminal/Paradoxes/a.md"]), True),
        ("creek.report", _report("paradox", []), False),
        ("creek.report", _report("voice", ["07-Voice/paradox.md"]), False),
        ("creek.state.read", _lint(2), False),
        ("creek.lint", "a paradox in eddy-x", False),
        ("creek.state.read", "Zeno's paradox is a maths puzzle.", False),
        ("creek.lint", "I must stay. I must leave. Both are true.", False),
        ("creek.lint", "", False),
        ("creek.lint", '["paradox"]', False),
        ("creek.lint", '{"status": "refused"}', False),
        ("creek.lint", '{"checks": {"paradox": 2}}', False),
        ("creek.lint", '{"checks": ["paradox"]}', False),
        ("creek.lint", '{"checks": [{"name": "paradox"}]}', False),
        ("creek.lint", '{"checks": [{"name": "orphans", "finding_count": 4}]}', False),
        (
            "creek.lint",
            '{"checks": [{"name": "paradox", "finding_count": "2"}]}',
            False,
        ),
    ],
)
def test_only_counted_findings_report_a_paradox(
    intent_type: str, body: str, expected: bool
) -> None:
    """The tool's own counts decide. Its words, and any prose, never do (#1043)."""
    result = ToolResult(intent_type=intent_type, body=body)

    assert reports_paradox([result]) is expected


def test_build_composer_prompt_handles_empty_tool_results(
    session_state: SessionState, skills: VoiceSkillStack
) -> None:
    """No tool results = the composer answers from session state + skills alone."""
    prompt = build_composer_prompt(
        user_message="hi",
        tool_results=[],
        history=ConversationHistory(),
        state=session_state,
        skills=skills,
    )

    assert "hi" in prompt
    assert "tool results: (none" in prompt.lower()


async def test_composer_returns_reply(
    session_state: SessionState,
    skills: VoiceSkillStack,
    tool_results: list[ToolResult],
) -> None:
    """A successful Sonnet call returns the model's text body."""
    fake = _FakeProvider("Here's what's surfacing this week...")
    composer = SonnetComposer(
        provider=fake,
        model="claude-sonnet-test",
    )

    reply = await composer.compose(
        user_message="what's surfacing?",
        tool_results=tool_results,
        history=ConversationHistory(),
        state=session_state,
        skills=skills,
    )

    assert "surfacing this week" in reply


async def test_composer_uses_configured_model(
    session_state: SessionState,
    skills: VoiceSkillStack,
) -> None:
    """The injected model name is the one passed to the Anthropic SDK."""
    fake = _FakeProvider("ok")
    composer = SonnetComposer(
        provider=fake,
        model="custom-sonnet-id",
    )

    await composer.compose(
        user_message="hi",
        tool_results=[],
        history=ConversationHistory(),
        state=session_state,
        skills=skills,
    )

    assert fake.calls[0]["model"] == "custom-sonnet-id"


async def test_composer_translates_provider_errors(
    session_state: SessionState, skills: VoiceSkillStack
) -> None:
    """Redacted provider errors surface as ``ComposerFailureError`` to recover.

    The provider has already redacted the SDK failure to a ``RuntimeError``
    carrying only the exception type name; the composer wraps it.
    """
    fake = _FakeProvider(RuntimeError("AnthropicError"))
    composer = SonnetComposer(
        provider=fake,
        model="claude-sonnet-test",
    )

    with pytest.raises(ComposerFailureError, match="Sonnet"):
        await composer.compose(
            user_message="hi",
            tool_results=[],
            history=ConversationHistory(),
            state=session_state,
            skills=skills,
        )


async def test_composer_handles_empty_response(
    session_state: SessionState, skills: VoiceSkillStack
) -> None:
    """A response with no text blocks raises ``ComposerFailureError``."""
    fake = _FakeProvider("")
    composer = SonnetComposer(
        provider=fake,
        model="claude-sonnet-test",
    )

    with pytest.raises(ComposerFailureError, match="empty"):
        await composer.compose(
            user_message="hi",
            tool_results=[],
            history=ConversationHistory(),
            state=session_state,
            skills=skills,
        )
