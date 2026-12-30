"""``POST /v1/stand-ins/reset`` (#2163): the owner's reset over ``/v1``.

Drives the real app in process over a fixture vault holding stand-in output,
model output and an owner note. No network, no model, no clock.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

import pytest

from creek_mcp.api.models import (
    CAPABILITY_SINCE_MINOR,
    STAND_IN_VOICE_PROFILES_SINCE_MINOR,
    Capability,
)
from tests.test_mcp_content_mutation import (
    _content_lock_held_elsewhere,
    _shorten_lock_wait,
)
from tests.test_stand_in_reset import (
    _keyword_praxis_page,
    _model_praxis_page,
    _rules_fragment,
    _voice_profile,
)
from tests.v1_api_support import (
    CAPABILITIES_PATH,
    CONSUMER,
    STRONG_TOKEN,
    client,
    headers,
    seed_vault,
    verifier,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from starlette.testclient import TestClient

RESET_PATH: Final[str] = "/v1/stand-ins/reset"
"""The route, spelled as a consumer would."""

_MINOR: Final[str] = "0.51"
"""The minor that first publishes ``stand-in-reset``, as a literal."""

_BELOW_MINOR: Final[str] = "0.50"
"""The newest minor whose vendored contract has no reset route."""

_HTTP_OK: Final[int] = 200
_HTTP_FORBIDDEN: Final[int] = 403
_HTTP_CONFLICT: Final[int] = 409
_HTTP_UNPROCESSABLE: Final[int] = 422
_HTTP_UNAVAILABLE: Final[int] = 503


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """A seeded vault with its marker, a rules fragment and two praxis pages."""
    root = seed_vault(tmp_path / "vault")
    (root / "00-Creek-Meta" / "creek_config.yaml").write_text(
        "vault_path: .\n", encoding="utf-8"
    )
    _rules_fragment(root)
    _keyword_praxis_page(root)
    _model_praxis_page(root)
    return root


@pytest.fixture(name="owner")
def _owner(vault: Path) -> Iterator[TestClient]:
    """A client over an app with one configured consumer: the owner."""
    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as opened:
        yield opened


def _post(api: TestClient, body: object, *, minor: str = _MINOR) -> tuple[int, dict]:
    """POST *body* to the route; return the status and decoded body."""
    response = api.post(
        RESET_PATH, content=json.dumps(body), headers=headers(minor=minor)
    )
    return response.status_code, response.json()


def _counts(body: dict) -> dict[str, tuple[int, int]]:
    """Return ``{category: (cleared, unverified)}`` from a response body."""
    return {c["category"]: (c["cleared"], c["unverified"]) for c in body["categories"]}


def test_dry_run_counts_without_changing_anything(
    owner: TestClient, vault: Path
) -> None:
    page = vault / "04-Praxis" / "Daily" / "morning.md"
    status, body = _post(owner, {"dry_run": True})
    assert status == _HTTP_OK
    assert body["status"] == "ok"
    assert body["dry_run"] is True
    counts = _counts(body)
    assert counts["classifications"] == (1, 0)
    assert counts["praxis-pages"] == (1, 0)
    assert list(counts) == [
        "classifications",
        "praxis-pages",
        "decisions",
        "paradoxes",
        "voice-lexicon",
        "rhetorical-patterns",
        "register-samples",
        "cluster-names",
    ]
    assert page.exists()


def test_apply_clears_and_a_second_apply_finds_nothing(
    owner: TestClient, vault: Path
) -> None:
    status, body = _post(owner, {"dry_run": False})
    assert status == _HTTP_OK
    assert body["dry_run"] is False
    assert _counts(body)["praxis-pages"] == (1, 0)
    assert not (vault / "04-Praxis" / "Daily" / "morning.md").exists()
    assert (vault / "04-Praxis" / "Seasonal" / "pledge.md").exists()
    status, body = _post(owner, {"dry_run": False})
    assert status == _HTTP_OK
    assert all(cleared == 0 for cleared, _ in _counts(body).values())


def test_keyword_voice_profiles_are_counted_and_cleared(
    owner: TestClient, vault: Path
) -> None:
    """Contract 0.68 names the category, just before the names it only lists."""
    profile = _voice_profile(vault)
    _status, preview = _post(owner, {"dry_run": True}, minor="0.68")
    assert STAND_IN_VOICE_PROFILES_SINCE_MINOR == "0.68"
    assert list(_counts(preview))[-2:] == ["voice-profiles", "cluster-names"]
    assert _counts(preview)["voice-profiles"] == (1, 0)
    assert profile.exists()
    _post(owner, {"dry_run": False}, minor="0.68")
    assert not profile.exists()
    _status, again = _post(owner, {"dry_run": False}, minor="0.68")
    assert _counts(again)["voice-profiles"] == (0, 0)


def test_a_caller_that_cannot_be_told_of_profiles_does_not_clear_them(
    owner: TestClient, vault: Path
) -> None:
    """Below 0.68 the answer and the effect are what they always were."""
    profile = _voice_profile(vault)
    for dry_run in (True, False):
        status, body = _post(owner, {"dry_run": dry_run}, minor="0.67")
        assert status == _HTTP_OK
        assert "voice-profiles" not in _counts(body)
    assert profile.exists()


def test_the_body_carries_no_path_or_id(owner: TestClient) -> None:
    _status, body = _post(owner, {"dry_run": True})
    text = json.dumps(body)
    assert "frag-rules" not in text
    assert "04-Praxis" not in text


@pytest.mark.parametrize(
    "body", [{}, {"dry_run": "yes"}, [], {"dry_run": True, "x": 1}]
)
def test_a_malformed_body_is_invalid_request(owner: TestClient, body: object) -> None:
    status, answer = _post(owner, body)
    assert status == _HTTP_UNPROCESSABLE
    assert answer["code"] == "invalid_request"


def test_only_the_sole_consumer_may_reset(vault: Path) -> None:
    page = vault / "04-Praxis" / "Daily" / "morning.md"
    with client(vault_path=vault) as shared:
        status, body = _post(shared, {"dry_run": False})
    assert status == _HTTP_FORBIDDEN
    assert body["code"] == "privacy_refused"
    assert page.exists()


def test_a_busy_vault_is_temporarily_unavailable(
    owner: TestClient, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shorten_lock_wait(monkeypatch, "creek.vault.mutations")
    with _content_lock_held_elsewhere(vault):
        status, body = _post(owner, {"dry_run": False})
    assert status == _HTTP_UNAVAILABLE
    assert body["code"] == "temporarily_unavailable"
    assert (vault / "04-Praxis" / "Daily" / "morning.md").exists()


def test_a_missing_vault_is_unavailable(tmp_path: Path) -> None:
    with client(
        vault_path=tmp_path / "absent",
        verifier=verifier({CONSUMER: (STRONG_TOKEN,)}),
    ) as api:
        status, body = _post(api, {"dry_run": True})
    assert status == _HTTP_UNAVAILABLE
    assert body["code"] == "unavailable"


def test_a_vault_without_its_config_marker_is_unavailable(tmp_path: Path) -> None:
    vault = seed_vault(tmp_path / "vault")
    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        status, body = _post(api, {"dry_run": True})
    assert status == _HTTP_UNAVAILABLE
    assert body["code"] == "unavailable"


def test_the_audit_records_dry_run_only(owner: TestClient, vault: Path) -> None:
    _post(owner, {"dry_run": True})
    log = (vault / "00-Creek-Meta" / "audit" / "mcp.jsonl").read_text("utf-8")
    entries = [json.loads(line) for line in log.splitlines() if line]
    reset = [e for e in entries if e.get("tool") == "creek.stand_ins.reset"]
    assert len(reset) == 1
    assert "frag-rules" not in json.dumps(reset)


def test_a_caller_below_the_minor_is_neither_told_nor_served(
    owner: TestClient,
) -> None:
    status, body = _post(owner, {"dry_run": True}, minor=_BELOW_MINOR)
    old = owner.get(CAPABILITIES_PATH, headers=headers(minor=_BELOW_MINOR)).json()
    new = owner.get(CAPABILITIES_PATH, headers=headers(minor=_MINOR)).json()
    assert status == _HTTP_CONFLICT
    assert body["code"] == "incompatible_version"
    assert "stand-in-reset" not in old["capabilities"]
    assert "stand-in-reset" in new["capabilities"]
    assert CAPABILITY_SINCE_MINOR[Capability.STAND_IN_RESET] == _MINOR
