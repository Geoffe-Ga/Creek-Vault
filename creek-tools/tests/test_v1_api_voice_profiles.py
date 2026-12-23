"""``POST /v1/voice-profiles``: a managed vault's voice pass, as a job (#2153).

A managed vault has no operator shell, so until this route its ``07-Voice/``
stayed empty: the voice report was reachable only from ``creek report --type
voice``. The route queues the same two halves that command runs — profiles and
register samples, pruning included — and the caller reads the outcome on
``GET /v1/jobs/{job_id}`` like any other pipeline job, in counts alone.

The happy-path tests drive real fixture vaults end to end; only the
contention, refusal and fault tests replace the pass, and they replace it
*below* the tool so the tool's own translation stays under test.

Since #2161 (contract 0.50) a model judges the pass. Every test here has a
configured fake model unless it removes it; the route honours the writer's
relayed key from 0.50, and a pass no model could judge fails
``inference_unavailable`` after writing its measurements.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek._fslock import VaultLockTimeoutError, vault_lock
from creek.classify.llm.providers import RequestKeyRejectedError
from creek.link import cluster_names
from creek.link.cluster_names import NamingRoute
from creek.vault.mutations import content_mutation_lock_path
from creek_mcp.access_log import ACCESS_LOG_RELPATH
from creek_mcp.api.models import (
    CAPABILITY_SINCE_MINOR,
    CONTRACT_MINOR,
    PIPELINE_VOICE_JOBS_SINCE_MINOR,
    Capability,
    minor_at_least,
)
from creek_mcp.api.routes import ROUTES
from creek_mcp.httpapi import pipeline as pipeline_module
from creek_mcp.tools import voice_profiles as voice_profiles_module
from creek_mcp.tools.voice_profiles import (
    CONFIG_UNAVAILABLE_PREFIX,
    TOOL_NAME,
    voice_profiles_tool,
)
from tests.generate.voice_model import FakeVoiceModel
from tests.v1_api_support import (
    CAPABILITIES_PATH,
    PIPELINE_STATUS_PATH,
    client,
    headers,
    seed_vault,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from starlette.testclient import TestClient

    from creek.classify.llm.request_key import RequestKey

VOICE_PROFILES_PATH: Final[str] = "/v1/voice-profiles"
"""The route under test, spelled as a consumer would."""

_MINOR: Final[str] = "0.45"
"""The minor that first publishes ``voice-profiles``, as a literal."""

_BELOW_MINOR: Final[str] = "0.44"
"""The newest minor whose vendored contract has no such route."""

_HTTP_OK: Final[int] = 200
_HTTP_ACCEPTED: Final[int] = 202
_HTTP_CONFLICT: Final[int] = 409
_HTTP_UNAVAILABLE: Final[int] = 503

_SAMPLES: Final[tuple[str, ...]] = ("07-Voice", "Register-Samples")
"""Vault-relative location of the persisted register samples."""

_INTIMATE_MARKER: Final[str] = "zz-intimate-2153"
"""Planted in the intimate fragment's id and body; must never be copied."""

_LEAK_MARKER: Final[str] = "LEAK-MARKER-2153"
"""Planted in an injected fault; must never reach a caller or a record."""

_PASS: Final[str] = "creek_mcp.tools.voice_profiles.run_voice_pass"
"""The pass the tool calls, patched below the tool for the fault tests."""


_KEYED_MINOR: Final[str] = "0.50"
"""The minor from which the route honours a relayed key (#2161)."""

_PROVIDER_HEADERS: Final[dict[str, str]] = {
    "X-Creek-Provider": "anthropic",
    "X-Creek-Provider-Key": "sk-ant-test-2161",
}
"""A well-formed relayed key pair."""

_HTTP_UNPROCESSABLE: Final[int] = 422


@pytest.fixture(autouse=True)
def _judged(voice_model: FakeVoiceModel) -> FakeVoiceModel:
    """Give the vault a configured (fake) voice model unless a test removes it."""
    return voice_model


def _no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the vault's configured model away again."""
    monkeypatch.setattr(cluster_names, "_configured_route", lambda _cfg, _admit: None)


def _body(marker: str) -> str:
    """Return a distinctive multi-sentence exemplar body carrying *marker*."""
    return (
        f"{marker} the creek of thought flows gently downstream. "
        "It gathers what it passes and it carries the sediment on. "
    ) * 20


def _fragment(vault: Path, frag_id: str, *, tier: str = "personal") -> Path:
    """Write one exemplar-eligible confessional fragment."""
    folder = vault / "01-Fragments" / "Journal"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{frag_id}.md"
    target.write_text(
        f'---\ntype: fragment\nid: "{frag_id}"\ntitle: "Title {frag_id}"\n'
        "source:\n  platform: journal\n  author: self\n"
        "frequency:\n  primary: F5\n"
        "wavelength:\n  phase: rising\n  mode: express\n"
        "voice:\n  voice_register: confessional\n  confidence: conviction\n"
        f"privacy_tier: {tier}\n---\n{_body(frag_id)}\n",
        encoding="utf-8",
    )
    return target


def _copies(vault: Path) -> list[str]:
    """Return the confessional sample filenames, minus the summary."""
    folder = vault.joinpath(*_SAMPLES, "confessional")
    if not folder.is_dir():
        return []
    return sorted(p.name for p in folder.glob("*.md") if p.name != "_Summary.md")


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault."""
    return seed_vault(tmp_path / "vault")


@pytest.fixture(name="api")
def _api(vault: Path) -> Iterator[TestClient]:
    """Yield a client over an app serving *vault*."""
    with client(vault_path=vault) as opened:
        yield opened


def _terminal(api: TestClient, *, ceiling: str | None = None) -> dict[str, Any]:
    """Queue one voice pass and poll it, bounded, to a terminal state."""
    accepted = api.post(VOICE_PROFILES_PATH, headers=headers(ceiling=ceiling))
    assert accepted.status_code == _HTTP_ACCEPTED, accepted.text
    job_id: str = accepted.json()["job_id"]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        body: dict[str, Any] = api.get(f"/v1/jobs/{job_id}", headers=headers()).json()
        if body["state"] in {"succeeded", "failed"}:
            return body
        time.sleep(0.01)
    pytest.fail("voice job did not reach a terminal state")


def _stored(vault: Path, job_id: str) -> dict[str, Any]:
    """Return the raw private record of *job_id*."""
    path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


# --------------------------------------------------------------------------- #
# The happy path, end to end
# --------------------------------------------------------------------------- #


def test_the_pass_fills_07_voice_and_reports_counts_only(
    api: TestClient, vault: Path
) -> None:
    """Profiles and samples are written; the result names none of them."""
    for index in range(3):
        _fragment(vault, f"frag-{index}")

    terminal = _terminal(api, ceiling="personal")

    assert terminal == {
        "status": "ok",
        "job_id": terminal["job_id"],
        "state": "succeeded",
        "result": {
            "status": "ok",
            "tier_ceiling": "personal",
            "profiles": 1,
            "samples_written": 3,
            "samples_removed": 0,
        },
        "failure_code": None,
    }
    assert (vault / "07-Voice" / "confessional-profile.md").is_file()
    assert _copies(vault) == ["frag-0.md", "frag-1.md", "frag-2.md"]
    record = json.dumps(_stored(vault, terminal["job_id"]))
    assert "frag-" not in json.dumps(terminal)
    assert "frag-" not in record


def test_a_sample_whose_fragment_left_is_removed_and_counted(
    api: TestClient, vault: Path
) -> None:
    """The deleting half runs on ``/v1`` exactly as it does in the CLI."""
    _fragment(vault, "keep")
    dropped = _fragment(vault, "drop")
    _terminal(api, ceiling="personal")
    dropped.unlink()

    terminal = _terminal(api, ceiling="personal")

    assert terminal["result"]["samples_removed"] == 1
    assert terminal["result"]["samples_written"] == 1
    assert _copies(vault) == ["keep.md"]


def test_an_intimate_fragment_never_becomes_a_sample_through_this_route(
    api: TestClient, vault: Path
) -> None:
    """INTIMATE stays out of ``07-Voice`` entirely, whatever the caller asks."""
    _fragment(vault, "open-ctl", tier="open")
    _fragment(vault, _INTIMATE_MARKER, tier="intimate")

    terminal = _terminal(api, ceiling="personal")

    assert terminal["state"] == "succeeded"
    assert _copies(vault) == ["open-ctl.md"]
    for path in (vault / "07-Voice").rglob("*"):
        if path.is_file():
            assert _INTIMATE_MARKER not in path.read_text(encoding="utf-8"), path


def test_the_callers_ceiling_is_the_corpus_ceiling(
    api: TestClient, vault: Path
) -> None:
    """An ``open`` caller's pass neither profiles nor copies a personal note."""
    _fragment(vault, "open-one", tier="open")
    _fragment(vault, "personal-one", tier="personal")

    terminal = _terminal(api)

    assert terminal["result"]["tier_ceiling"] == "open"
    assert terminal["result"]["samples_written"] == 1
    assert _copies(vault) == ["open-one.md"]


def test_an_empty_vault_succeeds_with_zeroes(api: TestClient, vault: Path) -> None:
    """Nothing to profile is a success, not an error."""
    terminal = _terminal(api)

    assert terminal["state"] == "succeeded"
    assert terminal["result"] == {
        "status": "ok",
        "tier_ceiling": "open",
        "profiles": 0,
        "samples_written": 0,
        "samples_removed": 0,
    }
    assert not (vault / "07-Voice" / "Register-Samples").exists()


def test_the_pass_is_audited_without_naming_a_fragment(
    api: TestClient, vault: Path
) -> None:
    """One audit entry, under the tool's name, carrying no fragment id."""
    _fragment(vault, "audited")

    _terminal(api, ceiling="personal")

    entries = [
        json.loads(line)
        for path in (vault / "00-Creek-Meta" / "audit").rglob("*")
        if path.is_file() and path.name != ACCESS_LOG_RELPATH.name
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("{")
    ]
    ours = [entry for entry in entries if entry.get("tool") == TOOL_NAME]
    assert len(ours) == 1
    assert "audited" not in json.dumps(ours)


# --------------------------------------------------------------------------- #
# Contention, refusals and faults
# --------------------------------------------------------------------------- #


def _raising(exc: BaseException) -> Callable[..., object]:
    """Return a stand-in for the pass that raises *exc*."""

    def _raise(*_args: object, **_kwargs: object) -> object:
        """Raise the injected fault.

        Raises:
            BaseException: *exc*, always.
        """
        raise exc

    return _raise


def test_the_pass_holds_the_content_mutation_lock(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the pass runs, no other writer can take the content lock."""
    seen: list[bool] = []

    def _probe(vault_path: Path, **_kwargs: object) -> object:
        """Try the content lock without waiting, then fail as a lock would."""
        try:
            with vault_lock(content_mutation_lock_path(vault_path), timeout=0):
                seen.append(False)
        except VaultLockTimeoutError:
            seen.append(True)
        raise VaultLockTimeoutError(_LEAK_MARKER)

    monkeypatch.setattr(_PASS, _probe)

    voice_profiles_tool(
        vault_path=vault,
        privacy_tier_ceiling=pipeline_module.TierCeiling.OPEN,
        consumer="test",
    )

    assert seen == [True]


def test_lock_contention_fails_the_job_busy(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer holding the vault is ``busy``: resubmit (#2075)."""
    monkeypatch.setattr(_PASS, _raising(VaultLockTimeoutError(_LEAK_MARKER)))

    terminal = _terminal(api)

    assert terminal["state"] == "failed"
    assert terminal["result"] is None
    assert terminal["failure_code"] == "busy"
    record = _stored(vault, terminal["job_id"])
    assert record["failure_reason"] == "refused: vault content mutation busy"
    assert _LEAK_MARKER not in json.dumps(record)


def test_an_engine_fault_is_a_codeless_failure_that_narrates_nothing(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected fault fails the job; its message stays out of the record."""
    monkeypatch.setattr(_PASS, _raising(RuntimeError(_LEAK_MARKER)))

    terminal = _terminal(api)

    assert terminal["state"] == "failed"
    assert terminal["failure_code"] is None
    record = _stored(vault, terminal["job_id"])
    assert record["failure_reason"] == "exception: RuntimeError"
    assert _LEAK_MARKER not in json.dumps(record)


def test_an_unloadable_config_is_refused_by_type_name(vault: Path) -> None:
    """A broken vault config writes and audits nothing."""
    config = vault / "00-Creek-Meta" / "creek_config.yaml"
    config.write_text("vault_path: [unclosed\n", encoding="utf-8")

    result = voice_profiles_tool(
        vault_path=vault,
        privacy_tier_ceiling=pipeline_module.TierCeiling.OPEN,
        consumer="test",
    )

    assert result["status"] == "refused"
    assert str(result["reason"]).startswith(CONFIG_UNAVAILABLE_PREFIX)
    assert not (vault / "07-Voice").exists()


def test_a_consumer_cannot_fan_out_a_second_vault_pass(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second pass while the first runs is the static ``unavailable``."""
    from threading import Event

    started, release = Event(), Event()

    def _held(*_args: object, **_kwargs: object) -> dict[str, object]:
        """Hold the first pass open until the second request is answered."""
        started.set()
        assert release.wait(timeout=10.0)
        return {"status": "refused", "reason": "late"}

    monkeypatch.setattr(pipeline_module, "voice_profiles_tool", _held)
    monkeypatch.setattr(pipeline_module, "OWN_JOB_WAIT_SECONDS", 0.0)
    first = api.post(VOICE_PROFILES_PATH, headers=headers())
    assert first.status_code == _HTTP_ACCEPTED
    assert started.wait(timeout=10.0)
    try:
        second = api.post(VOICE_PROFILES_PATH, headers=headers())
    finally:
        release.set()

    assert second.status_code == _HTTP_UNAVAILABLE
    assert second.json()["code"] == "unavailable"


# --------------------------------------------------------------------------- #
# The published contract
# --------------------------------------------------------------------------- #


def test_the_capability_is_published_at_0_45() -> None:
    """``voice-profiles`` is the fourteenth capability, served from 0.45."""
    assert Capability.VOICE_PROFILES.value == "voice-profiles"
    assert CAPABILITY_SINCE_MINOR[Capability.VOICE_PROFILES] == _MINOR
    assert minor_at_least(CONTRACT_MINOR, _MINOR)


def test_the_route_publishes_the_request_key_headers() -> None:
    """A model judges the pass, so the writer's key is accepted (#2161)."""
    (spec,) = (spec for spec in ROUTES if spec.path == VOICE_PROFILES_PATH)

    assert spec.method == "POST"
    assert spec.accepts_request_key is True
    assert spec.request_model is None


def test_a_caller_below_the_minor_is_neither_told_nor_served(
    api: TestClient,
) -> None:
    """A ``0.44`` caller cannot reach the route and is not told it exists."""
    refused = api.post(VOICE_PROFILES_PATH, headers=headers(minor=_BELOW_MINOR))
    old = api.get(CAPABILITIES_PATH, headers=headers(minor=_BELOW_MINOR)).json()
    new = api.get(CAPABILITIES_PATH, headers=headers(minor=_MINOR)).json()

    assert refused.status_code == _HTTP_CONFLICT
    assert "voice-profiles" not in old["capabilities"]
    assert "voice-profiles" in new["capabilities"]


def test_a_finished_voice_job_is_a_pipeline_status_row(
    api: TestClient, vault: Path
) -> None:
    """Its owner sees it listed, unless their minor cannot name it (#2359)."""
    _fragment(vault, "listed")
    _terminal(api, ceiling="personal")

    def _listed(minor: str) -> list[tuple[str, str, str]]:
        status = api.get(PIPELINE_STATUS_PATH, headers=headers(minor=minor))
        assert status.status_code == _HTTP_OK, status.text
        return [(j["kind"], j["method"], j["state"]) for j in status.json()["jobs"]]

    assert _listed(PIPELINE_VOICE_JOBS_SINCE_MINOR) == [("voice", "voice", "succeeded")]
    assert _listed("0.61") == []


# --------------------------------------------------------------------------- #
# The model judges (#2161, contract 0.50)
# --------------------------------------------------------------------------- #


def _post(api: TestClient, extra: dict[str, str], minor: str) -> dict[str, Any]:
    """Queue one voice pass with *extra* headers and poll it to a terminal state."""
    accepted = api.post(
        VOICE_PROFILES_PATH,
        headers={**headers(minor=minor, ceiling="personal"), **extra},
    )
    assert accepted.status_code == _HTTP_ACCEPTED, accepted.text
    job_id: str = accepted.json()["job_id"]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        body: dict[str, Any] = api.get(f"/v1/jobs/{job_id}", headers=headers()).json()
        if body["state"] in {"succeeded", "failed"}:
            return body
        time.sleep(0.01)
    pytest.fail("voice job did not reach a terminal state")


def test_with_no_model_the_job_fails_inference_unavailable_after_measuring(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The measurements are written; no sample is chosen; the job says why."""
    _no_model(monkeypatch)
    _fragment(vault, "alone")

    body = _terminal(api, ceiling="personal")

    assert body["state"] == "failed"
    assert body["failure_code"] == "inference_unavailable"
    assert body["result"] is None
    profile = vault / "07-Voice" / "confessional-profile.md"
    assert "judged: false" in profile.read_text(encoding="utf-8")
    assert _copies(vault) == []
    record = _stored(vault, body["job_id"])
    assert record["failure_reason"] == "refused: no model available to judge the voice"


def test_a_failed_model_call_fails_the_job_without_a_code(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient model failure is not ``inference_unavailable``."""
    from tests.generate.voice_model import install_configured_model

    install_configured_model(monkeypatch, FakeVoiceModel(error=RuntimeError("x")))
    _fragment(vault, "alone")

    body = _terminal(api, ceiling="personal")

    assert body["state"] == "failed"
    assert body["failure_code"] is None


def _capture_relayed_key(
    monkeypatch: pytest.MonkeyPatch, model: FakeVoiceModel
) -> list[RequestKey | None]:
    """Record the key each pass receives, routing it to *model* when present."""
    seen: list[RequestKey | None] = []

    def routes(request_key: RequestKey | None) -> tuple[NamingRoute, ...]:
        seen.append(request_key)
        if request_key is None:
            return ()
        return (NamingRoute(provider=model, provider_name="anthropic"),)

    monkeypatch.setattr(voice_profiles_module, "relayed_key_routes", routes)
    return seen


def test_the_relayed_key_judges_the_pass_from_0_50(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key rides to the worker and its route is asked first."""
    _no_model(monkeypatch)
    keyed = FakeVoiceModel()
    seen = _capture_relayed_key(monkeypatch, keyed)
    _fragment(vault, "one")

    body = _post(api, _PROVIDER_HEADERS, _KEYED_MINOR)

    assert body["state"] == "succeeded", body
    assert [key.provider if key else None for key in seen] == ["anthropic"]
    assert keyed.ranking_prompts
    assert _copies(vault) == ["one.md"]
    record = json.dumps(_stored(vault, body["job_id"]))
    assert "sk-ant-test-2161" not in record


def test_a_caller_below_0_50_has_the_key_ignored(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``0.49`` caller's headers never reach the pass."""
    seen = _capture_relayed_key(monkeypatch, FakeVoiceModel())
    _fragment(vault, "one")

    body = _post(api, _PROVIDER_HEADERS, "0.49")

    assert body["state"] == "succeeded", body
    assert seen == [None]


def test_a_malformed_key_pair_is_invalid_request(api: TestClient) -> None:
    """One header without the other is ``422``, echoing neither."""
    refused = api.post(
        VOICE_PROFILES_PATH,
        headers={**headers(minor=_KEYED_MINOR), "X-Creek-Provider": "anthropic"},
    )

    assert refused.status_code == _HTTP_UNPROCESSABLE
    assert "anthropic" not in refused.text


def test_a_rejected_key_fails_the_job_request_key_rejected(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vendor refusing the writer's key is the remedy-bearing code."""
    _capture_relayed_key(
        monkeypatch, FakeVoiceModel(error=RequestKeyRejectedError("refused"))
    )
    _fragment(vault, "one")

    body = _post(api, _PROVIDER_HEADERS, _KEYED_MINOR)

    assert body["state"] == "failed"
    assert body["failure_code"] == "request_key_rejected"
