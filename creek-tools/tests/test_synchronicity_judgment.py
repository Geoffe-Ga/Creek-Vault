"""The synchronicity report writes only what a model calls a coincidence (#2238).

#2160 deleted the report's status-phrase and proper-noun regex filter (epic
#2155: no keyword stand-ins) and put nothing in its place, so a pair qualified
on cosine > 0.9, different platforms and a month's gap alone, and nothing
could stop the report filling ``10-Liminal/Synchronicities/``. Those three
criteria now only select candidates: a model decides which are meaningful
coincidences, through :meth:`creek.generate.liminal_judge.LiminalJudge.coincidences`
on the paradox report's routes, per-tier admission and strict-JSON verdicts.
With no model, no route that may see a candidate, or an unusable answer the
report refuses and writes nothing. The regex filter does not come back.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import EmbeddingsConfig
from creek.generate.liminal_judge import (
    LIMINAL_JUDGMENT_FAILED_REASON,
    LIMINAL_MODEL_UNAVAILABLE_REASON,
    LiminalJudgmentRefusedError,
)
from creek.generate.synchronicity import generate_synchronicities
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.report import report_tool
from tests.generate.voice_model import (
    FakeVoiceModel,
    install_configured_model,
    liminal_judge,
)
from tests.synchronicity_support import (
    scaffold_vault,
    seed_synchronicity_vault,
    sync_notes,
)

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()

_MEANING = "Both find the river keeps what it touches."


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear any leaked ``CREEK_CONFIG`` so tests use the vault's defaults."""
    monkeypatch.delenv("CREEK_CONFIG", raising=False)


def _says(meaning: str | None) -> FakeVoiceModel:
    """A model that answers every pair with *meaning* (``None`` declines)."""
    return FakeVoiceModel(coincide=lambda _a, _b: meaning)


def _real_notes(vault: Path) -> list[Path]:
    """The synchronicity notes on disk."""
    return [note for note in sync_notes(vault) if note.is_file()]


def test_a_model_yes_writes_a_note_carrying_its_meaning(tmp_path: Path) -> None:
    """The candidate the model calls a coincidence is written, in its words."""
    vault, config = seed_synchronicity_vault(tmp_path)
    model = _says(_MEANING)

    written = generate_synchronicities(vault, config, judge=liminal_judge(model))

    assert len(written) == 1
    note = frontmatter.load(written[0])
    assert note["meaning"] == _MEANING
    assert note["judged_by"] == "fake-voice"
    assert _MEANING in note.content
    [prompt] = model.coincidence_prompts
    assert prompt.count("a near-identical meaning arriving") == 2


def test_a_model_no_writes_nothing_and_a_later_run_asks_again(
    tmp_path: Path,
) -> None:
    """A cosine above 0.9 is no longer enough; a declined pair is not recorded."""
    vault, config = seed_synchronicity_vault(tmp_path)
    declining = _says(None)

    first = generate_synchronicities(vault, config, judge=liminal_judge(declining))
    second_model = _says(_MEANING)
    second = generate_synchronicities(vault, config, judge=liminal_judge(second_model))

    assert first == []
    assert len(declining.coincidence_prompts) == 1
    assert len(second) == 1
    assert len(second_model.coincidence_prompts) == 1


def test_no_model_refuses_and_writes_nothing(tmp_path: Path) -> None:
    """Candidates and no model: the threshold never stands in for the judgment."""
    vault, config = seed_synchronicity_vault(tmp_path)

    with pytest.raises(LiminalJudgmentRefusedError) as caught:
        generate_synchronicities(vault, config)

    assert caught.value.unavailable is True
    assert _real_notes(vault) == []


def test_no_candidate_asks_nothing_and_refuses_nothing(tmp_path: Path) -> None:
    """Nothing to judge: an empty result without a model is not a refusal."""
    vault = scaffold_vault(tmp_path)

    assert generate_synchronicities(vault, EmbeddingsConfig()) == []


@pytest.mark.parametrize(
    "answer",
    [
        "not json at all",
        '{"verdicts": []}',
        '{"verdicts": [{"pair": 1}]}',
        '{"verdicts": [{"pair": 1, "coincidence": "yes", "meaning": ""}]}',
    ],
)
def test_a_malformed_answer_refuses(tmp_path: Path, answer: str) -> None:
    """An answer that is not the strict JSON asked for writes nothing."""
    vault, config = seed_synchronicity_vault(tmp_path)

    with pytest.raises(LiminalJudgmentRefusedError) as caught:
        generate_synchronicities(
            vault, config, judge=liminal_judge(FakeVoiceModel(answer=answer))
        )

    assert caught.value.unavailable is False
    assert _real_notes(vault) == []


def test_a_recorded_pair_is_not_asked_again(tmp_path: Path) -> None:
    """Idempotent: the second run neither asks nor writes."""
    vault, config = seed_synchronicity_vault(tmp_path)
    generate_synchronicities(vault, config, judge=liminal_judge(_says(_MEANING)))
    model = _says(_MEANING)

    again = generate_synchronicities(vault, config, judge=liminal_judge(model))

    assert again == []
    assert model.prompts == []
    assert len(_real_notes(vault)) == 1


def test_an_intimate_pair_never_reaches_a_cloud_route(tmp_path: Path) -> None:
    """The route gate reads the raw tier, and an intimate one stays local."""
    vault, config = seed_synchronicity_vault(tmp_path)
    for note in (vault / "01-Fragments").rglob("*.md"):
        post = frontmatter.load(note)
        post["privacy_tier"] = "intimate"
        note.write_text(frontmatter.dumps(post), encoding="utf-8")
    model = _says(_MEANING)

    with pytest.raises(LiminalJudgmentRefusedError) as caught:
        generate_synchronicities(
            vault, config, judge=liminal_judge(model, provider_name="anthropic")
        )

    assert caught.value.unavailable is True
    assert model.prompts == []


def test_an_open_pair_may_reach_a_cloud_route(tmp_path: Path) -> None:
    """The negative half: open notes are judged off-device."""
    vault, config = seed_synchronicity_vault(tmp_path)
    for note in (vault / "01-Fragments").rglob("*.md"):
        post = frontmatter.load(note)
        post["privacy_tier"] = "open"
        note.write_text(frontmatter.dumps(post), encoding="utf-8")

    written = generate_synchronicities(
        vault,
        config,
        judge=liminal_judge(_says(_MEANING), provider_name="anthropic"),
    )

    assert len(written) == 1


def test_the_cli_refuses_without_a_model(tmp_path: Path) -> None:
    """``creek report --type synchronicity`` says so and exits 1."""
    vault, _config = seed_synchronicity_vault(tmp_path)

    result = runner.invoke(
        app, ["report", "--type", "synchronicity", "--vault", str(vault)]
    )

    assert result.exit_code == 1, result.output
    output = " ".join(result.output.split())
    assert LIMINAL_MODEL_UNAVAILABLE_REASON in output
    assert _real_notes(vault) == []


def test_the_cli_says_when_the_model_found_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model that declines every pair: exit 0, nothing written, said plainly."""
    vault, _config = seed_synchronicity_vault(tmp_path)
    install_configured_model(monkeypatch, _says(None))

    result = runner.invoke(
        app, ["report", "--type", "synchronicity", "--vault", str(vault)]
    )

    assert result.exit_code == 0, result.output
    assert "meaningful coincidence" in " ".join(result.output.split())
    assert _real_notes(vault) == []


def test_the_mcp_report_refuses_without_a_model(tmp_path: Path) -> None:
    """``creek.report`` answers the fixed refusal and writes nothing."""
    vault, _config = seed_synchronicity_vault(tmp_path)

    response = report_tool(
        vault_path=vault,
        report_type="synchronicity",
        privacy_tier_ceiling=TierCeiling.ALL,
    )

    assert response["status"] == "refused"
    assert response["reason"] == LIMINAL_MODEL_UNAVAILABLE_REASON
    assert _real_notes(vault) == []


def test_the_mcp_report_writes_what_the_model_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the vault's model configured the MCP report writes its coincidence."""
    vault, _config = seed_synchronicity_vault(tmp_path)
    install_configured_model(monkeypatch, _says(_MEANING))

    response = report_tool(
        vault_path=vault,
        report_type="synchronicity",
        privacy_tier_ceiling=TierCeiling.ALL,
    )

    assert response["status"] == "ok"
    assert len(_real_notes(vault)) == 1


def test_the_mcp_report_judges_under_the_model_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek.report`` builds the judge with the model pin as its admit test."""
    from creek_mcp.tools import report as report_mod
    from creek_mcp.tools.link import admitted_by_pin

    seen: dict[str, object] = {}

    def capture(config: object, *, admit: object = None) -> object:
        seen["admit"] = admit
        raise LiminalJudgmentRefusedError(unavailable=False)

    monkeypatch.setattr(report_mod, "liminal_judge_from_config", capture)
    vault, _config = seed_synchronicity_vault(tmp_path)

    response = report_tool(
        vault_path=vault,
        report_type="synchronicity",
        privacy_tier_ceiling=TierCeiling.ALL,
    )

    assert seen["admit"] is admitted_by_pin
    assert response["reason"] == LIMINAL_JUDGMENT_FAILED_REASON
