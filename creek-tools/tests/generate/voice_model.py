"""A deterministic stand-in for the model behind the voice judgment (#2161).

:class:`FakeVoiceModel` answers the two prompts of
:mod:`creek.generate.voice_judge` the way a model would, from the prompt's own
text and never from the network:

* a ranking prompt is answered with its candidates in the order shown (the
  judge shows them by fragment id), or the order :attr:`FakeVoiceModel.rank`
  returns;
* an extraction prompt is answered with :attr:`FakeVoiceModel.extract`'s
  payload, built from the notes the prompt carried; empty findings by default.

Every prompt is recorded, so a test can assert what a route was shown.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from creek.classify.llm.completion import Completion
from creek.generate.voice_judge import VoiceJudge
from creek.link.cluster_names import NamingRoute

if TYPE_CHECKING:
    import pytest

_CANDIDATE_RE = re.compile(r"^Candidate (\d+) \(audience: ([a-z]+)\)$", re.MULTILINE)
_NOTE_RE = re.compile(r"^Note (\d+)$", re.MULTILINE)

RankFn = Callable[[list[str]], list[int]]
"""Given each candidate's excerpt in prompt order, the 1-based numbers chosen."""

ExtractFn = Callable[[list[str]], dict[str, Any]]
"""Given each note's text in prompt order, the extraction answer payload."""

EMPTY_EXTRACTION: dict[str, Any] = {
    "metaphor_families": [],
    "rhetorical_moves": [],
    "coinages": [],
    "borrowed_terms": [],
}


def _blocks(prompt: str, header: re.Pattern[str]) -> list[str]:
    """Return the text under each header of *prompt*, in order."""
    matches = list(header.finditer(prompt))
    return [
        prompt[match.end() : nxt.start() if nxt else len(prompt)].strip()
        for match, nxt in zip(matches, [*matches[1:], None], strict=True)
    ]


def is_ranking(prompt: str) -> bool:
    """Whether *prompt* is the judge's ranking prompt."""
    return prompt.startswith("You choose writing samples")


def is_extraction(prompt: str) -> bool:
    """Whether *prompt* is the judge's extraction prompt."""
    return prompt.startswith("You study one person's own writing")


def candidate_excerpts(prompt: str) -> list[str]:
    """Return each candidate's excerpt in a ranking prompt."""
    return _blocks(prompt, _CANDIDATE_RE)


def note_texts(prompt: str) -> list[str]:
    """Return each note's text in an extraction prompt."""
    return _blocks(prompt, _NOTE_RE)


class FakeVoiceModel:
    """Answers ranking and extraction prompts; records each prompt."""

    is_cloud = False

    def __init__(
        self,
        *,
        rank: RankFn | None = None,
        extract: ExtractFn | None = None,
        error: Exception | None = None,
        reachable: bool = True,
        answer: str | None = None,
    ) -> None:
        """Script the fake.

        Args:
            rank: The ranking choice; ``None`` keeps the order shown.
            extract: The extraction payload; ``None`` finds nothing.
            error: Raised from every call instead of answering.
            reachable: What :attr:`available` reports.
            answer: A fixed raw answer to every prompt, overriding the rest.
        """
        self.rank = rank
        self.extract = extract
        self._error = error
        self._reachable = reachable
        self._answer = answer
        self.prompts: list[str] = []

    @property
    def model(self) -> str:
        """A fixed model name."""
        return "fake-voice"

    @property
    def available(self) -> bool:
        """Whether the fake reports itself reachable."""
        return self._reachable

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Record *prompt*, then answer it or raise."""
        del max_tokens, system
        self.prompts.append(prompt)
        if self._error is not None:
            raise self._error
        if self._answer is not None:
            return Completion(text=self._answer)
        if is_ranking(prompt):
            excerpts = candidate_excerpts(prompt)
            chosen = (
                list(range(1, len(excerpts) + 1))
                if self.rank is None
                else self.rank(excerpts)
            )
            return Completion(text=json.dumps({"ranked": chosen}))
        if is_extraction(prompt):
            notes = note_texts(prompt)
            payload = EMPTY_EXTRACTION if self.extract is None else self.extract(notes)
            return Completion(text=json.dumps(payload))
        return Completion(text="Fake Name")

    @property
    def ranking_prompts(self) -> list[str]:
        """The ranking prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_ranking(prompt)]

    @property
    def extraction_prompts(self) -> list[str]:
        """The extraction prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_extraction(prompt)]


def voice_judge(model: FakeVoiceModel, provider_name: str = "ollama") -> VoiceJudge:
    """Return a judge over one fake route."""
    return VoiceJudge.of(NamingRoute(provider=model, provider_name=provider_name))


def install_configured_model(
    monkeypatch: pytest.MonkeyPatch,
    model: FakeVoiceModel,
    provider_name: str = "ollama",
) -> None:
    """Make every configured model route this vault resolves the fake.

    Covers the CLI, MCP and ``/v1`` surfaces, which build their routes from
    the vault config through :func:`creek.link.cluster_names.stage_routes`.
    """
    from creek.link import cluster_names

    monkeypatch.setattr(
        cluster_names,
        "_configured_route",
        lambda _cfg, _admit: NamingRoute(provider=model, provider_name=provider_name),
    )


def metaphor_from_first_sentence(domain: str, expression: str) -> ExtractFn:
    """An extraction that names one metaphor family, quoting note 1's first sentence."""

    def build(notes: list[str]) -> dict[str, Any]:
        """Quote the first sentence of the first note."""
        sentence = re.split(r"(?<=[.!?])\s+", notes[0])[0] if notes else ""
        return {
            **EMPTY_EXTRACTION,
            "metaphor_families": [
                {
                    "domain": domain,
                    "expressions": [expression],
                    "quotes": [{"note": 1, "sentence": sentence}],
                }
            ],
        }

    return build
