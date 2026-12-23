"""The writing desk's ontology agent finds paradoxes by the model (#2235).

Epic #2155: model or nothing. The agent used to flag a paradox whenever the
corpus held two opposite Archetypal Wavelength phases, two opposite confidence
labels, or one frequency marked both medicine and toxic. Those tables and the
three rule tests in ``tests/test_real_agents.py`` that pinned only them are
deleted: a label pair is not a contradiction a person holds. The agent now
asks :mod:`creek.generate.liminal_judge`, on the same routes, per-tier
admission and strict-JSON verdicts the paradox report uses, which of the
closest cached-vector pairs contradict. With no model, no vector, or an
unusable answer it reports that it could not judge, and finds nothing.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek.author import agents as agents_module
from creek.author.agents import (
    DESK_PARADOX_PAIRS,
    OntologySpecialist,
    default_specialists,
)
from creek.author.conductor import build_default_conductor
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.generate.liminal_judge import (
    LIMINAL_JUDGMENT_FAILED_REASON,
    LIMINAL_MODEL_UNAVAILABLE_REASON,
)
from creek.generate.paradox import PARADOX_EMBEDDINGS_UNAVAILABLE_REASON
from creek.link import cluster_names
from creek.link.embeddings import EmbeddingLinker, embeddings_cache_path
from tests.generate.voice_model import FakeVoiceModel, install_configured_model
from tests.helpers import write_raw_fragment_file
from tests.synchronicity_support import seed_vector_cache

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.author.models import OntologyAnalysis
    from creek.classify.llm.base import LLMProvider
    from creek.link.vector_matrix import CachedVectors

_NOTES = "01-Fragments/Notes"

_CONCURRENT_GATHERS: Final[int] = 2
"""How many ``gather()`` calls share one specialist in the concurrency test."""

_OVERLAP_TIMEOUT_SECONDS: Final[float] = 5.0
"""How long the first cache read waits for the second ``gather()`` to start."""

_TWO_READS: Final[int] = 2
"""One read for the first cache file, one for its rewrite."""

_ONE_SECOND_NS: Final[int] = 1_000_000_000
"""Pushes a rewritten cache's mtime unambiguously past the first one's."""

_REAL_CONFIGURED_ROUTE = cluster_names._configured_route
"""The route builder, captured before the suite-wide fixture stubs it out."""


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear any leaked ``CREEK_CONFIG`` so tests use the vault's defaults."""
    monkeypatch.delenv("CREEK_CONFIG", raising=False)


def _write(
    vault: Path,
    frag_id: str,
    body: str,
    frontmatter: str = "",
    *,
    privacy_tier: str | None = "open",
) -> None:
    """Write one fragment, with *frontmatter* added to the helper's header."""
    write_raw_fragment_file(
        vault,
        _NOTES,
        frag_id,
        f"Note {frag_id}",
        body=body,
        privacy_tier=privacy_tier,
    )
    if frontmatter:
        path = vault / _NOTES / f"{frag_id}.md"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("---\n", f"---\n{frontmatter}", 1), "utf-8")


def _seed_pair(vault: Path, *, cache: bool = True) -> None:
    """Two close fragments, one affirming, one denying, on opposite phases."""
    _write(vault, "frag-yes", "YES I will move.", "wavelength:\n  phase: rising\n")
    _write(vault, "frag-no", "NO I will stay.", "wavelength:\n  phase: diminishing\n")
    if cache:
        seed_vector_cache(vault, {"frag-yes": [1.0, 0.0], "frag-no": [1.0, 0.0]})


def _tension(first: str, second: str) -> str | None:
    """A model that calls an affirm/deny pair a contradiction."""
    texts = {first[:3], second[:3]}
    return "Moving and staying are both held." if texts == {"YES", "NO "} else None


def _analysis(
    vault: Path,
    *,
    admit: Callable[[LLMProvider], bool] | None = None,
    override: PrivacyTierOverride | None = None,
) -> OntologyAnalysis:
    """Run the ontology agent and return its analysis."""
    bundle = OntologySpecialist(admit=admit).gather("q", vault, override=override)
    assert bundle.ontology is not None
    return bundle.ontology


def test_the_models_contradiction_is_the_paradox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close pair the model calls contradictory is surfaced in its words."""
    _seed_pair(tmp_path)
    model = FakeVoiceModel(contradict=_tension)
    install_configured_model(monkeypatch, model)

    analysis = _analysis(tmp_path)

    assert analysis.paradox_refusal is None
    assert len(analysis.paradoxes) == 1
    paradox = analysis.paradoxes[0]
    assert paradox.kind == "contradiction"
    assert set(paradox.fragment_ids) == {"frag-yes", "frag-no"}
    assert paradox.description == "Moving and staying are both held."
    assert len(model.contradiction_prompts) == 1
    assert "YES I will move." in model.contradiction_prompts[0]


def test_a_model_no_is_no_paradox_whatever_the_labels_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opposite phases are not a paradox when the model finds no contradiction."""
    _seed_pair(tmp_path)
    install_configured_model(
        monkeypatch, FakeVoiceModel(contradict=lambda _a, _b: None)
    )

    analysis = _analysis(tmp_path)

    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal is None


def test_no_model_reports_it_cannot_judge_and_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No route: the opposite phases on disk never stand in for a judgment."""
    _seed_pair(tmp_path)
    monkeypatch.setattr(cluster_names, "_configured_route", lambda _cfg, _admit: None)

    analysis = _analysis(tmp_path)

    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal == LIMINAL_MODEL_UNAVAILABLE_REASON
    # The rest of the analysis is still the model's own classification.
    assert {entry.value.value for entry in analysis.phases} == {"rising", "diminishing"}


@pytest.mark.parametrize(
    "answer",
    ["not json at all", '{"verdicts": []}', '{"verdicts": [{"pair": 1}]}'],
)
def test_a_malformed_answer_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """An answer that is not the strict JSON asked for finds nothing."""
    _seed_pair(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel(answer=answer))

    analysis = _analysis(tmp_path)

    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal == LIMINAL_JUDGMENT_FAILED_REASON


def test_no_cached_vector_reports_it_cannot_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing embedded there is no candidate pair; that is not "none"."""
    _seed_pair(tmp_path, cache=False)
    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model)

    analysis = _analysis(tmp_path)

    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal == PARADOX_EMBEDDINGS_UNAVAILABLE_REASON
    assert model.prompts == []


def test_a_single_fragment_asks_nothing_and_refuses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One fragment has no pair: nothing to judge, so no model and no refusal."""
    _write(tmp_path, "frag-solo", "Alone.")
    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model)

    analysis = _analysis(tmp_path)

    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal is None
    assert model.prompts == []


def test_an_intimate_body_never_reaches_a_cloud_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route gate reads the raw tier, and an intimate one stays local."""
    for fid, body in (("frag-a", "YES go."), ("frag-b", "NO stay.")):
        _write(tmp_path, fid, body, privacy_tier="intimate")
    seed_vector_cache(tmp_path, {"frag-a": [1.0, 0.0], "frag-b": [1.0, 0.0]})
    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model, provider_name="anthropic")

    analysis = _analysis(tmp_path, override=PrivacyTierOverride.INTIMATE)

    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal == LIMINAL_MODEL_UNAVAILABLE_REASON
    assert model.prompts == []


def test_only_the_closest_pairs_are_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One desk run asks about at most :data:`DESK_PARADOX_PAIRS` pairs."""
    count = DESK_PARADOX_PAIRS + 4
    vectors = {}
    for index in range(count):
        fid = f"frag-{index:02d}"
        _write(tmp_path, fid, f"Body {index}.")
        vectors[fid] = [1.0, index / 1000]
    seed_vector_cache(tmp_path, vectors)
    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model)

    analysis = _analysis(tmp_path)

    assert len(analysis.paradoxes) == DESK_PARADOX_PAIRS
    asked = sum(prompt.count("\nPassage A: ") for prompt in model.contradiction_prompts)
    assert asked == DESK_PARADOX_PAIRS
    # The closest pairs are the adjacent ones, whose vectors differ least.
    assert all(
        abs(int(a[-2:]) - int(b[-2:])) == 1
        for a, b in (p.fragment_ids for p in analysis.paradoxes)
    )


def test_the_admit_test_gates_the_configured_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider the caller's admit test refuses is never asked."""
    _seed_pair(tmp_path)
    model = FakeVoiceModel()
    monkeypatch.setattr(cluster_names, "_configured_route", _REAL_CONFIGURED_ROUTE)
    monkeypatch.setattr(cluster_names, "build_provider", lambda _cfg: model)

    refused = _analysis(tmp_path, admit=lambda _provider: False)
    admitted = _analysis(tmp_path, admit=lambda _provider: True)

    assert refused.paradox_refusal == LIMINAL_MODEL_UNAVAILABLE_REASON
    assert admitted.paradox_refusal is None
    assert len(admitted.paradoxes) == 1


def test_the_admit_test_is_threaded_from_the_conductor() -> None:
    """``build_default_conductor`` hands its admit test to the ontology agent."""

    def admit(_provider: LLMProvider) -> bool:
        return True

    conductor = build_default_conductor(max_rounds=1, paradox_admit=admit)
    ontology = [s for s in conductor.specialists if isinstance(s, OntologySpecialist)]

    assert [specialist.admit for specialist in ontology] == [admit]
    assert default_specialists()[-1].name == "ontology"


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_mcp_desk_judges_paradoxes_under_the_model_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, dry_run: bool
) -> None:
    """``creek.author`` passes the model pin as the paradox admission test."""
    from creek_mcp.tools import author as author_module
    from creek_mcp.tools.link import admitted_by_pin

    seen: dict[str, object] = {}

    def capture(**kwargs: object) -> object:
        seen.update(kwargs)
        raise RuntimeError

    monkeypatch.setattr(author_module, "run_author", capture)
    monkeypatch.setattr(author_module, "plan_author", capture)

    author_module.author_tool(vault_path=tmp_path, query="q", dry_run=dry_run)

    assert seen["paradox_admit"] is admitted_by_pin


def test_a_host_without_the_vector_reader_reports_it_cannot_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``[embeddings]`` extra: the cache cannot be read, nothing is guessed."""
    from creek.link.embeddings import EmbeddingLinker

    _seed_pair(tmp_path)

    def no_reader(_self: object, _path: Path) -> dict[str, object]:
        raise ImportError

    monkeypatch.setattr(EmbeddingLinker, "load_cache_vectors", no_reader)

    analysis = _analysis(tmp_path)

    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal == PARADOX_EMBEDDINGS_UNAVAILABLE_REASON


class _CountingCache:
    """Count :meth:`EmbeddingLinker.load_cache_vectors` calls, delegating to it.

    Attributes:
        calls: How many times the parquet cache was read.
    """

    def __init__(self, hold: threading.Event | None = None) -> None:
        """Wrap the real reader.

        Args:
            hold: When set, the first read waits for it (bounded), so a second
                concurrent ``gather()`` is certainly in flight while it reads.
        """
        self.calls = 0
        self._hold = hold
        self._real = EmbeddingLinker.load_cache_vectors

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replace the reader for this test."""
        counter = self

        def counted(linker: EmbeddingLinker, path: Path) -> CachedVectors:
            counter.calls += 1
            if counter._hold is not None:
                counter._hold.wait(timeout=_OVERLAP_TIMEOUT_SECONDS)
            return counter._real(linker, path)

        monkeypatch.setattr(EmbeddingLinker, "load_cache_vectors", counted)


def test_two_concurrent_gathers_read_the_cache_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One specialist shared by two concurrent ``gather()``s reads once (#2251).

    The first read is held until the second ``gather()`` has started, so the
    two really overlap; the second must wait for the first's read and reuse
    it rather than reading the parquet itself.
    """
    _seed_pair(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel(contradict=_tension))
    second_started = threading.Event()
    counter = _CountingCache(hold=second_started)
    counter.install(monkeypatch)
    real_load_passages = agents_module._load_passages
    entered: list[int] = []
    entered_lock = threading.Lock()

    def load_passages(vault: Path, override: PrivacyTierOverride | None) -> Any:
        with entered_lock:
            entered.append(1)
            if len(entered) == _CONCURRENT_GATHERS:
                second_started.set()
        return real_load_passages(vault, override)

    monkeypatch.setattr(agents_module, "_load_passages", load_passages)
    specialist = OntologySpecialist()

    with ThreadPoolExecutor(max_workers=_CONCURRENT_GATHERS) as pool:
        bundles = list(
            pool.map(
                lambda _i: specialist.gather("q", tmp_path),
                range(_CONCURRENT_GATHERS),
            )
        )

    assert counter.calls == 1
    for bundle in bundles:
        assert bundle.ontology is not None
        assert len(bundle.ontology.paradoxes) == 1


def test_a_rewritten_cache_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sharing changes when the parquet is read, never what is read.

    An unchanged cache is read once across calls; once ``creek link`` rewrites
    it, the next ``gather()`` sees the new vectors, exactly as before.
    """
    _seed_pair(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel(contradict=_tension))
    counter = _CountingCache()
    counter.install(monkeypatch)
    specialist = OntologySpecialist()

    first = specialist.gather("q", tmp_path)
    second = specialist.gather("q", tmp_path)
    assert counter.calls == 1

    seed_vector_cache(tmp_path, {"frag-yes": [1.0, 0.0], "frag-no": [0.0, 1.0]})
    cache_path = embeddings_cache_path(tmp_path)
    stat = cache_path.stat()
    os.utime(cache_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + _ONE_SECOND_NS))
    third = specialist.gather("q", tmp_path)

    assert counter.calls == _TWO_READS
    assert first.ontology is not None
    assert second.ontology is not None
    assert third.ontology is not None
    assert len(first.ontology.paradoxes) == 1
    assert second.ontology.paradoxes == first.ontology.paradoxes
    assert third.ontology.paradoxes == ()


def test_a_single_passage_corpus_never_reads_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One passage has no pair, so the parquet is not read at all (#2251)."""
    _write(tmp_path, "frag-solo", "Alone.")
    seed_vector_cache(tmp_path, {"frag-solo": [1.0, 0.0]})
    install_configured_model(monkeypatch, FakeVoiceModel())
    counter = _CountingCache()
    counter.install(monkeypatch)

    analysis = _analysis(tmp_path)

    assert counter.calls == 0
    assert analysis.paradoxes == ()
    assert analysis.paradox_refusal is None
