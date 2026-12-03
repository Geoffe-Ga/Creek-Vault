"""A classification job whose process is killed resumes at the next start (#2203).

The in-process tests in ``tests/test_v1_job_resume.py`` write by hand what a
dead process leaves behind. This one makes a real process leave it: a child
serves the vault, admits an ``llm`` classification, lets the first batch of
fragments be judged and stamped, and is killed while the model call for the
next batch is in flight. A new app is then started over the same vault, and
the job must reach ``succeeded`` having sent only the fragments the killed
process had not stamped.

Synchronisation is on the child's own pipe: it prints one line from inside the
first model call it will never finish, by which point the first batch is on
disk, and the parent reads that line before killing it. Should the job end
without reaching that call, the child prints ``ENDED`` instead, so the parent
never waits on a line that cannot come. No sleep decides anything.
"""

from __future__ import annotations

import json
import os
import subprocess  # nosec B404 - runs this interpreter on a fixed script
import sys
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import PropertyMock, patch

import frontmatter
import pytest

from creek.classify.classify_engine import LLMClassifier
from creek.classify.llm import LLMClassificationResult
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek_mcp.api.models import JobState
from tests.helpers import write_fragment_file
from tests.v1_api_support import (
    JOB_TEMPLATE,
    client,
    headers,
    seed_vault,
    settle_jobs,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.integration

_BATCH: Final[int] = 2
"""The classify batch size the child runs with, so one batch lands before the kill."""

_FRAGMENTS: Final[int] = 5
"""Fragments in the corpus: one stamped batch, then the rest."""

_IN_FLIGHT: Final[str] = "IN-FLIGHT"
"""The line the child prints from inside the model call it never finishes."""

_CHILD: Final[str] = textwrap.dedent(
    """
    import sys
    import threading
    from pathlib import Path
    from unittest.mock import PropertyMock, patch

    from creek.classify import classify_engine
    from creek.classify.classify_engine import LLMClassifier
    from creek.classify.llm import LLMClassificationResult
    from tests.v1_api_support import CLASSIFICATIONS_PATH, client, headers, settle_jobs

    vault, batch = Path(sys.argv[1]), int(sys.argv[2])
    classify_engine.CLASSIFY_BATCH_SIZE = batch
    calls = []
    lock = threading.Lock()

    def announce(line):
        # One write per line: print() writes the text and its newline apart,
        # so lines from two threads could interleave into one.
        sys.stdout.write(line + "\\n")
        sys.stdout.flush()

    def judge(self, fragment, content=""):
        with lock:
            calls.append(fragment.id)
            beyond_first_batch = len(calls) > batch
            first_in_flight = len(calls) == batch + 1
        if first_in_flight:
            announce("IN-FLIGHT")
        if beyond_first_batch:
            threading.Event().wait()
        return LLMClassificationResult(fragment=fragment, reasoning="")

    LLMClassifier.classify_with_reasoning = judge
    with patch.object(
        LLMClassifier, "available", new_callable=PropertyMock, return_value=True
    ), client(vault_path=vault) as api:
        accepted = api.post(
            CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers()
        )
        announce(accepted.json()["job_id"])
        # Reached only if the job ended without the in-flight call, so the
        # parent reads a line either way rather than waiting forever.
        settle_jobs(api)
        announce("ENDED")
    """
)
"""The process that is killed: it serves, admits, stamps one batch and hangs."""


@pytest.fixture(name="model_calls")
def _model_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Stand in for a reachable model in this process and record its calls.

    Args:
        monkeypatch: Installs the stand-in classify call.

    Yields:
        The judged fragment ids, in call order.
    """
    judged: list[str] = []

    def _judge(
        _self: LLMClassifier, fragment: Fragment, content: str = ""
    ) -> LLMClassificationResult:
        del content
        judged.append(fragment.id)
        return LLMClassificationResult(fragment=fragment, reasoning="")

    monkeypatch.setattr(LLMClassifier, "classify_with_reasoning", _judge)
    with patch.object(
        LLMClassifier, "available", new_callable=PropertyMock, return_value=True
    ):
        yield judged


def _corpus(vault: Path) -> dict[str, Path]:
    """Write the unclassified corpus and return each fragment's path by id."""
    paths: dict[str, Path] = {}
    for index in range(_FRAGMENTS):
        fragment = Fragment(
            id=f"frag-killed{index:04d}",
            title=f"note {index}",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        )
        paths[fragment.id] = write_fragment_file(
            vault=vault, fragment=fragment, body="an ordinary afternoon"
        )
    return paths


def _stamped(paths: dict[str, Path]) -> set[str]:
    """Return the ids already stamped ``classification_method: llm``."""
    return {
        fragment_id
        for fragment_id, path in paths.items()
        if frontmatter.load(str(path)).metadata.get("classification_method") == "llm"
    }


def _killed_mid_job(vault: Path) -> str:
    """Run the child until a model call is in flight, then ``SIGKILL`` it.

    Returns:
        The id of the job the child admitted.
    """
    repo = Path(__file__).resolve().parent.parent
    child = subprocess.Popen(  # nosec B603 - fixed argv, this interpreter
        [sys.executable, "-c", _CHILD, str(vault), str(_BATCH)],
        cwd=repo,
        env={**os.environ, "PYTHONPATH": str(repo)},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        lines = [child.stdout.readline().strip(), child.stdout.readline().strip()]
    finally:
        child.kill()
        child.wait()
    assert _IN_FLIGHT in lines, lines
    [job_id] = [line for line in lines if line != _IN_FLIGHT]
    return job_id


def test_a_killed_classification_resumes_at_the_next_start(
    tmp_path: Path, model_calls: list[str]
) -> None:
    """Kill the worker mid-job; a new app over the same vault finishes it."""
    vault = seed_vault(tmp_path / "vault")
    paths = _corpus(vault)

    job_id = _killed_mid_job(vault)

    record_path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
    left: dict[str, Any] = json.loads(record_path.read_text(encoding="utf-8"))
    stamped_by_the_dead = _stamped(paths)
    assert left["state"] == JobState.RUNNING.value
    assert len(stamped_by_the_dead) == _BATCH

    with client(vault_path=vault) as api:
        settle_jobs(api)
        body = api.get(JOB_TEMPLATE.format(job_id=job_id), headers=headers()).json()

    assert body["state"] == JobState.SUCCEEDED.value, body
    assert set(model_calls) == set(paths) - stamped_by_the_dead
    assert _stamped(paths) == set(paths)
    assert body["result"]["preserved_llm"] == _BATCH
