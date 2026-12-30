"""``creek.author`` embeds on the route its vault is set up with (#2626).

A hosted vault has no local embedding model. Its notes were embedded by the
shared pool, or with the writer's own key, and the Writing Desk compared them
with a question that it could only embed locally, so it found none. Every test
here runs with the local model missing, against a route whose every request is
recorded.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek.author.models import ZERO_EVIDENCE_WARNING
from creek.classify.llm.consent import MANAGED_VAULT_ENV
from creek.classify.llm.providers import REQUEST_KEY_REJECTED_REASON
from creek.classify.llm.request_key import RequestKey
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek_mcp import server as server_mod
from creek_mcp.policy import Transport
from creek_mcp.server import build_server
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.author import author_tool
from creek_mcp.tools.link import link_tool
from tests.helpers import write_fragment_file
from tests.pool_support import (
    PINNED_EMBED_MODEL,
    PINNED_MODEL,
    EmbeddingPool,
    embedding_pin,
    fake_vector,
    pin_pool_manifest,
    pool_listing,
)
from tests.test_v1_api_link_request_key import CANARY_KEY, _vector, _Vendor

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_QUERY: Final[str] = "How do I steady myself before speaking?"
"""Shares no word with any note, so only the vectors can choose one."""

_TITLES: Final[dict[str, tuple[str, PrivacyTier]]] = {
    "frag-lectern": ("Breathing at a lectern", PrivacyTier.OPEN),
    "frag-bread": ("Rye bread, third attempt", PrivacyTier.OPEN),
    "frag-gate": ("Paint for the garden gate", PrivacyTier.OPEN),
    "frag-diary": ("What my sister said", PrivacyTier.PERSONAL),
    "frag-secret": ("SENTINEL-INTIMATE-2626", PrivacyTier.INTIMATE),
}

_CONFIG: Final[str] = f"""\
llm:
  default: {{provider: ollama, model: "{PINNED_MODEL}"}}
  generation: {{provider: pool, model: "{PINNED_MODEL}"}}
author:
  retrieval_top_k: 1
"""
"""Generation on the pool, and a desk that cites the one best note."""


def _no_local_model(*_args: object, **_kwargs: object) -> object:
    """Fail as an image without the ``embeddings`` extra does."""
    msg = "no local model on this image"
    raise OSError(msg)


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A hosted vault with five notes, no local model and no route yet."""
    monkeypatch.setenv(MANAGED_VAULT_ENV, "1")
    monkeypatch.setattr(
        "creek.link.embeddings._load_sentence_transformer", _no_local_model
    )
    root = tmp_path / "vault"
    for fragment_id, (title, tier) in _TITLES.items():
        write_fragment_file(
            vault=root,
            fragment=Fragment(
                id=fragment_id,
                title=title,
                source=FragmentSource(platform=SourcePlatform.JOURNAL),
                privacy_tier=tier,
            ),
            body="",
        )
    config = root / "00-Creek-Meta" / "creek_config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(_CONFIG, encoding="utf-8")
    return root


@pytest.fixture
def pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EmbeddingPool]:
    """The attested pool, pinned as this vault's route."""
    served = EmbeddingPool({"/v1/models": pool_listing(PINNED_EMBED_MODEL)})
    served.pin(monkeypatch)
    pin_pool_manifest(tmp_path, monkeypatch, embedding=embedding_pin())
    try:
        yield served
    finally:
        served.close()


def _author(
    vault: Path, ceiling: TierCeiling = TierCeiling.OPEN, **kwargs: Any
) -> dict[str, Any]:
    """Ask the desk the question, with its deterministic voice."""
    return author_tool(
        vault_path=vault, query=_QUERY, privacy_tier_ceiling=ceiling, **kwargs
    )


def _cited(response: dict[str, Any]) -> set[str]:
    """Return the notes the draft cites."""
    return {fid for claim in response["claims"] for fid in claim["source_fragments"]}


def _best(vectors: Any, admitted: set[PrivacyTier]) -> str:
    """Return the admitted note *vectors* places closest to the question."""

    def _score(fragment_id: str) -> float:
        left, right = vectors(_QUERY), vectors(_TITLES[fragment_id][0])
        norm = sum(x * x for x in left) * sum(y * y for y in right)
        return float(sum(x * y for x, y in zip(left, right, strict=True)) / norm**0.5)

    return max(
        (fid for fid, note in _TITLES.items() if note[1] in admitted), key=_score
    )


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "not-yet-linked"])
@pytest.mark.parametrize(
    ("ceiling", "admitted"),
    [
        (TierCeiling.OPEN, {PrivacyTier.OPEN}),
        (TierCeiling.PERSONAL, {PrivacyTier.OPEN, PrivacyTier.PERSONAL}),
    ],
)
def test_a_pool_vault_is_grounded_in_the_note_the_pool_ranks_first(
    vault: Path,
    pool: EmbeddingPool,
    ceiling: TierCeiling,
    admitted: set[PrivacyTier],
    linked: bool,
) -> None:
    """The one cited note is the pool's closest, and no intimate text left."""
    if linked:
        assert link_tool(vault_path=vault, method="embeddings")["status"] == "ok"

    response = _author(vault, ceiling)

    assert response["status"] == "ok"
    assert _cited(response) == {_best(fake_vector, admitted)}
    assert ZERO_EVIDENCE_WARNING not in response["warnings"]
    assert "SENTINEL-INTIMATE-2626" not in json.dumps(pool.bodies)


def test_a_linked_vault_sends_the_pool_only_the_question(
    vault: Path, pool: EmbeddingPool
) -> None:
    """The notes' saved vectors are used; none of their text is sent again."""
    link_tool(vault_path=vault, method="embeddings")
    before = len(pool.embedding_bodies())

    _author(vault)

    asked = pool.embedding_bodies()[before:]
    assert asked
    assert {text for body in asked for text in body["input"]} == {_QUERY}
    assert {body["tier"] for body in asked} == {"open"}


@pytest.mark.parametrize("ceiling", [TierCeiling.INTIMATE, TierCeiling.ALL])
def test_a_request_that_may_be_intimate_is_never_sent(
    vault: Path, pool: EmbeddingPool, ceiling: TierCeiling
) -> None:
    """Such a request needs a local model; with none the draft says it has no notes."""
    link_tool(vault_path=vault, method="embeddings")
    before = len(pool.embedding_bodies())

    response = _author(vault, ceiling)

    assert response["status"] == "ok"
    assert pool.embedding_bodies()[before:] == []
    assert _cited(response) == set()
    assert ZERO_EVIDENCE_WARNING in response["warnings"]


def test_a_dry_run_embeds_on_the_same_route(vault: Path, pool: EmbeddingPool) -> None:
    """The plan counts the note a draft would cite."""
    response = _author(vault, dry_run=True)
    assert response["evidence"]["source_fragments"] == 1
    assert pool.embedding_bodies()


def test_a_writers_key_grounds_the_desk_and_never_carries_an_intimate_note(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no pool, the key the link pass embeds with embeds the question."""
    vendor = _Vendor(monkeypatch)
    key = RequestKey("openai", CANARY_KEY)

    response = _author(vault, TierCeiling.PERSONAL, request_key=key)

    admitted = {PrivacyTier.OPEN, PrivacyTier.PERSONAL}
    assert _cited(response) == {_best(_vector, admitted)}
    assert _QUERY in vendor.texts_sent()
    assert "SENTINEL-INTIMATE-2626" not in vendor.texts_sent()


def test_a_key_the_vendor_refuses_is_said_as_such(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer is told to replace the key, not that the desk failed."""
    _Vendor(monkeypatch, status=401)
    response = _author(vault, request_key=RequestKey("openai", CANARY_KEY))
    assert response["status"] == "error"
    assert response["reason"] == REQUEST_KEY_REJECTED_REASON


def test_with_no_route_at_all_the_warning_stays(vault: Path) -> None:
    """Nothing can embed the question, so nothing is cited and the draft says so."""
    response = _author(vault)
    assert response["status"] == "ok"
    assert _cited(response) == set()
    assert ZERO_EVIDENCE_WARNING in response["warnings"]


def test_the_server_hands_the_desk_the_calls_own_key(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key bound to the call reaches the tool that picks the route."""
    key = RequestKey("openai", CANARY_KEY)
    seen: list[object] = []

    def _record(**kwargs: object) -> dict[str, Any]:
        seen.append(kwargs["request_key"])
        return {"status": "error", "tool": "creek.author"}

    monkeypatch.setattr(server_mod, "author_tool", _record)
    monkeypatch.setattr(server_mod, "bound_request_key", lambda: key)
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    asyncio.run(server.call_tool("creek.author", {"query": _QUERY}))

    assert seen == [key]
