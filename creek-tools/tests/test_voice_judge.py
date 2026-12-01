"""The model's half of the voice reports (#2161).

The hand-weighted exemplar score, the keyword metaphor and rhetoric families,
the tradition glossaries and coinage-by-absence that used to judge a voice are
deleted (epic #2155). These tests pin what replaced them,
:mod:`creek.generate.voice_judge`, with a fake provider standing in for the
network call only:

* the model's ranking is used as given, cut to the limit, in rounds when a
  register is too large for one prompt, and asked once per candidate set;
* every quotation is checked verbatim against the note it cites, and a model's
  domain name is reduced to a filename-safe slug;
* an INTIMATE passage only reaches an intimate-eligible route, and no route,
  a failed call or an unusable answer refuses rather than guesses.
"""

from __future__ import annotations

import json

import pytest

from creek.classify.llm.providers import RequestKeyRejectedError
from creek.config import CreekConfig
from creek.generate.voice import Exemplar
from creek.generate.voice_judge import (
    MAX_RANK_CANDIDATES,
    VOICE_JUDGMENT_FAILED_REASON,
    VOICE_MODEL_UNAVAILABLE_REASON,
    VoiceJudge,
    VoiceJudgmentRefusedError,
    domain_slug,
    parse_extraction,
    parse_ranking,
    voice_judge_from_config,
)
from creek.link.cluster_names import NamingRoute
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from tests.generate.voice_model import (
    EMPTY_EXTRACTION,
    FakeVoiceModel,
    candidate_excerpts,
    install_configured_model,
    metaphor_from_first_sentence,
    voice_judge,
)


def _exemplar(
    frag_id: str, body: str | None = None, tier: PrivacyTier = PrivacyTier.PERSONAL
) -> Exemplar:
    """One candidate passage."""
    fragment = Fragment(
        id=frag_id,
        title=f"Title {frag_id}",
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        privacy_tier=tier,
    )
    return Exemplar(
        fragment=fragment,
        body=body if body is not None else f"Passage {frag_id} flows on. It ends.",
    )


def _refusal(judge: VoiceJudge, exemplars: list[Exemplar]) -> VoiceJudgmentRefusedError:
    """Return the refusal ranking *exemplars* raises."""
    with pytest.raises(VoiceJudgmentRefusedError) as caught:
        judge.rank("analytical", exemplars, 5)
    return caught.value


# ---- Ranking ----


def test_the_ranking_is_the_models_order_cut_to_the_limit() -> None:
    """Nothing is scored: the model's choice, best first, at most *limit*."""
    model = FakeVoiceModel(rank=lambda _excerpts: [3, 1, 2])
    exemplars = [_exemplar("a"), _exemplar("b"), _exemplar("c")]

    ranked = voice_judge(model).rank("analytical", exemplars, 2)

    assert [e.fragment.id for e in ranked] == ["c", "a"]


def test_candidates_are_shown_by_id_with_their_audience() -> None:
    """The prompt order is stable, and each candidate states its audience."""
    model = FakeVoiceModel()
    exemplars = [_exemplar("b", tier=PrivacyTier.OPEN), _exemplar("a")]

    voice_judge(model).rank("analytical", exemplars, 5)

    prompt = model.ranking_prompts[0]
    assert "Candidate 1 (audience: personal)\nPassage a" in prompt
    assert "Candidate 2 (audience: open)\nPassage b" in prompt
    assert '"analytical" register' in prompt


def test_a_model_that_chooses_none_leaves_the_register_empty() -> None:
    """``{"ranked": []}`` is a judgment, not a failure."""
    model = FakeVoiceModel(rank=lambda _excerpts: [])

    assert voice_judge(model).rank("raw", [_exemplar("a")], 5) == []


def test_an_empty_register_asks_nothing() -> None:
    """No candidate, no call, and no refusal."""
    model = FakeVoiceModel()

    assert voice_judge(model).rank("raw", [], 5) == []
    assert model.prompts == []


def test_a_large_register_is_ranked_in_rounds() -> None:
    """No prompt carries more than one chunk, and the pool shrinks each round."""
    model = FakeVoiceModel()
    exemplars = [_exemplar(f"f{index:03d}") for index in range(90)]

    ranked = voice_judge(model).rank("raw", exemplars, 5)

    counts = [len(candidate_excerpts(p)) for p in model.ranking_prompts]
    assert counts == [MAX_RANK_CANDIDATES, MAX_RANK_CANDIDATES, 10, 15]
    assert [e.fragment.id for e in ranked] == ["f000", "f001", "f002", "f003", "f004"]


def test_a_ranking_is_asked_once_per_candidate_set() -> None:
    """A smaller limit is served from the cache; a larger one asks again."""
    model = FakeVoiceModel()
    judge = voice_judge(model)
    exemplars = [_exemplar("a"), _exemplar("b"), _exemplar("c")]

    judge.rank("raw", exemplars, 3)
    assert [e.fragment.id for e in judge.rank("raw", exemplars, 2)] == ["a", "b"]
    assert len(model.ranking_prompts) == 1

    judge.rank("raw", exemplars, 4)
    assert len(model.ranking_prompts) == 2


def test_parse_ranking_drops_out_of_range_repeats_and_booleans() -> None:
    """Only real candidate numbers survive, each once."""
    answer = '```json\n{"ranked": [2, 2, 0, 9, true, "1", 1]}\n```'

    assert parse_ranking(answer, 3) == [2, 1]


@pytest.mark.parametrize(
    "answer",
    ["no idea", '{"ranked": "1, 2"}', "[1, 2]", '{"ranked": [1,'],
)
def test_an_unusable_ranking_refuses(answer: str) -> None:
    """Anything but ``{"ranked": [...]}`` is a failed judgment."""
    refusal = _refusal(voice_judge(FakeVoiceModel(answer=answer)), [_exemplar("a")])

    assert not refusal.unavailable
    assert refusal.reason == VOICE_JUDGMENT_FAILED_REASON


# ---- Routes and refusal ----


def test_no_route_refuses_as_unavailable() -> None:
    """A judge with no route guesses nothing."""
    refusal = _refusal(VoiceJudge.of(), [_exemplar("a")])

    assert refusal.unavailable
    assert refusal.reason == VOICE_MODEL_UNAVAILABLE_REASON


def test_an_intimate_passage_never_reaches_a_cloud_route() -> None:
    """A cloud route is shown only what its tier gate admits."""
    model = FakeVoiceModel()
    exemplars = [
        _exemplar("open-a", body="Shareable passage. Fine."),
        _exemplar(
            "intimate-b", body="SECRET passage. Hidden.", tier=PrivacyTier.INTIMATE
        ),
    ]

    ranked = voice_judge(model, provider_name="anthropic").rank("raw", exemplars, 5)

    assert [e.fragment.id for e in ranked] == ["open-a"]
    assert all("SECRET" not in prompt for prompt in model.prompts)


def test_a_register_only_intimate_routes_may_see_refuses_on_a_cloud_route() -> None:
    """With every candidate refused to the route, nothing is asked."""
    model = FakeVoiceModel()
    exemplars = [_exemplar("x", tier=PrivacyTier.INTIMATE)]

    refusal = _refusal(voice_judge(model, provider_name="anthropic"), exemplars)

    assert refusal.unavailable
    assert model.prompts == []


def test_the_route_that_may_see_the_most_passages_is_chosen() -> None:
    """A local route that admits INTIMATE wins over a cloud route that does not."""
    cloud, local = FakeVoiceModel(), FakeVoiceModel()
    judge = VoiceJudge.of(
        NamingRoute(provider=cloud, provider_name="anthropic"),
        NamingRoute(provider=local, provider_name="ollama"),
    )
    exemplars = [_exemplar("a"), _exemplar("b", tier=PrivacyTier.INTIMATE)]

    ranked = judge.rank("raw", exemplars, 5)

    assert [e.fragment.id for e in ranked] == ["a", "b"]
    assert cloud.prompts == []
    assert len(local.prompts) == 1


def test_a_failed_call_refuses_and_a_rejected_key_propagates() -> None:
    """A transport failure is a refusal; a refused relayed key stops the pass."""
    failing = _refusal(
        voice_judge(FakeVoiceModel(error=RuntimeError("down"))), [_exemplar("a")]
    )
    assert not failing.unavailable

    rejecting = voice_judge(FakeVoiceModel(error=RequestKeyRejectedError("no")))
    with pytest.raises(RequestKeyRejectedError):
        rejecting.rank("raw", [_exemplar("a")], 5)


def test_routes_resolve_once_and_only_when_asked() -> None:
    """Building the judge probes nothing; the first judgment resolves routes."""
    calls: list[int] = []

    def resolve() -> tuple[NamingRoute, ...]:
        calls.append(1)
        return ()

    judge = VoiceJudge(resolve_routes=resolve)
    assert calls == []
    for _ in range(2):
        with pytest.raises(VoiceJudgmentRefusedError):
            judge.extract([_exemplar("a")])
    assert calls == [1]


def test_the_configured_routes_are_the_vaults_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no configured model the judge refuses; with one it asks it."""
    exemplars = [_exemplar("a")]
    assert _refusal(voice_judge_from_config(CreekConfig()), exemplars).unavailable

    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model)

    ranked = voice_judge_from_config(CreekConfig()).rank("raw", exemplars, 5)

    assert [e.fragment.id for e in ranked] == ["a"]
    assert len(model.prompts) == 1


# ---- Extraction ----


def test_extraction_keeps_only_quotations_found_in_their_note() -> None:
    """A quotation not in the cited note is dropped, and so is an item left bare."""
    batch = [_exemplar("a", body="The river   carries grief.  Then it rests.")]
    answer = {
        **EMPTY_EXTRACTION,
        "metaphor_families": [
            {
                "domain": "Water",
                "expressions": ["river", "river", ""],
                "quotes": [
                    {"note": 1, "sentence": "The river carries grief."},
                    {"note": 1, "sentence": "An invented sentence."},
                    {"note": 2, "sentence": "Then it rests."},
                    {"note": True, "sentence": "Then it rests."},
                    "not an object",
                ],
            },
            {
                "domain": "fire",
                "expressions": ["flame"],
                "quotes": [{"note": 1, "sentence": "Nothing burns here."}],
            },
        ],
        "rhetorical_moves": [
            {
                "name": "Turn to rest",
                "description": "Ends\non a pause.",
                "quotes": [{"note": 1, "sentence": "Then it rests."}],
            },
            {"name": "", "description": "unnamed", "quotes": []},
        ],
        "coinages": [
            {
                "term": "Griefwater",
                "gloss": "grief that moves",
                "quotes": [{"note": 1, "sentence": "The river carries grief."}],
            }
        ],
        "borrowed_terms": [
            {
                "term": "Dukkha",
                "tradition": "Buddhist",
                "quotes": [{"note": 1, "sentence": "The river carries grief."}],
            },
            {"term": "karma", "tradition": "", "quotes": []},
        ],
    }

    found = parse_extraction(json.dumps(answer), batch)

    (water,) = found.metaphor_families
    assert water.domain == "water"
    assert water.expressions == ("river",)
    assert [u.sentence for u in water.usages] == ["The river carries grief."]
    assert [u.fragment_id for u in water.usages] == ["a"]
    (move,) = found.rhetorical_moves
    assert (move.name, move.description) == ("Turn to rest", "Ends on a pause.")
    assert [(c.term, c.gloss) for c in found.coinages] == [
        ("griefwater", "grief that moves")
    ]
    assert [(b.term, b.tradition) for b in found.borrowed_terms] == [
        ("dukkha", "buddhist")
    ]


def test_an_answer_with_no_json_object_refuses() -> None:
    """Prose instead of JSON is a failed judgment."""
    with pytest.raises(VoiceJudgmentRefusedError):
        parse_extraction("The writer likes water.", [_exemplar("a")])


def test_a_section_that_is_not_a_list_reads_as_empty() -> None:
    """A malformed section finds nothing rather than failing the whole answer."""
    found = parse_extraction('{"coinages": {"term": "x"}}', [_exemplar("a")])

    assert found.coinages == ()
    assert found.metaphor_families == ()


@pytest.mark.parametrize(
    ("domain", "slug"),
    [
        ("../../Etc Passwd", "etc-passwd"),
        ("Water / Tides", "water-tides"),
        ("  Fire!  ", "fire"),
        (42, ""),
        ("***", ""),
    ],
)
def test_a_metaphor_domain_is_a_filename_safe_slug(domain: object, slug: str) -> None:
    """A model's domain names a file, so only letters, digits and hyphens survive."""
    assert domain_slug(domain) == slug


def test_extraction_reads_in_batches_and_merges_by_name() -> None:
    """Twelve passages are two calls; one domain across both merges into one."""
    model = FakeVoiceModel(extract=metaphor_from_first_sentence("water", "flow"))
    exemplars = [_exemplar(f"f{index:02d}") for index in range(12)]

    found = voice_judge(model).extract(exemplars)

    assert len(model.extraction_prompts) == 2
    (water,) = found.metaphor_families
    assert [u.fragment_id for u in water.usages] == ["f00", "f10"]
    assert water.expressions == ("flow",)


def test_moves_coinages_and_borrowings_merge_across_batches() -> None:
    """Every section folds a repeat into its first entry, usages joined."""

    def every_section(notes: list[str]) -> dict[str, object]:
        quote = [{"note": 1, "sentence": notes[0].split(". ")[0] + "."}]
        return {
            "metaphor_families": [],
            "rhetorical_moves": [{"name": "Echo", "description": "d", "quotes": quote}],
            "coinages": [{"term": "flowness", "gloss": "g", "quotes": quote}],
            "borrowed_terms": [{"term": "sangha", "tradition": "zen", "quotes": quote}],
        }

    model = FakeVoiceModel(extract=every_section)
    exemplars = [_exemplar(f"f{index:02d}") for index in range(11)]

    found = voice_judge(model).extract(exemplars)

    assert [len(m.usages) for m in found.rhetorical_moves] == [2]
    assert [len(c.usages) for c in found.coinages] == [2]
    assert [len(b.usages) for b in found.borrowed_terms] == [2]


def test_extraction_of_nothing_asks_nothing() -> None:
    """No passages, no call."""
    model = FakeVoiceModel()

    found = voice_judge(model).extract([])

    assert found.metaphor_families == ()
    assert model.prompts == []
