"""The rule-based quality scorer is retired, and old configs still load (#2162).

Epic #2155 ("AI or nothing") removes heuristic judges that stood in for a
model. ``creek.clean.quality.QualityScorer`` scored prose by entropy and a
stop-word ratio; nothing in the ingestion pipeline consumed its verdict, and
the hygiene report's "Quality Distribution" table was its only reader. Both
go, and so does the ``cleaning.quality`` config block. Every
``creek_config.yaml`` that ``creek init`` ever wrote carries that block, so
the one behaviour that must survive is that such a file still loads.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

import pytest
import yaml

from creek.clean.hygiene import HygieneReport
from creek.config import CleaningConfig, load_config

if TYPE_CHECKING:
    from pathlib import Path


def test_the_quality_module_is_gone() -> None:
    """``creek.clean.quality`` no longer exists to be imported."""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("creek.clean.quality")


def test_the_cleaning_block_has_no_quality_section() -> None:
    """``CleaningConfig`` carries no ``quality`` sub-block."""
    assert "quality" not in CleaningConfig.model_fields


def test_the_hygiene_report_has_no_quality_distribution() -> None:
    """The hygiene report no longer carries a quality distribution."""
    assert "quality_distribution" not in HygieneReport.model_fields


def test_a_config_written_with_a_quality_block_still_loads(tmp_path: Path) -> None:
    """A pre-#2162 YAML, including its pre-#1519 quality keys, loads cleanly.

    Args:
        tmp_path: Pytest temporary directory.
    """
    config_file = tmp_path / "creek_config.yaml"
    config_file.write_text(
        yaml.dump(
            {
                "cleaning": {
                    "quality": {"accept_threshold": 0.95, "skip_threshold": 0.4},
                    "validation": {"min_words": 4, "max_stop_word_ratio": 0.5},
                    "discord": {"min_length": 25},
                },
            },
        ),
    )

    cfg = load_config(config_file)

    assert cfg.cleaning.discord.min_length == 25
    assert "quality" not in cfg.cleaning.model_dump()
