"""A late journal write cannot outrun a later withdrawal of the same entry (#2233).

``PUT /v1/journal-entries/{external_id}`` runs on a worker thread that is never
abandoned once accepted, and it waits on the journal mutation lock, which does
not order its waiters. ``DELETE`` takes the same lock. So a write accepted
before a withdrawal could still win the lock second and recreate an entry the
owner had withdrawn, possibly one that had since become Intimate. A consumer
whose answer was lost cannot order itself after that write.

From contract 0.52 both verbs take a per-entry ``revision``. A revisioned
withdrawal keeps a durable tombstone per ``(consumer, external_id)``, and a
revisioned write at or below the tombstone, or at or below the last applied
revision, is refused ``409 stale_revision`` with nothing written. A request
with no revision is served exactly as before.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

import pytest

import creek_mcp.tools.journal as journal_tool_module
from creek._fslock import vault_lock
from creek_mcp.api.models import (
    JOURNAL_REVISION_SINCE_MINOR,
    MAX_JOURNAL_REVISION,
    ErrorCode,
)
from creek_mcp.journal_revisions import (
    JOURNAL_REVISIONS_RELDIR,
    revision_record_path,
)
from tests.v1_api_support import (
    CONSUMER,
    OTHER_CONSUMER,
    OTHER_TOKEN,
    STRONG_TOKEN,
    client,
    envelope,
    headers,
    seed_vault,
    verifier,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    import httpx


@pytest.fixture(autouse=True)
def _canned_model(monkeypatch: pytest.MonkeyPatch) -> object:
    """A reachable canned classification model (#2157: classify is model-only)."""
    from tests.canned_model import CannedProvider, install_canned_provider

    return install_canned_provider(monkeypatch, CannedProvider())


_OK: Final[int] = 200
_INVALID: Final[int] = 422
_CONFLICT: Final[int] = 409
_INTERNAL: Final[int] = 500
_MINOR: Final[str] = JOURNAL_REVISION_SINCE_MINOR
_PREVIOUS_MINOR: Final[str] = "0.51"
_EXTERNAL_ID: Final[str] = "adepthood:entry:revision-2233"
_CONTENT: Final[str] = "synthetic revision body 2233, first draft"
_NEWER: Final[str] = "synthetic revision body 2233, the later edit"
_TIMESTAMP: Final[str] = "2026-12-01T09:00:00+00:00"
_PATH: Final[str] = f"/v1/journal-entries/{_EXTERNAL_ID}"
_STALE: Final[dict[str, str]] = {
    "code": ErrorCode.STALE_REVISION.value,
}


def _vault(tmp_path: Path) -> Path:
    """Return one scaffolded vault for the HTTP vertical."""
    return seed_vault(tmp_path / "vault")


def _put(
    test_client: httpx.Client,
    *,
    revision: object = None,
    content: str = _CONTENT,
    minor: str = _MINOR,
    token: str | None = None,
) -> httpx.Response:
    """Write the entry, with *revision* in the body when it is not ``None``."""
    body: dict[str, object] = {
        "content": content,
        "timestamp": _TIMESTAMP,
        "tier": "personal",
    }
    if revision is not None:
        body["revision"] = revision
    extra = {} if token is None else {"token": token}
    return test_client.put(
        _PATH,
        json=body,
        headers=headers(minor=minor, ceiling="personal", **extra),
    )


def _delete(
    test_client: httpx.Client,
    *,
    query: str = "",
    minor: str = _MINOR,
) -> httpx.Response:
    """Withdraw the entry, with *query* appended verbatim."""
    return test_client.request(
        "DELETE",
        f"{_PATH}{query}",
        headers=headers(minor=minor, ceiling="personal"),
    )


def _markdown(vault: Path) -> str:
    """Return every markdown byte in the vault, for a content sweep."""
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(vault.rglob("*.md"))
    )


def _fragments(vault: Path) -> list[Path]:
    """Return every fragment note."""
    return sorted((vault / "01-Fragments").rglob("*.md"))


def _staged(vault: Path) -> list[Path]:
    """Return every staged journal entry."""
    return sorted((vault / "00-Creek-Meta/adepthood/journal").rglob("*.md"))


def _audit_text(vault: Path) -> str:
    """Return every persistent audit byte."""
    root = vault / "00-Creek-Meta" / "audit"
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    )


def _record(vault: Path) -> dict[str, object]:
    """Return the caller's revision record for the entry."""
    path = revision_record_path(vault, CONSUMER, _EXTERNAL_ID)
    loaded: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _assert_stale(response: httpx.Response) -> None:
    """Assert *response* is the content-free ``409 stale_revision``."""
    assert response.status_code == _CONFLICT
    body = envelope(response)
    assert body["code"] == _STALE["code"]
    assert _EXTERNAL_ID not in response.text
    assert "synthetic revision body" not in response.text


def test_a_write_queued_behind_a_withdrawal_is_refused_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock order: a revision-N write that takes the lock after DELETE N is refused.

    The write is accepted first and held just before it takes the lock until
    the withdrawal has answered, which is the order the unordered lock allows
    and the one the consumer cannot see.
    """
    vault = _vault(tmp_path)
    put_waiting = threading.Event()
    delete_done = threading.Event()
    late: list[httpx.Response] = []
    errors: list[BaseException] = []

    @contextmanager
    def lock_after_withdrawal(path: Path) -> Iterator[None]:
        """Take the real lock only once the withdrawal has finished."""
        put_waiting.set()
        if not delete_done.wait(timeout=5):
            raise AssertionError("the withdrawal never finished")
        with vault_lock(path):
            yield

    with client(vault_path=vault) as test_client:
        assert _put(test_client, revision=1).status_code == _OK
        monkeypatch.setattr(journal_tool_module, "vault_lock", lock_after_withdrawal)

        def write_late() -> None:
            """Send the later edit, which will reach the lock last."""
            try:
                late.append(_put(test_client, revision=2, content=_NEWER))
            except BaseException as exc:  # re-raised below via the assertion
                errors.append(exc)

        writer = threading.Thread(target=write_late)
        writer.start()
        assert put_waiting.wait(timeout=5)
        withdrawn = _delete(test_client, query="?revision=2")
        delete_done.set()
        writer.join(timeout=10)

    assert not writer.is_alive()
    assert errors == []
    assert withdrawn.status_code == _OK
    _assert_stale(late[0])
    assert _fragments(vault) == []
    assert _staged(vault) == []
    assert _NEWER not in _markdown(vault)
    assert _CONTENT not in _markdown(vault)
    assert _record(vault)["tombstone"] == 2


def test_a_tombstone_on_an_absent_entry_refuses_its_late_first_write(
    tmp_path: Path,
) -> None:
    """A withdrawal that arrives before the write it withdraws still wins."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        withdrawn = _delete(test_client, query="?revision=1")
        late = _put(test_client, revision=1)

    assert withdrawn.status_code == _OK
    _assert_stale(late)
    assert _fragments(vault) == []
    assert _staged(vault) == []


def test_an_older_revision_cannot_overwrite_a_newer_one(tmp_path: Path) -> None:
    """Stale overwrite: revision N after an applied N+1 is refused, body kept."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        newer = _put(test_client, revision=3, content=_NEWER)
        older = _put(test_client, revision=2, content=_CONTENT)
        replay = _put(test_client, revision=3, content=_CONTENT)

    assert newer.status_code == _OK
    _assert_stale(older)
    _assert_stale(replay)
    (fragment,) = _fragments(vault)
    assert _NEWER in fragment.read_text(encoding="utf-8")
    assert _CONTENT not in _markdown(vault)
    assert _record(vault) == {"applied": 3, "tombstone": None, "version": 1}


def test_a_newer_revision_after_a_withdrawal_writes_the_entry_again(
    tmp_path: Path,
) -> None:
    """The tombstone closes only revisions at or below it."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        assert _put(test_client, revision=1).status_code == _OK
        assert _delete(test_client, query="?revision=1").status_code == _OK
        again = _put(test_client, revision=2, content=_NEWER)

    assert again.status_code == _OK
    assert envelope(again)["action"] == "created"
    (fragment,) = _fragments(vault)
    assert _NEWER in fragment.read_text(encoding="utf-8")
    assert _record(vault) == {"applied": 2, "tombstone": 1, "version": 1}


def test_a_lower_withdrawal_still_erases_and_never_lowers_the_tombstone(
    tmp_path: Path,
) -> None:
    """A withdrawal is an erasure first: a late low revision still withdraws."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        assert _delete(test_client, query="?revision=5").status_code == _OK
        assert _put(test_client, revision=6).status_code == _OK
        lower = _delete(test_client, query="?revision=2")
        late = _put(test_client, revision=5)

    assert lower.status_code == _OK
    assert _fragments(vault) == []
    _assert_stale(late)
    assert _record(vault) == {"applied": 6, "tombstone": 5, "version": 1}


def test_requests_without_a_revision_are_served_exactly_as_before(
    tmp_path: Path,
) -> None:
    """Legacy callers: no revision reads or writes no revision state."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        created = _put(test_client, minor=_PREVIOUS_MINOR)
        updated = _put(test_client, content=_NEWER, minor=_PREVIOUS_MINOR)
        withdrawn = _delete(test_client, minor=_PREVIOUS_MINOR)
        recreated = _put(test_client, minor=_PREVIOUS_MINOR)
        current = _put(test_client, content=_NEWER)

    assert [r.status_code for r in (created, updated, withdrawn, recreated)] == [
        _OK
    ] * 4
    assert set(envelope(created)) == {
        "status",
        "tier_ceiling",
        "external_id",
        "fragment_id",
        "action",
        "tier",
    }
    assert envelope(updated)["action"] == "updated"
    assert envelope(recreated)["action"] == "created"
    assert current.status_code == _OK
    assert not (vault / JOURNAL_REVISIONS_RELDIR).exists()


def test_an_unrevisioned_write_is_not_held_to_a_tombstone(tmp_path: Path) -> None:
    """Additive: a caller that sends no revision is not refused by one."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        assert _delete(test_client, query="?revision=4").status_code == _OK
        legacy = _put(test_client)

    assert legacy.status_code == _OK
    assert envelope(legacy)["action"] == "created"


def test_refusals_and_records_carry_no_entry_text_or_external_id(
    tmp_path: Path,
) -> None:
    """No leak: the refusal, its audit and the tombstone are content-free."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        assert _put(test_client, revision=2).status_code == _OK
        stale = _put(test_client, revision=1, content=_NEWER)
        assert _delete(test_client, query="?revision=2").status_code == _OK

    _assert_stale(stale)
    audit = _audit_text(vault)
    assert audit
    assert _EXTERNAL_ID not in audit
    assert "synthetic revision body" not in audit
    records = sorted((vault / JOURNAL_REVISIONS_RELDIR).iterdir())
    assert len(records) == 1
    record_text = records[0].read_text(encoding="utf-8")
    assert _EXTERNAL_ID not in record_text
    assert _EXTERNAL_ID not in records[0].name
    assert "synthetic revision body" not in record_text


def test_each_consumer_keeps_its_own_tombstone(tmp_path: Path) -> None:
    """A tombstone is scoped to the consumer that withdrew, like the entry."""
    vault = _vault(tmp_path)
    configured = verifier(
        {
            CONSUMER: (STRONG_TOKEN,),
            OTHER_CONSUMER: (OTHER_TOKEN,),
        }
    )
    with client(vault_path=vault, verifier=configured) as test_client:
        assert _delete(test_client, query="?revision=3").status_code == _OK
        other = _put(test_client, revision=1, token=OTHER_TOKEN)

    assert other.status_code == _OK


@pytest.mark.parametrize(
    "revision",
    [0, -1, "2", True, 2.0, MAX_JOURNAL_REVISION + 1],
)
def test_an_inadmissible_body_revision_is_invalid_and_writes_nothing(
    tmp_path: Path, revision: object
) -> None:
    """A revision must be a JSON integer from 1 to the published bound."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        response = _put(test_client, revision=revision)

    assert response.status_code == _INVALID
    assert envelope(response)["code"] == ErrorCode.INVALID_REQUEST.value
    assert _fragments(vault) == []


@pytest.mark.parametrize(
    "query",
    [
        "?revision=0",
        "?revision=-1",
        "?revision=abc",
        "?revision=+2",
        "?revision=%202",
        "?revision=01",
        "?revision=",
        "?revision=1&revision=2",
        f"?revision={MAX_JOURNAL_REVISION + 1}",
    ],
)
def test_an_inadmissible_withdrawal_revision_is_invalid_and_erases_nothing(
    tmp_path: Path, query: str
) -> None:
    """The query revision is a canonical decimal, given once."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        assert _put(test_client).status_code == _OK
        response = _delete(test_client, query=query)

    assert response.status_code == _INVALID
    assert envelope(response)["code"] == ErrorCode.INVALID_REQUEST.value
    assert len(_fragments(vault)) == 1
    assert not (vault / JOURNAL_REVISIONS_RELDIR).exists()


def test_a_caller_below_the_minor_cannot_send_a_revision(tmp_path: Path) -> None:
    """0.51 never published the field or the parameter: both are refused."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        put = _put(test_client, revision=1, minor=_PREVIOUS_MINOR)
        assert _put(test_client, minor=_PREVIOUS_MINOR).status_code == _OK
        delete = _delete(test_client, query="?revision=1", minor=_PREVIOUS_MINOR)

    assert put.status_code == _INVALID
    assert delete.status_code == _INVALID
    assert len(_fragments(vault)) == 1


def test_the_handshake_flags_revisions_from_the_minor_only(tmp_path: Path) -> None:
    """``journal_revisions`` is advertised at 0.52 and omitted for 0.51."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        current = test_client.get(
            "/v1/capabilities", headers=headers(minor=_MINOR, ceiling="personal")
        )
        previous = test_client.get(
            "/v1/capabilities",
            headers=headers(minor=_PREVIOUS_MINOR, ceiling="personal"),
        )

    assert envelope(current)["journal_revisions"] is True
    assert "journal_revisions" not in envelope(previous)


def test_an_untrustworthy_record_refuses_a_revisioned_write(tmp_path: Path) -> None:
    """Fail closed: a record that cannot be read never admits a write."""
    vault = _vault(tmp_path)
    path = revision_record_path(vault, CONSUMER, _EXTERNAL_ID)
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")
    with client(vault_path=vault) as test_client:
        response = _put(test_client, revision=9)

    assert response.status_code == _INTERNAL
    assert _fragments(vault) == []


def test_an_untrustworthy_record_never_blocks_a_withdrawal(tmp_path: Path) -> None:
    """An erasure is not held hostage to bookkeeping: the record is replaced."""
    vault = _vault(tmp_path)
    with client(vault_path=vault) as test_client:
        assert _put(test_client).status_code == _OK
        path = revision_record_path(vault, CONSUMER, _EXTERNAL_ID)
        path.parent.mkdir(parents=True)
        path.write_text("[]", encoding="utf-8")
        withdrawn = _delete(test_client, query="?revision=4")

    assert withdrawn.status_code == _OK
    assert _fragments(vault) == []
    assert _record(vault) == {"applied": None, "tombstone": 4, "version": 1}
