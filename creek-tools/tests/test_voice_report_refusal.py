"""Every voice report surface refuses visibly when no model can judge (#2161).

Epic #2155: "I'd rather fail than pass on keywords and rules." The exemplar
ranking, metaphor families, rhetorical moves and lexicon are a model's
judgment; with no model reachable each surface says so, writes the
measurements it can (the voice profiles) and nothing it would have had to
guess (samples, lexicon, rhetorical notes):

* ``creek report --type voice|lexicon|rhetorical-patterns`` print why and exit
  1;
* the MCP ``creek.report`` tool refuses with the judge's fixed reason and
  writes no audit entry;
* the ``/v1`` job's tool refuses after its measurements, with the pass audited.

The vault's own configured model routes are the only ones these surfaces
build, and the suite's ``_no_ambient_naming_model`` fixture gives them none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import yaml
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.generate.voice_judge import (
    VOICE_JUDGMENT_FAILED_REASON,
    VOICE_MODEL_UNAVAILABLE_REASON,
)
from creek_mcp.audit import MCP_AUDIT_RELPATH
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.report import report_tool
from creek_mcp.tools.voice_profiles import voice_profiles_tool
from tests.generate.voice_model import FakeVoiceModel, install_configured_model

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def _vault(tmp_path: Path) -> Path:
    """A vault with its own config and two confessional exemplars."""
    vault = tmp_path / "vault"
    meta = vault / "00-Creek-Meta"
    meta.mkdir(parents=True)
    data: dict[str, Any] = CreekConfig().model_dump(mode="json")
    data["vault_path"] = str(vault)
    (meta / "creek_config.yaml").write_text(yaml.dump(data), encoding="utf-8")
    folder = vault / "01-Fragments" / "Journal"
    folder.mkdir(parents=True)
    for frag_id in ("conf-a", "conf-b"):
        (folder / f"{frag_id}.md").write_text(
            f'---\ntype: fragment\nid: "{frag_id}"\ntitle: "{frag_id}"\n'
            "source:\n  platform: journal\n  author: self\n"
            "voice:\n  voice_register: confessional\n  confidence: conviction\n"
            f"privacy_tier: open\n---\n{frag_id} writes. The creek flows on.\n",
            encoding="utf-8",
        )
    return vault


def _cli(vault: Path, report_type: str) -> tuple[int, str]:
    """Run ``creek report --type <report_type> --vault <vault>``."""
    result = runner.invoke(
        app, ["report", "--type", report_type, "--vault", str(vault)]
    )
    return result.exit_code, result.output


def test_cli_voice_writes_measurements_then_exits_1(tmp_path: Path) -> None:
    """The profile is written with its measurements; no sample is chosen."""
    vault = _vault(tmp_path)

    code, output = _cli(vault, "voice")

    assert code == 1
    assert "Voice samples and patterns not judged for confessional" in output
    assert VOICE_MODEL_UNAVAILABLE_REASON in output
    assert "configure a reachable model" in output
    profile = (vault / "07-Voice" / "confessional-profile.md").read_text(
        encoding="utf-8"
    )
    assert "judged: false" in profile
    assert not (vault / "07-Voice" / "Register-Samples").exists()


def test_cli_voice_says_a_failed_call_is_worth_retrying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed call is not reported as a missing model."""
    install_configured_model(monkeypatch, FakeVoiceModel(error=RuntimeError("x")))
    vault = _vault(tmp_path)

    code, output = _cli(vault, "voice")

    assert code == 1
    assert VOICE_JUDGMENT_FAILED_REASON in output
    assert "run the report again" in output


@pytest.mark.parametrize(
    ("report_type", "what", "folder"),
    [
        ("lexicon", "Lexicon not judged", "07-Voice/Lexicon"),
        (
            "rhetorical-patterns",
            "Rhetorical patterns not judged for confessional",
            "07-Voice/Rhetorical-Patterns",
        ),
    ],
)
def test_cli_judgment_only_reports_write_nothing_and_exit_1(
    tmp_path: Path, report_type: str, what: str, folder: str
) -> None:
    """A report that is wholly a judgment writes nothing without a model."""
    vault = _vault(tmp_path)

    code, output = _cli(vault, report_type)

    assert code == 1
    assert what in output
    assert not (vault / folder).exists()


@pytest.mark.usefixtures("voice_model")
@pytest.mark.parametrize("report_type", ["voice", "lexicon", "rhetorical-patterns"])
def test_cli_reports_succeed_with_a_model(tmp_path: Path, report_type: str) -> None:
    """The same vault with a configured model exits 0."""
    vault = _vault(tmp_path)

    code, output = _cli(vault, report_type)

    assert code == 0, output


@pytest.mark.parametrize("report_type", ["voice", "lexicon", "rhetorical-patterns"])
def test_mcp_report_refuses_with_the_fixed_reason(
    tmp_path: Path, report_type: str
) -> None:
    """``creek.report`` names no provider and audits nothing on a refusal."""
    vault = _vault(tmp_path)

    result = report_tool(
        vault_path=vault,
        report_type=report_type,
        privacy_tier_ceiling=TierCeiling.ALL,
    )

    assert result["status"] == "refused"
    assert result["reason"] == VOICE_MODEL_UNAVAILABLE_REASON
    assert not (vault / MCP_AUDIT_RELPATH).exists()


def test_the_v1_tool_refuses_after_measuring_and_auditing(tmp_path: Path) -> None:
    """The job's tool writes the profile, audits the pass, then refuses."""
    vault = _vault(tmp_path)

    result = voice_profiles_tool(
        vault_path=vault, privacy_tier_ceiling=TierCeiling.ALL, consumer="test"
    )

    assert result["status"] == "refused"
    assert result["reason"] == VOICE_MODEL_UNAVAILABLE_REASON
    assert (vault / "07-Voice" / "confessional-profile.md").is_file()
    assert (vault / MCP_AUDIT_RELPATH).is_file()
