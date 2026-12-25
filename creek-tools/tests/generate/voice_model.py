"""A deterministic stand-in for the model behind the voice judgment (#2161).

It also answers the decisions and paradox judgments of #2160
(:mod:`creek.generate.liminal_judge`): a decision prompt with
:attr:`FakeVoiceModel.decide` per note (by default, a note whose title asks
"should I" is a decision), a contradiction prompt with
:attr:`FakeVoiceModel.contradict` per pair (by default every pair it is shown
contradicts), and a paradox-preservation prompt (#2250) with
:attr:`FakeVoiceModel.flatten` per tension (by default no tension is
flattened), a jargon-glossing prompt (#2162) with
:attr:`FakeVoiceModel.gloss` per term (by default every term is glossed),
and a synchronicity prompt (#2238) with
:attr:`FakeVoiceModel.coincide` per pair (by default every pair it is shown
is a coincidence).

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
from creek.generate.liminal_judge import LiminalJudge
from creek.generate.voice_judge import VoiceJudge
from creek.link.cluster_names import NamingRoute

if TYPE_CHECKING:
    import pytest

_CANDIDATE_RE = re.compile(r"^Candidate (\d+) \(audience: ([a-z]+)\)$", re.MULTILINE)
_NOTE_RE = re.compile(r"^Note (\d+)$", re.MULTILINE)
_PAIR_RE = re.compile(r"^Pair (\d+)$", re.MULTILINE)
_TENSION_RE = re.compile(r"^Tension (\d+)$", re.MULTILINE)
_TERM_RE = re.compile(r"^Term (\d+)$", re.MULTILINE)

DecideFn = Callable[[str], str | None]
"""Given a note's text, the reason it records a decision, or ``None``."""

ContradictFn = Callable[[str, str], str | None]
"""Given a pair's two passages, the tension between them, or ``None``."""

CoincideFn = Callable[[str, str], str | None]
"""Given a pair's two passages, the meaning they share, or ``None``."""

FlattenFn = Callable[[str, str], str | None]
"""Given the draft and one tension, the side the draft left out, or ``None``."""

GlossFn = Callable[[str, str], str | None]
"""Given the draft and one term's line, what a newcomer misses, or ``None``."""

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


def asks_should_i(note: str) -> str | None:
    """The default decision verdict: a title that asks "should I" decides."""
    return "Whether to choose." if "title: should i" in note.lower() else None


def every_pair_contradicts(_first: str, _second: str) -> str | None:
    """The default contradiction verdict: every pair shown contradicts."""
    return "These pull in different directions."


def is_decision(prompt: str) -> bool:
    """Whether *prompt* is the decisions report's prompt."""
    return prompt.startswith("You read notes from one person's private journal")


def is_contradiction(prompt: str) -> bool:
    """Whether *prompt* is the paradox report's prompt."""
    return prompt.startswith(
        "You read pairs of passages written by the same person. For each"
    )


def every_pair_coincides(_first: str, _second: str) -> str | None:
    """The default synchronicity verdict: every pair shown is a coincidence."""
    return "Both arrive at the same meaning."


def is_coincidence(prompt: str) -> bool:
    """Whether *prompt* is the synchronicity report's prompt."""
    return prompt.startswith("You read pairs of passages written by the same person on")


def is_preservation(prompt: str) -> bool:
    """Whether *prompt* is the desk's paradox-preservation prompt."""
    return prompt.startswith("You read a draft and some tensions")


def preservation_parts(prompt: str) -> tuple[str, list[str]]:
    """Return a preservation prompt's draft and each tension it lists."""
    tail = prompt.partition("\nDraft:\n")[2]
    first = _TENSION_RE.search(tail)
    draft = tail[: first.start()].strip() if first else tail.strip()
    return draft, _blocks(tail, _TENSION_RE)


def is_glossing(prompt: str) -> bool:
    """Whether *prompt* is the desk's jargon-glossing prompt (#2162)."""
    return prompt.startswith("You read a draft written for a newcomer")


def glossing_parts(prompt: str) -> tuple[str, list[str]]:
    """Return a glossing prompt's draft and each term line it lists."""
    tail = prompt.partition("\nDraft:\n")[2]
    first = _TERM_RE.search(tail)
    draft = tail[: first.start()].strip() if first else tail.strip()
    return draft, _blocks(tail, _TERM_RE)


def pair_texts(prompt: str) -> list[tuple[str, str]]:
    """Return each pair's two passages in a contradiction prompt."""
    pairs = []
    for block in _blocks(prompt, _PAIR_RE):
        first, _, second = block.partition("\nPassage B: ")
        pairs.append((first.removeprefix("Passage A: "), second))
    return pairs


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
        decide: DecideFn | None = None,
        contradict: ContradictFn | None = None,
        flatten: FlattenFn | None = None,
        coincide: CoincideFn | None = None,
        gloss: GlossFn | None = None,
    ) -> None:
        """Script the fake.

        Args:
            rank: The ranking choice; ``None`` keeps the order shown.
            extract: The extraction payload; ``None`` finds nothing.
            error: Raised from every call instead of answering.
            reachable: What :attr:`available` reports.
            answer: A fixed raw answer to every prompt, overriding the rest.
            decide: The decision verdict per note; :func:`asks_should_i` by
                default.
            contradict: The contradiction verdict per pair;
                :func:`every_pair_contradicts` by default.
            flatten: The preservation verdict per tension; ``None`` keeps
                every tension.
            coincide: The synchronicity verdict per pair;
                :func:`every_pair_coincides` by default.
            gloss: The glossing verdict per term; ``None`` calls every term
                glossed.
        """
        self.decide = decide or asks_should_i
        self.contradict = contradict or every_pair_contradicts
        self.flatten = flatten
        self.gloss = gloss
        self.coincide = coincide or every_pair_coincides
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
        if is_decision(prompt):
            return Completion(text=json.dumps({"verdicts": self._decisions(prompt)}))
        if is_coincidence(prompt):
            return Completion(text=json.dumps({"verdicts": self._meanings(prompt)}))
        if is_contradiction(prompt):
            return Completion(text=json.dumps({"verdicts": self._tensions(prompt)}))
        if is_preservation(prompt):
            return Completion(text=json.dumps({"verdicts": self._kept(prompt)}))
        if is_glossing(prompt):
            return Completion(text=json.dumps({"verdicts": self._glossed(prompt)}))
        return Completion(text="Fake Name")

    def _decisions(self, prompt: str) -> list[dict[str, Any]]:
        """One verdict per note of a decision prompt."""
        verdicts = []
        for number, note in enumerate(note_texts(prompt), start=1):
            reason = self.decide(note)
            verdicts.append(
                {
                    "note": number,
                    "about": "",
                    "kind": "other" if reason is None else "deciding",
                    "reason": reason or "",
                }
            )
        return verdicts

    def _tensions(self, prompt: str) -> list[dict[str, Any]]:
        """One verdict per pair of a contradiction prompt."""
        verdicts = []
        for number, (first, second) in enumerate(pair_texts(prompt), start=1):
            tension = self.contradict(first, second)
            verdicts.append(
                {
                    "pair": number,
                    "relation": "unrelated" if tension is None else "opposed",
                    "tension": tension or "",
                }
            )
        return verdicts

    def _meanings(self, prompt: str) -> list[dict[str, Any]]:
        """One verdict per pair of a synchronicity prompt."""
        verdicts = []
        for number, (first, second) in enumerate(pair_texts(prompt), start=1):
            meaning = self.coincide(first, second)
            verdicts.append(
                {
                    "pair": number,
                    "relation": "unrelated" if meaning is None else "same meaning",
                    "meaning": meaning or "",
                }
            )
        return verdicts

    @property
    def coincidence_prompts(self) -> list[str]:
        """The synchronicity prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_coincidence(prompt)]

    def _kept(self, prompt: str) -> list[dict[str, Any]]:
        """One verdict per tension of a preservation prompt."""
        draft, tensions = preservation_parts(prompt)
        verdicts = []
        for number, tension in enumerate(tensions, start=1):
            reason = None if self.flatten is None else self.flatten(draft, tension)
            verdicts.append(
                {
                    "tension": number,
                    "flattened": reason is not None,
                    "reason": reason or "",
                }
            )
        return verdicts

    def _glossed(self, prompt: str) -> list[dict[str, Any]]:
        """One verdict per term of a glossing prompt."""
        draft, terms = glossing_parts(prompt)
        verdicts = []
        for number, term in enumerate(terms, start=1):
            reason = None if self.gloss is None else self.gloss(draft, term)
            verdicts.append(
                {
                    "term": number,
                    "unglossed": reason is not None,
                    "reason": reason or "",
                }
            )
        return verdicts

    @property
    def glossing_prompts(self) -> list[str]:
        """The jargon-glossing prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_glossing(prompt)]

    @property
    def preservation_prompts(self) -> list[str]:
        """The paradox-preservation prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_preservation(prompt)]

    @property
    def ranking_prompts(self) -> list[str]:
        """The ranking prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_ranking(prompt)]

    @property
    def decision_prompts(self) -> list[str]:
        """The decision prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_decision(prompt)]

    @property
    def contradiction_prompts(self) -> list[str]:
        """The contradiction prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_contradiction(prompt)]

    @property
    def extraction_prompts(self) -> list[str]:
        """The extraction prompts this fake was sent."""
        return [prompt for prompt in self.prompts if is_extraction(prompt)]


def voice_judge(model: FakeVoiceModel, provider_name: str = "ollama") -> VoiceJudge:
    """Return a judge over one fake route."""
    return VoiceJudge.of(NamingRoute(provider=model, provider_name=provider_name))


def liminal_judge(model: FakeVoiceModel, provider_name: str = "ollama") -> LiminalJudge:
    """Return a decisions/paradox judge over one fake route."""
    return LiminalJudge.of(NamingRoute(provider=model, provider_name=provider_name))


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
