"""The reports and the desk that compare vectors use the vault's route (#2633).

A hosted vault has no local embedding model. The Unnamed digest could only
embed its titles on one, so it refused. The paradox report, the synchronicity
report and the Writing Desk's paradox check embed nothing, but they read only
the saved vectors a local model wrote, so they passed over every vector the
pool or the writer's own key had saved. Every test here runs with the local
model missing, against a route whose every request is recorded.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest

from creek.author.agents import DeskRoute, OntologySpecialist, default_specialists
from creek.classify.llm.consent import MANAGED_VAULT_ENV
from creek.classify.llm.providers import REQUEST_KEY_REJECTED_REASON
from creek.classify.llm.request_key import RequestKey
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.generate.liminal_judge import LIMINAL_MODEL_UNAVAILABLE_REASON
from creek.generate.paradox import PARADOX_EMBEDDINGS_UNAVAILABLE_REASON
from creek.generate.synchronicity import (
    SYNCHRONICITY_EMBEDDINGS_UNAVAILABLE_REASON,
)
from creek.link.embeddings import EMBEDDING_MODEL_UNAVAILABLE_REASON
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek_mcp import server as server_mod
from creek_mcp.policy import Transport
from creek_mcp.server import build_server
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools import report as report_mod
from creek_mcp.tools.author import author_tool
from creek_mcp.tools.link import link_tool
from creek_mcp.tools.report import report_tool
from tests.generate.voice_model import FakeVoiceModel, install_configured_model
from tests.helpers import write_fragment_file
from tests.pool_support import (
    PINNED_EMBED_MODEL,
    PINNED_MODEL,
    EmbeddingPool,
    embedding_pin,
    pin_pool_manifest,
    pool_listing,
)
from tests.test_v1_api_link_request_key import CANARY_KEY, _Vendor

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_SENTINEL: Final[str] = "SENTINEL-INTIMATE-2633"
_SHARED: Final[str] = "The river keeps every stone"
_TWINS: Final[tuple[str, str]] = ("Notes 1 & 2", "Notes 2 & 1")
"""Two titles the fake pool gives one vector."""
_ONE_LEFT_OUT: Final[str] = "may compare intimate notes, and this run used none, so 1 "
_BODY: Final[str] = "A body no route is sent"
_EARLY: Final[datetime] = datetime(2025, 1, 5, tzinfo=UTC)
_LATE: Final[datetime] = datetime(2025, 6, 20, tzinfo=UTC)
_TODAY: Final[date] = date(2026, 2, 11)
"""The day every digest is asked for, so no test reads the clock."""

_CONFIG: Final[str] = f"""\
llm:
  default: {{provider: ollama, model: "{PINNED_MODEL}"}}
  generation: {{provider: pool, model: "{PINNED_MODEL}"}}
"""

_PAIR_REPORTS: Final[dict[str, tuple[str, str]]] = {
    "paradox": ("Paradoxes", PARADOX_EMBEDDINGS_UNAVAILABLE_REASON),
    "synchronicity": (
        "Synchronicities",
        SYNCHRONICITY_EMBEDDINGS_UNAVAILABLE_REASON,
    ),
}
"""Each cache-reading report's folder, and its refusal with no vector."""


def _no_local_model(*_args: object, **_kwargs: object) -> object:
    """Fail as an image without the ``embeddings`` extra does."""
    msg = "no local model on this image"
    raise OSError(msg)


class _FixedDate(date):
    """A calendar whose today is :data:`_TODAY`."""

    @classmethod
    def today(cls) -> date:
        """Return the fixed day."""
        return _TODAY


def _pair(vault: Path) -> None:
    """Write two notes with one title, far apart in place and time."""
    for fragment_id, platform, written in (
        ("frag-early", SourcePlatform.DISCORD, _EARLY),
        ("frag-late", SourcePlatform.JOURNAL, _LATE),
    ):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=fragment_id,
                title=_SHARED,
                source=FragmentSource(platform=platform),
                created=written,
                authored_at=written,
                privacy_tier=PrivacyTier.OPEN,
            ),
            body=f"The body of {fragment_id}.",
        )


def _unnamed(vault: Path, name: str, title: str, tier: str | None = "open") -> None:
    """Write one of this week's unnamed notes; ``None`` declares no tier."""
    written = datetime(_TODAY.year, _TODAY.month, _TODAY.day, 12, tzinfo=UTC)
    fragment = Fragment(
        id=f"frag-{name}",
        title=title,
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=written,
        authored_at=written,
    )
    note = frontmatter.Post(_BODY, **fragment.model_dump(mode="json"))
    if tier is None:
        del note["privacy_tier"]
    else:
        note["privacy_tier"] = tier
    folder = vault / "10-Liminal" / "Unnamed"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"frag-{name}.md").write_text(frontmatter.dumps(note), "utf-8")


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A hosted vault with no notes, no local model and no route yet."""
    monkeypatch.setenv(MANAGED_VAULT_ENV, "1")
    monkeypatch.delenv("CREEK_CONFIG", raising=False)
    monkeypatch.setattr(
        "creek.link.embeddings._load_sentence_transformer", _no_local_model
    )
    monkeypatch.setattr(report_mod, "date", _FixedDate)
    root = tmp_path / "vault"
    config = root / "00-Creek-Meta" / "creek_config.yaml"
    config.parent.mkdir(parents=True)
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


@pytest.fixture
def judge(monkeypatch: pytest.MonkeyPatch) -> FakeVoiceModel:
    """A model that calls every pair it is shown a yes."""
    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model)
    return model


def _report(
    vault: Path,
    report_type: str,
    ceiling: TierCeiling = TierCeiling.PERSONAL,
    **kwargs: Any,
) -> dict[str, Any]:
    """Ask for one report."""
    return report_tool(
        vault_path=vault,
        report_type=report_type,
        privacy_tier_ceiling=ceiling,
        **kwargs,
    )


def _titles_sent(pool: EmbeddingPool) -> dict[str, str]:
    """Return every text the pool was asked to embed, with its declared tier."""
    return {
        text: body["tier"] for body in pool.embedding_bodies() for text in body["input"]
    }


def _digest(vault: Path, response: dict[str, Any]) -> str:
    """Return the digest *response* names."""
    assert response["status"] == "ok", response
    [path] = response["report_paths"]
    return (vault / path).read_text(encoding="utf-8")


def _clusters(digest: str) -> str:
    """Return the digest's similarity section."""
    return digest.partition("## Similarity Clusters")[2].partition("\n## ")[0]


# ---- the Unnamed digest, which embeds titles ----


def test_the_unnamed_digest_groups_notes_on_the_pool(
    vault: Path, pool: EmbeddingPool
) -> None:
    """Titles alone are sent, each at its own tier; no body is."""
    _unnamed(vault, "one", _TWINS[0])
    _unnamed(vault, "two", _TWINS[1], "personal")

    section = _clusters(_digest(vault, _report(vault, "unnamed")))

    assert "### Cluster 1" in section
    assert all(title in section for title in _TWINS)
    bodies = pool.embedding_bodies()
    assert sorted(b["tier"] for b in bodies) == ["open", "personal"]
    assert {text for body in bodies for text in body["input"]} == set(_TWINS)
    assert _BODY not in json.dumps(pool.bodies)


def test_the_unnamed_digest_never_sends_an_intimate_title(
    vault: Path, pool: EmbeddingPool
) -> None:
    """It is left out, the digest says so, and the others group correctly.

    The intimate note is written first in path order. Were vectors matched to
    notes by position, the cluster would name it in place of the last twin.
    """
    _unnamed(vault, "a", _SENTINEL, "intimate")
    _unnamed(vault, "b", _TWINS[0])
    _unnamed(vault, "c", _TWINS[1])

    section = _clusters(_digest(vault, _report(vault, "unnamed", TierCeiling.INTIMATE)))

    assert _SENTINEL not in json.dumps(pool.bodies)
    assert "### Cluster 1" in section
    assert all(title in section for title in _TWINS)
    assert _SENTINEL not in section
    assert "frag-a" not in section
    assert _ONE_LEFT_OUT in section


def test_an_unnamed_note_with_no_tier_is_sent_as_personal(
    vault: Path, pool: EmbeddingPool
) -> None:
    """Nobody marked it, so it goes at the stricter of the two sent tiers."""
    _unnamed(vault, "one", "An unmarked note", None)
    _unnamed(vault, "two", "A marked note")

    _digest(vault, _report(vault, "unnamed"))

    assert _titles_sent(pool) == {
        "An unmarked note": "personal",
        "A marked note": "open",
    }


def test_one_note_the_route_may_see_sends_nothing(
    vault: Path, pool: EmbeddingPool
) -> None:
    """A comparison needs two, so the one title stays where it is."""
    _unnamed(vault, "a", _SENTINEL, "intimate")
    _unnamed(vault, "b", _SHARED)

    section = _clusters(_digest(vault, _report(vault, "unnamed", TierCeiling.INTIMATE)))

    assert pool.bodies == []
    assert _ONE_LEFT_OUT in section


@pytest.mark.parametrize("answered", [0, 1], ids=["none", "some"])
def test_a_pool_that_stops_refuses_the_digest(
    tmp_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch, answered: int
) -> None:
    """Half a comparison is not written up as a week with no pattern."""
    served = EmbeddingPool(
        {"/v1/models": pool_listing(PINNED_EMBED_MODEL)},
        fail_embeddings_after=answered,
    )
    served.pin(monkeypatch)
    pin_pool_manifest(tmp_path, monkeypatch, embedding=embedding_pin())
    _unnamed(vault, "one", _SHARED)
    _unnamed(vault, "two", _SHARED, "personal")
    try:
        response = _report(vault, "unnamed")
    finally:
        served.close()

    assert response["status"] == "refused"
    assert response["reason"] == EMBEDDING_MODEL_UNAVAILABLE_REASON
    assert not (vault / "10-Liminal" / "Unnamed" / "Digests").exists()


def test_the_unnamed_digest_embeds_on_the_writers_key(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no pool, the link pass's other route serves the digest too."""
    vendor = _Vendor(monkeypatch)
    _unnamed(vault, "a", _SENTINEL, "intimate")
    _unnamed(vault, "b", _SHARED)
    _unnamed(vault, "c", _SHARED)

    response = _report(
        vault,
        "unnamed",
        TierCeiling.INTIMATE,
        request_key=RequestKey("openai", CANARY_KEY),
    )

    assert "### Cluster 1" in _clusters(_digest(vault, response))
    assert set(vendor.texts_sent()) == {_SHARED}


def test_a_key_the_vendor_refuses_is_said_as_such(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer is told to replace the key, not that a model is missing."""
    _Vendor(monkeypatch, status=401)
    _unnamed(vault, "one", _SHARED)
    _unnamed(vault, "two", _SHARED)

    response = _report(vault, "unnamed", request_key=RequestKey("openai", CANARY_KEY))

    assert response["status"] == "refused"
    assert response["reason"] == REQUEST_KEY_REJECTED_REASON
    assert not (vault / "10-Liminal" / "Unnamed" / "Digests").exists()


def test_the_unnamed_digest_with_no_route_refuses(vault: Path) -> None:
    """Nothing can compare the notes, so nothing is written."""
    _unnamed(vault, "one", _SHARED)
    _unnamed(vault, "two", _SHARED)

    response = _report(vault, "unnamed")

    assert response["status"] == "refused"
    assert response["reason"] == EMBEDDING_MODEL_UNAVAILABLE_REASON


# ---- the paradox and synchronicity reports, which read saved vectors ----


@pytest.mark.parametrize("report_type", _PAIR_REPORTS)
def test_a_pair_report_reads_the_vectors_the_pool_saved(
    vault: Path, pool: EmbeddingPool, judge: FakeVoiceModel, report_type: str
) -> None:
    """The pair is found and judged, and the pool is sent nothing for it."""
    _pair(vault)
    assert link_tool(vault_path=vault, method="embeddings")["status"] == "ok"
    before = len(pool.requests)

    response = _report(vault, report_type)

    assert response["status"] == "ok"
    [note] = response["report_paths"]
    assert _PAIR_REPORTS[report_type][0] in note
    assert judge.prompts
    assert len(pool.requests) == before


@pytest.mark.parametrize("report_type", _PAIR_REPORTS)
def test_a_pair_report_never_pairs_an_intimate_note(
    vault: Path, pool: EmbeddingPool, judge: FakeVoiceModel, report_type: str
) -> None:
    """The pool never saw its title, so it has no vector and no pair."""
    _pair(vault)
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id="frag-secret",
            title=_SENTINEL,
            source=FragmentSource(platform=SourcePlatform.EMAIL),
            created=_LATE,
            privacy_tier=PrivacyTier.INTIMATE,
        ),
        body=_SENTINEL,
    )
    link_tool(vault_path=vault, method="embeddings")

    response = _report(vault, report_type, TierCeiling.INTIMATE)

    assert len(response["report_paths"]) == 1
    assert _SENTINEL not in json.dumps(pool.bodies)
    assert all(_SENTINEL not in prompt for prompt in judge.prompts)


@pytest.mark.parametrize("report_type", _PAIR_REPORTS)
def test_a_pair_report_reads_the_vectors_the_writers_key_saved(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    judge: FakeVoiceModel,
    report_type: str,
) -> None:
    """The same key reads what it wrote; without it the report refuses."""
    vendor = _Vendor(monkeypatch)
    key = RequestKey("openai", CANARY_KEY)
    _pair(vault)
    link_tool(vault_path=vault, method="embeddings", request_key=key)
    before = len(vendor.requests)

    without = _report(vault, report_type)
    assert without["status"] == "refused"
    assert without["reason"] == _PAIR_REPORTS[report_type][1]
    assert judge.prompts == []

    assert len(_report(vault, report_type, request_key=key)["report_paths"]) == 1
    assert len(vendor.requests) == before


@pytest.mark.parametrize("report_type", _PAIR_REPORTS)
def test_a_pair_report_with_no_vector_refuses(
    vault: Path, judge: FakeVoiceModel, report_type: str
) -> None:
    """Nothing was compared, and "nothing found" would say that it was."""
    _pair(vault)

    response = _report(vault, report_type)

    assert response["status"] == "refused"
    assert response["reason"] == _PAIR_REPORTS[report_type][1]
    assert judge.prompts == []


@pytest.mark.parametrize("report_type", _PAIR_REPORTS)
def test_a_pair_report_still_needs_a_model_to_judge(
    vault: Path, pool: EmbeddingPool, report_type: str
) -> None:
    """Close vectors alone never write a note."""
    _pair(vault)
    link_tool(vault_path=vault, method="embeddings")

    response = _report(vault, report_type)

    assert response["reason"] == LIMINAL_MODEL_UNAVAILABLE_REASON


# ---- the Writing Desk's paradox check, which reads saved vectors ----


def test_the_desk_checks_paradoxes_on_the_pools_vectors(
    vault: Path, pool: EmbeddingPool, judge: FakeVoiceModel
) -> None:
    """The desk run judges the pair; only the question goes to the pool."""
    _pair(vault)
    link_tool(vault_path=vault, method="embeddings")
    before = len(pool.embedding_bodies())

    response = author_tool(
        vault_path=vault,
        query="What does the water hold?",
        privacy_tier_ceiling=TierCeiling.PERSONAL,
    )

    assert response["status"] == "ok"
    assert len(judge.contradiction_prompts) == 1
    sent = {t for b in pool.embedding_bodies()[before:] for t in b["input"]}
    assert sent == {"What does the water hold?"}


def test_the_desks_ontology_agent_takes_the_desks_route(
    vault: Path, pool: EmbeddingPool, judge: FakeVoiceModel
) -> None:
    """With the route it finds the paradox; without, it says it could not look."""
    from creek_mcp.grounding_route import PoolEmbedder, pinned_embedding

    _pair(vault)
    link_tool(vault_path=vault, method="embeddings")
    route = DeskRoute(embedder=PoolEmbedder(pinned_embedding()))
    [routed] = [
        agent
        for agent in default_specialists(route=route)
        if isinstance(agent, OntologySpecialist)
    ]

    found = routed.gather("q", vault, override=PrivacyTierOverride.PERSONAL).ontology
    missed = (
        OntologySpecialist()
        .gather("q", vault, override=PrivacyTierOverride.PERSONAL)
        .ontology
    )

    assert found is not None
    assert len(found.paradoxes) == 1
    assert found.paradox_refusal is None
    assert missed is not None
    assert missed.paradoxes == ()
    assert missed.paradox_refusal == PARADOX_EMBEDDINGS_UNAVAILABLE_REASON


# ---- the server ----


def test_the_server_hands_the_report_the_calls_own_key(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key bound to the call reaches the tool that picks the route."""
    key = RequestKey("openai", CANARY_KEY)
    seen: list[object] = []

    def _record(**kwargs: object) -> dict[str, Any]:
        seen.append(kwargs["request_key"])
        return {"status": "refused", "tool": report_mod.TOOL_NAME}

    monkeypatch.setattr(server_mod, "report_tool", _record)
    monkeypatch.setattr(server_mod, "bound_request_key", lambda: key)
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    asyncio.run(server.call_tool("creek.report", {"report_type": "unnamed"}))

    assert seen == [key]
