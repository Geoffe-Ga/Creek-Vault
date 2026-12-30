"""``GET /v1/access-log`` and the ``X-Creek-On-Behalf-Of`` header (#2210).

Drives the real app in process. Every ``/v1`` request that writes an MCP audit
entry writes one access row; the route serves those rows by cursor with the
chain head, to the vault's owner only. No network, no model, no clock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any, Final

import pytest
from starlette.responses import JSONResponse

from creek_mcp import access_log
from creek_mcp.access_log import ACCESS_LOG_RELPATH, GENESIS_HASH, canonical_line
from creek_mcp.api.models import (
    ACCESS_LOG_DEFAULT_LIMIT,
    ACCESS_LOG_MAX_LIMIT,
    CAPABILITY_SINCE_MINOR,
    CONTRACT_MINOR,
    AccessLogResponse,
    Capability,
)
from creek_mcp.api.routes import ON_BEHALF_OF_HEADER, ROUTES
from creek_mcp.audit import MCPAuditLog
from creek_mcp.httpapi import handlers as handlers_module
from creek_mcp.httpapi.context import context_of
from creek_mcp.httpapi.vault import configured_vault
from creek_mcp.tier_ceiling import TierCeiling
from tests.v1_api_support import (
    CONSUMER,
    OTHER_TOKEN,
    STRONG_TOKEN,
    WHEEL_PATH,
    client,
    headers,
    runtime_of,
    seed_vault,
    settle_jobs,
    verifier,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.testclient import TestClient

ACCESS_LOG_PATH: Final[str] = "/v1/access-log"
"""The route, spelled as a consumer would."""

_MINOR: Final[str] = "0.53"
"""The minor that publishes ``access-log`` and the on-behalf-of header."""

_BELOW_MINOR: Final[str] = "0.52"
"""The newest minor that knows neither."""

_OK: Final[int] = 200
_FORBIDDEN: Final[int] = 403
_INCOMPATIBLE: Final[int] = 409
_INVALID: Final[int] = 422
_UNAVAILABLE: Final[int] = 503

_SESSION: Final[str] = "s_7f3a9c"
"""An opaque per-session id, as Adepthood would send it."""

_HASH: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """A seeded vault the app resolves."""
    root = seed_vault(tmp_path / "vault")
    (root / "00-Creek-Meta" / "creek_config.yaml").write_text(
        "vault_path: .\n", encoding="utf-8"
    )
    return root


@pytest.fixture(name="owner")
def _owner(vault: Path) -> Iterator[TestClient]:
    """A client over an app whose one configured consumer is the owner."""
    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as opened:
        yield opened


def _get(api: TestClient, query: str = "", *, minor: str = _MINOR) -> tuple[int, dict]:
    """GET the access log; return the status and decoded body."""
    response = api.get(ACCESS_LOG_PATH + query, headers=headers(minor=minor))
    return response.status_code, response.json()


def _wheel(api: TestClient, *, session: str | None = None, minor: str = _MINOR) -> int:
    """Read the wheel (a content-returning route); return the status."""
    sent = headers(minor=minor)
    if session is not None:
        sent[ON_BEHALF_OF_HEADER] = session
    return api.get(WHEEL_PATH, headers=sent).status_code


def _sha(line: str) -> str:
    """Return the hex SHA-256 of *line*."""
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #


def test_the_capability_is_published_at_0_53() -> None:
    assert CAPABILITY_SINCE_MINOR[Capability.ACCESS_LOG] == _MINOR


def test_an_empty_vault_answers_no_rows_at_the_genesis_head(
    owner: TestClient,
) -> None:
    status, body = _get(owner)
    assert status == _OK
    assert body == {
        "status": "ok",
        "rows": [],
        "head": {"seq": 0, "hash": GENESIS_HASH},
    }


def test_a_wheel_read_appears_as_one_content_row_with_its_session(
    owner: TestClient,
) -> None:
    assert _wheel(owner, session=_SESSION) == _OK
    status, body = _get(owner)
    assert status == _OK
    AccessLogResponse.model_validate(body)
    (row,) = body["rows"]
    assert row["seq"] == 1
    assert row["consumer"] == CONSUMER
    assert row["tool"] == "creek.wheel"
    assert row["outcome"] == "admitted"
    assert row["returns_content"] is True
    assert row["on_behalf_of"] == _SESSION
    assert row["prev"] == GENESIS_HASH
    assert body["head"] == {"seq": 1, "hash": _sha(canonical_line(row))}


def test_the_rows_rebuild_the_chain_byte_for_byte(owner: TestClient) -> None:
    for _ in range(3):
        _wheel(owner)
    _status, body = _get(owner)
    previous = GENESIS_HASH
    for row in body["rows"]:
        assert row["prev"] == previous
        previous = _sha(canonical_line(row))
    assert body["head"]["hash"] == previous


def test_after_and_limit_page_in_seq_order(owner: TestClient) -> None:
    for _ in range(5):
        _wheel(owner)
    _status, body = _get(owner, "?after=1&limit=2")
    assert [row["seq"] for row in body["rows"]] == [2, 3]
    assert body["head"]["seq"] == 5


def test_limit_is_clamped(owner: TestClient, vault: Path) -> None:
    log = MCPAuditLog(vault)
    for _ in range(ACCESS_LOG_MAX_LIMIT + 1):
        log.append(
            tool="creek.wheel",
            args={},
            tier_ceiling=TierCeiling.OPEN,
            consumer=CONSUMER,
        )
    _status, body = _get(owner, f"?limit={ACCESS_LOG_MAX_LIMIT + 50}")
    assert len(body["rows"]) == ACCESS_LOG_MAX_LIMIT
    _status, body = _get(owner)
    assert len(body["rows"]) == ACCESS_LOG_DEFAULT_LIMIT


def test_reading_the_access_log_writes_no_row(owner: TestClient, vault: Path) -> None:
    _get(owner)
    _get(owner)
    path = vault / ACCESS_LOG_RELPATH
    assert not path.exists() or not path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "query",
    ["?after=-1", "?limit=0", "?after=x", "?consumer=adepthood", "?after=1&after=2"],
)
def test_an_inadmissible_query_is_invalid_request(
    owner: TestClient, query: str
) -> None:
    status, body = _get(owner, query)
    assert status == _INVALID
    assert body["code"] == "invalid_request"


def test_a_caller_below_0_53_is_not_served(owner: TestClient) -> None:
    status, body = _get(owner, minor=_BELOW_MINOR)
    assert status == _INCOMPATIBLE
    assert body["code"] == "incompatible_version"


def test_a_second_consumer_is_refused(vault: Path) -> None:
    with client(vault_path=vault, verifier=verifier()) as shared:
        response = shared.get(
            ACCESS_LOG_PATH, headers=headers(token=OTHER_TOKEN, minor=_MINOR)
        )
        assert response.status_code == _FORBIDDEN
        assert response.json()["code"] == "privacy_refused"
        response = shared.get(ACCESS_LOG_PATH, headers=headers(minor=_MINOR))
        assert response.status_code == _FORBIDDEN


def test_a_missing_vault_is_unavailable(tmp_path: Path) -> None:
    with client(
        vault_path=tmp_path / "absent", verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        status, body = _get(api)
    assert status == _UNAVAILABLE
    assert body["code"] == "unavailable"


def test_an_unreadable_log_is_unavailable(owner: TestClient, vault: Path) -> None:
    (vault / ACCESS_LOG_RELPATH).mkdir(parents=True)
    status, _body = _get(owner)
    assert status == _UNAVAILABLE


def test_a_row_is_projected_from_named_fields_only(
    owner: TestClient, vault: Path
) -> None:
    _wheel(owner)
    path = vault / ACCESS_LOG_RELPATH
    (line,) = path.read_text(encoding="utf-8").splitlines()
    smuggled = json.loads(line) | {"path": "01-Fragments/Notes/secret.md"}
    path.write_text(canonical_line(smuggled) + "\n", encoding="utf-8")
    _status, body = _get(owner)
    (row,) = body["rows"]
    assert "path" not in row
    assert "secret.md" not in json.dumps(body)


def test_a_row_outside_the_published_shape_is_not_served(
    owner: TestClient, vault: Path
) -> None:
    _wheel(owner)
    _wheel(owner)
    path = vault / ACCESS_LOG_RELPATH
    first, second = path.read_text(encoding="utf-8").splitlines()
    broken = json.loads(first) | {"tool": "Not A Tool Name"}
    path.write_text(canonical_line(broken) + "\n" + second + "\n", encoding="utf-8")
    _status, body = _get(owner)
    assert [row["seq"] for row in body["rows"]] == [2]


# --------------------------------------------------------------------------- #
# The on-behalf-of header
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "bad", ["", "has space", "x" * 129, "s_7f3a/../", "s.7f3a", "a,b"]
)
def test_a_malformed_session_id_is_refused_before_dispatch(
    owner: TestClient, vault: Path, bad: str
) -> None:
    sent = headers(minor=_MINOR) | {ON_BEHALF_OF_HEADER: bad}
    response = owner.get(WHEEL_PATH, headers=sent)
    assert response.status_code == _INVALID
    assert response.json()["code"] == "invalid_request"
    path = vault / ACCESS_LOG_RELPATH
    assert not path.exists() or not path.read_text(encoding="utf-8")


def test_a_non_ascii_session_id_is_refused(owner: TestClient) -> None:
    sent: dict[str, str | bytes] = {**headers(minor=_MINOR)}
    sent[ON_BEHALF_OF_HEADER] = "s\u00e9".encode("latin-1")
    response = owner.get(WHEEL_PATH, headers=sent)
    assert response.status_code == _INVALID


def test_the_longest_admitted_session_id_is_recorded(owner: TestClient) -> None:
    session = "A-z_9" * 25 + "abc"
    assert _wheel(owner, session=session) == _OK
    _status, body = _get(owner)
    assert body["rows"][0]["on_behalf_of"] == session


def test_below_0_53_the_header_is_ignored(owner: TestClient) -> None:
    assert _wheel(owner, session="not valid at all", minor=_BELOW_MINOR) == _OK
    _status, body = _get(owner)
    assert body["rows"][0]["on_behalf_of"] is None


def test_without_the_header_the_row_says_null(owner: TestClient) -> None:
    _wheel(owner)
    _status, body = _get(owner)
    assert body["rows"][0]["on_behalf_of"] is None


# --------------------------------------------------------------------------- #
# The walk: every route that audits writes one classified row
# --------------------------------------------------------------------------- #


async def _auditing_handler(request: Request) -> Response:
    """Stand in for any route: write one MCP audit entry and answer 200."""
    vault = configured_vault(request)
    assert vault is not None
    MCPAuditLog(vault).append(
        tool="creek.classify",
        args={},
        tier_ceiling=TierCeiling.OPEN,
        consumer=context_of(request.scope).consumer,
    )
    return JSONResponse({"status": "ok"})


def _concrete(path: str) -> str:
    """Return *path* with every ``{placeholder}`` filled."""
    return re.sub(r"\{[^}]+\}", "abc", path)


def test_every_route_that_audits_writes_one_row_classified_by_its_route(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for spec in ROUTES:
        monkeypatch.setitem(
            handlers_module.HANDLERS, spec.operation_id, _auditing_handler
        )
    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        for spec in ROUTES:
            sent = headers(minor=CONTRACT_MINOR) | {ON_BEHALF_OF_HEADER: _SESSION}
            response = api.request(spec.method, _concrete(spec.path), headers=sent)
            assert response.status_code == _OK, spec.operation_id
    lines = (vault / ACCESS_LOG_RELPATH).read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines]
    assert len(rows) == len(ROUTES)
    for spec, row in zip(ROUTES, rows, strict=True):
        assert row["returns_content"] is spec.returns_content, spec.operation_id
        expected = _SESSION if spec.requires_contract_version else None
        assert row["on_behalf_of"] == expected, spec.operation_id
        assert _HASH.match(row["prev"])


# --------------------------------------------------------------------------- #
# The verifier runs once per start, after the first answers (#2389)
# --------------------------------------------------------------------------- #

_ALERT: Final[str] = "access log integrity alert type=head_mismatch count=1"
"""What a log cut by one row is reported as."""

_ROWS: Final[int] = 20
"""Rows enough that reading them all could not pass for reading the end."""


def _seed_a_cut_log(vault: Path) -> None:
    """Write :data:`_ROWS` rows, then drop the last one behind the anchor's back."""
    log = MCPAuditLog(vault)
    for _ in range(_ROWS):
        log.append(
            tool="creek.wheel",
            args={},
            tier_ceiling=TierCeiling.OPEN,
            consumer=CONSUMER,
        )
    path = vault / ACCESS_LOG_RELPATH
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")


def _alerts(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return what the verifier has logged so far."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == access_log.__name__
    ]


def test_building_and_starting_the_app_reads_no_row_of_the_log(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted, never timed: only the one-line anchor is read before serving."""
    _seed_a_cut_log(vault)
    decoded: list[str] = []
    real = access_log._decoded

    def spy(line: str) -> dict[str, Any] | None:
        decoded.append(line)
        return real(line)

    monkeypatch.setattr(access_log, "_decoded", spy)

    api = client(vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)}))
    built = len(decoded)
    with api:
        started = len(decoded)

    assert (built, started) == (0, 1)
    assert len(decoded) >= _ROWS - 1


def test_a_tampered_log_is_alerted_once_however_soon_the_vault_stops(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A request is answered first; the alert is the one a start used to raise."""
    _seed_a_cut_log(vault)
    with caplog.at_level(logging.WARNING, logger=access_log.__name__):
        with client(
            vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
        ) as api:
            assert api.get("/v1/health", headers=headers()).status_code == _OK
            page = api.get(
                ACCESS_LOG_PATH, params={"limit": 1}, headers=headers(minor=_MINOR)
            )
            assert page.status_code == _OK
            before = _alerts(caplog)
        after = _alerts(caplog)

    assert (before, after) == ([], [_ALERT])


def test_every_start_checks_the_log_again(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A vault that stops and starts all day is checked each time."""
    _seed_a_cut_log(vault)
    with caplog.at_level(logging.WARNING, logger=access_log.__name__):
        for _ in range(2):
            with client(
                vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
            ):
                pass

    assert _alerts(caplog) == [_ALERT, _ALERT]


def test_a_check_still_to_come_does_not_keep_an_idle_vault_up(vault: Path) -> None:
    """The check is not a job: the idle watchdog sees a vault with nothing to do."""
    _seed_a_cut_log(vault)
    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        settle_jobs(api)
        assert runtime_of(api).quiescent


def test_an_app_that_is_built_but_never_started_checks_nothing(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A bare app, as a test or a schema export builds one, still answers."""
    _seed_a_cut_log(vault)
    api = client(vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)}))
    with caplog.at_level(logging.WARNING, logger=access_log.__name__):
        assert api.get("/v1/health", headers=headers()).status_code == _OK

    assert _alerts(caplog) == []
