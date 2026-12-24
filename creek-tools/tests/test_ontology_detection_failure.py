"""A section whose ontology detection did not run stops the draft (#1401).

``detect_ontology`` answers an empty profile when the model detected nothing
and when no model answered at all. Outline drafts could not tell the two apart,
so a dead provider chose each section's sources from an all-zero profile and
saved those zeros as the section's ``target_profile``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek import cli as cli_module
from creek.classify.llm import LLMClassifier
from creek.classify.prompt import (
    DETECTION_ANSWER_UNREADABLE,
    DETECTION_CALL_FAILED,
    DETECTION_EMPTY_PROMPT,
    DETECTION_PROVIDER_UNAVAILABLE,
    PromptOntology,
    detect_ontology,
)
from creek.config import LLMConfig

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

runner = CliRunner()

DRAFTS = ("07-Voice", "Drafts")
OUTLINE = "## One\nFirst.\n\n## Two\nSecond.\n"
NOTHING_DETECTED = "frequencies: []\noverall_confidence: 0.0\n"


def _model(
    monkeypatch: pytest.MonkeyPatch,
    invoke: Callable[[], str],
    *,
    available: bool = True,
) -> None:
    """Put *invoke* behind every classifier call."""

    def _invoke(_self: LLMClassifier, _prompt: str) -> str:
        return invoke()

    monkeypatch.setattr(LLMClassifier, "available", property(lambda _self: available))
    monkeypatch.setattr(LLMClassifier, "invoke_prompt", _invoke)


def _unreached() -> str:
    pytest.fail("the model must not be called here")


def _dead_transport() -> str:
    msg = "connection refused"
    raise OSError(msg)


def _unreadable() -> str:
    return "frequencies: [unclosed"


FAILURES = [
    pytest.param(_unreached, False, DETECTION_PROVIDER_UNAVAILABLE, id="unavailable"),
    pytest.param(_dead_transport, True, DETECTION_CALL_FAILED, id="transport"),
    pytest.param(_unreadable, True, DETECTION_ANSWER_UNREADABLE, id="parse"),
]


@pytest.mark.parametrize(("invoke", "available", "reason"), FAILURES)
def test_a_failed_detection_says_why(
    monkeypatch: pytest.MonkeyPatch,
    invoke: Callable[[], str],
    available: bool,
    reason: str,
) -> None:
    """Each way of getting no verdict carries its own reason."""
    _model(monkeypatch, invoke, available=available)

    ontology = detect_ontology("seed", LLMConfig())

    assert ontology == PromptOntology(prompt="seed", failed_because=reason)


def test_a_blank_prompt_is_not_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model runs on blank text, so the empty profile is not an answer."""
    _model(monkeypatch, _unreached)

    assert detect_ontology(" \n", LLMConfig()).failed_because == DETECTION_EMPTY_PROMPT


def test_a_model_that_detects_nothing_has_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty answer is a verdict and must not read as a failure."""
    _model(monkeypatch, lambda: NOTHING_DETECTED)

    ontology = detect_ontology("seed", LLMConfig())

    assert ontology.frequencies == ()
    assert ontology.failed_because is None


def _draft(vault: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
    """Run ``creek draft`` over the outline with a writing model that works."""
    monkeypatch.setattr(
        cli_module,
        "_build_draft_llm_factory",
        lambda *_args, **_kwargs: lambda _tier: lambda _prompt: "Drafted text.",
    )
    vault.joinpath(*DRAFTS).mkdir(parents=True)
    result = runner.invoke(
        cli_module.app,
        ["draft", "--vault", str(vault), "--seed-outline-text", OUTLINE],
    )
    return result.exit_code, " ".join(result.output.split())


@pytest.mark.parametrize(("invoke", "available", "reason"), FAILURES)
def test_creek_draft_refuses_and_saves_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invoke: Callable[[], str],
    available: bool,
    reason: str,
) -> None:
    """The draft stops, names the section and the reason, and writes no file."""
    _model(monkeypatch, invoke, available=available)

    exit_code, output = _draft(tmp_path, monkeypatch)

    assert exit_code == 1
    assert "'One'" in output
    assert reason in output
    assert list(tmp_path.joinpath(*DRAFTS).iterdir()) == []


def test_creek_draft_goes_on_when_the_model_detects_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine empty verdict still drafts, as it did before."""
    _model(monkeypatch, lambda: NOTHING_DETECTED)

    exit_code, output = _draft(tmp_path, monkeypatch)

    assert exit_code == 0, output
    assert len(list(tmp_path.joinpath(*DRAFTS).iterdir())) == 1


def test_a_heading_with_brackets_is_printed_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal quotes the heading, and Rich must not read it as markup."""
    monkeypatch.setattr(f"{__name__}.OUTLINE", "## Odd [/red] title\nText.\n")
    _model(monkeypatch, _dead_transport)

    exit_code, output = _draft(tmp_path, monkeypatch)

    assert exit_code == 1
    assert "Odd [/red] title" in output
