"""Versioned ``/v1`` Voice Draft storage and recall (#1727).

These tests drive the HTTP boundary and inspect the resulting vault bytes.  A
contract-only stub would therefore fail beside an implementation that wrote an
ordinary user fragment: the same journey proves routing, idempotency,
retraction, privacy admission, and the AI-attribution guarantee.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

import frontmatter
from pydantic import ValidationError

from creek.config import CreekConfig
from creek.generate.voice import _eligible_register
from creek.ingest.ledger import ledger_dir
from creek.link.embeddings import (
    CachedEmbedding,
    EmbeddingLinker,
    cache_contains_fragment_ids,
    embeddings_cache_path,
)
from creek.vault.index import index_path, open_index
from creek.vault.reader import try_load_fragment
from creek.vault.writer import INDEX_FILENAME as WRITER_INDEX_FILENAME
from creek_mcp.api.bundle import build_bundle
from creek_mcp.api.models import (
    CAPABILITY_SINCE_MINOR,
    CONTRACT_MINOR,
    VOICE_DRAFT_ABSENT_DELETE_SINCE_MINOR,
    Capability,
    ErrorCode,
    VoiceDraftAttribution,
    VoiceDraftDeleteResponse,
    VoiceDraftReadResponse,
    VoiceDraftUpsertResponse,
)
from creek_mcp.audit import MCP_AUDIT_RELPATH
from tests.v1_api_support import (
    CAPABILITIES_PATH,
    client,
    envelope,
    headers,
    seed_vault,
)

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

_OK: Final[int] = 200
_PRIVACY_REFUSED: Final[int] = 403
_INVALID_REQUEST: Final[int] = 422
_INTERNAL_ERROR: Final[int] = 500
_UNAVAILABLE: Final[int] = 503
_OLD_MINOR: Final[str] = "0.14"
_REFUSING_MINOR: Final[str] = "0.61"
"""The last minor that is refused a delete of an absent draft (#1854)."""
_EXTERNAL_ID: Final[str] = "adepthood-voicedraft-7f4132"
_DRAFT_PATH: Final[str] = f"/v1/voice-drafts/{_EXTERNAL_ID}"
_BODY: Final[str] = "A synthetic expanded reflection about patient attention."


def _request(
    *,
    content: str = _BODY,
    title: str | None = "Patient attention",
    tier: str = "open",
) -> dict[str, Any]:
    """Return one valid Voice Draft upsert body."""
    body: dict[str, Any] = {"content": content, "tier": tier}
    if title is not None:
        body["title"] = title
    return body


def _put(
    vault: Path,
    body: dict[str, Any] | None = None,
    *,
    ceiling: str = "open",
    minor: str = CONTRACT_MINOR,
    external_id: str = _EXTERNAL_ID,
) -> httpx.Response:
    """Upsert a draft through the real Starlette adapter."""
    with client(vault_path=vault) as test_client:
        return test_client.put(
            f"/v1/voice-drafts/{external_id}",
            json=_request() if body is None else body,
            headers=headers(ceiling=ceiling, minor=minor),
        )


def _get(
    vault: Path,
    *,
    ceiling: str = "open",
    minor: str = CONTRACT_MINOR,
    external_id: str = _EXTERNAL_ID,
) -> httpx.Response:
    """Recall a draft through the real Starlette adapter."""
    with client(vault_path=vault) as test_client:
        return test_client.get(
            f"/v1/voice-drafts/{external_id}",
            headers=headers(ceiling=ceiling, minor=minor),
        )


def _delete(
    vault: Path,
    *,
    ceiling: str = "open",
    minor: str = CONTRACT_MINOR,
    external_id: str = _EXTERNAL_ID,
) -> httpx.Response:
    """Retract a draft through the real Starlette adapter."""
    with client(vault_path=vault) as test_client:
        return test_client.delete(
            f"/v1/voice-drafts/{external_id}",
            headers=headers(ceiling=ceiling, minor=minor),
        )


def _draft_files(vault: Path) -> list[Path]:
    """Return the deterministic Voice Draft note files, excluding lock files."""
    return sorted((vault / "11-Other-Authors" / "ai-as-user").glob("*.md"))


def _error_shape(response: httpx.Response) -> tuple[int, str, str]:
    """Return the non-correlating portion of an error envelope."""
    body = envelope(response)
    return response.status_code, str(body["code"]), str(body["message"])


def test_current_clients_negotiate_the_voice_drafts_capability(tmp_path: Path) -> None:
    """The capability is advertised only from the minor that publishes it."""
    vault = seed_vault(tmp_path / "vault")
    with client(vault_path=vault) as test_client:
        current = envelope(
            test_client.get(CAPABILITIES_PATH, headers=headers(ceiling="open"))
        )
        old = envelope(
            test_client.get(
                CAPABILITIES_PATH,
                headers=headers(ceiling="open", minor=_OLD_MINOR),
            )
        )

    assert Capability.VOICE_DRAFTS.value in current["capabilities"]
    assert Capability.VOICE_DRAFTS.value not in old["capabilities"]
    assert CAPABILITY_SINCE_MINOR[Capability.VOICE_DRAFTS] == "0.15"


def test_upsert_files_an_ai_attributed_voice_neutral_fragment(tmp_path: Path) -> None:
    """A Voice Draft is durable AI material and never owner-voice evidence."""
    vault = seed_vault(tmp_path / "vault")

    response = _put(vault)

    assert response.status_code == _OK
    parsed = VoiceDraftUpsertResponse.model_validate(envelope(response))
    assert parsed.external_id == _EXTERNAL_ID
    assert parsed.action.value == "created"
    assert parsed.attribution == VoiceDraftAttribution()
    files = _draft_files(vault)
    assert len(files) == 1
    assert _EXTERNAL_ID not in files[0].name
    assert "Patient-attention" not in files[0].name
    post = frontmatter.load(str(files[0]))
    assert post["voice_draft"]["external_id"] == _EXTERNAL_ID
    assert post["source"]["platform"] == "other"
    assert post["source"]["author"] == "ai"
    assert post["source"]["author_slug"] == "ai-as-user"
    assert post["voice_weight"] == 0.0
    assert post.content == _BODY

    loaded = try_load_fragment(files[0])
    assert loaded is not None
    fragment, _body, _raw = loaded
    assert fragment.id == parsed.fragment_id
    assert _eligible_register(fragment, allow_intimate=True) is None


def test_same_external_id_is_unchanged_then_updates_one_document(
    tmp_path: Path,
) -> None:
    """Caller identity, not title or content, owns the one durable document."""
    vault = seed_vault(tmp_path / "vault")
    first = VoiceDraftUpsertResponse.model_validate(envelope(_put(vault)))

    unchanged = VoiceDraftUpsertResponse.model_validate(envelope(_put(vault)))
    updated = VoiceDraftUpsertResponse.model_validate(
        envelope(
            _put(
                vault,
                _request(content="Revised synthetic draft.", title="Revised"),
            )
        )
    )
    recalled = VoiceDraftReadResponse.model_validate(envelope(_get(vault)))

    assert unchanged.action.value == "unchanged"
    assert updated.action.value == "updated"
    assert first.fragment_id == unchanged.fragment_id == updated.fragment_id
    assert recalled.fragment_id == first.fragment_id
    assert recalled.content == "Revised synthetic draft."
    assert recalled.title == "Revised"
    assert recalled.attribution == VoiceDraftAttribution()
    assert len(_draft_files(vault)) == 1


def test_two_external_ids_remain_distinct(tmp_path: Path) -> None:
    """The idempotency test is not green because all writes share one file."""
    vault = seed_vault(tmp_path / "vault")

    first = VoiceDraftUpsertResponse.model_validate(envelope(_put(vault)))
    second = VoiceDraftUpsertResponse.model_validate(
        envelope(_put(vault, external_id="adepthood-voicedraft-other"))
    )

    assert first.fragment_id != second.fragment_id
    assert len(_draft_files(vault)) == 2


def test_omitted_title_uses_a_content_free_placeholder(tmp_path: Path) -> None:
    """No title is synthesized from model prose or the caller-owned id."""
    vault = seed_vault(tmp_path / "vault")

    assert _put(vault, _request(title=None)).status_code == _OK

    recalled = VoiceDraftReadResponse.model_validate(envelope(_get(vault)))
    assert recalled.title == "Voice draft"


def test_personal_draft_requires_personal_ceiling_for_write_and_read(
    tmp_path: Path,
) -> None:
    """Declared and existing tiers are both admitted before bytes cross."""
    vault = seed_vault(tmp_path / "vault")

    refused_write = _put(vault, _request(tier="personal"))
    assert _error_shape(refused_write)[0:2] == (
        _PRIVACY_REFUSED,
        ErrorCode.PRIVACY_REFUSED.value,
    )
    assert _draft_files(vault) == []

    assert _put(vault, _request(tier="personal"), ceiling="personal").status_code == _OK
    hidden = _get(vault, ceiling="open")
    missing = _get(vault, ceiling="open", external_id="never-written")
    assert _error_shape(hidden) == _error_shape(missing)
    recalled = VoiceDraftReadResponse.model_validate(
        envelope(_get(vault, ceiling="personal"))
    )
    assert recalled.content == _BODY
    assert recalled.tier.value == "personal"


def test_open_caller_cannot_overwrite_an_existing_personal_draft(
    tmp_path: Path,
) -> None:
    """An incoming open tier cannot bypass the read gate on the old bytes."""
    vault = seed_vault(tmp_path / "vault")
    assert _put(vault, _request(tier="personal"), ceiling="personal").status_code == _OK

    refused = _put(vault, _request(content="replacement", tier="open"))

    assert _error_shape(refused)[0:2] == (
        _PRIVACY_REFUSED,
        ErrorCode.PRIVACY_REFUSED.value,
    )
    recalled = VoiceDraftReadResponse.model_validate(
        envelope(_get(vault, ceiling="personal"))
    )
    assert recalled.content == _BODY
    assert recalled.tier.value == "personal"


def test_delete_retracts_only_the_addressed_draft_after_read_admission(
    tmp_path: Path,
) -> None:
    """A later INTIMATE reclassification can retract a previously mirrored draft."""
    vault = seed_vault(tmp_path / "vault")
    assert _put(vault, _request(tier="personal"), ceiling="personal").status_code == _OK
    assert _put(vault, external_id="adepthood-voicedraft-other").status_code == _OK

    refused = _delete(vault, ceiling="open")
    assert refused.status_code == _PRIVACY_REFUSED
    assert len(_draft_files(vault)) == 2

    deleted = VoiceDraftDeleteResponse.model_validate(
        envelope(_delete(vault, ceiling="personal"))
    )
    assert deleted.external_id == _EXTERNAL_ID
    assert deleted.action == "deleted"
    assert _get(vault, ceiling="personal").status_code == _PRIVACY_REFUSED
    assert _get(vault, external_id="adepthood-voicedraft-other").status_code == _OK
    assert len(_draft_files(vault)) == 1


def test_a_repeated_delete_confirms_the_draft_is_absent(tmp_path: Path) -> None:
    """A retry after a lost acknowledgement gets the same confirmation (#1854)."""
    vault = seed_vault(tmp_path / "vault")
    assert _put(vault).status_code == _OK

    first = _delete(vault)
    second = _delete(vault)
    never_written = _delete(vault, external_id="never-written")

    assert first.status_code == second.status_code == never_written.status_code == _OK
    assert envelope(first) == envelope(second)
    assert envelope(second) == {
        "status": "ok",
        "tier_ceiling": "open",
        "external_id": _EXTERNAL_ID,
        "action": "deleted",
    }
    assert envelope(never_written)["external_id"] == "never-written"


def test_a_prior_minor_is_still_refused_an_absent_draft(tmp_path: Path) -> None:
    """A caller below 0.62 is answered exactly as its contract published."""
    vault = seed_vault(tmp_path / "vault")
    assert VOICE_DRAFT_ABSENT_DELETE_SINCE_MINOR == "0.62"
    assert _put(vault).status_code == _OK

    assert _delete(vault, minor=_REFUSING_MINOR).status_code == _OK

    assert _error_shape(_delete(vault, minor=_REFUSING_MINOR)) == _error_shape(
        _get(vault)
    )


def test_a_draft_above_the_ceiling_is_never_reported_absent(tmp_path: Path) -> None:
    """The idempotent answer is for an empty slot, not for one it may not read."""
    vault = seed_vault(tmp_path / "vault")
    assert _put(vault, _request(tier="personal"), ceiling="personal").status_code == _OK

    refused = _delete(vault, ceiling="open")

    assert refused.status_code == _PRIVACY_REFUSED
    assert len(_draft_files(vault)) == 1


def _seed_traces(vault: Path, fragment_id: str, filename: str) -> Path:
    """Leave one trace of the draft in every derived store; return the cache.

    The link pass reads ``01-Fragments`` only, so no writer embeds a draft
    today; the rows are planted to prove the delete does not rely on that.
    """
    with open_index(vault) as index:
        assert [row.id for row in index.iter()] == [fragment_id]
    cache = embeddings_cache_path(vault)
    linker = EmbeddingLinker(config=CreekConfig().embeddings)
    linker.save_cache(
        {
            cached: CachedEmbedding(
                fragment_id=cached,
                content_hash="0" * 64,
                model_name="synthetic",
                vector=[0.1, 0.2],
                computed_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
            for cached in (fragment_id, "frag-kept")
        },
        cache,
    )
    ledger = ledger_dir(vault) / "synthetic.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({"fragment_id": fragment_id, "source_key": "synthetic"}) + "\n",
        encoding="utf-8",
    )
    folder = vault / "11-Other-Authors" / "ai-as-user"
    (folder / WRITER_INDEX_FILENAME).write_text(
        json.dumps({"id": fragment_id, "filename": filename}) + "\n", encoding="utf-8"
    )
    return cache


def _files_naming(vault: Path, needle: str) -> list[str]:
    """Return every file in the vault whose bytes hold *needle*."""
    return sorted(
        path.relative_to(vault).as_posix()
        for path in vault.rglob("*")
        if path.is_file() and needle.encode() in path.read_bytes()
    )


def test_delete_purges_every_derived_trace_of_the_draft(tmp_path: Path) -> None:
    """Index row, cached vector and ledger rows go with the note (#1854)."""
    vault = seed_vault(tmp_path / "vault")
    title = "Synthetic withdrawn title"
    stored = envelope(_put(vault, _request(title=title)))
    fragment_id = str(stored["fragment_id"])
    [note] = _draft_files(vault)
    cache = _seed_traces(vault, fragment_id, note.name)
    assert len(_files_naming(vault, fragment_id)) >= 4
    assert index_path(vault).relative_to(vault).as_posix() in _files_naming(
        vault, title
    )

    assert _delete(vault).status_code == _OK

    assert not cache_contains_fragment_ids(cache, [fragment_id])
    assert cache_contains_fragment_ids(cache, ["frag-kept"])
    assert _files_naming(vault, fragment_id) == []
    assert _files_naming(vault, title) == []


def test_an_unverifiable_purge_is_retryable_and_a_retry_finishes_it(
    tmp_path: Path,
) -> None:
    """Success is never claimed over a cache that could not be read.

    The note is gone by then, so the retry meets an empty slot: it must still
    finish the purge before it confirms.
    """
    vault = seed_vault(tmp_path / "vault")
    fragment_id = str(envelope(_put(vault))["fragment_id"])
    [note] = _draft_files(vault)
    cache = _seed_traces(vault, fragment_id, note.name)
    readable = cache.read_bytes()
    cache.write_bytes(b"not a parquet file")

    broken = _delete(vault)
    still_broken = _delete(vault)
    cache.write_bytes(readable)
    finished = _delete(vault)

    for response in (broken, still_broken):
        assert _error_shape(response)[0:2] == (
            _UNAVAILABLE,
            ErrorCode.TEMPORARILY_UNAVAILABLE.value,
        )
    assert _draft_files(vault) == []
    assert finished.status_code == _OK
    assert _files_naming(vault, fragment_id) == []


def test_a_deleted_draft_can_be_written_again(tmp_path: Path) -> None:
    """The purge leaves nothing that blocks the same id from being reused."""
    vault = seed_vault(tmp_path / "vault")
    first = envelope(_put(vault))
    assert _delete(vault).status_code == _OK

    again = _put(vault)

    assert envelope(again)["action"] == "created"
    assert envelope(again)["fragment_id"] == first["fragment_id"]
    assert _get(vault).status_code == _OK


def test_malformed_requests_write_nothing(tmp_path: Path) -> None:
    """Blank content and unusable path ids fail before vault mutation."""
    vault = seed_vault(tmp_path / "vault")

    blank = _put(vault, _request(content="   "))
    bad_id_responses = (
        _put(vault, external_id="%20"),
        _get(vault, external_id="%20"),
        _delete(vault, external_id="%20"),
    )

    assert blank.status_code == _INVALID_REQUEST
    assert {response.status_code for response in bad_id_responses} == {_INVALID_REQUEST}
    assert _draft_files(vault) == []


def test_voice_draft_audit_never_records_prose_title_or_external_id(
    tmp_path: Path,
) -> None:
    """Audit attempts retain useful shape metadata without protected strings."""
    vault = seed_vault(tmp_path / "vault")
    protected_title = "private synthetic title"
    protected_body = "private synthetic body that must not enter audit bytes"

    assert (
        _put(
            vault,
            _request(content=protected_body, title=protected_title),
        ).status_code
        == _OK
    )
    assert _get(vault).status_code == _OK
    assert _delete(vault).status_code == _OK

    audit_text = (vault / MCP_AUDIT_RELPATH).read_text(encoding="utf-8")
    entries = [json.loads(line) for line in audit_text.splitlines()]
    assert protected_body not in audit_text
    assert protected_title not in audit_text
    assert _EXTERNAL_ID not in audit_text
    assert [entry["tool"] for entry in entries] == [
        "creek.voice-draft.upsert",
        "creek.voice-draft.read",
        "creek.voice-draft.delete",
    ]
    assert entries[0]["args_summary"] == {
        "body_len": len(protected_body),
        "has_external_id": True,
        "has_title": True,
        "tier": "open",
    }


def test_every_verb_refuses_a_redirected_ai_author_namespace(
    tmp_path: Path,
) -> None:
    """A parent symlink cannot move draft bytes outside their fixed subtree."""
    vault = seed_vault(tmp_path / "vault")
    assert _put(vault).status_code == _OK
    namespace = vault / "11-Other-Authors"
    redirected = tmp_path / "redirected-authors"
    namespace.rename(redirected)
    namespace.symlink_to(redirected, target_is_directory=True)
    stored = next((redirected / "ai-as-user").glob("*.md"))
    before = stored.read_bytes()

    responses = (
        _get(vault),
        _put(vault, _request(content="must not escape")),
        _delete(vault),
    )

    assert {
        (response.status_code, envelope(response)["code"]) for response in responses
    } == {(_INTERNAL_ERROR, ErrorCode.INTERNAL_ERROR.value)}
    assert stored.read_bytes() == before


def test_old_minor_is_refused_every_voice_draft_route(tmp_path: Path) -> None:
    """A client that cannot negotiate the models cannot guess the endpoints."""
    vault = seed_vault(tmp_path / "vault")

    responses = (
        _put(vault, minor=_OLD_MINOR),
        _get(vault, minor=_OLD_MINOR),
        _delete(vault, minor=_OLD_MINOR),
    )

    assert {response.status_code for response in responses} == {409}
    assert {envelope(response)["code"] for response in responses} == {
        ErrorCode.INCOMPATIBLE_VERSION.value
    }
    assert _draft_files(vault) == []


def test_bundle_publishes_all_voice_draft_models_without_example_prose() -> None:
    """The vendored artifact carries schemas and content-free worked responses."""
    bundle = build_bundle()
    required = {
        "VoiceDraftAttribution",
        "VoiceDraftDeleteResponse",
        "VoiceDraftReadResponse",
        "VoiceDraftUpsertRequest",
        "VoiceDraftUpsertResponse",
    }

    assert {f"schemas/{name}.schema.json" for name in required} <= set(bundle)
    assert "examples/voice-drafts/success.json" in bundle
    assert "examples/voice-drafts/empty.json" in bundle
    assert _BODY not in "".join(bundle.values())


def test_attribution_schema_cannot_describe_owner_authorship() -> None:
    """The AI attribution promise is fixed vocabulary, not advisory prose."""
    try:
        VoiceDraftAttribution.model_validate(
            {"author": "self", "author_slug": "ai-as-user", "voice_weight": 0.0}
        )
    except ValidationError:
        pass
    else:
        raise AssertionError("owner authorship must be inexpressible for a Voice Draft")


def test_attribution_schema_cannot_describe_nonzero_voice_weight() -> None:
    """The zero voice weight is a closed value, not a producer convention."""
    try:
        VoiceDraftAttribution.model_validate(
            {"author": "ai", "author_slug": "ai-as-user", "voice_weight": 0.1}
        )
    except ValidationError:
        pass
    else:
        raise AssertionError("nonzero voice weight must be inexpressible")
