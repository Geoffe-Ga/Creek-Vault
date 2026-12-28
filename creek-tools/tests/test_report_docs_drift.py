"""The guide's table of reports names what ``creek report`` takes (#2572)."""

from __future__ import annotations

import re
from pathlib import Path

from creek.surface_modes import REPORT_TYPES

_GUIDE = Path(__file__).parents[1] / "docs" / "generation.md"


def test_the_guide_lists_every_report_and_no_other() -> None:
    """It named ``decision`` and ``compost``, which the command refuses."""
    table = _GUIDE.read_text(encoding="utf-8").split("| `--type`", 1)[1]
    rows = re.findall(r"^\| `([a-z-]+)`", table.split("\n\n", 1)[0], re.MULTILINE)

    assert tuple(rows) == REPORT_TYPES
