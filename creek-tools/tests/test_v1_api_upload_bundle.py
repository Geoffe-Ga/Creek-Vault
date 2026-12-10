"""``POST /v1/upload-bundles`` — the route over the bundle tool (#2309).

The tool's own properties (identity, budget, ZIP safety, no tombing) are
pinned in ``tests/test_upload_bundle.py``. This module pins what the route
adds: the capability and version gate, both halves; the wire projection, in
which a member's refusal crosses as the code a lone upload would have
answered and never as a reason; whole-bundle refusals as the usual envelope
with nothing written; and that ``GET /v1/pipeline/status`` reports a bundled
member exactly as it reports the same document uploaded alone.
"""

from __future__ import annotations

import base64
import io
import zipfile
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek._fslock import vault_lock
from creek.vault.mutations import hold_content_mutation
from creek_mcp.api.models import (
    CAPABILITY_SINCE_MINOR,
    ERROR_STATUS,
    UPLOAD_BUNDLE_SINCE_MINOR,
    Capability,
    ErrorCode,
    UploadBundleResponse,
)
from creek_mcp.httpapi.upload_bundle import bundle_refusal_code
from creek_mcp.tools.upload import NOT_A_LOOSE_DOCUMENT_REASON
from creek_mcp.tools.upload_bundle import BUNDLE_MEMBERS_REASON, BUNDLE_MISMATCH_REASON
from tests.v1_api_support import (
    CAPABILITIES_PATH,
    PIPELINE_STATUS_PATH,
    UPLOAD_PATH,
    client,
    contains_a_path,
    envelope,
    headers,
    seed_vault,
    snapshot,
)

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

BUNDLE_PATH: Final[str] = "/v1/upload-bundles"
_OK: Final[int] = 200
_PRE_BUNDLE_MINOR: Final[str] = "0.57"
"""The last minor before ``upload-bundle``, and still served."""

_NOTE_A: Final[bytes] = b"# First day\n\nsynthetic-bundle-route-aaa\n"
_NOTE_B: Final[bytes] = b"# Second day\n\nsynthetic-bundle-route-bbb\n"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a seeded vault with the ingest scaffold the writer needs.

    Args:
        tmp_path: pytest's per-test directory.

    Returns:
        The vault root.
    """
    root = seed_vault(tmp_path / "vault")
    (root / "01-Fragments").mkdir(parents=True, exist_ok=True)
    return root


def _zip(entries: list[tuple[str, bytes]]) -> str:
    """Return the base64 of a ZIP holding *entries*.

    Args:
        entries: ``(name, bytes)`` pairs.

    Returns:
        The base64 text.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _body(
    entries: list[tuple[str, bytes]], ids: list[str] | None = None
) -> dict[str, Any]:
    """Build a bundle body declaring every entry, in order.

    Args:
        entries: The ZIP's entries.
        ids: The members' ids, or ``None`` for ``bundle-<n>``.

    Returns:
        The request body.
    """
    member_ids = (
        ids if ids is not None else [f"bundle-{n}" for n in range(len(entries))]
    )
    return {
        "tier": "open",
        "content_base64": _zip(entries),
        "members": [
            {"path": name, "external_id": external_id}
            for (name, _raw), external_id in zip(entries, member_ids, strict=True)
        ],
    }


def _post(
    vault: Path,
    body: dict[str, Any],
    *,
    minor: str | None = None,
    path: str = BUNDLE_PATH,
) -> httpx.Response:
    """POST *body* to *path* against *vault*.

    Args:
        vault: The vault the app serves.
        body: The request body.
        minor: The declared minor, or ``None`` for the current one.
        path: The route.

    Returns:
        The response.
    """
    kwargs: dict[str, Any] = {"ceiling": "open"}
    if minor is not None:
        kwargs["minor"] = minor
    with client(vault_path=vault) as test_client:
        response: httpx.Response = test_client.post(
            path, json=body, headers=headers(**kwargs)
        )
    return response


def _fragment_count(vault: Path) -> int:
    """Return how many fragment files *vault* holds.

    Args:
        vault: The vault root.

    Returns:
        The count.
    """
    return sum(1 for _path in (vault / "01-Fragments").rglob("*.md"))


def test_a_bundle_answers_one_row_per_member(vault: Path) -> None:
    """``200`` with the published response, in declared order."""
    response = _post(vault, _body([("Daily/a.md", _NOTE_A), ("b.md", _NOTE_B)]))

    assert response.status_code == _OK, response.text
    payload = UploadBundleResponse.model_validate(response.json())
    assert [row.outcome.value for row in payload.members] == ["created", "created"]
    assert [row.path for row in payload.members] == ["Daily/a.md", "b.md"]
    assert set(response.json()["members"][0]) == {
        "path",
        "external_id",
        "outcome",
        "fragment_id",
        "affected_fragment_ids",
    }
    assert _fragment_count(vault) == 2


def test_a_bundled_member_is_the_lone_upload(vault: Path) -> None:
    """Uploaded alone, then bundled: ``unchanged`` and the same ``fragment_id``."""
    lone = _post(
        vault,
        {
            "filename": "a.md",
            "content_base64": base64.b64encode(_NOTE_A).decode("ascii"),
            "external_id": "adepthood-upload-aaa",
            "tier": "open",
        },
        path=UPLOAD_PATH,
    )
    assert lone.status_code == _OK, lone.text

    response = _post(vault, _body([("Daily/a.md", _NOTE_A)], ["adepthood-upload-aaa"]))

    row = response.json()["members"][0]
    assert row["outcome"] == "unchanged"
    assert row["fragment_id"] == lone.json()["fragment_id"]


def test_a_refused_member_crosses_as_its_code_only(vault: Path) -> None:
    """An archive member is ``unsupported_source``; no reason, no path."""
    inner = base64.b64decode(_zip([("x.md", b"x")]))

    response = _post(vault, _body([("a.md", _NOTE_A), ("export.zip", inner)]))

    assert response.status_code == _OK, response.text
    rows = response.json()["members"]
    assert rows[1] == {
        "path": "export.zip",
        "external_id": "bundle-1",
        "outcome": "refused",
        "code": ErrorCode.UNSUPPORTED_SOURCE.value,
    }
    assert rows[0]["outcome"] == "created"


def test_a_declared_set_mismatch_is_invalid_request(vault: Path) -> None:
    """An undeclared entry refuses the bundle; nothing is written."""
    body = _body([("a.md", _NOTE_A)])
    body["content_base64"] = _zip([("a.md", _NOTE_A), ("extra.md", _NOTE_B)])
    before = snapshot(vault)

    response = _post(vault, body)

    assert response.status_code == ERROR_STATUS[ErrorCode.INVALID_REQUEST]
    assert envelope(response)["code"] == ErrorCode.INVALID_REQUEST.value
    assert _fragment_count(vault) == 0
    assert [p for p in snapshot(vault) if "01-Fragments/" in p] == [
        p for p in before if "01-Fragments/" in p
    ]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body["members"].append(dict(body["members"][0])),
        lambda body: body.update(members=[]),
        lambda body: body["members"][0].update(external_id="bell\x07id"),
        lambda body: body["members"][0].update(extra="nope"),
        lambda body: body.update(if_exists="refuse"),
        lambda body: body.pop("tier"),
    ],
    ids=[
        "repeated",
        "empty",
        "inadmissible-id",
        "extra-member-key",
        "if-exists",
        "no-tier",
    ],
)
def test_a_malformed_body_is_invalid_request(vault: Path, mutate: Any) -> None:
    """Every malformation is one ``invalid_request``, nothing written.

    Args:
        vault: A seeded vault.
        mutate: Breaks the body in one way.
    """
    body = _body([("a.md", _NOTE_A)])
    mutate(body)
    before = snapshot(vault)

    response = _post(vault, body)

    assert response.status_code == ERROR_STATUS[ErrorCode.INVALID_REQUEST]
    assert snapshot(vault) == before


def test_a_tier_above_the_ceiling_is_privacy_refused(vault: Path) -> None:
    """The same write-ceiling gate as a lone upload, before any decode."""
    body = _body([("a.md", _NOTE_A)])
    body["tier"] = "personal"

    response = _post(vault, body)

    assert envelope(response)["code"] == ErrorCode.PRIVACY_REFUSED.value
    assert _fragment_count(vault) == 0


def test_a_busy_vault_is_temporarily_unavailable(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The content lock is held: retryable, nothing written."""
    monkeypatch.setattr(
        "creek_mcp.tools.upload_bundle.vault_lock", partial(vault_lock, timeout=0.05)
    )

    with hold_content_mutation(vault):
        response = _post(vault, _body([("a.md", _NOTE_A)]))

    assert envelope(response)["code"] == ErrorCode.TEMPORARILY_UNAVAILABLE.value
    assert _fragment_count(vault) == 0


def test_a_pre_bundle_minor_is_neither_told_nor_served(vault: Path) -> None:
    """Both halves of the version gate, off the same table."""
    with client(vault_path=vault) as test_client:
        current = test_client.get(CAPABILITIES_PATH, headers=headers(ceiling="open"))
        earlier = test_client.get(
            CAPABILITIES_PATH, headers=headers(ceiling="open", minor=_PRE_BUNDLE_MINOR)
        )
    before = snapshot(vault)

    response = _post(vault, _body([("a.md", _NOTE_A)]), minor=_PRE_BUNDLE_MINOR)

    assert Capability.UPLOAD_BUNDLE.value in current.json()["capabilities"]
    assert Capability.UPLOAD_BUNDLE.value not in earlier.json()["capabilities"]
    assert response.status_code == ERROR_STATUS[ErrorCode.INCOMPATIBLE_VERSION]
    assert snapshot(vault) == before


def test_the_capability_arrives_at_its_published_minor() -> None:
    """``upload-bundle`` is published at the minor after ``if_exists``."""
    assert CAPABILITY_SINCE_MINOR[Capability.UPLOAD_BUNDLE] == UPLOAD_BUNDLE_SINCE_MINOR
    assert UPLOAD_BUNDLE_SINCE_MINOR == "0.58"


def _documents(vault: Path) -> list[dict[str, Any]]:
    """Return the pipeline-status documents, minus their instants.

    Args:
        vault: The vault the app serves.

    Returns:
        Each document row without its time-valued keys.
    """
    with client(vault_path=vault) as test_client:
        response = test_client.get(
            PIPELINE_STATUS_PATH, headers=headers(ceiling="open")
        )
    assert response.status_code == _OK, response.text
    return [
        {key: value for key, value in row.items() if not key.endswith("_at")}
        | {"stages": [stage["stage"] for stage in row["stages"]]}
        for row in response.json()["documents"]
    ]


def test_pipeline_status_reports_a_member_as_a_lone_upload(tmp_path: Path) -> None:
    """The same receipt, whichever way the document arrived."""
    alone = seed_vault(tmp_path / "alone")
    bundled = seed_vault(tmp_path / "bundled")
    for root in (alone, bundled):
        (root / "01-Fragments").mkdir(parents=True, exist_ok=True)
    _post(
        alone,
        {
            "filename": "a.md",
            "content_base64": base64.b64encode(_NOTE_A).decode("ascii"),
            "external_id": "same-id",
            "tier": "open",
        },
        path=UPLOAD_PATH,
    )
    _post(bundled, _body([("Daily/a.md", _NOTE_A)], ["same-id"]))

    lone_rows = _documents(alone)
    bundled_rows = _documents(bundled)

    assert len(lone_rows) == 1
    assert [
        {key: value for key, value in row.items() if key != "fragment_path"}
        for row in bundled_rows
    ] == [
        {key: value for key, value in row.items() if key != "fragment_path"}
        for row in lone_rows
    ]


def test_no_response_carries_the_document(vault: Path) -> None:
    """Success and refusal bodies are content-free."""
    ok = _post(vault, _body([("a.md", _NOTE_A)]))
    bad = _post(vault, {**_body([("a.md", _NOTE_A)]), "content_base64": "@@@"})

    for response in (ok, bad):
        assert "synthetic-bundle-route" not in response.text
        assert not contains_a_path(response.text)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (BUNDLE_MISMATCH_REASON, ErrorCode.INVALID_REQUEST),
        (BUNDLE_MEMBERS_REASON, ErrorCode.INVALID_REQUEST),
        (NOT_A_LOOSE_DOCUMENT_REASON, ErrorCode.UNSUPPORTED_SOURCE),
        (f"{BUNDLE_MISMATCH_REASON}: a.md", ErrorCode.INTERNAL_ERROR),
        ("vault unavailable", ErrorCode.TEMPORARILY_UNAVAILABLE),
    ],
)
def test_bundle_refusal_code_is_exact_and_falls_through_closed(
    reason: str, expected: ErrorCode
) -> None:
    """The route's own reasons by equality, then the upload mapping.

    Args:
        reason: A tool refusal reason.
        expected: Its wire code.
    """
    assert bundle_refusal_code(reason) is expected
