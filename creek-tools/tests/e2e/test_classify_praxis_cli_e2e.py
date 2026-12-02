"""CLI end to end: ``creek classify --method llm --force`` writes a Daily praxis page.

#2160 deleted ``tests/test_classify_praxis_e2e.py`` with the decision pattern
strategy it pinned, and with it the one test that drove the shipped CLI from
``creek classify`` to a page under ``04-Praxis/Daily`` (#2122). This restores
that path, trimmed of the decision-keyword scaffolding (#2239): a fragment
that writes a practice down, a canned model (:mod:`tests.canned_model`) that
calls it an ``explicit`` ``habit``, and two forced classify runs that leave
exactly one Daily page, stamped ``derived_by: model`` (#2183). The real
prompt, parser, merges and writer run; no network.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.models import Authorship, Fragment, FragmentSource, SourcePlatform
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.e2e]

_FRAGMENT_ID: Final[str] = "frag-praxis-sit01"

_BODY: Final[str] = (
    "From now on, I'm committing to a 10-minute morning sit.\n"
    "I will keep the cushion by the window."
)
"""Practice language; the page exists because the canned model says ``explicit``."""

_MODEL_PRAXIS: Final[str] = "praxis:\n  potential: explicit\n  type: habit\n"
"""The model's praxis verdict: an explicit habit, so a ``Daily`` page."""

_PAGE_TITLE: Final[str] = "From now on, I'm committing to a 10-minute morning sit."
"""The page title: the fragment's first sentence."""

_CLASSIFY_RUNS: Final[int] = 2
"""A second forced run proves the page is refreshed, not duplicated."""


def _praxis_pages(vault: Path) -> list[Path]:
    """Return every markdown page under ``04-Praxis``, sorted.

    Args:
        vault: Vault root.

    Returns:
        Sorted page paths (empty when the folder holds none).
    """
    root = vault / "04-Praxis"
    return sorted(root.rglob("*.md")) if root.is_dir() else []


def test_classify_writes_a_daily_praxis_page_derived_from_the_fragment(
    synthetic_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek classify --method llm --force`` writes one model-derived Daily page."""
    install_canned_provider(monkeypatch, CannedProvider(default_section=_MODEL_PRAXIS))
    write_fragment_file(
        vault=synthetic_vault,
        fragment=Fragment(
            id=_FRAGMENT_ID,
            title="Cushion notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_BODY,
    )
    assert _praxis_pages(synthetic_vault) == []

    for _ in range(_CLASSIFY_RUNS):
        result = CliRunner().invoke(
            app,
            ["classify", "--method", "llm", "--force", "--vault", str(synthetic_vault)],
        )
        assert result.exit_code == 0, result.output

    pages = _praxis_pages(synthetic_vault)
    assert len(pages) == 1, f"expected exactly one praxis page, got {pages}"
    assert pages[0].parent == synthetic_vault / "04-Praxis" / "Daily"
    meta = frontmatter.load(str(pages[0])).metadata
    assert meta["derived_from"] == [_FRAGMENT_ID]
    assert meta["derived_by"] == "model"
    assert meta["praxis_type"] == "habit"
    assert meta["status"] == "proposed"
    assert meta["title"] == _PAGE_TITLE
