"""A modelless LLM classification job fails, says why, and writes no verdict.

A managed vault ships with no local model and refuses cloud consent at boot, so
an ``llm`` classification job that arrives without a writer's request-scoped
key has no route at all. Until #2156 such a job silently ran the keyword
``rules`` pass instead and reported success. The owner's decision (epic #2155)
reverses that: "I'd rather fail than pass on keywords and rules."

Two behaviours are pinned here:

* An ``llm`` job whose classifier is unavailable fails with
  ``failure_code: "inference_unavailable"`` on a managed vault and a
  self-hosted one alike, classifies nothing and stamps nothing -- but the
  escalate-only privacy-tier gate still runs, because it is not a model
  judgment.
* A failed job records *why* on its private on-disk record (``failure_reason``)
  -- the refusal's fixed text, an exception's type name, or a lost worker --
  while the public ``/v1/jobs`` body carries only the closed code.

The unreachable provider is real, not mocked: the vault config points Ollama at
the TCP discard port, so the engine's own availability probe refuses.
"""

from __future__ import annotations

import inspect
import json
import time
from threading import Event
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest

from creek.classify.classify_engine import LLM_PROVIDER_UNAVAILABLE_REASON
from creek.classify.llm.consent import MANAGED_VAULT_ENV
from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV
from creek.models import Frequency, PrivacyTier
from creek_mcp.api.models import ClassificationMethod, ClassificationRequest
from creek_mcp.httpapi import pipeline as pipeline_module
from creek_mcp.httpapi.jobs import StoredJob
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.classify import classify_tool
from tests.v1_api_support import CLASSIFICATIONS_PATH, client, headers, seed_vault

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from starlette.testclient import TestClient

_UNREACHABLE_OLLAMA_CONFIG: Final[str] = (
    "llm:\n"
    "  default:\n"
    "    provider: ollama\n"
    "    model: qwen3:8b\n"
    "    ollama_url: http://127.0.0.1:9\n"
)
"""A vault config whose only model cannot be reached (port 9 is discard)."""

HTTP_UNPROCESSABLE: Final[int] = 422
"""The ``invalid_request`` status."""

_F3_BODY: Final[str] = (
    "The team took power and dominance and control and conquest of the release.\n"
)
"""Prose carrying four ``F3`` rules signals, so a rules pass yields a real value."""


_RECOVERY_BODY: Final[str] = (
    "ninety days of sobriety today and the walk home felt shorter, "
    "my relapse last spring is still close enough to touch"
)
"""Prose the privacy heuristic reads as intimate on its own regex triggers."""


def _write_fragment(
    vault: Path, name: str, body: str = _F3_BODY, tier: str = "personal"
) -> Path:
    """Write one fragment straight to disk.

    Args:
        vault: The vault root.
        name: The fragment's file stem and id suffix.
        body: The fragment body.
        tier: Its recorded privacy tier.

    Returns:
        The written path.
    """
    notes = vault / "01-Fragments" / "Notes"
    notes.mkdir(parents=True, exist_ok=True)
    target = notes / f"{name}.md"
    post = frontmatter.Post(
        content=body,
        type="fragment",
        id=f"frag-{name}",
        title=name,
        source={"platform": "markdown", "author": "self"},
        privacy_tier=tier,
    )
    target.write_text(frontmatter.dumps(post), encoding="utf-8")
    return target


def _frequency_of(path: Path) -> str:
    """Return the primary frequency recorded on *path*.

    Args:
        path: A fragment file.

    Returns:
        The raw ``frequency.primary`` value, or ``"unclassified"`` when absent.
    """
    metadata = frontmatter.load(str(path)).metadata
    frequency = metadata.get("frequency") or {}
    return str(frequency.get("primary", Frequency.UNCLASSIFIED.value))


def _stored_job(vault: Path, job_id: str) -> dict[str, Any]:
    """Return the raw private record of *job_id*, as written on disk.

    Read as bytes rather than through the jobs module so a reader that
    defaulted a missing field could not make an assertion pass.

    Args:
        vault: The vault root.
        job_id: The job's UUID.

    Returns:
        The decoded record.
    """
    path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _await_terminal(api: TestClient, job_id: str) -> dict[str, Any]:
    """Poll ``/v1/jobs/{job_id}`` until it leaves ``queued``/``running``.

    Args:
        api: The client.
        job_id: The job's UUID.

    Returns:
        The terminal status body.
    """
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        body: dict[str, Any] = api.get(f"/v1/jobs/{job_id}", headers=headers()).json()
        if body["state"] in {"succeeded", "failed"}:
            return body
        time.sleep(0.01)
    pytest.fail("pipeline job did not reach a terminal state")


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded vault whose configured model is unreachable.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        The vault root.
    """
    root = seed_vault(tmp_path / "vault")
    (root / "00-Creek-Meta" / "creek_config.yaml").write_text(
        _UNREACHABLE_OLLAMA_CONFIG, encoding="utf-8"
    )
    return root


@pytest.fixture(name="api")
def _api(vault: Path) -> Iterator[TestClient]:
    """Yield a client over an app serving *vault*.

    Args:
        vault: The vault root.

    Yields:
        A ``TestClient`` that never opens a socket.
    """
    with client(vault_path=vault) as opened:
        yield opened


# --------------------------------------------------------------------------- #
# The tool and the job runner: no rules pass stands in for the model
# --------------------------------------------------------------------------- #


def test_an_unavailable_llm_pass_is_refused(vault: Path) -> None:
    """The tool refuses with the fixed reason and writes no verdict."""
    fragment = _write_fragment(vault, "plain")

    result = classify_tool(
        vault_path=vault, method="llm", privacy_tier_ceiling=TierCeiling.PERSONAL
    )

    assert result["status"] == "refused"
    assert result["reason"] == LLM_PROVIDER_UNAVAILABLE_REASON
    assert set(result) == {"status", "tool", "tier_ceiling", "reason"}
    assert _frequency_of(fragment) == Frequency.UNCLASSIFIED.value
    assert "classification_method" not in frontmatter.load(str(fragment)).metadata


def test_a_pin_mode_refusal_still_tiers(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model-pin refusal comes before the engine, and still runs the gate.

    Container mode (a managed vault) refuses an unpinned stage in the tool,
    not the engine, so the tool must run the tier pass itself.
    """
    monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")
    recovery = _write_fragment(vault, "recovery", _RECOVERY_BODY, tier="unclassified")

    result = classify_tool(
        vault_path=vault, method="llm", privacy_tier_ceiling=TierCeiling.PERSONAL
    )

    assert result["status"] == "refused"
    assert result["reason"] == LLM_PROVIDER_UNAVAILABLE_REASON
    metadata = frontmatter.load(str(recovery)).metadata
    assert metadata["privacy_tier"] == PrivacyTier.INTIMATE.value
    assert "classification_method" not in metadata


def test_the_tool_has_no_rules_fallback() -> None:
    """``fallback_to_rules`` is gone, so no caller can opt back into it."""
    assert "fallback_to_rules" not in inspect.signature(classify_tool).parameters


def test_a_managed_vault_llm_job_fails_inference_unavailable(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keyless job a managed vault used to answer with keywords now fails.

    Nothing is classified or stamped, and the untiered recovery fragment is
    still tiered ``intimate`` by the refusal's own tier pass.
    """
    monkeypatch.setenv(MANAGED_VAULT_ENV, "1")
    signal = _write_fragment(vault, "signal")
    recovery = _write_fragment(vault, "recovery", _RECOVERY_BODY, tier="unclassified")

    accepted = api.post(CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers())
    job_id = accepted.json()["job_id"]
    body = _await_terminal(api, job_id)

    assert body == {
        "status": "ok",
        "job_id": job_id,
        "state": "failed",
        "result": None,
        "failure_code": "inference_unavailable",
    }
    assert _stored_job(vault, job_id)["failure_reason"] == (
        f"refused: {LLM_PROVIDER_UNAVAILABLE_REASON}"
    )
    for path in (signal, recovery):
        assert _frequency_of(path) == Frequency.UNCLASSIFIED.value
        assert "classification_method" not in frontmatter.load(str(path)).metadata
    recovered = frontmatter.load(str(recovery)).metadata
    assert recovered["privacy_tier"] == PrivacyTier.INTIMATE.value


@pytest.mark.parametrize("minor", ["0.42", "0.41", "0.14", "0.10"])
@pytest.mark.parametrize(
    "body", [{"method": "rules"}, {}, {"method": "rules", "retier": True}]
)
def test_the_route_no_longer_runs_a_rules_pass(
    api: TestClient, vault: Path, minor: str, body: dict[str, Any]
) -> None:
    """``rules``, or no method at all, is refused at every served minor.

    A ``0.10`` to ``0.41`` caller's schema still names ``rules`` (and once
    defaulted to it); it is refused with the ``422 invalid_request`` its
    vocabulary already has, never a keyword pass, and nothing is written.
    """
    fragment = _write_fragment(vault, "signal")
    before = fragment.read_bytes()

    response = api.post(CLASSIFICATIONS_PATH, json=body, headers=headers(minor=minor))

    assert response.status_code == HTTP_UNPROCESSABLE
    assert response.json()["code"] == "invalid_request"
    assert fragment.read_bytes() == before


def test_llm_is_the_only_published_method() -> None:
    """The wire enum names the model pass and nothing else."""
    assert [method.value for method in ClassificationMethod] == ["llm"]
    assert ClassificationRequest.model_fields["method"].is_required()


def test_a_self_hosted_vault_llm_job_fails_and_records_the_refusal(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the managed marker the job still fails -- but now says why."""
    monkeypatch.delenv(MANAGED_VAULT_ENV, raising=False)
    fragment = _write_fragment(vault, "signal")

    accepted = api.post(CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers())
    job_id = accepted.json()["job_id"]
    body = _await_terminal(api, job_id)

    assert body == {
        "status": "ok",
        "job_id": job_id,
        "state": "failed",
        "result": None,
        "failure_code": "inference_unavailable",
    }
    record = _stored_job(vault, job_id)
    assert record["state"] == "failed"
    assert record["failure_reason"] == f"refused: {LLM_PROVIDER_UNAVAILABLE_REASON}"
    assert _frequency_of(fragment) == Frequency.UNCLASSIFIED.value


def test_a_crashed_job_records_only_the_exception_type(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception's message can carry fragment text, so only its type is kept."""
    marker = "private-title-from-an-intimate-fragment"

    def _explode(**_kwargs: object) -> dict[str, object]:
        raise RuntimeError(marker)

    monkeypatch.setattr(pipeline_module, "classify_tool", _explode)
    accepted = api.post(CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers())
    job_id = accepted.json()["job_id"]
    body = _await_terminal(api, job_id)

    record = _stored_job(vault, job_id)
    assert body["result"] is None
    assert record["failure_reason"] == "exception: RuntimeError"
    assert marker not in json.dumps(record)
    assert marker not in json.dumps(body)


def test_a_lost_worker_is_recorded_as_lost(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job orphaned with no resume pending names that, not a blank.

    An app that starts re-queues such a job (#2203); one whose lifespan never
    ran has nothing pending, so the orphan is recorded ``worker_lost``.
    """
    started = Event()
    release = Event()

    def _blocked(**_kwargs: object) -> dict[str, object]:
        started.set()
        assert release.wait(timeout=2.0)
        return {"status": "refused", "tool": "creek.classify", "reason": "late"}

    monkeypatch.setattr(pipeline_module, "classify_tool", _blocked)
    with client(vault_path=vault) as first:
        accepted = first.post(
            CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers()
        )
        assert started.wait(timeout=2.0)
        job_id = accepted.json()["job_id"]
        never_started = client(vault_path=vault)
        status = never_started.get(f"/v1/jobs/{job_id}", headers=headers())
        release.set()

    assert status.json()["state"] == "failed"
    assert _stored_job(vault, job_id)["failure_reason"] == "worker_lost"


def test_a_record_written_before_the_field_existed_still_loads() -> None:
    """The failed records already on disk carry no ``failure_reason``."""
    legacy = {
        "job_id": "78d567b6-3200-4bbb-bc14-a30724faf5b6",
        "consumer": "adepthood-user",
        "kind": "classification",
        "method": "llm",
        "retier": False,
        "ceiling": "personal",
        "state": "failed",
        "worker_id": "05ea22054d6d427f83cac562336ffb8e",
        "result": None,
    }

    record = StoredJob.model_validate(legacy)

    assert record.failure_reason is None
