"""``POST /v1/classifications`` scoped to the caller's own journal entries (#2182).

Contract 0.40 lets a caller name up to :data:`MAX_SCOPED_JOURNAL_IDS` of its
**own** journal ``external_id``s. The pass then visits only the fragments those
entries became, resolved through the journal ledger, and walks no other part of
``01-Fragments``. Before it, a consumer that wanted the one entry its writer
just finished classified had to pay for a whole-corpus walk under the content
lock: on a 13k-fragment managed vault that blocked an upload (incident
2026-11-29).

What the selector must *not* become is an enumeration primitive. It addresses
only journal identities inside the caller's own consumer namespace, an id that
resolves to nothing is skipped without a word, and the response stays counts
only, so a caller learns nothing it did not already know.

Every pass here is an ``llm`` job, the only classification method since
contract 0.42 (#2156), run on the deterministic
:class:`tests.v1_api_support.FakeModel`.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest

from creek.audit.stage_log import stage_log_path
from creek_mcp.api.models import (
    CLASSIFICATION_SCOPE_SINCE_MINOR,
    MAX_SCOPED_JOURNAL_IDS,
    minor_at_least,
)
from creek_mcp.httpapi import pipeline as pipeline_module
from tests.v1_api_support import (
    CLASSIFICATIONS_PATH,
    OTHER_TOKEN,
    classify_over_v1,
    client,
    headers,
    install_fake_model,
    seed_vault,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from starlette.testclient import TestClient

HTTP_OK: Final[int] = 200
HTTP_ACCEPTED: Final[int] = 202
HTTP_UNPROCESSABLE: Final[int] = 422

_SIGNAL_BODY: Final[str] = (
    "The team took power and dominance and control and conquest of the release, "
    "and the mood is emerging, building, growing week over week.\n"
)
"""Ordinary journal prose; what it is classified as is the fake model's call."""

_BELOW_SCOPE_MINOR: Final[str] = "0.39"
"""The last minor that published no scope, spelled as a consumer would send it."""


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault."""
    return seed_vault(tmp_path / "vault")


@pytest.fixture(autouse=True)
def _model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every classification in this module on the fake model."""
    install_fake_model(monkeypatch)


@pytest.fixture(name="api")
def _api(vault: Path) -> Iterator[TestClient]:
    """Yield a client over an app serving *vault*, with two consumers configured."""
    with client(vault_path=vault) as opened:
        yield opened


def _put_entry(api: TestClient, external_id: str, *, token: str | None = None) -> None:
    """Write one journal entry over ``/v1`` as the primary (or another) consumer."""
    request_headers = (
        headers(ceiling="personal")
        if token is None
        else headers(token=token, ceiling="personal")
    )
    response = api.put(
        f"/v1/journal-entries/{external_id}",
        json={"content": _SIGNAL_BODY, "tier": "personal"},
        headers=request_headers,
    )
    assert response.status_code == HTTP_OK, response.text


def _classified_methods(vault: Path) -> dict[str, object]:
    """Map each fragment's source file (or title) to its classification stamp."""
    stamps: dict[str, object] = {}
    for path in sorted((vault / "01-Fragments").rglob("*.md")):
        post = frontmatter.load(str(path))
        source = post.get("source")
        staged = source.get("original_file") if isinstance(source, dict) else None
        key = str(staged or post.get("title") or path.stem)
        stamps[key] = post.get("classification_method")
    return stamps


def _stamp_of(vault: Path, needle: str) -> object:
    """Return the classification stamp of the one fragment keyed by *needle*."""
    matches = [v for k, v in _classified_methods(vault).items() if needle in k]
    assert len(matches) == 1, _classified_methods(vault)
    return matches[0]


def _write_unscoped_fragment(vault: Path, name: str, body: str) -> Path:
    """Write a fragment no journal entry owns, straight to disk."""
    notes = vault / "01-Fragments" / "Notes"
    notes.mkdir(parents=True, exist_ok=True)
    target = notes / f"{name}.md"
    target.write_text(
        frontmatter.dumps(
            frontmatter.Post(
                content=body,
                type="fragment",
                id=f"frag-{name}",
                title=name,
                privacy_tier="personal",
                source={"platform": "markdown", "author": "self"},
            )
        ),
        encoding="utf-8",
    )
    return target


def _scoped(ids: list[str], *, method: str = "llm") -> dict[str, Any]:
    """Return a scoped classification body."""
    return {"method": method, "journal_external_ids": ids}


def _stored_after_success(api: TestClient, vault: Path, job_id: str) -> dict[str, Any]:
    """Poll one job to ``succeeded`` (bounded) and return its raw private record.

    Read as bytes rather than through the jobs module, so a reader that
    defaulted a missing field could not make an assertion pass.
    """
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        state = api.get(f"/v1/jobs/{job_id}", headers=headers()).json()["state"]
        if state == "succeeded":
            path = vault / "00-Creek-Meta" / "State" / "jobs" / f"{job_id}.json"
            loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            return loaded
        assert state != "failed"
        time.sleep(0.01)
    pytest.fail("scoped job did not succeed")


def test_the_scope_is_published_at_contract_0_40() -> None:
    """The field's floor is the minor after the last one that lacked it."""
    assert CLASSIFICATION_SCOPE_SINCE_MINOR == "0.40"
    assert not minor_at_least(_BELOW_SCOPE_MINOR, CLASSIFICATION_SCOPE_SINCE_MINOR)


def test_a_scoped_pass_classifies_only_the_named_entry(
    api: TestClient, vault: Path
) -> None:
    """The named entry is stamped; its sibling entry and a plain fragment are not."""
    _put_entry(api, "1001")
    _put_entry(api, "1002")
    _write_unscoped_fragment(vault, "loose", _SIGNAL_BODY)

    body = classify_over_v1(api, {"journal_external_ids": ["1001"]})["result"]

    assert body["total"] == 1
    assert body["classified"] == 1
    assert body["complete"] is True
    assert _stamp_of(vault, "1001") == "llm"
    assert _stamp_of(vault, "1002") is None
    assert _stamp_of(vault, "loose") is None


def test_a_scoped_pass_never_parses_the_rest_of_the_corpus(
    api: TestClient, vault: Path
) -> None:
    """An unreadable fragment elsewhere cannot make a scoped pass incomplete.

    The whole-corpus pass reports such a file as an error (``complete: false``),
    so a scoped pass that stays ``complete`` is one that never opened it.
    """
    _put_entry(api, "1001")
    broken = vault / "01-Fragments" / "Notes"
    broken.mkdir(parents=True, exist_ok=True)
    (broken / "broken.md").write_text(
        "---\n: : not yaml [\n---\nbody\n", encoding="utf-8"
    )

    whole = classify_over_v1(api)["result"]
    scoped = classify_over_v1(api, {"journal_external_ids": ["1001"]})["result"]

    assert whole["complete"] is False
    assert scoped["complete"] is True
    assert scoped["total"] == 1


def test_an_unknown_id_is_skipped_without_a_word(api: TestClient) -> None:
    """An id that resolves to nothing answers the same counts-only shape, at zero."""
    _put_entry(api, "1001")

    body = classify_over_v1(api, {"journal_external_ids": ["9999"]})["result"]

    assert body["total"] == 0
    assert body["classified"] == 0
    assert body["complete"] is True


def test_another_consumers_entry_is_out_of_reach(api: TestClient, vault: Path) -> None:
    """Equal external-id text in another consumer's namespace is not addressable."""
    _put_entry(api, "1001", token=OTHER_TOKEN)

    body = classify_over_v1(api, {"journal_external_ids": ["1001"]})["result"]

    assert body["total"] == 0
    assert _stamp_of(vault, "1001") is None


def test_a_scoped_pass_appends_no_vault_wide_stage_line(
    api: TestClient, vault: Path
) -> None:
    """Only a whole-corpus pass may tell the pipeline status it covered the vault."""
    _put_entry(api, "1001")
    log = stage_log_path(vault)

    classify_over_v1(api, {"journal_external_ids": ["1001"]})
    assert not log.exists() or log.read_text(encoding="utf-8") == ""

    classify_over_v1(api)
    assert log.read_text(encoding="utf-8").strip() != ""


def test_a_caller_below_the_scope_minor_cannot_send_it(api: TestClient) -> None:
    """A 0.39 caller sending the field is refused; its unscoped body is still served."""
    scoped = api.post(
        CLASSIFICATIONS_PATH,
        json=_scoped(["1001"]),
        headers=headers(minor=_BELOW_SCOPE_MINOR),
    )
    unscoped = classify_over_v1(api, request_headers=headers(minor=_BELOW_SCOPE_MINOR))

    assert scoped.status_code == HTTP_UNPROCESSABLE
    assert scoped.json()["code"] == "invalid_request"
    assert unscoped["state"] == "succeeded"


@pytest.mark.parametrize(
    "ids",
    [
        [],
        [str(n) for n in range(MAX_SCOPED_JOURNAL_IDS + 1)],
        [""],
        ["a\x00b"],
    ],
    ids=["empty", "too-many", "blank-id", "control-character"],
)
def test_an_inadmissible_scope_is_invalid(api: TestClient, ids: list[str]) -> None:
    """An empty, oversized or unaddressable scope is a malformed request."""
    response = api.post(CLASSIFICATIONS_PATH, json=_scoped(ids), headers=headers())

    assert response.status_code == HTTP_UNPROCESSABLE
    assert response.json()["code"] == "invalid_request"


def test_a_scoped_llm_job_carries_its_fragments_to_the_worker(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The durable job runs over the resolved fragments and records them.

    Recorded so a job reclaimed after a restart keeps its scope.
    """
    _put_entry(api, "1001")
    seen: list[object] = []

    def _capture(**kwargs: object) -> dict[str, object]:
        seen.append(kwargs.get("fragment_ids"))
        return {
            "status": "ok",
            "tier_ceiling": "open",
            "total": 1,
            "classified": 1,
            "preserved_manual": 0,
            "preserved_llm": 0,
            "privacy_tiers_assigned": 0,
            "retiered": 0,
            "praxis_marked": 0,
            "tags_extracted": 0,
            "llm_call_failed": 0,
            "errors": [],
        }

    monkeypatch.setattr(pipeline_module, "classify_tool", _capture)

    accepted = api.post(
        CLASSIFICATIONS_PATH, json=_scoped(["1001"], method="llm"), headers=headers()
    )
    assert accepted.status_code == HTTP_ACCEPTED
    record = _stored_after_success(api, vault, accepted.json()["job_id"])

    assert record["fragment_ids"] is not None
    assert len(record["fragment_ids"]) == 1
    assert seen == [tuple(record["fragment_ids"])]


def test_an_unscoped_llm_job_still_walks_the_whole_corpus(
    api: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default body, the one a consumer writes first, keeps its whole-vault pass."""
    seen: list[object] = []

    def _capture(**kwargs: object) -> dict[str, object]:
        seen.append(kwargs.get("fragment_ids", "absent"))
        return {
            "status": "ok",
            "tier_ceiling": "open",
            "total": 0,
            "classified": 0,
            "preserved_manual": 0,
            "preserved_llm": 0,
            "privacy_tiers_assigned": 0,
            "retiered": 0,
            "praxis_marked": 0,
            "tags_extracted": 0,
            "llm_call_failed": 0,
            "errors": [],
        }

    monkeypatch.setattr(pipeline_module, "classify_tool", _capture)

    accepted = api.post(CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers())
    record = _stored_after_success(api, vault, accepted.json()["job_id"])

    assert "fragment_ids" not in record or record["fragment_ids"] is None
    assert seen == [None]
