"""Operator grants: the one sanctioned way an operator reads a vault (#2213).

A grant is an agent access token whose ``client_id`` carries the reserved
``operator-grant:`` prefix. The vault accepts it only with a reason from a
closed set, a lifetime of at most 24 hours, the read profile and nothing else,
and a revocation check; every call under it lands in the access log as the
grant, with its reason. Tokens are minted locally and the revocation cache runs
on an injected clock; no network.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek_mcp import server as server_mod
from creek_mcp.access_log import ACCESS_LOG_RELPATH, canonical_line, verify_access_log
from creek_mcp.operator_grants import (
    MAX_OPERATOR_GRANT_SECONDS,
    OPERATOR_GRANT_PREFIX,
    OperatorGrantReason,
    claims_operator_grant,
)
from creek_mcp.policy import TOOL_GRANTS, Grant, Transport, granted_by_scopes
from creek_mcp.remote_auth import ConsumerTokenVerifier
from creek_mcp.server import build_server
from tests.agent_token_support import (
    AGENT_SUBJECT,
    FakeClock,
    FakeTokenStatus,
    agent_verifier,
    mint,
    revocation_cache,
)
from tests.v1_api_support import (
    CONSUMER,
    STRONG_TOKEN,
    client,
    headers,
    seed_vault,
    verifier,
)

if TYPE_CHECKING:
    from pathlib import Path

    from mcp.server.auth.provider import AccessToken
    from mcp.server.fastmcp import FastMCP

    from creek_mcp.agent_tokens import JwtAgentTokenVerifier

_GRANT_ID: Final[str] = "g_41c9e2"
_GRANT_CLIENT: Final[str] = OPERATOR_GRANT_PREFIX + _GRANT_ID
_SUPPORT: Final[str] = "owner_requested_support"
_TWO_HOURS: Final[int] = 2 * 60 * 60
_MINOR: Final[str] = "0.54"
_UNAUTHENTICATED: Final[int] = 401


def _grant_claims(**overrides: object) -> dict[str, object]:
    """Return the claim overrides of a valid two-hour support grant."""
    now = int(time.time())
    base: dict[str, object] = {
        "client_id": _GRANT_CLIENT,
        "scope": Grant.READ.value,
        "reason": _SUPPORT,
        "iat": now,
        "exp": now + _TWO_HOURS,
    }
    return base | overrides


def _verifier(status: FakeTokenStatus | None = None) -> JwtAgentTokenVerifier:
    """Return a JWT verifier with a revocation check on a fake clock."""
    checked = FakeTokenStatus() if status is None else status
    return agent_verifier(
        expected_subject=AGENT_SUBJECT,
        revocation=revocation_cache(checked, FakeClock(time.time())),
    )


def _verify(token: str, checker: JwtAgentTokenVerifier | None = None) -> Any:
    """Return what the verifier makes of *token*."""
    return asyncio.run(
        (_verifier() if checker is None else checker).verify_token(token)
    )


# --------------------------------------------------------------------------- #
# The verifier
# --------------------------------------------------------------------------- #


def test_a_valid_grant_is_accepted_with_the_read_profile_only() -> None:
    access = _verify(mint(**_grant_claims()))
    assert access is not None
    assert access.client_id == _GRANT_CLIENT
    assert granted_by_scopes(access.scopes) == frozenset({Grant.READ})


@pytest.mark.parametrize("reason", [reason.value for reason in OperatorGrantReason])
def test_each_reason_in_the_closed_set_is_accepted(reason: str) -> None:
    assert _verify(mint(**_grant_claims(reason=reason))) is not None


def test_the_reason_set_is_closed() -> None:
    assert {reason.value for reason in OperatorGrantReason} == {
        "owner_requested_support",
        "security_incident",
        "owner_data_recovery",
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"reason": None},
        {"reason": "curiosity"},
        {"reason": 7},
        {"scope": "vault:read vault:desk"},
        {"scope": "vault:desk"},
        {"scope": "vault:read creek:ungated"},
        {"scope": None},
        {"client_id": OPERATOR_GRANT_PREFIX},
        {"client_id": OPERATOR_GRANT_PREFIX + "g 41"},
        {"client_id": OPERATOR_GRANT_PREFIX + "x" * 65},
    ],
)
def test_a_grant_missing_a_required_property_is_refused(
    overrides: dict[str, object],
) -> None:
    assert _verify(mint(**_grant_claims(**overrides))) is None


def test_a_grant_longer_than_a_day_is_refused() -> None:
    now = int(time.time())
    too_long = _grant_claims(iat=now, exp=now + MAX_OPERATOR_GRANT_SECONDS + 1)
    assert _verify(mint(**too_long)) is None
    exactly = _grant_claims(iat=now, exp=now + MAX_OPERATOR_GRANT_SECONDS)
    assert _verify(mint(**exactly)) is not None


def test_an_expired_grant_is_refused() -> None:
    now = int(time.time())
    expired = _grant_claims(iat=now - 3 * _TWO_HOURS, exp=now - _TWO_HOURS)
    assert _verify(mint(**expired)) is None


def test_a_revoked_grant_is_refused() -> None:
    status = FakeTokenStatus()
    status.revoked.add((AGENT_SUBJECT, _GRANT_CLIENT))
    assert _verify(mint(**_grant_claims()), _verifier(status)) is None


def test_a_grant_is_refused_where_revocation_is_not_enforced() -> None:
    unchecked = agent_verifier(expected_subject=AGENT_SUBJECT)
    assert _verify(mint(**_grant_claims()), unchecked) is None


def test_an_ordinary_agent_token_keeps_working_and_carries_no_reason() -> None:
    access = _verify(mint())
    assert access is not None
    assert not claims_operator_grant(access.client_id)


def test_a_static_consumer_cannot_carry_the_reserved_prefix() -> None:
    with pytest.raises(ValueError, match="reserved"):
        ConsumerTokenVerifier({_GRANT_CLIENT: ("x" * 40,)})


# --------------------------------------------------------------------------- #
# What a grant can reach
# --------------------------------------------------------------------------- #


def _server(
    vault: Path, monkeypatch: pytest.MonkeyPatch, access: AccessToken
) -> FastMCP:
    """Build the real MCP server with every call arriving under *access*."""
    monkeypatch.setattr(server_mod, "_current_access_token", lambda: access)
    return build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda _tier: lambda _prompt: "ignored",
    )


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """A seeded vault the app resolves."""
    root = seed_vault(tmp_path / "vault")
    (root / "00-Creek-Meta" / "creek_config.yaml").write_text(
        "vault_path: .\n", encoding="utf-8"
    )
    return root


def _granted(vault: Path, monkeypatch: pytest.MonkeyPatch) -> FastMCP:
    """A server whose caller holds a valid support grant."""
    access = _verify(mint(**_grant_claims()))
    assert access is not None
    return _server(vault, monkeypatch, access)


def test_a_grant_lists_only_read_profile_tools(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _granted(vault, monkeypatch)
    listed = {tool.name for tool in asyncio.run(server.list_tools())}
    read = {tool for tool, grant in TOOL_GRANTS.items() if grant is Grant.READ}
    assert listed <= read
    assert "creek.wheel" in listed


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("creek.save", {"target": "x", "body": "y"}),
        ("creek.journal", {"external_id": "x", "body": "y"}),
        ("creek.purge.vault", {}),
        ("creek.classify", {}),
        ("creek.draft", {"prompt": "x"}),
    ],
)
def test_a_grant_cannot_write_purge_or_compose(
    vault: Path, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    server = _granted(vault, monkeypatch)
    answer = asyncio.run(server.call_tool(tool, arguments))
    assert isinstance(answer, dict)
    assert answer["status"] == "refused"


# --------------------------------------------------------------------------- #
# Every read under a grant is in the access log, as the grant
# --------------------------------------------------------------------------- #


def test_reads_under_a_grant_appear_in_the_access_log_with_id_and_reason(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _granted(vault, monkeypatch)
    asyncio.run(server.call_tool("creek.wheel", {"privacy_tier_ceiling": "open"}))
    asyncio.run(server.call_tool("creek.praxis.read", {"privacy_tier_ceiling": "open"}))
    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        response = api.get("/v1/access-log", headers=headers(minor=_MINOR))
    rows = response.json()["rows"]
    assert [(row["consumer"], row["operator_reason"]) for row in rows] == [
        (_GRANT_CLIENT, _SUPPORT),
        (_GRANT_CLIENT, _SUPPORT),
    ]
    assert [row["tool"] for row in rows] == ["creek.wheel", "creek.praxis.read"]
    assert verify_access_log(vault).problems == {}
    head = response.json()["head"]
    assert (
        head["hash"]
        == hashlib.sha256(canonical_line(rows[-1]).encode("utf-8")).hexdigest()
    )


def test_a_refused_call_under_a_grant_is_logged_as_the_grant(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _granted(vault, monkeypatch)
    asyncio.run(server.call_tool("creek.save", {"target": "x", "body": "y"}))
    (line,) = (vault / ACCESS_LOG_RELPATH).read_text(encoding="utf-8").splitlines()
    row = json.loads(line)
    assert (row["consumer"], row["outcome"], row["operator_reason"]) == (
        _GRANT_CLIENT,
        "refused",
        _SUPPORT,
    )


def test_an_ordinary_row_carries_no_operator_reason(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    access = _verify(mint())
    server = _server(vault, monkeypatch, access)
    asyncio.run(server.call_tool("creek.wheel", {"privacy_tier_ceiling": "open"}))
    (line,) = (vault / ACCESS_LOG_RELPATH).read_text(encoding="utf-8").splitlines()
    assert "operator_reason" not in json.loads(line)


def test_a_grant_cannot_reach_v1_at_all(vault: Path) -> None:
    grant = mint(**_grant_claims())
    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        for path in ("/v1/export", "/v1/access-log", "/v1/wheel"):
            response = api.get(path, headers=headers(token=grant, minor=_MINOR))
            assert response.status_code == _UNAUTHENTICATED, path
