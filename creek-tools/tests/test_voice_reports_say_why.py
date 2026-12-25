"""The voice folders can fill, and a report that wrote nothing says why.

The voice reports take only writing a model read as ``settled`` or
``conviction``. The default prompt listed those words without a meaning
(#2429), and an assistant that asked for the report heard ``ok`` (#2430).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek.classify.llm.prompts import CLASSIFICATION_PROMPT
from creek.classify.weighted import WEIGHTED_CLASSIFICATION_TEMPLATE
from creek.main import app
from creek.models import Confidence
from creek.surface_modes import REPORT_TYPES, nothing_written
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools import report as report_module
from creek_mcp.tools.report import report_tool

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A freshly initialised vault, with nothing in it."""
    root = tmp_path / "vault"
    assert CliRunner().invoke(app, ["init", "--vault", str(root)]).exit_code == 0
    return root


@pytest.mark.parametrize(
    "prompt", [CLASSIFICATION_PROMPT, WEIGHTED_CLASSIFICATION_TEMPLATE]
)
@pytest.mark.parametrize("stance", list(Confidence))
def test_each_stance_is_defined_for_the_model(prompt: str, stance: Confidence) -> None:
    """Both prompts say what the word looks like in a text."""
    assert f"   - {stance.value}: " in prompt


def test_a_stance_is_told_apart_from_the_models_certainty() -> None:
    """``confidence_scores`` sits a few lines below and means something else."""
    guide = CLASSIFICATION_PROMPT.split("9. **Confidence**")[1].split("10. ")[0]

    assert "AUTHOR'S STANCE" in guide
    assert "NOT your certainty" in guide
    assert "``confidence_scores``" in guide


@pytest.mark.parametrize(
    "report_type",
    [
        "voice",
        "fingerprint",
        "lexicon",
        "rhetorical-patterns",
        "mode-profiles",
        "wavelength",
    ],
)
def test_the_assistant_hears_what_the_terminal_prints(
    vault: Path, report_type: str
) -> None:
    """One sentence, on both surfaces."""
    answer = report_tool(
        vault_path=vault,
        report_type=report_type,
        period="monthly",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )
    printed = CliRunner().invoke(
        app,
        ["report", "--type", report_type, "--period", "monthly", "--vault", str(vault)],
    )

    assert answer["report_paths"] == []
    assert answer["nothing_written"] == nothing_written(report_type)
    assert answer["nothing_written"] in " ".join(printed.output.split())


def test_a_report_that_wrote_something_gives_no_reason(vault: Path) -> None:
    """The tag garden is always written."""
    answer = report_tool(vault_path=vault, report_type="tags")

    assert answer["report_paths"]
    assert "nothing_written" not in answer


def test_every_type_that_can_come_up_empty_has_a_sentence() -> None:
    """``tags`` and ``unnamed`` write a file whatever the vault holds."""
    silent = {name for name in REPORT_TYPES if nothing_written(name) is None}

    assert silent == {"tags", "unnamed"}


@pytest.mark.parametrize(
    ("withheld", "said"), [(0, "candidates found"), (2, "this report could read")]
)
def test_an_empty_decisions_report_does_not_vouch_for_what_it_could_not_read(
    vault: Path, monkeypatch: pytest.MonkeyPatch, withheld: int, said: str
) -> None:
    """With notes withheld, "none found" would be false of those (#1487)."""
    nothing = report_module._DecisionsWritten(paths=[], withheld=withheld)
    monkeypatch.setitem(report_module._MCP_REPORTS, "decisions", lambda _r: nothing)

    answer = report_tool(vault_path=vault, report_type="decisions")

    assert answer["withheld"] == withheld
    assert said in answer["nothing_written"]
