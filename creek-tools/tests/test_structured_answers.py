"""A local model is held to the shape of the answer Creek parses (#2432).

``llama3.2:3b`` and ``mistral`` answered these prompts correctly and left off
the closing brackets, so whole reports refused. Ollama takes a JSON schema.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from creek.classify.llm import providers
from creek.classify.llm.completion import Completion
from creek.classify.llm.providers import OllamaProvider
from creek.classify.structured import JSONProvider, complete_json, object_schema
from creek.compile.engine import _parse_llm_payload, default_llm
from creek.config import LLMConfig
from creek.generate.liminal_judge import (
    LiminalJudge,
    LiminalJudgmentRefusedError,
    Passage,
)
from creek.generate.ontology_glossary import iter_ontology_terms
from creek.generate.voice import Exemplar
from creek.generate.voice_judge import VoiceJudge
from creek.link.cluster_names import NamingRoute
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform


def _fragment(name: str) -> Fragment:
    """A made-up note."""
    source = FragmentSource(platform=SourcePlatform.JOURNAL)
    return Fragment(id=f"frag-{name}", title=name, source=source)


def _smallest(schema: Any) -> Any:
    """The least a model held to *schema* can answer."""
    if "const" in schema:
        return schema["const"]
    if "prefixItems" in schema:
        return [_smallest(entry) for entry in schema["prefixItems"]]
    if schema["type"] == "object":
        return {key: _smallest(schema["properties"][key]) for key in schema["required"]}
    if schema["type"] == "array":
        return [_smallest(schema["items"])]
    return {"boolean": True, "integer": 1, "string": "The river is low."}[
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
    assert "num_predict" not in ollama.call_args.kwargs["payload"]["options"]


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
