"""``scripts/bench.sh pipeline`` end to end: real fresh processes, a real report.

Integration lane: it spawns one interpreter per stage (eight in all), which
is the measurement's whole point and too slow for the unit lane. Hermetic:
the classifier and the embedder are the harness's deterministic fakes, so no
model, key or network is involved.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from creek_mcp.bench.pipeline.report import STAGES

pytestmark = pytest.mark.integration

_PROJECT = Path(__file__).resolve().parents[3]
_SCRIPT = _PROJECT / "scripts" / "bench.sh"
_TIMEOUT_S = 600


def _bench(*args: str) -> subprocess.CompletedProcess[str]:
    """Run bench.sh with this interpreter first on PATH."""
    env = dict(os.environ)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run(
        [str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=_TIMEOUT_S,
        check=False,
    )


def test_a_few_hundred_fragments_in_fresh_processes(tmp_path: Path) -> None:
    """Both passes, every stage in its own process, the checkout's sha recorded."""
    out = tmp_path / "report.json"

    result = _bench(
        "pipeline",
        "--fragments",
        "200",
        "--dims",
        "64",
        "--words",
        "40",
        "--envelope",
        "--out",
        str(out),
    )

    assert result.returncode == 0, result.stderr
    raw = json.loads(out.read_text(encoding="utf-8"))
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        cwd=_PROJECT,
        check=True,
    ).stdout.strip()
    assert raw["run"]["git_sha"] == head
    for name in ("first", "unchanged"):
        stages = raw["passes"][name]["stages"]
        assert [stage["stage"] for stage in stages] == list(STAGES)
        assert all(stage["peak_rss_mb"] > 0 for stage in stages)
    first_calls = [stage["model_calls"] for stage in raw["passes"]["first"]["stages"]]
    assert first_calls[:2] == [200, 200]
    assert all(
        stage["model_calls"] == 0 for stage in raw["passes"]["unchanged"]["stages"]
    )
    assert raw["envelope"]["within"] is True
