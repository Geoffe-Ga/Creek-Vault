"""``eddies`` and ``threads`` are durable, paced jobs on ``/v1`` (#2192).

Before contract 0.55 the two cluster stages ran on the request thread: a
``POST /v1/links {"method": "threads"}`` held the request open for the whole
pass, unpaced, so on a managed vault's shared core it spent the burst balance
and then starved every other request (incident 2026-11-29). From 0.55 a caller
is answered ``202`` with a job handle, the stage runs as a detached job under
the managed-vault :class:`~creek._pacing.CpuPacer` exactly as ``embeddings``
does, and ``GET /v1/jobs/{job_id}`` serves the same ``LinkResponse`` the
synchronous route returns. A caller declaring 0.54 or earlier is still served
synchronously, so a deployed client keeps working until it negotiates 0.55.

Every wait here is on an event or on the job's own task, never a sleep.
"""

from __future__ import annotations

import json
from functools import partial
from threading import Event
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import UUID

import pytest

from creek._pacing import CpuPacer
from creek_mcp.httpapi import pipeline as pipeline_module
from tests.v1_api_support import (
    LINKS_PATH,
    client,
    headers,
    seed_vault,
    settle_jobs,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from creek_mcp.httpapi.job_runtime import JobRuntime

_CLUSTER_STAGES: Final[tuple[str, ...]] = ("eddies", "threads")
"""The two link stages that move onto the job surface at 0.55."""

_OLDER_MINOR: Final[str] = "0.54"
"""The last minor whose callers are served the cluster stages synchronously."""

HTTP_OK: Final[int] = 200
HTTP_ACCEPTED: Final[int] = 202
HTTP_UNAVAILABLE: Final[int] = 503

_EVENT_WAIT_SECONDS: Final[float] = 10.0
"""Upper bound on an event wait; a correct run never comes near it."""


def _stage_success(method: str) -> dict[str, object]:
    """Return a cluster stage's success dict, as ``link_tool`` builds it.

    Args:
        method: ``"eddies"`` or ``"threads"``.

    Returns:
        Counts only, carrying both optional keys.
    """
    return {
        "status": "ok",
        "tier_ceiling": "open",
        "method": method,
        "fragment_count": 13,
        "link_count": 4,
        "largest_cluster_fragments": 5,
        "clusters_split": 1,
        "oversized_discarded": 2,
        "intimate_skipped": 0,
        "names_pending": 1,
    }


def _recording_tool(
    calls: list[dict[str, Any]],
) -> Callable[..., dict[str, object]]:
    """Return a ``link_tool`` stand-in that records its keyword arguments.

    Args:
        calls: Receives each call's keyword arguments.

    Returns:
        The stand-in.
    """

    def _tool(**kwargs: Any) -> dict[str, object]:
        calls.append(kwargs)
        return _stage_success(str(kwargs["method"]))

    return _tool


def _blocked_tool(started: Event, release: Event, **kwargs: Any) -> dict[str, object]:
    """Signal *started*, hold until *release*, then succeed.

    Args:
        started: Set once the stage is running.
        release: Awaited before the stage returns.
        **kwargs: ``link_tool``'s keyword arguments.

    Returns:
        The stage's success dict.
    """
    started.set()
    assert release.wait(timeout=_EVENT_WAIT_SECONDS)
    return _stage_success(str(kwargs["method"]))


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault."""
    return seed_vault(tmp_path / "vault")


@pytest.fixture(name="api")
def _api(vault: Path) -> Iterator[TestClient]:
    """Yield a client over an app serving *vault*, its loop running."""
    with client(vault_path=vault) as opened:
        yield opened


def _runtime(api: TestClient) -> JobRuntime:
    """Return the job runtime of the app *api* serves."""
    runtime: JobRuntime = cast("Starlette", api.app).state.pipeline_jobs
    return runtime


def _settled(api: TestClient, job_id: str, sent: Mapping[str, str]) -> dict[str, Any]:
    """Wait for every job task to end, then return the job's terminal status body.

    The wait is the shared :func:`~tests.v1_api_support.settle_jobs`, whose
    ``asyncio.wait`` yields to the loop on each turn. The ``asyncio.gather``
    loop this replaced did not yield once every task was done, as Python
    3.13's ``gather`` returns at once for done children, so a task's
    ``_release`` callback, queued with ``call_soon``, never ran and the loop
    spun forever.

    Args:
        api: The client, entered, so its event loop runs.
        job_id: The accepted job's handle.
        sent: Headers for the status read.

    Returns:
        The ``GET /v1/jobs/{job_id}`` body, asserted terminal.
    """
    settle_jobs(api)
    body: dict[str, Any] = api.get(f"/v1/jobs/{job_id}", headers=dict(sent)).json()
    assert body["state"] in {"succeeded", "failed"}
    return body


def _stored_job(vault: Path, job_id: str) -> dict[str, Any]:
    """Return the raw private record of *job_id*, as written on disk."""
    path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


@pytest.mark.parametrize("method", _CLUSTER_STAGES)
def test_a_current_caller_is_answered_with_a_job_handle(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """``202`` with an opaque handle; the record is a ``link`` job of *method*."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(pipeline_module, "link_tool", _recording_tool(calls))

    response = api.post(LINKS_PATH, json={"method": method}, headers=headers())

    assert response.status_code == HTTP_ACCEPTED, response.text
    body = response.json()
    assert body == {"status": "accepted", "job_id": body["job_id"], "state": "queued"}
    UUID(body["job_id"])
    _settled(api, body["job_id"], headers())
    record = _stored_job(vault, body["job_id"])
    assert (record["kind"], record["method"]) == ("link", method)
    assert [call["method"] for call in calls] == [method]


@pytest.mark.parametrize("method", _CLUSTER_STAGES)
def test_the_job_result_is_the_synchronous_link_response(
    api: TestClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """The job converges on the body the synchronous route answers, byte for byte."""
    monkeypatch.setattr(pipeline_module, "link_tool", _recording_tool([]))
    synchronous = api.post(
        LINKS_PATH, json={"method": method}, headers=headers(minor=_OLDER_MINOR)
    )
    accepted = api.post(LINKS_PATH, json={"method": method}, headers=headers())

    job = _settled(api, accepted.json()["job_id"], headers())

    assert synchronous.status_code == HTTP_OK
    assert job["state"] == "succeeded"
    assert job["result"] == synchronous.json()


@pytest.mark.parametrize("method", _CLUSTER_STAGES)
def test_an_older_caller_is_served_synchronously(
    api: TestClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A 0.54 caller gets its ``200`` on the request, and no job is started."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(pipeline_module, "link_tool", _recording_tool(calls))

    response = api.post(
        LINKS_PATH, json={"method": method}, headers=headers(minor=_OLDER_MINOR)
    )

    assert response.status_code == HTTP_OK
    assert response.json()["method"] == method
    assert len(calls) == 1
    assert not _runtime(api).active_job_ids


@pytest.mark.parametrize("method", _CLUSTER_STAGES)
def test_a_managed_vault_job_runs_under_the_cpu_pacer(
    api: TestClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """On a managed vault the stage is handed the job's ``CpuPacer``."""
    monkeypatch.setenv("CREEK_MANAGED_VAULT", "1")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(pipeline_module, "link_tool", _recording_tool(calls))

    accepted = api.post(LINKS_PATH, json={"method": method}, headers=headers())
    _settled(api, accepted.json()["job_id"], headers())

    assert len(calls) == 1
    assert isinstance(calls[0]["pacer"], CpuPacer)


@pytest.mark.parametrize("method", _CLUSTER_STAGES)
def test_a_cluster_job_holds_the_consumers_one_active_pass(
    api: TestClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A second long request while the stage runs is refused ``unavailable``."""
    started, release = Event(), Event()
    monkeypatch.setattr(
        pipeline_module, "link_tool", partial(_blocked_tool, started, release)
    )
    monkeypatch.setattr(pipeline_module, "OWN_JOB_WAIT_SECONDS", 0.0)

    first = api.post(LINKS_PATH, json={"method": method}, headers=headers())
    assert started.wait(timeout=_EVENT_WAIT_SECONDS)
    second = api.post(LINKS_PATH, json={"method": "embeddings"}, headers=headers())
    release.set()

    assert first.status_code == HTTP_ACCEPTED
    assert second.status_code == HTTP_UNAVAILABLE
    assert _settled(api, first.json()["job_id"], headers())["state"] == "succeeded"
