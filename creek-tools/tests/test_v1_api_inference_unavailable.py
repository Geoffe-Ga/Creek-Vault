"""``inference_unavailable`` on ``/v1`` pipeline passes (#2152, contract 0.41).

A pass that cannot run because no inference route exists — the embedding model
cannot load and no pool is live, or the ``llm`` classifier has no reachable
provider — used to end as a codeless ``failed`` job, or as the generic ``503
unavailable`` on the synchronous link stages. Neither told a client the one
thing it needs to say to its user: this vault cannot do this yet, and waiting
will not change that.

Every test here drives the published route. The engine is replaced *below* the
tool, so the tool's own translation of the typed error to its fixed reason, and
the adapter's exact-equality mapping of that reason, both stay under test.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek.classify.classify_engine import (
    LLM_PROVIDER_UNAVAILABLE_REASON,
    LLMProviderUnavailableError,
)
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingModelUnavailableError,
)
from creek_mcp.api.models import (
    ERROR_MESSAGES,
    ERROR_STATUS,
    INFERENCE_UNAVAILABLE_SINCE_MINOR,
    JOB_FAILURE_CODE_SINCE_MINOR_BY_CODE,
    RETRY_POLICY,
    SUPPORTED_CONTRACT_MINORS,
    ErrorCode,
    JobFailureCode,
    RetryDisposition,
)
from creek_mcp.httpapi import pipeline as pipeline_module
from creek_mcp.httpapi.pipeline import pipeline_refusal_code
from tests.v1_api_support import (
    CLASSIFICATIONS_PATH,
    LINKS_PATH,
    PIPELINE_STATUS_PATH,
    client,
    headers,
    seed_vault,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from starlette.testclient import TestClient

_MINOR: Final[str] = "0.41"
"""The minor that first publishes ``inference_unavailable``.

Spelled as the literal a consumer would send rather than imported, so a later
bump that moved the code's floor would surface here instead of agreeing with
itself.
"""

_BELOW_MINOR: Final[str] = "0.40"
"""The newest minor whose vendored vocabularies do not hold the code."""

_HTTP_OK: Final[int] = 200
_HTTP_ACCEPTED: Final[int] = 202
_HTTP_UNAVAILABLE: Final[int] = 503

_LEAK_MARKER: Final[str] = "LEAK-MARKER"
"""Planted in every injected engine failure; it must never reach a caller."""

_MODEL_NAME: Final[str] = "all-MiniLM-L6-v2"
"""A model name the injected loader error carries, as the engine's own does."""

_LINK_ENGINE: Final[str] = "creek_mcp.tools.link.run_link"
_CLASSIFY_ENGINE: Final[str] = "creek_mcp.tools.classify.run_classify"


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        The vault root.
    """
    return seed_vault(tmp_path / "vault")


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


def _no_embedding_model(vault: Path) -> Callable[..., object]:
    """Return a ``run_link`` stand-in whose embedding model cannot load.

    Args:
        vault: The vault root, interpolated the way the engine's own message
            names the cache directory.

    Returns:
        A keyword-only stand-in that always raises.
    """

    def _raise(**_kwargs: object) -> object:
        """Fail the way a missing extra with no live pool does.

        Args:
            **_kwargs: The engine's arguments, unread.

        Raises:
            EmbeddingModelUnavailableError: Always.
        """
        msg = f"{_MODEL_NAME} not in {vault}/cache: ProxyError {_LEAK_MARKER}"
        raise EmbeddingModelUnavailableError(msg)

    return _raise


def _no_classifier(vault: Path) -> Callable[..., object]:
    """Return a ``run_classify`` stand-in with no reachable provider.

    Args:
        vault: The vault root, interpolated so a leak of the engine's
            remediation text is caught.

    Returns:
        A keyword-only stand-in that always raises.
    """

    def _raise(**_kwargs: object) -> object:
        """Fail the way an unreachable provider with no fallback does.

        Args:
            **_kwargs: The engine's arguments, unread.

        Raises:
            LLMProviderUnavailableError: Always.
        """
        detail = f"unreachable for {vault}: {_LEAK_MARKER}"
        raise LLMProviderUnavailableError("ollama", detail)

    return _raise


def _terminal_job(api: TestClient, path: str, body: dict[str, str]) -> str:
    """Queue one durable job and wait, bounded, for its terminal state.

    Args:
        api: The client.
        path: Which pipeline route to call.
        body: The long-method request.

    Returns:
        The terminal job's id.
    """
    accepted = api.post(path, json=body, headers=headers())
    assert accepted.status_code == _HTTP_ACCEPTED, accepted.text
    job_id: str = accepted.json()["job_id"]
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        state = api.get(f"/v1/jobs/{job_id}", headers=headers()).json()["state"]
        if state in {"succeeded", "failed"}:
            return job_id
        time.sleep(0.01)
    pytest.fail("pipeline job did not reach a terminal state")


def _stored_job(vault: Path, job_id: str) -> dict[str, Any]:
    """Return the raw private record of *job_id*, as written on disk.

    Args:
        vault: The vault root.
        job_id: The job's UUID.

    Returns:
        The decoded record.
    """
    path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


_JOBS: Final[list[Any]] = [
    pytest.param(
        LINKS_PATH,
        {"method": "embeddings"},
        _LINK_ENGINE,
        _no_embedding_model,
        f"refused: {EMBEDDING_MODEL_UNAVAILABLE_REASON}",
        id="links-embeddings",
    ),
    pytest.param(
        CLASSIFICATIONS_PATH,
        {"method": "llm"},
        _CLASSIFY_ENGINE,
        _no_classifier,
        f"refused: {LLM_PROVIDER_UNAVAILABLE_REASON}",
        id="classifications-llm",
    ),
]
"""Both durable job kinds, each with the engine fault that leaves it modelless."""


# --------------------------------------------------------------------------- #
# The published vocabulary
# --------------------------------------------------------------------------- #


def test_the_code_is_published_at_one_minor_in_both_vocabularies() -> None:
    """One wire spelling, one since-minor, on the job and in the envelope."""
    assert INFERENCE_UNAVAILABLE_SINCE_MINOR == _MINOR
    assert _MINOR in SUPPORTED_CONTRACT_MINORS
    assert JobFailureCode.INFERENCE_UNAVAILABLE.value == "inference_unavailable"
    assert ErrorCode.INFERENCE_UNAVAILABLE.value == "inference_unavailable"
    assert (
        JOB_FAILURE_CODE_SINCE_MINOR_BY_CODE[JobFailureCode.INFERENCE_UNAVAILABLE]
        == _MINOR
    )


def test_the_error_code_tells_a_client_to_stop_until_an_operator_acts() -> None:
    """Same status and disposition as ``unavailable``; its own fixed message.

    A wait cannot install a model or bring a pool live, so the disposition is
    never ``retry_with_backoff``. The message names no model, path or vendor.
    """
    code = ErrorCode.INFERENCE_UNAVAILABLE
    assert ERROR_STATUS[code] == _HTTP_UNAVAILABLE
    assert RETRY_POLICY[code] is RetryDisposition.RETRY_AFTER_OPERATOR_ACTION
    assert ERROR_MESSAGES[code] != ERROR_MESSAGES[ErrorCode.UNAVAILABLE]
    assert "{" not in ERROR_MESSAGES[code]


# --------------------------------------------------------------------------- #
# Durable jobs
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("path", "body", "engine", "fault", "reason"), _JOBS)
def test_a_job_with_no_inference_route_reads_inference_unavailable(
    api: TestClient,
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    body: dict[str, str],
    engine: str,
    fault: Callable[[Path], Callable[..., object]],
    reason: str,
) -> None:
    """A modelless pass publishes the code; the detail stays off the wire.

    The private record keeps the tool's fixed reason and the code. Neither it
    nor the public body carries the model name, the cache path or the loader's
    error, which ride only the operator log's traceback.
    """
    monkeypatch.setattr(engine, fault(vault))

    job_id = _terminal_job(api, path, body)
    polled = api.get(f"/v1/jobs/{job_id}", headers=headers(minor=_MINOR))

    assert polled.status_code == _HTTP_OK
    assert polled.json() == {
        "status": "ok",
        "job_id": job_id,
        "state": "failed",
        "result": None,
        "failure_code": "inference_unavailable",
    }
    record = _stored_job(vault, job_id)
    assert record["failure_reason"] == reason
    assert record["failure_code"] == "inference_unavailable"
    for text in (polled.text, json.dumps(record)):
        assert _LEAK_MARKER not in text
        assert _MODEL_NAME not in text
        assert str(vault) not in text


@pytest.mark.parametrize(
    ("minor", "served"),
    [
        (_MINOR, {"failure_code": "inference_unavailable"}),
        (_BELOW_MINOR, {"failure_code": None}),
        ("0.29", {"failure_code": None}),
        ("0.26", {"failure_code": None}),
        ("0.25", {}),
    ],
    ids=["0.41-code", "0.40-null", "0.29-null", "0.26-null", "0.25-absent"],
)
@pytest.mark.parametrize(("path", "body", "engine", "fault", "reason"), _JOBS)
def test_the_job_code_is_downgraded_below_its_minor(
    api: TestClient,
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    body: dict[str, str],
    engine: str,
    fault: Callable[[Path], Callable[..., object]],
    reason: str,
    minor: str,
    served: dict[str, str | None],
) -> None:
    """A caller whose vendored vocabulary lacks the code is served what it was.

    ``0.26`` to ``0.40`` consumers validate ``failure_code`` against a closed
    enum without the member, so they keep the ``null`` they always received;
    below ``0.26`` the key is absent. The stored record is the same whichever
    minor reads it.
    """
    monkeypatch.setattr(engine, fault(vault))

    job_id = _terminal_job(api, path, body)
    polled = api.get(f"/v1/jobs/{job_id}", headers=headers(minor=minor))

    assert polled.status_code == _HTTP_OK
    assert polled.json() == {
        "status": "ok",
        "job_id": job_id,
        "state": "failed",
        "result": None,
        **served,
    }
    assert _stored_job(vault, job_id)["failure_reason"] == reason


@pytest.mark.parametrize(
    "fixed", [EMBEDDING_MODEL_UNAVAILABLE_REASON, LLM_PROVIDER_UNAVAILABLE_REASON]
)
@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{fixed}", "inference_unavailable"),
        ("x {fixed}", None),
        ("{fixed} at /x", None),
        ("vendor said '{fixed}'", None),
    ],
    ids=["exact", "suffixed", "prefixed", "quoted"],
)
def test_the_job_code_is_matched_by_exact_equality_only(
    fixed: str, template: str, expected: str | None
) -> None:
    """Text that merely contains a fixed reason is vendor text and stays codeless."""
    raw = {"status": "refused", "reason": template.format(fixed=fixed)}
    assert pipeline_module._failure_code(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        {"status": "error", "reason": EMBEDDING_MODEL_UNAVAILABLE_REASON},
        {"reason": LLM_PROVIDER_UNAVAILABLE_REASON},
        {"status": "refused", "reason": [EMBEDDING_MODEL_UNAVAILABLE_REASON]},
    ],
    ids=["not-refused", "no-status", "non-str-reason"],
)
def test_only_a_tool_refusal_earns_the_job_code(raw: dict[str, Any]) -> None:
    """A fixed reason on anything but a structured refusal fails closed."""
    assert pipeline_module._failure_code(raw) is None


@pytest.mark.parametrize(
    ("minor", "served"),
    [(_MINOR, "inference_unavailable"), (_BELOW_MINOR, None), ("0.34", None)],
    ids=["0.41-code", "0.40-null", "0.34-null"],
)
def test_pipeline_status_serves_the_job_code_by_the_callers_minor(
    api: TestClient,
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    minor: str,
    served: str | None,
) -> None:
    """``GET /v1/pipeline/status`` lists the same job under the same rule.

    Its ``jobs`` rows carry the closed ``JobFailureCode`` too, so a ``0.34`` to
    ``0.40`` caller polling the dashboard read must not meet a member its
    vendored enum rejects.
    """
    monkeypatch.setattr(_LINK_ENGINE, _no_embedding_model(vault))
    job_id = _terminal_job(api, LINKS_PATH, {"method": "embeddings"})

    response = api.get(PIPELINE_STATUS_PATH, headers=headers(minor=minor))

    assert response.status_code == _HTTP_OK
    (job,) = (row for row in response.json()["jobs"] if row["job_id"] == job_id)
    assert job["state"] == "failed"
    assert job["failure_code"] == served


# --------------------------------------------------------------------------- #
# The synchronous link stages
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method", ["eddies", "threads"])
def test_a_synchronous_link_refusal_carries_the_code(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """The same condition, the same code, in the error envelope."""
    monkeypatch.setattr(_LINK_ENGINE, _no_embedding_model(vault))

    response = api.post(
        LINKS_PATH, json={"method": method}, headers=headers(minor=_MINOR)
    )

    assert response.status_code == _HTTP_UNAVAILABLE
    body = response.json()
    assert body["code"] == "inference_unavailable"
    assert body["message"] == ERROR_MESSAGES[ErrorCode.INFERENCE_UNAVAILABLE]
    assert set(body) == {"code", "message", "request_id"}
    assert "Retry-After" not in response.headers
    for leaked in (_LEAK_MARKER, _MODEL_NAME, str(vault)):
        assert leaked not in response.text


@pytest.mark.parametrize("minor", [_BELOW_MINOR, "0.29", "0.10"])
def test_an_earlier_minor_keeps_the_unavailable_it_always_received(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch, minor: str
) -> None:
    """A caller below 0.41 is served the envelope its minor published."""
    monkeypatch.setattr(_LINK_ENGINE, _no_embedding_model(vault))

    response = api.post(
        LINKS_PATH, json={"method": "eddies"}, headers=headers(minor=minor)
    )

    assert response.status_code == _HTTP_UNAVAILABLE
    body = response.json()
    assert body["code"] == "unavailable"
    assert body["message"] == ERROR_MESSAGES[ErrorCode.UNAVAILABLE]
    # The whole envelope its minor published: no new key, no advisory header.
    assert set(body) == {"code", "message", "request_id"}
    assert "Retry-After" not in response.headers
    assert "inference_unavailable" not in response.text


@pytest.mark.parametrize(
    ("minor", "expected"),
    [(_MINOR, "inference_unavailable"), (_BELOW_MINOR, "unavailable")],
)
def test_an_error_escaping_the_link_tool_is_the_same_refusal(
    api: TestClient,
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    minor: str,
    expected: str,
) -> None:
    """The handler's own catch serves what the tool's refusal would have."""
    monkeypatch.setattr(pipeline_module, "link_tool", _no_embedding_model(vault))

    response = api.post(
        LINKS_PATH, json={"method": "eddies"}, headers=headers(minor=minor)
    )

    assert response.status_code == _HTTP_UNAVAILABLE
    assert response.json()["code"] == expected
    assert _LEAK_MARKER not in response.text


def test_the_sync_mapping_is_exact_and_leaves_an_unreadable_vault_alone() -> None:
    """Only the embedding reason maps; ``unavailable`` keeps its own meaning."""
    assert (
        pipeline_refusal_code(EMBEDDING_MODEL_UNAVAILABLE_REASON)
        is ErrorCode.INFERENCE_UNAVAILABLE
    )
    assert (
        pipeline_refusal_code(f"x {EMBEDDING_MODEL_UNAVAILABLE_REASON}")
        is ErrorCode.INTERNAL_ERROR
    )


def test_an_unreadable_vault_is_still_plain_unavailable(tmp_path: Path) -> None:
    """A missing vault is not an inference fault and keeps ``unavailable``."""
    with client(vault_path=tmp_path / "absent") as api:
        response = api.post(
            LINKS_PATH, json={"method": "eddies"}, headers=headers(minor=_MINOR)
        )

    assert response.status_code == _HTTP_UNAVAILABLE
    assert response.json()["code"] == "unavailable"
