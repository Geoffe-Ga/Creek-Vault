"""Both author surfaces refuse a medium contract that is not well-formed (#1464).

Pydantic accepts an empty ``structure`` and a rubric summing to ``0.4``, and
the loader stopped there, so a vault's own contract reached the desk with
either. These deploy one into a vault and author through each surface.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml
from typer.testing import CliRunner

from creek.author.contracts import (
    MEDIUMS_TEMPLATE_DIR,
    ContractConformanceError,
    load_medium_contract,
)
from creek.cli import app
from creek.vault.reader import load_post_or_raise
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.author import AUTHOR_DESK_FAILED_REASON, author_tool

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

runner = CliRunner()

QUERY = "zzunmistakabledraftbodyzz"
RUBRIC_TOTAL = 0.4


def _empty_structure(contract: dict[str, object]) -> None:
    contract["structure"] = []


def _light_rubric(contract: dict[str, object]) -> None:
    rubric = contract["reflection_rubric"]
    assert isinstance(rubric, dict)
    contract["reflection_rubric"] = {
        key: weight * RUBRIC_TOTAL for key, weight in rubric.items()
    }


BROKEN = pytest.mark.parametrize(
    ("break_it", "problem"),
    [
        pytest.param(_empty_structure, "structure is empty", id="empty-structure"),
        pytest.param(_light_rubric, "weights sum to 0.400", id="rubric-sums-to-0.4"),
    ],
)


def _vault(root: Path, break_it: Callable[[dict[str, object]], None]) -> Path:
    """Give *root* its own ``research`` contract, broken by *break_it*."""
    packaged = MEDIUMS_TEMPLATE_DIR / "research.MEDIUM.md"
    contract: dict[str, object] = load_post_or_raise(packaged).metadata.copy()
    break_it(contract)
    deployed = root / "00-Creek-Meta" / "Skills" / "mediums"
    deployed.mkdir(parents=True)
    (deployed / packaged.name).write_text(
        f"---\n{yaml.safe_dump(contract)}---\n", encoding="utf-8"
    )
    return root


@BROKEN
def test_the_loader_refuses_it(
    tmp_path: Path, break_it: Callable[[dict[str, object]], None], problem: str
) -> None:
    """The one loader both surfaces share holds the contract to every rule."""
    with pytest.raises(ContractConformanceError, match=problem):
        load_medium_contract("research", _vault(tmp_path, break_it))


@BROKEN
def test_creek_author_refuses_it_and_says_what_is_wrong(
    tmp_path: Path, break_it: Callable[[dict[str, object]], None], problem: str
) -> None:
    """The command exits 1, names the broken rule and the file, drafts nothing."""
    vault = _vault(tmp_path, break_it)
    result = runner.invoke(
        app,
        ["author", "--medium", "research", "--query", QUERY, "--vault", str(vault)],
    )

    output = " ".join(result.output.split())
    assert result.exit_code == 1, output
    assert problem in output
    assert "research.MEDIUM.md" in output
    assert QUERY not in output


@pytest.mark.parametrize("break_it", [_empty_structure, _light_rubric])
@pytest.mark.parametrize("dry_run", [False, True])
def test_the_author_tool_answers_an_error_envelope(
    tmp_path: Path, break_it: Callable[[dict[str, object]], None], dry_run: bool
) -> None:
    """The MCP verb answers its fixed desk-failure reason, never a traceback."""
    response = author_tool(
        vault_path=_vault(tmp_path, break_it),
        query=QUERY,
        medium="research",
        privacy_tier_ceiling=TierCeiling.OPEN,
        consumer="test",
        dry_run=dry_run,
    )

    assert response["status"] == "error"
    assert response["reason"] == AUTHOR_DESK_FAILED_REASON
    assert "body" not in response
