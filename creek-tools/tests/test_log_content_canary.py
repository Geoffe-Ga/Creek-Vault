"""No failure on a managed vault puts the owner's writing in its logs (#2211).

A managed vault's stdout and stderr become a Fly log stream that every member
of the Fly organisation can read. So this canary plants
:data:`~tests.log_canary_support.SENTINEL` in a fragment's body, title and
filename, in a journal entry, an upload, a reflection and a letter, makes every
failure path it can reach raise from inside the engine with an exception whose
message — and whose cause's message — quotes the text being processed, and
captures every record any logger emits at DEBUG and above, with every
attribute of each record. The sentinel must appear in none of them.

It runs under exactly what a managed vault runs under:
:func:`~creek_mcp.content_free_logs.content_free_logging` as
:func:`~creek_mcp.content_free_logs.content_free_logs_enabled` decides it for
an environment carrying the managed-vault marker.

Each failure must also still be *logged*: the canary's exception type has to
reach the log, so a path that went silent would fail here rather than pass.
"""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest
from starlette.testclient import TestClient

from creek.classify.llm.consent import MANAGED_VAULT_ENV
from creek.link import embeddings as embeddings_module
from creek_mcp.content_free_logs import content_free_logging, content_free_logs_enabled
from creek_mcp.httpapi import export as export_module
from creek_mcp.httpapi import journal as journal_module
from creek_mcp.httpapi.middleware.access_log import ACCESS_LOGGER_NAME
from tests.log_canary_support import SENTINEL, every_log_record
from tests.mcp_http_support import open_session, rpc
from tests.v1_api_support import (
    CLASSIFICATIONS_PATH,
    CONSUMER,
    EXPORT_PATH,
    LINKS_PATH,
    REFLECTIONS_PATH,
    STRONG_TOKEN,
    UPLOAD_PATH,
    FakeModel,
    await_job,
    build_app,
    headers,
    seed_vault,
    verifier,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from creek.classify.llm import LLMClassificationResult
    from creek.models import Fragment

_HTTP_OK: Final[int] = 200
"""A success, which none of the failures driven here may answer."""

_HTTP_ACCEPTED: Final[int] = 202
"""A durably queued job, whose failure happens after the response."""

_MINOR: Final[str] = "0.16"
"""A contract minor every route driven here is served at."""

_EXTERNAL_ID: Final[str] = "adepthood:entry:canary-2211"
"""The journal entry's id: deliberately free of the sentinel, like a real one."""

_TIMESTAMP: Final[str] = "2026-11-30T12:00:00+00:00"
"""The journal entry's timestamp."""

_WRITING: Final[str] = f"I told my sister I was fine but {SENTINEL} was not."
"""The owner's writing, as every request and fragment here carries it."""

_ACCESS_FIELDS: Final[re.Pattern[str]] = re.compile(
    r"^INFO "
    + re.escape(ACCESS_LOGGER_NAME)
    + r" (GET|PUT|POST|DELETE) (/\S*) consumer=\S+ status=\d{3} \d+\.\d{3}ms "
)
"""An access line: method, route template, consumer, status, duration — no sixth."""


class _CanaryError(RuntimeError):
    """The failure every seam raises, so its type can be found in the log."""


def _raise_quoting(text: str) -> None:
    """Raise :class:`_CanaryError` quoting *text*, from a cause quoting it too.

    Args:
        text: What the failing code was processing.

    Raises:
        _CanaryError: Always.
    """
    try:
        raise ValueError(f"could not parse {text!r}")
    except ValueError as cause:
        raise _CanaryError(f"failed while processing {text!r}") from cause


def _explode(*args: object, **kwargs: object) -> None:
    """Stand in for any seam: raise quoting everything it was handed.

    Args:
        *args: The seam's positional arguments.
        **kwargs: Its keyword arguments.
    """
    _raise_quoting(f"{SENTINEL} {args!r} {kwargs!r}")


class _ExplodingModel(FakeModel):
    """A classifier that fails mid-fragment, quoting the fragment's body."""

    def classify_with_reasoning(
        self, fragment: Fragment, content: str = ""
    ) -> LLMClassificationResult:
        """Raise quoting the fragment's title and body.

        Args:
            fragment: The fragment as loaded.
            content: Its body.

        Raises:
            _CanaryError: Always.
        """
        _raise_quoting(f"{fragment.title}: {content}")
        raise AssertionError("unreachable")  # pragma: no cover


def _exploding_llm_factory() -> Callable[..., Callable[[str], str]]:
    """Return a reflect/letter LLM factory whose completion fails quoting its prompt."""

    def factory(*_args: object, **_kwargs: object) -> Callable[[str], str]:
        def _complete(prompt: str) -> str:
            _raise_quoting(prompt)
            raise AssertionError("unreachable")  # pragma: no cover

        return _complete

    return factory


def _write_fragment(vault: Path) -> None:
    """Write one fragment carrying the sentinel in its filename, title and body."""
    notes = vault / "01-Fragments" / "Notes"
    notes.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(
        content=f"{_WRITING}\n",
        type="fragment",
        id="frag-canary",
        title=f"Letter about {SENTINEL}",
        source={"platform": "markdown", "author": "self"},
        privacy_tier="personal",
    )
    (notes / f"{SENTINEL}.md").write_text(frontmatter.dumps(post), encoding="utf-8")


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded vault holding one sentinel-bearing fragment."""
    vault = seed_vault(tmp_path / "vault")
    _write_fragment(vault)
    return vault


@pytest.fixture(name="api")
def _api(vault: Path) -> Iterator[TestClient]:
    """Yield a single-consumer client whose models fail quoting their prompts."""
    app = build_app(
        vault_path=vault,
        verifier=verifier({CONSUMER: (STRONG_TOKEN,)}),
        reflect_llm_factory=_exploding_llm_factory,
        letter_llm_factory=_exploding_llm_factory,
    )
    with TestClient(app, raise_server_exceptions=False) as opened:
        yield opened


@pytest.fixture(name="logs")
def _logs() -> Iterator[list[str]]:
    """Capture every record while logging is configured as a managed vault's."""
    managed = content_free_logs_enabled({MANAGED_VAULT_ENV: "1"})
    with content_free_logging(managed), every_log_record() as texts:
        yield texts


def _assert_content_free(logs: list[str], *, logged: bool = True) -> None:
    """Assert no record quoted the sentinel, and that the failure was logged.

    Args:
        logs: Every captured record.
        logged: Whether the path under test records its failure at all. An
            MCP tool's exception is answered as a refusal without a record, and
            for that the canary asserts only that nothing else on the path
            quoted the owner.
    """
    assert logs, "no record was captured at all"
    leaked = [text for text in logs if SENTINEL in text]
    assert leaked == []
    named = any(_CanaryError.__qualname__ in text for text in logs)
    assert named is logged, "the failure was not logged as expected"


def _journal_headers() -> dict[str, str]:
    """Return headers for the journal routes."""
    return headers(minor=_MINOR, ceiling="personal")


def _put_journal(api: TestClient) -> int:
    """PUT the sentinel-bearing journal entry; return the status."""
    return api.put(
        f"/v1/journal-entries/{_EXTERNAL_ID}",
        json={"content": _WRITING, "timestamp": _TIMESTAMP, "tier": "personal"},
        headers=_journal_headers(),
    ).status_code


def test_a_failing_classification_job_logs_no_content(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("creek.classify.classify_engine.LLMClassifier", _ExplodingModel)
    accepted = api.post(CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers())
    body = await_job(api, accepted.json()["job_id"], headers())

    assert body["state"] == "failed"
    _assert_content_free(logs)


def test_a_failing_classification_tool_logs_no_content(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("creek_mcp.httpapi.pipeline.classify_tool", _explode)
    accepted = api.post(CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers())
    body = await_job(api, accepted.json()["job_id"], headers())

    assert body["state"] == "failed"
    _assert_content_free(logs)


@pytest.mark.parametrize("method", ["embeddings", "eddies", "threads"])
def test_a_failing_link_logs_no_content(
    api: TestClient,
    logs: list[str],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    monkeypatch.setattr(embeddings_module, "_load_sentence_transformer", _explode)
    response = api.post(LINKS_PATH, json={"method": method}, headers=headers())
    if response.status_code == _HTTP_ACCEPTED:
        await_job(api, response.json()["job_id"], headers())

    assert response.status_code != _HTTP_OK
    _assert_content_free(logs)


def _upload_body(filename: str) -> dict[str, Any]:
    """Return an upload of the owner's writing under *filename*."""
    return {
        "filename": filename,
        "content_base64": base64.b64encode(f"{_WRITING}\n".encode()).decode("ascii"),
        "external_id": "adepthood:doc:canary-2211",
        "tier": "personal",
    }


def test_a_failing_upload_logs_no_content(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("creek_mcp.tools.upload.vault_lock", _explode)
    response = api.post(
        UPLOAD_PATH,
        json=_upload_body(f"{SENTINEL}.md"),
        headers=headers(ceiling="personal"),
    )

    assert response.status_code != _HTTP_OK
    _assert_content_free(logs)


def test_a_failing_journal_put_logs_no_content(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("creek_mcp.tools.journal.ledger_for_source", _explode)

    assert _put_journal(api) != _HTTP_OK
    _assert_content_free(logs)


def test_a_failing_journal_delete_logs_no_content(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _put_journal(api) == _HTTP_OK
    monkeypatch.setattr(journal_module, "_tomb_provenance", _explode)
    response = api.request(
        "DELETE", f"/v1/journal-entries/{_EXTERNAL_ID}", headers=_journal_headers()
    )

    assert response.status_code != _HTTP_OK
    _assert_content_free(logs)


def test_a_failing_reflection_logs_no_content(api: TestClient, logs: list[str]) -> None:
    response = api.post(
        REFLECTIONS_PATH,
        json={"content": _WRITING, "max_notes": 2},
        headers=headers(ceiling="personal"),
    )

    assert response.status_code != _HTTP_OK
    _assert_content_free(logs)


def test_a_failing_letter_logs_no_content(api: TestClient, logs: list[str]) -> None:
    """The call that places the entry fails first, and only its type is named."""
    response = api.post(
        "/v1/letters/adepthood-voicedraft-canary",
        json={
            "content": _WRITING,
            "note": {"kind": "pattern", "anchor_text": SENTINEL, "note": _WRITING},
            "tier": "personal",
            "title": f"To {SENTINEL}",
        },
        headers=headers(ceiling="personal"),
    )

    assert response.status_code != _HTTP_OK
    _assert_content_free(logs)


def test_a_failing_export_logs_no_content(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export_module, "build_page", _explode)
    response = api.get(EXPORT_PATH, headers=headers())

    assert response.status_code != _HTTP_OK
    _assert_content_free(logs)


def test_a_failing_mcp_tool_logs_no_content(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("creek.classify.classify_engine.LLMClassifier", _ExplodingModel)
    session = open_session(api)
    result = rpc(
        api,
        session["headers"],
        "tools/call",
        {"name": "creek.classify", "arguments": {"method": "llm"}},
    )

    assert result["isError"] is True
    _assert_content_free(logs, logged=False)


def test_the_access_log_keeps_its_five_fields_through_failure(
    api: TestClient, logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every request, failed or not, leaves one five-field line and no content."""
    upload = api.post(
        UPLOAD_PATH,
        json=_upload_body(f"{SENTINEL}.md"),
        headers=headers(ceiling="personal"),
    )
    assert upload.status_code == _HTTP_OK
    assert _put_journal(api) == _HTTP_OK
    monkeypatch.setattr(export_module, "build_page", _explode)
    api.get(EXPORT_PATH, headers=headers())

    access = [
        match.group(1, 2)
        for match in map(_ACCESS_FIELDS.match, logs)
        if match is not None
    ]
    assert access == [
        ("POST", UPLOAD_PATH),
        ("PUT", "/v1/journal-entries/{external_id}"),
        ("GET", EXPORT_PATH),
    ]
    _assert_content_free(logs)
