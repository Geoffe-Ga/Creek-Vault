"""The link pass honours a text recipe and keeps title vectors until replaced (#2311).

PR 2 of 4 under epic #2188. Every route's recipe is still ``TITLE``, so these
tests hand the pass ``TITLE_AND_BODY`` as a value and pin:

* the route table, and that it refuses a route it does not know;
* the three states of a cached row: **fresh** (its hash is the target),
  **due** (a title vector while the recipe wants title plus body), **stale**;
* fragments with no row are embedded before due ones, and a stopped pass folds
  the due rows it did not replace, so the cache never shrinks;
* a fresh row wins over a due one for one id, whichever file holds each;
* bodies are read for the batch about to be embedded only, under the content
  lock, and a vanished file is skipped with its row left as it was;
* the row records the hash of the text actually embedded;
* the edge memo fingerprints each row's recorded hash, byte for byte today's
  under ``TITLE``;
* an INTIMATE or untiered fragment's body is never read for a non-local route;
* the extra memory for body text is bounded by one batch.
"""

from __future__ import annotations

import gc
import hashlib
import json
import tracemalloc
from dataclasses import asdict
from typing import TYPE_CHECKING, Final
from unittest.mock import MagicMock, patch

import frontmatter
import numpy as np
import pyarrow.parquet as pq
import pytest

from creek.classify.llm import request_key_embeddings
from creek.classify.llm.router import refuses_off_device
from creek.config import CreekConfig
from creek.embedding_text import EmbeddingRecipe, embedding_hash, embedding_text
from creek.link import embeddings as embeddings_module
from creek.link import link_engine
from creek.link.edge_memo import scan_fingerprint
from creek.link.embeddings import (
    LOCAL_EMBEDDING_ROUTE,
    POOL_EMBEDDING_ROUTE,
    REQUEST_KEY_EMBEDDING_ROUTE_PREFIX,
    EmbeddingLinker,
    EmbeddingSpace,
    content_hash_for_text,
    embeddings_cache_path,
    fragment_embedding_text,
    recipe_for_route,
)
from creek.link.vector_matrix import CacheRowMeta
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.vault import index as index_module
from creek.vault.mutations import hold_content_mutation_in_batches
from tests.helpers import write_fragment_file
from tests.pool_support import (
    PINNED_EMBED_DIMENSIONS,
    PINNED_EMBED_MODEL,
    PINNED_EMBED_THRESHOLD,
    fake_vector,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

_BATCH: Final[int] = 2
"""The checkpoint batch the tests shrink the pass to."""

_FRAGMENTS: Final[int] = 5
"""Three batches of two, two and one."""

_DIMS: Final[int] = 8
"""Vector length of the local-model double."""

_BIG_BODY_CHARS: Final[int] = 40_000
"""A body far longer than any excerpt, so holding it would show in the heap."""


class _LocalModel:
    """A sentence-transformer double that records what it encodes."""

    def __init__(self, fail_on: int | None = None) -> None:
        self.fail_on = fail_on
        self.encoded: list[list[str]] = []

    def encode(self, sentences: str | list[str], **_kwargs: object) -> np.ndarray:
        batch = [sentences] if isinstance(sentences, str) else list(sentences)
        if self.fail_on is not None and len(self.encoded) + 1 == self.fail_on:
            raise _InterruptedError
        self.encoded.append(batch)
        array = np.asarray([fake_vector(t, _DIMS) for t in batch], dtype=np.float32)
        return array[0] if isinstance(sentences, str) else array


class _InterruptedError(RuntimeError):
    """Stands in for the kill or restart that ends a pass."""


class _Route:
    """A non-local route that records every text it is sent."""

    def __init__(self, *, silent_from: int | None = None) -> None:
        self.silent_from = silent_from
        self.sent: list[list[str]] = []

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
        self.sent.append([text for text, _tier in items])
        if self.silent_from is not None and len(self.sent) >= self.silent_from:
            return [None] * len(items)
        return [None if self.refuses(t) else fake_vector(text) for text, t in items]


@pytest.fixture
def small_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the checkpoint batch so a five-fragment vault spans three."""
    monkeypatch.setattr(link_engine, "EMBEDDING_CHECKPOINT_BATCH", _BATCH)


def _fragment(index: int, tier: PrivacyTier = PrivacyTier.OPEN) -> Fragment:
    """Return fragment *index*; every one shares the title ``messages``."""
    return Fragment(
        id=f"frag-recipe-{index:04d}",
        title="messages",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=tier,
    )


def _body(index: int) -> str:
    """Return a body that differs per fragment."""
    return f"**ana**: river note number {index}, the water was high"


def _vault(tmp_path: Path, count: int = _FRAGMENTS) -> Path:
    """Return a vault of *count* OPEN same-titled fragments with distinct bodies."""
    vault = tmp_path / "vault"
    for index in range(count):
        write_fragment_file(vault=vault, fragment=_fragment(index), body=_body(index))
    return vault


def _path_of(vault: Path, index: int) -> Path:
    """Return the file fragment *index* was written to."""
    return vault / "01-Fragments" / "Notes" / f"frag-recipe-{index:04d}.md"


def _model(model: _LocalModel) -> object:
    """Install *model* as the loaded sentence-transformer."""
    return patch(
        "creek.link.embeddings._load_sentence_transformer",
        return_value=MagicMock(encode=model.encode),
    )


def _pass(
    vault: Path,
    recipe: EmbeddingRecipe,
    embedder: _Route | None = None,
) -> link_engine.EmbeddingPass:
    """Run the embeddings pass over *vault* under *recipe*, handed as a value."""
    fragments, _seen, sources = link_engine._load_fragments(vault)
    return link_engine._load_or_compute_embeddings(
        fragments=fragments,
        config=CreekConfig(),
        cache_path=embeddings_cache_path(vault),
        embedder=embedder,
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


def _title_hash() -> str:
    """Return the ``TITLE`` hash every fixture fragment shares."""
    return embedding_hash(embedding_text("messages", "", EmbeddingRecipe.TITLE))


def _body_hash(index: int) -> str:
    """Return fragment *index*'s ``TITLE_AND_BODY`` hash."""
    return embedding_hash(
        embedding_text("messages", _body(index), EmbeddingRecipe.TITLE_AND_BODY)
    )


@pytest.fixture
def title_cached(tmp_path: Path) -> Iterator[Path]:
    """Return a vault whose every fragment has a title vector cached."""
    vault = _vault(tmp_path)
    with _model(_LocalModel()):
        _pass(vault, EmbeddingRecipe.TITLE)
    yield vault


# ---- the route table -------------------------------------------------------


def test_the_route_table_is_pinned() -> None:
    """Local embeds title and body (#2313); every hosted route, titles (#2314).

    The whole table, so changing a hosted route is a reviewed edit here.
    """
    assert {
        route: recipe_for_route(route)
        for route in (
            LOCAL_EMBEDDING_ROUTE,
            POOL_EMBEDDING_ROUTE,
            f"{REQUEST_KEY_EMBEDDING_ROUTE_PREFIX}openai",
            f"{REQUEST_KEY_EMBEDDING_ROUTE_PREFIX}another-vendor",
        )
    } == {
        LOCAL_EMBEDDING_ROUTE: EmbeddingRecipe.TITLE_AND_BODY,
        POOL_EMBEDDING_ROUTE: EmbeddingRecipe.TITLE,
        f"{REQUEST_KEY_EMBEDDING_ROUTE_PREFIX}openai": EmbeddingRecipe.TITLE,
        f"{REQUEST_KEY_EMBEDDING_ROUTE_PREFIX}another-vendor": EmbeddingRecipe.TITLE,
    }
    assert dict(embeddings_module._ROUTE_RECIPES) == {
        LOCAL_EMBEDDING_ROUTE: EmbeddingRecipe.TITLE_AND_BODY,
        POOL_EMBEDDING_ROUTE: EmbeddingRecipe.TITLE,
    }


@pytest.mark.parametrize("route", ["", "pool-2", "request_key", "LOCAL"])
def test_an_unknown_route_is_refused(route: str) -> None:
    """No route gets a recipe by default: an unknown one raises."""
    with pytest.raises(ValueError, match="no embedding text recipe"):
        recipe_for_route(route)


def test_the_request_key_prefix_has_one_definition() -> None:
    """The route table and the request-key route read the same prefix."""
    assert (
        request_key_embeddings.REQUEST_KEY_EMBEDDING_ROUTE_PREFIX
        is REQUEST_KEY_EMBEDDING_ROUTE_PREFIX
    )


def test_the_body_recipe_needs_the_index_rows(tmp_path: Path) -> None:
    """A pass handed ``TITLE_AND_BODY`` with no index rows refuses to guess."""
    vault = _vault(tmp_path, 1)
    fragments, _seen, _sources = link_engine._load_fragments(vault)

    with pytest.raises(ValueError, match="index rows"):
        link_engine._load_or_compute_embeddings(
            fragments=fragments,
            config=CreekConfig(),
            cache_path=embeddings_cache_path(vault),
            inputs=link_engine.EmbeddingInputs(
                recipe=EmbeddingRecipe.TITLE_AND_BODY, vault_path=vault, sources=None
            ),
        )


# ---- the three row states --------------------------------------------------


def test_title_vectors_are_due_and_served_until_replaced(
    title_cached: Path,
) -> None:
    """A route that answers nothing leaves every title vector cached and served."""
    route_model = _LocalModel(fail_on=1)

    with _model(route_model), pytest.raises(_InterruptedError):
        _pass(title_cached, EmbeddingRecipe.TITLE_AND_BODY)

    assert _cached_hashes(title_cached) == {
        f"frag-recipe-{i:04d}": _title_hash() for i in range(_FRAGMENTS)
    }


@pytest.mark.usefixtures("small_batches")
def test_a_stopped_pass_folds_its_due_rows(tmp_path: Path) -> None:
    """Route answers one batch then stops: 2 fresh, 3 due, 5 vectors served."""
    vault = _vault(tmp_path)
    _pass(vault, EmbeddingRecipe.TITLE, _Route())

    served = _pass(vault, EmbeddingRecipe.TITLE_AND_BODY, _Route(silent_from=2))

    hashes = _cached_hashes(vault)
    assert len(hashes) == _FRAGMENTS
    assert sorted(hashes.values()) == sorted(
        [_body_hash(0), _body_hash(1)] + [_title_hash()] * 3
    )
    assert len(served.vectors) == _FRAGMENTS
    assert served.computed == _BATCH
    assert served.reused == 0
    assert served.due == _FRAGMENTS - _BATCH


@pytest.mark.usefixtures("small_batches")
def test_the_next_pass_embeds_the_next_batch(title_cached: Path) -> None:
    """Each pass replaces due rows a batch at a time and keeps the rest."""
    with _model(_LocalModel(fail_on=2)), pytest.raises(_InterruptedError):
        _pass(title_cached, EmbeddingRecipe.TITLE_AND_BODY)
    resumed = _LocalModel()

    with _model(resumed):
        served = _pass(title_cached, EmbeddingRecipe.TITLE_AND_BODY)

    assert [len(batch) for batch in resumed.encoded] == [2, 1]
    assert served.computed == _FRAGMENTS - _BATCH
    assert served.reused == _BATCH
    assert served.due == 0
    assert set(_cached_hashes(title_cached).values()) == {
        _body_hash(i) for i in range(_FRAGMENTS)
    }


def test_the_body_recipe_embeds_the_title_and_the_excerpt(title_cached: Path) -> None:
    """The text handed to the model is exactly :func:`embedding_text`."""
    model = _LocalModel()

    with _model(model):
        _pass(title_cached, EmbeddingRecipe.TITLE_AND_BODY)

    assert sorted(text for batch in model.encoded for text in batch) == sorted(
        embedding_text("messages", _body(i), EmbeddingRecipe.TITLE_AND_BODY)
        for i in range(_FRAGMENTS)
    )


def test_a_stale_row_is_dropped_and_re_embedded(title_cached: Path) -> None:
    """A row whose hash is neither target nor title is stale, as today."""
    post = frontmatter.load(_path_of(title_cached, 0))
    post["title"] = "a different title"
    _path_of(title_cached, 0).write_text(frontmatter.dumps(post), encoding="utf-8")
    model = _LocalModel()

    with _model(model):
        served = _pass(title_cached, EmbeddingRecipe.TITLE)

    assert model.encoded == [["a different title"]]
    assert served.computed == 1
    assert served.due == 0


@pytest.mark.usefixtures("small_batches")
def test_fragments_with_no_row_are_embedded_before_due_ones(
    title_cached: Path,
) -> None:
    """A new fragment jumps the refill queue."""
    write_fragment_file(vault=title_cached, fragment=_fragment(99), body="new body")
    model = _LocalModel()

    with _model(model):
        _pass(title_cached, EmbeddingRecipe.TITLE_AND_BODY)

    assert model.encoded[0][0] == embedding_text(
        "messages", "new body", EmbeddingRecipe.TITLE_AND_BODY
    )


# ---- resume: a fresh row wins over a due one --------------------------------


def _meta(fragment_id: str, content_hash: str) -> CacheRowMeta:
    """Return a local-space row's metadata."""
    from datetime import UTC, datetime

    return CacheRowMeta(
        fragment_id=fragment_id,
        content_hash=content_hash,
        model_name=CreekConfig().embeddings.model,
        computed_at=datetime.now(tz=UTC),
        route=LOCAL_EMBEDDING_ROUTE,
        dimensions=_DIMS,
        similarity_threshold=CreekConfig().embeddings.similarity_threshold,
    )


@pytest.mark.parametrize("fresh_in_checkpoint", [True, False])
def test_a_fresh_row_wins_over_a_due_one_whichever_file_holds_it(
    tmp_path: Path, *, fresh_in_checkpoint: bool
) -> None:
    """The cache and a leftover checkpoint disagree; fresh wins either way."""
    vault = _vault(tmp_path, 1)
    fid = "frag-recipe-0000"
    linker = EmbeddingLinker(config=CreekConfig().embeddings)
    cache = embeddings_cache_path(vault)
    cache.parent.mkdir(parents=True, exist_ok=True)
    fresh_vector = np.full((1, _DIMS), 1.0, dtype=np.float32)
    due_vector = np.full((1, _DIMS), 2.0, dtype=np.float32)
    fresh, due = [_meta(fid, _body_hash(0))], [_meta(fid, _title_hash())]
    if fresh_in_checkpoint:
        linker.save_cache_matrix(due, due_vector, cache)
        linker.save_cache_checkpoint(fresh, fresh_vector, cache)
    else:
        linker.save_cache_matrix(fresh, fresh_vector, cache)
        linker.save_cache_checkpoint(due, due_vector, cache)
    model = _LocalModel()

    with _model(model):
        served = _pass(vault, EmbeddingRecipe.TITLE_AND_BODY)

    assert model.encoded == []
    assert served.due == 0
    assert list(served.vectors[fid]) == [1.0] * _DIMS


# ---- body reads ------------------------------------------------------------


class _ReadSpy:
    """Records every fragment file the index parser opens, and whether held."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.opened: list[str] = []
        self.held: list[bool] = []
        self.hold: object | None = None
        real = index_module._load_fragment

        def spy(path: Path) -> object:
            self.opened.append(path.name)
            self.held.append(bool(getattr(self.hold, "held", False)))
            return real(path)

        monkeypatch.setattr(index_module, "_load_fragment", spy)


@pytest.mark.usefixtures("small_batches")
def test_bodies_are_read_a_batch_at_a_time_under_the_lock(
    title_cached: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each batch's files are opened with the lock held, just before it embeds."""
    fragments, _seen, sources = link_engine._load_fragments(title_cached)
    spy = _ReadSpy(monkeypatch)
    opened_at_encode: list[int] = []

    def encode(sentences: list[str], **_kwargs: object) -> np.ndarray:
        opened_at_encode.append(len(spy.opened))
        return np.asarray([fake_vector(t, _DIMS) for t in sentences], np.float32)

    with (
        patch(
            "creek.link.embeddings._load_sentence_transformer",
            return_value=MagicMock(encode=encode),
        ),
        hold_content_mutation_in_batches(title_cached) as hold,
    ):
        spy.hold = hold
        link_engine._load_or_compute_embeddings(
            fragments=fragments,
            config=CreekConfig(),
            cache_path=embeddings_cache_path(title_cached),
            hold=hold,
            inputs=link_engine.EmbeddingInputs(
                recipe=EmbeddingRecipe.TITLE_AND_BODY,
                vault_path=title_cached,
                sources=sources,
            ),
        )

    assert opened_at_encode == [2, 4, 5]
    assert spy.held == [True] * _FRAGMENTS


def test_a_vanished_file_is_skipped_and_its_row_kept(title_cached: Path) -> None:
    """A file removed after the load is not embedded; its title row stays."""
    fragments, _seen, sources = link_engine._load_fragments(title_cached)
    _path_of(title_cached, 2).unlink()

    with _model(_LocalModel()):
        served = link_engine._load_or_compute_embeddings(
            fragments=fragments,
            config=CreekConfig(),
            cache_path=embeddings_cache_path(title_cached),
            inputs=link_engine.EmbeddingInputs(
                recipe=EmbeddingRecipe.TITLE_AND_BODY,
                vault_path=title_cached,
                sources=sources,
            ),
        )

    assert served.computed == _FRAGMENTS - 1
    assert served.due == 1
    assert _cached_hashes(title_cached)["frag-recipe-0002"] == _title_hash()


def test_a_file_that_no_longer_parses_is_skipped(title_cached: Path) -> None:
    """A file that stopped being a fragment is skipped like a vanished one."""
    fragments, _seen, sources = link_engine._load_fragments(title_cached)
    _path_of(title_cached, 1).write_text("not a fragment\n", encoding="utf-8")

    with _model(_LocalModel()):
        served = link_engine._load_or_compute_embeddings(
            fragments=fragments,
            config=CreekConfig(),
            cache_path=embeddings_cache_path(title_cached),
            inputs=link_engine.EmbeddingInputs(
                recipe=EmbeddingRecipe.TITLE_AND_BODY,
                vault_path=title_cached,
                sources=sources,
            ),
        )

    assert served.due == 1
    assert _cached_hashes(title_cached)["frag-recipe-0001"] == _title_hash()


def test_the_row_records_the_hash_of_the_text_embedded(title_cached: Path) -> None:
    """A body edited after the index refresh is hashed as read, not as indexed."""
    fragments, _seen, sources = link_engine._load_fragments(title_cached)
    post = frontmatter.load(_path_of(title_cached, 3))
    post.content = "an edit made after the refresh"
    _path_of(title_cached, 3).write_text(frontmatter.dumps(post), encoding="utf-8")

    with _model(_LocalModel()):
        link_engine._load_or_compute_embeddings(
            fragments=fragments,
            config=CreekConfig(),
            cache_path=embeddings_cache_path(title_cached),
            inputs=link_engine.EmbeddingInputs(
                recipe=EmbeddingRecipe.TITLE_AND_BODY,
                vault_path=title_cached,
                sources=sources,
            ),
        )

    edited = embedding_hash(
        embedding_text(
            "messages", "an edit made after the refresh", EmbeddingRecipe.TITLE_AND_BODY
        )
    )
    assert _cached_hashes(title_cached)["frag-recipe-0003"] == edited
    assert sources["frag-recipe-0003"].body_hash != edited


# ---- tiers -----------------------------------------------------------------


def test_an_intimate_or_untiered_body_is_never_read_for_a_hosted_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the body recipe, a refused tier's file is not opened, nor sent."""
    vault = tmp_path / "vault"
    write_fragment_file(vault=vault, fragment=_fragment(0), body=_body(0))
    write_fragment_file(
        vault=vault,
        fragment=_fragment(1, PrivacyTier.INTIMATE),
        body="the intimate secret",
    )
    untiered = write_fragment_file(
        vault=vault, fragment=_fragment(2), body="the untiered secret"
    )
    post = frontmatter.load(untiered)
    del post["privacy_tier"]
    untiered.write_text(frontmatter.dumps(post), encoding="utf-8")
    fragments, _seen, sources = link_engine._load_fragments(vault)
    spy = _ReadSpy(monkeypatch)
    route = _Route()

    served = link_engine._load_or_compute_embeddings(
        fragments=fragments,
        config=CreekConfig(),
        cache_path=embeddings_cache_path(vault),
        embedder=route,
        inputs=link_engine.EmbeddingInputs(
            recipe=EmbeddingRecipe.TITLE_AND_BODY, vault_path=vault, sources=sources
        ),
    )

    assert spy.opened == ["frag-recipe-0000.md"]
    sent = [text for call in route.sent for text in call]
    assert not any("secret" in text for text in sent)
    # The untiered fragment is still embedded from its title, as today; the
    # INTIMATE one is refused, as today.
    assert sorted(sent) == sorted(
        [
            embedding_text("messages", _body(0), EmbeddingRecipe.TITLE_AND_BODY),
            "messages",
        ]
    )
    assert set(served.vectors) == {"frag-recipe-0000", "frag-recipe-0002"}
    assert served.due == 0


# ---- the edge memo ---------------------------------------------------------


def _v1_fingerprint(
    linker: EmbeddingLinker, fragments: list[Fragment], ids: list[str], window: int
) -> str:
    """Return the fingerprint exactly as the release before #2311 computed it."""
    config = linker.config
    payload = {
        "space": asdict(linker.space),
        "threshold": config.similarity_threshold,
        "method": config.resonance_method,
        "top_k": config.resonance_top_k,
        "window": window,
        "vectors": ids,
        "fragments": [
            [
                fragment.model_dump(
                    mode="json",
                    include={"id", "parent_id", "child_ids", "privacy_tier"},
                ),
                content_hash_for_text(fragment_embedding_text(fragment)),
            ]
            for fragment in sorted(fragments, key=lambda frag: frag.id)
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def test_the_memo_fingerprint_is_unchanged_under_the_title_recipe(
    title_cached: Path,
) -> None:
    """Existing memo files stay valid: the title recipe fingerprints as before."""
    fragments, _seen, _sources = link_engine._load_fragments(title_cached)
    with _model(_LocalModel()):
        served = _pass(title_cached, EmbeddingRecipe.TITLE)
    linker = EmbeddingLinker(config=CreekConfig().embeddings)
    ids = list(served.vectors)

    current = scan_fingerprint(linker, fragments, ids, 2, row_hashes=served.row_hashes)

    assert current == _v1_fingerprint(linker, fragments, ids, 2)


def test_replacing_a_due_row_invalidates_the_memo(title_cached: Path) -> None:
    """The memo fingerprints the row each vector came from, not the title."""
    fragments, _seen, _sources = link_engine._load_fragments(title_cached)
    with _model(_LocalModel()):
        due = _pass(title_cached, EmbeddingRecipe.TITLE)
        replaced = _pass(title_cached, EmbeddingRecipe.TITLE_AND_BODY)
    linker = EmbeddingLinker(config=CreekConfig().embeddings)
    ids = sorted(due.vectors)

    before = scan_fingerprint(linker, fragments, ids, 2, row_hashes=due.row_hashes)
    after = scan_fingerprint(linker, fragments, ids, 2, row_hashes=replaced.row_hashes)

    assert before != after


# ---- the summary -----------------------------------------------------------


@pytest.mark.usefixtures("small_batches")
def test_the_link_summary_reports_due_vectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run_link`` carries the due count from the pass, counts only."""
    vault = _vault(tmp_path)
    _pass(vault, EmbeddingRecipe.TITLE, _Route())
    monkeypatch.setattr(
        link_engine, "recipe_for_route", lambda _route: EmbeddingRecipe.TITLE_AND_BODY
    )

    summary = link_engine.run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="embeddings",
        rebuild=False,
        embedder=_Route(silent_from=2),
    )

    assert summary.vectors_due == _FRAGMENTS - _BATCH
    assert summary.fragments_embedded == _BATCH
    assert summary.vectors_persisted == _FRAGMENTS


def test_the_title_recipe_reports_no_due_vector(tmp_path: Path) -> None:
    """Under ``TITLE`` (every hosted route) no row can be due."""
    vault = _vault(tmp_path)
    _pass(vault, EmbeddingRecipe.TITLE, _Route())

    summary = link_engine.run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="embeddings",
        rebuild=False,
        embedder=_Route(),
    )

    assert summary.vectors_due == 0
    assert summary.fragments_embedded == 0


# ---- the local route (#2313) -----------------------------------------------


def _link_locally(vault: Path, model: _LocalModel, *, rebuild: bool = False) -> object:
    """Run ``creek link --method embeddings`` on the local route."""
    with _model(model):
        return link_engine.run_link(
            vault_path=vault,
            config=CreekConfig(),
            method="embeddings",
            rebuild=rebuild,
        )


def test_same_titled_fragments_embed_apart_on_the_local_route(tmp_path: Path) -> None:
    """One title, different bodies: different inputs, rows and vectors."""
    vault = _vault(tmp_path)
    model = _LocalModel()

    _link_locally(vault, model)

    encoded = [text for batch in model.encoded for text in batch]
    assert sorted(encoded) == sorted(
        embedding_text("messages", _body(index), EmbeddingRecipe.TITLE_AND_BODY)
        for index in range(_FRAGMENTS)
    )
    hashes = _cached_hashes(vault)
    assert hashes == {
        f"frag-recipe-{index:04d}": _body_hash(index) for index in range(_FRAGMENTS)
    }
    vectors = (
        pq.read_table(embeddings_cache_path(vault)).column("embedding").to_pylist()
    )
    assert len({tuple(vector) for vector in vectors}) == _FRAGMENTS


@pytest.mark.usefixtures("small_batches")
def test_the_first_local_link_after_the_upgrade_refills_lazily(
    title_cached: Path,
) -> None:
    """A stopped first pass keeps its title vectors in use, and says how many."""
    with pytest.raises(_InterruptedError):
        _link_locally(title_cached, _LocalModel(fail_on=2))

    assert sorted(_cached_hashes(title_cached).values()) == sorted(
        [_body_hash(0), _body_hash(1), *[_title_hash()] * (_FRAGMENTS - _BATCH)]
    )
    summary = _link_locally(title_cached, _LocalModel())
    assert isinstance(summary, link_engine.LinkSummary)
    assert summary.fragments_embedded == _FRAGMENTS - _BATCH
    assert summary.vectors_due == 0
    assert _cached_hashes(title_cached) == {
        f"frag-recipe-{index:04d}": _body_hash(index) for index in range(_FRAGMENTS)
    }


def test_rebuild_embeds_everything_again_on_the_local_route(
    title_cached: Path,
) -> None:
    """``--rebuild`` drops the cache, title vectors included, as before."""
    summary = _link_locally(title_cached, _LocalModel(), rebuild=True)

    assert isinstance(summary, link_engine.LinkSummary)
    assert summary.fragments_embedded == _FRAGMENTS
    assert summary.vectors_due == 0
    assert set(_cached_hashes(title_cached).values()) == {
        _body_hash(index) for index in range(_FRAGMENTS)
    }


# ---- memory ----------------------------------------------------------------


def _big_vault(tmp_path: Path, name: str, count: int) -> Path:
    """Return a title-cached vault of *count* fragments with long bodies."""
    vault = tmp_path / name
    for index in range(count):
        write_fragment_file(
            vault=vault,
            fragment=_fragment(index),
            body=f"word{index} " * (_BIG_BODY_CHARS // len(f"word{index} ")),
        )
    with _model(_LocalModel()):
        _pass(vault, EmbeddingRecipe.TITLE)
    return vault


def _refill_peak(vault: Path) -> int:
    """Return the traced-heap peak of a body-recipe refill of *vault*."""
    fragments, _seen, sources = link_engine._load_fragments(vault)
    inputs = link_engine.EmbeddingInputs(
        recipe=EmbeddingRecipe.TITLE_AND_BODY, vault_path=vault, sources=sources
    )
    with _model(_LocalModel()):
        gc.collect()
        tracemalloc.start()
        try:
            base, _ = tracemalloc.get_traced_memory()
            link_engine._load_or_compute_embeddings(
                fragments=fragments,
                config=CreekConfig(),
                cache_path=embeddings_cache_path(vault),
                inputs=inputs,
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    return peak - base


@pytest.mark.usefixtures("small_batches")
def test_body_text_memory_is_bounded_by_one_batch(tmp_path: Path) -> None:
    """Four times the bodies costs far less than four times the body bytes."""
    small, large = 4 * _BATCH, 16 * _BATCH
    small_peak = _refill_peak(_big_vault(tmp_path, "small", small))
    large_peak = _refill_peak(_big_vault(tmp_path, "large", large))

    held_if_kept = (large - small) * _BIG_BODY_CHARS

    assert large_peak - small_peak < held_if_kept // 4


def test_embeddings_module_hashes_through_the_one_definition() -> None:
    """The recipe table lives beside the routes it names."""
    assert embeddings_module.recipe_for_route is recipe_for_route


@pytest.mark.parametrize(
    ("due", "clause"),
    [
        (0, None),
        (3, "3 served vector(s) still from titles alone, due a re-embed"),
    ],
)
def test_the_cli_line_names_due_vectors_only_when_there_are_some(
    due: int, clause: str | None
) -> None:
    """The embeddings sentence is unchanged under the title recipe."""
    from creek.cli import _format_link_summary

    rendered = _format_link_summary(
        link_engine.LinkSummary(
            method="embeddings",
            fragment_count=5,
            link_count=0,
            fragments_embedded=2,
            vectors_persisted=5,
            vectors_due=due,
        )
    )

    if clause is None:
        assert "2 vector(s) computed, 0 similar pair(s)" in rendered
        assert "due" not in rendered
    else:
        assert f"2 vector(s) computed; {clause}, 0 similar pair(s)" in rendered


def test_an_untiered_fragment_settles_on_its_title_for_a_hosted_route(
    tmp_path: Path,
) -> None:
    """Its title vector is its target there, so the next pass embeds nothing."""
    vault = tmp_path / "vault"
    untiered = write_fragment_file(vault=vault, fragment=_fragment(0), body="text")
    post = frontmatter.load(untiered)
    del post["privacy_tier"]
    untiered.write_text(frontmatter.dumps(post), encoding="utf-8")
    _pass(vault, EmbeddingRecipe.TITLE_AND_BODY, _Route())

    again = _pass(vault, EmbeddingRecipe.TITLE_AND_BODY, _Route())

    assert again.computed == 0
    assert again.reused == 1
    assert _cached_hashes(vault) == {"frag-recipe-0000": _title_hash()}


def test_overwriting_a_row_that_is_not_filled_is_refused() -> None:
    """A due row is replaced in place; there is no row to replace past the fill."""
    from creek.link.vector_matrix import GrowingMatrix

    store = GrowingMatrix(2)
    with pytest.raises(ValueError, match="cannot overwrite"):
        store.overwrite(0, [1.0, 2.0])
    store.extend(["a"], [[1.0, 2.0]])
    with pytest.raises(ValueError, match="cannot overwrite"):
        store.overwrite(1, [1.0, 2.0])
    with pytest.raises(ValueError, match="cannot overwrite"):
        store.overwrite(0, [1.0, 2.0, 3.0])
    store.overwrite(0, [3.0, 4.0])
    assert store.filled().tolist() == [[3.0, 4.0]]
