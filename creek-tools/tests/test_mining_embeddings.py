"""Idea mining compares texts by embedding similarity, or refuses (#2162).

Epic #2155: a judgment runs on a model or not at all. Whether a liminal
fragment orbits an eddy, and whether a thread's title echoes a published
essay's, were a Jaccard overlap of stopword-stripped tokens at 0.35 and 0.5.
The overlap, its stopword list and the ``mining.similarity_liminal`` key are
deleted; the miner compares embeddings at the space's calibrated threshold
(:mod:`creek.generate.mining_similarity`). These tests pin that, with the
deterministic fake space of :mod:`tests.generate.fake_vectors`:

* a strategy with texts to compare and no embedder refuses, as
  ``embedding model unavailable`` on every surface;
* a strategy with nothing to compare needs no embedder;
* each text is sent with the tier of what it is made of, and a text the
  route refuses leaves its candidate unscored, never guessed;
* the cosine is exact, so a score never depends on batch shape.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.classify.privacy_filter import PrivacyTierOverride
from creek.cli import app
from creek.config import CreekConfig, MiningConfig
from creek.generate.compile_routing import load_compiled_pages
from creek.generate.mining import IdeaMiner, MiningStrategy
from creek.generate.mining_similarity import (
    MINING_EMBEDDINGS_UNAVAILABLE_MESSAGE,
    MiningEmbeddingsUnavailableError,
    MiningSimilarity,
    compiled_tiers,
    cosine,
)
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingLinker,
    EmbeddingModelUnavailableError,
)
from creek.models import (
    Eddy,
    Fragment,
    FragmentSource,
    Phase,
    PrivacyTier,
    SourcePlatform,
    Thread,
    ThreadStatus,
)
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools import draft as draft_module
from creek_mcp.tools import mine as mine_module
from creek_mcp.tools.draft import draft_tool
from creek_mcp.tools.mine import mine_tool
from creek_mcp.tools.state import state_render_tool
from tests.factories.compiled import write_compiled_eddy_page
from tests.generate.fake_vectors import FakeEmbedder, fake_similarity, word_vector

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_AT = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
_GRIEF_EDDY = Eddy(
    id="eddy-grief", title="Grief practices", description="Rituals for grief."
)
_GRIEF_NOTE = "Grief rituals keep arriving."


def _fragment(frag_id: str, title: str, tier: PrivacyTier) -> Fragment:
    """A minimal journal fragment at *tier*."""
    return Fragment(
        id=frag_id,
        title=title,
        privacy_tier=tier,
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=_AT,
        ingested=_AT,
    )


def _write(target: Path, metadata: dict[str, Any], body: str) -> None:
    """Write a markdown note with *metadata* front matter."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(frontmatter.dumps(frontmatter.Post(body, **metadata)), "utf-8")


def _liminal(vault: Path, frag_id: str = "frag-l", tier: str = "open") -> None:
    """Write one liminal fragment whose body echoes the grief eddy."""
    data = _fragment(frag_id, "Wandering", PrivacyTier(tier)).model_dump(mode="json")
    _write(vault / "10-Liminal" / "Unnamed" / f"{frag_id}.md", data, _GRIEF_NOTE)


def _eddy(vault: Path, eddy: Eddy = _GRIEF_EDDY) -> None:
    """Write *eddy* under ``03-Eddies``."""
    data = eddy.model_dump(mode="json")
    _write(vault / "03-Eddies" / f"{eddy.id}.md", data, eddy.description)


def _thread(vault: Path, title: str = "Forgiveness keeps arriving") -> None:
    """Write one large active thread."""
    thread = Thread(
        id="thread-f", title=title, status=ThreadStatus.ACTIVE, fragment_count=15
    )
    _write(
        vault / "02-Threads" / "Active" / "thread-f.md",
        thread.model_dump(mode="json"),
        "",
    )


def _essay(vault: Path, title: str, tier: str | None = "open") -> None:
    """Write one published essay at *tier* (``None`` leaves the key off)."""
    metadata: dict[str, Any] = {"title": title}
    if tier is not None:
        metadata["privacy_tier"] = tier
    _write(vault / "09-Reference" / "Published-Essays" / f"{title}.md", metadata, "x")


# --- the space -------------------------------------------------------------


def test_cosine_is_exact_and_safe_on_a_zero_vector() -> None:
    """Identical vectors score one, orthogonal zero, a zero vector zero."""
    assert cosine([1.0, 2.0, 2.0], [1.0, 2.0, 2.0]) == 1.0
    assert cosine([1.0, 0.0], [0.0, 3.0]) == 0.0
    assert cosine([0.0, 0.0], [1.0, 1.0]) == 0.0


def test_the_linkers_space_and_its_pinned_threshold_are_used() -> None:
    """A linker's embedder and calibrated threshold become the miner's."""
    linker = EmbeddingLinker(CreekConfig().embeddings)
    similarity = MiningSimilarity.of_linker(linker)

    assert similarity.threshold == linker.config.similarity_threshold
    assert similarity.vectors([]) == []


def test_similarity_liminal_is_no_longer_a_config_key() -> None:
    """The Jaccard knob is gone; an old file that sets it still loads."""
    assert "similarity_liminal" not in MiningConfig.model_fields
    assert MiningConfig.model_validate({"similarity_liminal": 0.2}).min_chain_length


# --- refusal ---------------------------------------------------------------


def test_no_embedder_refuses_the_liminal_strategy(tmp_path: Path) -> None:
    """Liminal fragments and eddies to compare, nothing to compare them with."""
    _liminal(tmp_path)
    _eddy(tmp_path)

    with pytest.raises(MiningEmbeddingsUnavailableError) as raised:
        IdeaMiner().mine_all(tmp_path, current_phase=Phase.UNCLASSIFIED)

    assert isinstance(raised.value, EmbeddingModelUnavailableError)
    assert str(raised.value) == MINING_EMBEDDINGS_UNAVAILABLE_MESSAGE


def test_no_embedder_refuses_the_thread_terminus_strategy(tmp_path: Path) -> None:
    """Threads and essays to compare, nothing to compare them with."""
    _thread(tmp_path)
    _essay(tmp_path, "Something else entirely")

    with pytest.raises(MiningEmbeddingsUnavailableError):
        IdeaMiner().mine_thread_terminus(tmp_path)


def test_nothing_to_compare_needs_no_embedder(tmp_path: Path) -> None:
    """A thread with no essay to echo, and no eddy for a liminal note."""
    _thread(tmp_path)
    _liminal(tmp_path)

    seeds = IdeaMiner().mine_all(tmp_path, current_phase=Phase.UNCLASSIFIED)

    assert [seed.strategy for seed in seeds] == [MiningStrategy.THREAD_TERMINUS]


def test_a_model_that_cannot_load_propagates(tmp_path: Path) -> None:
    """The local model's own unavailability is not swallowed either."""
    _liminal(tmp_path)
    _eddy(tmp_path)

    def unavailable(_items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        raise EmbeddingModelUnavailableError("no weights")

    miner = IdeaMiner(similarity=MiningSimilarity(embed=unavailable, threshold=0.5))
    with pytest.raises(EmbeddingModelUnavailableError, match="no weights"):
        miner.mine_liminal_cross_eddy(tmp_path)


# --- scoring ---------------------------------------------------------------


def test_a_liminal_note_seeds_at_its_cosine_with_one_embed_call(
    tmp_path: Path,
) -> None:
    """The seed's score is the cosine; every text goes in one call."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    _eddy(tmp_path, Eddy(id="eddy-trains", title="Trains", description="Timetables."))
    embedder = FakeEmbedder()

    [seed] = IdeaMiner(similarity=fake_similarity(embedder)).mine_liminal_cross_eddy(
        tmp_path
    )

    assert seed.eddies == ("eddy-grief",)
    expected = cosine(
        word_vector(f"Wandering\n{_GRIEF_NOTE}"),
        word_vector("Grief practices\nRituals for grief."),
    )
    assert seed.score == expected
    assert len(embedder.calls) == 1


def test_below_the_threshold_nothing_seeds(tmp_path: Path) -> None:
    """The space's threshold decides, not a mining constant."""
    _liminal(tmp_path)
    _eddy(tmp_path)

    strict = IdeaMiner(similarity=fake_similarity(threshold=0.99))

    assert strict.mine_liminal_cross_eddy(tmp_path) == []


def test_an_echoing_essay_retires_the_thread(tmp_path: Path) -> None:
    """A thread whose title an essay's title echoes is already written."""
    _thread(tmp_path)
    _essay(tmp_path, "Forgiveness keeps arriving")
    miner = IdeaMiner(similarity=fake_similarity())

    assert miner.mine_thread_terminus(tmp_path) == []


def test_an_unrelated_essay_leaves_the_thread_a_terminus(tmp_path: Path) -> None:
    """A dissimilar essay title does not retire the thread."""
    _thread(tmp_path)
    _essay(tmp_path, "Train timetables of the north")
    miner = IdeaMiner(similarity=fake_similarity())

    [seed] = miner.mine_thread_terminus(tmp_path)

    assert seed.threads == ("thread-f",)


# --- tiers and refusal by the route ----------------------------------------


def test_each_text_carries_the_tier_of_what_it_is_made_of(tmp_path: Path) -> None:
    """Liminal: its own. Uncompiled eddy: intimate. Essay: its raw tier."""
    _liminal(tmp_path, tier="personal")
    _eddy(tmp_path)
    _thread(tmp_path)
    _essay(tmp_path, "Untiered essay", tier=None)
    embedder = FakeEmbedder()

    IdeaMiner(
        similarity=fake_similarity(embedder),
        privacy_override=PrivacyTierOverride.PERSONAL,
    ).mine_all(tmp_path, current_phase=Phase.UNCLASSIFIED)

    tiers = embedder.tiers
    [liminal] = [tier for text, tier in tiers.items() if text.startswith("Wandering")]
    assert liminal == PrivacyTier.PERSONAL
    assert tiers["Grief practices\nRituals for grief."] == PrivacyTier.INTIMATE
    assert tiers["Untiered essay"] == PrivacyTier.INTIMATE
    assert tiers["Forgiveness keeps arriving"] == PrivacyTier.INTIMATE


def test_a_compiled_eddy_carries_its_sources_tier(tmp_path: Path) -> None:
    """A compiled page's provenance names its sources; the most sensitive wins."""
    for frag_id, tier in (
        ("frag-a", PrivacyTier.OPEN),
        ("frag-b", PrivacyTier.PERSONAL),
    ):
        data = _fragment(frag_id, frag_id, tier).model_dump(mode="json")
        _write(tmp_path / "01-Fragments" / "Notes" / f"{frag_id}.md", data, "x")
    write_compiled_eddy_page(
        tmp_path, target_id="eddy-grief", fragment_ids=("frag-a", "frag-b")
    )
    write_compiled_eddy_page(
        tmp_path, target_id="eddy-ghost", fragment_ids=("frag-missing",)
    )
    compiled = load_compiled_pages(tmp_path)

    tiers = compiled_tiers(
        tmp_path, compiled, eddy_ids=["eddy-grief", "eddy-ghost", "eddy-none"]
    )

    assert tiers == {
        "eddy-grief": PrivacyTier.PERSONAL,
        "eddy-ghost": PrivacyTier.INTIMATE,
        "eddy-none": PrivacyTier.INTIMATE,
    }


def test_a_refused_liminal_text_is_unscored_not_guessed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The route may not see the note: no seed, and the diagnostic says so."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    miner = IdeaMiner(similarity=fake_similarity(FakeEmbedder(refuse=("Wandering",))))

    report = miner.mine_all_with_report(tmp_path, current_phase=Phase.UNCLASSIFIED)

    liminal = next(
        d for d in report.diagnostics if d.strategy is MiningStrategy.LIMINAL_CROSS_EDDY
    )
    assert liminal.candidates_kept == 0
    assert liminal.fallback_reason == (
        "1 candidate(s) not scored: the embedding route may not see their text"
    )


def test_a_refused_essay_leaves_no_thread_judged_unpublished(tmp_path: Path) -> None:
    """An essay the route may not see could be the thread's; none is guessed."""
    _thread(tmp_path)
    _essay(tmp_path, "Train timetables of the north")
    miner = IdeaMiner(similarity=fake_similarity(FakeEmbedder(refuse=("Train",))))

    report = miner.mine_all_with_report(tmp_path, current_phase=Phase.UNCLASSIFIED)

    terminus = next(
        d for d in report.diagnostics if d.strategy is MiningStrategy.THREAD_TERMINUS
    )
    assert terminus.candidates_kept == 0
    assert terminus.fallback_reason is not None
    assert terminus.fallback_reason.startswith("1 candidate(s) not scored")


def test_a_refused_thread_title_is_unscored(tmp_path: Path) -> None:
    """The thread's own title refused: it is not surfaced as unpublished."""
    _thread(tmp_path)
    _essay(tmp_path, "Train timetables of the north")
    miner = IdeaMiner(similarity=fake_similarity(FakeEmbedder(refuse=("Forgive",))))

    assert miner.mine_thread_terminus(tmp_path) == []


def test_a_refused_eddy_is_left_out_of_the_match(tmp_path: Path) -> None:
    """The note is matched only against the eddies that were embedded."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    miner = IdeaMiner(similarity=fake_similarity(FakeEmbedder(refuse=("Rituals",))))

    report = miner.mine_all_with_report(tmp_path, current_phase=Phase.UNCLASSIFIED)

    liminal = next(
        d for d in report.diagnostics if d.strategy is MiningStrategy.LIMINAL_CROSS_EDDY
    )
    assert liminal.candidates_kept == 0
    assert liminal.fallback_reason is not None
    assert liminal.fallback_reason.startswith("2 candidate(s) not scored")


# --- surfaces --------------------------------------------------------------


def _unavailable(_config: object, _environ: object = None) -> MiningSimilarity:
    """A space whose model cannot load."""

    def embed(_items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        raise EmbeddingModelUnavailableError("weights missing at /secret/cache")

    return MiningSimilarity(embed=embed, threshold=0.5)


def test_mcp_mine_refuses_with_the_fixed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek.mine`` answers ``embedding model unavailable``, nothing more."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    monkeypatch.setattr(mine_module, "mining_similarity", _unavailable)

    result = mine_tool(vault_path=tmp_path)

    assert result["status"] == "refused"
    assert result["reason"] == EMBEDDING_MODEL_UNAVAILABLE_REASON
    assert "secret" not in str(result)


def test_mcp_draft_refuses_with_the_fixed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek.draft`` cannot mine a seed, so it refuses the same way."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    monkeypatch.setattr(draft_module, "mining_similarity", _unavailable)

    def no_model(tier: PrivacyTier) -> Any:
        del tier
        pytest.fail("no draft model may be built without a seed")

    result = draft_tool(vault_path=tmp_path, llm_factory=no_model)

    assert result["status"] == "refused"
    assert result["reason"] == EMBEDDING_MODEL_UNAVAILABLE_REASON


def test_mcp_mine_mines_in_the_vaults_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a space, ``creek.mine`` seeds from it."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    monkeypatch.setattr(
        mine_module, "mining_similarity", lambda _c, _e=None: fake_similarity()
    )

    result = mine_tool(vault_path=tmp_path)

    assert result["status"] == "ok"
    assert [s["strategy"] for s in result["seeds"]] == ["liminal_cross_eddy"]


def test_the_cli_exits_1_naming_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek mine`` prints one red line and exits 1; no fallback seeds."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    monkeypatch.setattr("creek.cli._mining_similarity", _unavailable)
    monkeypatch.delenv("CREEK_CONFIG", raising=False)

    result = CliRunner().invoke(app, ["mine", "--vault", str(tmp_path)])

    assert result.exit_code == 1
    assert "Mining aborted" in result.output


def test_the_state_render_says_so_on_a_config_that_cannot_load(
    tmp_path: Path,
) -> None:
    """A broken config leaves no space: the questions say so, the view renders."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    meta = tmp_path / "00-Creek-Meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "creek_config.yaml").write_text("mining: [unclosed\n", encoding="utf-8")

    result = state_render_tool(
        vault_path=tmp_path, privacy_tier_ceiling=TierCeiling.ALL
    )

    assert result["status"] == "ok"
    assert "Suggested questions are unavailable" in result["content"]


def test_the_cli_state_renders_on_a_config_that_cannot_load(tmp_path: Path) -> None:
    """``creek state`` is a view: a broken config leaves no space, not a crash."""
    _liminal(tmp_path)
    _eddy(tmp_path)
    meta = tmp_path / "00-Creek-Meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "creek_config.yaml").write_text("mining: [unclosed\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["state", "--vault", str(tmp_path)])

    assert result.exit_code == 0, result.output
    latest = (meta / "State" / "latest.md").read_text(encoding="utf-8")
    assert "Suggested questions are unavailable" in latest
