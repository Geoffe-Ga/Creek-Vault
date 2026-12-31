"""A model on the owner's computer reads personal notes in full (#2550).

The owner allowed it on 2026-12-31, for a model on their own computer. Any
other model keeps getting titles, and ``intimate`` notes stay title-only.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek.classify.llm.completion import Completion
from creek.classify.llm.local_boundary import runs_on_this_computer
from creek.cli import app
from creek.config import LLMConfig
from creek_mcp import server
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.compile import compile_tool
from tests.helpers import write_raw_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

LOCAL = {"provider": "ollama", "model": "qwen3:8b"}
ELSEWHERE = {
    "cloud": {"provider": "anthropic"},
    "another computer": LOCAL | {"ollama_url": "http://192.168.1.20:11434"},
    "Ollama's servers": LOCAL | {"model": "gpt-oss:120b-cloud"},
}
BODIES = {
    tier: f"Words that only the {tier} note holds."
    for tier in ("open", "personal", "unclassified", "intimate")
}


class _Provider:
    """A stand-in model that keeps what it was asked."""

    available = True

    def __init__(self) -> None:
        """Start with nothing asked."""
        self.prompts: list[str] = []

    def complete(self, prompt: str, **_: object) -> Completion:
        """Answer with a page of no claims, or a draft of those words."""
        self.prompts.append(prompt)
        return Completion(text=json.dumps({"claims": [], "paradoxes": []}))


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> _Provider:
    """Return the model that every route answers with."""
    provider = _Provider()
    for name in (
        "creek.classify.llm.build_provider",
        "creek.classify.llm.providers.build_provider",
        "creek.classify.llm.orchestrator.build_provider",
    ):
        monkeypatch.setattr(name, lambda _config: provider)
    monkeypatch.setattr(server, "provider_may_serve", lambda _provider: True)
    return provider


def _vault(tmp_path: Path, stage: dict[str, str], *tiers: str) -> Path:
    """Return a vault with a note of each tier, and *stage* for generation."""
    for tier in tiers:
        write_raw_fragment_file(
            tmp_path,
            "01-Fragments/Notes",
            f"frag-{tier}",
            f"The {tier} note",
            body=BODIES[tier],
            privacy_tier=tier,
        )
    config = tmp_path / "00-Creek-Meta" / "creek_config.yaml"
    config.parent.mkdir()
    routes = {"default": LOCAL, "generation": stage}
    config.write_text(json.dumps({"llm": routes}), encoding="utf-8")
    return tmp_path


def _compile(vault: Path, tier: str, *, over_mcp: bool) -> None:
    """Compile the note of *tier* the way the owner or their app does."""
    if over_mcp:
        answer = compile_tool(
            vault_path=vault,
            fragment_ids=[f"frag-{tier}"],
            target_kind="thread",
            target_id="page",
            target_title="Page",
            llm_factory=lambda route: server._build_compile_llm(vault, route),
            privacy_tier_ceiling=TierCeiling.ALL
            if tier == "intimate"
            else TierCeiling.PERSONAL,
        )
        assert answer["status"] != "refused", answer
        return
    argv = ["compile", "--vault", str(vault), f"frag-{tier}"]
    argv += ["--target-kind", "thread", "--target-id", "page"]
    result = CliRunner().invoke(app, [*argv, "--target-title", "Page"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("over_mcp", [False, True])
@pytest.mark.parametrize("tier", sorted(BODIES))
def test_a_page_from_a_model_here_reads_all_but_intimate_notes(
    tmp_path: Path, model: _Provider, tier: str, *, over_mcp: bool
) -> None:
    """Nothing leaves the computer, and an intimate note is still a title."""
    _compile(_vault(tmp_path, LOCAL, tier), tier, over_mcp=over_mcp)
    (prompt,) = model.prompts
    assert (BODIES[tier] in prompt) is (tier != "intimate")


@pytest.mark.parametrize("over_mcp", [False, True])
@pytest.mark.parametrize("stage", sorted(ELSEWHERE))
@pytest.mark.parametrize("tier", ["open", "personal", "unclassified"])
def test_a_page_from_any_other_model_reads_only_open_notes(
    tmp_path: Path, model: _Provider, stage: str, tier: str, *, over_mcp: bool
) -> None:
    """A note nobody has marked counts as personal (#876)."""
    _compile(_vault(tmp_path, ELSEWHERE[stage], tier), tier, over_mcp=over_mcp)
    (prompt,) = model.prompts
    assert (BODIES[tier] in prompt) is (tier == "open")
    assert f"The {tier} note" in prompt


@pytest.mark.parametrize(
    ("stage", "options", "in_full"),
    [
        (LOCAL, [], True),
        (LOCAL, ["--include-tier", "open"], False),
        (ELSEWHERE["cloud"], [], False),
        (ELSEWHERE["cloud"], ["--include-tier", "personal"], True),
        (ELSEWHERE["another computer"], [], False),
        (ELSEWHERE["Ollama's servers"], [], False),
    ],
)
def test_a_draft_reads_personal_notes_in_full_from_a_model_here(
    tmp_path: Path,
    model: _Provider,
    monkeypatch: pytest.MonkeyPatch,
    stage: dict[str, str],
    options: list[str],
    *,
    in_full: bool,
) -> None:
    """The owner's own ``--include-tier`` still decides when they give one."""
    monkeypatch.setattr(
        "creek.generate.grounding.default_embedding_fn", lambda *_args: None
    )
    vault = _vault(tmp_path, stage, "personal", "intimate")
    argv = ["draft", "--vault", str(vault), "--seed-fragment", "frag-personal"]
    result = CliRunner().invoke(app, [*argv, *options])
    assert result.exit_code == 0, result.output
    assert any(BODIES["personal"] in prompt for prompt in model.prompts) is in_full
    assert not any(BODIES["intimate"] in prompt for prompt in model.prompts)


@pytest.mark.parametrize(
    ("change", "here"),
    [
        ({}, True),
        ({"model": None}, True),
        ({"ollama_url": "http://[::1]:11434"}, True),
        ({"ollama_url": "http://localhost.example.com:11434"}, False),
        ({"ollama_url": "http://host.docker.internal:11434"}, False),
        ({"model": "glm-4.6:cloud"}, False),
        ({"model": "gpt-oss:20b-cloud"}, False),
        ({"model": "cloudy:8b"}, True),
        ({"provider": "openai"}, False),
    ],
)
def test_which_models_run_on_this_computer(
    change: dict[str, str | None], *, here: bool
) -> None:
    """An Ollama elsewhere, or a model it only passes on to, isn't here."""
    assert runs_on_this_computer(LLMConfig(**(LOCAL | change))) is here
