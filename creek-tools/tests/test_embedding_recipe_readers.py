"""Readers of the embeddings cache outside the link pass use its recipe (#2312).

PR 3 of 4 under epic #2188. Every route's recipe is still ``TITLE``, so these
tests inject ``TITLE_AND_BODY`` and pin, for the Writing Desk's retrieval and
for reflection grounding:

* a due row (a title vector while the recipe wants title plus body) is served,
  so a recipe change alone spends no live embed;
* a true miss is embedded from exactly the text the link pass embeds;
* the session-only map keys on that same hash;
* a non-local route is sent a body only for a fragment whose file declared a
  tier the route accepts, as in the pass;
* no module but :mod:`creek.embedding_text` builds a fragment's embedding text
  from its title, or hashes the title for freshness.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING, Final
from unittest.mock import patch

import frontmatter
import pyarrow.parquet as pq
import pytest

from creek.author.agents import RetrievalSpecialist
from creek.classify.llm.router import refuses_off_device
from creek.config import CreekConfig
from creek.embedding_text import EmbeddingRecipe, embedding_hash, embedding_text
from creek.link import link_engine, recipe_rows
from creek.link.embeddings import (
    POOL_EMBEDDING_ROUTE,
    EmbeddingLinker,
    EmbeddingSpace,
    embeddings_cache_path,
)
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.vault.reader import iter_vault_fragments
from creek_mcp.tier_ceiling import TierCeiling, to_privacy_override
from creek_mcp.tools.reflect import GroundingSession, _default_retrieve
from tests.helpers import write_fragment_file
from tests.pool_support import (
    PINNED_EMBED_DIMENSIONS,
    PINNED_EMBED_MODEL,
    PINNED_EMBED_THRESHOLD,
    fake_vector,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_FRAGMENTS: Final[int] = 3
"""Fragments in the fixture vault, all titled alike."""

_TITLE: Final[str] = "messages"
"""The title every fixture fragment shares, as a chat export files them."""

_QUERY: Final[str] = "where was the water high"
"""The query every retrieval below is asked."""

_REPO: Final[Path] = Path(__file__).resolve().parents[1]
"""The creek-tools root the guard walks."""

_EMBEDDING_TEXT_MODULE: Final[Path] = _REPO / "creek" / "embedding_text.py"
"""The one module that may turn a title into embedding text."""

_TEXT_SINKS: Final[frozenset[str]] = frozenset(
    {
        "embedding_text",
        "embedding_hash",
        "content_hash_for_text",
        "sha256",
        "sha1",
        "md5",
        "blake2b",
        "generate_embedding",
        "generate_embeddings",
        "embed_texts",
        "embed",
        "encode",
        "_embed_one",
    }
)
"""Calls that build, hash or embed a fragment's embedding text."""


class _Route:
    """A non-local route that records every text it is sent."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    @property
    def space(self) -> EmbeddingSpace:
        return EmbeddingSpace(
            route=POOL_EMBEDDING_ROUTE,
            model=PINNED_EMBED_MODEL,
            dimensions=PINNED_EMBED_DIMENSIONS,
            similarity_threshold=PINNED_EMBED_THRESHOLD,
        )

    def refuses(self, tier: object) -> bool:
        return refuses_off_device(tier, "pool")

    def embed(self, items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        self.sent.extend(text for text, _tier in items)
        return [None if self.refuses(t) else fake_vector(text) for text, t in items]


def _fragment(index: int, tier: PrivacyTier = PrivacyTier.OPEN) -> Fragment:
    """Return fragment *index*; every one shares the title :data:`_TITLE`."""
    return Fragment(
        id=f"frag-reader-{index:04d}",
        title=_TITLE,
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=tier,
    )


def _body(index: int) -> str:
    """Return a body that differs per fragment."""
    return f"**ana**: river note number {index}, the water was high"


def _pass_text(index: int) -> str:
    """Return what the link pass embeds for fragment *index* under the body recipe."""
    return embedding_text(_TITLE, _body(index), EmbeddingRecipe.TITLE_AND_BODY)


def _vault(tmp_path: Path, count: int = _FRAGMENTS) -> Path:
    """Return a vault of *count* OPEN same-titled fragments with distinct bodies."""
    vault = tmp_path / "vault"
    (vault / "00-Creek-Meta").mkdir(parents=True)
    for index in range(count):
        write_fragment_file(vault=vault, fragment=_fragment(index), body=_body(index))
    return vault


def _untier(path: Path) -> None:
    """Remove the ``privacy_tier`` key from the fragment file at *path*."""
    post = frontmatter.load(path)
    del post["privacy_tier"]
    path.write_text(frontmatter.dumps(post), encoding="utf-8")


def _pass(vault: Path, recipe: EmbeddingRecipe) -> None:
    """Run the link pass's embeddings stage over *vault* under *recipe*."""
    fragments, _seen, sources = link_engine._load_fragments(vault)
    link_engine._load_or_compute_embeddings(
        fragments=fragments,
        config=CreekConfig(),
        cache_path=embeddings_cache_path(vault),
        inputs=link_engine.EmbeddingInputs(
            recipe=recipe, vault_path=vault, sources=sources
        ),
    )


def _cached_hashes(vault: Path) -> dict[str, str]:
    """Return the parquet's ``fragment_id`` to ``content_hash``."""
    table = pq.read_table(embeddings_cache_path(vault))
    return dict(
        zip(
            table.column("fragment_id").to_pylist(),
            table.column("content_hash").to_pylist(),
            strict=True,
        )
    )


@pytest.fixture
def body_recipe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every route's recipe ``TITLE_AND_BODY`` for the readers."""
    monkeypatch.setattr(
        recipe_rows, "recipe_for_route", lambda _route: EmbeddingRecipe.TITLE_AND_BODY
    )


@pytest.fixture
def title_cached(tmp_path: Path) -> Path:
    """Return a vault whose every fragment has a title vector cached."""
    vault = _vault(tmp_path)
    _pass(vault, EmbeddingRecipe.TITLE)
    return vault


class _Embeds:
    """Record every text the local route embeds while it is entered."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self._spy = patch(
            "creek.link.embeddings.EmbeddingLinker.generate_embedding",
            autospec=True,
            side_effect=self._record,
        )

    def _record(
        self, linker: EmbeddingLinker, text: str, *, tier: object = None
    ) -> list[float]:
        self.texts.append(text)
        return _REAL_EMBED(linker, text, tier=tier)

    def __enter__(self) -> _Embeds:
        self._spy.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._spy.stop()


_REAL_EMBED = EmbeddingLinker.generate_embedding


def _ids() -> list[str]:
    """Return the fixture vault's fragment ids, in order."""
    return [f"frag-reader-{index:04d}" for index in range(_FRAGMENTS)]


# ---- the Writing Desk ------------------------------------------------------


def test_the_desk_serves_due_rows_with_no_live_embed(
    title_cached: Path, body_recipe: None
) -> None:
    """A title vector is due under the body recipe: served, not re-embedded."""
    with _Embeds() as embeds:
        bundle = RetrievalSpecialist().gather(_QUERY, title_cached)

    assert embeds.texts == [_QUERY]
    assert len(bundle.claims) == _FRAGMENTS


def test_the_desk_embeds_a_miss_from_the_text_the_link_pass_embeds(
    tmp_path: Path, body_recipe: None
) -> None:
    """The text sent for a miss hashes to the row the pass then writes."""
    vault = _vault(tmp_path)

    with _Embeds() as embeds:
        RetrievalSpecialist().gather(_QUERY, vault)
    _pass(vault, EmbeddingRecipe.TITLE_AND_BODY)

    assert embeds.texts[0] == _QUERY
    assert sorted(embeds.texts[1:]) == sorted(
        _pass_text(index) for index in range(_FRAGMENTS)
    )
    assert sorted(_cached_hashes(vault).values()) == sorted(
        embedding_hash(text) for text in embeds.texts[1:]
    )


def test_the_desk_serves_a_fresh_body_row(tmp_path: Path, body_recipe: None) -> None:
    """Once the pass replaced the title vectors, the desk serves the new rows."""
    vault = _vault(tmp_path)
    _pass(vault, EmbeddingRecipe.TITLE_AND_BODY)

    with _Embeds() as embeds:
        RetrievalSpecialist().gather(_QUERY, vault)

    assert embeds.texts == [_QUERY]


def test_a_stale_row_is_still_re_embedded_under_the_body_recipe(
    title_cached: Path, body_recipe: None
) -> None:
    """A row whose title no longer matches is neither fresh nor due."""
    path = title_cached / "01-Fragments" / "Notes" / "frag-reader-0000.md"
    post = frontmatter.load(path)
    post["title"] = "renamed"
    path.write_text(frontmatter.dumps(post), encoding="utf-8")

    with _Embeds() as embeds:
        RetrievalSpecialist().gather(_QUERY, title_cached)

    assert embeds.texts == [
        _QUERY,
        embedding_text("renamed", _body(0), EmbeddingRecipe.TITLE_AND_BODY),
    ]


def test_the_session_map_keys_on_the_hash_of_the_text_embedded(
    tmp_path: Path, body_recipe: None
) -> None:
    """A vector embedded live in one request is found by the next."""
    vault = _vault(tmp_path)
    specialist = RetrievalSpecialist()
    live: dict[str, tuple[str, list[float]]] = {}

    with _Embeds() as first:
        specialist.gather(_QUERY, vault, live_cache=live, max_live_cache_entries=8)
    with _Embeds() as second:
        specialist.gather(_QUERY, vault, live_cache=live, max_live_cache_entries=8)

    assert len(first.texts) == _FRAGMENTS + 1
    assert second.texts == [_QUERY]
    assert {fid: row[0] for fid, row in live.items()} == {
        fid: embedding_hash(_pass_text(index)) for index, fid in enumerate(_ids())
    }


# ---- reflection grounding --------------------------------------------------


def test_grounding_serves_due_rows_with_no_live_embed(
    title_cached: Path, body_recipe: None
) -> None:
    """A reflection over a cache of title vectors embeds only its query."""
    override = to_privacy_override(TierCeiling.OPEN)

    with _Embeds() as embeds:
        grounding = _default_retrieve(
            _QUERY, title_cached, override, session=GroundingSession()
        )

    assert embeds.texts == [_QUERY]
    assert grounding


# ---- tiers on a non-local route --------------------------------------------


def test_a_hosted_route_is_sent_a_body_only_with_a_declared_tier(
    tmp_path: Path, body_recipe: None
) -> None:
    """As in the pass: untiered and INTIMATE fragments go as titles, if at all."""
    vault = tmp_path / "vault"
    (vault / "00-Creek-Meta").mkdir(parents=True)
    write_fragment_file(vault=vault, fragment=_fragment(0), body=_body(0))
    write_fragment_file(
        vault=vault, fragment=_fragment(1, PrivacyTier.INTIMATE), body="intimate secret"
    )
    _untier(
        write_fragment_file(vault=vault, fragment=_fragment(2), body="untiered secret")
    )
    route = _Route()

    RetrievalSpecialist(embedder=route).gather(
        _QUERY, vault, query_tier=PrivacyTier.OPEN
    )

    assert not any("secret" in text for text in route.sent)
    assert route.sent[0] == _QUERY
    assert _pass_text(0) in route.sent
    assert route.sent.count(_TITLE) == 2


def test_the_reader_and_the_index_agree_on_the_declared_tier(tmp_path: Path) -> None:
    """The reader's fail-closed tier is the index row's, key present or not."""
    vault = _vault(tmp_path)
    _untier(vault / "01-Fragments" / "Notes" / "frag-reader-0001.md")
    _fragments, _seen, sources = link_engine._load_fragments(vault)

    loaded = iter_vault_fragments(vault / "01-Fragments")

    assert {
        fragment.id: str(recipe_rows.declared_tier(fragment))
        for _path, fragment, _body, _meta in loaded
    } == {fid: source.declared_tier for fid, source in sources.items()}


# ---- one definition of the title's text ------------------------------------


def _title_feeds(path: Path) -> list[int]:
    """Return the lines of *path* where a ``.title`` reaches a text sink."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name not in _TEXT_SINKS:
            continue
        arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
        if any(
            isinstance(sub, ast.Attribute) and sub.attr == "title"
            for argument in arguments
            for sub in ast.walk(argument)
        ):
            lines.append(node.lineno)
    return lines


def test_only_embedding_text_turns_a_title_into_embedding_text() -> None:
    """No other module hands a title to a text builder, a hash or an embedder."""
    modules = sorted(
        [*(_REPO / "creek").rglob("*.py"), *(_REPO / "creek_mcp").rglob("*.py")]
    )

    feeds = {
        str(path.relative_to(_REPO)): lines
        for path in modules
        if path != _EMBEDDING_TEXT_MODULE and (lines := _title_feeds(path))
    }

    assert feeds == {}


def test_the_guard_sees_a_title_fed_to_a_hash(tmp_path: Path) -> None:
    """The guard is not vacuous: a direct title hash is caught."""
    planted = tmp_path / "planted.py"
    planted.write_text(
        "def key(fragment):\n    return embedding_hash(fragment.title)\n",
        encoding="utf-8",
    )

    assert _title_feeds(planted) == [2]
