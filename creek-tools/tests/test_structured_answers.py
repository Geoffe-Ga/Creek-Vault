"""A local model is held to the shape of the answer Creek parses (#2432).

``llama3.2:3b`` and ``mistral`` answered these prompts correctly and left off
the closing brackets, so whole reports refused. Ollama takes a JSON schema.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from unittest.mock import MagicMock

import pytest

from creek.classify.llm import LLMClassifier, providers
from creek.classify.llm.answer_schema import CLASSIFICATION_SCHEMA
from creek.classify.llm.completion import Completion
from creek.classify.llm.prompts import CLASSIFICATION_PROMPT
from creek.classify.llm.providers import OllamaProvider
from creek.classify.position import build_position_prompt, parse_position
from creek.classify.structured import (
    LONGEST_LIMIT,
    JSONProvider,
    ShapedPrompt,
    complete_json,
    complete_prompt,
    object_schema,
    text_schema,
)
from creek.compile.engine import (
    ANSWER_MAX_TOKENS,
    COMPILE_SCHEMA,
    MAX_CLAIM_SOURCES,
    MAX_CLAIMS,
    MAX_PARADOXES,
    CompileRequestError,
    _parse_llm_payload,
    default_llm,
)
from creek.config import LLMConfig
from creek.generate.liminal_judge import (
    _CONTRADICTION,
    _DECISION,
    COINCIDENCE_PROMPT,
    CONTRADICTION_PROMPT,
    DECISION_PROMPT,
    GLOSS_PROMPT,
    MAX_REASON_CHARS,
    PRESERVATION_PROMPT,
    LiminalJudge,
    LiminalJudgmentRefusedError,
    Passage,
)
from creek.generate.ontology_glossary import iter_ontology_terms
from creek.generate.voice import Exemplar
from creek.generate.voice_judge import EXTRACT_SCHEMA, MAX_QUOTE_CHARS, VoiceJudge
from creek.link.cluster_names import NamingRoute
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    PrivacyTier,
    SourcePlatform,
)
from creek_mcp.server import _complete_reflection
from creek_mcp.tools import reflect


def _fragment(name: str) -> Fragment:
    """A made-up note."""
    source = FragmentSource(platform=SourcePlatform.JOURNAL)
    return Fragment(id=f"frag-{name}", title=name, source=source)


def _smallest(schema: Any) -> Any:
    """The least a model held to *schema* can answer."""
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        return _smallest(schema["anyOf"][0])
    if "prefixItems" in schema:
        return [_smallest(entry) for entry in schema["prefixItems"]]
    if schema["type"] == "object":
        return {key: _smallest(schema["properties"][key]) for key in schema["required"]}
    if schema["type"] == "array":
        return [_smallest(schema["items"])]
    return {"boolean": True, "integer": 1, "number": 1, "string": "The river is low."}[
        schema["type"]
    ]


@pytest.fixture
def ollama(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Ollama, answering the least its ``format`` allows."""

    def _answer(_config: object, _path: str, *, payload: Any, timeout: float) -> Any:
        del timeout
        text = json.dumps(_smallest(payload["format"])) if "format" in payload else "no"
        response = MagicMock()
        response.json.return_value = {"response": text, "done_reason": "stop"}
        return response

    post = MagicMock(side_effect=_answer)
    monkeypatch.setattr(providers, "ollama_post", post)
    return post


@pytest.fixture
def route() -> NamingRoute:
    """The route to that model."""
    return NamingRoute(provider=OllamaProvider(LLMConfig()), provider_name="ollama")


def test_every_candidate_is_answered_once(
    ollama: MagicMock, route: NamingRoute
) -> None:
    """A model held to the shape can't skip one, repeat one or stop early."""
    judge = LiminalJudge.of(route)
    notes = [Passage(_fragment(n), "The river is low.") for n in "abc"]

    decided = judge.decisions(notes)
    contradicted = judge.contradictions([(notes[0], notes[1]), (notes[1], notes[2])])
    coincided = judge.coincidences([(notes[0], notes[2])])

    assert [v.fragment_ids for v in decided] == [("frag-a",), ("frag-b",), ("frag-c",)]
    assert len(contradicted) == 2
    assert len(coincided) == 1
    assert ollama.call_count == 3


@pytest.mark.parametrize(
    ("kind", "said", "reasons"),
    [
        ("deciding", "Whether to sell.", ["Whether to sell."]),
        ("deciding", "", ["the boat"]),
        ("decided", "Whether to sell.", []),
        ("other", "", []),
    ],
)
def test_only_a_note_that_is_deciding_is_a_decision(
    ollama: MagicMock, route: NamingRoute, kind: str, said: str, reasons: list[str]
) -> None:
    """A choice already made, or somebody else's, has a name of its own (#2456).

    ``mistral`` leaves the reason empty now and then, so what the note is about
    stands in for it.
    """
    entry = {"note": 1, "about": "the boat", "kind": kind, "reason": said}
    answer = ollama.side_effect(None, "", payload={}, timeout=1)
    answer.json.return_value["response"] = json.dumps({"verdicts": [entry]})
    ollama.side_effect = None
    ollama.return_value = answer

    found = LiminalJudge.of(route).decisions([Passage(_fragment("a"), "The boat.")])

    assert [verdict.reason for verdict in found] == reasons


def test_a_classification_is_held_to_its_values(
    ollama: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And the reasoning, which comes first, is kept beside it (#2456)."""
    monkeypatch.setattr(providers, "check_ollama_available", lambda *_a, **_k: True)

    result = LLMClassifier(LLMConfig()).classify_with_reasoning(
        _fragment("a"), content="Low water."
    )

    shape = ollama.call_args.kwargs["payload"]["format"]["properties"]
    assert next(iter(shape)) == "reasoning"
    assert shape["frequency"]["properties"]["primary"]["enum"] == list(Frequency)
    assert result.succeeded
    assert result.reasoning == "The river is low."
    assert result.fragment.frequency.primary == "F1"
    assert result.fragment.voice.confidence == "musing"
    assert result.fragment.praxis_potential == "none"
    assert result.fragment.praxis_type is None


def _texts(schema: Any) -> list[Any]:
    """Return every free text *schema* allows."""
    if isinstance(schema, list):
        return [found for item in schema for found in _texts(item)]
    if not isinstance(schema, dict):
        return []
    if schema.get("type") == "string" and "enum" not in schema:
        return [schema]
    return [found for value in schema.values() for found in _texts(value)]


@pytest.mark.parametrize(
    ("schema", "texts", "longest"),
    [
        (CLASSIFICATION_SCHEMA, 5, LONGEST_LIMIT),
        (EXTRACT_SCHEMA, 12, MAX_QUOTE_CHARS),
        (COMPILE_SCHEMA, 5, 600),
        (_DECISION.schema(1), 2, MAX_REASON_CHARS),
        (_CONTRADICTION.schema(1), 3, MAX_REASON_CHARS),
    ],
)
def test_no_text_in_an_answer_can_go_on_for_ever(
    schema: Any, texts: int, longest: int
) -> None:
    """One that did cost the note, or the report, its answer (#2476, #2478)."""
    limits = [text["maxLength"] for text in _texts(schema)]

    assert len(limits) == texts
    assert max(limits) == longest
    assert longest < 2_000


def test_a_text_that_needs_more_room_is_never_cut_short() -> None:
    """A limit of 2,000 made one Ollama refuse every answer (#2539)."""
    assert text_schema(1_999) == {"type": "string", "maxLength": 1_999}
    assert text_schema(2_000) == {"type": "string"}


def test_no_prompt_shows_an_answer_to_copy() -> None:
    """``llama3.2:3b`` called 45 of 48 notes ``forming``, as the example did."""
    asked = "\n".join(
        [
            CLASSIFICATION_PROMPT,
            DECISION_PROMPT,
            CONTRADICTION_PROMPT,
            COINCIDENCE_PROMPT,
            PRESERVATION_PROMPT,
            GLOSS_PROMPT,
        ]
    )

    assert "confidence: forming" not in asked
    assert "primary: F3" not in asked
    assert not re.search(r'": (true|false)', asked)


def test_the_decision_question_asks_for_the_options() -> None:
    """Asked only what was decided, ``mistral`` left the options out (#2561)."""
    assert "every option the note mentions" in DECISION_PROMPT


def test_the_voice_judge_reads_what_it_asked_for(
    ollama: MagicMock, route: NamingRoute
) -> None:
    """Both of its questions, with the quotation checked as ever."""
    judge = VoiceJudge.of(route)
    exemplars = [Exemplar(fragment=_fragment("a"), body="The river is low.")]

    assert judge.rank("raw", exemplars, 5) == exemplars
    found = judge.extract(exemplars)

    assert [m.domain for m in found.metaphor_families] == ["the-river-is-low"]
    assert len(found.rhetorical_moves) == 1
    assert len(found.coinages) == 1
    assert len(found.borrowed_terms) == 1
    assert ollama.call_count == 2


def test_compile_asks_for_the_payload_it_parses(ollama: MagicMock) -> None:
    """The third place that refuses an answer that isn't whole."""
    answer = default_llm(LLMConfig())("Compile this.")

    payload = _parse_llm_payload(answer)

    assert payload["claims"][0]["fragment_ids"] == ["The river is low."]
    assert len(payload["paradoxes"]) == 1
    options = ollama.call_args.kwargs["payload"]["options"]
    assert options["num_predict"] == ANSWER_MAX_TOKENS


def _lists(schema: Any) -> list[Any]:
    """Return every list *schema* allows."""
    if isinstance(schema, list):
        return [found for item in schema for found in _lists(item)]
    if not isinstance(schema, dict):
        return []
    inside = [found for value in schema.values() for found in _lists(value)]
    return [schema, *inside] if schema.get("type") == "array" else inside


def test_a_compiled_page_has_an_end() -> None:
    """With no end to its claims, ``qwen3:8b`` wrote for ten minutes (#2568)."""
    limits = [found.get("maxItems") for found in _lists(COMPILE_SCHEMA)]

    assert limits == [
        MAX_CLAIMS,
        MAX_CLAIM_SOURCES,
        MAX_PARADOXES,
        MAX_CLAIM_SOURCES,
    ]


def test_the_fullest_compiled_page_fits_under_its_ceiling() -> None:
    """At four characters a token, with every list and text at its limit."""
    ids = ["frag-0123456789ab"] * MAX_CLAIM_SOURCES
    text = "word " * 120
    page = {
        "claims": [{"id": "claim-01", "text": text, "fragment_ids": ids}] * MAX_CLAIMS,
        "paradoxes": [{"description": text, "fragment_ids": ids}] * MAX_PARADOXES,
    }

    assert len(json.dumps(page)) / 4 <= ANSWER_MAX_TOKENS


def test_a_compiled_page_cut_short_is_refused_in_words(ollama: MagicMock) -> None:
    """Half an answer is not parsed, and the reader is told what helps."""
    ollama.side_effect = None
    ollama.return_value = MagicMock(
        json=lambda: {"response": '{"claims": [{"id"', "done_reason": "length"}
    )

    with pytest.raises(CompileRequestError, match="longer than Creek allows"):
        default_llm(LLMConfig())("Compile this.")


def test_a_long_list_is_given_room_to_finish(
    ollama: MagicMock, route: NamingRoute
) -> None:
    """Thirty verdicts don't fit in what ten need."""
    everyone = frozenset({PrivacyTier.PERSONAL})
    LiminalJudge.of(route).unglossed("A draft.", iter_ontology_terms(), everyone)
    LiminalJudge.of(route).decisions([Passage(_fragment("a"), "One.")])

    rooms = [
        call.kwargs["payload"]["options"]["num_predict"]
        for call in ollama.call_args_list
    ]
    assert rooms[0] > rooms[-1] == 1024


def test_a_plain_question_carries_no_shape(ollama: MagicMock) -> None:
    """Prose is asked for as before."""
    OllamaProvider(LLMConfig()).complete("Tell me about the river.")

    assert "format" not in ollama.call_args.kwargs["payload"]


class _Plain:
    """A provider that can't be held to a shape."""

    is_cloud = True
    model = "plain"
    available = True

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Answer in words, whatever was asked."""
        del prompt, system
        return Completion(text=f"up to {max_tokens}", stop_reason="end_turn")


def test_another_provider_is_asked_in_words() -> None:
    """The prompt describes the shape too, so it still can answer."""
    provider = _Plain()

    answer = complete_json(provider, "Q", schema=object_schema({}), max_tokens=7)

    assert not isinstance(provider, JSONProvider)
    assert answer.text == "up to 7"


def test_an_unusable_answer_is_logged_without_its_words(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It quotes the owner's notes, so only why it stopped is kept."""
    judge = LiminalJudge.of(NamingRoute(provider=_Plain(), provider_name="anthropic"))

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(LiminalJudgmentRefusedError),
    ):
        judge.decisions([Passage(_fragment("a"), "The river is low.")])

    assert "unusable (stopped: end_turn)" in caplog.text
    assert "up to" not in caplog.text


def test_a_reflection_is_held_to_its_shape(ollama: MagicMock) -> None:
    """The prompt carries the shape to whatever provider it is sent (#2461).

    ``llama3.2:3b`` wrote good notes for 14 entries and lost five of the
    answers to a bracket.
    """
    entry, past = "The river is low.", ["1. The river was high.", "2. Rain."]
    prompt = reflect._build_prompt(entry, past, max_notes=2)

    text = _complete_reflection(OllamaProvider(LLMConfig()), prompt, max_tokens=99)

    raw_notes, _essay = reflect._parse_notes(text)
    kept = reflect._clean_notes(raw_notes, entry, max_notes=2)
    assert [note["quote"] for note in kept] == [entry]
    notes = ollama.call_args.kwargs["payload"]["format"]["properties"]["notes"]
    assert notes["maxItems"] == 2
    assert notes["items"]["properties"]["past"]["anyOf"][0]["enum"] == [1, 2]


def test_a_reflection_with_no_past_notes_has_none_to_point_at() -> None:
    """So a model isn't asked for the number of a note it never saw."""
    prompt = reflect._build_prompt("The river is low.", [])

    items: Any = prompt.schema["properties"]
    assert set(items["notes"]["items"]["properties"]) == {"quote", "kind", "note"}


def test_where_an_entry_stands_is_held_to_its_shape(ollama: MagicMock) -> None:
    """The question asked before a reflection, to find what to read beside it."""
    prompt = build_position_prompt("The river is low.")

    text = _complete_reflection(OllamaProvider(LLMConfig()), prompt, max_tokens=99)

    assert parse_position(text).frequency == "F1"
    assert ollama.call_count == 1


def test_a_prompt_is_the_text_it_says(ollama: MagicMock) -> None:
    """A letter's prompt has no shape, and a provider that takes none sees text."""
    provider = MagicMock(spec=["complete"])
    shaped = ShapedPrompt("Q", object_schema({}))

    complete_prompt(provider, shaped, max_tokens=7)
    complete_prompt(OllamaProvider(LLMConfig()), "Write a letter.")

    provider.complete.assert_called_once_with("Q", max_tokens=7)
    assert "format" not in ollama.call_args.kwargs["payload"]
